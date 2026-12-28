"""P8.8 iter6 gap tests for temporal_modes, project_io _parse_ports, checkpoint and processes."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import advance, open_session
from cvsim.tdm.checkpoint import (
    CheckpointBundle,
    CheckpointError,
    _hash_json,
    _thaw_mapping,
    decode_engineering_checkpoint,
    encode_engineering_checkpoint,
)
from cvsim.tdm.processes import ProcessError, _parse_process
from cvsim.tdm.project_io import ProjectDesignError, _parse_ports
from cvsim.tdm.temporal_modes import TemporalModeError, orthogonalize

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def test_temporal_modes_orthogonalize_validation_matrix() -> None:
    f = np.array([[1.0, 1.0], [1.0, -1.0]])
    w = np.array([0.5, 0.5])
    basis = orthogonalize(f, w)
    assert basis.rank == 2

    bad_cases = [
        (np.array([1.0, 2.0]), w, "2-D"),
        (np.array([[1.0 + 1j, 0.0]]), w, "complex"),
        (np.array([[float("nan"), 1.0]]), w, "non-finite"),
        (f, np.array([1.0]), "1-D"),
        (f, np.array([0.5, float("inf")]), "non-finite"),
        (f, np.array([0.5, 0.0]), "positive"),
        (np.zeros((0, 2)), w, "at least one"),
        (np.zeros((1, 2)), w, "zero"),
    ]
    for arr, wt, match in bad_cases:
        with pytest.raises(TemporalModeError, match=match):
            orthogonalize(arr, wt)
    with pytest.raises(TemporalModeError, match="rcond"):
        orthogonalize(f, w, rcond=0.0)
    with pytest.raises(TemporalModeError, match="max_condition"):
        orthogonalize(f, w, max_condition=0.5)
    # Slightly perturbed collinear rows trigger max_condition rejection.
    ill = np.array([[1.0, 1.0], [1.0, 1.0 + 1e-4]])
    with pytest.raises(TemporalModeError, match="ill-conditioned"):
        orthogonalize(ill, w, rcond=1e-12, max_condition=10.0)


def test_project_io_parse_ports_validation_matrix() -> None:
    instances = {
        "ph": {"id": "ph", "kind": "phase", "basis": "discrete_orthogonal"},
    }
    bases = {"discrete_orthogonal"}
    assert _parse_ports(None, "ports", instances, {}, bases) == ()

    base_port: dict[str, Any] = {
        "name": "p0",
        "direction": "in",
        "signal": "optical",
        "basis": "discrete_orthogonal",
        "unit": "raw",
        "endpoint": ["ph", "in"],
        "capacity": 1,
        "time_reference": {"clock": "network", "offset_slots": 0},
    }
    ok = _parse_ports([base_port], "ports", instances, {}, bases)
    assert len(ok) == 1

    cases: list[tuple[Any, str]] = [
        ("bad", "invalid_field"),
        ([{**base_port, "name": "p0"}, {**base_port, "name": "p0"}], "duplicate_port"),
        ([{**base_port, "direction": "inout"}], "invalid_field"),
        ([{**base_port, "signal": "quantum"}], "invalid_field"),
        ([{**base_port, "basis": "unknown"}], "undeclared_basis"),
        ([{**base_port, "signal": "classical", "basis": "discrete_orthogonal"}], "invalid_field"),
        ([{**base_port, "unit": ""}], "invalid_field"),
        ([{**base_port, "endpoint": ["ph"]}], "invalid_field"),
        ([{**base_port, "endpoint": ["ghost", "in"]}], "unknown_port_endpoint"),
        ([{**base_port, "endpoint": ["ph", "out"]}], "unknown_port_endpoint"),
        ([{**base_port, "signal": "classical", "basis": None}], "signal_type_mismatch"),
        ([{**base_port, "capacity": True}], "invalid_field"),
        ([{**base_port, "capacity": 2}], "unsupported_port_capacity"),
    ]
    for raw, code in cases:
        with pytest.raises(ProjectDesignError) as exc:
            _parse_ports(raw, "ports", instances, {}, bases)
        assert exc.value.code == code


def test_processes_parse_process_validation_matrix() -> None:
    ok_traj = _parse_process({"id": "tr", "kind": "trajectory", "trajectory": [0.1, 0.2]})
    assert ok_traj["trajectory"] == [0.1, 0.2]
    ok_ar1 = _parse_process({"id": "ar", "kind": "ar1", "sigma": 0.1, "a": 0.5})
    assert ok_ar1["a"] == 0.5

    cases: list[tuple[Any, str]] = [
        ("bad", "invalid_process"),
        ({"id": "p", "extra": 1}, "invalid_process"),
        ({"id": ""}, "invalid_process"),
        ({"id": "p", "kind": "levy"}, "invalid_process"),
        ({"id": "p", "domain": "alien"}, "invalid_process_domain"),
        ({"id": "p", "kind": "trajectory", "trajectory": "bad"}, "invalid_process"),
        ({"id": "p", "kind": "trajectory", "trajectory": []}, "invalid_process"),
        ({"id": "p", "kind": "independent", "sigma": -0.1}, "invalid_process"),
        ({"id": "p", "kind": "ar1", "a": 1.0}, "invalid_process"),
    ]
    for raw, code in cases:
        with pytest.raises(ProcessError) as exc:
            _parse_process(raw)
        assert exc.value.code == code


def test_decode_engineering_checkpoint_validation_matrix() -> None:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 3,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    run = prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])
    session = advance(open_session(run), unit="slot").session
    bundle = encode_engineering_checkpoint(
        session.engineering_state.state,
        config_fingerprint=run.engineering_fingerprint,
        design_id=run.prepared.design_id,
        plan_version="engineering_run_v1",
        grid_dt=1e-9,
    )
    meta = _thaw_mapping(bundle.meta)

    def resign(m: dict[str, Any]) -> CheckpointBundle:
        raw = json.dumps(m, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        canon = json.loads(raw.decode("utf-8"))
        return CheckpointBundle(meta=canon, arrays=dict(bundle.arrays), digest=_hash_json(canon))

    decoded = decode_engineering_checkpoint(
        bundle,
        expected_config_fingerprint=run.engineering_fingerprint,
        expected_design_id=run.prepared.design_id,
        expected_plan_version="engineering_run_v1",
    )
    assert decoded["design_id"] == run.prepared.design_id

    for mutated, code in (
        ({**meta, "schema": "other/v0"}, "unsupported_checkpoint_schema"),
        ({**meta, "format_version": 999}, "unsupported_checkpoint_version"),
        ({**meta, "kind": "wrong"}, "invalid_checkpoint"),
        ({**meta, "state": None}, "invalid_checkpoint"),
    ):
        with pytest.raises(CheckpointError) as exc:
            decode_engineering_checkpoint(resign(mutated))
        assert exc.value.code == code

    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint("not-a-bundle")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_checkpoint"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(
            CheckpointBundle(meta=meta, arrays=bundle.arrays, digest="0" * 64)
        )
    assert exc.value.code == "checkpoint_bad_digest"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(bundle, expected_config_fingerprint="wrong")
    assert exc.value.code == "incompatible_checkpoint"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(bundle, expected_design_id="wrong")
    assert exc.value.code == "incompatible_checkpoint"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(bundle, expected_plan_version="wrong")
    assert exc.value.code == "incompatible_checkpoint"

    # Negative slot and time reversal checks.
    bad_slot = copy.deepcopy(meta)
    bad_slot["state"]["slot"] = -1
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(resign(bad_slot))
    assert exc.value.code == "invalid_checkpoint"

    bad_rev = copy.deepcopy(meta)
    bad_rev["state"]["slot"] = 2
    bad_rev["state"]["time_s"] = 0.0
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(resign(bad_rev))
    assert exc.value.code == "invalid_checkpoint"
