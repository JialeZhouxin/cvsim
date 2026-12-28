"""P8.8 iter33: 覆盖 experiment_analysis._match_original/_original_window_rows
与 experiment_recompute.recompute_feedback_session 入口校验分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.experiment_analysis import _match_original, _original_window_rows
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    RecomputePlan,
    recompute_feedback_session,
)
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.errors import TdmError


def test_match_original_all_branches() -> None:
    req = {"name": "w1", "start_s": 0.0, "stop_s": 10e-9, "window_source_device": "int_a"}
    r_a = {
        "payload": {"name": "w1", "window_source_device": "int_a", "start_s": 0.0, "stop_s": 10e-9}
    }
    r_a2 = {
        "payload": {"name": "w1", "window_source_device": "int_a", "start_s": 0.0, "stop_s": 10e-9}
    }
    r_b = {
        "payload": {"name": "w1", "window_source_device": "int_b", "start_s": 0.0, "stop_s": 10e-9}
    }
    r_leg = {"payload": {"name": "w1", "start_s": 0.0, "stop_s": 10e-9}}
    r_other = {"payload": {"name": "w_other", "start_s": 0.0, "stop_s": 10e-9}}

    assert _match_original([r_a], {}, req, 0, 10e-9) == (r_a, None)
    assert _match_original([r_a, r_a2], {}, req, 0, 10e-9) == (None, "ambiguous_original_window")
    assert _match_original([r_leg], {}, req, 0, 10e-9) == (r_leg, None)
    assert _match_original([r_b, r_leg], {}, req, 0, 10e-9) == (None, "ambiguous_original_window")
    assert _match_original([r_b, {**r_b}], {}, req, 0, 10e-9) == (None, "original_window_missing")
    assert _match_original([], {}, req, 0, 10e-9) == (None, "original_window_missing")

    # 无 source_device：按 name -> interval -> 唯一回退
    req_ns = {"name": "w1", "start_s": 0.0, "stop_s": 10e-9}
    assert _match_original([r_leg], {}, req_ns, 0, 10e-9) == (r_leg, None)
    assert _match_original([r_leg, r_leg], {}, req_ns, 0, 10e-9) == (
        None,
        "ambiguous_original_window",
    )
    assert _match_original(
        [r_other], {}, {"name": "absent", "start_s": 0.0, "stop_s": 10e-9}, 0, 10e-9
    ) == (r_other, None)
    assert _match_original(
        [r_other, {"payload": {"name": "other2", "start_s": 0.0, "stop_s": 10e-9}}],
        {},
        {"name": "absent", "start_s": 0.0, "stop_s": 10e-9},
        0,
        10e-9,
    ) == (None, "ambiguous_original_window")
    assert _match_original(
        [
            {"payload": {"name": "x1", "start_s": 2e-9, "stop_s": 3e-9}},
            {"payload": {"name": "x2", "start_s": 4e-9, "stop_s": 5e-9}},
        ],
        {},
        {"name": "absent", "start_s": 0.0, "stop_s": 10e-9},
        0,
        10e-9,
    ) == (None, None)


def test_original_window_rows_warnings_and_filters() -> None:
    src = SimpleNamespace(
        experiment_id="e1",
        branch_id="b1",
        commit_id="c1",
        setting="s0",
        detector="hd1",
        slot_start=0,
        slot_stop=2,
        slot_period_s=10e-9,
    )

    class _ErrStore:
        def query_results(self, *args, **kwargs):
            raise TdmError("boom")

    rows_err, warns_err = _original_window_rows(_ErrStore(), src)  # type: ignore[arg-type]
    assert rows_err == {}
    assert "original_query_failed" in warns_err

    class _MixStore:
        def query_results(self, *args, **kwargs):
            return {
                "rows": [
                    {"payload": {"detector": "other", "start_s": 0.0, "stop_s": 10e-9}},
                    {"payload": {"detector": "hd1", "start_s": "bad", "stop_s": 10e-9}},
                    {"payload": {"detector": "hd1", "start_s": float("nan"), "stop_s": 10e-9}},
                    {"payload": {"detector": "hd1", "start_s": 50e-9, "stop_s": 60e-9}},
                    {
                        "commit_id": "c1",
                        "row_index": 0,
                        "payload": {"detector": "hd1", "start_s": 10e-9, "stop_s": 20e-9},
                    },
                ],
                "has_more": False,
                "next_cursor": None,
            }

    rows_ok, warns_ok = _original_window_rows(_MixStore(), src)  # type: ignore[arg-type]
    assert warns_ok == []
    assert list(rows_ok.keys()) == [1]


def _fb_plan(**overrides) -> RecomputePlan:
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
        "category": "window",
        "execution": "feedback_resim",
        "change_summary": {},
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
        "requires_feedback_recompute": True,
        "requires_new_branch": False,
        "requires_new_experiment": True,
        "pairing": {"paired": True},
        "random_policy": "same",
        "budget": {},
        "fallback_reason": None,
        "feasible": True,
        "committed_position": {},
        "invalidation": None,
        "preview_kind": "feedback_resim",
        "operation": "recompute",
    }
    base.update(overrides)
    return RecomputePlan(**base)


def test_recompute_feedback_session_entry_rejections(tmp_path) -> None:
    store = ExperimentStore(tmp_path / "fb_err.db")
    with pytest.raises(RecomputeError) as exc:
        recompute_feedback_session("bad", _fb_plan())  # type: ignore[arg-type]
    assert exc.value.code == "invalid_request"
    with pytest.raises(RecomputeError) as exc:
        recompute_feedback_session(store, "bad")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_request"
    with pytest.raises(RecomputeError) as exc:
        recompute_feedback_session(
            store, _fb_plan(category="layout", requires_feedback_recompute=False)
        )
    assert exc.value.code == "not_feedback_recompute"
    with pytest.raises(RecomputeError) as exc:
        recompute_feedback_session(store, _fb_plan(category="noop", preview_kind="original_record"))
    assert exc.value.code == "recompute_not_executable"
    with pytest.raises(RecomputeError) as exc:
        recompute_feedback_session(store, _fb_plan(feasible=False, fallback_reason="nope"))
    assert exc.value.code == "nope"
    from cvsim.lab.experiment_store import StoreError
    from cvsim.lab.network_run import prepare_run
    from cvsim.tdm.network_io import parse_design

    with pytest.raises(StoreError) as exc_s:
        recompute_feedback_session(store, _fb_plan())
    assert exc_s.value.code == "unknown_experiment"

    raw = {
        "schema": "optical_network_v1",
        "design_id": "non_eng",
        "network": {
            "clock_period_s": 40e-9,
            "bases": [{"name": "discrete_orthogonal", "kind": "discrete"}],
            "instances": [
                {"id": "s1", "kind": "vacuum", "basis": "discrete_orthogonal", "params": {}},
                {
                    "id": "h1",
                    "kind": "homodyne",
                    "basis": "discrete_orthogonal",
                    "params": {"phi": 0.0},
                },
            ],
            "connections": [{"id": "c1", "source": ["s1", "out"], "target": ["h1", "in"]}],
        },
        "run_defaults": {"acquisition_slots": 2},
    }
    prepared = prepare_run(
        parse_design(raw), {"mode": "sample", "acquisition_slots": 2, "warmup_slots": 0}
    )
    store.create_experiment("e1", prepared)
    with pytest.raises(RecomputeError) as exc:
        recompute_feedback_session(store, _fb_plan())
    assert exc.value.code == "engineering_experiment_required"
