"""P8A A1: signal ports, strict validation and engineering_project_v2 roundtrip."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.tdm.engineering import (
    EngineeringError,
    bind_engineering,
    pack_engineering_project,
    pack_signal_project,
    parse_engineering,
    unpack_engineering_project,
    unpack_signal_project,
)
from cvsim.tdm.network_io import parse_design
from cvsim.tdm.signal_graph import (
    SIGNAL_KINDS,
    SignalGraphError,
    dump_signal_graph,
    parse_signal_graph,
)

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
P7 = Path(__file__).resolve().parent / "fixtures" / "p7"


def _v2_doc() -> dict[str, Any]:
    return json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))


def _graph() -> dict[str, Any]:
    return copy.deepcopy(_v2_doc()["signal_graph"])


def _device(graph: dict[str, Any], device_id: str) -> dict[str, Any]:
    for item in graph["devices"]:
        if item["id"] == device_id:
            return item
    raise KeyError(device_id)


def test_signal_project_roundtrip_preserves_physics() -> None:
    doc = _v2_doc()
    project = copy.deepcopy(doc["project"])
    engineering = copy.deepcopy(doc["engineering"])
    assert engineering["version"] == "engineering_v2"
    graph = parse_signal_graph(doc["signal_graph"])
    assert graph.version == "signal_graph_v1"
    assert [d.id for d in graph.devices][:2] == ["lo", "mix"]
    assert len(graph.fingerprint) == 64
    assert [b.id for b in graph.bindings] == ["b_sig", "b_phase"]

    spec = parse_engineering(engineering)
    assert spec.version == "engineering_v2"
    design = parse_design(project)
    plan_before = bind_engineering(spec, design, {})
    assert "hd2" in plan_before.bound_receivers

    packed = pack_signal_project(project, engineering, graph)
    assert packed["schema"] == "engineering_project_v2"
    project_back, engineering_back, graph_back = unpack_signal_project(packed)
    assert project_back == project
    assert engineering_back == engineering
    assert graph_back is not None
    assert dump_signal_graph(graph_back) == dump_signal_graph(graph)
    graph_again = parse_signal_graph(dump_signal_graph(graph_back))
    assert graph_again.fingerprint == graph.fingerprint

    # Parameter precision, connections and provenance survive byte-identically
    # in the canonical JSON-safe dump.
    raw_again = dump_signal_graph(graph_again)
    orig_raw = _graph()
    assert raw_again["connections"] == orig_raw["connections"]
    assert raw_again["bindings"] == orig_raw["bindings"]
    mixer = next(d for d in raw_again["devices"] if d["id"] == "mix")
    assert mixer["params"]["T"] == 0.5
    assert mixer["physical_ref"] == "hd1"
    assert mixer["calibration_version"] == "synthetic-v1"

    plan_after = bind_engineering(parse_engineering(engineering_back), design, {})
    assert plan_after.fingerprint == plan_before.fingerprint

    # Old graph-less engineering_project_v1 roundtrip is byte-compatible.
    old = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    old_packed = pack_engineering_project(old["project"], old["engineering"])
    assert old_packed["schema"] == "engineering_project_v1"
    assert unpack_engineering_project(old_packed) == (old["project"], old["engineering"])
    # Old entry explicitly rejects v2 and leaves the source document untouched.
    snapshot = copy.deepcopy(packed)
    with pytest.raises(EngineeringError) as exc:
        unpack_engineering_project(packed)
    assert exc.value.code == "unsupported_version"
    assert packed == snapshot
    # pack_engineering_project stays v1-only.
    with pytest.raises(EngineeringError) as exc2:
        pack_engineering_project(project, engineering)
    assert exc2.value.code == "unsupported_version"


def test_signal_graph_exposes_four_signal_classes_and_metadata() -> None:
    graph = parse_signal_graph(_graph())
    signals = {port.signal for d in graph.devices for port in d.ports}
    assert signals == set(SIGNAL_KINDS) == {"optical", "analog", "digital", "control"}
    mixer_ports = {p.name: p for p in next(d for d in graph.devices if d.id == "mix").ports}
    for name in ("signal", "lo"):
        meta = mixer_ports[name].metadata
        assert "wavelength_m" in meta and "polarization" in meta
        assert "basis" in meta and "phase_reference" in meta
    adc_port = next(
        p for p in next(d for d in graph.devices if d.id == "adc").ports if p.name == "out"
    )
    assert adc_port.metadata["encoding"] == "synthetic_equal_width"
    assert "sample_timing" in adc_port.metadata and "available_lag_s" in adc_port.metadata
    ctrl_port = next(
        p for p in next(d for d in graph.devices if d.id == "ctrl").ports if p.name == "out"
    )
    assert ctrl_port.metadata["unit"] == "rad"
    assert "target" in ctrl_port.metadata and "param" in ctrl_port.metadata
    assert "hold" in ctrl_port.metadata


def test_signal_mismatch_locates_both_ports() -> None:
    base = _graph()

    # Duplicate device / connection / binding IDs.
    dup = copy.deepcopy(base)
    dup["devices"].append(copy.deepcopy(dup["devices"][0]))
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(dup)
    assert exc.value.code == "duplicate_device_id"
    assert "lo" in str(exc.value)

    dup_conn = copy.deepcopy(base)
    dup_conn["connections"].append(copy.deepcopy(dup_conn["connections"][0]))
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(dup_conn)
    assert exc.value.code == "duplicate_connection_id"

    dup_bind = copy.deepcopy(base)
    dup_bind["bindings"].append(copy.deepcopy(dup_bind["bindings"][0]))
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(dup_bind)
    assert exc.value.code == "duplicate_binding_id"

    # Missing input: an unbound input port has no driver.
    missing = copy.deepcopy(base)
    missing["bindings"] = [b for b in missing["bindings"] if b["id"] != "b_sig"]
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(missing)
    assert exc.value.code == "missing_input"
    assert exc.value.instance == "mix" and exc.value.port == "signal"

    # Wrong direction: use an output port as a connection source target.
    wrong = copy.deepcopy(base)
    wrong["connections"][0]["source"] = ["mix", "lo"]
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(wrong)
    assert exc.value.code == "direction_mismatch"
    assert exc.value.source_instance == "mix" and exc.value.source_port == "lo"

    # Negative delay rejected.
    neg = copy.deepcopy(base)
    _device(neg, "drv")["params"]["delay_s"] = -1e-9
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(neg)
    assert exc.value.code == "negative_delay"
    assert "drv.params.delay_s" in str(exc.value)

    neg_filter = copy.deepcopy(base)
    _device(neg_filter, "filt")["params"]["delay_s"] = -5e-9
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(neg_filter)
    assert exc.value.code == "negative_delay"
    assert exc.value.instance == "filt"

    # Booleans must not pass as numbers.
    bool_gain = copy.deepcopy(base)
    _device(bool_gain, "ctrl")["params"]["gain"] = True
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(bool_gain)
    assert exc.value.code == "invalid_type"
    assert "ctrl.params.gain" in str(exc.value)

    bool_bits = copy.deepcopy(base)
    _device(bool_bits, "adc")["params"]["bits"] = True
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(bool_bits)
    assert exc.value.code == "invalid_type"

    # Non-finite gain rejected.
    for bad in (float("nan"), float("inf"), float("-inf")):
        nonfinite = copy.deepcopy(base)
        _device(nonfinite, "ctrl")["params"]["gain"] = bad
        with pytest.raises(SignalGraphError) as exc:
            parse_signal_graph(nonfinite)
        assert exc.value.code == "invalid_value"
        assert "ctrl.params.gain" in str(exc.value)

    # Unknown version and unknown device kind.
    bad_ver = copy.deepcopy(base)
    bad_ver["version"] = "signal_graph_v9"
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(bad_ver)
    assert exc.value.code == "unsupported_version"

    bad_kind = copy.deepcopy(base)
    _device(bad_kind, "filt")["kind"] = "mystery_box"
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(bad_kind)
    assert exc.value.code == "unsupported_device_kind"
    assert exc.value.instance == "filt"


def test_optical_fanout_mode_mismatch_and_missing_analog_conversion() -> None:
    base = _graph()

    # Implicit optical one-to-many must be rejected with both targets named.
    fanout = copy.deepcopy(base)
    fanout["devices"].append(
        {
            "id": "pd_extra",
            "kind": "photodiode",
            "params": {
                "responsivity_a_per_w": 2e-08,
                "polarity": 1,
                "reference_plane": "pd_output",
            },
        }
    )
    fanout["connections"].append(
        {"id": "c_fan", "source": ["lo", "out"], "target": ["pd_extra", "in"]}
    )
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(fanout)
    assert exc.value.code == "optical_fanout"
    assert exc.value.source_instance == "lo" and exc.value.source_port == "out"
    text = str(exc.value)
    assert "mix.lo" in text and "pd_extra.in" in text
    details = exc.value.details
    assert details["source"] == ["lo", "out"]
    assert set(map(tuple, details["targets"])) == {("mix", "lo"), ("pd_extra", "in")}

    # Optical wavelength / polarization mismatch locates both ports.
    mismatch = copy.deepcopy(base)
    _device(mismatch, "mix")["port_metadata"] = {"diff": {"wavelength_m": 1.31e-06}}
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(mismatch)
    assert exc.value.code == "mode_mismatch"
    assert exc.value.source_instance == "mix" and exc.value.source_port == "diff"
    assert exc.value.target_instance == "pd_minus" and exc.value.target_port == "in"
    assert "wavelength_m" in str(exc.value)

    pol = copy.deepcopy(base)
    _device(pol, "mix")["port_metadata"] = {"diff": {"polarization": "orthogonal"}}
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(pol)
    assert exc.value.code == "mode_mismatch"
    assert "polarization" in str(exc.value)

    # Missing optical mode-match evidence is reported as unsupported, never
    # assumed to match.
    missing_meta = copy.deepcopy(base)
    _device(missing_meta, "mix")["port_metadata"] = {"diff": {"wavelength_m": None}}
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(missing_meta)
    assert exc.value.code == "unsupported_mode_match"
    assert exc.value.source_instance == "mix" and exc.value.source_port == "diff"

    # Analog A directly into ADC V without a transimpedance model is rejected.
    no_tia = copy.deepcopy(base)
    removed = {"diff", "tia", "filt"}
    no_tia["devices"] = [d for d in no_tia["devices"] if d["id"] not in removed]
    no_tia["connections"] = [
        c
        for c in no_tia["connections"]
        if c["source"][0] not in removed and c["target"][0] not in removed and c["id"] != "c_fan"
    ]
    # Rewire photodiode minus directly to adc (A -> V).
    no_tia["connections"].append(
        {"id": "c_bad_units", "source": ["pd_minus", "out"], "target": ["adc", "in"]}
    )
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(no_tia)
    assert exc.value.code == "incompatible_units"
    assert exc.value.source_instance == "pd_minus" and exc.value.source_port == "out"
    assert exc.value.target_instance == "adc" and exc.value.target_port == "in"
    assert "V" in str(exc.value) and "A" in str(exc.value)

    # Cross-layer binding referencing unknown device/port is located.
    bad_bind = copy.deepcopy(base)
    bad_bind["bindings"][0]["device"] = "ghost"
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(bad_bind)
    assert exc.value.code == "invalid_binding"
    assert "b_sig" in str(exc.value) and "ghost" in str(exc.value)

    bad_bind_port = copy.deepcopy(base)
    bad_bind_port["bindings"][0]["port"] = "nope"
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(bad_bind_port)
    assert exc.value.code == "invalid_binding"
    assert "nope" in str(exc.value)

    bad_phys = copy.deepcopy(base)
    bad_phys["bindings"][0]["physical_instance"] = ""
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(bad_phys)
    assert exc.value.code == "invalid_binding"


def test_digital_readonly_fanout_keeps_noise_identity() -> None:
    # A digital output may fan out read-only to two controllers: both see the
    # same sample identity, not independent noise draws.
    graph = _graph()
    graph["devices"].append(
        {"id": "ctrl2", "kind": "linear_controller", "params": {"gain": 1.0, "offset": 0.0}}
    )
    graph["connections"].append(
        {"id": "c_integ2", "source": ["integ", "out"], "target": ["ctrl2", "in"]}
    )
    parsed = parse_signal_graph(graph)
    fanout_rules = {(c.source, c.target) for c in parsed.connections if c.target[0] == "ctrl2"}
    assert (("integ", "out"), ("ctrl2", "in")) in fanout_rules
    # The source connection descriptor carries the readonly fanout rule.
    integ_out = next(
        p for p in next(d for d in parsed.devices if d.id == "integ").ports if p.name == "out"
    )
    assert integ_out.fanout == "readonly_fanout"
    # Analog fanout stays single-driver and is rejected.
    analog = _graph()
    analog["devices"].append(
        {"id": "tia2", "kind": "transimpedance", "params": {"transimpedance_ohm": 500.0}}
    )
    analog["connections"].append(
        {"id": "c_analog_fan", "source": ["pd_minus", "out"], "target": ["tia2", "in"]}
    )
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(analog)
    assert exc.value.code in {"fanout_forbidden", "duplicate_drive"}


def test_p82_unknown_basis_and_optical_connection_metadata_checks() -> None:
    base = _graph()

    unknown = copy.deepcopy(base)
    _device(unknown, "lo")["port_metadata"] = {"out": {"basis": "my_basis"}}
    _device(unknown, "mix")["port_metadata"] = {"lo": {"basis": "my_basis"}}
    with pytest.raises(SignalGraphError) as exc:
        parse_signal_graph(unknown)
    assert exc.value.code == "mode_mismatch"
    assert exc.value.details["field"] == "basis"

    for overrides, field, expected in (
        ({"width_s": 20e-9}, "width_s", "时间模宽度不匹配"),
        ({"basis_version": "temporal_basis_v2"}, "basis_version", "时间基底版本不匹配"),
        ({"phase_reference": "custom_reference"}, "phase_reference", "相位参考不匹配"),
        ({"polarization": "H"}, "polarization", "偏振不匹配"),
    ):
        graph = copy.deepcopy(base)
        _device(graph, "mix")["port_metadata"] = {"lo": dict(overrides)}
        with pytest.raises(SignalGraphError) as exc2:
            parse_signal_graph(graph)
        assert exc2.value.code == "mode_mismatch"
        assert exc2.value.details["field"] == field
        assert any(expected in item for item in exc2.value.details["checks"])

    missing_width = copy.deepcopy(base)
    _device(missing_width, "mix")["port_metadata"] = {"lo": {"width_s": None}}
    with pytest.raises(SignalGraphError) as exc3:
        parse_signal_graph(missing_width)
    assert exc3.value.code == "unsupported_mode_match"
    assert "width_s" in exc3.value.details["missing"]


def _definition_graph() -> dict[str, Any]:
    return {
        "version": "signal_graph_v1",
        "clock_period_s": 40e-9,
        "devices": [
            {
                "id": "wrap",
                "kind": "component",
                "definition_id": "drive_pkg",
                "definition_version": 1,
                "physical_map": {"drv_inner": "pm1"},
            }
        ],
        "connections": [],
        "bindings": [
            {
                "id": "b_in",
                "device": "wrap",
                "port": "in",
                "physical_instance": "hd1",
                "physical_port": "in",
            }
        ],
        "definitions": [
            {
                "definition_id": "drive_pkg",
                "version": 1,
                "devices": [
                    {
                        "id": "ctrl_inner",
                        "kind": "linear_controller",
                        "params": {"gain": 2.0, "offset": 0.1},
                    },
                    {
                        "id": "drv_inner",
                        "kind": "phase_driver",
                        "params": {"delay_s": 0.0, "hold": "slot_hold"},
                    },
                ],
                "connections": [
                    {
                        "id": "c_inner",
                        "source": ["ctrl_inner", "out"],
                        "target": ["drv_inner", "in"],
                    }
                ],
                "bindings": [
                    {
                        "id": "b_def_phase",
                        "device": "drv_inner",
                        "port": "out",
                        "physical_instance": "pm1",
                        "physical_port": "theta",
                    }
                ],
                "ports": [
                    {
                        "name": "in",
                        "direction": "in",
                        "signal": "digital",
                        "unit": "window_value",
                        "internal": ["ctrl_inner", "in"],
                    },
                    {
                        "name": "out",
                        "direction": "out",
                        "signal": "control",
                        "unit": "rad",
                        "internal": ["drv_inner", "out"],
                    },
                ],
            }
        ],
    }


def test_p82_definition_bindings_and_internal_roundtrip() -> None:
    parsed = parse_signal_graph(_definition_graph())
    assert len(parsed.definitions) == 1
    definition = parsed.definitions[0]
    assert [binding.id for binding in definition.bindings] == ["b_def_phase"]
    assert definition.bindings[0].physical_instance == "pm1"
    assert definition.ports[0].internal == ("ctrl_inner", "in")
    assert definition.ports[1].internal == ("drv_inner", "out")

    dumped = dump_signal_graph(parsed)
    dumped_def = dumped["definitions"][0]
    assert dumped_def["ports"][0]["internal"] == ["ctrl_inner", "in"]
    assert dumped_def["bindings"][0]["id"] == "b_def_phase"
    assert dumped_def["bindings"][0]["port"] == "out"
    again = parse_signal_graph(dumped)
    assert again.fingerprint == parsed.fingerprint
    assert [binding.id for binding in again.definitions[0].bindings] == ["b_def_phase"]
