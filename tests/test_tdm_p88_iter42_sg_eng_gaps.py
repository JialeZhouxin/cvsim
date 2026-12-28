"""P8.8 iter42: 覆盖 signal_graph._parse_scope (efficiency/port_metadata) 与
engineering.parse_engineering (windows/delivery/storage/slot_controls) 分支。"""

from __future__ import annotations

import pytest

from cvsim.tdm.engineering import EngineeringError, parse_engineering
from cvsim.tdm.signal_graph import SignalGraphError, _parse_scope


def test_signal_graph_parse_scope_efficiency_and_port_meta_errors() -> None:
    def _code(devs) -> str:
        with pytest.raises(SignalGraphError) as exc:
            _parse_scope(devs, [], [], location="root", defs={}, period_s=40e-9)
        return exc.value.code

    assert _code([{"id": "d1", "kind": "lo_source", "bogus": 1}]) == "unsupported_field"
    assert _code([{"id": "d1", "kind": "alien_dev"}]) == "unsupported_device_kind"
    assert (
        _code([{"id": "m1", "kind": "mixer_beamsplitter", "efficiency": "bad"}]) == "invalid_type"
    )
    assert (
        _code([{"id": "m1", "kind": "mixer_beamsplitter", "efficiency": {"unknown": 1}}])
        == "unsupported_field"
    )
    assert (
        _code(
            [{"id": "m1", "kind": "mixer_beamsplitter", "efficiency": {"assumed_balanced": "yes"}}]
        )
        == "invalid_type"
    )
    assert (
        _code(
            [{"id": "m1", "kind": "mixer_beamsplitter", "efficiency": {"pd_responsivity": "bad"}}]
        )
        == "invalid_type"
    )
    assert (
        _code([{"id": "m1", "kind": "mixer_beamsplitter", "efficiency": {"pd_polarity": "bad"}}])
        == "invalid_type"
    )
    assert _code([{"id": "d1", "kind": "lo_source", "port_metadata": "bad"}]) == "invalid_type"
    assert (
        _code([{"id": "d1", "kind": "lo_source", "port_metadata": {"no_port": {}}}])
        == "invalid_binding"
    )
    assert (
        _code([{"id": "d1", "kind": "lo_source", "port_metadata": {"out": "bad"}}])
        == "invalid_type"
    )

    # linear_filter 带 unit + adc + integrator + efficiency 完整分支（验证最终输入连线检查）
    with pytest.raises(SignalGraphError, match="缺少输入连线"):
        _parse_scope(
            [
                {
                    "id": "f1",
                    "kind": "linear_filter",
                    "params": {"model": "single_pole", "fc_hz": 1e8, "unit": "V"},
                },
                {
                    "id": "a1",
                    "kind": "adc",
                    "params": {
                        "bits": 8,
                        "vmin": -1.0,
                        "vmax": 1.0,
                        "encoding": "synthetic_equal_width",
                        "delivery_latency_s": 1e-9,
                    },
                },
                {
                    "id": "i1",
                    "kind": "integrator",
                    "params": {
                        "windows": [{"name": "w0", "start_s": 0.0, "stop_s": 10e-9}],
                        "output_mode": "calibrated_analog",
                    },
                },
                {
                    "id": "m1",
                    "kind": "mixer_beamsplitter",
                    "params": {"T": 0.5},
                    "efficiency": {"value": 0.9, "assumed_balanced": True},
                },
            ],
            [],
            [],
            location="root",
            defs={},
            period_s=40e-9,
        )


def test_parse_engineering_windows_delivery_storage_controls_errors() -> None:
    for raw, code in (
        ({"windows": ["bad"]}, None),
        ({"windows": [{"start_s": 10e-9, "stop_s": 5e-9}]}, None),
        ({"delivery": "bad"}, None),
        ({"delivery": {"latency_s": -1e-9}}, None),
        ({"storage": "bad"}, None),
        ({"storage": {"max_bytes": -10}}, None),
        ({"slot_controls": "bad"}, None),
        ({"slot_controls": ["bad"]}, None),
        ({"slot_controls": [{"gain": 1.0}]}, "engineering_feedback_unavailable"),
    ):
        with pytest.raises(EngineeringError) as exc:
            parse_engineering(raw)  # type: ignore[arg-type]
        if code is not None:
            assert exc.value.code == code

    spec = parse_engineering(
        {
            "windows": [{"name": "w0", "start_s": 0.0, "stop_s": 20e-9}],
            "delivery": {"latency_s": 2e-9},
            "storage": {"retain_waveforms": True, "max_bytes": 4096},
            "slot_controls": [{"slot": 1, "effective_s": 80e-9, "target": "pm1"}],
        }
    )
    assert spec.delivery["latency_s"] == 2e-9
    assert spec.storage["max_bytes"] == 4096
    assert "slot_controls" in spec.raw
