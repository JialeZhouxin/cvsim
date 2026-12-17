"""Read-only experiment export at a fixed commit upper bound."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from collections.abc import Mapping
from typing import Any

from cvsim.lab.experiment_store import ExperimentStore, StoreError

__all__ = [
    "EXPORT_SCHEMA",
    "ExportError",
    "export_branch",
    "export_checksum",
    "export_to_csv",
    "format_export_rows",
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
        if isinstance(raw_value, Mapping) and {"re", "im"} <= set(raw_value):
            base.update(
                {
                    "kind": "record",
                    "slot": payload.get("slot"),
                    "value_type": "complex",
                    "value": {
                        "re": float(raw_value["re"]),
                        "im": float(raw_value["im"]),
                    },
                    "valid": True,
                    "reason": None,
                }
            )
        else:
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
            "filters": {"setting": setting, "channel": channel},
        },
        "provenance": provenance,
        "unit_convention": {
            "default": "raw",
            "record": "raw",
            "moment": "raw",
            "target_units": dict(target_units),
            "note": "后端数值按 raw 约定输出；dB 等换算由前端派生，不在导出中伪造单位。",
        },
        "row_count": len(exported_rows),
        "rows": exported_rows,
        "invalid_values": invalid,
    }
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
                ]
            )
    return buffer.getvalue()
