"""P8A A2 compiler: signal dependency order, causal checks and target mapping.

The compiler expands signal composites, resolves bindings against the optical
plan's physical leaves, computes direct dependencies and earliest responses
for every port pair, reuses the instantaneous-only cycle rule (unknown
dependencies are treated as possibly direct; a strictly positive delay breaks
a loop), and folds supported expanded receivers into the existing engineering
chain format consumed by :mod:`cvsim.lab.engineering_run`.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cvsim.tdm.catalog import DEFAULT_BASIS, device_catalog
from cvsim.tdm.errors import TdmError
from cvsim.tdm.signal_graph import (
    ExternalBinding,
    SignalConnection,
    SignalDefinition,
    SignalDevice,
    SignalGraph,
    SignalPort,
    parse_signal_graph,
)
from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

SIGNAL_PLAN_VERSION = "signal_plan_v1"
_DELAY_KINDS = frozenset({"signal_delay", "control_delay"})
_CONTROL_PARAM_UNITS = {
    "phase": {"theta": "rad"},
    "beamsplitter": {"theta": "rad", "phi": "rad"},
    "homodyne": {"phi": "rad"},
    "displace": {"alpha": "complex"},
}


class SignalCompileError(TdmError):
    """Structured compile-time signal graph error with dependency paths."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "signal_compile_invalid",
        location: str = "",
        source_instance: str | None = None,
        source_port: str | None = None,
        target_instance: str | None = None,
        target_port: str | None = None,
        path: Sequence[str] = (),
        edges: Sequence[Sequence[str]] = (),
        labels: Sequence[str] = (),
        diagnostics: Sequence[Mapping[str, Any]] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.location = location
        self.source_instance = source_instance
        self.source_port = source_port
        self.target_instance = target_instance
        self.target_port = target_port
        self.path = tuple(path)
        self.edges = tuple(tuple(e) for e in edges)
        self.labels = tuple(labels)
        self.diagnostics = tuple(dict(d) for d in diagnostics)
        self.details = dict(details or {})
        super().__init__(f"{location + ': ' if location else ''}{message}")

    def to_diagnostic(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "path": self.location or None,
            "instance": self.source_instance or self.target_instance,
            "port": self.source_port or self.target_port,
            "source_instance": self.source_instance,
            "source_port": self.source_port,
            "target_instance": self.target_instance,
            "target_port": self.target_port,
            "details": {
                **self.details,
                "dependency_path": list(self.path),
                "labels": list(self.labels),
            },
        }


@dataclass(frozen=True)
class SignalDependency:
    """Direct dependency and earliest response for one input/output pair."""

    instance: str
    kind: str
    input_port: str
    output_port: str
    direct: bool
    earliest_response_s: float | None
    unknown_dependency: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.instance,
            "kind": self.kind,
            "input_port": self.input_port,
            "output_port": self.output_port,
            "direct": self.direct,
            "earliest_response_s": self.earliest_response_s,
            "unknown_dependency": self.unknown_dependency,
        }


@dataclass(frozen=True)
class SignalPlan:
    """Compiled signal plan with receiver chains, windows, controls and budget."""

    graph: SignalGraph
    receiver_chains: dict[str, dict[str, Any]]
    windows: tuple[dict[str, Any], ...]
    lo: dict[str, Any]
    window_sources: tuple[dict[str, Any], ...]
    control_targets: tuple[dict[str, Any], ...]
    dependencies: tuple[SignalDependency, ...]
    order: tuple[str, ...]
    bindings_resolved: tuple[dict[str, Any], ...]
    physical_leaf_paths: dict[str, str]
    budget: dict[str, Any]
    capabilities: dict[str, dict[str, Any]]
    diagnostics: tuple[dict[str, Any], ...]
    assumptions: tuple[str, ...]
    delay_breaks_cycles: bool
    fingerprint: str
    window_control_bindings: tuple[dict[str, Any], ...] = ()
    version: str = SIGNAL_PLAN_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "graph_fingerprint": self.graph.fingerprint,
            "fingerprint": self.fingerprint,
            "order": list(self.order),
            "receiver_chains": copy.deepcopy(self.receiver_chains),
            "windows": [copy.deepcopy(w) for w in self.windows],
            "lo": copy.deepcopy(self.lo),
            "window_sources": [copy.deepcopy(w) for w in self.window_sources],
            "control_targets": [copy.deepcopy(c) for c in self.control_targets],
            "dependencies": [d.to_dict() for d in self.dependencies],
            "bindings": [copy.deepcopy(b) for b in self.bindings_resolved],
            "physical_leaf_paths": dict(self.physical_leaf_paths),
            "budget": copy.deepcopy(self.budget),
            "capabilities": copy.deepcopy(self.capabilities),
            "diagnostics": [dict(d) for d in self.diagnostics],
            "assumptions": list(self.assumptions),
            "delay_breaks_cycles": self.delay_breaks_cycles,
            "window_control_bindings": [copy.deepcopy(b) for b in self.window_control_bindings],
        }


@dataclass
class _FlatDevice:
    path: tuple[str, ...]
    device: SignalDevice
    physical_leaf: str | None

    @property
    def name(self) -> str:
        return ".".join(self.path)

    @property
    def kind(self) -> str:
        return self.device.kind

    @property
    def ports(self) -> tuple[SignalPort, ...]:
        return self.device.ports


@dataclass
class _FlatConnection:
    id: str
    source: tuple[str, str]  # (flat device name, port)
    target: tuple[str, str]
    port_pair: tuple[str, str] = ("", "")


@dataclass
class _FlatBinding:
    binding: ExternalBinding
    device_path: tuple[str, ...]
    port: str
    physical_instance: str
    physical_port: str


class _Expander:
    def __init__(self, graph: SignalGraph) -> None:
        self.graph = graph
        self.defs: dict[tuple[str, int], SignalDefinition] = {d.key: d for d in graph.definitions}
        self.flat: dict[str, _FlatDevice] = {}
        self.connections: list[_FlatConnection] = []
        self.bindings: list[_FlatBinding] = []
        self.component_ports: dict[tuple[tuple[str, ...], str], tuple[str, str]] = {}

    def expand(self) -> None:
        # Expand top-level devices first.
        for dev in self.graph.devices:
            self._expand_device(dev, (dev.id,), {})
        # Resolve top-level connections.
        device_by_root = {d.id: d for d in self.graph.devices}
        for conn in self.graph.connections:
            self._add_connection(conn, (), device_by_root)
        for binding in self.graph.bindings:
            self._add_binding(binding, (), device_by_root)

    def _resolve_child_port(
        self,
        scope_devices: Mapping[str, SignalDevice],
        prefix: tuple[str, ...],
        dev_id: str,
        port: str,
    ) -> tuple[str, str]:
        dev = scope_devices.get(dev_id)
        path = prefix + (dev_id,)
        if dev is not None and dev.kind == "component":
            resolved = self.component_ports.get((path, port))
            if resolved is None:
                raise SignalCompileError(
                    f"组合端口 {'.'.join(path)}.{port} 无法解析到内部端口",
                    code="unresolved_component_port",
                    location=f"{'.'.join(path)}.{port}",
                )
            return resolved
        return (".".join(path), port)

    def _add_connection(
        self,
        conn: SignalConnection,
        prefix: tuple[str, ...],
        scope_devices: Mapping[str, SignalDevice],
    ) -> None:
        src = self._resolve_child_port(scope_devices, prefix, conn.source[0], conn.source[1])
        dst = self._resolve_child_port(scope_devices, prefix, conn.target[0], conn.target[1])
        self.connections.append(
            _FlatConnection(
                id=":".join(prefix) + (":" if prefix else "") + conn.id,
                source=src,
                target=dst,
                port_pair=(conn.source[1], conn.target[1]),
            )
        )

    def _add_binding(
        self,
        binding: ExternalBinding,
        prefix: tuple[str, ...],
        scope_devices: Mapping[str, SignalDevice],
    ) -> None:
        resolved = self._resolve_child_port(scope_devices, prefix, binding.device, binding.port)
        dev_path = tuple(resolved[0].split("."))
        self.bindings.append(
            _FlatBinding(
                binding=binding,
                device_path=dev_path,
                port=resolved[1],
                physical_instance=binding.physical_instance,
                physical_port=binding.physical_port,
            )
        )

    def _expand_device(
        self,
        dev: SignalDevice,
        path: tuple[str, ...],
        inherited_phys: Mapping[str, str],
    ) -> None:
        if dev.kind != "component":
            leaf = dev.physical_ref
            if leaf is None and dev.id in inherited_phys:
                leaf = inherited_phys[dev.id]
            self.flat[".".join(path)] = _FlatDevice(path=path, device=dev, physical_leaf=leaf)
            return
        key = (str(dev.definition_id), int(dev.definition_version or 0))
        definition = self.defs[key]
        merged_phys: dict[str, str] = {}
        for k, v in definition.physical_map.items():
            if isinstance(v, str) and v:
                merged_phys[str(k)] = v
        for k, v in dev.physical_map.items():
            if isinstance(v, str) and v:
                merged_phys[str(k)] = v
        # Inherit outer physical map entries keyed by our own id as well.
        if dev.id in inherited_phys:
            merged_phys.setdefault(dev.id, inherited_phys[dev.id])
        for key2, value in inherited_phys.items():
            merged_phys.setdefault(key2, value)
        scope_devices = {d.id: d for d in definition.devices}
        for child in definition.devices:
            self._expand_device(child, path + (child.id,), merged_phys)
        # Resolve definition external ports to leaf endpoints.
        for p in definition.ports:
            internal = p.internal
            # internal endpoint is stored in raw definition port; recover from raw
            if internal is None:
                for raw_port in definition.raw.get("ports", []) or []:
                    if isinstance(raw_port, Mapping) and raw_port.get("name") == p.name:
                        raw_internal = raw_port.get("internal")
                        if isinstance(raw_internal, (list, tuple)) and len(raw_internal) == 2:
                            internal = (str(raw_internal[0]), str(raw_internal[1]))
                        break
            if not isinstance(internal, (list, tuple)) or len(internal) != 2:
                raise SignalCompileError(
                    f"组合端口 {'.'.join(path)}.{p.name} 缺少内部端点",
                    code="unresolved_component_port",
                    location=f"{'.'.join(path)}.{p.name}",
                )
            resolved = self._resolve_child_port(
                scope_devices, path, str(internal[0]), str(internal[1])
            )
            self.component_ports[(path, p.name)] = resolved
        for conn in definition.connections:
            self._add_connection(conn, path, scope_devices)
        for binding in definition.bindings:
            self._add_binding(binding, path, scope_devices)


