"""P8D D1: whole-slot window control scheduler and SlotInputs runtime hand-off."""

from __future__ import annotations

import math
from dataclasses import FrozenInstanceError

import numpy as np
import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.network import (
    Connection,
    EventKey,
    Network,
    coherent_source,
    homodyne,
    phase_shifter,
)
from cvsim.tdm.runtime import SlotInputs, initialize, step_event, step_slot
from cvsim.tdm.window_control import (
    DeliveredWindow,
    ScheduledControl,
    WindowControlError,
    freeze_boundary_controls,
    schedule_window_control,
    select_boundary_controls,
)

PERIOD = 40e-9
EPS = 1e-18


def _delivered(
    *,
    value: float | None = 0.25,
    available_s: float = 40e-9,
    valid: bool = True,
    triggers_control: bool = True,
    binding_id: str | None = "b_phase",
    channel: str = "hd1",
    window_name: str = "full",
    slot: int = 0,
    event_id: str = "ev-0",
) -> DeliveredWindow:
    return DeliveredWindow(
        event_id=event_id,
        source={"experiment_id": "exp"},
        setting="default",
        round=0,
        channel=channel,
        slot=slot,
        window_name=window_name,
        value=value,
        unit="voltage",
        calibration_version="synthetic-v1",
        valid=valid,
        reason="" if valid else "invalid_window",
        sample_ids=(0,),
        weights=(1.0,),
        measured_s=40e-9,
        available_s=available_s,
        triggers_control=triggers_control,
        binding_id=binding_id,
    )


def _binding(*, driver_delay_s: float = 0.0, **extra: object) -> dict:
    out: dict = {
        "binding_id": "b_phase",
        "channel": "hd1",
        "window_name": "full",
        "target_instance": "pm1",
        "target_param": "theta",
        "controller_gain": 2.0,
        "controller_offset": 0.1,
        "driver_delay_s": driver_delay_s,
        "computation_delay_s": 0.0,
        "period_s": PERIOD,
        "hold": "slot_hold",
        "policy_version": "v1",
    }
    out.update(extra)
    return out


@pytest.mark.parametrize(
    ("total_delay_ns", "available_ns", "control_ns", "earliest_ns", "target_slot"),
    [
        (0.0, 40.0, 0.0, 40.0, 1),
        (3.0, 43.0, 7.0, 50.0, 2),
        (3.0, 43.0, 37.0, 80.0, 2),
        (3.0, 43.0, 37.1, 80.1, 3),
        (83.0, 123.0, 0.0, 123.0, 4),
    ],
)
def test_handwritten_whole_slot_timing_table(
    total_delay_ns: float,
    available_ns: float,
    control_ns: float,
    earliest_ns: float,
    target_slot: int,
) -> None:
    assert available_ns == pytest.approx(40.0 + total_delay_ns)
    binding = _binding(driver_delay_s=control_ns * 1e-9)
    delivered = _delivered(available_s=available_ns * 1e-9)
    scheduled = schedule_window_control(binding, delivered)
    assert isinstance(scheduled, ScheduledControl)
    assert scheduled.earliest_effective_s == pytest.approx(earliest_ns * 1e-9)
    assert scheduled.target_slot == target_slot
    assert scheduled.target_slot * PERIOD == pytest.approx(target_slot * 40.0 * 1e-9, abs=EPS)
    assert scheduled.source_slot == 0
    assert scheduled.computed_s == pytest.approx(available_ns * 1e-9)
    assert scheduled.source_event_id == "ev-0"
    assert scheduled.target_instance == "pm1"
    assert scheduled.target_param == "theta"
    assert scheduled.unit == "rad"


def test_phase_law_policy_override_and_provenance() -> None:
    binding = _binding()
    scheduled = schedule_window_control(binding, _delivered(value=0.25))
    assert scheduled is not None
    # 2 rad/unit * 0.25 + 0.1 rad = 0.6 rad.
    assert scheduled.value == pytest.approx(0.6, abs=1e-15)
    assert scheduled.policy_version == "v1"
    assert scheduled.gain == 2.0 and scheduled.offset == 0.1
    payload = scheduled.to_dict()
    assert payload["source_value"] == pytest.approx(0.25)
    assert payload["value"] == pytest.approx(0.6)
    assert payload["target_slot"] == 1

    overridden = schedule_window_control(
        binding,
        _delivered(value=0.25),
        {"gain": 3.0, "offset": -0.2, "policy_version": "future-v2"},
    )
    assert overridden.value == pytest.approx(0.55, abs=1e-15)
    assert overridden.policy_version == "future-v2"

    # Binding-level controller gain/offset works with alternate field names.
    alt = {
        "id": "b_alt",
        "channel": "hd1",
        "window_name": "full",
        "physical_leaf": "pm1",
        "param": "theta",
        "gain": 4.0,
        "offset": 0.0,
        "delay_s": 7e-9,
        "slot_period_s": PERIOD,
        "hold": "slot_hold",
    }
    alt_ev = _delivered(binding_id="b_alt", available_s=40e-9)
    sched_alt = schedule_window_control(alt, alt_ev)
    assert sched_alt.value == pytest.approx(1.0)
    assert sched_alt.earliest_effective_s == pytest.approx(47e-9)
    assert sched_alt.target_slot == 2


