"""T5: measurement replay, visibility, feed-forward and actual posteriors."""

from __future__ import annotations

import math

import numpy as np
import pytest
from tdm_helpers import (
    assert_slices_close,
    conditional_network,
    feedforward_kept_network,
    feedforward_measure_network,
    two_path_loop,
)

from cvsim.gaussian.observables import homodyne_condition
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import (
    DuplicateEventError,
    MissingReadoutError,
    NetworkError,
    RunError,
    UnavailableReadoutError,
)
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.measurement import measure_mode, read_committed_readout
from cvsim.tdm.network import (
    Connection,
    EventKey,
    InputState,
    Network,
    ReadoutRef,
    coherent_source,
    heterodyne,
    homodyne,
    vacuum_source,
)
from cvsim.tdm.runtime import initialize, step_slot

ATOL = 1e-12
SIN08 = math.sin(0.8)


def _run_runtime(plan, config, slots):
    state = initialize(plan, config)
    for _ in range(slots):
        state = step_slot(plan, state).state
    return state


def test_future_readout_is_not_visible_and_explicit_read_checks_time() -> None:
    plan = compile_network(
        feedforward_measure_network(
            visible_after=1,
            control_delay=1,
            initial_angle=0.0,
            initial_alpha=0.0,
        )
    )
    config = RunConfig(measurement_mode="mean")
    state = _run_runtime(plan, config, 3)

    assert state.readouts[plan.readout_key(0, "hy")] == pytest.approx(0.4, abs=ATOL)
    assert state.readouts[plan.readout_key(0, "hd_i")] == pytest.approx(0.0, abs=ATOL)
    assert state.readouts[plan.readout_key(1, "hd_i")] == pytest.approx(0.0, abs=ATOL)
    assert state.readouts[plan.readout_key(0, "hd_v")] == pytest.approx(0.0, abs=ATOL)
    assert state.readouts[plan.readout_key(1, "hd_v")] == pytest.approx(0.0, abs=ATOL)
    assert state.readouts[plan.readout_key(2, "hd_i")] == pytest.approx(
        math.sqrt(2.0) * SIN08, abs=ATOL
    )
    assert state.readouts[plan.readout_key(2, "hd_v")] == pytest.approx(
        math.sqrt(2.0) * 0.2, abs=ATOL
    )
    key0 = plan.readout_key(0, "hy")
    with pytest.raises(UnavailableReadoutError):
        read_committed_readout(key0, state.readouts, now_slot=0, visible_after=1)
    assert read_committed_readout(
        key0, state.readouts, now_slot=1, visible_after=1
    ) == pytest.approx(0.4, abs=ATOL)

    # With all replay values preloaded, the future records still must not
    # reach the slot-0/1 controller; the retained displacement exposes the
    # control value directly in the slot-end state.
    replay_plan = compile_network(
        feedforward_kept_network(
            visible_after=1, control_delay=1, initial_alpha=0.25
        )
    )
    replay = RunConfig(
        measurement_mode="replay",
        readouts={
            replay_plan.readout_key(0, "hy"): 0.4,
            replay_plan.readout_key(1, "hy"): -0.8,
            replay_plan.readout_key(2, "hy"): 0.6,
        },
    )
    replay_state = initialize(replay_plan, replay)
    expected_x = [math.sqrt(2.0) * 0.25, math.sqrt(2.0) * 0.25, math.sqrt(2.0) * 0.2]
    for slot, expected in enumerate(expected_x):
        replay_state = step_slot(replay_plan, replay_state).state
        sl = replay_state.slices[(slot, "slot_end")]
        kept = sl.outputs[EventKey("kept", "in", slot, "keep")]
        assert sl.mean(kept)[0] == pytest.approx(expected, abs=ATOL)


