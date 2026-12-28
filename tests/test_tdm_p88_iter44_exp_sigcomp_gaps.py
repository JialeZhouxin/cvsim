"""P8.8 iter44: 覆盖 expanded.run_expanded 入口拒绝与
signal_compiler._compile_receivers 模拟链路 walk 的异常分支。"""

from __future__ import annotations

import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.errors import BudgetError, RunError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.network import Connection, Instance, Network, PortSpec
from cvsim.tdm.runtime import RunConfig
from cvsim.tdm.signal_compiler import (
    SignalCompileError,
    _compile_receivers,
    _FlatConnection,
    _FlatDevice,
)
from cvsim.tdm.signal_graph import SignalDevice, SignalPort


def test_run_expanded_entry_rejections() -> None:
    net = Network(
        instances=(
            Instance(
                "s1", "vacuum", (PortSpec("out", "out", "optical", basis="discrete_orthogonal"),)
            ),
            Instance(
                "h1",
                "homodyne",
                (
                    PortSpec("in", "in", "optical", basis="discrete_orthogonal"),
                    PortSpec("out", "out", "classical"),
                ),
                params={"phi": 0.0},
            ),
        ),
        connections=(Connection(("s1", "out"), ("h1", "in")),),
    )
    plan = compile_network(net)

    with pytest.raises(RunError, match="positive integer"):
        run_expanded(plan, 0, RunConfig(history="full"))
    with pytest.raises(RunError, match="bounded history"):
        run_expanded(plan, 2, RunConfig(history="bounded"))
    with pytest.raises(BudgetError):
        run_expanded(plan, 4, RunConfig(history="full", budget_bytes=1))


def _p(name: str, direction: str, signal: str, unit: str = "A") -> SignalPort:
    return SignalPort(
        name=name,
        direction=direction,
        signal=signal,
        unit=unit,
        clock="continuous",
        fanout="single",
        metadata={},
    )


def _d(
    name: str, kind: str, ports: tuple[SignalPort, ...], *, leaf: str | None = None
) -> _FlatDevice:
    return _FlatDevice(
        path=(name,),
        device=SignalDevice(id=name, kind=kind, params={}, ports=ports),
        physical_leaf=leaf,
    )


def test_compile_receivers_analog_walk_rejections() -> None:
    mx = _d(
        "mx1",
        "mixer_beamsplitter",
        (_p("diff", "out", "optical"), _p("sum", "out", "optical")),
        leaf="hd1",
    )
    pd1 = _d("pd1", "photodiode", (_p("in", "in", "optical"), _p("out", "out", "analog")))
    pd2 = _d("pd2", "photodiode", (_p("in", "in", "optical"), _p("out", "out", "analog")))
    base_flat = {"mx1": mx, "pd1": pd1, "pd2": pd2}
    base_conns = [
        _FlatConnection(("mx1", "diff"), ("pd1", "in"), "optical"),
        _FlatConnection(("mx1", "sum"), ("pd2", "in"), "optical"),
    ]
    opt = {"hd1": {"kind": "homodyne"}}

    # 未知器件
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            base_flat,
            (*base_conns, _FlatConnection(("pd1", "out"), ("ghost", "in"), "analog")),
            opt,
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"

    # 环
    flt = _d("f1", "linear_filter", (_p("in", "in", "analog"), _p("out", "out", "analog")))
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {**base_flat, "f1": flt},
            (
                *base_conns,
                _FlatConnection(("pd1", "out"), ("f1", "in"), "analog"),
                _FlatConnection(("f1", "out"), ("f1", "in"), "analog"),
            ),
            opt,
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"

    # 不支持的器件
    bad = _d("drv", "phase_driver", (_p("in", "in", "analog"), _p("out", "out", "control")))
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {**base_flat, "drv": bad},
            (*base_conns, _FlatConnection(("pd1", "out"), ("drv", "in"), "analog")),
            opt,
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"

    # 多个 ADC
    adc1 = _d("a1", "adc", (_p("in", "in", "analog", "V"), _p("out", "out", "digital", "code")))
    adc2 = _d("a2", "adc", (_p("in", "in", "analog", "V"), _p("out", "out", "digital", "code")))
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {**base_flat, "a1": adc1, "a2": adc2},
            (
                *base_conns,
                _FlatConnection(("pd1", "out"), ("a1", "in"), "analog"),
                _FlatConnection(("pd2", "out"), ("a2", "in"), "analog"),
            ),
            opt,
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"

    # ADC 前缺少跨阻级
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {**base_flat, "a1": adc1},
            (*base_conns, _FlatConnection(("pd1", "out"), ("a1", "in"), "analog")),
            opt,
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"

    # 多个同类模拟级 (filter)
    flt2 = _d("f2", "linear_filter", (_p("in", "in", "analog"), _p("out", "out", "analog")))
    with pytest.raises(SignalCompileError) as exc:
        _compile_receivers(
            {**base_flat, "f1": flt, "f2": flt2},
            (
                *base_conns,
                _FlatConnection(("pd1", "out"), ("f1", "in"), "analog"),
                _FlatConnection(("f1", "out"), ("f2", "in"), "analog"),
            ),
            opt,
            clock_period_s=40e-9,
        )
    assert exc.value.code == "unsupported_topology"
