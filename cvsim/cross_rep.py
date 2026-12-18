"""Cross-representation conversion and workflow layer (P6 V15).

The three representation packages (Gaussian, Fock, Bosonic) stay mutually
independent; this root-level module is the only place that knows all of them.
Conversions are explicit about what they preserve:

* Gaussian <-> single-component Bosonic is exact;
* multi-component Bosonic -> Gaussian requires ``allow_moment_projection``;
* Gaussian/Bosonic -> Fock is a declared truncated conversion with a policy
  on the trace deficit (no silent renormalisation);
* Fock -> Gaussian requires ``allow_lossy`` and reports its moment-projection
  loss and truncation tail.

Mode ordering is always interpreted as ``mode_order[j] == old mode placed at
new position j`` across all three representations.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.bosonic import channels as _bosonic_channels
from cvsim.bosonic import gates as _bosonic_gates
from cvsim.bosonic import observables as _bosonic_obs
from cvsim.bosonic.measure import pnr_probs as _bosonic_pnr_probs
from cvsim.bosonic.state import BosonicState, Component
from cvsim.bridge import bosonic_to_fock as _bridge_bosonic_to_fock
from cvsim.fock import channels as _fock_channels
from cvsim.fock import gates as _fock_gates
from cvsim.fock import observables as _fock_obs
from cvsim.fock.density import FockDensity
from cvsim.fock.gates import annihilation as _fock_annihilation
from cvsim.fock.state import FockState
from cvsim.gaussian import channels as _gaussian_channels
from cvsim.gaussian import gates as _gaussian_gates
from cvsim.gaussian import observables as _gaussian_obs
from cvsim.gaussian.state import GaussianState

CROSS_REP_VERSION = "cross_rep_v1"
EVIDENCE_EXACT = "exact"
EVIDENCE_TRUNCATED = "truncated_conversion"
EVIDENCE_MOMENT_PROJECTION = "moment_projection"
REPRESENTATIONS = ("gaussian", "fock", "bosonic")

__all__ = [
    "CROSS_REP_VERSION",
    "EVIDENCE_EXACT",
    "EVIDENCE_MOMENT_PROJECTION",
    "EVIDENCE_TRUNCATED",
    "REPRESENTATIONS",
    "ComparableMoments",
    "ConversionReport",
    "ConversionResult",
    "CrossRepResult",
    "CrossRepresentationError",
    "GateOp",
    "MeasurementDistribution",
    "TruncationPolicy",
    "apply_cross_rep_gate",
    "bosonic_to_fock",
    "bosonic_to_gaussian",
    "comparable_moments",
    "convert_state",
    "fock_to_gaussian",
    "gaussian_to_bosonic",
    "gaussian_to_fock",
    "measurement_distribution",
    "permute_modes",
    "run_cross_representation_program",
]

_FockLike = FockState | FockDensity


class CrossRepresentationError(ValueError):
    """Stable-code error for unsupported or unreliable cross-rep requests."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "cross_representation_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.details = dict(details or {})
        super().__init__(message)


def _json_safe(value: Any) -> Any:
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


@dataclass(frozen=True)
class TruncationPolicy:
    """Warn/fail thresholds for the trace deficit of truncated conversions."""

    warn_tail: float = 1e-6
    fail_tail: float = 1e-3

    def __post_init__(self) -> None:
        for name in ("warn_tail", "fail_tail"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CrossRepresentationError(
                    f"{name} must be a real number, got {value!r}",
                    code="invalid_policy",
                    details={"field": name, "value": repr(value)},
                )
            if not math.isfinite(float(value)) or float(value) < 0.0:
                raise CrossRepresentationError(
                    f"{name} must be finite and >= 0, got {value!r}",
                    code="invalid_policy",
                    details={"field": name, "value": repr(value)},
                )
        if self.fail_tail < self.warn_tail:
            raise CrossRepresentationError(
                f"fail_tail ({self.fail_tail}) must be >= warn_tail ({self.warn_tail})",
                code="invalid_policy",
                details={
                    "warn_tail": self.warn_tail,
                    "fail_tail": self.fail_tail,
                },
            )


@dataclass(frozen=True)
class ConversionReport:
    """Honesty metadata attached to every conversion result."""

    direction: str
    source: str
    target: str
    mode_order: tuple[int, ...]
    cutoff: int | None = None
    truncation_tail: float | None = None
    evidence: str = EVIDENCE_EXACT
    information_loss: str | None = None
    renormalized: bool = False
    warnings: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "source": self.source,
            "target": self.target,
            "mode_order": list(self.mode_order),
            "cutoff": self.cutoff,
            "truncation_tail": self.truncation_tail,
            "evidence": self.evidence,
            "information_loss": self.information_loss,
            "renormalized": self.renormalized,
            "warnings": list(self.warnings),
            "details": _json_safe(self.details),
        }


@dataclass
class ConversionResult:
    state: Any
    report: ConversionReport


@dataclass
class ComparableMoments:
    """First and second quadrature moments in a representation-independent form."""

    representation: str
    nmode: int
    rbar: np.ndarray
    covariance: np.ndarray
    mean_photon: float
    truncation_tail: float | None = None
    trace: float = 1.0
    renormalized: bool = False
    evidence: str = EVIDENCE_EXACT

    @property
    def V(self) -> np.ndarray:
        return self.covariance

    def to_dict(self) -> dict[str, Any]:
        return {
            "representation": self.representation,
            "nmode": self.nmode,
            "rbar": self.rbar.tolist(),
            "covariance": self.covariance.tolist(),
            "mean_photon": self.mean_photon,
            "truncation_tail": self.truncation_tail,
            "trace": self.trace,
            "renormalized": self.renormalized,
            "evidence": self.evidence,
        }


@dataclass
class MeasurementDistribution:
    kind: str
    representation: str
    mode: int
    phi: float = 0.0
    probabilities: np.ndarray | None = None
    mean: float | None = None
    variance: float | None = None
    truncation_tail: float | None = None
    evidence: str = EVIDENCE_EXACT
    warnings: tuple[str, ...] = ()


@dataclass
class CrossRepResult:
    source_representation: str
    target_representation: str
    run_mode: str
    state: Any
    moments: ComparableMoments | None = None
    measurements: dict[str, MeasurementDistribution] = field(default_factory=dict)
    report: ConversionReport | None = None
    gate_count: int = 0


@dataclass(frozen=True)
class GateOp:
    name: str
    params: Mapping[str, Any] = field(default_factory=dict)


# -- validation helpers ------------------------------------------------------


def _require_rep(representation: object) -> str:
    if not isinstance(representation, str) or representation not in REPRESENTATIONS:
        raise CrossRepresentationError(
            f"unknown representation {representation!r}; expected one of {REPRESENTATIONS}",
            code="unknown_representation",
            details={"representation": representation},
        )
    return representation


def _require_gaussian(state: Any, fn: str) -> GaussianState:
    if not isinstance(state, GaussianState):
        raise CrossRepresentationError(
            f"{fn}: expected GaussianState, got {type(state).__name__}",
            code="type_mismatch",
            details={"expected": "gaussian", "got": type(state).__name__},
        )
    return state


def _require_bosonic(state: Any, fn: str) -> BosonicState:
    if not isinstance(state, BosonicState):
        raise CrossRepresentationError(
            f"{fn}: expected BosonicState, got {type(state).__name__}",
            code="type_mismatch",
            details={"expected": "bosonic", "got": type(state).__name__},
        )
    return state


def _require_fock(state: Any, fn: str) -> _FockLike:
    if not isinstance(state, (FockState, FockDensity)):
        raise CrossRepresentationError(
            f"{fn}: expected FockState or FockDensity, got {type(state).__name__}",
            code="type_mismatch",
            details={"expected": "fock", "got": type(state).__name__},
        )
    return state


