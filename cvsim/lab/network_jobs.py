"""In-process bounded job manager for P3A network runs.

Single compute concurrency (one active run at a time), whole-slot cancellation,
committed-only result storage, idempotent release and time/count bounded
reclamation.  No FastAPI dependency; the HTTP layer in ``network_api.py``
maps its errors to structured responses.
"""

from __future__ import annotations

import contextlib
import json
import math
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from cvsim.lab.network_run import (
    MAX_STORED_ITEMS,
    NetworkRunError,
    PreparedRun,
    RunUpdate,
    iter_run,
    prepare_run,
)
from cvsim.tdm.network_io import diagnostic

__all__ = [
    "JOB_TTL_SECONDS",
    "MAX_RETAINED_JOBS",
    "MAX_PAGE_SIZE",
    "MAX_STORED_ITEMS",
    "JobBusyError",
    "JobLookupError",
    "NetworkJobManager",
    "manager",
]

JOB_TTL_SECONDS = 600.0
MAX_RETAINED_JOBS = 8
MAX_PAGE_SIZE = 500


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


class JobBusyError(Exception):
    """Raised when a second run is submitted while compute is busy."""

    def __init__(self) -> None:
        self.code = "run_busy"
        self.message = "已有运行任务占用计算资源，请等待完成或先取消"
        self.diagnostics = (_diag(self.code, self.message, path="network/runs"),)
        self.suggestion = "等待当前任务完成或取消后再提交新的运行。"
        self.details: dict[str, Any] = {}
        super().__init__(self.message)


class JobLookupError(Exception):
    """Raised for missing, released or expired run ids."""

    def __init__(self, code: str, message: str, run_id: str) -> None:
        self.code = code
        self.message = message
        self.diagnostics = (
            _diag(code, message, path=f"network/runs/{run_id}"),
        )
        self.suggestion = None
        self.details: dict[str, Any] = {}
        super().__init__(message)


@dataclass
class _NetworkJob:
    run_id: str
    prepared: PreparedRun
    status: str = "queued"
    created_at: float = 0.0
    started_at: float | None = None
    finished_at: float | None = None
    finished_mono: float | None = None
    updated_at: float = 0.0
    cancel_event: threading.Event = field(default_factory=threading.Event)
    current_setting: str | None = None
    completed_slots: int = 0
    last_slot: int | None = None
    total_slots: int = 0
    warmup_slots: int = 0
    acquisition_slots: int = 0
    progress: OrderedDict[str, dict[str, Any]] = field(default_factory=OrderedDict)
    records: list[dict[str, Any]] = field(default_factory=list)
    moments: list[dict[str, Any]] = field(default_factory=list)
    retained: list[dict[str, Any]] = field(default_factory=list)
    last_committed: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    thread: threading.Thread | None = None
    item_seq: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _finite_mean_covariance(mean: Any, covariance: Any) -> bool:
    if not isinstance(mean, Sequence) or isinstance(mean, (str, bytes)):
        return False
    if not all(_finite_number(value) for value in mean):
        return False
    if not isinstance(covariance, Sequence) or isinstance(
        covariance, (str, bytes)
    ):
        return False
    for row in covariance:
        if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
            return False
        if not all(_finite_number(value) for value in row):
            return False
    return True


