"""T4 — 无条件跨槽联合矩、漏样与续接（V05b）。

用解析可手算的双模网络核对：单窗口联合均值/协方差、同一读数参与多个
目标时的完整交叉项、条件 mean 与无条件理论的区别、滑动与重叠窗口、漏样
与无效标定禁用补零、未完成窗口结束标记、查询指纹续接，以及有界运行下
待完成窗口数量有界。
"""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import ConfigMismatchError, RunError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.moments import (
    MomentQuery,
    MomentResult,
    MomentTarget,
    MomentTerm,
    finalize_moments,
    initialize_moments,
    invalidate_moments,
    mark_missing_samples,
    moment_results,
    resume_moments,
    validate_moment_queries,
)
from cvsim.tdm.network import (
    Connection,
    EventKey,
    InputState,
    Network,
    beamsplitter,
    coherent_source,
    delay,
    displacement,
    homodyne,
    keep,
    loss,
    phase_shifter,
    squeezed_source,
)
from cvsim.tdm.runtime import (
    initialize,
    snapshot,
    step_slot,
    warmup,
)
from tests.tdm_helpers import conditional_network, feedforward_measure_network

R = 0.6
VAR = 0.5 * math.cosh(2.0 * R)  # 0.905328...
COV = -0.5 * math.sinh(2.0 * R)  # -0.754726...
COND_VAR = VAR - COV**2 / VAR  # 0.276143...
ALPHA = 0.3 - 0.2j


def _wire(source: tuple[str, str], target: tuple[str, str]) -> Connection:
    return Connection(source=source, target=target)


def _pair_plan() -> object:
    """Two opposite squeezed sources + BS -> delayed displaced output, two homodynes.

    With theta=-pi/4: out0=(S1-S2)/sqrt2, out1=(S1+S2)/sqrt2.  For r and -r
    we get Var(x_out0)=Var(x_out1)=0.5 cosh(2r) and
    Cov(x_out0,x_out1)=-0.5 sinh(2r).  The displacement adds mean only.
    HD0 measures out0 in slot k; out1 passes a 1-slot delay and HD1 measures
    it in slot k+1, yielding cross-slot correlations within one window.
    """

    instances = (
        squeezed_source("S1", R, 0.0),
        squeezed_source("S2", -R, 0.0),
        beamsplitter("BS", -math.pi / 4, 0.0),
        homodyne("HD0", 0.0),
        displacement("DISP", ALPHA),
        delay("DL", 1),
        homodyne("HD1", 0.0),
    )
    connections = (
        _wire(("S1", "out"), ("BS", "in0")),
        _wire(("S2", "out"), ("BS", "in1")),
        _wire(("BS", "out0"), ("HD0", "in")),
        _wire(("BS", "out1"), ("DISP", "in")),
        _wire(("DISP", "out"), ("DL", "in")),
        _wire(("DL", "out"), ("HD1", "in")),
    )
    return Network(instances=instances, connections=connections, name="moment_pair")


def _pair_schedule(**schedule) -> dict:
    return schedule


def _pair_queries(**schedule) -> tuple[MomentQuery, MomentQuery]:
    pair = MomentQuery(
        name="pair",
        targets=(
            MomentTarget("u0", (MomentTerm("HD0", 0, 1.0),)),
            MomentTarget("u1", (MomentTerm("HD1", 1, 1.0),)),
        ),
        **schedule,
    )
    total = MomentQuery(
        name="sum",
        targets=(
            MomentTarget(
                "s", (MomentTerm("HD0", 0, 1.0), MomentTerm("HD1", 1, 1.0))
            ),
        ),
        **schedule,
    )
    return pair, total


def _theory_config(**overrides) -> RunConfig:
    base = {
        "measurement_mode": "mean",
        "observe": (),
        "gate_impl": "local",
        "check_policy": "slot",
    }
    base.update(overrides)
    return RunConfig(**base)


