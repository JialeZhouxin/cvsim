"""HTTP routes for P4 persistent experiments, machines, branches and export."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Response
from fastapi.responses import JSONResponse

from cvsim.lab.engineering_run import (
    PreparedEngineeringRun,
    prepare_engineering_run,
    summarize_engineering_run,
)
from cvsim.lab.experiment_branch import BranchError, fork_branch
from cvsim.lab.experiment_commands import (
    TRANSPORT_KEYS,
    CommandError,
    default_service,
    request_digest,
)
from cvsim.lab.experiment_export import ExportError, export_branch, export_to_csv
from cvsim.lab.experiment_session import SessionError, open_session
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.lab.network_run import NetworkRunError
from cvsim.lab.project_run import prepare_project_run
from cvsim.tdm.engineering import EngineeringError
from cvsim.tdm.engineering_runtime import CausalityError, EngineeringRuntimeError
from cvsim.tdm.errors import BudgetError, TdmError
from cvsim.tdm.machine import (
    MachineError,
    machine_snapshot_from_dict,
    realize_machine,
    resolve_parameters,
)
from cvsim.tdm.network_io import diagnostic
from cvsim.tdm.policy import PolicyError
from cvsim.tdm.processes import ProcessError
from cvsim.tdm.project_io import ProjectDesignError, ProjectFlattenError, parse_project
from cvsim.tdm.receiver import ReceiverError

router = APIRouter(prefix="/network", tags=["network-experiments"])
_BODY = Body(...)

LIMITATIONS = [
    "仅支持 Gaussian 模型与正交离散时间模，真空方差 1/2。",
    "P4 不包含有限带宽、本振功率、光电流、ADC 和分数延时模型，这些属于 P5。",
    "机器固化静态参数偏差与已声明标定；运行期随机过程由实验设置单独声明。",
]

_FORBIDDEN_KEYS = frozenset(
    {
        "db_path",
        "database_path",
        "store_path",
        "sqlite_path",
        "db_file",
        "database",
        "run_state",
        "session_state",
        "checkpoint_state",
        "state",
        "prepared",
        "executable",
        "script",
        "callable",
        "module_path",
        "pickle",
    }
)

_NOT_FOUND_CODES = frozenset(
    {
        "unknown_experiment",
        "unknown_branch",
        "unknown_commit",
        "unknown_machine",
        "unknown_command",
        "not_found",
    }
)
_CONFLICT_CODES = frozenset(
    {
        "experiment_exists",
        "branch_exists",
        "machine_version_conflict",
        "head_conflict",
        "cursor_conflict",
        "command_conflict",
        "stale_cursor",
        "branch_busy",
        "compute_busy",
        "session_finished",
        "commit_not_on_branch",
        "corrupted_commit",
        "calibration_review_required",
    }
)


class _ApiError(TdmError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 422,
        details: Mapping[str, Any] | None = None,
        suggestion: str | None = None,
        diagnostics: Any = (),
    ) -> None:
        self.code = code
        self.message = message
        self.status = status
        self.details = dict(details or {})
        self.suggestion = suggestion
        self.diagnostics = [dict(item) for item in (diagnostics or ())]
        super().__init__(message)


def _diag(code: str, message: str, *, path: str | None = None) -> dict[str, Any]:
    return diagnostic(code, message, path=path)


def _detail(
    code: str,
    message: str,
    *,
    diagnostics: Any = (),
    details: Mapping[str, Any] | None = None,
    suggestion: str | None = None,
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


def _http(status: int, code: str, message: str, **kwargs: Any) -> HTTPException:
    return HTTPException(status_code=status, detail=_detail(code, message, **kwargs))


def _status_for_code(code: str) -> int:
    if code in _NOT_FOUND_CODES:
        return 404
    if code in _CONFLICT_CODES:
        return 409
    if code == "storage_failure" or code == "store_closed":
        return 503
    return 422


def _raise_from(exc: BaseException) -> HTTPException:
    if isinstance(exc, _ApiError):
        return _http(
            exc.status,
            exc.code,
            exc.message,
            diagnostics=exc.diagnostics,
            details=exc.details,
            suggestion=exc.suggestion,
        )
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, ProjectDesignError):
        return _http(
            422,
            exc.code,
            exc.message,
            diagnostics=[exc.to_diagnostic()],
            details={"path": exc.path},
            suggestion=getattr(exc, "suggestion", None),
        )
    if isinstance(exc, ProjectFlattenError):
        return _http(
            422,
            exc.code,
            exc.message,
            diagnostics=list(exc.diagnostics) if exc.diagnostics else (),
            details=dict(exc.details),
        )
    if isinstance(exc, NetworkRunError):
        return _http(
            _status_for_code(exc.code),
            exc.code,
            exc.message,
            diagnostics=list(exc.diagnostics) if exc.diagnostics else (),
            details=dict(exc.details),
            suggestion=exc.suggestion,
        )
    if isinstance(
        exc,
        (
            CommandError,
            StoreError,
            BranchError,
            MachineError,
            SessionError,
            PolicyError,
            ProcessError,
            ExportError,
            EngineeringError,
            ReceiverError,
            EngineeringRuntimeError,
            CausalityError,
            BudgetError,
        ),
    ):
        code = getattr(exc, "code", "invalid_request")
        message = getattr(exc, "message", str(exc))
        details = getattr(exc, "details", {}) or {}
        return _http(
            _status_for_code(code),
            code,
            message,
            diagnostics=list(getattr(exc, "diagnostics", ()) or ()),
            details=details,
            suggestion=getattr(exc, "suggestion", None),
        )
    if isinstance(exc, TdmError):
        code = getattr(exc, "code", "invalid_request")
        message = getattr(exc, "message", str(exc))
        return _http(
            _status_for_code(code),
            code,
            message,
            details=getattr(exc, "details", {}) or {},
        )
    return _http(422, "invalid_request", str(exc))


def _reject_forbidden(value: Any, *, path: str = "body", skip_design: bool = False) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key)
            lowered = name.lower()
            if skip_design and lowered in {"design", "project"}:
                continue
            if lowered in _FORBIDDEN_KEYS:
                raise _ApiError(
                    "forbidden_field",
                    f"请求包含不允许的字段 {name!r}",
                    details={"field": name, "path": f"{path}.{name}"},
                )
            _reject_forbidden(item, path=f"{path}.{name}", skip_design=skip_design)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_forbidden(item, path=f"{path}[{index}]", skip_design=skip_design)


def _require_mapping(body: Any, *, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(body, Mapping):
        raise _ApiError("invalid_request", "请求体必须是 JSON 对象")
    _reject_forbidden(body, skip_design=True)
    unknown = sorted(set(map(str, body)) - allowed)
    if unknown:
        raise _ApiError(
            "invalid_request",
            f"请求包含未知字段 {unknown[0]!r}",
            details={"fields": unknown},
        )
    return dict(body)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, complex):
        return {"re": float(value.real), "im": float(value.imag)}
    return value


def _store() -> ExperimentStore:
    return default_service().store


def _machine_payload(machine: Any) -> dict[str, Any]:
    snapshot: dict[str, Any] = dict(machine.to_dict())
    effective = resolve_parameters(machine, {"overrides": {}})
    snapshot.update(
        {
            "resolved_parameters": {
                "values": _json_safe(dict(effective.values)),
                "records": _json_safe(dict(effective.records)),
                "fingerprint": effective.fingerprint,
                "diagnostics": [_json_safe(item) for item in effective.diagnostics],
            },
            "limitations": list(LIMITATIONS),
        }
    )
    return snapshot


def _resolve_machine(store: ExperimentStore, raw: Any, design_for_inline: Any) -> Any:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise _ApiError("invalid_machine", "machine 必须是对象")
    reference_keys = {"machine_id", "version"}
    if "machine_id" in raw and not (
        set(raw) & {"spec", "master_seed", "machine_index", "parameters", "distributions"}
    ):
        if set(raw) - reference_keys:
            raise _ApiError(
                "invalid_machine",
                "机器引用包含未知字段",
                details={"fields": sorted(set(raw) - reference_keys)},
            )
        version = raw.get("version")
        if version is not None and (
            not isinstance(version, int) or isinstance(version, bool) or version < 1
        ):
            raise _ApiError("invalid_machine", "machine version 必须是正整数")
        stored = store.get_machine(str(raw["machine_id"]), version)
        if stored is None:
            raise _ApiError(
                "unknown_machine",
                f"未知机器 {raw['machine_id']!r}",
                status=404,
                details={"machine_id": raw["machine_id"], "version": version},
            )
        return machine_snapshot_from_dict(stored)
    inline_keys = {"spec", "master_seed", "machine_index"}
    if set(raw) - inline_keys:
        raise _ApiError(
            "invalid_machine",
            "机器定义包含未知字段",
            details={"fields": sorted(set(raw) - inline_keys)},
        )
    spec = raw.get("spec")
    if spec is not None and not isinstance(spec, Mapping):
        raise _ApiError("invalid_machine", "spec 必须是对象")
    master_seed = raw.get("master_seed", 0)
    machine_index = raw.get("machine_index", 0)
    return realize_machine(
        design_for_inline,
        dict(spec or {}),
        master_seed=master_seed,
        machine_index=machine_index,
    )


def _prepare_from_body(body: Mapping[str, Any]) -> Any:
    raw = body.get("design", body.get("project"))
    if raw is None:
        raise _ApiError("invalid_request", "请求体必须包含 design 或 project 字段")
    settings = body.get("settings")
    if settings is not None and not isinstance(settings, Mapping):
        raise _ApiError("invalid_settings", "settings 必须是对象")
    overrides = body.get("overrides", {})
    if overrides is not None and not isinstance(overrides, Mapping):
        raise _ApiError("invalid_override", "overrides 必须是对象")
    model_choices = body.get("model_choices", {})
    if model_choices is not None and not isinstance(model_choices, Mapping):
        raise _ApiError("invalid_model_choice", "model_choices 必须是对象")
    return prepare_project_run(
        parse_project(raw),
        settings,
        overrides=dict(overrides or {}),
        model_choices=dict(model_choices or {}),
    )


# -- machines -------------------------------------------------------------
@router.post("/machines")
def machine_create(body: Any = _BODY) -> JSONResponse:
    try:
        payload = _require_mapping(
            body, allowed={"design", "project", "spec", "master_seed", "machine_index"}
        )
        raw_design = payload.get("design", payload.get("project"))
        if raw_design is None:
            raise _ApiError("invalid_request", "请求体必须包含 design 或 project 字段")
        spec = payload.get("spec", {})
        if not isinstance(spec, Mapping):
            raise _ApiError("invalid_machine", "spec 必须是对象")
        machine = realize_machine(
            raw_design,
            dict(spec),
            master_seed=payload.get("master_seed", 0),
            machine_index=payload.get("machine_index", 0),
        )
        _store().register_machine(machine)
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    response = _machine_payload(machine)
    return JSONResponse(status_code=201, content=_json_safe(response))


@router.get("/machines")
def machine_list() -> JSONResponse:
    try:
        items = [
            _machine_payload(machine_snapshot_from_dict(stored))
            for stored in _store().list_machines()
        ]
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    return JSONResponse(status_code=200, content=_json_safe({"machines": items}))


@router.get("/machines/{machine_id}")
def machine_get(machine_id: str, version: int | None = Query(default=None)) -> JSONResponse:
    try:
        if version is not None and version < 1:
            raise _ApiError("invalid_request", "version 必须是正整数")
        stored = _store().get_machine(machine_id, version)
        if stored is None:
            raise _ApiError(
                "unknown_machine",
                f"未知机器 {machine_id!r}",
                status=404,
                details={"machine_id": machine_id, "version": version},
            )
        machine = machine_snapshot_from_dict(stored)
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    return JSONResponse(status_code=200, content=_json_safe(_machine_payload(machine)))


# -- experiments ----------------------------------------------------------
def _branch_state(
    store: ExperimentStore, experiment: Mapping[str, Any], branch: Mapping[str, Any]
) -> dict[str, Any]:
    diagnostics: list[dict[str, Any]] = []
    try:
        verification = store.verify_branch(branch["branch_id"])
    except StoreError as exc:
        verification = {"ok": False, "error": exc.message}
        diagnostics.append(_diag(exc.code, exc.message))
    session = None
    if branch.get("commit_id") is not None:
        try:
            session = store.load_committed(branch["branch_id"])
        except StoreError as exc:
            diagnostics.append(
                _diag(
                    exc.code,
                    exc.message,
                    path=str(exc.details.get("last_valid_commit_id", "")),
                )
            )
    else:
        try:
            prepared = store.get_prepared(branch["experiment_id"])
            engineering = store.get_engineering_prepared(branch["experiment_id"])
            meta = experiment.get("metadata", {})
            start = meta.get("start", {}) or {}
            # Stored prepared runs already carry machine-bound effective values
            # and parameter overrides, so do not replay the override payload.
            if "parameter_overrides" in start:
                start = {k: v for k, v in start.items() if k != "parameter_overrides"}
            session = open_session(
                engineering if engineering is not None else prepared, None, start
            )
        except (StoreError, SessionError, TdmError) as exc:
            diagnostics.append(_diag(getattr(exc, "code", "session_error"), str(exc)))
    if session is None:
        status: dict[str, Any] = {
            "phase": "unavailable",
            "cursor": None,
            "diagnostics": diagnostics,
        }
        progress: list[dict[str, Any]] = []
    else:
        cursor = {
            "setting": session.setting_name,
            "setting_index": session.setting_index,
            "phase": session.phase,
            "slot": session.run_state.slot,
            "event_index": session.run_state.event_index,
            "slot_open": bool(session.run_state.slot_open),
            "completed_slots": session.completed_slots,
        }
        progress = []
        for index, run in enumerate(session.prepared_effective.setting_runs):
            if index < session.setting_index:
                done = run.total_slots
            elif index == session.setting_index:
                done = run.total_slots if session.phase == "completed" else session.completed_slots
            else:
                done = 0
            progress.append(
                {
                    "name": run.name,
                    "mode": run.mode,
                    "warmup_slots": run.warmup_slots,
                    "acquisition_slots": run.acquisition_slots,
                    "total_slots": run.total_slots,
                    "completed_slots": done,
                    "last_completed_slot": done - 1 if done > 0 else None,
                    "status": "completed"
                    if done >= run.total_slots
                    else ("in_progress" if index == session.setting_index else "pending"),
                }
            )
        status = {
            "phase": session.phase,
            "cursor": cursor,
            "setting": session.setting_name,
            "setting_index": session.setting_index,
            "completed_slots": session.completed_slots,
            "last_completed_slot": session.completed_slots - 1
            if session.completed_slots > 0
            else None,
            "total_slots": session.total_slots,
            "record_count": len(session.record_indices),
            "moment_count": len(session.moment_indices),
            "finalized": session.finalized,
            "settled": session.settled,
            "cancel_reason": session.cancel_reason,
            "machine_identity": session.machine_identity,
            "diagnostics": diagnostics,
        }
        if session.engineering_run is not None and session.engineering_state is not None:
            eng_state = session.engineering_state
            status["engineering"] = {
                "engineering_slot": int(eng_state.state.slot),
                "primary": session.engineering_run.primary,
                "channels": {
                    cid: {
                        "slot": int(prog.slot),
                        "pending": len(prog.pending),
                        "archived_blocks": len(prog.archive_ids),
                    }
                    for cid, prog in sorted(eng_state.progress.items())
                },
                "pending_delivery": len(eng_state.state.pending_delivery),
                "pending_controls": len(eng_state.state.pending_controls),
                "visible": (
                    {
                        "status": eng_state.state.visible.status,
                        "reason": eng_state.state.visible.reason,
                        "last_available_s": eng_state.state.visible.last_available_s,
                    }
                    if eng_state.state.visible is not None
                    else {"status": "not_configured"}
                ),
            }
    checkpoints: list[dict[str, Any]] = []
    try:
        commands = store.list_commands(branch["experiment_id"], branch["branch_id"])
    except StoreError:
        commands = []
    for record in commands:
        if record.get("op") != "checkpoint":
            continue
        receipt = record.get("receipt") or {}
        detail = receipt.get("detail") if isinstance(receipt, Mapping) else {}
        checkpoints.append(
            {
                "command_id": record.get("command_id"),
                "commit_id": record.get("commit_id"),
                "version": record.get("version"),
                "name": (detail or {}).get("checkpoint_name"),
                "cursor": record.get("cursor"),
            }
        )
    return {
        "branch_id": branch["branch_id"],
        "branch": branch["branch"],
        "parent_branch_key": branch.get("parent_branch_key"),
        "fork_commit_id": branch.get("fork_commit_id"),
        "version": branch.get("version"),
        "commit_id": branch.get("commit_id"),
        "metadata": branch.get("metadata", {}),
        "status": status,
        "settings_progress": progress,
        "checkpoints": checkpoints,
        "verification": verification,
        "diagnostics": diagnostics,
    }


def _experiment_detail(store: ExperimentStore, experiment_id: str) -> dict[str, Any]:
    experiment = store.get_experiment(experiment_id)
    if experiment is None:
        raise _ApiError(
            "unknown_experiment",
            f"未知实验 {experiment_id!r}",
            status=404,
            details={"experiment_id": experiment_id},
        )
    branches = [
        _branch_state(store, experiment, branch) for branch in store.list_branches(experiment_id)
    ]
    main = next(
        (item for item in branches if item["branch"] == "main"), branches[0] if branches else None
    )
    return {
        "experiment_id": experiment["experiment_id"],
        "identity": experiment["identity"],
        "prepared_fingerprint": experiment["prepared_fingerprint"],
        "metadata": experiment["metadata"],
        "engineering": experiment["metadata"].get("engineering"),
        "created_at": experiment["created_at"],
        "branches": branches,
        "state": main["status"] if main else None,
        "diagnostics": main["diagnostics"] if main else [],
    }


def _prepared_provenance(
    prepared_project: Any, engineering_run: PreparedEngineeringRun | None = None
) -> dict[str, Any]:
    project = prepared_project.project
    flat = prepared_project.flat
    model_choices: dict[str, dict[str, Any]] = {}
    for key, decision in flat.model_choices.items():
        if not isinstance(decision, Mapping):
            continue
        model_choices[str(key)] = {
            name: decision.get(name)
            for name in (
                "requested_model",
                "actual_model",
                "available",
                "reason",
                "fallback",
                "dependency_fingerprint",
            )
            if name in decision
        }
    payload: dict[str, Any] = {
        "schema": project.schema,
        "design_id": project.design_id,
        "revision": project.revision,
        "library_version": project.library_version,
        "definitions": [
            {
                "definition_id": item.definition_id,
                "version": item.version,
                "content_hash": item.content_hash,
            }
            for item in project.definitions
        ],
        "model_choices": model_choices,
        "project_identity": prepared_project.identity,
    }
    if engineering_run is not None:
        payload["engineering"] = _json_safe(summarize_engineering_run(engineering_run))
    return payload


def _create_one(
    store: ExperimentStore,
    shared: Mapping[str, Any],
    task: Mapping[str, Any],
) -> dict[str, Any]:
    merged = dict(shared)
    merged.update(task)
    raw = merged.get("design", merged.get("project"))
    if raw is None:
        raise _ApiError("invalid_request", "请求体必须包含 design 或 project 字段")
    settings = merged.get("settings")
    if settings is not None and not isinstance(settings, Mapping):
        raise _ApiError("invalid_settings", "settings 必须是对象")
    overrides = merged.get("overrides", {})
    if overrides is not None and not isinstance(overrides, Mapping):
        raise _ApiError("invalid_override", "overrides 必须是对象")
    model_choices = merged.get("model_choices", {})
    if model_choices is not None and not isinstance(model_choices, Mapping):
        raise _ApiError("invalid_model_choice", "model_choices 必须是对象")
    start = merged.get("start") or {}
    if not isinstance(start, Mapping):
        raise _ApiError("invalid_start", "start 必须是对象")
    engineering_raw = merged.get("engineering")
    if engineering_raw is not None and not isinstance(engineering_raw, Mapping):
        raise _ApiError("invalid_engineering", "engineering 必须是对象")
    if engineering_raw == {}:
        engineering_raw = None
    # The base project is prepared once to resolve/realize machines; the
    # engineering path below reuses the same override payload exactly once
    # inside prepare_engineering_run.
    prepared_project = prepare_project_run(
        parse_project(raw),
        settings,
        overrides=dict(overrides or {}),
        model_choices=dict(model_choices or {}),
    )
    machine = _resolve_machine(store, merged.get("machine"), prepared_project)
    engineering_run: PreparedEngineeringRun | None = None
    if engineering_raw is not None:
        engineering_run = prepare_engineering_run(
            raw,
            settings,
            machine,
            start,
            engineering_raw,
            overrides=dict(overrides or {}),
            model_choices=dict(model_choices or {}),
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
            raise _ApiError(
                "calibration_review_required",
                "接收链标定待复核，纠正后才能创建工程实验",
                status=409,
                diagnostics=diags,
                details={"engineering": _json_safe(summarize_engineering_run(engineering_run))},
            )
        if start:
            start_check = {
                k: v for k, v in start.items() if k != "parameter_overrides"
            }
            open_session(engineering_run, None, start_check)
    elif start:
        open_session(prepared_project, machine, start)
    metadata = merged.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        raise _ApiError("invalid_metadata", "metadata 必须是对象")
    meta = dict(metadata)
    meta["prepared_provenance"] = _prepared_provenance(prepared_project, engineering_run)
    if start:
        meta["start"] = dict(start)
    if engineering_run is not None:
        meta["engineering"] = _json_safe(summarize_engineering_run(engineering_run))
    exp_id = merged.get("experiment_id")
    if exp_id is None:
        exp_id = f"exp-{uuid.uuid4().hex[:10]}"
    if not isinstance(exp_id, str) or not exp_id or "/" in exp_id:
        raise _ApiError("invalid_request", "experiment_id 必须是非空且不含斜杠的字符串")
    store.create_experiment(
        exp_id,
        engineering_run if engineering_run is not None else prepared_project,
        machine=machine,
        metadata=meta,
        parameter_overrides=None
        if engineering_run is not None
        else (start.get("parameter_overrides") if start else None),
        engineering_run=engineering_run,
    )
    return _experiment_detail(store, exp_id)


@router.post("/experiments")
def experiment_create(body: Any = _BODY) -> JSONResponse:
    try:
        payload = _require_mapping(
            body,
            allowed={
                "experiment_id",
                "design",
                "project",
                "settings",
                "overrides",
                "model_choices",
                "machine",
                "start",
                "metadata",
                "tasks",
                "engineering",
            },
        )
        store = _store()
        tasks = payload.pop("tasks", None)
        if tasks is None:
            created = _create_one(store, payload, {})
            return JSONResponse(status_code=201, content=_json_safe(created))
        if not isinstance(tasks, list) or not tasks:
            raise _ApiError("invalid_request", "tasks 必须是非空数组")
        if "engineering" in payload:
            raise _ApiError(
                "engineering_batch_unsupported",
                "批量创建 tasks 暂不支持 engineering 工程配置；请拆分单实验创建",
                details={"field": "engineering"},
            )
        task_allowed = {
            "experiment_id",
            "settings",
            "machine",
            "start",
            "metadata",
            "overrides",
            "model_choices",
        }
        created_tasks: list[dict[str, Any]] = []
        for index, task in enumerate(tasks):
            if not isinstance(task, Mapping):
                raise _ApiError("invalid_request", f"tasks[{index}] 必须是对象")
            _reject_forbidden(task, path=f"body.tasks[{index}]")
            unknown = sorted(set(map(str, task)) - task_allowed)
            if unknown:
                raise _ApiError(
                    "invalid_request",
                    f"tasks[{index}] 包含未知字段 {unknown[0]!r}",
                    details={"fields": unknown},
                )
            created_tasks.append(_create_one(store, payload, task))
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    return JSONResponse(status_code=201, content=_json_safe({"experiments": created_tasks}))


@router.get("/experiments")
def experiment_list() -> JSONResponse:
    try:
        items = [
            _experiment_detail(_store(), exp["experiment_id"])
            for exp in _store().list_experiments()
        ]
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    return JSONResponse(status_code=200, content=_json_safe({"experiments": items}))


@router.get("/experiments/{experiment_id}")
def experiment_get(experiment_id: str) -> JSONResponse:
    try:
        detail = _experiment_detail(_store(), experiment_id)
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    return JSONResponse(status_code=200, content=_json_safe(detail))


# -- commands -------------------------------------------------------------
def _run_route(fn: Any) -> JSONResponse:
    try:
        status, content = fn()
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    return JSONResponse(status_code=status, content=_json_safe(content))


def _validate_command_body(body: Any) -> dict[str, Any]:
    if not isinstance(body, Mapping):
        raise _ApiError("invalid_command", "命令必须是 JSON 对象")
    _reject_forbidden(body, skip_design=True)
    command = dict(body)
    command_id = command.get("command_id")
    if not isinstance(command_id, str) or not command_id:
        raise _ApiError("invalid_command", "命令需要非空 command_id")
    return command


@router.post("/experiments/{experiment_id}/branches/{branch}/commands")
def command_submit(experiment_id: str, branch: str, body: Any = _BODY) -> JSONResponse:
    def execute() -> tuple[int, dict[str, Any]]:
        command = _validate_command_body(body)
        receipt = default_service().submit_command(experiment_id, branch, command)
        payload = receipt.to_dict()
        status = 202 if payload["status"] in {"accepted", "running", "pause_requested"} else 200
        return status, payload

    return _run_route(execute)


@router.get("/experiments/{experiment_id}/branches/{branch}/commands/{command_id}")
def command_get(experiment_id: str, branch: str, command_id: str) -> JSONResponse:
    def execute() -> tuple[int, dict[str, Any]]:
        receipt = default_service().get_command(experiment_id, branch, command_id)
        if receipt is None:
            raise _ApiError(
                "unknown_command",
                f"未知命令 {command_id!r}",
                status=404,
                details={"command_id": command_id},
            )
        return 200, receipt.to_dict()

    return _run_route(execute)


# -- branches -------------------------------------------------------------
@router.post("/experiments/{experiment_id}/branches")
def branch_create(experiment_id: str, body: Any = _BODY) -> JSONResponse:
    def execute() -> tuple[int, dict[str, Any]]:
        payload = _require_mapping(
            body,
            allowed={
                "command_id",
                "parent_branch",
                "parent_commit_id",
                "policy_patch",
                "random_policy",
                "branch_name",
                "metadata",
            }
            | set(TRANSPORT_KEYS),
        )
        command_id = payload.get("command_id")
        if not isinstance(command_id, str) or not command_id:
            raise _ApiError("invalid_command", "创建分支需要非空 command_id")
        store = _store()
        parent_name = payload.get("parent_branch", "main")
        if not isinstance(parent_name, str) or not parent_name:
            raise _ApiError("invalid_request", "parent_branch 必须是非空字符串")
        parent = store.get_branch(parent_name, experiment_id)
        parent_key = parent["branch_id"]
        semantic = {
            "command_id": command_id,
            "op": "fork",
            "experiment_id": experiment_id,
            "parent_branch": parent_name,
            "parent_commit_id": payload.get("parent_commit_id", "HEAD"),
            "policy_patch": payload.get("policy_patch"),
            "random_policy": payload.get("random_policy", "same"),
            "branch_name": payload.get("branch_name"),
            "metadata": payload.get("metadata") or {},
        }
        digest = request_digest(experiment_id, parent_key, semantic)
        existing = store.get_command(experiment_id, parent_key, command_id)
        if existing is not None:
            if existing.get("request_digest") != digest:
                raise _ApiError(
                    "command_conflict",
                    "同一 command_id 的分支请求内容不同",
                    status=409,
                    details={"command_id": command_id},
                )
            receipt = dict(existing.get("receipt") or {})
            receipt["duplicate"] = True
            return 200, receipt
        metadata = payload.get("metadata")
        if metadata is not None and not isinstance(metadata, Mapping):
            raise _ApiError("invalid_metadata", "metadata 必须是对象")
        head = fork_branch(
            {
                "experiment_id": experiment_id,
                "branch_id": parent_key,
                "commit_id": payload.get("parent_commit_id", "HEAD"),
            },
            policy_patch=payload.get("policy_patch"),
            random_policy=payload.get("random_policy", "same"),
            store=store,
            branch_name=payload.get("branch_name"),
            metadata=metadata,
        )
        receipt = head.to_dict()
        receipt.update(
            {
                "command_id": command_id,
                "status": "committed",
                "duplicate": False,
            }
        )
        store.put_command(
            experiment_id,
            parent_key,
            command_id,
            {
                "command_id": command_id,
                "request_digest": digest,
                "op": "fork",
                "status": "committed",
                "experiment_id": experiment_id,
                "branch_id": parent_key,
                "commit_id": head.parent_commit_id,
                "receipt": receipt,
            },
            request_digest=digest,
            status="committed",
        )
        return 201, receipt

    return _run_route(execute)


# -- results and export ---------------------------------------------------
def _augment_row(
    row: Mapping[str, Any],
    branch: Mapping[str, Any],
    target_units: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    payload = dict(row.get("payload", {}))
    units_map = target_units or {}
    out = dict(row)
    out["branch_id"] = branch["branch_id"]
    out["branch"] = branch["branch"]
    out["source"] = {
        "commit_id": row["commit_id"],
        "kind": row["kind"],
        "query": payload.get("query") if row["kind"] == "moment" else row["channel"],
    }
    out["unit"] = "raw"
    if row["kind"] == "moment":
        out["valid"] = bool(payload.get("valid", False))
        out["reason"] = payload.get("reason")
        out["target_names"] = list(payload.get("target_names", []))
        out["units"] = {name: units_map.get(name, "raw") for name in out["target_names"]}
    elif row["kind"] == "window":
        out["unit"] = payload.get("unit", "normalized_quadrature")
        out["valid"] = bool(payload.get("valid", False))
        out["reason"] = payload.get("reason")
        out["dimension"] = "quadrature"
        out["axis"] = "window"
        out["quantized"] = bool(payload.get("quantized", False))
        out["exact_analog"] = bool(payload.get("exact_analog", True))
        out["triggers_control"] = bool(payload.get("triggers_control", False))
        out["device"] = payload.get("detector")
        out["window"] = [payload.get("start_s"), payload.get("stop_s")]
    else:
        if payload.get("unit") is not None:
            out["unit"] = payload.get("unit")
            out["dimension"] = payload.get("dimension")
            out["axis"] = payload.get("axis")
            out["valid"] = bool(payload.get("valid", True))
            out["reason"] = payload.get("reason")
            out["quantized"] = bool(payload.get("quantized", False))
            out["saturated"] = bool(payload.get("saturated", False))
            out["measured_s"] = payload.get("measured_s")
            out["available_s"] = payload.get("available_s")
            out["delivered_s"] = payload.get("delivered_s")
            out["model"] = payload.get("model")
            out["calibration_status"] = payload.get("calibration_status")
            out["config_fingerprint"] = payload.get("config_fingerprint")
            out["device"] = payload.get("instance")
        else:
            out["valid"] = True
            out["reason"] = None
    return out


@router.get("/experiments/{experiment_id}/branches/{branch}/results")
def results_query(
    experiment_id: str,
    branch: str,
    commit_id: str | None = Query(default=None),
    setting: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    start_slot: int | None = Query(default=None),
    end_slot: int | None = Query(default=None),
    limit: int = Query(default=100),
    cursor: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    device: str | None = Query(default=None),
    time_start_s: float | None = Query(default=None),
    time_end_s: float | None = Query(default=None),
    info_start_s: float | None = Query(default=None),
    info_end_s: float | None = Query(default=None),
) -> JSONResponse:
    def execute() -> tuple[int, dict[str, Any]]:
        store = _store()
        branch_row = store.get_branch(branch, experiment_id)
        target_units = store.observation_units(experiment_id)
        page = store.query_results(
            experiment_id,
            branch_row["branch_id"],
            commit_id=commit_id,
            setting=setting,
            channel=channel,
            start_slot=start_slot,
            end_slot=end_slot,
            limit=limit,
            cursor=cursor,
            kind=kind,
            device=device,
            time_start_s=time_start_s,
            time_end_s=time_end_s,
            info_start_s=info_start_s,
            info_end_s=info_end_s,
        )
        page = dict(page)
        page["rows"] = [
            _augment_row(row, branch_row, target_units) for row in page["rows"]
        ]
        page.update(
            {
                "experiment_id": experiment_id,
                "branch_id": branch_row["branch_id"],
                "branch": branch_row["branch"],
                "unit": "raw",
                "unit_convention": {
                    "default": "raw",
                    "target_units": dict(target_units),
                    "note": "后端数值按 raw 约定输出；dB 等换算由前端派生，不在此伪造单位。",
                },
                "filters": {
                    "commit_id": commit_id,
                    "setting": setting,
                    "channel": channel,
                    "start_slot": start_slot,
                    "end_slot": end_slot,
                    "kind": kind,
                    "device": device,
                    "time_start_s": time_start_s,
                    "time_end_s": time_end_s,
                    "info_start_s": info_start_s,
                    "info_end_s": info_end_s,
                },
            }
        )
        return 200, page

    return _run_route(execute)


@router.get("/experiments/{experiment_id}/branches/{branch}/waveforms")
def waveforms_query(
    experiment_id: str,
    branch: str,
    commit_id: str | None = Query(default=None),
    device: str | None = Query(default=None),
    slot_start: int | None = Query(default=None),
    slot_stop: int | None = Query(default=None),
    limit: int = Query(default=200),
) -> JSONResponse:
    def execute() -> tuple[int, dict[str, Any]]:
        store = _store()
        branch_row = store.get_branch(branch, experiment_id)
        page = store.query_waveforms(
            experiment_id,
            branch_row["branch_id"],
            commit_id=commit_id,
            device=device,
            slot_start=slot_start,
            slot_stop=slot_stop,
            limit=limit,
        )
        page.update(
            {
                "experiment_id": experiment_id,
                "branch_id": branch_row["branch_id"],
                "branch": branch_row["branch"],
            }
        )
        return 200, page

    return _run_route(execute)


@router.get("/experiments/{experiment_id}/branches/{branch}/export")
def export_get(
    experiment_id: str,
    branch: str,
    commit_id: str | None = Query(default=None),
    setting: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    kind: str | None = Query(default=None),
    device: str | None = Query(default=None),
    time_start_s: float | None = Query(default=None),
    time_end_s: float | None = Query(default=None),
    info_start_s: float | None = Query(default=None),
    info_end_s: float | None = Query(default=None),
    include_waveforms: bool = Query(default=True),
    format: str = Query(default="json"),
) -> Response:
    try:
        store = _store()
        branch_row = store.get_branch(branch, experiment_id)
        payload = export_branch(
            store,
            experiment_id,
            branch_row["branch_id"],
            commit_id=commit_id,
            setting=setting,
            channel=channel,
            kind=kind,
            device=device,
            time_start_s=time_start_s,
            time_end_s=time_end_s,
            info_start_s=info_start_s,
            info_end_s=info_end_s,
            include_waveforms=include_waveforms,
        )
        if format == "csv":
            branch_name = str(branch_row["branch"])
            return Response(
                content=export_to_csv(payload),
                media_type="text/csv",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="{experiment_id}-{branch_name}.csv"'
                    )
                },
            )
        if format != "json":
            raise _ApiError("invalid_request", "format 只能是 json 或 csv")
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001
        err = _raise_from(exc)
        return JSONResponse(status_code=err.status_code, content={"detail": err.detail})
    payload["rows"] = _json_safe(payload["rows"])
    return JSONResponse(status_code=200, content=_json_safe(payload))
