"""Controlled approximation with explicit error bounds and evidence levels.

The strict path remains the default.  This module offers one opt-in
approximation: dropping cross-covariance blocks between declared mode groups
and treating the groups as independent marginals.  For a quadrature target
``w^T V w`` the error is bounded rigorously by

    |Δ(w^T V w)| <= sum_{i<j} 2 ||C_ij||_2 ||w_i|| ||w_j||

where ``C_ij`` is the complete cross-covariance block between groups ``i``
and ``j``.  The bound propagates through later unitary symplectic gates by
pulling the final target weights back to the approximation cut.  Requests
outside the declared domain, above tolerance, or requiring stronger evidence
fall back to the strict state, tighten to strict, or refuse explicitly.
Numerical/sampling agreement is never promoted to a proven bound.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.gaussian.analyse import is_physical
from cvsim.gaussian.state import GaussianState
from cvsim.symplectic import validate_symplectic
from cvsim.tdm.errors import TdmError

APPROXIMATION_VERSION = "controlled_approximation_v1"

EVIDENCE_MATHEMATICAL = "mathematical_equivalence"
EVIDENCE_BOUNDED = "bounded_approximation"
EVIDENCE_NUMERICAL = "numerical_comparison"
EVIDENCE_EMPIRICAL = "empirical"
EVIDENCE_UNVERIFIED = "unverified"
EVIDENCE_LEVELS = (
    EVIDENCE_MATHEMATICAL,
    EVIDENCE_BOUNDED,
    EVIDENCE_NUMERICAL,
    EVIDENCE_EMPIRICAL,
)
_EVIDENCE_RANK = {
    EVIDENCE_MATHEMATICAL: 0,
    EVIDENCE_BOUNDED: 1,
    EVIDENCE_NUMERICAL: 2,
    EVIDENCE_EMPIRICAL: 3,
    EVIDENCE_UNVERIFIED: 4,
}
_ON_VIOLATION = {"fallback_strict", "refuse", "tighten"}

__all__ = [
    "APPROXIMATION_VERSION",
    "ApproximationError",
    "ApproximationOutcome",
    "ApproximationPolicy",
    "ApproximationRefused",
    "ApproximationReport",
    "EVIDENCE_BOUNDED",
    "EVIDENCE_EMPIRICAL",
    "EVIDENCE_LEVELS",
    "EVIDENCE_MATHEMATICAL",
    "EVIDENCE_NUMERICAL",
    "EVIDENCE_UNVERIFIED",
    "NumericalEvidence",
    "assert_evidence",
    "cross_block_bound",
    "db_tolerance_to_variance_ratio",
    "decouple_state",
    "decouple_with_gates",
    "evaluate_numerical",
    "evidence_sufficient",
]


class ApproximationError(TdmError):
    """Invalid approximation request or configuration."""


class ApproximationRefused(TdmError):
    """Raised when the policy requires refusal rather than fallback."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "approximation_refused",
        report: ApproximationReport | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.report = report
        self.details = dict(details or {})
        super().__init__(message)


def evidence_sufficient(available: str, required: str) -> bool:
    """Whether ``available`` evidence meets or exceeds ``required`` strength."""

    if available not in _EVIDENCE_RANK:
        raise ApproximationError(f"unknown evidence level {available!r}")
    if required not in _EVIDENCE_RANK:
        raise ApproximationError(f"unknown required evidence level {required!r}")
    return _EVIDENCE_RANK[available] <= _EVIDENCE_RANK[required]


def assert_evidence(available: str, required: str) -> None:
    """Raise :class:`ApproximationRefused` if evidence is insufficient."""

    if not evidence_sufficient(available, required):
        raise ApproximationRefused(
            f"evidence {available!r} is insufficient for required {required!r}",
            code="evidence_insufficient",
            details={"available": available, "required": required},
        )


def db_tolerance_to_variance_ratio(db: float) -> float:
    """Variance ratio corresponding to a positive dB magnitude (e.g. 0.01 dB)."""

    if isinstance(db, bool) or not isinstance(db, (int, float)):
        raise ApproximationError("db tolerance must be a real number")
    value = float(db)
    if not math.isfinite(value):
        raise ApproximationError("db tolerance must be finite")
    return float(10.0 ** (abs(value) / 10.0))


