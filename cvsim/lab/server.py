"""Thin FastAPI backend for the Gaussian/Fock Lab (dual backend, F7).

Import boundary (vision §6.2): only ``cvsim.lab`` (which itself only imports
``cvsim.gaussian`` public ``__all__`` + ``cvsim.wigner`` + ``cvsim.fock``
public). No private imports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles

from cvsim.lab import (
    DOMAIN_ERRORS,
    SCHEMA,
    CircuitV0Error,
    batch_circuit,
    fidelity_sweep,
    load_circuit,
    run_circuit,
    sample_circuit,
    scan_circuit,
)
from cvsim.lab.experiment_api import router as experiment_router
from cvsim.lab.network_api import router as network_router
from cvsim.lab.project_api import router as project_router
from cvsim.lab.result import serialize

app = FastAPI(title="cvsim Lab (Gaussian/Fock)", version="0.2.0")

#: backends with a /batch executor (dispatch._BATCHERS is the registry;
#: this mirror keeps the gate message single-sourced at the route layer —
#: a batch-capable backend added to dispatch without updating this set
#: fails the AST guard's spirit, see test_dispatch.py).
_BATCHABLE = frozenset({"fock"})


def _whitelist_label(allowed: list[str]) -> str:
    """Whitelist label from the rejected-with set (single template input):
    'Fock Lab' / 'Bosonic Lab'; anything else = the gaussian legacy 'Lab'.
    """
    from cvsim.lab.schema import BOSONIC_WHITELIST, FOCK_WHITELIST

    allowed_set = set(allowed)
    if allowed_set == set(FOCK_WHITELIST):
        return "Fock Lab"
    if allowed_set == set(BOSONIC_WHITELIST):
        return "Bosonic Lab"
    return "Lab"


@app.get("/health")
def health() -> dict[str, Any]:
    from importlib.metadata import PackageNotFoundError, version

    try:
        cvsim_version = version("cvsim")
    except PackageNotFoundError:
        cvsim_version = "unknown"
    return {"status": "ok", "schema": SCHEMA, "cvsim": cvsim_version}


@app.get("/schema")
def schema() -> dict[str, Any]:
    """Schema snapshot (single-source ticket 2): core ``ir_schema()`` data
    assembled with the Lab whitelists + extension-field boundaries.

    Static per process (same package, same process — Q7: no version
    negotiation); consumers fetch once at startup (ticket 3+).
    """
    from cvsim.lab.schema import assemble_schema

    return assemble_schema()


def _422(e: BaseException) -> HTTPException:
    """422 from a domain error: structured whitelist errors render the single
    shared message template from their {code, where, op, allowed} data (Q8)
    — byte-identical to the ir.py golden text (golden 422 tests lock it);
    everything else keeps the original str(e) text verbatim."""
    structured = getattr(e, "structured", None)
    if structured is not None:
        code = structured["code"]
        if code == "op_not_whitelisted":
            detail = (
                f"{structured['where']}: op {structured['op']!r} not in "
                f"{_whitelist_label(structured['allowed'])} whitelist: "
                f"{structured['allowed']}"
            )
            return HTTPException(status_code=422, detail=detail)
    return HTTPException(status_code=422, detail=str(e))


@app.post("/run")
def run(body: dict[str, Any]) -> dict[str, Any]:
    try:
        circuit = load_circuit(body)  # detail is a LabCircuit extension field (ADR-0010 #4)
        return serialize(run_circuit(circuit), SCHEMA)
    except DOMAIN_ERRORS as e:
        # ValueError covers library-side guards (loss T range, wigner_grid,
        # np.linalg.LinAlgError is a ValueError subclass) → user-error 422.
        raise _422(e) from e

@app.post("/sample")
def sample(body: dict[str, Any]) -> dict[str, Any]:
    """Measure once: explicit seed → true sampling of all measurement nodes."""
    try:
        return serialize(sample_circuit(load_circuit(body)), SCHEMA)
    except DOMAIN_ERRORS as e:
        raise _422(e) from e

@app.post("/batch")
def batch(body: dict[str, Any]) -> dict[str, Any]:
    """Fock batch sampling (F7): UI default 1000 shots; shots validated 1..1e5.

    Gaussian backend → 422 (v0 has no Gaussian batch).
    """
    try:
        if not isinstance(body, dict):
            raise CircuitV0Error("payload must be a JSON object")
        shots = body.pop("shots", 1000)
        circuit = load_circuit(body)
        if not isinstance(shots, int) or isinstance(shots, bool) or not 1 <= shots <= 100_000:
            raise CircuitV0Error("shots must be an int in [1, 100000]")
        if circuit.backend not in _BATCHABLE:
            raise CircuitV0Error("batch requires backend='fock' (v0 has no Gaussian batch)")
        return batch_circuit(circuit, shots, circuit.seed)
    except DOMAIN_ERRORS as e:
        raise _422(e) from e


@app.post("/scan")
def scan(body: dict[str, Any]) -> dict[str, Any]:
    """F-LAB-SCAN: single-param sweep → E_N curve (pure, no RNG).

    Body = circuit JSON (``circuit_v1``, ADR-0011) + ``sweep`` segment
    (UI-session config, not part of the circuit schema). All domain errors
    → 422 with a UI-safe detail.
    (Note: LinAlgError is NOT a ValueError subclass — always list it explicitly
    in except tuples.)
    """
    try:
        sweep = body.pop("sweep", None)
        circuit = load_circuit(body)
        if circuit.backend == "fock":
            raise CircuitV0Error("scan is not available for the fock backend (v0)")
        if not isinstance(sweep, dict):
            raise CircuitV0Error("sweep must be an object")
        return scan_circuit(circuit, sweep)
    except DOMAIN_ERRORS as e:
        raise _422(e) from e


@app.post("/fidelity")
def fidelity(body: dict[str, Any]) -> dict[str, Any]:
    """B6: Bosonic fidelity-vs-param sweep (GKP QEC γ curve).

    Body = circuit (bosonic) + ``sweep`` segment + ``seed`` + ``rounds``. Unlike
    ``/scan`` (pure E_N), this path is stochastic (homodyne + feedforward), so
    each point is a seeded run; ``rounds>1`` averages seeds. Gaussian/Fock
    backend → 422.
    """
    try:
        sweep = body.pop("sweep", None)
        rounds = body.pop("rounds", 1)
        circuit = load_circuit(body)
        if circuit.backend != "bosonic":
            raise CircuitV0Error("fidelity sweep requires backend='bosonic'")
        if not isinstance(sweep, dict):
            raise CircuitV0Error("sweep must be an object")
        return fidelity_sweep(circuit, sweep, seed=circuit.seed, rounds=rounds)
    except DOMAIN_ERRORS as e:
        raise _422(e) from e


_STATIC_DIR = Path(__file__).resolve().parent / "static"
if not _STATIC_DIR.is_dir():
    raise RuntimeError(f"Missing packaged lab assets: {_STATIC_DIR}")
# Register each route directly: FastAPI 0.141 keeps include_router lazy via
# _IncludedRouter, and the workbench contract expects concrete ordered routes
# before the static mount.
for _network_route in network_router.routes:
    if not isinstance(_network_route, APIRoute):
        continue
    app.add_api_route(
        _network_route.path,
        _network_route.endpoint,
        methods=sorted(_network_route.methods or ()),
        name=_network_route.name,
        tags=["network"],
    )
for _project_route in project_router.routes:
    if not isinstance(_project_route, APIRoute):
        continue
    app.add_api_route(
        _project_route.path,
        _project_route.endpoint,
        methods=sorted(_project_route.methods or ()),
        name=_project_route.name,
        tags=["network-projects"],
    )
for _experiment_route in experiment_router.routes:
    if not isinstance(_experiment_route, APIRoute):
        continue
    app.add_api_route(
        _experiment_route.path,
        _experiment_route.endpoint,
        methods=sorted(_experiment_route.methods or ()),
        name=_experiment_route.name,
        tags=["network-experiments"],
    )
# Mount last so API routes keep precedence (FastAPI prefix swallowing).
app.mount("/", StaticFiles(directory=_STATIC_DIR, html=True), name="static")