def test_same_record_same_posterior_and_future_preload_is_ignored() -> None:
    plan = compile_network(two_path_loop(3, source_kind="vacuum"))
    inputs = {
        "src": {
            0: InputState.squeezed(0.4, 0.1),
            1: InputState.squeezed(-0.25, 0.0),
            2: InputState.squeezed(0.4, 0.0),
            3: InputState.squeezed(-0.25, 0.0),
        }
    }
    readouts = {
        plan.readout_key(0, "hd"): 0.4,
        plan.readout_key(1, "hd"): -0.25,
        plan.readout_key(2, "hd"): 0.35,
        plan.readout_key(3, "hd"): -0.3,
    }
    config = RunConfig(
        measurement_mode="replay", inputs=inputs, readouts=readouts
    )
    expanded = run_expanded(plan, 4, config)
    state = _run_runtime(plan, config, 4)
    for slot in range(4):
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(state.slices[(slot, stage)], expanded.slices[(slot, stage)])

    # The slot-0 post-measurement state must be the literal Gaussian
    # conditioning of the slot-0 pre-measurement prediction.
    pre = state.slices[(0, "pre_measure")]
    post = state.slices[(0, "post_measure")]
    measured_mode = pre.outputs[EventKey("bs", "out0", 0, "beamsplitter")]
    idx = pre.mode_index(measured_mode)
    conditioned = homodyne_condition(pre.state, idx, 0.0, 0.4).remove_mode(idx)
    expected_modes = tuple(mode for mode in pre.modes if mode != measured_mode)
    assert post.modes == expected_modes
    np.testing.assert_allclose(post.state.V, conditioned.V, atol=ATOL, rtol=0)
    np.testing.assert_allclose(post.state.rbar, conditioned.rbar, atol=ATOL, rtol=0)

    # Flip the given record: conditional means flip, covariance is unchanged.
    plus_config = RunConfig(
        measurement_mode="replay",
        inputs={"src": {0: InputState.squeezed(0.4, 0.0)}},
        readouts={plan.readout_key(0, "hd"): 0.4},
    )
    minus_config = RunConfig(
        measurement_mode="replay",
        inputs={"src": {0: InputState.squeezed(0.4, 0.0)}},
        readouts={plan.readout_key(0, "hd"): -0.4},
    )
    plus = _run_runtime(plan, plus_config, 1)
    minus = _run_runtime(plan, minus_config, 1)
    plus_sl = plus.slices[(0, "post_measure")]
    minus_sl = minus.slices[(0, "post_measure")]
    assert plus_sl.modes == minus_sl.modes
    np.testing.assert_allclose(plus_sl.state.V, minus_sl.state.V, atol=ATOL, rtol=0)
    np.testing.assert_allclose(
        minus_sl.state.rbar, -plus_sl.state.rbar, atol=ATOL, rtol=0
    )

    # Preloading a different slot-1 result must not change the slot-0
    # conditional state or the already committed slot-0 readouts.
    base_config = RunConfig(
        measurement_mode="replay",
        inputs={"src": {0: InputState.squeezed(0.4, 0.0)}},
        readouts={plan.readout_key(0, "hd"): 0.4},
    )
    future_config = RunConfig(
        measurement_mode="replay",
        inputs={"src": {0: InputState.squeezed(0.4, 0.0)}},
        readouts={
            plan.readout_key(0, "hd"): 0.4,
            plan.readout_key(1, "hd"): 99.0,
        },
    )
    base_state = _run_runtime(plan, base_config, 1)
    future_state = _run_runtime(plan, future_config, 1)
    for stage in ("pre_measure", "post_measure", "slot_end"):
        assert_slices_close(
            base_state.slices[(0, stage)], future_state.slices[(0, stage)]
        )


def test_readout_drives_angle_and_displacement() -> None:
    plan = compile_network(
        feedforward_measure_network(
            visible_after=0,
            control_delay=1,
            initial_angle=0.0,
            initial_alpha=0.0,
        )
    )
    config = RunConfig(measurement_mode="mean")
    expanded = run_expanded(plan, 3, config)
    state = _run_runtime(plan, config, 3)
    for slot in range(3):
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(state.slices[(slot, stage)], expanded.slices[(slot, stage)])

    assert state.readouts[plan.readout_key(0, "hd_i")] == pytest.approx(0.0, abs=ATOL)
    assert state.readouts[plan.readout_key(1, "hd_i")] == pytest.approx(
        math.sqrt(2.0) * SIN08, abs=ATOL
    )
    assert state.readouts[plan.readout_key(0, "hd_v")] == pytest.approx(0.0, abs=ATOL)
    assert state.readouts[plan.readout_key(1, "hd_v")] == pytest.approx(
        math.sqrt(2.0) * 0.2, abs=ATOL
    )

    # Negative readout flips both controlled effects.
    negative_plan = compile_network(
        feedforward_measure_network(
            y_alpha=-0.4 / math.sqrt(2.0),
            visible_after=0,
            control_delay=1,
            initial_angle=0.0,
            initial_alpha=0.0,
        )
    )
    negative = _run_runtime(negative_plan, RunConfig(measurement_mode="mean"), 2)
    assert negative.readouts[negative_plan.readout_key(1, "hd_i")] == pytest.approx(
        -math.sqrt(2.0) * SIN08, abs=ATOL
    )
    assert negative.readouts[negative_plan.readout_key(1, "hd_v")] == pytest.approx(
        -math.sqrt(2.0) * 0.2, abs=ATOL
    )

    # y = 0 is legal and must replace the explicit initial value at slot 1.
    zero_plan = compile_network(
        feedforward_measure_network(
            y_alpha=0.0,
            visible_after=0,
            control_delay=1,
            initial_angle=0.3,
            initial_alpha=-0.1,
        )
    )
    zero = _run_runtime(zero_plan, RunConfig(measurement_mode="mean"), 2)
    assert zero.readouts[zero_plan.readout_key(0, "hd_i")] == pytest.approx(
        math.sqrt(2.0) * math.sin(0.3), abs=ATOL
    )
    assert zero.readouts[zero_plan.readout_key(0, "hd_v")] == pytest.approx(
        -math.sqrt(2.0) * 0.1, abs=ATOL
    )
    assert zero.readouts[zero_plan.readout_key(1, "hd_i")] == pytest.approx(0.0, abs=ATOL)
    assert zero.readouts[zero_plan.readout_key(1, "hd_v")] == pytest.approx(0.0, abs=ATOL)


