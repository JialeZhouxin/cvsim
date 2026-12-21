"""C1 API tests: engineering validate/create, public rows and fixed-bound export."""

from __future__ import annotations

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
from cvsim.lab.experiment_export import export_checksum
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.server import app

client = TestClient(app)
P5 = Path(__file__).resolve().parent / "fixtures" / "p5"


def _doc() -> dict[str, Any]:
    return json.loads((P5 / "receiver.json").read_text(encoding="utf-8"))


def _engineering(**overrides: Any) -> dict[str, Any]:
    doc = _doc()
    eng = doc["engineering"]
    eng["storage"] = {"retain_waveforms": True, "history": "windowed"}
    eng.update(overrides)
    return eng


def _project() -> dict[str, Any]:
    return _doc()["project"]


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


def _create(exp_id: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "experiment_id": exp_id,
        "design": _project(),
        "settings": {"mode": "sample", "acquisition_slots": 4, "warmup_slots": 0},
        "engineering": _engineering(),
    }
    body.update(extra)
    return client.post("/network/experiments", json=body)


def _cursor(experiment_id: str) -> dict[str, Any]:
    detail = client.get(f"/network/experiments/{experiment_id}").json()
    branch = detail["branches"][0]
    return dict(branch["status"]["cursor"])


def _step(
    exp_id: str,
    command_id: str,
    cursor: dict[str, Any],
    *,
    branch: str = "main",
    commit: str | None = None,
    version: int = 0,
    op: str = "step_slot",
) -> Any:
    return client.post(
        f"/network/experiments/{exp_id}/branches/{branch}/commands",
        json={
            "command_id": command_id,
            "op": op,
            "expected_commit_id": commit,
            "expected_version": version,
            "expected_cursor": cursor,
        },
    )


def test_validated_and_run_identity(env: dict[str, Any]) -> None:
    engineering = _engineering()
    validate = client.post(
        "/network/projects/validate",
        json={
            "project": _project(),
            "settings": {"mode": "sample", "acquisition_slots": 4, "warmup_slots": 0},
            "engineering": engineering,
        },
    )
    assert validate.status_code == 200, validate.text
    summary = validate.json()
    assert summary["can_run"] is True, summary.get("error")
    assert summary["engineering"]["plan_fingerprint"]
    assert summary["engineering"]["channels"]["hd"]["unit"] == "normalized_quadrature"
    assert summary["engineering"]["channels"]["hd"]["delay_id"] == "dly"
    assert summary["engineering"]["budget"]["total_bytes"] > 0

    created = _create(
        "eng-id",
        overrides={"source": {"alpha": [0.4, 0.0]}},
    )
    assert created.status_code == 201, created.text
    detail = created.json()
    assert detail["engineering"]["plan_fingerprint"] == summary["engineering"]["plan_fingerprint"]
    assert detail["metadata"]["prepared_provenance"]["engineering"]["identity"]
    assert detail["branches"][0]["status"]["engineering"]["visible"]["status"] == "not_configured"
    # Same design+config produces the same engineering identity; overrides are
    # reflected once in the prepared design, not duplicated.
    second = _create(
        "eng-id-2",
        overrides={"source": {"alpha": [0.4, 0.0]}},
    )
    assert second.status_code == 201, second.text
    assert second.json()["engineering"]["identity"] == detail["engineering"]["identity"]
    prepared = env["store"].get_engineering_prepared("eng-id")
    assert prepared is not None
    assert prepared.identity == detail["engineering"]["identity"]
    assert prepared.prepared.design.instances
    # Unknown engineering field is rejected with a location.
    bad = _engineering(bogus=1)
    response = client.post(
        "/network/projects/validate",
        json={"project": _project(), "settings": {"mode": "sample"}, "engineering": bad},
    )
    assert response.status_code == 200
    assert response.json()["can_run"] is False
    assert response.json()["error"]["code"] == "unsupported_field"
    # Batch entry rejects engineering explicitly.
    batch = client.post(
        "/network/experiments",
        json={
            "design": _project(),
            "settings": {"mode": "sample", "acquisition_slots": 2},
            "engineering": engineering,
            "tasks": [{"experiment_id": "b1"}],
        },
    )
    assert batch.status_code == 422
    assert batch.json()["detail"]["code"] == "engineering_batch_unsupported"
    # Temporary project run rejects engineering explicitly.
    run = client.post(
        "/network/projects/runs",
        json={
            "project": _project(),
            "settings": {"mode": "sample"},
            "engineering": engineering,
        },
    )
    assert run.status_code == 422
    assert run.json()["detail"]["code"] == "engineering_run_unsupported"
    # 55:45 with stale balanced calibration requires review; creation refuses.
    stale = _engineering()
    stale["receivers"]["hd"]["beam_splitter"] = {"T": 0.55, "port_order": "signal_to_diff"}
    stale["receivers"]["hd"]["efficiency"] = {
        "value": 0.95,
        "already_included_in_optical_path": False,
    }
    preview = client.post(
        "/network/projects/validate",
        json={"project": _project(), "settings": {"mode": "sample"}, "engineering": stale},
    )
    assert preview.status_code == 200
    assert preview.json()["can_run"] is False
    assert preview.json()["error"]["code"] == "calibration_review_required"
    refused = _create("eng-review", engineering=stale)
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "calibration_review_required"