def test_invalid_unbound_hidden_and_mismatch_never_schedule() -> None:
    binding = _binding()
    # Invalid windows and unbound windows return None and are never treated as 0.
    assert schedule_window_control(binding, _delivered(valid=False, value=None)) is None
    assert schedule_window_control(binding, _delivered(value=None)) is None
    assert schedule_window_control(binding, _delivered(triggers_control=False)) is None
    assert (
        schedule_window_control(binding, _delivered(binding_id=None, triggers_control=False))
        is None
    )
    # Hidden simulator sample is never a public input.
    hidden = _delivered().to_dict()
    hidden["hidden"] = True
    hidden["delivered_s"] = hidden["available_s"]
    with pytest.raises(WindowControlError) as exc:
        schedule_window_control(binding, hidden)
    assert exc.value.code == "hidden_not_allowed"
    # Wrong channel / window / binding id is rejected with a stable code.
    with pytest.raises(WindowControlError) as exc2:
        schedule_window_control(binding, _delivered(channel="hd2"))
    assert exc2.value.code == "binding_mismatch"
    with pytest.raises(WindowControlError) as exc3:
        schedule_window_control(binding, _delivered(window_name="inner"))
    assert exc3.value.code == "binding_mismatch"
    with pytest.raises(WindowControlError) as exc4:
        schedule_window_control(binding, _delivered(binding_id="other"))
    assert exc4.value.code == "binding_mismatch"


def test_subslot_and_late_requests_are_rejected() -> None:
    binding = _binding()
    delivered = _delivered()
    for policy in (
        {"sub_slot": True},
        {"effective_offset_s": 5e-9},
        {"hold": "free_running"},
        {"required_effective_s": 50e-9},
        {"required_effective_s": 45e-9},
    ):
        with pytest.raises(WindowControlError) as exc:
            schedule_window_control(binding, delivered, policy)
        assert exc.value.code == "unsupported_subslot_control"
    # Non-boundary policy/binding hold is rejected too.
    bad_binding = _binding(sub_slot=True)
    with pytest.raises(WindowControlError) as exc_b:
        schedule_window_control(bad_binding, delivered)
    assert exc_b.value.code == "unsupported_subslot_control"
    # The first whole-slot boundary must be strictly later than the source slot.
    # A policy demanding slot 1 at 42 ns is too late for that boundary.
    with pytest.raises(WindowControlError) as exc_late:
        schedule_window_control(
            binding,
            _delivered(available_s=42e-9),
            {"required_target_slot": 1},
        )
    assert exc_late.value.code == "control_arrives_late"
    # A control whose target slot is already past is rejected when frozen.
    from cvsim.tdm.window_control import freeze_boundary_controls

    state_controls = [schedule_window_control(binding, _delivered(available_s=40e-9)).to_dict()]
    state_controls[0]["target_slot"] = 0
    with pytest.raises(WindowControlError) as exc_past:
        freeze_boundary_controls(state_controls, slot=2, period_s=PERIOD)
    assert exc_past.value.code == "control_arrives_late"


def test_same_boundary_override_order_and_single_application() -> None:
    binding = _binding(target_instance="pm1", target_param="theta")
    controls = [
        {
            "control_id": "c-late",
            "delivered_s": 43e-9,
            "source_slot": 0,
            "value": 0.3,
            "target_instance": "pm1",
            "target_param": "theta",
            "target_slot": 2,
        },
        {
            "control_id": "c-early",
            "delivered_s": 41e-9,
            "source_slot": 1,
            "value": 0.7,
            "target_instance": "pm1",
            "target_param": "theta",
            "target_slot": 2,
        },
        {
            "control_id": "c-tie",
            "delivered_s": 43e-9,
            "source_slot": 0,
            "value": 0.5,
            "target_instance": "pm1",
            "target_param": "theta",
            "target_slot": 2,
        },
    ]
    selected, overridden = select_boundary_controls(controls, target_slot=2)
    assert selected["control_id"] == "c-tie"
    assert selected["value"] == pytest.approx(0.5)
    assert [c["control_id"] for c in overridden] == ["c-early", "c-late"]
    assert all(c["superseded_by"] == "c-tie" for c in overridden)
    frozen = freeze_boundary_controls(controls, slot=2, period_s=PERIOD)
    assert frozen["phase_increments"] == {"pm1.theta": pytest.approx(0.5)}
    assert [c["control_id"] for c in frozen["overridden"]] == ["c-early", "c-late"]
    # Applying the same control list again is idempotent: already-applied
    # controls are not re-applied and no new value is produced.
    again = freeze_boundary_controls([], slot=3, period_s=PERIOD, held=frozen["held"])
    assert again["held"] == {"pm1.theta": pytest.approx(0.5)}
    assert again["phase_increments"] == {"pm1.theta": pytest.approx(0.5)}
    assert binding["target_instance"] == "pm1"


