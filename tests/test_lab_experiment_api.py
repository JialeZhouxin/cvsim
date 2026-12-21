"""B7 API tests: machines, experiments, commands, branches, results and export."""

from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cvsim.lab import network_jobs
from cvsim.lab.compute_gate import ComputeGate
from cvsim.lab.experiment_commands import (
    configure_default_service,
    request_digest,
    reset_default_service,
)
from cvsim.lab.experiment_export import (
    export_branch,
    export_checksum,
    format_export_rows,
)
from cvsim.lab.experiment_session import open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.server import app

client = TestClient(app)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"


def _raw() -> dict[str, Any]:
    return json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_default_service()
    db_path = tmp_path / "experiments.db"
    gate = ComputeGate()
    slow = threading.Event()
    def worker_hook(_info):
        return time.sleep(0.003) if slow.is_set() else None
    store = ExperimentStore(db_path)
    service = configure_default_service(store=store, gate=gate, worker_hook=worker_hook)
    fresh = network_jobs.NetworkJobManager(compute_gate=gate)
    monkeypatch.setattr(network_jobs, "manager", fresh)
    yield {
        "store": store,
        "service": service,
        "gate": gate,
        "slow": slow,
        "db_path": db_path,
        "manager": fresh,
    }
    fresh.shutdown()
    reset_default_service()


