"""Physical sample clocks and exact (non-accumulating) sample grids.

A device clock is independent from the optical slot clock. Times are always
computed from the origin and the absolute sample index so that irregular
ratios (e.g. 987.5 MS/s against 40 ns slots) never accumulate float error.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.tdm.errors import TdmError

CLOCK_VERSION = "clock_v1"


class TimebaseError(TdmError):
    """Raised for invalid clocks, windows or sample grids."""


@dataclass(frozen=True)
class SampleClock:
    """Deterministic sample clock with optional jitter and missing samples.

    Attributes:
        name: Stable clock identifier.
        period_s: Nominal sample period in seconds (> 0).
        origin_s: Physical time of absolute index 0.
        drift: Fractional period offset (actual period = period_s * (1 + drift)).
        jitter: Mapping absolute sample index -> time offset in seconds. Applied
            to the actual timestamp only; nominal times are unchanged.
        missing: Absolute sample indices that are not delivered.
        allow_reversal: Whether jitter may make actual timestamps non-monotonic.
        source: Provenance label (e.g. ``"synthetic"`` or ``"measured"``).
        version: Clock model version.
    """

    name: str
    period_s: float
    origin_s: float = 0.0
    drift: float = 0.0
    jitter: Mapping[int, float] = field(default_factory=dict)
    missing: tuple[int, ...] = ()
    allow_reversal: bool = False
    source: str = "synthetic"
    version: str = CLOCK_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise TimebaseError("clock name must be a non-empty string")
        for label, value in (
            ("period_s", self.period_s),
            ("origin_s", self.origin_s),
            ("drift", self.drift),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TimebaseError(f"clock {label} must be a real number")
            if not math.isfinite(float(value)):
                raise TimebaseError(f"clock {label} must be finite")
        if self.period_s <= 0.0:
            raise TimebaseError("clock period_s must be positive")
        if self.drift <= -1.0:
            raise TimebaseError("clock drift must be greater than -1")
        seen: set[int] = set()
        for key in self.missing:
            if isinstance(key, bool) or not isinstance(key, int):
                raise TimebaseError("missing sample indices must be integers")
            if key in seen:
                raise TimebaseError(f"duplicate missing sample index {key}")
            seen.add(key)
        jitter_clean: dict[int, float] = {}
        for key, value in self.jitter.items():
            if isinstance(key, bool) or not isinstance(key, int):
                raise TimebaseError("jitter keys must be integer sample indices")
            if key in jitter_clean:
                raise TimebaseError(f"duplicate jitter index {key}")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TimebaseError("jitter offsets must be real seconds")
            if not math.isfinite(float(value)):
                raise TimebaseError("jitter offsets must be finite")
            jitter_clean[int(key)] = float(value)
        object.__setattr__(self, "jitter", jitter_clean)
        object.__setattr__(self, "missing", tuple(sorted(seen)))

    @property
    def actual_period_s(self) -> float:
        """Effective period including drift."""
        return float(self.period_s) * (1.0 + float(self.drift))

    def nominal_time(self, index: int) -> float:
        """Nominal timestamp of absolute sample ``index`` (no accumulation)."""
        return float(self.origin_s) + float(index) * float(self.period_s)

    def actual_time(self, index: int) -> float:
        """Actual timestamp of absolute sample ``index`` including drift/jitter."""
        base = float(self.origin_s) + float(index) * self.actual_period_s
        return base + float(self.jitter.get(int(index), 0.0))


@dataclass(frozen=True)
class SampleGrid:
    """Samples of one half-open physical window ``[start_s, stop_s)``.

    Attributes:
        indices: Absolute sample indices ordered ascending.
        nominal_times: Nominal timestamps (seconds).
        actual_times: Actual timestamps (seconds, including drift and jitter).
        missing: Whether each sample is missing.
        reversed_time: True when actual timestamps are not strictly increasing.
        clock_name: Source clock name.
        clock_version: Clock model version.
        jitter_source: Provenance of jitter values.
        window: ``(start_s, stop_s)`` half-open physical window.
    """

    indices: np.ndarray
    nominal_times: np.ndarray
    actual_times: np.ndarray
    missing: np.ndarray
    reversed_time: bool
    clock_name: str
    clock_version: str
    jitter_source: str
    window: tuple[float, float]

    @property
    def count(self) -> int:
        return int(self.indices.shape[0])

    @property
    def delivered_indices(self) -> np.ndarray:
        return np.asarray(self.indices[~self.missing], dtype=np.int64)

    def to_dict(self) -> dict[str, Any]:
        return {
            "indices": [int(i) for i in self.indices],
            "nominal_times": [float(v) for v in self.nominal_times],
            "actual_times": [float(v) for v in self.actual_times],
            "missing": [bool(v) for v in self.missing],
            "reversed_time": bool(self.reversed_time),
            "clock_name": self.clock_name,
            "clock_version": self.clock_version,
            "jitter_source": self.jitter_source,
            "window": [float(self.window[0]), float(self.window[1])],
        }


def sample_times(
    clock: SampleClock,
    start_s: float,
    stop_s: float,
    *,
    first_index: int = 0,
) -> SampleGrid:
    """Return samples whose actual time lies in ``[start_s, stop_s)``.

    Args:
        clock: Physical sample clock.
        start_s: Inclusive window start (seconds).
        stop_s: Exclusive window stop (seconds).
        first_index: Lowest absolute sample index to consider (inclusive).

    Returns:
        A :class:`SampleGrid` covering the half-open window.

    Raises:
        TimebaseError: for a reversed window, non-finite bounds, a negative
            ``first_index`` or non-monotonic timestamps without
            ``allow_reversal``.
    """

    if not isinstance(clock, SampleClock):
        raise TimebaseError("clock must be a SampleClock")
    for label, value in (("start_s", start_s), ("stop_s", stop_s)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TimebaseError(f"{label} must be a real number")
        if not math.isfinite(float(value)):
            raise TimebaseError(f"{label} must be finite")
    if stop_s <= start_s:
        raise TimebaseError("sample window must be half-open with stop_s > start_s")
    if isinstance(first_index, bool) or not isinstance(first_index, int):
        raise TimebaseError("first_index must be an integer")
    if first_index < 0:
        raise TimebaseError("first_index must be non-negative")

    period = clock.actual_period_s
    origin = float(clock.origin_s)
    max_jitter = max((abs(v) for v in clock.jitter.values()), default=0.0)
    # Conservative index range that can contribute to the window.
    lo_raw = math.floor((float(start_s) - origin - max_jitter) / period) - 2
    hi_raw = math.ceil((float(stop_s) - origin + max_jitter) / period) + 2
    lo = max(first_index, int(lo_raw))
    hi = max(lo, int(hi_raw))
    indices = []
    nominal = []
    actual = []
    # Absorb binary rounding of slot boundaries (e.g. 12 * 40e-9) so a
    # sample at the mathematically exact stop stays in the next half-open
    # window instead of being counted twice.
    scale = max(abs(float(start_s)), abs(float(stop_s)), abs(origin), period)
    boundary_tol = 4.0 * math.ulp(scale) if scale > 0.0 else 0.0
    for idx in range(lo, hi + 1):
        t_actual = origin + idx * period + float(clock.jitter.get(idx, 0.0))
        if float(start_s) - boundary_tol <= t_actual < float(stop_s) - boundary_tol:
            indices.append(idx)
            nominal.append(origin + idx * float(clock.period_s))
            actual.append(t_actual)

    idx_arr = np.asarray(indices, dtype=np.int64)
    actual_arr = np.asarray(actual, dtype=float)
    reversed_time = bool(actual_arr.size > 1 and np.any(np.diff(actual_arr) <= 0.0))
    if reversed_time and not clock.allow_reversal:
        raise TimebaseError(
            "actual sample timestamps are not strictly increasing; "
            "set allow_reversal=True to keep the explicit reversed flag"
        )
    missing_set = set(clock.missing)
    missing_arr = np.asarray([i in missing_set for i in indices], dtype=bool)
    jitter_source = "none" if not clock.jitter else f"{clock.source}:jitter"
    return SampleGrid(
        indices=idx_arr,
        nominal_times=np.asarray(nominal, dtype=float),
        actual_times=actual_arr,
        missing=missing_arr,
        reversed_time=reversed_time,
        clock_name=clock.name,
        clock_version=clock.version,
        jitter_source=jitter_source,
        window=(float(start_s), float(stop_s)),
    )
