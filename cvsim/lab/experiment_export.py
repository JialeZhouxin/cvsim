"""Read-only experiment export at a fixed commit upper bound."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any, cast

from cvsim.lab.experiment_compat import assess_report_compatibility
from cvsim.lab.experiment_store import ExperimentStore, StoreError

__all__ = [
    "EXPORT_SCHEMA",
    "ExportError",
    "export_branch",
    "export_checksum",
    "export_to_csv",
    "format_export_rows",
    "ANALYSIS_EXPORT_SCHEMA",
    "COMPARISON_VERSION",
    "export_analysis_report",
    "analysis_report_to_csv",
    "build_comparison_from_rows",
    "compare_report",
    "compare_branch_results",
]

EXPORT_SCHEMA = "cvsim_export_v1"


class ExportError(ValueError):
    def __init__(
        self, code: str, message: str, *, details: Mapping[str, Any] | None = None
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


def _clean_vector(value: Any) -> tuple[list[float] | None, str | None]:
    if value is None:
        return None, "invalid"
    if not isinstance(value, list):
        return None, "invalid"
    out: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None, "non_finite"
        number = float(item)
        if not math.isfinite(number):
            return None, "non_finite"
        out.append(number)
    return out, None


def _clean_matrix(value: Any) -> tuple[list[list[float]] | None, str | None]:
    if value is None:
        return None, "invalid"
    if not isinstance(value, list):
        return None, "invalid"
    rows: list[list[float]] = []
    for row in value:
        cleaned, reason = _clean_vector(row)
        if cleaned is None:
            return None, reason or "invalid"
        rows.append(cleaned)
    return rows, None


def _plain(value: Any) -> Any:
    """Normalize to plain JSON types (tuples to lists, complex to re/im)."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, complex):
        return {"re": float(value.real), "im": float(value.imag)}
    return value


def export_checksum(payload: Mapping[str, Any]) -> str:
    """Canonical SHA-256 over export content, excluding the checksum field."""

    body = {
        str(key): _plain(value)
        for key, value in payload.items()
        if str(key) != "checksum"
    }
    blob = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _export_row(
    row: Mapping[str, Any], target_units: Mapping[str, str] | None = None
) -> dict[str, Any]:
    payload = dict(row.get("payload", {}))
    units_map = target_units or {}
    base = {
        "commit_id": row["commit_id"],
        "row_index": row["row_index"],
        "setting": row["setting"],
        "channel": row["channel"],
        "unit": "raw",
    }
    if row["kind"] == "record":
        raw_value = payload.get("value")
        eng_meta = {}
        if payload.get("unit") is not None:
            eng_meta = {
                "unit": payload.get("unit"),
                "dimension": payload.get("dimension"),
                "axis": payload.get("axis"),
                "device": payload.get("instance"),
                "measured_s": payload.get("measured_s"),
                "available_s": payload.get("available_s"),
                "delivered_s": payload.get("delivered_s"),
                "quantized": bool(payload.get("quantized", False)),
                "saturated": bool(payload.get("saturated", False)),
                "valid": bool(payload.get("valid", True)),
                "reason": payload.get("reason"),
                "model": payload.get("model"),
                "calibration_status": payload.get("calibration_status"),
                "config_fingerprint": payload.get("config_fingerprint"),
            }
        finite = True
        if isinstance(raw_value, complex):
            raw_value = {"re": raw_value.real, "im": raw_value.imag}
        if isinstance(raw_value, Mapping) and {"re", "im"} <= set(raw_value):
            try:
                re_part = float(raw_value["re"])
                im_part = float(raw_value["im"])
                complex_finite = math.isfinite(re_part) and math.isfinite(im_part)
            except (TypeError, ValueError):
                re_part, im_part, complex_finite = 0.0, 0.0, False
            base.update(
                {
                    "kind": "record",
                    "slot": payload.get("slot"),
                    "value_type": "complex",
                    "value": {"re": re_part, "im": im_part}
                    if complex_finite
                    else None,
                    "valid": bool(complex_finite),
                    "reason": None if complex_finite else "non_finite",
                }
            )
            if eng_meta:
                base.update(eng_meta)
                if not complex_finite:
                    base["valid"] = False
                    base["value"] = None
                    base["reason"] = base.get("reason") or "non_finite"
            return base
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            number, finite = float("nan"), False
        else:
            number = float(raw_value)
            finite = math.isfinite(number)
        base.update(
            {
                "kind": "record",
                "slot": payload.get("slot"),
                "value_type": "real",
                "value": number if finite else None,
                "valid": bool(finite),
                "reason": None if finite else "non_finite",
            }
        )
        if eng_meta:
            base.update(eng_meta)
            if not base.get("valid", True) and base.get("reason") is None:
                base["reason"] = "invalid"
            if not finite:
                base["valid"] = False
                base["value"] = None
                base["reason"] = base.get("reason") or "non_finite"
        return base
    if row["kind"] == "window":
        valid = bool(payload.get("valid", False))
        value = payload.get("value")
        window_value: float | None
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            window_value = None
        else:
            window_value = float(value)
        base.update(
            {
                "kind": "window",
                "slot": payload.get("slot"),
                "start_s": payload.get("start_s"),
                "stop_s": payload.get("stop_s"),
                "unit": payload.get("unit", "normalized_quadrature"),
                "dimension": {
                    "voltage": "voltage",
                    "photocurrent": "current",
                    "normalized_quadrature": "quadrature",
                }.get(str(payload.get("unit", "normalized_quadrature")), "quadrature"),
                "axis": "window",
                "device": payload.get("detector"),
                "window_name": payload.get("name"),
                "value": window_value if valid else None,
                "valid": bool(valid and window_value is not None),
                "reason": (
                    payload.get("reason")
                    if not valid
                    else (None if window_value is not None else "non_finite")
                ),
                "quantized": bool(payload.get("quantized", False)),
                "exact_analog": bool(payload.get("exact_analog", True)),
                "triggers_control": bool(payload.get("triggers_control", False)),
                "weights": _plain(payload.get("weights", [])),
                "calibration_version": payload.get("calibration_version"),
                "reference_plane": payload.get("reference_plane"),
            }
        )
        return base
    # Moment result rows keep target order and null out invalid values with reason.
    valid = bool(payload.get("valid", False))
    reason = payload.get("reason")
    mean, mean_reason = _clean_vector(payload.get("mean"))
    covariance, cov_reason = _clean_matrix(payload.get("covariance"))
    if not valid:
        mean = None
        covariance = None
        reason = reason or "invalid"
    elif mean is None or covariance is None:
        valid = False
        mean = None
        covariance = None
        reason = mean_reason or cov_reason or "non_finite"
    target_names = list(payload.get("target_names", []))
    base.update(
        {
            "kind": "moment",
            "query": payload.get("query", row["channel"]),
            "start_slot": payload.get("start_slot"),
            "end_slot": payload.get("end_slot"),
            "target_names": target_names,
            "units": {name: units_map.get(name, "raw") for name in target_names},
            "mean": mean,
            "covariance": covariance,
            "valid": valid,
            "reason": reason,
        }
    )
    return base


