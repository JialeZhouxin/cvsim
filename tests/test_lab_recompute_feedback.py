"""P7B future-policy branching and engineering readout feedback tests (B3)."""

from __future__ import annotations

import copy
import dataclasses
import json
import math
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    initialize_lab_engineering_state,
    prepare_engineering_run,
)
from cvsim.lab.experiment_analysis import resolve_analysis_source
from cvsim.lab.experiment_branch import BranchError, fork_branch
from cvsim.lab.experiment_recompute import plan_recompute, recompute_readout
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.engineering import EngineeringError, parse_engineering
from cvsim.tdm.network_io import parse_design
from cvsim.tdm.policy import apply_policy_to_state

P4 = Path(__file__).resolve().parent / "fixtures" / "p4"
P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9
POLICY_PATCH = {"controls": {"hd_i.phi": {"gain": 3.0, "offset": 0.0}}}


def _ff_raw(slots: int = 5) -> dict[str, Any]:
    raw = json.loads((P4 / "feedforward_v1.json").read_text(encoding="utf-8"))
    project = raw.get("project", raw)
    project["run_defaults"]["acquisition_slots"] = slots
    return project


def _ff_prepared(slots: int = 5):
    return prepare_run(parse_design(_ff_raw(slots)), {})


def _make_ff_store(tmp_path: Path, *, committed: int = 2, slots: int = 5, exp_id: str = "ff"):
    prepared = _ff_prepared(slots)
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, prepared)
    session = open_session(prepared)
    for _ in range(committed):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", exp_id)
        store.commit(
            {
                "experiment_id": exp_id,
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    return store, prepared


def _commit_branch(store: ExperimentStore, exp_id: str, branch_id: str, transition) -> None:
    branch = store.get_branch(branch_id, exp_id)
    store.commit(
        {
            "experiment_id": exp_id,
            "branch_id": branch_id,
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
    )


def _norm_control(ctrl: Any) -> dict[str, Any]:
    if dataclasses.is_dataclass(ctrl):
        ctrl = dataclasses.asdict(ctrl)
    elif not isinstance(ctrl, dict):
        ctrl = dict(vars(ctrl))
    return {
        "target_slot": int(ctrl["target_slot"]),
        "target_instance": str(ctrl["target_instance"]),
        "target_param": str(ctrl["target_param"]),
        "value": float(ctrl["value"]),
        "effective_slot": int(ctrl.get("effective_slot", ctrl["target_slot"])),
    }


def _pending_controls(session) -> list[dict[str, Any]]:
    return [
        _norm_control(item)
        for item in getattr(session.run_state, "pending_controls", ()) or ()
    ]


def _record_summary(records) -> list[dict[str, Any]]:
    out = []
    for rec in records:
        payload = rec.get("payload") if isinstance(rec, dict) and "payload" in rec else rec
        if not isinstance(payload, dict):
            continue
        out.append(
            {
                "instance": payload.get("instance"),
                "op": payload.get("op"),
                "slot": payload.get("slot"),
                "value": payload.get("value"),
            }
        )
    return out


def _approx_equal(a: Any, b: Any, tol: float = 1e-12) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        if a is None or b is None:
            return a is b
        return abs(float(a) - float(b)) <= tol * max(1.0, abs(float(a)), abs(float(b)))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_approx_equal(a[k], b[k], tol) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_approx_equal(x, y, tol) for x, y in zip(a, b, strict=True))
    return a == b


def _slot_trace(session, slots: int):
    """Advance slot by slot, returning serialized records and pending controls."""
    trace = []
    for _ in range(slots):
        if session.settled:
            break
        transition = advance(session)
        session = transition.session
        trace.append(
            {
                "kind": transition.kind,
                "slot": int(transition.slot),
                "completed_slots": int(transition.completed_slots),
                "records": _record_summary(transition.records),
                "pending_controls": _pending_controls(session),
            }
        )
    return session, trace


def _event_trace(session, max_events: int = 200):
    trace = []
    for _ in range(max_events):
        if session.settled or session.phase in ("completed", "cancelled", "settled"):
            break
        transition = advance(session, unit="event")
        session = transition.session
        trace.append(
            {
                "kind": transition.kind,
                "slot": int(transition.slot) if transition.slot is not None else None,
                "event_index": int(transition.event_index)
                if transition.event_index is not None
                else None,
                "completed_slots": int(transition.completed_slots),
                "records": _record_summary(transition.records),
                "pending_controls": _pending_controls(session),
            }
        )
    return session, trace


def test_native_policy_branch_prefix_and_first_instruction(tmp_path: Path) -> None:
    store, prepared = _make_ff_store(tmp_path, committed=2, slots=5)
    head_parent = store.get_branch("ff/main")
    child = fork_branch(
        {"experiment_id": "ff", "branch_id": "ff/main", "commit_id": "HEAD"},
        policy_patch={"controls": {"hd_i.phi": {"gain": 3.0, "offset": 0.0}}},
        random_policy="same",
        store=store,
        branch_name="child",
    )
    assert child.policy is not None
    assert child.policy["effective_from_slot"] == 2
    assert child.policy["controls"]["hd_i.phi"] == {"gain": 3.0, "offset": 0.0}
    assert child.policy_version
    assert child.start_commit_id == head_parent["commit_id"]
    # Parent stays untouched: only main and child exist and main head is unchanged.
    assert store.get_branch("ff/main")["commit_id"] == head_parent["commit_id"]
    assert sorted(b["branch"] for b in store.list_branches("ff")) == ["child", "main"]

    # B1 preview agrees with the branch: first affected slot 2, checkpoint 2.
    preview = plan_recompute(
        store,
        {"experiment_id": "ff", "branch": "main", "slot_start": 2, "slot_stop": 3},
        {
            "kind": "policy",
            "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0, "offset": 0.0}}},
            "effective_from_slot": 2,
            "random_policy": "same",
        },
    )
    assert preview.execution == "branch"
    assert preview.requires_new_branch is True
    assert preview.first_affected_slot == 2
    assert preview.checkpoint_slot == 2
    assert preview.output_range == (2, 5)
    assert preview.pairing["paired"] is True

    parent_session = store.load_committed("ff/main", "HEAD")
    child_session = store.load_committed(child.branch_id, child.commit_id)
    parent_session, parent_first = _slot_trace(parent_session, 1)
    child_session, child_first = _slot_trace(child_session, 1)
    # Before the new policy generates a new control instruction, records match.
    assert parent_first[0]["records"] == child_first[0]["records"]
    # Already queued controls (target slot 3, generated before the fork) are
    # identical in parent and child: the new policy is not retroactive.
    queued_parent = {
        (c["target_slot"], c["target_instance"], c["target_param"]): c
        for c in parent_first[0]["pending_controls"]
        if c["target_slot"] == 3
    }
    queued_child = {
        (c["target_slot"], c["target_instance"], c["target_param"]): c
        for c in child_first[0]["pending_controls"]
        if c["target_slot"] == 3
    }
    assert queued_parent == queued_child and queued_parent
    # First new instruction: target slot 4 hd_i.phi = 3.0 * hy(slot2) vs 2.0.
    hy_slot2 = next(
        r["value"]
        for r in child_first[0]["records"]
        if r["instance"] == "hy" and r["op"] == "homodyne"
    )
    new_phi = next(
        c
        for c in child_first[0]["pending_controls"]
        if c["target_slot"] == 4 and c["target_instance"] == "hd_i"
    )
    old_phi = next(
        c
        for c in parent_first[0]["pending_controls"]
        if c["target_slot"] == 4 and c["target_instance"] == "hd_i"
    )
    assert new_phi["value"] == pytest.approx(3.0 * hy_slot2, abs=1e-12)
    assert old_phi["value"] == pytest.approx(2.0 * hy_slot2, abs=1e-12)
    assert new_phi["value"] != pytest.approx(old_phi["value"], abs=1e-9)
    # The disp control gain is unchanged (0.5), so its queued value matches.
    new_alpha = next(
        c
        for c in child_first[0]["pending_controls"]
        if c["target_slot"] == 4 and c["target_instance"] == "disp"
    )
    old_alpha = next(
        c
        for c in parent_first[0]["pending_controls"]
        if c["target_slot"] == 4 and c["target_instance"] == "disp"
    )
    assert new_alpha["value"] == pytest.approx(old_alpha["value"], abs=1e-12)

    # Continue both branches to the end and commit the child transitions.
    child_records = list(child_first[0]["records"])
    parent_records = list(parent_first[0]["records"])
    while not child_session.settled or not parent_session.settled:
        if not parent_session.settled:
            parent_session, trace = _slot_trace(parent_session, 1)
            for item in trace:
                parent_records.extend(item["records"])
        if not child_session.settled:
            transition = advance(child_session)
            child_session = transition.session
            _commit_branch(store, "ff", child.branch_id, transition)
            child_records.extend(_record_summary(transition.records))
    by_key_child = {(r["slot"], r["instance"], r["op"]): r["value"] for r in child_records}
    by_key_parent = {(r["slot"], r["instance"], r["op"]): r["value"] for r in parent_records}
    # Slots before the effect are identical; the slot-4 hd_i readout changes.
    for key, value in by_key_parent.items():
        slot = key[0]
        if slot <= 3:
            assert by_key_child[key] == pytest.approx(value, abs=1e-15)
    assert by_key_child[(4, "hd_i", "homodyne")] != pytest.approx(
        by_key_parent[(4, "hd_i", "homodyne")], abs=1e-9
    )
    # Other detectors at slot 4 (unaffected by the phase target) stay equal.
    assert by_key_child[(4, "hy", "homodyne")] == pytest.approx(
        by_key_parent[(4, "hy", "homodyne")], abs=1e-12
    )
    # Child committed history is loadable and carries the branch policy.
    reloaded = store.load_committed(child.branch_id, "HEAD")
    assert reloaded.run_state.control_policy is not None
    assert reloaded.run_state.control_policy["controls"]["hd_i.phi"]["gain"] == 3.0


def test_native_policy_branch_matches_segmented_reference_event_by_event(
    tmp_path: Path,
) -> None:
    store, prepared = _make_ff_store(tmp_path, committed=2, slots=5)
    child = fork_branch(
        {"experiment_id": "ff", "branch_id": "ff/main", "commit_id": "HEAD"},
        policy_patch={"controls": {"hd_i.phi": {"gain": 3.0, "offset": 0.0}}},
        random_policy="same",
        store=store,
        branch_name="child",
    )
    # Strict reference from slot 0: run the prefix under the original policy,
    # switch to the new policy at the fork boundary, then continue event by
    # event. This is the segmented policy (old prefix, new suffix).
    reference_session = open_session(prepared)
    for _ in range(2):
        reference_session = advance(reference_session).session
    reference_session = dataclasses.replace(
        reference_session,
        run_state=apply_policy_to_state(reference_session.run_state, child.policy),
        identity=reference_session.identity + ":reference",
    )
    _, reference_trace = _event_trace(reference_session)
    child_session = store.load_committed(child.branch_id, child.commit_id)
    child_session, child_trace = _event_trace(child_session)
    assert len(child_trace) == len(reference_trace)
    assert len(reference_trace) % 3 == 0
    for offset, child_event in enumerate(child_trace):
        ref_event = reference_trace[offset]
        assert child_event["slot"] == ref_event["slot"]
        assert child_event["completed_slots"] == ref_event["completed_slots"]
        assert child_event["event_index"] == ref_event["event_index"]
        assert _approx_equal(child_event["records"], ref_event["records"]), offset
        assert _approx_equal(
            child_event["pending_controls"], ref_event["pending_controls"]
        ), offset

    # Parent without the policy diverges in the final readout but matches the
    # reference on all earlier events; the reference is strict.
    parent_session = store.load_committed("ff/main", "HEAD")
    _, parent_trace = _event_trace(parent_session)
    assert len(parent_trace) == len(child_trace)
    child_records = [r for e in child_trace for r in e["records"]]
    parent_records = [r for e in parent_trace for r in e["records"]]
    child_hd = next(
        r for r in child_records if r["slot"] == 4 and r["instance"] == "hd_i"
    )
    parent_hd = next(
        r for r in parent_records if r["slot"] == 4 and r["instance"] == "hd_i"
    )
    assert child_hd["value"] != pytest.approx(parent_hd["value"], abs=1e-9)


def test_explicit_future_effective_slot_replays_old_policy(tmp_path: Path) -> None:
    store, prepared = _make_ff_store(tmp_path, committed=1, slots=7, exp_id="ff7")
    parent_head = store.get_branch("ff7/main")
    child = fork_branch(
        {"experiment_id": "ff7", "branch_id": "ff7/main", "commit_id": "HEAD"},
        policy_patch={
            "controls": {"hd_i.phi": {"gain": 3.0, "offset": 0.0}},
            "effective_from_slot": 3,
        },
        random_policy="same",
        store=store,
        branch_name="child",
    )
    assert child.policy["effective_from_slot"] == 3

    # B1 preview: checkpoint at completed=1, replay prefix [1, 3), new policy
    # from slot 3; output range [3, 7).
    preview = plan_recompute(
        store,
        {
            "experiment_id": "ff7",
            "branch": "main",
            "commit_id": parent_head["commit_id"],
            "slot_start": 1,
            "slot_stop": 2,
        },
        {
            "kind": "policy",
            "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0, "offset": 0.0}}},
            "effective_from_slot": 3,
        },
    )
    assert preview.execution == "branch"
    assert preview.checkpoint_slot == 1
    assert preview.first_affected_slot == 3
    assert preview.replay_prefix_range == (1, 3)
    assert preview.recompute_range == (3, 7)
    assert preview.output_range == (3, 7)

    # Strict reference from slot 0 with the same segmented policy: controls
    # targeting slots below 3 use the old gain, controls targeting slot 3 and
    # above use the new gain. The policy resolution is target-slot based.
    reference_session = open_session(prepared)
    reference_session = dataclasses.replace(
        reference_session,
        run_state=apply_policy_to_state(reference_session.run_state, child.policy),
        identity=reference_session.identity + ":reference",
    )
    _, reference_trace = _event_trace(reference_session, max_events=400)
    child_session = store.load_committed(child.branch_id, child.commit_id)
    child_session, child_trace = _event_trace(child_session, max_events=400)
    # Every slot in this fixture emits the same number of events.
    assert len(reference_trace) % 7 == 0
    total_events_per_slot = len(reference_trace) // 7
    assert len(child_trace) == 6 * total_events_per_slot
    # Child replays slot 1 and 2 from the checkpoint and matches the reference
    # event by event for all remaining slots.
    for offset, child_event in enumerate(child_trace):
        ref_event = reference_trace[total_events_per_slot + offset]
        assert child_event["slot"] == ref_event["slot"]
        assert child_event["completed_slots"] == ref_event["completed_slots"]
        assert _approx_equal(child_event["records"], ref_event["records"]), offset
        assert _approx_equal(
            child_event["pending_controls"], ref_event["pending_controls"]
        ), offset

    child_records = [r for e in child_trace for r in e["records"]]
    parent_session = store.load_committed("ff7/main", parent_head["commit_id"])
    hy_slot0 = float(
        parent_session.run_state.readouts[
            prepared.setting_runs[0].plan.readout_key(0, "hy")
        ]
    )
    _, parent_trace = _event_trace(parent_session, max_events=400)
    parent_records = [r for e in parent_trace for r in e["records"]]

    def _hd_at(records, slot: int) -> float:
        return float(
            next(
                r["value"]
                for r in records
                if r["instance"] == "hd_i" and r["slot"] == slot
            )
        )

    # Before slot 3 the replayed physical readouts are identical to the parent.
    for slot in (1, 2):
        assert _hd_at(child_records, slot) == pytest.approx(
            _hd_at(parent_records, slot), abs=1e-15
        )
    # The first new instruction is generated in slot 1 for target slot 3:
    # value = 3.0 * hy(slot1). It is already queued while slot 1 is replayed.
    hy_slot1 = next(
        float(r["value"])
        for r in child_records
        if r["instance"] == "hy" and r["slot"] == 1
    )
    mid = store.load_committed(child.branch_id, child.commit_id)
    for _ in range(total_events_per_slot):
        mid = advance(mid, unit="event").session
    ctrl_slot3 = next(
        c
        for c in _pending_controls(mid)
        if c["target_slot"] == 3 and c["target_instance"] == "hd_i"
    )
    assert ctrl_slot3["value"] == pytest.approx(3.0 * hy_slot1, abs=1e-12)
    assert ctrl_slot3["value"] != pytest.approx(2.0 * hy_slot1, abs=1e-9)
    # The already queued target slot 2 instruction from the parent prefix keeps
    # the old gain 2.0 and is not rewritten.
    ctrl_slot2 = next(
        c
        for c in _pending_controls(mid)
        if c["target_slot"] == 2 and c["target_instance"] == "hd_i"
    )
    assert ctrl_slot2["value"] == pytest.approx(2.0 * hy_slot0, abs=1e-12)

    # The new policy changes the physical readout at slot 3 compared to the
    # parent branch without the policy.
    assert _hd_at(child_records, 3) != pytest.approx(
        _hd_at(parent_records, 3), abs=1e-9
    )
    assert len(parent_trace) == 6 * total_events_per_slot
    parent_slot3 = next(
        r["value"]
        for r in parent_records
        if r["instance"] == "hd_i" and r["slot"] == 3
    )
    child_slot3 = next(
        r["value"]
        for r in child_records
        if r["instance"] == "hd_i" and r["slot"] == 3
    )
    assert child_slot3 != pytest.approx(parent_slot3, abs=1e-9)

    # An explicit effective slot in the past is rejected instead of rewriting.
    with pytest.raises(BranchError) as past:
        fork_branch(
            {"experiment_id": "ff7", "branch_id": "ff7/main", "commit_id": "HEAD"},
            policy_patch={
                "controls": {"hd_i.phi": {"gain": 3.0}},
                "effective_from_slot": 0,
            },
            store=store,
            branch_name="past",
        )
    assert past.value.code == "policy_in_past"
    with pytest.raises(BranchError) as bad:
        fork_branch(
            {"experiment_id": "ff7", "branch_id": "ff7/main", "commit_id": "HEAD"},
            policy_patch={
                "controls": {"hd_i.phi": {"gain": 3.0}},
                "effective_from_slot": True,
            },
            store=store,
            branch_name="bad",
        )
    assert bad.value.code == "invalid_policy"


def _single_path_doc(*, slot_controls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    recv = copy.deepcopy(doc["engineering"]["receivers"]["hd"])
    engineering = copy.deepcopy(doc["engineering"])
    engineering["delays"] = {}
    engineering["receivers"] = {"hd": recv}
    engineering["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    ]
    engineering["delivery"]["latency_s"] = 3e-9
    engineering["storage"] = {"retain_waveforms": True, "history": "windowed"}
    if slot_controls is not None:
        engineering["slot_controls"] = slot_controls
    project = copy.deepcopy(doc["project"])
    project["design_id"] = "p7-feedback-isolation"
    project["network"]["instances"] = [
        {
            "id": "src",
            "kind": "coherent",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"alpha": [1.0, 0.0]},
        },
        {
            "id": "hd",
            "kind": "homodyne",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"phi": 0.0},
        },
    ]
    project["network"]["connections"] = [
        {"id": "w0", "source": ["src", "out"], "target": ["hd", "in"]}
    ]
    project["network"]["external_ports"] = []
    return {"project": project, "engineering": engineering}


def _eng_settings(slots: int = 6) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def test_engineering_feedback_is_explicitly_isolated(tmp_path: Path) -> None:
    # Nonzero linear gain / arbitrary offset from a delivered public window to
    # later optical events is rejected at parse time with a stable code.
    for bad_control in (
        {"slot": 0, "effective_s": 200e-9, "target": "hd", "gain": 1.0},
        {"slot": 0, "effective_s": 200e-9, "target": "hd", "gain": 0.0},
        {"slot": 0, "effective_s": 200e-9, "target": "hd", "offset": 0.1},
        {"slot": 0, "effective_s": 200e-9, "target": "hd", "linear_control": True},
    ):
        eng = _single_path_doc(slot_controls=[bad_control])["engineering"]
        with pytest.raises(EngineeringError) as exc:
            parse_engineering(eng)
        assert exc.value.code == "engineering_feedback_unavailable"
        assert "slot_controls[0]" in str(exc.value)

    # The legacy fixed phase flip still parses but carries zero linear gain.
    flip_doc = _single_path_doc(
        slot_controls=[{"slot": 0, "effective_s": 200e-9, "target": "hd", "flip_phase": True}]
    )
    run_flip = prepare_engineering_run(
        flip_doc["project"], _eng_settings(6), None, None, flip_doc["engineering"]
    )
    channel = run_flip.channels["hd"]
    assert channel.run_plan.control_enabled is True
    assert channel.run_plan.control_gain == 0.0
    assert channel.run_plan.control_offset == pytest.approx(math.pi)

    # control_events exist in the engineering pipeline, yet the optical ideal
    # homodyne records are byte-identical to a run without slot_controls: the
    # engineering control never reaches the TDM optical session.
    plain_doc = _single_path_doc(slot_controls=None)
    run_plain = prepare_engineering_run(
        plain_doc["project"], _eng_settings(6), None, None, plain_doc["engineering"]
    )
    session_flip = open_session(run_flip)
    session_plain = open_session(run_plain)
    ideal_flip: list[dict[str, Any]] = []
    ideal_plain: list[dict[str, Any]] = []
    controls: list[dict[str, Any]] = []
    eng_values_flip: list[float] = []
    eng_values_plain: list[float] = []
    for _ in range(6):
        t_flip = advance(session_flip)
        t_plain = advance(session_plain)
        session_flip = t_flip.session
        session_plain = t_plain.session
        ideal_flip.append(_record_summary(t_flip.records[:1])[0])
        ideal_plain.append(_record_summary(t_plain.records[:1])[0])
        if t_flip.engineering:
            controls.extend(t_flip.engineering["controls"])
            eng_values_flip.extend(
                r["value"] for r in t_flip.engineering["records"]
            )
        if t_plain.engineering:
            eng_values_plain.extend(
                r["value"] for r in t_plain.engineering["records"]
            )
    assert ideal_flip == ideal_plain
    assert controls, "flip_phase still produces engineering control_events"
    # All engineering control values are the fixed offset pi (or offset+gain*0)
    # regardless of the public input value; zero gain cannot change the phase.
    assert all(float(c["value"]) == pytest.approx(math.pi) for c in controls)
    assert eng_values_flip == pytest.approx(eng_values_plain, abs=0.0)

    # Downstream recompute of a control-driven readout is refused with a
    # dedicated code; V11b feedback stays not passed.
    store = ExperimentStore(tmp_path / "fb.db")
    store.create_experiment("fb", run_flip, engineering_run=run_flip)
    session = open_session(run_flip)
    for _ in range(6):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", "fb")
        store.commit(
            {
                "experiment_id": "fb",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    source = resolve_analysis_source(
        store, "fb", "main", {"detector": "hd", "slot_start": 2, "slot_stop": 4}
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
    )
    assert plan.requires_feedback_recompute is True
    assert plan.affected_controls
    with pytest.raises(Exception) as exc:
        recompute_readout(store, plan)
    assert getattr(exc.value, "code", "") == "requires_feedback_recompute"


def _ff_engineering_doc():
    raw = json.loads((P4 / "feedforward_v1.json").read_text(encoding="utf-8"))
    project = raw.get("project", raw)
    p7 = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    engineering = copy.deepcopy(p7["engineering"])
    engineering["delays"] = {}
    engineering["receivers"] = {
        "hd_v": copy.deepcopy(p7["engineering"]["receivers"]["hd"])
    }
    engineering["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    ]
    engineering["delivery"]["latency_s"] = 0.0
    engineering["storage"] = {"retain_waveforms": True, "history": "windowed"}
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 5,
        "history": "full",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return project, engineering, settings


def _ff_engineering_commit(
    store: ExperimentStore, exp_id: str, branch_ref: str, transition
) -> None:
    branch = store.get_branch(branch_ref, exp_id)
    store.commit(
        {
            "experiment_id": exp_id,
            "branch_id": branch["branch_id"],
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
    )


@pytest.mark.parametrize("random_policy", ["same", "paired", "independent"])
def test_policy_branch_engineering_recompute_uses_branch_identity(
    tmp_path: Path, random_policy: str
) -> None:
    project, engineering, settings = _ff_engineering_doc()
    run_old = prepare_engineering_run(project, settings, None, None, engineering)
    exp_id = f"ffeng-{random_policy}"
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run_old, engineering_run=run_old)
    session = open_session(run_old)
    for _ in range(2):
        transition = advance(session)
        session = transition.session
        _ff_engineering_commit(store, exp_id, "main", transition)
    child = fork_branch(
        {"experiment_id": exp_id, "branch_id": "main", "commit_id": "HEAD"},
        policy_patch={"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        random_policy=random_policy,
        store=store,
        branch_name="child",
    )
    session = store.load_committed(child.branch_id, child.commit_id)
    for _ in range(2, 5):
        transition = advance(session)
        session = transition.session
        _ff_engineering_commit(store, exp_id, child.branch_id, transition)
    source = resolve_analysis_source(
        store,
        exp_id,
        child.branch_id,
        {"detector": "hd_v", "slot_start": 2, "slot_stop": 5},
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd_v", "patch": {"bandwidth_hz": 5e7}},
    )
    assert plan.execution == "full_recompute"
    report = recompute_readout(store, plan).to_dict()
    meta = report["recompute"]
    assert meta["samples"]["verified_by_replay"] is True

    # Collect the child branch's committed ideal samples for an independent
    # continuous reference driven directly by advance_lab_engineering.
    samples: dict[int, dict[str, float]] = {}
    cursor = None
    branch_key = store.get_branch(child.branch_id, exp_id)["branch_id"]
    while True:
        page = store.query_results(exp_id, branch_key, kind="record", limit=1000, cursor=cursor)
        for row in page["rows"]:
            payload = row["payload"]
            if payload.get("op") == "homodyne" and payload.get("instance") == "hd_v":
                samples.setdefault(int(payload["slot"]), {})["hd_v"] = float(payload["value"])
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    # The policy changes the hd_v optical readout after the effective slot:
    # compare with the remaining main branch slots run without the policy.
    main_samples: dict[int, dict[str, float]] = {}
    main_key = store.get_branch("main", exp_id)["branch_id"]
    main_session = store.load_committed(main_key, "HEAD")
    for _ in range(3):
        transition = advance(main_session)
        main_session = transition.session
        for rec in transition.records:
            if rec.get("op") == "homodyne" and rec.get("instance") == "hd_v":
                main_samples.setdefault(int(rec["slot"]), {})["hd_v"] = float(rec["value"])
    assert any(
        samples[slot]["hd_v"] != pytest.approx(main_samples[slot]["hd_v"], abs=1e-9)
        for slot in (2, 3, 4)
    )

    eng_new = copy.deepcopy(engineering)
    eng_new["receivers"]["hd_v"]["electronic"]["bandwidth_hz"] = 5e7
    run_new = prepare_engineering_run(project, settings, None, None, eng_new)
    state = initialize_lab_engineering_state(run_old)
    reference_windows: dict[int, dict[str, dict[str, Any]]] = {}
    for slot in range(5):
        step = advance_lab_engineering(
            run_new, state, slot, samples[slot], slot_end_s=(slot + 1) * PERIOD
        )
        state = step.state
        for row in step.windows:
            if row["detector"] != "hd_v":
                continue
            w_slot = int(math.floor(float(row["start_s"]) / PERIOD + 1e-9))
            reference_windows.setdefault(w_slot, {})[row["name"]] = row
    by_slot = {row["slot"]: row for row in report["rows"]}
    for slot in (2, 3, 4):
        for item in by_slot[slot]["windows"]:
            ref_window = reference_windows[slot][item["name"]]
            assert item["new_valid"] is bool(ref_window["valid"])
            if ref_window["valid"]:
                assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)
