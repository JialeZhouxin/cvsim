"""Streaming memory estimates and pre-allocation budgets for TDM runs.

The existing :func:`cvsim.tdm.expanded.estimate_expanded_memory` is for the
full finite-expansion path only.  This module accounts for the streaming path:

* joint covariance ``V`` (``8 * (2m)^2`` bytes) and mean ``rbar`` (``8 * 2m``);
* one working-state copy made by public steps/snapshots (plus one more full
  state copy per gate for ``local`` gates under ``check_policy="strict"``);
* local gate block workspace (or dense matrix temporaries when dense gates
  are requested);
* in-flight delay queues / mode records and bounded or full-history
  containers (logs, readouts, named outputs, slices);
* pending unconditional moment windows using the exact lower bound
  ``8 * (b + b^2 + 2 m b)`` per window (mean + target covariance + cross
  block) plus small bookkeeping overhead, and completed moment results
  retained in full-history states using ``8 * (b + b^2)`` per result;
* configuration inputs/readout mappings and batch-sampling output buffers.

It is deliberately an estimate with transparent components, not an allocator
tracing tool.  :func:`enforce_stream_budget` raises :class:`BudgetError` before
the first allocation when ``config.budget_bytes`` is below the estimated
working peak.  A growing plan (kept or unconsumed live outputs) reports an
explicit ``growth_reason`` so bounded-run claims cannot silently use it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from cvsim.tdm._validation import is_int
from cvsim.tdm.compiler import Plan
from cvsim.tdm.config import RunConfig, validate_config
from cvsim.tdm.errors import BudgetError, RunError
from cvsim.tdm.moments import MomentQuery, validate_moment_queries

if TYPE_CHECKING:
    from cvsim.tdm.runtime import RunState

_SOURCE_KINDS = {"vacuum", "coherent", "squeezed"}
_OPTICAL_KINDS = {"beamsplitter", "phase", "displace", "loss"}
_MEASUREMENT_KINDS = {"homodyne", "heterodyne"}
_TERMINAL_KINDS = _MEASUREMENT_KINDS | {"discard", "keep"}


def _simulate_mode_counts(
    plan: Plan, config: RunConfig, horizon: int
) -> dict[str, Any]:
    """Symbolically count live modes/records without allocating any state."""

    initial = int(sum(plan.delays.values()))
    count = initial
    records = initial
    mode_peak = initial
    record_peak = initial
    end_counts: list[int] = []
    end_records: list[int] = []
    for _slot in range(horizon):
        for event in plan.events:
            kind = event.kind
            if kind in _SOURCE_KINDS:
                count += 1
                records += 1
            elif kind in _OPTICAL_KINDS:
                records += len(event.output_ports)
            elif kind in _MEASUREMENT_KINDS or kind == "discard":
                count -= 1
            elif kind == "keep" or kind == "delay":
                pass
            else:
                raise RunError(f"{event.instance}: unsupported device kind {kind!r}")
            if count < 0:
                raise RunError("plan would consume more modes than are live")
            mode_peak = max(mode_peak, count)
            record_peak = max(record_peak, records)
        end_counts.append(count)
        end_records.append(records)
        if config.history == "bounded":
            records = count
    net = 0
    if len(end_counts) >= 2:
        net = end_counts[-1] - end_counts[-2]
    else:
        net = end_counts[-1] - initial if end_counts else 0
    return {
        "initial_modes": initial,
        "mode_peak": mode_peak,
        "mode_end_simulated": end_counts[-1] if end_counts else initial,
        "records_peak": record_peak,
        "records_end_simulated": end_records[-1] if end_records else initial,
        "net_modes_per_slot": net,
        "horizon_simulated": horizon,
    }


def _per_slot_event_counts(plan: Plan) -> dict[str, int]:
    logs = 0
    produced = 0
    measurements = 0
    for event in plan.events:
        kind = event.kind
        if kind in _SOURCE_KINDS:
            logs += 1
            produced += 1
        elif kind in _OPTICAL_KINDS:
            logs += len(event.inputs) + len(event.output_ports)
            produced += len(event.output_ports)
        elif kind in _MEASUREMENT_KINDS:
            logs += 1
            measurements += 1
        elif kind == "keep":
            logs += 1
            produced += 1
        elif kind in {"discard", "delay"}:
            logs += 1
        else:
            raise RunError(f"{event.instance}: unsupported device kind {kind!r}")
    arrivals = len(plan.delays)
    logs += arrivals
    produced += arrivals
    return {
        "logs_per_slot": logs,
        "named_outputs_per_slot": produced,
        "measurements_per_slot": measurements,
    }


def _moment_query_peak_windows(query: MomentQuery) -> int:
    offsets = [
        int(term.offset)
        for target in query.targets
        for term in target.terms
    ]
    if not offsets:
        raise RunError(f"query {query.name!r} has no terms")
    max_offset = max(offsets)
    if query.starts:
        intervals = sorted((int(start), int(start) + max_offset) for start in query.starts)
        # Inclusive intervals [start, start+max_offset]: sweep +1 at start,
        # -1 at end+1; the maximum overlap is the processing peak.
        events: list[tuple[int, int]] = []
        for start, end in intervals:
            events.append((start, 1))
            events.append((end + 1, -1))
        events.sort(key=lambda item: (item[0], item[1]))
        active = 0
        peak = 0
        for _position, delta in events:
            active += delta
            peak = max(peak, active)
        return max(peak, 0)
    first_value = query.sliding_first
    if first_value is None:
        raise RunError(f"query {query.name!r} has no start schedule")
    first = int(first_value)
    period = int(query.sliding_period)
    steady_peak = max_offset // period + 1
    if query.sliding_last is None:
        return steady_peak
    total_starts = (int(query.sliding_last) - first) // period + 1
    return max(1, min(steady_peak, total_starts))


def _moment_estimate(
    plan: Plan,
    config: RunConfig,
    queries: Sequence[MomentQuery] | None,
    mode_peak: int,
    slots: int | None,
) -> dict[str, Any]:
    if not queries:
        return {
            "moment_pending_peak_windows": 0,
            "moment_window_bytes": 0,
            "moment_pending_bytes": 0,
            "moment_results_retained": 0,
            "moment_results_bytes": 0,
            "moment_queries": [],
        }
    qtuple = tuple(queries)
    validate_moment_queries(plan, qtuple)
    details: list[dict[str, Any]] = []
    total_windows = 0
    total_bytes = 0
    total_retained = 0
    total_retained_bytes = 0
    for query in qtuple:
        b = len(query.targets)
        max_offset = max(
            int(term.offset) for target in query.targets for term in target.terms
        )
        windows = _moment_query_peak_windows(query)
        formula_bytes = 8 * (b + b * b + 2 * mode_peak * b)
        bookkeeping_bytes = 512
        query_bytes = windows * (formula_bytes + bookkeeping_bytes)
        retained = 0
        if config.history == "full" and slots is not None:
            if query.starts:
                retained = sum(1 for start in query.starts if int(start) + max_offset < int(slots))
            else:
                first_value = query.sliding_first
                if first_value is None:
                    raise RunError(f"query {query.name!r} has no start schedule")
                first = int(first_value)
                period = int(query.sliding_period)
                max_start = int(slots) - 1 - max_offset
                if query.sliding_last is not None:
                    max_start = min(max_start, int(query.sliding_last))
                retained = (max_start - first) // period + 1 if max_start >= first else 0
        retained_bytes = retained * 8 * (b + b * b)
        total_windows += windows
        total_bytes += query_bytes
        total_retained += retained
        total_retained_bytes += retained_bytes
        details.append(
            {
                "query": query.name,
                "targets": b,
                "max_offset": max_offset,
                "pending_peak_windows": windows,
                "window_formula_bytes": formula_bytes,
                "window_bookkeeping_bytes": bookkeeping_bytes,
                "pending_bytes": query_bytes,
                "results_retained": retained,
                "results_bytes": retained_bytes,
            }
        )
    return {
        "moment_pending_peak_windows": total_windows,
        "moment_window_bytes": max(
            (8 * (len(q.targets) + len(q.targets) ** 2 + 2 * mode_peak * len(q.targets)))
            for q in qtuple
        ),
        "moment_pending_bytes": total_bytes,
        "moment_results_retained": total_retained,
        "moment_results_bytes": total_retained_bytes,
        "moment_queries": details,
    }


def _config_input_bytes(config: RunConfig) -> dict[str, int]:
    input_bytes = 0
    input_entries = 0
    for override in config.inputs.values():
        is_mapping = isinstance(override, Mapping)
        is_sequence = isinstance(override, Sequence) and not isinstance(
            override, (str, bytes)
        )
        if is_mapping or is_sequence:
            input_entries += len(override)
        else:
            input_entries += 1
    # Conservative dataclass/container overhead per per-slot InputState entry.
    input_bytes += input_entries * 128
    readout_bytes = len(config.readouts) * 80
    return {
        "config_input_entries": input_entries,
        "config_input_bytes": input_bytes,
        "config_readout_entries": len(config.readouts),
        "config_readout_bytes": readout_bytes,
        "config_input_readout_bytes": input_bytes + readout_bytes,
    }


def estimate_engineering_components(
    *,
    slots: int,
    channels: int = 1,
    points_per_slot: int = 1,
    retain_waveforms: bool = False,
    filter_tail_samples: int = 0,
    filter_delay_samples: int = 0,
    chunk_slots: int = 1,
    sqlite_log_bytes_per_slot: int = 192,
    mode_bytes: int = 0,
    cross_moment_bytes: int = 0,
    container_bytes: int = 0,
) -> dict[str, Any]:
    """Separate engineering-mode working bytes into explicit components.

    The columns follow the T0 lower-bound convention: retained waveforms keep
    one float64 voltage column, one float64 timestamp column, int16 codes and a
    missing flag per point, plus per-block metadata.  Working ADC windows are
    bounded by ``chunk_slots``; archives and SQLite logs grow with committed
    slots regardless of chunking.  All values are estimates, not allocations.
    """
    if not is_int(slots) or slots < 0:
        raise RunError("slots must be a non-negative integer")
    if not is_int(channels) or channels < 1:
        raise RunError("channels must be a positive integer")
    if not is_int(points_per_slot) or points_per_slot < 1:
        raise RunError("points_per_slot must be a positive integer")
    if not is_int(chunk_slots) or chunk_slots < 1:
        raise RunError("chunk_slots must be a positive integer")
    if filter_tail_samples < 0 or filter_delay_samples < 0:
        raise RunError("filter history lengths must be non-negative")
    points = int(slots) * int(channels) * int(points_per_slot)
    sample_float_bytes = points * 8
    timestamp_bytes = points * 8
    code_bytes = points * 2
    missing_bytes = points
    block_count = int(slots) * int(channels)
    block_meta_bytes = block_count * 40
    waveform_columns_bytes = (
        sample_float_bytes + timestamp_bytes + code_bytes + missing_bytes
    )
    archive_bytes = (
        waveform_columns_bytes + block_meta_bytes if retain_waveforms else 0
    )
    # Working ADC block is bounded by one chunk (default one slot).
    working_chunk = min(int(chunk_slots), max(1, int(slots)))
    working_points = working_chunk * int(channels) * int(points_per_slot)
    # float64 analog/observation/actual/nominal/delivery columns + code/flags
    adc_block_bytes = working_points * (5 * 8 + 2 + 1) + working_chunk * int(channels) * 64
    filter_history_bytes = int(channels) * (
        (int(filter_tail_samples) + int(filter_delay_samples) + 1) * 8 + 32
    )
    temporary_bytes = 2 * (2 * int(channels) * int(points_per_slot)) * 8 + 4096
    sqlite_log_bytes = int(slots) * int(sqlite_log_bytes_per_slot)
    # Archive bytes in SQLite + journal duplication (WAL frame copies).
    archive_store_bytes = archive_bytes + (archive_bytes if retain_waveforms else 0)
    total = (
        int(mode_bytes)
        + int(cross_moment_bytes)
        + int(container_bytes)
        + filter_history_bytes
        + adc_block_bytes
        + temporary_bytes
        + archive_bytes
        + sqlite_log_bytes
    )
    commit_envelope = (
        int(mode_bytes)
        + int(cross_moment_bytes)
        + int(container_bytes)
        + filter_history_bytes
        + adc_block_bytes
        + temporary_bytes
        + archive_store_bytes
        + sqlite_log_bytes
    )
    return {
        "slots": int(slots),
        "channels": int(channels),
        "points_per_slot": int(points_per_slot),
        "points": points,
        "single_column_float64_bytes": sample_float_bytes,
        "timestamps_bytes": timestamp_bytes,
        "codes_bytes": code_bytes,
        "missing_bytes": missing_bytes,
        "block_metadata_bytes": block_meta_bytes,
        "mode_bytes": int(mode_bytes),
        "cross_moment_bytes": int(cross_moment_bytes),
        "container_bytes": int(container_bytes),
        "filter_history_bytes": filter_history_bytes,
        "adc_block_bytes": adc_block_bytes,
        "temporary_bytes": temporary_bytes,
        "archive_bytes": archive_bytes,
        "archive_store_bytes": archive_store_bytes,
        "sqlite_log_bytes": sqlite_log_bytes,
        "chunk_slots": working_chunk,
        "working_points": working_points,
        "total_bytes": int(total),
        "storage_envelope_bytes": int(commit_envelope),
    }


def enforce_engineering_budget(
    estimate: Mapping[str, Any], budget_bytes: int | None
) -> dict[str, Any]:
    """Check an engineering budget; chunked working sets are already priced."""
    if budget_bytes is None:
        return {"within_budget": True, "chunk_slots": int(estimate.get("chunk_slots", 1))}
    total = int(estimate.get("total_bytes", 0))
    if total > int(budget_bytes):
        raise BudgetError(
            f"engineering stream estimate {total} bytes > budget {int(budget_bytes)} bytes "
            f"(archive={estimate.get('archive_bytes')} bytes, "
            f"chunk_slots={estimate.get('chunk_slots')})"
        )
    return {"within_budget": True, "chunk_slots": int(estimate.get("chunk_slots", 1))}


def estimate_stream_memory(
    plan: Plan,
    config: RunConfig,
    queries: Sequence[MomentQuery] | None = None,
    *,
    slots: int | None = None,
    batch_size: int | None = None,
    repeats: int = 1,
    sampled_event_count: int | None = None,
    engineering: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Estimate streaming-path live/temporary bytes before allocation.

    Args:
        plan: Compiled immutable plan.
        config: Run configuration (validated here).
        queries: Optional unconditional moment queries; their pending windows
            are counted with ``8*(b+b^2+2*m*b)`` bytes each.  Multiple queries
            count separately; fixed-start windows use their exact overlap
            peak, sliding windows use ``floor(max_offset/period)+1`` capped by
            the finite number of starts.  Completed results retained by
            ``history="full"`` states are counted with ``8*(b+b^2)`` bytes
            each when ``slots`` is known.
        slots: Number of slots to be executed.  If omitted the estimate uses
            a steady-state mode-count horizon and one slot of container
            storage and counts no retained moment results (growth is reported
            via ``growth_reason``).
        batch_size: Optional batch-sampling mean rows held per chunk.  The
            estimate grows with ``min(batch_size, repeats)`` monotonically
            through ``batch_parts["batch_chunk_mean_rows_bytes"]`` only.
        repeats: Total number of independent repeats in batch sampling.
        sampled_event_count: Number of sampled readout event keys whose
            per-repeat output arrays are retained.  Used with ``batch_size``.

    Returns:
        A dictionary of component byte estimates, mode/window counts and an
        explicit ``growth_reason`` (``None`` for bounded non-growing runs).

    Raises:
        RunError: for invalid config/budget/query arguments.
        BudgetError: only :func:`enforce_stream_budget` raises this.
    """

    validate_config(plan, config)
    if slots is not None and (not is_int(slots) or slots < 1):
        raise RunError("slots must be a positive integer or None")
    if batch_size is not None and (not is_int(batch_size) or batch_size < 1):
        raise RunError("batch_size must be a positive integer or None")
    if not is_int(repeats) or repeats < 1:
        raise RunError("repeats must be a positive integer")
    if sampled_event_count is not None and (
        not is_int(sampled_event_count) or sampled_event_count < 0
    ):
        raise RunError("sampled_event_count must be a non-negative integer or None")
    max_delay = max(plan.delays.values(), default=1)
    steady_horizon = max(4, 2 * int(max_delay) + 2)
    horizon = int(slots) if slots is not None else steady_horizon
    counts = _simulate_mode_counts(plan, config, horizon)
    mode_peak = int(counts["mode_peak"])
    per_slot = _per_slot_event_counts(plan)
    history = config.history
    effective_slots = int(slots) if slots is not None else 1
    container_factor = effective_slots if history == "full" else 1
    # Bounded runs release live containers each slot; a single slot bound is
    # enough.  Full history retains them for all executed slots.
    container_bytes = container_factor * (
        per_slot["logs_per_slot"] * 256
        + per_slot["measurements_per_slot"] * 128 * 2  # readouts + consumed
        + per_slot["named_outputs_per_slot"] * 128
    )
    record_peak = int(counts["records_peak"])
    records_bytes = record_peak * 180
    slices_bytes = 0
    growth_reason: str | None = None
    if config.observe:
        if history == "bounded":
            slices_bytes = 0  # validate_config forbids observe with bounded
        else:
            state_bytes = 8 * (2 * mode_peak) ** 2 + 16 * mode_peak
            slices_bytes = effective_slots * len(config.observe) * state_bytes
            if slots is None:
                growth_reason = "full_history_slices_grow_with_slots"
    if history == "full" and slots is None:
        growth_reason = growth_reason or "full_history_containers_grow_with_slots"
    if counts["net_modes_per_slot"] > 0:
        growth_reason = "kept_or_unconsumed_outputs_grow"

    single_cov_bytes = 8 * (2 * mode_peak) ** 2
    single_mean_bytes = 8 * (2 * mode_peak)
    state_bytes = single_cov_bytes + single_mean_bytes
    state_copy_bytes = state_bytes
    strict_local_copy_bytes = 0
    local_bytes = 0
    dense_bytes = 0
    if config.gate_impl == "local":
        if config.check_policy == "strict":
            # apply_local_gate copies the whole V/rbar before updating locally.
            strict_local_copy_bytes = state_bytes
        max_k = 2 if any(event.kind == "beamsplitter" for event in plan.events) else 1
        local_dim = 2 * max_k
        local_bytes = 8 * (
            4 * local_dim * local_dim
            + 2 * local_dim * max(0, 2 * mode_peak - local_dim)
            + local_dim
        )
    else:
        dense_bytes = 4 * state_bytes
    moment = _moment_estimate(plan, config, queries, mode_peak, slots)
    inputs = _config_input_bytes(config)
    batch_bytes = 0
    batch_parts: dict[str, int] = {}
    engineering_extra_bytes = 0
    engineering_breakdown: dict[str, Any] = {}
    if engineering is not None:
        # Engineering readout chains add filter/ADC/archive bytes on top of the
        # P4 stream estimate; they are reported separately so the existing
        # ``estimated_peak_bytes == sum(breakdown_bytes.values())`` invariant
        # stays intact when no engineering configuration is supplied.
        eng_cfg = dict(engineering)
        resolved_slots = int(slots) if slots is not None else 1
        engineering_breakdown = estimate_engineering_components(
            slots=resolved_slots,
            channels=int(eng_cfg.get("channels", 1)),
            points_per_slot=int(eng_cfg.get("points_per_slot", 1)),
            retain_waveforms=bool(eng_cfg.get("retain_waveforms", False)),
            filter_tail_samples=int(eng_cfg.get("filter_tail_samples", 0)),
            filter_delay_samples=int(eng_cfg.get("filter_delay_samples", 0)),
            chunk_slots=int(eng_cfg.get("chunk_slots", 1)),
            sqlite_log_bytes_per_slot=int(eng_cfg.get("sqlite_log_bytes_per_slot", 192)),
            mode_bytes=0,
            cross_moment_bytes=0,
            container_bytes=0,
        )
        engineering_extra_bytes = int(engineering_breakdown["total_bytes"])
    if batch_size is not None:
        chunk = min(int(batch_size), int(repeats))
        chunk_mean_bytes = 8 * (2 * mode_peak) * chunk
        final_means_bytes = 8 * (2 * mode_peak) * int(repeats)
        sampled = int(sampled_event_count or 0)
        readout_output_bytes = 8 * int(repeats) * sampled
        batch_bytes = chunk_mean_bytes + final_means_bytes + readout_output_bytes
        batch_parts = {
            "batch_chunk_mean_rows_bytes": chunk_mean_bytes,
            "batch_final_means_bytes": final_means_bytes,
            "batch_readout_output_bytes": readout_output_bytes,
        }
    queue_modes = int(sum(plan.delays.values()))
    queue_bytes = queue_modes * 128
    estimated_peak = (
        state_bytes
        + state_copy_bytes
        + strict_local_copy_bytes
        + local_bytes
        + dense_bytes
        + moment["moment_pending_bytes"]
        + moment["moment_results_bytes"]
        + container_bytes
        + records_bytes
        + slices_bytes
        + inputs["config_input_readout_bytes"]
        + batch_bytes
        + queue_bytes
    )
    return {
        "slots": int(slots) if slots is not None else None,
        "mode_initial": int(counts["initial_modes"]),
        "mode_peak": mode_peak,
        "mode_end_simulated": int(counts["mode_end_simulated"]),
        "active_mode_peak": mode_peak,
        "queue_modes": queue_modes,
        "records_peak": record_peak,
        "records_bytes": records_bytes,
        "single_covariance_bytes": single_cov_bytes,
        "single_mean_bytes": single_mean_bytes,
        "state_bytes": state_bytes,
        "state_copy_bytes": state_copy_bytes,
        "strict_local_copy_bytes": strict_local_copy_bytes,
        "local_workspace_bytes": local_bytes,
        "dense_workspace_bytes": dense_bytes,
        "moment_pending_peak_windows": moment["moment_pending_peak_windows"],
        "moment_window_bytes": moment["moment_window_bytes"],
        "moment_pending_bytes": moment["moment_pending_bytes"],
        "moment_results_retained": moment["moment_results_retained"],
        "moment_results_bytes": moment["moment_results_bytes"],
        "moment_queries": moment["moment_queries"],
        "history_container_bytes": container_bytes,
        "slice_bytes": slices_bytes,
        "config_input_entries": inputs["config_input_entries"],
        "config_input_bytes": inputs["config_input_bytes"],
        "config_readout_entries": inputs["config_readout_entries"],
        "config_readout_bytes": inputs["config_readout_bytes"],
        "config_input_readout_bytes": inputs["config_input_readout_bytes"],
        "batch_working_bytes": batch_bytes,
        "batch_parts": batch_parts,
        "queue_bytes": queue_bytes,
        "per_slot_counts": per_slot,
        "growth_reason": growth_reason,
        "estimated_peak_bytes": int(estimated_peak + engineering_extra_bytes),
        "budget_bytes": config.budget_bytes,
        "breakdown_bytes": {
            "state": state_bytes,
            "state_copy": state_copy_bytes,
            "strict_local_copy": strict_local_copy_bytes,
            "local_workspace": local_bytes,
            "dense_workspace": dense_bytes,
            "moment_pending": int(moment["moment_pending_bytes"]),
            "moment_results": int(moment["moment_results_bytes"]),
            "history_containers": container_bytes,
            "records": records_bytes,
            "slices": slices_bytes,
            "config_inputs_readouts": inputs["config_input_readout_bytes"],
            "batch_outputs": batch_bytes,
            "queues": queue_bytes,
        },
        **(
            {
                "engineering_bytes": int(engineering_extra_bytes),
                "engineering_breakdown": engineering_breakdown,
            }
            if engineering is not None
            else {}
        ),
    }


