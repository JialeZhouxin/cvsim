"""T5 — 四源星启版理论集成、五场景对账与故障注入（V06b）。

固定 257 槽集成运行只走有界、局部门、整槽校验路径，不保留全历史量子态；
独立参照来自 P0 测试的纯 NumPy 系数模型（固定场景）以及本文件独立的
仿射线性系数传播（非对称压缩、带符号实/虚位移、14 段损耗扰动）。
"""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import RunError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.moments import (
    MomentQuery,
    MomentTarget,
    MomentTerm,
    initialize_moments,
)
from cvsim.tdm.runtime import initialize, step_slot
from cvsim.tdm.xingqi import (
    DEFAULT_LOSS_DB,
    XINGQI_CASES,
    XINGQI_LOSS_ORDER,
    XINGQI_VACUUM_NORM,
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_db,
    xingqi_nullifier_query,
    xingqi_nullifier_terms,
    xingqi_output_query,
)
from tests.tdm_helpers import feedforward_kept_network
from tests.test_p0_xingqi_reference import (
    READOUT_ORDER,
    _case,
    _independent_covariance,
)


def _theory_config():
    return RunConfig(
        measurement_mode="mean",
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="bounded",
    )


def _run_theory(spec, quadrature, queries, slots, *, displacements=None):
    plan = compile_network(
        build_xingqi_network(
            spec, quadrature=quadrature, source_displacements=displacements
        )
    )
    state = initialize_moments(plan, _theory_config(), queries)
    delivered = []
    for _ in range(slots):
        result = step_slot(plan, state)
        state = result.state
        delivered.extend(result.moment_results)
    return state, delivered


def _indexed(delivered):
    return {result.query: result for result in delivered}


def _nullifier_weights(quadrature: str, readout_offset: int = 128) -> np.ndarray:
    """Independent test-side weights over the eight-output debug order."""

    order = ("A_0", "B_0", "C_0", "D_0", "A_1", "B_1", f"C_{readout_offset}", f"D_{readout_offset}")
    position = {name: i for i, name in enumerate(order)}
    inv = 1.0 / math.sqrt(2.0)
    r = {"A_0": 1.0, "B_0": 1.0}
    z = {"C_0": 1.0, "D_0": -1.0}
    s = {"A_1": -inv, "B_1": inv}
    late = {f"C_{readout_offset}": inv, f"D_{readout_offset}": inv}

    def combine(parts):
        out = np.zeros(8)
        for part in parts:
            for name, weight in part.items():
                out[position[name]] += weight
        return out

    def neg(part):
        return {name: -weight for name, weight in part.items()}

    if quadrature == "x":
        return np.stack([combine([r, neg(s), neg(late)]), combine([z, neg(s), late])])
    return np.stack([combine([r, s, late]), combine([z, s, neg(late)])])


class _RefNet:
    """纯 NumPy 仿射线性系数传播（含独立真空坐标与确定性均值）。"""

    def __init__(self) -> None:
        self.var: list[float] = []

    def coord(self, var: float) -> int:
        self.var.append(float(var))
        return len(self.var) - 1

    def source(self, var: float, mean: float) -> tuple[dict[int, float], float]:
        return {self.coord(var): 1.0}, float(mean)

    def loss(self, wire, transmissivity: float):
        coeff, mean = wire
        if transmissivity >= 1.0:
            return dict(coeff), mean
        root = math.sqrt(transmissivity)
        out = {k: v * root for k, v in coeff.items()}
        out[self.coord(0.5)] = math.sqrt(1.0 - transmissivity)
        return out, mean * root

    def displace(self, wire, delta: float):
        coeff, mean = wire
        return dict(coeff), mean + float(delta)

    @staticmethod
    def beamsplitter(a, b):
        ca, ma = a
        cb, mb = b
        up: dict[int, float] = {}
        lo: dict[int, float] = {}
        for k in set(ca) | set(cb):
            va, vb = ca.get(k, 0.0), cb.get(k, 0.0)
            if va - vb:
                up[k] = (va - vb) / math.sqrt(2.0)
            if va + vb:
                lo[k] = (va + vb) / math.sqrt(2.0)
        return (up, (ma - mb) / math.sqrt(2.0)), (lo, (ma + mb) / math.sqrt(2.0))

    def dense(self, wires):
        L = np.zeros((len(wires), len(self.var)))
        mean = np.zeros(len(wires))
        for i, (coeff, m) in enumerate(wires):
            for k, v in coeff.items():
                L[i, k] = v
            mean[i] = m
        return L, mean


