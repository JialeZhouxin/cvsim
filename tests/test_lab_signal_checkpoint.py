"""P8D D2: independent engineering state versioning, checkpoints and branch policies."""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import (
    LAB_STATE_VERSION,
    EngineeringLabError,
    deserialize_lab_state,
    estimate_lab_state_memory,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    serialize_lab_state,
)
from cvsim.lab.experiment_branch import BranchError, fork_branch
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.tdm.policy import PolicyError, normalize_control_policy
from cvsim.tdm.reference_field import ReferenceField
from cvsim.tdm.window_control import WindowControlError, freeze_boundary_controls

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
PERIOD = 40e-9
FULL_WINDOW = {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}


def _doc(
    *,
    slots: int = 8,
    driver_delay_s: float = 0.0,
    gain: float = 2.0,
    offset: float = 0.1,
) -> dict[str, Any]:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] in {"hd1", "hd2"}:
            inst["params"]["phi"] = 0.0
        if inst["id"] == "pm1":
            inst["params"]["theta"] = 0.0
    doc["project"]["run_defaults"]["acquisition_slots"] = slots
    doc["engineering"]["delivery"]["latency_s"] = 3e-9
    doc["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    graph = doc["signal_graph"]
    for dev in graph["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": gain, "offset": offset}
        elif dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
        elif dev["id"] == "drv":
            dev["params"] = {"delay_s": driver_delay_s, "hold": "slot_hold"}
        elif dev["id"] == "adc":
            dev["params"]["delivery_latency_s"] = 0.0
    return doc


def _settings(slots: int = 8) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }


def _state_summary(session: Any) -> dict[str, Any]:
    eng = session.engineering_state
    out: dict[str, Any] = {
        "phase": session.phase,
        "setting": session.setting_name,
        "setting_index": session.setting_index,
        "completed_slots": session.completed_slots,
        "settled": session.settled,
        "slot": session.run_state.slot,
        "event_index": session.run_state.event_index,
        "slot_open": session.run_state.slot_open,
        "rng_cursor": eng.state.rng_cursor if eng is not None else None,
        "last_random_key": eng.state.last_random_key if eng is not None else None,
    }
    if eng is not None:
        out["eng"] = {
            "slot": eng.state.slot,
            "pending_ideal": sorted(
                [int(k[0]), str(k[1]), float(v)] for k, v in eng.pending_ideal.items()
            ),
            "pending_windows": [
                (w.get("event_id"), w.get("value"), w.get("available_s"))
                for w in eng.pending_windows
            ],
            "delivered_window_ids": sorted(eng.delivered_window_ids),
            "pending_controls": [
                (
                    c.get("control_id"),
                    c.get("target_slot"),
                    c.get("target_instance"),
                    c.get("value"),
                    c.get("policy_version"),
                )
                for c in eng.pending_controls
            ],
            "applied_controls": [
                (
                    c.get("control_id"),
                    c.get("target_slot"),
                    c.get("target_instance"),
                    c.get("value"),
                )
                for c in eng.applied_controls
            ],
            "held": dict(eng.held_phase_increments),
            "frozen": (
                None
                if eng.frozen_slot_inputs is None
                else {
                    "slot": eng.frozen_slot_inputs.get("slot"),
                    "phase_increments": eng.frozen_slot_inputs.get("phase_increments"),
                    "lo_phases": eng.frozen_slot_inputs.get("lo_phases"),
                }
            ),
            "control_log_len": len(eng.control_log),
        }
    return out