def enforce_stream_budget(
    plan: Plan,
    config: RunConfig,
    queries: Sequence[MomentQuery] | None = None,
    **estimate_kwargs: Any,
) -> dict[str, Any]:
    """Preflight ``config.budget_bytes`` against the streaming estimate.

    Raises:
        BudgetError: if the estimate exceeds the configured budget; the
            message names the estimate and budget in bytes.  This checks one
            fixed ``batch_size``; :func:`cvsim.tdm.sampling.sample_batches`
            retries smaller equivalent chunks before rejecting.
    """

    estimate = estimate_stream_memory(plan, config, queries, **estimate_kwargs)
    budget = config.budget_bytes
    if budget is not None and estimate["estimated_peak_bytes"] > budget:
        raise BudgetError(
            "stream memory estimate "
            f"{estimate['estimated_peak_bytes']} bytes > budget {budget} bytes "
            f"(mode_peak={estimate['mode_peak']}, "
            f"moment_pending={estimate['moment_pending_bytes']} bytes, "
            f"batch_outputs={estimate['batch_working_bytes']} bytes)"
        )
    return estimate


def estimate_state_footprint(state: RunState) -> dict[str, int]:
    """Actual-ish live footprint of a RunState for snapshot-copy budgeting."""

    tdm = state.tdm
    v_bytes = int(tdm.state.V.nbytes)
    rbar_bytes = int(tdm.state.rbar.nbytes)
    moment_bytes = 0
    if state.moment_state is not None:
        for window in state.moment_state.pending.values():
            moment_bytes += int(
                window.mean.nbytes + window.covariance.nbytes + window.cross.nbytes
            )
            moment_bytes += len(window.contributions) * 128
        for result in state.moment_state.results:
            moment_bytes += int(result.mean.nbytes + result.covariance.nbytes)
    slice_bytes = 0
    for slice_value in state.slices.values():
        slice_bytes += int(slice_value.state.V.nbytes + slice_value.state.rbar.nbytes)
    entries = (
        len(state.logs) * 256
        + len(state.readouts) * 128
        + len(state.consumed) * 128
        + len(state.named_outputs) * 128
        + len(state.pending_controls) * 160
        + len(tdm.records) * 180
        + len(list(tdm.in_flight)) * 128
        + len(state.delay_available) * 128
        + len(tdm.mode_ids) * 64
    )
    total = (
        v_bytes
        + rbar_bytes
        + moment_bytes
        + slice_bytes
        + entries
    )
    return {
        "covariance_bytes": v_bytes,
        "mean_bytes": rbar_bytes,
        "moment_bytes": moment_bytes,
        "slice_bytes": slice_bytes,
        "records_and_containers_bytes": entries,
        "state_bytes": int(total),
    }


