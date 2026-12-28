"""P8.8 B-group gap tests for cvsim.lab.engineering_local and cvsim.lab.engineering_run."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_local import (
    LocalRefinementError,
    _first_sample_index_at_or_after,
    _grid_changed,
    _validate_variant_readout_channel,
    validate_feedback_readout_overrides,
)
from cvsim.lab.engineering_run import (
    _bandwidth_for_chain,
    prepare_engineering_run,
)
from cvsim.lab.engineering_run import (
    _first_sample_index_at_or_after as _run_first_sample_index,
)
from cvsim.tdm.timebase import CLOCK_VERSION, SampleClock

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


def test_grid_changed_and_first_sample_index_helpers() -> None:
    c0 = SampleClock(name="c", period_s=1e-9, origin_s=0.0, drift=0.0)
    c_same = SampleClock(name="c", period_s=1e-9, origin_s=0.0, drift=0.0)
    c_period = SampleClock(name="c", period_s=2e-9, origin_s=0.0, drift=0.0)
    c_jitter = SampleClock(name="c", period_s=1e-9, origin_s=0.0, drift=0.0, jitter={1: 1e-11})
    assert _grid_changed(c0, c_same, 0, 2, PERIOD) is False
    assert _grid_changed(c0, c_period, 0, 2, PERIOD) is True
    assert _grid_changed(c0, c_jitter, 0, 2, PERIOD) is True

    assert _first_sample_index_at_or_after(c0, 3.2e-9) == 4
    assert _first_sample_index_at_or_after(c0, 3.0e-9) == 3
    assert _run_first_sample_index(c0, 3.2e-9) == 4
    assert _run_first_sample_index(c0, 0.0) == 0


def test_validate_feedback_readout_overrides_rejections() -> None:
    run = _eng_run()
    cid = next(iter(run.channels))
    base_clock = run.channels[cid].clock

    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(run, cid, {}, {"fields": ["response_plan"]})
    assert exc.value.code == "unsupported_readout_change"

    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(
            run, cid, {cid: {"clock": "bad"}}, {"fields": ["clock"]}
        )
    assert exc.value.code == "invalid_clock_override"

    for bad_clock in (
        SampleClock(name="c", period_s=base_clock.period_s, origin_s=0.0, drift=1e-4),
        SampleClock(
            name="c", period_s=base_clock.period_s, origin_s=0.0, drift=0.0, allow_reversal=True
        ),
        SampleClock(
            name="c",
            period_s=base_clock.period_s,
            origin_s=0.0,
            drift=0.0,
            version="clock_v999",
        ),
    ):
        with pytest.raises(LocalRefinementError) as exc:
            validate_feedback_readout_overrides(
                run, cid, {cid: {"clock": bad_clock}}, {"fields": ["clock"]}
            )
        assert exc.value.code == "unsupported_readout_change"

    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(
            run, cid, {cid: {"quantized": False}}, {"fields": ["quantized"]}
        )
    assert exc.value.code == "unsupported_readout_change"

    # Non-zero drift on channel rejects bandwidth_hz override.
    drift_channel = replace(
        run.channels[cid],
        clock=SampleClock(
            name="c", period_s=base_clock.period_s, origin_s=0.0, drift=1e-4, version=CLOCK_VERSION
        ),
    )
    drift_run = replace(run, channels={cid: drift_channel})
    with pytest.raises(LocalRefinementError) as exc:
        validate_feedback_readout_overrides(drift_run, cid, {}, {"fields": ["bandwidth_hz"]})
    assert exc.value.code == "unsupported_readout_change"


def test_validate_variant_readout_channel_detects_every_field_drift() -> None:
    run = _eng_run()
    cid = next(iter(run.channels))
    ch = run.channels[cid]

    # Exact copy passes cleanly.
    _validate_variant_readout_channel(run, cid, {}, run)

    # Missing channel rejected.
    missing = replace(run, channels={})
    with pytest.raises(LocalRefinementError) as exc:
        _validate_variant_readout_channel(run, cid, {}, missing)
    assert exc.value.code == "invalid_derived_config"

    # Drifted clock metadata and quantization rejected with precise field list.
    bad_clock = SampleClock(
        name="other",
        period_s=ch.clock.period_s * 2.0,
        origin_s=1e-9,
        drift=1e-5,
        jitter={0: 1e-12},
        missing=(1,),
        allow_reversal=True,
        source="alt",
        version="v2",
    )
    bad_variant = replace(
        run,
        channels={cid: replace(ch, clock=bad_clock, quantized=not ch.quantized, adc=None)},
    )
    with pytest.raises(LocalRefinementError) as exc:
        _validate_variant_readout_channel(run, cid, {}, bad_variant)
    assert exc.value.code == "invalid_derived_config"
    fields = set(exc.value.details["fields"])
    assert {"clock.name", "clock.period_s", "clock.origin_s", "clock.drift", "quantized"}.issubset(
        fields
    )

    # _bandwidth_for_chain checks electronic, then pd_minus/pd_plus, else None.
    assert _bandwidth_for_chain({"electronic": {"bandwidth_hz": 5e7}}) == 5e7
    assert _bandwidth_for_chain({"pd_minus": {"bandwidth_hz": 3e7}}) == 3e7
    assert _bandwidth_for_chain({"pd_plus": {"bandwidth_hz": 2e7}}) == 2e7
    assert _bandwidth_for_chain({}) is None
