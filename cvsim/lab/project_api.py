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
from cvsim.lab.engineering_run import (
    prepare_engineering_run,
    summarize_engineering_run,
)
from cvsim.lab.network_jobs import JobBusyError, JobLookupError
from cvsim.lab.network_run import NetworkRunError
from cvsim.lab.project_run import (
    PreparedProject,
    prepare_project_run,
    summarize_prepared_project,
)
from cvsim.tdm.errors import BudgetError, TdmError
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
) -> tuple[
    Any,
    Mapping[str, Any] | None,
    Mapping[str, Any],
    Mapping[str, Any],
    Mapping[str, Any] | None,
    Mapping[str, Any] | None,
]:
    if not isinstance(body, Mapping):
        diag = _diag("invalid_request", "请求体必须是 JSON 对象", path="body")
        raise _http_error(
            422, _error_detail("invalid_request", diag["message"], diagnostics=(diag,))
        )
    allowed_body = {
        "project",
        "design",
        "settings",
        "overrides",
        "model_choices",
        "engineering",
        "signal_graph",
    }
    unknown_body = sorted(set(map(str, body)) - allowed_body)
    if unknown_body:
        diag = _diag(
            "invalid_request",
            f"请求包含未知字段 {unknown_body[0]!r}",
            path=f"body.{unknown_body[0]}",
        )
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
    engineering = body.get("engineering")
    if engineering is not None and not isinstance(engineering, Mapping):
        diag = _diag("invalid_engineering", "engineering 必须是对象", path="engineering")
        raise _http_error(
            422, _error_detail("invalid_engineering", diag["message"], diagnostics=(diag,))
        )
    if isinstance(engineering, Mapping) and len(engineering) == 0:
        engineering = None
    signal_graph = body.get("signal_graph")
    if signal_graph is not None and not isinstance(signal_graph, Mapping):
        diag = _diag("invalid_signal_graph", "signal_graph 必须是对象", path="signal_graph")
        raise _http_error(
            422,
            _error_detail("invalid_signal_graph", diag["message"], diagnostics=(diag,)),
        )
    if isinstance(signal_graph, Mapping) and len(signal_graph) == 0:
        signal_graph = None
    return raw, settings, overrides, model_choices, engineering, signal_graph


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
    if isinstance(exc, BudgetError):
        return "budget_exceeded", str(exc), [_diag("budget_exceeded", str(exc))], {}, None
    if isinstance(exc, TdmError):
        code = getattr(exc, "code", "invalid_project")
        message = getattr(exc, "message", str(exc))
        location = getattr(exc, "location", "") or None
        to_diag = getattr(exc, "to_diagnostic", None)
        if callable(to_diag):
            try:
                diag = dict(to_diag())
            except Exception:  # noqa: BLE001 - fall back to plain diagnostic
                diag = None
            if diag is not None:
                diag.setdefault("code", code)
                diag["message"] = str(exc)
                if not diag.get("path") and location:
                    diag["path"] = location
                return code, message, [_json_safe(diag)], _json_safe(
                    dict(getattr(exc, "details", {}) or {})
                ), None
        diag = _diag(code, message, path=location)
        for key in (
            "source_instance",
            "source_port",
            "target_instance",
            "target_port",
            "instance",
            "port",
        ):
            value = getattr(exc, key, None)
            if value is not None:
                diag[key] = value
        details = dict(getattr(exc, "details", {}) or {})
        for key in ("port", "missing", "missing_conditions", "mismatch_model"):
            value = details.get(key)
            if value is not None and diag.get(key) is None:
                diag[key] = _json_safe(value)
        if details:
            diag["details"] = _json_safe(details)
        return code, message, [_json_safe(diag)], _json_safe(details), None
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


