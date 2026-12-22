"""P8 E1 API support: create v2 signal projects and expose public control timeline."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cvsim.lab import network_jobs
from cvsim.lab.compute_gate import ComputeGate
from cvsim.lab.experiment_commands import (
    configure_default_service,
    reset_default_service,
)
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.server import app

client = TestClient(app)
P8 = Path(__file__).resolve().parent / "fixtures" / "p8"


def _doc() -> dict[str, Any]:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    doc["project"]["run_defaults"]["acquisition_slots"] = 4
    doc["engineering"]["storage"] = {"retain_waveforms": False, "history": "windowed"}
    return doc


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    reset_default_service()
    store = ExperimentStore(tmp_path / "experiments.db")
    gate = ComputeGate()
    service = configure_default_service(store=store, gate=gate)
    fresh = network_jobs.NetworkJobManager(compute_gate=gate)
    monkeypatch.setattr(network_jobs, "manager", fresh)
    yield {"store": store, "service": service, "gate": gate}
    fresh.shutdown()
    reset_default_service()


def _settings() -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "full",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }


def _step(exp_id: str, command_id: str, branch: dict[str, Any]) -> dict[str, Any]:
    return client.post(
        f"/network/experiments/{exp_id}/branches/main/commands",
        json={
            "command_id": command_id,
            "op": "step_slot",
            "expected_head": {
                "commit_id": branch.get("commit_id"),
                "version": branch.get("version", 0),
                "cursor": branch["status"]["cursor"],
            },
        },
    )


def test_create_with_signal_graph_exposes_public_timeline(env: dict[str, Any]) -> None:
    doc = _doc()
    created = client.post(
        "/network/experiments",
        json={
            "experiment_id": "sig-e1",
            "design": doc["project"],
            "settings": _settings(),
            "engineering": doc["engineering"],
            "signal_graph": doc["signal_graph"],
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    plan = body["metadata"]["engineering"]["signal_plan"]
    assert plan["window_control_bindings"], "signal graph must compile control bindings"
    capabilities = body["metadata"]["engineering"]["signal_capabilities"]
    assert capabilities["engineering_window_control"]["available"] is True
    branch = body["branches"][0]
    assert branch["status"]["phase"] != "unavailable"

    for index in range(4):
        detail = client.get("/network/experiments/sig-e1").json()
        branch = detail["branches"][0]
        if branch["status"]["completed_slots"] >= 3:
            break
        resp = _step("sig-e1", f"s{index}", branch)
        assert resp.status_code in (200, 202), resp.text
    detail = client.get("/network/experiments/sig-e1").json()
    branch = detail["branches"][0]
    assert branch["status"]["completed_slots"] >= 3
    engineering = branch["status"]["engineering"]
    # Existing count keys stay intact; detailed timeline fields are additive.
    assert isinstance(engineering["pending_controls"], int)
    assert isinstance(engineering["pending_delivery"], int)
    assert engineering["control_log"]
    kinds = [item.get("kind") for item in engineering["control_log"]]
    assert "window_control_scheduled" in kinds
    applied = engineering["applied_controls"]
    assert applied, "slot 0 window (43 ns) must apply at slot 2"
    first = applied[0]
    assert first["target_instance"] == "pm1" and first["target_param"] == "theta"
    assert first["target_slot"] == 2
    assert first["value"] == pytest.approx(2.0 * first["source_value"] + 0.1, abs=1e-12)
    assert engineering["frozen_slot_inputs"]["phase_increments"]["pm1.theta"] == pytest.approx(
        first["value"], abs=1e-12
    )
    assert "hidden" not in json.dumps(engineering["control_log"])
    # Public window rows remain available from the normal results route.
    rows = client.get(
        "/network/experiments/sig-e1/branches/main/results?kind=window&limit=100"
    ).json()["rows"]
    assert any(row["payload"]["detector"] == "hd1" for row in rows)


def test_create_with_start_processes_preview_and_step(env: dict[str, Any]) -> None:
    doc = copy.deepcopy(_doc())
    processes = {
        "schema": "process_spec_v1",
        "seed": 0,
        "processes": [{"id": "lo_fixed", "kind": "fixed", "value": 0.5}],
        "bindings": [
            {
                "instance": "lo",
                "event_kind": "lo_source",
                "param": "phase",
                "terms": [{"process": "lo_fixed", "weight": 1.0}],
            }
        ],
    }
    preview = client.post(
        "/network/projects/validate",
        json={"project": doc, "settings": _settings()},
    )
    assert preview.status_code == 200, preview.text
    summary = preview.json()
    assert summary["can_run"] is True, summary.get("error")
    created = client.post(
        "/network/experiments",
        json={
            "experiment_id": "sig-proc",
            "project": doc,
            "settings": _settings(),
            "start": {"processes": processes},
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["metadata"]["start"]["processes"] == processes
    assert (
        body["metadata"]["engineering"]["signal_plan"]["fingerprint"]
        == summary["engineering"]["signal_plan"]["fingerprint"]
    )
    detail = client.get("/network/experiments/sig-proc").json()
    branch = detail["branches"][0]
    for index in range(4):
        detail = client.get("/network/experiments/sig-proc").json()
        branch = detail["branches"][0]
        if branch["status"]["completed_slots"] >= 1:
            break
        resp = _step("sig-proc", f"p{index}", branch)
        assert resp.status_code in (200, 202), resp.text
    detail = client.get("/network/experiments/sig-proc").json()
    branch = detail["branches"][0]
    assert branch["status"]["completed_slots"] >= 1
    frozen = branch["status"]["engineering"]["frozen_slot_inputs"]
    assert frozen["lo_phases"]["hd1"] == pytest.approx(0.5, abs=1e-12)
    assert frozen["lo_phases"]["hd2"] == pytest.approx(0.5, abs=1e-12)


def test_signal_project_preview_rejects_mode_mismatch_and_unknown_model(
    env: dict[str, Any],
) -> None:
    doc = copy.deepcopy(_doc())
    for device in doc["signal_graph"]["devices"]:
        if device["id"] == "lo":
            device["params"]["mode_identity"] = "fourier_mode"
    preview = client.post(
        "/network/projects/validate",
        json={"project": doc, "settings": _settings()},
    )
    assert preview.status_code == 200, preview.text
    summary = preview.json()
    assert summary["can_run"] is False
    error = summary["error"]
    assert error["code"] == "mode_mismatch"
    diag = summary["diagnostics"][0]
    assert diag["port"] == "mix.lo"
    assert diag["missing_conditions"] == ["applicable_mismatch_model"]
    assert any("时间模不匹配" in item for item in diag["details"]["checks"])
    created = client.post(
        "/network/experiments",
        json={
            "experiment_id": "sig-mode-bad",
            "project": doc,
            "settings": _settings(),
        },
    )
    assert created.status_code == 422
    detail = created.json()["detail"]
    assert detail["code"] == "mode_mismatch"
    assert detail["details"]["port"] == "mix.lo"

    # Confirmed synonyms with consistent physical metadata are accepted.
    good = copy.deepcopy(_doc())
    for device in good["signal_graph"]["devices"]:
        if device["id"] == "lo":
            device["params"]["mode_identity"] = "rectangular"
            device["port_metadata"] = {"out": {"basis": "slot_rect"}}
        elif device["id"] == "mix":
            device["port_metadata"] = {"lo": {"basis": "slot_rect"}}
    preview_good = client.post(
        "/network/projects/validate",
        json={"project": good, "settings": _settings()},
    )
    assert preview_good.status_code == 200, preview_good.text
    assert preview_good.json()["can_run"] is True, preview_good.json().get("error")

    # A different time width is rejected before run and reports the port.
    bad_width = copy.deepcopy(good)
    for device in bad_width["signal_graph"]["devices"]:
        if device["id"] == "mix":
            device["port_metadata"]["lo"]["width_s"] = 20e-9
    preview_width = client.post(
        "/network/projects/validate",
        json={"project": bad_width, "settings": _settings()},
    )
    assert preview_width.status_code == 200, preview_width.text
    width_summary = preview_width.json()
    assert width_summary["can_run"] is False
    assert width_summary["error"]["code"] == "mode_mismatch"
    assert width_summary["diagnostics"][0]["port"] == "mix.lo"
    assert any(
        "时间模宽度不匹配" in item
        for item in width_summary["diagnostics"][0]["details"]["checks"]
    )


def test_create_from_engineering_project_v2_document(env: dict[str, Any]) -> None:
    doc = copy.deepcopy(_doc())
    created = client.post(
        "/network/experiments",
        json={
            "experiment_id": "sig-v2-doc",
            "project": doc,
            "settings": _settings(),
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["metadata"]["engineering"]["signal_plan"]["window_control_bindings"]
    # Providing signal_graph without engineering is rejected, not dropped.
    bad = client.post(
        "/network/experiments",
        json={
            "experiment_id": "sig-bad",
            "design": doc["project"],
            "settings": _settings(),
            "signal_graph": doc["signal_graph"],
        },
    )
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "missing_field"


def _set_port_basis(doc: dict[str, Any], device_id: str, port: str, basis: str) -> None:
    for device in doc["signal_graph"]["devices"]:
        if device["id"] == device_id:
            device.setdefault("port_metadata", {}).setdefault(port, {})["basis"] = basis
            return
    raise AssertionError(f"missing device {device_id}")


def _first_hd1_readout(doc: dict[str, Any]) -> float:
    from cvsim.lab.engineering_run import prepare_engineering_run
    from cvsim.lab.experiment_session import advance, open_session

    run = prepare_engineering_run(doc, _settings())
    session = open_session(run)
    for _ in range(8):
        transition = advance(session)
        session = transition.session
        for record in transition.records:
            if record.get("op") == "homodyne" and record.get("instance") == "hd1":
                return float(record["value"])
    raise AssertionError("hd1 produced no readout")


def test_p82_mixer_signal_lo_match(env: dict[str, Any]) -> None:
    import copy as _copy

    from cvsim.lab.engineering_run import prepare_engineering_run
    from cvsim.tdm.reference_field import ReferenceFieldError

    cases = [
        ("slot_rect", "slot_rect", "slot_rect", True),
        ("fourier_mode", "fourier_mode", "slot_rect", False),
        ("slot_rect", "slot_rect", "fourier_mode", False),
        ("slot_rect", "rectangular", "slot_rect", True),
        ("rectangular", "slot_rect", "slot_rect", True),
    ]
    control_reading: float | None = None
    for index, (lo_out, mix_lo, mix_signal, allowed) in enumerate(cases):
        doc = _copy.deepcopy(_doc())
        _set_port_basis(doc, "lo", "out", lo_out)
        _set_port_basis(doc, "mix", "lo", mix_lo)
        _set_port_basis(doc, "mix", "signal", mix_signal)
        preview = client.post(
            "/network/projects/validate",
            json={"project": doc, "settings": _settings()},
        )
        assert preview.status_code == 200, preview.text
        summary = preview.json()
        created = client.post(
            "/network/experiments",
            json={
                "experiment_id": f"p82-mix-{index}",
                "project": doc,
                "settings": _settings(),
            },
        )
        if allowed:
            assert summary["can_run"] is True, summary.get("error")
            assert created.status_code == 201, created.text
            reading = _first_hd1_readout(doc)
            if control_reading is None:
                control_reading = reading
            assert reading == pytest.approx(control_reading, abs=1e-12)
            continue
        assert summary["can_run"] is False
        error = summary["error"]
        assert error["code"] == "mode_mismatch"
        diag = summary["diagnostics"][0]
        assert diag["port"] == "mix.signal"
        assert diag["missing_conditions"] == ["applicable_mismatch_model"]
        assert any("时间模不匹配" in item for item in diag["details"]["checks"])
        assert created.status_code == 422, created.text
        assert created.json()["detail"]["code"] == "mode_mismatch"
        with pytest.raises(ReferenceFieldError) as exc:
            prepare_engineering_run(doc, _settings())
        assert exc.value.code == "mode_mismatch"
        assert exc.value.details["port"] == "mix.signal"

    # Physical metadata mismatches on the signal port are rejected before run.
    metadata_cases = [
        {"width_s": 20e-9},
        {"basis_version": "temporal_basis_v2"},
        {"wavelength_m": 850e-9},
    ]
    for meta in metadata_cases:
        doc = _copy.deepcopy(_doc())
        for device in doc["signal_graph"]["devices"]:
            if device["id"] == "mix":
                device.setdefault("port_metadata", {}).setdefault("signal", {}).update(meta)
        preview = client.post(
            "/network/projects/validate",
            json={"project": doc, "settings": _settings()},
        )
        summary = preview.json()
        assert summary["can_run"] is False, meta
        assert summary["error"]["code"] == "mode_mismatch"
        assert summary["diagnostics"][0]["port"] == "mix.signal"

    pol_doc = _copy.deepcopy(_doc())
    for device in pol_doc["signal_graph"]["devices"]:
        if device["id"] == "lo":
            device.setdefault("port_metadata", {}).setdefault("out", {})[
                "polarization"
            ] = "H"
        elif device["id"] == "mix":
            device.setdefault("port_metadata", {}).setdefault("lo", {})[
                "polarization"
            ] = "V"
    preview = client.post(
        "/network/projects/validate",
        json={"project": pol_doc, "settings": _settings()},
    )
    summary = preview.json()
    assert summary["can_run"] is False
    assert summary["error"]["code"] == "mode_mismatch"
    diag_text = json.dumps(summary["diagnostics"][0], ensure_ascii=False)
    assert "偏振" in diag_text or "polarization" in diag_text


def test_p82_explicit_850nm_project_and_binding_port_validation() -> None:
    doc = _doc()
    for device in doc["signal_graph"]["devices"]:
        if device["id"] == "lo":
            device["port_metadata"] = {
                "out": {"wavelength_m": 850e-9, "polarization": "H"}
            }
        elif device["id"] == "mix":
            device["port_metadata"] = {
                "lo": {"wavelength_m": 850e-9, "polarization": "H"},
                "signal": {"wavelength_m": 850e-9, "polarization": "H"},
            }
    preview = client.post(
        "/network/projects/validate",
        json={"project": doc, "settings": _settings()},
    )
    assert preview.status_code == 200, preview.text
    summary = preview.json()
    assert summary["can_run"] is True, summary.get("error")
    receiver = summary["signal_plan"]["lo"]["reference"]["receivers"]["hd1"]
    assert receiver["signal"]["wavelength_m"] == pytest.approx(850e-9)
    assert receiver["signal"]["polarization"] == "H"

    conflict = copy.deepcopy(doc)
    for device in conflict["signal_graph"]["devices"]:
        if device["id"] == "mix":
            device["port_metadata"]["signal"]["wavelength_m"] = 1.55e-6
    bad_signal = client.post(
        "/network/projects/validate",
        json={"project": conflict, "settings": _settings()},
    )
    bad_summary = bad_signal.json()
    assert bad_summary["can_run"] is False
    assert bad_summary["error"]["code"] == "mode_mismatch"
    assert bad_summary["diagnostics"][0]["port"] == "mix.signal"

    bad_bind = copy.deepcopy(doc)
    bad_bind["signal_graph"]["bindings"][0]["physical_port"] = "out"
    bad_bind_response = client.post(
        "/network/projects/validate",
        json={"project": bad_bind, "settings": _settings()},
    )
    bind_summary = bad_bind_response.json()
    assert bind_summary["can_run"] is False
    assert bind_summary["error"]["code"] == "invalid_physical_binding"
