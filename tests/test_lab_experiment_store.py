"""B4 SQLite experiment store: transactions, faults, corruption and results."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from cvsim.lab.experiment_session import (
    advance,
    finish_session,
    open_session,
)
from cvsim.lab.experiment_store import (
    CommitReceipt,
    ExperimentStore,
    StoreError,
)
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.machine import realize_machine
from cvsim.tdm.network_io import parse_design

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"
ROOT = Path(__file__).resolve().parent.parent


def _prepared():
    raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = 3
    design = parse_design(raw)
    return design, prepare_run(design, None)


def _step(prepared, **start):
    session = open_session(prepared, None, start)
    return advance(session, unit="slot")


def _store(tmp_path: Path) -> ExperimentStore:
    return ExperimentStore(tmp_path / "experiments.db")


def _new_experiment(store: ExperimentStore, experiment_id: str = "exp1", prepared=None):
    if prepared is None:
        _, prepared = _prepared()
    store.create_experiment(experiment_id, prepared, metadata={"test": True})
    return {
        "experiment_id": experiment_id,
        "branch": "main",
        "commit_id": None,
        "version": 0,
    }


def test_commit_load_and_restart_store(tmp_path: Path) -> None:
    design, prepared = _prepared()
    machine = realize_machine(
        design,
        {"parameters": {"hd.phi": {"offset": 0.2}}},
        master_seed=1,
        machine_index=0,
    )
    store = _store(tmp_path)
    store.create_experiment("exp1", prepared, machine=machine)
    assert store.get_machine(machine.machine_id, machine.version)["identity"] == machine.identity
    branch = store.get_branch("main", "exp1")
    assert branch["branch_id"] == "exp1/main" and branch["commit_id"] is None
    session = open_session(prepared, machine, {})
    t1 = advance(session, unit="slot")
    head = {"experiment_id": "exp1", "branch": "main", "commit_id": None, "version": 0}
    receipt = store.commit(head, t1)
    assert isinstance(receipt, CommitReceipt)
    assert receipt.commit_id and receipt.parent_commit_id is None
    assert receipt.version == 1
    assert receipt.result_rows == len(t1.records)
    assert receipt.session_summary["completed_slots"] == 1
    # Old head expectation is now stale.
    with pytest.raises(StoreError) as exc:
        store.commit(head, advance(t1.session, unit="slot"))
    assert exc.value.code == "head_conflict"
    assert exc.value.details["current"]["commit_id"] == receipt.commit_id
    # Next commit advances correctly.
    t2 = advance(t1.session, unit="slot")
    head2 = {
        "experiment_id": "exp1",
        "branch": "main",
        "commit_id": receipt.commit_id,
        "version": 1,
    }
    receipt2 = store.commit(head2, t2)
    assert receipt2.parent_commit_id == receipt.commit_id and receipt2.version == 2
    # Reopen the file as a fresh store instance (process restart equivalent).
    store.close()
    store2 = ExperimentStore(tmp_path / "experiments.db")
    loaded1 = store2.load_committed("exp1/main", receipt.commit_id)
    loaded2 = store2.load_committed("exp1/main")
    assert loaded1.completed_slots == 1 and loaded2.completed_slots == 2
    assert loaded2.identity == t2.session.identity
    # Continue the restored session deterministically to the original end.
    reference = t2.session
    while not reference.done:
        reference = advance(reference, unit="slot").session
    reference = finish_session(reference, "completed").session
    restored = loaded2
    while not restored.done:
        restored = advance(restored, unit="slot").session
    restored = finish_session(restored, "completed").session
    assert restored.completed_slots == reference.completed_slots
    assert [dict(x) for x in restored.record_indices] == [dict(x) for x in reference.record_indices]
    # Results query reads committed rows with pagination and fixed bound.
    page1 = store2.query_results("exp1", "main", limit=1)
    assert page1["next_cursor"] is not None
    page2 = store2.query_results("exp1", "main", limit=1, cursor=page1["next_cursor"])
    assert page1["bound_commit_id"] == receipt2.commit_id
    rows = page1["rows"] + page2["rows"]
    assert len(rows) == 2
    assert len({(r["commit_id"], r["row_index"]) for r in rows}) == len(rows)
    bound_old = store2.query_results("exp1", "main", commit_id=receipt.commit_id, limit=100)
    assert bound_old["bound_commit_id"] == receipt.commit_id
    assert all(r["commit_id"] == receipt.commit_id for r in bound_old["rows"])
    # Cursor is bound to filters; a different setting/channel/range is stale.
    with pytest.raises(StoreError) as stale:
        store2.query_results("exp1", "main", limit=1, cursor=page1["next_cursor"], channel="hd.out")
    assert stale.value.code == "stale_cursor"
    # Channel/slot filters.
    filtered = store2.query_results("exp1", "main", channel="hd.out", limit=100)
    assert filtered["rows"]
    assert all(r["channel"] == "hd.out" for r in filtered["rows"])
    ranged = store2.query_results("exp1", "main", start_slot=1, end_slot=2, limit=100)
    for row in ranged["rows"]:
        if row["kind"] == "record":
            assert row["slot"] == 1
    store2.close()


def test_fault_injection_array_failure_and_results_rollback(tmp_path: Path) -> None:
    _, prepared = _prepared()
    store = _store(tmp_path)
    head = _new_experiment(store, "exp-fault", prepared)
    t1 = _step(prepared)
    receipt = store.commit(head, t1)
    old_head = {
        "experiment_id": "exp-fault",
        "branch": "main",
        "commit_id": receipt.commit_id,
        "version": 1,
    }
    t2 = advance(t1.session, unit="slot")
    # 1. Array write failure (simulated disk full).
    original_execute = store._execute

    def failing_execute(sql, params=()):
        if str(sql).lstrip().upper().startswith("INSERT INTO STATE_DATA"):
            raise sqlite3.OperationalError("database or disk is full")
        return original_execute(sql, params)

    store._execute = failing_execute
    with pytest.raises(StoreError) as exc:
        store.commit(old_head, t2)
    store._execute = original_execute
    assert exc.value.code == "storage_failure"
    assert exc.value.details["stage"] == "arrays"
    # Old head and old data still readable; no half-written commit rows.
    assert store.get_branch("exp-fault/main")["commit_id"] == receipt.commit_id
    loaded = store.load_committed("exp-fault/main")
    assert loaded.completed_slots == 1
    with pytest.raises(StoreError):
        store.load_committed("exp-fault/main", receipt.commit_id + "-missing")
    stats = store.stats()
    assert stats["commits"] == 1
    # 2. Results written, head not updated / commit failed before head update.
    store._fault_hook = lambda stage, info: (
        (_ for _ in ()).throw(RuntimeError("injected before head"))
        if stage == "after_results"
        else None
    )
    with pytest.raises(StoreError) as exc2:
        store.commit(old_head, t2)
    store._fault_hook = lambda stage, info: None
    assert exc2.value.code == "fault_injected"
    assert store.get_branch("exp-fault/main")["commit_id"] == receipt.commit_id
    assert store.stats()["commits"] == 1
    assert store.stats()["results"] == receipt.result_rows

    # 3. Successful commit whose reply is lost (fault after durable COMMIT).
    def lost_reply(stage, info):
        if stage == "after_commit":
            raise RuntimeError("reply lost after commit")

    store._fault_hook = lost_reply
    command = {"command_id": "cmd-2", "request_digest": "digest-2"}
    with pytest.raises(StoreError) as exc3:
        store.commit(old_head, t2, command)
    store._fault_hook = lambda stage, info: None
    assert exc3.value.code == "fault_injected"
    # Commit and command record persisted; retry with same command returns it.
    branch = store.get_branch("exp-fault/main")
    assert branch["commit_id"] != receipt.commit_id
    saved_cmd = store.get_command("exp-fault", "main", "cmd-2")
    assert saved_cmd["status"] == "committed"
    retry = store.commit(old_head, t2, command)
    assert retry.commit_id == saved_cmd["receipt"]["commit_id"]
    # Same ID different payload conflicts.
    with pytest.raises(StoreError) as exc4:
        store.commit(old_head, t2, {"command_id": "cmd-2", "request_digest": "changed"})
    assert exc4.value.code == "command_conflict"
    loaded2 = store.load_committed("exp-fault/main", retry.commit_id)
    assert loaded2.completed_slots == 2
    store.close()


def test_corrupted_commit_detected_and_blocks_advance(tmp_path: Path) -> None:
    _, prepared = _prepared()
    store = _store(tmp_path)
    head = _new_experiment(store, "exp-corrupt", prepared)
    t1 = _step(prepared)
    r1 = store.commit(head, t1)
    h1 = {"experiment_id": "exp-corrupt", "branch": "main", "commit_id": r1.commit_id, "version": 1}
    t2 = advance(t1.session, unit="slot")
    r2 = store.commit(h1, t2)
    h2_expected = {
        "experiment_id": "exp-corrupt",
        "branch": "main",
        "commit_id": r2.commit_id,
        "version": 2,
    }
    # Both commits are valid initially.
    assert store.verify_branch("exp-corrupt/main")["ok"] is True
    # Corrupt the newest commit's array blob.
    row = store._execute(
        "SELECT name FROM state_data WHERE commit_id=? LIMIT 1", (r2.commit_id,)
    ).fetchone()
    name = row["name"]
    store._execute("BEGIN IMMEDIATE")
    blob_row = store._execute(
        "SELECT data FROM state_data WHERE commit_id=? AND name=?", (r2.commit_id, name)
    ).fetchone()
    tampered = bytearray(bytes(blob_row["data"]))
    if tampered:
        tampered[0] ^= 0xFF
    else:
        tampered = bytearray(b"bad")
    store._execute(
        "UPDATE state_data SET data=? WHERE commit_id=? AND name=?",
        (sqlite3.Binary(bytes(tampered)), r2.commit_id, name),
    )
    store._execute("COMMIT")
    with pytest.raises(StoreError) as exc:
        store.load_committed("exp-corrupt/main")
    assert exc.value.code == "corrupted_commit"
    assert exc.value.details["last_valid_commit_id"] == r1.commit_id
    assert exc.value.details["commit_id"] == r2.commit_id
    verification = store.verify_branch("exp-corrupt/main")
    assert verification["ok"] is False
    assert verification["corrupt_commit_id"] == r2.commit_id
    assert verification["last_valid_commit_id"] == r1.commit_id
    # Old commit remains readable.
    assert store.load_committed("exp-corrupt/main", r1.commit_id).completed_slots == 1
    # Advancing from the corrupted head is refused; branch head stays put.
    with pytest.raises(StoreError) as exc2:
        store.commit(h2_expected, advance(t2.session, unit="slot"))
    assert exc2.value.code == "head_corrupted"
    assert store.get_branch("exp-corrupt/main")["commit_id"] == r2.commit_id
    store.close()


def test_force_exit_mid_commit_leaves_no_half_record(tmp_path: Path) -> None:
    _, prepared = _prepared()
    store = _store(tmp_path)
    head = _new_experiment(store, "exp-exit", prepared)
    t1 = _step(prepared)
    r1 = store.commit(head, t1)
    store.close()
    # Child process commits and dies after writing arrays/results, before commit.
    ready = tmp_path / "ready.marker"
    script = tmp_path / "crash_child.py"
    script.write_text(
        """
