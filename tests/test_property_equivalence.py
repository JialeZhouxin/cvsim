"""Property-based cross-representation equivalence (hypothesis).

The hand-written suite pins the cases someone thought of. This file asks
hypothesis for the ones nobody thought of, and states the invariants instead of
enumerating inputs:

  P1 unitary chain   — any Gaussian-unitary word keeps the state physical and pure
  P2 gate inverses   — squeeze(−r), phase(−θ), beamsplitter(−θ), displace(−α) undo
  P3 cross-rep       — Bosonic K=1 and Gaussian agree bit-for-bit on V and r̄
  P4 purity          — pure stays 1.0, thermal == 1/(2n̄+1), at any nmode
  P5 Fock vs Gaussian— mean_photon agrees far below truncation leakage

P3/P4 are the ones that found a real bug: the bosonic Wigner kernel normalised
Tr(ρᵢρⱼ) with a single 2π instead of (2π)^m, so every m≥2 purity was off by
(2π)^-(m-1). The pre-existing purity tests were all m=1, where the bug is
invisible. Keep these multi-mode cases.

Run short locally (`--hypothesis-profile=nightly` is the long one):

    pytest tests/test_property_equivalence.py -q
    pytest tests/test_property_equivalence.py -q --hypothesis-profile=nightly
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

import cvsim.bosonic as b
import cvsim.fock as f
import cvsim.gaussian as g

# Profiles (ci / nightly) are registered in tests/conftest.py — hypothesis's
# pytest plugin resolves --hypothesis-profile before this module is imported.

# ---------------------------------------------------------------------------
# strategies — physical ranges, not arbitrary floats
# ---------------------------------------------------------------------------

# Squeezing above r≈1.2 makes the truncated Fock cross-checks leak; the point
# here is exact algebra, not the asymptotic regime.
r_str = st.floats(-1.2, 1.2, allow_nan=False, allow_infinity=False)
theta_str = st.floats(-np.pi, np.pi, allow_nan=False, allow_infinity=False)
alpha_str = st.complex_numbers(
    min_magnitude=0.0,
    max_magnitude=1.2,
    allow_nan=False,
    allow_infinity=False,
)
nbar_str = st.floats(0.0, 2.0, allow_nan=False, allow_infinity=False)
nmode_str = st.integers(1, 4)


@st.composite
def gaussians(draw: st.DrawFn, nmode: int | None = None):
    """A randomly-displaced, randomly-squeezed physical Gaussian state."""
    m = nmode if nmode is not None else draw(nmode_str)
    st0 = g.GaussianState.vacuum(m)
    for _ in range(draw(st.integers(0, 4))):
        k = draw(st.integers(0, 4))
        mode = draw(st.integers(0, m - 1))
        if k == 0:
            st0 = g.squeeze(st0, draw(r_str), mode=mode)
        elif k == 1:
            st0 = g.phase(st0, draw(theta_str), mode=mode)
        elif k == 2:
            st0 = g.displace(st0, draw(alpha_str), mode=mode)
        elif k == 3 and m >= 2:
            other = draw(st.integers(0, m - 1))
            if other != mode:
                st0 = g.beamsplitter(
                    st0, mode, other, theta=draw(theta_str), phi=draw(theta_str)
                )
        else:
            st0 = g.squeeze(st0, draw(r_str) / 2.0, mode=mode)
    return st0


# ---------------------------------------------------------------------------
# P1 — unitary chains stay physical and pure
# ---------------------------------------------------------------------------


@given(gs=gaussians())
def test_p1_unitary_chain_stays_physical_and_pure(gs):
    assert gs.is_physical(atol=1e-8), "unitary evolution left the physical cone"
    assert g.purity(gs) == pytest.approx(1.0, abs=1e-8)


# ---------------------------------------------------------------------------
# P2 — every gate's inverse is its own negation
# ---------------------------------------------------------------------------


@given(r=r_str, m=nmode_str)
def test_p2_squeeze_inverse(r, m):
    vac = g.GaussianState.vacuum(m)
    back = g.squeeze(g.squeeze(vac, r, mode=m - 1), -r, mode=m - 1)
    np.testing.assert_allclose(back.V, vac.V, atol=1e-12)
    np.testing.assert_allclose(back.rbar, vac.rbar, atol=1e-12)


@given(theta=theta_str, m=nmode_str)
def test_p2_phase_inverse(theta, m):
    vac = g.GaussianState.vacuum(m)
    back = g.phase(g.phase(vac, theta, mode=0), -theta, mode=0)
    np.testing.assert_allclose(back.V, vac.V, atol=1e-12)


@given(alpha=alpha_str, m=nmode_str)
def test_p2_displace_inverse(alpha, m):
    vac = g.GaussianState.vacuum(m)
    back = g.displace(g.displace(vac, alpha, mode=0), -alpha, mode=0)
    np.testing.assert_allclose(back.rbar, vac.rbar, atol=1e-12)
    np.testing.assert_allclose(back.V, vac.V, atol=1e-12)


@given(theta=theta_str, phi=theta_str)
def test_p2_beamsplitter_inverse(theta, phi):
    vac = g.GaussianState.vacuum(2)
    b1 = g.beamsplitter(vac, 0, 1, theta=theta, phi=phi)
    back = g.beamsplitter(b1, 0, 1, theta=-theta, phi=phi)
    # Same φ, negated θ: the φ phases cancel only in this pairing, which is the
    # convention-documented inverse (S(θ,φ)† = S(−θ,φ)).
    np.testing.assert_allclose(back.V, vac.V, atol=1e-10)


# ---------------------------------------------------------------------------
# P3 — Bosonic K=1 reproduces the Gaussian package exactly
# ---------------------------------------------------------------------------


@given(gs=gaussians())
def test_p3_bosonic_k1_matches_gaussian_gates(gs):
    bs = b.BosonicState.from_gaussian(gs)
    assert bs.n_components == 1
    c = bs.components[0]
    np.testing.assert_allclose(c.V, gs.V, atol=1e-12)
    np.testing.assert_allclose(c.rbar, gs.rbar, atol=1e-12)
    assert abs(c.w - 1.0) < 1e-12


@given(gs=gaussians(), r=r_str, theta=theta_str)
def test_p3_bosonic_k1_squeeze_phase_match(gs, r, theta):
    bs = b.BosonicState.from_gaussian(gs)
    m = gs.nmode
    mode = m - 1
    np.testing.assert_allclose(
        b.squeeze(bs, r, mode=mode).components[0].V,
        g.squeeze(gs, r, mode=mode).V,
        atol=1e-12,
    )
    np.testing.assert_allclose(
        b.phase(bs, theta, mode=0).components[0].V,
        g.phase(gs, theta, mode=0).V,
        atol=1e-12,
    )


# ---------------------------------------------------------------------------
# P4 — purity normalisation at every nmode  (the bug these found)
# ---------------------------------------------------------------------------


@given(m=nmode_str)
def test_p4_vacuum_purity_is_one_any_nmode(m):
    """V = I/2 at any m is pure. Regression: m≥2 gave (2π)^-(m-1)."""
    bs = b.BosonicState.from_gaussian(g.GaussianState.vacuum(m))
    assert b.purity(bs) == pytest.approx(1.0, abs=1e-10)


@given(gs=gaussians())
def test_p4_pure_state_purity_matches_gaussian(gs):
    """K=1 is pure by construction, so the two packages must agree."""
    assert b.purity(b.BosonicState.from_gaussian(gs)) == pytest.approx(
        g.purity(gs), abs=1e-10
    )


@given(nbar=nbar_str, m=nmode_str)
def test_p4_thermal_purity_analytic(nbar, m):
    """Thermal on one mode of m: Tr(ρ²) = 1/(2n̄+1), independent of m."""
    gs = g.GaussianState.thermal(nbar, nmode=m, mode=0)
    assert b.purity(b.BosonicState.from_gaussian(gs)) == pytest.approx(
        1.0 / (2.0 * nbar + 1.0), abs=1e-10
    )


@given(gs=gaussians())
def test_p4_self_fidelity_is_purity(gs):
    """Tr(ρ_a ρ_a) == Tr(ρ_a²) for one and the same state."""
    bs = b.BosonicState.from_gaussian(gs)
    assert b.pure_fidelity(bs, bs) == pytest.approx(b.purity(bs), abs=1e-10)


# ---------------------------------------------------------------------------
# P5 — Fock agrees with Gaussian in the small-leakage regime
# ---------------------------------------------------------------------------


@given(r=st.floats(-0.6, 0.6, allow_nan=False))
def test_p5_fock_squeezed_mean_photon_matches_gaussian(r):
    """FockState.squeezed and gaussian.squeeze are the same state: 〈n〉 = sinh²r.

    Cutoff 40 keeps truncation leakage at ≲1e-10 out to |r|=0.6 (measured: 9e-11
    at r=0.6, vs 4e-8 at cutoff 30 — the Fock cutoff, not the physics, sets the
    floor here).
    """
    cutoff = 40
    fs = f.FockState.squeezed(cutoff, r)
    gs = g.squeeze(g.GaussianState.vacuum(1), r)
    assert f.mean_photon(fs) == pytest.approx(np.sinh(r) ** 2, abs=1e-8)
    assert f.mean_photon(fs) == pytest.approx(g.mean_photon(gs), abs=1e-8)
