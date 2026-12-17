"""B1 machine snapshots: static individual offsets, versions and provenance."""

from __future__ import annotations

import math

import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.machine import (
    MachineError,
    realize_machine,
    resolve_parameters,
)
from cvsim.tdm.network_io import NetworkDesign, build_network, dump_design, parse_design


def _design() -> NetworkDesign:
    raw = {
        "schema": "optical_network_v1",
        "design_id": "machine-demo",
        "revision": 1,
        "library_version": "1",
        "network": {
            "bases": [
                {
                    "name": "discrete_orthogonal",
                    "kind": "discrete",
                    "orthogonal": True,
                    "windows": [[0, 1]],
                    "period_s": None,
                }
            ],
            "instances": [
                {
                    "id": "s0",
                    "kind": "coherent",
                    "params": {"alpha": [0.3, 0.1]},
                    "basis": "discrete_orthogonal",
                },
                {"id": "v0", "kind": "vacuum", "params": {}, "basis": "discrete_orthogonal"},
                {
                    "id": "bs",
                    "kind": "beamsplitter",
                    "params": {"theta": -math.pi / 4, "phi": 0.2},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "ph",
                    "kind": "phase",
                    "params": {"theta": 0.1},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "att",
                    "kind": "loss",
                    "params": {"T": 0.95},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "hd0",
                    "kind": "homodyne",
                    "params": {"phi": 0.0},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "hd1",
                    "kind": "homodyne",
                    "params": {"phi": 0.1},
                    "basis": "discrete_orthogonal",
                },
            ],
            "connections": [
                {"id": "c1", "source": ["s0", "out"], "target": ["bs", "in0"]},
                {"id": "c2", "source": ["v0", "out"], "target": ["bs", "in1"]},
                {"id": "c3", "source": ["bs", "out0"], "target": ["ph", "in"]},
                {"id": "c4", "source": ["ph", "out"], "target": ["att", "in"]},
                {"id": "c5", "source": ["att", "out"], "target": ["hd0", "in"]},
                {"id": "c6", "source": ["bs", "out1"], "target": ["hd1", "in"]},
            ],
            "external_ports": [],
        },
        "layout": {"nodes": {}},
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 2,
            "history": "bounded",
            "budget_bytes": 8 * 1024 * 1024,
            "seed": 11,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    }
    return parse_design(raw)


def _spec_with_distribution() -> dict:
    return {
        "machine_id": "lab-01",
        "distributions": {
            "ph.theta": {"kind": "normal", "mean": 0.03, "std": 0.01},
            "bs.theta": {"kind": "normal", "mean": 0.0, "std": 0.02},
            "att.T": {"kind": "uniform", "low": -0.02, "high": 0.02},
        },
        "parameter_evidence": {"source": "synthetic"},
    }


def test_same_machine_does_not_redraw() -> None:
    design = _design()
    spec = _spec_with_distribution()
    machine = realize_machine(design, spec, master_seed=123, machine_index=0)
    setting = {"mode": "sample"}
    first = resolve_parameters(machine, setting)
    second = resolve_parameters(machine, setting)
    assert first.values == second.values
    assert first.fingerprint == second.fingerprint
    # Recreating the same machine index and seed reproduces the static values.
    again = realize_machine(design, spec, master_seed=123, machine_index=0)
    assert resolve_parameters(again, setting).values == first.values
    assert again.identity == machine.identity
    # Another machine index draws distinct individual offsets.
    other = realize_machine(design, spec, master_seed=123, machine_index=1)
    other_values = resolve_parameters(other, setting).values
    assert any(
        abs(float(other_values[key]) - float(first.values[key])) > 1e-12
        for key in ("ph.theta", "bs.theta", "att.T")
    )
    # Resolution never mutates the frozen machine.
    resolve_parameters(machine, {"overrides": {"ph.theta": 9.0}})
    assert resolve_parameters(machine, setting).values["ph.theta"] == first.values["ph.theta"]


def test_recalibration_keeps_old_machine() -> None:
    design = _design()
    spec = {
        "machine_id": "lab-01",
        "parameters": {"ph.theta": {"offset": 0.02, "evidence": "synthetic"}},
    }
    old = realize_machine(design, spec, master_seed=5, machine_index=0)
    old_values = resolve_parameters(old, {}).values
    new_spec = {
        **spec,
        "version": 2,
        "calibration_version": "cal-2",
        "calibrations": {
            "ph.theta": {
                "version": "cal-2",
                "kind": "replacement",
                "value": 0.31,
                "reference_plane": "device_input",
                "evidence": "measured",
            }
        },
    }
    new = realize_machine(design, new_spec, master_seed=5, machine_index=0)
    assert old.version == 1
    assert new.version == 2
    assert new.identity != old.identity
    assert resolve_parameters(old, {}).values == old_values
    assert resolve_parameters(old, {}).values["ph.theta"] == pytest.approx(0.12)
    new_values = resolve_parameters(new, {}).values
    assert new_values["ph.theta"] == pytest.approx(0.31)
    record = resolve_parameters(new, {}).records["ph.theta"]
    assert record["calibration"]["kind"] == "replacement"
    assert record["calibration"]["reference_plane"] == "device_input"
    assert any("calibration" in step for step in record["path"])