def _collect(plan, config, queries, slots, state=None):
    if state is None:
        state = initialize_moments(plan, config, queries)
    results: list[MomentResult] = []
    steps = []
    for _ in range(slots):
        result = step_slot(plan, state)
        steps.append(result)
        state = result.state
        results.extend(result.moment_results)
    return state, results, steps


def _by_key(results):
    return {(result.query, result.start_slot): result for result in results}


def test_cross_slot_analytic_covariance_mean_and_conditional_difference():
    """双模解析反例：协方差含交叉项；无条件方差必须区别于 mean 条件化方差。"""

    plan = compile_network(_pair_plan())
    config = _theory_config()
    state, results, _steps = _collect(
        plan, config, _pair_queries(starts=(0,)), 2
    )
    assert len(results) == 2
    by_key = _by_key(results)
    pair = by_key[("pair", 0)]
    assert pair.valid and pair.reason is None
    assert pair.start_slot == 0 and pair.end_slot == 2
    assert pair.target_names == ("u0", "u1")
    np.testing.assert_allclose(
        pair.mean, [0.0, math.sqrt(2.0) * ALPHA.real], atol=1e-12, rtol=0
    )
    np.testing.assert_allclose(
        pair.covariance, [[VAR, COV], [COV, VAR]], atol=1e-10, rtol=0
    )
    total = by_key[("sum", 0)]
    assert total.target_names == ("s",)
    np.testing.assert_allclose(
        total.mean, [math.sqrt(2.0) * ALPHA.real], atol=1e-12, rtol=0
    )
    # 漏掉交叉项会得到 2*VAR=1.81；完整式是 2*(VAR+COV)=0.30119。
    np.testing.assert_allclose(
        total.covariance[0, 0], 2.0 * (VAR + COV), atol=1e-10, rtol=0
    )
    assert abs(total.covariance[0, 0] - 2.0 * VAR) > 1.0
    # 理论态不产生条件读数、条件态记录或消耗集合。
    assert state.run_kind == "unconditional"
    assert state.readouts == {} and state.consumed == set()
    assert moment_results(state)  # 详细模式保留完成结果

    # 旧的 initialize + mean 是条件化路径：HD0 的均值结果把延迟模方差压到
    # 条件方差 0.276143，而 MomentResult 给出的是无条件 0.905328。
    conditional = initialize(plan, RunConfig(measurement_mode="mean", observe=()))
    cond_step = step_slot(plan, conditional)
    # 每槽两个零差：HD0 测本槽 out0，HD1 测延时线本槽到达的模（第 0 槽是初始真空）。
    assert len(cond_step.records) == 2 and len(cond_step.state.readouts) == 2
    in_flight = next(e for e in cond_step.state.tdm.in_flight if e.due_slot == 1)
    cond_variance = cond_step.state.tdm.reduced([in_flight.mode]).V[0, 0]
    assert cond_variance == pytest.approx(COND_VAR, abs=1e-10, rel=0)
    assert abs(COND_VAR - VAR) > 0.5
    assert pair.covariance[1, 1] == pytest.approx(VAR, abs=1e-10, rel=0)
    assert pair.covariance[1, 1] != pytest.approx(cond_variance, abs=1e-3)


