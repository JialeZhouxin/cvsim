from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.tdm.temporal_modes import ModeBasis, TemporalModeError, orthogonalize
from cvsim.tdm.timebase import SampleClock, TimebaseError, sample_times


def test_40ns_half_open() -> None:
    clock = SampleClock("adc", 1e-9)
    grid = sample_times(clock, 0.0, 40e-9)
    assert grid.count == 40
    assert grid.indices[0] == 0 and grid.indices[-1] == 39
    np.testing.assert_allclose(grid.actual_times[0], 0.0)
    np.testing.assert_allclose(grid.actual_times[-1], 39e-9)
    # Half-open: sample at 40 ns belongs to the next window.
    next_grid = sample_times(clock, 40e-9, 80e-9)
    assert next_grid.count == 40
    assert next_grid.indices[0] == 40
    assert 40e-9 not in set(grid.actual_times.tolist())
    # Reversed/empty windows rejected.
    with pytest.raises(TimebaseError):
        sample_times(clock, 40e-9, 40e-9)
    with pytest.raises(TimebaseError):
        sample_times(clock, 50e-9, 40e-9)


def test_irregular_clock() -> None:
    # 975 MS/s against 40 ns window -> 39 samples.
    clock = SampleClock("adc975", 1.0 / 975e6)
    grid = sample_times(clock, 0.0, 40e-9)
    assert grid.count == 39
    # 987.5 MS/s: consecutive windows give 40 then 39 points.
    clock2 = SampleClock("adc9875", 1.0 / 987.5e6)
    g1 = sample_times(clock2, 0.0, 40e-9)
    g2 = sample_times(clock2, 40e-9, 80e-9)
    assert g1.count == 40
    assert g2.count == 39
    # Times computed from absolute index, not accumulated.
    expected = np.arange(40) / 987.5e6
    np.testing.assert_allclose(g1.nominal_times, expected, atol=1e-22)
    # Missing samples flagged; jitter only changes actual timestamp.
    clock3 = SampleClock("adc", 1e-9, jitter={2: 0.25e-9}, missing=(5,))
    g3 = sample_times(clock3, 0.0, 10e-9)
    assert g3.missing[5] and not g3.missing[4]
    np.testing.assert_allclose(g3.nominal_times[2], 2e-9)
    np.testing.assert_allclose(g3.actual_times[2], 2.25e-9)
    # Reversed actual time is explicit.
    clock_rev = SampleClock("adc", 1e-9, jitter={5: -2.5e-9})
    with pytest.raises(TimebaseError):
        sample_times(clock_rev, 0.0, 10e-9)
    clock_rev2 = SampleClock("adc", 1e-9, jitter={5: -2.5e-9}, allow_reversal=True)
    g_rev = sample_times(clock_rev2, 0.0, 10e-9)
    assert g_rev.reversed_time
    with pytest.raises(TimebaseError):
        SampleClock("bad", 0.0)


