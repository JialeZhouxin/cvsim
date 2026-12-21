"""P6 V15: cross-representation conversion and workflow acceptance tests.

The root-level ``cvsim.cross_rep`` layer bridges Gaussian, Fock and Bosonic
states without changing any representation package's public API or the
existing one-way ``cvsim.bridge`` contract.  Every non-exact conversion has
to be explicit: truncated Fock conversions report their tail, multi-component
Bosonic states refuse silent Gaussian projection, and unsupported directions
are rejected with stable error codes.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.bosonic.cat import even_cat
from cvsim.bosonic.measure import homodyne_mean as bosonic_homodyne_mean
from cvsim.bosonic.measure import homodyne_var as bosonic_homodyne_var
from cvsim.bosonic.measure import pnr_probs as bosonic_pnr_probs
from cvsim.bosonic.state import BosonicState, Component
from cvsim.bridge import bosonic_to_fock as bridge_bosonic_to_fock
from cvsim.conventions import vacuum_cov
from cvsim.cross_rep import (
    EVIDENCE_EXACT,
    EVIDENCE_MOMENT_PROJECTION,
    EVIDENCE_TRUNCATED,
    CrossRepresentationError,
    GateOp,
    TruncationPolicy,
    apply_cross_rep_gate,
    bosonic_to_fock,
    bosonic_to_gaussian,
    comparable_moments,
    convert_state,
    fock_to_gaussian,
    gaussian_to_bosonic,
    gaussian_to_fock,
    measurement_distribution,
    permute_modes,
    run_cross_representation_program,
)
from cvsim.fock.density import FockDensity
from cvsim.fock.observables import homodyne_mean as fock_homodyne_mean
from cvsim.fock.observables import homodyne_var as fock_homodyne_var
from cvsim.fock.observables import pnrd_probs
from cvsim.fock.state import FockState
from cvsim.gaussian.observables import homodyne_mean as gaussian_homodyne_mean
from cvsim.gaussian.observables import homodyne_var as gaussian_homodyne_var
from cvsim.gaussian.state import GaussianState


def _two_mode_gaussian() -> GaussianState:
    state = GaussianState.coherent(0.35 - 0.2j, nmode=2, mode=0)
    return bosonic_gaussian_displace(state, -0.15 + 0.4j, mode=1)


def bosonic_gaussian_displace(
    state: GaussianState, alpha: complex, mode: int = 0
) -> GaussianState:
    from cvsim.gaussian.gates import displace

    return displace(state, alpha, mode)


def _fock_coherent_1mode(alpha: complex, cutoff: int) -> FockState:
    return FockState.coherent(cutoff, alpha)


def _fock_coherent_2mode(a0: complex, a1: complex, cutoff: int) -> FockState:
    c0 = FockState.coherent(cutoff, a0).amps
    c1 = FockState.coherent(cutoff, a1).amps
    return FockState(amps=np.outer(c0, c1))


def _expect_error(code: str, fn, *args, **kwargs) -> CrossRepresentationError:
    with pytest.raises(CrossRepresentationError) as info:
        fn(*args, **kwargs)
    assert info.value.code == code, (info.value.code, str(info.value))
    return info.value


# -- conversion directions and mode ordering --------------------------------


def test_gaussian_bosonic_roundtrip_is_exact_and_preserves_mode_order() -> None:
    state = _two_mode_gaussian()
    to_bosonic = gaussian_to_bosonic(state)
    assert isinstance(to_bosonic.state, BosonicState)
    assert to_bosonic.report.direction == "gaussian->bosonic"
    assert to_bosonic.report.evidence == EVIDENCE_EXACT
    assert to_bosonic.report.information_loss is None
    assert to_bosonic.report.mode_order == (0, 1)
    assert to_bosonic.report.truncation_tail is None

    roundtrip = bosonic_to_gaussian(to_bosonic.state)
    assert isinstance(roundtrip.state, GaussianState)
    assert roundtrip.report.direction == "bosonic->gaussian"
    assert roundtrip.report.evidence == EVIDENCE_EXACT
    assert np.allclose(roundtrip.state.V, state.V, atol=1e-14)
    assert np.allclose(roundtrip.state.rbar, state.rbar, atol=1e-14)

    reordered = gaussian_to_bosonic(state, mode_order=(1, 0))
    assert reordered.report.mode_order == (1, 0)
    assert isinstance(reordered.state, BosonicState)
    assert len(reordered.state.components) == 1
    back = bosonic_to_gaussian(reordered.state)
    # new mode 0 is old mode 1; new mode 1 is old mode 0
    perm = [1, 0, 3, 2]
    assert np.allclose(back.state.rbar, state.rbar[perm], atol=1e-14)
    assert np.allclose(back.state.V, state.V[np.ix_(perm, perm)], atol=1e-14)
    # a second permutation inverts the first
    twice = permute_modes(back.state, "gaussian", (1, 0))
    assert np.allclose(twice.rbar, state.rbar, atol=1e-14)
    assert np.allclose(twice.V, state.V, atol=1e-14)


def test_bosonic_to_gaussian_refuses_silent_multi_component_projection() -> None:
    cat = even_cat(0.6)
    err = _expect_error("multi_component_not_gaussian", bosonic_to_gaussian, cat)
    assert "moment" in str(err).lower()

    # Explicit moment projection is allowed for real-weight mixtures and is
    # labelled as lossy.
    a = 0.4
    r_plus = np.array([np.sqrt(2.0) * a, 0.0, 0.0, 0.0], dtype=complex)
    r_minus = np.array([-np.sqrt(2.0) * a, 0.0, 0.0, 0.0], dtype=complex)
    mixture = BosonicState(
        components=[
            Component(V=vacuum_cov(2), rbar=r_plus, w=0.5),
            Component(V=vacuum_cov(2), rbar=r_minus, w=0.5),
        ]
    )
    projected = bosonic_to_gaussian(mixture, allow_moment_projection=True)
    assert projected.report.evidence == EVIDENCE_MOMENT_PROJECTION
    assert projected.report.information_loss == "non_gaussian_mixture"
    gs = projected.state
    assert isinstance(gs, GaussianState)
    assert np.allclose(gs.rbar, 0.0, atol=1e-12)
    assert gs.V[0, 0] == pytest.approx(0.5 + 2.0 * a * a, abs=1e-12)
    assert gs.V[2, 2] == pytest.approx(0.5, abs=1e-12)
    # projected moments match the bosonic edge moments of the mixture
    assert gaussian_homodyne_mean(gs, 0, 0.0) == pytest.approx(
        bosonic_homodyne_mean(mixture, 0, 0.0), abs=1e-12
    )
    assert gaussian_homodyne_var(gs, 0, 0.0) == pytest.approx(
        bosonic_homodyne_var(mixture, 0, 0.0), abs=1e-12
    )

    # A single component with a complex centre is not a valid real Gaussian
    # mean; it is refused even when projection is requested.
    weird = BosonicState(
        components=[
            Component(
                V=vacuum_cov(1),
                rbar=np.array([0.2, 0.3j], dtype=complex),
                w=1.0 + 0.0j,
            )
        ]
    )
    _expect_error(
        "complex_mean_not_gaussian", bosonic_to_gaussian, weird, allow_moment_projection=True
    )


def test_gaussian_to_fock_truncation_report_and_convergence() -> None:
    alpha = 0.6 - 0.2j
    state = GaussianState.coherent(alpha)
    tails: list[float] = []
    for cutoff in (6, 10, 16):
        conv = gaussian_to_fock(
            state,
            cutoff=cutoff,
            policy=TruncationPolicy(warn_tail=1e-18, fail_tail=1.0),
        )
        report = conv.report
        assert report.direction == "gaussian->fock"
        assert report.source == "gaussian" and report.target == "fock"
        assert report.evidence == EVIDENCE_TRUNCATED
        assert report.information_loss == "fock_truncation"
        assert report.cutoff == cutoff
        assert report.renormalized is False
        assert isinstance(conv.state, FockDensity)
        trace = float(np.trace(conv.state.rho).real)
        assert report.truncation_tail == pytest.approx(max(0.0, 1.0 - trace), abs=1e-12)
        assert report.truncation_tail > 0.0
        assert report.truncation_tail > 1e-17
        assert "truncation_tail_above_warning" in report.warnings
        tails.append(report.truncation_tail)

        # Exact kernel elements: diagonal is the analytic Poisson truncated
        # density without renormalisation.
        n = np.arange(cutoff)
        poisson = np.exp(-abs(alpha) ** 2) * abs(alpha) ** (2 * n) / np.array(
            [float(math.factorial(int(k))) for k in n]
        )
        diag = np.real(np.diag(conv.state.rho))
        assert np.allclose(diag, poisson, atol=1e-10)

    assert tails[0] > tails[1] > tails[2]
    assert tails[2] < 1e-8

    # Default policy refuses a grossly under-sized cutoff.
    _expect_error(
        "truncation_budget_exceeded",
        gaussian_to_fock,
        GaussianState.coherent(1.5),
        cutoff=2,
    )
    # A relaxed policy accepts the same conversion but still reports the tail.
    relaxed = gaussian_to_fock(
        GaussianState.coherent(1.5),
        cutoff=2,
        policy=TruncationPolicy(warn_tail=1e-6, fail_tail=1.0),
    )
    assert relaxed.report.truncation_tail > 1e-3
    assert "truncation_tail_above_warning" in relaxed.report.warnings


def test_gaussian_to_fock_mode_order_swaps_two_mode_product() -> None:
    a0, a1 = 0.45, -0.3 + 0.2j
    state = GaussianState.coherent(a0, nmode=2, mode=0)
    state = bosonic_gaussian_displace(state, a1, mode=1)
    cutoff = 12
    normal = gaussian_to_fock(
        state,
        cutoff=cutoff,
        policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1.0),
    )
    swapped = gaussian_to_fock(
        state,
        cutoff=cutoff,
        mode_order=(1, 0),
        policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1.0),
    )
    assert swapped.report.mode_order == (1, 0)
    p_norm = np.real(np.diag(normal.state.rho)).reshape(cutoff, cutoff)
    p_swap = np.real(np.diag(swapped.state.rho)).reshape(cutoff, cutoff)
    assert np.allclose(p_swap, p_norm.T, atol=1e-10)
    # marginal of mode 0 after swap equals the original mode-1 marginal
    assert np.allclose(p_swap.sum(axis=1), p_norm.sum(axis=0), atol=1e-10)
    _expect_error(
        "invalid_mode_order",
        gaussian_to_fock,
        state,
        cutoff=cutoff,
        mode_order=(0, 0),
    )


def test_fock_to_gaussian_requires_lossy_opt_in_and_matches_moments() -> None:
    vacuum = FockState.vacuum(8)
    _expect_error(
        "non_gaussian_projection_requires_opt_in",
        fock_to_gaussian,
        vacuum,
    )
    converted = fock_to_gaussian(vacuum, allow_lossy=True)
    assert converted.report.direction == "fock->gaussian"
    assert converted.report.evidence == EVIDENCE_MOMENT_PROJECTION
    assert converted.report.information_loss == "non_gaussian_moments"
    assert converted.report.truncation_tail == pytest.approx(0.0, abs=1e-12)
    assert isinstance(converted.state, GaussianState)
    assert np.allclose(converted.state.V, vacuum_cov(1), atol=1e-12)
    assert np.allclose(converted.state.rbar, 0.0, atol=1e-12)

    alpha = 0.5 + 0.2j
    coherent = FockState.coherent(20, alpha)
    conv = fock_to_gaussian(coherent, allow_lossy=True)
    gold = GaussianState.coherent(alpha)
    assert np.allclose(conv.state.rbar, gold.rbar, atol=1e-9)
    assert np.allclose(conv.state.V, gold.V, atol=1e-9)
    assert conv.state.is_physical()

    # Fock's squeeze phi is the amplitude phase (2x the Gaussian covariance
    # angle), so Fock phi=0.4 corresponds to Gaussian phi=0.2.
    squeezed = FockState.squeezed(30, 0.3, 0.4)
    conv_sq = fock_to_gaussian(squeezed, allow_lossy=True)
    gold_sq = GaussianState.squeezed(0.3, 0.2)
    assert np.allclose(conv_sq.state.V, gold_sq.V, atol=1e-8)
    assert np.allclose(conv_sq.state.rbar, 0.0, atol=1e-12)

    thermal = FockDensity.thermal(40, 0.4)
    conv_th = fock_to_gaussian(thermal, allow_lossy=True)
    assert conv_th.report.truncation_tail == pytest.approx(thermal.tail, abs=1e-12)
    assert np.allclose(conv_th.state.V, np.diag([0.9, 0.9]), atol=1e-9)

    # Mode ordering applies to Fock states as well.
    a0, a1 = 0.3, -0.2 + 0.1j
    fock2 = _fock_coherent_2mode(a0, a1, 16)
    ordered = fock_to_gaussian(fock2, mode_order=(1, 0), allow_lossy=True)
    # after the permutation new mode 0 is old mode 1 (a1), new mode 1 is a0
    gold_ordered = GaussianState.coherent(a1, nmode=2, mode=0)
    gold_ordered = bosonic_gaussian_displace(gold_ordered, a0, mode=1)
    assert np.allclose(ordered.state.rbar, gold_ordered.rbar, atol=1e-8)
    assert ordered.report.mode_order == (1, 0)


def test_fock_to_gaussian_rejects_nonphysical_moments_and_bad_cutoff() -> None:
    bad = FockDensity(
        rho=np.diag(np.array([1.5 + 0j, -0.5 + 0j, 0.0 + 0j])), nmode=1
    )
    _expect_error("nonphysical_moments", fock_to_gaussian, bad, allow_lossy=True)
    _expect_error(
        "truncation_budget_exceeded",
        fock_to_gaussian,
        FockState.squeezed(2, 1.2),
        allow_lossy=True,
    )
    _expect_error("invalid_cutoff", gaussian_to_fock, GaussianState.vacuum(), cutoff=0)
    _expect_error("invalid_cutoff", gaussian_to_fock, GaussianState.vacuum(), cutoff=True)


# -- comparable moments and measurement distributions ------------------------


def test_comparable_moments_agree_across_gaussian_bosonic_fock() -> None:
    alpha = 0.4 + 0.2j
    r, phi = 0.25, 0.3
    state = GaussianState.displaced_squeezed(alpha, r, phi)
    bosonic = gaussian_to_bosonic(state).state
    cutoff = 30
    fock = gaussian_to_fock(
        state,
        cutoff=cutoff,
        policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1e-6),
    )
    assert fock.report.truncation_tail < 1e-9

    m_g = comparable_moments(state, "gaussian")
    m_b = comparable_moments(bosonic, "bosonic")
    m_f = comparable_moments(fock.state, "fock")
    for m in (m_g, m_b, m_f):
        assert m.nmode == 1
        assert m.rbar.shape == (2,)
        assert m.covariance.shape == (2, 2)
        assert m.covariance[0, 1] == pytest.approx(m.covariance[1, 0], abs=1e-12)
    assert np.allclose(m_b.rbar, m_g.rbar, atol=1e-12)
    assert np.allclose(m_b.covariance, m_g.covariance, atol=1e-12)
    assert m_b.mean_photon == pytest.approx(m_g.mean_photon, abs=1e-12)
    assert np.allclose(m_f.rbar, m_g.rbar, atol=1e-7)
    assert np.allclose(m_f.covariance, m_g.covariance, atol=1e-7)
    assert m_f.mean_photon == pytest.approx(m_g.mean_photon, abs=1e-7)
    assert m_f.truncation_tail == pytest.approx(fock.report.truncation_tail, abs=1e-12)
    assert m_f.trace == pytest.approx(1.0, abs=1e-12)
    assert m_g.truncation_tail is None and m_b.truncation_tail is None

    # Two-mode Gaussian and Bosonic moments match exactly.
    state2 = _two_mode_gaussian()
    b2 = gaussian_to_bosonic(state2).state
    mg2 = comparable_moments(state2, "gaussian")
    mb2 = comparable_moments(b2, "bosonic")
    assert mg2.nmode == 2
    assert np.allclose(mb2.rbar, mg2.rbar, atol=1e-12)
    assert np.allclose(mb2.covariance, mg2.covariance, atol=1e-12)
    assert mb2.mean_photon == pytest.approx(mg2.mean_photon, abs=1e-12)


def test_measurement_distributions_match_across_representations() -> None:
    alpha = 0.5 - 0.25j
    cutoff = 16
    state_g = GaussianState.displaced_squeezed(alpha, 0.2, 0.1)
    state_b = gaussian_to_bosonic(state_g).state
    state_f = gaussian_to_fock(
        state_g,
        cutoff=cutoff,
        policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1e-6),
    ).state

    # PNR: Gaussian (bridged), Bosonic contour and Fock diagonal agree.
    p_g = measurement_distribution(
        state_g, "gaussian", kind="pnr", mode=0, cutoff=cutoff
    )
    p_b = measurement_distribution(
        state_b, "bosonic", kind="pnr", mode=0, cutoff=cutoff
    )
    p_f = measurement_distribution(
        state_f, "fock", kind="pnr", mode=0, cutoff=cutoff
    )
    for dist in (p_g, p_b, p_f):
        assert dist.kind == "pnr"
        assert dist.probabilities is not None
        assert dist.probabilities.shape == (cutoff,)
        assert dist.probabilities.min() >= -1e-12
    assert np.allclose(p_g.probabilities, p_b.probabilities, atol=1e-8)
    assert np.allclose(p_g.probabilities, p_f.probabilities, atol=1e-9)
    assert p_g.mean == pytest.approx(p_b.mean, abs=1e-7)
    assert p_f.mean == pytest.approx(p_g.mean, abs=1e-8)
    assert p_f.variance == pytest.approx(p_g.variance, abs=1e-7)
    assert p_g.truncation_tail is not None and p_g.truncation_tail < 1e-9
    gold_poisson = bosonic_pnr_probs(state_b, mode=0, cutoff=cutoff)
    assert np.allclose(p_b.probabilities, gold_poisson, atol=1e-10)

    # Homodyne: means and variances agree at two angles.
    for phi in (0.0, 0.7):
        h_g = measurement_distribution(
            state_g, "gaussian", kind="homodyne", mode=0, phi=phi
        )
        h_b = measurement_distribution(
            state_b, "bosonic", kind="homodyne", mode=0, phi=phi
        )
        h_f = measurement_distribution(
            state_f, "fock", kind="homodyne", mode=0, phi=phi
        )
        assert h_g.probabilities is None
        assert h_g.mean == pytest.approx(
            gaussian_homodyne_mean(state_g, 0, phi), abs=1e-12
        )
        assert h_g.variance == pytest.approx(
            gaussian_homodyne_var(state_g, 0, phi), abs=1e-12
        )
        assert h_b.mean == pytest.approx(h_g.mean, abs=1e-12)
        assert h_b.variance == pytest.approx(h_g.variance, abs=1e-12)
        assert h_f.mean == pytest.approx(h_g.mean, abs=1e-6)
        assert h_f.variance == pytest.approx(h_g.variance, abs=1e-6)
        assert fock_homodyne_mean(state_f, 0, phi) == pytest.approx(h_f.mean, abs=1e-8)
        assert fock_homodyne_var(state_f, 0, phi) == pytest.approx(h_f.variance, abs=1e-8)

    # Two-mode Gaussian/Bosonic marginal on mode 1 matches.
    state2 = _two_mode_gaussian()
    b2 = gaussian_to_bosonic(state2).state
    p2_g = measurement_distribution(state2, "gaussian", kind="pnr", mode=1, cutoff=12)
    p2_b = measurement_distribution(b2, "bosonic", kind="pnr", mode=1, cutoff=12)
    assert np.allclose(p2_g.probabilities, p2_b.probabilities, atol=1e-8)
    h2_g = measurement_distribution(state2, "gaussian", kind="homodyne", mode=1, phi=0.2)
    h2_b = measurement_distribution(b2, "bosonic", kind="homodyne", mode=1, phi=0.2)
    assert h2_g.mean == pytest.approx(h2_b.mean, abs=1e-12)
    assert h2_g.variance == pytest.approx(h2_b.variance, abs=1e-12)


# -- dispatch, rejection and workflow modes ---------------------------------


def test_convert_state_dispatch_and_explicit_refusals() -> None:
    state = GaussianState.vacuum()
    res = convert_state(state, "gaussian", "bosonic")
    assert isinstance(res.state, BosonicState)
    assert res.report.direction == "gaussian->bosonic"

    _expect_error("unsupported_conversion", convert_state, state, "fock", "bosonic")
    _expect_error("unknown_representation", convert_state, state, "gaussian", "matrix")
    _expect_error("unknown_representation", convert_state, state, "matrix", "fock")
    _expect_error("type_mismatch", gaussian_to_bosonic, FockState.vacuum(4))
    _expect_error("type_mismatch", fock_to_gaussian, GaussianState.vacuum(), allow_lossy=True)
    _expect_error("type_mismatch", bosonic_to_fock, FockState.vacuum(4), cutoff=4)

    # Mode count limits are explicit rather than silently truncated.
    g3 = GaussianState.vacuum(3)
    _expect_error("unsupported_mode_count", gaussian_to_fock, g3, cutoff=4)
    _expect_error("unsupported_mode_count", bosonic_to_fock, BosonicState.vacuum(3), cutoff=4)
    _expect_error(
        "unsupported_mode_count",
        fock_to_gaussian,
        FockState.vacuum(4, nmode=3),
        allow_lossy=True,
    )
    # Bridge error is wrapped with a stable code rather than leaking raw text.
    _expect_error(
        "unsupported_mode_count",
        bosonic_to_fock,
        BosonicState.vacuum(3),
        cutoff=4,
    )
    _expect_error("invalid_mode_order", gaussian_to_bosonic, g3, mode_order=(0, 1, 1))
    _expect_error(
        "invalid_mode_order",
        bosonic_to_gaussian,
        BosonicState.vacuum(2),
        mode_order=(0,),
    )
    _expect_error(
        "unsupported_measurement",
        measurement_distribution,
        FockState.vacuum(4),
        "fock",
        kind="mystery",
    )


def test_apply_gate_and_program_workflows_across_representations() -> None:
    gates = [
        GateOp("displace", {"alpha": 0.4 + 0.1j, "mode": 0}),
        GateOp("squeeze", {"r": 0.2, "mode": 0, "phi": 0.2}),
        GateOp("phase", {"theta": 0.3, "mode": 0}),
        GateOp("loss", {"T": 0.85}),
    ]

    # Each representation runs the same gate chain in its own native mode.
    g_states = []
    b_states = []
    f_states = []
    for source in ("gaussian", "bosonic", "fock"):
        start: object
        if source == "gaussian":
            start = GaussianState.vacuum()
        elif source == "bosonic":
            start = BosonicState.vacuum()
        else:
            start = FockState.vacuum(32)
        s = start
        for gate in gates:
            s = apply_cross_rep_gate(s, source, gate)
        if source == "gaussian":
            g_states.append(s)
        elif source == "bosonic":
            b_states.append(s)
        else:
            f_states.append(s)

    mg = comparable_moments(g_states[0], "gaussian")
    mb = comparable_moments(b_states[0], "bosonic")
    mf = comparable_moments(f_states[0], "fock")
    assert np.allclose(mb.rbar, mg.rbar, atol=1e-12)
    assert np.allclose(mb.covariance, mg.covariance, atol=1e-12)
    assert np.allclose(mf.rbar, mg.rbar, atol=1e-6)
    assert np.allclose(mf.covariance, mg.covariance, atol=1e-6)
    assert mf.mean_photon == pytest.approx(mg.mean_photon, abs=1e-6)

    # run_mode="moments" returns comparable moments natively.
    res_g = run_cross_representation_program(
        GaussianState.vacuum(), source_rep="gaussian", gates=gates, run_mode="moments"
    )
    res_b = run_cross_representation_program(
        BosonicState.vacuum(), source_rep="bosonic", gates=gates, run_mode="moments"
    )
    res_f = run_cross_representation_program(
        FockState.vacuum(32),
        source_rep="fock",
        gates=gates,
        cutoff=32,
        run_mode="moments",
    )
    assert res_g.gate_count == res_b.gate_count == res_f.gate_count == len(gates)
    assert res_g.moments is not None and res_b.moments is not None and res_f.moments is not None
    assert np.allclose(res_b.moments.covariance, res_g.moments.covariance, atol=1e-12)
    assert np.allclose(res_f.moments.covariance, res_g.moments.covariance, atol=1e-6)
    assert np.allclose(res_f.moments.rbar, res_g.moments.rbar, atol=1e-6)

    # run_mode="measure" exposes distributions in the native representation.
    meas_g = run_cross_representation_program(
        GaussianState.vacuum(),
        source_rep="gaussian",
        gates=gates,
        cutoff=24,
        run_mode="measure",
    )
    meas_b = run_cross_representation_program(
        BosonicState.vacuum(),
        source_rep="bosonic",
        gates=gates,
        cutoff=24,
        run_mode="measure",
    )
    meas_f = run_cross_representation_program(
        FockState.vacuum(24),
        source_rep="fock",
        gates=gates,
        cutoff=24,
        run_mode="measure",
    )
    for res in (meas_g, meas_b, meas_f):
        assert set(res.measurements) == {"pnr", "homodyne"}
    assert np.allclose(
        meas_g.measurements["pnr"].probabilities,
        meas_b.measurements["pnr"].probabilities,
        atol=1e-8,
    )
    assert np.allclose(
        meas_g.measurements["pnr"].probabilities,
        meas_f.measurements["pnr"].probabilities,
        atol=1e-6,
    )
    assert meas_f.measurements["homodyne"].variance == pytest.approx(
        meas_g.measurements["homodyne"].variance, abs=1e-6
    )

    # run_mode="state" converts into the requested target representation and
    # reports the conversion honesty metadata.
    to_fock = run_cross_representation_program(
        GaussianState.coherent(0.4),
        source_rep="gaussian",
        target_rep="fock",
        gates=[GateOp("displace", {"alpha": 0.1})],
        cutoff=18,
        policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1e-6),
        run_mode="state",
    )
    assert isinstance(to_fock.state, FockDensity)
    assert to_fock.report is not None
    assert to_fock.report.direction == "gaussian->fock"
    assert to_fock.report.evidence == EVIDENCE_TRUNCATED
    back = run_cross_representation_program(
        to_fock.state,
        source_rep="fock",
        target_rep="gaussian",
        allow_lossy_conversion=True,
        run_mode="state",
    )
    assert isinstance(back.state, GaussianState)
    assert back.report is not None and back.report.evidence == EVIDENCE_MOMENT_PROJECTION
    assert comparable_moments(back.state, "gaussian").mean_photon == pytest.approx(
        comparable_moments(GaussianState.coherent(0.5), "gaussian").mean_photon,
        abs=1e-6,
    )

    # Unknown gates and missing parameters fail explicitly.
    _expect_error(
        "unsupported_gate",
        apply_cross_rep_gate,
        GaussianState.vacuum(),
        "gaussian",
        GateOp("kerr", {"chi": 0.1}),
    )
    _expect_error(
        "invalid_gate",
        apply_cross_rep_gate,
        GaussianState.vacuum(),
        "gaussian",
        {"name": "displace"},
    )


def test_two_mode_beamsplitter_and_legacy_bridge_workflow_remain_compatible() -> None:
    state_g = GaussianState.coherent(0.4 + 0.1j, nmode=2, mode=0)
    state_g = bosonic_gaussian_displace(state_g, -0.25 + 0.3j, mode=1)
    state_b = gaussian_to_bosonic(state_g).state
    state_f = FockState(
        amps=np.outer(
            _fock_coherent_1mode(0.4 + 0.1j, 20).amps,
            _fock_coherent_1mode(-0.25 + 0.3j, 20).amps,
        )
    )
    bs = GateOp("beamsplitter", {"mode1": 0, "mode2": 1, "theta": 0.35, "phi": 0.1})
    out_g = apply_cross_rep_gate(state_g, "gaussian", bs)
    out_b = apply_cross_rep_gate(state_b, "bosonic", bs)
    out_f = apply_cross_rep_gate(state_f, "fock", bs)
    mg = comparable_moments(out_g, "gaussian")
    mb = comparable_moments(out_b, "bosonic")
    mf = comparable_moments(out_f, "fock")
    assert np.allclose(mb.rbar, mg.rbar, atol=1e-12)
    assert np.allclose(mb.covariance, mg.covariance, atol=1e-12)
    assert np.allclose(mf.rbar, mg.rbar, atol=1e-6)
    assert np.allclose(mf.covariance, mg.covariance, atol=1e-6)

    # Legacy one-way bridge is untouched and returns the same kernel result.
    alpha = 0.5 + 0.2j
    legacy = bridge_bosonic_to_fock(
        BosonicState.from_gaussian(GaussianState.coherent(alpha)), cutoff=12
    )
    wrapped = bosonic_to_fock(
        BosonicState.from_gaussian(GaussianState.coherent(alpha)),
        cutoff=12,
        policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1.0),
    )
    assert np.allclose(legacy.rho, wrapped.state.rho, atol=1e-14)
    assert wrapped.report.truncation_tail == pytest.approx(
        max(0.0, 1.0 - float(np.trace(legacy.rho).real)), abs=1e-12
    )
    # Old direct bridge still raises plain ValueError on unsupported mode count.
    with pytest.raises(ValueError) as info:
        bridge_bosonic_to_fock(BosonicState.vacuum(3), cutoff=4)
    assert not isinstance(info.value, CrossRepresentationError)
    # Old workflows remain usable after importing the new layer.
    old_pnr = pnrd_probs(FockState.coherent(10, alpha))
    assert old_pnr.shape == (10,)
    assert float(np.sum(old_pnr)) == pytest.approx(1.0, abs=1e-9)
    assert np.allclose(
        old_pnr,
        np.abs(FockState.coherent(10, alpha).amps) ** 2,
        atol=1e-14,
    )


# -- review regression coverage ---------------------------------------------


def test_fock_trace_validation_rejects_nonphysical_and_zero_trace() -> None:
    positive = FockDensity(rho=np.diag([1.5 + 0j, 0.5 + 0j, 0.0 + 0j]), nmode=1)
    _expect_error("nonphysical_moments", fock_to_gaussian, positive, allow_lossy=True)
    _expect_error("nonphysical_moments", comparable_moments, positive, "fock")

    negative = FockDensity(rho=np.diag([-0.5 + 0j, 0.0 + 0j, 0.0 + 0j]), nmode=1)
    _expect_error("nonphysical_moments", fock_to_gaussian, negative, allow_lossy=True)
    _expect_error("nonphysical_moments", comparable_moments, negative, "fock")

    zero = FockDensity(rho=np.zeros((3, 3), dtype=complex), nmode=1)
    _expect_error("zero_trace", fock_to_gaussian, zero, allow_lossy=True)
    _expect_error("zero_trace", comparable_moments, zero, "fock")

    nonfinite = FockDensity(rho=np.diag([np.nan + 0j, 0.0 + 0j]), nmode=1)
    _expect_error("nonphysical_moments", fock_to_gaussian, nonfinite, allow_lossy=True)
    _expect_error("nonphysical_moments", comparable_moments, nonfinite, "fock")

    amplified = FockState(amps=np.array([2.0, 0.0, 0.0], dtype=complex))
    _expect_error("nonphysical_moments", fock_to_gaussian, amplified, allow_lossy=True)
    _expect_error("nonphysical_moments", comparable_moments, amplified, "fock")


def test_bosonic_nonfinite_weights_and_moments_raise_structured_errors() -> None:
    vac = vacuum_cov(1)
    zero_rbar = np.zeros(2, dtype=complex)
    single_nan = BosonicState(
        components=[
            Component(V=vac, rbar=zero_rbar, w=complex(float("nan"), 0.0))
        ]
    )
    _expect_error("nonphysical_weights", bosonic_to_gaussian, single_nan)
    _expect_error("nonphysical_weights", comparable_moments, single_nan, "bosonic")

    multi_nan = BosonicState(
        components=[
            Component(V=vac, rbar=zero_rbar, w=0.5 + 0.0j),
            Component(V=vac, rbar=zero_rbar, w=complex(float("nan"), 0.0)),
        ]
    )
    _expect_error(
        "nonphysical_weights",
        bosonic_to_gaussian,
        multi_nan,
        allow_moment_projection=True,
    )
    _expect_error("nonphysical_weights", comparable_moments, multi_nan, "bosonic")

    multi_inf = BosonicState(
        components=[
            Component(V=vac, rbar=zero_rbar, w=0.5 + 0.0j),
            Component(V=vac, rbar=zero_rbar, w=complex(float("inf"), 0.0)),
        ]
    )
    _expect_error(
        "nonphysical_weights",
        bosonic_to_gaussian,
        multi_inf,
        allow_moment_projection=True,
    )
    _expect_error("nonphysical_weights", comparable_moments, multi_inf, "bosonic")

    nan_v = np.array([[np.nan, 0.0], [0.0, 0.5]], dtype=float)
    nan_moment = BosonicState(
        components=[Component(V=nan_v, rbar=zero_rbar, w=1.0 + 0.0j)]
    )
    _expect_error("nonphysical_moments", bosonic_to_gaussian, nan_moment)
    _expect_error("nonphysical_moments", comparable_moments, nan_moment, "bosonic")


def test_comparable_moments_rejects_unnormalized_fock_request() -> None:
    state = FockState.coherent(8, 0.4)
    _expect_error(
        "unnormalized_fock_moments",
        comparable_moments,
        state,
        "fock",
        normalize=False,
    )
    moments = comparable_moments(state, "fock")
    assert moments.rbar.shape == (2,)
    assert moments.renormalized is False


def test_truncation_policy_applies_to_bosonic_and_fock_measurements() -> None:
    state_b = BosonicState.from_gaussian(GaussianState.coherent(1.5))
    _expect_error(
        "truncation_budget_exceeded",
        measurement_distribution,
        state_b,
        "bosonic",
        kind="pnr",
        cutoff=2,
    )
    relaxed = TruncationPolicy(warn_tail=1e-9, fail_tail=1.0)
    dist_b = measurement_distribution(
        state_b, "bosonic", kind="pnr", cutoff=2, policy=relaxed
    )
    assert dist_b.warnings == ("truncation_tail_above_warning",)
    assert dist_b.truncation_tail is not None and dist_b.truncation_tail > 1e-3

    state_f = FockState.coherent(2, 1.5)
    _expect_error(
        "truncation_budget_exceeded",
        measurement_distribution,
        state_f,
        "fock",
        kind="pnr",
        cutoff=2,
    )
    dist_f = measurement_distribution(
        state_f, "fock", kind="pnr", cutoff=2, policy=relaxed
    )
    assert dist_f.warnings == ("truncation_tail_above_warning",)
    assert dist_f.truncation_tail is not None and dist_f.truncation_tail > 1e-3

    _expect_error(
        "truncation_budget_exceeded",
        measurement_distribution,
        state_f,
        "fock",
        kind="homodyne",
    )
    hom_f = measurement_distribution(
        state_f, "fock", kind="homodyne", policy=relaxed
    )
    assert hom_f.warnings == ("truncation_tail_above_warning",)
    assert hom_f.truncation_tail is not None and hom_f.truncation_tail > 1e-3

    g_dist = measurement_distribution(
        GaussianState.coherent(1.5),
        "gaussian",
        kind="pnr",
        cutoff=2,
        policy=relaxed,
    )
    assert g_dist.warnings == ("truncation_tail_above_warning",)

    vacuum_dist = measurement_distribution(
        FockState.vacuum(4), "fock", kind="pnr", cutoff=4
    )
    assert vacuum_dist.warnings == ()


def test_program_state_mode_same_rep_permutes_and_validates_target_rep() -> None:
    state = _two_mode_gaussian()
    perm = [1, 0, 3, 2]
    res = run_cross_representation_program(
        state,
        source_rep="gaussian",
        target_rep="gaussian",
        mode_order=(1, 0),
        run_mode="state",
    )
    assert isinstance(res.state, GaussianState)
    assert np.allclose(res.state.rbar, state.rbar[perm], atol=1e-14)
    assert np.allclose(res.state.V, state.V[np.ix_(perm, perm)], atol=1e-14)
    assert res.report is not None
    assert res.report.direction == "gaussian->gaussian"
    assert res.report.mode_order == (1, 0)
    assert res.report.evidence == EVIDENCE_EXACT
    assert res.report.details.get("identity") is False

    bs = gaussian_to_bosonic(state).state
    res_b = run_cross_representation_program(
        bs,
        source_rep="bosonic",
        target_rep="bosonic",
        mode_order=(1, 0),
        run_mode="state",
    )
    mb = comparable_moments(res_b.state, "bosonic")
    assert np.allclose(mb.rbar, state.rbar[perm], atol=1e-14)
    assert res_b.report is not None and res_b.report.mode_order == (1, 0)

    a0, a1 = 0.3, -0.2 + 0.1j
    fs = _fock_coherent_2mode(a0, a1, 12)
    res_f = run_cross_representation_program(
        fs,
        source_rep="fock",
        target_rep="fock",
        mode_order=(1, 0),
        run_mode="state",
    )
    assert res_f.report is not None and res_f.report.mode_order == (1, 0)
    assert isinstance(res_f.state, FockState)
    mf = comparable_moments(res_f.state, "fock")
    assert mf.rbar[0] == pytest.approx(np.sqrt(2.0) * a1.real, abs=1e-6)
    assert mf.rbar[2] == pytest.approx(np.sqrt(2.0) * a1.imag, abs=1e-6)

    _expect_error(
        "unknown_representation",
        run_cross_representation_program,
        state,
        source_rep="gaussian",
        target_rep="matrix",
        run_mode="state",
    )
    _expect_error(
        "unknown_representation",
        run_cross_representation_program,
        state,
        source_rep="gaussian",
        target_rep="matrix",
        run_mode="moments",
    )
    _expect_error(
        "unknown_representation",
        run_cross_representation_program,
        state,
        source_rep="gaussian",
        target_rep="matrix",
        run_mode="measure",
        cutoff=8,
    )
    _expect_error(
        "invalid_mode_order",
        run_cross_representation_program,
        state,
        source_rep="gaussian",
        target_rep="gaussian",
        mode_order=(0, 0),
        run_mode="state",
    )


def test_program_measure_rejects_multimode_fock_instead_of_omitting_homodyne() -> None:
    fs = FockState.vacuum(5, nmode=2)
    _expect_error(
        "unsupported_measurement",
        measurement_distribution,
        fs,
        "fock",
        kind="homodyne",
    )
    _expect_error(
        "unsupported_measurement",
        run_cross_representation_program,
        fs,
        source_rep="fock",
        run_mode="measure",
        cutoff=5,
    )


def test_fock_gate_errors_are_wrapped_and_density_beamsplitter_rejected() -> None:
    density2 = FockDensity.from_pure(FockState.vacuum(4, nmode=2))
    for gate in (
        GateOp("phase", {"theta": 0.1, "mode": 0}),
        GateOp("displace", {"alpha": 0.1, "mode": 0}),
        GateOp("squeeze", {"r": 0.1, "mode": 0}),
    ):
        _expect_error("unsupported_gate", apply_cross_rep_gate, density2, "fock", gate)
    _expect_error(
        "unsupported_gate",
        apply_cross_rep_gate,
        density2,
        "fock",
        GateOp("beamsplitter", {"mode1": 0, "mode2": 1, "theta": 0.2}),
    )

    density1 = FockDensity.from_pure(FockState.vacuum(4))
    _expect_error(
        "invalid_mode",
        apply_cross_rep_gate,
        density1,
        "fock",
        GateOp("phase", {"theta": 0.1, "mode": 1}),
    )
    _expect_error(
        "invalid_mode",
        apply_cross_rep_gate,
        FockState.vacuum(4),
        "fock",
        GateOp("displace", {"alpha": 0.1, "mode": 1}),
    )
    _expect_error(
        "invalid_gate",
        apply_cross_rep_gate,
        FockState.vacuum(4),
        "fock",
        GateOp("phase", {"theta": 0.1, "mode": "bad"}),
    )
    _expect_error(
        "invalid_gate",
        apply_cross_rep_gate,
        FockState.vacuum(4),
        "fock",
        GateOp("loss", {"T": 2.0}),
    )

    out_density = apply_cross_rep_gate(
        density1, "fock", GateOp("phase", {"theta": 0.2, "mode": 0})
    )
    assert isinstance(out_density, FockDensity)
    out_pure = apply_cross_rep_gate(
        FockState.vacuum(4, nmode=2),
        "fock",
        GateOp("phase", {"theta": 0.2, "mode": 1}),
    )
    assert isinstance(out_pure, FockState)


def test_truncation_policy_rejects_invalid_thresholds_with_stable_code() -> None:
    for kwargs in (
        {"warn_tail": -1.0},
        {"fail_tail": float("nan")},
        {"warn_tail": 1e-2, "fail_tail": 1e-3},
        {"warn_tail": True},
    ):
        err = _expect_error("invalid_policy", TruncationPolicy, **kwargs)
        assert isinstance(err, ValueError)


def test_fock_homodyne_matches_normalized_comparable_moments_under_truncation() -> None:
    policy = TruncationPolicy(warn_tail=0.0, fail_tail=1.0)
    rho = FockDensity.thermal(3, 0.5)
    trace = float(np.trace(rho.rho).real)
    assert trace < 0.99

    moments = comparable_moments(rho, "fock")
    assert moments.trace == pytest.approx(trace, abs=1e-12)
    assert moments.renormalized is True
    assert moments.truncation_tail == pytest.approx(rho.tail, abs=1e-12)

    phi = 0.35
    h = measurement_distribution(
        rho, "fock", kind="homodyne", phi=phi, policy=policy
    )
    c, s = math.cos(phi), math.sin(phi)
    assert h.mean == pytest.approx(
        moments.rbar[0] * c + moments.rbar[1] * s, abs=1e-12
    )
    expected_var = (
        c * c * moments.covariance[0, 0]
        + 2.0 * c * s * moments.covariance[0, 1]
        + s * s * moments.covariance[1, 1]
    )
    assert h.variance == pytest.approx(expected_var, abs=1e-12)
    assert abs(fock_homodyne_var(rho, 0, phi) - h.variance) > 1e-4


def test_bosonic_mode_order_permutation_and_multicomponent_moments() -> None:
    state_g = _two_mode_gaussian()
    bs = gaussian_to_bosonic(state_g).state
    perm = [1, 0, 3, 2]
    permuted = permute_modes(bs, "bosonic", (1, 0))
    assert isinstance(permuted, BosonicState)
    comp_in = bs.components[0]
    comp_out = permuted.components[0]
    assert np.allclose(comp_out.rbar, comp_in.rbar[perm], atol=1e-14)
    assert np.allclose(
        comp_out.V, comp_in.V[np.ix_(perm, perm)], atol=1e-14
    )

    cutoff = 10
    policy = TruncationPolicy(warn_tail=1e-12, fail_tail=1.0)
    normal = bosonic_to_fock(bs, cutoff=cutoff, policy=policy)
    swapped = bosonic_to_fock(
        bs, cutoff=cutoff, mode_order=(1, 0), policy=policy
    )
    assert swapped.report.mode_order == (1, 0)
    p_norm = np.real(np.diag(normal.state.rho)).reshape(cutoff, cutoff)
    p_swap = np.real(np.diag(swapped.state.rho)).reshape(cutoff, cutoff)
    assert np.allclose(p_swap, p_norm.T, atol=1e-10)

    a = 0.4
    r_plus = np.array([np.sqrt(2.0) * a, 0.0, 0.0, 0.0], dtype=complex)
    r_minus = -r_plus
    mixture = BosonicState(
        components=[
            Component(V=vacuum_cov(2), rbar=r_plus, w=0.5),
            Component(V=vacuum_cov(2), rbar=r_minus, w=0.5),
        ]
    )
    m = comparable_moments(mixture, "bosonic")
    assert m.nmode == 2
    assert np.allclose(m.rbar, 0.0, atol=1e-12)
    assert m.covariance[0, 0] == pytest.approx(0.5 + 2.0 * a * a, abs=1e-12)
    assert m.covariance[2, 2] == pytest.approx(0.5, abs=1e-12)
    projected = bosonic_to_gaussian(mixture, allow_moment_projection=True)
    assert np.allclose(projected.state.rbar, m.rbar, atol=1e-12)
    assert np.allclose(projected.state.V, m.covariance, atol=1e-12)


def test_v15_support_matrix_coherent_squeezed_swap_and_negatives() -> None:
    # Supported combinations: Gaussian <-> single-component Bosonic exact;
    # Gaussian/Bosonic -> Fock truncated with convergence report; Fock ->
    # Gaussian explicit moment projection.
    inputs = {
        "coherent": GaussianState.coherent(0.45 - 0.2j),
        "squeezed": GaussianState.displaced_squeezed(0.2 + 0.1j, 0.25, 0.3),
    }
    for g_state in inputs.values():
        b_res = gaussian_to_bosonic(g_state)
        assert b_res.report.evidence == EVIDENCE_EXACT
        b_state = b_res.state
        m_g = comparable_moments(g_state, "gaussian")
        m_b = comparable_moments(b_state, "bosonic")
        assert np.allclose(m_b.covariance, m_g.covariance, atol=1e-12)

        # Independent direct conversion versus program dispatch must agree.
        direct = gaussian_to_fock(
            g_state,
            cutoff=24,
            policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1e-6),
        )
        dispatched = run_cross_representation_program(
            g_state,
            source_rep="gaussian",
            target_rep="fock",
            cutoff=24,
            policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1e-6),
            run_mode="state",
        )
        assert dispatched.report is not None
        assert dispatched.report.evidence == EVIDENCE_TRUNCATED
        assert np.allclose(dispatched.state.rho, direct.state.rho, atol=1e-12)
        m_f = comparable_moments(direct.state, "fock")
        assert np.allclose(m_f.rbar, m_g.rbar, atol=1e-6)
        assert np.allclose(m_f.covariance, m_g.covariance, atol=1e-6)

        # Bosonic source produces the same truncated Fock density.
        via_bosonic = run_cross_representation_program(
            b_state,
            source_rep="bosonic",
            target_rep="fock",
            cutoff=24,
            policy=TruncationPolicy(warn_tail=1e-12, fail_tail=1e-6),
            run_mode="state",
        )
        assert np.allclose(via_bosonic.state.rho, direct.state.rho, atol=1e-10)
        # Back conversion is explicit moment projection.
        back = convert_state(
            direct.state,
            "fock",
            "gaussian",
            allow_lossy=True,
        )
        assert back.report.evidence == EVIDENCE_MOMENT_PROJECTION
        assert np.allclose(
            comparable_moments(back.state, "gaussian").covariance,
            m_g.covariance,
            atol=1e-6,
        )
        # Moments and measurement distributions agree across all three reps.
        pnr_g = measurement_distribution(
            g_state, "gaussian", kind="pnr", mode=0, cutoff=24
        )
        pnr_b = measurement_distribution(
            b_state, "bosonic", kind="pnr", mode=0, cutoff=24
        )
        pnr_f = measurement_distribution(
            direct.state, "fock", kind="pnr", mode=0, cutoff=24
        )
        assert np.allclose(pnr_g.probabilities, pnr_b.probabilities, atol=1e-8)
        assert np.allclose(pnr_g.probabilities, pnr_f.probabilities, atol=1e-8)
        for phi in (0.0, 0.4):
            h_g = measurement_distribution(
                g_state, "gaussian", kind="homodyne", mode=0, phi=phi
            )
            h_b = measurement_distribution(
                b_state, "bosonic", kind="homodyne", mode=0, phi=phi
            )
            h_f = measurement_distribution(
                direct.state, "fock", kind="homodyne", mode=0, phi=phi
            )
            assert h_b.mean == pytest.approx(h_g.mean, abs=1e-10)
            assert h_b.variance == pytest.approx(h_g.variance, abs=1e-10)
            assert h_f.mean == pytest.approx(h_g.mean, abs=1e-5)
            assert h_f.variance == pytest.approx(h_g.variance, abs=1e-5)

    # Truncation convergence for squeezed input (slower tail than coherent).
    squeezed = GaussianState.squeezed(0.3, 0.2)
    tails = []
    for cutoff in (10, 16, 24):
        conv = gaussian_to_fock(
            squeezed,
            cutoff=cutoff,
            policy=TruncationPolicy(warn_tail=1e-16, fail_tail=1.0),
        )
        tails.append(conv.report.truncation_tail)
        assert conv.report.cutoff == cutoff
        assert conv.report.evidence == EVIDENCE_TRUNCATED
    assert tails[0] > tails[1] > tails[2]
    assert tails[2] < 1e-6

    # Two-mode swap/mode order across representations.
    a0, a1 = 0.35 - 0.1j, -0.2 + 0.25j
    g2 = GaussianState.coherent(a0, nmode=2, mode=0)
    g2 = bosonic_gaussian_displace(g2, a1, mode=1)
    swapped_g = gaussian_to_bosonic(g2, mode_order=(1, 0))
    mg_swap = comparable_moments(swapped_g.state, "bosonic")
    mg_orig = comparable_moments(g2, "gaussian")
    perm = [1, 0, 3, 2]
    assert np.allclose(mg_swap.covariance, mg_orig.covariance[np.ix_(perm, perm)], atol=1e-12)
    f2 = _fock_coherent_2mode(a0, a1, 16)
    f2_swapped = run_cross_representation_program(
        f2,
        source_rep="fock",
        target_rep="fock",
        mode_order=(1, 0),
        run_mode="state",
    )
    assert f2_swapped.report is not None
    assert f2_swapped.report.mode_order == (1, 0)
    p_orig = np.abs(f2.amps) ** 2
    p_orig = p_orig.reshape(16, 16)
    p_swap = np.abs(f2_swapped.state.amps) ** 2
    p_swap = p_swap.reshape(16, 16)
    assert np.allclose(p_swap, p_orig.T, atol=1e-12)

    # Fock squeeze phase adaptation: gate phi follows Gaussian covariance
    # convention, while FockState.squeezed takes amplitude phase 2*phi.
    gate = GateOp("squeeze", {"r": 0.2, "phi": 0.3})
    f_sq = apply_cross_rep_gate(FockState.vacuum(30), "fock", gate)
    g_sq = apply_cross_rep_gate(GaussianState.vacuum(), "gaussian", gate)
    mf_sq = comparable_moments(f_sq, "fock")
    mg_sq = comparable_moments(g_sq, "gaussian")
    assert np.allclose(mf_sq.covariance, mg_sq.covariance, atol=1e-6)
    direct_f_sq = FockState.squeezed(30, 0.2, 0.6)
    direct_conv = fock_to_gaussian(direct_f_sq, allow_lossy=True)
    assert np.allclose(direct_conv.state.V, g_sq.V, atol=1e-6)
    wrong_phase = FockState.squeezed(30, 0.2, 0.3)
    wrong_conv = fock_to_gaussian(wrong_phase, allow_lossy=True)
    assert not np.allclose(wrong_conv.state.V, g_sq.V, atol=1e-3)

    # Negative cases: Fock->Bosonic unsupported, multi-mode Fock homodyne
    # rejected, mixed/non-native gate dispatch rejected, 3-mode Fock refused.
    _expect_error(
        "unsupported_conversion",
        convert_state,
        FockState.vacuum(8),
        "fock",
        "bosonic",
    )
    _expect_error(
        "unsupported_measurement",
        run_cross_representation_program,
        _fock_coherent_2mode(0.2, 0.1, 8),
        source_rep="fock",
        run_mode="measure",
    )
    _expect_error(
        "unsupported_gate",
        run_cross_representation_program,
        GaussianState.vacuum(),
        source_rep="gaussian",
        target_rep="bosonic",
        gates=[GateOp("kerr", {"chi": 0.1})],
        run_mode="state",
    )
    _expect_error(
        "unsupported_mode_count",
        run_cross_representation_program,
        FockState.vacuum(4, nmode=3),
        source_rep="fock",
        target_rep="gaussian",
        allow_lossy_conversion=True,
        run_mode="state",
    )
