"""P0 V06a — 星启版 20 模局部参照（独立公式 + 待测线路）。

本文件只覆盖第 0 槽的局部窗口（架构 §13.2–13.6）。两条路线必须彼此独立：

* ``_independent_covariance`` —— 纯 NumPy 的解析逐分量系数传播：分束器把两根
  线按 ``(a−b)/√2, (a+b)/√2`` 重组，每段损耗把系数乘 ``√T`` 并新开一个独立真空
  坐标，最后 ``L diag(v) Lᵀ``。**不调用** cvsim 的门、通道、辛矩阵或线路构造函数。
* ``_circuit_covariance`` —— 用 ``GaussianCircuit`` 的 ``squeeze/loss/beamsplitter``
  真正搭出 20 模线路再取协方差。

对照值放在 ``tests/fixtures/p0/xingqi_reference.json``（仓库内合成输入，不读外部
工作目录）。权重另按 §13.4 的 R/Z/S/L 直接构成一次，与夹具里的显式项表逐项比对，
避免两条路线共用一个错误的索引或权重构造器。
"""

from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.gaussian import GaussianCircuit

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "p0" / "xingqi_reference.json"
REFERENCE_FORMAT = "cvsim_p0_xingqi_reference_v1"

#: 固定读出口顺序（架构 §13.5）—— 四条零化子按此顺序逐条比较，禁止排序后比较。
READOUT_ORDER = ("A_0", "B_0", "C_0", "D_0", "A_1", "B_1", "C_128", "D_128")
CASE_IDS = ("vacuum", "lossless", "baseline", "delay_127", "tap_a_to_b")

REQUIRED_CASE_FIELDS = frozenset(
    {
        "id",
        "description",
        "squeeze_db",
        "include_losses",
        "efficiency",
        "long_arm_delay",
        "readout_offset",
        "tap_a_to_b",
        "source_slots",
        "expected",
    }
)
#: 允许的扩展字段。任何其他键（例如 ``phase_noise``）都在执行前拒绝，防止把
#: 未建模的通道悄悄注进参照而不改变期望值（T5 隔离的一部分）。
ALLOWED_CASE_EXTENSIONS = frozenset({"note"})
REQUIRED_EXPECTED_FIELDS = frozenset(
    {"nullifier_db", "port_var_x", "tolerance_db", "tolerance_var"}
)


# ---------------------------------------------------------------------------
# 夹具加载与校验
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _reference() -> dict[str, Any]:
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert doc["format"] == REFERENCE_FORMAT, doc.get("format")
    return doc


def _validate_reference_case(case: dict[str, Any]) -> None:
    """校验一个场景的必需字段与允许扩展；失败时消息必须带字段名。

    "不能退回基线" 的可执行含义：缺字段或出现未知字段时抛 ``ValueError``，
    调用方拿不到任何协方差或期望值，因此不存在"静默用基线补上"的路径。
    """
    unknown = sorted(set(case) - REQUIRED_CASE_FIELDS - ALLOWED_CASE_EXTENSIONS)
    if unknown:
        raise ValueError(
            f"case {case.get('id')!r}: unsupported field {unknown[0]!r} "
            f"(allowed extensions: {sorted(ALLOWED_CASE_EXTENSIONS)})"
        )
    missing = sorted(REQUIRED_CASE_FIELDS - set(case))
    if missing:
        raise ValueError(f"case {case.get('id')!r}: missing field {missing[0]!r}")
    expected = case["expected"]
    if not isinstance(expected, dict):
        raise ValueError(f"case {case['id']!r}: field 'expected' must be an object")
    missing_exp = sorted(REQUIRED_EXPECTED_FIELDS - set(expected))
    if missing_exp:
        raise ValueError(
            f"case {case['id']!r}: expected is missing field {missing_exp[0]!r}"
        )
    unknown_exp = sorted(set(expected) - REQUIRED_EXPECTED_FIELDS)
    if unknown_exp:
        raise ValueError(
            f"case {case['id']!r}: expected has unsupported field {unknown_exp[0]!r}"
        )
    if not isinstance(case["readout_offset"], int) or isinstance(case["readout_offset"], bool):
        raise ValueError(f"case {case['id']!r}: field 'readout_offset' must be an int")
    if not isinstance(case["long_arm_delay"], int) or isinstance(case["long_arm_delay"], bool):
        raise ValueError(f"case {case['id']!r}: field 'long_arm_delay' must be an int")
    if len(case["source_slots"]) != 5:
        raise ValueError(f"case {case['id']!r}: field 'source_slots' must list 5 slots")
    if case["readout_offset"] not in case["source_slots"]:
        # 读出槽必须出现在源槽集合里，否则"固定读出槽"无从谈起。
        raise ValueError(
            f"case {case['id']!r}: field 'readout_offset' must be one of source_slots"
        )


