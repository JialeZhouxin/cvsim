"""P8.8 iter35: 补充 signal_graph._parse_definitions 端口与 physical_map 校验分支。"""

from __future__ import annotations

import pytest

from cvsim.tdm.signal_graph import SignalGraphError, _parse_definitions


def test_signal_graph_definition_port_and_phys_map_errors() -> None:
    def _code(defn: dict) -> str:
        with pytest.raises(SignalGraphError) as exc:
            _parse_definitions([defn], period_s=40e-9)
        return exc.value.code

    ok_dev = {
        "id": "d1",
        "kind": "photodiode",
        "ports": [
            {
                "name": "in",
                "direction": "in",
                "signal": "optical",
                "unit": "sqrt_W",
                "clock": "slot",
                "fanout": "single",
            },
            {
                "name": "out",
                "direction": "out",
                "signal": "analog",
                "unit": "A",
                "clock": "continuous",
                "fanout": "single",
            },
        ],
    }
    ok_port = {
        "name": "p_out",
        "direction": "out",
        "signal": "analog",
        "unit": "A",
        "clock": "continuous",
        "fanout": "single",
        "internal": ["d1", "out"],
    }

    assert (
        _code({"definition_id": "m1", "version": 1, "ports": [{**ok_port, "bogus": 1}]})
        == "unsupported_field"
    )
    assert (
        _code({"definition_id": "m1", "version": 1, "ports": [ok_port, dict(ok_port)]})
        == "duplicate_port"
    )
    assert (
        _code(
            {"definition_id": "m1", "version": 1, "ports": [{**ok_port, "internal": ["only_one"]}]}
        )
        == "invalid_field"
    )
    assert _code({"definition_id": "m1", "version": 1, "devices": [], "ports": [ok_port]}) in {
        "invalid_binding",
        "unsupported_field",
    }
    assert _code(
        {
            "definition_id": "m1",
            "version": 1,
            "devices": [ok_dev],
            "ports": [{**ok_port, "internal": ["d1", "no_port"]}],
        }
    ) in {"invalid_binding", "unsupported_field"}
    assert _code(
        {
            "definition_id": "m1",
            "version": 1,
            "devices": [ok_dev],
            "ports": [{**ok_port, "direction": "in"}],
        }
    ) in {"signal_type_mismatch", "unsupported_field"}
    assert _code(
        {
            "definition_id": "m1",
            "version": 1,
            "devices": [ok_dev],
            "ports": [ok_port],
            "physical_map": "bad",
        }
    ) in {"invalid_type", "unsupported_field"}