def _commit(
    store: ExperimentStore, exp: str, branch_key: str, transition: Any, **extra: Any
) -> Any:
    branch = store.get_branch(branch_key, exp)
    return store.commit(
        {
            "experiment_id": exp,
            "branch_id": branch_key,
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
        **extra,
    )


def test_lab_state_v2_persists_signal_metadata_and_rejects_corruption() -> None:
    run = prepare_engineering_run(_doc(slots=4), _settings(4))
    state0 = initialize_lab_engineering_state(run)
    assert state0.version == LAB_STATE_VERSION == "lab_engineering_state_v2"
    session = open_session(run)
    for _ in range(2):
        tr = advance(session)
        session = tr.session
    state = session.engineering_state
    assert state.frozen_slot_inputs is not None
    assert state.frozen_slot_inputs["reference_fields"]["hd1"]
    extra = serialize_lab_state(state, run=run, session=session)
    assert extra["version"] == "lab_engineering_state_v2"
    assert extra["signal_plan_fingerprint"] == run.signal_plan.fingerprint
    assert extra["engineering_fingerprint"] == run.engineering_fingerprint
    assert extra["prepared_fingerprint"] == run.prepared.fingerprint
    assert extra["signal_graph"]["version"] == "signal_graph_v1"
    assert extra["random_process_position"]["rng_cursor"] == state.state.rng_cursor
    assert extra["random_process_position"]["last_random_key"] == state.state.last_random_key
    assert "delivered_window_ids" in extra["dedupe"]
    json.dumps(extra)
    restored = deserialize_lab_state(state.state.copy(), extra, run=run)
    assert restored.signal_graph == extra["signal_graph"]
    assert restored.signal_plan_fingerprint == run.signal_plan.fingerprint
    # D1 frozen reference fields are reconstructed into ReferenceField objects
    # and serialize back safely.
    refs = restored.frozen_slot_inputs["reference_fields"]
    assert isinstance(refs["hd1"], ReferenceField)
    assert refs["hd1"].power_w == pytest.approx(1e-3, rel=1e-12)
    assert refs["hd1"].phase == pytest.approx(0.0, abs=1e-12)
    again = serialize_lab_state(restored, run=run)
    json.dumps(again)
    assert again["frozen_slot_inputs"]["reference_fields"]["hd1"]["power_w"] == pytest.approx(1e-3)

    # Old v1 payload decodes with its original semantics and never invents
    # controls from absent history fields.
    legacy = copy.deepcopy(extra)
    legacy["version"] = "lab_engineering_state_v1"
    for key in (
        "signal_graph",
        "signal_plan_fingerprint",
        "engineering_fingerprint",
        "prepared_fingerprint",
        "random_process_position",
        "dedupe",
        "pending_windows",
        "delivered_window_ids",
        "pending_controls",
        "applied_controls",
        "overridden_controls",
        "held_phase_increments",
        "frozen_slot_inputs",
        "control_log",
    ):
        legacy.pop(key, None)
    old = deserialize_lab_state(state.state.copy(), legacy)
    assert old.version == "lab_engineering_state_v1"
    assert old.pending_windows == []
    assert old.pending_controls == []
    assert old.applied_controls == []
    assert old.held_phase_increments == {}
    assert old.frozen_slot_inputs is None
    assert old.signal_graph is None
    with pytest.raises(EngineeringLabError) as unknown:
        deserialize_lab_state(state.state.copy(), {"version": "lab_engineering_state_v9"})
    assert unknown.value.code == "unsupported_lab_state_version"

    # A v2 payload whose fingerprint/graph does not match the frozen run is
    # rejected instead of being resumed silently.
    bad_fp = copy.deepcopy(extra)
    bad_fp["signal_plan_fingerprint"] = "0" * 64
    with pytest.raises(EngineeringLabError) as mismatch:
        deserialize_lab_state(state.state.copy(), bad_fp, run=run)
    assert mismatch.value.code in {"signal_fingerprint_mismatch", "incompatible_lab_state"}
    bad_graph = copy.deepcopy(extra)
    bad_graph["signal_graph"]["devices"][0]["params"]["power_w"] = 2.0
    with pytest.raises(EngineeringLabError):
        deserialize_lab_state(state.state.copy(), bad_graph, run=run)

    # Historical archive and resident runtime state are billed separately.
    mem = estimate_lab_state_memory(state)
    assert mem["resident_bytes"] > 0 and mem["archive_bytes"] >= 0
    assert mem["total_bytes"] == mem["resident_bytes"] + mem["archive_bytes"]
    bigger = state.copy()
    bigger.progress["hd1"].archive_ids.append("block-0")
    mem_archive = estimate_lab_state_memory(bigger)
    assert mem_archive["archive_bytes"] > mem["archive_bytes"]
    assert mem_archive["resident_bytes"] == mem["resident_bytes"]
    more_resident = state.copy()
    more_resident.pending_controls.append(
        {
            "control_id": "c-extra",
            "target_slot": 9,
            "target_instance": "pm1",
            "target_param": "theta",
            "value": 0.1,
        }
    )
    mem_resident = estimate_lab_state_memory(more_resident)
    assert mem_resident["resident_bytes"] > mem["resident_bytes"]
    assert mem_resident["archive_bytes"] == mem["archive_bytes"]


def test_resume_between_window_delivery_and_phase_application(tmp_path: Path) -> None:
    # Subcase A: mid-slot after only one channel has been measured.
    run = prepare_engineering_run(_doc(slots=4), _settings(4))
    ref_session = open_session(run)
    ref_events: list[Any] = []
    while not ref_session.settled:
        tr = advance(ref_session, unit="event")
        ref_events.append((tr.records, tr.engineering, _state_summary(tr.session)))
        ref_session = tr.session

    store = ExperimentStore(tmp_path / "d2-mid.db")
    store.create_experiment("mid", run, engineering_run=run)
    session = open_session(run)
    saved = False
    reloaded = None
    records_after: list[Any] = []
    eng_after: list[Any] = []
    while not session.settled:
        tr = advance(session, unit="event")
        records_after.append(tr.records)
        eng_after.append(tr.engineering)
        session = tr.session
        if (
            not saved
            and session.run_state.slot_open
            and session.run_state.event_index == 4
            and session.engineering_state.pending_ideal
        ):
            _commit(store, "mid", "mid/main", tr)
            reloaded = store.load_committed("mid/main")
            assert reloaded.engineering_state.pending_ideal
            session = reloaded
            saved = True
    assert saved and reloaded is not None
    assert records_after == [item[0] for item in ref_events]
    assert eng_after == [item[1] for item in ref_events]
    assert _state_summary(session) == ref_events[-1][2]

    # Subcase B: checkpoint while slot-0 windows are pending delivery and a
    # slot-2 control is scheduled/issued but not yet applied.  Compare every
    # event with an uninterrupted run.
    run_delay = prepare_engineering_run(_doc(slots=7, driver_delay_s=120e-9), _settings(7))
    ref2 = open_session(run_delay)
    ref2_trace = []
    while not ref2.settled:
        tr = advance(ref2, unit="event")
        ref2_trace.append((tr.records, tr.engineering, _state_summary(tr.session)))
        ref2 = tr.session
    store2 = ExperimentStore(tmp_path / "d2-pending.db")
    store2.create_experiment("pend", run_delay, engineering_run=run_delay)
    session2 = open_session(run_delay)
    # Advance slot by slot to completed=2, committing after each closed slot.
    for _slot in range(2):
        tr = advance(session2)
        session2 = tr.session
        _commit(store2, "pend", "pend/main", tr)
    assert session2.engineering_state.pending_windows
    # Advance slot 2: boundary delivery schedules a pending control for slot 5.
    tr2 = advance(session2)
    session2 = tr2.session
    _commit(store2, "pend", "pend/main", tr2)
    assert any(c["target_slot"] == 5 for c in session2.engineering_state.pending_controls)
    assert session2.engineering_state.frozen_slot_inputs is not None
    reloaded2 = store2.load_committed("pend/main")
    frozen = reloaded2.engineering_state.frozen_slot_inputs
    assert isinstance(frozen["reference_fields"]["hd1"], ReferenceField)
    # Resume event by event and compare all remaining events against reference.
    tail_records: list[Any] = []
    tail_eng: list[Any] = []
    while not reloaded2.settled:
        tr = advance(reloaded2, unit="event")
        tail_records.append(tr.records)
        tail_eng.append(tr.engineering)
        reloaded2 = tr.session
    # Reference trace from the equivalent event boundary: replay from slot 0
    # event-by-event, skip the prefix matching the checkpoint commit.
    split = 0
    ref_prefix = open_session(run_delay)
    while not ref_prefix.settled:
        tr = advance(ref_prefix, unit="event")
        ref_prefix = tr.session
        split += 1
        if (
            ref_prefix.completed_slots == 3
            and ref_prefix.run_state.slot == 2
            and not ref_prefix.run_state.slot_open
            and ref_prefix.run_state.event_index == len(ref_prefix.setting.plan.events)
        ):
            break
    # The reference event records after that boundary match the resumed run.
    ref_tail_records = [item[0] for item in ref2_trace[split:]]
    ref_tail_eng = [item[1] for item in ref2_trace[split:]]
    assert tail_records == ref_tail_records
    assert tail_eng == ref_tail_eng
    assert _state_summary(reloaded2) == ref2_trace[-1][2]

    # Subcase C: checkpoint before and after the target phase gate (pm1) in
    # the slot where the scheduled control becomes effective (slot 5 for the
    # 120 ns driver delay, or slot 2 with zero delay).
    run_gate = prepare_engineering_run(_doc(slots=5, driver_delay_s=0.0), _settings(5))
    ref_gate = open_session(run_gate)
    ref_gate_trace = []
    while not ref_gate.settled:
        tr = advance(ref_gate, unit="event")
        ref_gate_trace.append((tr.records, tr.engineering, _state_summary(tr.session)))
        ref_gate = tr.session
    for boundary in ("before_pm", "after_pm"):
        store_g = ExperimentStore(tmp_path / f"d2-{boundary}.db")
        store_g.create_experiment("gate", run_gate, engineering_run=run_gate)
        session_g = open_session(run_gate)
        prefix: list[Any] = []
        done = False
        while not session_g.settled:
            tr = advance(session_g, unit="event")
            session_g = tr.session
            prefix.append((tr.records, tr.engineering))
            if (
                not done
                and int(session_g.run_state.slot) == 2
                and session_g.run_state.slot_open
                and session_g.run_state.event_index == (2 if boundary == "before_pm" else 3)
            ):
                _commit(store_g, "gate", "gate/main", tr)
                session_g = store_g.load_committed("gate/main")
                done = True
        assert done
        assert [p[0] for p in prefix] == [item[0] for item in ref_gate_trace[: len(prefix)]]
        assert [p[1] for p in prefix] == [item[1] for item in ref_gate_trace[: len(prefix)]]
        assert _state_summary(session_g) == ref_gate_trace[-1][2]

    # Subcase D: switching settings after a settled checkpoint resumes the
    # next setting cold and matches an uninterrupted two-setting session.
    multi_doc = json.loads((P8 / "four_way_shared_lo.json").read_text(encoding="utf-8"))
    multi_doc.pop("note", None)
    multi_settings = _settings(2)
    multi_settings["quadratures"] = ["x", "p"]
    two_run = prepare_engineering_run(
        multi_doc["project"], multi_settings, None, None, multi_doc["engineering"]
    )
    assert len(two_run.prepared.setting_runs) == 2
    ref_multi = open_session(two_run)
    ref_multi_trace = []
    while not ref_multi.settled or ref_multi.setting_index == 0:
        if ref_multi.settled and ref_multi.setting_index == 1:
            break
        tr = advance(ref_multi, unit="slot")
        ref_multi_trace.append((tr.records, tr.engineering, _state_summary(tr.session)))
        ref_multi = tr.session
        if ref_multi.settled and ref_multi.setting_index == 1:
            break
    store_m = ExperimentStore(tmp_path / "d2-settings.db")
    store_m.create_experiment("multi", two_run, engineering_run=two_run)
    session_m = open_session(two_run)
    prefix_m = []
    while session_m.setting_index == 0 and not session_m.settled:
        tr = advance(session_m, unit="slot")
        prefix_m.append((tr.records, tr.engineering))
        session_m = tr.session
    # Store the settled session as a checkpoint.
    from cvsim.lab.experiment_session import Transition

    settled_transition = Transition(
        session=session_m,
        kind="checkpoint",
        setting=session_m.setting_name,
        slot=session_m.run_state.slot,
        event_index=session_m.run_state.event_index,
        slot_open=session_m.run_state.slot_open,
        completed_slots=session_m.completed_slots,
        phase=session_m.phase,
        records=(),
        moment_results=(),
        retained=session_m.last_retained,
        finalized=session_m.finalized,
    )
    _commit(store_m, "multi", "multi/main", settled_transition)
    session_m = store_m.load_committed("multi/main")
    # Start setting 1 from the reloaded settled checkpoint.
    while True:
        if session_m.phase in ("completed", "cancelled"):
            break
        if session_m.setting_index >= 1 and session_m.settled:
            break
        tr = advance(session_m, unit="slot")
        prefix_m.append((tr.records, tr.engineering))
        session_m = tr.session
    assert session_m.setting_index == 1
    assert [p[0] for p in prefix_m] == [item[0] for item in ref_multi_trace[: len(prefix_m)]]
    assert [p[1] for p in prefix_m] == [item[1] for item in ref_multi_trace[: len(prefix_m)]]
    assert _state_summary(session_m) == ref_multi_trace[-1][2]


def test_window_fanout_checkpoint_resume_retry_and_state_roundtrip(
    tmp_path: Path,
) -> None:
    from test_lab_engineering_feedback import _fanout_doc

    from cvsim.lab.engineering_run import deliver_due_window_events

    doc = _fanout_doc(with_adc=True)
    run = prepare_engineering_run(doc, _settings(6))
    ref_session = open_session(run)
    ref_transitions = []
    for _ in range(6):
        transition = advance(ref_session)
        ref_transitions.append(transition)
        ref_session = transition.session

    store = ExperimentStore(tmp_path / "fanout-ckpt.db")
    store.create_experiment("fo", run, engineering_run=run)
    session = open_session(run)
    for _ in range(2):
        transition = advance(session)
        session = transition.session
        _commit(store, "fo", "fo/main", transition)
    # Retry the same slot-2 delivery boundary twice: two controls for the
    # slot-0 window (one per binding), never duplicated on replay.
    state_once, delivered_once = deliver_due_window_events(
        session.engineering_state, 80e-9, run=run, issuance_slot=2
    )
    hd1_event = next(
        item
        for item in delivered_once
        if item["channel"] == "hd1" and item["window_name"] == "full"
    )
    assert len(hd1_event["control_ids"]) == 2
    assert len(state_once.pending_controls) == 2
    state_twice, delivered_twice = deliver_due_window_events(
        state_once, 80e-9, run=run, issuance_slot=2
    )
    assert delivered_twice == []
    assert state_twice.pending_controls == state_once.pending_controls
    assert state_twice.control_log == state_once.control_log
    # v2 state round trip keeps both pending controls and binding identities.
    extra = json.loads(json.dumps(serialize_lab_state(state_once, run=run)))
    restored_state = deserialize_lab_state(state_once.state.copy(), extra, run=run)
    assert restored_state.pending_controls == state_once.pending_controls
    assert restored_state.pending_windows == state_once.pending_windows

    # Advance slot 2, commit the checkpoint where pm1 is applied and pm2 is
    # still in flight, then resume event by event.
    transition2 = advance(session)
    session = transition2.session
    _commit(store, "fo", "fo/main", transition2)
    eng = session.engineering_state
    applied_pm1 = [
        c
        for c in eng.applied_controls
        if c["target_instance"] == "pm1" and c["target_slot"] == 2
    ]
    pending_pm2 = [
        c for c in eng.pending_controls if c["target_instance"] == "pm2"
    ]
    assert len(applied_pm1) == 1
    assert len(pending_pm2) == 1 and pending_pm2[0]["target_slot"] == 3
    pending_id = pending_pm2[0]["control_id"]
    assert set(eng.held_phase_increments) == {"pm1.theta"}
    reloaded = store.load_committed("fo/main")
    reloaded_eng = reloaded.engineering_state
    assert set(reloaded_eng.held_phase_increments) == {"pm1.theta"}
    assert reloaded_eng.frozen_slot_inputs["phase_increments"] == {
        "pm1.theta": pytest.approx(applied_pm1[0]["value"], abs=1e-12)
    }
    assert [
        c["control_id"]
        for c in reloaded_eng.pending_controls
        if c["target_instance"] == "pm2"
    ] == [pending_id]
    # Continuing from the checkpoint matches the uninterrupted slot-by-slot run.
    for index in range(3, 6):
        tr = advance(reloaded)
        reloaded = tr.session
        assert tr.records == ref_transitions[index].records
        assert tr.engineering == ref_transitions[index].engineering
    assert _state_summary(reloaded) == _state_summary(ref_transitions[5].session)
    final_eng = reloaded.engineering_state
    assert "pm2.theta" in final_eng.held_phase_increments
    fanout_controls = [
        c
        for c in final_eng.applied_controls
        if c["source_event_id"] == hd1_event["event_id"]
    ]
    assert {(c["target_instance"], c["target_slot"]) for c in fanout_controls} == {
        ("pm1", 2),
        ("pm2", 3),
    }


def test_fork_preserves_queued_phase(tmp_path: Path) -> None:
    doc = _doc(slots=8, driver_delay_s=120e-9, gain=2.0, offset=0.1)
    run = prepare_engineering_run(doc, _settings(8))
    store = ExperimentStore(tmp_path / "d2-fork.db")
    store.create_experiment("forkp", run, engineering_run=run)
    session = open_session(run)
    # Slot 2 boundary issued a control for target slot 5 with old gain 2.0.
    for _ in range(3):
        tr = advance(session)
        session = tr.session
        _commit(store, "forkp", "forkp/main", tr)
    queued = [
        c for c in session.engineering_state.pending_controls if c["target_slot"] == 5
    ]
    assert len(queued) == 1
    old_ctrl = copy.deepcopy(queued[0])
    assert old_ctrl["gain"] == pytest.approx(2.0)
    assert old_ctrl["offset"] == pytest.approx(0.1)
    parent_head = store.get_branch("forkp/main")
    parent_session_before = _state_summary(store.load_committed("forkp/main"))
    child = fork_branch(
        {"experiment_id": "forkp", "branch_id": "forkp/main", "commit_id": "HEAD"},
        policy_patch={"controls": {"pm1.theta": {"gain": 5.0, "offset": -0.2}}},
        random_policy="same",
        store=store,
        branch_name="child",
    )
    assert child.parent_commit_id == parent_head["commit_id"]
    assert child.policy["effective_from_slot"] == 3
    assert child.policy_version
    assert child.metadata["parent_commit_id"] == parent_head["commit_id"]
    assert child.metadata["random_policy"] == "same"
    assert child.metadata["policy_version"] == child.policy_version
    # Parent untouched by fork.
    assert store.get_branch("forkp/main")["commit_id"] == parent_head["commit_id"]
    assert _state_summary(store.load_committed("forkp/main")) == parent_session_before
    child_session = store.load_committed(child.branch_id, child.commit_id)
    # Already queued instruction keeps its old issued value/policy in child.
    queued_child = [
        c for c in child_session.engineering_state.pending_controls if c["target_slot"] == 5
    ]
    assert queued_child == [old_ctrl]
    # Newly delivered window in slot 3 (source slot 1) is issued under the new
    # policy and targets a different slot (6); it never rewrites target 5.
    tr_child = advance(child_session)
    child_session = tr_child.session
    _commit(store, "forkp", child.branch_id, tr_child)
    new_ctrl = [
        c for c in child_session.engineering_state.pending_controls if c["target_slot"] == 6
    ]
    assert len(new_ctrl) == 1
    assert new_ctrl[0]["gain"] == pytest.approx(5.0)
    assert new_ctrl[0]["offset"] == pytest.approx(-0.2)
    assert new_ctrl[0]["policy_version"] == child.policy_version
    still_old = [
        c for c in child_session.engineering_state.pending_controls if c["target_slot"] == 5
    ]
    assert still_old == [old_ctrl]
    # Continue parent and child to slot 7.  Slot 5 uses the old queued control
    # in both branches; slot 6 uses the divergent policy only in the child.
    parent_session = store.load_committed("forkp/main")
    parent_records: list[Any] = []
    child_records: list[Any] = []
    for _ in range(4):
        tp = advance(parent_session)
        parent_session = tp.session
        _commit(store, "forkp", "forkp/main", tp)
        parent_records.extend(tp.records)
        tc = advance(child_session)
        child_session = tc.session
        _commit(store, "forkp", child.branch_id, tc)
        child_records.extend(tc.records)
    def hd2(records: list[dict[str, Any]], slot: int) -> float:
        return float(
            next(
                r["value"]
                for r in records
                if r.get("op") == "homodyne"
                and r.get("instance") == "hd2"
                and int(r.get("slot", -1)) == slot
            )
        )
    # Slot 5 same old control value -> identical optical readout.
    assert hd2(child_records, 5) == pytest.approx(hd2(parent_records, 5), abs=1e-12)
    # Slot 6 new policy changes the actual optical readout, not just logs.
    assert hd2(child_records, 6) != pytest.approx(hd2(parent_records, 6), abs=1e-9)
    # A second branch with a different target value remains isolated.
    child_b = fork_branch(
        {
            "experiment_id": "forkp",
            "branch_id": "forkp/main",
            "commit_id": parent_head["commit_id"],
        },
        policy_patch={"controls": {"pm1.theta": {"gain": 9.0, "offset": 0.0}}},
        random_policy="same",
        store=store,
        branch_name="child-b",
    )
    b_session = store.load_committed(child_b.branch_id, child_b.commit_id)
    b_pending = [
        c for c in b_session.engineering_state.pending_controls if c["target_slot"] == 5
    ]
    assert b_pending == [old_ctrl]
    # Different target policy on an engineering binding is validated against
    # the signal plan, not native plan.feedforward.
    assert run.prepared.setting_runs[0].plan.feedforward == ()
    normalize_control_policy(
        {"controls": {"pm1.theta": {"gain": 3.0}}},
        run.prepared.setting_runs[0].plan,
        effective_from_slot=0,
        engineering_run=run,
    )
    with pytest.raises(PolicyError) as bad_target:
        normalize_control_policy(
            {"controls": {"nope.theta": {"gain": 3.0}}},
            run.prepared.setting_runs[0].plan,
            effective_from_slot=0,
            engineering_run=run,
        )
    assert bad_target.value.code == "unsupported_policy_target"
    # An unknown engineering binding is also rejected by fork_branch.
    with pytest.raises(BranchError) as bad_fork:
        fork_branch(
            {"experiment_id": "forkp", "branch_id": "forkp/main", "commit_id": "HEAD"},
            policy_patch={"controls": {"nope.theta": {"gain": 1.0}}},
            store=store,
            branch_name="bad-target",
        )
    assert bad_fork.value.code == "unsupported_policy_target"


def test_policy_effective_at_issuance_and_late_commands(tmp_path: Path) -> None:
    doc = _doc(slots=6, driver_delay_s=120e-9)
    run = prepare_engineering_run(doc, _settings(6))
    # Policy effective from slot 4 does not affect a control issued at slot 3.
    session = open_session(run)
    for _ in range(3):
        session = advance(session).session
    state = session.run_state.copy()
    from cvsim.tdm.policy import apply_policy_to_state

    policy = normalize_control_policy(
        {"controls": {"pm1.theta": {"gain": 7.0, "offset": 0.0}}},
        run.prepared.setting_runs[0].plan,
        effective_from_slot=4,
        engineering_run=run,
    )
    state = apply_policy_to_state(state, policy)
    session = dataclasses.replace(session, run_state=state)
    # Advance slot 3: boundary at 120 ns issues control from slot 1 under the
    # policy because issuance slot 3 < effective_from_slot 4 -> old gain.
    tr = advance(session)
    pending = tr.session.engineering_state.pending_controls
    assert pending and all(c["gain"] == pytest.approx(2.0) for c in pending)
    # Boundary slot 4 issues control under new gain 7.0.
    tr2 = advance(tr.session)
    issued_new = [
        c
        for c in tr2.session.engineering_state.pending_controls
        if c["gain"] == pytest.approx(7.0)
    ]
    assert issued_new
    # Late control targets a past slot: freeze must reject without mutating the
    # caller's state.
    state_now = initialize_lab_engineering_state(run)
    from cvsim.tdm.window_control import schedule_window_control

    binding = dict(run.signal_plan.window_control_bindings[0])
    binding["period_s"] = PERIOD
    delivered = {
        "event_id": "ev-late",
        "slot": 0,
        "channel": "hd1",
        "window_name": "full",
        "window": 0.25,
        "value": 0.25,
        "valid": True,
        "triggers_control": True,
        "binding_id": "b_phase",
        "available_s": 40e-9,
    }
    late_ctrl = schedule_window_control(binding, delivered).to_dict()
    late_ctrl["target_slot"] = 1
    state_now.pending_controls.append(late_ctrl)
    before = serialize_lab_state(state_now)
    with pytest.raises(WindowControlError) as late:
        freeze_boundary_controls(
            state_now.pending_controls,
            slot=2,
            period_s=PERIOD,
            held=state_now.held_phase_increments,
        )
    assert late.value.code == "control_arrives_late"
    assert serialize_lab_state(state_now) == before


def test_fingerprint_corruption_write_interruption_and_command_retry(tmp_path: Path) -> None:
    run = prepare_engineering_run(_doc(slots=4, driver_delay_s=120e-9), _settings(4))
    db = tmp_path / "d2-atomic.db"
    store = ExperimentStore(db)
    store.create_experiment("atom", run, engineering_run=run)
    session = open_session(run)
    tr0 = advance(session)
    session = tr0.session
    receipt1 = store.commit(
        {
            "experiment_id": "atom",
            "branch_id": "atom/main",
            "commit_id": None,
            "version": 0,
        },
        tr0,
        {"command_id": "cmd-0", "request_digest": "digest-0"},
    )
    assert receipt1.version == 1
    # Same command retry returns the original commit receipt with no new rows.
    stats_before = store.stats()
    again = store.commit(
        {
            "experiment_id": "atom",
            "branch_id": "atom/main",
            "commit_id": None,
            "version": None,
        },
        tr0,
        {"command_id": "cmd-0", "request_digest": "digest-0"},
    )
    assert again.commit_id == receipt1.commit_id
    assert store.stats() == stats_before
    with pytest.raises(StoreError) as conflict:
        store.commit(
            {"experiment_id": "atom", "branch_id": "atom/main", "commit_id": None, "version": None},
            tr0,
            {"command_id": "cmd-0", "request_digest": "different"},
        )
    assert conflict.value.code == "command_conflict"
    # Simulate a write interruption after arrays/results are inserted but
    # before the branch head updates: the commit must roll back and resume from
    # the last complete checkpoint.
    tr1 = advance(session)
    session1 = tr1.session
    calls = {"n": 0}

    def fail_before_head(stage: str, _info: Any) -> None:
        if stage == "before_head_update" and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("power loss")

    store._fault_hook = fail_before_head  # type: ignore[method-assign]
    with pytest.raises(StoreError) as interrupted:
        store.commit(
            {
                "experiment_id": "atom",
                "branch_id": "atom/main",
                "commit_id": receipt1.commit_id,
                "version": 1,
            },
            tr1,
        )
    assert interrupted.value.code == "fault_injected"
    assert store.get_branch("atom/main")["commit_id"] == receipt1.commit_id
    assert store.stats()["commits"] == stats_before["commits"]
    store._fault_hook = lambda stage, info: None  # type: ignore[method-assign]
    # Retry the same transition from the restored last complete checkpoint.
    restored = store.load_committed("atom/main")
    assert _state_summary(restored) == _state_summary(tr0.session)
    tr1_retry = advance(restored)
    assert tr1_retry.records == tr1.records
    assert tr1_retry.engineering == tr1.engineering
    receipt2 = store.commit(
        {
            "experiment_id": "atom",
            "branch_id": "atom/main",
            "commit_id": receipt1.commit_id,
            "version": 1,
        },
        tr1_retry,
    )
    assert receipt2.version == 2
    # Lost reply after durable commit: retry same command returns existing
    # receipt; state keeps the valid queued instruction once.
    tr2 = advance(tr1_retry.session)
    calls2 = {"n": 0}

    def fail_after_commit(stage: str, _info: Any) -> None:
        if stage == "after_commit" and calls2["n"] == 0:
            calls2["n"] += 1
            raise RuntimeError("reply lost")

    store._fault_hook = fail_after_commit  # type: ignore[method-assign]
    with pytest.raises(StoreError) as lost:
        store.commit(
            {
                "experiment_id": "atom",
                "branch_id": "atom/main",
                "commit_id": receipt2.commit_id,
                "version": 2,
            },
            tr2,
            {"command_id": "cmd-2", "request_digest": "digest-2"},
        )
    assert lost.value.details.get("committed") is True
    store._fault_hook = lambda stage, info: None  # type: ignore[method-assign]
    retry = store.commit(
        {"experiment_id": "atom", "branch_id": "atom/main", "commit_id": None, "version": None},
        tr2,
        {"command_id": "cmd-2", "request_digest": "digest-2"},
    )
    assert retry.version == 3
    loaded = store.load_committed("atom/main")
    assert _state_summary(loaded) == _state_summary(tr2.session)
    # Tamper with the persisted signal plan fingerprint while recomputing the
    # envelope digest: decode must still reject the inconsistent snapshot.
    commit_row = store._execute(
        "SELECT * FROM commits WHERE commit_id=?", (retry.commit_id,)
    ).fetchone()
    meta = json.loads(commit_row["checkpoint_meta_json"])
    meta["signal_plan_fingerprint"] = "f" * 64
    from cvsim.tdm.checkpoint import _hash_json

    digest = _hash_json(meta)
    store._execute(
        "UPDATE commits SET checkpoint_meta_json=?, checkpoint_digest=? WHERE commit_id=?",
        (json.dumps(meta), digest, retry.commit_id),
    )
    with pytest.raises(StoreError) as corrupt:
        store.load_committed("atom/main")
    assert corrupt.value.code == "corrupted_commit"
    store.close()
    # Reopen database and verify the last valid ancestor is reported.
    store2 = ExperimentStore(db)
    report = store2.verify_branch("atom/main")
    assert report["ok"] is False
    assert report["last_valid_commit_id"] == receipt2.commit_id
    store2.close()