def _case(case_id: str) -> dict[str, Any]:
    cases = {c["id"]: c for c in _reference()["cases"]}
    if case_id not in cases:
        raise ValueError(
            f"unknown scenario {case_id!r}; the reference defines {sorted(cases)}"
        )
    case = cases[case_id]
    _validate_reference_case(case)
    return case


def _db_to_t(db: float, on: bool) -> float:
    """功率损耗 dB → 透过率；``on=False`` 时全部短路为 1（无损场景）。"""
    return 10.0 ** (-db / 10.0) if on else 1.0


# ---------------------------------------------------------------------------
# 独立模型（纯 NumPy，不含 cvsim 物理调用）
# ---------------------------------------------------------------------------


class _Net:
    """一个正交分量上的系数传播：每根线是独立坐标的线性组合。"""

    def __init__(self) -> None:
        self.var: list[float] = []

    def _coord(self, var: float) -> int:
        self.var.append(var)
        return len(self.var) - 1

    def source(self, var: float) -> dict[int, float]:
        return {self._coord(var): 1.0}

    def loss(self, wire: dict[int, float], t: float) -> dict[int, float]:
        if t >= 1.0:
            return dict(wire)
        st = math.sqrt(t)
        out = {k: v * st for k, v in wire.items()}
        out[self._coord(0.5)] = math.sqrt(1.0 - t)
        return out

    @staticmethod
    def beamsplitter(
        a: dict[int, float], b: dict[int, float]
    ) -> tuple[dict[int, float], dict[int, float]]:
        up: dict[int, float] = {}
        lo: dict[int, float] = {}
        for k in set(a) | set(b):
            va, vb = a.get(k, 0.0), b.get(k, 0.0)
            if va - vb:
                up[k] = (va - vb) / math.sqrt(2.0)
            if va + vb:
                lo[k] = (va + vb) / math.sqrt(2.0)
        return up, lo

    def dense(self, wires: list[dict[int, float]]) -> np.ndarray:
        out = np.zeros((len(wires), len(self.var)))
        for i, wire in enumerate(wires):
            for k, v in wire.items():
                out[i, k] = v
        return out