@dataclass(frozen=True)
class ApproximationPolicy:
    """Explicit user-selected approximation tolerance, domain and fallback."""

    tolerance: float = 1e-3
    required_evidence: str = EVIDENCE_BOUNDED
    on_violation: str = "fallback_strict"
    domain: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.tolerance, bool) or not isinstance(
            self.tolerance, (int, float)
        ):
            raise ApproximationError("tolerance must be a real number")
        tolerance = float(self.tolerance)
        if not math.isfinite(tolerance) or tolerance < 0.0:
            raise ApproximationError("tolerance must be finite and >= 0")
        object.__setattr__(self, "tolerance", tolerance)
        if self.required_evidence not in _EVIDENCE_RANK:
            raise ApproximationError(
                f"unknown required_evidence {self.required_evidence!r}"
            )
        if self.on_violation not in _ON_VIOLATION:
            raise ApproximationError(
                f"unknown on_violation {self.on_violation!r}"
            )
        if not isinstance(self.domain, Mapping):
            raise ApproximationError("domain must be a mapping")
        cleaned: dict[str, float] = {}
        for key, raw in self.domain.items():
            if not isinstance(key, str) or not (
                key.startswith("max_") or key.startswith("min_")
            ):
                raise ApproximationError(
                    f"domain key {key!r} must start with max_ or min_"
                )
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ApproximationError(f"domain limit {key!r} must be real")
            value = float(raw)
            if not math.isfinite(value):
                raise ApproximationError(f"domain limit {key!r} must be finite")
            cleaned[key] = value
        object.__setattr__(self, "domain", cleaned)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tolerance": self.tolerance,
            "required_evidence": self.required_evidence,
            "on_violation": self.on_violation,
            "domain": dict(self.domain),
        }


@dataclass
class ApproximationReport:
    """Outcome evidence, bound and diagnostics of one approximation request."""

    status: str
    evidence: str
    candidate_evidence: str
    proven_bound: float | None
    tolerance: float
    actual_error: float | None
    within_bound: bool | None
    target_kind: str
    target_before: float | None
    target_after: float | None
    scanned_blocks: int
    dropped_blocks: int
    nonzero_cross_blocks: int
    reason: str
    domain_ok: bool
    domain_violations: tuple[str, ...]
    context: dict[str, Any]
    policy: dict[str, Any]
    version: str = APPROXIMATION_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "status": self.status,
            "evidence": self.evidence,
            "candidate_evidence": self.candidate_evidence,
            "proven_bound": self.proven_bound,
            "tolerance": self.tolerance,
            "actual_error": self.actual_error,
            "within_bound": self.within_bound,
            "target_kind": self.target_kind,
            "target_before": self.target_before,
            "target_after": self.target_after,
            "scanned_blocks": self.scanned_blocks,
            "dropped_blocks": self.dropped_blocks,
            "nonzero_cross_blocks": self.nonzero_cross_blocks,
            "reason": self.reason,
            "domain_ok": self.domain_ok,
            "domain_violations": list(self.domain_violations),
            "context": dict(self.context),
            "policy": dict(self.policy),
        }


@dataclass
class ApproximationOutcome:
    """Chosen state at the cut (and after later gates when requested)."""

    state: GaussianState
    final_state: GaussianState
    report: ApproximationReport


@dataclass(frozen=True)
class NumericalEvidence:
    """Numeric-only comparison against a reference; never a proven bound."""

    strict_value: float
    approx_value: float
    actual_error: float
    evidence: str = EVIDENCE_NUMERICAL
    proven_bound: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence": self.evidence,
            "strict_value": self.strict_value,
            "approx_value": self.approx_value,
            "actual_error": self.actual_error,
            "proven_bound": self.proven_bound,
        }


def evaluate_numerical(
    strict_value: float, approx_value: float
) -> NumericalEvidence:
    """Compare a candidate value with an independent strict result."""

    strict = _finite_scalar(strict_value, "strict_value")
    approx = _finite_scalar(approx_value, "approx_value")
    return NumericalEvidence(
        strict_value=strict,
        approx_value=approx,
        actual_error=abs(strict - approx),
        evidence=EVIDENCE_NUMERICAL,
        proven_bound=None,
    )


def _finite_scalar(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.number)):
        raise ApproximationError(f"{name} must be a real number")
    number = float(value)
    if not math.isfinite(number):
        raise ApproximationError(f"{name} must be finite")
    return number


