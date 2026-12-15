"""P1 coverage gaps: feed-forward rejections, zero-delay paths and clock checks."""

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
from cvsim.tdm.errors import (
    AmbiguousReadoutError,
    CausalCycleError,
    NetworkError,
)
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import (
    BasisSpec,
    EventKey,
    InputState,
    Instance,
    Network,
    PortSpec,
    ReadoutRef,
    coherent_source,
    displacement,
    homodyne,
    keep,
    vacuum_source,
    validate_network,
)
from cvsim.tdm.runtime import drain, initialize, step_slot

ATOL = 1e-12


def _run_runtime(plan, config, slots: int):
    state = initialize(plan, config)
    for _ in range(slots):
        state = step_slot(plan, state).state
    return state


# --- feed-forward declaration errors --------------------------------------


def test_cross_slot_readout_without_initial_is_rejected() -> None:
    net = Network(
        instances=(
            coherent_source("y_src", 0.4 / math.sqrt(2.0)),
            homodyne("hy", 0.0),
            coherent_source("i_src", 1j),
            homodyne(
                "hd_i",
                ReadoutRef(
                    instance="hy",
                    port="out",
                    gain=2.0,
                    visible_after=1,
                    control_delay=1,
                ),
            ),
        ),
        connections=(
            wire(("y_src", "out"), ("hy", "in")),
            wire(("i_src", "out"), ("hd_i", "in")),
        ),
    )
    with pytest.raises(NetworkError) as exc:
        compile_network(net)
    assert exc.value.reason == "missing_readout_initial"
    assert exc.value.instance == "hd_i"
    assert exc.value.port == "phi"


def test_ambiguous_classical_output_requires_explicit_port() -> None:
    template = homodyne("m", 0.0)
    measurement = Instance(
        id="m",
        kind="homodyne",
        ports=(
            *template.ports,
            PortSpec(name="aux", direction="out", signal="classical", basis=None),
        ),
        params={"phi": 0.0},
    )
    net = Network(
        instances=(
            coherent_source("s", 0.3),
            measurement,
            vacuum_source("v"),
            displacement("disp", ReadoutRef(instance="m")),
            keep("k"),
        ),
        connections=(
            wire(("s", "out"), ("m", "in")),
            wire(("v", "out"), ("disp", "in")),
            wire(("disp", "out"), ("k", "in")),
        ),
    )
    # The optical wiring is otherwise valid. The extra classical port would
    # also fail the executable port-set check, but readout binding runs first.
    validate_network(net, executable=False)
    with pytest.raises(AmbiguousReadoutError) as exc:
        compile_network(net)
    assert exc.value.reason == "ambiguous_readout"
    assert exc.value.instance == "disp"
    assert exc.value.port == "alpha"
    assert "multiple" in str(exc.value)


# --- zero-delay feed-forward success paths --------------------------------


def test_zero_delay_readout_drives_displacement_in_same_slot() -> None:
    y = math.sqrt(2.0) * 0.4
    expected_x = math.sqrt(2.0) * 0.5 * y
    assert expected_x == pytest.approx(0.4, abs=ATOL, rel=0)

    net = Network(
        instances=(
            coherent_source("sy", 0.4),
            homodyne("hy", 0.0),
            vacuum_source("sv"),
            displacement(
                "disp",
                ReadoutRef(
                    instance="hy",
                    port="out",
                    gain=0.5,
                    visible_after=0,
                    control_delay=0,
                ),
            ),
            keep("kept"),
        ),
        connections=(
            wire(("sy", "out"), ("hy", "in")),
            wire(("sv", "out"), ("disp", "in")),
            wire(("disp", "out"), ("kept", "in")),
        ),
    )
    plan = compile_network(net)
    assert plan.order.index("hy") < plan.order.index("disp") < plan.order.index("kept")

    config = RunConfig(measurement_mode="mean")
    horizon = 2
    expanded = run_expanded(plan, horizon, config)
    runtime = _run_runtime(plan, config, horizon)
    for slot in range(horizon):
        for stage in OBSERVATION_STAGES:
            assert_slices_close(
                runtime.slices[(slot, stage)], expanded.slices[(slot, stage)]
            )
        key = EventKey("kept", "in", slot, "keep")
        for slices in (runtime.slices, expanded.slices):
            sl = slices[(slot, "slot_end")]
            mean = sl.mean(sl.outputs[key])
            assert mean[0] == pytest.approx(expected_x, abs=ATOL, rel=0)
            assert mean[1] == pytest.approx(0.0, abs=ATOL, rel=0)
    for readouts in (runtime.readouts, expanded.readouts):
        assert readouts[plan.readout_key(0, "hy")] == pytest.approx(
            y, abs=ATOL, rel=0
        )


