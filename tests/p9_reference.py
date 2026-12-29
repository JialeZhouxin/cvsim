"""Independent P9 reference implementations for sub-slot, field, noise and visible checks.

This module intentionally relies only on standard-library math and NumPy.  It
never imports the P9 modules under test (``subslot``, ``field_projection``,
``joint_noise``, ``stream_visible``) nor the existing ``window_control``,
``temporal_modes``, ``temporal_delay``, ``response``, ``processes`` or
``visible`` implementations so that all expected values are genuinely derived
from first principles.

Conventions: xxpp ordering, hbar = 1, vacuum variance = 1/2, units in s and rad.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

# ---------------------------------------------------------------------------
# A. Independent sub-slot timing arithmetic
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpectedWindowTiming:
    """Closed-form timing expectations for one half-open sample window."""

    sample_indices: tuple[int, ...]
    sample_times_s: tuple[float, ...]
    window_close_s: float
    measured_s: float
    delivered_s: float
    computed_s: float
    effective_s: float
    stays_in_slot: bool


def expected_subslot_timeline(
    *,
    slot: int,
    slot_period_s: float,
    sample_period_s: float,
    window_start_s: float,
    window_stop_s: float,
    delivery_latency_s: float = 0.0,
    compute_delay_s: float = 0.0,
    driver_delay_s: float = 0.0,
    origin_s: float = 0.0,
    jitter_s: Mapping[int, float] | None = None,
    missing_indices: Sequence[int] = (),
) -> ExpectedWindowTiming:
    """Compute sample dependencies and delivery/effective times from scratch.

    Uses the half-open window ``[slot_start + window_start, slot_start + window_stop)``
    with sample timestamps ``origin_s + k * sample_period_s + jitter_s.get(k, 0.0)``.
    The window seals at ``max(window_stop_abs, max(dependent_actual_times))``.
    """
    slot_start = slot * slot_period_s
    slot_stop = slot_start + slot_period_s
    abs_start = slot_start + window_start_s
    abs_stop = slot_start + window_stop_s
    jitter = dict(jitter_s or {})
    missing = {int(i) for i in missing_indices}
    max_j = max((abs(float(v)) for v in jitter.values()), default=0.0)
    k_lo = max(0, int(math.floor((abs_start - origin_s - max_j) / sample_period_s)) - 2)
    k_hi = max(k_lo, int(math.ceil((abs_stop - origin_s + max_j) / sample_period_s)) + 2)
    eps = 1e-18 * max(1.0, abs_stop)
    indices: list[int] = []
    times: list[float] = []
    for k in range(k_lo, k_hi + 1):
        t = origin_s + k * sample_period_s + float(jitter.get(k, 0.0))
        if abs_start - eps <= t < abs_stop - eps and k not in missing:
            indices.append(k)
            times.append(t)
    measured = max([abs_stop, *times]) if times else abs_stop
    delivered = measured + delivery_latency_s
    computed = delivered + compute_delay_s
    effective = computed + driver_delay_s
    stays_in_slot = effective < slot_stop - eps
    return ExpectedWindowTiming(
        sample_indices=tuple(indices),
        sample_times_s=tuple(times),
        window_close_s=abs_stop,
        measured_s=measured,
        delivered_s=delivered,
        computed_s=computed,
        effective_s=effective,
        stays_in_slot=stays_in_slot,
    )


# ---------------------------------------------------------------------------
# B. Independent piecewise-phase and continuous-envelope optical references
# ---------------------------------------------------------------------------


def complex_to_xxpp_matrix(K: np.ndarray) -> np.ndarray:
    """Build real xxpp matrix ``[[Re K, -Im K], [Im K, Re K]]`` from complex K."""
    Kc = np.asarray(K, dtype=np.complex128)
    re = Kc.real
    im = Kc.imag
    return np.block([[re, -im], [im, re]])


def piecewise_phase_overlap(
    start_s: float,
    stop_s: float,
    segments: Sequence[tuple[float, float, float]],
) -> complex:
    """Exact amplitude overlap of a flat-top slot mode with piecewise phase.

    ``segments`` contains ``(seg_start, seg_stop, phase_rad)`` entries covering
    ``[start_s, stop_s)``; each piece contributes ``(dt / T) * exp(i * phase)``.
    """
    duration = stop_s - start_s
    if duration <= 0.0:
        raise ValueError("stop_s must exceed start_s")
    total = 0.0 + 0.0j
    for a, b, theta in segments:
        lo = max(start_s, a)
        hi = min(stop_s, b)
        if hi > lo:
            total += ((hi - lo) / duration) * complex(math.cos(theta), math.sin(theta))
    return total


def explicit_subsegment_optical_state(
    V_in: np.ndarray,
    r_in: np.ndarray,
    segments: Sequence[tuple[float, float, float]],
    *,
    extra_modes: int = 0,
) -> tuple[np.ndarray, np.ndarray, complex, float]:
    """Propagate a flat-top mode by splitting into orthogonal sub-segment modes.

    Constructs an orthonormal basis ``Q`` whose first column is the normalized
    flat-top vector ``[sqrt(p_0), sqrt(p_1), ...]`` (``p_i = dt_i / T``) and
    whose remaining columns span the orthogonal complement.  Mode 0 is split
    into the sub-segments (coupled with vacuum complements), rotated by each
    segment's phase ``theta_i``, and recombined through ``Q†``.  Any
    ``extra_modes`` (spectator/entangled modes) are carried unchanged in the
    joint Gaussian state.

    Returns ``(V_full, r_full, orig_coeff, comp_mag)`` where mode 0 of the
    returned state is the original flat-top mode, modes ``1..s-1`` are the
    orthogonal complement modes, and the last ``extra_modes`` modes are the
    untouched spectators.
    """
    weights = np.array([max(0.0, float(b) - float(a)) for a, b, _ in segments], dtype=float)
    total = float(weights.sum())
    if total <= 0.0:
        raise ValueError("segments must have positive total duration")
    fracs = weights / total
    s = len(segments)
    phases = [float(theta) for _, _, theta in segments]

    # Build real orthonormal matrix Q with column 0 = sqrt(fracs).
    v0 = np.sqrt(fracs)
    M = np.eye(s, dtype=float)
    M[:, 0] = v0
    # Modified Gram-Schmidt to preserve exact column 0.
    Q = np.zeros((s, s), dtype=float)
    Q[:, 0] = v0
    col = 1
    for j in range(s):
        if col >= s:
            break
        u = M[:, j].copy()
        for c in range(col):
            u -= np.dot(Q[:, c], u) * Q[:, c]
        nrm = float(np.linalg.norm(u))
        if nrm > 1e-12:
            Q[:, col] = u / nrm
            col += 1
    assert col == s

    # Build initial joint state: mode 0 + extra_modes from (V_in, r_in),
    # plus (s - 1) vacuum complement modes inserted at slots 1..s-1.
    m_in = 1 + extra_modes
    assert V_in.shape == (2 * m_in, 2 * m_in)
    assert r_in.shape == (2 * m_in,)
    m_tot = s + extra_modes
    V_joint = 0.5 * np.eye(2 * m_tot, dtype=float)
    r_joint = np.zeros(2 * m_tot, dtype=float)
    src_modes = [0, *[1 + k for k in range(extra_modes)]]
    dst_modes = [0, *[s + k for k in range(extra_modes)]]
    src_idx = src_modes + [m_in + i for i in src_modes]
    dst_idx = dst_modes + [m_tot + i for i in dst_modes]
    V_joint[np.ix_(dst_idx, dst_idx)] = V_in[np.ix_(src_idx, src_idx)]
    r_joint[dst_idx] = r_in[src_idx]

    # Split: U_split maps flat-top + complements -> physical sub-segments.
    # For flat-top mode 0, a_sub_i = sqrt(p_i) * a_0 + ... = Q[i, :] @ a_basis.
    U_split = np.eye(m_tot, dtype=np.complex128)
    U_split[:s, :s] = Q
    # Phase rotation on each physical sub-segment.
    D_phase = np.eye(m_tot, dtype=np.complex128)
    for i, th in enumerate(phases):
        D_phase[i, i] = complex(math.cos(th), math.sin(th))
    # Recombine onto flat-top + complements via Q†.
    U_tot = U_split.conj().T @ D_phase @ U_split
    S = complex_to_xxpp_matrix(U_tot)
    V_out = S @ V_joint @ S.T
    V_out = 0.5 * (V_out + V_out.T)
    r_out = S @ r_joint
    orig_coeff = U_tot[0, 0]
    comp_mag = float(np.linalg.norm(U_tot[1:s, 0]))
    return V_out, r_out, orig_coeff, comp_mag


def numeric_overlap_matrix(
    in_funcs: Sequence[Callable[[np.ndarray], np.ndarray]],
    out_funcs: Sequence[Callable[[np.ndarray], np.ndarray]],
    grid: np.ndarray,
    weights: np.ndarray,
    transfer: Callable[[np.ndarray], np.ndarray] | None = None,
) -> np.ndarray:
    """Direct quadrature overlap ``K[a, b] = sum_n w_n conj(out_a(t_n)) tr(t_n) in_b(t_n)``."""
    g = np.asarray(grid, dtype=float)
    w = np.asarray(weights, dtype=float)
    tr = (
        np.ones_like(g, dtype=np.complex128)
        if transfer is None
        else np.asarray(transfer(g), dtype=np.complex128)
    )
    in_mat = np.stack([np.asarray(fn(g), dtype=np.complex128) for fn in in_funcs], axis=0)
    out_mat = np.stack([np.asarray(fn(g), dtype=np.complex128) for fn in out_funcs], axis=0)
    return (out_mat.conj() * (w * tr)[None, :]) @ in_mat.T


def quadrature_weights_midpoint(a: float, b: float, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Midpoint quadrature grid and uniform positive weights on ``[a, b)``."""
    dt = (b - a) / n
    grid = a + (np.arange(n, dtype=float) + 0.5) * dt
    weights = np.full(n, dt, dtype=float)
    return grid, weights