def _phase_plan() -> object:
    net = Network(
        instances=(
            coherent_source("src", 1.0),
            phase_shifter("pm1", 0.0),
            homodyne("hd", 0.0),
        ),
        connections=(
            Connection(("src", "out"), ("pm1", "in")),
            Connection(("pm1", "out"), ("hd", "in")),
        ),
        clock_period_s=PERIOD,
    )
    return compile_network(net)


def test_slot_inputs_phase_fixture_and_read_only_runtime() -> None:
    plan = _phase_plan()
    config = RunConfig(
        measurement_mode="mean",
        history="full",
        observe=("pre_measure", "slot_end"),
        seed=0,
        repeat=0,
        check_policy="strict",
    )
    state = initialize(plan, config)
    inputs = SlotInputs(
        slot=0,
        phase_increments={"pm1": {"theta": 0.6}},
        lo_phase=0.0,
    )
    assert inputs.phase_increments[("pm1", "theta")] == pytest.approx(0.6)
    with pytest.raises(FrozenInstanceError):
        inputs.slot = 1  # type: ignore[misc]
    step = step_slot(plan, state, slot_inputs=inputs)
    pm_mode = EventKey("pm1", "out", 0, "phase")
    cut = step.state.slices[(0, "pre_measure")]
    mean = cut.mean(pm_mode)
    cov = cut.covariance([pm_mode])
    assert mean == pytest.approx(
        (math.sqrt(2.0) * math.cos(0.6), math.sqrt(2.0) * math.sin(0.6)), abs=1e-12
    )
    np.testing.assert_allclose(cov, 0.5 * np.eye(2), atol=1e-12)
    # The shared Plan is never mutated by slot inputs.
    assert plan.event("pm1").params["theta"] == 0.0
    # No slot input reproduces the unrotated state exactly.
    base_step = step_slot(plan, initialize(plan, config))
    base_mean = base_step.state.slices[(0, "pre_measure")].mean(pm_mode)
    assert base_mean == pytest.approx((math.sqrt(2.0), 0.0), abs=1e-12)


def test_slot_inputs_apply_before_process_drift_and_preserve_event_slot_equivalence() -> None:
    plan = _phase_plan()
    processes = {
        "schema": "process_spec_v1",
        "seed": 0,
        "repeat": 0,
        "processes": [{"id": "drift", "kind": "fixed", "domain": "environment", "value": 0.2}],
        "bindings": [
            {
                "instance": "pm1",
                "event_kind": "phase",
                "param": "theta",
                "terms": [{"process": "drift", "weight": 1.0}],
            }
        ],
    }
    config = RunConfig(
        measurement_mode="mean",
        history="full",
        observe=("pre_measure",),
        processes=processes,
        seed=0,
        repeat=0,
    )
    inputs = SlotInputs(slot=0, phase_increments={"pm1.theta": 0.6})
    slot_step = step_slot(plan, initialize(plan, config), slot_inputs=inputs)
    pm_mode = EventKey("pm1", "out", 0, "phase")
    mean = slot_step.state.slices[(0, "pre_measure")].mean(pm_mode)
    # 0.6 controller increment + 0.2 process drift = 0.8 rad total.
    assert mean == pytest.approx(
        (math.sqrt(2.0) * math.cos(0.8), math.sqrt(2.0) * math.sin(0.8)), abs=1e-12
    )
    # Event-by-event with the same locked input matches the whole-slot run.
    event_state = initialize(plan, config)
    for _ in range(len(plan.events)):
        event_state = step_event(plan, event_state, slot_inputs=inputs).state
    event_cut = event_state.slices[(0, "pre_measure")]
    assert event_cut.mean(pm_mode) == pytest.approx(mean, abs=1e-12)
    np.testing.assert_allclose(
        event_cut.covariance(),
        slot_step.state.slices[(0, "pre_measure")].covariance(),
        atol=1e-12,
    )


def test_slot_inputs_lo_phase_shifts_homodyne_measurement_distribution() -> None:
    plan = _phase_plan()
    config = RunConfig(
        measurement_mode="mean",
        history="full",
        observe=("pre_measure",),
        seed=0,
        repeat=0,
    )
    base = step_slot(plan, initialize(plan, config))
    base_value = base.state.readouts[EventKey("hd", "out", 0, "homodyne")]
    assert base_value == pytest.approx(math.sqrt(2.0), abs=1e-12)
    rotated = step_slot(
        plan,
        initialize(plan, config),
        slot_inputs=SlotInputs(slot=0, lo_phase=math.pi / 2.0),
    )
    rot_value = rotated.state.readouts[EventKey("hd", "out", 0, "homodyne")]
    assert rot_value == pytest.approx(0.0, abs=1e-12)
    flipped = step_slot(
        plan,
        initialize(plan, config),
        slot_inputs=SlotInputs(slot=0, lo_phases={"hd": math.pi}),
    )
    flip_value = flipped.state.readouts[EventKey("hd", "out", 0, "homodyne")]
    assert flip_value == pytest.approx(-math.sqrt(2.0), abs=1e-12)