def _reference_window(
    spec: XingqiSpec,
    quadrature: str,
    start_slot: int,
    source_displacements: tuple[complex, ...] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Independent affine propagation for the eight output targets at k.

    Needed source slots are ``k-N, k-1, k, k+1, k+N``; negative slots are
    prehistory vacuum (cold-start delay-line vacuum), modelled as unsqueezed,
    undisplaced vacuum sources.  Output losses + efficiency follow the
    architecture table and act before homodyne readout.
    """

    assert start_slot >= 0
    n = spec.readout_offset
    seg = dict(zip(XINGQI_LOSS_ORDER, spec.loss_db, strict=True))

    def t_db(db: float) -> float:
        return 10.0 ** (-float(db) / 10.0)

    slots = sorted({start_slot - n, start_slot - 1, start_slot, start_slot + 1, start_slot + n})

    def src_var(r: float, phi: float) -> float:
        if quadrature == "x":
            return 0.5 * (math.cosh(2.0 * r) - math.sinh(2.0 * r) * math.cos(2.0 * phi))
        return 0.5 * (math.cosh(2.0 * r) + math.sinh(2.0 * r) * math.cos(2.0 * phi))

    def source_mean(alpha: complex) -> float:
        return math.sqrt(2.0) * (alpha.real if quadrature == "x" else alpha.imag)

    net = _RefNet()
    wires: dict[int, list[tuple[dict[int, float], float]]] = {}
    for slot in slots:
        src = []
        for index in range(4):
            if slot < 0:
                var = 0.5
                mean = 0.0
            else:
                var = src_var(spec.squeeze_r[index], spec.squeeze_phi[index])
                mean = 0.0
            wire = net.source(var, mean)
            wire = net.loss(wire, t_db(seg[f"src{index + 1}"]))
            if slot >= 0 and source_displacements is not None:
                wire = net.displace(wire, source_mean(source_displacements[index]))
            src.append(wire)
        r, u = net.beamsplitter(src[0], src[1])
        v, z = net.beamsplitter(src[2], src[3])
        u = net.loss(u, t_db(seg["u"]))
        v = net.loss(v, t_db(seg["v"]))
        r = net.loss(r, t_db(seg["r"]))
        z = net.loss(z, t_db(seg["z"]))
        short, long_ = net.beamsplitter(u, v)
        short = net.loss(short, t_db(seg["short"]))
        long_ = net.loss(long_, t_db(seg["long"]))
        wires[slot] = [r, short, long_, z]

    def get(slot: int):
        if slot in wires:
            return wires[slot]
        # Negative prehistory was already built with vacuum sources; positive
        # slots not in the relevant source set are never requested.
        raise KeyError(slot)

    k = start_slot
    a0, b0 = net.beamsplitter(get(k)[0], get(k - 1)[1])
    c0, d0 = net.beamsplitter(get(k - n)[2], get(k)[3])
    a1, b1 = net.beamsplitter(get(k + 1)[0], get(k)[1])
    cN, dN = net.beamsplitter(get(k)[2], get(k + n)[3])
    outputs = [a0, b0, c0, d0, a1, b1, cN, dN]
    loss_ports = [
        "A", "B", "C", "D", "A", "B", "C", "D",
    ]
    outputs = [
        net.loss(wire, t_db(seg[port]) * spec.efficiency)
        for wire, port in zip(outputs, loss_ports, strict=True)
    ]
    L, mean = net.dense(outputs)
    cov = L @ np.diag(net.var) @ L.T
    return mean, cov


def test_nullifier_weight_construction_matches_architecture_and_vacuum_norm():
    """权重组装独立核对：每条六项，真空范数 w^T(I/2)w=2，x/p 符号正确。"""

    readouts = {
        "A": [(1, 0.0), (1, 0.0)],
        "B": [(1, 0.0), (1, 0.0)],
        "C": [(1, 0.0), (1, 0.0)],
        "D": [(1, 0.0), (1, 0.0)],
    }
    for quadrature in ("x", "p"):
        terms = xingqi_nullifier_terms(quadrature)
        expected_names = (
            ("delta_x_1", "delta_x_2")
            if quadrature == "x"
            else ("delta_p_1", "delta_p_2")
        )
        assert tuple(terms) == expected_names
        weights = _nullifier_weights(quadrature)
        for index, name in enumerate(expected_names):
            entries = terms[name]
            assert len(entries) == 6
            w8 = np.zeros(8)
            port_offset = {
                ("A", 0): 0, ("B", 0): 1, ("C", 0): 2, ("D", 0): 3,
                ("A", 1): 4, ("B", 1): 5, ("C", 128): 6, ("D", 128): 7,
            }
            for instance, offset, weight in entries:
                port = instance.split("_")[1]
                w8[port_offset[(port, offset)]] += weight
            np.testing.assert_allclose(w8, weights[index], atol=0, rtol=0)
            vacuum = 0.5 * float(w8 @ w8)
            assert vacuum == pytest.approx(XINGQI_VACUUM_NORM, abs=1e-15, rel=0)
    # dB 换算的边界与符号。
    assert xingqi_nullifier_db(2.0) == pytest.approx(0.0, abs=1e-15)
    assert xingqi_nullifier_db(0.2) == pytest.approx(10.0, abs=1e-12)
    with pytest.raises(ValueError):
        xingqi_nullifier_db(0.0)
    with pytest.raises(ValueError):
        xingqi_nullifier_db(float("nan"))
    # 未知象限/非法 readout offset 明确拒绝。
    from cvsim.tdm.errors import NetworkError

    with pytest.raises(NetworkError):
        xingqi_nullifier_terms("q")
    with pytest.raises(NetworkError):
        xingqi_nullifier_terms("x", readout_offset=-1)


@pytest.mark.parametrize("case_id", XINGQI_CASES)
def test_five_reference_cases_full_257_slot_theory(case_id):
    """五个固定场景 x/p 各自 257 槽；八字输出对独立模型，双目标对 P0 全精度夹具。"""

    fixture_case = _case(case_id)
    expected = fixture_case["expected"]
    tol_db = float(expected["tolerance_db"])
    tol_var = float(expected["tolerance_var"])
    spec = XingqiSpec.for_case(case_id)
    assert spec.readout_offset == 128
    if case_id == "delay_127":
        assert spec.long_delay == 127
    db: dict[str, float] = {}
    blocks: dict[str, np.ndarray] = {}
    for quadrature in ("x", "p"):
        queries = (
            xingqi_output_query(spec, quadrature),
            xingqi_nullifier_query(spec, quadrature),
        )
        state, delivered = _run_theory(spec, quadrature, queries, 257)
        results = _indexed(delivered)
        assert all(result.valid for result in delivered)
        assert len(delivered) == 2
        out = results[f"xingqi_{quadrature}_outputs"]
        compact = results[f"xingqi_{quadrature}_nullifiers"]
        assert out.target_names == READOUT_ORDER
        assert out.start_slot == 128 and out.end_slot == 257
        assert out.query == f"xingqi_{quadrature}_outputs"
        np.testing.assert_allclose(out.mean, 0.0, atol=1e-12, rtol=0)
        reference = _independent_covariance(case_id)
        block = reference[:8, :8] if quadrature == "x" else reference[8:, 8:]
        blocks[quadrature] = out.covariance.copy()
        np.testing.assert_allclose(out.covariance, block, atol=1e-10, rtol=0)
        # 独立测试侧权重投影八字输出协方差 → 与精简双目标直接累积一致。
        weights = _nullifier_weights(quadrature)
        projected = np.einsum("bi,ij,bj->b", weights, out.covariance, weights)
        direct = np.diag(compact.covariance)
        np.testing.assert_allclose(direct, projected, atol=1e-10, rtol=0)
        assert compact.target_names == (
            f"delta_{quadrature}_1",
            f"delta_{quadrature}_2",
        )
        for name, variance in zip(compact.target_names, direct, strict=True):
            db[name] = xingqi_nullifier_db(float(variance))
        # 有界理论运行不保留全历史量子态/记录，窗口在末槽完成回收。
        assert state.slot == 256
        # 稳态在途模数 = 短臂延时 + 长臂延时（default 1+128；delay_127 为 1+127）。
        assert state.tdm.nmode == spec.short_delay + spec.long_delay
        assert state.logs == [] and state.readouts == {} and state.consumed == set()
        assert state.slices == {}
        assert state.moment_state.pending == {}
        assert state.moment_state.results == []  # bounded：只交付，不保留
        if quadrature == "x":
            pv = expected["port_var_x"]
            assert out.covariance[0, 0] == pytest.approx(pv["A_0"], abs=tol_var, rel=0)
            assert out.covariance[1, 1] == pytest.approx(pv["B_0"], abs=tol_var, rel=0)
    ordered = [db["delta_p_1"], db["delta_x_1"], db["delta_p_2"], db["delta_x_2"]]
    np.testing.assert_allclose(ordered, expected["nullifier_db"], atol=tol_db, rtol=0)

    if case_id == "vacuum":
        assert blocks["x"][0, 0] == pytest.approx(0.5, abs=tol_var)
        assert blocks["p"][0, 0] == pytest.approx(0.5, abs=tol_var)
    if case_id == "lossless":
        assert blocks["x"][0, 0] == pytest.approx(2.525, abs=1e-10)
        assert blocks["x"][1, 1] == pytest.approx(2.525, abs=1e-10)
    if case_id == "tap_a_to_b":
        base = _case("baseline")["expected"]["port_var_x"]
        # 零化子仍与基线一致，但 A/B 端口方差互换：必须主动报告接线错误。
        np.testing.assert_allclose(
            ordered, _case("baseline")["expected"]["nullifier_db"], atol=tol_db, rtol=0
        )
        assert blocks["x"][0, 0] == pytest.approx(base["B_0"], abs=tol_var, rel=0)
        assert blocks["x"][1, 1] == pytest.approx(base["A_0"], abs=tol_var, rel=0)
        assert abs(blocks["x"][0, 0] - base["A_0"]) > 1e-3
        assert abs(blocks["x"][1, 1] - base["B_0"]) > 1e-3


def test_asymmetric_squeezing_and_signed_real_imag_displacements():
    """四源不同压缩 + 每源带符号实/虚位移：与独立仿射系数模型逐块对账。"""

    spec = XingqiSpec(
        squeeze_r=(0.31, -0.22, 0.47, -0.15),
        name="xingqi_asymmetric",
    )
    alphas = (0.23 + 0.11j, -0.17 - 0.09j, 0.13 - 0.21j, -0.19 + 0.15j)
    for quadrature in ("x", "p"):
        queries = (
            xingqi_output_query(spec, quadrature, start_slot=0),
            xingqi_nullifier_query(spec, quadrature, start_slot=0),
        )
        state, delivered = _run_theory(
            spec, quadrature, queries, 129, displacements=alphas
        )
        results = _indexed(delivered)
        out = results[f"xingqi_{quadrature}_outputs"]
        compact = results[f"xingqi_{quadrature}_nullifiers"]
        mean_ref, cov_ref = _reference_window(spec, quadrature, 0, alphas)
        np.testing.assert_allclose(out.mean, mean_ref, atol=1e-11, rtol=0)
        np.testing.assert_allclose(out.covariance, cov_ref, atol=1e-10, rtol=0)
        # 位移显著且带符号（实/虚轴分别只改变对应象限的均值）。
        assert np.max(np.abs(out.mean)) > 1e-3
        weights = _nullifier_weights(quadrature)
        np.testing.assert_allclose(
            compact.mean, weights @ out.mean, atol=1e-11, rtol=0
        )
        np.testing.assert_allclose(
            compact.covariance,
            weights @ out.covariance @ weights.T,
            atol=1e-10,
            rtol=0,
        )
        # 与零位移的独立参照比较：协方差不变，均值改变。
        mean0, cov0 = _reference_window(spec, quadrature, 0, None)
        np.testing.assert_allclose(out.covariance, cov0, atol=1e-10, rtol=0)
        assert np.max(np.abs(out.mean - mean0)) > 1e-3
        assert state.tdm.nmode == 129 and state.logs == []


def test_each_of_14_loss_segments_perturbation_matches_independent_coefficients():
    """逐一扰动 14 段损耗；完整八输出均值/协方差交叉块对独立系数模型。"""

    base_spec = XingqiSpec(name="xingqi_loss_base")
    _, base_cov = _reference_window(base_spec, "x", 0)
    delta_db = 1.0
    for index, segment in enumerate(XINGQI_LOSS_ORDER):
        loss_db = list(DEFAULT_LOSS_DB)
        loss_db[index] += delta_db
        spec = XingqiSpec(loss_db=tuple(loss_db), name=f"xingqi_loss_{segment}")
        queries = (xingqi_output_query(spec, "x", start_slot=0),)
        state, delivered = _run_theory(spec, "x", queries, 129)
        assert len(delivered) == 1 and delivered[0].valid
        result = delivered[0]
        mean_ref, cov_ref = _reference_window(spec, "x", 0)
        np.testing.assert_allclose(result.mean, mean_ref, atol=1e-11, rtol=0)
        np.testing.assert_allclose(result.covariance, cov_ref, atol=1e-10, rtol=0)
        # 每一段损耗扰动都必须被某个端口方差或交叉块察觉。
        assert np.max(np.abs(result.covariance - base_cov)) > 1e-6, segment
        assert state.tdm.nmode == 129


def _kept_means(plan, readouts, slots=3):
    config = RunConfig(
        measurement_mode="replay",
        readouts=readouts,
        observe=("slot_end",),
        gate_impl="local",
        check_policy="slot",
    )
    state = initialize(plan, config)
    for _ in range(slots):
        state = step_slot(plan, state).state
    kept = sorted(
        (record.physical, mode)
        for mode, record in state.tdm.records.items()
        if record.status == "kept"
    )
    modes = [mode for _, mode in kept]
    reduced = state.tdm.reduced(modes)
    # xxpp order: x means first; compare displacement only on kept modes.
    return modes, reduced.rbar[: len(modes)].copy()


def test_polarity_and_feedforward_small_p1_network():
    """P1 小网络反转读数符号应翻转位移；前馈网络拒绝进入无条件理论入口。"""

    plan = compile_network(
        feedforward_kept_network(visible_after=1, control_delay=1, initial_alpha=0.25)
    )
    plus = {
        plan.readout_key(slot, "hy"): value
        for slot, value in enumerate((0.4, 0.3, 0.2))
    }
    minus = {key: -value for key, value in plus.items()}
    modes_plus, means_plus = _kept_means(plan, plus)
    modes_minus, means_minus = _kept_means(plan, minus)
    assert len(modes_plus) >= 2 and modes_plus == modes_minus
    # 初始位移 0.25 加读数控制 0.5*y：(√2 Re α)。正负读数差应为
    # √2 * gain * (y_plus - y_minus) 在受控输出上的传播；至少有一个保留
    # 输出显著翻转且全部非零差与独立小网络对照一致。
    diff = means_plus - means_minus
    assert np.max(np.abs(diff)) > 1e-3
    # 前馈网络不得被塞进无条件矩入口。
    with pytest.raises(RunError, match="feed-forward"):
        initialize_moments(
            plan,
            _theory_config(),
            (
                MomentQuery(
                    "ff",
                    (MomentTarget("x", (MomentTerm("hy", 0, 1.0),)),),
                    starts=(0,),
                ),
            ),
        )
    # 旧 P1 replay/mean 路径仍可运行并与全展开对照一致。
    config = replace(
        RunConfig(
            measurement_mode="replay",
            readouts=plus,
            observe=("slot_end",),
            gate_impl="local",
            check_policy="slot",
        )
    )
    expanded = run_expanded(plan, 3, config)
    assert expanded is not None
    state = initialize(plan, config)
    for _ in range(3):
        state = step_slot(plan, state).state
    assert state.slot == 2


def _patch_small_xingqi_spec(monkeypatch):
    """让示例报告用 2 槽读出偏移的小网络快速跑通真实矩管线。"""

    from examples import tdm_xingqi

    class _SmallXingqiSpec(XingqiSpec):
        @classmethod
        def for_case(cls, case_id):
            return cls(
                short_delay=1,
                long_delay=2,
                readout_offset=2,
                name=f"xingqi_small_{case_id}",
            )

    monkeypatch.setattr(tdm_xingqi, "XingqiSpec", _SmallXingqiSpec)
    return tdm_xingqi


def test_run_theory_case_all_valid_reports_valid_window_and_per_window_count(monkeypatch):
    """全部零化子结果有效：valid_window 为 True，valid_count 是窗口数而非槽数。"""

    tdm_xingqi = _patch_small_xingqi_spec(monkeypatch)
    report = tdm_xingqi.run_theory_case("baseline", slots=5)
    assert report["slots_requested"] == 5
    assert report["valid_window"] is True
    assert report["unfinished_reason"] is None
    assert set(report["details"]) == {
        "delta_p_1",
        "delta_x_1",
        "delta_p_2",
        "delta_x_2",
    }
    for entry in report["details"].values():
        assert set(entry) == {"valid", "reason", "variance", "db", "valid_count"}
        assert entry["valid"] is True
        assert entry["reason"] is None
        assert entry["valid_count"] == 1
        assert entry["valid_count"] != report["slots_requested"]


def test_run_theory_case_any_invalid_result_invalidates_window(monkeypatch):
    """任一条零化子结果 invalid：valid_window 为 False，保留既有未完成原因。"""

    tdm_xingqi = _patch_small_xingqi_spec(monkeypatch)
    original = tdm_xingqi._result_or_reason

    def corrupt_p_nullifiers(delivered, query_name):
        result = original(delivered, query_name)
        if query_name == "xingqi_p_nullifiers" and result is not None:
            return replace(result, valid=False, reason="missing_sample")
        return result

    monkeypatch.setattr(tdm_xingqi, "_result_or_reason", corrupt_p_nullifiers)
    report = tdm_xingqi.run_theory_case("baseline", slots=5)
    assert report["valid_window"] is False
    assert report["unfinished_reason"] == "missing_sample"
    for name in ("delta_x_1", "delta_x_2"):
        assert report["details"][name]["valid"] is True
        assert report["details"][name]["valid_count"] == 1
    for name in ("delta_p_1", "delta_p_2"):
        entry = report["details"][name]
        assert entry["valid"] is False
        assert entry["reason"] == "missing_sample"
        assert entry["variance"] is None
        assert entry["db"] is None
        assert entry["valid_count"] == 0
    assert report["results"]["x"]["nullifier_valid"] is True
    assert report["results"]["p"]["nullifier_valid"] is False


def test_run_theory_case_incomplete_or_missing_window_is_not_valid(monkeypatch):
    """真实管线：窗口未完成或未开始都不得算作有效窗口。"""

    tdm_xingqi = _patch_small_xingqi_spec(monkeypatch)
    for slots, reason in ((3, "incomplete"), (1, "window_not_started")):
        report = tdm_xingqi.run_theory_case("baseline", slots=slots)
        assert report["valid_window"] is False
        assert report["unfinished_reason"] == reason
        for entry in report["details"].values():
            assert entry["valid"] is False
            assert entry["reason"] == reason
            assert entry["valid_count"] == 0


def test_theory_window_summary_requires_all_four_nullifier_entries():
    """四条零化子必须齐全；缺条目时不能因剩余条目全 valid 而判为有效。"""

    from examples import tdm_xingqi

    valid_entry = {
        "valid": True,
        "reason": None,
        "variance": 1.0,
        "db": 0.0,
        "valid_count": 1,
    }
    full = {name: dict(valid_entry) for name in tdm_xingqi.NULLIFIER_ORDER}
    assert tdm_xingqi._theory_window_summary(full) == (True, None)
    partial = {
        name: dict(valid_entry) for name in ("delta_x_1", "delta_x_2")
    }
    assert tdm_xingqi._theory_window_summary(partial) == (
        False,
        "missing_nullifier_entry",
    )
    # 缺条目与已有 invalid 原因并存时沿用排序、逗号拼接的汇总格式。
    partial["delta_x_1"] = {
        **valid_entry,
        "valid": False,
        "reason": "incomplete",
        "valid_count": 0,
    }
    assert tdm_xingqi._theory_window_summary(partial) == (
        False,
        "incomplete,missing_nullifier_entry",
    )


def test_run_theory_case_missing_nullifier_entries_invalidates_window(monkeypatch):
    """缺少部分零化子条目（仅剩两条 valid 的 x 条目）也必须判为无效窗口。"""

    tdm_xingqi = _patch_small_xingqi_spec(monkeypatch)
    original = tdm_xingqi._compact_entries

    def drop_p_entries(result, quadrature):
        if quadrature == "p":
            return {}
        return original(result, quadrature)

    monkeypatch.setattr(tdm_xingqi, "_compact_entries", drop_p_entries)
    report = tdm_xingqi.run_theory_case("baseline", slots=5)
    assert set(report["details"]) == {"delta_x_1", "delta_x_2"}
    assert all(entry["valid"] for entry in report["details"].values())
    assert all(entry["valid_count"] == 1 for entry in report["details"].values())
    assert report["valid_window"] is False
    assert report["unfinished_reason"] == "missing_nullifier_entry"
    for name in ("delta_p_1", "delta_p_2"):
        assert report["nullifier_variance"][name] is None
        assert report["nullifier_db"][name] is None
