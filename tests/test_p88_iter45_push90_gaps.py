"""P8.8 iter45: 覆盖 engineering_local._apply_channel_overrides 后半段、
reference_field.propagate_reference 各类器件传播与异常分支、
以及 engineering_run.deliver_due_window_events 入口与分发分支。"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from cvsim.lab.engineering_local import LocalRefinementError, _apply_channel_overrides
from cvsim.lab.engineering_run import EngineeringLabError, deliver_due_window_events
from cvsim.tdm.digitizer import AdcSpec
from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference
from cvsim.tdm.response import ResponsePlan
from cvsim.tdm.timebase import SampleClock


def test_apply_channel_overrides_second_half() -> None:
    clk = SampleClock(period_s=1e-9, name="c", version="v1")
    resp = ResponsePlan(kind="identity", dt=1e-9, dc_gain=1.0, unit="V")
    ch = SimpleNamespace(
        clock=clk,
        response_plan=resp,
        response_model={"content_hash": "h0"},
        quantized=False,
        adc=None,
        points_per_slot=10,
        run_plan=SimpleNamespace(slot_period_s=10e-9),
    )
    run = SimpleNamespace(primary="ch0", channels={"ch0": ch})

    for bad, code in (
        ({"ch0": {"adc": None, "quantized": True}}, "invalid_quantized_override"),
        ({"ch0": {"adc": {"bits": 0}}}, "invalid_adc_override"),
        ({"ch0": {"adc": "bad"}}, "invalid_adc_override"),
        ({"ch0": {"quantized": True}}, "invalid_quantized_override"),
        ({"ch0": {"response_plan": resp, "response_model": {}}}, "conflicting_response_override"),
        ({"ch0": {"response_model": "bad"}}, "invalid_response_model"),
        ({"ch0": {"points_per_slot": 0}}, "invalid_points_per_slot"),
        ({"ch0": {"points_per_slot": True}}, "invalid_points_per_slot"),
    ):
        with pytest.raises(LocalRefinementError) as exc:
            _apply_channel_overrides(run, bad, start_slot=0, stop_slot=2)  # type: ignore[arg-type]
        assert exc.value.code == code

    # 成功分支：使用真实 PreparedEngineeringRun 走通 dataclass replace()
    import json
    from pathlib import Path

    from cvsim.lab.engineering_run import prepare_engineering_run

    doc = json.loads(
        (Path(__file__).resolve().parent / "fixtures" / "p8" / "two_branch_v2.json").read_text(
            encoding="utf-8"
        )
    )
    real_run = prepare_engineering_run(
        doc, {"mode": "sample", "acquisition_slots": 2, "warmup_slots": 0}
    )
    cid = real_run.primary
    spec = AdcSpec(bits=8, vmin=-1.0, vmax=1.0, encoding="synthetic_equal_width")
    out_run, meta = _apply_channel_overrides(
        real_run,
        {
            cid: {
                "adc": spec,
                "reset_history": True,
                "response_model": {"kind": "custom"},
                "points_per_slot": 5,
            }
        },
        start_slot=0,
        stop_slot=2,
    )
    assert meta["reset_channels"] == [cid]
    assert "filter_history_reset" in meta["diagnostics"]
    assert out_run.channels[cid].quantized is True
    assert out_run.channels[cid].points_per_slot == 5

    # adc=None 关闭量化
    out_off, _ = _apply_channel_overrides(out_run, {cid: {"adc": None}}, start_slot=0, stop_slot=2)
    assert out_off.channels[cid].quantized is False
    assert out_off.channels[cid].adc is None


def test_propagate_reference_devices_and_errors() -> None:
    # 完整 lo_source -> phase(pol=-1) -> loss(T=0.5, pol=-1) -> beamsplitter(pol=-1) -> mixer
    plan = {
        "devices": [
            {
                "id": "lo",
                "kind": "lo_source",
                "params": {"power_w": 1.0, "phase": 0.0, "wavelength_m": 1550e-9},
            },
            {"id": "ps", "kind": "optical_phase", "params": {"theta": math.pi / 2, "polarity": -1}},
            {"id": "ls", "kind": "optical_loss", "params": {"T": 0.5, "polarity": -1}},
            {
                "id": "bs",
                "kind": "optical_beamsplitter",
                "params": {"theta": math.pi / 4, "phi": 0.0, "polarity": -1},
            },
            {"id": "mx", "kind": "mixer_beamsplitter", "params": {"T": 0.5}},
        ],
        "connections": [
            {"source": ["lo", "out"], "target": ["ps", "in"]},
            {"source": ["ps", "out"], "target": ["ls", "in"]},
            {"source": ["ls", "out"], "target": ["bs", "in0"]},
            {"source": ["bs", "out0"], "target": ["mx", "lo"]},
        ],
        "receivers": {"hd1": {"mixer": "mx"}},
    }
    fields = propagate_reference(plan, 0, period_s=40e-9)
    assert "hd1" in fields
    # 功率：1.0 * 0.5 (loss) * 0.5 (50:50 bs) = 0.25
    assert fields["hd1"].power_w == pytest.approx(0.25)

    # 非法极性 / 非法损耗 T / 不支持器件（注：polarity=0 会被 `or 1` 视为 +1）
    for bad_dev, code in (
        (
            {"id": "ps", "kind": "optical_phase", "params": {"theta": 0.0, "polarity": 2}},
            "invalid_value",
        ),
        ({"id": "ls", "kind": "optical_loss", "params": {"T": 1.5}}, "invalid_value"),
        (
            {"id": "ls", "kind": "optical_loss", "params": {"T": 0.5, "polarity": 2}},
            "invalid_value",
        ),
        (
            {"id": "bs", "kind": "optical_beamsplitter", "params": {"theta": 0.5, "polarity": 2}},
            "invalid_value",
        ),
        ({"id": "u", "kind": "magic_box", "params": {}}, "unsupported_reference_device"),
    ):
        with pytest.raises(ReferenceFieldError) as exc:
            propagate_reference(
                {"devices": [bad_dev], "connections": [], "receivers": {}}, 0, period_s=40e-9
            )
        assert exc.value.code == code


def test_deliver_due_window_events_entry_check() -> None:
    with pytest.raises(EngineeringLabError) as exc:
        deliver_due_window_events("bad", 0.0)  # type: ignore[arg-type]
    assert exc.value.code == "invalid_state"
