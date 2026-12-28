"""P8.8 iter31: 覆盖 experiment_export.compare_report/_branch_rows_for_comparison
与 experiment_recompute.recompute_readout 前置校验拒绝分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.experiment_export import _branch_rows_for_comparison, compare_report
from cvsim.lab.experiment_recompute import RecomputeError, RecomputePlan, recompute_readout


def test_branch_rows_for_comparison_and_compare_report() -> None:
    rows = [
        {"kind": "other", "payload": {}},
        {"kind": "window", "payload": "not-a-map"},
        {
            "kind": "window",
            "channel": "ch0",
            "slot": 0,
            "payload": {"start_s": "bad", "stop_s": 1.0},
        },
        {
            "kind": "window",
            "channel": "ch0",
            "slot": 0,
            "setting": "s0",
            "commit_id": "c1",
            "payload": {
                "detector": "hd1",
                "name": "w1",
                "start_s": 0.0,
                "stop_s": 10e-9,
                "valid": True,
                "value": 0.5,
                "unit": "V",
            },
        },
        {
            "kind": "window",
            "channel": "ch0",
            "slot": 0,
            "setting": "s0",
            "commit_id": "c2",
            "payload": {
                "detector": "hd1",
                "name": "w1",
                "start_s": 0.0,
                "stop_s": 10e-9,
                "valid": False,
                "reason": "saturated",
            },
        },
        {
            "kind": "record",
            "channel": "hd1",
            "slot": 0,
            "setting": "s0",
            "commit_id": "c1",
            "payload": {"instance": "hd1", "slot": 0, "op": "homodyne", "value": 1.25},
        },
        {
            "kind": "record",
            "channel": "other",
            "slot": 0,
            "setting": "s0",
            "commit_id": "c1",
            "payload": {"instance": "hd2", "slot": 0, "op": "homodyne", "value": True},
        },
    ]
    out_all = _branch_rows_for_comparison(rows, "left")
    assert len(out_all) == 3

    out_filt = _branch_rows_for_comparison(rows, "left", channel_filter="hd1")
    assert len(out_filt) == 2
    # 后提交的 c2 覆盖 c1 的 window 行
    win_row = next(v for v in out_filt.values() if v["kind"] == "window")
    assert win_row["commit_id"] == "c2"
    assert win_row["valid"] is False
    assert win_row["value"] is None

    # compare_report: 含 recompute metadata 与非法 slot_period_s fallback
    rep = compare_report(
        {
            "source": {"slot_period_s": "not-a-float"},
            "recompute": {"model_effective_slot": 2},
            "rows": [],
        }
    )
    assert rep["summary"]["first_affected"]["slot"] == 2
    assert rep["summary"]["first_affected"]["time_s"] is None

    rep2 = compare_report(
        {
            "source": {"slot_period_s": 40e-9},
            "recompute": {"history_start_slot": 1},
            "rows": [],
        },
        slot_period_s=40e-9,
    )
    assert rep2["summary"]["first_affected"]["slot"] == 1
    assert rep2["summary"]["first_affected"]["time_s"] == pytest.approx(40e-9)


def _fake_plan(**overrides) -> RecomputePlan:
    base = {
        "version": "recompute_v1",
        "experiment_id": "e1",
        "branch_id": "b1",
        "branch": "main",
        "commit_id": "c1",
        "commit_version": 1,
        "prepared_fingerprint": "fp",
        "engineering_fingerprint": "efp",
        "prepared_identity": "pid",
        "setting": "s0",
        "category": "readout",
        "execution": "local",
        "change_summary": {"channel": "ch0", "patch": {}},
        "change_digest": "dig",
        "first_affected_slot": 0,
        "first_affected_event": None,
        "first_affected_time_s": None,
        "model_effective_slot": 0,
        "history_start_slot": 0,
        "checkpoint_slot": None,
        "checkpoint_commit_id": None,
        "checkpoint_status": "none",
        "checkpoint_pending_ideal_slots": (),
        "replay_prefix_range": None,
        "recompute_range": (0, 2),
        "output_range": (0, 2),
        "affected_channels": ("ch0",),
        "affected_controls": (),
        "requires_feedback_recompute": False,
        "requires_new_branch": False,
        "requires_new_experiment": False,
        "pairing": {"paired": True},
        "random_policy": "same",
        "budget": {},
        "fallback_reason": None,
        "feasible": True,
        "committed_position": {},
        "invalidation": None,
        "preview_kind": "readout_only",
        "operation": "recompute",
    }
    base.update(overrides)
    return RecomputePlan(**base)


def test_recompute_readout_precheck_rejections() -> None:
    store = SimpleNamespace()
    with pytest.raises(RecomputeError) as exc:
        recompute_readout(store, "not-a-plan")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_request"

    for overrides, code in (
        ({"category": "window"}, "not_readout_recompute"),
        ({"feasible": False, "fallback_reason": "custom_no"}, "custom_no"),
        ({"execution": "branch"}, "recompute_not_ready"),
        ({"requires_feedback_recompute": True}, "requires_feedback_recompute"),
    ):
        with pytest.raises(RecomputeError) as exc:
            recompute_readout(store, _fake_plan(**overrides))  # type: ignore[arg-type]
        assert exc.value.code == code

    no_eng_store = SimpleNamespace(get_engineering_prepared=lambda _eid: None)
    with pytest.raises(RecomputeError) as exc:
        recompute_readout(no_eng_store, _fake_plan())  # type: ignore[arg-type]
    assert exc.value.code == "engineering_experiment_required"
