"""P8B B2: public window delivery events and controller-readable values.

A :class:`DeliveredWindow` is the only object a controller may consume.  It
carries an unmistakable source identity (experiment/settings/round/channel/
slot/window/sample ids/unit/calibration), never exposes hidden samples or
quantization internals, and distinguishes eligibility (``triggers_control``)
from an already-issued command.  Digital windows are rebuilt from the real
ADC codes; analog windows use the calibrated sample values.  All functions
here are pure and side-effect free.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

import numpy as np

from cvsim.tdm.digitizer import (
    Calibration,
    SampleBlock,
    WindowSpec,
    extract_windows,
)
from cvsim.tdm.errors import TdmError

DELIVERED_WINDOW_VERSION = "delivered_window_v1"
# Whole-slot control targets beyond this bound are rejected fast instead of
# letting an extreme delay produce an unbounded slot index.
MAX_TARGET_SLOT = 1_000_000


class WindowControlError(TdmError):
    """Invalid window-event construction input."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "window_control_invalid",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class DeliveredWindow:
    """One whole-slot measured window packet delivered to controllers."""

    event_id: str
    source: Mapping[str, Any]
    setting: str
    round: int
    channel: str
    slot: int
    window_name: str
    value: float | None
    unit: str
    calibration_version: str
    valid: bool
    reason: str
    sample_ids: tuple[int, ...]
    weights: tuple[float, ...]
    measured_s: float
    available_s: float
    triggers_control: bool
    binding_id: str | None = None
    binding_ids: tuple[str, ...] = ()
    window_source_device: str | None = None
    quantized: bool = False
    code_reconstructed: bool = False
    adc_latency_s: float = 0.0
    chain_delay_s: float = 0.0
    version: str = DELIVERED_WINDOW_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "event_id": self.event_id,
            "source": copy.deepcopy(dict(self.source)),
            "setting": self.setting,
            "round": int(self.round),
            "channel": self.channel,
            "slot": int(self.slot),
            "window_name": self.window_name,
            "value": None if self.value is None else float(self.value),
            "unit": self.unit,
            "calibration_version": self.calibration_version,
            "valid": bool(self.valid),
            "reason": self.reason or None,
            "sample_ids": [int(i) for i in self.sample_ids],
            "weights": [float(w) for w in self.weights],
            "measured_s": float(self.measured_s),
            "available_s": float(self.available_s),
            "triggers_control": bool(self.triggers_control),
            "binding_id": self.binding_id,
            "binding_ids": [str(b) for b in self.binding_ids],
            "window_source_device": self.window_source_device,
            "quantized": bool(self.quantized),
            "code_reconstructed": bool(self.code_reconstructed),
            "adc_latency_s": float(self.adc_latency_s),
            "chain_delay_s": float(self.chain_delay_s),
            "hidden": False,
        }


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise WindowControlError(f"{name} 必须是实数", code="invalid_type")
    number = float(value)
    if not math.isfinite(number):
        raise WindowControlError(f"{name} 必须是有限值", code="invalid_value")
    return number


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _channel_period_s(channel: Any) -> float:
    plan = _get(channel, "run_plan")
    period = _get(plan, "slot_period_s") if plan is not None else None
    if period is None:
        period = _get(channel, "slot_period_s", _get(channel, "period_s"))
    if period is None:
        raise WindowControlError("channel 缺少 slot_period_s", code="missing_period")
    period = _finite(period, "slot_period_s")
    if period <= 0.0:
        raise WindowControlError("slot_period_s 必须为正", code="invalid_period")
    return period


def _channel_id(channel: Any) -> str:
    cid = _get(channel, "receiver_id", _get(channel, "channel", _get(channel, "id")))
    if not isinstance(cid, str) or not cid:
        raise WindowControlError("channel 缺少 receiver_id", code="missing_channel")
    return cid


def _channel_adc(channel: Any) -> Mapping[str, Any] | None:
    adc = _get(channel, "adc")
    return adc if isinstance(adc, Mapping) else None


def _channel_quantized(channel: Any) -> bool:
    value = _get(channel, "quantized")
    if value is not None:
        return bool(value)
    return _channel_adc(channel) is not None


def _channel_calibration(channel: Any) -> Calibration:
    raw = _get(channel, "calibration")
    if not isinstance(raw, Mapping):
        raise WindowControlError("channel 缺少 calibration", code="missing_calibration")
    allowed = {
        "lo_on",
        "measured_vacuum_variance",
        "dark_noise_var",
        "subtract_dark",
        "normalization_constant",
        "reference_plane",
        "version",
        "valid",
        "invalid_reason",
        "weights_id",
        "min_samples",
        "invalid_action",
        "source",
    }
    data = {k: v for k, v in raw.items() if k in allowed}
    try:
        return Calibration(**data)
    except Exception as exc:
        raise WindowControlError(f"calibration 非法：{exc}", code="invalid_calibration") from exc


