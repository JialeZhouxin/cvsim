"""SQLite experiment store: immutable snapshots, transactions and results.

One local database file holds experiments, machines, branch heads, commits,
checkpoint arrays, result rows and command records.  Every commit verifies the
expected parent head and checkpoint content, then writes state data, result
rows, command receipt and the new head in a single transaction so a failure
or lost reply never leaves a half-written commit.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from cvsim.lab.engineering_checkpoint import (
    decode_engineering_session_checkpoint,
    encode_engineering_session_checkpoint,
)
from cvsim.lab.engineering_run import (
    PreparedEngineeringRun,
    rebuild_engineering_run,
    summarize_engineering_run,
)
from cvsim.lab.experiment_compat import assess_report_compatibility
from cvsim.lab.experiment_session import (
    Session,
    Transition,
    bind_machine_to_prepared,
)
from cvsim.lab.network_run import PreparedRun, prepare_run
from cvsim.tdm.checkpoint import (
    CHECKPOINT_SCHEMA,
    ENGINEERING_CHECKPOINT_SCHEMA,
    CheckpointBundle,
    CheckpointError,
    _hash_json,
    decode_checkpoint,
    encode_checkpoint,
)
from cvsim.tdm.errors import TdmError
from cvsim.tdm.machine import MachineSnapshot
from cvsim.tdm.network_io import dump_design, parse_design

__all__ = [
    "STORE_SCHEMA_VERSION",
    "StoreError",
    "CommitReceipt",
    "ExperimentStore",
]

STORE_SCHEMA_VERSION = 2


class StoreError(TdmError):
    """Structured storage error with code and diagnostic details."""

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


@dataclass(frozen=True)
class CommitReceipt:
    experiment_id: str
    branch_id: str
    commit_id: str
    parent_commit_id: str | None
    version: int
    command_id: str | None
    request_digest: str | None
    committed_at: float
    checkpoint_digest: str
    result_rows: int
    session_summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "branch_id": self.branch_id,
            "commit_id": self.commit_id,
            "parent_commit_id": self.parent_commit_id,
            "version": self.version,
            "command_id": self.command_id,
            "request_digest": self.request_digest,
            "committed_at": self.committed_at,
            "checkpoint_digest": self.checkpoint_digest,
            "result_rows": self.result_rows,
            "session_summary": dict(self.session_summary),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CommitReceipt:
        return cls(
            experiment_id=str(raw["experiment_id"]),
            branch_id=str(raw["branch_id"]),
            commit_id=str(raw["commit_id"]),
            parent_commit_id=raw.get("parent_commit_id"),
            version=int(raw["version"]),
            command_id=raw.get("command_id"),
            request_digest=raw.get("request_digest"),
            committed_at=float(raw["committed_at"]),
            checkpoint_digest=str(raw["checkpoint_digest"]),
            result_rows=int(raw.get("result_rows", 0)),
            session_summary=dict(raw.get("session_summary", {})),
        )


def branch_key(experiment_id: str, branch_name: str) -> str:
    if not isinstance(experiment_id, str) or not experiment_id:
        raise StoreError("invalid_argument", "experiment_id 必须是非空字符串")
    if not isinstance(branch_name, str) or not branch_name:
        raise StoreError("invalid_argument", "branch 必须是非空字符串")
    if "/" in experiment_id or "/" in branch_name:
        raise StoreError("invalid_argument", "实验与分支名不能包含斜杠")
    return f"{experiment_id}/{branch_name}"


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, complex):
        return {"re": value.real, "im": value.imag}
    return value


def _dumps(value: Any) -> str:
    return json.dumps(
        _json_safe(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


class ExperimentStore:
    """Single-file transactional store for persistent experiments."""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        if isinstance(path, str):
            text = path
            if not text or text.startswith(":memory:"):
                raise StoreError("invalid_store_path", "实验库路径必须是非空本地文件")
            self.path = Path(text).resolve()
        elif isinstance(path, Path):
            self.path = path.resolve()
        else:
            raise StoreError("invalid_store_path", "实验库路径必须是文件路径")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._execute("PRAGMA journal_mode=WAL")
        self._execute("PRAGMA synchronous=FULL")
        self._execute("PRAGMA foreign_keys=ON")
        self._execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        self._init_schema()

    # -- test/fault hooks -------------------------------------------------
    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, params)

    def _fault_hook(self, stage: str, info: Mapping[str, Any]) -> None:
        """Fault injection point for tests; default does nothing."""

    def _init_schema(self) -> None:
        with self._lock:
            self._execute("BEGIN IMMEDIATE")
            try:
                statements = [
                    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS machines ("
                    " machine_id TEXT NOT NULL, version INTEGER NOT NULL,"
                    " identity TEXT NOT NULL, snapshot_json TEXT NOT NULL,"
                    " PRIMARY KEY (machine_id, version))",
                    "CREATE TABLE IF NOT EXISTS experiments ("
                    " experiment_id TEXT PRIMARY KEY, identity TEXT NOT NULL,"
                    " prepared_json TEXT NOT NULL, metadata_json TEXT NOT NULL,"
                    " created_at REAL NOT NULL)",
                    "CREATE TABLE IF NOT EXISTS branches ("
                    " branch_key TEXT PRIMARY KEY, experiment_id TEXT NOT NULL,"
                    " branch_name TEXT NOT NULL, parent_branch_key TEXT,"
                    " fork_commit_id TEXT, metadata_json TEXT NOT NULL,"
                    " created_at REAL NOT NULL, head_commit_id TEXT,"
                    " head_version INTEGER NOT NULL DEFAULT 0,"
                    " UNIQUE (experiment_id, branch_name))",
                    "CREATE TABLE IF NOT EXISTS commits ("
                    " commit_id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL,"
                    " branch_key TEXT NOT NULL, parent_commit_id TEXT,"
                    " version INTEGER NOT NULL, command_id TEXT,"
                    " request_digest TEXT, checkpoint_meta_json TEXT NOT NULL,"
                    " checkpoint_digest TEXT NOT NULL, result_rows INTEGER NOT NULL,"
                    " session_summary_json TEXT NOT NULL, created_at REAL NOT NULL,"
                    " order_index INTEGER NOT NULL)",
                    "CREATE INDEX IF NOT EXISTS idx_commits_branch"
                    " ON commits (branch_key, version)",
                    "CREATE TABLE IF NOT EXISTS state_data ("
                    " commit_id TEXT NOT NULL, name TEXT NOT NULL, dtype TEXT NOT NULL,"
                    " shape_json TEXT NOT NULL, nbytes INTEGER NOT NULL,"
                    " sha256 TEXT NOT NULL, data BLOB NOT NULL,"
                    " PRIMARY KEY (commit_id, name))",
                    "CREATE TABLE IF NOT EXISTS results ("
                    " commit_id TEXT NOT NULL, row_index INTEGER NOT NULL,"
                    " order_index INTEGER NOT NULL, experiment_id TEXT NOT NULL,"
                    " branch_key TEXT NOT NULL, setting TEXT NOT NULL,"
                    " kind TEXT NOT NULL, channel TEXT, slot INTEGER,"
                    " start_slot INTEGER, end_slot INTEGER,"
                    " payload_json TEXT NOT NULL, PRIMARY KEY (commit_id, row_index))",
                    "CREATE INDEX IF NOT EXISTS idx_results_branch"
                    " ON results (branch_key, order_index)",
                    "CREATE TABLE IF NOT EXISTS commands ("
                    " branch_key TEXT NOT NULL, experiment_id TEXT NOT NULL,"
                    " command_id TEXT NOT NULL, request_digest TEXT NOT NULL,"
                    " status TEXT NOT NULL, record_json TEXT NOT NULL,"
                    " created_at REAL NOT NULL, updated_at REAL NOT NULL,"
                    " PRIMARY KEY (branch_key, command_id))",
                    "CREATE TABLE IF NOT EXISTS waveform_blocks ("
                    " commit_id TEXT NOT NULL, block_id TEXT NOT NULL,"
                    " experiment_id TEXT NOT NULL, branch_key TEXT NOT NULL,"
                    " setting TEXT NOT NULL, detector TEXT NOT NULL,"
                    " slot INTEGER NOT NULL, payload_json TEXT NOT NULL,"
                    " created_at REAL NOT NULL,"
                    " PRIMARY KEY (commit_id, block_id))",
                    "CREATE INDEX IF NOT EXISTS idx_waveform_branch"
                    " ON waveform_blocks (branch_key, slot)",
                    "CREATE TABLE IF NOT EXISTS reports ("
                    " experiment_id TEXT NOT NULL, branch_key TEXT NOT NULL,"
                    " report_id TEXT NOT NULL, kind TEXT NOT NULL,"
                    " payload_json TEXT NOT NULL, created_at REAL NOT NULL,"
                    " PRIMARY KEY (experiment_id, branch_key, report_id))",
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                ]
                for sql in statements:
                    if "?" in sql:
                        self._execute(sql, (str(STORE_SCHEMA_VERSION),))
                    else:
                        self._execute(sql)
                row = self._execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                stored_version = int(row["value"])
                if stored_version > STORE_SCHEMA_VERSION:
                    raise StoreError(
                        "unsupported_store_version",
                        f"实验库版本 {stored_version} 高于当前支持的 {STORE_SCHEMA_VERSION}",
                    )
                if stored_version < STORE_SCHEMA_VERSION:
                    # v1 stores predate the P7 derived reports table; the
                    # CREATE TABLE IF NOT EXISTS above is idempotent and the
                    # version bump records that the schema now includes it.
                    self._execute(
                        "UPDATE meta SET value=? WHERE key='schema_version'",
                        (str(STORE_SCHEMA_VERSION),),
                    )
                self._execute("COMMIT")
            except Exception:
                self._execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> ExperimentStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _require_open(self) -> None:
        if self._closed:
            raise StoreError("store_closed", "实验库连接已关闭")

    # -- machines ---------------------------------------------------------
    def register_machine(self, machine: MachineSnapshot) -> dict[str, Any]:
        if not isinstance(machine, MachineSnapshot):
            raise StoreError("invalid_machine", "需要 MachineSnapshot")
        payload = machine.to_dict()
        with self._lock:
            self._require_open()
            self._execute("BEGIN IMMEDIATE")
            try:
                row = self._execute(
                    "SELECT identity FROM machines WHERE machine_id=? AND version=?",
                    (machine.machine_id, machine.version),
                ).fetchone()
                if row is not None:
                    if row["identity"] != machine.identity:
                        raise StoreError(
                            "machine_version_conflict",
                            f"机器 {machine.machine_id}@{machine.version} 已存在不同内容",
                        )
                    self._execute("COMMIT")
                    return payload
                self._execute(
                    "INSERT INTO machines (machine_id, version, identity, snapshot_json)"
                    " VALUES (?,?,?,?)",
                    (machine.machine_id, machine.version, machine.identity, _dumps(payload)),
                )
                self._execute("COMMIT")
            except StoreError:
                self._execute("ROLLBACK")
                raise
            except sqlite3.Error as exc:
                self._execute("ROLLBACK")
                raise StoreError(
                    "storage_failure", "保存机器失败", details={"error": str(exc)}
                ) from exc
        return payload

    def get_machine(self, machine_id: str, version: int | None = None) -> dict[str, Any] | None:
        with self._lock:
            self._require_open()
            if version is None:
                row = self._execute(
                    "SELECT snapshot_json FROM machines WHERE machine_id=?"
                    " ORDER BY version DESC LIMIT 1",
                    (machine_id,),
                ).fetchone()
            else:
                row = self._execute(
                    "SELECT snapshot_json FROM machines WHERE machine_id=? AND version=?",
                    (machine_id, int(version)),
                ).fetchone()
            return None if row is None else json.loads(row["snapshot_json"])

    def list_machines(self) -> list[dict[str, Any]]:
        with self._lock:
            self._require_open()
            rows = self._execute(
                "SELECT snapshot_json FROM machines ORDER BY machine_id, version"
            ).fetchall()
            return [json.loads(row["snapshot_json"]) for row in rows]

    # -- experiments and branches ----------------------------------------
    def create_experiment(
        self,
        experiment_id: str,
        prepared: PreparedRun | Any,
        *,
        machine: MachineSnapshot | None = None,
        metadata: Mapping[str, Any] | None = None,
        main_branch: str = "main",
        parameter_overrides: Mapping[str, Any] | None = None,
        engineering_run: PreparedEngineeringRun | None = None,
    ) -> dict[str, Any]:
        if not isinstance(experiment_id, str) or not experiment_id or "/" in experiment_id:
            raise StoreError("invalid_argument", "experiment_id 必须是非空且不含斜杠")
        if engineering_run is None and isinstance(prepared, PreparedEngineeringRun):
            engineering_run = prepared
        if engineering_run is not None:
            if not isinstance(engineering_run, PreparedEngineeringRun):
                raise StoreError("invalid_prepared", "engineering_run 类型无效")
            if isinstance(prepared, PreparedEngineeringRun):
                effective = prepared.prepared
            else:
                effective = bind_machine_to_prepared(
                    prepared, machine, parameter_overrides=parameter_overrides
                )
            if effective.fingerprint != engineering_run.prepared.fingerprint:
                raise StoreError(
                    "invalid_prepared",
                    "工程准备数据与光学准备运行指纹不一致",
                )
        else:
            effective = bind_machine_to_prepared(
                prepared, machine, parameter_overrides=parameter_overrides
            )
        if not isinstance(effective, PreparedRun):
            raise StoreError("invalid_prepared", "需要 PreparedRun 或 PreparedProject")
        prepared_payload: dict[str, Any] = {
            "design": dump_design(effective.design),
            "settings": effective.settings,
            "fingerprint": effective.fingerprint,
        }
        identity_payload: dict[str, Any] = {
            "prepared_fingerprint": effective.fingerprint,
            "machine_identity": machine.identity if machine else None,
            "metadata": dict(metadata or {}),
        }
        if engineering_run is not None:
            prepared_payload["engineering"] = _json_safe(dict(engineering_run.stored_config))
            prepared_payload["engineering_fingerprint"] = engineering_run.engineering_fingerprint
            prepared_payload["engineering_identity"] = engineering_run.identity
            prepared_payload["engineering_summary"] = _json_safe(
                summarize_engineering_run(engineering_run)
            )
            identity_payload["engineering_identity"] = engineering_run.identity
        identity = hashlib.sha256(
            _dumps(identity_payload).encode("utf-8")
        ).hexdigest()
        meta = {
            "machine_id": machine.machine_id if machine else None,
            "machine_version": machine.version if machine else None,
            "machine_identity": machine.identity if machine else None,
            "design_id": effective.design_id,
            "revision": effective.revision,
        }
        if engineering_run is not None:
            meta["engineering"] = _json_safe(summarize_engineering_run(engineering_run))
        meta.update(dict(metadata or {}))
        created_at = time.time()
        key = branch_key(experiment_id, main_branch)
        with self._lock:
            self._require_open()
            if machine is not None:
                self.register_machine(machine)
            self._execute("BEGIN IMMEDIATE")
            try:
                existing = self._execute(
                    "SELECT identity FROM experiments WHERE experiment_id=?",
                    (experiment_id,),
                ).fetchone()
                if existing is not None:
                    raise StoreError("experiment_exists", f"实验 {experiment_id!r} 已存在")
                self._execute(
                    "INSERT INTO experiments (experiment_id, identity, prepared_json,"
                    " metadata_json, created_at) VALUES (?,?,?,?,?)",
                    (
                        experiment_id,
                        identity,
                        _dumps(prepared_payload),
                        _dumps(meta),
                        created_at,
                    ),
                )
                self._execute(
                    "INSERT INTO branches (branch_key, experiment_id, branch_name,"
                    " parent_branch_key, fork_commit_id, metadata_json, created_at,"
                    " head_commit_id, head_version) VALUES (?,?,?,?,?,?,?,?,?)",
                    (key, experiment_id, main_branch, None, None, "{}", created_at, None, 0),
                )
                self._execute("COMMIT")
            except StoreError:
                self._execute("ROLLBACK")
                raise
            except sqlite3.Error as exc:
                self._execute("ROLLBACK")
                raise StoreError(
                    "storage_failure", "创建实验失败", details={"error": str(exc)}
                ) from exc
        return {
            "experiment_id": experiment_id,
            "identity": identity,
            "prepared_fingerprint": effective.fingerprint,
            "metadata": meta,
            "branches": [self.get_branch(key)],
            "created_at": created_at,
        }

    def get_experiment(self, experiment_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._require_open()
            row = self._execute(
                "SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)
            ).fetchone()
            if row is None:
                return None
            prepared_payload = json.loads(row["prepared_json"])
            return {
                "experiment_id": row["experiment_id"],
                "identity": row["identity"],
                "prepared_fingerprint": prepared_payload.get("fingerprint"),
                "metadata": json.loads(row["metadata_json"]),
                "created_at": row["created_at"],
                "branches": self.list_branches(experiment_id),
            }

    def list_experiments(self) -> list[dict[str, Any]]:
        with self._lock:
            self._require_open()
            rows = self._execute("SELECT experiment_id FROM experiments ORDER BY rowid").fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                item = self.get_experiment(row["experiment_id"])
                if item is not None:
                    items.append(item)
            return items

    def get_prepared(self, experiment_id: str) -> PreparedRun:
        with self._lock:
            self._require_open()
            row = self._execute(
                "SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)
            ).fetchone()
            if row is None:
                raise StoreError("unknown_experiment", f"未知实验 {experiment_id!r}")
            return self._prepared_from_conn(row)

    def _engineering_from_row(
        self, conn_row: sqlite3.Row, prepared: PreparedRun
    ) -> PreparedEngineeringRun | None:
        try:
            payload = json.loads(conn_row["prepared_json"])
        except Exception as exc:  # noqa: BLE001
            raise StoreError("corrupted_experiment", f"实验准备数据损坏：{exc}") from exc
        stored = payload.get("engineering")
        if stored is None:
            return None
        try:
            run = rebuild_engineering_run(prepared, stored)
        except TdmError as exc:
            raise StoreError(
                "corrupted_experiment",
                f"工程配置重建失败：{exc}",
                details={"reason": getattr(exc, "code", "invalid")},
            ) from exc
        expected_identity = payload.get("engineering_identity")
        if expected_identity is not None and run.identity != expected_identity:
            raise StoreError(
                "corrupted_experiment",
                "工程配置身份摘要与记录不一致",
                details={
                    "expected": expected_identity,
                    "actual": run.identity,
                },
            )
        return run

    def get_engineering_prepared(
        self, experiment_id: str
    ) -> PreparedEngineeringRun | None:
        with self._lock:
            self._require_open()
            row = self._execute(
                "SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)
            ).fetchone()
            if row is None:
                raise StoreError("unknown_experiment", f"未知实验 {experiment_id!r}")
            prepared = self._prepared_from_conn(row)
            return self._engineering_from_row(row, prepared)

    def get_commit_version(self, commit_id: str) -> int | None:
        """Return the branch version recorded for one commit, if present."""

        with self._lock:
            self._require_open()
            row = self._execute(
                "SELECT version FROM commits WHERE commit_id=?", (commit_id,)
            ).fetchone()
            return None if row is None else int(row["version"])

    def observation_units(self, experiment_id: str) -> dict[str, str]:
        """Return target-name to unit mapping from the stored flat design."""

        with self._lock:
            self._require_open()
            row = self._execute(
                "SELECT prepared_json FROM experiments WHERE experiment_id=?",
                (experiment_id,),
            ).fetchone()
            if row is None:
                raise StoreError("unknown_experiment", f"未知实验 {experiment_id!r}")
            try:
                payload = json.loads(row["prepared_json"])
            except (TypeError, ValueError):
                return {}
            design = payload.get("design") if isinstance(payload, Mapping) else None
            observations = (
                design.get("observations") if isinstance(design, Mapping) else None
            )
            targets = (
                observations.get("targets") if isinstance(observations, Mapping) else None
            )
            units: dict[str, str] = {}
            if isinstance(targets, list):
                for target in targets:
                    if not isinstance(target, Mapping):
                        continue
                    name = target.get("name")
                    unit = target.get("unit", "raw")
                    if isinstance(name, str) and name and isinstance(unit, str) and unit:
                        units[name] = unit
            return units

    def pending_commands(self) -> list[dict[str, Any]]:
        """Return commands still marked accepted/running after a restart."""

        with self._lock:
            self._require_open()
            rows = self._execute(
                "SELECT branch_key, experiment_id, command_id, request_digest, status,"
                " record_json FROM commands WHERE status IN"
                " ('accepted','running','pause_requested')"
            ).fetchall()
            return [
                {
                    "branch_key": row["branch_key"],
                    "experiment_id": row["experiment_id"],
                    "command_id": row["command_id"],
                    "request_digest": row["request_digest"],
                    "status": row["status"],
                    "record": json.loads(row["record_json"]),
                }
                for row in rows
            ]

    def _prepared_from_conn(self, conn_row: sqlite3.Row) -> PreparedRun:
        try:
            payload = json.loads(conn_row["prepared_json"])
            design = parse_design(payload["design"])
            prepared = prepare_run(design, payload.get("settings"))
        except Exception as exc:  # noqa: BLE001
            raise StoreError("corrupted_experiment", f"实验准备数据损坏：{exc}") from exc
        if payload.get("fingerprint") and prepared.fingerprint != payload["fingerprint"]:
            raise StoreError(
                "corrupted_experiment",
                "实验准备数据指纹与记录不一致",
                details={"expected": payload["fingerprint"], "actual": prepared.fingerprint},
            )
        return prepared

    def _resolve_branch_conn(self, branch_id: str, experiment_id: str | None = None) -> sqlite3.Row:
        with self._lock:
            row = self._execute(
                "SELECT * FROM branches WHERE branch_key=?", (branch_id,)
            ).fetchone()
            if row is None and experiment_id is not None:
                key = branch_key(experiment_id, branch_id)
                row = self._execute("SELECT * FROM branches WHERE branch_key=?", (key,)).fetchone()
            if row is None:
                raise StoreError(
                    "unknown_branch", f"未知分支 {branch_id!r}", details={"branch": branch_id}
                )
            return cast(sqlite3.Row, row)

    def get_branch(self, branch_id: str, experiment_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._require_open()
            row = self._resolve_branch_conn(branch_id, experiment_id)
            return self._branch_dict(row)

    def _branch_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "branch_id": row["branch_key"],
            "experiment_id": row["experiment_id"],
            "branch": row["branch_name"],
            "parent_branch_id": row["parent_branch_key"],
            "fork_commit_id": row["fork_commit_id"],
            "commit_id": row["head_commit_id"],
            "version": row["head_version"],
            "metadata": json.loads(row["metadata_json"]),
            "created_at": row["created_at"],
        }

    def list_branches(self, experiment_id: str) -> list[dict[str, Any]]:
        with self._lock:
            self._require_open()
            rows = self._execute(
                "SELECT * FROM branches WHERE experiment_id=? ORDER BY rowid",
                (experiment_id,),
            ).fetchall()
            return [self._branch_dict(row) for row in rows]

    def create_branch(
        self,
        experiment_id: str,
        branch_name: str,
        parent_commit_id: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        key = branch_key(experiment_id, branch_name)
        with self._lock:
            self._require_open()
            self._execute("BEGIN IMMEDIATE")
            try:
                exp = self._execute(
                    "SELECT experiment_id FROM experiments WHERE experiment_id=?",
                    (experiment_id,),
                ).fetchone()
                if exp is None:
                    raise StoreError("unknown_experiment", f"未知实验 {experiment_id!r}")
                parent = self._execute(
                    "SELECT * FROM commits WHERE commit_id=?", (parent_commit_id,)
                ).fetchone()
                if parent is None or parent["experiment_id"] != experiment_id:
                    raise StoreError(
                        "unknown_commit", f"父提交 {parent_commit_id!r} 不存在或不属于当前实验"
                    )
                existing = self._execute(
                    "SELECT * FROM branches WHERE branch_key=?", (key,)
                ).fetchone()
                if existing is not None:
                    raise StoreError("branch_exists", f"分支 {branch_name!r} 已存在")
                self._execute(
                    "INSERT INTO branches (branch_key, experiment_id, branch_name,"
                    " parent_branch_key, fork_commit_id, metadata_json, created_at,"
                    " head_commit_id, head_version) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        experiment_id,
                        branch_name,
                        parent["branch_key"],
                        parent_commit_id,
                        _dumps(dict(metadata or {})),
                        time.time(),
                        parent_commit_id,
                        0,
                    ),
                )
                self._execute("COMMIT")
            except StoreError:
                self._execute("ROLLBACK")
                raise
            except sqlite3.Error as exc:
                self._execute("ROLLBACK")
                raise StoreError(
                    "storage_failure", "创建分支失败", details={"error": str(exc)}
                ) from exc
        return self.get_branch(key)

    def branch_commit_count(self, experiment_id: str, branch_id: str) -> int:
        """Return how many commits belong directly to one branch row."""

        with self._lock:
            self._require_open()
            row = self._resolve_branch_conn(branch_id, experiment_id)
            if row["experiment_id"] != experiment_id:
                raise StoreError("unknown_branch", "分支不属于当前实验")
            count = self._execute(
                "SELECT COUNT(*) AS c FROM commits WHERE branch_key=?",
                (row["branch_key"],),
            ).fetchone()
            return int(count["c"]) if count is not None else 0

    def discard_uncommitted_branch(
        self, experiment_id: str, branch_name: str, parent_commit_id: str
    ) -> bool:
        """Remove a half-created fork branch that has no commits yet.

        Used to roll back the crash window between ``create_branch`` and the
        first fork commit so a client retry with the same branch name starts
        clean instead of hitting ``branch_exists``.
        """

        key = branch_key(experiment_id, branch_name)
        with self._lock:
            self._require_open()
            self._execute("BEGIN IMMEDIATE")
            try:
                row = self._execute(
                    "SELECT * FROM branches WHERE branch_key=?", (key,)
                ).fetchone()
                if row is None:
                    self._execute("COMMIT")
                    return False
                commits = self._execute(
                    "SELECT COUNT(*) AS c FROM commits WHERE branch_key=?", (key,)
                ).fetchone()
                if (
                    int(commits["c"]) > 0
                    or row["experiment_id"] != experiment_id
                    or row["head_commit_id"] != parent_commit_id
                    or int(row["head_version"]) != 0
                ):
                    self._execute("ROLLBACK")
                    return False
                self._execute("DELETE FROM branches WHERE branch_key=?", (key,))
                self._execute("COMMIT")
                return True
            except Exception:
                self._execute("ROLLBACK")
                raise

    # -- integrity helpers ------------------------------------------------
    def _verify_integrity_conn(self, commit_row: sqlite3.Row) -> None:
        meta_raw = commit_row["checkpoint_meta_json"]
        try:
            meta = json.loads(meta_raw)
        except json.JSONDecodeError as exc:
            raise StoreError(
                "corrupted_commit",
                "提交检查点元数据不是有效 JSON",
                details={"commit_id": commit_row["commit_id"]},
            ) from exc
        if meta.get("schema") not in {CHECKPOINT_SCHEMA, ENGINEERING_CHECKPOINT_SCHEMA}:
            raise StoreError(
                "corrupted_commit",
                "提交检查点版本不受支持",
                details={"commit_id": commit_row["commit_id"]},
            )
        if _hash_json(meta) != commit_row["checkpoint_digest"]:
            raise StoreError(
                "corrupted_commit",
                "提交检查点元数据摘要不匹配",
                details={"commit_id": commit_row["commit_id"]},
            )
        specs = meta.get("array_specs")
        if not isinstance(specs, Mapping):
            raise StoreError(
                "corrupted_commit",
                "提交检查点缺少数组描述",
                details={"commit_id": commit_row["commit_id"]},
            )
        rows = self._execute(
            "SELECT name, dtype, shape_json, nbytes, sha256, data FROM state_data"
            " WHERE commit_id=?",
            (commit_row["commit_id"],),
        ).fetchall()
        by_name = {row["name"]: row for row in rows}
        if set(by_name) != set(specs):
            raise StoreError(
                "corrupted_commit",
                "提交状态数组集合与元数据不一致",
                details={"commit_id": commit_row["commit_id"]},
            )
        for name, spec in specs.items():
            row = by_name[name]
            data = bytes(row["data"])
            if (
                row["dtype"] != spec.get("dtype")
                or int(row["nbytes"]) != int(spec.get("nbytes", -1))
                or len(data) != int(spec.get("nbytes", -1))
                or json.loads(row["shape_json"]) != spec.get("shape")
                or hashlib.sha256(data).hexdigest() != spec.get("sha256")
                or row["sha256"] != spec.get("sha256")
            ):
                raise StoreError(
                    "corrupted_commit",
                    f"提交状态数组 {name!r} 损坏",
                    details={"commit_id": commit_row["commit_id"], "array": name},
                )

    def _load_session_conn(self, commit_row: sqlite3.Row) -> Session:
        self._verify_integrity_conn(commit_row)
        meta = json.loads(commit_row["checkpoint_meta_json"])
        exp_row = self._execute(
            "SELECT * FROM experiments WHERE experiment_id=?",
            (commit_row["experiment_id"],),
        ).fetchone()
        if exp_row is None:
            raise StoreError(
                "corrupted_experiment",
                "提交指向的实验记录缺失",
                details={"commit_id": commit_row["commit_id"]},
            )
        prepared = self._prepared_from_conn(exp_row)
        rows = self._execute(
            "SELECT name, data FROM state_data WHERE commit_id=?",
            (commit_row["commit_id"],),
        ).fetchall()
        arrays = {row["name"]: bytes(row["data"]) for row in rows}
        bundle = CheckpointBundle(
            meta=meta,
            arrays=arrays,
            digest=commit_row["checkpoint_digest"],
        )
        try:
            if meta.get("schema") == ENGINEERING_CHECKPOINT_SCHEMA:
                engineering_run = self._engineering_from_row(exp_row, prepared)
                if engineering_run is None:
                    raise CheckpointError(
                        "incompatible_checkpoint",
                        "工程检查点缺少对应的工程实验配置",
                    )
                return cast(
                    Session,
                    decode_engineering_session_checkpoint(
                        bundle, prepared, engineering_run
                    ),
                )
            return cast(Session, decode_checkpoint(bundle, prepared))
        except CheckpointError as exc:
            raise StoreError(
                "corrupted_commit",
                f"提交检查点无法解码：{exc}",
                details={"commit_id": commit_row["commit_id"], "error_code": exc.code},
            ) from exc

    def _last_valid_ancestor_conn(
        self, branch_row: sqlite3.Row, start_commit_id: str
    ) -> str | None:
        current: str | None = start_commit_id
        seen: set[str] = set()
        while current is not None and current not in seen:
            seen.add(current)
            row = self._execute("SELECT * FROM commits WHERE commit_id=?", (current,)).fetchone()
            if row is None:
                return None
            try:
                self._verify_integrity_conn(row)
                return current
            except StoreError:
                current = row["parent_commit_id"]
        return None

    # -- commit and load --------------------------------------------------
    def _resolve_commit_ref(self, branch_row: sqlite3.Row, commit_id: str | None) -> sqlite3.Row:
        if commit_id is None or commit_id == "HEAD":
            target = branch_row["head_commit_id"]
            if target is None:
                raise StoreError(
                    "no_commit",
                    "分支还没有任何提交",
                    details={"branch_id": branch_row["branch_key"]},
                )
        else:
            target = commit_id
        row = self._execute("SELECT * FROM commits WHERE commit_id=?", (target,)).fetchone()
        if row is None:
            raise StoreError(
                "unknown_commit", f"未知提交 {target!r}", details={"commit_id": target}
            )
        return cast(sqlite3.Row, row)

    def commit(
        self,
        expected_head: Mapping[str, Any] | None,
        transition: Transition | Session,
        command: Mapping[str, Any] | None = None,
    ) -> CommitReceipt:
        """Atomically commit one session transition and expected branch head."""

        eng_block: dict[str, Any] = {}
        if isinstance(transition, Transition):
            session = transition.session
            records = transition.records
            moments = transition.moment_results
            kind = transition.kind
            eng_block = dict(transition.engineering or {})
        elif isinstance(transition, Session):
            session = transition
            records = ()
            moments = ()
            kind = "session"
        else:
            raise StoreError("invalid_transition", "commit 需要 Transition 或 Session")
        if not isinstance(session, Session):
            raise StoreError("invalid_transition", "transition 必须持有 Session")
        cmd = dict(command or {})
        command_id = cmd.get("command_id")
        request_digest = cmd.get("request_digest")
        if command_id is not None and (not isinstance(command_id, str) or not command_id):
            raise StoreError("invalid_command", "command_id 必须是非空字符串")
        if command_id is not None and (not isinstance(request_digest, str) or not request_digest):
            raise StoreError("invalid_command", "command 需要 request_digest")
        head_raw = dict(expected_head or {})
        experiment_id = head_raw.get("experiment_id")
        branch_ref = head_raw.get("branch_id") or head_raw.get("branch")
        if branch_ref is None:
            # Fall back to session's branch-independent identity only when a
            # single branch exists; require explicit otherwise.
            raise StoreError("invalid_expected_head", "expected_head 需要 branch_id 或 branch")
        expected_commit = head_raw.get(
            "commit_id", head_raw.get("head_commit_id", head_raw.get("parent_commit_id"))
        )
        expected_version = head_raw.get(
            "version", head_raw.get("branch_version", head_raw.get("head_version"))
        )
        if command_id is not None and cmd.get("commit_id") is not None:
            commit_id = str(cmd["commit_id"])
            if not commit_id:
                raise StoreError("invalid_command", "commit_id 不能为空")
        else:
            commit_id = uuid.uuid4().hex
        if getattr(session, "engineering_run", None) is not None:
            bundle = encode_engineering_session_checkpoint(session)
        else:
            bundle = encode_checkpoint(session)
        meta_json = _dumps(bundle.meta)
        array_specs = bundle.meta.get("array_specs", {})
        rows_to_insert: list[tuple[Any, ...]] = []
        row_index = 0
        for record in records:
            payload = _json_safe(dict(record))
            rows_to_insert.append(
                (
                    commit_id,
                    row_index,
                    session.setting_name,
                    "record",
                    f"{payload.get('instance')}.{payload.get('port')}",
                    int(payload.get("slot", 0)),
                    None,
                    None,
                    _dumps(payload),
                )
            )
            row_index += 1
        for result in moments:
            payload = _json_safe(dict(result))
            rows_to_insert.append(
                (
                    commit_id,
                    row_index,
                    session.setting_name,
                    "moment",
                    str(payload.get("query")),
                    None,
                    int(payload.get("start_slot", 0)),
                    int(payload.get("end_slot", 0)),
                    _dumps(payload),
                )
            )
            row_index += 1
        for window in eng_block.get("windows", []) or []:
            payload = _json_safe(dict(window))
            detector = str(payload.get("detector", ""))
            window_slot = payload.get("slot")
            if window_slot is None:
                start_s = payload.get("start_s")
                period = None
                if getattr(session, "engineering_run", None) is not None:
                    channel = session.engineering_run.channels.get(detector)
                    if channel is not None:
                        period = float(channel.run_plan.slot_period_s)
                if period is None:
                    period = float(
                        getattr(session.prepared_effective.design, "clock_period_s", 0.0)
                        or 0.0
                    )
                if period > 0 and isinstance(start_s, (int, float)) and math.isfinite(
                    float(start_s)
                ):
                    window_slot = int(math.floor(float(start_s) / period + 1e-9))
            rows_to_insert.append(
                (
                    commit_id,
                    row_index,
                    session.setting_name,
                    "window",
                    f"{detector}.window",
                    window_slot,
                    None,
                    None,
                    _dumps(payload),
                )
            )
            row_index += 1
        waveform_rows: list[tuple[Any, ...]] = []
        for block in eng_block.get("waveforms", []) or []:
            payload = _json_safe(dict(block))
            waveform_rows.append(
                (
                    commit_id,
                    str(payload.get("block_id", "")),
                    str(payload.get("detector", "")),
                    int(payload.get("slot", 0)),
                    _dumps(payload),
                )
            )
        created_at = time.time()
        stage = "begin"
        with self._lock:
            self._require_open()
            self._execute("BEGIN IMMEDIATE")
            try:
                if experiment_id is None:
                    branch_row = self._resolve_branch_conn(str(branch_ref))
                    experiment_id = branch_row["experiment_id"]
                else:
                    branch_row = self._resolve_branch_conn(str(branch_ref), str(experiment_id))
                experiment_id = branch_row["experiment_id"]
                if experiment_id != branch_row["experiment_id"]:
                    raise StoreError("invalid_expected_head", "实验与分支不匹配")
                if command_id is not None:
                    existing_cmd = self._execute(
                        "SELECT * FROM commands WHERE branch_key=? AND command_id=?",
                        (branch_row["branch_key"], command_id),
                    ).fetchone()
                    if existing_cmd is not None:
                        if existing_cmd["request_digest"] != request_digest:
                            raise StoreError(
                                "command_conflict",
                                "同一 command_id 的内容不同",
                                details={"command_id": command_id},
                            )
                        record = json.loads(existing_cmd["record_json"])
                        self._execute("COMMIT")
                        receipt_raw = record.get("receipt")
                        if receipt_raw:
                            return CommitReceipt.from_dict(receipt_raw)
                        raise StoreError(
                            "command_in_progress",
                            "命令已受理但尚无提交回执",
                            details={"command_id": command_id},
                        )
                current_commit = branch_row["head_commit_id"]
                expected_commit_value = expected_commit
                if expected_commit_value == "HEAD":
                    expected_commit_value = current_commit
                if current_commit != expected_commit_value:
                    raise StoreError(
                        "head_conflict",
                        "分支头已变化或与预期父提交不一致",
                        details={
                            "current": self._branch_dict(branch_row),
                            "expected_commit_id": expected_commit_value,
                        },
                    )
                if expected_version is not None and int(expected_version) != int(
                    branch_row["head_version"]
                ):
                    raise StoreError(
                        "head_conflict",
                        "分支版本与预期不一致",
                        details={
                            "current": self._branch_dict(branch_row),
                            "expected_version": expected_version,
                        },
                    )
                if current_commit is not None:
                    parent_row = self._execute(
                        "SELECT * FROM commits WHERE commit_id=?", (current_commit,)
                    ).fetchone()
                    if parent_row is None:
                        raise StoreError("head_conflict", "分支头指向不存在的提交")
                    try:
                        self._verify_integrity_conn(parent_row)
                    except StoreError as exc:
                        last_valid = self._last_valid_ancestor_conn(branch_row, current_commit)
                        raise StoreError(
                            "head_corrupted",
                            "当前提交头内容损坏，停止推进",
                            details={
                                "commit_id": current_commit,
                                "last_valid_commit_id": last_valid,
                                "error": exc.message,
                            },
                        ) from exc
                order_row = self._execute(
                    "SELECT COALESCE(MAX(order_index), -1) + 1 AS next FROM commits"
                ).fetchone()
                order_index = int(order_row["next"])
                new_version = int(branch_row["head_version"]) + 1
                self._execute(
                    "INSERT INTO commits (commit_id, experiment_id, branch_key,"
                    " parent_commit_id, version, command_id, request_digest,"
                    " checkpoint_meta_json, checkpoint_digest, result_rows,"
                    " session_summary_json, created_at, order_index)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        commit_id,
                        experiment_id,
                        branch_row["branch_key"],
                        current_commit,
                        new_version,
                        command_id,
                        request_digest,
                        meta_json,
                        bundle.digest,
                        len(rows_to_insert),
                        _dumps(session.to_dict()),
                        created_at,
                        order_index,
                    ),
                )
                stage = "arrays"
                for name, data in bundle.arrays.items():
                    spec = array_specs[name]
                    self._execute(
                        "INSERT INTO state_data (commit_id, name, dtype, shape_json,"
                        " nbytes, sha256, data) VALUES (?,?,?,?,?,?,?)",
                        (
                            commit_id,
                            name,
                            spec["dtype"],
                            _dumps(spec["shape"]),
                            int(spec["nbytes"]),
                            spec["sha256"],
                            sqlite3.Binary(bytes(data)),
                        ),
                    )
                self._fault_hook("after_arrays", {"commit_id": commit_id})
                stage = "results"
                for row in rows_to_insert:
                    payload = row[-1]
                    self._execute(
                        "INSERT INTO results (commit_id, row_index, order_index,"
                        " experiment_id, branch_key, setting, kind, channel, slot,"
                        " start_slot, end_slot, payload_json)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            commit_id,
                            row[1],
                            order_index,
                            experiment_id,
                            branch_row["branch_key"],
                            row[2],
                            row[3],
                            row[4],
                            row[5],
                            row[6],
                            row[7],
                            payload,
                        ),
                    )
                self._fault_hook("after_results", {"commit_id": commit_id})
                stage = "waveforms"
                for block_row in waveform_rows:
                    self._execute(
                        "INSERT INTO waveform_blocks (commit_id, block_id,"
                        " experiment_id, branch_key, setting, detector, slot,"
                        " payload_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            block_row[0],
                            block_row[1],
                            experiment_id,
                            branch_row["branch_key"],
                            session.setting_name,
                            block_row[2],
                            block_row[3],
                            block_row[4],
                            created_at,
                        ),
                    )
                self._fault_hook("after_waveforms", {"commit_id": commit_id})
                stage = "head"
                self._fault_hook("before_head_update", {"commit_id": commit_id})
                summary = session.to_dict()
                receipt = CommitReceipt(
                    experiment_id=experiment_id,
                    branch_id=branch_row["branch_key"],
                    commit_id=commit_id,
                    parent_commit_id=current_commit,
                    version=new_version,
                    command_id=command_id,
                    request_digest=request_digest,
                    committed_at=created_at,
                    checkpoint_digest=bundle.digest,
                    result_rows=len(rows_to_insert),
                    session_summary=summary,
                )
                self._execute(
                    "UPDATE branches SET head_commit_id=?, head_version=? WHERE branch_key=?",
                    (commit_id, new_version, branch_row["branch_key"]),
                )
                if command_id is not None:
                    record = {
                        "command_id": command_id,
                        "request_digest": request_digest,
                        "status": "committed",
                        "kind": kind,
                        "receipt": receipt.to_dict(),
                    }
                    self._execute(
                        "INSERT INTO commands (branch_key, experiment_id, command_id,"
                        " request_digest, status, record_json, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (
                            branch_row["branch_key"],
                            experiment_id,
                            command_id,
                            request_digest,
                            "committed",
                            _dumps(record),
                            created_at,
                            created_at,
                        ),
                    )
                self._execute("COMMIT")
            except StoreError:
                self._execute("ROLLBACK")
                raise
            except sqlite3.Error as exc:
                self._execute("ROLLBACK")
                raise StoreError(
                    "storage_failure",
                    "存储事务失败，已回滚",
                    details={"stage": stage, "error": str(exc)},
                ) from exc
            except Exception as exc:  # noqa: BLE001 - fault injection etc.
                self._execute("ROLLBACK")
                raise StoreError(
                    "fault_injected",
                    f"提交在 {stage} 阶段中断，已回滚",
                    details={"stage": stage, "error": str(exc)},
                ) from exc
        # Post-commit fault hook simulates a lost reply after durable commit.
        try:
            self._fault_hook("after_commit", {"commit_id": commit_id, "receipt": receipt})
        except StoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise StoreError(
                "fault_injected",
                "提交已成功但应答丢失",
                details={
                    "commit_id": commit_id,
                    "committed": True,
                    "error": str(exc),
                },
            ) from exc
        return receipt

    def load_committed(
        self, branch_id: str, commit_id: str | None = "HEAD", *, experiment_id: str | None = None
    ) -> Session:
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            try:
                row = self._resolve_commit_ref(branch_row, commit_id)
                return self._load_session_conn(row)
            except StoreError as exc:
                if exc.code != "corrupted_commit":
                    raise
                target = (
                    commit_id if commit_id not in (None, "HEAD") else branch_row["head_commit_id"]
                )
                last_valid = (
                    self._last_valid_ancestor_conn(branch_row, str(target)) if target else None
                )
                details = dict(exc.details)
                details.setdefault("last_valid_commit_id", last_valid)
                details.setdefault("branch_id", branch_row["branch_key"])
                raise StoreError(
                    "corrupted_commit",
                    exc.message,
                    details=details,
                ) from exc

    def verify_branch(self, branch_id: str, experiment_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            head = branch_row["head_commit_id"]
            if head is None:
                return {
                    "ok": True,
                    "branch_id": branch_row["branch_key"],
                    "head_commit_id": None,
                    "last_valid_commit_id": None,
                    "corrupt_commit_id": None,
                    "error": None,
                }
            current: str | None = head
            seen: set[str] = set()
            first_corrupt: str | None = None
            last_valid: str | None = None
            error: str | None = None
            while current is not None and current not in seen:
                seen.add(current)
                row = self._execute(
                    "SELECT * FROM commits WHERE commit_id=?", (current,)
                ).fetchone()
                if row is None:
                    first_corrupt = first_corrupt or current
                    error = error or "提交记录缺失"
                    break
                try:
                    self._load_session_conn(row)
                    if first_corrupt is None:
                        last_valid = current
                        return {
                            "ok": True,
                            "branch_id": branch_row["branch_key"],
                            "head_commit_id": head,
                            "last_valid_commit_id": head,
                            "corrupt_commit_id": None,
                            "error": None,
                        }
                    last_valid = current
                    break
                except StoreError as exc:
                    if first_corrupt is None:
                        first_corrupt = current
                        error = exc.message
                    current = row["parent_commit_id"]
            return {
                "ok": first_corrupt is None,
                "branch_id": branch_row["branch_key"],
                "head_commit_id": head,
                "last_valid_commit_id": last_valid,
                "corrupt_commit_id": first_corrupt,
                "error": error,
            }

    # -- commands ---------------------------------------------------------
    def get_command(
        self, experiment_id: str, branch_id: str, command_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            row = self._execute(
                "SELECT record_json FROM commands WHERE branch_key=? AND command_id=?",
                (branch_row["branch_key"], command_id),
            ).fetchone()
            if row is None:
                return None
            return cast(dict[str, Any] | None, json.loads(row["record_json"]))

    def put_command(
        self,
        experiment_id: str,
        branch_id: str,
        command_id: str,
        record: Mapping[str, Any],
        *,
        request_digest: str,
        status: str,
        insert_only: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._require_open()
            self._execute("BEGIN IMMEDIATE")
            try:
                branch_row = self._resolve_branch_conn(branch_id, experiment_id)
                existing = self._execute(
                    "SELECT * FROM commands WHERE branch_key=? AND command_id=?",
                    (branch_row["branch_key"], command_id),
                ).fetchone()
                now = time.time()
                if existing is not None:
                    if insert_only:
                        return cast(dict[str, Any], json.loads(existing["record_json"]))
                    if existing["request_digest"] != request_digest:
                        raise StoreError(
                            "command_conflict",
                            "同一 command_id 的内容不同",
                            details={"command_id": command_id},
                        )
                    self._execute(
                        "UPDATE commands SET status=?, record_json=?, updated_at=?"
                        " WHERE branch_key=? AND command_id=?",
                        (
                            status,
                            _dumps(record),
                            now,
                            branch_row["branch_key"],
                            command_id,
                        ),
                    )
                else:
                    self._execute(
                        "INSERT INTO commands (branch_key, experiment_id, command_id,"
                        " request_digest, status, record_json, created_at, updated_at)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (
                            branch_row["branch_key"],
                            branch_row["experiment_id"],
                            command_id,
                            request_digest,
                            status,
                            _dumps(record),
                            now,
                            now,
                        ),
                    )
                self._execute("COMMIT")
            except StoreError:
                self._execute("ROLLBACK")
                raise
            except sqlite3.Error as exc:
                self._execute("ROLLBACK")
                raise StoreError(
                    "storage_failure", "保存命令记录失败", details={"error": str(exc)}
                ) from exc
            return cast(dict[str, Any], json.loads(_dumps(record)))

    def list_commands(self, experiment_id: str, branch_id: str) -> list[dict[str, Any]]:
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            rows = self._execute(
                "SELECT record_json FROM commands WHERE branch_key=? ORDER BY rowid",
                (branch_row["branch_key"],),
            ).fetchall()
            return [json.loads(row["record_json"]) for row in rows]

    # -- derived reports --------------------------------------------------
    def put_report(
        self,
        experiment_id: str,
        branch_id: str,
        report_id: str,
        payload: Mapping[str, Any],
        *,
        kind: str = "recompute",
    ) -> dict[str, Any]:
        """Store an immutable derived report.

        Repeating the same id, kind and payload returns the first stored row;
        reusing an id for a different payload or kind is rejected as
        ``report_conflict`` and never overwrites the first report.  Payloads
        are serialized before the transaction starts so an unserializable
        value leaves no partial row behind.
        """
        if not isinstance(report_id, str) or not report_id:
            raise StoreError("invalid_argument", "report_id 必须是非空字符串")
        if not isinstance(kind, str) or not kind:
            raise StoreError("invalid_argument", "报告 kind 必须是非空字符串")
        if not isinstance(payload, Mapping):
            raise StoreError("invalid_argument", "报告 payload 必须是对象")
        try:
            payload_json = _dumps(dict(payload))
        except (TypeError, ValueError) as exc:
            raise StoreError(
                "invalid_report_payload",
                f"派生报告无法序列化为 JSON：{exc}",
                details={"error": str(exc)},
            ) from exc
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            key = branch_row["branch_key"]
            now = time.time()
            self._execute("BEGIN IMMEDIATE")
            try:
                existing = self._execute(
                    "SELECT * FROM reports WHERE experiment_id=? AND branch_key=?"
                    " AND report_id=?",
                    (branch_row["experiment_id"], key, report_id),
                ).fetchone()
                if existing is not None:
                    if existing["kind"] != kind or existing["payload_json"] != payload_json:
                        self._execute("ROLLBACK")
                        raise StoreError(
                            "report_conflict",
                            f"报告 {report_id!r} 已存在且内容或类型不同",
                            details={
                                "report_id": report_id,
                                "stored_kind": existing["kind"],
                                "requested_kind": kind,
                            },
                        )
                    self._execute("COMMIT")
                    row = existing
                else:
                    self._execute(
                        "INSERT INTO reports (experiment_id, branch_key,"
                        " report_id, kind, payload_json, created_at) VALUES (?,?,?,?,?,?)",
                        (
                            branch_row["experiment_id"],
                            key,
                            report_id,
                            kind,
                            payload_json,
                            now,
                        ),
                    )
                    self._execute("COMMIT")
                    row = self._execute(
                        "SELECT * FROM reports WHERE experiment_id=? AND branch_key=?"
                        " AND report_id=?",
                        (branch_row["experiment_id"], key, report_id),
                    ).fetchone()
                    assert row is not None
            except StoreError:
                raise
            except sqlite3.Error as exc:
                self._execute("ROLLBACK")
                raise StoreError(
                    "storage_failure", "保存派生报告失败", details={"error": str(exc)}
                ) from exc
            return {
                "experiment_id": row["experiment_id"],
                "branch_id": row["branch_key"],
                "report_id": row["report_id"],
                "kind": row["kind"],
                "created_at": row["created_at"],
                "payload": json.loads(row["payload_json"]),
            }

    def get_report(
        self, experiment_id: str, branch_id: str, report_id: str
    ) -> dict[str, Any] | None:
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            row = self._execute(
                "SELECT * FROM reports WHERE experiment_id=? AND branch_key=? AND report_id=?",
                (branch_row["experiment_id"], branch_row["branch_key"], report_id),
            ).fetchone()
            if row is None:
                return None
            payload = json.loads(row["payload_json"])
            compatibility = assess_report_compatibility(payload)
            return {
                "experiment_id": row["experiment_id"],
                "branch_id": row["branch_key"],
                "report_id": row["report_id"],
                "kind": row["kind"],
                "created_at": row["created_at"],
                "payload": payload,
                "compatibility": compatibility,
                "needs_recompute": compatibility["needs_recompute"],
                "recompute_reasons": compatibility["reasons"],
            }

    def list_reports(
        self,
        experiment_id: str,
        branch_id: str,
        *,
        include_payload: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            rows = self._execute(
                "SELECT * FROM reports WHERE experiment_id=? AND branch_key=?"
                " ORDER BY created_at, rowid",
                (branch_row["experiment_id"], branch_row["branch_key"]),
            ).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                payload = json.loads(row["payload_json"])
                compatibility = assess_report_compatibility(payload)
                item: dict[str, Any] = {
                    "report_id": row["report_id"],
                    "kind": row["kind"],
                    "created_at": row["created_at"],
                    "source": payload.get("source") if isinstance(payload, Mapping) else None,
                    "summary": payload.get("summary") if isinstance(payload, Mapping) else None,
                    "version": payload.get("version") if isinstance(payload, Mapping) else None,
                    "execution": (
                        payload.get("execution") if isinstance(payload, Mapping) else None
                    ),
                    "compatibility": compatibility,
                    "needs_recompute": compatibility["needs_recompute"],
                    "recompute_reasons": compatibility["reasons"],
                }
                if include_payload:
                    item["payload"] = payload
                items.append(item)
            return items

    # -- results query ----------------------------------------------------
    def _lineage(self, commit_row: sqlite3.Row) -> list[sqlite3.Row]:
        chain: list[sqlite3.Row] = []
        current: sqlite3.Row | None = commit_row
        seen: set[str] = set()
        while current is not None and current["commit_id"] not in seen:
            seen.add(current["commit_id"])
            chain.append(current)
            parent = current["parent_commit_id"]
            if parent is None:
                break
            current = self._execute("SELECT * FROM commits WHERE commit_id=?", (parent,)).fetchone()
        chain.reverse()
        return chain

    @staticmethod
    def _encode_cursor(payload: Mapping[str, Any]) -> str:
        raw = _dumps(payload).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @staticmethod
    def _decode_cursor(text: str) -> dict[str, Any]:
        try:
            raw = base64.urlsafe_b64decode(text.encode("ascii"))
            value = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise StoreError("invalid_cursor", "分页游标无法解析") from exc
        if not isinstance(value, dict):
            raise StoreError("invalid_cursor", "分页游标格式无效")
        return value

    def query_results(
        self,
        experiment_id: str,
        branch_id: str,
        *,
        commit_id: str | None = None,
        setting: str | None = None,
        channel: str | None = None,
        start_slot: int | None = None,
        end_slot: int | None = None,
        limit: int = 100,
        cursor: str | None = None,
        kind: str | None = None,
        device: str | None = None,
        time_start_s: float | None = None,
        time_end_s: float | None = None,
        info_start_s: float | None = None,
        info_end_s: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise StoreError("invalid_limit", "limit 必须在 1 到 1000 之间")
        for name, value in (("start_slot", start_slot), ("end_slot", end_slot)):
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 0
            ):
                raise StoreError("invalid_range", f"{name} 必须是非负整数")
        if start_slot is not None and end_slot is not None and end_slot < start_slot:
            raise StoreError("invalid_range", "end_slot 不能小于 start_slot")
        for name, bound in (
            ("time_start_s", time_start_s),
            ("time_end_s", time_end_s),
            ("info_start_s", info_start_s),
            ("info_end_s", info_end_s),
        ):
            if bound is not None:
                if isinstance(bound, bool) or not isinstance(bound, (int, float)):
                    raise StoreError("invalid_range", f"{name} 必须是实数")
                if not math.isfinite(float(bound)):
                    raise StoreError("invalid_range", f"{name} 必须是有限实数")
        if (
            time_start_s is not None
            and time_end_s is not None
            and float(time_end_s) < float(time_start_s)
        ):
            raise StoreError("invalid_range", "time_end_s 不能小于 time_start_s")
        if (
            info_start_s is not None
            and info_end_s is not None
            and float(info_end_s) < float(info_start_s)
        ):
            raise StoreError("invalid_range", "info_end_s 不能小于 info_start_s")
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            if branch_row["head_commit_id"] is None:
                raise StoreError(
                    "no_commit",
                    "分支还没有任何提交",
                    details={"branch_id": branch_row["branch_key"]},
                )
            bound_row = self._resolve_commit_ref(branch_row, commit_id)
            if bound_row["experiment_id"] != experiment_id:
                raise StoreError("unknown_commit", "提交不属于当前实验")
            # The bound commit must be on this branch's lineage (or shared
            # ancestor); walk from head back to verify.
            head_chain = self._lineage(self._resolve_commit_ref(branch_row, "HEAD"))
            allowed_ids = {row["commit_id"] for row in head_chain}
            if bound_row["commit_id"] not in allowed_ids:
                raise StoreError(
                    "commit_not_on_branch",
                    "提交不在该分支历史中",
                    details={"commit_id": bound_row["commit_id"]},
                )
            lineage = self._lineage(bound_row)
            filters = {
                "experiment_id": experiment_id,
                "branch_id": branch_row["branch_key"],
                "bound_commit_id": bound_row["commit_id"],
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
            }
            after_order = -1
            after_row = -1
            if cursor is not None:
                cur = self._decode_cursor(cursor)
                for key, value in filters.items():
                    if cur.get(key) != value:
                        raise StoreError(
                            "stale_cursor",
                            "分页游标与当前查询范围不匹配",
                            details={"field": key},
                        )
                after_order = int(cur.get("after_order", -1))
                after_row = int(cur.get("after_row", -1))
            commit_ids = [row["commit_id"] for row in lineage]
            if not commit_ids:
                return {
                    "rows": [],
                    "next_cursor": None,
                    "bound_commit_id": bound_row["commit_id"],
                    "count": 0,
                }
            placeholders = ",".join("?" for _ in commit_ids)
            sql = "SELECT * FROM results WHERE commit_id IN (" + placeholders + ")"
            params: list[Any] = list(commit_ids)
            if setting is not None:
                sql += " AND setting=?"
                params.append(setting)
            if channel is not None:
                sql += " AND channel=?"
                params.append(channel)
            if kind is not None:
                sql += " AND kind=?"
                params.append(kind)
            if start_slot is not None:
                # Push slot-overlap filtering into SQL for both record/window
                # rows (slot column) and moment rows (start_slot/end_slot).
                sql += (
                    " AND ((kind IN ('record','window') AND slot IS NOT NULL AND slot >= ?)"
                    " OR (kind IN ('record','window') AND slot IS NULL AND ? < 1)"
                    " OR (kind NOT IN ('record','window')"
                    " AND COALESCE(end_slot, COALESCE(start_slot,0)) > ?))"
                )
                params.extend([start_slot, start_slot, start_slot])
            if end_slot is not None:
                sql += (
                    " AND ((kind IN ('record','window') AND slot IS NOT NULL AND slot < ?)"
                    " OR (kind IN ('record','window') AND slot IS NULL AND 0 < ?)"
                    " OR (kind NOT IN ('record','window') AND COALESCE(start_slot,0) < ?))"
                )
                params.extend([end_slot, end_slot, end_slot])
            sql += " AND (order_index > ? OR (order_index = ? AND row_index > ?))"
            params.extend([after_order, after_order, after_row])
            sql += " ORDER BY order_index, row_index"
            raw_rows = self._execute(sql, tuple(params)).fetchall()
            filtered: list[dict[str, Any]] = []
            for row in raw_rows:
                if row["kind"] in ("record", "window"):
                    eff_start = int(row["slot"]) if row["slot"] is not None else 0
                    eff_end = eff_start + 1
                else:
                    eff_start = int(row["start_slot"]) if row["start_slot"] is not None else 0
                    eff_end = int(row["end_slot"]) if row["end_slot"] is not None else eff_start
                if start_slot is not None and eff_end <= start_slot:
                    continue
                if end_slot is not None and eff_start >= end_slot:
                    continue
                if device is not None:
                    row_channel = str(row["channel"] or "")
                    if not (
                        row_channel == device
                        or row_channel.startswith(f"{device}.")
                        or row_channel.startswith(f"{device}@")
                    ):
                        continue
                payload = json.loads(row["payload_json"])
                if isinstance(payload, Mapping):
                    if time_start_s is not None or time_end_s is not None:
                        stamp = payload.get("delivered_s")
                        if stamp is None:
                            stamp = payload.get("available_s")
                        if stamp is None:
                            stamp = payload.get("measured_s")
                        if stamp is None:
                            continue
                        try:
                            stamp_value = float(stamp)
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(stamp_value):
                            continue
                        if time_start_s is not None and stamp_value < float(time_start_s):
                            continue
                        if time_end_s is not None and stamp_value > float(time_end_s):
                            continue
                    if info_start_s is not None or info_end_s is not None:
                        window = payload.get("window")
                        start_value: float | None = None
                        end_value: float | None = None
                        try:
                            if isinstance(window, (list, tuple)) and len(window) == 2:
                                start_value = float(window[0])
                                end_value = float(window[1])
                            elif (
                                payload.get("start_s") is not None
                                and payload.get("stop_s") is not None
                            ):
                                start_value = float(payload["start_s"])
                                end_value = float(payload["stop_s"])
                            elif (
                                payload.get("start_slot") is not None
                                and payload.get("end_slot") is not None
                            ):
                                start_value = float(payload["start_slot"])
                                end_value = float(payload["end_slot"])
                        except (TypeError, ValueError):
                            continue
                        if (
                            start_value is None
                            or end_value is None
                            or not math.isfinite(start_value)
                            or not math.isfinite(end_value)
                        ):
                            continue
                        if info_start_s is not None and end_value < float(info_start_s):
                            continue
                        if info_end_s is not None and start_value > float(info_end_s):
                            continue
                filtered.append(
                    {
                        "commit_id": row["commit_id"],
                        "row_index": row["row_index"],
                        "order_index": row["order_index"],
                        "setting": row["setting"],
                        "kind": row["kind"],
                        "channel": row["channel"],
                        "slot": row["slot"],
                        "start_slot": row["start_slot"],
                        "end_slot": row["end_slot"],
                        "payload": payload,
                    }
                )
            page = filtered[:limit]
            has_more = len(filtered) > limit
            next_cursor = None
            if has_more:
                last = page[-1]
                next_cursor = self._encode_cursor(
                    {
                        **filters,
                        "after_order": last["order_index"],
                        "after_row": last["row_index"],
                    }
                )
            return {
                "rows": page,
                "next_cursor": next_cursor,
                "bound_commit_id": bound_row["commit_id"],
                "count": len(page),
                "has_more": has_more,
            }

    def resolve_lineage(
        self,
        experiment_id: str,
        branch_id: str,
        *,
        commit_id: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a commit bound once and return its ancestry snapshot.

        The returned commit must lie on the branch head's lineage; the head is
        read inside the same lock so a single call yields a consistent bound.
        """
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            if branch_row["head_commit_id"] is None:
                raise StoreError(
                    "no_commit",
                    "分支还没有任何提交",
                    details={"branch_id": branch_row["branch_key"]},
                )
            bound_row = self._resolve_commit_ref(branch_row, commit_id)
            if bound_row["experiment_id"] != experiment_id:
                raise StoreError("unknown_commit", "提交不属于当前实验")
            head_row = self._resolve_commit_ref(branch_row, "HEAD")
            head_ids = {row["commit_id"] for row in self._lineage(head_row)}
            if bound_row["commit_id"] not in head_ids:
                raise StoreError(
                    "commit_not_on_branch",
                    "提交不在该分支历史中",
                    details={"commit_id": bound_row["commit_id"]},
                )
            lineage = self._lineage(bound_row)
            return {
                "experiment_id": experiment_id,
                "branch_id": branch_row["branch_key"],
                "branch": branch_row["branch_name"],
                "commit_id": bound_row["commit_id"],
                "version": int(bound_row["version"]),
                "commit_order_index": int(bound_row["order_index"]),
                "lineage": [
                    {
                        "commit_id": row["commit_id"],
                        "version": int(row["version"]),
                        "parent_commit_id": row["parent_commit_id"],
                        "order_index": int(row["order_index"]),
                        "command_id": row["command_id"],
                        "created_at": float(row["created_at"]),
                        "session_summary": json.loads(row["session_summary_json"]),
                    }
                    for row in lineage
                ],
                "session_summary": json.loads(bound_row["session_summary_json"]),
            }

    def query_waveforms_bounded(
        self,
        experiment_id: str,
        branch_id: str,
        *,
        commit_id: str | None = None,
        device: str | None = None,
        slot_start: int | None = None,
        slot_stop: int | None = None,
        setting: str | None = None,
        limit: int = 200,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Keyset-paginated waveform read over a bounded commit lineage.

        Rows are filtered in SQL by slot/detector/setting and bounded by
        ``limit``; no full-table materialization happens.  Each block keeps its
        full source (commit, setting, detector, slot, block id) so repeated
        block names across settings or commits stay distinguishable.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise StoreError("invalid_limit", "limit 必须在 1 到 1000 之间")
        for name, value in (("slot_start", slot_start), ("slot_stop", slot_stop)):
            if value is not None and (
                not isinstance(value, int) or isinstance(value, bool) or value < 0
            ):
                raise StoreError("invalid_range", f"{name} 必须是非负整数")
        if slot_start is not None and slot_stop is not None and slot_stop < slot_start:
            raise StoreError("invalid_range", "slot_stop 不能小于 slot_start")
        filters: dict[str, Any] = {
            "experiment_id": experiment_id,
            "bound_commit_id": None,
            "device": device,
            "slot_start": slot_start,
            "slot_stop": slot_stop,
            "setting": setting,
        }
        after: tuple[int, str, str, int] | None = None
        with self._lock:
            self._require_open()
            snapshot = self.resolve_lineage(experiment_id, branch_id, commit_id=commit_id)
            filters["bound_commit_id"] = snapshot["commit_id"]
            lineage_ids = [item["commit_id"] for item in snapshot["lineage"]]
            if cursor is not None:
                cur = self._decode_cursor(cursor)
                for key, value in filters.items():
                    if cur.get(key) != value:
                        raise StoreError(
                            "stale_cursor",
                            "分页游标与当前查询范围不匹配",
                            details={"field": key},
                        )
                raw_after = cur.get("after")
                if not isinstance(raw_after, list) or len(raw_after) != 4:
                    raise StoreError("invalid_cursor", "分页游标格式无效")
                after = (
                    int(raw_after[0]),
                    str(raw_after[1]),
                    str(raw_after[2]),
                    int(raw_after[3]),
                )
            if not lineage_ids:
                return {
                    "blocks": [],
                    "bound_commit_id": snapshot["commit_id"],
                    "count": 0,
                    "has_more": False,
                    "next_cursor": None,
                }
            order_map = {
                item["commit_id"]: index for index, item in enumerate(snapshot["lineage"])
            }
            placeholders = ",".join("?" for _ in lineage_ids)
            sql = (
                "SELECT w.*, c.order_index AS commit_order_index FROM waveform_blocks w "
                "JOIN commits c ON c.commit_id = w.commit_id "
                f"WHERE w.commit_id IN ({placeholders})"
            )
            params: list[Any] = list(lineage_ids)
            if device is not None:
                sql += " AND w.detector=?"
                params.append(device)
            if setting is not None:
                sql += " AND w.setting=?"
                params.append(setting)
            if slot_start is not None:
                sql += " AND w.slot>=?"
                params.append(int(slot_start))
            if slot_stop is not None:
                sql += " AND w.slot<?"
                params.append(int(slot_stop))
            if after is not None:
                sql += (
                    " AND (w.slot > ? OR (w.slot = ? AND (w.detector > ? OR"
                    " (w.detector = ? AND (w.block_id > ? OR"
                    " (w.block_id = ? AND c.order_index > ?))))))"
                )
                params.extend(
                    [after[0], after[0], after[1], after[1], after[2], after[2], after[3]]
                )
            sql += " ORDER BY w.slot, w.detector, w.block_id, c.order_index LIMIT ?"
            params.append(limit + 1)
            rows = self._execute(sql, tuple(params)).fetchall()
            has_more = len(rows) > limit
            kept = rows[:limit]
            blocks: list[dict[str, Any]] = []
            last: sqlite3.Row | None = None
            for row in kept:
                last = row
                payload = json.loads(row["payload_json"])
                commit_id_value = str(row["commit_id"])
                blocks.append(
                    {
                        "commit_id": commit_id_value,
                        "block_id": str(row["block_id"]),
                        "setting": row["setting"],
                        "detector": row["detector"],
                        "slot": int(row["slot"]),
                        "payload": payload,
                        "source": {
                            "commit_id": commit_id_value,
                            "commit_index": order_map.get(commit_id_value, -1),
                            "commit_version": next(
                                (
                                    item["version"]
                                    for item in snapshot["lineage"]
                                    if item["commit_id"] == commit_id_value
                                ),
                                None,
                            ),
                            "setting": row["setting"],
                            "detector": row["detector"],
                            "slot": int(row["slot"]),
                            "block_id": str(row["block_id"]),
                        },
                    }
                )
            next_cursor = None
            if has_more and last is not None:
                next_cursor = self._encode_cursor(
                    {
                        **filters,
                        "after": [
                            int(last["slot"]),
                            str(last["detector"]),
                            str(last["block_id"]),
                            int(last["commit_order_index"]),
                        ],
                    }
                )
            return {
                "blocks": blocks,
                "bound_commit_id": snapshot["commit_id"],
                "count": len(blocks),
                "has_more": has_more,
                "next_cursor": next_cursor,
            }

    def query_waveforms(
        self,
        experiment_id: str,
        branch_id: str,
        *,
        commit_id: str | None = None,
        device: str | None = None,
        slot_start: int | None = None,
        slot_stop: int | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Return committed waveform blocks on the lineage up to a commit bound."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise StoreError("invalid_limit", "limit 必须在 1 到 1000 之间")
        with self._lock:
            self._require_open()
            branch_row = self._resolve_branch_conn(branch_id, experiment_id)
            bound_row = self._resolve_commit_ref(branch_row, commit_id)
            if bound_row["experiment_id"] != experiment_id:
                raise StoreError("unknown_commit", "提交不属于当前实验")
            lineage = self._lineage(bound_row)
            commit_ids = [row["commit_id"] for row in lineage]
            if not commit_ids:
                return {
                    "blocks": [],
                    "bound_commit_id": bound_row["commit_id"],
                    "count": 0,
                    "truncated": False,
                }
            placeholders = ",".join("?" for _ in commit_ids)
            sql = (
                "SELECT * FROM waveform_blocks WHERE commit_id IN ("
                + placeholders
                + ")"
            )
            params: list[Any] = list(commit_ids)
            if device is not None:
                sql += " AND detector=?"
                params.append(device)
            if slot_start is not None:
                sql += " AND slot>=?"
                params.append(int(slot_start))
            if slot_stop is not None:
                sql += " AND slot<?"
                params.append(int(slot_stop))
            sql += " ORDER BY slot, detector, block_id"
            rows = self._execute(sql, tuple(params)).fetchall()
            blocks: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for row in rows:
                block_id = str(row["block_id"])
                if block_id in seen_ids:
                    continue
                seen_ids.add(block_id)
                payload = json.loads(row["payload_json"])
                blocks.append(
                    {
                        "commit_id": row["commit_id"],
                        "block_id": block_id,
                        "setting": row["setting"],
                        "detector": row["detector"],
                        "slot": int(row["slot"]),
                        "payload": payload,
                    }
                )
            truncated = len(blocks) > limit
            return {
                "blocks": blocks[:limit],
                "bound_commit_id": bound_row["commit_id"],
                "count": min(len(blocks), limit),
                "total": len(blocks),
                "truncated": truncated,
            }

    # -- diagnostics ------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        with self._lock:
            self._require_open()

            def count(table: str) -> int:
                row = self._execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
                return int(row["c"])

            row = self._execute("SELECT COALESCE(SUM(nbytes), 0) AS b FROM state_data").fetchone()
            return {
                "path": str(self.path),
                "experiments": count("experiments"),
                "branches": count("branches"),
                "commits": count("commits"),
                "state_arrays": count("state_data"),
                "state_bytes": int(row["b"]),
                "results": count("results"),
                "commands": count("commands"),
                "machines": count("machines"),
                "waveform_blocks": count("waveform_blocks"),
            }
