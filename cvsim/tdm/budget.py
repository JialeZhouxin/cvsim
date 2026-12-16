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


def estimate_stream_memory(
    plan: Plan,
    config: RunConfig,
    queries: Sequence[MomentQuery] | None = None,
    *,
    slots: int | None = None,
    batch_size: int | None = None,
    repeats: int = 1,
    sampled_event_count: int | None = None,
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
        "estimated_peak_bytes": int(estimated_peak),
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


def estimate_snapshot_memory(state: RunState) -> dict[str, int]:
    """Estimate the peak bytes for holding the state and its snapshot copy."""

    current = estimate_state_footprint(state)
    state_bytes = int(current["state_bytes"])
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