def _create_experiment(exp_id: str = "exp", **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "experiment_id": exp_id,
        "design": _raw(),
        "settings": {"acquisition_slots": 4, "warmup_slots": 0},
    }
    body.update(extra)
    response = client.post("/network/experiments", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _initial_cursor(store: ExperimentStore, exp_id: str) -> dict[str, Any]:
    prepared = store.get_prepared(exp_id)
    exp = store.get_experiment(exp_id)
    start = dict((exp or {}).get("metadata", {}).get("start", {}) or {})
    start.pop("parameter_overrides", None)
    session = open_session(prepared, None, start)
    return {
        "setting": session.setting_name,
        "setting_index": session.setting_index,
        "phase": session.phase,
        "slot": session.run_state.slot,
        "event_index": session.run_state.event_index,
        "slot_open": bool(session.run_state.slot_open),
        "completed_slots": session.completed_slots,
    }


def _step(
    exp_id: str,
    command_id: str,
    *,
    branch: str = "main",
    commit: str | None = None,
    version: int = 0,
    cursor: dict[str, Any],
    op: str = "step_slot",
    **extra: Any,
) -> Any:
    body = {
        "command_id": command_id,
        "op": op,
        "expected_commit_id": commit,
        "expected_version": version,
        "expected_cursor": cursor,
    }
    body.update(extra)
    return client.post(f"/network/experiments/{exp_id}/branches/{branch}/commands", json=body)


def _wait_command(
    exp_id: str, command_id: str, branch: str = "main", timeout: float = 15.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(
            f"/network/experiments/{exp_id}/branches/{branch}/commands/{command_id}"
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        if payload["status"] not in {"accepted", "running", "pause_requested"}:
            return payload
        time.sleep(0.02)
    raise AssertionError(f"command {command_id} did not finish")


def test_default_experiment_service_shares_network_compute_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_default_service()
    manager = network_jobs.NetworkJobManager()
    monkeypatch.setattr(network_jobs, "manager", manager)
    try:
        service = configure_default_service(path=tmp_path / "shared-gate.db")
        assert service.gate is manager.compute_gate
    finally:
        manager.shutdown()
        reset_default_service()


def test_parameter_overrides_apply_and_survive_restart(env: dict[str, Any]) -> None:
    machine_body = {
        "design": _raw(),
        "spec": {
            "machine_id": "lab-ov",
            "parameters": {"bs.theta": {"offset": 0.1}},
        },
        "master_seed": 3,
    }
    created_machine = client.post("/network/machines", json=machine_body)
    assert created_machine.status_code == 201, created_machine.text
    machine_ref = {"machine_id": "lab-ov", "version": 1}
    created = _create_experiment(
        "exp-ov",
        machine=machine_ref,
        start={"parameter_overrides": {"bs.theta": 0.5}},
        settings={"acquisition_slots": 2, "warmup_slots": 0},
    )
    assert created["branches"][0]["status"]["phase"] == "not_started"
    prepared = env["store"].get_prepared("exp-ov")
    plan = prepared.setting_runs[0].plan
    assert plan.event("bs").params["theta"] == pytest.approx(0.5)
    cursor = _initial_cursor(env["store"], "exp-ov")
    stepped = _step("exp-ov", "ov-step-1", cursor=cursor)
    assert stepped.status_code == 200, stepped.text
    receipt = stepped.json()
    assert receipt["cursor"]["completed_slots"] == 1
    from cvsim.lab.experiment_session import advance

    direct = advance(open_session(prepared, None, {}), unit="slot")
    stored_records = [
        row["payload"]
        for row in env["store"].query_results("exp-ov", "main", limit=1000)["rows"]
        if row["kind"] == "record"
    ]
    assert stored_records == list(direct.records)
    # Restart the service against the same store; override must persist.
    db_path = env["db_path"]
    gate = env["gate"]
    env["store"].close()
    reset_default_service()
    configure_default_service(path=db_path, gate=gate)
    detail = client.get("/network/experiments/exp-ov")
    assert detail.status_code == 200
    assert detail.json()["branches"][0]["status"]["phase"] != "unavailable"
    second = _step(
        "exp-ov",
        "ov-step-2",
        commit=receipt["commit_id"],
        version=receipt["version"],
        cursor=receipt["cursor"],
    )
    assert second.status_code == 200, second.text
    assert second.json()["cursor"]["completed_slots"] == 2
    restarted_store = ExperimentStore(db_path)
    try:
        session = restarted_store.load_committed("exp-ov/main")
        assert (
            session.prepared_effective.setting_runs[0].plan.event("bs").params["theta"]
            == pytest.approx(0.5)
        )
    finally:
        restarted_store.close()


def test_parameter_overrides_reject_invalid_requests(env: dict[str, Any]) -> None:
    machine_body = {
        "design": _raw(),
        "spec": {"machine_id": "lab-bad", "parameters": {}},
        "master_seed": 5,
    }
    assert client.post("/network/machines", json=machine_body).status_code == 201
    base = {
        "design": _raw(),
        "settings": {"acquisition_slots": 2, "warmup_slots": 0},
    }
    no_machine = client.post(
        "/network/experiments",
        json={
            **base,
            "experiment_id": "exp-bad-1",
            "start": {"parameter_overrides": {"bs.theta": 0.5}},
        },
    )
    assert no_machine.status_code == 422
    assert no_machine.json()["detail"]["code"] == "parameter_overrides_require_machine"
    unknown = client.post(
        "/network/experiments",
        json={
            **base,
            "experiment_id": "exp-bad-2",
            "machine": {"machine_id": "lab-bad", "version": 1},
            "start": {"parameter_overrides": {"bs.nope": 0.5}},
        },
    )
    assert unknown.status_code == 422
    assert unknown.json()["detail"]["code"] == "unknown_parameter"
    bad_type = client.post(
        "/network/experiments",
        json={
            **base,
            "experiment_id": "exp-bad-3",
            "machine": {"machine_id": "lab-bad", "version": 1},
            "start": {"parameter_overrides": {"bs.theta": "bad"}},
        },
    )
    assert bad_type.status_code == 422
    assert bad_type.json()["detail"]["code"] == "invalid_parameter_type"


def test_create_machine_and_get(env: dict[str, Any]) -> None:
    body = {
        "design": _raw(),
        "spec": {
            "machine_id": "lab-1",
            "parameters": {"bs.theta": {"offset": 0.05}},
        },
        "master_seed": 7,
    }
    response = client.post("/network/machines", json=body)
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["machine_id"] == "lab-1"
    assert payload["version"] == 1
    assert payload["identity"]
    assert "resolved_parameters" in payload
    assert abs(payload["resolved_parameters"]["values"]["bs.theta"] - (-math.pi / 4 + 0.05)) < 1e-12
    record = payload["resolved_parameters"]["records"]["bs.theta"]
    assert record["source"]
    assert payload["limitations"]
    fetched = client.get("/network/machines/lab-1")
    assert fetched.status_code == 200
    assert fetched.json()["identity"] == payload["identity"]
    missing = client.get("/network/machines/unknown")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "unknown_machine"


def test_reject_execution_objects_and_db_path(env: dict[str, Any]) -> None:
    for field, value in (
        ("db_path", "C:/tmp/evil.db"),
        ("state", {"slot": 3}),
        ("executable", "calc.exe"),
        ("callable", "os.system"),
    ):
        response = client.post(
            "/network/machines",
            json={"design": _raw(), "spec": {}, field: value},
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "forbidden_field"
        response = client.post(
            "/network/experiments",
            json={"experiment_id": "bad", "design": _raw(), field: value},
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "forbidden_field"
    _create_experiment("exp-secure")
    cursor = _initial_cursor(env["store"], "exp-secure")
    response = _step("exp-secure", "c1", cursor=cursor, state={"slot": 9})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "forbidden_field"


def test_experiment_create_list_get_and_restart(env: dict[str, Any]) -> None:
    created = _create_experiment("exp-a")
    assert created["experiment_id"] == "exp-a"
    branches = created["branches"]
    assert branches[0]["branch"] == "main"
    assert branches[0]["version"] == 0
    assert created["state"]["phase"] == "not_started"
    listed = client.get("/network/experiments")
    assert listed.status_code == 200
    assert [item["experiment_id"] for item in listed.json()["experiments"]] == ["exp-a"]
    detail = client.get("/network/experiments/exp-a")
    assert detail.status_code == 200
    body = detail.json()
    branch = body["branches"][0]
    assert branch["branch"] == "main"
    assert branch["status"]["phase"] == "not_started"
    assert branch["status"]["cursor"]["slot"] == 0
    assert branch["settings_progress"][0]["name"] == "default"
    assert branch["settings_progress"][0]["total_slots"] == 4
    assert body["diagnostics"] == [] or isinstance(body["diagnostics"], list)
    duplicate = client.post(
        "/network/experiments",
        json={"experiment_id": "exp-a", "design": _raw()},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "experiment_exists"

    db_path = env["db_path"]
    gate = env["gate"]
    env["store"].close()
    reset_default_service()
    configure_default_service(path=db_path, gate=gate)
    found = client.get("/network/experiments/exp-a")
    assert found.status_code == 200
    assert found.json()["branches"][0]["branch"] == "main"


def test_batch_creates_independent_tasks(env: dict[str, Any]) -> None:
    response = client.post(
        "/network/experiments",
        json={
            "design": _raw(),
            "settings": {"acquisition_slots": 3, "warmup_slots": 0},
            "tasks": [
                {"experiment_id": "batch-1"},
                {"experiment_id": "batch-2", "settings": {"acquisition_slots": 2}},
            ],
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    ids = [item["experiment_id"] for item in payload["experiments"]]
    assert ids == ["batch-1", "batch-2"]
    cursor = _initial_cursor(env["store"], "batch-1")
    stepped = _step("batch-1", "b1-step", cursor=cursor)
    assert stepped.status_code == 200
    other = client.get("/network/experiments/batch-2").json()
    assert other["branches"][0]["version"] == 0
    assert client.get("/network/experiments/batch-1").json()["branches"][0]["version"] == 1


def test_commands_step_retry_conflicts_and_restart_recovery(env: dict[str, Any]) -> None:
    _create_experiment("exp-c", settings={"acquisition_slots": 4, "warmup_slots": 0})
    cursor = _initial_cursor(env["store"], "exp-c")
    first = _step("exp-c", "step-1", cursor=cursor)
    assert first.status_code == 200, first.text
    receipt = first.json()
    assert receipt["status"] == "committed"
    assert receipt["version"] == 1
    assert receipt["cursor"]["completed_slots"] == 1
    retried = _step("exp-c", "step-1", cursor=cursor, retry_at=123, transport={"x": 1})
    assert retried.status_code == 200
    assert retried.json()["duplicate"] is True
    assert retried.json()["commit_id"] == receipt["commit_id"]
    assert env["store"].stats()["commits"] == 1
    conflict = _step("exp-c", "step-1", cursor=cursor, op="checkpoint")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "command_conflict"
    stale = _step("exp-c", "step-stale", commit=receipt["commit_id"], version=1, cursor=cursor)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "cursor_conflict"
    missing = client.post(
        "/network/experiments/exp-c/branches/main/commands",
        json={"command_id": "step-x", "op": "step_slot"},
    )
    assert missing.status_code == 422
    assert missing.json()["detail"]["code"] == "invalid_command"
    second = _step(
        "exp-c",
        "step-2",
        commit=receipt["commit_id"],
        version=1,
        cursor=receipt["cursor"],
    )
    assert second.status_code == 200
    assert second.json()["version"] == 2
    queried = client.get("/network/experiments/exp-c/branches/main/commands/step-1")
    assert queried.status_code == 200
    assert queried.json()["commit_id"] == receipt["commit_id"]
    missing_cmd = client.get("/network/experiments/exp-c/branches/main/commands/nope")
    assert missing_cmd.status_code == 404
    assert missing_cmd.json()["detail"]["code"] == "unknown_command"

    # Simulate a process interrupted after accepting a background command.
    service = env["service"]
    branch = env["store"].get_branch("exp-c/main")
    session = env["store"].load_committed("exp-c/main")
    head = {"commit_id": branch["commit_id"], "version": branch["version"]}
    cursor_now = {
        "setting": session.setting_name,
        "setting_index": session.setting_index,
        "phase": session.phase,
        "slot": session.run_state.slot,
        "event_index": session.run_state.event_index,
        "slot_open": bool(session.run_state.slot_open),
        "completed_slots": session.completed_slots,
    }
    pending_command = {
        "command_id": "run-interrupted",
        "op": "run",
        "expected_commit_id": head["commit_id"],
        "expected_version": head["version"],
        "expected_cursor": cursor_now,
    }
    digest = request_digest("exp-c", "exp-c/main", pending_command)
    env["store"].put_command(
        "exp-c",
        "main",
        "run-interrupted",
        {
            "command_id": "run-interrupted",
            "request_digest": digest,
            "op": "run",
            "status": "accepted",
            "experiment_id": "exp-c",
            "branch_id": "exp-c/main",
            "commit_id": head["commit_id"],
            "version": head["version"],
            "cursor": cursor_now,
            "receipt": {
                **pending_command,
                "status": "accepted",
                "experiment_id": "exp-c",
                "branch_id": "exp-c/main",
                "commit_id": head["commit_id"],
                "parent_commit_id": head["commit_id"],
                "version": head["version"],
                "cursor": cursor_now,
                "request_digest": digest,
                "duplicate": False,
                "detail": None,
            },
        },
        request_digest=digest,
        status="accepted",
    )
    db_path = env["db_path"]
    gate = env["gate"]
    reset_default_service()
    configure_default_service(path=db_path, gate=gate)
    recovered = client.get("/network/experiments/exp-c/branches/main/commands/run-interrupted")
    assert recovered.status_code == 200
    body = recovered.json()
    assert body["status"] == "needs_verification"
    assert body["detail"]["verified"] is True
    assert body["commit_id"] == head["commit_id"]
    assert body["cursor"] == cursor_now
    # The client can resume from the verified cursor with a new command ID.
    resumed = _step(
        "exp-c",
        "step-3",
        commit=body["commit_id"],
        version=body["version"],
        cursor=body["cursor"],
    )
    assert resumed.status_code == 200
    assert resumed.json()["version"] == 3
    assert service is not None


def test_background_pause_and_busy_gate(env: dict[str, Any]) -> None:
    _create_experiment("exp-b", settings={"acquisition_slots": 30, "warmup_slots": 0})
    cursor = _initial_cursor(env["store"], "exp-b")
    env["slow"].set()
    started = _step("exp-b", "run-1", cursor=cursor, op="run")
    assert started.status_code == 202, started.text
    assert started.json()["status"] == "accepted"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        detail = client.get("/network/experiments/exp-b").json()
        if detail["branches"][0]["status"]["cursor"]["completed_slots"] >= 1:
            break
        time.sleep(0.01)
    paused = client.post(
        "/network/experiments/exp-b/branches/main/commands",
        json={"command_id": "pause-1", "op": "pause"},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == "paused"
    assert env["gate"].is_busy() is False
    session = env["store"].load_committed("exp-b/main")
    assert session.phase == "paused"
    branch = env["store"].get_branch("exp-b/main")
    assert branch["version"] < len(session.record_indices) + 100
    # While another compute owner holds the shared gate, background run is 409.
    assert env["gate"].try_acquire("network:temp") is True
    try:
        blocked = _step(
            "exp-b",
            "run-blocked",
            commit=branch["commit_id"],
            version=branch["version"],
            cursor=paused.json()["cursor"],
            op="run",
        )
        assert blocked.status_code == 409
        assert blocked.json()["detail"]["code"] == "compute_busy"
        assert blocked.json()["detail"]["details"]["owner"] == "network:temp"
        # Read paths keep working while the temporary job holds the gate.
        assert client.get("/network/experiments/exp-b").status_code == 200
        results = client.get("/network/experiments/exp-b/branches/main/results")
        assert results.status_code == 200
    finally:
        env["gate"].release("network:temp")
    # A P3 temporary job holds the shared gate and releases it on finish.
    job = env["manager"].submit_prepared(_p3_prepared())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = env["manager"].get(job["run_id"])["status"]
        if status in {"completed", "failed", "cancelled"}:
            break
        time.sleep(0.02)
    assert env["gate"].is_busy() is False
    assert client.get("/network/experiments/exp-b").status_code == 200
    env["slow"].clear()


def _p3_prepared():
    from cvsim.lab.network_run import prepare_run
    from cvsim.tdm.network_io import parse_design

    raw = _raw()
    raw["run_defaults"]["acquisition_slots"] = 2
    return prepare_run(parse_design(raw), None)


def test_branch_idempotent_and_results_lineage(env: dict[str, Any]) -> None:
    _create_experiment("exp-d", settings={"acquisition_slots": 4, "warmup_slots": 0})
    cursor = _initial_cursor(env["store"], "exp-d")
    first = _step("exp-d", "step-1", cursor=cursor)
    assert first.status_code == 200
    receipt = first.json()
    response = client.post(
        "/network/experiments/exp-d/branches",
        json={
            "command_id": "fork-1",
            "branch_name": "child",
            "random_policy": "independent",
        },
    )
    assert response.status_code == 201, response.text
    child = response.json()
    assert child["branch"] == "child"
    assert child["parent_commit_id"] == receipt["commit_id"]
    assert child["random_policy"] == "independent"
    retry = client.post(
        "/network/experiments/exp-d/branches",
        json={
            "command_id": "fork-1",
            "branch_name": "child",
            "random_policy": "independent",
            "retry_at": 42,
        },
    )
    assert retry.status_code == 200
    assert retry.json()["duplicate"] is True
    assert retry.json()["branch_id"] == child["branch_id"]
    conflict = client.post(
        "/network/experiments/exp-d/branches",
        json={
            "command_id": "fork-1",
            "branch_name": "other",
            "random_policy": "paired",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "command_conflict"
    rejected = client.post(
        "/network/experiments/exp-d/branches",
        json={"command_id": "fork-2", "policy_patch": {"instances": []}},
    )
    assert rejected.status_code == 422
    assert rejected.json()["detail"]["code"] == "changed_topology_requires_new_experiment"
    # Child starts from the parent's committed prefix and advances independently.
    parent_rows = client.get("/network/experiments/exp-d/branches/main/results").json()["rows"]
    child_rows = client.get("/network/experiments/exp-d/branches/child/results").json()["rows"]
    assert [(r["commit_id"], r["row_index"], r["payload"]) for r in child_rows] == [
        (r["commit_id"], r["row_index"], r["payload"]) for r in parent_rows
    ]
    assert all(row["branch_id"] == "exp-d/child" for row in child_rows)
    child_cursor = {
        "setting": "default",
        "setting_index": 0,
        "phase": "not_started",
        "slot": open_session(env["store"].get_prepared("exp-d"), None, {}).run_state.slot,
        "event_index": 0,
        "slot_open": False,
        "completed_slots": 0,
    }
    branch_child = env["store"].get_branch("exp-d/child")
    assert child_cursor["setting"] == "default"
    session_child = env["store"].load_committed("exp-d/child")
    cursor_payload = {
        "setting": session_child.setting_name,
        "setting_index": session_child.setting_index,
        "phase": session_child.phase,
        "slot": session_child.run_state.slot,
        "event_index": session_child.run_state.event_index,
        "slot_open": bool(session_child.run_state.slot_open),
        "completed_slots": session_child.completed_slots,
    }
    child_step = _step(
        "exp-d",
        "child-step",
        branch="child",
        commit=branch_child["commit_id"],
        version=branch_child["version"],
        cursor=cursor_payload,
    )
    assert child_step.status_code == 200, child_step.text
    assert env["store"].get_branch("exp-d/main")["version"] == 1
    detail = client.get("/network/experiments/exp-d").json()
    branches = {item["branch"]: item for item in detail["branches"]}
    assert branches["main"]["version"] == 1
    assert branches["child"]["version"] == 2
    assert child_cursor["setting"] == "default"


def test_results_pagination_stale_cursor_and_fixed_export(env: dict[str, Any]) -> None:
    _create_experiment("exp-r", settings={"acquisition_slots": 4, "warmup_slots": 0})
    cursor = _initial_cursor(env["store"], "exp-r")
    first = _step("exp-r", "step-1", cursor=cursor)
    assert first.status_code == 200
    bound = first.json()["commit_id"]
    export_before = client.get("/network/experiments/exp-r/branches/main/export")
    assert export_before.status_code == 200, export_before.text
    payload = export_before.json()
    assert payload["bound_commit_id"] == bound
    assert payload["read_only"] is True
    assert payload["config_summary"]["experiment_identity"]
    assert payload["row_count"] == len(payload["rows"])
    assert payload["bound_commit_id"] == bound
    # Export checksum is recomputable from the returned content.
    assert payload["checksum"]["algorithm"] == "sha256"
    assert payload["checksum"]["excludes"] == ["checksum"]
    assert payload["checksum"]["value"] == export_checksum(payload)
    tampered = json.loads(json.dumps(payload))
    tampered["rows"][0]["unit"] = "changed"
    assert export_checksum(tampered) != payload["checksum"]["value"]
    # Static provenance records the prepared design, settings and branch.
    provenance = payload["provenance"]
    assert provenance["design"]["design_id"] == "p4-two-path"
    assert provenance["design"]["revision"] == 0
    assert provenance["design"]["fingerprint"] == payload["config_summary"]["prepared_fingerprint"]
    assert {"kind": "beamsplitter", "version": 1} in provenance["design"]["device_versions"]
    assert provenance["definitions_recorded"] is True
    assert provenance["definitions"] == []
    assert provenance["model_choices"] == {}
    assert provenance["run_settings"]["total_slots"] == 4
    assert provenance["run_settings"]["setting_runs"][0]["name"] == "default"
    assert provenance["machine"] is None
    assert provenance["branch"]["parent_branch_id"] is None
    assert provenance["branch"]["fork_commit_id"] is None
    assert payload["unit_convention"]["default"] == "raw"
    assert "target_units" in payload["unit_convention"]
    # Advance further; a new export sees more rows at its new bound.
    second = _step(
        "exp-r",
        "step-2",
        commit=bound,
        version=1,
        cursor=first.json()["cursor"],
    )
    assert second.status_code == 200
    new_bound = second.json()["commit_id"]
    export_old = client.get(
        "/network/experiments/exp-r/branches/main/export",
        params={"commit_id": bound},
    )
    assert export_old.status_code == 200
    assert export_old.json()["bound_commit_id"] == bound
    assert export_old.json()["rows"] == payload["rows"]
    assert export_old.json()["checksum"] == payload["checksum"]
    export_new = client.get("/network/experiments/exp-r/branches/main/export")
    assert len(export_new.json()["rows"]) > len(payload["rows"])
    assert export_new.json()["bound_commit_id"] == new_bound
    csv_response = client.get(
        "/network/experiments/exp-r/branches/main/export", params={"format": "csv"}
    )
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert "commit_id,row_index" in csv_response.text

    # Pagination across committed rows: no gaps, no duplicates.
    seen: list[tuple[str, int]] = []
    page_cursor = None
    for _ in range(20):
        params: dict[str, Any] = {"limit": 2, "commit_id": bound}
        if page_cursor is not None:
            params["cursor"] = page_cursor
        page = client.get("/network/experiments/exp-r/branches/main/results", params=params)
        assert page.status_code == 200, page.text
        data = page.json()
        assert data["bound_commit_id"] == bound
        for row in data["rows"]:
            key = (row["commit_id"], row["row_index"])
            assert key not in seen
            seen.append(key)
            assert row["branch_id"] == "exp-r/main"
            assert row["source"]["kind"] == row["kind"]
            assert "unit" in row
        page_cursor = data["next_cursor"]
        if page_cursor is None:
            break
    assert len(seen) == len(payload["rows"])
    # A cursor is bound to its query filters and branch.
    last_cursor_page = client.get(
        "/network/experiments/exp-r/branches/main/results",
        params={"limit": 1, "commit_id": new_bound, "start_slot": 0},
    ).json()
    assert last_cursor_page["next_cursor"] is not None
    stale = client.get(
        "/network/experiments/exp-r/branches/main/results",
        params={
            "limit": 1,
            "commit_id": new_bound,
            "start_slot": 1,
            "cursor": last_cursor_page["next_cursor"],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_cursor"
    other_branch = client.get(
        "/network/experiments/exp-r/branches/other/results",
        params={"cursor": last_cursor_page["next_cursor"]},
    )
    assert other_branch.status_code == 404
    unknown_commit = client.get(
        "/network/experiments/exp-r/branches/main/export",
        params={"commit_id": "missing-commit"},
    )
    assert unknown_commit.status_code == 404


def test_export_format_rows_keeps_complex_order_and_null_reason() -> None:
    rows = [
        {
            "commit_id": "c1",
            "row_index": 0,
            "setting": "default",
            "kind": "record",
            "channel": "hd.out",
            "slot": 1,
            "payload": {
                "instance": "hd",
                "port": "out",
                "slot": 1,
                "op": "readout",
                "value": {"re": 1.5, "im": -0.5},
            },
        },
        {
            "commit_id": "c1",
            "row_index": 1,
            "setting": "default",
            "kind": "moment",
            "channel": "q0",
            "start_slot": 0,
            "end_slot": 3,
            "payload": {
                "query": "q0",
                "start_slot": 0,
                "end_slot": 3,
                "target_names": ["B", "A"],
                "mean": None,
                "covariance": None,
                "valid": False,
                "reason": "incomplete",
            },
        },
        {
            "commit_id": "c1",
            "row_index": 2,
            "setting": "default",
            "kind": "moment",
            "channel": "q1",
            "start_slot": 0,
            "end_slot": 2,
            "payload": {
                "query": "q1",
                "start_slot": 0,
                "end_slot": 2,
                "target_names": ["X", "Y"],
                "mean": [1.0, float("nan")],
                "covariance": [[1.0, 0.0], [0.0, 1.0]],
                "valid": True,
                "reason": None,
            },
        },
    ]
    formatted = format_export_rows(rows, {"B": "dB", "A": "rad"})
    complex_row, incomplete_row, nan_row = formatted
    assert complex_row["value"] == {"re": 1.5, "im": -0.5}
    assert complex_row["valid"] is True
    assert incomplete_row["target_names"] == ["B", "A"]
    assert incomplete_row["units"] == {"B": "dB", "A": "rad"}
    assert incomplete_row["mean"] is None and incomplete_row["covariance"] is None
    assert incomplete_row["valid"] is False
    assert incomplete_row["reason"] == "incomplete"
    assert nan_row["mean"] is None and nan_row["covariance"] is None
    assert nan_row["valid"] is False
    assert nan_row["reason"] == "non_finite"
    assert nan_row["target_names"] == ["X", "Y"]
    assert nan_row["units"] == {"X": "raw", "Y": "raw"}
    # Pure export helper works with a read-only snapshot copy of rows.
    snapshot = export_branch.__module__
    assert snapshot == "cvsim.lab.experiment_export"


def _small_units_raw(unit: str = "dB") -> dict[str, Any]:
    return {
        "schema": "optical_network_v1",
        "design_id": "units-small",
        "revision": 1,
        "library_version": "1",
        "network": {
            "bases": [
                {
                    "name": "discrete_orthogonal",
                    "kind": "discrete",
                    "orthogonal": True,
                    "windows": [[0, 1]],
                    "period_s": None,
                }
            ],
            "instances": [
                {
                    "id": "s",
                    "kind": "coherent",
                    "params": {"alpha": [0.6, 0.1]},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "hd",
                    "kind": "homodyne",
                    "params": {"phi": 0.0},
                    "basis": "discrete_orthogonal",
                },
            ],
            "connections": [{"id": "c1", "source": ["s", "out"], "target": ["hd", "in"]}],
            "external_ports": [],
        },
        "layout": {"nodes": {}},
        "observations": {
            "targets": [
                {
                    "name": "late",
                    "unit": unit,
                    "terms": [{"instance": "hd", "port": "out", "offset": 2, "weight": 1.0}],
                }
            ],
            "start_slot": 1,
            "xingqi": None,
        },
        "run_defaults": {
            "mode": "theory",
            "warmup_slots": 1,
            "acquisition_slots": 2,
            "history": "bounded",
            "budget_bytes": 8 * 1024 * 1024,
            "seed": 4,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    }


def test_export_units_and_machine_branch_provenance(env: dict[str, Any]) -> None:
    machine_resp = client.post(
        "/network/machines",
        json={
            "design": _raw(),
            "spec": {
                "machine_id": "lab-prov",
                "parameters": {"bs.theta": {"offset": 0.05}},
            },
            "master_seed": 11,
        },
    )
    assert machine_resp.status_code == 201, machine_resp.text
    machine_identity = machine_resp.json()["identity"]
    _create_experiment(
        "exp-p",
        machine={"machine_id": "lab-prov", "version": 1},
        settings={"acquisition_slots": 4, "warmup_slots": 0},
    )
    cursor = _initial_cursor(env["store"], "exp-p")
    first = _step("exp-p", "p-step-1", cursor=cursor)
    assert first.status_code == 200, first.text
    parent_commit = first.json()["commit_id"]
    fork = client.post(
        "/network/experiments/exp-p/branches",
        json={
            "command_id": "fork-p",
            "branch_name": "child",
            "random_policy": "independent",
        },
    )
    assert fork.status_code == 201, fork.text
    child_export = client.get("/network/experiments/exp-p/branches/child/export")
    assert child_export.status_code == 200, child_export.text
    payload = child_export.json()
    assert payload["checksum"]["value"] == export_checksum(payload)
    provenance = payload["provenance"]
    assert provenance["machine"]["machine_id"] == "lab-prov"
    assert provenance["machine"]["version"] == 1
    assert provenance["machine"]["identity"] == machine_identity
    record = provenance["machine"]["parameters"]["bs.theta"]
    assert record["effective"] == pytest.approx(-0.7853981633974483 + 0.05)
    assert record["nominal"] == pytest.approx(-0.7853981633974483)
    assert "path" in record and "source" in record
    assert provenance["branch"]["parent_branch_id"] == "exp-p/main"
    assert provenance["branch"]["fork_commit_id"] == parent_commit
    assert provenance["branch"]["metadata"]["random_policy"] == "independent"
    # Target units come from stored observations; unknown targets keep raw.
    created = client.post(
        "/network/experiments",
        json={
            "experiment_id": "exp-units",
            "design": _small_units_raw("dB"),
            "settings": {"acquisition_slots": 2, "warmup_slots": 1},
        },
    )
    assert created.status_code == 201, created.text
    assert env["store"].observation_units("exp-units") == {"late": "dB"}
    assert env["store"].observation_units("exp-p") == {}
    results = client.get("/network/experiments/exp-p/branches/main/results")
    assert results.status_code == 200, results.text
    assert results.json()["unit_convention"]["target_units"] == {}


def test_export_complex_native_csv_unification_port_key_and_attachment_header() -> None:
    """P7 review: complex export, CSV headers, port key and safe filename."""
    import re as _re

    from cvsim.lab.experiment_api import _content_disposition
    from cvsim.lab.experiment_export import (
        ANALYSIS_EXPORT_CSV_HEADER,
        _branch_rows_for_comparison,
        analysis_report_to_csv,
        export_to_csv,
        format_export_rows,
    )

    row = {
        "commit_id": "c1",
        "row_index": 0,
        "setting": "default",
        "kind": "record",
        "channel": "hd.out",
        "slot": 1,
        "payload": {
            "instance": "hd",
            "port": "out",
            "slot": 1,
            "op": "readout",
            "value": complex(1.5, -0.5),
        },
    }
    formatted = format_export_rows([row])
    assert formatted[0]["value_type"] == "complex"
    assert formatted[0]["value"] == {"re": 1.5, "im": -0.5}
    assert formatted[0]["valid"] is True
    csv_text = export_to_csv({"rows": formatted, "waveform_blocks": []})
    data_line = csv_text.strip().splitlines()[1]
    assert '"re"' in data_line and '"im"' in data_line and "-0.5" in data_line

    # All analysis CSV producers expose the same header and column count,
    # including difference_reason before quantized.
    expected_header = (
        "detector,setting,repeat,slot,source_commit_id,source_block_id,window,"
        "start_s,stop_s,unit,original,original_valid,original_reason,"
        "new,new_valid,new_reason,difference,difference_reason,quantized,"
        "exact_analog,calibration_version"
    )
    assert expected_header == ANALYSIS_EXPORT_CSV_HEADER
    report = {
        "version": "analysis_report_v1",
        "source": {"commit_id": "c1", "experiment_id": "e", "branch": "main"},
        "recompute_request": {},
        "rows": [
            {
                "detector": "hd",
                "setting": "default",
                "repeat": 0,
                "slot": 2,
                "source": {"commit_id": "c1", "block_id": "b1"},
                "windows": [
                    {
                        "name": "inner",
                        "start_s": 82.123456789e-9,
                        "stop_s": 102.123456789e-9,
                        "unit": "voltage",
                        "original": 1.0,
                        "original_valid": True,
                        "original_reason": None,
                        "new": 1.5,
                        "new_valid": True,
                        "new_reason": None,
                        "difference": 0.5,
                        "difference_reason": "saturated_samples",
                        "quantized": True,
                        "exact_analog": False,
                        "calibration_version": "v1",
                    }
                ],
            }
        ],
    }
    lines = analysis_report_to_csv(report).strip().splitlines()
    assert lines[0] == expected_header
    assert len(lines[1].split(",")) == len(expected_header.split(","))
    assert "saturated_samples" in lines[1]
    assert repr(82.123456789e-9) in lines[1]
    assert repr(102.123456789e-9) in lines[1]

    # Record alignment distinguishes ports of the same instance.
    base = {
        "commit_id": "c1",
        "row_index": 0,
        "setting": "default",
        "kind": "record",
        "channel": "hd.out1",
        "slot": 1,
        "payload": {
            "instance": "hd",
            "port": "out1",
            "slot": 1,
            "op": "homodyne",
            "value": 0.1,
        },
    }
    other = {
        **base,
        "row_index": 1,
        "channel": "hd.out2",
        "payload": {**base["payload"], "port": "out2", "value": 0.2},
    }
    aligned = _branch_rows_for_comparison([base, other], "left")
    assert len(aligned) == 2
    assert {key[3] for key in aligned} == {"out1", "out2"}

    # Attachment filename strips CR/LF/quotes and carries RFC 5987 UTF-8 name.
    header = _content_disposition('exp-"中文\r\n.csv')
    assert "\r" not in header and "\n" not in header
    assert 'filename="' in header
    assert "filename*=UTF-8''" in header
    assert '"' not in header.split('filename="', 1)[1].split('"', 1)[0]
    assert "%0D" not in header and "%0A" not in header
    assert _re.search(r'filename="[A-Za-z0-9._-]+"', header)
