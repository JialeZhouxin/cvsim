"""P8.8 A-group gap tests for experiment_store, experiment_commands and experiment_api."""

from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cvsim.lab.compute_gate import ComputeGate
from cvsim.lab.experiment_commands import (
    CommandError,
    CommandService,
    configure_default_service,
    reset_default_service,
)
from cvsim.lab.experiment_session import SessionError, advance, finish_session, open_session
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.lab.network_run import prepare_run
from cvsim.lab.server import app
from cvsim.tdm.network_io import parse_design
from tests.test_lab_recompute_api import (
    _build_engineering_store,
    _exec_body,
    _execute,
    _preview,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"
client = TestClient(app)


def _two_path_raw(slots: int = 4) -> dict[str, Any]:
    raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = slots
    return raw


def _setup_store_and_service(
    tmp_path: Path,
    *,
    slots: int = 4,
    exp_id: str = "exp",
    worker_hook: Any = None,
) -> tuple[ExperimentStore, CommandService, Any, ComputeGate]:
    raw = _two_path_raw(slots)
    prepared = prepare_run(parse_design(raw), None)
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, prepared, metadata={"start": {"setting": "default"}})
    gate = ComputeGate()
    service = CommandService(store, gate=gate, worker_hook=worker_hook)
    return store, service, prepared, gate


def _cursor(prepared: Any) -> dict[str, Any]:
    session = open_session(prepared, None, {"setting": "default"})
    return {
        "setting": session.setting_name,
        "setting_index": 0,
        "phase": session.phase,
        "slot": 0,
        "event_index": 0,
        "slot_open": False,
        "completed_slots": 0,
    }


def _cmd(
    cmd_id: str,
    op: str,
    *,
    commit_id: str | None = None,
    version: int = 0,
    cursor: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "command_id": cmd_id,
        "op": op,
        "expected_commit_id": commit_id,
        "expected_version": version,
        "expected_cursor": cursor,
    }
    payload.update(extra)
    return payload


def _insert_synthetic_result(
    store: ExperimentStore,
    commit_id: str,
    row_index: int,
    *,
    channel: str,
    slot: int,
    payload: dict[str, Any],
    kind: str = "record",
    setting: str = "default",
) -> None:
    store._execute(
        "INSERT INTO results "
        "(commit_id, row_index, order_index, experiment_id, branch_key, setting, "
        "kind, channel, slot, start_slot, end_slot, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            commit_id,
            row_index,
            row_index,
            "qexp",
            "qexp/main",
            setting,
            kind,
            channel,
            slot,
            slot,
            slot + 1,
            json.dumps(payload),
        ),
    )
    store._conn.commit()


