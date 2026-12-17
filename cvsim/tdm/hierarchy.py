"""Hierarchy flattening, boundary dependencies and bidirectional source map.

A :class:`~cvsim.tdm.project_io.ProjectDesign` is expanded to a flat
``optical_network_v1`` :class:`NetworkDesign` that the P3 compiler/runtime can
execute unchanged.  Layout, display names and fold state never participate in
the physical plan; leaf physical identities are stable IDs stored on each
composite instance and are never temporary path strings.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from cvsim.tdm import component_models
from cvsim.tdm.catalog import device_catalog
from cvsim.tdm.network_io import NetworkDesign, parse_design
from cvsim.tdm.project_io import (
    CompositeDefinition,
    ProjectDesign,
    ProjectFlattenError,
    _thaw,
    parse_project,
    project_draft_issues,
)

__all__ = [
    "BoundaryDependency",
    "FlatProject",
    "SourceMap",
    "flatten_project",
    "prepare_boundary_dependencies",
]


@dataclass
class SourceMap:
    """Bidirectional mapping between flat physical identities and original leaves."""

    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    origins: dict[str, list[str]] = field(default_factory=dict)
    connections: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    ports: dict[str, dict[str, Any]] = field(default_factory=dict)
    component_instances: dict[str, dict[str, Any]] = field(default_factory=dict)

    def origin_key(self, definition_stack: Sequence[tuple[str, int]], leaf_id: str) -> str:
        stack = ";".join(f"{did}@{ver}" for did, ver in definition_stack) or "root"
        return f"{stack}:{leaf_id}"

    def register_leaf(
        self,
        physical_id: str,
        *,
        path: tuple[str, ...],
        definition_stack: tuple[tuple[str, int], ...],
        original_leaf_id: str,
        kind: str,
        model_path: tuple[str, ...],
    ) -> None:
        self.events[physical_id] = {
            "physical_id": physical_id,
            "path": list(path),
            "path_label": "/".join(path),
            "definition_stack": [[did, ver] for did, ver in definition_stack],
            "original_leaf_id": original_leaf_id,
            "kind": kind,
            "component_path": list(model_path),
        }
        key = self.origin_key(definition_stack, original_leaf_id)
        self.origins.setdefault(key, []).append(physical_id)
        # Also index by bare original leaf id for convenient reverse lookup.
        self.origins.setdefault(original_leaf_id, [])
        if physical_id not in self.origins[original_leaf_id]:
            self.origins[original_leaf_id].append(physical_id)

    def register_connection(
        self,
        flat_id: str,
        *,
        origin_id: str,
        path: tuple[str, ...],
        definition_stack: tuple[tuple[str, int], ...],
    ) -> None:
        self.connections.setdefault(flat_id, []).append(
            {
                "origin_id": origin_id,
                "path": list(path),
                "definition_stack": [[did, ver] for did, ver in definition_stack],
            }
        )

    def trace_event(self, physical_id: str) -> dict[str, Any] | None:
        return self.events.get(physical_id)

    def flat_ids_for_origin(
        self, leaf_id: str, definition_stack: Sequence[tuple[str, int]] | None = None
    ) -> list[str]:
        if definition_stack is not None:
            return list(self.origins.get(self.origin_key(definition_stack, leaf_id), []))
        return list(self.origins.get(leaf_id, []))

    def to_dict(self) -> dict[str, Any]:
        return {
            "events": copy.deepcopy(self.events),
            "origins": copy.deepcopy(self.origins),
            "connections": copy.deepcopy(self.connections),
            "ports": copy.deepcopy(self.ports),
            "component_instances": copy.deepcopy(self.component_instances),
        }


@dataclass(frozen=True)
class BoundaryDependency:
    """Reachability and earliest causal delay between two boundary ports."""

    instance_path: str
    definition_id: str
    definition_version: int
    input_port: str
    output_port: str
    direct: bool
    earliest_delay_slots: int
    paths: tuple[dict[str, Any], ...]


@dataclass
class FlatProject:
    """Result of :func:`flatten_project`."""

    design: NetworkDesign
    source_map: SourceMap
    port_dependencies: tuple[BoundaryDependency, ...]
    parameter_sources: list[dict[str, Any]]
    model_choices: dict[str, dict[str, Any]]
    diagnostics: list[dict[str, Any]]
    expansion: dict[str, int]

    def dependency_records(self) -> list[dict[str, Any]]:
        return [
            {
                "instance_path": item.instance_path,
                "definition_id": item.definition_id,
                "definition_version": item.definition_version,
                "input_port": item.input_port,
                "output_port": item.output_port,
                "direct": item.direct,
                "earliest_delay_slots": item.earliest_delay_slots,
                "paths": [dict(path) for path in item.paths],
            }
            for item in self.port_dependencies
        ]


def _project_or_parse(project: ProjectDesign | Mapping[str, Any]) -> ProjectDesign:
    if isinstance(project, ProjectDesign):
        return project
    return parse_project(project)


def _convert_value(value: Any, conversion: Mapping[str, Any]) -> Any:
    kind = conversion.get("kind", "identity")
    if kind == "identity":
        return value
    if isinstance(value, (list, tuple)):
        raise ProjectFlattenError(
            "invalid_parameter_type",
            "具名换算只支持标量参数",
            details={"conversion": dict(conversion)},
        )
    number = float(value)
    if kind == "db_to_transmissivity":
        return 10.0 ** (-number / 10.0)
    if kind == "deg_to_rad":
        return math.radians(number)
    if kind == "rad_to_deg":
        return math.degrees(number)
    raise ProjectFlattenError(
        "unsupported_conversion",
        f"不支持的具名换算 {kind!r}",
        details={"conversion": dict(conversion)},
    )


class _Expander:
    def __init__(
        self,
        project: ProjectDesign,
        *,
        overrides: Mapping[str, Any] | None,
        model_choices: Mapping[str, Any] | None,
    ) -> None:
        self.project = project
        self.defs: dict[tuple[str, int], CompositeDefinition] = project.definition_map()
        self.catalog = cast(
            Mapping[str, Mapping[str, Any]],
            device_catalog()["devices"],
        )
        self.overrides = overrides or {}
        self.model_choices = model_choices or {}
        self.source_map = SourceMap()
        self.flat_instances: list[dict[str, Any]] = []
        self.flat_connections: list[dict[str, Any]] = []
        self.param_overrides: dict[tuple[str, ...], dict[str, Any]] = {}
        self.param_override_sources: dict[tuple[str, ...], dict[str, dict[str, Any]]] = {}
        self.parameter_sources: list[dict[str, Any]] = []
        self.model_decisions: dict[str, dict[str, Any]] = {}
        self.diagnostics: list[dict[str, Any]] = []
        self.component_records: list[dict[str, Any]] = []
        self._used_conn_ids: set[str] = set()
        self._used_physical_ids: set[str] = set(self._collect_explicit_root_ids())

    def _collect_explicit_root_ids(self) -> set[str]:
        out: set[str] = set()
        for inst in self.project.instances:
            if inst["kind"] != "component":
                out.add(str(inst["id"]))
        return out

    # ------------------------------------------------------------------
    def _override_key(
        self, path: tuple[str, ...], scope_paths: Sequence[tuple[str, ...]]
    ) -> dict[str, Any]:
        """Find flatten overrides matching an instance path (dotted/tuple/id)."""

        candidates = {
            ".".join(path),
            "/".join(path),
            path[-1] if path else "",
        }
        candidates.update(".".join(prefix) for prefix in scope_paths)
        for key in candidates:
            if key and key in self.overrides:
                value = self.overrides[key]
                if isinstance(value, Mapping):
                    return dict(value)
        return {}

    def _distribute_overrides(self, path: tuple[str, ...]) -> None:
        """Move flattened user overrides into absolute field overrides."""

        if not self.overrides:
            return
        keys = [k for k in self.overrides if isinstance(k, str) and k == ".".join(path)]
        for key in keys:
            value = self.overrides[key]
            if not isinstance(value, Mapping):
                raise ProjectFlattenError(
                    "invalid_override",
                    f"覆盖项 {key!r} 必须是参数对象",
                    details={"override": key},
                )
            self.param_overrides.setdefault(path, {}).update(dict(value))
            self.param_override_sources.setdefault(path, {})
            for name in value:
                self.param_override_sources[path][str(name)] = {
                    "source": "flatten_override",
                }

    def _apply_binding(
        self,
        *,
        prefix: tuple[str, ...],
        definition: CompositeDefinition,
        binding: Mapping[str, Any],
        value: Any,
        definition_path: tuple[str, ...],
    ) -> None:
        converted = _convert_value(value, cast(Mapping[str, Any], binding["conversion"]))
        target = binding["target"]
        target_path = prefix + tuple(str(p) for p in target["path"])
        field_name = str(target["field"])
        self.param_overrides.setdefault(target_path, {})[field_name] = converted
        self.param_override_sources.setdefault(target_path, {})[field_name] = {
            "source": "parameter_binding",
            "definition_id": definition.definition_id,
            "definition_version": definition.version,
            "parameter": binding["name"],
            "unit": binding["unit"],
            "conversion": dict(binding["conversion"]),
            "path": ".".join(definition_path),
        }

    # ------------------------------------------------------------------
    def _resolve_endpoint(
        self,
        scope_endpoints: Mapping[str, dict[str, Any]],
        instance_id: str,
        port_name: str | None,
        *,
        path: tuple[str, ...],
        require_signal: str | None = None,
    ) -> tuple[str, str]:
        entry = scope_endpoints.get(instance_id)
        if entry is None:
            raise ProjectFlattenError(
                "unknown_reference",
                f"引用指向不存在的实例 {instance_id!r}（路径 {'/'.join(path)}）",
                details={"instance": instance_id, "path": "/".join(path)},
            )
        if entry["kind"] == "leaf":
            if port_name is None or port_name == "":
                ports = [
                    name
                    for name, spec in entry["ports"].items()
                    if spec["direction"] == "out" and spec["signal"] == "classical"
                ]
                if len(ports) != 1:
                    raise ProjectFlattenError(
                        "ambiguous_readout_port",
                        f"实例 {instance_id!r} 的经典输出端口不唯一，必须显式指定 port",
                        details={"instance": instance_id, "path": "/".join(path)},
                    )
                port_name = ports[0]
            spec = entry["ports"].get(port_name)
            if spec is None:
                raise ProjectFlattenError(
                    "unknown_reference",
                    f"实例 {instance_id!r} 没有端口 {port_name!r}",
                    details={"instance": instance_id, "port": port_name, "path": "/".join(path)},
                )
            if require_signal is not None and spec["signal"] != require_signal:
                raise ProjectFlattenError(
                    "signal_type_mismatch",
                    f"实例 {instance_id}.{port_name} 信号类型不是 {require_signal}",
                    details={"instance": instance_id, "port": port_name, "path": "/".join(path)},
                )
            return str(entry["physical_id"]), str(port_name)
        # component port
        port_entry = entry["ports"].get(port_name) if port_name is not None else None
        if port_entry is None:
            raise ProjectFlattenError(
                "unknown_reference",
                f"组合实例 {instance_id!r} 没有外部端口 {port_name!r}",
                details={"instance": instance_id, "port": port_name, "path": "/".join(path)},
            )
        if require_signal is not None and port_entry.get("signal") != require_signal:
            raise ProjectFlattenError(
                "signal_type_mismatch",
                f"组合实例 {instance_id}.{port_name} 信号类型不是 {require_signal}",
                details={"instance": instance_id, "port": port_name, "path": "/".join(path)},
            )
        return str(port_entry["physical_id"]), str(port_entry["leaf_port"])

    def _resolve_readout_ref(
        self,
        ref: Mapping[str, Any],
        scope_endpoints: Mapping[str, dict[str, Any]],
        *,
        path: tuple[str, ...],
    ) -> dict[str, Any]:
        source_id = str(ref["instance"])
        port_name = ref.get("port")
        pid, leaf_port = self._resolve_endpoint(
            scope_endpoints,
            source_id,
            port_name if isinstance(port_name, str) and port_name else None,
            path=path,
            require_signal="classical",
        )
        out = dict(_thaw(_freeze_light(ref)))
        out["instance"] = pid
        out["port"] = leaf_port
        return out

    def _rewrite_params(
        self,
        kind: str,
        params: Mapping[str, Any],
        scope_endpoints: Mapping[str, dict[str, Any]],
        *,
        path: tuple[str, ...],
    ) -> dict[str, Any]:
        specs = self.catalog[kind].get("params", {})
        out: dict[str, Any] = {}
        for key, value in params.items():
            if (
                isinstance(value, Mapping)
                and "$readout" in value
                and isinstance(value["$readout"], Mapping)
            ):
                out[key] = {
                    "$readout": self._resolve_readout_ref(
                        value["$readout"], scope_endpoints, path=path
                    )
                }
                continue
            out[key] = _thaw(_freeze_light(value))
        # Readout refs bound to parameters outside the declared spec are invalid;
        # parse_design / compile_network will report them with field paths.
        del specs
        return out

    # ------------------------------------------------------------------
    def expand_root(self) -> None:
        project = self.project
        scope_endpoints: dict[str, dict[str, Any]] = {}
        base_path: tuple[str, ...] = ()
        self._distribute_overrides(base_path)
        raw_instances = [_thaw(inst) for inst in project.instances]
        # Root connections are expanded after every instance has a resolution.
        for inst in project.instances:
            inst_id = str(inst["id"])
            inst_path = base_path + (inst_id,)
            if inst["kind"] == "component":
                scope_endpoints[inst_id] = self._expand_component(
                    inst, inst_path, scope_path=base_path
                )
            else:
                scope_endpoints[inst_id] = self._expand_leaf(
                    inst,
                    inst_path,
                    definition_stack=(),
                    scope_endpoints=None,
                    scope_path=base_path,
                    forced_params=None,
                    param_sources=None,
                )
        root_leaf_ids = {
            str(inst["id"]): str(inst["id"])
            for inst in project.instances
            if inst["kind"] != "component"
        }
        if root_leaf_ids:
            self._rewrite_scope_readouts(
                base_path,
                definition_stack=(),
                scope_endpoints=scope_endpoints,
                leaf_paths={
                    str(inst["id"]): (str(inst["id"]),)
                    for inst in project.instances
                    if inst["kind"] != "component"
                },
                physical_ids=root_leaf_ids,
            )
        for conn in project.connections:
            self._emit_connection(
                conn,
                scope_endpoints,
                path=base_path,
                definition_stack=(),
                scope_path=base_path,
            )
        self._root_scope_endpoints = scope_endpoints
        del raw_instances

    def _expand_leaf(
        self,
        inst: Mapping[str, Any],
        abs_path: tuple[str, ...],
        *,
        definition_stack: tuple[tuple[str, int], ...],
        scope_endpoints: Mapping[str, dict[str, Any]] | None,
        scope_path: tuple[str, ...],
        forced_params: Mapping[str, Any] | None,
        param_sources: Mapping[str, Mapping[str, Any]] | None,
    ) -> dict[str, Any]:
        kind = str(inst["kind"])
        if definition_stack:
            # Inside a definition the physical id comes from the instance
            # physical_map; fall back to a deterministic definition-local id.
            physical_id = str(
                (inst.get("_physical_id") if isinstance(inst, Mapping) else None) or inst["id"]
            )
        else:
            physical_id = str(inst["id"])
        # Ensure global uniqueness for fallback ids.
        if physical_id not in self._used_physical_ids:
            self._used_physical_ids.add(physical_id)
        elif definition_stack:
            base = physical_id
            n = 2
            while physical_id in self._used_physical_ids:
                physical_id = f"{base}_{n}"
                n += 1
            self._used_physical_ids.add(physical_id)
        raw_params: dict[str, Any] = copy.deepcopy(_thaw(_freeze_light(inst.get("params", {}))))
        overrides = self.param_overrides.get(abs_path, {})
        override_sources = self.param_override_sources.get(abs_path, {})
        leaf_source_kind = "definition_internal" if definition_stack else "leaf_literal"
        fields_meta: dict[str, dict[str, Any]] = {}
        for key in raw_params:
            fields_meta[key] = {"source": leaf_source_kind}
        for key, value in overrides.items():
            raw_params[key] = _thaw(_freeze_light(value))
            meta = override_sources.get(str(key), {"source": "parameter_binding"})
            fields_meta[str(key)] = dict(meta)
        if forced_params:
            for key, value in forced_params.items():
                raw_params[key] = _thaw(_freeze_light(value))
                forced_meta = (param_sources or {}).get(
                    str(key), {"source": "parameter_binding"}
                )
                fields_meta[key] = dict(forced_meta)
        if scope_endpoints is not None:
            params = self._rewrite_params(kind, raw_params, scope_endpoints, path=abs_path)
        else:
            params = raw_params
        # Record effective parameter sources for evidence/UI.
        param_defs = self.catalog.get(kind, {}).get("params", {})
        for key, value in params.items():
            spec = param_defs.get(key, {})
            meta = fields_meta.get(key, {"source": leaf_source_kind})
            self.parameter_sources.append(
                {
                    "physical_id": physical_id,
                    "path": list(abs_path),
                    "field": key,
                    "value": _json_value(value),
                    "unit": spec.get("unit"),
                    "type": spec.get("type"),
                    "source": meta.get("source", leaf_source_kind),
                    "definition_id": meta.get("definition_id"),
                    "definition_version": meta.get("definition_version"),
                    "parameter": meta.get("parameter"),
                    "conversion": meta.get("conversion"),
                    "binding_path": meta.get("path"),
                }
            )
        flat = {
            "id": physical_id,
            "kind": kind,
            "version": int(inst.get("version", 1)),
            "basis": str(inst.get("basis", "discrete_orthogonal")),
            "params": params,
        }
        self.flat_instances.append(flat)
        self.source_map.register_leaf(
            physical_id,
            path=abs_path,
            definition_stack=definition_stack,
            original_leaf_id=str(inst["id"]),
            kind=kind,
            model_path=abs_path[:-1],
        )
        ports: dict[str, dict[str, Any]] = {}
        for spec in self.catalog[kind]["ports"]:
            ports[str(spec["name"])] = {
                "direction": spec["direction"],
                "signal": spec["signal"],
                "basis": spec.get("basis_required")
                and str(inst.get("basis", "discrete_orthogonal"))
                or None,
            }
        return {
            "kind": "leaf",
            "physical_id": physical_id,
            "ports": ports,
            "leaf_ports": _leaf_ports(kind),
        }

    def _expand_component(
        self,
        inst: Mapping[str, Any],
        abs_path: tuple[str, ...],
        *,
        scope_path: tuple[str, ...],
        forced_external: Mapping[str, Any] | None = None,
        forced_sources: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        definition_id = str(inst["definition_id"])
        version = int(inst["definition_version"])
        definition = self.defs[(definition_id, version)]
        dotted = ".".join(abs_path)
        self._distribute_overrides(abs_path)
        # Compute effective external parameter values.
        values: dict[str, Any] = {}
        value_sources: dict[str, dict[str, Any]] = {}
        for binding in definition.parameters:
            name = str(binding["name"])
            if "default" in binding:
                values[name] = binding["default"]
                value_sources[name] = {"source": "definition_default"}
        for name, value in inst.get("params", {}).items():
            values[str(name)] = value
            value_sources[str(name)] = {"source": "instance_override"}
        if forced_external:
            for name, value in forced_external.items():
                values[str(name)] = value
                value_sources[str(name)] = dict(
                    (forced_sources or {}).get(str(name), {"source": "parameter_binding"})
                )
        direct_override = self.param_overrides.get(abs_path, {})
        direct_sources = self.param_override_sources.get(abs_path, {})
        bindings_by_name = {str(b["name"]): b for b in definition.parameters}
        for name, value in direct_override.items():
            if name in bindings_by_name:
                values[name] = value
                value_sources[name] = dict(direct_sources.get(name, {"source": "flatten_override"}))
        missing = [
            str(binding["name"])
            for binding in definition.parameters
            if str(binding["name"]) not in values
        ]
        if missing:
            raise ProjectFlattenError(
                "unbound_parameters",
                f"组合实例 {dotted} 存在未绑定参数：{', '.join(missing)}",
                details={
                    "unbound": [
                        {"path": f"{dotted}.params.{name}", "parameter": name} for name in missing
                    ]
                },
            )
        # Distribute this component's parameter bindings to internal targets.
        definition_path = (definition_id, str(version))
        for binding in definition.parameters:
            name = str(binding["name"])
            self._apply_binding(
                prefix=abs_path,
                definition=definition,
                binding=binding,
                value=values[name],
                definition_path=definition_path,
            )
            self.param_override_sources.setdefault(
                abs_path + tuple(str(p) for p in binding["target"]["path"]), {}
            )[str(binding["target"]["field"])]["source_detail"] = value_sources.get(name, {})
        # Model resolution.
        requested = str(inst.get("model", "per_device"))
        requests_payload: Any = requested
        requested_override = self.model_choices.get(dotted)
        if requested_override is None:
            requested_override = (
                self.model_choices.get(str(inst["id"])) if abs_path == (str(inst["id"]),) else None
            )
        if requested_override is not None:
            if isinstance(requested_override, Mapping):
                requests_payload = dict(requested_override)
                requested = str(
                    requested_override.get("requested_model")
                    or requested_override.get("model")
                    or "per_device"
                )
            else:
                requested = str(requested_override)
                requests_payload = requested
        if requested not in ("per_device", "mzi_equivalent"):
            raise ProjectFlattenError(
                "unsupported_model",
                f"组合实例 {dotted} 请求了不支持的模型 {requested!r}",
                details={"path": dotted, "model": requested},
            )
        decision = component_models.resolve_model(
            definition,
            values,
            requests_payload,
            definition.calibration,
        )
        if requested != "per_device" and not decision.available:
            self.diagnostics.append(
                {
                    "code": "model_unavailable",
                    "message": decision.reason or "请求的等效模型不可用",
                    "path": dotted,
                    "reason": decision.reason,
                }
            )
            raise ProjectFlattenError(
                "model_unavailable",
                f"组合实例 {dotted} 请求模型 {requested} 不可用：{decision.reason}",
                details={
                    "path": dotted,
                    "requested_model": requested,
                    "reason": decision.reason,
                    "model": decision.to_dict(),
                },
            )
        decision_payload = decision.to_dict()
        decision_payload.update(
            {
                "path": dotted,
                "definition_id": definition_id,
                "definition_version": version,
                "requested": requested,
                "effective_params": _json_value(values),
            }
        )
        self.model_decisions[dotted] = decision_payload
        if requested != "per_device" and decision.actual_model == "mzi_equivalent":
            return self._expand_equivalent_mzi(
                inst,
                abs_path,
                definition,
                values,
                decision,
                value_sources,
            )
        # Expand internals per device.
        physical_map = inst.get("physical_map", {})
        if not isinstance(physical_map, Mapping):
            physical_map = {}
        record_start_inst = len(self.flat_instances)
        record_start_conn = len(self.flat_connections)
        scope_endpoints: dict[str, dict[str, Any]] = {}
        for item in definition.instances:
            child_id = str(item["id"])
            child_path = abs_path + (child_id,)
            if item["kind"] == "component":
                child_map = physical_map.get(child_id)
                if not isinstance(child_map, Mapping):
                    child_map = item.get("physical_map", {})
                # Pass the child physical map via a transient shallow copy.
                child_inst = _thaw(item)
                child_inst["physical_map"] = _thaw(_freeze_light(child_map))
                scope_endpoints[child_id] = self._expand_component(
                    child_inst,
                    child_path,
                    scope_path=abs_path,
                )
            else:
                leaf_map_entry = physical_map.get(child_id)
                if isinstance(leaf_map_entry, str) and leaf_map_entry:
                    pid = leaf_map_entry
                else:
                    pid = f"{inst['id']}_{child_id}"
                leaf_inst = _thaw(item)
                leaf_inst["_physical_id"] = pid
                # Reserve physical id before _expand_leaf uniqueness check.
                scope_endpoints[child_id] = self._expand_leaf(
                    leaf_inst,
                    child_path,
                    definition_stack=((definition_id, version),),
                    scope_endpoints=None,
                    scope_path=abs_path,
                    forced_params=None,
                    param_sources=None,
                )
        # Second pass: now endpoints known; rewrite readout refs for leaves and
        # emit internal connections.  Leaf params were created before endpoint
        # resolution, so patch readout refs in place.
        self._rewrite_scope_readouts(
            abs_path,
            definition_stack=((definition_id, version),),
            scope_endpoints=scope_endpoints,
            leaf_paths={
                str(item["id"]): abs_path + (str(item["id"]),)
                for item in definition.instances
                if item["kind"] != "component"
            },
            physical_ids={
                str(item["id"]): scope_endpoints[str(item["id"])]["physical_id"]
                for item in definition.instances
                if item["kind"] != "component"
            },
        )
        for conn in definition.connections:
            self._emit_connection(
                conn,
                scope_endpoints,
                path=abs_path,
                definition_stack=((definition_id, version),),
                scope_path=abs_path,
            )
        port_map: dict[str, dict[str, Any]] = {}
        for port in definition.ports:
            endpoint = port["endpoint"]
            pid, leaf_port = self._resolve_endpoint(
                scope_endpoints,
                str(endpoint[0]),
                str(endpoint[1]),
                path=abs_path,
                require_signal=str(port["signal"]),
            )
            port_entry = {
                "name": str(port["name"]),
                "direction": str(port["direction"]),
                "signal": str(port["signal"]),
                "basis": port.get("basis"),
                "unit": str(port.get("unit", "raw")),
                "physical_id": pid,
                "leaf_port": leaf_port,
                "endpoint_path": list(abs_path + (str(endpoint[0]),)),
            }
            port_map[str(port["name"])] = port_entry
            self.source_map.ports[f"{dotted}.{port['name']}"] = {
                "path": dotted,
                "port": port["name"],
                "direction": port["direction"],
                "signal": port["signal"],
                "physical_id": pid,
                "leaf_port": leaf_port,
                "definition_id": definition_id,
                "definition_version": version,
            }
        leaves_under = [inst_doc["id"] for inst_doc in self.flat_instances[record_start_inst:]]
        connections_under = [
            conn_doc["id"] for conn_doc in self.flat_connections[record_start_conn:]
        ]
        self.component_records.append(
            {
                "instance_path": dotted,
                "abs_path": abs_path,
                "definition_id": definition_id,
                "definition_version": version,
                "definition": definition,
                "port_map": port_map,
                "leaf_ids": leaves_under,
                "connection_ids": connections_under,
            }
        )
        self.source_map.component_instances[dotted] = {
            "path": dotted,
            "definition_id": definition_id,
            "definition_version": version,
            "model_requested": requested,
            "model_actual": decision.actual_model,
            "leaf_ids": leaves_under,
            "ports": {
                name: {
                    "physical_id": value["physical_id"],
                    "leaf_port": value["leaf_port"],
                    "direction": value["direction"],
                    "signal": value["signal"],
                }
                for name, value in port_map.items()
            },
        }
        return {"kind": "component", "ports": port_map}

    def _rewrite_scope_readouts(
        self,
        scope_prefix: tuple[str, ...],
        *,
        definition_stack: tuple[tuple[str, int], ...],
        scope_endpoints: Mapping[str, dict[str, Any]],
        leaf_paths: Mapping[str, tuple[str, ...]],
        physical_ids: Mapping[str, str],
    ) -> None:
        # Patch flat leaf instances whose path lies in this scope.
        for _index, flat in enumerate(self.flat_instances):
            pid = str(flat["id"])
            if pid not in physical_ids.values():
                continue
            kind = str(flat["kind"])
            params = flat["params"]
            if any(isinstance(v, Mapping) and "$readout" in v for v in params.values()):
                flat["params"] = self._rewrite_params(
                    kind, params, scope_endpoints, path=scope_prefix
                )
        # Update parameter_sources values/sources for rewritten refs.
        for record in self.parameter_sources:
            if record.get("physical_id") in physical_ids.values():
                for flat in self.flat_instances:
                    if flat["id"] == record["physical_id"]:
                        record["value"] = _json_value(flat["params"].get(record["field"]))
                        break
        del definition_stack

    def _emit_connection(
        self,
        conn: Mapping[str, Any],
        scope_endpoints: Mapping[str, dict[str, Any]],
        *,
        path: tuple[str, ...],
        definition_stack: tuple[tuple[str, int], ...],
        scope_path: tuple[str, ...],
    ) -> None:
        src = conn["source"]
        dst = conn["target"]
        src_pid, src_port = self._resolve_endpoint(
            scope_endpoints, str(src[0]), str(src[1]), path=path
        )
        dst_pid, dst_port = self._resolve_endpoint(
            scope_endpoints, str(dst[0]), str(dst[1]), path=path
        )
        base = str(conn["id"])
        flat_id = base
        n = 2
        while flat_id in self._used_conn_ids:
            flat_id = f"{base}_{n}"
            n += 1
        self._used_conn_ids.add(flat_id)
        self.flat_connections.append(
            {
                "id": flat_id,
                "source": [src_pid, src_port],
                "target": [dst_pid, dst_port],
            }
        )
        self.source_map.register_connection(
            flat_id,
            origin_id=base,
            path=path,
            definition_stack=definition_stack,
        )
        del scope_path

    # ------------------------------------------------------------------
    def _expand_equivalent_mzi(
        self,
        inst: Mapping[str, Any],
        abs_path: tuple[str, ...],
        definition: CompositeDefinition,
        values: Mapping[str, Any],
        decision: component_models.ModelDecision,
        value_sources: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Emit the equivalent fragment (BS + two output phases)."""

        dotted = ".".join(abs_path)
        if decision.fragment is None:
            raise ProjectFlattenError(
                "model_unavailable",
                f"组合实例 {dotted} 的等效片段缺失",
                details={"path": dotted},
            )
        in_ports = [p for p in definition.ports if p["direction"] == "in"]
        out_ports = [p for p in definition.ports if p["direction"] == "out"]
        if len(in_ports) != 2 or len(out_ports) != 2:
            raise ProjectFlattenError(
                "model_unavailable",
                f"组合实例 {dotted} 不是双端口 MZI",
                details={"path": dotted},
            )
        for port in definition.ports:
            if port["signal"] != "optical":
                raise ProjectFlattenError(
                    "model_unavailable",
                    f"组合实例 {dotted} 的端口不是光学端口",
                    details={"path": dotted},
                )
        base = str(inst["id"])
        bs_id = f"{base}__eq_bs"
        ph0_id = f"{base}__eq_ph0"
        ph1_id = f"{base}__eq_ph1"
        for pid in (bs_id, ph0_id, ph1_id):
            if pid in self._used_physical_ids:
                raise ProjectFlattenError(
                    "duplicate_physical_id",
                    f"等效模型物理身份冲突 {pid!r}",
                    details={"path": dotted, "physical_id": pid},
                )
            self._used_physical_ids.add(pid)
        basis = str(inst.get("basis", "discrete_orthogonal"))
        fragment = decision.fragment
        instances_meta = []
        for local_id, kind, params in (
            (bs_id, "beamsplitter", fragment["beamsplitter"]),
            (ph0_id, "phase", fragment["phase_out0"]),
            (ph1_id, "phase", fragment["phase_out1"]),
        ):
            flat = {
                "id": local_id,
                "kind": kind,
                "version": 1,
                "basis": basis,
                "params": dict(params),
            }
            self.flat_instances.append(flat)
            self.source_map.register_leaf(
                local_id,
                path=abs_path + (kind,),
                definition_stack=((definition.definition_id, definition.version),),
                original_leaf_id="*",
                kind=kind,
                model_path=abs_path[:-1],
            )
            instances_meta.append(flat)
        # Map internal sources: each original definition leaf contributes to
        # the equivalent fragment (many-to-one).
        original_leaves = [
            str(item["id"]) for item in definition.instances if item["kind"] != "component"
        ]
        for flat in instances_meta:
            for leaf in original_leaves:
                key = self.source_map.origin_key(
                    ((definition.definition_id, definition.version),), leaf
                )
                self.source_map.origins.setdefault(key, [])
                if flat["id"] not in self.source_map.origins[key]:
                    self.source_map.origins[key].append(str(flat["id"]))
        for name in ("theta", "phi", "t", "a", "b", "f", "variant"):
            value = decision.decomposition.get(name)
            if value is None:
                continue
            self.parameter_sources.append(
                {
                    "physical_id": bs_id,
                    "path": list(abs_path),
                    "field": name,
                    "value": _json_value(value),
                    "unit": "rad" if name in ("theta", "phi", "t", "a", "b", "f") else None,
                    "type": "real",
                    "source": "equivalent_model",
                    "definition_id": definition.definition_id,
                    "definition_version": definition.version,
                    "parameter": name,
                    "conversion": None,
                    "binding_path": dotted,
                }
            )
        # Internal connections of the equivalent fragment.
        for index, src, dst in (
            (0, [bs_id, "out0"], [ph0_id, "in"]),
            (1, [bs_id, "out1"], [ph1_id, "in"]),
        ):
            conn_id = f"{dotted}__eq_{index}"
            self._used_conn_ids.add(conn_id)
            self.flat_connections.append({"id": conn_id, "source": src, "target": dst})
            self.source_map.register_connection(
                conn_id,
                origin_id="equivalent_mzi",
                path=abs_path,
                definition_stack=((definition.definition_id, definition.version),),
            )
        port_map = {
            str(in_ports[0]["name"]): {
                "name": str(in_ports[0]["name"]),
                "direction": "in",
                "signal": "optical",
                "basis": in_ports[0].get("basis"),
                "unit": str(in_ports[0].get("unit", "raw")),
                "physical_id": bs_id,
                "leaf_port": "in0",
            },
            str(in_ports[1]["name"]): {
                "name": str(in_ports[1]["name"]),
                "direction": "in",
                "signal": "optical",
                "basis": in_ports[1].get("basis"),
                "unit": str(in_ports[1].get("unit", "raw")),
                "physical_id": bs_id,
                "leaf_port": "in1",
            },
            str(out_ports[0]["name"]): {
                "name": str(out_ports[0]["name"]),
                "direction": "out",
                "signal": "optical",
                "basis": out_ports[0].get("basis"),
                "unit": str(out_ports[0].get("unit", "raw")),
                "physical_id": ph0_id,
                "leaf_port": "out",
            },
            str(out_ports[1]["name"]): {
                "name": str(out_ports[1]["name"]),
                "direction": "out",
                "signal": "optical",
                "basis": out_ports[1].get("basis"),
                "unit": str(out_ports[1].get("unit", "raw")),
                "physical_id": ph1_id,
                "leaf_port": "out",
            },
        }
        for port in definition.ports:
            entry = port_map[str(port["name"])]
            self.source_map.ports[f"{dotted}.{port['name']}"] = {
                "path": dotted,
                "port": port["name"],
                "direction": port["direction"],
                "signal": port["signal"],
                "physical_id": entry["physical_id"],
                "leaf_port": entry["leaf_port"],
                "definition_id": definition.definition_id,
                "definition_version": definition.version,
                "equivalent": True,
            }
        self.component_records.append(
            {
                "instance_path": dotted,
                "abs_path": abs_path,
                "definition_id": definition.definition_id,
                "definition_version": definition.version,
                "definition": definition,
                "port_map": port_map,
                "leaf_ids": [bs_id, ph0_id, ph1_id],
                "connection_ids": [f"{dotted}__eq_0", f"{dotted}__eq_1"],
                "equivalent": True,
            }
        )
        self.source_map.component_instances[dotted] = {
            "path": dotted,
            "definition_id": definition.definition_id,
            "definition_version": definition.version,
            "model_requested": "mzi_equivalent",
            "model_actual": decision.actual_model,
            "equivalent": True,
            "leaf_ids": [bs_id, ph0_id, ph1_id],
            "ports": {
                name: {
                    "physical_id": value["physical_id"],
                    "leaf_port": value["leaf_port"],
                    "direction": value["direction"],
                    "signal": value["signal"],
                }
                for name, value in port_map.items()
            },
        }
        del values, value_sources
        return {"kind": "component", "ports": port_map}

    # ------------------------------------------------------------------
    def rewrite_observations(self) -> dict[str, Any]:
        observations = copy.deepcopy(_thaw(self.project.observations))
        scope = getattr(self, "_root_scope_endpoints", {})
        for target in observations.get("targets", []):
            for term in target.get("terms", []):
                instance_id = str(term["instance"])
                port_name = term.get("port")
                if port_name in (None, ""):
                    port_name = "out"
                entry = scope.get(instance_id)
                if entry is None:
                    raise ProjectFlattenError(
                        "invalid_observations",
                        f"观测项引用了不存在的实例 {instance_id!r}",
                        details={"instance": instance_id},
                    )
                if entry["kind"] == "component":
                    # Try explicit port; if "out" is not a definition port but
                    # the component exposes exactly one classical output, use it.
                    port_entry = entry["ports"].get(str(port_name))
                    if port_entry is None:
                        candidates = [
                            name
                            for name, spec in entry["ports"].items()
                            if spec.get("signal") == "classical" and spec.get("direction") == "out"
                        ]
                        if len(candidates) == 1:
                            port_name = candidates[0]
                            port_entry = entry["ports"][port_name]
                    if port_entry is None:
                        raise ProjectFlattenError(
                            "invalid_observations",
                            f"组合实例 {instance_id!r} 没有端口 {port_name!r}",
                            details={"instance": instance_id, "port": port_name},
                        )
                    pid, leaf_port = self._resolve_endpoint(
                        scope,
                        instance_id,
                        str(port_name),
                        path=(),
                        require_signal="classical",
                    )
                else:
                    pid, leaf_port = self._resolve_endpoint(
                        scope,
                        instance_id,
                        str(port_name),
                        path=(),
                    )
                term["instance"] = pid
                term["port"] = leaf_port
        xingqi = observations.get("xingqi")
        if isinstance(xingqi, Mapping) and isinstance(xingqi.get("roles"), Mapping):
            roles = dict(xingqi["roles"])
            new_roles: dict[str, Any] = {}
            for letter, value in roles.items():
                if value is None:
                    new_roles[letter] = None
                    continue
                instance_id = str(value)
                entry = scope.get(instance_id)
                if entry is None:
                    raise ProjectFlattenError(
                        "xingqi_binding",
                        f"角色 {letter} 绑定了不存在的实例 {instance_id!r}",
                        details={"instance": instance_id},
                    )
                if entry["kind"] == "component":
                    candidates = [
                        name
                        for name, spec in entry["ports"].items()
                        if spec.get("signal") == "classical" and spec.get("direction") == "out"
                    ]
                    if len(candidates) != 1:
                        raise ProjectFlattenError(
                            "xingqi_binding",
                            f"角色 {letter} 的组合实例 {instance_id!r} 经典输出不唯一",
                            details={"instance": instance_id},
                        )
                    pid, _leaf_port = self._resolve_endpoint(
                        scope,
                        instance_id,
                        candidates[0],
                        path=(),
                        require_signal="classical",
                    )
                else:
                    pid = str(entry["physical_id"])
                new_roles[str(letter)] = pid
            observations["xingqi"] = {**dict(xingqi), "roles": new_roles}
        return dict(observations)

    def build_flat_design(self) -> NetworkDesign:
        project = self.project
        layout = copy.deepcopy(_thaw(project.layout))
        # Layout stays display-only; remap root node positions onto physical
        # ids where straightforward so canvas rendering still has positions.
        node_map = layout.get("nodes", {})
        new_nodes: dict[str, Any] = {}
        for inst in project.instances:
            inst_id = str(inst["id"])
            if inst["kind"] == "component":
                record = self.source_map.component_instances.get(inst_id)
                leaf_ids = record.get("leaf_ids", []) if record else []
                base_node = node_map.get(inst_id, {"name": inst_id, "x": 0, "y": 0})
                for leaf_index, leaf_id in enumerate(leaf_ids):
                    new_nodes[leaf_id] = {
                        "name": f"{leaf_id}",
                        "x": float(base_node.get("x", 0)) + leaf_index * 40,
                        "y": float(base_node.get("y", 0)),
                    }
            elif inst_id in node_map:
                new_nodes[inst_id] = copy.deepcopy(node_map[inst_id])
        layout["nodes"] = new_nodes
        wire_ids = {c["id"] for c in self.flat_connections}
        layout["wires"] = {
            key: value for key, value in layout.get("wires", {}).items() if key in wire_ids
        }
        observations = self.rewrite_observations()
        raw = {
            "schema": "optical_network_v1",
            "design_id": project.design_id,
            "revision": project.revision,
            "library_version": project.library_version,
            "network": {
                "clock_period_s": project.clock_period_s,
                "bases": _thaw(project.bases),
                "instances": [
                    {k: v for k, v in item.items() if not k.startswith("_")}
                    for item in self.flat_instances
                ],
                "connections": self.flat_connections,
                "external_ports": [],
            },
            "layout": layout,
            "observations": observations,
            "run_defaults": _thaw(project.run_defaults),
        }
        return parse_design(raw)


