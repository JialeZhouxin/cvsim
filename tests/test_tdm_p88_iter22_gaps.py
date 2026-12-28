"""P8.8 iter22: 覆盖 signal_graph._parse_definitions 校验与递归检测路径。"""

from __future__ import annotations

import pytest

from cvsim.tdm.signal_graph import SignalGraphError, _parse_definitions


def test_signal_graph_parse_definitions_errors() -> None:
    assert _parse_definitions(None, period_s=40e-9) == ((), {})

    def _code(raw) -> str:
        with pytest.raises(SignalGraphError) as exc:
            _parse_definitions(raw, period_s=40e-9)
        return exc.value.code

    assert _code("bad") == "invalid_type"
    assert _code(["bad"]) == "invalid_type"
    assert _code([{"definition_id": "d1", "version": 1, "bogus": 1}]) == "unsupported_field"
    assert _code([{"definition_id": "d1", "version": 0}]) == "invalid_value"
    assert (
        _code(
            [
                {"definition_id": "d1", "version": 1},
                {"definition_id": "d1", "version": 1},
            ]
        )
        == "duplicate_definition"
    )
    assert (
        _code(
            [
                {
                    "definition_id": "d1",
                    "version": 1,
                    "devices": [{"id": "c1", "kind": "component", "definition_id": "sub"}],
                }
            ]
        )
        == "invalid_field"
    )
    assert (
        _code(
            [
                {
                    "definition_id": "d1",
                    "version": 1,
                    "devices": [
                        {
                            "id": "c1",
                            "kind": "component",
                            "definition_id": "missing",
                            "definition_version": 1,
                        }
                    ],
                }
            ]
        )
        == "unknown_definition"
    )
    # 自递归
    assert (
        _code(
            [
                {
                    "definition_id": "d1",
                    "version": 1,
                    "devices": [
                        {
                            "id": "c1",
                            "kind": "component",
                            "definition_id": "d1",
                            "definition_version": 1,
                        }
                    ],
                }
            ]
        )
        == "definition_recursion"
    )
    # ports 非数组或含非对象项
    assert _code([{"definition_id": "d1", "version": 1, "ports": "bad"}]) == "invalid_type"
    assert _code([{"definition_id": "d1", "version": 1, "ports": ["bad"]}]) == "invalid_type"
