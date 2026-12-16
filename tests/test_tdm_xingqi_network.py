"""T1 — 星启版通用端口网络预设与时间路由（V04b）。

星启版必须完全由 P1 的普通器件组成：四个压缩源、五个分束器、十四段逐段
损耗、四个效率损耗、两条整数延时和四个零差。这里核对预设参数与 P0 固定
夹具逐项一致，并用带标签的相干脉冲检查真实返回槽号、预热、续接和排空。
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path

import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import NetworkError
from cvsim.tdm.network import (
    EventKey,
    InputState,
    Network,
    network_fingerprint,
)
from cvsim.tdm.runtime import drain, initialize, resume, snapshot, step_slot, warmup
from cvsim.tdm.xingqi import (
    XINGQI_LOSS_ORDER,
    XINGQI_PORTS,
    XingqiSpec,
    build_xingqi_network,
    homodyne_instance,
)
from tests.tdm_helpers import assert_slices_close

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "p0" / "xingqi_reference.json"

ALLOWED_DEVICE_KINDS = {
    "squeezed",
    "beamsplitter",
    "loss",
    "delay",
    "homodyne",
}


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _loss_db_from_fixture() -> list[float]:
    seg = _fixture()["topology"]["loss_segments_db"]
    mapping = {
        "src1": "source_to_bs",
        "src2": "source_to_bs",
        "src3": "source_to_bs",
        "src4": "source_to_bs",
        "u": "bs_to_bs_inner",
        "v": "bs_to_bs_inner",
        "r": "bs_to_bs_tapped",
        "z": "bs_to_bs_tapped",
        "short": "short_arm",
        "long": "long_arm",
        "A": "output_tapped",
        "B": "output_plain",
        "C": "output_plain",
        "D": "output_tapped",
    }
    return [float(seg[mapping[name]]) for name in XINGQI_LOSS_ORDER]


def _db_to_t(db: float) -> float:
    return 10.0 ** (-db / 10.0)


def _by_id(network: Network) -> dict:
    return {inst.id: inst for inst in network.instances}


def test_preset_inventory_and_parameters_match_architecture():
    """基线 x 网络：33 个事件、普通器件、固定参数与端口顺序。"""

    spec = XingqiSpec.for_case("baseline")
    network = build_xingqi_network(spec, quadrature="x")
    assert all(inst.kind in ALLOWED_DEVICE_KINDS for inst in network.instances)
    by_id = _by_id(network)

    r0 = 10.0 * math.log(10.0) / 20.0
    for i, expected_r in enumerate((-r0, r0, -r0, r0), start=1):
        inst = by_id[f"S{i}"]
        assert inst.kind == "squeezed"
        assert inst.params["r"] == pytest.approx(expected_r, abs=1e-15, rel=0)
        assert inst.params["phi"] == 0.0
    for i in range(1, 6):
        inst = by_id[f"BS{i}"]
        assert inst.kind == "beamsplitter"
        assert inst.params["theta"] == pytest.approx(-math.pi / 4, abs=1e-16, rel=0)
        assert inst.params["phi"] == 0.0
    assert by_id["DELAY_short"].params["d"] == 1
    assert by_id["DELAY_long"].params["d"] == 128
    for port in XINGQI_PORTS:
        hd = by_id[homodyne_instance(port)]
        assert hd.kind == "homodyne"
        assert hd.params["phi"] == 0.0

    plan = compile_network(network)
    kinds = [event.kind for event in plan.events]
    assert len(plan.events) == 33
    assert kinds.count("squeezed") == 4
    assert kinds.count("beamsplitter") == 5
    assert kinds.count("loss") == 18  # 14 段逐段损耗 + 4 个效率通道
    assert kinds.count("delay") == 2
    assert kinds.count("homodyne") == 4
    assert plan.sources == ("S1", "S2", "S3", "S4")
    assert dict(plan.delays) == {"DELAY_short": 1, "DELAY_long": 128}
    assert len([i for i in by_id if i.startswith("L_")]) == 14
    assert len([i for i in by_id if i.startswith("E_")]) == 4

    p_network = build_xingqi_network(spec, quadrature="p")
    for inst in p_network.instances:
        if inst.kind == "homodyne":
            assert inst.params["phi"] == pytest.approx(math.pi / 2, abs=1e-16, rel=0)


def test_losses_match_p0_fixture_and_case_switches():
    """逐段损耗与 P0 夹具一致；真空、无损、错接取光只改约定参数。"""

    fixture = _fixture()
    expected = _loss_db_from_fixture()
    assert len(expected) == 14
    baseline = XingqiSpec.for_case("baseline")
    assert list(baseline.loss_db) == pytest.approx(expected, abs=1e-15, rel=0)
    assert baseline.efficiency == pytest.approx(0.95, abs=1e-16, rel=0)

    by_id = _by_id(build_xingqi_network(baseline, quadrature="x"))
    for name, db in zip(XINGQI_LOSS_ORDER, expected, strict=True):
        inst = by_id[f"L_{name}"]
        assert inst.params["T"] == pytest.approx(_db_to_t(db), abs=1e-15, rel=0)
    for port in XINGQI_PORTS:
        inst = by_id[f"E_{port}"]
        assert inst.params["T"] == pytest.approx(0.95, abs=1e-16, rel=0)

    vacuum = XingqiSpec.for_case("vacuum")
    vacuum_by_id = _by_id(build_xingqi_network(vacuum, quadrature="x"))
    assert all(vacuum_by_id[f"S{i}"].params["r"] == 0.0 for i in range(1, 5))
    assert list(vacuum.loss_db) == pytest.approx(expected, abs=1e-15, rel=0)

    lossless = XingqiSpec.for_case("lossless")
    lossless_by_id = _by_id(build_xingqi_network(lossless, quadrature="x"))
    assert all(lossless_by_id[f"L_{n}"].params["T"] == 1.0 for n in XINGQI_LOSS_ORDER)
    assert all(lossless_by_id[f"E_{p}"].params["T"] == 1.0 for p in XINGQI_PORTS)
    assert lossless_by_id["DELAY_long"].params["d"] == 128
    assert len(compile_network(build_xingqi_network(lossless, quadrature="x")).events) == 33

    swapped = XingqiSpec.for_case("tap_a_to_b")
    swapped_by_id = _by_id(build_xingqi_network(swapped, quadrature="x"))
    a_db = expected[XINGQI_LOSS_ORDER.index("A")]
    b_db = expected[XINGQI_LOSS_ORDER.index("B")]
    assert swapped_by_id["L_A"].params["T"] == pytest.approx(
        _db_to_t(b_db), abs=1e-15, rel=0
    )
    assert swapped_by_id["L_B"].params["T"] == pytest.approx(
        _db_to_t(a_db), abs=1e-15, rel=0
    )
    for unchanged in ("C", "D", "short", "long", "r", "z"):
        assert swapped_by_id[f"L_{unchanged}"].params["T"] == pytest.approx(
            by_id[f"L_{unchanged}"].params["T"], abs=1e-15, rel=0
        )
    assert swapped_by_id["E_A"].params["T"] == pytest.approx(0.95, rel=0)
    assert swapped_by_id["E_B"].params["T"] == pytest.approx(0.95, rel=0)
    assert len(swapped.loss_db) == 14


def test_efficiency_is_applied_once_per_readout_and_ports_are_bound():
    """每个输出只经过一个效率通道；A/B/C/D 的取光端与零差一一对应。"""

    network = build_xingqi_network(XingqiSpec.for_case("baseline"), quadrature="x")
    by_id = _by_id(network)
    incoming = {conn.target: conn.source for conn in network.connections}
    outgoing = {conn.source: conn.target for conn in network.connections}

    for port in XINGQI_PORTS:
        hd = homodyne_instance(port)
        eff_source = incoming[(hd, "in")]
        assert eff_source[0] == f"E_{port}"
        assert outgoing[("E_" + port, "out")] == (hd, "in")
        loss_source = incoming[("E_" + port, "in")]
        assert loss_source[0] == f"L_{port}"
        assert outgoing[("BS4", "out0")] == ("L_A", "in")
        assert outgoing[("BS4", "out1")] == ("L_B", "in")
        assert outgoing[("BS5", "out0")] == ("L_C", "in")
        assert outgoing[("BS5", "out1")] == ("L_D", "in")

    # 两条延时：短臂 1 与长臂 d 分别串在 BS3 后的损耗和 BS4/BS5 之间。
    assert outgoing[("DELAY_short", "out")] == ("BS4", "in1")
    assert outgoing[("DELAY_long", "out")] == ("BS5", "in0")
    assert outgoing[("BS4", "out0")] == ("L_A", "in")
    # 效率通道与逐段输出损耗是两个不同实例，不能把 0.95 再折进 L_*。
    for port in XINGQI_PORTS:
        assert by_id[f"E_{port}"].id != by_id[f"L_{port}"].id
        assert by_id[f"E_{port}"].params["T"] == pytest.approx(0.95, rel=0)
    assert len({inst.id for inst in network.instances}) == len(network.instances)


def test_unknown_and_malformed_configuration_are_rejected():
    """未知场景、非整数延时、坏损耗、坏效率、坏正交轴不允许悄悄取默认值。"""

    with pytest.raises(NetworkError):
        XingqiSpec.for_case("does_not_exist")
    bad_cases: list[dict] = [
        {"long_delay": 128.5},
        {"long_delay": True},
        {"short_delay": 0},
        {"short_delay": 1.0},
        {"readout_offset": -1},
        {"readout_offset": True},
        {"efficiency": 0.0},
        {"efficiency": 1.5},
        {"efficiency": float("nan")},
        {"loss_db": (0.0,) * 13},
        {"loss_db": (0.0,) * 13 + (-0.1,)},
        {"loss_db": (0.0,) * 13 + (float("inf"),)},
        {"squeeze_r": (0.0, 0.0, 0.0)},
        {"squeeze_r": (0.0, 0.0, 0.0, float("nan"))},
        {"squeeze_phi": (0.0, 0.0, 0.0, 0.0, 0.0)},
        {"theta": float("nan")},
        {"phi": float("inf")},
        {"name": ""},
    ]
    base = XingqiSpec.for_case("baseline")
    for override in bad_cases:
        with pytest.raises(
            NetworkError,
            match="xingqi|Xingqi|delay|loss|squeeze|theta|phi|efficiency|offset|name",
        ):
            replace(base, **override)
    good = build_xingqi_network(base, quadrature="x")
    with pytest.raises(NetworkError):
        build_xingqi_network(base, quadrature="q")
    assert isinstance(good, Network)


def test_readout_offset_is_independent_from_physical_delay():
    """delay_127 只改长臂：网络 d=127，读出偏移 N 仍是 128。"""

    base = XingqiSpec.for_case("baseline")
    wrong = XingqiSpec.for_case("delay_127")
    assert wrong.long_delay == 127
    assert wrong.readout_offset == 128
    assert base.readout_offset == 128
    plan = compile_network(build_xingqi_network(wrong, quadrature="x"))
    assert plan.delays["DELAY_long"] == 127
    assert plan.delays["DELAY_short"] == 1

    shifted = replace(base, readout_offset=200)
    n1 = build_xingqi_network(base, quadrature="x")
    n2 = build_xingqi_network(shifted, quadrature="x")
    assert network_fingerprint(n1) == network_fingerprint(n2)
    assert len(compile_network(n2).events) == 33


def _run_slots(plan, config, slots: int):
    state = initialize(plan, config)
    for _ in range(slots):
        state = step_slot(plan, state).state
    return state


def test_delay_lines_return_exactly_at_due_slot_without_early_or_duplicate():
    """缩短延时：两条延时线每槽恰好到达一次，无提前、覆盖或重复消费。"""

    d_long = 5
    spec = replace(
        XingqiSpec.for_case("baseline"), long_delay=d_long, readout_offset=d_long
    )
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    slots = 12
    config = RunConfig(measurement_mode="mean", observe=())
    state = _run_slots(plan, config, slots)

    for delay_id, d in (("DELAY_short", 1), ("DELAY_long", d_long)):
        writes = {
            log.slot: log
            for log in state.logs
            if log.action == "delay_write" and log.instance == delay_id
        }
        arrives = [
            log
            for log in state.logs
            if log.action == "arrive" and log.instance == delay_id
        ]
        assert set(writes) == set(range(slots))
        assert [log.slot for log in arrives] == list(range(slots))
        for log in arrives:
            s = log.slot
            assert log.due_slot == s
            assert log.key == EventKey(delay_id, "out", s, "delay")
            if s < d:
                expected = EventKey(delay_id, "inflight", s, "initial")
            else:
                expected = writes[s - d].mode
                assert writes[s - d].due_slot == s
            assert log.mode == expected
        for s, log in writes.items():
            assert log.due_slot == s + d
        # 一次写入只到达一次；初始真空槽位与写入模式互不混淆。
        assert len({log.mode for log in arrives}) == slots
        for s in range(slots):
            if s + d < slots:
                assert any(
                    arrive.mode == writes[s].mode and arrive.slot == s + d
                    for arrive in arrives
                )
        # 槽末不应残留可再次消费的到达引用。
        assert state.delay_available == {}


def test_coherent_pulse_pre_measure_response_and_not_early():
    """缩短延时：第 0 槽脉冲只在 d 返回，测前切片可见、d-1 仍在途。"""

    spec_small = replace(
        XingqiSpec.for_case("baseline"),
        long_delay=5,
        readout_offset=5,
        squeeze_r=(0.0, 0.0, 0.0, 0.0),
    )
    plan_small = compile_network(build_xingqi_network(spec_small, quadrature="x"))
    cfg = RunConfig(
        measurement_mode="mean",
        observe=("pre_measure",),
        inputs={"S1": {0: InputState.coherent(0.35)}},
    )
    st = initialize(plan_small, cfg)
    returned_mode = None
    for slot in range(7):
        res = step_slot(plan_small, st)
        st = res.state
        sl = st.slices[(slot, "pre_measure")]
        if slot == 0:
            write = [
                log
                for log in res.events
                if log.action == "delay_write" and log.instance == "DELAY_long"
            ]
            returned_mode = write[0].mode
            assert write[0].due_slot == 5
        elif slot < 5:
            # 在途模式仍保存在联合态里，但必须在 in_flight 列表里，不能提前可用。
            assert returned_mode in sl.modes
            assert any(entry.mode == returned_mode for entry in sl.in_flight)
            assert st.tdm.status(returned_mode) == "in_flight"
        elif slot == 5:
            # P1 的 pre_measure 在所有光学门之后、首个零差之前：返回模式已被
            # BS5 混合，响应体现在 C/D 输出端口的均值上，而不是原返回模式上。
            assert returned_mode not in sl.modes
            assert not any(entry.mode == returned_mode for entry in sl.in_flight)
            port_means = [
                sl.mean(mode)
                for mode in sl.modes
                if mode.slot == 5
                and mode.instance in ("E_C", "E_D")
                and mode.op == "loss"
            ]
            assert len(port_means) == 2
            assert any(abs(mean_x) > 1e-3 for mean_x, _mean_p in port_means)
            assert all(abs(mean_p) < 1e-12 for _mean_x, mean_p in port_means)
            assert st.tdm.status(returned_mode) == "consumed"
        else:
            assert returned_mode not in sl.modes


def test_warmup_resume_snapshot_and_drain_keep_absolute_slots():
    """缩短延时：预热后不重置槽号，快照续接不改变轨迹，排空按截止槽推进。"""

    spec = replace(
        XingqiSpec.for_case("baseline"), long_delay=3, readout_offset=3
    )
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    config = RunConfig(measurement_mode="mean", observe=("slot_end",))

    straight = _run_slots(plan, config, 12)
    # P1 约定：完成 [0, 12) 后游标停在最后一槽 11，槽已闭合；下一槽开启时才 +1。
    assert straight.slot == 11 and not straight.slot_open
    assert len(straight.slices) == 12

    # 预热后绝对槽号延续，不是重新从 0 开始。
    warm = warmup(plan, initialize(plan, config), 4)
    assert warm.state.slot == 3
    assert {slot for slot, _stage in warm.state.slices} == {0, 1, 2, 3}
    assert len(warm.state.logs) > 0
    snap = snapshot(warm.state)
    # 快照独立：改动续接分支不污染原快照。
    before = snap.slot, len(snap.logs), dict(snap.slices[(3, "slot_end")].readouts)
    branch_a = resume(plan, snap)
    for _ in range(8):
        branch_a = step_slot(plan, branch_a).state
    assert branch_a.slot == 11
    assert (snap.slot, len(snap.logs), snap.slices[(3, "slot_end")].readouts) == before
    # 同一快照两次独立续接，与不中断轨迹逐槽、逐切面一致。
    branch_b = resume(plan, snap)
    for _ in range(8):
        branch_b = step_slot(plan, branch_b).state
    for slot in range(4, 12):
        assert_slices_close(
            branch_a.slices[(slot, "slot_end")], straight.slices[(slot, "slot_end")]
        )
        assert_slices_close(
            branch_b.slices[(slot, "slot_end")], straight.slices[(slot, "slot_end")]
        )

    # drain：从当前槽起强制真空并推进到排他截止槽，绝对槽号不倒退。
    drained = initialize(plan, config)
    drained = warmup(plan, drained, 2).state
    out = drain(plan, drained, 7)
    # cutoff_slot 是排他上界：完成到槽 6 后停在 6。
    assert out.state.slot == 6 and not out.state.slot_open
    assert len(out.events) > 0
    # cutoff 在当前位置之前：不回退。
    back = drain(plan, out.state, 3)
    assert back.state.slot == 6
    assert len(back.events) == 0
