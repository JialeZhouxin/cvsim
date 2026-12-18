"""P5 engineering experiment preparation, session state and per-slot readout.

This module connects the P4 persistent-experiment layer to the P5 engineering
kernels (receiver chain, response, ADC, windows, visible posterior and causal
delivery).  It deliberately keeps the optical TDM kernel untouched: each
slot's ideal homodyne record is fed as an external sample into the engineering
causal pipeline, where the detector chain, finite bandwidth, ADC, windows,
delivery queue and controls are applied.

All numerical parameters carried by engineering fixtures are synthetic and
only intended for software verification.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from cvsim.lab.experiment_session import bind_machine_to_prepared
from cvsim.lab.network_run import PreparedRun
from cvsim.lab.project_run import PreparedProject, prepare_project_run
from cvsim.tdm.budget import (
    enforce_engineering_budget,
    estimate_engineering_components,
)
from cvsim.tdm.digitizer import (
    AdcSpec,
    Calibration,
    SampleBlock,
    WindowSpec,
    digitize,
    extract_windows,
)
from cvsim.tdm.engineering import (
    ENGINEERING_VERSION,
    EngineeringError,
    EngineeringPlan,
    EngineeringSpec,
    bind_engineering,
    parse_engineering,
)
from cvsim.tdm.engineering_runtime import (
    CausalityError,
    DelaySchedule,
    EngineeringRunPlan,
    EngineeringRunState,
    advance_engineering,
    compile_delays,
    initialize_engineering_state,
)
from cvsim.tdm.errors import BudgetError, TdmError
from cvsim.tdm.receiver import (
    RECEIVER_VERSION,
    ReceiverDecision,
    ReceiverError,
    ReceiverMap,
    linearize_receiver,
)
from cvsim.tdm.response import (
    RESPONSE_VERSION,
    ResponsePlan,
    ResponseState,
    advance_response,
    initialize_response,
)
from cvsim.tdm.temporal_delay import SlotWindowBasis
from cvsim.tdm.timebase import SampleClock, sample_times

__all__ = [
    "ENGINEERING_EXPERIMENT_SCHEMA",
    "EngineeringChannel",
    "EngineeringLabError",
    "PreparedEngineeringRun",
    "ChannelProgress",
    "LabEngineeringState",
    "LabEngineeringStep",
    "prepare_engineering_run",
    "rebuild_engineering_run",
    "summarize_engineering_run",
    "initialize_lab_engineering_state",
    "advance_lab_engineering",
    "serialize_lab_state",
    "deserialize_lab_state",
    "reextract_window_rows",
    "build_response_model",
]

ENGINEERING_EXPERIMENT_SCHEMA = "engineering_experiment_config_v1"
LAB_STATE_VERSION = "lab_engineering_state_v1"
ALGORITHM_VERSIONS = {
    "engineering": ENGINEERING_VERSION,
    "receiver": RECEIVER_VERSION,
    "response": RESPONSE_VERSION,
    "digitizer": "digitizer_v1",
    "visible": "visible_v1",
    "delay_schedule": "delay_schedule_v1",
    "runtime": "engineering_run_plan_v1",
}


class EngineeringLabError(TdmError):
    """Structured Lab engineering state/readout error with a stable code."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "engineering_lab_invalid",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _hash(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def build_response_model(response_plan: ResponsePlan) -> dict[str, Any]:
    """Build the canonical stored response model (with content hash) for a plan."""

    if not isinstance(response_plan, ResponsePlan):
        raise EngineeringLabError(
            "response_plan must be a ResponsePlan", code="invalid_response_plan"
        )
    response_model: dict[str, Any] = {
        "kind": response_plan.kind,
        "dt": response_plan.dt,
        "fc_hz": response_plan.fc_hz,
        "dc_gain": response_plan.dc_gain,
        "fir_coeffs": list(response_plan.fir_coeffs),
        "unit": response_plan.unit,
        "pole": response_plan.pole if response_plan.kind == "single_pole" else None,
        "tail_samples": response_plan.tail_samples,
        "delay_samples": response_plan.delay_samples,
        "version": response_plan.version,
    }
    response_model["content_hash"] = _hash(
        {k: v for k, v in response_model.items() if k != "content_hash"}
    )
    return response_model


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.ndarray):
        return _json_safe(value.tolist())
    if isinstance(value, complex):
        return {"re": float(value.real), "im": float(value.imag)}
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    return value


def _unit_for_chain(chain: Mapping[str, Any]) -> str:
    unit = chain.get("unit", "normalized_quadrature")
    if unit == "A":
        return "photocurrent"
    if unit == "V":
        return "voltage"
    if unit == "normalized_quadrature":
        return "normalized_quadrature"
    raise EngineeringError(f"不支持的输出单位 {unit!r}", code="invalid_unit", location="unit")


def _bandwidth_for_chain(chain: Mapping[str, Any]) -> float | None:
    electronic = chain.get("electronic", {})
    if isinstance(electronic, Mapping) and electronic.get("bandwidth_hz") is not None:
        return float(electronic["bandwidth_hz"])
    for name in ("pd_minus", "pd_plus"):
        port = chain.get(name, {})
        if isinstance(port, Mapping) and port.get("bandwidth_hz") is not None:
            return float(port["bandwidth_hz"])
    return None


def _transimpedance(chain: Mapping[str, Any]) -> float | None:
    electronic = chain.get("electronic", {})
    if not isinstance(electronic, Mapping):
        return None
    if electronic.get("transimpedance_ohm") is not None:
        return float(electronic["transimpedance_ohm"])
    if electronic.get("gain_v_per_a") is not None:
        return float(electronic["gain_v_per_a"])
    return None


def _max_points_per_slot(clock: SampleClock, period_s: float) -> int:
    # Maximum sample count over the first two slots covers non-integer ratios
    # (e.g. 987.5 MS/s gives 40/39) without assuming a 40 ns slot.
    counts = []
    for slot in (0, 1):
        try:
            grid = sample_times(clock, slot * period_s, (slot + 1) * period_s)
            counts.append(int(grid.count))
        except TdmError:
            continue
    if not counts:
        raise EngineeringError("采样时钟无法覆盖一个槽周期", code="invalid_clock")
    return max(1, max(counts))


def _parse_clock(time_base: Mapping[str, Any], cid: str) -> SampleClock:
    raw = time_base.get("sample_clock")
    jitter: dict[int, float] = {}
    missing: tuple[int, ...] = ()
    origin = 0.0
    drift = 0.0
    if isinstance(raw, Mapping):
        allowed = {
            "name",
            "period_s",
            "origin_s",
            "drift",
            "jitter",
            "missing",
            "allow_reversal",
            "source",
            "version",
        }
        unknown = set(raw) - allowed
        if unknown:
            raise EngineeringError(
                f"采样时钟含未知字段 {sorted(unknown)}",
                code="unsupported_field",
                location="engineering.time_base.sample_clock",
            )
        origin = float(raw.get("origin_s", 0.0))
        drift = float(raw.get("drift", 0.0))
        if isinstance(raw.get("jitter"), Mapping):
            jitter = {int(k): float(v) for k, v in raw["jitter"].items()}
        if isinstance(raw.get("missing"), (list, tuple)):
            missing = tuple(int(i) for i in raw["missing"])
    rate = float(time_base.get("sample_rate_hz", 0.0))
    if rate <= 0.0:
        raise EngineeringError(
            "缺少正的 sample_rate_hz（工程时钟不得默认按 40 ns 推算）",
            code="missing_field",
            location="engineering.time_base.sample_rate_hz",
        )
    name = str(raw.get("name", f"adc-{cid}")) if isinstance(raw, Mapping) else f"adc-{cid}"
    return SampleClock(
        name=name,
        period_s=1.0 / rate,
        origin_s=origin,
        drift=drift,
        jitter=jitter,
        missing=missing,
        source=str(raw.get("source", "synthetic")) if isinstance(raw, Mapping) else "synthetic",
    )


def _parse_adc(chain: Mapping[str, Any]) -> AdcSpec | None:
    raw = chain.get("adc")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise EngineeringError("adc 必须是对象", location="adc")
    allowed = {
        "bits",
        "vmin",
        "vmax",
        "encoding",
        "thresholds",
        "saturation",
        "delivery_latency_s",
        "source",
        "schema",
        "note",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise EngineeringError(f"ADC 规格含未知字段 {sorted(unknown)}", location="adc")
    if raw.get("bits") is None or raw.get("vmin") is None or raw.get("vmax") is None:
        raise EngineeringError(
            "ADC 规格需要 bits、vmin 与 vmax", code="missing_field", location="adc"
        )
    return AdcSpec(
        bits=int(raw["bits"]),
        vmin=float(raw["vmin"]),
        vmax=float(raw["vmax"]),
        encoding=str(raw.get("encoding", "synthetic_equal_width")),
        thresholds=tuple(raw.get("thresholds", ())),
        saturation=bool(raw.get("saturation", True)),
        delivery_latency_s=float(raw.get("delivery_latency_s", 0.0)),
        source=str(raw.get("source", "synthetic")),
    )


def _reachable_delays(design: Any, target: str) -> list[str]:
    delays = {
        str(item["id"])
        for item in design.instances
        if item.get("kind") == "delay"
    }
    downstream: dict[str, set[str]] = {}
    for conn in design.connections:
        src = conn.get("source", ["", ""])[0]
        dst = conn.get("target", ["", ""])[0]
        downstream.setdefault(str(src), set()).add(str(dst))
    reached: set[str] = set()
    stack = [target]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        for prev, nxts in downstream.items():
            if current in nxts:
                if prev in delays:
                    reached.add(prev)
                stack.append(prev)
    return sorted(reached)


@dataclass(frozen=True)
class EngineeringChannel:
    """One receiver-bound detector channel prepared from engineering config."""

    receiver_id: str
    decision: ReceiverDecision
    receiver_map: ReceiverMap
    response_plan: ResponsePlan | None
    response_model: dict[str, Any]
    delay_id: str | None
    unit: str
    clock: SampleClock
    adc: dict[str, Any] | None
    calibration: dict[str, Any]
    quantized: bool
    points_per_slot: int
    run_plan: EngineeringRunPlan
    scale: float
    offset: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "receiver_id": self.receiver_id,
            "unit": self.unit,
            "quantized": self.quantized,
            "points_per_slot": self.points_per_slot,
            "delay_id": self.delay_id,
            "response_model": self.response_model,
            "adc": self.adc,
            "calibration": self.calibration,
            "decision": self.decision.to_dict(),
            "receiver_map": self.receiver_map.to_dict(),
            "clock": {
                "name": self.clock.name,
                "period_s": self.clock.period_s,
                "origin_s": self.clock.origin_s,
                "drift": self.clock.drift,
                "jitter": {str(k): v for k, v in self.clock.jitter.items()},
                "missing": list(self.clock.missing),
                "source": self.clock.source,
                "version": self.clock.version,
            },
            "scale": self.scale,
            "offset": self.offset,
        }


