"""P8.8 iter18: 覆盖 bosonic/measure.py PNR 生成函数边界校验与
tdm/machine.py 快照/实现/解析分支。"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.bosonic import BosonicState
from cvsim.bosonic.measure import (
    _pnr_component_log_generating,
    _pnr_component_log_grid,
    _pnr_generating,
    _pnr_joint_generating,
    _pnr_mode_seq,
)
from cvsim.gaussian import GaussianState
from cvsim.tdm.machine import (
    MachineError,
    _design_from_snapshot,
    machine_parameter_overrides,
    realize_machine,
    resolve_parameters,
)
from cvsim.tdm.network_io import parse_design


def test_pnr_component_log_generating_and_grid_errors() -> None:
    # hbar=1 约定下真空协方差为 V = 0.5 * I_2；t=1 时 G(1) = sum p_n = 1 => log G(1) = 0
    V_ok = 0.5 * np.eye(2)
    A_ok = 2.0 * np.eye(2)
    r_ok = np.zeros(2)
    val1 = _pnr_component_log_generating(V_ok, r_ok, 1.0)
    assert abs(val1) < 1e-12
    # t=0 时 G(0) = p_0(vacuum) = 1
    assert abs(_pnr_component_log_generating(V_ok, r_ok, 0.0)) < 1e-12

    with pytest.raises(ValueError, match="shape"):
        _pnr_component_log_generating(np.eye(3), r_ok, 0.0)
    with pytest.raises(ValueError, match="non-finite"):
        _pnr_component_log_generating(np.array([[np.nan, 0.0], [0.0, 1.0]]), r_ok, 0.0)
    with pytest.raises(ValueError, match="positive-definite"):
        _pnr_component_log_generating(np.zeros((2, 2)), r_ok, 0.0)
    with pytest.raises(ValueError, match="not representable"):
        _pnr_component_log_generating(V_ok, r_ok, -1.0)

    # _pnr_component_log_grid 正常 + 错误分支（A = V^-1 = 2 * I_2）
    flat_ok = np.array([[1.0], [0.5j]], dtype=complex)
    grid_out = _pnr_component_log_grid(A_ok, r_ok, flat_ok)
    assert grid_out.shape == (2,)
    assert abs(grid_out[0]) < 1e-12

    with pytest.raises(ValueError, match="even-dimensional"):
        _pnr_component_log_grid(np.eye(3), np.zeros(3), np.zeros((1, 1)))
    with pytest.raises(ValueError, match="mismatch"):
        _pnr_component_log_grid(V_ok, np.zeros(4), flat_ok)
    with pytest.raises(ValueError, match="flat grid shape mismatch"):
        _pnr_component_log_grid(V_ok, r_ok, np.zeros((2, 2)))
    with pytest.raises(ValueError, match="non-finite"):
        _pnr_component_log_grid(V_ok, r_ok, np.array([[np.inf]]))
    with pytest.raises(ValueError, match="positive-definite"):
        _pnr_component_log_grid(-np.eye(2), r_ok, flat_ok)
    with pytest.raises(ValueError, match="not representable"):
        _pnr_component_log_grid(V_ok, r_ok, np.array([[-1.0]]))


def test_pnr_mode_seq_and_generating_paths() -> None:
    vac1 = BosonicState.from_gaussian(GaussianState.vacuum(1))
    assert _pnr_mode_seq(vac1, (0,)) == (0,)
    with pytest.raises(TypeError):
        _pnr_mode_seq(vac1, True)
    with pytest.raises(TypeError):
        _pnr_mode_seq(vac1, (0.0,))
    with pytest.raises(ValueError):
        _pnr_mode_seq(vac1, ())
    with pytest.raises(IndexError):
        _pnr_mode_seq(vac1, (1,))

    vac2 = BosonicState.from_gaussian(GaussianState.vacuum(2))
    with pytest.raises(ValueError, match="duplicate"):
        _pnr_mode_seq(vac2, (0, 0))

    coh = BosonicState.from_gaussian(GaussianState.coherent(0.2))
    # G(0) = exp(-|alpha|^2), G(1) = 1
    gen = _pnr_generating(coh, 0, np.array([0.0, 1.0], dtype=complex))
    assert gen.shape == (2,)
    assert abs(gen[0] - np.exp(-0.04)) < 1e-10
    assert abs(gen[1] - 1.0) < 1e-10

    # joint generating：正常 2 模
    ts_grid = np.zeros((2, 2, 2), dtype=complex)
    jgen = _pnr_joint_generating(vac2, (0, 1), ts_grid)
    assert jgen.shape == (2, 2)
    assert np.allclose(jgen, 1.0)

    # 极大位移 + t=0 => log G(0) = -|alpha|^2 下溢到 0（走 _LOG_MIN 分支）
    huge = BosonicState.from_gaussian(GaussianState.coherent(100.0))
    gen_tiny = _pnr_generating(huge, 0, np.array([0.0 + 0.0j], dtype=complex))
    assert gen_tiny[0] == 0.0

    # 负 t 超越单位圆使复数中心极大处触发上溢或非法
    with pytest.raises(ValueError):
        _pnr_generating(huge, 0, np.array([-1.0 + 0.0j], dtype=complex))

    # 全零权重分量 => _pnr_joint_generating 抛错
    comp_cls = type(vac1.components[0])
    zero_state = BosonicState(
        components=[comp_cls(w=0.0, V=0.5 * np.eye(2), rbar=np.zeros(2))],
    )
    with pytest.raises(ValueError, match="no components"):
        _pnr_joint_generating(zero_state, (0,), np.zeros((1, 1), dtype=complex))
    # _pnr_generating 在全零权重下直接跳过返回 0
    assert _pnr_generating(zero_state, 0, np.array([0.0]))[0] == 0.0


def _minimal_v1_design() -> dict:
    return {
        "schema": "optical_network_v1",
        "design_id": "m_test",
        "network": {
            "clock_period_s": 40e-9,
            "bases": [{"name": "discrete_orthogonal", "kind": "discrete"}],
            "instances": [
                {
                    "id": "s1",
                    "kind": "coherent",
                    "basis": "discrete_orthogonal",
                    "params": {"alpha": [0.2, 0.0]},
                }
            ],
            "connections": [],
        },
    }


def test_machine_design_realize_and_resolve_branches() -> None:
    raw_v1 = _minimal_v1_design()
    d = parse_design(raw_v1)
    assert _design_from_snapshot(d) is d
    assert _design_from_snapshot(raw_v1).design_id == "m_test"
    with pytest.raises(MachineError) as exc:
        _design_from_snapshot(12345)
    assert exc.value.code == "invalid_design"

    for kwargs, spec, code in (
        ({"master_seed": True}, {}, "invalid_argument"),
        ({"machine_index": -1}, {}, "invalid_argument"),
        ({}, {"bogus": 1}, "invalid_spec"),
        ({}, {"machine_id": ""}, "invalid_spec"),
        ({}, {"version": 0}, "invalid_spec"),
        ({}, {"random_algorithm": "old"}, "unsupported_random_algorithm"),
        ({}, {"calibration_version": ""}, "invalid_spec"),
        ({}, {"calibrations": []}, "invalid_calibration"),
        ({}, {"parameters": []}, "invalid_parameters"),
        ({}, {"distributions": []}, "invalid_distribution"),
    ):
        with pytest.raises(MachineError) as exc:
            realize_machine(raw_v1, spec, **kwargs)
        assert exc.value.code == code

    # 正常实现（含 complex override 与标量 offset）
    snap = realize_machine(
        raw_v1,
        {"parameters": {"s1.alpha": {"value": [0.5, 0.1]}}},
        master_seed=7,
        machine_index=1,
    )
    overrides = machine_parameter_overrides(snap, {"overrides": {"s1.alpha": [0.3, -0.2]}})
    assert overrides["s1"]["alpha"] == [0.3, -0.2]

    with pytest.raises(TypeError):
        resolve_parameters("not-a-snap")  # type: ignore[arg-type]
    with pytest.raises(MachineError) as exc:
        resolve_parameters(snap, {"overrides": "bad"})
    assert exc.value.code == "invalid_setting"
    with pytest.raises(MachineError) as exc:
        resolve_parameters(snap, {"overrides": {"nope.x": 1.0}})
    assert exc.value.code == "unknown_parameter"
