"""P8.3 four-way shared-LO closed-loop, process, recovery and recompute tests.

All parameters and random processes are synthetic software-verification inputs.
The original ``tests/fixtures/p8/four_way_shared_lo.json`` is read-only; every
test constructs an explicit ``engineering_project_v2`` + ``signal_graph_v1``
copy via :mod:`tests.p83_four_way`.
"""

from __future__ import annotations

import cmath
import copy
import csv
import io
import json
import math
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_recompute import plan_recompute, recompute_feedback_session
from cvsim.lab.experiment_session import advance, finish_session, open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.engineering import unpack_signal_project
from cvsim.tdm.processes import advance_processes, initialize_processes
from cvsim.tdm.signal_graph import parse_signal_graph
from tests.p83_four_way import (
    ARM_DETECTORS,
    ARMS,
    FOUR_WAY_FIXTURE,
    LO_POWER_W,
    PERIOD,
    angle_difference,
    arm_expected_amplitude,
    base_fixture,
    derived_store_trace,
    four_way_feedback_doc,
    four_way_settings,
    index_control_log,
    max_float_error,
    normalize_control_log_entry,
    normalize_delivered_window,
    normalize_pending_control,
    pending_controls_snapshot,
    shared_lo_processes,
    strict_four_way_trace,
    strip_identity_fields,
)

TOL = 1e-12
TIME_TOL = 1e-12
FIXED_ARM_PHASES = {arm: 0.1 * (index + 1) for index, arm in enumerate(ARMS)}


def _fixed_phases() -> dict[str, float]:
    return {arm: 0.1 * (index + 1) for index, arm in enumerate(ARMS)}


def test_p83_four_way_feedback_is_active() -> None:
    original_text = FOUR_WAY_FIXTURE.read_text(encoding="utf-8")
    original = base_fixture()
    assert original["schema"] == "engineering_project_v1"
    assert "signal_graph" not in original
    assert original["project"]["observations"]["xingqi"]["roles"] == {
        "A": "HD_A",
        "B": "HD_B",
        "C": "HD_C",
        "D": "HD_D",
    }

    doc = four_way_feedback_doc(
        slots=6,
        gain=2.0,
        offset=0.0,
        driver_delay_s=0.0,
        quadratures=("x", "p"),
    )
    assert doc["schema"] == "engineering_project_v2"
    assert doc["engineering"]["version"] == "engineering_v2"

    project_back, engineering_back, graph_back = unpack_signal_project(doc)
    assert project_back["observations"]["xingqi"]["roles"]["A"] == "HD_A"
    assert engineering_back is not None and engineering_back["receivers"] == {}
    assert graph_back is not None
    parsed = parse_signal_graph(doc["signal_graph"])
    assert graph_back.fingerprint == parsed.fingerprint
    assert parsed.version == "signal_graph_v1"

    # One active 1 mW synthetic LO and three zero-power dark inputs feeding
    # the unused splitter ports. No optical output may fan out.
    devices = {item["id"]: item for item in doc["signal_graph"]["devices"]}
    lo_powers = {
        key: float(value["params"]["power_w"])
        for key, value in devices.items()
        if value["kind"] == "lo_source"
    }
    assert lo_powers == {
        "lo": pytest.approx(1e-3, rel=1e-15),
        "lo_dark_bs0": 0.0,
        "lo_dark_bs1": 0.0,
        "lo_dark_bs2": 0.0,
    }
    assert sum(lo_powers.values()) == pytest.approx(LO_POWER_W, rel=1e-15)
    optical_connections = [
        item
        for item in doc["signal_graph"]["connections"]
        if devices[item["source"][0]]["kind"]
        in {
            "lo_source",
            "optical_beamsplitter",
            "optical_phase",
            "mixer_beamsplitter",
        }
    ]
    source_pairs = [tuple(item["source"]) for item in optical_connections]
    assert len(source_pairs) == len(set(source_pairs))  # no optical fan-out
    binding_by_id = {
        item["id"]: (item["device"], item["port"], item["physical_instance"], item["physical_port"])
        for item in doc["signal_graph"]["bindings"]
    }
    for arm in ARMS:
        detector = ARM_DETECTORS[arm]
        assert binding_by_id[f"b_sig_{arm}"] == (
            f"mix_{arm}",
            "signal",
            detector,
            "in",
        )
    assert binding_by_id["b_phase"] == ("drv_A", "out", "pm_fb", "theta")

    run = prepare_engineering_run(
        doc, four_way_settings(slots=6, quadratures=("x", "p"))
    )
    assert run.spec.version == "engineering_v2"
    assert sorted(run.channels) == sorted(ARM_DETECTORS.values())
    assert run.signal_plan is not None
    assert run.signal_plan.graph.fingerprint == parsed.fingerprint
    assert list(run.signal_plan.receiver_chains) == [
        ARM_DETECTORS[arm] for arm in ARMS
    ]
    for arm in ARMS:
        detector = ARM_DETECTORS[arm]
        chain = run.signal_plan.receiver_chains[detector]
        assert chain["pd_minus"]["responsivity_a_per_w"] == pytest.approx(2e-8)
        assert chain["adc"]["bits"] == 8
        assert chain["adc"]["delivery_latency_s"] == pytest.approx(0.0)
        reference = run.channels[detector].reference_field
        assert reference.source_id == "lo"
        assert reference.power_w == pytest.approx(0.25e-3, rel=1e-12)
        assert reference.amplitude == pytest.approx(
            arm_expected_amplitude(arm, shared_lo_phase=0.0, fixed_phase=0.0),
            rel=1e-12,
            abs=1e-15,
        )
        assert chain["adc"]["delivery_latency_s"] == pytest.approx(0.0)
        assert f"ph_{arm}" in reference.path
        assert "bs0" in reference.path and f"bs{1 if arm in {'A', 'B'} else 2}" in reference.path
    total_power = sum(
        run.channels[ARM_DETECTORS[arm]].reference_field.power_w for arm in ARMS
    )
    assert total_power == pytest.approx(1e-3, rel=1e-12)

    targets = run.signal_plan.control_targets
    assert len(targets) == 1
    target = targets[0]
    assert target["binding_id"] == "b_phase"
    assert target["physical_leaf"] == "pm_fb"
    assert target["param"] == "theta"
    assert target["target_kind"] == "phase"
    assert target["controller_device"] == "ctrl_A"
    assert target["controller_gain"] == pytest.approx(2.0)
    assert target["controller_offset"] == pytest.approx(0.0)
    assert target["driver_delay_s"] == pytest.approx(0.0)
    assert target["control_delay_s"] == pytest.approx(0.0)
    assert run.signal_plan.capabilities["engineering_window_control"]["available"] is True
    bindings = run.signal_plan.window_control_bindings
    assert len(bindings) == 1
    binding = bindings[0]
    assert binding["binding_id"] == "b_phase"
    assert binding["channel"] == "HD_A"
    assert binding["window_name"] == "full"
    assert binding["window_source_device"] == "integ_A"
    assert binding["physical_leaf"] == "pm_fb"
    assert binding["param"] == "theta"
    assert binding["target_device"] == "drv_A"

    trace = strict_four_way_trace(run)
    assert [event["setting"] for event in trace["events"]][0] == "x"
    assert run.prepared.setting_runs[0].name == "x"
    assert run.prepared.setting_runs[1].name == "p"

    # Independent whole-slot delivery schedule: a slot-s window is available
    # at (s+1)*40 ns + 3 ns; it is emitted when a later slot boundary opens.
    # With 6 acquisition slots, sources s=0..3 are delivered (16 windows) and
    # s=4,5 remain in the pending queue (8 windows).
    expected_delivered = {
        (setting, 0, detector, slot, "full")
        for setting in ("x", "p")
        for detector in ARM_DETECTORS.values()
        for slot in range(4)
    }
    expected_pending = {
        (setting, detector, slot, "full")
        for setting in ("x", "p")
        for detector in ARM_DETECTORS.values()
        for slot in (4, 5)
    }
    for setting in ("x", "p"):
        optical_keys = [key for key in trace["optical"] if key[0] == setting]
        assert len(optical_keys) == 24
        for detector in ARM_DETECTORS.values():
            slots = sorted(key[2] for key in optical_keys if key[3] == detector)
            assert slots == list(range(6))
            for slot in range(6):
                value = trace["optical"][(setting, 0, slot, detector)]["value"]
                assert math.isfinite(value)
        window_keys = [key for key in trace["windows"] if key[0] == setting]
        assert len(window_keys) == 24
        for key in window_keys:
            window = trace["windows"][key]
            assert window["valid"] is True and window["reason"] is None
            assert window["window_source_device"] == f"integ_{key[2][-1]}"
            assert window["unit"] == "voltage"
        delivered_keys = {
            key for key in trace["delivered_windows"] if key[0] == setting
        }
        assert delivered_keys == {key for key in expected_delivered if key[0] == setting}
        pending_keys = {
            (entry["setting"], entry["channel"], entry["slot"], entry["window_name"])
            for entry in trace["setting_finals"][setting]["pending_windows"]
        }
        assert pending_keys == {key for key in expected_pending if key[0] == setting}
        assert trace["setting_finals"][setting]["pending_controls"] == []

    # Every issued whole-slot control is applied inside the acquisition window
    # with the exact window value * gain + offset and frozen into the phase.
    for setting in ("x", "p"):
        controls = [
            entry
            for entry in trace["window_controls"]
            if entry["setting"] == setting
        ]
        scheduled = [entry for entry in controls if entry["kind"] == "window_control_scheduled"]
        applied = [entry for entry in controls if entry["kind"] == "window_control_applied"]
        assert len(scheduled) == 4 and len(applied) == 4
        for entry in scheduled + applied:
            assert entry["binding_id"] == "b_phase"
            assert entry["source_channel"] == "HD_A"
            assert entry["window_name"] == "full"
            assert entry["target_instance"] == "pm_fb"
            assert entry["target_param"] == "theta"
            assert entry["target_slot"] == entry["source_slot"] + 2
            assert entry["issuance_slot"] == entry["target_slot"]
            assert entry["source_slot"] in range(4)
            assert entry["target_slot"] in range(2, 6)
            assert entry["computed_s"] == pytest.approx(
                (entry["source_slot"] + 1) * PERIOD + 3e-9, abs=1e-18
            )
            assert entry["available_s"] == pytest.approx(entry["computed_s"], abs=1e-18)
            assert entry["delivered_s"] == pytest.approx(entry["computed_s"], abs=1e-18)
            assert entry["earliest_effective_s"] == pytest.approx(
                entry["computed_s"], abs=1e-18
            )
            assert entry["earliest_effective_s"] <= entry["target_slot"] * PERIOD + 1e-18
            assert entry["earliest_effective_s"] > (entry["target_slot"] - 1) * PERIOD - 1e-18
            assert entry["driver_delay_s"] == pytest.approx(0.0)
            assert entry["control_delay_s"] == pytest.approx(0.0)
            window_value = trace["windows"][
                (setting, 0, "HD_A", entry["source_slot"], "full")
            ]["value"]
            assert entry["value"] == pytest.approx(2.0 * window_value, abs=1e-12)
        for entry in applied:
            assert entry["status"] == "applied"
            assert entry["applied_slot"] == entry["target_slot"]
            slot_state = trace["slot_states"][(setting, 0, entry["target_slot"])]
            assert slot_state["phase_increments"]["pm_fb.theta"] == pytest.approx(
                entry["value"], abs=1e-12
            )
        for entry in scheduled:
            assert entry["status"] == "scheduled"
            assert entry["applied_slot"] is None
        assert len(trace["slot_states"][(setting, 0, 0)]["phase_increments"]) == 0
        assert len(trace["slot_states"][(setting, 0, 1)]["phase_increments"]) == 0
        for slot in range(2, 6):
            state = trace["slot_states"][(setting, 0, slot)]
            assert set(state["phase_increments"]) == {"pm_fb.theta"}
            assert set(state["lo_phases"]) == set(ARM_DETECTORS.values())
            assert all(value == pytest.approx(0.0) for value in state["lo_phases"].values())

    # Gain 2 -> 6 under identical seed/repeat/processes: first differing
    # command, phase and measurement must be causally ordered.
    doc6 = four_way_feedback_doc(
        slots=6,
        gain=6.0,
        offset=0.0,
        driver_delay_s=0.0,
        quadratures=("x", "p"),
    )
    run6 = prepare_engineering_run(
        doc6, four_way_settings(slots=6, quadratures=("x", "p"))
    )
    trace6 = strict_four_way_trace(run6)
    for setting in ("x", "p"):
        windows2 = [
            entry for entry in trace["window_controls"] if entry["setting"] == setting
        ]
        windows6 = [
            entry for entry in trace6["window_controls"] if entry["setting"] == setting
        ]
        assert len(windows2) == len(windows6) == 8
        control_diffs = [
            (a, b)
            for a, b in zip(windows2, windows6, strict=True)
            if abs(float(a["value"]) - float(b["value"])) > 1e-15
        ]
        first_control = min(
            control_diffs, key=lambda pair: (pair[0]["issuance_slot"], pair[0]["source_slot"])
        )
        assert first_control[0]["issuance_slot"] == 2
        assert first_control[0]["source_slot"] == 0
        assert first_control[0]["target_slot"] == 2
        assert first_control[0]["target_instance"] == "pm_fb"
        assert first_control[0]["target_param"] == "theta"
        window0 = trace["windows"][(setting, 0, "HD_A", 0, "full")]["value"]
        assert trace6["windows"][(setting, 0, "HD_A", 0, "full")]["value"] == pytest.approx(
            window0, abs=0.0
        )
        assert first_control[0]["value"] == pytest.approx(2.0 * window0, abs=1e-12)
        assert first_control[1]["value"] == pytest.approx(6.0 * window0, abs=1e-12)

        first_phase_slot = None
        for slot in range(6):
            p2 = trace["slot_states"][(setting, 0, slot)]["phase_increments"]
            p6 = trace6["slot_states"][(setting, 0, slot)]["phase_increments"]
            if p2 != p6:
                first_phase_slot = slot
                assert p2["pm_fb.theta"] == pytest.approx(2.0 * window0, abs=1e-12)
                assert p6["pm_fb.theta"] == pytest.approx(6.0 * window0, abs=1e-12)
                break
            assert p2 == p6
        assert first_phase_slot == 2

        first_measurement = None
        for slot in range(6):
            differing = []
            for arm in ARMS:
                detector = ARM_DETECTORS[arm]
                v2 = trace["optical"][(setting, 0, slot, detector)]["value"]
                v6 = trace6["optical"][(setting, 0, slot, detector)]["value"]
                if abs(v2 - v6) > 1e-15:
                    differing.append((detector, v2, v6))
            if differing:
                first_measurement = (slot, differing)
                break
        assert first_measurement is not None
        assert first_measurement[0] == 2
        assert [item[0] for item in first_measurement[1]] == ["HD_B"]
        assert first_measurement[1][0][1] != first_measurement[1][0][2]
        assert first_control[0]["issuance_slot"] <= first_phase_slot
        assert first_phase_slot == first_measurement[0]

    # The source fixture stayed byte-identical.
    assert FOUR_WAY_FIXTURE.read_text(encoding="utf-8") == original_text