def _propagate(case: dict[str, Any], src_vars: list[float]) -> np.ndarray:
    """8 个读出端口在单一正交分量上的 8×8 协方差。"""
    topology = _reference()["topology"]
    seg = topology["loss_segments_db"]
    on = bool(case["include_losses"])
    delay = int(case["long_arm_delay"])
    readout = int(case["readout_offset"])
    swap = bool(case["tap_a_to_b"])

    net = _Net()
    # 源槽 = {k−d, k−1, k, k+1, k+128}（k = 0 的局部原点）；读出槽固定 k+128。
    slots = sorted({-delay, -1, 0, 1, readout})
    assert slots == list(case["source_slots"]), (slots, case["source_slots"])
    slot_pos = {s: i for i, s in enumerate(slots)}
    wires: dict[int, list[dict[int, float]]] = {}
    for s in slots:
        src = [net.source(v) for v in src_vars]
        src = [net.loss(w, _db_to_t(seg["source_to_bs"], on)) for w in src]
        # BS1: 上出=r, 下出=u；BS2: 上出=v, 下出=z
        r, u = net.beamsplitter(src[0], src[1])
        v, z = net.beamsplitter(src[2], src[3])
        u = net.loss(u, _db_to_t(seg["bs_to_bs_inner"], on))
        v = net.loss(v, _db_to_t(seg["bs_to_bs_inner"], on))
        # BS3: 上出=短臂 s, 下出=长臂 l
        short, long_ = net.beamsplitter(u, v)
        long_ = net.loss(long_, _db_to_t(seg["long_arm"], on))
        short = net.loss(short, _db_to_t(seg["short_arm"], on))
        r = net.loss(r, _db_to_t(seg["bs_to_bs_tapped"], on))
        z = net.loss(z, _db_to_t(seg["bs_to_bs_tapped"], on))
        wires[slot_pos[s]] = [r, short, long_, z]

    # BS4/BS5：上出取差、下出取和。只移动末级 A 的取光（D 保持自己的取光）。
    plain = seg["output_plain"]
    tapped = seg["output_tapped"]
    a_out = plain if swap else tapped
    b_out = tapped if swap else plain
    w = wires
    a0, b0 = net.beamsplitter(w[slot_pos[0]][0], w[slot_pos[-1]][1])
    a1, b1 = net.beamsplitter(w[slot_pos[1]][0], w[slot_pos[0]][1])
    c0, d0 = net.beamsplitter(w[slot_pos[-delay]][2], w[slot_pos[0]][3])
    c128, d128 = net.beamsplitter(
        w[slot_pos[readout - delay]][2], w[slot_pos[readout]][3]
    )
    outs = [a0, b0, c0, d0, a1, b1, c128, d128]
    out_db = [a_out, b_out, plain, tapped, a_out, b_out, plain, tapped]
    eff = float(case["efficiency"])
    outs = [net.loss(wire, _db_to_t(db, on) * eff) for wire, db in zip(outs, out_db, strict=True)]
    L = net.dense(outs)
    return L @ np.diag(net.var) @ L.T


def _independent_covariance(case_id: str) -> np.ndarray:
    """独立公式给出的 16×16 读出协方差（先全部 x，后全部 p）。"""
    case = _case(case_id)
    conv = _reference()["conventions"]
    r0 = 10.0 * math.log(10.0) / 20.0 if float(case["squeeze_db"]) else 0.0
    rs = [-r0, r0, -r0, r0]
    vx = [0.5 * math.exp(-2 * r) for r in rs]
    vp = [0.5 * math.exp(2 * r) for r in rs]
    if float(case["squeeze_db"]) == 0.0:
        assert conv["vacuum_variance"] == 0.5
    V = np.zeros((16, 16))
    V[:8, :8] = _propagate(case, vx)
    V[8:, 8:] = _propagate(case, vp)
    return V


# ---------------------------------------------------------------------------
# 待测线路（cvsim 的 GaussianCircuit）
# ---------------------------------------------------------------------------


