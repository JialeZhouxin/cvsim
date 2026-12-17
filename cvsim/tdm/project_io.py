"""Versioned project file layer (``optical_network_v2``) and v1 import.

Pure Python: parses, validates and serializes hierarchical design files without
allocating physical state.  ``optical_network_v1`` files stay byte-compatible:
:func:`parse_project` imports them losslessly and :func:`dump_project` emits the
same normalized v1 document.  Composite definitions are frozen by
``(definition_id, version, content_hash)`` and nested data is deeply immutable.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, cast

from cvsim.tdm.catalog import LIBRARY_VERSION, device_catalog
from cvsim.tdm.errors import TdmError
from cvsim.tdm.network_io import (
    NetworkDesign,
    NetworkDesignError,
    dump_design,
    parse_design,
)
from cvsim.tdm.network_io import (
    _finite_real as _nio_finite_real,
)
from cvsim.tdm.network_io import (
    _nonneg_int as _nio_nonneg_int,
)
from cvsim.tdm.network_io import (
    _normalize_readout as _nio_normalize_readout,
)
from cvsim.tdm.network_io import (
    _parse_bases as _nio_parse_bases,
)
from cvsim.tdm.network_io import (
    _parse_layout as _nio_parse_layout,
)
from cvsim.tdm.network_io import (
    _parse_observations as _nio_parse_observations,
)
from cvsim.tdm.network_io import (
    _parse_params as _nio_parse_params,
)
from cvsim.tdm.network_io import (
    _parse_run_defaults as _nio_parse_run_defaults,
)
from cvsim.tdm.network_io import (
    _reject_unknown as _nio_reject_unknown,
)
from cvsim.tdm.network_io import (
    _require_mapping as _nio_require_mapping,
)
from cvsim.tdm.network_io import (
    _require_str as _nio_require_str,
)

__all__ = [
    "PROJECT_SCHEMA",
    "PROJECT_LIMITS",
    "CompositeDefinition",
    "ProjectDesign",
    "ProjectDesignError",
    "ProjectFlattenError",
    "parse_project",
    "dump_project",
    "from_flat",
    "definition_hash",
    "project_draft_issues",
    "project_to_flat_design",
    "downgrade_to_v1",
    "validate_project_structure",
]

PROJECT_SCHEMA = "optical_network_v2"
SUPPORTED_MODELS = ("per_device", "mzi_equivalent")
SUPPORTED_CONVERSIONS = {
    "identity",
    "db_to_transmissivity",
    "deg_to_rad",
    "rad_to_deg",
}
PROJECT_LIMITS: dict[str, int] = {
    "max_file_bytes": 4 * 1024 * 1024,
    "max_definitions": 64,
    "max_nesting_depth": 8,
    "max_expanded_instances": 512,
    "max_expanded_connections": 1024,
    "max_expanded_events": 2048,
}


class ProjectDesignError(NetworkDesignError):
    """Structured project-file error (same shape as :class:`NetworkDesignError`)."""


def _wrap_network_error(exc: NetworkDesignError) -> ProjectDesignError:
    return ProjectDesignError(
        exc.message,
        code=exc.code,
        path=exc.path,
        instance=exc.instance,
        port=exc.port,
        connection_id=exc.connection_id,
    )


def _as_project(fn: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except NetworkDesignError as exc:
            raise _wrap_network_error(exc) from exc

    return wrapper


_finite_real = _as_project(_nio_finite_real)
_nonneg_int = _as_project(_nio_nonneg_int)
_normalize_readout = _as_project(_nio_normalize_readout)
_parse_bases = _as_project(_nio_parse_bases)
_parse_layout = _as_project(_nio_parse_layout)
_parse_observations = _as_project(_nio_parse_observations)
_parse_params = _as_project(_nio_parse_params)
_parse_run_defaults = _as_project(_nio_parse_run_defaults)
_reject_unknown = _as_project(_nio_reject_unknown)
_require_mapping = _as_project(_nio_require_mapping)
_require_str = _as_project(_nio_require_str)


class ProjectFlattenError(TdmError):
    """A valid draft cannot be flattened/run yet."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        path: str = "",
        diagnostics: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        self.path = path
        self.diagnostics = tuple(dict(item) for item in diagnostics)
        super().__init__(message)


