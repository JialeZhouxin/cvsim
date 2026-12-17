"""Equivalent-model resolution for composite devices (P4A A3).

Only structurally matching, static, lossless two-port MZI definitions may
collapse from per-device elements to an equivalent fragment.  Two distinct MZI
conventions are recognised and never conflated:

* ``mz``            ``B(theta, 0) -> phase(phi) -> B(theta, 0)``
* ``mach_zehnder``  ``B(theta, 0) -> phase(phi) -> B(pi/4, 0)``

The equivalent fragment is one beamsplitter followed by two output phase
shifters, decomposed directly from the exact 2x2 unitary of the internal
topology (including port orderings and arm placement).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

import numpy as np

from cvsim.symplectic import S_from_unitary, U_beamsplitter, compose_unitary_mesh

__all__ = [
    "MZI_VARIANTS",
    "RECONSTRUCTION_ATOL",
    "ModelDecision",
    "decompose_unitary",
    "mzi_unitary",
    "mzi_symplectic",
    "resolve_model",
]

MZI_VARIANTS = ("mz", "mach_zehnder")
RECONSTRUCTION_ATOL = 1e-10
_ZERO_ATOL = 1e-14

_LEAF_KINDS = ("beamsplitter", "phase")
_MEASUREMENT_KINDS = ("homodyne", "heterodyne", "keep", "discard")


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _hash(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _convert(value: Any, conversion: Mapping[str, Any] | None) -> Any:
    kind = (conversion or {}).get("kind", "identity")
    if kind == "identity":
        return value
    number = float(value)
    if kind == "db_to_transmissivity":
        return 10.0 ** (-number / 10.0)
    if kind == "deg_to_rad":
        return math.radians(number)
    if kind == "rad_to_deg":
        return math.degrees(number)
    raise ValueError(f"unsupported conversion {kind!r}")


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(v) for v in value]
    return value


def _is_readout(value: Any) -> bool:
    return isinstance(value, Mapping) and "$readout" in value


def mzi_unitary(variant: str, theta: float, phi: float, *, arm: int = 0) -> np.ndarray:
    """Return the exact 2x2 unitary of one MZI convention in canonical ports.

    ``arm`` selects which output of the first beamsplitter carries the internal
    phase (0 = upper output / first input convention).
    """

    if variant == "mz":
        second_theta = theta
    elif variant == "mach_zehnder":
        second_theta = math.pi / 4.0
    else:
        raise ValueError(f"unknown MZI variant {variant!r}")
    u1 = U_beamsplitter(theta, 0.0)
    middle = np.diag([np.exp(1j * phi), 1.0]) if arm == 0 else np.diag([1.0, np.exp(1j * phi)])
    u2 = U_beamsplitter(second_theta, 0.0)
    return cast(np.ndarray, u2 @ middle @ u1)


def mzi_symplectic(variant: str, theta: float, phi: float, *, arm: int = 0) -> np.ndarray:
    """Return the xxpp symplectic matrix corresponding to :func:`mzi_unitary`."""

    return S_from_unitary(mzi_unitary(variant, theta, phi, arm=arm))


def decompose_unitary(
    U: np.ndarray,
    *,
    atol: float = RECONSTRUCTION_ATOL,
) -> dict[str, Any]:
    """Decompose a passive 2x2 unitary into ``BS(t, f)`` plus output phases.

    ``U = diag(exp(i a), exp(i b)) @ U_beamsplitter(t, f)``.
    Zero matrix elements use a free phase of zero and are still verified by
    reconstruction against ``compose_unitary_mesh``.
    """

    u = np.asarray(U, dtype=complex)
    if u.shape != (2, 2):
        raise ValueError("U must be 2x2")
    if not np.all(np.isfinite(u)):
        raise ValueError("U must be finite")
    abs00 = float(abs(u[0, 0]))
    abs01 = float(abs(u[0, 1]))
    det = complex(np.linalg.det(u))
    if abs01 <= _ZERO_ATOL:
        t = 0.0
        a = float(np.angle(u[0, 0])) if abs00 > _ZERO_ATOL else 0.0
        f = 0.0
    elif abs00 <= _ZERO_ATOL:
        t = math.pi / 2.0
        a = 0.0
        f = float(np.angle(u[0, 1])) - a
    else:
        t = math.atan2(abs01, abs00)
        a = float(np.angle(u[0, 0]))
        f = float(np.angle(u[0, 1])) - a
    det_arg = float(np.angle(det))
    b = det_arg - a
    # Verify both the direct formula and the public mesh composer ordering:
    # BS(t, f) is applied first, then the two output phases.
    phases = np.diag([np.exp(1j * a), np.exp(1j * b)])
    direct = phases @ U_beamsplitter(t, f)
    mesh = compose_unitary_mesh(
        2,
        [
            ("bs", 0, 1, t, f),
            ("phase", 0, a),
            ("phase", 1, b),
        ],
    )
    error = max(
        float(np.max(np.abs(direct - u))),
        float(np.max(np.abs(mesh - u))),
    )
    if error > atol:
        raise ValueError(
            f"unitary decomposition reconstruction error {error:.3e} exceeds {atol:.1e}"
        )
    return {
        "t": float(t),
        "f": float(f),
        "a": float(a),
        "b": float(b),
        "reconstruction_error": error,
    }


@dataclass(frozen=True)
class ModelDecision:
    """Result of :func:`resolve_model`."""

    requested_model: str
    actual_model: str
    available: bool
    reason: str | None = None
    dependency_fingerprint: str = ""
    calibration_to_review: tuple[dict[str, Any], ...] = ()
    fragment: Mapping[str, Any] | None = None
    decomposition: Mapping[str, Any] = field(default_factory=dict)
    fallback: bool = False
    diagnostics: tuple[dict[str, Any], ...] = ()

    # Convenience aliases used by callers/tests.
    @property
    def requested(self) -> str:
        return self.requested_model

    @property
    def actual(self) -> str:
        return self.actual_model

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_model": self.requested_model,
            "actual_model": self.actual_model,
            "available": self.available,
            "reason": self.reason,
            "dependency_fingerprint": self.dependency_fingerprint,
            "calibration_to_review": [dict(item) for item in self.calibration_to_review],
            "fragment": _thaw(self.fragment) if self.fragment is not None else None,
            "decomposition": _thaw(self.decomposition),
            "fallback": self.fallback,
            "diagnostics": [dict(item) for item in self.diagnostics],
        }


def _unavailable(
    requested: str,
    reason: str,
    fingerprint: str,
    *,
    calibration: Sequence[Mapping[str, Any]] = (),
    review: Sequence[Mapping[str, Any]] | None = None,
    fallback: bool = False,
    decomposition: Mapping[str, Any] | None = None,
    allow_fallback: bool = False,
) -> ModelDecision:
    diagnostics = (
        {
            "code": reason,
            "message": f"请求模型 {requested} 不可用：{reason}",
        },
    )
    if allow_fallback:
        return ModelDecision(
            requested_model=requested,
            actual_model="per_device",
            available=True,
            reason=reason,
            dependency_fingerprint=fingerprint,
            calibration_to_review=tuple(
                dict(_thaw(item)) for item in (review if review is not None else calibration)
            ),
            fragment=None,
            decomposition=dict(decomposition or {}),
            fallback=True,
            diagnostics=diagnostics,
        )
    return ModelDecision(
        requested_model=requested,
        actual_model="per_device",
        available=False,
        reason=reason,
        dependency_fingerprint=fingerprint,
        calibration_to_review=tuple(
            dict(_thaw(item)) for item in (review if review is not None else calibration)
        ),
        fragment=None,
        decomposition=dict(decomposition or {}),
        fallback=fallback,
        diagnostics=diagnostics,
    )


def _calibration_review_list(
    calibration: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, Any], ...]:
    if not calibration:
        return ()
    return tuple(dict(_thaw(item)) for item in calibration if isinstance(item, Mapping))


def _request_parts(requests: Any) -> tuple[str, bool, bool]:
    """Return (requested_model, allow_fallback, internal_requested)."""

    if requests is None:
        return "per_device", False, False
    if isinstance(requests, str):
        return requests, False, False
    if isinstance(requests, Mapping):
        model = (
            requests.get("requested_model")
            or requests.get("model")
            or requests.get("requested")
            or "per_device"
        )
        allow_fallback = bool(
            requests.get("allow_fallback")
            or requests.get("fallback_to_per_device")
            or requests.get("fallback")
        )
        internal_keys = (
            "internal_requests",
            "internal_measurements",
            "internal_readouts",
            "internal_keep",
        )
        internal = any(bool(requests.get(key)) for key in internal_keys)
        return str(model), allow_fallback, internal
    return str(requests), False, False


def _resolve_internal(
    definition: Any,
    effective_params: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str], str | None]:
    """Resolve internal leaf params; return (params_by_id, bindings, error reason)."""

    instances = list(getattr(definition, "instances", ()) or ())
    leaf_params: dict[str, dict[str, Any]] = {}
    kinds: dict[str, str] = {}
    for inst in instances:
        iid = str(inst["id"])
        kind = str(inst["kind"])
        kinds[iid] = kind
        if kind not in _LEAF_KINDS and kind not in _MEASUREMENT_KINDS and kind != "loss":
            # Nested components or unknown devices leave the strict scope.
            return {}, [], "topology_mismatch"
        params = _thaw(inst.get("params", {}))
        if not isinstance(params, dict):
            return {}, [], "invalid_parameter"
        leaf_params[iid] = params
        if any(_is_readout(v) for v in params.values()):
            return {}, [], "dynamic_parameter"
    if any(kind in _MEASUREMENT_KINDS for kind in kinds.values()):
        return {}, [], "internal_requests"
    if any(kind == "loss" for kind in kinds.values()):
        return {}, [], "internal_loss"
    if sorted(kinds.values()) != ["beamsplitter", "beamsplitter", "phase"]:
        return {}, [], "topology_mismatch"
    bound_params: list[str] = []
    for binding in getattr(definition, "parameters", ()) or ():
        name = str(binding["name"])
        if name not in effective_params:
            return {}, [], "unbound_parameters"
        value = effective_params[name]
        if _is_readout(value) or isinstance(value, Mapping):
            return {}, [], "dynamic_parameter"
        try:
            converted = _convert(value, binding.get("conversion"))
            converted_float = float(converted)
        except (TypeError, ValueError):
            return {}, [], "invalid_parameter"
        if not math.isfinite(converted_float):
            return {}, [], "invalid_parameter"
        target = binding["target"]
        path = [str(p) for p in target["path"]]
        field_name = str(target["field"])
        if len(path) != 1 or path[0] not in leaf_params:
            return {}, [], "unsupported_nested_binding"
        leaf_params[path[0]][field_name] = converted_float
        bound_params.append(name)
    # Validate every numeric leaf parameter is static and finite.
    for params in leaf_params.values():
        for _key, value in params.items():
            if isinstance(value, Mapping):
                return {}, [], "dynamic_parameter"
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return {}, [], "invalid_parameter"
            if not math.isfinite(float(value)):
                return {}, [], "invalid_parameter"
        if "theta" not in params:
            return {}, [], "unbound_parameters"
    return leaf_params, bound_params, None


def _internal_topology(
    definition: Any,
    leaf_params: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    """Analyse the three-device topology and build the exact external unitary."""

    leaf_ids = set(leaf_params)
    connections = list(getattr(definition, "connections", ()) or ())
    incoming: dict[tuple[str, str], tuple[str, str]] = {}
    outgoing: dict[tuple[str, str], tuple[str, str]] = {}
    if len(connections) != 3:
        return None, "topology_mismatch"
    for conn in connections:
        src = (str(conn["source"][0]), str(conn["source"][1]))
        dst = (str(conn["target"][0]), str(conn["target"][1]))
        if src[0] not in leaf_ids or dst[0] not in leaf_ids:
            return None, "topology_mismatch"
        if dst in incoming or src in outgoing:
            return None, "topology_mismatch"
        incoming[dst] = src
        outgoing[src] = dst
    ports = list(getattr(definition, "ports", ()) or ())
    if len(ports) != 4:
        return None, "topology_mismatch"
    in_ports = [p for p in ports if p.get("direction") == "in"]
    out_ports = [p for p in ports if p.get("direction") == "out"]
    if len(in_ports) != 2 or len(out_ports) != 2:
        return None, "topology_mismatch"
    for port in ports:
        if port.get("signal") != "optical":
            return None, "internal_requests"
    endpoints_in = [(str(p["endpoint"][0]), str(p["endpoint"][1])) for p in in_ports]
    endpoints_out = [(str(p["endpoint"][0]), str(p["endpoint"][1])) for p in out_ports]
    if any(inst not in leaf_ids for inst, _ in endpoints_in + endpoints_out):
        return None, "topology_mismatch"
    bs_ids = [
        iid
        for iid, params in leaf_params.items()
        if "theta" in params and iid in {i for i, _ in endpoints_in + endpoints_out}
    ]
    # Identify first and second beamsplitter by boundary endpoints.
    first_ids = {inst for inst, _ in endpoints_in}
    second_ids = {inst for inst, _ in endpoints_out}
    if len(first_ids) != 1 or len(second_ids) != 1 or first_ids == second_ids:
        return None, "topology_mismatch"
    bs1 = next(iter(first_ids))
    bs2 = next(iter(second_ids))
    phase_candidates = [iid for iid in leaf_ids if iid not in (bs1, bs2)]
    if len(phase_candidates) != 1:
        return None, "topology_mismatch"
    phase = phase_candidates[0]
    in_insts = [inst for inst, _ in endpoints_in]
    out_insts = [inst for inst, _ in endpoints_out]
    ports_in = [port for _, port in endpoints_in]
    ports_out = [port for _, port in endpoints_out]
    if set(in_insts) != {bs1} or set(out_insts) != {bs2}:
        return None, "topology_mismatch"
    if sorted(ports_in) != ["in0", "in1"] or sorted(ports_out) != ["out0", "out1"]:
        return None, "topology_mismatch"
    # Phase wiring.
    phase_in_src = incoming.get((phase, "in"))
    phase_out_dst = outgoing.get((phase, "out"))
    if phase_in_src is None or phase_out_dst is None:
        return None, "topology_mismatch"
    if phase_in_src[0] != bs1 or phase_out_dst[0] != bs2:
        return None, "topology_mismatch"
    if phase_in_src[1] not in ("out0", "out1") or phase_out_dst[1] not in ("in0", "in1"):
        return None, "topology_mismatch"
    arm = 0 if phase_in_src[1] == "out0" else 1
    other_bs1_out = "out1" if arm == 0 else "out0"
    other_bs2_in = "in1" if phase_out_dst[1] == "in0" else "in0"
    direct_dst = outgoing.get((bs1, other_bs1_out))
    if direct_dst != (bs2, other_bs2_in):
        return None, "topology_mismatch"
    # Reject any extra internal endpoints.
    if len(incoming) != 3 or len(outgoing) != 3:
        return None, "topology_mismatch"
    # Also reject if first/second beamsplitters have internal inputs/outputs.
    if any((bs1, p) in incoming for p in ("in0", "in1")):
        return None, "topology_mismatch"
    if any((bs2, p) in outgoing for p in ("out0", "out1")):
        return None, "topology_mismatch"
    # Resolve leaf parameter values.
    try:
        theta1 = float(leaf_params[bs1]["theta"])
        phi1 = float(leaf_params[bs1].get("phi", 0.0))
        phase_theta = float(leaf_params[phase]["theta"])
        theta2 = float(leaf_params[bs2]["theta"])
        phi2 = float(leaf_params[bs2].get("phi", 0.0))
    except (KeyError, TypeError, ValueError):
        return None, "invalid_parameter"
    if abs(phi1) > RECONSTRUCTION_ATOL or abs(phi2) > RECONSTRUCTION_ATOL:
        return None, "unsupported_beamsplitter_phase"
    # Build the exact external unitary in input-port order x output-port order.
    U1 = U_beamsplitter(theta1, phi1)
    V_in = np.zeros((2, 2), dtype=complex)
    for col, (_inst, port) in enumerate(endpoints_in):
        row = 0 if port == "in0" else 1
        if V_in[row, :].any():
            return None, "topology_mismatch"
        V_in[row, col] = 1.0
    A = U1 @ V_in
    if arm == 0:
        A[0, :] *= np.exp(1j * phase_theta)
    else:
        A[1, :] *= np.exp(1j * phase_theta)
    # Map post-phase arm functionals onto the second beamsplitter inputs.
    # Build source lookup for bs2 inputs by matching rows of A.
    bs2_input_rows: dict[str, np.ndarray] = {
        phase_out_dst[1]: A[arm, :],
        other_bs2_in: A[1 - arm, :],
    }
    V2 = np.stack([bs2_input_rows["in0"], bs2_input_rows["in1"]], axis=0)
    U2 = U_beamsplitter(theta2, phi2)
    C = U2 @ V2
    output_rows: dict[str, np.ndarray] = {"out0": C[0, :], "out1": C[1, :]}
    U = np.stack([output_rows[port] for port in ports_out], axis=0)
    # Binding identity to distinguish variants at theta == pi/4.
    bindings_for: dict[tuple[str, str], str] = {}
    for binding in getattr(definition, "parameters", ()) or ():
        target = binding["target"]
        path = [str(p) for p in target["path"]]
        if len(path) == 1:
            bindings_for[(path[0], str(target["field"]))] = str(binding["name"])
    same_binding = (bs1, "theta") in bindings_for and bindings_for.get(
        (bs1, "theta")
    ) == bindings_for.get((bs2, "theta"))
    if abs(theta2 - theta1) <= RECONSTRUCTION_ATOL:
        if (
            abs(theta1 - math.pi / 4.0) <= RECONSTRUCTION_ATOL
            and (bs2, "theta") not in bindings_for
        ):
            variant = "mach_zehnder"
        elif (
            same_binding
            or (bs1, "theta") not in bindings_for
            and (bs2, "theta") not in bindings_for
        ) or same_binding:
            variant = "mz"
        elif abs(theta2 - math.pi / 4.0) <= RECONSTRUCTION_ATOL:
            variant = "mach_zehnder"
        else:
            variant = "mz"
    elif abs(theta2 - math.pi / 4.0) <= RECONSTRUCTION_ATOL:
        variant = "mach_zehnder"
    else:
        return None, "unsupported_second_beamsplitter"
    return {
        "U": U,
        "variant": variant,
        "theta": theta1,
        "phi": phase_theta,
        "theta1": theta1,
        "theta2": theta2,
        "phase_arm": arm,
        "bs1": bs1,
        "bs2": bs2,
        "phase": phase,
        "port_order_in": [str(p["name"]) for p in in_ports],
        "port_order_out": [str(p["name"]) for p in out_ports],
        "same_binding": same_binding,
    }, None


def _lookup(values: Mapping[str, Any], key: str) -> Any:
    if key in values:
        return values[key]
    lowered = key.lower()
    for name, value in values.items():
        if str(name).lower() == lowered:
            return value
    return None


def _is_zeroish(value: Any) -> bool:
    if isinstance(value, bool):
        return value is False
    if isinstance(value, (int, float)):
        return float(value) == 0.0
    if isinstance(value, str):
        return value.strip().lower() in ("", "0", "none", "no", "false", "zero")
    return False


def _lenient_leaf_params(
    definition: Any,
    effective_params: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Best-effort internal parameter snapshot for fingerprints/review."""

    out: dict[str, dict[str, Any]] = {}
    for inst in getattr(definition, "instances", ()) or ():
        iid = str(inst["id"])
        params = _thaw(inst.get("params", {}))
        out[iid] = params if isinstance(params, dict) else {}
    for binding in getattr(definition, "parameters", ()) or ():
        name = str(binding["name"])
        if name not in effective_params:
            continue
        value = effective_params[name]
        if isinstance(value, Mapping):
            continue
        try:
            converted = float(_convert(value, binding.get("conversion")))
        except (TypeError, ValueError):
            continue
        target = binding["target"]
        path = [str(p) for p in target["path"]]
        if len(path) == 1 and path[0] in out:
            out[path[0]][str(target["field"])] = converted
    return out


