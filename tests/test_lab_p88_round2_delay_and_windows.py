"""P8.8 round2: 真实工程夹具下覆盖 experiment_recompute 的延迟字段归一化、
窗口范围校验与多源窗口归一化路径。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    _normalize_change,
    _normalize_delay_change,
    _normalize_report_windows,
    _normalize_validated_windows,
    _validate_window_ranges,
    _windows_channel_period,
    _windows_from_change,
)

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


def test_normalize_delay_change_equivalence_and_conflicts() -> None:
    # 无延迟字段原样返回
    raw_plain = {"kind": "control_delay", "target": "drv"}
    assert _normalize_delay_change(raw_plain) == raw_plain

    # 仅给总延迟 value -> computation_delay_s=0, driver_delay_s=value
    n_total = _normalize_delay_change({"kind": "control_delay", "value": 5e-9})
    assert n_total["computation_delay_s"] == pytest.approx(0.0)
    assert n_total["driver_delay_s"] == pytest.approx(5e-9)
    assert "value" not in n_total

    # total + computation_delay_s -> 自动推出 driver_delay_s
    n_comp = _normalize_delay_change(
        {"kind": "control_delay", "control_delay_s": 6e-9, "computation_delay_s": 2e-9}
    )
    assert n_comp["driver_delay_s"] == pytest.approx(4e-9)
    assert n_comp["computation_delay_s"] == pytest.approx(2e-9)

    # total + driver_delay_s -> 自动推出 computation_delay_s
    n_drv = _normalize_delay_change({"kind": "control_delay", "value": 7e-9, "delay_s": 3e-9})
    assert n_drv["computation_delay_s"] == pytest.approx(4e-9)
    assert n_drv["driver_delay_s"] == pytest.approx(3e-9)

    # 三者一致 -> 正常归一
    n_all = _normalize_delay_change(
        {
            "kind": "control_delay",
            "control_delay_s": 5e-9,
            "computation_delay_s": 2e-9,
            "driver_delay_s": 3e-9,
        }
    )
    assert n_all["computation_delay_s"] == pytest.approx(2e-9)
    assert n_all["driver_delay_s"] == pytest.approx(3e-9)

    # 负数与各类冲突均拒绝
    for bad, code in (
        ({"driver_delay_s": -1e-9}, "invalid_change"),
        ({"driver_delay_s": 1e-9, "delay_s": 2e-9}, "conflicting_change_fields"),
        ({"value": 1e-9, "control_delay_s": 2e-9}, "conflicting_change_fields"),
        (
            {"value": 5e-9, "computation_delay_s": 2e-9, "driver_delay_s": 2e-9},
            "conflicting_change_fields",
        ),
        ({"value": 1e-9, "computation_delay_s": 2e-9}, "conflicting_change_fields"),
        ({"value": 1e-9, "driver_delay_s": 2e-9}, "conflicting_change_fields"),
    ):
        with pytest.raises(RecomputeError) as exc:
            _normalize_delay_change(bad)
        assert exc.value.code == code


def test_normalize_change_aliases_and_errors() -> None:
    with pytest.raises(RecomputeError) as exc:
        _normalize_change("not-a-map")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_change"

    with pytest.raises(RecomputeError) as exc:
        _normalize_change({})
    assert exc.value.code == "unsupported_change_kind"

    with pytest.raises(RecomputeError) as exc:
        _normalize_change({"kind": "readout", "type": "window"})
    assert exc.value.code == "conflicting_change_kind"

    kind, norm = _normalize_change({"category": "readout", "channel": "hd", "patch": {}})
    assert kind == "readout"
    assert norm["kind"] == "readout"
    assert norm["operation"]


def test_windows_parsing_range_and_report_normalization() -> None:
    run = _p7_run()
    assert _windows_channel_period(run, "hd", 10e-9) == pytest.approx(PERIOD)
    assert _windows_channel_period(run, "missing", 10e-9) == pytest.approx(10e-9)

    assert _windows_from_change({}) is None
    assert _windows_from_change({"window": {"name": "w1", "start_s": 0.0, "stop_s": 5e-9}}) == [
        {"name": "w1", "start_s": 0.0, "stop_s": 5e-9}
    ]
    named = _windows_from_change({"window_name": "w2", "stop_s": 8e-9})
    assert named == [{"name": "w2", "start_s": 0.0, "stop_s": 8e-9, "integration": "rectangular"}]

    for bad, code in (
        ({"windows": "bad"}, "invalid_change"),
        ({"windows": ["bad"]}, "invalid_window"),
        ({"windows": [{"start_s": 0.0, "stop_s": 1e-9}]}, "invalid_window"),
        ({"window": {"start_s": 0.0, "stop_s": 1e-9}}, "invalid_window"),
    ):
        with pytest.raises(RecomputeError) as exc:
            _windows_from_change(bad)
        assert exc.value.code == code

    with pytest.raises(RecomputeError) as exc:
        _validate_window_ranges(
            [{"name": "too_late", "start_s": 0.0, "stop_s": PERIOD + 1e-9}],
            period_s=PERIOD,
            channel_id="hd",
        )
    assert exc.value.code == "invalid_window"
    assert exc.value.details["reason"] == "window_out_of_slot"

    with pytest.raises(RecomputeError):
        _normalize_validated_windows(
            [{"name": "bad", "start_s": 10e-9, "stop_s": 5e-9}],
            PERIOD,
            channel_id="hd",
        )

    ok_win = _normalize_validated_windows(
        [{"name": "ok", "start_s": 0.0, "stop_s": 20e-9}],
        PERIOD,
        channel_id="hd",
    )
    assert ok_win[0]["name"] == "ok"

    # legacy fallback_windows 去重与归一化
    rep_wins = _normalize_report_windows(
        run,
        "hd",
        period_s=PERIOD,
        fallback_windows=[
            {"name": "dup", "start_s": 0.0, "stop_s": 20e-9},
            {"name": "dup", "start_s": 0.0, "stop_s": 10e-9},
            "skip-me",  # type: ignore[list-item]
            {"name": "tail", "start_s": 20e-9, "stop_s": 40e-9},
        ],
    )
    assert [w["name"] for w in rep_wins] == ["dup", "tail"]
    assert rep_wins[0]["stop_s"] == pytest.approx(20e-9)
