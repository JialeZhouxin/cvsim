"""Network validation, causal ordering and immutable execution plan."""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from cvsim.tdm.errors import (
    AmbiguousReadoutError,
    CausalCycleError,
    NetworkError,
)
from cvsim.tdm.network import (
    CONTROL_PARAMS,
    MEASUREMENT_KINDS,
    OPTICAL_GATE_KINDS,
    SOURCE_KINDS,
    TERMINAL_KINDS,
    Connection,
    EventKey,
    InputState,
    Instance,
    Network,
    ReadoutRef,
    input_from_instance,
    network_fingerprint,
    validate_network,
    validate_readout_ref,
)


@dataclass(frozen=True)
class PortInput:
    """Compiled source of one input port.

    Attributes:
        port: Input port name on the target instance, in binding order.
        source_instance: Instance id driving the input.
        source_port: Output port name of the source.
        delayed: ``True`` when the source is a delay instance, so the input is
            consumed from the delay queue rather than a same-slot named output.
    """

    port: str
    source_instance: str
    source_port: str
    delayed: bool = False


@dataclass(frozen=True)
class PlannedEvent:
    """One instance's operation inside every slot.

    Attributes:
        instance: Device instance id.
        kind: Device kind token.
        params: Read-only snapshot of declared parameters (may hold
            :class:`ReadoutRef` entries resolved per slot).
        inputs: Input bindings in runtime port order (beamsplitter is always
            ``in0``, ``in1``).
        output_ports: Output port names in binding order.
        primary_port: First output port, or ``"in"`` for terminal devices.
        index: Position in the per-slot topological event order.
        rank: Scheduling rank (source, optical gate, measurement/terminal,
            delay).
    """

    instance: str
    kind: str
    params: Mapping[str, Any]
    inputs: tuple[PortInput, ...]
    output_ports: tuple[str, ...]
    primary_port: str
    index: int
    rank: int

    @property
    def outputs(self) -> tuple[str, ...]:
        """Alias for :attr:`output_ports`.

        Returns:
            Output port names in binding order.
        """

        return self.output_ports


@dataclass(frozen=True)
class CompiledReadout:
    """Resolved feed-forward binding.

    Attributes:
        target_instance: Instance id whose parameter is controlled.
        target_param: Controllable parameter name (``theta``, ``phi``, ``alpha``).
        source_instance: Measurement instance supplying the readout.
        source_port: Classical output port of the measurement.
        source_kind: Measurement kind (``homodyne`` or ``heterodyne``) used in
            the source :class:`EventKey`.
        gain: Finite real multiplier: ``value = gain * readout + offset``.
        offset: Finite real offset.
        visible_after: Controller visibility latency in slots.
        control_delay: Additional instruction latency in slots.
        initial: Finite initial value used before the source slot exists.
    """

    target_instance: str
    target_param: str
    source_instance: str
    source_port: str
    source_kind: str
    gain: float
    offset: float
    visible_after: int
    control_delay: int
    initial: float | None = None

    @property
    def total_delay(self) -> int:
        """Controller latency in slots.

        Returns:
            ``visible_after + control_delay``.
        """

        return self.visible_after + self.control_delay

    def source_slot(self, target_slot: int) -> int:
        """Return the source slot for an absolute target slot.

        Args:
            target_slot: Absolute slot in which the controlled parameter is used.

        Returns:
            ``target_slot - total_delay``; negative values select the cold-start
            ``initial`` value.
        """

        return target_slot - self.total_delay


