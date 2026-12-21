"""P8 independent references for TDM/engineering tests.

Everything here is intentionally implemented from scratch (complex amplitude
matrices, cell-weighted sample integration, handwritten delivery timetable and
fixed-angle coherent-state evolution).  Tests use these helpers instead of
calling the scheduler, engineering_run or window_control to generate expected
values.  All numbers are synthetic and only meant for software verification.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from typing import Any

import numpy as np

__all__ = [
    "adc_code_center",
    "adc_quantize_code",
    "cell_weighted_window",
    "complex_beamsplitter",
    "complex_phase",
    "control_law",
    "delivery_timetable",
    "fixed_phase_coherent_state",
    "homodyne_x_mean",
    "independent_window_weights",
    "strict_coherent_after_phase",
]


# ---------------------------------------------------------------------------
# Complex-amplitude optics (U = [[cos θ, e^{iφ} sin θ], [-e^{-iφ} sin θ, cos θ]])
# ---------------------------------------------------------------------------


def complex_phase(amplitude: complex, theta: float) -> complex:
    """Return ``e^{i theta} * amplitude`` using the TDM phase convention."""
    return complex(amplitude) * complex(math.cos(theta), math.sin(theta))


def complex_beamsplitter(
    a_in0: complex, a_in1: complex, theta: float, phi: float = 0.0
) -> tuple[complex, complex]:
    """Apply the two-mode beamsplitter to complex amplitudes."""
    c, s = math.cos(theta), math.sin(theta)
    eip = complex(math.cos(phi), math.sin(phi))
    out0 = c * complex(a_in0) + eip * s * complex(a_in1)
    out1 = -eip.conjugate() * s * complex(a_in0) + c * complex(a_in1)
    return out0, out1


def homodyne_x_mean(alpha: complex, theta: float = 0.0, phi: float = 0.0) -> float:
    """Mean of ``x_phi = x cosφ + p sinφ`` for coherent ``|α e^{iθ}⟩``.

    Uses ``⟨x⟩ = √2 Re β``, ``⟨p⟩ = √2 Im β`` (ħ=1, xxpp) with the phase
    convention ``a → e^{+iθ} a``.
    """
    beta = complex_phase(alpha, theta)
    return math.sqrt(2.0) * (beta.real * math.cos(phi) + beta.imag * math.sin(phi))


def fixed_phase_coherent_state(alpha: complex, theta: float = 0.0) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(rbar, V)`` of a coherent state after a fixed phase rotation.

    The phase rotation on ``(x, p)`` is
    ``x' = x cosθ - p sinθ``, ``p' = p cosθ + x sinθ``; a coherent state keeps
    ``V = I/2``.
    """
    x0 = math.sqrt(2.0) * complex(alpha).real
    p0 = math.sqrt(2.0) * complex(alpha).imag
    c, s = math.cos(theta), math.sin(theta)
    rbar = np.array([x0 * c - p0 * s, p0 * c + x0 * s], dtype=float)
    return rbar, 0.5 * np.eye(2)


def strict_coherent_after_phase(
    alpha: complex, theta: float = 0.0, loss_t: float = 1.0
) -> tuple[np.ndarray, np.ndarray]:
    """Strict no-control reference with optional pure loss ``T``.

    Loss multiplies the amplitude by ``√T`` and adds vacuum ``(1−T)/2`` to
    each quadrature variance; for a coherent state the covariance remains
    ``I/2``.
    """
    if not (0.0 <= loss_t <= 1.0):
        raise ValueError("loss_t must be in [0, 1]")
    rbar, _ = fixed_phase_coherent_state(complex(alpha) * math.sqrt(loss_t), theta)
    return rbar, 0.5 * np.eye(2)


# ---------------------------------------------------------------------------
# Sample weighting, ADC reconstruction and window values
# ---------------------------------------------------------------------------


