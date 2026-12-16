"""Versioned optical network file layer (``optical_network_v1``).

Pure Python: parses, validates and serializes design files without touching
FastAPI or allocating any physical state.  Layout and display names live here
only; the core :class:`~cvsim.tdm.network.Network` built by
:func:`build_network` always carries an empty ``name`` so visual edits never
change the physical plan fingerprint.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from cvsim.tdm.catalog import (
    DEFAULT_BASIS,
    DEFAULT_CLOCK_PERIOD_S,
    LIBRARY_VERSION,
    SCHEMA,
    device_catalog,
)
from cvsim.tdm.errors import NetworkError, TdmError
from cvsim.tdm.network import (
    BasisSpec,
    Connection,
    Instance,
    Network,
    ReadoutRef,
    beamsplitter,
    coherent_source,
    delay,
    discard,
    displacement,
    heterodyne,
    homodyne,
    keep,
    loss,
    phase_shifter,
    squeezed_source,
    vacuum_source,
)

__all__ = [
    "SCHEMA",
    "LIBRARY_VERSION",
    "NetworkDesign",
    "NetworkDesignError",
    "parse_design",
    "dump_design",
    "build_network",
    "diagnostic",
]


def diagnostic(
    code: str,
    message: str,
    *,
    instance: str | None = None,
    port: str | None = None,
    connection_id: str | None = None,
    path: str | None = None,
    slot_range: list[int] | None = None,
) -> dict[str, Any]:
    """Return the unified diagnostic shape shared with the HTTP API."""

    return {
        "code": code,
        "message": message,
        "instance": instance,
        "port": port,
        "connection_id": connection_id,
        "path": path,
        "slot_range": slot_range,
    }


class NetworkDesignError(TdmError):
    """File-level error carrying a stable code and field path.

    ``code`` distinguishes malformed/unsupported files from physically
    non-executable drafts (which parse and save fine, then fail in
    :func:`cvsim.tdm.compiler.compile_network`).
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        path: str = "",
        instance: str | None = None,
        port: str | None = None,
        connection_id: str | None = None,
    ) -> None:
        self.code = code
        self.path = path
        self.instance = instance
        self.port = port
        self.connection_id = connection_id
        self.message = message
        super().__init__(message)

    def to_diagnostic(self) -> dict[str, Any]:
        return diagnostic(
            self.code,
            self.message,
            instance=self.instance,
            port=self.port,
            connection_id=self.connection_id,
            path=self.path,
        )


@dataclass(frozen=True)
class NetworkDesign:
    """Normalized, immutable-by-convention design document."""

    design_id: str
    revision: int
    library_version: str
    clock_period_s: float
    bases: tuple[dict[str, Any], ...]
    instances: tuple[dict[str, Any], ...]
    connections: tuple[dict[str, Any], ...]
    layout: dict[str, Any]
    observations: dict[str, Any]
    run_defaults: dict[str, Any]
    schema: str = SCHEMA


def _err(
    code: str,
    path: str,
    message: str,
    *,
    connection_id: str | None = None,
) -> NetworkDesignError:
    return NetworkDesignError(
        message,
        code=code,
        path=path,
        connection_id=connection_id,
    )


