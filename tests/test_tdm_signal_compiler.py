"""P8A A2: signal compilation, instantaneous cycles and control target mapping."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.network_io import build_network, parse_design
from cvsim.tdm.signal_compiler import (
    SignalCompileError,
    compile_signal_graph,
)
from cvsim.tdm.signal_graph import parse_signal_graph

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
P5 = Path(__file__).resolve().parent / "fixtures" / "p5"
PERIOD = 40e-9


def _optical_plan_from(doc: dict[str, Any]) -> Any:
    design = parse_design(doc.get("project", doc))
    return compile_network(build_network(design))


def _p8_plan() -> Any:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    return _optical_plan_from(doc)


def _loop_graph(*, filter_params: dict[str, Any], with_delay: bool = False) -> dict[str, Any]:
    filter_params = {"unit": "V", **filter_params}
    devices = [
        {"id": "add", "kind": "adder", "params": {"gain_a": 1.0, "gain_b": 1.0}},
        {"id": "flt", "kind": "linear_filter", "params": filter_params},
    ]
    connections = [
        {"id": "c_add_flt", "source": ["add", "out"], "target": ["flt", "in"]},
        {"id": "c_flt_add", "source": ["flt", "out"], "target": ["add", "b"]},
    ]
    if with_delay:
        devices.append({"id": "dly", "kind": "signal_delay", "params": {"delay_slots": 1}})
        connections = [
            {"id": "c_add_flt", "source": ["add", "out"], "target": ["dly", "in"]},
            {"id": "c_dly_flt", "source": ["dly", "out"], "target": ["flt", "in"]},
            {"id": "c_flt_add", "source": ["flt", "out"], "target": ["add", "b"]},
        ]
    return {
        "version": "signal_graph_v1",
        "clock_period_s": PERIOD,
        "devices": devices,
        "connections": connections,
        "bindings": [
            {
                "id": "b_src",
                "device": "add",
                "port": "a",
                "physical_instance": "hd",
                "physical_port": "in",
            }
        ],
    }


def test_direct_filter_cycle_rejected() -> None:
    plan = _optical_plan_from(json.loads((P5 / "receiver.json").read_text(encoding="utf-8")))
    graph = parse_signal_graph(
        _loop_graph(filter_params={"model": "fir", "fir_coeffs": [1.0, 0.5], "dc_gain": 1.0})
    )
    with pytest.raises(SignalCompileError) as exc:
        compile_signal_graph(graph, plan)
    err = exc.value
    assert err.code == "causal_cycle"
    # The reported path contains the full loop and both bound ports.
    text = str(err)
    assert "add" in text and "flt" in text
    assert "add.out" in text and "flt.in" in text
    assert "flt.out" in text and "add.b" in text
    assert len(err.path) >= 3 and err.path[0] == err.path[-1]
    assert err.labels and any("add.out" in item for item in err.labels)


def test_history_only_output_breaks_cycle() -> None:
    plan = _optical_plan_from(json.loads((P5 / "receiver.json").read_text(encoding="utf-8")))
    graph = parse_signal_graph(
        _loop_graph(filter_params={"model": "fir", "fir_coeffs": [0.0, 0.5], "dc_gain": 1.0})
    )
    compiled = compile_signal_graph(graph, plan)
    assert set(compiled.order) == {"add", "flt"}
    # The filter output is history-only: no instantaneous input->output path.
    flt_deps = [d for d in compiled.dependencies if d.instance == "flt"]
    assert flt_deps
    assert all(not d.direct for d in flt_deps)
    assert all(d.earliest_response_s is not None and d.earliest_response_s > 0.0 for d in flt_deps)
    assert "add" in compiled.order and "flt" in compiled.order


def test_unknown_dependency_and_positive_delay_and_param_change() -> None:
    plan = _optical_plan_from(json.loads((P5 / "receiver.json").read_text(encoding="utf-8")))
    # Unknown filter model must be treated as possibly direct and rejected.
    unknown = parse_signal_graph(_loop_graph(filter_params={"model": "unknown", "dc_gain": 1.0}))
    with pytest.raises(SignalCompileError) as exc:
        compile_signal_graph(unknown, plan)
    assert exc.value.code == "causal_cycle"
    assert any(
        d.get("code") == "unknown_dependency_assumed_direct" for d in exc.value.diagnostics
    ) or any(
        d.get("code") == "unknown_dependency_assumed_direct"
        for d in getattr(exc.value, "details", {}).get("diagnostics", [])
    )

    # Strictly positive delay breaks the instantaneous loop.
    delayed = parse_signal_graph(
        _loop_graph(
            filter_params={"model": "fir", "fir_coeffs": [1.0, 0.5], "dc_gain": 1.0},
            with_delay=True,
        )
    )
    compiled = compile_signal_graph(delayed, plan)
    assert "dly" in compiled.order
    delay_deps = [d for d in compiled.dependencies if d.instance == "dly"]
    assert delay_deps and all(not d.direct for d in delay_deps)
    assert all(
        d.earliest_response_s == pytest.approx(PERIOD)
        for d in delay_deps
        if d.earliest_response_s is not None
    )
    assert compiled.delay_breaks_cycles is True

    # Changing the filter parameter from history-only to direct closes a new
    # instantaneous loop and must be re-rejected on recompile.
    history = _loop_graph(filter_params={"model": "fir", "fir_coeffs": [0.0, 0.5], "dc_gain": 1.0})
    compiled_ok = compile_signal_graph(parse_signal_graph(history), plan)
    assert compiled_ok.order
    changed = copy.deepcopy(history)
    for dev in changed["devices"]:
        if dev["id"] == "flt":
            dev["params"] = {"model": "fir", "fir_coeffs": [1.0, 0.0], "dc_gain": 1.0, "unit": "V"}
    with pytest.raises(SignalCompileError) as exc2:
        compile_signal_graph(parse_signal_graph(changed), plan)
    assert exc2.value.code == "causal_cycle"


def test_six_path_fixture_compiles_signal_chain_for_physical_receiver() -> None:
    optical_plan = _optical_plan_from(
        json.loads((P5 / "six_path_v1.json").read_text(encoding="utf-8"))
    )
    graph = copy.deepcopy(
        json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))["signal_graph"]
    )
    graph["devices"] = [d for d in graph["devices"] if d["id"] not in {"ctrl", "drv"}]
    graph["connections"] = [
        c for c in graph["connections"] if c["id"] not in {"c_integ", "c_ctrl"}
    ]
    for dev in graph["devices"]:
        if dev["id"] == "mix":
            dev["physical_ref"] = "hd_a"
    graph["bindings"] = [b for b in graph["bindings"] if b["id"] != "b_phase"]
    graph["bindings"][0]["physical_instance"] = "hd_a"
    compiled = compile_signal_graph(parse_signal_graph(graph), optical_plan)
    assert list(compiled.receiver_chains) == ["hd_a"]
    assert compiled.receiver_chains["hd_a"]["calibration_version"] == "synthetic-v1"
    assert compiled.bindings_resolved[0]["physical_instance"] == "hd_a"
    assert compiled.window_sources[0]["channel"] == "hd_a"
    assert [w["name"] for w in compiled.window_sources[0]["windows"]] == ["full", "inner"]


def test_recursive_definition_rejected() -> None:
    graph = {
        "version": "signal_graph_v1",
        "clock_period_s": PERIOD,
        "devices": [
            {
                "id": "outer",
                "kind": "component",
                "definition_id": "self_ref",
                "definition_version": 1,
            }
        ],
        "connections": [],
        "bindings": [],
        "definitions": [
            {
                "definition_id": "self_ref",
                "version": 1,
                "devices": [
                    {
                        "id": "inner",
                        "kind": "component",
                        "definition_id": "self_ref",
                        "definition_version": 1,
                    }
                ],
                "connections": [],
                "ports": [],
            }
        ],
    }
    with pytest.raises(Exception) as exc:
        parse_signal_graph(graph)
    assert getattr(exc.value, "code", "") == "definition_recursion"


def test_nested_target_maps_to_physical_leaf() -> None:
    optical_plan = _p8_plan()
    graph = {
        "version": "signal_graph_v1",
        "clock_period_s": PERIOD,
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
            },
            {
                "id": "b_out",
                "device": "wrap",
                "port": "out",
                "physical_instance": "pm1",
                "physical_port": "theta",
            },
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
    compiled = compile_signal_graph(parse_signal_graph(graph), optical_plan)
    assert len(compiled.control_targets) == 1
    target = compiled.control_targets[0]
    assert target["physical_leaf"] == "pm1"
    assert target["param"] == "theta"
    assert target["unit"] == "rad"
    assert target["instance_path"] == ["wrap", "drv_inner"]
    assert target["hold"] == "slot_hold"
    assert target["controller_gain"] == pytest.approx(2.0)
    assert target["controller_offset"] == pytest.approx(0.1)
    assert (
        compiled.physical_leaf_paths.get("wrap.drv_inner") == "pm1"
        or compiled.physical_leaf_paths.get("wrap/drv_inner") == "pm1"
    )
    # Control execution is not wired yet: capabilities must say so clearly.
    assert compiled.capabilities["engineering_window_control"]["available"] is False
    assert (
        "未接入" in compiled.capabilities["engineering_window_control"]["reason"]
        or "not" in compiled.capabilities["engineering_window_control"]["reason"].lower()
    )
    assert compiled.budget["devices"] == 2


def test_control_target_conflicts_and_subslot_rejected() -> None:
    optical_plan = _p8_plan()
    base = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    graph = copy.deepcopy(base["signal_graph"])
    # Two separate controllers writing the same physical parameter.
    graph["devices"].append(
        {"id": "ctrl2", "kind": "linear_controller", "params": {"gain": 1.0, "offset": 0.0}}
    )
    graph["devices"].append(
        {"id": "drv2", "kind": "phase_driver", "params": {"delay_s": 0.0, "hold": "slot_hold"}}
    )
    graph["connections"].append(
        {"id": "c_integ_ctrl2", "source": ["integ", "out"], "target": ["ctrl2", "in"]}
    )
    graph["connections"].append(
        {"id": "c_ctrl_drv2", "source": ["ctrl2", "out"], "target": ["drv2", "in"]}
    )
    graph["bindings"].append(
        {
            "id": "b_phase2",
            "device": "drv2",
            "port": "out",
            "physical_instance": "pm1",
            "physical_port": "theta",
        }
    )
    with pytest.raises(SignalCompileError) as exc:
        compile_signal_graph(parse_signal_graph(graph), optical_plan)
    assert exc.value.code == "duplicate_control_target"

    # Sub-slot control cannot be expressed by the whole-slot scheduler yet.
    sub = copy.deepcopy(base["signal_graph"])
    for dev in sub["devices"]:
        if dev["id"] == "ctrl":
            dev["params"]["sub_slot"] = True
    with pytest.raises(SignalCompileError) as exc2:
        compile_signal_graph(parse_signal_graph(sub), optical_plan)
    assert exc2.value.code == "unsupported_subslot_control"

    # A control binding to a non-controllable physical port is rejected.
    bad = copy.deepcopy(base["signal_graph"])
    bad["bindings"][1]["physical_port"] = "in"
    with pytest.raises(SignalCompileError) as exc3:
        compile_signal_graph(parse_signal_graph(bad), optical_plan)
    assert exc3.value.code == "invalid_control_target"

    # Native ReadoutRef already owns the same parameter.
    native = copy.deepcopy(base)
    native["project"]["network"]["instances"][3]["params"]["theta"] = {
        "$readout": {
            "instance": "hd1",
            "port": "out",
            "gain": 1.0,
            "offset": 0.0,
            "visible_after": 1,
            "control_delay": 0,
            "initial": 0.0,
        }
    }
    native_plan = _optical_plan_from(native)
    with pytest.raises(SignalCompileError) as exc4:
        compile_signal_graph(parse_signal_graph(base["signal_graph"]), native_plan)
    assert exc4.value.code == "control_target_conflict"


def test_project_preview_signal_capabilities_and_not_runnable() -> None:
    from fastapi.testclient import TestClient

    from cvsim.lab.server import app

    client = TestClient(app)
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    response = client.post(
        "/network/projects/validate",
        json={
            "project": doc,
            "settings": {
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
            },
        },
    )
    assert response.status_code == 200
    body = response.json()
    # D1 wired whole-slot window control: structure, causality and control
    # targets are now executable in sample mode.
    assert body["can_run"] is True
    assert body.get("error") is None
    caps = body["signal_capabilities"]
    assert set(caps) >= {"readout", "engineering_window_control", "visible_posterior"}
    assert caps["readout"]["available"] is True
    assert caps["engineering_window_control"]["available"] is True
    assert "调度" in caps["engineering_window_control"]["reason"]
    assert caps["visible_posterior"]["available"] is False
    assert "量化" in caps["visible_posterior"]["reason"]
    assert body["signal_plan"]["control_targets"][0]["physical_leaf"] == "pm1"
    assert body["signal_plan"]["receiver_chains"]
    assert body["engineering"]["signal_capabilities"] == caps
    assert body["signal_plan"]["window_control_bindings"]

    # A broken signal graph is rejected with locating diagnostics.
    broken = copy.deepcopy(doc)
    broken["signal_graph"]["devices"].append(copy.deepcopy(broken["signal_graph"]["devices"][0]))
    bad = client.post("/network/projects/validate", json={"project": broken})
    assert bad.status_code == 200
    payload = bad.json()
    assert payload["can_run"] is False
    assert payload["error"]["code"] == "duplicate_device_id"
    assert payload["diagnostics"]


def _mixer_plan_with_basis(*, lo: str | None, lo_in: str | None, signal: str | None) -> dict:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    for device in doc["signal_graph"]["devices"]:
        if device["id"] == "lo" and lo is not None:
            device.setdefault("port_metadata", {}).setdefault("out", {})["basis"] = lo
        elif device["id"] == "mix":
            port_meta = device.setdefault("port_metadata", {})
            if lo_in is not None:
                port_meta.setdefault("lo", {})["basis"] = lo_in
            if signal is not None:
                port_meta.setdefault("signal", {})["basis"] = signal
    return doc


def test_p82_mixer_signal_basis_alias_and_compile_evidence() -> None:
    from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference

    # Confirmed synonyms on the LO connection are accepted by graph parsing.
    for lo, lo_in in (("rectangular", "slot_rect"), ("slot_rect", "rectangular")):
        doc = _mixer_plan_with_basis(lo=lo, lo_in=lo_in, signal="slot_rect")
        graph = parse_signal_graph(doc["signal_graph"])
        plan = _optical_plan_from(doc)
        compiled = compile_signal_graph(graph, plan)
        entry = compiled.to_dict()["lo"]["reference"]["receivers"]["hd1"]
        assert entry["ports"]["signal"]["metadata"]["basis"] == "slot_rect"
        assert entry["ports"]["signal"]["metadata"]["width_s"] == pytest.approx(PERIOD)
        assert entry["signal"]["basis"] == "discrete_orthogonal"
        assert entry["signal"]["physical_instance"] == "hd1"
        assert entry["signal"]["physical_port"] == "in"
        assert entry["signal"]["binding_id"] == "b_sig"
        propagate_reference(compiled, 0, period_s=PERIOD)

    # Signal-side Fourier mismatch is rejected before any sampling.
    for lo, lo_in, signal in (
        ("fourier_mode", "fourier_mode", "slot_rect"),
        ("slot_rect", "slot_rect", "fourier_mode"),
    ):
        doc = _mixer_plan_with_basis(lo=lo, lo_in=lo_in, signal=signal)
        compiled = compile_signal_graph(
            parse_signal_graph(doc["signal_graph"]), _optical_plan_from(doc)
        )
        with pytest.raises(ReferenceFieldError) as exc:
            propagate_reference(compiled, 0, period_s=PERIOD)
        assert exc.value.code == "mode_mismatch"
        assert exc.value.details["port"] == "mix.signal"


def test_p82_definition_binding_compiles_control_target() -> None:
    from tests.test_tdm_signal_graph import _definition_graph

    compiled = compile_signal_graph(parse_signal_graph(_definition_graph()), _p8_plan())
    assert len(compiled.control_targets) == 1
    target = compiled.control_targets[0]
    assert target["physical_leaf"] == "pm1"
    assert target["param"] == "theta"
    assert target["controller_device"] == "wrap.ctrl_inner"
    assert target["controller_gain"] == pytest.approx(2.0)
    assert target["controller_offset"] == pytest.approx(0.1)
    assert "b_def_phase" in {b["id"] for b in compiled.bindings_resolved}


def _p8_850_doc() -> dict[str, Any]:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    for device in doc["signal_graph"]["devices"]:
        if device["id"] == "lo":
            device["port_metadata"] = {
                "out": {"wavelength_m": 850e-9, "polarization": "H"}
            }
        elif device["id"] == "mix":
            device["port_metadata"] = {
                "lo": {"wavelength_m": 850e-9, "polarization": "H"},
                "signal": {"wavelength_m": 850e-9, "polarization": "H"},
            }
    return doc


def test_p82_explicit_850nm_signal_evidence_and_binding_port_validation() -> None:
    from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference
    from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

    doc = _p8_850_doc()
    graph = parse_signal_graph(doc["signal_graph"])
    plan = _optical_plan_from(doc)
    compiled = compile_signal_graph(graph, plan)
    evidence = compiled.to_dict()["lo"]["reference"]["receivers"]["hd1"]["signal"]
    assert evidence["physical_port"] == "in"
    assert evidence["basis"] == "discrete_orthogonal"
    assert evidence["width_s"] == pytest.approx(PERIOD)
    assert evidence["basis_version"] == MODE_BASIS_VERSION
    assert evidence["wavelength_m"] == pytest.approx(850e-9)
    assert evidence["polarization"] == "H"
    fields = propagate_reference(compiled, 0, period_s=PERIOD)
    assert fields["hd1"].wavelength_m == pytest.approx(850e-9)
    assert fields["hd1"].polarization == "H"

    # Signal-side port conflict still rejects before sampling.
    conflict = copy.deepcopy(doc)
    for device in conflict["signal_graph"]["devices"]:
        if device["id"] == "mix":
            device["port_metadata"]["signal"] = {
                "wavelength_m": 1.55e-6,
                "polarization": "H",
            }
    compiled_conflict = compile_signal_graph(
        parse_signal_graph(conflict["signal_graph"]), _optical_plan_from(conflict)
    )
    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(compiled_conflict, 0, period_s=PERIOD)
    assert exc.value.code == "mode_mismatch"
    assert exc.value.details["port"] == "mix.signal"

    # The physical leaf's declared port basis is preserved, not DEFAULT_BASIS.
    basis_doc = copy.deepcopy(doc)
    basis_doc["project"]["network"]["bases"].append(
        {
            "name": "fourier_mode",
            "kind": "discrete",
            "orthogonal": True,
            "windows": [[0, 1]],
            "period_s": None,
        }
    )
    for instance in basis_doc["project"]["network"]["instances"]:
        if instance["id"] in {"sig_src", "hd1"}:
            instance["basis"] = "fourier_mode"
    compiled_basis = compile_signal_graph(
        parse_signal_graph(basis_doc["signal_graph"]), _optical_plan_from(basis_doc)
    )
    evidence_basis = compiled_basis.to_dict()["lo"]["reference"]["receivers"]["hd1"][
        "signal"
    ]
    assert evidence_basis["basis"] == "fourier_mode"

    # Optical bindings must target a physical port with matching direction/signal.
    for physical_instance, physical_port in (("hd1", "out"), ("probe_src", "out")):
        bad = copy.deepcopy(doc["signal_graph"])
        bad["bindings"][0]["physical_instance"] = physical_instance
        bad["bindings"][0]["physical_port"] = physical_port
        with pytest.raises(SignalCompileError) as exc2:
            compile_signal_graph(parse_signal_graph(bad), plan)
        assert exc2.value.code == "invalid_physical_binding"


def test_p82_control_delay_chain_preserves_controller_and_delay() -> None:
    from cvsim.lab.engineering_run import prepare_engineering_run

    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    graph = doc["signal_graph"]
    for device in graph["devices"]:
        if device["id"] == "ctrl":
            device["params"] = {
                "gain": 3.0,
                "offset": 0.2,
                "computation_delay_s": 10e-9,
            }
        elif device["id"] == "drv":
            device["params"] = {"delay_s": 2e-9, "hold": "slot_hold"}
    graph["devices"].append(
        {
            "id": "cdelay",
            "kind": "control_delay",
            "params": {"delay_slots": 1, "delay_s": 5e-9},
        }
    )
    for conn in graph["connections"]:
        if conn["id"] == "c_ctrl":
            conn["source"] = ["cdelay", "out"]
    graph["connections"].append(
        {"id": "c_ctrl_delay", "source": ["ctrl", "out"], "target": ["cdelay", "in"]}
    )
    compiled = compile_signal_graph(
        parse_signal_graph(graph), _optical_plan_from(doc)
    )
    assert len(compiled.control_targets) == 1
    target = compiled.control_targets[0]
    expected_delay = 10e-9 + (1 * PERIOD + 5e-9) + 2e-9
    assert target["controller_device"] == "ctrl"
    assert target["controller_gain"] == pytest.approx(3.0)
    assert target["controller_offset"] == pytest.approx(0.2)
    assert target["computation_delay_s"] == pytest.approx(10e-9)
    assert target["driver_delay_s"] == pytest.approx(2e-9)
    assert target["control_delay_s"] == pytest.approx(expected_delay)
    assert compiled.capabilities["engineering_window_control"]["available"] is True
    bindings = compiled.window_control_bindings
    assert bindings
    assert all(item["controller_device"] == "ctrl" for item in bindings)
    assert all(item["controller_gain"] == pytest.approx(3.0) for item in bindings)
    assert all(item["control_delay_s"] == pytest.approx(expected_delay) for item in bindings)

    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 2,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    run = prepare_engineering_run(doc, settings)
    assert run.signal_plan is not None
    assert run.signal_plan.capabilities["engineering_window_control"]["available"] is True
    assert run.signal_plan.control_targets[0]["controller_device"] == "ctrl"
    assert run.signal_plan.control_targets[0]["control_delay_s"] == pytest.approx(
        expected_delay
    )
