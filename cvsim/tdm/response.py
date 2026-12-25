"""Detector analog response, cross-slot correlation and shared electronic noise.

A readout sample is a causal linear filter of the optical input field:

    y[n] = sum_m h[m] x[n - m] + (pure delay D) + n_el[n].

The filter is normalized so that ``sum_m h[m] = dc_gain`` and the impulse
response starts at ``m = 0`` (causal).  A single-pole low-pass on piecewise
constant inputs uses the exact per-step decay ``a = exp(-2π f_c Δt)``.
Vacuum completion of under-sampled response kernels uses the full kernel Gram
``G`` and the declared signal-subspace map ``H``:

    Cov(y) = H V_in Hᵀ + (G − H Hᵀ)/2.

When the sampled sequence *is* the declared orthonormal input basis,
``G = H Hᵀ`` and the residual vanishes; the expression cannot be used to add a
second copy of the same fine-mode vacuum.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.tdm.errors import TdmError

RESPONSE_VERSION = "response_v1"


class ResponseError(TdmError):
    """Raised for non-causal/unstable response plans or invalid blocks."""


@dataclass(frozen=True)
class ResponsePlan:
    """Causal analog response plan.

    Attributes:
        kind: ``"identity"``, ``"fir"`` or ``"single_pole"``.
        dt: Sample spacing in seconds used to discretize the response.
        fir_coeffs: Causal FIR coefficients (``fir`` kind only).
        fc_hz: 3 dB corner frequency (``single_pole`` kind only).
        dc_gain: Zero-frequency gain.
        delay_s: Additional pure propagation delay (seconds, >= 0, integer
            multiple of ``dt``).
        unit: Output unit description (e.g. ``"V"`` or ``"normalized"``).
        initial_state: Initial filter state description (``"zero"`` or
            ``"steady"``).
        electronic_noise_var: Independent electronic noise variance added once
            at the injection reference plane.
        shared_noise_id: Identifier of a shared technical-noise source (same LO
            / same clock) or ``None``.
        shared_noise_var: Variance contributed by the shared source at this
            output.
        injection_reference_plane: Where noise is injected.
        version: Response model version.
    """

    kind: str
    dt: float
    fir_coeffs: tuple[float, ...] = ()
    fc_hz: float | None = None
    dc_gain: float = 1.0
    delay_s: float = 0.0
    unit: str = "normalized"
    initial_state: str = "zero"
    electronic_noise_var: float = 0.0
    shared_noise_id: str | None = None
    shared_noise_var: float = 0.0
    injection_reference_plane: str = "adc_input"
    version: str = RESPONSE_VERSION

    def __post_init__(self) -> None:
        if self.kind not in {"identity", "fir", "single_pole"}:
            raise ResponseError(f"unsupported response kind {self.kind!r}")
        dt = float(self.dt)
        if not math.isfinite(dt) or dt <= 0.0:
            raise ResponseError("dt must be positive and finite")
        object.__setattr__(self, "dt", dt)
        if self.kind == "fir":
            coeffs = tuple(float(v) for v in self.fir_coeffs)
            if not coeffs:
                raise ResponseError("FIR response needs at least one coefficient")
            if not all(math.isfinite(v) for v in coeffs):
                raise ResponseError("FIR coefficients must be finite")
            object.__setattr__(self, "fir_coeffs", coeffs)
        if self.kind == "single_pole":
            if self.fc_hz is None:
                raise ResponseError("single_pole response needs fc_hz")
            fc = float(self.fc_hz)
            if not math.isfinite(fc) or fc <= 0.0:
                raise ResponseError("fc_hz must be positive and finite")
            object.__setattr__(self, "fc_hz", fc)
            a = self.pole
            if not 0.0 < a < 1.0:
                raise ResponseError(f"unstable or non-causal single pole a={a!r} (need 0 < a < 1)")
        gain = float(self.dc_gain)
        if not math.isfinite(gain) or gain < 0.0:
            raise ResponseError("dc_gain must be finite and non-negative")
        delay = float(self.delay_s)
        if not math.isfinite(delay) or delay < 0.0:
            raise ResponseError("delay_s must be finite, non-negative and causal")
        steps = delay / dt
        if abs(steps - round(steps)) > 1e-9:
            raise ResponseError(f"pure delay {delay} s is not an integer multiple of dt={dt} s")
        if not math.isfinite(self.electronic_noise_var) or self.electronic_noise_var < 0.0:
            raise ResponseError("electronic_noise_var must be finite and >= 0")
        if not math.isfinite(self.shared_noise_var) or self.shared_noise_var < 0.0:
            raise ResponseError("shared_noise_var must be finite and >= 0")
        if self.initial_state not in {"zero", "steady"}:
            raise ResponseError("initial_state must be 'zero' or 'steady'")

    @property
    def pole(self) -> float:
        """Single-pole decay factor per step ``exp(-2π f_c dt)``."""
        if self.fc_hz is None:
            raise ResponseError("not a single-pole plan")
        return math.exp(-2.0 * math.pi * float(self.fc_hz) * self.dt)

    @property
    def delay_samples(self) -> int:
        return int(round(self.delay_s / self.dt))

    @property
    def impulse_samples(self) -> int:
        """Full causal support of the filter (excluding pure delay)."""
        if self.kind == "fir":
            return len(self.fir_coeffs)
        return 0

    @property
    def tail_samples(self) -> int:
        """Number of past samples needed to continue the filter."""
        if self.kind == "single_pole":
            return 1
        if self.kind == "fir":
            return max(0, len(self.fir_coeffs) - 1)
        return 0

    def impulse_response(self, n: int) -> np.ndarray:
        """First ``n`` samples of the unit impulse response ``h[m]``."""
        if n < 1:
            raise ResponseError("n must be positive")
        out: np.ndarray = np.zeros(n, dtype=float)
        if self.kind == "identity":
            out[0] = self.dc_gain
        elif self.kind == "fir":
            coeffs = np.asarray(self.fir_coeffs, dtype=float)
            if abs(coeffs.sum()) > 0.0:
                coeffs = coeffs * (self.dc_gain / coeffs.sum())
            out[: min(n, coeffs.size)] = coeffs[:n]
        else:
            a = self.pole
            out = self.dc_gain * (1.0 - a) * a ** np.arange(n)
        return out

    def frequency_response(self, freq_hz: float) -> complex:
        """Complex gain ``H(e^{j 2π f dt}) e^{-j 2π f delay}`` at ``freq_hz``."""
        omega = 2.0 * math.pi * float(freq_hz) * self.dt
        if self.kind == "identity":
            base = complex(self.dc_gain)
        elif self.kind == "fir":
            coeffs = np.asarray(self.fir_coeffs, dtype=float)
            coeffs = coeffs * (self.dc_gain / coeffs.sum())
            m = np.arange(coeffs.size)
            base = complex(np.sum(coeffs * np.exp(-1j * omega * m)))
        else:
            a = self.pole
            base = complex(self.dc_gain * (1.0 - a) / (1.0 - a * np.exp(-1j * omega)))
        return base * complex(np.exp(-1j * omega * self.delay_samples))


@dataclass(frozen=True)
class ResponseState:
    """Streaming state of a response filter.

    Attributes:
        filter_state: Last output ``y[n-1]`` for single-pole per channel (or
            zeros); kept for shape compatibility.
        input_buffer: Previous input samples for FIR (length tail_samples,
            shape ``(tail, channels)``).
        output_buffer: Previous filtered outputs for pure delay (shape
            ``(delay_samples, channels)``).
        sample_index: Next absolute sample index.
        last_time_s: Time of the last processed sample boundary (start time of
            the next sample = sample_index * dt).
    """

    filter_state: np.ndarray
    input_buffer: np.ndarray
    output_buffer: np.ndarray
    sample_index: int = 0
    last_time_s: float = 0.0
    channels: int = 1

    def copy(self) -> ResponseState:
        return ResponseState(
            filter_state=self.filter_state.copy(),
            input_buffer=self.input_buffer.copy(),
            output_buffer=self.output_buffer.copy(),
            sample_index=self.sample_index,
            last_time_s=self.last_time_s,
            channels=self.channels,
        )


@dataclass(frozen=True)
class ResponseBlock:
    """Output of one streaming advance.

    Attributes:
        times_s: Sample times of produced outputs.
        values: Filtered outputs before electronic noise, shape
            ``(n_samples, channels)``.
        state: New streaming state.
        covariance: Optional theory output covariance (shape
            ``(n*channels, n*channels)``) when requested.
        unit: Output unit.
        plan_version: Source plan version.
    """

    times_s: np.ndarray
    values: np.ndarray
    state: ResponseState
    covariance: np.ndarray | None
    unit: str
    plan_version: str = RESPONSE_VERSION


def initialize_response(plan: ResponsePlan, channels: int = 1) -> ResponseState:
    """Create the initial zero-input state for ``channels`` parallel channels."""
    if channels < 1:
        raise ResponseError("channels must be positive")
    if plan.kind == "single_pole":
        filter_state = np.zeros(channels, dtype=float)
        input_buffer = np.zeros((0, channels), dtype=float)
    elif plan.kind == "fir":
        filter_state = np.zeros(channels, dtype=float)
        input_buffer = np.zeros((plan.tail_samples, channels), dtype=float)
    else:
        filter_state = np.zeros(channels, dtype=float)
        input_buffer = np.zeros((0, channels), dtype=float)
    output_buffer = np.zeros((plan.delay_samples, channels), dtype=float)
    return ResponseState(
        filter_state=filter_state,
        input_buffer=input_buffer,
        output_buffer=output_buffer,
        sample_index=0,
        last_time_s=0.0,
        channels=channels,
    )


def _step_filter(
    plan: ResponsePlan, state: ResponseState, inputs: np.ndarray
) -> tuple[np.ndarray, ResponseState]:
    """Process ``inputs`` of shape ``(n, channels)`` returning filtered outputs."""
    n = inputs.shape[0]
    channels = inputs.shape[1]
    if channels != state.channels:
        raise ResponseError("input channel count does not match response state")
    filtered = np.zeros((n, channels), dtype=float)
    if plan.kind == "identity":
        filtered = plan.dc_gain * inputs
        new_filter = state.filter_state.copy()
        new_input = state.input_buffer.copy()
    elif plan.kind == "fir":
        coeffs = np.asarray(plan.fir_coeffs, dtype=float)
        coeffs = coeffs * (plan.dc_gain / coeffs.sum())
        tail = state.input_buffer
        ext = np.vstack([tail, inputs]) if tail.size else inputs
        for i in range(n):
            window = ext[tail.shape[0] + i : tail.shape[0] + i + 1 - coeffs.size : -1]
            # window is [x_n, x_{n-1}, ...]; reverse to multiply by h[0], h[1], ...
            # Simpler direct indexing:
            idx_start = tail.shape[0] + i - (coeffs.size - 1)
            seq = ext[idx_start : tail.shape[0] + i + 1]
            filtered[i] = coeffs[::-1] @ seq
        keep = coeffs.size - 1
        ext_all = np.vstack([tail, inputs]) if tail.size else inputs
        new_input = ext_all[-keep:].copy() if keep > 0 else np.zeros((0, channels))
        new_filter = state.filter_state.copy()
    else:
        a = plan.pole
        y_prev = state.filter_state.copy()
        alpha = (1.0 - a) * plan.dc_gain
        for i in range(n):
            y_prev = a * y_prev + alpha * inputs[i]
            filtered[i] = y_prev
        new_filter = y_prev
        new_input = state.input_buffer.copy()
    # Pure propagation delay on the filtered outputs.
    delay = plan.delay_samples
    if delay > 0:
        buffered = (
            np.vstack([state.output_buffer, filtered]) if state.output_buffer.size else filtered
        )
        outputs = buffered[:n]
        new_output_buffer = buffered[n:].copy()
    else:
        outputs = filtered
        new_output_buffer = state.output_buffer.copy()
    new_state = ResponseState(
        filter_state=new_filter,
        input_buffer=new_input,
        output_buffer=new_output_buffer,
        sample_index=state.sample_index + n,
        last_time_s=(state.sample_index + n) * plan.dt,
        channels=channels,
    )
    return outputs, new_state


def advance_response(
    plan: ResponsePlan,
    state: ResponseState,
    inputs: np.ndarray | Sequence[Any],
    until_s: float,
) -> ResponseBlock:
    """Advance the causal response through inputs covering ``until_s``.

    Args:
        plan: Causal response plan.
        state: Streaming filter state.
        inputs: Input samples, shape ``(n, channels)`` or ``(n,)``.
        until_s: Physical time up to which the inputs are supplied. Must equal
            ``(state.sample_index + n) * dt`` within tolerance.

    Returns:
        A :class:`ResponseBlock` with output times and filtered values.

    Raises:
        ResponseError: for shape mismatches, non-finite inputs or a time range
            inconsistent with the sample grid.
    """

    if not isinstance(plan, ResponsePlan) or not isinstance(state, ResponseState):
        raise ResponseError("plan/state must be ResponsePlan/ResponseState")
    arr = np.asarray(inputs, dtype=float)
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.ndim != 2:
        raise ResponseError("inputs must be 1-D or 2-D (n, channels)")
    if not np.all(np.isfinite(arr)):
        raise ResponseError("inputs contain non-finite values")
    n = arr.shape[0]
    expected_end = (state.sample_index + n) * plan.dt
    if not math.isfinite(float(until_s)) or abs(expected_end - float(until_s)) > 1e-9 * max(
        plan.dt, abs(float(until_s))
    ):
        raise ResponseError(
            f"input block ends at {expected_end:.12g} s, not until_s={float(until_s):.12g} s"
        )
    values, new_state = _step_filter(plan, state, arr)
    times = (state.sample_index + np.arange(n)) * plan.dt
    return ResponseBlock(
        times_s=times,
        values=values,
        state=new_state,
        covariance=None,
        unit=plan.unit,
        plan_version=plan.version,
    )


def response_matrix(plan: ResponsePlan, n_out: int, n_in: int | None = None) -> np.ndarray:
    """Lower Toeplitz matrix ``H`` mapping input samples to output samples."""
    if n_out < 0:
        raise ResponseError("n_out must be non-negative")
    if n_in is None:
        n_in = n_out
    if n_in < 0:
        raise ResponseError("n_in must be non-negative")
    h = plan.impulse_response(max(1, min(plan.impulse_samples or 1, n_out + 1)))
    if plan.kind == "fir":
        coeffs = np.asarray(plan.fir_coeffs, dtype=float)
        coeffs = coeffs * (plan.dc_gain / coeffs.sum())
        h = coeffs
    elif plan.kind == "identity":
        h = np.array([plan.dc_gain])
    else:
        a = plan.pole
        n_h = max(1, n_out + 1)
        h = plan.dc_gain * (1.0 - a) * a ** np.arange(n_h)
    delay = plan.delay_samples
    matrix = np.zeros((n_out, n_in), dtype=float)
    for i in range(n_out):
        src = i - delay
        if src < 0:
            continue
        for m, coeff in enumerate(h):
            j = src - m
            if j < 0:
                break
            if j < n_in:
                matrix[i, j] += float(coeff)
    return matrix


def readout_covariance(
    H: np.ndarray,
    *,
    input_cov: np.ndarray | None = None,
    full_gram: np.ndarray | None = None,
    residual_atol: float = 1e-10,
) -> np.ndarray:
    """Joint covariance of linear readouts with vacuum completion.

    Args:
        H: Signal-subspace readout map ``(n_out, n_in)``.
        input_cov: Input covariance ``V_in`` (defaults to vacuum ``I/2``).
        full_gram: Full kernel Gram ``G`` of the readout functions. Defaults to
            ``H Hᵀ`` (readouts lie entirely in the declared orthonormal input
            modes; no extra residual vacuum is added).
        residual_atol: Tolerance for checking ``G − H Hᵀ`` is PSD.

    Returns:
        ``H V_in Hᵀ + (G − H Hᵀ)/2``.
    """
    h = np.asarray(H, dtype=float)
    if h.ndim != 2:
        raise ResponseError("H must be a 2-D matrix")
    n_out, n_in = h.shape
    if input_cov is None:
        v_in = 0.5 * np.eye(n_in)
    else:
        v_in = np.asarray(input_cov, dtype=float)
        if v_in.shape != (n_in, n_in):
            raise ResponseError("input_cov shape does not match H columns")
    gram = h @ h.T if full_gram is None else np.asarray(full_gram, dtype=float)
    if gram.shape != (n_out, n_out):
        raise ResponseError("full_gram shape does not match H rows")
    residual = gram - h @ h.T
    residual = 0.5 * (residual + residual.T)
    if np.min(np.linalg.eigvalsh(residual)) < -residual_atol:
        raise ResponseError(
            "full kernel Gram is smaller than H Hᵀ; signal subspace is not contained"
        )
    cov = h @ v_in @ h.T + 0.5 * residual
    return np.asarray(0.5 * (cov + cov.T), dtype=float)


def joint_noise_covariance(plans: Sequence[ResponsePlan], n_samples: int) -> np.ndarray:
    """Electronic + shared noise covariance across several output channels.

    Rows/cols are ordered ``(plan, sample)`` flattened as
    ``[plan0 sample0..N-1, plan1 sample0..N-1, ...]``.  Independent electronic
    noise is added on each diagonal; a shared noise source injects the *same*
    trajectory variance on each channel sharing ``shared_noise_id`` (only
    once per source, cross-correlated across channels), never independent
    copies of the same physical noise.
    """
    if n_samples < 0:
        raise ResponseError("n_samples must be non-negative")
    total = len(plans) * n_samples
    cov = np.zeros((total, total), dtype=float)
    for p_idx, plan in enumerate(plans):
        sl = slice(p_idx * n_samples, (p_idx + 1) * n_samples)
        cov[sl, sl] += plan.electronic_noise_var * np.eye(n_samples)
        if plan.shared_noise_id is not None:
            cov[sl, sl] += plan.shared_noise_var * np.eye(n_samples)
    for i, plan_i in enumerate(plans):
        if plan_i.shared_noise_id is None:
            continue
        for j, plan_j in enumerate(plans):
            if j <= i or plan_j.shared_noise_id != plan_i.shared_noise_id:
                continue
            shared = min(plan_i.shared_noise_var, plan_j.shared_noise_var)
            sl_i = slice(i * n_samples, (i + 1) * n_samples)
            sl_j = slice(j * n_samples, (j + 1) * n_samples)
            cov[sl_i, sl_j] += shared * np.eye(n_samples)
            cov[sl_j, sl_i] += shared * np.eye(n_samples)
    return cov


def compile_response(
    receiver: Any,
    basis: Any,
    grid: Any,
) -> ResponsePlan:
    """Compile a response plan from receiver metadata, basis and grid.

    Args:
        receiver: Receiver map/decision or mapping carrying ``kind`` etc.
        basis: Basis mapping or object with ``period_s``/``dt`` and ``version``.
        grid: Mapping with response configuration: ``kind``, ``fc_hz``,
            ``fir_coeffs``, ``dc_gain``, ``delay_s``, ``unit``,
            ``electronic_noise_var``, ``shared_noise_id``, ``shared_noise_var``.

    Returns:
        A validated :class:`ResponsePlan`.
    """
    g = dict(grid) if isinstance(grid, Mapping) else {}
    receiver_map = receiver if isinstance(receiver, Mapping) else {}
    kind = g.get("kind", "identity")
    if kind not in {"identity", "fir", "single_pole"}:
        raise ResponseError(f"unsupported response kind {kind!r}")
    if "dt" in g:
        dt = float(g["dt"])
    elif hasattr(basis, "period_s"):
        dt = float(basis.period_s)
    elif isinstance(basis, Mapping) and "period_s" in basis:
        dt = float(basis["period_s"])
    else:
        raise ResponseError("cannot determine sample spacing dt from basis")
    unit = g.get(
        "unit",
        receiver_map.get("unit", getattr(receiver, "unit", "normalized")),
    )
    noise_ref = g.get("injection_reference_plane", "adc_input")
    if g.get("non_causal", False):
        raise ResponseError("non-causal response configurations are rejected")
    if kind == "single_pole" and "fc_hz" not in g:
        raise ResponseError("single_pole response requires fc_hz")
    return ResponsePlan(
        kind=kind,
        dt=dt,
        fir_coeffs=tuple(g.get("fir_coeffs", ())),
        fc_hz=g.get("fc_hz"),
        dc_gain=float(g.get("dc_gain", 1.0)),
        delay_s=float(g.get("delay_s", 0.0)),
        unit=str(unit),
        initial_state=str(g.get("initial_state", "zero")),
        electronic_noise_var=float(g.get("electronic_noise_var", 0.0)),
        shared_noise_id=g.get("shared_noise_id"),
        shared_noise_var=float(g.get("shared_noise_var", 0.0)),
        injection_reference_plane=str(noise_ref),
    )
