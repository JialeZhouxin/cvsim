"""P7A read-only analysis of stored engineering waveforms (V11a window part).

Selecting a persisted experiment, a detector and a half-open slot range yields
a locked :class:`AnalysisSource`.  Re-extracting integration windows only reads
the archived waveform blocks and re-runs the deterministic window weighting;
it never advances a cursor, samples, filters, quantizes or consumes random
numbers.  Missing blocks, truncated reads and undelivered slots are reported
with explicit reasons and are never filled with zeros or reconstructed from an
integrated value.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from cvsim.lab.engineering_run import (
    PreparedEngineeringRun,
    reextract_window_rows,
)
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.digitizer import WindowSpec
from cvsim.tdm.errors import TdmError

ANALYSIS_VERSION = "analysis_report_v1"
_MAX_PAGES = 500
_MAX_SLOT_RANGE = 4096
_MAX_WINDOWS = 64
_MAX_BLOCKS = 20000
_CONTROL_WINDOW_KEYS = {"triggers_control", "drive_control", "control", "feedback"}
_REQUEST_KEYS = {
    "detector",
    "device",
    "slot_start",
    "slot_stop",
    "setting",
    "repeat",
    "commit_id",
    "page_size",
    "max_blocks",
}


class AnalysisError(TdmError):
    """Structured read-only analysis error with a stable code."""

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


def _canonical_hash(payload: Any) -> str:
    text = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, complex):
        return {"re": float(value.real), "im": float(value.imag)}
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            return value.item()
        except (TypeError, ValueError):
            pass
    return value


def _clock_dict(clock: Any) -> dict[str, Any]:
    return {
        "name": str(clock.name),
        "period_s": float(clock.period_s),
        "origin_s": float(clock.origin_s),
        "drift": float(clock.drift),
        "jitter": {str(k): float(v) for k, v in sorted(clock.jitter.items())},
        "missing": [int(v) for v in clock.missing],
        "allow_reversal": bool(getattr(clock, "allow_reversal", False)),
        "version": str(clock.version),
        "source": str(clock.source),
    }


@dataclass(frozen=True)
class AnalysisSource:
    """Locked read-only source for waveform re-windowing."""

    experiment_id: str
    branch_id: str
    branch: str
    commit_id: str
    commit_version: int
    setting: str
    repeat: int
    detector: str
    slot_start: int
    slot_stop: int
    slot_period_s: float
    clock: dict[str, Any]
    calibration_version: str
    unit: str
    config_fingerprint: str
    engineering_identity: str
    prepared_fingerprint: str
    lineage_commit_ids: tuple[str, ...]
    blocks: tuple[dict[str, Any], ...]
    coverage: dict[int, dict[str, Any]]
    missing: tuple[dict[str, Any], ...]
    truncated: bool
    pages_fetched: int
    requested: dict[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    def source_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "branch_id": self.branch_id,
            "branch": self.branch,
            "commit_id": self.commit_id,
            "commit_version": self.commit_version,
            "setting": self.setting,
            "repeat": self.repeat,
            "detector": self.detector,
            "slot_start": self.slot_start,
            "slot_stop": self.slot_stop,
            "slot_period_s": self.slot_period_s,
            "clock": self.clock,
            "calibration_version": self.calibration_version,
            "unit": self.unit,
            "config_fingerprint": self.config_fingerprint,
            "engineering_identity": self.engineering_identity,
            "prepared_fingerprint": self.prepared_fingerprint,
            "lineage_commit_ids": list(self.lineage_commit_ids),
            "block_count": len(self.blocks),
            "block_sources": [
                {
                    "slot": block["slot"],
                    "detector": block["detector"],
                    "block_id": block["block_id"],
                    "commit_id": block["commit_id"],
                    "setting": block["setting"],
                    "commit_index": block.get("source", {}).get("commit_index"),
                }
                for block in self.blocks
            ],
            "coverage": {str(k): v for k, v in sorted(self.coverage.items())},
            "missing": list(self.missing),
            "truncated": self.truncated,
            "pages_fetched": self.pages_fetched,
            "warnings": list(self.warnings),
        }

    def to_dict(self, *, include_blocks: bool = False) -> dict[str, Any]:
        payload = self.source_dict()
        if include_blocks:
            payload["blocks"] = [_json_safe(block) for block in self.blocks]
        return payload


def _require_int(value: Any, name: str, *, minimum: int = 0, code: str = "invalid_range") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise AnalysisError(code, f"{name} 必须是 >= {minimum} 的整数", details={"field": name})
    return int(value)


def resolve_analysis_source(
    store: ExperimentStore,
    experiment_id: str,
    branch: str,
    request: Mapping[str, Any],
) -> AnalysisSource:
    """Resolve and lock the read-only analysis source for one request.

    HEAD is resolved once through :meth:`ExperimentStore.resolve_lineage`; the
    bound commit is verified to lie on the branch ancestry.  Waveform blocks
    are read in bounded keyset pages within the requested slot range.
    """
    if not isinstance(store, ExperimentStore):
        raise AnalysisError("invalid_request", "store 必须是 ExperimentStore")
    if not isinstance(request, Mapping):
        raise AnalysisError("invalid_request", "分析请求必须是对象")
    unknown = sorted(set(request) - _REQUEST_KEYS)
    if unknown:
        raise AnalysisError(
            "unsupported_field",
            f"分析请求包含未知字段 {unknown[0]!r}",
            details={"fields": unknown},
        )
    detector = request.get("detector", request.get("device"))
    if not isinstance(detector, str) or not detector:
        raise AnalysisError("invalid_detector", "分析请求需要非空 detector")
    slot_start = _require_int(request.get("slot_start"), "slot_start")
    slot_stop = _require_int(request.get("slot_stop"), "slot_stop")
    if slot_stop <= slot_start:
        raise AnalysisError(
            "invalid_range",
            "slot_stop 必须大于 slot_start（左闭右开区间）",
            details={"slot_start": slot_start, "slot_stop": slot_stop},
        )
    setting_req = request.get("setting")
    if setting_req is not None and (not isinstance(setting_req, str) or not setting_req):
        raise AnalysisError("invalid_request", "setting 必须是非空字符串")
    repeat_req = request.get("repeat")
    if repeat_req is not None:
        repeat_req = _require_int(repeat_req, "repeat")
    page_size = _require_int(request.get("page_size", 200), "page_size", minimum=1)
    if page_size > 1000:
        raise AnalysisError("invalid_request", "page_size 不能超过 1000")
    if slot_stop - slot_start > _MAX_SLOT_RANGE:
        raise AnalysisError(
            "slot_range_too_large",
            f"单次分析槽范围不能超过 {_MAX_SLOT_RANGE} 槽",
            details={
                "slot_start": slot_start,
                "slot_stop": slot_stop,
                "limit": _MAX_SLOT_RANGE,
            },
        )
    max_blocks = _require_int(request.get("max_blocks", 5000), "max_blocks", minimum=1)
    if max_blocks > _MAX_BLOCKS:
        raise AnalysisError(
            "max_blocks_too_large",
            f"max_blocks 不能超过 {_MAX_BLOCKS}",
            details={"max_blocks": max_blocks, "limit": _MAX_BLOCKS},
        )
    commit_id_req = request.get("commit_id")
    if commit_id_req is not None and (not isinstance(commit_id_req, str) or not commit_id_req):
        raise AnalysisError("invalid_request", "commit_id 必须是非空字符串")

    snapshot = store.resolve_lineage(experiment_id, branch, commit_id=commit_id_req or None)
    run: PreparedEngineeringRun | None = store.get_engineering_prepared(experiment_id)
    if run is None:
        raise AnalysisError(
            "engineering_experiment_required",
            "该实验没有工程接收链配置，不能做波形换窗分析",
        )
    if detector not in run.channels:
        raise AnalysisError(
            "unknown_detector",
            f"实验中没有接收链 {detector!r}",
            details={"detector": detector, "channels": sorted(run.channels)},
        )
    channel = run.channels[detector]
    period = float(channel.run_plan.slot_period_s)
    setting_names = [item.name for item in run.prepared.setting_runs]
    setting = setting_req or str(snapshot["session_summary"].get("setting") or setting_names[0])
    if setting not in setting_names:
        raise AnalysisError(
            "unknown_setting",
            f"实验中没有设置 {setting!r}",
            details={"setting": setting, "settings": setting_names},
        )
    setting_index = setting_names.index(setting)
    setting_config = run.prepared.setting_runs[setting_index].config
    configured_repeat = int(getattr(setting_config, "repeat", 0))
    if repeat_req is not None and repeat_req != configured_repeat:
        raise AnalysisError(
            "repeat_mismatch",
            f"请求的轮次 {repeat_req} 与实验冻结配置的轮次 {configured_repeat} 不一致",
            details={"requested": repeat_req, "configured": configured_repeat},
        )
    repeat = configured_repeat

    blocks: list[dict[str, Any]] = []
    truncated = False
    pages = 0
    cursor: str | None = None
    warnings: list[str] = []
    while True:
        if pages >= _MAX_PAGES:
            truncated = True
            warnings.append("page_limit_reached")
            break
        page = store.query_waveforms_bounded(
            experiment_id,
            snapshot["branch_id"],
            commit_id=snapshot["commit_id"],
            device=detector,
            slot_start=slot_start,
            slot_stop=slot_stop,
            setting=setting,
            limit=page_size,
            cursor=cursor,
        )
        pages += 1
        for block in page["blocks"]:
            if len(blocks) >= max_blocks:
                truncated = True
                warnings.append("max_blocks_reached")
                break
            blocks.append(block)
        if truncated or not page["has_more"] or page["next_cursor"] is None:
            break
        cursor = page["next_cursor"]
    blocks.sort(
        key=lambda b: (
            int(b["slot"]),
            int(b.get("source", {}).get("commit_index", -1)),
            str(b["commit_id"]),
            str(b["block_id"]),
        )
    )

    summary = snapshot["session_summary"]
    completed_slots = int(summary.get("completed_slots", 0) or 0)
    retain = bool(run.spec.storage.get("retain_waveforms", False))
    delivery_s = float(channel.run_plan.delivery_latency_s)
    delivered_through = completed_slots - 1
    if delivery_s > 0.0:
        # Slot k is delivered while slot k + 1 closes when the delivery latency
        # is shorter than one slot; a longer latency delays it further.
        extra_slots = int(math.ceil(delivery_s / period - 1e-12))
        delivered_through = completed_slots - 1 - extra_slots
    available_by_slot: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        available_by_slot.setdefault(int(block["slot"]), []).append(block)
    coverage: dict[int, dict[str, Any]] = {}
    missing: list[dict[str, Any]] = []
    for slot in range(slot_start, slot_stop):
        slot_blocks = available_by_slot.get(slot, [])
        if slot_blocks:
            coverage[slot] = {
                "status": "available",
                "reason": None,
                "block_count": len(slot_blocks),
                "sources": [
                    {
                        "commit_id": b["commit_id"],
                        "block_id": b["block_id"],
                        "setting": b["setting"],
                    }
                    for b in slot_blocks
                ],
            }
            continue
        if truncated:
            reason = "query_truncated"
        elif not retain:
            reason = "waveforms_not_retained"
        elif slot >= completed_slots:
            reason = "slot_not_committed"
        elif slot > delivered_through:
            reason = "waveform_not_delivered"
        else:
            reason = "waveform_not_archived"
        coverage[slot] = {
            "status": "missing",
            "reason": reason,
            "block_count": 0,
            "sources": [],
        }
        missing.append({"detector": detector, "slot": slot, "reason": reason})

    return AnalysisSource(
        experiment_id=experiment_id,
        branch_id=snapshot["branch_id"],
        branch=snapshot["branch"],
        commit_id=snapshot["commit_id"],
        commit_version=int(snapshot["version"]),
        setting=setting,
        repeat=repeat,
        detector=detector,
        slot_start=slot_start,
        slot_stop=slot_stop,
        slot_period_s=period,
        clock=_clock_dict(channel.clock),
        calibration_version=str(channel.calibration.get("version", "v0")),
        unit=str(channel.unit),
        config_fingerprint=str(run.engineering_fingerprint),
        engineering_identity=str(run.identity),
        prepared_fingerprint=str(run.prepared.fingerprint),
        lineage_commit_ids=tuple(item["commit_id"] for item in snapshot["lineage"]),
        blocks=tuple(blocks),
        coverage=coverage,
        missing=tuple(missing),
        truncated=truncated,
        pages_fetched=pages,
        requested=dict(_json_safe(dict(request))),
        warnings=tuple(warnings),
    )


def normalize_windows(
    windows: Any,
    period_s: float,
) -> list[dict[str, Any]]:
    """Validate slot-relative analysis windows strictly before any read."""
    if windows is None:
        raise AnalysisError("invalid_windows", "分析请求需要 windows 列表")
    if isinstance(windows, (str, bytes)) or not isinstance(windows, Sequence):
        raise AnalysisError("invalid_windows", "windows 必须是数组")
    if len(windows) == 0:
        raise AnalysisError("invalid_windows", "windows 不能为空")
    if len(windows) > _MAX_WINDOWS:
        raise AnalysisError(
            "too_many_windows",
            f"单次分析窗口数不能超过 {_MAX_WINDOWS}",
            details={"count": len(windows), "limit": _MAX_WINDOWS},
        )
    out: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, item in enumerate(windows):
        if isinstance(item, WindowSpec):
            name = item.name or f"w{index}"
            start_s = float(item.start_s)
            stop_s = float(item.stop_s)
            integration = item.integration
            raw_mapping: Mapping[str, Any] = {}
        elif isinstance(item, Mapping):
            raw_mapping = item
            control_flags = [
                key for key in _CONTROL_WINDOW_KEYS if raw_mapping.get(key) not in (None, False)
            ]
            if control_flags:
                raise AnalysisError(
                    "control_requires_recompute",
                    "涉及控制回灌的积分窗不能只做离线换窗，请使用重新仿真预览",
                    details={"window": index, "fields": control_flags},
                )
            unknown = sorted(
                set(raw_mapping) - {"name", "label", "start_s", "stop_s", "integration"}
            )
            if unknown:
                raise AnalysisError(
                    "invalid_window",
                    f"window[{index}] 含未知字段 {unknown[0]!r}",
                    details={"window": index, "fields": unknown},
                )
            name = str(raw_mapping.get("name", raw_mapping.get("label", f"w{index}")))
            raw_start = raw_mapping.get("start_s", 0.0)
            raw_stop = raw_mapping.get("stop_s", period_s)
            if isinstance(raw_start, bool) or isinstance(raw_stop, bool):
                raise AnalysisError(
                    "invalid_window", f"window[{index}] 起止必须是实数", details={"window": index}
                )
            try:
                start_s = float(raw_start)
                stop_s = float(raw_stop)
            except (TypeError, ValueError) as exc:
                raise AnalysisError(
                    "invalid_window",
                    f"window[{index}] 起止必须是实数",
                    details={"window": index},
                ) from exc
            integration = str(raw_mapping.get("integration", "rectangular"))
        else:
            raise AnalysisError(
                "invalid_windows",
                f"window[{index}] 必须是对象或 WindowSpec",
                details={"window": index},
            )
        if not math.isfinite(start_s) or not math.isfinite(stop_s):
            raise AnalysisError(
                "invalid_window", f"window[{index}] 起止必须有限", details={"window": index}
            )
        if stop_s <= start_s:
            raise AnalysisError(
                "invalid_window",
                f"window[{index}] 必须满足 stop_s > start_s",
                details={"window": index, "start_s": start_s, "stop_s": stop_s},
            )
        if not name or name in names:
            raise AnalysisError(
                "invalid_windows",
                f"window[{index}] 名称 {name!r} 为空或重复",
                details={"window": index, "name": name},
            )
        names.add(name)
        try:
            spec = WindowSpec(start_s=start_s, stop_s=stop_s, name=name, integration=integration)
        except TdmError as exc:
            raise AnalysisError(
                "invalid_window",
                f"window[{index}] 无效：{exc}",
                details={"window": index, "name": name},
            ) from exc
        out.append(
            {
                "name": spec.name,
                "start_s": float(spec.start_s),
                "stop_s": float(spec.stop_s),
                "duration_s": float(spec.duration_s),
                "integration": spec.integration,
            }
        )
    return out


def _slot_from_start(start_s: float, period_s: float) -> int:
    return int(math.floor(float(start_s) / period_s + 1e-9))


def _original_window_rows(
    store: ExperimentStore,
    source: AnalysisSource,
) -> tuple[dict[int, list[dict[str, Any]]], list[str]]:
    """Read saved window rows for the range, bounded by time and paged.

    The slot range is pushed into ``query_results`` so SQL never scans the
    whole result table.  Query failures and the page cap are returned as
    explicit warnings so callers never mistake partial originals for complete
    coverage.
    """
    low = source.slot_start * source.slot_period_s
    high = source.slot_stop * source.slot_period_s
    rows_by_slot: dict[int, list[dict[str, Any]]] = {}
    warnings: list[str] = []
    cursor: str | None = None
    pages = 0
    truncated = False
    failed = False
    while True:
        if pages >= _MAX_PAGES:
            truncated = True
            warnings.append("original_window_query_truncated")
            break
        try:
            page = store.query_results(
                source.experiment_id,
                source.branch_id,
                commit_id=source.commit_id,
                setting=source.setting,
                kind="window",
                device=source.detector,
                start_slot=source.slot_start,
                end_slot=source.slot_stop,
                limit=1000,
                cursor=cursor,
            )
        except TdmError:
            failed = True
            warnings.append("original_query_failed")
            break
        pages += 1
        for row in page["rows"]:
            payload = row.get("payload") or {}
            if str(payload.get("detector")) != source.detector:
                continue
            try:
                start_s = float(cast(Any, payload.get("start_s")))
                stop_s = float(cast(Any, payload.get("stop_s")))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(start_s) and math.isfinite(stop_s)):
                continue
            if start_s < low - 1e-18 or start_s >= high - 1e-18:
                continue
            slot = _slot_from_start(start_s, source.slot_period_s)
            if not (source.slot_start <= slot < source.slot_stop):
                continue
            rows_by_slot.setdefault(slot, []).append(
                {
                    "commit_id": row.get("commit_id"),
                    "row_index": row.get("row_index"),
                    "payload": payload,
                }
            )
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    if failed or truncated:
        # Keep the partial rows already read; warnings mark them incomplete.
        pass
    return rows_by_slot, warnings


def _match_original(
    originals: list[dict[str, Any]],
    result: Mapping[str, Any],
    requested: Mapping[str, Any],
    slot: int,
    period_s: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Locate the original window row by source identity and name, never order.

    Returns ``(row, reason)``; ``reason`` is ``"ambiguous_original_window"``
    when several legacy rows share a name without source evidence.
    """

    offset = slot * period_s
    requested_abs = (offset + float(requested["start_s"]), offset + float(requested["stop_s"]))
    desired_source = requested.get("window_source_device")
    if desired_source is None:
        desired_source = result.get("window_source_device")
    desired_name = result.get("name")
    if desired_name is None:
        desired_name = requested.get("name")
    name_matches = [
        item for item in originals if item["payload"].get("name") == desired_name
    ]
    if desired_source is not None:
        exact = [
            item
            for item in name_matches
            if item["payload"].get("window_source_device") == desired_source
        ]
        if len(exact) == 1:
            return exact[0], None
        if len(exact) > 1:
            return None, "ambiguous_original_window"
        # Legacy rows may lack the source field; accept only a unique match.
        if len(name_matches) == 1 and name_matches[0]["payload"].get(
            "window_source_device"
        ) in (None, desired_source):
            return name_matches[0], None
        if len(name_matches) > 1:
            if any(
                item["payload"].get("window_source_device") is None
                for item in name_matches
            ):
                return None, "ambiguous_original_window"
            return None, "original_window_missing"
        return None, "original_window_missing"
    if len(name_matches) == 1:
        return name_matches[0], None
    if len(name_matches) > 1:
        return None, "ambiguous_original_window"
    interval_matches = [
        item
        for item in originals
        if math.isclose(
            float(item["payload"].get("start_s", math.nan)), requested_abs[0], abs_tol=1e-18
        )
        and math.isclose(
            float(item["payload"].get("stop_s", math.nan)), requested_abs[1], abs_tol=1e-18
        )
    ]
    if len(interval_matches) == 1:
        return interval_matches[0], None
    if len(interval_matches) > 1:
        return None, "ambiguous_original_window"
    if len(originals) == 1:
        return originals[0], None
    return None, None