def _freeze_light(value: Any) -> Any:
    """Light copy helper for already-validated project data."""

    if isinstance(value, Mapping):
        return {str(k): _freeze_light(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_freeze_light(v) for v in value]
    if isinstance(value, list):
        return [_freeze_light(v) for v in value]
    return value


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(v) for v in value]
    return value


def _leaf_ports(kind: str) -> tuple[str, ...]:
    catalog_ports = {
        "vacuum": ("out",),
        "coherent": ("out",),
        "squeezed": ("out",),
        "beamsplitter": ("in0", "in1", "out0", "out1"),
        "phase": ("in", "out"),
        "displace": ("in", "out"),
        "loss": ("in", "out"),
        "delay": ("in", "out"),
        "homodyne": ("in", "out"),
        "heterodyne": ("in", "out"),
        "keep": ("in",),
        "discard": ("in",),
    }
    return catalog_ports.get(kind, ())


# ----------------------------------------------------------------------
# Boundary dependency computation
# ----------------------------------------------------------------------


def _leaf_direct_pairs(kind: str) -> list[tuple[str, str]]:
    ports = _leaf_ports(kind)
    inputs = [p for p in ports if p.startswith("in") or p in ("in",)]
    outputs = [p for p in ports if p.startswith("out") or p == "out"]
    if kind in ("vacuum", "coherent", "squeezed"):
        return []
    if kind == "beamsplitter":
        return [(i, o) for i in ("in0", "in1") for o in ("out0", "out1")]
    if kind in ("phase", "displace", "loss"):
        return [("in", "out")]
    if kind in ("homodyne", "heterodyne"):
        return [("in", "out")]
    if kind in ("keep", "discard", "delay"):
        return []
    del inputs, outputs
    return []


