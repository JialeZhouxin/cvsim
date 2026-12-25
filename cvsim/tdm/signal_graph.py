"""P8A signal graph: four signal classes, strict ports and lossless projects.

``signal_graph_v1`` stores only new engineering signal devices, their
connections and external bindings to physical optical leaves.  It never copies
the optical topology.  Validation locates both ends of every mismatch and
rejects implicit optical fan-out, missing mode-match evidence, analog unit
changes without a converter and malformed versions or values.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from cvsim.tdm.catalog import (
    DEFAULT_CLOCK_PERIOD_S,
    SIGNAL_CATALOG_VERSION,
    SIGNAL_KINDS,
    signal_device_catalog,
)
from cvsim.tdm.errors import TdmError
from cvsim.tdm.temporal_modes import (
    MODE_BASIS_VERSION,
    mode_identity_matches,
    phase_reference_matches,
    polarization_matches,
)

SIGNAL_GRAPH_VERSION = "signal_graph_v1"
_MAX_DEFINITION_DEPTH = 8
_MAX_SCOPE_DEVICES = 512
_MAX_SCOPE_CONNECTIONS = 1024


class SignalGraphError(TdmError):
    """Structured signal graph error with both endpoint locations."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "signal_graph_invalid",
        location: str = "",
        instance: str | None = None,
        port: str | None = None,
        source_instance: str | None = None,
        source_port: str | None = None,
        target_instance: str | None = None,
        target_port: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.location = location
        self.instance = instance
        self.port = port
        self.source_instance = source_instance
        self.source_port = source_port
        self.target_instance = target_instance
        self.target_port = target_port
        self.details = dict(details or {})
        super().__init__(f"{location + ': ' if location else ''}{message}")

    def to_diagnostic(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "path": self.location or None,
            "instance": self.instance or self.source_instance or self.target_instance,
            "port": self.port or self.source_port or self.target_port,
            "source_instance": self.source_instance,
            "source_port": self.source_port,
            "target_instance": self.target_instance,
            "target_port": self.target_port,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class SignalPort:
    """One declared signal port with class-specific metadata."""

    name: str
    direction: str
    signal: str
    unit: str
    clock: str
    fanout: str
    metadata: Mapping[str, Any]
    internal: tuple[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "direction": self.direction,
            "signal": self.signal,
            "unit": self.unit,
            "clock": self.clock,
            "fanout": self.fanout,
            "metadata": copy.deepcopy(dict(self.metadata)),
        }
        if self.internal is not None:
            payload["internal"] = list(self.internal)
        return payload


@dataclass(frozen=True)
class SignalDevice:
    """One signal device instance (leaf or component reference)."""

    id: str
    kind: str
    params: Mapping[str, Any]
    ports: tuple[SignalPort, ...]
    physical_ref: str | None = None
    source: str | None = None
    calibration_version: str | None = None
    reference_plane: str | None = None
    definition_id: str | None = None
    definition_version: int | None = None
    physical_map: Mapping[str, Any] = field(default_factory=dict)
    raw_extra: Mapping[str, Any] = field(default_factory=dict)

    def port(self, name: str) -> SignalPort | None:
        for item in self.ports:
            if item.name == name:
                return item
        return None


@dataclass(frozen=True)
class SignalConnection:
    id: str
    source: tuple[str, str]
    target: tuple[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "source": list(self.source), "target": list(self.target)}


@dataclass(frozen=True)
class ExternalBinding:
    id: str
    device: str
    port: str
    physical_instance: str
    physical_port: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "device": self.device,
            "port": self.port,
            "physical_instance": self.physical_instance,
            "physical_port": self.physical_port,
        }


@dataclass(frozen=True)
class SignalDefinition:
    definition_id: str
    version: int
    devices: tuple[SignalDevice, ...]
    connections: tuple[SignalConnection, ...]
    ports: tuple[SignalPort, ...]
    physical_map: Mapping[str, Any]
    raw: Mapping[str, Any]
    bindings: tuple[ExternalBinding, ...] = ()

    @property
    def key(self) -> tuple[str, int]:
        return (self.definition_id, self.version)

    def port(self, name: str) -> SignalPort | None:
        for item in self.ports:
            if item.name == name:
                return item
        return None


@dataclass(frozen=True)
class SignalGraph:
    """Validated, immutable signal graph with physical fingerprint."""

    version: str
    clock_period_s: float
    devices: tuple[SignalDevice, ...]
    connections: tuple[SignalConnection, ...]
    bindings: tuple[ExternalBinding, ...]
    definitions: tuple[SignalDefinition, ...]
    fingerprint: str
    raw: Mapping[str, Any] = field(default_factory=dict)
    version_tag: str = SIGNAL_CATALOG_VERSION

    def device_map(self) -> dict[str, SignalDevice]:
        return {item.id: item for item in self.devices}

    def binding_map(self) -> dict[str, ExternalBinding]:
        return {item.id: item for item in self.bindings}


# ---------------------------------------------------------------------------
# Strict value/parameter validation
# ---------------------------------------------------------------------------


def _err(message: str, *, code: str, location: str, **kwargs: Any) -> SignalGraphError:
    return SignalGraphError(message, code=code, location=location, **kwargs)


