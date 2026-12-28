"""P8.8 iter4 gap tests for engineering_run and experiment_recompute validation paths."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cvsim.lab.engineering_run import (
    EngineeringLabError,
    prepare_engineering_run,
    rebuild_engineering_run,
    reextract_window_rows,
)
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    _effective_filter_tail_samples,
    _windows_from_change,
)
from cvsim.tdm.engineering import EngineeringError

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _eng_run() -> Any:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])


def test_recompute_filter_tail_and_windows_from_change() -> None:
    assert _effective_filter_tail_samples(None) == 0
    assert _effective_filter_tail_samples(SimpleNamespace(kind="identity")) == 0
    assert _effective_filter_tail_samples(SimpleNamespace(kind="fir", tail_samples=5)) == 5
    assert _effective_filter_tail_samples(SimpleNamespace(kind="single_pole", pole=0.0)) == 0
    assert _effective_filter_tail_samples(SimpleNamespace(kind="single_pole", pole=1.0)) is None
    assert _effective_filter_tail_samples(SimpleNamespace(kind="single_pole", pole=1e-13)) == 1
    assert _effective_filter_tail_samples(SimpleNamespace(kind="single_pole", pole=0.5)) == 40
    assert _effective_filter_tail_samples(SimpleNamespace(kind="other")) is None

    assert _windows_from_change({"kind": "window"}) is None
    assert _windows_from_change({"window": {"name": "w1", "start_s": 0.0, "stop_s": 1e-9}}) == [
        {"name": "w1", "start_s": 0.0, "stop_s": 1e-9}
    ]
    assert _windows_from_change({"window_name": "wn", "start_s": 0.0, "stop_s": 2e-9}) == [
        {"name": "wn", "start_s": 0.0, "stop_s": 2e-9, "integration": "rectangular"}
    ]

    for bad, code in (
        ({"windows": "not-list"}, "invalid_change"),
        ({"windows": ["bad"]}, "invalid_window"),
        ({"windows": [{}]}, "invalid_window"),
        ({"window": {"name": ""}}, "invalid_window"),
    ):
        with pytest.raises(RecomputeError) as exc:
            _windows_from_change(bad)
        assert exc.value.code == code


def test_reextract_window_rows_rejects_corrupted_blocks() -> None:
    run = _eng_run()
    cid = next(iter(run.channels))

    valid_samples = {
        "times_s": [0.0, 10e-9, 20e-9, 30e-9],
        "reconstructed_v": [0.1, 0.2, 0.3, 0.4],
    }
    rows = reextract_window_rows(
        run,
        {"detector": cid, "slot": 0, "samples": valid_samples},
        windows=[{"name": "full", "start_s": 0.0, "stop_s": PERIOD}],
    )
    assert len(rows) == 1
    assert rows[0]["name"] == "full"

    cases = [
        ("not-a-map", "invalid_stored_block"),
        ({"detector": "ghost", "slot": 0, "samples": valid_samples}, "unknown_channel"),
        ({"detector": cid, "slot": 0}, "missing_samples"),
        (
            {"detector": cid, "slot": 0, "samples": {"times_s": ["bad"], "reconstructed_v": [0.0]}},
            "invalid_samples",
        ),
        (
            {
                "detector": cid,
                "slot": 0,
                "samples": {"times_s": [float("nan")], "reconstructed_v": [0.0]},
            },
            "invalid_samples",
        ),
        (
            {
                "detector": cid,
                "slot": 0,
                "samples": {"times_s": [0.0], "reconstructed_v": ["bad"]},
            },
            "invalid_samples",
        ),
        ({"detector": cid, "slot": True, "samples": valid_samples}, "invalid_block_slot"),
        ({"detector": cid, "slot": -1, "samples": valid_samples}, "invalid_block_slot"),
        (
            {"detector": cid, "slot": 0, "sample_count": True, "samples": valid_samples},
            "sample_length_mismatch",
        ),
        (
            {"detector": cid, "slot": 0, "sample_count": 99, "samples": valid_samples},
            "sample_length_mismatch",
        ),
        (
            {
                "detector": cid,
                "slot": 0,
                "samples": {**valid_samples, "sample_indices": "bad"},
            },
            "invalid_samples",
        ),
        (
            {
                "detector": cid,
                "slot": 0,
                "samples": {**valid_samples, "sample_indices": [0, 1]},
            },
            "sample_length_mismatch",
        ),
    ]
    for block, code in cases:
        with pytest.raises(EngineeringLabError) as exc:
            reextract_window_rows(run, block)  # type: ignore[arg-type]
        assert exc.value.code == code


def test_rebuild_engineering_run_detects_tampered_stored_config() -> None:
    run = _eng_run()
    stored = run.stored_config
    cid = next(iter(run.channels))

    # Clean round-trip succeeds and preserves identity.
    rebuilt = rebuild_engineering_run(run.prepared, stored)
    assert rebuilt.identity == run.identity

    cases: list[tuple[Any, str]] = [
        ("not-a-map", "invalid_stored_config"),
        ({**stored, "schema": "wrong/v0"}, "unsupported_version"),
        ({**stored, "config": None}, "missing_field"),
        ({**stored, "plan_fingerprint": "tampered"}, "incompatible_config"),
        ({**stored, "channels": {}}, "incompatible_config"),
        ({**stored, "stored_config_hash": "deadbeef" * 8}, "corrupted_config"),
    ]
    for cfg, code in cases:
        with pytest.raises(EngineeringError) as exc:
            rebuild_engineering_run(run.prepared, cfg)
        assert exc.value.code == code

    # Per-channel mismatches detected precisely.
    for field, val in (
        ("unit", "bogus"),
        ("points_per_slot", -5),
        ("adc", {"bits": 1, "vmin": -1.0, "vmax": 1.0}),
        ("delivery_latency_s", 123.0),
    ):
        tampered = copy.deepcopy(stored)
        tampered["channels"][cid][field] = val
        with pytest.raises(EngineeringError) as exc:
            rebuild_engineering_run(run.prepared, tampered)
        assert exc.value.code == "incompatible_config"
