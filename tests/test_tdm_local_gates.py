"""T2 — 局部门行列更新、校验开销与快照保护（V07b）。

局部门必须在完整联合态上做块更新：受作用模式按下标重排成 ``J``（先全部 x，
后全部 p），其余模式为 ``K``。只读旧块、写回全部交叉块，保留远端关联。
同一输入的稠密门 ``apply_optical_gate`` 始终保留为严格参照。
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.gaussian.gates import beamsplitter, displace, phase, squeeze, two_mode_squeeze
from cvsim.gaussian.state import GaussianState
from cvsim.tdm._gates import apply_local_gate, apply_optical_gate, local_affine
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import StateError
from cvsim.tdm.network import EventKey
from cvsim.tdm.runtime import initialize, snapshot, step_event, step_slot
from cvsim.tdm.state import TdmState
from tests.tdm_helpers import (
    assert_slices_close,
    conditional_network,
    feedforward_measure_network,
    six_path_network,
)


def _correlated_state(n: int = 5) -> GaussianState:
    st = GaussianState.vacuum(n)
    st = squeeze(st, 0.31, 0, phi=0.2)
    st = two_mode_squeeze(st, 0.28, 0, n - 1)
    st = beamsplitter(st, 1, min(3, n - 1), 0.4, 0.25)
    st = displace(st, 0.35 - 0.22j, 2)
    st = phase(st, 0.17, n - 1)
    if n >= 6:
        st = squeeze(st, 0.22, 4, phi=-0.3)
    return st


def _assert_same_state(got: GaussianState, expected: GaussianState, atol: float = 1e-12) -> None:
    assert got.nmode == expected.nmode
    np.testing.assert_allclose(got.V, expected.V, atol=atol, rtol=0)
    np.testing.assert_allclose(got.rbar, expected.rbar, atol=atol, rtol=0)


@pytest.mark.parametrize(
    ("kind", "params", "physical"),
    [
        ("beamsplitter", {"theta": 0.37, "phi": 0.42}, (3, 0)),
        ("beamsplitter", {"theta": -math.pi / 4, "phi": 0.0}, (4, 1)),
        ("phase", {"theta": 0.61}, (4,)),
        ("displace", {"alpha": 0.3 - 0.7j}, (2,)),
        ("displace", {"alpha": 1j}, (0,)),
        ("loss", {"T": 0.42}, (1,)),
        ("loss", {"T": 0.0}, (4,)),
        ("loss", {"T": 1.0}, (0,)),
    ],
)
def test_local_gate_matches_dense_on_correlated_state(kind, params, physical):
    """非邻接/逆序模、压缩关联、复位移、非零相移与 T=0/1 全部与稠密一致。"""

    st = _correlated_state(5)
    dense = apply_optical_gate(st, kind, params, physical)
    local = apply_local_gate(st, kind, params, physical)
    _assert_same_state(local, dense)
    # 结果拥有独立数组，后续写入不能污染旧态。
    assert not np.shares_memory(local.V, st.V)
    assert not np.shares_memory(local.rbar, st.rbar)
    old_v = st.V.copy()
    old_r = st.rbar.copy()
    local.V[0, 0] += 0.5
    local.rbar[0] += 0.5
    np.testing.assert_array_equal(st.V, old_v)
    np.testing.assert_array_equal(st.rbar, old_r)


def test_local_affine_shapes_and_conventions():
    """local_affine 返回小矩阵，端口顺序与辛矩阵约定保持一致。"""

    X, Y, d = local_affine("beamsplitter", {"theta": -math.pi / 4, "phi": 0.0})
    assert X.shape == (4, 4) and Y.shape == (4, 4) and d.shape == (4,)
    # 上出取差、下出取和：x_out0=(x0-x1)/√2，x_out1=(x0+x1)/√2。
    np.testing.assert_allclose(X[0], [1 / math.sqrt(2), -1 / math.sqrt(2), 0, 0], atol=1e-15)
    np.testing.assert_allclose(X[1], [1 / math.sqrt(2), 1 / math.sqrt(2), 0, 0], atol=1e-15)
    np.testing.assert_allclose(Y, np.zeros((4, 4)), atol=0)

    X, Y, d = local_affine("loss", {"T": 0.64})
    np.testing.assert_allclose(X, np.eye(2) * 0.8, atol=1e-15)
    np.testing.assert_allclose(Y, np.eye(2) * (1 - 0.64) / 2, atol=1e-15)
    np.testing.assert_allclose(d, np.zeros(2), atol=0)

    X, Y, d = local_affine("displace", {"alpha": 0.2 - 0.3j})
    np.testing.assert_allclose(X, np.eye(2), atol=0)
    np.testing.assert_allclose(Y, np.zeros((2, 2)), atol=0)
    np.testing.assert_allclose(d, [math.sqrt(2) * 0.2, math.sqrt(2) * -0.3], atol=1e-15)

    X, _Y, _d = local_affine("phase", {"theta": math.pi / 2})
    np.testing.assert_allclose(X, [[0.0, -1.0], [1.0, 0.0]], atol=1e-15)
    with pytest.raises(ValueError):
        local_affine("unknown", {})


def test_local_gate_keeps_far_end_correlations_in_133_modes():
    """133 模：只更新两模块，其他块保持原值，远端关联与稠密参照一致。"""

    n = 133
    st = GaussianState.vacuum(n)
    st = two_mode_squeeze(st, 0.18, 0, n - 1)
    st = squeeze(st, 0.27, 100, 0.13)
    st = beamsplitter(st, 5, 120, 0.35, 0.21)
    physical = (100, 2)
    params = {"theta": 0.41, "phi": -0.3}
    dense = apply_optical_gate(st, "beamsplitter", params, physical)
    local = apply_local_gate(st, "beamsplitter", params, physical)
    _assert_same_state(local, dense, atol=2e-12)
    # 远端 0 与 132 的压缩关联仍在（未被局部更新切断）。
    assert abs(local.V[0, 132]) > 1e-3
    # 不在 J 内的块保持逐位不变（只允许整体对称化带来的舍入误差）。
    j = [100, 2, n + 100, n + 2]
    k = [i for i in range(2 * n) if i not in set(j)]
    np.testing.assert_allclose(local.V[np.ix_(k, k)], st.V[np.ix_(k, k)], atol=1e-15, rtol=0)


def test_local_gate_phase_and_pure_imaginary_displacement_mix_xp():
    """非零相位让 x/p 混合；纯虚位移只改 p 均值，与稠密逐元素相同。"""

    st = _correlated_state(4)
    dense = apply_optical_gate(st, "phase", {"theta": 0.7}, (1,))
    local = apply_local_gate(st, "phase", {"theta": 0.7}, (1,))
    _assert_same_state(local, dense)
    # 相移后出现非零 x-p 交叉协方差，确认不是只旋转对角块。
    assert np.max(np.abs(local.V[:4, 4:])) > 1e-3

    dense = apply_optical_gate(st, "displace", {"alpha": 1.1j}, (2,))
    local = apply_local_gate(st, "displace", {"alpha": 1.1j}, (2,))
    _assert_same_state(local, dense)
    np.testing.assert_allclose(local.V, st.V, atol=0)
    assert local.rbar[2] == st.rbar[2]
    assert local.rbar[6] == pytest.approx(st.rbar[6] + math.sqrt(2) * 1.1, abs=1e-15)


def test_runtime_local_and_dense_agree_on_six_path_with_delay_and_phases():
    """六路网络含延时、相移、损耗与丢弃/保留；局部与稠密逐切面一致。"""

    plan = compile_network(six_path_network())
    dense_cfg = RunConfig(measurement_mode="mean", gate_impl="dense")
    local_cfg = RunConfig(measurement_mode="mean", gate_impl="local")
    dense = initialize(plan, dense_cfg)
    local = initialize(plan, local_cfg)
    for _ in range(4):
        dense_res = step_slot(plan, dense)
        local_res = step_slot(plan, local)
        dense, local = dense_res.state, local_res.state
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(
                dense.slices[(dense.slot, stage)], local.slices[(local.slot, stage)]
            )
    np.testing.assert_allclose(dense.tdm.state.V, local.tdm.state.V, atol=1e-12, rtol=0)
    np.testing.assert_allclose(dense.tdm.state.rbar, local.tdm.state.rbar, atol=1e-12, rtol=0)
    assert list(dense.tdm.mode_ids) == list(local.tdm.mode_ids)


def test_runtime_local_matches_dense_for_replay_heterodyne_and_feedforward():
    """连续多门后的零差/外差回放与自适应前馈，局部与稠密一致。"""

    # 1) 外差 + 条件态，使用固定回放记录。
    cond_plan = compile_network(conditional_network(measurement_kind="heterodyne"))
    readouts = {
        cond_plan.readout_key(slot, "meas"): (0.17 - 0.11j if slot % 2 == 0 else -0.2 + 0.05j)
        for slot in range(3)
    }
    dense = initialize(
        cond_plan,
        RunConfig(measurement_mode="replay", readouts=readouts, gate_impl="dense"),
    )
    local = initialize(
        cond_plan,
        RunConfig(measurement_mode="replay", readouts=readouts, gate_impl="local"),
    )
    for _ in range(3):
        dense, local = step_slot(cond_plan, dense).state, step_slot(cond_plan, local).state
        assert_slices_close(
            dense.slices[(dense.slot, "slot_end")], local.slices[(local.slot, "slot_end")]
        )
    np.testing.assert_allclose(dense.tdm.state.V, local.tdm.state.V, atol=1e-12, rtol=0)

    # 2) 零总延时前馈：同一槽读出驱动后续位移和零差角；回放与 mean 都对照。
    ff_plan = compile_network(
        feedforward_measure_network(visible_after=0, control_delay=0)
    )
    ff_hd = [event.instance for event in ff_plan.events if event.kind == "homodyne"]
    for mode in ("mean", "replay"):
        readout = {
            ff_plan.readout_key(slot, name): 0.23 * (-1) ** slot + 0.01 * index
            for slot in range(3)
            for index, name in enumerate(ff_hd)
        }
        kwargs = {"readouts": readout} if mode == "replay" else {}
        dense_cfg = RunConfig(
            measurement_mode=mode, gate_impl="dense", **kwargs
        )
        local_cfg = RunConfig(measurement_mode=mode, gate_impl="local", **kwargs)
        dense_state = initialize(ff_plan, dense_cfg)
        local_state = initialize(ff_plan, local_cfg)
        for _ in range(3):
            dense_state = step_slot(ff_plan, dense_state).state
            local_state = step_slot(ff_plan, local_state).state
            for stage in ("pre_measure", "post_measure", "slot_end"):
                a = dense_state.slices[(dense_state.slot, stage)]
                b = local_state.slices[(local_state.slot, stage)]
                assert_slices_close(a, b, atol=1e-11)


def test_injected_nonphysical_state_is_rejected_and_prior_state_unchanged():
    """非物理协方差必须被拦截；失败后先前的状态与独立快照逐位不变。"""

    st = _correlated_state(3)
    ids = [EventKey("s", "out", i, "squeezed") for i in range(3)]
    tdm = TdmState.from_state(st, ids)
    keep_v = tdm.state.V.copy()
    keep_r = tdm.state.rbar.copy()
    keep_ids = list(tdm.mode_ids)
    keep_records = set(tdm.records)

    bad = apply_local_gate(st, "phase", {"theta": 0.2}, (1,))
    bad.V[0, 0] = -1.0  # 对称、有限，但违反不确定性关系
    with pytest.raises(StateError):
        tdm.replace_modes([ids[1]], [EventKey("ph", "out", 0, "phase")], bad)
    # replace_modes 在修改记录前完成校验，tdm 与独立副本不变。
    assert list(tdm.mode_ids) == keep_ids
    np.testing.assert_array_equal(tdm.state.V, keep_v)
    np.testing.assert_array_equal(tdm.state.rbar, keep_r)
    assert set(tdm.records) == keep_records

    bad_remove = GaussianState(
        V=np.array([[-1.0, 0.0], [0.0, 0.5]]), rbar=np.zeros(2)
    )
    with pytest.raises(StateError):
        tdm._remove_mode_with_state(ids[0], bad_remove, "discarded")
    np.testing.assert_array_equal(tdm.state.V, keep_v)
    np.testing.assert_array_equal(tdm.state.rbar, keep_r)
    assert list(tdm.mode_ids) == keep_ids

    # 先前保存的独立快照不随后续写入变化。
    snap = snapshot(
        initialize(
            compile_network(conditional_network(measurement_kind="heterodyne")),
            RunConfig(measurement_mode="replay", readouts={
                EventKey("meas", "out", 0, "heterodyne"): 0.2,
            }),
        )
    )
    snap_v = snap.tdm.state.V.copy()
    np.testing.assert_array_equal(snap.tdm.state.V, snap_v)
    # 直接改坏另一个独立副本不能影响当前 tdm。
    tampered = snapshot(snap)
    tampered.tdm.state.V[:] = -1.0
    np.testing.assert_array_equal(snap.tdm.state.V, snap_v)


def test_combined_validation_calls_full_check_once_per_replacement(monkeypatch):
    """replace_modes / _remove_mode_with_state 不再对同一份新状态做两次全谱检查。"""

    original = GaussianState.is_physical
    calls = {"n": 0}

    def counted(self, *, atol: float = 1e-10) -> bool:
        calls["n"] += 1
        return original(self, atol=atol)

    monkeypatch.setattr(GaussianState, "is_physical", counted)
    ids = [EventKey("s", "out", i, "squeezed") for i in range(3)]
    tdm = TdmState.from_state(_correlated_state(3), ids)
    calls["n"] = 0
    new_state = apply_local_gate(tdm.state, "phase", {"theta": 0.2}, [1])
    tdm.replace_modes([ids[1]], [EventKey("ph", "out", 0, "phase")], new_state)
    assert calls["n"] == 1

    calls["n"] = 0
    tdm.discard(ids[0])
    assert calls["n"] == 1


@pytest.mark.parametrize("policy", ["strict", "slot"])
def test_check_policy_slot_matches_strict_and_public_step_event_stays_strict(policy):
    """整槽校验策略与逐事件严格策略结果一致，公开单步仍做完整物理检查。"""

    plan = compile_network(six_path_network())
    base = RunConfig(measurement_mode="mean", check_policy="strict")
    opt = RunConfig(measurement_mode="mean", check_policy=policy)
    strict_state = initialize(plan, base)
    opt_state = initialize(plan, opt)
    for _ in range(3):
        strict_state = step_slot(plan, strict_state).state
        opt_state = step_slot(plan, opt_state).state
        for stage in ("pre_measure", "post_measure", "slot_end"):
            assert_slices_close(
                strict_state.slices[(strict_state.slot, stage)],
                opt_state.slices[(opt_state.slot, stage)],
            )
    np.testing.assert_allclose(
        strict_state.tdm.state.V, opt_state.tdm.state.V, atol=1e-12, rtol=0
    )

    # 公开单步事件（即使配置选择 slot 策略）必须拒绝被篡改的非物理输入。
    corrupted = snapshot(opt_state)
    corrupted.tdm.state.V[:] *= -1.0
    with pytest.raises(StateError):
        step_event(plan, corrupted)
    # 传入的旧状态不因失败而改变。
    np.testing.assert_allclose(opt_state.tdm.state.V, strict_state.tdm.state.V, atol=1e-12)

    # 槽末整槽策略也会在提交前做完整不确定性检查并拒绝。
    corrupted2 = snapshot(initialize(plan, opt))
    # 选第 1 槽才到达的在途模式：本槽不会被门或测量作用，只有槽末完整检查能发现它。
    in_flight_mode = next(
        entry.mode for entry in corrupted2.tdm.in_flight if entry.due_slot == 1
    )
    in_flight_physical = corrupted2.tdm.physical(in_flight_mode)
    assert in_flight_physical is not None
    # 让一条本槽不会被门作用的在途模式的 x 方差小于 1/2：有限、对称，但非物理。
    corrupted2.tdm.state.V[in_flight_physical, in_flight_physical] = 1e-6
    with pytest.raises(StateError):
        step_slot(plan, corrupted2)


def test_slot_policy_checks_once_at_slot_end(monkeypatch):
    """slot 策略：事件内不反复做全谱本征值检查，槽末做一次完整检查。"""

    plan = compile_network(six_path_network())
    cfg = RunConfig(measurement_mode="mean", check_policy="slot", observe=())
    state = initialize(plan, cfg)
    original = GaussianState.is_physical
    calls = {"n": 0}

    def counted(self, *, atol: float = 1e-10) -> bool:
        calls["n"] += 1
        return original(self, atol=atol)

    monkeypatch.setattr(GaussianState, "is_physical", counted)
    result = step_slot(plan, state)
    # 一个完整槽只应在槽末提交前做一次完整不确定性检查（其余是有限/对称等廉价检查）。
    assert calls["n"] == 1
    assert result.state.tdm.state.is_physical()
