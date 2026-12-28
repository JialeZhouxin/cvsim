"""P8.8 iter37: 覆盖 engineering.parse_engineering (lo/receivers) 与
signal_graph._parse_scope 的校验分支。"""

from __future__ import annotations

import pytest

from cvsim.tdm.engineering import EngineeringError, parse_engineering
from cvsim.tdm.signal_graph import SignalGraphError, _parse_scope


def test_parse_engineering_lo_and_receivers_errors() -> None:
    for raw, code in (
        ({"lo": "bad"}, None),
        ({"lo": {"power_w": -1.0, "wavelength_m": 1550e-9}}, None),
        ({"lo": {"power_w": 1e-3}}, "missing_field"),
        ({"lo": {"power_w": 1e-3, "frequency_hz": 0.0}}, None),
        ({"lo": {"power_w": 1e-3, "wavelength_m": 0.0}}, None),
        ({"receivers": "bad"}, None),
        ({"receivers": {"h1": "bad"}}, None),
        ({"receivers": {"h1": {"adc": {}}}}, "incompatible_chain"),
        ({"receivers": {"h1": {"beam_splitter": {"T": 0.5}}}}, "incompatible_chain"),
        (
            {
                "receivers": {
                    "h1": {"beam_splitter": {}, "pd_minus": {}, "pd_plus": {}, "signal_kind": 123}
                }
            },
            "invalid_type",
        ),
        (
            {
                "receivers": {
                    "h1": {
                        "beam_splitter": {},
                        "pd_minus": {},
                        "pd_plus": {},
                        "signal_kind": "analog",
                    }
                }
            },
            "incompatible_chain",
        ),
        (
            {
                "receivers": {
                    "h1": {"beam_splitter": {}, "pd_minus": {}, "pd_plus": {}, "waveform": "yes"}
                }
            },
            "invalid_type",
        ),
        (
            {
                "receivers": {
                    "h1": {"beam_splitter": {}, "pd_minus": {}, "pd_plus": {}, "waveform": True}
                }
            },
            "missing_frequency_response",
        ),
        (
            {
                "receivers": {
                    "h1": {
                        "beam_splitter": {},
                        "pd_minus": {},
                        "pd_plus": {},
                        "waveform": False,
                        "unit": "W",
                    }
                }
            },
            "invalid_unit",
        ),
        ({"windows": "bad"}, None),
    ):
        with pytest.raises(EngineeringError) as exc:
            parse_engineering(raw)  # type: ignore[arg-type]
        if code is not None:
            assert exc.value.code == code


def test_signal_graph_parse_scope_errors() -> None:
    def _code(devs, conns=None, binds=None, defs=None) -> str:
        with pytest.raises(SignalGraphError) as exc:
            _parse_scope(
                devs,
                conns or [],
                binds or [],
                location="root",
                defs=defs or {},
                period_s=40e-9,
            )
        return exc.value.code

    assert _code("bad") == "invalid_type"
    assert _code(["bad"]) == "invalid_type"
    assert (
        _code([{"id": "d1", "kind": "lo_source"}, {"id": "d1", "kind": "lo_source"}])
        == "duplicate_device_id"
    )
    assert _code([{"id": "d1"}]) == "missing_field"
    assert _code([{"id": "c1", "kind": "component", "bogus": 1}]) == "unsupported_field"
    assert (
        _code(
            [{"id": "c1", "kind": "component", "definition_id": "missing", "definition_version": 1}]
        )
        == "unknown_definition"
    )
    from types import SimpleNamespace

    from cvsim.tdm.signal_graph import SignalPort

    fake_port = SignalPort(
        name="out",
        direction="out",
        signal="analog",
        unit="A",
        clock="continuous",
        fanout="single",
        metadata={},
    )
    fake_def = SimpleNamespace(ports=(fake_port,))
    defs = {("sub", 1): fake_def}
    assert (
        _code(
            [
                {
                    "id": "c1",
                    "kind": "component",
                    "definition_id": "sub",
                    "definition_version": 1,
                    "params": "bad",
                }
            ],
            defs=defs,
        )
        == "invalid_type"
    )
    assert (
        _code(
            [
                {
                    "id": "c1",
                    "kind": "component",
                    "definition_id": "sub",
                    "definition_version": 1,
                    "params": {"a": 1},
                }
            ],
            defs=defs,
        )
        == "unsupported_parameter"
    )
    assert (
        _code(
            [
                {
                    "id": "c1",
                    "kind": "component",
                    "definition_id": "sub",
                    "definition_version": 1,
                    "physical_map": "bad",
                }
            ],
            defs=defs,
        )
        == "invalid_type"
    )
    # 合法空 component
    devs, _, _, _ = _parse_scope(
        [{"id": "c1", "kind": "component", "definition_id": "sub", "definition_version": 1}],
        [],
        [],
        location="root",
        defs=defs,  # type: ignore[arg-type]
        period_s=40e-9,
    )
    assert len(devs) == 1
