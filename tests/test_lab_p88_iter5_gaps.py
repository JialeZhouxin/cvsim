"""P8.8 iter5 gap tests for engineering_run, network_run, timebase and compiler."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import (
    EngineeringLabError,
    _recover_normalized_sample_from_block,
    prepare_engineering_run,
)
from cvsim.lab.network_run import NetworkRunError, _normalize_settings
from cvsim.tdm.compiler import _find_cycle
from cvsim.tdm.network_io import parse_design
from cvsim.tdm.timebase import SampleClock, TimebaseError

P4 = Path(__file__).resolve().parent / "fixtures" / "p4"
P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _eng_channel() -> Any:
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
    run = prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])
    return next(iter(run.channels.values()))


def test_recover_normalized_sample_identity_single_pole_and_rejections() -> None:
    ch = _eng_channel()
    # Identity recovery from constant reconstructed_v.
    s = float(ch.scale)
    o = float(ch.offset)
    val = 0.75
    recovered_id = _recover_normalized_sample_from_block(
        {
            "quantized": False,
            "response": {"kind": "identity", "dc_gain": 2.0, "delay_samples": 1},
            "samples": {"reconstructed_v": [o, o + s * 2.0 * val, o + s * 2.0 * val]},
        },
        ch,
    )
    assert recovered_id == pytest.approx(val, rel=1e-12)

    # Single-pole recovery from exact recurrence y[k] = p*y[k-1] + (1-p)*g*u.
    pole = 0.5
    dc_gain = 1.5
    u = -0.4
    alpha = (1.0 - pole) * dc_gain
    ys = [0.2]
    for _ in range(3):
        ys.append(pole * ys[-1] + alpha * u)
    recovered_sp = _recover_normalized_sample_from_block(
        {
            "quantized": False,
            "response": {"kind": "single_pole", "pole": pole, "dc_gain": dc_gain},
            "samples": {"reconstructed_v": [o + s * y for y in ys]},
        },
        ch,
    )
    assert recovered_sp == pytest.approx(u, rel=1e-12)

    # Also computes pole from fc_hz when pole is omitted.
    fc = 5e7
    dt = float(ch.clock.period_s)
    p_fc = math.exp(-2.0 * math.pi * fc * dt)
    ys_fc = [0.0, (1.0 - p_fc) * 0.5, p_fc * (1.0 - p_fc) * 0.5 + (1.0 - p_fc) * 0.5]
    assert _recover_normalized_sample_from_block(
        {
            "quantized": False,
            "response": {"kind": "single_pole", "fc_hz": fc, "dt": dt, "dc_gain": 1.0},
            "samples": {"reconstructed_v": [o + s * y for y in ys_fc]},
        },
        ch,
    ) == pytest.approx(0.5, rel=1e-10)

    # Structured rejection matrix for unrecoverable legacy waveform blocks.
    bad_blocks: list[dict[str, Any]] = [
        {"quantized": True},
        {"quantized": False},
        {"quantized": False, "samples": {}},
        {"quantized": False, "samples": {"reconstructed_v": ["bad"]}},
        {"quantized": False, "samples": {"reconstructed_v": []}},
        {
            "quantized": False,
            "response": {"kind": "identity", "dc_gain": "bad"},
            "samples": {"reconstructed_v": [0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "identity", "dc_gain": 0.0},
            "samples": {"reconstructed_v": [0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "identity", "delay_samples": "bad"},
            "samples": {"reconstructed_v": [0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "identity", "delay_samples": -1},
            "samples": {"reconstructed_v": [0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "identity", "delay_samples": 5},
            "samples": {"reconstructed_v": [0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "single_pole"},
            "samples": {"reconstructed_v": [0.0, 0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "single_pole", "pole": "bad"},
            "samples": {"reconstructed_v": [0.0, 0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "single_pole", "pole": 1.2},
            "samples": {"reconstructed_v": [0.0, 0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "fir"},
            "samples": {"reconstructed_v": [0.0, 0.0]},
        },
        {
            "quantized": False,
            "response": {"kind": "identity"},
            "samples": {"reconstructed_v": [None, None]},
        },
        {
            "quantized": False,
            "response": {"kind": "identity"},
            "samples": {"reconstructed_v": [o, o + s * 2.0]},
        },
    ]
    for blk in bad_blocks:
        with pytest.raises(EngineeringLabError) as exc:
            _recover_normalized_sample_from_block(blk, ch)
        assert exc.value.code == "legacy_pending_unrecoverable"


def test_network_run_normalize_settings_matrix() -> None:
    raw = json.loads((P4 / "two_path_v1.json").read_text(encoding="utf-8"))
    design = parse_design(raw)
    ok = _normalize_settings(design, {"budget_bytes": None, "observe": ["pre_measure"]})
    assert ok["observe"] == ["pre_measure"]

    bad_cases: list[Any] = [
        "not-a-map",
        {"unknown_key": 1},
        {"mode": "invalid"},
        {"warmup_slots": -1},
        {"acquisition_slots": 0},
        {"history": "infinite"},
        {"budget_bytes": 0},
        {"budget_bytes": 10**18},
        {"seed": -1},
        {"repeat": -1},
        {"gate_impl": "gpu"},
        {"check_policy": "never"},
        {"quadratures": "xp"},
        {"quadratures": ["x", "x"]},
        {"observe": "pre_measure"},
        {"observe": ["bad_stage"]},
        {"processes": "bad"},
    ]
    for bad in bad_cases:
        with pytest.raises(NetworkRunError):
            _normalize_settings(design, bad)


def test_sample_clock_validation_and_compiler_find_cycle() -> None:
    for kwargs in (
        {"name": "", "period_s": 1e-9},
        {"name": "c", "period_s": True},
        {"name": "c", "period_s": float("nan")},
        {"name": "c", "period_s": 0.0},
        {"name": "c", "period_s": 1e-9, "drift": -1.0},
        {"name": "c", "period_s": 1e-9, "missing": (True,)},
        {"name": "c", "period_s": 1e-9, "missing": (1, 1)},
        {"name": "c", "period_s": 1e-9, "jitter": {True: 0.0}},
        {"name": "c", "period_s": 1e-9, "jitter": {0: "bad"}},
        {"name": "c", "period_s": 1e-9, "jitter": {0: float("inf")}},
    ):
        with pytest.raises(TimebaseError):
            SampleClock(**kwargs)  # type: ignore[arg-type]

    assert _find_cycle(["a", "b"], {"a": [("b", "e", ("a", "out", "b", "in"))]}) == ([], [], [])
    path, labels, _ = _find_cycle(["a"], {"a": [("a", "self", ("a", "out", "a", "in"))]})
    assert path == ["a", "a"] and labels == ["self"]
    path2, labels2, _ = _find_cycle(
        ["s", "x", "y"],
        {
            "s": [("x", "e0", ("s", "out", "x", "in"))],
            "x": [("y", "e1", ("x", "out", "y", "in"))],
            "y": [("x", "e2", ("y", "out", "x", "in"))],
        },
    )
    assert path2 == ["x", "y", "x"] and labels2 == ["e1", "e2"]
    path3, labels3, _ = _find_cycle(
        ["s", "x"],
        {
            "s": [("x", "e0", ("s", "out", "x", "in"))],
            "x": [("x", "self", ("x", "out", "x", "in"))],
        },
    )
    assert path3 == ["x", "x"] and labels3 == ["self"]
