"""circuit_v1 IR: schema, structural validation, ``GaussianCircuit`` serialization.

Single formal circuit IR (ADR-0003). Value encoding is JSON-native:

* number / complex ``[re, im]`` / matrix nested-array (complex entries as
  ``[re, im]`` pairs) / symbolic ``{"$param": name}`` / feedforward
  ``{"$ref": name, "gain": g}`` / fixed string (measure ``name``).

Structural validation only — physical range checks stay in library
functions (error-handling spec: message = constraint + got {value}).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.circuit_common import check_matrix, check_value, is_leaf_pair, is_num, json_defaults
from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.gaussian.circuit import ParamRef as ParamRef

SCHEMA = "circuit_v1"

#: Top-level extension fields (UI concepts; content ignored, shallow type
#: check only — vision-gaussian-lab-ui §7.5). Unknown top-level fields are
#: rejected.
#: cutoff/initial: Fock per-mode cutoffs + number-state initial (F3/F7);
#: backend: representation selector (F7, ignored on the Gaussian path).
EXTENSION_FIELDS = frozenset({"view", "seed", "ui", "cutoff", "backend", "initial", "detail"})

#: ``gaussian_channel`` execution-control flag stored in ``_ops.fixed``;
#: not physics, not part of the IR (from_ir re-defaults validate=True).
_EXECUTION_ONLY_PARAMS = frozenset({"validate"})


@dataclass(frozen=True)
class OpMeta:
    """Per-op IR contract: mode arity, param value kinds, omitted-param defaults."""

    arity: str  # 'one' | 'two' | 'all' | 'any' | 'none'
    value_kind: dict[str, str]  # param name -> 'num' | 'complex' | 'matrix' | 'str'
    defaults: dict[str, Any]  # omitted params = library builder defaults


#: Core-enforced parameter ranges (Q6: only ranges the library functions
#: actually raise on — spec `.scratch/schema-single-source/spec.md`). UI
#: teaching scales (min/max sliders) do NOT belong here.
CORE_PARAM_RANGES: dict[str, dict[str, tuple[float, float]]] = {
    "loss": {"T": (0.0, 1.0)},
}

OP_META: dict[str, OpMeta] = {
    "squeeze": OpMeta("one", {"r": "num", "phi": "num"}, {"r": 0.0, "phi": 0.0}),
    "displace": OpMeta("one", {"alpha": "complex"}, {"alpha": 0.0}),
    "phase": OpMeta("one", {"theta": "num"}, {"theta": 0.0}),
    "fourier": OpMeta("one", {}, {}),
    "beamsplitter": OpMeta("two", {"theta": "num", "phi": "num"}, {"theta": np.pi / 4, "phi": 0.0}),
    "two_mode_squeeze": OpMeta("two", {"r": "num"}, {"r": 0.0}),
    "cz": OpMeta("two", {"weight": "num"}, {"weight": 0.0}),
    "cx": OpMeta("two", {"weight": "num"}, {"weight": 0.0}),
    "mach_zehnder": OpMeta("two", {"theta": "num", "phi": "num"}, {"theta": np.pi / 4, "phi": 0.0}),
    "mz": OpMeta("two", {"theta": "num", "phi": "num"}, {"theta": np.pi / 4, "phi": 0.0}),
    "interferometer": OpMeta("all", {"U": "matrix"}, {}),
    "loss": OpMeta("one", {"T": "num", "nbar": "num"}, {"T": 1.0, "nbar": 0.0}),
    "amplifier": OpMeta("any", {"G": "num", "nbar": "num"}, {"G": 1.0, "nbar": 0.0}),
    "phase_noise": OpMeta("any", {"sigma": "num"}, {"sigma": 0.0}),
    "gaussian_channel": OpMeta("none", {"X": "matrix", "Y": "matrix", "d": "matrix"}, {}),
    "measure_homodyne": OpMeta("one", {"phi": "num", "name": "str"}, {"phi": 0.0}),
    "measure_heterodyne": OpMeta("one", {"name": "str"}, {}),
    "measure_threshold": OpMeta("one", {"name": "str"}, {}),
}


@dataclass(frozen=True)
class IRNode:
    """One op of a circuit_v1 document. ``id`` is optional (core ignores it)."""

    id: str | None
    op: str
    params: dict[str, Any]
    modes: tuple[int, ...]


@dataclass(frozen=True)
class CircuitV1:
    """Validated circuit_v1 document (core model; no seed/view/ui)."""

    schema: str
    nmode: int
    ops: tuple[IRNode, ...]


# -- structural value checks ------------------------------------------------
#
# Single source: ``cvsim.circuit_common`` (ADR-0004). These were per-package
# copies that drifted apart; the private aliases keep this module's call
# sites (and the historical names) intact.
_is_num = is_num
_is_leaf_pair = is_leaf_pair
_check_matrix = check_matrix
_check_value = check_value


def ir_schema() -> dict[str, Any]:
    """Read-only schema snapshot: op shapes + initial registry (schema snapshot).

    Pure-data dict — the authoritative entry point for circuit_v1 schema
    knowledge of this package (ADR-0003; spec ticket 1). ``OpMeta`` stays
    private; callers get plain JSON-native data only::

        {"ops": {op: {"arity", "value_kind", "defaults"}},
         "initial": None,
         "core_ranges": {op: {param: [lo, hi]}}}

    Gaussian initial semantics: vacuum start (no ``initial`` sources).
    Returns a fresh deep copy per call — mutating the payload cannot affect
    package state.
    """
    return {
        "ops": {
            name: {
                "arity": meta.arity,
                "value_kind": dict(meta.value_kind),
                "defaults": _json_defaults(meta.defaults),
            }
            for name, meta in OP_META.items()
        },
        "initial": None,
        "core_ranges": {
            op: {p: list(r) for p, r in params.items()}
            for op, params in CORE_PARAM_RANGES.items()
        },
    }

def _json_defaults(defaults: dict[str, Any]) -> dict[str, Any]:
    """JSON-native defaults (shared: ``cvsim.circuit_common``)."""
    return json_defaults(defaults)

def validate_ir(data: dict[str, Any]) -> CircuitV1:
    """Structural validation of a circuit_v1 JSON dict (ADR-0003 #6).

    Checks schema/field types/op arity/mode indices/param kinds only;
    physical range validation stays in library functions.
    """
    if not isinstance(data, dict):
        raise ValueError(f"payload must be a JSON object, got {type(data).__name__}")
    schema = data.get("schema")
    if schema != SCHEMA:
        raise ValueError(f"unsupported schema {schema!r}, expected {SCHEMA!r}")
    nmode = data.get("nmode")
    if not isinstance(nmode, int) or isinstance(nmode, bool) or nmode < 1:
        raise ValueError(f"nmode must be an int >= 1, got {nmode!r}")
    for key in data:
        if key in ("schema", "nmode", "ops") or key in EXTENSION_FIELDS:
            continue
        raise ValueError(f"unknown top-level field {key!r}")
    if "view" in data and not isinstance(data["view"], dict):
        raise ValueError(f"view must be an object, got {type(data['view']).__name__}")
    if "seed" in data and (
        not isinstance(data["seed"], int) or isinstance(data["seed"], bool) or data["seed"] < 0
    ):
        raise ValueError(f"seed must be a non-negative int, got {data['seed']!r}")
    if "ui" in data and not isinstance(data["ui"], dict):
        raise ValueError(f"ui must be an object, got {type(data['ui']).__name__}")
    if "detail" in data and data["detail"] not in (None, "steps"):
        raise ValueError(f"detail must be None or 'steps', got {data['detail']!r}")
    raw_ops = data.get("ops")
    if not isinstance(raw_ops, list):
        raise ValueError(f"ops must be a list, got {type(raw_ops).__name__}")
    ops: list[IRNode] = []
    seen_ids: set[str] = set()
    for i, rn in enumerate(raw_ops):
        where = f"ops[{i}]"
        if not isinstance(rn, dict):
            raise ValueError(f"{where}: must be an object, got {type(rn).__name__}")
        op = rn.get("op")
        if not isinstance(op, str) or op not in OP_META:
            raise ValueError(f"{where}: unknown op {op!r}")
        meta = OP_META[op]
        nid = rn.get("id")
        if nid is not None:
            if not isinstance(nid, str) or not nid:
                raise ValueError(f"{where}: id must be a non-empty string, got {nid!r}")
            if nid in seen_ids:
                raise ValueError(f"{where}: duplicate id {nid!r}")
            seen_ids.add(nid)
        modes = rn.get("modes")
        if not isinstance(modes, list):
            raise ValueError(f"{where}: modes must be a list, got {type(modes).__name__}")
        if meta.arity == "one" and len(modes) != 1:
            raise ValueError(f"{where}: op {op!r} requires exactly 1 mode, got {len(modes)}")
        if meta.arity == "two" and len(modes) != 2:
            raise ValueError(f"{where}: op {op!r} requires exactly 2 modes, got {len(modes)}")
        if meta.arity == "all" and modes != list(range(nmode)):
            raise ValueError(
                f"{where}: op {op!r} requires modes == list(range(nmode)), got {modes!r}"
            )
        if meta.arity == "any" and len(modes) > 1:
            raise ValueError(
                f"{where}: op {op!r} takes at most 1 mode ([] = all), got {len(modes)}"
            )
        if meta.arity == "none" and modes:
            raise ValueError(f"{where}: op {op!r} takes no modes, got {modes!r}")
        for m in modes:
            if not isinstance(m, int) or isinstance(m, bool) or m < 0:
                raise ValueError(f"{where}: mode index must be a non-negative int, got {m!r}")
            if m >= nmode:
                raise ValueError(f"{where}: mode {m} out of range (nmode={nmode})")
        params = rn.get("params")
        if not isinstance(params, dict):
            raise ValueError(f"{where}: params must be an object, got {type(params).__name__}")
        for k, v in params.items():
            if k not in meta.value_kind:
                raise ValueError(f"{where}: unknown param {k!r} for op {op!r}")
            _check_value(v, meta.value_kind[k], f"{where}.params.{k}")
        for k in meta.value_kind:
            if k not in meta.defaults and k not in params:
                raise ValueError(f"{where}: op {op!r} requires param {k!r} (no default)")
        ops.append(IRNode(id=nid, op=op, params=dict(params), modes=tuple(modes)))
    return CircuitV1(schema=SCHEMA, nmode=nmode, ops=tuple(ops))


# -- value encoding ---------------------------------------------------------


def _encode(v: Any) -> Any:
    """Python value (from ``GaussianCircuit._ops`` fixed kwargs) → JSON-native.

    Fixed strings (measure ``name``) stay bare; symbolic params and refs are
    handled directly in :func:`to_ir` ($param / $ref).
    """
    if isinstance(v, ParamRef):
        return {"$ref": v.source, "gain": v.gain}
    if isinstance(v, complex):
        return [v.real, v.imag]
    if isinstance(v, np.ndarray):
        if v.dtype.kind == "c":
            if v.ndim != 2:  # pragma: no cover — builders only store 2-D U
                raise ValueError(f"complex array encoding requires 2-D, got shape {v.shape}")
            return [[[z.real, z.imag] for z in row] for row in v]
        return v.tolist()
    if isinstance(v, np.generic):
        return v.item()
    return v


def _decode(v: Any, kind: str) -> Any:
    """JSON-native value → Python value (validated by :func:`validate_ir`)."""
    if isinstance(v, dict):
        if "$param" in v:
            return v["$param"]
        if "$ref" in v:
            return ParamRef(v["$ref"], v.get("gain", 1.0))
    if isinstance(v, list):
        if kind == "complex":
            return complex(v[0], v[1])
        # matrix: pair leaves ⇒ complex (validation guarantees consistency).
        # ponytail: a complex 1-D vector [[re,im],...] would be misread as a
        # 2x2 real matrix — no current param uses one (d real, X/Y/U 2-D),
        # add a shape check here if a complex vector param ever appears.
        if v and isinstance(v[0], list) and v[0] and isinstance(v[0][0], list):
            return np.array([[complex(x[0], x[1]) for x in row] for row in v], dtype=complex)
        return np.asarray(v, dtype=float)
    if kind == "complex":
        return complex(v)
    return v


def to_ir(circuit: GaussianCircuit) -> dict[str, Any]:
    """Serialize a :class:`GaussianCircuit` to a circuit_v1 dict.

    ``_ops`` five-tuples (op, modes, fixed, params, refs) map losslessly:
    fixed → bare value, symbolic params → ``$param``, refs → ``$ref``.
    """
    ops: list[dict[str, Any]] = []
    for op_name, modes, fixed, pnames, refs in circuit._ops:
        params: dict[str, Any] = {}
        for k, v in fixed.items():
            if k in _EXECUTION_ONLY_PARAMS or v is None:
                continue
            if isinstance(v, str):
                params[k] = v  # fixed string (measure name) stays bare
            else:
                params[k] = _encode(v)
        for k, name in pnames.items():
            params[k] = {"$param": name}
        for k, ref in refs.items():
            params[k] = {"$ref": ref.source, "gain": ref.gain}
        ops.append({"op": op_name, "modes": list(modes), "params": params})
    return {"schema": SCHEMA, "nmode": circuit.nmode, "ops": ops}


# -- deserialization --------------------------------------------------------


def _expand_mz(circuit: GaussianCircuit, modes: tuple[int, ...], kw: dict[str, Any]) -> None:
    """Lab composite MZ: BS(θ) → phase(φ, m0) → BS(θ) (design §1, lossless)."""
    theta, phi = kw["theta"], kw["phi"]
    circuit.beamsplitter(modes[0], modes[1], theta=theta, phi=0.0)
    circuit.phase(modes[0], theta=phi)
    circuit.beamsplitter(modes[0], modes[1], theta=theta, phi=0.0)


def _build_op(
    circuit: GaussianCircuit, op: str, modes: tuple[int, ...], kw: dict[str, Any]
) -> None:
    # OpMeta arity: 'none' ops carry no modes; 'one'/'two' carry 1/2.
    m0 = modes[0] if modes else 0
    m1 = modes[1] if len(modes) > 1 else m0
    if op == "squeeze":
        circuit.squeeze(m0, r=kw["r"], phi=kw["phi"])
    elif op == "displace":
        circuit.displace(m0, alpha=kw["alpha"])
    elif op == "phase":
        circuit.phase(m0, theta=kw["theta"])
    elif op == "fourier":
        circuit.fourier(m0)
    elif op == "beamsplitter":
        circuit.beamsplitter(m0, m1, theta=kw["theta"], phi=kw["phi"])
    elif op == "two_mode_squeeze":
        circuit.two_mode_squeeze(m0, m1, r=kw["r"])
    elif op == "cz":
        circuit.cz(m0, m1, weight=kw["weight"])
    elif op == "cx":
        circuit.cx(m0, m1, weight=kw["weight"])
    elif op == "mach_zehnder":
        circuit.mach_zehnder(m0, m1, theta=kw["theta"], phi=kw["phi"])
    elif op == "interferometer":
        circuit.interferometer(kw["U"])
    elif op == "loss":
        circuit.loss(m0, T=kw["T"], nbar=kw["nbar"])
    elif op == "amplifier":
        circuit.amplifier(None if not modes else m0, G=kw["G"], nbar=kw["nbar"])
    elif op == "phase_noise":
        circuit.phase_noise(None if not modes else m0, sigma=kw["sigma"])
    elif op == "gaussian_channel":
        circuit.gaussian_channel(kw["X"], kw["Y"], kw.get("d"))
    elif op == "measure_homodyne":
        circuit.measure_homodyne(m0, kw["phi"], kw["name"])
    elif op == "measure_heterodyne":
        circuit.measure_heterodyne(m0, kw["name"])
    elif op == "measure_threshold":
        circuit.measure_threshold(m0, kw["name"])
    else:  # pragma: no cover — validate_ir gates OP_META
        raise ValueError(f"unsupported op {op!r}")


def from_ir(data: dict[str, Any]) -> GaussianCircuit:
    """Rebuild a :class:`GaussianCircuit` from a circuit_v1 dict.

    Ops are applied in array order (execution order); ``mz`` expands to
    three builder ops (semantically lossless, structurally not a round-trip).
    """
    return from_ir_with_sources(data)[0]


def from_ir_with_sources(data: dict[str, Any]) -> tuple[GaussianCircuit, tuple[int, ...]]:
    """Rebuild a circuit **and** map every expanded op back to its source node.

    One ``circuit_v1`` node may expand to several builder ops (``mz`` → three),
    so a compiled break-point index — which counts *builder* ops — cannot index
    ``CircuitV1.ops`` (source nodes) directly. The second return value has one
    entry per builder op: the position of the ``doc.ops`` entry that produced
    it. The map is built from ``len(circuit)`` deltas, never from a hand-written
    per-op offset, so a future multi-op expansion stays correct by construction.

    ``from_ir`` is this function minus the map (single build path).

    Args:
        data: ``circuit_v1`` JSON dict; validated structurally by
            ``validate_ir``.

    Returns:
        ``(circuit, sources)`` where ``circuit`` is the rebuilt
        :class:`GaussianCircuit` and ``sources`` is a tuple with one entry per
        expanded builder op (``len(sources) == len(circuit)``), each the
        position in ``doc.ops`` of the source node that produced that builder
        op.

    Raises:
        ValueError: if ``data`` fails circuit_v1 structural validation, or if a
            builder rejects a decoded parameter (for example an incompatible
            matrix shape).
    """
    doc = validate_ir(data)
    circuit = GaussianCircuit(doc.nmode)
    sources: list[int] = []
    for pos, node in enumerate(doc.ops):
        before = len(circuit)
        meta = OP_META[node.op]
        kw = dict(meta.defaults)
        for k, v in node.params.items():
            kw[k] = _decode(v, meta.value_kind[k])
        if node.op == "mz":
            _expand_mz(circuit, node.modes, kw)
        else:
            _build_op(circuit, node.op, node.modes, kw)
        sources.extend([pos] * (len(circuit) - before))
    return circuit, tuple(sources)
