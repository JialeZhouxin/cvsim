"""P9 Task C tests: multi-slot streaming linear-Gaussian visible posterior.

All numbers are synthetic software-verification fixtures (xxpp, hbar=1).
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from tests.p9_reference import (
    architecture_91_variances,
    dense_gaussian_condition,
    tmsv_cov_xxpp,
)


def test_architecture_91_reproduction_and_total_variance() -> None:
    """r=0.6 TMSV, eta in {1, 0.5, 1e-9} -> 0.276143, 0.500000, 0.905328 + total variance."""
    from cvsim.tdm.stream_visible import (
        StreamTransition,
        advance_visible_stream,
        initialize_visible_stream,
    )

    ref = architecture_91_variances(0.6, (1.0, 0.5, 1e-9))
    V_tmsv = tmsv_cov_xxpp(0.6)
    prior_var = float(V_tmsv[1, 1])
    assert math.isclose(prior_var, 0.905328, abs_tol=1e-6)

    for eta, target in ((1.0, 0.276143), (0.5, 0.500000), (1e-9, 0.905328)):
        st0 = initialize_visible_stream(
            active_ids=("B_x", "B_p", "A_x", "A_p"),
            mean=np.zeros(4),
            cov=V_tmsv[np.ix_([1, 3, 0, 2], [1, 3, 0, 2])],
            cutoff_s=0.0,
        )
        noise_var = (1.0 - eta) / (2.0 * eta)
        # Transition exposes readout y_A = A_x + noise, then retires A_x/A_p once observed?
        # Keep A only until absorbed; compare before/after delivery.
        tr = StreamTransition(
            new_obs_ids=("yA",),
            obs_matrix=np.array([[0.0, 0.0, 1.0, 0.0]]),
            obs_noise_cov=np.array([[noise_var]]),
            obs_available_s=(10e-9,),
        )
        st_pre = advance_visible_stream(st0, tr, [], cutoff_s=5e-9)
        assert math.isclose(st_pre.variance("B_x"), prior_var, abs_tol=1e-12)
        st_post = advance_visible_stream(
            st_pre,
            None,
            [{"id": "rec_A", "obs_id": "yA", "value": 0.42, "available_s": 10e-9}],
            cutoff_s=10e-9,
        )
        cond_var = st_post.variance("B_x")
        assert math.isclose(cond_var, target, abs_tol=1e-6)
        assert math.isclose(cond_var, ref["by_eta"][eta]["conditional_var"], abs_tol=1e-12)
        # Total variance identity: Var(B) = Var(B|y) + Var(E[B|y]).
        explained = prior_var - cond_var
        assert math.isclose(cond_var + explained, prior_var, abs_tol=1e-12)
        assert math.isclose(explained, ref["by_eta"][eta]["explained_var"], abs_tol=1e-12)


def test_stream_matches_batch_at_each_cutoff() -> None:
    """Three-slot correlated B, q, filter memory, shared noise, delayed & duplicate records."""
    from cvsim.tdm.stream_visible import (
        StreamTransition,
        StreamVisibleError,
        advance_visible_stream,
        initialize_visible_stream,
    )

    # Full offline joint Gaussian model over:
    # B (residual mode), q0, q1, q2 (correlated modes), m_shared (memory AR(1) source).
    # Construct SPD covariance with cross-slot correlations and memory rho=0.5.
    rng = np.random.default_rng(2026)
    base_names = ("B", "q0", "q1", "q2", "mem0", "mem1", "mem2")
    raw = rng.normal(size=(7, 7))
    Sigma = raw @ raw.T + 0.5 * np.eye(7)
    mu = np.array([0.2, -0.3, 0.4, -0.1, 0.0, 0.0, 0.0])

    # Three delayed linear readouts with filter memory + shared noise:
    # y0 = 0.8*q0 + 0.5*mem0 + e0  (available 12 ns)
    # y1 = 0.3*q0 + 0.7*q1 - 1.0*mem1 + e1  (available 50 ns, arrives AFTER y2!)
    # y2 = 0.2*q1 + 0.9*q2 + 0.6*mem2 + e2  (available 35 ns)
    # y0_dup = y0 (duplicate window derived from the exact same underlying record -> rank 0!)
    # y0_win2 = 0.5 * y0 (linearly dependent second window from same sample)
    H = np.array(
        [
            [0.0, 0.8, 0.0, 0.0, 0.5, 0.0, 0.0],
            [0.0, 0.3, 0.7, 0.0, 0.0, -1.0, 0.0],
            [0.0, 0.0, 0.2, 0.9, 0.0, 0.0, 0.6],
            [0.0, 0.4, 0.0, 0.0, 0.25, 0.0, 0.0],
        ],
        dtype=float,
    )
    R = np.diag([0.15, 0.2, 0.1, 0.0])
    # Exact joint covariance of [base (7), y (4)] with y0_win2 = 0.5 * y0 (including its noise e0).
    F_y = np.array(
        [
            [1.0, 0.0, 0.0, 0.0],
            [0.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [0.5, 0.0, 0.0, 0.0],
        ],
        dtype=float,
    )
    mu_y = F_y @ (H @ mu)
    cov_zy = Sigma @ H.T @ F_y.T
    cov_yy = F_y @ (H @ Sigma @ H.T + np.diag([0.15, 0.2, 0.1, 0.0])) @ F_y.T
    full_mean = np.concatenate([mu, mu_y])
    full_cov = np.block([[Sigma, cov_zy], [cov_zy.T, cov_yy]])
    full_cov = 0.5 * (full_cov + full_cov.T)

    # Synthetic delivered observation values (fixed).
    y_vals = {"y0": 0.55, "y1": -0.25, "y2": 0.80, "y0_win2": 0.275}
    avail = {"y0": 12e-9, "y1": 50e-9, "y2": 35e-9, "y0_win2": 12e-9}

    st = initialize_visible_stream(active_ids=base_names, mean=mu, cov=Sigma, cutoff_s=0.0)
    # Introduce y0 and y0_win2 at slot 0 (with shared measurement noise dependence).
    tr0 = StreamTransition(
        new_obs_ids=("y0", "y0_win2"),
        obs_matrix=np.vstack([H[0], 0.5 * H[0]]),
        obs_noise_cov=np.array([[0.15, 0.075], [0.075, 0.0375]]),
        obs_available_s=(12e-9, 12e-9),
    )
    tr1 = StreamTransition(
        new_obs_ids=("y1",),
        obs_matrix=H[1:2],
        obs_noise_cov=R[1:2, 1:2],
        obs_available_s=(50e-9,),
    )
    tr2 = StreamTransition(
        new_obs_ids=("y2",),
        obs_matrix=H[2:3],
        obs_noise_cov=R[2:3, 2:3],
        obs_available_s=(35e-9,),
    )
    st = advance_visible_stream(st, tr0, [], cutoff_s=10e-9)
    st = advance_visible_stream(st, tr1, [], cutoff_s=20e-9)
    st = advance_visible_stream(st, tr2, [], cutoff_s=30e-9)

    # Before any delivery (cutoff 30 ns): B equals prior even if future y2=999 is passed!
    st_fut = advance_visible_stream(
        st,
        None,
        [{"id": "r2", "obs_id": "y2", "value": 999.0, "available_s": 35e-9}],
        cutoff_s=30e-9,
    )
    assert math.isclose(st_fut.mean_of("B"), mu[0], abs_tol=1e-13)
    assert math.isclose(st_fut.variance("B"), Sigma[0, 0], abs_tol=1e-13)

    # Cutoff 35 ns: y2 arrives out-of-order (before y1!).
    st = advance_visible_stream(
        st,
        None,
        [{"id": "r2", "obs_id": "y2", "value": y_vals["y2"], "available_s": avail["y2"]}],
        cutoff_s=35e-9,
    )
    ref_m, ref_c = dense_gaussian_condition(full_mean, full_cov, [9], [y_vals["y2"]])
    assert math.isclose(st.mean_of("B"), ref_m[0], abs_tol=1e-12)
    assert math.isclose(st.variance("B"), ref_c[0, 0], abs_tol=1e-12)

    # Cutoff 40 ns: y0 + duplicate y0 + linearly dependent y0_win2 (no double shrinkage!).
    st = advance_visible_stream(
        st,
        None,
        [
            {"id": "r0", "obs_id": "y0", "value": y_vals["y0"], "available_s": avail["y0"]},
            {"id": "r0", "obs_id": "y0", "value": y_vals["y0"], "available_s": avail["y0"]},
            {
                "id": "r0_w2",
                "obs_id": "y0_win2",
                "value": y_vals["y0_win2"],
                "available_s": avail["y0_win2"],
            },
        ],
        cutoff_s=40e-9,
    )
    ref_m2, ref_c2 = dense_gaussian_condition(
        full_mean, full_cov, [7, 9], [y_vals["y0"], y_vals["y2"]]
    )
    assert math.isclose(st.mean_of("B"), ref_m2[0], abs_tol=1e-12)
    assert math.isclose(st.variance("B"), ref_c2[0, 0], abs_tol=1e-12)

    # Contradictory duplicate window must be rejected!
    with pytest.raises(StreamVisibleError) as exc_inc:
        advance_visible_stream(
            st,
            None,
            [{"id": "r0_bad", "obs_id": "y0_win2", "value": 9.99, "available_s": 12e-9}],
            cutoff_s=45e-9,
        )
    assert exc_inc.value.code == "inconsistent_observation"

    # Cutoff 50 ns: late y1 arrives; retire q0..q2, mem0..mem2; check B matches full batch!
    st = advance_visible_stream(
        st,
        StreamTransition(retire_ids=("q0", "q1", "q2", "mem0", "mem1", "mem2")),
        [{"id": "r1", "obs_id": "y1", "value": y_vals["y1"], "available_s": avail["y1"]}],
        cutoff_s=50e-9,
    )
    ref_m3, ref_c3 = dense_gaussian_condition(
        full_mean, full_cov, [7, 8, 9], [y_vals["y0"], y_vals["y1"], y_vals["y2"]]
    )
    assert math.isclose(st.mean_of("B"), ref_m3[0], abs_tol=1e-12)
    assert math.isclose(st.variance("B"), ref_c3[0, 0], abs_tol=1e-12)
    # Retired variables are removed after absorbing their information.
    assert "q0" not in st.active_ids
    assert "y0" not in st.pending_obs_ids


def test_stream_unavailable_for_quantized_saturated_hidden_phase_and_missing() -> None:
    """Quantization, saturation, hidden phase drift and missingness -> posterior_unavailable."""
    from cvsim.tdm.stream_visible import (
        StreamTransition,
        advance_visible_stream,
        initialize_visible_stream,
    )

    V = tmsv_cov_xxpp(0.5)
    for flag in ("quantized", "saturated", "phase_drift", "lost_samples"):
        st0 = initialize_visible_stream(
            active_ids=("B", "A"), mean=np.zeros(2), cov=V[:2, :2], cutoff_s=0.0
        )
        tr = StreamTransition(
            new_obs_ids=("yA",),
            obs_matrix=np.array([[0.0, 1.0]]),
            obs_noise_cov=np.array([[0.1]]),
            obs_available_s=(5e-9,),
        )
        st1 = advance_visible_stream(st0, tr, [], cutoff_s=5e-9)
        st2 = advance_visible_stream(
            st1,
            None,
            [{"id": f"r_{flag}", "obs_id": "yA", "value": 0.1, "available_s": 5e-9, flag: True}],
            cutoff_s=10e-9,
        )
        assert st2.status == "posterior_unavailable"
        assert flag in st2.reason or len(st2.reason) > 0
        assert st2.last_available_s == 5e-9
        # Cannot silently report stale mean/variance as current posterior.
        assert st2.current_mean("B") is None
        assert st2.current_variance("B") is None


def test_stream_visible_roundtrip_dynamic_active_and_errors() -> None:
    """Cover to_dict/from_dict, new_active_ids, phase_drift, duplicate conflicts and validation."""
    from cvsim.tdm.stream_visible import (
        StreamTransition,
        StreamVisibleError,
        VisibleStreamState,
        advance_visible_stream,
        initialize_visible_stream,
    )

    st = initialize_visible_stream(active_ids=("B",), mean=np.array([0.2]), cov=np.array([[1.0]]))
    assert math.isclose(st.current_mean("B") or 0.0, 0.2, abs_tol=1e-13)
    assert math.isclose(st.current_variance("B") or 0.0, 1.0, abs_tol=1e-13)

    # Extend both pending obs and a new active variable while keeping cross-block valid.
    st = advance_visible_stream(
        st,
        StreamTransition(
            new_obs_ids=("yB",),
            obs_matrix=np.array([[1.0]]),
            obs_noise_cov=np.array([[0.5]]),
            obs_available_s=(5e-9,),
        ),
        [],
        cutoff_s=2e-9,
    )
    st = advance_visible_stream(
        st,
        StreamTransition(
            new_active_ids=("C",),
            new_active_mean=np.array([-0.1]),
            new_active_cov=np.array([[0.7]]),
        ),
        [],
        cutoff_s=3e-9,
    )
    assert st.active_ids == ("B", "C")
    assert st.pending_obs_ids == ("yB",)
    roundtrip = VisibleStreamState.from_dict(st.to_dict())
    assert np.allclose(roundtrip.cov, st.cov, atol=1e-13)

    # Consistent duplicate record id is idempotent; conflicting duplicate is rejected.
    st_obs = advance_visible_stream(
        roundtrip,
        None,
        [{"id": "r1", "obs_id": "yB", "value": 0.4, "available_s": 5e-9}],
        cutoff_s=5e-9,
    )
    st_idem = advance_visible_stream(
        st_obs,
        None,
        [{"id": "r1", "obs_id": "yB", "value": 0.4, "available_s": 5e-9}],
        cutoff_s=6e-9,
    )
    assert np.allclose(st_idem.cov, st_obs.cov, atol=1e-13)
    with pytest.raises(StreamVisibleError) as exc_conf:
        advance_visible_stream(
            st_obs,
            None,
            [{"id": "r1", "obs_id": "yB", "value": 9.9, "available_s": 5e-9}],
            cutoff_s=6e-9,
        )
    assert exc_conf.value.code == "inconsistent_observation"

    # phase_drift transition marks unavailable; subsequent deliveries only log metadata.
    st_pd = advance_visible_stream(
        st,
        StreamTransition(phase_drift=True),
        [],
        cutoff_s=4e-9,
    )
    assert st_pd.status == "posterior_unavailable"
    st_pd2 = advance_visible_stream(
        st_pd,
        None,
        [{"id": "after", "obs_id": "yB", "value": 0.1, "available_s": 5e-9}],
        cutoff_s=10e-9,
    )
    assert st_pd2.status == "posterior_unavailable"
    assert any(entry["id"] == "after" for entry in st_pd2.delivered_log)

    # Error checks for serialization & initialization.
    with pytest.raises(StreamVisibleError):
        VisibleStreamState.from_dict({"version": "bad"})
    bad = st.to_dict()
    bad["mean"] = [0.0]
    with pytest.raises(StreamVisibleError):
        VisibleStreamState.from_dict(bad)
    with pytest.raises(StreamVisibleError):
        initialize_visible_stream(active_ids=("x", "x"), mean=np.zeros(2), cov=np.eye(2))
    with pytest.raises(StreamVisibleError):
        initialize_visible_stream(active_ids=("x",), mean=np.zeros(1), cov=np.array([[-1.0]]))
    with pytest.raises(StreamVisibleError):
        advance_visible_stream(st, None, [], cutoff_s=float("nan"))
    with pytest.raises(StreamVisibleError):
        advance_visible_stream(
            st,
            StreamTransition(new_obs_ids=("bad",), obs_matrix=None),
            [],
            cutoff_s=5e-9,
        )
    with pytest.raises(StreamVisibleError):
        advance_visible_stream(
            st,
            None,
            [{"id": "m", "value": 1.0, "available_s": 1e-9}],
            cutoff_s=5e-9,
        )
    with pytest.raises(StreamVisibleError):
        advance_visible_stream(
            st,
            None,
            [{"id": "u", "obs_id": "missing_obs", "value": 1.0, "available_s": 1e-9}],
            cutoff_s=5e-9,
        )