def rectangular_delay_overlap_matrix(
    output_slots: Sequence[int],
    source_slots: Sequence[int],
    *,
    period_s: float,
    total_delay_s: float,
    width_s: float | None = None,
    origin_s: float = 0.0,
) -> np.ndarray:
    """Exact overlap matrix for shifted rectangular slot modes."""
    w = period_s if width_s is None else width_s
    K = np.zeros((len(output_slots), len(source_slots)), dtype=float)
    for r, k in enumerate(output_slots):
        lo_out = origin_s + k * period_s
        hi_out = lo_out + w
        for c, j in enumerate(source_slots):
            lo_in = origin_s + j * period_s + total_delay_s
            hi_in = lo_in + w
            ov = max(0.0, min(hi_out, hi_in) - max(lo_out, lo_in))
            if ov > 0.0:
                K[r, c] = ov / w
    return K


# ---------------------------------------------------------------------------
# C. Independent correlated-noise, direct convolution & dense Gaussian Bayes
# ---------------------------------------------------------------------------


def ar1_covariance_matrix(
    times_s: Sequence[float],
    *,
    variance: float,
    rho_ref: float,
    ref_dt_s: float,
) -> np.ndarray:
    """Stationary continuous-time AR(1) (OU) covariance matrix for arbitrary times.

    For positive ``rho_ref`` and ``dt = |t_i - t_j|``:
    ``Cov(t_i, t_j) = variance * rho_ref ** (dt / ref_dt_s)``.
    """
    t = np.asarray(times_s, dtype=float)
    n = t.shape[0]
    cov = np.zeros((n, n), dtype=float)
    for i in range(n):
        for j in range(n):
            dt = abs(t[i] - t[j])
            if dt == 0.0:
                cov[i, j] = variance
            else:
                cov[i, j] = variance * (rho_ref ** (dt / ref_dt_s))
    return cov


