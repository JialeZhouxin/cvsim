"""P4A A1 tests: versioned project file layer with composite definitions."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.tdm import project_io
from cvsim.tdm.network_io import dump_design, parse_design
from cvsim.tdm.project_io import (
    PROJECT_SCHEMA,
    ProjectDesignError,
    definition_hash,
    dump_project,
    from_flat,
    parse_project,
    project_draft_issues,
    project_to_flat_design,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _phase_def(definition_id: str = "phase_pkg", version: int = 1) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "definition_id": definition_id,
        "version": version,
        "instances": [
            {
                "id": "ph",
                "kind": "phase",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": 0.25},
            }
        ],
        "connections": [],
        "ports": [
            {
                "name": "in",
                "direction": "in",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["ph", "in"],
                "capacity": 1,
                "time_reference": {"clock": "network", "offset_slots": 0},
            },
            {
                "name": "out",
                "direction": "out",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["ph", "out"],
                "capacity": 1,
                "time_reference": {"clock": "network", "offset_slots": 0},
            },
        ],
        "parameters": [
            {
                "name": "theta",
                "type": "real",
                "unit": "rad",
                "domain": {"kind": "finite"},
                "target": {"path": ["ph"], "field": "theta"},
                "conversion": {"kind": "identity"},
            }
        ],
        "models": ["per_device"],
    }
    raw["content_hash"] = definition_hash(raw)
    return raw


def _component_instance(
    ident: str,
    definition_id: str = "phase_pkg",
    version: int = 1,
    params: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": ident,
        "kind": "component",
        "definition_id": definition_id,
        "definition_version": version,
        "basis": "discrete_orthogonal",
        "params": {"theta": 0.25} if params is None else params,
        **extra,
    }


def _project_v2(
    definitions: list[dict[str, Any]],
    instances: list[dict[str, Any]] | None = None,
    connections: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    base = _load("two_path_v1.json")
    if instances is None:
        instances = [
            {
                "id": "src",
                "kind": "coherent",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"alpha": [0.5, 0.0]},
            },
            _component_instance("pkg"),
            {
                "id": "hd",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
        ]
        connections = [
            {"id": "w0", "source": ["src", "out"], "target": ["pkg", "in"]},
            {"id": "w1", "source": ["pkg", "out"], "target": ["hd", "in"]},
        ]
    return {
        "schema": PROJECT_SCHEMA,
        "design_id": "v2-test",
        "revision": 1,
        "library_version": "1",
        "network": {
            "clock_period_s": base["network"]["clock_period_s"],
            "bases": base["network"]["bases"],
            "instances": instances,
            "connections": connections if connections is not None else [],
            "external_ports": [],
        },
        "definitions": definitions,
        "layout": {
            "title": "v2-test",
            "nodes": {
                str(inst["id"]): {"name": str(inst["id"]), "x": 0, "y": 0} for inst in instances
            },
            "view": {"x": 0, "y": 0, "zoom": 1},
            "wires": {},
        },
        "observations": base["observations"],
        "run_defaults": base["run_defaults"],
    }


def test_flat_v1_unchanged() -> None:
    raw = _load("flat_v1.json")
    project = parse_project(raw)
    assert dump_project(project) == dump_design(parse_design(raw))
    again = from_flat(parse_design(raw))
    assert dump_project(again) == dump_project(project)
    # v1 parsing keeps strict unknown-field behaviour.
    bad = copy.deepcopy(raw)
    bad["unexpected"] = 1
    with pytest.raises(ProjectDesignError) as excinfo:
        parse_project(bad)
    assert excinfo.value.code == "unsupported_field"
    assert excinfo.value.path == "unexpected"


def test_nested_package_roundtrip() -> None:
    inner = _phase_def("inner_pkg", 1)
    outer: dict[str, Any] = {
        "definition_id": "outer_pkg",
        "version": 1,
        "instances": [
            {
                "id": "sub",
                "kind": "component",
                "definition_id": "inner_pkg",
                "definition_version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": 0.25},
                "physical_map": {"ph": "inner_ph_0"},
            },
            {
                "id": "ph2",
                "kind": "phase",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": 0.1},
            },
        ],
        "connections": [{"id": "wi", "source": ["sub", "out"], "target": ["ph2", "in"]}],
        "ports": [
            {
                "name": "in",
                "direction": "in",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["sub", "in"],
            },
            {
                "name": "out",
                "direction": "out",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["ph2", "out"],
            },
        ],
        "parameters": [
            {
                "name": "theta",
                "type": "real",
                "unit": "rad",
                "domain": {"kind": "finite"},
                "target": {"path": ["sub"], "field": "theta"},
            },
            {
                "name": "theta2",
                "type": "real",
                "unit": "rad",
                "domain": {"kind": "finite"},
                "target": {"path": ["ph2"], "field": "theta"},
            },
        ],
        "models": ["per_device", "mzi_equivalent"],
    }
    outer["content_hash"] = definition_hash(outer)
    raw = _project_v2(
        [inner, outer],
        instances=[
            {
                "id": "src",
                "kind": "coherent",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"alpha": [0.5, 0.0]},
            },
            _component_instance(
                "pkg",
                "outer_pkg",
                1,
                {"theta": 0.3, "theta2": 0.4},
                physical_map={"sub": {"ph": "inner_ph_0"}, "ph2": "ph2"},
            ),
            {
                "id": "hd",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
        ],
        connections=[
            {"id": "w0", "source": ["src", "out"], "target": ["pkg", "in"]},
            {"id": "w1", "source": ["pkg", "out"], "target": ["hd", "in"]},
        ],
    )
    project = parse_project(raw)
    dumped = dump_project(project)
    assert dumped["schema"] == PROJECT_SCHEMA
    assert [d["definition_id"] for d in dumped["definitions"]] == ["inner_pkg", "outer_pkg"]
    again = parse_project(dumped)
    assert dump_project(again) == dumped
    # Deep freeze: mutating the original input or dumped copy cannot leak in.
    raw["network"]["instances"][1]["params"]["theta"] = -99
    assert project.instances[1]["params"]["theta"] == 0.3
    with pytest.raises(TypeError):
        project.instances[1]["params"]["theta"] = 1.0  # type: ignore[index]
    flat = project_to_flat_design(project)
    # Nested leaf physical ids are pinned, not re-derived from paths.
    assert {inst["id"] for inst in flat.instances} == {"src", "inner_ph_0", "ph2", "hd"}


def test_definition_revision_is_pinned() -> None:
    v1 = _phase_def("phase_pkg", 1)
    v2 = _phase_def("phase_pkg", 2)
    v2["instances"][0]["params"]["theta"] = 0.5
    v2["content_hash"] = definition_hash(v2)
    raw = _project_v2(
        [v1, v2],
        instances=[
            {
                "id": "src",
                "kind": "coherent",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"alpha": [0.5, 0.0]},
            },
            _component_instance("pkg_a", "phase_pkg", 1, {"theta": 0.1}),
            _component_instance("pkg_b", "phase_pkg", 2, {"theta": 0.4}),
            {
                "id": "hd_a",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
            {
                "id": "hd_b",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
        ],
        connections=[
            {"id": "wa0", "source": ["src", "out"], "target": ["pkg_a", "in"]},
            {"id": "wa1", "source": ["pkg_a", "out"], "target": ["hd_a", "in"]},
            {"id": "wb0", "source": ["pkg_b", "out"], "target": ["hd_b", "in"]},
            {"id": "wb1", "source": ["src", "out"], "target": ["pkg_b", "in"]},
        ],
    )
    project = parse_project(raw)
    flat = project_to_flat_design(project)
    by_id = {inst["id"]: inst for inst in flat.instances}
    assert {"pkg_a_ph", "pkg_b_ph"}.issubset(by_id)
    assert by_id["pkg_a_ph"]["params"]["theta"] == 0.1
    assert by_id["pkg_b_ph"]["params"]["theta"] == 0.4
    # Same definition id at two versions yields distinct content hashes.
    defs = project.definition_map()
    assert defs[("phase_pkg", 1)].content_hash != defs[("phase_pkg", 2)].content_hash
    # Same version with different content is rejected.
    clash = _phase_def("phase_pkg", 1)
    clash["instances"][0]["params"]["theta"] = 9.0
    clash["content_hash"] = definition_hash(clash)
    raw_clash = _project_v2([v1, clash])
    with pytest.raises(ProjectDesignError) as excinfo:
        parse_project(raw_clash)
    assert excinfo.value.code == "duplicate_definition_version"
    # Tampered hash is rejected with a field path.
    tampered = copy.deepcopy(v1)
    tampered["instances"][0]["params"]["theta"] = 1.5
    bad_raw = _project_v2([tampered])
    with pytest.raises(ProjectDesignError) as excinfo2:
        parse_project(bad_raw)
    assert excinfo2.value.code == "definition_hash_mismatch"
    assert "definitions" in excinfo2.value.path


def test_partial_draft_is_not_runnable() -> None:
    raw = _project_v2(
        [_phase_def()],
        instances=[
            {
                "id": "src",
                "kind": "coherent",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"alpha": [0.5, 0.0]},
            },
            _component_instance("pkg", "phase_pkg", 1, {}),
            {
                "id": "hd",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
        ],
        connections=[
            {"id": "w0", "source": ["src", "out"], "target": ["pkg", "in"]},
            {"id": "w1", "source": ["pkg", "out"], "target": ["hd", "in"]},
        ],
    )
    project = parse_project(raw)
    issues = project_draft_issues(project)
    assert any(item["code"] == "unbound_parameter" for item in issues)
    path = next(item["path"] for item in issues if item["code"] == "unbound_parameter")
    assert path.endswith("params.theta")
    dumped = dump_project(project)
    assert parse_project(dumped).instances[1]["params"] == {}
    with pytest.raises(project_io.ProjectFlattenError) as excinfo:
        project_to_flat_design(project)
    assert excinfo.value.code == "unbound_parameters"
    assert excinfo.value.details["unbound"]


@pytest.mark.parametrize(
    "mutator,code,path_fragment",
    [
        (
            lambda raw: raw["network"]["instances"].__setitem__(
                1, {**raw["network"]["instances"][1], "bogus": 1}
            ),
            "unsupported_field",
            "bogus",
        ),
        (
            lambda raw: raw["network"]["instances"].append({**raw["network"]["instances"][1]}),
            "duplicate_instance_id",
            "instances",
        ),
        (
            lambda raw: raw["network"]["instances"][1]["params"].__setitem__("theta", "bad"),
            "invalid_parameter_type",
            "params.theta",
        ),
        (
            lambda raw: raw["network"]["instances"][1]["params"].__setitem__(
                "theta", {"value": 0.2, "unit": "deg"}
            ),
            "unit_mismatch",
            "params.theta",
        ),
        (
            lambda raw: raw["definitions"][0]["parameters"][0].__setitem__("unit", "deg"),
            "unit_mismatch",
            "parameters",
        ),
    ],
)
def test_invalid_fields_report_paths(mutator, code, path_fragment) -> None:
    raw = _project_v2([_phase_def()])
    mutator(raw)
    with pytest.raises(ProjectDesignError) as excinfo:
        parse_project(raw)
    assert excinfo.value.code == code
    assert path_fragment in excinfo.value.path
    diag = excinfo.value.to_diagnostic()
    assert diag["code"] == code


def test_direct_and_indirect_recursion_rejected() -> None:
    direct: dict[str, Any] = {
        "definition_id": "loop",
        "version": 1,
        "instances": [_component_instance("self", "loop", 1)],
        "connections": [],
        "ports": [],
        "parameters": [],
        "models": ["per_device"],
    }
    direct["content_hash"] = definition_hash(direct)
    raw = _project_v2([direct])
    with pytest.raises(ProjectDesignError) as excinfo:
        parse_project(raw)
    assert excinfo.value.code == "definition_recursion"

    a: dict[str, Any] = {
        "definition_id": "a",
        "version": 1,
        "instances": [_component_instance("b", "b", 1)],
        "connections": [],
        "ports": [],
        "parameters": [],
        "models": ["per_device"],
    }
    b: dict[str, Any] = {
        "definition_id": "b",
        "version": 1,
        "instances": [_component_instance("a", "a", 1)],
        "connections": [],
        "ports": [],
        "parameters": [],
        "models": ["per_device"],
    }
    a["content_hash"] = definition_hash(a)
    b["content_hash"] = definition_hash(b)
    with pytest.raises(ProjectDesignError) as excinfo2:
        parse_project(_project_v2([a, b]))
    assert excinfo2.value.code == "definition_recursion"


def test_reuse_and_same_name_different_paths_allowed() -> None:
    inner = _phase_def("phase_pkg", 1)
    outer: dict[str, Any] = {
        "definition_id": "pair_pkg",
        "version": 1,
        "instances": [
            {
                **_component_instance("left", "phase_pkg", 1, {"theta": 0.2}),
                "physical_map": {"ph": "L"},
            },
            {
                **_component_instance("right", "phase_pkg", 1, {"theta": 0.3}),
                "physical_map": {"ph": "R"},
            },
        ],
        "connections": [{"id": "wl", "source": ["left", "out"], "target": ["right", "in"]}],
        "ports": [
            {
                "name": "in",
                "direction": "in",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["left", "in"],
            },
            {
                "name": "out",
                "direction": "out",
                "signal": "optical",
                "basis": "discrete_orthogonal",
                "unit": "raw",
                "endpoint": ["right", "out"],
            },
        ],
        "parameters": [],
        "models": ["per_device"],
    }
    outer["content_hash"] = definition_hash(outer)
    raw = _project_v2(
        [inner, outer],
        instances=[
            {
                "id": "src",
                "kind": "coherent",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"alpha": [0.5, 0.0]},
            },
            {
                **_component_instance("pkg1", "pair_pkg", 1, {}),
                "physical_map": {"left": {"ph": "p1l"}, "right": {"ph": "p1r"}},
            },
            {
                **_component_instance("pkg2", "pair_pkg", 1, {}),
                "physical_map": {"left": {"ph": "p2l"}, "right": {"ph": "p2r"}},
            },
            {
                "id": "hd1",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
            {
                "id": "hd2",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
        ],
        connections=[
            {"id": "w0", "source": ["src", "out"], "target": ["pkg1", "in"]},
            {"id": "w1", "source": ["pkg1", "out"], "target": ["hd1", "in"]},
            {"id": "w2", "source": ["src", "out"], "target": ["pkg2", "in"]},
            {"id": "w3", "source": ["pkg2", "out"], "target": ["hd2", "in"]},
        ],
    )
    project = parse_project(raw)
    flat = project_to_flat_design(project)
    ids = {inst["id"] for inst in flat.instances}
    assert {"p1l", "p1r", "p2l", "p2r"}.issubset(ids)


def test_lossy_downgrade_rejected() -> None:
    raw = _project_v2([_phase_def()])
    project = parse_project(raw)
    with pytest.raises(ProjectDesignError) as excinfo:
        project_io.downgrade_to_v1(project)
    assert excinfo.value.code == "lossy_downgrade"
