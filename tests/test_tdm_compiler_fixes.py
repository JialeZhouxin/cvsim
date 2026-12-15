"""Regression tests for TDM compiler routing, frozen containers and cut positions."""

from __future__ import annotations

import math

import numpy as np
import pytest
from tdm_helpers import assert_slices_close, two_path_loop, wire

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import NetworkError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import (
    EventKey,
    InputState,
    Instance,
    Network,
    ReadoutRef,
    beamsplitter,
    coherent_source,
    discard,
    displacement,
    homodyne,
    keep,
    squeezed_source,
    vacuum_source,
    validate_network,
)
from cvsim.tdm.runtime import initialize, step_slot

ATOL = 1e-12


def _run_runtime(plan, config, slots):
    state = initialize(plan, config)
    for _ in range(slots):
        state = step_slot(plan, state).state
    return state


def _beamsplitter_network(bs_instance: Instance) -> Network:
    instances = (
        coherent_source("s0", 0.4 - 0.2j),
        squeezed_source("s1", 0.35, 0.25),
        bs_instance,
        keep("k0"),
        keep("k1"),
    )
    connections = (
        wire(("s0", "out"), ("bs", "in0")),
        wire(("s1", "out"), ("bs", "in1")),
        wire(("bs", "out0"), ("k0", "in")),
        wire(("bs", "out1"), ("k1", "in")),
    )
    return Network(instances=instances, connections=connections)


def _reorder_ports(instance: Instance, names: tuple[str, ...]) -> Instance:
    by_name = {port.name: port for port in instance.ports}
    return Instance(
        id=instance.id,
        kind=instance.kind,
        ports=tuple(by_name[name] for name in names),
        params=dict(instance.params),
    )


@pytest.mark.parametrize(
    "port_order",
    [
        pytest.param(("in1", "in0", "out0", "out1"), id="inputs-swapped"),
        pytest.param(("in0", "in1", "out1", "out0"), id="outputs-swapped"),
        pytest.param(("in1", "in0", "out1", "out0"), id="both-swapped"),
    ],
)
def test_beamsplitter_port_order_does_not_change_routing(
    port_order: tuple[str, ...],
) -> None:
    theta, phi = 0.6, 0.2
    canonical_instance = beamsplitter("bs", theta, phi)
    reordered_instance = _reorder_ports(canonical_instance, port_order)
    assert tuple(port.name for port in reordered_instance.ports) == port_order

    canonical_plan = compile_network(_beamsplitter_network(canonical_instance))
    plan = compile_network(_beamsplitter_network(reordered_instance))
    event = plan.event("bs")

    assert [(p.port, p.source_instance, p.source_port) for p in event.inputs] == [
        ("in0", "s0", "out"),
        ("in1", "s1", "out"),
    ]
    assert event.output_ports == ("out0", "out1")
    assert event.primary_port == "out0"
    assert plan.order == canonical_plan.order
    assert plan.version == canonical_plan.version

    config = RunConfig(measurement_mode="mean")
    horizon = 2
    canonical_expanded = run_expanded(canonical_plan, horizon, config)
    expanded = run_expanded(plan, horizon, config)
    canonical_runtime = _run_runtime(canonical_plan, config, horizon)
    runtime = _run_runtime(plan, config, horizon)

    for slot in range(horizon):
        for port in ("out0", "out1"):
            key = EventKey("bs", port, slot, "beamsplitter")
            np.testing.assert_allclose(
                expanded.slice(slot, "slot_end").mean(key),
                canonical_expanded.slice(slot, "slot_end").mean(key),
                atol=ATOL,
                rtol=0,
            )
            np.testing.assert_allclose(
                runtime.slices[(slot, "slot_end")].mean(key),
                canonical_runtime.slices[(slot, "slot_end")].mean(key),
                atol=ATOL,
                rtol=0,
            )


def test_instance_params_are_snapshotted_and_read_only() -> None:
    template = beamsplitter("bs", 0.6, 0.2)
    params = {"theta": 0.6, "phi": 0.2}
    dependencies = [("in0", "out0")]
    instance = Instance(
        id="bs",
        kind="beamsplitter",
        ports=template.ports,
        params=params,
        direct_dependencies=dependencies,  # type: ignore[arg-type]
    )

    params["theta"] = 9.0
    dependencies.append(("in1", "out1"))

    assert instance.params == {"theta": 0.6, "phi": 0.2}
    assert instance.direct_dependencies == (("in0", "out0"),)
    with pytest.raises(TypeError):
        instance.params["theta"] = 1.0  # type: ignore[index]

    plan = compile_network(_beamsplitter_network(instance))
    assert plan.event("bs").params == {"theta": 0.6, "phi": 0.2}
    with pytest.raises(TypeError):
        plan.event("bs").params["theta"] = 1.0  # type: ignore[index]


