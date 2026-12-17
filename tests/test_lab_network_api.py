"""P3A A3 Lab network API and job manager tests."""

from __future__ import annotations

import copy
import threading
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cvsim.lab import network_jobs, network_run
from cvsim.lab.network_run import RunUpdate, iter_run
from cvsim.lab.server import app
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.network import Connection, Network, coherent_source, homodyne
from cvsim.tdm.network_io import build_network, parse_design
from cvsim.tdm.runtime import initialize, step_slot
from tests.test_lab_network_run import (
    BIG_BUDGET,
    _network_to_raw,
    _sample_design,
)

client = TestClient(app)


@pytest.fixture(autouse=True)
def _fresh_manager(monkeypatch: pytest.MonkeyPatch):
    fresh = network_jobs.NetworkJobManager()
    monkeypatch.setattr(network_jobs, "manager", fresh)
    yield fresh
    fresh.shutdown()


def _wait_terminal(run_id: str, timeout: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/network/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        if body["status"] in {"completed", "failed", "cancelled"}:
            return body
        time.sleep(0.01)
    raise AssertionError(f"run {run_id} did not reach a terminal state")


def _wait_completed_slots(
    run_id: str, count: int, timeout: float = 10.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/network/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        if body["completed_slots"] >= count:
            return body
        time.sleep(0.005)
    raise AssertionError(f"run {run_id} did not commit {count} slots")


class _ControlledRunner:
    """Deterministic runner whose slot updates wait for explicit releases."""

    def __init__(
        self,
        *,
        total: int = 5,
        blocking: bool = True,
        with_moments: bool = False,
        nonfinite: bool = False,
    ) -> None:
        self.total = total
        self.blocking = blocking
        self.with_moments = with_moments
        self.nonfinite = nonfinite
        self.allow = threading.Event()
        self.started = threading.Event()
        self.closed = threading.Event()

    def release(self) -> None:
        self.allow.set()

    def __call__(self, prepared: network_run.PreparedRun):
        setting = prepared.setting_runs[0]
        total = self.total
        try:
            yield RunUpdate(
                setting=setting.name,
                event="started",
                status="running",
                completed_slots=0,
                last_slot=None,
                total_slots=total,
                warmup_slots=setting.warmup_slots,
                acquisition_slots=setting.acquisition_slots,
                slot=None,
                records=(),
                moment_results=(),
                retained=None,
            )
            self.started.set()
            for slot in range(total):
                if self.blocking:
                    if not self.allow.wait(timeout=10.0):
                        return
                    self.allow.clear()
                moment_payload: tuple[dict[str, Any], ...] = ()
                if slot == 1 and self.with_moments:
                    if self.nonfinite:
                        moment_payload = (
                            {
                                "query": "observations",
                                "start_slot": 0,
                                "end_slot": 2,
                                "target_names": ["a"],
                                "mean": [float("nan")],
                                "covariance": [[float("nan")]],
                                "valid": True,
                                "reason": None,
                            },
                        )
                    else:
                        moment_payload = (
                            {
                                "query": "observations",
                                "start_slot": 0,
                                "end_slot": 2,
                                "target_names": ["a"],
                                "mean": [0.5],
                                "covariance": [[1.0]],
                                "valid": True,
                                "reason": None,
                            },
                        )
                yield RunUpdate(
                    setting=setting.name,
                    event="slot",
                    status="running",
                    completed_slots=slot + 1,
                    last_slot=slot,
                    total_slots=total,
                    warmup_slots=setting.warmup_slots,
                    acquisition_slots=setting.acquisition_slots,
                    slot=slot,
                    records=(
                        {
                            "instance": "hd",
                            "port": "out",
                            "slot": slot,
                            "op": "homodyne",
                            "value": float(slot),
                        },
                    )
                    if setting.mode == "sample"
                    else (),
                    moment_results=moment_payload,
                    retained=None,
                )
            if self.with_moments:
                yield RunUpdate(
                    setting=setting.name,
                    event="finalized",
                    status="running",
                    completed_slots=total,
                    last_slot=total - 1,
                    total_slots=total,
                    warmup_slots=setting.warmup_slots,
                    acquisition_slots=setting.acquisition_slots,
                    slot=None,
                    records=(),
                    moment_results=(
                        {
                            "query": "observations",
                            "start_slot": 2,
                            "end_slot": 5,
                            "target_names": ["a"],
                            "mean": None,
                            "covariance": None,
                            "valid": False,
                            "reason": "incomplete",
                        },
                    ),
                    retained=None,
                )
            yield RunUpdate(
                setting=setting.name,
                event="completed",
                status="completed",
                completed_slots=total,
                last_slot=total - 1,
                total_slots=total,
                warmup_slots=setting.warmup_slots,
                acquisition_slots=setting.acquisition_slots,
                slot=None,
                records=(),
                moment_results=(),
                retained=None,
            )
        finally:
            self.closed.set()


def _theory_design(acquisition: int = 5) -> dict[str, Any]:
    small = Network(
        instances=(
            coherent_source("src", 0.5),
            homodyne("hd", 0.0),
        ),
        connections=(Connection(("src", "out"), ("hd", "in")),),
        name="small",
    )
    return _network_to_raw(
        small,
        design_id="small-theory",
        observations={
            "targets": [
                {
                    "name": "a",
                    "unit": "raw",
                    "terms": [
                        {"instance": "hd", "port": "out", "offset": 1, "weight": 1.0}
                    ],
                }
            ],
            "start_slot": 0,
            "xingqi": None,
        },
        run_defaults={
            "mode": "theory",
            "warmup_slots": 0,
            "acquisition_slots": acquisition,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )


def test_routes_precede_static_mount() -> None:
    routes = list(app.routes)
    network_paths = {
        "/network/schema",
        "/network/validate",
        "/network/runs",
        "/network/runs/{run_id}",
        "/network/runs/{run_id}/results",
    }
    network_indices: dict[str, int] = {}
    for index, route in enumerate(routes):
        path = getattr(route, "path", None)
        if path in network_paths:
            network_indices.setdefault(path, index)
    assert set(network_indices) == network_paths
    mount_indices = [
        index
        for index, route in enumerate(routes)
        if getattr(route, "path", None) in {"/", ""}
        and type(route).__name__ == "Mount"
        and getattr(route, "name", None) == "static"
    ]
    assert mount_indices
    mount_index = min(mount_indices)
    assert max(network_indices.values()) < mount_index

    response = client.get("/network/schema")
    assert response.status_code == 200
    schema = response.json()
    assert schema["schema"] == "optical_network_v1"
    assert schema["library_version"] == "1"
    assert set(schema["run_modes"]) == {"theory", "sample"}
    assert set(schema["history_policies"]) == {"bounded", "full"}
    devices = schema["catalog"]["devices"]
    assert len(devices) == 12
    assert devices["delay"]["params"]["d"]["type"] == "integer"
    assert schema["limits"]["max_total_slots"] > 0
    assert schema["limits"]["max_page_size"] > 0
    old = client.get("/schema")
    assert old.status_code == 200
    assert set(old.json()) >= {"backends", "ops", "initial", "meters"}


def test_validation_does_not_allocate(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("validation must not allocate physical state")

    monkeypatch.setattr(network_run, "initialize", _boom)
    monkeypatch.setattr(network_run, "initialize_moments", _boom)
    raw = _sample_design()
    response = client.post(
        "/network/validate",
        json={"design": raw, "settings": {"budget_bytes": BIG_BUDGET}},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["can_run"] is True
    assert body["diagnostics"] == []
    assert body["design_id"] == "two-path"
    assert len(body["settings_runs"]) == 1
    run_summary = body["settings_runs"][0]
    assert run_summary["name"] == "default"
    assert run_summary["mode"] == "sample"
    assert run_summary["plan_version"]
    assert run_summary["config_version"]
    assert run_summary["estimate"]["estimated_peak_bytes"] > 0
    assert len(body["execution_order"]) == 1
    assert [event["instance"] for event in body["execution_order"][0]["events"]] == [
        "src",
        "bs",
        "hd",
        "dly",
    ]

    # A saveable draft with a missing wire returns diagnostics instead of 422.
    draft = copy.deepcopy(raw)
    draft["network"]["connections"] = [
        c for c in draft["network"]["connections"] if c["id"] != "w2"
    ]
    draft_resp = client.post("/network/validate", json={"design": draft})
    assert draft_resp.status_code == 200, draft_resp.text
    draft_body = draft_resp.json()
    assert draft_body["can_run"] is False
    diag = draft_body["diagnostics"][0]
    assert set(diag) == {
        "code",
        "message",
        "instance",
        "port",
        "connection_id",
        "path",
        "slot_range",
    }
    assert diag["code"] == "missing_input"
    assert diag["instance"] == "dly" and diag["port"] == "in"

    # Budget and malformed files are also reported as diagnostics.
    over = client.post(
        "/network/validate", json={"design": raw, "settings": {"budget_bytes": 1}}
    )
    assert over.status_code == 200
    over_body = over.json()
    assert over_body["can_run"] is False
    assert over_body["diagnostics"][0]["code"] == "budget_exceeded"
    assert "缩短" in over_body["suggestion"]

    malformed = client.post(
        "/network/validate", json={"design": {"schema": "circuit_v1", "nmode": 1}}
    )
    assert malformed.status_code == 200
    malformed_body = malformed.json()
    assert malformed_body["can_run"] is False
    assert malformed_body["diagnostics"][0]["code"] == "unsupported_schema"


def test_job_runs_frozen_design() -> None:
    raw = _sample_design()
    original = copy.deepcopy(raw)
    body = {
        "design": raw,
        "settings": {"budget_bytes": BIG_BUDGET},
        "validated": True,
        "plan_version": "bogus-from-client",
    }
    response = client.post("/network/runs", json=body)
    assert response.status_code == 202, response.text
    submitted = response.json()
    run_id = submitted["run_id"]
    assert submitted["design_id"] == "two-path"
    assert submitted["revision"] == 0
    assert submitted["plan_version"] != "bogus-from-client"
    assert submitted["plan_version"]
    assert submitted["config_version"]
    assert submitted["settings"][0]["plan_version"] == submitted["plan_version"]

    # Mutating the caller's document after submission cannot change the job.
    raw["network"]["instances"] = [
        inst for inst in raw["network"]["instances"] if inst["id"] != "dly"
    ]
    raw["network"]["connections"] = []

    status = _wait_terminal(run_id)
    assert status["status"] == "completed"
    assert status["mode"] == "sample"
    assert status["completed_slots"] == 8
    assert status["last_slot"] == 7
    assert status["total_slots"] == 8
    assert status["current_setting"] is None
    assert status["error"] is None
    assert len(status["settings"]) == 1
    assert status["settings"][0]["completed_slots"] == 8
    assert status["settings"][0]["last_slot"] == 7
    assert status["settings"][0]["total_slots"] == 8
    assert status["last_committed"]["slot"] == 7
    assert status["resources"]["budget_bytes"] == BIG_BUDGET
    assert status["resources"]["settings"][0]["estimated_peak_bytes"] > 0

    # Repeated GET status is read-only and does not advance or alter results.
    status_again = client.get(f"/network/runs/{run_id}").json()
    assert status_again == status
    results = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "records", "start_slot": 0, "end_slot": 8},
    )
    assert results.status_code == 200, results.text
    first_page = results.json()
    results_again = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "records", "start_slot": 0, "end_slot": 8},
    ).json()
    assert results_again == first_page
    assert first_page["run_id"] == run_id
    assert first_page["identity"]["run_id"] == run_id
    assert first_page["identity"]["design_id"] == "two-path"
    assert first_page["channel"] == "records"
    assert first_page["unit"] == "raw"
    assert first_page["start_slot"] == 0 and first_page["end_slot"] == 8
    items = first_page["items"]
    assert len(items) == 8
    got_records = [
        {
            "instance": item["instance"],
            "port": item["port"],
            "slot": item["slot"],
            "op": item["op"],
            "value": item["value"],
        }
        for item in items
    ]
    # Compare against the direct kernel with the frozen original design.
    plan = compile_network(build_network(parse_design(original)))
    config = RunConfig(
        measurement_mode="sample",
        seed=5,
        repeat=2,
        budget_bytes=BIG_BUDGET,
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="bounded",
    )
    state = initialize(plan, config)
    expected: list[dict[str, Any]] = []
    for _ in range(8):
        step = step_slot(plan, state)
        state = step.state
        for record in step.records:
            key = record.key
            expected.append(
                {
                    "instance": key.instance,
                    "port": key.port,
                    "slot": key.slot,
                    "op": key.op,
                    "value": float(record.value),
                }
            )
    assert got_records == expected
    assert status["fingerprint"] == submitted["fingerprint"]

    released = client.delete(f"/network/runs/{run_id}")
    assert released.status_code == 200
    assert released.json()["released"] is True
    assert released.json()["status"] == "released"
    released_again = client.delete(f"/network/runs/{run_id}")
    assert released_again.status_code == 200
    assert released_again.json()["released"] is True
    gone = client.get(f"/network/runs/{run_id}")
    assert gone.status_code == 404
    assert gone.json()["detail"]["code"] == "run_released"
    gone_results = client.get(f"/network/runs/{run_id}/results")
    assert gone_results.status_code == 404
    assert gone_results.json()["detail"]["code"] == "run_released"


def test_cancel_and_result_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _ControlledRunner(total=5, blocking=True, with_moments=True)
    manager = network_jobs.NetworkJobManager(run_factory=runner)
    monkeypatch.setattr(network_jobs, "manager", manager)
    raw = _sample_design()
    response = client.post("/network/runs", json={"design": raw})
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    assert runner.started.wait(timeout=5.0)
    status = _wait_completed_slots(run_id, 0)
    assert status["status"] in {"queued", "running"}
    assert status["completed_slots"] == 0
    assert status["last_slot"] is None
    assert status["settings"][0]["last_slot"] is None
    assert status["last_committed"] is None

    # First slot commits; results only include committed slots.
    runner.release()
    status = _wait_completed_slots(run_id, 1)
    assert status["completed_slots"] == 1
    assert status["last_slot"] == 0
    partial = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "records", "start_slot": 0, "end_slot": 5},
    ).json()
    assert [item["slot"] for item in partial["items"]] == [0]
    assert partial["next_cursor"] is None
    partial_again = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "records", "start_slot": 0, "end_slot": 5},
    ).json()
    assert partial_again == partial

    # A second job while compute is busy is rejected explicitly.
    busy = client.post("/network/runs", json={"design": raw})
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "run_busy"
    assert busy.json()["detail"]["diagnostics"][0]["code"] == "run_busy"

    # Cancel at the next committed whole-slot boundary.
    cancel = client.delete(f"/network/runs/{run_id}")
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "cancelling"
    assert cancel.json()["released"] is False
    runner.release()
    status = _wait_terminal(run_id)
    assert status["status"] == "cancelled"
    assert status["completed_slots"] == 2
    assert status["last_slot"] == 1
    cancelled_results = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "records", "start_slot": 0, "end_slot": 5},
    ).json()
    assert [item["slot"] for item in cancelled_results["items"]] == [0, 1]
    released = client.delete(f"/network/runs/{run_id}")
    assert released.status_code == 200 and released.json()["released"] is True

    # Cancellation freed compute: a new job with real iteration now completes.
    manager._run_factory = iter_run
    theory_raw = _theory_design(acquisition=5)
    # Use samples for record pagination on a small real network.
    sample_raw = _sample_design()
    rerun = client.post("/network/runs", json={"design": sample_raw})
    assert rerun.status_code == 202, rerun.text
    rerun_id = rerun.json()["run_id"]
    assert rerun_id != run_id
    done = _wait_terminal(rerun_id)
    assert done["status"] == "completed"
    all_items = client.get(
        f"/network/runs/{rerun_id}/results",
        params={"channel": "records", "start_slot": 0, "end_slot": 8},
    ).json()["items"]
    assert len(all_items) == 8
    collected: list[dict[str, Any]] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {
            "channel": "records",
            "start_slot": 1,
            "end_slot": 7,
            "limit": 2,
        }
        if cursor is not None:
            params["cursor"] = cursor
        page = client.get(
            f"/network/runs/{rerun_id}/results", params=params
        ).json()
        pages += 1
        collected.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 3
    assert [item["slot"] for item in collected] == [1, 2, 3, 4, 5, 6]
    assert len({(item["slot"], item["instance"]) for item in collected}) == 6
    assert collected == [item for item in all_items if 1 <= item["slot"] < 7]

    # Theory moments pagination and invalid-query diagnostics via fake runner.
    manager._run_factory = _ControlledRunner(
        total=5, blocking=False, with_moments=True
    )
    theory_raw = _theory_design(acquisition=5)
    theory_post = client.post("/network/runs", json={"design": theory_raw})
    assert theory_post.status_code == 202, theory_post.text
    theory_id = theory_post.json()["run_id"]
    theory_done = _wait_terminal(theory_id)
    assert theory_done["status"] == "completed"
    moments_page = client.get(
        f"/network/runs/{theory_id}/results",
        params={
            "channel": "moments",
            "start_slot": 0,
            "end_slot": 2,
            "limit": 1,
        },
    ).json()
    assert moments_page["unit"] == "raw"
    assert moments_page["target_order"] == {"observations": ["a"]}
    assert moments_page["valid"] is True
    first_item = moments_page["items"][0]
    assert first_item["query"] == "observations"
    assert first_item["valid"] is True
    assert first_item["start_slot"] == 0 and first_item["end_slot"] == 2
    assert moments_page["next_cursor"] is None
    rest = client.get(
        f"/network/runs/{theory_id}/results",
        params={
            "channel": "moments",
            "start_slot": 2,
            "end_slot": 5,
            "limit": 10,
        },
    ).json()
    assert rest["valid"] is False
    second_item = rest["items"][0]
    assert second_item["valid"] is False
    assert second_item["reason"] == "incomplete"
    assert second_item["mean"] is None and second_item["covariance"] is None
    json_text = client.get(
        f"/network/runs/{theory_id}/results",
        params={"channel": "moments", "start_slot": 0, "end_slot": 5},
    ).text
    assert "NaN" not in json_text and "Infinity" not in json_text

    for params in (
        {"channel": "bogus"},
        {"channel": "records", "start_slot": -1},
        {"channel": "records", "start_slot": 3, "end_slot": 3},
        {"channel": "records", "cursor": "not-a-cursor"},
        {"channel": "records", "limit": 0},
        {"channel": "records", "start_slot": "abc"},
        {"channel": "records", "end_slot": "abc"},
        {"channel": "records", "limit": "abc"},
        {"channel": "records", "limit": "1.5"},
        {"channel": "records", "start_slot": "-1"},
    ):
        bad = client.get(f"/network/runs/{theory_id}/results", params=params)
        assert bad.status_code == 422, (params, bad.text)
        detail = bad.json()["detail"]
        assert detail["code"] == "invalid_result_query"
        assert detail["diagnostics"][0]["code"] == "invalid_result_query"


