from __future__ import annotations

import numpy as np
import pytest

from cvsim.gaussian.channels import is_cp_channel
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.temporal_delay import (
    DelayBoundary,
    SlotWindowBasis,
    TemporalDelayError,
    apply_delay_channel,
    integer_delay_map,
    project_delay,
)
from cvsim.tdm.temporal_modes import ModeBasis


def test_delay_signed_overlap() -> None:
    basis = SlotWindowBasis(period_s=40e-9, nominal_slots=128)
    # 5120 ns exactly: identity shift k -> k-128.
    exact = project_delay(basis, 3, 0.0)
    assert integer_delay_map(exact) == {0: -128, 1: -127, 2: -126}
    assert np.allclose(exact.K.sum(axis=1), 1.0, atol=1e-15)

    # 5120.1 ns: main source k-128 coefficient 0.9975, neighbour k-129 0.0025.
    plus = project_delay(basis, [0], 0.1e-9)
    row = {s: plus.K[0, i] for i, s in enumerate(plus.source_slots)}
    assert abs(row[-128] - 0.9975) < 1e-12
    assert abs(row[-129] - 0.0025) < 1e-12
    assert abs(row.get(-127, 0.0)) < 1e-15
    assert abs(row[-128] ** 2 + row[-129] ** 2 - 0.9950125) < 1e-12

    # 5119.9 ns (residual -0.1 ns): main k-128 0.9975, neighbour k-127 0.0025.
    minus = project_delay(basis, [0], -0.1e-9)
    row_m = {s: minus.K[0, i] for i, s in enumerate(minus.source_slots)}
    assert abs(row_m[-128] - 0.9975) < 1e-12
    assert abs(row_m[-127] - 0.0025) < 1e-12
    assert abs(row_m.get(-129, 0.0)) < 1e-15

    # Sign flip is caught: swapping residual signs swaps neighbours.
    assert row[-129] > row.get(-127, 0.0) and row_m[-127] > row_m.get(-129, 0.0)

    # Negative physical delay and arbitrary ModeBasis rejected.
    with pytest.raises(TemporalDelayError):
        project_delay(SlotWindowBasis(40e-9, 0), [0], -1e-12)
    with pytest.raises(TemporalDelayError):
        project_delay(ModeBasis, 1, 0.0)  # type: ignore[arg-type]


