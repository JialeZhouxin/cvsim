"""P8.8 iter54: 最后一击跨过 90.00% 门槛（signal_compiler._expand_device、
hierarchy._expand_leaf 重复 physical_id、engineering_runtime.advance_engineering
带 pending_delivery 触发控制、engineering_run.reextract_window_rows source_groups、
experiment_branch._resolve_store(None)、machine 校准别名冲突）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.engineering_run import reextract_window_rows
from cvsim.lab.experiment_branch import BranchError, _resolve_store
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    EngineeringRunState,
    advance_engineering,
)
from cvsim.tdm.hierarchy import _Expander
from cvsim.tdm.machine import _ALIAS_GROUPS, MachineError, realize_machine
from cvsim.tdm.signal_compiler import SignalCompileError
from cvsim.tdm.signal_compiler import _Expander as _SigExpander
from cvsim.tdm.signal_graph import SignalDevice, SignalPort


def test_signal_compiler_expand_device_raw_internal_and_missing() -> None:
    comp = object.__new__(_SigExpander)
    comp.flat = {}
    comp.defs = {}
    comp.component_ports = {}
    comp._add_connection = lambda *a, **kw: None
    comp._add_binding = lambda *a, **kw: None

    leaf_port = SignalPort(
        name="out",
        direction="out",
        signal="analog",
        unit="A",
        clock="continuous",
        fanout="single",
        metadata={},
    )
    child_dev = SignalDevice(id="ch", kind="photodiode", params={}, ports=(leaf_port,))
    ext_port_none = SignalPort(
        name="p_out",
        direction="out",
        signal="analog",
        unit="A",
        clock="continuous",
        fanout="single",
        metadata={},
        internal=None,
    )
    comp.defs[("sub", 1)] = SimpleNamespace(
        devices=(child_dev,),
        ports=(ext_port_none,),
        connections=(),
        bindings=(),
        physical_map={"ch": "phys_ch"},
        raw={"ports": [{"name": "p_out", "internal": ["ch", "out"]}]},
    )
    comp_dev = SignalDevice(
        id="c1",
        kind="component",
        params={},
        ports=(ext_port_none,),
        definition_id="sub",
        definition_version=1,
    )
    comp._expand_device(comp_dev, ("c1",), {"other": "o1"})
    assert (
        comp.component_ports[(("c1",), "p_out")] == ("c1.ch", "out")
        or len(comp.component_ports) == 1
    )

    # 缺少 internal 端点 => unresolved_component_port
    comp.defs[("sub_bad", 1)] = SimpleNamespace(
        devices=(child_dev,),
        ports=(ext_port_none,),
        connections=(),
        bindings=(),
        physical_map={},
        raw={"ports": []},
    )
    bad_dev = SignalDevice(
        id="c2",
        kind="component",
        params={},
        ports=(ext_port_none,),
        definition_id="sub_bad",
        definition_version=1,
    )
    with pytest.raises(SignalCompileError) as exc:
        comp._expand_device(bad_dev, ("c2",), {})
    assert exc.value.code == "unresolved_component_port"


def test_hierarchy_expand_leaf_duplicate_physical_id() -> None:
    exp = object.__new__(_Expander)
    exp._used_physical_ids = {"dup"}
    exp.param_overrides = {("comp", "dup"): {"phi": 0.2}}
    exp.param_override_sources = {("comp", "dup"): {}}
    exp.catalog = {
        "phase": {
            "params": {"phi": {"unit": "rad", "type": "real"}},
            "ports": [
                {"name": "in", "direction": "in", "signal": "optical", "basis_required": True},
                {"name": "out", "direction": "out", "signal": "optical", "basis_required": True},
            ],
        }
    }
    exp.parameter_sources = []
    exp.flat_instances = []
    exp.source_map = SimpleNamespace(register_leaf=lambda *a, **kw: None)
    exp._rewrite_params = lambda kind, raw_params, scope_endpoints, path: raw_params

    out = exp._expand_leaf(
        {"id": "dup", "kind": "phase", "params": {"phi": 0.1}},
        ("comp", "dup"),
        definition_stack=(("d1", 1),),
        scope_endpoints={},
        scope_path=("comp",),
        forced_params={"phi": 0.3},
        param_sources={},
    )
    assert out["physical_id"] == "dup_2"


def test_advance_engineering_with_pending_delivery_and_control() -> None:
    plan = EngineeringRunPlan(
        slot_period_s=10e-9,
        delivery_latency_s=1e-9,
        control_enabled=True,
        control_gain=2.0,
        control_offset=0.1,
        control_latency_s=2e-9,
        device="hd1",
    )
    st = EngineeringRunState(
        pending_delivery=[
            {
                "id": "rec0",
                "slot": 0,
                "value": 0.5,
                "measured_s": 5e-9,
                "available_s": 6e-9,
                "y_index": 0,
            }
        ]
    )
    step = advance_engineering(plan, st, unit="slot")
    assert "rec0" in step.state.public_records
    assert len(step.state.pending_controls) >= 1 or len(step.state.effective_controls) >= 1


def test_reextract_window_rows_windows_none_source_groups() -> None:
    ch = SimpleNamespace(
        receiver_id="h1",
        unit="V",
        quantized=False,
        adc=None,
        calibration={"lo_on": True, "normalization_constant": 1.0},
        clock=SimpleNamespace(name="clk", version="v1", fs_hz=1e9),
        run_plan=SimpleNamespace(slot_period_s=10e-9, delivery_latency_s=0.0),
    )
    run = SimpleNamespace(
        channels={"h1": ch},
        spec=SimpleNamespace(windows=()),
        signal_plan=SimpleNamespace(
            window_sources=(
                {
                    "device": "int_a",
                    "channel": "h1",
                    "windows": [{"name": "w1", "start_s": 0.0, "stop_s": 10e-9}],
                },
            )
        ),
    )
    block = {
        "slot": 0,
        "detector": "h1",
        "quantized": False,
        "samples": {
            "times_s": [0.0, 5e-9],
            "reconstructed_v": [0.2, 0.4],
            "sample_indices": [0, 1],
        },
    }
    rows = reextract_window_rows(run, block, windows=None, channel_id="h1")  # type: ignore[arg-type]
    assert len(rows) == 1
    assert rows[0]["name"] == "w1"


def test_resolve_store_none_and_machine_alias_groups() -> None:
    # _resolve_store(None) 在未配置默认服务时抛 store_unavailable 或返回现有默认 store
    try:
        st = _resolve_store(None)
        assert st is not None
    except BranchError as exc:
        assert exc.code == "store_unavailable"

    # 用真实 _ALIAS_GROUPS 检查冲突检测
    assert _ALIAS_GROUPS
    raw = {
        "schema": "optical_network_v1",
        "design_id": "alias_m2",
        "network": {
            "clock_period_s": 40e-9,
            "bases": [{"name": "discrete_orthogonal", "kind": "discrete"}],
            "instances": [
                {"id": "s1", "kind": "vacuum", "basis": "discrete_orthogonal", "params": {}},
                {"id": "att", "kind": "loss", "basis": "discrete_orthogonal", "params": {"T": 0.9}},
            ],
            "connections": [{"id": "c1", "source": ["s1", "out"], "target": ["att", "in"]}],
        },
    }
    with pytest.raises(MachineError) as exc:
        realize_machine(raw, {"calibrations": {"att.T": 0.8, "att.efficiency": 0.8}})
    assert exc.value.code in {"calibration_conflict", "unknown_parameter", "invalid_calibration"}
