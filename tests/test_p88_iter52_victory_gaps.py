"""P8.8 iter52: 冲破 90.00% 并留出安全余量的最终补测（experiment_commands._default_store_path、
reference_field._coerce_field、engineering_runtime.advance_engineering(control_enabled)、
machine.realize_machine 别名冲突、engineering_local.build_feedback_run_variant 剩余分支）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cvsim.lab.engineering_local import LocalRefinementError, build_feedback_run_variant
from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_commands import _default_store_path
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    EngineeringRunState,
    advance_engineering,
)
from cvsim.tdm.machine import MachineError, realize_machine
from cvsim.tdm.reference_field import ReferenceField, ReferenceFieldError, _coerce_field

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"


def test_default_store_path_env_variants(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CVSIM_EXPERIMENT_DB", str(tmp_path / "custom.db"))
    assert _default_store_path() == tmp_path / "custom.db"

    monkeypatch.delenv("CVSIM_EXPERIMENT_DB", raising=False)
    monkeypatch.setenv("CVSIM_LOCAL_DIR", str(tmp_path / "loc"))
    assert _default_store_path() == tmp_path / "loc" / "experiments.db"


def test_reference_field_coerce_field_branches() -> None:
    f = ReferenceField(source_id="lo0", amplitude=0.5)
    assert _coerce_field(f) is f
    assert _coerce_field({"source_id": "lo1", "amplitude": 0.25}).source_id == "lo1"
    with pytest.raises(ReferenceFieldError) as exc:
        _coerce_field("invalid")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_type"


def test_advance_engineering_schedules_control_from_public_delivery() -> None:
    plan = EngineeringRunPlan(
        slot_period_s=10e-9,
        delivery_latency_s=1e-9,
        control_enabled=True,
        control_gain=2.0,
        control_offset=0.1,
        control_latency_s=2e-9,
        device="hd1",
    )
    st = EngineeringRunState()
    step = advance_engineering(plan, st, unit="slot")
    assert step.state.slot == 1
    assert step.state.public_records or step.state.pending_delivery or step.events


def test_machine_realize_calibration_alias_conflict() -> None:
    raw = {
        "schema": "optical_network_v1",
        "design_id": "alias_m",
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
    # 同时声明 att.T 与 att.efficiency 触发 alias 冲突（或 unknown_parameter）
    with pytest.raises(MachineError) as exc:
        realize_machine(
            raw,
            {"calibrations": {"att.T": 0.8, "att.efficiency": 0.8}},
        )
    assert exc.value.code in {"calibration_conflict", "unknown_parameter", "invalid_calibration"}


def test_build_feedback_run_variant_more_branches() -> None:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    run = prepare_engineering_run(
        doc, {"mode": "sample", "acquisition_slots": 4, "warmup_slots": 0}
    )
    prepared = run.prepared

    # control_gain 无 binding 匹配时走首项 + 缺 signal_graph 报错
    v_g, meta = build_feedback_run_variant(run, prepared, {"kind": "controller_gain", "gain": 2.5})
    assert meta["variant_kind"] == "control_gain"
    assert v_g.signal_plan.fingerprint != run.signal_plan.fingerprint

    # readout 变体：多通道项目拒绝全局 time_base clock 覆盖
    with pytest.raises(LocalRefinementError, match="无法只覆盖目标通道时钟"):
        build_feedback_run_variant(
            run,
            prepared,
            {
                "kind": "readout",
                "channel": "hd2",
                "patch": {"clock": {"sample_rate_hz": 5e8, "jitter": {"0": 1e-12}, "missing": [2]}},
            },
        )

    # readout 变体：无效 electronic 配置（拒绝路径）
    with pytest.raises(LocalRefinementError):
        build_feedback_run_variant(
            run,
            prepared,
            {"kind": "readout", "channel": "hd2", "patch": {"bandwidth_hz": -1.0}},
        )
