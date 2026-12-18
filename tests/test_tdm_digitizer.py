from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from cvsim.tdm.digitizer import (
    AdcSpec,
    Calibration,
    DigitizerError,
    digitize,
    extract_windows,
)
from cvsim.tdm.response import ResponsePlan, advance_response, initialize_response
from cvsim.tdm.timebase import SampleClock

FIXTURE = Path(__file__).parent / "fixtures" / "p5" / "adc_vectors.json"


class _Block:
    """Minimal mapping block for digitize (avoids constructing a ResponseBlock)."""

    def __init__(self, values: np.ndarray, start: int = 0) -> None:
        self.values = values
        self.indices = np.arange(start, start + len(values))


def test_adc_edges_and_missing() -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    adc = AdcSpec(**fixture["adc"])
    clock = SampleClock("adc", 1e-9)
    block = _Block(np.asarray(fixture["voltages"], dtype=float))
    samples = digitize(block, clock, adc)
    assert samples.codes.tolist() == fixture["expected_codes"]
    assert samples.saturated.tolist() == fixture["expected_saturated"]
    # 1 V clamps to last code and is saturated; -1 V is code 0 not saturated.
    assert samples.codes[-1] == 3 and samples.saturated[-1]
    assert samples.codes[0] == 0 and not samples.saturated[0]
    # Missing sample never defaults to zero.
    clock_miss = SampleClock("adc", 1e-9, missing=(2,))
    s_miss = digitize(block, clock_miss, adc)
    assert s_miss.missing[2]
    assert s_miss.codes[2] == -1
    assert math.isnan(s_miss.analog_v[2])
    assert math.isnan(s_miss.observation_v[2])
    # Code-center reconstruction is explicitly quantized.
    rebuilt = s_miss.reconstructed_voltages()
    assert np.isnan(rebuilt[2])
    assert abs(rebuilt[3] - 0.75) < 1e-12  # code 3 center in [-1,1)
    # Out of range below vmin clamps to code 0 and saturated.
    low = digitize(np.array([-1.5]), clock, adc)
    assert low.codes[0] == 0 and low.saturated[0]
    # Explicit device codebook must be declared and thresholds validated.
    with pytest.raises(DigitizerError):
        AdcSpec(bits=2, vmin=-1.0, vmax=1.0, encoding="explicit_device_codebook")
    dev = AdcSpec(
        bits=2,
        vmin=-1.0,
        vmax=1.0,
        encoding="explicit_device_codebook",
        thresholds=(-1.0, -0.5, 0.0, 0.5, 1.0),
    )
    s_dev = digitize(np.array([-1.0, -0.5, 0.0, 0.5, 1.0]), clock, dev)
    assert s_dev.codes.tolist() == [0, 1, 2, 3, 3]
    assert s_dev.saturated.tolist() == [False, False, False, False, True]
    # 40-point aligned block and non-integer ratio clocks.
    big = np.zeros(40)
    g40 = digitize(_Block(big), clock, adc)
    assert g40.n_samples == 40
    assert g40.indices[0] == 0 and g40.indices[-1] == 39
    # ADC field whitelist rejects unknown fields.
    with pytest.raises(DigitizerError):
        digitize(block, clock, {"bits": 2, "vmin": -1, "vmax": 1, "foo": 1})


def test_jitter_uses_actual_timestamps() -> None:
    adc = AdcSpec(bits=8, vmin=-2.0, vmax=2.0)
    base_clock = SampleClock("adc", 1e-9)
    jitter_clock = SampleClock("adc", 1e-9, jitter={1: 0.4e-9}, source="measured")
    values = np.arange(4, dtype=float) * 0.25  # ramp v(t)=0.25*t(ns) roughly
    s_nom = digitize(_Block(values), base_clock, adc)
    s_jit = digitize(_Block(values), jitter_clock, adc)
    np.testing.assert_allclose(s_jit.actual_times, [0.0, 1.4e-9, 2e-9, 3e-9])
    np.testing.assert_allclose(s_jit.nominal_times, [0.0, 1e-9, 2e-9, 3e-9])
    assert s_jit.jitter_source.endswith("jitter")
    assert s_nom.jitter_source == "none"
    cal = Calibration(
        lo_on=True,
        measured_vacuum_variance=0.25,
        normalization_constant=2.0,
        reference_plane="adc_input",
        version="cal-v1",
    )
    w = [{"start_s": 0.0, "stop_s": 4e-9, "name": "win"}]
    w_nom = extract_windows(s_nom, w, cal)
    w_jit = extract_windows(s_jit, w, cal)
    # Cell lengths differ when actual timestamps move: t=[0,1.4,2,3] ns gives
    # boundaries [0,0.7,1.7,2.5,4] ns.
    expected = np.array([0.7, 1.0, 0.8, 1.5]) / 4.0
    np.testing.assert_allclose(w_jit.weights[0], expected, atol=1e-12)
    # Nominal weights: boundaries [0,0.5,1.5,2.5,4] ns -> [0.5,1,1,1.5]/4.
    np.testing.assert_allclose(w_nom.weights[0], np.array([0.5, 1.0, 1.0, 1.5]) / 4.0, atol=1e-12)
    assert not np.isclose(w_jit.values[0], w_nom.values[0])

    # Filter -> sample -> extract preserves tone amplitude/phase on actual times.
    dt = 1e-9
    plan = ResponsePlan(kind="identity", dt=dt, dc_gain=1.0)
    state = initialize_response(plan, 1)
    t = np.arange(80) * dt
    f_tone = 5e6
    analog = 0.5 * np.cos(2 * math.pi * f_tone * t + 0.2)
    block = advance_response(plan, state, analog[:, None], until_s=80 * dt)
    samples = digitize(
        block, base_clock, AdcSpec(bits=16, vmin=-1.0, vmax=1.0), indices=np.arange(80)
    )
    # Regression on actual timestamps.
    design = np.column_stack(
        [
            np.cos(2 * math.pi * f_tone * samples.actual_times),
            np.sin(2 * math.pi * f_tone * samples.actual_times),
        ]
    )
    coef, *_ = np.linalg.lstsq(design, samples.observation_v, rcond=None)
    amp = math.hypot(*coef)
    phase = math.atan2(-coef[1], coef[0])
    assert abs(amp - 0.5) < 1e-3  # 16-bit quantization tolerance
    assert abs(phase - 0.2) < 5e-3


