"""P8.8 iter9 gap tests for engineering_local build_feedback_run_variant ADC & window paths."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_local import (
    LocalRefinementError,
    build_feedback_run_variant,
)
from cvsim.lab.engineering_run import prepare_engineering_run

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
PERIOD = 40e-9
FULL_WINDOW = {
    "name": "full",
    "start_s": 0.0,
    "stop_s": PERIOD,
    "integration": "rectangular",
}


def _fb_run() -> Any:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    doc["project"]["run_defaults"]["acquisition_slots"] = 4
    doc["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }
    return prepare_engineering_run(doc, settings)


def test_build_feedback_run_variant_adc_and_invalid_adc_paths() -> None:
    run = _fb_run()
    cid = "hd1"

    # Valid ADC override propagates into signal graph and updates variant metadata.
    adc_cfg = {
        "bits": 6,
        "vmin": -3.0,
        "vmax": 3.0,
        "encoding": "synthetic_equal_width",
        "saturation": True,
        "delivery_latency_s": 0.0,
    }
    variant, meta = build_feedback_run_variant(
        run,
        run.prepared,
        {"kind": "readout", "channel": cid, "patch": {"adc": adc_cfg}},
    )
    assert meta["variant_kind"] == "readout"
    assert variant.channels[cid].adc["bits"] == 6
    assert variant.channels[cid].adc["vmin"] == -3.0

    # Invalid ADC type / mapping rejected cleanly.
    with pytest.raises(LocalRefinementError) as exc:
        build_feedback_run_variant(
            run,
            run.prepared,
            {"kind": "readout", "channel": cid, "patch": {"adc": "bad"}},
        )
    assert exc.value.code == "invalid_adc_override"

    with pytest.raises(LocalRefinementError) as exc:
        build_feedback_run_variant(
            run,
            run.prepared,
            {
                "kind": "readout",
                "channel": cid,
                "patch": {"adc": {"bits": 0, "vmin": -1.0, "vmax": 1.0}},
            },
        )
    assert exc.value.code == "invalid_adc_override"