def test_overlapping_sliding_windows_and_incomplete_finalize():
    """滑动/重叠窗口共用读数事件、逐窗口独立累积；提前结束不标成有效。"""

    plan = compile_network(_pair_plan())
    config = _theory_config()
    queries = _pair_queries(sliding_first=0, sliding_last=None, sliding_period=1)
    state, results, _ = _collect(plan, config, queries, 4)
    by_key = _by_key(results)
    # 4 槽后：start 0,1,2 的 pair/sum 都完成；start 3 等待 HD1@4，尚未完成。
    assert set(by_key) == {
        (name, start) for name in ("pair", "sum") for start in (0, 1, 2)
    }
    for start in (0, 1, 2):
        pair = by_key[("pair", start)]
        assert pair.valid and pair.end_slot == start + 2
        np.testing.assert_allclose(
            pair.mean, [0.0, math.sqrt(2.0) * ALPHA.real], atol=1e-12, rtol=0
        )
        np.testing.assert_allclose(
            pair.covariance, [[VAR, COV], [COV, VAR]], atol=1e-10, rtol=0
        )
        total = by_key[("sum", start)]
        np.testing.assert_allclose(
            total.covariance[0, 0], 2.0 * (VAR + COV), atol=1e-10, rtol=0
        )
    assert set(state.moment_state.pending) == {("pair", 3), ("sum", 3)}

    finished = finalize_moments(plan, state)
    bad = _by_key(finished.moment_results)
    assert set(bad) == {("pair", 3), ("sum", 3)}
    for result in bad.values():
        assert not result.valid and result.reason == "incomplete"
        assert np.isnan(result.mean).all()
        assert np.isnan(result.covariance).all()
    assert finished.state.moment_state.pending == {}
    # finalize 不修改原状态；重复 finalize 无新增。
    assert ("pair", 3) in state.moment_state.pending
    assert finalize_moments(plan, finished.state).moment_results == ()

    # 预热只推进、不把未完成窗口标为失败。
    fresh = initialize_moments(plan, config, queries)
    warmed = warmup(plan, fresh, 2)
    assert all(result.valid for result in warmed.moment_results)
    assert {r.start_slot for r in warmed.moment_results} == {0}
    assert set(warmed.state.moment_state.pending) == {("pair", 1), ("sum", 1)}
    assert not any(r.reason == "incomplete" for r in warmed.moment_results)


def test_missing_sample_and_invalid_calibration_never_zero_fill_partial_windows():
    """已积累部分矩的待完成窗口收到漏样/无效标定后必须失效，不能用零补齐。"""

    plan = compile_network(_pair_plan())
    config = _theory_config()
    queries = _pair_queries(sliding_first=0, sliding_last=None, sliding_period=1)

    state = initialize_moments(plan, config, queries)
    r0 = step_slot(plan, state)
    state = r0.state
    # 槽 0 末：pair/sum 的 start=0 已积累 HD0@0，仍等 HD1@1。
    assert ("pair", 0) in state.moment_state.pending
    assert state.moment_state.pending[("pair", 0)].mean[0] == pytest.approx(0.0)
    drop_key = EventKey("HD1", "out", 1, "homodyne")
    dropped = mark_missing_samples(plan, state, [drop_key])
    invalid = _by_key(dropped.moment_results)
    assert set(invalid) == {("pair", 0), ("sum", 0)}
    for result in invalid.values():
        assert not result.valid and result.reason == "missing_sample"
        assert np.isnan(result.mean).all() and np.isnan(result.covariance).all()
    # 原状态不被修改；后续新窗口不受影响。
    assert ("pair", 0) in state.moment_state.pending
    state2, results2, _ = _collect(plan, config, queries, 3, state=dropped.state)
    assert ("pair", 0) not in _by_key(results2)  # 失效窗口不会再出现为有效
    assert ("pair", 1) in _by_key(results2) and _by_key(results2)[("pair", 1)].valid
    assert ("pair", 2) in _by_key(results2) and _by_key(results2)[("pair", 2)].valid
    assert all(r.valid for r in results2)

    # 无效标定可只作用于一个查询：另一查询继续有效；原状态不受影响。
    state = initialize_moments(plan, config, queries)
    state = step_slot(plan, state).state
    calib = invalidate_moments(
        plan, state, reason="invalid_calibration", query_names=("pair",)
    )
    assert [(r.query, r.start_slot, r.reason) for r in calib.moment_results] == [
        ("pair", 0, "invalid_calibration")
    ]
    assert ("sum", 0) in calib.state.moment_state.pending
    assert ("pair", 0) in state.moment_state.pending
    continued, later, _ = _collect(plan, config, queries, 2, state=calib.state)
    assert ("sum", 0) in _by_key(later) and _by_key(later)[("sum", 0)].valid
    assert ("pair", 0) not in _by_key(later)
    assert ("pair", 1) in _by_key(later)
    assert ("sum", 1) in _by_key(later)