def _finite_real(value: Any, location: str, *, instance: str | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _err(
            "必须是实数（拒绝布尔）", code="invalid_type", location=location, instance=instance
        )
    number = float(value)
    if not math.isfinite(number):
        raise _err("必须是有限实数", code="invalid_value", location=location, instance=instance)
    return number


def _integer(value: Any, location: str, *, instance: str | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _err(
            "必须是整数（拒绝布尔）", code="invalid_type", location=location, instance=instance
        )
    return int(value)


def _string(value: Any, location: str, *, instance: str | None = None) -> str:
    if not isinstance(value, str) or value == "":
        raise _err("必须是非空字符串", code="invalid_type", location=location, instance=instance)
    return value


def _validate_windows(
    value: Any, location: str, *, instance: str | None, period_s: float
) -> list[dict[str, Any]]:
    if value is None:
        raise _err("缺少 windows", code="missing_field", location=location, instance=instance)
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or not value:
        raise _err(
            "windows 必须是非空数组", code="invalid_type", location=location, instance=instance
        )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        loc = f"{location}[{index}]"
        if not isinstance(item, Mapping):
            raise _err("窗口必须是对象", code="invalid_type", location=loc, instance=instance)
        unknown = set(map(str, item)) - {"name", "start_s", "stop_s", "integration"}
        if unknown:
            raise _err(
                f"不支持的窗口字段 {sorted(unknown)}",
                code="unsupported_field",
                location=loc,
                instance=instance,
            )
        name = item.get("name", f"w{index}")
        if not isinstance(name, str) or not name:
            raise _err(
                "窗口名必须是非空字符串",
                code="invalid_type",
                location=f"{loc}.name",
                instance=instance,
            )
        if name in seen:
            raise _err(
                f"重复的窗口名 {name!r}",
                code="duplicate_window",
                location=f"{loc}.name",
                instance=instance,
            )
        seen.add(name)
        start = _finite_real(item.get("start_s"), f"{loc}.start_s", instance=instance)
        stop = _finite_real(item.get("stop_s"), f"{loc}.stop_s", instance=instance)
        if start < 0.0:
            raise _err(
                "窗口起点不能为负",
                code="negative_delay",
                location=f"{loc}.start_s",
                instance=instance,
            )
        if stop <= start:
            raise _err(
                "窗口必须满足 stop_s > start_s",
                code="invalid_value",
                location=loc,
                instance=instance,
            )
        if stop > period_s + 1e-18:
            raise _err(
                "窗口必须落在槽周期内",
                code="invalid_value",
                location=f"{loc}.stop_s",
                instance=instance,
            )
        integration = item.get("integration", "rectangular")
        if integration not in {"rectangular", "midpoint"}:
            raise _err(
                f"不支持的积分规则 {integration!r}",
                code="invalid_value",
                location=f"{loc}.integration",
                instance=instance,
            )
        out.append({"name": name, "start_s": start, "stop_s": stop, "integration": integration})
    return out


def _validate_param_value(
    name: str,
    raw: Any,
    spec: Mapping[str, Any],
    *,
    location: str,
    instance: str,
    period_s: float,
) -> Any:
    type_ = str(spec["type"])
    domain = spec.get("domain") or {}
    if type_ == "real":
        number = _finite_real(raw, location, instance=instance)
        kind = domain.get("kind")
        if kind == "range":
            if number < float(domain["min"]) or number > float(domain["max"]):
                raise _err(
                    f"参数 {name} 必须在 [{domain['min']}, {domain['max']}] 内",
                    code="invalid_value",
                    location=location,
                    instance=instance,
                )
        elif kind == "positive" and number <= 0.0:
            raise _err(
                f"参数 {name} 必须为正", code="invalid_value", location=location, instance=instance
            )
        elif kind == "nonnegative" and number < 0.0:
            raise _err(
                f"参数 {name} 不能为负", code="negative_delay", location=location, instance=instance
            )
        return number
    if type_ == "integer":
        number = _integer(raw, location, instance=instance)
        if domain.get("kind") == "enum" and number not in domain["values"]:
            raise _err(
                f"参数 {name} 只能是 {domain['values']}",
                code="invalid_value",
                location=location,
                instance=instance,
            )
        if "min" in domain and number < int(domain["min"]):
            raise _err(
                f"参数 {name} 不能小于 {domain['min']}",
                code="invalid_value",
                location=location,
                instance=instance,
            )
        if "max" in domain and number > int(domain["max"]):
            raise _err(
                f"参数 {name} 不能大于 {domain['max']}",
                code="invalid_value",
                location=location,
                instance=instance,
            )
        return number
    if type_ == "bool":
        if not isinstance(raw, bool):
            raise _err("必须是布尔值", code="invalid_type", location=location, instance=instance)
        return bool(raw)
    if type_ == "string":
        if not isinstance(raw, str):
            raise _err("必须是字符串", code="invalid_type", location=location, instance=instance)
        if domain.get("kind") == "enum" and raw not in domain["values"]:
            raise _err(
                f"参数 {name} 只能是 {domain['values']}",
                code="invalid_value",
                location=location,
                instance=instance,
            )
        return raw
    if type_ == "real_list":
        if raw is None:
            return None
        if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
            raise _err("必须是实数数组", code="invalid_type", location=location, instance=instance)
        return [
            _finite_real(item, f"{location}[{i}]", instance=instance) for i, item in enumerate(raw)
        ]
    if type_ == "windows":
        return _validate_windows(raw, location, instance=instance, period_s=period_s)
    raise _err(
        f"未知参数类型 {type_!r}", code="invalid_value", location=location, instance=instance
    )


def _validate_device_params(
    kind: str,
    raw: Any,
    specs: Mapping[str, Mapping[str, Any]],
    *,
    device_id: str,
    period_s: float,
) -> dict[str, Any]:
    loc = f"{device_id}.params"
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise _err("params 必须是对象", code="invalid_type", location=loc, instance=device_id)
    unknown = sorted(set(map(str, raw)) - set(specs))
    if unknown:
        raise _err(
            f"器件 {kind} 不支持参数 {unknown[0]!r}",
            code="unsupported_field",
            location=f"{loc}.{unknown[0]}",
            instance=device_id,
        )
    out: dict[str, Any] = {}
    for name, spec in specs.items():
        if name in raw:
            out[name] = _validate_param_value(
                name,
                raw[name],
                spec,
                location=f"{loc}.{name}",
                instance=device_id,
                period_s=period_s,
            )
        elif spec.get("required"):
            raise _err(
                f"缺少参数 {name}",
                code="missing_field",
                location=f"{loc}.{name}",
                instance=device_id,
            )
        elif spec.get("default") is not None:
            out[name] = copy.deepcopy(spec["default"])
    # Kind-specific cross-field validation.
    if kind == "adc":
        if out["vmax"] <= out["vmin"]:
            raise _err(
                "ADC 量程要求 vmax > vmin", code="invalid_value", location=loc, instance=device_id
            )
        thresholds = out.get("thresholds") or []
        if out["encoding"] == "explicit_device_codebook":
            if len(thresholds) != (1 << int(out["bits"])) + 1:
                raise _err(
                    "explicit_device_codebook 需要 2**bits+1 个阈值",
                    code="invalid_value",
                    location=f"{loc}.thresholds",
                    instance=device_id,
                )
            if any(thresholds[i] >= thresholds[i + 1] for i in range(len(thresholds) - 1)):
                raise _err(
                    "阈值必须严格递增",
                    code="invalid_value",
                    location=f"{loc}.thresholds",
                    instance=device_id,
                )
        elif thresholds:
            raise _err(
                "thresholds 仅用于 explicit_device_codebook",
                code="invalid_value",
                location=f"{loc}.thresholds",
                instance=device_id,
            )
    elif kind == "linear_filter":
        model = out["model"]
        if model == "single_pole" and out.get("fc_hz") is None and out.get("bandwidth_hz") is None:
            raise _err(
                "single_pole 滤波器缺少 fc_hz 或 bandwidth_hz",
                code="missing_field",
                location=loc,
                instance=device_id,
            )
        if model == "fir" and not out.get("fir_coeffs"):
            raise _err(
                "fir 滤波器缺少 fir_coeffs",
                code="missing_field",
                location=f"{loc}.fir_coeffs",
                instance=device_id,
            )
        if (
            model == "delay_only"
            and out.get("delay_s", 0.0) <= 0.0
            and int(out.get("delay_slots", 0)) <= 0
        ):
            raise _err(
                "delay_only 滤波器需要正延时",
                code="invalid_value",
                location=loc,
                instance=device_id,
            )
    elif (
        kind == "control_delay"
        and out.get("delay_slots", 0) <= 0
        and out.get("delay_s", 0.0) <= 0.0
    ):
        raise _err("控制延时必须严格为正", code="invalid_value", location=loc, instance=device_id)
    return out


# ---------------------------------------------------------------------------
# Scope parsing
# ---------------------------------------------------------------------------


def _catalog() -> dict[str, dict[str, Any]]:
    return dict(signal_device_catalog()["devices"])


def _merge_port_metadata(
    metadata: Mapping[str, Any], overrides: Mapping[str, Any], *, location: str, instance: str
) -> dict[str, Any]:
    out = copy.deepcopy(dict(metadata))
    out.update(copy.deepcopy(dict(overrides)))
    return out


def _port_from_dict(raw: Mapping[str, Any], *, location: str, instance: str) -> SignalPort:
    allowed = {"name", "direction", "signal", "unit", "clock", "fanout", "metadata", "internal"}
    unknown = set(map(str, raw)) - allowed
    if unknown:
        raise _err(
            f"端口含未知字段 {sorted(unknown)}",
            code="unsupported_field",
            location=location,
            instance=instance,
        )
    name = _string(raw.get("name"), f"{location}.name", instance=instance)
    direction = raw.get("direction")
    if direction not in {"in", "out"}:
        raise _err(
            "端口方向必须是 in 或 out",
            code="invalid_direction",
            location=f"{location}.direction",
            instance=instance,
        )
    signal = raw.get("signal")
    if signal not in SIGNAL_KINDS:
        raise _err(
            f"不支持的信号种类 {signal!r}",
            code="invalid_signal",
            location=f"{location}.signal",
            instance=instance,
        )
    unit = raw.get("unit")
    if not isinstance(unit, str) or not unit:
        raise _err(
            "端口 unit 必须是非空字符串",
            code="invalid_type",
            location=f"{location}.unit",
            instance=instance,
        )
    clock = raw.get("clock", "network")
    if not isinstance(clock, str) or not clock:
        raise _err(
            "端口 clock 必须是非空字符串",
            code="invalid_type",
            location=f"{location}.clock",
            instance=instance,
        )
    fanout = raw.get("fanout")
    if fanout is None:
        fanout = "readonly_fanout" if signal == "digital" else "single"
    if fanout not in {"single", "readonly_fanout"}:
        raise _err(
            "fanout 只能是 single 或 readonly_fanout",
            code="invalid_value",
            location=f"{location}.fanout",
            instance=instance,
        )
    metadata = raw.get("metadata", {})
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, Mapping):
        raise _err(
            "metadata 必须是对象",
            code="invalid_type",
            location=f"{location}.metadata",
            instance=instance,
        )
    internal_raw = raw.get("internal")
    internal: tuple[str, str] | None = None
    if internal_raw is not None:
        if (
            not isinstance(internal_raw, (list, tuple))
            or len(internal_raw) != 2
            or not all(isinstance(x, str) and x for x in internal_raw)
        ):
            raise _err(
                "端口 internal 必须是 [器件 ID, 端口名]",
                code="invalid_field",
                location=f"{location}.internal",
                instance=instance,
            )
        internal = (str(internal_raw[0]), str(internal_raw[1]))
    return SignalPort(
        name=name,
        direction=direction,
        signal=signal,
        unit=unit,
        clock=clock,
        fanout=fanout,
        metadata=MappingProxyType(copy.deepcopy(dict(metadata))),
        internal=internal,
    )


def _validate_port_metadata_keys(
    port: SignalPort, meta: Mapping[str, Any], *, location: str, instance: str
) -> None:
    allowed = {
        "wavelength_m",
        "polarization",
        "basis",
        "width_s",
        "basis_version",
        "phase_reference",
        "reference_plane",
        "encoding",
        "sample_timing",
        "available_lag_s",
        "target",
        "param",
        "unit",
        "hold",
    }
    unknown = set(map(str, meta)) - allowed
    if unknown:
        raise _err(
            f"端口元数据含未知字段 {sorted(unknown)}",
            code="unsupported_field",
            location=location,
            instance=instance,
        )
    if port.signal == "optical":
        if "wavelength_m" in meta and meta["wavelength_m"] is not None:
            wavelength = _finite_real(
                meta["wavelength_m"], f"{location}.wavelength_m", instance=instance
            )
            if wavelength <= 0.0:
                raise _err(
                    "波长必须为正",
                    code="invalid_value",
                    location=f"{location}.wavelength_m",
                    instance=instance,
                )
        if (
            "polarization" in meta
            and meta["polarization"] is not None
            and not isinstance(meta["polarization"], str)
        ):
            raise _err(
                "polarization 必须是字符串",
                code="invalid_type",
                location=f"{location}.polarization",
                instance=instance,
            )
        if "basis" in meta and meta["basis"] is not None and not isinstance(meta["basis"], str):
            raise _err(
                "basis 必须是字符串",
                code="invalid_type",
                location=f"{location}.basis",
                instance=instance,
            )
        if "width_s" in meta and meta["width_s"] is not None:
            width = _finite_real(meta["width_s"], f"{location}.width_s", instance=instance)
            if width <= 0.0:
                raise _err(
                    "width_s 必须为正",
                    code="invalid_value",
                    location=f"{location}.width_s",
                    instance=instance,
                )
        if (
            "basis_version" in meta
            and meta["basis_version"] is not None
            and not isinstance(meta["basis_version"], str)
        ):
            raise _err(
                "basis_version 必须是字符串",
                code="invalid_type",
                location=f"{location}.basis_version",
                instance=instance,
            )
        if (
            "phase_reference" in meta
            and meta["phase_reference"] is not None
            and not isinstance(meta["phase_reference"], str)
        ):
            raise _err(
                "phase_reference 必须是字符串",
                code="invalid_type",
                location=f"{location}.phase_reference",
                instance=instance,
            )


def _parse_scope(
    devices_raw: Any,
    connections_raw: Any,
    bindings_raw: Any,
    *,
    location: str,
    defs: Mapping[tuple[str, int], SignalDefinition],
    def_port_map: Mapping[str, tuple[str, str]] | None = None,
    period_s: float,
    is_definition: bool = False,
) -> tuple[
    tuple[SignalDevice, ...],
    tuple[SignalConnection, ...],
    tuple[ExternalBinding, ...],
    tuple[SignalPort, ...],
]:
    catalog = _catalog()
    if devices_raw is None:
        devices_raw = []
    if not isinstance(devices_raw, list):
        raise _err("devices 必须是数组", code="invalid_type", location=f"{location}.devices")
    if len(devices_raw) > _MAX_SCOPE_DEVICES:
        raise _err("器件数量超过上限", code="scale_limit", location=f"{location}.devices")
    devices: list[SignalDevice] = []
    port_specs: dict[str, dict[str, dict[str, Any]]] = {}
    device_raws: dict[str, Mapping[str, Any]] = {}
    seen_ids: set[str] = set()
    for index, item in enumerate(devices_raw):
        loc = f"{location}.devices[{index}]"
        if not isinstance(item, Mapping):
            raise _err("器件必须是对象", code="invalid_type", location=loc)
        device_id = _string(item.get("id"), f"{loc}.id")
        if device_id in seen_ids:
            raise _err(
                f"重复的器件 ID {device_id!r}",
                code="duplicate_device_id",
                location=f"{loc}.id",
                instance=device_id,
            )
        seen_ids.add(device_id)
        kind = item.get("kind")
        if not isinstance(kind, str) or not kind:
            raise _err(
                "缺少器件类型 kind",
                code="missing_field",
                location=f"{loc}.kind",
                instance=device_id,
            )
        raw_extra: dict[str, Any] = {}
        definition_id: str | None = None
        definition_version: int | None = None
        physical_map: dict[str, Any] = {}
        if kind == "component":
            allowed = {
                "id",
                "kind",
                "definition_id",
                "definition_version",
                "params",
                "physical_map",
                "note",
                "source",
                "calibration_version",
                "reference_plane",
            }
            unknown = set(map(str, item)) - allowed
            if unknown:
                raise _err(
                    f"不支持的字段 {sorted(unknown)}",
                    code="unsupported_field",
                    location=loc,
                    instance=device_id,
                )
            definition_id = _string(
                item.get("definition_id"), f"{loc}.definition_id", instance=device_id
            )
            definition_version = _integer(
                item.get("definition_version"), f"{loc}.definition_version", instance=device_id
            )
            definition = defs.get((definition_id, definition_version))
            if definition is None:
                raise _err(
                    f"缺少组合定义 {definition_id}@{definition_version}",
                    code="unknown_definition",
                    location=f"{loc}.definition_id",
                    instance=device_id,
                )
            raw_params = item.get("params", {})
            if not isinstance(raw_params, Mapping):
                raise _err(
                    "params 必须是对象",
                    code="invalid_type",
                    location=f"{loc}.params",
                    instance=device_id,
                )
            if raw_params:
                raise _err(
                    "当前信号组合器件不支持外部参数覆盖",
                    code="unsupported_parameter",
                    location=f"{loc}.params",
                    instance=device_id,
                )
            pm = item.get("physical_map", {})
            if pm is not None and not isinstance(pm, Mapping):
                raise _err(
                    "physical_map 必须是对象",
                    code="invalid_type",
                    location=f"{loc}.physical_map",
                    instance=device_id,
                )
            physical_map = copy.deepcopy(dict(pm or {}))
            ports_spec_list = [p.to_dict() for p in definition.ports]
            params: dict[str, Any] = {}
        else:
            allowed = {
                "id",
                "kind",
                "params",
                "physical_ref",
                "port_metadata",
                "source",
                "calibration_version",
                "reference_plane",
                "note",
                "efficiency",
            }
            unknown = set(map(str, item)) - allowed
            if unknown:
                raise _err(
                    f"不支持的字段 {sorted(unknown)}",
                    code="unsupported_field",
                    location=loc,
                    instance=device_id,
                )
            if "efficiency" in item and kind == "mixer_beamsplitter":
                claim = item.get("efficiency")
                if not isinstance(claim, Mapping):
                    raise _err(
                        "efficiency 必须是对象",
                        code="invalid_type",
                        location=f"{loc}.efficiency",
                        instance=device_id,
                    )
                allowed_claim = {
                    "value",
                    "already_included_in_optical_path",
                    "assumed_balanced",
                    "assumed_pd_equal",
                    "pd_responsivity",
                    "pd_polarity",
                    "replaces",
                    "source",
                    "calibration_version",
                }
                unknown_claim = set(map(str, claim)) - allowed_claim
                if unknown_claim:
                    raise _err(
                        f"efficiency 含未知字段 {sorted(unknown_claim)}",
                        code="unsupported_field",
                        location=f"{loc}.efficiency",
                        instance=device_id,
                    )
                if "value" in claim:
                    _finite_real(claim["value"], f"{loc}.efficiency.value", instance=device_id)
                for bkey in (
                    "already_included_in_optical_path",
                    "assumed_balanced",
                    "assumed_pd_equal",
                    "replaces",
                ):
                    if bkey in claim and not isinstance(claim[bkey], bool):
                        raise _err(
                            f"efficiency.{bkey} 必须是布尔值",
                            code="invalid_type",
                            location=f"{loc}.efficiency.{bkey}",
                            instance=device_id,
                        )
                if "pd_responsivity" in claim and not isinstance(claim["pd_responsivity"], Mapping):
                    raise _err(
                        "pd_responsivity 必须是对象",
                        code="invalid_type",
                        location=f"{loc}.efficiency.pd_responsivity",
                        instance=device_id,
                    )
                if "pd_polarity" in claim and not isinstance(claim["pd_polarity"], Mapping):
                    raise _err(
                        "pd_polarity 必须是对象",
                        code="invalid_type",
                        location=f"{loc}.efficiency.pd_polarity",
                        instance=device_id,
                    )
            entry = catalog.get(kind)
            if entry is None:
                raise _err(
                    f"不支持的信号器件类型 {kind!r}",
                    code="unsupported_device_kind",
                    location=f"{loc}.kind",
                    instance=device_id,
                )
            params = _validate_device_params(
                kind,
                item.get("params", {}),
                entry["params"],
                device_id=device_id,
                period_s=period_s,
            )
            ports_spec_list = copy.deepcopy(entry["ports"])
            # Apply device-level port unit override (linear_filter unit).
            if kind == "linear_filter" and params.get("unit", "any") != "any":
                for p in ports_spec_list:
                    p["unit"] = str(params["unit"])
            # ADC digital output metadata reflects declared params.
            if kind == "adc":
                for p in ports_spec_list:
                    if p["name"] == "out":
                        p["metadata"]["encoding"] = params["encoding"]
                        p["metadata"]["available_lag_s"] = params["delivery_latency_s"]
            if kind == "integrator":
                for p in ports_spec_list:
                    if p["name"] == "out":
                        p["metadata"]["encoding"] = (
                            "window_value_v1"
                            if params.get("output_mode") == "calibrated_analog"
                            else "code_window_v1"
                        )
        # Merge port_metadata overrides.
        override_map = item.get("port_metadata", {}) if kind != "component" else {}
        if override_map is None:
            override_map = {}
        if not isinstance(override_map, Mapping):
            raise _err(
                "port_metadata 必须是对象",
                code="invalid_type",
                location=f"{loc}.port_metadata",
                instance=device_id,
            )
        port_spec_by_name = {str(p["name"]): p for p in ports_spec_list}
        for pname, over in override_map.items():
            if str(pname) not in port_spec_by_name:
                raise _err(
                    f"port_metadata 引用不存在的端口 {pname!r}",
                    code="invalid_binding",
                    location=f"{loc}.port_metadata.{pname}",
                    instance=device_id,
                )
            if not isinstance(over, Mapping):
                raise _err(
                    "端口元数据覆盖必须是对象",
                    code="invalid_type",
                    location=f"{loc}.port_metadata.{pname}",
                    instance=device_id,
                )
            merged = _merge_port_metadata(
                port_spec_by_name[str(pname)].get("metadata", {}),
                over,
                location=f"{loc}.port_metadata.{pname}",
                instance=device_id,
            )
            port_spec_by_name[str(pname)]["metadata"] = merged
        ports: list[SignalPort] = []
        port_map: dict[str, dict[str, Any]] = {}
        for pname, pspec in port_spec_by_name.items():
            # Validate metadata after overrides (null values are detected later).
            port = _port_from_dict(
                {
                    "name": pname,
                    "direction": pspec["direction"],
                    "signal": pspec["signal"],
                    "unit": pspec["unit"],
                    "clock": pspec.get("clock", "network"),
                    "fanout": pspec.get("fanout"),
                    "metadata": pspec.get("metadata", {}),
                },
                location=f"{loc}.ports.{pname}",
                instance=device_id,
            )
            _validate_port_metadata_keys(
                port, port.metadata, location=f"{loc}.ports.{pname}.metadata", instance=device_id
            )
            ports.append(port)
            port_map[pname] = {
                "direction": port.direction,
                "signal": port.signal,
                "unit": port.unit,
                "clock": port.clock,
                "fanout": port.fanout,
                "metadata": copy.deepcopy(dict(port.metadata)),
            }
        if not is_definition and not ports:
            raise _err(
                "器件至少需要一个端口",
                code="invalid_value",
                location=f"{loc}.ports",
                instance=device_id,
            )
        ports_tuple = tuple(ports)
        device = SignalDevice(
            id=device_id,
            kind=kind,
            params=MappingProxyType(params),
            ports=ports_tuple,
            physical_ref=item.get("physical_ref")
            if isinstance(item.get("physical_ref"), str)
            else None,
            source=item.get("source") if isinstance(item.get("source"), str) else None,
            calibration_version=item.get("calibration_version")
            if isinstance(item.get("calibration_version"), str)
            else None,
            reference_plane=item.get("reference_plane")
            if isinstance(item.get("reference_plane"), str)
            else None,
            definition_id=definition_id,
            definition_version=definition_version,
            physical_map=MappingProxyType(physical_map),
            raw_extra=MappingProxyType(
                {
                    key: copy.deepcopy(value)
                    for key, value in item.items()
                    if key
                    in {
                        "physical_ref",
                        "source",
                        "calibration_version",
                        "reference_plane",
                        "port_metadata",
                        "note",
                        "efficiency",
                    }
                }
            ),
        )
        devices.append(device)
        port_specs[device_id] = port_map
        device_raws[device_id] = item
        if item.get("physical_ref") is not None and not isinstance(item.get("physical_ref"), str):
            raise _err(
                "physical_ref 必须是字符串",
                code="invalid_type",
                location=f"{loc}.physical_ref",
                instance=device_id,
            )
        if device.physical_ref is not None and device.physical_ref == "":
            raise _err(
                "physical_ref 不能为空",
                code="invalid_value",
                location=f"{loc}.physical_ref",
                instance=device_id,
            )

    device_by_id = {d.id: d for d in devices}
    if connections_raw is None:
        connections_raw = []
    if not isinstance(connections_raw, list):
        raise _err(
            "connections 必须是数组", code="invalid_type", location=f"{location}.connections"
        )
    if len(connections_raw) > _MAX_SCOPE_CONNECTIONS:
        raise _err("连线数量超过上限", code="scale_limit", location=f"{location}.connections")
    connections: list[SignalConnection] = []
    seen_conn: set[str] = set()
    for index, item in enumerate(connections_raw):
        loc = f"{location}.connections[{index}]"
        if not isinstance(item, Mapping):
            raise _err("连线必须是对象", code="invalid_type", location=loc)
        unknown = set(map(str, item)) - {"id", "source", "target"}
        if unknown:
            raise _err(
                f"不支持的连线字段 {sorted(unknown)}", code="unsupported_field", location=loc
            )
        conn_id = _string(item.get("id"), f"{loc}.id")
        if conn_id in seen_conn:
            raise _err(
                f"重复的连线 ID {conn_id!r}", code="duplicate_connection_id", location=f"{loc}.id"
            )
        seen_conn.add(conn_id)
        ends: list[tuple[str, str]] = []
        for key, expected_dir in (("source", "out"), ("target", "in")):
            epath = f"{loc}.{key}"
            endpoint = item.get(key)
            if (
                not isinstance(endpoint, (list, tuple))
                or len(endpoint) != 2
                or not isinstance(endpoint[0], str)
                or not isinstance(endpoint[1], str)
                or not endpoint[0]
                or not endpoint[1]
            ):
                raise _err(
                    f"{epath} 必须是 [实例 ID, 端口名]", code="invalid_connection", location=epath
                )
            inst_id, port_name = str(endpoint[0]), str(endpoint[1])
            if inst_id not in port_specs:
                raise _err(
                    f"连线 {conn_id!r} 引用了不存在的实例 {inst_id!r}",
                    code="unknown_connection_endpoint",
                    location=f"{epath}[0]",
                    instance=inst_id,
                    details={"connection_id": conn_id},
                )
            if port_name not in port_specs[inst_id]:
                raise _err(
                    f"连线 {conn_id!r} 引用了不存在的端口 {inst_id}.{port_name}",
                    code="unknown_connection_endpoint",
                    location=f"{epath}[1]",
                    instance=inst_id,
                    port=port_name,
                    details={"connection_id": conn_id},
                )
            port_info = port_specs[inst_id][port_name]
            if port_info["direction"] != expected_dir:
                other = "target" if key == "source" else "source"
                other_end = item.get(other)
                raise _err(
                    f"方向错误: {inst_id}.{port_name} 是 {port_info['direction']} 端口，"
                    f"不能作为 {key}",
                    code="direction_mismatch",
                    location=epath,
                    instance=inst_id,
                    port=port_name,
                    source_instance=str(other_end[0])
                    if isinstance(other_end, (list, tuple)) and other_end
                    else inst_id,
                    source_port=str(other_end[1])
                    if isinstance(other_end, (list, tuple)) and len(other_end) > 1
                    else port_name,
                    target_instance=inst_id,
                    target_port=port_name,
                    details={"connection_id": conn_id},
                )
            ends.append((inst_id, port_name))
        connections.append(SignalConnection(id=conn_id, source=ends[0], target=ends[1]))

    # External bindings.
    if bindings_raw is None:
        bindings_raw = []
    if not isinstance(bindings_raw, list):
        raise _err("bindings 必须是数组", code="invalid_type", location=f"{location}.bindings")
    bindings: list[ExternalBinding] = []
    seen_bind: set[str] = set()
    bound_ports: set[tuple[str, str]] = set()
    for index, item in enumerate(bindings_raw):
        loc = f"{location}.bindings[{index}]"
        if not isinstance(item, Mapping):
            raise _err("外部绑定必须是对象", code="invalid_type", location=loc)
        unknown = set(map(str, item)) - {
            "id",
            "device",
            "port",
            "physical_instance",
            "physical_port",
            "note",
        }
        if unknown:
            raise _err(
                f"不支持的外部绑定字段 {sorted(unknown)}", code="unsupported_field", location=loc
            )
        bid = _string(item.get("id"), f"{loc}.id")
        if bid in seen_bind:
            raise _err(
                f"重复的外部绑定 ID {bid!r}", code="duplicate_binding_id", location=f"{loc}.id"
            )
        seen_bind.add(bid)
        dev_id = _string(item.get("device"), f"{loc}.device")
        port_name = _string(item.get("port"), f"{loc}.port")
        if dev_id not in port_specs:
            raise _err(
                f"外部绑定 {bid!r} 引用了不存在的器件 {dev_id!r}",
                code="invalid_binding",
                location=f"{loc}.device",
                details={"binding_id": bid},
            )
        if port_name not in port_specs[dev_id]:
            raise _err(
                f"外部绑定 {bid!r} 引用了不存在的端口 {dev_id}.{port_name}",
                code="invalid_binding",
                location=f"{loc}.port",
                instance=dev_id,
                port=port_name,
                details={"binding_id": bid},
            )
        if (dev_id, port_name) in bound_ports:
            raise _err(
                f"端口 {dev_id}.{port_name} 被多个外部绑定占用",
                code="duplicate_binding_port",
                location=loc,
                instance=dev_id,
                port=port_name,
                details={"binding_id": bid},
            )
        bound_ports.add((dev_id, port_name))
        if "physical_instance" not in item or "physical_port" not in item:
            raise _err(
                f"外部绑定 {bid!r} 缺少 physical_instance 或 physical_port",
                code="invalid_binding",
                location=loc,
                details={"binding_id": bid},
            )
        for field_name in ("physical_instance", "physical_port"):
            raw_phys = item.get(field_name)
            if not isinstance(raw_phys, str) or raw_phys == "":
                raise _err(
                    f"外部绑定 {bid!r} 的 {field_name} 必须是非空字符串",
                    code="invalid_binding",
                    location=f"{loc}.{field_name}",
                    details={"binding_id": bid},
                )
        phys_inst = str(item["physical_instance"])
        phys_port = str(item["physical_port"])
        bindings.append(
            ExternalBinding(
                id=bid,
                device=dev_id,
                port=port_name,
                physical_instance=phys_inst,
                physical_port=phys_port,
            )
        )

    # Effective analog unit propagation through connections and unit-preserving
    # devices (linear_filter / adder / signal_delay).
    analog_window_targets: set[tuple[str, str]] = set()
    for conn in connections:
        src_id, src_port = conn.source
        dst_id, dst_port = conn.target
        if (
            dst_id in device_by_id
            and device_by_id[dst_id].kind == "integrator"
            and dst_port == "in"
            and port_specs[src_id][src_port]["signal"] == "analog"
        ):
            analog_window_targets.add((dst_id, dst_port))
    eff_unit: dict[tuple[str, str], str | None] = {}
    for dev_id, pmap in port_specs.items():
        for pname, info in pmap.items():
            if (dev_id, pname) in analog_window_targets:
                eff_unit[(dev_id, pname)] = None
            else:
                eff_unit[(dev_id, pname)] = info["unit"] if info["unit"] != "any" else None
    changed = True
    while changed:
        changed = False
        for conn in connections:
            su = eff_unit[conn.source]
            du = eff_unit[conn.target]
            if conn.target in analog_window_targets:
                # Do not push the integrator's digital code unit backwards into
                # the analog front-end; forward propagation from the chain is
                # allowed so the analog window input keeps the chain's unit.
                if su is not None and du is None:
                    eff_unit[conn.target] = su
                    changed = True
                continue
            if su is not None and du is None:
                eff_unit[conn.target] = su
                changed = True
            elif du is not None and su is None:
                eff_unit[conn.source] = du
                changed = True
        for dev in devices:
            if dev.kind not in {"linear_filter", "adder", "signal_delay"}:
                continue
            unit_keys = [(dev.id, p.name) for p in dev.ports]
            known = {eff_unit[k] for k in unit_keys if eff_unit[k] is not None}
            if len(known) > 1:
                units = sorted(v for v in known if v is not None)
                raise _err(
                    f"器件 {dev.id} 的模拟端口单位不一致 {units}",
                    code="incompatible_units",
                    location=f"{location}.devices.{dev.id}",
                    instance=dev.id,
                    details={"units": units},
                )
            if len(known) == 1:
                only = next(iter(known))
                for k in unit_keys:
                    if eff_unit[k] is None:
                        eff_unit[k] = only
                        changed = True
    # Apply resolved units to ports.
    resolved_devices: list[SignalDevice] = []
    for dev in devices:
        new_ports: list[SignalPort] = []
        for port in dev.ports:
            unit = eff_unit[(dev.id, port.name)] or port.unit
            new_ports.append(
                SignalPort(
                    name=port.name,
                    direction=port.direction,
                    signal=port.signal,
                    unit=unit,
                    clock=port.clock,
                    fanout=port.fanout,
                    metadata=port.metadata,
                )
            )
        resolved_devices.append(
            SignalDevice(
                id=dev.id,
                kind=dev.kind,
                params=dev.params,
                ports=tuple(new_ports),
                physical_ref=dev.physical_ref,
                source=dev.source,
                calibration_version=dev.calibration_version,
                reference_plane=dev.reference_plane,
                definition_id=dev.definition_id,
                definition_version=dev.definition_version,
                physical_map=dev.physical_map,
                raw_extra=dev.raw_extra,
            )
        )
        port_specs[dev.id] = {
            p.name: {
                "direction": p.direction,
                "signal": p.signal,
                "unit": p.unit,
                "clock": p.clock,
                "fanout": p.fanout,
                "metadata": copy.deepcopy(dict(p.metadata)),
            }
            for p in new_ports
        }
    devices = resolved_devices
    device_by_id = {d.id: d for d in devices}

    # Connection compatibility checks.
    incoming_raw: dict[tuple[str, str], list[tuple[str, str]]] = {}
    outgoing: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for conn in connections:
        src_id, src_port = conn.source
        dst_id, dst_port = conn.target
        src_info = port_specs[src_id][src_port]
        dst_info = port_specs[dst_id][dst_port]
        # An analog front-end may feed a window integrator directly (analog
        # window path); every other analog/digital crossing still requires an
        # explicit converter such as the ADC device.
        analog_window_input = (
            src_info["signal"] == "analog"
            and dst_info["signal"] == "digital"
            and dst_port == "in"
            and dst_id in device_by_id
            and device_by_id[dst_id].kind == "integrator"
            and src_info["unit"] not in {"code", "window_value"}
        )
        if src_info["signal"] != dst_info["signal"] and not analog_window_input:
            raise _err(
                f"信号种类不匹配: {src_id}.{src_port} ({src_info['signal']}) 不能驱动 "
                f"{dst_id}.{dst_port} ({dst_info['signal']})",
                code="signal_type_mismatch",
                location=f"{location}.connections[{conn.id}]",
                source_instance=src_id,
                source_port=src_port,
                target_instance=dst_id,
                target_port=dst_port,
                details={
                    "connection_id": conn.id,
                    "source_signal": src_info["signal"],
                    "target_signal": dst_info["signal"],
                },
            )
        signal = src_info["signal"]
        if signal == "optical":
            src_meta = src_info["metadata"]
            dst_meta = dst_info["metadata"]
            meta_keys = ("wavelength_m", "polarization", "basis", "phase_reference")
            missing = [
                k
                for k in meta_keys
                if src_meta.get(k) in (None, "") or dst_meta.get(k) in (None, "")
            ]
            if "width_s" in src_meta and src_meta.get("width_s") is None:
                missing.append("width_s")
            if "width_s" in dst_meta and dst_meta.get("width_s") is None:
                missing.append("width_s")
            if "basis_version" in src_meta and src_meta.get("basis_version") is None:
                missing.append("basis_version")
            if "basis_version" in dst_meta and dst_meta.get("basis_version") is None:
                missing.append("basis_version")
            if missing:
                raise _err(
                    f"缺少模式匹配证据 {missing}: {src_id}.{src_port} -> {dst_id}.{dst_port}",
                    code="unsupported_mode_match",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id, "missing": missing},
                )
            comparisons: list[tuple[str, Any, Any]] = [
                ("wavelength_m", src_meta.get("wavelength_m"), dst_meta.get("wavelength_m")),
                ("polarization", src_meta.get("polarization"), dst_meta.get("polarization")),
                ("basis", src_meta.get("basis"), dst_meta.get("basis")),
                (
                    "phase_reference",
                    src_meta.get("phase_reference"),
                    dst_meta.get("phase_reference"),
                ),
                (
                    "width_s",
                    src_meta.get("width_s", period_s),
                    dst_meta.get("width_s", period_s),
                ),
                (
                    "basis_version",
                    src_meta.get("basis_version", MODE_BASIS_VERSION),
                    dst_meta.get("basis_version", MODE_BASIS_VERSION),
                ),
            ]
            for field_name, a, b in comparisons:
                if field_name in {"wavelength_m", "width_s"}:
                    mismatch = not math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=0.0)
                elif field_name == "basis":
                    mismatch = not mode_identity_matches(a, b)
                elif field_name == "polarization":
                    mismatch = not polarization_matches(a, b)
                elif field_name == "phase_reference":
                    mismatch = not phase_reference_matches(a, b)
                else:
                    mismatch = str(a).strip() != str(b).strip()
                if mismatch:
                    if field_name == "width_s":
                        check_text = f"时间模宽度不匹配: {a} s vs {b} s"
                    elif field_name == "basis_version":
                        check_text = f"时间基底版本不匹配: {a!r} vs {b!r}"
                    elif field_name == "wavelength_m":
                        check_text = f"波长不匹配: {a} m vs {b} m"
                    elif field_name == "polarization":
                        check_text = f"偏振不匹配: {a!r} vs {b!r}"
                    elif field_name == "basis":
                        check_text = f"时间模不匹配: {a!r} vs {b!r}"
                    else:
                        check_text = f"相位参考不匹配: {a!r} vs {b!r}"
                    raise _err(
                        f"光学模式不匹配 {field_name}: {src_id}.{src_port} ({a}) 不能驱动 "
                        f"{dst_id}.{dst_port} ({b})；{check_text}",
                        code="mode_mismatch",
                        location=f"{location}.connections[{conn.id}]",
                        instance=dst_id,
                        port=f"{dst_id}.{dst_port}",
                        source_instance=src_id,
                        source_port=src_port,
                        target_instance=dst_id,
                        target_port=dst_port,
                        details={
                            "connection_id": conn.id,
                            "field": field_name,
                            "source_value": a,
                            "target_value": b,
                            "checks": [check_text],
                        },
                    )
        elif signal == "analog":
            su, du = src_info["unit"], dst_info["unit"]
            if analog_window_input and du == "code":
                # The window integrator's analog input is calibrated by the
                # upstream chain; only its output unit is window_value.
                pass
            elif su in (None, "any") or du in (None, "any"):
                raise _err(
                    f"缺少模拟单位匹配证据: {src_id}.{src_port} -> {dst_id}.{dst_port}",
                    code="unsupported_mode_match",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id},
                )
            elif su != du:
                raise _err(
                    f"模拟单位不匹配: {src_id}.{src_port} ({su}) 不能直接驱动 "
                    f"{dst_id}.{dst_port} ({du})；安到伏需显式跨阻模型，数字到相位需控制器",
                    code="incompatible_units",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id, "source_unit": su, "target_unit": du},
                )
        elif signal == "digital":
            su, du = src_info["unit"], dst_info["unit"]
            if su != "window_value" and du != "window_value" and su != du:
                raise _err(
                    f"数字单位不匹配: {src_id}.{src_port} ({su}) -> {dst_id}.{dst_port} ({du})",
                    code="incompatible_units",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id},
                )
            if su == "window_value" and du != "window_value":
                raise _err(
                    f"数字单位不匹配: {src_id}.{src_port} ({su}) -> {dst_id}.{dst_port} ({du})",
                    code="incompatible_units",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id},
                )
            src_enc = src_info["metadata"].get("encoding")
            dst_enc = dst_info["metadata"].get("encoding")
            if src_enc in (None, "") or dst_enc in (None, ""):
                raise _err(
                    f"缺少数字编码匹配证据: {src_id}.{src_port} -> {dst_id}.{dst_port}",
                    code="unsupported_mode_match",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id},
                )
            if (
                src_enc not in ("any", dst_enc)
                and dst_enc not in ("any", src_enc)
                and src_enc != dst_enc
            ):
                raise _err(
                    f"数字编码不匹配: {src_id}.{src_port} ({src_enc}) -> "
                    f"{dst_id}.{dst_port} ({dst_enc})",
                    code="mode_mismatch",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id, "field": "encoding"},
                )
            src_timing = src_info["metadata"].get("sample_timing")
            dst_timing = dst_info["metadata"].get("sample_timing")
            if not isinstance(src_timing, Mapping) or not isinstance(dst_timing, Mapping):
                raise _err(
                    f"缺少数字采样时刻证据: {src_id}.{src_port} -> {dst_id}.{dst_port}",
                    code="unsupported_mode_match",
                    location=f"{location}.connections[{conn.id}]",
                    source_instance=src_id,
                    source_port=src_port,
                    target_instance=dst_id,
                    target_port=dst_port,
                    details={"connection_id": conn.id},
                )
            for key in ("clock", "sample_rate_hz"):
                a = src_timing.get(key)
                b = dst_timing.get(key)
                if a == "any" or b == "any":
                    continue
                if a in (None, "") or b in (None, ""):
                    raise _err(
                        f"缺少数字采样时钟证据 {key}: {src_id}.{src_port} -> {dst_id}.{dst_port}",
                        code="unsupported_mode_match",
                        location=f"{location}.connections[{conn.id}]",
                        source_instance=src_id,
                        source_port=src_port,
                        target_instance=dst_id,
                        target_port=dst_port,
                        details={"connection_id": conn.id, "field": key},
                    )
                if a != b:
                    raise _err(
                        f"数字采样时刻不匹配 {key}: {src_id}.{src_port} ({a}) -> "
                        f"{dst_id}.{dst_port} ({b})",
                        code="mode_mismatch",
                        location=f"{location}.connections[{conn.id}]",
                        source_instance=src_id,
                        source_port=src_port,
                        target_instance=dst_id,
                        target_port=dst_port,
                        details={"connection_id": conn.id, "field": key},
                    )
        elif signal == "control" and src_info["unit"] != dst_info["unit"]:
            raise _err(
                f"控制单位不匹配: {src_id}.{src_port} ({src_info['unit']}) -> "
                f"{dst_id}.{dst_port} ({dst_info['unit']})",
                code="incompatible_units",
                location=f"{location}.connections[{conn.id}]",
                source_instance=src_id,
                source_port=src_port,
                target_instance=dst_id,
                target_port=dst_port,
                details={"connection_id": conn.id},
            )
        outgoing.setdefault((src_id, src_port), []).append((dst_id, dst_port))

    # Definition external ports act as drivers/sinks for internal endpoints.
    def_port_incoming: dict[tuple[str, str], int] = {}
    def_port_outgoing: dict[tuple[str, str], int] = {}
    if is_definition and def_port_map is not None:
        for _external_name, internal in def_port_map.items():
            dev_id, port_name = internal
            if dev_id not in port_specs or port_name not in port_specs[dev_id]:
                continue
            port_info = port_specs[dev_id][port_name]
            if port_info["direction"] == "in":
                def_port_incoming[(dev_id, port_name)] = (
                    def_port_incoming.get((dev_id, port_name), 0) + 1
                )
            else:
                def_port_outgoing[(dev_id, port_name)] = (
                    def_port_outgoing.get((dev_id, port_name), 0) + 1
                )

    # Bindings count as external drivers for inputs and sinks for outputs.
    binding_in: dict[tuple[str, str], list[str]] = {}
    binding_out: dict[tuple[str, str], list[str]] = {}
    for b in bindings:
        p = port_specs[b.device][b.port]
        if p["direction"] == "in":
            binding_in.setdefault((b.device, b.port), []).append(b.id)
        else:
            binding_out.setdefault((b.device, b.port), []).append(b.id)
    for conn in connections:
        incoming_raw.setdefault(conn.target, []).append(conn.source)

    # Missing inputs / duplicate drive.
    for dev in sorted(devices, key=lambda d: d.id):
        for port in sorted(dev.ports, key=lambda p: p.name):
            if port.direction != "in":
                continue
            drivers = list(incoming_raw.get((dev.id, port.name), []))
            external = binding_in.get((dev.id, port.name), [])
            def_ports = def_port_incoming.get((dev.id, port.name), 0) if is_definition else 0
            count = len(drivers) + len(external) + def_ports
            if count == 0:
                raise _err(
                    f"缺少输入连线: {dev.id}.{port.name}",
                    code="missing_input",
                    location=f"{location}.devices.{dev.id}.ports.{port.name}",
                    instance=dev.id,
                    port=port.name,
                )
            if count > 1 or len(drivers) > 1:
                raise _err(
                    f"输入被重复驱动: {dev.id}.{port.name} 来自 {drivers + external!r}",
                    code="duplicate_drive",
                    location=f"{location}.devices.{dev.id}.ports.{port.name}",
                    instance=dev.id,
                    port=port.name,
                    details={"drivers": [list(x) for x in drivers], "bindings": external},
                )
    # Fan-out and unconnected optical outputs.
    for dev in sorted(devices, key=lambda d: d.id):
        for port in sorted(dev.ports, key=lambda p: p.name):
            if port.direction != "out":
                continue
            consumers = outgoing.get((dev.id, port.name), [])
            has_binding = bool(binding_out.get((dev.id, port.name), []))
            has_def_port = (
                bool(def_port_outgoing.get((dev.id, port.name), 0)) if is_definition else False
            )
            if len(consumers) > 1:
                if port.signal == "optical":
                    target_text = ", ".join(f"{a}.{b}" for a, b in consumers)
                    raise _err(
                        f"隐式光学扇出: {dev.id}.{port.name} 接到 {target_text}；"
                        "请插入显式分束器并定义未用输入",
                        code="optical_fanout",
                        location=f"{location}.devices.{dev.id}.ports.{port.name}",
                        source_instance=dev.id,
                        source_port=port.name,
                        target_instance=consumers[0][0],
                        target_port=consumers[0][1],
                        details={
                            "source": [dev.id, port.name],
                            "targets": [list(c) for c in consumers],
                        },
                    )
                if not (port.signal == "digital" and port.fanout == "readonly_fanout"):
                    raise _err(
                        f"输出端口 {dev.id}.{port.name} ({port.signal}) 不允许扇出到 {consumers!r}",
                        code="fanout_forbidden",
                        location=f"{location}.devices.{dev.id}.ports.{port.name}",
                        source_instance=dev.id,
                        source_port=port.name,
                        target_instance=consumers[0][0],
                        target_port=consumers[0][1],
                        details={
                            "source": [dev.id, port.name],
                            "targets": [list(c) for c in consumers],
                        },
                    )
            if port.signal == "optical" and not consumers and not has_binding and not has_def_port:
                raise _err(
                    f"光学输出未连接: {dev.id}.{port.name}",
                    code="unconnected_output",
                    location=f"{location}.devices.{dev.id}.ports.{port.name}",
                    instance=dev.id,
                    port=port.name,
                )

    ports_out: tuple[SignalPort, ...] = ()
    return tuple(devices), tuple(connections), tuple(bindings), ports_out


