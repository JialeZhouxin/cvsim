"""G1 conditional Homodyne."""

from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.gaussian import (
    GaussianState,
    displace,
    homodyne_condition,
    homodyne_mean,
    homodyne_var,
    loss,
    two_mode_squeeze,
)


def test_vac_condition_phi0():
    st = GaussianState.vacuum(1)
    out = 0.3
    st2 = homodyne_condition(st, 0, 0.0, out)
    assert abs(st2.V[0, 0]) < 1e-12
    assert abs(st2.V[1, 1] - 0.5) < 1e-12
    assert abs(st2.rbar[0] - out) < 1e-12


def test_displace_pins_mean():
    alpha = 0.6 + 0.1j
    st = displace(GaussianState.vacuum(1), alpha)
    phi = 0.4
    outcome = 1.2
    st2 = homodyne_condition(st, 0, phi, outcome)
    assert abs(homodyne_mean(st2, 0, phi) - outcome) < 1e-10
    assert abs(homodyne_var(st2, 0, phi)) < 1e-10


def test_tms_steering():
    r = 0.7
    st = two_mode_squeeze(GaussianState.vacuum(2), r, 0, 1)
    var1_before = homodyne_var(st, 1, 0.0)
    st2 = homodyne_condition(st, 0, 0.0, 0.0)
    var1_after = homodyne_var(st2, 1, 0.0)
    # EPR: measuring x0 shrinks x1 variance
    assert var1_after < var1_before - 1e-6


def test_var_matches_edge_api():
    st = displace(GaussianState.vacuum(1), 0.2)
    assert abs(homodyne_var(st, 0, 0.3) - (0.5)) < 1e-12


# --- P0/V08a T6: independent analytic reference for the TMSV + loss case -----
#
# Architecture §9.1 "已复核的含噪对照". Every expectation below is derived from
# the r = 0.6 two-mode squeeze definition, NOT read back out of the function
# under test: with S₂ on (x_A, x_B, p_A, p_B) the vacuum input gives
#   v = Var(x_A) = Var(x_B) = cosh(2r)/2,  c = Cov(x_A, x_B) = +sinh(2r)/2.
# Vacuum loss with power transmissivity η on the *probed* mode A turns that into
#   s = η·v + (1−η)/2   (measured variance)   d = √η·c   (covariance to B),
# and ideal conditioning on the readout y gives
#   mean(x_B|y) = d·y/s,   Var(x_B|y) = v − d²/s,   so Var + LawTerm = v.

R_TMSV = 0.6
V_REF = math.cosh(2 * R_TMSV) / 2  # 0.9053277836621874
C_REF = math.sinh(2 * R_TMSV) / 2  # +0.7547306777…, positive sign


def _tmsv():
    """TMSV(r=0.6) on modes (0, 1); mode 0 is the probed one."""
    return two_mode_squeeze(GaussianState.vacuum(2), R_TMSV, 0, 1)


def _sd(eta: float) -> tuple[float, float]:
    """Analytic (s, d) after loss on the probed mode."""
    return eta * V_REF + (1.0 - eta) / 2.0, math.sqrt(eta) * C_REF


def test_tmsv_independent_moments_matches_state():
    """The derivation's v and c are the *state's* actual moments (precondition)."""
    st = _tmsv()
    assert st.V[0, 0] == pytest.approx(V_REF, abs=1e-15, rel=0)
    assert st.V[1, 1] == pytest.approx(V_REF, abs=1e-15, rel=0)
    # NOTE the sign: this project's convention gives Cov(x_A, x_B) = +c.
    assert st.V[0, 1] == pytest.approx(C_REF, abs=1e-15, rel=0)
    assert st.V[0, 1] > 0
    # After loss only the probed mode changes: variance s, covariance d.
    for eta in (1.0, 0.5, 1e-9):
        s, d = _sd(eta)
        st_eta = loss(st, T=eta, mode=0)
        assert st_eta.V[0, 0] == pytest.approx(s, abs=1e-14, rel=0)
        assert st_eta.V[0, 1] == pytest.approx(d, abs=1e-14, rel=0)
        assert st_eta.V[1, 1] == pytest.approx(V_REF, abs=1e-14, rel=0)