def _compute_dependencies(
    record: Mapping[str, Any],
    instances_by_id: Mapping[str, Mapping[str, Any]],
    connections: Sequence[Mapping[str, Any]],
) -> list[BoundaryDependency]:
    definition: CompositeDefinition = record["definition"]
    abs_path: tuple[str, ...] = record["abs_path"]
    prefix = "/".join(abs_path)
    leaf_ids = set(record["leaf_ids"])
    conn_ids = set(record["connection_ids"])
    # Graph over physical endpoint nodes (instance_id, port_name).
    adjacency: dict[tuple[str, str], list[tuple[tuple[str, str], int, bool, str]]] = {}
    # Device instantaneous/time edges.
    for leaf_id in leaf_ids:
        inst = instances_by_id.get(leaf_id)
        if inst is None:
            continue
        kind = str(inst["kind"])
        if kind == "delay":
            d = int(inst.get("params", {}).get("d", 1))
            adjacency.setdefault((leaf_id, "in"), []).append(
                ((leaf_id, "out"), d, False, f"{leaf_id}:delay({d})")
            )
            continue
        for in_port, out_port in _leaf_direct_pairs(kind):
            adjacency.setdefault((leaf_id, in_port), []).append(
                ((leaf_id, out_port), 0, True, leaf_id)
            )
    # Connection edges: output endpoint -> input endpoint.
    for conn in connections:
        if conn["id"] not in conn_ids:
            continue
        src = (str(conn["source"][0]), str(conn["source"][1]))
        dst = (str(conn["target"][0]), str(conn["target"][1]))
        if src[0] in leaf_ids and dst[0] in leaf_ids:
            adjacency.setdefault(src, []).append((dst, 0, True, str(conn["id"])))
    in_ports = [p for p in definition.ports if p["direction"] == "in"]
    out_ports = [p for p in definition.ports if p["direction"] == "out"]
    port_map: Mapping[str, Mapping[str, Any]] = record["port_map"]
    result: list[BoundaryDependency] = []
    for in_spec in in_ports:
        in_entry = port_map.get(str(in_spec["name"]))
        if in_entry is None:
            continue
        start = (str(in_entry["physical_id"]), str(in_entry["leaf_port"]))
        for out_spec in out_ports:
            out_entry = port_map.get(str(out_spec["name"]))
            if out_entry is None:
                continue
            goal = (str(out_entry["physical_id"]), str(out_entry["leaf_port"]))
            seen_delays: dict[int, dict[str, Any]] = {}

            def dfs(
                node: tuple[str, str],
                delay_total: int,
                direct_flag: bool,
                visited: set[tuple[str, str]],
                labels: list[str],
                *,
                goal: tuple[str, str] = goal,
                seen_delays: dict[int, dict[str, Any]] = seen_delays,
            ) -> None:
                if len(labels) > 64:
                    return
                if node == goal:
                    existing = seen_delays.get(delay_total)
                    candidate = {
                        "delay_slots": int(delay_total),
                        "direct": bool(direct_flag),
                        "path": list(labels),
                    }
                    if existing is None or (candidate["direct"] and not existing["direct"]):
                        seen_delays[delay_total] = candidate
                    return
                for nxt, weight, direct_edge, label in adjacency.get(node, []):
                    if nxt in visited:
                        continue
                    visited.add(nxt)
                    dfs(
                        nxt,
                        delay_total + weight,
                        direct_flag and direct_edge,
                        visited,
                        labels + [label],
                    )
                    visited.remove(nxt)

            dfs(start, 0, True, {start}, [])
            paths = [seen_delays[key] for key in sorted(seen_delays)]
            if paths:
                delays = [item["delay_slots"] for item in paths]
                direct = any(item["direct"] for item in paths if item["delay_slots"] == 0)
                earliest = min(delays)
            else:
                direct = False
                earliest = -1
            result.append(
                BoundaryDependency(
                    instance_path=prefix,
                    definition_id=definition.definition_id,
                    definition_version=definition.version,
                    input_port=str(in_spec["name"]),
                    output_port=str(out_spec["name"]),
                    direct=bool(direct),
                    earliest_delay_slots=int(earliest),
                    paths=tuple(paths),
                )
            )
    return result


