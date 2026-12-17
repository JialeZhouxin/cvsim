"""P4 C2 integration: real isolated HTTP process, restart, persistence and P3 isolation."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"
REPO = Path(__file__).resolve().parents[1]


def _raw(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(base: str, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
            ctype = resp.headers.get("content-type", "")
            return resp.status, json.loads(text) if "json" in ctype else text
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = text
        return exc.code, payload


class _Server:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen[bytes] | None = None
        self.env = dict(os.environ)
        self.env.update(
            {
                "CVSIM_EXPERIMENT_DB": str(tmp_path / "experiments.db"),
                "CVSIM_LOCAL_DIR": str(tmp_path / "local"),
                "PYTHONUTF8": "1",
            }
        )

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "cvsim.lab.server:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=str(REPO),
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                status, _ = _request(self.base, "GET", "/health")
                if status == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.15)
        raise AssertionError("uvicorn did not start")

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None

    def restart(self) -> None:
        self.stop()
        self.start()


def _wait_command(
    base: str, exp_id: str, branch: str, command_id: str, timeout: float = 30.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, body = _request(
            base, "GET", f"/network/experiments/{exp_id}/branches/{branch}/commands/{command_id}"
        )
        assert status == 200, body
        if body["status"] not in {"accepted", "running", "pause_requested"}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"command {command_id} did not finish")


def test_v03a_project_validate_and_two_mzi_fixture_roundtrip(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    server.start()
    try:
        project = _raw("loop_project.json")
        settings = {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 4,
            "history": "bounded",
            "seed": 4,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
        }
        status, body = _request(
            server.base,
            "POST",
            "/network/projects/validate",
            {"project": project, "settings": settings},
        )
        assert status == 200 and body["can_run"] is True
        assert body["project_schema"] == "optical_network_v2"
        assert body["expansion"]["expanded_instances"] == 4
        assert body["project"]["event_sources"]["bs"]["path"] == ["pkg", "bs"]
        assert body["project"]["model_choices"]["pkg"]["actual_model"] == "per_device"
        # Project-backed persistent experiment flattens the component first.
        status, created = _request(
            server.base,
            "POST",
            "/network/experiments",
            {"experiment_id": "proj-exp", "project": project, "settings": settings},
        )
        assert status == 201, created
        assert created["prepared_fingerprint"]
        # Flat v1 file is still accepted unchanged for transient P3 runs.
        status, run = _request(
            server.base,
            "POST",
            "/network/runs",
            {"design": _raw("two_path_v1.json"), "settings": settings},
        )
        assert status == 202, run
        job_id = run["run_id"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            _, job = _request(server.base, "GET", f"/network/runs/{job_id}")
            if job["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.03)
        assert job["status"] == "completed"
    finally:
        server.stop()


def test_v14b_end_to_end_restart_branch_export_and_p3_isolation(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    server.start()
    try:
        raw = _raw("two_path_v1.json")
        status, machine = _request(
            server.base,
            "POST",
            "/network/machines",
            {
                "design": raw,
                "spec": {
                    "machine_id": "it-machine",
                    "parameters": {"bs.theta": {"offset": 0.02}},
                },
                "master_seed": 11,
            },
        )
        assert status == 201, machine
        assert "resolved_parameters" in machine
        status, exp = _request(
            server.base,
            "POST",
            "/network/experiments",
            {
                "experiment_id": "it-exp",
                "design": raw,
                "settings": {"acquisition_slots": 4, "warmup_slots": 0},
                "machine": {"machine_id": "it-machine", "version": 1},
            },
        )
        assert status == 201, exp
        status, detail = _request(server.base, "GET", "/network/experiments/it-exp")
        assert status == 200
        branch = detail["branches"][0]
        cursor = branch["status"]["cursor"]
        # Two single-slot steps with fresh cursors.
        commands = [
            {
                "command_id": "it-step-1",
                "op": "step_slot",
                "expected_commit_id": None,
                "expected_version": 0,
                "expected_cursor": cursor,
            }
        ]
        status, first = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches/main/commands",
            commands[0],
        )
        assert status == 200, first
        assert first["version"] == 1
        retry_status, retry = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches/main/commands",
            {**commands[0], "retry_at": 123},
        )
        assert retry_status == 200 and retry["duplicate"] is True
        assert retry["commit_id"] == first["commit_id"]
        status, second = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches/main/commands",
            {
                "command_id": "it-step-2",
                "op": "step_slot",
                "expected_commit_id": first["commit_id"],
                "expected_version": first["version"],
                "expected_cursor": first["cursor"],
            },
        )
        assert status == 200 and second["version"] == 2
        status, checkpoint = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches/main/commands",
            {
                "command_id": "it-ckpt",
                "op": "checkpoint",
                "expected_commit_id": second["commit_id"],
                "expected_version": second["version"],
                "expected_cursor": second["cursor"],
                "name": "mid-run",
            },
        )
        assert status == 200 and checkpoint["status"] == "committed"
        assert checkpoint["cursor"] == second["cursor"]
        status, run = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches/main/commands",
            {
                "command_id": "it-run",
                "op": "run",
                "expected_commit_id": checkpoint["commit_id"],
                "expected_version": checkpoint["version"],
                "expected_cursor": checkpoint["cursor"],
            },
        )
        assert status == 202, run
        final = _wait_command(server.base, "it-exp", "main", "it-run")
        assert final["status"] == "completed"
        # Export fixed upper bound before branch.
        status, export_parent = _request(
            server.base,
            "GET",
            "/network/experiments/it-exp/branches/main/export",
        )
        assert status == 200
        bound = export_parent["bound_commit_id"]
        assert export_parent["read_only"] is True
        assert export_parent["row_count"] == len(export_parent["rows"]) > 0
        # Fork with future control-independent random policy.
        status, fork = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches",
            {
                "command_id": "it-fork",
                "branch_name": "child",
                "random_policy": "independent",
            },
        )
        assert status == 201, fork
        assert fork["branch"] == "child"
        status, fork_retry = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches",
            {
                "command_id": "it-fork",
                "branch_name": "child",
                "random_policy": "independent",
                "retry_at": 9,
            },
        )
        assert status == 200 and fork_retry["duplicate"] is True
        assert fork_retry["branch_id"] == fork["branch_id"]
        # Results pages are bound to the requested commit upper bound.
        status, page = _request(
            server.base,
            "GET",
            f"/network/experiments/it-exp/branches/main/results?limit=2&commit_id={bound}",
        )
        assert status == 200 and page["bound_commit_id"] == bound
        seen: set[tuple[str, int]] = set()
        cursor_token = None
        while True:
            query = f"limit=2&commit_id={bound}"
            if cursor_token:
                query += f"&cursor={urllib.request.quote(cursor_token)}"
            status, page = _request(
                server.base, "GET", f"/network/experiments/it-exp/branches/main/results?{query}"
            )
            assert status == 200, page
            for row in page["rows"]:
                key = (row["commit_id"], row["row_index"])
                assert key not in seen
                seen.add(key)
            cursor_token = page["next_cursor"]
            if not cursor_token:
                break
        assert len(seen) == export_parent["row_count"]
        # P3 temporary job can share the gate and be released without touching the store.
        status, job = _request(
            server.base,
            "POST",
            "/network/runs",
            {"design": raw, "settings": {"acquisition_slots": 4, "warmup_slots": 0}},
        )
        assert status in (200, 202), job
        job_id = job["run_id"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            _, job_state = _request(server.base, "GET", f"/network/runs/{job_id}")
            if job_state["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.03)
        delete_status, _ = _request(server.base, "DELETE", f"/network/runs/{job_id}")
        assert delete_status in (200, 204)
        status, still = _request(server.base, "GET", "/network/experiments/it-exp")
        assert status == 200 and still["branches"][0]["version"] == final["version"]

        # Restart the server process against the same isolated database.
        server.restart()
        status, recovered = _request(server.base, "GET", "/network/experiments/it-exp")
        assert status == 200
        branches = {item["branch"]: item for item in recovered["branches"]}
        assert branches["main"]["commit_id"] == final["commit_id"]
        assert branches["main"]["status"]["phase"] == "completed"
        assert branches["main"]["checkpoints"][0]["name"] == "mid-run"
        status, cmd = _request(
            server.base, "GET", "/network/experiments/it-exp/branches/main/commands/it-step-1"
        )
        assert status == 200 and cmd["commit_id"] == first["commit_id"]
        status, export_again = _request(
            server.base,
            "GET",
            f"/network/experiments/it-exp/branches/main/export?commit_id={bound}",
        )
        assert status == 200
        assert export_again["rows"] == export_parent["rows"]
        status, csv_text = _request(
            server.base, "GET", "/network/experiments/it-exp/branches/main/export?format=csv"
        )
        assert status == 200 and isinstance(csv_text, str) and "commit_id,row_index" in csv_text
        # Invalid command on the recovered database leaves committed cursor intact.
        status, bad = _request(
            server.base,
            "POST",
            "/network/experiments/it-exp/branches/main/commands",
            {
                "command_id": "it-stale",
                "op": "step_slot",
                "expected_commit_id": "nope",
                "expected_version": 99,
                "expected_cursor": cursor,
            },
        )
        assert status == 409 and bad["detail"]["code"] == "head_conflict"
        status, after_bad = _request(server.base, "GET", "/network/experiments/it-exp")
        assert status == 200
        assert after_bad["branches"][0]["version"] == final["version"]
    finally:
        server.stop()


def test_branch_policy_via_http_does_not_rewrite_parent(tmp_path: Path) -> None:
    server = _Server(tmp_path)
    server.start()
    try:
        raw = _raw("feedforward_v1.json")
        status, exp = _request(
            server.base,
            "POST",
            "/network/experiments",
            {
                "experiment_id": "ff-exp",
                "design": raw,
                "settings": {"acquisition_slots": 5, "warmup_slots": 0, "history": "full"},
            },
        )
        assert status == 201, exp
        _, detail = _request(server.base, "GET", "/network/experiments/ff-exp")
        cursor = detail["branches"][0]["status"]["cursor"]
        # Advance one slot so queued control exists.
        status, step = _request(
            server.base,
            "POST",
            "/network/experiments/ff-exp/branches/main/commands",
            {
                "command_id": "ff-step-1",
                "op": "step_slot",
                "expected_commit_id": None,
                "expected_version": 0,
                "expected_cursor": cursor,
            },
        )
        assert status == 200, step
        parent_head = step["commit_id"]
        status, fork = _request(
            server.base,
            "POST",
            "/network/experiments/ff-exp/branches",
            {
                "command_id": "ff-fork",
                "branch_name": "gain1",
                "random_policy": "paired",
                "policy_patch": {"controls": {"disp.alpha": {"gain": 1.0}}},
            },
        )
        assert status == 201, fork
        assert fork["policy"]["controls"]["disp.alpha"]["gain"] == 1.0
        assert fork["random_policy"] == "paired"
        _, parent_now = _request(server.base, "GET", "/network/experiments/ff-exp")
        parent_branch = next(item for item in parent_now["branches"] if item["branch"] == "main")
        assert parent_branch["commit_id"] == parent_head
        assert parent_branch["version"] == 1
        # Topology change is rejected with a structured 422.
        status, rejected = _request(
            server.base,
            "POST",
            "/network/experiments/ff-exp/branches",
            {"command_id": "ff-fork-bad", "branch_name": "bad", "policy_patch": {"instances": []}},
        )
        assert status == 422
        assert rejected["detail"]["code"] == "changed_topology_requires_new_experiment"
    finally:
        server.stop()
