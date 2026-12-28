"""P8.8 iter32: 覆盖 signal_compiler._compile_receivers/_compile_controls
与 reference_field.propagate_reference 的校验及异常分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.tdm.processes import initialize_processes
from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference
from cvsim.tdm.signal_compiler import (
    SignalCompileError,
    _compile_controls,
    _compile_receivers,
    _FlatBinding,
    _FlatConnection,
    _FlatDevice,
)
from cvsim.tdm.signal_graph import SignalDevice, SignalPort


def _port(name: str, direction: str, signal: str, unit: str = "A") -> SignalPort:
    return SignalPort(
        name=name,
        direction=direction,
        signal=signal,
        unit=unit,
        clock="continuous",
        fanout="single",
        metadata={},
    )


def _flat(
    name: str,
    kind: str,
    ports: tuple[SignalPort, ...],
    *,
    leaf: str | None = None,
    params: dict | None = None,
) -> _FlatDevice:
    return _FlatDevice(
        path=(name,),
        device=SignalDevice(id=name, kind=kind, params=params or {}, ports=ports),
        physical_leaf=leaf,
    )


def test_compile_receivers_rejections() -> None:
    mixer = _flat(
        "mx1",
        "mixer_beamsplitter",
        (_port("diff", "out", "optical"), _port("sum", "out", "optical")),
        leaf="hd1",
    )
    pd_a = _flat("pd1", "photodiode", (_port("in", "in", "optical"), _port("out", "out", "analog")))

    # 物理叶不存在
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {"mx1": mixer}, (), {"other": {"kind": "homodyne"}}, clock_period_s=40e-9
        )
    assert exc.value.code == "invalid_physical_binding"

    # 物理叶不是探测器
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers({"mx1": mixer}, (), {"hd1": {"kind": "phase"}}, clock_period_s=40e-9)
    assert exc.value.code == "incompatible_chain"

    # 重复定义同一接收链
    mixer2 = _flat(
        "mx2",
        "mixer_beamsplitter",
        (_port("diff", "out", "optical"), _port("sum", "out", "optical")),
        leaf="hd1",
    )
    conns_ok_mx1 = (
        _FlatConnection(("mx1", "diff"), ("pd1", "in"), "optical"),
        _FlatConnection(("mx1", "sum"), ("pd2", "in"), "optical"),
    )
    pd_b = _flat("pd2", "photodiode", (_port("in", "in", "optical"), _port("out", "out", "analog")))
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {"mx1": mixer, "mx2": mixer2, "pd1": pd_a, "pd2": pd_b},
            conns_ok_mx1,
            {"hd1": {"kind": "homodyne"}},
            clock_period_s=40e-9,
        )
    assert exc.value.code in {"duplicate_chain_definition", "unsupported_topology"}

    # diff 未接光电二极管
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers({"mx1": mixer}, (), {"hd1": {"kind": "homodyne"}}, clock_period_s=40e-9)
    assert exc.value.code == "unsupported_topology"

    # diff 接到非 photodiode
    wrong = _flat("amp", "transimpedance", (_port("in", "in", "analog"),))
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {"mx1": mixer, "amp": wrong},
            (_FlatConnection(("mx1", "diff"), ("amp", "in"), "optical"),),
            {"hd1": {"kind": "homodyne"}},
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"

    # 同一 photodiode 被 diff 和 sum 重复使用
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {"mx1": mixer, "pd1": pd_a},
            (
                _FlatConnection(("mx1", "diff"), ("pd1", "in"), "optical"),
                _FlatConnection(("mx1", "sum"), ("pd1", "in"), "optical"),
            ),
            {"hd1": {"kind": "homodyne"}},
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"


def test_compile_controls_rejections() -> None:
    drv_sub = _flat(
        "drv", "phase_driver", (_port("out", "out", "control", "rad"),), params={"sub_slot": True}
    )
    with pytest.raises(SignalCompileError) as exc:
        _compile_controls(
            {"drv": drv_sub},
            (),
            (),
            {},
            set(),
            clock_period_s=40e-9,
            diagnostics=[],
            alias_map=None,
        )
    assert exc.value.code == "unsupported_subslot_control"

    drv_off = _flat(
        "drv",
        "phase_driver",
        (_port("out", "out", "control", "rad"),),
        params={"effective_offset_s": 5e-9},
    )
    with pytest.raises(SignalCompileError) as exc:
        _compile_controls(
            {"drv": drv_off},
            (),
            (),
            {},
            set(),
            clock_period_s=40e-9,
            diagnostics=[],
            alias_map=None,
        )
    assert exc.value.code == "unsupported_subslot_control"

    ctrl = _flat("c1", "linear_controller", (_port("out", "out", "control", "rad"),))
    ctrl_deg = _flat("c1", "linear_controller", (_port("out", "out", "control", "deg"),))

    def _fb(port: str, phys: str, pport: str, bid: str = "b1") -> _FlatBinding:
        b = SimpleNamespace(id=bid)
        return _FlatBinding(
            binding=b,  # type: ignore[arg-type]
            device_path=("c1",),
            port=port,
            physical_instance=phys,
            physical_port=pport,
        )

    for flat_map, bindings, optical, r_targets, code in (
        (
            {"c1": ctrl},
            (_fb("missing", "pm1", "theta"),),
            {"pm1": {"kind": "phase"}},
            set(),
            "invalid_binding",
        ),
        (
            {"c1": ctrl},
            (_fb("out", "missing", "theta"),),
            {"pm1": {"kind": "phase"}},
            set(),
            "invalid_physical_binding",
        ),
        (
            {"c1": ctrl},
            (_fb("out", "pm1", "bad_param"),),
            {"pm1": {"kind": "phase"}},
            set(),
            "invalid_control_target",
        ),
        (
            {"c1": ctrl_deg},
            (_fb("out", "pm1", "theta"),),
            {"pm1": {"kind": "phase"}},
            set(),
            "incompatible_units",
        ),
        (
            {"c1": ctrl},
            (_fb("out", "pm1", "theta", "b1"), _fb("out", "pm1", "theta", "b2")),
            {"pm1": {"kind": "phase"}},
            set(),
            "unsupported_topology",
        ),
        (
            {"c1": ctrl},
            (_fb("out", "pm1", "theta"),),
            {"pm1": {"kind": "phase"}},
            {("pm1", "theta")},
            "control_target_conflict",
        ),
        (
            {"c1": ctrl},
            (_fb("out", "pm1", "theta"),),
            {"pm1": {"kind": "phase"}},
            set(),
            "unsupported_topology",
        ),
    ):
        with pytest.raises(SignalCompileError) as exc:
            _compile_controls(
                flat_map,
                (),
                bindings,
                optical,
                r_targets,
                clock_period_s=40e-9,
                diagnostics=[],
                alias_map=None,
            )
        assert exc.value.code == code


def test_propagate_reference_validation_errors() -> None:
    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(None, -1)
    assert exc.value.code == "invalid_slot"

    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(None, 0, period_s=0.0)
    assert exc.value.code == "invalid_period"

    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(None, 0, process_state="bad", period_s=40e-9)  # type: ignore[arg-type]
    assert exc.value.code == "invalid_process"

    proc_state = initialize_processes({"processes": [], "bindings": []}, "test")
    from cvsim.tdm.processes import advance_processes

    adv_state, _ = advance_processes(proc_state, 3)
    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(None, 1, process_state=adv_state, period_s=40e-9)
    assert exc.value.code == "process_slot_regressed"
