"""P8.8 iter7 gap tests for project_io, signal_compiler and signal_graph."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from cvsim.tdm.engineering import _graph_physical_refs
from cvsim.tdm.project_io import ProjectDesignError, _validate_raw_definitions
from cvsim.tdm.signal_compiler import _extract_optical_instances
from cvsim.tdm.signal_graph import SignalGraphError, _port_from_dict


def test_project_io_validate_raw_definitions_matrix() -> None:
    headers, paths, refs = _validate_raw_definitions(None)
    assert headers == {} and paths == {} and refs == {}

    # Valid non-recursive chain a@1 -> b@1.
    valid = [
        {
            "definition_id": "b",
            "version": 1,
            "instances": [],
        },
        {
            "definition_id": "a",
            "version": 1,
            "instances": [{"kind": "component", "definition_id": "b", "definition_version": 1}],
        },
    ]
    h, _, r = _validate_raw_definitions(valid)
    assert ("a", 1) in h and r[("a", 1)] == [("b", 1)]

    cases: list[tuple[Any, str]] = [
        ("bad", "invalid_field"),
        ([{"definition_id": "a", "version": 0}], "invalid_field"),
        ([{"definition_id": "a", "version": True}], "invalid_field"),
        (
            [{"definition_id": "a", "version": 1}, {"definition_id": "a", "version": 1}],
            "duplicate_definition_version",
        ),
        ([{"definition_id": "a", "version": 1, "instances": "bad"}], "invalid_field"),
        ([{"definition_id": "a", "version": 1, "instances": ["bad"]}], "invalid_field"),
        (
            [{"definition_id": "a", "version": 1, "instances": [{"kind": "component"}]}],
            "invalid_field",
        ),
        (
            [
                {
                    "definition_id": "a",
                    "version": 1,
                    "instances": [
                        {"kind": "component", "definition_id": "b", "definition_version": True}
                    ],
                }
            ],
            "invalid_field",
        ),
        (
            [
                {
                    "definition_id": "a",
                    "version": 1,
                    "instances": [
                        {"kind": "component", "definition_id": "missing", "definition_version": 1}
                    ],
                }
            ],
            "unknown_definition",
        ),
        (
            [
                {
                    "definition_id": "cyc",
                    "version": 1,
                    "instances": [
                        {"kind": "component", "definition_id": "cyc", "definition_version": 1}
                    ],
                }
            ],
            "definition_recursion",
        ),
    ]
    for raw, code in cases:
        with pytest.raises(ProjectDesignError) as exc:
            _validate_raw_definitions(raw)
        assert exc.value.code == code


def test_signal_compiler_extract_optical_instances_all_shapes() -> None:
    inst_dict = {"id": "p1", "kind": "phase", "basis": "b", "params": {"theta": 0.1}}
    # Object with .network/.instances/.design/.prepared.design, mapping, fallback.
    assert "p1" in _extract_optical_instances(
        SimpleNamespace(network=SimpleNamespace(instances=[inst_dict]))
    )
    assert "p1" in _extract_optical_instances(SimpleNamespace(instances=[inst_dict]))
    assert "p1" in _extract_optical_instances(
        SimpleNamespace(design=SimpleNamespace(instances=[inst_dict]))
    )
    assert "p1" in _extract_optical_instances(
        SimpleNamespace(prepared=SimpleNamespace(design=SimpleNamespace(instances=[inst_dict])))
    )
    assert _extract_optical_instances(object()) == {}

    # Mapping with ports as mapping vs sequence vs unknown.
    m_ports = _extract_optical_instances(
        {
            "network": {
                "instances": [
                    {
                        "id": "d1",
                        "kind": "phase",
                        "ports": {"in": {"direction": "in", "signal": "optical"}},
                    },
                    {
                        "id": "d2",
                        "kind": "phase",
                        "ports": [{"name": "out", "direction": "out", "signal": "optical"}],
                    },
                    {
                        "id": "d3",
                        "kind": "phase",
                        "ports": "ignored",
                    },
                ]
            }
        }
    )
    assert "in" in m_ports["d1"]["ports"]
    assert "out" in m_ports["d2"]["ports"]
    assert "in" in m_ports["d3"]["ports"]  # catalog fallback

    # Object instance fallback to catalog ports.
    obj_inst = SimpleNamespace(id="o1", kind="phase", basis="b", params={}, ports=())
    res_obj = _extract_optical_instances(SimpleNamespace(instances=[obj_inst]))
    assert "in" in res_obj["o1"]["ports"]


def test_signal_graph_port_from_dict_and_engineering_graph_refs() -> None:
    port = _port_from_dict(
        {
            "name": "p0",
            "direction": "out",
            "signal": "digital",
            "unit": "code",
            "metadata": None,
            "internal": ["sub", "out"],
        },
        location="d.ports[0]",
        instance="d",
    )
    assert port.fanout == "readonly_fanout"
    assert port.internal == ("sub", "out")

    cases: list[tuple[dict[str, Any], str]] = [
        ({"extra": 1}, "unsupported_field"),
        ({"name": "p", "direction": "both"}, "invalid_direction"),
        ({"name": "p", "direction": "in", "signal": "magic"}, "invalid_signal"),
        ({"name": "p", "direction": "in", "signal": "digital", "unit": ""}, "invalid_type"),
        (
            {"name": "p", "direction": "in", "signal": "digital", "unit": "code", "clock": ""},
            "invalid_type",
        ),
        (
            {
                "name": "p",
                "direction": "in",
                "signal": "digital",
                "unit": "code",
                "fanout": "multi",
            },
            "invalid_value",
        ),
        (
            {
                "name": "p",
                "direction": "in",
                "signal": "digital",
                "unit": "code",
                "metadata": "bad",
            },
            "invalid_type",
        ),
        (
            {
                "name": "p",
                "direction": "in",
                "signal": "digital",
                "unit": "code",
                "internal": ["only"],
            },
            "invalid_field",
        ),
    ]
    for raw, code in cases:
        with pytest.raises(SignalGraphError) as exc:
            _port_from_dict(raw, location="d.ports[0]", instance="d")
        assert exc.value.code == code

    # _graph_physical_refs collects root devices, definition devices, physical_map and bindings.
    fake_graph = SimpleNamespace(
        devices=[SimpleNamespace(physical_ref="hd1", physical_map={"lo": "lo1"})],
        definitions=[
            SimpleNamespace(
                devices=[SimpleNamespace(physical_ref="hd2", physical_map={"pd": "pd2"})],
                physical_map={"sub": "pm1"},
            )
        ],
        bindings=[SimpleNamespace(physical_instance="pm2")],
    )
    assert _graph_physical_refs(fake_graph) == {"hd1", "lo1", "hd2", "pd2", "pm1", "pm2"}
