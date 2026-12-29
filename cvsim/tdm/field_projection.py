"""P9 Task B: continuous complex field projection onto orthogonal physical modes.

Supports complex-valued temporal mode functions, analytic piecewise-phase
projections with explicit complement modes, and sub-slot rectangular delay
projections (reusing :mod:`cvsim.tdm.temporal_delay`).

Conventions: xxpp ordering, hbar = 1, vacuum variance = 1/2, complex inner
product conjugate-linear in the *output* mode:

    K[a, b] = sum_n w_n conj(phi_out[a, n]) * transfer[n] * phi_in[b, n].

From the complex amplitude matrix ``K`` the real xxpp map is
``X = [[Re K, -Im K], [Im K, Re K]]``.  Vacuum completion
``Y = (I - X X^T) / 2`` is applied *only* when the caller explicitly confirms
that omitted orthogonal modes are independent vacuum.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.errors import TdmError
from cvsim.tdm.temporal_delay import (
    DelayBoundary,
    SlotWindowBasis,
    TemporalDelayError,
    _is_cp_rectangular,
    _omega,
    project_delay,
)

FIELD_PROJECTION_VERSION = "field_projection_v1"
DEFAULT_RCOND = 1e-12
DEFAULT_MAX_CONDITION = 1e12
DEFAULT_MAX_MODES = 256


class FieldProjectionError(TdmError):
    """Structured error raised for invalid or unsupported field projections."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_field_projection",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class FieldProjection:
    """Complex mode-overlap projection ``K`` with explicit provenance and checks."""

    K: np.ndarray
    input_rank: int
    output_rank: int
    input_basis: np.ndarray | None = None
    output_basis: np.ndarray | None = None
    source_slots: tuple[int, ...] = ()
    output_slots: tuple[int, ...] = ()
    residual_input: float = 0.0
    residual_output: float = 0.0
    phase_reference: str = "optical_input"
    grid_summary: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
    version: str = FIELD_PROJECTION_VERSION

    @property
    def n_out(self) -> int:
        return int(self.K.shape[0])

    @property
    def n_in(self) -> int:
        return int(self.K.shape[1])

    def xxpp_matrices(
        self, *, with_vacuum_completion: bool = True
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return ``(X, Y)`` in xxpp order derived from complex ``K``."""
        Kc = np.asarray(self.K, dtype=np.complex128)
        n_out, n_in = Kc.shape
        if n_in == 0 or n_out == 0:
            return (
                np.zeros((2 * n_out, 2 * n_in), dtype=float),
                np.zeros((2 * n_out, 2 * n_out), dtype=float),
            )
        re = Kc.real
        im = Kc.imag
        X = np.block([[re, -im], [im, re]])
        if with_vacuum_completion:
            Y = 0.5 * (np.eye(2 * n_out, dtype=float) - X @ X.T)
            Y = 0.5 * (Y + Y.T)
        else:
            Y = np.zeros((2 * n_out, 2 * n_out), dtype=float)
        return X, Y

    def is_unitary_on_outputs(self, atol: float = 1e-10) -> bool:
        """True when ``K K† ≈ I`` (no independent vacuum noise needed)."""
        Kc = np.asarray(self.K, dtype=np.complex128)
        n_out = Kc.shape[0]
        if n_out == 0:
            return True
        err = float(np.max(np.abs(Kc @ Kc.conj().T - np.eye(n_out, dtype=np.complex128))))
        return err <= atol

    def is_strict_isometry(self, atol: float = 1e-10) -> bool:
        """True when ``n_out == n_in`` and ``K`` is unitary."""
        Kc = np.asarray(self.K, dtype=np.complex128)
        if Kc.shape[0] != Kc.shape[1]:
            return False
        n = Kc.shape[0]
        if n == 0:
            return True
        err_l = float(np.max(np.abs(Kc.conj().T @ Kc - np.eye(n, dtype=np.complex128))))
        err_r = float(np.max(np.abs(Kc @ Kc.conj().T - np.eye(n, dtype=np.complex128))))
        return err_l <= atol and err_r <= atol

    def diagnostics(self, atol: float = 1e-10) -> dict[str, Any]:
        """Check contraction, CP condition and commutator preservation."""
        Kc = np.asarray(self.K, dtype=np.complex128)
        sv = np.linalg.svd(Kc, compute_uv=False) if Kc.size else np.zeros(0, dtype=float)
        sigma_max = float(sv[0]) if sv.size else 0.0
        X, Y = self.xxpp_matrices(with_vacuum_completion=True)
        cp = _is_cp_rectangular(X, Y, self.n_in, self.n_out, atol=atol)
        omega_in = _omega(self.n_in)
        omega_out = _omega(self.n_out)
        # Vacuum-completed channel satisfies X Ω_in Xᵀ + Ω_comp = Ω_out; for
        # unitary K, X Ω_in Xᵀ = Ω_out directly.  Always report the CP Hermitian
        # matrix minimum eigenvalue and unitary commutator error.
        h = Y + 0.5j * (omega_out - X @ omega_in @ X.T)
        h = 0.5 * (h + h.conj().T)
        min_eig = float(np.min(np.linalg.eigvalsh(h))) if h.size else 0.0
        if self.n_in == self.n_out and self.is_strict_isometry(atol=1e-9):
            comm_err = float(np.max(np.abs(X @ omega_in @ X.T - omega_out))) if self.n_out else 0.0
        else:
            # For contractive passive channels, check canonical commutation
            # preservation on vacuum input: V_vac_out = 0.5 I and
            # h = Y + 0.5j (Ω_out - X Ω_in Xᵀ) >= 0.
            comm_err = max(0.0, -min_eig)
        return {
            "max_singular_value": sigma_max,
            "contraction_ok": bool(sigma_max <= 1.0 + atol),
            "cp": bool(cp),
            "min_choi_eig": min_eig,
            "commutator_error": comm_err,
            "unitary_on_outputs": self.is_unitary_on_outputs(atol=atol),
            "isometry": self.is_strict_isometry(atol=atol),
            "input_rank": int(self.input_rank),
            "output_rank": int(self.output_rank),
            "X_shape": list(X.shape),
            "Y_shape": list(Y.shape),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "K_re": np.asarray(self.K, dtype=np.complex128).real.tolist(),
            "K_im": np.asarray(self.K, dtype=np.complex128).imag.tolist(),
            "input_rank": int(self.input_rank),
            "output_rank": int(self.output_rank),
            "source_slots": list(self.source_slots),
            "output_slots": list(self.output_slots),
            "residual_input": float(self.residual_input),
            "residual_output": float(self.residual_output),
            "phase_reference": self.phase_reference,
            "grid_summary": dict(self.grid_summary),
            "metadata": dict(self.metadata),
        }


def _weighted_complex_orthonormal_basis(
    F: np.ndarray,
    weights: np.ndarray,
    *,
    label: str,
    rcond: float,
    max_condition: float,
    max_modes: int,
) -> tuple[np.ndarray, int, float]:
    """Rank-revealing Hermitian orthonormalization under ``<f, g> = sum w conj(f) g``."""
    arr = np.asarray(F, dtype=np.complex128)
    if arr.ndim != 2:
        raise FieldProjectionError(f"{label} must be a 2-D array of shape (k, n)")
    if not np.all(np.isfinite(arr)):
        raise FieldProjectionError(f"{label} contains non-finite values", code="non_finite_input")
    if arr.shape[0] == 0:
        raise FieldProjectionError(f"{label} must contain at least one mode function")
    if arr.shape[1] != weights.shape[0]:
        raise FieldProjectionError(
            f"{label} length {arr.shape[1]} does not match weights {weights.shape[0]}"
        )

    gram = (arr * weights[None, :]) @ arr.conj().T
    gram = 0.5 * (gram + gram.conj().T)
    diag = np.real(np.diag(gram))
    tol_zero = 1e-15 * max(1.0, float(np.max(np.abs(diag))))
    if np.any(diag <= tol_zero):
        raise FieldProjectionError(
            f"{label} contains a zero-norm mode function", code="zero_norm_mode"
        )
    evals, evecs = np.linalg.eigh(gram)
    order = np.argsort(evals)[::-1]
    evals = np.real(evals[order])
    evecs = evecs[:, order]
    lam_max = float(evals[0])
    keep = evals > max(rcond * lam_max, 0.0)
    rank = int(np.count_nonzero(keep))
    if rank == 0:
        raise FieldProjectionError(f"{label} mode functions are all numerically dependent")
    if rank > max_modes:
        raise FieldProjectionError(
            f"{label} rank {rank} exceeds budget max_modes={max_modes}",
            code="field_budget_exceeded",
            details={"rank": rank, "max_modes": int(max_modes)},
        )
    lam_r = float(evals[rank - 1])
    condition = lam_max / lam_r
    if condition > max_condition:
        raise FieldProjectionError(
            f"{label} modes are ill-conditioned: {condition:.3e} > {max_condition:.3e}",
            code="ill_conditioned_modes",
        )
    u = evecs[:, :rank]
    lam = evals[:rank]
    # Orthonormal rows: phi_a = lam_a^{-1/2} sum_i conj(U[i, a]) f_i so that
    # G = F diag(w) F† => (u† F) diag(w) (u† F)† = diag(lam).
    basis = (u.conj().T @ arr) / np.sqrt(lam)[:, None]
    reconstructed = (u * lam[None, :]) @ u.conj().T
    residual = float(np.linalg.norm(gram - reconstructed, ord="fro"))
    return basis, rank, residual


def project_field(
    input_modes: np.ndarray,
    output_modes: np.ndarray,
    *,
    weights: np.ndarray,
    transfer: np.ndarray | complex | float | None = None,
    rcond: float = DEFAULT_RCOND,
    max_condition: float = DEFAULT_MAX_CONDITION,
    max_modes: int = DEFAULT_MAX_MODES,
    source_slots: Sequence[int] = (),
    output_slots: Sequence[int] = (),
    phase_reference: str = "optical_input",
    grid_summary: Mapping[str, Any] | None = None,
) -> FieldProjection:
    """Project complex input temporal modes onto output modes with transfer weighting.

    Args:
        input_modes: Complex or real mode array, shape ``(k_in, n)``.
        output_modes: Complex or real mode array, shape ``(k_out, n)``.
        weights: Strictly positive integration weights, shape ``(n,)``.
        transfer: Optional scalar or length-``n`` complex transfer factor
            applied on the grid (e.g. ``exp(i theta(t))``).
        rcond: Relative eigenvalue cutoff for weighted Gram rank collapse.
        max_condition: Maximum allowed Gram condition number.
        max_modes: Hard cap on retained orthonormal input/output mode count.
    """
    w = np.asarray(weights, dtype=float)
    if w.ndim != 1 or w.shape[0] == 0:
        raise FieldProjectionError("weights must be a non-empty 1-D array")
    if not np.all(np.isfinite(w)):
        raise FieldProjectionError("weights contain non-finite values", code="non_finite_input")
    if np.any(w <= 0.0):
        raise FieldProjectionError("integration weights must be strictly positive")
    if isinstance(max_modes, bool) or max_modes < 0:
        raise FieldProjectionError("max_modes must be a non-negative integer")
    if not math.isfinite(rcond) or rcond <= 0.0:
        raise FieldProjectionError("rcond must be positive and finite")
    if not math.isfinite(max_condition) or max_condition < 1.0:
        raise FieldProjectionError("max_condition must be finite and >= 1")

    tr: np.ndarray
    if transfer is None:
        tr = np.ones(w.shape[0], dtype=np.complex128)
    else:
        tr_arr = np.asarray(transfer, dtype=np.complex128)
        if tr_arr.ndim == 0:
            tr = np.full(w.shape[0], complex(tr_arr.item()), dtype=np.complex128)
        elif tr_arr.ndim == 1 and tr_arr.shape[0] == w.shape[0]:
            tr = tr_arr
        else:
            raise FieldProjectionError("transfer must be a scalar or 1-D array matching weights")
        if not np.all(np.isfinite(tr)):
            raise FieldProjectionError(
                "transfer contains non-finite values", code="non_finite_input"
            )

    in_basis, r_in, res_in = _weighted_complex_orthonormal_basis(
        np.asarray(input_modes),
        w,
        label="input_modes",
        rcond=rcond,
        max_condition=max_condition,
        max_modes=max_modes,
    )
    out_basis, r_out, res_out = _weighted_complex_orthonormal_basis(
        np.asarray(output_modes),
        w,
        label="output_modes",
        rcond=rcond,
        max_condition=max_condition,
        max_modes=max_modes,
    )
    # K[a, b] = sum_n w_n conj(out_basis[a, n]) * tr[n] * in_basis[b, n]
    K = (out_basis.conj() * (w * tr)[None, :]) @ in_basis.T
    sigma_max = float(np.linalg.svd(K, compute_uv=False)[0]) if K.size else 0.0
    if sigma_max > 1.0 + 1e-10:
        raise FieldProjectionError(
            f"projection is not contractive: max singular value {sigma_max:.6f} > 1",
            code="non_contractive_projection",
            details={"max_singular_value": sigma_max},
        )
    summary = dict(grid_summary or {"n_grid": int(w.shape[0]), "weight_sum": float(w.sum())})
    return FieldProjection(
        K=K,
        input_rank=r_in,
        output_rank=r_out,
        input_basis=in_basis,
        output_basis=out_basis,
        source_slots=tuple(int(s) for s in source_slots),
        output_slots=tuple(int(s) for s in output_slots),
        residual_input=res_in,
        residual_output=res_out,
        phase_reference=phase_reference,
        grid_summary=summary,
    )


def project_piecewise_phase(
    start_s: float,
    stop_s: float,
    segments: Sequence[tuple[float, float, float]],
    *,
    keep_complement: bool = True,
    max_segments: int = DEFAULT_MAX_MODES,
    phase_reference: str = "optical_input",
) -> FieldProjection:
    """Analytic overlap projection for a flat-top mode with piecewise-constant phase.

    When ``keep_complement=True`` the returned ``FieldProjection`` is a full
    unitary ``s x s`` matrix acting on the original flat-top mode (index 0) and
    the ``s - 1`` orthonormal complement modes (indices ``1..s-1``).  When
    ``keep_complement=False`` it returns the ``1 x 1`` contractive amplitude
    overlap ``K[0, 0]`` for vacuum-completed marginal propagation.
    """
    t0 = float(start_s)
    t1 = float(stop_s)
    if not (math.isfinite(t0) and math.isfinite(t1)) or t1 <= t0:
        raise FieldProjectionError(f"invalid interval [{start_s}, {stop_s})")
    duration = t1 - t0
    pieces: list[tuple[float, float]] = []
    for seg in segments:
        if len(seg) != 3:
            raise FieldProjectionError("each segment must be (start_s, stop_s, phase_rad)")
        a, b, theta = float(seg[0]), float(seg[1]), float(seg[2])
        if not (math.isfinite(a) and math.isfinite(b) and math.isfinite(theta)):
            raise FieldProjectionError(
                "segment bounds and phase must be finite", code="non_finite_input"
            )
        lo = max(t0, a)
        hi = min(t1, b)
        if hi > lo + 1e-18 * max(1.0, duration):
            pieces.append((hi - lo, theta))
    if not pieces:
        raise FieldProjectionError("segments do not overlap [start_s, stop_s)")
    if len(pieces) > max_segments:
        raise FieldProjectionError(
            f"piecewise segment count {len(pieces)} exceeds budget max_segments={max_segments}",
            code="field_budget_exceeded",
        )
    weights = np.array([dt for dt, _ in pieces], dtype=float)
    total = float(weights.sum())
    if abs(total - duration) > 1e-9 * max(1.0, duration):
        raise FieldProjectionError(
            f"segments cover {total:.12g} s, expected {duration:.12g} s",
            code="incomplete_segments",
        )
    fracs = weights / total
    s = len(pieces)
    phases = [th for _, th in pieces]

    # Exact orthonormal basis Q with column 0 = sqrt(fracs) (flat-top mode).
    v0 = np.sqrt(fracs)
    Q = np.zeros((s, s), dtype=float)
    Q[:, 0] = v0
    col = 1
    eye = np.eye(s, dtype=float)
    for j in range(s):
        if col >= s:
            break
        u = eye[:, j].copy()
        for c in range(col):
            u -= np.dot(Q[:, c], u) * Q[:, c]
        nrm = float(np.linalg.norm(u))
        if nrm > 1e-12:
            Q[:, col] = u / nrm
            col += 1
    if col != s:
        raise FieldProjectionError("failed to construct orthogonal sub-segment complement basis")

    D = np.diag([complex(math.cos(th), math.sin(th)) for th in phases])
    U = Q.T @ D @ Q
    K = U if keep_complement else U[:1, :1].copy()
    rank = s if keep_complement else 1
    return FieldProjection(
        K=K,
        input_rank=rank,
        output_rank=rank,
        phase_reference=phase_reference,
        grid_summary={"start_s": t0, "stop_s": t1, "segments": s},
        metadata={
            "kind": "piecewise_phase",
            "keep_complement": bool(keep_complement),
            "fractions": [float(f) for f in fracs],
            "phases_rad": [float(th) for th in phases],
            "complement_norm": float(np.linalg.norm(U[1:, 0])) if s > 1 else 0.0,
        },
    )


def project_delay_field(
    *,
    period_s: float,
    nominal_slots: int,
    residual_s: float,
    output_slots: Sequence[int],
    width_s: float | None = None,
    origin_s: float = 0.0,
    available_start: int | None = None,
    available_stop: int | None = None,
    boundary_kind: str = "vacuum",
    correlated_boundary: bool = False,
    max_modes: int = DEFAULT_MAX_MODES,
) -> FieldProjection:
    """Wrap :func:`cvsim.tdm.temporal_delay.project_delay` as a :class:`FieldProjection`."""
    try:
        basis = SlotWindowBasis(
            period_s=period_s,
            nominal_slots=nominal_slots,
            width_s=width_s,
            origin_s=origin_s,
        )
        boundary = DelayBoundary(
            kind=boundary_kind,
            available_start=available_start,
            available_stop=available_stop,
            correlated=correlated_boundary,
        )
        proj = project_delay(basis, output_slots, residual_s, boundary)
    except TemporalDelayError as exc:
        msg = str(exc)
        code = (
            "missing_history"
            if ("outside provided" in msg or "unavailable" in msg)
            else "invalid_delay"
        )
        raise FieldProjectionError(msg, code=code) from exc
    if proj.K.shape[0] > max_modes or proj.K.shape[1] > max_modes:
        raise FieldProjectionError(
            f"delay projection shape {proj.K.shape} exceeds max_modes={max_modes}",
            code="field_budget_exceeded",
        )
    return FieldProjection(
        K=np.asarray(proj.K, dtype=np.complex128),
        input_rank=int(proj.K.shape[1]),
        output_rank=int(proj.K.shape[0]),
        source_slots=proj.source_slots,
        output_slots=proj.output_slots,
        grid_summary={
            "period_s": float(period_s),
            "nominal_slots": int(nominal_slots),
            "residual_s": float(residual_s),
            "boundary_kind": boundary_kind,
        },
        metadata={"kind": "rectangular_delay", "delay_projection": proj.to_dict()},
    )


def propagate_joint_field(
    state: GaussianState,
    projection: FieldProjection,
    *,
    active_modes: Sequence[int] | None = None,
    assume_independent_vacuum: bool = False,
    displacement: np.ndarray | None = None,
    atol: float = 1e-10,
) -> GaussianState:
    """Propagate a joint Gaussian state through a complex :class:`FieldProjection`.

    Spectator modes (not in ``active_modes``) are carried through untouched so
    all cross-covariance blocks with entangled partners stay exact.  If the
    projection omits orthogonal modes (``K K† != I``), the caller must
    explicitly pass ``assume_independent_vacuum=True``; otherwise
    :class:`FieldProjectionError` (``code="complement_mode_required"``) is
    raised to prevent silently discarding non-vacuum/correlated complements.
    """
    if not isinstance(state, GaussianState):
        raise FieldProjectionError("state must be a GaussianState")
    if not isinstance(projection, FieldProjection):
        raise FieldProjectionError("projection must be a FieldProjection")
    n_in = projection.n_in
    n_out = projection.n_out
    m_total = state.nmode
    if active_modes is None:
        if m_total != n_in:
            raise FieldProjectionError(
                f"state has {m_total} modes, projection expects {n_in}",
                code="mode_count_mismatch",
            )
        active = list(range(n_in))
    else:
        active = [int(i) for i in active_modes]
        if len(active) != n_in:
            raise FieldProjectionError(
                f"active_modes length {len(active)} does not match projection n_in={n_in}",
                code="mode_count_mismatch",
            )
        if len(set(active)) != len(active) or any(i < 0 or i >= m_total for i in active):
            raise FieldProjectionError("active_modes indices are invalid or duplicated")
    needs_vacuum = not projection.is_unitary_on_outputs(atol=atol) or n_out < n_in
    if needs_vacuum and not assume_independent_vacuum:
        raise FieldProjectionError(
            "projection drops orthogonal complement modes; keep complements in the "
            "joint state or explicitly confirm independent vacuum completion",
            code="complement_mode_required",
        )
    spectators = [i for i in range(m_total) if i not in active]
    m_spec = len(spectators)
    m_out = n_out + m_spec

    X_act, Y_act = projection.xxpp_matrices(with_vacuum_completion=needs_vacuum)
    # Build full xxpp map placing projected modes at [0..n_out-1] and spectators
    # at [n_out..m_out-1].
    X_full = np.zeros((2 * m_out, 2 * m_total), dtype=float)
    Y_full = np.zeros((2 * m_out, 2 * m_out), dtype=float)

    act_x_in = active
    act_p_in = [m_total + i for i in active]
    act_in_idx = act_x_in + act_p_in
    act_out_idx = list(range(n_out)) + [m_out + i for i in range(n_out)]
    X_full[np.ix_(act_out_idx, act_in_idx)] = X_act
    Y_full[np.ix_(act_out_idx, act_out_idx)] = Y_act

    for pos, src_mode in enumerate(spectators):
        dst_mode = n_out + pos
        X_full[dst_mode, src_mode] = 1.0
        X_full[m_out + dst_mode, m_total + src_mode] = 1.0

    V_out = X_full @ state.V @ X_full.T + Y_full
    V_out = 0.5 * (V_out + V_out.T)
    r_out = X_full @ state.rbar
    if displacement is not None:
        disp = np.asarray(displacement, dtype=float)
        if disp.shape != (2 * m_out,):
            raise FieldProjectionError(f"displacement must have shape ({2 * m_out},)")
        r_out = r_out + disp
    return GaussianState(V=V_out, rbar=r_out)