def _circuit_covariance(case_id: str) -> np.ndarray:
    """``GaussianCircuit`` 搭出的同一张 20 模网络：读出端口协方差。"""
    case = _case(case_id)
    topology = _reference()["topology"]
    seg = topology["loss_segments_db"]
    conv = _reference()["conventions"]
    theta = float(conv["beamsplitter_theta"])
    on = bool(case["include_losses"])
    delay = int(case["long_arm_delay"])
    readout = int(case["readout_offset"])
    swap = bool(case["tap_a_to_b"])
    r0 = 10.0 * math.log(10.0) / 20.0 if float(case["squeeze_db"]) else 0.0
    rs = (-r0, r0, -r0, r0)

    slots = sorted({-delay, -1, 0, 1, readout})
    pos = {s: i for i, s in enumerate(slots)}
    nmode = 4 * len(slots)
    mode = lambda s, i: pos[s] * 4 + i  # noqa: E731

    circuit = GaussianCircuit(nmode)
    for s in slots:
        for i, r in enumerate(rs):
            circuit.squeeze(mode(s, i), r=r, phi=0.0)
        for i in range(4):
            circuit.loss(mode(s, i), T=_db_to_t(seg["source_to_bs"], on))
        circuit.beamsplitter(mode(s, 0), mode(s, 1), theta=theta, phi=0.0)
        circuit.beamsplitter(mode(s, 2), mode(s, 3), theta=theta, phi=0.0)
        circuit.loss(mode(s, 1), T=_db_to_t(seg["bs_to_bs_inner"], on))
        circuit.loss(mode(s, 2), T=_db_to_t(seg["bs_to_bs_inner"], on))
        circuit.beamsplitter(mode(s, 1), mode(s, 2), theta=theta, phi=0.0)
        circuit.loss(mode(s, 2), T=_db_to_t(seg["long_arm"], on))
        circuit.loss(mode(s, 1), T=_db_to_t(seg["short_arm"], on))
        circuit.loss(mode(s, 0), T=_db_to_t(seg["bs_to_bs_tapped"], on))
        circuit.loss(mode(s, 3), T=_db_to_t(seg["bs_to_bs_tapped"], on))

    circuit.beamsplitter(mode(0, 0), mode(-1, 1), theta=theta, phi=0.0)
    circuit.beamsplitter(mode(1, 0), mode(0, 1), theta=theta, phi=0.0)
    circuit.beamsplitter(mode(-delay, 2), mode(0, 3), theta=theta, phi=0.0)
    circuit.beamsplitter(mode(readout - delay, 2), mode(readout, 3), theta=theta, phi=0.0)

    plain = seg["output_plain"]
    tapped = seg["output_tapped"]
    a_out = plain if swap else tapped
    b_out = tapped if swap else plain
    ports = [
        mode(0, 0),
        mode(-1, 1),
        mode(-delay, 2),
        mode(0, 3),
        mode(1, 0),
        mode(0, 1),
        mode(readout - delay, 2),
        mode(readout, 3),
    ]
    out_db = [a_out, b_out, plain, tapped, a_out, b_out, plain, tapped]
    eff = float(case["efficiency"])
    for m, db in zip(ports, out_db, strict=True):
        circuit.loss(m, T=_db_to_t(db, on) * eff)

    state = circuit.run()
    assert not isinstance(state, tuple)
    idx = list(ports) + [nmode + m for m in ports]
    return np.asarray(state.V[np.ix_(idx, idx)])


# ---------------------------------------------------------------------------
# 权重与读数
# ---------------------------------------------------------------------------


def _weights_from_parts() -> dict[str, np.ndarray]:
    """§13.4 的 R/Z/S/L 直接构成（第二套构造）。"""
    inv_sqrt2 = 1.0 / math.sqrt(2.0)

    def vec(block: str, terms: list[tuple[str, float]]) -> np.ndarray:
        w = np.zeros(16)
        for name, coeff in terms:
            w[READOUT_ORDER.index(name) + (0 if block == "x" else 8)] = coeff
        return w

    r_terms = [("A_0", 1.0), ("B_0", 1.0)]
    z_terms = [("C_0", 1.0), ("D_0", -1.0)]
    s_terms = [("A_1", -inv_sqrt2), ("B_1", inv_sqrt2)]
    l_terms = [("C_128", inv_sqrt2), ("D_128", inv_sqrt2)]
    flip = lambda ts: [(n, -c) for n, c in ts]  # noqa: E731
    return {
        "delta_p_1": vec("p", r_terms + s_terms + l_terms),
        "delta_x_1": vec("x", r_terms + flip(s_terms) + flip(l_terms)),
        "delta_p_2": vec("p", z_terms + s_terms + flip(l_terms)),
        "delta_x_2": vec("x", z_terms + flip(s_terms) + l_terms),
    }


def _weights_from_fixture() -> dict[str, np.ndarray]:
    """夹具里的显式项表（第一套构造）。"""
    out: dict[str, np.ndarray] = {}
    for name, spec in _reference()["nullifiers"].items():
        w = np.zeros(16)
        block = str(spec["block"])
        for readout, coeff in spec["terms"]:
            w[READOUT_ORDER.index(str(readout)) + (0 if block == "x" else 8)] = float(coeff)
        out[name] = w
    return out


def _readouts(V: np.ndarray) -> list[float]:
    """四条零化子 dB，顺序固定 δ(p,1)、δ(x,1)、δ(p,2)、δ(x,2)。"""
    weights = _weights_from_parts()
    vacuum_norm = float(_reference()["readouts"]["vacuum_norm"])
    values = []
    for name in ("delta_p_1", "delta_x_1", "delta_p_2", "delta_x_2"):
        w = weights[name]
        values.append(-10.0 * math.log10(float(w @ V @ w) / vacuum_norm))
    return values