@dataclass(frozen=True)
class PreparedEngineeringRun:
    """Prepared optical run plus bound engineering readout and budget."""

    project: PreparedProject | None
    prepared: PreparedRun
    engineering_plan: EngineeringPlan
    spec: EngineeringSpec
    channels: Mapping[str, EngineeringChannel]
    primary: str
    delay_schedule: DelaySchedule | None
    budget: Mapping[str, Any]
    chunk_slots: int
    identity: str
    stored_config: Mapping[str, Any]
    stored_config_hash: str
    requires_review: bool
    diagnostics: tuple[dict[str, Any], ...]
    capabilities: Mapping[str, dict[str, Any]]

    @property
    def fingerprint(self) -> str:
        return self.prepared.fingerprint

    @property
    def engineering_fingerprint(self) -> str:
        return self.engineering_plan.fingerprint

    @property
    def receiver_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.channels))


def _build_channels(
    design: Any,
    spec: EngineeringSpec,
    plan: EngineeringPlan,
    *,
    settings: Mapping[str, Any],
    period_s: float,
) -> tuple[dict[str, EngineeringChannel], DelaySchedule | None, tuple[dict[str, Any], ...]]:
    delivery_latency = float(spec.delivery.get("latency_s", 0.0))
    controls_raw = spec.raw.get("slot_controls", []) if isinstance(spec.raw, Mapping) else []
    delay_schedule = (
        compile_delays(
            plan,
            spec,
            subdivision_supported=bool(controls_raw),
        )
        if spec.delays
        else None
    )
    seed = int(settings.get("seed", 0))
    repeat = int(settings.get("repeat", 0))
    diagnostics: list[dict[str, Any]] = []
    channels: dict[str, EngineeringChannel] = {}
    instances = {str(item["id"]): dict(item) for item in design.instances}
    for cid in sorted(spec.receivers):
        chain = dict(spec.receivers[cid])
        decision = plan.bound_receivers[cid]
        lo = dict(chain.get("lo", spec.lo))
        if not lo:
            raise EngineeringError("接收链缺少共享本振定义 lo", code="missing_field", location=cid)
        unit = _unit_for_chain(chain)
        output_key = {
            "normalized_quadrature": "normalized_quadrature",
            "photocurrent": "photocurrent",
            "voltage": "voltage",
        }[unit]
        info = decision.available_outputs.get(output_key, {})
        if not info.get("available", False):
            raise ReceiverError(
                f"请求的接收链输出 {output_key!r} 不可用：{info.get('reason', '')}",
                code="unknown_pd_current",
            )
        basis = SlotWindowBasis(period_s=period_s, nominal_slots=0, width_s=period_s)
        rmap = linearize_receiver(decision, lo, basis)
        clock = _parse_clock(spec.time_base, cid)
        points = _max_points_per_slot(clock, period_s)
        bandwidth = _bandwidth_for_chain(chain)
        if bandwidth is not None:
            if not math.isfinite(bandwidth) or bandwidth <= 0.0:
                raise EngineeringError("bandwidth_hz 必须为正", location=f"{cid}.electronic")
            response_plan = ResponsePlan(
                kind="single_pole",
                dt=clock.period_s,
                fc_hz=bandwidth,
                dc_gain=1.0,
                unit=unit,
            )
        else:
            response_plan = ResponsePlan(
                kind="identity", dt=clock.period_s, dc_gain=1.0, unit=unit
            )
        adc_spec = _parse_adc(chain)
        transimpedance = _transimpedance(chain)
        if unit == "normalized_quadrature":
            scale, offset = 1.0, 0.0
        elif unit == "photocurrent":
            scale, offset = float(rmap.quadrature_gain), float(rmap.dc_current)
        else:
            if transimpedance is None:
                raise ReceiverError("电压输出缺少跨阻增益", code="unknown_pd_current")
            scale = float(rmap.quadrature_gain) * transimpedance
            offset = float(rmap.dc_current) * transimpedance
        if abs(scale) < 1e-30:
            raise ReceiverError("接收链增益为零，无法换算输出单位", code="zero_gain")
        calibration: dict[str, Any] = {
            "lo_on": True,
            "measured_vacuum_variance": float(rmap.shot_var) * float(scale) ** 2,
            "normalization_constant": 1.0,
            "reference_plane": "adc_input",
            "version": str(chain.get("calibration_version", "synthetic-v1")),
            "min_samples": 1,
            "source": str(chain.get("source", "synthetic")),
        }
        if calibration["measured_vacuum_variance"] <= 0.0 or not math.isfinite(
            calibration["measured_vacuum_variance"]
        ):
            raise ReceiverError("真空标定方差必须为正且有限", code="invalid_calibration")
        reached = _reachable_delays(design, cid)
        delay_id = reached[0] if reached else None
        # Slot controls targeting this receiver determine control timing.
        matching_controls = [
            item
            for item in controls_raw
            if isinstance(item, Mapping)
            and str(item.get("target", cid)) in {cid, str(cid)}
        ]
        control_enabled = bool(matching_controls)
        control_latency = 0.0
        if matching_controls:
            first = matching_controls[0]
            slot = int(first.get("slot", 1))
            effective = float(first.get("effective_s", (slot + 1) * period_s))
            source_slot_start = max(0, slot - 1) * period_s
            control_latency = effective - (source_slot_start + period_s + delivery_latency)
            if control_latency < 0.0:
                raise CausalityError(
                    "控制生效时刻早于其来源窗口完成 + 交付延迟；禁止向前取整"
                )
        inst = instances.get(cid, {})
        if inst.get("kind") != "homodyne":
            raise EngineeringError(
                f"工程会话当前只支持零差接收链，{cid!r} kind={inst.get('kind')!r}",
                code="incompatible_chain",
                location=cid,
            )
        run_plan = EngineeringRunPlan(
            slot_period_s=period_s,
            receiver=rmap,
            response=response_plan,
            delay_schedule=delay_schedule if delay_id is not None else None,
            delay_id=delay_id,
            delivery_latency_s=delivery_latency,
            control_latency_s=control_latency,
            control_enabled=control_enabled,
            control_gain=0.0,
            control_offset=(
                math.pi
                if (matching_controls and matching_controls[0].get("flip_phase", False))
                else 0.0
            ),
            control_kind="phase",
            quadrature_phi=float(inst.get("params", {}).get("phi", 0.0)),
            seed=seed,
            repeat=repeat,
            device=cid,
            delivery_quantized=adc_spec is not None,
        )
        # Validate causality early (direct feedback loops are not configured
        # here but a zero latency with a direct response would be rejected).
        initialize_engineering_state(run_plan)
        response_model = build_response_model(response_plan)
        channel = EngineeringChannel(
            receiver_id=cid,
            decision=decision,
            receiver_map=rmap,
            response_plan=response_plan,
            response_model=response_model,
            delay_id=delay_id,
            unit=unit,
            clock=clock,
            adc=_json_safe(dict(adc_spec.__dict__)) if adc_spec is not None else None,
            calibration=calibration,
            quantized=adc_spec is not None,
            points_per_slot=points,
            run_plan=run_plan,
            scale=scale,
            offset=offset,
        )
        channels[cid] = channel
        diagnostics.append(
            {
                "code": "channel_prepared",
                "receiver_id": cid,
                "unit": unit,
                "response": response_plan.kind,
                "delay_id": delay_id,
                "quantized": adc_spec is not None,
            }
        )
    return channels, delay_schedule, tuple(diagnostics)


def _budget_for(
    prepared: PreparedRun,
    channels: Mapping[str, EngineeringChannel],
    spec: EngineeringSpec,
) -> tuple[dict[str, Any], int]:
    retain = bool(spec.storage.get("retain_waveforms", False))
    max_points = max((ch.points_per_slot for ch in channels.values()), default=1)
    tail = max(
        (
            ch.response_plan.tail_samples
            for ch in channels.values()
            if ch.response_plan is not None
        ),
        default=0,
    )
    delay_samples = max(
        (
            ch.response_plan.delay_samples
            for ch in channels.values()
            if ch.response_plan is not None
        ),
        default=0,
    )
    worst_setting = max(prepared.setting_runs, key=lambda run: run.total_slots)
    budget = int(prepared.budget_bytes)
    best: dict[str, Any] | None = None
    for chunk_slots in (1, 2, 4, 8, worst_setting.total_slots):
        chunk = max(1, min(int(chunk_slots), worst_setting.total_slots))
        estimate = estimate_engineering_components(
            slots=worst_setting.total_slots,
            channels=len(channels),
            points_per_slot=max_points,
            retain_waveforms=retain,
            filter_tail_samples=tail,
            filter_delay_samples=delay_samples,
            chunk_slots=chunk,
            mode_bytes=int(worst_setting.estimate.get("state_bytes", 0))
            + int(worst_setting.estimate.get("state_copy_bytes", 0))
            + int(worst_setting.estimate.get("local_workspace_bytes", 0))
            + int(worst_setting.estimate.get("dense_workspace_bytes", 0)),
            cross_moment_bytes=int(worst_setting.estimate.get("moment_pending_bytes", 0))
            + int(worst_setting.estimate.get("moment_results_bytes", 0))
            + int(worst_setting.estimate.get("slice_bytes", 0)),
            container_bytes=int(worst_setting.estimate.get("history_container_bytes", 0))
            + int(worst_setting.estimate.get("records_bytes", 0))
            + int(worst_setting.estimate.get("queue_bytes", 0))
            + int(worst_setting.estimate.get("config_input_readout_bytes", 0)),
        )
        estimate["budget_bytes"] = budget
        estimate["chunks_tried"] = chunk
        if best is None or estimate["total_bytes"] < best["total_bytes"]:
            best = estimate
        if budget <= 0 or estimate["total_bytes"] <= budget:
            return estimate, chunk
    assert best is not None
    try:
        enforce_engineering_budget(best, budget if budget > 0 else None)
    except BudgetError as exc:
        exc.details = {  # type: ignore[attr-defined]
            "estimate": {k: v for k, v in best.items() if k != "chunks_tried"},
            "budget_bytes": budget,
        }
        raise
    return best, int(best["chunk_slots"])


