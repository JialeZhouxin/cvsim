"""T3: independent finite-window execution and absolute-slot addressing."""

from __future__ import annotations

import math

import numpy as np
import pytest
from tdm_helpers import mode_id, two_path_loop, wire

from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.gaussian.gates import beamsplitter
from cvsim.gaussian.observables import homodyne_condition
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import OBSERVATION_STAGES, RunConfig, input_for
from cvsim.tdm.errors import BudgetError, MissingReadoutError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import (
    EventKey,
    InputState,
    Network,
    coherent_source,
    delay,
    homodyne,
    keep,
    squeezed_source,
    vacuum_source,
)
from cvsim.tdm.network import (
    beamsplitter as bs,
)

ATOL = 1e-12
AMP = 1.0 / math.sqrt(2.0)


def _echo_mean(slot: int, d: int) -> float:
    if slot == 0:
        return AMP
    if slot % d:
        return 0.0
    n = slot // d
    return -AMP * (AMP**n)


def _static_two_mode_network():
    instances = (
        coherent_source("s0", 0.4 - 0.2j),
        squeezed_source("s1", 0.35, 0.25),
        bs("bs", 0.6, 0.2),
        keep("k0"),
        keep("k1"),
    )
    connections = (
        wire(("s0", "out"), ("bs", "in0")),
        wire(("s1", "out"), ("bs", "in1")),
        wire(("bs", "out0"), ("k0", "in")),
        wire(("bs", "out1"), ("k1", "in")),
    )
    return compile_network(Network(instances=instances, connections=connections))


@pytest.mark.parametrize("d", [1, 3])
@pytest.mark.parametrize("horizon_kind", ["d", "d+1", "2d+1", "10"])
def test_pulse_echo_slots_and_signs(d: int, horizon_kind: str) -> None:
    horizon = {
        "d": d,
        "d+1": d + 1,
        "2d+1": 2 * d + 1,
        "10": 10,
    }[horizon_kind]
    plan = compile_network(two_path_loop(d, source_kind="vacuum"))
    config = RunConfig(
        measurement_mode="mean",
        inputs={"src": {0: InputState.coherent(AMP)}},
    )
    result = run_expanded(plan, horizon, config)

    for slot in range(horizon):
        key = plan.readout_key(slot, "hd")
        expected = _echo_mean(slot, d)
        got = result.readouts[key]
        assert got == pytest.approx(expected, abs=ATOL, rel=0), (
            f"delay={d} slot={slot}: {got} != {expected}"
        )

    # Direct outputs are present at slot 0, but the first delayed return must
    # wait exactly d slots (no negative index / wrap-around).
    assert result.readouts[plan.readout_key(0, "hd")] != 0.0
    if horizon == d:
        assert all(
            result.readouts[plan.readout_key(slot, "hd")] == pytest.approx(
                0.0, abs=ATOL, rel=0
            )
            for slot in range(1, horizon)
        )
    if horizon >= d + 1:
        assert result.readouts[plan.readout_key(d, "hd")] == pytest.approx(
            -0.5, abs=ATOL, rel=0
        )


def test_expanded_static_fragment_matches_handwritten_gaussian_circuit() -> None:
    plan = _static_two_mode_network()
    result = run_expanded(plan, 1, RunConfig(measurement_mode="replay"))
    sl = result.slice(0, "slot_end")
    assert sl.modes == (
        EventKey("bs", "out0", 0, "beamsplitter"),
        EventKey("bs", "out1", 0, "beamsplitter"),
    )

    circuit = GaussianCircuit(2)
    circuit.displace(0, 0.4 - 0.2j)
    circuit.squeeze(1, 0.35, 0.25)
    circuit.beamsplitter(0, 1, 0.6, 0.2)
    expected = circuit.run()
    assert isinstance(expected, GaussianState)
    np.testing.assert_allclose(sl.state.V, expected.V, atol=ATOL, rtol=0)
    np.testing.assert_allclose(sl.state.rbar, expected.rbar, atol=ATOL, rtol=0)


