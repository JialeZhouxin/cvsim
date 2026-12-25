"""P7B B4 API tests: previewed execute, idempotency, reports, comparison."""

from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cvsim.lab import engineering_run as engineering_run_module
from cvsim.lab.experiment_commands import (
    configure_default_service,
    reset_default_service,
)
from cvsim.lab.experiment_export import compare_report
from cvsim.lab.experiment_session import advance, finish_session, open_session
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.lab.network_run import prepare_run
from cvsim.lab.server import app
from cvsim.tdm.network_io import parse_design

P4 = Path(__file__).resolve().parent / "fixtures" / "p4"
P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9
client = TestClient(app)


def _p7_doc() -> dict[str, Any]:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    return doc


def _p7_settings(slots: int = 6) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def _build_engineering_store(
    tmp_path: Path, *, exp_id: str = "p7-api", slots: int = 6
) -> tuple[ExperimentStore, Any]:
    doc = _p7_doc()
    run = engineering_run_module.prepare_engineering_run(
        doc["project"], _p7_settings(slots), None, None, doc["engineering"]
    )
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    for _ in range(slots):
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
    return store, run


def _ff_raw(slots: int = 5) -> dict[str, Any]:
    raw = json.loads((P4 / "feedforward_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = slots
    return raw


def _build_ff_store(
    tmp_path: Path, *, exp_id: str = "ff-api", slots: int = 5, committed: int = 2
) -> tuple[ExperimentStore, Any]:
    prepared = prepare_run(parse_design(_ff_raw(slots)), {})
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, prepared)
    session = open_session(prepared)
    for _ in range(committed):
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
    return store, prepared


def _cursor(store: ExperimentStore, exp_id: str, branch: str = "main") -> dict[str, Any]:
    row = store.get_branch(branch, exp_id)
    session = store.load_committed(row["branch_id"])
    return {
        "setting": session.setting_name,
        "setting_index": session.setting_index,
        "phase": session.phase,
        "slot": session.run_state.slot,
        "event_index": session.run_state.event_index,
        "slot_open": bool(session.run_state.slot_open),
        "completed_slots": session.completed_slots,
    }


def _expected_head(store: ExperimentStore, exp_id: str, branch: str = "main") -> dict[str, Any]:
    row = store.get_branch(branch, exp_id)
    return {
        "commit_id": row["commit_id"],
        "version": row["version"],
        "cursor": _cursor(store, exp_id, branch),
    }


@pytest.fixture
def env(tmp_path: Path):
    reset_default_service()
    yield tmp_path
    reset_default_service()


def _preview(exp_id: str, branch: str, body: dict[str, Any]) -> dict[str, Any]:
    resp = client.post(
        f"/network/experiments/{exp_id}/branches/{branch}/recompute/preview",
        json=body,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _execute(exp_id: str, branch: str, body: dict[str, Any]):
    return client.post(
        f"/network/experiments/{exp_id}/branches/{branch}/recompute/execute",
        json=body,
    )


def _exec_body(
    store: ExperimentStore,
    exp_id: str,
    *,
    change: dict[str, Any],
    source: dict[str, Any] | None = None,
    preview: dict[str, Any] | None = None,
    command_id: str = "rc-1",
    branch: str = "main",
    **extra: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "command_id": command_id,
        "op": "recompute",
        "change": change,
        "expected_head": _expected_head(store, exp_id, branch),
    }
    if source is not None:
        body["source"] = source
    if preview is not None:
        body["preview_digest"] = preview["preview_digest"]
    body.update(extra)
    return body


def test_readout_execute_report_idempotent_and_conflicts(env: Path) -> None:
    store, run = _build_engineering_store(env, exp_id="p7-api", slots=6)
    service = configure_default_service(store=store)
    source = {"detector": "hd", "slot_start": 4, "slot_stop": 6}
    change = {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
    preview = _preview("p7-api", "main", {**source, "change": change})
    assert preview["execution"] == "local"
    assert preview["preview_digest"]
    before_exp = store.get_experiment("p7-api")
    before_branch = store.get_branch("main", "p7-api")
    before_results = store.query_results("p7-api", "main", limit=1000)
    body = _exec_body(
        store, "p7-api", change=change, source=source, preview=preview, command_id="rc-readout"
    )
    first = _execute("p7-api", "main", body)
    assert first.status_code == 200, first.text
    receipt = first.json()
    assert receipt["status"] == "completed"
    assert receipt["duplicate"] is False
    assert receipt["commit_id"] == before_branch["commit_id"]
    detail = receipt["detail"]
    report_id = detail["report_id"]
    assert detail["category"] == "readout"
    assert detail["execution"] == "local"
    assert detail["original_unchanged"] is True
    report = detail["report"]
    assert report["report_id"] == report_id
    assert report["recompute"]["execution"] == "local"
    assert report["recompute"]["truly_reused_slots"] == 1
    assert report["recompute"]["new_model_slots"] >= 2
    comparison = report["comparison"]
    assert comparison["paired"] is True
    assert comparison["left"]["config"]["commit_id"] == before_branch["commit_id"]
    assert comparison["rows"]
    assert comparison["summary"]["fallback_position"]["history_start_slot"] is not None
    assert comparison["config_diff"]
    # Parent experiment and results are untouched.
    assert store.get_experiment("p7-api")["branches"][0]["commit_id"] == before_branch["commit_id"]
    after_results = store.query_results("p7-api", "main", limit=1000)
    assert [r["commit_id"] for r in after_results["rows"]] == [
        r["commit_id"] for r in before_results["rows"]
    ]
    assert before_exp["metadata"] == store.get_experiment("p7-api")["metadata"]

    # Report persists and is readable/exportable after reopening the store.
    store.close()
    reopened = ExperimentStore(env / "p7-api.db")
    reset_default_service()
    configure_default_service(store=reopened)
    got = client.get(f"/network/experiments/p7-api/branches/main/recompute/reports/{report_id}")
    assert got.status_code == 200, got.text
    assert got.json()["report"]["report_id"] == report_id
    listing = client.get("/network/experiments/p7-api/branches/main/recompute/reports")
    assert listing.status_code == 200
    assert [r["report_id"] for r in listing.json()["reports"]] == [report_id]
    exported = client.get(
        f"/network/experiments/p7-api/branches/main/recompute/reports/{report_id}/export?format=json"
    )
    assert exported.status_code == 200, exported.text
    export_body = exported.json()
    assert export_body["schema"] == "analysis_report_export_v1"
    assert export_body["checksum"]["value"]
    assert export_body["report"]["comparison"]["paired"] is True
    csv_resp = client.get(
        f"/network/experiments/p7-api/branches/main/recompute/reports/{report_id}/export?format=csv"
    )
    assert csv_resp.status_code == 200
    assert "original,original_valid" in csv_resp.text
    assert "inner" not in csv_resp.text  # report used the stored full window

    # Retry same id/content returns the original receipt, no duplicate report.
    retry = _execute("p7-api", "main", body)
    assert retry.status_code == 200, retry.text
    dup = retry.json()
    assert dup["duplicate"] is True
    assert dup["detail"]["report_id"] == report_id
    assert len(reopened.list_reports("p7-api", "main")) == 1
    # Same id with different arguments is rejected.
    conflict = _execute(
        "p7-api",
        "main",
        _exec_body(
            reopened,
            "p7-api",
            change={"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 6e7}},
            source=source,
            preview=preview,
            command_id="rc-readout",
        ),
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "command_conflict"
    # Stale preview digest is a conflict (same head, wrong request summary).
    stale = _execute(
        "p7-api",
        "main",
        _exec_body(
            reopened,
            "p7-api",
            change=change,
            source=source,
            preview={"preview_digest": "deadbeef"},
            command_id="rc-stale",
        ),
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_preview"
    missing_cmd = client.get(
        "/network/experiments/p7-api/branches/main/commands/rc-stale"
    )
    assert missing_cmd.status_code == 404


def test_old_version_conflicts_and_window_offline_report(env: Path) -> None:
    store, run = _build_engineering_store(env, exp_id="p7-win", slots=6)
    configure_default_service(store=store)
    source = {"detector": "hd", "slot_start": 2, "slot_stop": 5}
    windows = [{"name": "inner", "start_s": 10e-9, "stop_s": 30e-9}]
    change = {
        "kind": "window",
        "feeds_control": False,
        "windows": copy.deepcopy(windows),
    }
    preview = _preview("p7-win", "main", {**source, "change": change})
    assert preview["execution"] == "offline_analysis"
    body = _exec_body(
        store,
        "p7-win",
        change=change,
        source=source,
        preview=preview,
        command_id="rc-win",
        windows=windows,
    )
    resp = _execute("p7-win", "main", body)
    assert resp.status_code == 200, resp.text
    detail = resp.json()["detail"]
    report = detail["report"]
    assert len(report["rows"]) == 3  # slots 2,3,4
    comparison = detail["comparison"]
    assert comparison["paired"] is True
    assert comparison["summary"]["fallback_position"]["execution"] == "offline_analysis"
    assert all(row["difference"] is not None for row in comparison["rows"])
    assert all(row["window"]["name"] == "inner" for row in comparison["rows"])
    assert report["read_only"] is True
    # Original experiment results unchanged by offline window execution.
    windows_after = [
        r
        for r in store.query_results("p7-win", "main", kind="window", limit=1000)["rows"]
        if r["payload"].get("name") == "full"
    ]
    assert len(windows_after) == 6

    # Advance branch one slot; preview/execute from old version conflicts.
    branch = store.get_branch("main", "p7-win")
    session = store.load_committed(branch["branch_id"])
    new_preview = _preview("p7-win", "main", {**source, "change": change})
    # Finalize the last committed slot to create a newer commit/version.
    transition = finish_session(session, "completed")
    store.commit(
        {
            "experiment_id": "p7-win",
            "branch_id": branch["branch_id"],
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
    )
    old = _execute(
        "p7-win", "main", {**body, "command_id": "rc-win-old-head"}
    )
    assert old.status_code == 409
    assert old.json()["detail"]["code"] == "head_conflict"
    # Even with matching expected head, a preview from the old version fails.
    new_head = _expected_head(store, "p7-win", "main")
    stale_version = _execute(
        "p7-win",
        "main",
        {
            "command_id": "rc-win-old",
            "change": change,
            "source": source,
            "windows": windows,
            "preview_digest": new_preview["preview_digest"],
            "expected_head": new_head,
        },
    )
    assert stale_version.status_code == 409
    assert stale_version.json()["detail"]["code"] == "stale_preview"

    # Compare report differences respect reference surface and calibration.
    raw_report = copy.deepcopy(report)
    bad = copy.deepcopy(raw_report)
    for row in bad["rows"]:
        for item in row["windows"]:
            item["original_window"]["reference_plane"] = "optical_input"
    comp = compare_report(bad)
    assert all(r["difference"] is None for r in comp["rows"])
    assert all(r["difference_reason"] == "reference_plane_mismatch" for r in comp["rows"])
    missing_cal = copy.deepcopy(raw_report)
    for row in missing_cal["rows"]:
        for item in row["windows"]:
            item["original_window"]["calibration_version"] = None
    comp_missing = compare_report(missing_cal)
    assert all(r["difference_reason"] == "calibration_missing" for r in comp_missing["rows"])


def test_policy_execute_branch_lost_reply_write_failure_and_compare(env: Path) -> None:
    store, prepared = _build_ff_store(env, exp_id="ff-api", slots=5, committed=2)
    service = configure_default_service(store=store)
    change = {
        "kind": "policy",
        "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0}}},
        "random_policy": "same",
    }
    # Preview through API with minimal source keys.
    resp = client.post(
        "/network/experiments/ff-api/branches/main/recompute/preview",
        json={"change": change},
    )
    assert resp.status_code == 200, resp.text
    preview = resp.json()
    assert preview["execution"] == "branch"
    assert preview["requires_new_branch"] is True
    body = _exec_body(
        store,
        "ff-api",
        change=change,
        source={"experiment_id": "ff-api", "branch": "main"},
        preview=preview,
        command_id="rc-policy",
        branch_name="child",
    )
    parent_head = store.get_branch("main", "ff-api")
    first = _execute("ff-api", "main", body)
    assert first.status_code == 200, first.text
    receipt = first.json()
    assert receipt["status"] == "completed"
    child = receipt["detail"]["branch"]
    assert child["branch"] == "child"
    assert child["parent_commit_id"] == parent_head["commit_id"]
    assert child["policy"]["controls"]["hd_i.phi"]["gain"] == 3.0
    assert child["metadata"]["model_effective_slot"] == 2
    assert store.get_branch("main", "ff-api")["commit_id"] == parent_head["commit_id"]
    assert sorted(b["branch"] for b in store.list_branches("ff-api")) == ["child", "main"]

    # Lost response retry returns the original receipt without a second branch.
    dup = _execute("ff-api", "main", body)
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True
    assert dup.json()["detail"]["branch"]["branch_id"] == child["branch_id"]
    assert len(store.list_branches("ff-api")) == 2

    # Simulate a write failure after the child was created: pending record is
    # reconciled by the retry and no duplicate branch/experiment appears.
    change2 = {
        "kind": "policy",
        "policy_patch": {"controls": {"hd_i.phi": {"gain": 2.5}}},
        "random_policy": "same",
    }
    resp2 = client.post(
        "/network/experiments/ff-api/branches/main/recompute/preview",
        json={"change": change2},
    )
    assert resp2.status_code == 200, resp2.text
    preview2 = resp2.json()
    body2 = _exec_body(
        store,
        "ff-api",
        change=change2,
        source={"experiment_id": "ff-api", "branch": "main"},
        preview=preview2,
        command_id="rc-policy-fail",
        branch_name="child-fail",
    )
    original_put = store.put_command
    state = {"failed": False}

    def flaky_put(exp, branch, cmd, record, **kwargs):
        if record.get("status") == "completed" and not state["failed"]:
            state["failed"] = True
            raise StoreError("storage_failure", "模拟写入失败")
        return original_put(exp, branch, cmd, record, **kwargs)

    store.put_command = flaky_put  # type: ignore[method-assign]
    failed = _execute("ff-api", "main", body2)
    assert failed.status_code == 503, failed.text
    assert failed.json()["detail"]["code"] == "storage_failure"
    branches_after_failure = sorted(b["branch"] for b in store.list_branches("ff-api"))
    assert branches_after_failure == ["child", "child-fail", "main"]
    # Pending intent is still visible as running before retry.
    pending = service.get_command("ff-api", "main", "rc-policy-fail")
    assert pending is not None and pending.status == "running"
    store.put_command = original_put  # type: ignore[method-assign]
    retried = _execute("ff-api", "main", body2)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "completed"
    assert retried.json()["duplicate"] is True
    assert retried.json()["detail"]["branch"]["branch"] == "child-fail"
    assert sorted(b["branch"] for b in store.list_branches("ff-api")) == [
        "child",
        "child-fail",
        "main",
    ]

    # Concurrent retries with the same id execute the fork exactly once.
    change3 = {
        "kind": "policy",
        "policy_patch": {"controls": {"hd_i.phi": {"gain": 1.5}}},
        "random_policy": "same",
    }
    resp3 = client.post(
        "/network/experiments/ff-api/branches/main/recompute/preview",
        json={"change": change3},
    )
    preview3 = resp3.json()
    body3 = _exec_body(
        store,
        "ff-api",
        change=change3,
        source={"experiment_id": "ff-api", "branch": "main"},
        preview=preview3,
        command_id="rc-policy-race",
        branch_name="child-race",
    )
    barrier = threading.Barrier(2)
    receipts: list[Any] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            receipts.append(service.submit_command("ff-api", "main", body3))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not errors
    assert len(receipts) == 2
    assert {r.status for r in receipts} == {"completed"}
    assert sorted(r.duplicate for r in receipts) == [False, True]
    assert len([b for b in store.list_branches("ff-api") if b["branch"] == "child-race"]) == 1

    # Independent policy branch is created before main advances past the fork.
    change_ind = {
        "kind": "policy",
        "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0}}},
        "random_policy": "independent",
    }
    preview_ind = client.post(
        "/network/experiments/ff-api/branches/main/recompute/preview",
        json={"change": change_ind},
    ).json()
    body_ind = _exec_body(
        store,
        "ff-api",
        change=change_ind,
        source={"experiment_id": "ff-api", "branch": "main"},
        preview=preview_ind,
        command_id="rc-policy-ind",
        branch_name="child-ind",
    )
    ind_resp = _execute("ff-api", "main", body_ind)
    assert ind_resp.status_code == 200, ind_resp.text
    for index in range(3):
        head = _expected_head(store, "ff-api", "child-ind")
        service.submit_command(
            "ff-api",
            "child-ind",
            {
                "command_id": f"step-ind-{index}",
                "op": "step_slot",
                "expected_commit_id": head["commit_id"],
                "expected_version": head["version"],
                "expected_cursor": head["cursor"],
            },
        )

    # Run child and main via existing step commands, then compare results.
    child_branch = store.get_branch("child", "ff-api")
    for branch_ref, prefix in (("child", "step-child"), ("main", "step-main")):
        for index in range(3):
            head = _expected_head(store, "ff-api", branch_ref)
            cmd = {
                "command_id": f"{prefix}-{index}",
                "op": "step_slot",
                "expected_commit_id": head["commit_id"],
                "expected_version": head["version"],
                "expected_cursor": head["cursor"],
            }
            step = service.submit_command("ff-api", branch_ref, cmd)
            assert step.status == "committed"
    main_full_head = store.get_branch("main", "ff-api")["commit_id"]
    assert main_full_head != parent_head["commit_id"]
    compare = client.get(
        "/network/experiments/ff-api/branches/main/compare",
        params={"right_branch": "child", "channel": "hd_i.out"},
    )
    assert compare.status_code == 200, compare.text
    comp = compare.json()
    assert comp["paired"] is True
    assert comp["pairing"]["random_policy"] == "same"
    assert comp["config_diff"]
    changed_paths = {item["path"] for item in comp["config_diff"] if item["changed"]}
    assert any("policy" in path for path in changed_paths)
    assert comp["summary"]["rows"] >= 4
    assert comp["summary"]["fallback_position"]["fork_commit_id"] == parent_head["commit_id"]
    assert comp["summary"]["first_divergence"] is not None
    assert comp["summary"]["first_divergence"]["slot"] == 4
    # Parent head unchanged by child commits and compare is read-only.
    assert store.get_branch("main", "ff-api")["commit_id"] == main_full_head
    assert child_branch["branch"] == "child"

    ind_compare = client.get(
        "/network/experiments/ff-api/branches/main/compare",
        params={"right_branch": "child-ind", "channel": "hd_i.out"},
    )
    assert ind_compare.status_code == 200, ind_compare.text
    ind_comp = ind_compare.json()
    assert ind_comp["paired"] is False
    assert ind_comp["pairing"]["random_policy"] == "independent"
    assert all(row["difference"] is None for row in ind_comp["rows"])
    assert all(
        row["difference_reason"] == "independent_random_policy"
        for row in ind_comp["rows"]
    )
    assert ind_comp["summary"]["mean_difference"] is None
    assert ind_comp["summary"]["left"]["mean"] is not None
    assert ind_comp["summary"]["right"]["mean"] is not None


def test_parameter_change_creates_derived_experiment_with_parent(env: Path) -> None:
    raw = json.loads((P4 / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = 2
    prepared = prepare_run(parse_design(raw), {})
    store = ExperimentStore(env / "p4-param.db")
    store.create_experiment("p4-param", prepared)
    session = open_session(prepared)
    for _ in range(2):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", "p4-param")
        store.commit(
            {
                "experiment_id": "p4-param",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    configure_default_service(store=store)
    change = {
        "kind": "parameter",
        "instance": "bs",
        "param": "theta",
        "value": -0.6,
        "effective_from_slot": 0,
    }
    preview = _preview("p4-param", "main", {"change": change})
    assert preview["requires_new_experiment"] is True
    assert preview["preview_digest"]
    body = _exec_body(
        store,
        "p4-param",
        change=change,
        preview=preview,
        command_id="rc-param",
    )
    parent_head = store.get_branch("main", "p4-param")["commit_id"]
    resp = _execute("p4-param", "main", body)
    assert resp.status_code == 200, resp.text
    detail = resp.json()["detail"]
    new_id = detail["new_experiment_id"]
    assert new_id != "p4-param"
    new_exp = store.get_experiment(new_id)
    assert new_exp is not None
    meta = new_exp["metadata"]
    assert meta["parent"]["experiment_id"] == "p4-param"
    assert meta["parent"]["commit_id"] == parent_head
    assert meta["parent_experiment_id"] == "p4-param"
    assert meta["source_command_id"] == "rc-param"
    assert meta["change"]["value"] == -0.6
    derived = store.get_prepared(new_id)
    theta = next(
        inst["params"]["theta"]
        for inst in derived.design.instances
        if inst["id"] == "bs"
    )
    assert float(theta) == pytest.approx(-0.6)
    # Parent remains untouched and still has its original parameters.
    assert store.get_branch("main", "p4-param")["commit_id"] == parent_head
    original = store.get_prepared("p4-param")
    orig_theta = next(
        inst["params"]["theta"]
        for inst in original.design.instances
        if inst["id"] == "bs"
    )
    assert float(orig_theta) != pytest.approx(-0.6)
    # Retry returns original receipt; no duplicate derived experiment.
    dup = _execute("p4-param", "main", body)
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True
    assert dup.json()["detail"]["new_experiment_id"] == new_id
    assert len(store.list_experiments()) == 2
    # Same id with different parameter is rejected.
    conflict = _execute(
        "p4-param",
        "main",
        _exec_body(
            store,
            "p4-param",
            change={**change, "value": -0.3},
            preview=preview,
            command_id="rc-param",
        ),
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "command_conflict"
    # Write failure after the derived experiment is created: retry reconciles
    # the pending intent and leaves exactly one derived experiment.
    change_fail = {**change, "value": -0.4}
    preview_fail = _preview("p4-param", "main", {"change": change_fail})
    body_fail = _exec_body(
        store,
        "p4-param",
        change=change_fail,
        preview=preview_fail,
        command_id="rc-param-fail",
    )
    original_put = store.put_command
    state = {"failed": False}

    def flaky_put(exp, branch, cmd, record, **kwargs):
        if record.get("status") == "completed" and not state["failed"]:
            state["failed"] = True
            raise StoreError("storage_failure", "模拟写入失败")
        return original_put(exp, branch, cmd, record, **kwargs)

    store.put_command = flaky_put  # type: ignore[method-assign]
    failed = _execute("p4-param", "main", body_fail)
    assert failed.status_code == 503, failed.text
    assert len(store.list_experiments()) == 3
    store.put_command = original_put  # type: ignore[method-assign]
    retried_fail = _execute("p4-param", "main", body_fail)
    assert retried_fail.status_code == 200, retried_fail.text
    assert retried_fail.json()["detail"]["new_experiment_id"]
    assert len(store.list_experiments()) == 3
    # Non-parameter frozen changes are explicitly isolated, not silently run.
    unsupported_change = {"kind": "delay", "instance": "d0", "value": 3, "effective_from_slot": 0}
    prev_u = client.post(
        "/network/experiments/p4-param/branches/main/recompute/preview",
        json={"change": unsupported_change},
    )
    if prev_u.status_code == 200:
        body_u = _exec_body(
            store,
            "p4-param",
            change=unsupported_change,
            preview=prev_u.json(),
            command_id="rc-delay",
        )
        resp_u = _execute("p4-param", "main", body_u)
        assert resp_u.status_code == 422, resp_u.text
        assert resp_u.json()["detail"]["code"] in {
            "derived_experiment_unsupported",
            "unknown_instance",
        }
    assert len(store.list_experiments()) == 3


def test_reports_are_command_bound_and_store_rejects_conflicts(env: Path) -> None:
    """P7 review: same report content under distinct commands stays distinct."""
    import sqlite3

    from cvsim.lab.experiment_store import STORE_SCHEMA_VERSION

    store, _ = _build_engineering_store(env, exp_id="p7-rid", slots=6)
    configure_default_service(store=store)
    source = {"detector": "hd", "slot_start": 4, "slot_stop": 6}
    change = {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
    preview = _preview("p7-rid", "main", {**source, "change": change})
    body_a = _exec_body(
        store, "p7-rid", change=change, source=source, preview=preview, command_id="rc-rid-a"
    )
    body_b = _exec_body(
        store, "p7-rid", change=change, source=source, preview=preview, command_id="rc-rid-b"
    )
    first = _execute("p7-rid", "main", body_a)
    assert first.status_code == 200, first.text
    detail_a = first.json()["detail"]
    second = _execute("p7-rid", "main", body_b)
    assert second.status_code == 200, second.text
    detail_b = second.json()["detail"]
    assert detail_a["report_id"] != detail_b["report_id"]
    assert detail_a["report"]["report_id"] == detail_a["report_id"]
    assert detail_b["report"]["report_id"] == detail_b["report_id"]
    assert detail_a["report"]["execution"]["command_id"] == "rc-rid-a"
    assert detail_b["report"]["execution"]["command_id"] == "rc-rid-b"
    assert detail_a["report"]["execution"]["request_digest"]
    reports = store.list_reports("p7-rid", "main", include_payload=True)
    assert {item["report_id"] for item in reports} == {
        detail_a["report_id"],
        detail_b["report_id"],
    }
    # Retry returns the originally stored payload and command binding.
    dup = _execute("p7-rid", "main", body_a)
    assert dup.status_code == 200, dup.text
    assert dup.json()["duplicate"] is True
    assert dup.json()["detail"]["report_id"] == detail_a["report_id"]
    assert dup.json()["detail"]["report"]["execution"]["command_id"] == "rc-rid-a"
    assert len(store.list_reports("p7-rid", "main")) == 2

    # put_report is immutable: identical retry returns stored row; different
    # payload or kind under the same id is a structured conflict and does not
    # overwrite the first payload. Serialization failure leaves no row behind.
    rid = detail_a["report_id"]
    stored = store.put_report(
        "p7-rid", "main", rid, detail_a["report"], kind="recompute_readout"
    )
    assert stored["payload"] == detail_a["report"]
    same = store.put_report(
        "p7-rid", "main", rid, detail_a["report"], kind="recompute_readout"
    )
    assert same["created_at"] == stored["created_at"]
    with pytest.raises(StoreError) as conflict:
        store.put_report(
            "p7-rid",
            "main",
            rid,
            {**detail_a["report"], "extra": 1},
            kind="recompute_readout",
        )
    assert conflict.value.code == "report_conflict"
    assert store.get_report("p7-rid", "main", rid)["payload"] == stored["payload"]
    with pytest.raises(StoreError) as kind_conflict:
        store.put_report(
            "p7-rid", "main", rid, detail_a["report"], kind="other"
        )
    assert kind_conflict.value.code == "report_conflict"
    with pytest.raises(StoreError) as invalid:
        store.put_report("p7-rid", "main", "bad-json", {"value": float("nan")})
    assert invalid.value.code == "invalid_report_payload"
    assert store.get_report("p7-rid", "main", "bad-json") is None
    count = len(store.list_reports("p7-rid", "main"))
    assert count == 2

    # Schema version reports the P7 reports table explicitly and migrating a
    # legacy v1 database (without reports) recreates it without losing data.
    assert STORE_SCHEMA_VERSION >= 2
    db_path = env / "p7-rid.db"
    store.close()
    con = sqlite3.connect(db_path)
    con.execute("DROP TABLE reports")
    con.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    con.commit()
    con.close()
    with ExperimentStore(db_path) as migrated:
        version = migrated._conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0]
        assert int(version) == STORE_SCHEMA_VERSION
        assert migrated.list_reports("p7-rid", "main") == []
        assert migrated.get_experiment("p7-rid") is not None
        migrated.put_report("p7-rid", "main", "after-migrate", {"ok": True})
        assert migrated.get_report("p7-rid", "main", "after-migrate") is not None
    con = sqlite3.connect(db_path)
    con.execute(
        "UPDATE meta SET value=? WHERE key='schema_version'",
        (str(STORE_SCHEMA_VERSION + 1),),
    )
    con.commit()
    con.close()
    with pytest.raises(StoreError) as newer:
        ExperimentStore(db_path)
    assert newer.value.code == "unsupported_store_version"


def test_feedback_alias_preview_execute_retry_export(env: Path) -> None:
    fixture = Path(__file__).resolve().parent / "fixtures" / "p8" / "two_branch_v2.json"
    doc = json.loads(fixture.read_text(encoding="utf-8"))
    doc["project"]["run_defaults"]["acquisition_slots"] = 8
    doc["engineering"]["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    ]
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(doc["engineering"]["windows"][0])]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }
    run = engineering_run_module.prepare_engineering_run(doc, settings)
    exp_id = "fb-alias-api"
    store = ExperimentStore(env / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    for _ in range(8):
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
    configure_default_service(store=store)
    source = {"detector": "hd1", "slot_start": 2, "slot_stop": 4}
    new_window = {
        "name": "full",
        "start_s": 0.0,
        "stop_s": 30e-9,
        "integration": "rectangular",
    }
    change = {"kind": "feedback_window", "windows": [copy.deepcopy(new_window)]}
    preview = _preview(exp_id, "main", {**source, "change": change})
    assert preview["category"] == "window"
    assert preview["operation"] == "control_window"
    assert preview["preview_kind"] == "feedback_resim"
    standard = _preview(
        exp_id,
        "main",
        {**source, "change": {"kind": "window", "windows": [copy.deepcopy(new_window)]}},
    )
    assert standard == preview
    conflict = client.post(
        f"/network/experiments/{exp_id}/branches/main/recompute/preview",
        json={
            **source,
            "change": {"kind": "feedback_window", "type": "control_gain", "windows": [new_window]},
        },
    )
    assert conflict.status_code in (400, 409, 422)
    assert conflict.json()["detail"]["code"] == "conflicting_change_kind"

    body = _exec_body(
        store,
        exp_id,
        change=change,
        source=source,
        preview=preview,
        command_id="alias-win-1",
    )
    first = _execute(exp_id, "main", body)
    assert first.status_code == 200, first.text
    receipt = first.json()
    assert receipt["duplicate"] is False
    detail = receipt["detail"]
    report = detail["report"]
    meta = report["recompute"]
    assert meta["category"] == "window"
    assert meta["operation"] == "control_window"
    assert meta["feedback"]["operation"] == "control_window"
    assert meta["change_summary"]["raw"]["kind"] == "window"
    assert "type" not in meta["change_summary"]["raw"]
    derived_id = meta["new_experiment_id"]
    derived_meta = store.get_experiment(derived_id)["metadata"]
    assert derived_meta["recompute_operation"] == "control_window"
    assert derived_meta["change"]["raw"]["kind"] == "window"
    # Same command id/content replay returns the original receipt once.
    retry = _execute(exp_id, "main", body)
    assert retry.status_code == 200, retry.text
    duplicate = retry.json()
    assert duplicate["duplicate"] is True
    assert duplicate["detail"]["report_id"] == detail["report_id"]
    # Stale preview still conflicts.
    stale = _execute(
        exp_id,
        "main",
        _exec_body(
            store,
            exp_id,
            change=change,
            source=source,
            preview={"preview_digest": "deadbeef"},
            command_id="alias-win-stale",
        ),
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale_preview"
    report_id = detail["report_id"]
    exported = client.get(
        f"/network/experiments/{exp_id}/branches/main/recompute/reports/{report_id}/export?format=json"
    )
    assert exported.status_code == 200, exported.text
    export_body = exported.json()
    assert export_body["report"]["recompute"]["operation"] == "control_window"
    assert export_body["report"]["recompute"]["change_summary"]["operation"] == "control_window"
    csv_resp = client.get(
        f"/network/experiments/{exp_id}/branches/main/recompute/reports/{report_id}/export?format=csv"
    )
    assert csv_resp.status_code == 200
    assert "\n" in csv_resp.text


def test_put_report_storage_failure_rolls_back_and_retry_works(env: Path) -> None:
    """P7 review: report insert failure rolls back and leaves no phantom row."""
    import sqlite3

    store, _ = _build_engineering_store(env, exp_id="p7-report-fail", slots=2)
    original_execute = store._execute
    state = {"failed": False}

    def flaky_execute(sql: str, params: tuple[Any, ...] = ()):
        if sql.startswith("INSERT INTO reports") and not state["failed"]:
            state["failed"] = True
            raise sqlite3.OperationalError("simulated disk full")
        return original_execute(sql, params)

    store._execute = flaky_execute  # type: ignore[method-assign]
    try:
        with pytest.raises(StoreError) as failed:
            store.put_report("p7-report-fail", "main", "disk-fail", {"ok": True})
    finally:
        store._execute = original_execute  # type: ignore[method-assign]
    assert failed.value.code == "storage_failure"
    assert store.get_report("p7-report-fail", "main", "disk-fail") is None
    # The rolled-back connection remains usable and the same retry succeeds.
    stored = store.put_report("p7-report-fail", "main", "disk-fail", {"ok": True})
    assert stored["payload"] == {"ok": True}
    assert stored["report_id"] == "disk-fail"


def test_legacy_report_compatibility_marker_preserves_original(env: Path) -> None:
    """Old reports with unverifiable setting or binding evidence are flagged."""
    store, _ = _build_engineering_store(env, exp_id="p81-compat", slots=2)
    configure_default_service(store=store)
    legacy = {
        "version": "analysis_report_v1",
        "report_id": "legacy-mixed",
        "read_only": True,
        "source": {
            "experiment_id": "p81-compat",
            "branch": "main",
            "commit_id": "old-commit",
            "setting": "x",
            "repeat": 0,
            "detector": "hd",
            "slot_start": 0,
            "slot_stop": 2,
        },
        "windows": [],
        "rows": [
            {
                "detector": "hd",
                "setting": "x",
                "repeat": 0,
                "slot": 0,
                "source": {},
                "windows": [],
            },
            {
                "detector": "hd",
                "setting": "p",
                "repeat": 0,
                "slot": 1,
                "source": {},
                "windows": [],
            },
        ],
        "summary": {},
        "missing": [],
        "warnings": [],
        "recompute_request": {
            "experiment_id": "p81-compat",
            "branch": "main",
            "detector": "hd",
            "slot_start": 0,
            "slot_stop": 2,
            "setting": "x",
            "repeat": 0,
            "windows": [],
        },
        "recompute": {
            "delivered_windows": [
                {
                    "event_id": "ev-multi",
                    "triggers_control": True,
                    "control_ids": ["c1", "c2"],
                    "binding_id": "only-one",
                    "scheduled_controls": [{"control_id": "c1"}],
                }
            ],
            "control_timeline": [
                {
                    "kind": "window_control_scheduled",
                    "control_id": "c1",
                    "target": "phase.theta",
                    "binding_id": "only-one",
                },
                {
                    "kind": "window_control_scheduled",
                    "control_id": "c2",
                    "target": "pm2.theta",
                },
            ],
        },
    }
    original = copy.deepcopy(legacy)
    stored = store.put_report(
        "p81-compat", "main", "legacy-mixed", legacy, kind="recompute_feedback"
    )
    assert stored["payload"] == original
    got_item = store.get_report("p81-compat", "main", "legacy-mixed")
    assert got_item is not None
    assert got_item["payload"] == original
    assert got_item["needs_recompute"] is True
    codes = {item["code"] for item in got_item["recompute_reasons"]}
    assert "ambiguous_setting_source" in codes
    assert "missing_binding_evidence" in codes
    listing = store.list_reports("p81-compat", "main")
    legacy_item = next(item for item in listing if item["report_id"] == "legacy-mixed")
    assert legacy_item["needs_recompute"] is True
    assert legacy_item["compatibility"]["original_preserved"] is True

    api_get = client.get(
        "/network/experiments/p81-compat/branches/main/recompute/reports/legacy-mixed"
    )
    assert api_get.status_code == 200, api_get.text
    assert api_get.json()["report"] == original
    assert api_get.json()["needs_recompute"] is True
    assert api_get.json()["compatibility"]["original_preserved"] is True
    export_json = client.get(
        "/network/experiments/p81-compat/branches/main/recompute/reports/"
        "legacy-mixed/export?format=json"
    )
    assert export_json.status_code == 200, export_json.text
    body = export_json.json()
    assert body["report"] == original
    assert body["compatibility"]["needs_recompute"] is True
    assert body["checksum"]["value"]
    export_csv = client.get(
        "/network/experiments/p81-compat/branches/main/recompute/reports/"
        "legacy-mixed/export?format=csv"
    )
    assert export_csv.status_code == 200, export_csv.text
    assert export_csv.headers.get("x-report-needs-recompute") == "true"

    current = copy.deepcopy(legacy)
    current["report_id"] = "current-ok"
    current["rows"] = [current["rows"][0]]
    current["recompute"] = {
        "delivered_windows": [
            {
                "event_id": "ev-multi",
                "triggers_control": True,
                "control_ids": ["c1", "c2"],
                "binding_ids": ["b1", "b2"],
                "scheduled_controls": [
                    {"control_id": "c1", "binding_id": "b1", "target": "phase.theta"},
                    {"control_id": "c2", "binding_id": "b2", "target": "pm2.theta"},
                ],
            }
        ],
        "control_timeline": [
            {
                "kind": "window_control_scheduled",
                "control_id": "c1",
                "target": "phase.theta",
                "binding_id": "b1",
            },
            {
                "kind": "window_control_scheduled",
                "control_id": "c2",
                "target": "pm2.theta",
                "binding_id": "b2",
            },
        ],
    }
    store.put_report("p81-compat", "main", "current-ok", current, kind="recompute_feedback")
    current_item = store.get_report("p81-compat", "main", "current-ok")
    assert current_item is not None
    assert current_item["needs_recompute"] is False
    assert current_item["recompute_reasons"] == []
    assert store.get_report("p81-compat", "main", "legacy-mixed")["payload"] == original


def _p82_change_store(
    tmp_path: Path, *, exp_id: str = "p82-change-api", slots: int = 8
) -> tuple[ExperimentStore, Any]:
    doc = json.loads(
        (Path(__file__).resolve().parent / "fixtures" / "p8" / "two_branch_v2.json").read_text(
            encoding="utf-8"
        )
    )
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] in {"hd1", "hd2"}:
            inst["params"]["phi"] = 0.0
        if inst["id"] == "pm1":
            inst["params"]["theta"] = 0.0
    doc["project"]["run_defaults"]["acquisition_slots"] = slots
    full_window = {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    doc["engineering"]["windows"] = [copy.deepcopy(full_window)]
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": 2.0, "offset": 0.1, "computation_delay_s": 50e-9}
        elif dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(full_window)]
        elif dev["id"] == "drv":
            dev["params"] = {"delay_s": 0.0, "hold": "slot_hold"}
        elif dev["id"] == "adc":
            dev["params"]["delivery_latency_s"] = 0.0
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }
    run = engineering_run_module.prepare_engineering_run(doc, settings)
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    for _ in range(slots):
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
    return store, run


def test_p82_feedback_change_contract(env: Path) -> None:
    store, _run = _p82_change_store(env)
    configure_default_service(store=store)
    exp_id = "p82-change-api"
    source = {"detector": "hd1", "slot_start": 2, "slot_stop": 4}
    before_exps = sorted(item["experiment_id"] for item in store.list_experiments())

    missing = client.post(
        f"/network/experiments/{exp_id}/branches/main/recompute/preview",
        json={
            **source,
            "change": {"kind": "feedback_window", "binding_id": "b_phase"},
        },
    )
    assert missing.status_code == 422, missing.text
    missing_detail = missing.json()["detail"]
    assert missing_detail["code"] == "missing_field"
    assert missing_detail["details"]["field"] == "windows"

    conflict_delay = client.post(
        f"/network/experiments/{exp_id}/branches/main/recompute/preview",
        json={
            **source,
            "change": {
                "kind": "feedback_delay",
                "binding_id": "b_phase",
                "delay_s": 5e-8,
                "driver_delay_s": 0,
            },
        },
    )
    assert conflict_delay.status_code == 422, conflict_delay.text
    assert conflict_delay.json()["detail"]["code"] == "conflicting_change_fields"

    conflict_op = client.post(
        f"/network/experiments/{exp_id}/branches/main/recompute/preview",
        json={
            **source,
            "change": {
                "kind": "feedback_window",
                "type": "offline_window",
                "windows": [
                    {
                        "name": "full",
                        "start_s": 0.0,
                        "stop_s": 30e-9,
                        "integration": "rectangular",
                    }
                ],
            },
        },
    )
    assert conflict_op.status_code == 422, conflict_op.text
    assert conflict_op.json()["detail"]["code"] == "conflicting_change_kind"
    assert sorted(item["experiment_id"] for item in store.list_experiments()) == before_exps

    change_zero = {"kind": "feedback_delay", "binding_id": "b_phase", "value": 0}
    preview = _preview(exp_id, "main", {**source, "change": change_zero})
    assert preview["change_summary"]["control_delay"]["new"] == {
        "computation_delay_s": 0.0,
        "driver_delay_s": 0.0,
        "control_delay_s": 0.0,
    }
    assert preview["first_affected_control_target"]["target_slot"] == 2
    body = _exec_body(
        store,
        exp_id,
        change=change_zero,
        source=source,
        preview=preview,
        command_id="rc-p82-zero",
    )
    resp = _execute(exp_id, "main", body)
    assert resp.status_code == 200, resp.text
    receipt = resp.json()
    assert receipt["status"] == "completed"
    report = receipt["detail"]["report"]
    meta = report["recompute"]
    assert meta["change_summary"]["control_delay"]["new"]["control_delay_s"] == 0.0
    logs = [item for item in meta["control_log"] if item.get("binding_id") == "b_phase"]
    assert logs and int(logs[0]["target_slot"]) == 2
    assert logs[0]["compute_delay_s"] == 0.0
    assert logs[0]["driver_delay_s"] == 0.0
    assert logs[0]["control_delay_s"] == 0.0

    driver_preview = _preview(
        exp_id,
        "main",
        {
            **source,
            "change": {
                "kind": "feedback_delay",
                "binding_id": "b_phase",
                "driver_delay_s": 0,
            },
        },
    )
    driver_new = driver_preview["change_summary"]["control_delay"]["new"]
    assert driver_new["computation_delay_s"] == pytest.approx(50e-9, abs=1e-18)
    assert driver_preview["first_affected_control_target"]["target_slot"] == 3
    driver_body = _exec_body(
        store,
        exp_id,
        change={
            "kind": "feedback_delay",
            "binding_id": "b_phase",
            "driver_delay_s": 0,
        },
        source=source,
        preview=driver_preview,
        command_id="rc-p82-driver",
    )
    driver_resp = _execute(exp_id, "main", driver_body)
    assert driver_resp.status_code == 200, driver_resp.text
    driver_meta = driver_resp.json()["detail"]["report"]["recompute"]
    driver_logs = [
        item for item in driver_meta["control_log"] if item.get("binding_id") == "b_phase"
    ]
    assert driver_logs and int(driver_logs[0]["target_slot"]) == 3
    assert driver_logs[0]["compute_delay_s"] == pytest.approx(50e-9, abs=1e-18)
    assert driver_logs[0]["control_delay_s"] == pytest.approx(50e-9, abs=1e-18)


def test_p82_control_delay_target_slot_limit_api(env: Path) -> None:
    store, _run = _p82_change_store(env)
    configure_default_service(store=store)
    exp_id = "p82-change-api"
    source = {"detector": "hd1", "slot_start": 2, "slot_stop": 4}
    started = time.perf_counter()
    resp = client.post(
        f"/network/experiments/{exp_id}/branches/main/recompute/preview",
        json={
            **source,
            "change": {
                "kind": "feedback_delay",
                "binding_id": "b_phase",
                "value": 1e15,
            },
        },
    )
    elapsed = time.perf_counter() - started
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "target_slot_too_large"
    assert elapsed < 2.0


def test_p82_retry_after_report_insert_failure(env: Path) -> None:
    """P8.2: report insert failure after derived commits recovers by replay."""
    import sqlite3

    from tests.test_lab_feedback_recompute import (
        _four_setting_store,
        _p82_physical_report,
    )

    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }

    def _prepare(directory: str, exp_id: str):
        reset_default_service()
        store, _run, _session = _four_setting_store(
            env / directory, exp_id, quadratures=("x", "p"), slots=6
        )
        configure_default_service(store=store)
        source = {
            "experiment_id": exp_id,
            "branch": "main",
            "detector": "hd1",
            "setting": "x",
            "slot_start": 2,
            "slot_stop": 4,
        }
        preview_resp = client.post(
            f"/network/experiments/{exp_id}/branches/main/recompute/preview",
            json={"source": source, "change": change},
        )
        assert preview_resp.status_code == 200, preview_resp.text
        preview = preview_resp.json()
        body = _exec_body(
            store,
            exp_id,
            change=change,
            source=source,
            preview=preview,
            command_id="cmd-p82-retry",
        )
        return store, source, preview, body

    def _inject_report_failure(store: ExperimentStore) -> dict[str, Any]:
        original_execute = store._execute
        state = {"failed": False}

        def flaky_execute(sql: str, params: tuple[Any, ...] = ()):
            if sql.startswith("INSERT INTO reports") and not state["failed"]:
                state["failed"] = True
                raise sqlite3.OperationalError("simulated disk full")
            return original_execute(sql, params)

        store._execute = flaky_execute  # type: ignore[method-assign]
        return {"original": original_execute, "state": state}

    def _restore_report_failure(store: ExperimentStore, guard: dict[str, Any]) -> None:
        store._execute = guard["original"]  # type: ignore[method-assign]

    try:
        # Independent no-fault baseline.
        base_store, _source, _preview, base_body = _prepare("ok", "xp")
        base_resp = _execute("xp", "main", base_body)
        assert base_resp.status_code == 200, base_resp.text
        base_receipt = base_resp.json()
        assert base_receipt["status"] == "completed"
        baseline_report = base_receipt["detail"]["report"]
        assert len(baseline_report["recompute"]["optical_records"]) == 24
        assert len(baseline_report["recompute"]["delivered_windows"]) == 16
        assert baseline_report["rows"][0]["delivery"]["record"]["value"] == pytest.approx(
            0.8634418579582799, abs=1e-15
        )
        assert baseline_report["recompute"]["first_actual_difference"]["phase"]["slot"] == 2
        assert (
            baseline_report["recompute"]["first_actual_difference"]["measurement"]["slot"]
            == 2
        )
        assert base_receipt["detail"]["comparison"]["summary"] is not None

        # Scenario A: same-process retry after report insert failure.
        store, source, _preview, body = _prepare("fail", "xp")
        guard = _inject_report_failure(store)
        try:
            failed = _execute("xp", "main", body)
        finally:
            _restore_report_failure(store, guard)
        assert guard["state"]["failed"] is True
        assert failed.status_code == 503, failed.text
        assert failed.json()["detail"]["code"] == "storage_failure"
        # Derived results are committed, report is not stored yet.
        derived_ids = [
            item["experiment_id"]
            for item in store.list_experiments()
            if item["experiment_id"] != "xp"
        ]
        assert len(derived_ids) == 1
        derived_id = derived_ids[0]
        derived_branch = store.get_branch("main", derived_id)
        derived_head = store.load_committed(
            derived_branch["branch_id"], derived_branch["commit_id"]
        )
        assert derived_head.phase == "completed"
        parent_branch_id = store.get_branch("main", "xp")["branch_id"]
        assert store.list_reports("xp", parent_branch_id) == []
        # Same request body, digest, command id, parent head and cursor.
        retried = _execute("xp", "main", copy.deepcopy(body))
        assert retried.status_code == 200, retried.text
        receipt = retried.json()
        assert receipt["status"] == "completed"
        detail = receipt["detail"]
        report = detail["report"]
        assert len(report["recompute"]["optical_records"]) == 24
        assert len(report["recompute"]["delivered_windows"]) == 16
        assert report["rows"][0]["delivery"]["record"]["value"] == pytest.approx(
            0.8634418579582799, abs=1e-15
        )
        first_diff = report["recompute"]["first_actual_difference"]
        assert first_diff["phase"]["slot"] == 2
        assert first_diff["measurement"]["slot"] == 2
        assert first_diff["slot"] == 2
        assert report["recompute"]["active_state"]["setting"] == "x"
        assert _p82_physical_report(report) == _p82_physical_report(baseline_report)
        assert detail["comparison"]["summary"]["fallback_position"] is not None
        report_id = detail["report_id"]
        reports_list = client.get(
            "/network/experiments/xp/branches/main/recompute/reports"
        )
        assert reports_list.status_code == 200, reports_list.text
        listed = [
            item
            for item in reports_list.json()["reports"]
            if item.get("report_id") == report_id
        ]
        assert len(listed) == 1 and listed[0].get("needs_recompute") is False
        report_detail = client.get(
            f"/network/experiments/xp/branches/main/recompute/reports/{report_id}"
        )
        assert report_detail.status_code == 200, report_detail.text
        assert report_detail.json()["report"] == report
        assert report_detail.json()["needs_recompute"] is False
        export_json = client.get(
            f"/network/experiments/xp/branches/main/recompute/reports/{report_id}/export?format=json"
        )
        assert export_json.status_code == 200, export_json.text
        assert export_json.json()["report"]["rows"] == report["rows"]
        export_csv = client.get(
            f"/network/experiments/xp/branches/main/recompute/reports/{report_id}/export?format=csv"
        )
        assert export_csv.status_code == 200, export_csv.text
        assert len(export_csv.text.strip().splitlines()) == 1 + 2 * 1

        # Third identical request returns the same ids without duplicate writes.
        third = _execute("xp", "main", copy.deepcopy(body))
        assert third.status_code == 200, third.text
        third_body = third.json()
        assert third_body["duplicate"] is True
        assert third_body["detail"]["report_id"] == report_id
        assert third_body["detail"]["new_experiment_id"] == derived_id
        assert third_body["detail"]["report"] == report
        assert len(store.list_reports("xp", parent_branch_id)) == 1
        assert sorted(item["experiment_id"] for item in store.list_experiments()) == [
            "xp",
            derived_id,
        ]
        assert len(
            store.resolve_lineage(derived_id, derived_branch["branch_id"])["lineage"]
        ) == 13
        # Same command id with changed parameters is still rejected.
        conflicting_body = copy.deepcopy(body)
        conflicting_body["change"] = {**change, "gain": 5.0}
        conflict = _execute("xp", "main", conflicting_body)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "command_conflict"

        # Scenario B: close and reopen the same test database before retry.
        reopen_store, _reopen_source, _reopen_preview, reopen_body = _prepare(
            "reopen", "xp"
        )
        reopen_guard = _inject_report_failure(reopen_store)
        try:
            open_failed = _execute("xp", "main", reopen_body)
        finally:
            _restore_report_failure(reopen_store, reopen_guard)
        assert open_failed.status_code == 503, open_failed.text
        reopen_db_path = reopen_store.path
        reset_default_service()
        reopen_store.close()
        reopened = ExperimentStore(reopen_db_path)
        configure_default_service(store=reopened)
        reopened_resp = _execute(
            "xp", "main", copy.deepcopy(reopen_body)
        )
        assert reopened_resp.status_code == 200, reopened_resp.text
        reopened_report = reopened_resp.json()["detail"]["report"]
        assert _p82_physical_report(reopened_report) == _p82_physical_report(
            baseline_report
        )
        assert len(reopened_report["recompute"]["optical_records"]) == 24
        assert len(reopened_report["recompute"]["delivered_windows"]) == 16
        reopened_again = _execute(
            "xp", "main", copy.deepcopy(reopen_body)
        )
        assert reopened_again.status_code == 200, reopened_again.text
        assert reopened_again.json()["detail"]["report"] == reopened_report
        reopened_branch_id = reopened.get_branch("main", "xp")["branch_id"]
        assert len(reopened.list_reports("xp", reopened_branch_id)) == 1

        # Scenario C: report stored but completed receipt lost; retry finds the
        # report side effect and returns the same receipt without rewriting.
        lost_store, _lost_source, _lost_preview, lost_body = _prepare(
            "lost", "xp"
        )
        original_put_command = lost_store.put_command
        lost_state = {"failed": False}

        def flaky_put_command(exp, branch, cmd, record, **kwargs):
            if record.get("status") == "completed" and not lost_state["failed"]:
                lost_state["failed"] = True
                raise StoreError("storage_failure", "simulated lost response")
            return original_put_command(exp, branch, cmd, record, **kwargs)

        lost_store.put_command = flaky_put_command  # type: ignore[method-assign]
        try:
            lost_first = _execute("xp", "main", lost_body)
        finally:
            lost_store.put_command = original_put_command  # type: ignore[method-assign]
        assert lost_state["failed"] is True
        assert lost_first.status_code == 503, lost_first.text
        lost_branch_id = lost_store.get_branch("main", "xp")["branch_id"]
        assert len(lost_store.list_reports("xp", lost_branch_id)) == 1
        lost_retry = _execute("xp", "main", copy.deepcopy(lost_body))
        assert lost_retry.status_code == 200, lost_retry.text
        lost_receipt = lost_retry.json()
        assert lost_receipt["duplicate"] is True
        assert _p82_physical_report(lost_receipt["detail"]["report"]) == (
            _p82_physical_report(baseline_report)
        )
        assert len(lost_store.list_reports("xp", lost_branch_id)) == 1
        assert len(lost_store.list_experiments()) == 2
    finally:
        reset_default_service()


def test_p83_lost_reply_same_preview_reuses_result(env: Path) -> None:
    """P8.3 A3: lost reply, unchanged re-preview and reload retry write once."""
    from tests.test_lab_feedback_recompute import _four_setting_store, _parent_snapshot

    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }
    source = {
        "experiment_id": "p83-lost",
        "branch": "main",
        "detector": "hd1",
        "setting": "x",
        "slot_start": 2,
        "slot_stop": 4,
    }
    command_id = "cmd-p83-lost-same"

    reset_default_service()
    try:
        store, _run, _session = _four_setting_store(
            env / "lost", "p83-lost", quadratures=("x", "p"), slots=6
        )
        service = configure_default_service(store=store)
        parent_before = _parent_snapshot(store, "p83-lost")
        before_experiments = sorted(
            item["experiment_id"] for item in store.list_experiments()
        )
        parent_branch_id = store.get_branch("main", "p83-lost")["branch_id"]
        assert store.list_reports("p83-lost", parent_branch_id) == []

        preview1 = _preview("p83-lost", "main", {"source": source, "change": change})
        assert preview1["execution"] == "feedback_resim"
        assert preview1["preview_digest"]
        assert service is not None
        # Preview is read-only and allocates no command or report row.
        assert sorted(
            item["experiment_id"] for item in store.list_experiments()
        ) == before_experiments
        assert store.list_reports("p83-lost", parent_branch_id) == []

        body = _exec_body(
            store,
            "p83-lost",
            change=change,
            source=source,
            preview=preview1,
            command_id=command_id,
        )
        # First real execution writes and commits; the page loses its reply.
        first = _execute("p83-lost", "main", body)
        assert first.status_code == 200, first.text
        first_receipt = first.json()
        assert first_receipt["status"] == "completed"
        assert first_receipt["duplicate"] is False
        first_detail = first_receipt["detail"]
        derived_id = first_detail["new_experiment_id"]
        report_id = first_detail["report_id"]
        first_report = first_detail["report"]
        assert first_report["recompute"]["execution"] == "feedback_resim"
        assert len(first_report["recompute"]["optical_records"]) == 24
        assert first_detail["category"] == "control_gain"

        # The user re-previews unchanged and retries with the original command_id.
        preview2 = _preview("p83-lost", "main", {"source": source, "change": change})
        assert preview2["preview_digest"] == preview1["preview_digest"]
        retry = _execute("p83-lost", "main", copy.deepcopy(body))
        assert retry.status_code == 200, retry.text
        retry_receipt = retry.json()
        assert retry_receipt["status"] == "completed"
        assert retry_receipt["duplicate"] is True
        assert retry_receipt["detail"]["new_experiment_id"] == derived_id
        assert retry_receipt["detail"]["report_id"] == report_id
        assert retry_receipt["detail"]["report"] == first_report

        derived_ids = [
            item["experiment_id"]
            for item in store.list_experiments()
            if item["experiment_id"] != "p83-lost"
        ]
        assert derived_ids == [derived_id]
        assert sorted(
            item["experiment_id"] for item in store.list_experiments()
        ) == sorted(before_experiments + [derived_id])
        parent_reports = store.list_reports("p83-lost", parent_branch_id)
        assert [item["report_id"] for item in parent_reports] == [report_id]
        parent_after = _parent_snapshot(store, "p83-lost")
        assert parent_after["experiment"] == parent_before["experiment"]
        assert parent_after["branch"] == parent_before["branch"]
        assert parent_after["lineage"] == parent_before["lineage"]
        assert parent_after["result_count"] == parent_before["result_count"]
        assert [item["report_id"] for item in parent_after["reports"]] == [report_id]

        # Reopen the same database and retry with the same command_id again.
        db_path = store.path
        reset_default_service()
        store.close()
        reopened = ExperimentStore(db_path)
        configure_default_service(store=reopened)
        reopened_preview = _preview(
            "p83-lost", "main", {"source": source, "change": change}
        )
        assert reopened_preview["preview_digest"] == preview1["preview_digest"]
        reopened_resp = _execute("p83-lost", "main", copy.deepcopy(body))
        assert reopened_resp.status_code == 200, reopened_resp.text
        reopened_receipt = reopened_resp.json()
        assert reopened_receipt["duplicate"] is True
        assert reopened_receipt["detail"]["new_experiment_id"] == derived_id
        assert reopened_receipt["detail"]["report_id"] == report_id
        assert reopened_receipt["detail"]["report"] == first_report
        reopened_branch_id = reopened.get_branch("main", "p83-lost")["branch_id"]
        assert len(reopened.list_reports("p83-lost", reopened_branch_id)) == 1
        assert sorted(
            item["experiment_id"] for item in reopened.list_experiments()
        ) == sorted(before_experiments + [derived_id])
        derived_branch_id = reopened.get_branch("main", derived_id)["branch_id"]
        assert len(
            reopened.resolve_lineage(derived_id, derived_branch_id)["lineage"]
        ) == 13

        # Same command_id with different parameters is rejected, not merged.
        conflicting_body = copy.deepcopy(body)
        conflicting_body["change"] = {**change, "gain": 5.0}
        conflict = _execute("p83-lost", "main", conflicting_body)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "command_conflict"
        assert len(reopened.list_reports("p83-lost", reopened_branch_id)) == 1
        assert sorted(
            item["experiment_id"] for item in reopened.list_experiments()
        ) == sorted(before_experiments + [derived_id])

        # Independent database with a different command_id is not merged.
        reset_default_service()
        reopened.close()
        control_store, _control_run, _control_session = _four_setting_store(
            env / "control", "p83-lost", quadratures=("x", "p"), slots=6
        )
        configure_default_service(store=control_store)
        control_preview = _preview(
            "p83-lost", "main", {"source": source, "change": change}
        )
        assert control_preview["preview_digest"]
        control_body = _exec_body(
            control_store,
            "p83-lost",
            change=change,
            source=source,
            preview=control_preview,
            command_id="cmd-p83-control-other",
        )
        control_resp = _execute("p83-lost", "main", control_body)
        assert control_resp.status_code == 200, control_resp.text
        control_receipt = control_resp.json()
        assert control_receipt["duplicate"] is False
        assert control_receipt["detail"]["new_experiment_id"] != derived_id
        assert control_receipt["detail"]["report_id"] != report_id
        control_branch_id = control_store.get_branch("main", "p83-lost")["branch_id"]
        assert len(control_store.list_reports("p83-lost", control_branch_id)) == 1
        assert len(control_store.list_experiments()) == 2
        control_retry = _execute(
            "p83-lost", "main", copy.deepcopy(control_body)
        )
        assert control_retry.status_code == 200, control_retry.text
        assert control_retry.json()["duplicate"] is True
        assert control_retry.json()["detail"]["report_id"] == control_receipt["detail"]["report_id"]
        assert len(control_store.list_experiments()) == 2
        assert len(control_store.list_reports("p83-lost", control_branch_id)) == 1
    finally:
        reset_default_service()


def test_p84_readout_restore_retry(env: Path) -> None:
    """P8.4 C: 50 -> 51 -> 50 MHz readout restore retries the same command once."""
    from tests.test_lab_feedback_recompute import _parent_snapshot

    exp_id = "p84-readout"
    source = {"detector": "hd", "slot_start": 4, "slot_stop": 6}
    change = {
        "kind": "readout",
        "channel": "hd",
        "patch": {"bandwidth_hz": 50000000},
    }
    command_id = "cmd-p84-readout-restore"

    reset_default_service()
    try:
        store, _run = _build_engineering_store(env, exp_id=exp_id, slots=6)
        configure_default_service(store=store)
        parent_before = _parent_snapshot(store, exp_id)
        before_experiments = sorted(
            item["experiment_id"] for item in store.list_experiments()
        )
        branch_id = store.get_branch("main", exp_id)["branch_id"]
        assert store.list_reports(exp_id, branch_id) == []

        preview_a = _preview(exp_id, "main", {"source": source, "change": change})
        assert preview_a["execution"] == "local"
        assert preview_a["preview_digest"]
        # Preview is read-only: no report or experiment rows are written.
        assert (
            sorted(item["experiment_id"] for item in store.list_experiments())
            == before_experiments
        )
        assert store.list_reports(exp_id, branch_id) == []

        # 51 MHz preview between the two identical 50 MHz previews.
        change_b = {
            "kind": "readout",
            "channel": "hd",
            "patch": {"bandwidth_hz": 51000000},
        }
        preview_b = _preview(exp_id, "main", {"source": source, "change": change_b})
        assert preview_b["execution"] == "local"
        assert preview_b["preview_digest"] != preview_a["preview_digest"]
        preview_a2 = _preview(exp_id, "main", {"source": source, "change": change})
        assert preview_a2["preview_digest"] == preview_a["preview_digest"]
        assert store.list_reports(exp_id, branch_id) == []

        body = _exec_body(
            store,
            exp_id,
            change=change,
            source=source,
            preview=preview_a2,
            command_id=command_id,
        )
        # First real execution writes one report; the page ignores its receipt.
        first = _execute(exp_id, "main", copy.deepcopy(body))
        assert first.status_code == 200, first.text
        first_receipt = first.json()
        assert first_receipt["status"] == "completed"
        assert first_receipt["duplicate"] is False
        first_detail = first_receipt["detail"]
        report_id = first_detail["report_id"]
        first_report = first_detail["report"]
        assert first_detail["category"] == "readout"
        assert first_detail["execution"] == "local"
        assert first_report["report_id"] == report_id
        assert first_report["recompute"]["execution"] == "local"
        assert (
            sorted(item["experiment_id"] for item in store.list_experiments())
            == before_experiments
        )
        assert [item["report_id"] for item in store.list_reports(exp_id, branch_id)] == [report_id]

        # Re-preview after restore and retry with the same command id.
        preview_a3 = _preview(exp_id, "main", {"source": source, "change": change})
        assert preview_a3["preview_digest"] == preview_a["preview_digest"]
        retry = _execute(exp_id, "main", copy.deepcopy(body))
        assert retry.status_code == 200, retry.text
        retry_receipt = retry.json()
        assert retry_receipt["status"] == "completed"
        assert retry_receipt["duplicate"] is True
        assert retry_receipt["detail"]["report_id"] == report_id
        assert retry_receipt["detail"]["report"] == first_report
        assert (
            sorted(item["experiment_id"] for item in store.list_experiments())
            == before_experiments
        )
        assert [item["report_id"] for item in store.list_reports(exp_id, branch_id)] == [report_id]
        parent_after = _parent_snapshot(store, exp_id)
        assert parent_after["experiment"] == parent_before["experiment"]
        assert parent_after["branch"] == parent_before["branch"]
        assert parent_after["lineage"] == parent_before["lineage"]
        assert parent_after["result_count"] == parent_before["result_count"]
        assert [item["report_id"] for item in parent_after["reports"]] == [report_id]

        # Reopen the same SQLite database and retry once more.
        db_path = store.path
        reset_default_service()
        store.close()
        reopened = ExperimentStore(db_path)
        configure_default_service(store=reopened)
        reopened_preview = _preview(exp_id, "main", {"source": source, "change": change})
        assert reopened_preview["preview_digest"] == preview_a["preview_digest"]
        reopened_resp = _execute(exp_id, "main", copy.deepcopy(body))
        assert reopened_resp.status_code == 200, reopened_resp.text
        reopened_receipt = reopened_resp.json()
        assert reopened_receipt["status"] == "completed"
        assert reopened_receipt["duplicate"] is True
        assert reopened_receipt["detail"]["report_id"] == report_id
        assert reopened_receipt["detail"]["report"] == first_report
        reopened_branch_id = reopened.get_branch("main", exp_id)["branch_id"]
        assert [
            item["report_id"]
            for item in reopened.list_reports(exp_id, reopened_branch_id)
        ] == [report_id]
        assert (
            sorted(item["experiment_id"] for item in reopened.list_experiments())
            == before_experiments
        )
        assert [
            item["duplicate"]
            for item in (first_receipt, retry_receipt, reopened_receipt)
        ] == [False, True, True]

        # Same command id with different parameters is rejected, not merged.
        conflicting_body = _exec_body(
            reopened,
            exp_id,
            change=change_b,
            source=source,
            preview=preview_b,
            command_id=command_id,
        )
        conflict = _execute(exp_id, "main", conflicting_body)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "command_conflict"
        assert [
            item["report_id"]
            for item in reopened.list_reports(exp_id, reopened_branch_id)
        ] == [report_id]

        # A different command id writes independently (control, no false merge).
        control_body = _exec_body(
            reopened,
            exp_id,
            change=change,
            source=source,
            preview=reopened_preview,
            command_id="cmd-p84-readout-other",
        )
        control_resp = _execute(exp_id, "main", control_body)
        assert control_resp.status_code == 200, control_resp.text
        control_receipt = control_resp.json()
        assert control_receipt["duplicate"] is False
        control_report_id = control_receipt["detail"]["report_id"]
        assert control_report_id != report_id
        assert sorted(
            item["report_id"] for item in reopened.list_reports(exp_id, reopened_branch_id)
        ) == sorted([report_id, control_report_id])
        assert (
            sorted(item["experiment_id"] for item in reopened.list_experiments())
            == before_experiments
        )
        control_retry = _execute(exp_id, "main", copy.deepcopy(control_body))
        assert control_retry.status_code == 200, control_retry.text
        assert control_retry.json()["duplicate"] is True
        assert control_retry.json()["detail"]["report_id"] == control_report_id
        assert len(reopened.list_reports(exp_id, reopened_branch_id)) == 2
    finally:
        reset_default_service()


def test_recompute_retry_reconciles_report_side_effect_after_head_advances(
    env: Path,
) -> None:
    store, _run = _build_engineering_store(env, exp_id="head-retry", slots=6)
    service = configure_default_service(store=store)
    source = {"detector": "hd", "slot_start": 4, "slot_stop": 6}
    change = {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
    preview = _preview("head-retry", "main", {**source, "change": change})
    body = _exec_body(
        store,
        "head-retry",
        change=change,
        source=source,
        preview=preview,
        command_id="rc-head-retry",
    )
    original_put = store.put_command
    state = {"failed": False}

    def flaky_put(exp, branch, cmd, record, **kwargs):
        if record.get("status") == "completed" and not state["failed"]:
            state["failed"] = True
            raise StoreError("storage_failure", "模拟写入失败")
        return original_put(exp, branch, cmd, record, **kwargs)

    store.put_command = flaky_put  # type: ignore[method-assign]
    try:
        failed = _execute("head-retry", "main", body)
    finally:
        store.put_command = original_put  # type: ignore[method-assign]
    assert failed.status_code == 503, failed.text
    branch_id = store.get_branch("main", "head-retry")["branch_id"]
    reports = store.list_reports("head-retry", branch_id)
    assert len(reports) == 1
    report_id = reports[0]["report_id"]
    old_head = _expected_head(store, "head-retry", "main")

    checkpoint = service.submit_command(
        "head-retry",
        "main",
        {
            "command_id": "advance-head",
            "op": "checkpoint",
            "expected_head": {
                "commit_id": old_head["commit_id"],
                "version": old_head["version"],
                "cursor": old_head["cursor"],
            },
        },
    )
    assert checkpoint.version == old_head["version"] + 1

    retry = _execute("head-retry", "main", body)
    assert retry.status_code == 200, retry.text
    receipt = retry.json()
    assert receipt["duplicate"] is True
    assert receipt["detail"]["report_id"] == report_id
    assert receipt["version"] == old_head["version"]
    assert len(store.list_reports("head-retry", branch_id)) == 1
    assert store.get_branch("main", "head-retry")["version"] == old_head["version"] + 1

    conflict = _execute(
        "head-retry",
        "main",
        _exec_body(
            store,
            "head-retry",
            change={"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 6e7}},
            source=source,
            preview=preview,
            command_id="rc-head-retry",
        ),
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "command_conflict"

    stale_body = _exec_body(
        store,
        "head-retry",
        change=change,
        source=source,
        preview=preview,
        command_id="rc-head-new",
    )
    stale_body["expected_head"] = {
        "commit_id": old_head["commit_id"],
        "version": old_head["version"],
        "cursor": old_head["cursor"],
    }
    stale = _execute("head-retry", "main", stale_body)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "head_conflict"


def test_recompute_retry_reconciles_derived_side_effect_after_head_advances(
    env: Path,
) -> None:
    store, _run = _p82_change_store(env, exp_id="head-fb", slots=6)
    service = configure_default_service(store=store)
    source = {
        "experiment_id": "head-fb",
        "branch": "main",
        "detector": "hd1",
        "slot_start": 2,
        "slot_stop": 4,
    }
    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }
    preview = _preview("head-fb", "main", {"source": source, "change": change})
    body = _exec_body(
        store,
        "head-fb",
        change=change,
        source=source,
        preview=preview,
        command_id="rc-head-fb",
    )
    original_put = store.put_command
    state = {"failed": False}

    def flaky_put(exp, branch, cmd, record, **kwargs):
        if record.get("status") == "completed" and not state["failed"]:
            state["failed"] = True
            raise StoreError("storage_failure", "模拟写入失败")
        return original_put(exp, branch, cmd, record, **kwargs)

    store.put_command = flaky_put  # type: ignore[method-assign]
    try:
        failed = _execute("head-fb", "main", body)
    finally:
        store.put_command = original_put  # type: ignore[method-assign]
    assert failed.status_code == 503, failed.text
    derived_ids = [
        item["experiment_id"]
        for item in store.list_experiments()
        if item["experiment_id"] != "head-fb"
    ]
    assert len(derived_ids) == 1
    old_head = _expected_head(store, "head-fb", "main")
    checkpoint = service.submit_command(
        "head-fb",
        "main",
        {
            "command_id": "advance-head-fb",
            "op": "checkpoint",
            "expected_head": {
                "commit_id": old_head["commit_id"],
                "version": old_head["version"],
                "cursor": old_head["cursor"],
            },
        },
    )
    assert checkpoint.version == old_head["version"] + 1
    retry = _execute("head-fb", "main", body)
    assert retry.status_code == 200, retry.text
    receipt = retry.json()
    assert receipt["duplicate"] is True
    assert receipt["detail"]["new_experiment_id"] == derived_ids[0]
    assert receipt["version"] == old_head["version"]
    assert len(store.list_experiments()) == 2
    branch_id = store.get_branch("main", "head-fb")["branch_id"]
    assert len(store.list_reports("head-fb", branch_id)) == 1


def test_window_preview_rejects_invalid_windows_api(env: Path) -> None:
    reset_default_service()
    store, _run = _build_engineering_store(env, exp_id="p7-wincheck", slots=6)
    configure_default_service(store=store)
    source = {"detector": "hd", "slot_start": 4, "slot_stop": 6}
    legal = {
        "kind": "window",
        "windows": [{"name": "inner", "start_s": 10e-9, "stop_s": 30e-9}],
    }
    legal_resp = client.post(
        "/network/experiments/p7-wincheck/branches/main/recompute/preview",
        json={**source, "change": legal},
    )
    assert legal_resp.status_code == 200, legal_resp.text
    assert legal_resp.json()["execution"] == "offline_analysis"
    before_branch = store.get_branch("main", "p7-wincheck")
    before_experiments = sorted(item["experiment_id"] for item in store.list_experiments())
    offline_cases = [
        ({"kind": "window"}, "invalid_windows"),
        ({"kind": "window", "windows": []}, "invalid_windows"),
        (
            {
                "kind": "window",
                "windows": [{"name": "inner", "start_s": 30e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [
                    {"name": "inner", "start_s": 10e-9, "stop_s": PERIOD + 1e-9}
                ],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [{"name": "inner", "start_s": -1e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
    ]
    for change, code in offline_cases:
        resp = client.post(
            "/network/experiments/p7-wincheck/branches/main/recompute/preview",
            json={**source, "change": change},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["code"] == code
        assert store.get_branch("main", "p7-wincheck") == before_branch
        assert sorted(item["experiment_id"] for item in store.list_experiments()) == (
            before_experiments
        )

    fb_store, _fb_run = _p82_change_store(env, exp_id="p82-wincheck", slots=8)
    reset_default_service()
    configure_default_service(store=fb_store)
    fb_source = {"detector": "hd1", "slot_start": 2, "slot_stop": 4}
    legal_fb = {
        "kind": "window",
        "windows": [
            {"name": "full", "start_s": 0.0, "stop_s": 30e-9, "integration": "rectangular"}
        ],
    }
    fb_legal = client.post(
        "/network/experiments/p82-wincheck/branches/main/recompute/preview",
        json={**fb_source, "change": legal_fb},
    )
    assert fb_legal.status_code == 200, fb_legal.text
    assert fb_legal.json()["preview_kind"] == "feedback_resim"
    offline_inner = {
        "kind": "window",
        "windows": [
            {
                "name": "inner",
                "start_s": 10e-9,
                "stop_s": 30e-9,
                "integration": "rectangular",
            }
        ],
    }
    fb_offline_ok = client.post(
        "/network/experiments/p82-wincheck/branches/main/recompute/preview",
        json={**fb_source, "change": offline_inner},
    )
    assert fb_offline_ok.status_code == 200, fb_offline_ok.text
    assert fb_offline_ok.json()["execution"] == "offline_analysis"
    before_fb_experiments = sorted(
        item["experiment_id"] for item in fb_store.list_experiments()
    )
    before_fb_branches = sorted(
        item["branch"] for item in fb_store.list_branches("p82-wincheck")
    )
    fb_cases = [
        ({"kind": "feedback_window", "binding_id": "b_phase"}, "missing_field"),
        (
            {"kind": "feedback_window", "binding_id": "b_phase", "windows": []},
            "invalid_windows",
        ),
        (
            {
                "kind": "feedback_window",
                "binding_id": "b_phase",
                "windows": [{"name": "full", "start_s": 30e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "feedback_window",
                "binding_id": "b_phase",
                "windows": [
                    {"name": "full", "start_s": 0.0, "stop_s": PERIOD + 1e-9}
                ],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "feedback_window",
                "binding_id": "b_phase",
                "windows": [{"name": "full", "start_s": -1e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        ({"kind": "window", "windows": []}, "invalid_windows"),
        (
            {
                "kind": "window",
                "windows": [{"name": "inner", "start_s": 30e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [
                    {"name": "inner", "start_s": 0.0, "stop_s": PERIOD + 1e-9}
                ],
            },
            "invalid_window",
        ),
    ]
    for change, code in fb_cases:
        resp = client.post(
            "/network/experiments/p82-wincheck/branches/main/recompute/preview",
            json={**fb_source, "change": change},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"]["code"] == code
        assert sorted(item["experiment_id"] for item in fb_store.list_experiments()) == (
            before_fb_experiments
        )
        assert (
            sorted(item["branch"] for item in fb_store.list_branches("p82-wincheck"))
            == before_fb_branches
        )


def test_p85_two_executed_readouts(env: Path) -> None:
    """P8.5: two executed readouts keep independent reports and retries."""
    from tests.test_lab_feedback_recompute import _parent_snapshot

    exp_id = "p85-readouts"
    source = {"detector": "hd", "slot_start": 4, "slot_stop": 6}
    change_50 = {
        "kind": "readout",
        "channel": "hd",
        "patch": {"bandwidth_hz": 50000000},
    }
    change_51 = {
        "kind": "readout",
        "channel": "hd",
        "patch": {"bandwidth_hz": 51000000},
    }
    cmd_a = "cmd-p85-readout-a"
    cmd_b = "cmd-p85-readout-b"

    reset_default_service()
    try:
        store, _run = _build_engineering_store(env, exp_id=exp_id, slots=6)
        configure_default_service(store=store)
        parent_before = _parent_snapshot(store, exp_id)
        before_experiments = sorted(
            item["experiment_id"] for item in store.list_experiments()
        )
        branch_id = store.get_branch("main", exp_id)["branch_id"]
        assert store.list_reports(exp_id, branch_id) == []

        preview_a = _preview(exp_id, "main", {"source": source, "change": change_50})
        preview_b = _preview(exp_id, "main", {"source": source, "change": change_51})
        assert preview_a["execution"] == "local"
        assert preview_b["execution"] == "local"
        assert preview_a["preview_digest"]
        assert preview_b["preview_digest"]
        assert preview_a["preview_digest"] != preview_b["preview_digest"]
        # Previews are read-only and never add report rows.
        assert store.list_reports(exp_id, branch_id) == []
        assert (
            sorted(item["experiment_id"] for item in store.list_experiments())
            == before_experiments
        )

        body_a = _exec_body(
            store,
            exp_id,
            change=change_50,
            source=source,
            preview=preview_a,
            command_id=cmd_a,
        )
        body_b = _exec_body(
            store,
            exp_id,
            change=change_51,
            source=source,
            preview=preview_b,
            command_id=cmd_b,
        )
        resp_a = _execute(exp_id, "main", copy.deepcopy(body_a))
        assert resp_a.status_code == 200, resp_a.text
        receipt_a = resp_a.json()
        resp_b = _execute(exp_id, "main", copy.deepcopy(body_b))
        assert resp_b.status_code == 200, resp_b.text
        receipt_b = resp_b.json()

        assert receipt_a["status"] == "completed"
        assert receipt_b["status"] == "completed"
        assert receipt_a["duplicate"] is False
        assert receipt_b["duplicate"] is False
        assert receipt_a["command_id"] == cmd_a
        assert receipt_b["command_id"] == cmd_b
        detail_a = receipt_a["detail"]
        detail_b = receipt_b["detail"]
        report_a_id = detail_a["report_id"]
        report_b_id = detail_b["report_id"]
        assert report_a_id and report_b_id
        assert report_a_id != report_b_id
        report_a = detail_a["report"]
        report_b = detail_b["report"]
        assert detail_a["category"] == "readout"
        assert detail_b["category"] == "readout"
        assert detail_a["execution"] == "local"
        assert detail_b["execution"] == "local"
        assert report_a["report_id"] == report_a_id
        assert report_b["report_id"] == report_b_id
        assert report_a["execution"]["command_id"] == cmd_a
        assert report_b["execution"]["command_id"] == cmd_b
        assert report_a["recompute"]["execution"] == "local"
        assert report_b["recompute"]["execution"] == "local"
        assert sorted(
            item["report_id"] for item in store.list_reports(exp_id, branch_id)
        ) == sorted([report_a_id, report_b_id])
        assert (
            sorted(item["experiment_id"] for item in store.list_experiments())
            == before_experiments
        )

        # Each original command id retries with duplicate=true and same content.
        retry_a = _execute(exp_id, "main", copy.deepcopy(body_a))
        assert retry_a.status_code == 200, retry_a.text
        retry_a_receipt = retry_a.json()
        retry_b = _execute(exp_id, "main", copy.deepcopy(body_b))
        assert retry_b.status_code == 200, retry_b.text
        retry_b_receipt = retry_b.json()
        assert retry_a_receipt["status"] == "completed"
        assert retry_b_receipt["status"] == "completed"
        assert retry_a_receipt["duplicate"] is True
        assert retry_b_receipt["duplicate"] is True
        assert retry_a_receipt["detail"]["report_id"] == report_a_id
        assert retry_b_receipt["detail"]["report_id"] == report_b_id
        assert retry_a_receipt["detail"]["report"] == report_a
        assert retry_b_receipt["detail"]["report"] == report_b
        assert sorted(
            item["report_id"] for item in store.list_reports(exp_id, branch_id)
        ) == sorted([report_a_id, report_b_id])

        # Same command id with different parameters is rejected without writes.
        conflict = _execute(
            exp_id,
            "main",
            _exec_body(
                store,
                exp_id,
                change=change_51,
                source=source,
                preview=preview_b,
                command_id=cmd_a,
            ),
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "command_conflict"
        assert sorted(
            item["report_id"] for item in store.list_reports(exp_id, branch_id)
        ) == sorted([report_a_id, report_b_id])
        assert (
            sorted(item["experiment_id"] for item in store.list_experiments())
            == before_experiments
        )
        parent_after = _parent_snapshot(store, exp_id)
        assert parent_after["experiment"] == parent_before["experiment"]
        assert parent_after["branch"] == parent_before["branch"]
        assert parent_after["lineage"] == parent_before["lineage"]
        assert parent_after["result_count"] == parent_before["result_count"]
        assert sorted(
            item["report_id"] for item in parent_after["reports"]
        ) == sorted([report_a_id, report_b_id])

        # Close and reopen the same SQLite database: reports persist by id.
        db_path = store.path
        reset_default_service()
        store.close()
        reopened = ExperimentStore(db_path)
        configure_default_service(store=reopened)
        reopened_branch_id = reopened.get_branch("main", exp_id)["branch_id"]
        assert (
            sorted(item["experiment_id"] for item in reopened.list_experiments())
            == before_experiments
        )
        assert sorted(
            item["report_id"] for item in reopened.list_reports(exp_id, reopened_branch_id)
        ) == sorted([report_a_id, report_b_id])
        assert (
            _preview(exp_id, "main", {"source": source, "change": change_50})[
                "preview_digest"
            ]
            == preview_a["preview_digest"]
        )
        assert (
            _preview(exp_id, "main", {"source": source, "change": change_51})[
                "preview_digest"
            ]
            == preview_b["preview_digest"]
        )
        reopened_retry_a = _execute(exp_id, "main", copy.deepcopy(body_a))
        assert reopened_retry_a.status_code == 200, reopened_retry_a.text
        reopened_retry_a_receipt = reopened_retry_a.json()
        reopened_retry_b = _execute(exp_id, "main", copy.deepcopy(body_b))
        assert reopened_retry_b.status_code == 200, reopened_retry_b.text
        reopened_retry_b_receipt = reopened_retry_b.json()
        assert [
            receipt["duplicate"]
            for receipt in (
                receipt_a,
                receipt_b,
                retry_a_receipt,
                retry_b_receipt,
                reopened_retry_a_receipt,
                reopened_retry_b_receipt,
            )
        ] == [False, False, True, True, True, True]
        assert reopened_retry_a_receipt["detail"]["report_id"] == report_a_id
        assert reopened_retry_b_receipt["detail"]["report_id"] == report_b_id
        assert reopened_retry_a_receipt["detail"]["report"] == report_a
        assert reopened_retry_b_receipt["detail"]["report"] == report_b
        for report_id, expected in ((report_a_id, report_a), (report_b_id, report_b)):
            fetched = client.get(
                f"/network/experiments/{exp_id}/branches/main/recompute/reports/{report_id}"
            )
            assert fetched.status_code == 200, fetched.text
            payload = fetched.json()
            assert payload["report_id"] == report_id
            assert payload["report"] == expected
        assert (
            sorted(item["report_id"] for item in reopened.list_reports(exp_id, reopened_branch_id))
            == sorted([report_a_id, report_b_id])
        )
        reopened_parent = _parent_snapshot(reopened, exp_id)
        assert reopened_parent["experiment"] == parent_before["experiment"]
        assert reopened_parent["branch"] == parent_before["branch"]
        assert reopened_parent["lineage"] == parent_before["lineage"]
        assert reopened_parent["result_count"] == parent_before["result_count"]
    finally:
        reset_default_service()