def format_export_rows(
    rows: list[dict[str, Any]], target_units: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Pure row formatter: complex values, target order, null with reason."""

    return [_export_row(row, target_units) for row in rows]


def _machine_provenance(
    store: ExperimentStore, metadata: Mapping[str, Any]
) -> dict[str, Any] | None:
    machine_id = metadata.get("machine_id")
    if machine_id is None:
        return None
    version = metadata.get("machine_version")
    info: dict[str, Any] = {
        "machine_id": machine_id,
        "version": version,
        "identity": metadata.get("machine_identity"),
    }
    snapshot: Mapping[str, Any] | None = None
    try:
        stored = store.get_machine(str(machine_id), int(version) if version is not None else None)
    except (StoreError, TypeError, ValueError):
        stored = None
    if isinstance(stored, Mapping):
        snapshot = stored
    if snapshot is not None:
        info.update(
            {
                "calibration_version": snapshot.get("calibration_version"),
                "random_algorithm": snapshot.get("random_algorithm"),
                "spec_hash": snapshot.get("spec_hash"),
                "design_hash": snapshot.get("design_hash"),
                "parameters": {
                    str(key): _plain(
                        {
                            field: record.get(field)
                            for field in (
                                "type",
                                "unit",
                                "nominal",
                                "offset",
                                "effective",
                                "source",
                                "path",
                                "calibration",
                            )
                            if field in record
                        }
                    )
                    for key, record in (snapshot.get("parameters") or {}).items()
                    if isinstance(record, Mapping)
                },
            }
        )
    return info


def _run_settings_provenance(prepared: Any) -> dict[str, Any]:
    return {
        "settings": _plain(dict(prepared.settings)),
        "mode": prepared.mode,
        "history": prepared.history,
        "warmup_slots": prepared.warmup_slots,
        "acquisition_slots": prepared.acquisition_slots,
        "total_slots": prepared.total_slots,
        "setting_runs": [
            {
                "name": run.name,
                "mode": run.mode,
                "history": run.history,
                "plan_version": run.plan_version,
                "config_version": run.config_version,
                "query_version": run.query_version,
                "warmup_slots": run.warmup_slots,
                "acquisition_slots": run.acquisition_slots,
                "total_slots": run.total_slots,
            }
            for run in prepared.setting_runs
        ],
    }


def export_branch(
    store: ExperimentStore,
    experiment_id: str,
    branch_id: str,
    *,
    commit_id: str | None = None,
    setting: str | None = None,
    channel: str | None = None,
    kind: str | None = None,
    device: str | None = None,
    time_start_s: float | None = None,
    time_end_s: float | None = None,
    info_start_s: float | None = None,
    info_end_s: float | None = None,
    include_waveforms: bool = True,
) -> dict[str, Any]:
    """Export committed rows at one fixed commit bound across all pages."""

    if not isinstance(store, ExperimentStore):
        raise ExportError("invalid_store", "store 必须是 ExperimentStore")
    try:
        experiment = store.get_experiment(experiment_id)
        branch = store.get_branch(branch_id, experiment_id)
        prepared = store.get_prepared(experiment_id)
        target_units = store.observation_units(experiment_id)
    except StoreError as exc:
        raise ExportError(exc.code, exc.message, details=exc.details) from exc
    if experiment is None:
        raise ExportError("unknown_experiment", f"未知实验 {experiment_id!r}")
    bound = commit_id or branch.get("commit_id")
    if bound is None:
        raise ExportError("no_commit", "分支还没有可导出的提交")
    rows: list[dict[str, Any]] = []
    cursor = None
    first = True
    try:
        while True:
            page = store.query_results(
                experiment_id,
                branch["branch_id"],
                commit_id=bound,
                setting=setting,
                channel=channel,
                kind=kind,
                device=device,
                time_start_s=time_start_s,
                time_end_s=time_end_s,
                info_start_s=info_start_s,
                info_end_s=info_end_s,
                limit=1000,
                cursor=cursor,
            )
            if first:
                bound = page["bound_commit_id"]
                first = False
            rows.extend(page["rows"])
            cursor = page.get("next_cursor")
            if cursor is None:
                break
    except StoreError as exc:
        raise ExportError(exc.code, exc.message, details=exc.details) from exc
    exported_rows = format_export_rows(rows, target_units)
    invalid = [
        {
            "row_index": index,
            "kind": row["kind"],
            "channel": row.get("channel"),
            "reason": row["reason"],
        }
        for index, row in enumerate(exported_rows)
        if not row.get("valid", True)
    ]
    waveform_payload: dict[str, Any] | None = None
    if include_waveforms:
        try:
            waveform_payload = store.query_waveforms(
                experiment_id,
                branch["branch_id"],
                commit_id=bound,
                device=device,
                slot_start=None,
                slot_stop=None,
                limit=1000,
            )
        except StoreError as exc:
            raise ExportError(exc.code, exc.message, details=exc.details) from exc
    metadata = experiment.get("metadata", {}) or {}
    prov_meta = metadata.get("prepared_provenance")
    provenance_meta = prov_meta if isinstance(prov_meta, Mapping) else None
    bound_version = store.get_commit_version(bound)
    if bound_version is None:
        bound_version = branch.get("version")
    definitions = (
        list(provenance_meta.get("definitions", []))
        if provenance_meta is not None
        and isinstance(provenance_meta.get("definitions"), list)
        else []
    )
    model_choices = (
        dict(provenance_meta.get("model_choices", {}))
        if provenance_meta is not None
        and isinstance(provenance_meta.get("model_choices"), Mapping)
        else {}
    )
    device_versions = sorted(
        {
            (str(inst.get("kind")), int(inst.get("version", 1)))
            for inst in prepared.design.instances
            if isinstance(inst, Mapping) and inst.get("kind")
        }
    )
    provenance = {
        "design": {
            "design_id": prepared.design_id,
            "revision": prepared.revision,
            "library_version": prepared.design.library_version,
            "schema": prepared.design.schema,
            "fingerprint": prepared.fingerprint,
            "instance_count": len(prepared.design.instances),
            "connection_count": len(prepared.design.connections),
            "device_versions": [
                {"kind": kind, "version": version} for kind, version in device_versions
            ],
        },
        "definitions_recorded": provenance_meta is not None,
        "definitions": _plain(definitions),
        "model_choices": _plain(model_choices),
        "run_settings": _run_settings_provenance(prepared),
        "machine": _machine_provenance(store, metadata),
        "branch": {
            "branch_id": branch["branch_id"],
            "branch": branch["branch"],
            "parent_branch_id": branch.get("parent_branch_id"),
            "fork_commit_id": branch.get("fork_commit_id"),
            "version": bound_version,
            "metadata": _plain(branch.get("metadata", {})),
        },
    }
    if metadata.get("engineering") is not None:
        provenance["engineering"] = _plain(metadata.get("engineering"))
    payload: dict[str, Any] = {
        "schema": EXPORT_SCHEMA,
        "experiment_id": experiment_id,
        "branch_id": branch["branch_id"],
        "branch": branch["branch"],
        "bound_commit_id": bound,
        "read_only": True,
        "config_summary": {
            "experiment_identity": experiment["identity"],
            "prepared_fingerprint": experiment["prepared_fingerprint"],
            "metadata": _plain(metadata),
            "experiment_created_at": experiment["created_at"],
            "branch_version": bound_version,
            "filters": {
                "setting": setting,
                "channel": channel,
                "kind": kind,
                "device": device,
                "time_start_s": time_start_s,
                "time_end_s": time_end_s,
                "info_start_s": info_start_s,
                "info_end_s": info_end_s,
            },
        },
        "provenance": provenance,
        "unit_convention": {
            "default": "raw",
            "record": "raw or declared engineering unit (V/A/normalized_quadrature)",
            "moment": "raw",
            "window": "declared engineering unit (V/A/normalized_quadrature)",
            "target_units": dict(target_units),
            "note": "后端数值按各字段声明的 unit 输出；dB 等换算由前端派生，不在导出中伪造单位。",
        },
        "row_count": len(exported_rows),
        "rows": exported_rows,
        "invalid_values": invalid,
    }
    if waveform_payload is not None:
        payload["waveform_blocks"] = _plain(waveform_payload["blocks"])
        payload["waveform_count"] = int(waveform_payload["count"])
        payload["waveforms_truncated"] = bool(waveform_payload.get("truncated", False))
    payload["checksum"] = {
        "algorithm": "sha256",
        "value": export_checksum(payload),
        "excludes": ["checksum"],
    }
    return payload


def export_to_csv(payload: Mapping[str, Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "commit_id",
            "row_index",
            "setting",
            "kind",
            "channel",
            "slot",
            "start_slot",
            "end_slot",
            "valid",
            "reason",
            "target_names",
            "value",
            "mean",
            "covariance",
            "unit",
            "dimension",
            "axis",
            "device",
            "available_s",
            "waveform_codes",
        ]
    )
    for row in payload.get("rows", []):
        if row["kind"] == "record":
            value = row["value"]
            value_text = json.dumps(value, ensure_ascii=False) if value is not None else ""
            writer.writerow(
                [
                    row["commit_id"],
                    row["row_index"],
                    row["setting"],
                    row["kind"],
                    row["channel"],
                    row.get("slot"),
                    "",
                    "",
                    row.get("valid"),
                    row.get("reason") or "",
                    "",
                    value_text,
                    "",
                    "",
                    row.get("unit", "raw"),
                    row.get("dimension") or "",
                    row.get("axis") or "",
                    row.get("device") or "",
                    row.get("available_s") if row.get("available_s") is not None else "",
                    "",
                ]
            )
        elif row["kind"] == "window":
            value = row.get("value")
            writer.writerow(
                [
                    row["commit_id"],
                    row["row_index"],
                    row["setting"],
                    row["kind"],
                    row["channel"],
                    row.get("slot"),
                    "",
                    "",
                    row.get("valid"),
                    row.get("reason") or "",
                    row.get("window_name") or "",
                    json.dumps(value, ensure_ascii=False) if value is not None else "",
                    "",
                    "",
                    row.get("unit", "normalized_quadrature"),
                    row.get("dimension") or "quadrature",
                    row.get("axis") or "window",
                    row.get("device") or "",
                    "",
                    "",
                ]
            )
        else:
            writer.writerow(
                [
                    row["commit_id"],
                    row["row_index"],
                    row["setting"],
                    row["kind"],
                    row["channel"],
                    "",
                    row.get("start_slot"),
                    row.get("end_slot"),
                    row.get("valid"),
                    row.get("reason") or "",
                    json.dumps(row.get("target_names", []), ensure_ascii=False),
                    "",
                    json.dumps(row.get("mean"), ensure_ascii=False)
                    if row.get("mean") is not None
                    else "",
                    json.dumps(row.get("covariance"), ensure_ascii=False)
                    if row.get("covariance") is not None
                    else "",
                    row.get("unit", "raw"),
                    row.get("dimension") or "",
                    row.get("axis") or "",
                    row.get("device") or "",
                    "",
                    "",
                ]
            )
    for block in payload.get("waveform_blocks", []) or []:
        block_payload = block.get("payload", {})
        samples = block_payload.get("samples", {})
        writer.writerow(
            [
                block.get("commit_id", payload.get("bound_commit_id", "")),
                "",
                block.get("setting", ""),
                "waveform",
                f"{block.get('detector', '')}.waveform",
                block.get("slot"),
                "",
                "",
                bool(block_payload.get("valid", False)),
                ",".join(block_payload.get("reasons", []) or []),
                block.get("block_id", ""),
                json.dumps(samples.get("reconstructed_v", []), ensure_ascii=False),
                "",
                "",
                block_payload.get("unit", ""),
                "waveform",
                "time",
                block.get("detector", ""),
                block_payload.get("delivered_s", ""),
                json.dumps(samples.get("codes", []), ensure_ascii=False),
            ]
        )
    return buffer.getvalue()


ANALYSIS_EXPORT_SCHEMA = "analysis_report_export_v1"
ANALYSIS_EXPORT_CSV_HEADER = (
    "detector,setting,repeat,slot,source_commit_id,source_block_id,window,"
    "start_s,stop_s,unit,original,original_valid,original_reason,"
    "new,new_valid,new_reason,difference,difference_reason,quantized,"
    "exact_analog,calibration_version"
)


def export_analysis_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Wrap an offline analysis report into a standalone, checksummed export.

    The report already carries its locked source commit and a recompute request;
    this export adds the schema and checksum without touching the parent
    experiment or the experiment database schema.
    """
    if not isinstance(report, Mapping):
        raise ExportError("invalid_report", "分析报告必须是对象")
    for required in ("version", "source", "rows", "recompute_request"):
        if required not in report:
            raise ExportError("invalid_report", f"分析报告缺少 {required}")
    source = report.get("source")
    if not isinstance(source, Mapping):
        raise ExportError("invalid_report", "分析报告 source 必须是对象")
    body = {
        "schema": ANALYSIS_EXPORT_SCHEMA,
        "read_only": True,
        "report": _plain(dict(report)),
        "source_commit_id": source.get("commit_id"),
        "experiment_id": source.get("experiment_id"),
        "branch": source.get("branch"),
        "recompute_request": _plain(report.get("recompute_request")),
        "compatibility": assess_report_compatibility(report),
    }
    body["checksum"] = {
        "algorithm": "sha256",
        "value": export_checksum(body),
    }
    return body


def analysis_report_to_csv(report: Mapping[str, Any]) -> str:
    """CSV rows with unit, timing, source identity and validity per window."""

    if not isinstance(report, Mapping) or not isinstance(report.get("rows"), (list, tuple)):
        raise ExportError("invalid_report", "分析报告缺少 rows")
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")

    def cell(value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, bool):
            return "true" if value else "false"
        return value

    header = ANALYSIS_EXPORT_CSV_HEADER.split(",")
    writer.writerow(header)
    for row in report.get("rows", []) or []:
        source = row.get("source", {}) if isinstance(row, Mapping) else {}
        for item in row.get("windows", []) if isinstance(row, Mapping) else []:
            writer.writerow(
                [
                    cell(v)
                    for v in (
                        row.get("detector"),
                        row.get("setting"),
                        row.get("repeat"),
                        row.get("slot"),
                        source.get("commit_id"),
                        source.get("block_id"),
                        item.get("name"),
                        item.get("start_s"),
                        item.get("stop_s"),
                        item.get("unit"),
                        item.get("original"),
                        item.get("original_valid"),
                        item.get("original_reason"),
                        item.get("new"),
                        item.get("new_valid"),
                        item.get("new_reason"),
                        item.get("difference"),
                        item.get("difference_reason"),
                        item.get("quantized"),
                        item.get("exact_analog"),
                        item.get("calibration_version"),
                    )
                ]
            )
    return buffer.getvalue()


# -- P7 comparison ---------------------------------------------------------
COMPARISON_VERSION = "comparison_v1"


def _surface_reason(left: Mapping[str, Any], right: Mapping[str, Any]) -> str | None:
    """Return a reason when the two sides cannot be subtracted pointwise."""
    left_unit = left.get("unit")
    right_unit = right.get("unit")
    if not left_unit or not right_unit:
        return "unit_missing"
    if left_unit != right_unit:
        return "unit_mismatch"
    left_cal = left.get("calibration_version")
    right_cal = right.get("calibration_version")
    if not left_cal or not right_cal:
        return "calibration_missing"
    if left_cal != right_cal:
        return "calibration_mismatch"
    left_plane = left.get("reference_plane")
    right_plane = right.get("reference_plane")
    if not left_plane or not right_plane:
        return "reference_plane_missing"
    if left_plane != right_plane:
        return "reference_plane_mismatch"
    return None


def _flatten_config(value: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(value, Mapping):
        for key in sorted(value, key=str):
            path = f"{prefix}.{key}" if prefix else str(key)
            out.update(_flatten_config(value[key], path))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            out.update(_flatten_config(item, f"{prefix}[{index}]"))
    else:
        out[prefix] = _plain(value)
    return out


def _config_diff(
    left: Mapping[str, Any] | None, right: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    left_flat = _flatten_config(dict(left or {}))
    right_flat = _flatten_config(dict(right or {}))
    paths = sorted(set(left_flat) | set(right_flat))
    return [
        {
            "path": path,
            "left": left_flat.get(path),
            "right": right_flat.get(path),
            "changed": left_flat.get(path) != right_flat.get(path),
        }
        for path in paths
    ]


def _side_stats(rows: list[dict[str, Any]], side: str) -> dict[str, Any]:
    values: list[float] = []
    invalid = 0
    reasons: dict[str, int] = {}
    for row in rows:
        item = row[side]
        if item.get("valid") and isinstance(item.get("value"), (int, float)):
            values.append(float(item["value"]))
        else:
            invalid += 1
            reason = str(item.get("reason") or "invalid")
            reasons[reason] = reasons.get(reason, 0) + 1
    mean = sum(values) / len(values) if values else None
    std = (
        math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))
        if values and mean is not None
        else None
    )
    return {
        "rows": len(rows),
        "valid": len(values),
        "invalid": invalid,
        "invalid_reasons": reasons,
        "mean": mean,
        "std": std,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
    }


def _pair_from_rows(
    row: Mapping[str, Any],
    *,
    paired: bool,
    unpaired_reason: str,
) -> tuple[float | None, str | None]:
    if not paired:
        return None, unpaired_reason
    left = row["left"]
    right = row["right"]
    if not left.get("valid") or left.get("value") is None:
        return None, str(left.get("reason") or "left_invalid")
    if not right.get("valid") or right.get("value") is None:
        return None, str(right.get("reason") or "right_invalid")
    surface = _surface_reason(left, right)
    if surface is not None:
        return None, surface
    return float(right["value"]) - float(left["value"]), None


def _first_divergence(
    rows: list[dict[str, Any]], slot_period_s: float | None
) -> dict[str, Any] | None:
    for row in rows:
        left = row["left"]
        right = row["right"]
        lval = left.get("value") if left.get("valid") else None
        rval = right.get("value") if right.get("valid") else None
        differs = bool(left.get("valid")) != bool(right.get("valid"))
        if not differs and lval is not None and rval is not None:
            differs = not math.isclose(float(lval), float(rval), rel_tol=1e-12, abs_tol=1e-15)
        if not differs and lval is None and rval is None:
            differs = (left.get("reason") or None) != (right.get("reason") or None)
        if differs:
            slot = int(row.get("slot") or 0)
            window = row.get("window") or {}
            return {
                "slot": slot,
                "channel": row.get("channel"),
                "window": window.get("name"),
                "window_start_s": window.get("start_s"),
                "window_stop_s": window.get("stop_s"),
                "time_s": slot * slot_period_s if slot_period_s else None,
                "left": lval,
                "right": rval,
                "left_valid": bool(left.get("valid")),
                "right_valid": bool(right.get("valid")),
                "reason": (
                    "value_differs"
                    if lval is not None and rval is not None
                    else "validity_differs"
                ),
            }
    return None


def build_comparison_from_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    left_config: Mapping[str, Any] | None,
    right_config: Mapping[str, Any] | None,
    pairing: Mapping[str, Any] | None,
    fallback_position: Mapping[str, Any] | None = None,
    first_affected: Mapping[str, Any] | None = None,
    slot_period_s: float | None = None,
) -> dict[str, Any]:
    """Align two sides on (setting, repeat, channel, slot, window identity).

    The caller supplies rows that already carry ``left``/``right`` payloads.
    Unpaired trajectories never receive pointwise differences, and reference
    surfaces (unit, calibration version, reference plane) must match before a
    difference is admitted.
    """
    pairing_info = dict(pairing or {})
    unpaired_reason = str(
        pairing_info.get("reason") or pairing_info.get("unpaired_reason") or "unpaired"
    )
    paired = bool(pairing_info.get("paired")) if "paired" in pairing_info else True
    if pairing_info.get("random_policy") == "independent":
        paired = False
        unpaired_reason = "independent_random_policy"
    if pairing_info.get("grid_changed"):
        paired = False
        unpaired_reason = "grid_changed_no_shared_noise_process"
    out_rows: list[dict[str, Any]] = []
    for raw in rows:
        row = dict(raw)
        left = dict(row.get("left") or {})
        right = dict(row.get("right") or {})
        row["left"] = left
        row["right"] = right
        row["paired"] = paired
        row["pairing_reason"] = pairing_info.get("reason")
        diff, diff_reason = _pair_from_rows(
            row, paired=paired, unpaired_reason=unpaired_reason
        )
        row["difference"] = diff
        row["difference_reason"] = diff_reason
        out_rows.append(row)
    left_stats = _side_stats(out_rows, "left")
    right_stats = _side_stats(out_rows, "right")
    diffs = [float(r["difference"]) for r in out_rows if r["difference"] is not None]
    paired_rows = sum(1 for r in out_rows if r["paired"])
    paired_valid = sum(
        1
        for r in out_rows
        if r["left"].get("valid") and r["right"].get("valid")
    )
    mean_diff = sum(diffs) / len(diffs) if diffs else None
    summary = {
        "rows": len(out_rows),
        "paired_rows": paired_rows,
        "unpaired_rows": len(out_rows) - paired_rows,
        "paired_valid": paired_valid,
        "left": left_stats,
        "right": right_stats,
        "mean_difference": mean_diff,
        "max_abs_difference": max(abs(d) for d in diffs) if diffs else None,
        "first_divergence": _first_divergence(out_rows, slot_period_s),
        "first_affected": dict(first_affected) if first_affected else None,
        "fallback_position": dict(fallback_position or {}),
        "note": (
            "两侧配对，差值按右减左计算；参考面或标定不一致时不计算差值"
            if paired
            else "两侧配对依据不足（独立轨迹或网格不同）：仅分别显示两侧统计，不计算逐样本差值"
        ),
    }
    return {
        "version": COMPARISON_VERSION,
        "paired": paired,
        "pairing": pairing_info,
        "left": {
            "config": _plain(dict(left_config or {})),
            "stats": left_stats,
        },
        "right": {
            "config": _plain(dict(right_config or {})),
            "stats": right_stats,
        },
        "config_diff": _config_diff(left_config, right_config),
        "rows": out_rows,
        "summary": summary,
    }


