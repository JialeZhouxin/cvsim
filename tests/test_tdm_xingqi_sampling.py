"""T6 — 独立采样、ddof=1 样本方差与 Bonferroni/F 联合区间（V06c）。

小网络用同一事件种子逐事件对照 P1 ``measurement_mode="sample"`` 的读数、
最终条件均值与协方差；验证批大小/重复顺序/观测设置不改变同轮结果；
另检验只采样窗口事件时相关边缘分布、方差估计、丢失计数与区间端点。
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy import stats as scipy_stats

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import RunError
from cvsim.tdm.network import EventKey
from cvsim.tdm.runtime import initialize, step_slot
from cvsim.tdm.sampling import (
    VarianceEstimate,
    linear_combination_variance,
    sample_batches,
    variance_ratio_interval,
)
from cvsim.tdm.xingqi import (
    XingqiSpec,
    build_xingqi_network,
    xingqi_output_keys,
)
from tests.tdm_helpers import conditional_network, feedforward_kept_network
from tests.test_tdm_moments import _pair_plan

VAR_X0 = 0.5 * math.cosh(1.2)
COV_X0_X1 = -0.5 * math.sinh(1.2)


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


def _single_round(plan, config, repeat, slots):
    cfg = replace(config, repeat=repeat)
    state = initialize(plan, cfg)
    records: dict[EventKey, float] = {}
    for _ in range(slots):
        result = step_slot(plan, state)
        state = result.state
        for record in result.records:
            records[record.key] = float(record.value)
    return state, records


def test_batch_matches_p1_single_round_for_small_network_and_chunking():
    """同种子同 repeat：批量 readouts/条件均值/协方差与 P1 单轮完全一致。"""

    plan = compile_network(_pair_plan())
    config = _sample_config()
    slots = 3
    repeat_ids = (0, 2)
    batch = sample_batches(
        plan, config, slots=slots, repeat_ids=repeat_ids, batch_size=2
    )
    assert batch.batches == (2,)
    assert len(batch.sampled_keys) == 6  # two homodynes x three slots
    assert batch.slots == 3

    for index, repeat in enumerate(repeat_ids):
        state, records = _single_round(plan, config, repeat, slots)
        assert set(records) == set(batch.readouts)
        for key, value in records.items():
            assert batch.readouts[key][index] == pytest.approx(value, abs=1e-12)
        assert tuple(state.tdm.mode_ids) == batch.mode_ids
        np.testing.assert_allclose(
            state.tdm.state.rbar, batch.means[index], atol=1e-12, rtol=0
        )
        np.testing.assert_allclose(
            state.tdm.state.V, batch.covariance, atol=1e-12, rtol=0
        )

    # 改变批大小、重复遍历顺序和观测配置不改变同一 repeat 的结果。
    reordered = sample_batches(
        plan,
        _sample_config(observe=("slot_end",), history="full"),
        slots=slots,
        repeat_ids=(2, 0),
        batch_size=1,
    )
    assert reordered.batches == (1, 1)
    for out_index, repeat in enumerate((2, 0)):
        source_index = repeat_ids.index(repeat)
        for key in batch.readouts:
            assert reordered.readouts[key][out_index] == pytest.approx(
                batch.readouts[key][source_index], abs=1e-12, rel=0
            )
        np.testing.assert_allclose(
            reordered.means[out_index], batch.means[source_index], atol=1e-12, rtol=0
        )
        np.testing.assert_allclose(
            reordered.covariance, batch.covariance, atol=1e-12, rtol=0
        )


def test_subset_observation_preserves_pair_marginal_distribution():
    """只采样窗口事件（其余零差迹丢弃）仍给出正确的二维相关边缘分布。"""

    plan = compile_network(_pair_plan())
    config = _sample_config()
    observed = [
        EventKey("HD0", "out", 0, "homodyne"),
        EventKey("HD1", "out", 1, "homodyne"),
    ]
    repeats = 1000
    batch = sample_batches(
        plan,
        config,
        slots=2,
        repeat_ids=tuple(range(repeats)),
        batch_size=250,
        observed_keys=observed,
    )
    assert batch.batches == (250, 250, 250, 250)
    assert set(batch.sampled_keys) == set(observed)
    assert set(batch.readouts) == set(observed)
    x0 = batch.readouts[observed[0]]
    x1 = batch.readouts[observed[1]]
    assert np.all(np.isfinite(x0)) and np.all(np.isfinite(x1))
    mean = np.array([x0.mean(), x1.mean()])
    cov = np.cov(np.stack([x0, x1]), ddof=1)
    # 1000 个独立样本的标准误约 0.04/0.03；取约 6 倍标准误的宽容差。
    np.testing.assert_allclose(mean, [0.0, math.sqrt(2.0) * 0.3], atol=0.25, rtol=0)
    np.testing.assert_allclose(cov[0, 0], VAR_X0, atol=0.25, rtol=0)
    np.testing.assert_allclose(cov[1, 1], VAR_X0, atol=0.25, rtol=0)
    np.testing.assert_allclose(cov[0, 1], COV_X0_X1, atol=0.2, rtol=0)
    assert abs(cov[0, 1]) > 0.3  # 共享延迟对的相关性确实被采样保留
    # 未观测的零差读数不在结果中。
    assert EventKey("HD0", "out", 1, "homodyne") not in batch.readouts


def test_variance_estimator_ddof1_lost_counts_and_bonferroni_interval():
    k_a = EventKey("HD_A", "out", 0, "homodyne")
    k_b = EventKey("HD_B", "out", 0, "homodyne")
    readouts = {
        k_a: np.array([1.0, 2.0, 3.0, 4.0, float("nan")]),
        k_b: np.array([10.0, 10.0, 10.0, 10.0, 10.0]),
    }
    estimate = linear_combination_variance(
        readouts, [(k_a, 1.0), (k_b, -2.0)]
    )
    combined = np.array([-19.0, -18.0, -17.0, -16.0])
    assert estimate.valid and estimate.valid_count == 4 and estimate.lost_count == 1
    assert estimate.total == 5 and estimate.reason is None
    assert estimate.variance == pytest.approx(float(np.var(combined, ddof=1)), rel=0)
    # ddof=1 与 ddof=0 有可区分差异。
    assert estimate.variance != pytest.approx(float(np.var(combined, ddof=0)), rel=1e-6)

    # 丢失/非有限/样本不足 → 明确无效，不补零。
    one = linear_combination_variance(
        {k_a: np.array([1.0, float("nan")])}, [(k_a, 1.0)]
    )
    assert not one.valid and one.reason == "insufficient_samples"
    assert one.valid_count == 1 and one.lost_count == 1
    assert math.isnan(one.variance)
    constant = linear_combination_variance(
        {k_a: np.array([2.0, 2.0, 2.0])}, [(k_a, 1.0)]
    )
    assert not constant.valid and constant.reason == "nonpositive_variance"
    assert math.isnan(constant.variance)
    nonfinite = linear_combination_variance(
        {k_a: np.array([float("inf"), 1.0, 2.0])}, [(k_a, 1.0)]
    )
    # inf 那一轮计为丢失；余下两轮仍可给出 ddof=1 方差 0.5。
    assert nonfinite.valid and nonfinite.valid_count == 2 and nonfinite.lost_count == 1
    assert nonfinite.variance == pytest.approx(0.5, rel=0)

    with pytest.raises(RunError):
        linear_combination_variance({}, [(k_a, 1.0)])
    with pytest.raises(RunError):
        linear_combination_variance({k_a: np.array([1.0])}, [])
    with pytest.raises(RunError):
        linear_combination_variance({k_a: np.array([1.0])}, [(k_a, float("nan"))])

    # F 区间：ratio=1 时半宽与计划中 1024/4096 次的约 0.679/0.339 dB 相符。
    def fake(count: int, variance: float) -> VarianceEstimate:
        return VarianceEstimate(
            variance=variance,
            valid=True,
            valid_count=count,
            lost_count=0,
            total=count,
            reason=None,
        )

    def expected_interval(n: int, alpha: float = 0.05, m: int = 4):
        tail = alpha / (2.0 * m)
        df = n - 1
        f_low = scipy_stats.f.ppf(tail, df, df)
        f_high = scipy_stats.f.ppf(1.0 - tail, df, df)
        return f_low, f_high

    interval_1024 = variance_ratio_interval(fake(1024, 2.0), fake(1024, 2.0))
    assert interval_1024.valid and interval_1024.ratio == pytest.approx(1.0)
    assert interval_1024.df_signal == 1023 and interval_1024.df_vacuum == 1023
    assert interval_1024.alpha == 0.05 and interval_1024.comparisons == 4
    half_1024 = 0.5 * (interval_1024.db_high - interval_1024.db_low)
    assert half_1024 == pytest.approx(0.679, abs=0.002)
    f_low, f_high = expected_interval(1024)
    assert interval_1024.ratio_low == pytest.approx(1.0 / f_high, rel=1e-14)
    assert interval_1024.ratio_high == pytest.approx(1.0 / f_low, rel=1e-14)
    assert interval_1024.db_low == pytest.approx(
        -10.0 * math.log10(interval_1024.ratio_high), rel=1e-14
    )
    interval_4096 = variance_ratio_interval(fake(4096, 1.5), fake(4096, 1.0))
    half_4096 = 0.5 * (interval_4096.db_high - interval_4096.db_low)
    assert half_4096 == pytest.approx(0.339, abs=0.002)
    assert interval_4096.ratio == pytest.approx(1.5)
    assert half_4096 < half_1024

    # 无效输入/分母非正返回无效区间与原因，不产生 NaN 之外的伪结果。
    bad_vacuum = variance_ratio_interval(
        fake(10, 2.0),
        VarianceEstimate(float("nan"), False, 1, 9, 10, "insufficient_samples"),
    )
    assert not bad_vacuum.valid and bad_vacuum.reason == "vacuum_invalid:insufficient_samples"
    assert math.isnan(bad_vacuum.db_low)
    zero_vac = variance_ratio_interval(fake(10, 2.0), fake(10, 0.0))
    assert not zero_vac.valid and zero_vac.reason == "nonpositive_denominator"
    with pytest.raises(RunError):
        variance_ratio_interval(fake(10, 2.0), fake(10, 1.0), alpha=0.0)
    with pytest.raises(RunError):
        variance_ratio_interval(fake(10, 2.0), fake(10, 1.0), comparisons=0)


def test_batch_sampler_rejects_unsupported_requests():
    plan = compile_network(_pair_plan())
    config = _sample_config()
    with pytest.raises(RunError, match="sample"):
        sample_batches(
            plan, _sample_config(measurement_mode="mean"), slots=2, repeat_ids=(0,)
        )
    ff_plan = compile_network(feedforward_kept_network())
    with pytest.raises(RunError, match="feed-forward"):
        sample_batches(ff_plan, _sample_config(history="full"), slots=2, repeat_ids=(0,))
    het_plan = compile_network(conditional_network(measurement_kind="heterodyne"))
    with pytest.raises(RunError, match="heterodyne"):
        sample_batches(het_plan, _sample_config(history="full"), slots=2, repeat_ids=(0,))
    with pytest.raises(RunError):
        sample_batches(plan, config, slots=0, repeat_ids=(0,))
    with pytest.raises(RunError):
        sample_batches(plan, config, slots=2, repeat_ids=(0, 0))
    with pytest.raises(RunError):
        sample_batches(plan, config, slots=2, repeat_ids=(-1,))
    with pytest.raises(RunError):
        sample_batches(plan, config, slots=2, repeat_ids=(0,), batch_size=0)
    with pytest.raises(RunError):
        sample_batches(
            plan,
            config,
            slots=2,
            repeat_ids=(0,),
            observed_keys=(EventKey("HD0", "out", 2, "homodyne"),),
        )
    with pytest.raises(RunError):
        sample_batches(
            plan,
            config,
            slots=2,
            repeat_ids=(0,),
            observed_keys=(EventKey("S1", "out", 0, "squeezed"),),
        )


def test_full_xingqi_trajectories_match_p1_single_round_sample_path():
    """少量完整 257 槽星启版轨迹：批量路径与 P1 单轮逐事件完全一致。"""

    spec = XingqiSpec.for_case("baseline")
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    config = _sample_config()
    repeat_ids = (0, 3)
    slots = 257
    batch = sample_batches(
        plan,
        config,
        slots=slots,
        repeat_ids=repeat_ids,
        batch_size=2,
        observed_keys=None,
    )
    assert len(batch.readouts) == 4 * slots  # 四个零差每槽
    for index, repeat in enumerate(repeat_ids):
        state, records = _single_round(plan, config, repeat, slots)
        assert set(records) == set(batch.readouts)
        max_diff = max(
            abs(batch.readouts[key][index] - value)
            for key, value in records.items()
        )
        assert max_diff < 1e-11
        assert tuple(state.tdm.mode_ids) == batch.mode_ids
        assert state.tdm.nmode == 129
        np.testing.assert_allclose(
            state.tdm.state.rbar, batch.means[index], atol=1e-11, rtol=0
        )
        np.testing.assert_allclose(
            state.tdm.state.V, batch.covariance, atol=1e-11, rtol=0
        )

    # 星启版八个输出键的构造顺序与调试八字输出一致。
    keys = xingqi_output_keys(spec)
    assert len(keys) == 8 and len(set(keys)) == 8
    assert [key.instance for key in keys] == [
        "HD_A", "HD_B", "HD_C", "HD_D", "HD_A", "HD_B", "HD_C", "HD_D"
    ]
    assert [key.slot for key in keys] == [128, 128, 128, 128, 129, 129, 256, 256]


def test_example_half_width_and_saved_sampling_report_are_consistent():
    from examples.tdm_xingqi import _expected_half_width_db, sampling_report

    assert _expected_half_width_db(1024, 0.05, 4) == pytest.approx(0.679, abs=0.002)
    assert _expected_half_width_db(4096, 0.05, 4) == pytest.approx(0.339, abs=0.002)
    with pytest.raises(ValueError):
        sampling_report("baseline", slots=10, repeats=2)

    report = json.loads(
        Path("docs/architecture/cvsim-p2-sampling-report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["repeats"] == 4096 and report["base_seed"] == 0
    assert report["alpha"] == 0.05 and report["comparisons"] == 4
    assert report["all_valid"] and report["all_covered"]
    assert report["decision"] == "consistent_with_theory"
    assert len({group["seed"] for group in report["groups"].values()}) == 4
    for name in report["nullifier_order"]:
        entry = report["statistics"][name]
        assert entry["valid"] and entry["signal"]["valid_count"] == 4096
        assert entry["vacuum"]["valid_count"] == 4096
        assert entry["signal"]["lost_count"] == 0
        assert entry["vacuum"]["lost_count"] == 0
        assert entry["db_low"] <= report["theory"]["nullifier_db"][name] <= entry["db_high"]
        assert report["coverage"][name]["covered"]
