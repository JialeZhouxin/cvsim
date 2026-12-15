"""T5: aligned expanded-vs-runtime equivalence and handwritten gate signs."""

from __future__ import annotations

import numpy as np
from tdm_helpers import (
    assert_slices_close,
    feedforward_kept_network,
    feedforward_measure_network,
    six_path_network,
    wire,
)

from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import (
    EventKey,
    InputState,
    Network,
    beamsplitter,
    coherent_source,
    displacement,
    keep,
    loss,
    phase_shifter,
    squeezed_source,
)
from cvsim.tdm.runtime import initialize, step_slot

ATOL = 1e-12


def _run_runtime(plan, config, slots):
    state = initialize(plan, config)
    for _ in range(slots):
        state = step_slot(plan, state).state
    return state


def test_static_handwritten_circuit_locks_bs_phase_loss_and_displacement_signs() -> None:
    network = Network(
        instances=(
            coherent_source("s0", 0.3 - 0.1j),
            squeezed_source("s1", 0.35, 0.2),
            beamsplitter("bs", 0.6, 0.2),
            phase_shifter("ph", 0.7),
            loss("loss", 0.85),
            displacement("dp", 0.2 - 0.3j),
            keep("k0"),
            keep("k1"),
        ),
        connections=(
            wire(("s0", "out"), ("bs", "in0")),
            wire(("s1", "out"), ("bs", "in1")),
            wire(("bs", "out0"), ("ph", "in")),
            wire(("ph", "out"), ("dp", "in")),
            wire(("dp", "out"), ("k0", "in")),
            wire(("bs", "out1"), ("loss", "in")),
            wire(("loss", "out"), ("k1", "in")),
        ),
    )
    plan = compile_network(network)
    config = RunConfig(measurement_mode="replay")
    expanded = run_expanded(plan, 1, config)
    runtime = _run_runtime(plan, config, 1)
    for stage in ("pre_measure", "post_measure", "slot_end"):
        assert_slices_close(runtime.slices[(0, stage)], expanded.slices[(0, stage)])

    circuit = GaussianCircuit(2)
    circuit.displace(0, 0.3 - 0.1j)
    circuit.squeeze(1, 0.35, 0.2)
    circuit.beamsplitter(0, 1, 0.6, 0.2)
    circuit.phase(0, 0.7)
    circuit.loss(1, 0.85)
    circuit.displace(0, 0.2 - 0.3j)
    expected = circuit.run()
    sl = runtime.slices[(0, "slot_end")]
    ids = (
        EventKey("dp", "out", 0, "displace"),
        EventKey("loss", "out", 0, "loss"),
    )
    assert set(sl.modes) == set(ids)
    indices = [sl.mode_index(mode) for mode in ids]
    m = len(ids)
    order = indices + [i + m for i in indices]
    np.testing.assert_allclose(
        sl.state.V[np.ix_(order, order)], expected.V, atol=ATOL, rtol=0
    )
    np.testing.assert_allclose(
        sl.state.rbar[order], expected.rbar, atol=ATOL, rtol=0
    )


def test_feedforward_expanded_and_runtime_agree_on_full_state_and_covariance() -> None:
    plan = compile_network(
        feedforward_measure_network(
            visible_after=1,
            control_delay=1,
            initial_angle=0.0,
            initial_alpha=0.0,
        )
    )
    config = RunConfig(measurement_mode="mean")
    horizon = 4
    expanded = run_expanded(plan, horizon, config)
    runtime = _run_runtime(plan, config, horizon)
    for slot in range(horizon):
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(runtime.slices[(slot, stage)], expanded.slices[(slot, stage)])
    assert set(runtime.readouts) == set(expanded.readouts)

    kept_plan = compile_network(
        feedforward_kept_network(
            visible_after=1, control_delay=1, initial_alpha=0.25
        )
    )
    kept_config = RunConfig(
        measurement_mode="replay",
        readouts={
            kept_plan.readout_key(0, "hy"): 0.4,
            kept_plan.readout_key(1, "hy"): -0.8,
            kept_plan.readout_key(2, "hy"): 0.6,
        },
    )
    kept_expanded = run_expanded(kept_plan, 3, kept_config)
    kept_runtime = _run_runtime(kept_plan, kept_config, 3)
    for slot in range(3):
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(
                kept_runtime.slices[(slot, stage)],
                kept_expanded.slices[(slot, stage)],
            )


def test_six_path_replay_equivalence_preserves_full_cross_covariance() -> None:
    plan = compile_network(six_path_network())
    slot0 = {
        "s0": InputState.coherent(0.4),
        "s1": InputState.coherent(0.3j),
        "s2": InputState.squeezed(0.3, 0.1),
        "s3": InputState.squeezed(0.25, -0.2),
        "s4": InputState.squeezed(0.2, 0.3),
        "s5": InputState.coherent(-0.15 + 0.1j),
    }
    inputs = {
        source: {
            0: value,
            1: InputState.squeezed(0.2, 0.1),
            2: InputState.vacuum(),
        }
        for source, value in slot0.items()
    }
    readouts = {}
    for slot in range(3):
        readouts[plan.readout_key(slot, "hd_a")] = 0.2 + 0.05 * slot
        readouts[plan.readout_key(slot, "hd_b")] = -0.15 + 0.03 * slot
    config = RunConfig(
        measurement_mode="replay", inputs=inputs, readouts=readouts
    )
    horizon = 3
    expanded = run_expanded(plan, horizon, config)
    runtime = _run_runtime(plan, config, horizon)
    for slot in range(horizon):
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(runtime.slices[(slot, stage)], expanded.slices[(slot, stage)])