def _validate_weights(weights: Any, nmode: int) -> np.ndarray:
    w = np.asarray(weights, dtype=float)
    if w.shape != (2 * nmode,):
        raise ApproximationError(
            f"target weights must have shape ({2 * nmode},), got {w.shape}"
        )
    if not np.all(np.isfinite(w)):
        raise ApproximationError("target weights must be finite")
    return w


def _group_indices(
    nmode: int, groups: Sequence[Sequence[int]]
) -> list[np.ndarray]:
    raw_groups: Any = groups
    if isinstance(raw_groups, (str, bytes)) or not isinstance(raw_groups, Sequence):
        raise ApproximationError("groups must be a non-empty sequence of mode lists")
    if not raw_groups:
        raise ApproximationError("groups must not be empty")
    parsed: list[list[int]] = []
    seen: set[int] = set()
    for gid, raw in enumerate(raw_groups):
        if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
            raise ApproximationError(f"group {gid} must be a sequence of mode indices")
        modes: list[int] = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, (int, np.integer)):
                raise ApproximationError("group mode indices must be integers")
            index = int(item)
            if not 0 <= index < nmode:
                raise ApproximationError(
                    f"group mode index {index} out of range for nmode={nmode}"
                )
            if index in seen:
                raise ApproximationError(f"mode {index} appears in more than one group")
            seen.add(index)
            modes.append(index)
        if not modes:
            raise ApproximationError(f"group {gid} is empty")
        parsed.append(modes)
    if seen != set(range(nmode)):
        missing = sorted(set(range(nmode)) - seen)
        raise ApproximationError(f"groups do not cover all modes; missing {missing}")
    return [
        np.asarray(modes + [nmode + mode for mode in modes], dtype=np.intp)
        for modes in parsed
    ]


def _validated_covariance(V: Any, *, name: str = "V") -> np.ndarray:
    """Validate and symmetrize a covariance matrix for bound computations."""

    try:
        matrix = np.asarray(V, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ApproximationError(f"{name} must be a real 2m x 2m matrix") from exc
    if matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1] or matrix.shape[0] % 2:
        raise ApproximationError(f"{name} must be a square 2m x 2m matrix")
    if not np.all(np.isfinite(matrix)):
        raise ApproximationError(f"{name} must contain only finite values")
    if not bool(np.allclose(matrix, matrix.T, rtol=1e-9, atol=1e-10)):
        raise ApproximationError(f"{name} must be symmetric")
    matrix = np.asarray(0.5 * (matrix + matrix.T), dtype=float)
    try:
        physical = is_physical(matrix)
    except (np.linalg.LinAlgError, ValueError) as exc:
        raise ApproximationError(f"{name} physicality check failed: {exc}") from exc
    if not physical:
        raise ApproximationError(
            f"{name} must be a physical covariance (V + iOmega/2 PSD)"
        )
    return matrix


def _cross_block_bound_from_matrix(
    matrix: np.ndarray,
    nmode: int,
    groups: Sequence[Sequence[int]],
    w: np.ndarray,
) -> tuple[float, list[np.ndarray], int, int]:
    indices = _group_indices(nmode, groups)
    w_groups = [w[idx] for idx in indices]
    norms = [float(np.linalg.norm(v)) for v in w_groups]
    bound = 0.0
    scanned = 0
    nonzero = 0
    for i in range(len(indices)):
        for j in range(i + 1, len(indices)):
            scanned += 1
            cross = matrix[np.ix_(indices[i], indices[j])]
            if np.any(cross != 0.0):
                nonzero += 1
            if cross.size == 0:
                continue
            try:
                spectral = float(np.linalg.svd(cross, compute_uv=False)[0])
            except np.linalg.LinAlgError as exc:
                raise ApproximationError(
                    "SVD of cross-covariance block failed"
                ) from exc
            if not math.isfinite(spectral):
                raise ApproximationError(
                    "SVD of cross-covariance block produced non-finite values"
                )
            bound += 2.0 * spectral * norms[i] * norms[j]
    return float(bound), indices, scanned, nonzero


def cross_block_bound(
    V: np.ndarray,
    groups: Sequence[Sequence[int]],
    weights: Sequence[float],
) -> tuple[float, list[np.ndarray], int, int]:
    """Rigorous quadrature-variance error bound when cross blocks are dropped.

    Returns ``(bound, xxpp_group_indices, scanned_blocks, nonzero_blocks)``.
    """

    matrix = _validated_covariance(V)
    nmode = matrix.shape[0] // 2
    w = _validate_weights(weights, nmode)
    return _cross_block_bound_from_matrix(matrix, nmode, groups, w)