def test_no_hidden_rows(env: dict[str, Any]) -> None:
    created = _create("eng-public")
    assert created.status_code == 201, created.text
    # Slot 0 closes at 40 ns; delivery at 43 ns is not yet public.
    first = _step("eng-public", "c1", _cursor("eng-public"))
    assert first.status_code in (200, 202), first.text
    results = client.get("/network/experiments/eng-public/branches/main/results?limit=1000")
    assert results.status_code == 200
    rows = results.json()["rows"]
    eng_rows = [r for r in rows if r.get("channel") == "hd.eng"]
    assert eng_rows == []
    # Slot 1 delivers slot 0 at 43 ns; only public delivered rows appear.
    detail = client.get("/network/experiments/eng-public").json()
    branch = detail["branches"][0]
    for i in range(8):
        if branch["status"]["completed_slots"] >= 2:
            break
        resp = _step(
            "eng-public",
            f"s{i}",
            branch["status"]["cursor"],
            commit=branch["commit_id"],
            version=branch["version"],
        )
        assert resp.status_code in (200, 202), resp.text
        detail = client.get("/network/experiments/eng-public").json()
        branch = detail["branches"][0]
    assert branch["status"]["completed_slots"] >= 2
    page = client.get("/network/experiments/eng-public/branches/main/results?limit=1000").json()
    eng_rows = [r for r in page["rows"] if r.get("channel") == "hd.eng"]
    assert len(eng_rows) == 1
    row = eng_rows[0]
    assert row["payload"]["delivered_s"] == pytest.approx(43e-9)
    assert row["payload"]["hidden"] is False
    assert row["payload"]["sample_source"] != "hidden"
    assert row["unit"] == "normalized_quadrature"
    assert row["dimension"] == "quadrature"
    # Un-delivered slot 1 must not appear as a public row.
    assert all(r["payload"]["slot"] != 1 for r in eng_rows)
    windows = [r for r in page["rows"] if r["kind"] == "window"]
    assert len(windows) == branch["status"]["completed_slots"]
    assert all(w["payload"]["detector"] == "hd" for w in windows)
    # Waveforms are archived only because retain_waveforms was explicit.
    waves = client.get("/network/experiments/eng-public/branches/main/waveforms").json()
    assert waves["count"] == 1
    block = waves["blocks"][0]["payload"]
    assert block["detector"] == "hd" and block["slot"] == 0
    assert block["sample_count"] == 40
    assert len(block["samples"]["times_s"]) == 40
    # Time/device/kind filters paginate public rows only.
    filtered = client.get(
        "/network/experiments/eng-public/branches/main/results"
        "?kind=record&device=hd&time_start_s=42e-9&time_end_s=44e-9&limit=1000"
    ).json()
    assert {r["kind"] for r in filtered["rows"]} == {"record"}
    assert any(r["channel"] == "hd.eng" for r in filtered["rows"])
    # Without explicit waveform retention no waveform blocks are archived.
    no_wave = _engineering(storage={"retain_waveforms": False, "history": "windowed"})
    created2 = _create("eng-nowave", engineering=no_wave)
    assert created2.status_code == 201, created2.text
    detail2 = client.get("/network/experiments/eng-nowave").json()
    branch2 = detail2["branches"][0]
    for i in range(2):
        resp = _step(
            "eng-nowave",
            f"n{i}",
            branch2["status"]["cursor"],
            commit=branch2["commit_id"],
            version=branch2["version"],
        )
        assert resp.status_code in (200, 202), resp.text
        detail2 = client.get("/network/experiments/eng-nowave").json()
        branch2 = detail2["branches"][0]
    assert (
        client.get("/network/experiments/eng-nowave/branches/main/waveforms").json()["count"] == 0
    )
    export = client.get("/network/experiments/eng-nowave/branches/main/export?format=json").json()
    assert export.get("waveform_blocks", []) == []


