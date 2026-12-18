from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.tdm.errors import TdmError
from cvsim.tdm.receiver import linearize_receiver, resolve_receiver
from cvsim.tdm.response import (
    ResponseError,
    ResponsePlan,
    advance_response,
    compile_response,
    initialize_response,
    joint_noise_covariance,
    readout_covariance,
    response_matrix,
)
from cvsim.tdm.temporal_delay import SlotWindowBasis


def test_impulse_across_slots() -> None:
    dt = 1e-9
    plan = ResponsePlan(kind="fir", dt=dt, fir_coeffs=(0.75, 0.25), dc_gain=1.0)
    state = initialize_response(plan, channels=1)
    inputs = np.zeros((6, 1))
    inputs[0, 0] = 1.0
    block = advance_response(plan, state, inputs, until_s=6 * dt)
    np.testing.assert_allclose(block.values[:, 0], [0.75, 0.25, 0.0, 0.0, 0.0, 0.0], atol=1e-15)
    # Chunked advance gives identical values and carries filter memory.
    state2 = initialize_response(plan, channels=1)
    out = []
    # impulse split across chunks: chunk [0] then [0..5]
    b1 = advance_response(plan, state2, inputs[:1], until_s=dt)
    b2 = advance_response(plan, b1.state, inputs[1:4], until_s=4 * dt)
    b3 = advance_response(plan, b2.state, inputs[4:6], until_s=6 * dt)
    out = np.vstack([b1.values, b2.values, b3.values])
    np.testing.assert_allclose(out, block.values, atol=1e-15)

    # Pure delay applied separately.
    delayed = ResponsePlan(kind="identity", dt=dt, dc_gain=1.0, delay_s=2 * dt)
    st = initialize_response(delayed, 1)
    blk = advance_response(delayed, st, inputs, until_s=6 * dt)
    np.testing.assert_allclose(blk.values[:3, 0], [0.0, 0.0, 1.0], atol=1e-15)
    # Non-integer pure delay rejected (would invent fractional sample behaviour).
    with pytest.raises(ResponseError):
        ResponsePlan(kind="identity", dt=dt, delay_s=1.5 * dt)
    with pytest.raises(ResponseError):
        ResponsePlan(kind="identity", dt=dt, delay_s=-dt)
    with pytest.raises(ResponseError):
        ResponsePlan(kind="single_pole", dt=dt, fc_hz=-1.0)
    with pytest.raises(ResponseError):
        ResponsePlan(kind="fir", dt=dt, fir_coeffs=())


def test_vacuum_neighbor_covariance() -> None:
    dt = 1e-9
    plan = ResponsePlan(kind="fir", dt=dt, fir_coeffs=(0.75, 0.25))
    H = response_matrix(plan, 8)
    cov = readout_covariance(H)
    # Steady-state variance 0.5 * (0.75^2 + 0.25^2) = 0.3125.
    assert abs(cov[4, 4] - 0.3125) < 1e-14
    # Adjacent covariance 0.5 * 0.75 * 0.25 = 0.09375.
    assert abs(cov[4, 5] - 0.09375) < 1e-14
    # Non-adjacent samples uncorrelated beyond support.
    assert abs(cov[4, 6]) < 1e-15
    # Cold-start first output only sees q[0]: variance 0.5 * 0.75^2.
    H1 = response_matrix(plan, 1)
    cov1 = readout_covariance(H1)
    assert abs(cov1[0, 0] - 0.5 * 0.75**2) < 1e-15
    assert cov1[0, 0] != cov[4, 4]
    # Explicit full kernel Gram adds orthogonal vacuum residual exactly once.
    G = H @ H.T + 0.2 * np.eye(8)
    cov2 = readout_covariance(H, full_gram=G)
    np.testing.assert_allclose(cov2, cov + 0.1 * np.eye(8), atol=1e-13)
    # Squeezed/correlated input covariance propagates fully.
    v_in = 0.5 * np.eye(8)
    v_in[0, 0] = 2.0
    v_in[0, 1] = v_in[1, 0] = 0.3
    cov3 = readout_covariance(H, input_cov=v_in)
    np.testing.assert_allclose(cov3, H @ v_in @ H.T, atol=1e-13)
    # Degenerate full Gram (smaller than H Hᵀ) rejected.
    with pytest.raises(ResponseError):
        readout_covariance(H, full_gram=0.5 * (H @ H.T))


