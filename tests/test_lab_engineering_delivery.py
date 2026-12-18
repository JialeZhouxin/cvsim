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
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import (
    EngineeringLabError,
    advance_lab_engineering,
    deserialize_lab_state,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    reextract_window_rows,
    serialize_lab_state,
)
from cvsim.tdm.digitizer import AdcSpec, WindowSpec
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