def _parse_definitions(
    raw: Any, *, period_s: float
) -> tuple[tuple[SignalDefinition, ...], dict[tuple[str, int], SignalDefinition]]:
    if raw is None:
        return (), {}
    if not isinstance(raw, list):
        raise _err("definitions 必须是数组", code="invalid_type", location="definitions")
    headers: dict[tuple[str, int], Mapping[str, Any]] = {}
    for index, item in enumerate(raw):
        loc = f"definitions[{index}]"
        if not isinstance(item, Mapping):
            raise _err("组合定义必须是对象", code="invalid_type", location=loc)
        allowed = {
            "definition_id",
            "version",
            "devices",
            "connections",
            "bindings",
            "ports",
            "physical_map",
            "note",
        }
        unknown = set(map(str, item)) - allowed
        if unknown:
            raise _err(
                f"不支持的组合定义字段 {sorted(unknown)}", code="unsupported_field", location=loc
            )
        did = _string(item.get("definition_id"), f"{loc}.definition_id")
        ver = _integer(item.get("version"), f"{loc}.version")
        if ver < 1:
            raise _err(
                "组合定义 version 必须为正整数", code="invalid_value", location=f"{loc}.version"
            )
        key = (did, ver)
        if key in headers:
            raise _err(
                f"组合定义 {did}@{ver} 重复",
                code="duplicate_definition",
                location=f"{loc}.definition_id",
            )
        headers[key] = item
    refs: dict[tuple[str, int], list[tuple[str, int]]] = {}

    def collect(key: tuple[str, int]) -> list[tuple[str, int]]:
        if key in refs:
            return refs[key]
        item = headers[key]
        out: list[tuple[str, int]] = []
        raw_devices = item.get("devices", [])
        if isinstance(raw_devices, list):
            for dev in raw_devices:
                if isinstance(dev, Mapping) and dev.get("kind") == "component":
                    did = dev.get("definition_id")
                    ver = dev.get("definition_version")
                    if (
                        not isinstance(did, str)
                        or isinstance(ver, bool)
                        or not isinstance(ver, int)
                    ):
                        raise _err(
                            "组合实例缺少合法 definition_id/definition_version",
                            code="invalid_field",
                            location=f"definitions.{key[0]}.{key[1]}.devices",
                        )
                    child = (did, ver)
                    if child not in headers:
                        raise _err(
                            f"缺少组合定义 {did}@{ver}",
                            code="unknown_definition",
                            location=f"definitions.{key[0]}.{key[1]}.devices",
                        )
                    out.append(child)
        refs[key] = out
        return out

    visiting: list[tuple[str, int]] = []
    done: set[tuple[str, int]] = set()

    def visit(key: tuple[str, int], depth: int) -> None:
        if key in visiting:
            chain = visiting[visiting.index(key) :] + [key]
            raise _err(
                "组合定义递归引用: " + " -> ".join(f"{a}@{b}" for a, b in chain),
                code="definition_recursion",
                location=f"definitions.{key[0]}.{key[1]}",
            )
        if key in done:
            return
        if depth > _MAX_DEFINITION_DEPTH:
            raise _err(
                "组合定义嵌套超过上限",
                code="scale_limit",
                location=f"definitions.{key[0]}.{key[1]}",
            )
        visiting.append(key)
        for child in collect(key):
            visit(child, depth + 1)
        visiting.pop()
        done.add(key)

    for key in headers:
        visit(key, 1)
    parsed: dict[tuple[str, int], SignalDefinition] = {}

    def parse_one(key: tuple[str, int]) -> SignalDefinition:
        if key in parsed:
            return parsed[key]
        item = headers[key]
        loc = f"definitions.{key[0]}.{key[1]}"
        # Parse nested children first.
        for child in collect(key):
            parse_one(child)
        raw_ports = item.get("ports", [])
        if not isinstance(raw_ports, list):
            raise _err("ports 必须是数组", code="invalid_type", location=f"{loc}.ports")
        ports: list[SignalPort] = []
        port_map: dict[str, tuple[str, str]] = {}
        seen_ports: set[str] = set()
        for idx, rp in enumerate(raw_ports):
            ploc = f"{loc}.ports[{idx}]"
            if not isinstance(rp, Mapping):
                raise _err("外部端口必须是对象", code="invalid_type", location=ploc)
            allowed = {
                "name",
                "direction",
                "signal",
                "unit",
                "clock",
                "fanout",
                "metadata",
                "internal",
            }
            unknown = set(map(str, rp)) - allowed
            if unknown:
                raise _err(
                    f"不支持的外部端口字段 {sorted(unknown)}",
                    code="unsupported_field",
                    location=ploc,
                )
            name = _string(rp.get("name"), f"{ploc}.name")
            if name in seen_ports:
                raise _err(
                    f"重复的定义端口 {name!r}", code="duplicate_port", location=f"{ploc}.name"
                )
            seen_ports.add(name)
            internal = rp.get("internal")
            if (
                not isinstance(internal, (list, tuple))
                or len(internal) != 2
                or not all(isinstance(x, str) and x for x in internal)
            ):
                raise _err(
                    "定义端口 internal 必须是 [器件 ID, 端口名]",
                    code="invalid_field",
                    location=f"{ploc}.internal",
                )
            port = _port_from_dict(
                {
                    "name": rp.get("name"),
                    "direction": rp.get("direction"),
                    "signal": rp.get("signal"),
                    "unit": rp.get("unit"),
                    "clock": rp.get("clock", "network"),
                    "fanout": rp.get("fanout"),
                    "metadata": rp.get("metadata", {}),
                    "internal": list(internal),
                },
                location=ploc,
                instance=key[0],
            )
            _validate_port_metadata_keys(
                port, port.metadata, location=f"{ploc}.metadata", instance=key[0]
            )
            ports.append(port)
            port_map[name] = (str(internal[0]), str(internal[1]))
        devs, conns, binds, _ = _parse_scope(
            item.get("devices", []),
            item.get("connections", []),
            item.get("bindings", []),
            location=loc,
            defs=parsed,
            def_port_map=port_map,
            period_s=period_s,
            is_definition=True,
        )
        # Validate internal port endpoints exist and match definition ports.
        by_id = {d.id: d for d in devs}
        for name, (dev_id, port_name) in port_map.items():
            if dev_id not in by_id:
                raise _err(
                    f"定义端口 {name!r} 引用了不存在的内部器件 {dev_id!r}",
                    code="invalid_binding",
                    location=f"{loc}.ports.{name}.internal",
                )
            inner = by_id[dev_id].port(port_name)
            pdef = next(p for p in ports if p.name == name)
            if inner is None:
                raise _err(
                    f"定义端口 {name!r} 引用了不存在的内部端口 {dev_id}.{port_name}",
                    code="invalid_binding",
                    location=f"{loc}.ports.{name}.internal",
                )
            if inner.direction != pdef.direction or inner.signal != pdef.signal:
                raise _err(
                    f"定义端口 {name!r} 与内部端口 {dev_id}.{port_name} 方向或信号种类不符",
                    code="signal_type_mismatch",
                    location=f"{loc}.ports.{name}.internal",
                )
        pm = item.get("physical_map", {})
        if pm is not None and not isinstance(pm, Mapping):
            raise _err(
                "physical_map 必须是对象", code="invalid_type", location=f"{loc}.physical_map"
            )
        definition = SignalDefinition(
            definition_id=key[0],
            version=key[1],
            devices=devs,
            connections=conns,
            ports=tuple(ports),
            physical_map=MappingProxyType(copy.deepcopy(dict(pm or {}))),
            raw=copy.deepcopy(dict(item)),
            bindings=binds,
        )
        parsed[key] = definition
        return definition

    for key in headers:
        parse_one(key)
    ordered = tuple(parsed[key] for key in sorted(parsed))
    return ordered, parsed


