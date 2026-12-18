"""Engineering configuration parsing and binding to physical network leaves.

``engineering_v1`` is optional; when absent the legacy network behaviour and
fingerprint are unchanged.  Every item records its numeric value, SI unit,
source, reference plane, applicability domain and model version.  Parsing is
strict: unknown fields, negative powers, non-finite values, wrong units,
optical-to-ADC direct chains and missing frequency responses are rejected with
the location and reason.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from cvsim.tdm.errors import TdmError
from cvsim.tdm.network_io import NetworkDesign
from cvsim.tdm.receiver import ReceiverDecision, resolve_receiver

ENGINEERING_VERSION = "engineering_v1"
PROJECT_SCHEMA = "engineering_project_v1"
_UNIT_SCALE = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "ps": 1e-12}


class EngineeringError(TdmError):
    """Raised for invalid or incompatible engineering configurations."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "engineering_invalid",
        location: str = "",
    ) -> None:
        self.code = code
        self.location = location
        super().__init__(f"{location + ': ' if location else ''}{message}")


def _canonical_hash(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _finite(value: Any, location: str, *, nonneg: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EngineeringError("必须是实数", code="invalid_type", location=location)
    number = float(value)
    if not math.isfinite(number):
        raise EngineeringError("必须是有限实数", code="invalid_value", location=location)
    if nonneg and number < 0.0:
        raise EngineeringError("不能为负", code="invalid_value", location=location)
    return number


def _reject_unknown(mapping: Mapping[str, Any], allowed: set[str], location: str) -> None:
    unknown = set(mapping) - allowed
    if unknown:
        raise EngineeringError(
            f"不支持的字段 {sorted(unknown)}", code="unsupported_field", location=location
        )


@dataclass(frozen=True)
class EngineeringSpec:
    """Parsed ``engineering_v1`` configuration.

    Attributes:
        version: Engineering model version (fixed to ``engineering_v1``).
        time_base: Effective slot/sample clock description.
        delays: Delay bindings keyed by physical delay instance id.
        lo: Shared local-oscillator definition.
        receivers: Receiver bindings keyed by detector physical instance id.
        windows: Measurement window specifications.
        delivery: Delivery latency policy.
        storage: Waveform retention policy.
        raw: Canonical source mapping for lossless export.
    """

    version: str
    time_base: dict[str, Any]
    delays: dict[str, dict[str, Any]]
    lo: dict[str, Any]
    receivers: dict[str, dict[str, Any]]
    windows: tuple[dict[str, Any], ...]
    delivery: dict[str, Any]
    storage: dict[str, Any]
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.delays and not self.receivers and self.lo == {} and not self.windows


@dataclass(frozen=True)
class EngineeringPlan:
    """Bound engineering plan with capabilities, diagnostics and fingerprint.

    Attributes:
        spec: Effective parsed configuration.
        bound_receivers: Receiver id -> resolved decision.
        bound_delays: Delay id -> effective delay metadata with source path.
        source_paths: Physical instance id -> source-map provenance path.
        capabilities: Capability table (sampled/moments/posterior/feedforward/
            internal quantities) with availability and reason.
        assumptions: Declared physical assumptions.
        diagnostics: Structured diagnostics.
        fingerprint: Fingerprint of physical configuration only.
        is_legacy: True when no engineering configuration was supplied.
        version: Plan model version.
    """

    spec: EngineeringSpec
    bound_receivers: dict[str, ReceiverDecision]
    bound_delays: dict[str, dict[str, Any]]
    source_paths: dict[str, dict[str, Any]]
    capabilities: dict[str, dict[str, Any]]
    assumptions: tuple[str, ...]
    diagnostics: tuple[dict[str, Any], ...]
    fingerprint: str
    is_legacy: bool = False
    version: str = "engineering_plan_v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "is_legacy": self.is_legacy,
            "fingerprint": self.fingerprint,
            "capabilities": self.capabilities,
            "assumptions": list(self.assumptions),
            "diagnostics": list(self.diagnostics),
            "bound_delays": self.bound_delays,
            "source_paths": self.source_paths,
            "receivers": {k: v.to_dict() for k, v in self.bound_receivers.items()},
            "time_base": self.spec.time_base,
        }


def parse_engineering(raw: Mapping[str, Any] | None) -> EngineeringSpec:
    """Parse and validate an ``engineering_v1`` mapping.

    Args:
        raw: Engineering mapping or ``None``/``{}`` for a legacy project.

    Returns:
        A validated :class:`EngineeringSpec`.

    Raises:
        EngineeringError: with location and reason for any invalid value.
    """

    if raw is None or raw == {}:
        return EngineeringSpec(
            version=ENGINEERING_VERSION,
            time_base={},
            delays={},
            lo={},
            receivers={},
            windows=(),
            delivery={},
            storage={},
            raw={},
        )
    if not isinstance(raw, Mapping):
        raise EngineeringError("engineering 必须是对象", location="engineering")
    _reject_unknown(
        raw,
        {
            "version",
            "time_base",
            "delays",
            "lo",
            "receivers",
            "windows",
            "delivery",
            "storage",
            "slot_controls",
        },
        "engineering",
    )
    version = raw.get("version", ENGINEERING_VERSION)
    if version != ENGINEERING_VERSION:
        raise EngineeringError(
            f"未知工程版本 {version!r}，仅支持 {ENGINEERING_VERSION}",
            code="unsupported_version",
            location="engineering.version",
        )

    # --- time base ---------------------------------------------------------
    time_base_raw = raw.get("time_base", {})
    if not isinstance(time_base_raw, Mapping):
        raise EngineeringError("必须是对象", location="engineering.time_base")
    _reject_unknown(
        time_base_raw,
        {"slot_period_s", "sample_rate_hz", "sample_clock", "source", "version"},
        "engineering.time_base",
    )
    time_base = dict(time_base_raw)
    if "slot_period_s" in time_base:
        period = _finite(
            time_base["slot_period_s"], "engineering.time_base.slot_period_s", nonneg=True
        )
        if period <= 0.0:
            raise EngineeringError(
                "slot_period_s 必须为正", location="engineering.time_base.slot_period_s"
            )
        time_base["slot_period_s"] = period
    if "sample_rate_hz" in time_base:
        rate = _finite(
            time_base["sample_rate_hz"], "engineering.time_base.sample_rate_hz", nonneg=True
        )
        if rate <= 0.0:
            raise EngineeringError(
                "sample_rate_hz 必须为正", location="engineering.time_base.sample_rate_hz"
            )
        time_base["sample_rate_hz"] = rate

    # --- delays ------------------------------------------------------------
    delays_raw = raw.get("delays", {})
    if not isinstance(delays_raw, Mapping):
        raise EngineeringError("必须是对象", location="engineering.delays")
    delays: dict[str, dict[str, Any]] = {}
    for delay_id, item in delays_raw.items():
        loc = f"engineering.delays.{delay_id}"
        if not isinstance(item, Mapping):
            raise EngineeringError("必须是对象", location=loc)
        _reject_unknown(
            item,
            {
                "nominal_slots",
                "deviation_s",
                "unit",
                "source",
                "reference_plane",
                "version",
                "domain",
            },
            loc,
        )
        nominal = item.get("nominal_slots")
        if isinstance(nominal, bool) or not isinstance(nominal, int) or nominal < 0:
            raise EngineeringError("nominal_slots 必须是非负整数", location=f"{loc}.nominal_slots")
        unit = item.get("unit", "s")
        if unit not in _UNIT_SCALE:
            raise EngineeringError(
                f"不支持的时间单位 {unit!r}；允许 {sorted(_UNIT_SCALE)}",
                code="invalid_unit",
                location=f"{loc}.unit",
            )
        deviation = _finite(item.get("deviation_s", 0.0), f"{loc}.deviation_s") * _UNIT_SCALE[unit]
        total = nominal * float(time_base.get("slot_period_s", 0.0)) + deviation
        if nominal == 0 and deviation < 0.0:
            raise EngineeringError(
                "物理延迟不能为负（nominal_slots=0 且 deviation<0）",
                code="negative_delay",
                location=f"{loc}.deviation_s",
            )
        delays[str(delay_id)] = {
            "nominal_slots": int(nominal),
            "deviation_s": float(deviation),
            "unit": "s",
            "source": item.get("source", "assumption"),
            "reference_plane": item.get("reference_plane", "delay_out"),
            "version": item.get("version", "v1"),
            "domain": item.get("domain", "sub-slot delay projection; rectangular modes"),
            "total_delay_s": float(total),
        }

    # --- shared LO ---------------------------------------------------------
    lo_raw = raw.get("lo", {})
    if not isinstance(lo_raw, Mapping):
        raise EngineeringError("必须是对象", location="engineering.lo")
    _reject_unknown(
        lo_raw,
        {
            "power_w",
            "frequency_hz",
            "wavelength_m",
            "phase",
            "matched",
            "source",
            "reference_plane",
            "version",
        },
        "engineering.lo",
    )
    lo: dict[str, Any] = {}
    if lo_raw:
        power = _finite(lo_raw.get("power_w"), "engineering.lo.power_w", nonneg=True)
        if power < 0.0:
            raise EngineeringError("本振功率不能为负", location="engineering.lo.power_w")
        if lo_raw.get("frequency_hz") is None and lo_raw.get("wavelength_m") is None:
            raise EngineeringError(
                "缺少 frequency_hz 或 wavelength_m", code="missing_field", location="engineering.lo"
            )
        lo = dict(lo_raw)
        lo["power_w"] = power
        if lo.get("frequency_hz") is not None:
            lo["frequency_hz"] = _finite(lo["frequency_hz"], "engineering.lo.frequency_hz")
            if lo["frequency_hz"] <= 0.0:
                raise EngineeringError(
                    "frequency_hz 必须为正", location="engineering.lo.frequency_hz"
                )
        if lo.get("wavelength_m") is not None:
            lo["wavelength_m"] = _finite(lo["wavelength_m"], "engineering.lo.wavelength_m")
            if lo["wavelength_m"] <= 0.0:
                raise EngineeringError(
                    "wavelength_m 必须为正", location="engineering.lo.wavelength_m"
                )
        if "phase" in lo:
            lo["phase"] = _finite(lo["phase"], "engineering.lo.phase")

    # --- receiver chains ---------------------------------------------------
    receivers_raw = raw.get("receivers", {})
    if not isinstance(receivers_raw, Mapping):
        raise EngineeringError("必须是对象", location="engineering.receivers")
    receivers: dict[str, dict[str, Any]] = {}
    for recv_id, item in receivers_raw.items():
        loc = f"engineering.receivers.{recv_id}"
        if not isinstance(item, Mapping):
            raise EngineeringError("必须是对象", location=loc)
        chain = dict(item)
        # Reject optical signal wired straight to an ADC: a valid chain must
        # declare the optical mixer and both photodiodes.
        if "adc" in chain and not any(k in chain for k in ("pd_minus", "pd_plus")):
            raise EngineeringError(
                "光信号不能直接进入 ADC：缺少混频器/光电二极管接收链",
                code="incompatible_chain",
                location=loc,
            )
        for required in ("beam_splitter", "pd_minus", "pd_plus"):
            if required not in chain:
                raise EngineeringError(
                    f"接收链缺少 {required}",
                    code="incompatible_chain",
                    location=f"{loc}.{required}",
                )
        if chain.get("signal_kind", "optical") != "optical":
            raise EngineeringError(
                "接收链输入信号种类必须为 optical",
                code="incompatible_chain",
                location=f"{loc}.signal_kind",
            )
        # Missing frequency response: waveform/ADC chains must declare a 3 dB
        # bandwidth in the electronic or photodiode model.
        wants_waveform = bool(chain.get("waveform", True)) or "adc" in chain
        if wants_waveform:
            electronic = chain.get("electronic", {})
            has_bw = isinstance(electronic, Mapping) and "bandwidth_hz" in electronic
            for pd in ("pd_minus", "pd_plus"):
                p = chain.get(pd, {})
                if isinstance(p, Mapping) and "bandwidth_hz" in p:
                    has_bw = True
            if not has_bw:
                raise EngineeringError(
                    "缺少频响（bandwidth_hz），无法建立有限带宽接收链",
                    code="missing_frequency_response",
                    location=loc,
                )
        if "unit" in chain and chain["unit"] not in {"V", "A", "normalized_quadrature"}:
            raise EngineeringError(
                f"不支持的输出单位 {chain['unit']!r}",
                code="invalid_unit",
                location=f"{loc}.unit",
            )
        receivers[str(recv_id)] = chain

    # --- windows / delivery / storage -------------------------------------
    windows_raw = raw.get("windows", [])
    if not isinstance(windows_raw, (list, tuple)):
        raise EngineeringError("必须是数组", location="engineering.windows")
    windows: list[dict[str, Any]] = []
    for i, item in enumerate(windows_raw):
        loc = f"engineering.windows[{i}]"
        if not isinstance(item, Mapping):
            raise EngineeringError("必须是对象", location=loc)
        _reject_unknown(item, {"name", "start_s", "stop_s", "integration"}, loc)
        a = _finite(item.get("start_s"), f"{loc}.start_s")
        b = _finite(item.get("stop_s"), f"{loc}.stop_s")
        if b <= a:
            raise EngineeringError("窗口必须满足 stop_s > start_s", location=loc)
        windows.append(
            {
                "name": str(item.get("name", f"w{i}")),
                "start_s": a,
                "stop_s": b,
                "integration": str(item.get("integration", "rectangular")),
            }
        )
    delivery_raw = raw.get("delivery", {})
    if not isinstance(delivery_raw, Mapping):
        raise EngineeringError("必须是对象", location="engineering.delivery")
    _reject_unknown(delivery_raw, {"latency_s", "source"}, "engineering.delivery")
    delivery = dict(delivery_raw)
    if "latency_s" in delivery:
        delivery["latency_s"] = _finite(
            delivery["latency_s"], "engineering.delivery.latency_s", nonneg=True
        )
    storage_raw = raw.get("storage", {})
    if not isinstance(storage_raw, Mapping):
        raise EngineeringError("必须是对象", location="engineering.storage")
    _reject_unknown(
        storage_raw, {"retain_waveforms", "history", "max_bytes"}, "engineering.storage"
    )
    storage = dict(storage_raw)
    if "max_bytes" in storage:
        storage["max_bytes"] = int(
            _finite(storage["max_bytes"], "engineering.storage.max_bytes", nonneg=True)
        )
    slot_controls = raw.get("slot_controls", [])
    if not isinstance(slot_controls, (list, tuple)):
        raise EngineeringError("slot_controls 必须是数组", location="engineering.slot_controls")
    for i, item in enumerate(slot_controls):
        if not isinstance(item, Mapping):
            raise EngineeringError("必须是对象", location=f"engineering.slot_controls[{i}]")
        _reject_unknown(
            item, {"slot", "effective_s", "target", "flip_phase"}, f"engineering.slot_controls[{i}]"
        )
        if "effective_s" in item:
            _finite(item["effective_s"], f"engineering.slot_controls[{i}].effective_s")

    canonical = {
        "version": ENGINEERING_VERSION,
        "time_base": time_base,
        "delays": delays,
        "lo": lo,
        "receivers": receivers,
        "windows": windows,
        "delivery": delivery,
        "storage": storage,
    }
    if slot_controls:
        canonical["slot_controls"] = [dict(item) for item in slot_controls]
    return EngineeringSpec(
        version=ENGINEERING_VERSION,
        time_base=time_base,
        delays=delays,
        lo=lo,
        receivers=receivers,
        windows=tuple(windows),
        delivery=delivery,
        storage=storage,
        raw=canonical,
    )


def pack_engineering_project(
    project: Mapping[str, Any], engineering: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Wrap a v1/v2 optical project with an optional engineering config."""
    if engineering is None or engineering == {}:
        return dict(project)
    # Validate the engineering block without touching the optical project.
    parse_engineering(engineering)
    return {
        "schema": PROJECT_SCHEMA,
        "project": dict(project),
        "engineering": dict(engineering),
    }


def unpack_engineering_project(
    document: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Split an engineering project back into the lossless optical project."""
    if not isinstance(document, Mapping):
        raise EngineeringError("document must be a mapping")
    if document.get("schema") != PROJECT_SCHEMA:
        return dict(document), None
    _reject_unknown(document, {"schema", "project", "engineering"}, "project")
    project = document.get("project")
    if not isinstance(project, Mapping):
        raise EngineeringError("缺少 project", location="project")
    engineering = document.get("engineering")
    if engineering is not None:
        parse_engineering(engineering)
    return dict(project), (None if engineering is None else dict(engineering))


def _source_path_for(
    instance_id: str, source_map: Mapping[str, Any] | None, flat_ids: Mapping[str, Any] | None
) -> dict[str, Any]:
    if flat_ids and instance_id in flat_ids:
        return dict(flat_ids[instance_id])
    if isinstance(source_map, Mapping):
        # Accept both {"physical_id": {...}} and SourceMap.to_dict() layouts.
        for key in ("leaves", "physical", "origins", "instances"):
            sub = source_map.get(key)
            if isinstance(sub, Mapping) and instance_id in sub:
                value = sub[instance_id]
                return dict(value) if isinstance(value, Mapping) else {"origin": value}
        if instance_id in source_map:
            value = source_map[instance_id]
            return dict(value) if isinstance(value, Mapping) else {"origin": value}
    return {"physical_id": instance_id, "origin": "root"}


def _capabilities(
    plan_spec: EngineeringSpec, decisions: Mapping[str, ReceiverDecision]
) -> dict[str, dict[str, Any]]:
    has_receivers = bool(decisions)
    any_review = any(d.calibration_status != "valid" for d in decisions.values())
    has_abs = (
        all(
            d.available_outputs.get("photocurrent", {}).get("available", False)
            for d in decisions.values()
        )
        if has_receivers
        else False
    )
    has_waveform = (
        all(
            d.available_outputs.get("waveform", {}).get("available", False)
            for d in decisions.values()
        )
        if has_receivers
        else False
    )
    caps: dict[str, dict[str, Any]] = {
        "sampled": {
            "available": True,
            "reason": "采样路径始终可用（工程配置只声明读出链）" if has_receivers else "旧理想采样",
        },
        "predictable_moments": {
            "available": True,
            "reason": "固定线性设置下可预测矩",
        },
        "posterior": {
            "available": has_receivers and not any_review,
            "reason": "线性高斯可见后验可用"
            if (has_receivers and not any_review)
            else (
                "缺少接收链" if not has_receivers else "标定待复核或含未建模非线性，精确后验不可用"
            ),
        },
        "feedforward": {
            "available": has_receivers and not any_review,
            "reason": "因果前馈使用已交付公开记录"
            if (has_receivers and not any_review)
            else ("缺少接收链" if not has_receivers else "标定待复核，前馈模型未确认"),
        },
        "internal_photocurrent": {
            "available": has_abs and has_waveform,
            "reason": "具备单管绝对响应度"
            if (has_abs and has_waveform)
            else "缺少绝对响应度或频响，内部量不可用",
        },
    }
    if any_review:
        caps["posterior"]["last_valid_time_s"] = None
    return caps


def bind_engineering(
    spec: EngineeringSpec,
    design: NetworkDesign,
    source_map: Mapping[str, Any] | None = None,
) -> EngineeringPlan:
    """Bind an engineering spec to concrete physical instances of a design.

    Args:
        spec: Parsed engineering spec.
        design: Final (post-override) network design.
        source_map: ``FlatProject.source_map.to_dict()`` mapping physical ids to
            origin paths; layout/canvas is irrelevant to the fingerprint.

    Returns:
        An :class:`EngineeringPlan`.

    Raises:
        EngineeringError: for missing/duplicate bindings, wrong object type or
            incompatible receiver configuration.
    """

    instances = {str(item["id"]): dict(item) for item in design.instances}
    if spec.is_empty:
        caps = _capabilities(spec, {})
        return EngineeringPlan(
            spec=spec,
            bound_receivers={},
            bound_delays={},
            source_paths={
                iid: _source_path_for(iid, source_map, None) for iid in sorted(instances)
            },
            capabilities=caps,
            assumptions=("旧网络沿用理想离散时间模与理想零差，未启用工程模型",),
            diagnostics=({"code": "legacy_no_engineering", "message": "未提供工程配置"},),
            fingerprint="",
            is_legacy=True,
        )

    diagnostics: list[dict[str, Any]] = []
    bound_receivers: dict[str, ReceiverDecision] = {}
    bound_delays: dict[str, dict[str, Any]] = {}
    source_paths: dict[str, dict[str, Any]] = {
        iid: _source_path_for(iid, source_map, instances[iid].get("source_path"))
        for iid in sorted(instances)
    }

    # Every receiver id must bind to a unique detector instance.
    for recv_id, chain in spec.receivers.items():
        loc = f"engineering.receivers.{recv_id}"
        if recv_id not in instances:
            raise EngineeringError(
                f"目标物理实例 {recv_id!r} 不存在（可能已被删除或改布局未同步）",
                code="missing_target",
                location=loc,
            )
        inst = instances[recv_id]
        kind = inst.get("kind")
        if kind not in {"homodyne", "heterodyne", "detector"}:
            raise EngineeringError(
                f"接收链只能绑定到光学探测器件，{recv_id!r} 的 kind={kind!r} 不兼容",
                code="incompatible_chain",
                location=loc,
            )
        # Build effective binding with shared LO; validate through receiver.
        merged = dict(chain)
        if "lo" not in merged and spec.lo:
            merged["lo"] = dict(spec.lo)
        if "lo" not in merged:
            raise EngineeringError("接收链缺少共享本振定义 lo", code="missing_field", location=loc)
        # Machine/design params override once.
        effective = {
            "receiver_id": recv_id,
            "device_params": inst.get("params", {}),
            "design_id": design.design_id,
            "revision": design.revision,
        }
        # ``unit`` selects the requested engineering output in the Lab layer;
        # the receiver resolver only accepts its own binding fields.
        resolved_chain = {k: v for k, v in merged.items() if k != "unit"}
        decision = resolve_receiver(resolved_chain, effective, requested_outputs=None)
        bound_receivers[recv_id] = decision
        source_paths[recv_id] = _source_path_for(recv_id, source_map, inst.get("source_path"))
        diagnostics.append(
            {
                "code": "receiver_bound",
                "location": loc,
                "model": decision.actual_model,
                "calibration_status": decision.calibration_status,
            }
        )

    # Delays must bind to physical delay instances.
    for delay_id, item in spec.delays.items():
        loc = f"engineering.delays.{delay_id}"
        if delay_id not in instances:
            raise EngineeringError(
                f"延时目标 {delay_id!r} 不存在", code="missing_target", location=loc
            )
        inst = instances[delay_id]
        if inst.get("kind") != "delay":
            raise EngineeringError(
                f"{delay_id!r} 不是延时器件（kind={inst.get('kind')!r}）",
                code="incompatible_chain",
                location=loc,
            )
        design_d = inst.get("params", {}).get("d")
        bound_delays[delay_id] = {
            **item,
            "physical_id": delay_id,
            "design_design_d_slots": design_d,
            "source_path": source_paths[delay_id],
        }
        diagnostics.append({"code": "delay_bound", "location": loc, "target": delay_id})

    # Keep provenance of every physical leaf for traceability.
    for iid in sorted(instances):
        source_paths.setdefault(
            iid, _source_path_for(iid, source_map, instances[iid].get("source_path"))
        )

    # Assumptions and capability table.
    assumptions = [
        "合成参数，仅用于软件验证（无实测数据时）"
        if spec.lo.get("source", "synthetic") == "synthetic"
        else "工程参数来源见标定记录",
        "真空方差 1/2，ħ=1，xxpp；强相干本振线性化",
    ]
    for recv_id, decision in bound_receivers.items():
        assumptions.extend(f"{recv_id}: {a}" for a in decision.assumptions)
        for warning in decision.warnings:
            diagnostics.append(
                {"code": "calibration_review", "location": recv_id, "message": warning}
            )
    caps = _capabilities(spec, bound_receivers)
    for recv_id, decision in bound_receivers.items():
        for output_name, info in decision.available_outputs.items():
            if not info.get("available", False):
                diagnostics.append(
                    {
                        "code": "output_unavailable",
                        "location": f"{recv_id}.{output_name}",
                        "reason": info.get("reason", ""),
                    }
                )

    # Fingerprint over physical configuration only (no layout, no canvas).
    physical_payload = {
        "engineering_version": spec.version,
        "time_base": spec.time_base,
        "delays": spec.delays,
        "lo": spec.lo,
        "receivers": dict(spec.receivers),
        "windows": list(spec.windows),
        "delivery": spec.delivery,
        "storage": spec.storage,
        "instances": [
            {
                "id": iid,
                "kind": instances[iid].get("kind"),
                "version": instances[iid].get("version"),
                "params": instances[iid].get("params"),
                "basis": instances[iid].get("basis"),
            }
            for iid in sorted(instances)
        ],
        "bindings": sorted(bound_receivers),
        "receiver_models": {k: v.actual_model for k, v in sorted(bound_receivers.items())},
    }
    fingerprint = _canonical_hash(physical_payload)
    return EngineeringPlan(
        spec=spec,
        bound_receivers=bound_receivers,
        bound_delays=bound_delays,
        source_paths=source_paths,
        capabilities=caps,
        assumptions=tuple(assumptions),
        diagnostics=tuple(diagnostics),
        fingerprint=fingerprint,
        is_legacy=False,
    )