def test_store_query_results_validation_and_filters(tmp_path: Path) -> None:
    store, _svc, prepared, _gate = _setup_store_and_service(tmp_path, slots=3, exp_id="qexp")
    try:
        # Empty branch rejects query_results with no_commit.
        with pytest.raises(StoreError) as exc:
            store.query_results("qexp", "main")
        assert exc.value.code == "no_commit"

        # Invalid limit / range parameters.
        for bad_limit in (0, 1001, True, "10"):
            with pytest.raises(StoreError) as exc:
                store.query_results("qexp", "main", limit=bad_limit)  # type: ignore[arg-type]
            assert exc.value.code == "invalid_limit"
        for kw in (
            {"start_slot": -1},
            {"start_slot": True},
            {"end_slot": -2},
            {"start_slot": 3, "end_slot": 1},
            {"time_start_s": "bad"},
            {"time_start_s": True},
            {"time_start_s": float("inf")},
            {"time_start_s": 2.0, "time_end_s": 1.0},
            {"info_start_s": float("nan")},
            {"info_start_s": 5.0, "info_end_s": 1.0},
        ):
            with pytest.raises(StoreError) as exc:
                store.query_results("qexp", "main", **kw)  # type: ignore[arg-type]
            assert exc.value.code == "invalid_range"

        # Commit two slots on main and fork alt branch with its own commit.
        t1 = advance(open_session(prepared), unit="slot")
        r1 = store.commit(
            {"experiment_id": "qexp", "branch": "main", "commit_id": None, "version": 0}, t1
        )
        t2 = advance(t1.session, unit="slot")
        r2 = store.commit(
            {"experiment_id": "qexp", "branch": "main", "commit_id": r1.commit_id, "version": 1},
            t2,
        )
        store.create_branch("qexp", "alt", r1.commit_id)
        t_alt = advance(t1.session, unit="slot")
        r_alt = store.commit(
            {"experiment_id": "qexp", "branch": "alt", "commit_id": r1.commit_id, "version": 0},
            t_alt,
        )

        # Commit from alt is rejected on main lineage.
        with pytest.raises(StoreError) as exc:
            store.query_results("qexp", "main", commit_id=r_alt.commit_id)
        assert exc.value.code == "commit_not_on_branch"

        # Corrupted and non-dict pagination cursors.
        with pytest.raises(StoreError) as exc:
            store.query_results("qexp", "main", cursor="%%%not-base64%%%")
        assert exc.value.code == "invalid_cursor"
        not_dict = base64.urlsafe_b64encode(b"[1,2]").decode("ascii")
        with pytest.raises(StoreError) as exc:
            store.query_results("qexp", "main", cursor=not_dict)
        assert exc.value.code == "invalid_cursor"

        # Synthetic rows exercising device, time_start_s/end_s and info_start_s/end_s.
        base_idx = 50
        _insert_synthetic_result(
            store, r2.commit_id, base_idx, channel="hd", slot=0, payload={"delivered_s": 10e-9}
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 1,
            channel="hd.out",
            slot=0,
            payload={"available_s": 20e-9},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 2,
            channel="hd@0",
            slot=0,
            payload={"measured_s": 30e-9},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 3,
            channel="hd.bad",
            slot=0,
            payload={"measured_s": "oops"},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 4,
            channel="hd.inf",
            slot=0,
            payload={"measured_s": "inf"},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 5,
            channel="other.ch",
            slot=0,
            payload={"delivered_s": 15e-9},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 6,
            channel="hd.win",
            slot=0,
            payload={"window": [1.0, 3.0]},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 7,
            channel="hd.span",
            slot=0,
            payload={"start_s": 4.0, "stop_s": 6.0},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 8,
            channel="hd.slots",
            slot=0,
            payload={"start_slot": 7, "end_slot": 9},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 9,
            channel="hd.badwin",
            slot=0,
            payload={"window": ["x", "y"]},
        )
        _insert_synthetic_result(
            store,
            r2.commit_id,
            base_idx + 10,
            channel="hd.nowin",
            slot=0,
            payload={"value": 1.0},
        )

        by_time = store.query_results(
            "qexp", "main", device="hd", time_start_s=10e-9, time_end_s=25e-9, limit=100
        )
        assert {row["channel"] for row in by_time["rows"]} == {"hd", "hd.out"}

        by_info = store.query_results(
            "qexp", "main", device="hd", info_start_s=2.5, info_end_s=5.0, limit=100
        )
        assert {row["channel"] for row in by_info["rows"]} == {"hd.win", "hd.span"}

        by_info_slots = store.query_results(
            "qexp", "main", device="hd", info_start_s=7.5, info_end_s=8.5, limit=100
        )
        assert [row["channel"] for row in by_info_slots["rows"]] == ["hd.slots"]

        # Waveforms query validation, filtering and deduplication across commits.
        with pytest.raises(StoreError) as exc:
            store.query_waveforms("qexp", "main", limit=0)
        assert exc.value.code == "invalid_limit"
        store._execute(
            "INSERT INTO waveform_blocks "
            "(commit_id, block_id, experiment_id, branch_key, setting, detector, "
            "slot, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r1.commit_id,
                "blk-1",
                "qexp",
                "qexp/main",
                "default",
                "hd1",
                0,
                json.dumps({"n": 1}),
                0.0,
            ),
        )
        store._execute(
            "INSERT INTO waveform_blocks "
            "(commit_id, block_id, experiment_id, branch_key, setting, detector, "
            "slot, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r2.commit_id,
                "blk-1",
                "qexp",
                "qexp/main",
                "default",
                "hd1",
                0,
                json.dumps({"n": 2}),
                1.0,
            ),
        )
        store._execute(
            "INSERT INTO waveform_blocks "
            "(commit_id, block_id, experiment_id, branch_key, setting, detector, "
            "slot, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r2.commit_id,
                "blk-2",
                "qexp",
                "qexp/main",
                "default",
                "hd2",
                1,
                json.dumps({"n": 3}),
                2.0,
            ),
        )
        store._conn.commit()
        wf = store.query_waveforms("qexp", "main", device="hd1", slot_start=0, slot_stop=1)
        assert wf["count"] == 1
        assert wf["blocks"][0]["block_id"] == "blk-1"
        assert wf["truncated"] is False

        # Empty experiment commit for waveforms raises no_commit.
        store.create_experiment("empty-wf", prepared)
        with pytest.raises(StoreError) as exc:
            store.query_waveforms("empty-wf", "main")
        assert exc.value.code == "no_commit"

        # Cross-experiment commit lookup rejected.
        with pytest.raises(StoreError) as exc:
            store.query_results("empty-wf", "main", commit_id=r1.commit_id)
        assert exc.value.code == "no_commit"
        store._execute(
            "INSERT INTO branches "
            "(branch_key, experiment_id, branch_name, parent_branch_key, fork_commit_id, "
            "metadata_json, created_at, head_commit_id, head_version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("empty-wf/x", "empty-wf", "x", None, None, "{}", 0.0, r1.commit_id, 1),
        )
        store._conn.commit()
        with pytest.raises(StoreError) as exc:
            store.query_waveforms("empty-wf", "x", commit_id=r1.commit_id)
        assert exc.value.code == "unknown_commit"
        with pytest.raises(StoreError) as exc:
            store.query_results("empty-wf", "x", commit_id=r1.commit_id)
        assert exc.value.code == "unknown_commit"
    finally:
        store.close()


