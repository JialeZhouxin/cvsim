"""P9 Task A tests: sub-slot event ordering and early-window delivery.

All numbers are synthetic software-verification fixtures (xxpp, hbar=1, s, rad).
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.tdm.digitizer import SampleBlock, WindowSpec
from cvsim.tdm.signal_compiler import SignalCompileError, compile_signal_graph
from cvsim.tdm.timebase import SampleClock, sample_times
from cvsim.tdm.window_control import (
    make_window_event,
    schedule_window_control,
)
from tests.p9_reference import expected_subslot_timeline

PERIOD = 40e-9
SAMPLE_DT = 1e-9


def _make_sample_block(
    clock: SampleClock,
    start_s: float,
    stop_s: float,
    *,
    values: np.ndarray | None = None,
    missing_mask: np.ndarray | None = None,
    saturated_mask: np.ndarray | None = None,
    adc_latency_s: float = 0.0,
) -> SampleBlock:
    grid = sample_times(clock, start_s, stop_s)
    n = grid.count
    vals = (
        np.linspace(0.1, 0.1 + 0.05 * max(0, n - 1), n)
        if values is None
        else np.asarray(values, dtype=float)
    )
    miss = np.zeros(n, dtype=bool) if missing_mask is None else np.asarray(missing_mask, dtype=bool)
    sat = (
        np.zeros(n, dtype=bool)
        if saturated_mask is None
        else np.asarray(saturated_mask, dtype=bool)
    )
    return SampleBlock(
        indices=grid.indices,
        nominal_times=grid.nominal_times,
        actual_times=grid.actual_times,
        analog_v=vals.copy(),
        observation_v=vals.copy(),
        codes=np.full(n, -1, dtype=np.int64),
        missing=miss,
        saturated=sat,
        low=0.0,
        high=0.0,
        bits=0,
        encoding="synthetic_analog",
        delivery_times_s=grid.actual_times + adc_latency_s,
        clock_name=clock.name,
        clock_version=clock.version,
        jitter_source="test" if clock.jitter else "none",
        unit="normalized_quadrature",
    )


def _channel(
    *,
    period_s: float = PERIOD,
    chain_delay_s: float = 2e-9,
    adc_latency_s: float = 0.0,
    receiver_id: str = "hd1",
) -> dict:
    return {
        "receiver_id": receiver_id,
        "slot_period_s": period_s,
        "unit": "normalized_quadrature",
        "quantized": False,
        "chain_delay_s": chain_delay_s,
        "adc": None,
        "calibration": {
            "lo_on": True,
            "measured_vacuum_variance": 0.5,
            "normalization_constant": 1.0,
            "reference_plane": "adc_input",
            "version": "cal-v1",
            "min_samples": 1,
            "source": "synthetic",
        },
        "calibration_version": "cal-v1",
        "calibration_status": "valid",
    }


def test_early_window_before_slot_end() -> None:
    """40 ns slot, 1 GS/s, [0, 8) ns window with 2/3/5 ns delays -> 10 ns / 18 ns."""
    exp = expected_subslot_timeline(
        slot=0,
        slot_period_s=PERIOD,
        sample_period_s=SAMPLE_DT,
        window_start_s=0.0,
        window_stop_s=8e-9,
        delivery_latency_s=2e-9,
        compute_delay_s=3e-9,
        driver_delay_s=5e-9,
    )
    assert exp.sample_indices == (0, 1, 2, 3, 4, 5, 6, 7)
    assert math.isclose(exp.measured_s, 8e-9, abs_tol=1e-18)
    assert math.isclose(exp.delivered_s, 10e-9, abs_tol=1e-18)
    assert math.isclose(exp.computed_s, 13e-9, abs_tol=1e-18)
    assert math.isclose(exp.effective_s, 18e-9, abs_tol=1e-18)
    assert exp.stays_in_slot is True

    clock = SampleClock(name="c1", period_s=SAMPLE_DT, origin_s=0.0)
    block = _make_sample_block(clock, 0.0, PERIOD)
    ch = _channel(chain_delay_s=2e-9)
    win = WindowSpec(start_s=0.0, stop_s=8e-9, name="early", integration="rectangular")
    ev = make_window_event(
        ch,
        block,
        win,
        {"slot": 0, "binding_id": "b1", "setting": "s0", "round": 0},
        subslot_mode=True,
    )
    assert ev.valid is True
    assert ev.sample_ids == (0, 1, 2, 3, 4, 5, 6, 7)
    assert math.isclose(ev.measured_s, 8e-9, abs_tol=1e-15)
    assert math.isclose(ev.available_s, 10e-9, abs_tol=1e-15)

    binding = {
        "binding_id": "b1",
        "channel": "hd1",
        "window_name": "early",
        "target_instance": "pm1",
        "target_param": "theta",
        "target_kind": "phase",
        "unit": "rad",
        "period_s": PERIOD,
        "hold": "event_hold",
        "computation_delay_s": 3e-9,
        "driver_delay_s": 5e-9,
        "controller_gain": 2.0,
        "controller_offset": 0.0,
    }
    ctrl = schedule_window_control(binding, ev)
    assert ctrl is not None
    assert ctrl.hold == "event_hold"
    assert ctrl.target_slot == 0
    assert math.isclose(ctrl.delivered_s, 10e-9, abs_tol=1e-15)
    assert math.isclose(ctrl.computed_s, 13e-9, abs_tol=1e-15)
    assert math.isclose(ctrl.earliest_effective_s, 18e-9, abs_tol=1e-15)


def test_early_window_legacy_default_stays_slot_end() -> None:
    """Without subslot_mode, make_window_event still seals at slot end (P8 behavior)."""
    clock = SampleClock(name="c1", period_s=SAMPLE_DT, origin_s=0.0)
    block = _make_sample_block(clock, 0.0, PERIOD)
    ch = _channel(chain_delay_s=2e-9)
    win = WindowSpec(start_s=0.0, stop_s=8e-9, name="early", integration="rectangular")
    ev = make_window_event(ch, block, win, {"slot": 0, "binding_id": "b1"})
    assert math.isclose(ev.measured_s, PERIOD, abs_tol=1e-15)
    assert math.isclose(ev.available_s, PERIOD + 2e-9, abs_tol=1e-15)


def test_early_window_jitter_missing_and_non_integer_rate() -> None:
    """Jittered late dependency, dropped sample, and 987.5 MS/s non-integer clock."""
    # Jitter moves sample 7 to 8.2 ns (outside [0, 8) ns); sample 6 at 7.9 ns stays inside.
    clock_j = SampleClock(
        name="cj",
        period_s=SAMPLE_DT,
        origin_s=0.0,
        jitter={6: 0.4e-9, 7: 1.05e-9, 8: 0.2e-9},
    )
    block_j = _make_sample_block(clock_j, 0.0, PERIOD)
    exp_j = expected_subslot_timeline(
        slot=0,
        slot_period_s=PERIOD,
        sample_period_s=SAMPLE_DT,
        window_start_s=0.0,
        window_stop_s=8e-9,
        delivery_latency_s=2e-9,
        compute_delay_s=3e-9,
        driver_delay_s=5e-9,
        jitter_s={6: 0.4e-9, 7: 1.05e-9, 8: 0.2e-9},
    )
    assert exp_j.sample_indices == (0, 1, 2, 3, 4, 5, 6)
    ch = _channel(chain_delay_s=2e-9)
    win = WindowSpec(start_s=0.0, stop_s=8e-9, name="early", integration="rectangular")
    ev_j = make_window_event(ch, block_j, win, {"slot": 0, "binding_id": "b1"}, subslot_mode=True)
    assert ev_j.valid is True
    assert ev_j.sample_ids == exp_j.sample_indices
    assert math.isclose(ev_j.measured_s, exp_j.measured_s, abs_tol=1e-15)
    assert math.isclose(ev_j.available_s, exp_j.delivered_s, abs_tol=1e-15)

    # Late sample strictly after window_stop_s referenced explicitly delays seal time.
    clock = SampleClock(name="c1", period_s=SAMPLE_DT, origin_s=0.0)
    block = _make_sample_block(clock, 0.0, PERIOD)
    miss = np.zeros(block.indices.shape[0], dtype=bool)
    miss[2] = True
    block_m = _make_sample_block(clock, 0.0, PERIOD, missing_mask=miss)
    ev_m = make_window_event(ch, block_m, win, {"slot": 0, "binding_id": "b1"}, subslot_mode=True)
    assert ev_m.valid is False
    assert ev_m.value is None
    assert ev_m.reason != ""
    assert ev_m.triggers_control is False

    # Non-integer sample rate: 987.5 MS/s across slots 0 and 1.
    dt_ni = 1.0 / 987.5e6
    clock_ni = SampleClock(name="cni", period_s=dt_ni, origin_s=0.0)
    block_ni_1 = _make_sample_block(clock_ni, PERIOD, 2 * PERIOD)
    exp_ni = expected_subslot_timeline(
        slot=1,
        slot_period_s=PERIOD,
        sample_period_s=dt_ni,
        window_start_s=0.0,
        window_stop_s=8e-9,
        delivery_latency_s=2e-9,
        compute_delay_s=3e-9,
        driver_delay_s=5e-9,
    )
    ev_ni = make_window_event(
        ch, block_ni_1, win, {"slot": 1, "binding_id": "b1"}, subslot_mode=True
    )
    assert ev_ni.valid is True
    assert ev_ni.sample_ids == exp_ni.sample_indices
    assert math.isclose(ev_ni.available_s, exp_ni.delivered_s, abs_tol=1e-15)


def test_event_hold_exact_slot_boundary_rolls_to_next_slot() -> None:
    """When effective_s == 40 ns exactly, control leaves to slot 1 (half-open [0, 40))."""
    clock = SampleClock(name="c1", period_s=SAMPLE_DT, origin_s=0.0)
    block = _make_sample_block(clock, 0.0, PERIOD)
    ch = _channel(chain_delay_s=2e-9)
    win = WindowSpec(start_s=0.0, stop_s=8e-9, name="early", integration="rectangular")
    ev = make_window_event(ch, block, win, {"slot": 0, "binding_id": "b1"}, subslot_mode=True)
    binding = {
        "binding_id": "b1",
        "channel": "hd1",
        "window_name": "early",
        "target_instance": "pm1",
        "target_param": "theta",
        "target_kind": "phase",
        "unit": "rad",
        "period_s": PERIOD,
        "hold": "event_hold",
        "computation_delay_s": 10e-9,
        "driver_delay_s": 20e-9,  # 10 + 10 + 20 = 40 ns exactly
    }
    ctrl = schedule_window_control(binding, ev)
    assert ctrl is not None
    assert math.isclose(ctrl.earliest_effective_s, PERIOD, abs_tol=1e-15)
    assert ctrl.target_slot == 1


def test_subslot_schedule_topology_and_boundaries() -> None:
    """compile_subslot_schedule: order invariance, fan-out, positive delay, cycle, conflict."""
    from cvsim.tdm.subslot import SubslotEvent, SubslotScheduleError, compile_subslot_schedule

    ev_a = [
        SubslotEvent(
            event_id="drv1",
            kind="drive",
            time_s=18e-9,
            depends_on=("cmp1",),
            target="pm1.theta",
            value=0.4,
        ),
        SubslotEvent(event_id="cmp1", kind="compute", time_s=13e-9, depends_on=("deliv1",)),
        SubslotEvent(event_id="deliv1", kind="deliver", time_s=10e-9, depends_on=("samp1",)),
        SubslotEvent(event_id="samp1", kind="sample_close", time_s=8e-9),
        SubslotEvent(event_id="opt_early", kind="optical", time_s=0.0),
        SubslotEvent(event_id="opt_boundary", kind="optical", time_s=40e-9),
        SubslotEvent(
            event_id="late_drive",
            kind="drive",
            time_s=42e-9,
            depends_on=("cmp1",),
            target="pm1.theta",
            value=0.9,
        ),
    ]
    sched_a = compile_subslot_schedule(ev_a, start_s=0.0, stop_s=PERIOD)
    sched_b = compile_subslot_schedule(list(reversed(ev_a)), start_s=0.0, stop_s=PERIOD)
    assert [e.event_id for e in sched_a.ordered_events] == [
        e.event_id for e in sched_b.ordered_events
    ]
    assert [e.event_id for e in sched_a.ordered_events] == [
        "opt_early",
        "samp1",
        "deliv1",
        "cmp1",
        "drv1",
    ]
    assert [e.event_id for e in sched_a.deferred_events] == ["opt_boundary", "late_drive"]
    assert sched_a.segment_boundaries_s == (0.0, 18e-9, PERIOD)

    # Same-timestamp dependency ordering: sample -> deliver -> compute -> drive -> optical.
    same_t = [
        SubslotEvent(event_id="opt", kind="optical", time_s=10e-9),
        SubslotEvent(
            event_id="drv",
            kind="drive",
            time_s=10e-9,
            depends_on=("cmp",),
            target="pm1.theta",
            value=0.1,
        ),
        SubslotEvent(event_id="cmp", kind="compute", time_s=10e-9, depends_on=("dlv",)),
        SubslotEvent(event_id="dlv", kind="deliver", time_s=10e-9, depends_on=("smp",)),
        SubslotEvent(event_id="smp", kind="sample_close", time_s=10e-9),
    ]
    sched_same = compile_subslot_schedule(same_t, start_s=0.0, stop_s=PERIOD)
    assert [e.event_id for e in sched_same.ordered_events] == ["smp", "dlv", "cmp", "drv", "opt"]

    # Fan-out to two independent targets + multiple switches inside one slot.
    fan = [
        SubslotEvent(event_id="dlv", kind="deliver", time_s=10e-9),
        SubslotEvent(
            event_id="drv_a",
            kind="drive",
            time_s=15e-9,
            depends_on=("dlv",),
            target="pm1.theta",
            value=0.2,
        ),
        SubslotEvent(
            event_id="drv_b",
            kind="drive",
            time_s=15e-9,
            depends_on=("dlv",),
            target="pm2.theta",
            value=0.3,
        ),
        SubslotEvent(
            event_id="drv_a2",
            kind="drive",
            time_s=28e-9,
            depends_on=("dlv",),
            target="pm1.theta",
            value=0.7,
        ),
    ]
    sched_fan = compile_subslot_schedule(fan, start_s=0.0, stop_s=PERIOD)
    assert sched_fan.segment_boundaries_s == (0.0, 15e-9, 28e-9, PERIOD)
    assert [e.event_id for e in sched_fan.ordered_events] == ["dlv", "drv_a", "drv_b", "drv_a2"]

    # Zero-delay cycle rejected.
    cyc = [
        SubslotEvent(event_id="x", kind="compute", time_s=10e-9, depends_on=("y",)),
        SubslotEvent(
            event_id="y",
            kind="drive",
            time_s=10e-9,
            depends_on=("x",),
            target="pm1.theta",
            value=0.1,
        ),
    ]
    with pytest.raises(SubslotScheduleError) as exc_cyc:
        compile_subslot_schedule(cyc, start_s=0.0, stop_s=PERIOD)
    assert exc_cyc.value.code == "zero_delay_cycle"

    # Conflicting writes to same target at same timestamp rejected.
    conflict = [
        SubslotEvent(event_id="w1", kind="drive", time_s=18e-9, target="pm1.theta", value=0.2),
        SubslotEvent(event_id="w2", kind="drive", time_s=18e-9, target="pm1.theta", value=0.5),
    ]
    with pytest.raises(SubslotScheduleError) as exc_conf:
        compile_subslot_schedule(conflict, start_s=0.0, stop_s=PERIOD)
    assert exc_conf.value.code == "conflicting_write"

    # Budget limit prevents unbounded subdivision.
    too_many = [
        SubslotEvent(
            event_id=f"d{i}",
            kind="drive",
            time_s=(i + 1) * 1e-10,
            target="pm1.theta",
            value=0.1 * i,
        )
        for i in range(40)
    ]
    with pytest.raises(SubslotScheduleError) as exc_bud:
        compile_subslot_schedule(too_many, start_s=0.0, stop_s=PERIOD, max_segments=8)
    assert exc_bud.value.code == "subslot_budget_exceeded"

    # Invalid window event never emits a drive instruction.
    clock = SampleClock(name="c1", period_s=SAMPLE_DT, origin_s=0.0)
    miss = np.zeros(40, dtype=bool)
    miss[0] = True
    bad_block = _make_sample_block(clock, 0.0, PERIOD, missing_mask=miss)
    bad_ev = make_window_event(
        _channel(),
        bad_block,
        WindowSpec(start_s=0.0, stop_s=8e-9, name="early"),
        {"slot": 0, "binding_id": "b1"},
        subslot_mode=True,
    )
    assert bad_ev.valid is False
    assert (
        schedule_window_control(
            {
                "binding_id": "b1",
                "channel": "hd1",
                "window_name": "early",
                "target_instance": "pm1",
                "target_param": "theta",
                "target_kind": "phase",
                "unit": "rad",
                "period_s": PERIOD,
                "hold": "event_hold",
            },
            bad_ev,
        )
        is None
    )


def test_signal_compiler_event_hold_vs_legacy_sub_slot_rejection() -> None:
    """event_hold compiles on segmentable links; legacy sub_slot=True without it stays rejected."""
    optical_plan = {
        "instances": [
            {"id": "hd1", "kind": "homodyne", "params": {"phi": 0.0}},
            {"id": "pm1", "kind": "phase", "params": {"theta": 0.0}},
        ]
    }

    def _graph(driver_params: dict, *, controller_sub_slot: bool = False) -> dict:
        return {
            "version": "signal_graph_v1",
            "clock_period_s": PERIOD,
            "devices": [
                {
                    "id": "lo",
                    "kind": "lo_source",
                    "params": {"power_w": 1e-3, "phase": 0.0, "wavelength_m": 1.55e-6},
                },
                {
                    "id": "mix",
                    "kind": "mixer_beamsplitter",
                    "physical_ref": "hd1",
                    "params": {"T": 0.5, "phi": 0.0},
                },
                {
                    "id": "pdp",
                    "kind": "photodiode",
                    "params": {"responsivity_a_per_w": 1.0, "polarity": 1},
                },
                {
                    "id": "pdm",
                    "kind": "photodiode",
                    "params": {"responsivity_a_per_w": 1.0, "polarity": -1},
                },
                {"id": "diff", "kind": "differential_amplifier", "params": {"gain": 1.0}},
                {
                    "id": "integ",
                    "kind": "integrator",
                    "params": {"windows": [{"name": "early", "start_s": 0.0, "stop_s": 8e-9}]},
                },
                {
                    "id": "ctrl",
                    "kind": "linear_controller",
                    "params": {
                        "gain": 1.0,
                        "offset": 0.0,
                        "computation_delay_s": 3e-9,
                        "sub_slot": controller_sub_slot,
                    },
                },
                {"id": "drv", "kind": "phase_driver", "params": driver_params},
            ],
            "connections": [
                {"id": "c1", "source": ["lo", "out"], "target": ["mix", "lo"]},
                {"id": "c2", "source": ["mix", "sum"], "target": ["pdp", "in"]},
                {"id": "c3", "source": ["mix", "diff"], "target": ["pdm", "in"]},
                {"id": "c4", "source": ["pdp", "out"], "target": ["diff", "plus"]},
                {"id": "c5", "source": ["pdm", "out"], "target": ["diff", "minus"]},
                {"id": "c6", "source": ["diff", "out"], "target": ["integ", "in"]},
                {"id": "c7", "source": ["integ", "out"], "target": ["ctrl", "in"]},
                {"id": "c8", "source": ["ctrl", "out"], "target": ["drv", "in"]},
            ],
            "bindings": [
                {
                    "id": "b_sig",
                    "device": "mix",
                    "port": "signal",
                    "physical_instance": "hd1",
                    "physical_port": "in",
                },
                {
                    "id": "b_ctrl",
                    "device": "drv",
                    "port": "out",
                    "physical_instance": "pm1",
                    "physical_port": "theta",
                },
            ],
        }

    # Legacy: sub_slot=True without event_hold must still be rejected.
    with pytest.raises(SignalCompileError) as exc_leg:
        compile_signal_graph(
            _graph({"delay_s": 5e-9, "hold": "slot_hold", "sub_slot": True}), optical_plan
        )
    assert exc_leg.value.code == "unsupported_subslot_control"

    # New: explicit hold="event_hold" compiles cleanly and records event_hold capability.
    plan = compile_signal_graph(_graph({"delay_s": 5e-9, "hold": "event_hold"}), optical_plan)
    assert plan.control_targets[0]["hold"] == "event_hold"
    assert plan.window_control_bindings[0]["hold"] == "event_hold"
    assert plan.capabilities["engineering_window_control"]["available"] is True
    assert plan.capabilities["engineering_window_control"].get("subslot") is True


def test_subslot_validation_and_mapping_coercion() -> None:
    """Cover SubslotEvent validation, mapping coercion, self/future cycles and invalid windows."""
    from cvsim.tdm.subslot import SubslotEvent, SubslotScheduleError, compile_subslot_schedule

    for kwargs in (
        {"event_id": "", "kind": "optical", "time_s": 0.0},
        {"event_id": "a", "kind": "bogus", "time_s": 0.0},
        {"event_id": "a", "kind": "optical", "time_s": True},
        {"event_id": "a", "kind": "optical", "time_s": float("nan")},
        {"event_id": "a", "kind": "drive", "time_s": 1e-9, "value": False},
        {"event_id": "a", "kind": "drive", "time_s": 1e-9, "value": float("inf")},
    ):
        with pytest.raises(SubslotScheduleError):
            SubslotEvent(**kwargs)

    # Mapping coercion and round-trip dict serialization.
    sched = compile_subslot_schedule(
        [{"event_id": "m1", "kind": "optical", "time_s": 0.0}],
        start_s=0.0,
        stop_s=PERIOD,
    )
    as_dict = sched.to_dict()
    assert as_dict["ordered_events"][0]["event_id"] == "m1"
    assert sched.segments == ((0.0, PERIOD),)

    # Duplicate ids, pre-start timestamp, invalid window and bad event type.
    with pytest.raises(SubslotScheduleError) as exc_dup:
        compile_subslot_schedule(
            [
                SubslotEvent("d", "optical", 0.0),
                SubslotEvent("d", "optical", 1e-9),
            ],
            start_s=0.0,
            stop_s=PERIOD,
        )
    assert exc_dup.value.code == "duplicate_event_id"

    with pytest.raises(SubslotScheduleError):
        compile_subslot_schedule(
            [SubslotEvent("early", "optical", -1e-9)], start_s=0.0, stop_s=PERIOD
        )
    with pytest.raises(SubslotScheduleError):
        compile_subslot_schedule(["not-an-event"], start_s=0.0, stop_s=PERIOD)  # type: ignore[list-item]
    with pytest.raises(SubslotScheduleError):
        compile_subslot_schedule([], start_s=PERIOD, stop_s=0.0)
    with pytest.raises(SubslotScheduleError):
        compile_subslot_schedule([], start_s=True, stop_s=PERIOD)  # type: ignore[arg-type]
    with pytest.raises(SubslotScheduleError):
        compile_subslot_schedule([], start_s=0.0, stop_s=PERIOD, max_segments=0)
    with pytest.raises(SubslotScheduleError) as exc_ev_b:
        compile_subslot_schedule(
            [SubslotEvent("x", "optical", 0.0), SubslotEvent("y", "optical", 1e-9)],
            start_s=0.0,
            stop_s=PERIOD,
            max_events=1,
        )
    assert exc_ev_b.value.code == "subslot_budget_exceeded"

    # Self-dependency and future-dependency cycles rejected.
    with pytest.raises(SubslotScheduleError) as exc_self:
        compile_subslot_schedule(
            [SubslotEvent("s", "compute", 5e-9, depends_on=("s",))],
            start_s=0.0,
            stop_s=PERIOD,
        )
    assert exc_self.value.code == "zero_delay_cycle"

    with pytest.raises(SubslotScheduleError) as exc_fut:
        compile_subslot_schedule(
            [
                SubslotEvent("now", "compute", 5e-9, depends_on=("later",)),
                SubslotEvent("later", "deliver", 10e-9),
            ],
            start_s=0.0,
            stop_s=PERIOD,
        )
    assert exc_fut.value.code == "zero_delay_cycle"
