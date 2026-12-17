"""P4A A2 tests: flattening, source map, boundary dependencies and isolation."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.errors import TdmError
from cvsim.tdm.hierarchy import flatten_project
from cvsim.tdm.network import network_fingerprint
from cvsim.tdm.network_io import build_network, parse_design
from cvsim.tdm.project_io import definition_hash, parse_project

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _port(
    name: str,
    direction: str,
    signal: str,
    endpoint: list[str],
    *,
    basis: str | None = "discrete_orthogonal",
) -> dict[str, Any]:
    return {
        "name": name,
        "direction": direction,
        "signal": signal,
        "basis": basis,
        "unit": "raw",
        "endpoint": endpoint,
    }


def _leaf(ident: str, kind: str, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": ident,
        "kind": kind,
        "version": 1,
        "basis": "discrete_orthogonal",
        "params": params,
    }


def _loop_definition(
    definition_id: str = "loop_pkg",
    *,
    version: int = 1,
    delay_slots: int = 3,
    theta: float = -math.pi / 4,
) -> dict[str, Any]:
    definition: dict[str, Any] = {
        "definition_id": definition_id,
        "version": version,
        "instances": [
            _leaf("bs", "beamsplitter", {"theta": theta, "phi": 0.0}),
            _leaf("dly", "delay", {"d": delay_slots}),
        ],
        "connections": [
            {"id": "loop_delay", "source": ["bs", "out1"], "target": ["dly", "in"]},
            {"id": "loop_back", "source": ["dly", "out"], "target": ["bs", "in1"]},
        ],
        "ports": [
            _port("in", "in", "optical", ["bs", "in0"]),
            _port("out", "out", "optical", ["bs", "out0"]),
        ],
        "parameters": [
            {
                "name": "theta",
                "type": "real",
                "unit": "rad",
                "domain": {"kind": "finite"},
                "target": {"path": ["bs"], "field": "theta"},
            },
            {
                "name": "delay_slots",
                "type": "integer",
                "unit": "slots",
                "domain": {"kind": "finite"},
                "target": {"path": ["dly"], "field": "d"},
            },
        ],
        "models": ["per_device", "mzi_equivalent"],
    }
    definition["content_hash"] = definition_hash(definition)
    return definition


def _component(
    ident: str,
    definition_id: str,
    version: int,
    params: dict[str, Any],
    physical_map: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": ident,
        "kind": "component",
        "definition_id": definition_id,
        "definition_version": version,
        "basis": "discrete_orthogonal",
        "params": params,
    }
    if physical_map is not None:
        item["physical_map"] = physical_map
    item.update(extra)
    return item


def _project(
    definitions: list[dict[str, Any]],
    instances: list[dict[str, Any]],
    connections: list[dict[str, Any]],
    *,
    observations: dict[str, Any] | None = None,
    layout: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = _fixture("two_path_v1.json")
    return {
        "schema": "optical_network_v2",
        "design_id": "hierarchy-test",
        "revision": 0,
        "library_version": "1",
        "network": {
            "clock_period_s": base["network"]["clock_period_s"],
            "bases": base["network"]["bases"],
            "instances": instances,
            "connections": connections,
            "external_ports": [],
        },
        "definitions": definitions,
        "layout": layout
        if layout is not None
        else {
            "title": "hierarchy-test",
            "nodes": {},
            "view": {"x": 0, "y": 0, "zoom": 1},
            "wires": {},
        },
        "observations": observations
        if observations is not None
        else {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": base["run_defaults"],
    }


def _loop_wrapped_project(*, physical_map: dict[str, Any] | None = None) -> dict[str, Any]:
    return _project(
        [_loop_definition()],
        instances=[
            _leaf("src", "coherent", {"alpha": [0.7, 0.0]}),
            _component(
                "pkg",
                "loop_pkg",
                1,
                {"theta": -math.pi / 4, "delay_slots": 3},
                physical_map if physical_map is not None else {"bs": "bs", "dly": "dly"},
            ),
            _leaf("hd", "homodyne", {"phi": 0.0}),
        ],
        connections=[
            {"id": "w0", "source": ["src", "out"], "target": ["pkg", "in"]},
            {"id": "w1", "source": ["pkg", "out"], "target": ["hd", "in"]},
        ],
    )


def _run_sample(design: Any, *, seed: int = 11, slots: int = 7) -> list[dict[str, Any]]:
    from cvsim.lab.network_run import iter_run, prepare_run

    prepared = prepare_run(
        design,
        {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": slots,
            "history": "full",
            "seed": seed,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
        },
    )
    records: list[dict[str, Any]] = []
    for update in iter_run(prepared):
        if update.event == "slot":
            records.extend(update.records)
    return records


def test_wrap_preserves_measurement_keys() -> None:
    reference = parse_design(_fixture("two_path_v1.json"))
    project = parse_project(_loop_wrapped_project())
    flat = flatten_project(project)
    flat_design = flat.design

    ref_network = build_network(reference)
    flat_network = build_network(flat_design)
    assert network_fingerprint(flat_network) == network_fingerprint(ref_network)
    assert compile_network(flat_network).version == compile_network(ref_network).version

    ref_runs = _run_sample(reference)
    flat_runs = _run_sample(flat_design)
    assert [r["instance"] for r in ref_runs] == [r["instance"] for r in flat_runs]
    assert all(r["instance"] == "hd" for r in flat_runs)
    assert [r["slot"] for r in flat_runs] == [r["slot"] for r in ref_runs]
    assert [r["value"] for r in flat_runs] == pytest.approx(
        [r["value"] for r in ref_runs], abs=1e-12
    )
    # Source map traces back to the definition version and original leaf.
    trace = flat.source_map.trace_event("bs")
    assert trace is not None
    assert trace["path"] == ["pkg", "bs"]
    assert trace["original_leaf_id"] == "bs"
    assert trace["definition_stack"] == [["loop_pkg", 1]]
    # Parameter provenance records binding source from the component instance.
    theta_source = next(
        item
        for item in flat.parameter_sources
        if item["physical_id"] == "bs" and item["field"] == "theta"
    )
    assert theta_source["source"] == "parameter_binding"
    assert theta_source["parameter"] == "theta"
    delay_source = next(
        item
        for item in flat.parameter_sources
        if item["physical_id"] == "dly" and item["field"] == "d"
    )
    assert delay_source["source"] == "parameter_binding"
    assert delay_source["parameter"] == "delay_slots"
    assert flat.expansion["expanded_instances"] == 4


def test_port_dependency_reports_direct_and_three_slot_paths() -> None:
    project = parse_project(_loop_wrapped_project())
    flat = flatten_project(project)
    dependencies = [
        item
        for item in flat.port_dependencies
        if item.instance_path == "pkg" and item.input_port == "in" and item.output_port == "out"
    ]
    assert len(dependencies) == 1
    dep = dependencies[0]
    delays = sorted({path["delay_slots"] for path in dep.paths})
    assert delays == [0, 3]
    assert dep.direct is True
    assert dep.earliest_delay_slots == 0
    assert any(path["delay_slots"] == 0 and path["direct"] for path in dep.paths)
    assert any(path["delay_slots"] == 3 and not path["direct"] for path in dep.paths)


def test_two_instances_have_disjoint_state() -> None:
    definition = _loop_definition("loop_pkg")
    project_raw = _project(
        [definition],
        instances=[
            _leaf("src1", "coherent", {"alpha": [1.0, 0.0]}),
            _leaf("src2", "coherent", {"alpha": [0.0, 0.0]}),
            _component(
                "pkg1",
                "loop_pkg",
                1,
                {"theta": -math.pi / 4, "delay_slots": 3},
                {"bs": "p1_bs", "dly": "p1_dly"},
            ),
            _component(
                "pkg2",
                "loop_pkg",
                1,
                {"theta": -math.pi / 4, "delay_slots": 3},
                {"bs": "p2_bs", "dly": "p2_dly"},
            ),
            _leaf("hd1", "homodyne", {"phi": 0.0}),
            _leaf("hd2", "homodyne", {"phi": 0.0}),
        ],
        connections=[
            {"id": "a0", "source": ["src1", "out"], "target": ["pkg1", "in"]},
            {"id": "a1", "source": ["pkg1", "out"], "target": ["hd1", "in"]},
            {"id": "b0", "source": ["src2", "out"], "target": ["pkg2", "in"]},
            {"id": "b1", "source": ["pkg2", "out"], "target": ["hd2", "in"]},
        ],
    )
    project = parse_project(project_raw)
    flat = flatten_project(project)
    flat_ids = {inst["id"] for inst in flat.design.instances}
    assert {"p1_bs", "p1_dly", "p2_bs", "p2_dly"}.issubset(flat_ids)
    # Same definition origin expands to two distinct physical identities.
    assert set(flat.source_map.flat_ids_for_origin("bs", [("loop_pkg", 1)])) == {
        "p1_bs",
        "p2_bs",
    }
    assert set(flat.source_map.flat_ids_for_origin("dly")) >= {"p1_dly", "p2_dly"}
    # No queue/state sharing: the plan contains separate delay instances.
    plan = compile_network(build_network(flat.design))
    assert set(plan.delays) == {"p1_dly", "p2_dly"}
    # Reopen keeps the pinned identities.
    reopened = project_raw
    reopened["network"]["instances"] = copy.deepcopy(project_raw["network"]["instances"])
    flat_again = flatten_project(parse_project(reopened))
    assert {inst["id"] for inst in flat_again.design.instances} == flat_ids
    # Asymmetric excitation: only copy 1 carries a coherent input.
    ref = _project(
        [_loop_definition()],
        instances=[
            _leaf("src1", "coherent", {"alpha": [1.0, 0.0]}),
            _leaf("src2", "coherent", {"alpha": [0.0, 0.0]}),
            _component(
                "pkg1",
                "loop_pkg",
                1,
                {"theta": -math.pi / 4, "delay_slots": 3},
                {"bs": "p1_bs", "dly": "p1_dly"},
            ),
            _component(
                "pkg2",
                "loop_pkg",
                1,
                {"theta": -math.pi / 4, "delay_slots": 3},
                {"bs": "p2_bs", "dly": "p2_dly"},
            ),
            _leaf("hd1", "homodyne", {"phi": 0.0}),
            _leaf("hd2", "homodyne", {"phi": 0.0}),
        ],
        connections=[
            {"id": "a0", "source": ["src1", "out"], "target": ["pkg1", "in"]},
            {"id": "a1", "source": ["pkg1", "out"], "target": ["hd1", "in"]},
            {"id": "b0", "source": ["src2", "out"], "target": ["pkg2", "in"]},
            {"id": "b1", "source": ["pkg2", "out"], "target": ["hd2", "in"]},
        ],
        observations={
            "targets": [
                {
                    "name": "m1",
                    "unit": "raw",
                    "terms": [{"instance": "hd1", "port": "out", "offset": 0, "weight": 1.0}],
                },
                {
                    "name": "m2",
                    "unit": "raw",
                    "terms": [{"instance": "hd2", "port": "out", "offset": 0, "weight": 1.0}],
                },
            ],
            "start_slot": None,
            "xingqi": None,
        },
    )
    from cvsim.lab.network_run import iter_run, prepare_run

    flat_obs = flatten_project(parse_project(ref))
    prepared = prepare_run(
        flat_obs.design,
        {
            "mode": "theory",
            "warmup_slots": 0,
            "acquisition_slots": 1,
            "history": "bounded",
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    means: dict[str, float] = {}
    for update in iter_run(prepared):
        for result in update.moment_results:
            if result.get("valid"):
                means = dict(zip(result["target_names"], result["mean"], strict=False))
    assert abs(means["m1"]) > 0.05
    assert abs(means["m2"]) < 1e-12


def test_readout_and_observations_cross_boundary() -> None:
    detector_def: dict[str, Any] = {
        "definition_id": "det_pkg",
        "version": 1,
        "instances": [
            _leaf("hy", "homodyne", {"phi": 0.0}),
        ],
        "connections": [],
        "ports": [
            _port("in", "in", "optical", ["hy", "in"]),
            _port("out", "out", "classical", ["hy", "out"], basis=None),
        ],
        "parameters": [],
        "models": ["per_device"],
    }
    detector_def["content_hash"] = definition_hash(detector_def)
    readout = {
        "$readout": {
            "instance": "det",
            "port": "out",
            "gain": 2.0,
            "offset": 0.0,
            "visible_after": 0,
            "control_delay": 1,
            "initial": 0.0,
        }
    }
    project_raw = _project(
        [detector_def],
        instances=[
            _leaf("y_src", "coherent", {"alpha": [0.4 / math.sqrt(2.0), 0.0]}),
            _component("det", "det_pkg", 1, {}, {"hy": "hy"}),
            _leaf("i_src", "coherent", {"alpha": [0.0, 1.0]}),
            _leaf("hd_i", "homodyne", {"phi": readout}),
        ],
        connections=[
            {"id": "y0", "source": ["y_src", "out"], "target": ["det", "in"]},
            {"id": "i0", "source": ["i_src", "out"], "target": ["hd_i", "in"]},
        ],
        observations={
            "targets": [
                {
                    "name": "y",
                    "unit": "raw",
                    "terms": [{"instance": "det", "port": "out", "offset": 0, "weight": 1.0}],
                }
            ],
            "start_slot": None,
            "xingqi": {
                "roles": {"A": "det", "B": None, "C": None, "D": None},
                "readout_offset": 128,
            },
        },
    )
    project = parse_project(project_raw)
    flat = flatten_project(project)
    by_id = {inst["id"]: inst for inst in flat.design.instances}
    hd_phi = by_id["hd_i"]["params"]["phi"]
    assert hd_phi["$readout"]["instance"] == "hy"
    assert hd_phi["$readout"]["port"] == "out"
    assert hd_phi["$readout"]["gain"] == 2.0
    assert hd_phi["$readout"]["control_delay"] == 1
    terms = flat.design.observations["targets"][0]["terms"]
    assert terms[0]["instance"] == "hy"
    assert flat.design.observations["xingqi"]["roles"]["A"] == "hy"
    assert flat.design.observations["xingqi"]["roles"]["B"] is None

    # Unwrapped reference equivalent uses the physical leaf identities directly.
    reference_raw = _fixture("two_path_v1.json")
    reference_raw["network"]["instances"] = [
        _leaf("y_src", "coherent", {"alpha": [0.4 / math.sqrt(2.0), 0.0]}),
        _leaf("hy", "homodyne", {"phi": 0.0}),
        _leaf("i_src", "coherent", {"alpha": [0.0, 1.0]}),
        _leaf(
            "hd_i",
            "homodyne",
            {
                "phi": {
                    "$readout": {
                        "instance": "hy",
                        "port": "out",
                        "gain": 2.0,
                        "offset": 0.0,
                        "visible_after": 0,
                        "control_delay": 1,
                        "initial": 0.0,
                    }
                }
            },
        ),
    ]
    reference_raw["network"]["connections"] = [
        {"id": "c0", "source": ["y_src", "out"], "target": ["hy", "in"]},
        {"id": "c1", "source": ["i_src", "out"], "target": ["hd_i", "in"]},
    ]
    reference_raw["layout"] = {
        "title": "ref",
        "nodes": {},
        "view": {"x": 0, "y": 0, "zoom": 1},
        "wires": {},
    }
    reference_raw["observations"] = {
        "targets": [
            {
                "name": "y",
                "unit": "raw",
                "terms": [{"instance": "hy", "port": "out", "offset": 0, "weight": 1.0}],
            }
        ],
        "start_slot": None,
        "xingqi": {
            "roles": {"A": "hy", "B": None, "C": None, "D": None},
            "readout_offset": 128,
        },
    }
    run_raw = copy.deepcopy(project_raw)
    run_raw["observations"]["xingqi"] = None
    run_flat = flatten_project(parse_project(run_raw))
    reference_raw["observations"]["xingqi"] = None
    reference = parse_design(reference_raw)
    assert network_fingerprint(build_network(flat.design)) == network_fingerprint(
        build_network(reference)
    )
    assert (
        compile_network(build_network(flat.design)).version
        == compile_network(build_network(reference)).version
    )
    flat_records = _run_sample(run_flat.design, seed=5, slots=6)
    ref_records = _run_sample(reference, seed=5, slots=6)
    assert {r["instance"] for r in flat_records} == {"hy", "hd_i"}
    assert [r["instance"] for r in flat_records] == [r["instance"] for r in ref_records]
    assert [r["value"] for r in flat_records] == pytest.approx(
        [r["value"] for r in ref_records], abs=1e-12
    )


def test_feedback_through_component_matches_reference() -> None:
    sensor_def: dict[str, Any] = {
        "definition_id": "sensor_pkg",
        "version": 1,
        "instances": [
            _leaf("y_src", "coherent", {"alpha": [0.4 / math.sqrt(2.0), 0.0]}),
            _leaf("hy", "homodyne", {"phi": 0.0}),
        ],
        "connections": [{"id": "s0", "source": ["y_src", "out"], "target": ["hy", "in"]}],
        "ports": [
            _port("out", "out", "classical", ["hy", "out"], basis=None),
        ],
        "parameters": [],
        "models": ["per_device"],
    }
    sensor_def["content_hash"] = definition_hash(sensor_def)
    project_raw = _project(
        [sensor_def],
        instances=[
            _component("sensor", "sensor_pkg", 1, {}, {"y_src": "sens_src", "hy": "hy"}),
            _leaf("i_src", "coherent", {"alpha": [0.0, 1.0]}),
            _leaf(
                "hd_i",
                "homodyne",
                {
                    "phi": {
                        "$readout": {
                            "instance": "sensor",
                            "port": "out",
                            "gain": 2.0,
                            "offset": 0.0,
                            "visible_after": 0,
                            "control_delay": 1,
                            "initial": 0.0,
                        }
                    }
                },
            ),
        ],
        connections=[
            {"id": "c0", "source": ["i_src", "out"], "target": ["hd_i", "in"]},
        ],
    )
    flat = flatten_project(parse_project(project_raw))
    by_id = {inst["id"]: inst for inst in flat.design.instances}
    assert by_id["hd_i"]["params"]["phi"]["$readout"]["instance"] == "hy"
    assert flat.source_map.trace_event("sens_src")["path"] == ["sensor", "y_src"]
    # Equivalent flat network reference.
    reference_raw = _fixture("flat_v1.json")
    reference_raw["network"]["instances"] = [
        _leaf("sens_src", "coherent", {"alpha": [0.4 / math.sqrt(2.0), 0.0]}),
        _leaf("hy", "homodyne", {"phi": 0.0}),
        _leaf("i_src", "coherent", {"alpha": [0.0, 1.0]}),
        _leaf(
            "hd_i",
            "homodyne",
            {
                "phi": {
                    "$readout": {
                        "instance": "hy",
                        "port": "out",
                        "gain": 2.0,
                        "offset": 0.0,
                        "visible_after": 0,
                        "control_delay": 1,
                        "initial": 0.0,
                    }
                }
            },
        ),
    ]
    reference_raw["network"]["connections"] = [
        {"id": "r0", "source": ["sens_src", "out"], "target": ["hy", "in"]},
        {"id": "r1", "source": ["i_src", "out"], "target": ["hd_i", "in"]},
    ]
    reference_raw["layout"]["nodes"] = {}
    reference = parse_design(reference_raw)
    assert network_fingerprint(build_network(flat.design)) == network_fingerprint(
        build_network(reference)
    )
    flat_records = _run_sample(flat.design, seed=9, slots=6)
    ref_records = _run_sample(reference, seed=9, slots=6)
    assert [r["value"] for r in flat_records] == pytest.approx(
        [r["value"] for r in ref_records], abs=1e-12
    )


def test_illegal_zero_delay_cycle_and_legal_delay_feedback() -> None:
    # Internal three-slot delay loop is legal.
    flat = flatten_project(parse_project(_loop_wrapped_project()))
    compile_network(build_network(flat.design))

    # External zero-delay loop through a phase shift must be rejected.
    phase_def: dict[str, Any] = {
        "definition_id": "phase_pkg",
        "version": 1,
        "instances": [_leaf("ph", "phase", {"theta": 0.1})],
        "connections": [],
        "ports": [
            _port("in", "in", "optical", ["ph", "in"]),
            _port("out", "out", "optical", ["ph", "out"]),
        ],
        "parameters": [],
        "models": ["per_device"],
    }
    phase_def["content_hash"] = definition_hash(phase_def)
    raw = _project(
        [phase_def],
        instances=[
            _leaf("src", "coherent", {"alpha": [0.5, 0.0]}),
            _component("pkg", "phase_pkg", 1, {}, {"ph": "ph"}),
            _leaf("bs", "beamsplitter", {"theta": -math.pi / 4, "phi": 0.0}),
            _leaf("hd", "homodyne", {"phi": 0.0}),
        ],
        connections=[
            {"id": "w0", "source": ["src", "out"], "target": ["bs", "in0"]},
            {"id": "w1", "source": ["bs", "out0"], "target": ["pkg", "in"]},
            {"id": "w2", "source": ["pkg", "out"], "target": ["hd", "in"]},
            {"id": "w3", "source": ["bs", "out1"], "target": ["bs", "in1"]},
        ],
    )
    flat_cycle = flatten_project(parse_project(raw))
    with pytest.raises(TdmError):
        compile_network(build_network(flat_cycle.design))

    # Adding a three-slot external delay in the loop is legal.
    raw["network"]["instances"].append(_leaf("ext_dly", "delay", {"d": 3}))
    raw["network"]["connections"] = [
        {"id": "w0", "source": ["src", "out"], "target": ["bs", "in0"]},
        {"id": "w1", "source": ["bs", "out0"], "target": ["hd", "in"]},
        {"id": "w2", "source": ["bs", "out1"], "target": ["pkg", "in"]},
        {"id": "w3", "source": ["pkg", "out"], "target": ["ext_dly", "in"]},
        {"id": "w4", "source": ["ext_dly", "out"], "target": ["bs", "in1"]},
    ]
    flat_legal = flatten_project(parse_project(raw))
    plan = compile_network(build_network(flat_legal.design))
    assert plan.delays == {"ext_dly": 3}


def test_layout_movement_does_not_change_fingerprint_but_loss_does() -> None:
    base_raw = _loop_wrapped_project()
    base_flat = flatten_project(parse_project(base_raw))
    moved_raw = copy.deepcopy(base_raw)
    moved_raw["layout"]["nodes"] = {
        "src": {"name": "renamed", "x": 900, "y": -200},
        "hd": {"name": "moved", "x": 1200, "y": 50},
        "pkg": {"name": "folded", "x": 500, "y": 500},
    }
    moved_flat = flatten_project(parse_project(moved_raw))
    assert network_fingerprint(build_network(base_flat.design)) == network_fingerprint(
        build_network(moved_flat.design)
    )
    # Changing an internal loss parameter changes the physical plan.
    loss_def: dict[str, Any] = {
        "definition_id": "lossy_phase",
        "version": 1,
        "instances": [
            _leaf("ph", "phase", {"theta": 0.2}),
            _leaf("loss", "loss", {"T": 0.95}),
        ],
        "connections": [{"id": "c0", "source": ["ph", "out"], "target": ["loss", "in"]}],
        "ports": [
            _port("in", "in", "optical", ["ph", "in"]),
            _port("out", "out", "optical", ["loss", "out"]),
        ],
        "parameters": [
            {
                "name": "T",
                "type": "real",
                "unit": "transmissivity",
                "domain": {"kind": "finite"},
                "target": {"path": ["loss"], "field": "T"},
            }
        ],
        "models": ["per_device"],
    }
    loss_def["content_hash"] = definition_hash(loss_def)

    def flat_for(T: float) -> Any:
        raw = _project(
            [loss_def],
            instances=[
                _leaf("src", "coherent", {"alpha": [0.5, 0.0]}),
                _component("pkg", "lossy_phase", 1, {"T": T}, {"ph": "ph", "loss": "loss"}),
                _leaf("hd", "homodyne", {"phi": 0.0}),
            ],
            connections=[
                {"id": "w0", "source": ["src", "out"], "target": ["pkg", "in"]},
                {"id": "w1", "source": ["pkg", "out"], "target": ["hd", "in"]},
            ],
        )
        return flatten_project(parse_project(raw))

    flat_95 = flat_for(0.95)
    flat_90 = flat_for(0.9)
    assert network_fingerprint(build_network(flat_95.design)) != network_fingerprint(
        build_network(flat_90.design)
    )
    assert flat_95.port_dependencies[0].direct is True
    assert flat_95.port_dependencies[0].earliest_delay_slots == 0


def test_definition_recursion_rejected_before_flattening() -> None:
    direct: dict[str, Any] = {
        "definition_id": "loop",
        "version": 1,
        "instances": [_component("self", "loop", 1, {})],
        "connections": [],
        "ports": [],
        "parameters": [],
        "models": ["per_device"],
    }
    direct["content_hash"] = definition_hash(direct)
    with pytest.raises(Exception) as exc:
        parse_project(_project([direct], [], []))
    assert getattr(exc.value, "code", None) == "definition_recursion"


def test_prepare_project_run_exposes_identity_and_sources() -> None:
    from cvsim.lab.network_run import PreparedRun
    from cvsim.lab.project_run import prepare_project_run, summarize_prepared_project
    from cvsim.tdm.project_io import ProjectFlattenError

    project = parse_project(_loop_wrapped_project())
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "bounded",
        "seed": 3,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
    }
    prepared = prepare_project_run(project, settings)
    assert isinstance(prepared.prepared, PreparedRun)
    assert prepared.project is project
    summary = summarize_prepared_project(prepared)
    assert summary["project_identity"] == prepared.identity
    assert summary["expansion"]["expanded_instances"] == 4
    assert summary["model_choices"]["pkg"]["actual_model"] == "per_device"
    assert "events" in summary["source_map"]
    assert (
        summary["setting_identities"][0]["plan_version"]
        == prepared.prepared.setting_runs[0].plan_version
    )
    assert summary["diagnostics"] == []

    # Overrides flow through bindings and change the prepared identity.
    changed = prepare_project_run(
        project,
        settings,
        overrides={"pkg": {"delay_slots": 5}},
    )
    assert changed.identity != prepared.identity
    dly = next(
        item
        for item in changed.flat.parameter_sources
        if item["physical_id"] == "dly" and item["field"] == "d"
    )
    assert dly["value"] == 5
    assert dly["source"] == "parameter_binding"
    assert changed.prepared.fingerprint != prepared.prepared.fingerprint

    # Unbound drafts are rejected before any run allocation.
    draft_raw = copy.deepcopy(_loop_wrapped_project())
    draft_raw["network"]["instances"][1]["params"] = {}
    draft = parse_project(draft_raw)
    with pytest.raises(ProjectFlattenError) as excinfo:
        prepare_project_run(draft, settings)
    assert excinfo.value.code == "unbound_parameters"
