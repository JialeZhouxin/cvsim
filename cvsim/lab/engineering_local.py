"""Local refinement for P5 engineering waveforms and causal feedback (V11b).

Recomputes only a chosen slot range from a committed checkpoint using the
stored response/filter state, pending delivery queue and ideal samples.  The
same-model full reference starts from slot 0.  Offline diagnostics never
mutate the original run, checkpoints or experiment; a changed sample grid is
reported as an independent, unpaired branch rather than claiming a replay of
the same noise trajectory.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

import numpy as np

from cvsim.lab.engineering_run import (
    EngineeringChannel,
    EngineeringLabError,
    LabEngineeringState,
    PreparedEngineeringRun,
    advance_lab_engineering,
    build_response_model,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    serialize_lab_state,
)
from cvsim.tdm.digitizer import AdcSpec
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    EngineeringRunState,
    advance_engineering,
    initialize_engineering_state,
)
from cvsim.tdm.errors import BudgetError, TdmError
from cvsim.tdm.response import ResponseError, ResponsePlan, ResponseState, initialize_response
from cvsim.tdm.timebase import CLOCK_VERSION, SampleClock, sample_times

LOCAL_REFINEMENT_VERSION = "local_refinement_v1"
_ALLOWED_OVERRIDE_KEYS = {
    "clock",
    "response_plan",
    "response_model",
    "adc",
    "quantized",
    "points_per_slot",
    "reset_history",
}


class LocalRefinementError(TdmError):
    """Structured local-refinement error."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "local_refinement_invalid",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


@dataclass
class LocalRefinementResult:
    state: LabEngineeringState
    records: tuple[dict[str, Any], ...]
    windows: tuple[dict[str, Any], ...]
    waveforms: tuple[dict[str, Any], ...]
    controls: tuple[dict[str, Any], ...]
    events: tuple[dict[str, Any], ...]
    visible: dict[str, Any] | None
    slot_range: tuple[int, int]
    checkpoint_used: int | None
    recomputed_from_slot: int
    reused_prefix_slots: int
    mode: str
    fallback_reason: str | None
    pairing: dict[str, Any]
    original_unchanged: bool
    derived_id: str
    summary: dict[str, Any]


@dataclass
class FeedbackRefinementResult:
    state: EngineeringRunState
    public_records: tuple[dict[str, Any], ...]
    controls: tuple[dict[str, Any], ...]
    events: tuple[dict[str, Any], ...]
    visible_status: str
    slot_range: tuple[int, int]
    checkpoint_used: int | None
    recomputed_from_slot: int
    reused_prefix_slots: int
    mode: str
    fallback_reason: str | None


def _validate_range(start_slot: int, stop_slot: int) -> tuple[int, int]:
    for name, value in (("start_slot", start_slot), ("stop_slot", stop_slot)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise LocalRefinementError(f"{name} must be a non-negative integer")
    if stop_slot <= start_slot:
        raise LocalRefinementError("stop_slot must be greater than start_slot")
    return int(start_slot), int(stop_slot)


def _window_list_from_change(raw: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    raw_windows = raw.get("windows")
    raw_window = raw.get("window")
    if raw_windows is None and isinstance(raw_window, Mapping):
        return [copy.deepcopy(dict(raw_window))]
    if raw_windows is None:
        return None
    if isinstance(raw_windows, (str, bytes)) or not isinstance(raw_windows, Sequence):
        raise LocalRefinementError(
            "windows 变更必须是窗口对象数组", code="invalid_windows"
        )
    out: list[dict[str, Any]] = []
    for index, item in enumerate(raw_windows):
        if not isinstance(item, Mapping):
            raise LocalRefinementError(
                f"windows[{index}] 必须是对象", code="invalid_windows"
            )
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise LocalRefinementError(
                f"windows[{index}] 缺少 name", code="invalid_windows"
            )
        out.append(copy.deepcopy(dict(item)))
    return out


def resolve_window_change_bindings(
    bindings: Sequence[Mapping[str, Any]],
    raw_change: Mapping[str, Any],
    windows_new: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, dict[str, Any]]]]:
    """Resolve which compiled window source devices a window change targets.

    Returns the selected bindings and ``{window_source_device: {window_name:
    new_window}}`` updates.  Same-named windows from different source devices
    require explicit binding/target/channel/source disambiguation.
    """

    new_by_name: dict[str, dict[str, Any]] = {}
    for item in windows_new:
        if not isinstance(item, Mapping):
            raise LocalRefinementError("窗口定义必须是对象", code="invalid_windows")
        name = str(item.get("name", "")).strip()
        if not name:
            raise LocalRefinementError("窗口定义缺少 name", code="invalid_windows")
        new_by_name[name] = copy.deepcopy(dict(item))
    if not new_by_name:
        raise LocalRefinementError(
            "窗口变更需要至少一个窗口定义", code="invalid_change"
        )
    normalized = [dict(b) for b in bindings if isinstance(b, Mapping)]
    if not normalized:
        return [], {}
    binding_id = raw_change.get("binding_id")
    target = raw_change.get("target")
    channel = raw_change.get("channel")
    source_device = raw_change.get("window_source_device")
    explicit_target = binding_id is not None or target is not None
    if binding_id is not None:
        selected = [
            b
            for b in normalized
            if str(b.get("binding_id")) == str(binding_id)
            and str(b.get("window_name")) in new_by_name
        ]
    elif target is not None:
        selected = [
            b
            for b in normalized
            if f"{b.get('physical_leaf')}.{b.get('param')}" == str(target)
            and str(b.get("window_name")) in new_by_name
        ]
    else:
        selected = [
            b for b in normalized if str(b.get("window_name")) in new_by_name
        ]
    if channel is not None:
        selected = [b for b in selected if str(b.get("channel")) == str(channel)]
    if source_device is not None:
        selected = [
            b
            for b in selected
            if str(b.get("window_source_device")) == str(source_device)
        ]
    if not selected:
        if explicit_target:
            raise LocalRefinementError(
                "控制窗变更没有匹配任何工程控制绑定",
                code="unknown_control_target",
                details={
                    "binding_id": binding_id,
                    "target": target,
                    "bindings": [b.get("binding_id") for b in normalized],
                },
            )
        raise LocalRefinementError(
            "新窗口定义没有覆盖任何已绑定的控制窗",
            code="unsupported_feedback_combination",
            details={
                "bound_windows": sorted(
                    {str(b.get("window_name")) for b in normalized}
                ),
                "windows": sorted(new_by_name),
            },
        )
    for name in new_by_name:
        selected_sources = {
            str(b.get("window_source_device"))
            for b in selected
            if str(b.get("window_name")) == name
            and b.get("window_source_device") is not None
        }
        all_sources = {
            str(b.get("window_source_device"))
            for b in normalized
            if str(b.get("window_name")) == name
            and b.get("window_source_device") is not None
        }
        ambiguous = len(selected_sources) > 1 or (
            not explicit_target
            and channel is None
            and source_device is None
            and len(all_sources) > 1
        )
        if ambiguous:
            raise LocalRefinementError(
                f"窗口 {name!r} 来自多个来源设备，请明确 binding_id、target、"
                "channel 或 window_source_device",
                code="ambiguous_window_source",
                details={
                    "window_name": name,
                    "sources": sorted(selected_sources or all_sources),
                    "binding_ids": [
                        b.get("binding_id")
                        for b in selected
                        if str(b.get("window_name")) == name
                    ],
                },
            )
    updates: dict[str, dict[str, dict[str, Any]]] = {}
    for binding in selected:
        name = str(binding.get("window_name"))
        source = binding.get("window_source_device")
        if not source:
            raise LocalRefinementError(
                "编译计划缺少窗口来源设备，无法定位实际积分器",
                code="unknown_control_window",
                details={"window_name": name, "binding_id": binding.get("binding_id")},
            )
        updates.setdefault(str(source), {})[name] = copy.deepcopy(new_by_name[name])
    if not updates:
        raise LocalRefinementError(
            "编译计划缺少窗口来源设备，无法定位实际积分器",
            code="unknown_control_window",
            details={"windows": sorted(new_by_name)},
        )
    affected: list[dict[str, Any]] = []
    for binding in normalized:
        source = str(binding.get("window_source_device") or "")
        name = str(binding.get("window_name") or "")
        if source in updates and name in updates[source]:
            affected.append(binding)
    return affected, updates


