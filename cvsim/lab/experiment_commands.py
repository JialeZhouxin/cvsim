"""Ordered experiment commands: dedupe, single advancer, pause and recovery."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cvsim.lab.compute_gate import ComputeGate
from cvsim.lab.experiment_branch import BranchError, fork_branch
from cvsim.lab.experiment_export import compare_report
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    plan_digest,
    plan_recompute,
    recompute_feedback_session,
    recompute_readout,
)
from cvsim.lab.experiment_session import (
    Session,
    SessionError,
    Transition,
    advance,
    finish_session,
    open_session,
    pause_session,
    resume_session,
)
from cvsim.lab.experiment_store import (
    ExperimentStore,
    StoreError,
)
from cvsim.tdm.errors import TdmError

__all__ = [
    "TRANSPORT_KEYS",
    "CommandError",
    "CommandReceipt",
    "CommandService",
    "request_digest",
    "submit_command",
    "get_command",
    "default_service",
    "configure_default_service",
]

TRANSPORT_KEYS = frozenset(
    {
        "submitted_at",
        "timestamp",
        "received_at",
        "retry_at",
        "retry",
        "client_time",
        "transport",
        "poll",
    }
)
_BACKGROUND_OPS = {"begin", "continue", "resume", "run", "start"}
_SYNC_STEP_OPS = {"step_event": "event", "step_slot": "slot"}
_RECOMPUTE_SOURCE_KEYS = frozenset(
    {"detector", "device", "slot_start", "slot_stop", "setting", "repeat", "commit_id"}
)


class CommandError(TdmError):
    """Structured command error with stable code and diagnostics."""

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


class _StoredPlanView:
    """Minimal plan view rebuilt from a persisted recompute context."""

    def __init__(self, data: Mapping[str, Any]) -> None:
        self._data = copy.deepcopy(dict(data))
        self.category = str(self._data.get("category") or "")
        self.execution = str(self._data.get("execution") or "")
        self.operation = str(self._data.get("operation") or self.category)
        self.preview_kind = str(self._data.get("preview_kind") or "")
        self.requires_new_experiment = bool(
            self._data.get("requires_new_experiment", False)
        )

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)


@dataclass(frozen=True)
class CommandReceipt:
    command_id: str
    status: str
    experiment_id: str
    branch_id: str
    commit_id: str | None
    parent_commit_id: str | None
    version: int | None
    cursor: dict[str, Any] | None
    request_digest: str
    duplicate: bool = False
    detail: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "status": self.status,
            "experiment_id": self.experiment_id,
            "branch_id": self.branch_id,
            "commit_id": self.commit_id,
            "parent_commit_id": self.parent_commit_id,
            "version": self.version,
            "cursor": dict(self.cursor) if self.cursor else None,
            "request_digest": self.request_digest,
            "duplicate": bool(self.duplicate),
            "detail": dict(self.detail) if self.detail else None,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CommandReceipt:
        return cls(
            command_id=str(raw["command_id"]),
            status=str(raw["status"]),
            experiment_id=str(raw["experiment_id"]),
            branch_id=str(raw["branch_id"]),
            commit_id=raw.get("commit_id"),
            parent_commit_id=raw.get("parent_commit_id"),
            version=raw.get("version"),
            cursor=raw.get("cursor"),
            request_digest=str(raw.get("request_digest", "")),
            duplicate=bool(raw.get("duplicate", False)),
            detail=raw.get("detail"),
        )


def _canonical(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _canonical(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, complex):
        return {"$complex": [value.real, value.imag]}
    return value


def request_digest(experiment_id: str, branch_id: str, command: Mapping[str, Any]) -> str:
    """Digest of all execution semantics, excluding transport/retry fields."""

    semantic = {
        "experiment_id": str(experiment_id),
        "branch_id": str(branch_id),
    }
    for key, value in command.items():
        if key in TRANSPORT_KEYS:
            continue
        semantic[str(key)] = _canonical(value)
    blob = json.dumps(
        semantic, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _cursor_from_session(session: Session) -> dict[str, Any]:
    return {
        "setting": session.setting_name,
        "setting_index": session.setting_index,
        "phase": session.phase,
        "slot": session.run_state.slot,
        "event_index": session.run_state.event_index,
        "slot_open": bool(session.run_state.slot_open),
        "completed_slots": session.completed_slots,
    }


def _cursor_from_summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "setting": summary.get("setting"),
        "setting_index": summary.get("setting_index"),
        "phase": summary.get("phase"),
        "slot": summary.get("slot"),
        "event_index": summary.get("event_index"),
        "slot_open": summary.get("slot_open"),
        "completed_slots": summary.get("completed_slots"),
    }


class CommandService:
    """Command processor over one ExperimentStore with shared compute gate."""

    def __init__(
        self,
        store: ExperimentStore,
        *,
        gate: ComputeGate | None = None,
        worker_hook: Callable[[Mapping[str, Any]], None] | None = None,
        pause_timeout_s: float = 5.0,
        clock: Callable[[], float] = time.time,
        recover: bool = True,
    ) -> None:
        if not isinstance(store, ExperimentStore):
            raise TypeError("CommandService expects an ExperimentStore")
        self.store = store
        self.gate = gate or ComputeGate()
        self._worker_hook = worker_hook
        self._pause_timeout_s = float(pause_timeout_s)
        self._clock = clock
        self._lock = threading.RLock()
        self._branch_locks: dict[str, threading.RLock] = {}
        self._runners: dict[str, dict[str, Any]] = {}
        if recover:
            self.recover()

    def _branch_lock(self, branch_key: str) -> threading.RLock:
        with self._lock:
            lock = self._branch_locks.get(branch_key)
            if lock is None:
                lock = threading.RLock()
                self._branch_locks[branch_key] = lock
            return lock

    def _resolve_branch(self, experiment_id: str, branch_id: str) -> dict[str, Any]:
        try:
            return self.store.get_branch(branch_id, experiment_id)
        except StoreError as exc:
            raise CommandError(exc.code, exc.message, details=exc.details) from exc

    def _command_expected(self, cmd: Mapping[str, Any]) -> tuple[Any, Any, Any, bool]:
        nested = cmd.get("expected_head")
        if isinstance(nested, Mapping):
            expected_commit = nested.get(
                "commit_id", nested.get("head_commit_id", nested.get("parent_commit_id"))
            )
            expected_version = nested.get("version", nested.get("branch_version"))
            expected_cursor = nested.get(
                "cursor", nested.get("expected_cursor", cmd.get("expected_cursor"))
            )
            return expected_commit, expected_version, expected_cursor, True
        has_commit = any(
            key in cmd
            for key in (
                "expected_commit_id",
                "expected_commit",
                "head_commit_id",
                "parent_commit_id",
                "expected_head_commit_id",
            )
        )
        has_version = any(
            key in cmd for key in ("expected_version", "branch_version", "expected_head_version")
        )
        expected_commit = cmd.get(
            "expected_commit_id",
            cmd.get(
                "expected_commit",
                cmd.get(
                    "head_commit_id",
                    cmd.get("parent_commit_id", cmd.get("expected_head_commit_id")),
                ),
            ),
        )
        expected_version = cmd.get(
            "expected_version", cmd.get("branch_version", cmd.get("expected_head_version"))
        )
        expected_cursor = cmd.get("expected_cursor")
        return expected_commit, expected_version, expected_cursor, has_commit and has_version

    def _check_expected(
        self,
        session: Session,
        branch: Mapping[str, Any],
        cmd: Mapping[str, Any],
        *,
        require_cursor: bool = True,
    ) -> None:
        expected_commit, expected_version, expected_cursor, has_head = self._command_expected(cmd)
        if not has_head:
            raise CommandError(
                "invalid_command",
                "命令需要 expected_commit_id 与 expected_version（或 expected_head）",
            )
        current: dict[str, Any] = {
            "commit_id": branch.get("commit_id"),
            "version": branch.get("version"),
            "cursor": _cursor_from_session(session),
        }
        if current["commit_id"] != expected_commit or int(expected_version) != int(
            current["version"]
        ):
            raise CommandError(
                "head_conflict",
                "分支头版本或提交号与预期不一致",
                details={
                    "current": current,
                    "expected": {"commit_id": expected_commit, "version": expected_version},
                },
            )
        if require_cursor:
            if not isinstance(expected_cursor, Mapping):
                raise CommandError(
                    "invalid_command",
                    "命令需要 expected_cursor",
                    details={"current": current},
                )
            required = ("setting", "phase", "slot", "event_index", "slot_open")
            for key in required:
                if key not in expected_cursor:
                    raise CommandError(
                        "invalid_command",
                        f"expected_cursor 缺少字段 {key}",
                        details={"current": current},
                    )
            current_cursor: Mapping[str, Any] = current["cursor"]
            for key in required + ("completed_slots", "setting_index"):
                if key in expected_cursor and expected_cursor[key] != current_cursor[key]:
                    raise CommandError(
                        "cursor_conflict",
                        f"预期游标字段 {key} 与当前提交位置不一致",
                        details={"current": current, "expected_cursor": dict(expected_cursor)},
                    )

    def _load_current(
        self, experiment_id: str, branch: Mapping[str, Any]
    ) -> tuple[Session, dict[str, Any]]:
        branch_key = branch["branch_id"]
        if branch.get("commit_id") is None:
            try:
                prepared = self.store.get_prepared(experiment_id)
                engineering = self.store.get_engineering_prepared(experiment_id)
                exp = self.store.get_experiment(experiment_id)
            except StoreError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            start = dict((exp or {}).get("metadata", {}).get("start", {}) or {})
            # Stored prepared runs already have parameter overrides baked into
            # their design, so replaying the start payload must not reapply them.
            start.pop("parameter_overrides", None)
            try:
                session = open_session(
                    engineering if engineering is not None else prepared, None, start
                )
            except SessionError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            return session, {"commit_id": None, "version": 0}
        try:
            session = self.store.load_committed(branch_key)
        except StoreError as exc:
            raise CommandError(exc.code, exc.message, details=exc.details) from exc
        return session, {"commit_id": branch["commit_id"], "version": branch["version"]}

    def _record_to_receipt(
        self, record: Mapping[str, Any], *, duplicate: bool = False
    ) -> CommandReceipt:
        status = str(record.get("status", "unknown"))
        raw_receipt = record.get("receipt")
        if isinstance(raw_receipt, Mapping):
            if "experiment_id" in raw_receipt and "session_summary" in raw_receipt:
                # Stored by ExperimentStore.commit as a CommitReceipt.
                summary = raw_receipt.get("session_summary", {})
                return CommandReceipt(
                    command_id=str(raw_receipt.get("command_id") or record.get("command_id", "")),
                    status="committed",
                    experiment_id=str(raw_receipt["experiment_id"]),
                    branch_id=str(raw_receipt["branch_id"]),
                    commit_id=raw_receipt.get("commit_id"),
                    parent_commit_id=raw_receipt.get("parent_commit_id"),
                    version=raw_receipt.get("version"),
                    cursor=_cursor_from_summary(summary),
                    request_digest=str(
                        raw_receipt.get("request_digest", record.get("request_digest", ""))
                    ),
                    duplicate=duplicate,
                    detail={"commit": dict(raw_receipt)},
                )
            if "request_digest" in raw_receipt and "status" in raw_receipt:
                receipt = CommandReceipt.from_dict(raw_receipt)
                if duplicate:
                    receipt = CommandReceipt(
                        **{**receipt.to_dict(), "duplicate": True, "detail": receipt.detail}
                    )
                return receipt
        return CommandReceipt(
            command_id=str(record.get("command_id", "")),
            status=status,
            experiment_id=str(record.get("experiment_id", "")),
            branch_id=str(record.get("branch_id", "")),
            commit_id=record.get("commit_id"),
            parent_commit_id=record.get("parent_commit_id"),
            version=record.get("version"),
            cursor=record.get("cursor"),
            request_digest=str(record.get("request_digest", "")),
            duplicate=duplicate,
            detail=record.get("detail"),
        )

    def _existing_receipt(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        digest: str,
    ) -> CommandReceipt | None:
        record = self.store.get_command(experiment_id, branch_key, command_id)
        if record is None:
            return None
        if record.get("request_digest") != digest:
            raise CommandError(
                "command_conflict",
                "同一 command_id 的内容与已受理请求不同",
                details={"command_id": command_id},
            )
        return self._record_to_receipt(record, duplicate=True)

    def _persist_receipt(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        digest: str,
        op: str,
        receipt: CommandReceipt,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> CommandReceipt:
        record: dict[str, Any] = {
            "command_id": command_id,
            "request_digest": digest,
            "op": op,
            "status": receipt.status,
            "experiment_id": experiment_id,
            "branch_id": branch_key,
            "commit_id": receipt.commit_id,
            "parent_commit_id": receipt.parent_commit_id,
            "version": receipt.version,
            "cursor": receipt.cursor,
            "receipt": receipt.to_dict(),
        }
        if extra:
            record.update(dict(extra))
        self.store.put_command(
            experiment_id,
            branch_key,
            command_id,
            record,
            request_digest=digest,
            status=receipt.status,
        )
        return receipt

    def _active_runner(self, branch_key: str) -> dict[str, Any] | None:
        with self._lock:
            runner = self._runners.get(branch_key)
            if runner is not None and runner["thread"].is_alive():
                return runner
            return None

    def submit_command(
        self, experiment_id: str, branch_id: str, command: Mapping[str, Any]
    ) -> CommandReceipt:
        if not isinstance(command, Mapping):
            raise CommandError("invalid_command", "命令必须是对象")
        command_id = command.get("command_id")
        if not isinstance(command_id, str) or not command_id:
            raise CommandError("invalid_command", "命令需要非空 command_id")
        op = command.get("op", command.get("action", command.get("command")))
        if not isinstance(op, str) or not op:
            raise CommandError("invalid_command", "命令需要 op")
        op = op.lower()
        supported = (
            _BACKGROUND_OPS
            | set(_SYNC_STEP_OPS)
            | {"pause", "checkpoint", "cancel", "recompute"}
        )
        if op not in supported:
            raise CommandError("unsupported_command", f"不支持的命令 {op!r}")
        branch = self._resolve_branch(experiment_id, branch_id)
        branch_key = branch["branch_id"]
        digest = request_digest(experiment_id, branch_key, command)
        if op == "recompute":
            return self._recompute_command(
                experiment_id, branch_key, command_id, command, digest
            )
        # Fast dedupe path before taking any execution lock.
        with self._branch_lock(branch_key):
            existing = self._existing_receipt(experiment_id, branch_key, command_id, digest)
            if existing is not None:
                return existing
        if op in _SYNC_STEP_OPS:
            return self._step_command(experiment_id, branch_key, command_id, op, command, digest)
        if op == "checkpoint":
            return self._checkpoint_command(experiment_id, branch_key, command_id, command, digest)
        if op == "cancel":
            return self._cancel_command(experiment_id, branch_key, command_id, command, digest)
        if op == "pause":
            return self._pause_command(experiment_id, branch_key, command_id, command, digest)
        return self._start_background(
            experiment_id,
            branch_key,
            command_id,
            digest,
            command,
            op,
        )

    # -- synchronous step commands ---------------------------------------
    def _step_command(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        op: str,
        command: Mapping[str, Any],
        digest: str,
    ) -> CommandReceipt:
        unit = _SYNC_STEP_OPS[op]
        with self._branch_lock(branch_key):
            existing = self._existing_receipt(experiment_id, branch_key, command_id, digest)
            if existing is not None:
                return existing
            if self._active_runner(branch_key) is not None:
                raise CommandError("branch_busy", "分支正在后台推进，不能执行单步命令")
            branch = self._resolve_branch(experiment_id, branch_key)
            session, head = self._load_current(experiment_id, branch)
            self._check_expected(session, head, command)
            try:
                if session.phase == "paused":
                    session = resume_session(session).session
                transition = advance(session, unit=unit)
            except SessionError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            try:
                commit = self.store.commit(
                    {
                        "experiment_id": experiment_id,
                        "branch_id": branch_key,
                        "commit_id": head["commit_id"],
                        "version": head["version"],
                    },
                    transition,
                    {"command_id": command_id, "request_digest": digest},
                )
            except StoreError as exc:
                # A lost reply after durable commit still leaves the command
                # record persisted; return it as a duplicate on retry.
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            receipt = CommandReceipt(
                command_id=command_id,
                status="committed",
                experiment_id=experiment_id,
                branch_id=branch_key,
                commit_id=commit.commit_id,
                parent_commit_id=commit.parent_commit_id,
                version=commit.version,
                cursor=_cursor_from_session(transition.session),
                request_digest=digest,
                detail={
                    "commit": commit.to_dict(),
                    "transition_kind": transition.kind,
                    "records": len(transition.records),
                    "moment_results": len(transition.moment_results),
                },
            )
            self._persist_receipt(experiment_id, branch_key, command_id, digest, op, receipt)
            return receipt

    # -- checkpoint ------------------------------------------------------
    def _checkpoint_command(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        command: Mapping[str, Any],
        digest: str,
    ) -> CommandReceipt:
        with self._branch_lock(branch_key):
            existing = self._existing_receipt(experiment_id, branch_key, command_id, digest)
            if existing is not None:
                return existing
            if self._active_runner(branch_key) is not None:
                raise CommandError("branch_busy", "分支正在后台推进，不能保存检查点")
            branch = self._resolve_branch(experiment_id, branch_key)
            session, head = self._load_current(experiment_id, branch)
            self._check_expected(session, head, command)
            cursor_before = _cursor_from_session(session)
            transition = Transition(
                session=session,
                kind="checkpoint",
                setting=session.setting_name,
                slot=session.run_state.slot,
                event_index=session.run_state.event_index,
                slot_open=session.run_state.slot_open,
                completed_slots=session.completed_slots,
                phase=session.phase,
                records=(),
                moment_results=(),
                retained=session.last_retained,
                finalized=session.finalized,
            )
            try:
                commit = self.store.commit(
                    {
                        "experiment_id": experiment_id,
                        "branch_id": branch_key,
                        "commit_id": head["commit_id"],
                        "version": head["version"],
                    },
                    transition,
                    {"command_id": command_id, "request_digest": digest},
                )
            except StoreError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            name = command.get("name") or command.get("checkpoint_name")
            receipt = CommandReceipt(
                command_id=command_id,
                status="committed",
                experiment_id=experiment_id,
                branch_id=branch_key,
                commit_id=commit.commit_id,
                parent_commit_id=commit.parent_commit_id,
                version=commit.version,
                cursor=cursor_before,
                request_digest=digest,
                detail={
                    "commit": commit.to_dict(),
                    "checkpoint_name": name,
                    "no_physics": True,
                },
            )
            self._persist_receipt(
                experiment_id, branch_key, command_id, digest, "checkpoint", receipt
            )
            return receipt

    # -- recompute execution (P7B) ---------------------------------------
    @staticmethod
    def _recompute_source_mapping(
        experiment_id: str, branch_name: str, command: Mapping[str, Any]
    ) -> dict[str, Any]:
        nested = command.get("source")
        source: dict[str, Any] = {}
        if isinstance(nested, Mapping):
            source.update(dict(nested))
        else:
            for key in _RECOMPUTE_SOURCE_KEYS:
                if key in command:
                    source[key] = command[key]
        for key in _RECOMPUTE_SOURCE_KEYS:
            if key in command and key not in source:
                source[key] = command[key]
        source["experiment_id"] = experiment_id
        source["branch"] = branch_name
        return source

    def _validate_recompute(
        self,
        experiment_id: str,
        branch: Mapping[str, Any],
        command: Mapping[str, Any],
    ) -> tuple[Any, dict[str, Any], dict[str, Any], Any, str]:
        change = command.get("change")
        if not isinstance(change, Mapping):
            raise CommandError("invalid_command", "重算执行需要 change 对象")
        source_mapping = self._recompute_source_mapping(
            experiment_id, str(branch["branch"]), command
        )
        try:
            plan = plan_recompute(self.store, source_mapping, change)
        except RecomputeError as exc:
            raise CommandError(exc.code, exc.message, details=exc.details) from exc
        if plan.branch_id != branch["branch_id"]:
            raise CommandError(
                "head_conflict",
                "重算来源分支与当前分支不一致",
                details={"source_branch_id": plan.branch_id, "branch_id": branch["branch_id"]},
            )
        head_commit = branch.get("commit_id")
        head_version = int(branch.get("version", 0) or 0)
        if plan.commit_id != head_commit or int(plan.commit_version) != head_version:
            raise CommandError(
                "head_conflict",
                "重算预览针对旧版本的父提交，请重新预览后再执行",
                details={
                    "preview_commit_id": plan.commit_id,
                    "preview_commit_version": plan.commit_version,
                    "current_commit_id": head_commit,
                    "current_version": head_version,
                },
            )
        expected_digest = command.get("preview_digest")
        if not isinstance(expected_digest, str) or not expected_digest:
            raise CommandError("invalid_command", "重算执行需要 preview_digest")
        actual_digest = plan_digest(plan)
        if expected_digest != actual_digest:
            raise CommandError(
                "stale_preview",
                "预览摘要与当前冻结配置、变更或位置不一致；请重新预览后再执行",
                details={"expected": expected_digest, "actual": actual_digest},
            )
        if not plan.feasible or plan.execution == "reject":
            raise CommandError(
                plan.fallback_reason or "recompute_rejected",
                "重算预览判定不可行，拒绝执行并保留原实验",
                details={"plan": plan.to_dict()},
            )
        if (
            plan.requires_feedback_recompute
            and plan.preview_kind != "feedback_resim"
        ):
            raise CommandError(
                "requires_feedback_recompute",
                "工程读数驱动后续控制的前馈闭环尚未开放，已隔离该组合",
                details={"affected_controls": [dict(c) for c in plan.affected_controls]},
            )
        windows = command.get("windows")
        if (
            plan.category == "window"
            and plan.preview_kind != "feedback_resim"
            and not isinstance(windows, (list, tuple))
        ):
            raise CommandError("invalid_command", "window 重算执行需要 windows 数组")
        if plan.category == "policy":
            if plan.execution != "branch":
                raise CommandError("recompute_not_executable", "策略变更只能通过子分支执行")
        elif plan.preview_kind == "feedback_resim":
            allowed_feedback = {"window", "readout", "control_delay", "control_gain"}
            if plan.category not in allowed_feedback or plan.execution != "feedback_resim":
                raise CommandError(
                    "recompute_not_executable",
                    f"闭环重算计划不可执行：类别 {plan.category!r} / {plan.execution!r}",
                )
        elif plan.category == "window":
            if plan.execution != "offline_analysis":
                raise CommandError("recompute_not_executable", "窗口变更需要离线分析计划")
        elif plan.category in {"layout", "query"}:
            raise CommandError("recompute_not_executable", "仅布局或查询变化无需重算执行")
        elif plan.requires_new_experiment:
            if plan.category != "parameter":
                raise CommandError(
                    "derived_experiment_unsupported",
                    f"冻结配置类别 {plan.category!r} 的新建实验执行尚未开放，仅保留预览",
                    details={"category": plan.category},
                )
        elif (
            plan.category not in {"readout", "noop"}
            and plan.execution not in {"local", "full_recompute"}
        ):
            raise CommandError("recompute_not_executable", "当前重算计划不可直接执行")
        return plan, source_mapping, dict(change), windows, actual_digest

    @staticmethod
    def _bind_report_id(report_dict: dict[str, Any], command_id: str, digest: str) -> str:
        """Derive a command-bound report id so identical plans never collide."""

        base = str(report_dict.get("report_id") or "")
        canonical = json.dumps(
            {"base": base, "command_id": command_id, "request_digest": digest},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        bound = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
        report_dict["base_report_id"] = base
        report_dict["report_id"] = bound
        return bound

    @staticmethod
    def _derived_experiment_id(experiment_id: str, command_id: str) -> str:
        safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "-" for ch in command_id)
        safe = safe[:40] or "cmd"
        return f"{experiment_id}~r~{safe}"

    def _recompute_receipt(
        self,
        *,
        command_id: str,
        digest: str,
        experiment_id: str,
        branch_key: str,
        head: Mapping[str, Any],
        session: Session,
        context: Mapping[str, Any],
        plan: Any,
        detail: Mapping[str, Any],
        duplicate: bool = False,
        cursor: Mapping[str, Any] | None = None,
    ) -> CommandReceipt:
        return CommandReceipt(
            command_id=command_id,
            status="completed",
            experiment_id=experiment_id,
            branch_id=branch_key,
            commit_id=head.get("commit_id"),
            parent_commit_id=head.get("commit_id"),
            version=int(head.get("version", 0) or 0),
            cursor=(
                dict(cursor) if cursor is not None else _cursor_from_session(session)
            ),
            request_digest=digest,
            duplicate=duplicate,
            detail={
                "kind": "recompute",
                "category": plan.category if hasattr(plan, "category") else context.get("category"),
                "execution": (
                    plan.execution if hasattr(plan, "execution") else context.get("execution")
                ),
                "plan": plan.to_dict() if hasattr(plan, "to_dict") else None,
                "original_unchanged": True,
                **dict(detail),
            },
        )

    def _recompute_record(
        self,
        *,
        command_id: str,
        digest: str,
        experiment_id: str,
        branch_key: str,
        head: Mapping[str, Any],
        session: Session,
        context: Mapping[str, Any],
        status: str,
        receipt: CommandReceipt | None,
        error: Mapping[str, Any] | None = None,
        cursor: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "command_id": command_id,
            "request_digest": digest,
            "op": "recompute",
            "status": status,
            "experiment_id": experiment_id,
            "branch_id": branch_key,
            "commit_id": head.get("commit_id"),
            "parent_commit_id": head.get("commit_id"),
            "version": int(head.get("version", 0) or 0),
            "cursor": (
                dict(cursor) if cursor is not None else _cursor_from_session(session)
            ),
            "receipt": receipt.to_dict() if receipt is not None else None,
            "recompute_context": dict(context),
            "error": dict(error) if error else None,
        }

    def _store_recompute_record(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        digest: str,
        record: Mapping[str, Any],
    ) -> None:
        try:
            self.store.put_command(
                experiment_id,
                branch_key,
                command_id,
                record,
                request_digest=digest,
                status=str(record.get("status", "running")),
            )
        except StoreError as exc:
            raise CommandError(exc.code, exc.message, details=exc.details) from exc

    def _find_recompute_side_effect(
        self,
        *,
        experiment_id: str,
        branch: Mapping[str, Any],
        command_id: str,
        digest: str,
        context: Mapping[str, Any],
        plan: Any,
    ) -> dict[str, Any] | None:
        if plan.category == "policy":
            for item in self.store.list_branches(experiment_id):
                meta = item.get("metadata") or {}
                if (
                    meta.get("source_command_id") == command_id
                    and meta.get("request_digest") == digest
                    and item.get("branch") != branch.get("branch")
                ):
                    return {"branch": item}
            return None
        if plan.requires_new_experiment:
            new_id = self._derived_experiment_id(experiment_id, command_id)
            new_exp = self.store.get_experiment(new_id)
            if plan.preview_kind == "feedback_resim":
                if new_exp is None:
                    return None
                meta = new_exp.get("metadata") or {}
                if (
                    meta.get("source_command_id") != command_id
                    or meta.get("request_digest") != digest
                ):
                    raise CommandError(
                        "command_conflict",
                        f"派生实验 {new_id!r} 已存在但来源与本次命令不一致",
                        details={"new_experiment_id": new_id},
                    )
                report_item = None
                for item in self.store.list_reports(
                    experiment_id, branch["branch_id"], include_payload=True
                ):
                    payload = item.get("payload") or {}
                    execution = payload.get("execution") if isinstance(payload, Mapping) else None
                    if (
                        isinstance(execution, Mapping)
                        and execution.get("command_id") == command_id
                        and execution.get("request_digest") == digest
                    ):
                        report_item = item
                        break
                if report_item is None:
                    # Experiment was created before a crash; let the normal
                    # execution path resume from its last committed head.
                    return None
                return {
                    "new_experiment_id": new_id,
                    "experiment": new_exp,
                    "report": report_item,
                }
            if new_exp is None:
                return None
            meta = new_exp.get("metadata") or {}
            if (
                meta.get("source_command_id") == command_id
                and meta.get("request_digest") == digest
            ):
                return {"new_experiment_id": new_id, "experiment": new_exp}
            raise CommandError(
                "command_conflict",
                f"派生实验 {new_id!r} 已存在但来源与本次命令不一致",
                details={"new_experiment_id": new_id},
            )
        for item in self.store.list_reports(
            experiment_id, branch["branch_id"], include_payload=True
        ):
            payload = item.get("payload") or {}
            execution = payload.get("execution") if isinstance(payload, Mapping) else None
            if (
                isinstance(execution, Mapping)
                and execution.get("command_id") == command_id
                and execution.get("request_digest") == digest
            ):
                return {"report": item}
        return None

    @staticmethod
    def _recompute_context_plan(context: Mapping[str, Any]) -> _StoredPlanView:
        plan_data = context.get("plan")
        if isinstance(plan_data, Mapping):
            data = dict(plan_data)
            for key in ("category", "execution", "operation", "preview_kind",
                        "requires_new_experiment"):
                if key in context and key not in data:
                    data[key] = context[key]
            return _StoredPlanView(data)
        category = str(context.get("category") or "")
        execution = str(context.get("execution") or "")
        preview_kind = str(context.get("preview_kind") or "")
        if not preview_kind and execution == "feedback_resim":
            preview_kind = "feedback_resim"
        requires_new = (
            bool(context.get("requires_new_experiment"))
            if "requires_new_experiment" in context
            else category == "parameter"
            or execution == "feedback_resim"
            or preview_kind == "feedback_resim"
        )
        return _StoredPlanView(
            {
                "category": category,
                "execution": execution,
                "operation": str(context.get("operation") or category),
                "preview_kind": preview_kind,
                "requires_new_experiment": requires_new,
            }
        )

    @staticmethod
    def _side_effect_detail(
        found: Mapping[str, Any], experiment_id: str
    ) -> dict[str, Any]:
        if "report" in found:
            report_item = found["report"]
            payload = dict(report_item.get("payload") or {})
            comparison = payload.get("comparison")
            summary = (comparison or {}).get("summary") or {}
            detail: dict[str, Any] = {
                "report_id": report_item.get("report_id"),
                "report": payload,
                "comparison": comparison,
                "fallback_position": summary.get("fallback_position"),
                "first_divergence": summary.get("first_divergence"),
            }
            if "new_experiment_id" in found:
                detail["new_experiment_id"] = found.get("new_experiment_id")
                detail["experiment"] = found.get("experiment")
                detail["parent"] = (
                    (found.get("experiment") or {}).get("metadata") or {}
                ).get("parent")
            return detail
        if "branch" in found:
            child = found["branch"]
            meta = child.get("metadata") or {}
            return {
                "branch": {
                    "experiment_id": experiment_id,
                    "branch_id": child["branch_id"],
                    "branch": child["branch"],
                    "parent_branch_id": child.get("parent_branch_id"),
                    "parent_commit_id": child.get("fork_commit_id"),
                    "start_commit_id": child.get("fork_commit_id"),
                    "commit_id": child.get("commit_id"),
                    "version": child.get("version"),
                    "policy": meta.get("policy"),
                    "policy_version": meta.get("policy_version"),
                    "random_policy": meta.get("random_policy"),
                    "metadata": meta,
                },
                "parent": meta.get("parent"),
            }
        return {
            "new_experiment_id": found.get("new_experiment_id"),
            "parent": (
                (found.get("experiment") or {}).get("metadata") or {}
            ).get("parent"),
            "experiment": found.get("experiment"),
        }

    def _persist_recompute_result(
        self,
        *,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        digest: str,
        head: Mapping[str, Any],
        session: Session,
        context: Mapping[str, Any],
        plan: Any,
        detail: Mapping[str, Any],
        duplicate: bool = False,
        cursor: Mapping[str, Any] | None = None,
    ) -> CommandReceipt:
        receipt = self._recompute_receipt(
            command_id=command_id,
            digest=digest,
            experiment_id=experiment_id,
            branch_key=branch_key,
            head=head,
            session=session,
            context=context,
            plan=plan,
            detail=detail,
            duplicate=duplicate,
            cursor=cursor,
        )
        record = self._recompute_record(
            command_id=command_id,
            digest=digest,
            experiment_id=experiment_id,
            branch_key=branch_key,
            head=head,
            session=session,
            context=context,
            status="completed",
            receipt=receipt,
            cursor=cursor,
        )
        self._store_recompute_record(experiment_id, branch_key, command_id, digest, record)
        return receipt

    def _execute_recompute_plan(
        self,
        *,
        experiment_id: str,
        branch: Mapping[str, Any],
        command_id: str,
        digest: str,
        context: Mapping[str, Any],
        plan: Any,
    ) -> dict[str, Any]:
        branch_key = branch["branch_id"]
        change = context.get("change") or {}
        # -- policy branch --------------------------------------------------
        if plan.category == "policy":
            raw_patch = change.get("policy_patch")
            if raw_patch is None:
                raw_patch = {
                    key: value
                    for key, value in change.items()
                    if key
                    not in {
                        "kind",
                        "type",
                        "category",
                        "effective_from_slot",
                        "effective_slot",
                    }
                }
            policy_patch = dict(raw_patch) if isinstance(raw_patch, Mapping) else {}
            policy_patch["effective_from_slot"] = int(plan.change_summary["effective_from_slot"])
            branch_name = context.get("branch_name") or f"recompute-{command_id}"
            parent_meta = {
                "experiment_id": experiment_id,
                "branch": plan.branch,
                "commit_id": plan.commit_id,
                "commit_version": plan.commit_version,
            }
            meta = {
                "source_command_id": command_id,
                "request_digest": digest,
                "preview_digest": context.get("preview_digest"),
                "parent": parent_meta,
                "change": plan.change_summary,
                "change_digest": plan.change_digest,
                "recompute_category": plan.category,
                "recompute_operation": plan.operation,
                "fallback_reason": plan.fallback_reason,
                "checkpoint_slot": plan.checkpoint_slot,
                "history_start_slot": plan.history_start_slot,
                "effective_from_slot": plan.effective_from_slot,
                "model_effective_slot": plan.model_effective_slot,
                "first_affected_slot": plan.first_affected_slot,
                "first_affected_event": plan.first_affected_event,
                "recomputed_from_slot": (
                    plan.recomputed_from_slot
                    if plan.recomputed_from_slot is not None
                    else plan.history_start_slot
                ),
                "replayed_prefix_slots": (
                    max(0, int(plan.history_start_slot or 0) - int(plan.checkpoint_slot or 0))
                    if plan.checkpoint_slot is not None
                    else int(plan.history_start_slot or 0)
                ),
                "truly_reused_slots": int(plan.checkpoint_slot or 0)
                if plan.checkpoint_slot is not None
                else 0,
            }
            try:
                head = fork_branch(
                    {
                        "experiment_id": experiment_id,
                        "branch_id": branch_key,
                        "commit_id": plan.commit_id,
                    },
                    policy_patch=policy_patch,
                    random_policy=plan.change_summary.get("random_policy", "same"),
                    store=self.store,
                    branch_name=branch_name,
                    metadata=meta,
                )
            except BranchError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            return {
                "branch": head.to_dict(),
                "parent": parent_meta,
                "fallback_position": meta,
            }
        # -- closed-loop feedback resimulation -------------------------------
        if plan.preview_kind == "feedback_resim":
            new_id = self._derived_experiment_id(experiment_id, command_id)
            parent_meta = {
                "experiment_id": experiment_id,
                "branch": plan.branch,
                "branch_id": plan.branch_id,
                "commit_id": plan.commit_id,
                "commit_version": plan.commit_version,
            }
            try:
                report = recompute_feedback_session(
                    self.store,
                    plan,
                    command_id=command_id,
                    digest=digest,
                    experiment_id=new_id,
                )
            except RecomputeError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            report_dict = report.to_dict()
            first_slot = (
                plan.model_effective_slot
                if plan.model_effective_slot is not None
                else (
                    plan.first_affected_control_target.get("target_slot")
                    if isinstance(plan.first_affected_control_target, Mapping)
                    else plan.first_affected_slot
                )
            )
            comparison = compare_report(
                report_dict,
                first_affected={
                    "slot": first_slot,
                    "event": plan.first_affected_event,
                    "time_s": (first_slot * report.source.slot_period_s)
                    if first_slot is not None
                    else plan.first_affected_time_s,
                    "source": "plan",
                },
                slot_period_s=report.source.slot_period_s,
            )
            report_dict["comparison"] = comparison
            report_dict["execution"] = {
                "command_id": command_id,
                "request_digest": digest,
                "preview_digest": context.get("preview_digest"),
                "category": plan.category,
                "operation": plan.operation,
                "execution": "feedback_resim",
                "preview_kind": plan.preview_kind,
                "plan": plan.to_dict(),
                "parent_commit_id": branch["commit_id"],
                "parent_version": int(branch["version"]),
                "new_experiment_id": new_id,
            }
            self._bind_report_id(report_dict, command_id, digest)
            stored = self.store.put_report(
                experiment_id,
                branch["branch_id"],
                report_dict["report_id"],
                report_dict,
                kind="recompute_feedback",
            )
            new_exp = self.store.get_experiment(new_id)
            return {
                "report_id": stored["report_id"],
                "report": report_dict,
                "comparison": comparison,
                "new_experiment_id": new_id,
                "experiment": new_exp,
                "parent": parent_meta,
                "fallback_position": comparison["summary"]["fallback_position"],
                "first_divergence": comparison["summary"]["first_divergence"],
            }
        # -- derived experiment for frozen design parameter change ----------
        if plan.requires_new_experiment:
            from cvsim.lab.network_run import prepare_run
            from cvsim.tdm.network_io import dump_design, parse_design

            new_id = self._derived_experiment_id(experiment_id, command_id)
            existing = self.store.get_experiment(new_id)
            parent_meta = {
                "experiment_id": experiment_id,
                "branch": plan.branch,
                "commit_id": plan.commit_id,
                "commit_version": plan.commit_version,
            }
            if existing is not None:
                e_meta = existing.get("metadata") or {}
                if (
                    e_meta.get("source_command_id") != command_id
                    or e_meta.get("request_digest") != digest
                ):
                    raise CommandError(
                        "command_conflict",
                        f"派生实验 {new_id!r} 已存在且来源不同",
                        details={"new_experiment_id": new_id},
                    )
                return {"new_experiment_id": new_id, "parent": parent_meta}
            prepared = self.store.get_prepared(experiment_id)
            if self.store.get_engineering_prepared(experiment_id) is not None:
                raise CommandError(
                    "derived_experiment_unsupported",
                    "工程配置冻结后的参数变更派生实验尚未开放，仅保留预览与原实验",
                    details={"category": plan.category},
                )
            design_raw = dump_design(prepared.design)
            instance_id = change.get("instance")
            param = change.get("param")
            value = change.get("value")
            found = False
            for inst in design_raw.get("network", {}).get("instances", []):
                if inst.get("id") == instance_id:
                    inst.setdefault("params", {})[str(param)] = value
                    found = True
                    break
            if not found:
                raise CommandError(
                    "unknown_instance",
                    f"派生实验中找不到实例 {instance_id!r}",
                    details={"instance": instance_id},
                )
            try:
                derived = prepare_run(parse_design(design_raw), prepared.settings)
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", "invalid_derived_config")
                raise CommandError(code, f"派生实验准备失败：{exc}") from exc
            metadata = {
                "parent": parent_meta,
                "parent_experiment_id": experiment_id,
                "parent_branch": plan.branch,
                "parent_commit_id": plan.commit_id,
                "parent_commit_version": plan.commit_version,
                "source_command_id": command_id,
                "request_digest": digest,
                "preview_digest": context.get("preview_digest"),
                "change": plan.change_summary,
                "change_digest": plan.change_digest,
                "recompute_category": plan.category,
                "recompute_operation": plan.operation,
                "recompute_execution": plan.execution,
                "fallback_reason": plan.fallback_reason,
            }
            try:
                self.store.create_experiment(new_id, derived, metadata=metadata)
            except StoreError as exc:
                if exc.code == "experiment_exists":
                    # A concurrent retry created it first; verify provenance.
                    race = self.store.get_experiment(new_id)
                    r_meta = (race or {}).get("metadata") or {}
                    if (
                        r_meta.get("source_command_id") == command_id
                        and r_meta.get("request_digest") == digest
                    ):
                        return {
                            "new_experiment_id": new_id,
                            "parent": parent_meta,
                            "experiment": race,
                        }
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            return {
                "new_experiment_id": new_id,
                "parent": parent_meta,
                "experiment": self.store.get_experiment(new_id),
            }
        # -- offline window re-extraction / readout report -------------------
        if plan.category == "window":
            from cvsim.lab.experiment_analysis import (
                AnalysisError,
                analyze_windows,
                resolve_analysis_source,
            )

            source_mapping = dict(context.get("source") or {})
            analysis_request = {
                k: v
                for k, v in source_mapping.items()
                if k not in {"experiment_id", "branch"}
            }
            try:
                source = resolve_analysis_source(
                    self.store, experiment_id, branch["branch"], analysis_request
                )
                report = analyze_windows(self.store, source, context.get("windows"))
            except AnalysisError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            report_dict = report.to_dict()
            comparison = compare_report(
                report_dict,
                first_affected={
                    "slot": source.slot_start,
                    "event": None,
                    "time_s": source.slot_start * source.slot_period_s,
                    "source": "selection",
                },
                slot_period_s=source.slot_period_s,
            )
            report_dict["comparison"] = comparison
            report_dict["execution"] = {
                "command_id": command_id,
                "request_digest": digest,
                "preview_digest": context.get("preview_digest"),
                "category": "window",
                "execution": "offline_analysis",
                "plan": plan.to_dict(),
                "parent_commit_id": branch["commit_id"],
                "parent_version": int(branch["version"]),
            }
            self._bind_report_id(report_dict, command_id, digest)
            stored = self.store.put_report(
                experiment_id, branch["branch_id"], report_dict["report_id"], report_dict,
                kind="analysis_window",
            )
            return {
                "report_id": stored["report_id"],
                "report": report_dict,
                "comparison": comparison,
                "fallback_position": comparison["summary"]["fallback_position"],
                "first_divergence": comparison["summary"]["first_divergence"],
            }
        # -- readout local/full refinement or zero change ---------------------
        if plan.category in {"readout", "noop"} and (
            plan.category == "readout"
            or "patch" in (plan.change_summary or {})
        ):
            try:
                report = recompute_readout(self.store, plan)
            except RecomputeError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            report_dict = report.to_dict()
            comparison = compare_report(
                report_dict,
                first_affected={
                    "slot": plan.model_effective_slot
                    if plan.model_effective_slot is not None
                    else plan.first_affected_slot,
                    "event": plan.first_affected_event,
                    "time_s": plan.first_affected_time_s,
                    "source": "plan",
                },
                slot_period_s=report.source.slot_period_s,
            )
            report_dict["comparison"] = comparison
            report_dict["execution"] = {
                "command_id": command_id,
                "request_digest": digest,
                "preview_digest": context.get("preview_digest"),
                "category": plan.category,
                "operation": plan.operation,
                "execution": plan.execution,
                "plan": plan.to_dict(),
                "parent_commit_id": branch["commit_id"],
                "parent_version": int(branch["version"]),
            }
            self._bind_report_id(report_dict, command_id, digest)
            stored = self.store.put_report(
                experiment_id, branch["branch_id"], report_dict["report_id"], report_dict,
                kind="recompute_readout",
            )
            return {
                "report_id": stored["report_id"],
                "report": report_dict,
                "comparison": comparison,
                "fallback_position": comparison["summary"]["fallback_position"],
                "first_divergence": comparison["summary"]["first_divergence"],
            }
        raise CommandError(
            "recompute_not_executable",
            f"当前重算类别 {plan.category!r} / 执行方式 {plan.execution!r} 不能直接执行",
        )

    def _recompute_command(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        command: Mapping[str, Any],
        digest: str,
    ) -> CommandReceipt:
        with self._branch_lock(branch_key):
            existing = self.store.get_command(experiment_id, branch_key, command_id)
            if existing is not None:
                if existing.get("request_digest") != digest:
                    raise CommandError(
                        "command_conflict",
                        "同一 command_id 的内容与已受理请求不同",
                        details={"command_id": command_id},
                    )
                if existing.get("op") == "recompute" and existing.get("receipt"):
                    received = dict(existing["receipt"])
                    received["duplicate"] = True
                    return CommandReceipt.from_dict(received)
                if existing.get("op") != "recompute" or not existing.get("recompute_context"):
                    raise CommandError(
                        "command_conflict",
                        "同一 command_id 已用于其它类型命令",
                        details={"command_id": command_id},
                    )
            if self._active_runner(branch_key) is not None:
                raise CommandError("branch_busy", "分支正在后台推进，不能执行重算")
            branch = self._resolve_branch(experiment_id, branch_key)
            session, head = self._load_current(experiment_id, branch)
            stored_context: dict[str, Any] | None = None
            if existing is not None and existing.get("recompute_context"):
                stored_context = dict(existing["recompute_context"])
                stored_plan = self._recompute_context_plan(stored_context)
                found = self._find_recompute_side_effect(
                    experiment_id=experiment_id,
                    branch=branch,
                    command_id=command_id,
                    digest=digest,
                    context=stored_context,
                    plan=stored_plan,
                )
                if found is not None:
                    # Same command id/digest already produced its side effect:
                    # return the original result even if the branch head moved.
                    recovered_head = {
                        "commit_id": existing.get("commit_id", head.get("commit_id")),
                        "version": int(
                            existing.get("version", head.get("version", 0)) or 0
                        ),
                    }
                    return self._persist_recompute_result(
                        experiment_id=experiment_id,
                        branch_key=branch_key,
                        command_id=command_id,
                        digest=digest,
                        head=recovered_head,
                        session=session,
                        context=stored_context,
                        plan=stored_plan,
                        detail=self._side_effect_detail(found, experiment_id),
                        duplicate=True,
                        cursor=existing.get("cursor")
                        if isinstance(existing.get("cursor"), Mapping)
                        else None,
                    )
            self._check_expected(session, head, command)
            if stored_context is not None:
                # A previous attempt persisted the intent before its side
                # effect; revalidate against the current head before executing.
                context = stored_context
                change = context.get("change")
                source_mapping = context.get("source")
                windows = context.get("windows")
                expected_digest = context.get("preview_digest")
                replay_command = {
                    "change": change,
                    "source": source_mapping,
                    "windows": windows,
                    "preview_digest": expected_digest,
                }
                plan, source_mapping, change, windows, actual_digest = self._validate_recompute(
                    experiment_id, branch, replay_command
                )
                validated = (plan, source_mapping, change, windows, actual_digest)
            else:
                validated = self._validate_recompute(experiment_id, branch, command)
            plan, source_mapping, change, windows, actual_digest = validated
            context = {
                "experiment_id": experiment_id,
                "branch": str(branch["branch"]),
                "branch_id": branch_key,
                "source": source_mapping,
                "change": change,
                "windows": windows,
                "branch_name": command.get("branch_name"),
                "preview_digest": actual_digest,
                "category": plan.category,
                "operation": plan.operation,
                "preview_kind": plan.preview_kind,
                "requires_new_experiment": bool(plan.requires_new_experiment),
                "plan": plan.to_dict(),
                "execution": plan.execution,
            }
            pending = self._recompute_record(
                command_id=command_id,
                digest=digest,
                experiment_id=experiment_id,
                branch_key=branch_key,
                head=head,
                session=session,
                context=context,
                status="running",
                receipt=None,
            )
            self._store_recompute_record(
                experiment_id, branch_key, command_id, digest, pending
            )
            try:
                detail = self._execute_recompute_plan(
                    experiment_id=experiment_id,
                    branch=branch,
                    command_id=command_id,
                    digest=digest,
                    context=context,
                    plan=plan,
                )
            except Exception as exc:
                code = getattr(exc, "code", "recompute_failed")
                message = getattr(exc, "message", str(exc))
                with contextlib.suppress(CommandError):
                    self._store_recompute_record(
                        experiment_id,
                        branch_key,
                        command_id,
                        digest,
                        {
                            **pending,
                            "status": "failed",
                            "error": {"code": code, "message": message},
                        },
                    )
                if isinstance(exc, CommandError):
                    raise
                raise CommandError(
                    code, message, details=getattr(exc, "details", None) or {}
                ) from exc
            return self._persist_recompute_result(
                experiment_id=experiment_id,
                branch_key=branch_key,
                command_id=command_id,
                digest=digest,
                head=head,
                session=session,
                context=context,
                plan=plan,
                detail=detail,
                duplicate=False,
            )

    # -- background execution -------------------------------------------
    def _start_background(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        digest: str,
        command: Mapping[str, Any],
        op: str,
    ) -> CommandReceipt:
        with self._branch_lock(branch_key):
            existing = self._existing_receipt(experiment_id, branch_key, command_id, digest)
            if existing is not None:
                return existing
            if self._active_runner(branch_key) is not None:
                raise CommandError("branch_busy", "分支已有后台推进者")
            branch = self._resolve_branch(experiment_id, branch_key)
            session, head = self._load_current(experiment_id, branch)
            self._check_expected(session, head, command)
            if session.phase in ("completed", "cancelled"):
                raise CommandError(
                    "session_finished",
                    f"会话处于 {session.phase}，不能继续推进",
                    details={
                        "current": {
                            "commit_id": head["commit_id"],
                            "version": head["version"],
                            "cursor": _cursor_from_session(session),
                        }
                    },
                )
            owner = f"branch:{branch_key}"
            if not self.gate.try_acquire(owner):
                raise CommandError(
                    "compute_busy",
                    "计算名额已被其它任务占用",
                    details={"owner": self.gate.owner},
                )
            accepted = CommandReceipt(
                command_id=command_id,
                status="accepted",
                experiment_id=experiment_id,
                branch_id=branch_key,
                commit_id=head["commit_id"],
                parent_commit_id=head["commit_id"],
                version=head["version"],
                cursor=_cursor_from_session(session),
                request_digest=digest,
                detail={"op": op},
            )
            runner = {
                "command_id": command_id,
                "digest": digest,
                "pause_event": threading.Event(),
                "cancel_event": threading.Event(),
                "done": threading.Event(),
                "thread": None,
                "head": head,
                "session": session,
                "error": None,
            }
            self._persist_receipt(experiment_id, branch_key, command_id, digest, op, accepted)
            thread = threading.Thread(
                target=self._run_worker,
                args=(experiment_id, branch_key, command_id, digest, op, runner, session, head),
                daemon=True,
                name=f"experiment-{branch_key}-{command_id[:8]}",
            )
            runner["thread"] = thread
            with self._lock:
                self._runners[branch_key] = runner
            try:
                thread.start()
            except Exception:
                self.gate.release(owner)
                with self._lock:
                    self._runners.pop(branch_key, None)
                raise
            return accepted

    def _run_worker(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        digest: str,
        op: str,
        runner: dict[str, Any],
        session: Session,
        head: dict[str, Any],
    ) -> None:
        owner = f"branch:{branch_key}"
        pause_event: threading.Event = runner["pause_event"]
        cancel_event: threading.Event = runner["cancel_event"]
        status = "paused"
        error: dict[str, Any] | None = None
        try:
            if session.phase == "paused":
                resumed = resume_session(session)
                session = resumed.session
            while True:
                if cancel_event.is_set() or pause_event.is_set():
                    break
                if session.phase in ("completed", "cancelled"):
                    break
                acc_records: list[dict[str, Any]] = []
                acc_moments: list[dict[str, Any]] = []
                eng_records: list[dict[str, Any]] = []
                eng_windows: list[dict[str, Any]] = []
                eng_waveforms: list[dict[str, Any]] = []
                eng_controls: list[dict[str, Any]] = []
                eng_events: list[dict[str, Any]] = []
                eng_visible: dict[str, Any] | None = None
                retained: dict[str, Any] | None = None
                progressed = False
                # Execute one complete slot (or stop at pause/cancel event boundary).
                while True:
                    if pause_event.is_set() or cancel_event.is_set():
                        break
                    if session.phase in ("completed", "cancelled"):
                        break
                    try:
                        transition = advance(session, unit="event")
                    except SessionError as exc:
                        # Settled at last setting: finish below.  Any other
                        # session error must surface as a failed command instead
                        # of retrying the same cursor forever.
                        if exc.code == "session_settled":
                            break
                        raise
                    progressed = True
                    acc_records.extend(transition.records)
                    acc_moments.extend(transition.moment_results)
                    if transition.engineering is not None:
                        eng = transition.engineering
                        eng_records.extend(eng.get("records", []))
                        eng_windows.extend(eng.get("windows", []))
                        eng_waveforms.extend(eng.get("waveforms", []))
                        eng_controls.extend(eng.get("controls", []))
                        eng_events.extend(eng.get("events", []))
                        if eng.get("visible") is not None:
                            eng_visible = dict(eng["visible"])
                    if transition.retained is not None:
                        retained = transition.retained
                    session = transition.session
                    if self._worker_hook is not None:
                        self._worker_hook(
                            {
                                "branch": branch_key,
                                "command_id": command_id,
                                "session": session,
                                "transition": transition,
                                "records": len(acc_records),
                            }
                        )
                    if session.settled:
                        break
                    if not session.run_state.slot_open:
                        break
                if progressed:
                    kind = (
                        "settled"
                        if session.settled
                        else ("paused" if pause_event.is_set() else "slot")
                    )
                    transition = Transition(
                        session=session,
                        kind=kind,
                        setting=session.setting_name,
                        slot=session.run_state.slot,
                        event_index=session.run_state.event_index,
                        slot_open=session.run_state.slot_open,
                        completed_slots=session.completed_slots,
                        phase=session.phase,
                        records=tuple(acc_records),
                        moment_results=tuple(acc_moments),
                        retained=retained,
                        finalized=session.finalized,
                        engineering=None
                        if not (
                            eng_records
                            or eng_windows
                            or eng_waveforms
                            or eng_controls
                            or eng_events
                        )
                        else {
                            "records": eng_records,
                            "windows": eng_windows,
                            "waveforms": eng_waveforms,
                            "controls": eng_controls,
                            "events": eng_events,
                            "visible": eng_visible,
                        },
                    )
                    try:
                        commit = self.store.commit(
                            {
                                "experiment_id": experiment_id,
                                "branch_id": branch_key,
                                "commit_id": head["commit_id"],
                                "version": head["version"],
                            },
                            transition,
                        )
                    except StoreError as exc:
                        error = {"code": exc.code, "message": exc.message, "details": exc.details}
                        status = "failed"
                        break
                    head = {"commit_id": commit.commit_id, "version": commit.version}
                    runner["head"] = head
                    runner["session"] = session
                    receipt = CommandReceipt(
                        command_id=command_id,
                        status="running",
                        experiment_id=experiment_id,
                        branch_id=branch_key,
                        commit_id=commit.commit_id,
                        parent_commit_id=commit.parent_commit_id,
                        version=commit.version,
                        cursor=_cursor_from_session(session),
                        request_digest=digest,
                        detail={"commits": 1, "progress": session.completed_slots},
                    )
                    self._persist_receipt(
                        experiment_id, branch_key, command_id, digest, op, receipt
                    )
                if cancel_event.is_set() or pause_event.is_set():
                    break
                if session.settled:
                    if session.setting_index + 1 >= len(session.prepared_effective.setting_runs):
                        finished = finish_session(session, "completed")
                        try:
                            commit = self.store.commit(
                                {
                                    "experiment_id": experiment_id,
                                    "branch_id": branch_key,
                                    "commit_id": head["commit_id"],
                                    "version": head["version"],
                                },
                                finished,
                            )
                        except StoreError as exc:
                            error = {
                                "code": exc.code,
                                "message": exc.message,
                                "details": exc.details,
                            }
                            status = "failed"
                            break
                        head = {"commit_id": commit.commit_id, "version": commit.version}
                        session = finished.session
                        runner["head"] = head
                        runner["session"] = session
                        status = "completed"
                        break
                    continue
                if session.phase in ("completed", "cancelled"):
                    status = session.phase
                    break
            if error is None:
                if cancel_event.is_set():
                    status = "stopped"
                elif pause_event.is_set() and session.phase not in ("completed", "cancelled"):
                    paused = pause_session(session)
                    try:
                        commit = self.store.commit(
                            {
                                "experiment_id": experiment_id,
                                "branch_id": branch_key,
                                "commit_id": head["commit_id"],
                                "version": head["version"],
                            },
                            paused,
                        )
                        head = {"commit_id": commit.commit_id, "version": commit.version}
                        session = paused.session
                        runner["head"] = head
                        runner["session"] = session
                    except StoreError as exc:
                        status = "failed"
                        error = {"code": exc.code, "message": exc.message, "details": exc.details}
                    else:
                        status = "paused"
                elif status not in ("completed", "failed"):
                    status = "completed" if session.phase == "completed" else "paused"
            receipt = CommandReceipt(
                command_id=command_id,
                status=status,
                experiment_id=experiment_id,
                branch_id=branch_key,
                commit_id=head["commit_id"],
                parent_commit_id=head["commit_id"],
                version=head["version"],
                cursor=_cursor_from_session(session),
                request_digest=digest,
                detail={"error": error} if error else {"op": op},
            )
            if error is None:
                self._persist_receipt(experiment_id, branch_key, command_id, digest, op, receipt)
            else:
                record = {
                    "command_id": command_id,
                    "request_digest": digest,
                    "op": op,
                    "status": status,
                    "experiment_id": experiment_id,
                    "branch_id": branch_key,
                    "commit_id": head["commit_id"],
                    "version": head["version"],
                    "cursor": _cursor_from_session(session),
                    "receipt": receipt.to_dict(),
                    "error": error,
                }
                self.store.put_command(
                    experiment_id,
                    branch_key,
                    command_id,
                    record,
                    request_digest=digest,
                    status=status,
                )
            runner["error"] = error
        except Exception as exc:  # noqa: BLE001
            runner["error"] = {"code": "command_failed", "message": str(exc)}
            try:
                record = {
                    "command_id": command_id,
                    "request_digest": digest,
                    "op": op,
                    "status": "failed",
                    "experiment_id": experiment_id,
                    "branch_id": branch_key,
                    "commit_id": head["commit_id"],
                    "version": head["version"],
                    "cursor": _cursor_from_session(session),
                    "error": runner["error"],
                }
                self.store.put_command(
                    experiment_id,
                    branch_key,
                    command_id,
                    record,
                    request_digest=digest,
                    status="failed",
                )
            except Exception:  # noqa: BLE001
                pass
        finally:
            self.gate.release(owner)
            with self._lock:
                if self._runners.get(branch_key) is runner:
                    self._runners.pop(branch_key, None)
            runner["done"].set()

    # -- pause / cancel --------------------------------------------------
    def _pause_command(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        command: Mapping[str, Any],
        digest: str,
    ) -> CommandReceipt:
        runner = self._active_runner(branch_key)
        if runner is not None:
            runner["pause_event"].set()
            runner["done"].wait(self._pause_timeout_s)
            with self._branch_lock(branch_key):
                existing = self._existing_receipt(experiment_id, branch_key, command_id, digest)
                if existing is not None:
                    return existing
                branch = self._resolve_branch(experiment_id, branch_key)
                session, head = self._load_current(experiment_id, branch)
                status = "paused" if runner["done"].is_set() else "pause_requested"
                receipt = CommandReceipt(
                    command_id=command_id,
                    status=status,
                    experiment_id=experiment_id,
                    branch_id=branch_key,
                    commit_id=head["commit_id"],
                    parent_commit_id=head["commit_id"],
                    version=head["version"],
                    cursor=_cursor_from_session(session),
                    request_digest=digest,
                    detail={"worker_stopped": bool(runner["done"].is_set())},
                )
                return self._persist_receipt(
                    experiment_id, branch_key, command_id, digest, "pause", receipt
                )
        with self._branch_lock(branch_key):
            existing = self._existing_receipt(experiment_id, branch_key, command_id, digest)
            if existing is not None:
                return existing
            branch = self._resolve_branch(experiment_id, branch_key)
            session, head = self._load_current(experiment_id, branch)
            self._check_expected(session, head, command)
            if session.phase == "paused":
                receipt = CommandReceipt(
                    command_id=command_id,
                    status="paused",
                    experiment_id=experiment_id,
                    branch_id=branch_key,
                    commit_id=head["commit_id"],
                    parent_commit_id=head["commit_id"],
                    version=head["version"],
                    cursor=_cursor_from_session(session),
                    request_digest=digest,
                    detail={"already_paused": True},
                )
                return self._persist_receipt(
                    experiment_id, branch_key, command_id, digest, "pause", receipt
                )
            if session.phase in ("completed", "cancelled"):
                raise CommandError(
                    "session_finished",
                    f"会话处于 {session.phase}，无需暂停",
                    details={
                        "current": {
                            "commit_id": head["commit_id"],
                            "version": head["version"],
                            "cursor": _cursor_from_session(session),
                        }
                    },
                )
            paused = pause_session(session)
            try:
                commit = self.store.commit(
                    {
                        "experiment_id": experiment_id,
                        "branch_id": branch_key,
                        "commit_id": head["commit_id"],
                        "version": head["version"],
                    },
                    paused,
                )
            except StoreError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            receipt = CommandReceipt(
                command_id=command_id,
                status="paused",
                experiment_id=experiment_id,
                branch_id=branch_key,
                commit_id=commit.commit_id,
                parent_commit_id=commit.parent_commit_id,
                version=commit.version,
                cursor=_cursor_from_session(paused.session),
                request_digest=digest,
                detail={"commit": commit.to_dict()},
            )
            return self._persist_receipt(
                experiment_id, branch_key, command_id, digest, "pause", receipt
            )

    def _cancel_command(
        self,
        experiment_id: str,
        branch_key: str,
        command_id: str,
        command: Mapping[str, Any],
        digest: str,
    ) -> CommandReceipt:
        runner = self._active_runner(branch_key)
        if runner is not None:
            runner["cancel_event"].set()
            runner["done"].wait(self._pause_timeout_s)
        with self._branch_lock(branch_key):
            existing = self._existing_receipt(experiment_id, branch_key, command_id, digest)
            if existing is not None:
                return existing
            branch = self._resolve_branch(experiment_id, branch_key)
            session, head = self._load_current(experiment_id, branch)
            expected_commit, expected_version, expected_cursor, has_head = self._command_expected(
                command
            )
            if has_head and (
                branch.get("commit_id") != expected_commit
                or int(expected_version) != int(branch.get("version", 0))
            ):
                raise CommandError(
                    "head_conflict",
                    "取消命令的预期分支头已过期",
                    details={
                        "current": {
                            "commit_id": branch.get("commit_id"),
                            "version": branch.get("version"),
                            "cursor": _cursor_from_session(session),
                        }
                    },
                )
            if session.phase == "cancelled":
                status = "cancelled"
                receipt = CommandReceipt(
                    command_id=command_id,
                    status=status,
                    experiment_id=experiment_id,
                    branch_id=branch_key,
                    commit_id=head["commit_id"],
                    parent_commit_id=head["commit_id"],
                    version=head["version"],
                    cursor=_cursor_from_session(session),
                    request_digest=digest,
                    detail={"already_cancelled": True},
                )
                return self._persist_receipt(
                    experiment_id, branch_key, command_id, digest, "cancel", receipt
                )
            reason = "cancelled" if session.phase in ("completed", "settled") else "cutoff"
            try:
                finished = finish_session(session, reason)
            except SessionError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            try:
                commit = self.store.commit(
                    {
                        "experiment_id": experiment_id,
                        "branch_id": branch_key,
                        "commit_id": head["commit_id"],
                        "version": head["version"],
                    },
                    finished,
                    {"command_id": command_id, "request_digest": digest},
                )
            except StoreError as exc:
                raise CommandError(exc.code, exc.message, details=exc.details) from exc
            receipt = CommandReceipt(
                command_id=command_id,
                status="cancelled",
                experiment_id=experiment_id,
                branch_id=branch_key,
                commit_id=commit.commit_id,
                parent_commit_id=commit.parent_commit_id,
                version=commit.version,
                cursor=_cursor_from_session(finished.session),
                request_digest=digest,
                detail={"commit": commit.to_dict(), "reason": reason},
            )
            return self._persist_receipt(
                experiment_id, branch_key, command_id, digest, "cancel", receipt
            )

    # -- read-only queries and restart recovery --------------------------
    def get_command(
        self, experiment_id: str, branch_id: str, command_id: str
    ) -> CommandReceipt | None:
        branch = self._resolve_branch(experiment_id, branch_id)
        record = self.store.get_command(experiment_id, branch["branch_id"], command_id)
        if record is None:
            return None
        return self._record_to_receipt(record)

    def wait_idle(
        self, branch_id: str, *, experiment_id: str | None = None, timeout: float = 10.0
    ) -> bool:
        with self._lock:
            keys = list(self._runners)
        deadline = time.monotonic() + timeout
        for key in keys:
            if experiment_id is None or key.startswith(experiment_id + "/"):
                runner = self._runners.get(key)
                if runner is not None:
                    remaining = max(0.0, deadline - time.monotonic())
                    if not runner["done"].wait(remaining):
                        return False
        return True

    def recover(self) -> list[CommandReceipt]:
        """Verify recently committed heads for commands interrupted by restart.

        Never re-executes a command blindly: each pending record is marked
        ``needs_verification`` with the last committed head and cursor so the
        client can explicitly resume from a known position.
        """

        recovered: list[CommandReceipt] = []
        try:
            pending = self.store.pending_commands()
        except StoreError:
            return recovered
        for item in pending:
            experiment_id = item["experiment_id"]
            branch_key = item["branch_key"]
            command_id = item["command_id"]
            digest = item["request_digest"]
            record = dict(item["record"])
            if record.get("op") == "recompute" and record.get("recompute_context"):
                # Recompute intents are reconciled idempotently by retrying the
                # same command id; never rewrite them as needs_verification.
                continue
            detail: dict[str, Any] = {
                "reason": "process_restart",
                "verified": False,
                "previous_status": item["status"],
            }
            commit_id = None
            version = None
            cursor = None
            try:
                branch = self.store.get_branch(branch_key)
                if branch.get("commit_id") is not None:
                    session = self.store.load_committed(branch_key)
                    commit_id = branch["commit_id"]
                    version = branch["version"]
                    cursor = _cursor_from_session(session)
                    detail["verified"] = True
                    detail["current"] = {
                        "commit_id": commit_id,
                        "version": version,
                        "cursor": cursor,
                    }
                    verification = self.store.verify_branch(branch_key)
                    detail["branch_verification"] = verification
                else:
                    detail["verified"] = True
                    detail["current"] = {"commit_id": None, "version": 0}
            except StoreError as exc:
                detail["verified"] = False
                detail["error"] = {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            receipt = CommandReceipt(
                command_id=command_id,
                status="needs_verification",
                experiment_id=experiment_id,
                branch_id=branch_key,
                commit_id=commit_id,
                parent_commit_id=commit_id,
                version=version,
                cursor=cursor,
                request_digest=digest,
                detail=detail,
            )
            record.update(
                {
                    "status": "needs_verification",
                    "receipt": receipt.to_dict(),
                    "detail": detail,
                    "commit_id": commit_id,
                    "version": version,
                    "cursor": cursor,
                }
            )
            try:
                self.store.put_command(
                    experiment_id,
                    branch_key,
                    command_id,
                    record,
                    request_digest=digest,
                    status="needs_verification",
                )
            except StoreError:
                continue
            recovered.append(receipt)
        return recovered


_DEFAULT_LOCK = threading.RLock()
_DEFAULT_SERVICE: CommandService | None = None
_DEFAULT_STORE: ExperimentStore | None = None
_DEFAULT_GATE: ComputeGate | None = None


def _default_store_path() -> Path:
    configured = os.environ.get("CVSIM_EXPERIMENT_DB")
    if configured:
        return Path(configured)
    local_dir = Path(os.environ.get("CVSIM_LOCAL_DIR", Path.cwd() / ".cvsim-local"))
    return local_dir / "experiments.db"


def configure_default_service(
    *,
    store: ExperimentStore | None = None,
    path: str | Path | None = None,
    gate: ComputeGate | None = None,
    worker_hook: Callable[[Mapping[str, Any]], None] | None = None,
) -> CommandService:
    global _DEFAULT_SERVICE, _DEFAULT_STORE, _DEFAULT_GATE
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVICE is not None:
            raise CommandError(
                "service_already_configured", "默认实验服务已配置；测试请直接构造 CommandService"
            )
        if store is None:
            store = ExperimentStore(path if path is not None else _default_store_path())
        if gate is not None:
            service_gate = gate
        elif _DEFAULT_GATE is not None:
            service_gate = _DEFAULT_GATE
        else:
            # Production experiments and legacy network jobs must arbitrate the
            # same single compute slot; tests can still inject isolated gates.
            from cvsim.lab import network_jobs

            service_gate = getattr(network_jobs.manager, "compute_gate", None) or ComputeGate()
        _DEFAULT_GATE = service_gate
        _DEFAULT_STORE = store
        _DEFAULT_SERVICE = CommandService(
            store, gate=service_gate, worker_hook=worker_hook, recover=False
        )
        _DEFAULT_SERVICE.recover()
        return _DEFAULT_SERVICE


def default_service() -> CommandService:
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVICE is None:
            return configure_default_service()
        return _DEFAULT_SERVICE


def reset_default_service() -> None:
    """Test helper: close and drop the process-wide default service."""

    global _DEFAULT_SERVICE, _DEFAULT_STORE, _DEFAULT_GATE
    with _DEFAULT_LOCK:
        if _DEFAULT_STORE is not None:
            with contextlib.suppress(Exception):
                _DEFAULT_STORE.close()
        _DEFAULT_SERVICE = None
        _DEFAULT_STORE = None
        _DEFAULT_GATE = None


def submit_command(
    experiment_id: str,
    branch_id: str,
    command: Mapping[str, Any],
    *,
    service: CommandService | None = None,
    store: ExperimentStore | None = None,
    gate: ComputeGate | None = None,
) -> CommandReceipt:
    if service is None:
        if store is not None:
            service = CommandService(store, gate=gate, recover=False)
        else:
            service = default_service()
    return service.submit_command(experiment_id, branch_id, command)


def get_command(
    experiment_id: str,
    branch_id: str,
    command_id: str,
    *,
    service: CommandService | None = None,
    store: ExperimentStore | None = None,
) -> CommandReceipt | None:
    if service is None:
        service = CommandService(store, recover=False) if store is not None else default_service()
    return service.get_command(experiment_id, branch_id, command_id)