def test_overlap_is_not_independent() -> None:
    clock = SampleClock("adc", 1e-9)
    n = 12
    values = np.zeros(n, dtype=float)
    adc = AdcSpec(bits=12, vmin=-1.0, vmax=1.0)
    samples = digitize(_Block(values), clock, adc)
    windows = [
        {"start_s": 0.0, "stop_s": 4e-9, "name": "w0"},
        {"start_s": 2e-9, "stop_s": 6e-9, "name": "w1"},
        {"start_s": 8e-9, "stop_s": 10e-9, "name": "w2"},
    ]
    cal = Calibration(
        lo_on=True,
        measured_vacuum_variance=0.5,
        normalization_constant=1.0,
        version="cal-v1",
        min_samples=2,
    )
    block = extract_windows(samples, windows, cal)
    assert block.valid.all()
    assert block.triggers_control.all()
    assert block.exact_analog and not block.quantized
    # Overlapping windows share raw samples: nonzero cross covariance even for
    # independent vacuum samples.  W0 and W2 are disjoint.
    sigma = 0.5 * np.eye(n)
    cov = block.covariance(sigma)
    assert abs(cov[0, 1]) > 1e-4
    assert abs(cov[0, 2]) < 1e-15
    # Cross covariance equals C² W Σ Wᵀ explicitly.
    manual = block.normalization**2 * (block.weights @ sigma @ block.weights.T)
    np.testing.assert_allclose(cov, manual, atol=1e-14)
    # Same-weight calibration sets normalized vacuum variance to 1/2.
    w_only = extract_windows(
        samples,
        [windows[0]],
        Calibration(
            lo_on=True,
            measured_vacuum_variance=float(block.weights[0] @ sigma @ block.weights[0]),
            version="cal-v2",
        ),
    )
    var = w_only.covariance(sigma)[0, 0]
    assert abs(var - 0.5) < 1e-12

    # Missing, saturated, insufficient and invalid calibration -> invalid window,
    # never triggers control, never zero-filled.
    samples_missing = digitize(_Block(values), SampleClock("adc", 1e-9, missing=(3,)), adc)
    blk_miss = extract_windows(samples_missing, windows, cal)
    assert not blk_miss.valid[0] and blk_miss.reasons[0] == "missing_samples"
    assert not blk_miss.triggers_control[0]
    assert math.isnan(blk_miss.values[0])
    assert blk_miss.valid[2]  # disjoint window remains valid

    sat_values = values.copy()
    sat_values[3] = 2.0
    samples_sat = digitize(_Block(sat_values), clock, adc)
    blk_sat = extract_windows(samples_sat, windows, cal)
    assert not blk_sat.valid[0] and blk_sat.reasons[0] == "saturated_samples"
    assert not blk_sat.triggers_control[0]

    blk_insuff = extract_windows(samples, [{"start_s": 0.0, "stop_s": 0.5e-9}], cal)
    assert not blk_insuff.valid[0] and blk_insuff.reasons[0] == "insufficient_samples"

    blk_low_lo = extract_windows(
        samples,
        [windows[0]],
        Calibration(
            lo_on=False,
            measured_vacuum_variance=0.5,
            version="cal-v1",
        ),
    )
    assert not blk_low_lo.valid[0] and blk_low_lo.reasons[0] == "lo_off_for_vacuum_calibration"
    blk_zero = extract_windows(
        samples,
        [windows[0]],
        Calibration(
            lo_on=True,
            measured_vacuum_variance=0.1,
            dark_noise_var=0.1,
            subtract_dark=True,
            version="cal-v1",
        ),
    )
    assert not blk_zero.valid[0] and blk_zero.reasons[0] == "non_positive_calibration_denominator"
    assert blk_zero.unit == "invalid"
    blk_badcal = extract_windows(
        samples,
        [windows[0]],
        Calibration(
            lo_on=True,
            measured_vacuum_variance=0.5,
            valid=False,
            invalid_reason="stale_calibration",
        ),
    )
    assert not blk_badcal.valid[0] and blk_badcal.reasons[0] == "stale_calibration"

    # Quantized reconstruction is marked and differs from analog.
    analog_vals = np.linspace(-0.9, 0.9, n)
    s_analog = digitize(_Block(analog_vals), clock, adc)
    blk_a = extract_windows(s_analog, [windows[0]], cal)
    blk_q = extract_windows(s_analog, [windows[0]], cal, use_quantized=True)
    assert blk_q.quantized and not blk_q.exact_analog
    assert blk_a.exact_analog and not blk_a.quantized
    assert not np.isclose(blk_q.values[0], blk_a.values[0])
    # Re-extraction is deterministic and consumes no randomness.
    again = extract_windows(s_analog, [windows[0]], cal)
    np.testing.assert_array_equal(again.values, blk_a.values)
    np.testing.assert_array_equal(again.weights, blk_a.weights)


def _omega(n: int) -> np.ndarray:
    return np.block([[np.zeros((n, n)), np.eye(n)], [-np.eye(n), np.zeros((n, n))]])
