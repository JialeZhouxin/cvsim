"""Finite-window reference execution with absolute-slot addressing."""

from __future__ import annotations

from typing import Any

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm._gates import apply_optical_gate
from cvsim.tdm._validation import is_int
from cvsim.tdm.compiler import Plan, PlannedEvent, PortInput
from cvsim.tdm.config import (
    EventLog,
    RunConfig,
    RunResult,
    Slice,
    config_fingerprint,
    input_for,
    validate_config,
)
from cvsim.tdm.errors import BudgetError, RunError, StateError
from cvsim.tdm.measurement import measure_mode, resolve_event_params
from cvsim.tdm.network import EventKey, ModeId
from cvsim.tdm.state import InFlight, TdmState, input_state_to_gaussian

ESTIMATE_TEMPORARY_COPIES = 3


def estimate_expanded_memory(plan: Plan, slots: int) -> dict[str, int]:
    """Estimate dense-memory use for a finite window without allocating.

    The window holds ``slots * len(plan.sources) + sum(plan.delays.values())``
    modes. A float64 covariance has ``(2m)^2 * 8 = 32 m^2`` bytes; the
    estimated peak adds :data:`ESTIMATE_TEMPORARY_COPIES` temporary copies.
    ``slots`` is expected to be positive; :func:`run_expanded` validates it.

    Args:
        plan: Compiled plan providing sources and delays.
        slots: Number of slots in the window.

    Returns:
        Mapping with ``slots``, ``total_modes``, ``single_matrix_bytes`` and
        ``estimated_peak_bytes``.
    """

    total_modes = slots * len(plan.sources) + sum(plan.delays.values())
    single_matrix_bytes = 32 * total_modes * total_modes
    return {
        "slots": slots,
        "total_modes": total_modes,
        "single_matrix_bytes": single_matrix_bytes,
        "estimated_peak_bytes": single_matrix_bytes * (1 + ESTIMATE_TEMPORARY_COPIES),
    }


def _source_mode_id(event: PlannedEvent, slot: int) -> ModeId:
    return EventKey(event.instance, "out", slot, event.kind)


def _initial_mode_id(delay: str, position: int) -> ModeId:
    return EventKey(delay, "inflight", position, "initial")