def prepare_boundary_dependencies(
    expander: _Expander,
) -> tuple[BoundaryDependency, ...]:
    instances_by_id = {str(item["id"]): item for item in expander.flat_instances}
    out: list[BoundaryDependency] = []
    # Nested port maps: child component external ports resolved to physical.
    for record in expander.component_records:
        if record.get("equivalent"):
            # Equivalent fragment is a 2-port MZI: both ports direct through
            # BS/phase chain with zero delay.
            definition: CompositeDefinition = record["definition"]
            insts = [p for p in definition.ports if p["direction"] == "in"]
            outs = [p for p in definition.ports if p["direction"] == "out"]
            for ip in insts:
                for op in outs:
                    out.append(
                        BoundaryDependency(
                            instance_path=record["instance_path"],
                            definition_id=definition.definition_id,
                            definition_version=definition.version,
                            input_port=str(ip["name"]),
                            output_port=str(op["name"]),
                            direct=True,
                            earliest_delay_slots=0,
                            paths=(
                                {
                                    "delay_slots": 0,
                                    "direct": True,
                                    "path": ["equivalent_beamsplitter", "equivalent_phase"],
                                },
                            ),
                        )
                    )
            continue
        # Attach nested port maps for internal component instances.
        nested_port_maps: dict[str, dict[str, Any]] = {}
        for child_record in expander.component_records:
            child_path = child_record["abs_path"]
            parent_path = record["abs_path"]
            if (
                len(child_path) == len(parent_path) + 1
                and child_path[: len(parent_path)] == parent_path
            ):
                nested_port_maps[child_path[-1]] = child_record["port_map"]
        record["nested_port_maps"] = nested_port_maps
        out.extend(
            _compute_dependencies(
                record,
                instances_by_id,
                expander.flat_connections,
            )
        )
    return tuple(out)