# ---------------------------------------------------------------------------
# 输入约定、权重与夹具完整性
# ---------------------------------------------------------------------------


def test_reference_cases_are_complete():
    """五个固定场景、推导来源、约定、端口次序、损耗表、权重与期望值齐备。"""
    doc = _reference()
    assert doc["format"] == REFERENCE_FORMAT
    assert doc["derivation"]["independent_of_external_dirs"] is True
    conv = doc["conventions"]
    for key in (
        "hbar",
        "quadrature_order",
        "vacuum_variance",
        "beamsplitter",
        "beamsplitter_theta",
        "squeeze_r_per_source",
        "squeeze_axis",
        "loss_semantics",
    ):
        assert key in conv, key
    assert conv["quadrature_order"] == "xxpp"
    assert conv["vacuum_variance"] == 0.5
    # 上出取差、下出取和 ⇔ θ = −π/4，φ = 0（架构 §13.2 明确不要套用默认正角）
    assert conv["beamsplitter_theta"] == pytest.approx(-math.pi / 4, abs=1e-16)
    assert conv["beamsplitter_phi"] == 0.0
    # 压缩约定：10 dB 深度对应 r0 = 10 ln(10)/20，四路符号固定 (-,+,-,+)
    assert conv["squeeze_power_db"] == pytest.approx(10.0, abs=1e-15, rel=0)
    r0 = conv["squeeze_power_db"] * math.log(10.0) / 20.0
    assert conv["squeeze_r_per_source"] == pytest.approx(
        [-r0, r0, -r0, r0], abs=1e-15, rel=0
    )

    topo = doc["topology"]
    assert tuple(topo["readout_order"]) == READOUT_ORDER
    assert topo["short_arm_delay"] == 1
    assert topo["readout_offset"] == 128
    # 读出端口/槽/次序三者必须与固定 READOUT_ORDER 对应一致
    short = topo["short_arm_delay"]
    offset = topo["readout_offset"]
    assert topo["readout_ports"] == ["A", "B", "C", "D"] * 2
    assert topo["readout_slots"] == [0, 0, 0, 0, short, short, offset, offset]
    assert [
        f"{port}_{slot}"
        for port, slot in zip(topo["readout_ports"], topo["readout_slots"], strict=True)
    ] == list(READOUT_ORDER)
    # 源槽规则：{k−d, k−1, k, k+1, k+readout_offset}，d = long_arm_delay
    d = topo["long_arm_delay"]
    assert topo["source_slot_pattern"] == ["-d", "-1", "0", "1", str(offset)]
    pattern_slots = sorted(
        -d if token == "-d" else int(token) for token in topo["source_slot_pattern"]
    )
    assert pattern_slots == sorted({-d, -1, 0, 1, offset})
    assert topo["loss_segment_counts"] == {
        "source_to_bs": 4,
        "bs_to_bs_inner": 2,
        "bs_to_bs_tapped": 2,
        "short_arm": 1,
        "long_arm": 1,
        "output_tapped": 2,
        "output_plain": 2,
    }
    assert sum(topo["loss_segment_counts"].values()) == 14
    assert topo["total_loss_segments_per_slot"] == 14
    # 架构 §13.3 的逐段损耗公式（a = 0.04365 dB 是每处 1% 取光的舍入值）
    a = 0.04365
    expected_losses = {
        "source_to_bs": 0.20,
        "bs_to_bs_inner": 0.04 + 0.03,
        "bs_to_bs_tapped": 0.04 + 0.03 + a,
        "short_arm": 0.04 + 0.03 + a + 0.20 + 0.0040838095 + 0.20,
        "long_arm": 0.04 + 0.03 + 0.20 + 0.522727616 + 0.20,
        "output_tapped": 0.04 + 0.03 + 0.20 + a,
        "output_plain": 0.04 + 0.03 + 0.20,
    }
    assert set(topo["loss_segments_db"]) == set(expected_losses)
    for key, expected_db in expected_losses.items():
        assert topo["loss_segments_db"][key] == pytest.approx(
            expected_db, abs=1e-15, rel=0
        ), key
    assert topo["tap_db"] == pytest.approx(0.04365, abs=1e-16)
    assert topo["tapped_ports"] == ["r", "z", "short_arm", "A", "D"]
    assert topo["efficiency"] == pytest.approx(0.95, abs=1e-16)

    ids = [c["id"] for c in doc["cases"]]
    assert len(ids) == len(set(ids)) == 5
    assert set(ids) == set(CASE_IDS)
    assert set(topo["source_slots_by_case"]) == set(CASE_IDS)
    for case in doc["cases"]:
        _validate_reference_case(case)
        # 真空场景关掉压缩，其余场景使用约定里的 10 dB
        if case["id"] == "vacuum":
            assert case["squeeze_db"] == 0.0
        else:
            assert case["squeeze_db"] == pytest.approx(
                conv["squeeze_power_db"], abs=1e-15, rel=0
            )
        # 源槽集合必须由本场景的 long_arm_delay / readout_offset 推出
        computed_slots = sorted(
            {-case["long_arm_delay"], -1, 0, 1, case["readout_offset"]}
        )
        assert case["source_slots"] == computed_slots, case["id"]
        assert topo["source_slots_by_case"][case["id"]] == case["source_slots"]
        expected = case["expected"]
        assert len(expected["nullifier_db"]) == 4
        assert set(expected["port_var_x"]) == {"A_0", "B_0"}
    # 源槽集合随长臂延时变化，读出槽始终是 128
    assert _case("baseline")["source_slots"] == [-128, -1, 0, 1, 128]
    assert _case("delay_127")["source_slots"] == [-127, -1, 0, 1, 128]
    assert _case("delay_127")["readout_offset"] == 128


