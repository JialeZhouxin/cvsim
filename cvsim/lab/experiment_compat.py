"""Read-only compatibility checks for persisted analysis reports.

Reports are immutable: these checks never rewrite a stored payload.  They
only classify legacy reports whose source setting or per-target binding
evidence is insufficient, so callers can ask for a fresh recomputation while
keeping the original report intact.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = ["REPORT_COMPATIBILITY_VERSION", "assess_report_compatibility"]

REPORT_COMPATIBILITY_VERSION = "report_compatibility_v1"
_NEEDS_MESSAGE = "历史报告来源或绑定证据不足，需重新计算；原件保留"


def _binding_evidence(entry: Any) -> bool:
    if not isinstance(entry, Mapping):
        return False
    if entry.get("binding_id") or entry.get("binding_ids"):
        return True
    if entry.get("target") or (
        entry.get("target_instance") and entry.get("physical_leaf")
    ):
        return bool(entry.get("control_id") or entry.get("scheduled_controls"))
    return False


def _add(reason_list: list[dict[str, Any]], code: str, message: str, **details: Any) -> None:
    if any(item.get("code") == code for item in reason_list):
        return
    item: dict[str, Any] = {"code": code, "message": message}
    if details:
        item["details"] = details
    reason_list.append(item)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _window_identity_reasons(rows: list[Any], reasons: list[dict[str, Any]]) -> None:
    ambiguous_reasons = {"ambiguous_original_window", "ambiguous_window_source"}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        windows = row.get("windows")
        if not isinstance(windows, list):
            continue
        for win_index, item in enumerate(windows):
            if not isinstance(item, Mapping):
                continue
            if (
                item.get("original_reason") in ambiguous_reasons
                or item.get("difference_reason") in ambiguous_reasons
            ):
                _add(
                    reasons,
                    "ambiguous_window_source",
                    "旧窗口记录同名来源无法唯一定位，需重新计算；原件保留",
                    row_index=index,
                    window_index=win_index,
                    window=item.get("name"),
                )


def _trace_reasons(
    report: Mapping[str, Any], reasons: list[dict[str, Any]]
) -> None:
    recompute = report.get("recompute")
    if not isinstance(recompute, Mapping):
        return
    listed_keys = [
        key
        for key in ("optical_records", "records_by_slot")
        if isinstance(recompute.get(key), list)
    ]
    if not listed_keys:
        return
    # A legal no-delivery report still carries optical records; only a report
    # with an explicit but empty trace is the broken legacy retry artifact.
    if any(recompute.get(key) for key in listed_keys):
        return
    rows = report.get("rows")
    has_rows = isinstance(rows, list) and bool(rows)
    if (
        has_rows
        or recompute.get("feedback_resimulation")
        or recompute.get("mode") == "closed_loop"
    ):
        _add(
            reasons,
            "empty_report_trace",
            "历史报告没有重算轨迹记录，需重新计算；原件保留",
        )


def _source_conflict_reasons(
    report: Mapping[str, Any], reasons: list[dict[str, Any]]
) -> None:
    recompute = report.get("recompute")
    if not isinstance(recompute, Mapping):
        return
    new_experiment_id = recompute.get("new_experiment_id")
    if not isinstance(new_experiment_id, str) or not new_experiment_id:
        return
    rows = report.get("rows")
    if not isinstance(rows, list):
        return
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        row_source = row.get("source")
        if not isinstance(row_source, Mapping):
            continue
        row_experiment = row_source.get("new_experiment_id")
        if (
            isinstance(row_experiment, str)
            and row_experiment
            and row_experiment != new_experiment_id
        ):
            _add(
                reasons,
                "source_conflict",
                "报告行来源与重算声明的新实验不一致，需重新计算；原件保留",
                row_index=index,
                row_experiment_id=row_experiment,
                new_experiment_id=new_experiment_id,
            )


def _row_source_reasons(
    source: Mapping[str, Any],
    rows: list[Any],
    reasons: list[dict[str, Any]],
) -> None:
    setting = source.get("setting")
    repeat = source.get("repeat")
    if not isinstance(setting, str) or not setting:
        _add(reasons, "source_setting_missing", "旧报告缺少明确设置来源，需重新计算")
    if not _is_int(repeat):
        _add(reasons, "source_repeat_missing", "旧报告缺少明确重复轮次来源，需重新计算")

    row_settings: set[str] = set()
    row_repeats: set[int] = set()
    rows_missing_source = False
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            continue
        row_setting = row.get("setting")
        row_repeat = row.get("repeat")
        if not isinstance(row_setting, str) or not row_setting:
            rows_missing_source = True
        else:
            row_settings.add(row_setting)
        if isinstance(row_repeat, int) and not isinstance(row_repeat, bool):
            row_repeats.add(row_repeat)
        else:
            rows_missing_source = True
        if (
            isinstance(setting, str)
            and setting
            and isinstance(row_setting, str)
            and row_setting
            and row_setting != setting
        ):
            _add(
                reasons,
                "ambiguous_setting_source",
                "旧报告行设置与来源声明不一致，无法判定来源，需重新计算",
                row_index=index,
                row_setting=row_setting,
                source_setting=setting,
            )
        if _is_int(repeat) and _is_int(row_repeat) and row_repeat != repeat:
            _add(
                reasons,
                "ambiguous_repeat_source",
                "旧报告行重复轮次与来源声明不一致，无法判定来源，需重新计算",
                row_index=index,
                row_repeat=row_repeat,
                source_repeat=repeat,
            )
    if rows_missing_source:
        _add(reasons, "row_source_missing", "旧报告行缺少设置或重复编号，需重新计算")
    if len(row_settings) > 1:
        _add(
            reasons,
            "ambiguous_setting_source",
            "旧报告混合多个设置且来源无法判定，需重新计算",
            settings=sorted(row_settings),
        )
    if len(row_repeats) > 1:
        _add(
            reasons,
            "ambiguous_repeat_source",
            "旧报告混合多个重复轮次且来源无法判定，需重新计算",
            repeats=sorted(row_repeats),
        )


def _binding_reasons(recompute: Mapping[str, Any], reasons: list[dict[str, Any]]) -> None:
    multi_target = False
    missing_binding = False
    delivered = recompute.get("delivered_windows")
    if isinstance(delivered, list):
        for event in delivered:
            if not isinstance(event, Mapping) or not event.get("triggers_control", False):
                continue
            control_ids = event.get("control_ids")
            binding_ids = event.get("binding_ids")
            scheduled = event.get("scheduled_controls")
            if isinstance(control_ids, list) and len(control_ids) > 1:
                multi_target = True
                if (
                    not isinstance(binding_ids, list)
                    or len(binding_ids) != len(control_ids)
                    or not isinstance(scheduled, list)
                    or len(scheduled) != len(control_ids)
                    or any(not _binding_evidence(item) for item in scheduled)
                ):
                    missing_binding = True
            if isinstance(scheduled, list):
                if len(scheduled) > 1:
                    multi_target = True
                if any(not _binding_evidence(item) for item in scheduled):
                    missing_binding = True
            if (
                (event.get("control_id") or control_ids)
                and not (event.get("binding_id") or binding_ids)
            ):
                missing_binding = True
    timeline: list[Any] = []
    for key in ("control_timeline", "control_log"):
        value = recompute.get(key)
        if isinstance(value, list):
            timeline.extend(value)
    targets: set[str] = set()
    window_entries: list[Mapping[str, Any]] = []
    for entry in timeline:
        if not isinstance(entry, Mapping):
            continue
        kind = str(entry.get("kind", ""))
        looks_window = kind.startswith("window_control") or bool(
            entry.get("binding_id") or entry.get("binding_ids")
        )
        if not looks_window:
            continue
        window_entries.append(entry)
        target = entry.get("target")
        if target is None and entry.get("target_instance") and entry.get("target_param"):
            target = f"{entry.get('target_instance')}.{entry.get('target_param')}"
        if target:
            targets.add(str(target))
    if len(targets) > 1:
        multi_target = True
    if window_entries and any(not _binding_evidence(entry) for entry in window_entries):
        missing_binding = True
    change_summary = recompute.get("change_summary")
    if isinstance(change_summary, Mapping):
        affected = change_summary.get("affected_controls")
        if isinstance(affected, list) and len(affected) > 1:
            multi_target = True
            if any(not _binding_evidence(item) for item in affected):
                missing_binding = True
    if multi_target and missing_binding:
        _add(
            reasons,
            "missing_binding_evidence",
            "旧多目标报告缺少可靠的绑定证据，需重新计算",
            targets=sorted(targets),
        )


def assess_report_compatibility(report: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Mark old reports that cannot prove their setting or binding source."""
    reasons: list[dict[str, Any]] = []
    if not isinstance(report, Mapping):
        reasons.append(
            {
                "code": "invalid_report",
                "message": "报告不是对象，需重新计算；原件保留",
            }
        )
        return {
            "schema": REPORT_COMPATIBILITY_VERSION,
            "needs_recompute": True,
            "reasons": reasons,
            "original_preserved": True,
            "message": _NEEDS_MESSAGE,
        }

    raw_source = report.get("source")
    source: Mapping[str, Any] = raw_source if isinstance(raw_source, Mapping) else {}
    raw_rows = report.get("rows")
    rows: list[Any] = raw_rows if isinstance(raw_rows, list) else []
    _row_source_reasons(source, rows, reasons)
    _window_identity_reasons(rows, reasons)
    _trace_reasons(report, reasons)
    _source_conflict_reasons(report, reasons)

    recompute = report.get("recompute")
    if isinstance(recompute, Mapping):
        _binding_reasons(recompute, reasons)

    needs = bool(reasons)
    return {
        "schema": REPORT_COMPATIBILITY_VERSION,
        "needs_recompute": needs,
        "reasons": reasons,
        "original_preserved": True,
        "message": _NEEDS_MESSAGE if needs else "报告来源与绑定证据完整",
    }