def test_store_discard_branch_observation_units_and_integrity_errors(tmp_path: Path) -> None:
    store, _svc, prepared, _gate = _setup_store_and_service(tmp_path, slots=2, exp_id="intexp")
    try:
        # Unknown experiment rejected for observation_units and get_engineering_prepared.
        with pytest.raises(StoreError) as exc:
            store.observation_units("missing")
        assert exc.value.code == "unknown_experiment"
        with pytest.raises(StoreError) as exc:
            store.get_engineering_prepared("missing")
        assert exc.value.code == "unknown_experiment"
        assert isinstance(store.observation_units("intexp"), dict)

        # Populate observations.targets in prepared_json and verify unit extraction.
        row = store._execute(
            "SELECT prepared_json FROM experiments WHERE experiment_id='intexp'"
        ).fetchone()
        pdata = json.loads(row["prepared_json"])
        pdata["design"]["observations"] = {
            "targets": [
                "not-a-mapping",
                {"name": "sig_a", "unit": "V"},
                {"name": "sig_b"},
            ]
        }
        store._execute(
            "UPDATE experiments SET prepared_json=? WHERE experiment_id='intexp'",
            (json.dumps(pdata),),
        )
        store._conn.commit()
        units = store.observation_units("intexp")
        assert units == {"sig_a": "V", "sig_b": "raw"}

        # discard_uncommitted_branch on missing, committed, mismatched and empty branches.
        t1 = advance(open_session(prepared), unit="slot")
        r1 = store.commit(
            {"experiment_id": "intexp", "branch": "main", "commit_id": None, "version": 0}, t1
        )
        assert store.discard_uncommitted_branch("intexp", "no-such", r1.commit_id) is False
        store.create_branch("intexp", "tmp-fork", r1.commit_id)
        assert store.discard_uncommitted_branch("intexp", "tmp-fork", "wrong-parent") is False
        assert store.discard_uncommitted_branch("intexp", "tmp-fork", r1.commit_id) is True
        assert store.discard_uncommitted_branch("intexp", "tmp-fork", r1.commit_id) is False

        # Branch with a commit must never be discarded.
        store.create_branch("intexp", "kept", r1.commit_id)
        t2 = advance(t1.session, unit="slot")
        store.commit(
            {"experiment_id": "intexp", "branch": "kept", "commit_id": r1.commit_id, "version": 0},
            t2,
        )
        assert store.discard_uncommitted_branch("intexp", "kept", r1.commit_id) is False

        # Integrity errors for corrupted checkpoint_meta_json.
        store._execute(
            "UPDATE commits SET checkpoint_meta_json=? WHERE commit_id=?",
            ("{bad json", r1.commit_id),
        )
        store._conn.commit()
        with pytest.raises(StoreError) as exc:
            store.load_committed("intexp/main")
        assert exc.value.code == "corrupted_commit"

        store._execute(
            "UPDATE commits SET checkpoint_meta_json=? WHERE commit_id=?",
            (json.dumps({"schema": "unknown/v9"}), r1.commit_id),
        )
        store._conn.commit()
        with pytest.raises(StoreError) as exc:
            store.load_committed("intexp/main")
        assert exc.value.code == "corrupted_commit"

        bad_meta = json.dumps({"schema": "cvsim.tdm.checkpoint/v1"})
        import hashlib

        digest = hashlib.sha256(bad_meta.encode("utf-8")).hexdigest()
        store._execute(
            "UPDATE commits SET checkpoint_meta_json=?, checkpoint_digest=? WHERE commit_id=?",
            (bad_meta, digest, r1.commit_id),
        )
        store._conn.commit()
        with pytest.raises(StoreError) as exc:
            store.load_committed("intexp/main")
        assert exc.value.code in {"corrupted_commit", "corrupted_checkpoint"}

        # Corrupted prepared_json fails observation_units gracefully and fails
        # _engineering_from_row explicitly.
        store._execute(
            "UPDATE experiments SET prepared_json=? WHERE experiment_id='intexp'",
            ("{corrupt",),
        )
        store._conn.commit()
        assert store.observation_units("intexp") == {}
        with pytest.raises(StoreError) as exc:
            store.get_engineering_prepared("intexp")
        assert exc.value.code == "corrupted_experiment"
    finally:
        store.close()