def _validate_cutoff(cutoff: object) -> int:
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, np.integer)):
        raise CrossRepresentationError(
            f"cutoff must be a positive integer, got {cutoff!r}",
            code="invalid_cutoff",
            details={"cutoff": cutoff},
        )
    value = int(cutoff)
    if value < 1:
        raise CrossRepresentationError(
            f"cutoff must be >= 1, got {value}",
            code="invalid_cutoff",
            details={"cutoff": value},
        )
    return value


def _validate_policy(policy: object) -> TruncationPolicy:
    if not isinstance(policy, TruncationPolicy):
        raise CrossRepresentationError(
            f"policy must be a TruncationPolicy, got {type(policy).__name__}",
            code="invalid_policy",
            details={"policy_type": type(policy).__name__},
        )
    return policy


def _mode_order_for(mode_order: Sequence[int] | None, nmode: int) -> tuple[int, ...]:
    if mode_order is None:
        return tuple(range(nmode))
    if isinstance(mode_order, (str, bytes)):
        raise CrossRepresentationError(
            "mode_order must be a permutation of 0..nmode-1",
            code="invalid_mode_order",
            details={"mode_order": str(mode_order), "nmode": nmode},
        )
    try:
        seq = list(mode_order)
    except TypeError as exc:
        raise CrossRepresentationError(
            "mode_order must be an iterable of mode indices",
            code="invalid_mode_order",
            details={"nmode": nmode},
        ) from exc
    if len(seq) != nmode:
        raise CrossRepresentationError(
            f"mode_order must have length {nmode}, got {len(seq)}",
            code="invalid_mode_order",
            details={"mode_order": seq, "nmode": nmode},
        )
    out: list[int] = []
    for value in seq:
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
            raise CrossRepresentationError(
                f"mode_order entries must be integers, got {value!r}",
                code="invalid_mode_order",
                details={"mode_order": seq, "nmode": nmode},
            )
        out.append(int(value))
    if sorted(out) != list(range(nmode)):
        raise CrossRepresentationError(
            f"mode_order must be a permutation of 0..{nmode - 1}, got {out}",
            code="invalid_mode_order",
            details={"mode_order": out, "nmode": nmode},
        )
    return tuple(out)


def _validate_mode(mode: object, nmode: int) -> int:
    if isinstance(mode, bool) or not isinstance(mode, (int, np.integer)):
        raise CrossRepresentationError(
            f"mode must be an integer, got {mode!r}",
            code="invalid_mode",
            details={"mode": mode, "nmode": nmode},
        )
    value = int(mode)
    if not 0 <= value < nmode:
        raise CrossRepresentationError(
            f"mode {value} out of range for nmode={nmode}",
            code="invalid_mode",
            details={"mode": value, "nmode": nmode},
        )
    return value


def _check_supported_fock_modes(nmode: int) -> None:
    if nmode not in (1, 2):
        raise CrossRepresentationError(
            f"cross-representation Fock conversion supports 1..2 modes; got nmode={nmode}",
            code="unsupported_mode_count",
            details={"nmode": nmode},
        )


def _check_gaussian_physical(state: GaussianState, fn: str) -> None:
    if not (
        np.all(np.isfinite(state.V)) and np.all(np.isfinite(state.rbar))
    ):
        raise CrossRepresentationError(
            f"{fn}: Gaussian state contains non-finite moments",
            code="nonphysical_state",
            details={"nmode": state.nmode},
        )
    if not state.is_physical(atol=1e-7):
        raise CrossRepresentationError(
            f"{fn}: Gaussian state is not physical",
            code="nonphysical_state",
            details={"nmode": state.nmode},
        )


# -- mode permutation --------------------------------------------------------


def _permute_gaussian(state: GaussianState, order: tuple[int, ...]) -> GaussianState:
    m = state.nmode
    if order == tuple(range(m)):
        return state.copy()
    idx = np.asarray(list(order) + [m + i for i in order], dtype=int)
    return GaussianState(
        V=state.V[np.ix_(idx, idx)].copy(),
        rbar=state.rbar[idx].copy(),
    )


def _permute_bosonic(state: BosonicState, order: tuple[int, ...]) -> BosonicState:
    m = state.nmode
    if order == tuple(range(m)):
        return BosonicState(
            components=[
                Component(V=c.V.copy(), rbar=c.rbar.copy(), w=c.w)
                for c in state.components
            ]
        )
    idx = np.asarray(list(order) + [m + i for i in order], dtype=int)
    return BosonicState(
        components=[
            Component(
                V=c.V[np.ix_(idx, idx)].copy(),
                rbar=c.rbar[idx].copy(),
                w=c.w,
            )
            for c in state.components
        ]
    )


def _permute_fock(state: _FockLike, order: tuple[int, ...]) -> _FockLike:
    m = state.nmode
    if order == tuple(range(m)):
        return state.copy()
    n = state.cutoff
    if isinstance(state, FockState):
        tensor = state.amps.reshape((n,) * m)
        permuted = np.transpose(tensor, axes=list(order)).reshape(state.amps.shape)
        return FockState(
            amps=np.asarray(permuted).copy(),
            tail=state.tail,
            _source=state._source,
        )
    tensor = state.rho.reshape((n,) * (2 * m))
    axes = list(order) + [m + i for i in order]
    permuted = np.transpose(tensor, axes=axes).reshape(state.rho.shape)
    return FockDensity(
        rho=np.asarray(permuted).copy(),
        nmode=m,
        _nbar=state._nbar,
    )


def permute_modes(
    state: Any,
    representation: str,
    mode_order: Sequence[int] | None,
) -> Any:
    """Permute modes with ``mode_order[j] == old mode at new position j``."""
    rep = _require_rep(representation)
    if rep == "gaussian":
        gs = _require_gaussian(state, "permute_modes")
        order = _mode_order_for(mode_order, gs.nmode)
        return _permute_gaussian(gs, order)
    if rep == "bosonic":
        bs = _require_bosonic(state, "permute_modes")
        if not bs.components:
            raise CrossRepresentationError(
                "permute_modes: empty BosonicState",
                code="empty_state",
            )
        order = _mode_order_for(mode_order, bs.nmode)
        return _permute_bosonic(bs, order)
    fs = _require_fock(state, "permute_modes")
    order = _mode_order_for(mode_order, fs.nmode)
    return _permute_fock(fs, order)


# -- Fock moments helpers ----------------------------------------------------


def _fock_trace(state: _FockLike) -> float:
    if isinstance(state, FockState):
        vector = state.amps.ravel()
        return float(np.vdot(vector, vector).real)
    return float(np.trace(state.rho).real)


def _fock_analytic_tail(state: _FockLike) -> float | None:
    tail = state.tail
    return None if tail is None else float(tail)


_TRACE_TOL = 1e-6


def _validate_fock_trace(trace: float, *, fn: str = "fock state") -> float:
    if not math.isfinite(trace):
        raise CrossRepresentationError(
            f"{fn}: Fock state trace is not finite",
            code="nonphysical_moments",
            details={"trace": trace},
        )
    if abs(trace) < 1e-15:
        raise CrossRepresentationError(
            f"{fn}: Fock state has zero trace",
            code="zero_trace",
            details={"trace": trace},
        )
    if trace < 0.0:
        raise CrossRepresentationError(
            f"{fn}: Fock state has negative trace {trace}",
            code="nonphysical_moments",
            details={"trace": trace},
        )
    if trace > 1.0 + _TRACE_TOL:
        raise CrossRepresentationError(
            f"{fn}: Fock state trace {trace} exceeds 1",
            code="nonphysical_moments",
            details={"trace": trace},
        )
    return trace


def _fock_tail_estimate(state: _FockLike) -> float:
    trace = _validate_fock_trace(_fock_trace(state))
    deficit = max(0.0, 1.0 - trace)
    analytic = _fock_analytic_tail(state)
    if analytic is None:
        return deficit
    if not math.isfinite(analytic):
        raise CrossRepresentationError(
            "Fock state analytic tail is not finite",
            code="nonphysical_moments",
            details={"analytic_tail": analytic},
        )
    return max(0.0, analytic)