def test_signed_tone_gain_phase() -> None:
    dt = 1e-9
    n = 4000
    fc = 50e6  # 20 ns period, 2 samples? dt=1ns => 20 points/period
    f_tone = 20e6
    plan = ResponsePlan(kind="single_pole", dt=dt, fc_hz=fc, dc_gain=1.0)
    a = plan.pole
    assert abs(a - math.exp(-2 * math.pi * fc * dt)) < 1e-15
    t = np.arange(n) * dt
    phi = 0.4
    inputs = np.cos(2 * math.pi * f_tone * t + phi)[:, None]
    state = initialize_response(plan, 1)
    block = advance_response(plan, state, inputs, until_s=n * dt)
    # Use steady-state tail after transient.
    sl = slice(1000, n)
    y = block.values[sl, 0]
    ts = t[sl]
    # Least-squares fit y = A cos(w t) + B sin(w t) on actual timestamps.
    w = 2 * math.pi * f_tone
    design = np.column_stack([np.cos(w * ts), np.sin(w * ts)])
    coef, *_ = np.linalg.lstsq(design, y, rcond=None)
    amp = math.hypot(coef[0], coef[1])
    phase = math.atan2(-coef[1], coef[0])
    expected = plan.frequency_response(f_tone)
    assert abs(amp - abs(expected)) < 1e-6
    # Phase of output relative to the input tone (φ) equals angle(H).
    rel = phase - phi
    assert (
        abs(math.atan2(math.sin(rel - np.angle(expected)), math.cos(rel - np.angle(expected))))
        < 1e-5
    )
    # Signed tone: flipping the input phase by π flips the output phase by π
    # while amplitude is unchanged.
    inputs_neg = -inputs
    state2 = initialize_response(plan, 1)
    block2 = advance_response(plan, state2, inputs_neg, until_s=n * dt)
    np.testing.assert_allclose(block2.values, -block.values, atol=1e-14)

    # Known pure delay adds phase -ω D and unit gain.
    delayed = ResponsePlan(kind="single_pole", dt=dt, fc_hz=fc, delay_s=5 * dt)
    assert (
        abs(
            delayed.frequency_response(f_tone) / plan.frequency_response(f_tone)
            - np.exp(-1j * w * 5 * dt)
        )
        < 1e-12
    )

    # Grid convergence of single-pole step response to continuous analytic.
    plan_ref = ResponsePlan(kind="single_pole", dt=dt / 8, fc_hz=fc)
    dt_coarse = dt
    _ = plan_ref
    # Continuous step y(t) = 1 - exp(-2π fc t); coarse discrete has a small
    # first-step bias that shrinks with finer grid.
    errs = []
    for k in (1, 2, 4, 8):
        d = dt / k
        p = ResponsePlan(kind="single_pole", dt=d, fc_hz=fc)
        m = int(round(40e-9 / d))
        st = initialize_response(p, 1)
        blk = advance_response(p, st, np.ones((m, 1)), until_s=m * d)
        analytic = 1.0 - math.exp(-2 * math.pi * fc * (m - 1) * d)
        errs.append(abs(blk.values[-1, 0] - analytic))
    assert errs[-1] < errs[0]
    assert errs[-1] < 2e-3


def test_receiver_shared_noise() -> None:
    # Two branches of an unbalanced receiver share the LO technical noise;
    # independent electronic noise is added once per branch.
    raw = {
        "beam_splitter": {"T": 0.55},
        "pd_minus": {"responsivity_a_per_w": 1.0, "polarity": 1},
        "pd_plus": {"responsivity_a_per_w": 1.0, "polarity": 1},
        "lo": {"power_w": 1e-3, "wavelength_m": 1.55e-6, "phase": 0.0, "matched": True},
        "electronic": {"transimpedance_ohm": 1000.0},
        "source": "synthetic",
    }
    dec = resolve_receiver(raw, None, ["normalized_quadrature"])
    rmap = linearize_receiver(dec, raw["lo"], SlotWindowBasis(40e-9, 0, width_s=40e-9))
    assert rmap.decision.shared_lo_noise == "lo:shared"
    plan_a = compile_response(
        rmap,
        {"period_s": 1e-9},
        {
            "kind": "fir",
            "fir_coeffs": [0.75, 0.25],
            "unit": "normalized_quadrature",
            "electronic_noise_var": 0.01,
            "shared_noise_id": rmap.decision.shared_lo_noise,
            "shared_noise_var": 0.03,
        },
    )
    plan_b = ResponsePlan(
        kind="fir",
        dt=1e-9,
        fir_coeffs=(0.75, 0.25),
        electronic_noise_var=0.02,
        shared_noise_id="lo:shared",
        shared_noise_var=0.03,
    )
    plan_c = ResponsePlan(
        kind="fir",
        dt=1e-9,
        fir_coeffs=(0.75, 0.25),
        electronic_noise_var=0.02,
        shared_noise_id="lo:other",
        shared_noise_var=0.03,
    )
    n = 4
    cov = joint_noise_covariance([plan_a, plan_b, plan_c], n)
    # Diagonal: electronic + shared once each.
    assert abs(cov[0, 0] - 0.04) < 1e-15
    assert abs(cov[n, n] - 0.05) < 1e-15
    # Same shared id: positive cross covariance at the same sample index.
    assert abs(cov[0, n] - 0.03) < 1e-15
    assert abs(cov[n, 0] - 0.03) < 1e-15
    # Different sample index uncorrelated (memoryless shared sampling).
    assert abs(cov[0, n + 1]) < 1e-15
    # Different shared id: no cross covariance.
    assert abs(cov[0, 2 * n]) < 1e-15
    # Same-source cross block is symmetric.
    np.testing.assert_allclose(cov, cov.T, atol=0.0)
    # Plan validation rejects negative noise.
    with pytest.raises(TdmError):
        ResponsePlan(kind="identity", dt=1e-9, electronic_noise_var=-1.0)
