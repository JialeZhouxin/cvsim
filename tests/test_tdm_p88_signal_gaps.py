"""P8.8 C-group gap tests for cvsim.tdm.signal_graph and cvsim.tdm.signal_compiler."""

from __future__ import annotations

import pytest

from cvsim.tdm.signal_compiler import _find_cycle
from cvsim.tdm.signal_graph import (
    SignalGraphError,
    _validate_device_params,
    _validate_param_value,
    _validate_windows,
)


def test_signal_graph_windows_validation_matrix() -> None:
    period = 40e-9
    ok = _validate_windows(
        [{"start_s": 0.0, "stop_s": 20e-9, "integration": "midpoint"}],
        "dev.params.windows",
        instance="dev",
        period_s=period,
    )
    assert ok == [{"name": "w0", "start_s": 0.0, "stop_s": 20e-9, "integration": "midpoint"}]

    cases = [
        (None, "missing_field"),
        ([], "invalid_type"),
        (["not-a-map"], "invalid_type"),
        ([{"start_s": 0.0, "stop_s": 1e-9, "extra": 1}], "unsupported_field"),
        ([{"name": "", "start_s": 0.0, "stop_s": 1e-9}], "invalid_type"),
        (
            [
                {"name": "dup", "start_s": 0.0, "stop_s": 1e-9},
                {"name": "dup", "start_s": 1e-9, "stop_s": 2e-9},
            ],
            "duplicate_window",
        ),
        ([{"name": "neg", "start_s": -1e-9, "stop_s": 1e-9}], "negative_delay"),
        ([{"name": "rev", "start_s": 2e-9, "stop_s": 1e-9}], "invalid_value"),
        ([{"name": "over", "start_s": 0.0, "stop_s": 50e-9}], "invalid_value"),
        (
            [{"name": "bad_int", "start_s": 0.0, "stop_s": 1e-9, "integration": "simpson"}],
            "invalid_value",
        ),
    ]
    for raw, code in cases:
        with pytest.raises(SignalGraphError) as exc:
            _validate_windows(raw, "dev.params.windows", instance="dev", period_s=period)
        assert exc.value.code == code