def _channel_delays(channel: Any) -> tuple[float, float]:
    """Return ``(chain_delay_s, adc_latency_s)`` each counted exactly once."""
    adc = _channel_adc(channel)
    adc_latency = 0.0
    if adc is not None:
        adc_latency = _finite(adc.get("delivery_latency_s", 0.0), "adc.delivery_latency_s")
    # Prefer explicit chain-only fields when a mapping channel supplies them.
    chain_explicit = _get(channel, "chain_delivery_latency_s", _get(channel, "chain_delay_s"))
    if chain_explicit is not None:
        chain = _finite(chain_explicit, "chain_delay_s")
    else:
        total = _get(channel, "total_delivery_latency_s")
        if total is None:
            plan = _get(channel, "run_plan")
            total = _get(plan, "delivery_latency_s") if plan is not None else None
        if total is not None:
            total_val = _finite(total, "delivery_latency_s")
            # engineering_run stores receiver-chain + ADC latency in the total.
            chain = max(0.0, total_val - adc_latency)
        else:
            chain = _finite(_get(channel, "delivery_latency_s", 0.0), "delivery_latency_s")
    if chain < 0.0 or adc_latency < 0.0:
        raise WindowControlError("延迟不能为负", code="negative_delay")
    return chain, adc_latency


def _window_definition(window: Any) -> tuple[str, float, float, str]:
    if isinstance(window, WindowSpec):
        return window.name or "w", float(window.start_s), float(window.stop_s), window.integration
    if not isinstance(window, Mapping):
        raise WindowControlError("window 必须是 WindowSpec 或对象", code="invalid_window")
    name = str(window.get("name", "w"))
    start = _finite(window.get("start_s"), "window.start_s")
    stop = _finite(window.get("stop_s"), "window.stop_s")
    if stop <= start:
        raise WindowControlError("window 必须满足 stop_s > start_s", code="invalid_window")
    integration = str(window.get("integration", "rectangular"))
    return name, start, stop, integration


def _samples_from_block(
    block: Any,
    channel: Any,
    *,
    slot: int,
    period_s: float,
) -> tuple[SampleBlock | None, int | None, str]:
    """Return ``(SampleBlock, fallback slot, invalid_reason)``.

    Stored waveform blocks carry actual sample timestamps.  Any timestamp that
    already includes ADC latency (``delivery_times_s``) is never added again.
    """
    adc = _channel_adc(channel)
    quantized = _channel_quantized(channel)
    if isinstance(block, SampleBlock):
        return block, slot, ""
    if not isinstance(block, Mapping):
        raise WindowControlError("block 必须是 SampleBlock 或波形块对象", code="invalid_block")
    if "samples" in block and isinstance(block.get("samples"), Mapping):
        s = block["samples"]
        block_slot = block.get("slot")
        if isinstance(block_slot, int) and not isinstance(block_slot, bool):
            slot = block_slot
    elif "times_s" in block:
        s = block
    else:
        raise WindowControlError("波形块缺少 samples 或 times_s", code="invalid_block")
    raw_times = s.get("times_s")
    if isinstance(raw_times, (str, bytes)) or raw_times is None:
        raise WindowControlError("波形块缺少 times_s", code="invalid_block")
    times = np.asarray([_finite(v, "times_s") for v in raw_times], dtype=float)
    n = int(times.shape[0])
    raw_indices = s.get("sample_indices", s.get("indices"))
    indices: np.ndarray
    if raw_indices is None:
        indices = np.arange(n, dtype=np.int64)
    else:
        indices = np.asarray([int(v) for v in raw_indices], dtype=np.int64)
        if indices.shape[0] != n:
            raise WindowControlError("sample_indices 长度不匹配", code="invalid_block")
    raw_missing = s.get("missing")
    missing = (
        np.asarray([bool(v) for v in raw_missing], dtype=bool)
        if raw_missing is not None
        else np.zeros(n, dtype=bool)
    )
    if missing.shape[0] != n:
        raise WindowControlError("missing 长度不匹配", code="invalid_block")
    raw_sat = s.get("saturated")
    saturated = (
        np.asarray([bool(v) for v in raw_sat], dtype=bool)
        if raw_sat is not None
        else np.zeros(n, dtype=bool)
    )
    if saturated.shape[0] != n:
        raise WindowControlError("saturated 长度不匹配", code="invalid_block")
    if quantized and adc is not None:
        raw_codes = s.get("codes")
        if raw_codes is None or any(c is None for c in raw_codes):
            # A digital window must be rebuilt from real codes; never fall back
            # to the hidden analog voltage or zero.
            return None, slot, "missing_codes"
        codes = np.asarray([-1 if c is None else int(c) for c in raw_codes], dtype=np.int64)
        recon_raw = s.get("reconstructed_v", s.get("analog", s.get("values")))
        recon: np.ndarray
        if recon_raw is None:
            recon = np.full(n, np.nan, dtype=float)
        else:
            recon = np.asarray([np.nan if v is None else float(v) for v in recon_raw], dtype=float)
        block_obj = SampleBlock(
            indices=indices,
            nominal_times=times.copy(),
            actual_times=times,
            analog_v=recon.copy(),
            observation_v=recon.copy(),
            codes=codes,
            missing=missing,
            saturated=saturated,
            low=float(adc["vmin"]),
            high=float(adc["vmax"]),
            bits=int(adc["bits"]),
            encoding=str(adc.get("encoding", "synthetic_equal_width")),
            delivery_times_s=times
            + _finite(adc.get("delivery_latency_s", 0.0), "adc.delivery_latency_s"),
            clock_name=str(s.get("clock_name", "clock")),
            clock_version=str(s.get("clock_version", "clock_v1")),
            jitter_source=str(s.get("jitter_source", "none")),
            unit=str(_get(channel, "unit", "V")),
        )
        return block_obj, slot, ""
    raw_vals = s.get("reconstructed_v", s.get("analog", s.get("values")))
    if raw_vals is None:
        return None, slot, "missing_samples"
    values = np.asarray([np.nan if v is None else float(v) for v in raw_vals], dtype=float)
    if values.shape[0] != n:
        raise WindowControlError("波形数值长度不匹配", code="invalid_block")
    block_obj = SampleBlock(
        indices=indices,
        nominal_times=times.copy(),
        actual_times=times,
        analog_v=values.copy(),
        observation_v=values.copy(),
        codes=np.full(n, -1, dtype=np.int64),
        missing=missing,
        saturated=saturated,
        low=0.0,
        high=0.0,
        bits=0,
        encoding="synthetic_analog",
        delivery_times_s=times.copy(),
        clock_name=str(s.get("clock_name", "clock")),
        clock_version=str(s.get("clock_version", "clock_v1")),
        jitter_source=str(s.get("jitter_source", "none")),
        unit=str(_get(channel, "unit", "raw")),
    )
    return block_obj, slot, ""