def test_explicit_entry_and_query_validation_reject_unsupported_requests():
    """无条件入口独立于条件 mean；坏查询/自适应/外差/非高斯输入明确拒绝。"""

    plan = compile_network(_pair_plan())
    queries = _pair_queries(starts=(0,))

    # 旧入口 + mean 仍是条件化语义：产生 readout 记录，moment_state 为 None。
    old = initialize(plan, RunConfig(measurement_mode="mean", observe=()))
    assert old.run_kind == "conditional" and old.moment_state is None
    assert len(step_slot(plan, old).records) == 2

    # 显式入口产生无条件状态：不产生条件读数。
    theory = initialize_moments(plan, _theory_config(), queries)
    assert theory.run_kind == "unconditional" and theory.moment_state is not None
    res = step_slot(plan, theory)
    assert res.records == () and res.state.readouts == {}

    for mode in ("sample", "replay"):
        with pytest.raises(RunError, match="measurement_mode"):
            initialize_moments(
                plan, RunConfig(measurement_mode=mode, observe=()), queries
            )
    readout_key = EventKey("HD0", "out", 0, "homodyne")
    with pytest.raises(RunError, match="readout"):
        initialize_moments(
            plan,
            RunConfig(measurement_mode="mean", readouts={readout_key: 0.1}, observe=()),
            queries,
        )
    with pytest.raises(RunError, match="unsupported input state kind"):
        initialize_moments(
            plan,
            RunConfig(
                measurement_mode="mean",
                observe=(),
                inputs={"S1": {0: InputState(kind="fock")}},
            ),
            queries,
        )

    # 自适应前馈/外差计划在查询验证时明确拒绝并指出设备。
    ff_plan = compile_network(feedforward_measure_network())
    ff_query = (
        MomentQuery(
            "ff",
            (MomentTarget("y", (MomentTerm("hy", 0, 1.0),)),),
            starts=(0,),
        ),
    )
    with pytest.raises(RunError, match="feed-forward"):
        initialize_moments(ff_plan, _theory_config(), ff_query)
    het_plan = compile_network(conditional_network(measurement_kind="heterodyne"))
    het_query = (
        MomentQuery(
            "het",
            (MomentTarget("m", (MomentTerm("meas", 0, 1.0),)),),
            starts=(0,),
        ),
    )
    with pytest.raises(RunError, match="heterodyne"):
        initialize_moments(het_plan, _theory_config(), het_query)

    term = MomentTerm
    target = MomentTarget
    bad_queries = [
        (),
        (MomentQuery("q", (target("a", ()),), starts=(0,)),),
        (MomentQuery("q", (target("a", (term("NOPE", 0, 1.0),)),), starts=(0,)),),
        (MomentQuery("q", (target("a", (term("HD0", -1, 1.0),)),), starts=(0,)),),
        (MomentQuery("q", (target("a", (term("HD0", 0, float("nan")),)),), starts=(0,)),),
        (MomentQuery("q", (target("a", (term("HD0", 0, 1j),)),), starts=(0,)),),
        (MomentQuery("q", (target("a", (term("HD0", 0, 1.0),)),), starts=()),),
        (MomentQuery("q", (target("a", (term("HD0", 0, 1.0),)),), starts=(-1,)),),
        (MomentQuery("q", (target("a", (term("HD0", 0, 1.0),)),), starts=(True,)),),
        (
            MomentQuery("q", (target("a", (term("HD0", 0, 1.0),)),), starts=(0, 0)),
        ),
        (
            MomentQuery(
                "q", (target("a", (term("HD0", 0, 1.0),)),), starts=(0,), sliding_first=0
            ),
        ),
        (
            MomentQuery(
                "q", (target("a", (term("HD0", 0, 1.0),)),), sliding_first=0, sliding_period=0
            ),
        ),
        (
            MomentQuery(
                "q",
                (target("a", (term("HD0", 0, 1.0),)),),
                sliding_first=2,
                sliding_last=1,
            ),
        ),
        (
            MomentQuery(
                "q",
                (target("a", (term("HD0", 0, 1.0),)), target("a", (term("HD0", 1, 1.0),))),
                starts=(0,),
            ),
        ),
        (
            MomentQuery("q", (target("a", (term("HD0", 0, 1.0),)),), starts=(0,)),
            MomentQuery("q", (target("b", (term("HD0", 0, 1.0),)),), starts=(0,)),
        ),
        (
            MomentQuery("q", (target("a", (term("HD1", 0, 1.0),)),), starts=(0,)),
            MomentQuery("q", (target("b", (term("HD0", 0, 1.0),)),), starts=(0,)),
        ),
    ]
    for bad in bad_queries:
        with pytest.raises(RunError):
            validate_moment_queries(plan, bad)


