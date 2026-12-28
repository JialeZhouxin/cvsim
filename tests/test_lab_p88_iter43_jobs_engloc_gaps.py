"""P8.8 iter43: 覆盖 network_jobs.results 后半段与
engineering_local._apply_channel_overrides 校验分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.engineering_local import LocalRefinementError, _apply_channel_overrides
from cvsim.lab.network_jobs import NetworkJobManager
from cvsim.tdm.response import ResponsePlan
from cvsim.tdm.timebase import SampleClock


def test_network_jobs_results_channels_and_paging() -> None:
    mgr = NetworkJobManager()
    q_target = SimpleNamespace(name="t0")
    q = SimpleNamespace(name="q0", targets=(q_target,))
    srun = SimpleNamespace(name="s0", total_slots=4, queries=(q,))
    design = SimpleNamespace(observations={"targets": [{"name": "t0", "unit": "V"}]})
    prepared = SimpleNamespace(
        design=design,
        design_id="d1",
        revision=0,
        fingerprint="fp",
        mode="theory",
        history="full",
        total_slots=4,
        setting_runs=(srun,),
    )
    mgr._setting_identities = lambda _p: {"s0": "sid"}  # type: ignore[method-assign]
    fake_job = SimpleNamespace(
        run_id="r1",
        prepared=prepared,
        metadata={"note": "ok"},
        progress={"s0": {"status": "done", "completed_slots": 4, "last_slot": 3, "total_slots": 4}},
        records=[
            {"setting": "other", "slot": 0, "_seq": 0},
            {"setting": "s0", "slot": 0, "_seq": 1, "value": 0.1},
            {"setting": "s0", "slot": 1, "_seq": 2, "value": 0.2},
        ],
        moments=[
            {"setting": "other", "_seq": 0, "valid": True},
            {"setting": "s0", "_seq": 1, "start_slot": 10, "end_slot": 12, "valid": True},
            {"setting": "s0", "_seq": 2, "start_slot": 0, "end_slot": 2, "valid": True},
            {"setting": "s0", "_seq": 3, "reason": "not_started", "valid": False},
        ],
        retained=[
            {"setting": "other", "slot": 0, "_seq": 0},
            {
                "setting": "s0",
                "slot": 0,
                "_seq": 1,
                "mode_keys": ["a"],
                "output_keys": ["oa"],
                "mean": [0.0, 0.0],
                "covariance": [[0.5, 0.0], [0.0, 0.5]],
            },
            {
                "setting": "s0",
                "slot": 0,
                "_seq": 2,
                "mode_keys": ["a", "b"],
                "output_keys": ["oa", "ob"],
                "mean": [1.0, 2.0, 3.0, 4.0],
                "covariance": [
                    [1.0, 0.0, 0.0, 0.0],
                    [0.0, 2.0, 0.0, 0.0],
                    [0.0, 0.0, 3.0, 0.0],
                    [0.0, 0.0, 0.0, 4.0],
                ],
            },
        ],
    )
    mgr._lookup_locked = lambda _rid, _now: fake_job  # type: ignore[method-assign]

    # records 分页（带 next_cursor 和 cursor 重入）
    r_p1 = mgr.results("r1", channel="records", setting="s0", limit=1)
    assert len(r_p1["items"]) == 1
    assert r_p1["next_cursor"] is not None
    assert r_p1["valid"] is True
    r_p2 = mgr.results("r1", channel="records", setting="s0", limit=1, cursor=r_p1["next_cursor"])
    assert len(r_p2["items"]) == 1
    assert r_p2["next_cursor"] is None

    # moments 通道（含 not_started 与区间过滤、target_units）
    r_mom = mgr.results("r1", channel="moments", setting="s0", start_slot=0, end_slot=4)
    assert r_mom["total_items"] == 2
    assert r_mom["target_units"]["q0"]["t0"] == "V"
    assert r_mom["valid"] is False

    # retained 通道 + modes 投影（xxpp 重排）
    r_ret = mgr.results("r1", channel="retained", setting="s0", modes="b")
    assert r_ret["total_items"] == 1
    assert r_ret["items"][0]["mean"] == [2.0, 4.0]
    assert r_ret["items"][0]["ordering"] == "xxpp"

    # 空结果 => valid=None
    r_empty = mgr.results("r1", channel="records", setting="s0", start_slot=3, end_slot=4)
    assert r_empty["valid"] is None


def test_apply_channel_overrides_rejections() -> None:
    clk = SampleClock(period_s=1e-9, name="c", version="v1")
    resp = ResponsePlan(kind="identity", dt=1e-9, dc_gain=1.0, unit="V")
    ch = SimpleNamespace(
        clock=clk,
        response_plan=resp,
        quantized=False,
        adc=None,
        run_plan=SimpleNamespace(slot_period_s=10e-9),
    )
    run = SimpleNamespace(primary="ch0", channels={"ch0": ch})

    # 空 overrides 直接返回
    out_run, meta = _apply_channel_overrides(run, None, start_slot=0, stop_slot=2)  # type: ignore[arg-type]
    assert out_run is run and meta["grid_changed"] is False

    for bad in (
        "not-a-map",
        {"missing": {}},
        {"ch0": "not-a-map"},
        {"ch0": {"bogus_key": 1}},
        {"ch0": {"clock": "bad"}},
        {"ch0": {"response_plan": "bad"}},
        {"ch0": {"response_plan": ResponsePlan(kind="identity", dt=2e-9, dc_gain=1.0, unit="V")}},
        {"ch0": {"reset_history": "yes"}},
        {"ch0": {"quantized": "yes"}},
        {"ch0": {"adc": {"bits": 8}, "quantized": False}},
    ):
        with pytest.raises(LocalRefinementError):
            _apply_channel_overrides(run, bad, start_slot=0, stop_slot=2)  # type: ignore[arg-type]

    # channel 无 response_plan
    ch_no_resp = SimpleNamespace(
        clock=clk,
        response_plan=None,
        quantized=False,
        adc=None,
        run_plan=SimpleNamespace(slot_period_s=10e-9),
    )
    with pytest.raises(LocalRefinementError) as exc:
        _apply_channel_overrides(
            SimpleNamespace(primary="ch0", channels={"ch0": ch_no_resp}),  # type: ignore[arg-type]
            {"ch0": {}},
            start_slot=0,
            stop_slot=2,
        )
    assert exc.value.code == "invalid_response_plan"