def _source_identity(source: Mapping[str, Any]) -> dict[str, Any]:
    nested = source.get("source")
    if isinstance(nested, Mapping):
        return copy.deepcopy(dict(nested))
    keys = (
        "experiment_id",
        "branch",
        "commit_id",
        "session_identity",
        "engineering_identity",
        "settings_fingerprint",
        "config_fingerprint",
        "machine_id",
        "machine_version",
    )
    return {key: copy.deepcopy(source[key]) for key in keys if key in source}


def make_window_event(
    channel: Any,
    block: Any,
    window: Any,
    source: Mapping[str, Any] | None,
    *,
    subslot_mode: bool = False,
) -> DeliveredWindow:
    """Build one public whole-slot window delivery event.

    Args:
        channel: :class:`EngineeringChannel` (or mapping with the same fields).
        block: :class:`SampleBlock` or stored waveform block mapping.
        window: :class:`WindowSpec` or slot-relative window mapping.
        source: provenance mapping with optional ``source`` identity, ``setting``,
            ``round``, ``slot`` and explicit ``binding_id`` for control
            eligibility.

    Returns:
        An immutable :class:`DeliveredWindow`.  Invalid windows keep their
        reason and ``value=None``; they never trigger control.
    """
    src = dict(source or {})
    source_identity = _source_identity(src)
    setting = str(src.get("setting", ""))
    round_index = int(src.get("round", 0))
    if isinstance(round_index, bool):
        raise WindowControlError("round 不能是布尔值", code="invalid_type")
    binding_id_raw = src.get("binding_id", src.get("control_binding"))
    binding_id = str(binding_id_raw) if isinstance(binding_id_raw, str) and binding_id_raw else None
    raw_binding_ids = src.get("binding_ids")
    binding_ids: tuple[str, ...] = ()
    if isinstance(raw_binding_ids, (list, tuple)):
        binding_ids = tuple(
            str(item)
            for item in raw_binding_ids
            if isinstance(item, str) and item
        )
    if not binding_ids and binding_id is not None:
        binding_ids = (binding_id,)
    if binding_id is None and len(binding_ids) == 1:
        binding_id = binding_ids[0]
    raw_source_device = src.get("window_source_device")
    window_source_device = (
        str(raw_source_device)
        if isinstance(raw_source_device, str) and raw_source_device
        else None
    )
    receiver_id = _channel_id(channel)
    period_s = _channel_period_s(channel)
    slot_raw = src.get("slot")
    if slot_raw is not None:
        if isinstance(slot_raw, bool) or not isinstance(slot_raw, int) or slot_raw < 0:
            raise WindowControlError("slot 必须是非负整数", code="invalid_slot")
        slot = int(slot_raw)
    elif (
        isinstance(block, Mapping)
        and isinstance(block.get("slot"), int)
        and not isinstance(block.get("slot"), bool)
    ):
        slot = int(block["slot"])
    else:
        raise WindowControlError("source 或 block 缺少测量槽 slot", code="missing_slot")
    window_name, start_raw, stop_raw, integration = _window_definition(window)
    # Slot-relative templates in [0, period] are offset to absolute time.
    if stop_raw <= period_s + 1e-18:
        start_s = slot * period_s + start_raw
        stop_s = slot * period_s + stop_raw
    else:
        start_s, stop_s = start_raw, stop_raw
    if start_s < 0.0 or stop_s <= start_s:
        raise WindowControlError("窗口物理时间非法", code="invalid_window")

    calibration = _channel_calibration(channel)
    cal_version = str(
        _get(channel, "calibration_version", calibration.version) or calibration.version or "v0"
    )
    unit = str(_get(channel, "unit", "raw"))
    chain_delay_s, adc_latency = _channel_delays(channel)
    quantized = _channel_quantized(channel)
    decision = _get(channel, "decision")
    calibration_status = (
        str(_get(decision, "calibration_status", "valid"))
        if decision is not None
        else str(_get(channel, "calibration_status", "valid"))
    )
    slot_end_s = (slot + 1) * period_s

    samples, resolved_slot, invalid_reason = _samples_from_block(
        block, channel, slot=slot, period_s=period_s
    )
    if resolved_slot is not None:
        slot = resolved_slot
    sample_ids: tuple[int, ...] = ()
    weights: tuple[float, ...] = ()
    value: float | None = None
    valid = False
    reason = invalid_reason
    measured_s = stop_s if subslot_mode else slot_end_s
    if samples is not None and invalid_reason == "":
        spec = WindowSpec(start_s=start_s, stop_s=stop_s, name=window_name, integration=integration)
        use_quantized = bool(quantized and _channel_adc(channel) is not None)
        if not quantized and _channel_adc(channel) is not None:
            use_quantized = False
        wb = extract_windows(samples, [spec], calibration, use_quantized=use_quantized)
        dep = wb.dependent_ids[0] if wb.dependent_ids else ()
        sample_ids = tuple(int(i) for i in dep)
        if sample_ids:
            position = {int(idx): pos for pos, idx in enumerate(samples.indices)}
            row = wb.weights[0] if wb.weights.ndim == 2 and wb.weights.shape[0] > 0 else np.zeros(0)
            weights = tuple(
                float(row[position[i]]) if i in position and position[i] < row.shape[0] else 0.0
                for i in sample_ids
            )
            dependent_times = [
                float(samples.actual_times[position[i]]) for i in sample_ids if i in position
            ]
            if dependent_times:
                seal_floor = stop_s if subslot_mode else slot_end_s
                measured_s = max(seal_floor, max(dependent_times))
        valid = bool(wb.valid[0])
        reason = "" if valid else (wb.reasons[0] if wb.reasons else "window_invalid")
        if valid and calibration_status != "valid":
            valid = False
            reason = "calibration_review_required"
        if valid:
            value = float(wb.values[0])
            if not math.isfinite(value):
                valid = False
                value = None
                reason = "invalid_samples"
    if not reason and not valid:
        reason = "window_invalid"
    available_s = measured_s + float(chain_delay_s) + float(adc_latency)
    triggers_control = bool(valid and len(binding_ids) > 0)
    identity_payload = {
        "source": source_identity,
        "setting": setting,
        "round": round_index,
        "channel": receiver_id,
        "slot": slot,
        "window_name": window_name,
        "calibration_version": cal_version,
        "sample_ids": list(sample_ids),
    }
    if window_source_device is not None:
        identity_payload["window_source_device"] = window_source_device
    event_id = hashlib.sha256(_canonical(identity_payload).encode("utf-8")).hexdigest()
    return DeliveredWindow(
        event_id=event_id,
        source=source_identity,
        setting=setting,
        round=round_index,
        channel=receiver_id,
        slot=slot,
        window_name=window_name,
        value=value,
        unit=unit,
        calibration_version=cal_version,
        valid=bool(valid),
        reason=reason,
        sample_ids=sample_ids,
        weights=weights,
        measured_s=float(measured_s),
        available_s=float(available_s),
        triggers_control=triggers_control,
        binding_id=binding_id,
        binding_ids=binding_ids,
        window_source_device=window_source_device,
        quantized=bool(quantized),
        code_reconstructed=bool(quantized and _channel_adc(channel) is not None),
        adc_latency_s=float(adc_latency),
        chain_delay_s=float(chain_delay_s),
    )