def test_theory_snapshot_resume_query_fingerprint_and_bounded_sliding():
    """查询/策略纳入版本校验；续接与不中断一致；有界滑动只留常量窗口。"""

    plan = compile_network(_pair_plan())
    queries = _pair_queries(sliding_first=0, sliding_last=None, sliding_period=1)
    config = _theory_config()
    straight = initialize_moments(plan, config, queries)
    all_results: list[MomentResult] = []
    step_results = []
    for _ in range(8):
        result = step_slot(plan, straight)
        straight = result.state
        step_results.append(result)
        all_results.extend(result.moment_results)
    snap = snapshot(step_results[3].state)
    # 用不同查询恢复必须失败；相同查询可恢复并和原轨迹一致。
    other_queries = _pair_queries(starts=(0,))
    with pytest.raises(ConfigMismatchError):
        resume_moments(plan, snap, queries=other_queries)
    with pytest.raises(ConfigMismatchError):
        resume_moments(plan, snap, config=replace(config, check_policy="strict"))
    branch = resume_moments(plan, snap, config=config, queries=queries)
    branch_results: list[MomentResult] = []
    branch_steps = []
    for _ in range(4):
        result = step_slot(plan, branch)
        branch = result.state
        branch_steps.append(result)
        branch_results.extend(result.moment_results)
    # 第 4..7 槽的增量与不中断一致。
    for offset in range(4):
        expected = step_results[4 + offset]
        got = branch_steps[offset]
        assert [(r.query, r.start_slot, r.valid, r.reason) for r in got.moment_results] == [
            (r.query, r.start_slot, r.valid, r.reason)
            for r in expected.moment_results
        ]
        for a, b in zip(got.moment_results, expected.moment_results, strict=True):
            np.testing.assert_allclose(a.mean, b.mean, atol=0, rtol=0)
            np.testing.assert_allclose(a.covariance, b.covariance, atol=0, rtol=0)
    np.testing.assert_allclose(
        branch.tdm.state.V, straight.tdm.state.V, atol=1e-12, rtol=0
    )
    assert branch.slot == straight.slot == 7
    # 快照前的旧状态不受分支续接影响。
    assert snap.slot == 3 and len(snap.moment_state.pending) == 2

    # 有界模式：待完成窗口按跨度和周期有界，完成结果只交付不保留。
    bounded_cfg = _theory_config(history="bounded")
    assert bounded_cfg.observe == ()
    state = initialize_moments(plan, bounded_cfg, queries)
    collected: list[MomentResult] = []
    max_pending = 0
    for _ in range(30):
        result = step_slot(plan, state)
        state = result.state
        collected.extend(result.moment_results)
        max_pending = max(max_pending, len(state.moment_state.pending))
        # 每个查询的窗口跨度 2 槽、周期 1：待完成窗口每查询最多 1 个。
        assert len(state.moment_state.pending) <= 2 * len(queries)
        assert state.moment_state.results == []  # 完成结果已交付，未在状态里累积
        assert state.logs == [] and state.readouts == {} and state.tdm.nmode == 1
        assert state.tdm.status(next(iter(state.tdm.mode_ids))) != "discarded"
    assert max_pending == 2
    # 槽内窗口新建先于旧窗口完成，因此峰值是每查询 2 个（跨度 2/周期 1），
    # 与运行长度无关；槽末待完成窗口每查询 1 个。
    assert state.container_peaks["moment_windows"] <= 2 * len(queries)
    by_start = _by_key(collected)
    assert all(result.valid for result in collected)
    assert {("pair", k) for k in range(29)} <= set(by_start)
    assert {("sum", k) for k in range(29)} <= set(by_start)
    for k in range(29):
        pair = by_start[("pair", k)]
        np.testing.assert_allclose(
            pair.covariance, [[VAR, COV], [COV, VAR]], atol=1e-10, rtol=0
        )
    assert by_start[("pair", 8)].covariance[0, 0] == pytest.approx(VAR, abs=1e-10)
    # 有界模式仍能标记漏样/提前结束，并通过 StepResult 交付失效结果。
    tail = finalize_moments(plan, state)
    assert len(tail.moment_results) == 2  # pair/sum 的 start=29 未完成
    assert all(
        not r.valid and r.reason == "incomplete" and np.isnan(r.mean).all()
        for r in tail.moment_results
    )


