# noqa: D100
"""Sub-slot delay projection with correlated vacuum completion.

For normalized rectangular slot modes a physical delay ``τ = N T + δτ``
projects input slot ``j`` onto output slot ``k`` with amplitude

    K[k, j] = overlap( f_out,k(t), f_in,j(t - τ) ).

The omitted orthogonal input space is completed with an *independent vacuum*,
so the xxpp Gaussian channel is ``X = [[K, 0], [0, K]]`` (or the block
``[[Re K, -Im K], [Im K, Re K]]``) and ``Y = (I - X Xᵀ)/2``.  ``Y`` keeps the
negative off-diagonal blocks that preserve vacuum invariance when neighbouring
modes overlap; adding only diagonal noise breaks it.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.gaussian.channels import is_cp_channel
from cvsim.tdm.errors import TdmError
from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION, ModeBasis

DELAY_VERSION = "temporal_delay_v1"


class TemporalDelayError(TdmError):
    """Raised for invalid delay projections or unsupported boundaries."""


@dataclass(frozen=True)
class SlotWindowBasis:
    """Rectangular per-slot temporal basis.

    Attributes:
        period_s: Slot period ``T`` (seconds).
        nominal_slots: Nominal integer delay ``N`` in slots.
        width_s: Window width (defaults to ``period_s``).
        origin_s: Time origin of slot 0.
        name: Basis name.
        version: Basis model version.
    """

    period_s: float
    nominal_slots: int
    width_s: float | None = None
    origin_s: float = 0.0
    name: str = "slot_rect"
    version: str = MODE_BASIS_VERSION

    def __post_init__(self) -> None:
        for label, value in (("period_s", self.period_s), ("origin_s", self.origin_s)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TemporalDelayError(f"{label} must be real")
            if not math.isfinite(float(value)):
                raise TemporalDelayError(f"{label} must be finite")
        if self.period_s <= 0.0:
            raise TemporalDelayError("period_s must be positive")
        if isinstance(self.nominal_slots, bool) or not isinstance(self.nominal_slots, int):
            raise TemporalDelayError("nominal_slots must be an integer")
        if self.nominal_slots < 0:
            raise TemporalDelayError("nominal_slots must be non-negative")
        width = self.period_s if self.width_s is None else float(self.width_s)
        if not math.isfinite(width) or width <= 0.0 or width > self.period_s:
            raise TemporalDelayError("width_s must be in (0, period_s]")
        object.__setattr__(self, "width_s", width)

    @property
    def normalization(self) -> float:
        return math.sqrt(float(self.width_s or 0.0))


@dataclass(frozen=True)
class DelayBoundary:
    """Boundary condition for input slots outside the available history.

    Attributes:
        kind: ``"vacuum"`` treats unavailable input slots as independent
            vacuum; ``"provided"`` requires every contributing slot to lie in
            ``[available_start, available_stop)``; ``"reject"`` rejects any
            contributing unavailable slot.
        available_start: First available source slot (inclusive).
        available_stop: Last available source slot (exclusive).
        correlated: Explicit flag that the boundary is non-vacuum or correlated;
            such boundaries must be expanded explicitly and are rejected here.
        description: Human-readable provenance.
    """

    kind: str = "vacuum"
    available_start: int | None = None
    available_stop: int | None = None
    correlated: bool = False
    description: str = "cold-start vacuum"

    def __post_init__(self) -> None:
        if self.kind not in {"vacuum", "provided", "reject"}:
            raise TemporalDelayError(f"unsupported boundary kind {self.kind!r}")


@dataclass(frozen=True)
class DelayProjection:
    """Projection ``K`` and vacuum completion for one delay configuration.

    Attributes:
        K: Amplitude overlap matrix, shape ``(n_out, n_in)``.
        output_slots: Output slot indices (rows).
        source_slots: Source slot indices (columns).
        residual_s: Signed sub-slot residual ``δτ`` (seconds).
        nominal_slots: Nominal integer delay ``N``.
        period_s: Slot period.
        boundary: Boundary condition used.
        version: Projection model version.
    """

    K: np.ndarray
    output_slots: tuple[int, ...]
    source_slots: tuple[int, ...]
    residual_s: float
    nominal_slots: int
    period_s: float
    boundary: DelayBoundary
    version: str = DELAY_VERSION

    def is_exact_integer(self, atol: float = 1e-13) -> bool:
        return abs(self.residual_s) <= atol

    def xxpp_matrices(self) -> tuple[np.ndarray, np.ndarray]:
        """Return ``(X, Y)`` in xxpp order for the vacuum-completed channel."""
        k = np.asarray(self.K, dtype=float)
        n_out, n_in = k.shape
        if n_in == 0 or n_out == 0:
            return (
                np.zeros((2 * n_out, 2 * n_in)),
                np.zeros((2 * n_out, 2 * n_out)),
            )
        zero_oi = np.zeros((n_out, n_in))
        X = np.block([[k, zero_oi], [zero_oi, k]])
        Y = 0.5 * (np.eye(2 * n_out) - X @ X.T)
        Y = 0.5 * (Y + Y.T)
        return X, Y

    def channel_diagnostics(self) -> dict[str, Any]:
        """Check contraction, symplectic compatibility and complete positivity."""
        k = np.asarray(self.K, dtype=float)
        sigma_max = float(np.linalg.svd(k, compute_uv=False)[0]) if k.size else 0.0
        X, Y = self.xxpp_matrices()
        cp = _is_cp_rectangular(X, Y, k.shape[1], k.shape[0])
        return {
            "max_singular_value": sigma_max,
            "contraction_ok": bool(sigma_max <= 1.0 + 1e-12),
            "cp": bool(cp),
            "X_shape": list(X.shape),
            "Y_shape": list(Y.shape),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "K": self.K.tolist(),
            "output_slots": list(self.output_slots),
            "source_slots": list(self.source_slots),
            "residual_s": float(self.residual_s),
            "nominal_slots": int(self.nominal_slots),
            "period_s": float(self.period_s),
            "boundary": {
                "kind": self.boundary.kind,
                "available_start": self.boundary.available_start,
                "available_stop": self.boundary.available_stop,
                "correlated": self.boundary.correlated,
                "description": self.boundary.description,
            },
            "version": self.version,
        }


def _is_cp_rectangular(
    X: np.ndarray, Y: np.ndarray, n_in: int, n_out: int, *, atol: float = 1e-10
) -> bool:
    """CP condition for equal/unequal input and output mode counts."""
    if n_in == n_out:
        return bool(is_cp_channel(X, Y, atol=atol))
    omega_in = _omega(n_in)
    omega_out = _omega(n_out)
    h = Y + 0.5j * (omega_out - X @ omega_in @ X.T)
    h = 0.5 * (h + h.conj().T)
    w = np.linalg.eigvalsh(h)
    return bool(np.all(w >= -atol))


def _omega(n: int) -> np.ndarray:
    eye = np.eye(n)
    zero = np.zeros((n, n))
    return np.block([[zero, eye], [-eye, zero]])


def _normalize_boundary(boundary: Any) -> DelayBoundary:
    if boundary is None:
        return DelayBoundary()
    if isinstance(boundary, DelayBoundary):
        return boundary
    if isinstance(boundary, Mapping):
        return DelayBoundary(**dict(boundary))
    if isinstance(boundary, str):
        return DelayBoundary(kind=boundary)
    raise TemporalDelayError("boundary must be a DelayBoundary, mapping or string")


def _overlap_rect(t_start: float, t_stop: float, other_start: float, other_stop: float) -> float:
    return max(0.0, min(t_stop, other_stop) - max(t_start, other_start))


def project_delay(
    basis: SlotWindowBasis | ModeBasis,
    slots: int | Iterable[int],
    residual_s: float,
    boundary: DelayBoundary | Mapping[str, Any] | str | None = None,
) -> DelayProjection:
    """Project a delayed rectangular slot basis onto output slots.

    Args:
        basis: :class:`SlotWindowBasis` describing the slot period, width and
            nominal delay. A :class:`ModeBasis` is accepted only if the caller
            cannot express rectangular windows; it raises because arbitrary
            function overlaps are not yet mapped to xxpp channels.
        slots: Number of output slots (``0..slots-1``) or explicit slot indices.
        residual_s: Signed sub-slot residual in seconds (``τ = N T + δτ``).
        boundary: Boundary condition for unavailable source slots.

    Returns:
        A :class:`DelayProjection` with the amplitude overlap matrix.

    Raises:
        TemporalDelayError: for negative physical delay, non-finite residual,
            unsupported basis or boundary or an unavailable correlated source.
    """

    if isinstance(basis, ModeBasis):
        raise TemporalDelayError(
            "project_delay needs rectangular SlotWindowBasis; arbitrary ModeBasis "
            "functions require an explicit dual-quadrature mapping"
        )
    if not isinstance(basis, SlotWindowBasis):
        raise TemporalDelayError("basis must be a SlotWindowBasis")
    if isinstance(residual_s, bool) or not isinstance(residual_s, (int, float)):
        raise TemporalDelayError("residual_s must be a real number")
    residual = float(residual_s)
    if not math.isfinite(residual):
        raise TemporalDelayError("residual_s must be finite")
    if isinstance(slots, (int, bool)):
        if isinstance(slots, bool) or slots < 0:
            raise TemporalDelayError("slots must be a non-negative integer")
        output_slots = tuple(range(int(slots)))
    else:
        output_slots = tuple(int(s) for s in slots)
        if any(isinstance(s, bool) for s in slots):
            raise TemporalDelayError("slot indices must be integers")
    bound = _normalize_boundary(boundary)
    if bound.correlated:
        raise TemporalDelayError(
            "correlated or non-vacuum boundary must be expanded explicitly; "
            "independent vacuum completion is not valid"
        )
    period = basis.period_s
    width = float(basis.width_s or 0.0)
    origin = basis.origin_s
    total_delay = basis.nominal_slots * period + residual
    if total_delay < -1e-18:
        raise TemporalDelayError(f"physical delay is negative: {total_delay:.6e} s")
    # Any source slot j with nonzero overlap satisfies (j+1)width ~ k*period + τ.
    source_set: set[int] = set()
    for k in output_slots:
        out_lo = origin + k * period
        out_hi = out_lo + width
        # Source window [j*T, j*T+width) shifted by total_delay.
        j_lo = math.floor((out_lo - total_delay - width) / period) - 1
        j_hi = math.ceil((out_hi - total_delay) / period) + 1
        for j in range(j_lo, j_hi + 1):
            in_lo = origin + j * period + total_delay
            in_hi = in_lo + width
            overlap = _overlap_rect(out_lo, out_hi, in_lo, in_hi)
            if overlap > 1e-15 * period:
                source_set.add(j)
    source_slots = tuple(sorted(source_set))
    col = {j: idx for idx, j in enumerate(source_slots)}
    k_mat: np.ndarray = np.zeros((len(output_slots), len(source_slots)), dtype=float)
    for row, k in enumerate(output_slots):
        out_lo = origin + k * period
        out_hi = out_lo + width
        for j in source_slots:
            in_lo = origin + j * period + total_delay
            in_hi = in_lo + width
            overlap = _overlap_rect(out_lo, out_hi, in_lo, in_hi)
            if overlap > 0.0:
                k_mat[row, col[j]] = overlap / width
    # Enforce exact integer shift when residual is numerically zero.
    if abs(residual) <= 1e-15 * max(period, 1.0):
        k_mat = np.zeros((len(output_slots), len(source_slots)), dtype=float)
        for row, k in enumerate(output_slots):
            j = k - basis.nominal_slots
            if j in col:
                k_mat[row, col[j]] = 1.0
    keep_cols = [c for c in range(k_mat.shape[1]) if np.any(k_mat[:, c] != 0.0)]
    if len(keep_cols) != k_mat.shape[1]:
        k_mat = k_mat[:, keep_cols]
        source_slots = tuple(source_slots[c] for c in keep_cols)
    if bound.kind in {"provided", "reject"}:
        if bound.kind == "reject":
            for row in range(k_mat.shape[0]):
                for c, j in enumerate(source_slots):
                    if k_mat[row, c] != 0.0:
                        raise TemporalDelayError(
                            f"output slot {output_slots[row]} uses unavailable source "
                            f"slot {j}; boundary {bound.description!r} does not provide it"
                        )
        else:
            start = bound.available_start
            stop = bound.available_stop
            if start is None or stop is None:
                raise TemporalDelayError("provided boundary needs available_start/stop")
            for row in range(k_mat.shape[0]):
                for c, j in enumerate(source_slots):
                    if k_mat[row, c] != 0.0 and not (start <= j < stop):
                        raise TemporalDelayError(
                            f"output slot {output_slots[row]} uses source slot {j} "
                            f"outside provided range [{start}, {stop})"
                        )
    k_mat = 0.5 * (k_mat + k_mat) if k_mat.shape[0] == k_mat.shape[1] else k_mat
    return DelayProjection(
        K=k_mat,
        output_slots=output_slots,
        source_slots=source_slots,
        residual_s=residual,
        nominal_slots=basis.nominal_slots,
        period_s=period,
        boundary=bound,
    )


def apply_delay_channel(
    state: Any, projection: DelayProjection, *, displacement: np.ndarray | None = None
) -> Any:
    """Apply a possibly rectangular vacuum-completed delay channel.

    ``GaussianState``/``apply_gaussian_channel`` only handle equal input and
    output mode counts; delays with neighbouring overlap map ``n_in > n_out``
    input modes to ``n_out`` output modes.
    """
    from cvsim.gaussian.state import GaussianState

    X, Y = projection.xxpp_matrices()
    V = state.V
    rbar = state.rbar
    n_in = X.shape[1] // 2
    n_out = X.shape[0] // 2
    if state.nmode != n_in:
        raise TemporalDelayError(
            f"input state has {state.nmode} modes but projection expects {n_in}"
        )
    V_out = X @ V @ X.T + Y
    V_out = 0.5 * (V_out + V_out.T)
    r_out = X @ rbar
    if displacement is not None:
        r_out = r_out + np.asarray(displacement, dtype=float)
    return GaussianState(V=V_out, rbar=r_out)


def integer_delay_map(projection: DelayProjection) -> dict[int, int]:
    """Return ``{output_slot: source_slot}`` for an exact integer projection."""
    if not projection.is_exact_integer():
        raise TemporalDelayError("projection has a non-zero sub-slot residual")
    mapping: dict[int, int] = {}
    for row, k in enumerate(projection.output_slots):
        nz = np.flatnonzero(projection.K[row])
        if nz.size != 1 or abs(projection.K[row, nz[0]] - 1.0) > 1e-12:
            raise TemporalDelayError(f"output slot {k} is not an integer shift")
        mapping[k] = projection.source_slots[int(nz[0])]
    return mapping