import json, os, sys
from pathlib import Path
from cvsim.lab.experiment_session import open_session, advance
from cvsim.lab.network_run import prepare_run
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.network_io import parse_design

tmp = Path(sys.argv[1])
db = Path(sys.argv[2])
parent = sys.argv[3]
raw = json.loads((tmp / "fixture.json").read_text(encoding="utf-8"))
prepared = prepare_run(parse_design(raw), None)
store = ExperimentStore(db)
s = open_session(prepared, None, {})
s = advance(s, unit="slot").session
t2 = advance(s, unit="slot")

def hook(stage, info):
    if stage == "after_results":
        os._exit(73)

store._fault_hook = hook
store.commit({"experiment_id": "exp-exit", "branch": "main", "commit_id": parent, "version": 1}, t2)
""",
        encoding="utf-8",
    )
    raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = 3
    (tmp_path / "fixture.json").write_text(json.dumps(raw), encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            str(tmp_path),
            str(tmp_path / "experiments.db"),
            r1.commit_id,
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        timeout=120,
    )
    assert proc.returncode == 73, proc.stderr
    store2 = ExperimentStore(tmp_path / "experiments.db")
    branch = store2.get_branch("exp-exit/main")
    assert branch["commit_id"] == r1.commit_id
    assert store2.stats()["commits"] == 1
    # No state_data or results rows for the aborted commit exist.
    orphan_sql = " WHERE commit_id NOT IN (SELECT commit_id FROM commits)"
    state_rows = store2._execute(
        "SELECT COUNT(*) AS c FROM state_data" + orphan_sql
    ).fetchone()
    result_rows = store2._execute(
        "SELECT COUNT(*) AS c FROM results" + orphan_sql
    ).fetchone()
    assert state_rows["c"] == 0 and result_rows["c"] == 0
    loaded = store2.load_committed("exp-exit/main")
    assert loaded.completed_slots == 1
    store2.close()


def test_branch_crud_machine_conflicts_and_command_helpers(tmp_path: Path) -> None:
    design, prepared = _prepared()
    m0 = realize_machine(design, {}, master_seed=1, machine_index=0)
    m0_other = realize_machine(
        design,
        {"version": 1, "parameters": {"hd.phi": {"offset": 0.1}}},
        master_seed=1,
        machine_index=0,
    )
    store = _store(tmp_path)
    store.register_machine(m0)
    # Re-registering same identity is idempotent; same version different content conflicts.
    store.register_machine(m0)
    with pytest.raises(StoreError) as exc:
        store.register_machine(m0_other)
    assert exc.value.code == "machine_version_conflict"
    head = _new_experiment(store, "exp-branch", prepared)
    with pytest.raises(StoreError) as dup:
        store.create_experiment("exp-branch", prepared)
    assert dup.value.code == "experiment_exists"
    t1 = _step(prepared)
    r1 = store.commit(head, t1)
    child = store.create_branch(
        "exp-branch",
        "alt",
        r1.commit_id,
        metadata={"policy_patch": {"gain": 1.0}},
    )
    assert child["branch_id"] == "exp-branch/alt"
    assert child["commit_id"] == r1.commit_id
    assert child["metadata"]["policy_patch"]["gain"] == 1.0
    # Child reads parent prefix; independent child commit leaves parent intact.
    loaded_child = store.load_committed("exp-branch/alt")
    assert loaded_child.completed_slots == 1
    t_child = advance(
        t1.session,
        unit="slot",
    )  # same base state
    child_head = {
        "experiment_id": "exp-branch",
        "branch": "alt",
        "commit_id": r1.commit_id,
        "version": 0,
    }
    r_child = store.commit(child_head, t_child)
    assert r_child.branch_id == "exp-branch/alt" and r_child.parent_commit_id == r1.commit_id
    assert store.get_branch("exp-branch/main")["commit_id"] == r1.commit_id
    assert store.load_committed("exp-branch/main").completed_slots == 1
    assert store.load_committed("exp-branch/alt").completed_slots == 2
    # Command helpers.
    store.put_command(
        "exp-branch",
        "main",
        "cmd-a",
        {"command_id": "cmd-a", "status": "accepted"},
        request_digest="d1",
        status="accepted",
    )
    assert store.get_command("exp-branch", "main", "cmd-a")["status"] == "accepted"
    with pytest.raises(StoreError) as ce:
        store.put_command(
            "exp-branch",
            "main",
            "cmd-a",
            {"command_id": "cmd-a", "status": "changed"},
            request_digest="d2",
            status="changed",
        )
    assert ce.value.code == "command_conflict"
    assert len(store.list_commands("exp-branch", "main")) == 1
    assert store.list_branches("exp-branch")
    assert len(store.list_experiments()) == 1
    store.close()