def _enforce_truncation_policy(
    tail: float,
    policy: TruncationPolicy,
    *,
    direction: str,
    cutoff: int,
    nmode: int,
) -> tuple[str, ...]:
    if not math.isfinite(tail):
        raise CrossRepresentationError(
            f"{direction}: truncation tail is not finite",
            code="nonphysical_moments",
            details={"cutoff": cutoff, "nmode": nmode},
        )
    tail_f = max(0.0, tail)
    if tail_f > policy.fail_tail:
        raise CrossRepresentationError(
            f"{direction}: truncation tail {tail_f:.3e} exceeds fail_tail "
            f"{policy.fail_tail:.3e} at cutoff={cutoff}",
            code="truncation_budget_exceeded",
            details={
                "truncation_tail": tail_f,
                "warn_tail": policy.warn_tail,
                "fail_tail": policy.fail_tail,
                "cutoff": cutoff,
                "nmode": nmode,
            },
        )
    if tail_f > policy.warn_tail:
        return ("truncation_tail_above_warning",)
    return ()


def _annihilation_mode(cutoff: int, nmode: int, mode: int) -> np.ndarray:
    a = _fock_annihilation(cutoff)
    eye = np.eye(cutoff, dtype=complex)
    if nmode == 1:
        if mode != 0:
            raise IndexError("mode out of range")
        return a
    if nmode == 2:
        if mode == 0:
            return np.kron(a, eye)
        if mode == 1:
            return np.kron(eye, a)
    raise IndexError("mode out of range")


def _fock_expect(state: _FockLike, operator: np.ndarray) -> complex:
    if isinstance(state, FockState):
        vector = state.amps.ravel()
        return complex(np.vdot(vector, operator @ vector))
    return complex(np.trace(state.rho @ operator))


def _real_expectation(value: complex, name: str) -> float:
    if not (math.isfinite(value.real) and math.isfinite(value.imag)):
        raise CrossRepresentationError(
            f"{name} produced a non-finite expectation",
            code="nonphysical_moments",
        )
    if abs(value.imag) > 1e-6:
        raise CrossRepresentationError(
            f"{name} has a non-negligible imaginary part {value.imag}",
            code="nonphysical_moments",
        )
    return float(value.real)


def _fock_moments_raw(
    state: _FockLike,
    *,
    normalize: bool = True,
) -> tuple[np.ndarray, np.ndarray, float, bool]:
    nmode = state.nmode
    if nmode not in (1, 2):
        raise CrossRepresentationError(
            f"Fock moment extraction supports 1..2 modes; got nmode={nmode}",
            code="unsupported_mode_count",
            details={"nmode": nmode},
        )
    if not normalize:
        raise CrossRepresentationError(
            "unnormalized Fock moments are not supported; comparable_moments "
            "requires normalize=True",
            code="unnormalized_fock_moments",
            details={"nmode": nmode},
        )
    trace = _validate_fock_trace(
        _fock_trace(state), fn="fock moment extraction"
    )
    cutoff = state.cutoff
    sqrt2 = math.sqrt(2.0)
    x_ops: list[np.ndarray] = []
    p_ops: list[np.ndarray] = []
    for mode in range(nmode):
        a = _annihilation_mode(cutoff, nmode, mode)
        ad = a.conj().T
        x_ops.append((a + ad) / sqrt2)
        p_ops.append((a - ad) / (1j * sqrt2))
    ops = x_ops + p_ops
    dim = 2 * nmode
    raw_mean = np.zeros(dim, dtype=float)
    for i, op in enumerate(ops):
        raw_mean[i] = _real_expectation(_fock_expect(state, op), f"<R_{i}>")
    raw_second = np.zeros((dim, dim), dtype=float)
    for i in range(dim):
        for j in range(i, dim):
            sym = 0.5 * (ops[i] @ ops[j] + ops[j] @ ops[i])
            value = _real_expectation(
                _fock_expect(state, sym), f"<{{R_{i},R_{j}}}>"
            )
            raw_second[i, j] = value
            raw_second[j, i] = value
    renormalized = abs(trace - 1.0) > 1e-12
    mean = raw_mean / trace
    second = raw_second / trace
    covariance = second - np.outer(mean, mean)
    covariance = 0.5 * (covariance + covariance.T)
    return mean, covariance, trace, renormalized


def _mean_photon_from_moments(
    rbar: np.ndarray,
    covariance: np.ndarray,
    nmode: int,
) -> float:
    total = 0.0
    for i in range(nmode):
        total += 0.5 * (
            float(covariance[i, i])
            + float(covariance[nmode + i, nmode + i])
            + float(rbar[i]) ** 2
            + float(rbar[nmode + i]) ** 2
            - 1.0
        )
    return float(total)


def _require_physical_moments(
    rbar: np.ndarray,
    covariance: np.ndarray,
    fn: str,
) -> None:
    candidate = GaussianState(V=covariance, rbar=rbar)
    if not candidate.is_physical(atol=1e-7):
        raise CrossRepresentationError(
            f"{fn}: extracted second moments violate the uncertainty relation",
            code="nonphysical_moments",
            details={"nmode": candidate.nmode},
        )


def _validate_bosonic_finite(bs: BosonicState, fn: str) -> None:
    for index, comp in enumerate(bs.components):
        if not (math.isfinite(comp.w.real) and math.isfinite(comp.w.imag)):
            raise CrossRepresentationError(
                f"{fn}: component {index} weight is not finite",
                code="nonphysical_weights",
                details={"component": index, "weight": repr(comp.w)},
            )
        if not (
            np.all(np.isfinite(comp.V)) and np.all(np.isfinite(comp.rbar))
        ):
            raise CrossRepresentationError(
                f"{fn}: component {index} moments are not finite",
                code="nonphysical_moments",
                details={"component": index},
            )


def _bosonic_moments(
    bs: BosonicState,
    fn: str,
    *,
    require_real_weights: bool,
    imag_tol: float,
) -> tuple[np.ndarray, np.ndarray, complex]:
    _validate_bosonic_finite(bs, fn)
    nmode = bs.nmode
    weights = np.asarray([c.w for c in bs.components], dtype=complex)
    if require_real_weights and float(np.max(np.abs(weights.imag))) > imag_tol:
        raise CrossRepresentationError(
            f"{fn}: moment projection requires real component weights",
            code="complex_weights_not_gaussian",
            details={"nmode": nmode},
        )
    weight_sum = complex(np.sum(weights))
    if abs(weight_sum) < 1e-15:
        raise CrossRepresentationError(
            f"{fn}: Bosonic weights sum to zero",
            code="zero_trace",
            details={"weight_sum": str(weight_sum)},
        )
    if abs(weight_sum - 1.0) > 1e-6:
        raise CrossRepresentationError(
            f"{fn}: component weights must sum to 1, got {weight_sum}",
            code="unnormalized_component",
            details={"weight_sum": str(weight_sum)},
        )
    mean_c = np.zeros(2 * nmode, dtype=complex)
    second_c = np.zeros((2 * nmode, 2 * nmode), dtype=complex)
    for comp, weight in zip(bs.components, weights, strict=True):
        mean_c += weight * comp.rbar
        second_c += weight * (
            comp.V.astype(complex) + np.outer(comp.rbar, comp.rbar)
        )
    mean_c /= weight_sum
    second_c /= weight_sum
    if not (np.all(np.isfinite(mean_c)) and np.all(np.isfinite(second_c))):
        raise CrossRepresentationError(
            f"{fn}: Bosonic mixture moments are not finite",
            code="nonphysical_moments",
            details={"nmode": nmode},
        )
    if float(np.max(np.abs(mean_c.imag))) > imag_tol:
        raise CrossRepresentationError(
            f"{fn}: mixture first moments are not real",
            code="complex_moment",
            details={"nmode": nmode},
        )
    rbar = np.asarray(mean_c.real, dtype=float).copy()
    covariance_c = second_c - np.outer(mean_c, mean_c)
    if not np.all(np.isfinite(covariance_c)):
        raise CrossRepresentationError(
            f"{fn}: Bosonic mixture covariance is not finite",
            code="nonphysical_moments",
            details={"nmode": nmode},
        )
    if float(np.max(np.abs(covariance_c.imag))) > imag_tol:
        raise CrossRepresentationError(
            f"{fn}: mixture second moments are not real",
            code="complex_moment",
            details={"nmode": nmode},
        )
    covariance = np.asarray(covariance_c.real, dtype=float)
    covariance = 0.5 * (covariance + covariance.T)
    return rbar, covariance, weight_sum


