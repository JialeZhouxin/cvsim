from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.gaussian.gates import two_mode_squeeze
from cvsim.gaussian.observables import homodyne_condition
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.visible import (
    InconsistentObservationError,
    condition_visible,
    predict_visible,
    visible_full_variance,
)


def _tmsv() -> GaussianState:
    return two_mode_squeeze(GaussianState.vacuum(2), 0.6, 0, 1)


def _x_transform(nmode: int, mode: int, R: float) -> dict:
    H = np.zeros((1, 2 * nmode))
    H[0, mode] = 1.0
    return {"H": H, "R": np.array([[R]]), "output_ids": ["x0"], "output_available_s": [40e-9]}


EXPECTED = {
    1.0: (0.333461842804862, 0.276143077139102, 0.905327783662187),
    0.5: (0.214819826799214, 0.500000000000000, 0.905327783662187),
    1e-9: (6.037845416754078e-10, 0.905327782522950, 0.905327783662187),
}


def test_visible_three_efficiencies() -> None:
    state = _tmsv()
    reading = 0.4
    m2 = 2 * state.nmode
    b_x = 1  # mode 1 x index in xxpp (modes: x0, x1, p0, p1)
    for eta, (exp_mean, exp_var, exp_total) in EXPECTED.items():
        R = 0.0 if eta == 1.0 else (1.0 - eta) / (2.0 * eta)
        vis = predict_visible(state, _x_transform(state.nmode, 0, R))
        # Before delivery the unmeasured mode is unchanged.
        assert abs(vis.cov[b_x, b_x] - 0.905327783662187) < 1e-12
        post = condition_visible(
            vis,
            {"id": "rec", "y_index": 0, "value": reading, "available_s": 40e-9},
            cutoff_s=40e-9,
        )
        mean_b = post.mean[b_x]
        var_b = post.cov[b_x, b_x]
        fv = visible_full_variance(vis, post, b_x)
        assert abs(mean_b - exp_mean) < max(1e-12, 1e-9 * abs(exp_mean))
        assert abs(var_b - exp_var) < 1e-10
        assert abs(fv["total_var"] - exp_total) < 1e-12
        assert abs(fv["conditional_var"] + fv["explained_var"] - fv["prior_var"]) < 1e-14
        # Variance reduction equals analytic D S^{-1} D^T.
        D = vis.cov[b_x, m2]
        S = vis.cov[m2, m2]
        assert abs(fv["explained_var"] - D * D / S) < 1e-12 * max(1.0, S)

        # Reference path 1: loss channel then ideal homodyne at detection plane.
        from cvsim.gaussian.channels import loss

        if eta > 0:
            lossy = loss(state, eta, mode=0)
            cond1 = homodyne_condition(lossy, 0, 0.0, reading * math.sqrt(eta))
            var_ref1 = float(cond1.V[b_x, b_x])
            mean_ref1 = float(cond1.rbar[b_x])
            # Reference path 2: input-plane equivalent noise R.
            assert abs(var_b - var_ref1) < 1e-10
            assert abs(mean_b - mean_ref1) < max(1e-12, 1e-8 * abs(mean_ref1))
            # The two paths must not be stacked: stacking the loss and R would
            # give a strictly larger variance.
            eta_stacked = eta
            R_stacked = (1.0 - eta_stacked) / (2.0 * eta_stacked)
            vis_stack = predict_visible(state, _x_transform(state.nmode, 0, R_stacked))
            post_stack = condition_visible(
                vis_stack,
                {"id": "rec", "y_index": 0, "value": reading, "available_s": 40e-9},
                cutoff_s=40e-9,
            )
            assert post_stack.cov[b_x, b_x] <= var_b + 1e-12

    # eta = 0 is no information, no division by zero.
    vis0 = predict_visible(state, _x_transform(state.nmode, 0, float("inf")))
    post0 = condition_visible(
        vis0,
        {"id": "rec0", "y_index": 0, "value": 0.4, "available_s": 40e-9},
        cutoff_s=40e-9,
    )
    np.testing.assert_allclose(post0.cov, vis0.cov, atol=0.0)
    np.testing.assert_allclose(post0.mean, vis0.mean, atol=0.0)
    assert post0.status == "available"


def test_information_cutoff() -> None:
    state = _tmsv()
    # Two outputs: mode 0 x and mode 0 p, available at 40 ns and 80 ns.
    H = np.zeros((2, 4))
    H[0, 0] = 1.0
    H[1, 2] = 1.0
    transform = {
        "H": H,
        "R": 0.1 * np.eye(2),
        "output_ids": ["ax", "ap"],
        "output_available_s": [40e-9, 80e-9],
    }
    vis = predict_visible(state, transform)
    records = [
        {"id": "ax", "y_index": 0, "value": 0.3, "available_s": 40e-9},
        {"id": "ap", "y_index": 1, "value": -0.7, "available_s": 80e-9},
    ]
    early = condition_visible(vis, records, cutoff_s=40e-9)
    # Future record (80 ns) not used.
    assert len(early.delivered) == 1
    early_alt = condition_visible(
        vis,
        [records[0], {"id": "ap", "y_index": 1, "value": 5.0, "available_s": 80e-9}],
        cutoff_s=40e-9,
    )
    np.testing.assert_allclose(early.cov, early_alt.cov, atol=0.0)
    np.testing.assert_allclose(early.mean, early_alt.mean, atol=0.0)
    # Changing future sample does not change past control.
    late = condition_visible(early, records[1], cutoff_s=80e-9)
    late_alt = condition_visible(
        early,
        early_alt.delivered and {"id": "ap", "y_index": 1, "value": 5.0, "available_s": 80e-9},
        cutoff_s=80e-9,
    )
    assert abs(late.output_mean()[1] - late_alt.output_mean()[1]) > 1e-3
    # Delayed delivery: available time later than measurement cutoff.
    delayed = dict(records[0], available_s=100e-9)
    none = condition_visible(vis, delayed, cutoff_s=50e-9)
    assert len(none.delivered) == 0
    np.testing.assert_allclose(none.cov, vis.cov, atol=0.0)