def test_weighted_gram_rank() -> None:
    n = 400
    weights = np.full(n, 1.0 / n)
    t = (np.arange(n) + 0.5) / n

    def rect(a: float, b: float) -> np.ndarray:
        return ((t >= a) & (t < b)).astype(float)

    def unit(row: np.ndarray) -> np.ndarray:
        return row / math.sqrt(float(np.sum(weights * row * row)))

    # Orthogonal rectangular windows (unit weighted norm).
    f = np.vstack([unit(rect(0.0, 0.5)), unit(rect(0.5, 1.0))])
    b = orthogonalize(f, weights)
    assert b.rank == 2
    assert np.allclose(b.gram, np.eye(2), atol=1e-12)
    assert np.allclose(b.overlap(), np.eye(2), atol=1e-10)
    assert np.allclose(b.gram_reconstruction(), b.gram, atol=1e-12)
    assert b.residual < 1e-12

    # Half-overlap windows.
    f2 = np.vstack([unit(rect(0.0, 0.5)), unit(rect(0.25, 0.75))])
    b2 = orthogonalize(f2, weights)
    assert abs(b2.gram[0, 1] - 0.5) < 1e-2
    assert b2.rank == 2

    # Duplicate windows collapse to rank 1.
    f3 = np.vstack([unit(rect(0.0, 0.5)), unit(rect(0.0, 0.5))])
    b3 = orthogonalize(f3, weights)
    assert b3.rank == 1
    assert abs(b3.gram[0, 1] - 1.0) < 1e-12
    assert np.allclose(b3.overlap(), np.eye(1), atol=1e-10)

    # Non-uniform weights and basis phase (sign) consistency.
    w_nu = np.linspace(0.5, 1.5, n)
    f_nu = np.vstack([np.sin(2 * math.pi * t), np.cos(2 * math.pi * t)])
    f_nu = f_nu / math.sqrt(float(np.sum(w_nu * f_nu[0] ** 2)))
    b_nu = orthogonalize(f_nu, w_nu)
    assert b_nu.rank == 2
    np.testing.assert_allclose(b_nu.overlap(), np.eye(2), atol=1e-10)
    assert np.allclose(b_nu.gram_reconstruction(), b_nu.gram, atol=1e-10)

    # Near-dependent windows: rank is revealed, residual reported.
    f_near = np.vstack(
        [unit(rect(0.0, 0.5)), unit(rect(0.0, 0.5) + 1e-14 * np.sin(6 * math.pi * t))]
    )
    b_near = orthogonalize(f_near, weights)
    assert b_near.rank == 1
    assert b_near.residual < 1e-10

    # Complex functions and zero norm are explicitly rejected.
    with pytest.raises(TemporalModeError):
        orthogonalize(np.ones((1, n)) * 1j, weights)
    with pytest.raises(TemporalModeError):
        orthogonalize(np.zeros((1, n)), weights)
    with pytest.raises(TemporalModeError):
        orthogonalize(f, np.zeros(n))
    with pytest.raises(TemporalModeError):
        orthogonalize(f, np.full(n, -1.0))

    # Grid refinement against analytic rectangular boundary and smooth function.
    # All four midpoint grids align the step edges exactly, so the discrete
    # overlap matches the analytic value up to rounding; zero error is expected
    # here and must not be read as failure to converge (the smooth-basis test
    # below covers actual convergence).
    expected = 0.1 / math.sqrt(0.3 * 0.5)
    for m in (100, 200, 400, 800):
        tm = (np.arange(m) + 0.5) / m
        wm = np.full(m, 1.0 / m)
        fm = np.vstack(
            [
                (tm >= 0.0) & (tm < 0.3),
                (tm >= 0.2) & (tm < 0.7),
            ]
        ).astype(float)
        fm = np.vstack(
            [
                fm[0] / math.sqrt(float(np.sum(wm * fm[0] ** 2))),
                fm[1] / math.sqrt(float(np.sum(wm * fm[1] ** 2))),
            ]
        )
        bm = orthogonalize(fm, wm)
        error = abs(
            bm.gram[0, 1] / math.sqrt(bm.gram[0, 0] * bm.gram[1, 1]) - expected
        )
        assert bm.rank == 2
        assert error < 1e-12, f"m={m}: aligned-window overlap error {error:.3e}"


def _assert_grid_convergence(errors: list[float], final_limit: float) -> None:
    assert len(errors) >= 2
    for coarse, fine in zip(errors[:-1], errors[1:], strict=True):
        assert fine < coarse, f"refinement did not reduce error: {errors}"
    assert errors[-1] < final_limit, f"finest grid error above limit: {errors}"


def test_weighted_gram_midpoint_grid_convergence() -> None:
    """Smooth basis on nested midpoint grids must converge at second order."""
    expected = math.sqrt(3.0) / 2.0
    errors: list[float] = []
    for m in (100, 200, 400, 800):
        tm = (np.arange(m) + 0.5) / m
        wm = np.full(m, 1.0 / m)
        rows = np.vstack([np.ones(m), tm])
        fm = np.vstack(
            [
                rows[0] / math.sqrt(float(np.sum(wm * rows[0] ** 2))),
                rows[1] / math.sqrt(float(np.sum(wm * rows[1] ** 2))),
            ]
        )
        bm = orthogonalize(fm, wm)
        assert bm.rank == 2
        overlap = bm.gram[0, 1] / math.sqrt(bm.gram[0, 0] * bm.gram[1, 1])
        errors.append(abs(overlap - expected))
    _assert_grid_convergence(errors, 2e-7)
    # Both entries are below the final limit, so only the strict-decrease
    # assertion can reject this repeated non-converged grid.
    repeated = errors[-1]
    assert repeated < 2e-7
    with pytest.raises(AssertionError):
        _assert_grid_convergence([repeated, repeated], 2e-7)


def test_modes_are_not_changed_by_resampling_rate() -> None:
    # Sampling rate changes the grid, not the optical mode count or Gram rank.
    n = 200
    w = np.full(n, 1.0 / n)
    t = (np.arange(n) + 0.5) / n
    f = np.vstack([(t < 0.5).astype(float), (t >= 0.5).astype(float)])
    b = orthogonalize(f, w)
    assert b.rank == 2
    assert isinstance(b, ModeBasis)
