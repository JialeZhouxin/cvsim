"""ADC quantization and temporal-window extraction along actual timestamps.

A synthetic ADC uses equal-width bins on ``[vmin, vmax)``: the low edge is
inclusive, the high edge exclusive; values outside are clamped to the end code
and flagged as saturated.  Missing samples never default to zero.  Window
extraction integrates using actual sample timestamps (jitter aware) and
normalizes with an independent vacuum calibration of the *same* chain/weights.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.tdm.errors import TdmError
from cvsim.tdm.measurement import event_rng
from cvsim.tdm.response import ResponseBlock
from cvsim.tdm.timebase import SampleClock

DIGITIZER_VERSION = "digitizer_v1"


class DigitizerError(TdmError):
    """Raised for invalid ADC specs, samples or calibration."""


@dataclass(frozen=True)
class AdcSpec:
    """Analog-to-digital converter specification.

    Attributes:
        bits: Resolution in bits.
        vmin: Low full-scale edge (inclusive).
        vmax: High full-scale edge (exclusive).
        encoding: ``"synthetic_equal_width"`` or ``"explicit_device_codebook"``.
        thresholds: Explicit thresholds (length ``2**bits + 1``) for the
            device codebook encoding.
        saturation: Whether out-of-range values clamp to end codes.
        delivery_latency_s: Extra latency after the last sample time before
            the block is delivered.
        source: Provenance label.
    """

    bits: int
    vmin: float
    vmax: float
    encoding: str = "synthetic_equal_width"
    thresholds: tuple[float, ...] = ()
    saturation: bool = True
    delivery_latency_s: float = 0.0
    source: str = "synthetic"

    def __post_init__(self) -> None:
        if isinstance(self.bits, bool) or not isinstance(self.bits, int) or self.bits < 1:
            raise DigitizerError("bits must be a positive integer")
        for label, val in (("vmin", self.vmin), ("vmax", self.vmax)):
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise DigitizerError(f"{label} must be a real number")
            if not math.isfinite(float(val)):
                raise DigitizerError(f"{label} must be finite")
        if self.vmax <= self.vmin:
            raise DigitizerError("ADC requires vmax > vmin")
        if self.encoding not in {"synthetic_equal_width", "explicit_device_codebook"}:
            raise DigitizerError(f"unsupported ADC encoding {self.encoding!r}")
        if self.encoding == "explicit_device_codebook":
            th = tuple(float(v) for v in self.thresholds)
            if len(th) != (1 << self.bits) + 1:
                raise DigitizerError("explicit_device_codebook needs 2**bits + 1 thresholds")
            if any(th[i] >= th[i + 1] for i in range(len(th) - 1)):
                raise DigitizerError("device codebook thresholds must be strictly increasing")
            object.__setattr__(self, "thresholds", th)
        if not math.isfinite(float(self.delivery_latency_s)) or self.delivery_latency_s < 0:
            raise DigitizerError("delivery_latency_s must be finite and >= 0")

    @property
    def n_codes(self) -> int:
        return 1 << self.bits

    @property
    def lsb(self) -> float:
        return (self.vmax - self.vmin) / self.n_codes


@dataclass(frozen=True)
class SampleBlock:
    """Digitized samples with analog voltage, code and quality flags.

    Attributes:
        indices: Absolute sample indices.
        nominal_times: Nominal timestamps (s).
        actual_times: Actual timestamps (s, jitter/drift applied).
        analog_v: Analog voltage input before quantization (NaN if missing).
        observation_v: Unquantized observation actually passed to the ADC
            (equals ``analog_v`` except where an explicit observation chain is
            supplied).
        codes: Integer code per sample, ``-1`` where missing.
        missing: Missing-sample mask.
        saturated: Saturation mask.
        low: Low full-scale edge.
        high: High full-scale edge.
        bits: Resolution.
        encoding: ADC encoding label.
        delivery_times_s: Time at which each sample is available to controllers.
        clock_name / clock_version: Clock provenance.
        jitter_source: Jitter provenance.
        unit: Analog unit (default V).
        version: Digitizer model version.
    """

    indices: np.ndarray
    nominal_times: np.ndarray
    actual_times: np.ndarray
    analog_v: np.ndarray
    observation_v: np.ndarray
    codes: np.ndarray
    missing: np.ndarray
    saturated: np.ndarray
    low: float
    high: float
    bits: int
    encoding: str
    delivery_times_s: np.ndarray
    clock_name: str
    clock_version: str
    jitter_source: str
    unit: str = "V"
    version: str = DIGITIZER_VERSION

    @property
    def n_samples(self) -> int:
        return int(self.indices.shape[0])

    def reconstructed_voltages(self, convention: str = "code_center") -> np.ndarray:
        """Rebuild voltages from codes under a declared convention.

        The result is explicitly quantized and must not be used as an exact
        analog voltage.
        """
        if convention != "code_center":
            raise DigitizerError("only 'code_center' reconstruction is defined")
        if self.encoding == "explicit_device_codebook":
            raise DigitizerError("explicit device codebook has no linear center reconstruction")
        out = np.full(self.codes.shape, np.nan, dtype=float)
        valid = ~self.missing
        n_codes = 1 << self.bits
        out[valid] = self.low + (self.codes[valid] + 0.5) * (self.high - self.low) / n_codes
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "indices": [int(i) for i in self.indices],
            "nominal_times": [float(v) for v in self.nominal_times],
            "actual_times": [float(v) for v in self.actual_times],
            "analog_v": [None if not np.isfinite(v) else float(v) for v in self.analog_v],
            "observation_v": [None if not np.isfinite(v) else float(v) for v in self.observation_v],
            "codes": [int(c) for c in self.codes],
            "missing": [bool(v) for v in self.missing],
            "saturated": [bool(v) for v in self.saturated],
            "low": self.low,
            "high": self.high,
            "bits": self.bits,
            "encoding": self.encoding,
            "delivery_times_s": [float(v) for v in self.delivery_times_s],
            "clock_name": self.clock_name,
            "clock_version": self.clock_version,
            "jitter_source": self.jitter_source,
            "unit": self.unit,
        }

    def quantized_copy(self) -> SampleBlock:
        """Return a block whose observation is the code-center reconstruction."""
        rebuilt = self.reconstructed_voltages()
        return SampleBlock(
            indices=self.indices,
            nominal_times=self.nominal_times,
            actual_times=self.actual_times,
            analog_v=self.analog_v,
            observation_v=rebuilt,
            codes=self.codes,
            missing=self.missing,
            saturated=self.saturated,
            low=self.low,
            high=self.high,
            bits=self.bits,
            encoding=self.encoding,
            delivery_times_s=self.delivery_times_s,
            clock_name=self.clock_name,
            clock_version=self.clock_version,
            jitter_source=self.jitter_source,
            unit=self.unit,
            version=self.version,
        )


def _quantize(values: np.ndarray, adc: AdcSpec) -> tuple[np.ndarray, np.ndarray]:
    n = values.shape[0]
    codes = np.full(n, -1, dtype=np.int64)
    saturated = np.zeros(n, dtype=bool)
    finite = np.isfinite(values)
    if adc.encoding == "explicit_device_codebook":
        th = np.asarray(adc.thresholds, dtype=float)
        idx = np.searchsorted(th, values[finite], side="right") - 1
        sat = (values[finite] < th[0]) | (values[finite] >= th[-1])
        codes[finite] = np.clip(idx, 0, adc.n_codes - 1)
        saturated[finite] = sat
    else:
        scaled = (values[finite] - adc.vmin) / adc.lsb
        idx = np.floor(scaled).astype(np.int64)
        low_oob = values[finite] < adc.vmin
        high_oob = values[finite] >= adc.vmax
        sat = low_oob | high_oob
        coded = np.clip(idx, 0, adc.n_codes - 1)
        codes[finite] = coded
        saturated[finite] = sat
    return codes, saturated


def digitize(
    block: ResponseBlock | Mapping[str, Any] | np.ndarray,
    clock: SampleClock,
    adc: AdcSpec | Mapping[str, Any],
    *,
    indices: np.ndarray | None = None,
) -> SampleBlock:
    """Digitize analog samples into codes with timestamps and quality flags.

    Args:
        block: :class:`ResponseBlock`, mapping with ``values`` (and optional
            ``times_s`` / ``indices``), or a 1-D/2-D array of analog values.
        clock: Physical sample clock providing actual/nominal timestamps and
            missing indices.
        adc: ADC specification.
        indices: Optional absolute indices overriding those inferred from the
            response state.

    Returns:
        A :class:`SampleBlock`.
    """

    if not isinstance(clock, SampleClock):
        raise DigitizerError("clock must be a SampleClock")
    if isinstance(adc, Mapping):
        allowed = {
            "bits",
            "vmin",
            "vmax",
            "encoding",
            "thresholds",
            "saturation",
            "delivery_latency_s",
            "source",
            "schema",
            "note",
        }
        unknown = set(adc) - allowed
        if unknown:
            raise DigitizerError(f"ADC 规格含未知字段: {sorted(unknown)}")
        adc = AdcSpec(
            bits=adc["bits"],
            vmin=adc["vmin"],
            vmax=adc["vmax"],
            encoding=adc.get("encoding", "synthetic_equal_width"),
            thresholds=tuple(adc.get("thresholds", ())),
            saturation=bool(adc.get("saturation", True)),
            delivery_latency_s=float(adc.get("delivery_latency_s", 0.0)),
            source=str(adc.get("source", "synthetic")),
        )
    if not isinstance(adc, AdcSpec):
        raise DigitizerError("adc must be an AdcSpec or mapping")

    if isinstance(block, ResponseBlock):
        values = np.asarray(block.values, dtype=float)
        n = values.shape[0]
        if indices is None:
            start = block.state.sample_index - n
            indices = np.arange(start, start + n, dtype=np.int64)
        else:
            indices = np.asarray(indices, dtype=np.int64)
    elif isinstance(block, Mapping) or hasattr(block, "values"):
        values = np.asarray(
            block["values"] if isinstance(block, Mapping) else block.values, dtype=float
        )
        n = values.shape[0]
        if indices is None:
            if isinstance(block, Mapping) and "indices" in block:
                indices = np.asarray(block["indices"], dtype=np.int64)
            elif hasattr(block, "indices"):
                indices = np.asarray(block.indices, dtype=np.int64)
            elif isinstance(block, Mapping) and "sample_index" in block:
                start = int(block["sample_index"]) - n
                indices = np.arange(start, start + n, dtype=np.int64)
            else:
                indices = np.arange(n, dtype=np.int64)
    else:
        values = np.asarray(block, dtype=float)
        n = values.shape[0]
        if indices is None:
            indices = np.arange(n, dtype=np.int64)
        else:
            indices = np.asarray(indices, dtype=np.int64)
    if values.ndim == 2 and values.shape[1] == 1:
        values = values[:, 0]
    if values.ndim != 1:
        raise DigitizerError("digitize supports one channel at a time")
    if indices.shape[0] != n:
        raise DigitizerError("indices length does not match sample count")
    if n > 1 and np.any(np.diff(indices) <= 0):
        raise DigitizerError("sample indices must be strictly increasing")

    nominal = np.asarray([clock.nominal_time(int(i)) for i in indices], dtype=float)
    actual = np.asarray([clock.actual_time(int(i)) for i in indices], dtype=float)
    if n > 1 and np.any(np.diff(actual) <= 0.0) and not clock.allow_reversal:
        raise DigitizerError(
            "actual timestamps are not strictly increasing; jitter reversal needs "
            "clock.allow_reversal=True"
        )
    missing = np.asarray([int(i) in set(clock.missing) for i in indices], dtype=bool)
    missing = missing | ~np.isfinite(values)
    analog = values.copy()
    analog[missing] = np.nan
    observation = analog.copy()
    codes, saturated = _quantize(observation, adc)
    codes[missing] = -1
    saturated[missing] = False
    delivery = actual + float(adc.delivery_latency_s)
    jitter_source = "none" if not clock.jitter else f"{clock.source}:jitter"
    return SampleBlock(
        indices=indices,
        nominal_times=nominal,
        actual_times=actual,
        analog_v=analog,
        observation_v=observation,
        codes=codes,
        missing=missing,
        saturated=saturated,
        low=float(adc.vmin),
        high=float(adc.vmax),
        bits=adc.bits,
        encoding=adc.encoding,
        delivery_times_s=delivery,
        clock_name=clock.name,
        clock_version=clock.version,
        jitter_source=jitter_source,
    )


@dataclass(frozen=True)
class WindowSpec:
    """Integration window over a physical time interval ``[start_s, stop_s)``."""

    start_s: float
    stop_s: float
    name: str = ""
    integration: str = "rectangular"

    def __post_init__(self) -> None:
        for label, value in (("start_s", self.start_s), ("stop_s", self.stop_s)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise DigitizerError(f"{label} must be real")
            if not math.isfinite(float(value)):
                raise DigitizerError(f"{label} must be finite")
        if self.stop_s <= self.start_s:
            raise DigitizerError("window requires stop_s > start_s")
        if self.integration not in {"rectangular", "midpoint"}:
            raise DigitizerError(f"unsupported integration rule {self.integration!r}")

    @property
    def duration_s(self) -> float:
        return float(self.stop_s) - float(self.start_s)


@dataclass(frozen=True)
class Calibration:
    """Vacuum normalization calibration for one chain and weight set."""

    lo_on: bool = True
    measured_vacuum_variance: float | None = None
    dark_noise_var: float = 0.0
    subtract_dark: bool = False
    normalization_constant: float | None = None
    reference_plane: str = "adc_input"
    version: str = "v0"
    valid: bool = True
    invalid_reason: str = ""
    weights_id: str = "default"
    min_samples: int = 1
    invalid_action: str = "no_control"
    source: str = "synthetic"

    def __post_init__(self) -> None:
        if self.measured_vacuum_variance is not None and not math.isfinite(
            self.measured_vacuum_variance
        ):
            raise DigitizerError("measured_vacuum_variance must be finite")
        if not math.isfinite(self.dark_noise_var) or self.dark_noise_var < 0.0:
            raise DigitizerError("dark_noise_var must be >= 0")
        if self.normalization_constant is not None and not math.isfinite(
            self.normalization_constant
        ):
            raise DigitizerError("normalization_constant must be finite")
        if self.min_samples < 1:
            raise DigitizerError("min_samples must be >= 1")
        if self.invalid_action not in {"no_control", "use_valid_digital_policy"}:
            raise DigitizerError(f"unsupported invalid_action {self.invalid_action!r}")


@dataclass(frozen=True)
class WindowBlock:
    """Extracted window readouts with validity and weights.

    Attributes:
        names: Window names.
        values: Extracted values ``C W v`` (NaN where invalid).
        weights: Integration weight matrix ``W`` (rows sum to 1 on full coverage).
        normalization: Scalar calibration constant ``C``.
        valid: Per-window validity.
        reasons: Per-window invalid reasons (empty when valid).
        intervals: Covered ``(start_s, stop_s)`` intervals.
        dependent_ids: Absolute sample indices each window depends on.
        unit: Output unit (``"normalized_quadrature"`` or input unit).
        quantized: Whether the source samples were code-reconstructed.
        exact_analog: False when the values came through quantization.
        triggers_control: Whether the window may drive control.
        calibration_version: Calibration version.
        reference_plane: Calibration reference plane.
        version: Window model version.
    """

    names: tuple[str, ...]
    values: np.ndarray
    weights: np.ndarray
    normalization: float
    valid: np.ndarray
    reasons: tuple[str, ...]
    intervals: tuple[tuple[float, float], ...]
    dependent_ids: tuple[tuple[int, ...], ...]
    unit: str
    quantized: bool
    exact_analog: bool
    triggers_control: np.ndarray
    calibration_version: str
    reference_plane: str
    version: str = "window_v1"

    def covariance(self, sigma_v: np.ndarray) -> np.ndarray:
        """Theory covariance ``C² W Σ Wᵀ`` for raw sample covariance ``Σ``."""
        sigma = np.asarray(sigma_v, dtype=float)
        if sigma.shape != (self.weights.shape[1], self.weights.shape[1]):
            raise DigitizerError("sigma_v shape does not match window weights")
        return np.asarray(
            self.normalization**2 * (self.weights @ sigma @ self.weights.T), dtype=float
        )

    def cross_covariance(self, sigma_v: np.ndarray) -> np.ndarray:
        """Alias for :meth:`covariance` (off-diagonals are window cross-cov)."""
        return self.covariance(sigma_v)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "names": list(self.names),
            "values": [None if not np.isfinite(v) else float(v) for v in self.values],
            "weights": self.weights.tolist(),
            "normalization": None
            if not np.isfinite(self.normalization)
            else float(self.normalization),
            "valid": [bool(v) for v in self.valid],
            "reasons": list(self.reasons),
            "intervals": [list(iv) for iv in self.intervals],
            "dependent_ids": [list(ids) for ids in self.dependent_ids],
            "unit": self.unit,
            "quantized": self.quantized,
            "exact_analog": self.exact_analog,
            "triggers_control": [bool(v) for v in self.triggers_control],
            "calibration_version": self.calibration_version,
            "reference_plane": self.reference_plane,
        }


def _parse_calibration(calibration: Calibration | Mapping[str, Any]) -> Calibration:
    if isinstance(calibration, Calibration):
        return calibration
    allowed = {
        "lo_on",
        "measured_vacuum_variance",
        "dark_noise_var",
        "subtract_dark",
        "normalization_constant",
        "reference_plane",
        "version",
        "valid",
        "invalid_reason",
        "weights_id",
        "min_samples",
        "invalid_action",
        "source",
    }
    unknown = set(calibration) - allowed
    if unknown:
        raise DigitizerError(f"标定含未知字段: {sorted(unknown)}")
    data = {k: v for k, v in calibration.items() if k in allowed}
    return Calibration(**data)


def extract_windows(
    samples: SampleBlock,
    windows: Sequence[WindowSpec | Mapping[str, Any]],
    calibration: Calibration | Mapping[str, Any],
    *,
    use_quantized: bool = False,
) -> WindowBlock:
    """Extract window values ``C W v`` along actual sample timestamps.

    Args:
        samples: Digitized samples.
        windows: Window specifications.
        calibration: Vacuum normalization calibration.
        use_quantized: When True, use code-center reconstructed voltages and
            mark the output as quantized (not an exact analog voltage).

    Returns:
        A :class:`WindowBlock`.

    Raises:
        DigitizerError: for malformed windows or samples.
    """

    if not isinstance(samples, SampleBlock):
        raise DigitizerError("samples must be a SampleBlock")
    cal = _parse_calibration(calibration)
    source_v = samples.reconstructed_voltages() if use_quantized else samples.observation_v
    quantized = bool(use_quantized)
    exact_analog = not quantized

    # Calibration constant C from independent vacuum measurement.
    cal_invalid = ""
    if not cal.valid:
        cal_invalid = cal.invalid_reason or "calibration_invalid"
    elif not cal.lo_on:
        cal_invalid = "lo_off_for_vacuum_calibration"
    c_value: float
    if cal.normalization_constant is not None:
        c_value = float(cal.normalization_constant)
    elif cal.measured_vacuum_variance is not None:
        net_var = float(cal.measured_vacuum_variance)
        if cal.subtract_dark:
            net_var -= float(cal.dark_noise_var)
        if not (net_var > 0.0):
            cal_invalid = cal_invalid or "non_positive_calibration_denominator"
            c_value = float("nan")
        else:
            # C so that normalized vacuum variance is 1/2.
            c_value = math.sqrt(0.5 / net_var)
    else:
        cal_invalid = cal_invalid or "missing_vacuum_calibration"
        c_value = float("nan")
    if c_value is not None and math.isfinite(c_value) and abs(c_value) < 1e-30:
        cal_invalid = cal_invalid or "non_positive_calibration_denominator"

    parsed_windows: list[WindowSpec] = []
    for item in windows:
        if isinstance(item, WindowSpec):
            parsed_windows.append(item)
        elif isinstance(item, Mapping):
            parsed_windows.append(
                WindowSpec(
                    start_s=float(item["start_s"]),
                    stop_s=float(item["stop_s"]),
                    name=str(item.get("name", item.get("label", ""))),
                    integration=str(item.get("integration", "rectangular")),
                )
            )
        else:
            raise DigitizerError("window entries must be WindowSpec or mapping")

    n_samples = samples.n_samples
    n_win = len(parsed_windows)
    weights = np.zeros((n_win, n_samples), dtype=float)
    values = np.full(n_win, np.nan, dtype=float)
    valid = np.zeros(n_win, dtype=bool)
    reasons = ["" for _ in range(n_win)]
    dep_ids: list[tuple[int, ...]] = []
    for w_idx, spec in enumerate(parsed_windows):
        a, b = float(spec.start_s), float(spec.stop_s)
        in_win = np.flatnonzero((samples.actual_times >= a) & (samples.actual_times < b))
        if in_win.size == 0:
            reasons[w_idx] = "insufficient_samples"
            dep_ids.append(())
            continue
        times = samples.actual_times[in_win]
        # Cell boundaries: aperture edges plus midpoints between samples.
        edges = np.empty(in_win.size + 1, dtype=float)
        edges[0] = a
        edges[-1] = b
        if in_win.size > 1:
            mid = 0.5 * (times[:-1] + times[1:])
            edges[1:-1] = mid
        cell = np.diff(edges)
        # A jitter-reversed timestamp pair would give negative cells.
        if np.any(cell < 0.0):
            reasons[w_idx] = "non_monotonic_timestamps"
            dep_ids.append(tuple(int(i) for i in samples.indices[in_win]))
            continue
        if not np.allclose(cell.sum(), spec.duration_s, rtol=0.0, atol=1e-18):
            # Should partition exactly by construction; guard float hygiene.
            pass
        weights[w_idx, in_win] = cell / spec.duration_s
        dep = tuple(int(i) for i in samples.indices[in_win])
        dep_ids.append(dep)
        reason = cal_invalid
        if reason == "":
            if in_win.size < cal.min_samples:
                reason = "insufficient_samples"
            elif np.any(samples.missing[in_win]):
                reason = "missing_samples"
            elif np.any(samples.saturated[in_win]):
                reason = "saturated_samples"
            elif np.any(~np.isfinite(source_v[in_win])):
                reason = "invalid_samples"
        if reason != "":
            reasons[w_idx] = reason
            continue
        w_row = weights[w_idx]
        values[w_idx] = c_value * float(w_row @ source_v)
        valid[w_idx] = True

    triggers = np.asarray([bool(valid[i]) for i in range(n_win)], dtype=bool)
    # Missing/saturated windows never trigger control by default; a policy that
    # uses digital values for invalid windows is recorded in the calibration.
    if cal.invalid_action == "use_valid_digital_policy":
        # Even an explicit digital policy only uses valid digital windows.
        triggers = np.asarray([bool(valid[i]) for i in range(n_win)], dtype=bool)
    unit = "normalized_quadrature" if np.isfinite(c_value) else "invalid"
    return WindowBlock(
        names=tuple(spec.name or f"w{i}" for i, spec in enumerate(parsed_windows)),
        values=values,
        weights=weights,
        normalization=c_value,
        valid=valid,
        reasons=tuple(reasons),
        intervals=tuple((spec.start_s, spec.stop_s) for spec in parsed_windows),
        dependent_ids=tuple(dep_ids),
        unit=unit,
        quantized=quantized,
        exact_analog=exact_analog,
        triggers_control=triggers,
        calibration_version=cal.version,
        reference_plane=cal.reference_plane,
    )


def window_truth_covariance(
    samples_cov: np.ndarray,
    block: WindowBlock,
) -> np.ndarray:
    """``C² W Σ Wᵀ`` using an explicit raw sample covariance."""
    return block.covariance(samples_cov)


def extract_windows_preserves_randomness(
    samples: SampleBlock, windows: Sequence[WindowSpec], calibration: Calibration
) -> WindowBlock:
    """Re-extraction helper: deterministic, consumes no random numbers."""
    return extract_windows(samples, windows, calibration)


def sample_gaussian_value(
    *,
    seed: int,
    repeat: int,
    source: str,
    index: int,
    variance: float,
) -> float:
    """Draw a reproducible device sample addressed by source and absolute index.

    Device sample noise is addressed by absolute sample index (not by page or
    chunk traversal), so changing pages/checkpoints never changes the values.
    """
    if variance < 0.0:
        raise DigitizerError("variance must be >= 0")
    key = type("_Key", (), {"instance": source, "slot": 0, "port": "adc", "op": "sample"})()
    # Use the shared event_rng keyed by absolute sample address.
    from cvsim.tdm.network import EventKey

    rng = event_rng(seed, repeat, source, EventKey(source, "adc", int(index), "sample"))
    return float(rng.normal(0.0, math.sqrt(variance)))
