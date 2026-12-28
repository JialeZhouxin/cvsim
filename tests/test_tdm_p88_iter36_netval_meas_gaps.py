"""P8.8 iter36: 覆盖 network.validate_network 与 measurement.measure_mode 分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.gaussian import GaussianState
from cvsim.tdm.compiler import PlannedEvent
from cvsim.tdm.errors import (
    DuplicateEventError,
    MissingReadoutError,
    NetworkError,
    RunError,
    UnsupportedDeviceError,
)
from cvsim.tdm.measurement import measure_mode
from cvsim.tdm.network import (
    BasisSpec,
    Connection,
    Instance,
    Network,
    PortSpec,
    validate_network,
)
from cvsim.tdm.runtime import RunConfig
from cvsim.tdm.state import EventKey, TdmState


def test_validate_network_rejections() -> None:
    b = (BasisSpec("discrete_orthogonal"),)
    p_out = PortSpec("out", "out", "optical", basis="discrete_orthogonal")
    p_in = PortSpec("in", "in", "optical", basis="discrete_orthogonal")
    p_cl = PortSpec("out", "out", "classical")

    def _check(net: Network, reason: str, *, exc_cls: type[Exception] = NetworkError) -> None:
        with pytest.raises(exc_cls) as exc:
            validate_network(net)
        if hasattr(exc.value, "reason"):
            assert exc.value.reason == reason

    _check(Network((Instance("", "vacuum", (p_out,)),), (), bases=b), "invalid_instance")
    _check(
        Network(
            (Instance("a", "vacuum", (p_out,)), Instance("a", "vacuum", (p_out,))), (), bases=b
        ),
        "duplicate_instance_id",
    )
    _check(Network((Instance("a", "", (p_out,)),), (), bases=b), "invalid_kind")
    _check(
        Network((Instance("a", "alien", (p_out,)),), (), bases=b),
        "unsupported_device",
        exc_cls=UnsupportedDeviceError,
    )
    _check(
        Network(
            (
                Instance(
                    "a", "vacuum", (PortSpec("", "out", "optical", basis="discrete_orthogonal"),)
                ),
            ),
            (),
            bases=b,
        ),
        "invalid_port",
    )
    _check(
        Network((Instance("a", "vacuum", (p_out, p_out)),), (), bases=b),
        "duplicate_port",
    )
    _check(
        Network(
            (
                Instance(
                    "a",
                    "vacuum",
                    (PortSpec("out", "side", "optical", basis="discrete_orthogonal"),),
                ),
            ),
            (),
            bases=b,
        ),  # type: ignore[arg-type]
        "invalid_direction",
    )
    _check(
        Network(
            (
                Instance(
                    "a", "vacuum", (PortSpec("out", "out", "quantum", basis="discrete_orthogonal"),)
                ),
            ),
            (),
            bases=b,
        ),  # type: ignore[arg-type]
        "invalid_signal",
    )
    _check(
        Network(
            (Instance("a", "vacuum", (PortSpec("out", "out", "optical", basis="missing"),)),),
            (),
            bases=b,
        ),
        "missing_basis",
    )
    _check(
        Network(
            (
                Instance(
                    "a",
                    "homodyne",
                    (p_in, PortSpec("out", "out", "classical", basis="discrete_orthogonal")),
                    params={"phi": 0.0},
                ),
            ),
            (),
            bases=b,
        ),
        "classical_basis_forbidden",
    )
    _check(
        Network((Instance("a", "vacuum", (p_in,)),), (), bases=b),
        "invalid_ports",
    )
    _check(
        Network(
            (Instance("a", "vacuum", (p_out,), direct_dependencies=(("bad_in", "out"),)),),
            (),
            bases=b,
        ),
        "invalid_dependency",
    )
    _check(
        Network(
            (Instance("a", "vacuum", (p_out,), direct_dependencies=(("out", "bad_out"),)),),
            (),
            bases=b,
        ),
        "invalid_dependency",
    )
    # 合法网络
    validate_network(
        Network(
            (
                Instance("s1", "vacuum", (p_out,)),
                Instance("h1", "homodyne", (p_in, p_cl), params={"phi": 0.0}),
            ),
            (Connection(("s1", "out"), ("h1", "in")),),
            bases=b,
        )
    )


def _ev(kind: str, inst: str = "h1") -> PlannedEvent:
    return SimpleNamespace(
        instance=inst, kind=kind, params={"phi": 0.0} if kind == "homodyne" else {}
    )  # type: ignore[return-value]


def test_measure_mode_branches() -> None:
    def _state():
        k = EventKey("s1", "out", 0, "emit")
        return TdmState(state=GaussianState.coherent(0.3 + 0.1j), mode_ids=[k]), k

    # duplicate consumed / duplicate readouts / inactive mode
    st, k = _state()
    ev_h = _ev("homodyne")
    rk = EventKey("h1", "out", 0, "homodyne")
    with pytest.raises(DuplicateEventError):
        measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": 0.0},
            config=RunConfig(),
            readouts={},
            consumed={rk},
        )
    with pytest.raises(DuplicateEventError):
        measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": 0.0},
            config=RunConfig(),
            readouts={rk: 0.0},
            consumed=set(),
        )
    st.discard(k)
    with pytest.raises(RunError, match="not active"):
        measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": 0.0},
            config=RunConfig(),
            readouts={},
            consumed=set(),
        )

    # homodyne: 非有限 phi、replay 缺记录/复数/非有限、mean、independent、paired、sample
    st, k = _state()
    with pytest.raises(RunError, match="finite"):
        measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": float("nan")},
            config=RunConfig(),
            readouts={},
            consumed=set(),
        )
    with pytest.raises(MissingReadoutError):
        measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": 0.0},
            config=RunConfig(measurement_mode="replay"),
            readouts={},
            consumed=set(),
        )
    with pytest.raises(RunError, match="real"):
        measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": 0.0},
            config=RunConfig(measurement_mode="replay", readouts={rk: 1 + 2j}),
            readouts={},
            consumed=set(),
        )
    with pytest.raises(RunError, match="finite"):
        measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": 0.0},
            config=RunConfig(measurement_mode="replay", readouts={rk: float("inf")}),
            readouts={},
            consumed=set(),
        )

    for cfg, policy in (
        (RunConfig(measurement_mode="mean"), "same"),
        (RunConfig(measurement_mode="sample", seed=1), "independent"),
        (RunConfig(measurement_mode="sample", seed=1), "paired"),
        (RunConfig(measurement_mode="replay", readouts={rk: 0.25}), "same"),
    ):
        st, k = _state()
        rec = measure_mode(
            st,
            k,
            event=ev_h,
            slot=0,
            params={"phi": 0.0},
            config=cfg,
            readouts={},
            consumed=set(),
            branch_policy=policy,
            branch_tag="b",
        )
        assert isinstance(rec.value, float)

    # heterodyne: replay 缺记录/非有限、mean、independent、paired
    ev_het = _ev("heterodyne", "hd1")
    rk_het = EventKey("hd1", "out", 0, "heterodyne")
    st, k = _state()
    with pytest.raises(MissingReadoutError):
        measure_mode(
            st,
            k,
            event=ev_het,
            slot=0,
            params={},
            config=RunConfig(measurement_mode="replay"),
            readouts={},
            consumed=set(),
        )
    with pytest.raises(RunError, match="finite"):
        measure_mode(
            st,
            k,
            event=ev_het,
            slot=0,
            params={},
            config=RunConfig(
                measurement_mode="replay", readouts={rk_het: complex(float("inf"), 0.0)}
            ),
            readouts={},
            consumed=set(),
        )

    for cfg, policy in (
        (RunConfig(measurement_mode="mean"), "same"),
        (RunConfig(measurement_mode="sample", seed=1), "independent"),
        (RunConfig(measurement_mode="sample", seed=1), "paired"),
    ):
        st, k = _state()
        rec = measure_mode(
            st,
            k,
            event=ev_het,
            slot=0,
            params={},
            config=cfg,
            readouts={},
            consumed=set(),
            branch_policy=policy,
            branch_tag="b",
        )
        assert isinstance(rec.value, complex)

    # 非测量事件
    st, k = _state()
    with pytest.raises(RunError, match="not a measurement"):
        measure_mode(
            st,
            k,
            event=_ev("phase", "p1"),
            slot=0,
            params={},
            config=RunConfig(),
            readouts={},
            consumed=set(),
        )
