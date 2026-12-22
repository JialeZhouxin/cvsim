"""P7B recompute planning: pure invalidation preview before any execution.

``plan_recompute`` only reads frozen configuration, commit summaries and
checkpoints; it never creates a branch, advances a model, constructs an
``IncrementalRunner`` (which runs a baseline in its constructor) or allocates
recompute results.  Execution helpers (:func:`recompute_readout`) live in the
same module and are added by the P7B local refinement step.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass, replace
from typing import Any, cast

from cvsim.lab.engineering_local import (
    LocalRefinementError,
    _apply_channel_overrides,
    _grid_changed,
    recompute_lab_engineering_range,
    resolve_window_change_bindings,
)
from cvsim.lab.engineering_run import (
    EngineeringChannel,
    PreparedEngineeringRun,
    _signal_window_sources_for_channel,
)
from cvsim.lab.experiment_analysis import (
    AnalysisError,
    AnalysisReport,
    AnalysisSource,
    _clock_dict,
    _match_original,
    _original_window_rows,
    _report_summary,
    _slot_from_start,
    normalize_windows,
    resolve_analysis_source,
)
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.tdm.budget import estimate_engineering_components
from cvsim.tdm.digitizer import AdcSpec
from cvsim.tdm.engineering import EngineeringError, parse_receiver_adc
from cvsim.tdm.errors import TdmError
from cvsim.tdm.incremental import Change, IncrementalError, compute_invalidation
from cvsim.tdm.policy import PolicyError, normalize_control_policy
from cvsim.tdm.response import ResponseError, ResponsePlan
from cvsim.tdm.timebase import SampleClock
from cvsim.tdm.window_control import MAX_TARGET_SLOT

RECOMPUTE_PLAN_VERSION = "recompute_plan_v1"

_KIND_ALIASES = {
    "layout": "layout",
    "color": "layout",
    "colour": "layout",
    "style": "layout",
    "query": "query",
    "record": "query",
    "window": "window",
    "offline_window": "window",
    "rewindow": "window",
    "readout": "readout",
    "engineering": "readout",
    "detector": "readout",
    "receiver": "readout",
    "policy": "policy",
    "gain": "policy",
    "future_gain": "policy",
    "parameter": "parameter",
    "design": "parameter",
    "beamsplitter": "parameter",
    "measure_angle": "parameter",
    "delay": "delay",
    "topology": "topology",
    "process": "process",
    "shared_noise": "process",
    "control_window": "window",
    "feedback_window": "window",
    "control_delay": "control_delay",
    "delay_control": "control_delay",
    "feedback_delay": "control_delay",
    "control_gain": "control_gain",
    "controller_gain": "control_gain",
    "feedback": "feedback",
    "closed_loop": "feedback",
    "feedback_recompute": "feedback",
}
_ALLOWED_CHANGE_KEYS = {
    "kind",
    "type",
    "category",
    "channel",
    "patch",
    "policy_patch",
    "instance",
    "param",
    "value",
    "effective_from_slot",
    "effective_slot",
    "requested_slot",
    "random_policy",
    "reset_channels",
    "feeds_control",
    "note",
    "branch_name",
    "windows",
    "window",
    "window_name",
    "binding_id",
    "window_source_device",
    "target",
    "computation_delay_s",
    "driver_delay_s",
    "delay_s",
    "control_delay_s",
    "gain",
    "offset",
    "change_kind",
}
_READOUT_PATCH_KEYS = {
    "bandwidth_hz",
    "adc",
    "quantized",
    "clock",
    "response_plan",
    "reset_history",
}
_CLOCK_PATCH_KEYS = {
    "name",
    "period_s",
    "sample_rate_hz",
    "origin_s",
    "drift",
    "jitter",
    "missing",
    "allow_reversal",
    "source",
    "version",
}


class RecomputeError(TdmError):
    """Structured recompute planning/execution error."""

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


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, complex):
        return {"re": float(value.real), "im": float(value.imag)}
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            return value.item()
        except (TypeError, ValueError):
            pass
    return value


def _canonical_hash(payload: Any) -> str:
    text = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def plan_digest(plan: RecomputePlan | Mapping[str, Any]) -> str:
    """Canonical digest of a preview plan; execution must present this value."""
    data: dict[str, Any] = (
        dict(plan.to_dict()) if isinstance(plan, RecomputePlan) else dict(plan)
    )
    data.pop("preview_digest", None)
    return _canonical_hash(_json_safe(data))


def _finite(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RecomputeError("invalid_change", f"{name} 必须是实数", details={"field": name})
    number = float(value)
    if not math.isfinite(number) or (positive and number <= 0.0):
        raise RecomputeError(
            "invalid_change",
            f"{name} 必须是有限{'正' if positive else ''}实数",
            details={"field": name},
        )
    return number


def _int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RecomputeError(
            "invalid_change",
            f"{name} 必须是 >= {minimum} 的整数",
            details={"field": name},
        )
    return int(value)


@dataclass(frozen=True)
class RecomputePlan:
    """Preview of a recompute request; pure data, no execution performed."""

    version: str
    experiment_id: str
    branch_id: str
    branch: str
    commit_id: str
    commit_version: int
    prepared_fingerprint: str
    engineering_fingerprint: str
    prepared_identity: str
    setting: str
    category: str
    execution: str
    change_summary: dict[str, Any]
    change_digest: str
    first_affected_slot: int | None
    first_affected_event: int | None
    first_affected_time_s: float | None
    model_effective_slot: int | None
    history_start_slot: int | None
    checkpoint_slot: int | None
    checkpoint_commit_id: str | None
    checkpoint_status: str
    checkpoint_pending_ideal_slots: tuple[int, ...]
    replay_prefix_range: tuple[int, int] | None
    recompute_range: tuple[int, int] | None
    output_range: tuple[int, int] | None
    affected_channels: tuple[str, ...]
    affected_controls: tuple[dict[str, Any], ...]
    requires_feedback_recompute: bool
    requires_new_branch: bool
    requires_new_experiment: bool
    pairing: dict[str, Any]
    random_policy: str
    budget: dict[str, Any]
    fallback_reason: str | None
    feasible: bool
    committed_position: dict[str, Any]
    invalidation: dict[str, Any] | None
    diagnostics: tuple[dict[str, Any], ...] = ()
    preview_only: bool = True
    preview_kind: str = "original_record"
    first_affected_control_target: dict[str, Any] | None = None
    response_history: dict[str, Any] | None = None
    feedback: dict[str, Any] | None = None
    operation: str = ""
    effective_from_slot: int | None = None
    recomputed_from_slot: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], _json_safe(
            {
                "version": self.version,
                "preview_only": True,
                "preview_kind": self.preview_kind,
                "experiment_id": self.experiment_id,
                "branch_id": self.branch_id,
                "branch": self.branch,
                "commit_id": self.commit_id,
                "commit_version": self.commit_version,
                "prepared_fingerprint": self.prepared_fingerprint,
                "engineering_fingerprint": self.engineering_fingerprint,
                "prepared_identity": self.prepared_identity,
                "setting": self.setting,
                "category": self.category,
                "operation": self.operation or self.category,
                "execution": self.execution,
                "change_summary": self.change_summary,
                "change_digest": self.change_digest,
                "first_affected_slot": self.first_affected_slot,
                "first_affected_event": self.first_affected_event,
                "first_affected_time_s": self.first_affected_time_s,
                "effective_from_slot": self.effective_from_slot,
                "model_effective_slot": self.model_effective_slot,
                "recomputed_from_slot": self.recomputed_from_slot,
                "slot_range": (
                    list(self.change_summary["slot_range"])
                    if isinstance(self.change_summary.get("slot_range"), (list, tuple))
                    and len(self.change_summary["slot_range"]) == 2
                    else (
                        list(self.output_range)
                        if self.output_range is not None
                        else None
                    )
                ),
                "history_start_slot": self.history_start_slot,
                "checkpoint_slot": self.checkpoint_slot,
                "checkpoint_commit_id": self.checkpoint_commit_id,
                "checkpoint_status": self.checkpoint_status,
                "checkpoint_pending_ideal_slots": list(self.checkpoint_pending_ideal_slots),
                "replay_prefix_range": list(self.replay_prefix_range)
                if self.replay_prefix_range is not None
                else None,
                "recompute_range": list(self.recompute_range)
                if self.recompute_range is not None
                else None,
                "output_range": list(self.output_range) if self.output_range is not None else None,
                "actual_compute_range": list(self.recompute_range)
                if self.recompute_range is not None
                else None,
                "display_range": list(self.change_summary["slot_range"])
                if isinstance(self.change_summary.get("slot_range"), (list, tuple))
                and len(self.change_summary["slot_range"]) == 2
                else (
                    list(self.output_range)
                    if self.output_range is not None
                    else None
                ),
                "selection_range": list(
                    self.change_summary.get("selection_range")
                    or self.change_summary["slot_range"]
                )
                if (
                    isinstance(
                        self.change_summary.get("selection_range")
                        or self.change_summary.get("slot_range"),
                        (list, tuple),
                    )
                    and len(
                        self.change_summary.get("selection_range")
                        or self.change_summary["slot_range"]
                    )
                    == 2
                )
                else (
                    list(self.output_range)
                    if self.output_range is not None
                    else None
                ),
                "affected_channels": list(self.affected_channels),
                "affected_controls": [dict(item) for item in self.affected_controls],
                "first_affected_control_target": (
                    dict(self.first_affected_control_target)
                    if self.first_affected_control_target is not None
                    else None
                ),
                "response_history": (
                    dict(self.response_history)
                    if self.response_history is not None
                    else None
                ),
                "feedback": dict(self.feedback) if self.feedback is not None else None,
                "requires_feedback_recompute": self.requires_feedback_recompute,
                "requires_new_branch": self.requires_new_branch,
                "requires_new_experiment": self.requires_new_experiment,
                "pairing": self.pairing,
                "random_policy": self.random_policy,
                "budget": self.budget,
                "fallback_reason": self.fallback_reason,
                "feasible": self.feasible,
                "committed_position": self.committed_position,
                "invalidation": self.invalidation,
                "diagnostics": [dict(item) for item in self.diagnostics],
            }
        ))


_KIND_FIELDS = ("kind", "type", "category", "change_kind")


def _operation_for_kind(kind: str, *, feedback: bool = False) -> str:
    if kind == "window":
        return "control_window" if feedback else "window"
    if kind == "readout":
        return "feedback_readout" if feedback else "readout"
    if kind == "policy":
        return "future_policy"
    return kind


def _normalize_delay_change(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve synonymous delay fields into canonical compute/driver fields.

    ``value``/``control_delay_s`` override the total delay (computation delay
    becomes 0 unless explicitly provided alongside a consistent breakdown);
    ``delay_s``/``driver_delay_s`` only change the driver stage.  Conflicting
    synonymous values are rejected instead of silently preferring one.
    """

    def _delay_value(key: str) -> float | None:
        value = raw.get(key)
        if value is None:
            return None
        number = _finite(value, key)
        if number < 0.0:
            raise RecomputeError("invalid_change", f"{key} 不能为负")
        return number

    comp = _delay_value("computation_delay_s")
    driver_a = _delay_value("driver_delay_s")
    driver_b = _delay_value("delay_s")
    total_a = _delay_value("value")
    total_b = _delay_value("control_delay_s")
    if (
        driver_a is not None
        and driver_b is not None
        and not math.isclose(driver_a, driver_b, rel_tol=1e-12, abs_tol=1e-18)
    ):
        raise RecomputeError(
            "conflicting_change_fields",
            "driver_delay_s 与 delay_s 数值冲突",
            details={
                "fields": {"driver_delay_s": driver_a, "delay_s": driver_b}
            },
        )
    if (
        total_a is not None
        and total_b is not None
        and not math.isclose(total_a, total_b, rel_tol=1e-12, abs_tol=1e-18)
    ):
        raise RecomputeError(
            "conflicting_change_fields",
            "value 与 control_delay_s 数值冲突",
            details={"fields": {"value": total_a, "control_delay_s": total_b}},
        )
    driver = driver_a if driver_a is not None else driver_b
    total = total_a if total_a is not None else total_b
    delay_keys = (
        "computation_delay_s",
        "driver_delay_s",
        "delay_s",
        "control_delay_s",
        "value",
    )
    if not any(key in raw and raw.get(key) is not None for key in delay_keys):
        return dict(raw)
    if total is not None:
        if comp is not None and driver is not None:
            if not math.isclose(
                total, comp + driver, rel_tol=1e-12, abs_tol=1e-18
            ):
                raise RecomputeError(
                    "conflicting_change_fields",
                    "总延迟与计算/驱动延迟之和不一致",
                    details={
                        "fields": {
                            "computation_delay_s": comp,
                            "driver_delay_s": driver,
                            "total_delay_s": total,
                        }
                    },
                )
        elif comp is not None:
            if total + 1e-18 < comp:
                raise RecomputeError(
                    "conflicting_change_fields",
                    "总延迟小于计算延迟",
                    details={
                        "fields": {
                            "computation_delay_s": comp,
                            "total_delay_s": total,
                        }
                    },
                )
            driver = max(0.0, total - comp)
        elif driver is not None:
            if total + 1e-18 < driver:
                raise RecomputeError(
                    "conflicting_change_fields",
                    "总延迟小于驱动延迟",
                    details={
                        "fields": {
                            "driver_delay_s": driver,
                            "total_delay_s": total,
                        }
                    },
                )
            comp = max(0.0, total - driver)
        else:
            comp = 0.0
            driver = total
    out = {
        key: value
        for key, value in raw.items()
        if key not in {"delay_s", "value", "control_delay_s"}
    }
    if comp is not None:
        out["computation_delay_s"] = float(comp)
    if driver is not None:
        out["driver_delay_s"] = float(driver)
    return out


