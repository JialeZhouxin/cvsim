"""P8.8 iter4 gap tests for experiment_compat, scan and fock_backend."""

from __future__ import annotations

import pytest

from cvsim.bosonic.state import BosonicState
from cvsim.lab.experiment_compat import assess_report_compatibility
from cvsim.lab.ir import CircuitV0Error, load_circuit
from cvsim.lab.scan import _bosonic_reduce_to_mode, _fidelity_target, fidelity_sweep


def test_experiment_compat_reason_matrix() -> None:
    report = {
        "source": {"setting": "s1", "repeat": 0},
        "recompute": {
            "new_experiment_id": "exp-new",
            "optical_records": [],
            "delivered_windows": [],
        },
        "rows": [
            {
                "setting": "s2",
                "repeat": 1,
                "source": {"new_experiment_id": "exp-other"},
                "windows": [
                    {"name": "w0", "original_reason": "ambiguous_window_source"},
                    "skip-non-map",
                ],
            },
            {"setting": None, "repeat": "bad", "windows": "not-list"},
            "skip-non-map",
        ],
    }
    res = assess_report_compatibility(report)
    codes = {r["code"] for r in res["reasons"]}
    assert "ambiguous_window_source" in codes
    assert "empty_report_trace" in codes
    assert "source_conflict" in codes
    assert "ambiguous_setting_source" in codes
    assert "ambiguous_repeat_source" in codes
    assert "row_source_missing" in codes

    # Missing top-level source setting/repeat also reported cleanly.
    res2 = assess_report_compatibility({"source": {}, "rows": []})
    codes2 = {r["code"] for r in res2["reasons"]}
    assert {"source_setting_missing", "source_repeat_missing"} <= codes2

    # Clean report passes compatibility check without issues.
    ok = assess_report_compatibility(
        {
            "source": {"setting": "s1", "repeat": 0},
            "recompute": {"optical_records": [{"slot": 0}]},
            "rows": [{"setting": "s1", "repeat": 0, "windows": []}],
        }
    )
    assert ok["needs_recompute"] is False
    assert ok["reasons"] == []


def test_lab_scan_fidelity_helpers_and_validation() -> None:
    assert _fidelity_target({"state": "gkp0"}, 0).nmode == 1
    assert _fidelity_target({"state": "gkp1"}, 0).nmode == 1
    with pytest.raises(CircuitV0Error, match="unknown state source"):
        _fidelity_target({"state": "cat"}, 0)

    two = BosonicState.vacuum(nmode=2)
    assert _bosonic_reduce_to_mode(two, 1).nmode == 1
    assert _bosonic_reduce_to_mode(BosonicState.vacuum(nmode=1), 0).nmode == 1

    circuit = load_circuit(
        {
            "schema": "circuit_v1",
            "backend": "bosonic",
            "nmode": 1,
            "ops": [{"id": "d1", "op": "displace", "modes": [0], "params": {"alpha": 0.1}}],
            "initial": ["gkp0"],
        }
    )
    base_sweep = {
        "node_id": "d1",
        "param": "alpha",
        "min": 0.0,
        "max": 0.5,
        "n": 2,
        "target": {"state": "gkp0", "mode": 0},
    }
    cases = [
        ({**base_sweep, "min": float("nan")}, 0, 1, "finite"),
        ({**base_sweep, "min": 0.5, "max": 0.5}, 0, 1, "min must be < max"),
        ({**base_sweep, "n": True}, 0, 1, "sweep.n"),
        (base_sweep, 0, 0, "rounds"),
        (base_sweep, -1, 1, "seed"),
        ({**base_sweep, "target": "bad"}, 0, 1, "sweep.target"),
        ({**base_sweep, "target": {"state": "gkp0", "mode": -1}}, 0, 1, "target.mode"),
        ({**base_sweep, "node_id": "missing"}, 0, 1, "unknown node_id"),
    ]
    for sweep, seed, rounds, match in cases:
        with pytest.raises(CircuitV0Error, match=match):
            fidelity_sweep(circuit, sweep, seed=seed, rounds=rounds)