def _report_rows_for_comparison(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_source = report.get("source")
    source = cast(Mapping[str, Any], raw_source) if isinstance(raw_source, Mapping) else {}
    rows: list[dict[str, Any]] = []
    for row in report.get("rows", []) or []:
        if not isinstance(row, Mapping):
            continue
        setting = row.get("setting", source.get("setting"))
        repeat = int(row.get("repeat", source.get("repeat", 0)) or 0)
        channel = row.get("detector", source.get("detector"))
        slot = int(row.get("slot", 0) or 0)
        raw_row_source = row.get("source")
        row_source: Mapping[str, Any] = (
            cast(Mapping[str, Any], raw_row_source)
            if isinstance(raw_row_source, Mapping)
            else {}
        )
        for item in row.get("windows", []) or []:
            if not isinstance(item, Mapping):
                continue
            raw_original_window = item.get("original_window")
            original_window: Mapping[str, Any] = (
                cast(Mapping[str, Any], raw_original_window)
                if isinstance(raw_original_window, Mapping)
                else {}
            )
            left = {
                "value": item.get("original"),
                "valid": bool(item.get("original_valid")),
                "reason": item.get("original_reason"),
                "unit": original_window.get("unit") if original_window else item.get("unit"),
                "calibration_version": original_window.get("calibration_version")
                if original_window
                else item.get("calibration_version"),
                "reference_plane": original_window.get("reference_plane")
                if original_window
                else item.get("reference_plane"),
                "commit_id": original_window.get("source_commit_id")
                or row_source.get("commit_id"),
                "window": dict(original_window) if original_window else None,
            }
            right = {
                "value": item.get("new"),
                "valid": bool(item.get("new_valid")),
                "reason": item.get("new_reason"),
                "unit": item.get("unit"),
                "calibration_version": item.get("calibration_version")
                or row.get("calibration_version"),
                "reference_plane": item.get("reference_plane"),
                "commit_id": row_source.get("commit_id") or source.get("commit_id"),
                "window": {
                    "name": item.get("name"),
                    "start_s": item.get("start_s"),
                    "stop_s": item.get("stop_s"),
                    "unit": item.get("unit"),
                    "calibration_version": item.get("calibration_version"),
                    "reference_plane": item.get("reference_plane"),
                    "window_source_device": item.get("window_source_device")
                    if item.get("window_source_device") is not None
                    else original_window.get("window_source_device"),
                },
            }
            window_identity = {
                "name": item.get("name"),
                "window_source_device": item.get("window_source_device"),
                "relative_start_s": item.get("relative_start_s"),
                "relative_stop_s": item.get("relative_stop_s"),
                "start_s": item.get("start_s"),
                "stop_s": item.get("stop_s"),
            }
            rows.append(
                {
                    "key": {
                        "setting": setting,
                        "repeat": repeat,
                        "channel": channel,
                        "slot": slot,
                        "window": item.get("name"),
                        "relative_start_s": item.get("relative_start_s"),
                        "relative_stop_s": item.get("relative_stop_s"),
                    },
                    "setting": setting,
                    "repeat": repeat,
                    "channel": channel,
                    "slot": slot,
                    "window": window_identity,
                    "left": left,
                    "right": right,
                }
            )
    return rows


def _report_configs(report: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_source = report.get("source")
    source = cast(Mapping[str, Any], raw_source) if isinstance(raw_source, Mapping) else {}
    raw_recompute = report.get("recompute")
    recompute = (
        cast(Mapping[str, Any], raw_recompute)
        if isinstance(raw_recompute, Mapping)
        else {}
    )
    windows = report.get("windows") or []
    first_windows: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for row in report.get("rows", []) or []:
        for item in (row.get("windows") or []) if isinstance(row, Mapping) else []:
            original = item.get("original_window") if isinstance(item, Mapping) else None
            if not isinstance(original, Mapping):
                continue
            signature = (
                original.get("name"),
                original.get("start_s"),
                original.get("stop_s"),
                original.get("unit"),
                original.get("calibration_version"),
                original.get("reference_plane"),
                original.get("window_source_device"),
            )
            if signature in seen:
                continue
            seen.add(signature)
            first_windows.append(
                {
                    "name": original.get("name"),
                    "start_s": original.get("start_s"),
                    "stop_s": original.get("stop_s"),
                    "unit": original.get("unit"),
                    "calibration_version": original.get("calibration_version"),
                    "reference_plane": original.get("reference_plane"),
                    "window_source_device": original.get("window_source_device"),
                }
            )
    common = {
        "experiment_id": source.get("experiment_id"),
        "branch": source.get("branch"),
        "commit_id": source.get("commit_id"),
        "setting": source.get("setting"),
        "repeat": source.get("repeat"),
        "detector": source.get("detector"),
        "slot_range": [source.get("slot_start"), source.get("slot_stop")],
        "prepared_fingerprint": source.get("prepared_fingerprint"),
        "engineering_identity": source.get("engineering_identity"),
        "calibration_version": source.get("calibration_version"),
    }
    left_config = dict(common)
    left_config["windows"] = first_windows
    right_config = dict(common)
    right_config["windows"] = [
        {
            "name": w.get("name"),
            "start_s": w.get("start_s"),
            "stop_s": w.get("stop_s"),
            "integration": w.get("integration"),
            "window_source_device": w.get("window_source_device"),
        }
        for w in windows
        if isinstance(w, Mapping)
    ]
    right_config["clock"] = source.get("clock")
    if recompute:
        right_config["change_summary"] = recompute.get("change_summary")
        right_config["operation"] = recompute.get("operation")
        right_config["history_start_slot"] = recompute.get("history_start_slot")
        right_config["effective_from_slot"] = recompute.get("effective_from_slot")
        right_config["recomputed_from_slot"] = recompute.get("recomputed_from_slot")
        right_config["model_effective_slot"] = recompute.get("model_effective_slot")
        right_config["slot_range"] = recompute.get("slot_range")
        right_config["reset_history"] = recompute.get("reset_history")
        right_config["grid_changed"] = recompute.get("grid_changed")
    return left_config, right_config


def _report_fallback_position(report: Mapping[str, Any]) -> dict[str, Any]:
    recompute = report.get("recompute") if isinstance(report.get("recompute"), Mapping) else {}
    if not recompute:
        return {
            "execution": "offline_analysis",
            "fallback_reason": None,
            "note": "只读离线分析，无物理计算与回退位置",
        }
    return {
        "preview_kind": recompute.get("preview_kind"),
        "execution": recompute.get("execution"),
        "category": recompute.get("category"),
        "operation": recompute.get("operation"),
        "effective_from_slot": recompute.get("effective_from_slot"),
        "recomputed_from_slot": recompute.get("recomputed_from_slot"),
        "history_start_slot": recompute.get("history_start_slot"),
        "model_effective_slot": recompute.get("model_effective_slot"),
        "slot_range": recompute.get("slot_range"),
        "selection_range": recompute.get("selection_range"),
        "first_affected_slot": recompute.get("first_affected_slot"),
        "first_actual_difference": recompute.get("first_actual_difference"),
        "first_different_phase_slot": recompute.get("first_different_phase_slot"),
        "first_optical_difference_slot": recompute.get("first_optical_difference_slot"),
        "first_control_issuance_slot": (
            recompute.get("first_actual_difference", {}).get("first_control_issuance_slot")
            if isinstance(recompute.get("first_actual_difference"), Mapping)
            else None
        ),
        "first_control_target_slot": (
            recompute.get("first_actual_difference", {}).get("first_control_target_slot")
            if isinstance(recompute.get("first_actual_difference"), Mapping)
            else None
        ),
        "first_affected_control_target": recompute.get(
            "first_affected_control_target"
        ),
        "response_history": recompute.get("response_history"),
        "output_range": recompute.get("output_range"),
        "actual_compute_range": recompute.get("actual_compute_range"),
        "display_range": recompute.get("display_range"),
        "new_experiment_id": recompute.get("new_experiment_id"),
        "derived_experiment": recompute.get("derived_experiment"),
        "branch": recompute.get("branch"),
        "checkpoint_used": recompute.get("checkpoint_used"),
        "checkpoint_candidate_slot": recompute.get("checkpoint_candidate_slot"),
        "compatible_checkpoint": recompute.get("compatible_checkpoint"),
        "replayed_prefix_slots": recompute.get("replayed_prefix_slots"),
        "truly_reused_slots": recompute.get("truly_reused_slots"),
        "cached_hit_slots": recompute.get("cached_hit_slots"),
        "new_model_slots": recompute.get("new_model_slots"),
        "total_computed_slots": recompute.get("total_computed_slots"),
        "fallback_reason": recompute.get("fallback_reason"),
        "grid_changed": bool(recompute.get("grid_changed", False)),
        "effective_change": recompute.get("effective_change", True),
        "feedback_resimulation": bool(recompute.get("feedback_resimulation", False)),
    }


def compare_report(
    report: Mapping[str, Any],
    *,
    left_config: Mapping[str, Any] | None = None,
    right_config: Mapping[str, Any] | None = None,
    first_affected: Mapping[str, Any] | None = None,
    slot_period_s: float | None = None,
) -> dict[str, Any]:
    """Build the side-by-side comparison view of one analysis/recompute report."""
    raw_source = report.get("source")
    source = cast(Mapping[str, Any], raw_source) if isinstance(raw_source, Mapping) else {}
    raw_recompute = report.get("recompute")
    recompute = (
        cast(Mapping[str, Any], raw_recompute)
        if isinstance(raw_recompute, Mapping)
        else {}
    )
    pairing = report.get("pairing")
    if not isinstance(pairing, Mapping):
        rec_pairing = recompute.get("pairing")
        pairing = rec_pairing if isinstance(rec_pairing, Mapping) else None
    if not isinstance(pairing, Mapping):
        pairing = (
            {"paired": True, "reason": "fixed_raw_waveform_reextraction"}
            if not recompute
            else {"paired": True}
        )
    default_left, default_right = _report_configs(report)
    fallback = _report_fallback_position(report)
    affected = first_affected
    if affected is None and recompute:
        slot = (
            recompute.get("model_effective_slot")
            if recompute.get("model_effective_slot") is not None
            else (recompute.get("history_start_slot"))
        )
        if slot is not None:
            affected = {
                "slot": int(slot),
                "event": None,
                "time_s": (
                    int(slot) * float(slot_period_s)
                    if slot_period_s is not None
                    else None
                ),
                "source": "recompute_metadata",
            }
    period = slot_period_s
    if period is None:
        try:
            period = float(cast(Any, source.get("slot_period_s")))
        except (TypeError, ValueError):
            period = None
    return build_comparison_from_rows(
        _report_rows_for_comparison(report),
        left_config=left_config or default_left,
        right_config=right_config or default_right,
        pairing=pairing,
        fallback_position=fallback,
        first_affected=affected,
        slot_period_s=period,
    )


def _all_result_rows(
    store: ExperimentStore,
    experiment_id: str,
    branch_id: str,
    *,
    commit_id: str | None,
    channel: str | None,
    start_slot: int | None,
    end_slot: int | None,
    kind: str | None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(500):
        page = store.query_results(
            experiment_id,
            branch_id,
            commit_id=commit_id,
            channel=channel,
            start_slot=start_slot,
            end_slot=end_slot,
            limit=1000,
            cursor=cursor,
            kind=kind,
        )
        rows.extend(page.get("rows", []))
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    return rows


def _branch_rows_for_comparison(
    rows: Sequence[Mapping[str, Any]], side: str, channel_filter: str | None = None
) -> dict[tuple[Any, ...], dict[str, Any]]:
    out: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        payload = row.get("payload") or {}
        if not isinstance(payload, Mapping):
            continue
        kind = row.get("kind")
        if kind == "window":
            detector = payload.get("detector", row.get("channel"))
            port = payload.get("port")
            slot = int(row.get("slot", 0) or 0)
            setting = row.get("setting")
            repeat = int(payload.get("repeat", 0) or 0)
            try:
                start_s = float(cast(Any, payload.get("start_s")))
                stop_s = float(cast(Any, payload.get("stop_s")))
            except (TypeError, ValueError):
                continue
            window_name = payload.get("name")
            valid = bool(payload.get("valid"))
            value = payload.get("value") if valid else None
            reason = payload.get("reason")
            unit = payload.get("unit")
            calibration = payload.get("calibration_version")
            plane = payload.get("reference_plane")
        elif kind == "record":
            detector = payload.get("instance", row.get("channel"))
            port = payload.get("port") or row.get("port")
            slot = int(payload.get("slot", row.get("slot", 0)) or 0)
            setting = row.get("setting")
            repeat = int(payload.get("repeat", 0) or 0)
            start_s = 0.0
            stop_s = 0.0
            window_name = f"record:{payload.get('op', 'record')}"
            raw_unit = payload.get("unit")
            unit = raw_unit if raw_unit is not None else "raw"
            calibration = payload.get("calibration_version") or (
                None if raw_unit is not None else "raw-ideal"
            )
            plane = payload.get("reference_plane") or (
                None if raw_unit is not None else "ideal_readout"
            )
            raw_value = payload.get("value")
            valid = not isinstance(raw_value, bool) and isinstance(raw_value, (int, float))
            value = float(cast(Any, raw_value)) if valid else None
            reason = payload.get("reason") if not valid else None
        else:
            continue
        if channel_filter:
            channel_text = str(row.get("channel") or "")
            if (
                str(detector) != channel_filter
                and channel_text != channel_filter
                and not channel_text.startswith(f"{channel_filter}.")
            ):
                continue
        key = (
            setting,
            repeat,
            detector,
            port,
            slot,
            window_name,
            round(start_s, 18),
            round(stop_s, 18),
        )
        # Later commits override earlier prefix rows for the same logical row.
        out[key] = {
            "value": value,
            "valid": valid,
            "reason": reason,
            "unit": unit,
            "calibration_version": calibration,
            "reference_plane": plane,
            "commit_id": row.get("commit_id"),
            "side": side,
            "kind": kind,
            "window": {
                "name": window_name,
                "start_s": start_s,
                "stop_s": stop_s,
                "unit": unit,
                "calibration_version": calibration,
                "reference_plane": plane,
            },
        }
    return out


def compare_branch_results(
    store: ExperimentStore,
    experiment_id: str,
    *,
    left_branch: str,
    right_branch: str,
    left_commit_id: str | None = None,
    right_commit_id: str | None = None,
    channel: str | None = None,
    start_slot: int | None = None,
    end_slot: int | None = None,
    pairing: Mapping[str, Any] | None = None,
    fallback_position: Mapping[str, Any] | None = None,
    slot_period_s: float | None = None,
) -> dict[str, Any]:
    """Compare persisted window results of two branches at fixed commits."""
    left = store.get_branch(left_branch, experiment_id)
    right = store.get_branch(right_branch, experiment_id)
    left_rows = _branch_rows_for_comparison(
        _all_result_rows(
            store,
            experiment_id,
            left["branch_id"],
            commit_id=left_commit_id,
            channel=None,
            start_slot=start_slot,
            end_slot=end_slot,
            kind=None,
        ),
        "left",
        channel,
    )
    right_rows = _branch_rows_for_comparison(
        _all_result_rows(
            store,
            experiment_id,
            right["branch_id"],
            commit_id=right_commit_id,
            channel=None,
            start_slot=start_slot,
            end_slot=end_slot,
            kind=None,
        ),
        "right",
        channel,
    )
    keys = sorted(
        set(left_rows) | set(right_rows),
        key=lambda k: (
            str(k[0]),
            int(k[1] or 0),
            str(k[2]),
            str(k[3] if k[3] is not None else ""),
            int(k[4] or 0),
            str(k[5]),
            float(k[6]),
            float(k[7]),
        ),
    )
    paired_rows: list[dict[str, Any]] = []
    for key in keys:
        setting, repeat, detector, port, slot, window_name, start_s, stop_s = key
        left_item = left_rows.get(key) or {
            "value": None,
            "valid": False,
            "reason": "missing_left",
            "unit": None,
            "calibration_version": None,
            "reference_plane": None,
            "commit_id": None,
            "window": {
                "name": window_name,
                "start_s": start_s,
                "stop_s": stop_s,
            },
        }
        right_item = right_rows.get(key) or {
            "value": None,
            "valid": False,
            "reason": "missing_right",
            "unit": None,
            "calibration_version": None,
            "reference_plane": None,
            "commit_id": None,
            "window": {
                "name": window_name,
                "start_s": start_s,
                "stop_s": stop_s,
            },
        }
        paired_rows.append(
            {
                "key": {
                    "setting": setting,
                    "repeat": repeat,
                    "channel": detector,
                    "port": port,
                    "slot": slot,
                    "window": window_name,
                    "start_s": start_s,
                    "stop_s": stop_s,
                },
                "setting": setting,
                "repeat": repeat,
                "channel": detector,
                "port": port,
                "slot": slot,
                "window": {
                    "name": window_name,
                    "start_s": start_s,
                    "stop_s": stop_s,
                    "unit": left_item.get("unit") or right_item.get("unit"),
                },
                "left": left_item,
                "right": right_item,
            }
        )
    # Determine pairing from branch metadata unless explicitly overridden.
    right_meta = right.get("metadata") or {}
    left_meta = left.get("metadata") or {}
    random_policy = right_meta.get("random_policy")
    if pairing is None:
        if random_policy == "independent":
            pairing = {
                "paired": False,
                "reason": "independent_random_policy",
                "random_policy": "independent",
            }
        elif random_policy in {"same", "paired"}:
            pairing = {
                "paired": True,
                "reason": "same_underlying_random_process_until_policy_change",
                "random_policy": random_policy,
            }
        else:
            pairing = {"paired": True, "reason": "same_commit_branch_history"}
    if fallback_position is None:
        fork_commit = right.get("fork_commit_id") or right_meta.get("parent_commit_id")
        fallback_position = {
            "execution": "branch_compare",
            "fork_commit_id": fork_commit,
            "fork_branch": left.get("branch"),
            "right_branch": right.get("branch"),
            "fallback_reason": right_meta.get("fallback_reason"),
            "checkpoint_slot": right_meta.get("checkpoint_slot"),
            "history_start_slot": right_meta.get("history_start_slot"),
            "model_effective_slot": right_meta.get("model_effective_slot"),
            "first_affected_slot": right_meta.get("first_affected_slot"),
            "recomputed_from_slot": right_meta.get("recomputed_from_slot"),
            "replayed_prefix_slots": right_meta.get("replayed_prefix_slots"),
            "truly_reused_slots": right_meta.get("truly_reused_slots"),
        }
    left_config = {
        "experiment_id": experiment_id,
        "branch": left.get("branch"),
        "branch_id": left.get("branch_id"),
        "commit_id": left.get("commit_id"),
        "version": left.get("version"),
        "fork_commit_id": left.get("fork_commit_id"),
        "policy": left_meta.get("policy"),
        "policy_version": left_meta.get("policy_version"),
        "random_policy": left_meta.get("random_policy"),
    }
    right_config = {
        "experiment_id": experiment_id,
        "branch": right.get("branch"),
        "branch_id": right.get("branch_id"),
        "commit_id": right.get("commit_id"),
        "version": right.get("version"),
        "fork_commit_id": right.get("fork_commit_id"),
        "policy": right_meta.get("policy"),
        "policy_version": right_meta.get("policy_version"),
        "random_policy": right_meta.get("random_policy"),
    }
    affected = None
    if right_meta.get("first_affected_slot") is not None:
        slot = int(right_meta["first_affected_slot"])
        affected = {
            "slot": slot,
            "event": right_meta.get("first_affected_event"),
            "time_s": slot * slot_period_s if slot_period_s is not None else None,
            "source": "branch_metadata",
        }
    comparison = build_comparison_from_rows(
        paired_rows,
        left_config=left_config,
        right_config=right_config,
        pairing=pairing,
        fallback_position=fallback_position,
        first_affected=affected,
        slot_period_s=slot_period_s,
    )
    comparison["left"]["branch"] = left.get("branch")
    comparison["right"]["branch"] = right.get("branch")
    return comparison