def test_store_engineering_identity_mismatch(tmp_path: Path) -> None:
    store, _run = _build_engineering_store(tmp_path, exp_id="eng-id", slots=2)
    try:
        row = store._execute(
            "SELECT prepared_json FROM experiments WHERE experiment_id='eng-id'"
        ).fetchone()
        pdata = json.loads(row["prepared_json"])
        pdata["engineering_identity"] = "deadbeef" * 8
        store._execute(
            "UPDATE experiments SET prepared_json=? WHERE experiment_id='eng-id'",
            (json.dumps(pdata),),
        )
        store._conn.commit()
        with pytest.raises(StoreError) as exc:
            store.get_engineering_prepared("eng-id")
        assert exc.value.code == "corrupted_experiment"
    finally:
        store.close()


def test_commands_cancel_active_idle_and_idempotent(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    def hook(info: dict[str, Any]) -> None:
        entered.set()
        release.wait(timeout=5)

    store, service, prepared, gate = _setup_store_and_service(
        tmp_path, slots=6, exp_id="cexp", worker_hook=hook
    )
    try:
        init_cursor = _cursor(prepared)
        accepted = service.submit_command("cexp", "main", _cmd("run-1", "run", cursor=init_cursor))
        assert accepted.status == "accepted"
        assert entered.wait(timeout=5)

        # While active, a second run is branch_busy and wait_idle times out.
        with pytest.raises(CommandError) as busy_exc:
            service.submit_command("cexp", "main", _cmd("run-2", "run", cursor=init_cursor))
        assert busy_exc.value.code == "branch_busy"
        assert service.wait_idle("cexp/main", experiment_id="cexp", timeout=0.05) is False

        # Cancel requests stop and waits for the worker to exit.
        def releaser() -> None:
            time.sleep(0.05)
            release.set()

        t = threading.Thread(target=releaser, daemon=True)
        t.start()
        cancelled = service.submit_command(
            "cexp", "main", {"command_id": "cancel-1", "op": "cancel"}
        )
        assert cancelled.status == "cancelled"
        assert cancelled.detail["reason"] == "cutoff"
        assert service.wait_idle("cexp/main", experiment_id="cexp", timeout=5.0) is True
        assert gate.owner is None

        # Cancelling again is idempotent (already_cancelled=True).
        again = service.submit_command(
            "cexp",
            "main",
            _cmd(
                "cancel-2",
                "cancel",
                commit_id=cancelled.commit_id,
                version=cancelled.version,
                cursor=cancelled.cursor,
            ),
        )
        assert again.status == "cancelled"
        assert again.detail["already_cancelled"] is True

        # Stale head on cancel rejected with head_conflict.
        with pytest.raises(CommandError) as exc:
            service.submit_command(
                "cexp",
                "main",
                _cmd("cancel-stale", "cancel", commit_id="0" * 32, version=999),
            )
        assert exc.value.code == "head_conflict"

        # Submitting run on a finished/cancelled branch raises session_finished.
        with pytest.raises(CommandError) as fin_exc:
            service.submit_command(
                "cexp",
                "main",
                _cmd(
                    "run-after-cancel",
                    "run",
                    commit_id=cancelled.commit_id,
                    version=cancelled.version,
                    cursor=cancelled.cursor,
                ),
            )
        assert fin_exc.value.code == "session_finished"
    finally:
        release.set()
        service.wait_idle("cexp/main", timeout=5.0)
        store.close()


def test_commands_worker_pause_compute_busy_and_error_paths(tmp_path: Path) -> None:
    store, service, prepared, gate = _setup_store_and_service(tmp_path, slots=4, exp_id="wexp")
    try:
        init_cursor = _cursor(prepared)
        # External gate holder causes compute_busy on run.
        assert gate.try_acquire("external-holder")
        with pytest.raises(CommandError) as exc:
            service.submit_command("wexp", "main", _cmd("run-busy", "run", cursor=init_cursor))
        assert exc.value.code == "compute_busy"
        gate.release("external-holder")

        # Worker error when store.commit raises StoreError records failed command.
        orig_commit = store.commit

        def fail_commit(*args: Any, **kwargs: Any) -> Any:
            raise StoreError("storage_failure", "simulated commit failure")

        store.commit = fail_commit  # type: ignore[method-assign]
        accepted = service.submit_command(
            "wexp", "main", _cmd("run-fail", "run", cursor=init_cursor)
        )
        assert accepted.status == "accepted"
        assert service.wait_idle("wexp/main", timeout=10.0)
        store.commit = orig_commit  # type: ignore[method-assign]
        rec = service.get_command("wexp", "main", "run-fail")
        assert rec is not None and rec.status == "failed"
        assert rec.detail["error"]["code"] == "storage_failure"
        assert gate.owner is None

        # Unexpected exception inside worker_hook marks command failed cleanly.
        def boom(_info: dict[str, Any]) -> None:
            raise RuntimeError("boom in hook")

        service._worker_hook = boom
        service.submit_command("wexp", "main", _cmd("run-boom", "run", cursor=init_cursor))
        assert service.wait_idle("wexp/main", timeout=10.0)
        service._worker_hook = None
        boom_rec = store.get_command("wexp", "main", "run-boom")
        assert boom_rec is not None and boom_rec["status"] == "failed"
        assert gate.owner is None

        # Recover handles recompute intents (skipped) and uncommitted branches.
        store.put_command(
            "wexp",
            "main",
            "rc-intent",
            {
                "command_id": "rc-intent",
                "op": "recompute",
                "recompute_context": {"change": {}},
                "status": "accepted",
            },
            request_digest="d-rc",
            status="accepted",
        )
        store.put_command(
            "wexp",
            "main",
            "run-uncommitted",
            {
                "command_id": "run-uncommitted",
                "op": "run",
                "status": "running",
                "experiment_id": "wexp",
                "branch_id": "wexp/main",
                "commit_id": None,
                "version": 0,
                "cursor": init_cursor,
            },
            request_digest="d-un",
            status="running",
        )
        recovered = service.recover()
        ids = {r.command_id for r in recovered}
        assert "run-uncommitted" in ids
        assert "rc-intent" not in ids
        un_rec = next(r for r in recovered if r.command_id == "run-uncommitted")
        assert un_rec.detail["verified"] is True
        assert un_rec.detail["current"]["commit_id"] is None

        # Recover also handles pending_commands() StoreError gracefully.
        orig_pending = store.pending_commands
        store.pending_commands = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
            StoreError("storage_failure", "db error")
        )
        assert service.recover() == []
        store.pending_commands = orig_pending  # type: ignore[method-assign]
    finally:
        store.close()


