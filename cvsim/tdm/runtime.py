"""Step runtime with stable event cursors, delay queues and snapshots."""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from cvsim.circuit_common import real_phi
from cvsim.tdm import budget as _budget
from cvsim.tdm import moments as _moments
from cvsim.tdm._gates import (
    apply_local_gate,
    apply_local_gate_inplace,
    apply_optical_gate,
    local_affine,
)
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
from cvsim.tdm.moments import MomentResult, MomentState
from cvsim.tdm.network import (
    MEASUREMENT_KINDS,
    OPTICAL_GATE_KINDS,
    SOURCE_KINDS,
    EventKey,
    ModeId,
)
from cvsim.tdm.policy import (
    PolicyError,
    policy_fingerprint,
    resolve_policy_gain_offset,
    validate_control_policy,
)
from cvsim.tdm.processes import (
    advance_processes,
    initialize_processes,
    resolve_event_inputs,
)
from cvsim.tdm.state import TdmState


@dataclass(frozen=True)
class SlotInputs:
    """Locked, read-only slot inputs injected by the session at slot boundary.

    Attributes:
        slot: Optional absolute slot this input was frozen for.  When present
            it must match the slot being executed.
        phase_increments: Mapping ``(instance, param) -> radians`` (also accepts
            flat ``"instance.param"`` keys or nested ``{instance: {param: val}}``)
            added to the resolved gate parameters before process drift.
        lo_phase: Shared local-oscillator phase increment applied to homodyne
            measurement angles (plus ``phi_set``) when not overridden per
            detector.
        lo_phases: Per-detector local-oscillator phase increments.
    """

    slot: int | None = None
    phase_increments: Mapping[tuple[str, str], float] = field(default_factory=dict)
    lo_phases: Mapping[str, float] = field(default_factory=dict)
    lo_phase: float = 0.0

    def __post_init__(self) -> None:
        if self.slot is not None and (
            isinstance(self.slot, bool) or not isinstance(self.slot, int) or self.slot < 0
        ):
            raise ValueError("SlotInputs.slot must be a non-negative integer")
        raw: Any = self.phase_increments
        if not isinstance(raw, Mapping):
            raise ValueError("SlotInputs.phase_increments must be a mapping")
        phases: dict[tuple[str, str], float] = {}
        for key, value in raw.items():
            if isinstance(key, tuple) and len(key) == 2:
                if isinstance(value, Mapping):
                    raise ValueError("nested slot input value must be a real number")
                inst, param = str(key[0]), str(key[1])
                numbers = [(param, value)]
            elif isinstance(key, str):
                if "." in key:
                    if isinstance(value, Mapping):
                        raise ValueError("scalar slot input value must be a real number")
                    inst, param = key.rsplit(".", 1)
                    numbers = [(param, value)]
                elif isinstance(value, Mapping):
                    inst = key
                    numbers = [(str(p), val) for p, val in value.items()]
                else:
                    raise ValueError(
                        "flat slot input keys must be 'instance.param' or nested mappings"
                    )
            else:
                raise ValueError("slot input target key must be a tuple or string")
            if not inst or any(not pname for pname, _ in numbers):
                raise ValueError("slot input target must name an instance and parameter")
            for pname, item in numbers:
                if isinstance(item, bool) or not isinstance(item, (int, float)):
                    raise ValueError("slot input phase increment must be a real number")
                number = float(item)
                if not math.isfinite(number):
                    raise ValueError("slot input phase increment must be finite")
                phases[(inst, pname)] = number
        raw_lo: Any = self.lo_phases
        if not isinstance(raw_lo, Mapping):
            raise ValueError("SlotInputs.lo_phases must be a mapping")
        lo: dict[str, float] = {}
        for lo_key, value in raw_lo.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("slot input LO phase must be a real number")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("slot input LO phase must be finite")
            lo[str(lo_key)] = number
        if isinstance(self.lo_phase, bool) or not isinstance(self.lo_phase, (int, float)):
            raise ValueError("SlotInputs.lo_phase must be a real number")
        shared_lo = float(self.lo_phase)
        if not math.isfinite(shared_lo):
            raise ValueError("SlotInputs.lo_phase must be finite")
        object.__setattr__(self, "phase_increments", MappingProxyType(phases))
        object.__setattr__(self, "lo_phases", MappingProxyType(lo))
        object.__setattr__(self, "lo_phase", shared_lo)

    @property
    def targets(self) -> Mapping[tuple[str, str], float]:
        """Alias for :attr:`phase_increments`."""
        return self.phase_increments

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "phase_increments": {
                f"{inst}.{param}": float(value)
                for (inst, param), value in sorted(self.phase_increments.items())
            },
            "lo_phases": {str(k): float(v) for k, v in sorted(self.lo_phases.items())},
            "lo_phase": float(self.lo_phase),
        }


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
        container_peaks: High-water marks of history/container lengths observed
            while stepping (bounded runs release the live containers but these
            counters stay comparable across policies).
        run_kind: ``"conditional"`` (P1 readout/conditioning semantics) or
            ``"unconditional"`` (explicit moment accumulation; see
            :func:`cvsim.tdm.moments.initialize_moments`).
        moment_state: Moment bookkeeping for unconditional runs.
        query_version: Stable digest of the bound moment queries.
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
    container_peaks: dict[str, int] = field(default_factory=dict)
    run_kind: str = "conditional"
    moment_state: MomentState | None = None
    query_version: str = ""
    process_state: Any | None = None
    control_policy: Any | None = None
    policy_version: str = ""
    random_policy: str = "same"
    random_tag: str = ""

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
            container_peaks=dict(self.container_peaks),
            run_kind=self.run_kind,
            moment_state=(
                self.moment_state.copy() if self.moment_state is not None else None
            ),
            query_version=self.query_version,
            process_state=(
                self.process_state.copy() if self.process_state is not None else None
            ),
            control_policy=(
                copy.deepcopy(dict(self.control_policy))
                if self.control_policy is not None
                else None
            ),
            policy_version=self.policy_version,
            random_policy=self.random_policy,
            random_tag=self.random_tag,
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
        moment_results: Newly completed/invalidated moment windows delivered by
            this step (always empty for conditional runs).
    """

    state: RunState
    events: tuple[EventLog, ...]
    records: tuple[MeasurementRecord, ...]
    slices: tuple[Slice, ...]
    metrics: dict[str, Any]
    moment_results: tuple[MomentResult, ...] = ()


@dataclass
class _Delta:
    """Items produced during one public step call (before bounded cleanup)."""

    events: list[EventLog] = field(default_factory=list)
    records: list[MeasurementRecord] = field(default_factory=list)
    slices: list[Slice] = field(default_factory=list)
    moment_results: list[MomentResult] = field(default_factory=list)


def _append_log(state: RunState, delta: _Delta | None, entry: EventLog) -> None:
    state.logs.append(entry)
    if delta is not None:
        delta.events.append(entry)


def _note_peaks(state: RunState) -> None:
    peaks = state.container_peaks
    values = {
        "tdm_records": len(state.tdm.records),
        "named_outputs": len(state.named_outputs),
        "logs": len(state.logs),
        "readouts": len(state.readouts),
        "consumed": len(state.consumed),
        "slices": len(state.slices),
        "pending_controls": len(state.pending_controls),
        "moment_windows": (
            len(state.moment_state.pending) if state.moment_state is not None else 0
        ),
        "moment_results": (
            len(state.moment_state.results) if state.moment_state is not None else 0
        ),
    }
    for name, value in values.items():
        if value > peaks.get(name, 0):
            peaks[name] = value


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
    _moments.validate_moment_state(plan, state)
    if state.config.processes is not None:
        if state.process_state is None:
            raise ConfigMismatchError(
                "run configuration declares processes but state has no process state"
            )
        cached = state.process_state.cached_slot
        if state.slot_open and cached != state.slot:
            raise ConfigMismatchError(
                f"process state cached slot {cached} does not match open slot {state.slot}"
            )
        if cached is not None and cached > state.slot:
            raise ConfigMismatchError(
                f"process state cached slot {cached} is ahead of run slot {state.slot}"
            )
    elif state.process_state is not None:
        raise ConfigMismatchError(
            "run state carries process state but configuration declares no processes"
        )
    try:
        validate_control_policy(state)
    except PolicyError as exc:
        raise ConfigMismatchError(f"control policy mismatch: {exc}") from exc
    if state.random_policy not in {"same", "independent", "paired"}:
        raise ConfigMismatchError(f"unknown random branch policy {state.random_policy!r}")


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
        "tdm_records": len(state.tdm.records),
        "named_outputs": len(state.named_outputs),
        "slices": len(state.slices),
        "consumed": len(state.consumed),
        "history": state.config.history,
        "gate_impl": state.config.gate_impl,
        "check_policy": state.config.check_policy,
        "container_peaks": dict(state.container_peaks),
        "moment_pending": (
            len(state.moment_state.pending) if state.moment_state is not None else 0
        ),
        "moment_results_retained": (
            len(state.moment_state.results) if state.moment_state is not None else 0
        ),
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
    if config.budget_bytes is not None:
        _budget.enforce_stream_budget(plan, config, queries=None, slots=None)
    tdm = TdmState.with_initial_vacuum(plan.delays)
    state = RunState(
        plan_version=plan.version,
        config_version=config_fingerprint(plan, config),
        config=config,
        tdm=tdm,
        slot=0,
        event_index=0,
        slot_open=False,
        active_peak=tdm.nmode,
    )
    if config.processes is not None:
        state.process_state = initialize_processes(
            config.processes,
            {
                "seed": config.seed,
                "repeat": config.repeat,
                "plan_version": plan.version,
                "config_version": state.config_version,
                "model_version": "gaussian-v1",
            },
        )
    _note_peaks(state)
    return state


def _begin_slot(plan: Plan, state: RunState, delta: _Delta | None = None) -> None:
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
        _append_log(
            state,
            delta,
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
    if state.process_state is not None:
        state.process_state, _ = advance_processes(state.process_state, state.slot)
    state.active_peak = max(state.active_peak, state.tdm.nmode)
    _moments.begin_slot(state, state.slot, delta)


def _capture(plan: Plan, state: RunState, stage: str, delta: _Delta | None = None) -> None:
    if stage not in state.config.observe:
        return
    ids = tuple(state.tdm.mode_ids)
    slice_value = Slice(
        slot=state.slot,
        stage=stage,
        modes=ids,
        state=state.tdm.reduced(ids),
        readouts=dict(state.readouts),
        in_flight=tuple(state.tdm.in_flight),
        outputs=dict(state.named_outputs),
    )
    state.slices[(state.slot, stage)] = slice_value
    if delta is not None:
        delta.slices.append(slice_value)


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
    plan: Plan,
    state: RunState,
    event: PlannedEvent,
    slot: int,
    slot_inputs: SlotInputs | None = None,
) -> dict[str, Any]:
    pending = _pending_for_event(plan, state, event, slot)
    resolved = resolve_event_params(
        plan,
        event,
        slot,
        state.readouts,
        pending=pending,
        require_pending=True,
        policy=state.control_policy,
    )
    if slot_inputs is not None:
        locked = dict(resolved)
        for (instance, param), delta in slot_inputs.phase_increments.items():
            if instance != event.instance:
                continue
            if param not in locked:
                raise RunError(
                    f"{event.instance}.{param}: slot input target parameter not found"
                )
            base = locked[param]
            if isinstance(base, complex) or not math.isfinite(float(base) + float(delta)):
                raise RunError(f"{event.instance}.{param}: slot input angle must be finite")
            value = float(base) + float(delta)
            if event.kind in {"beamsplitter", "phase", "homodyne"} and param in {
                "theta",
                "phi",
            }:
                value = real_phi(value, f"{event.kind}.{param}")
            elif event.kind == "displace" and param == "alpha":
                raise RunError("slot phase increment cannot target a complex displacement")
            locked[param] = value
        if event.kind == "homodyne":
            lo_delta = slot_inputs.lo_phases.get(event.instance, slot_inputs.lo_phase)
            if lo_delta != 0.0:
                locked["phi"] = real_phi(
                    float(locked.get("phi", 0.0)) + float(lo_delta),
                    f"{event.kind}.phi",
                )
        resolved = locked
    if state.process_state is not None:
        resolved = resolve_event_inputs(event, state.process_state, resolved)
    return resolved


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
        target_slot = slot + binding.total_delay
        applied_gain = binding.gain
        applied_offset = binding.offset
        if state.control_policy is not None:
            overlay = resolve_policy_gain_offset(
                state.control_policy,
                binding.target_instance,
                binding.target_param,
                target_slot,
            )
            if overlay is not None:
                applied_gain, applied_offset = overlay
        value = complex(record.value) * applied_gain + applied_offset
        scaled: float | complex = float(value.real) if value.imag == 0.0 else value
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
    plan: Plan,
    state: RunState,
    event: PlannedEvent,
    slot: int,
    delta: _Delta | None = None,
    slot_inputs: SlotInputs | None = None,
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
        if state.run_kind == "unconditional":
            _moments.on_add_mode(state)
        state.named_outputs[mode] = mode
        _append_log(
            state,
            delta,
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
        params = _resolve_params(plan, state, event, slot, slot_inputs)
        gate_transform: Any | None = None
        if (
            state.run_kind == "unconditional"
            and state.moment_state is not None
            and state.moment_state.pending
        ):
            gate_transform = local_affine(kind, params)[0]
        outputs = tuple(
            EventKey(event.instance, port, slot, kind) for port in event.output_ports
        )
        if state.config.gate_impl == "local" and not state.tdm._verify_uncertainty:
            # Exclusive working-state fast path: only acted blocks change;
            # full finite/uncertainty/binding validation runs at slot end.
            gate_transform = apply_local_gate_inplace(
                state.tdm.state, kind, params, phys
            )
            state.tdm.replace_modes(
                input_modes, outputs, state.tdm.state, _trusted=True
            )
        else:
            if state.config.gate_impl == "local":
                new_state = apply_local_gate(state.tdm.state, kind, params, phys)
            else:
                new_state = apply_optical_gate(state.tdm.state, kind, params, phys)
            state.tdm.replace_modes(input_modes, outputs, new_state)
        if gate_transform is not None:
            _moments.on_gate(state, phys, gate_transform)
        for port_input, mode in zip(event.inputs, input_modes, strict=True):
            _append_log(
                state,
                delta,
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
            _append_log(
                state,
                delta,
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
        params = _resolve_params(plan, state, event, slot, slot_inputs)
        if state.run_kind == "unconditional":
            if kind != "homodyne":
                raise RunError(
                    f"{event.instance}: unconditional mode supports only ideal "
                    "homodyne measurements"
                )
            physical = state.tdm.physical(mode)
            if physical is None:
                raise StateError(f"{event.instance}: measured mode has no physical index")
            _moments.accumulate_measurement(
                state,
                instance=event.instance,
                slot=slot,
                mode=mode,
                physical=physical,
                phi=float(params["phi"]),
                delta=delta,
            )
            _append_log(
                state,
                delta,
                EventLog(
                    action="measure",
                    slot=slot,
                    instance=event.instance,
                    port="in",
                    key=EventKey(event.instance, "out", slot, kind),
                    mode=mode,
                ),
            )
            _drop_pending_for_event(state, event, slot)
            return None
        record = measure_mode(
            state.tdm,
            mode,
            event=event,
            slot=slot,
            params=params,
            config=state.config,
            readouts=state.readouts,
            consumed=state.consumed,
            branch_policy=state.random_policy,
            branch_tag=state.random_tag,
        )
        state.readouts[record.key] = record.value
        if delta is not None:
            delta.records.append(record)
        _schedule_controls(plan, state, record, slot)
        _append_log(
            state,
            delta,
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
        _append_log(
            state,
            delta,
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
        if state.run_kind == "unconditional":
            physical = state.tdm.physical(mode)
            if physical is None:
                raise StateError(f"{event.instance}: discarded mode has no physical index")
            _moments.on_discard(state, physical)
        state.tdm.discard(mode)
        _append_log(
            state,
            delta,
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
        _append_log(
            state,
            delta,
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


def _flush_bounded_slot(state: RunState) -> None:
    """Release history already captured in the step delta at a slot boundary."""

    state.logs.clear()
    state.readouts.clear()
    state.consumed.clear()
    state.named_outputs.clear()
    state.delay_available.clear()
    state.slices.clear()
    state.tdm.compact_retired(state.slot + 1)
    if state.moment_state is not None:
        state.moment_state.results.clear()


def _validate_slot_inputs(
    plan: Plan, state: RunState, slot_inputs: SlotInputs | None
) -> None:
    if slot_inputs is None:
        return
    if not isinstance(slot_inputs, SlotInputs):
        raise TypeError("slot_inputs must be SlotInputs or None")
    if slot_inputs.slot is not None:
        if state.slot_open:
            expected = state.slot
        elif bool(plan.events) and state.event_index == len(plan.events):
            expected = state.slot + 1
        else:
            expected = state.slot
        if int(slot_inputs.slot) != int(expected):
            raise RunError(
                f"slot_inputs was frozen for slot {slot_inputs.slot}, expected {expected}"
            )


def _step_event_inplace(
    plan: Plan,
    state: RunState,
    delta: _Delta | None = None,
    slot_inputs: SlotInputs | None = None,
) -> MeasurementRecord | None:
    if delta is None:
        delta = _Delta()
    _validate_state(plan, state)
    if not plan.events:
        raise RunError("plan has no executable events")
    if not state.slot_open:
        if state.event_index == len(plan.events):
            state.slot += 1
            state.event_index = 0
        _begin_slot(plan, state, delta)
    if state.event_index >= len(plan.events):
        raise StateError("event cursor is beyond the current slot")
    index = state.event_index
    event = plan.events[index]
    if index == plan.pre_measure_pos:
        _capture(plan, state, "pre_measure", delta)
    record = _execute_event_inplace(plan, state, event, state.slot, delta, slot_inputs)
    state.event_index += 1
    state.active_peak = max(state.active_peak, state.tdm.nmode)
    if index == plan.post_measure_pos - 1:
        _capture(plan, state, "post_measure", delta)
    if state.event_index == len(plan.events):
        if plan.pre_measure_pos == len(plan.events):
            _capture(plan, state, "pre_measure", delta)
        if plan.post_measure_pos == len(plan.events):
            _capture(plan, state, "post_measure", delta)
        if state.delay_available:
            raise StateError(
                f"slot {state.slot}: unconsumed delayed outputs {state.delay_available!r}"
            )
        # Full uncertainty check before the slot is committed (slot policy
        # deferred it here; strict policy already checked every event).
        state.tdm.validate(uncertainty=True)
        _capture(plan, state, "slot_end", delta)
        _note_peaks(state)
        state.slot_open = False
        if state.config.history == "bounded":
            _flush_bounded_slot(state)
    else:
        _note_peaks(state)
    return record


def _step_slot_inplace(
    plan: Plan,
    state: RunState,
    delta: _Delta | None = None,
    slot_inputs: SlotInputs | None = None,
) -> None:
    if delta is None:
        delta = _Delta()
    if not plan.events:
        raise RunError("plan has no executable events")
    while True:
        _step_event_inplace(plan, state, delta, slot_inputs)
        if not state.slot_open and state.event_index == len(plan.events):
            return


def _new_step_result(plan: Plan, state: RunState, delta: _Delta) -> StepResult:
    return StepResult(
        state=state,
        events=tuple(delta.events),
        records=tuple(delta.records),
        slices=tuple(delta.slices),
        metrics=_metrics(plan, state),
        moment_results=tuple(delta.moment_results),
    )


def step_event(
    plan: Plan, state: RunState, *, slot_inputs: SlotInputs | None = None
) -> StepResult:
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
    _validate_slot_inputs(plan, state, slot_inputs)
    clone = state.copy()
    clone.tdm.set_uncertainty_checks(True)
    delta = _Delta()
    _step_event_inplace(plan, clone, delta, slot_inputs)
    return _new_step_result(plan, clone, delta)


def step_slot(
    plan: Plan, state: RunState, *, slot_inputs: SlotInputs | None = None
) -> StepResult:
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
    _validate_slot_inputs(plan, state, slot_inputs)
    clone = state.copy()
    if clone.config.check_policy == "slot":
        clone.tdm.set_uncertainty_checks(False)
    delta = _Delta()
    try:
        _step_slot_inplace(plan, clone, delta, slot_inputs)
    finally:
        clone.tdm.set_uncertainty_checks(True)
    return _new_step_result(plan, clone, delta)


def snapshot(state: RunState) -> RunState:
    """Return an independent in-memory snapshot of a run state.

    Args:
        state: Run state to copy.

    Returns:
        A new :class:`RunState` that shares no arrays, lists, sets or queues
        with ``state``; advancing either copy leaves the other untouched.
    """

    state.tdm.validate(uncertainty=True)
    if state.config.budget_bytes is not None:
        _budget.enforce_snapshot_budget(state)
    new = state.copy()
    new.tdm.set_uncertainty_checks(True)
    return new


def resume(
    plan: Plan,
    state: RunState,
    *,
    config: RunConfig | None = None,
    policy: Any | None = None,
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
    expected_policy = policy_fingerprint(policy) if policy is not None else ""
    if state.policy_version != expected_policy:
        raise ConfigMismatchError(
            "run state control policy version does not match the supplied policy"
        )
    state.tdm.validate(uncertainty=True)
    if config is not None:
        expected = config_fingerprint(plan, config)
        if expected != state.config_version:
            raise ConfigMismatchError(
                f"run state belongs to config version {state.config_version}, "
                f"not {expected}"
            )
    if state.config.budget_bytes is not None:
        _budget.enforce_snapshot_budget(state)
    new = state.copy()
    new.tdm.set_uncertainty_checks(True)
    return new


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
    if clone.config.check_policy == "slot":
        clone.tdm.set_uncertainty_checks(False)
    delta = _Delta()
    try:
        for _ in range(count):
            _step_slot_inplace(plan, clone, delta)
    finally:
        clone.tdm.set_uncertainty_checks(True)
    return _new_step_result(plan, clone, delta)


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
    if clone.config.check_policy == "slot":
        clone.tdm.set_uncertainty_checks(False)
    delta = _Delta()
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
    try:
        while not (
            _completed_current(plan, clone) and clone.slot >= desired_last
        ):
            if not clone.slot_open and clone.event_index == 0 and clone.slot > desired_last:
                break
            _step_slot_inplace(plan, clone, delta)
    finally:
        clone.tdm.set_uncertainty_checks(True)
    return _new_step_result(plan, clone, delta)
