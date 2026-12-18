"""Independent finite-window reference for P5 sub-slot delay tests.

This module deliberately avoids the production delay projector.  It builds
rectangular temporal-mode overlaps by direct interval intersection integrals
and assembles the finite input joint covariance from explicit per-slot states.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from cvsim.gaussian.state import GaussianState


def rect_overlap(
    out_start: float,
    out_stop: float,
    in_start: float,
    in_stop: float,
    *,
    period_s: float,
    width_s: float,
) -> float:
    """Normalized overlap integral of two rectangular slot modes, by interval math."""
    lo = max(out_start, in_start)
    hi = min(out_stop, in_stop)
    if hi <= lo:
        return 0.0
    return (hi - lo) / width_s


def dense_overlap_matrix(
    output_slots: list[int],
    source_slots: list[int],
    *,
    period_s: float,
    width_s: float,
    total_delay_s: float,
) -> np.ndarray:
    """Build ``K[k, j]`` independently from interval intersections."""
    K = np.zeros((len(output_slots), len(source_slots)), dtype=float)
    for r, k in enumerate(output_slots):
        out_lo = k * period_s
        out_hi = out_lo + width_s
        for c, j in enumerate(source_slots):
            in_lo = j * period_s + total_delay_s
            in_hi = in_lo + width_s
            K[r, c] = rect_overlap(out_lo, out_hi, in_lo, in_hi, period_s=period_s, width_s=width_s)
    return K


def dense_channel(K: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """xxpp channel ``X = diag(K, K)``, ``Y = (I − X Xᵀ)/2``."""
    k = np.asarray(K, dtype=float)
    n_out, n_in = k.shape
    zero = np.zeros((n_out, n_in))
    X = np.block([[k, zero], [zero, k]])
    Y = 0.5 * (np.eye(2 * n_out) - X @ X.T)
    return X, 0.5 * (Y + Y.T)


@dataclass(frozen=True)
class ReferenceResult:
    """Result of the independent finite-window reference.

    Attributes:
        K: Overlap matrix.
        V_out: Output xxpp covariance.
        r_out: Output xxpp mean vector.
        output_slots: Output slot list.
        source_slots: Source slot list.
        total_delay_s: Total delay used.
    """

    K: np.ndarray
    V_out: np.ndarray
    r_out: np.ndarray
    output_slots: tuple[int, ...]
    source_slots: tuple[int, ...]
    total_delay_s: float


def reference_delay_window(
    *,
    output_slots: list[int],
    input_states: dict[int, GaussianState],
    period_s: float,
    width_s: float,
    total_delay_s: float,
    boundary_vacuum: bool = True,
) -> ReferenceResult:
    """Apply a sub-slot delay to a finite window of independent input modes.

    Every input slot in the union of contributing source slots must be either
    present in ``input_states`` or (when ``boundary_vacuum``) treated as an
    independent vacuum mode.
    """
    out_slots = sorted(output_slots)
    source_set: set[int] = set()
    for k in out_slots:
        out_lo, out_hi = k * period_s, k * period_s + width_s
        for j in range(
            math.floor((out_lo - total_delay_s - width_s) / period_s) - 1,
            math.ceil((out_hi - total_delay_s) / period_s) + 1,
        ):
            in_lo = j * period_s + total_delay_s
            if min(out_hi, in_lo + width_s) > max(out_lo, in_lo) + 1e-15 * period_s:
                source_set.add(j)
    src_slots = sorted(source_set)
    K = dense_overlap_matrix(
        out_slots,
        src_slots,
        period_s=period_s,
        width_s=width_s,
        total_delay_s=total_delay_s,
    )
    n_in = len(src_slots)
    V_in = np.zeros((2 * n_in, 2 * n_in), dtype=float)
    r_in = np.zeros(2 * n_in, dtype=float)
    for idx, j in enumerate(src_slots):
        st = input_states.get(j)
        if st is None:
            if not boundary_vacuum:
                raise ValueError(f"missing input slot {j} and boundary_vacuum=False")
            st = GaussianState.vacuum(1)
        if st.nmode != 1:
            raise ValueError("input states must be single-mode")
        ix, ip = idx, n_in + idx
        V_in[ix, ix] = st.V[0, 0]
        V_in[ix, ip] = st.V[0, 1]
        V_in[ip, ix] = st.V[1, 0]
        V_in[ip, ip] = st.V[1, 1]
        r_in[ix] = st.rbar[0]
        r_in[ip] = st.rbar[1]
    X, Y = dense_channel(K)
    V_out = X @ V_in @ X.T + Y
    r_out = X @ r_in
    return ReferenceResult(
        K=K,
        V_out=0.5 * (V_out + V_out.T),
        r_out=r_out,
        output_slots=tuple(out_slots),
        source_slots=tuple(src_slots),
        total_delay_s=float(total_delay_s),
    )