def test_commands_cancel_already_completed_branch(tmp_path: Path) -> None:
    store, service, prepared, _gate = _setup_store_and_service(tmp_path, slots=2, exp_id="doneexp")
    try:
        session = open_session(prepared)
        commit = None
        version = 0
        while not session.done:
            tr = advance(session, unit="slot")
            session = tr.session
            rec = store.commit(
                {
                    "experiment_id": "doneexp",
                    "branch": "main",
                    "commit_id": commit,
                    "version": version,
                },
                tr,
            )
            commit = rec.commit_id
            version = rec.version
        # Cancel while settled succeeds with reason="cancelled".
        settled_cancel = service.submit_command(
            "doneexp",
            "main",
            _cmd("cancel-settled", "cancel", commit_id=commit, version=version),
        )
        assert settled_cancel.status == "cancelled"
        assert settled_cancel.detail["reason"] == "cancelled"

        # Separate completed branch rejects cancel via SessionError(session_finished).
        store.create_experiment("doneexp2", prepared)
        session2 = open_session(prepared)
        c2, v2 = None, 0
        while not session2.done:
            tr2 = advance(session2, unit="slot")
            session2 = tr2.session
            rec2 = store.commit(
                {"experiment_id": "doneexp2", "branch": "main", "commit_id": c2, "version": v2},
                tr2,
            )
            c2, v2 = rec2.commit_id, rec2.version
        fin2 = finish_session(session2, "completed")
        rec2 = store.commit(
            {"experiment_id": "doneexp2", "branch": "main", "commit_id": c2, "version": v2},
            fin2,
        )
        with pytest.raises(CommandError) as exc:
            service.submit_command(
                "doneexp2",
                "main",
                _cmd("cancel-done", "cancel", commit_id=rec2.commit_id, version=rec2.version),
            )
        assert exc.value.code == "session_finished"
    finally:
        store.close()