def _valid_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def analyze_windows(
    store: ExperimentStore,
    source: AnalysisSource,
    windows: Sequence[Mapping[str, Any] | WindowSpec] | None,
) -> AnalysisReport:
    """Re-extract windows from archived blocks without any physical recompute."""
    if not isinstance(source, AnalysisSource):
        raise AnalysisError("invalid_request", "source 必须是 AnalysisSource")
    normalized = normalize_windows(windows, source.slot_period_s)
    run = store.get_engineering_prepared(source.experiment_id)
    if run is None:
        raise AnalysisError("engineering_experiment_required", "该实验没有工程接收链配置")
    if source.detector not in run.channels:
        raise AnalysisError("unknown_detector", f"实验中没有接收链 {source.detector!r}")
    originals_by_slot, original_warnings = _original_window_rows(store, source)
    report_warnings = list(source.warnings) + [
        warning for warning in original_warnings if warning not in source.warnings
    ]
    rows: list[dict[str, Any]] = []
    missing = list(source.missing)
    for block in source.blocks:
        slot = int(block["slot"])
        block_payload = block["payload"]
        try:
            results = reextract_window_rows(
                run, block_payload, windows=normalized, channel_id=source.detector
            )
        except TdmError as exc:
            code = getattr(exc, "code", None) or "block_invalid"
            rows.append(
                {
                    "detector": source.detector,
                    "slot": slot,
                    "setting": source.setting,
                    "repeat": source.repeat,
                    "source": {
                        "commit_id": block["commit_id"],
                        "commit_index": block.get("source", {}).get("commit_index"),
                        "block_id": block["block_id"],
                        "block_error": code,
                    },
                    "clock": block_payload.get("clock", {}),
                    "calibration_version": None,
                    "windows": [
                        {
                            "name": item["name"],
                            "start_s": slot * source.slot_period_s + item["start_s"],
                            "stop_s": slot * source.slot_period_s + item["stop_s"],
                            "relative_start_s": item["start_s"],
                            "relative_stop_s": item["stop_s"],
                            "unit": None,
                            "original": None,
                            "original_valid": False,
                            "original_reason": code,
                            "original_source": None,
                            "new": None,
                            "new_valid": False,
                            "new_reason": code,
                            "difference": None,
                            "difference_reason": code,
                            "weights": [],
                            "quantized": None,
                            "exact_analog": None,
                            "triggers_control": False,
                        }
                        for item in normalized
                    ],
                }
            )
            missing.append(
                {"detector": source.detector, "slot": slot, "reason": "block_invalid", "code": code}
            )
            continue
        originals = originals_by_slot.get(slot, [])
        window_rows: list[dict[str, Any]] = []
        for requested, result in zip(normalized, results, strict=True):
            original, original_match_reason = _match_original(
                originals, result, requested, slot, source.slot_period_s
            )
            new_valid = bool(result.get("valid"))
            new_value = _valid_float(result.get("value")) if new_valid else None
            original_payload = cast(
                Mapping[str, Any] | None,
                original["payload"] if original is not None else None,
            )
            original_valid = bool(original_payload.get("valid")) if original_payload else False
            original_value = (
                _valid_float(original_payload.get("value"))
                if original_valid and original_payload is not None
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
            if not new_valid:
                difference_reason = result.get("reason") or "new_window_invalid"
            elif original_payload is None:
                difference_reason = original_match_reason or "original_window_missing"
            elif not original_valid or original_value is None:
                difference_reason = original_reason or "original_invalid"
            elif original_unit is None or not result.get("unit"):
                difference_reason = "unit_missing"
            elif original_unit != result.get("unit"):
                difference_reason = "unit_mismatch"
            elif original_calibration is None or result.get("calibration_version") is None:
                difference_reason = "calibration_missing"
            elif original_calibration != result.get("calibration_version"):
                difference_reason = "calibration_mismatch"
            elif original_plane is None or result.get("reference_plane") is None:
                difference_reason = "reference_plane_missing"
            elif original_plane != result.get("reference_plane"):
                difference_reason = "reference_plane_mismatch"
            elif new_value is None:
                difference_reason = "new_window_invalid"
            else:
                difference = new_value - original_value
            window_rows.append(
                {
                    "name": result.get("name", requested["name"]),
                    "start_s": float(cast(Any, result.get("start_s"))),
                    "stop_s": float(cast(Any, result.get("stop_s"))),
                    "relative_start_s": requested["start_s"],
                    "relative_stop_s": requested["stop_s"],
                    "unit": result.get("unit"),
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
                        "source_commit_id": original.get("commit_id")
                        if original is not None
                        else None,
                        "source_row_index": original.get("row_index")
                        if original is not None
                        else None,
                    },
                    "window_source_device": result.get("window_source_device")
                    or requested.get("window_source_device"),
                    "new": new_value,
                    "new_valid": new_valid,
                    "new_reason": result.get("reason") or None,
                    "difference": difference,
                    "difference_reason": difference_reason,
                    "calibration_version": result.get("calibration_version"),
                    "reference_plane": result.get("reference_plane"),
                    "weights": result.get("weights", []),
                    "quantized": bool(result.get("quantized", False)),
                    "exact_analog": bool(result.get("exact_analog", True)),
                    "triggers_control": bool(result.get("triggers_control", False)),
                }
            )
        rows.append(
            {
                "detector": source.detector,
                "slot": slot,
                "setting": source.setting,
                "repeat": source.repeat,
                "source": {
                    "commit_id": block["commit_id"],
                    "commit_index": block.get("source", {}).get("commit_index"),
                    "block_id": block["block_id"],
                    "commit_version": block.get("source", {}).get("commit_version"),
                },
                "clock": block_payload.get("clock", {}),
                "calibration_version": source.calibration_version,
                "windows": window_rows,
            }
        )
    summary = _report_summary(normalized, rows, source, missing)
    report = AnalysisReport(
        version=ANALYSIS_VERSION,
        source=source,
        windows=tuple(normalized),
        rows=tuple(rows),
        summary=summary,
        missing=tuple(missing),
        warnings=tuple(report_warnings),
        report_id="",
    )
    canonical = report.to_dict()
    canonical.pop("report_id", None)
    report_id = _canonical_hash(canonical)[:32]
    return AnalysisReport(
        version=report.version,
        source=source,
        windows=report.windows,
        rows=report.rows,
        summary=report.summary,
        missing=report.missing,
        warnings=report.warnings,
        report_id=report_id,
    )


