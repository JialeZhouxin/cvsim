"""T4: step runtime, delay queues, warm-up/drain and six-path execution."""

from __future__ import annotations

import math

import numpy as np
import pytest
from tdm_helpers import (
    assert_slices_close,
    six_path_network,
    tdm_aligned,
    two_path_loop,
    wire,
)

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import OBSERVATION_STAGES, RunConfig
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import (
    EventKey,
    InputState,
    Network,
    beamsplitter,
    coherent_source,
    delay,
    keep,
    vacuum_source,
)
from cvsim.tdm.runtime import (
    drain,
    initialize,
    snapshot,
    step_slot,
    warmup,
)

ATOL = 1e-12
AMP = 1.0 / math.sqrt(2.0)


def _step_many(plan, config, slots):
    state = initialize(plan, config)
    last = None
    for _ in range(slots):
        last = step_slot(plan, state)
        state = last.state
    assert last is not None
    return state, last


def test_initialize_keeps_d_independent_vacuum_modes_in_flight() -> None:
    plan = compile_network(two_path_loop(2, source_kind="vacuum"))
    state = initialize(plan, RunConfig(measurement_mode="mean"))
    assert state.slot == 0
    assert state.event_index == 0
    assert state.slot_open is False
    assert state.tdm.nmode == 2
    assert len(state.tdm.in_flight) == 2
    assert all(entry.due_slot == i for i, entry in enumerate(state.tdm.in_flight))
    np.testing.assert_allclose(state.tdm.state.V, np.eye(4) * 0.5, atol=ATOL, rtol=0)
    np.testing.assert_allclose(state.tdm.state.rbar, 0.0, atol=ATOL, rtol=0)

    result = step_slot(plan, state)
    state = result.state
    assert state.slot == 0
    assert state.event_index == len(plan.events)
    assert state.slot_open is False
    assert len(state.tdm.in_flight) == 2
    assert [entry.due_slot for entry in state.tdm.in_flight] == [1, 2]

    produced = [
        log
        for log in state.logs
        if log.action == "produce" and log.instance == "src" and log.slot == 0
    ]
    assert len(produced) == 1 and produced[0].mode is not None
    consumed = [
        log
        for log in state.logs
        if log.action == "consume" and log.mode == produced[0].mode
    ]
    assert len(consumed) == 1
    writes = [log for log in state.logs if log.action == "delay_write" and log.slot == 0]
    assert len(writes) == 1
    assert writes[0].instance == "dly" and writes[0].due_slot == 2

    # A completed slot must not execute its source twice if we continue.
    second = step_slot(plan, state)
    assert second.state.slot == 1
    assert (
        len(
            [
                log
                for log in second.state.logs
                if log.action == "produce" and log.instance == "src" and log.slot == 0
            ]
        )
        == 1
    )


def test_delay_one_never_returns_in_the_same_slot() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    config = RunConfig(
        measurement_mode="mean",
        inputs={"src": {0: InputState.coherent(AMP)}},
    )
    state = initialize(plan, config)
    state = step_slot(plan, state).state
    key0 = plan.readout_key(0, "hd")
    assert state.readouts[key0] == pytest.approx(AMP, abs=ATOL, rel=0)
    write0 = [log for log in state.logs if log.action == "delay_write" and log.slot == 0]
    assert len(write0) == 1 and write0[0].due_slot == 1 and write0[0].mode is not None
    assert not any(
        log.action == "arrive" and log.slot == 0 and log.mode == write0[0].mode
        for log in state.logs
    )

    state = step_slot(plan, state).state
    key1 = plan.readout_key(1, "hd")
    assert state.readouts[key1] == pytest.approx(-0.5, abs=ATOL, rel=0)
    assert any(
        log.action == "arrive" and log.slot == 1 and log.mode == write0[0].mode
        for log in state.logs
    )


@pytest.mark.parametrize("d", [1, 3])
def test_runtime_matches_expanded_at_first_and_repeated_returns(d: int) -> None:
    plan = compile_network(two_path_loop(d, source_kind="vacuum"))
    config = RunConfig(
        measurement_mode="mean",
        inputs={"src": {0: InputState.coherent(AMP)}},
    )
    horizon = 10
    expanded = run_expanded(plan, horizon, config)
    state, _ = _step_many(plan, config, horizon)

    for slot in range(horizon):
        for stage in OBSERVATION_STAGES:
            assert_slices_close(state.slices[(slot, stage)], expanded.slices[(slot, stage)])

    ids_r, r_r, v_r = tdm_aligned(state.tdm)
    ids_e, r_e, v_e = tdm_aligned(expanded.final_state)
    assert ids_r == ids_e
    np.testing.assert_allclose(r_r, r_e, atol=ATOL, rtol=0)
    np.testing.assert_allclose(v_r, v_e, atol=ATOL, rtol=0)
    assert set(state.readouts) == set(expanded.readouts)
    for key in state.readouts:
        assert state.readouts[key] == pytest.approx(
            expanded.readouts[key], abs=ATOL, rel=0
        )


def _six_path_config() -> RunConfig:
    slot0 = {
        "s0": InputState.coherent(0.4),
        "s1": InputState.coherent(0.3j),
        "s2": InputState.squeezed(0.3, 0.1),
        "s3": InputState.squeezed(0.25, -0.2),
        "s4": InputState.squeezed(0.2, 0.3),
        "s5": InputState.coherent(-0.15 + 0.1j),
    }
    inputs = {
        source: {0: value, 1: InputState.vacuum(), 2: InputState.vacuum()}
        for source, value in slot0.items()
    }
    return RunConfig(measurement_mode="mean", inputs=inputs)