def test_export_fixed_upper_bound(env: dict[str, Any]) -> None:
    created = _create("eng-export")
    assert created.status_code == 201, created.text
    detail = client.get("/network/experiments/eng-export").json()
    branch = detail["branches"][0]
    for i in range(2):
        resp = _step(
            "eng-export",
            f"e{i}",
            branch["status"]["cursor"],
            commit=branch["commit_id"],
            version=branch["version"],
        )
        assert resp.status_code in (200, 202), resp.text
        detail = client.get("/network/experiments/eng-export").json()
        branch = detail["branches"][0]
    fixed_commit = branch["commit_id"]
    first = client.get(
        f"/network/experiments/eng-export/branches/main/export?commit_id={fixed_commit}&format=json"
    )
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["bound_commit_id"] == fixed_commit
    assert payload["read_only"] is True
    assert payload["row_count"] == len(payload["rows"])
    assert payload["waveform_count"] == 1
    assert payload["checksum"]["value"] == export_checksum(payload)
    assert any(
        r["kind"] == "record" and r.get("unit") == "normalized_quadrature" for r in payload["rows"]
    )
    assert any(r["kind"] == "window" for r in payload["rows"])
    # Advance further; exporting the fixed commit stays byte-checksum identical.
    for i in range(2):
        resp = _step(
            "eng-export",
            f"e{i + 2}",
            branch["status"]["cursor"],
            commit=branch["commit_id"],
            version=branch["version"],
        )
        assert resp.status_code in (200, 202), resp.text
        detail = client.get("/network/experiments/eng-export").json()
        branch = detail["branches"][0]
    again = client.get(
        f"/network/experiments/eng-export/branches/main/export?commit_id={fixed_commit}&format=json"
    ).json()
    assert again["checksum"]["value"] == payload["checksum"]["value"]
    assert again["rows"] == payload["rows"]
    csv_resp = client.get(
        f"/network/experiments/eng-export/branches/main/export?commit_id={fixed_commit}&format=csv"
    )
    assert csv_resp.status_code == 200
    text = csv_resp.text
    assert "commit_id,row_index" in text
    assert "waveform" in text and "window" in text