def _stored_config(
    prepared: PreparedRun,
    spec: EngineeringSpec,
    plan: EngineeringPlan,
    channels: Mapping[str, EngineeringChannel],
    delay_schedule: DelaySchedule | None,
    budget: Mapping[str, Any],
    chunk_slots: int,
    primary: str,
    diagnostics: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    config_raw = copy.deepcopy(dict(spec.raw))
    # ``spec.raw`` is the canonical parsed form; strip derived fields that
    # strict re-parsing rejects so the stored config is self-contained.
    delays_cfg = config_raw.get("delays")
    if isinstance(delays_cfg, dict):
        for item in delays_cfg.values():
            if isinstance(item, dict):
                item.pop("total_delay_s", None)
    return {
        "schema": ENGINEERING_EXPERIMENT_SCHEMA,
        "config": config_raw,
        "engineering_version": spec.version,
        "plan_fingerprint": plan.fingerprint,
        "is_legacy": plan.is_legacy,
        "capabilities": copy.deepcopy(dict(plan.capabilities)),
        "assumptions": list(plan.assumptions),
        "diagnostics": [dict(item) for item in plan.diagnostics]
        + [dict(item) for item in diagnostics],
        "source_paths": copy.deepcopy(dict(plan.source_paths)),
        "receiver_decisions": {
            cid: ch.decision.to_dict() for cid, ch in sorted(channels.items())
        },
        "channels": {
            cid: {
                "unit": ch.unit,
                "quantized": ch.quantized,
                "points_per_slot": ch.points_per_slot,
                "delay_id": ch.delay_id,
                "response_model": ch.response_model,
                "adc": ch.adc,
                "calibration": ch.calibration,
                "clock": ch.to_dict()["clock"],
                "scale": ch.scale,
                "offset": ch.offset,
            }
            for cid, ch in sorted(channels.items())
        },
        "delay_schedule": _json_safe(delay_schedule.to_dict()) if delay_schedule else None,
        "budget": _json_safe(
            {
                **dict(budget),
                "chunk_slots": chunk_slots,
                "within_budget": True,
            }
        ),
        "chunk_slots": int(chunk_slots),
        "primary": primary,
        "seed": int(prepared.settings.get("seed", 0)),
        "repeat": int(prepared.settings.get("repeat", 0)),
        "algorithm_versions": dict(ALGORITHM_VERSIONS),
        "settings_fingerprint": prepared.fingerprint,
    }


def _assemble(
    prepared: PreparedRun,
    design: Any,
    source_paths: Mapping[str, Any],
    spec: EngineeringSpec,
    plan: EngineeringPlan,
    *,
    project: PreparedProject | None,
    period_s: float,
    diagnostics_extra: Sequence[Mapping[str, Any]] = (),
) -> PreparedEngineeringRun:
    channels, delay_schedule, channel_diags = _build_channels(
        design, spec, plan, settings=prepared.settings, period_s=period_s
    )
    if not channels:
        raise EngineeringError(
            "工程配置至少需要一条接收链",
            code="missing_field",
            location="engineering.receivers",
        )
    if prepared.mode != "sample":
        raise EngineeringError(
            "工程接收链与波形需要采样模式（theory 模式不产生可交付读数）",
            code="engineering_requires_sampling",
            location="settings.mode",
        )
    requires_review = any(
        decision.calibration_status != "valid" for decision in plan.bound_receivers.values()
    )
    diagnostics = tuple(dict(item) for item in plan.diagnostics) + tuple(
        dict(item) for item in channel_diags
    )
    budget, chunk_slots = _budget_for(prepared, channels, spec)
    primary = sorted(channels)[0]
    stored = _stored_config(
        prepared,
        spec,
        plan,
        channels,
        delay_schedule,
        budget,
        chunk_slots,
        primary,
        diagnostics,
    )
    stored_hash = _hash(stored)
    identity = _hash(
        {
            "prepared_fingerprint": prepared.fingerprint,
            "engineering_fingerprint": plan.fingerprint,
            "stored_config_hash": stored_hash,
            "algorithm_versions": ALGORITHM_VERSIONS,
            "budget_total": budget["total_bytes"],
        }
    )
    return PreparedEngineeringRun(
        project=project,
        prepared=prepared,
        engineering_plan=plan,
        spec=spec,
        channels=channels,
        primary=primary,
        delay_schedule=delay_schedule,
        budget=budget,
        chunk_slots=chunk_slots,
        identity=identity,
        stored_config=stored,
        stored_config_hash=stored_hash,
        requires_review=requires_review,
        diagnostics=diagnostics,
        capabilities=dict(plan.capabilities),
    )


def prepare_engineering_run(
    project: Any,
    settings: Mapping[str, Any] | None = None,
    machine: Any = None,
    start: Mapping[str, Any] | None = None,
    engineering: Mapping[str, Any] | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    model_choices: Mapping[str, Any] | None = None,
) -> PreparedEngineeringRun:
    """Expand, machine-bind, override once, resolve calibration and freeze."""

    raw = project
    if isinstance(raw, Mapping) and raw.get("schema") == "engineering_project_v1":
        from cvsim.tdm.engineering import unpack_engineering_project

        raw_project, embedded = unpack_engineering_project(raw)
        raw = raw_project
        if engineering is None:
            engineering = embedded
    base = prepare_project_run(
        raw,
        settings,
        overrides=overrides,
        model_choices=model_choices,
    )
    start_map = dict(start or {})
    overrides_applied = start_map.get("parameter_overrides")
    prepared = bind_machine_to_prepared(
        base.prepared,
        machine,
        parameter_overrides=overrides_applied,
    )
    # Rebuild the PreparedProject wrapper with the effective prepared run so
    # provenance and identity stay consistent without re-applying overrides.
    if prepared is not base.prepared:
        project_wrapper = PreparedProject(
            project=base.project,
            flat=base.flat,
            prepared=prepared,
            overrides=dict(overrides or {}),
            model_choices=dict(model_choices or {}),
            machine=machine,
            identity=_hash(
                {
                    "project_design_id": base.project.design_id,
                    "project_revision": base.project.revision,
                    "prepared_fingerprint": prepared.fingerprint,
                    "settings": dict(prepared.settings),
                    "machine": machine.identity if hasattr(machine, "identity") else None,
                }
            ),
            setting_identities=base.setting_identities,
            diagnostics=base.diagnostics,
        )
    else:
        project_wrapper = base
    spec = parse_engineering(engineering)
    plan = bind_engineering(spec, prepared.design, base.flat.source_map.to_dict())
    period = spec.time_base.get("slot_period_s")
    if period is None:
        period = getattr(prepared.design, "clock_period_s", None)
    if period is None or float(period) <= 0.0:
        raise EngineeringError(
            "缺少正的 slot_period_s（不得默认按 40 ns）",
            code="missing_field",
            location="engineering.time_base.slot_period_s",
        )
    period = float(period)
    design_clock = getattr(prepared.design, "clock_period_s", None)
    if design_clock is not None and abs(float(design_clock) - period) > 1e-15 * max(
        1.0, abs(period)
    ):
        raise EngineeringError(
            "工程槽周期与设计时钟不一致",
            code="invalid_value",
            location="engineering.time_base.slot_period_s",
        )
    return _assemble(
        prepared,
        prepared.design,
        base.flat.source_map.to_dict(),
        spec,
        plan,
        project=project_wrapper,
        period_s=period,
    )


def rebuild_engineering_run(
    prepared: PreparedRun, stored_config: Mapping[str, Any]
) -> PreparedEngineeringRun:
    """Rebuild an engineering run purely from stored configuration content."""

    if not isinstance(stored_config, Mapping):
        raise EngineeringError("stored_config 必须是对象", code="invalid_stored_config")
    if stored_config.get("schema") != ENGINEERING_EXPERIMENT_SCHEMA:
        raise EngineeringError(
            f"不支持的工程配置版本 {stored_config.get('schema')!r}",
            code="unsupported_version",
        )
    config_raw = stored_config.get("config")
    if not isinstance(config_raw, Mapping):
        raise EngineeringError("缺少工程配置内容", code="missing_field")
    spec = parse_engineering(dict(config_raw))
    plan = bind_engineering(
        spec, prepared.design, dict(stored_config.get("source_paths", {}))
    )
    if plan.fingerprint != stored_config.get("plan_fingerprint"):
        raise EngineeringError(
            "重建的工程计划指纹与存储记录不一致",
            code="incompatible_config",
        )
    period = spec.time_base.get("slot_period_s")
    if period is None:
        period = getattr(prepared.design, "clock_period_s", None)
    if period is None or float(period) <= 0.0:
        raise EngineeringError("缺少正的 slot_period_s", code="missing_field")
    channels, delay_schedule, channel_diags = _build_channels(
        prepared.design, spec, plan, settings=prepared.settings, period_s=float(period)
    )
    if not channels:
        raise EngineeringError("工程配置至少需要一条接收链", code="missing_field")
    # Verify content-verifiable coefficients and units against stored config.
    stored_channels = stored_config.get("channels", {})
    if not isinstance(stored_channels, Mapping) or set(stored_channels) != set(channels):
        raise EngineeringError("存储的接收链集合与配置不一致", code="incompatible_config")
    for cid, ch in channels.items():
        s = stored_channels[cid]
        if ch.unit != s.get("unit") or ch.quantized != s.get("quantized"):
            raise EngineeringError("接收链单位/量化配置与存储不一致", code="incompatible_config")
        rm = s.get("response_model", {})
        if rm.get("content_hash") != ch.response_model["content_hash"]:
            raise EngineeringError(
                f"接收链 {cid} 响应系数内容校验失败", code="incompatible_config"
            )
        if int(s.get("points_per_slot", -1)) != ch.points_per_slot:
            raise EngineeringError("采样点数与存储不一致", code="incompatible_config")
    stored_hash = stored_config.get("stored_config_hash")
    if stored_hash is not None and stored_hash != _hash(stored_config):
        raise EngineeringError("存储配置内容摘要不匹配", code="corrupted_config")
    budget = dict(stored_config.get("budget", {}))
    diagnostics = tuple(dict(item) for item in stored_config.get("diagnostics", []))
    identity_payload = {
        "prepared_fingerprint": prepared.fingerprint,
        "engineering_fingerprint": plan.fingerprint,
        "stored_config_hash": _hash(stored_config),
        "algorithm_versions": stored_config.get("algorithm_versions", ALGORITHM_VERSIONS),
        "budget_total": budget.get("total_bytes"),
    }
    return PreparedEngineeringRun(
        project=None,
        prepared=prepared,
        engineering_plan=plan,
        spec=spec,
        channels=channels,
        primary=str(stored_config.get("primary", sorted(channels)[0])),
        delay_schedule=delay_schedule,
        budget=budget,
        chunk_slots=int(stored_config.get("chunk_slots", 1)),
        identity=_hash(identity_payload),
        stored_config=dict(stored_config),
        stored_config_hash=_hash(stored_config),
        requires_review=any(
            decision.calibration_status != "valid"
            for decision in plan.bound_receivers.values()
        ),
        diagnostics=diagnostics + tuple(channel_diags),
        capabilities=dict(plan.capabilities),
    )


def summarize_engineering_run(run: PreparedEngineeringRun) -> dict[str, Any]:
    """JSON-safe summary shared by validation, creation and experiment list."""

    return {
        "schema": ENGINEERING_EXPERIMENT_SCHEMA,
        "identity": run.identity,
        "plan_fingerprint": run.engineering_fingerprint,
        "config_hash": run.stored_config_hash,
        "requires_review": run.requires_review,
        "primary": run.primary,
        "channels": {
            cid: {
                "unit": ch.unit,
                "model": ch.decision.actual_model,
                "calibration_status": ch.decision.calibration_status,
                "quantized": ch.quantized,
                "points_per_slot": ch.points_per_slot,
                "delay_id": ch.delay_id,
                "response": ch.response_model,
                "capabilities": ch.decision.available_outputs,
            }
            for cid, ch in sorted(run.channels.items())
        },
        "capabilities": _json_safe(dict(run.capabilities)),
        "assumptions": list(run.engineering_plan.assumptions),
        "diagnostics": [dict(item) for item in run.diagnostics],
        "delay_schedule": _json_safe(run.delay_schedule.to_dict())
        if run.delay_schedule
        else None,
        "budget": _json_safe(dict(run.budget)),
        "chunk_slots": run.chunk_slots,
        "algorithm_versions": dict(ALGORITHM_VERSIONS),
        "config": _json_safe(dict(run.stored_config.get("config", {}))),
    }


# ---------------------------------------------------------------------------
# Per-slot Lab engineering state and readout processing
# ---------------------------------------------------------------------------


@dataclass
class ChannelProgress:
    """Mutable per-channel streaming progress (serialized inside checkpoints)."""

    response_state: ResponseState | None = None
    pending: list[dict[str, Any]] = field(default_factory=list)
    archive_ids: list[str] = field(default_factory=list)
    slot: int = -1

    def copy(self) -> ChannelProgress:
        return ChannelProgress(
            response_state=self.response_state.copy() if self.response_state is not None else None,
            pending=[copy.deepcopy(item) for item in self.pending],
            archive_ids=list(self.archive_ids),
            slot=self.slot,
        )


@dataclass
class LabEngineeringState:
    """Engineering session state: primary causal state plus channel pipelines."""

    state: EngineeringRunState
    progress: dict[str, ChannelProgress] = field(default_factory=dict)
    pending_ideal: dict[tuple[int, str], float] = field(default_factory=dict)
    version: str = LAB_STATE_VERSION

    def copy(self) -> LabEngineeringState:
        return LabEngineeringState(
            state=self.state.copy(),
            progress={k: v.copy() for k, v in self.progress.items()},
            pending_ideal=dict(self.pending_ideal),
            version=self.version,
        )


@dataclass
class LabEngineeringStep:
    """Engineering contributions produced while closing one optical slot."""

    state: LabEngineeringState
    records: tuple[dict[str, Any], ...]
    windows: tuple[dict[str, Any], ...]
    waveforms: tuple[dict[str, Any], ...]
    visible: dict[str, Any] | None
    controls: tuple[dict[str, Any], ...]
    events: tuple[dict[str, Any], ...]
    summary: dict[str, Any]


def _first_sample_index_at_or_after(clock: SampleClock, time_s: float) -> int:
    """Absolute sample index of the first clock sample at or after ``time_s``."""

    origin = float(clock.origin_s)
    period = float(clock.actual_period_s)
    if not math.isfinite(period) or period <= 0.0:
        raise EngineeringLabError("clock actual period must be positive", code="invalid_clock")
    max_jitter = max((abs(float(v)) for v in clock.jitter.values()), default=0.0)
    lo = max(0, int(math.floor((float(time_s) - origin - max_jitter) / period)) - 1)
    idx = lo
    while clock.actual_time(idx) < float(time_s):
        idx += 1
    return int(idx)


def _fresh_response_state(
    response_plan: ResponsePlan, clock: SampleClock, slot_start_s: float, period_s: float
) -> ResponseState:
    fresh = initialize_response(response_plan, 1)
    grid = sample_times(clock, slot_start_s, slot_start_s + period_s)
    if grid.count:
        first_index = int(grid.indices[0])
    else:
        first_index = _first_sample_index_at_or_after(clock, slot_start_s)
    return ResponseState(
        filter_state=fresh.filter_state,
        input_buffer=fresh.input_buffer,
        output_buffer=fresh.output_buffer,
        sample_index=first_index,
        last_time_s=first_index * float(response_plan.dt),
        channels=fresh.channels,
    )


def initialize_lab_engineering_state(run: PreparedEngineeringRun) -> LabEngineeringState:
    progress: dict[str, ChannelProgress] = {}
    for cid, ch in sorted(run.channels.items()):
        period_s = float(ch.run_plan.slot_period_s)
        progress[cid] = ChannelProgress(
            response_state=_fresh_response_state(ch.response_plan, ch.clock, 0.0, period_s)
            if ch.response_plan is not None
            else None,
            pending=[],
            archive_ids=[],
            slot=-1,
        )
    return LabEngineeringState(
        state=initialize_engineering_state(run.channels[run.primary].run_plan),
        progress=progress,
    )


def _response_to_dict(state: ResponseState | None) -> dict[str, Any] | None:
    if state is None:
        return None
    return {
        "filter_state": [float(v) for v in np.asarray(state.filter_state).reshape(-1)],
        "input_buffer": np.asarray(state.input_buffer).tolist(),
        "output_buffer": np.asarray(state.output_buffer).tolist(),
        "sample_index": int(state.sample_index),
        "last_time_s": float(state.last_time_s),
        "channels": int(state.channels),
    }


def _response_from_dict(raw: Mapping[str, Any] | None) -> ResponseState | None:
    if raw is None:
        return None
    return ResponseState(
        filter_state=np.asarray(raw.get("filter_state", [0.0]), dtype=float),
        input_buffer=np.asarray(raw.get("input_buffer", []), dtype=float).reshape(
            np.asarray(raw.get("input_buffer", []), dtype=float).shape
        )
        if raw.get("input_buffer")
        else np.zeros((0, int(raw.get("channels", 1))), dtype=float),
        output_buffer=np.asarray(raw.get("output_buffer", []), dtype=float),
        sample_index=int(raw.get("sample_index", 0)),
        last_time_s=float(raw.get("last_time_s", 0.0)),
        channels=int(raw.get("channels", 1)),
    )


def serialize_lab_state(state: LabEngineeringState) -> dict[str, Any]:
    """JSON-safe extra metadata; the primary B5 state uses its own codec."""

    return {
        "version": state.version,
        "progress": {
            cid: {
                "response_state": _response_to_dict(prog.response_state),
                "pending": copy.deepcopy(prog.pending),
                "archive_ids": list(prog.archive_ids),
                "slot": int(prog.slot),
            }
            for cid, prog in sorted(state.progress.items())
        },
        "pending_ideal": [
            [int(slot), str(cid), float(value)]
            for (slot, cid), value in sorted(state.pending_ideal.items())
        ],
    }


def deserialize_lab_state(
    primary_state: EngineeringRunState, extra: Mapping[str, Any]
) -> LabEngineeringState:
    progress: dict[str, ChannelProgress] = {}
    raw_progress = extra.get("progress", {}) if isinstance(extra, Mapping) else {}
    for cid, item in raw_progress.items():
        progress[str(cid)] = ChannelProgress(
            response_state=_response_from_dict(item.get("response_state")),
            pending=[copy.deepcopy(x) for x in item.get("pending", [])],
            archive_ids=[str(x) for x in item.get("archive_ids", [])],
            slot=int(item.get("slot", -1)),
        )
    pending_ideal: dict[tuple[int, str], float] = {}
    if isinstance(extra, Mapping):
        for item in extra.get("pending_ideal", []) or []:
            if isinstance(item, (list, tuple)) and len(item) == 3:
                pending_ideal[(int(item[0]), str(item[1]))] = float(item[2])
    return LabEngineeringState(
        state=primary_state,
        progress=progress,
        pending_ideal=pending_ideal,
        version=str(extra.get("version", LAB_STATE_VERSION)),
    )


def _slot_rng(identity: str, cid: str, slot: int) -> np.random.Generator:
    digest = hashlib.sha256(f"{identity}:{cid}:{slot}".encode()).digest()
    seed = int.from_bytes(digest[:8], "little", signed=False)
    return np.random.default_rng(seed)


def _build_window_result(
    channel: EngineeringChannel,
    name: str,
    start_s: float,
    stop_s: float,
    value: float | None,
    valid: bool,
    reason: str,
    unit: str,
    quantized: bool,
    exact_analog: bool,
    triggers_control: bool,
    weights: Any,
    *,
    calibration: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    cal = calibration if calibration is not None else channel.calibration
    return {
        "name": name,
        "detector": channel.receiver_id,
        "start_s": float(start_s),
        "stop_s": float(stop_s),
        "value": None if value is None or not math.isfinite(float(value)) else float(value),
        "valid": bool(valid),
        "reason": reason or None,
        "unit": unit,
        "quantized": bool(quantized),
        "exact_analog": bool(exact_analog),
        "triggers_control": bool(triggers_control),
        "weights": _json_safe(weights),
        "calibration_version": cal.get("version", "v0"),
        "reference_plane": cal.get("reference_plane", "adc_input"),
    }


def _process_slot_waveform(
    run: PreparedEngineeringRun,
    channel: EngineeringChannel,
    progress: ChannelProgress,
    *,
    slot: int,
    x_sample: float,
    period_s: float,
) -> tuple[dict[str, Any], ResponseState | None, list[dict[str, Any]]]:
    """Run response -> ADC -> windows for one slot, returning block and windows."""

    start_s = slot * period_s
    stop_s = start_s + period_s
    clock = channel.clock
    grid = sample_times(clock, start_s, stop_s)
    n = int(grid.count)
    times = np.asarray(grid.actual_times, dtype=float)
    rng = _slot_rng(run.identity, channel.receiver_id, slot)
    # Extra LO/technical noise beyond an ideal vacuum slot (synthetic model).
    extra_var = max(0.0, float(channel.receiver_map.shot_var) - 0.5)
    if extra_var > 0.0:
        normalized = float(x_sample) + math.sqrt(extra_var) * rng.normal(size=n)
    else:
        normalized = np.full(n, float(x_sample), dtype=float)
    response_plan = channel.response_plan
    assert response_plan is not None
    state_in = progress.response_state or initialize_response(response_plan, 1)
    if n and int(grid.indices[0]) != int(state_in.sample_index):
        raise EngineeringLabError(
            f"slot {slot}: 响应状态游标 {int(state_in.sample_index)} 与首个样本索引 "
            f"{int(grid.indices[0])} 不一致",
            code="response_state_misaligned",
            details={
                "slot": int(slot),
                "state_sample_index": int(state_in.sample_index),
                "grid_first_index": int(grid.indices[0]),
            },
        )
    until_s = (
        (int(grid.indices[-1]) + 1) * float(response_plan.dt)
        if n
        else int(state_in.sample_index) * float(response_plan.dt)
    )
    block = advance_response(
        response_plan,
        state_in,
        normalized.reshape((n, 1)),
        until_s=until_s,
    )
    filtered_norm = np.asarray(block.values[:, 0], dtype=float)
    physical = channel.scale * filtered_norm + channel.offset
    adc_spec = (
        AdcSpec(**channel.adc) if channel.adc is not None else None
    )
    codes: list[Any]
    if adc_spec is not None:
        samples = digitize(
            type("B", (), {"values": physical, "indices": grid.indices})(),
            clock,
            adc_spec,
            indices=np.asarray(grid.indices, dtype=np.int64),
        )
        reconstructed = samples.reconstructed_voltages()
        codes = [int(c) for c in samples.codes]
        missing = [bool(v) for v in samples.missing]
        saturated = [bool(v) for v in samples.saturated]
        quantized = True
        sample_block = samples
        waveform_columns: dict[str, Any] = {
            "times_s": [float(v) for v in samples.actual_times],
            "sample_indices": [int(v) for v in samples.indices],
            "codes": codes,
            "missing": missing,
            "saturated": saturated,
            "reconstructed_v": [
                None if not np.isfinite(v) else float(v) for v in reconstructed
            ],
        }
    else:
        missing = [bool(v) for v in grid.missing]
        codes = [None] * n
        saturated = [False] * n
        quantized = False
        analog = [
            None if miss or not np.isfinite(v) else float(v)
            for v, miss in zip(physical, missing, strict=True)
        ]
        waveform_columns = {
            "times_s": [float(v) for v in times],
            "sample_indices": [int(v) for v in grid.indices],
            "codes": codes,
            "missing": missing,
            "saturated": saturated,
            "reconstructed_v": analog,
            "analog": True,
        }
        # Build a synthetic SampleBlock for window extraction with analog values.
        observation = np.asarray(
            [np.nan if miss else float(v) for v, miss in zip(physical, missing, strict=True)],
            dtype=float,
        )
        sample_block = SampleBlock(
            indices=np.asarray(grid.indices, dtype=np.int64),
            nominal_times=np.asarray(grid.nominal_times, dtype=float),
            actual_times=times,
            analog_v=observation.copy(),
            observation_v=observation.copy(),
            codes=np.full(n, -1, dtype=np.int64),
            missing=np.asarray(missing, dtype=bool),
            saturated=np.zeros(n, dtype=bool),
            low=0.0,
            high=0.0,
            bits=0,
            encoding="synthetic_analog",
            delivery_times_s=times.copy(),
            clock_name=clock.name,
            clock_version=clock.version,
            jitter_source="none" if not clock.jitter else f"{clock.source}:jitter",
            unit=channel.unit,
        )
    calibration = Calibration(**channel.calibration)
    windows_out: list[dict[str, Any]] = []
    templates = run.spec.windows
    if templates:
        window_specs = [
            WindowSpec(
                start_s=slot * period_s + float(item.get("start_s", 0.0)),
                stop_s=slot * period_s + float(item.get("stop_s", period_s)),
                name=str(item.get("name", f"w{i}")),
                integration=str(item.get("integration", "rectangular")),
            )
            for i, item in enumerate(templates)
            if float(item.get("start_s", 0.0)) >= 0.0
            and float(item.get("stop_s", period_s)) <= period_s + 1e-18
        ]
        if window_specs:
            try:
                wb = extract_windows(
                    sample_block,
                    window_specs,
                    calibration,
                    use_quantized=adc_spec is not None,
                )
                window_unit = "normalized_quadrature"
                for idx, name in enumerate(wb.names):
                    windows_out.append(
                        _build_window_result(
                            channel,
                            name,
                            wb.intervals[idx][0],
                            wb.intervals[idx][1],
                            float(wb.values[idx]) if wb.valid[idx] else None,
                            bool(wb.valid[idx]),
                            wb.reasons[idx] if idx < len(wb.reasons) else "",
                            window_unit,
                            bool(wb.quantized),
                            bool(wb.exact_analog),
                            bool(wb.triggers_control[idx]),
                            wb.weights[idx].tolist() if idx < len(wb.weights) else [],
                        )
                    )
            except TdmError as exc:
                for spec_item in window_specs:
                    windows_out.append(
                        _build_window_result(
                            channel,
                            spec_item.name,
                            spec_item.start_s,
                            spec_item.stop_s,
                            None,
                            False,
                            getattr(exc, "code", "window_invalid"),
                            "normalized_quadrature",
                            adc_spec is not None,
                            adc_spec is None,
                            False,
                            [],
                        )
                    )
    block_payload = {
        "block_id": f"{channel.receiver_id}:slot:{slot}",
        "detector": channel.receiver_id,
        "slot": int(slot),
        "unit": channel.unit,
        "quantized": quantized,
        "adc": channel.adc,
        "clock": {
            "name": clock.name,
            "period_s": clock.period_s,
            "version": clock.version,
        },
        "sample_count": int(n),
        "valid": not any(missing),
        "reasons": ["missing_samples"] if any(missing) else [],
        "saturated_any": bool(any(saturated)),
        "samples": waveform_columns,
        "response": channel.response_model,
        "calibration": channel.calibration,
    }
    return block_payload, block.state, windows_out


def _finite_float(value: Any, *, label: str, code: str) -> float:
    if isinstance(value, bool) or not isinstance(
        value, (int, float, np.integer, np.floating)
    ):
        raise EngineeringLabError(f"{label} must be a real number", code=code)
    number = float(value)
    if not math.isfinite(number):
        raise EngineeringLabError(f"{label} must be finite", code=code)
    return number


def _recover_normalized_sample_from_block(
    block: Mapping[str, Any], channel: EngineeringChannel
) -> float:
    """Recover the ideal normalized sample from a legacy waveform block.

    Only models with an invertible deterministic constant-input relation are
    accepted (identity or single-pole without quantization).  Anything else is
    rejected explicitly rather than silently defaulting to zero.
    """

    if bool(block.get("quantized", channel.quantized)):
        raise EngineeringLabError(
            "旧 pending 缺少 value，且量化波形无法可靠还原理想样本",
            code="legacy_pending_unrecoverable",
        )
    samples = block.get("samples")
    if not isinstance(samples, Mapping):
        raise EngineeringLabError(
            "旧 pending 缺少 value，且波形块缺少 samples",
            code="legacy_pending_unrecoverable",
        )
    raw_values = samples.get("reconstructed_v")
    if not isinstance(raw_values, (list, tuple, np.ndarray)):
        raise EngineeringLabError(
            "旧 pending 缺少 value，且波形块缺少 reconstructed_v",
            code="legacy_pending_unrecoverable",
        )
    try:
        values = np.asarray(
            [np.nan if item is None else float(item) for item in raw_values], dtype=float
        )
    except (TypeError, ValueError) as exc:
        raise EngineeringLabError(
            f"旧 pending 波形数值无法解析：{exc}", code="legacy_pending_unrecoverable"
        ) from exc
    if values.ndim != 1 or values.size == 0:
        raise EngineeringLabError(
            "旧 pending 波形数值为空或形状非法", code="legacy_pending_unrecoverable"
        )
    response = block.get("response")
    if not isinstance(response, Mapping):
        response = channel.response_model
    kind = str(response.get("kind", "identity"))
    try:
        dc_gain = float(response.get("dc_gain", 1.0))
    except (TypeError, ValueError) as exc:
        raise EngineeringLabError(
            "旧 pending 响应增益非法", code="legacy_pending_unrecoverable"
        ) from exc
    if not math.isfinite(dc_gain) or dc_gain <= 0.0:
        raise EngineeringLabError(
            "旧 pending 响应增益非正", code="legacy_pending_unrecoverable"
        )
    scale = float(channel.scale)
    offset = float(channel.offset)
    if abs(scale) < 1e-30 or not math.isfinite(scale) or not math.isfinite(offset):
        raise EngineeringLabError(
            "旧 pending 通道换算系数非法", code="legacy_pending_unrecoverable"
        )
    filtered = (values - offset) / scale
    delay_raw = response.get("delay_samples", 0)
    try:
        delay_samples = int(delay_raw)
    except (TypeError, ValueError) as exc:
        raise EngineeringLabError(
            "旧 pending 响应延迟非法", code="legacy_pending_unrecoverable"
        ) from exc
    if delay_samples < 0:
        raise EngineeringLabError(
            "旧 pending 响应延迟为负", code="legacy_pending_unrecoverable"
        )
    candidates: list[float] = []
    if kind == "identity":
        if delay_samples >= filtered.size:
            raise EngineeringLabError(
                "旧 pending identity 波形有效样本不足",
                code="legacy_pending_unrecoverable",
            )
        for value in filtered[delay_samples:]:
            if math.isfinite(float(value)):
                candidates.append(float(value) / dc_gain)
    elif kind == "single_pole":
        pole_raw = response.get("pole")
        if pole_raw is None:
            fc_raw = response.get("fc_hz")
            dt = _finite_float(
                response.get("dt", channel.clock.period_s),
                label="response dt",
                code="legacy_pending_unrecoverable",
            )
            if fc_raw is None:
                raise EngineeringLabError(
                    "旧 pending single_pole 缺少 pole/fc_hz",
                    code="legacy_pending_unrecoverable",
                )
            fc = _finite_float(
                fc_raw, label="response fc_hz", code="legacy_pending_unrecoverable"
            )
            pole_raw = math.exp(-2.0 * math.pi * fc * dt)
        try:
            pole = float(pole_raw)
        except (TypeError, ValueError) as exc:
            raise EngineeringLabError(
                "旧 pending single_pole 极点非法", code="legacy_pending_unrecoverable"
            ) from exc
        if not (0.0 < pole < 1.0):
            raise EngineeringLabError(
                "旧 pending single_pole 极点超出因果稳定范围",
                code="legacy_pending_unrecoverable",
            )
        alpha = (1.0 - pole) * dc_gain
        if abs(alpha) < 1e-30:
            raise EngineeringLabError(
                "旧 pending single_pole 递推系数为零", code="legacy_pending_unrecoverable"
            )
        for index in range(delay_samples + 1, filtered.size):
            y_prev = float(filtered[index - 1])
            y_cur = float(filtered[index])
            if math.isfinite(y_prev) and math.isfinite(y_cur):
                candidates.append((y_cur - pole * y_prev) / alpha)
    else:
        raise EngineeringLabError(
            f"旧 pending 缺少 value，且响应类型 {kind!r} 无法可靠还原",
            code="legacy_pending_unrecoverable",
        )
    if not candidates:
        raise EngineeringLabError(
            "旧 pending 缺少 value，且波形不含可还原样本",
            code="legacy_pending_unrecoverable",
        )
    first = candidates[0]
    tolerance = 1e-8 * max(1.0, abs(first))
    if any(abs(value - first) > tolerance for value in candidates):
        raise EngineeringLabError(
            "旧 pending 缺少 value，且波形递推得到的样本不一致",
            code="legacy_pending_unrecoverable",
        )
    return float(np.mean(np.asarray(candidates, dtype=float)))


def _pending_record_from_entry(
    pending: Mapping[str, Any],
    channel: EngineeringChannel,
    period_s: float,
) -> dict[str, Any]:
    if not isinstance(pending, Mapping):
        raise EngineeringLabError("pending entry must be a mapping", code="invalid_pending_entry")
    block = pending.get("block")
    if not isinstance(block, Mapping):
        raise EngineeringLabError(
            "pending entry is missing waveform block", code="invalid_pending_entry"
        )
    raw_record_id = pending.get("record_id")
    if raw_record_id is None:
        raise EngineeringLabError(
            "pending entry is missing record_id", code="invalid_pending_entry"
        )
    raw_slot = pending.get("slot", block.get("slot"))
    if isinstance(raw_slot, bool) or not isinstance(raw_slot, (int, np.integer)):
        raise EngineeringLabError(
            "pending entry slot must be an integer", code="invalid_pending_entry"
        )
    slot = int(raw_slot)
    if slot < 0:
        raise EngineeringLabError(
            "pending entry slot must be non-negative", code="invalid_pending_entry"
        )
    block_slot = block.get("slot")
    if block_slot is not None and not isinstance(block_slot, bool):
        try:
            block_slot_int = int(block_slot)
        except (TypeError, ValueError) as exc:
            raise EngineeringLabError(
                "waveform block slot must be an integer", code="invalid_pending_entry"
            ) from exc
        if block_slot_int != slot:
            raise EngineeringLabError(
                "pending entry slot does not match waveform block slot",
                code="invalid_pending_entry",
            )
    if "value" in pending and pending["value"] is not None:
        value = _finite_float(
            pending["value"], label="pending value", code="invalid_pending_entry"
        )
    else:
        value = _recover_normalized_sample_from_block(block, channel)
    raw_measured = pending.get("measured_s")
    measured_s = (
        _finite_float(raw_measured, label="pending measured_s", code="invalid_pending_entry")
        if raw_measured is not None
        else (slot + 1) * period_s
    )
    raw_window = pending.get("window")
    if raw_window is None:
        window = [slot * period_s, (slot + 1) * period_s]
    else:
        if not isinstance(raw_window, (list, tuple)) or len(raw_window) != 2:
            raise EngineeringLabError(
                "pending entry window must be [start_s, stop_s]", code="invalid_pending_entry"
            )
        w0 = _finite_float(
            raw_window[0], label="pending window start_s", code="invalid_pending_entry"
        )
        w1 = _finite_float(
            raw_window[1], label="pending window stop_s", code="invalid_pending_entry"
        )
        if w1 <= w0:
            raise EngineeringLabError(
                "pending entry window requires stop_s > start_s", code="invalid_pending_entry"
            )
        window = [w0, w1]
    raw_available = pending.get("available_s")
    available_s = (
        _finite_float(
            raw_available, label="pending available_s", code="invalid_pending_entry"
        )
        if raw_available is not None
        else measured_s + float(channel.run_plan.delivery_latency_s)
    )
    raw_quantized = pending.get("quantized")
    quantized = (
        bool(raw_quantized)
        if raw_quantized is not None
        else bool(block.get("quantized", channel.quantized))
    )
    raw_saturated = pending.get("saturated")
    saturated = (
        bool(raw_saturated)
        if raw_saturated is not None
        else bool(block.get("saturated_any", False))
    )
    raw_source = pending.get("sample_source", "external")
    raw_device = pending.get("device")
    if raw_device is None:
        raw_device = block.get("detector", channel.receiver_id)
    return {
        "id": str(raw_record_id),
        "slot": slot,
        "device": str(raw_device),
        "value": value,
        "sample_source": str(raw_source),
        "measured_s": measured_s,
        "available_s": available_s,
        "delivered_s": available_s,
        "window": window,
        "quantized": quantized,
        "saturated": saturated,
        "hidden": False,
    }


def _validate_lab_advance_inputs(
    state: LabEngineeringState, slot: int, slot_end_s: Any, period_s: float
) -> None:
    if not isinstance(state, LabEngineeringState):
        raise EngineeringLabError(
            "state must be LabEngineeringState", code="invalid_state"
        )
    if isinstance(slot, bool) or not isinstance(slot, (int, np.integer)) or int(slot) < 0:
        raise EngineeringLabError(
            "slot must be a non-negative integer", code="invalid_slot"
        )
    cursor = int(state.state.slot)
    if int(slot) != cursor:
        raise EngineeringLabError(
            f"slot {int(slot)} 与状态槽位游标 {cursor} 不一致",
            code="slot_cursor_mismatch",
            details={"slot": int(slot), "cursor": cursor},
        )
    if isinstance(slot_end_s, bool) or not isinstance(
        slot_end_s, (int, float, np.integer, np.floating)
    ):
        raise EngineeringLabError(
            "slot_end_s must be a real number", code="invalid_slot_end_s"
        )
    slot_end = float(slot_end_s)
    if not math.isfinite(slot_end):
        raise EngineeringLabError("slot_end_s must be finite", code="invalid_slot_end_s")
    expected = (int(slot) + 1) * period_s
    if not math.isclose(slot_end, expected, rel_tol=1e-12, abs_tol=1e-18):
        raise EngineeringLabError(
            f"slot_end_s={slot_end:.12g} 与槽周期预期 {expected:.12g} 不一致",
            code="slot_end_mismatch",
            details={"slot_end_s": slot_end, "expected_s": expected, "slot": int(slot)},
        )


def advance_lab_engineering(
    run: PreparedEngineeringRun,
    state: LabEngineeringState,
    slot: int,
    ideal_samples: Mapping[str, float],
    *,
    slot_end_s: float,
) -> LabEngineeringStep:
    """Advance every channel by one closed slot and emit public deliveries."""

    period = float(run.channels[run.primary].run_plan.slot_period_s)
    _validate_lab_advance_inputs(state, slot, slot_end_s, period)
    if not isinstance(ideal_samples, Mapping):
        raise EngineeringLabError(
            "ideal_samples must be a mapping", code="invalid_ideal_samples"
        )
    new_state = state.copy()
    retain = bool(run.spec.storage.get("retain_waveforms", False))
    delivered_records: list[dict[str, Any]] = []
    windows_out: list[dict[str, Any]] = []
    waveforms_out: list[dict[str, Any]] = []
    controls_out: list[dict[str, Any]] = []
    events_out: list[dict[str, Any]] = []
    primary_result = None
    for cid in sorted(run.channels):
        channel = run.channels[cid]
        if cid not in ideal_samples:
            raise CausalityError(f"slot {slot}: 缺少接收链 {cid} 的理想读出样本")
        x_sample = _finite_float(
            ideal_samples[cid], label=f"slot {slot} ideal sample {cid}", code="invalid_ideal_sample"
        )
        progress = new_state.progress.setdefault(cid, ChannelProgress())
        block, new_resp_state, slot_windows = _process_slot_waveform(
            run,
            channel,
            progress,
            slot=slot,
            x_sample=x_sample,
            period_s=period,
        )
        progress.response_state = new_resp_state
        progress.slot = slot
        windows_out.extend(slot_windows)
        measured_s = float(slot_end_s)
        available_s = measured_s + float(channel.run_plan.delivery_latency_s)
        record_id = f"{cid}:window:{slot}"
        window = (slot * period, (slot + 1) * period)
        pending_entry = {
            "record_id": record_id,
            "slot": slot,
            "device": cid,
            "value": x_sample,
            "sample_source": "external",
            "measured_s": measured_s,
            "available_s": available_s,
            "window": [float(window[0]), float(window[1])],
            "quantized": bool(channel.quantized),
            "saturated": bool(block["saturated_any"]),
            "block": block,
        }
        # Primary channel uses the B5 causal state; secondary channels mirror
        # delivery timing and emit records without their own control loop.
        if cid == run.primary:
            per_slot_plan = replace(
                channel.run_plan,
                external_samples={slot: x_sample},
                external_meta={
                    slot: {
                        "mean": x_sample,
                        "variance": 0.0,
                        "saturated": bool(block["saturated_any"]),
                        "quantized": bool(channel.quantized),
                    }
                },
                delivery_quantized=bool(channel.quantized),
            )
            primary_result = advance_engineering(per_slot_plan, new_state.state, unit="slot")
            new_state.state = primary_result.state
            events_out.extend(primary_result.events)
            controls_out.extend(primary_result.control_events)
            progress.pending.append(dict(pending_entry))
            delivered_ids = {rec["id"] for rec in primary_result.public_records}
            for pending in list(progress.pending):
                if pending["record_id"] not in delivered_ids:
                    continue
                progress.pending.remove(pending)
                rec = new_state.state.public_records.get(pending["record_id"])
                if rec is None:
                    continue
                block_data = pending["block"]
                delivered_record = _public_record_payload(
                    run, channel, rec, block_data, progress
                )
                delivered_records.append(delivered_record)
                if retain:
                    committed = _committed_waveform_block(
                        block_data, run, rec, int(rec["slot"])
                    )
                    waveforms_out.append(committed)
                    progress.archive_ids.append(committed["block_id"])
                progress.pending = [
                    p for p in progress.pending if p["record_id"] != pending["record_id"]
                ]
        else:
            progress.pending.append(dict(pending_entry))
            due = sorted(
                [
                    p
                    for p in progress.pending
                    if float(p["available_s"]) <= float(slot_end_s)
                ],
                key=lambda p: (float(p["available_s"]), int(p["slot"]), str(p["record_id"])),
            )
            for pending in due:
                progress.pending.remove(pending)
                # Deliver the record produced by its own slot.  Using the
                # current loop variables here would leak the current slot's
                # sample/time into a delayed record (cross-slot mixing).
                rec = _pending_record_from_entry(pending, channel, period)
                pending_slot = int(rec["slot"])
                delivered_record = _public_record_payload(
                    run, channel, rec, pending["block"], progress
                )
                delivered_records.append(delivered_record)
                if retain:
                    committed = _committed_waveform_block(
                        pending["block"], run, rec, pending_slot
                    )
                    waveforms_out.append(committed)
                    progress.archive_ids.append(committed["block_id"])
        # Update primary state's delivery log only via B5; secondary records
        # use the same public availability cutoff below.
    visible_payload = None
    if new_state.state.visible is not None:
        vis = new_state.state.visible
        visible_payload = {
            "status": vis.status,
            "reason": vis.reason,
            "last_available_s": vis.last_available_s,
            "mean": [float(v) for v in vis.mean],
            "covariance": [[float(v) for v in row] for row in vis.cov],
            "output_ids": list(vis.output_ids),
        }
    return LabEngineeringStep(
        state=new_state,
        records=tuple(delivered_records),
        windows=tuple(windows_out),
        waveforms=tuple(waveforms_out),
        visible=visible_payload,
        controls=tuple(controls_out),
        events=tuple(events_out),
        summary={
            "slot": int(slot),
            "records": len(delivered_records),
            "windows": len(windows_out),
            "waveforms": len(waveforms_out),
            "visible_status": visible_payload["status"] if visible_payload else "not_configured",
            "pending_primary": len(new_state.state.pending_delivery),
            "primary_slot": int(new_state.state.slot),
        },
    )


def _sample_column_array(
    raw: Any,
    *,
    name: str,
    length: int | None = None,
) -> np.ndarray:
    if isinstance(raw, (str, bytes)) or raw is None:
        raise EngineeringLabError(
            f"stored waveform {name} must be a 1-D array", code="invalid_samples"
        )
    try:
        array = np.asarray(raw)
    except (TypeError, ValueError) as exc:
        raise EngineeringLabError(
            f"stored waveform {name} is not a valid array: {exc}", code="invalid_samples"
        ) from exc
    if array.ndim != 1:
        raise EngineeringLabError(
            f"stored waveform {name} must be a 1-D array", code="invalid_samples"
        )
    if length is not None and array.shape[0] != length:
        raise EngineeringLabError(
            f"stored waveform {name} length mismatch: got {array.shape[0]}, expected {length}",
            code="sample_length_mismatch",
        )
    return array


def _infer_sample_indices(
    times: np.ndarray, channel: EngineeringChannel
) -> np.ndarray:
    clock = channel.clock
    origin = float(clock.origin_s)
    period = float(clock.actual_period_s)
    if not math.isfinite(period) or period <= 0.0:
        raise EngineeringLabError(
            "sample clock actual period must be positive", code="invalid_clock"
        )
    max_jitter = max((abs(float(v)) for v in clock.jitter.values()), default=0.0)
    radius = int(math.ceil(max_jitter / period)) + 2
    tolerance = max(1e-18, 1e-9 * period)
    inferred: list[int] = []
    for time_s in times:
        t = float(time_s)
        estimate = int(math.floor((t - origin) / period))
        matches = [
            idx
            for idx in range(max(0, estimate - radius), max(0, estimate + radius + 1))
            if abs(clock.actual_time(idx) - t) <= tolerance
        ]
        if len(matches) != 1:
            raise EngineeringLabError(
                "cannot infer sample indices from stored timestamps",
                code="sample_index_unresolved",
                details={"time_s": t},
            )
        inferred.append(matches[0])
    return np.asarray(inferred, dtype=np.int64)


def reextract_window_rows(
    run: PreparedEngineeringRun,
    block: Mapping[str, Any],
    *,
    windows: Sequence[Mapping[str, Any] | WindowSpec] | None = None,
    channel_id: str | None = None,
) -> list[dict[str, Any]]:
    """Re-extract time-mode windows from one stored waveform block.

    Uses only the fixed stored samples/timestamps and the declared
    calibration.  No optics, response filtering, ADC or random draws are
    repeated, so the original experiment record stays unchanged.  Window
    templates (mapping or :class:`WindowSpec`) are slot-relative and must stay
    within ``[0, period_s]``; partially out-of-slot windows are marked invalid
    rather than amplifying edge samples.
    """

    if not isinstance(block, Mapping):
        raise EngineeringLabError(
            "stored waveform block must be a mapping", code="invalid_stored_block"
        )
    cid = str(channel_id or block.get("detector", ""))
    if cid not in run.channels:
        raise EngineeringLabError(
            f"unknown engineering channel {cid!r}", code="unknown_channel"
        )
    channel = run.channels[cid]
    samples_raw = block.get("samples")
    if not isinstance(samples_raw, Mapping):
        raise EngineeringLabError(
            "stored waveform block has no samples", code="missing_samples"
        )
    raw_times = samples_raw.get("times_s", [])
    times_array = _sample_column_array(raw_times, name="times_s")
    try:
        times = times_array.astype(float)
    except (TypeError, ValueError) as exc:
        raise EngineeringLabError(
            f"stored waveform times_s is not numeric: {exc}", code="invalid_samples"
        ) from exc
    if not np.all(np.isfinite(times)):
        raise EngineeringLabError(
            "stored waveform times_s contains non-finite values", code="invalid_samples"
        )
    n = int(times.shape[0])
    raw_missing = samples_raw.get("missing")
    if raw_missing is None:
        missing = np.zeros(n, dtype=bool)
    else:
        missing_array = _sample_column_array(
            raw_missing, name="missing", length=n
        )
        missing = missing_array.astype(bool)
    raw_saturated = samples_raw.get("saturated")
    if raw_saturated is None:
        saturated = np.zeros(n, dtype=bool)
    else:
        saturated_array = _sample_column_array(
            raw_saturated, name="saturated", length=n
        )
        saturated = saturated_array.astype(bool)
    raw_recon = samples_raw.get("reconstructed_v", [])
    recon_array = _sample_column_array(raw_recon, name="reconstructed_v", length=n)
    try:
        recon = np.asarray(
            [np.nan if item is None else float(item) for item in recon_array.tolist()],
            dtype=float,
        )
    except (TypeError, ValueError) as exc:
        raise EngineeringLabError(
            f"stored waveform reconstructed_v is not numeric: {exc}",
            code="invalid_samples",
        ) from exc
    raw_slot = block.get("slot", 0)
    if isinstance(raw_slot, bool) or not isinstance(raw_slot, (int, np.integer)):
        raise EngineeringLabError(
            "stored waveform block slot must be an integer", code="invalid_block_slot"
        )
    slot = int(raw_slot)
    if slot < 0:
        raise EngineeringLabError(
            "stored waveform block slot must be non-negative", code="invalid_block_slot"
        )
    raw_count = block.get("sample_count")
    if raw_count is not None:
        if isinstance(raw_count, bool) or not isinstance(raw_count, (int, np.integer)):
            raise EngineeringLabError(
                "stored waveform sample_count must be an integer",
                code="sample_length_mismatch",
            )
        if int(raw_count) != n:
            raise EngineeringLabError(
                "stored waveform sample_count length mismatch",
                code="sample_length_mismatch",
            )
    period = float(channel.run_plan.slot_period_s)
    if "sample_indices" in samples_raw:
        raw_indices = samples_raw["sample_indices"]
        if isinstance(raw_indices, (str, bytes)) or raw_indices is None:
            raise EngineeringLabError(
                "stored waveform sample_indices must be a 1-D array",
                code="invalid_samples",
            )
        try:
            index_array = np.asarray(raw_indices)
        except (TypeError, ValueError) as exc:
            raise EngineeringLabError(
                f"stored waveform sample_indices is not a valid array: {exc}",
                code="invalid_samples",
            ) from exc
        if index_array.ndim != 1 or index_array.shape[0] != n:
            raise EngineeringLabError(
                "stored waveform sample_indices length mismatch",
                code="sample_length_mismatch",
            )
        try:
            index_float = index_array.astype(float)
        except (TypeError, ValueError) as exc:
            raise EngineeringLabError(
                f"stored waveform sample_indices is not numeric: {exc}",
                code="invalid_samples",
            ) from exc
        if not np.all(np.isfinite(index_float)) or not np.all(
            index_float == np.rint(index_float)
        ):
            raise EngineeringLabError(
                "stored waveform sample_indices must be integers",
                code="invalid_samples",
            )
        if np.any(index_float < 0):
            raise EngineeringLabError(
                "stored waveform sample_indices must be non-negative",
                code="invalid_samples",
            )
        indices = np.rint(index_float).astype(np.int64)
    else:
        indices = _infer_sample_indices(times, channel)
    if n > 1 and np.any(np.diff(indices) <= 0):
        raise EngineeringLabError(
            "stored waveform sample_indices must be strictly increasing",
            code="invalid_sample_indices",
        )
    if n == 0:
        return []
    clock_payload = block.get("clock", {}) if isinstance(block.get("clock"), Mapping) else {}
    clock_name = str(clock_payload.get("name", channel.clock.name))
    clock_version = str(clock_payload.get("version", channel.clock.version))
    adc_info = block.get("adc")
    if adc_info is None:
        adc_info = channel.adc
    quantized = bool(block.get("quantized", False))
    if quantized:
        if not isinstance(adc_info, Mapping):
            raise EngineeringLabError(
                "stored quantized waveform block is missing ADC metadata",
                code="missing_adc_info",
            )
        raw_codes = samples_raw.get("codes", [])
        codes_array = _sample_column_array(raw_codes, name="codes", length=n)
        code_values: list[int] = []
        for item in codes_array.tolist():
            if item is None:
                code_values.append(-1)
                continue
            if isinstance(item, bool):
                raise EngineeringLabError(
                    "stored waveform codes must be integers", code="invalid_samples"
                )
            try:
                if isinstance(item, float) and not item.is_integer():
                    raise ValueError("non-integer code")
                code_values.append(int(item))
            except (TypeError, ValueError) as exc:
                raise EngineeringLabError(
                    f"stored waveform codes contain invalid value {item!r}",
                    code="invalid_samples",
                ) from exc
        codes = np.asarray(code_values, dtype=np.int64)
        try:
            adc_low = float(adc_info.get("vmin", 0.0))
            adc_high = float(adc_info.get("vmax", 1.0))
            adc_bits = int(adc_info.get("bits", 1))
        except (TypeError, ValueError) as exc:
            raise EngineeringLabError(
                f"stored waveform ADC metadata is invalid: {exc}",
                code="invalid_adc_info",
            ) from exc
        sample_block = SampleBlock(
            indices=indices,
            nominal_times=times.copy(),
            actual_times=times.copy(),
            analog_v=recon.copy(),
            observation_v=recon.copy(),
            codes=codes,
            missing=missing,
            saturated=saturated,
            low=adc_low,
            high=adc_high,
            bits=adc_bits,
            encoding=str(adc_info.get("encoding", "synthetic_equal_width")),
            delivery_times_s=times.copy(),
            clock_name=clock_name,
            clock_version=clock_version,
            jitter_source="stored",
            unit=channel.unit,
        )
        use_quantized = True
    else:
        sample_block = SampleBlock(
            indices=indices,
            nominal_times=times.copy(),
            actual_times=times.copy(),
            analog_v=recon.copy(),
            observation_v=recon.copy(),
            codes=np.full(n, -1, dtype=np.int64),
            missing=missing,
            saturated=saturated,
            low=0.0,
            high=0.0,
            bits=0,
            encoding="synthetic_analog",
            delivery_times_s=times.copy(),
            clock_name=clock_name,
            clock_version=clock_version,
            jitter_source="stored",
            unit=channel.unit,
        )
        use_quantized = False
    raw_calibration = block.get("calibration")
    if raw_calibration is None:
        calibration_map = dict(channel.calibration)
    elif isinstance(raw_calibration, Mapping):
        calibration_map = dict(raw_calibration)
    else:
        raise EngineeringLabError(
            "stored waveform calibration must be a mapping",
            code="invalid_calibration",
        )
    try:
        calibration = Calibration(**calibration_map)
    except (TypeError, ValueError) as exc:
        raise EngineeringLabError(
            f"stored waveform calibration is invalid: {exc}",
            code="invalid_calibration",
        ) from exc
    templates: Sequence[Any]
    if windows is None:
        templates = run.spec.windows
    else:
        raw_windows: Any = windows
        if not isinstance(raw_windows, Sequence) or isinstance(raw_windows, (str, bytes)):
            raise EngineeringLabError(
                "windows must be a sequence of WindowSpec or mappings",
                code="invalid_windows",
            )
        templates = raw_windows
    offset = slot * period
    entries: list[tuple[str, Any]] = []
    for index, item in enumerate(templates):
        if isinstance(item, WindowSpec):
            name = f"w{index}" if not item.name else item.name
            a_rel = float(item.start_s)
            b_rel = float(item.stop_s)
            integration = item.integration
        elif isinstance(item, Mapping):
            name = str(item.get("name", item.get("label", f"w{index}")))
            integration = str(item.get("integration", "rectangular"))
            raw_start = item.get("start_s", 0.0)
            raw_stop = item.get("stop_s", period)
            if isinstance(raw_start, bool) or isinstance(raw_stop, bool):
                raise EngineeringLabError(
                    f"window[{index}] start_s/stop_s must be real numbers",
                    code="invalid_window",
                )
            try:
                a_rel = float(raw_start)
                b_rel = float(raw_stop)
            except (TypeError, ValueError) as exc:
                raise EngineeringLabError(
                    f"window[{index}] start_s/stop_s must be real numbers",
                    code="invalid_window",
                ) from exc
            if not math.isfinite(a_rel) or not math.isfinite(b_rel):
                raise EngineeringLabError(
                    f"window[{index}] start_s/stop_s must be finite",
                    code="invalid_window",
                )
        else:
            raise EngineeringLabError(
                "window entries must be WindowSpec or mapping",
                code="invalid_window",
            )
        if b_rel <= a_rel:
            entries.append(
                (
                    "invalid",
                    {
                        "name": name,
                        "start_s": offset + a_rel,
                        "stop_s": offset + b_rel,
                        "reason": "window_invalid",
                    },
                )
            )
            continue
        overlaps_slot = a_rel < period and b_rel > 0.0
        out_of_slot = a_rel < 0.0 or b_rel > period + 1e-18
        if overlaps_slot and out_of_slot:
            entries.append(
                (
                    "invalid",
                    {
                        "name": name,
                        "start_s": offset + a_rel,
                        "stop_s": offset + b_rel,
                        "reason": "window_out_of_slot",
                    },
                )
            )
            continue
        try:
            spec = WindowSpec(
                start_s=offset + a_rel,
                stop_s=offset + b_rel,
                name=name,
                integration=integration,
            )
        except TdmError as exc:
            entries.append(
                (
                    "invalid",
                    {
                        "name": name,
                        "start_s": offset + a_rel,
                        "stop_s": offset + b_rel,
                        "reason": getattr(exc, "code", None) or "window_invalid",
                    },
                )
            )
            continue
        entries.append(("valid", spec))
    if not entries:
        return []
    valid_positions = [i for i, (kind, _) in enumerate(entries) if kind == "valid"]
    valid_specs = [entries[i][1] for i in valid_positions]
    rows_by_position: dict[int, dict[str, Any]] = {}
    if valid_specs:
        try:
            wb = extract_windows(
                sample_block, valid_specs, calibration, use_quantized=use_quantized
            )
        except TdmError as exc:
            reason = getattr(exc, "code", None) or "window_invalid"
            for pos, spec in zip(valid_positions, valid_specs, strict=True):
                rows_by_position[pos] = _build_window_result(
                    channel,
                    spec.name,
                    spec.start_s,
                    spec.stop_s,
                    None,
                    False,
                    reason,
                    "normalized_quadrature",
                    use_quantized,
                    not use_quantized,
                    False,
                    [],
                    calibration=calibration_map,
                )
        else:
            for idx, position in enumerate(valid_positions):
                rows_by_position[position] = _build_window_result(
                    channel,
                    wb.names[idx],
                    wb.intervals[idx][0],
                    wb.intervals[idx][1],
                    float(wb.values[idx]) if wb.valid[idx] else None,
                    bool(wb.valid[idx]),
                    wb.reasons[idx] if idx < len(wb.reasons) else "",
                    "normalized_quadrature",
                    bool(wb.quantized),
                    bool(wb.exact_analog),
                    bool(wb.triggers_control[idx]),
                    wb.weights[idx].tolist() if idx < len(wb.weights) else [],
                    calibration=calibration_map,
                )
    rows: list[dict[str, Any]] = []
    for position, (kind, payload) in enumerate(entries):
        if kind == "valid":
            rows.append(rows_by_position[position])
            continue
        rows.append(
            _build_window_result(
                channel,
                str(payload["name"]),
                float(payload["start_s"]),
                float(payload["stop_s"]),
                None,
                False,
                str(payload["reason"]),
                "normalized_quadrature",
                use_quantized,
                not use_quantized,
                False,
                [],
                calibration=calibration_map,
            )
        )
    return rows


def _public_record_payload(
    run: PreparedEngineeringRun,
    channel: EngineeringChannel,
    rec: Mapping[str, Any],
    block: Mapping[str, Any],
    progress: ChannelProgress,
) -> dict[str, Any]:
    x_norm = float(rec["value"])
    unit_value = channel.scale * x_norm + channel.offset
    valid = channel.decision.calibration_status == "valid"
    reason = None if valid else "calibration_review_required"
    if bool(rec.get("saturated", False)):
        valid = False
        reason = reason or "adc_saturated"
    return {
        "instance": channel.receiver_id,
        "port": "eng",
        "slot": int(rec["slot"]),
        "op": "engineering",
        "record_id": rec["id"],
        "sample_source": rec.get("sample_source", "external"),
        "value": float(unit_value),
        "normalized_value": x_norm,
        "unit": channel.unit,
        "dimension": {
            "normalized_quadrature": "quadrature",
            "photocurrent": "current",
            "voltage": "voltage",
        }[channel.unit],
        "axis": "x_phi",
        "quadrature_phi": float(channel.run_plan.quadrature_phi),
        "measured_s": float(rec["measured_s"]),
        "available_s": float(rec["available_s"]),
        "delivered_s": float(rec["delivered_s"]) if rec.get("delivered_s") is not None else None,
        "window": [float(rec["window"][0]), float(rec["window"][1])]
        if isinstance(rec.get("window"), (list, tuple))
        else [float(rec["measured_s"]) - channel.run_plan.slot_period_s, float(rec["measured_s"])],
        "valid": bool(valid),
        "reason": reason,
        "quantized": bool(rec.get("quantized", channel.quantized)),
        "saturated": bool(rec.get("saturated", block.get("saturated_any", False))),
        "model": channel.decision.actual_model,
        "calibration_status": channel.decision.calibration_status,
        "calibration_version": str(channel.calibration.get("version", "v0")),
        "receiver_fingerprint": channel.decision.dependency_fingerprint,
        "config_fingerprint": run.engineering_fingerprint,
        "config_version": str(run.prepared.settings.get("schema_version", "engineering_v1")),
        "hidden": False,
    }


def _committed_waveform_block(
    block: Mapping[str, Any],
    run: PreparedEngineeringRun,
    rec: Mapping[str, Any],
    slot: int,
) -> dict[str, Any]:
    return {
        **copy.deepcopy(dict(block)),
        "slot": int(slot),
        "delivered_s": (
            float(rec["delivered_s"])
            if rec.get("delivered_s") is not None
            else float(rec["available_s"])
        ),
        "record_id": rec["id"],
        "config_fingerprint": run.engineering_fingerprint,
    }