def test_zero_delay_readout_drives_later_homodyne_in_same_slot() -> None:
    y = math.sqrt(2.0) * 0.4
    net = Network(
        instances=(
            coherent_source("y_src", 0.4),
            homodyne("hy", 0.0),
            coherent_source("i_src", 1j),
            homodyne(
                "hd_i",
                ReadoutRef(
                    instance="hy",
                    port="out",
                    gain=2.0,
                    visible_after=0,
                    control_delay=0,
                ),
            ),
        ),
        connections=(
            wire(("y_src", "out"), ("hy", "in")),
            wire(("i_src", "out"), ("hd_i", "in")),
        ),
    )
    plan = compile_network(net)
    assert plan.order.index("hy") < plan.order.index("hd_i")

    config = RunConfig(measurement_mode="mean")
    expanded = run_expanded(plan, 1, config)
    runtime = _run_runtime(plan, config, 1)
    for stage in OBSERVATION_STAGES:
        assert_slices_close(runtime.slices[(0, stage)], expanded.slices[(0, stage)])
    expected_angle_readout = math.sqrt(2.0) * math.sin(2.0 * y)
    for readouts in (runtime.readouts, expanded.readouts):
        assert readouts[plan.readout_key(0, "hy")] == pytest.approx(
            y, abs=ATOL, rel=0
        )
        assert readouts[plan.readout_key(0, "hd_i")] == pytest.approx(
            expected_angle_readout, abs=ATOL, rel=0
        )


def test_zero_delay_self_readout_is_a_causal_cycle() -> None:
    net = Network(
        instances=(
            coherent_source("s", 0.3),
            homodyne(
                "hd_self",
                ReadoutRef(
                    instance="hd_self",
                    port="out",
                    gain=1.0,
                    visible_after=0,
                    control_delay=0,
                ),
            ),
        ),
        connections=(wire(("s", "out"), ("hd_self", "in")),),
    )
    with pytest.raises(CausalCycleError) as exc:
        compile_network(net)
    text = str(exc.value)
    assert "cycle" in text.lower()
    assert "hd_self" in text


# --- declaration order independence ---------------------------------------


def _permuted_network(net: Network, order_kind: str) -> Network:
    def order(size: int) -> list[int]:
        if order_kind == "reversed":
            return list(reversed(range(size)))
        return list(range(0, size, 2)) + list(range(1, size, 2))

    return Network(
        instances=tuple(net.instances[i] for i in order(len(net.instances))),
        connections=tuple(net.connections[i] for i in order(len(net.connections))),
        clock_period_s=net.clock_period_s,
        bases=net.bases,
        name=net.name,
    )


@pytest.mark.parametrize("order_kind", ["reversed", "even-odd"])
def test_six_path_declaration_order_does_not_change_physics(order_kind: str) -> None:
    base_net = six_path_network()
    shuffled_net = _permuted_network(base_net, order_kind)
    assert shuffled_net.instances != base_net.instances
    assert shuffled_net.connections != base_net.connections

    base_plan = compile_network(base_net)
    plan = compile_network(shuffled_net)
    assert plan.version == base_plan.version
    assert plan.order == base_plan.order

    config = RunConfig(measurement_mode="mean")
    horizon = 3
    base_expanded = run_expanded(base_plan, horizon, config)
    expanded = run_expanded(plan, horizon, config)
    base_runtime = _run_runtime(base_plan, config, horizon)
    runtime = _run_runtime(plan, config, horizon)

    for slot in range(horizon):
        for stage in OBSERVATION_STAGES:
            assert_slices_close(
                expanded.slices[(slot, stage)], base_expanded.slices[(slot, stage)]
            )
            assert_slices_close(
                runtime.slices[(slot, stage)], base_runtime.slices[(slot, stage)]
            )
            assert_slices_close(
                runtime.slices[(slot, stage)], expanded.slices[(slot, stage)]
            )

    for got, expected in (
        (expanded.readouts, base_expanded.readouts),
        (runtime.readouts, base_runtime.readouts),
    ):
        assert set(got) == set(expected)
        for key in got:
            assert abs(complex(got[key]) - complex(expected[key])) <= ATOL

    for got, expected in (
        (expanded.final_state, base_expanded.final_state),
        (runtime.tdm, base_runtime.tdm),
    ):
        ids_got, r_got, v_got = tdm_aligned(got)
        ids_expected, r_expected, v_expected = tdm_aligned(expected)
        assert ids_got == ids_expected
        np.testing.assert_allclose(r_got, r_expected, atol=ATOL, rtol=0)
        np.testing.assert_allclose(v_got, v_expected, atol=ATOL, rtol=0)