def test_receiver_output_unit_and_reachable_delay(env: dict[str, Any]) -> None:
    # The chain-level unit selects the engineering output; it is not a field of
    # the TDM receiver resolver and must not be rejected there.
    for unit, expected in (("A", "photocurrent"), ("V", "voltage")):
        eng = _engineering()
        eng["receivers"]["hd"]["unit"] = unit
        response = client.post(
            "/network/projects/validate",
            json={
                "project": _project(),
                "settings": {"mode": "sample", "acquisition_slots": 2, "warmup_slots": 0},
                "engineering": eng,
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["can_run"] is True, body.get("error")
        assert body["engineering"]["channels"]["hd"]["unit"] == expected

    # A multi-path network may contain a delay that is not upstream of every
    # receiver; receivers without a reachable delay must still validate.
    project = json.loads((P5 / "six_path_v1.json").read_text(encoding="utf-8"))
    chain = {
        "beam_splitter": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
        "pd_minus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "pd_plus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "electronic": {"transimpedance_ohm": 1000.0, "bandwidth_hz": 1e8},
        "reference_plane": "optical_input",
        "calibration_version": "synthetic-v1",
        "source": "synthetic",
    }
    eng = {
        "version": "engineering_v1",
        "time_base": {
            "slot_period_s": 40e-9,
            "sample_rate_hz": 1e9,
            "source": "synthetic",
            "version": "clock_v1",
        },
        "delays": {
            "dly": {
                "nominal_slots": 2,
                "deviation_s": 0.0,
                "unit": "s",
                "source": "synthetic",
                "reference_plane": "delay_out",
                "version": "v1",
            }
        },
        "lo": {
            "power_w": 1e-3,
            "wavelength_m": 1.55e-6,
            "phase": 0.0,
            "matched": True,
            "source": "synthetic",
            "reference_plane": "optical_input",
        },
        "receivers": {"hd_a": dict(chain), "hd_b": dict(chain)},
        "windows": [
            {"name": "slot", "start_s": 0.0, "stop_s": 40e-9, "integration": "rectangular"}
        ],
        "delivery": {"latency_s": 3e-9, "source": "synthetic"},
        "storage": {"retain_waveforms": False, "history": "windowed"},
    }
    response = client.post(
        "/network/projects/validate",
        json={
            "project": project,
            "settings": {"mode": "sample", "acquisition_slots": 2, "warmup_slots": 0},
            "engineering": eng,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["can_run"] is True, body.get("error")
    channels = body["engineering"]["channels"]
    assert set(channels) == {"hd_a", "hd_b"}
    assert channels["hd_a"]["delay_id"] is None
    assert channels["hd_b"]["delay_id"] == "dly"


P7 = Path(__file__).resolve().parent / "fixtures" / "p7"


def _p7_doc() -> dict[str, Any]:
    return json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))


def _p7_settings(slots: int = 4) -> dict[str, Any]:
    return {
        "mode": "sample",
        "acquisition_slots": slots,
        "warmup_slots": 0,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def _independent_window_from_block(block: dict[str, Any], a: float, b: float) -> float:
    samples = block["samples"]
    times = [float(t) for t in samples["times_s"]]
    recon = [float(v) for v in samples["reconstructed_v"]]
    inside = [i for i, t in enumerate(times) if a <= t < b]
    edges = [a]
    for left, right in zip(inside[:-1], inside[1:], strict=True):
        edges.append(0.5 * (times[left] + times[right]))
    edges.append(b)
    total = 0.0
    for pos, idx in enumerate(inside):
        total += ((edges[pos + 1] - edges[pos]) / (b - a)) * recon[idx]
    return total


def test_adc_project_roundtrip_and_restore(env: dict[str, Any]) -> None:
    doc = _p7_doc()
    body = {
        "project": doc["project"],
        "settings": _p7_settings(),
        "engineering": doc["engineering"],
    }
    preview = client.post("/network/projects/validate", json=body)
    assert preview.status_code == 200, preview.text
    summary = preview.json()
    assert summary["can_run"] is True, summary.get("error")
    channel = summary["engineering"]["channels"]["hd"]
    assert channel["unit"] == "voltage"
    assert channel["quantized"] is True
    assert channel["points_per_slot"] == 40
    assert channel["response"]["kind"] == "single_pole"

    # Old-style chain without V unit/voltage calibration is rejected at preview
    # with the location of the missing calibration.
    bad = json.loads(json.dumps(doc["engineering"]))
    bad["receivers"]["hd"].pop("unit")
    bad_body = {**body, "engineering": bad}
    bad_preview = client.post("/network/projects/validate", json=bad_body).json()
    assert bad_preview["can_run"] is False
    assert bad_preview["error"]["code"] == "missing_voltage_calibration"
    assert "receivers.hd" in bad_preview["error"]["message"]

    created = client.post(
        "/network/experiments",
        json={
            "experiment_id": "eng-adc",
            "design": doc["project"],
            "settings": _p7_settings(),
            "engineering": doc["engineering"],
        },
    )
    assert created.status_code == 201, created.text
    detail = created.json()
    assert detail["engineering"]["channels" if False else "primary"] == "hd"
    branch = detail["branches"][0]
    for i in range(4):
        resp = _step(
            "eng-adc",
            f"adc-{i}",
            branch["status"]["cursor"],
            commit=branch["commit_id"],
            version=branch["version"],
        )
        assert resp.status_code in (200, 202), resp.text
        detail = client.get("/network/experiments/eng-adc").json()
        branch = detail["branches"][0]

    fixed_commit = branch["commit_id"]

    # Checkpoint restore: reloading the committed session yields the same
    # engineering configuration, ADC parameters and state cursor.
    store: ExperimentStore = env["store"]
    reloaded_run = store.get_engineering_prepared("eng-adc")
    assert reloaded_run is not None
    assert reloaded_run.channels["hd"].adc["bits"] == 8
    assert reloaded_run.channels["hd"].adc["vmin"] == -5.0
    assert reloaded_run.channels["hd"].adc["vmax"] == 5.0
    assert reloaded_run.channels["hd"].adc["delivery_latency_s"] == pytest.approx(2e-9)
    assert reloaded_run.channels["hd"].run_plan.delivery_latency_s == pytest.approx(5e-9)
    session = store.load_committed(branch["branch_id"], fixed_commit)
    assert session.engineering_state.state.slot == 4
    assert sorted(session.engineering_state.progress) == ["hd"]

    # Waveforms: slots 0..2 delivered (slot 3 still pending at 5 ns extra).
    waves = client.get("/network/experiments/eng-adc/branches/main/waveforms").json()
    assert waves["count"] == 3, waves
    blocks = {
        (b["payload"]["detector"], b["payload"]["slot"]): b["payload"]
        for b in waves["blocks"]
    }
    assert set(blocks) == {("hd", 0), ("hd", 1), ("hd", 2)}
    for (det, slot), block in blocks.items():
        samples = block["samples"]
        assert det == "hd" and block["slot"] == slot
        assert block["quantized"] is True
        assert block["sample_count"] == 40
        assert len(samples["codes"]) == 40
        assert len(samples["times_s"]) == 40
        assert len(samples["sample_indices"]) == 40
        assert len(samples["reconstructed_v"]) == 40
        assert samples["sample_indices"][0] == slot * 40
        assert block["adc"]["bits"] == 8
        assert block["adc"]["vmin"] == -5.0 and block["adc"]["vmax"] == 5.0
        assert all(0 <= int(c) <= 255 for c in samples["codes"])
        assert all(not s for s in samples["saturated"])

    # Window rows equal an independent integration over the archived codes.
    results = client.get(
        "/network/experiments/eng-adc/branches/main/results?kind=window&limit=1000"
    ).json()
    rows = results["rows"]
    assert rows
    by_key = {
        (r["payload"]["detector"], r["payload"]["start_s"], r["payload"]["name"]): r
        for r in rows
    }
    for slot in (0, 1, 2):
        block = blocks[("hd", slot)]
        for name, (a_rel, b_rel) in (("full", (0.0, 40e-9)), ("inner", (10e-9, 30e-9))):
            row = by_key[("hd", slot * 40e-9 + a_rel, name)]
            expected = _independent_window_from_block(
                block, slot * 40e-9 + a_rel, slot * 40e-9 + b_rel
            )
            assert row["payload"]["value"] == pytest.approx(expected, abs=1e-12)
            assert row["payload"]["quantized"] is True
            assert row["payload"]["valid"] is True
    # Public record delivery carries both latency stages exactly once.
    rec_rows = [
        r
        for r in client.get(
            "/network/experiments/eng-adc/branches/main/results?kind=record&limit=1000"
        ).json()["rows"]
        if r["channel"] == "hd.eng"
    ]
    by_slot = {r["payload"]["slot"]: r for r in rec_rows}
    assert set(by_slot) == {0, 1, 2}
    assert by_slot[0]["payload"]["measured_s"] == pytest.approx(40e-9)
    assert by_slot[0]["payload"]["available_s"] == pytest.approx(45e-9)
    assert by_slot[0]["payload"]["quantized"] is True
    assert by_slot[0]["payload"]["unit"] == "voltage"

    # Export at the fixed commit includes ADC waveform blocks and checksum.
    exported = client.get(
        f"/network/experiments/eng-adc/branches/main/export?commit_id={fixed_commit}&format=json"
    )
    assert exported.status_code == 200, exported.text
    payload = exported.json()
    assert payload["bound_commit_id"] == fixed_commit
    assert payload["checksum"]["value"] == export_checksum(payload)
    assert payload["waveform_count"] == 3
    exported_blocks = payload.get("waveform_blocks", [])
    assert len(exported_blocks) == 3
    assert all(
        b["payload"]["adc"]["bits"] == 8 and b["payload"]["quantized"] is True
        for b in exported_blocks
    )