# -- conversions -------------------------------------------------------------


def gaussian_to_bosonic(
    state: Any,
    *,
    mode_order: Sequence[int] | None = None,
) -> ConversionResult:
    gs = _require_gaussian(state, "gaussian_to_bosonic")
    _check_gaussian_physical(gs, "gaussian_to_bosonic")
    order = _mode_order_for(mode_order, gs.nmode)
    ordered = _permute_gaussian(gs, order)
    out = BosonicState.from_gaussian(ordered)
    report = ConversionReport(
        direction="gaussian->bosonic",
        source="gaussian",
        target="bosonic",
        mode_order=order,
        cutoff=None,
        truncation_tail=None,
        evidence=EVIDENCE_EXACT,
        information_loss=None,
        renormalized=False,
        warnings=(),
        details={"components": 1, "nmode": gs.nmode},
    )
    return ConversionResult(state=out, report=report)


def bosonic_to_gaussian(
    state: Any,
    *,
    mode_order: Sequence[int] | None = None,
    allow_moment_projection: bool = False,
) -> ConversionResult:
    bs = _require_bosonic(state, "bosonic_to_gaussian")
    if not bs.components:
        raise CrossRepresentationError(
            "bosonic_to_gaussian: empty BosonicState",
            code="empty_state",
        )
    order = _mode_order_for(mode_order, bs.nmode)
    ordered = _permute_bosonic(bs, order)
    nmode = ordered.nmode
    _validate_bosonic_finite(ordered, "bosonic_to_gaussian")
    if ordered.n_components == 1:
        comp = ordered.components[0]
        if abs(comp.w - 1.0) > 1e-8:
            raise CrossRepresentationError(
                f"single-component BosonicState must have weight 1, got {comp.w}",
                code="unnormalized_component",
                details={"weight": comp.w},
            )
        if float(np.max(np.abs(comp.rbar.imag))) > 1e-8:
            raise CrossRepresentationError(
                "bosonic component has a complex centre that a real Gaussian mean "
                "cannot represent",
                code="complex_mean_not_gaussian",
                details={"nmode": nmode},
            )
        out = GaussianState(V=comp.V.copy(), rbar=np.real(comp.rbar).copy())
        _check_gaussian_physical(out, "bosonic_to_gaussian")
        report = ConversionReport(
            direction="bosonic->gaussian",
            source="bosonic",
            target="gaussian",
            mode_order=order,
            cutoff=None,
            truncation_tail=None,
            evidence=EVIDENCE_EXACT,
            information_loss=None,
            renormalized=False,
            warnings=(),
            details={"components": 1, "nmode": nmode},
        )
        return ConversionResult(state=out, report=report)

    if not allow_moment_projection:
        raise CrossRepresentationError(
            "bosonic state has multiple components; second-moment Gaussian "
            "projection loses non-Gaussian information (pass "
            "allow_moment_projection=True to request it explicitly)",
            code="multi_component_not_gaussian",
            details={"components": ordered.n_components, "nmode": nmode},
        )
    rbar, covariance, _ = _bosonic_moments(
        ordered,
        "bosonic_to_gaussian",
        require_real_weights=True,
        imag_tol=1e-8,
    )
    _require_physical_moments(rbar, covariance, "bosonic_to_gaussian")
    out = GaussianState(V=covariance.copy(), rbar=rbar.copy())
    report = ConversionReport(
        direction="bosonic->gaussian",
        source="bosonic",
        target="gaussian",
        mode_order=order,
        cutoff=None,
        truncation_tail=None,
        evidence=EVIDENCE_MOMENT_PROJECTION,
        information_loss="non_gaussian_mixture",
        renormalized=False,
        warnings=(),
        details={"components": ordered.n_components, "nmode": nmode},
    )
    return ConversionResult(state=out, report=report)


def _finalize_fock_conversion(
    rho: FockDensity,
    *,
    direction: str,
    source: str,
    mode_order: tuple[int, ...],
    cutoff: int,
    policy: TruncationPolicy,
    extra_details: Mapping[str, Any] | None = None,
) -> ConversionResult:
    trace = _validate_fock_trace(
        float(np.trace(rho.rho).real), fn=direction
    )
    tail = max(0.0, 1.0 - trace)
    warnings = _enforce_truncation_policy(
        tail,
        policy,
        direction=direction,
        cutoff=cutoff,
        nmode=rho.nmode,
    )
    details: dict[str, Any] = {
        "trace": trace,
        "nmode": rho.nmode,
        "warn_tail": policy.warn_tail,
        "fail_tail": policy.fail_tail,
    }
    if extra_details:
        details.update(extra_details)
    report = ConversionReport(
        direction=direction,
        source=source,
        target="fock",
        mode_order=mode_order,
        cutoff=cutoff,
        truncation_tail=tail,
        evidence=EVIDENCE_TRUNCATED,
        information_loss="fock_truncation",
        renormalized=False,
        warnings=warnings,
        details=details,
    )
    return ConversionResult(state=rho, report=report)


def _kernel_bosonic_to_fock(
    bs: BosonicState,
    *,
    cutoff: int,
    policy: TruncationPolicy,
    direction: str,
    source: str,
    mode_order: tuple[int, ...],
    extra_details: Mapping[str, Any] | None = None,
) -> ConversionResult:
    try:
        rho = _bridge_bosonic_to_fock(bs, cutoff=cutoff)
    except ValueError as exc:
        message = str(exc)
        if "1..2 modes" in message:
            code = "unsupported_mode_count"
        elif "mixed" in message:
            code = "unsupported_mixed_component"
        else:
            code = "conversion_failed"
        raise CrossRepresentationError(
            f"{direction}: {message}",
            code=code,
            details={"cutoff": cutoff, "nmode": bs.nmode},
        ) from exc
    return _finalize_fock_conversion(
        rho,
        direction=direction,
        source=source,
        mode_order=mode_order,
        cutoff=cutoff,
        policy=policy,
        extra_details=extra_details,
    )


def gaussian_to_fock(
    state: Any,
    *,
    cutoff: int,
    mode_order: Sequence[int] | None = None,
    policy: TruncationPolicy | None = None,
) -> ConversionResult:
    gs = _require_gaussian(state, "gaussian_to_fock")
    cutoff_i = _validate_cutoff(cutoff)
    policy_i = _validate_policy(policy if policy is not None else TruncationPolicy())
    _check_gaussian_physical(gs, "gaussian_to_fock")
    _check_supported_fock_modes(gs.nmode)
    order = _mode_order_for(mode_order, gs.nmode)
    ordered = _permute_gaussian(gs, order)
    bs = BosonicState.from_gaussian(ordered)
    return _kernel_bosonic_to_fock(
        bs,
        cutoff=cutoff_i,
        policy=policy_i,
        direction="gaussian->fock",
        source="gaussian",
        mode_order=order,
        extra_details={"input_nmode": gs.nmode},
    )