def test_measurement_delete_once_physical_and_heterodyne_complex() -> None:
    for kind, value in (("homodyne", 0.35), ("heterodyne", 0.3 + 0.2j)):
        plan = compile_network(conditional_network(measurement_kind=kind))
        key = plan.readout_key(0, "meas")
        config = RunConfig(measurement_mode="replay", readouts={key: value})
        state = initialize(plan, config)
        result = step_slot(plan, state)
        state = result.state
        state.tdm.validate()
        assert state.tdm.nmode == 1
        assert [log.action for log in state.logs].count("measure") == 1
        if kind == "heterodyne":
            assert isinstance(state.readouts[key], complex)
            assert state.readouts[key] == pytest.approx(complex(value), abs=ATOL)
        else:
            assert isinstance(state.readouts[key], float)
            assert state.readouts[key] == pytest.approx(float(value), abs=ATOL)
        V = state.tdm.state.V
        np.testing.assert_allclose(V, V.T, atol=ATOL, rtol=0)
        assert state.tdm.state.is_physical()


def test_complex_control_angle_and_nonfinite_values_are_rejected() -> None:
    plan = compile_network(
        Network(
            instances=(
                coherent_source("h_src", 0.3),
                heterodyne("het"),
                coherent_source("i_src", 1j),
                homodyne(
                    "hd_i",
                    ReadoutRef(
                        instance="het",
                        port="out",
                        visible_after=0,
                        control_delay=0,
                    ),
                ),
            ),
            connections=(
                Connection(source=("h_src", "out"), target=("het", "in")),
                Connection(source=("i_src", "out"), target=("hd_i", "in")),
            ),
        )
    )
    config = RunConfig(
        measurement_mode="replay",
        readouts={plan.readout_key(0, "het"): 0.3 + 0.2j},
    )
    state = initialize(plan, config)
    with pytest.raises(RunError):
        step_slot(plan, state)
    assert state.slot == 0 and state.logs == [] and state.readouts == {}

    loop_plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    bad = RunConfig(
        measurement_mode="replay",
        readouts={loop_plan.readout_key(0, "hd"): float("nan")},
    )
    with pytest.raises(RunError):
        initialize(loop_plan, bad)

    with pytest.raises(NetworkError):
        compile_network(
            Network(
                instances=(
                    vacuum_source("src"),
                    vacuum_source("src"),
                ),
                connections=(),
            )
        )


def test_missing_record_and_duplicate_consumption() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    config = RunConfig(measurement_mode="replay")
    state = initialize(plan, config)
    with pytest.raises(MissingReadoutError):
        step_slot(plan, state)
    assert state.logs == [] and state.readouts == {}
    assert state.slot == 0 and state.event_index == 0 and state.slot_open is False

    replay = RunConfig(
        measurement_mode="replay",
        readouts={plan.readout_key(0, "hd"): 0.3},
    )
    done = step_slot(plan, initialize(plan, replay)).state
    event = plan.event("hd")
    with pytest.raises(DuplicateEventError):
        measure_mode(
            done.tdm,
            next(iter(done.tdm.mode_ids)),
            event=event,
            slot=0,
            params={"phi": 0.0},
            config=done.config,
            readouts=done.readouts,
            consumed=done.consumed,
        )


def test_squeezed_loop_replay_matches_documented_numeric_sample() -> None:
    plan = compile_network(two_path_loop(3, source_kind="vacuum"))
    inputs = {
        "src": {
            slot: InputState.squeezed(0.4 if slot % 2 == 0 else -0.25, 0.0)
            for slot in range(10)
        }
    }
    readouts = {
        plan.readout_key(slot, "hd"): (-1.0) ** slot * 0.4 for slot in range(10)
    }
    config = RunConfig(measurement_mode="replay", inputs=inputs, readouts=readouts)
    expanded = run_expanded(plan, 10, config)
    state = _run_runtime(plan, config, 10)
    for slot in range(10):
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(state.slices[(slot, stage)], expanded.slices[(slot, stage)])
    pre3 = state.slices[(3, "pre_measure")]
    direct = pre3.outputs[EventKey("bs", "out0", 3, "beamsplitter")]
    assert pre3.mean(direct)[0] == pytest.approx(0.1074658, abs=1e-6)
