"""P4A A4 tests: project validation/run routes over the P3 job manager."""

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
from cvsim.lab.network_run import RunUpdate
from cvsim.lab.server import app
from cvsim.tdm.project_io import definition_hash

client = TestClient(app)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _fresh_manager(monkeypatch: pytest.MonkeyPatch):
    fresh = network_jobs.NetworkJobManager()
    monkeypatch.setattr(network_jobs, "manager", fresh)
    yield fresh
    fresh.shutdown()


def _leaf(ident: str, kind: str, params: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": ident,
        "kind": kind,
        "version": 1,
        "basis": "discrete_orthogonal",
        "params": params,
    }


def _port(name: str, direction: str, endpoint: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "direction": direction,
        "signal": "optical",
        "basis": "discrete_orthogonal",
        "unit": "raw",
        "endpoint": endpoint,
    }


def _loop_project() -> dict[str, Any]:
    definition: dict[str, Any] = {
        "definition_id": "loop_pkg",
        "version": 1,
        "instances": [
            _leaf("bs", "beamsplitter", {"theta": -math.pi / 4, "phi": 0.0}),
            _leaf("dly", "delay", {"d": 3}),
        ],
        "connections": [
            {"id": "loop_delay", "source": ["bs", "out1"], "target": ["dly", "in"]},
            {"id": "loop_back", "source": ["dly", "out"], "target": ["bs", "in1"]},
        ],
        "ports": [
            _port("in", "in", ["bs", "in0"]),
            _port("out", "out", ["bs", "out0"]),
        ],
        "parameters": [
            {
                "name": "theta",
                "type": "real",
                "unit": "rad",
                "domain": {"kind": "finite"},
                "target": {"path": ["bs"], "field": "theta"},
            },
            {
                "name": "delay_slots",
                "type": "integer",
                "unit": "slots",
                "domain": {"kind": "finite"},
                "target": {"path": ["dly"], "field": "d"},
            },
        ],
        "models": ["per_device", "mzi_equivalent"],
    }
    definition["content_hash"] = definition_hash(definition)
    base = _fixture("two_path_v1.json")
    return {
        "schema": "optical_network_v2",
        "design_id": "project-api",
        "revision": 2,
        "library_version": "1",
        "network": {
            "clock_period_s": base["network"]["clock_period_s"],
            "bases": base["network"]["bases"],
            "instances": [
                _leaf("src", "coherent", {"alpha": [0.7, 0.0]}),
                {
                    "id": "pkg",
                    "kind": "component",
                    "definition_id": "loop_pkg",
                    "definition_version": 1,
                    "basis": "discrete_orthogonal",
                    "params": {"theta": -math.pi / 4, "delay_slots": 3},
                    "physical_map": {"bs": "bs", "dly": "dly"},
                },
                _leaf("hd", "homodyne", {"phi": 0.0}),
            ],
            "connections": [
                {"id": "w0", "source": ["src", "out"], "target": ["pkg", "in"]},
                {"id": "w1", "source": ["pkg", "out"], "target": ["hd", "in"]},
            ],
            "external_ports": [],
        },
        "definitions": [definition],
        "layout": {
            "title": "project-api",
            "nodes": {
                "src": {"name": "src", "x": 0, "y": 0},
                "pkg": {"name": "pkg", "x": 100, "y": 0},
                "hd": {"name": "hd", "x": 200, "y": 0},
            },
            "view": {"x": 0, "y": 0, "zoom": 1},
            "wires": {},
        },
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": {
            **base["run_defaults"],
            "mode": "sample",
            "history": "bounded",
            "acquisition_slots": 4,
            "seed": 4,
        },
    }


def _settings() -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "bounded",
        "seed": 4,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
    }