def test_variance_of_sum_and_difference_uses_cross_covariance():
    """显式验证 Var(x1±x2)=V11+V22±2V12，且同一读数可在两个组合中复用。"""

    plan = compile_network(_pair_plan())
    query = MomentQuery(
        name="plus_minus",
        targets=(
            MomentTarget("u0", (MomentTerm("HD0", 0, 1.0),)),
            MomentTarget("u1", (MomentTerm("HD1", 1, 1.0),)),
            MomentTarget(
                "plus",
                (MomentTerm("HD0", 0, 1.0), MomentTerm("HD1", 1, 1.0)),
            ),
            MomentTarget(
                "minus",
                (MomentTerm("HD0", 0, 1.0), MomentTerm("HD1", 1, -1.0)),
            ),
        ),
        starts=(0,),
    )
    _state, results, _steps = _collect(plan, _theory_config(), (query,), 2)
    assert len(results) == 1
    result = results[0]
    assert result.valid and result.target_names == ("u0", "u1", "plus", "minus")
    V = result.covariance
    np.testing.assert_allclose(V[0, 0], VAR, atol=1e-10, rtol=0)
    np.testing.assert_allclose(V[1, 1], VAR, atol=1e-10, rtol=0)
    np.testing.assert_allclose(V[0, 1], COV, atol=1e-10, rtol=0)
    np.testing.assert_allclose(V[2, 2], VAR + VAR + 2.0 * COV, atol=1e-10, rtol=0)
    np.testing.assert_allclose(V[3, 3], VAR + VAR - 2.0 * COV, atol=1e-10, rtol=0)
    assert abs(V[2, 2] - V[3, 3]) > 1.0
    # 两个组合确实用同一批读数（权重相反时差即 4*Cov）。
    np.testing.assert_allclose(V[2, 2] - V[3, 3], 4.0 * COV, atol=1e-10, rtol=0)


def _keep_reference_plan():
    """Same linear network as _keep_homodyne_plan, but with keep terminals."""

    instances = (
        squeezed_source("S1", 0.35, 0.18),
        coherent_source("S2", 0.21 - 0.13j),
        phase_shifter("PH", 0.43),
        beamsplitter("BS", 0.37, -0.22),
        loss("LOSS", 0.83),
        delay("DL", 1),
        keep("K0"),
        keep("K1"),
    )
    connections = (
        _wire(("S1", "out"), ("PH", "in")),
        _wire(("PH", "out"), ("BS", "in0")),
        _wire(("S2", "out"), ("BS", "in1")),
        _wire(("BS", "out0"), ("K0", "in")),
        _wire(("BS", "out1"), ("LOSS", "in")),
        _wire(("LOSS", "out"), ("DL", "in")),
        _wire(("DL", "out"), ("K1", "in")),
    )
    return Network(instances=instances, connections=connections, name="moment_keep")