def test_observation_stages_exclude_future_inputs_and_keep_inflight_refs() -> None:
    d = 2
    plan = compile_network(two_path_loop(d, source_kind="vacuum"))
    config = RunConfig(
        measurement_mode="mean",
        inputs={"src": {0: InputState.coherent(AMP)}},
    )
    result = run_expanded(plan, 4, config)

    for slot in range(4):
        for stage in OBSERVATION_STAGES:
            assert (slot, stage) in result.slices
            sl = result.slice(slot, stage)
            assert len(sl.modes) == sl.state.nmode
            live_flight = {entry.mode for entry in sl.in_flight}
            assert all(
                mode in sl.outputs.values() or mode in live_flight for mode in sl.modes
            )

    pre = result.slice(0, "pre_measure")
    post = result.slice(0, "post_measure")
    end = result.slice(0, "slot_end")
    out0 = EventKey("bs", "out0", 0, "beamsplitter")
    out1 = EventKey("bs", "out1", 0, "beamsplitter")

    # Future source modes are allocated only in the full expanded state;
    # slices must exclude them.
    future = [mode_id("src", "out", k, "vacuum") for k in (1, 2, 3)]
    assert all(m not in pre.modes and m not in end.modes for m in future)
    assert pre.state.nmode == 3
    assert post.state.nmode == 2
    assert end.state.nmode == 2

    assert out0 in pre.modes and out1 in pre.modes
    assert out0 in pre.outputs and out1 in pre.outputs
    assert out0 not in post.modes
    assert out0 in pre.outputs and out0 not in post.modes

    key0 = plan.readout_key(0, "hd")
    assert key0 not in pre.readouts
    assert key0 in post.readouts

    # At slot end exactly d references remain in flight: the not-yet-arrived
    # initial vacuum and this slot's delay write.
    assert len(end.in_flight) == d
    assert [entry.due_slot for entry in end.in_flight] == [1, 2]
    assert len({entry.mode for entry in end.in_flight}) == d


def test_expanded_budget_refuses_before_allocation_and_reports_memory() -> None:
    plan = compile_network(two_path_loop(3, source_kind="vacuum"))
    horizon = 10
    total_modes = horizon + 3
    single = 32 * total_modes * total_modes

    refused = RunConfig(measurement_mode="mean", budget_bytes=single - 1)
    with pytest.raises(BudgetError) as exc:
        run_expanded(plan, horizon, refused)
    assert str(total_modes) in str(exc.value)

    # A budget below the documented peak estimate is also refused before
    # any dense state is allocated.
    allowed = RunConfig(measurement_mode="mean", budget_bytes=4 * single)
    result = run_expanded(plan, horizon, allowed)
    metrics = result.metrics
    assert metrics["total_modes"] == total_modes
    assert metrics["single_matrix_bytes"] == single
    assert metrics["estimated_peak_bytes"] == 4 * single
    assert metrics["budget_bytes"] == 4 * single

    too_small = RunConfig(measurement_mode="mean", budget_bytes=4 * single - 1)
    with pytest.raises(BudgetError):
        run_expanded(plan, horizon, too_small)


