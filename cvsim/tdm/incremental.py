"""Incremental recomputation with layered dependency keys (P6-1 / V11a).

The strict full path remains ``cvsim.tdm.runtime`` driven from slot 0.  This
module caches compiled plans, checkpoint states and layered dependency keys so
a physical change that first acts at slot ``k`` can reuse the committed state
at ``k`` and recompute only slots ``>= k``.  Changes whose dependency cannot
be proven local (delay routing, shared noise serial history, topology edits)
fall back to a full run and record the reason.  Disabling the switch forces
the strict full path as well.  Window edits need fixed lab-level waveform
records, so an enabled window change is rejected with
``window_change_unsupported`` instead of returning cached data; disabling the
switch still takes the strict full fallback.  Checkpoints default to slot 0
only to avoid per-slot copies of a growing run state.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from cvsim.tdm import runtime
from cvsim.tdm._validation import is_int
from cvsim.tdm.budget import (
    enforce_incremental_budget,
    estimate_incremental_memory,
    estimate_state_footprint,
)
from cvsim.tdm.compiler import Plan, PlannedEvent, compile_network
from cvsim.tdm.config import (
    EventLog,
    RunConfig,
    Slice,
    config_fingerprint,
    validate_config,
)
from cvsim.tdm.errors import BudgetError, TdmError
from cvsim.tdm.measurement import MeasurementRecord
from cvsim.tdm.moments import MomentResult
from cvsim.tdm.network import Network, network_fingerprint
from cvsim.tdm.policy import (
    apply_policy_to_state,
    normalize_control_policy,
)
from cvsim.tdm.processes import validate_process_spec
from cvsim.tdm.runtime import RunState

INCREMENTAL_VERSION = "incremental_v1"
MODEL_VERSION = "gaussian_xxpp_v1"

__all__ = [
    "INCREMENTAL_VERSION",
    "Change",
    "Invalidation",
    "IncrementalCache",
    "IncrementalError",
    "IncrementalResult",
    "IncrementalRunner",
    "IncrementalStreamResult",
    "run_incremental_stream",
    "compare_runs",
    "compute_invalidation",
    "dependency_key",
    "replace_parameter",
]


class IncrementalError(TdmError):
    """Raised for invalid incremental changes.

    ``code`` is a stable machine-readable token; ``window_change_unsupported``
    is raised when a window edit reaches the TDM layer, which has no raw
    waveform records and must not pretend that cached results were re-extracted.
    """

    def __init__(self, message: str, *, code: str = "incremental_invalid") -> None:
        self.code = code
        super().__init__(message)


def _window_unsupported() -> IncrementalError:
    return IncrementalError(
        "window change requires fixed raw waveform records and re-extraction in "
        "cvsim.lab.engineering_run; the TDM incremental layer cannot apply it",
        code="window_change_unsupported",
    )


@dataclass(frozen=True)
class Change:
    """One requested modification against a base run.

    ``category`` is one of ``layout``, ``window``, ``parameter``, ``delay``,
    ``gain`` or ``process``.  ``effective_slot`` is the first slot whose
    physics uses the new value (branch-policy semantics for ``gain``).
    """

    category: str
    instance: str | None = None
    param: str | None = None
    value: Any = None
    effective_slot: int = 0
    policy_patch: Mapping[str, Any] | None = None
    new_network: Network | None = None
    new_config: RunConfig | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Invalidation:
    """Earliest affected point and reuse decision for one change."""

    start_slot: int | None
    start_event: int | None
    affected_instances: tuple[str, ...]
    reason: str
    full_recompute: bool
    requires_reextraction: bool = False
    topology_changed: bool = False
    cache_layers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_slot": self.start_slot,
            "start_event": self.start_event,
            "affected_instances": list(self.affected_instances),
            "reason": self.reason,
            "full_recompute": self.full_recompute,
            "requires_reextraction": self.requires_reextraction,
            "topology_changed": self.topology_changed,
            "cache_layers": list(self.cache_layers),
        }


@dataclass
class IncrementalCache:
    """Compiled-plan and dependency-keyed state cache with hit counters.

    Snapshot keys are ``(namespace, slot)`` pairs where the namespace is a
    digest of the complete layered dependency key (design, model, precision,
    clock, inputs, random, observation, history, budget and time range), so
    runners with different configurations never share or overwrite each
    other's checkpoints.
    """

    plans: dict[str, Plan] = field(default_factory=dict)
    snapshots: dict[tuple[str, int], RunState] = field(default_factory=dict)
    plan_hits: int = 0
    plan_misses: int = 0
    snapshot_hits: int = 0
    snapshot_misses: int = 0

    def compile(self, network: Network) -> tuple[Plan, bool]:
        """Compile or reuse a plan keyed by the physics network fingerprint."""

        key = network_fingerprint(network)
        cached = self.plans.get(key)
        if cached is not None:
            self.plan_hits += 1
            return cached, True
        plan = compile_network(network)
        self.plans[plan.version] = plan
        self.plan_misses += 1
        return plan, False

    def remember(self, plan: Plan) -> None:
        """Insert an already-compiled plan into the cache."""

        self.plans[plan.version] = plan

    def remember_snapshot(self, key: tuple[str, int], state: RunState) -> None:
        self.snapshots[key] = state.copy()

    def get_snapshot(self, key: tuple[str, int]) -> RunState | None:
        state = self.snapshots.get(key)
        if state is None:
            self.snapshot_misses += 1
            return None
        self.snapshot_hits += 1
        return state.copy()

    def stats(self) -> dict[str, int]:
        return {
            "plan_hits": self.plan_hits,
            "plan_misses": self.plan_misses,
            "snapshot_hits": self.snapshot_hits,
            "snapshot_misses": self.snapshot_misses,
            "plans_cached": len(self.plans),
            "snapshots_cached": len(self.snapshots),
        }


@dataclass
class IncrementalResult:
    """Aggregated run result with incremental provenance.

    ``checkpoint_used`` is the slot boundary restored from a checkpoint.
    ``recomputed_from_slot`` is the earliest slot actually re-executed when
    execution resumed (``None`` when a cached result needed no execution).
    ``reused_slots`` counts slots strictly before ``checkpoint_used`` (or all
    slots for a fully cached result).  When the checkpoint precedes the
    invalidation point, ``replayed_slots`` reports the unchanged old-prefix
    slots replayed from the checkpoint and ``recomputed_slots`` reports the
    suffix slots recomputed with the changed physics.
    """

    mode: str
    fallback_reason: str | None
    change: Change | None
    invalidation: Invalidation | None
    checkpoint_used: int | None
    recomputed_from_slot: int | None
    reused_slots: int
    slots: int
    plan: Plan
    config: RunConfig
    state: RunState
    records: tuple[MeasurementRecord, ...]
    readouts: dict[Any, float | complex]
    slices: dict[tuple[int, str], Slice]
    events: tuple[EventLog, ...]
    moment_results: tuple[MomentResult, ...]
    metrics: dict[str, Any]
    cache_hits: tuple[str, ...]
    cache_misses: tuple[str, ...]
    verification: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    replayed_slots: int = 0
    recomputed_slots: int = 0

    @property
    def tdm(self) -> Any:
        return self.state.tdm


def _hash(payload: Any) -> str:
    def default(value: Any) -> Any:
        if isinstance(value, complex):
            return {"__complex__": [value.real, value.imag]}
        if hasattr(value, "kind") and hasattr(value, "alpha"):
            return {
                "kind": value.kind,
                "alpha": [complex(value.alpha).real, complex(value.alpha).imag],
                "r": getattr(value, "r", 0.0),
                "phi": getattr(value, "phi", 0.0),
            }
        raise TypeError(f"not canonicalizable: {type(value)!r}")

    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=default)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_input_state(value: Any) -> Any:
    if value is None:
        return None
    kind = getattr(value, "kind", None)
    alpha = complex(getattr(value, "alpha", 0j))
    return {
        "kind": kind,
        "alpha": [alpha.real, alpha.imag],
        "r": float(getattr(value, "r", 0.0)),
        "phi": float(getattr(value, "phi", 0.0)),
    }


def _canonical_input_override(override: Any) -> Any:
    if isinstance(override, Mapping):
        items = sorted(override.items(), key=lambda item: str(item[0]))
        return {
            "mapping": [
                [
                    int(slot) if is_int(slot) else repr(slot),
                    _canonical_input_state(value),
                ]
                for slot, value in items
            ]
        }
    if isinstance(override, Sequence) and not isinstance(
        override, (str, bytes, bytearray)
    ):
        return {"sequence": [_canonical_input_state(value) for value in override]}
    return {"invalid": repr(override)}


def dependency_key(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    start_slot: int = 0,
    model: str = MODEL_VERSION,
) -> dict[str, str]:
    """Return layered cache keys for plan, model, clock, inputs and observations.

    Layout changes live outside ``Network`` and therefore never alter these
    keys.  Every layer is hashed independently so a hit/miss can be attributed
    to the exact dependency that changed.
    """

    if not isinstance(plan, Plan):
        raise IncrementalError("plan must be a compiled Plan")
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 0:
        raise IncrementalError("slots must be a non-negative integer")
    if isinstance(start_slot, bool) or not isinstance(start_slot, int) or start_slot < 0:
        raise IncrementalError("start_slot must be a non-negative integer")
    network = plan.network
    clock_payload = {
        "clock_period_s": float(network.clock_period_s),
        "bases": [
            {
                "name": basis.name,
                "kind": basis.kind,
                "orthogonal": bool(basis.orthogonal),
                "windows": [list(w) for w in basis.windows],
                "period_s": basis.period_s,
            }
            for basis in network.bases
        ],
    }
    processes_payload: Any = None
    if config.processes is not None:
        processes_payload = validate_process_spec(config.processes)
    observation_payload = {
        "observe": list(config.observe),
        "readouts": [
            [
                key.instance,
                key.port,
                int(key.slot),
                key.op,
                [complex(value).real, complex(value).imag],
            ]
            for key, value in sorted(
                config.readouts.items(),
                key=lambda item: (
                    item[0].instance,
                    item[0].port,
                    item[0].slot,
                    item[0].op,
                ),
            )
        ],
    }
    return {
        "design": plan.version,
        "model": model,
        "precision": _hash(
            {
                "gate_impl": config.gate_impl,
                "check_policy": config.check_policy,
                "measurement_mode": config.measurement_mode,
            }
        ),
        "clock": _hash(clock_payload),
        "inputs": _hash(
            {
                "sources": {
                    source: _canonical_input_state(state)
                    for source, state in sorted(plan.source_defaults.items())
                },
                "overrides": {
                    source: _canonical_input_override(override)
                    for source, override in sorted(config.inputs.items())
                },
            }
        ),
        "random": _hash(
            {
                "seed": int(config.seed),
                "repeat": int(config.repeat),
                "measurement_mode": config.measurement_mode,
                "processes": processes_payload,
            }
        ),
        "history": _hash({"history": config.history}),
        "budget_bytes": _hash({"budget_bytes": config.budget_bytes}),
        "observation": _hash(observation_payload),
        "time_range": _hash({"start_slot": start_slot, "slots": slots}),
    }


def replace_parameter(network: Network, instance: str, param: str, value: Any) -> Network:
    """Return a copy of ``network`` with one instance parameter replaced."""

    if not isinstance(network, Network):
        raise IncrementalError("network must be a Network")
    instances = []
    found = False
    for inst in network.instances:
        if inst.id == instance:
            if param not in inst.params:
                raise IncrementalError(
                    f"instance {instance!r} has no parameter {param!r}",
                    code="unknown_parameter",
                )
            if inst.kind == "delay" and param == "d" and (
                isinstance(value, bool) or not isinstance(value, int) or value < 1
            ):
                raise IncrementalError(
                    f"instance {instance!r} parameter 'd' must be a positive integer, "
                    f"got {value!r}",
                    code="invalid_delay_value",
                )
            params = dict(inst.params)
            params[param] = value
            instances.append(replace(inst, params=params))
            found = True
        else:
            instances.append(inst)
    if not found:
        raise IncrementalError(
            f"instance {instance!r} not found", code="unknown_instance"
        )
    new_network = replace(network, instances=tuple(instances))
    # Validate eagerly so callers never see a malformed plan.
    try:
        compile_network(new_network)
    except TdmError as exc:
        raise IncrementalError(
            f"invalid parameter replacement: {exc}", code="invalid_change"
        ) from exc
    return new_network


def _downstream_instances(plan: Plan, instance: str) -> tuple[str, ...]:
    """Static transitive downstream instance ids (optics and feed-forward)."""

    by_id = {event.instance: event for event in plan.events}
    if instance not in by_id:
        raise IncrementalError(
            f"instance {instance!r} not found in plan", code="unknown_instance"
        )
    downstream: dict[str, set[str]] = {event.instance: set() for event in plan.events}
    for event in plan.events:
        for port_input in event.inputs:
            downstream.setdefault(port_input.source_instance, set()).add(event.instance)
            downstream.setdefault(event.instance, set())
    for binding in plan.feedforward:
        downstream.setdefault(binding.source_instance, set()).add(binding.target_instance)
        downstream.setdefault(binding.target_instance, set())
    seen: set[str] = set()
    stack = list(downstream.get(instance, ()))
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(downstream.get(current, ()))
    seen.discard(instance)
    return tuple(sorted({instance, *seen}))


def _same_topology(old_plan: Plan, new_plan: Plan) -> bool:
    if dict(old_plan.delays) != dict(new_plan.delays):
        return False
    if len(old_plan.events) != len(new_plan.events):
        return False
    for a, b in zip(old_plan.events, new_plan.events, strict=True):
        if (
            a.instance != b.instance
            or a.kind != b.kind
            or a.inputs != b.inputs
            or a.output_ports != b.output_ports
            or a.primary_port != b.primary_port
            or a.index != b.index
            or a.rank != b.rank
        ):
            return False
    return old_plan.feedforward == new_plan.feedforward


def _plan_event(plan: Plan, instance: str) -> PlannedEvent:
    try:
        return plan.event(instance)
    except KeyError as exc:
        raise IncrementalError(
            f"instance {instance!r} not found in plan", code="unknown_instance"
        ) from exc


def _strict_delay_value(change: Change) -> int:
    value = change.value
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise IncrementalError(
            f"delay change value must be a positive integer, got {value!r}",
            code="invalid_delay_value",
        )
    return value


def compute_invalidation(
    plan: Plan,
    change: Change,
    *,
    slots: int,
    new_plan: Plan | None = None,
) -> Invalidation:
    """Compute the earliest affected slot/event and whether reuse is valid."""

    if not isinstance(change, Change):
        raise IncrementalError("change must be a Change")
    if isinstance(change.effective_slot, bool) or not isinstance(
        change.effective_slot, int
    ) or change.effective_slot < 0:
        raise IncrementalError("effective_slot must be a non-negative integer")
    category = change.category
    if category == "layout":
        return Invalidation(
            start_slot=None,
            start_event=None,
            affected_instances=(),
            reason="layout_only",
            full_recompute=False,
            cache_layers=("design_physics", "compiled_plan", "checkpoints", "observables"),
        )
    if category == "window":
        return Invalidation(
            start_slot=None,
            start_event=None,
            affected_instances=(),
            reason="window_reextraction",
            full_recompute=False,
            requires_reextraction=True,
            cache_layers=(
                "design_physics",
                "compiled_plan",
                "checkpoints",
                "raw_records",
                "observables",
            ),
        )
    if category == "gain":
        targets: list[str] = []
        if change.policy_patch is not None:
            controls = change.policy_patch.get("controls")
            if isinstance(controls, Mapping):
                targets.extend(str(key) for key in controls)
            else:
                targets.extend(
                    str(key)
                    for key in change.policy_patch
                    if key not in {"version", "effective_from_slot", "parent_commit_id", "controls"}
                )
        if not targets and "target" in change.meta:
            targets.append(str(change.meta["target"]))
        affected: set[str] = set()
        for target in targets:
            instance = target.split(".", 1)[0]
            affected.update(_downstream_instances(plan, instance))
        event_index = None
        if change.effective_slot == 0 and plan.events:
            event_index = 0
        return Invalidation(
            start_slot=change.effective_slot,
            start_event=event_index,
            affected_instances=tuple(sorted(affected)),
            reason="future_control_policy",
            full_recompute=False,
            cache_layers=(
                "design_physics",
                "compiled_plan",
                "checkpoints",
                "clock",
                "inputs",
                "observables",
            ),
        )
    if category == "parameter":
        if not change.instance or not change.param:
            raise IncrementalError("parameter change requires instance and param")
        event = _plan_event(plan, change.instance)
        if event.kind == "delay":
            return Invalidation(
                start_slot=0,
                start_event=event.index,
                affected_instances=_downstream_instances(plan, change.instance),
                reason="delay_routing_changed",
                full_recompute=True,
            )
        topology_changed = new_plan is not None and not _same_topology(plan, new_plan)
        if topology_changed:
            return Invalidation(
                start_slot=0,
                start_event=event.index,
                affected_instances=_downstream_instances(plan, change.instance),
                reason="topology_changed",
                full_recompute=True,
                topology_changed=True,
            )
        start_slot = max(0, change.effective_slot)
        return Invalidation(
            start_slot=start_slot,
            start_event=event.index,
            affected_instances=_downstream_instances(plan, change.instance),
            reason="parameter_changed",
            full_recompute=False,
            cache_layers=(
                "checkpoints",
                "clock",
                "inputs",
                "random",
                "observables",
            ),
        )
    if category == "delay":
        if not change.instance:
            raise IncrementalError("delay change requires instance")
        event = _plan_event(plan, change.instance)
        if change.new_network is None or change.value is not None:
            _strict_delay_value(change)
        return Invalidation(
            start_slot=0,
            start_event=event.index,
            affected_instances=_downstream_instances(plan, change.instance),
            reason="delay_routing_changed",
            full_recompute=True,
        )
    if category == "process":
        return Invalidation(
            start_slot=0,
            start_event=None,
            affected_instances=tuple(sorted(event.instance for event in plan.events)),
            reason="shared_noise_serial_dependency",
            full_recompute=True,
        )
    raise IncrementalError(f"unsupported change category {category!r}")


@dataclass
class _Timeline:
    plan: Plan
    config: RunConfig
    slots: int
    checkpoint_slots: tuple[int, ...]
    records_by_slot: dict[int, list[MeasurementRecord]]
    events_by_slot: dict[int, list[EventLog]]
    slices: dict[tuple[int, str], Slice]
    moments_by_slot: dict[int, list[MomentResult]]
    state: RunState
    records: tuple[MeasurementRecord, ...]
    readouts: dict[Any, float | complex]
    events: tuple[EventLog, ...]
    moment_results: tuple[MomentResult, ...]
    metrics: dict[str, Any]
    snapshot_report: dict[str, Any] = field(default_factory=dict)


def _resolve_checkpoint_slots(
    slots: int, checkpoint_slots: Iterable[int] | None
) -> tuple[int, ...]:
    """Resolve requested checkpoint slots.

    ``None`` stores only the cold-start slot 0 snapshot, avoiding per-slot
    copies of an ever-growing ``RunState`` (slot-quadratic memory on large
    networks).  Callers that want denser reuse pass explicit slots.
    """

    if checkpoint_slots is None:
        return (0,)
    wanted: set[int] = set()
    for checkpoint in checkpoint_slots:
        if (
            isinstance(checkpoint, bool)
            or not isinstance(checkpoint, int)
            or checkpoint < 0
        ):
            raise IncrementalError("checkpoint_slots must be non-negative integers")
        if checkpoint <= slots:
            wanted.add(checkpoint)
    return tuple(sorted(wanted))


def _snapshot_namespace(cache_key: Mapping[str, str]) -> str:
    return _hash(dict(cache_key))


def _run_timeline(
    plan: Plan,
    config: RunConfig,
    slots: int,
    *,
    checkpoint_slots: Iterable[int] | None = None,
    cache: IncrementalCache | None = None,
    snapshot_namespace: str | None = None,
    snapshot_budget_bytes: int | None = None,
    snapshot_policy: str = "latest",
) -> _Timeline:
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 0:
        raise IncrementalError("slots must be a non-negative integer")
    if snapshot_budget_bytes is not None and (
        isinstance(snapshot_budget_bytes, bool)
        or not isinstance(snapshot_budget_bytes, int)
        or snapshot_budget_bytes < 0
    ):
        raise IncrementalError("snapshot_budget_bytes must be a non-negative integer")
    if snapshot_policy not in {"latest", "earliest"}:
        raise IncrementalError("snapshot_policy must be 'latest' or 'earliest'")
    resolved_checkpoints = _resolve_checkpoint_slots(slots, checkpoint_slots)
    wanted = set(resolved_checkpoints)
    preflight = estimate_incremental_memory(
        plan,
        config,
        slots=slots,
        checkpoint_slots=resolved_checkpoints,
        snapshot_budget_bytes=snapshot_budget_bytes,
        snapshot_policy=snapshot_policy,
    )
    enforce_incremental_budget(preflight, config.budget_bytes)
    snapshot_sizes: dict[int, int] = {}
    snapshots_evicted: set[int] = set()
    snapshot_bytes_retained = 0

    def remember(slot: int) -> None:
        nonlocal snapshot_bytes_retained
        if cache is None or snapshot_namespace is None:
            return
        footprint = estimate_state_footprint(state)["state_bytes"]
        if snapshot_budget_bytes is not None:
            if footprint > snapshot_budget_bytes:
                raise BudgetError(
                    f"incremental snapshot at slot {slot} needs {footprint} bytes > "
                    f"snapshot budget {snapshot_budget_bytes} bytes"
                )
            if snapshot_policy == "earliest":
                if snapshot_bytes_retained + footprint > snapshot_budget_bytes:
                    snapshots_evicted.add(slot)
                    return
            else:
                while (
                    snapshot_sizes
                    and snapshot_bytes_retained + footprint > snapshot_budget_bytes
                ):
                    victim = min(snapshot_sizes)
                    snapshot_bytes_retained -= snapshot_sizes.pop(victim)
                    cache.snapshots.pop((snapshot_namespace, victim), None)
                    snapshots_evicted.add(victim)
        cache.remember_snapshot((snapshot_namespace, slot), state)
        snapshot_sizes[slot] = int(footprint)
        snapshot_bytes_retained += int(footprint)

    state = runtime.initialize(plan, config)
    records_by_slot: dict[int, list[MeasurementRecord]] = {}
    events_by_slot: dict[int, list[EventLog]] = {}
    slices: dict[tuple[int, str], Slice] = {}
    moments_by_slot: dict[int, list[MomentResult]] = {}
    all_records: list[MeasurementRecord] = []
    all_events: list[EventLog] = []
    all_moments: list[MomentResult] = []
    readouts: dict[Any, float | complex] = {}
    metrics: dict[str, Any] = {}
    for slot in range(slots):
        if slot in wanted:
            remember(slot)
        step = runtime.step_slot(plan, state)
        state = step.state
        records_by_slot[slot] = list(step.records)
        events_by_slot[slot] = list(step.events)
        moments_by_slot[slot] = list(step.moment_results)
        all_records.extend(step.records)
        all_events.extend(step.events)
        all_moments.extend(step.moment_results)
        for record in step.records:
            readouts[record.key] = record.value
        for item in step.slices:
            slices[(item.slot, item.stage)] = item
        metrics = dict(step.metrics)
    if slots in wanted:
        remember(slots)
    snapshot_report = {
        "requested_slots": sorted(resolved_checkpoints),
        "retained_slots": sorted(snapshot_sizes),
        "evicted_slots": sorted(snapshots_evicted),
        "retained_bytes": int(snapshot_bytes_retained),
        "snapshot_budget_bytes": snapshot_budget_bytes,
        "snapshot_policy": snapshot_policy,
        "budget_preflight": preflight,
    }
    return _Timeline(
        plan=plan,
        config=config,
        slots=slots,
        checkpoint_slots=resolved_checkpoints,
        records_by_slot=records_by_slot,
        events_by_slot=events_by_slot,
        slices=slices,
        moments_by_slot=moments_by_slot,
        state=state,
        records=tuple(all_records),
        readouts=readouts,
        events=tuple(all_events),
        moment_results=tuple(all_moments),
        metrics=metrics,
        snapshot_report=snapshot_report,
    )


def _switch_identity(state: RunState, plan: Plan, config: RunConfig) -> RunState:
    clone = state.copy()
    clone.plan_version = plan.version
    clone.config = config
    clone.config_version = config_fingerprint(plan, config)
    return clone


def _metrics_of(state: RunState) -> dict[str, Any]:
    tdm = state.tdm
    return {
        "slot": state.slot,
        "event_index": state.event_index,
        "slot_open": state.slot_open,
        "active_modes": tdm.nmode,
        "active_mode_peak": state.active_peak,
        "pending_controls": len(state.pending_controls),
        "tdm_records": len(tdm.records),
        "random_policy": state.random_policy,
    }


def _collect_state_slices(state: RunState) -> dict[tuple[int, str], Slice]:
    return {(item.slot, item.stage): item for item in state.slices.values()}


def _compare_states(a: RunState, b: RunState) -> tuple[bool, float, float]:
    ta, tb = a.tdm, b.tdm
    if tuple(ta.mode_ids) == tuple(tb.mode_ids):
        va, vb = ta.state.V, tb.state.V
        ra, rb = ta.state.rbar, tb.state.rbar
        return (
            True,
            float(np.max(np.abs(va - vb))) if va.size else 0.0,
            float(np.max(np.abs(ra - rb))) if ra.size else 0.0,
        )
    ids_a = sorted(ta.mode_ids)
    ids_b = sorted(tb.mode_ids)
    if ids_a != ids_b:
        return False, float("inf"), float("inf")
    pa = [ta.physical(mode) for mode in ids_a]
    pb = [tb.physical(mode) for mode in ids_b]
    pa_clean = [int(i) for i in pa if i is not None]
    pb_clean = [int(i) for i in pb if i is not None]
    if len(pa_clean) != len(ids_a) or len(pb_clean) != len(ids_b):
        return False, float("inf"), float("inf")
    m = len(ids_a)
    ia = pa_clean + [m + i for i in pa_clean]
    ib = pb_clean + [m + i for i in pb_clean]
    va = ta.state.V[np.ix_(ia, ia)]
    vb = tb.state.V[np.ix_(ib, ib)]
    ra = ta.state.rbar[ia]
    rb = tb.state.rbar[ib]
    return (
        True,
        float(np.max(np.abs(va - vb))) if va.size else 0.0,
        float(np.max(np.abs(ra - rb))) if ra.size else 0.0,
    )


def _compare_events(
    a: tuple[EventLog, ...], b: tuple[EventLog, ...]
) -> tuple[bool, bool]:
    count_equal = len(a) == len(b)
    equal = count_equal and all(
        left == right for left, right in zip(a, b, strict=True)
    )
    return count_equal, equal


def _compare_moments(
    a: tuple[MomentResult, ...], b: tuple[MomentResult, ...], *, atol: float
) -> tuple[bool, bool, float]:
    if len(a) != len(b):
        return False, False, float("inf")
    keys_equal = True
    windows_equal = True
    max_diff = 0.0
    for left, right in zip(a, b, strict=True):
        window_equal = (
            left.start_slot == right.start_slot and left.end_slot == right.end_slot
        )
        keys_equal_for_item = (
            left.query == right.query
            and window_equal
            and tuple(left.target_names) == tuple(right.target_names)
            and left.valid == right.valid
            and left.reason == right.reason
        )
        if not keys_equal_for_item:
            keys_equal = False
        if not window_equal:
            windows_equal = False
        if (
            left.mean.shape != right.mean.shape
            or left.covariance.shape != right.covariance.shape
        ):
            max_diff = float("inf")
            continue
        both_invalid = not left.valid and not right.valid
        for arr_a, arr_b in (
            (left.mean, right.mean),
            (left.covariance, right.covariance),
        ):
            if arr_a.size == 0:
                continue
            if not np.allclose(arr_a, arr_b, atol=atol, rtol=0, equal_nan=both_invalid):
                max_diff = float("inf")
                continue
            finite = np.isfinite(arr_a) & np.isfinite(arr_b)
            if finite.any():
                max_diff = max(
                    max_diff,
                    float(np.max(np.abs(arr_a[finite] - arr_b[finite]))),
                )
    return keys_equal, windows_equal, max_diff


def compare_runs(
    a: IncrementalResult, b: IncrementalResult, *, atol: float = 1e-10
) -> dict[str, Any]:
    """Compare two results on final moments, readouts, slices, events and moments."""

    if a.slots != b.slots:
        return {
            "matches": False,
            "reason": "slot_count_mismatch",
            "max_abs_V": float("inf"),
            "max_abs_rbar": float("inf"),
            "readout_max_diff": float("inf"),
            "readout_keys_equal": False,
            "slice_max_diff": float("inf"),
            "slice_keys_equal": False,
            "events_equal": False,
            "event_count_equal": False,
            "events_max_diff": float("inf"),
            "moment_keys_equal": False,
            "moment_windows_equal": False,
            "moment_results_equal": False,
            "moment_max_diff": float("inf"),
        }
    modes_ok, dv, dr = _compare_states(a.state, b.state)
    keys_equal = set(a.readouts) == set(b.readouts)
    rmax = 0.0
    if keys_equal:
        for key in a.readouts:
            rmax = max(
                rmax,
                abs(complex(a.readouts[key]) - complex(b.readouts[key])),
            )
    else:
        rmax = float("inf")
    slice_keys_equal = set(a.slices) == set(b.slices)
    smax = 0.0
    if slice_keys_equal:
        for key in a.slices:
            sa = a.slices[key]
            sb = b.slices[key]
            if tuple(sa.modes) != tuple(sb.modes):
                smax = float("inf")
                break
            if sa.state.nmode:
                smax = max(
                    smax,
                    float(np.max(np.abs(sa.state.V - sb.state.V))),
                    float(np.max(np.abs(sa.state.rbar - sb.state.rbar))),
                )
    else:
        smax = float("inf")
    event_count_equal, events_equal = _compare_events(a.events, b.events)
    events_max_diff = 0.0 if events_equal else float("inf")
    moment_keys_equal, moment_windows_equal, moment_max_diff = _compare_moments(
        a.moment_results, b.moment_results, atol=atol
    )
    moment_results_equal = (
        moment_keys_equal and moment_max_diff <= atol
    )
    matches = (
        modes_ok
        and keys_equal
        and slice_keys_equal
        and dv <= atol
        and dr <= atol
        and rmax <= atol
        and smax <= atol
        and events_equal
        and moment_results_equal
    )
    return {
        "matches": bool(matches),
        "mode_ids_equal": modes_ok,
        "max_abs_V": dv,
        "max_abs_rbar": dr,
        "readout_keys_equal": keys_equal,
        "readout_max_diff": rmax,
        "slice_keys_equal": slice_keys_equal,
        "slice_max_diff": smax,
        "events_equal": bool(events_equal),
        "event_count_equal": bool(event_count_equal),
        "events_max_diff": events_max_diff,
        "moment_keys_equal": bool(moment_keys_equal),
        "moment_windows_equal": bool(moment_windows_equal),
        "moment_results_equal": bool(moment_results_equal),
        "moment_max_diff": moment_max_diff,
    }


def _resolve_change(
    plan: Plan,
    config: RunConfig,
    change: Change,
    *,
    slots: int,
    cache: IncrementalCache,
) -> dict[str, Any]:
    """Resolve target plan/config/policy for a change without running."""

    category = change.category
    if category == "parameter":
        if not change.instance or not change.param:
            raise IncrementalError("parameter change requires instance and param")
        network = change.new_network
        if network is None:
            network = replace_parameter(
                plan.network, change.instance, change.param, change.value
            )
        new_plan, hit = cache.compile(network)
        new_config = change.new_config or config
        return {
            "new_plan": new_plan,
            "new_config": new_config,
            "plan_cache_hit": hit,
            "policy": None,
            "direct_new": False,
        }
    if category == "delay":
        if not change.instance:
            raise IncrementalError("delay change requires instance")
        network = change.new_network
        if network is None:
            network = replace_parameter(
                plan.network, change.instance, "d", _strict_delay_value(change)
            )
        elif change.value is not None:
            _strict_delay_value(change)
        new_plan, hit = cache.compile(network)
        return {
            "new_plan": new_plan,
            "new_config": change.new_config or config,
            "plan_cache_hit": hit,
            "policy": None,
            "direct_new": True,
        }
    if category == "gain":
        patch = change.policy_patch
        if patch is None and "target" in change.meta:
            patch = {"controls": {str(change.meta["target"]): change.value}}
        if patch is None:
            raise IncrementalError("gain change requires policy_patch or target/value")
        policy = normalize_control_policy(
            patch, plan, effective_from_slot=change.effective_slot
        )
        return {
            "new_plan": plan,
            "new_config": config,
            "plan_cache_hit": False,
            "policy": policy,
            "direct_new": False,
        }
    if category == "process":
        if isinstance(change.value, RunConfig):
            new_config = change.value
        elif change.new_config is not None:
            new_config = change.new_config
        else:
            new_config = replace(config, processes=change.value)
        # Validate against the plan without executing.
        validate_config(plan, new_config)
        return {
            "new_plan": plan,
            "new_config": new_config,
            "plan_cache_hit": False,
            "policy": None,
            "direct_new": True,
        }
    if category in {"layout", "window"}:
        return {
            "new_plan": plan,
            "new_config": config,
            "plan_cache_hit": False,
            "policy": None,
            "direct_new": False,
        }
    raise IncrementalError(f"unsupported change category {category!r}")


def _full_reference_run(
    plan: Plan,
    config: RunConfig,
    change: Change,
    resolved: dict[str, Any],
    invalidation: Invalidation,
    slots: int,
) -> IncrementalResult:
    """Run the strict full path with the same segmented change semantics."""

    new_plan = resolved["new_plan"]
    new_config = resolved["new_config"]
    policy = resolved["policy"]
    category = change.category
    direct_new = bool(resolved["direct_new"]) or invalidation.full_recompute
    if category in {"layout", "window"}:
        direct_new = False

    records: list[MeasurementRecord] = []
    readouts: dict[Any, float | complex] = {}
    events: list[EventLog] = []
    slices: dict[tuple[int, str], Slice] = {}
    moments: list[MomentResult] = []
    if direct_new or category in {"layout", "window"}:
        state = runtime.initialize(new_plan, new_config)
    else:
        state = runtime.initialize(plan, config)
    start_slot = invalidation.start_slot if invalidation.start_slot is not None else 0
    metrics: dict[str, Any] = {}
    for slot in range(slots):
        active_plan = new_plan if (direct_new or slot >= start_slot) else plan
        active_config = new_config if (direct_new or slot >= start_slot) else config
        if not direct_new and slot == start_slot and category in {"parameter", "gain"}:
            if category == "gain" and policy is not None:
                state = apply_policy_to_state(state, policy)
            elif category == "parameter":
                state = _switch_identity(state, new_plan, new_config)
        step = runtime.step_slot(active_plan, state)
        state = step.state
        for record in step.records:
            records.append(record)
            readouts[record.key] = record.value
        for event in step.events:
            events.append(event)
        for item in step.slices:
            slices[(item.slot, item.stage)] = item
        moments.extend(step.moment_results)
        metrics = dict(step.metrics)
    return IncrementalResult(
        mode="full_reference",
        fallback_reason=None,
        change=change,
        invalidation=invalidation,
        checkpoint_used=None,
        recomputed_from_slot=0,
        reused_slots=0,
        slots=slots,
        plan=new_plan,
        config=new_config,
        state=state,
        records=tuple(records),
        readouts=readouts,
        slices=slices,
        events=tuple(events),
        moment_results=tuple(moments),
        metrics=metrics or _metrics_of(state),
        cache_hits=(),
        cache_misses=(),
        replayed_slots=0,
        recomputed_slots=slots,
    )


class IncrementalRunner:
    """Base timeline plus incremental changes with strict full fallback.

    ``checkpoint_slots=None`` stores only the cold-start slot 0 snapshot so
    large runs avoid copying every growing ``RunState``; pass explicit slots
    for denser prefix reuse.
    """

    def __init__(
        self,
        plan: Plan,
        config: RunConfig,
        *,
        slots: int,
        cache: IncrementalCache | None = None,
        checkpoint_slots: Iterable[int] | None = None,
        enabled: bool = True,
        snapshot_budget_bytes: int | None = None,
        snapshot_policy: str = "latest",
    ) -> None:
        if not isinstance(plan, Plan):
            raise IncrementalError("plan must be a compiled Plan")
        if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
            raise IncrementalError("slots must be a positive integer")
        self.plan = plan
        self.config = config
        self.slots = int(slots)
        self.cache = cache if cache is not None else IncrementalCache()
        self.enabled = bool(enabled)
        self.cache.remember(plan)
        self._key = dependency_key(plan, config, slots=slots)
        self._snapshot_namespace = _snapshot_namespace(self._key)
        resolved_checkpoints = _resolve_checkpoint_slots(self.slots, checkpoint_slots)
        timeline = _run_timeline(
            plan,
            config,
            slots,
            checkpoint_slots=resolved_checkpoints,
            cache=self.cache,
            snapshot_namespace=self._snapshot_namespace,
            snapshot_budget_bytes=snapshot_budget_bytes,
            snapshot_policy=snapshot_policy,
        )
        self._timeline = timeline
        self._checkpoint_slots = resolved_checkpoints
        self._snapshot_report = dict(timeline.snapshot_report)

    @property
    def checkpoints(self) -> tuple[int, ...]:
        return self._checkpoint_slots

    def snapshot_report(self) -> dict[str, Any]:
        """Report which requested snapshots were retained under the budget."""

        return dict(self._snapshot_report)

    @property
    def base_result(self) -> IncrementalResult:
        tl = self._timeline
        return IncrementalResult(
            mode="base",
            fallback_reason=None,
            change=None,
            invalidation=None,
            checkpoint_used=None,
            recomputed_from_slot=0,
            reused_slots=0,
            slots=tl.slots,
            plan=tl.plan,
            config=tl.config,
            state=tl.state.copy(),
            records=tl.records,
            readouts=dict(tl.readouts),
            slices=dict(tl.slices),
            events=tl.events,
            moment_results=tl.moment_results,
            metrics=dict(tl.metrics),
            cache_hits=(),
            cache_misses=(),
            replayed_slots=0,
            recomputed_slots=tl.slots,
        )

    def full_reference(self, change: Change) -> IncrementalResult:
        """Run the strict full path with the same change semantics."""

        if not isinstance(change, Change):
            raise IncrementalError("change must be a Change")
        if change.category == "window":
            raise _window_unsupported()
        resolved = _resolve_change(
            self.plan, self.config, change, slots=self.slots, cache=self.cache
        )
        invalidation = compute_invalidation(
            self.plan,
            change,
            slots=self.slots,
            new_plan=resolved["new_plan"],
        )
        result = _full_reference_run(
            self.plan,
            self.config,
            change,
            resolved,
            invalidation,
            self.slots,
        )
        result.verification = None
        return result

    def _cached_result(
        self,
        change: Change,
        invalidation: Invalidation,
        *,
        mode: str = "cached",
        cache_hits: Sequence[str] | None = None,
    ) -> IncrementalResult:
        base = self.base_result
        return IncrementalResult(
            mode=mode,
            fallback_reason=None,
            change=change,
            invalidation=invalidation,
            checkpoint_used=None,
            recomputed_from_slot=None,
            reused_slots=self.slots,
            slots=self.slots,
            plan=base.plan,
            config=base.config,
            state=base.state.copy(),
            records=base.records,
            readouts=dict(base.readouts),
            slices=dict(base.slices),
            events=base.events,
            moment_results=base.moment_results,
            metrics=dict(base.metrics),
            cache_hits=tuple(cache_hits if cache_hits is not None else invalidation.cache_layers),
            cache_misses=(),
            replayed_slots=0,
            recomputed_slots=0,
        )

    def _full_result(
        self,
        change: Change,
        resolved: dict[str, Any],
        invalidation: Invalidation,
        *,
        mode: str,
        reason: str,
        cache_hits: Sequence[str] = (),
        cache_misses: Sequence[str] = (),
    ) -> IncrementalResult:
        result = _full_reference_run(
            self.plan,
            self.config,
            change,
            resolved,
            invalidation,
            self.slots,
        )
        result.mode = mode
        result.fallback_reason = reason
        result.checkpoint_used = None
        result.recomputed_from_slot = 0
        result.reused_slots = 0
        result.replayed_slots = 0
        result.recomputed_slots = self.slots
        result.cache_hits = tuple(cache_hits)
        result.cache_misses = tuple(cache_misses)
        return result

    def apply(
        self,
        change: Change,
        *,
        enabled: bool | None = None,
        verify: bool = False,
    ) -> IncrementalResult:
        """Apply ``change`` incrementally, falling back to strict full runs."""

        if not isinstance(change, Change):
            raise IncrementalError("change must be a Change")
        active_enabled = self.enabled if enabled is None else bool(enabled)
        invalidation = compute_invalidation(self.plan, change, slots=self.slots)
        if not active_enabled:
            resolved = _resolve_change(
                self.plan, self.config, change, slots=self.slots, cache=self.cache
            )
            new_plan = resolved["new_plan"]
            invalidation = compute_invalidation(
                self.plan, change, slots=self.slots, new_plan=new_plan
            )
            cache_hits, cache_misses = self._plan_cache_stats(resolved)
            result = self._full_result(
                change,
                resolved,
                invalidation,
                mode="full",
                reason="incremental_disabled",
                cache_hits=cache_hits,
                cache_misses=cache_misses,
            )
            if verify:
                reference = _full_reference_run(
                    self.plan,
                    self.config,
                    change,
                    resolved,
                    invalidation,
                    self.slots,
                )
                result.verification = compare_runs(result, reference)
            return result
        if change.category == "window":
            raise _window_unsupported()
        if change.category == "layout":
            result = self._cached_result(change, invalidation)
            if verify:
                result.verification = compare_runs(result, self.full_reference(change))
            return result

        resolved = _resolve_change(
            self.plan, self.config, change, slots=self.slots, cache=self.cache
        )
        new_plan = resolved["new_plan"]
        new_config = resolved["new_config"]
        # Recompute invalidation now that a new plan is known (topology check).
        invalidation = compute_invalidation(
            self.plan, change, slots=self.slots, new_plan=new_plan
        )
        cache_hits, cache_misses = self._plan_cache_stats(resolved)
        if invalidation.full_recompute:
            result = self._full_result(
                change,
                resolved,
                invalidation,
                mode="full_fallback",
                reason=invalidation.reason,
                cache_hits=cache_hits,
                cache_misses=cache_misses,
            )
            if verify:
                result.verification = compare_runs(result, self.full_reference(change))
            return result
        start_slot = invalidation.start_slot if invalidation.start_slot is not None else 0
        if start_slot >= self.slots:
            result = self._cached_result(
                change,
                invalidation,
                mode="cached",
                cache_hits=tuple(cache_hits),
            )
            if verify:
                result.verification = compare_runs(result, self.full_reference(change))
            return result
        # Find the latest valid checkpoint at or before the invalidation point.
        valid_snapshots = sorted(
            s for s in self._checkpoint_slots if s <= start_slot
        )
        checkpoint_slot = valid_snapshots[-1] if valid_snapshots else None
        state: RunState | None = None
        if checkpoint_slot is not None:
            snapshot = self.cache.get_snapshot(
                (self._snapshot_namespace, checkpoint_slot)
            )
            if snapshot is not None:
                expected_config = config_fingerprint(self.plan, self.config)
                if (
                    snapshot.plan_version == self.plan.version
                    and snapshot.config_version == expected_config
                ):
                    state = snapshot
                else:
                    self.cache.snapshot_misses += 1
        if state is None:
            result = self._full_result(
                change,
                resolved,
                invalidation,
                mode="full_fallback",
                reason="no_valid_checkpoint",
                cache_hits=cache_hits,
                cache_misses=cache_misses,
            )
            if verify:
                result.verification = compare_runs(result, self.full_reference(change))
            return result
        assert checkpoint_slot is not None
        cache_hits.append("checkpoints")
        # Replay the unaffected old prefix from the checkpoint to start_slot.
        cursor = checkpoint_slot
        while cursor < start_slot:
            step = runtime.step_slot(self.plan, state)
            state = step.state
            cursor += 1
        # Apply the change at the invalidation boundary.
        if change.category == "gain":
            state = apply_policy_to_state(state, resolved["policy"])
        elif change.category == "parameter":
            state = _switch_identity(state, new_plan, new_config)
        # Recompute suffix slots >= start_slot.
        suffix_records: list[MeasurementRecord] = []
        suffix_events: list[EventLog] = []
        suffix_slices: dict[tuple[int, str], Slice] = {}
        suffix_moments: list[MomentResult] = []
        suffix_readouts: dict[Any, float | complex] = {}
        metrics: dict[str, Any] = {}
        active_config = new_config
        for _slot in range(start_slot, self.slots):
            step = runtime.step_slot(new_plan, state)
            state = step.state
            suffix_records.extend(step.records)
            suffix_events.extend(step.events)
            suffix_moments.extend(step.moment_results)
            for record in step.records:
                suffix_readouts[record.key] = record.value
            for item in step.slices:
                suffix_slices[(item.slot, item.stage)] = item
            metrics = dict(step.metrics)
        # Compose unchanged prefix (cached) with recomputed suffix.
        tl = self._timeline
        prefix_records = [
            record
            for slot in range(0, start_slot)
            for record in tl.records_by_slot.get(slot, [])
        ]
        prefix_events = [
            event for slot in range(0, start_slot) for event in tl.events_by_slot.get(slot, [])
        ]
        prefix_moments = [
            item for slot in range(0, start_slot) for item in tl.moments_by_slot.get(slot, [])
        ]
        prefix_slices = {key: value for key, value in tl.slices.items() if key[0] < start_slot}
        prefix_readouts = {
            record.key: record.value
            for record in prefix_records
        }
        readouts = dict(prefix_readouts)
        readouts.update(suffix_readouts)
        # Attribute unchanged dependency layers as cache hits.
        new_key = dependency_key(new_plan, active_config, slots=self.slots)
        layer_map = {
            "design": "design_physics",
            "model": "model",
            "precision": "precision",
            "clock": "clock",
            "inputs": "inputs",
            "random": "random",
            "history": "history",
            "budget_bytes": "budget_bytes",
            "observation": "observables",
            "time_range": "time_range",
        }
        for field_name, layer_name in layer_map.items():
            if new_key[field_name] == self._key[field_name] and layer_name not in cache_hits:
                cache_hits.append(layer_name)
        if new_plan.version != self.plan.version:
            cache_misses.append("design_physics")
        result = IncrementalResult(
            mode="incremental",
            fallback_reason=None,
            change=change,
            invalidation=invalidation,
            checkpoint_used=checkpoint_slot,
            recomputed_from_slot=checkpoint_slot,
            reused_slots=checkpoint_slot,
            slots=self.slots,
            plan=new_plan,
            config=active_config,
            state=state,
            records=tuple(prefix_records) + tuple(suffix_records),
            readouts=readouts,
            slices={**prefix_slices, **suffix_slices},
            events=tuple(prefix_events) + tuple(suffix_events),
            moment_results=tuple(prefix_moments) + tuple(suffix_moments),
            metrics=metrics or _metrics_of(state),
            cache_hits=tuple(cache_hits),
            cache_misses=tuple(cache_misses),
            replayed_slots=start_slot - checkpoint_slot,
            recomputed_slots=self.slots - start_slot,
        )
        if verify:
            full = self.full_reference(change)
            result.verification = compare_runs(result, full)
        return result

    def _plan_cache_stats(
        self, resolved: Mapping[str, Any]
    ) -> tuple[list[str], list[str]]:
        cache_hits: list[str] = []
        cache_misses: list[str] = []
        if bool(resolved["plan_cache_hit"]):
            cache_hits.append("plan_cache")
        elif resolved["new_plan"].version != self.plan.version:
            cache_misses.append("plan_cache")
        return cache_hits, cache_misses


@dataclass
class IncrementalStreamResult:
    """Summary of a batched incremental timeline run.

    Records, events and moment results are delivered exactly once through the
    caller's batch callback and are not retained here, so the result stays
    bounded by the state, retained snapshots and small counters.
    """

    mode: str
    slots: int
    state: RunState
    metrics: dict[str, Any]
    snapshots: dict[int, RunState]
    snapshot_report: dict[str, Any]
    accounting: dict[str, Any]
    budget_preflight: dict[str, Any]


def run_incremental_stream(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    on_batch: Callable[[dict[str, Any]], None],
    batch_size: int = 1,
    checkpoint_slots: Iterable[int] | None = None,
    snapshot_budget_bytes: int | None = None,
    snapshot_policy: str = "latest",
    queries: Sequence[Any] | None = None,
    cache: IncrementalCache | None = None,
) -> IncrementalStreamResult:
    """Run a base timeline with batched record/event/moment consumption.

    Every executed slot's records, events and moment results are delivered
    exactly once in batches of ``batch_size`` slots.  The full return mode
    (``IncrementalRunner``) is unchanged; this path omits the retained
    timeline/result archives and keeps checkpoints within the snapshot budget.
    The budget is enforced before ``runtime.initialize`` allocates state.
    """

    if not isinstance(plan, Plan):
        raise IncrementalError("plan must be a compiled Plan")
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
        raise IncrementalError("slots must be a positive integer")
    if not callable(on_batch):
        raise IncrementalError("on_batch must be callable")
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise IncrementalError("batch_size must be a positive integer")
    if snapshot_budget_bytes is not None and (
        isinstance(snapshot_budget_bytes, bool)
        or not isinstance(snapshot_budget_bytes, int)
        or snapshot_budget_bytes < 0
    ):
        raise IncrementalError("snapshot_budget_bytes must be a non-negative integer")
    if snapshot_policy not in {"latest", "earliest"}:
        raise IncrementalError("snapshot_policy must be 'latest' or 'earliest'")
    validate_config(plan, config)
    resolved_checkpoints = _resolve_checkpoint_slots(slots, checkpoint_slots)
    wanted = set(resolved_checkpoints)
    preflight = estimate_incremental_memory(
        plan,
        config,
        slots=slots,
        checkpoint_slots=resolved_checkpoints,
        snapshot_budget_bytes=snapshot_budget_bytes,
        snapshot_policy=snapshot_policy,
        retain_timeline=False,
        retain_result=False,
        queries=queries,
    )
    enforce_incremental_budget(preflight, config.budget_bytes)
    if queries:
        from cvsim.tdm.moments import initialize_moments

        state = initialize_moments(plan, config, queries)
    else:
        state = runtime.initialize(plan, config)
    snapshots: dict[int, RunState] = {}
    snapshot_sizes: dict[int, int] = {}
    snapshots_evicted: set[int] = set()
    snapshot_bytes_retained = 0

    namespace = (
        _snapshot_namespace(dependency_key(plan, config, slots=slots))
        if cache is not None
        else None
    )

    def retain_snapshot(slot: int) -> None:
        nonlocal snapshot_bytes_retained
        if slot not in wanted:
            return
        footprint = estimate_state_footprint(state)["state_bytes"]
        if snapshot_budget_bytes is not None:
            if footprint > snapshot_budget_bytes:
                raise BudgetError(
                    f"incremental snapshot at slot {slot} needs {footprint} bytes > "
                    f"snapshot budget {snapshot_budget_bytes} bytes"
                )
            if snapshot_policy == "earliest":
                if snapshot_bytes_retained + footprint > snapshot_budget_bytes:
                    snapshots_evicted.add(slot)
                    return
            else:
                while (
                    snapshots
                    and snapshot_bytes_retained + footprint > snapshot_budget_bytes
                ):
                    victim = min(snapshots)
                    snapshot_bytes_retained -= snapshot_sizes.pop(victim)
                    snapshots.pop(victim)
                    snapshots_evicted.add(victim)
                    if cache is not None and namespace is not None:
                        cache.snapshots.pop((namespace, victim), None)
        snapshots[slot] = state.copy()
        snapshot_sizes[slot] = int(footprint)
        snapshot_bytes_retained += int(footprint)
        if cache is not None and namespace is not None:
            cache.remember_snapshot((namespace, slot), state)

    batch_records: list[MeasurementRecord] = []
    batch_events: list[EventLog] = []
    batch_moments: list[MomentResult] = []
    batch_start = 0
    records_delivered = 0
    events_delivered = 0
    moments_delivered = 0
    batches = 0
    metrics: dict[str, Any] = {}

    def flush(end_slot: int) -> None:
        nonlocal batch_start, records_delivered, events_delivered
        nonlocal moments_delivered, batches
        if end_slot <= batch_start:
            return
        payload = {
            "start_slot": batch_start,
            "end_slot": end_slot,
            "records": tuple(batch_records),
            "events": tuple(batch_events),
            "moment_results": tuple(batch_moments),
            "metrics": dict(metrics),
        }
        on_batch(payload)
        records_delivered += len(batch_records)
        events_delivered += len(batch_events)
        moments_delivered += len(batch_moments)
        batches += 1
        batch_records.clear()
        batch_events.clear()
        batch_moments.clear()
        batch_start = end_slot

    for slot in range(slots):
        retain_snapshot(slot)
        step = runtime.step_slot(plan, state)
        state = step.state
        batch_records.extend(step.records)
        batch_events.extend(step.events)
        batch_moments.extend(step.moment_results)
        metrics = dict(step.metrics)
        if (slot + 1) % batch_size == 0:
            flush(slot + 1)
    retain_snapshot(slots)
    flush(slots)
    snapshot_report = {
        "requested_slots": sorted(resolved_checkpoints),
        "retained_slots": sorted(snapshots),
        "evicted_slots": sorted(snapshots_evicted),
        "retained_bytes": int(snapshot_bytes_retained),
        "snapshot_budget_bytes": snapshot_budget_bytes,
        "snapshot_policy": snapshot_policy,
    }
    accounting = {
        "slots": slots,
        "batch_size": batch_size,
        "batches": batches,
        "records_delivered": records_delivered,
        "events_delivered": events_delivered,
        "moment_results_delivered": moments_delivered,
        "records_retained": 0,
        "events_retained": 0,
        "moment_results_retained": 0,
    }
    return IncrementalStreamResult(
        mode="stream",
        slots=slots,
        state=state,
        metrics=metrics,
        snapshots=snapshots,
        snapshot_report=snapshot_report,
        accounting=accounting,
        budget_preflight=preflight,
    )