def shared_memory_joint_covariance(
    channel_times: Sequence[Sequence[float]],
    couplings: Sequence[float],
    *,
    source_var: float,
    rho_ref: float,
    ref_dt_s: float,
    indep_vars: Sequence[float] | None = None,
) -> np.ndarray:
    """Full joint covariance across channels sharing one stationary AR(1) source.

    Ordering is ``[ch0 t0..t_{n0-1}, ch1 t0..t_{n1-1}, ...]``.
    """
    all_times: list[float] = []
    all_couplings: list[float] = []
    indep_diag: list[float] = []
    iv = [0.0] * len(channel_times) if indep_vars is None else list(indep_vars)
    for times, c, v in zip(channel_times, couplings, iv, strict=True):
        for t in times:
            all_times.append(float(t))
            all_couplings.append(float(c))
            indep_diag.append(float(v))
    base = ar1_covariance_matrix(all_times, variance=source_var, rho_ref=rho_ref, ref_dt_s=ref_dt_s)
    g = np.asarray(all_couplings, dtype=float)
    return (g[:, None] * base) * g[None, :] + np.diag(indep_diag)


def direct_filter_toeplitz(impulse: Sequence[float], n_out: int, n_in: int) -> np.ndarray:
    """Lower Toeplitz convolution matrix ``y[i] = sum_m h[m] x[i - m]``."""
    h = np.asarray(impulse, dtype=float)
    H = np.zeros((n_out, n_in), dtype=float)
    for i in range(n_out):
        for m in range(h.size):
            j = i - m
            if 0 <= j < n_in:
                H[i, j] = h[m]
    return H