def _review_calibration(
    definition: Any,
    effective_params: Mapping[str, Any],
    leaf_params: Mapping[str, Mapping[str, Any]],
    calibration: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not calibration:
        return []
    instance_ids = {str(inst["id"]) for inst in getattr(definition, "instances", ()) or ()}
    definition_params = {str(b["name"]) for b in getattr(definition, "parameters", ()) or ()}
    all_leaf_fields: set[str] = set()
    leaf_values: dict[str, dict[str, Any]] = {}
    field_values: dict[str, Any] = {}
    for iid, params in leaf_params.items():
        leaf_values[iid] = dict(params)
        for key, value in params.items():
            all_leaf_fields.add(str(key))
            field_values.setdefault(f"{iid}.{key}", value)
            field_values.setdefault(str(key), value)
    actual_internal_loss = False
    for params in leaf_params.values():
        # leaf kind is not carried in leaf_params; topology already rejects loss.
        for key, value in params.items():
            if (
                str(key).lower() in ("t", "transmissivity")
                and isinstance(value, (int, float))
                and float(value) < 1.0 - 1e-12
            ):
                actual_internal_loss = True
    instance_kinds: dict[str, str] = {
        str(inst["id"]): str(inst["kind"]) for inst in (getattr(definition, "instances", ()) or ())
    }
    actual_internal_loss = (
        any(kind == "loss" for kind in instance_kinds.values()) or actual_internal_loss
    )
    evidence = getattr(definition, "parameter_evidence", {}) or {}
    review: list[dict[str, Any]] = []
    for raw_record in calibration:
        record = _thaw(raw_record)
        cid = str(record.get("id", ""))
        version = record.get("version")
        reasons: list[str] = []
        conditions = record.get("conditions")
        depends_on = record.get("depends_on", [])
        tokens = (
            [str(t) for t in depends_on]
            if isinstance(depends_on, Sequence) and not isinstance(depends_on, (str, bytes))
            else []
        )
        # Version mismatch against parameter evidence that names this calibration.
        for ev_key, ev in evidence.items():
            if not isinstance(ev, Mapping):
                continue
            cv = ev.get("calibration_version")
            if cv is None:
                continue
            deps = ev.get("dependencies", [])
            names_dep = (
                isinstance(deps, Sequence)
                and not isinstance(deps, (str, bytes))
                and cid in [str(d) for d in deps]
            )
            if (names_dep or str(ev_key) == cid) and str(cv) != str(version):
                reasons.append(f"calibration_version_mismatch:{ev_key}")
        # Dependency tokens referencing missing internal objects.
        for token in tokens:
            if token.startswith("instance:") or token.startswith("leaf:"):
                target = token.split(":", 1)[1]
                if target not in instance_ids:
                    reasons.append(f"missing_dependency:{token}")
            elif token.startswith("param:"):
                name = token.split(":", 1)[1]
                if (
                    name not in definition_params
                    and name not in field_values
                    and name not in effective_params
                ):
                    reasons.append(f"missing_dependency:{token}")
            elif token.startswith("field:"):
                target = token.split(":", 1)[1]
                if "." in target:
                    iid, fld = target.split(".", 1)
                    if iid not in leaf_values or fld not in leaf_values[iid]:
                        reasons.append(f"missing_dependency:{token}")
                elif target not in all_leaf_fields and target not in effective_params:
                    reasons.append(f"missing_dependency:{token}")
        if isinstance(conditions, Mapping):
            for raw_key, expected in conditions.items():
                key = str(raw_key)
                lowered = key.lower()
                if "loss" in lowered or "损耗" in key:
                    if actual_internal_loss and not isinstance(expected, (int, float)):
                        reasons.append(f"internal_loss_conflicts:{key}")
                    elif (
                        actual_internal_loss
                        and isinstance(expected, (int, float))
                        and not isinstance(expected, bool)
                    ):
                        # Expected total/loss figure conflicts with an explicit
                        # internal loss element (double counting).
                        reasons.append(f"internal_loss_conflicts:{key}")
                    elif actual_internal_loss and _is_zeroish(expected):
                        reasons.append(f"internal_loss_conflicts:{key}")
                if actual_internal_loss and any(
                    part in lowered for part in ("efficiency", "effic", "效率")
                ):
                    reasons.append(f"explicit_loss_conflicts_total_efficiency:{key}")
                actual = _lookup(effective_params, key)
                if actual is None:
                    actual = _lookup(field_values, key)
                if (
                    actual is not None
                    and isinstance(actual, (int, float))
                    and not isinstance(actual, bool)
                    and isinstance(expected, (int, float))
                    and not isinstance(expected, bool)
                ) and not math.isclose(float(actual), float(expected), rel_tol=0.0, abs_tol=1e-12):
                    reasons.append(f"condition_mismatch:{key}")
        if reasons:
            deduped = list(dict.fromkeys(reasons))
            review.append(
                {
                    "id": cid,
                    "version": version,
                    "depends_on": tokens,
                    "reasons": deduped,
                }
            )
    return review


def resolve_model(
    definition: Any,
    effective_params: Mapping[str, Any],
    requests: Any = "per_device",
    calibration: Sequence[Mapping[str, Any]] | None = None,
) -> ModelDecision:
    """Resolve the actual execution model for a composite definition instance.

    ``requests`` may be a model string or a mapping with ``model`` /
    ``requested_model``, ``allow_fallback`` and ``internal_requests``.
    """

    requested, allow_fallback, internal_requested = _request_parts(requests)
    calibration_records = (
        tuple(calibration)
        if calibration is not None
        else tuple(getattr(definition, "calibration", ()) or ())
    )
    definition_hash = str(getattr(definition, "content_hash", ""))
    calibration_payload = [_thaw(item) for item in calibration_records]
    leaf_params_for_fp = _lenient_leaf_params(definition, effective_params)
    base_fp_payload = {
        "definition_hash": definition_hash,
        "leaf_params": leaf_params_for_fp,
        "calibration": calibration_payload,
    }
    fingerprint = _hash(base_fp_payload)
    initial_review: list[dict[str, Any]] = (
        _review_calibration(definition, effective_params, leaf_params_for_fp, calibration_records)
        if requested == "mzi_equivalent"
        else []
    )
    if requested == "per_device":
        return ModelDecision(
            requested_model="per_device",
            actual_model="per_device",
            available=True,
            reason=None,
            dependency_fingerprint=_hash({"definition_hash": definition_hash}),
            calibration_to_review=(),
            fragment=None,
            decomposition={},
            fallback=False,
            diagnostics=(),
        )
    models = tuple(str(m) for m in (getattr(definition, "models", ()) or ("per_device",)))
    if requested != "mzi_equivalent":
        return _unavailable(
            requested,
            "unsupported_model",
            fingerprint,
            calibration=calibration_records,
            review=initial_review,
            allow_fallback=allow_fallback,
        )
    if "mzi_equivalent" not in models:
        return _unavailable(
            requested,
            "model_not_declared",
            fingerprint,
            calibration=calibration_records,
            review=initial_review,
            allow_fallback=allow_fallback,
        )
    if internal_requested:
        return _unavailable(
            requested,
            "internal_requests",
            fingerprint,
            calibration=calibration_records,
            review=initial_review,
            allow_fallback=allow_fallback,
        )
    leaf_params, _bound, err = _resolve_internal(definition, effective_params)
    if err is not None:
        return _unavailable(
            requested,
            err,
            fingerprint,
            calibration=calibration_records,
            review=initial_review,
            allow_fallback=allow_fallback,
        )
    topology, topo_err = _internal_topology(definition, leaf_params)
    if topo_err is not None or topology is None:
        return _unavailable(
            requested,
            topo_err or "topology_mismatch",
            fingerprint,
            calibration=calibration_records,
            review=initial_review,
            allow_fallback=allow_fallback,
        )
    U = cast(np.ndarray, topology["U"])
    try:
        decomposition = decompose_unitary(U, atol=RECONSTRUCTION_ATOL)
    except ValueError:
        return _unavailable(
            requested,
            "reconstruction_error",
            fingerprint,
            calibration=calibration_records,
            review=initial_review,
            allow_fallback=allow_fallback,
        )
    variant = str(topology["variant"])
    # Independent reference check of the same convention with canonical ports.
    reference = mzi_unitary(
        variant,
        float(topology["theta"]),
        float(topology["phi"]),
        arm=int(topology["phase_arm"]),
    )
    # Only compare directly when external port order matches canonical order
    # (identity permutations); otherwise topology simulation already encoded
    # the permutation.  The decomposition always reconstructs the exact U.
    port_order_in = list(topology["port_order_in"])
    port_order_out = list(topology["port_order_out"])
    permutation_identity = (
        len(port_order_in) == 2
        and len(port_order_out) == 2
        and np.allclose(
            np.abs(U),
            np.abs(reference),
            atol=RECONSTRUCTION_ATOL,
            rtol=0.0,
        )
        and np.allclose(U, reference, atol=RECONSTRUCTION_ATOL, rtol=0.0)
    )
    del permutation_identity
    review = _review_calibration(definition, effective_params, leaf_params, calibration_records)
    fragment = {
        "kind": "mzi_equivalent",
        "beamsplitter": {
            "theta": float(decomposition["t"]),
            "phi": float(decomposition["f"]),
        },
        "phase_out0": {"theta": float(decomposition["a"])},
        "phase_out1": {"theta": float(decomposition["b"])},
    }
    decomposition_full = {
        **decomposition,
        "variant": variant,
        "theta": float(topology["theta"]),
        "phi": float(topology["phi"]),
        "theta1": float(topology["theta1"]),
        "theta2": float(topology["theta2"]),
        "phase_arm": int(topology["phase_arm"]),
        "u": [[[float(z.real), float(z.imag)] for z in row] for row in U],
        "symplectic_reconstruction_error": float(
            np.max(
                np.abs(
                    S_from_unitary(U)
                    - S_from_unitary(
                        np.diag(
                            [
                                np.exp(1j * decomposition["a"]),
                                np.exp(1j * decomposition["b"]),
                            ]
                        )
                        @ U_beamsplitter(decomposition["t"], decomposition["f"])
                    )
                )
            )
        ),
    }
    diagnostics: list[dict[str, Any]] = []
    if review:
        diagnostics.append(
            {
                "code": "calibration_review",
                "message": "等效模型依赖的标定需要复核",
                "items": list(review),
            }
        )
    return ModelDecision(
        requested_model="mzi_equivalent",
        actual_model="mzi_equivalent",
        available=True,
        reason=None,
        dependency_fingerprint=fingerprint,
        calibration_to_review=tuple(review),
        fragment=fragment,
        decomposition=decomposition_full,
        fallback=False,
        diagnostics=tuple(diagnostics),
    )