def test_commands_recompute_validation_rejections(tmp_path: Path) -> None:
    reset_default_service()
    store, _run = _build_engineering_store(tmp_path, exp_id="rv", slots=4)
    configure_default_service(store=store)
    try:
        # Non-mapping change rejected.
        body = _exec_body(store, "rv", change="bad", command_id="rv-bad-chg")  # type: ignore[arg-type]
        resp = _execute("rv", "main", body)
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "invalid_command"

        # Missing preview_digest rejected.
        source = {"detector": "hd", "slot_start": 1, "slot_stop": 2}
        change = {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
        resp = _execute(
            "rv",
            "main",
            _exec_body(store, "rv", change=change, source=source, command_id="rv-no-dig"),
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "invalid_command"

        # Stale preview_digest rejected with no side effects.
        resp = _execute(
            "rv",
            "main",
            _exec_body(
                store,
                "rv",
                change=change,
                source=source,
                preview_digest="bad" * 8,
                command_id="rv-stale",
            ),
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "stale_preview"

        # Window change missing windows array rejected.
        win_change = {
            "kind": "window",
            "channel": "hd",
            "window": {"name": "full", "start_s": 0.0, "stop_s": 20e-9},
        }
        win_preview = _preview("rv", "main", {**source, "change": win_change})
        resp = _execute(
            "rv",
            "main",
            _exec_body(
                store,
                "rv",
                change=win_change,
                source=source,
                preview=win_preview,
                command_id="rv-no-win",
            ),
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "invalid_command"

        # Query/layout change is not executable.
        q_change = {"kind": "query"}
        q_preview = _preview("rv", "main", {**source, "change": q_change})
        resp = _execute(
            "rv",
            "main",
            _exec_body(
                store,
                "rv",
                change=q_change,
                source=source,
                preview=q_preview,
                command_id="rv-query",
            ),
        )
        assert resp.status_code in (400, 409, 422)
        assert resp.json()["detail"]["code"] == "recompute_not_executable"

        # Verify no reports were created by any rejected command.
        assert store.list_reports("rv", "main") == []
    finally:
        reset_default_service()
        store.close()


def test_api_machine_and_prepare_body_rejections(tmp_path: Path) -> None:
    reset_default_service()
    store, _svc, _prepared, _gate = _setup_store_and_service(tmp_path, slots=2, exp_id="apiexp")
    configure_default_service(store=store)
    try:
        raw = _two_path_raw(2)
        # Missing design/project.
        resp = client.post("/network/experiments", json={"experiment_id": "x"})
        assert resp.status_code == 422
        assert resp.json()["detail"]["code"] == "invalid_request"

        # Invalid settings / overrides / model_choices.
        for field in ("settings", "overrides", "model_choices"):
            resp = client.post(
                "/network/experiments",
                json={"experiment_id": "x", "design": raw, field: "not-a-dict"},
            )
            assert resp.status_code == 422

        # Invalid machine specs.
        for machine, expected_code in (
            ("not-a-dict", "invalid_machine"),
            ({"machine_id": "m1", "extra": 1}, "invalid_machine"),
            ({"machine_id": "m1", "version": True}, "invalid_machine"),
            ({"machine_id": "m1", "version": 0}, "invalid_machine"),
            ({"machine_id": "missing-m", "version": 1}, "unknown_machine"),
            ({"spec": {}, "unknown_key": 1}, "invalid_machine"),
            ({"spec": "not-a-dict"}, "invalid_machine"),
        ):
            resp = client.post(
                "/network/experiments",
                json={"experiment_id": "m-test", "design": raw, "machine": machine},
            )
            assert resp.status_code in (400, 404, 422)
            assert resp.json()["detail"]["code"] == expected_code

        # Sanity: SessionError type imported cleanly for future worker branch checks.
        assert issubclass(SessionError, Exception)
    finally:
        reset_default_service()
        store.close()