def _wait_terminal(run_id: str, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/network/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        if body["status"] in {"completed", "failed", "cancelled"}:
            return body
        time.sleep(0.01)
    raise AssertionError(f"run {run_id} did not finish")


def test_project_validate_returns_expansion_sources_models_and_diagnostics() -> None:
    response = client.post(
        "/network/projects/validate",
        json={"project": _loop_project(), "settings": _settings()},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["can_run"] is True
    assert body["project_schema"] == "optical_network_v2"
    assert body["expansion"]["expanded_instances"] == 4
    assert body["project"]["event_sources"]["bs"]["path"] == ["pkg", "bs"]
    assert body["project"]["model_choices"]["pkg"]["actual_model"] == "per_device"
    assert body["project"]["model_choices"]["pkg"]["requested_model"] == "per_device"
    assert body["project"]["diagnostics"] == []
    order = body["project"]["execution_order"]
    assert any(
        item["event_key"] == "bs" and item["source"]["original_leaf_id"] == "bs"
        for item in order
    )
    deps = [
        item
        for item in body["port_dependencies"]
        if item["instance_path"] == "pkg"
    ]
    assert sorted(path["delay_slots"] for path in deps[0]["paths"]) == [0, 3]
    assert body["project_identity"] == body["project"]["identity"]

    # Overrides change the prepared identity and parameter provenance.
    overridden = client.post(
        "/network/projects/validate",
        json={
            "project": _loop_project(),
            "settings": _settings(),
            "overrides": {"pkg": {"delay_slots": 5}},
        },
    ).json()
    assert overridden["can_run"] is True
    assert overridden["project_identity"] != body["project_identity"]
    assert overridden["fingerprint"] != body["fingerprint"]
    delay_source = next(
        item
        for item in overridden["parameter_sources"]
        if item["physical_id"] == "dly" and item["field"] == "d"
    )
    assert delay_source["value"] == 5


def test_project_validate_reports_structured_errors() -> None:
    draft = _loop_project()
    draft["network"]["instances"][1]["params"] = {}
    response = client.post(
        "/network/projects/validate",
        json={"project": draft, "settings": _settings()},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["can_run"] is False
    assert body["error"]["code"] == "unbound_parameters"
    assert body["diagnostics"]
    assert any(
        item.get("path", "").endswith("params.theta") for item in body["diagnostics"]
    )

    bad = _loop_project()
    bad["unexpected"] = 1
    invalid = client.post(
        "/network/projects/validate",
        json={"project": bad, "settings": _settings()},
    ).json()
    assert invalid["can_run"] is False
    assert invalid["error"]["code"] == "unsupported_field"
    assert invalid["error"]["diagnostics"][0]["path"] == "unexpected"

    unsupported = client.post(
        "/network/projects/validate",
        json={
            "project": _loop_project(),
            "settings": _settings(),
            "model_choices": {"pkg": "mzi_equivalent"},
        },
    ).json()
    assert unsupported["can_run"] is False
    assert unsupported["error"]["code"] == "model_unavailable"
    assert unsupported["error"]["details"]["reason"] == "topology_mismatch"

    fallback = client.post(
        "/network/projects/validate",
        json={
            "project": _loop_project(),
            "settings": _settings(),
            "model_choices": {
                "pkg": {"model": "mzi_equivalent", "allow_fallback": True}
            },
        },
    ).json()
    assert fallback["can_run"] is True
    assert fallback["project"]["model_choices"]["pkg"]["fallback"] is True
    assert fallback["project"]["model_choices"]["pkg"]["requested_model"] == "mzi_equivalent"


def test_project_run_uses_job_manager_and_results_pagination() -> None:
    submitted = client.post(
        "/network/projects/runs",
        json={"project": _loop_project(), "settings": _settings()},
    )
    assert submitted.status_code == 202, submitted.text
    snapshot = submitted.json()
    assert snapshot["project"]["event_sources"]["hd"]["physical_id"] == "hd"
    assert snapshot["project"]["identity"]
    run_id = snapshot["run_id"]
    final = _wait_terminal(run_id)
    assert final["status"] == "completed", final
    assert final["project"]["identity"] == snapshot["project"]["identity"]
    results = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "records", "limit": 3},
    )
    assert results.status_code == 200, results.text
    page = results.json()
    assert page["project"]["identity"] == snapshot["project"]["identity"]
    assert len(page["items"]) == 3
    assert page["next_cursor"] is not None
    next_page = client.get(
        f"/network/runs/{run_id}/results",
        params={"channel": "records", "limit": 100, "cursor": page["next_cursor"]},
    ).json()
    assert all(item["instance"] == "hd" for item in page["items"] + next_page["items"])
    assert next_page["total_items"] == 4
    # Releasing returns a tombstone on subsequent lookups.
    released = client.delete(f"/network/runs/{run_id}")
    assert released.status_code == 200
    assert released.json()["released"] is True
    gone = client.get(f"/network/runs/{run_id}")
    assert gone.status_code == 404
    assert gone.json()["detail"]["code"] == "run_released"

    # Invalid project runs fail before entering the job manager.
    draft = _loop_project()
    draft["network"]["instances"][1]["params"] = {}
    bad = client.post(
        "/network/projects/runs", json={"project": draft, "settings": _settings()}
    )
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "unbound_parameters"

    # Explicit unavailable model is rejected with details.
    rejected = client.post(
        "/network/projects/runs",
        json={
            "project": _loop_project(),
            "settings": _settings(),
            "model_choices": {"pkg": "mzi_equivalent"},
        },
    )
    assert rejected.status_code == 422
    assert rejected.json()["detail"]["code"] == "model_unavailable"


class _BlockingRunner:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.allow = threading.Event()
        self.closed = threading.Event()

    def __call__(self, prepared):
        setting = prepared.setting_runs[0]
        total = setting.total_slots

        def make(slot: int | None, event: str) -> RunUpdate:
            return RunUpdate(
                setting=setting.name,
                event=event,
                status="running",
                completed_slots=0 if event == "started" else (slot or 0) + 1,
                last_slot=slot,
                total_slots=total,
                warmup_slots=setting.warmup_slots,
                acquisition_slots=setting.acquisition_slots,
                slot=slot,
                records=(),
                moment_results=(),
                retained=None,
            )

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
                if not self.allow.wait(timeout=10.0):
                    return
                self.allow.clear()
                yield make(slot, "slot")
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


def test_project_run_single_active_job_busy_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _BlockingRunner()
    blocked = network_jobs.NetworkJobManager(run_factory=runner)
    monkeypatch.setattr(network_jobs, "manager", blocked)
    try:
        first = client.post(
            "/network/projects/runs",
            json={"project": _loop_project(), "settings": _settings()},
        )
        assert first.status_code == 202
        run_id = first.json()["run_id"]
        assert runner.started.wait(timeout=5.0)
        second = client.post(
            "/network/projects/runs",
            json={"project": _loop_project(), "settings": _settings()},
        )
        assert second.status_code == 409
        assert second.json()["detail"]["code"] == "run_busy"
        cancelled = client.delete(f"/network/runs/{run_id}")
        assert cancelled.status_code == 200
        assert cancelled.json()["cancel_requested"] is True
        runner.allow.set()
        final = _wait_terminal(run_id)
        assert final["status"] == "cancelled"
    finally:
        blocked.shutdown()