def _canonical_devices(devices: tuple[SignalDevice, ...]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for dev in devices:
        item: dict[str, Any] = {
            "id": dev.id,
            "kind": dev.kind,
            "params": copy.deepcopy(dict(dev.params)),
        }
        if dev.definition_id is not None:
            item["definition_id"] = dev.definition_id
            item["definition_version"] = int(dev.definition_version or 0)
        if dev.physical_map:
            item["physical_map"] = copy.deepcopy(dict(dev.physical_map))
        for key in ("physical_ref", "source", "calibration_version", "reference_plane"):
            value = getattr(dev, key)
            if value is not None:
                item[key] = value
        if "port_metadata" in dev.raw_extra:
            item["port_metadata"] = copy.deepcopy(dev.raw_extra["port_metadata"])
        if "efficiency" in dev.raw_extra:
            item["efficiency"] = copy.deepcopy(dev.raw_extra["efficiency"])
        if "note" in dev.raw_extra:
            item["note"] = copy.deepcopy(dev.raw_extra["note"])
        out.append(item)
    return out


def _canonical_payload(graph: SignalGraph) -> dict[str, Any]:
    return {
        "version": graph.version,
        "clock_period_s": graph.clock_period_s,
        "devices": _canonical_devices(graph.devices),
        "connections": [c.to_dict() for c in graph.connections],
        "bindings": [b.to_dict() for b in graph.bindings],
        "definitions": [
            {
                "definition_id": d.definition_id,
                "version": d.version,
                "devices": _canonical_devices(d.devices),
                "connections": [c.to_dict() for c in d.connections],
                "bindings": [b.to_dict() for b in d.bindings],
                "ports": [p.to_dict() for p in d.ports],
                "physical_map": copy.deepcopy(dict(d.physical_map)),
            }
            for d in graph.definitions
        ],
    }


def parse_signal_graph(raw: Mapping[str, Any]) -> SignalGraph:
    """Parse and strictly validate a ``signal_graph_v1`` mapping."""

    if not isinstance(raw, Mapping):
        raise _err("signal_graph 必须是对象", code="invalid_type", location="signal_graph")
    allowed_top = {
        "version",
        "clock_period_s",
        "devices",
        "connections",
        "bindings",
        "external_bindings",
        "definitions",
        "note",
        "source",
    }
    unknown = set(map(str, raw)) - allowed_top
    if unknown:
        raise _err(
            f"signal_graph 含未知字段 {sorted(unknown)}",
            code="unsupported_field",
            location="signal_graph",
        )
    version = raw.get("version")
    if version != SIGNAL_GRAPH_VERSION:
        raise _err(
            f"未知信号图版本 {version!r}，仅支持 {SIGNAL_GRAPH_VERSION}",
            code="unsupported_version",
            location="signal_graph.version",
        )
    clock = _finite_real(
        raw.get("clock_period_s", DEFAULT_CLOCK_PERIOD_S), "signal_graph.clock_period_s"
    )
    if clock <= 0.0:
        raise _err(
            "clock_period_s 必须为正", code="invalid_value", location="signal_graph.clock_period_s"
        )
    if "bindings" in raw and "external_bindings" in raw:
        raise _err(
            "bindings 与 external_bindings 只能提供一个",
            code="invalid_field",
            location="signal_graph",
        )
    definitions, def_map = _parse_definitions(raw.get("definitions"), period_s=clock)
    devices, connections, bindings, _ = _parse_scope(
        raw.get("devices"),
        raw.get("connections"),
        raw.get("bindings", raw.get("external_bindings")),
        location="signal_graph",
        defs=def_map,
        def_port_map=None,
        period_s=clock,
    )
    graph = SignalGraph(
        version=SIGNAL_GRAPH_VERSION,
        clock_period_s=clock,
        devices=devices,
        connections=connections,
        bindings=bindings,
        definitions=definitions,
        fingerprint="",
        raw={},
    )
    payload = _canonical_payload(graph)
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    fingerprint = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    canonical = copy.deepcopy(payload)
    if isinstance(raw.get("note"), str):
        canonical["note"] = raw["note"]
    if isinstance(raw.get("source"), str):
        canonical["source"] = raw["source"]
    return SignalGraph(
        version=graph.version,
        clock_period_s=graph.clock_period_s,
        devices=graph.devices,
        connections=graph.connections,
        bindings=graph.bindings,
        definitions=graph.definitions,
        fingerprint=fingerprint,
        raw=MappingProxyType(canonical),
        version_tag=SIGNAL_CATALOG_VERSION,
    )


def dump_signal_graph(graph: SignalGraph | Mapping[str, Any]) -> dict[str, Any]:
    """Return a fresh JSON-safe canonical dict preserving parameters/refs."""

    parsed = graph if isinstance(graph, SignalGraph) else parse_signal_graph(graph)
    return copy.deepcopy(dict(parsed.raw))