@dataclass(frozen=True)
class Plan:
    """Immutable compiled plan; shared by finite-expansion and step runtime.

    Events are in the per-slot topological order returned by
    :func:`check_causality`; slots are absolute integers. Private indexes make
    :meth:`event` and feed-forward lookup O(1).

    Attributes:
        network: Original validated network declaration.
        events: Per-slot execution order of :class:`PlannedEvent` entries.
        delays: Read-only mapping delay instance id → positive integer slots.
        sources: Source instance ids sorted by id.
        feedforward: Compiled cross-slot/zero-delay readout bindings.
        version: Network fingerprint identifying the plan.
        source_defaults: Read-only mapping source id → default input state.
    """

    network: Network
    events: tuple[PlannedEvent, ...]
    delays: Mapping[str, int]
    sources: tuple[str, ...]
    feedforward: tuple[CompiledReadout, ...]
    version: str
    source_defaults: Mapping[str, InputState] = field(default_factory=dict)
    _events_by_instance: Mapping[str, PlannedEvent] = field(
        init=False, repr=False, compare=False
    )
    _feedforward_by_target: Mapping[tuple[str, str], CompiledReadout] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        event_index: dict[str, PlannedEvent] = {}
        for event in self.events:
            # Preserve the first match, like the previous linear scan.
            event_index.setdefault(event.instance, event)
        object.__setattr__(
            self, "_events_by_instance", MappingProxyType(event_index)
        )
        object.__setattr__(
            self,
            "_feedforward_by_target",
            MappingProxyType(
                {
                    (item.target_instance, item.target_param): item
                    for item in self.feedforward
                }
            ),
        )

    def event(self, instance: str) -> PlannedEvent:
        """Return the planned event for an instance id.

        Args:
            instance: Device instance id.

        Returns:
            The matching :class:`PlannedEvent` (O(1) lookup).

        Raises:
            KeyError: if no event has this instance id.
        """

        try:
            return self._events_by_instance[instance]
        except KeyError:
            raise KeyError(instance) from None

    @property
    def order(self) -> tuple[str, ...]:
        """Instance ids in per-slot topological event order.

        Returns:
            Tuple of instance ids matching :attr:`events`.
        """

        return tuple(event.instance for event in self.events)

    def event_key(self, slot: int, instance: str, port: str | None = None) -> EventKey:
        """Build an event key for an instance at an absolute slot.

        Args:
            slot: Absolute integer slot.
            instance: Device instance id.
            port: Optional port name; defaults to the event's primary port.

        Returns:
            :class:`EventKey` with the event kind as ``op``.

        Raises:
            KeyError: if ``instance`` is unknown.
        """

        event = self.event(instance)
        return EventKey(instance, port or event.primary_port, slot, event.kind)

    def readout_key(self, slot: int, instance: str, port: str = "out") -> EventKey:
        """Build the key of a measurement record emitted at a slot.

        Args:
            slot: Absolute integer slot.
            instance: Measurement instance id.
            port: Classical output port name (default ``"out"``).

        Returns:
            :class:`EventKey` ``(instance, port, slot, kind)``.

        Raises:
            KeyError: if ``instance`` is unknown or is not a measurement.
        """

        event = self.event(instance)
        if event.kind not in MEASUREMENT_KINDS:
            raise KeyError(f"{instance} is not a measurement")
        return EventKey(instance, port, slot, event.kind)

    @property
    def pre_measure_pos(self) -> int:
        """Event index of the ``pre_measure`` observation cut.

        Returns the index of the first measurement/terminal event in
        :attr:`events`, or ``len(self.events)`` when there is none. This is a
        position in the topological event order, not "after every optical
        gate": when zero-total-delay feed-forward orders a controlling
        measurement before an optical gate, the ``pre_measure`` cut is taken
        before that gate and excludes its outputs. The gate is covered by the
        ``post_measure``/``slot_end`` slices instead.

        Returns:
            Index of the first measurement/terminal event, or ``len(events)``.
        """
        for i, event in enumerate(self.events):
            if event.kind in MEASUREMENT_KINDS | TERMINAL_KINDS:
                return i
        return len(self.events)

    @property
    def post_measure_pos(self) -> int:
        """Event index just after the ``post_measure`` observation cut.

        Returns one past the index of the last measurement/terminal event in
        :attr:`events`, or ``len(self.events)`` when there is none. Both
        execution paths capture ``post_measure`` immediately after executing
        the event at ``post_measure_pos - 1``. Optical gates ordered after a
        zero-delay feed-forward measurement are included by this cut.

        Returns:
            One past the last measurement/terminal event, or ``len(events)``.
        """
        last = -1
        for i, event in enumerate(self.events):
            if event.kind in MEASUREMENT_KINDS | TERMINAL_KINDS:
                last = i
        return len(self.events) if last < 0 else last + 1