def test_p83_shared_lo_and_independent_arms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short-sequence binding/random-stream check, not a statistical claim."""

    # 1. No perturbation: independent complex amplitude from splitter matrices.
    doc0 = four_way_feedback_doc(
        slots=2,
        gain=2.0,
        arm_phases=dict.fromkeys(ARMS, 0.0),
        quadratures=("x",),
    )
    run0 = prepare_engineering_run(
        doc0, four_way_settings(slots=2, quadratures=("x",))
    )
    for arm in ARMS:
        detector = ARM_DETECTORS[arm]
        expected = arm_expected_amplitude(
            arm, shared_lo_phase=0.0, fixed_phase=0.0
        )
        reference = run0.channels[detector].reference_field
        assert abs(reference.amplitude - expected) == pytest.approx(0.0, abs=1e-15)
        assert cmath.phase(reference.amplitude) == pytest.approx(0.0, abs=1e-12)
        assert reference.power_w == pytest.approx(0.25e-3, rel=1e-12)
    session0 = open_session(run0)
    for slot in range(2):
        transition = advance(session0, unit="slot")
        session0 = transition.session
        frozen = session0.engineering_state.frozen_slot_inputs
        assert frozen is not None and int(frozen["slot"]) == slot
        for arm in ARMS:
            assert frozen["lo_phases"][ARM_DETECTORS[arm]] == pytest.approx(0.0, abs=1e-12)

    # 2. Fixed branch phases 0.1..0.4 rad: phase sign and port mapping.
    fixed = _fixed_phases()
    doc_fixed = four_way_feedback_doc(
        slots=2,
        gain=2.0,
        arm_phases=fixed,
        quadratures=("x",),
    )
    run_fixed = prepare_engineering_run(
        doc_fixed, four_way_settings(slots=2, quadratures=("x",))
    )
    expected_compile_phase: dict[str, float] = {}
    for arm in ARMS:
        detector = ARM_DETECTORS[arm]
        expected = arm_expected_amplitude(
            arm, shared_lo_phase=0.0, fixed_phase=fixed[arm]
        )
        expected_compile_phase[detector] = cmath.phase(expected)
        reference = run_fixed.channels[detector].reference_field
        assert cmath.phase(reference.amplitude) == pytest.approx(
            expected_compile_phase[detector], abs=1e-12
        )
        assert angle_difference(
            cmath.phase(reference.amplitude), expected_compile_phase[detector]
        ) == pytest.approx(0.0, abs=1e-12)
    session_fixed = open_session(run_fixed)
    for _slot in range(2):
        transition = advance(session_fixed, unit="slot")
        session_fixed = transition.session
        frozen = session_fixed.engineering_state.frozen_slot_inputs
        assert frozen is not None
        for arm in ARMS:
            got = float(frozen["lo_phases"][ARM_DETECTORS[arm]])
            want = expected_compile_phase[ARM_DETECTORS[arm]]
            assert abs(angle_difference(got, want)) <= 1e-12

    # 3. Shared AR(1) + four independent arm processes with fixed phases.
    procs = shared_lo_processes()
    assert [item["id"] for item in procs["processes"]] == [
        "LO_AR",
        "ARM_A",
        "ARM_B",
        "ARM_C",
        "ARM_D",
    ]
    assert procs["processes"][0]["a"] == pytest.approx(0.8)
    assert procs["processes"][0]["sigma"] == pytest.approx(0.2)
    assert procs["processes"][0]["initial"] == pytest.approx(0.0)
    for arm in ARMS:
        assert procs["processes"][1 + ARMS.index(arm)]["kind"] == "independent"
        assert procs["processes"][1 + ARMS.index(arm)]["sigma"] == pytest.approx(0.05)
    independent_state = initialize_processes(procs, {"seed": 0, "repeat": 0})
    independent_values: list[dict[str, float]] = []
    for slot in range(4):
        independent_state, values = advance_processes(independent_state, slot)
        independent_values.append(dict(values))
    assert len(independent_values) == 4
    assert all(
        independent_values[slot]["LO_AR"] != independent_values[slot + 1]["LO_AR"]
        for slot in range(3)
    )

    # Count reference propagation advances and process steps per slot: the
    # shared LO process must advance once per slot and all four receivers must
    # reuse that cached slot value, not advance it per arm.
    import cvsim.tdm.processes as processes_module
    import cvsim.tdm.reference_field as reference_module

    original_advance = reference_module.advance_processes
    original_step = processes_module._step_process
    ref_calls: list[tuple[int, dict[str, float], int | None, int | None]] = []
    ref_steps: list[tuple[str, int]] = []
    inside_reference = {"value": False}

    def counting_step(proc: dict[str, Any], slot: int, state: Any) -> float:
        if inside_reference["value"]:
            ref_steps.append((str(proc["id"]), int(slot)))
        return original_step(proc, slot, state)

    def counting_advance(
        state: Any, slot: int
    ) -> tuple[Any, dict[str, float]]:
        inside_reference["value"] = True
        try:
            new_state, values = original_advance(state, slot)
        finally:
            inside_reference["value"] = False
        ref_calls.append(
            (int(slot), dict(values), state.cached_slot, new_state.cached_slot)
        )
        return new_state, values

    monkeypatch.setattr(processes_module, "_step_process", counting_step)
    monkeypatch.setattr(reference_module, "advance_processes", counting_advance)

    doc_proc = four_way_feedback_doc(
        slots=4,
        gain=2.0,
        arm_phases=fixed,
        quadratures=("x",),
    )
    run_proc = prepare_engineering_run(
        doc_proc,
        four_way_settings(slots=4, quadratures=("x",)),
        start={"processes": procs},
    )
    session = open_session(run_proc)
    observed_lo: dict[int, dict[str, float]] = {}
    for _ in range(4):
        transition = advance(session, unit="slot")
        session = transition.session
        frozen = session.engineering_state.frozen_slot_inputs
        assert frozen is not None
        slot = int(frozen["slot"])
        observed_lo[slot] = {
            key: float(value) for key, value in frozen["lo_phases"].items()
        }
    assert sorted(observed_lo) == [0, 1, 2, 3]
    assert [call[0] for call in ref_calls] == [0, 1, 2, 3]
    for slot, values, before_cached, after_cached in ref_calls:
        assert values["LO_AR"] == pytest.approx(
            independent_values[slot]["LO_AR"], abs=1e-12
        )
        assert before_cached == (None if slot == 0 else slot - 1)
        assert after_cached == slot
    expected_step_counts = Counter(
        (process_id, slot)
        for slot in range(4)
        for process_id in ("LO_AR", "ARM_A", "ARM_B", "ARM_C", "ARM_D")
    )
    assert Counter(ref_steps) == expected_step_counts
    assert len(ref_steps) == 4 * 5
    for slot in range(4):
        shared = independent_values[slot]["LO_AR"]
        per_arm_expected: dict[str, float] = {}
        for arm in ARMS:
            detector = ARM_DETECTORS[arm]
            drift = independent_values[slot][f"ARM_{arm}"]
            expected = arm_expected_amplitude(
                arm,
                shared_lo_phase=shared,
                fixed_phase=fixed[arm],
                drift_value=drift,
            )
            want = cmath.phase(expected)
            per_arm_expected[detector] = want
            got = observed_lo[slot][detector]
            assert abs(angle_difference(got, want)) <= 1e-12, (
                f"slot {slot} {detector}: got {got}, expected {want}"
            )
        # Different independent arm draws must not collapse to one common
        # value; the shared AR(1) term is common before arm drift.
        residuals = {
            detector: angle_difference(observed_lo[slot][detector], fixed[arm] + shared)
            for arm, detector in ((arm, ARM_DETECTORS[arm]) for arm in ARMS)
        }
        assert len({round(value, 9) for value in residuals.values()}) == 4
        assert len({round(value, 9) for value in per_arm_expected.values()}) == 4

    # 4. Isolate the C arm fixed offset: A/B/D stay identical, C shifts by +0.37.
    doc_c = four_way_feedback_doc(
        slots=4,
        gain=2.0,
        arm_phases={**fixed, "C": fixed["C"] + 0.37},
        quadratures=("x",),
    )
    run_c = prepare_engineering_run(
        doc_c,
        four_way_settings(slots=4, quadratures=("x",)),
        start={"processes": procs},
    )
    session_c = open_session(run_c)
    observed_c: dict[int, dict[str, float]] = {}
    for _ in range(4):
        transition = advance(session_c, unit="slot")
        session_c = transition.session
        frozen = session_c.engineering_state.frozen_slot_inputs
        assert frozen is not None
        observed_c[int(frozen["slot"])] = {
            key: float(value) for key, value in frozen["lo_phases"].items()
        }
    for slot in range(4):
        for arm in ARMS:
            detector = ARM_DETECTORS[arm]
            delta = angle_difference(observed_c[slot][detector], observed_lo[slot][detector])
            if arm == "C":
                assert abs(angle_difference(delta, 0.37)) <= 1e-12
            else:
                assert abs(delta) <= 1e-12

    # 5. Disable arm perturbations: subtract the independent fixed splitter
    # phase; the residual common term is identical on all four arms.
    procs_shared = shared_lo_processes(arms=False)
    shared_state = initialize_processes(procs_shared, {"seed": 0, "repeat": 0})
    shared_values: list[float] = []
    for slot in range(4):
        shared_state, values = advance_processes(shared_state, slot)
        shared_values.append(float(values["LO_AR"]))
    doc_shared = four_way_feedback_doc(
        slots=4,
        gain=2.0,
        arm_phases=fixed,
        quadratures=("x",),
    )
    run_shared = prepare_engineering_run(
        doc_shared,
        four_way_settings(slots=4, quadratures=("x",)),
        start={"processes": procs_shared},
    )
    session_shared = open_session(run_shared)
    for slot in range(4):
        transition = advance(session_shared, unit="slot")
        session_shared = transition.session
        frozen = session_shared.engineering_state.frozen_slot_inputs
        assert frozen is not None and int(frozen["slot"]) == slot
        shared = shared_values[slot]
        residuals: dict[str, float] = {}
        for arm in ARMS:
            detector = ARM_DETECTORS[arm]
            base_phase = cmath.phase(
                arm_expected_amplitude(
                    arm, shared_lo_phase=0.0, fixed_phase=fixed[arm]
                )
            )
            got = float(frozen["lo_phases"][detector])
            residual = angle_difference(got, base_phase)
            residuals[detector] = residual
            assert abs(angle_difference(residual, shared)) <= 1e-12
        assert max(residuals.values()) - min(residuals.values()) <= 1e-12


# ---------------------------------------------------------------------------
# C: four-way recovery, frozen-configuration recompute and report checks
# ---------------------------------------------------------------------------


def _commit_slot(store: ExperimentStore, exp_id: str, transition: Any) -> Any:
    branch = store.get_branch("main", exp_id)
    return store.commit(
        {
            "experiment_id": exp_id,
            "branch_id": branch["branch_id"],
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
    )


def _run_to_end(
    store: ExperimentStore,
    exp_id: str,
    session: Any,
    *,
    stop_when: Any = None,
) -> tuple[Any, list[Any]]:
    transitions: list[Any] = []
    while session.phase not in ("completed", "cancelled"):
        if (
            session.settled
            and session.setting_index + 1
            >= len(session.prepared_effective.setting_runs)
        ):
            transition = finish_session(session, "completed")
            session = transition.session
            _commit_slot(store, exp_id, transition)
            transitions.append(transition)
            break
        transition = advance(session, unit="slot")
        session = transition.session
        _commit_slot(store, exp_id, transition)
        transitions.append(transition)
        if stop_when is not None and stop_when(session, transition):
            break
    return session, transitions


def _build_completed_parent(
    db_path: Path, exp_id: str, run: Any
) -> ExperimentStore:
    store = ExperimentStore(db_path)
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    session, _ = _run_to_end(store, exp_id, session)
    assert session.phase == "completed"
    return store


def _build_resumed_parent(
    db_path: Path, exp_id: str, run: Any
) -> tuple[ExperimentStore, dict[str, Any]]:
    store = ExperimentStore(db_path)
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    session, _ = _run_to_end(
        store,
        exp_id,
        session,
        stop_when=lambda current, _transition: (
            current.setting_name == "x" and current.completed_slots == 3
        ),
    )
    assert session.setting_name == "x" and session.completed_slots == 3
    first_pending = pending_controls_snapshot(session)
    assert len(first_pending) == 1
    assert first_pending[0]["target_slot"] == 3
    assert first_pending[0]["source_slot"] == 0
    assert first_pending[0]["issuance_slot"] == 2
    assert first_pending[0]["binding_id"] == "b_phase"
    assert first_pending[0]["value"] == pytest.approx(0.4990234374999999, abs=1e-12)
    assert session.engineering_state.control_log[-1]["kind"] == "window_control_scheduled"

    # Close and reopen the SQLite database at the in-flight-control boundary.
    db_string = str(store.path)
    store.close()
    store = ExperimentStore(db_string)
    branch = store.get_branch("main", exp_id)
    loaded = store.load_committed(branch["branch_id"], branch["commit_id"])
    assert loaded.setting_name == "x" and loaded.completed_slots == 3
    assert pending_controls_snapshot(loaded) == first_pending
    session, _ = _run_to_end(
        store,
        exp_id,
        loaded,
        stop_when=lambda current, _transition: (
            current.setting_name == "x"
            and current.completed_slots == 6
            and current.settled
        ),
    )
    assert session.setting_name == "x" and session.completed_slots == 6
    assert session.settled is True
    switch_pending = pending_controls_snapshot(session)
    assert len(switch_pending) == 1
    assert switch_pending[0]["target_slot"] == 6
    assert switch_pending[0]["source_slot"] == 3
    assert switch_pending[0]["issuance_slot"] == 5

    # Reopen again at the x -> p setting transition.
    store.close()
    store = ExperimentStore(db_string)
    branch = store.get_branch("main", exp_id)
    loaded = store.load_committed(branch["branch_id"], branch["commit_id"])
    assert loaded.setting_name == "x" and loaded.settled is True
    assert pending_controls_snapshot(loaded) == switch_pending
    session, _ = _run_to_end(store, exp_id, loaded)
    assert session.phase == "completed"
    return store, {
        "pending_checkpoint": first_pending,
        "switch_checkpoint": switch_pending,
        "db_path": db_string,
    }


def _canonical_sorted(items: Any) -> list[Any]:
    stripped = [strip_identity_fields(dict(item)) for item in items]
    return sorted(stripped, key=lambda item: json.dumps(item, sort_keys=True, default=str))


def _assert_mapping_close(
    got: Any, want: Any, *, tol: float = TOL, label: str = ""
) -> None:
    error, where = max_float_error(got, want)
    assert error <= tol, f"{label}: max error {error} at {where}"


def _normalized_control_map(
    entries: list[dict[str, Any]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    normalized = [
        normalize_control_log_entry(
            entry,
            setting=entry.get("setting"),
            repeat=int(entry.get("repeat", 0) or 0),
        )
        for entry in entries
    ]
    return index_control_log(normalized)


def _assert_control_lists_equal(
    got: list[dict[str, Any]], want: list[dict[str, Any]], *, label: str
) -> None:
    got_map = _normalized_control_map(got)
    want_map = _normalized_control_map(want)
    assert set(got_map) == set(want_map), (
        f"{label}: control keys differ; "
        f"only_got={sorted(set(got_map) - set(want_map))[:3]} "
        f"only_want={sorted(set(want_map) - set(got_map))[:3]}"
    )
    for key in sorted(want_map):
        _assert_mapping_close(
            strip_identity_fields(got_map[key]),
            strip_identity_fields(want_map[key]),
            label=f"{label}.control[{key}]",
        )


def _assert_snapshot_physics_equal(
    got: dict[str, Any], want: dict[str, Any], *, label: str
) -> None:
    for key in ("lo_phases", "phase_increments", "held_phase_increments"):
        _assert_mapping_close(got[key], want[key], label=f"{label}.{key}")
    for key in ("pending_controls", "applied_controls", "pending_windows"):
        _assert_mapping_close(
            _canonical_sorted(got[key]),
            _canonical_sorted(want[key]),
            label=f"{label}.{key}",
        )
    _assert_control_lists_equal(
        got.get("control_log") or [],
        want.get("control_log") or [],
        label=f"{label}.control_log",
    )


def _assert_traces_match(
    got: dict[str, Any],
    want: dict[str, Any],
    *,
    settings: tuple[str, ...] | None = None,
    label: str = "",
    check_final: bool = True,
) -> None:
    active_settings = tuple(settings or sorted(want["setting_finals"]))
    for setting in active_settings:
        for key_name in ("optical", "eng_records", "windows"):
            got_map = {
                key: value for key, value in got[key_name].items() if key[0] == setting
            }
            want_map = {
                key: value for key, value in want[key_name].items() if key[0] == setting
            }
            assert set(got_map) == set(want_map), (
                f"{label}.{setting}.{key_name}: keys differ "
                f"{len(got_map)} vs {len(want_map)}"
            )
            for key in sorted(want_map):
                _assert_mapping_close(
                    strip_identity_fields(got_map[key]),
                    strip_identity_fields(want_map[key]),
                    label=f"{label}.{setting}.{key_name}[{key}]",
                )
        got_slots = {
            key: value
            for key, value in got["slot_states"].items()
            if key[0] == setting
        }
        want_slots = {
            key: value
            for key, value in want["slot_states"].items()
            if key[0] == setting
        }
        assert set(got_slots) == set(want_slots), (
            f"{label}.{setting}.slot_states keys differ"
        )
        for key in sorted(want_slots):
            g = got_slots[key]
            w = want_slots[key]
            for discrete in (
                "setting",
                "repeat",
                "slot",
                "completed_slots",
                "settled",
                "frozen_slot",
            ):
                assert g[discrete] == w[discrete], (
                    f"{label}.{setting}.slot[{key}].{discrete}: "
                    f"{g[discrete]} != {w[discrete]}"
                )
            _assert_snapshot_physics_equal(
                g, w, label=f"{label}.{setting}.slot_state[{key}]"
            )
        if setting in got["setting_finals"] and setting in want["setting_finals"]:
            _assert_snapshot_physics_equal(
                got["setting_finals"][setting],
                want["setting_finals"][setting],
                label=f"{label}.{setting}.setting_final",
            )
    got_controls = [
        entry
        for entry in got["window_controls"]
        if entry.get("setting") in active_settings
    ]
    want_controls = [
        entry
        for entry in want["window_controls"]
        if entry.get("setting") in active_settings
    ]
    _assert_control_lists_equal(
        got_controls, want_controls, label=f"{label}.window_controls"
    )
    if check_final and got.get("final_snapshot") and want.get("final_snapshot"):
        _assert_snapshot_physics_equal(
            got["final_snapshot"],
            want["final_snapshot"],
            label=f"{label}.final_snapshot",
        )


def _delivery_semantics(entry: dict[str, Any]) -> dict[str, Any]:
    norm = normalize_delivered_window(entry)
    return {
        key: norm[key]
        for key in (
            "setting",
            "repeat",
            "channel",
            "slot",
            "window_name",
            "value",
            "valid",
            "reason",
            "unit",
            "measured_s",
            "available_s",
            "delivered_s",
            "triggers_control",
            "binding_id",
            "binding_ids",
            "window_source_device",
            "calibration_version",
            "quantized",
            "adc_latency_s",
            "chain_delay_s",
        )
    }


def _pending_window_semantics(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "setting": entry.get("setting"),
        "repeat": int(entry.get("repeat", entry.get("round", 0)) or 0),
        "channel": entry.get("channel") or entry.get("detector"),
        "slot": int(entry.get("slot", -1)),
        "window_name": entry.get("window_name") or entry.get("name"),
        "value": entry.get("value"),
        "valid": bool(entry.get("valid")),
        "reason": entry.get("reason"),
        "unit": entry.get("unit"),
        "measured_s": entry.get("measured_s"),
        "available_s": entry.get("available_s"),
        "triggers_control": entry.get("triggers_control"),
        "binding_id": entry.get("binding_id"),
        "window_source_device": entry.get("window_source_device"),
    }


def _window_delivery_map(
    entries: list[dict[str, Any]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    out: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in entries:
        item = _delivery_semantics(entry)
        key = (
            item["setting"],
            item["repeat"],
            item["channel"],
            item["slot"],
            item["window_name"],
        )
        out[key] = item
    return out


def _pending_window_map(
    entries: list[dict[str, Any]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    out: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in entries:
        item = _pending_window_semantics(entry)
        key = (
            item["setting"],
            item["repeat"],
            item["channel"],
            item["slot"],
            item["window_name"],
        )
        out[key] = item
    return out


def _report_optical_map(
    entries: list[dict[str, Any]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    return {
        (
            str(entry["setting"]),
            int(entry.get("repeat", 0)),
            int(entry["slot"]),
            str(entry["instance"]),
        ): entry
        for entry in entries
    }


def _strict_optical_map(
    strict: dict[str, Any], setting: str
) -> dict[tuple[Any, ...], dict[str, Any]]:
    return {key: value for key, value in strict["optical"].items() if key[0] == setting}


def _first_control_difference(
    original: dict[str, Any], target: dict[str, Any], setting: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    def scheduled(trace: dict[str, Any]) -> dict[int, dict[str, Any]]:
        return {
            int(entry["source_slot"]): entry
            for entry in trace["window_controls"]
            if entry["setting"] == setting
            and entry["kind"] == "window_control_scheduled"
        }

    base = scheduled(original)
    new = scheduled(target)
    assert set(base) == set(new)
    for source_slot in sorted(base):
        if abs(float(base[source_slot]["value"]) - float(new[source_slot]["value"])) > 0:
            return base[source_slot], new[source_slot]
    raise AssertionError("no differing control found")


def _first_phase_difference(
    original: dict[str, Any], target: dict[str, Any], setting: str
) -> tuple[int, dict[str, float], dict[str, float]]:
    for slot in range(6):
        before = original["slot_states"][(setting, 0, slot)]["phase_increments"]
        after = target["slot_states"][(setting, 0, slot)]["phase_increments"]
        if before != after:
            return slot, before, after
    raise AssertionError("no differing phase found")


def _first_optical_difference(
    original: dict[str, Any], target: dict[str, Any], setting: str
) -> tuple[int, list[tuple[str, float, float]]]:
    for slot in range(6):
        differing: list[tuple[str, float, float]] = []
        for arm in ARMS:
            detector = ARM_DETECTORS[arm]
            before = original["optical"][(setting, 0, slot, detector)]["value"]
            after = target["optical"][(setting, 0, slot, detector)]["value"]
            if abs(before - after) > 0:
                differing.append((detector, before, after))
        if differing:
            return slot, differing
    raise AssertionError("no differing optical measurement found")


def _assert_report_matches_strict(
    report: dict[str, Any],
    *,
    target: dict[str, Any],
    original: dict[str, Any],
    setting: str,
    selection: tuple[int, int],
    detector: str,
    parent_commit_id: str,
    label: str = "",
) -> None:
    meta = report["recompute"]
    assert meta["mode"] == "closed_loop"
    assert meta["execution"] == "feedback_resim"
    assert meta["category"] == "control_gain"
    assert meta["preview_kind"] == "feedback_resim"
    assert meta["feedback_resimulation"] is True
    assert meta["new_experiment_id"]
    source = report["source"]
    assert source["experiment_id"] == meta["parent"]["experiment_id"]
    assert source["branch"] == "main"
    assert source["commit_id"] == parent_commit_id
    assert source["setting"] == setting
    assert source["detector"] == detector
    assert source["repeat"] == 0
    assert source["slot_start"] == selection[0]
    assert source["slot_stop"] == selection[1]

    rows = report["rows"]
    assert [row["slot"] for row in rows] == list(range(selection[0], selection[1]))
    for row in rows:
        slot = int(row["slot"])
        assert row["setting"] == setting
        assert row["repeat"] == 0
        assert row["detector"] == detector
        assert row["source"]["commit_id"] == parent_commit_id
        assert row["source"]["new_experiment_id"] == meta["new_experiment_id"]
        record = row["delivery"]["record"]
        engineering = target["eng_records"][(setting, 0, slot, detector)]
        _assert_mapping_close(
            {
                "value": record["value"],
                "normalized_value": record["normalized_value"],
                "measured_s": record["measured_s"],
                "available_s": record["available_s"],
                "delivered_s": record["delivered_s"],
                "valid": record["valid"],
                "reason": record["reason"],
                "quantized": record["quantized"],
                "saturated": record["saturated"],
            },
            {
                "value": engineering["value"],
                "normalized_value": engineering["normalized_value"],
                "measured_s": engineering["measured_s"],
                "available_s": engineering["available_s"],
                "delivered_s": engineering["delivered_s"],
                "valid": engineering["valid"],
                "reason": engineering["reason"],
                "quantized": engineering["quantized"],
                "saturated": engineering["saturated"],
            },
            label=f"{label}.row[{slot}].delivery_record",
        )
        assert row["delivery"]["delivered"] is True
        assert row["delivery"]["pending"] is False
        assert len(row["windows"]) == 1
        window = row["windows"][0]
        assert window["name"] == "full"
        assert window["relative_start_s"] == pytest.approx(0.0, abs=1e-18)
        assert window["relative_stop_s"] == pytest.approx(PERIOD, abs=1e-18)
        assert window["window_source_device"] == "integ_A"
        assert window["triggers_control"] is True
        assert window["prefix_reused"] is False and window["regenerated"] is True
        target_window = target["windows"][(setting, 0, detector, slot, "full")]
        original_window = original["windows"][(setting, 0, detector, slot, "full")]
        assert window["new"] == pytest.approx(target_window["value"], abs=1e-12)
        assert window["original"] == pytest.approx(original_window["value"], abs=1e-12)
        assert window["start_s"] == pytest.approx(target_window["start_s"], abs=1e-18)
        assert window["stop_s"] == pytest.approx(target_window["stop_s"], abs=1e-18)
        assert window["original_window"]["window_source_device"] == "integ_A"
        assert window["difference"] == pytest.approx(
            target_window["value"] - original_window["value"], abs=1e-12
        )

    # Optical records: four detectors x six slots = 24 for each setting.
    optical_records = meta["optical_records"]
    assert len(optical_records) == 24
    report_optical = _report_optical_map(optical_records)
    strict_optical = _strict_optical_map(target, setting)
    assert set(report_optical) == set(strict_optical)
    for key, want in strict_optical.items():
        _assert_mapping_close(
            report_optical[key],
            want,
            label=f"{label}.optical_records[{key}]",
        )

    # Delivered windows: the independent timetable yields 16 delivered and
    # 8 pending (tail) for six slots.
    delivered = meta["delivered_windows"]
    assert len(delivered) == 16
    report_delivered = _window_delivery_map(delivered)
    strict_delivered = _window_delivery_map(
        [
            value
            for key, value in target["delivered_windows"].items()
            if key[0] == setting
        ]
    )
    assert set(report_delivered) == set(strict_delivered)
    assert {key[3] for key in report_delivered} == {0, 1, 2, 3}
    for key, want in strict_delivered.items():
        _assert_mapping_close(
            report_delivered[key],
            want,
            label=f"{label}.delivered_windows[{key}]",
        )
    pending = meta["pending_windows"]
    assert len(pending) == 8
    report_pending = _pending_window_map(pending)
    strict_pending = _pending_window_map(
        target["setting_finals"][setting]["pending_windows"]
    )
    assert set(report_pending) == set(strict_pending)
    assert {key[3] for key in report_pending} == {4, 5}
    for key, want in strict_pending.items():
        _assert_mapping_close(
            report_pending[key],
            want,
            label=f"{label}.pending_windows[{key}]",
        )

    # In-flight control tail target slot 6.
    report_pending_controls = [
        normalize_pending_control(entry)
        for entry in meta["pending_controls"]["engineering"]
    ]
    strict_pending_controls = target["setting_finals"][setting]["pending_controls"]
    assert len(report_pending_controls) == len(strict_pending_controls) == 1
    _assert_mapping_close(
        _canonical_sorted(report_pending_controls),
        _canonical_sorted(strict_pending_controls),
        label=f"{label}.pending_controls",
    )
    assert report_pending_controls[0]["target_slot"] == 6
    assert report_pending_controls[0]["source_slot"] == 3
    assert report_pending_controls[0]["issuance_slot"] == 5
    assert meta["pending_controls"]["optical"] == []

    # Control log (7 entries at x: 4 scheduled, 3 applied; target slot 6 stays
    # in flight) aligns with the independent strict trace.
    report_controls = meta["control_log"]
    strict_controls = [
        entry for entry in target["window_controls"] if entry["setting"] == setting
    ]
    assert len(report_controls) == len(strict_controls) == 7
    _assert_control_lists_equal(
        report_controls, strict_controls, label=f"{label}.control_log"
    )

    # Per-slot LO phases and phase increments match the strict trace.
    phase_by_slot = meta["phase_by_slot"]
    assert set(phase_by_slot) == {str(slot) for slot in range(6)}
    for slot in range(6):
        got_phase = phase_by_slot[str(slot)]
        want_state = target["slot_states"][(setting, 0, slot)]
        assert int(got_phase["slot"]) == slot
        assert got_phase["setting"] == setting
        assert int(got_phase["repeat"]) == 0
        _assert_mapping_close(
            got_phase["phase_increments"],
            want_state["phase_increments"],
            label=f"{label}.phase_by_slot[{slot}].phase_increments",
        )
        _assert_mapping_close(
            got_phase["lo_phases"],
            want_state["lo_phases"],
            label=f"{label}.phase_by_slot[{slot}].lo_phases",
        )

    # First differences are derived independently from the strict parent and
    # gain-6 traces, in causal order: command -> phase -> measurement.
    base_control, new_control = _first_control_difference(original, target, setting)
    first_phase_slot, base_phase_inc, new_phase_inc = _first_phase_difference(
        original, target, setting
    )
    first_optical_slot, differing_measurements = _first_optical_difference(
        original, target, setting
    )
    first_actual = meta["first_actual_difference"]
    first_control = meta["first_different_control"]
    first_phase = meta["first_different_phase"]
    first_optical = meta["first_optical_difference"]
    assert first_control["issuance_slot"] == int(base_control["issuance_slot"]) == 2
    assert first_control["target_slot"] == int(base_control["target_slot"]) == 3
    assert first_control["source_slot"] == int(base_control["source_slot"]) == 0
    assert first_control["target"] == "pm_fb.theta"
    assert first_control["original"] == pytest.approx(base_control["value"], abs=1e-12)
    assert first_control["new"] == pytest.approx(new_control["value"], abs=1e-12)
    assert first_phase_slot == 3
    assert first_phase["slot"] == first_phase_slot
    assert first_phase["target"] == "pm_fb.theta"
    assert first_phase["original"] == pytest.approx(
        base_phase_inc["pm_fb.theta"], abs=1e-12
    )
    assert first_phase["new"] == pytest.approx(new_phase_inc["pm_fb.theta"], abs=1e-12)
    assert first_optical_slot == 3
    assert first_optical["slot"] == first_optical_slot
    assert first_optical["op"] == "homodyne"
    matching = [
        item for item in differing_measurements if item[0] == first_optical["instance"]
    ]
    assert matching, (
        f"{label}: report first optical {first_optical['instance']} not in "
        f"{differing_measurements}"
    )
    assert first_optical["original"] == pytest.approx(matching[0][1], abs=1e-12)
    assert first_optical["new"] == pytest.approx(matching[0][2], abs=1e-12)
    assert first_optical["instance"] == "HD_B"
    assert first_actual["slot"] == first_optical_slot
    assert first_actual["first_control_issuance_slot"] == 2
    assert first_actual["first_control_target_slot"] == 3
    assert first_actual["phase"]["slot"] == first_phase_slot
    assert first_actual["measurement"]["slot"] == first_optical_slot
    assert first_actual["control"]["issuance_slot"] == 2
    assert first_actual["control"]["target_slot"] == 3
    assert meta["first_different_phase_slot"] == 3
    assert meta["first_optical_difference_slot"] == 3
    assert first_control["issuance_slot"] <= first_phase_slot
    assert first_phase_slot == first_optical_slot

    # Final readouts match the strict target setting.
    final_readouts = meta["final_readouts"]
    assert len(final_readouts) == 24
    final_map = _report_optical_map(final_readouts)
    assert set(final_map) == set(strict_optical)
    for key, want in strict_optical.items():
        got = final_map[key]
        assert got["value"] == pytest.approx(want["value"], abs=1e-12)
        assert got["op"] == want["op"] and got["port"] == want["port"]
    assert meta["active_state"]["setting"] == setting
    assert int(meta["active_state"]["completed_slots"]) == 6
    assert meta["selection_range"] == list(selection)
    assert meta["slot_range"] == list(selection)
    assert meta["display_range"] == list(selection)


def _report_physical_compare_key(report: dict[str, Any]) -> dict[str, Any]:
    from tests.test_lab_feedback_recompute import _p82_physical_report

    return strip_identity_fields(_p82_physical_report(report))


def test_p83_four_way_resume_and_recompute(tmp_path: Path) -> None:
    procs = shared_lo_processes()
    doc_parent = four_way_feedback_doc(
        slots=6,
        gain=2.0,
        offset=0.0,
        driver_delay_s=50e-9,
        quadratures=("x", "p"),
    )
    settings_parent = four_way_settings(slots=6, quadratures=("x", "p"))
    run_parent = prepare_engineering_run(
        doc_parent, settings_parent, start={"processes": copy.deepcopy(procs)}
    )
    strict_parent = strict_four_way_trace(run_parent)

    # 1. Continuous parent store.
    parent_store = _build_completed_parent(
        tmp_path / "parent-continuous.db", "p83-parent", run_parent
    )
    parent_branch = parent_store.get_branch("main", "p83-parent")
    parent_commit_id = parent_branch["commit_id"]
    parent_lineage_len = len(
        parent_store.resolve_lineage("p83-parent", parent_branch["branch_id"])["lineage"]
    )
    parent_trace = derived_store_trace(parent_store, "p83-parent")
    _assert_traces_match(
        parent_trace,
        strict_parent,
        label="continuous_parent",
    )

    # 2. Pause/reopen at an in-flight command checkpoint and at x -> p switch.
    resumed_store, checkpoints = _build_resumed_parent(
        tmp_path / "parent-resumed.db", "p83-resumed", run_parent
    )
    resumed_trace = derived_store_trace(resumed_store, "p83-resumed")
    _assert_traces_match(
        resumed_trace,
        strict_parent,
        label="resumed_parent",
    )
    # Suffix after both checkpoints matches the independent continuous run.
    for key, value in strict_parent["slot_states"].items():
        _assert_snapshot_physics_equal(
            resumed_trace["slot_states"][key],
            value,
            label=f"resumed_suffix[{key}]",
        )
    assert checkpoints["pending_checkpoint"][0]["target_slot"] == 3
    assert checkpoints["switch_checkpoint"][0]["target_slot"] == 6
    resumed_store.close()

    # 3. Strict reference with controller gain fixed to 6.
    doc_gain6 = four_way_feedback_doc(
        slots=6,
        gain=6.0,
        offset=0.0,
        driver_delay_s=50e-9,
        quadratures=("x", "p"),
    )
    run_gain6 = prepare_engineering_run(
        doc_gain6, settings_parent, start={"processes": copy.deepcopy(procs)}
    )
    strict_gain6 = strict_four_way_trace(run_gain6)

    # 4. Frozen-configuration recompute for both settings using low-level
    #    plan_recompute + recompute_feedback_session.
    for setting, exp_suffix in (("x", "x"), ("p", "p")):
        source = {
            "experiment_id": "p83-parent",
            "branch": "main",
            "detector": "HD_A",
            "setting": setting,
            "slot_start": 2,
            "slot_stop": 4,
        }
        change = {
            "kind": "control_gain",
            "binding_id": "b_phase",
            "gain": 6.0,
            "offset": 0.0,
        }
        plan = plan_recompute(parent_store, source, change)
        assert plan.execution == "feedback_resim"
        assert plan.category == "control_gain"
        report = recompute_feedback_session(
            parent_store, plan, experiment_id=f"p83-derived-{exp_suffix}"
        ).to_dict()
        meta = report["recompute"]
        derived_id = meta["new_experiment_id"]
        assert derived_id == f"p83-derived-{exp_suffix}"
        _assert_report_matches_strict(
            report,
            target=strict_gain6,
            original=strict_parent,
            setting=setting,
            selection=(2, 4),
            detector="HD_A",
            parent_commit_id=parent_commit_id,
            label=f"lowlevel-{setting}",
        )
        derived_trace = derived_store_trace(parent_store, derived_id)
        _assert_traces_match(
            derived_trace,
            strict_gain6,
            label=f"derived-{setting}",
        )
        # Re-running the same frozen plan on the committed derived experiment
        # recovers the same physical report without appending extra commits.
        lineage_before = len(
            parent_store.resolve_lineage(
                derived_id, parent_store.get_branch("main", derived_id)["branch_id"]
            )["lineage"]
        )
        recovered_report = recompute_feedback_session(
            parent_store, plan, experiment_id=f"p83-derived-{exp_suffix}"
        ).to_dict()
        assert lineage_before == 13
        assert len(
            parent_store.resolve_lineage(
                derived_id, parent_store.get_branch("main", derived_id)["branch_id"]
            )["lineage"]
        ) == 13
        assert _report_physical_compare_key(recovered_report) == (
            _report_physical_compare_key(report)
        )
        assert recovered_report["report_id"] == report["report_id"]

    # Parent remains untouched by all low-level recomputes.
    after_branch = parent_store.get_branch("main", "p83-parent")
    assert after_branch["commit_id"] == parent_commit_id
    assert after_branch["version"] == parent_branch["version"]
    assert len(
        parent_store.resolve_lineage("p83-parent", parent_branch["branch_id"])["lineage"]
    ) == parent_lineage_len

    # 5. Swap x/p order and compare with single-setting strict references.
    _verify_order_swap_and_single(tmp_path, procs)

    # 6. Real API report persistence/reopen/export and report insert failure
    #    recovery with the same command id.
    parent_store = _verify_api_report_and_fault(
        tmp_path,
        parent_store,
        parent_commit_id,
        strict_gain6,
        strict_parent,
    )

    # 7. Policy API branch creation vs low-level policy replay.
    _verify_policy_api_and_replay(tmp_path, procs)
    parent_store.close()



def _assert_report_target_side_matches_strict(
    report: dict[str, Any],
    *,
    target: dict[str, Any],
    setting: str,
    selection: tuple[int, int],
    detector: str,
    label: str = "",
) -> None:
    meta = report["recompute"]
    source = report["source"]
    assert source["setting"] == setting
    assert source["detector"] == detector
    assert source["slot_start"] == selection[0]
    assert source["slot_stop"] == selection[1]
    rows = report["rows"]
    assert [row["slot"] for row in rows] == list(range(selection[0], selection[1]))
    for row in rows:
        slot = int(row["slot"])
        record = row["delivery"]["record"]
        engineering = target["eng_records"][(setting, 0, slot, detector)]
        assert record["value"] == pytest.approx(engineering["value"], abs=1e-12)
        assert record["normalized_value"] == pytest.approx(
            engineering["normalized_value"], abs=1e-12
        )
        assert record["measured_s"] == pytest.approx(
            engineering["measured_s"], abs=1e-18
        )
        assert record["available_s"] == pytest.approx(
            engineering["available_s"], abs=1e-18
        )
        assert record["delivered_s"] == pytest.approx(
            engineering["delivered_s"], abs=1e-18
        )
        window = row["windows"][0]
        target_window = target["windows"][(setting, 0, detector, slot, "full")]
        assert window["new"] == pytest.approx(target_window["value"], abs=1e-12)
        assert window["start_s"] == pytest.approx(target_window["start_s"], abs=1e-18)
        assert window["stop_s"] == pytest.approx(target_window["stop_s"], abs=1e-18)
        assert window["window_source_device"] == "integ_A"
        assert window["triggers_control"] is True

    optical = meta["optical_records"]
    assert len(optical) == 24
    report_optical = _report_optical_map(optical)
    strict_optical = _strict_optical_map(target, setting)
    assert set(report_optical) == set(strict_optical)
    for key, want in strict_optical.items():
        _assert_mapping_close(
            report_optical[key], want, label=f"{label}.optical[{key}]"
        )
    report_delivered = _window_delivery_map(meta["delivered_windows"])
    strict_delivered = _window_delivery_map(
        [
            value
            for key, value in target["delivered_windows"].items()
            if key[0] == setting
        ]
    )
    assert len(report_delivered) == 16
    assert set(report_delivered) == set(strict_delivered)
    for key, want in strict_delivered.items():
        _assert_mapping_close(
            report_delivered[key], want, label=f"{label}.delivered[{key}]"
        )
    report_pending = _pending_window_map(meta["pending_windows"])
    strict_pending = _pending_window_map(
        target["setting_finals"][setting]["pending_windows"]
    )
    assert len(report_pending) == 8
    assert set(report_pending) == set(strict_pending)
    for key, want in strict_pending.items():
        _assert_mapping_close(
            report_pending[key], want, label=f"{label}.pending[{key}]"
        )
    _assert_control_lists_equal(
        meta["control_log"],
        [
            entry
            for entry in target["window_controls"]
            if entry["setting"] == setting
        ],
        label=f"{label}.control_log",
    )
    for slot in range(6):
        want_state = target["slot_states"][(setting, 0, slot)]
        got = meta["phase_by_slot"][str(slot)]
        _assert_mapping_close(
            got["phase_increments"],
            want_state["phase_increments"],
            label=f"{label}.phase[{slot}].increments",
        )
        _assert_mapping_close(
            got["lo_phases"],
            want_state["lo_phases"],
            label=f"{label}.phase[{slot}].lo",
        )
    final_map = _report_optical_map(meta["final_readouts"])
    assert set(final_map) == set(strict_optical)
    for key, want in strict_optical.items():
        assert final_map[key]["value"] == pytest.approx(want["value"], abs=1e-12)


def _verify_order_swap_and_single(
    tmp_path: Path, procs: dict[str, Any]
) -> None:
    swapped = ("p", "x")
    doc_parent = four_way_feedback_doc(
        slots=6,
        gain=2.0,
        offset=0.0,
        driver_delay_s=50e-9,
        quadratures=swapped,
    )
    run_parent = prepare_engineering_run(
        doc_parent,
        four_way_settings(slots=6, quadratures=swapped),
        start={"processes": copy.deepcopy(procs)},
    )
    strict_parent = strict_four_way_trace(run_parent)
    store = _build_completed_parent(
        tmp_path / "parent-swapped.db", "p83-swap", run_parent
    )
    swapped_parent_trace = derived_store_trace(store, "p83-swap")
    _assert_traces_match(
        swapped_parent_trace,
        strict_parent,
        label="swapped_parent",
    )
    commit_id = store.get_branch("main", "p83-swap")["commit_id"]

    doc_gain6 = four_way_feedback_doc(
        slots=6,
        gain=6.0,
        offset=0.0,
        driver_delay_s=50e-9,
        quadratures=swapped,
    )
    run_gain6 = prepare_engineering_run(
        doc_gain6,
        four_way_settings(slots=6, quadratures=swapped),
        start={"processes": copy.deepcopy(procs)},
    )
    strict_gain6 = strict_four_way_trace(run_gain6)

    single: dict[str, dict[str, Any]] = {}
    for setting in ("x", "p"):
        doc_single = four_way_feedback_doc(
            slots=6,
            gain=6.0,
            offset=0.0,
            driver_delay_s=50e-9,
            quadratures=(setting,),
        )
        run_single = prepare_engineering_run(
            doc_single,
            four_way_settings(slots=6, quadratures=(setting,)),
            start={"processes": copy.deepcopy(procs)},
        )
        assert [item.name for item in run_single.prepared.setting_runs] == [setting]
        single[setting] = strict_four_way_trace(run_single)
        _assert_traces_match(
            strict_gain6,
            single[setting],
            settings=(setting,),
            label=f"swapped_strict_vs_single_{setting}",
            check_final=False,
        )

    for setting in ("x", "p"):
        source = {
            "experiment_id": "p83-swap",
            "branch": "main",
            "detector": "HD_A",
            "setting": setting,
            "slot_start": 2,
            "slot_stop": 4,
        }
        change = {
            "kind": "control_gain",
            "binding_id": "b_phase",
            "gain": 6.0,
            "offset": 0.0,
        }
        plan = plan_recompute(store, source, change)
        assert plan.execution == "feedback_resim"
        report = recompute_feedback_session(
            store, plan, experiment_id=f"p83-swap-derived-{setting}"
        ).to_dict()
        _assert_report_matches_strict(
            report,
            target=strict_gain6,
            original=strict_parent,
            setting=setting,
            selection=(2, 4),
            detector="HD_A",
            parent_commit_id=commit_id,
            label=f"swapped-report-{setting}",
        )
        _assert_report_target_side_matches_strict(
            report,
            target=single[setting],
            setting=setting,
            selection=(2, 4),
            detector="HD_A",
            label=f"single-report-{setting}",
        )
        derived_trace = derived_store_trace(
            store, f"p83-swap-derived-{setting}"
        )
        _assert_traces_match(
            derived_trace,
            strict_gain6,
            label=f"swapped-derived-{setting}",
        )
        _assert_traces_match(
            derived_trace,
            single[setting],
            settings=(setting,),
            label=f"swapped-derived-vs-single-{setting}",
            check_final=False,
        )
    store.close()


def _semantic_report(value: dict[str, Any]) -> Any:
    from tests.test_lab_feedback_recompute import _p82_physical_report

    base = _p82_physical_report(copy.deepcopy(value))
    skip = {
        "event_id",
        "control_id",
        "source_event_id",
        "record_id",
        "id",
        "engineering_identity",
        "session_identity",
        "settings_fingerprint",
        "config_fingerprint",
        "applied_control_ids",
        "overridden_control_ids",
    }

    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                key: clean(child)
                for key, child in item.items()
                if key not in skip
            }
        if isinstance(item, list):
            return [clean(child) for child in item]
        return item

    return clean(base)


def _api_expected_head(
    store: ExperimentStore, exp_id: str, branch: str = "main"
) -> dict[str, Any]:
    row = store.get_branch(branch, exp_id)
    session = store.load_committed(row["branch_id"], row["commit_id"])
    return {
        "commit_id": row["commit_id"],
        "version": row["version"],
        "cursor": {
            "setting": session.setting_name,
            "setting_index": session.setting_index,
            "phase": session.phase,
            "slot": session.run_state.slot,
            "event_index": session.run_state.event_index,
            "slot_open": bool(session.run_state.slot_open),
            "completed_slots": session.completed_slots,
        },
    }


def _verify_api_report_and_fault(
    tmp_path: Path,
    store: ExperimentStore,
    parent_commit_id: str,
    strict_gain6: dict[str, Any],
    strict_parent: dict[str, Any],
) -> ExperimentStore:
    from fastapi.testclient import TestClient

    from cvsim.lab.experiment_commands import (
        configure_default_service,
        reset_default_service,
    )
    from cvsim.lab.server import app
    from tests.test_lab_feedback_recompute import _parent_snapshot

    client = TestClient(app)
    exp_id = "p83-parent"
    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }
    source = {
        "experiment_id": exp_id,
        "branch": "main",
        "detector": "HD_A",
        "setting": "x",
        "slot_start": 2,
        "slot_stop": 4,
    }
    parent_branch_id = store.get_branch("main", exp_id)["branch_id"]
    parent_before = _parent_snapshot(store, exp_id)
    before_experiments = {
        item["experiment_id"] for item in store.list_experiments()
    }
    before_reports = {
        item["report_id"] for item in store.list_reports(exp_id, parent_branch_id)
    }
    configure_default_service(store=store)
    reopened: ExperimentStore | None = None
    try:
        preview_resp = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/preview",
            json={"source": source, "change": change},
        )
        assert preview_resp.status_code == 200, preview_resp.text
        preview = preview_resp.json()
        assert preview["execution"] == "feedback_resim"
        command_id = "cmd-p83-api-x"
        body = {
            "command_id": command_id,
            "op": "recompute",
            "change": change,
            "source": source,
            "preview_digest": preview["preview_digest"],
            "expected_head": _api_expected_head(store, exp_id),
        }
        first = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/execute",
            json=body,
        )
        assert first.status_code == 200, first.text
        first_receipt = first.json()
        assert first_receipt["status"] == "completed"
        assert first_receipt["duplicate"] is False
        detail = first_receipt["detail"]
        report = detail["report"]
        report_id = detail["report_id"]
        new_exp_id = detail["new_experiment_id"]
        assert new_exp_id == f"{exp_id}~r~{command_id}"
        assert report["report_id"] == report_id
        assert report["execution"]["command_id"] == command_id
        assert report["recompute"]["new_experiment_id"] == new_exp_id
        assert detail["comparison"] is not None
        _assert_report_matches_strict(
            report,
            target=strict_gain6,
            original=strict_parent,
            setting="x",
            selection=(2, 4),
            detector="HD_A",
            parent_commit_id=parent_commit_id,
            label="api-first",
        )
        new_experiments = {
            item["experiment_id"] for item in store.list_experiments()
        } - before_experiments
        assert new_experiments == {new_exp_id}
        stored_reports = store.list_reports(exp_id, parent_branch_id)
        assert {item["report_id"] for item in stored_reports} == before_reports | {report_id}
        stored = store.get_report(exp_id, parent_branch_id, report_id)
        assert stored is not None and stored["kind"] == "recompute_feedback"
        assert stored["payload"]["rows"] == report["rows"]

        # Same command before reopen.
        dup = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/execute",
            json=body,
        )
        assert dup.status_code == 200, dup.text
        dup_receipt = dup.json()
        assert dup_receipt["duplicate"] is True
        assert dup_receipt["detail"]["report_id"] == report_id
        assert dup_receipt["detail"]["new_experiment_id"] == new_exp_id
        assert dup_receipt["detail"]["report"] == report

        # Reopen the SQLite database and verify report list/detail/JSON/CSV.
        db_path = str(store.path)
        reset_default_service()
        store.close()
        reopened = ExperimentStore(db_path)
        configure_default_service(store=reopened)
        list_resp = client.get(
            f"/network/experiments/{exp_id}/branches/main/recompute/reports"
        )
        assert list_resp.status_code == 200, list_resp.text
        listed_ids = {item["report_id"] for item in list_resp.json()["reports"]}
        assert report_id in listed_ids
        detail_resp = client.get(
            f"/network/experiments/{exp_id}/branches/main/recompute/reports/{report_id}"
        )
        assert detail_resp.status_code == 200, detail_resp.text
        reopened_report = detail_resp.json()["report"]
        assert reopened_report == report
        assert detail_resp.json()["needs_recompute"] is False
        exported_json = client.get(
            f"/network/experiments/{exp_id}/branches/main/recompute/reports/{report_id}/export",
            params={"format": "json"},
        )
        assert exported_json.status_code == 200, exported_json.text
        exported = exported_json.json()
        assert exported["report"]["report_id"] == report_id
        assert exported["report"]["rows"] == report["rows"]
        assert exported["report"]["recompute"]["new_experiment_id"] == new_exp_id
        assert exported["checksum"]["value"]
        exported_csv = client.get(
            f"/network/experiments/{exp_id}/branches/main/recompute/reports/{report_id}/export",
            params={"format": "csv"},
        )
        assert exported_csv.status_code == 200, exported_csv.text
        csv_rows = list(csv.reader(io.StringIO(exported_csv.text)))
        header = csv_rows[0]
        assert header[:6] == [
            "detector",
            "setting",
            "repeat",
            "slot",
            "source_commit_id",
            "source_block_id",
        ]
        assert len(csv_rows) == 1 + len(report["rows"]) * len(report["rows"][0]["windows"]) == 3
        csv_col = {name: index for index, name in enumerate(header)}
        for offset, report_row in enumerate(report["rows"]):
            cells = csv_rows[1 + offset]
            window = report_row["windows"][0]
            assert cells[csv_col["detector"]] == "HD_A"
            assert cells[csv_col["setting"]] == "x"
            assert cells[csv_col["slot"]] == str(report_row["slot"])
            assert cells[csv_col["window"]] == "full"
            assert cells[csv_col["source_commit_id"]] == parent_commit_id
            assert float(cells[csv_col["original"]]) == pytest.approx(
                window["original"], abs=1e-12
            )
            assert float(cells[csv_col["new"]]) == pytest.approx(
                window["new"], abs=1e-12
            )
        visible_rows = reopened_report["rows"]
        assert [row["slot"] for row in visible_rows] == [2, 3]
        assert all(row["setting"] == "x" for row in visible_rows)
        assert all(row["detector"] == "HD_A" for row in visible_rows)
        assert all(row["delivery"]["delivered"] is True for row in visible_rows)

        # Third identical command after reopen: still exactly one derived
        # experiment and one report for this command.
        third = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/execute",
            json=body,
        )
        assert third.status_code == 200, third.text
        third_receipt = third.json()
        assert third_receipt["duplicate"] is True
        assert third_receipt["detail"]["report_id"] == report_id
        assert third_receipt["detail"]["new_experiment_id"] == new_exp_id
        assert {
            item["experiment_id"] for item in reopened.list_experiments()
        } == before_experiments | {new_exp_id}
        assert {
            item["report_id"]
            for item in reopened.list_reports(exp_id, parent_branch_id)
        } == before_reports | {report_id}

        # Fault scenario: derived result commits first, first report INSERT
        # fails, then close/reopen and retry with the same command id.
        fault_command = "cmd-p83-api-fault"
        fault_preview_resp = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/preview",
            json={"source": source, "change": change},
        )
        assert fault_preview_resp.status_code == 200, fault_preview_resp.text
        fault_body = {
            "command_id": fault_command,
            "op": "recompute",
            "change": change,
            "source": source,
            "preview_digest": fault_preview_resp.json()["preview_digest"],
            "expected_head": _api_expected_head(reopened, exp_id),
        }
        experiments_before_fault = {
            item["experiment_id"] for item in reopened.list_experiments()
        }
        reports_before_fault = {
            item["report_id"]
            for item in reopened.list_reports(exp_id, parent_branch_id)
        }
        original_execute = reopened._execute
        failed_state = {"failed": False}

        def flaky_execute(sql: str, params: tuple[Any, ...] = ()) -> Any:
            if sql.startswith("INSERT INTO reports") and not failed_state["failed"]:
                failed_state["failed"] = True
                raise sqlite3.OperationalError("simulated disk full")
            return original_execute(sql, params)

        reopened._execute = flaky_execute  # type: ignore[method-assign]
        try:
            failed = client.post(
                f"/network/experiments/{exp_id}/branches/main/recompute/execute",
                json=fault_body,
            )
        finally:
            reopened._execute = original_execute  # type: ignore[method-assign]
        assert failed_state["failed"] is True
        assert failed.status_code == 503, failed.text
        assert failed.json()["detail"]["code"] == "storage_failure"
        fault_exp_id = f"{exp_id}~r~{fault_command}"
        experiments_after_fault = {
            item["experiment_id"] for item in reopened.list_experiments()
        }
        assert experiments_after_fault == experiments_before_fault | {fault_exp_id}
        assert {
            item["report_id"]
            for item in reopened.list_reports(exp_id, parent_branch_id)
        } == reports_before_fault
        fault_derived = reopened.get_branch("main", fault_exp_id)
        fault_head = reopened.load_committed(
            fault_derived["branch_id"], fault_derived["commit_id"]
        )
        assert fault_head.phase == "completed"

        # Close/reopen and retry with the same command id.
        fault_db_path = str(reopened.path)
        reset_default_service()
        reopened.close()
        reopened = ExperimentStore(fault_db_path)
        configure_default_service(store=reopened)
        retried = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/execute",
            json=fault_body,
        )
        assert retried.status_code == 200, retried.text
        retried_receipt = retried.json()
        assert retried_receipt["status"] == "completed"
        retried_detail = retried_receipt["detail"]
        retried_report = retried_detail["report"]
        assert retried_detail["new_experiment_id"] == fault_exp_id
        assert retried_report["recompute"]["new_experiment_id"] == fault_exp_id
        _assert_report_matches_strict(
            retried_report,
            target=strict_gain6,
            original=strict_parent,
            setting="x",
            selection=(2, 4),
            detector="HD_A",
            parent_commit_id=parent_commit_id,
            label="api-fault-retry",
        )
        _assert_mapping_close(
            _semantic_report(retried_report),
            _semantic_report(report),
            label="fault_vs_no_fault_report",
        )
        assert {
            item["experiment_id"] for item in reopened.list_experiments()
        } == experiments_after_fault
        assert {
            item["report_id"]
            for item in reopened.list_reports(exp_id, parent_branch_id)
        } == reports_before_fault | {retried_detail["report_id"]}
        # Third same-command request after recovery does not add writes.
        fault_again = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/execute",
            json=fault_body,
        )
        assert fault_again.status_code == 200, fault_again.text
        fault_again_receipt = fault_again.json()
        assert fault_again_receipt["duplicate"] is True
        assert fault_again_receipt["detail"]["report_id"] == retried_detail["report_id"]
        assert fault_again_receipt["detail"]["new_experiment_id"] == fault_exp_id
        assert fault_again_receipt["detail"]["report"] == retried_report
        assert {
            item["experiment_id"] for item in reopened.list_experiments()
        } == experiments_after_fault
        assert {
            item["report_id"]
            for item in reopened.list_reports(exp_id, parent_branch_id)
        } == reports_before_fault | {retried_detail["report_id"]}

        # Parent core (commit, lineage, results) is unchanged; only reports
        # were appended by the API commands.
        parent_after = _parent_snapshot(reopened, exp_id)
        assert parent_after["experiment"] == parent_before["experiment"]
        assert parent_after["branch"] == parent_before["branch"]
        assert parent_after["lineage"] == parent_before["lineage"]
        assert parent_after["result_count"] == parent_before["result_count"]
        assert (
            reopened.get_experiment(fault_exp_id)["metadata"]["source_command_id"]
            == fault_command
        )
        assert (
            reopened.get_experiment(new_exp_id)["metadata"]["source_command_id"]
            == command_id
        )
    finally:
        reset_default_service()
    assert reopened is not None
    return reopened


def _verify_policy_api_and_replay(
    tmp_path: Path, procs: dict[str, Any]
) -> None:
    from fastapi.testclient import TestClient

    from cvsim.lab.experiment_commands import (
        configure_default_service,
        reset_default_service,
    )
    from cvsim.lab.server import app

    client = TestClient(app)
    doc_policy = four_way_feedback_doc(
        slots=6,
        gain=2.0,
        offset=0.0,
        driver_delay_s=50e-9,
        quadratures=("x",),
    )
    settings_policy = four_way_settings(slots=6, quadratures=("x",))
    run_policy = prepare_engineering_run(
        doc_policy, settings_policy, start={"processes": copy.deepcopy(procs)}
    )
    change = {
        "kind": "policy",
        "policy_patch": {"controls": {"pm_fb.theta": {"gain": 6.0, "offset": 0.0}}},
        "effective_from_slot": 4,
        "random_policy": "same",
    }

    def build_partial(db_path: Path, exp_id: str) -> ExperimentStore:
        store = ExperimentStore(db_path)
        store.create_experiment(exp_id, run_policy, engineering_run=run_policy)
        session = open_session(run_policy)
        for _ in range(4):
            transition = advance(session, unit="slot")
            session = transition.session
            _commit_slot(store, exp_id, transition)
        assert session.completed_slots == 4 and not session.settled
        return store

    # API policy creates a child branch, not a full recompute report.
    api_store = build_partial(tmp_path / "policy-api.db", "p83-policy-api")
    parent_branch = api_store.get_branch("main", "p83-policy-api")
    parent_snapshot = {
        "commit_id": parent_branch["commit_id"],
        "version": parent_branch["version"],
        "lineage": [
            item["commit_id"]
            for item in api_store.resolve_lineage(
                "p83-policy-api", parent_branch["branch_id"]
            )["lineage"]
        ],
    }
    configure_default_service(store=api_store)
    try:
        source = {
            "experiment_id": "p83-policy-api",
            "branch": "main",
            "detector": "HD_A",
            "setting": "x",
            "slot_start": 4,
            "slot_stop": 6,
        }
        preview_resp = client.post(
            "/network/experiments/p83-policy-api/branches/main/recompute/preview",
            json={"source": source, "change": change},
        )
        assert preview_resp.status_code == 200, preview_resp.text
        preview = preview_resp.json()
        assert preview["execution"] == "branch"
        assert preview["preview_kind"] == "policy_branch"
        assert preview["first_affected_slot"] == 4
        body = {
            "command_id": "cmd-p83-policy-api",
            "op": "recompute",
            "change": change,
            "source": source,
            "preview_digest": preview["preview_digest"],
            "expected_head": _api_expected_head(api_store, "p83-policy-api"),
            "branch_name": "p83-api-branch",
        }
        response = client.post(
            "/network/experiments/p83-policy-api/branches/main/recompute/execute",
            json=body,
        )
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["status"] == "completed"
        detail = receipt["detail"]
        # API branch creation returns branch metadata, not a full report.
        assert detail.get("report") is None
        assert "new_experiment_id" not in detail or detail.get("new_experiment_id") is None
        child = detail["branch"]
        assert child["branch"] == "p83-api-branch"
        assert child["parent_commit_id"] == parent_branch["commit_id"]
        assert child["policy"]["controls"]["pm_fb.theta"]["gain"] == 6.0
        assert child["metadata"]["model_effective_slot"] == 4
        branch_names = sorted(item["branch"] for item in api_store.list_branches("p83-policy-api"))
        assert branch_names == ["main", "p83-api-branch"]
        assert (
            api_store.get_branch("main", "p83-policy-api")["commit_id"]
            == parent_branch["commit_id"]
        )
        assert api_store.list_reports("p83-policy-api", parent_branch["branch_id"]) == []
        fork_branch = api_store.get_branch("p83-api-branch", "p83-policy-api")
        fork_session = api_store.load_committed(
            fork_branch["branch_id"], fork_branch["commit_id"]
        )
        assert fork_session.completed_slots == 4
        assert fork_session.run_state.control_policy is not None
        assert fork_session.run_state.control_policy["controls"]["pm_fb.theta"]["gain"] == 6.0
        assert fork_session.run_state.control_policy["effective_from_slot"] == 4
        after_lineage = [
            item["commit_id"]
            for item in api_store.resolve_lineage(
                "p83-policy-api", parent_branch["branch_id"]
            )["lineage"]
        ]
        assert after_lineage == parent_snapshot["lineage"]
    finally:
        reset_default_service()
        api_store.close()

    # Low-level policy replay returns a full report and advances its child
    # branch; compare against the strict segmented policy reference.
    replay_store = build_partial(tmp_path / "policy-replay.db", "p83-policy-replay")
    parent_branch_replay = replay_store.get_branch("main", "p83-policy-replay")
    parent_commit = parent_branch_replay["commit_id"]
    parent_trace = strict_four_way_trace(run_policy)
    source = {
        "experiment_id": "p83-policy-replay",
        "branch": "main",
        "detector": "HD_A",
        "setting": "x",
        "slot_start": 4,
        "slot_stop": 6,
    }
    plan = plan_recompute(replay_store, source, change)
    assert plan.preview_kind == "policy_branch"
    assert plan.execution == "branch"
    assert plan.first_affected_slot == 4
    assert plan.checkpoint_slot == 4
    report = recompute_feedback_session(
        replay_store,
        plan,
        command_id="cmd-p83-policy-replay",
        digest="digest-p83-policy",
        branch_name="p83-replay-branch",
    ).to_dict()
    meta = report["recompute"]
    assert meta["new_experiment_id"] is None
    assert meta["execution"] == "branch"
    assert meta["category"] == "policy"
    assert meta["checkpoint_used"] == 4
    assert meta["recomputed_from_slot"] == 4
    assert meta["truly_reused_slots"] == 4
    branch_info = meta["branch"]
    assert branch_info["parent_commit_id"] == parent_commit
    assert branch_info["policy"]["controls"]["pm_fb.theta"]["gain"] == 6.0
    assert branch_info["policy"]["effective_from_slot"] == 4
    strict_policy = strict_four_way_trace(
        run_policy,
        policy=branch_info["policy"],
        policy_setting="x",
        policy_from_slot=4,
    )
    replay_branch_trace = derived_store_trace(
        replay_store, "p83-policy-replay", branch="p83-replay-branch"
    )
    _assert_traces_match(
        replay_branch_trace,
        strict_policy,
        label="policy_branch_trace",
    )
    # Report rows cover slots 4..5 and their new values match the strict policy
    # trace; prefix optical records are reused from the parent fork.
    assert [row["slot"] for row in report["rows"]] == [4, 5]
    for row in report["rows"]:
        slot = int(row["slot"])
        window = row["windows"][0]
        assert window["new"] == pytest.approx(
            strict_policy["windows"][("x", 0, "HD_A", slot, "full")]["value"],
            abs=1e-12,
        )
        # Parent branch only committed slots 0..3, so slots 4..5 have no
        # original committed window; the new value still matches the strict
        # policy reference.
        assert window["original"] is None
        assert window["original_valid"] is False
        assert window["difference"] is None
        assert window["difference_reason"] == "original_window_missing"
        record = row["delivery"]["record"]
        if record is not None:
            engineering = strict_policy["eng_records"][("x", 0, slot, "HD_A")]
            assert record["value"] == pytest.approx(engineering["value"], abs=1e-12)
            assert record["normalized_value"] == pytest.approx(
                engineering["normalized_value"], abs=1e-12
            )
    optical_records = meta["optical_records"]
    assert len(optical_records) == 8
    assert {int(item["slot"]) for item in optical_records} == {4, 5}
    for item in optical_records:
        want = strict_policy["optical"][
            ("x", 0, int(item["slot"]), str(item["instance"]))
        ]
        assert item["value"] == pytest.approx(want["value"], abs=1e-12)
        assert item["op"] == want["op"] and item["port"] == want["port"]
    for slot in range(6):
        got = meta["phase_by_slot"][str(slot)]
        want_state = strict_policy["slot_states"][("x", 0, slot)]
        _assert_mapping_close(
            got["phase_increments"],
            want_state["phase_increments"],
            label=f"policy.phase[{slot}].increments",
        )
        _assert_mapping_close(
            got["lo_phases"],
            want_state["lo_phases"],
            label=f"policy.phase[{slot}].lo",
        )
    _assert_control_lists_equal(
        meta["control_log"],
        list(strict_policy["window_controls"]),
        label="policy.control_log",
    )
    first_phase = _first_phase_difference(parent_trace, strict_policy, "x")
    first_optical = _first_optical_difference(parent_trace, strict_policy, "x")
    base_control, new_control = _first_control_difference(
        parent_trace, strict_policy, "x"
    )
    assert first_phase[0] == 5
    assert first_optical[0] == 5
    assert meta["first_actual_difference"]["slot"] == 5
    assert meta["first_different_phase_slot"] == 5
    assert meta["first_optical_difference_slot"] == 5
    assert meta["first_different_control"]["issuance_slot"] == 4
    assert meta["first_different_control"]["target_slot"] == 5
    assert meta["first_different_control"]["source_slot"] == 2
    assert meta["first_different_control"]["original"] == pytest.approx(
        base_control["value"], abs=1e-12
    )
    assert meta["first_different_control"]["new"] == pytest.approx(
        new_control["value"], abs=1e-12
    )
    replay_store.close()