def test_reference_rejects_unknown_scenario_and_extra_channel():
    """未知场景、缺字段、多余通道都在执行前拒绝，且消息带出字段名。"""
    with pytest.raises(ValueError, match="unknown scenario"):
        _case("baseline_with_phase_noise")

    baseline = dict(_case("baseline"))
    # T5 隔离：把未建模的通道注入参照必须被拒，而不是静默沿用基线期望值
    injected = dict(baseline, phase_noise={"sigma": 0.1})
    with pytest.raises(ValueError, match="phase_noise"):
        _validate_reference_case(injected)
    missing = {k: v for k, v in baseline.items() if k != "efficiency"}
    with pytest.raises(ValueError, match="efficiency"):
        _validate_reference_case(missing)
    bad_expected = dict(baseline)
    bad_expected["expected"] = {
        k: v for k, v in baseline["expected"].items() if k != "tolerance_db"
    }
    with pytest.raises(ValueError, match="tolerance_db"):
        _validate_reference_case(bad_expected)
    extra_expected = dict(baseline)
    extra_expected["expected"] = dict(baseline["expected"], phase_noise=0.1)
    with pytest.raises(ValueError, match="phase_noise"):
        _validate_reference_case(extra_expected)


def test_nullifier_weights_two_constructions_agree():
    """夹具显式项表与 §13.4 的 R/Z/S/L 构成必须逐位一致（第二套构造）。"""
    from_fixture = _weights_from_fixture()
    from_parts = _weights_from_parts()
    assert set(from_fixture) == set(from_parts)
    for name in from_parts:
        np.testing.assert_allclose(from_fixture[name], from_parts[name], atol=1e-15, rtol=0)
        assert int(np.count_nonzero(from_parts[name])) == 6, name  # 每条六个非零系数
    # 真空基准 wᵀ(I/2)w = 2：四条都是同一常数，否则 dB 不可比
    vacuum_norm = float(_reference()["readouts"]["vacuum_norm"])
    for name, w in from_parts.items():
        assert 0.5 * float(w @ w) == pytest.approx(vacuum_norm, abs=1e-15), name
    # 四条零化子互不相同（不是同一个向量换个名字）
    assert len({w.tobytes() for w in from_parts.values()}) == 4


# ---------------------------------------------------------------------------
# 协方差：独立公式 ⇔ 待测线路
# ---------------------------------------------------------------------------