def estimate_snapshot_memory(
    state: RunState, *, extra_state_bytes: int = 0
) -> dict[str, int]:
    """Estimate the peak bytes for holding the state and its snapshot copy."""

    current = estimate_state_footprint(state)
    state_bytes = int(current["state_bytes"]) + max(0, int(extra_state_bytes))
    return {
        "current_state_bytes": state_bytes,
        "snapshot_copy_bytes": state_bytes,
        "estimated_peak_bytes": 2 * state_bytes,
    }


def enforce_snapshot_budget(state: RunState) -> dict[str, int]:
    """Refuse a snapshot copy that would exceed ``state.config.budget_bytes``."""

    estimate = estimate_snapshot_memory(state)
    budget = state.config.budget_bytes
    if budget is not None and estimate["estimated_peak_bytes"] > budget:
        raise BudgetError(
            "snapshot memory estimate "
            f"{estimate['estimated_peak_bytes']} bytes > budget {budget} bytes"
        )
    return estimate


def _validate_optional_batch(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if not is_int(value) or value < 1:
        raise RunError(f"{name} must be a positive integer or None")
    return int(value)


def plan_snapshot_retention(
    snapshot_slots: Sequence[int],
    snapshot_state_bytes: int,
    *,
    snapshot_budget_bytes: int | None,
    policy: str = "latest",
) -> dict[str, Any]:
    """Decide how many requested snapshots a snapshot budget can retain.

    The count is exact for equal-sized copies (the preflight convention).
    A budget that cannot hold even one requested snapshot is rejected before
    any state is allocated.  ``policy="latest"`` keeps the most recent slots
    and ``policy="earliest"`` keeps the earliest slots.
    """

    if snapshot_state_bytes < 0:
        raise RunError("snapshot_state_bytes must be non-negative")
    if snapshot_budget_bytes is not None and (
        not is_int(snapshot_budget_bytes) or snapshot_budget_bytes < 0
    ):
        raise RunError("snapshot_budget_bytes must be a non-negative integer or None")
    if policy not in {"latest", "earliest"}:
        raise RunError("snapshot policy must be 'latest' or 'earliest'")
    resolved = sorted({int(slot) for slot in snapshot_slots})
    if not resolved:
        return {
            "requested_slots": [],
            "retained_slots": [],
            "evicted_slots": [],
            "retained_bytes": 0,
            "requested_bytes": 0,
            "snapshot_budget_bytes": snapshot_budget_bytes,
            "policy": policy,
        }
    if snapshot_state_bytes == 0 or snapshot_budget_bytes is None:
        retain_count = len(resolved)
    else:
        retain_count = int(snapshot_budget_bytes) // int(snapshot_state_bytes)
        if retain_count < 1:
            raise BudgetError(
                "snapshot budget "
                f"{snapshot_budget_bytes} bytes cannot hold one snapshot "
                f"estimate {snapshot_state_bytes} bytes"
            )
        retain_count = min(retain_count, len(resolved))
    retained = resolved[-retain_count:] if policy == "latest" else resolved[:retain_count]
    evicted = [slot for slot in resolved if slot not in set(retained)]
    return {
        "requested_slots": resolved,
        "retained_slots": retained,
        "evicted_slots": evicted,
        "retained_bytes": len(retained) * int(snapshot_state_bytes),
        "requested_bytes": len(resolved) * int(snapshot_state_bytes),
        "snapshot_budget_bytes": snapshot_budget_bytes,
        "policy": policy,
    }


def _mode_peak_state_bytes(mode_peak: int) -> int:
    modes = max(1, int(mode_peak))
    return 8 * (2 * modes) ** 2 + 8 * (2 * modes)


_GROUP_MODE_BOOKKEEPING_BYTES = 64 + 48 + 64
_GROUP_QUEUE_ENTRY_BYTES = 128
_GROUP_STATUS_ENTRY_BYTES = 48


def _grouped_bookkeeping_bound(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    mode_peak: int,
) -> dict[str, int]:
    """Upper bound for ``GroupedState.footprint_bytes`` bookkeeping terms.

    Live ``_mode_group`` / ``_status`` / group-mode maps plus queue entries are
    counted every slot.  With ``history="full"`` consumed/discarded mode
    tombstones stay in ``_status`` for the whole run, so their per-slot growth
    is added explicitly; bounded history compacts them after each slot.
    """

    modes = max(1, int(mode_peak))
    queue_modes = int(sum(plan.delays.values()))
    sources_per_slot = sum(1 for event in plan.events if event.kind in _SOURCE_KINDS)
    gate_kinds = {"beamsplitter", "phase", "displace", "loss"}
    gate_inputs_per_slot = sum(
        len(getattr(event, "inputs", ()) or ())
        for event in plan.events
        if event.kind in gate_kinds
    )
    per_slot_statuses = sources_per_slot + gate_inputs_per_slot
    if config.history == "full" and slots > 0:
        status_entries = queue_modes + int(slots) * per_slot_statuses
    else:
        # Bounded history compacts consumed/discarded tombstones every slot,
        # leaving at most live modes plus one slot's fresh statuses.
        status_entries = modes + per_slot_statuses + queue_modes
    live = (
        modes * _GROUP_MODE_BOOKKEEPING_BYTES
        + queue_modes * _GROUP_QUEUE_ENTRY_BYTES
    )
    status_bytes = int(status_entries) * _GROUP_STATUS_ENTRY_BYTES
    # ``_mode_group`` and group-mode maps hold only live modes; ``_status``
    # holds the counted entries (including tombstones for full history).
    total = modes * (64 + 64) + status_entries * 48 + queue_modes * 128
    return {
        "live_bytes": int(live),
        "archive_status_bytes": int(max(0, total - live)),
        "queue_bytes": int(queue_modes * _GROUP_QUEUE_ENTRY_BYTES),
        "total_bytes": int(total),
    }


def _grouped_diagnostics_bound(
    plan: Plan,
    *,
    slots: int,
    mode_peak: int,
    auto_split: bool,
) -> dict[str, int]:
    """Upper bound for diagnostic ``merge_events`` / ``split_attempts`` lists."""

    multi_input_gates = sum(
        1
        for event in plan.events
        if len(getattr(event, "inputs", ()) or ()) >= 2
    )
    merge_cap = min(256, int(slots) * max(0, multi_input_gates))
    split_cap = min(256, int(slots) * max(1, int(mode_peak))) if auto_split else 0
    return {
        "merge_events_cap": int(merge_cap),
        "split_attempts_cap": int(split_cap),
        "bytes": int(merge_cap * 160 + split_cap * 320),
    }


def estimate_grouping_memory(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    snapshot_slots: Sequence[int] = (),
    snapshot_budget_bytes: int | None = None,
    snapshot_policy: str = "latest",
    retain_records: bool = True,
    event_batch_size: int | None = None,
    record_batch_size: int | None = None,
    queries: Sequence[MomentQuery] | None = None,
    auto_split: bool = False,
) -> dict[str, Any]:
    """Preflight estimate for strict grouped execution.

    The estimate includes working state copies, strict per-event checks,
    grouped event logs, retained measurement records, diagnostic merge/split
    event lists, merge/split copy temporaries and budget-retained snapshots.
    Batched consumers (``retain_records=False`` and/or an event batch size)
    remove the corresponding growing archive terms; they never shrink the
    working state itself.
    """

    if not is_int(slots) or slots < 1:
        raise RunError("slots must be a positive integer")
    _validate_optional_batch("event_batch_size", event_batch_size)
    _validate_optional_batch("record_batch_size", record_batch_size)
    stream = estimate_stream_memory(plan, config, queries, slots=int(slots))
    per_slot = stream["per_slot_counts"]
    mode_peak = int(stream["mode_peak"])
    state_copy = _mode_peak_state_bytes(mode_peak)
    records_retained_bytes = (
        int(slots) * int(per_slot["measurements_per_slot"]) * 180
        if retain_records
        else 0
    )
    events_retained_bytes = (
        int(slots) * int(per_slot["logs_per_slot"]) * 256
        if event_batch_size is None
        else 0
    )
    # Diagnostic lists are capped (256 entries each) but exist for long runs.
    merge_event_entries = 256
    split_attempt_entries = 256
    diagnostics_bytes = merge_event_entries * 256 + split_attempt_entries * 320
    # Merge copies the two input covariance blocks into a new block; split
    # copies the two sides plus scan workspace.  Count both as temporaries.
    merge_copy_bytes = 2 * state_copy
    split_copy_bytes = 2 * state_copy
    bookkeeping = _grouped_bookkeeping_bound(
        plan, config, slots=int(slots), mode_peak=mode_peak
    )
    diagnostics_bound = _grouped_diagnostics_bound(
        plan,
        slots=int(slots),
        mode_peak=mode_peak,
        auto_split=bool(auto_split),
    )
    # A snapshot copies the whole GroupedState: matrices plus live/archived
    # bookkeeping, delay queue entries and diagnostic lists.
    snapshot_bytes = (
        _mode_peak_state_bytes(mode_peak)
        + int(bookkeeping["total_bytes"])
        + int(diagnostics_bound["bytes"])
    )
    requested_snapshots = [int(slot) for slot in snapshot_slots]
    retention = plan_snapshot_retention(
        requested_snapshots,
        snapshot_bytes,
        snapshot_budget_bytes=snapshot_budget_bytes,
        policy=snapshot_policy,
    )
    snapshot_retained_bytes = int(retention["retained_bytes"])
    # Stream already prices queue entries; add live/archived status and mode
    # bookkeeping above that baseline.
    bookmarking_extra = (
        int(bookkeeping["total_bytes"]) - int(bookkeeping["queue_bytes"])
    )
    total = (
        int(stream["estimated_peak_bytes"])
        + bookmarking_extra
        + records_retained_bytes
        + events_retained_bytes
        + diagnostics_bytes
        + merge_copy_bytes
        + split_copy_bytes
        + snapshot_retained_bytes
    )
    return {
        "slots": int(slots),
        "mode_peak": mode_peak,
        "stream_peak_bytes": int(stream["estimated_peak_bytes"]),
        "records_retained_bytes": records_retained_bytes,
        "events_retained_bytes": events_retained_bytes,
        "diagnostics_bytes": diagnostics_bytes,
        "merge_copy_bytes": merge_copy_bytes,
        "split_copy_bytes": split_copy_bytes,
        "snapshot_state_bytes": snapshot_bytes,
        "snapshot_retention": retention,
        "snapshots_retained_bytes": snapshot_retained_bytes,
        "grouped_bookkeeping_bytes": int(bookkeeping["total_bytes"]),
        "grouped_diagnostics_bytes": int(diagnostics_bound["bytes"]),
        "estimated_peak_bytes": int(total),
        "budget_bytes": config.budget_bytes,
        "breakdown_bytes": {
            "stream": int(stream["estimated_peak_bytes"]),
            "grouped_bookkeeping": bookmarking_extra,
            "records_retained": records_retained_bytes,
            "events_retained": events_retained_bytes,
            "diagnostics": diagnostics_bytes,
            "merge_copy": merge_copy_bytes,
            "split_copy": split_copy_bytes,
            "snapshots_retained": snapshot_retained_bytes,
        },
    }


def enforce_grouping_budget(
    estimate: Mapping[str, Any], budget_bytes: int | None
) -> dict[str, Any]:
    """Reject a grouped run whose preflight estimate exceeds budget."""

    if budget_bytes is not None and int(estimate["estimated_peak_bytes"]) > int(
        budget_bytes
    ):
        raise BudgetError(
            "grouped memory estimate "
            f"{estimate['estimated_peak_bytes']} bytes > budget {budget_bytes} bytes "
            f"(stream={estimate['stream_peak_bytes']}, "
            f"records={estimate['records_retained_bytes']}, "
            f"events={estimate['events_retained_bytes']}, "
            f"merge_copy={estimate['merge_copy_bytes']}, "
            f"snapshots={estimate['snapshots_retained_bytes']})"
        )
    return dict(estimate)


def estimate_incremental_memory(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    checkpoint_slots: Sequence[int] | None = None,
    snapshot_budget_bytes: int | None = None,
    snapshot_policy: str = "latest",
    retain_timeline: bool = True,
    retain_result: bool = True,
    queries: Sequence[MomentQuery] | None = None,
) -> dict[str, Any]:
    """Preflight estimate for an incremental timeline and retained results.

    The full-return path keeps per-slot records/events/moments, aggregate
    tuples, slice snapshots and checkpoint copies.  The streaming path
    (``retain_timeline=False`` and ``retain_result=False``) removes those
    archive terms while still pricing live state, pending moment windows and
    budget-retained checkpoints.
    """

    if not is_int(slots) or slots < 0:
        raise RunError("slots must be a non-negative integer")
    stream = estimate_stream_memory(plan, config, queries, slots=max(1, int(slots)))
    per_slot = stream["per_slot_counts"]
    mode_peak = int(stream["mode_peak"])
    # Per-slot timeline archive: one EventLog per produced/consumed wire plus
    # measurement records and moment results.  Matches the P6 observed counts
    # (two_path_loop: 8 logs per slot) with conservative dataclass overhead.
    timeline_entry_bytes = (
        int(per_slot["logs_per_slot"]) * 256
        + int(per_slot["measurements_per_slot"]) * 180
    )
    timeline_bytes = int(slots) * timeline_entry_bytes if retain_timeline else 0
    aggregate_tuples_bytes = (
        timeline_bytes if (retain_timeline or retain_result) else 0
    )
    moment_result_bytes = 0
    if queries:
        b_max = max(len(query.targets) for query in queries)
        per_slot_moments = max(1, len(queries))
        if retain_timeline or retain_result:
            moment_result_bytes = (
                int(slots) * per_slot_moments * 8 * (b_max + b_max * b_max)
            )
    result_records_bytes = (
        int(slots) * int(per_slot["measurements_per_slot"]) * 180
        if retain_result
        else 0
    )
    result_events_bytes = (
        int(slots) * int(per_slot["logs_per_slot"]) * 256
        if retain_result
        else 0
    )
    requested = (
        [int(slot) for slot in checkpoint_slots] if checkpoint_slots is not None else [0]
    )
    # Upper bound for ``estimate_state_footprint`` at any checkpoint slot.
    # Every term is the full-run bound (never averaged across checkpoints):
    # a late checkpoint carries the complete containers, records, queues and
    # moment/slice state.  The stream estimate already computes per-slot
    # container/record/moment terms using the same conventions.
    queue_modes = int(sum(plan.delays.values()))
    horizon = max(1, max(requested)) if requested else 1
    pending_control_bytes = len(plan.feedforward) * 160
    if config.history == "full":
        containers = horizon * (
            int(per_slot["logs_per_slot"]) * 256
            + int(per_slot["measurements_per_slot"]) * 128 * 2
            + int(per_slot["named_outputs_per_slot"]) * 128
        )
        # Every slot produces one record per event (measurements, keeps, ...),
        # not only measurement rows, so bound by the event count per slot.
        record_bytes = horizon * len(plan.events) * 180
    else:
        containers = int(stream["history_container_bytes"])
        record_bytes = int(stream["records_bytes"])
    snapshot_state_bytes = (
        _mode_peak_state_bytes(mode_peak)
        + containers
        + record_bytes
        + int(stream["moment_pending_bytes"])
        + int(stream["moment_results_bytes"])
        + int(stream["slice_bytes"])
        + int(stream["config_input_readout_bytes"])
        + max(queue_modes, int(stream["queue_bytes"]) // 128) * 128
        + max(1, mode_peak) * 64
        + pending_control_bytes
    )
    retention = plan_snapshot_retention(
        requested,
        snapshot_state_bytes,
        snapshot_budget_bytes=snapshot_budget_bytes,
        policy=snapshot_policy,
    )
    snapshots_bytes = int(retention["retained_bytes"]) if retain_timeline or retain_result else 0
    total = (
        int(stream["estimated_peak_bytes"])
        + timeline_bytes
        + aggregate_tuples_bytes
        + moment_result_bytes
        + result_records_bytes
        + result_events_bytes
        + snapshots_bytes
    )
    return {
        "slots": int(slots),
        "mode_peak": mode_peak,
        "stream_peak_bytes": int(stream["estimated_peak_bytes"]),
        "timeline_bytes": timeline_bytes,
        "aggregate_tuples_bytes": aggregate_tuples_bytes,
        "moment_result_bytes": moment_result_bytes,
        "result_records_bytes": result_records_bytes,
        "result_events_bytes": result_events_bytes,
        "snapshot_state_bytes": snapshot_state_bytes,
        "snapshot_retention": retention,
        "snapshots_retained_bytes": snapshots_bytes,
        "estimated_peak_bytes": int(total),
        "budget_bytes": config.budget_bytes,
        "breakdown_bytes": {
            "stream": int(stream["estimated_peak_bytes"]),
            "timeline": timeline_bytes,
            "aggregate_tuples": aggregate_tuples_bytes,
            "moment_results": moment_result_bytes,
            "result_records": result_records_bytes,
            "result_events": result_events_bytes,
            "snapshots_retained": snapshots_bytes,
        },
    }


def enforce_incremental_budget(
    estimate: Mapping[str, Any], budget_bytes: int | None
) -> dict[str, Any]:
    """Reject an incremental run whose preflight estimate exceeds budget."""

    if budget_bytes is not None and int(estimate["estimated_peak_bytes"]) > int(
        budget_bytes
    ):
        raise BudgetError(
            "incremental memory estimate "
            f"{estimate['estimated_peak_bytes']} bytes > budget {budget_bytes} bytes "
            f"(stream={estimate['stream_peak_bytes']}, "
            f"timeline={estimate['timeline_bytes']}, "
            f"result_records={estimate['result_records_bytes']}, "
            f"result_events={estimate['result_events_bytes']}, "
            f"snapshots={estimate['snapshots_retained_bytes']})"
        )
    return dict(estimate)
