"""Independent per-round sampling for fixed linear homodyne TDM networks.

P1's ``measurement_mode="sample"`` path conditions one joint state at a time.
For a fixed linear network with fixed homodyne angles and no feed-forward the
conditional covariance after each observation is common to all independent
repeats (it does not depend on the sampled value), while only the conditional
mean differs per repeat.  :func:`sample_batches` processes a batch of repeats
together: one shared covariance ``V``, one conditional-mean row per repeat,
and the same per-event RNG identity (``seed, repeat, source, event key``) as
the single-round path.  When only a subset of homodyne events is requested,
all other homodyne events are traced out without sampling; in a linear
feedback-free network this leaves the joint marginal distribution of the
requested readouts exactly unchanged.

The statistics helpers use ``ddof=1`` and the Bonferroni/F-distribution
simultaneous interval for a ratio of two independent sample variances:

    r = s_signal^2 / s_vacuum^2
    [r_L, r_U] = [r_hat / F_{1-alpha/(2m)}, r_hat / F_{alpha/(2m)}]
    [D_L, D_U] = [-10 log10 r_U, -10 log10 r_L]

with ``m`` simultaneous comparisons (default four nullifiers, overall
``alpha=0.05``).  Invalid estimates carry NaN values and an explicit reason.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import stats as _scipy_stats

from cvsim.gaussian.state import GaussianState
from cvsim.tdm import runtime as _runtime
from cvsim.tdm._gates import apply_local_gate_inplace, local_affine
from cvsim.tdm._validation import is_finite_real, is_int
from cvsim.tdm.compiler import Plan, PlannedEvent
from cvsim.tdm.config import RunConfig, input_for, validate_config
from cvsim.tdm.errors import BudgetError, RunError, StateError
from cvsim.tdm.measurement import event_rng
from cvsim.tdm.network import (
    MEASUREMENT_KINDS,
    OPTICAL_GATE_KINDS,
    SOURCE_KINDS,
    EventKey,
)
from cvsim.tdm.state import TdmState

_HOMODYNE_EPS = 1e-14


@dataclass
class BatchSampleResult:
    """Per-repeat sampled readouts and shared final conditional state.

    Attributes:
        repeat_ids: Repeat indices in the order of the row arrays.
        readouts: Sampled homodyne outcomes keyed by readout event key; each
            value is a float array with shape ``(len(repeat_ids),)``.
        means: Final conditional mean matrix, shape ``(num_repeats, 2*nmode)``
            in xxpp order aligned with ``mode_ids``.
        covariance: Shared final conditional covariance ``(2*nmode, 2*nmode)``.
        mode_ids: Stable live mode ids in physical (xxpp) order.
        slots: Number of executed cold-start slots.
        batches: Chunk sizes actually used (memory-budget batching evidence).
        sampled_keys: Homodyne event keys that were sampled (not traced out).
    """

    repeat_ids: tuple[int, ...]
    readouts: dict[EventKey, np.ndarray]
    means: np.ndarray
    covariance: np.ndarray
    mode_ids: tuple[Any, ...]
    slots: int
    batches: tuple[int, ...]
    sampled_keys: tuple[EventKey, ...]
    path: str = "batch-shared-covariance"

    def readout_matrix(self, keys: Sequence[EventKey]) -> np.ndarray:
        """Return an ``(repeats, len(keys))`` float matrix in key order."""

        columns = []
        for key in keys:
            if key not in self.readouts:
                raise RunError(f"readout {key} was not sampled or extracted")
            columns.append(self.readouts[key])
        return np.column_stack(columns) if columns else np.zeros((len(self.repeat_ids), 0))


def _all_homodyne_keys(plan: Plan, slots: int) -> tuple[EventKey, ...]:
    keys = []
    for slot in range(slots):
        for event in plan.events:
            if event.kind == "homodyne":
                keys.append(EventKey(event.instance, "out", slot, "homodyne"))
    return tuple(keys)


def _validate_batch_request(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    repeat_ids: Sequence[int],
    batch_size: int,
    observed_keys: Sequence[EventKey] | None,
) -> tuple[tuple[int, ...], frozenset[EventKey] | None]:
    validate_config(plan, config)
    if config.measurement_mode != "sample":
        raise RunError(
            "sample_batches requires measurement_mode='sample'; replay/mean are not sampled"
        )
    if config.readouts:
        raise RunError("sample mode does not use replay readout records")
    if plan.feedforward:
        raise RunError(
            "batch shared-covariance sampling requires a fixed network without feed-forward"
        )
    heterodynes = sorted(
        {event.instance for event in plan.events if event.kind == "heterodyne"}
    )
    if heterodynes:
        raise RunError(
            "batch sampling supports only homodyne measurements; "
            f"heterodyne device {heterodynes[0]!r} is not supported"
        )
    if not is_int(slots) or slots < 1:
        raise RunError("slots must be a positive integer")
    if not is_int(batch_size) or batch_size < 1:
        raise RunError("batch_size must be a positive integer")
    if isinstance(repeat_ids, (str, bytes)) or not isinstance(repeat_ids, Sequence):
        raise RunError("repeat_ids must be a sequence of non-negative integers")
    ids = tuple(repeat_ids)
    if not ids:
        raise RunError("at least one repeat id is required")
    if any(not is_int(rep) or rep < 0 for rep in ids):
        raise RunError("repeat_ids must be non-negative integers")
    if len(set(ids)) != len(ids):
        raise RunError("repeat_ids must be distinct")
    homodynes = {event.instance for event in plan.events if event.kind == "homodyne"}
    if not homodynes:
        raise RunError("batch sampling requires at least one homodyne device")
    if observed_keys is None:
        return ids, None
    keys = tuple(observed_keys)
    seen: set[EventKey] = set()
    for key in keys:
        if not isinstance(key, EventKey):
            raise RunError("observed_keys must contain EventKey values")
        if key in seen:
            raise RunError(f"duplicate observed key {key}")
        seen.add(key)
        if key.op != "homodyne":
            raise RunError(f"observed key {key} is not a homodyne readout")
        if key.instance not in homodynes:
            raise RunError(f"observed key {key} has no homodyne device in the plan")
        if not is_int(key.slot) or key.slot < 0 or key.slot >= slots:
            raise RunError(
                f"observed key {key} lies outside the executed slots [0,{slots})"
            )
    return ids, frozenset(keys)


def sample_batches(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    repeat_ids: Sequence[int],
    batch_size: int = 64,
    observed_keys: Sequence[EventKey] | None = None,
) -> BatchSampleResult:
    """Run independent cold-start repeats with a shared conditional covariance.

    For every homodyne event the common covariance blocks ``v = V u`` and
    ``sigma = u^T V u`` are computed once per batch.  Each repeat keeps its own
    conditional mean row ``r_i``; the outcome is drawn with the same
    per-(seed, repeat, source, key) RNG identity as the P1 single-round path:

        mu_i = u . r_i
        y_i  = rng_i.normal(mu_i, sqrt(sigma))
        r_i <- r_i + v (y_i - mu_i) / sigma
        V   <- V - v v^T / sigma

    The measured mode is then removed for all repeats.  When ``observed_keys``
    is given, other homodyne inputs are traced out (discarded) without
    sampling; in a linear feedback-free network this does not change the
    marginal distribution of the requested readouts.  With
    ``observed_keys=None`` every homodyne is sampled, so the batch result is
    bitwise-comparable to P1 ``measurement_mode="sample"`` at the same seed and
    repeat (up to floating-point ordering).

    Args:
        plan: Compiled plan with no feed-forward and only homodyne measurement.
        config: Validated run config with ``measurement_mode="sample"``.
        slots: Number of slots in the cold-start window, starting at slot 0.
        repeat_ids: Distinct non-negative repeat indices in output row order.
        batch_size: Maximum number of repeat mean rows held per batch.  When
            ``config.budget_bytes`` is set and the requested chunk does not
            fit, the largest chunk within ``min(batch_size, repeat_ids)`` that
            fits the estimate is used for every batch.
        observed_keys: Optional homodyne event keys to actually sample; all
            other homodyne events are traced out.

    Returns:
        :class:`BatchSampleResult` with readouts for every sampled key,
        per-repeat final means and the shared final covariance.

    Raises:
        RunError: for an unsupported network/config/request.
        StateError: if the batch state fails a structural/slot-end check.
        BudgetError: if even a chunk of one repeat does not fit
            ``config.budget_bytes``.
    """

    ids, observed = _validate_batch_request(
        plan,
        config,
        slots=slots,
        repeat_ids=repeat_ids,
        batch_size=batch_size,
        observed_keys=observed_keys,
    )
    all_keys = _all_homodyne_keys(plan, slots)
    sampled_keys = (
        all_keys
        if observed is None
        else tuple(key for key in all_keys if key in observed)
    )
    chunk_size = min(batch_size, len(ids))
    if config.budget_bytes is not None:
        from cvsim.tdm.budget import enforce_stream_budget, estimate_stream_memory

        budget = config.budget_bytes
        budget_kwargs: dict[str, Any] = {
            "slots": slots,
            "repeats": len(ids),
            "sampled_event_count": len(sampled_keys),
        }
        try:
            enforce_stream_budget(
                plan, config, None, batch_size=chunk_size, **budget_kwargs
            )
        except BudgetError:
            smallest = estimate_stream_memory(
                plan, config, None, batch_size=1, **budget_kwargs
            )
            if smallest["estimated_peak_bytes"] > budget:
                raise BudgetError(
                    "stream memory estimate "
                    f"{smallest['estimated_peak_bytes']} bytes > budget {budget} bytes "
                    "even at chunk size 1 "
                    f"(mode_peak={smallest['mode_peak']}, "
                    f"moment_pending={smallest['moment_pending_bytes']} bytes, "
                    f"batch_outputs={smallest['batch_working_bytes']} bytes)"
                ) from None
            # The estimate varies with chunk size only through the monotonically
            # increasing batch chunk mean rows, so binary search for the largest
            # chunk whose estimate fits.
            low, high, best = 1, chunk_size - 1, 1
            while low <= high:
                mid = (low + high) // 2
                trial = estimate_stream_memory(
                    plan, config, None, batch_size=mid, **budget_kwargs
                )
                if trial["estimated_peak_bytes"] <= budget:
                    best = mid
                    low = mid + 1
                else:
                    high = mid - 1
            chunk_size = best
    total = len(ids)
    readout_arrays = {
        key: np.full(total, np.nan, dtype=float) for key in sampled_keys
    }
    expected_modes: tuple[Any, ...] | None = None
    expected_covariance: np.ndarray | None = None
    final_means: np.ndarray | None = None
    chunk_sizes: list[int] = []

    for chunk_start in range(0, total, chunk_size):
        chunk_ids = ids[chunk_start : chunk_start + chunk_size]
        chunk_sizes.append(len(chunk_ids))
        chunk_end = chunk_start + len(chunk_ids)
        state = _runtime.initialize(plan, config)
        state.tdm.set_uncertainty_checks(False)
        nmodes = state.tdm.nmode
        R = np.zeros((len(chunk_ids), 2 * nmodes), dtype=float)
        for slot in range(slots):
            _runtime._begin_slot(plan, state)
            for event in plan.events:
                R = _execute_batch_event(
                    plan, config, state, event, slot, R, chunk_ids,
                    observed, readout_arrays, chunk_start, chunk_end,
                )
            state.tdm.validate(uncertainty=True)
            state.slot_open = False
            state.slot += 1
            state.logs.clear()
            state.readouts.clear()
            state.consumed.clear()
            state.named_outputs.clear()
            state.delay_available.clear()
            state.slices.clear()
            state.tdm.compact_retired(state.slot)
        state.tdm.validate(uncertainty=True)
        modes = tuple(state.tdm.mode_ids)
        if expected_modes is None:
            expected_modes = modes
            expected_covariance = state.tdm.state.V.copy()
            final_means = np.empty((total, R.shape[1]), dtype=float)
            final_means[chunk_start:chunk_end] = R
        else:
            assert expected_covariance is not None and final_means is not None
            if modes != expected_modes:
                raise StateError("batch chunks ended with different live mode ids")
            if state.tdm.state.V.shape != expected_covariance.shape or not np.allclose(
                state.tdm.state.V, expected_covariance, atol=1e-12, rtol=0
            ):
                raise StateError("batch chunks ended with different covariance")
            final_means[chunk_start:chunk_end] = R

    if expected_modes is None or expected_covariance is None or final_means is None:
        raise StateError("batch sampler produced no chunks")
    if final_means.shape[0] != total:
        raise StateError("batch final mean matrix has the wrong row count")
    if not np.all(np.isfinite(final_means)) or not np.all(np.isfinite(expected_covariance)):
        raise StateError("batch sampler produced non-finite final state")
    for key in sampled_keys:
        if not np.all(np.isfinite(readout_arrays[key])):
            raise StateError(f"batch sampler did not fill every outcome for {key}")
    return BatchSampleResult(
        repeat_ids=ids,
        readouts=readout_arrays,
        means=final_means,
        covariance=expected_covariance,
        mode_ids=expected_modes,
        slots=slots,
        batches=tuple(chunk_sizes),
        sampled_keys=sampled_keys,
    )


def _remove_batch_columns(R: np.ndarray, physical: int, nmode: int) -> np.ndarray:
    keep = [
        index for index in range(2 * nmode)
        if index != physical and index != nmode + physical
    ]
    return R[:, keep]


def _batch_measure(
    tdm: TdmState,
    R: np.ndarray,
    repeat_ids: Sequence[int],
    mode: Any,
    phi: float,
    key: EventKey,
    seed: int,
) -> tuple[np.ndarray, np.ndarray]:
    physical = tdm.physical(mode)
    if physical is None or tdm.status(mode) != "active":
        raise RunError(f"measurement input mode {mode!r} is not active")
    m = tdm.nmode
    u = np.zeros(2 * m, dtype=float)
    u[physical] = math.cos(phi)
    u[m + physical] = math.sin(phi)
    V = tdm.state.V
    v = V @ u
    sigma = float(u @ v)
    if not math.isfinite(sigma) or sigma <= _HOMODYNE_EPS:
        raise RunError(f"{key}: homodyne variance is not positive ({sigma!r})")
    root = math.sqrt(sigma)
    mu = R @ u
    outcomes = np.empty(len(repeat_ids), dtype=float)
    for index, repeat_id in enumerate(repeat_ids):
        rng = event_rng(seed, int(repeat_id), "homodyne", key)
        value = float(rng.normal(float(mu[index]), root))
        if not math.isfinite(value):
            raise RunError(f"{key}: sampled non-finite homodyne outcome")
        outcomes[index] = value
    conditioned = V - np.outer(v, v) / sigma
    conditioned = 0.5 * (conditioned + conditioned.T)
    updated = R + ((outcomes - mu) / sigma)[:, None] * v[None, :]
    updated = _remove_batch_columns(updated, physical, m)
    keep = [
        index for index in range(2 * m)
        if index != physical and index != m + physical
    ]
    reduced_v = conditioned[np.ix_(keep, keep)]
    reduced_v = 0.5 * (reduced_v + reduced_v.T)
    new_state = GaussianState(V=reduced_v, rbar=updated[0].copy())
    tdm._remove_mode_with_state(mode, new_state, "consumed")
    return updated, outcomes


def _execute_batch_event(
    plan: Plan,
    config: RunConfig,
    state: _runtime.RunState,
    event: PlannedEvent,
    slot: int,
    R: np.ndarray,
    repeat_ids: Sequence[int],
    observed: frozenset[EventKey] | None,
    readout_arrays: dict[EventKey, np.ndarray],
    chunk_start: int,
    chunk_end: int,
) -> np.ndarray:
    kind = event.kind
    if kind in SOURCE_KINDS:
        mode = EventKey(event.instance, "out", slot, kind)
        input_state = input_for(
            plan,
            config,
            event.instance,
            slot,
            drain_from=state.drain_from,
        )
        single = state.tdm._single_state(input_state)
        old_modes = state.tdm.nmode
        state.tdm.inject(mode, input_state)
        expanded = np.zeros((R.shape[0], 2 * (old_modes + 1)), dtype=float)
        expanded[:, :old_modes] = R[:, :old_modes]
        expanded[:, old_modes + 1 : old_modes + 1 + old_modes] = R[:, old_modes:]
        expanded[:, old_modes] = single.rbar[0]
        expanded[:, (old_modes + 1) + old_modes] = single.rbar[1]
        state.tdm.state.rbar[:] = expanded[0]
        state.named_outputs[mode] = mode
        return expanded

    if kind in OPTICAL_GATE_KINDS:
        inputs = tuple(
            _runtime._consume_input(plan, state, event, port_input, slot)
            for port_input in event.inputs
        )
        physical_raw = [state.tdm.physical(mode) for mode in inputs]
        if any(index is None for index in physical_raw):
            raise StateError(f"{event.instance}: gate input has no physical index")
        physical = [int(index) for index in physical_raw if index is not None]
        params = _runtime._resolve_params(plan, state, event, slot)
        X, _Y, d = local_affine(kind, params)
        m = state.tdm.nmode
        J = physical + [m + index for index in physical]
        old_columns = R[:, J].copy()
        state.tdm.state.rbar[:] = R[0]
        X_actual = apply_local_gate_inplace(state.tdm.state, kind, params, physical)
        R[:, J] = old_columns @ X_actual.T + d[None, :]
        outputs = tuple(
            EventKey(event.instance, port, slot, kind) for port in event.output_ports
        )
        state.tdm.replace_modes(inputs, outputs, state.tdm.state, _trusted=True)
        for output in outputs:
            state.named_outputs[output] = output
        state.tdm.state.rbar[:] = R[0]
        return R

    if kind in MEASUREMENT_KINDS:
        if kind != "homodyne":
            raise RunError(
                f"{event.instance}: batch sampling supports only ideal homodyne"
            )
        mode = _runtime._consume_input(plan, state, event, event.inputs[0], slot)
        params = _runtime._resolve_params(plan, state, event, slot)
        key = EventKey(event.instance, "out", slot, kind)
        if observed is None or key in observed:
            phi = float(params["phi"])
            updated, outcomes = _batch_measure(
                state.tdm, R, repeat_ids, mode, phi, key, config.seed
            )
            if key not in readout_arrays:
                raise StateError(f"sampled key {key} has no output buffer")
            readout_arrays[key][chunk_start:chunk_end] = outcomes
            state.tdm.state.rbar[:] = updated[0]
            return updated
        physical_index = state.tdm.physical(mode)
        if physical_index is None:
            raise RunError(f"measurement input mode {mode!r} is not active")
        m = state.tdm.nmode
        state.tdm.discard(mode)
        updated = _remove_batch_columns(R, physical_index, m)
        state.tdm.state.rbar[:] = updated[0]
        return updated

    if kind == "discard":
        mode = _runtime._consume_input(plan, state, event, event.inputs[0], slot)
        physical_index = state.tdm.physical(mode)
        if physical_index is None:
            raise RunError(f"discard input mode {mode!r} is not active")
        m = state.tdm.nmode
        state.tdm.discard(mode)
        updated = _remove_batch_columns(R, physical_index, m)
        state.tdm.state.rbar[:] = updated[0]
        return updated

    if kind == "keep":
        mode = _runtime._consume_input(plan, state, event, event.inputs[0], slot)
        state.tdm.keep(mode)
        return R

    if kind == "delay":
        mode = _runtime._consume_input(plan, state, event, event.inputs[0], slot)
        if state.tdm.status(mode) != "active":
            raise StateError(f"{event.instance}: delay input is not active")
        state.tdm.move_to_in_flight(
            mode, event.instance, slot + plan.delays[event.instance]
        )
        return R

    raise RunError(f"{event.instance}: unsupported device kind {kind!r}")


@dataclass(frozen=True)
class VarianceEstimate:
    """Unbiased sample variance of one linear readout combination.

    ``valid=False`` results carry NaN ``variance`` and an explicit reason:
    ``"insufficient_samples"`` (fewer than two finite combinations),
    ``"nonfinite_variance"`` or ``"nonpositive_variance"``.  ``lost_count``
    counts rounds with a missing/non-finite input reading (NaN in the readout
    array).
    """

    variance: float
    valid: bool
    valid_count: int
    lost_count: int
    total: int
    reason: str | None


def linear_combination_variance(
    readouts: Mapping[EventKey, Sequence[float]],
    terms: Sequence[tuple[EventKey, float]],
) -> VarianceEstimate:
    """Compute ddof=1 sample variance of a fixed readout combination.

    Args:
        readouts: Mapping from readout event key to per-round values.
        terms: Non-empty ``(key, weight)`` terms with finite real weights.

    Returns:
        A :class:`VarianceEstimate`; invalid results never zero-fill.

    Raises:
        RunError: for empty/invalid terms, missing keys or length mismatch.
    """

    terms_tuple = tuple(terms)
    if not terms_tuple:
        raise RunError("a linear combination needs at least one (key, weight) term")
    arrays: list[np.ndarray] = []
    weights: list[float] = []
    length: int | None = None
    for key, weight in terms_tuple:
        if not isinstance(key, EventKey):
            raise RunError("linear combination keys must be EventKey values")
        if not is_finite_real(weight):
            raise RunError("linear combination weights must be finite real numbers")
        if key not in readouts:
            raise RunError(f"missing readout series for {key}")
        array = np.asarray(readouts[key], dtype=float)
        if array.ndim != 1:
            raise RunError(f"readout series for {key} must be one-dimensional")
        if length is None:
            length = array.shape[0]
        elif array.shape[0] != length:
            raise RunError("readout series lengths do not match")
        arrays.append(array)
        weights.append(float(weight))
    assert length is not None
    combined = np.zeros(length, dtype=float)
    for array, weight in zip(arrays, weights, strict=True):
        combined += weight * array
    finite = np.isfinite(combined)
    valid_count = int(finite.sum())
    lost_count = length - valid_count
    if valid_count < 2:
        return VarianceEstimate(
            variance=float("nan"),
            valid=False,
            valid_count=valid_count,
            lost_count=lost_count,
            total=length,
            reason="insufficient_samples",
        )
    finite_values = combined[finite]
    variance = float(np.var(finite_values, ddof=1))
    if not math.isfinite(variance):
        return VarianceEstimate(
            variance=float("nan"),
            valid=False,
            valid_count=valid_count,
            lost_count=lost_count,
            total=length,
            reason="nonfinite_variance",
        )
    if variance <= 0.0:
        return VarianceEstimate(
            variance=float("nan"),
            valid=False,
            valid_count=valid_count,
            lost_count=lost_count,
            total=length,
            reason="nonpositive_variance",
        )
    return VarianceEstimate(
        variance=variance,
        valid=True,
        valid_count=valid_count,
        lost_count=lost_count,
        total=length,
        reason=None,
    )


@dataclass(frozen=True)
class VarianceRatioInterval:
    """Bonferroni simultaneous interval for a signal/vacuum variance ratio."""

    ratio: float
    ratio_low: float
    ratio_high: float
    db_low: float
    db_high: float
    alpha: float
    comparisons: int
    df_signal: int
    df_vacuum: int
    valid: bool
    reason: str | None
    signal: VarianceEstimate
    vacuum: VarianceEstimate


def variance_ratio_interval(
    signal: VarianceEstimate,
    vacuum: VarianceEstimate,
    *,
    alpha: float = 0.05,
    comparisons: int = 4,
) -> VarianceRatioInterval:
    """Bonferroni/F interval for ``s_signal^2 / s_vacuum^2`` and dB ratio.

    Uses ``tail = alpha / (2 * comparisons)`` per F tail (e.g. alpha=0.05,
    four comparisons -> alpha/8 = 0.00625) and
    ``D_L = -10 log10(r_U)``, ``D_U = -10 log10(r_L)``.
    """

    if not is_finite_real(alpha) or not (0.0 < float(alpha) < 1.0):
        raise RunError("alpha must be a real number in (0, 1)")
    if not is_int(comparisons) or comparisons < 1:
        raise RunError("comparisons must be a positive integer")

    def invalid(reason: str) -> VarianceRatioInterval:
        nan = float("nan")
        return VarianceRatioInterval(
            ratio=nan,
            ratio_low=nan,
            ratio_high=nan,
            db_low=nan,
            db_high=nan,
            alpha=float(alpha),
            comparisons=int(comparisons),
            df_signal=max(signal.valid_count - 1, 0),
            df_vacuum=max(vacuum.valid_count - 1, 0),
            valid=False,
            reason=reason,
            signal=signal,
            vacuum=vacuum,
        )

    if not signal.valid:
        return invalid(f"signal_invalid:{signal.reason}")
    if not vacuum.valid:
        return invalid(f"vacuum_invalid:{vacuum.reason}")
    if not (math.isfinite(signal.variance) and math.isfinite(vacuum.variance)):
        return invalid("nonfinite_variance")
    if signal.variance <= 0.0 or vacuum.variance <= 0.0:
        return invalid("nonpositive_denominator")
    df_signal = signal.valid_count - 1
    df_vacuum = vacuum.valid_count - 1
    if df_signal < 1 or df_vacuum < 1:
        return invalid("insufficient_degrees_of_freedom")
    tail = float(alpha) / (2.0 * int(comparisons))
    f_low = float(_scipy_stats.f.ppf(tail, df_signal, df_vacuum))
    f_high = float(_scipy_stats.f.ppf(1.0 - tail, df_signal, df_vacuum))
    ratio = float(signal.variance / vacuum.variance)
    ratio_low = ratio / f_high
    ratio_high = ratio / f_low
    if not all(math.isfinite(x) and x > 0.0 for x in (ratio, ratio_low, ratio_high)):
        return invalid("nonfinite_interval")
    db_low = -10.0 * math.log10(ratio_high)
    db_high = -10.0 * math.log10(ratio_low)
    return VarianceRatioInterval(
        ratio=ratio,
        ratio_low=ratio_low,
        ratio_high=ratio_high,
        db_low=db_low,
        db_high=db_high,
        alpha=float(alpha),
        comparisons=int(comparisons),
        df_signal=df_signal,
        df_vacuum=df_vacuum,
        valid=True,
        reason=None,
        signal=signal,
        vacuum=vacuum,
    )