def _normalize_change(change: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(change, Mapping):
        raise RecomputeError("invalid_change", "change 必须是对象")
    unknown = sorted(set(change) - _ALLOWED_CHANGE_KEYS)
    if unknown:
        raise RecomputeError(
            "unsupported_change_field",
            f"变更请求包含未知字段 {unknown[0]!r}",
            details={"fields": unknown},
        )
    supplied: dict[str, str] = {}
    raw_kinds: dict[str, str] = {}
    for field in _KIND_FIELDS:
        if field not in change or change.get(field) is None:
            continue
        value = change.get(field)
        if not isinstance(value, str) or value.lower() not in _KIND_ALIASES:
            raise RecomputeError(
                "unsupported_change_kind",
                f"不支持的重算变更类型 {value!r}",
                details={"kind": value, "field": field},
            )
        supplied[field] = _KIND_ALIASES[value.lower()]
        raw_kinds[field] = value.lower()
    if not supplied:
        raise RecomputeError(
            "unsupported_change_kind",
            "重算变更缺少 kind/type/category",
            details={"kind": None},
        )
    categories = sorted(set(supplied.values()))
    if len(categories) != 1:
        raise RecomputeError(
            "conflicting_change_kind",
            f"变更请求的类别字段互相冲突: {supplied}",
            details={"fields": supplied, "categories": categories},
        )
    kind = categories[0]
    if kind == "window":
        operation_classes = set()
        for raw_value in raw_kinds.values():
            if raw_value in {"feedback_window", "control_window"}:
                operation_classes.add("closed_loop")
            elif raw_value in {"offline_window", "rewindow"}:
                operation_classes.add("offline")
        if len(operation_classes) > 1:
            raise RecomputeError(
                "conflicting_change_kind",
                "变更请求同时声明了离线窗口与闭环窗口操作",
                details={
                    "fields": supplied,
                    "operations": sorted(operation_classes),
                },
            )
    # Canonical change payload: alias fields never overwrite the canonical
    # kind downstream (no raw alias carried into execution/export).
    raw = {
        key: value
        for key, value in change.items()
        if key not in _KIND_FIELDS
    }
    raw["kind"] = kind
    raw["operation"] = _operation_for_kind(kind)
    if kind == "control_delay":
        raw = _normalize_delay_change(raw)
        raw["kind"] = kind
        raw["operation"] = _operation_for_kind(kind)
    return kind, raw


def _build_clock_patch(base: SampleClock, patch: Mapping[str, Any]) -> SampleClock:
    unknown = sorted(set(patch) - _CLOCK_PATCH_KEYS)
    if unknown:
        raise RecomputeError(
            "unsupported_readout_change",
            f"时钟变更包含未知字段 {unknown[0]!r}",
            details={"fields": unknown},
        )
    fields: dict[str, Any] = {
        "name": base.name,
        "period_s": base.period_s,
        "origin_s": base.origin_s,
        "drift": base.drift,
        "jitter": dict(base.jitter),
        "missing": tuple(base.missing),
        "allow_reversal": getattr(base, "allow_reversal", False),
        "source": base.source,
        "version": base.version,
    }
    if "sample_rate_hz" in patch:
        rate = _finite(patch["sample_rate_hz"], "clock.sample_rate_hz", positive=True)
        fields["period_s"] = 1.0 / rate
    if "period_s" in patch:
        fields["period_s"] = _finite(patch["period_s"], "clock.period_s", positive=True)
    if "origin_s" in patch:
        fields["origin_s"] = _finite(patch["origin_s"], "clock.origin_s")
    if "drift" in patch:
        fields["drift"] = _finite(patch["drift"], "clock.drift")
    if "name" in patch:
        if not isinstance(patch["name"], str) or not patch["name"]:
            raise RecomputeError("invalid_change", "clock.name 必须是非空字符串")
        fields["name"] = patch["name"]
    if "jitter" in patch:
        jitter = patch["jitter"]
        if not isinstance(jitter, Mapping):
            raise RecomputeError("invalid_change", "clock.jitter 必须是对象")
        parsed: dict[int, float] = {}
        for key, value in jitter.items():
            if isinstance(key, bool):
                raise RecomputeError("invalid_change", "clock.jitter 索引必须是非负整数")
            try:
                index = int(key)
            except (TypeError, ValueError) as exc:
                raise RecomputeError("invalid_change", "clock.jitter 索引必须是非负整数") from exc
            if index < 0:
                raise RecomputeError("invalid_change", "clock.jitter 索引必须是非负整数")
            parsed[index] = _finite(value, f"clock.jitter[{index}]")
        fields["jitter"] = parsed
    if "missing" in patch:
        missing = patch["missing"]
        if isinstance(missing, (str, bytes)) or not isinstance(missing, (list, tuple)):
            raise RecomputeError("invalid_change", "clock.missing 必须是整数数组")
        fields["missing"] = tuple(_int(item, "clock.missing", minimum=0) for item in missing)
    if "allow_reversal" in patch:
        if not isinstance(patch["allow_reversal"], bool):
            raise RecomputeError("invalid_change", "clock.allow_reversal 必须是布尔值")
        fields["allow_reversal"] = patch["allow_reversal"]
    if "source" in patch:
        if not isinstance(patch["source"], str) or not patch["source"]:
            raise RecomputeError("invalid_change", "clock.source 必须是非空字符串")
        fields["source"] = patch["source"]
    if "version" in patch:
        if not isinstance(patch["version"], str) or not patch["version"]:
            raise RecomputeError("invalid_change", "clock.version 必须是非空字符串")
        fields["version"] = patch["version"]
    try:
        return SampleClock(
            name=fields["name"],
            period_s=fields["period_s"],
            origin_s=fields["origin_s"],
            drift=fields["drift"],
            jitter=fields["jitter"],
            missing=fields["missing"],
            allow_reversal=fields["allow_reversal"],
            source=fields["source"],
            version=fields["version"],
        )
    except TdmError as exc:
        raise RecomputeError(
            "invalid_change", f"时钟参数无效：{exc}", details={"field": "clock"}
        ) from exc


def build_readout_overrides(
    run: PreparedEngineeringRun,
    channel_id: str,
    patch: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Translate a JSON readout patch into ``engineering_local`` overrides.

    Returns ``(channel_overrides, summary)``.  Validation mirrors the local
    refinement helpers so preview and execution accept the same set.
    """
    if channel_id not in run.channels:
        raise RecomputeError(
            "unknown_channel",
            f"实验中没有接收链 {channel_id!r}",
            details={"channel": channel_id, "channels": sorted(run.channels)},
        )
    if not isinstance(patch, Mapping) or not patch:
        raise RecomputeError("invalid_change", "readout 变更需要非空 patch 对象")
    unknown = sorted(set(patch) - _READOUT_PATCH_KEYS)
    if unknown:
        raise RecomputeError(
            "unsupported_readout_change",
            f"接收链变更含不支持字段 {unknown[0]!r}",
            details={"fields": unknown, "channel": channel_id},
        )
    channel: EngineeringChannel = run.channels[channel_id]
    override: dict[str, Any] = {}
    summary: dict[str, Any] = {"channel": channel_id, "fields": sorted(patch)}
    if "clock" in patch:
        if not isinstance(patch["clock"], Mapping):
            raise RecomputeError("invalid_change", "clock 变更必须是对象")
        override["clock"] = _build_clock_patch(channel.clock, patch["clock"])
        summary["clock"] = {
            "old_period_s": float(channel.clock.period_s),
            "new_period_s": float(override["clock"].period_s),
            "old_origin_s": float(channel.clock.origin_s),
            "new_origin_s": float(override["clock"].origin_s),
            "old_drift": float(channel.clock.drift),
            "new_drift": float(override["clock"].drift),
        }
    if "bandwidth_hz" in patch:
        bandwidth = _finite(patch["bandwidth_hz"], "bandwidth_hz", positive=True)
        clock = override.get("clock", channel.clock)
        try:
            plan = ResponsePlan(
                kind="single_pole",
                dt=float(clock.actual_period_s),
                fc_hz=bandwidth,
                dc_gain=1.0,
                unit=channel.unit,
            )
        except ResponseError as exc:
            raise RecomputeError(
                "invalid_change", f"响应模型无效：{exc}", details={"field": "bandwidth_hz"}
            ) from exc
        override["response_plan"] = plan
        summary["bandwidth_hz"] = {
            "old": None
            if channel.response_plan is None
            else float(cast(Any, channel.response_plan.fc_hz)),
            "new": bandwidth,
        }
    if "response_plan" in patch:
        plan_raw = patch["response_plan"]
        if not isinstance(plan_raw, ResponsePlan):
            raise RecomputeError(
                "unsupported_readout_change",
                "response_plan 仅接受内部 ResponsePlan 对象",
            )
        override["response_plan"] = plan_raw
        summary["response_plan"] = {
            "kind": plan_raw.kind,
            "fc_hz": plan_raw.fc_hz,
            "dt": plan_raw.dt,
        }
    if "adc" in patch:
        adc_raw = patch["adc"]
        if "quantized" in patch and not isinstance(patch["quantized"], bool):
            raise RecomputeError("invalid_quantized_override", "quantized 必须是布尔值")
        if adc_raw is not None and patch.get("quantized") is False:
            raise RecomputeError(
                "invalid_quantized_override", "同时提供 adc 与 quantized=false 语义冲突"
            )
        if adc_raw is None and patch.get("quantized") is True:
            raise RecomputeError(
                "invalid_quantized_override", "adc=null 与 quantized=true 语义冲突"
            )
        if adc_raw is None:
            override["adc"] = None
            override["quantized"] = False
            summary["adc"] = None
        elif isinstance(adc_raw, AdcSpec):
            canonical = {
                "bits": int(adc_raw.bits),
                "vmin": float(adc_raw.vmin),
                "vmax": float(adc_raw.vmax),
                "encoding": adc_raw.encoding,
                "thresholds": [float(v) for v in adc_raw.thresholds],
                "saturation": bool(adc_raw.saturation),
                "delivery_latency_s": float(adc_raw.delivery_latency_s),
                "source": adc_raw.source,
            }
            override["adc"] = canonical
            override["quantized"] = True
            summary["adc"] = canonical
        elif isinstance(adc_raw, Mapping):
            try:
                canonical = parse_receiver_adc(adc_raw, location="readout_patch")
            except EngineeringError as exc:
                raise RecomputeError(
                    "invalid_adc_override",
                    f"ADC 变更无效：{exc}",
                    details={"field": "adc", "engine_code": exc.code},
                ) from exc
            override["adc"] = canonical
            override["quantized"] = True
            summary["adc"] = canonical
        else:
            raise RecomputeError("invalid_adc_override", "adc 必须是对象、AdcSpec 或 null")
    if "quantized" in patch:
        if not isinstance(patch["quantized"], bool):
            raise RecomputeError("invalid_quantized_override", "quantized 必须是布尔值")
        if "adc" in patch and patch["adc"] is not None and not patch["quantized"]:
            raise RecomputeError(
                "invalid_quantized_override", "同时提供 adc 与 quantized=false 语义冲突"
            )
        if "adc" not in patch:
            override["quantized"] = patch["quantized"]
        summary["quantized"] = patch["quantized"]
    requested_quantized = (
        bool(patch["quantized"])
        if "quantized" in patch
        else (
            True
            if "adc" in patch and patch["adc"] is not None
            else bool(channel.quantized)
        )
    )
    effective_adc = patch.get("adc", channel.adc)
    if requested_quantized and effective_adc is None:
        raise RecomputeError(
            "invalid_quantized_override",
            "quantized=true 需要有效的 ADC 配置",
            details={"channel": channel_id, "field": "quantized"},
        )
    if "reset_history" in patch:
        if not isinstance(patch["reset_history"], bool):
            raise RecomputeError("invalid_change", "reset_history 必须是布尔值")
        summary["reset_history"] = patch["reset_history"]
        if patch["reset_history"]:
            override["reset_history"] = True
    return {channel_id: override}, summary


_FILTER_TAIL_REL_TOL = 1e-12


def _effective_filter_tail_samples(plan: Any) -> int | None:
    """Samples of causal history needed for a filter state discrepancy to decay.

    FIR filters have exact finite support.  A single-pole IIR never forgets
    exactly, so require ``|pole| ** n <= _FILTER_TAIL_REL_TOL``; ``None`` means
    the decay cannot be bounded within a reasonable prefix and callers must
    fall back to slot 0.
    """
    if plan is None:
        return 0
    kind = str(plan.kind)
    if kind == "identity":
        return 0
    if kind == "fir":
        return max(0, int(getattr(plan, "tail_samples", 0) or 0))
    if kind == "single_pole":
        pole = float(plan.pole)
        if not math.isfinite(pole) or pole <= 0.0:
            return 0
        if pole >= 1.0:
            return None
        if pole <= _FILTER_TAIL_REL_TOL:
            return 1
        return int(
            math.ceil(math.log(_FILTER_TAIL_REL_TOL) / math.log(pole))
        )
    return None


def _select_checkpoint(
    store: ExperimentStore,
    source: AnalysisSource,
    *,
    max_completed_slots: int,
    setting: str,
    allow_partial_pending_slots: set[int] | None = None,
) -> dict[str, Any]:
    """Pick the latest valid checkpoint commit whose cursor precedes the target."""
    lineage = store.resolve_lineage(
        source.experiment_id, source.branch_id, commit_id=source.commit_id
    )["lineage"]
    diagnostics: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    for item in lineage:
        summary = item.get("session_summary") or {}
        completed = int(summary.get("completed_slots", 0) or 0)
        if summary.get("setting") not in (None, setting):
            continue
        if completed > max_completed_slots:
            continue
        candidates.append({**item, "completed_slots": completed})
    candidates.sort(key=lambda c: (c["completed_slots"], c["order_index"]), reverse=True)
    for cand in candidates:
        commit_id = str(cand["commit_id"])
        try:
            session = store.load_committed(source.branch_id, commit_id)
        except StoreError as exc:
            diagnostics.append(
                {
                    "code": "checkpoint_unusable",
                    "commit_id": commit_id,
                    "reason": exc.code,
                }
            )
            continue
        if session.setting_name != setting:
            continue
        eng_state = getattr(session, "engineering_state", None)
        pending_ideal = getattr(eng_state, "pending_ideal", None) or {}
        pending_slots = sorted({int(key[0]) for key in pending_ideal if isinstance(key, tuple)})
        slot_open = bool(session.run_state.slot_open)
        if pending_slots or slot_open:
            # An open slot may be mid-measurement; only accept it when the
            # pending samples belong to the boundary slot and are explicitly
            # verifiable; otherwise fall back to an earlier complete boundary.
            boundary = int(session.completed_slots)
            ok = bool(pending_slots) and set(pending_slots) == {boundary}
            if slot_open and not ok:
                diagnostics.append(
                    {
                        "code": "checkpoint_partial_slot_skipped",
                        "commit_id": commit_id,
                        "completed_slots": boundary,
                    }
                )
                continue
            if not ok:
                diagnostics.append(
                    {
                        "code": "checkpoint_pending_slot_unverified",
                        "commit_id": commit_id,
                        "pending_slots": pending_slots,
                    }
                )
                continue
            if allow_partial_pending_slots is not None and not set(pending_slots).issubset(
                allow_partial_pending_slots
            ):
                diagnostics.append(
                    {
                        "code": "checkpoint_pending_slot_skipped",
                        "commit_id": commit_id,
                        "pending_slots": pending_slots,
                    }
                )
                continue
        return {
            "commit_id": commit_id,
            "completed_slots": int(session.completed_slots),
            "version": int(cand["version"]),
            "pending_ideal_slots": tuple(pending_slots),
            "slot_open": slot_open,
            "diagnostics": diagnostics,
        }
    return {
        "commit_id": None,
        "completed_slots": None,
        "version": None,
        "pending_ideal_slots": (),
        "slot_open": False,
        "diagnostics": diagnostics,
    }


def _budget_estimate(
    run: PreparedEngineeringRun,
    setting_index: int,
    *,
    recompute_slots: int,
    output_slots: int,
    checkpoint_used: bool,
) -> dict[str, Any]:
    setting = run.prepared.setting_runs[setting_index]
    estimate = dict(setting.estimate)
    retain = bool(run.spec.storage.get("retain_waveforms", False))
    max_points = max((ch.points_per_slot for ch in run.channels.values()), default=1)
    tail = max(
        (ch.response_plan.tail_samples for ch in run.channels.values() if ch.response_plan),
        default=0,
    )
    delay_samples = max(
        (ch.response_plan.delay_samples for ch in run.channels.values() if ch.response_plan),
        default=0,
    )
    base_state = (
        int(estimate.get("state_bytes", 0))
        + int(estimate.get("state_copy_bytes", 0))
        + int(estimate.get("local_workspace_bytes", 0))
        + int(estimate.get("dense_workspace_bytes", 0))
    )
    working = estimate_engineering_components(
        slots=max(1, recompute_slots),
        channels=len(run.channels),
        points_per_slot=max_points,
        retain_waveforms=retain,
        filter_tail_samples=tail,
        filter_delay_samples=delay_samples,
        chunk_slots=max(1, int(run.chunk_slots)),
        mode_bytes=base_state if recompute_slots > 0 else 0,
        cross_moment_bytes=0,
        container_bytes=0,
    )
    checkpoint_bytes = base_state if checkpoint_used else 0
    result_rows = output_slots * len(run.channels) * 2
    output_bytes = result_rows * 160
    total = int(working["total_bytes"]) + checkpoint_bytes + output_bytes
    budget_bytes = int(run.prepared.settings.get("budget_bytes", 0) or 0)
    return {
        "recompute_slots": int(recompute_slots),
        "output_slots": int(output_slots),
        "checkpoint_bytes": checkpoint_bytes,
        "working_bytes": int(working["total_bytes"]),
        "working_components": working,
        "output_rows": result_rows,
        "output_bytes": output_bytes,
        "total_bytes": total,
        "budget_bytes": budget_bytes,
        "within_budget": budget_bytes <= 0 or total <= budget_bytes,
    }


def _session_budget(
    session: Any, *, recompute_slots: int, output_slots: int, checkpoint_used: bool
) -> dict[str, Any]:
    """Conservative budget estimate for non-engineering (native P4) sessions."""
    estimate = dict(session.setting.estimate)
    base_state = (
        int(estimate.get("state_bytes", 0))
        + int(estimate.get("state_copy_bytes", 0))
        + int(estimate.get("local_workspace_bytes", 0))
        + int(estimate.get("dense_workspace_bytes", 0))
    )
    checkpoint_bytes = base_state if checkpoint_used else 0
    working = base_state * max(1, int(recompute_slots)) if recompute_slots > 0 else 0
    output_rows = int(output_slots) * 2
    output_bytes = output_rows * 140
    total = checkpoint_bytes + working + output_bytes
    budget_bytes = int(session.prepared_effective.settings.get("budget_bytes", 0) or 0)
    return {
        "recompute_slots": int(recompute_slots),
        "output_slots": int(output_slots),
        "checkpoint_bytes": checkpoint_bytes,
        "working_bytes": working,
        "output_rows": output_rows,
        "output_bytes": output_bytes,
        "total_bytes": total,
        "budget_bytes": budget_bytes,
        "within_budget": budget_bytes <= 0 or total <= budget_bytes,
        "estimate_kind": "stream_estimate",
    }


def _committed_position(session: Any, run: PreparedEngineeringRun) -> dict[str, Any]:
    eng_state = getattr(session, "engineering_state", None)
    pending_delivery = 0
    pending_controls = 0
    pending_ideal: list[list[Any]] = []
    engineering_slot = None
    if eng_state is not None:
        pending_delivery = sum(
            len(getattr(progress, "pending", ()) or ()) for progress in eng_state.progress.values()
        )
        state = eng_state.state
        pending_controls = len(getattr(state, "pending_controls", ()) or ())
        pending_delivery = max(pending_delivery, len(getattr(state, "pending_delivery", ()) or ()))
        engineering_slot = int(state.slot)
        pending_ideal = sorted(
            [list(key) for key in (getattr(eng_state, "pending_ideal", {}) or {})]
        )
    completed = int(session.completed_slots)
    return {
        "completed_slots": completed,
        "slot": int(session.run_state.slot),
        "event_index": int(session.run_state.event_index),
        "slot_open": bool(session.run_state.slot_open),
        "phase": session.phase,
        "settled": bool(session.settled),
        "setting": session.setting_name,
        "next_unexecuted_slot": completed if not session.settled else None,
        "engineering_slot": engineering_slot,
        "pending_delivery": pending_delivery,
        "pending_controls": pending_controls,
        "pending_ideal": pending_ideal,
        "has_next_setting": session.setting_index + 1 < len(run.prepared.setting_runs),
    }


def _setting_position(
    store: ExperimentStore,
    source: AnalysisSource,
    session: Any,
    run: PreparedEngineeringRun | None,
) -> dict[str, Any]:
    """Return committed position scoped to ``source.setting``.

    The head session's cursor belongs to its current setting.  When the
    requested setting is an earlier one in a multi-setting branch, derive its
    committed slots from the branch lineage summaries instead of reusing the
    later setting's cursor.
    """

    names = (
        [item.name for item in run.prepared.setting_runs]
        if run is not None
        else [item.name for item in session.prepared_effective.setting_runs]
    )
    has_next = source.setting in names and names.index(source.setting) + 1 < len(names)
    if session.setting_name == source.setting:
        if run is not None:
            position = _committed_position(session, run)
        else:
            position = {
                "completed_slots": int(session.completed_slots),
                "slot": int(session.run_state.slot),
                "event_index": int(session.run_state.event_index),
                "slot_open": bool(session.run_state.slot_open),
                "phase": session.phase,
                "settled": bool(session.settled),
                "setting": session.setting_name,
                "next_unexecuted_slot": int(session.completed_slots)
                if not session.settled
                else None,
            }
        position["has_next_setting"] = has_next
        return position
    snapshot = store.resolve_lineage(
        source.experiment_id, source.branch_id, commit_id=source.commit_id
    )
    matching = [
        item
        for item in snapshot["lineage"]
        if (item.get("session_summary") or {}).get("setting") == source.setting
    ]
    setting_runs = (
        run.prepared.setting_runs
        if run is not None
        else session.prepared_effective.setting_runs
    )
    total = (
        int(setting_runs[names.index(source.setting)].total_slots)
        if source.setting in names
        else 0
    )
    if not matching:
        return {
            "completed_slots": 0,
            "slot": 0,
            "event_index": 0,
            "slot_open": False,
            "phase": "not_started",
            "settled": False,
            "setting": source.setting,
            "next_unexecuted_slot": 0,
            "has_next_setting": has_next,
        }
    last = matching[-1]
    summary = last.get("session_summary") or {}
    completed = max(
        int((item.get("session_summary") or {}).get("completed_slots", 0) or 0)
        for item in matching
    )
    settled = bool(summary.get("settled")) or (total > 0 and completed >= total)
    return {
        "completed_slots": completed,
        "slot": int(summary.get("slot", max(0, completed - 1)) or 0),
        "event_index": int(summary.get("event_index", 0) or 0),
        "slot_open": bool(summary.get("slot_open", False)),
        "phase": str(summary.get("phase", "settled" if settled else "acquisition")),
        "settled": settled,
        "setting": source.setting,
        "next_unexecuted_slot": None if settled else completed,
        "has_next_setting": has_next,
        "setting_commit_id": last.get("commit_id"),
    }


def _non_engineering_source(
    store: ExperimentStore,
    experiment_id: str,
    branch: str,
    request: Mapping[str, Any],
) -> AnalysisSource:
    """Minimal source for native P4 experiments without engineering chains."""
    commit_ref = request.get("commit_id")
    if commit_ref is not None and (not isinstance(commit_ref, str) or not commit_ref):
        raise RecomputeError("invalid_request", "commit_id 必须是非空字符串")
    snapshot = store.resolve_lineage(experiment_id, branch, commit_id=commit_ref or None)
    session = store.load_committed(snapshot["branch_id"], snapshot["commit_id"])
    slot_start = request.get("slot_start", 0)
    slot_start = _int(slot_start, "slot_start")
    completed = int(session.completed_slots)
    raw_stop = request.get("slot_stop", completed if completed > slot_start else slot_start + 1)
    slot_stop = _int(raw_stop, "slot_stop")
    if slot_stop <= slot_start:
        raise RecomputeError("invalid_range", "slot_stop 必须大于 slot_start")
    setting_req = request.get("setting")
    setting = (
        str(setting_req) if setting_req is not None and str(setting_req) else session.setting_name
    )
    names = [item.name for item in session.prepared_effective.setting_runs]
    if setting not in names:
        raise RecomputeError(
            "unknown_setting",
            f"实验中没有设置 {setting!r}",
            details={"setting": setting, "settings": names},
        )
    setting_index = names.index(setting)
    config = session.prepared_effective.setting_runs[setting_index].config
    period = float(getattr(session.prepared_effective.design, "clock_period_s", 40e-9) or 40e-9)
    return AnalysisSource(
        experiment_id=experiment_id,
        branch_id=snapshot["branch_id"],
        branch=snapshot["branch"],
        commit_id=snapshot["commit_id"],
        commit_version=int(snapshot["version"]),
        setting=setting,
        repeat=int(getattr(config, "repeat", 0)),
        detector=str(request.get("detector", "")),
        slot_start=slot_start,
        slot_stop=slot_stop,
        slot_period_s=period,
        clock={},
        calibration_version="",
        unit="",
        config_fingerprint="",
        engineering_identity="",
        prepared_fingerprint=str(session.prepared.fingerprint),
        lineage_commit_ids=tuple(item["commit_id"] for item in snapshot["lineage"]),
        blocks=(),
        coverage={},
        missing=(),
        truncated=False,
        pages_fetched=0,
        requested=dict(_json_safe(dict(request))),
        warnings=(),
    )


def _signal_feedback_bindings(run: PreparedEngineeringRun | None) -> list[dict[str, Any]]:
    if run is None:
        return []
    signal_plan = getattr(run, "signal_plan", None)
    if signal_plan is None:
        return []
    out: list[dict[str, Any]] = []
    for item in getattr(signal_plan, "window_control_bindings", ()) or ():
        if isinstance(item, Mapping):
            out.append(copy.deepcopy(dict(item)))
    return out


def _windows_from_change(raw: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    raw_windows = raw.get("windows")
    if raw_windows is not None:
        if isinstance(raw_windows, (str, bytes)) or not isinstance(
            raw_windows, (list, tuple)
        ):
            raise RecomputeError("invalid_change", "windows 必须是窗口对象数组")
        out: list[dict[str, Any]] = []
        for index, item in enumerate(raw_windows):
            if not isinstance(item, Mapping):
                raise RecomputeError("invalid_window", f"windows[{index}] 必须是对象")
            if not isinstance(item.get("name"), str) or not item.get("name"):
                raise RecomputeError("invalid_window", f"windows[{index}] 缺少 name")
            out.append(copy.deepcopy(dict(item)))
        return out
    raw_window = raw.get("window")
    if isinstance(raw_window, Mapping):
        if not isinstance(raw_window.get("name"), str) or not raw_window.get("name"):
            raise RecomputeError("invalid_window", "window 缺少 name")
        return [copy.deepcopy(dict(raw_window))]
    if "window_name" in raw and ("start_s" in raw or "stop_s" in raw):
        return [
            {
                "name": str(raw["window_name"]),
                "start_s": raw.get("start_s", 0.0),
                "stop_s": raw.get("stop_s"),
                "integration": raw.get("integration", "rectangular"),
            }
        ]
    return None


def _windows_channel_period(
    run: PreparedEngineeringRun | None,
    channel_id: str | None,
    fallback_period: float,
) -> float:
    if run is not None and channel_id:
        channel = run.channels.get(channel_id)
        if channel is not None:
            period = float(channel.run_plan.slot_period_s)
            if period > 0.0:
                return period
    return float(fallback_period)


def _validate_window_ranges(
    windows: Sequence[Mapping[str, Any]],
    *,
    period_s: float,
    channel_id: str | None = None,
) -> None:
    for index, item in enumerate(windows):
        start_s = float(item.get("start_s", 0.0))
        stop_s = float(item.get("stop_s", period_s))
        if start_s < 0.0 or stop_s > period_s + 1e-18:
            raise RecomputeError(
                "invalid_window",
                f"window[{index}] 必须落在目标通道槽周期 [0, {period_s:g}] 内",
                details={
                    "window": index,
                    "name": item.get("name"),
                    "start_s": start_s,
                    "stop_s": stop_s,
                    "period_s": float(period_s),
                    "channel": channel_id,
                    "reason": "window_out_of_slot",
                },
            )


def _normalize_validated_windows(
    windows: Any,
    period_s: float,
    *,
    channel_id: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize windows with the same rules as analysis and enforce slot bounds."""

    try:
        normalized = normalize_windows(windows, period_s)
    except AnalysisError as exc:
        raise RecomputeError(exc.code, exc.message, details=exc.details) from exc
    _validate_window_ranges(
        normalized, period_s=period_s, channel_id=channel_id
    )
    return normalized


def _normalize_report_windows(
    run: PreparedEngineeringRun,
    channel_id: str,
    *,
    period_s: float,
    fallback_windows: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Normalize per-integrator window templates preserving source identity.

    Same-named windows from different integrators on one channel stay
    distinct: deduplication and normalization both run per source device, so
    the report never collapses them into one name or guesses by list order.
    Legacy channels without compiled window sources keep the global fallback.
    """

    source_groups = _signal_window_sources_for_channel(run, channel_id)
    groups: list[tuple[str | None, Sequence[Any]]]
    if source_groups is not None:
        groups = list(source_groups)
    else:
        groups = [(None, list(fallback_windows or ()))]
    normalized: list[dict[str, Any]] = []
    for source_device, templates in groups:
        deduped: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for item in templates:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name", ""))
            if name and name in seen_names:
                continue
            if name:
                seen_names.add(name)
            deduped.append(copy.deepcopy(dict(item)))
        if not deduped:
            continue
        for item in normalize_windows(deduped, period_s):
            if source_device is not None:
                item["window_source_device"] = str(source_device)
            normalized.append(item)
    return normalized


def _bounded_preview_target_slot(
    source_slot: int,
    earliest_s: float,
    period_s: float,
) -> int:
    """O(1) whole-slot target matching the historical 1e-18 boundary loop."""

    base = int(source_slot) + 1
    threshold = earliest_s - 1e-18
    ratio = threshold / period_s
    details = {
        "source_slot": int(source_slot),
        "period_s": float(period_s),
        "earliest_effective_s": float(earliest_s),
        "max_target_slot": MAX_TARGET_SLOT,
    }
    if not math.isfinite(ratio):
        raise RecomputeError(
            "target_slot_too_large",
            "控制目标槽超出允许上限",
            details=details,
        )
    candidate = max(base, int(math.ceil(ratio)))
    if candidate > MAX_TARGET_SLOT + 2:
        raise RecomputeError(
            "target_slot_too_large",
            f"控制目标槽 {candidate} 超过允许上限 {MAX_TARGET_SLOT}",
            details={**details, "target_slot": int(candidate)},
        )
    while candidate > base and (candidate - 1) * period_s >= threshold:
        candidate -= 1
    while candidate * period_s < threshold:
        candidate += 1
    if candidate > MAX_TARGET_SLOT:
        raise RecomputeError(
            "target_slot_too_large",
            f"控制目标槽 {candidate} 超过允许上限 {MAX_TARGET_SLOT}",
            details={**details, "target_slot": int(candidate)},
        )
    return candidate


def _preview_control_target(
    run: PreparedEngineeringRun,
    binding: Mapping[str, Any],
    *,
    source_slot: int,
    period_s: float,
    window: Mapping[str, Any] | None = None,
    control_delay_s: float | None = None,
) -> dict[str, Any]:
    channel_id = str(binding.get("channel", ""))
    channel = run.channels.get(channel_id)
    if channel is None:
        raise RecomputeError(
            "unknown_channel",
            f"控制绑定引用了未知接收链 {channel_id!r}",
            details={"channel": channel_id},
        )
    delivery_total = float(channel.run_plan.delivery_latency_s)
    stop_s = None
    if window is not None:
        stop_s = float(window.get("stop_s", period_s))
    else:
        window_name = str(binding.get("window_name", ""))
        source_device = str(binding.get("window_source_device", "") or "")
        sources = list(getattr(getattr(run, "signal_plan", None), "window_sources", ()) or ())
        if source_device:
            for src in sources:
                if str(src.get("device")) != source_device:
                    continue
                for item in src.get("windows", ()) or ():
                    if isinstance(item, Mapping) and str(item.get("name")) == window_name:
                        stop_s = float(item.get("stop_s", period_s))
                        break
                if stop_s is not None:
                    break
        if stop_s is None:
            for item in run.spec.windows or ():
                if isinstance(item, Mapping) and str(item.get("name")) == window_name:
                    stop_s = float(item.get("stop_s", period_s))
                    break
    if stop_s is None:
        stop_s = period_s
    measured_s = max((int(source_slot) + 1) * period_s, int(source_slot) * period_s + stop_s)
    available_s = measured_s + delivery_total
    if control_delay_s is None:
        control_delay_s = float(
            binding.get(
                "control_delay_s",
                float(binding.get("computation_delay_s", 0.0) or 0.0)
                + float(binding.get("driver_delay_s", 0.0) or 0.0),
            )
        )
    control_delay_s = float(control_delay_s)
    earliest_s = available_s + control_delay_s
    target_slot = _bounded_preview_target_slot(
        source_slot, earliest_s, period_s
    )
    target_instance = str(binding.get("physical_leaf", binding.get("target_instance", "")))
    target_param = str(binding.get("param", binding.get("target_param", "theta")))
    return {
        "binding_id": str(binding.get("binding_id", "")),
        "channel": channel_id,
        "window_name": str(binding.get("window_name", "")),
        "source_slot": int(source_slot),
        "target_slot": int(target_slot),
        "target_instance": target_instance,
        "target_param": target_param,
        "target": f"{target_instance}.{target_param}",
        "physical_leaf": target_instance,
        "controller_gain": float(
            binding.get("controller_gain", binding.get("gain", 1.0))
        ),
        "controller_offset": float(
            binding.get("controller_offset", binding.get("offset", 0.0))
        ),
        "computation_delay_s": float(binding.get("computation_delay_s", 0.0) or 0.0),
        "driver_delay_s": float(binding.get("driver_delay_s", 0.0) or 0.0),
        "control_delay_s": control_delay_s,
        "measured_s": float(measured_s),
        "available_s": float(available_s),
        "earliest_effective_s": float(earliest_s),
    }


def _feedback_preview_fields(
    store: ExperimentStore,
    run: PreparedEngineeringRun,
    source: AnalysisSource,
    raw: Mapping[str, Any],
    change_kind: str,
    *,
    setting_index: int,
    total_slots: int,
    period: float,
    position: Mapping[str, Any],
) -> dict[str, Any]:
    bindings = _signal_feedback_bindings(run)
    if not bindings:
        raise RecomputeError(
            "feedback_unavailable",
            "该工程实验没有可执行的信号图窗口控制绑定，不能做闭环重新仿真",
        )
    if bool(getattr(run, "requires_review", False)):
        raise RecomputeError(
            "requires_review",
            "接收链标定处于复核要求状态，不能执行闭环控制重算",
        )
    selection_start = int(source.slot_start)
    selection_stop = int(source.slot_stop)
    if selection_stop > int(total_slots):
        raise RecomputeError(
            "invalid_range",
            f"选区终点 {selection_stop} 超过设置总槽数 {total_slots}",
        )
    changed_channels: list[str] = []
    selected_bindings: list[dict[str, Any]] = list(bindings)
    windows_new: list[dict[str, Any]] | None = None
    normalized_new_windows: list[dict[str, Any]] | None = None
    patch_summary: dict[str, Any] = {}
    response_model_changed = False
    grid_changed = False
    reset_history = False
    lookback_slots = 0
    required_tail_samples: int | None = 0
    filter_delay_samples = 0
    history_start = selection_start
    control_delay_override: float | None = None
    control_delay_info: dict[str, Any] | None = None
    binding_override: dict[str, Any] | None = None
    old_delay_binding: dict[str, Any] | None = None
    if change_kind == "readout":
        channel_id = raw.get("channel")
        if not isinstance(channel_id, str) or not channel_id:
            raise RecomputeError("invalid_change", "readout 变更需要 channel")
        patch = raw.get("patch")
        if not isinstance(patch, Mapping) or not patch:
            raise RecomputeError("invalid_change", "readout 变更需要非空 patch 对象")
        selected_bindings = [b for b in bindings if str(b.get("channel")) == channel_id]
        if not selected_bindings:
            raise RecomputeError(
                "unsupported_feedback_combination",
                f"接收链 {channel_id!r} 没有声明到控制的窗口绑定，不需要闭环重算",
            )
        changed_channels = [channel_id]
        overrides, patch_summary = build_readout_overrides(run, channel_id, patch)
        reset_flag = bool(patch_summary.get("reset_history", False))
        reset_channels_raw = raw.get("reset_channels")
        reset_explicit = False
        if reset_channels_raw is True or (
            isinstance(reset_channels_raw, (list, tuple)) and channel_id in reset_channels_raw
        ):
            reset_explicit = True
        reset_history = reset_flag or reset_explicit
        channel = run.channels[channel_id]
        output_end = min(int(total_slots), max(selection_start + 1, selection_stop))
        try:
            local_run, _override_meta = _apply_channel_overrides(
                run,
                overrides,
                start_slot=selection_start,
                stop_slot=output_end,
            )
        except LocalRefinementError as exc:
            raise RecomputeError(exc.code, f"接收链变更无效：{exc}", details=exc.details) from exc
        new_channel = local_run.channels[channel_id]
        unchanged = (
            new_channel.response_model.get("content_hash")
            == channel.response_model.get("content_hash")
            and _json_safe(new_channel.adc) == _json_safe(channel.adc)
            and bool(new_channel.quantized) == bool(channel.quantized)
            and float(new_channel.clock.period_s) == float(channel.clock.period_s)
            and float(new_channel.clock.origin_s) == float(channel.clock.origin_s)
            and float(new_channel.clock.drift) == float(channel.clock.drift)
            and dict(new_channel.clock.jitter) == dict(channel.clock.jitter)
            and tuple(new_channel.clock.missing) == tuple(channel.clock.missing)
            and bool(new_channel.clock.allow_reversal)
            == bool(channel.clock.allow_reversal)
        )
        if unchanged and not reset_history:
            return {
                "category": "noop",
                "execution": "none",
                "preview_kind": "original_record",
                "change_summary": {
                    **patch_summary,
                    "patch": _json_safe(patch),
                    "effective_change": False,
                    "slot_range": [selection_start, selection_stop],
                },
                "affected_channels": (),
                "first_affected_slot": None,
                "output_range": (selection_start, int(total_slots)),
                "pairing": {
                    "paired": True,
                    "paired_slots": list(range(selection_start, int(total_slots))),
                    "unpaired_slots": [],
                    "reason": "no_effective_change",
                },
                "diagnostics": (
                    {"code": "no_effective_change", "message": "新参数与原配置相同"},
                ),
            }
        from cvsim.lab.engineering_local import validate_feedback_readout_overrides

        try:
            validate_feedback_readout_overrides(run, channel_id, overrides, patch_summary)
        except LocalRefinementError as exc:
            raise RecomputeError(
                exc.code,
                f"接收链变更不支持闭环派生重算：{exc}",
                details=exc.details,
            ) from exc
        if "clock" in overrides.get(channel_id, {}):
            grid_changed = _grid_changed(
                channel.clock, new_channel.clock, 0, max(1, int(total_slots)), period
            )
        old_plan = channel.response_plan
        new_plan = new_channel.response_plan
        response_model_changed = (
            new_channel.response_model.get("content_hash")
            != channel.response_model.get("content_hash")
            or grid_changed
        )
        delay_samples = max(
            int(getattr(old_plan, "delay_samples", 0) or 0),
            int(getattr(new_plan, "delay_samples", 0) or 0),
        )
        filter_delay_samples = delay_samples
        new_tail = _effective_filter_tail_samples(new_plan)
        new_tail_samples: int | None = (
            None if new_tail is None else int(cast(Any, new_tail))
        )
        if grid_changed or reset_history:
            history_start = 0 if grid_changed else selection_start
            lookback_slots = selection_start - history_start
            required_tail_samples = new_tail_samples
        else:
            points = max(1, int(channel.points_per_slot))
            tail_unbounded = new_tail_samples is None
            required_tail_samples = new_tail_samples
            tail_samples = (
                0 if tail_unbounded else int(cast(Any, new_tail_samples))
            )
            tail_slots = (
                int(math.ceil((tail_samples + delay_samples) / points))
                if tail_samples + delay_samples > 0
                else 0
            )
            if tail_unbounded:
                tail_slots = selection_start + 1
            lookback_slots = int(tail_slots)
            history_start = max(0, selection_start - lookback_slots)
    elif change_kind == "window":
        windows_new = _windows_from_change(raw)
        if windows_new is None:
            raise RecomputeError(
                "missing_field",
                "控制窗变更缺少 windows 或 window 字段",
                details={
                    "field": "windows",
                    "accepted_fields": ["windows", "window"],
                    "binding_id": raw.get("binding_id"),
                    "target": raw.get("target"),
                },
            )
        normalization_period = float(period)
        window_names_new = {
            str(item.get("name"))
            for item in windows_new
            if isinstance(item, Mapping) and item.get("name")
        }
        candidate_channel_ids = {
            str(binding.get("channel"))
            for binding in bindings
            if binding.get("channel")
            and str(binding.get("window_name")) in window_names_new
        }
        if len(candidate_channel_ids) == 1:
            candidate_channel = run.channels.get(next(iter(candidate_channel_ids)))
            if candidate_channel is not None:
                normalization_period = float(
                    candidate_channel.run_plan.slot_period_s
                )
        try:
            normalized_new_windows = normalize_windows(
                windows_new, normalization_period
            )
        except AnalysisError as exc:
            raise RecomputeError(exc.code, exc.message, details=exc.details) from exc
        new_names = {str(item["name"]) for item in normalized_new_windows}
        bound_names = {str(b.get("window_name")) for b in bindings}
        if not (new_names & bound_names):
            raise RecomputeError(
                "unsupported_feedback_combination",
                "新窗口定义没有覆盖任何已绑定的控制窗",
                details={"bound_windows": sorted(bound_names), "windows": sorted(new_names)},
            )
        try:
            selected_bindings, window_updates = resolve_window_change_bindings(
                bindings, raw, normalized_new_windows
            )
        except LocalRefinementError as exc:
            raise RecomputeError(
                exc.code, exc.message, details=exc.details
            ) from exc
        patch_summary["window_source_updates"] = {
            device: sorted(names) for device, names in sorted(window_updates.items())
        }
        if not selected_bindings:
            raise RecomputeError(
                "unknown_control_target",
                "控制窗变更没有匹配任何工程控制绑定",
                details={"bindings": [b.get("binding_id") for b in bindings]},
            )
        target_channels: list[tuple[str | None, float]] = []
        seen_target_channels: set[str] = set()
        for selected_binding in selected_bindings:
            channel_id = str(selected_binding.get("channel") or "")
            if not channel_id or channel_id in seen_target_channels:
                continue
            seen_target_channels.add(channel_id)
            target_channel = run.channels.get(channel_id)
            if target_channel is None:
                raise RecomputeError(
                    "unknown_channel",
                    f"控制绑定引用了未知接收链 {channel_id!r}",
                    details={"channel": channel_id},
                )
            target_channels.append(
                (channel_id, float(target_channel.run_plan.slot_period_s))
            )
        if not target_channels:
            target_channels.append((None, float(period)))
        for target_channel_id, target_period in target_channels:
            _validate_window_ranges(
                normalized_new_windows,
                period_s=target_period,
                channel_id=target_channel_id,
            )
        changed_channels = sorted(
            {str(b.get("channel")) for b in selected_bindings if b.get("channel")}
        )
    elif change_kind in {"control_delay", "control_gain"}:
        binding_id = raw.get("binding_id")
        target = raw.get("target")
        candidates = list(bindings)
        if binding_id is not None:
            candidates = [
                b for b in candidates if str(b.get("binding_id")) == str(binding_id)
            ]
        if target is not None:
            candidates = [
                b
                for b in candidates
                if f"{b.get('physical_leaf')}.{b.get('param')}" == str(target)
            ]
        unique = {
            (
                str(b.get("physical_leaf")),
                str(b.get("param")),
                str(b.get("binding_id")),
            )
            for b in candidates
        }
        if not candidates or (binding_id is None and target is None and len(unique) != 1):
            raise RecomputeError(
                "unknown_control_target",
                "需要指定唯一的工程控制绑定（binding_id 或 target）",
                details={"bindings": [b.get("binding_id") for b in bindings]},
            )
        binding_override = dict(candidates[0])
        original_binding = dict(candidates[0])
        new_compute = float(binding_override.get("computation_delay_s", 0.0) or 0.0)
        new_driver = float(binding_override.get("driver_delay_s", 0.0) or 0.0)
        if change_kind == "control_delay":
            for key in (
                "computation_delay_s",
                "driver_delay_s",
                "delay_s",
                "control_delay_s",
                "value",
            ):
                if key in raw and raw.get(key) is not None:
                    value = _finite(raw.get(key), key)
                    if value < 0.0:
                        raise RecomputeError("invalid_change", f"{key} 不能为负")
                    if key == "computation_delay_s":
                        new_compute = value
                    elif key in {"driver_delay_s", "delay_s"}:
                        new_driver = value
                    else:
                        new_compute = 0.0
                        new_driver = value
            if not any(
                key in raw and raw.get(key) is not None
                for key in (
                    "computation_delay_s",
                    "driver_delay_s",
                    "delay_s",
                    "control_delay_s",
                    "value",
                )
            ):
                raise RecomputeError("invalid_change", "控制延迟变更需要新延迟值")
            control_delay_override = float(new_compute + new_driver)
            control_delay_info = {
                "old": {
                    "computation_delay_s": float(
                        original_binding.get("computation_delay_s", 0.0) or 0.0
                    ),
                    "driver_delay_s": float(
                        original_binding.get("driver_delay_s", 0.0) or 0.0
                    ),
                    "control_delay_s": float(
                        original_binding.get("control_delay_s", 0.0) or 0.0
                    ),
                },
                "new": {
                    "computation_delay_s": float(new_compute),
                    "driver_delay_s": float(new_driver),
                    "control_delay_s": float(control_delay_override),
                },
            }
            binding_override["computation_delay_s"] = float(new_compute)
            binding_override["driver_delay_s"] = float(new_driver)
            binding_override["control_delay_s"] = float(control_delay_override)
        else:
            if "gain" not in raw and "offset" not in raw:
                raise RecomputeError("invalid_change", "控制器增益变更需要 gain 或 offset")
            new_gain = float(
                raw.get("gain", original_binding.get("controller_gain", 1.0))
            )
            new_offset = float(
                raw.get("offset", original_binding.get("controller_offset", 0.0))
            )
            control_delay_info = {
                "old": {
                    "gain": float(original_binding.get("controller_gain", 1.0)),
                    "offset": float(original_binding.get("controller_offset", 0.0)),
                },
                "new": {
                    "gain": new_gain,
                    "offset": new_offset,
                },
            }
            binding_override["controller_gain"] = new_gain
            binding_override["controller_offset"] = new_offset
        old_delay_binding = (
            original_binding if change_kind == "control_delay" else None
        )
        selected_bindings = [binding_override]
        changed_channels = sorted(
            {str(b.get("channel")) for b in selected_bindings if b.get("channel")}
        )
    else:
        raise RecomputeError(
            "unsupported_feedback_combination",
            f"不支持的闭环重算变更类型 {change_kind!r}",
        )
    if changed_channels:
        unknown_channels = sorted(set(changed_channels) - set(run.channels))
        if unknown_channels:
            raise RecomputeError(
                "unknown_channel",
                f"实验中没有接收链 {unknown_channels[0]!r}",
                details={"channel": unknown_channels[0]},
            )
    for binding in selected_bindings:
        if (
            binding.get("target_kind") not in (None, "phase")
            or binding.get("param", binding.get("target_param", "theta")) != "theta"
            or binding.get("hold", "slot_hold") != "slot_hold"
            or bool(binding.get("sub_slot", False))
        ):
            raise RecomputeError(
                "unsupported_feedback_combination",
                "首版闭环重算只支持整槽保持的 phase.theta 窗口控制",
                details={"binding_id": binding.get("binding_id")},
            )
    targets: list[dict[str, Any]] = []
    # A frozen engineering configuration change applies to the whole run, so
    # every source slot from 0 can feed a later control target; keep only
    # targets that actually execute within the experiment slot budget.
    source_slots = list(range(0, int(total_slots)))
    for binding in selected_bindings:
        window_for_target: Mapping[str, Any] | None = None
        if normalized_new_windows is not None:
            for item in normalized_new_windows:
                if str(item["name"]) == str(binding.get("window_name")):
                    window_for_target = item
                    break
            if window_for_target is None:
                continue
        for source_slot in source_slots:
            target_info = _preview_control_target(
                run,
                binding,
                source_slot=source_slot,
                period_s=period,
                window=window_for_target,
            )
            if change_kind == "control_delay" and old_delay_binding is not None:
                old_info = _preview_control_target(
                    run,
                    old_delay_binding,
                    source_slot=source_slot,
                    period_s=period,
                    window=window_for_target,
                )
                if (
                    int(old_info["target_slot"]) != int(target_info["target_slot"])
                    and int(old_info["target_slot"]) < int(total_slots)
                ):
                    old_info["changed_role"] = "old_target_replaced"
                    old_info["replaced_by_target_slot"] = int(
                        target_info["target_slot"]
                    )
                    target_info["replaces_target_slot"] = int(
                        old_info["target_slot"]
                    )
                    targets.append(old_info)
            if int(target_info["target_slot"]) < int(total_slots):
                targets.append(target_info)
    if not targets:
        # Even if all targets lie beyond the cutoff, still expose the earliest
        # control target for preview transparency.
        for binding in selected_bindings:
            window_for_target = None
            if normalized_new_windows is not None:
                for item in normalized_new_windows:
                    if str(item["name"]) == str(binding.get("window_name")):
                        window_for_target = item
                        break
            targets.append(
                _preview_control_target(
                    run,
                    binding,
                    source_slot=selection_start,
                    period_s=period,
                    window=window_for_target,
                )
            )
    if not targets:
        raise RecomputeError(
            "unknown_control_window",
            "控制绑定窗口缺失，无法确定受影响目标",
        )
    targets.sort(
        key=lambda item: (
            int(item["target_slot"]),
            str(item["channel"]),
            str(item["window_name"]),
            str(item["binding_id"]),
        )
    )
    first_target = targets[0]
    affected_controls = tuple(
        {
            "device": item["channel"],
            "kind": "window_control",
            "binding_id": item["binding_id"],
            "target": item["target"],
            "target_slot": item["target_slot"],
            "window_name": item["window_name"],
            "source_slot": item["source_slot"],
            "controller_gain": item["controller_gain"],
            "controller_offset": item["controller_offset"],
            "computation_delay_s": item["computation_delay_s"],
            "driver_delay_s": item["driver_delay_s"],
            "control_delay_s": item["control_delay_s"],
            "note": "已交付窗口驱动后续光学事件；受影响后缀需闭环重算",
        }
        for item in targets
    )
    candidate = _select_checkpoint(
        store,
        source,
        max_completed_slots=selection_start,
        setting=source.setting,
    )
    candidate_slot = candidate["completed_slots"]
    response_history = {
        "required": bool(response_model_changed),
        "response_model_changed": bool(response_model_changed),
        "grid_changed": bool(grid_changed),
        "start_slot": int(history_start),
        "lookback_slots": int(lookback_slots),
        "required_tail_samples": required_tail_samples,
        "filter_delay_samples": int(filter_delay_samples),
        "compatible_checkpoint": False,
        "candidate_checkpoint_slot": candidate_slot,
        "candidate_checkpoint_commit_id": candidate["commit_id"],
        "reason": (
            "response_model_change_fills_new_history"
            if response_model_changed
            else "frozen_engineering_config_changed"
        ),
    }
    diagnostics: list[dict[str, Any]] = [
        {
            "code": "feedback_closed_loop_resimulation",
            "message": "工程窗口控制变化会传播到后续光学事件，执行独立派生实验闭环重算",
        },
        {
            "code": "derived_experiment_full_recompute",
            "message": "冻结工程配置变更生成带父来源的独立实验，从槽 0 重新推进完整会话",
        },
    ]
    if response_model_changed:
        diagnostics.append(
            {
                "code": "response_model_history_rebuilt",
                "message": "响应模型变化不能继承旧滤波状态，新模型历史从槽 0 重新建立",
                "lookback_slots": int(lookback_slots),
                "required_tail_samples": required_tail_samples,
            }
        )
    if grid_changed:
        diagnostics.append({"code": "grid_changed"})
    budget = _budget_estimate(
        run,
        setting_index,
        recompute_slots=int(total_slots),
        output_slots=max(0, int(total_slots) - selection_start),
        checkpoint_used=False,
    )
    feasible = bool(budget["within_budget"])
    execution = "feedback_resim" if feasible else "reject"
    if not feasible:
        fallback_reason = "budget_exceeded"
    elif response_model_changed:
        fallback_reason = "response_model_change_requires_new_history"
    elif candidate_slot is None:
        fallback_reason = "no_checkpoint_before_start"
    else:
        fallback_reason = "frozen_engineering_config_changed"
    if candidate_slot is None:
        diagnostics.append(
            {
                "code": "no_checkpoint",
                "message": "没有可复用的兼容检查点：闭环派生实验从槽 0 运行",
            }
        )
    else:
        diagnostics.append(
            {
                "code": "checkpoint_incompatible_with_config_change",
                "message": "旧检查点状态与变更后的冻结工程配置不兼容，不能直接续接",
                "candidate_checkpoint_slot": candidate_slot,
            }
        )
    if not feasible:
        diagnostics.append(
            {
                "code": "budget_exceeded",
                "message": "闭环重算估算超出资源预算，拒绝执行并保留原实验",
                "total_bytes": budget["total_bytes"],
                "budget_bytes": budget["budget_bytes"],
            }
        )
    pairing = {
        "paired": not grid_changed,
        "paired_slots": (
            list(range(0, int(total_slots))) if not grid_changed else []
        ),
        "unpaired_slots": (
            []
            if not grid_changed
            else list(range(0, int(total_slots)))
        ),
        # Frozen configuration changes recompute from slot 0; the unchanged
        # prefix is established by the executed comparison, never by selection.
        "unchanged_prefix_slots": [],
        "grid_changed": bool(grid_changed),
        "independent_branch": bool(grid_changed),
        "reason": (
            "grid_changed_no_shared_noise_process"
            if grid_changed
            else "same_seed_feedback_resimulation"
        ),
    }
    operation = _operation_for_kind(change_kind, feedback=True)
    first_possible_slot = int(first_target["target_slot"])
    feedback = {
        "change_kind": change_kind,
        "operation": operation,
        "selection_range": [selection_start, selection_stop],
        "selection_scope": "display_only",
        "effective_from_slot": 0,
        "model_effective_slot": 0,
        "recomputed_from_slot": 0,
        "first_affected_slot": first_possible_slot,
        "changed_channels": list(changed_channels),
        "changed_windows": (
            [str(w["name"]) for w in normalized_new_windows]
            if normalized_new_windows is not None
            else []
        ),
        "windows": _json_safe(normalized_new_windows),
        "binding": _json_safe(binding_override),
        "control_delay": _json_safe(control_delay_info),
        "first_affected_control_target": copy.deepcopy(first_target),
        "response_history": copy.deepcopy(response_history),
        "checkpoint_reuse_allowed": False,
        "candidate_checkpoint_slot": candidate_slot,
        "full_from_slot": 0,
        "derived_experiment_required": True,
    }
    change_summary = {
        "kind": change_kind,
        "operation": operation,
        "raw": _json_safe(dict(raw)),
        "patch": _json_safe(raw.get("patch")),
        "patch_summary": _json_safe(patch_summary),
        "windows": _json_safe(normalized_new_windows),
        "binding": _json_safe(binding_override),
        "control_delay": _json_safe(control_delay_info),
        "reset_history": bool(reset_history),
        "lookback_slots": int(lookback_slots),
        "slot_range": [selection_start, selection_stop],
        "selection_range": [selection_start, selection_stop],
        "selection_scope": "display_only",
        "effective_from_slot": 0,
        "model_effective_slot": 0,
        "recomputed_from_slot": 0,
        "first_affected_slot": first_possible_slot,
        "response_model_changed": bool(response_model_changed),
        "grid_changed": bool(grid_changed),
        "first_affected_control_target": copy.deepcopy(first_target),
    }
    diagnostics.append(
        {
            "code": "frozen_config_effective_from_slot_zero",
            "message": (
                "冻结配置变更自槽 0 生效并完整重算；选区只限制结果显示，"
                "首个可能受影响目标与选区独立记录"
            ),
            "selection_range": [selection_start, selection_stop],
            "model_effective_slot": 0,
            "recomputed_from_slot": 0,
            "first_affected_slot": first_possible_slot,
        }
    )
    return {
        "category": change_kind,
        "operation": operation,
        "effective_from_slot": 0,
        "recomputed_from_slot": 0,
        "execution": execution,
        "preview_kind": "feedback_resim",
        "change_summary": change_summary,
        "first_affected_slot": first_possible_slot,
        "first_affected_event": None,
        "first_affected_time_s": first_possible_slot * period,
        "model_effective_slot": 0,
        "history_start_slot": int(history_start),
        "checkpoint_slot": candidate_slot if feasible else None,
        "checkpoint_commit_id": candidate["commit_id"] if feasible else None,
        "checkpoint_status": (
            "incompatible_config_change" if candidate_slot is not None else "none_before_start"
        ),
        "checkpoint_pending_ideal_slots": candidate["pending_ideal_slots"],
        "replay_prefix_range": None,
        "recompute_range": (0, int(total_slots)),
        "output_range": (selection_start, int(total_slots)),
        "affected_channels": tuple(changed_channels),
        "affected_controls": affected_controls,
        "first_affected_control_target": copy.deepcopy(first_target),
        "response_history": response_history,
        "feedback": feedback,
        "requires_feedback_recompute": True,
        "requires_new_branch": False,
        "requires_new_experiment": True,
        "pairing": pairing,
        "budget": budget,
        "fallback_reason": fallback_reason,
        "feasible": feasible,
        "invalidation": {
            "start_slot": selection_start,
            "start_event": None,
            "affected_instances": sorted(changed_channels),
            "reason": "feedback_closed_loop_resimulation",
            "full_recompute": True,
            "start_control_target": copy.deepcopy(first_target),
        },
        "diagnostics": tuple(diagnostics),
    }


def plan_recompute(
    store: ExperimentStore,
    source: AnalysisSource | Mapping[str, Any],
    change: Mapping[str, Any],
) -> RecomputePlan:
    """Plan a recompute without executing physics or creating anything."""
    if not isinstance(store, ExperimentStore):
        raise RecomputeError("invalid_request", "store 必须是 ExperimentStore")
    if isinstance(source, Mapping):
        request = dict(source)
        experiment_id = request.get("experiment_id")
        branch = request.get("branch")
        if not isinstance(experiment_id, str) or not isinstance(branch, str):
            raise RecomputeError("invalid_request", "source 请求需要 experiment_id 与 branch")
        analysis_request = {
            k: v for k, v in request.items() if k not in {"experiment_id", "branch"}
        }
        engineering_run_for_source = store.get_engineering_prepared(experiment_id)
        if engineering_run_for_source is None:
            source = _non_engineering_source(store, experiment_id, branch, analysis_request)
        else:
            req_engineering = dict(analysis_request)
            if not req_engineering.get("detector") and not req_engineering.get("device"):
                req_engineering["detector"] = engineering_run_for_source.primary
            commit_ref = req_engineering.get("commit_id")
            engineering_snapshot = store.resolve_lineage(
                experiment_id, branch, commit_id=commit_ref if isinstance(commit_ref, str) else None
            )
            engineering_session = store.load_committed(
                engineering_snapshot["branch_id"], engineering_snapshot["commit_id"]
            )
            if "slot_start" not in req_engineering:
                req_engineering["slot_start"] = 0
            if "slot_stop" not in req_engineering:
                slot_start_default = int(req_engineering["slot_start"])
                completed_default = int(engineering_session.completed_slots)
                req_engineering["slot_stop"] = max(
                    slot_start_default + 1,
                    min(int(engineering_session.total_slots), completed_default or 1),
                )
            try:
                source = resolve_analysis_source(
                    store, experiment_id, branch, req_engineering
                )
            except AnalysisError as exc:
                if exc.code != "engineering_experiment_required":
                    raise
                source = _non_engineering_source(store, experiment_id, branch, analysis_request)
    if not isinstance(source, AnalysisSource):
        raise RecomputeError("invalid_request", "source 必须是 AnalysisSource 或请求对象")
    kind, raw = _normalize_change(change)
    explicit_control_window = any(
        isinstance(change.get(field), str)
        and str(change.get(field)).lower() in {"control_window", "feedback_window"}
        for field in _KIND_FIELDS
    )
    run = store.get_engineering_prepared(source.experiment_id)
    session = store.load_committed(source.branch_id, source.commit_id)
    position = _setting_position(store, source, session, run)
    if run is not None:
        setting_index = next(
            index
            for index, item in enumerate(run.prepared.setting_runs)
            if item.name == source.setting
        )
        total_slots = int(run.prepared.setting_runs[setting_index].total_slots)
    else:
        setting_index = next(
            index
            for index, item in enumerate(session.prepared_effective.setting_runs)
            if item.name == source.setting
        )
        total_slots = int(session.setting.total_slots)
    channel_names = tuple(sorted(run.channels)) if run is not None else ()
    period = float(source.slot_period_s)
    completed = int(cast(Any, position["completed_slots"]))
    base_fields: dict[str, Any] = {
        "version": RECOMPUTE_PLAN_VERSION,
        "experiment_id": source.experiment_id,
        "branch_id": source.branch_id,
        "branch": source.branch,
        "commit_id": source.commit_id,
        "commit_version": source.commit_version,
        "prepared_fingerprint": source.prepared_fingerprint,
        "engineering_fingerprint": source.config_fingerprint,
        "prepared_identity": source.engineering_identity,
        "setting": source.setting,
        "operation": _operation_for_kind(kind),
        "committed_position": position,
        "change_summary": {
            "kind": kind,
            "operation": _operation_for_kind(kind),
            "raw": _json_safe(raw),
        },
        "change_digest": _canonical_hash({"kind": kind, "raw": raw}),
    }

    def build(**fields: Any) -> RecomputePlan:
        defaults = {
            "category": kind,
            "execution": "none",
            "preview_kind": "original_record",
            "first_affected_slot": None,
            "first_affected_event": None,
            "first_affected_time_s": None,
            "model_effective_slot": None,
            "history_start_slot": None,
            "checkpoint_slot": None,
            "checkpoint_commit_id": None,
            "checkpoint_status": "not_required",
            "checkpoint_pending_ideal_slots": (),
            "replay_prefix_range": None,
            "recompute_range": None,
            "output_range": None,
            "affected_channels": (),
            "affected_controls": (),
            "first_affected_control_target": None,
            "response_history": None,
            "feedback": None,
            "requires_feedback_recompute": False,
            "requires_new_branch": False,
            "requires_new_experiment": False,
            "pairing": {
                "paired": False,
                "paired_slots": [],
                "unpaired_slots": [],
                "reason": "no_physics_recompute",
            },
            "random_policy": "same",
            "budget": {
                "recompute_slots": 0,
                "output_slots": 0,
                "total_bytes": 0,
                "budget_bytes": int(
                    session.prepared_effective.settings.get("budget_bytes", 0) or 0
                ),
                "within_budget": True,
            },
            "fallback_reason": None,
            "feasible": True,
            "invalidation": None,
            "diagnostics": (),
        }
        defaults.update(base_fields)
        if "operation" not in fields:
            summary = fields.get("change_summary")
            summary_operation = (
                summary.get("operation") if isinstance(summary, Mapping) else None
            )
            if summary_operation:
                defaults["operation"] = str(summary_operation)
        defaults.update(fields)
        return RecomputePlan(**cast(Any, defaults))

    signal_bindings = _signal_feedback_bindings(run)
    if run is not None and signal_bindings:
        if kind == "window":
            window_names = set()
            raw_windows = _windows_from_change(raw)
            if raw_windows is not None:
                window_names = {
                    str(item.get("name")) for item in raw_windows if item.get("name")
                }
            bound_names = {str(b.get("window_name")) for b in signal_bindings}
            touches_binding = bool(
                (window_names & bound_names)
                or raw.get("binding_id") is not None
                or raw.get("target") is not None
                or raw.get("feeds_control") is True
                or explicit_control_window
            )
            if touches_binding:
                if raw.get("feeds_control") is False:
                    raise RecomputeError(
                        "unsupported_feedback_combination",
                        "已绑定工程控制的窗口不能声明 feeds_control=false 绕过闭环重算",
                        details={"window_names": sorted(window_names & bound_names)},
                    )
                return build(
                    **_feedback_preview_fields(
                        store,
                        run,
                        source,
                        raw,
                        kind,
                        setting_index=setting_index,
                        total_slots=total_slots,
                        period=period,
                        position=position,
                    )
                )
        elif kind == "readout":
            channel_id_raw = raw.get("channel")
            if isinstance(channel_id_raw, str) and any(
                str(b.get("channel")) == channel_id_raw for b in signal_bindings
            ):
                return build(
                    **_feedback_preview_fields(
                        store,
                        run,
                        source,
                        raw,
                        kind,
                        setting_index=setting_index,
                        total_slots=total_slots,
                        period=period,
                        position=position,
                    )
                )
        elif kind in {"control_delay", "control_gain"}:
            return build(
                **_feedback_preview_fields(
                    store,
                    run,
                    source,
                    raw,
                    kind,
                    setting_index=setting_index,
                    total_slots=total_slots,
                    period=period,
                    position=position,
                )
            )

    if kind in {"control_delay", "control_gain"}:
        if run is None:
            raise RecomputeError(
                "engineering_experiment_required",
                "闭环控制延迟或增益重算需要工程接收链实验",
            )
        raise RecomputeError(
            "feedback_unavailable",
            "该工程实验没有信号图窗口控制绑定，不能执行闭环重算",
        )

    # -- no physics ---------------------------------------------------------
    if kind in {"layout", "query"}:
        return build(
            category="noop",
            execution="none",
            preview_kind="original_record",
            change_summary={"kind": kind, "physics": False},
            pairing={
                "paired": False,
                "paired_slots": list(range(source.slot_start, source.slot_stop)),
                "unpaired_slots": [],
                "reason": "layout_or_query_only",
                "note": "仅重绘或查询，不调用物理计算，全部物理数据保留",
            },
        )
    if kind == "window":
        if explicit_control_window:
            if run is None:
                raise RecomputeError(
                    "engineering_experiment_required",
                    "控制窗闭环重算需要工程接收链实验",
                )
            raise RecomputeError(
                "feedback_unavailable",
                "该工程实验没有信号图窗口控制绑定，不能做闭环重新仿真",
            )
        if raw.get("feeds_control") is True:
            raise RecomputeError(
                "control_requires_recompute",
                "要求回灌控制的积分窗换窗需要因果重算，不能只做离线重提；请走重新仿真",
                details={"selection": [source.slot_start, source.slot_stop]},
            )
        offline_windows = _windows_from_change(raw)
        target_period = _windows_channel_period(
            run, source.detector, float(source.slot_period_s)
        )
        _normalize_validated_windows(
            offline_windows,
            target_period,
            channel_id=source.detector,
        )
        return build(
            category="window",
            operation="offline_window",
            execution="offline_analysis",
            preview_kind="offline_window",
            change_summary={
                "kind": "window",
                "operation": "offline_window",
                "windows": _json_safe(offline_windows),
            },
            first_affected_slot=None,
            output_range=(source.slot_start, source.slot_stop),
            affected_channels=(source.detector,),
            pairing={
                "paired": True,
                "paired_slots": list(range(source.slot_start, source.slot_stop)),
                "unpaired_slots": [],
                "reason": "fixed_raw_waveform_reextraction",
                "note": "只读已存波形重提积分窗；不推进游标、不消耗随机数",
            },
            fallback_reason=None,
            budget={
                "recompute_slots": 0,
                "output_slots": source.slot_stop - source.slot_start,
                "total_bytes": 0,
                "budget_bytes": int(
                    session.prepared_effective.settings.get("budget_bytes", 0) or 0
                ),
                "within_budget": True,
                "note": "离线重提只读取已归档波形块",
            },
            diagnostics=(
                {"code": "offline_window_analysis", "message": "由已存波形重提，无需物理计算"},
            ),
        )

    # -- readout model change ----------------------------------------------
    if kind == "readout":
        if run is None:
            raise RecomputeError(
                "engineering_experiment_required",
                "接收链重算需要工程接收链配置的实验",
            )
        channel_id = raw.get("channel")
        if not isinstance(channel_id, str) or not channel_id:
            raise RecomputeError("invalid_change", "readout 变更需要 channel")
        patch = raw.get("patch")
        overrides, patch_summary = build_readout_overrides(run, channel_id, patch or {})
        channel = run.channels[channel_id]
        reset_flag = bool(patch_summary.get("reset_history", False))
        reset_channels_raw = raw.get("reset_channels")
        reset_explicit = False
        if reset_channels_raw is True or (
            isinstance(reset_channels_raw, (list, tuple)) and channel_id in reset_channels_raw
        ):
            reset_explicit = True
        elif (
            reset_channels_raw not in (None, False)
            and reset_channels_raw is not True
            and not isinstance(reset_channels_raw, (list, tuple))
        ):
            raise RecomputeError("invalid_change", "reset_channels 必须是布尔或数组")
        reset_history = reset_flag or reset_explicit
        # Validate the override set with the same helper used by execution.
        selection_start = source.slot_start
        selection_stop = source.slot_stop
        extra_delivery = (
            int(math.ceil(float(channel.run_plan.delivery_latency_s) / period - 1e-12))
            if float(channel.run_plan.delivery_latency_s) > 0
            else 0
        )
        output_end = min(completed, selection_stop + extra_delivery)
        if output_end <= selection_start:
            return build(
                category="readout",
                execution="none",
                preview_kind="readout_only",
                change_summary={
                    **patch_summary,
                    "patch": _json_safe(patch),
                    "physics_effective_slot": selection_start,
                    "slot_range": [selection_start, selection_stop],
                },
                first_affected_slot=selection_start,
                output_range=(selection_start, output_end),
                affected_channels=(channel_id,),
                fallback_reason="nothing_committed_in_range",
                pairing={
                    "paired": False,
                    "paired_slots": [],
                    "unpaired_slots": list(range(selection_start, selection_stop)),
                    "reason": "nothing_committed_in_range",
                },
                diagnostics=(
                    {"code": "nothing_committed_in_range", "message": "选区没有已提交槽"},
                ),
            )
        try:
            local_run, override_meta = _apply_channel_overrides(
                run,
                overrides,
                start_slot=selection_start,
                stop_slot=max(selection_start + 1, output_end),
            )
        except LocalRefinementError as exc:
            raise RecomputeError(
                exc.code,
                f"接收链变更无效：{exc}",
                details=exc.details,
            ) from exc
        new_channel = local_run.channels[channel_id]
        unchanged = (
            new_channel.response_model.get("content_hash")
            == channel.response_model.get("content_hash")
            and _json_safe(new_channel.adc) == _json_safe(channel.adc)
            and bool(new_channel.quantized) == bool(channel.quantized)
            and float(new_channel.clock.period_s) == float(channel.clock.period_s)
            and float(new_channel.clock.origin_s) == float(channel.clock.origin_s)
            and float(new_channel.clock.drift) == float(channel.clock.drift)
            and dict(new_channel.clock.jitter) == dict(channel.clock.jitter)
            and tuple(new_channel.clock.missing) == tuple(channel.clock.missing)
            and bool(new_channel.clock.allow_reversal)
            == bool(channel.clock.allow_reversal)
        )
        if unchanged and not reset_history:
            return build(
                category="noop",
                execution="none",
                change_summary={
                    **patch_summary,
                    "patch": _json_safe(patch),
                    "effective_change": False,
                    "slot_range": [selection_start, selection_stop],
                },
                affected_channels=(),
                first_affected_slot=None,
                output_range=(selection_start, output_end),
                pairing={
                    "paired": True,
                    "paired_slots": list(range(selection_start, output_end)),
                    "unpaired_slots": [],
                    "reason": "no_effective_change",
                },
                diagnostics=({"code": "no_effective_change", "message": "新参数与原配置相同"},),
            )
        # Grid change is checked over the whole committed history, not only
        # the selected range, because old filter tails and delay queues span it.
        grid_changed = False
        if "clock" in overrides.get(channel_id, {}):
            horizon = max(1, completed)
            grid_changed = _grid_changed(channel.clock, new_channel.clock, 0, horizon, period)
        old_plan = channel.response_plan
        new_plan = new_channel.response_plan
        delay_slots = 0
        if channel.delay_id and run.delay_schedule is not None:
            template = run.delay_schedule.templates.get(channel.delay_id)
            if template is not None:
                delay_slots = int(getattr(template, "nominal_slots", 0))
        new_tail = _effective_filter_tail_samples(new_plan)
        filter_delay = max(
            int(getattr(old_plan, "delay_samples", 0) or 0),
            int(getattr(new_plan, "delay_samples", 0) or 0),
        )
        points = max(1, int(channel.points_per_slot))
        # Only the new model's memory matters: the checkpoint already carries
        # the exact old-model state, and any prefix mismatch between old and
        # new models decays under the new filter across the lookback window.
        tail_unbounded = new_tail is None
        tail_samples = 0 if new_tail is None else int(new_tail)
        if not tail_unbounded:
            tail_slots = (
                int(math.ceil((tail_samples + filter_delay) / points))
                if tail_samples + filter_delay > 0
                else 0
            )
        else:
            tail_slots = selection_start + 1
        lookback = max(delay_slots, tail_slots)
        diagnostics: list[dict[str, Any]] = [
            {"code": str(item)} for item in override_meta.get("diagnostics", [])
        ]
        if grid_changed:
            history_start = 0
            fallback_reason = "grid_changed_no_shared_noise_process"
            pairing = {
                "paired": False,
                "paired_slots": [],
                "unpaired_slots": list(range(selection_start, output_end)),
                "unchanged_prefix_slots": [],
                "grid_changed": True,
                "independent_branch": True,
                "reason": "grid_changed_no_shared_noise_process",
                "note": (
                    "新时钟改变采样网格，无法证明与旧滤波尾部共享底层噪声过程，只做独立结果对比"
                ),
            }
            diagnostics.append(
                {
                    "code": "grid_changed",
                    "message": "时钟网格改变：旧滤波状态与在途延迟队列不兼容，回退到槽 0",
                }
            )
        elif reset_history:
            history_start = selection_start
            fallback_reason = None
            pairing = {
                "paired": True,
                "paired_slots": list(range(selection_start, output_end)),
                "unpaired_slots": [],
                "unchanged_prefix_slots": list(range(0, selection_start)),
                "grid_changed": False,
                "independent_branch": False,
                "reason": "explicit_history_reset",
                "note": "显式设备复位清空滤波尾部，不补足历史",
            }
        else:
            history_start = max(0, selection_start - lookback)
            fallback_reason = (
                None
                if history_start > 0
                else ("no_compatible_history" if selection_start > 0 else None)
            )
            if selection_start > 0 and history_start == 0:
                diagnostics.append(
                    {
                        "code": "filter_history_insufficient",
                        "message": (
                            "接收链历史尾部超出选区前缀，无法证明截断误差可忽略，回退到槽 0 全量"
                        ),
                        "lookback_slots": lookback,
                        "required_tail_samples": None if tail_unbounded else tail_samples,
                    }
                )
            pairing = {
                "paired": True,
                "paired_slots": list(range(selection_start, output_end)),
                "unpaired_slots": [],
                "unchanged_prefix_slots": list(range(0, selection_start)),
                "grid_changed": False,
                "independent_branch": False,
                "reason": "same_sample_grid_model_changed",
                "lookback_slots": lookback,
                "required_tail_samples": None if tail_unbounded else tail_samples,
            }
        checkpoint = _select_checkpoint(
            store,
            source,
            max_completed_slots=history_start,
            setting=source.setting,
            allow_partial_pending_slots={history_start},
        )
        diagnostics.extend(checkpoint["diagnostics"])
        execution = "local"
        checkpoint_status = "verified"
        if checkpoint["commit_id"] is None:
            execution = "full_recompute"
            checkpoint_status = "none_before_history_start"
            if history_start == 0:
                fallback_reason = fallback_reason or (
                    "grid_changed_no_shared_noise_process"
                    if grid_changed
                    else "no_compatible_history"
                )
            else:
                fallback_reason = "no_checkpoint_before_history_start"
                diagnostics.append(
                    {
                        "code": "no_checkpoint",
                        "message": f"历史起点槽 {history_start} 之前没有可用检查点，回退严格全量",
                    }
                )
        checkpoint_slot = checkpoint["completed_slots"] if execution == "local" else None
        checkpoint_commit = checkpoint["commit_id"] if execution == "local" else None
        if execution == "local" and not grid_changed:
            fallback_reason = None
        replay_prefix = (
            (checkpoint_slot, history_start)
            if checkpoint_slot is not None and checkpoint_slot < history_start
            else None
        )
        recompute_range = (history_start, output_end)
        output_range = (selection_start, output_end)
        recompute_count = (
            max(0, output_end - int(checkpoint_slot or 0)) if execution == "local" else output_end
        )
        budget = _budget_estimate(
            run,
            setting_index,
            recompute_slots=recompute_count,
            output_slots=output_end - selection_start,
            checkpoint_used=execution == "local" and checkpoint_slot is not None,
        )
        # Affected controls: engineering controls sourced from this channel.
        affected_controls: list[dict[str, Any]] = []
        if channel.run_plan.control_enabled:
            affected_controls.append(
                {
                    "device": channel_id,
                    "kind": "engineering_slot_control",
                    "control_kind": channel.run_plan.control_kind,
                    "control_gain": float(channel.run_plan.control_gain),
                    "control_offset": float(channel.run_plan.control_offset),
                    "note": "读数驱动控制；受影响后缀需一并重算",
                }
            )
        controls_raw = (
            run.spec.raw.get("slot_controls", []) if isinstance(run.spec.raw, Mapping) else []
        )
        for item in controls_raw:
            if isinstance(item, Mapping) and str(item.get("target", channel_id)) == channel_id:
                affected_controls.append({"device": channel_id, "slot_control": dict(item)})
        requires_feedback = bool(affected_controls)
        if raw.get("feeds_control") and not requires_feedback:
            requires_feedback = True
        feasible = bool(budget["within_budget"])
        if not feasible:
            execution = "reject"
            fallback_reason = "budget_exceeded"
            diagnostics.append(
                {
                    "code": "budget_exceeded",
                    "message": "重算估算超出资源预算，拒绝执行并保留原实验",
                    "total_bytes": budget["total_bytes"],
                    "budget_bytes": budget["budget_bytes"],
                }
            )
        return build(
            category="readout",
            execution=execution,
            preview_kind="readout_only",
            change_summary={
                **patch_summary,
                "patch": _json_safe(patch),
                "reset_history": reset_history,
                "lookback_slots": lookback,
                "slot_range": [selection_start, selection_stop],
            },
            first_affected_slot=selection_start,
            first_affected_event=None,
            first_affected_time_s=selection_start * period,
            model_effective_slot=selection_start,
            history_start_slot=history_start,
            checkpoint_slot=checkpoint_slot,
            checkpoint_commit_id=checkpoint_commit,
            checkpoint_status=checkpoint_status,
            checkpoint_pending_ideal_slots=checkpoint["pending_ideal_slots"],
            replay_prefix_range=replay_prefix,
            recompute_range=recompute_range,
            output_range=output_range,
            affected_channels=(channel_id,),
            affected_controls=tuple(affected_controls),
            requires_feedback_recompute=requires_feedback,
            pairing=pairing,
            budget=budget,
            fallback_reason=fallback_reason,
            feasible=feasible,
            diagnostics=tuple(diagnostics),
        )

    # -- future control policy branch --------------------------------------
    if kind == "policy":
        policy_patch = raw.get("policy_patch")
        if policy_patch is None:
            policy_patch = {
                key: value for key, value in raw.items() if key not in _ALLOWED_CHANGE_KEYS
            }
        if not isinstance(policy_patch, Mapping) or not policy_patch:
            raise RecomputeError("invalid_change", "policy 变更需要 policy_patch 对象")
        requested = raw.get("effective_from_slot", raw.get("effective_slot"))
        next_unexec = position["next_unexecuted_slot"]
        if position["settled"] and position["has_next_setting"]:
            effective_from = 0 if requested is None else _int(requested, "effective_from_slot")
        elif position["settled"]:
            raise RecomputeError(
                "no_future_slots",
                "当前分支已结束，没有可修改的未来控制区间；请新建实验或从更早提交分支",
                details={"commit_id": source.commit_id},
            )
        else:
            if requested is None:
                effective_from = int(cast(Any, next_unexec))
            else:
                effective_from = _int(requested, "effective_from_slot")
        if next_unexec is not None and effective_from < int(next_unexec):
            raise RecomputeError(
                "policy_in_past",
                f"生效槽 {effective_from} 早于下一个未执行槽 {next_unexec}；"
                "不得改写已发生历史或已排队指令",
                details={
                    "effective_from_slot": effective_from,
                    "next_unexecuted_slot": int(next_unexec),
                },
            )
        if effective_from >= total_slots:
            raise RecomputeError(
                "no_future_slots",
                f"生效槽 {effective_from} 超出设置总槽数 {total_slots}",
                details={"effective_from_slot": effective_from, "total_slots": total_slots},
            )
        plan_obj = session.setting.plan
        try:
            normalized_policy = cast(
                dict[str, Any],
                normalize_control_policy(
                    policy_patch,
                    plan_obj,
                    effective_from_slot=effective_from,
                    parent_commit_id=source.commit_id,
                    engineering_run=run,
                ),
            )
        except PolicyError as exc:
            raise RecomputeError(exc.code, f"策略补丁无效：{exc}", details=exc.details) from exc
        random_policy = str(raw.get("random_policy", "same"))
        if random_policy not in {"same", "independent", "paired"}:
            raise RecomputeError("invalid_change", f"不支持的随机策略 {random_policy!r}")
        checkpoint = _select_checkpoint(
            store,
            source,
            max_completed_slots=effective_from,
            setting=source.setting,
        )
        diagnostics = list(checkpoint["diagnostics"])
        checkpoint_slot = checkpoint["completed_slots"]
        if checkpoint_slot is None:
            # Fall back to the committed source commit itself if it precedes
            # the effective slot; the branch will be created at that commit.
            if completed <= effective_from and not position["settled"]:
                checkpoint_slot = completed
                checkpoint_commit = source.commit_id
                checkpoint_status = "branch_from_source_commit"
            else:
                checkpoint_slot = 0
                checkpoint_commit = None
                checkpoint_status = "no_checkpoint_before_effective_slot"
                diagnostics.append(
                    {
                        "code": "no_checkpoint",
                        "message": "生效槽之前没有可用检查点，分支从槽 0 重新执行",
                    }
                )
        else:
            checkpoint_commit = checkpoint["commit_id"]
            checkpoint_status = "verified"
        replay_prefix = (
            (checkpoint_slot, effective_from) if checkpoint_slot < effective_from else None
        )
        output_end = total_slots
        invalidation = compute_invalidation(
            plan_obj,
            Change(
                category="gain",
                effective_slot=effective_from,
                policy_patch=normalized_policy,
                meta={"target": next(iter(normalized_policy.get("controls", {})), "")},
            ),
            slots=total_slots,
        )
        paired = random_policy in {"same", "paired"}
        pairing = {
            "paired": paired,
            "paired_slots": (list(range(effective_from, output_end)) if paired else []),
            "unpaired_slots": ([] if paired else list(range(effective_from, output_end))),
            "unchanged_prefix_slots": list(range(0, effective_from)),
            "reason": (
                "same_underlying_random_process_until_policy_change"
                if paired
                else "independent_random_policy"
            ),
            "random_policy": random_policy,
        }
        policy_recompute = max(0, output_end - checkpoint_slot)
        budget = (
            _budget_estimate(
                run,
                setting_index,
                recompute_slots=policy_recompute,
                output_slots=output_end - effective_from,
                checkpoint_used=False,
            )
            if run is not None
            else _session_budget(
                session,
                recompute_slots=policy_recompute,
                output_slots=output_end - effective_from,
                checkpoint_used=False,
            )
        )
        feasible = bool(budget["within_budget"])
        execution = "branch" if feasible else "reject"
        fallback_reason = None if feasible else "budget_exceeded"
        if feasible and checkpoint_status != "verified":
            fallback_reason = checkpoint_status
        policy_first_target: dict[str, Any] | None = None
        for target_name, setting in sorted(normalized_policy.get("controls", {}).items()):
            if "." not in target_name:
                continue
            target_inst, target_param = target_name.split(".", 1)
            policy_first_target = {
                "binding_id": f"policy:{target_name}",
                "channel": next(
                    (
                        str(b.get("channel"))
                        for b in signal_bindings
                        if str(b.get("physical_leaf")) == target_inst
                        and str(b.get("param")) == target_param
                    ),
                    None,
                ),
                "source_slot": effective_from,
                "target_slot": effective_from,
                "target": target_name,
                "target_instance": target_inst,
                "target_param": target_param,
                "controller_gain": float(setting.get("gain", 0.0)),
                "controller_offset": float(setting.get("offset", 0.0)),
                "effective_from_slot": effective_from,
                "note": "未来策略从生效槽起对随后生成的控制指令生效，不追溯已排队指令",
            }
            break
        return build(
            category="policy",
            operation="future_policy",
            effective_from_slot=effective_from,
            recomputed_from_slot=int(checkpoint_slot or 0),
            execution=execution,
            preview_kind="policy_branch",
            change_summary={
                "kind": "policy",
                "operation": "future_policy",
                "policy": normalized_policy,
                "effective_from_slot": effective_from,
                "model_effective_slot": effective_from,
                "recomputed_from_slot": int(checkpoint_slot or 0),
                "policy_version": normalized_policy.get("policy_version", ""),
                "random_policy": random_policy,
                "slot_range": [effective_from, output_end],
                "selection_range": [source.slot_start, source.slot_stop],
                "source_slot_range": [source.slot_start, source.slot_stop],
            },
            first_affected_slot=effective_from,
            first_affected_event=invalidation.start_event,
            first_affected_time_s=effective_from * period,
            model_effective_slot=effective_from,
            history_start_slot=checkpoint_slot,
            checkpoint_slot=checkpoint_slot,
            checkpoint_commit_id=checkpoint_commit,
            checkpoint_status=checkpoint_status,
            replay_prefix_range=replay_prefix,
            recompute_range=(effective_from, output_end),
            output_range=(effective_from, output_end),
            affected_channels=channel_names,
            affected_controls=tuple(
                {"target": target, **dict(setting)}
                for target, setting in normalized_policy.get("controls", {}).items()
            ),
            first_affected_control_target=policy_first_target,
            response_history={
                "required": False,
                "response_model_changed": False,
                "start_slot": checkpoint_slot,
                "lookback_slots": max(0, effective_from - int(checkpoint_slot or 0)),
                "compatible_checkpoint": checkpoint_status == "verified",
                "reason": "future_policy_branch",
            },
            requires_new_branch=True,
            pairing=pairing,
            random_policy=random_policy,
            budget=budget,
            fallback_reason=fallback_reason,
            feasible=feasible,
            invalidation=invalidation.to_dict(),
            diagnostics=tuple(diagnostics),
        )

    # -- design parameter / delay / topology / shared process ---------------
    if kind in {"parameter", "delay", "topology", "process"}:
        plan_obj = session.setting.plan
        change_obj: Change
        requires_new_experiment = True
        if kind == "parameter":
            instance = raw.get("instance")
            param = raw.get("param")
            if not isinstance(instance, str) or not isinstance(param, str):
                raise RecomputeError("invalid_change", "parameter 变更需要 instance 与 param")
            instance_events = [
                event for event in plan_obj.events if event.instance == instance
            ]
            if not instance_events:
                raise RecomputeError(
                    "unknown_instance",
                    f"设计中不存在实例 {instance!r}",
                    details={"instance": instance},
                )
            if not any(param in dict(event.params) for event in instance_events):
                raise RecomputeError(
                    "unknown_parameter",
                    f"实例 {instance!r} 没有参数 {param!r}",
                    details={
                        "instance": instance,
                        "param": param,
                        "available": sorted(
                            {
                                key
                                for event in instance_events
                                for key in dict(event.params)
                            }
                        ),
                    },
                )
            effective = _int(
                raw.get("effective_from_slot", raw.get("effective_slot", 0)) or 0,
                "effective_from_slot",
            )
            if effective >= int(total_slots):
                raise RecomputeError(
                    "invalid_change",
                    f"生效槽 {effective} 超出设置总槽数 {total_slots}"
                    f"（必须满足 0 <= 槽 < {total_slots}）",
                    details={"effective_from_slot": effective, "total_slots": int(total_slots)},
                )
            change_obj = Change(
                category="parameter",
                instance=instance,
                param=param,
                value=raw.get("value"),
                effective_slot=effective,
            )
        elif kind == "delay":
            instance = raw.get("instance")
            if not isinstance(instance, str):
                raise RecomputeError("invalid_change", "delay 变更需要 instance")
            change_obj = Change(
                category="delay",
                instance=instance,
                value=raw.get("value"),
                effective_slot=_int(
                    raw.get("effective_from_slot", raw.get("effective_slot", 0)) or 0,
                    "effective_from_slot",
                ),
            )
        elif kind == "topology":
            change_obj = Change(
                category="parameter",
                instance=str(raw.get("instance", "")),
                param=str(raw.get("param", "")),
                value=raw.get("value"),
                effective_slot=0,
                meta={"topology_changed": True},
            )
            # Topology changes always need a fresh full run.
            invalidation_dict: dict[str, Any] = {
                "start_slot": 0,
                "start_event": None,
                "affected_instances": [],
                "reason": "topology_changed",
                "full_recompute": True,
                "requires_reextraction": False,
                "topology_changed": True,
                "cache_layers": [],
            }
            budget = (
                _budget_estimate(
                    run,
                    setting_index,
                    recompute_slots=total_slots,
                    output_slots=total_slots,
                    checkpoint_used=False,
                )
                if run is not None
                else _session_budget(
                    session,
                    recompute_slots=total_slots,
                    output_slots=total_slots,
                    checkpoint_used=False,
                )
            )
            feasible = bool(budget["within_budget"])
            return build(
                category="topology",
                execution="full_recompute" if feasible else "reject",
                change_summary={"kind": "topology", "raw": _json_safe(raw)},
                first_affected_slot=0,
                first_affected_event=None,
                first_affected_time_s=0.0,
                history_start_slot=0,
                recompute_range=(0, total_slots),
                output_range=(0, total_slots),
                affected_channels=channel_names,
                requires_new_experiment=True,
                pairing={
                    "paired": False,
                    "paired_slots": [],
                    "unpaired_slots": list(range(0, total_slots)),
                    "reason": "topology_changed",
                },
                budget=budget,
                fallback_reason=None if feasible else "budget_exceeded",
                feasible=feasible,
                invalidation=invalidation_dict,
                diagnostics=(
                    {
                        "code": "topology_changed",
                        "message": "原分支不接受拓扑补丁，需新建独立实验并严格全量运行",
                    },
                ),
            )
        else:  # process / shared noise
            change_obj = Change(category="process", effective_slot=0)
        try:
            invalidation = compute_invalidation(plan_obj, change_obj, slots=total_slots)
        except IncrementalError as exc:
            raise RecomputeError(
                getattr(exc, "code", "incremental_invalid"),
                f"失效分析失败：{exc}",
                details={"kind": kind},
            ) from exc
        if kind == "parameter":
            # A frozen-design parameter edit creates a new derived experiment
            # that runs from slot 0 with the new design.  Preview must report
            # that full, unpaired execution and a complete budget instead of
            # claiming an incremental paired suffix.
            budget = (
                _budget_estimate(
                    run,
                    setting_index,
                    recompute_slots=total_slots,
                    output_slots=total_slots,
                    checkpoint_used=False,
                )
                if run is not None
                else _session_budget(
                    session,
                    recompute_slots=total_slots,
                    output_slots=total_slots,
                    checkpoint_used=False,
                )
            )
            feasible = bool(budget["within_budget"])
            diagnostics = [
                {
                    "code": "requires_new_experiment",
                    "message": "冻结设计不能中途改参数；新建带父来源的独立实验从槽 0 全量执行",
                },
                {
                    "code": "derived_experiment_full_recompute",
                    "message": "派生实验修改冻结设计参数，全部槽位重新执行，不做增量复用",
                },
            ]
            return build(
                category="parameter",
                execution="full_recompute" if feasible else "reject",
                change_summary={
                    "kind": "parameter",
                    "instance": raw.get("instance"),
                    "param": raw.get("param"),
                    "value": _json_safe(raw.get("value")),
                    "requested_effective_slot": effective,
                    "effective_from_slot": 0,
                },
                first_affected_slot=0,
                first_affected_event=invalidation.start_event,
                first_affected_time_s=0.0,
                model_effective_slot=0,
                history_start_slot=0,
                checkpoint_slot=None,
                checkpoint_commit_id=None,
                checkpoint_status="full_recompute",
                checkpoint_pending_ideal_slots=(),
                recompute_range=(0, total_slots),
                output_range=(0, total_slots),
                affected_channels=channel_names,
                requires_new_experiment=True,
                pairing={
                    "paired": False,
                    "paired_slots": [],
                    "unpaired_slots": list(range(0, total_slots)),
                    "reason": "derived_experiment_full_recompute",
                },
                budget=budget,
                fallback_reason=None if feasible else "budget_exceeded",
                feasible=feasible,
                invalidation=invalidation.to_dict(),
                diagnostics=tuple(diagnostics),
            )
        first_slot = invalidation.start_slot if invalidation.start_slot is not None else 0
        full = bool(invalidation.full_recompute)
        execution = "full_recompute" if full else "incremental"
        fallback_reason = invalidation.reason if full else None
        diagnostics = []
        if requires_new_experiment:
            diagnostics.append(
                {
                    "code": "requires_new_experiment",
                    "message": "冻结设计不能中途改参数或拓扑；新建带父来源的独立实验执行",
                }
            )
            if kind == "delay":
                diagnostics.append(
                    {
                        "code": "delay_queue_invalidated",
                        "message": "延时路由变化使在途队列与旧写入位置失效，不能沿用旧延时队列",
                    }
                )
            if kind == "process":
                diagnostics.append(
                    {
                        "code": "shared_process_invalidated",
                        "message": "共享噪声过程的串行历史失效，保留原分支并严格全量重算",
                    }
                )
        checkpoint = (
            _select_checkpoint(
                store,
                source,
                max_completed_slots=first_slot,
                setting=source.setting,
            )
            if first_slot > 0 and not full
            else {
                "commit_id": None,
                "completed_slots": None,
                "pending_ideal_slots": (),
                "diagnostics": [],
            }
        )
        diagnostics.extend(checkpoint["diagnostics"])
        recompute_n = (
            max(0, total_slots - (checkpoint["completed_slots"] or 0)) if not full else total_slots
        )
        checkpoint_used = not full and checkpoint["completed_slots"] is not None
        budget = (
            _budget_estimate(
                run,
                setting_index,
                recompute_slots=recompute_n,
                output_slots=total_slots - first_slot,
                checkpoint_used=checkpoint_used,
            )
            if run is not None
            else _session_budget(
                session,
                recompute_slots=recompute_n,
                output_slots=total_slots - first_slot,
                checkpoint_used=checkpoint_used,
            )
        )
        feasible = bool(budget["within_budget"])
        if not feasible:
            execution = "reject"
            fallback_reason = "budget_exceeded"
        return build(
            category=kind,
            execution=execution,
            change_summary={
                "kind": kind,
                "instance": raw.get("instance"),
                "param": raw.get("param"),
                "value": _json_safe(raw.get("value")),
                "effective_from_slot": first_slot,
            },
            first_affected_slot=first_slot,
            first_affected_event=invalidation.start_event,
            first_affected_time_s=first_slot * period,
            model_effective_slot=first_slot,
            history_start_slot=None if full else first_slot,
            checkpoint_slot=None if full else checkpoint["completed_slots"],
            checkpoint_commit_id=None if full else checkpoint["commit_id"],
            checkpoint_status="full_recompute"
            if full
            else ("verified" if checkpoint["commit_id"] else "none_before_first_affected"),
            checkpoint_pending_ideal_slots=checkpoint["pending_ideal_slots"],
            recompute_range=(first_slot if not full else 0, total_slots),
            output_range=(first_slot, total_slots),
            affected_channels=channel_names,
            requires_new_experiment=requires_new_experiment,
            pairing=(
                {
                    "paired": False,
                    "paired_slots": [],
                    "unpaired_slots": list(range(first_slot, total_slots)),
                    "reason": invalidation.reason,
                }
                if full
                else {
                    "paired": True,
                    "paired_slots": list(range(first_slot, total_slots)),
                    "unpaired_slots": [],
                    "unchanged_prefix_slots": list(range(0, first_slot)),
                    "reason": invalidation.reason,
                }
            ),
            budget=budget,
            fallback_reason=fallback_reason,
            feasible=feasible,
            invalidation=invalidation.to_dict(),
            diagnostics=tuple(diagnostics),
        )

    raise RecomputeError("unsupported_change_kind", f"不支持的重算类型 {kind!r}")


def _committed_ideal_samples(
    store: ExperimentStore,
    run: PreparedEngineeringRun,
    *,
    experiment_id: str,
    branch_id: str,
    commit_id: str,
    setting: str,
    repeat: int,
    up_to_slot: int,
) -> tuple[dict[int, dict[str, float]], int]:
    """Read frozen ideal homodyne samples for one setting, paged."""
    samples: dict[int, dict[str, float]] = {}
    cursor: str | None = None
    pages = 0
    conflicts: list[dict[str, Any]] = []
    while pages < 500:
        page = store.query_results(
            experiment_id,
            branch_id,
            commit_id=commit_id,
            setting=setting,
            kind="record",
            start_slot=0,
            end_slot=up_to_slot,
            limit=1000,
            cursor=cursor,
        )
        pages += 1
        for row in page["rows"]:
            if str(row.get("setting") or "") != setting:
                continue
            payload = row.get("payload") or {}
            if payload.get("op") != "homodyne":
                continue
            if "repeat" in payload and payload.get("repeat") is not None:
                raw_repeat = payload.get("repeat")
                if isinstance(raw_repeat, bool) or not isinstance(raw_repeat, int):
                    conflicts.append(
                        {"slot": int(payload.get("slot", -1)), "reason": "invalid_repeat"}
                    )
                    continue
                if int(raw_repeat) != int(repeat):
                    continue
            instance = str(payload.get("instance", ""))
            if instance not in run.channels:
                continue
            slot = int(payload.get("slot", -1))
            if slot < 0 or slot >= up_to_slot:
                continue
            value = payload.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                conflicts.append({"slot": slot, "channel": instance, "reason": "non_numeric"})
                continue
            number = float(value)
            if not math.isfinite(number):
                conflicts.append({"slot": slot, "channel": instance, "reason": "non_finite"})
                continue
            existing = samples.setdefault(slot, {}).get(instance)
            if existing is not None and abs(existing - number) > 1e-12:
                conflicts.append(
                    {
                        "slot": slot,
                        "channel": instance,
                        "reason": "conflicting_values",
                        "first": existing,
                        "second": number,
                    }
                )
                continue
            samples[slot][instance] = number
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    if pages >= 500 and page.get("has_more"):
        raise RecomputeError(
            "frozen_input_truncated",
            "已提交理想读数记录超过分页上限，无法确认冻结输入完整",
            details={"setting": setting, "pages": pages},
        )
    if conflicts:
        raise RecomputeError(
            "frozen_input_conflict",
            "已提交理想读数记录存在冲突或非有限值，不能作为冻结输入",
            details={"conflicts": conflicts[:5], "count": len(conflicts)},
        )
    return samples, pages


def _record_replay_samples(
    samples: dict[int, dict[str, float]],
    run: PreparedEngineeringRun,
    records: Any,
) -> None:
    for rec in records:
        if rec.get("op") != "homodyne":
            continue
        instance = str(rec.get("instance", ""))
        if instance not in run.channels:
            continue
        slot = int(rec.get("slot", -1))
        value = rec.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        number = float(value)
        if math.isfinite(number):
            samples.setdefault(slot, {})[instance] = number


def _replay_ideal_samples(
    store: ExperimentStore,
    run: PreparedEngineeringRun,
    *,
    experiment_id: str,
    branch_id: str,
    commit_id: str,
    setting: str,
    up_to_slot: int,
) -> dict[int, dict[str, float]]:
    """Strictly replay the deterministic optical session for one setting.

    Branch identity (control policy and random branch policy/tag) is applied
    at each fork boundary along the branch ancestry so independent/paired and
    policy branches replay their actual frozen samples rather than the main
    branch defaults.  When a fork boundary cannot be reconstructed exactly
    the replay fails explicitly instead of silently falling back.
    """
    import copy as _copy

    from cvsim.lab.experiment_branch import normalize_random_policy
    from cvsim.lab.experiment_session import advance, open_session
    from cvsim.tdm.policy import apply_policy_to_state
    from cvsim.tdm.processes import ProcessError, retarget_process_state

    names = [item.name for item in run.prepared.setting_runs]
    if setting not in names:
        raise RecomputeError(
            "unknown_setting",
            f"实验中没有设置 {setting!r}",
            details={"setting": setting, "settings": names},
        )
    target_index = names.index(setting)
    setting_run = run.prepared.setting_runs[target_index]
    if up_to_slot > int(setting_run.total_slots):
        raise RecomputeError(
            "beyond_committed_slots",
            f"设置 {setting!r} 只有 {setting_run.total_slots} 个槽，无法重放 {up_to_slot} 槽",
            details={"setting": setting, "total_slots": setting_run.total_slots},
        )
    # Collect the fork chain from root to the requested branch.
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    current_branch = store.get_branch(branch_id, experiment_id)
    session_at_head = store.load_committed(branch_id, commit_id)
    while True:
        meta = current_branch.get("metadata") or {}
        parent_branch = meta.get("parent_branch_id")
        if not parent_branch:
            break
        if current_branch["branch_id"] in seen:
            raise RecomputeError(
                "branch_identity_unverifiable",
                "分支祖先链存在循环，无法重建冻结输入",
                details={"branch_id": current_branch["branch_id"]},
            )
        seen.add(current_branch["branch_id"])
        chain.append(current_branch)
        try:
            current_branch = store.get_branch(str(parent_branch), experiment_id)
        except StoreError as exc:
            raise RecomputeError(
                "branch_identity_unverifiable",
                f"无法读取父分支 {parent_branch!r} 的元数据：{exc.message}",
                details={"branch_id": branch_id, "parent_branch_id": parent_branch},
            ) from exc
    chain.reverse()

    session = open_session(
        run,
        machine=getattr(session_at_head, "machine", None),
        start={"setting": target_index},
    )
    samples: dict[int, dict[str, float]] = {}
    cursor = 0

    def advance_to(target_slot: int) -> None:
        nonlocal session, cursor
        while cursor < target_slot:
            if session.phase in ("completed", "cancelled"):
                raise RecomputeError(
                    "branch_identity_unverifiable",
                    f"重放会话在槽 {cursor} 已结束，无法到达槽 {target_slot}",
                    details={"cursor": cursor, "target_slot": target_slot},
                )
            if session.settled:
                raise RecomputeError(
                    "branch_identity_unverifiable",
                    f"重放设置 {setting!r} 在槽 {cursor} 已结算",
                    details={"cursor": cursor, "target_slot": target_slot},
                )
            transition = advance(session)
            session = transition.session
            _record_replay_samples(samples, run, transition.records)
            cursor += 1

    for child in chain:
        meta = child.get("metadata") or {}
        parent_branch = str(meta.get("parent_branch_id"))
        parent_commit = meta.get("parent_commit_id")
        if not isinstance(parent_commit, str) or not parent_commit:
            raise RecomputeError(
                "branch_identity_unverifiable",
                "分支元数据缺少父提交，无法定位冻结输入切换边界",
                details={"branch_id": child["branch_id"]},
            )
        try:
            parent_session = store.load_committed(parent_branch, parent_commit)
        except StoreError as exc:
            raise RecomputeError(
                "branch_identity_unverifiable",
                f"无法读取父分支提交 {parent_commit!r}：{exc.message}",
                details={"branch_id": child["branch_id"], "parent_commit_id": parent_commit},
            ) from exc
        parent_names = [item.name for item in parent_session.prepared_effective.setting_runs]
        if parent_session.setting_name == setting:
            boundary = int(parent_session.completed_slots)
            if bool(parent_session.run_state.slot_open):
                raise RecomputeError(
                    "branch_identity_unverifiable",
                    "分支在槽内事件中途派生，无法按整槽边界重建冻结输入",
                    details={"branch_id": child["branch_id"], "boundary_slot": boundary},
                )
        elif setting in parent_names and parent_names.index(setting) < parent_names.index(
            parent_session.setting_name
        ):
            # Fork happened after the target setting had already finished; the
            # child only inherits the parent prefix and cannot alter it.
            boundary = int(setting_run.total_slots)
        elif setting in parent_names and parent_names.index(setting) > parent_names.index(
            parent_session.setting_name
        ):
            # Fork happened before the target setting started: identity applies
            # from its slot 0.
            boundary = 0
        else:
            raise RecomputeError(
                "branch_identity_unverifiable",
                f"无法确定分支 {child['branch_id']!r} 在设置 {setting!r} 的槽边界",
                details={
                    "branch_id": child["branch_id"],
                    "setting": setting,
                    "parent_setting": parent_session.setting_name,
                },
            )
        advance_to(min(boundary, up_to_slot))
        if boundary > up_to_slot:
            return samples
        try:
            random_kind, random_tag = normalize_random_policy(meta.get("random_policy", "same"))
        except Exception as exc:  # noqa: BLE001
            raise RecomputeError(
                "branch_identity_unverifiable",
                f"分支随机策略无效：{exc}",
                details={"branch_id": child["branch_id"]},
            ) from exc
        state = session.run_state.copy()
        policy = meta.get("policy")
        if policy is not None:
            try:
                state = apply_policy_to_state(state, _copy.deepcopy(dict(policy)))
            except PolicyError as exc:
                raise RecomputeError(
                    "branch_identity_unverifiable",
                    f"分支控制策略无效：{exc}",
                    details={"branch_id": child["branch_id"]},
                ) from exc
        stored_tag = meta.get("random_tag")
        tag = (
            random_tag
            or (str(stored_tag) if stored_tag else str(child["branch_id"]))
        )
        state.random_policy = random_kind
        state.random_tag = tag
        try:
            if state.process_state is not None:
                state.process_state = retarget_process_state(
                    state.process_state,
                    branch_policy=random_kind,
                    branch_tag=tag if random_kind == "independent" else None,
                )
        except (ProcessError, TypeError, ValueError) as exc:
            raise RecomputeError(
                "branch_identity_unverifiable",
                f"无法重建分支过程状态：{exc}",
                details={"branch_id": child["branch_id"]},
            ) from exc
        session = replace(
            session,
            run_state=state,
            identity=session.identity + f":fork:{child['branch_id']}",
        )
    advance_to(up_to_slot)
    return samples


def _ideal_samples_by_slot(
    store: ExperimentStore,
    run: PreparedEngineeringRun,
    *,
    plan: RecomputePlan,
    up_to_slot: int,
    session: Any,
) -> tuple[dict[int, dict[str, float]], dict[str, Any]]:
    started = time.perf_counter()
    setting_index = next(
        (
            index
            for index, item in enumerate(run.prepared.setting_runs)
            if item.name == plan.setting
        ),
        None,
    )
    if setting_index is None:
        raise RecomputeError(
            "unknown_setting",
            f"实验中没有设置 {plan.setting!r}",
            details={
                "setting": plan.setting,
                "settings": [item.name for item in run.prepared.setting_runs],
            },
        )
    configured_repeat = int(run.prepared.setting_runs[setting_index].config.repeat)
    committed, pages = _committed_ideal_samples(
        store,
        run,
        experiment_id=plan.experiment_id,
        branch_id=plan.branch_id,
        commit_id=plan.commit_id,
        setting=plan.setting,
        repeat=configured_repeat,
        up_to_slot=up_to_slot,
    )
    committed_ms = (time.perf_counter() - started) * 1000.0
    replay_started = time.perf_counter()
    replay = _replay_ideal_samples(
        store,
        run,
        experiment_id=plan.experiment_id,
        branch_id=plan.branch_id,
        commit_id=plan.commit_id,
        setting=plan.setting,
        up_to_slot=up_to_slot,
    )
    replay_ms = (time.perf_counter() - replay_started) * 1000.0
    validation_ms = (time.perf_counter() - started) * 1000.0
    # Cross-validate committed records against strict replay for every slot
    # that the recompute will touch.
    required_slots = range(0, up_to_slot)
    channel_ids = sorted(run.channels)
    for slot in required_slots:
        for cid in channel_ids:
            r_value = replay.get(slot, {}).get(cid)
            c_value = committed.get(slot, {}).get(cid)
            if r_value is not None and c_value is not None and abs(r_value - c_value) > 1e-12:
                raise RecomputeError(
                    "frozen_input_mismatch",
                    f"槽 {slot} 接收链 {cid} 的已存理想读数与严格重放不一致",
                    details={
                        "slot": slot,
                        "channel": cid,
                        "recorded": c_value,
                        "replayed": r_value,
                    },
                )
    merged: dict[int, dict[str, float]] = {}
    for slot in required_slots:
        values: dict[str, float] = {}
        for cid in channel_ids:
            value = replay.get(slot, {}).get(cid)
            if value is None:
                value = committed.get(slot, {}).get(cid)
            if value is None:
                if slot < up_to_slot:
                    raise RecomputeError(
                        "missing_frozen_inputs",
                        f"槽 {slot} 接收链 {cid} 缺少冻结理想样本，无法重建波形",
                        details={"slot": slot, "channel": cid},
                    )
                continue
            values[cid] = float(value)
        merged[slot] = values
    meta = {
        "record_pages": pages,
        "record_slots": len(committed),
        "replay_slots": len(replay),
        "optical_replay_slots": int(up_to_slot),
        "committed_read_ms": committed_ms,
        "optical_replay_ms": replay_ms,
        "verified_by_replay": True,
        "replay_check_ms": validation_ms,
    }
    return merged, meta


def _query_plan_results(
    store: ExperimentStore,
    plan: RecomputePlan,
    *,
    kind: str,
    detector: str | None = None,
    start_slot: int | None = None,
    end_slot: int | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(1000):
        page = store.query_results(
            plan.experiment_id,
            plan.branch_id,
            commit_id=plan.commit_id,
            setting=plan.setting,
            kind=kind,
            device=detector,
            start_slot=start_slot,
            end_slot=end_slot,
            limit=1000,
            cursor=cursor,
        )
        rows.extend(page.get("rows") or [])
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    return rows


def _pending_payload(items: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items or ():
        if is_dataclass(item) and not isinstance(item, type):
            raw = asdict(item)
        elif isinstance(item, Mapping):
            raw = dict(item)
        elif hasattr(item, "to_dict"):
            raw = item.to_dict()
        else:
            raw = dict(vars(item))
        out.append(cast(dict[str, Any], _json_safe(raw)))
    return out


def _phase_record(frozen: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(frozen, Mapping):
        return None
    return {
        "slot": int(frozen.get("slot", -1)),
        "phase_increments": {
            str(k): float(v)
            for k, v in dict(frozen.get("phase_increments", {}) or {}).items()
        },
        "lo_phases": {
            str(k): float(v) for k, v in dict(frozen.get("lo_phases", {}) or {}).items()
        },
        "applied_control_ids": list(frozen.get("applied_control_ids", []) or []),
        "overridden_control_ids": list(frozen.get("overridden_control_ids", []) or []),
    }


def _first_phase_difference(
    target_phases: Mapping[str, Mapping[str, Any]],
    original_phases: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any] | None:
    for slot in sorted(set(target_phases) & set(original_phases), key=lambda x: int(x)):
        new = target_phases[slot]
        old = original_phases[slot]
        new_inc = dict(new.get("phase_increments", {}) or {})
        old_inc = dict(old.get("phase_increments", {}) or {})
        keys = sorted(set(new_inc) | set(old_inc))
        diffs: dict[str, dict[str, Any]] = {}
        for key in keys:
            old_value = float(old_inc.get(key, 0.0))
            new_value = float(new_inc.get(key, 0.0))
            delta = new_value - old_value
            if abs(delta) > 1e-12:
                diffs[str(key)] = {
                    "original": old_value,
                    "new": new_value,
                    "difference": delta,
                }
        if diffs:
            first_target = next(iter(diffs))
            return {
                "slot": int(slot),
                "time_s": None,
                "target": first_target,
                "original": diffs[first_target]["original"],
                "new": diffs[first_target]["new"],
                "difference": diffs[first_target]["difference"],
                "by_target": diffs,
                "target_phase": copy.deepcopy(dict(new)),
                "original_phase": copy.deepcopy(dict(old)),
            }
    return None


def _control_issue_slot(item: Mapping[str, Any], period_s: float) -> int | None:
    raw = item.get("issuance_slot")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    available = item.get("available_s")
    if (
        isinstance(available, (int, float))
        and not isinstance(available, bool)
        and math.isfinite(float(available))
        and period_s > 0.0
    ):
        # Boundary delivery happens at the first slot boundary at/after the
        # window becomes available.
        return int(math.ceil(float(available) / period_s - 1e-9))
    return None


def _collect_control_instructions(
    entries: Sequence[Any] | None, *, period_s: float
) -> dict[tuple[Any, ...], dict[str, Any]]:
    """Align issued instructions by source event identity and binding.

    Event hashes include branch/session fingerprints, so alignment uses the
    semantic source identity (channel, source slot, window name, source device)
    plus binding; ``window_control_scheduled`` and ``window_control_applied``
    entries for one control are merged and counted once.  Instructions
    superseded at the same boundary (``window_control_overridden``) never took
    effect and are excluded instead of being reported as in-flight commands.
    """

    items = [item for item in (entries or ()) if isinstance(item, Mapping)]
    applied_ids: set[str] = set()
    overridden_ids: set[str] = set()
    for item in items:
        kind = str(item.get("kind", ""))
        control_id = item.get("control_id") or item.get("id")
        if control_id is None:
            continue
        if kind == "window_control_applied":
            applied_ids.add(str(control_id))
        elif kind == "window_control_overridden":
            overridden_ids.add(str(control_id))
    collected: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in items:
        kind = str(item.get("kind", ""))
        if kind == "window_control_overridden":
            continue
        binding_id = item.get("binding_id")
        if not binding_id:
            continue
        control_id = item.get("control_id") or item.get("id")
        control_id_str = None if control_id is None else str(control_id)
        if (
            control_id_str is not None
            and control_id_str in overridden_ids
            and control_id_str not in applied_ids
        ):
            continue
        key = (
            str(binding_id),
            str(item.get("source_channel", "")),
            int(item.get("source_slot", 0) or 0),
            str(item.get("window_name", "")),
            str(item.get("window_source_device") or ""),
        )
        if (
            control_id_str is not None and control_id_str in applied_ids
        ) or kind == "window_control_applied":
            is_applied = True
        else:
            is_applied = bool(collected.get(key, {}).get("applied", False))
        record = collected.setdefault(key, {})
        record.update(
            {
                "binding_id": str(binding_id),
                "source_event_id": (
                    None
                    if item.get("source_event_id") is None
                    else str(item.get("source_event_id"))
                ),
                "control_id": control_id_str,
                "source_slot": int(item.get("source_slot", 0) or 0),
                "source_channel": item.get("source_channel"),
                "window_name": item.get("window_name"),
                "window_source_device": item.get("window_source_device"),
                "value": float(item.get("value", 0.0) or 0.0),
                "gain": float(item.get("gain", 0.0) or 0.0),
                "offset": float(item.get("offset", 0.0) or 0.0),
                "target_instance": str(item.get("target_instance", "")),
                "target_param": str(item.get("target_param", "")),
                "target": f"{item.get('target_instance', '')}.{item.get('target_param', '')}",
                "target_slot": int(item.get("target_slot", 0) or 0),
                "available_s": float(item.get("available_s", 0.0) or 0.0),
                "delivered_s": float(item.get("delivered_s", 0.0) or 0.0),
                "earliest_effective_s": float(
                    item.get("earliest_effective_s", 0.0) or 0.0
                ),
                "compute_delay_s": float(item.get("compute_delay_s", 0.0) or 0.0),
                "driver_delay_s": float(item.get("driver_delay_s", 0.0) or 0.0),
                "control_delay_s": float(item.get("control_delay_s", 0.0) or 0.0),
                "issuance_slot": _control_issue_slot(item, period_s),
                "applied": is_applied,
            }
        )
        if control_id_str is not None and control_id_str in applied_ids:
            record["applied"] = True
    return collected


def _first_control_difference(
    target_controls: Mapping[tuple[Any, ...], Mapping[str, Any]],
    original_controls: Mapping[tuple[Any, ...], Mapping[str, Any]],
    *,
    total_slots: int,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Compare issued instructions by source event and binding."""

    diffs: list[dict[str, Any]] = []
    numeric_fields = {"value", "compute_delay_s", "driver_delay_s", "control_delay_s"}
    compare_fields = (
        "value",
        "target_instance",
        "target_param",
        "target_slot",
        "issuance_slot",
        "compute_delay_s",
        "driver_delay_s",
        "control_delay_s",
    )
    for key in sorted(set(target_controls) | set(original_controls)):
        old = original_controls.get(key)
        new = target_controls.get(key)
        if old is None and new is None:
            continue
        if old is None:
            change = "added"
            basis = new
            changed_fields: dict[str, Any] = {}
        elif new is None:
            change = "removed"
            basis = old
            changed_fields = {}
        else:
            changed_fields = {}
            for field in compare_fields:
                old_value = old.get(field)
                new_value = new.get(field)
                if field in numeric_fields:
                    if old_value is None or new_value is None:
                        changed = old_value != new_value
                    else:
                        changed = not math.isclose(
                            float(old_value),
                            float(new_value),
                            rel_tol=1e-12,
                            abs_tol=1e-15,
                        )
                elif isinstance(old_value, float) or isinstance(new_value, float):
                    changed = not math.isclose(
                        float(old_value or 0.0),
                        float(new_value or 0.0),
                        rel_tol=1e-12,
                        abs_tol=1e-15,
                    )
                else:
                    changed = old_value != new_value
                if changed:
                    changed_fields[field] = {
                        "original": old_value,
                        "new": new_value,
                    }
            if not changed_fields:
                continue
            change = "changed"
            basis = new
        assert basis is not None
        old_value = None if old is None else float(old.get("value", 0.0))
        new_value = None if new is None else float(new.get("value", 0.0))
        diffs.append(
            {
                "slot": basis.get("issuance_slot"),
                "issuance_slot": basis.get("issuance_slot"),
                "source_slot": int(basis.get("source_slot", 0) or 0),
                "available_s": float(basis.get("available_s", 0.0) or 0.0),
                "target_slot": int(basis.get("target_slot", 0) or 0),
                "target": basis.get("target"),
                "target_instance": basis.get("target_instance"),
                "target_param": basis.get("target_param"),
                "binding_id": basis.get("binding_id"),
                "source_event_id": basis.get("source_event_id"),
                "change": change,
                "original": old_value,
                "new": new_value,
                "difference": (
                    None
                    if old_value is None or new_value is None
                    else new_value - old_value
                ),
                "changed_fields": changed_fields,
                "applied": bool(basis.get("applied", False)),
                "still_in_flight": bool(
                    not basis.get("applied", False)
                    or int(basis.get("target_slot", 0) or 0) >= int(total_slots)
                ),
                "schedule": {
                    "issuance_slot": basis.get("issuance_slot"),
                    "target_slot": basis.get("target_slot"),
                    "compute_delay_s": basis.get("compute_delay_s"),
                    "driver_delay_s": basis.get("driver_delay_s"),
                    "control_delay_s": basis.get("control_delay_s"),
                },
                "original_instruction": copy.deepcopy(dict(old)) if old else None,
                "new_instruction": copy.deepcopy(dict(new)) if new else None,
            }
        )
    if not diffs:
        return None, []
    diffs.sort(
        key=lambda item: (
            item["issuance_slot"] if item["issuance_slot"] is not None else 10**9,
            item["source_slot"],
            item["target_slot"],
            str(item["binding_id"]),
        )
    )
    first = copy.deepcopy(diffs[0])
    first["counts"] = {
        "total": len(diffs),
        "added": sum(1 for item in diffs if item["change"] == "added"),
        "removed": sum(1 for item in diffs if item["change"] == "removed"),
        "changed": sum(1 for item in diffs if item["change"] == "changed"),
        "still_in_flight": sum(1 for item in diffs if item["still_in_flight"]),
    }
    return first, diffs


def _session_repeat(sess: Any) -> int:
    config = getattr(getattr(sess, "setting", None), "config", None)
    raw = getattr(config, "repeat", None)
    if isinstance(raw, bool) or raw is None:
        return -1
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1


def _capture_report_snapshot(sess: Any) -> dict[str, Any]:
    eng_state = getattr(sess, "engineering_state", None)
    return {
        "run_state": sess.run_state,
        "engineering_state": (
            eng_state.copy()
            if eng_state is not None and hasattr(eng_state, "copy")
            else eng_state
        ),
        "phase": str(sess.phase),
        "setting": str(sess.setting_name),
        "repeat": _session_repeat(sess),
        "completed_slots": int(sess.completed_slots),
        "settled": bool(sess.settled),
        "finalized": bool(sess.finalized),
        "total_slots": int(sess.total_slots),
    }


def _snapshot_matches(snapshot: Mapping[str, Any] | None, setting: str, repeat: int) -> bool:
    return (
        snapshot is not None
        and str(snapshot.get("setting")) == str(setting)
        and int(snapshot.get("repeat", -1)) == int(repeat)
    )


def _recover_lineage_report_snapshot(
    store: ExperimentStore,
    experiment_id: str,
    branch_key: str,
    report_setting: str,
    query_repeat: int,
) -> dict[str, Any]:
    """Recover a strictly validated settled report snapshot from branch lineage."""

    try:
        target_lineage = store.resolve_lineage(experiment_id, branch_key)
    except TdmError as exc:
        raise RecomputeError(
            "derived_recovery_failed",
            f"无法读取分支历史以恢复报告状态：{getattr(exc, 'message', str(exc))}",
            details={"experiment_id": experiment_id, "branch_id": branch_key},
        ) from exc
    candidates = [
        item
        for item in target_lineage.get("lineage") or []
        if str((item.get("session_summary") or {}).get("setting")) == report_setting
    ]
    candidates.sort(key=lambda item: int(item.get("version", 0)))
    if not candidates:
        raise RecomputeError(
            "report_snapshot_unavailable",
            f"分支历史中没有设置 {report_setting!r} 的报告快照，拒绝生成成功报告",
            details={
                "experiment_id": experiment_id,
                "branch_id": branch_key,
                "setting": report_setting,
                "repeat": int(query_repeat),
            },
        )
    for item in reversed(candidates):
        try:
            cp_session = store.load_committed(branch_key, item["commit_id"])
        except TdmError as exc:
            raise RecomputeError(
                "derived_recovery_failed",
                f"无法加载报告历史提交：{getattr(exc, 'message', str(exc))}",
                details={
                    "experiment_id": experiment_id,
                    "branch_id": branch_key,
                    "commit_id": item.get("commit_id"),
                },
            ) from exc
        actual_setting = str(cp_session.setting_name)
        if actual_setting != report_setting:
            raise RecomputeError(
                "report_snapshot_mismatch",
                "报告历史提交的设置与请求不一致，拒绝生成成功报告",
                details={
                    "experiment_id": experiment_id,
                    "branch_id": branch_key,
                    "commit_id": item.get("commit_id"),
                    "expected_setting": report_setting,
                    "actual_setting": actual_setting,
                },
            )
        actual_repeat = _session_repeat(cp_session)
        if actual_repeat != int(query_repeat):
            raise RecomputeError(
                "report_snapshot_mismatch",
                "报告历史提交的重复轮次与请求不一致，拒绝生成成功报告",
                details={
                    "experiment_id": experiment_id,
                    "branch_id": branch_key,
                    "commit_id": item.get("commit_id"),
                    "setting": report_setting,
                    "expected_repeat": int(query_repeat),
                    "actual_repeat": actual_repeat,
                },
            )
        if int(cp_session.completed_slots) >= int(cp_session.total_slots) or cp_session.settled:
            return _capture_report_snapshot(cp_session)
    raise RecomputeError(
        "report_snapshot_unavailable",
        f"设置 {report_setting!r} 在分支历史中没有已结算的报告快照，拒绝生成成功报告",
        details={
            "experiment_id": experiment_id,
            "branch_id": branch_key,
            "setting": report_setting,
            "repeat": int(query_repeat),
        },
    )


def _recovery_values_match(actual: Any, expected: Any, *, tol: float = 1e-12) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return isinstance(actual, bool) and isinstance(expected, bool) and actual == expected
    if isinstance(actual, int) and isinstance(expected, int):
        return actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return math.isclose(float(actual), float(expected), rel_tol=tol, abs_tol=tol)
    if isinstance(actual, Mapping) and isinstance(expected, Mapping):
        return set(actual) == set(expected) and all(
            _recovery_values_match(actual[key], expected[key], tol=tol)
            for key in expected
        )
    if isinstance(actual, (list, tuple)) and isinstance(expected, (list, tuple)):
        return len(actual) == len(expected) and all(
            _recovery_values_match(a, b, tol=tol)
            for a, b in zip(actual, expected, strict=True)
        )
    return bool(actual == expected)


def _recovery_rows_match(
    actual_rows: Sequence[tuple[Any, Any, Any]],
    expected_rows: Sequence[tuple[str, str, Any]],
) -> bool:
    if len(actual_rows) != len(expected_rows):
        return False
    for actual_row, expected_row in zip(actual_rows, expected_rows, strict=True):
        actual_kind, actual_setting, actual_payload = actual_row
        expected_kind, expected_setting, expected_payload = expected_row
        if actual_kind != expected_kind or str(actual_setting) != str(expected_setting):
            return False
        actual_safe = _json_safe(actual_payload)
        expected_safe = _json_safe(expected_payload)
        if actual_kind == "moment":
            if not _recovery_values_match(actual_safe, expected_safe):
                return False
        elif actual_safe != expected_safe:
            return False
    return True


def recompute_feedback_session(
    store: ExperimentStore,
    plan: RecomputePlan,
    *,
    command_id: str | None = None,
    digest: str | None = None,
    experiment_id: str | None = None,
    branch_name: str | None = None,
) -> AnalysisReport:
    """Execute a closed-loop feedback recompute plan with normal sessions.

    Policy changes fork a child branch from the parent commit and continue
    with the ordinary session advance.  Frozen engineering configuration
    changes build a parent-linked derived experiment with rebuilt fingerprints
    and calibration, then run a fresh session from slot 0 so later optical
    samples/windows/controls are genuinely regenerated (never replayed from
    the old branch's fixed ideal samples).
    """

    if not isinstance(store, ExperimentStore):
        raise RecomputeError("invalid_request", "store 必须是 ExperimentStore")
    if not isinstance(plan, RecomputePlan):
        raise RecomputeError("invalid_request", "plan 必须是 RecomputePlan")
    feedback_kinds = {"policy", "window", "readout", "control_delay", "control_gain"}
    if plan.category not in feedback_kinds and not plan.requires_feedback_recompute:
        raise RecomputeError(
            "not_feedback_recompute",
            f"recompute_feedback_session 只处理闭环反馈重算，当前类别为 {plan.category!r}",
        )
    if plan.category == "noop" and plan.preview_kind == "original_record":
        raise RecomputeError(
            "recompute_not_executable",
            "原配置未发生有效变化，无需闭环重算",
        )
    if not plan.feasible or plan.execution == "reject":
        raise RecomputeError(
            plan.fallback_reason or "recompute_rejected",
            "重算预览判定不可行，拒绝执行并保留原实验",
            details={"plan": plan.to_dict()},
        )
    from cvsim.lab.experiment_branch import BranchError, fork_branch
    from cvsim.lab.experiment_session import (
        SessionError,
        advance,
        finish_session,
        open_session,
        resume_session,
    )

    started = time.perf_counter()
    parent_run = store.get_engineering_prepared(plan.experiment_id)
    parent_prepared = store.get_prepared(plan.experiment_id)
    if parent_run is None:
        raise RecomputeError(
            "engineering_experiment_required",
            "闭环重算需要工程接收链配置的实验",
        )
    parent_meta = {
        "experiment_id": plan.experiment_id,
        "branch": plan.branch,
        "branch_id": plan.branch_id,
        "commit_id": plan.commit_id,
        "commit_version": plan.commit_version,
    }
    plan_dig = plan_digest(plan)
    derived_info: dict[str, Any] | None = None
    branch_info: dict[str, Any] | None = None
    new_experiment_id: str | None = None
    target_run = parent_run
    target_prepared = parent_prepared
    target_experiment_id = plan.experiment_id
    target_branch_key = plan.branch_id
    head_commit: str | None = None
    head_version = 0
    target_session: Any
    if plan.category == "policy":
        policy_summary = plan.change_summary.get("policy")
        if not isinstance(policy_summary, Mapping):
            raise RecomputeError("invalid_plan", "策略计划缺少规范化策略内容")
        effective_from_raw = plan.change_summary.get(
            "effective_from_slot", policy_summary.get("effective_from_slot", 0)
        )
        effective_from = int(
            cast(Any, effective_from_raw if effective_from_raw is not None else 0)
        )
        controls = {
            str(target): {
                "gain": float(dict(setting).get("gain", 0.0)),
                "offset": float(dict(setting).get("offset", 0.0)),
            }
            for target, setting in dict(policy_summary.get("controls", {}) or {}).items()
        }
        policy_patch: dict[str, Any] = {
            "controls": controls,
            "effective_from_slot": effective_from,
        }
        if policy_summary.get("policy_version"):
            policy_patch["version"] = policy_summary["policy_version"]
        random_policy = str(
            plan.change_summary.get("random_policy", plan.random_policy or "same")
        )
        branch_name_req = branch_name or f"feedback-{plan.change_digest[:12]}"
        existing_branch = next(
            (
                item
                for item in store.list_branches(plan.experiment_id)
                if item.get("branch") == branch_name_req
            ),
            None,
        )
        metadata = {
            "source_command_id": command_id,
            "request_digest": digest,
            "recompute_plan_digest": plan_dig,
            "recompute_category": plan.category,
            "recompute_operation": plan.operation,
            "recompute_execution": plan.execution,
            "parent": parent_meta,
            "parent_experiment_id": plan.experiment_id,
            "parent_branch": plan.branch,
            "parent_commit_id": plan.commit_id,
            "parent_commit_version": plan.commit_version,
            "change": plan.change_summary,
            "change_digest": plan.change_digest,
            "fallback_reason": plan.fallback_reason,
            "checkpoint_slot": plan.checkpoint_slot,
            "history_start_slot": plan.history_start_slot,
            "model_effective_slot": plan.model_effective_slot,
            "first_affected_slot": plan.first_affected_slot,
            "first_affected_control_target": copy.deepcopy(
                plan.first_affected_control_target
            ),
            "response_history": copy.deepcopy(plan.response_history),
            "pairing": copy.deepcopy(plan.pairing),
            "random_policy": random_policy,
        }
        if existing_branch is None:
            try:
                head = fork_branch(
                    {
                        "experiment_id": plan.experiment_id,
                        "branch_id": plan.branch_id,
                        "commit_id": plan.commit_id,
                    },
                    policy_patch=policy_patch,
                    random_policy=random_policy,
                    store=store,
                    branch_name=branch_name_req,
                    metadata=metadata,
                )
            except BranchError as exc:
                raise RecomputeError(exc.code, exc.message, details=exc.details) from exc
            target_branch_key = head.branch_id
            head_commit = head.commit_id
            head_version = int(head.version)
            branch_info = {
                "experiment_id": plan.experiment_id,
                "branch_id": head.branch_id,
                "branch": head.branch,
                "parent_branch_id": plan.branch_id,
                "parent_commit_id": plan.commit_id,
                "start_commit_id": head.start_commit_id,
                "fork_commit_id": head.commit_id,
                "commit_id": head.commit_id,
                "version": head.version,
                "policy": copy.deepcopy(head.policy),
                "policy_version": head.policy_version,
                "random_policy": head.random_policy,
                "metadata": copy.deepcopy(head.metadata),
            }
        else:
            bmeta = dict(existing_branch.get("metadata") or {})
            if (
                bmeta.get("parent_commit_id") != plan.commit_id
                or bmeta.get("recompute_plan_digest") != plan_dig
                or (
                    command_id is not None
                    and bmeta.get("source_command_id") not in (None, command_id)
                )
            ):
                raise RecomputeError(
                    "branch_conflict",
                    f"分支 {branch_name_req!r} 已存在但来源与本次策略重算不一致",
                    details={"branch": branch_name_req},
                )
            target_branch_key = existing_branch["branch_id"]
            head_commit = existing_branch.get("commit_id")
            head_version = int(existing_branch.get("version", 0) or 0)
            branch_info = {
                "experiment_id": plan.experiment_id,
                "branch_id": target_branch_key,
                "branch": existing_branch.get("branch"),
                "parent_branch_id": existing_branch.get("parent_branch_id"),
                "parent_commit_id": existing_branch.get("fork_commit_id"),
                "commit_id": head_commit,
                "version": head_version,
                "policy": copy.deepcopy(bmeta.get("policy")),
                "policy_version": bmeta.get("policy_version"),
                "random_policy": bmeta.get("random_policy"),
                "metadata": bmeta,
            }
        target_experiment_id = plan.experiment_id
        if head_commit is None:
            raise RecomputeError("branch_missing_head", "策略子分支没有可加载的提交")
        target_session = store.load_committed(target_branch_key, head_commit)
    else:
        if plan.category not in {"window", "readout", "control_delay", "control_gain"}:
            raise RecomputeError(
                "unsupported_feedback_combination",
                f"不支持的闭环重算类别 {plan.category!r}",
            )
        raw_change_source = plan.change_summary.get("raw")
        raw_change: dict[str, Any] = (
            dict(raw_change_source)
            if isinstance(raw_change_source, Mapping)
            else {}
        )
        raw_change.pop("raw", None)
        for alias_key in ("type", "category", "change_kind"):
            raw_change.pop(alias_key, None)
        raw_change["kind"] = plan.category
        raw_change["operation"] = plan.operation or _operation_for_kind(plan.category)
        new_id = experiment_id or f"{plan.experiment_id}~fb~{plan.change_digest[:12]}"
        if "/" in new_id:
            raise RecomputeError("invalid_request", "派生 experiment_id 不能含斜杠")
        existing_exp = store.get_experiment(new_id)
        variant_meta: dict[str, Any] = {}
        if existing_exp is None:
            from cvsim.lab.engineering_local import build_feedback_run_variant

            try:
                variant, variant_meta = build_feedback_run_variant(
                    parent_run,
                    parent_prepared,
                    raw_change,
                    change=dict(raw_change, kind=plan.category),
                )
            except LocalRefinementError as exc:
                raise RecomputeError(
                    exc.code, f"冻结工程配置变更准备失败：{exc}", details=exc.details
                ) from exc
            metadata = {
                "parent": parent_meta,
                "parent_experiment_id": plan.experiment_id,
                "parent_branch": plan.branch,
                "parent_branch_id": plan.branch_id,
                "parent_commit_id": plan.commit_id,
                "parent_commit_version": plan.commit_version,
                "source_command_id": command_id,
                "request_digest": digest,
                "recompute_plan_digest": plan_dig,
                "change": plan.change_summary,
                "change_digest": plan.change_digest,
                "recompute_category": plan.category,
                "recompute_operation": plan.operation,
                "recompute_execution": "feedback_resim",
                "fallback_reason": plan.fallback_reason,
                "variant": copy.deepcopy(variant_meta),
                "first_affected_control_target": copy.deepcopy(
                    plan.first_affected_control_target
                ),
                "response_history": copy.deepcopy(plan.response_history),
                "pairing": copy.deepcopy(plan.pairing),
                "derived_from_closed_loop_recompute": True,
            }
            try:
                store.create_experiment(
                    new_id,
                    variant,
                    engineering_run=variant,
                    metadata=metadata,
                )
            except StoreError as exc:
                if exc.code != "experiment_exists":
                    raise RecomputeError(exc.code, exc.message, details=exc.details) from exc
                existing_exp = store.get_experiment(new_id)
            else:
                existing_exp = store.get_experiment(new_id)
        else:
            emeta = dict(existing_exp.get("metadata") or {})
            if (
                emeta.get("parent_commit_id") != plan.commit_id
                or emeta.get("change_digest") != plan.change_digest
                or (
                    command_id is not None
                    and emeta.get("source_command_id") not in (None, command_id)
                )
            ):
                raise RecomputeError(
                    "experiment_conflict",
                    f"派生实验 {new_id!r} 已存在但来源与本次闭环重算不一致",
                    details={"experiment_id": new_id},
                )
            variant_meta = dict(emeta.get("variant") or {})
        variant_run = store.get_engineering_prepared(new_id)
        if variant_run is None:
            raise RecomputeError(
                "derived_experiment_unavailable",
                f"派生实验 {new_id!r} 缺少冻结工程配置",
            )
        new_experiment_id = new_id
        target_experiment_id = new_id
        target_run = variant_run
        target_prepared = variant_run.prepared
        variant_signal_plan = getattr(variant_run, "signal_plan", None)
        derived_info = {
            "experiment_id": new_id,
            "variant": copy.deepcopy(variant_meta),
            "engineering_fingerprint": str(variant_run.engineering_fingerprint),
            "prepared_fingerprint": str(variant_run.prepared.fingerprint),
            "engineering_identity": str(variant_run.identity),
            "signal_plan_fingerprint": (
                str(variant_signal_plan.fingerprint)
                if variant_signal_plan is not None
                else None
            ),
            "parent": copy.deepcopy(parent_meta),
            "calibration_rebuilt": True,
            "reconstructed_from_parent_checkpoint": False,
        }
        main_branch = store.get_branch("main", new_id)
        target_branch_key = main_branch["branch_id"]
        head_commit = main_branch.get("commit_id")
        head_version = int(main_branch.get("version", 0) or 0)
        if head_commit is None:
            target_session = open_session(variant_run)
        else:
            target_session = store.load_committed(target_branch_key, head_commit)

    # -- advance the target session through the ordinary session path ------
    if getattr(target_session, "phase", None) == "paused":
        target_session = resume_session(target_session).session
    recompute_start_slot = int(target_session.completed_slots)
    target_setting = plan.setting
    report_setting = str(plan.setting)
    setting_names = [
        str(item.name) for item in target_session.prepared_effective.setting_runs
    ]
    if report_setting not in setting_names:
        raise RecomputeError(
            "unknown_setting",
            f"实验中没有设置 {report_setting!r}",
            details={"setting": report_setting, "settings": setting_names},
        )
    setting_repeat_by_name = {
        str(item.name): int(getattr(item.config, "repeat", 0))
        for item in target_session.prepared_effective.setting_runs
    }
    query_repeat = int(setting_repeat_by_name[report_setting])
    last_setting_name = setting_names[-1]
    original_repeat_map = {
        str(item.name): int(getattr(item.config, "repeat", 0))
        for item in parent_run.prepared.setting_runs
    }
    original_repeat = int(original_repeat_map.get(report_setting, 0))

    report_snapshot: dict[str, Any] | None = None
    target_period = float(
        target_run.channels[target_run.primary].run_plan.slot_period_s
    )
    target_total_slots = int(target_session.total_slots)

    def _new_trace_accumulator() -> dict[str, Any]:
        return {
            "trace_records": [],
            "eng_records": [],
            "target_windows_by_slot": {},
            "target_phase_by_slot": {},
            "delivered_windows": [],
            "window_controls": [],
            "control_events": [],
            "visible_payload": None,
            "slot_progress": [],
        }

    def _accumulate_transition(
        acc: dict[str, Any],
        transition: Any,
        session_after: Any,
        step_setting: str,
        step_repeat: int,
        capture_step: bool,
    ) -> None:
        slot = int(
            transition.slot
            if transition.slot is not None
            else session_after.run_state.slot
        )
        eng = transition.engineering or {}
        if capture_step:
            for rec in transition.records:
                payload_rec = _json_safe(dict(rec))
                if payload_rec.get("slot") is None:
                    payload_rec["slot"] = slot
                payload_rec["setting"] = step_setting
                payload_rec["repeat"] = step_repeat
                acc["trace_records"].append(payload_rec)
            for win in eng.get("windows", []) or []:
                payload_win = _json_safe(dict(win))
                payload_win["setting"] = step_setting
                payload_win["repeat"] = step_repeat
                win_slot = payload_win.get("slot")
                if win_slot is None:
                    try:
                        win_slot = _slot_from_start(
                            float(payload_win.get("start_s", 0.0)), target_period
                        )
                    except (TypeError, ValueError):
                        win_slot = slot
                acc["target_windows_by_slot"].setdefault(int(win_slot), []).append(
                    payload_win
                )
            for rec in eng.get("records", []) or []:
                payload_eng = _json_safe(dict(rec))
                payload_eng["setting"] = step_setting
                payload_eng["repeat"] = step_repeat
                acc["eng_records"].append(payload_eng)
            for item in eng.get("delivered_windows", []) or []:
                payload_dw = _json_safe(dict(item))
                payload_dw.setdefault("setting", step_setting)
                payload_dw.setdefault("repeat", step_repeat)
                acc["delivered_windows"].append(payload_dw)
            for item in eng.get("window_controls", []) or []:
                payload_wc = _json_safe(dict(item))
                payload_wc.setdefault("setting", step_setting)
                payload_wc.setdefault("repeat", step_repeat)
                acc["window_controls"].append(payload_wc)
            for item in eng.get("controls", []) or []:
                payload_ctrl = _json_safe(dict(item))
                payload_ctrl.setdefault("setting", step_setting)
                payload_ctrl.setdefault("repeat", step_repeat)
                acc["control_events"].append(payload_ctrl)
            if eng.get("visible") is not None:
                acc["visible_payload"] = _json_safe(dict(eng["visible"]))
            eng_state = getattr(session_after, "engineering_state", None)
            frozen = (
                getattr(eng_state, "frozen_slot_inputs", None)
                if eng_state
                else None
            )
            phase_rec = _phase_record(frozen)
            if phase_rec is not None:
                phase_rec["setting"] = step_setting
                phase_rec["repeat"] = step_repeat
                acc["target_phase_by_slot"][str(phase_rec["slot"])] = phase_rec
            acc["slot_progress"].append(
                {
                    "slot": slot,
                    "setting": step_setting,
                    "repeat": step_repeat,
                    "completed_slots": int(transition.completed_slots),
                    "phase": transition.phase,
                    "kind": transition.kind,
                    "records": len(transition.records),
                    "pending_controls": len(
                        getattr(session_after.run_state, "pending_controls", ()) or ()
                    ),
                    "pending_windows": len(
                        getattr(eng_state, "pending_windows", ()) or ()
                    )
                    if eng_state is not None
                    else 0,
                }
            )

    def _session_state_signature(sess: Any) -> tuple[Any, ...]:
        state = sess.run_state
        return (
            str(sess.setting_name),
            int(sess.setting_index),
            int(sess.completed_slots),
            str(sess.phase),
            bool(sess.settled),
            bool(sess.finalized),
            int(state.slot),
            int(state.event_index),
            bool(state.slot_open),
        )

    def _replay_expected_results(
        transitions: list[tuple[str, Any]],
    ) -> list[tuple[str, str, Any]]:
        expected: list[tuple[str, str, Any]] = []
        for step_setting, step_transition in transitions:
            eng = step_transition.engineering or {}
            for rec in step_transition.records:
                expected.append(
                    ("record", step_setting, _json_safe(dict(rec)))
                )
            for moment in step_transition.moment_results:
                expected.append(
                    ("moment", step_setting, _json_safe(dict(moment)))
                )
            for win in eng.get("windows", []) or []:
                expected.append(
                    ("window", step_setting, _json_safe(dict(win)))
                )
        return expected

    trace_acc: dict[str, Any] | None = None
    recovery_experiment_id = target_experiment_id
    # A derived experiment or policy branch whose branch already has commits
    # is recovered from frozen committed evidence: replay in isolation from
    # the frozen variant run / fork commit, verify the committed prefix and
    # only commit transitions beyond HEAD so no event is appended twice.
    if head_commit is not None:
        replay_acc = _new_trace_accumulator()
        commit_states: list[Any] = []
        commit_transitions: list[Any | None] = []
        commit_settings: list[str | None] = []
        policy_recompute_start: int | None = None
        lineage_parent_count = 0
        if plan.category == "policy":
            try:
                branch_lineage = store.resolve_lineage(
                    target_experiment_id, target_branch_key
                )
            except TdmError as exc:
                raise RecomputeError(
                    "derived_recovery_failed",
                    f"无法读取策略分支历史：{getattr(exc, 'message', str(exc))}",
                    details={
                        "experiment_id": recovery_experiment_id,
                        "branch_id": target_branch_key,
                    },
                ) from exc
            lineage_items = list(branch_lineage.get("lineage") or [])
            fork_position = next(
                (
                    position
                    for position, item in enumerate(lineage_items)
                    if item.get("parent_commit_id") == plan.commit_id
                ),
                None,
            )
            if fork_position is None:
                raise RecomputeError(
                    "derived_recovery_failed",
                    "策略分支没有可验证的起始提交，拒绝生成报告",
                    details={
                        "experiment_id": recovery_experiment_id,
                        "branch_id": target_branch_key,
                    },
                )
            fork_item = lineage_items[fork_position]
            lineage_parent_count = fork_position
            try:
                replay_session = store.load_committed(
                    target_branch_key, str(fork_item["commit_id"])
                )
            except TdmError as exc:
                raise RecomputeError(
                    "derived_recovery_failed",
                    f"无法加载策略分支起始提交：{getattr(exc, 'message', str(exc))}",
                    details={
                        "experiment_id": recovery_experiment_id,
                        "branch_id": target_branch_key,
                        "commit_id": fork_item.get("commit_id"),
                    },
                ) from exc
            policy_recompute_start = int(replay_session.completed_slots)
            commit_states.append(replay_session)
            commit_transitions.append(None)
            commit_settings.append(None)
        else:
            try:
                replay_session = open_session(variant_run)
            except SessionError as exc:
                raise RecomputeError(
                    "derived_recovery_failed",
                    f"派生实验无法从冻结配置开启隔离重放：{exc.message}",
                    details={
                        "experiment_id": recovery_experiment_id,
                        "cause": exc.code,
                    },
                ) from exc
        replay_guard = 0
        while replay_session.phase not in ("completed", "cancelled"):
            if replay_session.settled and (
                replay_session.setting_index + 1
                >= len(replay_session.prepared_effective.setting_runs)
            ):
                break
            replay_guard += 1
            if replay_guard > 100000:
                raise RecomputeError(
                    "derived_recovery_failed",
                    "派生实验隔离重放未能收敛，拒绝生成报告",
                    details={"experiment_id": recovery_experiment_id},
                )
            try:
                replay_transition = advance(replay_session, unit="slot")
            except SessionError as exc:
                raise RecomputeError(
                    "derived_recovery_failed",
                    f"派生实验隔离重放失败：{exc.message}",
                    details={
                        "experiment_id": recovery_experiment_id,
                        "cause": exc.code,
                    },
                ) from exc
            replay_session = replay_transition.session
            replay_step_setting = str(
                replay_transition.setting
                if replay_transition.setting is not None
                else replay_session.setting_name
            )
            replay_step_repeat = int(
                setting_repeat_by_name.get(replay_step_setting, -1)
            )
            _accumulate_transition(
                replay_acc,
                replay_transition,
                replay_session,
                replay_step_setting,
                replay_step_repeat,
                replay_step_setting == report_setting
                and replay_step_repeat == query_repeat,
            )
            commit_states.append(replay_session)
            commit_transitions.append(replay_transition)
            commit_settings.append(replay_step_setting)
        if replay_session.settled and replay_session.phase not in (
            "completed",
            "cancelled",
        ):
            try:
                replay_finished = finish_session(replay_session, "completed")
            except SessionError as exc:
                raise RecomputeError(
                    "derived_recovery_failed",
                    f"派生实验隔离重放无法结算：{exc.message}",
                    details={
                        "experiment_id": recovery_experiment_id,
                        "cause": exc.code,
                    },
                ) from exc
            replay_session = replay_finished.session
            finish_setting = str(
                replay_finished.setting
                if replay_finished.setting is not None
                else replay_session.setting_name
            )
            commit_states.append(replay_session)
            commit_transitions.append(replay_finished)
            commit_settings.append(finish_setting)
        if replay_session.phase != "completed":
            raise RecomputeError(
                "derived_recovery_failed",
                "派生实验隔离重放未到达完成状态，拒绝生成报告",
                details={
                    "experiment_id": recovery_experiment_id,
                    "phase": replay_session.phase,
                },
            )
        committed_head = target_session
        head_signature = _session_state_signature(committed_head)
        matched_index: int | None = None
        for index, replay_state in enumerate(commit_states):
            if _session_state_signature(replay_state) == head_signature:
                matched_index = index
                break
        if matched_index is None:
            raise RecomputeError(
                "derived_recovery_failed",
                "派生实验已提交状态无法由冻结配置隔离重放复现，拒绝生成报告",
                details={
                    "experiment_id": recovery_experiment_id,
                    "head_commit_id": head_commit,
                    "head_state": list(head_signature),
                },
            )
        try:
            target_lineage = store.resolve_lineage(
                target_experiment_id, target_branch_key
            )
            committed_rows: list[dict[str, Any]] = []
            replay_cursor: str | None = None
            for _ in range(1000):
                page = store.query_results(
                    target_experiment_id,
                    target_branch_key,
                    commit_id="HEAD",
                    limit=1000,
                    cursor=replay_cursor,
                )
                committed_rows.extend(page.get("rows") or [])
                if not page.get("has_more") or page.get("next_cursor") is None:
                    break
                replay_cursor = page["next_cursor"]
        except TdmError as exc:
            raise RecomputeError(
                "derived_recovery_failed",
                f"无法读取派生实验已提交结果：{getattr(exc, 'message', str(exc))}",
                details={"experiment_id": recovery_experiment_id},
            ) from exc
        expected_rows: list[tuple[str, str, Any]] = []
        for entry_idx in range(matched_index + 1):
            entry_transition = commit_transitions[entry_idx]
            if entry_transition is None:
                continue
            entry_setting = commit_settings[entry_idx] or str(
                commit_states[entry_idx].setting_name
            )
            expected_rows.extend(
                _replay_expected_results([(entry_setting, entry_transition)])
            )
        child_commit_ids = {
            item["commit_id"]
            for item in (target_lineage.get("lineage") or [])[lineage_parent_count:]
        }
        actual_rows = [
            (row.get("kind"), row.get("setting"), row.get("payload"))
            for row in committed_rows
            if row.get("commit_id") in child_commit_ids
        ]
        lineage_len = len(target_lineage.get("lineage") or [])
        control_log_matches = True
        head_eng_state = getattr(committed_head, "engineering_state", None)
        replay_head_state = commit_states[matched_index]
        replay_eng_state = getattr(replay_head_state, "engineering_state", None)
        if head_eng_state is not None and replay_eng_state is not None:
            control_log_matches = _json_safe(
                list(getattr(head_eng_state, "control_log", ()) or ())
            ) == _json_safe(
                list(getattr(replay_eng_state, "control_log", ()) or ())
            )
        if (
            not _recovery_rows_match(actual_rows, expected_rows)
            or lineage_len != lineage_parent_count + matched_index + 1
            or not control_log_matches
        ):
            raise RecomputeError(
                "derived_recovery_failed",
                "派生实验已提交内容与冻结配置隔离重放不一致，拒绝生成报告",
                details={
                    "experiment_id": recovery_experiment_id,
                    "head_commit_id": head_commit,
                    "committed_rows": len(actual_rows),
                    "expected_rows": len(expected_rows),
                    "committed_commits": lineage_len,
                    "expected_commits": lineage_parent_count + matched_index + 1,
                    "control_log_matches": control_log_matches,
                },
            )
        for entry_idx in range(matched_index + 1, len(commit_transitions)):
            pending_transition = commit_transitions[entry_idx]
            if pending_transition is None:
                raise RecomputeError(
                    "derived_recovery_failed",
                    "派生实验恢复重放缺少可提交的转换，拒绝生成报告",
                    details={
                        "experiment_id": recovery_experiment_id,
                        "entry_index": entry_idx,
                    },
                )
            try:
                receipt = store.commit(
                    {
                        "experiment_id": target_experiment_id,
                        "branch_id": target_branch_key,
                        "commit_id": head_commit,
                        "version": head_version,
                    },
                    pending_transition,
                )
            except StoreError as exc:
                raise RecomputeError(
                    exc.code, exc.message, details=exc.details
                ) from exc
            head_commit = receipt.commit_id
            head_version = int(receipt.version)
        for replay_state in commit_states:
            if (
                str(replay_state.setting_name) == report_setting
                and replay_state.settled
            ):
                candidate_snapshot = _capture_report_snapshot(replay_state)
                if _snapshot_matches(candidate_snapshot, report_setting, query_repeat):
                    report_snapshot = candidate_snapshot
                    break
        target_session = replay_session
        trace_acc = replay_acc
        # A derived run regenerates its own full prefix from slot 0; a policy
        # branch keeps its parent-reused prefix up to the fork boundary.
        recompute_start_slot = (
            policy_recompute_start
            if plan.category == "policy" and policy_recompute_start is not None
            else 0
        )
    if trace_acc is None:
        trace_acc = _new_trace_accumulator()
    steps = 0
    while target_session.phase not in ("completed", "cancelled"):
        if target_session.settled and (
            target_session.setting_index + 1
            >= len(target_session.prepared_effective.setting_runs)
        ):
            break
        try:
            transition = advance(target_session, unit="slot")
        except SessionError as exc:
            raise RecomputeError(exc.code, exc.message, details=exc.details) from exc
        steps += 1
        session_after = transition.session
        step_setting = str(
            transition.setting
            if transition.setting is not None
            else session_after.setting_name
        )
        step_repeat = int(setting_repeat_by_name.get(step_setting, -1))
        capture_step = (
            step_setting == report_setting and step_repeat == query_repeat
        )
        _accumulate_transition(
            trace_acc,
            transition,
            session_after,
            step_setting,
            step_repeat,
            capture_step,
        )
        try:
            receipt = store.commit(
                {
                    "experiment_id": target_experiment_id,
                    "branch_id": target_branch_key,
                    "commit_id": head_commit,
                    "version": head_version,
                },
                transition,
            )
        except StoreError as exc:
            raise RecomputeError(exc.code, exc.message, details=exc.details) from exc
        head_commit = receipt.commit_id
        head_version = int(receipt.version)
        target_session = session_after
        if (
            report_snapshot is None
            and session_after.setting_name == report_setting
            and step_repeat == query_repeat
            and session_after.settled
        ):
            candidate_snapshot = _capture_report_snapshot(session_after)
            if _snapshot_matches(candidate_snapshot, report_setting, query_repeat):
                report_snapshot = candidate_snapshot
    if target_session.settled and target_session.phase not in ("completed", "cancelled"):
        finished = finish_session(target_session, "completed")
        try:
            receipt = store.commit(
                {
                    "experiment_id": target_experiment_id,
                    "branch_id": target_branch_key,
                    "commit_id": head_commit,
                    "version": head_version,
                },
                finished,
            )
        except StoreError as exc:
            raise RecomputeError(exc.code, exc.message, details=exc.details) from exc
        head_commit = receipt.commit_id
        head_version = int(receipt.version)
        target_session = finished.session
    if target_session.phase not in ("completed",):
        # Keep the target branch loadable even when a retry resumed at HEAD.
        target_session = store.load_committed(target_branch_key, head_commit)
    if report_setting == last_setting_name and target_session.setting_name == report_setting:
        candidate_snapshot = _capture_report_snapshot(target_session)
        if _snapshot_matches(candidate_snapshot, report_setting, query_repeat):
            report_snapshot = candidate_snapshot
    if report_snapshot is None:
        # Retry against an already completed multi-setting branch: recover the
        # snapshot at the end of the requested setting from the target lineage
        # with strict setting/repeat checks.
        report_snapshot = _recover_lineage_report_snapshot(
            store,
            target_experiment_id,
            target_branch_key,
            report_setting,
            query_repeat,
        )
    if report_snapshot is None:
        raise RecomputeError(
            "report_snapshot_unavailable",
            f"无法恢复设置 {report_setting!r} 的报告状态，拒绝生成成功报告",
            details={
                "experiment_id": target_experiment_id,
                "branch_id": target_branch_key,
                "setting": report_setting,
                "repeat": query_repeat,
            },
        )
    trace_records = trace_acc["trace_records"]
    eng_records = trace_acc["eng_records"]
    target_windows_by_slot = trace_acc["target_windows_by_slot"]
    target_phase_by_slot = trace_acc["target_phase_by_slot"]
    delivered_windows = trace_acc["delivered_windows"]
    window_controls = trace_acc["window_controls"]
    control_events = trace_acc["control_events"]
    visible_payload = trace_acc["visible_payload"]
    slot_progress = trace_acc["slot_progress"]
    if not trace_records:
        raise RecomputeError(
            "empty_report_trace",
            "重算未采集到目标设置的轨迹，不能生成成功报告",
            details={
                "setting": report_setting,
                "new_experiment_id": new_experiment_id,
                "branch_id": target_branch_key,
            },
        )
    final_head = {
        "commit_id": head_commit,
        "version": head_version,
        "branch_id": target_branch_key,
        "branch": (
            branch_info.get("branch")
            if branch_info is not None
            else "main"
        ),
    }
    if branch_info is not None:
        branch_info["commit_id"] = head_commit
        branch_info["version"] = head_version
    if derived_info is not None:
        derived_info["main_branch_id"] = target_branch_key
        derived_info["head_commit_id"] = head_commit
        derived_info["head_version"] = head_version

    # -- target/original comparison data -----------------------------------
    raw_change_any = plan.change_summary.get("raw")
    report_raw_change: Mapping[str, Any] = (
        raw_change_any if isinstance(raw_change_any, Mapping) else {}
    )
    signal_bindings = _signal_feedback_bindings(target_run)
    report_detector = report_raw_change.get("channel")
    if not isinstance(report_detector, str) or report_detector not in target_run.channels:
        report_detector = None
        target_control = plan.first_affected_control_target
        if isinstance(target_control, Mapping):
            candidate = target_control.get("channel")
            if isinstance(candidate, str) and candidate in target_run.channels:
                report_detector = candidate
        if report_detector is None:
            for binding in signal_bindings:
                candidate = binding.get("channel")
                if isinstance(candidate, str) and candidate in target_run.channels:
                    report_detector = candidate
                    break
        if report_detector is None:
            report_detector = target_run.primary
    report_channel = target_run.channels[report_detector]
    period = float(report_channel.run_plan.slot_period_s)
    selection_range_raw = plan.change_summary.get("slot_range")
    if (
        isinstance(selection_range_raw, (list, tuple))
        and len(selection_range_raw) == 2
    ):
        selection_start = int(selection_range_raw[0])
        selection_stop = int(selection_range_raw[1])
    else:
        selection_start = int(plan.first_affected_slot or 0)
        selection_stop = (
            int(plan.output_range[1]) if plan.output_range is not None else target_total_slots
        )
    if selection_stop <= selection_start:
        selection_stop = min(target_total_slots, selection_start + 1)
    if plan.output_range is not None:
        output_end = int(plan.output_range[1])
    else:
        output_end = min(target_total_slots, max(selection_stop, target_total_slots))
    output_end = max(selection_stop, min(output_end, target_total_slots))
    if not target_windows_by_slot and recompute_start_slot >= output_end:
        # Retry against an already completed target branch: recover stored
        # window rows from the target branch results for the selection.
        try:
            cursor: str | None = None
            for _ in range(1000):
                page = store.query_results(
                    target_experiment_id,
                    target_branch_key,
                    commit_id="HEAD",
                    setting=target_setting,
                    kind="window",
                    device=report_detector,
                    start_slot=0,
                    end_slot=max(target_total_slots, selection_stop),
                    limit=1000,
                    cursor=cursor,
                )
                for row in page.get("rows") or []:
                    payload = row.get("payload") or {}
                    if str(payload.get("detector")) != report_detector:
                        continue
                    slot_raw = payload.get("slot")
                    slot_val = (
                        int(slot_raw)
                        if slot_raw is not None
                        else _slot_from_start(
                            float(payload.get("start_s", 0.0)), period
                        )
                    )
                    target_windows_by_slot.setdefault(slot_val, []).append(
                        _json_safe(dict(payload))
                    )
                if not page.get("has_more") or page.get("next_cursor") is None:
                    break
                cursor = page["next_cursor"]
        except TdmError as exc:
            raise RecomputeError(
                "derived_recovery_failed",
                f"无法读取已提交目标窗口结果：{getattr(exc, 'message', str(exc))}",
                details={
                    "experiment_id": target_experiment_id,
                    "branch_id": target_branch_key,
                },
            ) from exc
    normalized = _normalize_report_windows(
        target_run,
        report_detector,
        period_s=period,
        fallback_windows=target_run.spec.windows or (),
    )
    snapshot = store.resolve_lineage(
        plan.experiment_id, plan.branch_id, commit_id=plan.commit_id
    )
    lineage_ids = [item["commit_id"] for item in snapshot["lineage"]]
    orig_setting_index = next(
        (
            idx
            for idx, item in enumerate(parent_run.prepared.setting_runs)
            if item.name == plan.setting
        ),
        0,
    )
    repeat = int(parent_run.prepared.setting_runs[orig_setting_index].config.repeat)
    orig_channel = parent_run.channels.get(report_detector, parent_run.channels[parent_run.primary])
    report_source = AnalysisSource(
        experiment_id=plan.experiment_id,
        branch_id=plan.branch_id,
        branch=plan.branch,
        commit_id=plan.commit_id,
        commit_version=plan.commit_version,
        setting=plan.setting,
        repeat=repeat,
        detector=report_detector,
        slot_start=selection_start,
        slot_stop=selection_stop,
        slot_period_s=period,
        clock=_clock_dict(orig_channel.clock),
        calibration_version=str(orig_channel.calibration.get("version", "v0")),
        unit=str(orig_channel.unit),
        config_fingerprint=plan.engineering_fingerprint,
        engineering_identity=plan.prepared_identity,
        prepared_fingerprint=plan.prepared_fingerprint,
        lineage_commit_ids=tuple(lineage_ids),
        blocks=(),
        coverage={},
        missing=(),
        truncated=False,
        pages_fetched=0,
        requested={"mode": "recompute_feedback_session"},
        warnings=(),
    )
    original_windows_rows = _query_plan_results(
        store,
        plan,
        kind="window",
        detector=report_detector,
        start_slot=selection_start,
        end_slot=selection_stop,
    )
    originals_by_slot: dict[int, list[dict[str, Any]]] = {}
    for row in original_windows_rows:
        payload_orig = row.get("payload") or {}
        if str(payload_orig.get("detector")) != report_detector:
            continue
        slot_raw = payload_orig.get("slot")
        slot_val = (
            int(slot_raw)
            if slot_raw is not None
            else _slot_from_start(float(payload_orig.get("start_s", 0.0)), period)
        )
        if not (selection_start <= slot_val < selection_stop):
            continue
        originals_by_slot.setdefault(slot_val, []).append(
            {
                "commit_id": row.get("commit_id"),
                "row_index": row.get("row_index"),
                "payload": payload_orig,
            }
        )
    # Target delivered engineering records and pending entries.
    target_eng_records_by_slot: dict[int, dict[str, Any]] = {}
    for rec in eng_records:
        if str(rec.get("instance")) != report_detector:
            continue
        target_eng_records_by_slot[int(rec.get("slot", 0))] = rec
    pending_entries: dict[int, dict[str, Any]] = {}
    final_eng_state = getattr(target_session, "engineering_state", None)
    progress = (
        final_eng_state.progress.get(report_detector)
        if final_eng_state is not None and hasattr(final_eng_state, "progress")
        else None
    )
    if progress is not None:
        for entry in getattr(progress, "pending", ()) or ():
            pending_entries[int(entry.get("slot", 0))] = {
                "slot": int(entry.get("slot", 0)),
                "available_s": float(entry.get("available_s", 0.0)),
                "measured_s": float(entry.get("measured_s", 0.0)),
                "window": list(entry.get("window", [])),
                "reason": "pending_delivery",
            }
    rows: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for slot in range(selection_start, selection_stop):
        if slot >= output_end or slot >= target_total_slots:
            missing.append(
                {
                    "detector": report_detector,
                    "slot": slot,
                    "reason": "beyond_output_range",
                }
            )
            continue
        target_windows = [
            item
            for item in target_windows_by_slot.get(slot, [])
            if str(item.get("detector")) == report_detector
        ]
        slot_windows_by_identity: dict[tuple[str | None, str], dict[str, Any]] = {}
        slot_windows_by_name: dict[str, list[dict[str, Any]]] = {}
        for item in target_windows:
            name = str(item.get("name"))
            source_device = item.get("window_source_device")
            slot_windows_by_identity[(source_device, name)] = item
            slot_windows_by_name.setdefault(name, []).append(item)
        slot_windows = {
            name: items[0] for name, items in slot_windows_by_name.items() if len(items) == 1
        }
        originals = originals_by_slot.get(slot, [])
        rec_payload = target_eng_records_by_slot.get(slot)
        pending_payload = pending_entries.get(slot)
        prefix_reused = slot < recompute_start_slot
        delivered = rec_payload is not None
        if not delivered and not prefix_reused:
            missing.append(
                {
                    "detector": report_detector,
                    "slot": slot,
                    "reason": "pending_delivery" if pending_payload else "not_delivered",
                }
            )
        window_rows: list[dict[str, Any]] = []
        for requested in normalized:
            requested_name = str(requested["name"])
            requested_source = requested.get("window_source_device")
            new_row: dict[str, Any] | None = None
            new_row_ambiguous = False
            if requested_source is not None:
                new_row = slot_windows_by_identity.get((requested_source, requested_name))
                if new_row is None:
                    candidates = slot_windows_by_name.get(requested_name, [])
                    if len(candidates) == 1 and candidates[0].get(
                        "window_source_device"
                    ) in (None, requested_source):
                        new_row = candidates[0]
                    elif len(candidates) > 1 and any(
                        item.get("window_source_device") is None for item in candidates
                    ):
                        new_row_ambiguous = True
            else:
                candidates = slot_windows_by_name.get(requested_name, [])
                if len(candidates) == 1:
                    new_row = candidates[0]
                elif len(candidates) > 1:
                    new_row_ambiguous = True
            original_match, original_match_reason = _match_original(
                originals,
                {"name": requested_name},
                requested,
                slot,
                period,
            )
            original_payload = (
                original_match["payload"] if original_match is not None else None
            )
            if new_row is None and prefix_reused and original_payload is not None:
                new_row = dict(original_payload)
            if new_row_ambiguous and new_row is None:
                new_reason: str | None = "ambiguous_window_source"
            elif new_row is not None and prefix_reused:
                new_reason = None
            elif new_row is not None:
                new_reason = cast(str | None, new_row.get("reason"))
                if not bool(new_row.get("valid")) and new_reason is None:
                    new_reason = "new_window_invalid"
            else:
                new_reason = "window_not_computed"
            new_valid = bool(new_row.get("valid")) if new_row is not None else False
            new_value = (
                float(new_row["value"])
                if new_row is not None and new_valid and new_row.get("value") is not None
                else None
            )
            original_valid = (
                bool(original_payload.get("valid")) if original_payload else False
            )
            original_value = (
                float(original_payload["value"])
                if original_payload is not None
                and original_valid
                and original_payload.get("value") is not None
                else None
            )
            original_unit = original_payload.get("unit") if original_payload else None
            original_calibration = (
                original_payload.get("calibration_version") if original_payload else None
            )
            original_plane = (
                original_payload.get("reference_plane") if original_payload else None
            )
            original_reason = (
                (original_payload.get("reason") or None)
                if original_payload is not None and not original_valid
                else (
                    None
                    if original_payload is not None
                    else (original_match_reason or "original_window_missing")
                )
            )
            difference = None
            difference_reason = None
            new_unit = new_row.get("unit") if new_row is not None else None
            new_calibration = (
                new_row.get("calibration_version") if new_row is not None else None
            )
            new_plane = new_row.get("reference_plane") if new_row is not None else None
            if not new_valid or new_value is None:
                difference_reason = new_reason or "new_window_invalid"
            elif original_payload is None:
                difference_reason = original_match_reason or "original_window_missing"
            elif not original_valid or original_value is None:
                difference_reason = original_reason or "original_invalid"
            elif original_unit is None or new_unit is None:
                difference_reason = "unit_missing"
            elif original_unit != new_unit:
                difference_reason = "unit_mismatch"
            elif original_calibration is None or new_calibration is None:
                difference_reason = "calibration_missing"
            elif original_calibration != new_calibration:
                difference_reason = "calibration_mismatch"
            elif original_plane is None or new_plane is None:
                difference_reason = "reference_plane_missing"
            elif original_plane != new_plane:
                difference_reason = "reference_plane_mismatch"
            else:
                difference = new_value - original_value
            window_rows.append(
                {
                    "name": new_row.get("name", requested["name"])
                    if new_row is not None
                    else requested["name"],
                    "start_s": float(
                        cast(Any, new_row.get("start_s"))
                        if new_row is not None
                        else slot * period + requested["start_s"]
                    ),
                    "stop_s": float(
                        cast(Any, new_row.get("stop_s"))
                        if new_row is not None
                        else slot * period + requested["stop_s"]
                    ),
                    "relative_start_s": requested["start_s"],
                    "relative_stop_s": requested["stop_s"],
                    "unit": new_unit,
                    "original": original_value,
                    "original_valid": original_valid,
                    "original_reason": original_reason,
                    "original_window": None
                    if original_payload is None
                    else {
                        "name": original_payload.get("name"),
                        "start_s": float(cast(Any, original_payload.get("start_s"))),
                        "stop_s": float(cast(Any, original_payload.get("stop_s"))),
                        "unit": original_unit,
                        "calibration_version": original_calibration,
                        "reference_plane": original_plane,
                        "window_source_device": original_payload.get(
                            "window_source_device"
                        ),
                        "source_commit_id": original_match.get("commit_id")
                        if original_match is not None
                        else None,
                        "source_row_index": original_match.get("row_index")
                        if original_match is not None
                        else None,
                    },
                    "new": new_value,
                    "new_valid": new_valid,
                    "new_reason": new_reason,
                    "difference": difference,
                    "difference_reason": difference_reason,
                    "calibration_version": new_calibration,
                    "reference_plane": new_plane,
                    "window_source_device": (
                        new_row.get("window_source_device")
                        if new_row is not None
                        and new_row.get("window_source_device") is not None
                        else requested.get("window_source_device")
                    ),
                    "weights": list(new_row.get("weights", []))
                    if new_row is not None
                    else [],
                    "quantized": bool(new_row.get("quantized", False))
                    if new_row is not None
                    else bool(cast(Any, target_run.channels[report_detector]).quantized),
                    "exact_analog": bool(new_row.get("exact_analog", True))
                    if new_row is not None
                    else not bool(cast(Any, target_run.channels[report_detector]).quantized),
                    "triggers_control": bool(new_row.get("triggers_control", False))
                    if new_row is not None
                    else False,
                    "prefix_reused": bool(prefix_reused),
                    "regenerated": not bool(prefix_reused),
                    "delivery": {
                        "delivered": delivered,
                        "pending": pending_payload is not None and not delivered,
                        "measured_s": float(rec_payload["measured_s"])
                        if rec_payload
                        else (float(pending_payload["measured_s"]) if pending_payload else None),
                        "available_s": float(rec_payload["available_s"])
                        if rec_payload
                        else (float(pending_payload["available_s"]) if pending_payload else None),
                        "delivered_s": float(rec_payload["delivered_s"])
                        if rec_payload and rec_payload.get("delivered_s") is not None
                        else None,
                        "quantized": bool(rec_payload.get("quantized", False))
                        if rec_payload
                        else False,
                    },
                }
            )
        rows.append(
            {
                "detector": report_detector,
                "setting": plan.setting,
                "repeat": repeat,
                "slot": slot,
                "source": {
                    "commit_id": plan.commit_id,
                    "block_id": None,
                    "new_experiment_id": new_experiment_id,
                    "new_branch_id": target_branch_key,
                },
                "delivery": {
                    "delivered": delivered,
                    "pending": pending_payload is not None and not delivered,
                    "record": None
                    if rec_payload is None
                    else {
                        "value": rec_payload.get("value"),
                        "normalized_value": rec_payload.get("normalized_value"),
                        "unit": rec_payload.get("unit"),
                        "measured_s": rec_payload.get("measured_s"),
                        "available_s": rec_payload.get("available_s"),
                        "delivered_s": rec_payload.get("delivered_s"),
                        "quantized": rec_payload.get("quantized"),
                        "saturated": rec_payload.get("saturated"),
                        "valid": rec_payload.get("valid"),
                        "reason": rec_payload.get("reason"),
                    },
                },
                "clock": _clock_dict(report_channel.clock),
                "calibration_version": report_source.calibration_version,
                "windows": window_rows,
            }
        )
    if normalized:
        summary = _report_summary(normalized, rows, report_source, missing)
    else:
        summary = {
            "requested_slots": selection_stop - selection_start,
            "rows": len(rows),
            "coverage_complete": len(missing) == 0,
            "missing_reasons": {},
            "windows": {},
            "units": {"new": [], "original": []},
        }
    # Original phases from committed lineage checkpoints (per-slot commits).
    original_phase_by_slot: dict[str, dict[str, Any]] = {}
    for item in snapshot["lineage"]:
        summary_item = item.get("session_summary") or {}
        if summary_item.get("setting") not in (None, plan.setting):
            continue
        try:
            cp_session = store.load_committed(plan.branch_id, item["commit_id"])
        except Exception as exc:  # noqa: BLE001
            raise RecomputeError(
                "reference_recovery_failed",
                f"无法加载原实验历史提交以重建对照：{exc}",
                details={
                    "experiment_id": plan.experiment_id,
                    "branch_id": plan.branch_id,
                    "commit_id": item.get("commit_id"),
                    "cause": getattr(exc, "code", type(exc).__name__),
                },
            ) from exc
        if str(cp_session.setting_name) != report_setting:
            continue
        cp_engine_run = getattr(cp_session, "engineering_run", None)
        cp_repeat = _session_repeat(cp_session)
        if cp_engine_run is None:
            cp_repeat = original_repeat
        if cp_repeat != original_repeat:
            continue
        cp_eng_state = getattr(cp_session, "engineering_state", None)
        cp_frozen = (
            getattr(cp_eng_state, "frozen_slot_inputs", None)
            if cp_eng_state is not None
            else None
        )
        phase_rec = _phase_record(cp_frozen)
        if phase_rec is not None:
            phase_rec["setting"] = report_setting
            phase_rec["repeat"] = cp_repeat
            original_phase_by_slot[str(phase_rec["slot"])] = phase_rec
    fallback_original_values: dict[tuple[int, str, str], float] = {}
    parent_committed_session = None
    parent_load_error: BaseException | None = None
    try:
        parent_committed_session = store.load_committed(
            plan.branch_id, plan.commit_id
        )
    except Exception as exc:  # noqa: BLE001
        parent_committed_session = None
        parent_load_error = exc
    parent_committed_setting = (
        str(getattr(parent_committed_session, "setting_name", ""))
        if parent_committed_session is not None
        else ""
    )
    original_control_log: list[dict[str, Any]] = []
    if parent_committed_setting == report_setting and parent_committed_session is not None:
        parent_eng_state = getattr(parent_committed_session, "engineering_state", None)
        original_control_log = [
            copy.deepcopy(dict(item)) if isinstance(item, Mapping) else item
            for item in (getattr(parent_eng_state, "control_log", ()) or ())
        ]
    replay_limit_slots = min(output_end, target_total_slots)
    parent_completed = int(
        getattr(parent_committed_session, "completed_slots", 0) or 0
    )
    reference_replay_ran = False
    if (
        any(str(s) not in original_phase_by_slot for s in target_phase_by_slot)
        or parent_committed_setting != report_setting
        or parent_completed < replay_limit_slots
    ):
        reference_replay_ran = True
        try:
            ref_session = open_session(parent_run)
            limit_slots = replay_limit_slots
            report_setting_index = setting_names.index(report_setting)
            ref_guard = 0
            reference_covered = False
            while ref_session.phase not in ("completed", "cancelled"):
                ref_guard += 1
                if ref_guard > 100000:
                    raise RecomputeError(
                        "reference_recovery_failed",
                        "父实验参照重放未能收敛，拒绝生成成功报告",
                        details={
                            "experiment_id": plan.experiment_id,
                            "setting": report_setting,
                            "limit_slots": limit_slots,
                        },
                    )
                if ref_session.setting_index > report_setting_index:
                    break
                if (
                    ref_session.setting_name == report_setting
                    and ref_session.completed_slots >= limit_slots
                ):
                    reference_covered = True
                    break
                if ref_session.settled and (
                    ref_session.setting_index + 1
                    >= len(ref_session.prepared_effective.setting_runs)
                ):
                    break
                ref_tr = advance(ref_session, unit="slot")
                ref_session = ref_tr.session
                if (
                    ref_session.phase in ("completed", "cancelled")
                    and ref_session.setting_name == report_setting
                    and ref_session.completed_slots >= limit_slots
                ):
                    reference_covered = True
                step_setting = str(
                    ref_tr.setting
                    if ref_tr.setting is not None
                    else ref_session.setting_name
                )
                step_repeat = int(original_repeat_map.get(step_setting, -1))
                if (
                    step_setting != report_setting
                    or step_repeat != original_repeat
                ):
                    continue
                ref_frozen = getattr(
                    getattr(ref_session, "engineering_state", None),
                    "frozen_slot_inputs",
                    None,
                )
                ref_phase = _phase_record(ref_frozen)
                if ref_phase is not None:
                    ref_phase["setting"] = step_setting
                    ref_phase["repeat"] = step_repeat
                    original_phase_by_slot.setdefault(
                        str(ref_phase["slot"]), ref_phase
                    )
                ref_slot = int(
                    ref_tr.slot
                    if ref_tr.slot is not None
                    else ref_session.run_state.slot
                )
                for rec in ref_tr.records:
                    if str(rec.get("op")) != "homodyne":
                        continue
                    try:
                        val = float(cast(Any, rec.get("value")))
                    except (TypeError, ValueError):
                        continue
                    fallback_original_values[
                        (
                            int(cast(Any, rec.get("slot", ref_slot))),
                            str(rec.get("instance", "")),
                            str(rec.get("op", "")),
                        )
                    ] = val
            if not reference_covered and ref_session.setting_name == report_setting:
                reference_covered = (
                    int(ref_session.completed_slots) >= limit_slots
                )
            if not reference_covered:
                raise RecomputeError(
                    "reference_recovery_failed",
                    "父实验参照重放未覆盖报告所需设置区间，拒绝生成成功报告",
                    details={
                        "experiment_id": plan.experiment_id,
                        "setting": report_setting,
                        "limit_slots": limit_slots,
                        "phase": ref_session.phase,
                        "completed_slots": int(ref_session.completed_slots),
                    },
                )
            ref_eng_state = getattr(ref_session, "engineering_state", None)
            if ref_eng_state is None:
                raise RecomputeError(
                    "reference_recovery_failed",
                    "父实验参照重放缺少工程状态，无法重建控制对照",
                    details={
                        "experiment_id": plan.experiment_id,
                        "setting": report_setting,
                    },
                )
            original_control_log = [
                copy.deepcopy(dict(item))
                if isinstance(item, Mapping)
                else item
                for item in (getattr(ref_eng_state, "control_log", ()) or ())
            ]
        except RecomputeError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RecomputeError(
                "reference_recovery_failed",
                f"父实验参照重放失败，拒绝生成成功报告：{exc}",
                details={
                    "experiment_id": plan.experiment_id,
                    "setting": report_setting,
                    "cause": getattr(exc, "code", type(exc).__name__),
                    "parent_load_error": (
                        str(parent_load_error)
                        if parent_load_error is not None
                        else None
                    ),
                },
            ) from exc
    for original_key, original_phase in original_phase_by_slot.items():
        if (
            int(original_key) < recompute_start_slot
            and original_key not in target_phase_by_slot
        ):
            target_phase_by_slot[original_key] = copy.deepcopy(original_phase)
    missing_phase_slots = sorted(
        (key for key in target_phase_by_slot if key not in original_phase_by_slot),
        key=lambda value: int(value),
    )
    if missing_phase_slots:
        raise RecomputeError(
            "reference_recovery_failed",
            "原实验相移对照不完整，拒绝生成成功报告",
            details={
                "experiment_id": plan.experiment_id,
                "setting": report_setting,
                "missing_slots": missing_phase_slots,
                "reference_replay_ran": reference_replay_ran,
            },
        )
    first_phase_diff = _first_phase_difference(
        target_phase_by_slot, original_phase_by_slot
    )
    if first_phase_diff is not None and first_phase_diff.get("time_s") is None:
        first_phase_diff["time_s"] = first_phase_diff["slot"] * period
        first_phase_diff["target"] = first_phase_diff.get("target")
    # Target optical records vs original committed optical records (V11b).
    target_optical_records: list[dict[str, Any]] = []
    target_values: dict[tuple[int, str, str], float] = {}
    for rec in trace_records:
        if str(rec.get("op")) != "homodyne":
            continue
        payload_opt = _json_safe(dict(rec))
        target_optical_records.append(payload_opt)
        try:
            value_float = float(payload_opt.get("value"))
        except (TypeError, ValueError):
            continue
        key = (
            int(payload_opt.get("slot", 0)),
            str(payload_opt.get("instance", "")),
            str(payload_opt.get("op", "")),
        )
        target_values[key] = value_float
    original_record_rows = _query_plan_results(
        store,
        plan,
        kind="record",
        start_slot=recompute_start_slot,
        end_slot=max(output_end, selection_stop),
    )
    original_values: dict[tuple[int, str, str], float] = {}
    for row in original_record_rows:
        payload_orig = row.get("payload") or {}
        if str(payload_orig.get("op")) != "homodyne":
            continue
        try:
            value_float = float(cast(Any, payload_orig.get("value")))
        except (TypeError, ValueError):
            continue
        key = (
            int(cast(Any, payload_orig.get("slot", 0))),
            str(payload_orig.get("instance", "")),
            str(payload_orig.get("op", "")),
        )
        original_values[key] = value_float
    for fallback_key, fallback_value in fallback_original_values.items():
        original_values.setdefault(fallback_key, fallback_value)
    missing_original_values = sorted(
        key for key in target_values if key not in original_values
    )
    if missing_original_values:
        raise RecomputeError(
            "reference_recovery_failed",
            "原实验光学记录对照不完整，拒绝生成成功报告",
            details={
                "experiment_id": plan.experiment_id,
                "setting": report_setting,
                "missing_keys": [
                    {"slot": slot, "instance": instance, "op": op}
                    for slot, instance, op in missing_original_values[:20]
                ],
                "missing_count": len(missing_original_values),
            },
        )
    optical_changed_slots: set[int] = set()
    first_optical_diff: dict[str, Any] | None = None
    for key in sorted(target_values):
        if key not in original_values:
            continue
        old_value = original_values[key]
        new_value = target_values[key]
        if abs(new_value - old_value) > 1e-12:
            slot_val = int(key[0])
            optical_changed_slots.add(slot_val)
            if first_optical_diff is None or slot_val < int(first_optical_diff["slot"]):
                first_optical_diff = {
                    "slot": slot_val,
                    "time_s": slot_val * period,
                    "instance": key[1],
                    "op": key[2],
                    "original": old_value,
                    "new": new_value,
                    "difference": new_value - old_value,
                }
    final_run_state = (
        report_snapshot["run_state"]
        if report_snapshot is not None
        else target_session.run_state
    )
    engineering_final_state = (
        report_snapshot["engineering_state"]
        if report_snapshot is not None
        else getattr(target_session, "engineering_state", None)
    )
    final_readouts: list[dict[str, Any]] = []
    for readout_key, readout_value in dict(final_run_state.readouts).items():
        if isinstance(readout_key, tuple) and len(readout_key) >= 4:
            r_instance, r_port, r_slot, r_op = (
                readout_key[0],
                readout_key[1],
                readout_key[2],
                readout_key[3],
            )
        else:
            r_instance = getattr(readout_key, "instance", None)
            r_port = getattr(readout_key, "port", None)
            r_slot = getattr(readout_key, "slot", None)
            r_op = getattr(readout_key, "op", None)
        if isinstance(readout_value, complex):
            r_value: Any = {
                "real": float(readout_value.real),
                "imag": float(readout_value.imag),
            }
        else:
            try:
                r_value = float(readout_value)
            except (TypeError, ValueError):
                r_value = readout_value
        final_readouts.append(
            {
                "instance": r_instance,
                "port": r_port,
                "slot": int(r_slot) if isinstance(r_slot, (int, float)) else r_slot,
                "op": r_op,
                "value": r_value,
                "setting": report_setting,
                "repeat": query_repeat,
            }
        )
    pending_delivery: list[dict[str, Any]] = []
    if engineering_final_state is not None and hasattr(
        engineering_final_state, "progress"
    ):
        for cid, channel_progress in sorted(
            engineering_final_state.progress.items()
        ):
            for entry in getattr(channel_progress, "pending", ()) or ():
                pending_delivery.append(
                    {
                        "detector": str(cid),
                        "slot": int(entry.get("slot", 0)),
                        "available_s": float(entry.get("available_s", 0.0)),
                        "measured_s": float(entry.get("measured_s", 0.0)),
                        "value": float(entry.get("value", 0.0)),
                        "record_id": entry.get("record_id"),
                        "quantized": bool(entry.get("quantized", False)),
                        "saturated": bool(entry.get("saturated", False)),
                        "setting": report_setting,
                        "repeat": query_repeat,
                    }
                )
    pending_windows_final = (
        copy.deepcopy(list(engineering_final_state.pending_windows))
        if engineering_final_state is not None
        else []
    )
    for index, item in enumerate(pending_windows_final):
        if isinstance(item, Mapping):
            payload = dict(item)
            payload.setdefault("setting", report_setting)
            payload.setdefault("repeat", query_repeat)
            pending_windows_final[index] = payload
    pending_controls_final = _pending_payload(
        getattr(engineering_final_state, "pending_controls", ())
        if engineering_final_state is not None
        else ()
    )
    run_pending_controls = _pending_payload(
        getattr(final_run_state, "pending_controls", ()) or ()
    )
    control_log_final = (
        copy.deepcopy(list(engineering_final_state.control_log))
        if engineering_final_state is not None
        else []
    )
    for item in control_log_final:
        if isinstance(item, dict):
            item.setdefault("setting", report_setting)
            item.setdefault("repeat", query_repeat)
    control_timeline = window_controls or control_log_final
    visible_final = visible_payload
    if (
        visible_final is None
        and engineering_final_state is not None
        and getattr(engineering_final_state.state, "visible", None) is not None
    ):
        vis = engineering_final_state.state.visible
        visible_final = {
            "status": vis.status,
            "reason": vis.reason,
            "last_available_s": vis.last_available_s,
            "mean": [float(v) for v in vis.mean],
            "covariance": [[float(v) for v in row] for row in vis.cov],
            "output_ids": list(vis.output_ids),
        }
    target_control_map = _collect_control_instructions(
        control_log_final, period_s=period
    )
    original_control_map = _collect_control_instructions(
        original_control_log, period_s=period
    )
    if target_control_map and not original_control_log:
        raise RecomputeError(
            "reference_recovery_failed",
            "原实验控制日志为空，无法核对目标控制指令，拒绝生成成功报告",
            details={
                "experiment_id": plan.experiment_id,
                "setting": report_setting,
                "target_control_count": len(target_control_map),
            },
        )
    first_different_control, control_differences = _first_control_difference(
        target_control_map,
        original_control_map,
        total_slots=int(target_total_slots),
    )
    actual_slots = [
        int(item["slot"])
        for item in (first_phase_diff, first_optical_diff)
        if isinstance(item, Mapping) and item.get("slot") is not None
    ]
    first_actual_slot = min(actual_slots) if actual_slots else None
    if first_actual_slot is not None:
        no_diff_reason = None
    elif first_different_control is not None:
        no_diff_reason = (
            "control_only_difference"
            if bool(plan.pairing.get("paired", True))
            else "unpaired_trajectory"
        )
    else:
        no_diff_reason = (
            "no_observable_difference"
            if bool(plan.pairing.get("paired", True))
            else "unpaired_trajectory"
        )
    first_actual_difference = {
        "slot": first_actual_slot,
        "control": copy.deepcopy(first_different_control),
        "phase": copy.deepcopy(first_phase_diff),
        "measurement": copy.deepcopy(first_optical_diff),
        "first_control_issuance_slot": (
            first_different_control.get("issuance_slot")
            if first_different_control is not None
            else None
        ),
        "first_control_target_slot": (
            first_different_control.get("target_slot")
            if first_different_control is not None
            else None
        ),
        "control_differences": copy.deepcopy(control_differences),
        "reason": no_diff_reason,
        "slot_meaning": "first_phase_or_measurement_change",
    }
    report_pairing = copy.deepcopy(plan.pairing)
    if plan.category != "policy":
        if bool(plan.pairing.get("grid_changed", False)):
            report_pairing["unchanged_prefix_slots"] = []
        else:
            change_slots = [
                int(item["slot"])
                for item in (first_different_control, first_phase_diff, first_optical_diff)
                if isinstance(item, Mapping) and item.get("slot") is not None
            ]
            if change_slots:
                report_pairing["unchanged_prefix_slots"] = list(
                    range(0, min(change_slots))
                )
            else:
                report_pairing["unchanged_prefix_slots"] = list(
                    range(0, int(target_total_slots))
                )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    used_checkpoint = (
        recompute_start_slot
        if plan.category == "policy" and recompute_start_slot > 0
        else None
    )
    if plan.category == "policy":
        recomputed_from = recompute_start_slot
        truly_reused = recompute_start_slot
        replayed_prefix = max(
            0, int(plan.first_affected_slot or 0) - recompute_start_slot
        )
        report_execution = plan.execution
        report_fallback = plan.fallback_reason
    else:
        recomputed_from = 0
        truly_reused = 0
        replayed_prefix = 0
        report_execution = "feedback_resim"
        report_fallback = plan.fallback_reason
    recompute_meta: dict[str, Any] = {
        "preview_kind": plan.preview_kind,
        "execution": report_execution,
        "mode": "closed_loop",
        "feedback_resimulation": True,
        "category": plan.category,
        "operation": plan.operation,
        "change_summary": copy.deepcopy(plan.change_summary),
        "change_digest": plan.change_digest,
        "source_command_id": command_id,
        "request_digest": digest,
        "preview_digest": plan_dig,
        "parent": copy.deepcopy(parent_meta),
        "branch": copy.deepcopy(branch_info) if branch_info is not None else None,
        "new_experiment_id": new_experiment_id,
        "derived_experiment": copy.deepcopy(derived_info) if derived_info is not None else None,
        "checkpoint_used": used_checkpoint,
        "checkpoint_candidate_slot": plan.checkpoint_slot
        if plan.category != "policy"
        else plan.checkpoint_slot,
        "checkpoint_skipped": None,
        "checkpoint_reuse_allowed": plan.category == "policy",
        "effective_change": bool(plan.change_summary.get("effective_change", True)),
        "effective_from_slot": plan.effective_from_slot,
        "recomputed_from_slot": recomputed_from,
        "history_start_slot": plan.history_start_slot,
        "model_effective_slot": plan.model_effective_slot,
        "slot_range": [selection_start, selection_stop],
        "first_affected_slot": plan.first_affected_slot,
        "first_affected_event": plan.first_affected_event,
        "first_affected_time_s": plan.first_affected_time_s,
        "first_actual_difference": copy.deepcopy(first_actual_difference),
        "first_different_control": copy.deepcopy(first_different_control),
        "first_affected_control_target": copy.deepcopy(
            plan.first_affected_control_target
        ),
        "response_history": copy.deepcopy(plan.response_history),
        "feedback": copy.deepcopy(plan.feedback),
        "recompute_range": list(plan.recompute_range)
        if plan.recompute_range is not None
        else None,
        "output_range": [selection_start, output_end],
        "actual_compute_range": [recomputed_from, output_end],
        "display_range": [selection_start, selection_stop],
        "selection_range": (
            list(plan.change_summary["selection_range"])
            if isinstance(plan.change_summary.get("selection_range"), (list, tuple))
            and len(plan.change_summary["selection_range"]) == 2
            else [selection_start, selection_stop]
        ),
        "output_end_slot": output_end,
        "pairing": report_pairing,
        "random_policy": plan.random_policy,
        "fallback_reason": report_fallback,
        "truly_reused_slots": truly_reused,
        "replayed_prefix_slots": replayed_prefix,
        "response_model_slots": max(
            0, output_end - int(plan.history_start_slot or 0)
        ),
        "samples": {
            "regenerated": True,
            "source": "closed_loop_session",
            "reused_ideal_samples": False,
            "verified_by_replay": False,
            "note": "闭环重算由新会话逐槽重新产生光学样本，不复用旧分支固定理想样本",
        },
        "phase_by_slot": {
            str(k): copy.deepcopy(v) for k, v in target_phase_by_slot.items()
        },
        "original_phase_by_slot": {
            str(k): copy.deepcopy(v) for k, v in original_phase_by_slot.items()
        },
        "first_different_phase": copy.deepcopy(first_phase_diff),
        "first_different_phase_slot": first_phase_diff["slot"]
        if first_phase_diff is not None
        else None,
        "first_optical_difference": copy.deepcopy(first_optical_diff),
        "first_optical_difference_slot": first_optical_diff["slot"]
        if first_optical_diff is not None
        else None,
        "optical_differences": {
            "changed_slots": sorted(optical_changed_slots),
            "first": copy.deepcopy(first_optical_diff),
            "note": "真实光学事件/读数逐槽对照，不以控制日志代替物理差异",
        },
        "optical_records": target_optical_records,
        "records_by_slot": list(trace_records),
        "delivered_windows": delivered_windows,
        "pending_windows": _json_safe(pending_windows_final),
        "pending_delivery": pending_delivery,
        "final_readouts": final_readouts,
        "pending_controls": {
            "engineering": pending_controls_final,
            "optical": run_pending_controls,
        },
        "control_timeline": control_timeline,
        "control_log": _json_safe(control_log_final),
        "control_events": control_events,
        "visible": visible_final,
        "slot_progress": slot_progress,
        "active_state": {
            "phase": (
                report_snapshot["phase"]
                if report_snapshot is not None
                else target_session.phase
            ),
            "setting": report_setting,
            "slot": int(final_run_state.slot),
            "event_index": int(final_run_state.event_index),
            "slot_open": bool(final_run_state.slot_open),
            "completed_slots": (
                int(report_snapshot["completed_slots"])
                if report_snapshot is not None
                else int(target_session.completed_slots)
            ),
            "settled": (
                bool(report_snapshot["settled"])
                if report_snapshot is not None
                else bool(target_session.settled)
            ),
            "finalized": (
                bool(report_snapshot["finalized"])
                if report_snapshot is not None
                else bool(target_session.finalized)
            ),
            "active_peak": int(final_run_state.active_peak),
            "pending_control_count": len(run_pending_controls),
        },
        "final_head": final_head,
        "elapsed_ms": elapsed_ms,
    }
    if plan.checkpoint_slot is not None and plan.category != "policy":
        recompute_meta["compatible_checkpoint"] = False
        recompute_meta["checkpoint_status"] = (
            "incompatible_config_change"
            if plan.checkpoint_status not in {"none_before_start", "none"}
            else "none_before_start"
        )
    else:
        recompute_meta["compatible_checkpoint"] = used_checkpoint is not None
    report_id = _canonical_hash(
        {
            "kind": "feedback_recompute",
            "experiment_id": plan.experiment_id,
            "plan_digest": plan_dig,
            "target_experiment_id": target_experiment_id,
            "target_branch_id": target_branch_key,
            "head_commit_id": head_commit,
        }
    )[:24]
    return AnalysisReport(
        version="analysis_report_v1",
        source=report_source,
        windows=tuple(normalized),
        rows=tuple(rows),
        summary=summary,
        missing=tuple(missing),
        warnings=(),
        report_id=f"fb-{report_id}",
        recompute=recompute_meta,
    )


def recompute_readout(
    store: ExperimentStore,
    plan: RecomputePlan,
) -> AnalysisReport:
    """Re-build a local readout range from a committed experiment.

    Restores the frozen checkpoint before the required history start, replays
    the unchanged prefix, then applies the new readout model from the history
    start through the last required delivery.  Ideal samples come from the
    committed records cross-checked against a strict replay, never from client
    input or back-solved integrals.
    """
    if not isinstance(plan, RecomputePlan):
        raise RecomputeError("invalid_request", "plan 必须是 RecomputePlan")
    zero_change = (
        plan.category == "noop"
        and plan.execution == "none"
        and "patch" in plan.change_summary
        and bool(plan.change_summary.get("channel"))
    )
    if plan.category != "readout" and not zero_change:
        raise RecomputeError(
            "not_readout_recompute",
            f"recompute_readout 只处理接收链精算，当前类别为 {plan.category!r}",
        )
    if not plan.feasible or plan.execution == "reject":
        raise RecomputeError(
            plan.fallback_reason or "recompute_rejected",
            "重算预览判定不可行，拒绝执行",
            details={"plan": plan.to_dict()},
        )
    if not zero_change and plan.execution not in {"local", "full_recompute"}:
        raise RecomputeError(
            "recompute_not_ready",
            f"接收链重算需要 local/full_recompute 计划，当前为 {plan.execution!r}",
        )
    if plan.requires_feedback_recompute:
        raise RecomputeError(
            "requires_feedback_recompute",
            "该接收链读数驱动后续控制，受影响后续事件必须一并因果重算；请使用前馈分支重算",
            details={"affected_controls": [dict(c) for c in plan.affected_controls]},
        )
    started = time.perf_counter()
    run = store.get_engineering_prepared(plan.experiment_id)
    if run is None:
        raise RecomputeError("engineering_experiment_required", "实验没有工程接收链配置")
    snapshot = store.resolve_lineage(plan.experiment_id, plan.branch_id, commit_id=plan.commit_id)
    lineage_ids = [item["commit_id"] for item in snapshot["lineage"]]
    if plan.checkpoint_commit_id is not None and plan.checkpoint_commit_id not in lineage_ids:
        raise RecomputeError(
            "checkpoint_not_on_lineage",
            "预览使用的检查点提交不在来源分支祖先链内",
            details={"checkpoint_commit_id": plan.checkpoint_commit_id},
        )
    raw_change = plan.change_summary.get("raw") or {}
    if not isinstance(raw_change, Mapping):
        raw_change = {}
    channel_id = str(plan.change_summary.get("channel", raw_change.get("channel", "")))
    patch: Any = plan.change_summary.get("patch", raw_change.get("patch")) or {}
    if not isinstance(patch, Mapping):
        raise RecomputeError("invalid_plan", "重算计划变更 patch 无效")
    if channel_id not in run.channels:
        raise RecomputeError("unknown_channel", f"实验中没有接收链 {channel_id!r}")
    if zero_change:
        overrides: dict[str, dict[str, Any]] = {}
        patch_summary = {"channel": channel_id, "fields": [], "effective_change": False}
    else:
        overrides, patch_summary = build_readout_overrides(run, channel_id, patch)
    summary_range = plan.change_summary.get("slot_range")
    if isinstance(summary_range, (list, tuple)) and len(summary_range) == 2:
        selection_start, selection_stop = int(summary_range[0]), int(summary_range[1])
    else:
        selection_start = int(plan.first_affected_slot or 0)
        selection_stop = int(plan.output_range[1]) if plan.output_range else selection_start
    history_start = selection_start if zero_change else int(plan.history_start_slot or 0)
    output_end = int(cast(tuple[int, int], plan.output_range)[1])
    session = store.load_committed(plan.branch_id, plan.commit_id)
    if session.prepared.fingerprint != plan.prepared_fingerprint:
        raise RecomputeError(
            "prepared_changed",
            "实验冻结配置与预览记录不一致",
            details={"expected": plan.prepared_fingerprint, "actual": session.prepared.fingerprint},
        )
    if session.setting_name == plan.setting:
        committed_slots = int(session.completed_slots)
    else:
        matching = [
            item
            for item in snapshot["lineage"]
            if (item.get("session_summary") or {}).get("setting") == plan.setting
        ]
        committed_slots = max(
            (
                int((item.get("session_summary") or {}).get("completed_slots", 0) or 0)
                for item in matching
            ),
            default=0,
        )
    if output_end > committed_slots:
        raise RecomputeError(
            "beyond_committed_slots",
            f"输出区间终点 {output_end} 超过已提交槽数 {committed_slots}",
            details={"output_end": output_end, "committed_slots": committed_slots},
        )
    samples, sample_meta = _ideal_samples_by_slot(
        store, run, plan=plan, up_to_slot=output_end, session=session
    )
    checkpoints: dict[int, Any] = {}
    checkpoint_used: int | None = None
    checkpoint_skipped: str | None = None
    checkpoint_slot_plan: int | None = None
    checkpoint_commit = plan.checkpoint_commit_id
    if zero_change:
        # Zero change simply restores the state at the selection start and
        # replays the original model; the original records must be reproduced.
        checkpoint_slot_plan = selection_start
        checkpoint_commit = None
        for item in snapshot["lineage"]:
            summary = item.get("session_summary") or {}
            if int(summary.get("completed_slots", 0) or 0) == selection_start and summary.get(
                "setting"
            ) in (None, plan.setting):
                checkpoint_commit = str(item["commit_id"])
    else:
        checkpoint_slot_plan = plan.checkpoint_slot
    if (zero_change and checkpoint_commit is not None) or (
        not zero_change and plan.execution == "local" and checkpoint_commit is not None
    ):
        try:
            cp_session = store.load_committed(plan.branch_id, checkpoint_commit)
        except StoreError as exc:
            # A snapshot that became unusable between preview and execution
            # falls back to a strict recompute from the last committed boundary.
            checkpoint_skipped = exc.code
            cp_session = None
        if cp_session is None:
            checkpoints = {}
            checkpoint_used = None
        else:
            cp_state = getattr(cp_session, "engineering_state", None)
            if cp_state is None:
                raise RecomputeError("invalid_checkpoint", "检查点不是工程会话状态")
            expected_slot = int(checkpoint_slot_plan if checkpoint_slot_plan is not None else -1)
            if (
                int(cp_session.completed_slots) != expected_slot
                or int(cp_state.state.slot) != expected_slot
            ):
                raise RecomputeError(
                    "checkpoint_slot_mismatch",
                    f"检查点提交槽位 {cp_session.completed_slots}/{cp_state.state.slot} "
                    f"与预览记录 {expected_slot} 不一致",
                )
            checkpoints[expected_slot] = cp_state
            checkpoint_used = expected_slot
    try:
        result = recompute_lab_engineering_range(
            run,
            checkpoints,
            start_slot=history_start,
            stop_slot=output_end,
            ideal_samples_by_slot=samples,
            channel_overrides=overrides,
            mode="offline",
        )
    except LocalRefinementError as exc:
        raise RecomputeError(
            exc.code,
            f"局部精算失败：{exc}",
            details=exc.details,
        ) from exc
    period = float(run.channels[channel_id].run_plan.slot_period_s)
    base_channel = run.channels[channel_id]
    local_run, _ = _apply_channel_overrides(
        run, overrides, start_slot=history_start, stop_slot=max(history_start + 1, output_end)
    )
    new_channel = local_run.channels[channel_id]
    normalized = _normalize_report_windows(
        run,
        channel_id,
        period_s=period,
        fallback_windows=run.spec.windows or (),
    )
    # Build the locked report source for original-window lookup.
    report_source = AnalysisSource(
        experiment_id=plan.experiment_id,
        branch_id=plan.branch_id,
        branch=plan.branch,
        commit_id=plan.commit_id,
        commit_version=plan.commit_version,
        setting=plan.setting,
        repeat=int(run.prepared.setting_runs[
            next(
                index
                for index, item in enumerate(run.prepared.setting_runs)
                if item.name == plan.setting
            )
        ].config.repeat),
        detector=channel_id,
        slot_start=selection_start,
        slot_stop=selection_stop,
        slot_period_s=period,
        clock=_clock_dict(new_channel.clock),
        calibration_version=str(base_channel.calibration.get("version", "v0")),
        unit=str(new_channel.unit),
        config_fingerprint=plan.engineering_fingerprint,
        engineering_identity=plan.prepared_identity,
        prepared_fingerprint=plan.prepared_fingerprint,
        lineage_commit_ids=tuple(lineage_ids),
        blocks=(),
        coverage={},
        missing=(),
        truncated=False,
        pages_fetched=0,
        requested={"mode": "recompute_readout"},
        warnings=(),
    )
    originals_by_slot, original_warnings = _original_window_rows(store, report_source)
    # Recompute outputs keyed by slot.
    recomputed_windows: dict[int, dict[tuple[str | None, str], dict[str, Any]]] = {}
    recomputed_windows_by_name: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for row in result.windows:
        if str(row.get("detector")) != channel_id:
            continue
        slot = _slot_from_start(float(row.get("start_s", 0.0)), period)
        name = str(row.get("name"))
        source_key = (
            row.get("window_source_device")
            if isinstance(row.get("window_source_device"), str)
            else None
        )
        recomputed_windows.setdefault(slot, {})[(source_key, name)] = row
        recomputed_windows_by_name.setdefault(slot, {}).setdefault(name, []).append(row)
    delivered_records: dict[int, dict[str, Any]] = {}
    for rec in result.records:
        if str(rec.get("instance")) != channel_id:
            continue
        delivered_records[int(rec.get("slot", 0))] = rec
    pending_entries: dict[int, dict[str, Any]] = {}
    progress = result.state.progress.get(channel_id)
    if progress is not None:
        for entry in progress.pending:
            pending_entries[int(entry.get("slot", 0))] = {
                "slot": int(entry.get("slot", 0)),
                "available_s": float(entry.get("available_s", 0.0)),
                "measured_s": float(entry.get("measured_s", 0.0)),
                "window": list(entry.get("window", [])),
                "reason": "pending_delivery",
            }
    rows: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for slot in range(selection_start, selection_stop):
        if slot >= output_end:
            reason = "slot_not_committed" if slot >= committed_slots else "beyond_output_range"
            missing.append({"detector": channel_id, "slot": slot, "reason": reason})
            continue
        slot_windows = recomputed_windows.get(slot, {})
        slot_windows_by_name = recomputed_windows_by_name.get(slot, {})
        originals = originals_by_slot.get(slot, [])
        rec_payload = delivered_records.get(slot)
        pending_payload = pending_entries.get(slot)
        delivered = rec_payload is not None
        if not delivered:
            missing.append(
                {
                    "detector": channel_id,
                    "slot": slot,
                    "reason": "pending_delivery" if pending_payload else "not_delivered",
                }
            )
        window_rows: list[dict[str, Any]] = []
        for requested in normalized:
            requested_name = str(requested["name"])
            requested_source = requested.get("window_source_device")
            new_row: dict[str, Any] | None = None
            new_row_ambiguous = False
            if requested_source is not None:
                new_row = slot_windows.get((requested_source, requested_name))
                if new_row is None:
                    candidates = slot_windows_by_name.get(requested_name, [])
                    if len(candidates) == 1 and candidates[0].get(
                        "window_source_device"
                    ) in (None, requested_source):
                        new_row = candidates[0]
                    elif len(candidates) > 1 and any(
                        item.get("window_source_device") is None for item in candidates
                    ):
                        new_row_ambiguous = True
            else:
                candidates = slot_windows_by_name.get(requested_name, [])
                if len(candidates) == 1:
                    new_row = candidates[0]
                elif len(candidates) > 1:
                    new_row_ambiguous = True
            new_reason: str | None
            original_match: dict[str, Any] | None
            original_match_reason: str | None
            if new_row_ambiguous and new_row is None:
                new_valid = False
                new_value = None
                new_reason = "ambiguous_window_source"
                original_match, original_match_reason = _match_original(
                    originals, {"name": requested_name}, requested, slot, period
                )
            elif new_row is None:
                new_valid = False
                new_value = None
                new_reason = "window_not_computed"
                original_match, original_match_reason = _match_original(
                    originals, {"name": requested_name}, requested, slot, period
                )
            else:
                new_valid = bool(new_row.get("valid"))
                new_value = (
                    float(new_row["value"])
                    if new_valid and new_row.get("value") is not None
                    else None
                )
                new_reason = cast(str | None, new_row.get("reason"))
                original_match, original_match_reason = _match_original(
                    originals, new_row, requested, slot, period
                )
            original_payload = cast(
                Mapping[str, Any] | None,
                original_match["payload"] if original_match is not None else None,
            )
            original_valid = bool(original_payload.get("valid")) if original_payload else False
            original_value = (
                float(cast(Any, original_payload["value"]))
                if original_valid
                and original_payload is not None
                and original_payload.get("value") is not None
                else None
            )
            original_unit = original_payload.get("unit") if original_payload else None
            original_calibration = (
                original_payload.get("calibration_version") if original_payload else None
            )
            original_plane = (
                original_payload.get("reference_plane") if original_payload else None
            )
            original_reason = (
                (original_payload.get("reason") or None)
                if original_payload is not None and not original_valid
                else (
                    None
                    if original_payload is not None
                    else (original_match_reason or "original_window_missing")
                )
            )
            difference = None
            difference_reason = None
            new_unit = new_row.get("unit") if new_row is not None else None
            new_calibration = new_row.get("calibration_version") if new_row is not None else None
            new_plane = new_row.get("reference_plane") if new_row is not None else None
            if not new_valid or new_value is None:
                difference_reason = new_reason or "new_window_invalid"
            elif original_payload is None:
                difference_reason = original_match_reason or "original_window_missing"
            elif not original_valid or original_value is None:
                difference_reason = original_reason or "original_invalid"
            elif original_unit is None or new_unit is None:
                difference_reason = "unit_missing"
            elif original_unit != new_unit:
                difference_reason = "unit_mismatch"
            elif original_calibration is None or new_calibration is None:
                difference_reason = "calibration_missing"
            elif original_calibration != new_calibration:
                difference_reason = "calibration_mismatch"
            elif original_plane is None or new_plane is None:
                difference_reason = "reference_plane_missing"
            elif original_plane != new_plane:
                difference_reason = "reference_plane_mismatch"
            else:
                difference = new_value - original_value
            window_rows.append(
                {
                    "name": new_row.get("name", requested["name"])
                    if new_row is not None
                    else requested["name"],
                    "start_s": float(
                        cast(Any, new_row.get("start_s"))
                        if new_row is not None
                        else slot * period + requested["start_s"]
                    ),
                    "stop_s": float(
                        cast(Any, new_row.get("stop_s"))
                        if new_row is not None
                        else slot * period + requested["stop_s"]
                    ),
                    "relative_start_s": requested["start_s"],
                    "relative_stop_s": requested["stop_s"],
                    "unit": new_unit,
                    "original": original_value,
                    "original_valid": original_valid,
                    "original_reason": original_reason,
                    "original_window": None
                    if original_payload is None
                    else {
                        "name": original_payload.get("name"),
                        "start_s": float(cast(Any, original_payload.get("start_s"))),
                        "stop_s": float(cast(Any, original_payload.get("stop_s"))),
                        "unit": original_unit,
                        "calibration_version": original_calibration,
                        "reference_plane": original_plane,
                        "window_source_device": original_payload.get(
                            "window_source_device"
                        ),
                        "source_commit_id": original_match.get("commit_id")
                        if original_match is not None
                        else None,
                        "source_row_index": original_match.get("row_index")
                        if original_match is not None
                        else None,
                    },
                    "new": new_value,
                    "new_valid": new_valid,
                    "new_reason": new_reason,
                    "difference": difference,
                    "difference_reason": difference_reason,
                    "calibration_version": new_calibration,
                    "reference_plane": new_plane,
                    "window_source_device": (
                        new_row.get("window_source_device")
                        if new_row is not None
                        and new_row.get("window_source_device") is not None
                        else requested.get("window_source_device")
                    ),
                    "weights": list(new_row.get("weights", [])) if new_row is not None else [],
                    "quantized": bool(new_row.get("quantized", False))
                    if new_row is not None
                    else bool(new_channel.quantized),
                    "exact_analog": bool(new_row.get("exact_analog", True))
                    if new_row is not None
                    else not bool(new_channel.quantized),
                    "triggers_control": bool(new_row.get("triggers_control", False))
                    if new_row is not None
                    else False,
                    "delivery": {
                        "delivered": delivered,
                        "pending": pending_payload is not None and not delivered,
                        "measured_s": float(rec_payload["measured_s"])
                        if rec_payload
                        else (float(pending_payload["measured_s"]) if pending_payload else None),
                        "available_s": float(rec_payload["available_s"])
                        if rec_payload
                        else (float(pending_payload["available_s"]) if pending_payload else None),
                        "delivered_s": float(rec_payload["delivered_s"])
                        if rec_payload and rec_payload.get("delivered_s") is not None
                        else None,
                        "quantized": bool(rec_payload.get("quantized", False))
                        if rec_payload
                        else False,
                    },
                }
            )
        rows.append(
            {
                "detector": channel_id,
                "setting": plan.setting,
                "repeat": report_source.repeat,
                "slot": slot,
                "source": {"commit_id": plan.commit_id, "block_id": None},
                "delivery": {
                    "delivered": delivered,
                    "pending": pending_payload is not None and not delivered,
                    "record": None
                    if rec_payload is None
                    else {
                        "value": rec_payload.get("value"),
                        "normalized_value": rec_payload.get("normalized_value"),
                        "unit": rec_payload.get("unit"),
                        "measured_s": rec_payload.get("measured_s"),
                        "available_s": rec_payload.get("available_s"),
                        "delivered_s": rec_payload.get("delivered_s"),
                        "quantized": rec_payload.get("quantized"),
                        "saturated": rec_payload.get("saturated"),
                        "valid": rec_payload.get("valid"),
                        "reason": rec_payload.get("reason"),
                    },
                },
                "clock": _clock_dict(new_channel.clock),
                "calibration_version": report_source.calibration_version,
                "windows": window_rows,
            }
        )
    # Compact recomputed waveform blocks for sample/ADC verification.
    block_views: list[dict[str, Any]] = []
    for block in result.waveforms:
        if str(block.get("detector")) != channel_id:
            continue
        slot = int(block.get("slot", 0))
        if not (selection_start <= slot < output_end):
            continue
        samples_payload = block.get("samples", {}) or {}
        block_views.append(
            {
                "slot": slot,
                "detector": channel_id,
                "quantized": bool(block.get("quantized", False)),
                "sample_count": int(block.get("sample_count", 0)),
                "times_s": list(samples_payload.get("times_s", [])),
                "sample_indices": list(samples_payload.get("sample_indices", [])),
                "codes": list(samples_payload.get("codes", [])),
                "reconstructed_v": list(samples_payload.get("reconstructed_v", [])),
                "missing": list(samples_payload.get("missing", [])),
                "saturated": list(samples_payload.get("saturated", [])),
                "valid": bool(block.get("valid", False)),
                "reasons": list(block.get("reasons", [])),
                "delivered_s": block.get("delivered_s"),
                "response_hash": (block.get("response") or {}).get("content_hash"),
                "calibration_version": (block.get("calibration") or {}).get("version"),
                "adc": block.get("adc"),
            }
        )
    if normalized:
        summary = _report_summary(normalized, rows, report_source, missing)
    else:
        summary = {
            "requested_slots": selection_stop - selection_start,
            "rows": len(rows),
            "coverage_complete": len(missing) == 0,
            "missing_reasons": {},
            "windows": {},
            "units": {"new": [], "original": []},
        }
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if checkpoint_used is not None:
        truly_reused = int(checkpoint_used)
        replayed_prefix = max(0, history_start - int(checkpoint_used))
    else:
        truly_reused = 0
        replayed_prefix = history_start
    new_model_slots = max(0, output_end - history_start)
    recompute_meta = {
        "execution": "local_zero_change" if zero_change else plan.execution,
        "mode": result.mode,
        "fallback_reason": (
            "checkpoint_unusable"
            if checkpoint_skipped
            else (plan.fallback_reason or result.fallback_reason)
        ),
        "checkpoint_skipped": checkpoint_skipped,
        "effective_change": bool(plan.change_summary.get("effective_change", True)),
        "checkpoint_used": checkpoint_used,
        "recomputed_from_slot": result.recomputed_from_slot,
        "history_start_slot": history_start,
        "model_effective_slot": plan.model_effective_slot,
        "output_end_slot": output_end,
        "selection_range": [selection_start, selection_stop],
        "output_range": list(plan.output_range) if plan.output_range else None,
        "truly_reused_slots": truly_reused,
        "replayed_prefix_slots": replayed_prefix,
        "new_model_slots": new_model_slots,
        "total_computed_slots": replayed_prefix + new_model_slots,
        # The strict frozen-input replay executes the optical trajectory from
        # slot 0 through output_end on every execution, so checkpoint filter
        # reuse is not an optical cache hit.
        "optical_replay_slots": int(sample_meta.get("optical_replay_slots", 0)),
        "optical_replay_ms": float(sample_meta.get("optical_replay_ms", 0.0)),
        "committed_read_ms": float(sample_meta.get("committed_read_ms", 0.0)),
        "cached_hit_slots": 0,
        "pairing": result.pairing
        if isinstance(result.pairing, dict)
        else dict(result.pairing or {}),
        "change_summary": patch_summary,
        "reset_history": bool(plan.change_summary.get("reset_history", False)),
        "grid_changed": bool(plan.change_summary.get("grid_changed", False))
        or bool((plan.pairing or {}).get("grid_changed", False)),
        "samples": sample_meta,
        "timing_ms": {
            "total": elapsed_ms,
            "replay_validation": sample_meta.get("replay_check_ms", 0.0),
        },
        "blocks": block_views,
        "pending": list(pending_entries.values()),
        "filter_state": {
            "sample_index": int(progress.response_state.sample_index)
            if progress is not None and progress.response_state is not None
            else None,
            "slot": int(progress.slot) if progress is not None else None,
        },
        "original_unchanged": True,
    }
    report = AnalysisReport(
        version="analysis_report_v1",
        source=report_source,
        windows=tuple(normalized),
        rows=tuple(rows),
        summary=summary,
        missing=tuple(missing),
        warnings=tuple(original_warnings),
        report_id="",
        recompute=recompute_meta,
    )
    canonical = report.to_dict()
    canonical.pop("report_id", None)
    recompute_part = canonical.get("recompute")
    if isinstance(recompute_part, dict):
        recompute_part.pop("timing_ms", None)
        recompute_part["samples"] = {
            k: v for k, v in (recompute_part.get("samples") or {}).items() if k != "replay_check_ms"
        }
    report_id = hashlib.sha256(
        json.dumps(
            canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        ).encode("utf-8")
    ).hexdigest()[:32]
    return AnalysisReport(
        version=report.version,
        source=report.source,
        windows=report.windows,
        rows=report.rows,
        summary=report.summary,
        missing=report.missing,
        warnings=report.warnings,
        report_id=report_id,
        recompute=report.recompute,
    )


__all__ = [
    "RECOMPUTE_PLAN_VERSION",
    "RecomputeError",
    "RecomputePlan",
    "build_readout_overrides",
    "plan_digest",
    "plan_recompute",
    "recompute_readout",
]