def _rank(kind: str) -> int:
    if kind in SOURCE_KINDS:
        return 0
    if kind in OPTICAL_GATE_KINDS:
        return 1
    if kind in MEASUREMENT_KINDS | TERMINAL_KINDS:
        return 2
    if kind == "delay":
        return 3
    return 1


def _resolve_port(network: Network, ref: ReadoutRef, target: Instance, param: str) -> str:
    source = next((inst for inst in network.instances if inst.id == ref.instance), None)
    if source is None:
        raise NetworkError(
            f"{target.id}.{param}: readout source {ref.instance!r} is not declared",
            instance=target.id,
            port=param,
            reason="missing_readout_source",
        )
    if ref.port is None or ref.port == "":
        candidates = [
            port for port in source.ports if port.direction == "out" and port.signal == "classical"
        ]
        if len(candidates) > 1:
            raise AmbiguousReadoutError(
                f"{target.id}.{param}: readout source {ref.instance!r} has multiple "
                "classical outputs; name the port explicitly",
                instance=target.id,
                port=param,
                reason="ambiguous_readout",
            )
        if not candidates:
            raise NetworkError(
                f"{target.id}.{param}: readout source {ref.instance!r} has no classical output",
                instance=target.id,
                port=param,
                reason="missing_readout_port",
            )
        return candidates[0].name
    port = next((p for p in source.ports if p.name == ref.port), None)
    if port is None or port.direction != "out" or port.signal != "classical":
        raise NetworkError(
            f"{target.id}.{param}: {ref.instance}.{ref.port} is not a classical output",
            instance=target.id,
            port=param,
            reason="invalid_readout_port",
        )
    return port.name


def _collect_feedforward(network: Network) -> tuple[CompiledReadout, ...]:
    by_id = {inst.id: inst for inst in network.instances}
    out: list[CompiledReadout] = []
    for inst in sorted(network.instances, key=lambda item: item.id):
        for param in sorted(CONTROL_PARAMS.get(inst.kind, ())):
            value = inst.params.get(param)
            if not isinstance(value, ReadoutRef):
                continue
            validate_readout_ref(value, target=inst, param=param)
            if value.total_delay > 0 and value.initial is None:
                raise NetworkError(
                    f"{inst.id}.{param}: cross-slot readout requires an explicit initial value",
                    instance=inst.id,
                    port=param,
                    reason="missing_readout_initial",
                )
            source_port = _resolve_port(network, value, inst, param)
            source = by_id[value.instance]
            if source.kind not in MEASUREMENT_KINDS:
                raise NetworkError(
                    f"{inst.id}.{param}: readout source {source.id!r} "
                    f"({source.kind}) is not a measurement",
                    instance=inst.id,
                    port=param,
                    reason="readout_source_not_measurement",
                )
            out.append(
                CompiledReadout(
                    target_instance=inst.id,
                    target_param=param,
                    source_instance=source.id,
                    source_port=source_port,
                    source_kind=source.kind,
                    gain=float(value.gain),
                    offset=float(value.offset),
                    visible_after=int(value.visible_after),
                    control_delay=int(value.control_delay),
                    initial=None if value.initial is None else float(value.initial),
                )
            )
    return tuple(out)


def _direct_dependencies(inst: Instance) -> list[tuple[str, str]]:
    """Return ``(input_port, output_port)`` pairs that react in the same slot.

    A connection into an input that appears in a returned pair adds an
    instantaneous dependency edge. Delay lines and terminals declare no direct
    optical path; source instances have no inputs.
    """

    kind = inst.kind
    inputs = [p.name for p in inst.ports if p.direction == "in"]
    outputs = [p.name for p in inst.ports if p.direction == "out"]
    if kind in SOURCE_KINDS:
        return []
    if kind == "beamsplitter":
        return [(i, o) for i in ("in0", "in1") for o in ("out0", "out1")]
    if kind in {"phase", "displace", "loss"}:
        return [("in", "out")]
    if kind in MEASUREMENT_KINDS:
        return [("in", "out")]
    if kind in {"keep", "discard", "delay"}:
        return []
    if kind == "filter":
        return list(inst.direct_dependencies)
    pairs = list(inst.direct_dependencies)
    if not pairs:
        pairs = [(i, o) for i in inputs for o in outputs]
    return pairs