# --- clock and time-basis validation --------------------------------------


@pytest.mark.parametrize(
    "clock_period_s",
    [0.0, -40e-9, float("nan")],
    ids=["zero", "negative", "nan"],
)
def test_clock_period_must_be_positive_and_finite(clock_period_s: float) -> None:
    net = Network(instances=(), connections=(), clock_period_s=clock_period_s)
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "invalid_clock_period"


def test_basis_period_must_match_network_clock() -> None:
    net = Network(
        instances=(),
        connections=(),
        bases=(BasisSpec(name="b", period_s=41e-9),),
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "basis_clock_mismatch"
    assert "b" in str(exc.value)


@pytest.mark.parametrize(
    "period_s",
    [0.0, -40e-9, float("nan")],
    ids=["zero", "negative", "nan"],
)
def test_invalid_basis_period_is_rejected(period_s: float) -> None:
    net = Network(
        instances=(),
        connections=(),
        bases=(BasisSpec(name="b", period_s=period_s),),
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "invalid_basis_period"


def test_empty_network_and_matching_basis_period_are_valid() -> None:
    validate_network(Network(instances=(), connections=()))

    basis = BasisSpec(name="b", period_s=40e-9)
    validate_network(Network(instances=(), connections=(), bases=(basis,)))
    validate_network(
        Network(
            instances=(vacuum_source("s", basis="b"), keep("k", basis="b")),
            connections=(wire(("s", "out"), ("k", "in")),),
            bases=(basis,),
        )
    )


# --- drain cutoff boundary ------------------------------------------------


def test_drain_cutoff_at_or_before_current_slot_never_moves_backwards() -> None:
    plan = compile_network(
        two_path_loop(1, alpha=1.0 / math.sqrt(2.0), source_kind="coherent")
    )
    config = RunConfig(
        measurement_mode="mean",
        inputs={"src": {1: InputState.coherent(0.5)}},
    )

    # A closed boundary at slot 0 with cutoff 1 (the next slot) runs no new
    # slot: it only marks slot 1 as drained, so the next step uses vacuum.
    state = step_slot(plan, initialize(plan, config)).state
    assert state.slot == 0
    assert state.event_index == len(plan.events)
    assert state.slot_open is False
    assert state.drain_from is None

    result = drain(plan, state, 1)
    drained = result.state
    assert drained.slot == 0
    assert drained.event_index == len(plan.events)
    assert drained.slot_open is False
    assert drained.drain_from == 1
    assert result.events == ()
    assert result.records == ()
    assert result.slices == ()
    assert drained.logs == state.logs
    assert drained.readouts == state.readouts

    state = step_slot(plan, drained).state
    reference = run_expanded(
        plan,
        2,
        RunConfig(measurement_mode="mean", inputs={"src": {1: InputState.vacuum()}}),
    )
    for stage in OBSERVATION_STAGES:
        assert_slices_close(state.slices[(1, stage)], reference.slices[(1, stage)])

    # A cutoff strictly before the current closed slot is accepted too: no
    # slot is rewound or re-run, and drain_from points at the next unstarted
    # slot (2), leaving already completed history untouched.
    fresh = initialize(plan, config)
    fresh = step_slot(plan, fresh).state
    fresh = step_slot(plan, fresh).state
    assert fresh.slot == 1 and fresh.drain_from is None
    early = drain(plan, fresh, 1)
    assert early.state.slot == 1
    assert early.state.event_index == len(plan.events)
    assert early.state.slot_open is False
    assert early.state.drain_from == 2
    assert early.events == ()
    assert early.records == ()
    assert early.slices == ()
    assert early.state.logs == fresh.logs
    assert early.state.readouts == fresh.readouts