def _report_summary(
    normalized: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    source: AnalysisSource,
    missing: list[dict[str, Any]],
) -> dict[str, Any]:
    per_window: dict[str, dict[str, Any]] = {}
    for spec in normalized:
        name = spec["name"]
        new_valid = 0
        new_excluded = 0
        excluded_reasons: dict[str, int] = {}
        original_valid = 0
        paired_valid = 0
        new_values: list[float] = []
        original_values: list[float] = []
        differences: list[float] = []
        for row in rows:
            item = next((w for w in row["windows"] if w["name"] == name), None)
            if item is None:
                continue
            if item["new_valid"] and item["new"] is not None:
                new_valid += 1
                new_values.append(float(item["new"]))
            else:
                new_excluded += 1
                reason = item["new_reason"] or "invalid"
                excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
            if item["original_valid"] and item["original"] is not None:
                original_valid += 1
                original_values.append(float(item["original"]))
            if item["difference"] is not None:
                paired_valid += 1
                differences.append(float(item["difference"]))
        per_window[name] = {
            "rows": len(rows),
            "new_valid_count": new_valid,
            "new_excluded_count": new_excluded,
            "new_excluded_reasons": excluded_reasons,
            "original_valid_count": original_valid,
            "paired_valid_count": paired_valid,
            "mean_new": (sum(new_values) / len(new_values)) if new_values else None,
            "mean_original": (
                (sum(original_values) / len(original_values)) if original_values else None
            ),
            "mean_difference": ((sum(differences) / len(differences)) if differences else None),
            "missing_rows": sum(
                1
                for m in missing
                if m.get("reason") not in {None, ""} and m.get("detector") == source.detector
            ),
        }
    missing_reasons: dict[str, int] = {}
    for item in missing:
        reason = str(item.get("reason", "missing"))
        missing_reasons[reason] = missing_reasons.get(reason, 0) + 1
    return {
        "requested_slots": source.slot_stop - source.slot_start,
        "rows": len(rows),
        "coverage_complete": len(missing) == 0,
        "missing_reasons": missing_reasons,
        "windows": per_window,
        "units": {
            "new": sorted(
                {str(w.get("unit")) for r in rows for w in r["windows"] if w.get("unit")}
            ),
            "original": sorted(
                {
                    str(w["original_window"]["unit"])
                    for r in rows
                    for w in r["windows"]
                    if w.get("original_window") and w["original_window"].get("unit")
                }
            ),
        },
    }


