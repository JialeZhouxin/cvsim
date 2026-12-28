"""P8.8 iter8 gap tests for component_models, project_io and engineering_runtime slot control."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.component_models import _internal_topology, _resolve_internal
from cvsim.tdm.engineering_runtime import (
    CausalityError,
    EngineeringRunPlan,
    EngineeringRunState,
    _apply_control_to_slot,
)
from cvsim.tdm.project_io import ProjectDesignError, _param_target_resolution


def test_component_models_resolve_internal_and_topology_matrix() -> None:
    def _defn(
        instances: list[dict[str, Any]],
        parameters: list[dict[str, Any]] = (),  # type: ignore[assignment]
        connections: list[dict[str, Any]] = (),  # type: ignore[assignment]
        ports: list[dict[str, Any]] = (),  # type: ignore[assignment]
    ) -> SimpleNamespace:
        return SimpleNamespace(
            instances=instances,
            parameters=parameters,
            connections=connections,
            ports=ports,
        )

    mzi_inst = [
        {"id": "bs1", "kind": "beamsplitter", "params": {"theta": 0.5}},
        {"id": "ph", "kind": "phase", "params": {"theta": 0.2}},
        {"id": "bs2", "kind": "beamsplitter", "params": {"theta": 0.5}},
    ]

    # Rejection reasons inside _resolve_internal.
    cases = [
        (_defn([{"id": "c", "kind": "component", "params": {}}]), {}, "topology_mismatch"),
        (_defn([{"id": "p", "kind": "phase", "params": "bad"}]), {}, "invalid_parameter"),
        (
            _defn([{"id": "p", "kind": "phase", "params": {"theta": {"$readout": "hd"}}}]),
            {},
            "dynamic_parameter",
        ),
        (
            _defn([{"id": "hd", "kind": "homodyne", "params": {}}]),
            {},
            "internal_requests",
        ),
        (_defn([{"id": "l", "kind": "loss", "params": {}}]), {}, "internal_loss"),
        (_defn(mzi_inst[:2]), {}, "topology_mismatch"),
        (
            _defn(
                mzi_inst,
                parameters=[{"name": "phi", "target": {"path": ["ph"], "field": "theta"}}],
            ),
            {},
            "unbound_parameters",
        ),
        (
            _defn(
                mzi_inst,
                parameters=[{"name": "phi", "target": {"path": ["ph"], "field": "theta"}}],
            ),
            {"phi": {"$readout": "hd"}},
            "dynamic_parameter",
        ),
        (
            _defn(
                mzi_inst,
                parameters=[{"name": "phi", "target": {"path": ["ph"], "field": "theta"}}],
            ),
            {"phi": "not-a-number"},
            "invalid_parameter",
        ),
        (
            _defn(
                mzi_inst,
                parameters=[{"name": "phi", "target": {"path": ["ph"], "field": "theta"}}],
            ),
            {"phi": float("nan")},
            "invalid_parameter",
        ),
        (
            _defn(
                mzi_inst,
                parameters=[{"name": "phi", "target": {"path": ["sub", "ph"], "field": "theta"}}],
            ),
            {"phi": 0.1},
            "unsupported_nested_binding",
        ),
        (
            _defn(
                [mzi_inst[0], {"id": "ph", "kind": "phase", "params": {"theta": True}}, mzi_inst[2]]
            ),
            {},
            "invalid_parameter",
        ),
        (
            _defn(
                [
                    mzi_inst[0],
                    {"id": "ph", "kind": "phase", "params": {"theta": float("inf")}},
                    mzi_inst[2],
                ]
            ),
            {},
            "invalid_parameter",
        ),
        (
            _defn([mzi_inst[0], {"id": "ph", "kind": "phase", "params": {}}, mzi_inst[2]]),
            {},
            "unbound_parameters",
        ),
    ]
    for defn, eff, expected in cases:
        _, _, reason = _resolve_internal(defn, eff)
        assert reason == expected

    # Topology rejections.
    leaf_params = {"bs1": {"theta": 0.5}, "ph": {"theta": 0.2}, "bs2": {"theta": 0.5}}
    assert _internal_topology(_defn(mzi_inst), leaf_params)[1] == "topology_mismatch"
    three_conns = [
        {"source": ["bs1", "out0"], "target": ["ph", "in"]},
        {"source": ["ph", "out"], "target": ["bs2", "in0"]},
        {"source": ["bs1", "out1"], "target": ["bs2", "in1"]},
    ]
    assert (
        _internal_topology(_defn(mzi_inst, connections=three_conns), leaf_params)[1]
        == "topology_mismatch"
    )
    bad_src_conns = [
        {"source": ["ghost", "out0"], "target": ["ph", "in"]},
        three_conns[1],
        three_conns[2],
    ]
    assert (
        _internal_topology(_defn(mzi_inst, connections=bad_src_conns), leaf_params)[1]
        == "topology_mismatch"
    )
    dup_dst_conns = [three_conns[0], three_conns[1], three_conns[1]]
    assert (
        _internal_topology(_defn(mzi_inst, connections=dup_dst_conns), leaf_params)[1]
        == "topology_mismatch"
    )
    classical_ports = [
        {"direction": "in", "signal": "classical", "endpoint": ["bs1", "in0"]},
        {"direction": "in", "signal": "optical", "endpoint": ["bs1", "in1"]},
        {"direction": "out", "signal": "optical", "endpoint": ["bs2", "out0"]},
        {"direction": "out", "signal": "optical", "endpoint": ["bs2", "out1"]},
    ]
    assert (
        _internal_topology(
            _defn(mzi_inst, connections=three_conns, ports=classical_ports), leaf_params
        )[1]
        == "internal_requests"
    )
    mixed_ports = [
        {"direction": "in", "signal": "optical", "endpoint": ["bs1", "in0"]},
        {"direction": "in", "signal": "optical", "endpoint": ["bs2", "in1"]},
        {"direction": "out", "signal": "optical", "endpoint": ["bs2", "out0"]},
        {"direction": "out", "signal": "optical", "endpoint": ["bs2", "out1"]},
    ]
    assert (
        _internal_topology(
            _defn(mzi_inst, connections=three_conns, ports=mixed_ports), leaf_params
        )[1]
        == "topology_mismatch"
    )


def test_project_io_param_target_resolution_matrix() -> None:
    inner_def = SimpleNamespace(
        instances=[{"id": "ph", "kind": "phase"}],
        parameter=lambda name: {"type": "real", "unit": "rad"} if name == "theta" else None,
    )
    instances = {
        "ph0": {"id": "ph0", "kind": "phase"},
        "comp": {
            "id": "comp",
            "kind": "component",
            "definition_id": "sub",
            "definition_version": 1,
        },
    }
    catalog = {"phase": {"params": {"theta": {"type": "real", "unit": "rad"}}}}

    t, u, lbl = _param_target_resolution(
        {"path": ["comp", "ph"], "field": "theta"}, "p", instances, {("sub", 1): inner_def}, catalog
    )
    assert (t, u, lbl) == (float, "rad", "comp.ph.theta")

    tc, uc, lblc = _param_target_resolution(
        {"path": ["comp"], "field": "theta"}, "p", instances, {("sub", 1): inner_def}, catalog
    )
    assert (tc, uc, lblc) == (float, "rad", "comp.theta")

    cases: list[tuple[dict[str, Any], dict[Any, Any], str]] = [
        ({"path": [], "field": "theta"}, {}, "invalid_field"),
        ({"path": ["ph0"], "field": ""}, {}, "invalid_field"),
        ({"path": ["missing"], "field": "theta"}, {}, "unknown_parameter_target"),
        ({"path": ["ph0", "sub"], "field": "theta"}, {}, "invalid_parameter_target"),
        ({"path": ["comp", "ph"], "field": "theta"}, {}, "unknown_definition"),
        ({"path": ["comp"], "field": "theta"}, {}, "unknown_definition"),
        ({"path": ["comp"], "field": "nope"}, {("sub", 1): inner_def}, "unknown_parameter_target"),
        ({"path": ["ph0"], "field": "nope"}, {}, "unknown_parameter_target"),
    ]
    for target, defs, code in cases:
        with pytest.raises(ProjectDesignError) as exc:
            _param_target_resolution(target, "p", instances, defs, catalog)
        assert exc.value.code == code


def test_engineering_runtime_apply_control_to_slot_dedupe_and_unsupported() -> None:
    vac = GaussianState.vacuum(1)
    period = 40e-9
    disp_plan = EngineeringRunPlan(
        slot_period_s=period,
        control_kind="displacement",
    )
    state = EngineeringRunState(pending_controls=[{"id": "c1", "effective_s": 10e-9, "value": 0.5}])
    with pytest.raises(CausalityError, match="not supported"):
        _apply_control_to_slot(disp_plan, state, 0, vac)

    # Duplicate whole-slot and partial-slot control ids are applied exactly once.
    phase_plan = EngineeringRunPlan(slot_period_s=period, control_kind="phase")
    dup_state = EngineeringRunState(
        pending_controls=[
            {"id": "whole-1", "effective_s": 0.0, "value": 0.25},
            {"id": "whole-1", "effective_s": 0.0, "value": 0.25},
            {"id": "part-1", "effective_s": 20e-9, "value": 0.5},
            {"id": "part-1", "effective_s": 20e-9, "value": 0.5},
        ]
    )
    out, effects = _apply_control_to_slot(phase_plan, dup_state, 0, vac)
    assert out.nmode == 1
    assert [e["control_id"] for e in effects] == ["whole-1", "part-1"]
    assert effects[0]["whole_slot"] is True
    assert effects[1]["whole_slot"] is False
    assert effects[1]["before_fraction"] == pytest.approx(0.5)
    assert effects[1]["after_fraction"] == pytest.approx(0.5)
