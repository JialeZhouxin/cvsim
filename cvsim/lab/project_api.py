"""HTTP routes for hierarchical P4 projects (``optical_network_v2``).

Flat v1 files remain served by ``network_api``; these routes add project
validation and project runs on the same single-slot job manager and result
pagination.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Body, HTTPException
from fastapi.responses import JSONResponse

from cvsim.lab import network_jobs
from cvsim.lab.network_jobs import JobBusyError, JobLookupError
from cvsim.lab.network_run import NetworkRunError
from cvsim.lab.project_run import (
    PreparedProject,
    prepare_project_run,
    summarize_prepared_project,
)
from cvsim.tdm.errors import TdmError
from cvsim.tdm.network_io import diagnostic
from cvsim.tdm.project_io import (
    ProjectDesignError,
    ProjectFlattenError,
    parse_project,
)

router = APIRouter(prefix="/network/projects", tags=["network-projects"])
_BODY = Body(...)

PROJECT_LIMITS_NOTE = "组合层级只做无损平面展开；等效模型范围与标定依赖见模型决策记录。"


def _diag(
    code: str,
    message: str,
    *,
    path: str | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    return diagnostic(code, message, path=path, instance=instance)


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


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _request_parts(
    body: Any,
) -> tuple[Any, Mapping[str, Any] | None, Mapping[str, Any], Mapping[str, Any]]:
    if not isinstance(body, Mapping):
        diag = _diag("invalid_request", "请求体必须是 JSON 对象", path="body")
        raise _http_error(
            422, _error_detail("invalid_request", diag["message"], diagnostics=(diag,))
        )
    raw = body.get("project", body.get("design"))
    if raw is None:
        diag = _diag(
            "invalid_request",
            "请求体必须包含 project 字段",
            path="body.project",
        )
        raise _http_error(
            422, _error_detail("invalid_request", diag["message"], diagnostics=(diag,))
        )
    settings = body.get("settings")
    if settings is not None and not isinstance(settings, Mapping):
        diag = _diag("invalid_settings", "settings 必须是对象", path="settings")
        raise _http_error(
            422, _error_detail("invalid_settings", diag["message"], diagnostics=(diag,))
        )
    overrides = body.get("overrides", {})
    if not isinstance(overrides, Mapping):
        diag = _diag("invalid_override", "overrides 必须是对象", path="overrides")
        raise _http_error(
            422, _error_detail("invalid_override", diag["message"], diagnostics=(diag,))
        )
    model_choices = body.get("model_choices", {})
    if not isinstance(model_choices, Mapping):
        diag = _diag("invalid_model_choice", "model_choices 必须是对象", path="model_choices")
        raise _http_error(
            422,
            _error_detail("invalid_model_choice", diag["message"], diagnostics=(diag,)),
        )
    return raw, settings, overrides, model_choices


def _design_hint(raw: Any) -> tuple[str | None, int | None]:
    if not isinstance(raw, Mapping):
        return None, None
    design_id = raw.get("design_id") if isinstance(raw.get("design_id"), str) else None
    revision = raw.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int):
        revision = None
    return design_id, revision


def _exception_payload(
    exc: BaseException,
) -> tuple[str, str, list[dict[str, Any]], dict[str, Any], Any]:
    if isinstance(exc, ProjectDesignError):
        return (
            exc.code,
            exc.message,
            [exc.to_diagnostic()],
            {"path": exc.path},
            getattr(exc, "suggestion", None),
        )
    if isinstance(exc, ProjectFlattenError):
        diags = (
            list(exc.diagnostics)
            if exc.diagnostics
            else [_diag(exc.code, exc.message, path=exc.path or None)]
        )
        return exc.code, exc.message, diags, dict(exc.details), None
    if isinstance(exc, NetworkRunError):
        diags = list(exc.diagnostics) if exc.diagnostics else [_diag(exc.code, exc.message)]
        return exc.code, exc.message, diags, dict(exc.details), exc.suggestion
    if isinstance(exc, TdmError):
        code = getattr(exc, "code", "invalid_project")
        message = getattr(exc, "message", str(exc))
        return code, message, [_diag(code, message)], {}, None
    return "invalid_project", str(exc), [_diag("invalid_project", str(exc))], {}, None


def _execution_order(prepared: PreparedProject) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for run in prepared.prepared.setting_runs:
        for event in run.plan.events:
            source = prepared.flat.source_map.trace_event(event.instance)
            events.append(
                {
                    "setting": run.name,
                    "event_key": event.instance,
                    "kind": event.kind,
                    "index": event.index,
                    "rank": event.rank,
                    "source": source,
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
            )
    return events


def _project_metadata(prepared: PreparedProject) -> dict[str, Any]:
    flat = prepared.flat
    return {
        "identity": prepared.identity,
        "schema": prepared.project.schema,
        "design_id": prepared.project.design_id,
        "revision": prepared.project.revision,
        "project_design_id": prepared.project.design_id,
        "project_revision": prepared.project.revision,
        "expansion": dict(flat.expansion),
        "model_choices": _json_safe(flat.model_choices),
        "diagnostics": [dict(item) for item in flat.diagnostics],
        "definitions": [
            {
                "definition_id": item.definition_id,
                "version": item.version,
                "content_hash": item.content_hash,
            }
            for item in prepared.project.definitions
        ],
        "event_sources": _json_safe(flat.source_map.events),
        "origins": _json_safe(flat.source_map.origins),
        "ports": _json_safe(flat.source_map.ports),
        "component_instances": _json_safe(flat.source_map.component_instances),
        "port_dependencies": flat.dependency_records(),
        "parameter_sources": _json_safe(flat.parameter_sources),
        "execution_order": _execution_order(prepared),
    }


def _grouped_execution_order(prepared: PreparedProject) -> list[dict[str, Any]]:
    grouped: list[dict[str, Any]] = []
    for run in prepared.prepared.setting_runs:
        events = []
        for event in run.plan.events:
            events.append(
                {
                    "instance": event.instance,
                    "kind": event.kind,
                    "index": event.index,
                    "rank": event.rank,
                    "source": prepared.flat.source_map.trace_event(event.instance),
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
            )
        grouped.append({"setting": run.name, "events": events})
    return grouped


def _validate_success(prepared: PreparedProject) -> dict[str, Any]:
    summary = summarize_prepared_project(prepared)
    summary.update(
        {
            "can_run": True,
            "error": None,
            "execution_order": _grouped_execution_order(prepared),
            "project": _project_metadata(prepared),
        }
    )
    return summary


@router.post("/validate")
def project_validate(body: Any = _BODY) -> dict[str, Any]:
    try:
        raw, settings, overrides, model_choices = _request_parts(body)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, Mapping) else {}
        return {
            "can_run": False,
            "diagnostics": list(detail.get("diagnostics", [])),
            "error": dict(detail),
        }
    design_id, revision = _design_hint(raw)
    try:
        prepared = prepare_project_run(
            parse_project(raw),
            settings,
            overrides=overrides,
            model_choices=model_choices,
        )
    except Exception as exc:  # domain errors are mapped explicitly below
        code, message, diags, details, suggestion = _exception_payload(exc)
        error = _error_detail(
            code,
            message,
            diagnostics=diags,
            suggestion=suggestion,
            details=details,
        )
        return {
            "can_run": False,
            "design_id": design_id,
            "revision": revision,
            "diagnostics": diags,
            "suggestion": suggestion,
            "details": details,
            "error": error,
        }
    return _validate_success(prepared)


@router.post("/runs")
def project_submit(body: Any = _BODY) -> JSONResponse:
    raw, settings, overrides, model_choices = _request_parts(body)
    try:
        prepared = prepare_project_run(
            parse_project(raw),
            settings,
            overrides=overrides,
            model_choices=model_choices,
        )
    except Exception as exc:
        code, message, diags, details, suggestion = _exception_payload(exc)
        raise _http_error(
            422,
            _error_detail(
                code,
                message,
                diagnostics=diags,
                suggestion=suggestion,
                details=details,
            ),
        ) from exc
    metadata = _project_metadata(prepared)
    try:
        snapshot = network_jobs.manager.submit_prepared(prepared.prepared, metadata=metadata)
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
        raise _http_error(
            404,
            _error_detail(
                exc.code,
                exc.message,
                diagnostics=exc.diagnostics,
                suggestion=exc.suggestion,
                details=exc.details,
            ),
        ) from exc
    return JSONResponse(status_code=202, content=snapshot)