def _hash_payload(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _extract_optical_instances(optical_plan: Any) -> dict[str, dict[str, Any]]:
    raw_instances: Any
    if hasattr(optical_plan, "network") and hasattr(optical_plan.network, "instances"):
        raw_instances = optical_plan.network.instances
    elif hasattr(optical_plan, "instances"):
        raw_instances = optical_plan.instances
    elif hasattr(optical_plan, "design") and hasattr(optical_plan.design, "instances"):
        raw_instances = optical_plan.design.instances
    elif hasattr(optical_plan, "prepared") and hasattr(optical_plan.prepared, "design"):
        raw_instances = optical_plan.prepared.design.instances
    elif isinstance(optical_plan, Mapping):
        network_raw = optical_plan.get("network")
        net: Mapping[str, Any] = (
            network_raw if isinstance(network_raw, Mapping) else optical_plan
        )
        raw_instances = net.get("instances", [])
    else:
        raw_instances = []
    catalog = device_catalog()["devices"]
    out: dict[str, dict[str, Any]] = {}
    for item in raw_instances or []:
        ports: dict[str, dict[str, Any]] = {}
        if isinstance(item, Mapping):
            ident = str(item.get("id"))
            kind = str(item.get("kind"))
            basis = item.get("basis")
            params = dict(item.get("params", {}) or {})
            raw_ports = item.get("ports", []) or []
            if isinstance(raw_ports, Mapping):
                port_items: list[Any] = [
                    {"name": str(pname), **(dict(meta) if isinstance(meta, Mapping) else {})}
                    for pname, meta in raw_ports.items()
                ]
            elif isinstance(raw_ports, Sequence) and not isinstance(raw_ports, (str, bytes)):
                port_items = list(raw_ports)
            else:
                port_items = []
            for p in port_items:
                if isinstance(p, Mapping):
                    ports[str(p.get("name"))] = {
                        "direction": p.get("direction"),
                        "signal": p.get("signal"),
                        "basis": p.get("basis"),
                    }
            if not ports and kind in catalog:
                for p in catalog[kind]["ports"]:
                    ports[str(p["name"])] = {
                        "direction": p.get("direction"),
                        "signal": p.get("signal"),
                        "basis": basis,
                    }
        else:
            ident = str(getattr(item, "id", ""))
            kind = str(getattr(item, "kind", ""))
            basis = getattr(item, "basis", None)
            params = dict(getattr(item, "params", {}) or {})
            for p in getattr(item, "ports", ()) or ():
                ports[str(getattr(p, "name", ""))] = {
                    "direction": getattr(p, "direction", None),
                    "signal": getattr(p, "signal", None),
                    "basis": getattr(p, "basis", None),
                }
            if not ports and kind in catalog:
                for p in catalog[kind]["ports"]:
                    ports[str(p["name"])] = {
                        "direction": p.get("direction"),
                        "signal": p.get("signal"),
                        "basis": basis,
                    }
        out[ident] = {"kind": kind, "params": params, "ports": ports, "basis": basis}
    return out


def _native_readout_targets(instances: Mapping[str, Mapping[str, Any]]) -> set[tuple[str, str]]:
    targets: set[tuple[str, str]] = set()
    for ident, info in instances.items():
        for param, value in (info.get("params") or {}).items():
            if (
                isinstance(value, Mapping)
                and "$readout" in value
                or hasattr(value, "visible_after")
                and hasattr(value, "instance")
            ):
                targets.add((ident, str(param)))
    return targets


def _resolve_alias(name: str, bindings: Mapping[str, Any] | None) -> str:
    if not bindings:
        return name
    if name in bindings:
        value = bindings[name]
        if isinstance(value, str) and value:
            return value
        if isinstance(value, Mapping):
            for key in ("physical_id", "leaf_id", "original_leaf_id", "id"):
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate:
                    return candidate
    events = bindings.get("events")
    if isinstance(events, Mapping) and name in events:
        event = events[name]
        if isinstance(event, Mapping):
            for key in ("physical_id", "original_leaf_id"):
                candidate = event.get(key)
                if isinstance(candidate, str) and candidate:
                    return candidate
    return name


def _dep_pairs(
    flat: _FlatDevice, period_s: float
) -> tuple[list[tuple[str, str, bool, float, bool]], list[dict[str, Any]]]:
    """Return ``[(in, out, direct, earliest_s, unknown)]`` and diagnostics."""
    kind = flat.kind
    params = flat.device.params
    inputs = [p.name for p in flat.ports if p.direction == "in"]
    outputs = [p.name for p in flat.ports if p.direction == "out"]
    if kind in {"lo_source"}:
        return [], []
    if kind in {
        "mixer_beamsplitter",
        "optical_beamsplitter",
        "optical_phase",
        "optical_loss",
        "photodiode",
        "transimpedance",
        "adder",
        "integrator",
        "linear_controller",
    }:
        return [(i, o, True, 0.0, False) for i in inputs for o in outputs], []
    if kind == "differential_amplifier":
        return [(i, o, True, 0.0, False) for i in inputs for o in outputs], []
    if kind == "linear_filter":
        model = str(params.get("model", "unknown"))
        if model == "single_pole":
            return [("in", "out", True, 0.0, False)], []
        if model == "fir":
            coeffs = params.get("fir_coeffs") or []
            b0 = float(coeffs[0]) if coeffs else 0.0
            delay = max(0.0, float(params.get("delay_s", 0.0)))
            if b0 != 0.0:
                return [("in", "out", True, delay, False)], []
            earliest = delay + period_s
            return [("in", "out", False, earliest, False)], []
        if model == "delay_only":
            delay = float(params.get("delay_s", 0.0))
            slots = int(params.get("delay_slots", 0) or 0)
            total = delay if delay > 0.0 else slots * period_s
            if total <= 0.0:
                total = period_s
            return [("in", "out", False, total, False)], []
        diag = {
            "code": "unknown_dependency_assumed_direct",
            "instance": flat.name,
            "message": f"滤波器 {flat.name} 依赖声明未知，按可能直通处理",
        }
        return [("in", "out", True, 0.0, True)], [diag]
    if kind == "phase_driver":
        delay = max(0.0, float(params.get("delay_s", 0.0)))
        return [("in", "out", delay == 0.0, delay, False)], []
    if kind == "signal_delay":
        slots = int(params.get("delay_slots", 1))
        return [("in", "out", False, slots * period_s, False)], []
    if kind == "control_delay":
        slots = int(params.get("delay_slots", 0))
        delay = float(params.get("delay_s", 0.0))
        total = slots * period_s + delay
        return [("in", "out", total == 0.0, total, False)], []
    if kind == "adc":
        delay = max(0.0, float(params.get("delivery_latency_s", 0.0)))
        return [("in", "out", True, delay, False)], []
    return [(i, o, True, 0.0, True) for i in inputs for o in outputs], []


def _find_cycle(
    nodes: list[str], adjacency: dict[str, list[tuple[str, str, tuple[str, str, str, str]]]]
) -> tuple[list[str], list[str], list[tuple[str, str, str, str]]]:
    color = dict.fromkeys(nodes, 0)
    stack: list[tuple[str, str]] = []
    edge_stack: list[tuple[str, tuple[str, str, str, str]]] = []

    def visit(node: str) -> tuple[list[str], list[str], list[tuple[str, str, str, str]]] | None:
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
                start = next((i for i, (src, _) in enumerate(stack) if src == dst), None)
                if start is None:
                    if dst == node:
                        return [node, dst], [label], [edge]
                    raise AssertionError("cycle reconstruction failed")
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


def _kind_rank(kind: str) -> int:
    if kind == "lo_source":
        return 0
    if kind in {
        "mixer_beamsplitter",
        "optical_beamsplitter",
        "optical_phase",
        "optical_loss",
        "photodiode",
    }:
        return 1
    if kind in {"differential_amplifier", "transimpedance", "linear_filter", "adc", "integrator"}:
        return 2
    if kind in {"linear_controller", "phase_driver", "adder"}:
        return 3
    if kind in _DELAY_KINDS:
        return 4
    return 2


def _compile_order(
    flat: Mapping[str, _FlatDevice],
    connections: Sequence[_FlatConnection],
    dep_map: Mapping[str, list[tuple[str, str, bool, float, bool]]],
    diagnostics: list[dict[str, Any]],
) -> tuple[tuple[str, ...], bool]:
    adjacency: dict[str, list[tuple[str, str, tuple[str, str, str, str]]]] = {
        name: [] for name in flat
    }
    indegree: dict[str, int] = dict.fromkeys(flat, 0)
    delay_breaks = False
    for name, dev in flat.items():
        pairs = dep_map[name]
        if dev.kind in _DELAY_KINDS and any(not p[2] and (p[3] or 0.0) > 0.0 for p in pairs):
            delay_breaks = True
    for conn in connections:
        src_name, src_port = conn.source
        dst_name, dst_port = conn.target
        if src_name not in flat or dst_name not in flat:
            raise SignalCompileError(
                f"连接 {conn.id} 引用了未展开的端点 {src_name}.{src_port} -> {dst_name}.{dst_port}",
                code="unresolved_connection",
                location=conn.id,
            )
        label = f"{src_name}.{src_port} -> {dst_name}.{dst_port}"
        edge = (src_name, src_port, dst_name, dst_port)
        src_dev = flat[src_name]
        dst_dev = flat[dst_name]
        # A strictly positive delay breaks the instantaneous dependency.
        src_delay_pairs = dep_map[src_name]
        if src_dev.kind in _DELAY_KINDS and any(
            not p[2] and (p[3] or 0.0) > 0.0 for p in src_delay_pairs
        ):
            continue
        if dst_dev.kind in _DELAY_KINDS:
            adjacency[src_name].append((dst_name, label, edge))
            indegree[dst_name] += 1
            continue
        direct_outputs = {
            out_port
            for in_port, out_port, direct, _e, _u in dep_map[dst_name]
            if in_port == dst_port and direct
        }
        if direct_outputs:
            adjacency[src_name].append((dst_name, label, edge))
            indegree[dst_name] += 1
    ready: list[tuple[int, str]] = [
        (_kind_rank(flat[name].kind), name) for name in flat if indegree[name] == 0
    ]
    ready.sort()
    order: list[str] = []
    while ready:
        _, node = ready.pop(0)
        order.append(node)
        for dst, _label, _edge in adjacency[node]:
            indegree[dst] -= 1
            if indegree[dst] == 0:
                ready.append((_kind_rank(flat[dst].kind), dst))
                ready.sort()
    if len(order) != len(flat):
        path, labels, edges = _find_cycle(sorted(flat), adjacency)
        detail = "; ".join(labels)
        raise SignalCompileError(
            "瞬时因果环: " + " -> ".join(path) + (f" [{detail}]" if detail else ""),
            code="causal_cycle",
            location="signal_graph",
            path=path,
            edges=edges,
            labels=labels,
            diagnostics=diagnostics,
            details={"path": path, "labels": labels, "edges": [list(e) for e in edges]},
        )
    return tuple(order), delay_breaks


@dataclass
class _CompiledReceiver:
    receiver_id: str
    mixer: _FlatDevice
    chain: dict[str, Any]
    windows: list[dict[str, Any]]
    window_sources: list[dict[str, Any]]
    integrators: list[_FlatDevice]
    adc: _FlatDevice | None


def _outgoing_by_port(
    connections: Sequence[_FlatConnection],
) -> dict[tuple[str, str], list[tuple[str, str]]]:
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for conn in connections:
        out.setdefault(conn.source, []).append(conn.target)
    return out


def _incoming_by_port(
    connections: Sequence[_FlatConnection],
) -> dict[tuple[str, str], list[tuple[str, str]]]:
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for conn in connections:
        out.setdefault(conn.target, []).append(conn.source)
    return out


def _single_target(
    outgoing: Mapping[tuple[str, str], list[tuple[str, str]]],
    source: tuple[str, str],
    *,
    context: str,
) -> tuple[str, str] | None:
    targets = outgoing.get(source, [])
    if len(targets) > 1:
        raise SignalCompileError(
            f"{context}: 节点 {source[0]}.{source[1]} 存在未支持的分支 {targets!r}",
            code="unsupported_topology",
            location=source[0],
            details={"targets": [list(t) for t in targets]},
        )
    return targets[0] if targets else None


def _compile_receivers(
    flat: Mapping[str, _FlatDevice],
    connections: Sequence[_FlatConnection],
    optical_instances: Mapping[str, Mapping[str, Any]],
    *,
    clock_period_s: float,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    outgoing = _outgoing_by_port(connections)
    incoming = _incoming_by_port(connections)
    receiver_chains: dict[str, dict[str, Any]] = {}
    window_sources_all: list[dict[str, Any]] = []
    used_devices: set[str] = set()
    for name in sorted(flat):
        mixer = flat[name]
        if mixer.kind != "mixer_beamsplitter":
            continue
        receiver_id = mixer.physical_leaf or name
        optical = optical_instances.get(receiver_id)
        if optical_instances and optical is None:
            raise SignalCompileError(
                f"接收链引用的物理叶 {receiver_id!r} 不存在于光学计划",
                code="invalid_physical_binding",
                location=mixer.name,
                details={"physical_leaf": receiver_id},
            )
        if optical is not None and optical.get("kind") not in {
            "homodyne",
            "heterodyne",
            "detector",
        }:
            raise SignalCompileError(
                f"混频接收链 {mixer.name} 绑定的物理叶 {receiver_id!r} "
                f"不是探测器（kind={optical.get('kind')!r}）",
                code="incompatible_chain",
                location=mixer.name,
                details={"physical_leaf": receiver_id},
            )
        if receiver_id in receiver_chains:
            raise SignalCompileError(
                f"物理接收链 {receiver_id!r} 被多个混频器重复定义",
                code="duplicate_chain_definition",
                location=mixer.name,
            )
        # Follow mixer outputs to photodiodes.
        pd_devices: dict[str, tuple[_FlatDevice, str]] = {}
        for out_port, label in (("diff", "pd_minus"), ("sum", "pd_plus")):
            target = _single_target(
                outgoing, (mixer.name, out_port), context=f"{mixer.name}.{out_port}"
            )
            if target is None:
                raise SignalCompileError(
                    f"混频器 {mixer.name}.{out_port} 未连接光电二极管",
                    code="unsupported_topology",
                    location=mixer.name,
                    details={"port": out_port},
                )
            target_dev = flat.get(target[0])
            if target_dev is None or target_dev.kind != "photodiode" or target[1] != "in":
                raise SignalCompileError(
                    f"混频器 {mixer.name}.{out_port} 必须连接光电二极管输入，"
                    f"得到 {target[0]}.{target[1]}",
                    code="unsupported_topology",
                    location=mixer.name,
                    details={"target": list(target)},
                )
            if target_dev.name in used_devices:
                raise SignalCompileError(
                    f"光电二极管 {target_dev.name} 被重复使用",
                    code="unsupported_topology",
                    location=target_dev.name,
                )
            used_devices.add(target_dev.name)
            pd_devices[label] = (target_dev, target[1])
        # Walk analog chain from both photodiode outputs.
        analog_seen: list[_FlatDevice] = []
        integrators: list[_FlatDevice] = []
        adc_dev: _FlatDevice | None = None

        def walk(
            start: tuple[str, str],
            path_label: str,
            analog_seen: list[_FlatDevice] = analog_seen,
            integrators: list[_FlatDevice] = integrators,
        ) -> None:
            nonlocal adc_dev
            current = start
            visited: set[str] = set()
            while True:
                nxt = _single_target(outgoing, current, context=f"{path_label} 链路")
                if nxt is None:
                    return
                dev = flat.get(nxt[0])
                if dev is None:
                    raise SignalCompileError(
                        f"接收链引用了未知器件 {nxt[0]}",
                        code="unsupported_topology",
                        location=path_label,
                    )
                if dev.name in visited:
                    raise SignalCompileError(
                        f"接收链出现环 {dev.name}", code="unsupported_topology", location=dev.name
                    )
                visited.add(dev.name)
                if dev.kind not in {
                    "differential_amplifier",
                    "transimpedance",
                    "linear_filter",
                    "adc",
                    "integrator",
                }:
                    raise SignalCompileError(
                        f"接收链含不支持的器件 {dev.name} ({dev.kind})",
                        code="unsupported_topology",
                        location=dev.name,
                        details={"kind": dev.kind},
                    )
                if dev not in analog_seen:
                    analog_seen.append(dev)
                if dev.kind == "adc":
                    if adc_dev is not None and adc_dev.name != dev.name:
                        raise SignalCompileError(
                            "接收链包含多个 ADC，当前只支持单 ADC",
                            code="unsupported_topology",
                            location=dev.name,
                        )
                    adc_dev = dev
                if dev.kind == "integrator":
                    if dev not in integrators:
                        integrators.append(dev)
                    return
                out_ports = [p.name for p in dev.ports if p.direction == "out"]
                if len(out_ports) != 1:
                    raise SignalCompileError(
                        f"器件 {dev.name} 输出端口不唯一",
                        code="unsupported_topology",
                        location=dev.name,
                    )
                current = (dev.name, out_ports[0])

        for label in ("pd_minus", "pd_plus"):
            pd_dev = pd_devices[label][0]
            walk((pd_dev.name, "out"), f"{receiver_id}.{label}")

        diffs = [d for d in analog_seen if d.kind == "differential_amplifier"]
        tias = [d for d in analog_seen if d.kind == "transimpedance"]
        filters = [d for d in analog_seen if d.kind == "linear_filter"]
        if len(diffs) > 1 or len(tias) > 1 or len(filters) > 1:
            raise SignalCompileError(
                f"接收链 {receiver_id} 含多个同类模拟级"
                f"（diff={len(diffs)}, tia={len(tias)}, filter={len(filters)}）",
                code="unsupported_topology",
                location=receiver_id,
            )
        if (
            adc_dev is not None
            and not tias
            and not any(d.kind == "integrator" for d in analog_seen)
        ):
            raise SignalCompileError(
                f"接收链 {receiver_id} 的 ADC 前缺少跨阻级（A -> V）",
                code="unsupported_topology",
                location=receiver_id,
            )
        if adc_dev is not None and not tias:
            raise SignalCompileError(
                f"接收链 {receiver_id} 的 ADC 前缺少跨阻级（A -> V）",
                code="unsupported_topology",
                location=receiver_id,
            )
        diff_gain = 1.0
        if diffs:
            diff_gain = float(diffs[0].device.params.get("gain", 1.0))
            if not math.isfinite(diff_gain) or diff_gain <= 0.0:
                raise SignalCompileError(
                    f"差分器 {diffs[0].name} 的 gain 必须为正有限值",
                    code="invalid_value",
                    location=diffs[0].name,
                )
        tia_ohm = float(tias[0].device.params["transimpedance_ohm"]) if tias else None
        if tia_ohm is not None:
            tia_ohm *= diff_gain
        filter_bw: float | None = None
        if filters:
            fp = filters[0].device.params
            fc = fp.get("fc_hz", fp.get("bandwidth_hz"))
            if fc is not None:
                filter_bw = float(fc)
        pd_bandwidths = [
            float(pd_dev.device.params["bandwidth_hz"])
            for pd_dev, _ in pd_devices.values()
            if pd_dev.device.params.get("bandwidth_hz") is not None
        ]
        tia_bw = (
            float(tias[0].device.params["bandwidth_hz"])
            if tias and tias[0].device.params.get("bandwidth_hz") is not None
            else None
        )
        bandwidth = (
            filter_bw
            if filter_bw is not None
            else (tia_bw if tia_bw is not None else (pd_bandwidths[0] if pd_bandwidths else None))
        )
        mixer_params = mixer.device.params
        T = float(mixer_params["T"])
        if not (0.0 < T < 1.0):
            raise SignalCompileError(
                f"混频器 {mixer.name}.T 必须在 (0,1) 内",
                code="invalid_value",
                location=f"{mixer.name}.params.T",
            )
        chain: dict[str, Any] = {
            "beam_splitter": {
                "T": T,
                "phi": float(mixer_params.get("phi", 0.0)),
                "port_order": str(mixer_params.get("port_order", "signal_to_diff")),
            },
        }
        for label in ("pd_minus", "pd_plus"):
            pd_dev = pd_devices[label][0]
            p = pd_dev.device.params
            entry: dict[str, Any] = {
                "responsivity_a_per_w": float(p["responsivity_a_per_w"]),
                "polarity": int(p.get("polarity", 1)),
                "reference_plane": str(p.get("reference_plane", "pd_output")),
            }
            if p.get("bandwidth_hz") is not None:
                entry["bandwidth_hz"] = float(p["bandwidth_hz"])
            if pd_dev.device.source:
                entry["source"] = pd_dev.device.source
            if pd_dev.device.calibration_version:
                entry["calibration_version"] = pd_dev.device.calibration_version
            chain[label] = entry
        electronic: dict[str, Any] = {}
        if tia_ohm is not None:
            electronic["transimpedance_ohm"] = float(tia_ohm)
        if bandwidth is not None:
            electronic["bandwidth_hz"] = float(bandwidth)
        chain["electronic"] = electronic
        if adc_dev is not None:
            ap = adc_dev.device.params
            adc_payload: dict[str, Any] = {
                "bits": int(ap["bits"]),
                "vmin": float(ap["vmin"]),
                "vmax": float(ap["vmax"]),
                "encoding": str(ap.get("encoding", "synthetic_equal_width")),
                "thresholds": list(ap.get("thresholds") or []),
                "saturation": bool(ap.get("saturation", True)),
                "delivery_latency_s": float(ap.get("delivery_latency_s", 0.0)),
                "source": str(ap.get("source", "synthetic")),
            }
            chain["adc"] = adc_payload
            adc_dev_latency = adc_payload["delivery_latency_s"]
        else:
            adc_dev_latency = 0.0
        chain["reference_plane"] = mixer.device.reference_plane or "optical_input"
        chain["calibration_version"] = mixer.device.calibration_version or "synthetic-v1"
        chain["source"] = mixer.device.source or "synthetic"
        if "efficiency" in mixer.device.raw_extra:
            chain["efficiency"] = copy.deepcopy(mixer.device.raw_extra["efficiency"])
        if adc_dev is not None or tia_ohm is not None:
            chain["unit"] = "V"
        else:
            chain["unit"] = "normalized_quadrature"
        # Windows from integrator(s).
        windows: list[dict[str, Any]] = []
        sources: list[dict[str, Any]] = []
        for integ in integrators:
            iw = [dict(w) for w in (integ.device.params.get("windows") or [])]
            windows.extend(iw)
            src = {
                "device": integ.name,
                "channel": receiver_id,
                "windows": copy.deepcopy(iw),
                "output_mode": str(integ.device.params.get("output_mode", "calibrated_analog")),
                "calibration_version": str(
                    integ.device.params.get("calibration_version", "synthetic-v1")
                ),
                "adc_delivery_latency_s": adc_dev_latency,
            }
            sources.append(src)
            window_sources_all.append(src)
        receiver_chains[receiver_id] = chain
    # Standalone integrators not tied to a receiver still report window sources.
    for name in sorted(flat):
        dev = flat[name]
        if dev.kind == "integrator" and not any(
            src["device"] == name for src in window_sources_all
        ):
            iw = [dict(w) for w in (dev.device.params.get("windows") or [])]
            window_sources_all.append(
                {
                    "device": name,
                    "channel": None,
                    "windows": copy.deepcopy(iw),
                    "output_mode": str(dev.device.params.get("output_mode", "calibrated_analog")),
                    "calibration_version": str(
                        dev.device.params.get("calibration_version", "synthetic-v1")
                    ),
                    "adc_delivery_latency_s": 0.0,
                }
            )
    return receiver_chains, window_sources_all, []


def _compile_controls(
    flat: Mapping[str, _FlatDevice],
    connections: Sequence[_FlatConnection],
    bindings: Sequence[_FlatBinding],
    optical_instances: Mapping[str, Mapping[str, Any]],
    readout_targets: set[tuple[str, str]],
    *,
    clock_period_s: float,
    diagnostics: list[dict[str, Any]],
    alias_map: Mapping[str, Any] | None,
) -> tuple[tuple[dict[str, Any], ...], dict[str, str]]:
    incoming = _incoming_by_port(connections)
    outgoing = _outgoing_by_port(connections)
    physical_leaf_paths: dict[str, str] = {}
    for name, dev in flat.items():
        if dev.physical_leaf:
            physical_leaf_paths[name] = dev.physical_leaf
    # Sub-slot controls are only accepted when the driver explicitly selects
    # ``hold="event_hold"``; legacy ``sub_slot=True`` requests without
    # ``event_hold`` remain rejected.
    event_hold_drivers = {
        name
        for name, dev in flat.items()
        if dev.kind == "phase_driver"
        and str(dev.device.params.get("hold", "slot_hold")) == "event_hold"
    }
    for name in sorted(flat):
        dev = flat[name]
        if dev.kind not in {"linear_controller", "phase_driver"}:
            continue
        params = dev.device.params
        if dev.kind == "phase_driver" and name in event_hold_drivers:
            continue
        if bool(params.get("sub_slot", False)):
            raise SignalCompileError(
                f"器件 {name} 请求槽内控制；首版只支持整槽保持，无法表达槽内生效",
                code="unsupported_subslot_control",
                location=name,
                details={"device": name},
            )
        offset = float(params.get("effective_offset_s", 0.0) or 0.0)
        if offset != 0.0 and abs(offset % clock_period_s) > 1e-15 * max(1.0, abs(offset)):
            raise SignalCompileError(
                f"器件 {name} 的槽内生效偏移 {offset} s 无法映射到整槽边界",
                code="unsupported_subslot_control",
                location=name,
                details={"effective_offset_s": offset},
            )
    targets: list[dict[str, Any]] = []
    seen_targets: dict[tuple[str, str], dict[str, Any]] = {}
    for flat_binding in bindings:
        port = (
            flat[flat_binding.device_path[0] + (".".join(flat_binding.device_path[1:]),)]
            if False
            else flat[".".join(flat_binding.device_path)]
        )
        port_spec = port.device.port(flat_binding.port)
        if port_spec is None:
            raise SignalCompileError(
                f"绑定 {flat_binding.binding.id} 的端口不存在",
                code="invalid_binding",
                location=flat_binding.binding.id,
            )
        if port_spec.direction != "out":
            continue
        if port_spec.signal != "control":
            continue
        physical_name = _resolve_alias(flat_binding.physical_instance, alias_map)
        physical = optical_instances.get(physical_name)
        if optical_instances and physical is None:
            raise SignalCompileError(
                f"控制绑定 {flat_binding.binding.id} 指向不存在的物理叶 {physical_name!r}",
                code="invalid_physical_binding",
                location=flat_binding.binding.id,
                target_instance=physical_name,
                target_port=flat_binding.physical_port,
            )
        kind = str(physical.get("kind")) if physical else "phase"
        param_unit = _CONTROL_PARAM_UNITS.get(kind, {}).get(flat_binding.physical_port)
        if param_unit is None:
            raise SignalCompileError(
                f"控制绑定 {flat_binding.binding.id} 的目标 "
                f"{physical_name}.{flat_binding.physical_port} 不是可受控参数",
                code="invalid_control_target",
                location=flat_binding.binding.id,
                target_instance=physical_name,
                target_port=flat_binding.physical_port,
                details={"physical_kind": kind},
            )
        if param_unit != port_spec.unit:
            raise SignalCompileError(
                f"控制单位不匹配: {flat_binding.binding.id} ({port_spec.unit}) 不能驱动 "
                f"{physical_name}.{flat_binding.physical_port} ({param_unit})",
                code="incompatible_units",
                location=flat_binding.binding.id,
                target_instance=physical_name,
                target_port=flat_binding.physical_port,
            )
        target_key = (physical_name, flat_binding.physical_port)
        if target_key in seen_targets:
            other = seen_targets[target_key]
            raise SignalCompileError(
                f"多个控制器同时写目标 {physical_name}.{flat_binding.physical_port} "
                f"({other['binding_id']} 与 {flat_binding.binding.id})",
                code="duplicate_control_target",
                location=flat_binding.binding.id,
                target_instance=physical_name,
                target_port=flat_binding.physical_port,
                details={"targets": [other["binding_id"], flat_binding.binding.id]},
            )
        if target_key in readout_targets:
            raise SignalCompileError(
                f"目标 {physical_name}.{flat_binding.physical_port} "
                "已被原生 ReadoutRef 占用，禁止争用",
                code="control_target_conflict",
                location=flat_binding.binding.id,
                target_instance=physical_name,
                target_port=flat_binding.physical_port,
            )
        # Resolve upstream phase driver and controller along the single path.
        driver: _FlatDevice | None = None
        controller: _FlatDevice | None = None
        cursor_dev = port
        cursor_port = flat_binding.port
        visited: set[tuple[str, str]] = set()
        while True:
            if (cursor_dev.name, cursor_port) in visited:
                break
            visited.add((cursor_dev.name, cursor_port))
            if cursor_dev.kind == "phase_driver":
                driver = cursor_dev
                break
            prev = incoming.get((cursor_dev.name, cursor_port), [])
            if len(prev) > 1:
                raise SignalCompileError(
                    f"控制链路 {flat_binding.binding.id} 在 "
                    f"{cursor_dev.name}.{cursor_port} 存在多路输入",
                    code="unsupported_topology",
                    location=cursor_dev.name,
                )
            if not prev:
                break
            src_name, src_port = prev[0]
            cursor_dev = flat[src_name]
            cursor_port = src_port
        if driver is None:
            if (
                flat_binding.device_path
                and flat[".".join(flat_binding.device_path)].kind == "phase_driver"
            ):
                driver = flat[".".join(flat_binding.device_path)]
            else:
                raise SignalCompileError(
                    f"控制绑定 {flat_binding.binding.id} 缺少相位驱动器件",
                    code="unsupported_topology",
                    location=flat_binding.binding.id,
                )
        visited2: set[tuple[str, str]] = set()
        cursor_dev = driver
        cursor_port = "in"
        extra_control_delay_s = 0.0
        while True:
            if (cursor_dev.name, cursor_port) in visited2:
                break
            visited2.add((cursor_dev.name, cursor_port))
            prev = incoming.get((cursor_dev.name, cursor_port), [])
            if len(prev) > 1:
                raise SignalCompileError(
                    f"控制链路在 {cursor_dev.name}.{cursor_port} 存在多路输入",
                    code="unsupported_topology",
                    location=cursor_dev.name,
                )
            if not prev:
                break
            src_name, src_port = prev[0]
            next_dev = flat[src_name]
            if next_dev.kind == "linear_controller":
                controller = next_dev
                break
            if next_dev.kind == "control_delay":
                params_delay = next_dev.device.params
                delay_slots = int(params_delay.get("delay_slots", 0) or 0)
                delay_value = float(params_delay.get("delay_s", 0.0) or 0.0)
                extra_control_delay_s += delay_slots * clock_period_s + delay_value
                delay_input = next(
                    (p.name for p in next_dev.ports if p.direction == "in"), "in"
                )
                cursor_dev = next_dev
                cursor_port = delay_input
                continue
            break
        delay_s = float(driver.device.params.get("delay_s", 0.0))
        compute_delay_s = (
            float(controller.device.params.get("computation_delay_s", 0.0) or 0.0)
            if controller
            else 0.0
        )
        hold = str(driver.device.params.get("hold", "slot_hold"))
        if hold not in {"slot_hold", "event_hold"}:
            raise SignalCompileError(
                f"相位驱动 {driver.name} 的保持规则 {hold!r} 不支持",
                code="unsupported_subslot_control",
                location=driver.name,
                details={"hold": hold},
            )
        if hold == "event_hold" and (kind != "phase" or flat_binding.physical_port != "theta"):
            raise SignalCompileError(
                "槽内保持 event_hold 当前只支持 phase.theta 目标，"
                f"收到 {kind}.{flat_binding.physical_port}",
                code="unsupported_subslot_control",
                location=driver.name,
                details={"target_kind": kind, "param": flat_binding.physical_port},
            )
        target = {
            "binding_id": flat_binding.binding.id,
            "physical_leaf": physical_name,
            "param": flat_binding.physical_port,
            "target_kind": kind,
            "unit": param_unit,
            "instance_path": list(driver.path),
            "graph_device": driver.name,
            "graph_port": flat_binding.port,
            "controller_device": controller.name if controller else None,
            "controller_gain": float(controller.device.params.get("gain", 1.0))
            if controller
            else 1.0,
            "controller_offset": float(controller.device.params.get("offset", 0.0))
            if controller
            else 0.0,
            "computation_delay_s": compute_delay_s,
            "driver_delay_s": delay_s,
            "control_delay_s": compute_delay_s + extra_control_delay_s + delay_s,
            "hold": hold,
            "wired": False,
        }
        seen_targets[target_key] = target
        targets.append(target)
    return tuple(targets), physical_leaf_paths


def _with_mode_metadata(
    metadata: Mapping[str, Any], period_s: float | None
) -> dict[str, Any]:
    out = copy.deepcopy(dict(metadata))
    if period_s is not None and period_s > 0.0:
        out.setdefault("width_s", float(period_s))
    out.setdefault("basis_version", MODE_BASIS_VERSION)
    return out


def _lo_summary(
    flat: Mapping[str, _FlatDevice],
    connections: Sequence[_FlatConnection],
    *,
    period_s: float | None = None,
    bindings: Sequence[_FlatBinding] = (),
    optical_instances: Mapping[str, Mapping[str, Any]] | None = None,
    alias_map: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize and serialize the explicit coherent-reference subgraph.

    The summary keeps the historical ``shared``/``sources``/``paths`` fields
    and adds the ``reference`` plan consumed by
    :func:`cvsim.tdm.reference_field.propagate_reference`: LO sources, LO
    optical devices (beamsplitter/phase/loss) and the mixer LO sinks with
    their physical receiver mapping.
    """

    outgoing = _outgoing_by_port(connections)
    sources = [name for name in sorted(flat) if flat[name].kind == "lo_source"]
    paths: list[dict[str, Any]] = []
    for src in sources:
        target = outgoing.get((src, "out"), [])
        paths.append(
            {
                "lo_device": src,
                "targets": [list(t) for t in target],
                "phase_reference": "shared_lo",
            }
        )
    lo_kinds = {
        "lo_source",
        "laser",
        "reference_source",
        "source",
        "optical_beamsplitter",
        "beamsplitter",
        "optical_phase",
        "optical_phase_shifter",
        "phase_shifter",
        "phase",
        "optical_loss",
        "loss",
        "attenuator",
        "mixer_beamsplitter",
    }
    reachable: set[str] = set()
    stack = list(sources)
    while stack:
        name = stack.pop()
        if name in reachable or name not in flat or flat[name].kind not in lo_kinds:
            continue
        reachable.add(name)
        for out_port in [p.name for p in flat[name].ports if p.direction == "out"]:
            for nxt, _nxt_port in outgoing.get((name, out_port), []):
                if nxt in flat and flat[nxt].kind in lo_kinds:
                    stack.append(nxt)
    ref_devices: list[dict[str, Any]] = []
    for name in sorted(reachable):
        dev = flat[name]
        ports: dict[str, Any] = {}
        for port in dev.ports:
            if port.direction not in {"in", "out"}:
                continue
            ports[port.name] = {
                "direction": port.direction,
                "metadata": _with_mode_metadata(port.metadata, period_s),
            }
        entry: dict[str, Any] = {
            "id": name,
            "kind": dev.kind,
            "params": copy.deepcopy(dict(dev.device.params)),
            "ports": ports,
        }
        if dev.device.physical_ref:
            entry["physical_ref"] = dev.device.physical_ref
        if dev.device.reference_plane:
            entry["reference_plane"] = dev.device.reference_plane
        if dev.device.source:
            entry["source"] = dev.device.source
        ref_devices.append(entry)
    ref_connections: list[dict[str, Any]] = []
    incoming: dict[tuple[str, str], tuple[str, str]] = {}
    for conn in connections:
        if conn.source[0] in reachable and conn.target[0] in reachable:
            ref_connections.append(
                {
                    "id": conn.id,
                    "source": [conn.source[0], conn.source[1]],
                    "target": [conn.target[0], conn.target[1]],
                }
            )
            incoming[conn.target] = conn.source
    receivers: dict[str, dict[str, Any]] = {}
    for name in sorted(reachable):
        dev = flat[name]
        if dev.kind != "mixer_beamsplitter":
            continue
        receiver_id = dev.physical_leaf or name
        lo_source = incoming.get((name, "lo"))
        if lo_source is None:
            continue
        lo_port_meta: dict[str, Any] = {}
        signal_port_meta: dict[str, Any] = {}
        for port in dev.ports:
            if port.name == "lo":
                lo_port_meta = _with_mode_metadata(port.metadata, period_s)
            elif port.name == "signal":
                signal_port_meta = _with_mode_metadata(port.metadata, period_s)
        signal_input = incoming.get((name, "signal"))
        signal_evidence: dict[str, Any] | None = None
        signal_binding = next(
            (
                fb
                for fb in bindings
                if ".".join(fb.device_path) == name and fb.port == "signal"
            ),
            None,
        )
        if signal_binding is not None:
            physical_name = _resolve_alias(signal_binding.physical_instance, alias_map)
            physical = (
                optical_instances.get(physical_name)
                if optical_instances is not None
                else None
            )
            physical_ports = (physical or {}).get("ports") or {}
            bound_port_meta = physical_ports.get(signal_binding.physical_port)
            physical_basis: Any = None
            if isinstance(bound_port_meta, Mapping):
                physical_basis = bound_port_meta.get("basis")
            if not physical_basis:
                physical_basis = (physical or {}).get("basis")
            if not physical_basis:
                physical_basis = DEFAULT_BASIS
            width_raw = signal_port_meta.get("width_s")
            if width_raw is None:
                width_raw = signal_port_meta.get("mode_width_s")
            if width_raw is None and period_s is not None:
                width_raw = float(period_s)
            signal_evidence = {
                "input": list(signal_input) if signal_input else None,
                "binding_id": signal_binding.binding.id,
                "physical_instance": physical_name,
                "physical_port": signal_binding.physical_port,
                "basis": str(physical_basis),
                "width_s": None if width_raw is None else float(width_raw),
                "basis_version": str(
                    signal_port_meta.get("basis_version")
                    or signal_port_meta.get("mode_basis_version")
                    or MODE_BASIS_VERSION
                ),
                "wavelength_m": signal_port_meta.get("wavelength_m"),
                "polarization": signal_port_meta.get("polarization"),
            }
        elif signal_input is not None:
            signal_evidence = {"input": list(signal_input)}
        receiver_entry: dict[str, Any] = {
            "mixer": name,
            "lo_input": [lo_source[0], lo_source[1]],
            "ports": {
                "lo": {"metadata": lo_port_meta},
                "signal": {"metadata": signal_port_meta},
            },
        }
        if signal_evidence is not None:
            receiver_entry["signal"] = signal_evidence
        receivers[receiver_id] = receiver_entry
    ref_sources: dict[str, Any] = {}
    for src in sources:
        dev = flat[src]
        out_meta: dict[str, Any] = {}
        for port in dev.ports:
            if port.direction == "out":
                out_meta = _with_mode_metadata(port.metadata, period_s)
                break
        ref_sources[src] = {
            "params": copy.deepcopy(dict(dev.device.params)),
            "metadata": out_meta,
        }
    return {
        "shared": len(sources) <= 1,
        "sources": sources,
        "paths": paths,
        "reference": {
            "version": "reference_plan_v1",
            "sources": ref_sources,
            "devices": ref_devices,
            "connections": ref_connections,
            "receivers": receivers,
        },
    }


def compile_signal_graph(
    graph: SignalGraph | Mapping[str, Any],
    optical_plan: Any,
    bindings: Mapping[str, Any] | None = None,
) -> SignalPlan:
    """Expand and compile a signal graph against an optical execution plan."""

    parsed = graph if isinstance(graph, SignalGraph) else parse_signal_graph(graph)
    period_s = float(parsed.clock_period_s)
    optical_instances = _extract_optical_instances(optical_plan)
    readout_targets = _native_readout_targets(optical_instances)
    expander = _Expander(parsed)
    expander.expand()
    flat = expander.flat
    connections = expander.connections
    flat_bindings = expander.bindings

    # Validate all physical bindings against the optical plan.
    for fb in flat_bindings:
        physical_name = _resolve_alias(fb.physical_instance, bindings)
        if optical_instances and physical_name not in optical_instances:
            raise SignalCompileError(
                f"外部绑定 {fb.binding.id} 引用了不存在的物理实例 {physical_name!r}",
                code="invalid_physical_binding",
                location=fb.binding.id,
                source_instance=fb.binding.device,
                source_port=fb.binding.port,
                target_instance=physical_name,
                target_port=fb.physical_port,
                details={"physical_instance": physical_name, "physical_port": fb.physical_port},
            )
        physical = optical_instances.get(physical_name)
        if physical is not None:
            ports = physical.get("ports") or {}
            params_map = physical.get("params") or {}
            if (
                ports
                and fb.physical_port not in ports
                and fb.physical_port not in {str(p) for p in params_map}
            ):
                raise SignalCompileError(
                    f"外部绑定 {fb.binding.id} 引用了物理实例 {physical_name!r} "
                    f"上不存在的端口/参数 {fb.physical_port!r}",
                    code="invalid_physical_binding",
                    location=fb.binding.id,
                    target_instance=physical_name,
                    target_port=fb.physical_port,
                )
            flat_device = flat.get(".".join(fb.device_path))
            graph_port = (
                flat_device.device.port(fb.port) if flat_device is not None else None
            )
            if graph_port is not None and graph_port.signal == "optical":
                physical_port = ports.get(fb.physical_port) if ports else None
                if not isinstance(physical_port, Mapping):
                    raise SignalCompileError(
                        f"外部绑定 {fb.binding.id} 把光学端口 {graph_port.name} "
                        f"绑定到物理实例 {physical_name!r} 的非端口目标 "
                        f"{fb.physical_port!r}",
                        code="invalid_physical_binding",
                        location=fb.binding.id,
                        source_instance=fb.binding.device,
                        source_port=fb.binding.port,
                        target_instance=physical_name,
                        target_port=fb.physical_port,
                    )
                physical_direction = physical_port.get("direction")
                physical_signal = physical_port.get("signal")
                if physical_direction != graph_port.direction:
                    raise SignalCompileError(
                        f"外部绑定 {fb.binding.id} 方向不匹配: 信号端口 "
                        f"{fb.binding.device}.{fb.binding.port} ({graph_port.direction}) "
                        f"不能绑定到物理端口 {physical_name}.{fb.physical_port} "
                        f"({physical_direction})",
                        code="invalid_physical_binding",
                        location=fb.binding.id,
                        source_instance=fb.binding.device,
                        source_port=fb.binding.port,
                        target_instance=physical_name,
                        target_port=fb.physical_port,
                        details={
                            "graph_direction": graph_port.direction,
                            "physical_direction": physical_direction,
                        },
                    )
                if physical_signal != graph_port.signal:
                    raise SignalCompileError(
                        f"外部绑定 {fb.binding.id} 信号种类不匹配: 信号端口 "
                        f"{fb.binding.device}.{fb.binding.port} ({graph_port.signal}) "
                        f"不能绑定到物理端口 {physical_name}.{fb.physical_port} "
                        f"({physical_signal})",
                        code="invalid_physical_binding",
                        location=fb.binding.id,
                        source_instance=fb.binding.device,
                        source_port=fb.binding.port,
                        target_instance=physical_name,
                        target_port=fb.physical_port,
                        details={
                            "graph_signal": graph_port.signal,
                            "physical_signal": physical_signal,
                        },
                    )

    diagnostics: list[dict[str, Any]] = []
    dep_map: dict[str, list[tuple[str, str, bool, float, bool]]] = {}
    dependencies: list[SignalDependency] = []
    for name in sorted(flat):
        pairs, diags = _dep_pairs(flat[name], period_s)
        dep_map[name] = pairs
        diagnostics.extend(diags)
        for in_port, out_port, direct, earliest, unknown in pairs:
            dependencies.append(
                SignalDependency(
                    instance=name,
                    kind=flat[name].kind,
                    input_port=in_port,
                    output_port=out_port,
                    direct=direct,
                    earliest_response_s=float(earliest),
                    unknown_dependency=unknown,
                )
            )
    order, delay_breaks = _compile_order(flat, connections, dep_map, diagnostics)

    receiver_chains, window_sources, _ = _compile_receivers(
        flat, connections, optical_instances, clock_period_s=period_s
    )
    windows: list[dict[str, Any]] = []
    for src in window_sources:
        for window in src["windows"]:
            if window not in windows:
                windows.append(copy.deepcopy(window))
    control_targets, physical_leaf_paths = _compile_controls(
        flat,
        connections,
        flat_bindings,
        optical_instances,
        readout_targets,
        clock_period_s=period_s,
        diagnostics=diagnostics,
        alias_map=bindings,
    )
    lo = _lo_summary(
        flat,
        connections,
        period_s=period_s,
        bindings=flat_bindings,
        optical_instances=optical_instances,
        alias_map=bindings,
    )
    # Window-control bindings: a window source is control-eligible only when
    # its channel/window sits on an explicit path to a bound controller/driver.
    incoming = _incoming_by_port(connections)
    window_bindings: list[dict[str, Any]] = []
    for target in control_targets:
        start_name = target.get("controller_device") or target.get("graph_device")
        if not start_name or start_name not in flat:
            continue
        reachable: set[str] = set()
        start_dev = flat[str(start_name)]
        start_ports = [p.name for p in start_dev.ports if p.direction == "in"] or ["in"]
        stack: list[tuple[str, str]] = [(str(start_name), port) for port in start_ports]
        seen: set[tuple[str, str]] = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            for src_name, _src_port in incoming.get(node, []):
                reachable.add(src_name)
                src_dev = flat.get(src_name)
                if src_dev is None:
                    continue
                src_inputs = [p.name for p in src_dev.ports if p.direction == "in"] or ["in"]
                for input_port in src_inputs:
                    stack.append((src_name, input_port))
        for src in window_sources:
            if src["device"] not in reachable or src.get("channel") is None:
                continue
            for window in src["windows"]:
                window_bindings.append(
                    {
                        "binding_id": target["binding_id"],
                        "channel": src["channel"],
                        "window_name": window["name"],
                        "window_source_device": src["device"],
                        "controller_device": target.get("controller_device"),
                        "physical_leaf": target["physical_leaf"],
                        "param": target["param"],
                        "target_kind": target.get("target_kind"),
                        "target_device": target["graph_device"],
                        "unit": target.get("unit", "rad"),
                        "controller_gain": target.get("controller_gain", 1.0),
                        "controller_offset": target.get("controller_offset", 0.0),
                        "computation_delay_s": target.get("computation_delay_s", 0.0),
                        "driver_delay_s": target.get("driver_delay_s", 0.0),
                        "control_delay_s": target.get("control_delay_s", 0.0),
                        "hold": target.get("hold", "slot_hold"),
                    }
                )

    # Capabilities are separate and explicit; successful validation never
    # implies execution is wired when it is not.
    has_chains = bool(receiver_chains)
    has_controls = bool(control_targets)
    any_quantized = any("adc" in chain for chain in receiver_chains.values())
    bound_target_ids = {str(b.get("binding_id")) for b in window_bindings}
    required_target_ids = {str(t.get("binding_id")) for t in control_targets}
    has_event_hold = any(t.get("hold") == "event_hold" for t in control_targets)
    targets_supported = all(
        t.get("target_kind") == "phase"
        and t.get("param") == "theta"
        and t.get("hold", "slot_hold") in {"slot_hold", "event_hold"}
        and (t.get("hold", "slot_hold") == "event_hold" or not bool(t.get("sub_slot", False)))
        for t in control_targets
    )
    all_targets_have_windows = bool(required_target_ids) and required_target_ids <= bound_target_ids
    control_wired = has_controls and targets_supported and all_targets_have_windows
    if control_wired and has_event_hold:
        control_reason = (
            "槽内事件保持（event_hold）已接入调度："
            "早窗交付后按物理时刻分段作用于同槽或后续槽 phase.theta"
        )
    elif control_wired:
        control_reason = (
            "整槽窗口控制已接入执行调度：公开窗值经增益/偏置生成 phase.theta 增量并在目标槽保持"
        )
    elif not has_controls:
        control_reason = "未声明显式控制绑定（未接入执行调度）"
    elif not targets_supported:
        control_reason = "控制目标不是首版支持的 phase.theta 整槽保持（未接入执行调度）"
    else:
        control_reason = "控制目标缺少显式窗口来源绑定（未接入执行调度）"
    control_cap_entry: dict[str, Any] = {
        "available": control_wired,
        "reason": control_reason,
        "alternatives": [
            "保留窗口只读交付，等待受控调度接入",
            "在信号图中显式绑定窗口来源与目标参数",
        ],
    }
    if has_event_hold and control_wired:
        control_cap_entry["subslot"] = True
        control_cap_entry["hold_mode"] = "event_hold"
    capabilities: dict[str, dict[str, Any]] = {
        "readout": {
            "available": has_chains,
            "reason": "展开接收链可复用现有接收模型与积分窗"
            if has_chains
            else "信号图未绑定任何光学接收链",
            "alternatives": ["在混频器上绑定物理探测器叶并连接完整接收链"],
        },
        "engineering_window_control": control_cap_entry,
        "visible_posterior": {
            "available": has_chains and not any_quantized,
            "reason": (
                "量化 ADC 窗口不得作为精确高斯后验，仅输出采样记录"
                if has_chains and any_quantized
                else (
                    "线性高斯可见后验可用（需准备阶段确认标定）"
                    if has_chains
                    else "缺少接收链，无可见后验"
                )
            ),
            "alternatives": [
                "使用标定后的采样记录与无效标记",
                "去除 ADC 或新增有效标定后再评估后验",
            ],
        },
    }
    components = {
        "devices_bytes": len(flat) * 256,
        "connections_bytes": len(connections) * 160,
        "bindings_bytes": len(flat_bindings) * 128,
        "chains_bytes": len(receiver_chains) * 512,
        "windows_bytes": len(windows) * 96,
        "controls_bytes": len(control_targets) * 192,
    }
    budget: dict[str, Any] = {
        "devices": len(flat),
        "connections": len(connections),
        "bindings": len(flat_bindings),
        "receiver_chains": len(receiver_chains),
        "windows": len(windows),
        "control_targets": len(control_targets),
        "components": components,
        "estimated_bytes": sum(components.values()),
    }
    bindings_resolved = tuple(
        {
            "id": fb.binding.id,
            "graph_device": fb.binding.device,
            "graph_port": fb.binding.port,
            "resolved_device": ".".join(fb.device_path),
            "resolved_port": fb.port,
            "physical_instance": _resolve_alias(fb.physical_instance, bindings),
            "physical_port": fb.physical_port,
        }
        for fb in flat_bindings
    )
    assumptions = (
        "合成参数，仅用于软件验证（无实测数据时）",
        "信号图只引用原物理叶，不复制光学拓扑",
        "未知依赖按可能直通处理，严格正延时打断瞬时环",
    )
    fp_payload = {
        "graph_fingerprint": parsed.fingerprint,
        "receiver_chains": receiver_chains,
        "windows": windows,
        "lo": lo,
        "window_sources": window_sources,
        "control_targets": control_targets,
        "bindings": list(bindings_resolved),
        "physical_leaf_paths": physical_leaf_paths,
        "order": list(order),
        "window_control_bindings": window_bindings,
    }
    fingerprint = _hash_payload(fp_payload)
    return SignalPlan(
        graph=parsed,
        receiver_chains=receiver_chains,
        windows=tuple(copy.deepcopy(w) for w in windows),
        lo=lo,
        window_sources=tuple(copy.deepcopy(w) for w in window_sources),
        control_targets=control_targets,
        dependencies=tuple(dependencies),
        order=order,
        bindings_resolved=bindings_resolved,
        physical_leaf_paths=physical_leaf_paths,
        budget=budget,
        capabilities=capabilities,
        diagnostics=tuple(diagnostics),
        assumptions=assumptions,
        delay_breaks_cycles=delay_breaks,
        fingerprint=fingerprint,
        window_control_bindings=tuple(copy.deepcopy(b) for b in window_bindings),
    )


def fold_signal_graph(
    graph: SignalGraph | Mapping[str, Any],
    optical_plan: Any,
    base_engineering: Mapping[str, Any] | None = None,
    *,
    bindings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fold an expanded signal graph back into shortcut engineering fields.

    Returns an ``engineering_v1`` mapping containing compiled receiver chains,
    windows and the base LO/time base so the folded project can be rerun
    through the original path.
    """
    plan = compile_signal_graph(graph, optical_plan, bindings)
    base = copy.deepcopy(dict(base_engineering or {}))
    base["version"] = base.get("version", "engineering_v1")
    if base["version"] not in {"engineering_v1", "engineering_v2"}:
        base["version"] = "engineering_v1"
    if base.get("version") == "engineering_v2":
        base["version"] = "engineering_v1"
    existing = dict(base.get("receivers") or {})
    overlap = sorted(set(existing) & set(plan.receiver_chains))
    if overlap:
        from cvsim.tdm.engineering import EngineeringError

        raise EngineeringError(
            f"折叠时信号图与旧快捷配置重复定义物理接收链 {overlap}",
            code="duplicate_chain_definition",
            location="engineering.receivers",
        )
    existing.update(copy.deepcopy(plan.receiver_chains))
    base["receivers"] = existing
    if plan.windows:
        base["windows"] = [copy.deepcopy(w) for w in plan.windows]
    return base
