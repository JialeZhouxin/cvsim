"""P6-4 controlled approximation (V12) tests.

Scans coupling strength, squeezing, depth and feedforward gain against
independent strict dense results.  Verifies proven bounds, tolerance/domain
fallbacks, refusal/tightening and that numerical agreement is never promoted
to a bound proof.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.gaussian.gates import beamsplitter
from cvsim.gaussian.state import GaussianState
from cvsim.symplectic import S_beamsplitter, S_squeeze
from cvsim.tdm.approximation import (
    APPROXIMATION_VERSION,
    EVIDENCE_BOUNDED,
    EVIDENCE_EMPIRICAL,
    EVIDENCE_MATHEMATICAL,
    EVIDENCE_NUMERICAL,
    EVIDENCE_UNVERIFIED,
    ApproximationError,
    ApproximationPolicy,
    ApproximationRefused,
    assert_evidence,
    cross_block_bound,
    db_tolerance_to_variance_ratio,
    decouple_state,
    decouple_with_gates,
    evaluate_numerical,
    evidence_sufficient,
)

GROUPS = [[0], [1]]
W_SUM = [1.0, 1.0, 0.0, 0.0]  # x0 + x1 in xxpp order
W_X0 = [1.0, 0.0, 0.0, 0.0]


def _correlated_state(theta: float, r: float = 0.3) -> GaussianState:
    prod = GaussianState.product(
        GaussianState.squeezed(r, 0.0), GaussianState.squeezed(r, math.pi / 2.0)
    )
    return beamsplitter(prod, 0, 1, theta, 0.0)


def _strict_final(state: GaussianState, gates, final_w) -> tuple[GaussianState, float]:
    m = state.nmode
    total = np.eye(2 * m)
    for gate in gates:
        total = np.asarray(gate, dtype=float) @ total
    V = 0.5 * (total @ state.V @ total.T + (total @ state.V @ total.T).T)
    final_state = GaussianState(V=V, rbar=total @ state.rbar)
    w = np.asarray(final_w, dtype=float)
    return final_state, float(w @ final_state.V @ w)


def test_coupling_scan_bounded_then_fallback_refuse_tighten() -> None:
    groups = GROUPS
    policy = ApproximationPolicy(
        tolerance=0.1,
        required_evidence=EVIDENCE_BOUNDED,
        on_violation="fallback_strict",
        domain={"max_coupling": 0.5},
    )
    bounds = []
    statuses = {}
    for theta in (0.02, 0.05, 0.1, 0.2, 0.5):
        state = _correlated_state(theta)
        before = state.copy()
        outcome = decouple_state(
            state, groups, W_SUM, policy=policy, context={"coupling": theta}
        )
        report = outcome.report
        bounds.append(report.proven_bound)
        statuses[theta] = report.status
        # Original strict state is never mutated.
        np.testing.assert_array_equal(state.V, before.V)
        np.testing.assert_array_equal(state.rbar, before.rbar)
        strict_var = float(np.asarray(W_SUM) @ state.V @ np.asarray(W_SUM))
        approx_var = float(
            np.asarray(W_SUM) @ outcome.final_state.V @ np.asarray(W_SUM)
        )
        if report.status == "approximated":
            assert report.evidence == EVIDENCE_BOUNDED
            assert report.proven_bound <= policy.tolerance
            assert report.actual_error == pytest.approx(
                abs(strict_var - approx_var), abs=1e-12
            )
            assert report.actual_error <= report.proven_bound + 1e-12
            assert report.target_before == pytest.approx(strict_var, abs=1e-12)
            assert report.target_after == pytest.approx(approx_var, abs=1e-12)
            # Cross blocks between the two groups are exactly zero.
            assert np.all(outcome.state.V[np.ix_([0, 2], [1, 3])] == 0.0)
            assert report.scanned_blocks == 1
            assert report.dropped_blocks == 1
            assert report.nonzero_cross_blocks == 1
            assert report.domain_ok is True
        else:
            assert report.status == "fallback_strict"
            assert report.evidence == EVIDENCE_MATHEMATICAL
            assert report.candidate_evidence == EVIDENCE_BOUNDED
            assert "bound_exceeds_tolerance" in report.reason
            assert report.proven_bound > policy.tolerance
            assert report.target_after == report.target_before == strict_var
            assert report.actual_error == 0.0
            assert report.dropped_blocks == 0
            np.testing.assert_array_equal(outcome.state.V, state.V)
            np.testing.assert_array_equal(outcome.state.rbar, state.rbar)
    assert statuses[0.02] == "approximated"
    assert statuses[0.05] == "approximated"
    assert statuses[0.1] == "fallback_strict"
    assert statuses[0.2] == "fallback_strict"
    assert statuses[0.5] == "fallback_strict"
    assert all(b >= a for a, b in zip(bounds, bounds[1:], strict=False))
    assert bounds[-1] > policy.tolerance

    # Refusal mode raises with a structured report.
    state = _correlated_state(0.5)
    refuse_policy = ApproximationPolicy(
        tolerance=0.01, on_violation="refuse"
    )
    with pytest.raises(ApproximationRefused) as exc:
        decouple_state(state, groups, W_SUM, policy=refuse_policy)
    assert exc.value.code == "bound_exceeds_tolerance"
    assert exc.value.report is not None
    assert exc.value.report.status == "refused"
    assert exc.value.report.proven_bound > 0.01

    # Tighten mode falls back to strict and records the tightening.
    tighten_policy = ApproximationPolicy(
        tolerance=0.01, on_violation="tighten"
    )
    tight = decouple_state(state, groups, W_SUM, policy=tighten_policy)
    assert tight.report.status == "tightened"
    assert "tightened_to_strict" in tight.report.reason
    np.testing.assert_array_equal(tight.state.V, state.V)


def test_coupling_domain_violation_and_exact_zero_equivalence() -> None:
    policy = ApproximationPolicy(
        tolerance=10.0, domain={"max_coupling": 0.3}
    )
    state = _correlated_state(0.6)
    outcome = decouple_state(
        state, GROUPS, W_SUM, policy=policy, context={"coupling": 0.6}
    )
    assert outcome.report.status == "fallback_strict"
    assert outcome.report.domain_ok is False
    assert any("domain_violation" in v for v in outcome.report.domain_violations)
    assert "domain_violation:coupling=0.6>0.3" in outcome.report.reason
    np.testing.assert_array_equal(outcome.state.V, state.V)

    # Missing context field is also a domain violation.
    missing = decouple_state(state, GROUPS, W_SUM, policy=policy, context={})
    assert missing.report.status == "fallback_strict"
    assert "domain_violation:coupling_missing" in missing.report.reason

    # Exact independent product: zero cross block is mathematical equivalence.
    product = GaussianState.product(
        GaussianState.coherent(0.3), GaussianState.squeezed(0.2)
    )
    exact_policy = ApproximationPolicy(
        tolerance=0.0, required_evidence=EVIDENCE_MATHEMATICAL
    )
    exact = decouple_state(product, GROUPS, W_SUM, policy=exact_policy)
    assert exact.report.status == "exact"
    assert exact.report.evidence == EVIDENCE_MATHEMATICAL
    assert exact.report.proven_bound == 0.0
    assert exact.report.nonzero_cross_blocks == 0
    np.testing.assert_array_equal(exact.state.V, product.V)


def test_squeezing_coupling_depth_and_feedforward_scans() -> None:
    # --- squeezing scan -------------------------------------------------
    sq_policy = ApproximationPolicy(
        tolerance=100.0, domain={"max_squeezing": 0.5}
    )
    sq_bounds = []
    for r in (0.05, 0.2, 0.4, 0.5):
        state = _correlated_state(0.15, r)
        outcome = decouple_state(
            state, GROUPS, W_SUM, policy=sq_policy, context={"squeezing": r}
        )
        report = outcome.report
        assert report.status == "approximated"
        strict_var = float(np.asarray(W_SUM) @ state.V @ np.asarray(W_SUM))
        approx_var = float(
            np.asarray(W_SUM) @ outcome.state.V @ np.asarray(W_SUM)
        )
        assert abs(strict_var - approx_var) <= report.proven_bound + 1e-12
        assert report.actual_error <= report.proven_bound + 1e-12
        sq_bounds.append(report.proven_bound)
    assert all(b >= a for a, b in zip(sq_bounds, sq_bounds[1:], strict=False))
    out_sq = decouple_state(
        _correlated_state(0.15, 0.6),
        GROUPS,
        W_SUM,
        policy=sq_policy,
        context={"squeezing": 0.6},
    )
    assert out_sq.report.status == "fallback_strict"
    assert "domain_violation:squeezing" in out_sq.report.reason

    # --- coupling + depth scan with post-cut unitary gates --------------
    state0 = _correlated_state(0.2, 0.3)
    layer = S_beamsplitter(2, 0, 1, 0.2, 0.1) @ S_squeeze(2, 0.1, 0)
    depth_policy = ApproximationPolicy(
        tolerance=1000.0, domain={"max_depth": 3}
    )
    depth_bounds = []
    for depth in (1, 2, 3):
        gates = [layer for _ in range(depth)]
        strict_final, strict_var = _strict_final(state0, gates, W_X0)
        outcome = decouple_with_gates(
            state0,
            GROUPS,
            gates,
            W_X0,
            policy=depth_policy,
            context={"depth": depth},
        )
        report = outcome.report
        assert report.status == "approximated"
        assert report.evidence == EVIDENCE_BOUNDED
        approx_var = float(
            np.asarray(W_X0) @ outcome.final_state.V @ np.asarray(W_X0)
        )
        actual = abs(strict_var - approx_var)
        assert actual == pytest.approx(report.actual_error, abs=1e-10)
        assert actual <= report.proven_bound + 1e-10
        assert report.target_before == pytest.approx(strict_var, abs=1e-10)
        assert report.target_after == pytest.approx(approx_var, abs=1e-10)
        depth_bounds.append(report.proven_bound)
    assert all(b >= a for a, b in zip(depth_bounds, depth_bounds[1:], strict=False))
    deep = decouple_with_gates(
        state0,
        GROUPS,
        [layer for _ in range(4)],
        W_X0,
        policy=depth_policy,
        context={"depth": 4},
    )
    assert deep.report.status == "fallback_strict"
    assert "domain_violation:depth" in deep.report.reason

    # --- feedforward gain scan ------------------------------------------
    ff_state = _correlated_state(0.2, 0.3)
    ff_policy = ApproximationPolicy(
        tolerance=10.0, domain={"max_feedforward_gain": 1.0}
    )
    ff_bounds = []
    for gain in (0.0, 0.1, 0.5, 1.0):
        # Feedforward displacement of mode 1 from a homodyne record of mode 0
        # makes the effective quadrature weight depend on the gain:
        # x1_out = x1 + sqrt(2) * gain * x0 (real displacement convention).
        weights = [math.sqrt(2.0) * gain, 1.0, 0.0, 0.0]
        outcome = decouple_state(
            ff_state,
            GROUPS,
            weights,
            policy=ff_policy,
            context={"feedforward_gain": gain},
        )
        report = outcome.report
        w = np.asarray(weights)
        strict_var = float(w @ ff_state.V @ w)
        approx_var = float(w @ outcome.state.V @ w)
        assert abs(strict_var - approx_var) <= report.proven_bound + 1e-12
        assert report.actual_error <= report.proven_bound + 1e-12
        assert report.status == "approximated"
        ff_bounds.append(report.proven_bound)
    assert all(b >= a for a, b in zip(ff_bounds, ff_bounds[1:], strict=False))
    assert ff_bounds[-1] > ff_bounds[0]
    out_ff = decouple_state(
        ff_state,
        GROUPS,
        [math.sqrt(2.0) * 1.5, 1.0, 0.0, 0.0],
        policy=ff_policy,
        context={"feedforward_gain": 1.5},
    )
    assert out_ff.report.status == "fallback_strict"
    assert "domain_violation:feedforward_gain" in out_ff.report.reason


def test_evidence_levels_numerical_is_not_bound_proof() -> None:
    assert evidence_sufficient(EVIDENCE_MATHEMATICAL, EVIDENCE_MATHEMATICAL)
    assert evidence_sufficient(EVIDENCE_MATHEMATICAL, EVIDENCE_BOUNDED)
    assert evidence_sufficient(EVIDENCE_BOUNDED, EVIDENCE_BOUNDED)
    assert not evidence_sufficient(EVIDENCE_BOUNDED, EVIDENCE_MATHEMATICAL)
    assert not evidence_sufficient(EVIDENCE_NUMERICAL, EVIDENCE_BOUNDED)
    assert not evidence_sufficient("empirical", EVIDENCE_BOUNDED)
    assert not evidence_sufficient("unverified", EVIDENCE_BOUNDED)

    numerical = evaluate_numerical(1.0, 1.0001)
    assert numerical.evidence == EVIDENCE_NUMERICAL
    assert numerical.proven_bound is None
    assert numerical.actual_error == pytest.approx(1e-4)
    assert_evidence(numerical.evidence, EVIDENCE_NUMERICAL)
    with pytest.raises(ApproximationRefused) as exc:
        assert_evidence(numerical.evidence, EVIDENCE_BOUNDED)
    assert exc.value.code == "evidence_insufficient"

    # Requesting mathematical equivalence for a nonzero dropped block must
    # fall back to strict rather than relabeling the approximation.
    state = _correlated_state(0.1)
    policy = ApproximationPolicy(
        tolerance=10.0, required_evidence=EVIDENCE_MATHEMATICAL
    )
    outcome = decouple_state(state, GROUPS, W_SUM, policy=policy)
    assert outcome.report.status == "fallback_strict"
    assert "evidence_insufficient" in outcome.report.reason
    assert outcome.report.candidate_evidence == EVIDENCE_BOUNDED
    assert outcome.report.evidence == EVIDENCE_MATHEMATICAL  # strict fallback
    np.testing.assert_array_equal(outcome.state.V, state.V)

    # dB conversion helper matches the architecture example (~1.002305).
    ratio = db_tolerance_to_variance_ratio(0.01)
    assert ratio == pytest.approx(1.0023052380778996, rel=1e-12)
    assert ratio - 1.0 == pytest.approx(0.002305, abs=1e-6)


def test_invalid_approximation_inputs_and_policy_validation() -> None:
    state = _correlated_state(0.1)
    with pytest.raises(ApproximationError):
        ApproximationPolicy(tolerance=-1.0)
    with pytest.raises(ApproximationError):
        ApproximationPolicy(tolerance=float("nan"))
    with pytest.raises(ApproximationError):
        ApproximationPolicy(required_evidence="guess")
    with pytest.raises(ApproximationError):
        ApproximationPolicy(on_violation="ignore")
    with pytest.raises(ApproximationError):
        ApproximationPolicy(domain={"coupling": 0.5})
    with pytest.raises(ApproximationError):
        ApproximationPolicy(domain={"max_coupling": float("inf")})
    policy = ApproximationPolicy(tolerance=10.0)
    with pytest.raises(ApproximationError):
        decouple_state(state, [[0], [0]], W_SUM, policy=policy)
    with pytest.raises(ApproximationError):
        decouple_state(state, [[0]], W_SUM, policy=policy)
    with pytest.raises(ApproximationError):
        decouple_state(state, GROUPS, [1.0, 0.0], policy=policy)
    with pytest.raises(ApproximationError):
        decouple_state(state, GROUPS, [float("nan")] * 4, policy=policy)
    with pytest.raises(ApproximationError):
        decouple_with_gates(state, GROUPS, [np.eye(2)], W_SUM, policy=policy)
    with pytest.raises(ApproximationError):
        decouple_with_gates(
            state,
            GROUPS,
            [np.eye(4) + 0.1],
            W_SUM,
            policy=policy,
        )
    with pytest.raises(ApproximationError):
        decouple_state("not a state", GROUPS, W_SUM, policy=policy)
    with pytest.raises(ApproximationError):
        evidence_sufficient("unknown", EVIDENCE_BOUNDED)
    assert APPROXIMATION_VERSION


def test_evidence_unverified_is_strictly_below_empirical() -> None:
    assert evidence_sufficient(EVIDENCE_MATHEMATICAL, EVIDENCE_UNVERIFIED)
    assert evidence_sufficient(EVIDENCE_BOUNDED, EVIDENCE_UNVERIFIED)
    assert evidence_sufficient(EVIDENCE_NUMERICAL, EVIDENCE_UNVERIFIED)
    assert evidence_sufficient(EVIDENCE_EMPIRICAL, EVIDENCE_UNVERIFIED)
    assert evidence_sufficient(EVIDENCE_EMPIRICAL, EVIDENCE_EMPIRICAL)
    assert evidence_sufficient(EVIDENCE_UNVERIFIED, EVIDENCE_UNVERIFIED)
    assert not evidence_sufficient(EVIDENCE_UNVERIFIED, EVIDENCE_EMPIRICAL)
    assert not evidence_sufficient(EVIDENCE_EMPIRICAL, EVIDENCE_NUMERICAL)
    assert not evidence_sufficient(EVIDENCE_NUMERICAL, EVIDENCE_BOUNDED)
    with pytest.raises(ApproximationRefused) as exc:
        assert_evidence(EVIDENCE_UNVERIFIED, EVIDENCE_EMPIRICAL)
    assert exc.value.code == "evidence_insufficient"


def test_covariance_precondition_validation_rejects_bad_inputs() -> None:
    policy = ApproximationPolicy(tolerance=10.0)
    state = _correlated_state(0.1)
    gate = np.eye(4)

    # Asymmetric V invalidates the upper-triangle-only spectral bound.
    asymmetric = state.V.copy()
    asymmetric[0, 1] = 1e-4
    asymmetric[1, 0] = 0.4
    bad_state = GaussianState(V=asymmetric, rbar=state.rbar.copy())
    with pytest.raises(ApproximationError, match="symmetric"):
        cross_block_bound(asymmetric, GROUPS, W_SUM)
    with pytest.raises(ApproximationError, match="symmetric"):
        decouple_state(bad_state, GROUPS, W_SUM, policy=policy)
    with pytest.raises(ApproximationError, match="symmetric"):
        decouple_with_gates(bad_state, GROUPS, [gate], W_SUM, policy=policy)

    # Non-finite cross blocks must not leak an unwrapped LinAlgError.
    for bad_value in (float("nan"), float("inf")):
        nonfinite = state.V.copy()
        nonfinite[0, 1] = bad_value
        nonfinite[1, 0] = bad_value
        bad_state = GaussianState(V=nonfinite, rbar=state.rbar.copy())
        with pytest.raises(ApproximationError, match="finite"):
            cross_block_bound(nonfinite, GROUPS, W_SUM)
        with pytest.raises(ApproximationError, match="finite"):
            decouple_state(bad_state, GROUPS, W_SUM, policy=policy)
        with pytest.raises(ApproximationError, match="finite"):
            decouple_with_gates(bad_state, GROUPS, [gate], W_SUM, policy=policy)

    # Single mode with NaN has no cross block and must not pass as exact.
    single_nan = np.array([[float("nan"), 0.0], [0.0, 0.5]])
    bad_single = GaussianState(V=single_nan, rbar=np.zeros(2))
    with pytest.raises(ApproximationError, match="finite"):
        cross_block_bound(single_nan, [[0]], [1.0, 0.0])
    with pytest.raises(ApproximationError, match="finite"):
        decouple_state(bad_single, [[0]], [1.0, 0.0], policy=policy)

    # Symmetric but non-physical covariance (sub-vacuum diagonal).
    nonphysical = np.diag([0.1, 0.1, 0.5, 0.5])
    bad_state = GaussianState(V=nonphysical, rbar=state.rbar.copy())
    with pytest.raises(ApproximationError, match="physical"):
        cross_block_bound(nonphysical, GROUPS, W_SUM)
    with pytest.raises(ApproximationError, match="physical"):
        decouple_state(bad_state, GROUPS, W_SUM, policy=policy)
    with pytest.raises(ApproximationError, match="physical"):
        decouple_with_gates(bad_state, GROUPS, [gate], W_SUM, policy=policy)


def test_svd_failure_is_wrapped_as_approximation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _correlated_state(0.1)
    policy = ApproximationPolicy(tolerance=10.0)

    def _fail(*args: object, **kwargs: object) -> None:
        raise np.linalg.LinAlgError("forced SVD failure")

    monkeypatch.setattr(np.linalg, "svd", _fail)
    with pytest.raises(ApproximationError, match="SVD"):
        cross_block_bound(state.V, GROUPS, W_SUM)
    with pytest.raises(ApproximationError, match="SVD"):
        decouple_state(state, GROUPS, W_SUM, policy=policy)


def test_v12_scan_records_bounds_evidence_and_direct_strict_reference() -> None:
    # Independent strict reference: full covariance propagation then direct
    # projection w_final^T V_final w_final, not a stored report value.
    policy = ApproximationPolicy(tolerance=50.0, domain={"max_coupling": 1.0})
    records = []
    for theta in (0.05, 0.15, 0.3, 0.45):
        state = _correlated_state(theta, r=0.25)
        w_final = np.asarray([0.4, -0.3, 0.2, 0.1], dtype=float)
        gate = S_beamsplitter(2, 0, 1, 0.2, 0.05)
        gates = [gate, gate]
        total = np.eye(4)
        for item in gates:
            total = item @ total
        strict_V = total @ state.V @ total.T
        strict_ref = float(w_final @ strict_V @ w_final)
        outcome = decouple_with_gates(
            state,
            GROUPS,
            gates,
            w_final,
            policy=policy,
            context={"coupling": theta},
        )
        report = outcome.report
        assert report.status in {"approximated", "fallback_strict"}
        if report.status == "approximated":
            approx_ref = float(w_final @ outcome.final_state.V @ w_final)
            actual = abs(strict_ref - approx_ref)
            assert report.evidence == EVIDENCE_BOUNDED
            assert report.candidate_evidence == EVIDENCE_BOUNDED
            assert report.proven_bound is not None
            assert report.actual_error == pytest.approx(actual, abs=1e-10)
            assert actual <= report.proven_bound + 1e-10
            assert report.target_before == pytest.approx(strict_ref, abs=1e-10)
            assert report.target_after == pytest.approx(approx_ref, abs=1e-10)
            records.append(
                {
                    "theta": theta,
                    "actual": actual,
                    "bound": report.proven_bound,
                    "evidence": report.evidence,
                    "action": report.status,
                }
            )
    assert len(records) >= 1
    assert all(item["actual"] <= item["bound"] + 1e-12 for item in records)
    assert all(item["evidence"] == EVIDENCE_BOUNDED for item in records)

    # Squeezing and gain scans also record actual error <= proven bound and
    # never promote numerical agreement to a proven bound.
    state = _correlated_state(0.2, r=0.3)
    scan_policy = ApproximationPolicy(tolerance=100.0)
    for r in (0.05, 0.2, 0.35):
        scanned_state = _correlated_state(0.2, r=r)
        outcome = decouple_state(
            scanned_state, GROUPS, W_SUM, policy=scan_policy, context={"squeezing": r}
        )
        report = outcome.report
        assert report.status == "approximated"
        w = np.asarray(W_SUM)
        strict = float(w @ scanned_state.V @ w)
        approx = float(w @ outcome.final_state.V @ w)
        assert abs(strict - approx) <= report.proven_bound + 1e-12
        assert report.actual_error == pytest.approx(abs(strict - approx), abs=1e-12)
    numerical = evaluate_numerical(1.0, 1.0002)
    assert numerical.evidence == EVIDENCE_NUMERICAL
    assert numerical.proven_bound is None
    assert not evidence_sufficient(numerical.evidence, EVIDENCE_BOUNDED)

    # Strict feedforward gain sensitivity check (no approximation executed
    # here; the real feedforward approximation comparison is a separate test
    # below).
    from cvsim.tdm import runtime as tdm_runtime
    from cvsim.tdm.compiler import compile_network
    from cvsim.tdm.config import RunConfig
    from tests.tdm_helpers import feedforward_kept_network

    variances = []
    for gain in (0.5, 1.5):
        network = feedforward_kept_network(visible_after=0, control_delay=0)
        instances = []
        for inst in network.instances:
            if inst.id == "disp":
                ref = inst.params.get("alpha")
                if hasattr(ref, "gain"):
                    from dataclasses import replace as dc_replace

                    ref = dc_replace(ref, gain=gain)
                    params = dict(inst.params)
                    params["alpha"] = ref
                    inst = dc_replace(inst, params=params)
            instances.append(inst)
        network = type(network)(
            instances=tuple(instances),
            connections=network.connections,
            name=network.name,
        )
        plan = compile_network(network)
        config = RunConfig(
            measurement_mode="sample",
            observe=(),
            gate_impl="local",
            check_policy="slot",
            history="full",
            seed=0,
            repeat=0,
        )
        run_state = tdm_runtime.initialize(plan, config)
        step = tdm_runtime.step_slot(plan, run_state)
        variances.append(float(step.state.tdm.state.V[0, 0]))
        assert math.isfinite(variances[-1])
    ff_numeric = evaluate_numerical(variances[0], variances[1])
    assert ff_numeric.evidence == EVIDENCE_NUMERICAL
    assert ff_numeric.proven_bound is None

    # Conditional update / feedback propagation requests are refused unless a
    # proof covering them exists; a linear weight scan is not such a proof.
    for flag in ("conditional_update", "feedback_propagation"):
        with pytest.raises(ApproximationRefused) as exc:
            decouple_state(
                state,
                GROUPS,
                W_SUM,
                policy=ApproximationPolicy(tolerance=1e9),
                context={flag: True},
            )
        assert exc.value.code == "conditional_feedback_unsupported"
        assert flag in exc.value.details["flags"]


def test_v12_real_feedforward_network_approximation_actual_error_and_bound() -> None:
    """Execute decouple_state/decouple_with_gates on a real feedforward TDM state.

    The network has two correlated kept modes plus a same-slot feedforward
    phase shifter driven by a homodyne readout.  The strict TDM step yields the
    reference covariance; the controlled approximation is applied to that
    actual network state and its reported actual_error/proven_bound are
    checked against an independent strict reference and unitary propagation.
    """
    from cvsim.gaussian.state import GaussianState
    from cvsim.symplectic import S_beamsplitter
    from cvsim.tdm import runtime
    from cvsim.tdm.compiler import compile_network
    from cvsim.tdm.config import RunConfig
    from cvsim.tdm.network import (
        Network,
        ReadoutRef,
        beamsplitter,
        homodyne,
        keep,
        phase_shifter,
        squeezed_source,
        vacuum_source,
    )
    from tests.tdm_helpers import wire

    def _network(gain: float) -> Network:
        instances = (
            squeezed_source("s0", 0.5, 0.0),
            squeezed_source("s1", 0.25, 0.3),
            beamsplitter("bs", 0.35, 0.1),
            vacuum_source("ysrc"),
            homodyne("hy", 0.0),
            phase_shifter(
                "ph",
                ReadoutRef(
                    instance="hy",
                    port="out",
                    gain=gain,
                    visible_after=0,
                    control_delay=0,
                    initial=0.2,
                ),
            ),
            keep("k0"),
            keep("k1"),
        )
        connections = (
            wire(("s0", "out"), ("bs", "in0")),
            wire(("s1", "out"), ("bs", "in1")),
            wire(("ysrc", "out"), ("hy", "in")),
            wire(("bs", "out0"), ("ph", "in")),
            wire(("ph", "out"), ("k0", "in")),
            wire(("bs", "out1"), ("k1", "in")),
        )
        return Network(instances=instances, connections=connections, name="ff-correlated")

    config = RunConfig(
        measurement_mode="sample",
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="full",
        seed=0,
        repeat=0,
    )
    plan = compile_network(_network(0.3))
    assert plan.feedforward, "network must contain a compiled feedforward binding"
    run_state = runtime.initialize(plan, config)
    state = runtime.step_slot(plan, run_state).state
    assert state.tdm.nmode == 2
    V = np.asarray(state.tdm.state.V, dtype=float)
    assert V.shape == (4, 4)
    assert abs(float(V[0, 2])) > 1e-3, "feedforward network state must have cross covariance"

    # Feedforward control actually affects the strict covariance.
    plan_zero = compile_network(_network(0.0))
    zero_state = runtime.step_slot(plan_zero, runtime.initialize(plan_zero, config)).state
    assert float(state.tdm.state.V[0, 0]) != pytest.approx(
        float(zero_state.tdm.state.V[0, 0]), abs=1e-9
    )

    gaussian = GaussianState(V=V.copy(), rbar=state.tdm.state.rbar.copy())
    policy = ApproximationPolicy(tolerance=1e9)
    weights = np.asarray([1.0, 0.5, 0.2, 0.1])
    outcome = decouple_state(gaussian, [[0], [1]], weights, policy=policy)
    report = outcome.report
    assert report.status == "approximated"
    assert report.evidence == EVIDENCE_BOUNDED
    assert report.nonzero_cross_blocks == 1
    strict_value = float(weights @ V @ weights)
    approx_value = float(weights @ outcome.final_state.V @ weights)
    actual_error = abs(strict_value - approx_value)
    assert actual_error > 0.0
    assert report.actual_error == pytest.approx(actual_error, abs=1e-12)
    assert report.proven_bound is not None
    assert actual_error <= report.proven_bound + 1e-12
    assert report.target_before == pytest.approx(strict_value, abs=1e-12)
    assert report.target_after == pytest.approx(approx_value, abs=1e-12)

    # Propagate the cut through an independent symplectic gate and check the
    # final target error against a strict reference.
    gate = S_beamsplitter(2, 0, 1, 0.2, 0.05)
    final_weights = np.asarray([0.4, -0.3, 0.2, 0.1])
    gated = decouple_with_gates(gaussian, [[0], [1]], [gate], final_weights, policy=policy)
    gated_report = gated.report
    strict_final = float(final_weights @ (gate @ V @ gate.T) @ final_weights)
    approx_final = float(final_weights @ gated.final_state.V @ final_weights)
    final_error = abs(strict_final - approx_final)
    assert gated_report.status == "approximated"
    assert gated_report.actual_error == pytest.approx(final_error, abs=1e-12)
    assert gated_report.proven_bound is not None
    assert final_error <= gated_report.proven_bound + 1e-12
    assert final_error > 0.0