def dedupe_window_events(
    events: Sequence[DeliveredWindow | Mapping[str, Any]],
) -> list[DeliveredWindow | Mapping[str, Any]]:
    """Drop retries by stable event identity; keep distinct sources separate."""
    seen: set[str] = set()
    out: list[DeliveredWindow | Mapping[str, Any]] = []
    for event in events:
        eid = event.event_id if isinstance(event, DeliveredWindow) else str(event.get("event_id"))
        if eid in seen:
            continue
        seen.add(eid)
        out.append(event)
    return out


def _event_available_s(ev: DeliveredWindow | Mapping[str, Any]) -> float:
    if isinstance(ev, DeliveredWindow):
        return float(ev.available_s)
    return float(ev.get("available_s", float("inf")))


def due_window_events(
    events: Sequence[DeliveredWindow | Mapping[str, Any]], at_s: float
) -> list[DeliveredWindow | Mapping[str, Any]]:
    """Return events delivered by physical time ``at_s`` in stable order."""
    threshold = float(at_s) + 1e-18
    due = [ev for ev in events if _event_available_s(ev) <= threshold]
    due.sort(
        key=lambda ev: (
            _event_available_s(ev),
            int(ev.slot if isinstance(ev, DeliveredWindow) else ev.get("slot", 0)),
            str(ev.event_id if isinstance(ev, DeliveredWindow) else ev.get("event_id")),
        )
    )
    return due


def window_control_value(
    event: DeliveredWindow | Mapping[str, Any],
    gain: float,
    offset: float,
) -> float | None:
    """Controller input ``gain * window + offset``; invalid/unbound => None."""
    if isinstance(event, DeliveredWindow):
        valid = event.valid
        bound = event.triggers_control
        value = event.value
    else:
        valid = bool(event.get("valid", False))
        bound = bool(event.get("triggers_control", False))
        value = event.get("value")
    if not (valid and bound) or value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return float(gain) * number + float(offset)


# ---------------------------------------------------------------------------
# D1: whole-slot window scheduler
# ---------------------------------------------------------------------------

SCHEDULED_CONTROL_VERSION = "scheduled_window_control_v1"
WINDOW_CONTROL_POLICY_VERSION = "window_control_policy_v1"