def _validate_success(
    prepared: PreparedProject,
    engineering_run: Any | None = None,
) -> dict[str, Any]:
    summary = summarize_prepared_project(prepared)
    summary.update(
        {
            "can_run": True,
            "error": None,
            "execution_order": _grouped_execution_order(prepared),
            "project": _project_metadata(prepared),
        }
    )
    if engineering_run is not None:
        eng_summary = _json_safe(summarize_engineering_run(engineering_run))
        summary["engineering"] = eng_summary
        summary["can_run"] = not engineering_run.requires_review
        signal_plan = getattr(engineering_run, "signal_plan", None)
        if signal_plan is not None:
            signal_caps = _json_safe(dict(signal_plan.capabilities))
            summary["signal_capabilities"] = signal_caps
            summary["signal_plan"] = _json_safe(signal_plan.to_dict())
            eng_summary["signal_capabilities"] = signal_caps
            eng_summary["signal_plan"] = summary["signal_plan"]
            control_cap = signal_caps.get("engineering_window_control", {})
            if signal_plan.control_targets and not control_cap.get("available", False):
                reason = str(
                    control_cap.get("reason")
                    or "工程窗口控制尚未接入执行调度（not wired）"
                )
                summary["can_run"] = False
                diags = list(summary.get("diagnostics", [])) + [
                    _diag("engineering_window_control_unavailable", reason)
                ]
                summary["diagnostics"] = diags
                summary["suggestion"] = (
                    "信号图已通过结构与因果校验，但窗口控制尚未接入执行调度；"
                    "当前可保存项目或仅做只读预览，不能宣称可运行。"
                )
                summary["error"] = _error_detail(
                    "engineering_window_control_unavailable",
                    reason,
                    diagnostics=diags,
                    suggestion=summary["suggestion"],
                    details={
                        "capabilities": signal_caps,
                        "alternatives": control_cap.get("alternatives", []),
                        "signal_plan": summary["signal_plan"],
                    },
                )
        if engineering_run.requires_review:
            diags = [
                _diag(
                    "calibration_review_required",
                    item.get("message", "标定待复核")
                    if isinstance(item, Mapping)
                    else str(item),
                )
                for item in engineering_run.diagnostics
                if isinstance(item, Mapping)
                and item.get("code") == "calibration_review_required"
            ] or [_diag("calibration_review_required", "接收链标定待复核")]
            summary["diagnostics"] = list(summary.get("diagnostics", [])) + diags
            summary["suggestion"] = "纠正 55:45 或不等响应标定后重新校验；待复核期间禁止运行。"
            summary["error"] = _error_detail(
                "calibration_review_required",
                "接收链标定待复核，纠正后才能运行",
                diagnostics=diags,
                suggestion=summary["suggestion"],
                details={"engineering": eng_summary},
            )
    return summary


@router.post("/validate")
def project_validate(body: Any = _BODY) -> dict[str, Any]:
    try:
        raw, settings, overrides, model_choices, engineering, signal_graph = _request_parts(body)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, Mapping) else {}
        return {
            "can_run": False,
            "diagnostics": list(detail.get("diagnostics", [])),
            "error": dict(detail),
        }
    design_id, revision = _design_hint(raw)
    try:
        if isinstance(raw, Mapping) and raw.get("schema") == "engineering_project_v2":
            from cvsim.tdm.engineering import EngineeringError, unpack_signal_project

            if engineering is not None or signal_graph is not None:
                raise EngineeringError(
                    "engineering_project_v2 已内含 engineering 与 signal_graph，不能同时重复提供",
                    code="duplicate_definition",
                    location="body",
                )
            project_raw, embedded_engineering, embedded_graph = unpack_signal_project(raw)
            raw = project_raw
            engineering = embedded_engineering
            signal_graph = embedded_graph
        if signal_graph is not None and engineering is None:
            from cvsim.tdm.engineering import EngineeringError

            raise EngineeringError(
                "提供 signal_graph 时必须同时提供 engineering 配置",
                code="missing_field",
                location="engineering",
            )
        if engineering is not None:
            eng_run = prepare_engineering_run(
                raw,
                settings,
                None,
                None,
                engineering,
                overrides=overrides,
                model_choices=model_choices,
                signal_graph=signal_graph,
            )
            if eng_run.project is None:
                raise RuntimeError("工程准备缺少项目包装")
            return _validate_success(eng_run.project, eng_run)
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
    raw, settings, overrides, model_choices, engineering, signal_graph = _request_parts(body)
    if engineering is not None or signal_graph is not None:
        raise _http_error(
            422,
            _error_detail(
                "engineering_run_unsupported",
                "临时项目运行入口暂不支持工程配置；请使用持久实验创建工程运行",
                diagnostics=(
                    _diag(
                        "engineering_run_unsupported",
                        "临时项目运行入口暂不支持 engineering",
                        path="body.engineering",
                    ),
                ),
                details={"field": "engineering"},
            ),
        )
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
