"""Frozen virtual machines with static individual parameter offsets.

A machine snapshots one design (nominal values, bindings, topology) and draws
every individual offset exactly once from explicit distributions.  Repeated
experiments on the same machine reuse the stored numbers; recalibration or
resampling creates a new machine version without mutating the old one.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, cast

import numpy as np

from cvsim.tdm.catalog import device_catalog
from cvsim.tdm.errors import TdmError
from cvsim.tdm.network_io import (
    NetworkDesign,
    NetworkDesignError,
    dump_design,
    parse_design,
)

__all__ = [
    "MACHINE_ALGORITHM_VERSION",
    "MachineError",
    "MachineSnapshot",
    "EffectiveParameters",
    "realize_machine",
    "resolve_parameters",
    "machine_parameter_overrides",
    "machine_snapshot_from_dict",
]


MACHINE_ALGORITHM_VERSION = "machine-offset-v1"
_ALIAS_GROUPS = {
    "att.T": ("T", "transmissivity", "efficiency", "loss", "insertion_loss"),
}


class MachineError(TdmError):
    """Structured machine realization/resolution error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


def _json_dumps(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _hash_payload(payload: Any) -> str:
    return hashlib.sha256(_json_dumps(payload).encode("utf-8")).hexdigest()


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    return value


def _design_from_snapshot(design_snapshot: Any) -> NetworkDesign:
    """Accept a flat design, prepared project or raw mapping."""

    if isinstance(design_snapshot, NetworkDesign):
        return design_snapshot
    # PreparedProject / FlatProject wrappers expose one of the two designs.
    if hasattr(design_snapshot, "flat") and hasattr(design_snapshot.flat, "design"):
        return cast(NetworkDesign, design_snapshot.flat.design)
    if hasattr(design_snapshot, "design") and isinstance(design_snapshot.design, NetworkDesign):
        return design_snapshot.design
    if isinstance(design_snapshot, Mapping):
        schema = design_snapshot.get("schema")
        if schema == "optical_network_v2":
            from cvsim.tdm.hierarchy import flatten_project
            from cvsim.tdm.project_io import parse_project

            return flatten_project(parse_project(design_snapshot)).design
        return parse_design(design_snapshot)
    if hasattr(design_snapshot, "schema") and hasattr(design_snapshot, "instances"):
        # ProjectDesign object.
        from cvsim.tdm.hierarchy import flatten_project

        return flatten_project(design_snapshot).design
    raise MachineError(
        "invalid_design",
        "realize_machine 需要设计快照（NetworkDesign、PrepareProject 或设计文件）",
    )


def _catalog_devices() -> Mapping[str, Mapping[str, Any]]:
    return cast(Mapping[str, Mapping[str, Any]], device_catalog()["devices"])


def _param_spec(kind: str, param: str) -> Mapping[str, Any] | None:
    device = _catalog_devices().get(kind)
    if device is None:
        return None
    return cast(Mapping[str, Any] | None, device["params"].get(param))


def _is_complex(value: Any) -> bool:
    return isinstance(value, complex)


def _as_complex_pair(value: Any, key: str) -> list[float]:
    if isinstance(value, complex):
        re, im = float(value.real), float(value.imag)
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        re, im = value
        if isinstance(re, bool) or isinstance(im, bool):
            raise MachineError("invalid_parameter_type", f"{key} 必须是复数 [re, im]")
        re, im = float(re), float(im)
    else:
        raise MachineError("invalid_parameter_type", f"{key} 必须是复数 [re, im]")
    if not (math.isfinite(re) and math.isfinite(im)):
        raise MachineError("machine_parameter_out_of_bounds", f"{key} 不是有限值")
    return [re, im]


def _as_scalar(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MachineError("invalid_parameter_type", f"{key} 必须是实数")
    number = float(value)
    if not math.isfinite(number):
        raise MachineError("machine_parameter_out_of_bounds", f"{key} 不是有限值")
    return number


def _validate_value(
    value: Any,
    param_spec: Mapping[str, Any],
    key: str,
    *,
    integer: bool = False,
) -> Any:
    type_ = param_spec.get("type", "real")
    domain = param_spec.get("domain", {"kind": "finite"})
    if type_ == "complex":
        return _as_complex_pair(value, key)
    number = _as_scalar(value, key)
    if type_ == "integer" or domain.get("kind") == "integer":
        if not float(number).is_integer():
            raise MachineError("machine_parameter_not_integer", f"{key} 必须是整数，得到 {number}")
        number = int(number)
    if domain.get("kind") == "range":
        lo = domain.get("min")
        hi = domain.get("max")
        if (lo is not None and number < lo) or (hi is not None and number > hi):
            raise MachineError(
                "machine_parameter_out_of_bounds",
                f"{key}={number} 超出允许范围 [{lo}, {hi}]",
                details={"key": key, "value": number, "min": lo, "max": hi},
            )
    if domain.get("kind") == "integer":
        lo = domain.get("min")
        if lo is not None and number < lo:
            raise MachineError(
                "machine_parameter_out_of_bounds",
                f"{key}={number} 小于最小值 {lo}",
                details={"key": key, "value": number, "min": lo},
            )
    return number


def _draw_for_key(
    *,
    master_seed: int,
    machine_index: int,
    machine_id: str,
    key: str,
) -> np.random.Generator:
    payload = [
        int(master_seed),
        int(machine_index),
        str(machine_id),
        str(key),
        MACHINE_ALGORITHM_VERSION,
    ]
    digest = hashlib.sha256(_json_dumps(payload).encode("utf-8")).digest()
    seed = int.from_bytes(digest[:16], "big")
    return np.random.default_rng(seed)


def _distribution_offset(
    distribution: Mapping[str, Any],
    *,
    param_spec: Mapping[str, Any],
    key: str,
    master_seed: int,
    machine_index: int,
    machine_id: str,
) -> Any:
    kind = distribution.get("kind", "zero")
    if kind in {"zero", "none", "fixed"}:
        value = distribution.get("value", distribution.get("mean", 0.0))
        if param_spec.get("type") == "complex":
            return _as_complex_pair(distribution.get("offset", value), key)
        return _as_scalar(distribution.get("offset", value), key)
    rng = _draw_for_key(
        master_seed=master_seed,
        machine_index=machine_index,
        machine_id=machine_id,
        key=key,
    )
    complex_type = param_spec.get("type") == "complex"
    if kind == "normal":
        mean = distribution.get("mean", 0.0)
        std = distribution.get("std", 0.0)
        if param_spec.get("type") not in {"real", "complex"}:
            raise MachineError(
                "invalid_distribution",
                f"{key}: 正态分布不能用于 {param_spec.get('type')} 参数",
            )
        std_value = _as_scalar(std, f"{key}.std")
        if std_value < 0:
            raise MachineError("invalid_distribution", f"{key}: std 不能为负")
        if complex_type:
            mean_pair = _as_complex_pair(mean, f"{key}.mean")
            real = mean_pair[0] + std_value * float(rng.standard_normal())
            imag = mean_pair[1] + std_value * float(rng.standard_normal())
            offset: Any = [real, imag]
        else:
            offset = _as_scalar(mean, f"{key}.mean") + std_value * float(rng.standard_normal())
    elif kind == "uniform":
        low = _as_scalar(distribution.get("low", 0.0), f"{key}.low")
        high = _as_scalar(distribution.get("high", 0.0), f"{key}.high")
        if high < low:
            raise MachineError("invalid_distribution", f"{key}: high 小于 low")
        draw = low + (high - low) * float(rng.random())
        offset = [draw, 0.0] if complex_type else draw
    else:
        raise MachineError("invalid_distribution", f"{key}: 不支持分布 {kind!r}")
    bounds = distribution.get("bounds")
    if bounds is not None:
        if complex_type or not isinstance(bounds, Sequence) or len(bounds) != 2:
            raise MachineError("invalid_distribution", f"{key}: bounds 需要 [lo, hi]")
        lo, hi = (
            _as_scalar(bounds[0], f"{key}.bounds[0]"),
            _as_scalar(bounds[1], f"{key}.bounds[1]"),
        )
        if offset < lo or offset > hi:
            raise MachineError(
                "machine_parameter_out_of_bounds",
                f"{key}: 抽样偏差 {offset} 超出声明边界 [{lo}, {hi}]",
                details={"key": key, "offset": offset, "bounds": [lo, hi]},
            )
    return offset


def _combine(base: Any, offset: Any, *, complex_type: bool) -> Any:
    if complex_type:
        return [base[0] + offset[0], base[1] + offset[1]]
    return float(base) + float(offset)


def _apply_calibration(
    *,
    key: str,
    instance: str,
    base: Any,
    nominal: Any,
    complex_type: bool,
    calibrations: Mapping[str, Any],
    calibration_version: str | None,
    param_names: set[str],
) -> tuple[Any, dict[str, Any] | None, list[str]]:
    entries_raw = calibrations.get(key)
    if entries_raw is None:
        return base, None, []
    entries: list[Mapping[str, Any]]
    if isinstance(entries_raw, Mapping):
        entries = [entries_raw]
    elif isinstance(entries_raw, Sequence) and not isinstance(entries_raw, (str, bytes)):
        entries = [item for item in entries_raw if isinstance(item, Mapping)]
    else:
        raise MachineError("invalid_calibration", f"{key}: 标定条目格式无效")
    applied: list[dict[str, Any]] = []
    path: list[str] = []
    result = base
    for raw in entries:
        entry = dict(raw)
        if not entry.get("valid", entry.get("effective", True)):
            continue
        version = entry.get("version")
        if calibration_version is not None and version not in (None, calibration_version):
            continue
        kind = entry.get("kind", "replacement")
        if kind not in {"replacement", "correction", "scale"}:
            raise MachineError("invalid_calibration", f"{key}: 未知标定类型 {kind!r}")
        if kind in {"correction", "scale"} and not entry.get("independent", False):
            raise MachineError(
                "calibration_not_independent",
                f"{key}: 修正量必须声明 independent 才能与主值叠加",
                details={"key": key},
            )
        depends = set(entry.get("depends_on", ()) or ())
        if key in depends or entry.get("replaces") == key:
            raise MachineError(
                "calibration_conflict",
                f"{key}: 标定依赖自身或重复替换",
                details={"key": key},
            )
        if kind == "replacement" and any(a["kind"] != "replacement" for a in applied):
            raise MachineError("calibration_conflict", f"{key}: replacement 不能与修正项叠加")
        if kind in {"correction", "scale"} and any(a["kind"] == "replacement" for a in applied):
            raise MachineError("calibration_conflict", f"{key}: 修正项不能叠加在 replacement 上")
        value = entry.get("value")
        if complex_type:
            if kind == "replacement":
                result = _as_complex_pair(value, f"{key}.calibration")
            else:
                delta = _as_complex_pair(value, f"{key}.calibration")
                if kind == "correction":
                    result = [result[0] + delta[0], result[1] + delta[1]]
                else:
                    result = [result[0] * delta[0], result[1] * delta[1]]
        else:
            number = _as_scalar(value, f"{key}.calibration")
            if kind == "replacement":
                result = number
            elif kind == "correction":
                result = float(result) + number
            else:
                result = float(result) * number
        applied.append(entry)
        path.append(f"calibration:{kind}:{version or 'unversioned'}")
    # Alias conflict: loss/efficiency terms must not be double counted.
    alias_group = _ALIAS_GROUPS.get(key)
    if alias_group is not None:
        aliases = [name for name in alias_group if name != key.split(".", 1)[1]]
        for other in calibrations:
            if other.startswith(f"{instance}."):
                other_name = other.split(".", 1)[1]
                if other_name in aliases and other_name not in param_names:
                    raise MachineError(
                        "calibration_conflict",
                        f"{instance}: {key} 与 {other} 重复描述透射率/效率，禁止叠加",
                        details={"key": key, "other": other},
                    )
    record = None
    if applied:
        record = {
            "kind": applied[-1]["kind"],
            "value": applied[-1].get("value"),
            "version": applied[-1].get("version", calibration_version),
            "reference_plane": applied[-1].get("reference_plane", "unspecified"),
            "evidence": applied[-1].get("evidence", "unspecified"),
            "applied": applied,
        }
    return result, record, path


@dataclass(frozen=True)
class MachineSnapshot:
    """Immutable realized machine version."""

    machine_id: str
    version: int
    design_id: str
    design_revision: int
    design_hash: str
    design_snapshot: Mapping[str, Any]
    spec_hash: str
    master_seed: int
    machine_index: int
    random_algorithm: str
    calibration_version: str | None
    parameters: Mapping[str, Any]
    parameter_evidence: Any
    calibrations: Any
    settings_defaults: Mapping[str, Any] = field(default_factory=dict)
    identity: str = ""

    def design_document(self) -> dict[str, Any]:
        """Return a fresh plain-JSON copy of the frozen design snapshot."""
        return cast(dict[str, Any], _thaw_value(self.design_snapshot))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "machine_snapshot_v1",
            "machine_id": self.machine_id,
            "version": self.version,
            "design_id": self.design_id,
            "design_revision": self.design_revision,
            "design_hash": self.design_hash,
            "design_snapshot": _thaw_value(self.design_snapshot),
            "spec_hash": self.spec_hash,
            "master_seed": self.master_seed,
            "machine_index": self.machine_index,
            "random_algorithm": self.random_algorithm,
            "calibration_version": self.calibration_version,
            "parameters": _thaw_value(self.parameters),
            "parameter_evidence": _thaw_value(self.parameter_evidence),
            "calibrations": _thaw_value(self.calibrations),
            "identity": self.identity,
        }


@dataclass(frozen=True)
class EffectiveParameters:
    """Resolved parameter values for one setting plus derivation records."""

    machine_id: str
    machine_version: int
    machine_identity: str
    setting_hash: str
    values: Mapping[str, Any]
    records: Mapping[str, Any]
    fingerprint: str
    diagnostics: tuple[dict[str, Any], ...] = ()


def realize_machine(
    design_snapshot: Any,
    spec: Mapping[str, Any] | None = None,
    *,
    master_seed: int = 0,
    machine_index: int = 0,
) -> MachineSnapshot:
    """Freeze a design snapshot and draw static machine offsets once."""

    if not isinstance(master_seed, int) or isinstance(master_seed, bool):
        raise MachineError("invalid_argument", "master_seed 必须是整数")
    if not isinstance(machine_index, int) or isinstance(machine_index, bool) or machine_index < 0:
        raise MachineError("invalid_argument", "machine_index 必须是非负整数")
    try:
        design = _design_from_snapshot(design_snapshot)
    except NetworkDesignError as exc:
        raise MachineError(exc.code, str(exc), details=exc.to_diagnostic()) from exc
    raw_spec = dict(spec or {})
    allowed_spec = {
        "machine_id",
        "version",
        "label",
        "parameters",
        "distributions",
        "parameter_evidence",
        "calibrations",
        "calibration_version",
        "random_algorithm",
        "settings_defaults",
    }
    unknown = sorted(set(raw_spec) - allowed_spec)
    if unknown:
        raise MachineError(
            "invalid_spec",
            f"机器配置包含未知字段 {unknown[0]!r}",
            details={"fields": unknown},
        )
    machine_id = raw_spec.get("machine_id", f"{design.design_id}-m{machine_index:03d}")
    if not isinstance(machine_id, str) or not machine_id:
        raise MachineError("invalid_spec", "machine_id 必须是非空字符串")
    version = raw_spec.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise MachineError("invalid_spec", "version 必须是正整数")
    algorithm = raw_spec.get("random_algorithm", MACHINE_ALGORITHM_VERSION)
    if algorithm != MACHINE_ALGORITHM_VERSION:
        raise MachineError(
            "unsupported_random_algorithm",
            f"不支持的机器随机算法版本 {algorithm!r}",
        )
    calibration_version = raw_spec.get("calibration_version")
    if calibration_version is not None and (
        not isinstance(calibration_version, str) or not calibration_version
    ):
        raise MachineError("invalid_spec", "calibration_version 必须是非空字符串")
    calibrations = raw_spec.get("calibrations", {})
    if not isinstance(calibrations, Mapping):
        raise MachineError("invalid_calibration", "calibrations 必须是对象")
    raw_parameters = raw_spec.get("parameters", {})
    if not isinstance(raw_parameters, Mapping):
        raise MachineError("invalid_parameters", "parameters 必须是对象")
    raw_distributions = raw_spec.get("distributions", {})
    if not isinstance(raw_distributions, Mapping):
        raise MachineError("invalid_distribution", "distributions 必须是对象")
    evidence = dict(raw_spec.get("parameter_evidence", {}) or {})

    design_dump = dump_design(design)
    design_hash = _hash_payload(design_dump)
    spec_payload = copy.deepcopy(raw_spec)
    spec_hash = _hash_payload(spec_payload)

    param_names_by_instance: dict[str, set[str]] = {}
    known_keys: set[str] = set()
    catalog = _catalog_devices()
    records: dict[str, dict[str, Any]] = {}
    for instance in design.instances:
        instance_id = str(instance["id"])
        kind = str(instance["kind"])
        device = catalog.get(kind)
        if device is None:
            continue
        declared = dict(instance.get("params", {}))
        names = set(device["params"].keys())
        param_names_by_instance[instance_id] = names
        for name, param_spec in device["params"].items():
            key = f"{instance_id}.{name}"
            known_keys.add(key)
            nominal = declared.get(name, param_spec["default"])
            complex_type = param_spec.get("type") == "complex"
            if complex_type:
                nominal_value: Any = _as_complex_pair(nominal, f"{key}.nominal")
            else:
                nominal_value = _validate_value(nominal, param_spec, f"{key}.nominal")
            entry = raw_parameters.get(key, {})
            entry_evidence = evidence
            if isinstance(entry, Mapping):
                entry_evidence = entry.get("evidence", evidence)
                override = entry.get("value", entry.get("replace"))
                offset_entry = entry.get("offset", [0.0, 0.0] if complex_type else 0.0)
                distribution = entry.get("distribution", raw_distributions.get(key))
            else:
                override = None
                offset_entry = entry
                distribution = raw_distributions.get(key)
            base_value = nominal_value
            path = ["nominal"]
            source = "nominal"
            if override is not None:
                if complex_type:
                    base_value = _as_complex_pair(override, key)
                else:
                    base_value = _validate_value(override, param_spec, f"{key}.value")
                path.append("instance_override")
                source = "instance_override"
            offset_value: Any
            if distribution is not None:
                if not isinstance(distribution, Mapping):
                    raise MachineError("invalid_distribution", f"{key}: 分布必须是对象")
                if distribution.get("kind", "zero") not in {"zero", "none"}:
                    offset_value = _distribution_offset(
                        distribution,
                        param_spec=param_spec,
                        key=key,
                        master_seed=master_seed,
                        machine_index=machine_index,
                        machine_id=machine_id,
                    )
                    path.append(f"distribution:{distribution.get('kind')}")
                    source = f"distribution:{distribution.get('kind')}"
                else:
                    offset_value = (
                        _as_complex_pair(distribution.get("value", 0.0), key)
                        if complex_type
                        else _as_scalar(distribution.get("value", 0.0), key)
                    )
            else:
                offset_value = (
                    _as_complex_pair(offset_entry, key)
                    if complex_type
                    else _as_scalar(offset_entry, key)
                )
            if not _offset_is_zero(offset_value):
                base_value = _combine(base_value, offset_value, complex_type=complex_type)
                if "machine_offset" not in path and source == "nominal":
                    path.append("machine_offset")
            calibrated, calibration_record, cal_path = _apply_calibration(
                key=key,
                instance=instance_id,
                base=base_value,
                nominal=nominal_value,
                complex_type=complex_type,
                calibrations=calibrations,
                calibration_version=calibration_version,
                param_names=names,
            )
            if cal_path:
                path.extend(cal_path)
            effective = _validate_value(calibrated, param_spec, f"{key}.effective")
            records[key] = {
                "key": key,
                "instance": instance_id,
                "param": name,
                "type": param_spec.get("type", "real"),
                "unit": param_spec.get("unit", ""),
                "nominal": nominal_value,
                "offset": offset_value,
                "distribution": (dict(distribution) if isinstance(distribution, Mapping) else None),
                "calibration": calibration_record,
                "effective": effective,
                "source": source,
                "evidence": entry_evidence,
                "path": path,
            }
    unknown_params = sorted(set(raw_parameters) - known_keys)
    if unknown_params:
        raise MachineError(
            "unknown_parameter",
            f"未知参数键 {unknown_params[0]!r}",
            details={"keys": unknown_params},
        )
    unknown_dist = sorted(set(raw_distributions) - known_keys)
    if unknown_dist:
        raise MachineError(
            "unknown_parameter",
            f"未知分布参数键 {unknown_dist[0]!r}",
            details={"keys": unknown_dist},
        )
    for cal_key in calibrations:
        if not isinstance(cal_key, str) or not cal_key:
            raise MachineError("invalid_calibration", "标定键必须是非空字符串")
        if "." not in cal_key:
            raise MachineError("invalid_calibration", f"标定键 {cal_key!r} 缺少实例前缀")
        if cal_key not in known_keys:
            raise MachineError(
                "unknown_parameter",
                f"标定指向未知参数 {cal_key!r}",
                details={"key": cal_key},
            )
    # Alias conflicts are checked after all records are known.
    for cal_key in calibrations:
        instance_id, _, name = cal_key.partition(".")
        alias_group = _ALIAS_GROUPS.get(cal_key)
        if alias_group is None:
            continue
        names = param_names_by_instance.get(instance_id, set())
        for other in calibrations:
            if other == cal_key or not other.startswith(f"{instance_id}."):
                continue
            other_name = other.split(".", 1)[1]
            if other_name in alias_group and other_name not in names:
                raise MachineError(
                    "calibration_conflict",
                    f"{instance_id}: {cal_key} 与 {other} 重复描述透射率/效率，禁止叠加",
                    details={"key": cal_key, "other": other},
                )
    identity = _hash_payload(
        {
            "machine_id": machine_id,
            "version": version,
            "design_hash": design_hash,
            "spec_hash": spec_hash,
            "parameters": records,
            "calibration_version": calibration_version,
            "master_seed": master_seed,
            "machine_index": machine_index,
            "random_algorithm": algorithm,
        }
    )
    settings_defaults = raw_spec.get("settings_defaults", {})
    if not isinstance(settings_defaults, Mapping):
        raise MachineError("invalid_spec", "settings_defaults 必须是对象")
    return MachineSnapshot(
        machine_id=machine_id,
        version=version,
        design_id=design.design_id,
        design_revision=design.revision,
        design_hash=design_hash,
        design_snapshot=_freeze_value(design_dump),
        spec_hash=spec_hash,
        master_seed=master_seed,
        machine_index=machine_index,
        random_algorithm=algorithm,
        calibration_version=calibration_version,
        parameters=_freeze_value(records),
        parameter_evidence=_freeze_value(evidence),
        calibrations=_freeze_value(dict(calibrations)),
        settings_defaults=_freeze_value(dict(settings_defaults)),
        identity=identity,
    )


def _offset_is_zero(offset: Any) -> bool:
    if isinstance(offset, (list, tuple)):
        return all(float(item) == 0.0 for item in offset)
    return float(offset) == 0.0


def machine_parameter_overrides(
    machine: MachineSnapshot, setting: Mapping[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """Return nested physical-instance overrides for preparation adapters."""

    effective = resolve_parameters(machine, setting or {})
    out: dict[str, dict[str, Any]] = {}
    for _key, record in effective.records.items():
        instance_id = record["instance"]
        out.setdefault(instance_id, {})[record["param"]] = record["final"]
    return out


def resolve_parameters(
    machine: MachineSnapshot, setting: Mapping[str, Any] | None = None
) -> EffectiveParameters:
    """Resolve machine static values plus explicit setting overrides."""

    if not isinstance(machine, MachineSnapshot):
        raise TypeError("resolve_parameters expects a MachineSnapshot")
    raw_setting = dict(setting or {})
    overrides = raw_setting.get("overrides", {})
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, Mapping):
        raise MachineError("invalid_setting", "overrides 必须是对象")
    known = set(machine.parameters.keys())
    for key in overrides:
        if key not in known:
            raise MachineError(
                "unknown_parameter",
                f"设置覆盖指向未知参数 {key!r}",
                details={"key": key},
            )
    design = parse_design(machine.design_document())
    catalog = _catalog_devices()
    kinds = {str(item["id"]): str(item["kind"]) for item in design.instances}
    values: dict[str, Any] = {}
    records: dict[str, Any] = {}
    path_cache: dict[str, str] = {}
    for key, raw_record in machine.parameters.items():
        record = _thaw_value(raw_record)
        instance_id, _, name = key.partition(".")
        param_spec = _param_spec(kinds[instance_id], name)
        if param_spec is None:
            continue
        complex_type = param_spec.get("type") == "complex"
        effective = record["effective"]
        final = list(effective) if complex_type else effective
        path = list(record["path"])
        source = record["source"]
        if key in overrides:
            override = overrides[key]
            if complex_type:
                final = _as_complex_pair(override, key)
            else:
                final = _validate_value(override, param_spec, f"{key}.override")
            path.append("setting_override")
            source = "setting_override"
        if complex_type:
            final = _validate_value(final, param_spec, key)
        else:
            final = _validate_value(final, param_spec, key)
        values[key] = final
        records[key] = {
            **record,
            "final": final,
            "effective": final,
            "source": source,
            "path": path,
        }
    setting_hash = _hash_payload(
        {key: value for key, value in raw_setting.items() if key != "overrides"}
    )
    fingerprint = _hash_payload(
        {
            "machine_identity": machine.identity,
            "setting_hash": setting_hash,
            "overrides": {key: values[key] for key in sorted(overrides)},
            "values": values,
        }
    )
    return EffectiveParameters(
        machine_id=machine.machine_id,
        machine_version=machine.version,
        machine_identity=machine.identity,
        setting_hash=setting_hash,
        values=MappingProxyType(values),
        records=MappingProxyType(records),
        fingerprint=fingerprint,
    )


def machine_snapshot_from_dict(raw: Mapping[str, Any]) -> MachineSnapshot:
    """Rebuild a frozen MachineSnapshot from its stored JSON form."""

    if not isinstance(raw, Mapping) or raw.get("schema") != "machine_snapshot_v1":
        raise MachineError("invalid_machine", "机器快照格式无效")
    try:
        return MachineSnapshot(
            machine_id=str(raw["machine_id"]),
            version=int(raw["version"]),
            design_id=str(raw["design_id"]),
            design_revision=int(raw["design_revision"]),
            design_hash=str(raw["design_hash"]),
            design_snapshot=_freeze_value(raw["design_snapshot"]),
            spec_hash=str(raw["spec_hash"]),
            master_seed=int(raw["master_seed"]),
            machine_index=int(raw["machine_index"]),
            random_algorithm=str(raw["random_algorithm"]),
            calibration_version=raw.get("calibration_version"),
            parameters=_freeze_value(raw["parameters"]),
            parameter_evidence=_freeze_value(raw.get("parameter_evidence", {})),
            calibrations=_freeze_value(raw.get("calibrations", {})),
            settings_defaults=_freeze_value(raw.get("settings_defaults", {})),
            identity=str(raw["identity"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise MachineError("invalid_machine", f"机器快照字段无效：{exc}") from exc