def test_vacuum_completion_is_correlated() -> None:
    # Fixed two-row overlap matrix from the plan.
    k = np.array([[0.0025, 0.9975, 0.0], [0.0, 0.0025, 0.9975]])
    kk = k @ k.T
    assert np.linalg.svd(k, compute_uv=False)[0] <= 1.0 + 1e-12

    basis = SlotWindowBasis(period_s=40e-9, nominal_slots=128)
    proj = project_delay(basis, [0, 1], 0.1e-9)
    kp = proj.K
    # The produced overlap matrix has the same structure (main 0.9975, neighbour 0.0025).
    assert kp.shape[0] == 2
    X, Y = proj.xxpp_matrices()
    # Y diagonal 0.00249375, negative off-diagonal -0.001246875.
    assert abs(Y[0, 0] - 0.00249375) < 1e-12
    assert abs(Y[2, 2] - 0.00249375) < 1e-12
    assert abs(Y[0, 1] - (-0.001246875)) < 1e-12
    assert abs(Y[2, 3] - (-0.001246875)) < 1e-12
    assert abs(Y[1, 1] - 0.00249375) < 1e-12
    # Same block for the explicit fixed matrix.
    y_fixed = 0.5 * (np.eye(4) - np.block([[kk, np.zeros((2, 2))], [np.zeros((2, 2)), kk]]))
    assert abs(y_fixed[0, 0] - 0.00249375) < 1e-12
    assert abs(y_fixed[0, 1] - (-0.001246875)) < 1e-12

    # CP and contraction.
    diag = proj.channel_diagnostics()
    assert diag["contraction_ok"] and diag["cp"]
    # Square sub-block (single input mode) also passes the existing CP helper.
    sq = project_delay(
        SlotWindowBasis(40e-9, 128),
        [0],
        0.0,
        DelayBoundary(kind="provided", available_start=-128, available_stop=1),
    )
    assert is_cp_channel(*sq.xxpp_matrices())

    # Vacuum invariant: output covariance is I/2 exactly (not correlated).
    vac = GaussianState.vacuum(X.shape[1] // 2)
    out = apply_delay_channel(vac, proj)
    np.testing.assert_allclose(out.V, 0.5 * np.eye(X.shape[0]), atol=1e-12)

    # Independent diagonal-only noise breaks vacuum invariance (catches the
    # "wrong single transmittance / independent noise" scheme).
    y_bad = np.diag(np.diag(Y))
    out_bad = GaussianState(V=X @ vac.V @ X.T + y_bad, rbar=X @ vac.rbar)
    assert np.max(np.abs(out_bad.V - 0.5 * np.eye(4))) > 1e-3
    assert abs(out_bad.V[0, 1]) > 1e-5

    # Single-slot coherent pulse: mean follows K, covariance remains vacuum.
    # Source column 1 (slot -128 relative to output 0) carries coherent x=sqrt(2)*alpha.
    alpha = 0.3
    vac_in = GaussianState.vacuum(3)
    state_in = GaussianState(
        V=vac_in.V.copy(), rbar=np.array([0.0, np.sqrt(2) * alpha, 0.0, 0.0, 0.0, 0.0])
    )
    out_pulse = apply_delay_channel(state_in, proj)
    expected_x = kp @ np.array([0.0, np.sqrt(2) * alpha, 0.0])
    np.testing.assert_allclose(out_pulse.rbar[:2], expected_x, atol=1e-12)
    np.testing.assert_allclose(out_pulse.V, 0.5 * np.eye(4), atol=1e-12)

    # Squeezed pair and remote reference: cross covariance propagates by K.
    r = 0.6
    vin = np.eye(6) * 0.5
    vin[0, 0] = 0.5 * np.exp(-2 * r)
    vin[3, 3] = 0.5 * np.exp(2 * r)
    # Remote reference mode (input mode 2) correlated with input mode 1.
    vin[1, 1] = 1.0
    vin[2, 2] = 1.0
    vin[1, 2] = 0.2
    vin[2, 1] = 0.2
    vstate = GaussianState(V=vin, rbar=np.zeros(6))
    assert np.all(np.linalg.eigvalsh(vin + 0.5j * _omega(3)) >= -1e-10)
    out_sq = apply_delay_channel(vstate, proj)
    # Output x cov = K V_in,x K^T + (I-KK^T)/2
    expected_vx = kp @ vin[:3, :3] @ kp.T + 0.5 * (np.eye(2) - kp @ kp.T)
    np.testing.assert_allclose(out_sq.V[:2, :2], expected_vx, atol=1e-12)
    assert np.all(np.linalg.eigvalsh(out_sq.V + 0.5j * _omega(2)) >= -1e-10)


def _omega(n: int) -> np.ndarray:
    return np.block([[np.zeros((n, n)), np.eye(n)], [-np.eye(n), np.zeros((n, n))]])


def test_missing_squeezed_boundary() -> None:
    basis = SlotWindowBasis(period_s=40e-9, nominal_slots=128)
    # Output slot 0 uses source slot -129 when δτ=+0.1 ns. Reject/unknown
    # squeezed boundary must not silently be replaced by vacuum.
    with pytest.raises(TemporalDelayError):
        project_delay(basis, [0], 0.1e-9, DelayBoundary(kind="reject"))
    with pytest.raises(TemporalDelayError):
        project_delay(
            basis,
            [0],
            0.1e-9,
            DelayBoundary(kind="provided", available_start=-128, available_stop=0),
        )
    with pytest.raises(TemporalDelayError):
        project_delay(basis, [0], 0.1e-9, DelayBoundary(kind="vacuum", correlated=True))
    # A sufficient provided range is accepted.
    proj = project_delay(
        basis,
        [0],
        0.1e-9,
        DelayBoundary(kind="provided", available_start=-129, available_stop=1),
    )
    assert proj.K.shape[1] == 2
    # Zero residual needs only k-128.
    proj0 = project_delay(
        basis,
        [0],
        0.0,
        DelayBoundary(kind="provided", available_start=-128, available_stop=1),
    )
    assert integer_delay_map(proj0) == {0: -128}
