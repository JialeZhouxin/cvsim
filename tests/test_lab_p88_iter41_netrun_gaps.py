"""P8.8 iter41: 覆盖 network_run._build_setting 理论统计校验分支。"""

from __future__ import annotations

import pytest

from cvsim.lab.network_run import NetworkRunError, _build_setting
from cvsim.tdm.network_io import parse_design


def _settings(mode: str = "theory") -> dict:
    return {
        "mode": mode,
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "full",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }


def test_build_setting_theory_rejections() -> None:
    # heterodyne 被拒绝
    het_design = parse_design(
        {
            "schema": "optical_network_v1",
            "design_id": "het_th",
            "network": {
                "clock_period_s": 40e-9,
                "bases": [{"name": "discrete_orthogonal", "kind": "discrete"}],
                "instances": [
                    {"id": "s1", "kind": "vacuum", "basis": "discrete_orthogonal", "params": {}},
                    {
                        "id": "hd1",
                        "kind": "heterodyne",
                        "basis": "discrete_orthogonal",
                        "params": {},
                    },
                ],
                "connections": [{"id": "c1", "source": ["s1", "out"], "target": ["hd1", "in"]}],
            },
        }
    )
    with pytest.raises(NetworkRunError) as exc:
        _build_setting(
            het_design,
            het_design,
            "default",
            _settings("theory"),
            roles=None,
            readout_offset=0,
            mode="theory",
        )
    assert exc.value.code == "invalid_observations"

    # 无目标查询被拒绝
    no_obs = parse_design(
        {
            "schema": "optical_network_v1",
            "design_id": "no_obs",
            "network": {
                "clock_period_s": 40e-9,
                "bases": [{"name": "discrete_orthogonal", "kind": "discrete"}],
                "instances": [
                    {"id": "s1", "kind": "vacuum", "basis": "discrete_orthogonal", "params": {}},
                    {
                        "id": "h1",
                        "kind": "homodyne",
                        "basis": "discrete_orthogonal",
                        "params": {"phi": 0.0},
                    },
                ],
                "connections": [{"id": "c1", "source": ["s1", "out"], "target": ["h1", "in"]}],
            },
        }
    )
    with pytest.raises(NetworkRunError) as exc:
        _build_setting(
            no_obs,
            no_obs,
            "default",
            _settings("theory"),
            roles=None,
            readout_offset=0,
            mode="theory",
        )
    assert exc.value.code == "invalid_observations"

    # feedforward 被拒绝
    ff_design = parse_design(
        {
            "schema": "optical_network_v1",
            "design_id": "ff_th",
            "network": {
                "clock_period_s": 40e-9,
                "bases": [{"name": "discrete_orthogonal", "kind": "discrete"}],
                "instances": [
                    {"id": "s1", "kind": "vacuum", "basis": "discrete_orthogonal", "params": {}},
                    {
                        "id": "pm1",
                        "kind": "phase",
                        "basis": "discrete_orthogonal",
                        "params": {
                            "theta": {
                                "$readout": {
                                    "instance": "h1",
                                    "port": "out",
                                    "gain": 1.0,
                                    "offset": 0.0,
                                    "visible_after": 0,
                                    "control_delay": 1,
                                    "initial": 0.0,
                                }
                            }
                        },
                    },
                    {
                        "id": "h1",
                        "kind": "homodyne",
                        "basis": "discrete_orthogonal",
                        "params": {"phi": 0.0},
                    },
                ],
                "connections": [
                    {"id": "c1", "source": ["s1", "out"], "target": ["pm1", "in"]},
                    {"id": "c2", "source": ["pm1", "out"], "target": ["h1", "in"]},
                ],
            },
        }
    )
    with pytest.raises(NetworkRunError) as exc:
        _build_setting(
            ff_design,
            ff_design,
            "default",
            _settings("theory"),
            roles=None,
            readout_offset=0,
            mode="theory",
        )
    assert exc.value.code == "invalid_observations"