def bosonic_to_fock(
    state: Any,
    *,
    cutoff: int,
    mode_order: Sequence[int] | None = None,
    policy: TruncationPolicy | None = None,
) -> ConversionResult:
    bs = _require_bosonic(state, "bosonic_to_fock")
    if not bs.components:
        raise CrossRepresentationError(
            "bosonic_to_fock: empty BosonicState",
            code="empty_state",
        )
    cutoff_i = _validate_cutoff(cutoff)
    policy_i = _validate_policy(policy if policy is not None else TruncationPolicy())
    _check_supported_fock_modes(bs.nmode)
    order = _mode_order_for(mode_order, bs.nmode)
    ordered = _permute_bosonic(bs, order)
    return _kernel_bosonic_to_fock(
        ordered,
        cutoff=cutoff_i,
        policy=policy_i,
        direction="bosonic->fock",
        source="bosonic",
        mode_order=order,
        extra_details={
            "components": bs.n_components,
            "input_nmode": bs.nmode,
        },
    )


def fock_to_gaussian(
    state: Any,
    *,
    mode_order: Sequence[int] | None = None,
    allow_lossy: bool = False,
    policy: TruncationPolicy | None = None,
) -> ConversionResult:
    fs = _require_fock(state, "fock_to_gaussian")
    policy_i = _validate_policy(policy if policy is not None else TruncationPolicy())
    _check_supported_fock_modes(fs.nmode)
    order = _mode_order_for(mode_order, fs.nmode)
    ordered = _permute_fock(fs, order)
    trace = _fock_trace(ordered)
    analytic_tail = _fock_analytic_tail(ordered)
    tail = _fock_tail_estimate(ordered)
    warnings = _enforce_truncation_policy(
        tail,
        policy_i,
        direction="fock_to_gaussian",
        cutoff=ordered.cutoff,
        nmode=ordered.nmode,
    )
    if not allow_lossy:
        raise CrossRepresentationError(
            "fock_to_gaussian: second-moment projection discards non-Gaussian "
            "information (pass allow_lossy=True to request it explicitly)",
            code="non_gaussian_projection_requires_opt_in",
            details={"cutoff": ordered.cutoff, "nmode": ordered.nmode},
        )
    mean, covariance, trace_norm, renormalized = _fock_moments_raw(
        ordered, normalize=True
    )
    _require_physical_moments(mean, covariance, "fock_to_gaussian")
    out = GaussianState(V=covariance.copy(), rbar=mean.copy())
    report = ConversionReport(
        direction="fock->gaussian",
        source="fock",
        target="gaussian",
        mode_order=order,
        cutoff=ordered.cutoff,
        truncation_tail=tail,
        evidence=EVIDENCE_MOMENT_PROJECTION,
        information_loss="non_gaussian_moments",
        renormalized=renormalized,
        warnings=warnings,
        details={
            "trace": trace_norm,
            "trace_deficit": max(0.0, 1.0 - trace_norm),
            "analytic_tail": analytic_tail,
            "raw_trace": trace,
            "warn_tail": policy_i.warn_tail,
            "fail_tail": policy_i.fail_tail,
            "nmode": ordered.nmode,
        },
    )
    return ConversionResult(state=out, report=report)


def _copy_state(state: Any, rep: str) -> Any:
    if rep == "gaussian":
        return _require_gaussian(state, "convert_state").copy()
    if rep == "bosonic":
        bs = _require_bosonic(state, "convert_state")
        return BosonicState(
            components=[
                Component(V=c.V.copy(), rbar=c.rbar.copy(), w=c.w)
                for c in bs.components
            ]
        )
    return _require_fock(state, "convert_state").copy()


def _consume_kwargs(
    fn: str,
    kwargs: dict[str, Any],
    allowed: set[str],
) -> None:
    unknown = sorted(set(kwargs) - allowed)
    if unknown:
        raise CrossRepresentationError(
            f"{fn}: unexpected keyword argument(s): {', '.join(unknown)}",
            code="invalid_argument",
            details={"arguments": unknown},
        )


def convert_state(
    state: Any,
    source: str,
    target: str,
    **kwargs: Any,
) -> ConversionResult:
    """Convert between representations with explicit direction dispatch."""
    src = _require_rep(source)
    tgt = _require_rep(target)
    if src == tgt:
        _consume_kwargs("convert_state", kwargs, {"mode_order"})
        mode_order = kwargs.get("mode_order")
        if mode_order is None:
            out = _copy_state(state, src)
            order = _mode_order_for(None, out.nmode)
        else:
            out = permute_modes(state, src, mode_order)
            order = _mode_order_for(mode_order, out.nmode)
        identity = order == tuple(range(out.nmode))
        report = ConversionReport(
            direction=f"{src}->{tgt}",
            source=src,
            target=tgt,
            mode_order=order,
            cutoff=out.cutoff if isinstance(out, (FockState, FockDensity)) else None,
            truncation_tail=None,
            evidence=EVIDENCE_EXACT,
            information_loss=None,
            renormalized=False,
            warnings=(),
            details={
                "identity": identity,
                "permutation": not identity,
                "nmode": out.nmode,
            },
        )
        return ConversionResult(state=out, report=report)

    if (src, tgt) == ("gaussian", "bosonic"):
        _consume_kwargs("convert_state", kwargs, {"mode_order"})
        return gaussian_to_bosonic(state, mode_order=kwargs.get("mode_order"))
    if (src, tgt) == ("bosonic", "gaussian"):
        _consume_kwargs("convert_state", kwargs, {"mode_order", "allow_moment_projection"})
        return bosonic_to_gaussian(
            state,
            mode_order=kwargs.get("mode_order"),
            allow_moment_projection=bool(kwargs.get("allow_moment_projection", False)),
        )
    if (src, tgt) == ("gaussian", "fock"):
        _consume_kwargs("convert_state", kwargs, {"cutoff", "mode_order", "policy"})
        if "cutoff" not in kwargs:
            raise CrossRepresentationError(
                "convert_state gaussian->fock requires cutoff",
                code="invalid_cutoff",
            )
        return gaussian_to_fock(
            state,
            cutoff=kwargs["cutoff"],
            mode_order=kwargs.get("mode_order"),
            policy=kwargs.get("policy"),
        )
    if (src, tgt) == ("bosonic", "fock"):
        _consume_kwargs("convert_state", kwargs, {"cutoff", "mode_order", "policy"})
        if "cutoff" not in kwargs:
            raise CrossRepresentationError(
                "convert_state bosonic->fock requires cutoff",
                code="invalid_cutoff",
            )
        return bosonic_to_fock(
            state,
            cutoff=kwargs["cutoff"],
            mode_order=kwargs.get("mode_order"),
            policy=kwargs.get("policy"),
        )
    if (src, tgt) == ("fock", "gaussian"):
        _consume_kwargs("convert_state", kwargs, {"mode_order", "allow_lossy", "policy"})
        return fock_to_gaussian(
            state,
            mode_order=kwargs.get("mode_order"),
            allow_lossy=bool(kwargs.get("allow_lossy", False)),
            policy=kwargs.get("policy"),
        )
    raise CrossRepresentationError(
        f"conversion direction {src}->{tgt} is not supported without explicit "
        "lossy approximation",
        code="unsupported_conversion",
        details={"source": src, "target": tgt},
    )


# -- comparable moments and measurement distributions -----------------------


