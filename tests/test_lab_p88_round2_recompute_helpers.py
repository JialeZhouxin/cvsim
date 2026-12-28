"""P8.8 round2: 覆盖 experiment_recompute 的相位差异比较、控制发放槽计算、
恢复值/行核对与 _first_control_difference / _collect_control_instructions 等纯判断逻辑。"""

from __future__ import annotations

import math

import pytest

from cvsim.lab.experiment_recompute import (
    _collect_control_instructions,
    _control_issue_slot,
    _first_phase_difference,
    _json_safe,
    _phase_record,
    _recovery_rows_match,
    _recovery_values_match,
)


def test_recovery_values_and_rows_match() -> None:
    # bool 与 int 严格区分
    assert _recovery_values_match(True, True) is True
    assert _recovery_values_match(True, 1) is False
    assert _recovery_values_match(1, True) is False
    assert _recovery_values_match(3, 3) is True
    assert _recovery_values_match(3, 4) is False
    assert _recovery_values_match(1.0, 1.0 + 1e-13) is True
    assert _recovery_values_match(1.0, 1.0 + 1e-6) is False
    assert _recovery_values_match({"a": [1.0, 2]}, {"a": (1.0, 2)}) is True
    assert _recovery_values_match({"a": 1}, {"a": 1, "b": 2}) is False
    assert _recovery_values_match([1, 2], [1]) is False
    assert _recovery_values_match("x", "x") is True
    assert _recovery_values_match("x", "y") is False

    # _recovery_rows_match：长度、kind/setting、moment 浮点容差与非 moment 精确匹配
    assert _recovery_rows_match([], [("record", "s0", {})]) is False
    assert _recovery_rows_match([("record", "s0", {})], [("window", "s0", {})]) is False
    assert (
        _recovery_rows_match(
            [("moment", "s0", {"mean": 0.5})],
            [("moment", "s0", {"mean": 0.5 + 1e-13})],
        )
        is True
    )
    assert (
        _recovery_rows_match(
            [("moment", "s0", {"mean": 0.5})],
            [("moment", "s0", {"mean": 0.6})],
        )
        is False
    )
    assert (
        _recovery_rows_match(
            [("record", "s0", {"v": 0.5})],
            [("record", "s0", {"v": 0.5 + 1e-13})],
        )
        is False
    )
    assert (
        _recovery_rows_match(
            [("record", "s0", {"v": 0.5})],
            [("record", "s0", {"v": 0.5})],
        )
        is True
    )

    # _json_safe 处理 tuple、complex、numpy 标量与普通 dict
    import numpy as np

    safe = _json_safe({"t": (1, 2.5), "c": 1.5 - 2.0j, "s": np.float64(3.25)})
    assert safe["t"] == [1, 2.5]
    assert safe["c"] == {"re": 1.5, "im": -2.0}
    assert safe["s"] == pytest.approx(3.25)
    assert isinstance(safe["s"], float)


def test_phase_record_and_first_phase_difference() -> None:
    assert _phase_record(None) is None
    rec = _phase_record(
        {
            "slot": 2,
            "phase_increments": {"pm1.theta": 0.25},
            "lo_phases": {"hd1.phi": 0.0},
            "applied_control_ids": ["c1"],
            "overridden_control_ids": [],
        }
    )
    assert rec is not None
    assert rec["slot"] == 2
    assert rec["phase_increments"]["pm1.theta"] == pytest.approx(0.25)

    same_old = {"0": {"phase_increments": {"pm1.theta": 0.1}}}
    same_new = {"0": {"phase_increments": {"pm1.theta": 0.1 + 1e-14}}}
    assert _first_phase_difference(same_new, same_old) is None

    old = {
        "0": {"phase_increments": {"pm1.theta": 0.1}},
        "2": {"phase_increments": {"pm1.theta": 0.2, "pm2.theta": 0.0}},
    }
    new = {
        "0": {"phase_increments": {"pm1.theta": 0.1}},
        "2": {"phase_increments": {"pm1.theta": 0.45, "pm2.theta": 0.0}},
    }
    diff = _first_phase_difference(new, old)
    assert diff is not None
    assert diff["slot"] == 2
    assert diff["target"] == "pm1.theta"
    assert diff["difference"] == pytest.approx(0.25)
    assert set(diff["by_target"]) == {"pm1.theta"}


def test_control_issue_slot_and_collect_instructions() -> None:
    period = 40e-9
    assert _control_issue_slot({"issuance_slot": 3}, period) == 3
    assert _control_issue_slot({"issuance_slot": 4.0}, period) == 4
    assert _control_issue_slot({"issuance_slot": True, "available_s": 80e-9}, period) == 2
    assert _control_issue_slot({"available_s": 41e-9}, period) == 2
    assert _control_issue_slot({"available_s": 80e-9}, period) == 2
    assert _control_issue_slot({"available_s": math.nan}, period) is None
    assert _control_issue_slot({}, period) is None

    collected = _collect_control_instructions(
        [
            {
                "kind": "window_control_scheduled",
                "binding_id": "b1",
                "source_channel": "hd1",
                "source_slot": 0,
                "window_name": "full",
                "window_source_device": "integ",
                "issuance_slot": 1,
                "target": "pm1.theta",
                "value": 0.2,
                "control_id": "c1",
            },
            {
                "kind": "window_control_applied",
                "binding_id": "b1",
                "source_channel": "hd1",
                "source_slot": 0,
                "window_name": "full",
                "window_source_device": "integ",
                "issuance_slot": 1,
                "target": "pm1.theta",
                "value": 0.2,
                "control_id": "c1",
            },
            {
                "kind": "window_control_scheduled",
                "binding_id": "b1",
                "source_channel": "hd1",
                "source_slot": 1,
                "window_name": "full",
                "window_source_device": "integ",
                "available_s": 80e-9,
                "target": "pm1.theta",
                "value": 0.5,
                "control_id": "c2",
            },
            {
                "kind": "window_control_overridden",
                "binding_id": "b1",
                "source_channel": "hd1",
                "source_slot": 1,
                "window_name": "full",
                "window_source_device": "integ",
                "control_id": "c2",
            },
            {
                "kind": "window_control_scheduled",
                "binding_id": "b1",
                "source_channel": "hd1",
                "source_slot": 2,
                "window_name": "full",
                "window_source_device": "integ",
                "available_s": 120e-9,
                "target": "pm1.theta",
                "value": 0.7,
                "control_id": "c3",
            },
            "skip-non-mapping",
        ],
        period_s=period,
    )
    # c1 合并为已应用；c2 被覆盖排除；c3 保留为未应用
    assert len(collected) == 2
    by_slot = {rec["source_slot"]: rec for rec in collected.values()}
    assert by_slot[0]["applied"] is True
    assert 1 not in by_slot
    assert by_slot[2]["applied"] is False
