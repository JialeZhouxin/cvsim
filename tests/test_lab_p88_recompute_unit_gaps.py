"""P8.8 A-group unit gap tests for cvsim.lab.experiment_recompute helpers."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    _build_clock_patch,
    _finite,
    _int,
    _json_safe,
    _normalize_delay_change,
    build_readout_overrides,
)
from cvsim.tdm.digitizer import AdcSpec
from cvsim.tdm.response import ResponsePlan
from cvsim.tdm.timebase import SampleClock

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _engineering_run() -> Any:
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


def test_recompute_json_safe_and_scalar_validators() -> None:
    assert _json_safe(1 + 2j) == {"re": 1.0, "im": 2.0}
    assert _json_safe(np.int64(7)) == 7
    assert _json_safe(np.float64(1.25)) == 1.25
    assert _json_safe(np.array([1.0, 2.0])) is not None
    assert _json_safe(Path("a/b")) == Path("a/b")

    with pytest.raises(RecomputeError) as exc:
        _finite(float("nan"), "x")
    assert exc.value.code == "invalid_change"
    with pytest.raises(RecomputeError) as exc:
        _finite(0.0, "x", positive=True)
    assert exc.value.code == "invalid_change"
    with pytest.raises(RecomputeError) as exc:
        _int(True, "k")
    assert exc.value.code == "invalid_change"
    with pytest.raises(RecomputeError) as exc:
        _int(-1, "k", minimum=0)
    assert exc.value.code == "invalid_change"


def test_normalize_delay_change_derivation_and_conflicts() -> None:
    # Only total delay splits into comp=0, driver=total.
    norm = _normalize_delay_change({"kind": "control_delay", "value": 5e-9})
    assert norm["computation_delay_s"] == pytest.approx(0.0)
    assert norm["driver_delay_s"] == pytest.approx(5e-9)

    # Total + comp derives driver; total + driver derives comp.
    norm_c = _normalize_delay_change(
        {"kind": "control_delay", "value": 8e-9, "computation_delay_s": 3e-9}
    )
    assert norm_c["driver_delay_s"] == pytest.approx(5e-9)
    norm_d = _normalize_delay_change(
        {"kind": "control_delay", "value": 8e-9, "driver_delay_s": 2e-9}
    )
    assert norm_d["computation_delay_s"] == pytest.approx(6e-9)

    # No delay keys returns shallow copy untouched.
    raw = {"kind": "control_delay", "target": "pm1"}
    assert _normalize_delay_change(raw) == raw

    # Conflicting value / control_delay_s / components rejected.
    for bad in (
        {"kind": "control_delay", "value": 5e-9, "control_delay_s": 6e-9},
        {
            "kind": "control_delay",
            "value": 10e-9,
            "computation_delay_s": 3e-9,
            "driver_delay_s": 4e-9,
        },
        {"kind": "control_delay", "value": 2e-9, "computation_delay_s": 5e-9},
        {"kind": "control_delay", "value": 2e-9, "driver_delay_s": 5e-9},
    ):
        with pytest.raises(RecomputeError) as exc:
            _normalize_delay_change(bad)
        assert exc.value.code == "conflicting_change_fields"


def test_build_clock_patch_valid_and_rejections() -> None:
    base = SampleClock(name="clk0", period_s=1e-9, origin_s=0.0, drift=0.0)
    patched = _build_clock_patch(
        base,
        {
            "sample_rate_hz": 2e9,
            "name": "clk1",
            "jitter": {"0": 1e-12, 2: -1e-12},
            "missing": [1, 3],
            "allow_reversal": True,
            "source": "pll",
            "version": "v2",
        },
    )
    assert patched.period_s == pytest.approx(0.5e-9)
    assert patched.name == "clk1"
    assert patched.jitter == {0: 1e-12, 2: -1e-12}
    assert patched.missing == (1, 3)
    assert patched.allow_reversal is True
    assert patched.source == "pll"
    assert patched.version == "v2"

    with pytest.raises(RecomputeError) as exc:
        _build_clock_patch(base, {"bogus": 1})
    assert exc.value.code == "unsupported_readout_change"

    for bad_patch in (
        {"name": ""},
        {"jitter": [1.0]},
        {"jitter": {True: 1e-12}},
        {"jitter": {"abc": 1e-12}},
        {"jitter": {-1: 1e-12}},
        {"missing": "123"},
        {"allow_reversal": "yes"},
        {"source": ""},
        {"version": ""},
    ):
        with pytest.raises(RecomputeError) as exc:
            _build_clock_patch(base, bad_patch)
        assert exc.value.code == "invalid_change"


def test_build_readout_overrides_response_plan_and_adc_matrix() -> None:
    run = _engineering_run()
    cid, channel = next(iter(run.channels.items()))

    # Invalid response_plan rejected.
    with pytest.raises(RecomputeError) as exc:
        build_readout_overrides(run, cid, {"response_plan": {"kind": "single_pole"}})
    assert exc.value.code == "unsupported_readout_change"

    # Valid ResponsePlan accepted.
    plan = ResponsePlan(
        kind="single_pole",
        dt=float(channel.clock.actual_period_s),
        fc_hz=4e7,
        dc_gain=1.0,
        unit=channel.unit,
    )
    ov_plan, sum_plan = build_readout_overrides(run, cid, {"response_plan": plan})
    assert ov_plan[cid]["response_plan"] is plan
    assert math.isclose(sum_plan["response_plan"]["fc_hz"], 4e7)

    # ADC conflicts rejected.
    for bad_patch, expected_code in (
        ({"adc": None, "quantized": "nope"}, "invalid_quantized_override"),
        ({"adc": None, "quantized": True}, "invalid_quantized_override"),
        (
            {
                "adc": {"bits": 8, "vmin": -1.0, "vmax": 1.0, "encoding": "synthetic_equal_width"},
                "quantized": False,
            },
            "invalid_quantized_override",
        ),
        ({"adc": {"bits": 0, "vmin": -1.0, "vmax": 1.0}}, "invalid_adc_override"),
        ({"reset_history": "yes"}, "invalid_change"),
    ):
        with pytest.raises(RecomputeError) as exc:
            build_readout_overrides(run, cid, bad_patch)
        assert exc.value.code == expected_code

    # adc=None clears quantization explicitly; reset_history=True sets flag.
    ov_none, sum_none = build_readout_overrides(
        run, cid, {"adc": None, "quantized": False, "reset_history": True}
    )
    assert ov_none[cid]["adc"] is None
    assert ov_none[cid]["quantized"] is False
    assert ov_none[cid]["reset_history"] is True
    assert sum_none["adc"] is None

    # AdcSpec object is canonicalized cleanly.
    spec = AdcSpec(
        bits=6,
        vmin=-2.0,
        vmax=2.0,
        encoding="synthetic_equal_width",
        saturation=True,
        delivery_latency_s=0.0,
    )
    ov_spec, sum_spec = build_readout_overrides(run, cid, {"adc": spec})
    assert ov_spec[cid]["quantized"] is True
    assert ov_spec[cid]["adc"]["bits"] == 6
    assert sum_spec["adc"]["vmin"] == -2.0
