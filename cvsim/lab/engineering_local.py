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
from typing import Any

import numpy as np

from cvsim.lab.engineering_run import (
    EngineeringChannel,
    EngineeringLabError,
    LabEngineeringState,
    PreparedEngineeringRun,
    advance_lab_engineering,
    build_response_model,
    initialize_lab_engineering_state,
    serialize_lab_state,
)
from cvsim.tdm.digitizer import AdcSpec
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    EngineeringRunState,
    advance_engineering,
    initialize_engineering_state,
)
from cvsim.tdm.errors import TdmError
from cvsim.tdm.response import ResponseError, ResponsePlan, ResponseState, initialize_response
from cvsim.tdm.timebase import SampleClock, sample_times

LOCAL_REFINEMENT_VERSION = "local_refinement_v1"
_ALLOWED_OVERRIDE_KEYS = {
    "clock",
    "response_plan",
    "response_model",
    "adc",
    "quantized",
    "points_per_slot",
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
        if clock is not base.clock and _grid_changed(
            base.clock, clock, start_slot, stop_slot, period
        ):
            grid_changed = True
        if "clock" in raw or "response_plan" in raw:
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
