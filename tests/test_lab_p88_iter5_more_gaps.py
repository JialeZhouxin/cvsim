"""P8.8 iter5 gap tests for project_api and engineering_checkpoint."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from cvsim.lab.engineering_checkpoint import (
    decode_engineering_session_checkpoint,
    encode_engineering_session_checkpoint,
)
from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.project_api import _request_parts
from cvsim.tdm.checkpoint import CheckpointBundle, CheckpointError, _hash_json, _thaw_mapping

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _resign(meta: dict[str, Any], arrays: dict[str, bytes]) -> CheckpointBundle:
    raw = json.dumps(meta, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    canon = json.loads(raw.decode("utf-8"))
    return CheckpointBundle(meta=canon, arrays=dict(arrays), digest=_hash_json(canon))


def _eng_run_and_session() -> tuple[Any, Any]:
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
    return run, session


def test_project_api_request_parts_validation_matrix() -> None:
    _, _, _, _, eng, sg = _request_parts({"project": {}, "engineering": {}, "signal_graph": {}})
    assert eng is None and sg is None

    cases: list[tuple[Any, str]] = [
        ("bad", "invalid_request"),
        ({"project": {}, "extra": 1}, "invalid_request"),
        ({}, "invalid_request"),
        ({"project": {}, "settings": "bad"}, "invalid_settings"),
        ({"project": {}, "overrides": "bad"}, "invalid_override"),
        ({"project": {}, "model_choices": "bad"}, "invalid_model_choice"),
        ({"project": {}, "engineering": "bad"}, "invalid_engineering"),
        ({"project": {}, "signal_graph": "bad"}, "invalid_signal_graph"),
    ]
    for body, expected_code in cases:
        with pytest.raises(HTTPException) as exc:
            _request_parts(body)
        assert exc.value.status_code == 422
        assert exc.value.detail["code"] == expected_code


def test_decode_engineering_session_checkpoint_rejections() -> None:
    run, session = _eng_run_and_session()
    bundle = encode_engineering_session_checkpoint(session)
    base_meta = _thaw_mapping(bundle.meta)

    with pytest.raises(TypeError):
        decode_engineering_session_checkpoint("bad", run)  # type: ignore[arg-type]

    # Round-trip valid engineering session checkpoint preserves completed_slots.
    restored = decode_engineering_session_checkpoint(bundle, run)
    assert restored.completed_slots == session.completed_slots

    for field, val, expected_code in (
        ("schema", "other/v0", "unsupported_checkpoint_schema"),
        ("format_version", 999, "unsupported_checkpoint_version"),
        ("kind", "wrong_kind", "invalid_checkpoint"),
        ("session", None, "invalid_checkpoint"),
        ("engineering", None, "invalid_checkpoint"),
    ):
        mutated = copy.deepcopy(base_meta)
        mutated[field] = val
        with pytest.raises(CheckpointError) as exc:
            decode_engineering_session_checkpoint(_resign(mutated, bundle.arrays), run)
        assert exc.value.code == expected_code

    tampered = CheckpointBundle(meta=base_meta, arrays=bundle.arrays, digest="0" * 64)
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(tampered, run)
    assert exc.value.code == "checkpoint_bad_digest"

    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(bundle, run.prepared)
    assert exc.value.code == "incompatible_checkpoint"

    # Engineering metadata mismatches: config_fingerprint, design_id, signal_plan_fingerprint,
    # signal_graph_fingerprint and primary.
    bad_cfg = copy.deepcopy(base_meta)
    bad_cfg["engineering"]["config_fingerprint"] = "deadbeef"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(_resign(bad_cfg, bundle.arrays), run)
    assert exc.value.code == "incompatible_checkpoint"

    bad_design = copy.deepcopy(base_meta)
    bad_design["engineering"]["design_id"] = "other-design"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(_resign(bad_design, bundle.arrays), run)
    assert exc.value.code == "incompatible_checkpoint"

    bad_sp = copy.deepcopy(base_meta)
    bad_sp["signal_plan_fingerprint"] = "mismatch-sp"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(_resign(bad_sp, bundle.arrays), run)
    assert exc.value.code == "incompatible_checkpoint"

    bad_sg = copy.deepcopy(base_meta)
    bad_sg["signal_graph_fingerprint"] = "mismatch-sg"
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(_resign(bad_sg, bundle.arrays), run)
    assert exc.value.code == "incompatible_checkpoint"
