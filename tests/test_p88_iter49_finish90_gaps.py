"""P8.8 iter49: 定点覆盖 grouping.run_grouped(discard)、sampling(discard)、
experiment_api.recompute_report_export、network_jobs._apply_update_locked(retained)
与 engineering_run.reextract_window_rows(windows=None/bad)。"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cvsim.lab import engineering_run as engineering_run_module
from cvsim.lab import experiment_api
from cvsim.lab.engineering_run import EngineeringLabError, reextract_window_rows
from cvsim.lab.experiment_commands import (
    CommandService,
    configure_default_service,
    reset_default_service,
)
from cvsim.lab.experiment_recompute import plan_digest, plan_recompute
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.network_jobs import NetworkJobManager
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.grouping import run_grouped
from cvsim.tdm.network import Connection, Instance, Network, PortSpec
from cvsim.tdm.runtime import RunConfig
from cvsim.tdm.sampling import sample_batches

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _bs_discard_plan():
    p_out = PortSpec("out", "out", "optical", basis="discrete_orthogonal")
    p_in = PortSpec("in", "in", "optical", basis="discrete_orthogonal")
    p_in0 = PortSpec("in0", "in", "optical", basis="discrete_orthogonal")
    p_in1 = PortSpec("in1", "in", "optical", basis="discrete_orthogonal")
    p_out0 = PortSpec("out0", "out", "optical", basis="discrete_orthogonal")
    p_out1 = PortSpec("out1", "out", "optical", basis="discrete_orthogonal")
    net = Network(
        instances=(
            Instance("s0", "coherent", (p_out,), params={"alpha": 0.4}),
            Instance("s1", "vacuum", (p_out,)),
            Instance(
                "bs",
                "beamsplitter",
                (p_in0, p_in1, p_out0, p_out1),
                params={"theta": 0.4, "phi": 0.0},
            ),
            Instance(
                "h1", "homodyne", (p_in, PortSpec("out", "out", "classical")), params={"phi": 0.0}
            ),
            Instance("d1", "discard", (p_in,)),
        ),
        connections=(
            Connection(("s0", "out"), ("bs", "in0")),
            Connection(("s1", "out"), ("bs", "in1")),
            Connection(("bs", "out0"), ("h1", "in")),
            Connection(("bs", "out1"), ("d1", "in")),
        ),
    )
    return compile_network(net)


def test_grouping_and_batch_sampling_with_discard() -> None:
    plan = _bs_discard_plan()
    res_g = run_grouped(plan, RunConfig(measurement_mode="sample", seed=1), slots=3)
    assert res_g.readouts

    res_b = sample_batches(
        plan,
        RunConfig(measurement_mode="sample", seed=1),
        slots=3,
        repeat_ids=[0, 1],
        batch_size=2,
    )
    assert res_b.readout_matrix(list(res_b.readouts.keys())).shape == (2, 3)


def test_recompute_report_export_routes(tmp_path: Path, monkeypatch) -> None:
    exp_id = "p88-exp49"
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 6,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    run = engineering_run_module.prepare_engineering_run(
        doc["project"], settings, None, None, doc["engineering"]
    )
    store = ExperimentStore(tmp_path / "exp49.db")
    reset_default_service()
    try:
        store.create_experiment(exp_id, run, engineering_run=run)
        session = open_session(run)
        for _ in range(6):
            transition = advance(session)
            session = transition.session
            branch = store.get_branch("main", exp_id)
            store.commit(
                {
                    "experiment_id": exp_id,
                    "branch_id": branch["branch_id"],
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                },
                transition,
            )

        svc: CommandService = configure_default_service(store=store)
        source = {"detector": "hd", "slot_start": 4, "slot_stop": 6}
        change = {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
        plan = plan_recompute(
            store,
            {"experiment_id": exp_id, "branch": "main", **source},
            change,
        )
        branch = store.get_branch("main", exp_id)
        committed_session = store.load_committed(branch["branch_id"])
        receipt = svc.submit_command(
            exp_id,
            "main",
            {
                "command_id": "rc49-export",
                "op": "recompute",
                "source": source,
                "change": change,
                "preview_digest": plan_digest(plan),
                "expected_head": {
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                    "cursor": {
                        "setting": committed_session.setting_name,
                        "setting_index": committed_session.setting_index,
                        "phase": committed_session.phase,
                        "slot": committed_session.run_state.slot,
                        "event_index": committed_session.run_state.event_index,
                        "slot_open": bool(committed_session.run_state.slot_open),
                        "completed_slots": committed_session.completed_slots,
                    },
                },
            },
        )
        assert receipt.status == "completed"
        report_id = receipt.detail["report_id"]
        assert report_id

        monkeypatch.setattr(experiment_api, "_store", lambda: store)
        app = FastAPI()
        app.include_router(experiment_api.router)
        prefix = experiment_api.router.prefix

        with TestClient(app) as client:
            r_missing = client.get(
                f"{prefix}/experiments/{exp_id}/branches/main/recompute/reports/missing/export"
            )
            assert r_missing.status_code == 404
            assert r_missing.json()["detail"]["code"] == "unknown_report"

            r_json = client.get(
                f"{prefix}/experiments/{exp_id}/branches/main/recompute/reports/{report_id}/export?format=json"
            )
            assert r_json.status_code == 200, r_json.text
            body = r_json.json()
            assert body["schema"] == "analysis_report_export_v1"
            assert body["checksum"]["value"]
            report = body["report"]
            assert report["report_id"] == report_id
            assert report["source"]["experiment_id"] == exp_id
            assert report["source"]["branch"] == "main"
            assert report["source"]["detector"] == "hd"
            assert report["source"]["slot_start"] == 4
            assert report["source"]["slot_stop"] == 6
            assert report["rows"]
            comparison_rows = report["comparison"]["rows"]
            assert report["comparison"]["paired"] is True
            assert comparison_rows

            r_csv = client.get(
                f"{prefix}/experiments/{exp_id}/branches/main/recompute/reports/{report_id}/export?format=csv"
            )
            assert r_csv.status_code == 200, r_csv.text
            assert "text/csv" in r_csv.headers["content-type"]
            assert ".csv" in r_csv.headers.get("content-disposition", "")
            parsed = list(csv.DictReader(io.StringIO(r_csv.text)))
            assert len(parsed) == len(comparison_rows)
            assert "original" in parsed[0]
            assert "original_valid" in parsed[0]
            assert {int(row["slot"]) for row in parsed} == {
                int(row["slot"]) for row in comparison_rows
            }

            r_bad = client.get(
                f"{prefix}/experiments/{exp_id}/branches/main/recompute/reports/{report_id}/export?format=xml"
            )
            assert r_bad.status_code == 422
            assert r_bad.json()["detail"]["code"] == "invalid_request"
    finally:
        reset_default_service()
        store.close()


def test_network_jobs_apply_update_retained_branch() -> None:
    mgr = NetworkJobManager()
    job = SimpleNamespace(
        status="running",
        current_setting=None,
        prepared=SimpleNamespace(
            mode="sample",
            history="full",
            setting_runs=(
                SimpleNamespace(
                    name="s0", plan_version="p", config_version="c", query_version=None
                ),
            ),
        ),
        progress={},
        item_seq=0,
        records=[],
        moments=[],
        retained=[],
    )
    upd = SimpleNamespace(
        event="slot",
        setting="s0",
        slot=1,
        completed_slots=2,
        last_slot=1,
        total_slots=4,
        warmup_slots=0,
        acquisition_slots=4,
        records=[{"slot": 1, "value": 0.5}],
        moment_results=[],
        retained={
            "mode_keys": ["m0"],
            "output_keys": ["o0"],
            "mean": [0.0, 0.0],
            "covariance": [[0.5, 0.0], [0.0, 0.5]],
        },
    )
    mgr._apply_update_locked(job, upd)  # type: ignore[arg-type]
    assert len(job.records) == 1
    assert len(job.retained) == 1
    assert job.retained[0]["slot"] == 1


def test_reextract_window_rows_windows_and_calibration_branches() -> None:
    ch = SimpleNamespace(
        receiver_id="h1",
        unit="V",
        quantized=False,
        adc=None,
        calibration={"bogus_cal": 1},
        clock=SimpleNamespace(name="clk", version="v1", fs_hz=1e9),
        run_plan=SimpleNamespace(slot_period_s=10e-9, delivery_latency_s=0.0),
    )
    run = SimpleNamespace(channels={"h1": ch}, spec=SimpleNamespace(windows=()))
    block = {
        "slot": 0,
        "detector": "h1",
        "quantized": False,
        "samples": {
            "times_s": [0.0, 1e-9],
            "reconstructed_v": [0.1, 0.2],
            "sample_indices": [0, 1],
        },
    }
    with pytest.raises(EngineeringLabError) as exc:
        reextract_window_rows(
            run, block, windows=[{"name": "w0", "start_s": 0.0, "stop_s": 5e-9}], channel_id="h1"
        )  # type: ignore[arg-type]
    assert exc.value.code == "invalid_calibration"

    ch.calibration = {"lo_on": True, "normalization_constant": 1.0}
    with pytest.raises(EngineeringLabError) as exc:
        reextract_window_rows(run, block, windows="bad", channel_id="h1")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_windows"
