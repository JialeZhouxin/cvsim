"""P8.8 iter40: 覆盖 component_models._internal_topology 后半段与
window_control.make_window_event 校验分支。"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from cvsim.tdm.component_models import _internal_topology
from cvsim.tdm.window_control import WindowControlError, make_window_event


def test_internal_topology_parameter_and_variant_branches() -> None:
    conns = [
        {"source": ["bs1", "out0"], "target": ["ps", "in"]},
        {"source": ["ps", "out"], "target": ["bs2", "in0"]},
        {"source": ["bs1", "out1"], "target": ["bs2", "in1"]},
    ]
    ports = [
        {"name": "in0", "direction": "in", "signal": "optical", "endpoint": ["bs1", "in0"]},
        {"name": "in1", "direction": "in", "signal": "optical", "endpoint": ["bs1", "in1"]},
        {"name": "out0", "direction": "out", "signal": "optical", "endpoint": ["bs2", "out0"]},
        {"name": "out1", "direction": "out", "signal": "optical", "endpoint": ["bs2", "out1"]},
    ]
    defn = SimpleNamespace(connections=conns, ports=ports, parameters=())

    # 参数缺失
    res, reason = _internal_topology(defn, {"bs1": {}, "ps": {"theta": 0.1}, "bs2": {"theta": 0.5}})
    assert res is None and reason == "invalid_parameter"

    # 分束器非零相位
    res, reason = _internal_topology(
        defn,
        {"bs1": {"theta": 0.5, "phi": 0.3}, "ps": {"theta": 0.1}, "bs2": {"theta": 0.5}},
    )
    assert res is None and reason == "unsupported_beamsplitter_phase"

    # theta1 != theta2 且 theta2 != pi/4
    res, reason = _internal_topology(
        defn,
        {"bs1": {"theta": 0.3}, "ps": {"theta": 0.1}, "bs2": {"theta": 0.6}},
    )
    assert res is None and reason == "unsupported_second_beamsplitter"

    # mach_zehnder (theta1 == theta2 == pi/4)
    res_mz1, reason = _internal_topology(
        defn,
        {"bs1": {"theta": math.pi / 4}, "ps": {"theta": 0.2}, "bs2": {"theta": math.pi / 4}},
    )
    assert reason is None and res_mz1 is not None and res_mz1["variant"] == "mach_zehnder"

    # mz (theta1 == theta2 != pi/4)
    res_mz2, reason = _internal_topology(
        defn,
        {"bs1": {"theta": 0.3}, "ps": {"theta": 0.2}, "bs2": {"theta": 0.3}},
    )
    assert reason is None and res_mz2 is not None and res_mz2["variant"] == "mz"

    # mach_zehnder (theta2 == pi/4, theta1 != pi/4)
    res_mz3, reason = _internal_topology(
        defn,
        {"bs1": {"theta": 0.3}, "ps": {"theta": 0.2}, "bs2": {"theta": math.pi / 4}},
    )
    assert reason is None and res_mz3 is not None and res_mz3["variant"] == "mach_zehnder"

    # 同名 binding 区分 mz
    defn_bound = SimpleNamespace(
        connections=conns,
        ports=ports,
        parameters=(
            {"name": "t_shared", "target": {"path": ["bs1"], "field": "theta"}},
            {"name": "t_shared", "target": {"path": ["bs2"], "field": "theta"}},
        ),
    )
    res_b, reason = _internal_topology(
        defn_bound,
        {"bs1": {"theta": math.pi / 4}, "ps": {"theta": 0.2}, "bs2": {"theta": math.pi / 4}},
    )
    assert reason is None and res_b is not None and res_b["variant"] == "mz"


def test_make_window_event_validation_errors() -> None:
    ch = {
        "receiver_id": "hd1",
        "period_s": 40e-9,
        "unit": "V",
        "calibration": {"lo_on": True, "normalization_constant": 1.0},
    }
    win = {"name": "w1", "start_s": 0.0, "stop_s": 40e-9}

    with pytest.raises(WindowControlError) as exc:
        make_window_event(ch, {}, win, {"slot": -1})
    assert exc.value.code == "invalid_slot"

    with pytest.raises(WindowControlError) as exc:
        make_window_event(ch, {}, win, {})
    assert exc.value.code == "missing_slot"

    with pytest.raises(WindowControlError) as exc:
        make_window_event(ch, {}, {"name": "w1", "start_s": 10e-9, "stop_s": 5e-9}, {"slot": 0})
    assert exc.value.code in {"invalid_window", "invalid_value"}
