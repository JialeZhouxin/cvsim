"""P8 E2: system reconciliation, loop closed loop, binding, rollback and statistics."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from p8_reference import (
    adc_code_center,
    cell_weighted_window,
    control_law,
    delivery_timetable,
    fixed_phase_coherent_state,
    homodyne_x_mean,
)
from scipy import stats as scipy_stats

from cvsim.lab.engineering_local import (
    recompute_lab_engineering_full,
    recompute_lab_engineering_range,
    retain_lab_checkpoints,
)
from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    initialize_lab_engineering_state,
    prepare_engineering_run,
)
from cvsim.lab.experiment_commands import (
    configure_default_service,
    reset_default_service,
)
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    plan_recompute,
    recompute_feedback_session,
)
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.lab.network_jobs import NetworkJobManager
from cvsim.lab.network_run import NetworkRunError
from cvsim.lab.server import app
from cvsim.tdm.engineering import EngineeringError, unpack_engineering_project
from cvsim.tdm.errors import BudgetError
from cvsim.tdm.network import EventKey
from cvsim.tdm.signal_compiler import SignalCompileError

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
P5 = Path(__file__).resolve().parent / "fixtures" / "p5"
PERIOD = 40e-9
FULL = {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
CHAIN_DELAY_S = 3e-9
ADC_DELAY_S = 2e-9

TOLERANCES = {
    "phase_rad": 1e-12,
    "mean": 1e-10,
    "covariance": 1e-10,
    "time_s": 1e-15,
    "window_value": 1e-12,
}


def _settings(
    slots: int = 8,
    *,
    observe: tuple[str, ...] = ("pre_measure",),
    quadratures: tuple[str, ...] = ("x",),
    budget_bytes: int = 128 * 1024 * 1024,
    seed: int = 0,
    repeat: int = 0,
) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded" if slots > 8 else "full",
        "budget_bytes": budget_bytes,
        "seed": seed,
        "repeat": repeat,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": list(quadratures),
        "observe": list(observe),
    }


def _two_branch_doc(
    *,
    slots: int = 6,
    adc_vmin: float = -5.0,
    adc_vmax: float = 5.0,
    gain: float = 2.0,
    offset: float = 0.1,
    bind_phase: bool = True,
) -> dict[str, Any]:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] in {"hd1", "hd2"}:
            inst["params"]["phi"] = 0.0
        if inst["id"] == "pm1":
            inst["params"]["theta"] = 0.0
    doc["project"]["run_defaults"]["acquisition_slots"] = slots
    doc["engineering"]["windows"] = [copy.deepcopy(FULL)]
    doc["engineering"]["delivery"]["latency_s"] = CHAIN_DELAY_S
    graph = doc["signal_graph"]
    for dev in graph["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": gain, "offset": offset}
        elif dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(FULL)]
        elif dev["id"] == "adc":
            dev["params"].update(
                {
                    "vmin": adc_vmin,
                    "vmax": adc_vmax,
                    "delivery_latency_s": ADC_DELAY_S,
                }
            )
    if not bind_phase:
        graph["bindings"] = [b for b in graph["bindings"] if b["id"] != "b_phase"]
    return doc


def _approx(a: Any, b: Any, tol: float = 1e-12) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= tol * max(1.0, abs(float(a)), abs(float(b)))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_approx(a[k], b[k], tol) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(
            _approx(x, y, tol) for x, y in zip(a, b, strict=True)
        )
    return a == b


def _max_float_error(errors: dict[str, float], key: str, got: Any, want: Any) -> None:
    got_arr = np.asarray(got, dtype=float)
    want_arr = np.asarray(want, dtype=float)
    diff = float(np.max(np.abs(got_arr - want_arr))) if got_arr.size else 0.0
    errors[key] = max(errors.get(key, 0.0), diff)


def _session_trace(run: Any, slots: int, *, unit: str = "slot") -> dict[str, Any]:
    session = open_session(run)
    transitions: list[Any] = []
    delivered: dict[tuple[str, int, str], dict[str, Any]] = {}
    blocks: dict[tuple[str, int], dict[str, Any]] = {}
    records: list[dict[str, Any]] = []
    while session.completed_slots < slots or not session.settled:
        tr = advance(session, unit=unit)
        session = tr.session
        transitions.append(tr)
        records.extend(dict(item) for item in tr.records)
        eng = tr.engineering or {}
        for window in eng.get("delivered_windows", []) or []:
            key = (
                str(window["channel"]),
                int(window["slot"]),
                str(window["window_name"]),
            )
            delivered[key] = dict(window)
        for block in eng.get("waveforms", []) or []:
            blocks[(str(block["detector"]), int(block["slot"]))] = dict(block)
        if session.settled and session.completed_slots >= slots:
            break
    return {
        "session": session,
        "transitions": transitions,
        "delivered": delivered,
        "blocks": blocks,
        "records": records,
    }


def test_system_reconciliation_phase_mean_covariance_time_and_window() -> None:
    doc = _two_branch_doc(slots=6, gain=2.0, offset=0.1)
    run = prepare_engineering_run(doc, _settings(6))
    assert (
        run.signal_plan.capabilities["engineering_window_control"]["available"] is True
    )
    trace = _session_trace(run, 6)
    errors = dict.fromkeys(TOLERANCES, 0.0)
    alpha_probe = complex(0.5, 0.2)
    applied = trace["session"].engineering_state.applied_controls

    for source_slot in range(4):
        block = trace["blocks"][("hd1", source_slot)]
        assert block["block_id"] == f"hd1:slot:{source_slot}"
        samples = block["samples"]
        times = [float(t) for t in samples["times_s"]]
        expected_times = [
            source_slot * PERIOD + index * 1e-9 for index in range(40)
        ]
        _max_float_error(errors, "time_s", times, expected_times)
        assert samples["sample_indices"] == [
            source_slot * 40 + index for index in range(40)
        ]
        assert all(
            isinstance(code, int) and 0 <= code <= 255 for code in samples["codes"]
        )
        centers = [
            adc_code_center(int(code), -5.0, 5.0, 8) for code in samples["codes"]
        ]
        _max_float_error(
            errors, "window_value", samples["reconstructed_v"], centers
        )

        expected_window = cell_weighted_window(
            times, centers, source_slot * PERIOD, (source_slot + 1) * PERIOD
        )
        event = trace["delivered"][("hd1", source_slot, "full")]
        assert event["slot"] == source_slot
        assert event["unit"] == "voltage"
        assert event["valid"] is True
        assert event["triggers_control"] is True
        assert event["quantized"] is True
        assert event["code_reconstructed"] is True
        assert event["binding_id"] == "b_phase"
        assert event["sample_ids"] == list(
            range(source_slot * 40, (source_slot + 1) * 40)
        )
        assert sum(event["weights"]) == pytest.approx(1.0, abs=1e-12)
        assert event["value"] is not None
        _max_float_error(errors, "window_value", event["value"], expected_window)

        timetable = delivery_timetable(
            source_slot=source_slot,
            slot_period_s=PERIOD,
            last_dependent_sample_s=times[-1],
            adc_delay_s=ADC_DELAY_S,
            chain_delay_s=CHAIN_DELAY_S,
            control_delay_s=0.0,
        )
        assert timetable["target_slot"] == source_slot + 2
        _max_float_error(errors, "time_s", event["measured_s"], timetable["measured_s"])
        _max_float_error(
            errors, "time_s", event["available_s"], timetable["available_s"]
        )
        assert event["delivered_s"] == pytest.approx(timetable["available_s"], abs=1e-15)

        control = next(
            item
            for item in applied
            if item["source_channel"] == "hd1"
            and int(item["source_slot"]) == source_slot
            and item["target_instance"] == "pm1"
        )
        assert control["target_slot"] == timetable["target_slot"]
        assert control["source_event_id"] == event["event_id"]
        assert control["target_param"] == "theta"
        _max_float_error(
            errors, "time_s", control["computed_s"], timetable["available_s"]
        )
        _max_float_error(
            errors,
            "time_s",
            control["earliest_effective_s"],
            timetable["earliest_effective_s"],
        )
        assert control["target_slot"] * PERIOD == pytest.approx(
            timetable["target_slot_start_s"], abs=1e-15
        )
        expected_phase = control_law(expected_window, 2.0, 0.1)
        _max_float_error(errors, "phase_rad", control["value"], expected_phase)

        target = timetable["target_slot"]
        frozen = trace["transitions"][target].session.engineering_state.frozen_slot_inputs
        assert frozen is not None and frozen["slot"] == target
        assert frozen["phase_increments"]["pm1.theta"] == pytest.approx(
            expected_phase, abs=TOLERANCES["phase_rad"]
        )
        _max_float_error(
            errors,
            "phase_rad",
            frozen["phase_increments"]["pm1.theta"],
            expected_phase,
        )
        cut = trace["transitions"][target].session.run_state.slices[
            (target, "pre_measure")
        ]
        mode = EventKey("pm1", "out", target, "phase")
        got_mean = np.asarray(cut.mean(mode))
        got_cov = np.asarray(cut.covariance([mode]))
        expected_mean, expected_cov = fixed_phase_coherent_state(
            alpha_probe, expected_phase
        )
        _max_float_error(errors, "mean", got_mean, expected_mean)
        _max_float_error(errors, "covariance", got_cov, expected_cov)

    # Independent same-config repeat must reproduce event identities, codes,
    # validity and control identities item by item.
    repeat_trace = _session_trace(run, 6)
    events_a = [
        {
            "event_id": item["event_id"],
            "channel": item["channel"],
            "slot": item["slot"],
            "window_name": item["window_name"],
            "valid": item["valid"],
            "value": item["value"],
            "sample_ids": item["sample_ids"],
        }
        for item in trace["delivered"].values()
    ]
    events_b = [
        {
            "event_id": item["event_id"],
            "channel": item["channel"],
            "slot": item["slot"],
            "window_name": item["window_name"],
            "valid": item["valid"],
            "value": item["value"],
            "sample_ids": item["sample_ids"],
        }
        for item in repeat_trace["delivered"].values()
    ]
    assert events_a == events_b
    assert [
        (item["control_id"], item["target_slot"], item["source_event_id"], item["value"])
        for item in applied
    ] == [
        (item["control_id"], item["target_slot"], item["source_event_id"], item["value"])
        for item in repeat_trace["session"].engineering_state.applied_controls
    ]
    for key, block in trace["blocks"].items():
        other = repeat_trace["blocks"][key]
        assert block["samples"]["codes"] == other["samples"]["codes"]
        assert block["samples"]["times_s"] == other["samples"]["times_s"]

    # Saturated ADC windows remain invalid, never zeroed, and never drive phase.
    sat_doc = _two_branch_doc(slots=4, adc_vmin=-0.05, adc_vmax=0.05)
    sat_run = prepare_engineering_run(sat_doc, _settings(4))
    sat_trace = _session_trace(sat_run, 4)
    sat_event = sat_trace["delivered"][("hd1", 0, "full")]
    assert sat_event["valid"] is False
    assert sat_event["value"] is None
    assert sat_event["triggers_control"] is False
    assert sat_event["reason"] == "saturated_samples"
    assert sat_event["quantized"] is True and sat_event["code_reconstructed"] is True
    sat_block = sat_trace["blocks"][("hd1", 0)]["samples"]
    assert any(bool(flag) for flag in sat_block["saturated"])
    assert sat_event["valid"] is (
        not any(bool(flag) for flag in sat_block["missing"])
        and not any(bool(flag) for flag in sat_block["saturated"])
        and all(code is not None for code in sat_block["codes"])
    )
    assert sat_trace["session"].engineering_state.applied_controls == []
    sat_frozen = sat_trace["transitions"][2].session.engineering_state.frozen_slot_inputs
    assert sat_frozen is not None and sat_frozen["phase_increments"] == {}
    sat_cut = sat_trace["transitions"][2].session.run_state.slices[(2, "pre_measure")]
    sat_mode = EventKey("pm1", "out", 2, "phase")
    expected_mean, expected_cov = fixed_phase_coherent_state(alpha_probe, 0.0)
    _max_float_error(errors, "mean", np.asarray(sat_cut.mean(sat_mode)), expected_mean)
    _max_float_error(
        errors, "covariance", np.asarray(sat_cut.covariance([sat_mode])), expected_cov
    )

    for key, tolerance in TOLERANCES.items():
        assert errors[key] <= tolerance, (key, errors[key], tolerance)
    print(
        "P8_RECONCILIATION",
        json.dumps(
            {
                "max_errors": errors,
                "tolerances": TOLERANCES,
                "identities_match": True,
                "saturated_window_value_is_none": sat_event["value"] is None,
            },
            sort_keys=True,
        ),
    )


def test_two_path_loop_closed_loop_checkpoint_and_recompute_match_fresh(
    tmp_path: Path,
) -> None:
    base_doc = json.loads((P8 / "two_path_loop_v2.json").read_text(encoding="utf-8"))
    settings = _settings(8)
    run = prepare_engineering_run(base_doc, settings)
    assert run.signal_plan.capabilities["engineering_window_control"]["available"] is True
    assert len(run.signal_plan.control_targets) == 1
    assert run.signal_plan.window_control_bindings

    disabled_doc = copy.deepcopy(base_doc)
    disabled_doc["signal_graph"]["bindings"] = [
        item
        for item in disabled_doc["signal_graph"]["bindings"]
        if item["id"] != "b_phase"
    ]
    disabled_run = prepare_engineering_run(disabled_doc, settings)
    assert disabled_run.signal_plan.control_targets == ()
    assert (
        disabled_run.signal_plan.capabilities["engineering_window_control"]["available"]
        is False
    )
    assert disabled_run.signal_plan.window_control_bindings == ()

    enabled = _session_trace(run, 8)
    disabled = _session_trace(disabled_run, 8)
    assert disabled["session"].engineering_state.applied_controls == []
    applied = enabled["session"].engineering_state.applied_controls
    assert [int(item["target_slot"]) for item in applied] == list(range(2, 8))
    for item in applied:
        source_event = enabled["delivered"][
            (str(item["source_channel"]), int(item["source_slot"]), str(item["window_name"]))
        ]
        assert item["source_event_id"] == source_event["event_id"]
        assert float(item["value"]) == pytest.approx(
            control_law(float(source_event["value"]), 2.0, 0.1), abs=1e-12
        )
    enabled_hd = [
        (int(rec["slot"]), float(rec["value"]))
        for rec in enabled["records"]
        if rec.get("op") == "homodyne" and rec.get("instance") == "hd"
    ]
    disabled_hd = [
        (int(rec["slot"]), float(rec["value"]))
        for rec in disabled["records"]
        if rec.get("op") == "homodyne" and rec.get("instance") == "hd"
    ]
    assert len(enabled_hd) == len(disabled_hd) == 8
    differing = [
        slot
        for (slot, a), (_slot, b) in zip(enabled_hd, disabled_hd, strict=True)
        if abs(a - b) > 1e-12
    ]
    assert differing and differing[0] == 2
    assert any(slot >= 5 for slot in differing), differing

    # Checkpoint restore at slot 4 matches the uninterrupted closed-loop run.
    db_path = tmp_path / "loop-closed.db"
    store = ExperimentStore(db_path)
    store.create_experiment("loop", run, engineering_run=run)
    continuous = open_session(run)
    continuous_transitions: list[Any] = []
    for _ in range(8):
        tr = advance(continuous, unit="slot")
        continuous = tr.session
        continuous_transitions.append(tr)
        branch = store.get_branch("main", "loop")
        store.commit(
            {
                "experiment_id": "loop",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            tr,
        )
    store.close()
    store = ExperimentStore(db_path)
    branch = store.get_branch("main", "loop")
    committed_lineage = [
        item["commit_id"] for item in store.resolve_lineage("loop", branch["branch_id"])["lineage"]
    ]
    # The last commit matches the continuous final state.
    restored_final = store.load_committed(branch["branch_id"], "HEAD")
    assert restored_final.settled is True
    assert int(restored_final.completed_slots) == 8
    assert [
        item["value"] for item in restored_final.engineering_state.applied_controls
    ] == pytest.approx(
        [item["value"] for item in continuous.engineering_state.applied_controls],
        abs=1e-12,
    )
    assert len(committed_lineage) == 8

    # Closed-loop recompute of a selected window change matches a fresh session.
    new_window = {
        "name": "full",
        "start_s": 0.0,
        "stop_s": 30e-9,
        "integration": "rectangular",
    }
    preview = plan_recompute(
        store,
        {
            "experiment_id": "loop",
            "branch": "main",
            "detector": "hd",
            "slot_start": 2,
            "slot_stop": 4,
        },
        {"kind": "window", "windows": [copy.deepcopy(new_window)]},
    )
    assert preview.preview_kind == "feedback_resim"
    assert preview.execution == "feedback_resim"
    assert preview.requires_feedback_recompute is True
    assert preview.first_affected_control_target is not None
    assert preview.first_affected_control_target["target_slot"] >= 2
    assert any(item["target_slot"] >= 4 for item in preview.affected_controls)
    parent_branch_before = copy.deepcopy(store.get_branch("main", "loop"))
    report = recompute_feedback_session(
        store, preview, command_id="loop-window", digest="loop-window-digest"
    )
    meta = report.to_dict()["recompute"]
    assert meta["execution"] == "feedback_resim"
    assert meta["new_experiment_id"] and meta["new_experiment_id"] != "loop"
    assert meta["checkpoint_used"] is None
    assert meta["recomputed_from_slot"] == 0
    assert meta["truly_reused_slots"] == 0
    assert meta["samples"]["regenerated"] is True
    assert meta["samples"]["reused_ideal_samples"] is False
    assert meta["first_different_phase_slot"] is not None
    assert meta["first_different_phase_slot"] >= 2
    assert meta["first_optical_difference"] is not None
    assert meta["first_optical_difference"]["instance"] == "hd"
    assert abs(float(meta["first_optical_difference"]["difference"])) > 1e-9
    assert any(slot >= 4 for slot in meta["optical_differences"]["changed_slots"])
    assert store.get_branch("main", "loop")["commit_id"] == parent_branch_before["commit_id"]

    mutated_doc = copy.deepcopy(base_doc)
    mutated_doc["engineering"]["windows"] = [copy.deepcopy(new_window)]
    for dev in mutated_doc["signal_graph"]["devices"]:
        if dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(new_window)]
    fresh_run = prepare_engineering_run(mutated_doc, settings)
    fresh = _session_trace(fresh_run, 8)
    target_records = []
    cursor = None
    new_exp = str(meta["new_experiment_id"])
    while True:
        page = store.query_results(
            new_exp, "main", kind="record", limit=1000, cursor=cursor
        )
        for row in page["rows"]:
            payload = row.get("payload") or {}
            if payload.get("op") == "homodyne":
                target_records.append(
                    {
                        "slot": int(payload.get("slot", 0)),
                        "instance": str(payload.get("instance")),
                        "op": str(payload.get("op")),
                        "value": float(payload.get("value")),
                    }
                )
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    fresh_optical = [
        {
            "slot": int(rec["slot"]),
            "instance": str(rec["instance"]),
            "op": str(rec["op"]),
            "value": float(rec["value"]),
        }
        for rec in fresh["records"]
        if rec.get("op") == "homodyne"
    ]
    assert len(target_records) == len(fresh_optical)
    for got, want in zip(target_records, fresh_optical, strict=True):
        assert got["slot"] == want["slot"]
        assert got["instance"] == want["instance"]
        assert got["value"] == pytest.approx(want["value"], abs=1e-12)
    for slot in range(8):
        frozen = fresh["transitions"][slot].session.engineering_state.frozen_slot_inputs
        if frozen is not None and "pm1.theta" in frozen["phase_increments"]:
            recorded = meta["phase_by_slot"][str(slot)]["phase_increments"]["pm1.theta"]
            assert recorded == pytest.approx(
                float(frozen["phase_increments"]["pm1.theta"]), abs=1e-12
            )
    store.close()


def test_six_path_detector_and_delay_bindings_not_hardcoded() -> None:
    doc = json.loads((P8 / "six_path_v2.json").read_text(encoding="utf-8"))
    settings = _settings(4, observe=())
    run = prepare_engineering_run(doc, settings)
    assert sorted(run.channels) == ["hd_a", "hd_b"]
    assert run.channels["hd_b"].delay_id == "dly"
    assert run.channels["hd_a"].delay_id is None
    assert list(run.signal_plan.receiver_chains) == ["hd_b"]
    assert run.signal_plan.bindings_resolved[0]["physical_instance"] == "hd_b"
    # No feedback configured on this topology -> reported as open loop.
    assert run.signal_plan.control_targets == ()
    assert run.signal_plan.window_control_bindings == ()
    assert (
        run.signal_plan.capabilities["engineering_window_control"]["available"] is False
    )
    trace = _session_trace(run, 4)
    assert trace["session"].engineering_state.applied_controls == []
    delivered = list(trace["delivered"].values())
    assert delivered and all(item["triggers_control"] is False for item in delivered)
    assert any(item["channel"] == "hd_b" for item in delivered)
    assert any(item["channel"] == "hd_a" for item in delivered)

    # Rename the physical detector and delay: resolution must follow the
    # project topology instead of hardcoded ids.
    renamed = copy.deepcopy(doc)
    rename_instances = {"hd_b": "det_z", "dly": "delay_q"}
    for inst in renamed["project"]["network"]["instances"]:
        inst["id"] = rename_instances.get(inst["id"], inst["id"])
    for conn in renamed["project"]["network"]["connections"]:
        for end in ("source", "target"):
            endpoint = conn[end]
            endpoint[0] = rename_instances.get(endpoint[0], endpoint[0])
    renamed["engineering"]["delays"] = {
        rename_instances.get(key, key): value
        for key, value in renamed["engineering"]["delays"].items()
    }
    for dev in renamed["signal_graph"]["devices"]:
        if dev.get("physical_ref") == "hd_b":
            dev["physical_ref"] = "det_z"
    for binding in renamed["signal_graph"]["bindings"]:
        if binding["physical_instance"] == "hd_b":
            binding["physical_instance"] = "det_z"
    renamed_run = prepare_engineering_run(renamed, settings)
    assert sorted(renamed_run.channels) == ["det_z", "hd_a"]
    assert renamed_run.channels["det_z"].delay_id == "delay_q"
    assert renamed_run.channels["hd_a"].delay_id is None
    assert list(renamed_run.signal_plan.receiver_chains) == ["det_z"]
    assert renamed_run.signal_plan.bindings_resolved[0]["physical_instance"] == "det_z"


def test_unsupported_combination_does_not_ideal_fallback_zero_or_downgrade(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    client = TestClient(app)
    settings = _settings(4)
    bad = _two_branch_doc(slots=4)
    bad["signal_graph"]["devices"] = [
        dev for dev in bad["signal_graph"]["devices"] if dev["id"] != "integ"
    ]
    bad["signal_graph"]["connections"] = [
        conn
        for conn in bad["signal_graph"]["connections"]
        if conn["id"] not in {"c_adc", "c_integ"}
    ]
    bad["signal_graph"]["bindings"].append(
        {
            "id": "b_ctrl_in",
            "device": "ctrl",
            "port": "in",
            "physical_instance": "hd1",
            "physical_port": "in",
        }
    )
    # A control target with no reachable window source must be rejected instead
    # of silently running ideal/open-loop control.
    with pytest.raises(EngineeringError) as exc:
        prepare_engineering_run(bad, settings)
    assert exc.value.code == "engineering_window_control_unavailable"

    preview = client.post(
        "/network/projects/validate", json={"project": bad, "settings": settings}
    )
    assert preview.status_code == 200
    body = preview.json()
    assert body["can_run"] is False
    assert body["error"]["code"] == "engineering_window_control_unavailable"

    reset_default_service()
    store = ExperimentStore(tmp_path / "unsupported.db")
    service = configure_default_service(store=store)
    try:
        created = client.post(
            "/network/experiments",
            json={"experiment_id": "bad-ctrl", "project": bad, "settings": settings},
        )
        assert created.status_code == 422
        assert created.json()["detail"]["code"] == "engineering_window_control_unavailable"
        assert store.list_experiments() == []
    finally:
        reset_default_service()
        store.close()

    # Sub-slot control remains rejected.
    subslot = _two_branch_doc(slots=4)
    for dev in subslot["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"]["sub_slot"] = True
    with pytest.raises(SignalCompileError) as sub_exc:
        prepare_engineering_run(subslot, settings)
    assert sub_exc.value.code == "unsupported_subslot_control"

    # Saturated window: value stays None, no controls run, ADC stays quantized
    # and visible posterior stays unavailable (no silent precision downgrade).
    sat_doc = _two_branch_doc(slots=4, adc_vmin=-0.05, adc_vmax=0.05)
    sat_run = prepare_engineering_run(sat_doc, settings)
    assert sat_run.channels["hd1"].quantized is True
    assert sat_run.channels["hd1"].adc is not None
    assert int(sat_run.channels["hd1"].adc["bits"]) == 8
    assert (
        sat_run.signal_plan.capabilities["visible_posterior"]["available"] is False
    )
    sat_trace = _session_trace(sat_run, 4)
    sat_event = sat_trace["delivered"][("hd1", 0, "full")]
    assert sat_event["valid"] is False and sat_event["value"] is None
    assert sat_trace["session"].engineering_state.applied_controls == []
    assert sat_trace["session"].engineering_state.pending_controls == []
    sat_record = next(
        item
        for item in sat_trace["records"]
        if item.get("op") == "engineering" and item.get("instance") == "hd1"
    )
    assert sat_record["quantized"] is True
    assert sat_record["value"] is not None

    # v1 and unsupported feedback combinations stay explicitly rejected.
    doc_v1 = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc_v1["engineering"]["windows"] = [copy.deepcopy(FULL)]
    v1_run = prepare_engineering_run(
        doc_v1["project"], settings, None, None, doc_v1["engineering"]
    )
    v1_store = ExperimentStore(tmp_path / "v1-feedback.db")
    try:
        v1_store.create_experiment("v1", v1_run, engineering_run=v1_run)
        session = open_session(v1_run)
        for _ in range(4):
            tr = advance(session)
            session = tr.session
            branch = v1_store.get_branch("main", "v1")
            v1_store.commit(
                {
                    "experiment_id": "v1",
                    "branch_id": branch["branch_id"],
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                },
                tr,
            )
        with pytest.raises(RecomputeError) as v1_reject:
            plan_recompute(
                v1_store,
                {
                    "experiment_id": "v1",
                    "branch": "main",
                    "detector": "hd",
                    "slot_start": 1,
                    "slot_stop": 2,
                },
                {"kind": "control_delay", "driver_delay_s": 10e-9},
            )
        assert v1_reject.value.code == "feedback_unavailable"
    finally:
        v1_store.close()


def test_small_budget_preallocation_and_checkpoint_rollback(tmp_path: Path) -> None:
    doc = _two_branch_doc(slots=4)
    with pytest.raises(NetworkRunError) as tiny:
        prepare_engineering_run(doc, _settings(4, budget_bytes=1))
    assert tiny.value.code == "budget_exceeded"

    run = prepare_engineering_run(doc, _settings(4))
    state = initialize_lab_engineering_state(run)
    checkpoints = {}
    for slot in range(4):
        checkpoints[slot] = state.copy()
        step = advance_lab_engineering(
            run,
            state,
            slot,
            {"hd1": 0.2 + 0.05 * slot, "hd2": -0.1 + 0.03 * slot},
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
    original_keys = sorted(checkpoints)
    with pytest.raises(BudgetError, match="checkpoint budget"):
        retain_lab_checkpoints(checkpoints, budget_bytes=1)
    assert sorted(checkpoints) == original_keys
    retained, report = retain_lab_checkpoints(checkpoints, budget_bytes=1_000_000)
    assert report["retained_slots"]
    fallback = recompute_lab_engineering_range(
        run,
        {slot: checkpoints[slot] for slot in retained if slot >= 2},
        start_slot=2,
        stop_slot=4,
        ideal_samples_by_slot={
            slot: {"hd1": 0.2 + 0.05 * slot, "hd2": -0.1 + 0.03 * slot}
            for slot in range(4)
        },
        mode="offline",
    )
    full_ref = recompute_lab_engineering_full(
        run,
        start_slot=2,
        stop_slot=4,
        ideal_samples_by_slot={
            slot: {"hd1": 0.2 + 0.05 * slot, "hd2": -0.1 + 0.03 * slot}
            for slot in range(4)
        },
    )
    assert fallback.records == full_ref.records
    assert fallback.state.state.slot == full_ref.state.state.slot

    # Write interruption rolls back to the last complete commit; corrupted
    # checkpoint is rejected and verify_branch reports the last valid ancestor.
    store = ExperimentStore(tmp_path / "rollback.db")
    store.create_experiment("rb", run, engineering_run=run)
    session = open_session(run)
    tr0 = advance(session)
    session = tr0.session
    branch = store.get_branch("main", "rb")
    receipt0 = store.commit(
        {
            "experiment_id": "rb",
            "branch_id": branch["branch_id"],
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        tr0,
    )
    tr1 = advance(session)
    session1 = tr1.session
    called = {"n": 0}

    def fail(stage: str, _info: Any) -> None:
        if stage == "before_head_update" and called["n"] == 0:
            called["n"] += 1
            raise RuntimeError("power loss")

    store._fault_hook = fail  # type: ignore[method-assign]
    with pytest.raises(StoreError) as interrupted:
        store.commit(
            {
                "experiment_id": "rb",
                "branch_id": branch["branch_id"],
                "commit_id": receipt0.commit_id,
                "version": 1,
            },
            tr1,
        )
    assert interrupted.value.code == "fault_injected"
    assert store.get_branch("main", "rb")["commit_id"] == receipt0.commit_id
    restored = store.load_committed(branch["branch_id"], receipt0.commit_id)
    assert restored.completed_slots == tr0.session.completed_slots == 1
    tr1_retry = advance(restored)
    assert _approx(tr1_retry.records, tr1.records)
    assert _approx(tr1_retry.engineering, tr1.engineering)
    store._fault_hook = lambda stage, info: None  # type: ignore[method-assign]
    receipt1 = store.commit(
        {
            "experiment_id": "rb",
            "branch_id": branch["branch_id"],
            "commit_id": receipt0.commit_id,
            "version": 1,
        },
        tr1_retry,
    )
    assert receipt1.version == 2
    # Corrupt the latest checkpoint envelope metadata consistently with digest.
    commit_row = store._execute(
        "SELECT * FROM commits WHERE commit_id=?", (receipt1.commit_id,)
    ).fetchone()
    meta = json.loads(commit_row["checkpoint_meta_json"])
    meta["signal_plan_fingerprint"] = "0" * 64
    from cvsim.tdm.checkpoint import _hash_json

    digest = _hash_json(meta)
    store._execute(
        "UPDATE commits SET checkpoint_meta_json=?, checkpoint_digest=? WHERE commit_id=?",
        (json.dumps(meta), digest, receipt1.commit_id),
    )
    with pytest.raises(StoreError) as corrupt:
        store.load_committed(branch["branch_id"], "HEAD")
    assert corrupt.value.code == "corrupted_commit"
    report = store.verify_branch("rb/main")
    assert report["ok"] is False
    assert report["last_valid_commit_id"] == receipt0.commit_id
    store.close()


def test_rollback_closes_new_entry_and_preserves_new_data_old_flows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from cvsim.lab import network_jobs
    from cvsim.lab.compute_gate import ComputeGate

    reset_default_service()
    store = ExperimentStore(tmp_path / "rollback.db")
    gate = ComputeGate()
    service = configure_default_service(store=store, gate=gate)
    fresh_jobs = NetworkJobManager(compute_gate=gate)
    monkeypatch.setattr(network_jobs, "manager", fresh_jobs)
    client = TestClient(app)
    try:
        # New P8 v2 project document and experiment (data originals to keep).
        new_doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
        new_doc["project"]["run_defaults"]["acquisition_slots"] = 4
        new_doc["engineering"]["storage"] = {
            "retain_waveforms": True,
            "history": "windowed",
        }
        doc_path = tmp_path / "new-p8.json"
        doc_path.write_text(json.dumps(new_doc, sort_keys=True), encoding="utf-8")
        doc_bytes_before = doc_path.read_bytes()
        created = client.post(
            "/network/experiments",
            json={
                "experiment_id": "new-p8",
                "project": new_doc,
                "settings": _settings(4),
            },
        )
        assert created.status_code == 201, created.text
        detail = client.get("/network/experiments/new-p8").json()
        branch = detail["branches"][0]
        for index in range(2):
            resp = client.post(
                "/network/experiments/new-p8/branches/main/commands",
                json={
                    "command_id": f"new-{index}",
                    "op": "step_slot",
                    "expected_commit_id": branch["commit_id"],
                    "expected_version": branch["version"],
                    "expected_cursor": branch["status"]["cursor"],
                },
            )
            assert resp.status_code in (200, 202), resp.text
            detail = client.get("/network/experiments/new-p8").json()
            branch = detail["branches"][0]
        new_snapshot = {
            "detail": copy.deepcopy(detail),
            "rows": client.get(
                "/network/experiments/new-p8/branches/main/results?limit=1000"
            ).json(),
        }
        assert new_snapshot["rows"]["rows"]

        # Old project entry (engineering_project_v1 fields) keeps working.
        old_doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
        old_validate = client.post(
            "/network/projects/validate",
            json={
                "project": old_doc["project"],
                "settings": _settings(4, observe=()),
                "engineering": old_doc["engineering"],
            },
        )
        assert old_validate.status_code == 200, old_validate.text
        assert old_validate.json()["can_run"] is True
        # Old project run entry rejects engineering/signal graph explicitly.
        old_run_reject = client.post(
            "/network/projects/runs",
            json={
                "project": old_doc["project"],
                "settings": _settings(4, observe=()),
                "engineering": old_doc["engineering"],
            },
        )
        assert old_run_reject.status_code == 422
        assert old_run_reject.json()["detail"]["code"] == "engineering_run_unsupported"
        # Old v1 wrapper still rejects v2 files without mutating originals.
        v2_snapshot = copy.deepcopy(new_doc)
        with pytest.raises(EngineeringError) as v2_reject:
            unpack_engineering_project(new_doc)
        assert v2_reject.value.code == "unsupported_version"
        assert new_doc == v2_snapshot

        # Old experiment (engineering v1, no signal graph) still creates and runs.
        old_created = client.post(
            "/network/experiments",
            json={
                "experiment_id": "old-exp",
                "design": old_doc["project"],
                "settings": _settings(4, observe=()),
                "engineering": old_doc["engineering"],
            },
        )
        assert old_created.status_code == 201, old_created.text
        old_detail = client.get("/network/experiments/old-exp").json()
        old_branch = old_detail["branches"][0]
        stepped = client.post(
            "/network/experiments/old-exp/branches/main/commands",
            json={
                "command_id": "old-0",
                "op": "step_slot",
                "expected_commit_id": old_branch["commit_id"],
                "expected_version": old_branch["version"],
                "expected_cursor": old_branch["status"]["cursor"],
            },
        )
        assert stepped.status_code in (200, 202), stepped.text
        old_detail = client.get("/network/experiments/old-exp").json()
        assert old_detail["branches"][0]["status"]["completed_slots"] >= 1

        # Legacy five-line main flow (circuit_v1 via /run) keeps working.
        scene = {
            "schema": "circuit_v1",
            "seed": 0,
            "nmode": 2,
            "ops": [
                {
                    "id": "s0",
                    "op": "two_mode_squeeze",
                    "modes": [0, 1],
                    "params": {"r": 0.6},
                },
                {
                    "id": "bs",
                    "op": "beamsplitter",
                    "modes": [0, 1],
                    "params": {"theta": math.pi / 4},
                },
            ],
            "view": {"wigner_mode": 0, "lim": 5.0, "n": 32},
            "ui": {},
        }
        five_line = client.post("/run", json=scene)
        assert five_line.status_code == 200, five_line.text
        five_body = five_line.json()
        assert five_body["nmode"] == 2
        assert {"purity", "mean_photon", "log_negativity"} <= set(five_body["meters"])

        # New data originals stay byte-identical and unchanged.
        assert doc_path.read_bytes() == doc_bytes_before
        after_detail = client.get("/network/experiments/new-p8").json()
        after_rows = client.get(
            "/network/experiments/new-p8/branches/main/results?limit=1000"
        ).json()
        assert after_detail == new_snapshot["detail"]
        assert after_rows == new_snapshot["rows"]
    finally:
        fresh_jobs.shutdown()
        reset_default_service()
        store.close()


def _random_doc() -> dict[str, Any]:
    return _two_branch_doc(slots=3, gain=0.0, offset=0.1)


def _draw_random_samples(seeds: range) -> tuple[np.ndarray, float]:
    doc = _random_doc()
    values: list[float] = []
    max_phase_error = 0.0
    for seed in seeds:
        run = prepare_engineering_run(doc, _settings(3, observe=(), seed=seed))
        session = open_session(run)
        transition = advance(session, unit=3)
        final = transition.session
        frozen = final.engineering_state.frozen_slot_inputs
        assert frozen is not None and frozen["slot"] == 2
        phase = float(frozen["phase_increments"]["pm1.theta"])
        max_phase_error = max(max_phase_error, abs(phase - 0.1))
        value = next(
            float(rec["value"])
            for rec in transition.records
            if rec.get("op") == "homodyne"
            and rec.get("instance") == "hd2"
            and int(rec.get("slot", -1)) == 2
        )
        values.append(value)
    return np.asarray(values, dtype=float), max_phase_error


def test_random_predeclared_measurement() -> None:
    n = 128
    alpha_tail = 0.01 / 4.0  # two stats, two-sided each
    expected_mean = homodyne_x_mean(complex(0.5, 0.2), 0.1, 0.0)
    expected_var = 0.5
    summaries: dict[str, Any] = {}
    for label, seeds in (
        ("main", range(30000, 30000 + n)),
        ("replicate", range(40000, 40000 + n)),
    ):
        values, max_phase_error = _draw_random_samples(seeds)
        assert max_phase_error <= 1e-12
        mean = float(np.mean(values))
        sample_var = float(np.var(values, ddof=1))
        tcrit = float(scipy_stats.t.ppf(1.0 - alpha_tail, n - 1))
        half = tcrit * math.sqrt(sample_var / n)
        mean_ci = [mean - half, mean + half]
        df = n - 1
        var_lo = df * sample_var / float(scipy_stats.chi2.ppf(1.0 - alpha_tail, df))
        var_hi = df * sample_var / float(scipy_stats.chi2.ppf(alpha_tail, df))
        summaries[label] = {
            "n": n,
            "mean": mean,
            "sample_var": sample_var,
            "mean_ci": mean_ci,
            "var_ci": [var_lo, var_hi],
            "expected_mean": expected_mean,
            "expected_var": expected_var,
            "max_phase_error": max_phase_error,
            "mean_covered": bool(mean_ci[0] <= expected_mean <= mean_ci[1]),
            "var_covered": bool(var_lo <= expected_var <= var_hi),
        }
        assert summaries[label]["mean_covered"], summaries[label]
        assert summaries[label]["var_covered"], summaries[label]
    print("P8_RANDOM_STATS", json.dumps(summaries, sort_keys=True))