def single_pole_impulse(fc_hz: float, dt_s: float, n: int, dc_gain: float = 1.0) -> np.ndarray:
    """Exact discrete single-pole impulse response on piecewise-constant input."""
    a = math.exp(-2.0 * math.pi * fc_hz * dt_s)
    return dc_gain * (1.0 - a) * (a ** np.arange(n, dtype=float))


def dense_gaussian_condition(
    mean: np.ndarray,
    cov: np.ndarray,
    obs_indices: Sequence[int],
    obs_values: Sequence[float],
    *,
    tol: float = 1e-12,
) -> tuple[np.ndarray, np.ndarray]:
    """Independent dense linear-Gaussian conditioning via eigendecomposition."""
    mu = np.asarray(mean, dtype=float).copy()
    S_full = np.asarray(cov, dtype=float).copy()
    idx = [int(i) for i in obs_indices]
    y = np.asarray(obs_values, dtype=float)
    D = S_full[:, idx]
    S = 0.5 * (S_full[np.ix_(idx, idx)] + S_full[np.ix_(idx, idx)].T)
    evals, evecs = np.linalg.eigh(S)
    lam_max = float(evals[-1]) if evals.size else 0.0
    keep = evals > max(tol * max(lam_max, 1.0), 1e-15)
    innov = y - mu[idx]
    if not np.all(keep):
        null_res = evecs[:, ~keep].T @ innov
        if np.max(np.abs(null_res)) > 1e-8 * max(1.0, float(np.linalg.norm(innov))):
            raise ValueError(f"inconsistent singular observation: {null_res}")
    if not np.any(keep):
        return mu, S_full
    U = evecs[:, keep]
    lam = evals[keep]
    mu_post = mu + D @ (U @ ((U.T @ innov) / lam))
    DU = D @ U
    cov_post = S_full - (DU / lam[None, :]) @ DU.T
    cov_post = 0.5 * (cov_post + cov_post.T)
    return mu_post, cov_post


def tmsv_cov_xxpp(r: float) -> np.ndarray:
    """Two-mode squeezed vacuum covariance matrix in xxpp order (hbar=1)."""
    ch = math.cosh(2.0 * r)
    sh = math.sinh(2.0 * r)
    return 0.5 * np.array(
        [
            [ch, sh, 0.0, 0.0],
            [sh, ch, 0.0, 0.0],
            [0.0, 0.0, ch, -sh],
            [0.0, 0.0, -sh, ch],
        ],
        dtype=float,
    )


def architecture_91_variances(
    r: float = 0.6, efficiencies: Sequence[float] = (1.0, 0.5, 1e-9)
) -> dict[str, Any]:
    """Closed-form conditional variance of mode B's x given mode A's noisy x."""
    V = tmsv_cov_xxpp(r)
    prior_var = float(V[1, 1])
    out: dict[str, Any] = {"prior_var": prior_var, "by_eta": {}}
    for eta in efficiencies:
        noise_var = (1.0 - eta) / (2.0 * eta)
        joint_mean = np.zeros(5, dtype=float)
        H = np.array([[1.0, 0.0, 0.0, 0.0]])
        cross = V @ H.T
        joint_cov = np.block([[V, cross], [cross.T, H @ V @ H.T + np.array([[noise_var]])]])
        _, post = dense_gaussian_condition(joint_mean, joint_cov, [4], [0.0])
        cond_var = float(post[1, 1])
        out["by_eta"][float(eta)] = {
            "conditional_var": cond_var,
            "explained_var": prior_var - cond_var,
        }
    return out