@dataclass(frozen=True)
class ScheduledControl:
    """One whole-slot phase increment produced by a delivered public window."""

    control_id: str
    binding_id: str
    source_event_id: str
    source_channel: str
    source_slot: int
    window_name: str
    source_value: float
    gain: float
    offset: float
    value: float
    policy_version: str
    computed_s: float
    available_s: float
    delivered_s: float
    earliest_effective_s: float
    compute_delay_s: float
    driver_delay_s: float
    control_delay_s: float
    target_instance: str
    target_param: str
    target_slot: int
    hold: str = "slot_hold"
    unit: str = "rad"
    status: str = "scheduled"
    superseded_by: str | None = None
    issuance_slot: int | None = None
    version: str = SCHEDULED_CONTROL_VERSION

    @property
    def record_id(self) -> str:
        return self.control_id

    @property
    def id(self) -> str:
        return self.control_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "control_id": self.control_id,
            "record_id": self.control_id,
            "id": self.control_id,
            "binding_id": self.binding_id,
            "source_event_id": self.source_event_id,
            "source_channel": self.source_channel,
            "source_slot": int(self.source_slot),
            "window_name": self.window_name,
            "source_value": float(self.source_value),
            "gain": float(self.gain),
            "offset": float(self.offset),
            "value": float(self.value),
            "policy_version": self.policy_version,
            "computed_s": float(self.computed_s),
            "available_s": float(self.available_s),
            "delivered_s": float(self.delivered_s),
            "earliest_effective_s": float(self.earliest_effective_s),
            "compute_delay_s": float(self.compute_delay_s),
            "driver_delay_s": float(self.driver_delay_s),
            "control_delay_s": float(self.control_delay_s),
            "target_instance": self.target_instance,
            "target_param": self.target_param,
            "target_slot": int(self.target_slot),
            "hold": self.hold,
            "unit": self.unit,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "issuance_slot": self.issuance_slot,
        }


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if hasattr(value, "__dict__"):
        return cast(Mapping[str, Any], vars(value))
    raise WindowControlError("需要映射或数据对象", code="invalid_type")


def _resolve_period(binding: Mapping[str, Any], policy: Mapping[str, Any]) -> float:
    period = policy.get("period_s", policy.get("slot_period_s"))
    if period is None:
        period = binding.get("period_s", binding.get("slot_period_s"))
    if period is None:
        time_base = binding.get("time_base")
        if isinstance(time_base, Mapping):
            period = time_base.get("slot_period_s")
    if period is None:
        raise WindowControlError("缺少 slot_period_s", code="missing_period")
    period_val = _finite(period, "slot_period_s")
    if period_val <= 0.0:
        raise WindowControlError("slot_period_s 必须为正", code="invalid_period")
    return period_val


def _bounded_target_slot(
    source_slot: int,
    earliest_s: float,
    period_s: float,
    *,
    eps: float = 1e-18,
) -> int:
    """First whole slot after source_slot reaching earliest_s - eps.

    Uses O(1) arithmetic and the same tolerance predicate as the historical
    incremental loop, then rejects targets beyond ``MAX_TARGET_SLOT`` instead
    of materializing an unbounded slot index.
    """

    base = int(source_slot) + 1
    threshold = earliest_s - eps
    ratio = threshold / period_s
    if not math.isfinite(ratio):
        raise WindowControlError(
            "控制目标槽超出允许上限",
            code="target_slot_too_large",
            details={
                "source_slot": int(source_slot),
                "max_target_slot": MAX_TARGET_SLOT,
                "earliest_effective_s": float(earliest_s),
                "period_s": float(period_s),
            },
        )
    candidate = max(base, int(math.ceil(ratio)))
    if candidate > MAX_TARGET_SLOT + 2:
        raise WindowControlError(
            f"控制目标槽 {candidate} 超过允许上限 {MAX_TARGET_SLOT}",
            code="target_slot_too_large",
            details={
                "target_slot": int(candidate),
                "source_slot": int(source_slot),
                "max_target_slot": MAX_TARGET_SLOT,
                "earliest_effective_s": float(earliest_s),
                "period_s": float(period_s),
            },
        )
    while candidate > base and (candidate - 1) * period_s >= threshold:
        candidate -= 1
    while candidate * period_s < threshold:
        candidate += 1
    if candidate > MAX_TARGET_SLOT:
        raise WindowControlError(
            f"控制目标槽 {candidate} 超过允许上限 {MAX_TARGET_SLOT}",
            code="target_slot_too_large",
            details={
                "target_slot": int(candidate),
                "source_slot": int(source_slot),
                "max_target_slot": MAX_TARGET_SLOT,
                "earliest_effective_s": float(earliest_s),
                "period_s": float(period_s),
            },
        )
    return candidate


