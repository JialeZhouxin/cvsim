"""T3 — 有界运行、延时队列、快照续接（V04b、V13a）。

详细模式保留 P1 的历史语义；有界模式在已提交槽末释放无引用历史，但每一次
``StepResult`` 的本步增量（事件、读数、切片、统计结果）必须完整交付。这里
同时验证长延时 1/127/128 的真实返回、第 127 槽末/控制生效前快照续接、旧句柄
拒绝复活与通用延时队列的乱序语义。
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig, config_fingerprint, validate_config
from cvsim.tdm.errors import ConfigMismatchError, RunError, StateError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import EventKey, InputState
from cvsim.tdm.runtime import (
    drain,
    initialize,
    resume,
    snapshot,
    step_slot,
    warmup,
)
from cvsim.tdm.state import TdmState
from cvsim.tdm.xingqi import XingqiSpec, build_xingqi_network
from tests.tdm_helpers import (
    assert_slices_close,
    conditional_network,
    feedforward_measure_network,
    two_path_loop,
)


def _fast(**kwargs):
    base = {
        "measurement_mode": "mean",
        "observe": (),
        "gate_impl": "local",
        "check_policy": "slot",
    }
    base.update(kwargs)
    return RunConfig(**base)


def _run(plan, config, slots, state=None):
    if state is None:
        state = initialize(plan, config)
    events = []
    records = []
    slices = []
    for _ in range(slots):
        result = step_slot(plan, state)
        state = result.state
        events.extend(result.events)
        records.extend(result.records)
        slices.extend(result.slices)
    return state, events, records, slices


def _xingqi_plan(long_delay=4, **spec_changes):
    spec = replace(
        XingqiSpec.for_case("baseline"),
        long_delay=long_delay,
        readout_offset=128,
        **spec_changes,
    )
    return compile_network(build_xingqi_network(spec, quadrature="x"))


def test_observe_empty_still_keeps_p1_history():
    """只关切片不会变成有界：默认 history='full' 仍累积全部历史容器。"""

    plan = compile_network(two_path_loop(d=3))
    config = RunConfig(measurement_mode="mean", observe=())
    state = initialize(plan, config)
    assert state.config.history == "full"
    first = step_slot(plan, state).state
    counts_1 = (
        len(first.logs),
        len(first.readouts),
        len(first.consumed),
        len(first.named_outputs),
        len(first.tdm.records),
    )
    assert counts_1[0] > 0 and counts_1[1] == 1 and counts_1[2] == 1
    # 空切片只说明 slices 为空；其余 P1 历史容器继续增长。
    assert first.slices == {}
    for _ in range(3):
        first = step_slot(plan, first).state
    counts_2 = (
        len(first.logs),
        len(first.readouts),
        len(first.consumed),
        len(first.named_outputs),
        len(first.tdm.records),
    )
    assert counts_2[0] > counts_1[0]
    assert counts_2[1] == counts_1[1] + 3
    assert counts_2[2] == counts_1[2] + 3
    assert counts_2[3] > counts_1[3]
    # 已消费的模式记录（tombstone）仍留在历史表里。
    assert len(first.tdm.records) > first.tdm.nmode


def test_bounded_run_releases_unreferenced_history():
    """同一网络递增长度：有界槽末只剩活跃/在途模式与最小历史。"""

    plan = _xingqi_plan(long_delay=4)
    full_cfg = _fast()
    bounded_cfg = _fast(history="bounded")
    delay_tail = sum(plan.delays.values())
    assert delay_tail == 5
    for slots in (6, 12, 24):
        state, events, records, _slices = _run(plan, bounded_cfg, slots)
        assert state.slot == slots - 1 and not state.slot_open
        assert state.logs == []
        assert state.readouts == {}
        assert state.consumed == set()
        assert state.named_outputs == {}
        assert state.slices == {}
        assert state.delay_available == {}
        # 只留活模式：稳态槽末恰好 1 条短臂 + d 条长臂在途。
        assert state.tdm.nmode == delay_tail
        assert set(state.tdm.records) == set(state.tdm.mode_ids)
        assert sum(1 for _ in state.tdm.in_flight) == delay_tail
        assert state.container_peaks["tdm_records"] > delay_tail
        # 增量交付完整：与详细模式同长度输出逐项相等。
        full_state, full_events, full_records, _ = _run(plan, full_cfg, slots)
        assert events == list(full_state.logs)
        assert events == full_events
        assert {record.key: record.value for record in records} == full_state.readouts
        assert {record.key: record.value for record in records} == {
            record.key: record.value for record in full_records
        }
        assert len(records) == 4 * slots  # 每槽四个零差
        np.testing.assert_allclose(
            state.tdm.state.V, full_state.tdm.state.V, atol=1e-12, rtol=0
        )
        np.testing.assert_allclose(
            state.tdm.state.rbar, full_state.tdm.state.rbar, atol=1e-12, rtol=0
        )


def test_bounded_rejects_observe_keep_feedforward_and_expanded():
    """有界模式明确拒绝无法安全回收的组合，不悄悄忽略用户的请求。"""

    loop_plan = compile_network(two_path_loop())
    with pytest.raises(RunError, match="observe"):
        initialize(loop_plan, RunConfig(history="bounded", observe=("slot_end",)))
    with pytest.raises(RunError, match="keep"):
        initialize(
            compile_network(conditional_network(measurement_kind="homodyne")),
            RunConfig(history="bounded", observe=()),
        )
    with pytest.raises(RunError, match="feed-forward"):
        initialize(
            compile_network(feedforward_measure_network()),
            RunConfig(history="bounded", observe=()),
        )
    with pytest.raises(RunError, match="bounded history"):
        run_expanded(
            loop_plan, 2, RunConfig(measurement_mode="mean", history="bounded", observe=())
        )
    for override in (
        {"history": "unbounded"},
        {"gate_impl": "magic"},
        {"check_policy": "loose"},
    ):
        cfg = RunConfig(**override)  # type: ignore[arg-type]
        with pytest.raises(RunError):
            validate_config(loop_plan, cfg)
    # 三个选项分别进入指纹：任何一个改变都必须得到不同的配置版本。
    base = _fast()
    fingerprints = {
        config_fingerprint(loop_plan, base),
        config_fingerprint(loop_plan, replace(base, history="bounded")),
        config_fingerprint(loop_plan, replace(base, gate_impl="dense")),
        config_fingerprint(loop_plan, replace(base, check_policy="strict")),
    }
    assert len(fingerprints) == 4


def test_warmup_and_drain_deliver_all_increments_before_release():
    """多槽 warmup/drain 在逐槽回收时仍返回完整的事件、读数与切片增量。"""

    plan = compile_network(two_path_loop(d=3))
    full_cfg = _fast()
    bounded_cfg = _fast(history="bounded")
    full_warm = warmup(plan, initialize(plan, full_cfg), 4)
    bounded_warm = warmup(plan, initialize(plan, bounded_cfg), 4)
    assert bounded_warm.state.logs == []
    assert bounded_warm.state.slot == full_warm.state.slot == 3
    assert list(bounded_warm.events) == list(full_warm.events)
    assert len(bounded_warm.events) == len(full_warm.state.logs) > 0
    assert {r.key: r.value for r in bounded_warm.records} == full_warm.state.readouts
    assert len(bounded_warm.records) == 4
    assert bounded_warm.slices == ()
    assert full_warm.slices == ()

    # 从各自 warmup 结果继续 drain 到排他截止槽 7，增量与最终态都一致。
    full_out = drain(plan, full_warm.state, 7)
    bounded_out = drain(plan, bounded_warm.state, 7)
    assert bounded_out.state.slot == full_out.state.slot == 6
    assert list(bounded_out.events) == list(full_out.events)
    assert {r.key: r.value for r in bounded_out.records} == {
        r.key: r.value for r in full_out.records
    }
    assert bounded_out.state.logs == []
    np.testing.assert_allclose(
        bounded_out.state.tdm.state.V, full_out.state.tdm.state.V, atol=1e-12, rtol=0
    )
    # 一次 step_slot 的增量也不会因槽末回收而丢失。
    single = step_slot(plan, bounded_out.state)
    assert single.state.slot == 7
    assert len(single.events) > 0 and len(single.records) == 1
    assert single.state.logs == []


def test_bounded_snapshot_resume_matches_uninterrupted_and_rejects_other_policy():
    """有界运行快照后两条分支与不中断轨迹逐项一致；跨策略恢复被拒绝。"""

    plan = _xingqi_plan(long_delay=4)
    config = _fast(history="bounded", measurement_mode="sample", seed=11, repeat=2)
    straight = initialize(plan, config)
    straight_results = []
    for _ in range(10):
        result = step_slot(plan, straight)
        straight_results.append(result)
        straight = result.state
    snap = snapshot(straight_results[5].state)
    snap_state = snap.tdm.state.V.copy()
    branch_a = resume(plan, snap, config=config)
    branch_b = resume(plan, snap)
    assert branch_a.tdm.state is not snap.tdm.state
    a_results = []
    b_results = []
    for index in range(4):
        a = step_slot(plan, branch_a)
        b = step_slot(plan, branch_b)
        branch_a, branch_b = a.state, b.state
        a_results.append(a)
        b_results.append(b)
        assert list(a.events) == list(straight_results[6 + index].events)
        assert [(r.key, r.value) for r in a.records] == [
            (r.key, r.value) for r in straight_results[6 + index].records
        ]
        assert list(b.events) == list(a.events)
    # 原快照不被任何续接修改。
    np.testing.assert_array_equal(snap.tdm.state.V, snap_state)
    assert snap.logs == [] and snap.slot == straight_results[5].state.slot
    np.testing.assert_allclose(
        branch_a.tdm.state.V, straight.tdm.state.V, atol=1e-12, rtol=0
    )
    assert branch_a.tdm.mode_ids == straight.tdm.mode_ids
    assert branch_a.slot == straight.slot
    # 跨策略/配置恢复必须拒绝。
    with pytest.raises(ConfigMismatchError):
        resume(plan, branch_a, config=replace(config, history="full"))
    with pytest.raises(ConfigMismatchError):
        resume(plan, branch_a, config=replace(config, check_policy="strict"))
    with pytest.raises(ConfigMismatchError):
        resume(plan, branch_a, config=replace(config, gate_impl="dense"))


def test_bounded_compaction_rejects_stale_handles_and_cannot_revive_ids():
    """回收失效记录后旧句柄仍被拒绝；旧模式 ID 不能再次注入。"""

    plan = compile_network(two_path_loop(d=2))
    config = _fast(history="bounded")
    state = initialize(plan, config)
    result = step_slot(plan, state)
    state = result.state
    consumed = next(
        log.mode
        for log in result.events
        if log.action == "consume" and log.mode is not None and log.mode.instance == "src"
    )
    assert consumed not in state.tdm.records
    with pytest.raises(StateError):
        state.tdm.status(consumed)
    with pytest.raises(StateError):
        state.tdm.physical(consumed)
    with pytest.raises(StateError):
        state.tdm.inject(consumed, InputState.vacuum())
    for _ in range(3):
        state = step_slot(plan, state).state
    assert set(state.tdm.records) == set(state.tdm.mode_ids)
    with pytest.raises(StateError):
        state.tdm.inject(consumed, InputState.vacuum())


def test_initial_vacuum_batch_matches_sequential_construction():
    """批量初始真空与 P1 逐个 add_single + move_to_in_flight 完全一致。"""

    delays = {"dly": 3, "other": 2}
    batch = TdmState.with_initial_vacuum(delays)
    sequential = TdmState.empty()
    for delay_id, count in sorted(delays.items()):
        for position in range(count):
            mode = EventKey(delay_id, "inflight", position, "initial")
            sequential.add_single(mode, GaussianState.vacuum(1))
            sequential.move_to_in_flight(mode, delay_id, position)
    assert batch.mode_ids == sequential.mode_ids
    assert batch.in_flight == sequential.in_flight
    assert batch.records == sequential.records
    np.testing.assert_array_equal(batch.state.V, sequential.state.V)
    np.testing.assert_array_equal(batch.state.rbar, sequential.state.rbar)
    assert batch.nmode == 5
    assert [e.sequence for e in batch.in_flight] == [
        e.sequence for e in sequential.in_flight
    ]


def test_generic_delay_queue_supports_out_of_order_and_missed_arrival_rejection():
    """通用队列允许乱序入队，同槽按 sequence 弹出，遗漏到达与重复入队仍拒绝。"""

    tdm = TdmState.empty()
    modes = [EventKey("s", "out", i, "coherent") for i in range(3)]
    for index, mode in enumerate(modes):
        tdm.inject(mode, InputState.coherent(0.1 * (index + 1)))
    # 乱序入队：m0 due 5、m1/m2 due 2。
    tdm.move_to_in_flight(modes[0], "q", 5)
    tdm.move_to_in_flight(modes[1], "q", 2)
    tdm.move_to_in_flight(modes[2], "q", 2)
    assert [(e.mode, e.due_slot) for e in tdm.in_flight] == [
        (modes[1], 2),
        (modes[2], 2),
        (modes[0], 5),
    ]
    assert tdm.pop_due("q", 0) == ()
    assert tdm.pop_due("q", 2) == (modes[1], modes[2])
    assert tdm.status(modes[1]) == "active"
    # 已在途的模式不能再入队；重新入队激活模式是合法的。
    with pytest.raises(StateError):
        tdm.move_to_in_flight(modes[0], "q", 6)
    tdm.move_to_in_flight(modes[1], "q", 4)
    assert tdm.pop_due("q", 4) == (modes[1],)
    # 到 6 时 due 5 的模式被遗漏 → 拒绝且队列保持不变。
    with pytest.raises(StateError, match="missed"):
        tdm.pop_due("q", 6)
    assert tdm.status(modes[0]) == "in_flight"
    assert tdm.pop_due("q", 5) == (modes[0],)
    # 同一到期槽的多个模式按插入 sequence 排序。
    tdm.move_to_in_flight(modes[0], "q", 9)
    tdm.move_to_in_flight(modes[2], "q", 9)
    assert tdm.pop_due("q", 9) == (modes[0], modes[2])


def _pulse_run(plan, long_delay, input_slot=0):
    config = _fast(
        measurement_mode="mean",
        inputs={"S1": {input_slot: InputState.coherent(0.35)}},
    )
    state = initialize(plan, config)
    arrivals = {}
    short_arrivals = {}
    readouts = {}
    write_long = None
    write_short = None
    saw_in_flight_mid = False
    for slot in range(long_delay + 1):
        result = step_slot(plan, state)
        state = result.state
        for log in result.events:
            if log.action == "delay_write" and log.slot == input_slot:
                if log.instance == "DELAY_long":
                    write_long = log
                elif log.instance == "DELAY_short":
                    write_short = log
            if log.action == "arrive" and log.instance == "DELAY_long":
                arrivals[log.slot] = log
            if log.action == "arrive" and log.instance == "DELAY_short":
                short_arrivals[log.slot] = log
        for record in result.records:
            readouts[record.key] = record.value
        if slot == long_delay - 1:
            assert write_long is not None
            in_flight = {(e.mode, e.due_slot) for e in state.tdm.in_flight}
            assert (write_long.mode, long_delay) in in_flight
            assert state.tdm.status(write_long.mode) == "in_flight"
            saw_in_flight_mid = True
    assert saw_in_flight_mid
    assert write_long is not None and write_short is not None
    assert write_long.due_slot == long_delay
    assert write_short.due_slot == 1
    assert short_arrivals[0].mode == EventKey("DELAY_short", "inflight", 0, "initial")
    assert short_arrivals[1].mode == write_short.mode
    # 第 0 槽写入的脉冲在 long_delay 槽才返回，不提前、不覆盖。
    for slot in range(long_delay + 1):
        arrive = arrivals[slot]
        assert arrive.due_slot == slot
        if slot < long_delay:
            expected = EventKey("DELAY_long", "inflight", slot, "initial")
            assert arrive.mode == expected
            assert arrive.mode != write_long.mode
        else:
            assert arrive.mode == write_long.mode
    assert state.slot == long_delay and not state.slot_open
    return state, readouts, write_long, arrivals, write_short


def test_xingqi_128_and_127_slot_actual_routing_boundaries():
    """真实长延时：d=128/127 时第 0 槽脉冲分别在 128/127 返回并进入读出。"""

    for long_delay in (128, 127):
        plan = _xingqi_plan(
            long_delay=long_delay, squeeze_r=(0.0, 0.0, 0.0, 0.0)
        )
        state, readouts, write_long, arrivals, _write_short = _pulse_run(
            plan, long_delay
        )
        # 返回槽的输出读数包含脉冲；脉冲到达前同端口的均值读数仍为 0。
        key_at_return = EventKey("HD_C", "out", long_delay, "homodyne")
        assert key_at_return in readouts
        assert abs(float(readouts[key_at_return])) > 1e-3
        before = [
            value
            for key, value in readouts.items()
            if key.slot == long_delay - 1 and key.instance in {"HD_C", "HD_D"}
        ]
        assert before and all(abs(float(value)) < 1e-12 for value in before)
        assert arrivals[long_delay].mode == write_long.mode


def test_feedforward_snapshot_before_control_effective_and_after_recycle():
    """详细模式：读出后、控制生效前、控制消费后快照续接与不中断一致。"""

    plan = compile_network(
        feedforward_measure_network(visible_after=1, control_delay=1, initial_angle=0.0)
    )
    config = RunConfig(measurement_mode="mean", gate_impl="local", check_policy="slot")
    straight = initialize(plan, config)
    straight_slices = []
    for _ in range(6):
        result = step_slot(plan, straight)
        straight = result.state
        straight_slices.append(straight.slices[(straight.slot, "slot_end")])

    # 槽 0 末：读出已提交、控制已排队但尚未到生效槽 2。
    snap0 = snapshot(initialize(plan, config))
    r0 = step_slot(plan, snap0)
    snap_after_readout = snapshot(r0.state)
    assert len(snap_after_readout.pending_controls) >= 1
    assert any(entry.target_slot == 2 for entry in snap_after_readout.pending_controls)
    assert all(entry.target_slot >= 2 for entry in snap_after_readout.pending_controls)
    # 槽 1 末：控制仍待生效（目标槽 2）。
    r1 = step_slot(plan, snap_after_readout)
    snap_before_effective = snapshot(r1.state)
    assert len(snap_before_effective.pending_controls) >= 1
    assert any(entry.target_slot == 2 for entry in snap_before_effective.pending_controls)
    # 续接两槽：槽 2 生效并被消费，结果与不中断一致。
    resumed = resume(plan, snap_before_effective)
    branch_slices = [snap_before_effective.slices[(snap_before_effective.slot, "slot_end")]]
    for _ in range(4):
        result = step_slot(plan, resumed)
        resumed = result.state
        branch_slices.append(resumed.slices[(resumed.slot, "slot_end")])
    for slot in range(2, 6):
        assert_slices_close(branch_slices[slot - 1], straight_slices[slot])
    assert all(entry.target_slot > resumed.slot for entry in resumed.pending_controls)
    # 原快照不因续接改变。
    assert len(snap_before_effective.pending_controls) >= 1
    assert snap_before_effective.slot == 1
