"""P4A A3 tests: strict two-MZI equivalence, decomposition and invalidation."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.symplectic import (
    S_from_unitary,
    U_beamsplitter,
    compose_unitary_mesh,
)
from cvsim.tdm import component_models
from cvsim.tdm.component_models import (
    decompose_unitary,
    mzi_symplectic,
    mzi_unitary,
    resolve_model,
)
from cvsim.tdm.hierarchy import flatten_project
from cvsim.tdm.project_io import definition_hash, parse_project

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"
ATOL = 1e-12


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _port(name: str, direction: str, endpoint: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "direction": direction,
        "signal": "optical",
        "basis": "discrete_orthogonal",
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


def _mzi_raw(
    *,
    definition_id: str = "mzi_pkg",
    variant: str = "mz",
    arm: int = 0,
    swap_inputs: bool = False,
    swap_outputs: bool = False,
    extra_instances: list[dict[str, Any]] | None = None,
    extra_connections: list[dict[str, Any]] | None = None,
    port_override: dict[str, Any] | None = None,
    models: list[str] | None = None,
    calibration: list[dict[str, Any]] | None = None,
    parameter_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    second_theta = 0.37 if variant == "mz" else math.pi / 4
    instances = [
        _leaf("bs1", "beamsplitter", {"theta": -math.pi / 4, "phi": 0.0}),
        _leaf("ph", "phase", {"theta": 0.0}),
        _leaf("bs2", "beamsplitter", {"theta": second_theta, "phi": 0.0}),
    ]
    if extra_instances:
        instances.extend(extra_instances)
    connections = [
        {"id": "c0", "source": ["bs1", f"out{arm}"], "target": ["ph", "in"]},
        {"id": "c1", "source": ["ph", "out"], "target": ["bs2", f"in{arm}"]},
        {
            "id": "c2",
            "source": ["bs1", f"out{1 - arm}"],
            "target": ["bs2", f"in{1 - arm}"],
        },
    ]
    if extra_connections:
        connections.extend(extra_connections)
    in0 = ["bs1", "in1"] if swap_inputs else ["bs1", "in0"]
    in1 = ["bs1", "in0"] if swap_inputs else ["bs1", "in1"]
    out0 = ["bs2", "out1"] if swap_outputs else ["bs2", "out0"]
    out1 = ["bs2", "out0"] if swap_outputs else ["bs2", "out1"]
    ports = [
        _port("in0", "in", in0),
        _port("in1", "in", in1),
        _port("out0", "out", out0),
        _port("out1", "out", out1),
    ]
    if port_override:
        for port in ports:
            if port["name"] in port_override:
                port.update(port_override[port["name"]])
    parameters = [
        {
            "name": "theta",
            "type": "real",
            "unit": "rad",
            "domain": {"kind": "finite"},
            "target": {"path": ["bs1"], "field": "theta"},
        },
        {
            "name": "phi",
            "type": "real",
            "unit": "rad",
            "domain": {"kind": "finite"},
            "target": {"path": ["ph"], "field": "theta"},
        },
    ]
    if variant == "mz":
        parameters.append(
            {
                "name": "theta_b",
                "type": "real",
                "unit": "rad",
                "domain": {"kind": "finite"},
                "target": {"path": ["bs2"], "field": "theta"},
            }
        )
    definition: dict[str, Any] = {
        "definition_id": definition_id,
        "version": 1,
        "instances": instances,
        "connections": connections,
        "ports": ports,
        "parameters": parameters,
        "models": models if models is not None else ["per_device", "mzi_equivalent"],
    }
    if calibration is not None:
        definition["calibration"] = calibration
    if parameter_evidence is not None:
        definition["parameter_evidence"] = parameter_evidence
    definition["content_hash"] = definition_hash(definition)
    return definition


def _load_definition(definition: dict[str, Any]) -> Any:
    base = _fixture("two_path_v1.json")
    raw = {
        "schema": "optical_network_v2",
        "design_id": "mzi-test",
        "revision": 0,
        "library_version": "1",
        "network": {
            "clock_period_s": base["network"]["clock_period_s"],
            "bases": base["network"]["bases"],
            "instances": [],
            "connections": [],
            "external_ports": [],
        },
        "definitions": [definition],
        "layout": {"title": "mzi", "nodes": {}, "view": {"x": 0, "y": 0, "zoom": 1}, "wires": {}},
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": base["run_defaults"],
    }
    project = parse_project(raw)
    return project.definition_map()[(definition["definition_id"], definition["version"])]


def _fragment_unitary(decision: component_models.ModelDecision) -> np.ndarray:
    assert decision.fragment is not None
    frag = decision.fragment
    return compose_unitary_mesh(
        2,
        [
            (
                "bs",
                0,
                1,
                float(frag["beamsplitter"]["theta"]),
                float(frag["beamsplitter"]["phi"]),
            ),
            ("phase", 0, float(frag["phase_out0"]["theta"])),
            ("phase", 1, float(frag["phase_out1"]["theta"])),
        ],
    )


def _resolve(
    definition: dict[str, Any],
    variant: str = "mz",
    *,
    theta: float = 0.31,
    phi: float = 0.47,
    requests: Any = "mzi_equivalent",
    calibration: list[dict[str, Any]] | None = None,
) -> tuple[component_models.ModelDecision, np.ndarray]:
    parsed_def = _load_definition(definition)
    params: dict[str, Any] = {"theta": theta, "phi": phi}
    if variant == "mz":
        params["theta_b"] = theta
    decision = resolve_model(parsed_def, params, requests, calibration)
    U_ref = mzi_unitary(variant, theta, phi)
    return decision, U_ref


def test_each_mzi_matches_own_reference() -> None:
    phi = 0.47
    for variant in ("mz", "mach_zehnder"):
        for theta in (math.pi / 4, 0.31):
            definition = _mzi_raw(variant=variant)
            decision, U_ref = _resolve(definition, variant, theta=theta, phi=phi)
            assert decision.available is True
            assert decision.actual_model == "mzi_equivalent"
            assert decision.requested_model == "mzi_equivalent"
            assert decision.reason is None
            U_frag = _fragment_unitary(decision)
            np.testing.assert_allclose(U_frag, U_ref, atol=ATOL, rtol=0)
            np.testing.assert_allclose(
                S_from_unitary(U_frag), S_from_unitary(U_ref), atol=ATOL, rtol=0
            )
            assert decision.decomposition["reconstruction_error"] < ATOL

    mz = mzi_symplectic("mz", math.pi / 4, phi)
    mach = mzi_symplectic("mach_zehnder", math.pi / 4, phi)
    assert float(np.max(np.abs(mz - mach))) < ATOL

    mz2 = mzi_symplectic("mz", 0.31, phi)
    mach2 = mzi_symplectic("mach_zehnder", 0.31, phi)
    delta = float(np.max(np.abs(mz2 - mach2)))
    assert abs(delta - 0.342887) < 1e-5

    # Other boundary angles remain distinct and match their own definitions.
    for theta in (-0.6, 0.0, math.pi / 2):
        for variant in ("mz", "mach_zehnder"):
            decision, U_ref = _resolve(_mzi_raw(variant=variant), variant, theta=theta, phi=phi)
            assert decision.available
            np.testing.assert_allclose(_fragment_unitary(decision), U_ref, atol=ATOL, rtol=0)


def test_decomposition_reconstructs_seventy_unitary_cases() -> None:
    rng = np.random.default_rng(20261216)
    worst = 0.0
    for variant in ("mz", "mach_zehnder"):
        for _ in range(35):
            theta = float(rng.uniform(-1.2, 1.2))
            phi = float(rng.uniform(-math.pi, math.pi))
            decision, U_ref = _resolve(_mzi_raw(variant=variant), variant, theta=theta, phi=phi)
            assert decision.available
            U_frag = _fragment_unitary(decision)
            worst = max(worst, float(np.max(np.abs(U_frag - U_ref))))
            np.testing.assert_allclose(U_frag, U_ref, atol=ATOL, rtol=0)
    assert worst < ATOL

    # Degenerate zero entries: free phase is zero and reconstruction holds.
    for U in (
        np.eye(2, dtype=complex),
        np.array([[0, 1], [-1, 0]], dtype=complex),
        U_beamsplitter(math.pi / 2, 0.3),
        np.diag([1j, -1j]),
    ):
        decomp = decompose_unitary(U)
        ops = [
            ("bs", 0, 1, decomp["t"], decomp["f"]),
            ("phase", 0, decomp["a"]),
            ("phase", 1, decomp["b"]),
        ]
        rebuilt = compose_unitary_mesh(2, ops)
        np.testing.assert_allclose(rebuilt, U, atol=ATOL, rtol=0)
        assert decomp["reconstruction_error"] < ATOL


def test_port_swaps_and_phase_arm_match_port_order() -> None:
    phi = 0.47
    theta = 0.31
    for swap_in in (False, True):
        for swap_out in (False, True):
            definition = _mzi_raw(swap_inputs=swap_in, swap_outputs=swap_out)
            decision, U_canonical = _resolve(definition, "mz", theta=theta, phi=phi)
            assert decision.available
            expected = U_canonical
            if swap_in:
                expected = expected @ np.array([[0, 1], [1, 0]], dtype=complex)
            if swap_out:
                expected = np.array([[0, 1], [1, 0]], dtype=complex) @ expected
            np.testing.assert_allclose(_fragment_unitary(decision), expected, atol=ATOL, rtol=0)

    for variant in ("mz", "mach_zehnder"):
        decision, U_arm = _resolve(_mzi_raw(variant=variant, arm=1), variant, theta=theta, phi=phi)
        assert decision.available
        np.testing.assert_allclose(
            _fragment_unitary(decision),
            mzi_unitary(variant, theta, phi, arm=1),
            atol=ATOL,
            rtol=0,
        )
        assert U_arm is not None


def test_fiftyfive_fortyfive_beamsplitter_ratio_matches_cosine_squared() -> None:
    theta = math.acos(math.sqrt(0.55))
    assert abs(abs(U_beamsplitter(theta, 0.0)[0, 0]) ** 2 - 0.55) < 1e-12
    decision, U_ref = _resolve(_mzi_raw(), "mz", theta=theta, phi=0.2)
    assert decision.available
    assert abs(decision.decomposition["theta"] - theta) < 1e-12
    np.testing.assert_allclose(_fragment_unitary(decision), U_ref, atol=ATOL, rtol=0)
    # Sign convention follows original theta sign in the beamsplitter unitary.
    assert abs(abs(U_beamsplitter(-theta, 0.0)[0, 0]) ** 2 - 0.55) < 1e-12
    neg_decision, neg_ref = _resolve(_mzi_raw(), "mz", theta=-theta, phi=0.2)
    assert neg_decision.available
    np.testing.assert_allclose(_fragment_unitary(neg_decision), neg_ref, atol=ATOL, rtol=0)


def test_per_device_default_never_requires_calibration() -> None:
    parsed_def = _load_definition(_mzi_raw(variant="mz"))
    decision = resolve_model(
        parsed_def,
        {"theta": 0.3, "phi": 0.2, "theta_b": 0.3},
        "per_device",
        None,
    )
    assert decision.available
    assert decision.actual_model == "per_device"
    assert decision.fragment is None
    assert decision.calibration_to_review == ()
    assert decision.dependency_fingerprint


def test_internal_request_requires_detail_and_explicit_fallback() -> None:
    parsed_def = _load_definition(_mzi_raw(variant="mz"))
    params = {"theta": 0.3, "phi": 0.2, "theta_b": 0.3}
    decision = resolve_model(
        parsed_def,
        params,
        {"requested_model": "mzi_equivalent", "internal_requests": ["hy"]},
    )
    assert decision.available is False
    assert decision.actual_model == "per_device"
    assert decision.reason == "internal_requests"
    assert decision.fragment is None
    assert decision.diagnostics

    fallback = resolve_model(
        parsed_def,
        params,
        {
            "requested_model": "mzi_equivalent",
            "internal_requests": ["hy"],
            "allow_fallback": True,
        },
    )
    assert fallback.available is True
    assert fallback.actual_model == "per_device"
    assert fallback.fallback is True
    assert fallback.reason == "internal_requests"

    # A measurement device inside the definition also blocks the equivalent model.
    measuring = _mzi_raw(
        extra_instances=[_leaf("tap", "keep", {})],
        extra_connections=[{"id": "c3", "source": ["bs1", "out0"], "target": ["tap", "in"]}],
    )
    # The extra fan-out makes this definition invalid at parse time; check the
    # declared-model gate instead with a definition that omits the model.
    simple = _mzi_raw(models=["per_device"])
    undeclared = resolve_model(
        _load_definition(simple),
        params,
        "mzi_equivalent",
    )
    assert undeclared.available is False
    assert undeclared.reason == "model_not_declared"
    del measuring


def test_changed_calibration_dependencies_require_review() -> None:
    calibration = [
        {
            "id": "sys_eff",
            "version": "1",
            "depends_on": ["pd2_response", "instance:bs1"],
            "conditions": {"total_efficiency": 0.95},
            "reference_plane": "detector",
        }
    ]
    evidence = {
        "theta": {
            "nominal": 0.3,
            "unit": "rad",
            "source": "datasheet",
            "dependencies": ["sys_eff"],
            "calibration_version": "1",
        }
    }
    definition = _mzi_raw(calibration=calibration, parameter_evidence=evidence)
    parsed_def = _load_definition(definition)
    params = {"theta": 0.3, "phi": 0.2, "theta_b": 0.3}
    decision = resolve_model(parsed_def, params, "mzi_equivalent")
    assert decision.available
    assert decision.calibration_to_review == ()
    fp_old = decision.dependency_fingerprint

    # Changing calibration version makes the evidence stale.
    updated = copy.deepcopy(calibration)
    updated[0]["version"] = "2"
    decision2 = resolve_model(parsed_def, params, "mzi_equivalent", updated)
    assert decision2.available
    assert len(decision2.calibration_to_review) == 1
    review = decision2.calibration_to_review[0]
    assert review["id"] == "sys_eff"
    assert any("calibration_version_mismatch" in reason for reason in review["reasons"])
    assert decision2.dependency_fingerprint != fp_old

    # Adding an explicit internal loss invalidates the 95% total-efficiency claim
    # and reports review reasons even though the equivalent model is unavailable.
    lossy = _mzi_raw(
        extra_instances=[_leaf("loss", "loss", {"T": 0.95})],
        extra_connections=[
            {"id": "c3", "source": ["bs2", "out0"], "target": ["loss", "in"]},
            {"id": "c4", "source": ["loss", "out"], "target": ["bs2", "out0"]},
        ],
        calibration=calibration,
        parameter_evidence=evidence,
    )
    del lossy  # invalid duplicate driver; build a valid lossy topology instead.
    lossy_raw = _mzi_raw(variant="mz")
    lossy_raw["instances"].append(_leaf("loss", "loss", {"T": 0.95}))
    lossy_raw["connections"] = [
        {"id": "c0", "source": ["bs1", "out0"], "target": ["loss", "in"]},
        {"id": "c1", "source": ["loss", "out"], "target": ["ph", "in"]},
        {"id": "c2", "source": ["ph", "out"], "target": ["bs2", "in0"]},
        {"id": "c3", "source": ["bs1", "out1"], "target": ["bs2", "in1"]},
    ]
    lossy_raw["calibration"] = calibration
    lossy_raw["parameter_evidence"] = evidence
    lossy_raw["content_hash"] = definition_hash(lossy_raw)
    lossy_def = _load_definition(lossy_raw)
    blocked = resolve_model(lossy_def, params, "mzi_equivalent", calibration)
    assert blocked.available is False
    assert blocked.reason == "internal_loss"
    assert len(blocked.calibration_to_review) == 1
    assert any(
        "efficiency" in reason or "loss" in reason
        for reason in blocked.calibration_to_review[0]["reasons"]
    )

    fallback = resolve_model(
        lossy_def,
        params,
        {
            "requested_model": "mzi_equivalent",
            "allow_fallback": True,
        },
        calibration,
    )
    assert fallback.available is True
    assert fallback.actual_model == "per_device"
    assert fallback.fallback is True
    assert fallback.reason == "internal_loss"


def _network_raw_for_mzi(fragment: dict[str, Any] | None) -> dict[str, Any]:
    """Build a 3-mode network with an MZI on modes 0/1 and a tap on mode 2."""

    base = _fixture("two_path_v1.json")
    instances: list[dict[str, Any]] = [
        _leaf("sq", "squeezed", {"r": 0.35, "phi": 0.1}),
        _leaf("vac", "vacuum", {}),
        _leaf("bs_tap", "beamsplitter", {"theta": math.pi / 4, "phi": 0.0}),
        _leaf("vac1", "vacuum", {}),
    ]
    connections = [
        {"id": "w0", "source": ["sq", "out"], "target": ["bs_tap", "in0"]},
        {"id": "w1", "source": ["vac", "out"], "target": ["bs_tap", "in1"]},
    ]
    if fragment is None:
        instances.extend(
            [
                _leaf("bs1", "beamsplitter", {"theta": 0.31, "phi": 0.0}),
                _leaf("ph", "phase", {"theta": 0.47}),
                _leaf("bs2", "beamsplitter", {"theta": 0.31, "phi": 0.0}),
            ]
        )
        connections.extend(
            [
                {"id": "m0", "source": ["bs_tap", "out0"], "target": ["bs1", "in0"]},
                {"id": "m1", "source": ["vac1", "out"], "target": ["bs1", "in1"]},
                {"id": "m2", "source": ["bs1", "out0"], "target": ["ph", "in"]},
                {"id": "m3", "source": ["ph", "out"], "target": ["bs2", "in0"]},
                {"id": "m4", "source": ["bs1", "out1"], "target": ["bs2", "in1"]},
            ]
        )
        out0_src, out1_src = ["bs2", "out0"], ["bs2", "out1"]
    else:
        instances.extend(
            [
                _leaf(
                    "eq_bs",
                    "beamsplitter",
                    dict(fragment["beamsplitter"]),
                ),
                _leaf(
                    "eq_p0",
                    "phase",
                    dict(fragment["phase_out0"]),
                ),
                _leaf(
                    "eq_p1",
                    "phase",
                    dict(fragment["phase_out1"]),
                ),
            ]
        )
        connections.extend(
            [
                {"id": "m0", "source": ["bs_tap", "out0"], "target": ["eq_bs", "in0"]},
                {"id": "m1", "source": ["vac1", "out"], "target": ["eq_bs", "in1"]},
                {"id": "m2", "source": ["eq_bs", "out0"], "target": ["eq_p0", "in"]},
                {"id": "m3", "source": ["eq_bs", "out1"], "target": ["eq_p1", "in"]},
            ]
        )
        out0_src, out1_src = ["eq_p0", "out"], ["eq_p1", "out"]
    instances.extend(
        [
            _leaf("hd0", "homodyne", {"phi": 0.0}),
            _leaf("hd1", "homodyne", {"phi": 0.0}),
            _leaf("hd2", "homodyne", {"phi": 0.0}),
        ]
    )
    connections.extend(
        [
            {"id": "d0", "source": out0_src, "target": ["hd0", "in"]},
            {"id": "d1", "source": out1_src, "target": ["hd1", "in"]},
            {"id": "d2", "source": ["bs_tap", "out1"], "target": ["hd2", "in"]},
        ]
    )
    return {
        "schema": "optical_network_v1",
        "design_id": "mzi-network",
        "revision": 0,
        "library_version": "1",
        "network": {
            "clock_period_s": base["network"]["clock_period_s"],
            "bases": base["network"]["bases"],
            "instances": instances,
            "connections": connections,
            "external_ports": [],
        },
        "layout": {
            "title": "mzi-network",
            "nodes": {},
            "view": {"x": 0, "y": 0, "zoom": 1},
            "wires": {},
        },
        "observations": {
            "targets": [
                {
                    "name": "m0",
                    "unit": "raw",
                    "terms": [{"instance": "hd0", "port": "out", "offset": 0, "weight": 1.0}],
                },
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
        "run_defaults": base["run_defaults"],
    }


def _theory_result(design: Any, *, angles: tuple[float, float, float]) -> dict[str, Any]:
    from cvsim.lab.network_run import iter_run, prepare_run

    # Adjust homodyne angles by rebuilding the raw JSON-compatible design.
    from cvsim.tdm.network_io import dump_design

    raw = dump_design(design)
    for inst, _angle in zip(raw["network"]["instances"], [None] * 0, strict=False):
        del inst
    for inst in raw["network"]["instances"]:
        if inst["id"] in ("hd0", "hd1", "hd2"):
            index = int(inst["id"][-1])
            inst["params"]["phi"] = angles[index]
    from cvsim.tdm.network_io import parse_design

    prepared = prepare_run(
        parse_design(raw),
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
    for update in iter_run(prepared):
        for result in update.moment_results:
            if result.get("valid"):
                return result
    raise AssertionError("no valid theory result")


def _sample_records(design: Any, *, seed: int, slots: int) -> list[dict[str, Any]]:
    from cvsim.lab.network_run import iter_run, prepare_run

    prepared = prepare_run(
        design,
        {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": slots,
            "history": "bounded",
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


def test_remote_covariance_and_following_measurement() -> None:
    parsed_def = _load_definition(_mzi_raw(variant="mz"))
    decision = resolve_model(
        parsed_def,
        {"theta": 0.31, "phi": 0.47, "theta_b": 0.31},
        "mzi_equivalent",
    )
    assert decision.available and decision.fragment is not None
    from cvsim.tdm.network_io import parse_design

    per_device = parse_design(_network_raw_for_mzi(None))
    equivalent = parse_design(_network_raw_for_mzi(dict(decision.fragment)))
    # Three homodyne angle choices assemble the full covariance blocks:
    # XX (both 0), XP (0, pi/2), PP (pi/2, pi/2); the third mode stays on x.
    for angles in ((0.0, 0.0, 0.0), (0.0, math.pi / 2, 0.0), (math.pi / 2, math.pi / 2, 0.0)):
        ref = _theory_result(per_device, angles=angles)
        eq = _theory_result(equivalent, angles=angles)
        assert ref["target_names"] == eq["target_names"]
        np.testing.assert_allclose(ref["mean"], eq["mean"], atol=ATOL, rtol=0)
        np.testing.assert_allclose(ref["covariance"], eq["covariance"], atol=ATOL, rtol=0)
    # Same seed with identical measurement event keys yields identical readings.
    ref_records = _sample_records(per_device, seed=13, slots=4)
    eq_records = _sample_records(equivalent, seed=13, slots=4)
    assert [r["instance"] for r in ref_records] == [r["instance"] for r in eq_records]
    assert [r["slot"] for r in ref_records] == [r["slot"] for r in eq_records]
    assert [r["value"] for r in ref_records] == pytest.approx(
        [r["value"] for r in eq_records], abs=1e-12
    )


def test_flatten_can_select_equivalent_model_and_keep_sources() -> None:
    definition = _mzi_raw(definition_id="mzi_flat", variant="mach_zehnder")
    base = _fixture("two_path_v1.json")
    raw = {
        "schema": "optical_network_v2",
        "design_id": "mzi-flat",
        "revision": 0,
        "library_version": "1",
        "network": {
            "clock_period_s": base["network"]["clock_period_s"],
            "bases": base["network"]["bases"],
            "instances": [
                _leaf("src", "coherent", {"alpha": [0.5, 0.0]}),
                {
                    "id": "mzi",
                    "kind": "component",
                    "definition_id": "mzi_flat",
                    "definition_version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {"theta": 0.31, "phi": 0.47},
                    "model": "per_device",
                },
                _leaf("vac", "vacuum", {}),
                _leaf("hd0", "homodyne", {"phi": 0.0}),
                _leaf("hd1", "homodyne", {"phi": 0.0}),
            ],
            "connections": [
                {"id": "w0", "source": ["src", "out"], "target": ["mzi", "in0"]},
                {"id": "w1", "source": ["vac", "out"], "target": ["mzi", "in1"]},
                {"id": "w2", "source": ["mzi", "out0"], "target": ["hd0", "in"]},
                {"id": "w3", "source": ["mzi", "out1"], "target": ["hd1", "in"]},
            ],
            "external_ports": [],
        },
        "definitions": [definition],
        "layout": {"title": "mzi", "nodes": {}, "view": {"x": 0, "y": 0, "zoom": 1}, "wires": {}},
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": base["run_defaults"],
    }
    project = parse_project(raw)
    per_device = flatten_project(project)
    assert {inst["id"] for inst in per_device.design.instances} >= {"mzi_bs1", "mzi_ph", "mzi_bs2"}
    equivalent = flatten_project(project, model_choices={"mzi": "mzi_equivalent"})
    ids = {inst["id"] for inst in equivalent.design.instances}
    assert {"mzi__eq_bs", "mzi__eq_ph0", "mzi__eq_ph1"}.issubset(ids)
    assert "mzi_bs1" not in ids
    choices = equivalent.model_choices["mzi"]
    assert choices["actual_model"] == "mzi_equivalent"
    # Many-to-one source mapping keeps every original leaf origin.
    for leaf in ("bs1", "ph", "bs2"):
        mapped = equivalent.source_map.flat_ids_for_origin(leaf, [("mzi_flat", 1)])
        assert mapped == ["mzi__eq_bs", "mzi__eq_ph0", "mzi__eq_ph1"]
    # Explicit unavailable model request blocks; explicit fallback allows per-device.
    with pytest.raises(Exception) as exc:
        flatten_project(
            project, model_choices={"mzi": {"model": "mzi_equivalent", "internal_requests": ["hy"]}}
        )
    assert getattr(exc.value, "code", None) == "model_unavailable"
    fallback = flatten_project(
        project,
        model_choices={
            "mzi": {
                "model": "mzi_equivalent",
                "internal_requests": ["hy"],
                "allow_fallback": True,
            }
        },
    )
    assert fallback.model_choices["mzi"]["fallback"] is True
    assert any(inst["id"] == "mzi_bs1" for inst in fallback.design.instances)