def schedule_window_control(
    binding: Any,
    delivered: Any,
    policy: Any | None = None,
    *,
    issuance_slot: int | None = None,
) -> ScheduledControl | None:
    """Convert one delivered public window into a whole-slot phase increment.

    Only valid, public, explicitly bound :class:`DeliveredWindow` events can
    schedule a control.  Invalid or unbound windows return ``None`` and are
    never interpreted as zero.  The policy is ``gain * window + offset`` in
    radians, applied as an increment to ``phase.theta`` at the first whole-slot
    boundary that is both later than the source slot and not earlier than
    ``available_s + control/driver delay``.
    """

    bind = _as_mapping(binding)
    pol = _as_mapping(policy) if policy is not None else {}

    # --- Public delivered window checks ---------------------------------
    raw = delivered
    if isinstance(raw, Mapping) and bool(raw.get("hidden", False)):
        raise WindowControlError(
            "隐藏仿真样本不能作为公开窗口输入触发控制",
            code="hidden_not_allowed",
        )
    valid = bool(_get(raw, "valid", False))
    bound = bool(_get(raw, "triggers_control", False))
    raw_value = _get(raw, "value")
    if not (valid and bound) or raw_value is None:
        return None
    source_value = _finite(raw_value, "delivered.value")
    source_slot_raw = _get(raw, "slot")
    if (
        isinstance(source_slot_raw, bool)
        or not isinstance(source_slot_raw, (int, np.integer))
        or int(source_slot_raw) < 0
    ):
        raise WindowControlError("delivered.slot 必须是非负整数", code="invalid_slot")
    source_slot = int(source_slot_raw)
    channel = str(_get(raw, "channel", ""))
    window_name = str(_get(raw, "window_name", ""))
    delivered_binding = _get(raw, "binding_id")
    delivered_binding_str = (
        str(delivered_binding)
        if isinstance(delivered_binding, str) and delivered_binding
        else None
    )
    available_s = _finite(_get(raw, "available_s"), "delivered.available_s")
    if available_s < 0.0:
        raise WindowControlError("available_s 不能为负", code="invalid_value")
    delivered_raw = _get(raw, "delivered_s")
    delivered_s = (
        _finite(delivered_raw, "delivered.delivered_s")
        if delivered_raw is not None
        else available_s
    )
    event_id = str(_get(raw, "event_id", ""))

    binding_id_raw = bind.get("binding_id", bind.get("id"))
    if not isinstance(binding_id_raw, str) or not binding_id_raw:
        raise WindowControlError("绑定缺少 binding_id", code="invalid_binding")
    binding_id = binding_id_raw
    if delivered_binding_str is not None and delivered_binding_str != binding_id:
        raise WindowControlError(
            f"窗口绑定 {delivered_binding_str!r} 与目标绑定 {binding_id!r} 不一致",
            code="binding_mismatch",
            details={"delivered_binding_id": delivered_binding_str, "binding_id": binding_id},
        )
    bind_channel = bind.get("channel")
    if bind_channel is not None and str(bind_channel) != channel:
        raise WindowControlError(
            f"窗口通道 {channel!r} 与绑定通道 {bind_channel!r} 不一致",
            code="binding_mismatch",
            details={"channel": channel, "binding_channel": bind_channel},
        )
    bind_window = bind.get("window_name")
    if bind_window is not None and str(bind_window) != window_name:
        raise WindowControlError(
            f"窗口 {window_name!r} 与绑定窗口 {bind_window!r} 不一致",
            code="binding_mismatch",
            details={"window_name": window_name, "binding_window": bind_window},
        )

    # --- Target, units, timing policy -----------------------------------
    target_instance = pol.get(
        "target_instance", bind.get("target_instance", bind.get("physical_leaf"))
    )
    target_param = pol.get("target_param", bind.get("target_param", bind.get("param", "theta")))
    if not isinstance(target_instance, str) or not target_instance:
        raise WindowControlError("绑定缺少 target_instance", code="invalid_binding")
    if not isinstance(target_param, str) or not target_param:
        raise WindowControlError("绑定缺少 target_param", code="invalid_binding")
    target_kind = pol.get(
        "target_kind",
        bind.get("target_kind", bind.get("physical_kind")),
    )
    if target_kind is not None and target_kind != "phase":
        raise WindowControlError(
            f"首版窗口控制只支持 phase.theta，收到 {target_kind!r}",
            code="unsupported_control_target",
        )
    if target_param != "theta":
        raise WindowControlError(
            f"首版窗口控制只支持 phase.theta，收到 {target_param!r}",
            code="unsupported_control_target",
        )
    unit = str(pol.get("unit", bind.get("unit", "rad")))
    if unit != "rad":
        raise WindowControlError(
            f"相位控制单位必须是 rad，收到 {unit!r}", code="incompatible_units"
        )

    period_s = _resolve_period(bind, pol)
    hold = str(pol.get("hold", bind.get("hold", "slot_hold")))
    sub_slot_raw = pol.get("sub_slot", bind.get("sub_slot", False))
    if hold not in {"slot_hold", "event_hold"}:
        raise WindowControlError(
            f"不支持的保持规则 {hold!r}；支持 slot_hold 与显式 event_hold",
            code="unsupported_subslot_control",
        )
    if hold == "slot_hold":
        if bool(sub_slot_raw):
            raise WindowControlError(
                "请求槽内精确生效，但当前整槽保持调度无法表达槽内细分",
                code="unsupported_subslot_control",
            )
        offset_raw = pol.get(
            "effective_offset_s",
            bind.get("effective_offset_s", 0.0),
        )
        offset_s = _finite(offset_raw, "effective_offset_s")
        if offset_s != 0.0 and abs(offset_s) % period_s > 1e-18 * max(1.0, abs(offset_s)):
            raise WindowControlError(
                f"槽内生效偏移 {offset_s} s 无法映射到整槽边界",
                code="unsupported_subslot_control",
            )
    else:
        offset_raw = pol.get(
            "effective_offset_s",
            bind.get("effective_offset_s", 0.0),
        )
        offset_s = _finite(offset_raw, "effective_offset_s")
        if offset_s < 0.0:
            raise WindowControlError("effective_offset_s 不能为负", code="negative_delay")

    compute_raw = pol.get(
        "computation_delay_s",
        pol.get(
            "compute_delay_s",
            bind.get("computation_delay_s", bind.get("compute_delay_s", 0.0)),
        ),
    )
    driver_raw = pol.get(
        "driver_delay_s",
        pol.get("delay_s", bind.get("driver_delay_s", bind.get("delay_s", 0.0))),
    )
    compute_delay_s = _finite(compute_raw, "computation_delay_s")
    driver_delay_s = _finite(driver_raw, "driver_delay_s")
    if compute_delay_s < 0.0 or driver_delay_s < 0.0:
        raise WindowControlError("控制与驱动延迟不能为负", code="negative_delay")
    total_override = pol.get("control_delay_s", bind.get("control_delay_s"))
    if total_override is not None:
        control_delay_s = _finite(total_override, "control_delay_s")
        if control_delay_s < 0.0:
            raise WindowControlError("控制延迟不能为负", code="negative_delay")
        if (
            "control_delay_s" in pol
            and "computation_delay_s" not in pol
            and "compute_delay_s" not in pol
            and "driver_delay_s" not in pol
            and "delay_s" not in pol
        ):
            compute_delay_s = 0.0
            driver_delay_s = control_delay_s
    else:
        control_delay_s = compute_delay_s + driver_delay_s

    gain_raw = pol.get("gain", bind.get("controller_gain", bind.get("gain", 1.0)))
    offset_raw = pol.get("offset", bind.get("controller_offset", bind.get("offset", 0.0)))
    gain = _finite(gain_raw, "gain")
    offset_rad = _finite(offset_raw, "offset")
    value = gain * source_value + offset_rad
    if not math.isfinite(value):
        raise WindowControlError("控制输出不是有限值", code="invalid_value")

    earliest_effective_s = available_s + control_delay_s
    eps = 1e-18
    if hold == "event_hold":
        computed_s = available_s + compute_delay_s
        ratio = (earliest_effective_s + 1e-15 * max(1.0, abs(earliest_effective_s))) / period_s
        if not math.isfinite(ratio) or ratio < 0.0:
            raise WindowControlError(
                "控制目标槽超出允许范围",
                code="target_slot_too_large",
                details={
                    "earliest_effective_s": float(earliest_effective_s),
                    "period_s": float(period_s),
                },
            )
        target_slot = max(source_slot, int(math.floor(ratio)))
        if target_slot > MAX_TARGET_SLOT:
            raise WindowControlError(
                f"控制目标槽 {target_slot} 超过允许上限 {MAX_TARGET_SLOT}",
                code="target_slot_too_large",
                details={"target_slot": int(target_slot), "max_target_slot": MAX_TARGET_SLOT},
            )
    else:
        computed_s = float(available_s)
        target_slot = _bounded_target_slot(
            source_slot, earliest_effective_s, period_s, eps=eps
        )

    required_effective_raw = pol.get(
        "required_effective_s",
        pol.get("effective_s", bind.get("required_effective_s", bind.get("effective_s"))),
    )
    if required_effective_raw is not None:
        required_effective_s = _finite(required_effective_raw, "required_effective_s")
        ratio = required_effective_s / period_s
        if not math.isfinite(ratio):
            raise WindowControlError(
                "要求的目标槽超出允许上限",
                code="target_slot_too_large",
                details={
                    "required_effective_s": float(required_effective_s),
                    "max_target_slot": MAX_TARGET_SLOT,
                },
            )
        if abs(ratio - round(ratio)) * period_s > 1e-15 * max(1.0, abs(required_effective_s)):
            raise WindowControlError(
                f"要求的生效时刻 {required_effective_s} s 位于槽内，无法用整槽保持表达",
                code="unsupported_subslot_control",
            )
        required_slot = int(round(ratio))
        if required_slot > MAX_TARGET_SLOT:
            raise WindowControlError(
                f"要求的目标槽 {required_slot} 超过允许上限 {MAX_TARGET_SLOT}",
                code="target_slot_too_large",
                details={
                    "required_slot": required_slot,
                    "max_target_slot": MAX_TARGET_SLOT,
                },
            )
        if required_effective_s < earliest_effective_s - eps or required_slot < source_slot + 1:
            raise WindowControlError(
                f"窗口在要求的目标槽 {required_slot} 开始后才可用（最早 {earliest_effective_s} s）",
                code="control_arrives_late",
                details={
                    "required_slot": required_slot,
                    "earliest_effective_s": earliest_effective_s,
                },
            )
        if required_slot < target_slot:
            raise WindowControlError(
                f"窗口控制最早只能在槽 {target_slot} 生效，不能回填槽 {required_slot}",
                code="control_arrives_late",
                details={"required_slot": required_slot, "target_slot": target_slot},
            )
        target_slot = required_slot

    required_target_raw = pol.get(
        "required_target_slot",
        pol.get("target_slot", bind.get("required_target_slot", bind.get("target_slot"))),
    )
    if required_target_raw is not None:
        if isinstance(required_target_raw, bool) or not isinstance(
            required_target_raw, (int, np.integer)
        ):
            raise WindowControlError("target_slot 必须是整数", code="invalid_slot")
        required_target = int(required_target_raw)
        if required_target > MAX_TARGET_SLOT:
            raise WindowControlError(
                f"目标槽 {required_target} 超过允许上限 {MAX_TARGET_SLOT}",
                code="target_slot_too_large",
                details={
                    "required_target_slot": required_target,
                    "max_target_slot": MAX_TARGET_SLOT,
                },
            )
        if required_target < source_slot + 1 or required_target < target_slot:
            raise WindowControlError(
                f"窗口控制最早只能在槽 {target_slot} 生效，不能用于槽 {required_target}",
                code="control_arrives_late",
                details={"required_target_slot": required_target, "target_slot": target_slot},
            )
        target_slot = required_target

    issuance_slot_value = None if issuance_slot is None else int(issuance_slot)
    if issuance_slot_value is not None and int(target_slot) < issuance_slot_value:
        raise WindowControlError(
            f"迟到窗口事件只能在槽 {int(target_slot)} 生效，"
            f"早于发令槽 {issuance_slot_value}",
            code="control_arrives_late",
            details={
                "target_slot": int(target_slot),
                "issuance_slot": issuance_slot_value,
                "binding_id": binding_id,
            },
        )

    policy_version = str(
        pol.get(
            "policy_version",
            pol.get("version", bind.get("policy_version", WINDOW_CONTROL_POLICY_VERSION)),
        )
    )
    identity = {
        "binding_id": binding_id,
        "source_event_id": event_id,
        "source_slot": source_slot,
        "channel": channel,
        "window_name": window_name,
        "target_instance": target_instance,
        "target_param": target_param,
        "target_slot": target_slot,
        "policy_version": policy_version,
    }
    control_id = "wc_" + hashlib.sha256(_canonical(identity).encode("utf-8")).hexdigest()[:16]
    return ScheduledControl(
        control_id=control_id,
        binding_id=binding_id,
        source_event_id=event_id,
        source_channel=channel,
        source_slot=source_slot,
        window_name=window_name,
        source_value=source_value,
        gain=gain,
        offset=offset_rad,
        value=float(value),
        policy_version=policy_version,
        computed_s=float(computed_s),
        available_s=float(available_s),
        delivered_s=float(delivered_s),
        earliest_effective_s=float(earliest_effective_s),
        compute_delay_s=float(compute_delay_s),
        driver_delay_s=float(driver_delay_s),
        control_delay_s=float(control_delay_s),
        target_instance=target_instance,
        target_param=target_param,
        target_slot=int(target_slot),
        hold=hold,
        unit=unit,
        issuance_slot=issuance_slot_value,
    )