def test_replay_conditions_explicitly_and_future_records_do_not_change_past() -> None:
    plan = compile_network(two_path_loop(2, source_kind="vacuum"))
    key0 = plan.readout_key(0, "hd")
    key1 = plan.readout_key(1, "hd")
    base = RunConfig(
        measurement_mode="replay",
        inputs={"src": {0: InputState.squeezed(0.4)}},
        readouts={key0: 0.35, key1: 0.1},
    )
    result = run_expanded(plan, 2, base)
    sl = result.slice(0, "post_measure")
    out1 = EventKey("bs", "out1", 0, "beamsplitter")
    got = sl.state if sl.modes == (out1,) else None
    if got is None:
        # The not-yet-arrived initial vacuum is also present; project to out1.
        idx = sl.mode_index(out1)
        got = GaussianState(
            V=sl.state.V[
                np.ix_(
                    [idx, len(sl.modes) + idx],
                    [idx, len(sl.modes) + idx],
                )
            ],
            rbar=sl.state.rbar[[idx, len(sl.modes) + idx]],
        )

    pre = beamsplitter(
        GaussianState.product(GaussianState.squeezed(0.4), GaussianState.vacuum(1)),
        0,
        1,
        -math.pi / 4,
        0.0,
    )
    expected = homodyne_condition(pre, 0, 0.0, 0.35).remove_mode(0)
    np.testing.assert_allclose(got.V, expected.V, atol=ATOL, rtol=0)
    np.testing.assert_allclose(got.rbar, expected.rbar, atol=ATOL, rtol=0)

    # Preloaded future record cannot change the current posterior.
    changed_future = RunConfig(
        measurement_mode="replay",
        inputs=base.inputs,
        readouts={key0: 0.35, key1: -0.7},
    )
    other = run_expanded(plan, 2, changed_future)
    sl_other = other.slice(0, "post_measure")
    np.testing.assert_allclose(sl_other.state.V, sl.state.V, atol=ATOL, rtol=0)
    np.testing.assert_allclose(sl_other.state.rbar, sl.state.rbar, atol=ATOL, rtol=0)

    # Same record gives the same posterior; opposite record flips the
    # conditional mean while leaving the covariance unchanged.
    flipped = RunConfig(
        measurement_mode="replay",
        inputs=base.inputs,
        readouts={key0: -0.35, key1: 0.1},
    )
    res_flip = run_expanded(plan, 2, flipped)
    sl_flip = res_flip.slice(0, "post_measure")
    np.testing.assert_allclose(sl_flip.state.V, sl.state.V, atol=ATOL, rtol=0)
    assert not np.allclose(sl_flip.state.rbar, sl.state.rbar, atol=1e-8, rtol=0)

    missing = RunConfig(
        measurement_mode="replay",
        inputs=base.inputs,
        readouts={key0: 0.35},
    )
    with pytest.raises(MissingReadoutError):
        run_expanded(plan, 2, missing)


def test_swapped_beamsplitter_inputs_flip_signed_coherent_response() -> None:
    def network(swapped: bool):
        src = vacuum_source("src")
        dly = delay("dly", 1)
        hd = homodyne("hd", 0.0)
        insts = (src, bs("bs", -math.pi / 4, 0.0), hd, dly)
        in0 = ("dly", "out") if swapped else ("src", "out")
        in1 = ("src", "out") if swapped else ("dly", "out")
        conns = (
            wire(in0, ("bs", "in0")),
            wire(in1, ("bs", "in1")),
            wire(("bs", "out0"), ("hd", "in")),
            wire(("bs", "out1"), ("dly", "in")),
        )
        return compile_network(Network(instances=insts, connections=conns))

    cfg = RunConfig(
        measurement_mode="mean",
        inputs={"src": {0: InputState.coherent(AMP)}},
    )
    normal = run_expanded(network(False), 1, cfg)
    swapped = run_expanded(network(True), 1, cfg)
    k = EventKey("hd", "out", 0, "homodyne")
    assert normal.readouts[k] == pytest.approx(AMP, abs=ATOL, rel=0)
    assert swapped.readouts[k] == pytest.approx(-AMP, abs=ATOL, rel=0)


def test_input_for_uses_plan_defaults_and_drain_override() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    config = RunConfig(inputs={"src": {0: InputState.coherent(0.3)}})
    assert input_for(plan, config, "src", 0).kind == "coherent"
    assert input_for(plan, config, "src", 1).kind == "vacuum"
    assert input_for(plan, config, "src", 0, drain_from=0).kind == "vacuum"