def test_duplicate_and_inconsistent_observations() -> None:
    state = _tmsv()
    # Two overlapping windows over the same quantum modes plus raw points:
    # y = H x + noise with correlated noise, all in joint state.
    H = np.array([[1.0, 0.0, 0.0, 0.0], [0.5, 0.5, 0.0, 0.0]])
    R = np.array([[0.2, 0.05], [0.05, 0.3]])
    vis = predict_visible(
        state,
        {
            "H": H,
            "R": R,
            "output_ids": ["w0", "w1"],
            "output_available_s": [1e-9, 1e-9],
        },
    )
    rec0 = {"id": "w0", "y_index": 0, "value": 0.25, "available_s": 1e-9}
    rec1 = {"id": "w1", "y_index": 1, "value": -0.1, "available_s": 1e-9}
    # Sequential updates equal one joint update.
    seq = condition_visible(vis, [rec0, rec1], cutoff_s=1e-9)
    joint = condition_visible(vis, [rec0, rec1], cutoff_s=1e-9)
    np.testing.assert_allclose(seq.mean, joint.mean, atol=1e-13)
    np.testing.assert_allclose(seq.cov, joint.cov, atol=1e-13)
    # Exact duplicate id: no extra shrink.
    dup = condition_visible(seq, [rec0, rec0], cutoff_s=1e-9)
    np.testing.assert_allclose(dup.cov, seq.cov, atol=0.0)
    np.testing.assert_allclose(dup.mean, seq.mean, atol=0.0)
    # Same observation with a new id and identical value: dependent consistent,
    # no new covariance shrink.
    same_val = dict(rec0, id="w0-copy")
    again = condition_visible(seq, same_val, cutoff_s=1e-9)
    np.testing.assert_allclose(again.cov, seq.cov, atol=1e-10)
    np.testing.assert_allclose(again.mean, seq.mean, atol=1e-10)
    assert again.delivered[-1]["information_rank"] == 0
    # Inconsistent singular observation raises.
    bad = dict(rec0, id="w0-bad", value=1.0)
    with pytest.raises(InconsistentObservationError):
        condition_visible(seq, bad, cutoff_s=1e-9)

    # Correlated electronic noise: D=Cov(B,y), S=Cov(y) used directly, not HVH^T+R.
    vis_n = predict_visible(
        state,
        {
            "H": H,
            "R": R,
            "output_ids": ["w0", "w1"],
            "output_available_s": [1.0, 1.0],
            "correlated_noise": True,
        },
    )
    post_n = condition_visible(vis_n, [rec0], cutoff_s=1.0)
    m2 = 4
    D = vis_n.cov[:, m2]
    S = vis_n.cov[m2, m2]
    expected_mean = vis_n.mean + D * ((0.25 - vis_n.mean[m2]) / S)
    np.testing.assert_allclose(post_n.mean, expected_mean, atol=1e-12)


def test_nonlinear_posterior_unavailable() -> None:
    state = _tmsv()
    vis = predict_visible(state, _x_transform(state.nmode, 0, 0.1))
    good = condition_visible(
        vis,
        {"id": "lin", "y_index": 0, "value": 0.4, "available_s": 10e-9},
        cutoff_s=10e-9,
    )
    quant = condition_visible(
        good,
        {"id": "adc", "y_index": 0, "value": 0.4, "available_s": 20e-9, "quantized": True},
        cutoff_s=20e-9,
    )
    assert quant.status == "posterior_unavailable"
    assert "quantization" in quant.reason
    assert quant.last_available_s == 10e-9
    # State not updated by the nonlinear record.
    np.testing.assert_allclose(quant.cov, good.cov, atol=0.0)
    np.testing.assert_allclose(quant.mean, good.mean, atol=0.0)
    # Saturation also unavailable.
    sat = condition_visible(
        vis,
        {"id": "adc2", "y_index": 0, "value": 1.0, "available_s": 20e-9, "saturated": True},
        cutoff_s=20e-9,
    )
    assert sat.status == "posterior_unavailable" and "saturation" in sat.reason
    # Subsequent linear record cannot silently resume exact updates.
    after = condition_visible(
        quant,
        {"id": "lin2", "y_index": 0, "value": 0.9, "available_s": 30e-9},
        cutoff_s=30e-9,
    )
    assert after.status == "posterior_unavailable"
    np.testing.assert_allclose(after.cov, good.cov, atol=0.0)
    # Hidden random LO phase in transform makes posterior unavailable from start.
    drift = predict_visible(state, {**_x_transform(state.nmode, 0, 0.1), "phase_drift": True})
    assert drift.status == "posterior_unavailable"
    assert "phase" in drift.reason
    assert drift.last_available_s is None
