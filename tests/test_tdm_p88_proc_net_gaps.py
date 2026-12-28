"""P8.8 D-group gap tests for processes, network_io and network_jobs helpers."""

from __future__ import annotations

import json

import pytest

from cvsim.lab.network_jobs import _decode_cursor, _finite_mean_covariance
from cvsim.tdm.network_io import NetworkDesignError, _parse_bases
from cvsim.tdm.processes import PROCESS_SCHEMA, ProcessError, validate_process_spec


def test_processes_validate_spec_matrix_and_common_mode_cancellation() -> None:
    # Mapping form of processes + common-mode lo/signal term cancellation.
    spec = validate_process_spec(
        {
            "schema": PROCESS_SCHEMA,
            "processes": {
                "p_common": {"kind": "fixed", "domain": "environment", "value": 0.1},
                "p_sig": {"kind": "fixed", "domain": "environment", "value": 0.2},
            },
            "bindings": [
                {
                    "param": "phi",
                    "instances": ["hd1"],
                    "lo_process": "p_common",
                    "signal_process": "p_common",
                    "signal_phase_applied": False,
                },
                {
                    "param": "phi",
                    "instance": "hd2",
                    "terms": [{"process": "p_sig", "weight": 0.5}],
                },
            ],
            "branch_policy": "paired",
            "branch_tag": "tag-a",
            "seed": 3,
            "repeat": 1,
        }
    )
    assert spec["bindings"][0]["terms"] == []  # exact common-mode cancellation
    assert spec["bindings"][1]["terms"] == [{"process": "p_sig", "weight": 0.5}]

    base_proc = [{"id": "p1", "kind": "fixed", "domain": "environment", "value": 0.1}]
    cases = [
        ("bad", "invalid_process"),
        ({"unknown": 1}, "invalid_process"),
        ({"schema": "other/v0"}, "unsupported_process_schema"),
        ({"algorithm": "other_alg"}, "unsupported_process_algorithm"),
        ({"processes": "bad"}, "invalid_process"),
        ({"processes": base_proc + base_proc}, "duplicate_process"),
        ({"processes": base_proc, "bindings": "bad"}, "invalid_process"),
        ({"processes": base_proc, "bindings": ["bad"]}, "invalid_process"),
        ({"processes": base_proc, "bindings": [{"param": "phi", "bad": 1}]}, "invalid_process"),
        ({"processes": base_proc, "bindings": [{}]}, "invalid_process"),
        (
            {"processes": base_proc, "bindings": [{"param": "phi", "instances": "hd"}]},
            "invalid_process",
        ),
        (
            {"processes": base_proc, "bindings": [{"param": "phi", "instance": ""}]},
            "invalid_process",
        ),
        (
            {"processes": base_proc, "bindings": [{"param": "phi", "terms": "bad"}]},
            "invalid_process",
        ),
        (
            {"processes": base_proc, "bindings": [{"param": "phi", "terms": ["bad"]}]},
            "invalid_process",
        ),
        (
            {
                "processes": base_proc,
                "bindings": [{"param": "phi", "terms": [{"process": "ghost"}]}],
            },
            "unknown_process",
        ),
        (
            {"processes": base_proc, "bindings": [{"param": "phi", "lo_process": "ghost"}]},
            "unknown_process",
        ),
        (
            {"processes": base_proc, "bindings": [{"param": "phi", "event_kind": ""}]},
            "invalid_process",
        ),
        ({"branch_policy": "mystery"}, "invalid_process"),
        ({"branch_tag": ""}, "invalid_process"),
        ({"seed": True}, "invalid_process"),
        ({"repeat": -1}, "invalid_process"),
    ]
    for raw, code in cases:
        with pytest.raises(ProcessError) as exc:
            validate_process_spec(raw)
        assert exc.value.code == code


def test_network_io_parse_bases_matrix() -> None:
    default = _parse_bases(None)
    assert default[0]["kind"] == "discrete"
    ok = _parse_bases([{"name": "b1", "period_s": 40e-9}])
    assert ok[0]["period_s"] == pytest.approx(40e-9)

    cases = [
        ("not-a-list", "invalid_field"),
        ([], "missing_basis"),
        ([{"name": "a"}, {"name": "a"}], "duplicate_basis"),
        ([{"name": "a", "kind": "continuous"}], "unsupported_basis_kind"),
        ([{"name": "a", "orthogonal": False}], "non_orthogonal_basis"),
        ([{"name": "a", "windows": []}], "invalid_window"),
        ([{"name": "a", "windows": [[0]]}], "invalid_window"),
        ([{"name": "a", "windows": [[2, 1]]}], "invalid_window"),
        ([{"name": "a", "windows": [[0, 2]]}], "unsupported_time_window"),
        ([{"name": "a", "period_s": -1.0}], "invalid_parameter_value"),
    ]
    for raw, code in cases:
        with pytest.raises(NetworkDesignError) as exc:
            _parse_bases(raw)
        assert exc.value.code == code


def test_network_jobs_cursor_and_finite_mean_covariance() -> None:
    assert _finite_mean_covariance([1.0, 2.0], [[1.0, 0.0], [0.0, 1.0]]) is True
    assert _finite_mean_covariance([float("nan"), 0.0], [[1.0, 0.0], [0.0, 1.0]]) is False
    assert _finite_mean_covariance([0.0, 0.0], [[1.0, float("inf")], [0.0, 1.0]]) is False
    assert _finite_mean_covariance("bad", [[1.0]]) is False

    assert _decode_cursor(json.dumps([1, 5]), with_query=True) == (1, 5)
    assert _decode_cursor(json.dumps([1, 2, 3]), with_query=False) == (1, 2, 3)
    for bad, wq in (
        ("not-json", True),
        (json.dumps([1]), True),
        (json.dumps([True, 1]), True),
        (json.dumps([1, True]), True),
        (json.dumps([1, "x", 3]), False),
    ):
        with pytest.raises(ValueError):
            _decode_cursor(bad, with_query=wq)