def test_nonfinite_results_are_sanitized() -> None:
    runner = _ControlledRunner(
        total=5, blocking=False, with_moments=True, nonfinite=True
    )
    manager = network_jobs.NetworkJobManager(run_factory=runner)
    jobs_module = network_jobs
    old = jobs_module.manager
    jobs_module.manager = manager
    try:
        theory_raw = _theory_design(acquisition=5)
        response = client.post("/network/runs", json={"design": theory_raw})
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        status = _wait_terminal(run_id)
        assert status["status"] == "completed"
        text = client.get(
            f"/network/runs/{run_id}/results",
            params={"channel": "moments", "start_slot": 0, "end_slot": 5},
        ).text
        assert "NaN" not in text and "Infinity" not in text
        body = client.get(
            f"/network/runs/{run_id}/results",
            params={"channel": "moments", "start_slot": 0, "end_slot": 5},
        ).json()
        item = body["items"][0]
        assert item["valid"] is False
        assert item["reason"] == "non_finite"
        assert item["mean"] is None and item["covariance"] is None
    finally:
        manager.shutdown()
        jobs_module.manager = old


def test_errors_expiry_overbudget_and_switch_design(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unknown run id is distinguishable from released/expired.
    missing = client.get("/network/runs/does-not-exist")
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "run_not_found"

    # Malformed and over-budget submissions return structured 422 details.
    malformed = client.post(
        "/network/runs", json={"design": {"schema": "circuit_v1", "nmode": 1}}
    )
    assert malformed.status_code == 422
    malformed_detail = malformed.json()["detail"]
    assert malformed_detail["code"] == "unsupported_schema"
    assert malformed_detail["diagnostics"][0]["code"] == "unsupported_schema"
    assert "Traceback" not in malformed.text
    assert "E:\\" not in malformed.text and "cvsim\\" not in malformed.text

    raw = _sample_design()
    over = client.post(
        "/network/runs", json={"design": raw, "settings": {"budget_bytes": 1}}
    )
    assert over.status_code == 422
    over_detail = over.json()["detail"]
    assert over_detail["code"] == "budget_exceeded"
    assert over_detail["details"]["budget_bytes"] == 1
    assert "缩短" in over_detail["suggestion"]
    assert client.get("/network/runs").status_code in {404, 405}

    # Completed jobs do not hold the compute slot: switch to a new design.
    first = client.post("/network/runs", json={"design": raw})
    assert first.status_code == 202
    first_id = first.json()["run_id"]
    first_done = _wait_terminal(first_id)
    assert first_done["status"] == "completed"
    other = copy.deepcopy(raw)
    other["design_id"] = "two-path-other"
    other["revision"] = 7
    other["network"]["instances"] = [
        inst for inst in other["network"]["instances"] if inst["id"] != "dly"
    ]
    other["network"]["instances"].append(
        {
            "id": "dly",
            "kind": "delay",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"d": 1},
        }
    )
    second = client.post("/network/runs", json={"design": other})
    assert second.status_code == 202, second.text
    second_id = second.json()["run_id"]
    second_done = _wait_terminal(second_id)
    assert second_done["status"] == "completed"
    assert second_done["design_id"] == "two-path-other"
    assert second_done["revision"] == 7
    assert second_done["fingerprint"] != first_done["fingerprint"]
    assert second_done["plan_version"] != first_done["plan_version"]
    first_page = client.get(
        f"/network/runs/{first_id}/results", params={"channel": "records"}
    ).json()
    second_page = client.get(
        f"/network/runs/{second_id}/results", params={"channel": "records"}
    ).json()
    assert first_page["identity"]["run_id"] == first_id
    assert second_page["identity"]["run_id"] == second_id
    assert first_page["items"] != second_page["items"]

    # Expiry reaps terminal jobs and reports a distinct code.  A controllable
    # clock keeps the pre-expiry read deterministic (polling cannot outrun a
    # 0.01 s wall-clock TTL); production TTLs stay untouched.
    now = [100.0]
    short = network_jobs.NetworkJobManager(
        ttl_seconds=0.01, clock=lambda: now[0]
    )
    monkeypatch.setattr(network_jobs, "manager", short)
    try:
        post = client.post(
            "/network/runs",
            json={"design": _theory_design(acquisition=1)},
        )
        assert post.status_code == 202, post.text
        run_id = post.json()["run_id"]
        assert _wait_terminal(run_id)["status"] == "completed"
        # Before the expiry instant the result remains readable.
        readable = client.get(f"/network/runs/{run_id}")
        assert readable.status_code == 200
        assert readable.json()["status"] == "completed"
        now[0] += 0.05
        expired = client.get(f"/network/runs/{run_id}")
        assert expired.status_code == 404
        assert expired.json()["detail"]["code"] == "run_expired"
        expired_delete = client.delete(f"/network/runs/{run_id}")
        assert expired_delete.status_code == 404
        assert expired_delete.json()["detail"]["code"] == "run_expired"
    finally:
        short.shutdown()


