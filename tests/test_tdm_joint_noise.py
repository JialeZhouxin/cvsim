"""P9 Task C tests: shared-source correlated-memory joint noise model.

All numbers are synthetic software-verification fixtures (units: s, normalized/V).
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from tests.p9_reference import (
    direct_filter_toeplitz,
    shared_memory_joint_covariance,
    single_pole_impulse,
)


def test_two_channel_shared_ar1_covariance_and_sample_consistency() -> None:
    """Two channels sharing unit-variance AR(1) (rho=0.5), couplings (1, -2): cross cov -2 / -1."""
    from cvsim.tdm.joint_noise import (
        JointNoiseError,
        JointNoiseSourceSpec,
        advance_joint_noise,
        initialize_joint_noise,
    )

    ref_dt = 1e-9
    src = JointNoiseSourceSpec(
        source_id="lo_mem",
        variance=1.0,
        rho_ref=0.5,
        ref_dt_s=ref_dt,
        unit="V",
        noise_class="input_noise",
        couplings={"chA": 1.0, "chB": -2.0},
        independent_vars={"chA": 0.25, "chB": 0.5},
    )
    times = [0.0, 1e-9, 2e-9, 3e-9]
    state0 = initialize_joint_noise([src], seed=123, repeat=0)
    blk = advance_joint_noise(state0, times_s={"chA": times, "chB": times}, source_ids=("lo_mem",))

    ref_cov = shared_memory_joint_covariance(
        [times, times],
        [1.0, -2.0],
        source_var=1.0,
        rho_ref=0.5,
        ref_dt_s=ref_dt,
        indep_vars=[0.25, 0.5],
    )
    assert np.allclose(blk.covariance, ref_cov, atol=1e-13)
    # Explicit plan checkpoints: same-time cross cov = -2, one-step lag cross cov = -1.
    n = len(times)
    assert math.isclose(blk.covariance[0, n + 0], -2.0, abs_tol=1e-13)
    assert math.isclose(blk.covariance[0, n + 1], -1.0, abs_tol=1e-13)
    assert math.isclose(blk.covariance[1, n + 0], -1.0, abs_tol=1e-13)

    # Channel-order permutation keeps the exact same physical samples per (channel, time).
    blk_rev = advance_joint_noise(
        state0, times_s={"chB": times, "chA": times}, source_ids=("lo_mem",)
    )
    assert np.allclose(blk.samples["chA"], blk_rev.samples["chA"], atol=1e-14)
    assert np.allclose(blk.samples["chB"], blk_rev.samples["chB"], atol=1e-14)

    # Chunk splitting + serialize/restore yields bit-compatible trajectories.
    s1 = advance_joint_noise(
        state0, times_s={"chA": times[:2], "chB": times[:2]}, source_ids=("lo_mem",)
    )
    restored = s1.state.from_dict(s1.state.to_dict())
    s2 = advance_joint_noise(
        restored, times_s={"chA": times[2:], "chB": times[2:]}, source_ids=("lo_mem",)
    )
    assert np.allclose(
        np.concatenate([s1.samples["chA"], s2.samples["chA"]]), blk.samples["chA"], atol=1e-13
    )
    assert np.allclose(
        np.concatenate([s1.samples["chB"], s2.samples["chB"]]), blk.samples["chB"], atol=1e-13
    )

    # Different sampling clocks on the two channels use true physical time differences.
    t_a = [0.0, 1e-9, 2e-9]
    t_b = [0.5e-9, 1.5e-9]
    blk_diff = advance_joint_noise(state0, times_s={"chA": t_a, "chB": t_b}, source_ids=("lo_mem",))
    ref_diff = shared_memory_joint_covariance(
        [t_a, t_b],
        [1.0, -2.0],
        source_var=1.0,
        rho_ref=0.5,
        ref_dt_s=ref_dt,
        indep_vars=[0.25, 0.5],
    )
    assert np.allclose(blk_diff.covariance, ref_diff, atol=1e-13)

    # Pre-declared Monte Carlo statistical check for cross covariance (N=1024, SE <= 0.16).
    n_mc = 1024
    cross_00 = np.empty(n_mc, dtype=float)
    cross_01 = np.empty(n_mc, dtype=float)
    for rep in range(n_mc):
        st = initialize_joint_noise([src], seed=7, repeat=rep)
        b = advance_joint_noise(
            st, times_s={"chA": [0.0, ref_dt], "chB": [0.0, ref_dt]}, source_ids=("lo_mem",)
        )
        cross_00[rep] = b.samples["chA"][0] * b.samples["chB"][0]
        cross_01[rep] = b.samples["chA"][0] * b.samples["chB"][1]
    se_00 = float(np.std(cross_00, ddof=1) / math.sqrt(n_mc))
    se_01 = float(np.std(cross_01, ddof=1) / math.sqrt(n_mc))
    assert abs(float(np.mean(cross_00)) - (-2.0)) <= 4.0 * se_00
    assert abs(float(np.mean(cross_01)) - (-1.0)) <= 4.0 * se_01

    # Conflicting source definitions, unstable rho, negative variance, unit mismatch rejected.
    with pytest.raises(JointNoiseError):
        JointNoiseSourceSpec(source_id="bad", variance=-1.0, rho_ref=0.5, ref_dt_s=ref_dt)
    with pytest.raises(JointNoiseError):
        JointNoiseSourceSpec(source_id="bad", variance=1.0, rho_ref=1.0, ref_dt_s=ref_dt)
    with pytest.raises(JointNoiseError):
        initialize_joint_noise(
            [
                src,
                JointNoiseSourceSpec(
                    source_id="lo_mem", variance=2.0, rho_ref=0.5, ref_dt_s=ref_dt, unit="V"
                ),
            ]
        )


def test_joint_noise_causal_filter_and_overlapping_windows() -> None:
    """Direct small-matrix convolution matches filtered + overlapping-window joint covariance."""
    from cvsim.tdm.joint_noise import (
        JointNoiseSourceSpec,
        advance_joint_noise,
        initialize_joint_noise,
        windowed_noise_covariance,
    )

    dt = 1e-9
    n = 6
    times = [i * dt for i in range(n)]
    src = JointNoiseSourceSpec(
        source_id="shared_el",
        variance=1.0,
        rho_ref=0.5,
        ref_dt_s=dt,
        unit="V",
        noise_class="readout_noise",
        couplings={"chA": 1.0, "chB": -2.0},
        independent_vars={"chA": 0.1, "chB": 0.2},
    )
    st = initialize_joint_noise([src], seed=9, repeat=0)
    blk = advance_joint_noise(st, times_s={"chA": times, "chB": times}, source_ids=("shared_el",))

    # Single-pole filter + overlapping windows [0,3), [2,5) on both channels.
    h = single_pole_impulse(fc_hz=120e6, dt_s=dt, n=n)
    H = direct_filter_toeplitz(h, n, n)
    W_ch = np.array(
        [
            [1 / 3, 1 / 3, 1 / 3, 0, 0, 0],
            [0, 0, 1 / 3, 1 / 3, 1 / 3, 0],
        ],
        dtype=float,
    )
    M_full = np.block([[W_ch @ H, np.zeros((2, n))], [np.zeros((2, n)), W_ch @ H]])
    expected_cov = M_full @ blk.covariance @ M_full.T
    got_cov = windowed_noise_covariance(
        blk.covariance,
        filter_matrices={"chA": H, "chB": H},
        window_weights={"chA": W_ch, "chB": W_ch},
        channel_order=("chA", "chB"),
    )
    assert np.allclose(got_cov, expected_cov, atol=1e-13)
    # Cross-slot overlapping windows share both AR(1) memory and filter tail.
    assert abs(got_cov[0, 1]) > 1e-3
    assert abs(got_cov[0, 2]) > 1e-3


def test_joint_noise_validation_and_error_paths() -> None:
    """Cover spec validation, negative rho async rejection, regression, unit mismatch and shape."""
    from cvsim.tdm.joint_noise import (
        JointNoiseError,
        JointNoiseSourceSpec,
        JointNoiseState,
        advance_joint_noise,
        initialize_joint_noise,
        windowed_noise_covariance,
    )

    for kwargs in (
        {"source_id": "", "variance": 1.0, "rho_ref": 0.5, "ref_dt_s": 1e-9},
        {"source_id": "s", "variance": 1.0, "rho_ref": 0.5, "ref_dt_s": 1e-9, "unit": ""},
        {"source_id": "s", "variance": 1.0, "rho_ref": 0.5, "ref_dt_s": 1e-9, "noise_class": "bad"},
        {"source_id": "s", "variance": float("nan"), "rho_ref": 0.5, "ref_dt_s": 1e-9},
        {"source_id": "s", "variance": 1.0, "rho_ref": 0.5, "ref_dt_s": 0.0},
        {
            "source_id": "s",
            "variance": 1.0,
            "rho_ref": 0.5,
            "ref_dt_s": 1e-9,
            "couplings": {"a": float("inf")},
        },
        {
            "source_id": "s",
            "variance": 1.0,
            "rho_ref": 0.5,
            "ref_dt_s": 1e-9,
            "independent_vars": {"a": -0.1},
        },
    ):
        with pytest.raises(JointNoiseError):
            JointNoiseSourceSpec(**kwargs)

    neg = JointNoiseSourceSpec(
        source_id="neg", variance=1.0, rho_ref=-0.5, ref_dt_s=1e-9, couplings={"a": 1.0}
    )
    assert math.isclose(neg.correlation(2e-9), 0.25, abs_tol=1e-13)
    with pytest.raises(JointNoiseError) as exc_async:
        neg.correlation(1.5e-9)
    assert exc_async.value.code == "invalid_rho_for_async_clock"

    with pytest.raises(JointNoiseError):
        JointNoiseState.from_dict({"version": "joint_noise_v999"})

    s1 = JointNoiseSourceSpec(
        source_id="s1", variance=1.0, rho_ref=0.5, ref_dt_s=1e-9, unit="V", couplings={"a": 1.0}
    )
    s2 = JointNoiseSourceSpec(
        source_id="s2", variance=1.0, rho_ref=0.5, ref_dt_s=1e-9, unit="A", couplings={"a": 1.0}
    )
    st = initialize_joint_noise([s1, s2], seed=1, repeat=0)
    with pytest.raises(JointNoiseError) as exc_u:
        advance_joint_noise(st, times_s={"a": [0.0]})
    assert exc_u.value.code == "incompatible_units"
    with pytest.raises(JointNoiseError):
        advance_joint_noise(st, times_s={"a": [0.0]}, source_ids=("unknown",))
    with pytest.raises(JointNoiseError):
        advance_joint_noise(st, times_s={"a": [float("nan")]}, source_ids=("s1",))

    blk0 = advance_joint_noise(st, times_s={"a": [2e-9]}, source_ids=("s1",))
    with pytest.raises(JointNoiseError) as exc_reg:
        advance_joint_noise(blk0.state, times_s={"a": [1e-9]}, source_ids=("s1",))
    assert exc_reg.value.code == "time_regression"

    # Re-requesting the exact last timestamp reuses the state cleanly (a=1).
    blk_same = advance_joint_noise(blk0.state, times_s={"a": [2e-9]}, source_ids=("s1",))
    assert np.allclose(blk_same.samples["a"], blk0.samples["a"], atol=1e-13)

    with pytest.raises(JointNoiseError):
        windowed_noise_covariance(
            np.eye(2),
            filter_matrices={"a": np.eye(3)},
            window_weights={"a": np.eye(3)},
            channel_order=("a",),
        )
