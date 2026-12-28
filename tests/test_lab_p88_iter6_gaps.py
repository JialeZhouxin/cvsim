"""P8.8 iter6 gap tests for experiment_analysis normalize_windows and experiment_export."""

from __future__ import annotations

import pytest

from cvsim.lab.experiment_analysis import AnalysisError, normalize_windows
from cvsim.lab.experiment_export import _export_row
from cvsim.tdm.digitizer import WindowSpec


def test_experiment_analysis_normalize_windows_matrix() -> None:
    period = 40e-9
    ok = normalize_windows(
        [
            WindowSpec(start_s=0.0, stop_s=20e-9, name="spec_win"),
            {"label": "map_win", "start_s": 10e-9, "stop_s": 30e-9},
        ],
        period,
    )
    assert [w["name"] for w in ok] == ["spec_win", "map_win"]

    bad_cases: list[tuple[object, str]] = [
        (None, "invalid_windows"),
        ("bad", "invalid_windows"),
        ([], "invalid_windows"),
        (
            [{"name": f"w{i}", "start_s": 0.0, "stop_s": 1e-9} for i in range(65)],
            "too_many_windows",
        ),
        (
            [{"name": "fb", "start_s": 0.0, "stop_s": 1e-9, "triggers_control": True}],
            "control_requires_recompute",
        ),
        ([{"name": "unk", "start_s": 0.0, "stop_s": 1e-9, "extra": 1}], "invalid_window"),
        ([{"name": "b", "start_s": True, "stop_s": 1e-9}], "invalid_window"),
        ([{"name": "s", "start_s": "bad", "stop_s": 1e-9}], "invalid_window"),
        ([123], "invalid_windows"),
        ([{"name": "inf", "start_s": 0.0, "stop_s": float("inf")}], "invalid_window"),
        ([{"name": "rev", "start_s": 5e-9, "stop_s": 2e-9}], "invalid_window"),
        ([{"name": "", "start_s": 0.0, "stop_s": 1e-9}], "invalid_windows"),
        (
            [
                {"name": "dup", "start_s": 0.0, "stop_s": 1e-9},
                {"name": "dup", "start_s": 1e-9, "stop_s": 2e-9},
            ],
            "invalid_windows",
        ),
        (
            [{"name": "bad_int", "start_s": 0.0, "stop_s": 1e-9, "integration": "simpson"}],
            "invalid_window",
        ),
    ]
    for raw, code in bad_cases:
        with pytest.raises(AnalysisError) as exc:
            normalize_windows(raw, period)
        assert exc.value.code == code


def test_experiment_export_row_complex_nonfinite_and_window_values() -> None:
    base = {
        "commit_id": "c1",
        "row_index": 0,
        "order_index": 0,
        "setting": "default",
        "channel": "hd.out",
    }
    cx = _export_row({**base, "kind": "record", "payload": {"slot": 0, "value": 1.5 - 2.5j}})
    assert cx["value_type"] == "complex" and cx["value"] == {"re": 1.5, "im": -2.5}

    cx_bad = _export_row(
        {
            **base,
            "kind": "record",
            "payload": {
                "slot": 0,
                "value": {"re": "bad", "im": 0.0},
                "unit": "V",
                "instance": "hd",
            },
        }
    )
    assert cx_bad["valid"] is False and cx_bad["value"] is None

    non_num = _export_row(
        {
            **base,
            "kind": "record",
            "payload": {"slot": 0, "value": "oops", "unit": "V", "instance": "hd"},
        }
    )
    assert non_num["valid"] is False and non_num["reason"] == "non_finite"

    eng_inv = _export_row(
        {
            **base,
            "kind": "record",
            "payload": {"slot": 0, "value": 1.0, "unit": "V", "instance": "hd", "valid": False},
        }
    )
    assert eng_inv["valid"] is False and eng_inv["reason"] == "invalid"

    win_bad = _export_row(
        {
            **base,
            "kind": "window",
            "payload": {"slot": 0, "value": float("nan"), "valid": True, "unit": "voltage"},
        }
    )
    assert win_bad["value"] is None and win_bad["dimension"] == "voltage"
