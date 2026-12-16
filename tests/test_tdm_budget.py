"""T7 — 流式预算估算与分配前拒绝（V13a 预算部分）。

核对 133 模数组字节、单起点/滑动窗口待完成窗口计数与公式下界、有界与历史
增长差异、配置大输入/读数、快照副本和批量尾块预算；失败发生在大分配前，
已有运行状态仍可继续推进。
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from cvsim.tdm.budget import (
    enforce_stream_budget,
    estimate_snapshot_memory,
    estimate_state_footprint,
    estimate_stream_memory,
)
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import BudgetError
from cvsim.tdm.moments import (
    MomentQuery,
    MomentTarget,
    MomentTerm,
    finalize_moments,
    initialize_moments,
)
from cvsim.tdm.network import (
    Connection,
    EventKey,
    InputState,
    Network,
    heterodyne,
    keep,
    vacuum_source,
)
from cvsim.tdm.runtime import initialize, snapshot, step_slot
from cvsim.tdm.sampling import sample_batches
from cvsim.tdm.state import TdmState
from cvsim.tdm.xingqi import (
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_query,
)
from tests.tdm_helpers import two_path_loop
from tests.test_tdm_moments import _pair_plan


def _theory_config(**overrides):
    base = {
        "measurement_mode": "mean",
        "observe": (),
        "gate_impl": "local",
        "check_policy": "slot",
        "history": "bounded",
    }
    base.update(overrides)
    return RunConfig(**base)


def _sample_config(**overrides):
    base = {
        "measurement_mode": "sample",
        "observe": (),
        "gate_impl": "local",
        "check_policy": "slot",
        "history": "bounded",
    }
    base.update(overrides)
    return RunConfig(**base)


def test_stream_estimate_133_mode_bytes_and_moment_window_peak_formula():
    spec = XingqiSpec.for_case("baseline")
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    config = _theory_config()
    fixed = xingqi_nullifier_query(spec, "x")
    estimate = estimate_stream_memory(plan, config, [fixed], slots=257)
    # 133 模：266x266 float64 协方差 = 566,048 字节；均值 = 2,128 字节。
    assert estimate["mode_peak"] == 133
    assert estimate["mode_end_simulated"] == 129
    assert estimate["queue_modes"] == 129
    assert estimate["records_peak"] == 161
    assert estimate["single_covariance_bytes"] == 566_048
    assert estimate["single_mean_bytes"] == 2_128
    assert estimate["growth_reason"] is None

    b = 2  # 两条零化子目标
    m = 133
    window_formula = 8 * (b + b * b + 2 * m * b)
    assert window_formula == 4_304
    assert estimate["moment_window_bytes"] == window_formula
    assert estimate["moment_pending_peak_windows"] == 1  # 固定单起点
    assert estimate["moment_pending_bytes"] == window_formula + 512

    sliding = MomentQuery(
        name="sliding",
        targets=tuple(fixed.targets),
        sliding_first=0,
        sliding_last=None,
        sliding_period=1,
    )
    est_sliding = estimate_stream_memory(plan, config, [sliding], slots=257)
    # max_offset=128 → 处理期间最多 129 个窗口，槽末最多 128 个。
    assert est_sliding["moment_pending_peak_windows"] == 129
    assert est_sliding["moment_pending_bytes"] == 129 * (window_formula + 512)
    assert (
        est_sliding["estimated_peak_bytes"] - estimate["estimated_peak_bytes"]
        == (129 - 1) * (window_formula + 512)
    )

    # 有界非增长：257/1028 槽的预算峰值不随历史长度增长。
    est_1028 = estimate_stream_memory(plan, config, [fixed], slots=1028)
    assert est_1028["mode_peak"] == 133
    assert est_1028["mode_end_simulated"] == 129
    assert est_1028["estimated_peak_bytes"] == estimate["estimated_peak_bytes"]
    assert est_1028["growth_reason"] is None

    # 详细历史按槽数增长；未给 slots 时报告增长原因。
    full = _theory_config(history="full")
    est_full_257 = estimate_stream_memory(plan, full, [fixed], slots=257)
    est_full_1028 = estimate_stream_memory(plan, full, [fixed], slots=1028)
    assert est_full_257["growth_reason"] is None
    assert est_full_1028["estimated_peak_bytes"] > estimate["estimated_peak_bytes"]
    assert (
        est_full_1028["estimated_peak_bytes"]
        > est_full_257["estimated_peak_bytes"]
    )
    est_full_unknown = estimate_stream_memory(plan, full, [fixed], slots=None)
    assert est_full_unknown["growth_reason"] == "full_history_containers_grow_with_slots"


def test_retained_output_growth_is_reported_with_reason():
    network = Network(
        instances=(vacuum_source("s"), keep("k")),
        connections=(Connection(source=("s", "out"), target=("k", "in")),),
        name="grow_keep",
    )
    plan = compile_network(network)
    config = _theory_config(history="full")
    five = estimate_stream_memory(plan, config, slots=5)
    ten = estimate_stream_memory(plan, config, slots=10)
    assert five["growth_reason"] == "kept_or_unconsumed_outputs_grow"
    assert ten["mode_peak"] == 10 and five["mode_peak"] == 5
    assert ten["estimated_peak_bytes"] > five["estimated_peak_bytes"]
    assert ten["mode_end_simulated"] == 10


def test_strict_local_adds_one_full_state_copy_without_changing_slot_or_dense():
    spec = XingqiSpec.for_case("baseline")
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    fixed = xingqi_nullifier_query(spec, "x")
    slot_config = _theory_config(gate_impl="local", check_policy="slot")
    strict_config = _theory_config(gate_impl="local", check_policy="strict")
    slot = estimate_stream_memory(plan, slot_config, [fixed], slots=257)
    strict = estimate_stream_memory(plan, strict_config, [fixed], slots=257)

    mode_peak = strict["mode_peak"]
    state_bytes = 8 * (2 * mode_peak) ** 2 + 8 * (2 * mode_peak)
    assert strict["state_bytes"] == state_bytes == 568_176
    assert slot["strict_local_copy_bytes"] == 0
    assert strict["strict_local_copy_bytes"] == state_bytes
    assert slot["breakdown_bytes"]["strict_local_copy"] == 0
    assert strict["breakdown_bytes"]["strict_local_copy"] == state_bytes
    assert strict["estimated_peak_bytes"] - slot["estimated_peak_bytes"] == state_bytes
    assert strict["estimated_peak_bytes"] == sum(strict["breakdown_bytes"].values())

    # local + slot keeps the previous workspace and total values.
    assert slot["local_workspace_bytes"] == 17_312
    assert slot["dense_workspace_bytes"] == 0
    assert slot["state_copy_bytes"] == 568_176
    assert slot["estimated_peak_bytes"] == 1_226_756

    # dense keeps its previous workspace and total values even under strict.
    dense = estimate_stream_memory(
        plan,
        _theory_config(gate_impl="dense", check_policy="strict"),
        [fixed],
        slots=257,
    )
    assert dense["local_workspace_bytes"] == 0
    assert dense["dense_workspace_bytes"] == 2_272_704
    assert dense["strict_local_copy_bytes"] == 0
    assert dense["estimated_peak_bytes"] == 3_482_148


def test_full_history_retained_moment_results_are_counted_and_match_runtime():
    plan = compile_network(_pair_plan())
    full = _theory_config(history="full")

    def queries(starts):
        pair = MomentQuery(
            name="pair",
            targets=(
                MomentTarget("u0", (MomentTerm("HD0", 0, 1.0),)),
                MomentTarget("u1", (MomentTerm("HD1", 1, 1.0),)),
            ),
            starts=starts,
        )
        single = MomentQuery(
            name="sum",
            targets=(
                MomentTarget(
                    "s",
                    (MomentTerm("HD0", 0, 1.0), MomentTerm("HD1", 1, 1.0)),
                ),
            ),
            starts=starts,
        )
        return [pair, single]

    slots = 5
    done = estimate_stream_memory(plan, full, queries((0, 2, 4)), slots=slots)
    # Same pending-window peak, but none of these starts can complete.
    far = estimate_stream_memory(plan, full, queries((10, 12)), slots=slots)
    assert done["moment_pending_peak_windows"] == far["moment_pending_peak_windows"] == 2
    assert done["moment_pending_bytes"] == far["moment_pending_bytes"]
    assert far["moment_results_retained"] == 0
    assert far["moment_results_bytes"] == 0

    # starts 0 and 2 complete (end slot <= 3); start 4 ends at slot 5.
    # Per completed window: b=2 -> 8*(2+4)=48 bytes, b=1 -> 8*(1+1)=16 bytes.
    expected_bytes = 2 * 48 + 2 * 16
    assert done["moment_results_retained"] == 4
    assert done["moment_results_bytes"] == expected_bytes == 128
    assert done["breakdown_bytes"]["moment_results"] == expected_bytes
    assert done["estimated_peak_bytes"] - far["estimated_peak_bytes"] == expected_bytes
    assert done["estimated_peak_bytes"] == sum(done["breakdown_bytes"].values())

    bounded = estimate_stream_memory(
        plan, _theory_config(history="bounded"), queries((0, 2, 4)), slots=slots
    )
    assert bounded["moment_results_retained"] == 0
    assert bounded["moment_results_bytes"] == 0
    assert bounded["breakdown_bytes"]["moment_results"] == 0

    state = initialize_moments(plan, full, queries((0, 2, 4)))
    for _ in range(slots):
        state = step_slot(plan, state).state
    assert state.moment_state is not None
    assert len(state.moment_state.results) == done["moment_results_retained"]


def test_full_history_sliding_moment_results_follow_completion_rule():
    plan = compile_network(_pair_plan())
    full = _theory_config(history="full")
    targets = (
        MomentTarget("u0", (MomentTerm("HD0", 0, 1.0),)),
        MomentTarget("u1", (MomentTerm("HD1", 1, 1.0),)),
    )
    window_bytes = 8 * (2 + 2 * 2)

    finite = MomentQuery(
        name="finite",
        targets=targets,
        sliding_first=0,
        sliding_last=4,
        sliding_period=2,
    )
    est6 = estimate_stream_memory(plan, full, [finite], slots=6)
    # Starts 0, 2 and the inclusive endpoint 4 all complete by slot 5.
    assert est6["moment_results_retained"] == 3
    assert est6["moment_results_bytes"] == 3 * window_bytes == 144
    assert est6["breakdown_bytes"]["moment_results"] == 144
    assert est6["estimated_peak_bytes"] == sum(est6["breakdown_bytes"].values())

    est5 = estimate_stream_memory(plan, full, [finite], slots=5)
    assert est5["moment_results_retained"] == 2
    assert est5["moment_results_bytes"] == 2 * window_bytes == 96

    open_ended = MomentQuery(
        name="open",
        targets=targets,
        sliding_first=1,
        sliding_last=None,
        sliding_period=3,
    )
    open_est = estimate_stream_memory(plan, full, [open_ended], slots=7)
    # Starts 1 and 4 complete; the next start (7) is not executed.
    assert open_est["moment_results_retained"] == 2
    assert open_est["moment_results_bytes"] == 2 * window_bytes == 96

    every_slot = MomentQuery(
        name="every",
        targets=targets,
        sliding_first=0,
        sliding_last=None,
        sliding_period=1,
    )
    dense_est = estimate_stream_memory(plan, full, [every_slot], slots=5)
    # Starts 0..3 complete; start 4 is still pending after slot 4.
    assert dense_est["moment_results_retained"] == 4
    assert dense_est["moment_results_bytes"] == 4 * window_bytes == 192

    unknown = estimate_stream_memory(plan, full, [finite], slots=None)
    assert unknown["moment_results_retained"] == 0
    assert unknown["moment_results_bytes"] == 0
    assert unknown["growth_reason"] == "full_history_containers_grow_with_slots"

    state = initialize_moments(plan, full, [finite])
    for _ in range(6):
        state = step_slot(plan, state).state
    assert state.moment_state is not None
    assert len(state.moment_state.results) == est6["moment_results_retained"]


def test_state_footprint_counts_logs_once():
    plan = compile_network(_pair_plan())
    state = initialize(plan, _theory_config(history="full"))
    state = step_slot(plan, state).state
    log_count = len(state.logs)
    assert log_count > 0

    base = estimate_state_footprint(state)
    doubled_state = state.copy()
    doubled_state.logs.extend(state.logs)
    assert len(doubled_state.logs) == 2 * log_count
    doubled = estimate_state_footprint(doubled_state)
    assert (
        doubled["records_and_containers_bytes"] - base["records_and_containers_bytes"]
        == 256 * log_count
    )
    assert doubled["state_bytes"] - base["state_bytes"] == 256 * log_count
    for footprint in (base, doubled):
        assert footprint["state_bytes"] == (
            footprint["covariance_bytes"]
            + footprint["mean_bytes"]
            + footprint["moment_bytes"]
            + footprint["slice_bytes"]
            + footprint["records_and_containers_bytes"]
        )


def test_per_slot_counts_cover_heterodyne_and_keep():
    network = Network(
        instances=(
            vacuum_source("s_h"),
            heterodyne("H"),
            vacuum_source("s_k"),
            keep("k"),
        ),
        connections=(
            Connection(source=("s_h", "out"), target=("H", "in")),
            Connection(source=("s_k", "out"), target=("k", "in")),
        ),
        name="heterodyne_keep",
    )
    plan = compile_network(network)
    estimate = estimate_stream_memory(plan, _theory_config(history="full"), slots=2)
    assert estimate["per_slot_counts"] == {
        "logs_per_slot": 4,
        "named_outputs_per_slot": 3,
        "measurements_per_slot": 1,
    }
    expected_containers = 2 * (4 * 256 + 1 * 128 * 2 + 3 * 128)
    assert estimate["history_container_bytes"] == expected_containers
    assert estimate["breakdown_bytes"]["history_containers"] == expected_containers
    assert estimate["estimated_peak_bytes"] == sum(estimate["breakdown_bytes"].values())


def test_budget_preflight_rejects_before_allocation_and_previous_state_continues(monkeypatch):
    spec = XingqiSpec.for_case("baseline")
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    query = xingqi_nullifier_query(spec, "x")
    base = _theory_config()
    good_estimate = estimate_stream_memory(plan, base, [query], slots=None)
    good_config = replace(base, budget_bytes=good_estimate["estimated_peak_bytes"])
    enforced = enforce_stream_budget(plan, good_config, [query])
    assert enforced["estimated_peak_bytes"] <= good_config.budget_bytes

    # 预算不足必须发生在 TdmState.with_initial_vacuum 之前。
    called = {"vacuum": 0}
    original = TdmState.with_initial_vacuum.__func__

    def fail_if_called(cls, delays):
        called["vacuum"] += 1
        raise AssertionError("large vacuum allocation was attempted despite budget")

    monkeypatch.setattr(TdmState, "with_initial_vacuum", classmethod(fail_if_called))
    tight = replace(base, budget_bytes=good_estimate["estimated_peak_bytes"] - 1)
    with pytest.raises(BudgetError, match="budget"):
        initialize_moments(plan, tight, [query])
    base_estimate = estimate_stream_memory(plan, base, None, slots=None)
    tight_conditional = replace(
        base, budget_bytes=base_estimate["estimated_peak_bytes"] - 1
    )
    with pytest.raises(BudgetError, match="budget"):
        initialize(plan, tight_conditional)
    assert called["vacuum"] == 0
    monkeypatch.setattr(TdmState, "with_initial_vacuum", classmethod(original))

    # 正常预算下运行几步；随后另一个预算失败不影响已有状态继续推进。
    state = initialize_moments(plan, good_config, [query])
    for _ in range(2):
        state = step_slot(plan, state).state
    slot_before = state.slot
    with pytest.raises(BudgetError):
        initialize_moments(plan, replace(base, budget_bytes=0), [query])
    result = step_slot(plan, state)
    assert result.state.slot == slot_before + 1
    assert result.state.tdm.validate() is None


def test_large_config_inputs_and_readouts_are_counted():
    plan = compile_network(_pair_plan())
    base = _sample_config()
    base_estimate = estimate_stream_memory(plan, base, slots=2)
    shared = InputState.coherent(0.1)
    inputs = {"S1": dict.fromkeys(range(4000), shared)}
    with_inputs = replace(base, inputs=inputs)
    input_estimate = estimate_stream_memory(plan, with_inputs, slots=2)
    assert input_estimate["config_input_entries"] == 4000
    assert input_estimate["config_input_bytes"] == 4000 * 128
    assert (
        input_estimate["estimated_peak_bytes"] - base_estimate["estimated_peak_bytes"]
        >= 4000 * 128
    )
    tight = replace(with_inputs, budget_bytes=input_estimate["estimated_peak_bytes"] - 1)
    with pytest.raises(BudgetError, match="budget"):
        initialize(plan, tight)

    readouts = {
        EventKey("HD0", "out", slot, "homodyne"): 0.1
        for slot in range(2000)
    }
    replay = _sample_config(
        measurement_mode="replay",
        readouts=readouts,
    )
    replay_estimate = estimate_stream_memory(plan, replay, slots=2)
    assert replay_estimate["config_readout_entries"] == 2000
    assert replay_estimate["config_readout_bytes"] == 2000 * 80
    assert (
        replay_estimate["estimated_peak_bytes"] - base_estimate["estimated_peak_bytes"]
        >= 2000 * 80
    )
    tight_replay = replace(
        replay, budget_bytes=replay_estimate["estimated_peak_bytes"] - 1
    )
    with pytest.raises(BudgetError, match="budget"):
        initialize(plan, tight_replay)


def test_snapshot_copy_budget_rejects_before_copy_and_state_continues():
    plan = compile_network(_pair_plan())
    base = RunConfig(
        measurement_mode="mean",
        observe=("slot_end",),
        gate_impl="local",
        check_policy="slot",
        history="full",
    )
    init_estimate = estimate_stream_memory(plan, base, slots=None)
    budget = init_estimate["estimated_peak_bytes"]
    config = replace(base, budget_bytes=budget)
    state = initialize(plan, config)
    slots = 0
    while slots < 40:
        state = step_slot(plan, state).state
        slots += 1
        if estimate_snapshot_memory(state)["estimated_peak_bytes"] > budget:
            break
    snapshot_estimate = estimate_snapshot_memory(state)
    assert snapshot_estimate["estimated_peak_bytes"] > budget
    assert snapshot_estimate["snapshot_copy_bytes"] == snapshot_estimate["current_state_bytes"]
    slot_now = state.slot
    arrays_before = state.tdm.state.V.copy()
    with pytest.raises(BudgetError, match="snapshot memory estimate"):
        snapshot(state)
    # 失败不修改原状态，仍能继续推进。
    assert state.slot == slot_now
    np.testing.assert_array_equal(state.tdm.state.V, arrays_before)
    advanced = step_slot(plan, state)
    assert advanced.state.slot == slot_now + 1


def test_batch_tail_block_budget_preflight_and_execution(monkeypatch):
    plan = compile_network(_pair_plan())
    base = _sample_config()
    observed = [
        EventKey("HD0", "out", 0, "homodyne"),
        EventKey("HD1", "out", 1, "homodyne"),
    ]
    repeats = 5
    batch_size = 2
    estimate = estimate_stream_memory(
        plan,
        base,
        slots=2,
        batch_size=batch_size,
        repeats=repeats,
        sampled_event_count=len(observed),
    )
    m = estimate["mode_peak"]
    parts = estimate["batch_parts"]
    assert parts["batch_chunk_mean_rows_bytes"] == 8 * (2 * m) * batch_size
    assert parts["batch_final_means_bytes"] == 8 * (2 * m) * repeats
    assert parts["batch_readout_output_bytes"] == 8 * repeats * len(observed)
    assert estimate["batch_working_bytes"] == sum(parts.values())

    minimum = estimate_stream_memory(
        plan,
        base,
        slots=2,
        batch_size=1,
        repeats=repeats,
        sampled_event_count=len(observed),
    )
    assert minimum["batch_parts"]["batch_chunk_mean_rows_bytes"] == 8 * (2 * m)
    assert minimum["estimated_peak_bytes"] < estimate["estimated_peak_bytes"]

    called = {"vacuum": 0}
    original = TdmState.with_initial_vacuum.__func__

    def fail_if_called(cls, delays):
        called["vacuum"] += 1
        raise AssertionError("batch initialization attempted despite budget")

    monkeypatch.setattr(TdmState, "with_initial_vacuum", classmethod(fail_if_called))
    with pytest.raises(BudgetError, match=r"budget .*even at chunk size 1"):
        sample_batches(
            plan,
            replace(base, budget_bytes=minimum["estimated_peak_bytes"] - 1),
            slots=2,
            repeat_ids=tuple(range(repeats)),
            batch_size=batch_size,
            observed_keys=observed,
        )
    assert called["vacuum"] == 0
    monkeypatch.setattr(TdmState, "with_initial_vacuum", classmethod(original))

    allowed = sample_batches(
        plan,
        replace(base, budget_bytes=estimate["estimated_peak_bytes"]),
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=batch_size,
        observed_keys=observed,
    )
    assert allowed.batches == (2, 2, 1)  # 批量尾块
    assert len(allowed.repeat_ids) == repeats
    assert set(allowed.sampled_keys) == set(observed)
    assert all(
        np.all(np.isfinite(allowed.readouts[key])) for key in observed
    )
    # 无预算路径结果按 repeat id 相同（批尾块不改变同轮结果）。
    plain = sample_batches(
        plan,
        base,
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=batch_size,
        observed_keys=observed,
    )
    for key in observed:
        np.testing.assert_allclose(allowed.readouts[key], plain.readouts[key], atol=0, rtol=0)
    np.testing.assert_allclose(allowed.means, plain.means, atol=0, rtol=0)

    # 请求的 chunk 放不下、但 chunk=1 放得下：自动缩小分块并成功运行。
    shrunk = sample_batches(
        plan,
        replace(base, budget_bytes=estimate["estimated_peak_bytes"] - 1),
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=batch_size,
        observed_keys=observed,
    )
    assert shrunk.batches == (1, 1, 1, 1, 1)
    explicit_one = sample_batches(
        plan,
        base,
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=1,
        observed_keys=observed,
    )
    assert explicit_one.batches == (1, 1, 1, 1, 1)
    for key in observed:
        np.testing.assert_array_equal(shrunk.readouts[key], explicit_one.readouts[key])
    np.testing.assert_array_equal(shrunk.means, explicit_one.means)
    np.testing.assert_array_equal(shrunk.covariance, explicit_one.covariance)
    assert shrunk.mode_ids == explicit_one.mode_ids
    assert shrunk.sampled_keys == explicit_one.sampled_keys

    # chunk=1 的最小估算刚好足够时也能完整跑完。
    minimal = sample_batches(
        plan,
        replace(base, budget_bytes=minimum["estimated_peak_bytes"]),
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=batch_size,
        observed_keys=observed,
    )
    assert minimal.batches == (1, 1, 1, 1, 1)
    for key in observed:
        np.testing.assert_array_equal(minimal.readouts[key], explicit_one.readouts[key])
    np.testing.assert_array_equal(minimal.means, explicit_one.means)


def test_batch_budget_shrinks_to_largest_equivalent_chunk():
    plan = compile_network(_pair_plan())
    base = _sample_config()
    observed = [
        EventKey("HD0", "out", 0, "homodyne"),
        EventKey("HD1", "out", 1, "homodyne"),
    ]
    repeats = 7
    small_chunk = 3
    small_estimate = estimate_stream_memory(
        plan,
        base,
        slots=2,
        batch_size=small_chunk,
        repeats=repeats,
        sampled_event_count=len(observed),
    )
    larger_estimate = estimate_stream_memory(
        plan,
        base,
        slots=2,
        batch_size=small_chunk + 1,
        repeats=repeats,
        sampled_event_count=len(observed),
    )
    requested_estimate = estimate_stream_memory(
        plan,
        base,
        slots=2,
        batch_size=repeats,
        repeats=repeats,
        sampled_event_count=len(observed),
    )
    assert (
        small_estimate["estimated_peak_bytes"]
        < larger_estimate["estimated_peak_bytes"]
        < requested_estimate["estimated_peak_bytes"]
    )

    shrunk = sample_batches(
        plan,
        replace(base, budget_bytes=small_estimate["estimated_peak_bytes"]),
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=repeats,
        observed_keys=observed,
    )
    explicit = sample_batches(
        plan,
        base,
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=small_chunk,
        observed_keys=observed,
    )
    assert shrunk.batches == (3, 3, 1)
    assert explicit.batches == (3, 3, 1)
    assert shrunk.repeat_ids == explicit.repeat_ids
    assert shrunk.mode_ids == explicit.mode_ids
    assert shrunk.sampled_keys == explicit.sampled_keys
    assert shrunk.slots == explicit.slots == 2
    for key in observed:
        np.testing.assert_array_equal(shrunk.readouts[key], explicit.readouts[key])
    np.testing.assert_array_equal(shrunk.means, explicit.means)
    np.testing.assert_array_equal(shrunk.covariance, explicit.covariance)


def test_warmup_and_drain_across_batch_chunks_is_equivalent():
    """d=3 的预热/排空跨多个 repeat 分块；每块冷启动但同轮结果逐项一致。"""

    plan = compile_network(two_path_loop(3))
    base = _sample_config()
    repeats = (0, 1, 2)
    slots = 6
    observed = [
        EventKey("hd", "out", slot, "homodyne") for slot in range(slots)
    ]
    chunked = sample_batches(
        plan,
        base,
        slots=slots,
        repeat_ids=repeats,
        batch_size=1,
        observed_keys=observed,
    )
    together = sample_batches(
        plan,
        base,
        slots=slots,
        repeat_ids=repeats,
        batch_size=3,
        observed_keys=observed,
    )
    assert chunked.batches == (1, 1, 1)
    assert together.batches == (3,)
    assert set(chunked.sampled_keys) == set(observed)
    for key in observed:
        np.testing.assert_allclose(
            chunked.readouts[key], together.readouts[key], atol=1e-12, rtol=0
        )
    np.testing.assert_allclose(chunked.means, together.means, atol=1e-12, rtol=0)
    np.testing.assert_allclose(
        chunked.covariance, together.covariance, atol=1e-12, rtol=0
    )
    assert chunked.mode_ids == together.mode_ids
    assert chunked.slots == slots
    assert len(chunked.mode_ids) >= 3  # d=3 初始真空/在途延迟模式保留
    assert chunked.sampled_keys == tuple(observed)


def test_bounded_slow_consumer_does_not_retain_delivered_results():
    """调用方保留全部已交付结果时，运行时窗口和容器峰值仍然有界。"""

    plan = compile_network(_pair_plan())
    query = MomentQuery(
        name="slow",
        targets=(
            MomentTarget(
                name="sum",
                terms=(
                    MomentTerm("HD0", 0, 1.0),
                    MomentTerm("HD0", 1, 1.0),
                ),
            ),
        ),
        sliding_first=0,
        sliding_last=None,
        sliding_period=1,
    )
    config = _theory_config()
    estimate = estimate_stream_memory(plan, config, [query], slots=30)
    assert estimate["moment_pending_peak_windows"] == 2
    state = initialize_moments(plan, config, [query])
    held = []
    slots = 30
    for _ in range(slots):
        result = step_slot(plan, state)
        held.extend(result.moment_results)  # slow consumer keeps everything
        state = result.state
    assert len(held) == slots - 1  # starts 0..28 complete, start 29 pending
    assert all(item.valid for item in held)
    assert state.moment_state is not None
    assert state.moment_state.results == []  # bounded history retains none
    assert len(state.moment_state.pending) == 1
    assert state.container_peaks.get("moment_windows", 0) <= 2
    assert state.tdm.nmode <= 3
    assert state.slices == {}
    # 暂停最终化不修改调用方已保留的结果，也保留明确的 incomplete 原因。
    final = finalize_moments(plan, state)
    assert len(final.moment_results) == 1
    assert not final.moment_results[0].valid
    assert final.moment_results[0].reason == "incomplete"
    assert all(item.valid for item in held)