@pytest.mark.parametrize("eta", [1.0, 0.5, 1e-9, 0.0])
def test_tmsv_conditional_moments_by_efficiency(eta):
    """Conditional mean/variance per efficiency, against the closed form.

    The ``homodyne_condition`` return still contains the probed mode (its
    covariance is singular along u), so mode B is read at index 1.
    """
    s, d = _sd(eta)
    var_b_y = V_REF - d * d / s  # s > 0 also at η = 0 (s = 1/2)
    st_eta = loss(_tmsv(), T=eta, mode=0)
    for y in (0.0, 0.4, -0.4):
        cond = homodyne_condition(st_eta, 0, 0.0, y)
        mean_ref = d * y / s
        assert cond.rbar[1] == pytest.approx(mean_ref, abs=1e-14, rel=0)
        assert cond.V[1, 1] == pytest.approx(var_b_y, abs=1e-14, rel=0)
        # The variance is outcome-independent; only the mean's sign follows y
        # (and at η = 0 the readout carries no information at all: mean ≡ 0).
        if y != 0.0 and d > 0.0:
            assert np.sign(cond.rbar[1]) == np.sign(y)

    # Reference values from the P0 plan (independently rounded there).
    expected = {
        1.0: 0.2761430771391024,
        0.5: 0.5000000000000000,
        1e-9: 0.9053277825229504,
        0.0: V_REF,
    }[eta]
    assert var_b_y == pytest.approx(expected, abs=1e-12, rel=0)


@pytest.mark.parametrize("eta", [1.0, 0.5, 1e-9, 0.0])
def test_tmsv_law_of_total_variance(eta):
    """``V_{B|y} + d²/s = v`` and the two-point average of the conditional mean.

    ``E[Var(B|y)] + Var(E[B|y]) = v`` is checked *deterministically*: y takes
    ±√s with weight ½, which integrates the conditional mean's second moment
    exactly (no sampling error), and ``Var(E[B|y]) = (d/s)²·s = d²/s``.
    """
    s, d = _sd(eta)
    st_eta = loss(_tmsv(), T=eta, mode=0)

    # 1) algebraic identity on one outcome
    cond0 = homodyne_condition(st_eta, 0, 0.0, 0.0)
    law_term = d * d / s
    assert cond0.V[1, 1] + law_term == pytest.approx(V_REF, abs=1e-14, rel=0)

    # 2) two-point integration of the conditional mean
    sq = math.sqrt(s)
    means = []
    for y in (sq, -sq):
        means.append(homodyne_condition(st_eta, 0, 0.0, y).rbar[1])
    assert np.mean(means) == pytest.approx(0.0, abs=1e-14, rel=0)  # symmetric
    assert np.var(means) == pytest.approx(law_term, abs=1e-14, rel=0)
    assert cond0.V[1, 1] + float(np.var(means)) == pytest.approx(V_REF, abs=1e-14, rel=0)

    # 3) the no-information limit: at low efficiency the conditional variance
    #    returns to the marginal v, so nobody may call it "ideal" there.
    if eta < 1e-6:
        assert cond0.V[1, 1] == pytest.approx(V_REF, abs=1e-6, rel=0)


@pytest.mark.parametrize("eta", [1.0, 0.5, 1e-9])
def test_tmsv_input_reference_plane_agrees_with_loss_model(eta):
    """The same numbers from the input-referenced form ``R = (1−η)/(2η)``.

    Read the outcome referred back to the input plane (``y/√η``, ``H = 1``,
    ``V_q = v``, ``R = (1−η)/(2η)``): ``S = v + R``, ``D = c``. The two
    parameterisations must agree exactly; adding the loss *and* this R would
    double-count it (§9.1, "两种实现只取一种").
    """
    s, d = _sd(eta)
    R = (1.0 - eta) / (2.0 * eta)
    S = V_REF + R
    for y in (0.0, 0.4, -0.4):
        y_in = y / math.sqrt(eta)
        assert d * y / s == pytest.approx(C_REF / S * y_in, abs=1e-14, rel=0)
        assert V_REF - d * d / s == pytest.approx(V_REF - C_REF**2 / S, abs=1e-14, rel=0)