def _decoupled_covariance(V: np.ndarray, indices: Sequence[np.ndarray]) -> np.ndarray:
    out = np.asarray(V, dtype=float).copy()
    for i in range(len(indices)):
        for j in range(i + 1, len(indices)):
            out[np.ix_(indices[i], indices[j])] = 0.0
            out[np.ix_(indices[j], indices[i])] = 0.0
    return np.asarray(0.5 * (out + out.T), dtype=float)


def _domain_violations(
    policy: ApproximationPolicy, context: Mapping[str, Any] | None
) -> list[str]:
    ctx = dict(context or {})
    violations: list[str] = []
    for key, limit in policy.domain.items():
        is_max = key.startswith("max_")
        field_name = key[4:]
        if field_name not in ctx:
            violations.append(f"domain_violation:{field_name}_missing")
            continue
        raw = ctx[field_name]
        if isinstance(raw, bool) or not isinstance(raw, (int, float, np.number)):
            violations.append(f"domain_violation:{field_name}_not_numeric")
            continue
        value = float(raw)
        if not math.isfinite(value):
            violations.append(f"domain_violation:{field_name}_non_finite")
            continue
        if is_max and value > limit:
            violations.append(f"domain_violation:{field_name}={value}>{limit}")
        elif not is_max and value < limit:
            violations.append(f"domain_violation:{field_name}={value}<{limit}")
    return violations


def _target_value(V: np.ndarray, w: np.ndarray) -> float:
    return float(w @ V @ w)


def _evaluate_decouple(
    state: GaussianState,
    groups: Sequence[Sequence[int]],
    weights: Sequence[float],
    *,
    policy: ApproximationPolicy,
    context: Mapping[str, Any] | None,
) -> ApproximationOutcome:
    if not isinstance(state, GaussianState):
        raise ApproximationError("state must be a GaussianState")
    if not isinstance(policy, ApproximationPolicy):
        raise ApproximationError("policy must be an ApproximationPolicy")
    ctx = dict(context or {})
    unsupported = [
        flag
        for flag in ("conditional_update", "feedback_propagation")
        if bool(ctx.get(flag))
    ]
    if unsupported:
        raise ApproximationRefused(
            "controlled approximation proof does not cover conditional updates "
            "or feedback propagation; use the strict path",
            code="conditional_feedback_unsupported",
            details={"flags": unsupported, "context": ctx},
        )
    V = _validated_covariance(state.V, name="state.V")
    nmode = V.shape[0] // 2
    w = _validate_weights(weights, nmode)
    bound, indices, scanned, nonzero = _cross_block_bound_from_matrix(
        V, nmode, groups, w
    )
    V_approx = _decoupled_covariance(V, indices)
    target_before = _target_value(V, w)
    target_after_approx = _target_value(V_approx, w)
    actual_error = abs(target_before - target_after_approx)
    domain_violations = _domain_violations(policy, context)
    domain_ok = not domain_violations
    exact = nonzero == 0
    candidate_evidence = (
        EVIDENCE_MATHEMATICAL if exact else EVIDENCE_BOUNDED
    )
    violations = list(domain_violations)
    if bound > policy.tolerance:
        violations.append(
            f"bound_exceeds_tolerance:{bound:.12g}>{policy.tolerance:.12g}"
        )
    if not evidence_sufficient(candidate_evidence, policy.required_evidence):
        violations.append(
            f"evidence_insufficient:{candidate_evidence}<{policy.required_evidence}"
        )
    strict_copy = GaussianState(V=V.copy(), rbar=state.rbar.copy())
    approx_copy = GaussianState(
        V=V_approx,
        rbar=state.rbar.copy(),
    )
    if not violations:
        status = "exact" if exact else "approximated"
        report = ApproximationReport(
            status=status,
            evidence=candidate_evidence,
            candidate_evidence=candidate_evidence,
            proven_bound=bound,
            tolerance=policy.tolerance,
            actual_error=0.0 if exact else actual_error,
            within_bound=True,
            target_kind="quadrature_variance",
            target_before=target_before,
            target_after=target_before if exact else target_after_approx,
            scanned_blocks=scanned,
            dropped_blocks=scanned,
            nonzero_cross_blocks=nonzero,
            reason="exact_zero_cross_block" if exact else "within_tolerance",
            domain_ok=domain_ok,
            domain_violations=tuple(domain_violations),
            context=dict(context or {}),
            policy=policy.to_dict(),
        )
        chosen = strict_copy if exact else approx_copy
        return ApproximationOutcome(state=chosen, final_state=chosen, report=report)
    reason = ";".join(violations)
    if policy.on_violation == "refuse":
        code = violations[0].split(":", 1)[0]
        report = ApproximationReport(
            status="refused",
            evidence=candidate_evidence,
            candidate_evidence=candidate_evidence,
            proven_bound=bound,
            tolerance=policy.tolerance,
            actual_error=actual_error,
            within_bound=actual_error <= bound + 1e-12,
            target_kind="quadrature_variance",
            target_before=target_before,
            target_after=target_after_approx,
            scanned_blocks=scanned,
            dropped_blocks=scanned,
            nonzero_cross_blocks=nonzero,
            reason=reason,
            domain_ok=domain_ok,
            domain_violations=tuple(domain_violations),
            context=dict(context or {}),
            policy=policy.to_dict(),
        )
        raise ApproximationRefused(
            f"controlled approximation refused: {reason}",
            code=code,
            report=report,
            details=report.to_dict(),
        )
    status = "tightened" if policy.on_violation == "tighten" else "fallback_strict"
    final_reason = (
        reason + ";tightened_to_strict" if status == "tightened" else reason
    )
    report = ApproximationReport(
        status=status,
        evidence=EVIDENCE_MATHEMATICAL,
        candidate_evidence=candidate_evidence,
        proven_bound=bound,
        tolerance=policy.tolerance,
        actual_error=0.0,
        within_bound=True,
        target_kind="quadrature_variance",
        target_before=target_before,
        target_after=target_before,
        scanned_blocks=scanned,
        dropped_blocks=0,
        nonzero_cross_blocks=nonzero,
        reason=final_reason,
        domain_ok=domain_ok,
        domain_violations=tuple(domain_violations),
        context=dict(context or {}),
        policy=policy.to_dict(),
    )
    return ApproximationOutcome(state=strict_copy, final_state=strict_copy, report=report)


