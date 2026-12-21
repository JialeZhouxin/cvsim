"""P6-0: multi-channel delayed delivery must keep each record on its own slot.

The secondary-channel delivery queue used to rebuild public records from the
current slot's sample and time, so a record produced in slot ``k`` and
delivered in slot ``k+1`` received slot ``k+1``'s value and window.  These
tests pin the production-slot payload across primary/secondary channels,
multi-slot latencies and checkpoint round trips.
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.lab.engineering_run import (
    EngineeringLabError,
    advance_lab_engineering,
    deserialize_lab_state,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    reextract_window_rows,
    serialize_lab_state,
)
from cvsim.lab.experiment_session import advance, open_session
from cvsim.tdm.checkpoint import (
    decode_engineering_checkpoint,
    encode_engineering_checkpoint,
)
from cvsim.tdm.digitizer import AdcSpec, WindowSpec
from cvsim.tdm.engineering import EngineeringError, parse_engineering
from cvsim.tdm.engineering_runtime import (
    advance_engineering,
    initialize_engineering_state,
)
from cvsim.tdm.errors import TdmError
from cvsim.tdm.timebase import SampleClock

P5 = Path(__file__).resolve().parent / "fixtures" / "p5"
PERIOD = 40e-9
ADC = {
    "bits": 8,
    "vmin": -5.0,
    "vmax": 5.0,
    "encoding": "synthetic_equal_width",
    "saturation": True,
    "delivery_latency_s": 0.0,
}


def _two_channel_project() -> dict[str, Any]:
    doc = json.loads((P5 / "receiver.json").read_text(encoding="utf-8"))
    chain = copy.deepcopy(doc["engineering"]["receivers"]["hd"])
    project = copy.deepcopy(doc["project"])
    project["design_id"] = "p6-two-channel-delivery"
    network = project["network"]
    network["instances"] = [
        {
            "id": "src_a",
            "kind": "coherent",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"alpha": [0.7, 0.0]},
        },
        {
            "id": "hd_a",
            "kind": "homodyne",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"phi": 0.0},
        },
        {
            "id": "src_b",
            "kind": "coherent",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"alpha": [0.3, 0.0]},
        },
        {
            "id": "hd_b",
            "kind": "homodyne",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"phi": 0.0},
        },
    ]
    network["connections"] = [
        {"id": "wa", "source": ["src_a", "out"], "target": ["hd_a", "in"]},
        {"id": "wb", "source": ["src_b", "out"], "target": ["hd_b", "in"]},
    ]
    network["external_ports"] = []
    engineering = copy.deepcopy(doc["engineering"])
    engineering["delays"] = {}
    engineering["receivers"] = {"hd_a": copy.deepcopy(chain), "hd_b": copy.deepcopy(chain)}
    engineering["storage"] = {"retain_waveforms": False, "history": "windowed"}
    return {"project": project, "engineering": engineering}


def _prepared(
    latency_s: float = 3e-9,
    *,
    adc: dict[str, Any] | None = None,
    retain: bool = False,
    sample_clock: dict[str, Any] | None = None,
):
    doc = _two_channel_project()
    doc["engineering"]["delivery"]["latency_s"] = latency_s
    doc["engineering"]["storage"] = {"retain_waveforms": retain, "history": "windowed"}
    if sample_clock is not None:
        doc["engineering"]["time_base"]["sample_clock"] = copy.deepcopy(sample_clock)
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 6,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    run = prepare_engineering_run(
        doc["project"], settings, None, None, doc["engineering"]
    )
    if adc is not None:
        # engineering receiver binding does not accept an `adc` field yet;
        # inject the supported channel-level ADC specification directly.
        spec = AdcSpec(**adc)
        channels = {
            cid: replace(
                channel,
                adc=dict(spec.__dict__),
                quantized=True,
                run_plan=replace(channel.run_plan, delivery_quantized=True),
            )
            for cid, channel in run.channels.items()
        }
        run = replace(run, channels=channels)
    return run


def _sample(slot: int, cid: str) -> float:
    return 10.0 * slot + (0.25 if cid == "hd_a" else 0.75)


def _run(run, slots: int):
    state = initialize_lab_engineering_state(run)
    records: list[dict[str, Any]] = []
    for slot in range(slots):
        samples = {cid: _sample(slot, cid) for cid in run.channels}
        step = advance_lab_engineering(
            run, state, slot, samples, slot_end_s=(slot + 1) * PERIOD
        )
        state = step.state
        records.extend(step.records)
    return state, records


def test_secondary_channel_delivers_production_slot_value_and_time() -> None:
    run = _prepared(latency_s=3e-9)
    state, records = _run(run, 4)
    # hd_a is primary (sorted order); hd_b is secondary.
    assert run.primary == "hd_a"
    by_key = {(r["instance"], r["slot"]): r for r in records}
    # Slot 0 is delivered while slot 1 closes; slot 3 stays pending.
    assert {r["slot"] for r in records} == {0, 1, 2}
    for cid in ("hd_a", "hd_b"):
        for slot in (0, 1, 2):
            rec = by_key[(cid, slot)]
            payload = rec
            assert payload["value"] == pytest.approx(_sample(slot, cid), abs=1e-12)
            assert payload["normalized_value"] == pytest.approx(_sample(slot, cid), abs=1e-12)
            assert payload["measured_s"] == pytest.approx((slot + 1) * PERIOD)
            assert payload["available_s"] == pytest.approx((slot + 1) * PERIOD + 3e-9)
            assert payload["delivered_s"] == pytest.approx((slot + 1) * PERIOD + 3e-9)
            assert payload["window"] == pytest.approx([slot * PERIOD, (slot + 1) * PERIOD])
            assert payload["hidden"] is False
    # Slot 3 is not public yet at the end of slot 3.
    assert state.state.pending_delivery
    assert any(p["slot"] == 3 for p in state.progress["hd_b"].pending)


def test_multi_slot_delivery_queue_keeps_slot_order_and_payload() -> None:
    # Latency longer than a slot leaves several records pending at once.
    run = _prepared(latency_s=83e-9)
    state, records = _run(run, 6)
    by_key = {(r["instance"], r["slot"]): r for r in records}
    # Slot 0 closes at 40 ns; available at 123 ns, delivered while slot 3
    # (120..160 ns) closes.  Slots 0..2 are public after 6 slots.
    for cid in ("hd_a", "hd_b"):
        for slot in (0, 1, 2):
            payload = by_key[(cid, slot)]
            assert payload["value"] == pytest.approx(_sample(slot, cid), abs=1e-12)
            assert payload["measured_s"] == pytest.approx((slot + 1) * PERIOD)
            assert payload["available_s"] == pytest.approx((slot + 1) * PERIOD + 83e-9)
            assert payload["window"] == pytest.approx([slot * PERIOD, (slot + 1) * PERIOD])
    # Remaining slot 3..5 are still queued with their own samples.
    pending_b = {p["slot"]: p for p in state.progress["hd_b"].pending}
    assert set(pending_b) == {3, 4, 5}
    assert pending_b[3]["value"] == pytest.approx(_sample(3, "hd_b"), abs=1e-12)
    assert pending_b[3]["measured_s"] == pytest.approx(4 * PERIOD)
    # Primary B5 queue also retains its own values.
    pending_primary = {p["slot"]: p for p in state.state.pending_delivery}
    assert set(pending_primary) == {3, 4, 5}
    assert pending_primary[3]["value"] == pytest.approx(_sample(3, "hd_a"), abs=1e-12)


def test_pending_delivery_survives_checkpoint_roundtrip() -> None:
    run = _prepared(latency_s=83e-9)
    state = initialize_lab_engineering_state(run)
    records_first: list[dict[str, Any]] = []
    for slot in range(2):
        step = advance_lab_engineering(
            run,
            state,
            slot,
            {cid: _sample(slot, cid) for cid in run.channels},
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
        records_first.extend(step.records)
    extra = json.loads(json.dumps(serialize_lab_state(state)))
    restored = deserialize_lab_state(state.state.copy(), extra)
    assert restored.progress["hd_b"].pending
    assert restored.progress["hd_b"].pending[0]["value"] == pytest.approx(
        _sample(0, "hd_b"), abs=1e-12
    )
    records_rest = list(records_first)
    for slot in range(2, 6):
        step = advance_lab_engineering(
            run,
            restored,
            slot,
            {cid: _sample(slot, cid) for cid in run.channels},
            slot_end_s=(slot + 1) * PERIOD,
        )
        restored = step.state
        records_rest.extend(step.records)
    _, uninterrupted = _run(run, 6)

    def key(r):
        return (r["instance"], r["slot"])

    assert {key(r): r["value"] for r in records_rest} == pytest.approx(
        {key(r): r["value"] for r in uninterrupted}, abs=1e-12
    )
    for rec in records_rest:
        for other in uninterrupted:
            if key(rec) == key(other):
                assert rec["measured_s"] == pytest.approx(other["measured_s"])
                assert rec["window"] == pytest.approx(other["window"])
                break


_LEGACY_PENDING_KEYS = ("record_id", "slot", "available_s", "block")


def _strip_legacy_pending(state):
    clone = state.copy()
    for cid in sorted(clone.progress):
        clone.progress[cid].pending = [
            {
                key: copy.deepcopy(entry[key])
                for key in _LEGACY_PENDING_KEYS
                if key in entry
            }
            for entry in clone.progress[cid].pending
        ]
    return clone


def test_legacy_pending_checkpoint_recovers_secondary_value_and_times() -> None:
    run = _prepared(latency_s=83e-9)
    state = initialize_lab_engineering_state(run)
    for slot in range(2):
        step = advance_lab_engineering(
            run,
            state,
            slot,
            {cid: _sample(slot, cid) for cid in run.channels},
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
    legacy = _strip_legacy_pending(state)
    assert all(
        "value" not in entry
        for entry in legacy.progress["hd_b"].pending
    )
    extra = json.loads(json.dumps(serialize_lab_state(legacy)))
    restored = deserialize_lab_state(legacy.state.copy(), extra)
    records = []
    for slot in range(2, 6):
        step = advance_lab_engineering(
            run,
            restored,
            slot,
            {cid: _sample(slot, cid) for cid in run.channels},
            slot_end_s=(slot + 1) * PERIOD,
        )
        restored = step.state
        records.extend(step.records)
    _, uninterrupted = _run(run, 6)
    got = {(r["instance"], r["slot"]): r for r in records}
    expected = {(r["instance"], r["slot"]): r for r in uninterrupted}
    assert set(got) == set(expected)
    for key, ref in expected.items():
        rec = got[key]
        assert rec["value"] == pytest.approx(ref["value"], abs=1e-12)
        assert rec["normalized_value"] == pytest.approx(
            ref["normalized_value"], abs=1e-12
        )
        assert rec["measured_s"] == pytest.approx(ref["measured_s"], abs=1e-18)
        assert rec["available_s"] == pytest.approx(ref["available_s"], abs=1e-18)
        assert rec["window"] == pytest.approx(ref["window"], abs=1e-18)


def test_legacy_pending_quantized_block_rejected_explicitly() -> None:
    run = _prepared(latency_s=3e-9, adc=ADC)
    state = initialize_lab_engineering_state(run)
    step = advance_lab_engineering(
        run,
        state,
        0,
        {cid: _sample(0, cid) for cid in run.channels},
        slot_end_s=PERIOD,
    )
    state = step.state
    state.progress["hd_b"].pending = [
        {key: copy.deepcopy(entry[key]) for key in _LEGACY_PENDING_KEYS}
        for entry in state.progress["hd_b"].pending
    ]
    with pytest.raises(TdmError) as exc:
        advance_lab_engineering(
            run,
            state,
            1,
            {cid: _sample(1, cid) for cid in run.channels},
            slot_end_s=2 * PERIOD,
        )
    assert isinstance(exc.value, EngineeringLabError)
    assert exc.value.code == "legacy_pending_unrecoverable"


def test_quantized_retained_waveform_secondary_delivery_keeps_slot() -> None:
    run = _prepared(latency_s=83e-9, adc=ADC, retain=True)
    state = initialize_lab_engineering_state(run)
    records: list[dict[str, Any]] = []
    waveforms: list[dict[str, Any]] = []
    for slot in range(6):
        step = advance_lab_engineering(
            run,
            state,
            slot,
            {cid: _sample(slot, cid) for cid in run.channels},
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
        records.extend(step.records)
        waveforms.extend(step.waveforms)
    assert run.channels["hd_b"].quantized is True
    by_key = {(r["instance"], r["slot"]): r for r in records}
    blocks = {(w["detector"], w["slot"]): w for w in waveforms}
    for cid in ("hd_a", "hd_b"):
        for slot in (0, 1, 2):
            rec = by_key[(cid, slot)]
            assert rec["quantized"] is True
            assert rec["value"] == pytest.approx(_sample(slot, cid), abs=1e-12)
            assert rec["measured_s"] == pytest.approx((slot + 1) * PERIOD)
            assert rec["window"] == pytest.approx([slot * PERIOD, (slot + 1) * PERIOD])
            block = blocks[(cid, slot)]
            assert block["slot"] == slot
            assert block["quantized"] is True
            assert block["sample_count"] == 40
            assert block["delivered_s"] == pytest.approx(rec["delivered_s"])
            samples = block["samples"]
            assert len(samples["codes"]) == 40
            assert len(samples["sample_indices"]) == 40
            assert len(samples["reconstructed_v"]) == 40


def _waveform_blocks(run, slots: int):
    state = initialize_lab_engineering_state(run)
    waveforms: list[dict[str, Any]] = []
    windows: list[dict[str, Any]] = []
    for slot in range(slots):
        step = advance_lab_engineering(
            run,
            state,
            slot,
            {cid: _sample(slot, cid) for cid in run.channels},
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
        waveforms.extend(step.waveforms)
        windows.extend(step.windows)
    return waveforms, windows


def test_reextract_rejects_truncated_and_malformed_sample_arrays() -> None:
    run = _prepared(latency_s=0.0, retain=True)
    waveforms, _ = _waveform_blocks(run, 2)
    block = next(
        w for w in waveforms if w["detector"] == "hd_a" and w["slot"] == 1
    )
    windows = [{"name": "w", "start_s": 0.0, "stop_s": PERIOD}]

    def expect_error(bad_block, code):
        with pytest.raises(TdmError) as exc:
            reextract_window_rows(run, bad_block, windows=windows)
        assert isinstance(exc.value, EngineeringLabError)
        assert exc.value.code == code

    bad = copy.deepcopy(block)
    bad["samples"]["times_s"] = 1.0
    expect_error(bad, "invalid_samples")

    bad = copy.deepcopy(block)
    bad["samples"]["times_s"] = bad["samples"]["times_s"][:-1]
    expect_error(bad, "sample_length_mismatch")

    for key in ("missing", "saturated", "reconstructed_v", "sample_indices"):
        bad = copy.deepcopy(block)
        bad["samples"][key] = bad["samples"][key][:-1]
        expect_error(bad, "sample_length_mismatch")

    bad = copy.deepcopy(block)
    bad["sample_count"] = 39
    expect_error(bad, "sample_length_mismatch")

    bad = copy.deepcopy(block)
    bad["samples"]["sample_indices"] = [
        0.0,
        1.0,
        1.5,
        *bad["samples"]["sample_indices"][3:],
    ]
    expect_error(bad, "invalid_samples")

    qrun = _prepared(latency_s=0.0, adc=ADC, retain=True)
    qwaveforms, _ = _waveform_blocks(qrun, 1)
    qblock = next(
        w for w in qwaveforms if w["detector"] == "hd_a" and w["slot"] == 0
    )
    qbad = copy.deepcopy(qblock)
    qbad["samples"]["codes"] = qbad["samples"]["codes"][:-1]
    with pytest.raises(TdmError) as qexc:
        reextract_window_rows(qrun, qbad, windows=windows)
    assert isinstance(qexc.value, EngineeringLabError)
    assert qexc.value.code == "sample_length_mismatch"


def test_reextract_window_bounds_errors_and_coordinate_semantics() -> None:
    run = _prepared(latency_s=0.0, retain=True)
    waveforms, _ = _waveform_blocks(run, 2)
    block = next(
        w for w in waveforms if w["detector"] == "hd_a" and w["slot"] == 1
    )
    rows = reextract_window_rows(
        run,
        block,
        windows=[
            {"name": "neg", "start_s": -5e-9, "stop_s": 10e-9},
            {"name": "over", "start_s": 30e-9, "stop_s": 50e-9},
            {"name": "bad", "start_s": 20e-9, "stop_s": 10e-9},
            {"name": "late", "start_s": 50e-9, "stop_s": 60e-9},
            {"name": "ok", "start_s": 0.0, "stop_s": 20e-9},
        ],
    )
    by_name = {row["name"]: row for row in rows}
    assert by_name["neg"]["valid"] is False
    assert by_name["neg"]["reason"] == "window_out_of_slot"
    assert by_name["neg"]["weights"] == []
    assert by_name["over"]["valid"] is False
    assert by_name["over"]["reason"] == "window_out_of_slot"
    assert by_name["bad"]["valid"] is False
    assert by_name["bad"]["reason"] == "window_invalid"
    assert by_name["late"]["valid"] is False
    assert by_name["late"]["reason"] == "insufficient_samples"
    assert by_name["ok"]["valid"] is True
    assert sum(by_name["ok"]["weights"]) == pytest.approx(1.0, abs=1e-12)
    # Edge samples are not amplified by out-of-slot intervals.
    assert max(by_name["ok"]["weights"]) <= 0.1
    assert by_name["ok"]["start_s"] == pytest.approx(PERIOD)
    assert by_name["ok"]["stop_s"] == pytest.approx(PERIOD + 20e-9)

    # Mapping and WindowSpec templates share slot-relative semantics.
    rel = {"name": "part", "start_s": 5e-9, "stop_s": 25e-9}
    rows_dict = reextract_window_rows(run, block, windows=[rel])
    rows_spec = reextract_window_rows(
        run,
        block,
        windows=[WindowSpec(start_s=5e-9, stop_s=25e-9, name="part")],
    )
    assert rows_dict == rows_spec
    assert rows_dict[0]["valid"] is True
    assert rows_dict[0]["start_s"] == pytest.approx(PERIOD + 5e-9)
    assert rows_dict[0]["stop_s"] == pytest.approx(PERIOD + 25e-9)


def test_reextract_uses_block_calibration_metadata() -> None:
    run = _prepared(latency_s=0.0, retain=True)
    waveforms, _ = _waveform_blocks(run, 1)
    block = next(
        w for w in waveforms if w["detector"] == "hd_a" and w["slot"] == 0
    )
    windows = [{"name": "w", "start_s": 0.0, "stop_s": PERIOD}]
    base_row = reextract_window_rows(run, block, windows=windows)[0]
    assert base_row["calibration_version"] == "synthetic-v1"
    cal_block = copy.deepcopy(block)
    cal_block["calibration"] = {
        **cal_block["calibration"],
        "version": "legacy-cal-v9",
        "reference_plane": "legacy_plane",
        "normalization_constant": 2.0,
    }
    row = reextract_window_rows(run, cal_block, windows=windows)[0]
    assert row["calibration_version"] == "legacy-cal-v9"
    assert row["reference_plane"] == "legacy_plane"
    assert row["value"] == pytest.approx(2.0 * base_row["value"], abs=1e-12)


def test_reextract_legacy_block_infers_indices_with_origin_and_drift() -> None:
    run = _prepared(latency_s=0.0, retain=True)
    waveforms, _ = _waveform_blocks(run, 1)
    block = next(
        w for w in waveforms if w["detector"] == "hd_a" and w["slot"] == 0
    )
    clock = SampleClock(
        name="adc-drift",
        period_s=1e-9,
        origin_s=2e-9,
        drift=0.01,
        source="synthetic",
        version="clock_v1",
    )
    new_channel = replace(run.channels["hd_a"], clock=clock)
    shifted_run = replace(run, channels={**run.channels, "hd_a": new_channel})
    samples = block["samples"]
    old_indices = list(samples["sample_indices"])
    keep = [
        pos
        for pos, idx in enumerate(old_indices)
        if 0.0 <= clock.actual_time(int(idx)) < PERIOD
    ]
    kept_indices = [int(old_indices[pos]) for pos in keep]
    shifted = copy.deepcopy(block)
    shifted["samples"]["times_s"] = [
        clock.actual_time(idx) for idx in kept_indices
    ]
    shifted["samples"]["sample_indices"] = kept_indices
    for key in ("missing", "saturated", "reconstructed_v", "codes"):
        shifted["samples"][key] = [samples[key][pos] for pos in keep]
    shifted["sample_count"] = len(kept_indices)
    legacy = copy.deepcopy(shifted)
    legacy["samples"].pop("sample_indices")
    windows = [{"name": "w", "start_s": 0.0, "stop_s": PERIOD}]
    rows_known = reextract_window_rows(shifted_run, shifted, windows=windows)
    rows_inferred = reextract_window_rows(shifted_run, legacy, windows=windows)
    assert rows_inferred == rows_known
    assert rows_inferred[0]["valid"] is True
    assert sum(rows_inferred[0]["weights"]) == pytest.approx(1.0, abs=1e-12)

    bad = copy.deepcopy(legacy)
    bad["samples"]["times_s"][3] = float(bad["samples"]["times_s"][3]) + 0.25e-9
    with pytest.raises(TdmError) as exc:
        reextract_window_rows(shifted_run, bad, windows=windows)
    assert isinstance(exc.value, EngineeringLabError)
    assert exc.value.code == "sample_index_unresolved"


def test_advance_lab_engineering_validates_cursor_and_slot_end() -> None:
    run = _prepared(latency_s=3e-9)
    state = initialize_lab_engineering_state(run)
    samples = {cid: _sample(0, cid) for cid in run.channels}
    with pytest.raises(EngineeringLabError) as exc:
        advance_lab_engineering(
            run, state, 1, samples, slot_end_s=2 * PERIOD
        )
    assert exc.value.code == "slot_cursor_mismatch"
    with pytest.raises(EngineeringLabError) as exc:
        advance_lab_engineering(
            run, state, 0, samples, slot_end_s=PERIOD / 2
        )
    assert exc.value.code == "slot_end_mismatch"
    step = advance_lab_engineering(run, state, 0, samples, slot_end_s=PERIOD)
    state = step.state
    with pytest.raises(EngineeringLabError) as exc:
        advance_lab_engineering(run, state, 0, samples, slot_end_s=PERIOD)
    assert exc.value.code == "slot_cursor_mismatch"
    with pytest.raises(EngineeringLabError) as exc:
        advance_lab_engineering(
            run,
            state,
            1,
            {"hd_a": float("nan"), "hd_b": 0.0},
            slot_end_s=2 * PERIOD,
        )
    assert exc.value.code == "invalid_ideal_sample"


P7 = Path(__file__).resolve().parent / "fixtures" / "p7"


def _p7_doc() -> dict[str, Any]:
    return json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))


def _p7_settings(slots: int = 6) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def _independent_window_value(block: dict[str, Any], a: float, b: float) -> float:
    samples = block["samples"]
    times = [float(t) for t in samples["times_s"]]
    recon = [float(v) for v in samples["reconstructed_v"]]
    inside = [i for i, t in enumerate(times) if a <= t < b]
    edges = [a]
    for left, right in zip(inside[:-1], inside[1:], strict=True):
        edges.append(0.5 * (times[left] + times[right]))
    edges.append(b)
    total = 0.0
    for pos, idx in enumerate(inside):
        cell = edges[pos + 1] - edges[pos]
        total += (cell / (b - a)) * recon[idx]
    return total


def test_adc_real_config_codes_windows_and_delivery_timing() -> None:
    doc = _p7_doc()
    run = prepare_engineering_run(
        doc["project"], _p7_settings(), None, None, doc["engineering"]
    )
    channel = run.channels["hd"]
    assert channel.quantized is True
    assert channel.unit == "voltage"
    assert channel.adc["bits"] == 8
    assert channel.adc["vmin"] == -5.0 and channel.adc["vmax"] == 5.0
    assert channel.adc["delivery_latency_s"] == pytest.approx(2e-9)
    # Receiver delivery (3 ns) + ADC delivery (2 ns), each counted once.
    assert channel.run_plan.delivery_latency_s == pytest.approx(5e-9)
    # Stored config keeps both stages for restore verification.
    stored_channel = run.stored_config["channels"]["hd"]
    assert stored_channel["adc"]["bits"] == 8
    assert stored_channel["delivery_latency_s"] == pytest.approx(5e-9)
    assert stored_channel["adc_delivery_latency_s"] == pytest.approx(2e-9)
    # Restore from stored config yields identical identity and parameters.
    from cvsim.lab.engineering_run import rebuild_engineering_run

    rebuilt = rebuild_engineering_run(run.prepared, run.stored_config)
    assert rebuilt.channels["hd"].adc == channel.adc
    assert rebuilt.channels["hd"].run_plan.delivery_latency_s == pytest.approx(5e-9)

    state = initialize_lab_engineering_state(run)
    records: list[dict[str, Any]] = []
    windows: list[dict[str, Any]] = []
    waveforms: list[dict[str, Any]] = []
    x_sample = 0.4
    for slot in range(4):
        step = advance_lab_engineering(
            run, state, slot, {"hd": x_sample}, slot_end_s=(slot + 1) * PERIOD
        )
        state = step.state
        records.extend(step.records)
        windows.extend(step.windows)
        waveforms.extend(step.waveforms)
    # ADC latency changes delivery timing: slot 0 closes at 40 ns,
    # available at 40 + 3 + 2 = 45 ns, delivered while slot 1 closes (80 ns).
    # Slot 1 (85 ns) delivers while slot 2 closes; slot 3 stays pending.
    by_slot = {r["slot"]: r for r in records}
    assert set(by_slot) == {0, 1, 2}
    rec0 = by_slot[0]
    assert rec0["measured_s"] == pytest.approx(40e-9)
    assert rec0["available_s"] == pytest.approx(45e-9)
    assert rec0["delivered_s"] == pytest.approx(45e-9)
    assert rec0["quantized"] is True
    assert rec0["saturated"] is False
    assert rec0["valid"] is True

    blocks = {(w["detector"], w["slot"]): w for w in waveforms}
    for slot in (0, 1):
        block = blocks[("hd", slot)]
        samples = block["samples"]
        assert block["quantized"] is True
        assert block["sample_count"] == 40
        assert len(samples["times_s"]) == len(samples["codes"]) == 40
        assert len(samples["sample_indices"]) == 40
        assert samples["sample_indices"][0] == slot * 40
        codes = samples["codes"]
        assert all(0 <= int(c) <= 255 for c in codes)
        lsb = (5.0 - (-5.0)) / 256
        for code, recon in zip(codes, samples["reconstructed_v"], strict=True):
            assert float(recon) == pytest.approx(-5.0 + (int(code) + 0.5) * lsb, abs=1e-15)
        assert all(not m for m in samples["missing"])
        assert all(not s for s in samples["saturated"])
    # Window values equal an independent weighted integration of the actual
    # code-center reconstructed voltages (not the ideal sample).
    slot0_windows = {
        w["name"]: w
        for w in windows
        if 0.0 <= w["start_s"] < PERIOD and w["detector"] == "hd"
    }
    block0 = blocks[("hd", 0)]
    full_expected = _independent_window_value(block0, 0.0, PERIOD)
    inner_expected = _independent_window_value(block0, 10e-9, 30e-9)
    assert slot0_windows["full"]["value"] == pytest.approx(full_expected, abs=1e-12)
    assert slot0_windows["inner"]["value"] == pytest.approx(inner_expected, abs=1e-12)
    assert slot0_windows["full"]["quantized"] is True
    assert slot0_windows["full"]["exact_analog"] is False
    # Re-extraction from the archived block reproduces production windows.
    rows = reextract_window_rows(run, block0)
    by_name = {row["name"]: row for row in rows}
    assert by_name["full"]["value"] == pytest.approx(slot0_windows["full"]["value"], abs=1e-15)
    assert by_name["inner"]["value"] == pytest.approx(slot0_windows["inner"]["value"], abs=1e-15)


def test_adc_real_config_saturation_and_missing_reported() -> None:
    doc = _p7_doc()
    saturated_doc = copy.deepcopy(doc)
    saturated_doc["engineering"]["receivers"]["hd"]["adc"]["vmin"] = -0.01
    saturated_doc["engineering"]["receivers"]["hd"]["adc"]["vmax"] = 0.01
    run = prepare_engineering_run(
        saturated_doc["project"], _p7_settings(2), None, None, saturated_doc["engineering"]
    )
    state = initialize_lab_engineering_state(run)
    step = advance_lab_engineering(run, state, 0, {"hd": 1.0}, slot_end_s=PERIOD)
    assert step.records == ()  # 45 ns availability not reached while slot 0 closes
    windows = {w["name"]: w for w in step.windows}
    step = advance_lab_engineering(run, step.state, 1, {"hd": 1.0}, slot_end_s=2 * PERIOD)
    block = step.waveforms[0]
    assert block["saturated_any"] is True
    assert any(block["samples"]["saturated"])
    assert all(
        c in (0, 255) or not s
        for c, s in zip(
            block["samples"]["codes"], block["samples"]["saturated"], strict=True
        )
    )
    assert windows["full"]["valid"] is False
    assert windows["full"]["reason"] == "saturated_samples"
    assert windows["full"]["value"] is None
    assert block["reasons"] == []

    missing_doc = copy.deepcopy(doc)
    missing_doc["engineering"]["time_base"]["sample_clock"] = {"missing": [5]}
    run_m = prepare_engineering_run(
        missing_doc["project"], _p7_settings(2), None, None, missing_doc["engineering"]
    )
    state_m = initialize_lab_engineering_state(run_m)
    step_m = advance_lab_engineering(run_m, state_m, 0, {"hd": 0.0}, slot_end_s=PERIOD)
    windows_m = {w["name"]: w for w in step_m.windows}
    step_m = advance_lab_engineering(run_m, step_m.state, 1, {"hd": 0.0}, slot_end_s=2 * PERIOD)
    block_m = next(w for w in step_m.waveforms if w["slot"] == 0)
    assert block_m["samples"]["missing"][5] is True
    assert block_m["samples"]["codes"][5] == -1
    assert block_m["samples"]["reconstructed_v"][5] is None
    assert block_m["valid"] is False
    assert "missing_samples" in block_m["reasons"]
    assert windows_m["full"]["valid"] is False
    assert windows_m["full"]["reason"] == "missing_samples"


@pytest.mark.parametrize(
    ("unit", "use_adc", "expected_unit", "expected_dimension"),
    [
        ("V", True, "voltage", "voltage"),
        ("A", False, "photocurrent", "current"),
        ("normalized_quadrature", False, "normalized_quadrature", "quadrature"),
    ],
)
def test_window_units_follow_channel_unit_and_weighted_integral(
    unit: str,
    use_adc: bool,
    expected_unit: str,
    expected_dimension: str,
) -> None:
    doc = _p7_doc()
    recv = doc["engineering"]["receivers"]["hd"]
    recv["unit"] = unit
    if not use_adc:
        recv.pop("adc", None)
    run = prepare_engineering_run(
        doc["project"], _p7_settings(2), None, None, doc["engineering"]
    )
    channel = run.channels["hd"]
    assert channel.unit == expected_unit
    state = initialize_lab_engineering_state(run)
    step0 = advance_lab_engineering(run, state, 0, {"hd": 0.4}, slot_end_s=PERIOD)
    step1 = advance_lab_engineering(run, step0.state, 1, {"hd": 0.4}, slot_end_s=2 * PERIOD)
    windows = {w["name"]: w for w in step0.windows if w["detector"] == "hd"}
    assert windows["full"]["unit"] == expected_unit
    assert windows["inner"]["unit"] == expected_unit
    blocks = [w for step in (step0, step1) for w in step.waveforms]
    block = next(w for w in blocks if w["slot"] == 0 and w["detector"] == "hd")
    full_expected = _independent_window_value(block, 0.0, PERIOD)
    inner_expected = _independent_window_value(block, 10e-9, 30e-9)
    assert windows["full"]["value"] == pytest.approx(full_expected, abs=1e-12)
    assert windows["inner"]["value"] == pytest.approx(inner_expected, abs=1e-12)
    rows = {r["name"]: r for r in reextract_window_rows(run, block)}
    assert rows["full"]["unit"] == expected_unit
    assert rows["inner"]["unit"] == expected_unit
    assert rows["full"]["value"] == pytest.approx(full_expected, abs=1e-12)
    assert rows["inner"]["value"] == pytest.approx(inner_expected, abs=1e-12)

    from cvsim.lab.experiment_export import _export_row

    exported = _export_row(
        {"commit_id": "c", "row_index": 0, "setting": "default", "kind": "window",
         "channel": "hd.window", "payload": {**windows["full"], "slot": 0}},
    )
    assert exported["unit"] == expected_unit
    assert exported["dimension"] == expected_dimension


def _legacy_snapshot(state: Any) -> dict[str, Any]:
    vis = state.visible
    return {
        "public_records": sorted(state.public_records),
        "public_values": {
            key: round(float(item["value"]), 12)
            for key, item in sorted(state.public_records.items())
        },
        "pending_controls": [str(item["id"]) for item in state.pending_controls],
        "effective_controls": [str(item["id"]) for item in state.effective_controls],
        "pending_delivery": [str(item["id"]) for item in state.pending_delivery],
        "events": [
            (
                str(item.get("kind")),
                item.get("record_id"),
                item.get("control_id"),
                item.get("slot"),
            )
            for item in state.events
        ],
        "visible_status": None if vis is None else vis.status,
        "visible_delivered": (
            [] if vis is None else [str(d.get("id") or d.get("record_id")) for d in vis.delivered]
        ),
        "visible_mean": [] if vis is None else [round(float(x), 10) for x in vis.mean],
        "visible_cov": (
            []
            if vis is None
            else [[round(float(x), 10) for x in row] for row in vis.cov]
        ),
    }


def test_legacy_flip_phase_replayed_delivery_once() -> None:
    # P7 old engineering_v1 fixed flip: still parses, zero linear gain, fixed
    # phase offset pi; arbitrary linear gain/offset stays explicitly rejected.
    flip_doc = _p7_doc()
    flip_doc["engineering"]["slot_controls"] = [
        {"slot": 0, "effective_s": 200e-9, "target": "hd", "flip_phase": True}
    ]
    bad_doc = _p7_doc()
    bad_doc["engineering"]["slot_controls"] = [
        {"slot": 0, "effective_s": 200e-9, "target": "hd", "gain": 1.0}
    ]
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(bad_doc["engineering"])
    assert exc.value.code == "engineering_feedback_unavailable"
    assert "slot_controls[0]" in str(exc.value)

    run_flip = prepare_engineering_run(
        flip_doc["project"], _p7_settings(4), None, None, flip_doc["engineering"]
    )
    plain_doc = _p7_doc()
    run_plain = prepare_engineering_run(
        plain_doc["project"], _p7_settings(4), None, None, plain_doc["engineering"]
    )
    plan_flip = run_flip.channels[run_flip.primary].run_plan
    assert plan_flip.control_enabled is True
    assert plan_flip.control_gain == 0.0
    assert plan_flip.control_offset == pytest.approx(math.pi)

    # Native optical ideal readings do not change under the old fixed flips.
    def run_session(run: Any) -> tuple[list[tuple[Any, ...]], list[dict[str, Any]]]:
        session = open_session(run)
        ideal: list[tuple[Any, ...]] = []
        controls: list[dict[str, Any]] = []
        for _ in range(4):
            transition = advance(session)
            session = transition.session
            for rec in transition.records:
                payload = rec.get("payload") if isinstance(rec, dict) and "payload" in rec else rec
                if isinstance(payload, dict) and payload.get("instance") == "hd":
                    ideal.append(
                        (
                            payload.get("slot"),
                            payload.get("op"),
                            payload.get("value"),
                        )
                    )
            if transition.engineering:
                controls.extend(transition.engineering.get("controls") or [])
        return ideal, controls

    ideal_flip, controls_flip = run_session(run_flip)
    ideal_plain, _ = run_session(run_plain)
    assert ideal_flip == ideal_plain
    assert any(c.get("value") == pytest.approx(math.pi) for c in controls_flip)
    assert sum(1 for c in controls_flip if c.get("id") == "hd:ctrl:hd:window:0") == 1

    # B5 engineering state with visible posterior: replay the same legacy
    # delivery in pending, delivered and checkpoint-restored states.
    plan = replace(
        plan_flip,
        visible_prior=GaussianState.squeezed(0.3),
        visible_H=np.array([[1.0, 0.0]]),
    )
    step0 = advance_engineering(plan, initialize_engineering_state(plan))
    assert [r["id"] for r in step0.state.pending_delivery] == ["hd:window:0"]
    legacy_record = copy.deepcopy(step0.state.pending_delivery[0])

    pending_state = step0.state.copy()
    pending_state.pending_delivery.append(copy.deepcopy(legacy_record))
    step1 = advance_engineering(plan, pending_state)
    baseline1 = advance_engineering(plan, step0.state)
    assert _legacy_snapshot(step1.state) == _legacy_snapshot(baseline1.state)
    assert list(step1.state.public_records) == ["hd:window:0"]
    assert [c["id"] for c in step1.state.pending_controls] == ["hd:ctrl:hd:window:0"]
    assert [c["id"] for c in step1.control_events] == ["hd:ctrl:hd:window:0"]
    assert sum(
        1
        for e in step1.state.events
        if e.get("kind") == "public_delivery" and e.get("record_id") == "hd:window:0"
    ) == 1
    assert step1.state.visible is not None
    assert len(step1.state.visible.delivered) == 1
    assert step1.state.pending_controls[0]["value"] == pytest.approx(math.pi)

    delivered_state = step1.state.copy()
    delivered_state.pending_delivery.append(copy.deepcopy(legacy_record))
    step2 = advance_engineering(plan, delivered_state)
    baseline2 = advance_engineering(plan, baseline1.state)
    assert _legacy_snapshot(step2.state) == _legacy_snapshot(baseline2.state)
    assert sorted(step2.state.public_records) == ["hd:window:0", "hd:window:1"]
    assert [c["id"] for c in step2.state.pending_controls] == [
        "hd:ctrl:hd:window:0",
        "hd:ctrl:hd:window:1",
    ]
    assert [c["id"] for c in step2.control_events] == ["hd:ctrl:hd:window:1"]
    assert "hd:ctrl:hd:window:0" not in [c["id"] for c in step2.control_events]
    assert sum(
        1
        for e in step2.state.events
        if e.get("kind") == "public_delivery" and e.get("record_id") == "hd:window:0"
    ) == 1
    assert len(step2.state.visible.delivered) == 2

    bundle = encode_engineering_checkpoint(
        step2.state,
        config_fingerprint=run_flip.engineering_fingerprint,
        plan_version="engineering_run_v1",
        design_id=run_flip.prepared.design_id,
    )
    decoded = decode_engineering_checkpoint(
        bundle,
        expected_config_fingerprint=run_flip.engineering_fingerprint,
        expected_design_id=run_flip.prepared.design_id,
        expected_plan_version="engineering_run_v1",
    )
    restored = decoded["state"]
    assert _legacy_snapshot(restored) == _legacy_snapshot(step2.state)
    restored.pending_delivery.append(copy.deepcopy(legacy_record))
    step3 = advance_engineering(plan, restored)
    baseline3 = advance_engineering(plan, baseline2.state)
    assert _legacy_snapshot(step3.state) == _legacy_snapshot(baseline3.state)
    assert sum(
        1
        for e in step3.state.events
        if e.get("kind") == "public_delivery" and e.get("record_id") == "hd:window:0"
    ) == 1
    assert "hd:ctrl:hd:window:0" not in [c["id"] for c in step3.control_events]
    assert len(step3.state.visible.delivered) == 3