def test_independent_model_uses_no_cvsim_physics():
    """独立公式段及其夹具/权重/读数 helper 不得引用 cvsim 的线路构造函数或
    物理模块 —— 否则两条路线就是同一份实现。

    AST 级检查（不导入 cvsim），沿用 ``tests/test_architecture.py`` 的做法。
    只禁 ``GaussianCircuit`` / ``cvsim.*``：``_Net`` 自己的 ``loss`` /
    ``beamsplitter`` 是纯系数运算，名字相同不构成复用。
    """
    import ast

    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    independent = {
        "_Net",
        "_propagate",
        "_independent_covariance",
        "_reference",
        "_case",
        "_db_to_t",
        "_weights_from_parts",
        "_weights_from_fixture",
        "_readouts",
    }
    banned_names = {"GaussianCircuit", "cvsim", "S_beamsplitter", "apply_gaussian_channel"}
    banned_modules = {"cvsim"}

    found: set[str] = set()
    seen: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name not in independent:
                continue
            seen.add(node.name)
        else:
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id in banned_names:
                found.add(sub.id)
            elif isinstance(sub, ast.Attribute) and sub.attr in banned_names:
                found.add("." + sub.attr)
            elif (
                isinstance(sub, ast.ImportFrom)
                and sub.module
                and sub.module.split(".")[0] in banned_modules
            ):
                found.add(f"from {sub.module}")
            elif isinstance(sub, ast.Import):
                for alias in sub.names:
                    if alias.name.split(".")[0] in banned_modules:
                        found.add(f"import {alias.name}")
    assert seen == independent, (
        f"independent helper definitions missing: {sorted(independent - seen)}"
    )
    assert not found, f"independent model references cvsim physics: {sorted(found)}"


@pytest.mark.parametrize("case_id", CASE_IDS)
def test_xingqi_covariance_matches_independent_model(case_id):
    """待测线路的读出协方差必须与独立公式一致（全精度，独立参照）。"""
    V_ref = _independent_covariance(case_id)
    V_got = _circuit_covariance(case_id)
    np.testing.assert_allclose(V_got, V_ref, atol=1e-12, rtol=0)
    # 与 p 块严格分开（φ=0 的分束器不混合 x/p），这是独立模型的适用前提
    assert np.max(np.abs(V_ref[:8, 8:])) == 0.0
    assert np.max(np.abs(V_got[:8, 8:])) == 0.0

    expected = _case(case_id)["expected"]
    tol_var = float(expected["tolerance_var"])
    assert V_got[0, 0] == pytest.approx(expected["port_var_x"]["A_0"], abs=tol_var, rel=0)
    assert V_got[1, 1] == pytest.approx(expected["port_var_x"]["B_0"], abs=tol_var, rel=0)


def test_xingqi_vacuum_and_lossless_limits():
    """真空极限 0 dB、无损极限 10 dB —— 两条解析端点，与损耗表独立。"""
    assert _readouts(_independent_covariance("vacuum")) == pytest.approx(
        [0.0, 0.0, 0.0, 0.0], abs=1e-12, rel=0
    )
    assert _readouts(_circuit_covariance("vacuum")) == pytest.approx(
        [0.0, 0.0, 0.0, 0.0], abs=1e-12, rel=0
    )
    assert _readouts(_circuit_covariance("lossless")) == pytest.approx(
        [10.0, 10.0, 10.0, 10.0], abs=1e-10, rel=0
    )
    # 无损时 A、B 端口同为 √2·r 的方差：2.525 = 5/2 + ... 由 10 dB 压缩直接给出
    V = _circuit_covariance("lossless")
    assert V[0, 0] == pytest.approx(2.525, abs=1e-12, rel=0)
    assert V[1, 1] == pytest.approx(2.525, abs=1e-12, rel=0)


