"""P8.8 round2: 真实工程夹具下覆盖 experiment_recompute.build_readout_overrides/
_build_clock_patch 与 engineering_local.validate_feedback_readout_overrides/
_validate_variant_readout_channel 的校验与字段映射路径。"""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_local import (
    LocalRefinementError,
    _validate_variant_readout_channel,
    build_feedback_run_variant,
    validate_feedback_readout_overrides,
)
from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_recompute import RecomputeError, build_readout_overrides
from cvsim.tdm.digitizer import AdcSpec
from cvsim.tdm.response import ResponsePlan
from cvsim.tdm.timebase import SampleClock

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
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


def _p8_two_channel_run():
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    doc["project"]["run_defaults"]["acquisition_slots"] = 4
    doc["engineering"]["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    ]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "full",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return prepare_engineering_run(doc, settings)


def test_build_readout_overrides_clock_and_adc_real_validation() -> None:
    run = _p7_run()

    # 未知通道 / 空 patch / 未知字段
    with pytest.raises(RecomputeError) as exc:
        build_readout_overrides(run, "no_such_channel", {"bandwidth_hz": 1e8})
    assert exc.value.code == "unknown_channel"

    with pytest.raises(RecomputeError) as exc:
        build_readout_overrides(run, "hd", {})
    assert exc.value.code == "invalid_change"

    with pytest.raises(RecomputeError) as exc:
        build_readout_overrides(run, "hd", {"bogus": 1})
    assert exc.value.code == "unsupported_readout_change"

    # 完整合法 clock 补丁（含 sample_rate_hz -> period_s 换算及 jitter/missing）
    overrides, summary = build_readout_overrides(
        run,
        "hd",
        {
            "clock": {
                "name": "clk_r2",
                "sample_rate_hz": 2e9,
                "origin_s": 1e-10,
                "drift": 0.0,
                "jitter": {"2": 1e-12},
                "missing": [1],
                "allow_reversal": False,
                "source": "synth",
                "version": "clock_v1",
            },
            "bandwidth_hz": 8e7,
            "reset_history": True,
        },
    )
    clk = overrides["hd"]["clock"]
    assert isinstance(clk, SampleClock)
    assert clk.name == "clk_r2"
    assert clk.period_s == pytest.approx(5e-10)
    assert clk.origin_s == pytest.approx(1e-10)
    assert clk.jitter == {2: 1e-12}
    assert clk.missing == (1,)
    assert clk.source == "synth"
    assert overrides["hd"]["reset_history"] is True
    assert summary["clock"]["new_period_s"] == pytest.approx(5e-10)
    assert summary["reset_history"] is True

    # clock 各类非法输入
    for bad_clock, expected_code in (
        ("not-a-map", "invalid_change"),
        ({"unknown_clk": 1}, "unsupported_readout_change"),
        ({"name": ""}, "invalid_change"),
        ({"source": ""}, "invalid_change"),
        ({"version": ""}, "invalid_change"),
        ({"jitter": []}, "invalid_change"),
        ({"jitter": {True: 1e-12}}, "invalid_change"),
        ({"jitter": {"bad": 1e-12}}, "invalid_change"),
        ({"jitter": {-1: 1e-12}}, "invalid_change"),
        ({"missing": "1"}, "invalid_change"),
        ({"allow_reversal": "yes"}, "invalid_change"),
        ({"period_s": -1.0}, "invalid_change"),
    ):
        with pytest.raises(RecomputeError) as exc:
            build_readout_overrides(run, "hd", {"clock": bad_clock})
        assert exc.value.code == expected_code

    # response_plan 非对象与合法对象
    with pytest.raises(RecomputeError) as exc:
        build_readout_overrides(run, "hd", {"response_plan": "bad"})
    assert exc.value.code == "unsupported_readout_change"

    rp = ResponsePlan(kind="single_pole", dt=5e-10, fc_hz=5e7, dc_gain=1.0, unit="V")
    ov_rp, sum_rp = build_readout_overrides(run, "hd", {"response_plan": rp})
    assert ov_rp["hd"]["response_plan"] is rp
    assert sum_rp["response_plan"]["fc_hz"] == pytest.approx(5e7)

    # AdcSpec / dict / None 及与 quantized 冲突组合
    spec = AdcSpec(bits=6, vmin=-2.0, vmax=2.0)
    ov_adc, _ = build_readout_overrides(run, "hd", {"adc": spec})
    assert ov_adc["hd"]["adc"]["bits"] == 6
    assert ov_adc["hd"]["quantized"] is True

    # adc=None 需同时显式 quantized=False（原通道为 quantized=True）
    with pytest.raises(RecomputeError) as exc:
        build_readout_overrides(run, "hd", {"adc": None})
    assert exc.value.code == "invalid_quantized_override"

    ov_none, _ = build_readout_overrides(run, "hd", {"adc": None, "quantized": False})
    assert ov_none["hd"]["adc"] is None
    assert ov_none["hd"]["quantized"] is False

    for bad_patch, expected_code in (
        ({"adc": spec, "quantized": False}, "invalid_quantized_override"),
        ({"adc": None, "quantized": True}, "invalid_quantized_override"),
        ({"adc": spec, "quantized": "yes"}, "invalid_quantized_override"),
        ({"adc": {"bits": 0, "vmin": -1.0, "vmax": 1.0}}, "invalid_adc_override"),
        ({"adc": 123}, "invalid_adc_override"),
        ({"quantized": "no"}, "invalid_quantized_override"),
        ({"reset_history": "yes"}, "invalid_change"),
    ):
        with pytest.raises(RecomputeError) as exc:
            build_readout_overrides(run, "hd", bad_patch)
        assert exc.value.code == expected_code


def test_validate_feedback_readout_overrides_real_runs() -> None:
    single = _p7_run()
    dual = _p8_two_channel_run()
    base_clk = single.channels["hd"].clock

    # response_plan 直接覆盖被拒
    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(single, "hd", {}, {"fields": ["response_plan"]})
    assert exc.value.code == "unsupported_readout_change"

    # 非 SampleClock 类型被拒
    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(single, "hd", {"hd": {"clock": "bad"}}, {"fields": []})
    assert exc.value.code == "invalid_clock_override"

    # 双通道覆盖 clock 被拒（全局 time_base 无法单通道持久化）
    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(
            dual, "hd1", {"hd1": {"clock": dual.channels["hd1"].clock}}, {"fields": ["clock"]}
        )
    assert exc.value.code == "unsupported_readout_change"
    assert exc.value.details.get("reason") == "per_channel_clock_not_persistable"

    # 单通道 drift != 0 / allow_reversal=True / 非 clock_v1 均被拒
    for bad_clk in (
        dataclasses.replace(base_clk, drift=1e-6),
        dataclasses.replace(base_clk, allow_reversal=True),
        dataclasses.replace(base_clk, version="clock_v99"),
    ):
        with pytest.raises(LocalRefinementError) as exc:
            validate_feedback_readout_overrides(
                single, "hd", {"hd": {"clock": bad_clk}}, {"fields": ["clock"]}
            )
        assert exc.value.code == "unsupported_readout_change"

    # quantized=False 未带 adc 被拒
    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(
            single, "hd", {"hd": {"quantized": False}}, {"fields": ["quantized"]}
        )
    assert exc.value.code == "unsupported_readout_change"

    # bandwidth_hz 在非零 drift 下被拒
    drifted_channels = dict(single.channels)
    drifted_channels["hd"] = dataclasses.replace(
        single.channels["hd"], clock=dataclasses.replace(base_clk, drift=1e-5)
    )
    drifted_run = dataclasses.replace(single, channels=drifted_channels)
    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(drifted_run, "hd", {}, {"fields": ["bandwidth_hz"]})
    assert exc.value.code == "unsupported_readout_change"

    # 信号图接收链存在 ADC 时不允许 adc=None 移除
    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(
            dual, "hd1", {"hd1": {"adc": None}}, {"fields": ["adc"]}
        )
    assert exc.value.code == "unsupported_readout_change"


def test_validate_variant_readout_channel_detects_field_drift() -> None:
    dual = _p8_two_channel_run()
    overrides, _ = build_readout_overrides(dual, "hd1", {"bandwidth_hz": 5e7})
    variant, _ = build_feedback_run_variant(
        dual,
        dual.prepared,
        {"kind": "readout", "channel": "hd1", "patch": {"bandwidth_hz": 5e7}},
    )
    # 正常派生配置通过逐字段校验
    _validate_variant_readout_channel(dual, "hd1", overrides, variant)

    # 缺失接收链
    missing_ch: dict[str, Any] = dict(variant.channels)
    missing_ch.pop("hd1")
    with pytest.raises(LocalRefinementError) as exc:
        _validate_variant_readout_channel(
            dual, "hd1", overrides, dataclasses.replace(variant, channels=missing_ch)
        )
    assert exc.value.code == "invalid_derived_config"

    # 人为扰动各个关键字段，校验器应精准指出偏移字段名
    ch = variant.channels["hd1"]
    bad_clk = dataclasses.replace(
        ch.clock,
        name="wrong_clk",
        period_s=ch.clock.period_s * 2.0,
        origin_s=ch.clock.origin_s + 1e-11,
        drift=1e-6,
        jitter={0: 1e-12},
        missing=(0,),
        allow_reversal=True,
        source="other",
        version="clock_v9",
    )
    assert ch.response_plan is not None
    bad_rp = dataclasses.replace(ch.response_plan, dc_gain=2.5, unit="A")
    bad_adc = copy.deepcopy(ch.adc)
    if isinstance(bad_adc, dict):
        bad_adc["bits"] = int(bad_adc["bits"]) + 1
    bad_channels = dict(variant.channels)
    bad_channels["hd1"] = dataclasses.replace(
        ch,
        clock=bad_clk,
        response_plan=bad_rp,
        adc=bad_adc,
        quantized=not ch.quantized,
    )
    with pytest.raises(LocalRefinementError) as exc:
        _validate_variant_readout_channel(
            dual, "hd1", overrides, dataclasses.replace(variant, channels=bad_channels)
        )
    assert exc.value.code == "invalid_derived_config"
    fields = set(exc.value.details["fields"])
    assert {
        "clock.name",
        "clock.period_s",
        "clock.origin_s",
        "clock.drift",
        "clock.jitter",
        "clock.missing",
        "clock.allow_reversal",
        "clock.source",
        "clock.version",
        "response_plan.dc_gain",
        "response_plan.unit",
        "quantized",
    }.issubset(fields)