def flatten_project(
    project: ProjectDesign | Mapping[str, Any],
    *,
    overrides: Mapping[str, Any] | None = None,
    model_choices: Mapping[str, Any] | None = None,
) -> FlatProject:
    """Expand a project (v1/v2) into a flat executable design plus evidence."""

    parsed = _project_or_parse(project)
    issues = project_draft_issues(parsed)
    if issues:
        raise ProjectFlattenError(
            "unbound_parameters",
            "项目尚未完成绑定：" + "；".join(str(item["message"]) for item in issues),
            details={"unbound": issues},
            diagnostics=issues,
        )
    expander = _Expander(parsed, overrides=overrides, model_choices=model_choices)
    expander.expand_root()
    design = expander.build_flat_design()
    dependencies = prepare_boundary_dependencies(expander)
    expansion = {
        "expanded_instances": len(expander.flat_instances),
        "expanded_connections": len(expander.flat_connections),
        "expanded_events": len(expander.flat_instances),
        "definitions": len(parsed.definitions),
        "max_nesting_depth": _max_depth(parsed),
    }
    for name, limit_name in (
        ("expanded_instances", "max_expanded_instances"),
        ("expanded_connections", "max_expanded_connections"),
        ("expanded_events", "max_expanded_events"),
    ):
        from cvsim.tdm.project_io import PROJECT_LIMITS

        if expansion[name] > PROJECT_LIMITS[limit_name]:
            raise ProjectFlattenError(
                "scale_limit",
                f"展开后的 {name} 超过上限 {PROJECT_LIMITS[limit_name]}",
                details={"expansion": expansion},
            )
    return FlatProject(
        design=design,
        source_map=expander.source_map,
        port_dependencies=dependencies,
        parameter_sources=expander.parameter_sources,
        model_choices=expander.model_decisions,
        diagnostics=expander.diagnostics,
        expansion=expansion,
    )


def _max_depth(project: ProjectDesign) -> int:
    defs = project.definition_map()
    memo: dict[tuple[str, int], int] = {}

    def depth_of(key: tuple[str, int], stack: frozenset[tuple[str, int]] = frozenset()) -> int:
        if key in memo:
            return memo[key]
        if key in stack:
            return 0
        definition = defs.get(key)
        if definition is None:
            return 0
        best = 0
        for inst in definition.instances:
            if inst["kind"] == "component":
                child = (str(inst["definition_id"]), int(inst["definition_version"]))
                best = max(best, 1 + depth_of(child, stack | {key}))
        memo[key] = best
        return best

    best = 0
    for inst in project.instances:
        if inst["kind"] == "component":
            child = (str(inst["definition_id"]), int(inst["definition_version"]))
            best = max(best, 1 + depth_of(child))
    return best