def _perr(
    code: str,
    path: str,
    message: str,
    *,
    instance: str | None = None,
    port: str | None = None,
    connection_id: str | None = None,
) -> ProjectDesignError:
    return ProjectDesignError(
        message,
        code=code,
        path=path,
        instance=instance,
        port=port,
        connection_id=connection_id,
    )


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw(v) for v in value]
    return copy.deepcopy(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _canonical_numbers(value: Any) -> Any:
    """Make 1 and 1.0 hash alike so browser JSON round-trips keep hashes."""

    if isinstance(value, Mapping):
        return {str(k): _canonical_numbers(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_numbers(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _canonical_definition(definition: Mapping[str, Any]) -> dict[str, Any]:
    payload: Any = _canonical_numbers(
        {str(key): _thaw(value) for key, value in definition.items() if str(key) != "content_hash"}
    )
    devices = device_catalog()["devices"]
    payload.setdefault("connections", [])
    payload.setdefault("ports", [])
    payload.setdefault("parameters", [])
    payload.setdefault("models", ["per_device"])
    payload.setdefault("parameter_evidence", {})
    payload.setdefault("calibration", [])
    canonical_instances: list[dict[str, Any]] = []
    for inst in payload.get("instances", []):
        mapping = _require_mapping(inst, "definition.instances")
        if mapping.get("kind") == "component":
            item: dict[str, Any] = {
                "id": mapping["id"],
                "kind": "component",
                "definition_id": mapping["definition_id"],
                "definition_version": mapping["definition_version"],
                "basis": mapping.get("basis", "discrete_orthogonal"),
                "model": mapping.get("model", "per_device"),
                "params": _thaw(mapping.get("params", {})),
            }
            physical_map = mapping.get("physical_map")
            if physical_map:
                item["physical_map"] = _thaw(physical_map)
        else:
            kind = str(mapping["kind"])
            item = {
                "id": mapping["id"],
                "kind": kind,
                "version": mapping.get("version", devices[kind]["version"]),
                "basis": mapping.get("basis", "discrete_orthogonal"),
                "params": _thaw(mapping.get("params", {})),
            }
        canonical_instances.append(item)
    payload["instances"] = canonical_instances
    payload["connections"] = [
        {
            "id": item["id"],
            "source": list(item["source"]),
            "target": list(item["target"]),
        }
        for item in payload.get("connections", [])
    ]
    canonical_ports: list[dict[str, Any]] = []
    for port in payload.get("ports", []):
        canonical_ports.append(
            {
                "name": port["name"],
                "direction": port["direction"],
                "signal": port["signal"],
                "basis": port.get("basis") if port["signal"] == "optical" else port.get("basis"),
                "unit": port.get("unit", "raw"),
                "endpoint": list(port["endpoint"]),
                "capacity": port.get("capacity", 1),
                "time_reference": {
                    "clock": (port.get("time_reference") or {}).get("clock", "network"),
                    "offset_slots": (port.get("time_reference") or {}).get("offset_slots", 0),
                },
            }
        )
    payload["ports"] = canonical_ports
    canonical_params: list[dict[str, Any]] = []
    for param in payload.get("parameters", []):
        entry: dict[str, Any] = {
            "name": param["name"],
            "type": param.get("type", "real"),
            "unit": param["unit"],
            "domain": _thaw(param.get("domain", {"kind": "finite"})),
            "target": {
                "path": list(param["target"]["path"]),
                "field": param["target"]["field"],
            },
            "conversion": _thaw(param.get("conversion") or {"kind": "identity"}),
        }
        if "default" in param:
            entry["default"] = _thaw(param["default"])
        if isinstance(param.get("label"), str):
            entry["label"] = param["label"]
        canonical_params.append(entry)
    payload["parameters"] = canonical_params
    evidence = payload.get("parameter_evidence") or {}
    canonical_evidence: dict[str, Any] = {}
    for key, item in evidence.items():
        entry = _thaw(item)
        if isinstance(entry, Mapping):
            normalized = dict(entry)
            normalized.setdefault("uncertainty", None)
            normalized.setdefault("dependencies", [])
            canonical_evidence[str(key)] = normalized
        else:
            canonical_evidence[str(key)] = entry  # type: ignore[unreachable]
    payload["parameter_evidence"] = canonical_evidence
    payload["calibration"] = [_thaw(item) for item in (payload.get("calibration") or [])]
    if not payload["parameter_evidence"]:
        payload.pop("parameter_evidence")
    if not payload["calibration"]:
        payload.pop("calibration")
    return cast(dict[str, Any], payload)


def definition_hash(definition: Mapping[str, Any]) -> str:
    """Return the stable content hash of a composite definition."""

    payload = _canonical_definition(definition)
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CompositeDefinition:
    """One frozen, versioned composite-device definition."""

    definition_id: str
    version: int
    content_hash: str
    instances: tuple[Mapping[str, Any], ...]
    connections: tuple[Mapping[str, Any], ...]
    ports: tuple[Mapping[str, Any], ...]
    parameters: tuple[Mapping[str, Any], ...]
    models: tuple[str, ...]
    parameter_evidence: Mapping[str, Any]
    calibration: tuple[Mapping[str, Any], ...]

    @property
    def key(self) -> tuple[str, int]:
        return (self.definition_id, self.version)

    def port(self, name: str) -> Mapping[str, Any] | None:
        for item in self.ports:
            if item["name"] == name:
                return item
        return None

    def parameter(self, name: str) -> Mapping[str, Any] | None:
        for item in self.parameters:
            if item["name"] == name:
                return item
        return None


@dataclass(frozen=True)
class ProjectDesign:
    """Deeply immutable project document (v1 or v2)."""

    design_id: str
    revision: int
    library_version: str
    clock_period_s: float
    bases: tuple[Mapping[str, Any], ...]
    instances: tuple[Mapping[str, Any], ...]
    connections: tuple[Mapping[str, Any], ...]
    layout: Mapping[str, Any]
    observations: Mapping[str, Any]
    run_defaults: Mapping[str, Any]
    definitions: tuple[CompositeDefinition, ...] = ()
    schema: str = PROJECT_SCHEMA

    def definition_map(self) -> dict[tuple[str, int], CompositeDefinition]:
        return {item.key: item for item in self.definitions}

    def definition(self, definition_id: str, version: int) -> CompositeDefinition:
        found = self.definition_map().get((definition_id, version))
        if found is None:
            raise ProjectDesignError(
                f"缺少组合定义 {definition_id}@{version}",
                code="unknown_definition",
                path="definitions",
            )
        return found


def _catalog_devices() -> Mapping[str, Mapping[str, Any]]:
    return cast(Mapping[str, Mapping[str, Any]], device_catalog()["devices"])


def _port_spec(kind: str, port: str) -> Mapping[str, Any] | None:
    for item in device_catalog()["devices"][kind]["ports"]:
        if item["name"] == port:
            return cast(Mapping[str, Any], item)
    return None


def _instance_port_basis(inst: Mapping[str, Any], port_spec: Mapping[str, Any]) -> str | None:
    if port_spec.get("signal") != "optical":
        return None
    if "basis" in port_spec:
        return cast(str | None, port_spec.get("basis"))
    if port_spec.get("basis_required"):
        return str(inst.get("basis", "discrete_orthogonal"))
    return None


def _validate_param_scalar(value: Any, binding: Mapping[str, Any], path: str) -> Any:
    """Validate one literal external parameter value against its binding."""

    if isinstance(value, Mapping):
        if "$readout" in value:
            raise _perr(
                "invalid_parameter_type",
                path,
                f"{path} 不支持读数引用作为外部参数",
            )
        if "value" in value and set(value) <= {"value", "unit"}:
            unit = value.get("unit")
            if unit is not None:
                if not isinstance(unit, str):
                    raise _perr("invalid_field", f"{path}.unit", f"{path}.unit 必须是字符串")
                if unit != binding.get("unit"):
                    raise _perr(
                        "unit_mismatch",
                        f"{path}.unit",
                        f"{path} 单位 {unit!r} 与绑定单位 {binding.get('unit')!r} 不符",
                    )
            value = value["value"]
        else:
            raise _perr(
                "invalid_parameter_type",
                path,
                f"{path} 必须是数值或 {{value, unit}} 包装",
            )
    type_ = binding.get("type", "real")
    domain = binding.get("domain", {"kind": "finite"})
    if type_ == "complex":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise _perr("invalid_parameter_type", path, f"{path} 必须是 [re, im]")
        for index in range(2):
            comp = value[index]
            if isinstance(comp, bool) or not isinstance(comp, (int, float)):
                raise _perr(
                    "invalid_parameter_type",
                    f"{path}[{index}]",
                    f"{path}[{index}] 必须是实数",
                )
            number = _finite_real(comp, f"{path}[{index}]")
            if not math.isfinite(number):
                raise _perr("invalid_parameter_value", f"{path}[{index}]", f"{path} 必须是有限值")
        return [float(value[0]), float(value[1])]
    if type_ == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise _perr("invalid_parameter_type", path, f"{path} 必须是整数")
        if domain.get("kind") == "integer":
            if "min" in domain and value < int(domain["min"]):
                raise _perr("invalid_parameter_value", path, f"{path} 必须不小于 {domain['min']}")
            if "max" in domain and value > int(domain["max"]):
                raise _perr("invalid_parameter_value", path, f"{path} 必须不大于 {domain['max']}")
        return int(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _perr("invalid_parameter_type", path, f"{path} 必须是实数")
    number = _finite_real(value, path)
    if not math.isfinite(number):
        raise _perr("invalid_parameter_value", path, f"{path} 必须是有限实数")
    if domain.get("kind") == "range" and (
        number < float(domain["min"]) or number > float(domain["max"])
    ):
        raise _perr(
            "invalid_parameter_value",
            path,
            f"{path} 必须在 [{domain['min']}, {domain['max']}] 内",
        )
    return number


def _parse_domain(raw: Any, path: str) -> dict[str, Any]:
    mapping = _require_mapping(raw, path)
    _reject_unknown(mapping, {"kind", "min", "max"}, path)
    kind = mapping.get("kind", "finite")
    if kind == "finite":
        return {"kind": "finite"}
    if kind == "range":
        lo = _finite_real(mapping.get("min"), f"{path}.min")
        hi = _finite_real(mapping.get("max"), f"{path}.max")
        if lo > hi:
            raise _perr("invalid_parameter_value", path, f"{path} 的 min 不能大于 max")
        return {"kind": "range", "min": lo, "max": hi}
    if kind == "integer":
        out: dict[str, Any] = {"kind": "integer"}
        if "min" in mapping:
            out["min"] = _nonneg_int(mapping["min"], f"{path}.min", minimum=-(2**63))
        if "max" in mapping:
            out["max"] = _nonneg_int(mapping["max"], f"{path}.max", minimum=-(2**63))
        if "min" in out and "max" in out and out["min"] > out["max"]:
            raise _perr("invalid_parameter_value", path, f"{path} 的 min 不能大于 max")
        return out
    raise _perr("invalid_parameter_value", f"{path}.kind", f"不支持的参数域 {kind!r}")


def _parse_conversion(raw: Any, path: str) -> dict[str, Any]:
    if raw is None:
        return {"kind": "identity"}
    mapping = _require_mapping(raw, path)
    _reject_unknown(mapping, {"kind"}, path)
    kind = mapping.get("kind", "identity")
    if not isinstance(kind, str) or kind not in SUPPORTED_CONVERSIONS:
        raise _perr("unsupported_conversion", f"{path}.kind", f"不支持的具名换算 {kind!r}")
    return {"kind": kind}


def _parse_time_reference(raw: Any, path: str) -> dict[str, Any]:
    if raw is None:
        return {"clock": "network", "offset_slots": 0}
    mapping = _require_mapping(raw, path)
    _reject_unknown(mapping, {"clock", "offset_slots"}, path)
    clock = mapping.get("clock", "network")
    if clock not in ("network", "device"):
        raise _perr("invalid_field", f"{path}.clock", f"{path}.clock 必须是 network 或 device")
    offset = _nonneg_int(mapping.get("offset_slots", 0), f"{path}.offset_slots", minimum=-(2**63))
    return {"clock": clock, "offset_slots": offset}


def _parse_leaf_instance(
    mapping: Mapping[str, Any],
    path: str,
    catalog: Mapping[str, Mapping[str, Any]],
    bases: set[str],
) -> dict[str, Any]:
    _reject_unknown(mapping, {"id", "kind", "version", "basis", "params"}, path)
    instance_id = _require_str(mapping.get("id"), f"{path}.id")
    kind = mapping.get("kind")
    if not isinstance(kind, str) or kind not in catalog:
        raise _perr(
            "unsupported_device_kind",
            f"{path}.kind",
            f"不支持的器件类型 {kind!r}",
        )
    entry = catalog[kind]
    version = mapping.get("version", entry["version"])
    if isinstance(version, bool) or not isinstance(version, int):
        raise _perr("invalid_field", f"{path}.version", f"{path}.version 必须是整数")
    if version != entry["version"]:
        raise _perr(
            "unsupported_instance_version",
            f"{path}.version",
            f"{kind} 只支持版本 {entry['version']}",
        )
    basis = mapping.get("basis", "discrete_orthogonal")
    if not isinstance(basis, str) or basis not in bases:
        raise _perr(
            "undeclared_basis",
            f"{path}.basis",
            f"实例 {instance_id!r} 使用了未声明的基底 {basis!r}",
        )
    params = _parse_params(kind, mapping.get("params", {}), f"{path}.params")
    return {
        "id": instance_id,
        "kind": kind,
        "version": version,
        "basis": basis,
        "params": params,
    }


def _parse_physical_map(raw: Any, path: str) -> dict[str, Any]:
    if raw is None:
        return {}
    mapping = _require_mapping(raw, path)
    out: dict[str, Any] = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not key:
            raise _perr("invalid_field", path, f"{path} 的键必须是非空字符串")
        if isinstance(value, str):
            if not value:
                raise _perr("invalid_field", f"{path}.{key}", f"{path}.{key} 必须是非空字符串")
            out[key] = value
        elif isinstance(value, Mapping):
            out[key] = _parse_physical_map(value, f"{path}.{key}")
        else:
            raise _perr(
                "invalid_field",
                f"{path}.{key}",
                f"{path}.{key} 必须是物理 ID 或嵌套映射",
            )
    return out


def _parse_component_instance(
    mapping: Mapping[str, Any],
    path: str,
    defs: Mapping[tuple[str, int], CompositeDefinition],
    bases: set[str],
) -> dict[str, Any]:
    allowed = {
        "id",
        "kind",
        "definition_id",
        "definition_version",
        "basis",
        "params",
        "model",
        "physical_map",
    }
    _reject_unknown(mapping, allowed, path)
    instance_id = _require_str(mapping.get("id"), f"{path}.id")
    definition_id = _require_str(mapping.get("definition_id"), f"{path}.definition_id")
    definition_version = mapping.get("definition_version")
    if isinstance(definition_version, bool) or not isinstance(definition_version, int):
        raise _perr(
            "invalid_field",
            f"{path}.definition_version",
            f"{path}.definition_version 必须是整数",
        )
    key = (definition_id, definition_version)
    definition = defs.get(key)
    if definition is None:
        raise _perr(
            "unknown_definition",
            f"{path}.definition_id",
            f"引用了不存在的组合定义 {definition_id}@{definition_version}",
            instance=instance_id,
        )
    basis = mapping.get("basis", "discrete_orthogonal")
    if not isinstance(basis, str) or basis not in bases:
        raise _perr(
            "undeclared_basis",
            f"{path}.basis",
            f"实例 {instance_id!r} 使用了未声明的基底 {basis!r}",
        )
    model = mapping.get("model", "per_device")
    if not isinstance(model, str) or model not in SUPPORTED_MODELS:
        raise _perr("unsupported_model", f"{path}.model", f"不支持的模型选择 {model!r}")
    if model not in definition.models:
        raise _perr(
            "unsupported_model",
            f"{path}.model",
            f"定义 {definition_id}@{definition_version} 不支持模型 {model!r}",
        )
    params_map = _require_mapping(mapping.get("params", {}), f"{path}.params")
    bindings = {str(item["name"]): item for item in definition.parameters}
    params: dict[str, Any] = {}
    for name, value in params_map.items():
        ppath = f"{path}.params.{name}"
        binding = bindings.get(name)
        if binding is None:
            raise _perr(
                "unsupported_parameter",
                ppath,
                f"定义 {definition_id}@{definition_version} 没有参数 {name!r}",
                instance=instance_id,
            )
        params[name] = _validate_param_scalar(value, binding, ppath)
    physical_map = _parse_physical_map(mapping.get("physical_map"), f"{path}.physical_map")
    out: dict[str, Any] = {
        "id": instance_id,
        "kind": "component",
        "definition_id": definition_id,
        "definition_version": definition_version,
        "basis": basis,
        "model": model,
        "params": params,
    }
    if physical_map:
        out["physical_map"] = physical_map
    return out


def _resolve_port_for_instance(
    inst: Mapping[str, Any],
    port: str,
    defs: Mapping[tuple[str, int], CompositeDefinition],
) -> Mapping[str, Any] | None:
    if inst["kind"] == "component":
        definition = defs[(str(inst["definition_id"]), int(inst["definition_version"]))]
        return definition.port(port)
    return _port_spec(str(inst["kind"]), port)


def _parse_connections_for(
    raw: Any,
    path: str,
    instances: Mapping[str, Mapping[str, Any]],
    defs: Mapping[tuple[str, int], CompositeDefinition],
) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _perr("invalid_field", path, f"{path} 必须是数组")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        cpath = f"{path}[{index}]"
        mapping = _require_mapping(item, cpath)
        _reject_unknown(mapping, {"id", "source", "target"}, cpath)
        conn_id = _require_str(mapping.get("id"), f"{cpath}.id")
        if conn_id in seen:
            raise _perr(
                "duplicate_connection_id",
                f"{cpath}.id",
                f"重复的连线 ID {conn_id!r}",
                connection_id=conn_id,
            )
        seen.add(conn_id)
        ends: list[list[str]] = []
        for key, direction in (("source", "out"), ("target", "in")):
            epath = f"{cpath}.{key}"
            endpoint = mapping.get(key)
            if (
                not isinstance(endpoint, (list, tuple))
                or len(endpoint) != 2
                or not all(isinstance(part, str) for part in endpoint)
            ):
                raise _perr(
                    "invalid_connection",
                    epath,
                    f"{epath} 必须是 [实例 ID, 端口名]",
                    connection_id=conn_id,
                )
            inst_id, port_name = str(endpoint[0]), str(endpoint[1])
            inst = instances.get(inst_id)
            if inst is None:
                raise _perr(
                    "unknown_connection_endpoint",
                    f"{epath}[0]",
                    f"连线 {conn_id!r} 引用了不存在的实例 {inst_id!r}",
                    connection_id=conn_id,
                )
            port_spec = _resolve_port_for_instance(inst, port_name, defs)
            if port_spec is None or port_spec["direction"] != direction:
                raise _perr(
                    "unknown_connection_endpoint",
                    f"{epath}[1]",
                    f"实例 {inst_id!r} 没有方向为 {direction} 的端口 {port_name!r}",
                    connection_id=conn_id,
                )
            ends.append([inst_id, port_name])
        src_inst = instances[ends[0][0]]
        dst_inst = instances[ends[1][0]]
        src_port = _resolve_port_for_instance(src_inst, ends[0][1], defs)
        dst_port = _resolve_port_for_instance(dst_inst, ends[1][1], defs)
        assert src_port is not None and dst_port is not None
        if src_port["signal"] != dst_port["signal"]:
            raise _perr(
                "signal_type_mismatch",
                f"{cpath}.target[1]",
                f"信号类型不匹配: {ends[0][0]}.{ends[0][1]} ({src_port['signal']}) "
                f"不能驱动 {ends[1][0]}.{ends[1][1]} ({dst_port['signal']})",
                connection_id=conn_id,
            )
        if src_port["signal"] == "optical":
            src_basis = _instance_port_basis(src_inst, src_port)
            dst_basis = _instance_port_basis(dst_inst, dst_port)
            if src_basis != dst_basis:
                raise _perr(
                    "basis_mismatch",
                    f"{cpath}.target[1]",
                    f"基底不匹配: {ends[0][0]}.{ends[0][1]} ({src_basis}) "
                    f"不能驱动 {ends[1][0]}.{ends[1][1]} ({dst_basis})",
                    connection_id=conn_id,
                )
        out.append({"id": conn_id, "source": ends[0], "target": ends[1]})
    return tuple(out)


def _parse_ports(
    raw: Any,
    path: str,
    instances: Mapping[str, Mapping[str, Any]],
    defs: Mapping[tuple[str, int], CompositeDefinition],
    bases: set[str],
) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _perr("invalid_field", path, f"{path} 必须是数组")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        ppath = f"{path}[{index}]"
        mapping = _require_mapping(item, ppath)
        _reject_unknown(
            mapping,
            {
                "name",
                "direction",
                "signal",
                "basis",
                "unit",
                "endpoint",
                "capacity",
                "time_reference",
            },
            ppath,
        )
        name = _require_str(mapping.get("name"), f"{ppath}.name")
        if name in seen:
            raise _perr("duplicate_port", f"{ppath}.name", f"重复的端口名 {name!r}")
        seen.add(name)
        direction = mapping.get("direction")
        if direction not in ("in", "out"):
            raise _perr("invalid_field", f"{ppath}.direction", "direction 必须是 in 或 out")
        signal = mapping.get("signal")
        if signal not in ("optical", "classical"):
            raise _perr("invalid_field", f"{ppath}.signal", "signal 必须是 optical 或 classical")
        basis_raw = mapping.get("basis")
        if signal == "optical":
            if not isinstance(basis_raw, str) or basis_raw not in bases:
                raise _perr(
                    "undeclared_basis",
                    f"{ppath}.basis",
                    f"端口 {name!r} 使用了未声明的基底 {basis_raw!r}",
                )
            basis: str | None = basis_raw
        else:
            if basis_raw is not None:
                raise _perr("invalid_field", f"{ppath}.basis", "经典端口不能携带光学基底")
            basis = None
        unit = mapping.get("unit", "raw")
        if not isinstance(unit, str) or not unit:
            raise _perr("invalid_field", f"{ppath}.unit", "unit 必须是非空字符串")
        endpoint = mapping.get("endpoint")
        if (
            not isinstance(endpoint, (list, tuple))
            or len(endpoint) != 2
            or not all(isinstance(part, str) for part in endpoint)
        ):
            raise _perr("invalid_field", f"{ppath}.endpoint", "endpoint 必须是 [实例 ID, 端口名]")
        inst_id, port_name = str(endpoint[0]), str(endpoint[1])
        inst = instances.get(inst_id)
        if inst is None:
            raise _perr(
                "unknown_port_endpoint",
                f"{ppath}.endpoint[0]",
                f"端口 {name!r} 引用了不存在的实例 {inst_id!r}",
            )
        inner = _resolve_port_for_instance(inst, port_name, defs)
        if inner is None or inner["direction"] != direction:
            raise _perr(
                "unknown_port_endpoint",
                f"{ppath}.endpoint[1]",
                f"实例 {inst_id!r} 没有方向为 {direction} 的端口 {port_name!r}",
            )
        if inner["signal"] != signal:
            raise _perr(
                "signal_type_mismatch",
                f"{ppath}.endpoint[1]",
                f"端口 {name!r} 信号类型与内部端点不符",
            )
        if signal == "optical" and _instance_port_basis(inst, inner) != basis:
            raise _perr(
                "basis_mismatch",
                f"{ppath}.endpoint[1]",
                f"端口 {name!r} 基底与内部端点不符",
            )
        capacity = mapping.get("capacity", 1)
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1:
            raise _perr("invalid_field", f"{ppath}.capacity", "capacity 必须是正整数")
        if capacity != 1:
            raise _perr(
                "unsupported_port_capacity",
                f"{ppath}.capacity",
                "当前版本外部端口容量只支持 1",
            )
        time_ref = _parse_time_reference(mapping.get("time_reference"), f"{ppath}.time_reference")
        out.append(
            {
                "name": name,
                "direction": direction,
                "signal": signal,
                "basis": basis,
                "unit": unit,
                "endpoint": [inst_id, port_name],
                "capacity": capacity,
                "time_reference": time_ref,
            }
        )
    return tuple(out)


def _param_target_resolution(
    target: Mapping[str, Any],
    path: str,
    instances: Mapping[str, Mapping[str, Any]],
    defs: Mapping[tuple[str, int], CompositeDefinition],
    catalog: Mapping[str, Mapping[str, Any]],
) -> tuple[float | complex | int | type, str, str]:
    """Resolve a binding target to (expected python type, unit, canonical label)."""

    raw_path = target.get("path")
    field = target.get("field")
    if (
        not isinstance(raw_path, (list, tuple))
        or not raw_path
        or not all(isinstance(part, str) and part for part in raw_path)
    ):
        raise _perr("invalid_field", f"{path}.target.path", "target.path 必须是非空字符串数组")
    if not isinstance(field, str) or not field:
        raise _perr("invalid_field", f"{path}.target.field", "target.field 必须是非空字符串")
    current_map: Mapping[str, Mapping[str, Any]] = instances
    inst: Mapping[str, Any] | None = None
    for index, step in enumerate(raw_path):
        inst = current_map.get(step)
        if inst is None:
            raise _perr(
                "unknown_parameter_target",
                f"{path}.target.path[{index}]",
                f"参数绑定目标实例 {step!r} 不存在",
            )
        if index < len(raw_path) - 1:
            if inst["kind"] != "component":
                raise _perr(
                    "invalid_parameter_target",
                    f"{path}.target.path[{index}]",
                    f"参数绑定路径穿过非组合实例 {step!r}",
                )
            inner_key = (str(inst["definition_id"]), int(inst["definition_version"]))
            inner_def = defs.get(inner_key)
            if inner_def is None:
                raise _perr(
                    "unknown_definition", f"{path}.target.path[{index}]", "缺少嵌套组合定义"
                )
            current_map = {str(i["id"]): i for i in inner_def.instances}
    assert inst is not None
    type_map: dict[str, type] = {"real": float, "complex": complex, "integer": int}
    label = ".".join(str(part) for part in raw_path) + "." + field
    if inst["kind"] == "component":
        inner_key = (str(inst["definition_id"]), int(inst["definition_version"]))
        inner_def = defs.get(inner_key)
        if inner_def is None:
            raise _perr("unknown_definition", f"{path}.target.path[0]", "缺少嵌套组合定义")
        binding = inner_def.parameter(field)
        if binding is None:
            raise _perr(
                "unknown_parameter_target",
                f"{path}.target.field",
                f"组合实例 {inst['id']!r} 没有参数 {field!r}",
            )
        return type_map[str(binding.get("type", "real"))], str(binding.get("unit", "raw")), label
    specs = catalog[str(inst["kind"])]["params"]
    if field not in specs:
        raise _perr(
            "unknown_parameter_target",
            f"{path}.target.field",
            f"{inst['kind']} 没有参数 {field!r}",
        )
    spec = specs[field]
    return type_map[str(spec["type"])], str(spec["unit"]), label


def _parse_parameters(
    raw: Any,
    path: str,
    instances: Mapping[str, Mapping[str, Any]],
    defs: Mapping[tuple[str, int], CompositeDefinition],
    catalog: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _perr("invalid_field", path, f"{path} 必须是数组")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    targets: set[tuple[tuple[str, ...], str]] = set()
    type_map: dict[str, type] = {"real": float, "complex": complex, "integer": int}
    for index, item in enumerate(raw):
        ppath = f"{path}[{index}]"
        mapping = _require_mapping(item, ppath)
        _reject_unknown(
            mapping,
            {"name", "type", "unit", "domain", "target", "conversion", "default", "label"},
            ppath,
        )
        name = _require_str(mapping.get("name"), f"{ppath}.name")
        if name in seen:
            raise _perr("duplicate_parameter_name", f"{ppath}.name", f"重复的外部参数 {name!r}")
        seen.add(name)
        type_ = mapping.get("type", "real")
        if type_ not in ("real", "complex", "integer"):
            raise _perr("invalid_field", f"{ppath}.type", f"不支持的参数类型 {type_!r}")
        unit = mapping.get("unit")
        if not isinstance(unit, str) or not unit:
            raise _perr("invalid_field", f"{ppath}.unit", "unit 必须是非空字符串")
        domain = _parse_domain(mapping.get("domain", {"kind": "finite"}), f"{ppath}.domain")
        conversion = _parse_conversion(mapping.get("conversion"), f"{ppath}.conversion")
        target_raw = _require_mapping(mapping.get("target"), f"{ppath}.target")
        _reject_unknown(target_raw, {"path", "field"}, f"{ppath}.target")
        target_type, target_unit, target_label = _param_target_resolution(
            target_raw, ppath, instances, defs, catalog
        )
        if target_type is not type_map[type_]:
            raise _perr(
                "invalid_parameter_type",
                f"{ppath}.type",
                f"参数 {name!r} 的类型 {type_} 与目标字段类型不符",
            )
        if conversion["kind"] != "identity":
            if conversion["kind"] == "db_to_transmissivity" and (
                type_ != "real" or target_unit != "transmissivity"
            ):
                raise _perr(
                    "unit_mismatch",
                    f"{ppath}.conversion",
                    "db_to_transmissivity 只能绑定透射率实数参数",
                )
            if conversion["kind"] in ("deg_to_rad", "rad_to_deg") and (
                type_ != "real" or target_unit != "rad"
            ):
                raise _perr(
                    "unit_mismatch",
                    f"{ppath}.conversion",
                    f"{conversion['kind']} 只能绑定角度参数",
                )
        elif unit != target_unit:
            raise _perr(
                "unit_mismatch",
                f"{ppath}.unit",
                f"参数 {name!r} 单位 {unit!r} 与目标字段单位 {target_unit!r} 不符",
            )
        target_key = (tuple(str(p) for p in target_raw["path"]), str(target_raw["field"]))
        if target_key in targets:
            raise _perr(
                "duplicate_parameter_target",
                f"{ppath}.target",
                f"目标 {target_label!r} 已有生效的参数绑定",
            )
        targets.add(target_key)
        entry: dict[str, Any] = {
            "name": name,
            "type": type_,
            "unit": unit,
            "domain": domain,
            "target": {"path": list(target_key[0]), "field": target_key[1]},
            "conversion": conversion,
        }
        if "default" in mapping:
            entry["default"] = _validate_param_scalar(mapping["default"], entry, f"{ppath}.default")
        if isinstance(mapping.get("label"), str):
            entry["label"] = mapping["label"]
        out.append(entry)
    return tuple(out)


def _parse_parameter_evidence(raw: Any, path: str) -> dict[str, Any]:
    if raw is None:
        return {}
    mapping = _require_mapping(raw, path)
    allowed = {
        "nominal",
        "source",
        "unit",
        "reference_plane",
        "measurement_conditions",
        "uncertainty",
        "applicable_range",
        "dependencies",
        "calibration_version",
    }
    out: dict[str, Any] = {}
    for key, item in mapping.items():
        epath = f"{path}.{key}"
        mapping_item = _require_mapping(item, epath)
        _reject_unknown(mapping_item, allowed, epath)
        entry = dict(_thaw(_freeze(mapping_item)))
        entry.setdefault("uncertainty", None)
        entry.setdefault("dependencies", [])
        if not isinstance(entry["dependencies"], list):
            raise _perr("invalid_field", f"{epath}.dependencies", "dependencies 必须是数组")
        out[str(key)] = entry
    return out


def _parse_calibration(raw: Any, path: str) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _perr("invalid_field", path, f"{path} 必须是数组")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        cpath = f"{path}[{index}]"
        mapping = _require_mapping(item, cpath)
        _reject_unknown(
            mapping,
            {"id", "version", "depends_on", "conditions", "reference_plane"},
            cpath,
        )
        cid = _require_str(mapping.get("id"), f"{cpath}.id")
        if cid in seen:
            raise _perr("duplicate_calibration_id", f"{cpath}.id", f"重复的标定记录 {cid!r}")
        seen.add(cid)
        deps = mapping.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise _perr("invalid_field", f"{cpath}.depends_on", "depends_on 必须是字符串数组")
        out.append(dict(_thaw(_freeze(mapping))))
    return tuple(out)


def _validate_raw_definitions(
    raw_defs: Any,
) -> tuple[
    dict[tuple[str, int], Mapping[str, Any]],
    dict[tuple[str, int], str],
    dict[tuple[str, int], list[tuple[str, int]]],
]:
    if raw_defs is None:
        raw_defs = []
    if not isinstance(raw_defs, list):
        raise _perr("invalid_field", "definitions", "definitions 必须是数组")
    if len(raw_defs) > PROJECT_LIMITS["max_definitions"]:
        raise _perr(
            "scale_limit", "definitions", f"定义数量超过上限 {PROJECT_LIMITS['max_definitions']}"
        )
    headers: dict[tuple[str, int], Mapping[str, Any]] = {}
    paths: dict[tuple[str, int], str] = {}
    for index, item in enumerate(raw_defs):
        path = f"definitions[{index}]"
        mapping = _require_mapping(item, path)
        definition_id = _require_str(mapping.get("definition_id"), f"{path}.definition_id")
        version = mapping.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise _perr("invalid_field", f"{path}.version", f"{path}.version 必须是正整数")
        key = (definition_id, version)
        if key in headers:
            raise _perr(
                "duplicate_definition_version",
                f"{path}.definition_id",
                f"组合定义 {definition_id}@{version} 重复定义",
            )
        headers[key] = mapping
        paths[key] = path
    refs: dict[tuple[str, int], list[tuple[str, int]]] = {}

    def collect(key: tuple[str, int]) -> list[tuple[str, int]]:
        if key in refs:
            return refs[key]
        mapping = headers[key]
        path = paths[key]
        raw_instances = mapping.get("instances", [])
        if not isinstance(raw_instances, list):
            raise _perr("invalid_field", f"{path}.instances", f"{path}.instances 必须是数组")
        found: list[tuple[str, int]] = []
        for index, inst in enumerate(raw_instances):
            ipath = f"{path}.instances[{index}]"
            if not isinstance(inst, Mapping):
                raise _perr("invalid_field", ipath, f"{ipath} 必须是对象")
            if inst.get("kind") == "component":
                did = inst.get("definition_id")
                dver = inst.get("definition_version")
                if not isinstance(did, str) or not did:
                    raise _perr("invalid_field", f"{ipath}.definition_id", "缺少 definition_id")
                if isinstance(dver, bool) or not isinstance(dver, int):
                    raise _perr(
                        "invalid_field",
                        f"{ipath}.definition_version",
                        "definition_version 必须是整数",
                    )
                target = (did, dver)
                if target not in headers:
                    raise _perr(
                        "unknown_definition",
                        f"{ipath}.definition_id",
                        f"引用了不存在的组合定义 {did}@{dver}",
                    )
                found.append(target)
        refs[key] = found
        return found

    visiting: list[tuple[str, int]] = []
    done: set[tuple[str, int]] = set()

    def visit(key: tuple[str, int], depth: int) -> None:
        if key in visiting:
            chain = visiting[visiting.index(key) :] + [key]
            text = " -> ".join(f"{did}@{ver}" for did, ver in chain)
            raise _perr(
                "definition_recursion",
                paths[key],
                f"组合定义递归引用：{text}",
            )
        if key in done:
            return
        if depth > PROJECT_LIMITS["max_nesting_depth"]:
            raise _perr(
                "scale_limit",
                paths[key],
                f"组合定义嵌套深度超过上限 {PROJECT_LIMITS['max_nesting_depth']}",
            )
        visiting.append(key)
        for child in collect(key):
            visit(child, depth + 1)
        visiting.pop()
        done.add(key)

    for key in headers:
        visit(key, 1)
    memo: dict[tuple[str, int], tuple[int, int, int]] = {}

    def estimate(key: tuple[str, int]) -> tuple[int, int, int]:
        if key in memo:
            return memo[key]
        mapping = headers[key]
        conns = mapping.get("connections", [])
        if not isinstance(conns, list):
            raise _perr("invalid_field", f"{paths[key]}.connections", "connections 必须是数组")
        total_inst = 0
        total_conn = len(conns)
        total_events = 0
        for inst in mapping.get("instances", []):
            if inst.get("kind") == "component":
                ci, cc, ce = estimate((str(inst["definition_id"]), int(inst["definition_version"])))
                total_inst += ci
                total_conn += cc
                total_events += ce
            else:
                total_inst += 1
                total_events += 1
        memo[key] = (total_inst, total_conn, total_events)
        return memo[key]

    for key in headers:
        total_inst, total_conn, total_events = estimate(key)
        if total_inst > PROJECT_LIMITS["max_expanded_instances"]:
            raise _perr("scale_limit", paths[key], "展开后的实例数超过上限")
        if total_conn > PROJECT_LIMITS["max_expanded_connections"]:
            raise _perr("scale_limit", paths[key], "展开后的连线数超过上限")
        if total_events > PROJECT_LIMITS["max_expanded_events"]:
            raise _perr("scale_limit", paths[key], "展开后的事件数超过上限")
    return headers, paths, refs


def _parse_definitions(raw_defs: Any, bases: set[str]) -> tuple[CompositeDefinition, ...]:
    headers, paths, _refs = _validate_raw_definitions(raw_defs)
    catalog = _catalog_devices()
    parsed: dict[tuple[str, int], CompositeDefinition] = {}

    def parse_one(key: tuple[str, int]) -> CompositeDefinition:
        if key in parsed:
            return parsed[key]
        mapping = headers[key]
        path = paths[key]
        _reject_unknown(
            mapping,
            {
                "definition_id",
                "version",
                "content_hash",
                "instances",
                "connections",
                "ports",
                "parameters",
                "models",
                "parameter_evidence",
                "calibration",
            },
            path,
        )
        content_hash = mapping.get("content_hash")
        if content_hash is not None and not isinstance(content_hash, str):
            raise _perr("invalid_field", f"{path}.content_hash", "content_hash 必须是字符串")
        raw_instances = mapping.get("instances", [])
        if not isinstance(raw_instances, list) or not raw_instances:
            raise _perr("invalid_field", f"{path}.instances", "组合定义至少需要一个内部实例")
        instances: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for index, raw_inst in enumerate(raw_instances):
            ipath = f"{path}.instances[{index}]"
            inst_mapping = _require_mapping(raw_inst, ipath)
            inst_id = _require_str(inst_mapping.get("id"), f"{ipath}.id")
            if inst_id in seen_ids:
                raise _perr("duplicate_instance_id", f"{ipath}.id", f"重复的实例 ID {inst_id!r}")
            seen_ids.add(inst_id)
            if inst_mapping.get("kind") == "component":
                did = inst_mapping.get("definition_id")
                dver = inst_mapping.get("definition_version")
                if not isinstance(did, str) or isinstance(dver, bool) or not isinstance(dver, int):
                    raise _perr("invalid_field", ipath, "组合实例缺少合法的定义版本")
                child_key = (did, dver)
                if child_key not in parsed:
                    parse_one(child_key)
                inst = _parse_component_instance(inst_mapping, ipath, parsed, bases)
            else:
                inst = _parse_leaf_instance(inst_mapping, ipath, catalog, bases)
            instances.append(inst)
        by_id = {item["id"]: item for item in instances}
        connections = _parse_connections_for(
            mapping.get("connections", []),
            f"{path}.connections",
            by_id,
            parsed,
        )
        ports = _parse_ports(
            mapping.get("ports", []),
            f"{path}.ports",
            by_id,
            parsed,
            bases,
        )
        parameters = _parse_parameters(
            mapping.get("parameters", []),
            f"{path}.parameters",
            by_id,
            parsed,
            catalog,
        )
        models_raw = mapping.get("models", ["per_device"])
        if not isinstance(models_raw, list) or not models_raw:
            raise _perr("invalid_field", f"{path}.models", "models 必须是非空数组")
        models: list[str] = []
        for index, model in enumerate(models_raw):
            if not isinstance(model, str) or model not in SUPPORTED_MODELS:
                raise _perr(
                    "unsupported_model", f"{path}.models[{index}]", f"不支持的模型 {model!r}"
                )
            if model in models:
                raise _perr("invalid_field", f"{path}.models[{index}]", "models 不能重复")
            models.append(model)
        if "per_device" not in models:
            raise _perr("invalid_field", f"{path}.models", "models 必须包含 per_device")
        evidence = _parse_parameter_evidence(
            mapping.get("parameter_evidence"), f"{path}.parameter_evidence"
        )
        calibration = _parse_calibration(mapping.get("calibration"), f"{path}.calibration")
        computed = definition_hash(mapping)
        if content_hash is not None and content_hash != computed:
            raise _perr(
                "definition_hash_mismatch",
                f"{path}.content_hash",
                f"定义 {key[0]}@{key[1]} 的内容摘要与 content_hash 不符",
            )
        definition = CompositeDefinition(
            definition_id=key[0],
            version=key[1],
            content_hash=computed,
            instances=tuple(_freeze(inst) for inst in instances),
            connections=tuple(_freeze(conn) for conn in connections),
            ports=tuple(_freeze(port) for port in ports),
            parameters=tuple(_freeze(param) for param in parameters),
            models=tuple(models),
            parameter_evidence=_freeze(evidence),
            calibration=tuple(_freeze(item) for item in calibration),
        )
        parsed[key] = definition
        return definition

    for key in headers:
        parse_one(key)
    return tuple(parsed[key] for key in sorted(parsed))


def validate_project_structure(
    raw: Mapping[str, Any],
) -> tuple[tuple[CompositeDefinition, ...], dict[tuple[str, int], CompositeDefinition]]:
    """Validate definition headers/recursion/limits and return parsed defs."""

    bases = {"discrete_orthogonal"}
    network_raw = raw.get("network")
    if isinstance(network_raw, Mapping):
        for item in (
            network_raw.get("bases", []) if isinstance(network_raw.get("bases"), list) else []
        ):
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                bases.add(item["name"])
    raw_defs = raw.get("definitions", [])
    if isinstance(raw_defs, list):
        for item in raw_defs:
            if not isinstance(item, Mapping):
                continue
            insts = item.get("instances", [])
            if isinstance(insts, list):
                for inst in insts:
                    if isinstance(inst, Mapping) and isinstance(inst.get("basis"), str):
                        bases.add(inst["basis"])
    definitions = _parse_definitions(raw_defs, bases)
    return definitions, {item.key: item for item in definitions}


def _deep_merge_map(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {str(k): _thaw(v) for k, v in base.items()}
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[str(key)] = _deep_merge_map(cast(Mapping[str, Any], out[key]), value)
        else:
            out[str(key)] = _thaw(value)
    return out


def _collect_nested_physical_ids(value: Any, into: set[str]) -> None:
    if isinstance(value, str):
        into.add(value)
    elif isinstance(value, Mapping):
        for item in value.values():
            _collect_nested_physical_ids(item, into)


def _fill_physical_map(
    definition: CompositeDefinition,
    instance: Mapping[str, Any],
    defs: Mapping[tuple[str, int], CompositeDefinition],
    taken: set[str],
    override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    existing = _deep_merge_map(
        cast(Mapping[str, Any], instance.get("physical_map", {})), override or {}
    )
    out: dict[str, Any] = {}
    for child in definition.instances:
        cid = str(child["id"])
        if child["kind"] == "component":
            child_key = (str(child["definition_id"]), int(child["definition_version"]))
            child_def = defs[child_key]
            child_override = existing.get(cid)
            if not isinstance(child_override, Mapping):
                child_override = {}
            base_child_map = cast(Mapping[str, Any], child.get("physical_map", {}))
            out[cid] = _fill_physical_map(
                child_def,
                {"physical_map": base_child_map},
                defs,
                taken,
                override=child_override,
            )
        else:
            value = existing.get(cid)
            if isinstance(value, str) and value:
                pid = value
            else:
                base = f"{instance['id']}_{cid}"
                pid = base
                n = 2
                while pid in taken:
                    pid = f"{base}_{n}"
                    n += 1
            taken.add(pid)
            out[cid] = pid
    return out


def _expanded_leaf_ids(
    definition: CompositeDefinition,
    physical_map: Mapping[str, Any],
    defs: Mapping[tuple[str, int], CompositeDefinition],
    path: str,
    out: list[tuple[str, str]],
) -> None:
    for child in definition.instances:
        cid = str(child["id"])
        if child["kind"] == "component":
            child_def = defs[(str(child["definition_id"]), int(child["definition_version"]))]
            sub = physical_map.get(cid)
            sub_map = sub if isinstance(sub, Mapping) else {}
            if not sub_map and child.get("physical_map"):
                sub_map = child["physical_map"]
            _expanded_leaf_ids(child_def, sub_map, defs, f"{path}.{cid}", out)
        else:
            pid = physical_map.get(cid, f"{path}.{cid}")
            if not isinstance(pid, str):
                pid = f"{path}.{cid}"
            out.append((pid, f"{path}.{cid}"))


def _normalize_root_physical_ids(
    instances: list[dict[str, Any]],
    defs: Mapping[tuple[str, int], CompositeDefinition],
) -> None:
    taken: set[str] = set()
    for inst in instances:
        if inst["kind"] == "component":
            _collect_nested_physical_ids(inst.get("physical_map", {}), taken)
        else:
            taken.add(str(inst["id"]))
    for inst in instances:
        if inst["kind"] != "component":
            continue
        definition = defs[(str(inst["definition_id"]), int(inst["definition_version"]))]
        inst["physical_map"] = _fill_physical_map(definition, inst, defs, taken)
    seen: dict[str, str] = {}
    for index, inst in enumerate(instances):
        if inst["kind"] != "component":
            continue
        definition = defs[(str(inst["definition_id"]), int(inst["definition_version"]))]
        leaves: list[tuple[str, str]] = []
        _expanded_leaf_ids(definition, inst["physical_map"], defs, str(inst["id"]), leaves)
        for pid, sub_path in leaves:
            if pid in seen:
                raise _perr(
                    "duplicate_physical_id",
                    f"network.instances[{index}].physical_map",
                    f"物理身份 {pid!r} 在 {seen[pid]!r} 与 {sub_path!r} 之间重复",
                )
            seen[pid] = sub_path


def parse_project(raw: Mapping[str, Any]) -> ProjectDesign:
    """Parse and validate a v1 or v2 project document without mutation."""

    if not isinstance(raw, Mapping):
        raise _perr("invalid_design", "", "设计文件必须是 JSON 对象")
    schema = raw.get("schema")
    if not isinstance(schema, str) or not schema:
        raise _perr("invalid_schema", "schema", "缺少 schema 字段")
    if schema == "optical_network_v1":
        try:
            design = parse_design(raw)
        except NetworkDesignError as exc:
            raise _wrap_network_error(exc) from exc
        return from_flat(design)
    if schema != PROJECT_SCHEMA:
        message = (
            "这是旧五线谱电路文件（circuit_v1），请从旧工作台入口载入；"
            "本工作台使用 optical_network_v1 或 optical_network_v2"
            if schema == "circuit_v1"
            else f"不支持的文件格式 {schema!r}，需要 optical_network_v1 或 {PROJECT_SCHEMA}"
        )
        raise _perr("unsupported_schema", "schema", message)
    try:
        serialized_size = len(_canonical_json(_thaw(_freeze(raw))).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise _perr("invalid_design", "", f"设计文件无法序列化：{exc}") from exc
    if serialized_size > PROJECT_LIMITS["max_file_bytes"]:
        raise _perr(
            "file_too_large",
            "",
            f"项目文件超过上限 {PROJECT_LIMITS['max_file_bytes']} 字节",
        )
    _reject_unknown(
        raw,
        {
            "schema",
            "design_id",
            "revision",
            "library_version",
            "network",
            "definitions",
            "layout",
            "observations",
            "run_defaults",
        },
        "",
    )
    design_id = _require_str(raw.get("design_id"), "design_id")
    revision = _nonneg_int(raw.get("revision", 0), "revision")
    library_version = raw.get("library_version", LIBRARY_VERSION)
    if not isinstance(library_version, str):
        raise _perr("invalid_field", "library_version", "library_version 必须是字符串")
    if library_version != LIBRARY_VERSION:
        raise _perr(
            "unsupported_library_version",
            "library_version",
            f"不支持的文件库版本 {library_version!r}，当前为 {LIBRARY_VERSION}",
        )
    network_raw = _require_mapping(raw.get("network"), "network")
    _reject_unknown(
        network_raw,
        {"clock_period_s", "bases", "instances", "connections", "external_ports"},
        "network",
    )
    clock = _finite_real(
        network_raw.get("clock_period_s", 40e-9),
        "network.clock_period_s",
    )
    if clock <= 0:
        raise _perr(
            "invalid_parameter_value",
            "network.clock_period_s",
            "clock_period_s 必须为正",
        )
    bases = _parse_bases(network_raw.get("bases"))
    base_names = {str(b["name"]) for b in bases}
    definitions = _parse_definitions(raw.get("definitions", []), base_names)
    def_map = {item.key: item for item in definitions}
    catalog = _catalog_devices()
    raw_instances = network_raw.get("instances", [])
    if not isinstance(raw_instances, list):
        raise _perr("invalid_field", "network.instances", "network.instances 必须是数组")
    instances: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_instances):
        path = f"network.instances[{index}]"
        mapping = _require_mapping(item, path)
        inst_id = _require_str(mapping.get("id"), f"{path}.id")
        if inst_id in seen_ids:
            raise _perr(
                "duplicate_instance_id",
                f"{path}.id",
                f"重复的实例 ID {inst_id!r}",
            )
        seen_ids.add(inst_id)
        if mapping.get("kind") == "component":
            inst = _parse_component_instance(mapping, path, def_map, base_names)
        else:
            inst = _parse_leaf_instance(mapping, path, catalog, base_names)
        instances.append(inst)
    by_id = {item["id"]: item for item in instances}
    connections = _parse_connections_for(
        network_raw.get("connections", []),
        "network.connections",
        by_id,
        def_map,
    )
    external = network_raw.get("external_ports", [])
    if not isinstance(external, list):
        raise _perr("invalid_field", "network.external_ports", "external_ports 必须是数组")
    if external:
        raise _perr(
            "unsupported_external_ports",
            "network.external_ports",
            "顶层不支持把未实现封装当作有效器件，请先留空 external_ports",
        )
    _normalize_root_physical_ids(instances, def_map)
    layout = _parse_layout(raw.get("layout"), set(by_id), {c["id"] for c in connections})
    observations = _parse_observations(raw.get("observations"))
    run_defaults = _parse_run_defaults(raw.get("run_defaults"))
    return ProjectDesign(
        design_id=design_id,
        revision=revision,
        library_version=library_version,
        clock_period_s=clock,
        bases=tuple(_freeze(item) for item in bases),
        instances=tuple(_freeze(item) for item in instances),
        connections=tuple(_freeze(item) for item in connections),
        layout=_freeze(layout),
        observations=_freeze(observations),
        run_defaults=_freeze(run_defaults),
        definitions=definitions,
        schema=PROJECT_SCHEMA,
    )


def _dump_definition(definition: CompositeDefinition) -> dict[str, Any]:
    return {
        "definition_id": definition.definition_id,
        "version": definition.version,
        "content_hash": definition.content_hash,
        "instances": _thaw(definition.instances),
        "connections": _thaw(definition.connections),
        "ports": _thaw(definition.ports),
        "parameters": _thaw(definition.parameters),
        "models": list(definition.models),
        "parameter_evidence": _thaw(definition.parameter_evidence),
        "calibration": _thaw(definition.calibration),
    }


def dump_project(project: ProjectDesign) -> dict[str, Any]:
    """Serialize a project to a fresh JSON-safe dict preserving its schema."""

    if not isinstance(project, ProjectDesign):
        raise TypeError("dump_project expects a ProjectDesign")
    if project.schema == "optical_network_v1":
        return {
            "schema": "optical_network_v1",
            "design_id": project.design_id,
            "revision": project.revision,
            "library_version": project.library_version,
            "network": {
                "clock_period_s": project.clock_period_s,
                "bases": _thaw(project.bases),
                "instances": _thaw(project.instances),
                "connections": _thaw(project.connections),
                "external_ports": [],
            },
            "layout": _thaw(project.layout),
            "observations": _thaw(project.observations),
            "run_defaults": _thaw(project.run_defaults),
        }
    definitions = sorted(project.definitions, key=lambda item: (item.definition_id, item.version))
    return {
        "schema": PROJECT_SCHEMA,
        "design_id": project.design_id,
        "revision": project.revision,
        "library_version": project.library_version,
        "network": {
            "clock_period_s": project.clock_period_s,
            "bases": _thaw(project.bases),
            "instances": _thaw(project.instances),
            "connections": _thaw(project.connections),
            "external_ports": [],
        },
        "definitions": [_dump_definition(item) for item in definitions],
        "layout": _thaw(project.layout),
        "observations": _thaw(project.observations),
        "run_defaults": _thaw(project.run_defaults),
    }


def from_flat(design: NetworkDesign) -> ProjectDesign:
    """Losslessly import a flat v1 design into the project representation."""

    raw = dump_design(design)
    parsed = parse_design(raw)
    return ProjectDesign(
        design_id=parsed.design_id,
        revision=parsed.revision,
        library_version=parsed.library_version,
        clock_period_s=parsed.clock_period_s,
        bases=tuple(_freeze(item) for item in parsed.bases),
        instances=tuple(_freeze(item) for item in parsed.instances),
        connections=tuple(_freeze(item) for item in parsed.connections),
        layout=_freeze(copy.deepcopy(parsed.layout)),
        observations=_freeze(copy.deepcopy(parsed.observations)),
        run_defaults=_freeze(copy.deepcopy(parsed.run_defaults)),
        definitions=(),
        schema="optical_network_v1",
    )


def project_draft_issues(project: ProjectDesign) -> list[dict[str, Any]]:
    """List unbound parameters/drafts that currently prevent execution."""

    issues: list[dict[str, Any]] = []
    defs = project.definition_map()
    catalog = _catalog_devices()

    def scan_instances(instances: Sequence[Mapping[str, Any]], prefix: str) -> None:
        for index, inst in enumerate(instances):
            ipath = f"{prefix}[{index}]"
            if inst["kind"] == "component":
                key = (str(inst["definition_id"]), int(inst["definition_version"]))
                definition = defs.get(key)
                if definition is None:
                    continue
                params = cast(Mapping[str, Any], inst.get("params", {}))
                for binding in definition.parameters:
                    name = str(binding["name"])
                    if name not in params:
                        issues.append(
                            {
                                "code": "unbound_parameter",
                                "message": f"组合实例 {inst['id']}.{name} 尚未绑定参数",
                                "path": f"{ipath}.params.{name}",
                                "instance": str(inst["id"]),
                                "parameter": name,
                            }
                        )
            else:
                specs = catalog[str(inst["kind"])].get("params", {})
                params = cast(Mapping[str, Any], inst.get("params", {}))
                for name in specs:
                    if name not in params:
                        issues.append(
                            {
                                "code": "unbound_parameter",
                                "message": f"实例 {inst['id']}.{name} 缺少参数",
                                "path": f"{ipath}.params.{name}",
                                "instance": str(inst["id"]),
                                "parameter": str(name),
                            }
                        )

    scan_instances(project.instances, "network.instances")
    for definition in project.definitions:
        scan_instances(
            definition.instances,
            f"definitions.{definition.definition_id}.{definition.version}.instances",
        )
    return issues


def _has_hierarchy(project: ProjectDesign) -> bool:
    if project.definitions:
        return True
    return any(inst["kind"] == "component" for inst in project.instances)


def downgrade_to_v1(project: ProjectDesign) -> dict[str, Any]:
    """Return a v1 document only when no hierarchy would be lost."""

    if _has_hierarchy(project):
        raise _perr(
            "lossy_downgrade",
            "",
            "项目使用了组合器件或层级定义，拒绝有损降级保存为 optical_network_v1",
        )
    raw = dump_project(project)
    raw["schema"] = "optical_network_v1"
    raw.pop("definitions", None)
    return raw


def project_to_flat_design(project: ProjectDesign) -> NetworkDesign:
    """Flatten a project to a v1 :class:`NetworkDesign` (lazy import)."""

    from cvsim.tdm.hierarchy import flatten_project

    return flatten_project(project).design