def test_repeated_component_has_distinct_offsets() -> None:
    # Two physical leaves of the same kind receive independent bias draws.
    design = _design()
    dump = dump_design(design)
    dump["network"]["instances"].append(
        {"id": "ph2", "kind": "phase", "params": {"theta": 0.4}, "basis": "discrete_orthogonal"}
    )
    dump["network"]["instances"].append(
        {"id": "hd2", "kind": "homodyne", "params": {"phi": 0.0}, "basis": "discrete_orthogonal"}
    )
    dump["network"]["connections"] = [
        c for c in dump["network"]["connections"] if c["target"] != ["hd0", "in"]
    ]
    dump["network"]["connections"].extend(
        [
            {"id": "c5b", "source": ["att", "out"], "target": ["ph2", "in"]},
            {"id": "c5c", "source": ["ph2", "out"], "target": ["hd0", "in"]},
            {"id": "c7", "source": ["hd1", "out"], "target": ["hd2", "in"]},
        ]
    )
    design2 = parse_design(dump)
    machine = realize_machine(
        design2,
        {
            "distributions": {
                "ph.theta": {"kind": "normal", "mean": 0.0, "std": 0.05},
                "ph2.theta": {"kind": "normal", "mean": 0.0, "std": 0.05},
            }
        },
        master_seed=9,
        machine_index=3,
    )
    params = resolve_parameters(machine, {}).records
    assert params["ph.theta"]["offset"] != params["ph2.theta"]["offset"]
    assert params["ph.theta"]["offset"] != 0.0


def test_old_experiment_survives_design_edit() -> None:
    design = _design()
    machine = realize_machine(design, _spec_with_distribution(), master_seed=1, machine_index=0)
    frozen = machine.design_snapshot
    edited_raw = dump_design(design)
    edited_raw["revision"] = 2
    edited_raw["network"]["instances"] = [
        dict(item, params={**item["params"], "theta": 0.9}) if item["id"] == "ph" else item
        for item in edited_raw["network"]["instances"]
    ]
    edited = parse_design(edited_raw)
    assert edited.revision == 2
    # Machine keeps the original frozen snapshot and derives the old plan.
    old_design = parse_design(machine.design_document())
    assert old_design.revision == 1
    plan = compile_network(build_network(old_design))
    assert plan.event("ph").params["theta"] == pytest.approx(0.1)
    edited_plan = compile_network(build_network(edited))
    assert edited_plan.event("ph").params["theta"] == pytest.approx(0.9)
    assert plan.version != edited_plan.version
    assert (
        machine.design_hash
        != realize_machine(edited, {}, master_seed=1, machine_index=0).design_hash
    )
    # A machine's parameter values remain resolvable from its frozen snapshot only.
    record = resolve_parameters(machine, {}).records["ph.theta"]
    assert record["nominal"] == pytest.approx(0.1)
    assert record["effective"] == pytest.approx(0.1 + record["offset"])


def test_zero_bias_matches_p3_plan_and_domains_are_checked() -> None:
    design = _design()
    machine = realize_machine(design, {}, master_seed=0, machine_index=0)
    effective = resolve_parameters(machine, {})
    for key, record in effective.records.items():
        offset = record["offset"]
        if isinstance(offset, list):
            assert all(float(item) == 0.0 for item in offset)
        else:
            assert offset == 0.0
        assert record["nominal"] == record["effective"] or key == "s0.alpha"
    assert resolve_parameters(machine, {}).values["bs.theta"] == pytest.approx(-math.pi / 4)
    # Out of range transmissivity is rejected with a structured reason.
    with pytest.raises(MachineError) as exc:
        realize_machine(
            design,
            {"parameters": {"att.T": {"offset": 0.2}}},
            master_seed=0,
            machine_index=0,
        )
    assert exc.value.code == "machine_parameter_out_of_bounds"
    # Distribution bounds reject rather than silently clip.
    spec = {
        "distributions": {
            "att.T": {
                "kind": "uniform",
                "low": -0.2,
                "high": 0.2,
                "bounds": [-0.01, 0.01],
            }
        }
    }
    with pytest.raises(MachineError) as exc2:
        realize_machine(design, spec, master_seed=4, machine_index=0)
    assert exc2.value.code == "machine_parameter_out_of_bounds"
    # Unknown parameter key is rejected.
    with pytest.raises(MachineError) as exc3:
        realize_machine(
            design, {"parameters": {"missing.theta": 0.1}}, master_seed=0, machine_index=0
        )
    assert exc3.value.code == "unknown_parameter"
    # Calibration conflicts cannot stack duplicate loss/efficiency terms.
    with pytest.raises(MachineError) as exc4:
        realize_machine(
            design,
            {
                "calibrations": {
                    "att.T": {"kind": "replacement", "value": 0.9, "version": "cal-1"},
                    "att.efficiency": {"kind": "correction", "value": 0.01, "independent": True},
                }
            },
            master_seed=0,
            machine_index=0,
        )
    assert exc4.value.code == "calibration_conflict"