Edge = tuple[str, str, str, str]


def _find_cycle(
    nodes: list[str], adjacency: dict[str, list[tuple[str, str, Edge]]]
) -> tuple[list[str], list[str], list[Edge]]:
    color: dict[str, int] = dict.fromkeys(nodes, 0)
    stack: list[tuple[str, str]] = []
    edge_stack: list[tuple[str, Edge]] = []

    def visit(node: str) -> tuple[list[str], list[str], list[Edge]] | None:
        color[node] = 1
        for dst, label, edge in adjacency.get(node, []):
            if color.get(dst, 0) == 0:
                stack.append((node, dst))
                edge_stack.append((label, edge))
                found = visit(dst)
                if found is not None:
                    return found
                stack.pop()
                edge_stack.pop()
            elif color.get(dst, 0) == 1:
                if not stack:
                    return [node, dst], [label], [edge]
                start = next(
                    (i for i, (src, _) in enumerate(stack) if src == dst),
                    None,
                )
                if start is None:
                    if dst == node:
                        return [node, dst], [label], [edge]
                    raise AssertionError(f"cycle reconstruction failed: {node} -> {dst}")
                path = [stack[start][0]] + [end for _, end in stack[start:]] + [dst]
                labels = [item[0] for item in edge_stack[start:]] + [label]
                edges = [item[1] for item in edge_stack[start:]] + [edge]
                return path, labels, edges
        color[node] = 2
        return None

    for node in nodes:
        if color[node] == 0:
            found = visit(node)
            if found is not None:
                return found
    return [], [], []


def check_causality(network: Network) -> tuple[str, ...]:
    """Validate declaration and return the stable per-slot topological order.

    Builds instantaneous edges from connections into non-delay targets whose
    input has a direct path to an output (delay sources never add a
    same-slot edge), plus edges from zero-total-delay readout bindings. A
    strictly positive delay breaks a cycle. Ties are broken by scheduling rank
    and instance id for deterministic plans.

    Args:
        network: Declarative port network (declaration-only devices allowed).

    Returns:
        Tuple of instance ids in stable topological order.

    Raises:
        NetworkError: if structural validation fails.
        CausalCycleError: if the instantaneous dependency graph has a cycle;
            the message includes the instance path and edge labels.
    """

    validate_network(network, executable=False)
    by_id = {inst.id: inst for inst in network.instances}
    adjacency: dict[str, list[tuple[str, str, Edge]]] = {
        inst.id: [] for inst in network.instances
    }
    indegree: dict[str, int] = {inst.id: 0 for inst in network.instances}

    def add_edge(
        src: str, dst: str, label: str, source_port: str, target_port: str
    ) -> None:
        adjacency[src].append((dst, label, (src, source_port, dst, target_port)))
        indegree[dst] += 1

    for conn in network.connections:
        src_id, src_port = conn.source
        dst_id, dst_port = conn.target
        src_inst = by_id[src_id]
        dst_inst = by_id[dst_id]
        label = f"{src_id}.{src_port} -> {dst_id}.{dst_port}"
        if src_inst.kind == "delay":
            # Strict integer delay breaks the instantaneous dependency.
            continue
        if dst_inst.kind == "delay":
            add_edge(src_id, dst_id, label, src_port, dst_port)
            continue
        direct = _direct_dependencies(dst_inst)
        outputs = {p.name for p in dst_inst.ports if p.direction == "out"}
        direct_inputs = {inp for inp, out in direct if out in outputs}
        if dst_port in direct_inputs or not outputs:
            add_edge(src_id, dst_id, label, src_port, dst_port)

    for ref in _collect_feedforward(network):
        if ref.total_delay == 0:
            add_edge(
                ref.source_instance,
                ref.target_instance,
                f"{ref.source_instance}.{ref.source_port} -> "
                f"{ref.target_instance}.{ref.target_param}",
                ref.source_port,
                ref.target_param,
            )

    ready: list[tuple[int, str]] = []
    for inst in network.instances:
        if indegree[inst.id] == 0:
            heapq.heappush(ready, (_rank(inst.kind), inst.id))
    order: list[str] = []
    while ready:
        _, node = heapq.heappop(ready)
        order.append(node)
        for dst, _label, _edge in adjacency[node]:
            indegree[dst] -= 1
            if indegree[dst] == 0:
                heapq.heappush(ready, (_rank(by_id[dst].kind), dst))
    if len(order) != len(network.instances):
        path, labels, edges = _find_cycle(sorted(by_id), adjacency)
        detail = "; ".join(labels)
        raise CausalCycleError(
            "instantaneous causal cycle: "
            + " -> ".join(path)
            + (f" [{detail}]" if detail else ""),
            path=path,
            edges=edges,
            labels=labels,
        )
    return tuple(order)


