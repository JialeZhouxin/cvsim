"""P8.8 iter34: 覆盖 experiment_session.pause/resume/finish 与
experiment_store.verify_branch/query_waveforms_bounded 的校验分支。"""

from __future__ import annotations

import pytest

from cvsim.lab.experiment_session import (
    SessionError,
    finish_session,
    open_session,
    pause_session,
    resume_session,
)
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.network_io import parse_design


def _make_session():
    raw = {
        "schema": "optical_network_v1",
        "design_id": "sess_p88",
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
    return open_session(prepared)


def test_session_pause_resume_finish_branches() -> None:
    with pytest.raises(TypeError):
        pause_session("bad")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        resume_session("bad")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        finish_session("bad", "cancelled")  # type: ignore[arg-type]

    sess = _make_session()
    with pytest.raises(SessionError) as exc:
        resume_session(sess)
    assert exc.value.code == "session_not_paused"

    paused = pause_session(sess).session
    assert paused.phase == "paused"
    # 重复暂停幂等
    assert pause_session(paused).session.phase == "paused"
    resumed = resume_session(paused).session
    assert resumed.phase != "paused"

    with pytest.raises(SessionError) as exc:
        finish_session(resumed, "bogus")
    assert exc.value.code == "invalid_reason"
    with pytest.raises(SessionError) as exc:
        finish_session(resumed, "completed")
    assert exc.value.code == "session_incomplete"
    with pytest.raises(SessionError) as exc:
        finish_session(resumed, "cancelled", drain_to=0)
    assert exc.value.code == "invalid_drain"

    cancelled = finish_session(resumed, "cancelled").session
    assert cancelled.phase == "cancelled"
    with pytest.raises(SessionError) as exc:
        pause_session(cancelled)
    assert exc.value.code == "session_finished"
    with pytest.raises(SessionError) as exc:
        finish_session(cancelled, "cutoff")
    assert exc.value.code == "session_finished"


def test_store_verify_branch_and_query_waveforms_bounded_errors(tmp_path) -> None:
    store = ExperimentStore(tmp_path / "st_p88.db")
    sess = _make_session()
    store.create_experiment("e1", sess.prepared)
    bid = store.get_branch("main", "e1")["branch_id"]

    # 空分支 verify_branch
    v_empty = store.verify_branch(bid, "e1")
    assert v_empty["ok"] is True
    assert v_empty["head_commit_id"] is None

    # query_waveforms_bounded 参数校验
    for kwargs, code in (
        ({"limit": 0}, "invalid_limit"),
        ({"limit": True}, "invalid_limit"),
        ({"slot_start": -1}, "invalid_range"),
        ({"slot_stop": True}, "invalid_range"),
        ({"slot_start": 5, "slot_stop": 2}, "invalid_range"),
    ):
        with pytest.raises(StoreError) as exc:
            store.query_waveforms_bounded("e1", bid, **kwargs)
        assert exc.value.code == code

    # 空分支合法查询返回 no_commit 或空 blocks
    try:
        res = store.query_waveforms_bounded("e1", bid, limit=10)
        assert res["blocks"] == []
    except StoreError as exc:
        assert exc.code == "no_commit"