def test_manager_submit_freezes_design_immediately() -> None:
    runner = _ControlledRunner(total=5, blocking=False)
    manager = network_jobs.NetworkJobManager(run_factory=runner)
    try:
        raw = _sample_design()
        submitted = manager.submit(raw, {"budget_bytes": BIG_BUDGET})
        # Mutate the original nested document right after submit returns.
        raw["network"]["instances"] = []
        raw["network"]["connections"] = []
        raw["run_defaults"]["acquisition_slots"] = 1
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snapshot = manager.get(submitted["run_id"])
            if snapshot["status"] == "completed":
                break
            time.sleep(0.005)
        snapshot = manager.get(submitted["run_id"])
        assert snapshot["status"] == "completed"
        assert snapshot["total_slots"] == 5
        assert snapshot["completed_slots"] == 5
    finally:
        manager.shutdown()

class _PagedMomentsRunner:
    """Runner that appends an earlier moment window during finalize."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()

    @staticmethod
    def _moment(start: int) -> dict[str, Any]:
        return {
            "query": "observations",
            "start_slot": start,
            "end_slot": start + 1,
            "target_names": ["a"],
            "mean": [0.5],
            "covariance": [[1.0]],
            "valid": True,
            "reason": None,
        }

    def __call__(self, prepared: network_run.PreparedRun):
        setting = prepared.setting_runs[0]
        total = prepared.total_slots
        yield RunUpdate(
            setting=setting.name, event="started", status="running",
            completed_slots=0, last_slot=None, total_slots=total,
            warmup_slots=0, acquisition_slots=total, slot=None,
            records=(), moment_results=(), retained=None,
        )
        self.started.set()
        for slot, starts in ((0, (5, 6)), (1, (7,))):
            yield RunUpdate(
                setting=setting.name, event="slot", status="running",
                completed_slots=slot + 1, last_slot=slot, total_slots=total,
                warmup_slots=0, acquisition_slots=total, slot=slot,
                records=(), moment_results=tuple(self._moment(s) for s in starts),
                retained=None,
            )
        if not self.release.wait(timeout=10.0):
            return
        yield RunUpdate(
            setting=setting.name, event="finalized", status="running",
            completed_slots=2, last_slot=1, total_slots=total,
            warmup_slots=0, acquisition_slots=total, slot=None,
            records=(), moment_results=tuple(self._moment(s) for s in (3, 8)),
            retained=None,
        )
        yield RunUpdate(
            setting=setting.name, event="completed", status="completed",
            completed_slots=2, last_slot=1, total_slots=total,
            warmup_slots=0, acquisition_slots=total, slot=None,
            records=(), moment_results=(), retained=None,
        )


def test_theory_not_started_window_visible_in_default_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = _theory_design(acquisition=1)
    raw["observations"]["start_slot"] = 1
    response = client.post("/network/runs", json={"design": raw})
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    status = _wait_terminal(run_id)
    assert status["status"] == "completed"

    page = client.get(f"/network/runs/{run_id}/results")
    assert page.status_code == 200, page.text
    body = page.json()
    assert body["channel"] == "moments"
    assert body["start_slot"] == 0 and body["end_slot"] == 1
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["reason"] == "not_started"
    assert item["valid"] is False
    assert item["start_slot"] == 1 and item["end_slot"] == 3
    assert item["mean"] is None and item["covariance"] is None
    frontend = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "moments", "start_slot": "0", "end_slot": "1", "limit": "500"},
    )
    assert frontend.status_code == 200
    assert frontend.json()["items"] == body["items"]


def test_moments_cursor_survives_mid_list_finalize_append(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _PagedMomentsRunner()
    manager = network_jobs.NetworkJobManager(run_factory=runner)
    monkeypatch.setattr(network_jobs, "manager", manager)
    raw = _theory_design(acquisition=10)
    response = client.post("/network/runs", json={"design": raw})
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    assert runner.started.wait(timeout=5.0)
    _wait_completed_slots(run_id, 2)

    first = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "moments", "start_slot": 0, "end_slot": 10, "limit": 2},
    ).json()
    assert [item["start_slot"] for item in first["items"]] == [5, 6]
    assert all("_seq" not in item for item in first["items"])
    assert first["total_items"] == 3
    assert first["next_cursor"]

    runner.release.set()
    assert _wait_terminal(run_id)["status"] == "completed"
    second = client.get(
        f"/network/runs/{run_id}/results",
        params={
            "channel": "moments",
            "start_slot": 0,
            "end_slot": 10,
            "limit": 10,
            "cursor": first["next_cursor"],
        },
    ).json()
    assert [item["start_slot"] for item in second["items"]] == [7, 3, 8]
    assert second["total_items"] == 5
    assert second["next_cursor"] is None
    assert all("_seq" not in item for item in second["items"])
    combined = [item["start_slot"] for item in first["items"] + second["items"]]
    assert combined == [5, 6, 7, 3, 8]
    assert len(combined) == len(set(combined))


def test_worker_stored_limit_is_structured_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(network_jobs, "MAX_STORED_ITEMS", 1)
    raw = _sample_design()
    response = client.post("/network/runs", json={"design": raw})
    assert response.status_code == 202, response.text
    status = _wait_terminal(response.json()["run_id"])
    assert status["status"] == "failed"
    assert status["error"]["code"] == "scale_limit"
    assert status["error"]["diagnostics"][0]["code"] == "scale_limit"


def test_huge_numeric_input_is_structured_validation_error() -> None:
    raw = _sample_design()
    raw["network"]["instances"][0]["params"]["alpha"] = [10**400, 0]
    validate = client.post("/network/validate", json={"design": raw})
    assert validate.status_code == 200, validate.text
    body = validate.json()
    assert body["can_run"] is False
    assert body["diagnostics"][0]["code"] == "invalid_parameter_value"
    assert "network.instances[0].params.alpha[0]" in body["diagnostics"][0]["path"]

    run = client.post("/network/runs", json={"design": raw})
    assert run.status_code == 422, run.text
    detail = run.json()["detail"]
    assert detail["code"] == "invalid_parameter_value"
    assert detail["diagnostics"][0]["code"] == "invalid_parameter_value"


def test_negative_seed_rejected_at_file_and_settings_layers() -> None:
    raw = _sample_design()
    raw["run_defaults"]["seed"] = -1
    validate = client.post("/network/validate", json={"design": raw})
    assert validate.status_code == 200, validate.text
    body = validate.json()
    assert body["can_run"] is False
    assert body["diagnostics"][0]["code"] == "invalid_parameter_value"
    assert body["diagnostics"][0]["path"] == "run_defaults.seed"

    run = client.post("/network/runs", json={"design": raw})
    assert run.status_code == 422, run.text

    raw["run_defaults"]["seed"] = 0
    run = client.post(
        "/network/runs",
        json={"design": raw, "settings": {"seed": -1}},
    )
    assert run.status_code == 422, run.text
    detail = run.json()["detail"]
    assert detail["code"] == "invalid_settings"
    assert detail["diagnostics"][0]["path"] == "settings.seed"


def test_moments_results_expose_configured_target_units() -> None:
    raw = _theory_design(acquisition=2)
    raw["observations"]["targets"][0]["unit"] = "mV"
    response = client.post("/network/runs", json={"design": raw})
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    status = _wait_terminal(run_id)
    assert status["status"] == "completed", status
    results = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "moments", "start_slot": 0, "end_slot": 2},
    ).json()
    assert results["target_units"] == {"observations": {"a": "mV"}}
