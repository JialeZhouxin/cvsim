"""P8.8 round3: 真实端到端工程 v1 整包准备、CommandService 后台运行工程实验，
以及 plan_recompute(policy) 校验边界与 recompute_readout 对比拒绝分支。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_commands import CommandService
from cvsim.lab.experiment_recompute import RecomputeError, plan_recompute, recompute_readout
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.network_io import parse_design

P4 = Path(__file__).resolve().parent / "fixtures" / "p4"
P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _settings(slots: int = 3) -> dict[str, Any]:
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


def test_prepare_engineering_v1_bundle_and_worker_run(tmp_path: Path) -> None:
    # 直接传入 engineering_project_v1 整包，覆盖 unpack_engineering_project 入口
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc.pop("note", None)
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    doc["engineering"].setdefault("storage", {})["retain_waveforms"] = True
    run = prepare_engineering_run(doc, _settings(slots=3))
    assert "hd" in run.channels

    exp_id = "p88-r3-worker"
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    svc = CommandService(store)
    try:
        store.create_experiment(exp_id, run, engineering_run=run)
        # 先提交第 0 槽产生合法 head，再由后台 worker 续跑剩余 2 槽到完成
        s0 = open_session(run)
        tr0 = advance(s0)
        b0 = store.get_branch("main", exp_id)
        store.commit(
            {
                "experiment_id": exp_id,
                "branch_id": b0["branch_id"],
                "commit_id": b0["commit_id"],
                "version": b0["version"],
            },
            tr0,
        )
        receipt = svc.submit_command(
            exp_id,
            "main",
            {
                "command_id": "run-r3",
                "op": "run",
                "expected_head": _expected_head(store, exp_id),
            },
        )
        assert receipt.status in {"accepted", "running", "completed"}

        # 等待后台 worker 完成 3 槽工程采集（包含 eng_records/eng_windows/eng_waveforms）
        deadline = time.monotonic() + 30.0
        final_cmd = None
        while time.monotonic() < deadline:
            final_cmd = svc.get_command(exp_id, "main", "run-r3")
            if final_cmd.status in {"completed", "failed", "cancelled", "paused"}:
                break
            time.sleep(0.05)
        assert final_cmd is not None
        assert final_cmd.status == "completed", final_cmd.to_dict()

        branch = store.get_branch("main", exp_id)
        session = store.load_committed(branch["branch_id"])
        assert session.phase == "completed"
        assert session.completed_slots == 3
        win_rows = store.query_results(exp_id, "main", kind="window", limit=50)["rows"]
        assert len(win_rows) == 3
    finally:
        store.close()


def test_plan_recompute_policy_guards_and_readout_comparison_reasons(tmp_path: Path) -> None:
    # 1. 前馈实验上的 policy 边界校验（过去槽、超界、非法随机策略）
    raw = json.loads((P4 / "feedforward_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = 5
    prepared = prepare_run(parse_design(raw), {})
    ff_store = ExperimentStore(tmp_path / "ff-r3.db")
    try:
        ff_store.create_experiment("ff-r3", prepared)
        session = open_session(prepared)
        for _ in range(2):
            transition = advance(session)
            session = transition.session
            branch = ff_store.get_branch("main", "ff-r3")
            ff_store.commit(
                {
                    "experiment_id": "ff-r3",
                    "branch_id": branch["branch_id"],
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                },
                transition,
            )

        # 过去槽位 -> policy_in_past
        with pytest.raises(RecomputeError) as exc:
            plan_recompute(
                ff_store,
                {"experiment_id": "ff-r3", "branch": "main"},
                {
                    "kind": "policy",
                    "effective_from_slot": 0,
                    "policy_patch": {"controls": {"hd_i.phi": {"gain": 2.0}}},
                },
            )
        assert exc.value.code == "policy_in_past"

        # 超出总槽数 -> no_future_slots
        with pytest.raises(RecomputeError) as exc:
            plan_recompute(
                ff_store,
                {"experiment_id": "ff-r3", "branch": "main"},
                {
                    "kind": "policy",
                    "effective_from_slot": 99,
                    "policy_patch": {"controls": {"hd_i.phi": {"gain": 2.0}}},
                },
            )
        assert exc.value.code == "no_future_slots"

        # 非法随机策略 -> invalid_change
        with pytest.raises(RecomputeError) as exc:
            plan_recompute(
                ff_store,
                {"experiment_id": "ff-r3", "branch": "main"},
                {
                    "kind": "policy",
                    "effective_from_slot": 2,
                    "random_policy": "bogus",
                    "policy_patch": {"controls": {"hd_i.phi": {"gain": 2.0}}},
                },
            )
        assert exc.value.code == "invalid_change"

        # 合法 policy 计划（random_policy="independent"）
        plan = plan_recompute(
            ff_store,
            {"experiment_id": "ff-r3", "branch": "main"},
            {
                "kind": "policy",
                "effective_from_slot": 3,
                "random_policy": "independent",
                "policy_patch": {"controls": {"hd_i.phi": {"gain": 2.0}}},
            },
        )
        assert plan.category == "policy"
        assert plan.execution == "branch"
    finally:
        ff_store.close()

    # 2. 真实工程实验上的 recompute_readout 对比（篡改临时实验副本的 window 元数据以覆盖各失配原因）
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc.pop("note", None)
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    run = prepare_engineering_run(doc, _settings(slots=5))
    eng_store = ExperimentStore(tmp_path / "eng-r3.db")
    try:
        exp_id = "eng-r3"
        eng_store.create_experiment(exp_id, run, engineering_run=run)
        session = open_session(run)
        for _ in range(5):
            transition = advance(session)
            session = transition.session
            branch = eng_store.get_branch("main", exp_id)
            eng_store.commit(
                {
                    "experiment_id": exp_id,
                    "branch_id": branch["branch_id"],
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                },
                transition,
            )

        # 用 SQLite 直接构造各失配窗口元数据（真实查询路径，无 mock）
        variants = [
            (0, {"unit": None}, "unit_missing"),
            (1, {"unit": "A"}, "unit_mismatch"),
            (2, {"calibration_version": None}, "calibration_missing"),
            (3, {"calibration_version": "cal_other"}, "calibration_mismatch"),
            (4, {"reference_plane": None}, "reference_plane_missing"),
        ]
        for slot, patch, _ in variants:
            row = eng_store._conn.execute(
                "SELECT commit_id, row_index, payload_json FROM results "
                "WHERE experiment_id=? AND kind='window' AND slot=?",
                (exp_id, slot),
            ).fetchone()
            assert row is not None
            payload = json.loads(row[2])
            payload.update(patch)
            eng_store._conn.execute(
                "UPDATE results SET payload_json=? WHERE commit_id=? AND row_index=?",
                (json.dumps(payload), row[0], row[1]),
            )
        eng_store._conn.commit()

        plan_ro = plan_recompute(
            eng_store,
            {
                "experiment_id": exp_id,
                "branch": "main",
                "detector": "hd",
                "slot_start": 0,
                "slot_stop": 5,
            },
            {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
        )
        report = recompute_readout(eng_store, plan_ro).to_dict()
        reasons_by_slot = {
            int(r["slot"]): r["windows"][0]["difference_reason"] for r in report["rows"]
        }
        for slot, _, expected_reason in variants:
            assert reasons_by_slot[slot] == expected_reason
            assert report["rows"][slot]["windows"][0]["difference"] is None

        # 再验证 reference_plane_mismatch（保留原始 unit）
        orig_row0 = eng_store._conn.execute(
            "SELECT commit_id, row_index, payload_json FROM results "
            "WHERE experiment_id=? AND kind='window' AND slot=0",
            (exp_id,),
        ).fetchone()
        orig_unit = json.loads(
            eng_store._conn.execute(
                "SELECT payload_json FROM results "
                "WHERE experiment_id=? AND kind='window' AND slot=2",
                (exp_id,),
            ).fetchone()[0]
        )["unit"]
        p0 = json.loads(orig_row0[2])
        p0["unit"] = orig_unit
        p0["reference_plane"] = "optical_input"
        eng_store._conn.execute(
            "UPDATE results SET payload_json=? WHERE commit_id=? AND row_index=?",
            (json.dumps(p0), orig_row0[0], orig_row0[1]),
        )
        eng_store._conn.commit()

        plan_ro2 = plan_recompute(
            eng_store,
            {
                "experiment_id": exp_id,
                "branch": "main",
                "detector": "hd",
                "slot_start": 0,
                "slot_stop": 1,
            },
            {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
        )
        report2 = recompute_readout(eng_store, plan_ro2).to_dict()
        assert report2["rows"][0]["windows"][0]["difference_reason"] == "reference_plane_mismatch"
    finally:
        eng_store.close()
