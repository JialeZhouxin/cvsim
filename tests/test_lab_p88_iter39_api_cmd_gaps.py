"""P8.8 iter39: 覆盖 experiment_api._prepare_from_body/machine_list/branch_compare
与 experiment_commands._validate_recompute 的真实业务校验分支。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cvsim.lab import engineering_run as engineering_run_module
from cvsim.lab import experiment_api
from cvsim.lab.experiment_api import _ApiError, _prepare_from_body
from cvsim.lab.experiment_commands import (
    CommandError,
    CommandService,
    configure_default_service,
    reset_default_service,
)
from cvsim.lab.experiment_recompute import plan_digest, plan_recompute
from cvsim.lab.experiment_session import advance, finish_session, open_session
from cvsim.lab.experiment_store import ExperimentStore

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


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


def _build_engineering_store(tmp_path: Path, exp_id: str = "p88-rc39", slots: int = 6):
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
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


def _expected_head(
    store: ExperimentStore, exp_id: str, branch_name: str = "main"
) -> dict[str, Any]:
    row = store.get_branch(branch_name, exp_id)
    session = store.load_committed(row["branch_id"])
    return {
        "commit_id": row["commit_id"],
        "version": row["version"],
        "cursor": {
            "setting": session.setting_name,
            "setting_index": session.setting_index,
            "phase": session.phase,
            "slot": session.run_state.slot,
            "event_index": session.run_state.event_index,
            "slot_open": bool(session.run_state.slot_open),
            "completed_slots": session.completed_slots,
        },
    }


def test_experiment_api_prepare_from_body_errors() -> None:
    for body, code in (
        ({}, "invalid_request"),
        ({"design": {}, "settings": "bad"}, "invalid_settings"),
        ({"design": {}, "overrides": "bad"}, "invalid_override"),
        ({"design": {}, "model_choices": "bad"}, "invalid_model_choice"),
    ):
        with pytest.raises(_ApiError) as exc:
            _prepare_from_body(body)
        assert exc.value.code == code


def test_experiment_api_machine_list_and_branch_compare(tmp_path: Path, monkeypatch) -> None:
    store = ExperimentStore(tmp_path / "api39.db")
    monkeypatch.setattr(experiment_api, "_store", lambda: store)
    app = FastAPI()
    app.include_router(experiment_api.router)
    try:
        with TestClient(app) as client:
            r_list = client.get(f"{experiment_api.router.prefix}/machines")
            assert r_list.status_code == 200
            assert r_list.json() == {"machines": []}

            r_cmp_missing = client.get(
                f"{experiment_api.router.prefix}/experiments/e1/branches/main/compare"
            )
            assert r_cmp_missing.status_code in (400, 422)
    finally:
        store.close()


def test_command_service_validate_recompute_real_flows(tmp_path: Path, monkeypatch) -> None:
    exp_id = "p88-rc39"
    store, _ = _build_engineering_store(tmp_path, exp_id=exp_id, slots=6)
    reset_default_service()
    svc = configure_default_service(store=store)
    monkeypatch.setattr(experiment_api, "_store", lambda: store)
    try:
        branch_before = store.get_branch("main", exp_id)
        source = {
            "experiment_id": exp_id,
            "branch": "main",
            "detector": "hd",
            "slot_start": 4,
            "slot_stop": 6,
        }
        readout_change = {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}

        # 非法 change 类型 -> 拒绝且不写入报告
        with pytest.raises(CommandError) as exc:
            svc._validate_recompute(exp_id, branch_before, {"change": "bad"})
        assert exc.value.code == "invalid_command"
        assert store.list_reports(exp_id, "main") == []

        # 真实预览与摘要
        plan = plan_recompute(store, source, readout_change)
        digest = plan_digest(plan)
        assert plan.feasible is True
        assert plan.category == "readout"
        assert plan.execution == "local"

        # 缺失 preview_digest -> invalid_command，不写入
        with pytest.raises(CommandError) as exc:
            svc.submit_command(
                exp_id,
                "main",
                {
                    "command_id": "rc39-no-digest",
                    "op": "recompute",
                    "source": {"detector": "hd", "slot_start": 4, "slot_stop": 6},
                    "change": readout_change,
                    "expected_head": _expected_head(store, exp_id),
                },
            )
        assert exc.value.code == "invalid_command"
        assert store.list_reports(exp_id, "main") == []

        # 摘要不匹配 -> stale_preview，不写入
        with pytest.raises(CommandError) as exc:
            svc.submit_command(
                exp_id,
                "main",
                {
                    "command_id": "rc39-stale",
                    "op": "recompute",
                    "source": {"detector": "hd", "slot_start": 4, "slot_stop": 6},
                    "change": readout_change,
                    "preview_digest": "deadbeef",
                    "expected_head": _expected_head(store, exp_id),
                },
            )
        assert exc.value.code == "stale_preview"
        assert store.list_reports(exp_id, "main") == []

        # 离线 window 变更缺失 windows 数组 -> invalid_command，不写入
        win_change = {
            "kind": "window",
            "feeds_control": False,
            "windows": [{"name": "inner", "start_s": 10e-9, "stop_s": 30e-9}],
        }
        win_source = {
            "experiment_id": exp_id,
            "branch": "main",
            "detector": "hd",
            "slot_start": 2,
            "slot_stop": 5,
        }
        win_plan = plan_recompute(store, win_source, win_change)
        win_digest = plan_digest(win_plan)
        assert win_plan.category == "window"
        assert win_plan.execution == "offline_analysis"
        with pytest.raises(CommandError) as exc:
            svc.submit_command(
                exp_id,
                "main",
                {
                    "command_id": "rc39-win-missing",
                    "op": "recompute",
                    "source": {"detector": "hd", "slot_start": 2, "slot_stop": 5},
                    "change": win_change,
                    "preview_digest": win_digest,
                    "expected_head": _expected_head(store, exp_id),
                },
            )
        assert exc.value.code == "invalid_command"
        assert store.list_reports(exp_id, "main") == []

        # 正常执行 readout 重算 -> 成功落库且不改变原分支提交
        receipt = svc.submit_command(
            exp_id,
            "main",
            {
                "command_id": "rc39-ok",
                "op": "recompute",
                "source": {"detector": "hd", "slot_start": 4, "slot_stop": 6},
                "change": readout_change,
                "preview_digest": digest,
                "expected_head": _expected_head(store, exp_id),
            },
        )
        assert receipt.status == "completed"
        assert len(store.list_reports(exp_id, "main")) == 1
        assert store.get_branch("main", exp_id)["commit_id"] == branch_before["commit_id"]

        # 推进分支（finish_session 到 completed）产生新提交后，旧 head / 旧摘要均冲突且不写入
        old_head = _expected_head(store, exp_id)
        old_win_digest = win_digest
        session = store.load_committed(branch_before["branch_id"])
        transition = finish_session(session, "completed")
        store.commit(
            {
                "experiment_id": exp_id,
                "branch_id": branch_before["branch_id"],
                "commit_id": branch_before["commit_id"],
                "version": branch_before["version"],
            },
            transition,
        )
        with pytest.raises(CommandError) as exc:
            svc.submit_command(
                exp_id,
                "main",
                {
                    "command_id": "rc39-old-head",
                    "op": "recompute",
                    "source": {"detector": "hd", "slot_start": 2, "slot_stop": 5},
                    "change": win_change,
                    "windows": copy.deepcopy(win_change["windows"]),
                    "preview_digest": old_win_digest,
                    "expected_head": old_head,
                },
            )
        assert exc.value.code == "head_conflict"
        assert len(store.list_reports(exp_id, "main")) == 1

        with pytest.raises(CommandError) as exc:
            svc.submit_command(
                exp_id,
                "main",
                {
                    "command_id": "rc39-old-digest",
                    "op": "recompute",
                    "source": {"detector": "hd", "slot_start": 2, "slot_stop": 5},
                    "change": win_change,
                    "windows": copy.deepcopy(win_change["windows"]),
                    "preview_digest": old_win_digest,
                    "expected_head": _expected_head(store, exp_id),
                },
            )
        assert exc.value.code == "stale_preview"
        assert len(store.list_reports(exp_id, "main")) == 1
    finally:
        reset_default_service()
        store.close()


def test_command_service_recompute_delay_unsupported_frozen_change(tmp_path: Path) -> None:
    exp_id = "p88-dly39"
    store, _ = _build_engineering_store(tmp_path, exp_id=exp_id, slots=6)
    svc = CommandService(store)
    try:
        before_count = len(store.list_experiments())
        branch = store.get_branch("main", exp_id)
        delay_change = {"kind": "delay", "instance": "dly", "value": 3, "effective_from_slot": 0}
        plan = plan_recompute(
            store,
            {"experiment_id": exp_id, "branch": "main"},
            delay_change,
        )
        assert plan.requires_new_experiment is True
        assert plan.category == "delay"
        with pytest.raises(CommandError) as exc:
            svc._validate_recompute(
                exp_id,
                branch,
                {"change": delay_change, "preview_digest": plan_digest(plan)},
            )
        assert exc.value.code == "derived_experiment_unsupported"
        assert len(store.list_experiments()) == before_count

        # 不存在的 delay 实例 -> 真实 RecomputeError 转为 CommandError，不写入
        bad_delay = {"kind": "delay", "instance": "missing", "value": 3, "effective_from_slot": 0}
        with pytest.raises(CommandError):
            svc._validate_recompute(exp_id, branch, {"change": bad_delay})
        assert len(store.list_experiments()) == before_count
    finally:
        store.close()
