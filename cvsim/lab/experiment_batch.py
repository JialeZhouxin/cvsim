"""Batch planning, execution isolation and statistics for repeated experiments."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy import stats as _stats

from cvsim.lab.experiment_session import (
    advance,
    finish_session,
    open_session,
)
from cvsim.lab.network_run import PreparedRun, SettingRun, prepare_run
from cvsim.tdm.errors import TdmError
from cvsim.tdm.machine import MachineSnapshot

__all__ = [
    "BatchError",
    "BatchMachine",
    "BatchTask",
    "BatchTaskResult",
    "BatchResult",
    "BatchPlan",
    "plan_batch",
    "execute_batch",
    "select_batch_route",
    "aggregate_machine_results",
]


class BatchError(TdmError):
    """Structured batch planning/aggregation error."""

    def __init__(
        self, code: str, message: str, *, details: Mapping[str, Any] | None = None
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


def _hash_payload(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BatchMachine:
    machine_id: str
    version: int
    identity: str
    snapshot: MachineSnapshot | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine_id": self.machine_id,
            "version": self.version,
            "identity": self.identity,
            "has_snapshot": self.snapshot is not None,
        }


@dataclass(frozen=True)
class BatchTask:
    task_id: str
    machine_id: str
    machine_version: int
    machine_identity: str
    repeat: int
    setting_index: int
    setting_name: str
    plan_version: str
    config_version: str
    query_version: str | None
    prepared_fingerprint: str
    order_index: int
    machine_snapshot: MachineSnapshot | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "machine_id": self.machine_id,
            "machine_version": self.machine_version,
            "machine_identity": self.machine_identity,
            "repeat": self.repeat,
            "setting_index": self.setting_index,
            "setting_name": self.setting_name,
            "plan_version": self.plan_version,
            "config_version": self.config_version,
            "query_version": self.query_version,
            "prepared_fingerprint": self.prepared_fingerprint,
            "order_index": self.order_index,
        }


@dataclass(frozen=True)
class BatchTaskResult:
    task: BatchTask
    status: str
    records: tuple[dict[str, Any], ...] = ()
    moment_results: tuple[dict[str, Any], ...] = ()
    session_summary: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None

    @property
    def task_id(self) -> str:
        return self.task.task_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task.to_dict(),
            "task_id": self.task_id,
            "status": self.status,
            "records": [dict(item) for item in self.records],
            "moment_results": [dict(item) for item in self.moment_results],
            "session_summary": dict(self.session_summary),
            "error": dict(self.error) if self.error else None,
        }


@dataclass(frozen=True)
class BatchResult:
    plan_fingerprint: str
    results: tuple[BatchTaskResult, ...]
    chunks: tuple[tuple[str, ...], ...] = ()

    def by_task_id(self) -> dict[str, BatchTaskResult]:
        return {result.task_id: result for result in self.results}

    @property
    def completed(self) -> tuple[BatchTaskResult, ...]:
        return tuple(r for r in self.results if r.status == "completed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_fingerprint": self.plan_fingerprint,
            "results": [result.to_dict() for result in self.results],
            "chunks": [list(chunk) for chunk in self.chunks],
        }


@dataclass(frozen=True)
class BatchPlan:
    prepared: PreparedRun
    machines: tuple[BatchMachine, ...]
    repeats: tuple[int, ...]
    setting_indices: tuple[int, ...]
    tasks: tuple[BatchTask, ...]
    fingerprint: str

    def chunks(self, size: int) -> tuple[tuple[BatchTask, ...], ...]:
        if not isinstance(size, int) or isinstance(size, bool) or size < 1:
            raise BatchError("invalid_chunk_size", "chunk 大小必须是正整数")
        return tuple(self.tasks[start : start + size] for start in range(0, len(self.tasks), size))

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "prepared_fingerprint": self.prepared.fingerprint,
            "machines": [m.to_dict() for m in self.machines],
            "repeats": list(self.repeats),
            "setting_indices": list(self.setting_indices),
            "tasks": [task.to_dict() for task in self.tasks],
        }


def _normalize_machines(machines: Any) -> list[BatchMachine]:
    if machines is None:
        return [BatchMachine("nominal", 0, "nominal", None)]
    if isinstance(machines, (MachineSnapshot, Mapping, str)):
        items = [machines]
    elif isinstance(machines, Sequence):
        items = list(machines)
    else:
        raise BatchError("invalid_machines", "machines 必须是机器快照或数组")
    out: list[BatchMachine] = []
    for item in items:
        if isinstance(item, MachineSnapshot):
            out.append(BatchMachine(item.machine_id, item.version, item.identity, item))
        elif isinstance(item, Mapping):
            machine_id = str(item.get("machine_id", "machine"))
            version = int(item.get("version", 1))
            identity = str(item.get("identity", f"{machine_id}:{version}"))
            snapshot = item.get("snapshot")
            if snapshot is not None and not isinstance(snapshot, MachineSnapshot):
                raise BatchError("invalid_machines", "snapshot 必须是 MachineSnapshot")
            out.append(BatchMachine(machine_id, version, identity, snapshot))
        elif isinstance(item, str):
            out.append(BatchMachine(item, 1, item, None))
        else:
            raise BatchError("invalid_machines", "不支持的机器描述")
    if not out:
        raise BatchError("invalid_machines", "至少需要一台机器")
    return out


def _normalize_repeats(repeats: Any) -> tuple[int, ...]:
    if isinstance(repeats, int) and not isinstance(repeats, bool):
        if repeats < 1:
            raise BatchError("invalid_repeats", "repeats 必须是正整数或非负整数数组")
        return tuple(range(repeats))
    if isinstance(repeats, Sequence) and not isinstance(repeats, (str, bytes)):
        values = list(repeats)
        if not values:
            raise BatchError("invalid_repeats", "repeats 不能为空")
        for item in values:
            if not isinstance(item, int) or isinstance(item, bool) or item < 0:
                raise BatchError("invalid_repeats", "repeat 必须是非负整数")
        if len(set(values)) != len(values):
            raise BatchError("invalid_repeats", "repeat 不能重复")
        return tuple(sorted(values))
    raise BatchError("invalid_repeats", "repeats 必须是正整数或非负整数数组")


def _normalize_settings(settings: Any) -> tuple[PreparedRun, tuple[int, ...]]:
    setting_names: Sequence[str] | None = None
    if isinstance(settings, Mapping) and "prepared" in settings:
        prepared = settings["prepared"]
        names = settings.get("settings", settings.get("setting_names"))
        if names is not None:
            if not isinstance(names, Sequence) or isinstance(names, (str, bytes)):
                raise BatchError("invalid_settings", "settings 名称必须是数组")
            setting_names = [str(name) for name in names]
    else:
        prepared = settings
    if hasattr(prepared, "prepared") and isinstance(prepared.prepared, PreparedRun):
        prepared = prepared.prepared
    if not isinstance(prepared, PreparedRun):
        raise BatchError("invalid_settings", "settings 需要 PreparedRun 或 PreparedProject")
    runs = prepared.setting_runs
    if setting_names is None:
        indices = tuple(range(len(runs)))
    else:
        by_name = {run.name: index for index, run in enumerate(runs)}
        indices_list: list[int] = []
        for name in setting_names:
            if name not in by_name:
                raise BatchError("unknown_setting", f"未知设置 {name!r}")
            indices_list.append(by_name[name])
        if len(set(indices_list)) != len(indices_list):
            raise BatchError("invalid_settings", "settings 名称不能重复")
        indices = tuple(indices_list)
    if not indices:
        raise BatchError("invalid_settings", "至少需要一个测量设置")
    return prepared, indices


def plan_batch(
    machines: Any,
    repeats: Any,
    settings: Any,
) -> BatchPlan:
    """Plan independent batch tasks with stable identities and ordering."""

    prepared, setting_indices = _normalize_settings(settings)
    machine_list = _normalize_machines(machines)
    repeat_list = _normalize_repeats(repeats)
    planned_machines: list[BatchMachine] = []
    for machine in machine_list:
        if machine.snapshot is not None and machine.snapshot.identity != machine.identity:
            raise BatchError("invalid_machines", "机器身份与快照 identity 不一致")
        if machine.snapshot is None and machine.identity != "nominal":
            raise BatchError(
                "invalid_machines",
                f"机器 {machine.machine_id!r} 缺少冻结快照，不能确定性执行",
            )
        planned_machines.append(machine)
    planned_machines.sort(key=lambda m: (m.machine_id, m.version, m.identity))
    raw_tasks: list[BatchTask] = []
    for machine in planned_machines:
        for repeat in repeat_list:
            for setting_index in setting_indices:
                run = prepared.setting_runs[setting_index]
                payload = {
                    "machine_identity": machine.identity,
                    "machine_id": machine.machine_id,
                    "machine_version": machine.version,
                    "repeat": repeat,
                    "setting_name": run.name,
                    "setting_index": setting_index,
                    "plan_version": run.plan_version,
                    "config_version": run.config_version,
                    "query_version": run.query_version,
                    "prepared_fingerprint": prepared.fingerprint,
                }
                task_id = _hash_payload(payload)
                raw_tasks.append(
                    BatchTask(
                        task_id=task_id,
                        machine_id=machine.machine_id,
                        machine_version=machine.version,
                        machine_identity=machine.identity,
                        repeat=repeat,
                        setting_index=setting_index,
                        setting_name=run.name,
                        plan_version=run.plan_version,
                        config_version=run.config_version,
                        query_version=run.query_version,
                        prepared_fingerprint=prepared.fingerprint,
                        order_index=0,
                        machine_snapshot=machine.snapshot,
                    )
                )
    raw_tasks.sort(key=lambda t: (t.machine_id, t.machine_version, t.repeat, t.setting_index))
    ids = [t.task_id for t in raw_tasks]
    duplicates = sorted({item for item in ids if ids.count(item) > 1})
    if duplicates:
        raise BatchError(
            "duplicate_task",
            "批次中包含相同身份的任务；请更换机器编号或重复号",
            details={"task_id": duplicates[0]},
        )
    tasks = tuple(
        BatchTask(
            **{
                **t.__dict__,
                "order_index": index,
            }
        )
        for index, t in enumerate(raw_tasks)
    )
    fingerprint = _hash_payload(
        {
            "prepared_fingerprint": prepared.fingerprint,
            "machines": [m.to_dict() for m in planned_machines],
            "repeats": list(repeat_list),
            "setting_indices": list(setting_indices),
            "tasks": [t.task_id for t in tasks],
        }
    )
    return BatchPlan(
        prepared=prepared,
        machines=tuple(planned_machines),
        repeats=repeat_list,
        setting_indices=setting_indices,
        tasks=tasks,
        fingerprint=fingerprint,
    )


def _default_runner(task: BatchTask, prepared: PreparedRun) -> BatchTaskResult:
    session = open_session(
        prepared,
        task.machine_snapshot,
        {"setting_index": task.setting_index},
    )
    # Repeat index must be applied to the setting config: rebuild the
    # prepared run with config.repeat set to the task repeat.
    if session.setting.config.repeat != task.repeat:
        settings = dict(prepared.settings)
        settings["repeat"] = task.repeat
        repeat_prepared = prepare_run(prepared.design, settings)
        session = open_session(
            repeat_prepared,
            task.machine_snapshot,
            {"setting_index": task.setting_index},
        )
    records: list[dict[str, Any]] = []
    moments: list[dict[str, Any]] = []
    guard = 0
    while not session.done:
        transition = advance(session, unit="slot")
        records.extend(transition.records)
        moments.extend(transition.moment_results)
        session = transition.session
        guard += 1
        if guard > 1_000_000:
            raise BatchError("task_runaway", "任务推进次数超出保护上限")
    if session.phase == "settled":
        finished = finish_session(session, "completed")
        moments.extend(finished.moment_results)
        session = finished.session
    return BatchTaskResult(
        task=task,
        status="completed",
        records=tuple(records),
        moment_results=tuple(moments),
        session_summary=session.to_dict(),
    )


def execute_batch(
    plan: BatchPlan,
    *,
    chunk_size: int | None = None,
    stop_on_error: bool = False,
    runner: Callable[[BatchTask, PreparedRun], Any] | None = None,
) -> BatchResult:
    """Execute planned tasks in chunks, isolating failures per task."""

    if not isinstance(plan, BatchPlan):
        raise TypeError("execute_batch expects a BatchPlan")
    if chunk_size is None:
        chunk_size = len(plan.tasks) or 1
    chunks = plan.chunks(chunk_size)
    results: dict[str, BatchTaskResult] = {}
    chunk_ids: list[tuple[str, ...]] = []
    stopped = False
    for chunk in chunks:
        chunk_ids.append(tuple(task.task_id for task in chunk))
        for task in chunk:
            if stopped:
                results[task.task_id] = BatchTaskResult(
                    task=task,
                    status="skipped",
                    error={"code": "stopped", "message": "前序失败已停止批次"},
                )
                continue
            try:
                if runner is None:
                    result = _default_runner(task, plan.prepared)
                else:
                    custom = runner(task, plan.prepared)
                    if custom is None:
                        result = _default_runner(task, plan.prepared)
                    elif isinstance(custom, BatchTaskResult):
                        result = custom
                    else:
                        raise BatchError("invalid_runner_result", "runner 返回值无效")
            except Exception as exc:  # noqa: BLE001 - reported per task
                code = getattr(exc, "code", "task_failed")
                message = getattr(exc, "message", str(exc)) or type(exc).__name__
                result = BatchTaskResult(
                    task=task,
                    status="failed",
                    error={"code": str(code), "message": str(message)},
                )
                if stop_on_error:
                    stopped = True
            results[task.task_id] = result
    ordered = tuple(results[task.task_id] for task in plan.tasks)
    return BatchResult(
        plan_fingerprint=plan.fingerprint,
        results=ordered,
        chunks=tuple(chunk_ids),
    )


def select_batch_route(setting: SettingRun) -> dict[str, Any]:
    """Declare whether a setting may use the shared-covariance batch path."""

    if not isinstance(setting, SettingRun):
        raise TypeError("select_batch_route expects a SettingRun")
    reasons: list[str] = []
    if setting.mode != "sample":
        reasons.append("theory_mode")
    if setting.plan.feedforward:
        reasons.append("feedforward")
    if any(event.kind == "heterodyne" for event in setting.plan.events):
        reasons.append("heterodyne")
    if not any(event.kind == "homodyne" for event in setting.plan.events):
        reasons.append("no_homodyne")
    if setting.config.processes is not None:
        reasons.append("phase_process_or_trajectory")
    if setting.config.readouts:
        reasons.append("replay_readouts")
    route = "per_repeat" if reasons else "shared_covariance"
    return {
        "route": route,
        "reasons": reasons,
        "setting": setting.name,
        "slots": setting.total_slots,
        "budget": {
            "budget_bytes": setting.config.budget_bytes,
            "estimated_peak_bytes": setting.estimate.get("estimated_peak_bytes"),
            "chunk_size_policy": "shrink_to_fit" if route == "shared_covariance" else "per_repeat",
        },
    }


def _finite_vector(value: Any, dim: int | None, path: str) -> np.ndarray | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise BatchError("invalid_record", f"{path} 必须是数值数组或 null")
    try:
        arr = np.asarray([float(item) for item in value], dtype=float)
    except (TypeError, ValueError) as exc:
        raise BatchError("invalid_record", f"{path} 必须是数值数组") from exc
    if arr.ndim != 1:
        raise BatchError("invalid_record", f"{path} 必须是一维数组")
    if dim is not None and arr.shape[0] != dim:
        raise BatchError("invalid_record", f"{path} 维度与其它记录不一致")
    if not np.all(np.isfinite(arr)):
        return None
    return arr


def _finite_matrix(value: Any, dim: int | None, path: str) -> np.ndarray | None:
    if value is None:
        return None
    try:
        arr = np.asarray(value, dtype=float)
    except (TypeError, ValueError) as exc:
        raise BatchError("invalid_record", f"{path} 必须是数值矩阵或 null") from exc
    if arr.ndim != 2 or arr.shape[0] != arr.shape[1]:
        raise BatchError("invalid_record", f"{path} 必须是方阵")
    if dim is not None and arr.shape[0] != dim:
        raise BatchError("invalid_record", f"{path} 维度与均值不一致")
    if not np.all(np.isfinite(arr)):
        return None
    return arr


def _mean_interval(mean: np.ndarray, cov: np.ndarray | None, n: int) -> list[list[float]] | None:
    if n < 2 or cov is None:
        return None
    df = n - 1
    t_crit = float(_stats.t.ppf(0.975, df))
    diag = np.diag(cov)
    half = t_crit * np.sqrt(np.maximum(diag, 0.0) / n)
    return [[float(m - h), float(m + h)] for m, h in zip(mean, half, strict=True)]


def aggregate_machine_results(
    records: Sequence[Mapping[str, Any]] | str | bytes,
    *,
    direct: bool = False,
) -> dict[str, Any]:
    """Aggregate per-repeat means/covariances across machines and repeats.

    For non-direct (moment/trajectory) records each row carries a noise
    trajectory mean ``mu`` and a quantum covariance ``V``; the combined law is
    ``E[V] + Cov(mu)``.  For direct readout records the sample covariance is
    already the full distribution, so no quantum covariance is added again.
    """

    if not isinstance(records, Sequence) or isinstance(records, (str, bytes)):
        raise BatchError("invalid_record", "records 必须是数组")
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for index, record in enumerate(records):
        if not isinstance(record, Mapping):
            raise BatchError("invalid_record", f"records[{index}] 必须是对象")
        machine_id = record.get("machine_id")
        if not isinstance(machine_id, str) or not machine_id:
            raise BatchError("invalid_record", f"records[{index}].machine_id 无效")
        grouped.setdefault(machine_id, []).append(record)
    dim: int | None = None
    within: dict[str, Any] = {}
    all_means: list[np.ndarray] = []
    all_V: list[np.ndarray] = []
    all_direct_rows: list[np.ndarray] = []
    total_missing = 0
    missing_by_machine: dict[str, int] = {}
    for machine_id in sorted(grouped):
        rows = grouped[machine_id]
        means: list[np.ndarray] = []
        covs: list[np.ndarray] = []
        samples_rows: list[np.ndarray] = []
        missing = 0
        missing_reasons: dict[str, int] = {}
        repeats_seen: list[int] = []
        for row_index, row in enumerate(rows):
            if row.get("repeat") is not None and isinstance(row.get("repeat"), int):
                repeats_seen.append(int(row["repeat"]))
            if row.get("missing", False):
                missing += 1
                missing_reasons["declared_missing"] = missing_reasons.get("declared_missing", 0) + 1
                continue
            if direct:
                samples = row.get("samples")
                if samples is None:
                    missing += 1
                    missing_reasons["no_samples"] = missing_reasons.get("no_samples", 0) + 1
                    continue
                try:
                    arr = np.asarray(samples, dtype=float)
                except (TypeError, ValueError) as exc:
                    raise BatchError(
                        "invalid_record", f"{machine_id}[{row_index}].samples 无效"
                    ) from exc
                if arr.ndim == 1:
                    arr = arr.reshape(1, -1)
                if arr.ndim != 2 or arr.shape[0] == 0:
                    missing += 1
                    missing_reasons["empty_samples"] = missing_reasons.get("empty_samples", 0) + 1
                    continue
                if dim is None:
                    dim = arr.shape[1]
                elif arr.shape[1] != dim:
                    raise BatchError("invalid_record", "直接读数样本维度不一致")
                finite_rows = [item for item in arr if np.all(np.isfinite(item))]
                if len(finite_rows) != arr.shape[0]:
                    missing += 1
                    missing_reasons["non_finite"] = missing_reasons.get("non_finite", 0) + 1
                if finite_rows:
                    samples_rows.extend(finite_rows)
            else:
                mu = _finite_vector(row.get("mean"), dim, f"{machine_id}[{row_index}].mean")
                if mu is None:
                    missing += 1
                    missing_reasons["invalid_mean"] = missing_reasons.get("invalid_mean", 0) + 1
                    continue
                if dim is None:
                    dim = int(mu.shape[0])
                V = _finite_matrix(
                    row.get("covariance"), dim, f"{machine_id}[{row_index}].covariance"
                )
                if V is None:
                    missing += 1
                    missing_reasons["invalid_covariance"] = (
                        missing_reasons.get("invalid_covariance", 0) + 1
                    )
                    continue
                means.append(mu)
                covs.append(V)
        dim_i = 0 if dim is None else dim
        entries = samples_rows if direct else means
        n = len(entries)
        mean_vec: np.ndarray | None = None
        combined: np.ndarray | None = None
        interval: list[list[float]] | None = None
        intervals_reason: str | None = None
        if n > 0:
            assert dim is not None
            if direct:
                arr = np.asarray(samples_rows, dtype=float)
                mean_vec = arr.mean(axis=0)
                combined = (
                    np.cov(arr, rowvar=False, ddof=1).reshape(dim_i, dim_i)
                    if n >= 2
                    else None
                )
                interval = _mean_interval(mean_vec, combined, n)
                all_direct_rows.extend(samples_rows)
            else:
                arr_mu = np.asarray(means, dtype=float)
                mean_vec = arr_mu.mean(axis=0)
                mean_V = np.mean(np.asarray(covs, dtype=float), axis=0)
                cov_mu = (
                    np.cov(arr_mu, rowvar=False, ddof=1).reshape(dim_i, dim_i)
                    if n >= 2
                    else None
                )
                combined = None if cov_mu is None else mean_V + cov_mu
                interval = _mean_interval(mean_vec, combined, n)
                all_means.extend(means)
                all_V.extend(covs)
        if (interval is None) and n > 0:
            intervals_reason = "insufficient_samples"
        within[machine_id] = {
            "n": n,
            "missing": missing,
            "missing_reasons": missing_reasons,
            "repeats": sorted(set(repeats_seen)),
            "mean": [float(x) for x in mean_vec] if mean_vec is not None else None,
            "sample_covariance_of_means": (
                (
                    [
                        list(map(float, row))
                        for row in np.cov(
                            np.asarray(entries, dtype=float), rowvar=False, ddof=1
                        ).reshape(dim_i, dim_i)
                    ]
                    if n >= 2
                    else None
                )
                if direct
                else (
                    [
                        list(map(float, row))
                        for row in np.cov(
                            np.asarray(means, dtype=float), rowvar=False, ddof=1
                        ).reshape(dim_i, dim_i)
                    ]
                    if n >= 2
                    else None
                )
            ),
            "combined_covariance": (
                [list(map(float, row)) for row in combined] if combined is not None else None
            ),
            "mean_interval": interval,
            "intervals_reason": intervals_reason,
        }
        total_missing += missing
        missing_by_machine[machine_id] = missing
    machine_ids = sorted(within)
    machine_means = [
        np.asarray(within[mid]["mean"], dtype=float)
        for mid in machine_ids
        if within[mid]["mean"] is not None
    ]
    between: dict[str, Any]
    if len(machine_means) >= 2:
        between_cov = np.cov(np.asarray(machine_means), rowvar=False, ddof=1)
        if np.ndim(between_cov) == 0:
            between_cov = np.asarray([[float(between_cov)]])
        between = {
            "machine_count": len(machine_means),
            "covariance": [[float(x) for x in row] for row in between_cov],
            "reason": None,
        }
    else:
        between = {
            "machine_count": len(machine_means),
            "covariance": None,
            "reason": "insufficient_machines",
        }
    total_n = sum(within[mid]["n"] for mid in machine_ids)
    overall_mean: list[float] | None = None
    overall_cov: list[list[float]] | None = None
    overall_interval: list[list[float]] | None = None
    overall_reason: str | None = None
    if direct and total_n > 0:
        assert dim is not None
        arr = np.asarray(all_direct_rows, dtype=float)
        mean_vec = arr.mean(axis=0)
        overall_mean = [float(x) for x in mean_vec]
        if total_n >= 2:
            cov = np.cov(arr, rowvar=False, ddof=1).reshape(dim_i, dim_i)
            overall_cov = [[float(x) for x in row] for row in cov]
            overall_interval = _mean_interval(mean_vec, cov, total_n)
        else:
            overall_reason = "insufficient_samples"
    elif not direct and total_n > 0:
        assert dim is not None
        arr_mu = np.asarray(all_means, dtype=float)
        mean_vec = arr_mu.mean(axis=0)
        overall_mean = [float(x) for x in mean_vec]
        if total_n >= 2:
            mean_V = np.mean(np.asarray(all_V, dtype=float), axis=0)
            cov_mu = np.cov(arr_mu, rowvar=False, ddof=1).reshape(dim_i, dim_i)
            cov = mean_V + cov_mu
            overall_cov = [[float(x) for x in row] for row in cov]
            overall_interval = _mean_interval(mean_vec, cov, total_n)
        else:
            overall_reason = "insufficient_samples"
    if overall_interval is None and total_n > 0 and overall_reason is None:
        overall_reason = "insufficient_samples"
    return {
        "covariance_source": ("direct_readout_statistics" if direct else "E[V]+Cov(mu)"),
        "direct": bool(direct),
        "effective_samples": total_n,
        "machine_count": len(machine_ids),
        "missing": total_missing,
        "missing_by_machine": missing_by_machine,
        "within_machine": within,
        "between_machine": between,
        "overall": {
            "mean": overall_mean,
            "combined_covariance": overall_cov,
            "mean_interval": overall_interval,
            "intervals_reason": overall_reason,
        },
    }
