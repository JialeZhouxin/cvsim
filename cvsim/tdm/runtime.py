"""Step runtime with stable event cursors, delay queues and snapshots."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cvsim.gaussian.state import GaussianState
from cvsim.tdm._gates import apply_optical_gate
from cvsim.tdm._validation import is_int
from cvsim.tdm.compiler import Plan, PlannedEvent, PortInput
from cvsim.tdm.config import (
    EventLog,
    RunConfig,
    Slice,
    config_fingerprint,
    input_for,
    validate_config,
)
from cvsim.tdm.errors import ConfigMismatchError, RunError, StateError
from cvsim.tdm.measurement import (
    MeasurementRecord,
    measure_mode,
    resolve_event_params,
)
from cvsim.tdm.network import (
    MEASUREMENT_KINDS,
    OPTICAL_GATE_KINDS,
    SOURCE_KINDS,
    EventKey,
    ModeId,
)
from cvsim.tdm.state import TdmState


@dataclass(frozen=True)
class PendingControl:
    """A scheduled feed-forward instruction not yet effective.

    Attributes:
        target_slot: Absolute slot in which the instruction takes effect.
        target_instance: Instance id whose parameter is controlled.
        target_param: Controlled parameter name.
        source_key: Measurement record key that produced the value.
        value: Scaled control value (``gain * readout + offset``).
        visible_slot: Slot at which the controller may read the source record.
        effective_slot: Slot at which the instruction becomes effective
            (same as ``target_slot``).
    """

    target_slot: int
    target_instance: str
    target_param: str
    source_key: EventKey
    value: float | complex
    visible_slot: int
    effective_slot: int


@dataclass
class RunState:
    """Mutable run state; ``snapshot`` returns an independent copy.

    Attributes:
        plan_version: Bound plan fingerprint.
        config_version: Bound configuration fingerprint.
        config: Immutable configuration shared with the snapshot.
        tdm: Dense joint state and mode lifecycle records.
        slot: Current absolute slot.
        event_index: Next event index within the current slot.
        slot_open: Whether the current slot has been opened.
        delay_available: Delay arrivals available for this slot (not consumed).
        named_outputs: Event key → stable mode id for produced outputs.
        readouts: Committed measurement records in this run.
        consumed: Measurement keys already consumed.
        pending_controls: Queued feed-forward controls not yet applied.
        logs: Structured event log entries.
        slices: Captured observation cuts keyed by ``(slot, stage)``.
        active_peak: Maximum joint-state mode count seen so far.
        drain_from: Optional exclusive slot from which inputs are forced vacuum.
    """

    plan_version: str
    config_version: str
    config: RunConfig
    tdm: TdmState
    slot: int = 0
    event_index: int = 0
    slot_open: bool = False
    delay_available: dict[str, ModeId] = field(default_factory=dict)
    named_outputs: dict[EventKey, ModeId] = field(default_factory=dict)
    readouts: dict[EventKey, float | complex] = field(default_factory=dict)
    consumed: set[EventKey] = field(default_factory=set)
    pending_controls: list[PendingControl] = field(default_factory=list)
    logs: list[EventLog] = field(default_factory=list)
    slices: dict[tuple[int, str], Slice] = field(default_factory=dict)
    active_peak: int = 0
    drain_from: int | None = None

    def copy(self) -> RunState:
        """Return an independent copy of the run state.

        Copies the TDM state, delay/readout/output containers, pending list,
        log list and every slice (including covariance arrays).

        Returns:
            A new :class:`RunState` sharing no mutable containers or arrays.
        """

        return RunState(
            plan_version=self.plan_version,
            config_version=self.config_version,
            config=self.config,
            tdm=self.tdm.copy(),
            slot=self.slot,
            event_index=self.event_index,
            slot_open=self.slot_open,
            delay_available=dict(self.delay_available),
            named_outputs=dict(self.named_outputs),
            readouts=dict(self.readouts),
            consumed=set(self.consumed),
            pending_controls=list(self.pending_controls),
            logs=list(self.logs),
            slices={
                key: Slice(
                    slot=value.slot,
                    stage=value.stage,
                    modes=tuple(value.modes),
                    state=value.state.copy(),
                    readouts=dict(value.readouts),
                    in_flight=tuple(value.in_flight),
                    outputs=dict(value.outputs),
                )
                for key, value in self.slices.items()
            },
            active_peak=self.active_peak,
            drain_from=self.drain_from,
        )


@dataclass
class StepResult:
    """New state plus the records/events produced by this step.

    Attributes:
        state: The advanced run state (input state is never mutated).
        events: Log entries emitted during this step.
        records: Measurement records committed during this step.
        slices: Observation slices captured during this step.
        metrics: Summary counters for the new state.
    """

    state: RunState
    events: tuple[EventLog, ...]
    records: tuple[MeasurementRecord, ...]
    slices: tuple[Slice, ...]
    metrics: dict[str, Any]


def _validate_state(plan: Plan, state: RunState) -> None:
    if plan.version != state.plan_version:
        raise ConfigMismatchError(
            f"run state belongs to plan version {state.plan_version}, not {plan.version}"
        )
    if state.config_version != config_fingerprint(plan, state.config):
        raise ConfigMismatchError(
            "run state config version does not match its bound configuration"
        )
    if not is_int(state.slot) or state.slot < 0:
        raise StateError("slot cursor must be a non-negative integer")
    if (
        not is_int(state.event_index)
        or state.event_index < 0
        or state.event_index > len(plan.events)
    ):
        raise StateError("event cursor is outside the current slot")
    if state.slot_open:
        if state.event_index >= len(plan.events):
            raise StateError("open slot cannot have an exhausted event cursor")
    elif plan.events and state.event_index not in (0, len(plan.events)):
        raise StateError(
            "closed slot cursor must sit at the start or end of the event list"
        )


def _metrics(plan: Plan, state: RunState) -> dict[str, Any]:
    in_flight = sum(
        1 for mode in state.tdm.mode_ids if state.tdm.status(mode) == "in_flight"
    )
    kept = sum(1 for mode in state.tdm.mode_ids if state.tdm.status(mode) == "kept")
    return {
        "slot": state.slot,
        "event_index": state.event_index,
        "slot_open": state.slot_open,
        "active_modes": state.tdm.nmode,
        "active_mode_peak": state.active_peak,
        "in_flight_modes": in_flight,
        "kept_modes": kept,
        "pending_controls": len(state.pending_controls),
        "readouts": len(state.readouts),
        "logs": len(state.logs),
        "growth_reason": "kept_outputs" if kept > 0 else None,
    }


def initialize(plan: Plan, config: RunConfig) -> RunState:
    """Validate configuration and create the cold-start run state.

    Allocates, for every delay instance ``d``, ``d`` independent vacuum modes
    in flight with due slots ``0..d-1``; the slot cursor starts at 0 with no
    open slot. No source input has been injected yet.

    Args:
        plan: Compiled immutable plan.
        config: Run configuration; validated first.

    Returns:
        A fresh :class:`RunState` bound to ``plan.version`` and
        ``config_fingerprint(plan, config)``.

    Raises:
        RunError: if the configuration is invalid.
        StateError: if initial mode validation fails.
    """

    validate_config(plan, config)
    tdm = TdmState.empty()
    for delay_id, d in sorted(plan.delays.items()):
        for position in range(d):
            mode = EventKey(delay_id, "inflight", position, "initial")
            tdm.add_single(mode, GaussianState.vacuum(1))
            tdm.move_to_in_flight(mode, delay_id, position)
    return RunState(
        plan_version=plan.version,
        config_version=config_fingerprint(plan, config),
        config=config,
        tdm=tdm,
        slot=0,
        event_index=0,
        slot_open=False,
        active_peak=tdm.nmode,
    )


def _begin_slot(plan: Plan, state: RunState) -> None:
    if state.slot_open:
        raise StateError("slot is already open")
    state.event_index = 0
    state.delay_available = {}
    for delay_id in sorted(plan.delays):
        due = state.tdm.pop_due(delay_id, state.slot)
        if len(due) != 1:
            raise StateError(
                f"{delay_id}: expected exactly one mode due at slot {state.slot}, "
                f"got {len(due)}"
            )
        mode = due[0]
        state.delay_available[delay_id] = mode
        key = EventKey(delay_id, "out", state.slot, "delay")
        state.named_outputs[key] = mode
        state.logs.append(
            EventLog(
                action="arrive",
                slot=state.slot,
                instance=delay_id,
                port="out",
                key=key,
                mode=mode,
                due_slot=state.slot,
            )
        )
    state.slot_open = True
    state.active_peak = max(state.active_peak, state.tdm.nmode)


def _capture(plan: Plan, state: RunState, stage: str) -> None:
    if stage not in state.config.observe:
        return
    ids = tuple(state.tdm.mode_ids)
    state.slices[(state.slot, stage)] = Slice(
        slot=state.slot,
        stage=stage,
        modes=ids,
        state=state.tdm.reduced(ids),
        readouts=dict(state.readouts),
        in_flight=tuple(state.tdm.in_flight),
        outputs=dict(state.named_outputs),
    )


def _consume_input(
    plan: Plan,
    state: RunState,
    event: PlannedEvent,
    port_input: PortInput,
    slot: int,
) -> ModeId:
    if port_input.delayed:
        delay_id = port_input.source_instance
        if delay_id not in state.delay_available:
            raise StateError(
                f"{event.instance}.{port_input.port}: no arrival is available "
                f"from delay {delay_id!r} at slot {slot}"
            )
        return state.delay_available.pop(delay_id)
    source_event = plan.event(port_input.source_instance)
    key = EventKey(
        port_input.source_instance,
        port_input.source_port,
        slot,
        source_event.kind,
    )
    if key not in state.named_outputs:
        raise RunError(f"{event.instance}.{port_input.port}: source {key} not produced")
    return state.named_outputs[key]


def _pending_for_event(
    plan: Plan, state: RunState, event: PlannedEvent, slot: int
) -> dict[tuple[str, str], float | complex]:
    pending: dict[tuple[str, str], float | complex] = {}
    for binding in plan.feedforward:
        if binding.target_instance != event.instance or binding.total_delay <= 0:
            continue
        source_slot = slot - binding.total_delay
        if source_slot < 0:
            continue
        source_key = EventKey(
            binding.source_instance,
            binding.source_port,
            source_slot,
            binding.source_kind,
        )
        for entry in state.pending_controls:
            if (
                entry.target_slot == slot
                and entry.target_instance == event.instance
                and entry.target_param == binding.target_param
                and entry.source_key == source_key
            ):
                pending[(event.instance, binding.target_param)] = entry.value
                break
    return pending


def _drop_pending_for_event(state: RunState, event: PlannedEvent, slot: int) -> None:
    state.pending_controls = [
        entry
        for entry in state.pending_controls
        if not (
            entry.target_slot == slot and entry.target_instance == event.instance
        )
    ]


def _resolve_params(
    plan: Plan, state: RunState, event: PlannedEvent, slot: int
) -> dict[str, Any]:
    pending = _pending_for_event(plan, state, event, slot)
    return resolve_event_params(
        plan,
        event,
        slot,
        state.readouts,
        pending=pending,
        require_pending=True,
    )


def _schedule_controls(
    plan: Plan, state: RunState, record: MeasurementRecord, slot: int
) -> None:
    for binding in plan.feedforward:
        if (
            binding.source_instance != record.key.instance
            or binding.source_port != record.key.port
            or binding.source_kind != record.key.op
            or binding.total_delay <= 0
        ):
            continue
        value = complex(record.value) * binding.gain + binding.offset
        scaled: float | complex = float(value.real) if value.imag == 0.0 else value
        target_slot = slot + binding.total_delay
        state.pending_controls.append(
            PendingControl(
                target_slot=target_slot,
                target_instance=binding.target_instance,
                target_param=binding.target_param,
                source_key=record.key,
                value=scaled,
                visible_slot=slot + binding.visible_after,
                effective_slot=target_slot,
            )
        )


def _execute_event_inplace(
    plan: Plan, state: RunState, event: PlannedEvent, slot: int
) -> MeasurementRecord | None:
    kind = event.kind
    if kind in SOURCE_KINDS:
        mode = EventKey(event.instance, "out", slot, kind)
        input_state = input_for(
            plan,
            state.config,
            event.instance,
            slot,
            drain_from=state.drain_from,
        )
        state.tdm.inject(mode, input_state)
        state.named_outputs[mode] = mode
        state.logs.append(
            EventLog(
                action="produce",
                slot=slot,
                instance=event.instance,
                port="out",
                key=mode,
                mode=mode,
            )
        )
        _drop_pending_for_event(state, event, slot)
        return None

    if kind in OPTICAL_GATE_KINDS:
        input_modes = tuple(
            _consume_input(plan, state, event, port_input, slot)
            for port_input in event.inputs
        )
        if any(state.tdm.status(mode) != "active" for mode in input_modes):
            raise StateError(f"{event.instance}: gate input is not active")
        physical_raw = [state.tdm.physical(mode) for mode in input_modes]
        if any(index is None for index in physical_raw):
            raise StateError(f"{event.instance}: gate input has no physical index")
        phys = [int(index) for index in physical_raw if index is not None]
        params = _resolve_params(plan, state, event, slot)
        new_state = apply_optical_gate(state.tdm.state, kind, params, phys)
        outputs = tuple(
            EventKey(event.instance, port, slot, kind) for port in event.output_ports
        )
        state.tdm.replace_modes(input_modes, outputs, new_state)
        for port_input, mode in zip(event.inputs, input_modes, strict=True):
            state.logs.append(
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
            state.named_outputs[output] = output
            state.logs.append(
                EventLog(
                    action="produce",
                    slot=slot,
                    instance=event.instance,
                    port=output.port,
                    key=output,
                    mode=output,
                )
            )
        _drop_pending_for_event(state, event, slot)
        return None

    if kind in MEASUREMENT_KINDS:
        mode = _consume_input(plan, state, event, event.inputs[0], slot)
        params = _resolve_params(plan, state, event, slot)
        record = measure_mode(
            state.tdm,
            mode,
            event=event,
            slot=slot,
            params=params,
            config=state.config,
            readouts=state.readouts,
            consumed=state.consumed,
        )
        state.readouts[record.key] = record.value
        _schedule_controls(plan, state, record, slot)
        state.logs.append(
            EventLog(
                action="measure",
                slot=slot,
                instance=event.instance,
                port="in",
                key=record.key,
                mode=mode,
            )
        )
        _drop_pending_for_event(state, event, slot)
        return record

    if kind == "keep":
        mode = _consume_input(plan, state, event, event.inputs[0], slot)
        state.tdm.keep(mode)
        key = EventKey(event.instance, "in", slot, kind)
        state.named_outputs[key] = mode
        state.logs.append(
            EventLog(
                action="keep",
                slot=slot,
                instance=event.instance,
                port="in",
                key=key,
                mode=mode,
            )
        )
        _drop_pending_for_event(state, event, slot)
        return None

    if kind == "discard":
        mode = _consume_input(plan, state, event, event.inputs[0], slot)
        state.tdm.discard(mode)
        state.logs.append(
            EventLog(
                action="discard",
                slot=slot,
                instance=event.instance,
                port="in",
                mode=mode,
            )
        )
        _drop_pending_for_event(state, event, slot)
        return None

    if kind == "delay":
        mode = _consume_input(plan, state, event, event.inputs[0], slot)
        if state.tdm.status(mode) != "active":
            raise StateError(f"{event.instance}: delay input is not active")
        d = plan.delays[event.instance]
        due_slot = slot + d
        state.tdm.move_to_in_flight(mode, event.instance, due_slot)
        state.logs.append(
            EventLog(
                action="delay_write",
                slot=slot,
                instance=event.instance,
                port="in",
                key=EventKey(event.instance, "in", slot, kind),
                mode=mode,
                due_slot=due_slot,
            )
        )
        _drop_pending_for_event(state, event, slot)
        return None

    raise RunError(f"{event.instance}: unsupported device kind {kind!r}")


def _step_event_inplace(plan: Plan, state: RunState) -> MeasurementRecord | None:
    _validate_state(plan, state)
    if not plan.events:
        raise RunError("plan has no executable events")
    if not state.slot_open:
        if state.event_index == len(plan.events):
            state.slot += 1
            state.event_index = 0
        _begin_slot(plan, state)
    if state.event_index >= len(plan.events):
        raise StateError("event cursor is beyond the current slot")
    index = state.event_index
    event = plan.events[index]
    if index == plan.pre_measure_pos:
        _capture(plan, state, "pre_measure")
    record = _execute_event_inplace(plan, state, event, state.slot)
    state.event_index += 1
    state.active_peak = max(state.active_peak, state.tdm.nmode)
    if index == plan.post_measure_pos - 1:
        _capture(plan, state, "post_measure")
    if state.event_index == len(plan.events):
        if plan.pre_measure_pos == len(plan.events):
            _capture(plan, state, "pre_measure")
        if plan.post_measure_pos == len(plan.events):
            _capture(plan, state, "post_measure")
        if state.delay_available:
            raise StateError(
                f"slot {state.slot}: unconsumed delayed outputs {state.delay_available!r}"
            )
        _capture(plan, state, "slot_end")
        state.slot_open = False
    return record


def _step_slot_inplace(plan: Plan, state: RunState) -> None:
    if not plan.events:
        raise RunError("plan has no executable events")
    while True:
        _step_event_inplace(plan, state)
        if not state.slot_open and state.event_index == len(plan.events):
            return


def _new_step_result(
    plan: Plan,
    state: RunState,
    logs_before: int,
    readouts_before: set[EventKey],
    slices_before: set[tuple[int, str]],
) -> StepResult:
    new_records = tuple(
        MeasurementRecord(key=key, value=value)
        for key, value in state.readouts.items()
        if key not in readouts_before
    )
    return StepResult(
        state=state,
        events=tuple(state.logs[logs_before:]),
        records=new_records,
        slices=tuple(
            state.slices[key]
            for key in state.slices
            if key not in slices_before
        ),
        metrics=_metrics(plan, state),
    )


def step_event(plan: Plan, state: RunState) -> StepResult:
    """Execute the next atomic event and return a new state.

    Works on an independent copy: if execution raises, ``state`` is unchanged.
    A closed slot is opened first (delay arrivals are popped from queues); the
    ``pre_measure`` cut is captured at ``plan.pre_measure_pos``, the event is
    executed, and ``post_measure``/``slot_end`` cuts are captured at their
    topological positions. Slot completion requires every arrived delay
    output to have been consumed.

    Args:
        plan: Compiled immutable plan.
        state: Run state at the current cursor.

    Returns:
        :class:`StepResult` with the advanced state and newly produced items.

    Raises:
        RunError: if the plan has no events or event execution fails.
        ConfigMismatchError: if state plan/config fingerprints differ.
        StateError: for invalid cursors, missing delay arrival, inactive
            inputs or inconsistent lifecycle state.
        MissingReadoutError: if a replay/queued control record is missing.
        UnavailableReadoutError: if a readout is not yet visible.
        DuplicateEventError: if a measurement record would be duplicated.
    """

    _validate_state(plan, state)
    clone = state.copy()
    logs_before = len(clone.logs)
    readouts_before = set(clone.readouts)
    slices_before = set(clone.slices)
    _step_event_inplace(plan, clone)
    return _new_step_result(plan, clone, logs_before, readouts_before, slices_before)


def step_slot(plan: Plan, state: RunState) -> StepResult:
    """Advance from the current cursor to the end of the current slot.

    Repeatedly calls the same atomic event path; an already-open slot resumes
    at its saved cursor instead of re-running earlier events. The input state
    is not mutated.

    Args:
        plan: Compiled immutable plan.
        state: Run state at the current cursor.

    Returns:
        :class:`StepResult` for all events completed in this call.

    Raises:
        RunError: if the plan has no events or event execution fails.
        ConfigMismatchError: if state plan/config fingerprints differ.
        StateError: for invalid cursors or lifecycle/queue errors.
        MissingReadoutError: if a replay/queued control record is missing.
        UnavailableReadoutError: if a readout is not yet visible.
        DuplicateEventError: if a measurement record would be duplicated.
    """

    _validate_state(plan, state)
    clone = state.copy()
    logs_before = len(clone.logs)
    readouts_before = set(clone.readouts)
    slices_before = set(clone.slices)
    _step_slot_inplace(plan, clone)
    return _new_step_result(plan, clone, logs_before, readouts_before, slices_before)


def snapshot(state: RunState) -> RunState:
    """Return an independent in-memory snapshot of a run state.

    Args:
        state: Run state to copy.

    Returns:
        A new :class:`RunState` that shares no arrays, lists, sets or queues
        with ``state``; advancing either copy leaves the other untouched.
    """

    return state.copy()


def resume(
    plan: Plan, state: RunState, *, config: RunConfig | None = None
) -> RunState:
    """Validate plan/config/cursor identity and return an independent copy.

    Args:
        plan: Plan that will execute the resumed state.
        state: Snapshotted or live run state.
        config: Optional configuration to check against the state's bound
            config fingerprint.

    Returns:
        A new independent :class:`RunState`.

    Raises:
        ConfigMismatchError: if the plan version or configuration fingerprint
            does not match, or the provided config differs.
        StateError: if the slot/event cursor is invalid.
    """

    _validate_state(plan, state)
    if config is not None:
        expected = config_fingerprint(plan, config)
        if expected != state.config_version:
            raise ConfigMismatchError(
                f"run state belongs to config version {state.config_version}, "
                f"not {expected}"
            )
    return state.copy()


def _completed_current(plan: Plan, state: RunState) -> bool:
    return (
        not state.slot_open
        and state.event_index == len(plan.events)
        and bool(plan.events)
    )


def _advance_slots(plan: Plan, state: RunState, count: int) -> StepResult:
    if not is_int(count) or count < 0:
        raise RunError("slot count must be a non-negative integer")
    _validate_state(plan, state)
    clone = state.copy()
    logs_before = len(clone.logs)
    readouts_before = set(clone.readouts)
    slices_before = set(clone.slices)
    for _ in range(count):
        _step_slot_inplace(plan, clone)
    return _new_step_result(plan, clone, logs_before, readouts_before, slices_before)


def warmup(plan: Plan, state: RunState, slots: int) -> StepResult:
    """Advance whole slots on the same clock without resetting history.

    Args:
        plan: Compiled immutable plan.
        state: Run state at the current cursor.
        slots: Non-negative number of whole slots to advance.

    Returns:
        :class:`StepResult` covering exactly the advanced slots; delay queues,
        random-seed numbering, logs, readouts and slot numbers continue.

    Raises:
        RunError: if ``slots`` is not a non-negative integer or execution fails.
        ConfigMismatchError: if state plan/config fingerprints differ.
        StateError: for invalid cursors or lifecycle/queue errors.
    """

    return _advance_slots(plan, state, slots)


def drain(plan: Plan, state: RunState, cutoff_slot: int) -> StepResult:
    """Force future inputs to vacuum and advance to an exclusive cutoff slot.

    From the first not-yet-started slot (or the next slot when the current
    slot is open or finished), ``input_for`` returns vacuum for every source.
    The run advances until the completed slot reaches ``cutoff_slot - 1`` and
    keeps the final state and any still-in-flight references (the lossless
    tail is not truncated). A cutoff at or before the current position may
    advance zero slots and never moves the cursor backwards.

    Args:
        plan: Compiled immutable plan.
        state: Run state at the current cursor.
        cutoff_slot: Positive exclusive cutoff slot.

    Returns:
        :class:`StepResult` with the drained state and newly produced items.

    Raises:
        RunError: if ``cutoff_slot`` is not a positive integer or execution
            fails.
        ConfigMismatchError: if state plan/config fingerprints differ.
        StateError: for invalid cursors or lifecycle/queue errors.
    """

    if not is_int(cutoff_slot) or cutoff_slot < 1:
        raise RunError("cutoff_slot must be a positive integer")
    _validate_state(plan, state)
    clone = state.copy()
    logs_before = len(clone.logs)
    readouts_before = set(clone.readouts)
    slices_before = set(clone.slices)
    if clone.slot_open or (
        clone.event_index == len(plan.events) and bool(plan.events)
    ):
        drain_start = clone.slot + 1
    else:
        drain_start = clone.slot
    clone.drain_from = (
        drain_start
        if clone.drain_from is None
        else min(clone.drain_from, drain_start)
    )
    desired_last = cutoff_slot - 1
    while not (
        _completed_current(plan, clone) and clone.slot >= desired_last
    ):
        if not clone.slot_open and clone.event_index == 0 and clone.slot > desired_last:
            break
        _step_slot_inplace(plan, clone)
    return _new_step_result(plan, clone, logs_before, readouts_before, slices_before)
