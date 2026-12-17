"""B5 command processing: dedupe, stale cursors, lost replies, pause and restart."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from cvsim.lab.compute_gate import ComputeGate
from cvsim.lab.experiment_commands import (
    CommandError,
    CommandReceipt,
    CommandService,
    request_digest,
)
from cvsim.lab.experiment_session import open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.network_jobs import JobBusyError, NetworkJobManager
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.network_io import parse_design

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"


def _prepared(acquisition: int = 4):
    raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = acquisition
    design = parse_design(raw)
    return design, prepare_run(design, None)


def _setup(tmp_path: Path, acquisition: int = 4, **service_kwargs):
    design, prepared = _prepared(acquisition)
    store = ExperimentStore(tmp_path / "experiments.db")
    store.create_experiment("exp", prepared, metadata={"start": {"setting": "default"}})
    gate = service_kwargs.pop("gate", ComputeGate())
    service = CommandService(store, gate=gate, **service_kwargs)
    return store, service, prepared, gate


def _initial_cursor(prepared) -> dict:
    session = open_session(prepared, None, {"setting": "default"})
    return {
        "setting": session.setting_name,
        "setting_index": 0,
        "phase": session.phase,
        "slot": 0,
        "event_index": 0,
        "slot_open": False,
        "completed_slots": 0,
    }


def _step_command(
    command_id, prepared, *, commit=None, version=0, cursor=None, op="step_slot", **extra
):
    command = {
        "command_id": command_id,
        "op": op,
        "expected_commit_id": commit,
        "expected_version": version,
        "expected_cursor": cursor if cursor is not None else _initial_cursor(prepared),
    }
    command.update(extra)
    return command


def test_same_id_concurrent_retry_once(tmp_path: Path) -> None:
    store, service, prepared, gate = _setup(tmp_path)
    command = _step_command("cmd-1", prepared)
    barrier = threading.Barrier(2)
    receipts: list[CommandReceipt] = []
    errors: list[Exception] = []

    def worker():
        try:
            barrier.wait(timeout=5)
            receipts.append(service.submit_command("exp", "main", command))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not errors
    assert len(receipts) == 2
    assert receipts[0].commit_id == receipts[1].commit_id
    assert receipts[0].version == receipts[1].version == 1
    assert sorted(r.duplicate for r in receipts) == [False, True]
    # Exactly one physical advance and one command record/result set.
    assert store.stats()["commits"] == 1
    session = store.load_committed("exp/main")
    assert session.completed_slots == 1
    results = store.query_results("exp", "main", limit=100)
    assert len(results["rows"]) == receipts[0].detail["records"]


def test_two_steps_advance_twice(tmp_path: Path) -> None:
    store, service, prepared, _ = _setup(tmp_path)
    first = service.submit_command("exp", "main", _step_command("step-1", prepared))
    assert first.status == "committed" and first.version == 1
    assert first.cursor["completed_slots"] == 1
    second_cmd = {
        "command_id": "step-2",
        "op": "step_slot",
        "expected_commit_id": first.commit_id,
        "expected_version": first.version,
        "expected_cursor": first.cursor,
    }
    second = service.submit_command("exp", "main", second_cmd)
    assert second.status == "committed" and second.version == 2
    assert second.parent_commit_id == first.commit_id
    assert second.cursor["completed_slots"] == 2
    # Retrying the first command returns its saved receipt even though head moved.
    retry = service.submit_command("exp", "main", _step_command("step-1", prepared))
    assert retry.duplicate is True
    assert retry.commit_id == first.commit_id
    assert retry.version == 1
    assert store.get_branch("exp/main")["version"] == 2
    session = store.load_committed("exp/main")
    assert session.completed_slots == 2
    # Second command actually advanced once (no duplicate physical records).
    assert store.stats()["commits"] == 2
    rows = store.query_results("exp", "main", limit=100)["rows"]
    record_slots = sorted({row["slot"] for row in rows if row["kind"] == "record"})
    assert record_slots == [0, 1]


def test_stale_or_changed_payload_conflicts(tmp_path: Path) -> None:
    store, service, prepared, _ = _setup(tmp_path)
    first = service.submit_command("exp", "main", _step_command("cmd-a", prepared))
    # Same ID, different payload.
    with pytest.raises(CommandError) as exc:
        service.submit_command("exp", "main", _step_command("cmd-a", prepared, op="step_event"))
    assert exc.value.code == "command_conflict"
    # New ID but stale expected cursor/head.
    stale = _step_command("cmd-b", prepared)
    with pytest.raises(CommandError) as exc2:
        service.submit_command("exp", "main", stale)
    assert exc2.value.code == "head_conflict"
    current = {
        "commit_id": first.commit_id,
        "version": first.version,
        "cursor": first.cursor,
    }
    # Correct head but stale cursor (initial cursor).
    stale_cursor = _step_command("cmd-c", prepared, commit=first.commit_id, version=first.version)
    with pytest.raises(CommandError) as exc3:
        service.submit_command("exp", "main", stale_cursor)
    assert exc3.value.code == "cursor_conflict"
    assert exc3.value.details["current"]["cursor"] == first.cursor
    # Same branch version but wrong commit id.
    wrong_head = {
        "command_id": "cmd-d",
        "op": "step_event",
        "expected_commit_id": "0" * 32,
        "expected_version": first.version,
        "expected_cursor": first.cursor,
    }
    with pytest.raises(CommandError) as exc4:
        service.submit_command("exp", "main", wrong_head)
    assert exc4.value.code == "head_conflict"
    # Request digest excludes transport timestamps.
    cmd1 = {"command_id": "x", "op": "step_slot", "submitted_at": 1}
    cmd2 = {"command_id": "x", "op": "step_slot", "submitted_at": 999, "retry_at": 5}
    assert request_digest("exp", "exp/main", cmd1) == request_digest("exp", "exp/main", cmd2)
    assert request_digest("exp", "exp/main", cmd1) != request_digest(
        "exp", "exp/main", {**cmd1, "op": "step_event"}
    )
    # Missing command id or expected head rejected.
    with pytest.raises(CommandError) as exc5:
        service.submit_command("exp", "main", {"op": "step_slot"})
    assert exc5.value.code == "invalid_command"
    with pytest.raises(CommandError) as exc6:
        service.submit_command(
            "exp",
            "main",
            {"command_id": "cmd-e", "op": "step_slot", "expected_cursor": first.cursor},
        )
    assert exc6.value.code == "invalid_command"


def test_retry_after_lost_reply(tmp_path: Path) -> None:
    store, service, prepared, _ = _setup(tmp_path)
    original_execute = store._execute

    def lost_reply(stage, info):
        if stage == "after_commit":
            raise RuntimeError("reply lost")

    store._fault_hook = lost_reply
    command = _step_command("lost-1", prepared)
    with pytest.raises(CommandError) as exc:
        service.submit_command("exp", "main", command)
    store._fault_hook = lambda stage, info: None
    assert exc.value.code == "fault_injected"
    # Commit happened once and the command record survived in the same txn.
    assert store.get_branch("exp/main")["version"] == 1
    assert store.stats()["commits"] == 1
    assert store.get_command("exp", "main", "lost-1") is not None
    # Retry with the same ID returns the saved receipt without measuring again.
    receipt = service.submit_command("exp", "main", _step_command("lost-1", prepared))
    assert receipt.duplicate is True
    assert receipt.status == "committed"
    assert receipt.version == 1
    assert store.stats()["commits"] == 1
    assert store.load_committed("exp/main").completed_slots == 1


def test_pause_during_run_and_resume_releases_compute_slot(tmp_path: Path) -> None:
    reached = threading.Event()
    release = threading.Event()

    def hook(info):
        if info["session"].completed_slots == 0 and info["transition"].slot == 0:
            reached.set()
            release.wait(timeout=10)

    store, service, prepared, gate = _setup(tmp_path, acquisition=4, worker_hook=hook)
    start_cmd = {
        "command_id": "run-1",
        "op": "run",
        "expected_commit_id": None,
        "expected_version": 0,
        "expected_cursor": _initial_cursor(prepared),
    }
    accepted = service.submit_command("exp", "main", start_cmd)
    assert accepted.status == "accepted"
    assert reached.wait(timeout=10)
    # P3 transient job shares the same compute gate and must be refused.
    manager = NetworkJobManager(compute_gate=gate)
    with pytest.raises(JobBusyError):
        manager.submit(prepared.design, None)
    # Submit pause concurrently while the worker is blocked mid-slot.
    pause_receipt: list[CommandReceipt] = []
    pause_error: list[Exception] = []

    def pause_worker():
        try:
            pause_receipt.append(
                service.submit_command("exp", "main", {"command_id": "pause-1", "op": "pause"})
            )
        except Exception as exc:  # noqa: BLE001
            pause_error.append(exc)

    # Pause must not wait for the entire run: it signals the running worker.
    pause_thread = threading.Thread(target=pause_worker)
    pause_thread.start()
    time.sleep(0.05)
    assert pause_thread.is_alive()
    release.set()
    pause_thread.join(timeout=15)
    assert not pause_error
    assert len(pause_receipt) == 1
    paused = pause_receipt[0]
    assert paused.status == "paused"
    session = store.load_committed("exp/main")
    assert session.phase == "paused"
    assert session.completed_slots < 4
    assert paused.cursor["phase"] == "paused"
    assert paused.cursor == {
        "setting": session.setting_name,
        "setting_index": session.setting_index,
        "phase": session.phase,
        "slot": session.run_state.slot,
        "event_index": session.run_state.event_index,
        "slot_open": session.run_state.slot_open,
        "completed_slots": session.completed_slots,
    }
    # Pause released the shared compute slot, so a P3 transient job can start.
    assert not gate.is_busy()
    before_commits = store.stats()["commits"]
    # Repeated pause at the same state returns paused without advancing.
    repeated = service.submit_command(
        "exp",
        "main",
        {
            "command_id": "pause-2",
            "op": "pause",
            "expected_commit_id": paused.commit_id,
            "expected_version": paused.version,
            "expected_cursor": paused.cursor,
        },
    )
    assert repeated.status == "paused"
    assert repeated.detail.get("already_paused") is True
    assert store.stats()["commits"] == before_commits
    # Resume from the exact paused cursor and complete the experiment.
    resumed = service.submit_command(
        "exp",
        "main",
        {
            "command_id": "resume-1",
            "op": "resume",
            "expected_commit_id": paused.commit_id,
            "expected_version": paused.version,
            "expected_cursor": paused.cursor,
        },
    )
    assert resumed.status == "accepted"
    assert service.wait_idle("exp/main", experiment_id="exp", timeout=20)
    final_session = store.load_committed("exp/main")
    assert final_session.phase == "completed"
    assert final_session.completed_slots == 4
    assert not gate.is_busy()
    final_cmd = service.get_command("exp", "main", "resume-1")
    assert final_cmd is not None and final_cmd.status == "completed"


@pytest.mark.parametrize("op", ["step_slot", "step_event"])
def test_step_commands_resume_paused_session(tmp_path: Path, op: str) -> None:
    store, service, prepared, gate = _setup(tmp_path, acquisition=4)
    first = service.submit_command("exp", "main", _step_command("step-1", prepared))
    assert first.status == "committed"
    paused = service.submit_command(
        "exp",
        "main",
        {
            "command_id": "pause-1",
            "op": "pause",
            "expected_commit_id": first.commit_id,
            "expected_version": first.version,
            "expected_cursor": first.cursor,
        },
    )
    assert paused.status == "paused"
    assert store.load_committed("exp/main").phase == "paused"
    before_commits = store.stats()["commits"]
    stepped = service.submit_command(
        "exp",
        "main",
        {
            "command_id": f"{op}-1",
            "op": op,
            "expected_commit_id": paused.commit_id,
            "expected_version": paused.version,
            "expected_cursor": paused.cursor,
        },
    )
    assert stepped.status == "committed"
    assert stepped.version == paused.version + 1
    assert stepped.parent_commit_id == paused.commit_id
    assert store.stats()["commits"] == before_commits + 1
    assert not gate.is_busy()
    session = store.load_committed("exp/main")
    assert session.phase != "paused"
    if op == "step_slot":
        expected_slots = paused.cursor["completed_slots"] + 1
        assert session.completed_slots == expected_slots
        assert stepped.cursor["completed_slots"] == expected_slots
    else:
        assert session.completed_slots == paused.cursor["completed_slots"]
        assert stepped.cursor["completed_slots"] == paused.cursor["completed_slots"]
        assert stepped.cursor["slot"] == paused.cursor["slot"] + 1
        assert stepped.cursor["event_index"] == 1
        assert stepped.cursor["slot_open"] is True


def test_restart_marks_pending_commands_for_verification(tmp_path: Path) -> None:
    store, service, prepared, gate = _setup(tmp_path)
    first = service.submit_command("exp", "main", _step_command("step-1", prepared))
    # Simulate an accepted background command that was interrupted by a crash:
    # command record says running, and a later commit actually landed.
    stale_record = {
        "command_id": "run-crash",
        "request_digest": "digest-crash",
        "op": "run",
        "status": "running",
        "experiment_id": "exp",
        "branch_id": "exp/main",
        "commit_id": None,
        "version": 0,
        "cursor": _initial_cursor(prepared),
        "receipt": {
            "command_id": "run-crash",
            "status": "running",
            "experiment_id": "exp",
            "branch_id": "exp/main",
            "commit_id": None,
            "version": 0,
            "cursor": _initial_cursor(prepared),
            "request_digest": "digest-crash",
        },
    }
    store.put_command(
        "exp",
        "main",
        "run-crash",
        stale_record,
        request_digest="digest-crash",
        status="running",
    )
    store.close()
    # New process/store/service recovers by verifying the latest committed head.
    store2 = ExperimentStore(tmp_path / "experiments.db")
    gate2 = ComputeGate()
    service2 = CommandService(store2, gate=gate2)
    record = store2.get_command("exp", "main", "run-crash")
    assert record["status"] == "needs_verification"
    verified = service2.get_command("exp", "main", "run-crash")
    assert verified is not None and verified.status == "needs_verification"
    assert verified.detail["verified"] is True
    assert verified.commit_id == first.commit_id
    assert verified.version == 1
    assert verified.cursor["completed_slots"] == 1
    assert verified.detail["previous_status"] == "running"
    # It did not blindly advance: branch head and results stay unchanged.
    assert store2.stats()["commits"] == 1
    assert store2.get_branch("exp/main")["version"] == 1
    # The client can explicitly continue from the verified committed cursor.
    cont = service2.submit_command(
        "exp",
        "main",
        {
            "command_id": "continue-1",
            "op": "continue",
            "expected_commit_id": verified.commit_id,
            "expected_version": verified.version,
            "expected_cursor": verified.cursor,
        },
    )
    assert cont.status == "accepted"
    assert service2.wait_idle("exp/main", experiment_id="exp", timeout=20)
    final = store2.load_committed("exp/main")
    assert final.phase == "completed"
    assert final.completed_slots == 4