def adc_code_center(code: int, vmin: float, vmax: float, bits: int) -> float:
    """Equal-width code-center voltage for an ADC code."""
    n_codes = 1 << bits
    return vmin + (int(code) + 0.5) * (vmax - vmin) / n_codes


def adc_quantize_code(value: float, vmin: float, vmax: float, bits: int) -> tuple[int, bool]:
    """Return ``(code, saturated)`` for the synthetic equal-width ADC."""
    n_codes = 1 << bits
    lsb = (vmax - vmin) / n_codes
    saturated = value < vmin or value >= vmax
    idx = math.floor((value - vmin) / lsb)
    return max(0, min(n_codes - 1, idx)), saturated


def independent_window_weights(
    actual_times: Sequence[float], start_s: float, stop_s: float
) -> list[tuple[int, float]]:
    """Return ``[(sample_position, weight), ...]`` for a rectangular window.

    Cell boundaries are the aperture edges plus midpoints between consecutive
    in-window samples; each cell contributes its length / aperture duration.
    """
    if stop_s <= start_s:
        raise ValueError("window must satisfy stop_s > start_s")
    inside = [pos for pos, t in enumerate(actual_times) if start_s <= float(t) < stop_s]
    if not inside:
        return []
    times = [float(actual_times[pos]) for pos in inside]
    edges = [float(start_s)]
    for left, right in zip(times[:-1], times[1:], strict=True):
        edges.append(0.5 * (left + right))
    edges.append(float(stop_s))
    duration = float(stop_s) - float(start_s)
    return [
        (pos, (edges[i + 1] - edges[i]) / duration)
        for i, pos in enumerate(inside)
        if edges[i + 1] != edges[i]
    ]


def cell_weighted_window(
    actual_times: Sequence[float],
    values: Sequence[float],
    start_s: float,
    stop_s: float,
    *,
    normalization: float = 1.0,
) -> float:
    """Independent ``C * W @ v`` window integral."""
    total = 0.0
    for pos, weight in independent_window_weights(actual_times, start_s, stop_s):
        total += weight * float(values[pos])
    return float(normalization) * total


def control_law(window_value: float, gain: float, offset: float) -> float:
    """Linear control ``gain * window + offset`` (radians for phase)."""
    return float(gain) * float(window_value) + float(offset)


# ---------------------------------------------------------------------------
# Handwritten delivery timetable (whole-slot packet delivery)
# ---------------------------------------------------------------------------


def delivery_timetable(
    *,
    source_slot: int,
    slot_period_s: float,
    last_dependent_sample_s: float,
    adc_delay_s: float,
    chain_delay_s: float,
    control_delay_s: float,
) -> dict[str, Any]:
    """Handwritten timetable for one window packet.

    Completion time is the later of the slot end and the last dependent sample
    actual time, then ADC latency and receiver-chain latency are each added
    once.  The earliest effective time adds control and driver latency; the
    first whole-slot consumer is the first slot boundary strictly later than
    the source slot and not earlier than the earliest effective time.
    """
    slot_end_s = (int(source_slot) + 1) * float(slot_period_s)
    measured_s = max(slot_end_s, float(last_dependent_sample_s))
    available_s = measured_s + float(adc_delay_s) + float(chain_delay_s)
    earliest_s = available_s + float(control_delay_s)
    eps = 1e-18
    slot = int(source_slot) + 1
    while slot * float(slot_period_s) < earliest_s - eps:
        slot += 1
    return {
        "slot_end_s": slot_end_s,
        "measured_s": measured_s,
        "available_s": available_s,
        "earliest_effective_s": earliest_s,
        "target_slot": slot,
        "target_slot_start_s": slot * float(slot_period_s),
    }


def first_due_time(events: Iterable[dict[str, Any]], at_s: float) -> list[dict[str, Any]]:
    """Return events with ``available_s <= at_s`` preserving input order."""
    return [dict(ev) for ev in events if float(ev["available_s"]) <= float(at_s) + 1e-18]
