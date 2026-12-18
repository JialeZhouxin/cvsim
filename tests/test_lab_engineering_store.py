"""C1 store tests: engineering commit atomicity, restart and corrupted blocks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import (
    advance,
    finish_session,
    open_session,
    pause_session,
    resume_session,
)
from cvsim.lab.experiment_store import ExperimentStore, StoreError

P5 = Path(__file__).resolve().parent / "fixtures" / "p5"


def _doc() -> dict[str, Any]:
    return json.loads((P5 / "receiver.json").read_text(encoding="utf-8"))


def _prepared(settings: dict[str, Any] | None = None):
    doc = _doc()
    base_settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    if settings:
        base_settings.update(settings)
    return prepare_engineering_run(doc["project"], base_settings, None, None, doc["engineering"])


def _run_slots(run, count: int):
    session = open_session(run, None, {})
    records = []
    for _ in range(count):
        transition = advance(session, unit="slot")
        session = transition.session
        records.extend(transition.records)
    return session, records


def test_restart_and_fault_atomic(tmp_path: Path) -> None:
    run = _prepared()
    db = tmp_path / "eng.db"
    store = ExperimentStore(db)
    store.create_experiment("exp", run, engineering_run=run)
    session, _ = _run_slots(run, 1)
    receipt1 = store.commit(
        {"experiment_id": "exp", "branch_id": "main", "commit_id": None, "version": 0}, session
    )
    assert receipt1.version == 1
    assert store.stats()["waveform_blocks"] == 0  # slot 0 not delivered yet
    # Fault injection after waveform/results insertion must roll back entirely.
    session2, _ = _run_slots(run, 2)
    session2 = advance(session2, unit="slot").session  # includes slot 1 delivery
    before = store.stats()

    def fail(stage, info):
        if stage == "after_waveforms":
            raise RuntimeError("injected")

    store._fault_hook = fail  # type: ignore[method-assign]
    with pytest.raises(StoreError) as exc:
        store.commit(
            {
                "experiment_id": "exp",
                "branch_id": "main",
                "commit_id": receipt1.commit_id,
                "version": 1,
            },
            advance(session, unit="slot"),
            {"command_id": "cmd-1", "request_digest": "d1"},
        )
    assert exc.value.code == "fault_injected"
    after = store.stats()
    assert after["commits"] == before["commits"]
    assert after["results"] == before["results"]
    assert after["waveform_blocks"] == before["waveform_blocks"]
    assert store.get_branch("main", "exp")["commit_id"] == receipt1.commit_id
    store._fault_hook = lambda stage, info: None  # type: ignore[method-assign]
    # A duplicate command id with same digest after a crash/retry is idempotent
    # once committed; different digest is rejected.
    transition = advance(session, unit="slot")
    receipt2 = store.commit(
        {
            "experiment_id": "exp",
            "branch_id": "main",
            "commit_id": receipt1.commit_id,
            "version": 1,
        },
        transition,
        {"command_id": "cmd-1", "request_digest": "d1"},
    )
    assert receipt2.version == 2
    again = store.commit(
        {"experiment_id": "exp", "branch_id": "main", "commit_id": None, "version": None},
        transition,
        {"command_id": "cmd-1", "request_digest": "d1"},
    )
    assert again.commit_id == receipt2.commit_id
    with pytest.raises(StoreError) as conflict:
        store.commit(
            {"experiment_id": "exp", "branch_id": "main", "commit_id": None, "version": None},
            transition,
            {"command_id": "cmd-1", "request_digest": "different"},
        )
    assert conflict.value.code == "command_conflict"
    # Restart: close and reopen the database, continue from the committed head.
    store.close()
    store2 = ExperimentStore(db)
    reloaded_run = store2.get_engineering_prepared("exp")
    assert reloaded_run is not None
    assert reloaded_run.identity == run.identity
    reloaded = store2.load_committed("exp/main")
    assert reloaded.engineering_state is not None
    # Continue the reloaded session and compare against the uninterrupted run.
    ref_run = _prepared()
    ref_sess, _ = _run_slots(ref_run, 2)
    for _ in range(1):
        st = advance(reloaded, unit="slot")
        rf = advance(ref_sess, unit="slot")
        assert [r["value"] for r in st.records] == pytest.approx(
            [r["value"] for r in rf.records], abs=1e-12
        )
        reloaded = st.session
        ref_sess = rf.session
    # Pause / resume keeps engineering state identical.
    paused = pause_session(reloaded)
    resumed = resume_session(paused.session)
    assert resumed.session.engineering_state is not None
    assert resumed.session.run_state.slot == reloaded.run_state.slot
    # Cancelled checkpoint remains loadable and read-only for advancement.
    done = finish_session(ref_sess, "cutoff")
    store2.commit(
        {
            "experiment_id": "exp",
            "branch_id": "main",
            "commit_id": receipt2.commit_id,
            "version": 2,
        },
        done,
    )
    store2.close()
    # Corrupt a waveform row and an array; branch verification must detect it.
    store3 = ExperimentStore(db)
    store3._execute("UPDATE waveform_blocks SET payload_json='{}' WHERE rowid=1")
    # Corrupting waveform JSON does not change checkpoint digest, but committed
    # array corruption must be rejected on load.
    head_commit = store3.get_branch("main", "exp")["commit_id"]
    store3._execute(
        "UPDATE state_data SET data=X'00' WHERE rowid IN"
        " (SELECT rowid FROM state_data WHERE commit_id=? LIMIT 1)",
        (head_commit,),
    )
    with pytest.raises(StoreError) as corrupt:
        store3.load_committed("exp/main")
    assert corrupt.value.code == "corrupted_commit"
    store3.close()


def test_event_by_event_carries_slot_samples(tmp_path: Path) -> None:
    # The background worker advances one event per call; partial slot samples
    # must survive commits and checkpoint reloads until the slot closes.
    run = _prepared()
    ref_run = _prepared()
    ref_session = open_session(ref_run, None, {})
    ref_transition = advance(ref_session, unit="slot")
    ref_values = [r["value"] for r in ref_transition.records]
    store = ExperimentStore(tmp_path / "events.db")
    store.create_experiment("ev", run, engineering_run=run)
    session = open_session(run, None, {})
    head = {"commit_id": None, "version": 0}
    values: list[Any] = []
    steps = 0
    reloaded_mid_slot = False
    while session.completed_slots < 1:
        transition = advance(session, unit="event")
        values.extend(r["value"] for r in transition.records)
        session = transition.session
        steps += 1
        commit = store.commit(
            {"experiment_id": "ev", "branch_id": "main", **head},
            transition,
        )
        head = {"commit_id": commit.commit_id, "version": commit.version}
        pending = session.engineering_state.pending_ideal if session.engineering_state else {}
        if pending and not reloaded_mid_slot:
            # Reload mid-slot so pending ideal samples must be in the checkpoint.
            reloaded = store.load_committed("ev/main")
            assert reloaded.engineering_state is not None
            assert reloaded.engineering_state.pending_ideal == pytest.approx(pending)
            session = reloaded
            reloaded_mid_slot = True
    assert steps > 1 and reloaded_mid_slot
    assert values == pytest.approx(ref_values, abs=1e-12)
    store.close()


def test_legacy_store_without_engineering(tmp_path: Path) -> None:
    # An experiment created without engineering follows the old path and has
    # no engineering prepared record.
    doc = _doc()
    from cvsim.lab.project_run import prepare_project_run

    base = prepare_project_run(
        doc["project"],
        {"mode": "sample", "acquisition_slots": 2, "warmup_slots": 0},
    )
    db = tmp_path / "legacy.db"
    store = ExperimentStore(db)
    store.create_experiment("old", base)
    assert store.get_engineering_prepared("old") is None
    store.close()
    reopened = ExperimentStore(db)
    assert reopened.get_engineering_prepared("old") is None
    assert reopened.get_prepared("old").mode == "sample"
    reopened.close()