def comparable_moments(
    state: Any,
    representation: str,
    *,
    normalize: bool = True,
) -> ComparableMoments:
    """Return first/second quadrature moments in a common xxpp convention."""
    rep = _require_rep(representation)
    if rep == "gaussian":
        gs = _require_gaussian(state, "comparable_moments")
        _check_gaussian_physical(gs, "comparable_moments")
        rbar = np.asarray(gs.rbar, dtype=float).copy()
        covariance = np.asarray(gs.V, dtype=float).copy()
        covariance = 0.5 * (covariance + covariance.T)
        mean_photon = _mean_photon_from_moments(rbar, covariance, gs.nmode)
        return ComparableMoments(
            representation="gaussian",
            nmode=gs.nmode,
            rbar=rbar,
            covariance=covariance,
            mean_photon=mean_photon,
            truncation_tail=None,
            trace=1.0,
            renormalized=False,
            evidence=EVIDENCE_EXACT,
        )
    if rep == "bosonic":
        bs = _require_bosonic(state, "comparable_moments")
        if not bs.components:
            raise CrossRepresentationError(
                "comparable_moments: empty BosonicState",
                code="empty_state",
            )
        nmode = bs.nmode
        rbar, covariance, _ = _bosonic_moments(
            bs,
            "comparable_moments",
            require_real_weights=False,
            imag_tol=1e-6,
        )
        _require_physical_moments(rbar, covariance, "comparable_moments")
        mean_photon = _mean_photon_from_moments(rbar, covariance, nmode)
        return ComparableMoments(
            representation="bosonic",
            nmode=nmode,
            rbar=rbar,
            covariance=covariance,
            mean_photon=mean_photon,
            truncation_tail=None,
            trace=1.0,
            renormalized=False,
            evidence=EVIDENCE_EXACT,
        )
    fs = _require_fock(state, "comparable_moments")
    _check_supported_fock_modes(fs.nmode)
    mean, covariance, trace, renormalized = _fock_moments_raw(fs, normalize=normalize)
    _require_physical_moments(mean, covariance, "comparable_moments")
    tail = _fock_tail_estimate(fs)
    mean_photon = _mean_photon_from_moments(mean, covariance, fs.nmode)
    return ComparableMoments(
        representation="fock",
        nmode=fs.nmode,
        rbar=mean,
        covariance=covariance,
        mean_photon=mean_photon,
        truncation_tail=tail,
        trace=trace,
        renormalized=renormalized,
        evidence=EVIDENCE_TRUNCATED if tail > 1e-12 or renormalized else EVIDENCE_EXACT,
    )


def _pnr_summary(
    probabilities: np.ndarray,
    cutoff: int,
) -> tuple[float | None, float | None]:
    total = float(np.sum(probabilities))
    if total <= 1e-15:
        return None, None
    n = np.arange(cutoff, dtype=float)
    mean = float(np.sum(n * probabilities) / total)
    variance = float(np.sum((n - mean) ** 2 * probabilities) / total)
    return mean, variance


def measurement_distribution(
    state: Any,
    representation: str,
    *,
    kind: str = "pnr",
    mode: int = 0,
    cutoff: int | None = None,
    phi: float = 0.0,
    policy: TruncationPolicy | None = None,
) -> MeasurementDistribution:
    rep = _require_rep(representation)
    if kind not in ("pnr", "homodyne"):
        raise CrossRepresentationError(
            f"unsupported measurement kind {kind!r}",
            code="unsupported_measurement",
            details={"kind": kind},
        )
    policy_i = _validate_policy(policy if policy is not None else TruncationPolicy())
    if kind == "pnr":
        cutoff_i = _validate_cutoff(20 if cutoff is None else cutoff)
        if rep == "gaussian":
            gs = _require_gaussian(state, "measurement_distribution")
            mode_i = _validate_mode(mode, gs.nmode)
            conv = gaussian_to_fock(
                gs,
                cutoff=cutoff_i,
                policy=policy_i,
            )
            rho = conv.state
            assert isinstance(rho, FockDensity)
            probs = np.asarray(_fock_obs.pnrd_probs(rho, mode=mode_i), dtype=float)
            mean, variance = _pnr_summary(probs, cutoff_i)
            return MeasurementDistribution(
                kind="pnr",
                representation="gaussian",
                mode=mode_i,
                phi=0.0,
                probabilities=probs.copy(),
                mean=mean,
                variance=variance,
                truncation_tail=conv.report.truncation_tail,
                evidence=EVIDENCE_TRUNCATED,
                warnings=conv.report.warnings,
            )
        if rep == "bosonic":
            bs = _require_bosonic(state, "measurement_distribution")
            if not bs.components:
                raise CrossRepresentationError(
                    "measurement_distribution: empty BosonicState",
                    code="empty_state",
                )
            mode_i = _validate_mode(mode, bs.nmode)
            probs = np.asarray(
                _bosonic_pnr_probs(bs, mode=mode_i, cutoff=cutoff_i),
                dtype=float,
            )
            mean, variance = _pnr_summary(probs, cutoff_i)
            tail = max(0.0, 1.0 - float(np.sum(probs)))
            warnings = _enforce_truncation_policy(
                tail,
                policy_i,
                direction="bosonic pnr",
                cutoff=cutoff_i,
                nmode=bs.nmode,
            )
            return MeasurementDistribution(
                kind="pnr",
                representation="bosonic",
                mode=mode_i,
                phi=0.0,
                probabilities=probs.copy(),
                mean=mean,
                variance=variance,
                truncation_tail=tail,
                evidence=EVIDENCE_TRUNCATED if tail > 1e-12 else EVIDENCE_EXACT,
                warnings=warnings,
            )
        fs = _require_fock(state, "measurement_distribution")
        mode_i = _validate_mode(mode, fs.nmode)
        full = np.asarray(_fock_obs.pnrd_probs(fs, mode=mode_i), dtype=float)
        if full.shape[0] >= cutoff_i:
            probs = full[:cutoff_i].copy()
        else:
            probs = np.zeros(cutoff_i, dtype=float)
            probs[: full.shape[0]] = full
        mean, variance = _pnr_summary(probs, cutoff_i)
        tail = _fock_tail_estimate(fs)
        if full.shape[0] > cutoff_i:
            tail = max(tail, max(0.0, 1.0 - float(np.sum(probs))))
        warnings = _enforce_truncation_policy(
            tail,
            policy_i,
            direction="fock pnr",
            cutoff=cutoff_i,
            nmode=fs.nmode,
        )
        return MeasurementDistribution(
            kind="pnr",
            representation="fock",
            mode=mode_i,
            phi=0.0,
            probabilities=probs,
            mean=mean,
            variance=variance,
            truncation_tail=float(tail),
            evidence=EVIDENCE_TRUNCATED if tail > 1e-12 else EVIDENCE_EXACT,
            warnings=warnings,
        )

    if rep == "gaussian":
        gs = _require_gaussian(state, "measurement_distribution")
        mode_i = _validate_mode(mode, gs.nmode)
        mean = float(_gaussian_obs.homodyne_mean(gs, mode=mode_i, phi=phi))
        variance = float(_gaussian_obs.homodyne_var(gs, mode=mode_i, phi=phi))
        return MeasurementDistribution(
            kind="homodyne",
            representation="gaussian",
            mode=mode_i,
            phi=float(phi),
            probabilities=None,
            mean=mean,
            variance=variance,
            truncation_tail=None,
            evidence=EVIDENCE_EXACT,
        )
    if rep == "bosonic":
        bs = _require_bosonic(state, "measurement_distribution")
        if not bs.components:
            raise CrossRepresentationError(
                "measurement_distribution: empty BosonicState",
                code="empty_state",
            )
        mode_i = _validate_mode(mode, bs.nmode)
        mean = float(_bosonic_obs.homodyne_mean(bs, mode=mode_i, phi=phi))
        variance = float(_bosonic_obs.homodyne_var(bs, mode=mode_i, phi=phi))
        return MeasurementDistribution(
            kind="homodyne",
            representation="bosonic",
            mode=mode_i,
            phi=float(phi),
            probabilities=None,
            mean=mean,
            variance=variance,
            truncation_tail=None,
            evidence=EVIDENCE_EXACT,
        )
    fs = _require_fock(state, "measurement_distribution")
    if fs.nmode != 1:
        raise CrossRepresentationError(
            "fock homodyne measurement supports single-mode states only",
            code="unsupported_measurement",
            details={"kind": kind, "representation": rep, "nmode": fs.nmode},
        )
    mode_i = _validate_mode(mode, fs.nmode)
    mean_vec, covariance, _trace, renormalized = _fock_moments_raw(
        fs, normalize=True
    )
    tail = _fock_tail_estimate(fs)
    warnings = _enforce_truncation_policy(
        tail,
        policy_i,
        direction="fock homodyne",
        cutoff=fs.cutoff,
        nmode=fs.nmode,
    )
    c, s = math.cos(float(phi)), math.sin(float(phi))
    mean = float(mean_vec[0] * c + mean_vec[1] * s)
    variance = float(
        c * c * covariance[0, 0]
        + 2.0 * c * s * covariance[0, 1]
        + s * s * covariance[1, 1]
    )
    return MeasurementDistribution(
        kind="homodyne",
        representation="fock",
        mode=mode_i,
        phi=float(phi),
        probabilities=None,
        mean=mean,
        variance=variance,
        truncation_tail=tail,
        evidence=(
            EVIDENCE_TRUNCATED
            if tail > 1e-12 or renormalized
            else EVIDENCE_EXACT
        ),
        warnings=warnings,
    )


