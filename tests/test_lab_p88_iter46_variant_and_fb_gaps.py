"""P8.8 iter46: 使用真实 two_branch_v2.json 覆盖 build_feedback_run_variant
的 4 类变体路径（control_window / control_gain / control_delay / readout）及拒绝分支。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cvsim.lab.engineering_local import LocalRefinementError, build_feedback_run_variant
from cvsim.lab.engineering_run import prepare_engineering_run

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"


def _real_run():
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    return prepare_engineering_run(
        doc, {"mode": "sample", "acquisition_slots": 4, "warmup_slots": 0}
    )


def test_build_feedback_run_variant_all_kinds() -> None:
    run = _real_run()
    prepared = run.prepared

    # 1) 不支持的变体类型 / 非法参数
    for raw, code in (
        ({"kind": "alien"}, "unsupported_change_kind"),
        ({"kind": "readout", "patch": {}}, "invalid_change"),
        ({"kind": "readout", "channel": "hd2", "patch": "bad"}, "invalid_change"),
        ({"kind": "readout", "channel": "hd99", "patch": {"bandwidth_hz": 5e7}}, "unknown_channel"),
    ):
        with pytest.raises(LocalRefinementError) as exc:
            build_feedback_run_variant(run, prepared, raw)
        assert exc.value.code == code

    # 2) control_gain（含 gain & offset）
    v_gain, meta_gain = build_feedback_run_variant(
        run, prepared, {"kind": "control_gain", "target": "pm1.theta", "gain": 1.5, "offset": 0.05}
    )
    assert meta_gain["variant_kind"] == "control_gain"
    assert v_gain.signal_plan.fingerprint != run.signal_plan.fingerprint

    # 3) control_window（真实修改窗口）
    v_win, meta_win = build_feedback_run_variant(
        run,
        prepared,
        {
            "kind": "control_window",
            "target": "pm1.theta",
            "windows": [
                {"name": "full", "start_s": 0.0, "stop_s": 20e-9, "integration": "rectangular"}
            ],
        },
    )
    assert meta_win["variant_kind"] == "control_window"
    assert "full" in meta_win["changed_windows"]
    assert v_win.signal_plan.fingerprint != run.signal_plan.fingerprint

    # 4) control_delay（真实修改延时）
    v_del, meta_del = build_feedback_run_variant(
        run,
        prepared,
        {"kind": "control_delay", "target": "pm1.theta", "driver_delay_s": 4e-9},
    )
    assert meta_del["variant_kind"] == "control_delay"
    assert v_del.signal_plan.fingerprint != run.signal_plan.fingerprint

    # 5) readout 变体（hd2 旧快捷链 bandwidth_hz + adc=None + quantized=False）
    v_ro, meta_ro = build_feedback_run_variant(
        run,
        prepared,
        {
            "kind": "readout",
            "channel": "hd2",
            "patch": {"bandwidth_hz": 5e7, "adc": None, "quantized": False},
        },
    )
    assert meta_ro["variant_kind"] in {"readout", "engineering", "receiver"}
    assert v_ro.engineering_fingerprint != run.engineering_fingerprint