def _control_payload(control: ScheduledControl | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(control, ScheduledControl):
        return control.to_dict()
    return copy.deepcopy(dict(control))


def select_boundary_controls(
    controls: Sequence[ScheduledControl | Mapping[str, Any]],
    target_slot: int | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Pick the last same-boundary control; return it plus override records.

    Ordering is by ``(delivered_s, source_slot, stable record id)``.  The
    returned selected control is a dictionary; overridden controls carry
    ``status="overridden"`` and ``superseded_by``.
    """

    items = [_control_payload(item) for item in controls]
    if target_slot is not None:
        items = [item for item in items if int(item.get("target_slot", -1)) == int(target_slot)]
    if not items:
        return None, []

    def sort_key(item: Mapping[str, Any]) -> tuple[float, int, str, str, str, str]:
        delivered = item.get("delivered_s", item.get("available_s", 0.0))
        # Tie-break on stable source identity before generated control_id:
        # control_id hashes include branch/session fingerprints, so using it
        # first would pick different equal-valued windows across reruns.
        return (
            float(delivered),
            int(item.get("source_slot", 0)),
            str(item.get("window_source_device") or ""),
            str(item.get("window_name") or ""),
            str(item.get("binding_id") or ""),
            str(item.get("control_id", item.get("record_id", item.get("id", "")))),
        )

    items.sort(key=sort_key)
    selected = dict(items[-1])
    selected["status"] = "applied" if selected.get("status") == "scheduled" else selected.get(
        "status", "applied"
    )
    overridden: list[dict[str, Any]] = []
    for item in items[:-1]:
        record = dict(item)
        record["status"] = "overridden"
        record["superseded_by"] = str(selected.get("control_id"))
        overridden.append(record)
    return selected, overridden


def freeze_boundary_controls(
    controls: Sequence[ScheduledControl | Mapping[str, Any]],
    *,
    slot: int,
    period_s: float,
    held: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Freeze all due whole-slot controls for ``slot`` with hold semantics.

    Pending controls targeting an already-past slot are rejected instead of
    being silently dropped.  Controls for this slot are grouped per target;
    the last one under the stable ordering wins and earlier ones are retained
    as override records.  Values hold until the next valid instruction.
    """

    if isinstance(slot, bool) or not isinstance(slot, (int, np.integer)) or int(slot) < 0:
        raise WindowControlError("slot 必须是非负整数", code="invalid_slot")
    slot_i = int(slot)
    period = _finite(period_s, "period_s")
    if period <= 0.0:
        raise WindowControlError("period_s 必须为正", code="invalid_period")
    held_vals = {str(k): float(v) for k, v in dict(held or {}).items()}
    items = [_control_payload(item) for item in controls]
    late = [
        item
        for item in items
        if int(item.get("target_slot", slot_i)) < slot_i
    ]
    if late:
        raise WindowControlError(
            f"存在目标槽早于当前槽 {slot_i} 的迟到控制指令",
            code="control_arrives_late",
            details={"slot": slot_i, "late": [item.get("control_id") for item in late]},
        )
    due = [item for item in items if int(item.get("target_slot", slot_i)) == slot_i]
    future = [item for item in items if int(item.get("target_slot", slot_i)) > slot_i]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in due:
        key = (str(item.get("target_instance")), str(item.get("target_param")))
        grouped.setdefault(key, []).append(item)
    applied: list[dict[str, Any]] = []
    overridden: list[dict[str, Any]] = []
    for (instance, param), group in sorted(grouped.items()):
        selected, superseded = select_boundary_controls(group, target_slot=slot_i)
        assert selected is not None
        selected["applied_slot"] = slot_i
        held_vals[f"{instance}.{param}"] = float(selected["value"])
        applied.append(selected)
        overridden.extend(superseded)
    return {
        "slot": slot_i,
        "phase_increments": dict(held_vals),
        "held": dict(held_vals),
        "applied": applied,
        "overridden": overridden,
        "pending": future,
    }