def test_signal_graph_param_value_and_cross_field_device_validation() -> None:
    period = 40e-9
    # Valid scalar/list/bool/string types.
    assert (
        _validate_param_value(
            "r",
            0.5,
            {"type": "real", "domain": {"kind": "range", "min": 0.0, "max": 1.0}},
            location="d.r",
            instance="d",
            period_s=period,
        )
        == 0.5
    )
    assert (
        _validate_param_value(
            "b",
            True,
            {"type": "bool"},
            location="d.b",
            instance="d",
            period_s=period,
        )
        is True
    )
    assert (
        _validate_param_value(
            "s",
            "opt",
            {"type": "string", "domain": {"kind": "enum", "values": ["opt"]}},
            location="d.s",
            instance="d",
            period_s=period,
        )
        == "opt"
    )
    assert (
        _validate_param_value(
            "l",
            None,
            {"type": "real_list"},
            location="d.l",
            instance="d",
            period_s=period,
        )
        is None
    )
    assert _validate_param_value(
        "l",
        [1.0, 2.0],
        {"type": "real_list"},
        location="d.l",
        instance="d",
        period_s=period,
    ) == [1.0, 2.0]
    assert (
        _validate_param_value(
            "w",
            [{"name": "a", "start_s": 0.0, "stop_s": 1e-9}],
            {"type": "windows"},
            location="d.w",
            instance="d",
            period_s=period,
        )[0]["name"]
        == "a"
    )

    bad_params = [
        (
            "r",
            2.0,
            {"type": "real", "domain": {"kind": "range", "min": 0.0, "max": 1.0}},
            "invalid_value",
        ),
        ("r", 0.0, {"type": "real", "domain": {"kind": "positive"}}, "invalid_value"),
        ("r", -1.0, {"type": "real", "domain": {"kind": "nonnegative"}}, "negative_delay"),
        (
            "i",
            3,
            {"type": "integer", "domain": {"kind": "enum", "values": [1, 2]}},
            "invalid_value",
        ),
        ("i", 0, {"type": "integer", "domain": {"min": 1}}, "invalid_value"),
        ("i", 9, {"type": "integer", "domain": {"max": 5}}, "invalid_value"),
        ("b", "true", {"type": "bool"}, "invalid_type"),
        ("s", 123, {"type": "string"}, "invalid_type"),
        (
            "s",
            "bad",
            {"type": "string", "domain": {"kind": "enum", "values": ["a"]}},
            "invalid_value",
        ),
        ("l", "123", {"type": "real_list"}, "invalid_type"),
        ("x", 1, {"type": "unknown"}, "invalid_value"),
    ]
    for name, raw, spec, code in bad_params:
        with pytest.raises(SignalGraphError) as exc:
            _validate_param_value(
                name, raw, spec, location=f"d.{name}", instance="d", period_s=period
            )
        assert exc.value.code == code

    # Cross-field device param validation: adc, linear_filter, control_delay.
    assert _validate_device_params(
        "phase", None, {"theta": {"type": "real", "default": 0.0}}, device_id="p", period_s=period
    ) == {"theta": 0.0}
    for kind, raw, specs, code in (
        ("phase", "bad", {}, "invalid_type"),
        ("phase", {"extra": 1}, {}, "unsupported_field"),
        ("phase", {}, {"theta": {"type": "real", "required": True}}, "missing_field"),
        (
            "adc",
            {"vmin": 1.0, "vmax": 1.0, "bits": 2, "encoding": "synthetic_equal_width"},
            {
                "vmin": {"type": "real"},
                "vmax": {"type": "real"},
                "bits": {"type": "integer"},
                "encoding": {"type": "string"},
                "thresholds": {"type": "real_list"},
            },
            "invalid_value",
        ),
        (
            "adc",
            {
                "vmin": -1.0,
                "vmax": 1.0,
                "bits": 1,
                "encoding": "explicit_device_codebook",
                "thresholds": [0.0, 1.0],
            },
            {
                "vmin": {"type": "real"},
                "vmax": {"type": "real"},
                "bits": {"type": "integer"},
                "encoding": {"type": "string"},
                "thresholds": {"type": "real_list"},
            },
            "invalid_value",
        ),
        (
            "adc",
            {
                "vmin": -1.0,
                "vmax": 1.0,
                "bits": 1,
                "encoding": "explicit_device_codebook",
                "thresholds": [0.0, 0.5, 0.5],
            },
            {
                "vmin": {"type": "real"},
                "vmax": {"type": "real"},
                "bits": {"type": "integer"},
                "encoding": {"type": "string"},
                "thresholds": {"type": "real_list"},
            },
            "invalid_value",
        ),
        (
            "adc",
            {
                "vmin": -1.0,
                "vmax": 1.0,
                "bits": 1,
                "encoding": "synthetic_equal_width",
                "thresholds": [0.0, 1.0],
            },
            {
                "vmin": {"type": "real"},
                "vmax": {"type": "real"},
                "bits": {"type": "integer"},
                "encoding": {"type": "string"},
                "thresholds": {"type": "real_list"},
            },
            "invalid_value",
        ),
        (
            "linear_filter",
            {"model": "single_pole"},
            {
                "model": {"type": "string"},
                "fc_hz": {"type": "real"},
                "bandwidth_hz": {"type": "real"},
            },
            "missing_field",
        ),
        (
            "linear_filter",
            {"model": "fir"},
            {"model": {"type": "string"}, "fir_coeffs": {"type": "real_list"}},
            "missing_field",
        ),
        (
            "linear_filter",
            {"model": "delay_only", "delay_s": 0.0, "delay_slots": 0},
            {
                "model": {"type": "string"},
                "delay_s": {"type": "real"},
                "delay_slots": {"type": "integer"},
            },
            "invalid_value",
        ),
        (
            "control_delay",
            {"delay_slots": 0, "delay_s": 0.0},
            {"delay_slots": {"type": "integer"}, "delay_s": {"type": "real"}},
            "invalid_value",
        ),
    ):
        with pytest.raises(SignalGraphError) as exc:
            _validate_device_params(kind, raw, specs, device_id="d", period_s=period)
        assert exc.value.code == code


def test_signal_compiler_find_cycle_self_multi_and_acyclic() -> None:
    # Acyclic graph returns empty cycle.
    adj_ok = {
        "a": [("b", "e1", ("a", "out", "b", "in"))],
        "b": [("c", "e2", ("b", "out", "c", "in"))],
        "c": [],
    }
    assert _find_cycle(["a", "b", "c"], adj_ok) == ([], [], [])

    # Self loop detected immediately.
    adj_self = {"a": [("a", "self", ("a", "out", "a", "in"))]}
    path, labels, edges = _find_cycle(["a"], adj_self)
    assert path == ["a", "a"]
    assert labels == ["self"]
    assert len(edges) == 1

    # Indirect cycle reconstructed in exact traversal order.
    adj_cyc = {
        "entry": [("x", "e0", ("entry", "out", "x", "in"))],
        "x": [("y", "e1", ("x", "out", "y", "in"))],
        "y": [("z", "e2", ("y", "out", "z", "in"))],
        "z": [("x", "e3", ("z", "out", "x", "in"))],
    }
    path, labels, edges = _find_cycle(["entry", "x", "y", "z"], adj_cyc)
    assert path == ["x", "y", "z", "x"]
    assert labels == ["e1", "e2", "e3"]
    assert len(edges) == 3

    # Self-loop reached after a non-loop prefix exercises nested self-loop branch.
    adj_pref_self = {
        "entry": [("s", "e0", ("entry", "out", "s", "in"))],
        "s": [("s", "self", ("s", "out", "s", "in"))],
    }
    path, labels, edges = _find_cycle(["entry", "s"], adj_pref_self)
    assert path == ["s", "s"]
    assert labels == ["self"]