@dataclass(frozen=True)
class AnalysisReport:
    """Read-only re-window report (JSON-safe via :meth:`to_dict`)."""

    version: str
    source: AnalysisSource
    windows: tuple[dict[str, Any], ...]
    rows: tuple[dict[str, Any], ...]
    summary: dict[str, Any]
    missing: tuple[dict[str, Any], ...]
    warnings: tuple[str, ...]
    report_id: str
    recompute: dict[str, Any] | None = None

    @property
    def read_only(self) -> bool:
        return True

    def recompute_request(self) -> dict[str, Any]:
        """Request that locates the same source commit and re-runs the analysis."""
        return {
            "experiment_id": self.source.experiment_id,
            "branch": self.source.branch,
            "commit_id": self.source.commit_id,
            "detector": self.source.detector,
            "slot_start": self.source.slot_start,
            "slot_stop": self.source.slot_stop,
            "setting": self.source.setting,
            "repeat": self.source.repeat,
            "windows": [
                {
                    "name": item["name"],
                    "start_s": item["start_s"],
                    "stop_s": item["stop_s"],
                    "integration": item["integration"],
                }
                for item in self.windows
            ],
        }

    def to_dict(self) -> dict[str, Any]:
        return cast(dict[str, Any], _json_safe(
            {
                "version": self.version,
                "report_id": self.report_id,
                "read_only": True,
                "source": self.source.source_dict(),
                "windows": list(self.windows),
                "rows": list(self.rows),
                "summary": self.summary,
                "missing": list(self.missing),
                "warnings": list(self.warnings),
                "recompute_request": self.recompute_request(),
                **({"recompute": _json_safe(self.recompute)} if self.recompute is not None else {}),
            }
        ))

    def to_csv(self) -> str:
        """CSV with unit, timing, identity and validity per window row."""
        lines = [
            "detector,setting,repeat,slot,source_commit_id,source_block_id,window,"
            "start_s,stop_s,unit,original,original_valid,original_reason,"
            "new,new_valid,new_reason,difference,difference_reason,quantized,"
            "exact_analog,calibration_version"
        ]

        def cell(value: Any) -> str:
            if value is None:
                text = ""
            elif isinstance(value, bool):
                text = "true" if value else "false"
            elif isinstance(value, float):
                text = repr(value)
            else:
                text = str(value)
            if any(ch in text for ch in [",", '"', "\n"]):
                text = '"' + text.replace('"', '""') + '"'
            return text

        for row in self.rows:
            for item in row["windows"]:
                lines.append(
                    ",".join(
                        cell(v)
                        for v in (
                            row["detector"],
                            row["setting"],
                            row["repeat"],
                            row["slot"],
                            row["source"].get("commit_id"),
                            row["source"].get("block_id"),
                            item["name"],
                            item["start_s"],
                            item["stop_s"],
                            item["unit"],
                            item["original"],
                            item["original_valid"],
                            item["original_reason"],
                            item["new"],
                            item["new_valid"],
                            item["new_reason"],
                            item["difference"],
                            item.get("difference_reason"),
                            item["quantized"],
                            item["exact_analog"],
                            item["calibration_version"],
                        )
                    )
                )
        return "\n".join(lines) + "\n"


__all__ = [
    "ANALYSIS_VERSION",
    "AnalysisError",
    "AnalysisReport",
    "AnalysisSource",
    "analyze_windows",
    "normalize_windows",
    "resolve_analysis_source",
]