# -- gate dispatch and program runner ---------------------------------------


def _as_gate(gate: GateOp | Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    if isinstance(gate, GateOp):
        if not isinstance(gate.name, str):
            raise CrossRepresentationError(
                "gate name must be a string",
                code="invalid_gate",
                details={"name": gate.name},
            )
        return gate.name, dict(gate.params)
    if isinstance(gate, Mapping):
        if "name" not in gate or not isinstance(gate["name"], str):
            raise CrossRepresentationError(
                "gate mapping must contain a string 'name'",
                code="invalid_gate",
                details={"keys": list(gate.keys())},
            )
        return str(gate["name"]), {k: v for k, v in gate.items() if k != "name"}
    raise CrossRepresentationError(
        f"unsupported gate description type {type(gate).__name__}",
        code="invalid_gate",
        details={"gate_type": type(gate).__name__},
    )


def _need_param(params: Mapping[str, Any], gate: str, key: str) -> Any:
    if key not in params:
        raise CrossRepresentationError(
            f"gate {gate!r} is missing required parameter {key!r}",
            code="invalid_gate",
            details={"gate": gate, "missing": key},
        )
    return params[key]


def _unsupported_gate(name: str, rep: str) -> CrossRepresentationError:
    return CrossRepresentationError(
        f"gate {name!r} is not supported for representation {rep!r}",
        code="unsupported_gate",
        details={"gate": name, "representation": rep},
    )


def _apply_gaussian_gate(
    state: GaussianState,
    name: str,
    params: Mapping[str, Any],
) -> GaussianState:
    if name == "displace":
        alpha = complex(_need_param(params, name, "alpha"))
        mode = int(params.get("mode", 0))
        return _gaussian_gates.displace(state, alpha, mode=mode)
    if name == "squeeze":
        r = float(_need_param(params, name, "r"))
        mode = int(params.get("mode", 0))
        phi = float(params.get("phi", 0.0))
        return _gaussian_gates.squeeze(state, r, mode=mode, phi=phi)
    if name == "phase":
        theta = float(_need_param(params, name, "theta"))
        mode = int(params.get("mode", 0))
        return _gaussian_gates.phase(state, theta, mode=mode)
    if name == "loss":
        transmissivity = float(_need_param(params, name, "T"))
        mode_raw = params.get("mode")
        if mode_raw is None:
            return _gaussian_channels.loss(state, transmissivity)
        return _gaussian_channels.loss(state, transmissivity, mode=int(mode_raw))
    if name == "beamsplitter":
        mode1 = int(params.get("mode1", 0))
        mode2 = int(params.get("mode2", 1))
        theta = float(_need_param(params, name, "theta"))
        phi = float(params.get("phi", 0.0))
        return _gaussian_gates.beamsplitter(state, mode1, mode2, theta, phi)
    raise _unsupported_gate(name, "gaussian")


def _apply_bosonic_gate(
    state: BosonicState,
    name: str,
    params: Mapping[str, Any],
) -> BosonicState:
    if name == "displace":
        alpha = complex(_need_param(params, name, "alpha"))
        mode = int(params.get("mode", 0))
        return _bosonic_gates.displace(state, alpha, mode=mode)
    if name == "squeeze":
        r = float(_need_param(params, name, "r"))
        mode = int(params.get("mode", 0))
        phi = float(params.get("phi", 0.0))
        if phi == 0.0:
            return _bosonic_gates.squeeze(state, r, mode=mode)
        rotated = _bosonic_gates.phase(state, -phi, mode=mode)
        squeezed = _bosonic_gates.squeeze(rotated, r, mode=mode)
        return _bosonic_gates.phase(squeezed, phi, mode=mode)
    if name == "phase":
        theta = float(_need_param(params, name, "theta"))
        mode = int(params.get("mode", 0))
        return _bosonic_gates.phase(state, theta, mode=mode)
    if name == "loss":
        transmissivity = float(_need_param(params, name, "T"))
        mode_raw = params.get("mode")
        if mode_raw is None:
            return _bosonic_channels.loss(state, transmissivity)
        return _bosonic_channels.loss(state, transmissivity, mode=int(mode_raw))
    if name == "beamsplitter":
        mode1 = int(params.get("mode1", 0))
        mode2 = int(params.get("mode2", 1))
        theta = float(_need_param(params, name, "theta"))
        phi = float(params.get("phi", 0.0))
        return _bosonic_gates.beamsplitter(state, mode1, mode2, theta, phi)
    raise _unsupported_gate(name, "bosonic")


def _fock_gate_param(
    gate: str,
    key: str,
    caster: Callable[[Any], Any],
    value: Any,
) -> Any:
    try:
        return caster(value)
    except (TypeError, ValueError) as exc:
        raise CrossRepresentationError(
            f"fock gate {gate!r}: invalid parameter {key!r}: {value!r}",
            code="invalid_gate",
            details={"gate": gate, "parameter": key},
        ) from exc


def _call_fock_gate(gate: str, call: Callable[[], _FockLike]) -> _FockLike:
    try:
        return call()
    except CrossRepresentationError:
        raise
    except IndexError as exc:
        raise CrossRepresentationError(
            f"fock gate {gate!r}: {exc}",
            code="invalid_mode",
            details={"gate": gate, "representation": "fock"},
        ) from exc
    except (ValueError, TypeError) as exc:
        raise CrossRepresentationError(
            f"fock gate {gate!r}: {exc}",
            code="invalid_gate",
            details={"gate": gate, "representation": "fock"},
        ) from exc


def _check_fock_density_single_mode(
    state: _FockLike,
    gate: str,
    mode: int,
) -> None:
    if not isinstance(state, FockDensity):
        return
    if state.nmode != 1:
        raise CrossRepresentationError(
            f"fock gate {gate!r} supports single-mode FockDensity only",
            code="unsupported_gate",
            details={
                "gate": gate,
                "representation": "fock",
                "nmode": state.nmode,
            },
        )
    if mode != 0:
        raise CrossRepresentationError(
            f"fock gate {gate!r}: mode {mode} out of range for FockDensity "
            "with nmode=1",
            code="invalid_mode",
            details={"gate": gate, "mode": mode, "nmode": 1},
        )


def _apply_fock_gate(
    state: _FockLike,
    name: str,
    params: Mapping[str, Any],
) -> _FockLike:
    if name == "displace":
        alpha = _fock_gate_param(
            name, "alpha", complex, _need_param(params, name, "alpha")
        )
        mode = _fock_gate_param(name, "mode", int, params.get("mode", 0))
        _check_fock_density_single_mode(state, name, mode)
        return _call_fock_gate(
            name,
            lambda: _fock_gates.displace(state, alpha, mode=mode),
        )
    if name == "squeeze":
        r = _fock_gate_param(
            name, "r", float, _need_param(params, name, "r")
        )
        mode = _fock_gate_param(name, "mode", int, params.get("mode", 0))
        phi = _fock_gate_param(name, "phi", float, params.get("phi", 0.0))
        _check_fock_density_single_mode(state, name, mode)
        # Cross-rep gate parameters follow the Gaussian covariance angle;
        # Fock's phi is the amplitude phase (2x the covariance angle, a
        # deliberately preserved representation convention).
        return _call_fock_gate(
            name,
            lambda: _fock_gates.squeeze(state, r, mode=mode, phi=2.0 * phi),
        )
    if name == "phase":
        theta = _fock_gate_param(
            name, "theta", float, _need_param(params, name, "theta")
        )
        mode = _fock_gate_param(name, "mode", int, params.get("mode", 0))
        _check_fock_density_single_mode(state, name, mode)
        return _call_fock_gate(
            name,
            lambda: _fock_gates.phase(state, theta, mode=mode),
        )
    if name == "loss":
        transmissivity = _fock_gate_param(
            name, "T", float, _need_param(params, name, "T")
        )
        mode_raw = params.get("mode")
        if mode_raw is None:
            return _call_fock_gate(
                name,
                lambda: _fock_channels.loss(state, transmissivity),
            )
        mode = _fock_gate_param(name, "mode", int, mode_raw)
        return _call_fock_gate(
            name,
            lambda: _fock_channels.loss(state, transmissivity, mode=mode),
        )
    if name == "beamsplitter":
        if isinstance(state, FockDensity):
            raise CrossRepresentationError(
                "fock beamsplitter supports pure FockState only",
                code="unsupported_gate",
                details={"gate": name, "representation": "fock"},
            )
        mode1 = _fock_gate_param(name, "mode1", int, params.get("mode1", 0))
        mode2 = _fock_gate_param(name, "mode2", int, params.get("mode2", 1))
        theta = _fock_gate_param(
            name, "theta", float, _need_param(params, name, "theta")
        )
        phi = _fock_gate_param(name, "phi", float, params.get("phi", 0.0))
        return _call_fock_gate(
            name,
            lambda: _fock_gates.beamsplitter(
                state, theta, phi, mode1=mode1, mode2=mode2
            ),
        )
    raise _unsupported_gate(name, "fock")


def apply_cross_rep_gate(
    state: Any,
    representation: str,
    gate: GateOp | Mapping[str, Any],
) -> Any:
    """Apply one named gate in the state's native representation."""
    rep = _require_rep(representation)
    name, params = _as_gate(gate)
    if rep == "gaussian":
        return _apply_gaussian_gate(
            _require_gaussian(state, "apply_cross_rep_gate"), name, params
        )
    if rep == "bosonic":
        return _apply_bosonic_gate(
            _require_bosonic(state, "apply_cross_rep_gate"), name, params
        )
    return _apply_fock_gate(_require_fock(state, "apply_cross_rep_gate"), name, params)


def _state_nmode(state: Any, rep: str) -> int:
    if rep == "gaussian":
        return _require_gaussian(state, "state_nmode").nmode
    if rep == "bosonic":
        return _require_bosonic(state, "state_nmode").nmode
    return _require_fock(state, "state_nmode").nmode


def run_cross_representation_program(
    state: Any,
    *,
    source_rep: str,
    target_rep: str | None = None,
    gates: Iterable[GateOp | Mapping[str, Any]] = (),
    cutoff: int | None = None,
    mode_order: Sequence[int] | None = None,
    policy: TruncationPolicy | None = None,
    allow_lossy_conversion: bool = False,
    run_mode: str = "state",
    measure_mode: int = 0,
    homodyne_phi: float = 0.0,
) -> CrossRepResult:
    """Run a gate chain in the source representation and request a result form.

    ``run_mode`` is one of ``state`` (convert to ``target_rep``), ``moments``
    (native final state plus comparable moments), or ``measure`` (PNR and
    homodyne distributions plus comparable moments).
    """
    source = _require_rep(source_rep)
    target_checked = _require_rep(target_rep) if target_rep is not None else None
    if run_mode not in ("state", "moments", "measure"):
        raise CrossRepresentationError(
            f"unknown run_mode {run_mode!r}; expected state, moments or measure",
            code="invalid_run_mode",
            details={"run_mode": run_mode},
        )
    policy_i = _validate_policy(policy if policy is not None else TruncationPolicy())
    if source == "gaussian":
        current: Any = _require_gaussian(state, "run_cross_representation_program")
    elif source == "bosonic":
        current = _require_bosonic(state, "run_cross_representation_program")
    else:
        current = _require_fock(state, "run_cross_representation_program")
    gate_list = list(gates)
    for gate in gate_list:
        current = apply_cross_rep_gate(current, source, gate)
    gate_count = len(gate_list)

    target = target_checked if target_checked is not None else source
    if run_mode == "state":
        if target == source:
            conv = convert_state(current, source, target, mode_order=mode_order)
            return CrossRepResult(
                source_representation=source,
                target_representation=target,
                run_mode=run_mode,
                state=conv.state,
                report=conv.report,
                gate_count=gate_count,
            )
        if source == "gaussian" and target == "bosonic":
            conv = gaussian_to_bosonic(current, mode_order=mode_order)
        elif source == "bosonic" and target == "gaussian":
            conv = bosonic_to_gaussian(
                current,
                mode_order=mode_order,
                allow_moment_projection=allow_lossy_conversion,
            )
        elif target == "fock":
            cutoff_i = _validate_cutoff(24 if cutoff is None else cutoff)
            if source == "gaussian":
                conv = gaussian_to_fock(
                    current,
                    cutoff=cutoff_i,
                    mode_order=mode_order,
                    policy=policy_i,
                )
            else:
                conv = bosonic_to_fock(
                    current,
                    cutoff=cutoff_i,
                    mode_order=mode_order,
                    policy=policy_i,
                )
        elif source == "fock" and target == "gaussian":
            conv = fock_to_gaussian(
                current,
                mode_order=mode_order,
                allow_lossy=allow_lossy_conversion,
                policy=policy_i,
            )
        else:
            raise CrossRepresentationError(
                f"conversion direction {source}->{target} is not supported",
                code="unsupported_conversion",
                details={"source": source, "target": target},
            )
        return CrossRepResult(
            source_representation=source,
            target_representation=target,
            run_mode=run_mode,
            state=conv.state,
            report=conv.report,
            gate_count=gate_count,
        )

    if run_mode == "measure" and source == "fock":
        nmode_current = _state_nmode(current, source)
        if nmode_current != 1:
            raise CrossRepresentationError(
                "run_mode='measure' on multi-mode Fock states cannot provide "
                "homodyne distributions",
                code="unsupported_measurement",
                details={
                    "kind": "homodyne",
                    "representation": "fock",
                    "nmode": nmode_current,
                },
            )
    moments = comparable_moments(current, source)
    if run_mode == "moments":
        return CrossRepResult(
            source_representation=source,
            target_representation=target,
            run_mode=run_mode,
            state=current,
            moments=moments,
            report=None,
            gate_count=gate_count,
        )
    cutoff_i = _validate_cutoff(24 if cutoff is None else cutoff)
    measurements: dict[str, MeasurementDistribution] = {
        "pnr": measurement_distribution(
            current,
            source,
            kind="pnr",
            mode=measure_mode,
            cutoff=cutoff_i,
            policy=policy_i,
        ),
        "homodyne": measurement_distribution(
            current,
            source,
            kind="homodyne",
            mode=measure_mode,
            phi=homodyne_phi,
            policy=policy_i,
        ),
    }
    return CrossRepResult(
        source_representation=source,
        target_representation=target,
        run_mode=run_mode,
        state=current,
        moments=moments,
        measurements=measurements,
        report=None,
        gate_count=gate_count,
    )