def _sanitize_moment_item(payload: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(payload)
    valid = bool(item.get("valid", False))
    reason = item.get("reason")
    mean = item.get("mean")
    covariance = item.get("covariance")
    finite = True
    if valid:
        finite = _finite_mean_covariance(mean, covariance)
    if valid and not finite:
        valid = False
        reason = "non_finite"
    if not valid:
        reason = reason if isinstance(reason, str) and reason else "invalid"
        mean = None
        covariance = None
    item["valid"] = valid
    item["reason"] = reason
    item["mean"] = mean
    item["covariance"] = covariance
    return item


def _error_payload(
    code: str,
    message: str,
    diagnostics: Sequence[Mapping[str, Any]] = (),
    suggestion: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    diags = [dict(item) for item in diagnostics]
    if not diags:
        diags = [_diag(code, message)]
    return {
        "code": code,
        "message": message,
        "diagnostics": diags,
        "suggestion": suggestion,
        "details": dict(details or {}),
    }


def _encode_cursor(key: Sequence[Any]) -> str:
    return json.dumps(list(key), separators=(",", ":"), ensure_ascii=False)


def _decode_cursor(cursor: str, *, with_query: bool) -> tuple[Any, ...]:
    try:
        raw = json.loads(cursor)
    except (TypeError, ValueError) as exc:
        raise ValueError("cursor 非法") from exc
    expected_len = 2 if with_query else 3
    if not isinstance(raw, list) or len(raw) != expected_len:
        raise ValueError("cursor 非法")
    setting_index = raw[0]
    if not isinstance(setting_index, int) or isinstance(setting_index, bool):
        raise ValueError("cursor 非法")
    if with_query:
        seq = raw[1]
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ValueError("cursor 非法")
        return (setting_index, seq)
    slot = raw[1]
    seq = raw[2]
    if (
        not isinstance(slot, int)
        or isinstance(slot, bool)
        or not isinstance(seq, int)
        or isinstance(seq, bool)
    ):
        raise ValueError("cursor 非法")
    return (setting_index, slot, seq)


def _stored_item_limit_error() -> NetworkRunError:
    message = "保存结果条目超过上限，运行已停止"
    return NetworkRunError(
        "scale_limit",
        message,
        diagnostics=(_diag("scale_limit", message, path="results"),),
        suggestion="缩短采集或预热窗口、减少输出目标或保留端后重试。",
        details={"limit": MAX_STORED_ITEMS},
    )


def _resources_summary(prepared: PreparedRun) -> dict[str, Any]:
    settings: list[dict[str, Any]] = []
    for run in prepared.setting_runs:
        estimate = run.estimate
        estimated_peak = int(estimate.get("estimated_peak_bytes", 0))
        settings.append(
            {
                "setting": run.name,
                "estimated_peak_bytes": estimated_peak,
                "mode_peak": int(estimate.get("mode_peak", 0)),
                "mode_initial": int(estimate.get("mode_initial", 0)),
                "mode_end_simulated": int(estimate.get("mode_end_simulated", 0)),
                "growth_reason": estimate.get("growth_reason"),
                "app_reserve_bytes": int(run.app_reserve_bytes),
                "required_bytes": estimated_peak + int(run.app_reserve_bytes),
            }
        )
    return {
        "budget_bytes": prepared.budget_bytes,
        "settings": settings,
    }


class NetworkJobManager:
    """Thread-backed single-compute-slot job registry."""

    def __init__(
        self,
        *,
        run_factory: Callable[[PreparedRun], Any] = iter_run,
        ttl_seconds: float = JOB_TTL_SECONDS,
        max_retained_jobs: int = MAX_RETAINED_JOBS,
        clock: Callable[[], float] = time.monotonic,
        compute_gate: Any | None = None,
    ) -> None:
        self._lock = threading.RLock()
        if compute_gate is None:
            from cvsim.lab.compute_gate import ComputeGate

            compute_gate = ComputeGate()
        self._compute_gate = compute_gate
        self._run_factory = run_factory
        self.ttl_seconds = float(ttl_seconds)
        self.max_retained_jobs = int(max_retained_jobs)
        self._clock = clock
        self._jobs: OrderedDict[str, _NetworkJob] = OrderedDict()
        self._tombstones: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._active_run_id: str | None = None

    @property
    def compute_gate(self) -> Any:
        """Return the process-wide single-slot gate guarded by this manager."""

        return self._compute_gate

    # ------------------------------------------------------------------
    # Lifecycle helpers
    # ------------------------------------------------------------------
    def _reap_locked(self, now: float) -> None:
        for run_id in list(self._jobs):
            job = self._jobs[run_id]
            if job.status in {"queued", "running", "cancelling"}:
                continue
            if (
                job.finished_mono is not None
                and now - job.finished_mono > self.ttl_seconds
            ):
                self._jobs.pop(run_id)
                self._tombstone_locked(run_id, "expired", now)
        terminal_ids = [
            run_id
            for run_id in self._jobs
            if self._jobs[run_id].status in {"completed", "failed", "cancelled"}
        ]
        while len(terminal_ids) > self.max_retained_jobs:
            run_id = terminal_ids.pop(0)
            self._jobs.pop(run_id, None)
            self._tombstone_locked(run_id, "expired", now)
        for run_id in list(self._tombstones):
            _kind, stamp = self._tombstones[run_id]
            if len(self._tombstones) > 128 or now - stamp > max(
                self.ttl_seconds * 4.0, 60.0
            ):
                self._tombstones.popitem(last=False)
            else:
                break

    def _tombstone_locked(self, run_id: str, kind: str, now: float) -> None:
        self._tombstones[run_id] = (kind, now)
        self._tombstones.move_to_end(run_id)

    def _lookup_locked(self, run_id: str, now: float) -> _NetworkJob:
        self._reap_locked(now)
        job = self._jobs.get(run_id)
        if job is not None:
            return job
        tombstone = self._tombstones.get(run_id)
        if tombstone is not None:
            kind = tombstone[0]
            if kind == "released":
                raise JobLookupError(
                    "run_released", f"运行 {run_id} 的结果已释放", run_id
                )
            raise JobLookupError(
                "run_expired", f"运行 {run_id} 已过期并被回收", run_id
            )
        raise JobLookupError("run_not_found", f"运行 {run_id} 不存在", run_id)

    def _active_busy_locked(self) -> bool:
        if self._active_run_id is None:
            return False
        job = self._jobs.get(self._active_run_id)
        if job is None or job.status in {"completed", "failed", "cancelled"}:
            self._active_run_id = None
            return False
        return True

    # ------------------------------------------------------------------
    # Snapshot helpers
    # ------------------------------------------------------------------
    def _setting_identities(self, prepared: PreparedRun) -> list[dict[str, Any]]:
        return [
            {
                "name": run.name,
                "mode": run.mode,
                "plan_version": run.plan_version,
                "config_version": run.config_version,
                "query_version": run.query_version,
            }
            for run in prepared.setting_runs
        ]

    def _snapshot_locked(self, job: _NetworkJob) -> dict[str, Any]:
        prepared = job.prepared
        first = prepared.setting_runs[0]
        return {
            "run_id": job.run_id,
            "design_id": prepared.design_id,
            "revision": prepared.revision,
            "fingerprint": prepared.fingerprint,
            "plan_version": first.plan_version,
            "config_version": first.config_version,
            "query_version": first.query_version,
            "status": job.status,
            "cancel_requested": job.cancel_event.is_set(),
            "mode": prepared.mode,
            "history": prepared.history,
            "current_setting": job.current_setting,
            "completed_slots": job.completed_slots,
            "last_slot": job.last_slot,
            "total_slots": job.total_slots,
            "warmup_slots": job.warmup_slots,
            "acquisition_slots": job.acquisition_slots,
            "settings": [dict(item) for item in job.progress.values()],
            "last_committed": (
                None if job.last_committed is None else dict(job.last_committed)
            ),
            "resources": _resources_summary(prepared),
            "error": None if job.error is None else dict(job.error),
            "identities": self._setting_identities(prepared),
            "xingqi": (
                None
                if prepared.xingqi is None
                else dict(prepared.xingqi)
            ),
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "updated_at": job.updated_at,
            "project": dict(job.metadata) if job.metadata else None,
        }

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------
    def submit(
        self,
        design: Any,
        settings: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            self._reap_locked(now)
            if self._active_busy_locked():
                raise JobBusyError
            prepared = prepare_run(design, settings)
            return self._enqueue_locked(prepared)

    def submit_prepared(
        self,
        prepared: PreparedRun,
        *,
        metadata: Mapping[str, Any] | None = None,
        _already_locked: bool = False,
    ) -> dict[str, Any]:
        """Submit an already validated :class:`PreparedRun` (project runner)."""

        if not isinstance(prepared, PreparedRun):
            raise TypeError("submit_prepared expects a PreparedRun")
        if _already_locked:
            return self._enqueue_locked(prepared, metadata=metadata)
        with self._lock:
            now = self._clock()
            self._reap_locked(now)
            if self._active_busy_locked():
                raise JobBusyError
            return self._enqueue_locked(prepared, metadata=metadata)

    def _enqueue_locked(
        self,
        prepared: PreparedRun,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        run_id = uuid.uuid4().hex
        if not self._compute_gate.try_acquire(f"network:{run_id}"):
            raise JobBusyError
        job = _NetworkJob(
            run_id=run_id,
            prepared=prepared,
            status="queued",
            created_at=time.time(),
            updated_at=time.time(),
            total_slots=prepared.total_slots,
            warmup_slots=prepared.warmup_slots,
            acquisition_slots=prepared.acquisition_slots,
            metadata=dict(metadata or {}),
        )
        for run in prepared.setting_runs:
            job.progress[run.name] = {
                "name": run.name,
                "mode": run.mode,
                "history": run.history,
                "plan_version": run.plan_version,
                "config_version": run.config_version,
                "query_version": run.query_version,
                "status": "not_started",
                "completed_slots": 0,
                "last_slot": None,
                "total_slots": run.total_slots,
                "warmup_slots": run.warmup_slots,
                "acquisition_slots": run.acquisition_slots,
            }
        self._jobs[run_id] = job
        self._active_run_id = run_id
        thread = threading.Thread(
            target=self._worker,
            args=(job,),
            daemon=True,
            name=f"network-run-{run_id[:8]}",
        )
        job.thread = thread
        try:
            thread.start()
        except Exception:
            self._compute_gate.release(f"network:{run_id}")
            raise
        return self._snapshot_locked(job)

    def get(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._lookup_locked(run_id, self._clock())
            return self._snapshot_locked(job)

    def cancel_or_release(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            now = self._clock()
            self._reap_locked(now)
            job = self._jobs.get(run_id)
            if job is None:
                tombstone = self._tombstones.get(run_id)
                if tombstone is not None and tombstone[0] == "released":
                    return {
                        "run_id": run_id,
                        "status": "released",
                        "released": True,
                        "cancel_requested": False,
                    }
                if tombstone is not None and tombstone[0] == "expired":
                    raise JobLookupError(
                        "run_expired", f"运行 {run_id} 已过期并被回收", run_id
                    )
                raise JobLookupError("run_not_found", f"运行 {run_id} 不存在", run_id)
            if job.status in {"queued", "running", "cancelling"}:
                if not job.cancel_event.is_set():
                    job.cancel_event.set()
                    job.status = "cancelling"
                    job.updated_at = time.time()
                return {
                    "run_id": run_id,
                    "status": "cancelling",
                    "released": False,
                    "cancel_requested": True,
                }
            previous = job.status
            self._jobs.pop(run_id, None)
            job.records.clear()
            job.moments.clear()
            job.retained.clear()
            self._tombstone_locked(run_id, "released", now)
            return {
                "run_id": run_id,
                "status": "released",
                "released": True,
                "cancel_requested": False,
                "previous_status": previous,
            }

    def results(
        self,
        run_id: str,
        *,
        channel: str | None = None,
        start_slot: int = 0,
        end_slot: int | None = None,
        setting: str | None = None,
        modes: str | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        with self._lock:
            job = self._lookup_locked(run_id, self._clock())
            prepared = job.prepared
            if channel is None:
                channel = "moments" if prepared.mode == "theory" else "records"

            def invalid(message: str) -> NetworkRunError:
                diag = _diag(
                    "invalid_result_query",
                    message,
                    path="query",
                    slot_range=[start_slot, end_slot or start_slot],
                )
                return NetworkRunError(
                    "invalid_result_query",
                    message,
                    diagnostics=(diag,),
                )

            if channel not in {"records", "moments", "retained"}:
                raise invalid(f"不支持的结果通道 {channel!r}")
            if not isinstance(start_slot, int) or isinstance(start_slot, bool) or start_slot < 0:
                raise invalid("start_slot 必须是非负整数")
            if end_slot is None:
                end_slot = prepared.total_slots
            if (
                not isinstance(end_slot, int)
                or isinstance(end_slot, bool)
                or end_slot <= start_slot
            ):
                raise invalid("end_slot 必须是大于 start_slot 的整数")
            if (
                not isinstance(limit, int)
                or isinstance(limit, bool)
                or limit < 1
                or limit > MAX_PAGE_SIZE
            ):
                raise invalid(f"limit 必须在 1 到 {MAX_PAGE_SIZE} 之间")
            setting_names = [run.name for run in prepared.setting_runs]
            if setting is not None and setting not in setting_names:
                raise invalid(f"未知的测量设置 {setting!r}")
            cursor_key: tuple[Any, ...] | None = None
            if cursor is not None:
                try:
                    cursor_key = _decode_cursor(
                        cursor, with_query=channel == "moments"
                    )
                except ValueError as exc:
                    raise invalid("cursor 非法") from exc
            selected_modes: list[str] | None = None
            if modes is not None:
                if channel != "retained":
                    raise invalid("modes 只适用于 retained 通道")
                selected_modes = [item.strip() for item in modes.split(",") if item.strip()]
                if not selected_modes:
                    raise invalid("modes 不能为空")
                if len(set(selected_modes)) != len(selected_modes):
                    raise invalid("modes 不能重复")
            setting_index = {name: index for index, name in enumerate(setting_names)}

            def records_sort_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
                return (
                    setting_index.get(str(item.get("setting", "")), 0),
                    int(item.get("slot", 0)),
                    int(item.get("_seq", 0)),
                )

            def moments_sort_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
                # Emission order: finalize can append incomplete windows with a
                # smaller start_slot, so start_slot ordering would let a
                # mid-run cursor skip them.
                return (
                    setting_index.get(str(item.get("setting", "")), 0),
                    int(item.get("_seq", 0)),
                )

            def retained_sort_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
                return (
                    setting_index.get(str(item.get("setting", "")), 0),
                    int(item.get("slot", 0)),
                    int(item.get("_seq", 0)),
                )

            items: list[dict[str, Any]] = []
            sort_key: Any
            if channel == "records":
                sort_key = records_sort_key
                for item in job.records:
                    if setting is not None and item.get("setting") != setting:
                        continue
                    slot = int(item.get("slot", -1))
                    if start_slot <= slot < end_slot:
                        items.append(dict(item))
            elif channel == "moments":
                sort_key = moments_sort_key
                for item in job.moments:
                    if setting is not None and item.get("setting") != setting:
                        continue
                    if item.get("reason") != "not_started":
                        start = int(item.get("start_slot", 0))
                        end = int(item.get("end_slot", 0))
                        if not (start < end_slot and end > start_slot):
                            continue
                    items.append(dict(item))
            else:
                sort_key = retained_sort_key
                for item in job.retained:
                    if setting is not None and item.get("setting") != setting:
                        continue
                    slot = int(item.get("slot", -1))
                    if not (start_slot <= slot < end_slot):
                        continue
                    if selected_modes is not None:
                        mode_keys = list(item.get("mode_keys", []))
                        if any(mode not in mode_keys for mode in selected_modes):
                            continue
                        positions = [mode_keys.index(mode) for mode in selected_modes]
                        k = len(mode_keys)
                        xxpp = positions + [k + pos for pos in positions]
                        mean = [float(item["mean"][index]) for index in xxpp]
                        covariance = [
                            [float(item["covariance"][row][col]) for col in xxpp]
                            for row in xxpp
                        ]
                        projected = dict(item)
                        projected["mode_keys"] = [mode_keys[pos] for pos in positions]
                        projected["output_keys"] = [
                            item["output_keys"][pos] for pos in positions
                        ]
                        projected["mean"] = mean
                        projected["covariance"] = covariance
                        projected["ordering"] = "xxpp"
                        items.append(projected)
                    else:
                        items.append(dict(item))
            items.sort(key=sort_key)
            total_items = len(items)
            if cursor_key is not None:
                items = [item for item in items if sort_key(item) > cursor_key]
            page_items = items[:limit]
            next_cursor = (
                _encode_cursor(sort_key(page_items[-1]))
                if len(items) > limit and page_items
                else None
            )
            page: list[dict[str, Any]] = []
            for item in page_items:
                public = dict(item)
                public.pop("_seq", None)
                page.append(public)
            target_order: dict[str, list[str]] = {}
            target_units: dict[str, dict[str, str]] = {}
            if channel == "moments":
                design_units: dict[str, str] = {}
                for target in prepared.design.observations.get("targets", []):
                    name = target.get("name")
                    if isinstance(name, str) and name not in design_units:
                        design_units[name] = str(target.get("unit", "raw"))
                for run in prepared.setting_runs:
                    if setting is not None and run.name != setting:
                        continue
                    for query in run.queries:
                        target_order[query.name] = [
                            target.name for target in query.targets
                        ]
                        target_units[query.name] = {
                            target.name: design_units.get(target.name, "raw")
                            for target in query.targets
                        }
            valid: bool | None
            if not page:
                valid = None
            elif channel == "moments":
                valid = all(bool(item.get("valid", False)) for item in page)
            else:
                valid = True

            def committed_item(run: Any) -> dict[str, Any]:
                prog = job.progress.get(run.name, {})
                return {
                    "name": run.name,
                    "status": prog.get("status", "not_started"),
                    "completed_slots": int(prog.get("completed_slots", 0)),
                    "last_slot": prog.get("last_slot"),
                    "total_slots": int(prog.get("total_slots", run.total_slots)),
                }

            return {
                "run_id": job.run_id,
                "design_id": prepared.design_id,
                "revision": prepared.revision,
                "fingerprint": prepared.fingerprint,
                "mode": prepared.mode,
                "history": prepared.history,
                "channel": channel,
                "setting": setting,
                "unit": "raw",
                "identity": {
                    "run_id": job.run_id,
                    "design_id": prepared.design_id,
                    "revision": prepared.revision,
                    "fingerprint": prepared.fingerprint,
                    "mode": prepared.mode,
                    "history": prepared.history,
                    "settings": self._setting_identities(prepared),
                },
                "target_order": target_order,
                "target_units": target_units,
                "valid": valid,
                "start_slot": start_slot,
                "end_slot": end_slot,
                "items": page,
                "next_cursor": next_cursor,
                "page_size": limit,
                "total_items": total_items,
                "committed": {
                    run.name: committed_item(run) for run in prepared.setting_runs
                },
                "project": dict(job.metadata) if job.metadata else None,
            }

    def reap(self) -> None:
        with self._lock:
            self._reap_locked(self._clock())

    def shutdown(self, timeout: float = 2.0) -> None:
        with self._lock:
            threads: list[threading.Thread] = []
            for job in self._jobs.values():
                if job.status in {"queued", "running", "cancelling"}:
                    job.cancel_event.set()
                if job.thread is not None:
                    threads.append(job.thread)
            self._active_run_id = None
        for thread in threads:
            thread.join(timeout=timeout)

    # ------------------------------------------------------------------
    # Worker and update application
    # ------------------------------------------------------------------
    def _apply_update_locked(self, job: _NetworkJob, update: RunUpdate) -> None:
        setting = update.setting
        now = time.time()
        job.updated_at = now
        prog = job.progress.get(setting)
        if prog is None:
            matching = next(
                (
                    run
                    for run in job.prepared.setting_runs
                    if run.name == setting
                ),
                None,
            )
            prog = {
                "name": setting,
                "mode": job.prepared.mode,
                "history": job.prepared.history,
                "plan_version": (
                    matching.plan_version if matching is not None else ""
                ),
                "config_version": (
                    matching.config_version if matching is not None else ""
                ),
                "query_version": (
                    matching.query_version if matching is not None else None
                ),
                "status": "not_started",
                "completed_slots": 0,
                "last_slot": None,
                "total_slots": int(update.total_slots),
                "warmup_slots": int(update.warmup_slots),
                "acquisition_slots": int(update.acquisition_slots),
            }
            job.progress[setting] = prog
        prog["total_slots"] = int(update.total_slots)
        prog["warmup_slots"] = int(update.warmup_slots)
        prog["acquisition_slots"] = int(update.acquisition_slots)
        if update.event == "started":
            if job.status == "queued":
                job.status = "running"
            job.current_setting = setting
            prog["status"] = "running"
            prog["completed_slots"] = int(update.completed_slots)
            prog["last_slot"] = update.last_slot
            job.completed_slots = int(update.completed_slots)
            job.last_slot = update.last_slot
            job.total_slots = int(update.total_slots)
            job.warmup_slots = int(update.warmup_slots)
            job.acquisition_slots = int(update.acquisition_slots)
        elif update.event == "slot":
            job.current_setting = setting
            prog["status"] = "running"
            prog["completed_slots"] = int(update.completed_slots)
            prog["last_slot"] = update.last_slot
            job.completed_slots = int(update.completed_slots)
            job.last_slot = update.last_slot
            job.total_slots = int(update.total_slots)
            job.warmup_slots = int(update.warmup_slots)
            job.acquisition_slots = int(update.acquisition_slots)
            job.last_committed = {
                "setting": setting,
                "slot": update.slot,
                "completed_slots": int(update.completed_slots),
                "last_slot": update.last_slot,
            }
            for record in update.records:
                item = dict(record)
                item["setting"] = setting
                job.item_seq += 1
                item["_seq"] = job.item_seq
                job.records.append(item)
            for result in update.moment_results:
                item = _sanitize_moment_item(result)
                item["setting"] = setting
                job.item_seq += 1
                item["_seq"] = job.item_seq
                job.moments.append(item)
            if update.retained is not None:
                item = dict(update.retained)
                item["setting"] = setting
                item["slot"] = int(update.slot if update.slot is not None else 0)
                job.item_seq += 1
                item["_seq"] = job.item_seq
                job.retained.append(item)
            if (
                len(job.records) + len(job.moments) + len(job.retained)
                > MAX_STORED_ITEMS
            ):
                raise _stored_item_limit_error()
        elif update.event == "finalized":
            job.current_setting = setting
            prog["finalized"] = True
            prog["completed_slots"] = int(update.completed_slots)
            prog["last_slot"] = update.last_slot
            for result in update.moment_results:
                item = _sanitize_moment_item(result)
                item["setting"] = setting
                job.item_seq += 1
                item["_seq"] = job.item_seq
                job.moments.append(item)
            if (
                len(job.records) + len(job.moments) + len(job.retained)
                > MAX_STORED_ITEMS
            ):
                raise _stored_item_limit_error()
        elif update.event == "completed":
            prog["status"] = "completed"
            prog["completed_slots"] = int(update.completed_slots)
            prog["last_slot"] = update.last_slot
            job.completed_slots = int(update.completed_slots)
            job.last_slot = update.last_slot
            job.total_slots = int(update.total_slots)
            job.warmup_slots = int(update.warmup_slots)
            job.acquisition_slots = int(update.acquisition_slots)
            if job.current_setting == setting:
                job.current_setting = None

    def _worker(self, job: _NetworkJob) -> None:
        iterator: Any = None
        cancelled = False
        error: dict[str, Any] | None = None
        with self._lock:
            now = time.time()
            job.started_at = now
            job.updated_at = now
            if job.status == "queued" and not job.cancel_event.is_set():
                job.status = "running"
        try:
            iterator = iter(self._run_factory(job.prepared))
            while True:
                if job.cancel_event.is_set():
                    cancelled = True
                    break
                try:
                    update = next(iterator)
                except StopIteration:
                    break
                with self._lock:
                    self._apply_update_locked(job, update)
                    if job.cancel_event.is_set():
                        cancelled = True
                if cancelled:
                    break
        except NetworkRunError as exc:
            error = _error_payload(
                exc.code,
                exc.message,
                exc.diagnostics,
                exc.suggestion,
                exc.details,
            )
        except Exception:
            error = _error_payload(
                "run_failed",
                "运行过程中发生内部错误，请检查设计后重试",
            )
        finally:
            if iterator is not None and hasattr(iterator, "close"):
                with contextlib.suppress(Exception):
                    iterator.close()
            with self._lock:
                now = time.time()
                job.updated_at = now
                job.finished_at = now
                job.finished_mono = self._clock()
                current = job.current_setting
                if error is not None:
                    job.status = "failed"
                    job.error = error
                    if (
                        current is not None
                        and current in job.progress
                        and job.progress[current]["status"] == "running"
                    ):
                        job.progress[current]["status"] = "failed"
                elif cancelled:
                    job.status = "cancelled"
                    if (
                        current is not None
                        and current in job.progress
                        and job.progress[current]["status"] == "running"
                    ):
                        job.progress[current]["status"] = "cancelled"
                else:
                    job.status = "completed"
                job.current_setting = None
                if self._active_run_id == job.run_id:
                    self._active_run_id = None
                self._compute_gate.release(f"network:{job.run_id}")
                self._reap_locked(self._clock())


manager = NetworkJobManager()