def run_expanded(plan: Plan, slots: int, config: RunConfig) -> RunResult:
    """Execute the half-open window [0, slots) on an independent dense path.

    Every source input for the whole window and every initial delay mode is
    allocated up front; absolute slots address delay writes and reads without
    the runtime's queue. For delay ``d``, output at slot ``k`` is the initial
    vacuum for ``k < d`` and the write from slot ``k - d`` otherwise (no wrap).
    Observation cuts follow :attr:`Plan.pre_measure_pos` and
    :attr:`Plan.post_measure_pos`; each slice contains only modes present at
    that cut, in current physical order (xxpp blocks).

    Args:
        plan: Immutable compiled plan.
        slots: Positive number of slots in the window.
        config: Run configuration (validated here).

    Returns:
        :class:`RunResult` with slices for observed stages, all readouts, the
        final :class:`TdmState`, event logs, and metrics including memory
        estimates and ``active_mode_peak``.

    Raises:
        RunError: if ``slots`` is not a positive integer, config is invalid,
            or event execution encounters a runtime error.
        BudgetError: if the memory estimate is not finite/representable or
            exceeds ``config.budget_bytes`` (checked before allocation).
        StateError: for inconsistent lifecycle/queue bookkeeping.
        MissingReadoutError: propagated from replay measurement.
        UnavailableReadoutError: propagated from readout resolution.
        DuplicateEventError: propagated from measurement.
    """

    if not is_int(slots) or slots < 1:
        raise RunError("slots must be a positive integer")
    validate_config(plan, config)
    if config.history == "bounded":
        raise RunError(
            "bounded history is only supported by the step runtime; "
            "run_expanded always retains the full window"
        )
    memory = estimate_expanded_memory(plan, slots)
    for name in ("single_matrix_bytes", "estimated_peak_bytes"):
        try:
            finite = np.isfinite(float(memory[name]))
        except OverflowError as exc:
            raise BudgetError(
                f"expanded memory estimate {name} is too large to represent"
            ) from exc
        if not finite:
            raise BudgetError(f"expanded memory estimate {name} is not finite")
    if (
        config.budget_bytes is not None
        and config.budget_bytes < memory["estimated_peak_bytes"]
    ):
        raise BudgetError(
            f"expanded window needs {memory['total_modes']} modes; "
            f"single matrix {memory['single_matrix_bytes']} bytes, "
            f"estimated peak {memory['estimated_peak_bytes']} bytes "
            f"> budget {config.budget_bytes} bytes"
        )

    event_by_instance = {event.instance: event for event in plan.events}
    delays = dict(sorted(plan.delays.items()))

    # Allocate every independent input and every initial in-flight mode.
    tdm = TdmState.empty()
    in_flight_meta: list[InFlight] = []
    sequence = 0
    initial_ids: dict[tuple[str, int], ModeId] = {}
    for delay_id, d in delays.items():
        for position in range(d):
            mode = _initial_mode_id(delay_id, position)
            initial_ids[(delay_id, position)] = mode
            tdm.add_single(mode, GaussianState.vacuum(1), status="in_flight")
            in_flight_meta.append(
                InFlight(mode=mode, delay=delay_id, due_slot=position, sequence=sequence)
            )
            sequence += 1

    source_mode_ids: dict[tuple[str, int], ModeId] = {}
    for slot in range(slots):
        for source in plan.sources:
            event = event_by_instance[source]
            mode = _source_mode_id(event, slot)
            source_mode_ids[(source, slot)] = mode
            input_state = input_for(plan, config, source, slot)
            tdm.add_single(
                mode,
                input_state_to_gaussian(input_state),
                status="in_flight",
            )

    present: set[ModeId] = set(initial_ids.values())
    writes: dict[str, dict[int, ModeId]] = {delay: {} for delay in delays}
    named_outputs: dict[EventKey, ModeId] = {}
    readouts: dict[EventKey, float | complex] = {}
    consumed: set[EventKey] = set()
    logs: list[EventLog] = []
    slices: dict[tuple[int, str], Slice] = {}
    active_peak = len(present)

    def capture(slot: int, stage: str) -> None:
        if stage not in config.observe:
            return
        ids = tuple(mode for mode in tdm.mode_ids if mode in present)
        reduced = tdm.reduced(ids)
        slices[(slot, stage)] = Slice(
            slot=slot,
            stage=stage,
            modes=ids,
            state=reduced,
            readouts=dict(readouts),
            in_flight=tuple(
                sorted(in_flight_meta, key=lambda entry: (entry.due_slot, entry.sequence))
            ),
            outputs=dict(named_outputs),
        )

    def resolve_input(event: PlannedEvent, slot: int, port_input: PortInput) -> ModeId:
        if port_input.delayed:
            delay_id = port_input.source_instance
            d = delays[delay_id]
            if slot < d:
                return initial_ids[(delay_id, slot)]
            try:
                return writes[delay_id][slot - d]
            except KeyError as exc:
                raise StateError(
                    f"{delay_id}: no write addressed to slot {slot} "
                    f"(would come from slot {slot - d})"
                ) from exc
        source_event = event_by_instance[port_input.source_instance]
        source_key = EventKey(
            port_input.source_instance,
            port_input.source_port,
            slot,
            source_event.kind,
        )
        if source_key not in named_outputs:
            raise RunError(f"{event.instance}.{port_input.port}: source {source_key} not produced")
        return named_outputs[source_key]

    for slot in range(slots):
        for delay_id, d in delays.items():
            due_entries = [
                entry
                for entry in in_flight_meta
                if entry.delay == delay_id and entry.due_slot == slot
            ]
            if len(due_entries) != 1:
                raise StateError(
                    f"{delay_id}: expected one arrival at slot {slot}, got {len(due_entries)}"
                )
            entry = due_entries[0]
            due_mode = entry.mode
            if slot >= d:
                expected = writes[delay_id].get(slot - d)
                if expected != due_mode:
                    raise StateError(
                        f"{delay_id}: absolute write map and arrival bookkeeping "
                        f"disagree at slot {slot}"
                    )
            else:
                expected = initial_ids[(delay_id, slot)]
                if expected != due_mode:
                    raise StateError(
                        f"{delay_id}: initial mode mismatch at slot {slot}"
                    )
            in_flight_meta.remove(entry)
            tdm.activate(due_mode)
            out_key = EventKey(delay_id, "out", slot, "delay")
            named_outputs[out_key] = due_mode
            logs.append(
                EventLog(
                    action="arrive",
                    slot=slot,
                    instance=delay_id,
                    port="out",
                    key=out_key,
                    mode=due_mode,
                    due_slot=slot,
                )
            )

        for index, event in enumerate(plan.events):
            if index == plan.pre_measure_pos:
                capture(slot, "pre_measure")
            kind = event.kind
            if kind in {"coherent", "squeezed", "vacuum"}:
                mode = source_mode_ids[(event.instance, slot)]
                tdm.activate(mode)
                present.add(mode)
                key = EventKey(event.instance, "out", slot, kind)
                named_outputs[key] = mode
                logs.append(
                    EventLog(
                        action="produce",
                        slot=slot,
                        instance=event.instance,
                        port="out",
                        key=key,
                        mode=mode,
                    )
                )
                active_peak = max(active_peak, len(present))
            elif kind in {"beamsplitter", "phase", "displace", "loss"}:
                input_modes = tuple(
                    resolve_input(event, slot, port_input) for port_input in event.inputs
                )
                if any(tdm.status(mode) != "active" for mode in input_modes):
                    raise StateError(f"{event.instance}: gate input is not active")
                params = resolve_event_params(plan, event, slot, readouts)
                physical = [tdm.physical(mode) for mode in input_modes]
                if any(index is None for index in physical):
                    raise StateError(f"{event.instance}: gate input has no physical index")
                phys = [int(index) for index in physical if index is not None]
                new_state = apply_optical_gate(tdm.state, kind, params, phys)
                outputs = tuple(
                    EventKey(event.instance, port, slot, kind)
                    for port in event.output_ports
                )
                tdm.replace_modes(input_modes, outputs, new_state)
                for port_input, mode in zip(event.inputs, input_modes, strict=True):
                    present.discard(mode)
                    logs.append(
                        EventLog(
                            action="consume",
                            slot=slot,
                            instance=event.instance,
                            port=port_input.port,
                            key=EventKey(event.instance, port_input.port, slot, kind),
                            mode=mode,
                        )
                    )
                for output in outputs:
                    present.add(output)
                    named_outputs[output] = output
                    logs.append(
                        EventLog(
                            action="produce",
                            slot=slot,
                            instance=event.instance,
                            port=output.port,
                            key=output,
                            mode=output,
                        )
                    )
                active_peak = max(active_peak, len(present))
            elif kind in {"homodyne", "heterodyne"}:
                mode = resolve_input(event, slot, event.inputs[0])
                params = resolve_event_params(plan, event, slot, readouts)
                record = measure_mode(
                    tdm,
                    mode,
                    event=event,
                    slot=slot,
                    params=params,
                    config=config,
                    readouts=readouts,
                    consumed=consumed,
                )
                readouts[record.key] = record.value
                present.discard(mode)
                logs.append(
                    EventLog(
                        action="measure",
                        slot=slot,
                        instance=event.instance,
                        port="in",
                        key=record.key,
                        mode=mode,
                    )
                )
            elif kind == "keep":
                mode = resolve_input(event, slot, event.inputs[0])
                tdm.keep(mode)
                key = EventKey(event.instance, "in", slot, kind)
                named_outputs[key] = mode
                logs.append(
                    EventLog(
                        action="keep",
                        slot=slot,
                        instance=event.instance,
                        port="in",
                        key=key,
                        mode=mode,
                    )
                )
            elif kind == "discard":
                mode = resolve_input(event, slot, event.inputs[0])
                tdm.discard(mode)
                present.discard(mode)
                logs.append(
                    EventLog(
                        action="discard",
                        slot=slot,
                        instance=event.instance,
                        port="in",
                        mode=mode,
                    )
                )
            elif kind == "delay":
                mode = resolve_input(event, slot, event.inputs[0])
                if tdm.status(mode) != "active":
                    raise StateError(f"{event.instance}: delay input is not active")
                d = delays[event.instance]
                writes[event.instance][slot] = mode
                tdm.mark_in_flight(mode)
                due_slot = slot + d
                in_flight_meta.append(
                    InFlight(
                        mode=mode,
                        delay=event.instance,
                        due_slot=due_slot,
                        sequence=sequence,
                    )
                )
                sequence += 1
                key = EventKey(event.instance, "in", slot, kind)
                logs.append(
                    EventLog(
                        action="delay_write",
                        slot=slot,
                        instance=event.instance,
                        port="in",
                        key=key,
                        mode=mode,
                        due_slot=due_slot,
                    )
                )
            else:
                raise RunError(f"{event.instance}: unsupported device kind {kind!r}")
            if index == plan.post_measure_pos - 1:
                capture(slot, "post_measure")

        if plan.pre_measure_pos == len(plan.events):
            capture(slot, "pre_measure")
        if plan.post_measure_pos == len(plan.events):
            capture(slot, "post_measure")
        capture(slot, "slot_end")
        active_peak = max(active_peak, len(present))

    metrics: dict[str, Any] = {
        **memory,
        "measurement_mode": config.measurement_mode,
        "budget_bytes": config.budget_bytes,
        "source_count": len(plan.sources),
        "delay_modes": sum(delays.values()),
        "readout_count": len(readouts),
        "log_count": len(logs),
        "active_mode_peak": active_peak,
    }
    return RunResult(
        plan_version=plan.version,
        config_version=config_fingerprint(plan, config),
        config=config,
        slices=slices,
        readouts=dict(readouts),
        final_state=tdm,
        logs=tuple(logs),
        metrics=metrics,
    )