def decouple_state(
    state: GaussianState,
    groups: Sequence[Sequence[int]],
    target_weights: Sequence[float],
    *,
    policy: ApproximationPolicy,
    context: Mapping[str, Any] | None = None,
) -> ApproximationOutcome:
    """Drop inter-group covariance blocks under explicit bounded policy."""

    return _evaluate_decouple(
        state, groups, target_weights, policy=policy, context=context
    )


def decouple_with_gates(
    state: GaussianState,
    groups: Sequence[Sequence[int]],
    gates: Sequence[np.ndarray],
    final_weights: Sequence[float],
    *,
    policy: ApproximationPolicy,
    context: Mapping[str, Any] | None = None,
) -> ApproximationOutcome:
    """Apply the approximation at a cut, then propagate through unitary gates."""

    if not isinstance(state, GaussianState):
        raise ApproximationError("state must be a GaussianState")
    _ = _validated_covariance(state.V, name="state.V")
    m = state.nmode
    w_final = _validate_weights(final_weights, m)
    identity = np.eye(2 * m, dtype=float)
    total = identity
    for index, raw_gate in enumerate(gates):
        gate = np.asarray(raw_gate, dtype=float)
        if gate.shape != (2 * m, 2 * m):
            raise ApproximationError(
                f"gate {index} shape {gate.shape} does not match ({2 * m}, {2 * m})"
            )
        if not np.all(np.isfinite(gate)):
            raise ApproximationError(f"gate {index} contains non-finite values")
        try:
            validate_symplectic(gate)
        except ValueError as exc:
            raise ApproximationError(f"gate {index} is not symplectic: {exc}") from exc
        total = gate @ total
    w_cut = total.T @ w_final
    outcome = _evaluate_decouple(
        state, groups, w_cut, policy=policy, context=context
    )
    chosen = outcome.state
    final_state = GaussianState(
        V=0.5 * (total @ chosen.V @ total.T + (total @ chosen.V @ total.T).T),
        rbar=total @ chosen.rbar,
    )
    return ApproximationOutcome(
        state=chosen,
        final_state=final_state,
        report=outcome.report,
    )
