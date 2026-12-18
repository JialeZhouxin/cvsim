from __future__ import annotations

import math

import numpy as np
from scipy import stats

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    advance_engineering,
    initialize_engineering_state,
)

PERIOD = 40e-9
N = 1024
ALPHA = 0.01


def _sample_variance(state: GaussianState, seeds: range, kind: str, r: float = 0.0) -> np.ndarray:
    values = np.empty(len(seeds), dtype=float)
    for i, seed in enumerate(seeds):
        plan = EngineeringRunPlan(
            slot_period_s=PERIOD,
            delivery_latency_s=3e-9,
            control_latency_s=7e-9,
            control_enabled=False,
            seed=int(seed),
            repeat=0,
            device="hd",
            initial_inputs={0: state},
        )
        step0 = advance_engineering(plan, initialize_engineering_state(plan))
        values[i] = step0.state.internal_samples[0]["value"]
    return values


def _chi_square_interval(sample_var: float, n: int, alpha_two_sided: float) -> tuple[float, float]:
    df = n - 1
    lower = df * sample_var / stats.chi2.ppf(1.0 - alpha_two_sided / 2.0, df)
    upper = df * sample_var / stats.chi2.ppf(alpha_two_sided / 2.0, df)
    return float(lower), float(upper)


def test_engineering_statistics_predeclared() -> None:
    alpha_each = ALPHA / 2.0  # Bonferroni for two statistics
    # 1) Vacuum normalized variance = 0.5.
    vacuum = GaussianState.vacuum(1)
    vals_vac_main = _sample_variance(vacuum, range(1000, 1000 + N), "vacuum")
    s_vac = float(np.var(vals_vac_main, ddof=1))
    lo, hi = _chi_square_interval(s_vac, N, alpha_each)
    assert lo <= 0.5 <= hi, f"vacuum variance {s_vac} interval [{lo}, {hi}] misses 0.5"

    # 2) Squeezed x variance = 0.5 * exp(-2r), r = 0.3.
    r = 0.3
    squeezed = GaussianState.squeezed(r, 0.0)
    expected_sq = 0.5 * math.exp(-2 * r)
    vals_sq_main = _sample_variance(squeezed, range(1000, 1000 + N), "squeezed", r)
    s_sq = float(np.var(vals_sq_main, ddof=1))
    lo2, hi2 = _chi_square_interval(s_sq, N, alpha_each)
    assert lo2 <= expected_sq <= hi2, (
        f"squeezed variance {s_sq} interval [{lo2}, {hi2}] misses {expected_sq}"
    )

    # Independent replication on a disjoint seed range (no reseed hunting).
    vals_vac_rep = _sample_variance(vacuum, range(5000, 5000 + N), "vacuum")
    s_vac_rep = float(np.var(vals_vac_rep, ddof=1))
    lo_r, hi_r = _chi_square_interval(s_vac_rep, N, alpha_each)
    assert lo_r <= 0.5 <= hi_r
    vals_sq_rep = _sample_variance(squeezed, range(5000, 5000 + N), "squeezed", r)
    s_sq_rep = float(np.var(vals_sq_rep, ddof=1))
    lo_sr, hi_sr = _chi_square_interval(s_sq_rep, N, alpha_each)
    assert lo_sr <= expected_sq <= hi_sr
    # Report values (printed for baseline evidence).
    print(
        "P5_STATS",
        {
            "N": N,
            "alpha_each": alpha_each,
            "vacuum_main": {"mean": float(np.mean(vals_vac_main)), "var": s_vac, "ci": [lo, hi]},
            "vacuum_replicate": {
                "mean": float(np.mean(vals_vac_rep)),
                "var": s_vac_rep,
                "ci": [lo_r, hi_r],
            },
            "squeezed_main": {"mean": float(np.mean(vals_sq_main)), "var": s_sq, "ci": [lo2, hi2]},
            "squeezed_replicate": {
                "mean": float(np.mean(vals_sq_rep)),
                "var": s_sq_rep,
                "ci": [lo_sr, hi_sr],
            },
            "expected_squeezed_var": expected_sq,
        },
    )
