"""P8.8 round2: 真实工程状态与绑定下覆盖 engineering_local.resolve_window_change_bindings、
retain_lab_checkpoints 与 build_feedback_run_variant 的校验和驱逐策略。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cvsim.lab.engineering_local import (
    LocalRefinementError,
    build_feedback_run_variant,
    estimate_lab_state_bytes,
    resolve_window_change_bindings,
    retain_lab_checkpoints,
)
from cvsim.lab.engineering_run import initialize_lab_engineering_state, prepare_engineering_run
from cvsim.tdm.errors import BudgetError

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _p7_run():
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])


def test_resolve_window_change_bindings_disambiguation_and_errors() -> None:
    win = [{"name": "full", "start_s": 0.0, "stop_s": 20e-9}]
    # 空绑定直接返回空
    assert resolve_window_change_bindings([], {}, win) == ([], {})

    # 非法窗口定义
    for bad_windows, code in (
        ([], "invalid_change"),
        (["bad"], "invalid_windows"),
        ([{"start_s": 0.0, "stop_s": 1e-9}], "invalid_windows"),
    ):
        with pytest.raises(LocalRefinementError) as exc:
            resolve_window_change_bindings([], {}, bad_windows)  # type: ignore[arg-type]
        assert exc.value.code == code

    bindings = [
        {
            "binding_id": "b1",
            "window_name": "full",
            "window_source_device": "int_a",
            "channel": "hd1",
            "physical_leaf": "pm1",
            "param": "theta",
        },
        {
            "binding_id": "b2",
            "window_name": "full",
            "window_source_device": "int_b",
            "channel": "hd2",
            "physical_leaf": "pm2",
            "param": "theta",
        },
    ]

    # 多来源未消歧 -> ambiguous_window_source
    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings(bindings, {}, win)
    assert exc.value.code == "ambiguous_window_source"

    # 按 binding_id 精确选择
    sel, updates = resolve_window_change_bindings(bindings, {"binding_id": "b1"}, win)
    assert [b["binding_id"] for b in sel] == ["b1"]
    assert "int_a" in updates and updates["int_a"]["full"]["stop_s"] == pytest.approx(20e-9)

    # 按 target + channel + source_device 精确选择
    sel2, _ = resolve_window_change_bindings(
        bindings,
        {"target": "pm2.theta", "channel": "hd2", "window_source_device": "int_b"},
        win,
    )
    assert [b["binding_id"] for b in sel2] == ["b2"]

    # 显式目标不匹配 -> unknown_control_target
    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings(bindings, {"target": "pm9.theta"}, win)
    assert exc.value.code == "unknown_control_target"

    # 未匹配任何已绑定控制窗（无显式目标） -> unsupported_feedback_combination
    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings(
            bindings, {}, [{"name": "other", "start_s": 0.0, "stop_s": 10e-9}]
        )
    assert exc.value.code == "unsupported_feedback_combination"


def test_retain_lab_checkpoints_policies_and_budget() -> None:
    run = _p7_run()
    s0 = initialize_lab_engineering_state(run)
    s1 = s0.copy()
    s2 = s0.copy()
    size = estimate_lab_state_bytes(s0)
    assert size > 1024

    # 非法 budget / policy
    with pytest.raises(LocalRefinementError):
        retain_lab_checkpoints({}, budget_bytes=True)  # type: ignore[arg-type]
    with pytest.raises(LocalRefinementError):
        retain_lab_checkpoints({}, budget_bytes=-1)
    with pytest.raises(LocalRefinementError):
        retain_lab_checkpoints({}, budget_bytes=100, policy="random")

    # 空输入
    empty_ret, empty_rep = retain_lab_checkpoints({}, budget_bytes=100)
    assert empty_ret == {}
    assert empty_rep["retained_slots"] == []

    ckpts = {0: s0, 1: s1, 2: s2}
    # 预算不够保存单个快照 -> BudgetError
    with pytest.raises(BudgetError):
        retain_lab_checkpoints(ckpts, budget_bytes=size - 1)

    # 仅够保存两个快照：latest 留 [1, 2]，earliest 留 [0, 1]，且不修改原字典
    two_budget = estimate_lab_state_bytes(s0) + estimate_lab_state_bytes(s1)
    ret_latest, rep_latest = retain_lab_checkpoints(ckpts, budget_bytes=two_budget, policy="latest")
    assert sorted(ret_latest) == [1, 2]
    assert rep_latest["evicted_slots"] == [0]

    ret_earliest, rep_earliest = retain_lab_checkpoints(
        ckpts, budget_bytes=two_budget, policy="earliest"
    )
    assert sorted(ret_earliest) == [0, 1]
    assert rep_earliest["evicted_slots"] == [2]
    assert sorted(ckpts) == [0, 1, 2]


def test_build_feedback_run_variant_basic_rejections() -> None:
    with pytest.raises(LocalRefinementError):
        build_feedback_run_variant("bad", None, {"kind": "window"})  # type: ignore[arg-type]

    run = _p7_run()
    with pytest.raises(LocalRefinementError) as exc:
        build_feedback_run_variant(run, run.prepared, {"kind": "no_such_variant"})
    assert exc.value.code == "unsupported_change_kind"