def test_repeated_component_offsets_from_flattened_project_are_independent() -> None:
    import json
    from pathlib import Path

    from cvsim.tdm.hierarchy import flatten_project
    from cvsim.tdm.project_io import definition_hash, parse_project

    fixture = json.loads(
        (Path(__file__).resolve().parent / "fixtures" / "p4" / "two_path_v1.json").read_text(
            encoding="utf-8"
        )
    )
    definition = {
        "definition_id": "mzi_pkg",
        "version": 1,
        "instances": [
            {
                "id": "bs",
                "kind": "beamsplitter",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": -math.pi / 4, "phi": 0.0},
            },
            {
                "id": "ph",
                "kind": "phase",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": 0.2},
            },
        ],
        "connections": [
            {"id": "c1", "source": ["bs", "out0"], "target": ["ph", "in"]},
        ],
        "ports": [
            {
                "name": "in0",
                "direction": "in",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["bs", "in0"],
            },
            {
                "name": "in1",
                "direction": "in",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["bs", "in1"],
            },
            {
                "name": "out0",
                "direction": "out",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["ph", "out"],
            },
            {
                "name": "out1",
                "direction": "out",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["bs", "out1"],
            },
        ],
        "parameters": [
            {
                "name": "theta",
                "type": "real",
                "unit": "rad",
                "domain": {"kind": "finite"},
                "target": {"path": ["ph"], "field": "theta"},
            },
        ],
        "models": ["per_device"],
    }
    definition["content_hash"] = definition_hash(definition)
    project = {
        "schema": "optical_network_v2",
        "design_id": "p4-machine-proj",
        "revision": 1,
        "library_version": "1",
        "network": {
            "clock_period_s": fixture["network"]["clock_period_s"],
            "bases": fixture["network"]["bases"],
            "instances": [
                {
                    "id": "s",
                    "kind": "coherent",
                    "version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {"alpha": [0.2, 0.0]},
                },
                {
                    "id": "v",
                    "kind": "vacuum",
                    "version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {},
                },
                {
                    "id": "mzi_a",
                    "kind": "component",
                    "definition_id": "mzi_pkg",
                    "definition_version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {"theta": 0.2},
                },
                {
                    "id": "mzi_b",
                    "kind": "component",
                    "definition_id": "mzi_pkg",
                    "definition_version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {"theta": 0.4},
                },
                {
                    "id": "hda",
                    "kind": "homodyne",
                    "version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {"phi": 0.0},
                },
                {
                    "id": "hdb",
                    "kind": "homodyne",
                    "version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {"phi": 0.0},
                },
            ],
            "connections": [
                {"id": "c1", "source": ["s", "out"], "target": ["mzi_a", "in0"]},
                {"id": "c2", "source": ["v", "out"], "target": ["mzi_a", "in1"]},
                {"id": "c3", "source": ["mzi_a", "out0"], "target": ["hda", "in"]},
                {"id": "c4", "source": ["v", "out"], "target": ["mzi_b", "in1"]},
                {"id": "c5", "source": ["mzi_a", "out1"], "target": ["mzi_b", "in0"]},
                {"id": "c6", "source": ["mzi_b", "out0"], "target": ["hdb", "in"]},
            ],
            "external_ports": [],
        },
        "definitions": [definition],
        "layout": {
            "title": "machine",
            "nodes": {},
            "view": {"x": 0, "y": 0, "zoom": 1},
            "wires": {},
        },
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": fixture["run_defaults"],
    }
    flat = flatten_project(parse_project(project))
    phase_ids = [inst["id"] for inst in flat.design.instances if inst["kind"] == "phase"]
    assert len(phase_ids) == 2
    machine = realize_machine(
        flat.design,
        {
            "distributions": {
                f"{phase_id}.theta": {"kind": "normal", "mean": 0.0, "std": 0.05}
                for phase_id in phase_ids
            }
        },
        master_seed=21,
        machine_index=2,
    )
    values = resolve_parameters(machine, {}).records
    first, second = values[f"{phase_ids[0]}.theta"], values[f"{phase_ids[1]}.theta"]
    assert first["offset"] != second["offset"]