def _homodyne_reference_plan():
    instances = (
        squeezed_source("S1", 0.35, 0.18),
        coherent_source("S2", 0.21 - 0.13j),
        phase_shifter("PH", 0.43),
        beamsplitter("BS", 0.37, -0.22),
        loss("LOSS", 0.83),
        delay("DL", 1),
        homodyne("HD0", 0.0),
        homodyne("HD1", 0.0),
    )
    connections = (
        _wire(("S1", "out"), ("PH", "in")),
        _wire(("PH", "out"), ("BS", "in0")),
        _wire(("S2", "out"), ("BS", "in1")),
        _wire(("BS", "out0"), ("HD0", "in")),
        _wire(("BS", "out1"), ("LOSS", "in")),
        _wire(("LOSS", "out"), ("DL", "in")),
        _wire(("DL", "out"), ("HD1", "in")),
    )
    return Network(instances=instances, connections=connections, name="moment_hd")


def test_keep_run_expanded_full_joint_covariance_matches_moment_projection():
    """末端改 keep 的独立全展开联合态 → 按权重投影；与跨槽矩逐项一致。"""

    keep_plan = compile_network(_keep_reference_plan())
    expanded = run_expanded(
        keep_plan, 3, RunConfig(measurement_mode="mean", observe=())
    )
    tdm = expanded.final_state
    # keep 保留的是输入模式身份；用 keep 日志把 (K0/K1, slot) 映射到保留模式，
    # 再按各保留模式的物理下标取 x 象限（xxpp：全部 x 在前）。
    kept: dict[tuple[str, int], int] = {}
    for entry in expanded.logs:
        if entry.action != "keep":
            continue
        record = tdm.records[entry.mode]
        assert record.status == "kept" and record.physical is not None
        kept[(str(entry.instance), int(entry.slot))] = record.physical
    expected_keys = {
        (instance, slot) for instance in ("K0", "K1") for slot in range(3)
    }
    assert set(kept) == expected_keys
    positions = [kept[(instance, slot)] for instance, slot in (
        ("K0", 0), ("K1", 0), ("K0", 1), ("K1", 1), ("K0", 2), ("K1", 2)
    )]
    # 六模只取 x 块（xxpp：全部 x 在前）。
    means6 = tdm.state.rbar[positions].copy()
    full_V = tdm.state.V
    cov6 = full_V[np.ix_(positions, positions)].copy()
    # 独立权重：u0 = HD0@0 + 0.3 HD1@1, u1 = -0.5 HD0@0 + 1.0 HD1@2。
    # 两个目标共享 HD0@0 读数，因此有非零交叉协方差。
    order = {
        ("K0", 0): 0, ("K1", 0): 1, ("K0", 1): 2,
        ("K1", 1): 3, ("K0", 2): 4, ("K1", 2): 5,
    }
    W = np.zeros((2, 6))
    W[0, order[("K0", 0)]] = 1.0
    W[0, order[("K1", 1)]] = 0.3
    W[1, order[("K0", 0)]] = -0.5
    W[1, order[("K1", 2)]] = 1.0
    mean_ref = W @ means6
    cov_ref = W @ cov6 @ W.T
    assert abs(mean_ref).max() > 1e-4  # 非零相位/相干幅度产生非零均值

    plan = compile_network(_homodyne_reference_plan())
    query = MomentQuery(
        name="projected",
        targets=(
            MomentTarget(
                "u0",
                (
                    MomentTerm("HD0", 0, 1.0),
                    MomentTerm("HD1", 1, 0.3),
                ),
            ),
            MomentTarget(
                "u1",
                (
                    MomentTerm("HD0", 0, -0.5),
                    MomentTerm("HD1", 2, 1.0),
                ),
            ),
        ),
        starts=(0,),
    )
    _state, results, _steps = _collect(
        plan, _theory_config(observe=("slot_end",)), (query,), 3
    )
    assert len(results) == 1
    result = results[0]
    assert result.valid and result.end_slot == 3
    np.testing.assert_allclose(result.mean, mean_ref, atol=1e-10, rtol=0)
    np.testing.assert_allclose(result.covariance, cov_ref, atol=1e-9, rtol=0)
    assert abs(cov_ref[0, 1]) > 1e-4  # 非零目标间协方差
