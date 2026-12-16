"""HTTP routes for the P3A free optical network workbench."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse

from cvsim.lab import network_jobs
from cvsim.lab.network_jobs import (
    MAX_PAGE_SIZE,
    JobBusyError,
    JobLookupError,
)
from cvsim.lab.network_run import (
    RUN_LIMITS,
    NetworkRunError,
    prepare_run,
    summarize_prepared,
)
from cvsim.tdm.catalog import (
    DEFAULT_BASIS,
    DEFAULT_CLOCK_PERIOD_S,
    device_catalog,
)
from cvsim.tdm.network_io import SCHEMA, diagnostic

router = APIRouter(prefix="/network", tags=["network"])
_BODY = Body(...)


def _diag(
    code: str,
    message: str,
    *,
    instance: str | None = None,
    port: str | None = None,
    connection_id: str | None = None,
    path: str | None = None,
    slot_range: list[int] | None = None,
) -> dict[str, Any]:
    return diagnostic(
        code,
        message,
        instance=instance,
        port=port,
        connection_id=connection_id,
        path=path,
        slot_range=slot_range,
    )


def _error_detail(
    code: str,
    message: str,
    *,
    diagnostics: Any = (),
    suggestion: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    diags = [dict(item) for item in (diagnostics or ())]
    if not diags:
        diags = [_diag(code, message)]
    return {
        "code": code,
        "message": message,
        "diagnostics": diags,
        "suggestion": suggestion,
        "details": dict(details or {}),
    }


def _http_error(status_code: int, payload: dict[str, Any]) -> HTTPException:
    return HTTPException(status_code=status_code, detail=payload)


def _raise_run_error(exc: NetworkRunError) -> HTTPException:
    return _http_error(
        422,
        _error_detail(
            exc.code,
            exc.message,
            diagnostics=exc.diagnostics,
            suggestion=exc.suggestion,
            details=exc.details,
        ),
    )


def _raise_lookup_error(exc: JobLookupError) -> HTTPException:
    return _http_error(
        404,
        _error_detail(
            exc.code,
            exc.message,
            diagnostics=exc.diagnostics,
            suggestion=exc.suggestion,
            details=exc.details,
        ),
    )


_INT_QUERY_RE = re.compile(r"[+-]?\d+")


def _parse_int_query(raw: str | None, field: str) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not _INT_QUERY_RE.fullmatch(text):
        message = f"{field} 必须是整数"
        diag = _diag("invalid_result_query", message, path="query")
        raise _http_error(
            422,
            _error_detail(
                "invalid_result_query", message, diagnostics=(diag,)
            ),
        )
    return int(text)


def _request_parts(body: Any) -> tuple[Any, Mapping[str, Any] | None]:
    if not isinstance(body, Mapping) or "design" not in body:
        diag = _diag(
            "invalid_request",
            "请求体必须是包含 design 字段的 JSON 对象",
            path="body",
        )
        raise _http_error(
            422,
            _error_detail(
                "invalid_request", diag["message"], diagnostics=(diag,)
            ),
        )
    settings = body.get("settings")
    if settings is not None and not isinstance(settings, Mapping):
        diag = _diag("invalid_settings", "settings 必须是对象", path="settings")
        raise _http_error(
            422,
            _error_detail("invalid_settings", diag["message"], diagnostics=(diag,)),
        )
    return body["design"], settings


@router.get("/schema")
def network_schema() -> dict[str, Any]:
    catalog = device_catalog()
    return {
        "schema": SCHEMA,
        "library_version": catalog["library_version"],
        "clock_period_s": DEFAULT_CLOCK_PERIOD_S,
        "default_basis": DEFAULT_BASIS,
        "catalog": catalog,
        "run_modes": ["theory", "sample"],
        "history_policies": ["bounded", "full"],
        "limits": {**RUN_LIMITS, "max_page_size": MAX_PAGE_SIZE},
        "result_channels": ["records", "moments", "retained"],
    }


@router.post("/validate")
def network_validate(body: Any = _BODY) -> dict[str, Any]:
    try:
        design, settings = _request_parts(body)
    except HTTPException as exc:
        raw_detail = exc.detail
        detail: Mapping[str, Any] = (
            raw_detail if isinstance(raw_detail, Mapping) else {}
        )
        return {
            "can_run": False,
            "design_id": None,
            "revision": None,
            "diagnostics": list(detail.get("diagnostics", [])),
            "suggestion": detail.get("suggestion"),
            "details": dict(detail.get("details", {})),
        }
    try:
        prepared = prepare_run(design, settings)
    except NetworkRunError as exc:
        diags = list(exc.diagnostics)
        if not diags:
            diags = [_diag(exc.code, exc.message)]
        raw_design_id = (
            design.get("design_id")
            if isinstance(design, Mapping)
            and isinstance(design.get("design_id"), str)
            else None
        )
        raw_revision = (
            design.get("revision")
            if isinstance(design, Mapping)
            and isinstance(design.get("revision"), int)
            and not isinstance(design.get("revision"), bool)
            else None
        )
        return {
            "can_run": False,
            "design_id": raw_design_id,
            "revision": raw_revision,
            "diagnostics": diags,
            "suggestion": exc.suggestion,
            "details": dict(exc.details),
            "error": _error_detail(
                exc.code,
                exc.message,
                diagnostics=diags,
                suggestion=exc.suggestion,
                details=exc.details,
            ),
        }
    summary = summarize_prepared(prepared)
    execution_order = [
        {
            "setting": run.name,
            "events": [
                {
                    "instance": event.instance,
                    "kind": event.kind,
                    "index": event.index,
                    "rank": event.rank,
                    "inputs": [
                        {
                            "port": item.port,
                            "source_instance": item.source_instance,
                            "source_port": item.source_port,
                            "delayed": bool(item.delayed),
                        }
                        for item in event.inputs
                    ],
                    "output_ports": list(event.output_ports),
                }
                for event in run.plan.events
            ],
        }
        for run in prepared.setting_runs
    ]
    return {
        "can_run": True,
        "design_id": prepared.design_id,
        "revision": prepared.revision,
        "diagnostics": [],
        "suggestion": None,
        "details": {},
        "settings_runs": summary["settings_runs"],
        "execution_order": execution_order,
        "mode": prepared.mode,
        "history": prepared.history,
        "budget_bytes": prepared.budget_bytes,
        "warmup_slots": prepared.warmup_slots,
        "acquisition_slots": prepared.acquisition_slots,
        "total_slots": prepared.total_slots,
        "fingerprint": prepared.fingerprint,
        "xingqi": summary["xingqi"],
        "clock_period_s": summary["clock_period_s"],
    }


@router.post("/runs")
def network_submit(body: Any = _BODY) -> JSONResponse:
    try:
        design, settings = _request_parts(body)
    except HTTPException as exc:
        raise exc
    try:
        snapshot = network_jobs.manager.submit(design, settings)
    except NetworkRunError as exc:
        raise _raise_run_error(exc) from exc
    except JobBusyError as exc:
        raise _http_error(
            409,
            _error_detail(
                exc.code,
                exc.message,
                diagnostics=exc.diagnostics,
                suggestion=exc.suggestion,
                details=exc.details,
            ),
        ) from exc
    except JobLookupError as exc:
        raise _raise_lookup_error(exc) from exc
    return JSONResponse(status_code=202, content=snapshot)


@router.get("/runs/{run_id}")
def network_run_status(run_id: str) -> dict[str, Any]:
    try:
        return network_jobs.manager.get(run_id)
    except JobLookupError as exc:
        raise _raise_lookup_error(exc) from exc


@router.get("/runs/{run_id}/results")
def network_run_results(
    run_id: str,
    channel: str | None = None,
    start_slot: str | None = None,
    end_slot: str | None = None,
    setting: str | None = None,
    modes: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
) -> dict[str, Any]:
    parsed_start = _parse_int_query(start_slot, "start_slot")
    parsed_end = _parse_int_query(end_slot, "end_slot")
    parsed_limit = _parse_int_query(limit, "limit")
    try:
        return network_jobs.manager.results(
            run_id,
            channel=channel,
            start_slot=0 if parsed_start is None else parsed_start,
            end_slot=parsed_end,
            setting=setting,
            modes=modes,
            cursor=cursor,
            limit=100 if parsed_limit is None else parsed_limit,
        )
    except NetworkRunError as exc:
        raise _raise_run_error(exc) from exc
    except JobLookupError as exc:
        raise _raise_lookup_error(exc) from exc


@router.delete("/runs/{run_id}")
def network_run_delete(run_id: str) -> dict[str, Any]:
    try:
        return network_jobs.manager.cancel_or_release(run_id)
    except JobLookupError as exc:
        raise _raise_lookup_error(exc) from exc