@pytest.mark.parametrize("case_id", CASE_IDS)
def test_xingqi_ordered_nullifiers(case_id):
    """四条零化子按固定顺序逐条比对（不排序、不放宽容差）。"""
    expected = _case(case_id)["expected"]
    tol_db = float(expected["tolerance_db"])
    got = _readouts(_circuit_covariance(case_id))
    ref = _readouts(_independent_covariance(case_id))
    for i, (g, e) in enumerate(zip(got, expected["nullifier_db"], strict=True)):
        assert g == pytest.approx(e, abs=tol_db, rel=0), f"{case_id}[{i}]"
    for i, (g, r) in enumerate(zip(got, ref, strict=True)):
        assert g == pytest.approx(r, abs=tol_db, rel=0), f"{case_id} independent[{i}]"
    # 顺序必须真的承载信息：δ(p,1) 与 δ(p,2) 在本算例下不同（否则排序比较等价）
    if case_id in ("baseline", "delay_127", "tap_a_to_b"):
        assert abs(got[0] - got[2]) > 1e-6


def test_wrong_delay_keeps_readout_fixed():
    """长臂 127 槽、读出仍固定在 128：读出错槽，而且不是基线的值。"""
    base = _case("baseline")
    wrong = _case("delay_127")
    assert wrong["readout_offset"] == base["readout_offset"] == 128
    assert wrong["long_arm_delay"] == 127
    # 源槽集合必须随延时变化，但读出槽不变
    assert wrong["source_slots"] != base["source_slots"]

    got = _readouts(_circuit_covariance("delay_127"))
    for i, e in enumerate(wrong["expected"]["nullifier_db"]):
        assert got[i] == pytest.approx(e, abs=float(wrong["expected"]["tolerance_db"]), rel=0)
    # 与正确配置相比必须有明显差距（不能靠挪动读出槽把它调回 4.87 dB）
    for i, e in enumerate(base["expected"]["nullifier_db"]):
        assert abs(got[i] - e) > 1.0, f"nullifier[{i}] looks like the baseline value"
    # 读出槽没动 ⇒ A、B 单端口方差仍应是基线的
    V = _circuit_covariance("delay_127")
    assert V[0, 0] == pytest.approx(base["expected"]["port_var_x"]["A_0"], abs=1e-12, rel=0)
    assert V[1, 1] == pytest.approx(base["expected"]["port_var_x"]["B_0"], abs=1e-12, rel=0)


def test_swapped_tap_detected_at_ports():
    """A 端取光移到 B：四条零化子与基线一致，只有逐端口方差能查出接线错误。"""
    base = _case("baseline")
    swapped = _case("tap_a_to_b")
    assert swapped["tap_a_to_b"] is True

    base_db = _readouts(_circuit_covariance("baseline"))
    swap_db = _readouts(_circuit_covariance("tap_a_to_b"))
    tol_db = float(base["expected"]["tolerance_db"])
    for i, (a, b) in enumerate(zip(base_db, swap_db, strict=True)):
        # 实测最大差 1.0e-15 dB；这里用与基线相同的 1e-10 dB 容差
        assert abs(a - b) <= tol_db, f"nullifier[{i}] moved by {abs(a - b):.3e} dB"
    for i, e in enumerate(swapped["expected"]["nullifier_db"]):
        assert swap_db[i] == pytest.approx(e, abs=tol_db, rel=0)

    V_base = _circuit_covariance("baseline")
    V_swap = _circuit_covariance("tap_a_to_b")
    a_base, b_base = base["expected"]["port_var_x"]["A_0"], base["expected"]["port_var_x"]["B_0"]
    # 逐端口检查：A、B 互换，且各自与原端有显著差异
    assert V_swap[0, 0] == pytest.approx(b_base, abs=1e-10, rel=0)
    assert V_swap[1, 1] == pytest.approx(a_base, abs=1e-10, rel=0)
    assert abs(V_swap[0, 0] - a_base) > 0.01
    assert abs(V_swap[1, 1] - b_base) > 0.01
    # 独立模型同样给出互换（不是被测线路自证）
    V_ref = _independent_covariance("tap_a_to_b")
    np.testing.assert_allclose(V_ref, V_swap, atol=1e-12, rtol=0)
    # C、D 不受影响（只移动 A 的取光）
    assert V_swap[2, 2] == pytest.approx(V_base[2, 2], abs=1e-12, rel=0)
    assert V_swap[3, 3] == pytest.approx(V_base[3, 3], abs=1e-12, rel=0)
