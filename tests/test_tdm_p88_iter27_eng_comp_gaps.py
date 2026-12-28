"""P8.8 iter27: 覆盖 engineering.parse_engineering 与
component_models._internal_topology 的校验分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.tdm.component_models import _internal_topology
from cvsim.tdm.engineering import ENGINEERING_VERSION, EngineeringError, parse_engineering


def test_parse_engineering_validation_branches() -> None:
    empty = parse_engineering(None)
    assert empty.version == ENGINEERING_VERSION
    assert parse_engineering({}) == empty

    with pytest.raises(EngineeringError):
        parse_engineering("bad")  # type: ignore[arg-type]
    with pytest.raises(EngineeringError) as exc:
        parse_engineering({"version": "v99"})
    assert exc.value.code == "unsupported_version"
    with pytest.raises(EngineeringError):
        parse_engineering({"time_base": "bad"})
    with pytest.raises(EngineeringError):
        parse_engineering({"time_base": {"slot_period_s": 0.0}})
    with pytest.raises(EngineeringError):
        parse_engineering({"time_base": {"sample_rate_hz": -1.0}})
    with pytest.raises(EngineeringError):
        parse_engineering({"delays": "bad"})
    with pytest.raises(EngineeringError):
        parse_engineering({"delays": {"d1": "bad"}})
    with pytest.raises(EngineeringError):
        parse_engineering({"delays": {"d1": {"nominal_slots": -1}}})
    with pytest.raises(EngineeringError) as exc:
        parse_engineering({"delays": {"d1": {"nominal_slots": 0, "unit": "hours"}}})
    assert exc.value.code == "invalid_unit"
    with pytest.raises(EngineeringError) as exc:
        parse_engineering({"delays": {"d1": {"nominal_slots": 0, "deviation_s": -1e-9}}})
    assert exc.value.code == "negative_delay"


def test_internal_topology_rejection_branches() -> None:
    leaf_params = {"bs1": {"theta": 0.5}, "ps": {"theta": 0.1}, "bs2": {"theta": 0.5}}
    ok_conns = [
        {"source": ["bs1", "out0"], "target": ["ps", "in"]},
        {"source": ["ps", "out"], "target": ["bs2", "in0"]},
        {"source": ["bs1", "out1"], "target": ["bs2", "in1"]},
    ]
    ok_ports = [
        {"direction": "in", "signal": "optical", "endpoint": ["bs1", "in0"]},
        {"direction": "in", "signal": "optical", "endpoint": ["bs1", "in1"]},
        {"direction": "out", "signal": "optical", "endpoint": ["bs2", "out0"]},
        {"direction": "out", "signal": "optical", "endpoint": ["bs2", "out1"]},
    ]

    def _check(conns, ports, expected: str) -> None:
        defn = SimpleNamespace(connections=conns, ports=ports)
        res, reason = _internal_topology(defn, leaf_params)
        assert res is None
        assert reason == expected

    _check([], ok_ports, "topology_mismatch")
    _check(
        [
            {"source": ["ghost", "out0"], "target": ["ps", "in"]},
            ok_conns[1],
            ok_conns[2],
        ],
        ok_ports,
        "topology_mismatch",
    )
    _check(
        [ok_conns[0], ok_conns[0], ok_conns[2]],
        ok_ports,
        "topology_mismatch",
    )
    _check(ok_conns, ok_ports[:2], "topology_mismatch")
    _check(
        ok_conns,
        [{**ok_ports[0], "direction": "out"}, *ok_ports[1:]],
        "topology_mismatch",
    )
    _check(
        ok_conns,
        [{**ok_ports[0], "signal": "classical"}, *ok_ports[1:]],
        "internal_requests",
    )
    _check(
        ok_conns,
        [{**ok_ports[0], "endpoint": ["ghost", "in0"]}, *ok_ports[1:]],
        "topology_mismatch",
    )
    # 两个输入端不在同一个 bs 上
    _check(
        ok_conns,
        [{**ok_ports[0], "endpoint": ["bs2", "in0"]}, *ok_ports[1:]],
        "topology_mismatch",
    )
    # 端口名错误
    _check(
        ok_conns,
        [{**ok_ports[0], "endpoint": ["bs1", "in_bad"]}, *ok_ports[1:]],
        "topology_mismatch",
    )
    # phase 未接到 bs2
    _check(
        [
            ok_conns[0],
            {"source": ["ps", "out"], "target": ["bs1", "in0"]},
            ok_conns[2],
        ],
        ok_ports,
        "topology_mismatch",
    )
    # 直连臂接错端口
    _check(
        [
            ok_conns[0],
            ok_conns[1],
            {"source": ["bs1", "out1"], "target": ["bs2", "in0"]},
        ],
        ok_ports,
        "topology_mismatch",
    )