def test_non_mapping_instance_params_are_left_for_validation() -> None:
    template = beamsplitter("bad", 0.0)
    instance = Instance(
        id="bad",
        kind="beamsplitter",
        ports=template.ports,
        params=["not-a-mapping"],  # type: ignore[arg-type]
    )

    assert instance.params == ["not-a-mapping"]
    with pytest.raises(NetworkError) as exc:
        validate_network(Network(instances=(instance,), connections=()))
    assert exc.value.reason == "invalid_params"


def test_plan_mappings_are_read_only_and_network_snapshots_inputs() -> None:
    template = _beamsplitter_network(beamsplitter("bs", 0.6, 0.2))
    instances = list(template.instances)
    connections = list(template.connections)
    plan = compile_network(Network(instances=instances, connections=connections))
    saved_instances = plan.network.instances
    saved_connections = plan.network.connections

    instances.clear()
    connections.clear()

    assert plan.network.instances == saved_instances
    assert plan.network.connections == saved_connections
    assert plan.event("bs").params == {"theta": 0.6, "phi": 0.2}
    with pytest.raises(TypeError):
        plan.event("bs").params["theta"] = 1.0  # type: ignore[index]

    loop_plan = compile_network(two_path_loop(1))
    assert loop_plan.delays == {"dly": 1}
    assert loop_plan.source_defaults["src"].kind == "coherent"
    with pytest.raises(TypeError):
        loop_plan.delays["dly"] = 2  # type: ignore[index]
    with pytest.raises(TypeError):
        loop_plan.source_defaults["src"] = InputState.vacuum()  # type: ignore[index]


def _zero_delay_gate_feedforward_network() -> Network:
    instances = (
        coherent_source("sy", 0.4 / math.sqrt(2.0)),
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
        vacuum_source("sx"),
        beamsplitter("bs", -math.pi / 4, 0.0),
        homodyne("hd", 0.0),
        discard("disc"),
    )
    connections = (
        wire(("sy", "out"), ("hy", "in")),
        wire(("sv", "out"), ("disp", "in")),
        wire(("disp", "out"), ("bs", "in0")),
        wire(("sx", "out"), ("bs", "in1")),
        wire(("bs", "out0"), ("hd", "in")),
        wire(("bs", "out1"), ("disc", "in")),
    )
    return Network(
        instances=instances,
        connections=connections,
        name="zero_delay_gate_feedforward",
    )


def test_zero_delay_feedforward_to_gate_keeps_positional_cut_semantics() -> None:
    plan = compile_network(_zero_delay_gate_feedforward_network())

    order = plan.order
    hy_pos = order.index("hy")
    assert hy_pos < order.index("disp") < order.index("bs")
    assert plan.pre_measure_pos == hy_pos == plan.event("hy").index
    assert plan.post_measure_pos == len(plan.events)
    assert plan.pre_measure_pos < plan.event("bs").index
    assert plan.post_measure_pos > plan.event("bs").index

    config = RunConfig(measurement_mode="mean")
    expanded = run_expanded(plan, 1, config)
    runtime = _run_runtime(plan, config, 1)
    for stage in ("pre_measure", "post_measure", "slot_end"):
        assert_slices_close(expanded.slice(0, stage), runtime.slices[(0, stage)])
    assert set(expanded.readouts) == set(runtime.readouts)
    for key, value in expanded.readouts.items():
        assert runtime.readouts[key] == pytest.approx(value, abs=ATOL, rel=0)

    hy_key = plan.readout_key(0, "hy")
    hd_key = plan.readout_key(0, "hd")
    assert runtime.readouts[hy_key] == pytest.approx(0.4, abs=ATOL, rel=0)
    assert runtime.readouts[hd_key] == pytest.approx(0.2, abs=ATOL, rel=0)

    out0 = EventKey("bs", "out0", 0, "beamsplitter")
    out1 = EventKey("bs", "out1", 0, "beamsplitter")
    for slices in (expanded.slices, runtime.slices):
        # ``outputs`` keeps every produced key; hd/discard have already
        # consumed the modes by the post_measure and slot_end cuts.
        pre = slices[(0, "pre_measure")]
        post = slices[(0, "post_measure")]
        end = slices[(0, "slot_end")]
        assert out0 not in pre.modes and out1 not in pre.modes
        assert out0 not in pre.outputs and out1 not in pre.outputs
        assert hy_key not in pre.readouts
        assert out0 in post.outputs and out1 in post.outputs
        assert out0 in end.outputs and out1 in end.outputs
        assert hy_key in post.readouts