def _require_mapping(
    value: Any, path: str, *, code: str = "invalid_field"
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _err(code, path, f"{path or 'payload'} 必须是对象")
    return value


def _reject_unknown(
    mapping: Mapping[str, Any], allowed: set[str], path: str
) -> None:
    for key in mapping:
        if key not in allowed:
            child = f"{path}.{key}" if path else str(key)
            raise _err("unsupported_field", child, f"不支持的字段 {child}")


def _require_str(value: Any, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and value == ""):
        raise _err("invalid_field", path, f"{path} 必须是非空字符串")
    return value


def _safe_float(value: Any, path: str, message: str) -> float:
    """Convert finite numeric inputs without leaking OverflowError to HTTP."""
    try:
        return float(value)
    except (OverflowError, ValueError) as exc:
        raise _err("invalid_parameter_value", path, message) from exc


def _finite_real(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _err("invalid_parameter_type", path, f"{path} 必须是实数")
    message = f"{path} 必须是有限实数"
    number = _safe_float(value, path, message)
    if not math.isfinite(number):
        raise _err("invalid_parameter_value", path, message)
    return number


def _nonneg_int(value: Any, path: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _err("invalid_parameter_type", path, f"{path} 必须是整数")
    if value < minimum:
        raise _err(
            "invalid_parameter_value",
            path,
            f"{path} 必须是不小于 {minimum} 的整数",
        )
    return int(value)


def _normalize_readout(value: Mapping[str, Any], path: str) -> dict[str, Any]:
    allowed = {
        "instance", "port", "gain", "offset",
        "visible_after", "control_delay", "initial",
    }
    _reject_unknown(value, allowed, path)
    instance = value.get("instance")
    if not isinstance(instance, str) or not instance:
        raise _err(
            "invalid_field", f"{path}.instance", f"{path}.instance 必须是非空字符串"
        )
    port = value.get("port")
    if port is not None and not isinstance(port, str):
        raise _err("invalid_field", f"{path}.port", f"{path}.port 必须是字符串或 null")
    gain = _finite_real(value.get("gain", 1.0), f"{path}.gain")
    offset = _finite_real(value.get("offset", 0.0), f"{path}.offset")
    visible_after = _nonneg_int(value.get("visible_after", 0), f"{path}.visible_after")
    control_delay = _nonneg_int(value.get("control_delay", 0), f"{path}.control_delay")
    initial_raw = value.get("initial")
    initial: float | None = (
        None
        if initial_raw is None
        else _finite_real(initial_raw, f"{path}.initial")
    )
    return {
        "instance": instance,
        "port": port,
        "gain": gain,
        "offset": offset,
        "visible_after": visible_after,
        "control_delay": control_delay,
        "initial": initial,
    }


def _parse_bases(raw: Any) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return (
            {
                "name": DEFAULT_BASIS,
                "kind": "discrete",
                "orthogonal": True,
                "windows": [[0, 1]],
                "period_s": None,
            },
        )
    if not isinstance(raw, list):
        raise _err("invalid_field", "network.bases", "network.bases 必须是数组")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        base_path = f"network.bases[{index}]"
        mapping = _require_mapping(item, base_path)
        _reject_unknown(
            mapping, {"name", "kind", "orthogonal", "windows", "period_s"}, base_path
        )
        name = _require_str(mapping.get("name"), f"{base_path}.name")
        if name in seen:
            raise _err("duplicate_basis", f"{base_path}.name", f"重复的基底 {name!r}")
        seen.add(name)
        kind = mapping.get("kind", "discrete")
        if kind != "discrete":
            raise _err(
                "unsupported_basis_kind",
                f"{base_path}.kind",
                f"基底 {name!r} 只支持离散正交时间模",
            )
        orthogonal = mapping.get("orthogonal", True)
        if orthogonal is not True:
            raise _err(
                "non_orthogonal_basis",
                f"{base_path}.orthogonal",
                f"基底 {name!r} 必须正交",
            )
        windows_raw = mapping.get("windows", [[0, 1]])
        if not isinstance(windows_raw, list) or not windows_raw:
            raise _err(
                "invalid_window", f"{base_path}.windows", "windows 必须是非空数组"
            )
        windows: list[list[int]] = []
        for widx, window in enumerate(windows_raw):
            wpath = f"{base_path}.windows[{widx}]"
            if not isinstance(window, list) or len(window) != 2:
                raise _err("invalid_window", wpath, "时间窗必须是 [start, end]")
            start = _nonneg_int(window[0], f"{wpath}[0]")
            end = _nonneg_int(window[1], f"{wpath}[1]")
            if start >= end:
                raise _err("invalid_window", wpath, "时间窗必须满足 start < end")
            windows.append([start, end])
        if windows != [[0, 1]]:
            raise _err(
                "unsupported_time_window",
                f"{base_path}.windows",
                "当前只支持每槽单个 (0, 1) 正交时间窗",
            )
        period_raw = mapping.get("period_s")
        period: float | None
        if period_raw is None:
            period = None
        else:
            period = _finite_real(period_raw, f"{base_path}.period_s")
            if period <= 0:
                raise _err(
                    "invalid_parameter_value",
                    f"{base_path}.period_s",
                    "period_s 必须为正",
                )
        out.append(
            {
                "name": name,
                "kind": "discrete",
                "orthogonal": True,
                "windows": windows,
                "period_s": period,
            }
        )
    if not out:
        raise _err("missing_basis", "network.bases", "至少需要一个时间基底")
    return tuple(out)


def _finite_checked_component(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _err("invalid_parameter_type", path, f"{path} 必须是实数")
    message = f"{path} 必须是有限实数"
    number = _safe_float(value, path, message)
    if not math.isfinite(number):
        raise _err("invalid_parameter_value", path, message)
    return number


def _parse_params(kind: str, raw: Any, path: str) -> dict[str, Any]:
    mapping = _require_mapping(raw, path)
    catalog = device_catalog()["devices"][kind]
    specs: Mapping[str, dict[str, Any]] = catalog["params"]
    out: dict[str, Any] = {}
    for key, value in mapping.items():
        ppath = f"{path}.{key}"
        if key not in specs:
            raise _err(
                "unsupported_parameter", ppath, f"{kind} 不支持参数 {key!r}"
            )
        spec = specs[key]
        type_ = spec["type"]
        bindable = bool(spec["bindable"])
        if bindable and isinstance(value, Mapping) and set(value) == {"$readout"}:
            inner = _require_mapping(value["$readout"], f"{ppath}.$readout")
            out[key] = {"$readout": _normalize_readout(inner, f"{ppath}.$readout")}
            continue
        if isinstance(value, Mapping) and "$readout" in value:
            raise _err(
                "unsupported_field", ppath, f"{kind}.{key} 的读数引用格式非法"
            )
        if type_ == "complex":
            if not isinstance(value, list) or len(value) != 2:
                raise _err(
                    "invalid_parameter_type",
                    ppath,
                    f"{path} 的复数参数 {key!r} 必须是 [re, im]",
                )
            re = _finite_checked_component(value[0], f"{ppath}[0]")
            im = _finite_checked_component(value[1], f"{ppath}[1]")
            out[key] = [re, im]
            continue
        if type_ == "integer":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _err("invalid_parameter_type", ppath, f"{ppath} 必须是整数")
            if not isinstance(value, int):
                raise _err("invalid_parameter_value", ppath, f"{ppath} 必须是整数")
            minimum = int(spec["domain"].get("min", -(2**63)))
            if value < minimum:
                raise _err(
                    "invalid_parameter_value",
                    ppath,
                    f"{ppath} 必须是不小于 {minimum} 的整数",
                )
            out[key] = int(value)
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _err("invalid_parameter_type", ppath, f"{ppath} 必须是实数")
        message = f"{ppath} 必须是有限实数"
        number = _safe_float(value, ppath, message)
        if not math.isfinite(number):
            raise _err("invalid_parameter_value", ppath, message)
        domain = spec["domain"]
        if domain.get("kind") == "range" and (
            number < float(domain["min"]) or number > float(domain["max"])
        ):
            raise _err(
                "invalid_parameter_value",
                ppath,
                f"{ppath} 必须在 [{domain['min']}, {domain['max']}] 内",
            )
        out[key] = number
    return out


def _parse_instances(
    raw: Any, catalog: Mapping[str, Any], bases: set[str]
) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list):
        raise _err("invalid_field", "network.instances", "network.instances 必须是数组")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        path = f"network.instances[{index}]"
        mapping = _require_mapping(item, path)
        _reject_unknown(mapping, {"id", "kind", "version", "basis", "params"}, path)
        instance_id = _require_str(mapping.get("id"), f"{path}.id")
        if instance_id in seen:
            raise _err(
                "duplicate_instance_id",
                f"{path}.id",
                f"重复的实例 ID {instance_id!r}",
            )
        seen.add(instance_id)
        kind = mapping.get("kind")
        if not isinstance(kind, str) or kind not in catalog:
            raise _err(
                "unsupported_device_kind",
                f"{path}.kind",
                f"不支持的器件类型 {kind!r}",
            )
        entry = catalog[kind]
        version = mapping.get("version", entry["version"])
        if isinstance(version, bool) or not isinstance(version, int):
            raise _err("invalid_field", f"{path}.version", f"{path}.version 必须是整数")
        if version != entry["version"]:
            raise _err(
                "unsupported_instance_version",
                f"{path}.version",
                f"{kind} 只支持版本 {entry['version']}",
            )
        basis = mapping.get("basis", DEFAULT_BASIS)
        if not isinstance(basis, str) or basis not in bases:
            raise _err(
                "undeclared_basis",
                f"{path}.basis",
                f"实例 {instance_id!r} 使用了未声明的基底 {basis!r}",
            )
        params = _parse_params(kind, mapping.get("params", {}), f"{path}.params")
        out.append(
            {
                "id": instance_id,
                "kind": kind,
                "version": version,
                "basis": basis,
                "params": params,
            }
        )
    return tuple(out)


def _port_by_name(kind: str, port: str) -> dict[str, Any] | None:
    for item in device_catalog()["devices"][kind]["ports"]:
        if item["name"] == port:
            return cast(dict[str, Any], item)
    return None


def _parse_connections(
    raw: Any, instances: Mapping[str, Mapping[str, Any]]
) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _err(
            "invalid_field", "network.connections", "network.connections 必须是数组"
        )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        path = f"network.connections[{index}]"
        mapping = _require_mapping(item, path)
        _reject_unknown(mapping, {"id", "source", "target"}, path)
        conn_id = _require_str(mapping.get("id"), f"{path}.id")
        if conn_id in seen:
            raise _err(
                "duplicate_connection_id",
                f"{path}.id",
                f"重复的连线 ID {conn_id!r}",
                connection_id=conn_id,
            )
        seen.add(conn_id)
        ends: list[list[str]] = []
        for key, expected_dir in (("source", "out"), ("target", "in")):
            epath = f"{path}.{key}"
            endpoint = mapping.get(key)
            if not isinstance(endpoint, list) or len(endpoint) != 2:
                raise _err(
                    "invalid_connection",
                    epath,
                    f"{epath} 必须是 [实例 ID, 端口名]",
                    connection_id=conn_id,
                )
            inst_id, port_name = endpoint
            if not isinstance(inst_id, str) or not isinstance(port_name, str):
                raise _err(
                    "invalid_connection",
                    epath,
                    f"{epath} 必须是 [实例 ID, 端口名]",
                    connection_id=conn_id,
                )
            if inst_id not in instances:
                raise _err(
                    "unknown_connection_endpoint",
                    f"{epath}[0]",
                    f"连线 {conn_id!r} 引用了不存在的实例 {inst_id!r}",
                    connection_id=conn_id,
                )
            kind = str(instances[inst_id]["kind"])
            port = _port_by_name(kind, port_name)
            if port is None or port["direction"] != expected_dir:
                raise _err(
                    "unknown_connection_endpoint",
                    f"{epath}[1]",
                    f"实例 {inst_id!r} 没有方向为 {expected_dir} 的端口 {port_name!r}",
                    connection_id=conn_id,
                )
            ends.append([inst_id, port_name])
        out.append({"id": conn_id, "source": ends[0], "target": ends[1]})
    return tuple(out)


def _parse_layout(
    raw: Any, instance_ids: set[str], connection_ids: set[str]
) -> dict[str, Any]:
    if raw is None:
        raw = {}
    mapping = _require_mapping(raw, "layout")
    _reject_unknown(mapping, {"title", "nodes", "view", "wires"}, "layout")
    title = mapping.get("title", "")
    if not isinstance(title, str):
        raise _err("invalid_field", "layout.title", "layout.title 必须是字符串")
    nodes_raw = _require_mapping(mapping.get("nodes", {}), "layout.nodes")
    nodes: dict[str, dict[str, Any]] = {}
    for node_id, item in nodes_raw.items():
        path = f"layout.nodes.{node_id}"
        if node_id not in instance_ids:
            raise _err(
                "unknown_layout_instance",
                path,
                f"布局引用了不存在的实例 {node_id!r}",
            )
        nm = _require_mapping(item, path)
        _reject_unknown(nm, {"name", "x", "y"}, path)
        display = nm.get("name", node_id)
        if not isinstance(display, str):
            raise _err("invalid_field", f"{path}.name", "显示名必须是字符串")
        x = _finite_real(nm.get("x", 0.0), f"{path}.x")
        y = _finite_real(nm.get("y", 0.0), f"{path}.y")
        nodes[node_id] = {
            "name": display,
            "x": max(-1e6, min(1e6, x)),
            "y": max(-1e6, min(1e6, y)),
        }
    view_raw = _require_mapping(mapping.get("view", {}), "layout.view")
    _reject_unknown(view_raw, {"x", "y", "zoom"}, "layout.view")
    zoom = _finite_real(view_raw.get("zoom", 1.0), "layout.view.zoom")
    if zoom <= 0:
        raise _err("invalid_parameter_value", "layout.view.zoom", "zoom 必须为正")
    view = {
        "x": _finite_real(view_raw.get("x", 0.0), "layout.view.x"),
        "y": _finite_real(view_raw.get("y", 0.0), "layout.view.y"),
        "zoom": max(0.05, min(8.0, zoom)),
    }
    wires_raw = _require_mapping(mapping.get("wires", {}), "layout.wires")
    wires: dict[str, dict[str, Any]] = {}
    for wire_id, item in wires_raw.items():
        path = f"layout.wires.{wire_id}"
        if wire_id not in connection_ids:
            raise _err(
                "unknown_wire_id", path, f"连线布局引用了不存在的连线 {wire_id!r}"
            )
        wm = _require_mapping(item, path)
        _reject_unknown(wm, {"points"}, path)
        points_raw = wm.get("points", [])
        if not isinstance(points_raw, list):
            raise _err("invalid_field", f"{path}.points", "折点必须是数组")
        points: list[list[float]] = []
        for pidx, point in enumerate(points_raw):
            ppath = f"{path}.points[{pidx}]"
            if not isinstance(point, list) or len(point) != 2:
                raise _err("invalid_field", ppath, "折点必须是 [x, y]")
            points.append(
                [
                    max(-1e6, min(1e6, _finite_real(point[0], f"{ppath}[0]"))),
                    max(-1e6, min(1e6, _finite_real(point[1], f"{ppath}[1]"))),
                ]
            )
        wires[wire_id] = {"points": points}
    return {"title": title, "nodes": nodes, "view": view, "wires": wires}


def _parse_observations(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    mapping = _require_mapping(raw, "observations")
    _reject_unknown(mapping, {"targets", "start_slot", "xingqi"}, "observations")
    targets_raw = mapping.get("targets", [])
    if not isinstance(targets_raw, list):
        raise _err("invalid_field", "observations.targets", "targets 必须是数组")
    targets: list[dict[str, Any]] = []
    for index, item in enumerate(targets_raw):
        path = f"observations.targets[{index}]"
        tm = _require_mapping(item, path)
        _reject_unknown(tm, {"name", "unit", "terms"}, path)
        name = _require_str(tm.get("name"), f"{path}.name")
        unit = tm.get("unit", "raw")
        if not isinstance(unit, str) or not unit:
            raise _err("invalid_field", f"{path}.unit", "unit 必须是非空字符串")
        terms_raw = tm.get("terms")
        if not isinstance(terms_raw, list):
            raise _err("invalid_field", f"{path}.terms", "terms 必须是数组")
        terms: list[dict[str, Any]] = []
        for tidx, term in enumerate(terms_raw):
            tpath = f"{path}.terms[{tidx}]"
            term_m = _require_mapping(term, tpath)
            _reject_unknown(term_m, {"instance", "port", "offset", "weight"}, tpath)
            instance = _require_str(term_m.get("instance"), f"{tpath}.instance")
            port = term_m.get("port", "out")
            if port is not None and not isinstance(port, str):
                raise _err("invalid_field", f"{tpath}.port", "port 必须是字符串或 null")
            offset = _nonneg_int(term_m.get("offset", 0), f"{tpath}.offset")
            weight = _finite_real(term_m.get("weight", 1.0), f"{tpath}.weight")
            terms.append(
                {"instance": instance, "port": port, "offset": offset, "weight": weight}
            )
        targets.append({"name": name, "unit": unit, "terms": terms})
    start_raw = mapping.get("start_slot")
    start: int | None = (
        None
        if start_raw is None
        else _nonneg_int(start_raw, "observations.start_slot")
    )
    xingqi_raw = mapping.get("xingqi")
    xingqi: dict[str, Any] | None
    if xingqi_raw is None:
        xingqi = None
    else:
        xm = _require_mapping(xingqi_raw, "observations.xingqi")
        _reject_unknown(xm, {"roles", "readout_offset"}, "observations.xingqi")
        roles_raw = _require_mapping(xm.get("roles", {}), "observations.xingqi.roles")
        _reject_unknown(roles_raw, {"A", "B", "C", "D"}, "observations.xingqi.roles")
        roles: dict[str, str | None] = {}
        for key in ("A", "B", "C", "D"):
            value = roles_raw.get(key)
            if value is not None and (not isinstance(value, str) or not value):
                raise _err(
                    "invalid_field",
                    f"observations.xingqi.roles.{key}",
                    f"角色 {key} 必须是非空实例 ID 或 null",
                )
            roles[key] = value
        readout_offset = _nonneg_int(
            xm.get("readout_offset", 128), "observations.xingqi.readout_offset"
        )
        xingqi = {"roles": roles, "readout_offset": readout_offset}
    return {"targets": targets, "start_slot": start, "xingqi": xingqi}


def _parse_run_defaults(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    mapping = _require_mapping(raw, "run_defaults")
    allowed = {
        "mode", "warmup_slots", "acquisition_slots", "history",
        "budget_bytes", "seed", "repeat", "gate_impl", "check_policy",
        "quadratures",
    }
    _reject_unknown(mapping, allowed, "run_defaults")
    mode = mapping.get("mode", "sample")
    if mode not in ("theory", "sample"):
        raise _err("invalid_field", "run_defaults.mode", "mode 必须是 theory 或 sample")
    warmup = _nonneg_int(mapping.get("warmup_slots", 0), "run_defaults.warmup_slots")
    acquisition = _nonneg_int(
        mapping.get("acquisition_slots", 8),
        "run_defaults.acquisition_slots",
        minimum=1,
    )
    history = mapping.get("history", "bounded")
    if history not in ("bounded", "full"):
        raise _err(
            "invalid_field", "run_defaults.history", "history 必须是 bounded 或 full"
        )
    budget_raw = mapping.get("budget_bytes")
    budget: int | None
    if budget_raw is None:
        budget = None
    else:
        budget = _nonneg_int(budget_raw, "run_defaults.budget_bytes", minimum=1)
    seed = _nonneg_int(mapping.get("seed", 0), "run_defaults.seed")
    repeat = _nonneg_int(mapping.get("repeat", 0), "run_defaults.repeat")
    gate_impl = mapping.get("gate_impl", "local")
    if gate_impl not in ("local", "dense"):
        raise _err(
            "invalid_field", "run_defaults.gate_impl", "gate_impl 必须是 local 或 dense"
        )
    check_policy = mapping.get("check_policy", "slot")
    if check_policy not in ("slot", "strict"):
        raise _err(
            "invalid_field",
            "run_defaults.check_policy",
            "check_policy 必须是 slot 或 strict",
        )
    quads_raw = mapping.get("quadratures", ["x"])
    if not isinstance(quads_raw, list):
        raise _err(
            "invalid_field", "run_defaults.quadratures", "quadratures 必须是数组"
        )
    quads: list[str] = []
    for index, quad in enumerate(quads_raw):
        if quad not in ("x", "p") or quad in quads:
            raise _err(
                "invalid_field",
                f"run_defaults.quadratures[{index}]",
                "quadrature 只能是互不重复的 x 或 p",
            )
        quads.append(quad)
    return {
        "mode": mode,
        "warmup_slots": warmup,
        "acquisition_slots": acquisition,
        "history": history,
        "budget_bytes": budget,
        "seed": seed,
        "repeat": repeat,
        "gate_impl": gate_impl,
        "check_policy": check_policy,
        "quadratures": quads,
    }


def parse_design(raw: Mapping[str, Any]) -> NetworkDesign:
    """Parse and structurally validate an ``optical_network_v1`` mapping.

    Unconnected ports are legal drafts; malformed shapes, unknown fields,
    duplicate IDs and unsupported versions raise :class:`NetworkDesignError`
    with a field path.  The input mapping is never mutated.
    """

    if not isinstance(raw, Mapping):
        raise _err("invalid_design", "", "设计文件必须是 JSON 对象")
    schema = raw.get("schema")
    if not isinstance(schema, str) or not schema:
        raise _err("invalid_schema", "schema", "缺少 schema 字段")
    if schema != SCHEMA:
        if schema == "circuit_v1":
            raise _err(
                "unsupported_schema",
                "schema",
                (
                    "这是旧五线谱电路文件（circuit_v1），请从旧工作台入口载入；"
                    "本工作台使用 optical_network_v1"
                ),
            )
        raise _err(
            "unsupported_schema",
            "schema",
            f"不支持的文件格式 {schema!r}，需要 {SCHEMA}",
        )
    _reject_unknown(
        raw,
        {
            "schema", "design_id", "revision", "library_version",
            "network", "layout", "observations", "run_defaults",
        },
        "",
    )
    design_id = _require_str(raw.get("design_id"), "design_id")
    revision = _nonneg_int(raw.get("revision", 0), "revision")
    library_version = raw.get("library_version", LIBRARY_VERSION)
    if not isinstance(library_version, str):
        raise _err("invalid_field", "library_version", "library_version 必须是字符串")
    if library_version != LIBRARY_VERSION:
        raise _err(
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
        network_raw.get("clock_period_s", DEFAULT_CLOCK_PERIOD_S),
        "network.clock_period_s",
    )
    if clock <= 0:
        raise _err(
            "invalid_parameter_value",
            "network.clock_period_s",
            "clock_period_s 必须为正",
        )
    bases = _parse_bases(network_raw.get("bases"))
    base_names = {b["name"] for b in bases}
    catalog = device_catalog()["devices"]
    instances = _parse_instances(network_raw.get("instances", []), catalog, base_names)
    by_id = {item["id"]: item for item in instances}
    connections = _parse_connections(network_raw.get("connections", []), by_id)
    external = network_raw.get("external_ports", [])
    if not isinstance(external, list):
        raise _err(
            "invalid_field", "network.external_ports", "external_ports 必须是数组"
        )
    if external:
        raise _err(
            "unsupported_external_ports",
            "network.external_ports",
            "当前版本不支持把未实现封装当作有效器件，请先留空 external_ports",
        )
    layout = _parse_layout(raw.get("layout"), set(by_id), {c["id"] for c in connections})
    observations = _parse_observations(raw.get("observations"))
    run_defaults = _parse_run_defaults(raw.get("run_defaults"))
    return NetworkDesign(
        design_id=design_id,
        revision=revision,
        library_version=library_version,
        clock_period_s=clock,
        bases=bases,
        instances=instances,
        connections=connections,
        layout=layout,
        observations=observations,
        run_defaults=run_defaults,
    )


def dump_design(design: NetworkDesign) -> dict[str, Any]:
    """Serialize a design to a JSON-safe dict (fresh copy)."""

    if not isinstance(design, NetworkDesign):
        raise TypeError("dump_design expects a NetworkDesign")
    return {
        "schema": design.schema,
        "design_id": design.design_id,
        "revision": design.revision,
        "library_version": design.library_version,
        "network": {
            "clock_period_s": design.clock_period_s,
            "bases": copy.deepcopy(list(design.bases)),
            "instances": copy.deepcopy(list(design.instances)),
            "connections": copy.deepcopy(list(design.connections)),
            "external_ports": [],
        },
        "layout": copy.deepcopy(design.layout),
        "observations": copy.deepcopy(design.observations),
        "run_defaults": copy.deepcopy(design.run_defaults),
    }


def _readout_from_dict(value: Mapping[str, Any]) -> ReadoutRef:
    return ReadoutRef(
        instance=str(value["instance"]),
        port=value.get("port"),
        gain=float(value["gain"]),
        offset=float(value["offset"]),
        visible_after=int(value["visible_after"]),
        control_delay=int(value["control_delay"]),
        initial=None if value.get("initial") is None else float(value["initial"]),
    )


def _require_param(item: Mapping[str, Any], name: str, kind: str) -> Any:
    params = item["params"]
    if name in params:
        return params[name]
    raise NetworkError(
        f"{item['id']}.{name}: missing parameter for {kind}",
        instance=str(item["id"]),
        port=name,
        reason="missing_parameter",
    )


def _convert(item: Mapping[str, Any]) -> Instance:
    kind = str(item["kind"])
    ident = str(item["id"])
    basis = str(item["basis"])

    def control(name: str) -> Any:
        value = _require_param(item, name, kind)
        if isinstance(value, Mapping) and "$readout" in value:
            return _readout_from_dict(value["$readout"])
        if kind == "displace":
            return complex(value[0], value[1])
        return float(value)

    if kind == "vacuum":
        return vacuum_source(ident, basis=basis)
    if kind == "coherent":
        alpha = _require_param(item, "alpha", kind)
        return coherent_source(ident, complex(alpha[0], alpha[1]), basis=basis)
    if kind == "squeezed":
        r = float(_require_param(item, "r", kind))
        phi = float(_require_param(item, "phi", kind))
        return squeezed_source(ident, r, phi, basis=basis)
    if kind == "beamsplitter":
        return beamsplitter(ident, control("theta"), control("phi"), basis=basis)
    if kind == "phase":
        return phase_shifter(ident, control("theta"), basis=basis)
    if kind == "displace":
        alpha_value = _require_param(item, "alpha", kind)
        if isinstance(alpha_value, Mapping) and "$readout" in alpha_value:
            alpha_arg: Any = _readout_from_dict(alpha_value["$readout"])
        else:
            alpha_arg = complex(alpha_value[0], alpha_value[1])
        return displacement(ident, alpha_arg, basis=basis)
    if kind == "loss":
        return loss(ident, float(_require_param(item, "T", kind)), basis=basis)
    if kind == "delay":
        return delay(ident, int(_require_param(item, "d", kind)), basis=basis)
    if kind == "homodyne":
        return homodyne(ident, control("phi"), basis=basis)
    if kind == "heterodyne":
        return heterodyne(ident, basis=basis)
    if kind == "keep":
        return keep(ident, basis=basis)
    if kind == "discard":
        return discard(ident, basis=basis)
    raise NetworkError(
        f"{ident}: device kind {kind!r} is not executable",
        instance=ident,
        reason="unsupported_device",
    )


def build_network(design: NetworkDesign) -> Network:
    """Build the core :class:`Network` for a parsed design.

    The core name is always the empty string; display title and layout stay
    in the file layer.  Structural/parameter errors from the kernel are
    propagated unchanged (with ``instance``/``port``/``reason``).
    """

    if not isinstance(design, NetworkDesign):
        raise TypeError("build_network expects a NetworkDesign")
    bases = tuple(
        BasisSpec(
            name=str(item["name"]),
            kind=str(item["kind"]),
            orthogonal=bool(item["orthogonal"]),
            windows=tuple((int(w[0]), int(w[1])) for w in item["windows"]),
            period_s=(
                None if item.get("period_s") is None else float(item["period_s"])
            ),
        )
        for item in design.bases
    )
    instances = tuple(_convert(item) for item in design.instances)
    connections = tuple(
        Connection(
            source=(str(c["source"][0]), str(c["source"][1])),
            target=(str(c["target"][0]), str(c["target"][1])),
        )
        for c in design.connections
    )
    return Network(
        instances=instances,
        connections=connections,
        clock_period_s=float(design.clock_period_s),
        bases=bases,
        name="",
    )