def _event_port_names(inst: Instance) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return input and output port names in runtime binding order."""

    input_ports = tuple(p.name for p in inst.ports if p.direction == "in")
    output_ports = tuple(p.name for p in inst.ports if p.direction == "out")
    if inst.kind == "beamsplitter":
        # Runtime binds gate positions to in0/in1 and out0/out1 by position.
        # Validation only compares the port set, so a hand-built declaration
        # may be reordered; canonicalize the names used for routing here.
        return ("in0", "in1"), ("out0", "out1")
    return input_ports, output_ports


def _build_events(network: Network, order: tuple[str, ...]) -> tuple[PlannedEvent, ...]:
    by_id = {inst.id: inst for inst in network.instances}
    incoming: dict[tuple[str, str], Connection] = {}
    for conn in network.connections:
        incoming[conn.target] = conn
    events: list[PlannedEvent] = []
    for index, instance_id in enumerate(order):
        inst = by_id[instance_id]
        input_ports, output_ports = _event_port_names(inst)
        inputs = tuple(
            PortInput(
                port=port_name,
                source_instance=incoming[(inst.id, port_name)].source[0],
                source_port=incoming[(inst.id, port_name)].source[1],
                delayed=by_id[incoming[(inst.id, port_name)].source[0]].kind == "delay",
            )
            for port_name in input_ports
        )
        events.append(
            PlannedEvent(
                instance=inst.id,
                kind=inst.kind,
                params=MappingProxyType(dict(inst.params)),
                inputs=inputs,
                output_ports=output_ports,
                primary_port=output_ports[0] if output_ports else "in",
                index=index,
                rank=_rank(inst.kind),
            )
        )
    return tuple(events)


def compile_network(network: Network) -> Plan:
    """Validate and compile one network into a reusable Plan.

    Observation cuts are topological event positions: ``pre_measure`` lies
    before the first measurement/terminal event and ``post_measure`` after the
    last. A zero-total-delay readout edge may order an optical gate after its
    controlling measurement; that gate belongs to ``post_measure`` and
    ``slot_end`` rather than ``pre_measure``. Both execution paths use these
    same positions.

    Args:
        network: Port network declaration to validate and compile.

    Returns:
        An immutable :class:`Plan` with read-only parameter/delay/source
        mappings, prebuilt lookup indexes and a stable content fingerprint.

    Raises:
        UnsupportedDeviceError: if the network uses a device P1 cannot execute.
        CausalCycleError: if there is an instantaneous cycle.
        NetworkError: for invalid declarations, ports, connections, parameter
            domains, or readout bindings (including
            ``missing_readout_initial``).
        AmbiguousReadoutError: if a readout omits a port and the source has
            multiple classical outputs.
    """

    order = check_causality(network)
    validate_network(network, executable=True)
    feedforward = _collect_feedforward(network)
    delays = MappingProxyType(
        {
            inst.id: int(inst.params["d"])
            for inst in sorted(network.instances, key=lambda item: item.id)
            if inst.kind == "delay"
        }
    )
    sources = tuple(
        inst.id
        for inst in sorted(network.instances, key=lambda item: item.id)
        if inst.kind in SOURCE_KINDS
    )
    source_defaults = MappingProxyType(
        {
            inst.id: input_from_instance(inst)
            for inst in sorted(network.instances, key=lambda item: item.id)
            if inst.kind in SOURCE_KINDS
        }
    )
    return Plan(
        network=network,
        events=_build_events(network, order),
        delays=delays,
        sources=sources,
        feedforward=feedforward,
        version=network_fingerprint(network),
        source_defaults=source_defaults,
    )