def _target_signal_chain_devices(
    graph_raw: Mapping[str, Any],
    run: PreparedEngineeringRun,
    channel_id: str,
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """Return flattened devices on the physical readout chain of ``channel_id``."""

    from cvsim.tdm.signal_compiler import _Expander
    from cvsim.tdm.signal_graph import parse_signal_graph

    try:
        parsed = parse_signal_graph(copy.deepcopy(dict(graph_raw)))
        expander = _Expander(parsed)
        expander.expand()
    except Exception:  # noqa: BLE001
        return {}, {}
    flat = expander.flat
    mixers: set[str] = set()
    for binding in expander.bindings:
        if str(binding.physical_instance) == channel_id and str(binding.port) == "signal":
            mixers.add(".".join(binding.device_path))
    for name, candidate in flat.items():
        if (
            candidate.kind == "mixer_beamsplitter"
            and str(candidate.physical_leaf or "") == channel_id
        ):
            mixers.add(name)
    signal_plan = getattr(run, "signal_plan", None)
    for item in getattr(signal_plan, "bindings_resolved", ()) or ():
        if (
            isinstance(item, Mapping)
            and str(item.get("physical_instance")) == channel_id
            and str(item.get("graph_port")) == "signal"
        ):
            resolved = str(item.get("resolved_device"))
            if resolved in flat:
                mixers.add(resolved)
    if not mixers:
        return {}, {}
    outgoing: dict[str, set[str]] = {}
    for conn in expander.connections:
        outgoing.setdefault(conn.source[0], set()).add(conn.target[0])
    reached: set[str] = set(mixers)
    stack = list(mixers)
    while stack:
        current = stack.pop()
        current_device = flat.get(current)
        if current_device is None or current_device.kind == "integrator":
            continue
        for nxt in outgoing.get(current, set()):
            if nxt not in reached and nxt in flat:
                reached.add(nxt)
                stack.append(nxt)
    raw_by_id = {
        str(dev.get("id")): dev
        for dev in (graph_raw.get("devices") or [])
        if isinstance(dev, dict) and dev.get("id") is not None
    }
    kinds = {name: flat[name].kind for name in reached}
    raw_devices = {
        name: raw_by_id[name] for name in reached if name in raw_by_id
    }
    return kinds, raw_devices


def _apply_signal_graph_bandwidth(
    graph_raw: Mapping[str, Any],
    run: PreparedEngineeringRun,
    channel_id: str,
    bandwidth: float,
) -> int:
    kinds, raw_devices = _target_signal_chain_devices(graph_raw, run, channel_id)
    filters = [
        dev for name, dev in raw_devices.items() if kinds.get(name) == "linear_filter"
    ]
    if filters:
        for dev in filters:
            params = dev.get("params")
            if not isinstance(params, dict):
                params = {}
                dev["params"] = params
            params["fc_hz"] = float(bandwidth)
            if "bandwidth_hz" in params:
                params["bandwidth_hz"] = float(bandwidth)
        return len(filters)
    for kind in ("transimpedance", "photodiode"):
        candidates = [
            dev
            for name, dev in raw_devices.items()
            if kinds.get(name) == kind
            and isinstance(dev.get("params"), dict)
            and "bandwidth_hz" in dev["params"]
        ]
        if candidates:
            for dev in candidates:
                dev["params"]["bandwidth_hz"] = float(bandwidth)
            return len(candidates)
    return 0


def _apply_signal_graph_adc(
    graph_raw: Mapping[str, Any],
    run: PreparedEngineeringRun,
    channel_id: str,
    adc: Mapping[str, Any],
) -> int:
    kinds, raw_devices = _target_signal_chain_devices(graph_raw, run, channel_id)
    adc_devices = [dev for name, dev in raw_devices.items() if kinds.get(name) == "adc"]
    if not adc_devices:
        return 0
    params = {
        key: adc[key]
        for key in (
            "bits",
            "vmin",
            "vmax",
            "encoding",
            "saturation",
            "delivery_latency_s",
            "source",
        )
        if key in adc
    }
    if adc.get("encoding") == "explicit_device_codebook":
        params["thresholds"] = [float(v) for v in (adc.get("thresholds") or [])]
    for dev in adc_devices:
        dev["params"] = copy.deepcopy(params)
    return len(adc_devices)


def validate_feedback_readout_overrides(
    run: PreparedEngineeringRun,
    channel_id: str,
    overrides: Mapping[str, Mapping[str, Any]],
    summary: Mapping[str, Any],
) -> None:
    """Reject readout changes the frozen derived config cannot persist exactly."""

    patch_fields = {str(item) for item in (summary.get("fields") or [])}
    override = overrides.get(channel_id) or {}
    if "response_plan" in patch_fields:
        raise LocalRefinementError(
            "闭环派生实验不支持直接覆盖 response_plan",
            code="unsupported_readout_change",
            details={"field": "response_plan", "channel": channel_id},
        )
    if "clock" in override:
        clock = override["clock"]
        if not isinstance(clock, SampleClock):
            raise LocalRefinementError(
                "clock 覆盖必须是 SampleClock", code="invalid_clock_override"
            )
        if len(run.channels) > 1:
            raise LocalRefinementError(
                "闭环派生配置的全局 time_base 无法只覆盖目标通道时钟",
                code="unsupported_readout_change",
                details={
                    "field": "clock",
                    "channel": channel_id,
                    "reason": "per_channel_clock_not_persistable",
                },
            )
        if float(clock.drift) != 0.0:
            raise LocalRefinementError(
                "闭环派生配置的响应离散化基于名义采样周期，不支持非零 drift",
                code="unsupported_readout_change",
                details={"field": "clock.drift", "channel": channel_id},
            )
        if bool(getattr(clock, "allow_reversal", False)):
            raise LocalRefinementError(
                "闭环派生工程配置无法持久化 allow_reversal=true",
                code="unsupported_readout_change",
                details={"field": "clock.allow_reversal", "channel": channel_id},
            )
        if str(clock.version) != CLOCK_VERSION:
            raise LocalRefinementError(
                "闭环派生工程配置只支持 clock_v1 时钟版本",
                code="unsupported_readout_change",
                details={"field": "clock.version", "channel": channel_id},
            )
    if override.get("quantized") is False and "adc" not in patch_fields:
        raise LocalRefinementError(
            "闭环派生配置无法表达保留 ADC 配置但关闭量化",
            code="unsupported_readout_change",
            details={"field": "quantized", "channel": channel_id},
        )
    if "bandwidth_hz" in patch_fields:
        channel = run.channels.get(channel_id)
        if channel is not None and float(channel.clock.drift) != 0.0:
            raise LocalRefinementError(
                "闭环派生配置无法在非零时钟漂移下保持带宽响应离散化一致",
                code="unsupported_readout_change",
                details={"field": "bandwidth_hz", "channel": channel_id},
            )
    if "adc" in patch_fields and override.get("adc") is None:
        signal_plan = getattr(run, "signal_plan", None)
        chain = (getattr(signal_plan, "receiver_chains", {}) or {}).get(channel_id)
        if isinstance(chain, Mapping) and "adc" in chain:
            raise LocalRefinementError(
                "信号图接收链暂不支持通过闭环派生配置移除 ADC",
                code="unsupported_readout_change",
                details={"field": "adc", "channel": channel_id},
            )


def _same_number(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return math.isclose(float(left), float(right), rel_tol=1e-9, abs_tol=1e-18)


def _validate_variant_readout_channel(
    run: PreparedEngineeringRun,
    channel_id: str,
    overrides: Mapping[str, Mapping[str, Any]],
    variant: PreparedEngineeringRun,
) -> None:
    expected_run, _ = _apply_channel_overrides(
        run, overrides, start_slot=0, stop_slot=2
    )
    expected = expected_run.channels[channel_id]
    actual = variant.channels.get(channel_id)
    if actual is None:
        raise LocalRefinementError(
            f"派生工程缺少接收链 {channel_id!r}", code="invalid_derived_config"
        )
    problems: list[str] = []
    ec, ac = expected.clock, actual.clock
    if str(ec.name) != str(ac.name):
        problems.append("clock.name")
    if not _same_number(ec.period_s, ac.period_s):
        problems.append("clock.period_s")
    if not _same_number(ec.origin_s, ac.origin_s):
        problems.append("clock.origin_s")
    if not _same_number(ec.drift, ac.drift):
        problems.append("clock.drift")
    if dict(ec.jitter) != dict(ac.jitter):
        problems.append("clock.jitter")
    if tuple(ec.missing) != tuple(ac.missing):
        problems.append("clock.missing")
    if bool(ec.allow_reversal) != bool(ac.allow_reversal):
        problems.append("clock.allow_reversal")
    if str(ec.source) != str(ac.source):
        problems.append("clock.source")
    if str(ec.version) != str(ac.version):
        problems.append("clock.version")
    ep, ap = expected.response_plan, actual.response_plan
    if ep is None or ap is None:
        if ep is not ap:
            problems.append("response_plan")
    else:
        if ep.kind != ap.kind:
            problems.append("response_plan.kind")
        for field in (
            "dt",
            "fc_hz",
            "dc_gain",
            "delay_s",
            "electronic_noise_var",
            "shared_noise_var",
        ):
            if not _same_number(getattr(ep, field), getattr(ap, field)):
                problems.append(f"response_plan.{field}")
        for field in (
            "fir_coeffs",
            "unit",
            "initial_state",
            "shared_noise_id",
            "injection_reference_plane",
            "version",
        ):
            if getattr(ep, field) != getattr(ap, field):
                problems.append(f"response_plan.{field}")
    if expected.adc != actual.adc:
        problems.append("adc")
    if bool(expected.quantized) != bool(actual.quantized):
        problems.append("quantized")
    if problems:
        raise LocalRefinementError(
            "派生工程配置未能复现规范化接收链覆盖",
            code="invalid_derived_config",
            details={"channel": channel_id, "fields": problems},
        )


def build_feedback_run_variant(
    run: PreparedEngineeringRun,
    prepared: Any,
    raw_change: Mapping[str, Any],
    *,
    change: Mapping[str, Any] | None = None,
) -> tuple[PreparedEngineeringRun, dict[str, Any]]:
    """Build a derived engineering run for a frozen-config change.

    The parent run and its stored config are never mutated.  The variant is
    re-prepared through the normal preparation path so fingerprints,
    calibration, channels and signal-plan bindings are rebuilt consistently.
    """
    from cvsim.tdm.network_io import dump_design
    from cvsim.tdm.signal_compiler import compile_signal_graph
    from cvsim.tdm.signal_graph import parse_signal_graph

    if not isinstance(run, PreparedEngineeringRun):
        raise LocalRefinementError("run must be PreparedEngineeringRun")
    stored = run.stored_config
    if not isinstance(stored, Mapping):
        raise LocalRefinementError("engineering run missing stored config")
    config_raw = copy.deepcopy(dict(stored.get("config", {}) or {}))
    graph_initial = stored.get("signal_graph")
    graph_raw: dict[str, Any] | None = (
        cast(dict[str, Any], copy.deepcopy(dict(graph_initial)))
        if isinstance(graph_initial, Mapping)
        else None
    )
    graph_mutated = False
    old_signal_plan = getattr(run, "signal_plan", None)
    old_receivers = set(getattr(old_signal_plan, "receiver_chains", {}) or {})
    meta: dict[str, Any] = {
        "variant_kind": None,
        "changed_channels": [],
        "changed_windows": [],
        "control_binding": None,
        "rebuilt_calibration": True,
        "parent_config_hash": str(run.stored_config_hash),
        "parent_fingerprint": str(run.engineering_fingerprint),
    }
    readout_validation: tuple[str, dict[str, dict[str, Any]]] | None = None
    kind = str((change or raw_change).get("kind", raw_change.get("kind", ""))).lower()
    if not kind:
        kind = str(raw_change.get("change_kind", "")).lower()
    # Support callers passing a structured summary/raw change with kind aliases.
    windows_new = _window_list_from_change(raw_change)
    if kind in {"window", "offline_window", "rewindow", "control_window"} and windows_new:
        bindings_for_windows = list(
            getattr(old_signal_plan, "window_control_bindings", ()) or ()
        )
        if not bindings_for_windows:
            # Legacy single-chain projects have no compiled binding evidence and
            # keep the historical name-based global template merge.
            old_windows = [dict(w) for w in (run.spec.windows or ())]
            template_updates = {
                str(item.get("name")): copy.deepcopy(item)
                for item in windows_new
                if isinstance(item, Mapping) and item.get("name")
            }
            merged_global: list[dict[str, Any]] = []
            seen_names: set[str] = set()
            for item in old_windows:
                name = str(item.get("name"))
                if name in template_updates:
                    merged_global.append(copy.deepcopy(template_updates[name]))
                    seen_names.add(name)
                else:
                    merged_global.append(copy.deepcopy(item))
            for name, item in template_updates.items():
                if name not in seen_names:
                    merged_global.append(copy.deepcopy(item))
            config_raw["windows"] = merged_global
        if graph_raw is not None:
            graph_copy = copy.deepcopy(graph_raw)
            updated_devices = 0
            if bindings_for_windows:
                _selected, updates = resolve_window_change_bindings(
                    bindings_for_windows, raw_change, windows_new
                )
                for dev in graph_copy.get("devices", []) or []:
                    if not isinstance(dev, dict) or dev.get("kind") != "integrator":
                        continue
                    dev_id = str(dev.get("id"))
                    pending_updates = updates.get(dev_id)
                    if not pending_updates:
                        continue
                    params = dev.setdefault("params", {})
                    if not isinstance(params, dict):
                        continue
                    old_integ_windows = [
                        copy.deepcopy(dict(w))
                        for w in (params.get("windows") or [])
                        if isinstance(w, Mapping)
                    ]
                    new_integ_windows: list[dict[str, Any]] = []
                    applied: set[str] = set()
                    for item in old_integ_windows:
                        name = str(item.get("name"))
                        if name in pending_updates:
                            new_integ_windows.append(
                                copy.deepcopy(pending_updates[name])
                            )
                            applied.add(name)
                        else:
                            new_integ_windows.append(item)
                    for name, spec in pending_updates.items():
                        if name not in applied:
                            new_integ_windows.append(copy.deepcopy(spec))
                    params["windows"] = new_integ_windows
                    updated_devices += 1
            else:
                # Legacy requests without compiled control bindings keep the
                # historical single-chain behavior.
                for dev in graph_copy.get("devices", []) or []:
                    if isinstance(dev, dict) and dev.get("kind") == "integrator":
                        params = dev.setdefault("params", {})
                        if isinstance(params, dict):
                            params["windows"] = [
                                copy.deepcopy(w) for w in windows_new
                            ]
                            updated_devices += 1
            if updated_devices:
                graph_raw = graph_copy
                graph_mutated = True
        meta["variant_kind"] = "control_window"
        meta["changed_windows"] = [
            str(w.get("name")) for w in windows_new
        ]
    if kind in {"readout", "receiver", "detector", "engineering"}:
        channel_id = raw_change.get("channel")
        patch = raw_change.get("patch")
        if not isinstance(channel_id, str) or not channel_id:
            raise LocalRefinementError(
                "readout 变更需要 channel", code="invalid_change"
            )
        if not isinstance(patch, Mapping):
            raise LocalRefinementError(
                "readout 变更需要 patch 对象", code="invalid_change"
            )
        from cvsim.lab.experiment_recompute import RecomputeError, build_readout_overrides

        try:
            overrides, patch_summary = build_readout_overrides(run, channel_id, patch)
        except RecomputeError as exc:
            raise LocalRefinementError(
                exc.message, code=exc.code, details=exc.details
            ) from exc
        validate_feedback_readout_overrides(run, channel_id, overrides, patch_summary)
        readout_validation = (channel_id, dict(overrides))
        channel_override = overrides.get(channel_id) or {}
        receivers = config_raw.get("receivers")
        if not isinstance(receivers, dict) or channel_id not in receivers:
            raise LocalRefinementError(
                f"实验中没有接收链 {channel_id!r}", code="unknown_channel"
            )
        chain = receivers[channel_id]
        if not isinstance(chain, dict):
            raise LocalRefinementError("接收链配置无效", code="invalid_config")
        old_chain = copy.deepcopy(chain)
        changed_fields = [
            field_name
            for field_name in (
                "bandwidth_hz",
                "adc",
                "quantized",
                "clock",
                "response_plan",
                "reset_history",
            )
            if field_name in patch
        ]
        if "bandwidth_hz" in patch:
            response_override = channel_override.get("response_plan")
            if not isinstance(response_override, ResponsePlan) or response_override.fc_hz is None:
                raise LocalRefinementError(
                    "带宽覆盖缺少规范化响应模型", code="invalid_derived_config"
                )
            bandwidth = float(response_override.fc_hz)
            electronic = chain.setdefault("electronic", {})
            if not isinstance(electronic, dict):
                raise LocalRefinementError("electronic 配置无效", code="invalid_config")
            electronic["bandwidth_hz"] = bandwidth
            if graph_raw is not None:
                updated_filters = _apply_signal_graph_bandwidth(
                    graph_raw, run, channel_id, bandwidth
                )
                if updated_filters:
                    graph_mutated = True
        if "clock" in channel_override:
            clock = channel_override["clock"]
            if not isinstance(clock, SampleClock):
                raise LocalRefinementError(
                    "clock 覆盖必须是 SampleClock", code="invalid_clock_override"
                )
            time_base = config_raw.setdefault("time_base", {})
            if not isinstance(time_base, dict):
                raise LocalRefinementError("time_base 配置无效", code="invalid_config")
            time_base["sample_rate_hz"] = 1.0 / float(clock.period_s)
            time_base["sample_clock"] = {
                "name": clock.name,
                "origin_s": float(clock.origin_s),
                "drift": float(clock.drift),
                "jitter": {
                    str(int(index)): float(value)
                    for index, value in sorted(dict(clock.jitter).items())
                },
                "missing": [int(index) for index in clock.missing],
                "allow_reversal": bool(getattr(clock, "allow_reversal", False)),
                "source": str(clock.source),
                "version": str(clock.version),
            }
        if "adc" in patch:
            adc_raw = channel_override.get("adc")
            if adc_raw is None:
                chain.pop("adc", None)
            elif isinstance(adc_raw, Mapping):
                from cvsim.tdm.engineering import parse_receiver_adc

                try:
                    canonical_adc = parse_receiver_adc(
                        dict(adc_raw), location="readout_patch"
                    )
                except Exception as exc:  # noqa: BLE001
                    raise LocalRefinementError(
                        f"ADC 变更无效：{exc}", code="invalid_adc_override"
                    ) from exc
                chain["adc"] = copy.deepcopy(canonical_adc)
                if graph_raw is not None:
                    updated_adcs = _apply_signal_graph_adc(
                        graph_raw, run, channel_id, canonical_adc
                    )
                    if updated_adcs:
                        graph_mutated = True
            else:
                raise LocalRefinementError(
                    "adc 必须是对象或 null", code="invalid_adc_override"
                )
        # ``quantized`` is derivable from ADC presence in the persisted
        # engineering config; non-representable toggles were rejected above.
        meta["variant_kind"] = "readout"
        meta["changed_channels"] = [channel_id]
        meta["changed_fields"] = changed_fields
        meta["channel_changed"] = {
            "channel": channel_id,
            "old": {
                "bandwidth_hz": (
                    old_chain.get("electronic", {}) or {}
                ).get("bandwidth_hz"),
                "adc": old_chain.get("adc"),
            },
            "new": {
                "bandwidth_hz": (
                    chain.get("electronic", {}) or {}
                ).get("bandwidth_hz"),
                "adc": chain.get("adc"),
            },
        }
    if kind in {"control_delay", "delay_control", "feedback_delay"}:
        bindings = list(getattr(old_signal_plan, "window_control_bindings", ()) or ())
        if not bindings:
            raise LocalRefinementError(
                "实验没有工程窗口控制绑定，不能修改控制延迟",
                code="feedback_unavailable",
            )
        binding_id = raw_change.get("binding_id")
        target = raw_change.get("target")
        selected: Mapping[str, Any] | None = None
        for item in bindings:
            if binding_id is not None and str(item.get("binding_id")) == str(binding_id):
                selected = item
                break
            if target is not None and (
                f"{item.get('physical_leaf')}.{item.get('param')}" == str(target)
            ):
                selected = item
                break
        if selected is None:
            if binding_id is not None or target is not None:
                raise LocalRefinementError(
                    "未知的工程控制绑定", code="unknown_policy_target"
                )
            unique = {
                (
                    str(item.get("physical_leaf")),
                    str(item.get("param")),
                    str(item.get("binding_id")),
                )
                for item in bindings
            }
            if len(unique) != 1:
                raise LocalRefinementError(
                    "存在多个工程控制绑定，请指定 binding_id 或 target",
                    code="ambiguous_control_target",
                )
            selected = bindings[0]
        if graph_raw is None:
            raise LocalRefinementError(
                "控制延迟变更需要信号图配置", code="feedback_unavailable"
            )
        graph_copy = copy.deepcopy(graph_raw)
        device_by_id = {
            str(dev.get("id")): dev
            for dev in graph_copy.get("devices", []) or []
            if isinstance(dev, dict)
        }
        driver_id = selected.get("target_device")
        controller_id = selected.get("controller_device")
        if "computation_delay_s" in raw_change:
            raw_value = raw_change.get("computation_delay_s")
            value = float(cast(Any, raw_value if raw_value is not None else 0.0))
            if not math.isfinite(value) or value < 0.0:
                raise LocalRefinementError(
                    "computation_delay_s 不能为负", code="invalid_change"
                )
            dev = device_by_id.get(str(controller_id))
            if dev is None:
                raise LocalRefinementError(
                    f"找不到控制器器件 {controller_id!r}",
                    code="unknown_control_target",
                )
            dev.setdefault("params", {})["computation_delay_s"] = value
        delay_keys = (
            "driver_delay_s",
            "delay_s",
            "value",
            "control_delay_s",
        )
        if any(key in raw_change for key in delay_keys):
            if "driver_delay_s" in raw_change:
                value = float(cast(Any, raw_change.get("driver_delay_s")))
            elif "delay_s" in raw_change:
                value = float(cast(Any, raw_change.get("delay_s")))
            elif "control_delay_s" in raw_change:
                value = float(cast(Any, raw_change.get("control_delay_s")))
                dev_c = device_by_id.get(str(controller_id))
                if dev_c is not None:
                    dev_c.setdefault("params", {})["computation_delay_s"] = 0.0
            else:
                value = float(cast(Any, raw_change.get("value")))
            if not math.isfinite(value) or value < 0.0:
                raise LocalRefinementError(
                    "driver_delay_s 不能为负", code="invalid_change"
                )
            dev = device_by_id.get(str(driver_id))
            if dev is None:
                raise LocalRefinementError(
                    f"找不到驱动器件 {driver_id!r}",
                    code="unknown_control_target",
                )
            dev.setdefault("params", {})["delay_s"] = value
        graph_raw = graph_copy
        graph_mutated = True
        meta["variant_kind"] = "control_delay"
        meta["control_binding"] = dict(selected)
        meta["changed_fields"] = [key for key in delay_keys if key in raw_change]
    if kind in {"control_gain", "controller_gain"}:
        bindings = list(getattr(old_signal_plan, "window_control_bindings", ()) or ())
        if not bindings:
            raise LocalRefinementError(
                "实验没有工程窗口控制绑定，不能修改控制器增益",
                code="feedback_unavailable",
            )
        selected = bindings[0]
        binding_id = raw_change.get("binding_id")
        target = raw_change.get("target")
        for item in bindings:
            if binding_id is not None and str(item.get("binding_id")) == str(binding_id):
                selected = item
                break
            if target is not None and (
                f"{item.get('physical_leaf')}.{item.get('param')}" == str(target)
            ):
                selected = item
                break
        if graph_raw is None:
            raise LocalRefinementError(
                "控制器增益变更需要信号图配置", code="feedback_unavailable"
            )
        graph_copy = copy.deepcopy(graph_raw)
        controller_id = selected.get("controller_device")
        for dev in graph_copy.get("devices", []) or []:
            if isinstance(dev, dict) and str(dev.get("id")) == str(controller_id):
                params = dev.setdefault("params", {})
                if "gain" in raw_change:
                    params["gain"] = float(cast(Any, raw_change["gain"]))
                if "offset" in raw_change:
                    params["offset"] = float(cast(Any, raw_change["offset"]))
        graph_raw = graph_copy
        graph_mutated = True
        meta["variant_kind"] = "control_gain"
        meta["control_binding"] = dict(selected)
    if meta["variant_kind"] is None:
        raise LocalRefinementError(
            f"不支持的冻结工程配置变更类型 {kind!r}", code="unsupported_change_kind"
        )
    new_receiver_chains: dict[str, Any] = {}
    if graph_raw is not None:
        compile_bindings = None
        if run.project is not None and getattr(run.project, "flat", None) is not None:
            try:
                compile_bindings = run.project.flat.source_map.to_dict()
            except Exception:  # noqa: BLE001
                compile_bindings = None
        compiled_plan = compile_signal_graph(
            parse_signal_graph(copy.deepcopy(graph_raw)),
            prepared.setting_runs[0].plan,
            bindings=compile_bindings,
        )
        new_receiver_chains = copy.deepcopy(compiled_plan.receiver_chains)
        if compiled_plan.windows:
            config_raw["windows"] = [copy.deepcopy(w) for w in compiled_plan.windows]
    receivers = config_raw.setdefault("receivers", {})
    if not isinstance(receivers, dict):
        raise LocalRefinementError("工程配置 receivers 无效", code="invalid_config")
    # Signal-graph chains are recompiled by prepare_engineering_run; keep only
    # the legacy shortcut chains in config_raw to avoid double definitions.
    for cid in old_receivers | set(new_receiver_chains):
        receivers.pop(cid, None)
    config_raw.pop("slot_controls", None)
    base_design = copy.deepcopy(dump_design(prepared.design))
    settings = copy.deepcopy(dict(prepared.settings))
    try:
        variant = prepare_engineering_run(
            base_design,
            settings,
            engineering=config_raw,
            signal_graph=copy.deepcopy(graph_raw) if graph_raw is not None else None,
        )
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "invalid_derived_config")
        raise LocalRefinementError(
            f"派生工程配置准备失败：{exc}", code=code
        ) from exc
    if readout_validation is not None:
        validated_channel, validated_overrides = readout_validation
        _validate_variant_readout_channel(
            run, validated_channel, validated_overrides, variant
        )
    variant_signal_plan = getattr(variant, "signal_plan", None)
    meta.update(
        {
            "variant_fingerprint": str(variant.engineering_fingerprint),
            "variant_identity": str(variant.identity),
            "variant_prepared_fingerprint": str(variant.prepared.fingerprint),
            "variant_config_hash": str(variant.stored_config_hash),
            "variant_signal_plan_fingerprint": (
                str(variant_signal_plan.fingerprint)
                if variant_signal_plan is not None
                else None
            ),
        }
    )
    return variant, meta


def _samples_for_slot(
    ideal_samples_by_slot: Any,
    slot: int,
    channel_ids: Sequence[str],
) -> dict[str, float]:
    if callable(ideal_samples_by_slot):
        raw = ideal_samples_by_slot(slot)
    elif isinstance(ideal_samples_by_slot, Mapping):
        if slot not in ideal_samples_by_slot:
            raise LocalRefinementError(
                f"missing ideal samples for slot {slot}", code="missing_ideal_samples"
            )
        raw = ideal_samples_by_slot[slot]
    else:
        raise LocalRefinementError(
            "ideal_samples_by_slot must be a mapping or callable"
        )
    if isinstance(raw, Mapping):
        missing = [cid for cid in channel_ids if cid not in raw]
        if missing:
            raise LocalRefinementError(
                f"slot {slot} is missing ideal samples for {missing}",
                code="missing_ideal_samples",
            )
        return {cid: float(raw[cid]) for cid in channel_ids}
    raise LocalRefinementError(
        f"slot {slot} ideal samples must map channel id to value",
        code="missing_ideal_samples",
    )


def _grid_changed(
    old_clock: SampleClock,
    new_clock: SampleClock,
    start_slot: int,
    stop_slot: int,
    period_s: float,
) -> bool:
    if (
        float(old_clock.period_s) != float(new_clock.period_s)
        or float(old_clock.origin_s) != float(new_clock.origin_s)
        or float(old_clock.drift) != float(new_clock.drift)
        or dict(old_clock.jitter) != dict(new_clock.jitter)
        or tuple(old_clock.missing) != tuple(new_clock.missing)
        or bool(old_clock.allow_reversal) != bool(new_clock.allow_reversal)
    ):
        return True
    for slot in range(start_slot, stop_slot):
        start = slot * period_s
        stop = start + period_s
        a = sample_times(old_clock, start, stop)
        b = sample_times(new_clock, start, stop)
        if a.count != b.count:
            return True
        if not np.array_equal(np.asarray(a.indices), np.asarray(b.indices)):
            return True
        if not np.allclose(
            np.asarray(a.actual_times), np.asarray(b.actual_times), atol=1e-18, rtol=0
        ):
            return True
    return False


def _apply_channel_overrides(
    run: PreparedEngineeringRun,
    overrides: Mapping[str, Mapping[str, Any]] | None,
    *,
    start_slot: int,
    stop_slot: int,
) -> tuple[PreparedEngineeringRun, dict[str, Any]]:
    if not overrides:
        return run, {
            "grid_changed": False,
            "reset_channels": [],
            "diagnostics": [],
            "overridden_channels": [],
        }
    if not isinstance(overrides, Mapping):
        raise LocalRefinementError(
            "channel_overrides must be a mapping", code="invalid_channel_overrides"
        )
    period = float(run.channels[run.primary].run_plan.slot_period_s)
    channels: dict[str, EngineeringChannel] = dict(run.channels)
    reset_channels: list[str] = []
    grid_changed = False
    diagnostics: list[str] = []
    overridden: list[str] = []
    for cid, raw in overrides.items():
        if cid not in channels:
            raise LocalRefinementError(f"unknown engineering channel {cid!r}")
        if not isinstance(raw, Mapping):
            raise LocalRefinementError(f"{cid}: channel override must be a mapping")
        unknown = sorted(set(raw) - _ALLOWED_OVERRIDE_KEYS)
        if unknown:
            raise LocalRefinementError(
                f"{cid}: unknown override fields {unknown}"
            )
        base = channels[cid]
        overridden.append(cid)
        if "clock" in raw:
            clock_raw = raw["clock"]
            if not isinstance(clock_raw, SampleClock):
                raise LocalRefinementError(
                    f"{cid}: clock override must be SampleClock",
                    code="invalid_clock_override",
                )
            clock = clock_raw
        else:
            clock = base.clock
        if "response_plan" in raw:
            plan_raw = raw["response_plan"]
            if plan_raw is None or not isinstance(plan_raw, ResponsePlan):
                raise LocalRefinementError(
                    f"{cid}: response_plan override must be a ResponsePlan",
                    code="invalid_response_plan",
                )
            response_plan: ResponsePlan | None = plan_raw
        else:
            response_plan = base.response_plan
            if response_plan is None:
                raise LocalRefinementError(
                    f"{cid}: channel has no response_plan", code="invalid_response_plan"
                )
            if "clock" in raw:
                desired_dt = float(clock.actual_period_s)
                if not math.isclose(
                    float(response_plan.dt), desired_dt, rel_tol=1e-9, abs_tol=1e-18
                ):
                    try:
                        response_plan = replace(response_plan, dt=desired_dt)
                    except TdmError as exc:
                        raise LocalRefinementError(
                            f"{cid}: 响应模型无法按时钟实际周期 {desired_dt} 离散化：{exc}",
                            code="response_clock_incompatible",
                        ) from exc
        if response_plan is None:
            raise LocalRefinementError(
                f"{cid}: channel has no response_plan", code="invalid_response_plan"
            )
        if ("clock" in raw or "response_plan" in raw) and not math.isclose(
            float(response_plan.dt),
            float(clock.actual_period_s),
            rel_tol=1e-9,
            abs_tol=1e-18,
        ):
            raise LocalRefinementError(
                f"{cid}: response_plan.dt={response_plan.dt} 与时钟实际周期 "
                f"{clock.actual_period_s} 不一致",
                code="response_clock_incompatible",
            )
        channel_grid_changed = clock is not base.clock and _grid_changed(
            base.clock, clock, start_slot, stop_slot, period
        )
        if channel_grid_changed:
            grid_changed = True
            # A changed sample grid makes the old sample cursor incompatible
            # with the new clock indices; re-align by resetting this channel.
            # Same-grid model changes carry the compatible filter state.
            reset_channels.append(cid)
        if "reset_history" in raw:
            if not isinstance(raw["reset_history"], bool):
                raise LocalRefinementError(
                    f"{cid}: reset_history override must be a bool",
                    code="invalid_reset_history_override",
                )
            # Only an explicit reset clears the causal filter/delay history.
            # A clock or response model change must carry the compatible state
            # and rely on the caller to provide enough history (or fall back
            # to slot 0) instead of silently discarding the tail.
            if raw["reset_history"]:
                reset_channels.append(cid)
        if "quantized" in raw and not isinstance(raw["quantized"], bool):
            raise LocalRefinementError(
                f"{cid}: quantized override must be a bool",
                code="invalid_quantized_override",
            )
        quantized = bool(raw.get("quantized", base.quantized))
        adc_dict: dict[str, Any] | None = (
            copy.deepcopy(base.adc) if base.adc is not None else None
        )
        if "adc" in raw:
            adc_raw = raw["adc"]
            if adc_raw is not None and raw.get("quantized") is False:
                raise LocalRefinementError(
                    f"{cid}: adc 与 quantized=false 语义冲突",
                    code="invalid_quantized_override",
                )
            if adc_raw is None and raw.get("quantized") is True:
                raise LocalRefinementError(
                    f"{cid}: adc=null 与 quantized=true 语义冲突",
                    code="invalid_quantized_override",
                )
            if adc_raw is None:
                adc_dict = None
                quantized = False
            elif isinstance(adc_raw, AdcSpec):
                adc_dict = dict(adc_raw.__dict__)
                quantized = True
            elif isinstance(adc_raw, Mapping):
                try:
                    spec = AdcSpec(**dict(adc_raw))
                except (TdmError, TypeError, ValueError) as exc:
                    raise LocalRefinementError(
                        f"{cid}: invalid adc override: {exc}",
                        code="invalid_adc_override",
                    ) from exc
                adc_dict = dict(spec.__dict__)
                quantized = True
            else:
                raise LocalRefinementError(
                    f"{cid}: adc override must be an AdcSpec, mapping or None",
                    code="invalid_adc_override",
                )
        if quantized and adc_dict is None:
            raise LocalRefinementError(
                f"{cid}: quantized=true 需要有效的 ADC 配置",
                code="invalid_quantized_override",
            )
        response_changed = response_plan is not base.response_plan
        if "response_model" in raw:
            if "response_plan" in raw:
                raise LocalRefinementError(
                    f"{cid}: response_plan and response_model cannot both be overridden",
                    code="conflicting_response_override",
                )
            raw_model = raw["response_model"]
            if not isinstance(raw_model, Mapping):
                raise LocalRefinementError(
                    f"{cid}: response_model override must be a mapping",
                    code="invalid_response_model",
                )
            response_model = copy.deepcopy(dict(raw_model))
        elif response_changed:
            response_model = build_response_model(response_plan)
        else:
            response_model = base.response_model
        if "points_per_slot" in raw:
            raw_points = raw["points_per_slot"]
            if (
                isinstance(raw_points, bool)
                or not isinstance(raw_points, (int, np.integer))
                or int(raw_points) <= 0
            ):
                raise LocalRefinementError(
                    f"{cid}: points_per_slot must be a positive integer",
                    code="invalid_points_per_slot",
                )
            points = int(raw_points)
        elif clock is not base.clock:
            counts = [
                int(sample_times(clock, slot * period, (slot + 1) * period).count)
                for slot in range(start_slot, stop_slot)
            ]
            points = max(1, max(counts, default=0))
        else:
            points = int(base.points_per_slot)
        channels[cid] = replace(
            base,
            clock=clock,
            response_plan=response_plan,
            response_model=response_model,
            adc=adc_dict,
            quantized=quantized,
            points_per_slot=points,
        )
    if reset_channels:
        diagnostics.append("filter_history_reset")
    if grid_changed:
        diagnostics.append("grid_resampled")
    local_run = replace(run, channels=channels)
    return local_run, {
        "grid_changed": grid_changed,
        "reset_channels": reset_channels,
        "diagnostics": diagnostics,
        "overridden_channels": overridden,
    }


def _first_sample_index_at_or_after(clock: SampleClock, time_s: float) -> int:
    origin = float(clock.origin_s)
    period = float(clock.actual_period_s)
    if not math.isfinite(period) or period <= 0.0:
        raise LocalRefinementError(
            "clock actual period must be positive and finite", code="invalid_clock_override"
        )
    max_jitter = max((abs(float(v)) for v in clock.jitter.values()), default=0.0)
    lo = max(0, int(math.floor((float(time_s) - origin - max_jitter) / period)) - 1)
    idx = lo
    while clock.actual_time(idx) < float(time_s):
        idx += 1
    return int(idx)


def _reset_channels(
    state: LabEngineeringState,
    run: PreparedEngineeringRun,
    cids: Sequence[str],
    *,
    slot: int,
    period_s: float,
) -> LabEngineeringState:
    clone = state.copy()
    for cid in cids:
        channel = run.channels[cid]
        if cid not in clone.progress:
            continue
        plan = channel.response_plan
        if plan is None:
            clone.progress[cid].response_state = None
            continue
        fresh = initialize_response(plan, 1)
        # Align the filter sample counter with the absolute grid index of the
        # checkpoint slot so a changed sample spacing/origin keeps advancing
        # from the same absolute index and model time.
        slot_start = slot * period_s
        grid = sample_times(channel.clock, slot_start, slot_start + period_s)
        if grid.count:
            first_index = int(grid.indices[0])
        else:
            first_index = _first_sample_index_at_or_after(channel.clock, slot_start)
        clone.progress[cid].response_state = ResponseState(
            filter_state=fresh.filter_state,
            input_buffer=fresh.input_buffer,
            output_buffer=fresh.output_buffer,
            sample_index=first_index,
            last_time_s=first_index * float(plan.dt),
            channels=fresh.channels,
        )
    return clone


def _pairing_payload(
    *,
    start_slot: int,
    stop_slot: int,
    meta: Mapping[str, Any],
    mode: str,
) -> dict[str, Any]:
    slots = list(range(start_slot, stop_slot))
    grid_changed = bool(meta.get("grid_changed", False))
    diagnostics = list(meta.get("diagnostics", []))
    if grid_changed:
        return {
            "mode": mode,
            "paired": False,
            "paired_slots": [],
            "unpaired_slots": slots,
            "unchanged_prefix_slots": list(range(0, start_slot)),
            "grid_changed": True,
            "independent_branch": True,
            "reason": "grid_changed_no_common_noise_process",
            "diagnostics": diagnostics,
        }
    has_override = bool(meta.get("overridden_channels"))
    return {
        "mode": mode,
        "paired": True,
        "paired_slots": slots,
        "unpaired_slots": [],
        "unchanged_prefix_slots": list(range(0, start_slot)),
        "grid_changed": False,
        "independent_branch": False,
        "reason": "same_sample_grid_model_changed"
        if has_override
        else "same_grid_and_event_rng",
        "diagnostics": diagnostics,
    }


def _derived_id(payload: Mapping[str, Any], state: LabEngineeringState) -> str:
    text = json.dumps(
        {
            "payload": payload,
            "lab_state": serialize_lab_state(state),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _run_step(
    run: PreparedEngineeringRun,
    state: LabEngineeringState,
    *,
    slot: int,
    period: float,
    ideal_samples_by_slot: Any,
    collect: bool,
    buckets: dict[str, list[Any]],
    visible_holder: list[Any],
) -> LabEngineeringState:
    if not isinstance(state, LabEngineeringState):
        raise LocalRefinementError(
            "lab checkpoint must be LabEngineeringState", code="invalid_checkpoint"
        )
    if int(state.state.slot) != int(slot):
        raise LocalRefinementError(
            f"lab state slot {int(state.state.slot)} does not match target slot {int(slot)}",
            code="checkpoint_slot_mismatch",
        )
    samples = _samples_for_slot(ideal_samples_by_slot, slot, list(run.channels))
    try:
        step = advance_lab_engineering(
            run,
            state,
            slot,
            samples,
            slot_end_s=(slot + 1) * period,
        )
    except (ResponseError, EngineeringLabError) as exc:
        code = getattr(exc, "code", None) or "response_state_mismatch"
        raise LocalRefinementError(
            f"slot {slot} 局部推进失败：{exc}", code=code
        ) from exc
    if collect:
        buckets["records"].extend(step.records)
        buckets["windows"].extend(step.windows)
        buckets["waveforms"].extend(step.waveforms)
        buckets["controls"].extend(step.controls)
        buckets["events"].extend(step.events)
        if step.visible is not None:
            visible_holder[:] = [dict(step.visible)]
    return step.state


def _validate_lab_checkpoints(
    checkpoints: Mapping[int, LabEngineeringState], start_slot: int
) -> list[int]:
    if not isinstance(checkpoints, Mapping):
        raise LocalRefinementError(
            "checkpoints must be a mapping", code="invalid_checkpoints"
        )
    valid_slots: list[int] = []
    for key, value in checkpoints.items():
        if isinstance(key, bool) or not isinstance(key, (int, np.integer)):
            continue
        slot = int(key)
        if not isinstance(value, LabEngineeringState):
            raise LocalRefinementError(
                f"checkpoint {slot} must be LabEngineeringState",
                code="invalid_checkpoint",
            )
        state_slot = getattr(getattr(value, "state", None), "slot", None)
        if (
            isinstance(state_slot, bool)
            or not isinstance(state_slot, (int, np.integer))
            or int(state_slot) != slot
        ):
            raise LocalRefinementError(
                f"checkpoint key {slot} 与 LabEngineeringState.state.slot "
                f"{state_slot!r} 不一致",
                code="checkpoint_slot_mismatch",
                details={"key": slot, "state_slot": state_slot},
            )
        if 0 <= slot <= start_slot:
            valid_slots.append(slot)
    return sorted(set(valid_slots))


def recompute_lab_engineering_range(
    run: PreparedEngineeringRun,
    checkpoints: Mapping[int, LabEngineeringState],
    *,
    start_slot: int,
    stop_slot: int,
    ideal_samples_by_slot: Any,
    channel_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    mode: str = "offline",
) -> LocalRefinementResult:
    """Recompute slots ``[start_slot, stop_slot)`` from a committed checkpoint."""

    if mode not in {"offline", "feedforward"}:
        raise LocalRefinementError("mode must be 'offline' or 'feedforward'")
    start_slot, stop_slot = _validate_range(start_slot, stop_slot)
    period = float(run.channels[run.primary].run_plan.slot_period_s)
    local_run, override_meta = _apply_channel_overrides(
        run, channel_overrides, start_slot=start_slot, stop_slot=stop_slot
    )
    valid_slots = _validate_lab_checkpoints(checkpoints, start_slot)
    if valid_slots:
        checkpoint_used = valid_slots[-1]
        state = checkpoints[checkpoint_used].copy()
        cursor = checkpoint_used
        fallback_reason: str | None = None
        effective_mode = mode
        recomputed_from_slot = start_slot
        reused_prefix = start_slot
    else:
        checkpoint_used = None
        state = initialize_lab_engineering_state(run)
        cursor = 0
        fallback_reason = "no_checkpoint_before_start"
        effective_mode = "full_fallback"
        recomputed_from_slot = 0
        reused_prefix = 0
    buckets: dict[str, list[Any]] = {
        "records": [],
        "windows": [],
        "waveforms": [],
        "controls": [],
        "events": [],
    }
    visible_holder: list[Any] = []
    # Advance unchanged prefix to start_slot with the base model.
    while cursor < start_slot:
        state = _run_step(
            run,
            state,
            slot=cursor,
            period=period,
            ideal_samples_by_slot=ideal_samples_by_slot,
            collect=False,
            buckets=buckets,
            visible_holder=visible_holder,
        )
        cursor += 1
    reset_channels = list(override_meta.get("reset_channels", []))
    if reset_channels:
        state = _reset_channels(
            state, local_run, reset_channels, slot=start_slot, period_s=period
        )
    for slot in range(start_slot, stop_slot):
        state = _run_step(
            local_run,
            state,
            slot=slot,
            period=period,
            ideal_samples_by_slot=ideal_samples_by_slot,
            collect=True,
            buckets=buckets,
            visible_holder=visible_holder,
        )
    pairing = _pairing_payload(
        start_slot=start_slot,
        stop_slot=stop_slot,
        meta=override_meta,
        mode=effective_mode,
    )
    payload = {
        "version": LOCAL_REFINEMENT_VERSION,
        "mode": effective_mode,
        "slot_range": [start_slot, stop_slot],
        "checkpoint_used": checkpoint_used,
        "recomputed_from_slot": recomputed_from_slot,
        "fallback_reason": fallback_reason,
        "pairing": pairing,
    }
    derived = _derived_id(payload, state)
    summary = {
        "version": LOCAL_REFINEMENT_VERSION,
        "mode": effective_mode,
        "slot_range": [start_slot, stop_slot],
        "checkpoint_used": checkpoint_used,
        "recomputed_from_slot": recomputed_from_slot,
        "reused_prefix_slots": reused_prefix,
        "fallback_reason": fallback_reason,
        "records": len(buckets["records"]),
        "windows": len(buckets["windows"]),
        "waveforms": len(buckets["waveforms"]),
        "controls": len(buckets["controls"]),
        "events": len(buckets["events"]),
        "original_unchanged": True,
        "derived_id": derived,
        "pairing": copy.deepcopy(pairing),
        "overridden_channels": list(override_meta.get("overridden_channels", [])),
    }
    return LocalRefinementResult(
        state=state,
        records=tuple(buckets["records"]),
        windows=tuple(buckets["windows"]),
        waveforms=tuple(buckets["waveforms"]),
        controls=tuple(buckets["controls"]),
        events=tuple(buckets["events"]),
        visible=visible_holder[0] if visible_holder else None,
        slot_range=(start_slot, stop_slot),
        checkpoint_used=checkpoint_used,
        recomputed_from_slot=recomputed_from_slot,
        reused_prefix_slots=reused_prefix,
        mode=effective_mode,
        fallback_reason=fallback_reason,
        pairing=pairing,
        original_unchanged=True,
        derived_id=derived,
        summary=summary,
    )


def recompute_lab_engineering_full(
    run: PreparedEngineeringRun,
    *,
    start_slot: int,
    stop_slot: int,
    ideal_samples_by_slot: Any,
    channel_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> LocalRefinementResult:
    """Same-model full reference from slot 0, collecting outputs in the range."""

    start_slot, stop_slot = _validate_range(start_slot, stop_slot)
    period = float(run.channels[run.primary].run_plan.slot_period_s)
    local_run, override_meta = _apply_channel_overrides(
        run, channel_overrides, start_slot=start_slot, stop_slot=stop_slot
    )
    state = initialize_lab_engineering_state(run)
    buckets: dict[str, list[Any]] = {
        "records": [],
        "windows": [],
        "waveforms": [],
        "controls": [],
        "events": [],
    }
    visible_holder: list[Any] = []
    for slot in range(stop_slot):
        if slot == start_slot:
            reset_channels = list(override_meta.get("reset_channels", []))
            if reset_channels:
                state = _reset_channels(
                    state, local_run, reset_channels, slot=start_slot, period_s=period
                )
        active_run = local_run if slot >= start_slot else run
        state = _run_step(
            active_run,
            state,
            slot=slot,
            period=period,
            ideal_samples_by_slot=ideal_samples_by_slot,
            collect=slot >= start_slot,
            buckets=buckets,
            visible_holder=visible_holder,
        )
    pairing = _pairing_payload(
        start_slot=start_slot,
        stop_slot=stop_slot,
        meta=override_meta,
        mode="full_reference",
    )
    payload = {
        "version": LOCAL_REFINEMENT_VERSION,
        "mode": "full_reference",
        "slot_range": [start_slot, stop_slot],
        "checkpoint_used": None,
    }
    derived = _derived_id(payload, state)
    summary = {
        "version": LOCAL_REFINEMENT_VERSION,
        "mode": "full_reference",
        "slot_range": [start_slot, stop_slot],
        "records": len(buckets["records"]),
        "windows": len(buckets["windows"]),
        "waveforms": len(buckets["waveforms"]),
        "controls": len(buckets["controls"]),
        "events": len(buckets["events"]),
        "derived_id": derived,
        "pairing": copy.deepcopy(pairing),
    }
    return LocalRefinementResult(
        state=state,
        records=tuple(buckets["records"]),
        windows=tuple(buckets["windows"]),
        waveforms=tuple(buckets["waveforms"]),
        controls=tuple(buckets["controls"]),
        events=tuple(buckets["events"]),
        visible=visible_holder[0] if visible_holder else None,
        slot_range=(start_slot, stop_slot),
        checkpoint_used=None,
        recomputed_from_slot=0,
        reused_prefix_slots=0,
        mode="full_reference",
        fallback_reason=None,
        pairing=pairing,
        original_unchanged=True,
        derived_id=derived,
        summary=summary,
    )


def _feedback_plan_with_samples(
    plan: EngineeringRunPlan,
    external_samples: Mapping[int, float] | None,
    external_meta: Mapping[int, Mapping[str, Any]] | None,
) -> EngineeringRunPlan:
    samples = dict(plan.external_samples)
    if external_samples:
        samples.update({int(k): float(v) for k, v in external_samples.items()})
    meta = dict(plan.external_meta)
    if external_meta:
        meta.update({int(k): dict(v) for k, v in external_meta.items()})
    return replace(plan, external_samples=samples, external_meta=meta)


def _feedback_result(
    state: EngineeringRunState,
    buckets: dict[str, list[Any]],
    *,
    visible_status: str,
    slot_range: tuple[int, int],
    checkpoint_used: int | None,
    recomputed_from_slot: int,
    reused_prefix_slots: int,
    mode: str,
    fallback_reason: str | None,
) -> FeedbackRefinementResult:
    return FeedbackRefinementResult(
        state=state,
        public_records=tuple(buckets["public_records"]),
        controls=tuple(buckets["controls"]),
        events=tuple(buckets["events"]),
        visible_status=visible_status,
        slot_range=slot_range,
        checkpoint_used=checkpoint_used,
        recomputed_from_slot=recomputed_from_slot,
        reused_prefix_slots=reused_prefix_slots,
        mode=mode,
        fallback_reason=fallback_reason,
    )


def _validate_feedback_checkpoints(
    checkpoints: Mapping[int, EngineeringRunState], start_slot: int
) -> list[int]:
    if not isinstance(checkpoints, Mapping):
        raise LocalRefinementError(
            "checkpoints must be a mapping", code="invalid_checkpoints"
        )
    valid_slots: list[int] = []
    for key, value in checkpoints.items():
        if isinstance(key, bool) or not isinstance(key, (int, np.integer)):
            continue
        slot = int(key)
        if not isinstance(value, EngineeringRunState):
            raise LocalRefinementError(
                f"checkpoint {slot} must be EngineeringRunState",
                code="invalid_checkpoint",
            )
        state_slot = getattr(value, "slot", None)
        if (
            isinstance(state_slot, bool)
            or not isinstance(state_slot, (int, np.integer))
            or int(state_slot) != slot
        ):
            raise LocalRefinementError(
                f"checkpoint key {slot} 与 EngineeringRunState.slot {state_slot!r} 不一致",
                code="checkpoint_slot_mismatch",
                details={"key": slot, "state_slot": state_slot},
            )
        if 0 <= slot <= start_slot:
            valid_slots.append(slot)
    return sorted(set(valid_slots))


def _advance_feedback_at(
    plan: EngineeringRunPlan, state: EngineeringRunState, target_slot: int
) -> Any:
    if not isinstance(state, EngineeringRunState):
        raise LocalRefinementError(
            "feedback state must be EngineeringRunState", code="invalid_checkpoint"
        )
    if int(state.slot) != int(target_slot):
        raise LocalRefinementError(
            f"feedback state slot {int(state.slot)} does not match target slot "
            f"{int(target_slot)}",
            code="feedback_slot_mismatch",
        )
    step = advance_engineering(plan, state)
    if int(step.state.slot) != int(target_slot) + 1:
        raise LocalRefinementError(
            f"feedback advance produced slot {int(step.state.slot)} for target "
            f"{int(target_slot)}",
            code="feedback_slot_mismatch",
        )
    return step


def recompute_engineering_feedback(
    plan: EngineeringRunPlan,
    checkpoints: Mapping[int, EngineeringRunState],
    *,
    start_slot: int,
    stop_slot: int,
    external_samples: Mapping[int, float] | None = None,
    external_meta: Mapping[int, Mapping[str, Any]] | None = None,
) -> FeedbackRefinementResult:
    """Recompute a causal feedback range from a committed engineering state."""

    if not isinstance(plan, EngineeringRunPlan):
        raise LocalRefinementError("plan must be EngineeringRunPlan")
    start_slot, stop_slot = _validate_range(start_slot, stop_slot)
    modified_plan = _feedback_plan_with_samples(plan, external_samples, external_meta)
    valid_slots = _validate_feedback_checkpoints(checkpoints, start_slot)
    if valid_slots:
        checkpoint_used = valid_slots[-1]
        state = checkpoints[checkpoint_used].copy()
        cursor = checkpoint_used
        mode = "local"
        fallback_reason = None
        recomputed_from_slot = start_slot
        reused_prefix = start_slot
    else:
        checkpoint_used = None
        state = initialize_engineering_state(plan)
        cursor = 0
        mode = "full_fallback"
        fallback_reason = "no_checkpoint_before_start"
        recomputed_from_slot = 0
        reused_prefix = 0
    buckets: dict[str, list[Any]] = {"public_records": [], "controls": [], "events": []}
    visible_status = "not_configured"
    while cursor < start_slot:
        step = _advance_feedback_at(plan, state, cursor)
        state = step.state
        cursor += 1
    for target_slot in range(start_slot, stop_slot):
        step = _advance_feedback_at(modified_plan, state, target_slot)
        state = step.state
        buckets["public_records"].extend(step.public_records)
        buckets["controls"].extend(step.control_events)
        buckets["events"].extend(step.events)
        visible_status = step.visible_status
    return _feedback_result(
        state,
        buckets,
        visible_status=visible_status,
        slot_range=(start_slot, stop_slot),
        checkpoint_used=checkpoint_used,
        recomputed_from_slot=recomputed_from_slot,
        reused_prefix_slots=reused_prefix,
        mode=mode,
        fallback_reason=fallback_reason,
    )


def full_engineering_feedback(
    plan: EngineeringRunPlan,
    *,
    start_slot: int,
    stop_slot: int,
    external_samples: Mapping[int, float] | None = None,
    external_meta: Mapping[int, Mapping[str, Any]] | None = None,
) -> FeedbackRefinementResult:
    """Full from-slot-0 reference for a feedback refinement range."""

    if not isinstance(plan, EngineeringRunPlan):
        raise LocalRefinementError("plan must be EngineeringRunPlan")
    start_slot, stop_slot = _validate_range(start_slot, stop_slot)
    modified_plan = _feedback_plan_with_samples(plan, external_samples, external_meta)
    state = initialize_engineering_state(plan)
    for target_slot in range(start_slot):
        state = _advance_feedback_at(plan, state, target_slot).state
    buckets: dict[str, list[Any]] = {"public_records": [], "controls": [], "events": []}
    visible_status = "not_configured"
    for target_slot in range(start_slot, stop_slot):
        step = _advance_feedback_at(modified_plan, state, target_slot)
        state = step.state
        buckets["public_records"].extend(step.public_records)
        buckets["controls"].extend(step.control_events)
        buckets["events"].extend(step.events)
        visible_status = step.visible_status
    return _feedback_result(
        state,
        buckets,
        visible_status=visible_status,
        slot_range=(start_slot, stop_slot),
        checkpoint_used=None,
        recomputed_from_slot=0,
        reused_prefix_slots=0,
        mode="full_reference",
        fallback_reason=None,
    )


def estimate_lab_state_bytes(state: LabEngineeringState) -> int:
    """Conservative copy-size estimate for a lab engineering checkpoint."""

    payload = json.dumps(
        serialize_lab_state(state),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return len(payload.encode("utf-8")) + 1024


def retain_lab_checkpoints(
    checkpoints: Mapping[int, LabEngineeringState],
    *,
    budget_bytes: int,
    policy: str = "latest",
) -> tuple[dict[int, LabEngineeringState], dict[str, Any]]:
    """Copy selected checkpoints while keeping retained copies within budget.

    The caller's checkpoint mapping is never mutated.  A budget too small for
    even one requested checkpoint is rejected before copying; otherwise the
    newest (or earliest) slots that fit are retained and the evicted slots are
    reported explicitly so local refinement can fall back to a full run.
    """

    if isinstance(budget_bytes, bool) or not isinstance(budget_bytes, int) or budget_bytes < 0:
        raise LocalRefinementError("checkpoint budget must be a non-negative integer")
    if policy not in {"latest", "earliest"}:
        raise LocalRefinementError("checkpoint policy must be 'latest' or 'earliest'")
    requested = sorted(checkpoints)
    sizes = {slot: estimate_lab_state_bytes(checkpoints[slot]) for slot in requested}
    if not requested:
        return {}, {
            "requested_slots": [],
            "retained_slots": [],
            "evicted_slots": [],
            "retained_bytes": 0,
            "budget_bytes": int(budget_bytes),
            "policy": policy,
        }
    order = list(reversed(requested)) if policy == "latest" else list(requested)
    chosen: list[int] = []
    used = 0
    for slot in order:
        if used + sizes[slot] <= budget_bytes:
            chosen.append(slot)
            used += sizes[slot]
    if not chosen:
        smallest = min(sizes[slot] for slot in requested)
        raise BudgetError(
            f"checkpoint budget {budget_bytes} bytes cannot hold one snapshot "
            f"(smallest estimate {smallest} bytes)"
        )
    retained_slots = sorted(chosen)
    retained = {slot: checkpoints[slot].copy() for slot in retained_slots}
    evicted = [slot for slot in requested if slot not in set(retained_slots)]
    report = {
        "requested_slots": requested,
        "retained_slots": retained_slots,
        "evicted_slots": evicted,
        "retained_bytes": int(used),
        "sizes_bytes": {str(slot): int(sizes[slot]) for slot in requested},
        "budget_bytes": int(budget_bytes),
        "policy": policy,
    }
    return retained, report