def test_six_path_runtime_matches_expanded_and_checks_port_order_and_cross_blocks() -> None:
    plan = compile_network(six_path_network())
    config = _six_path_config()
    horizon = 3
    expanded = run_expanded(plan, horizon, config)
    state, _ = _step_many(plan, config, horizon)

    for slot in range(horizon):
        for stage in OBSERVATION_STAGES:
            assert_slices_close(state.slices[(slot, stage)], expanded.slices[(slot, stage)])

    pre = state.slices[(0, "pre_measure")]
    mix0 = pre.outputs[EventKey("mix", "out0", 0, "beamsplitter")]
    mix1 = pre.outputs[EventKey("mix", "out1", 0, "beamsplitter")]
    cov = pre.covariance([mix0, mix1])
    cross_block = cov[:2, 2:4]
    assert np.max(np.abs(cross_block)) > 1e-4

    assert any(
        log.action == "delay_write" and log.instance == "dly" and log.due_slot == 2
        for log in state.logs
    )
    assert any(
        log.action == "arrive" and log.instance == "dly" and log.slot == 2
        for log in state.logs
    )


def test_port_order_preserves_real_and_imaginary_displacements() -> None:
    plan = compile_network(
        Network(
            instances=(
                coherent_source("s0", 0.4),
                coherent_source("s1", 0.3j),
                beamsplitter("bs", -math.pi / 4),
                keep("k0"),
                keep("k1"),
            ),
            connections=(
                wire(("s0", "out"), ("bs", "in0")),
                wire(("s1", "out"), ("bs", "in1")),
                wire(("bs", "out0"), ("k0", "in")),
                wire(("bs", "out1"), ("k1", "in")),
            ),
        )
    )
    state = initialize(plan, RunConfig(measurement_mode="replay"))
    state = step_slot(plan, state).state
    sl = state.slices[(0, "slot_end")]
    out0 = sl.outputs[EventKey("bs", "out0", 0, "beamsplitter")]
    out1 = sl.outputs[EventKey("bs", "out1", 0, "beamsplitter")]
    assert sl.mean(out0) == pytest.approx((0.4, -0.3), abs=ATOL)
    assert sl.mean(out1) == pytest.approx((0.4, 0.3), abs=ATOL)


def test_measured_loop_mode_count_is_bounded_and_kept_outputs_grow() -> None:
    d = 3
    plan = compile_network(two_path_loop(d, source_kind="vacuum"))
    config = RunConfig(measurement_mode="mean")
    state, last = _step_many(plan, config, 8)
    assert state.tdm.nmode == d
    assert len(state.tdm.in_flight) == d
    assert state.active_peak == d + 1
    assert last.metrics["active_mode_peak"] == d + 1
    assert last.metrics["in_flight_modes"] == d
    assert last.metrics["growth_reason"] is None

    src = vacuum_source("src")
    bs = beamsplitter("bs", -math.pi / 4)
    kp = keep("kp")
    dly = delay("dly", d)
    keep_plan = compile_network(
        Network(
            instances=(src, bs, kp, dly),
            connections=(
                wire(("src", "out"), ("bs", "in0")),
                wire(("bs", "out0"), ("kp", "in")),
                wire(("bs", "out1"), ("dly", "in")),
                wire(("dly", "out"), ("bs", "in1")),
            ),
        )
    )
    kept_state, kept_last = _step_many(
        keep_plan, RunConfig(measurement_mode="replay"), 5
    )
    assert kept_state.tdm.nmode == d + 5
    assert kept_last.metrics["kept_modes"] == 5
    assert kept_last.metrics["growth_reason"] == "kept_outputs"
    assert kept_state.active_peak == d + 5


def test_warmup_and_drain_share_clock_and_keep_tail() -> None:
    plan = compile_network(two_path_loop(1, alpha=AMP, source_kind="coherent"))
    config = RunConfig(measurement_mode="mean")
    state = initialize(plan, config)
    warm_result = warmup(plan, state, 2)
    state = warm_result.state
    assert state.slot == 1
    assert state.slot_open is False
    assert state.event_index == len(plan.events)
    assert {log.slot for log in state.logs} == {0, 1}

    # Compare against an explicitly specified input history: slots 0,1 are
    # coherent (the default) and slots 2,3 are vacuum (what drain must use).
    reference_config = RunConfig(
        measurement_mode="mean",
        inputs={
            "src": [
                InputState.coherent(AMP),
                InputState.coherent(AMP),
                InputState.vacuum(),
                InputState.vacuum(),
            ]
        },
    )
    reference = run_expanded(plan, 4, reference_config)

    drained_result = drain(plan, state, 4)
    state = drained_result.state
    assert state.slot == 3
    assert state.slot_open is False
    assert state.event_index == len(plan.events)
    assert {log.slot for log in state.logs} == {0, 1, 2, 3}
    for slot in range(4):
        for stage in OBSERVATION_STAGES:
            assert_slices_close(state.slices[(slot, stage)], reference.slices[(slot, stage)])
    for key in reference.readouts:
        assert state.readouts[key] == pytest.approx(
            reference.readouts[key], abs=ATOL, rel=0
        )
    # The lossless loop still has a nonzero tail at the cutoff.
    assert state.tdm.nmode == 1
    assert len(state.tdm.in_flight) == 1
    assert state.readouts[plan.readout_key(3, "hd")] != pytest.approx(0.0, abs=1e-10)


def test_snapshot_is_independent_at_slot_boundary() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    config = RunConfig(measurement_mode="mean")
    state = initialize(plan, config)
    snap = snapshot(state)
    assert snap is not state
    assert not np.shares_memory(snap.tdm.state.V, state.tdm.state.V)
    result = step_slot(plan, snap)
    assert result.state.slot == 0
    assert state.logs == []
    assert state.tdm.nmode == 1
