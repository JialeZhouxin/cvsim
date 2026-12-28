"""P8.8 iter26: 覆盖 state._validate_bindings、runtime._validate_state 与
moments.validate_moment_queries 的校验分支。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from cvsim.gaussian import GaussianState
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.errors import ConfigMismatchError, RunError, StateError
from cvsim.tdm.moments import (
    MomentQuery,
    MomentTarget,
    MomentTerm,
    validate_moment_queries,
)
from cvsim.tdm.network import Connection, Instance, Network, PortSpec
from cvsim.tdm.runtime import RunConfig, initialize
from cvsim.tdm.state import EventKey, ModeRecord, TdmState


def _simple_plan():
    net = Network(
        instances=(
            Instance(
                id="s1",
                kind="vacuum",
                ports=(PortSpec("out", "out", "optical", basis="discrete_orthogonal"),),
            ),
            Instance(
                id="h1",
                kind="homodyne",
                ports=(
                    PortSpec("in", "in", "optical", basis="discrete_orthogonal"),
                    PortSpec("out", "out", "classical"),
                ),
                params={"phi": 0.0},
            ),
        ),
        connections=(Connection(("s1", "out"), ("h1", "in")),),
    )
    return compile_network(net)


def test_tdm_state_validate_bindings_rejections() -> None:
    k0 = EventKey("s1", "out", 0, "emit")
    k1 = EventKey("s1", "out", 1, "emit")

    def _fresh() -> TdmState:
        return TdmState(state=GaussianState.vacuum(1), mode_ids=[k0])

    # mode 数量不匹配
    s = _fresh()
    s.order.append(k1)
    with pytest.raises(StateError, match="mode count"):
        s._validate_bindings()

    # 重复 order
    s2 = _fresh()
    s2.state = GaussianState.vacuum(2)
    s2.order = [k0, k0]
    with pytest.raises(StateError, match="duplicate"):
        s2._validate_bindings()

    # 缺少 record
    s3 = _fresh()
    s3.records.clear()
    with pytest.raises(StateError, match="missing a lifecycle record"):
        s3._validate_bindings()

    # physical 不一致
    s4 = _fresh()
    s4.records[k0] = ModeRecord(mode=k0, status="active", physical=1)
    with pytest.raises(StateError, match="inconsistent physical binding"):
        s4._validate_bindings()

    # live record 越界 / 错绑定
    s5 = _fresh()
    s5.records[k1] = ModeRecord(mode=k1, status="active", physical=5)
    with pytest.raises(StateError, match="invalid physical index"):
        s5._validate_bindings()

    s6 = _fresh()
    s6.records[k1] = ModeRecord(mode=k1, status="active", physical=0)
    with pytest.raises(StateError, match="wrong index"):
        s6._validate_bindings()

    # removed mode 仍持有 physical index
    s7 = _fresh()
    s7.records[k1] = ModeRecord(mode=k1, status="consumed", physical=0)
    with pytest.raises(StateError, match="still has a physical index"):
        s7._validate_bindings()


def test_runtime_validate_state_rejections() -> None:
    from cvsim.tdm.runtime import _validate_state

    plan = _simple_plan()
    cfg = RunConfig()
    st = initialize(plan, cfg)
    _validate_state(plan, st)

    with pytest.raises(ConfigMismatchError, match="plan version"):
        _validate_state(plan, replace(st, plan_version="wrong"))
    with pytest.raises(ConfigMismatchError, match="config version"):
        _validate_state(plan, replace(st, config_version="wrong"))
    with pytest.raises(StateError, match="slot cursor"):
        _validate_state(plan, replace(st, slot=-1))
    with pytest.raises(StateError, match="event cursor"):
        _validate_state(plan, replace(st, event_index=-1))
    with pytest.raises(StateError, match="open slot"):
        _validate_state(plan, replace(st, slot_open=True, event_index=len(plan.events)))
    with pytest.raises(StateError, match="closed slot cursor"):
        _validate_state(plan, replace(st, slot_open=False, event_index=1))
    with pytest.raises(ConfigMismatchError, match="random branch policy"):
        _validate_state(plan, replace(st, random_policy="bogus"))


def test_validate_moment_queries_rejections() -> None:
    plan = _simple_plan()
    term_ok = MomentTerm(instance="h1", offset=0, weight=1.0)
    tgt_ok = MomentTarget(name="t1", terms=(term_ok,))

    for bad_queries in (
        (),
        ("not-a-query",),
        (MomentQuery(name="", targets=(tgt_ok,)),),
        (MomentQuery(name="q1", targets=(tgt_ok,)), MomentQuery(name="q1", targets=(tgt_ok,))),
        (MomentQuery(name="q1", targets=()),),
        (MomentQuery(name="q1", targets=("bad",)),),
        (MomentQuery(name="q1", targets=(MomentTarget(name="", terms=(term_ok,)),)),),
        (MomentQuery(name="q1", targets=(tgt_ok, tgt_ok)),),
        (MomentQuery(name="q1", targets=(MomentTarget(name="t1", terms=()),)),),
        (MomentQuery(name="q1", targets=(MomentTarget(name="t1", terms=("bad",)),)),),
        (
            MomentQuery(
                name="q1",
                targets=(
                    MomentTarget(
                        name="t1", terms=(MomentTerm(instance="missing", offset=0, weight=1.0),)
                    ),
                ),
            ),
        ),
    ):
        with pytest.raises(RunError):
            validate_moment_queries(plan, bad_queries)  # type: ignore[arg-type]

    # heterodyne 被拒绝
    net_het = Network(
        instances=(
            Instance(
                id="s1",
                kind="vacuum",
                ports=(PortSpec("out", "out", "optical", basis="discrete_orthogonal"),),
            ),
            Instance(
                id="hd1",
                kind="heterodyne",
                ports=(
                    PortSpec("in", "in", "optical", basis="discrete_orthogonal"),
                    PortSpec("out", "out", "classical"),
                ),
            ),
        ),
        connections=(Connection(("s1", "out"), ("hd1", "in")),),
    )
    with pytest.raises(RunError, match="heterodyne"):
        validate_moment_queries(
            compile_network(net_het),
            (MomentQuery(name="q1", targets=(tgt_ok,)),),
        )
