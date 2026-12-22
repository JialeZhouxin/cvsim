"""P8B B2: delivered window events, code-center invariance and invalid windows."""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from p8_reference import (
    adc_code_center,
    adc_quantize_code,
    cell_weighted_window,
    control_law,
    delivery_timetable,
)

from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    deserialize_lab_state,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    serialize_lab_state,
)
from cvsim.lab.experiment_session import advance, open_session
from cvsim.tdm.digitizer import SampleBlock
from cvsim.tdm.window_control import (
    DeliveredWindow,
    WindowControlError,
    dedupe_window_events,
    due_window_events,
    make_window_event,
    schedule_window_control,
    window_control_value,
)

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _settings(slots: int = 4) -> dict[str, Any]:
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


def _prepared(*, delivery_latency_s: float = 3e-9, slots: int = 4, retain: bool = True):
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["delivery"]["latency_s"] = delivery_latency_s
    doc["engineering"]["storage"]["retain_waveforms"] = retain
    return prepare_engineering_run(doc["project"], _settings(slots), None, None, doc["engineering"])


def _slot_block(
    *,
    slot: int = 0,
    codes: int = 128,
    hidden_value: float = 0.01,
    missing: bool = False,
    saturated: bool = False,
    adc_lat_in_times: bool = False,
    n: int = 40,
) -> dict[str, Any]:
    times = [slot * PERIOD + i * 1e-9 for i in range(n)]
    return {
        "slot": slot,
        "samples": {
            "times_s": times,
            "sample_indices": list(range(slot * n, (slot + 1) * n)),
            "codes": [codes] * n,
            "missing": [bool(missing)] * n,
            "saturated": [bool(saturated)] * n,
            "reconstructed_v": [hidden_value] * n,
        },
    }


def _source(
    slot: int = 0, *, binding_id: str | None = "b_ctrl", experiment: str = "exp-a", **extra: Any
) -> dict[str, Any]:
    src: dict[str, Any] = {
        "source": {"experiment_id": experiment, "branch": "main", "commit_id": "c0"},
        "setting": "default",
        "round": 0,
        "slot": slot,
    }
    if binding_id is not None:
        src["binding_id"] = binding_id
    src.update(extra)
    return src


FULL = {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}


def test_control_uses_delivered_window_only() -> None:
    run = _prepared()
    channel = run.channels["hd"]
    block = _slot_block(slot=0, codes=130, hidden_value=0.123456789)
    event = make_window_event(channel, block, FULL, _source(0))
    assert isinstance(event, DeliveredWindow)
    assert isinstance(event.to_dict(), dict)
    payload = event.to_dict()
    assert payload["hidden"] is False
    assert "hidden_value" not in payload
    assert event.valid is True
    assert event.triggers_control is True
    assert event.binding_id == "b_ctrl"
    assert event.channel == "hd" and event.slot == 0
    assert event.window_name == "full"
    assert event.calibration_version == "synthetic-v1"
    assert event.unit == "voltage"
    assert event.quantized is True and event.code_reconstructed is True
    assert event.sample_ids == tuple(range(40))
    # Independent code-center weighted integration, not the hidden analog value.
    center = adc_code_center(130, -5.0, 5.0, 8)
    expected = cell_weighted_window([i * 1e-9 for i in range(40)], [center] * 40, 0.0, PERIOD)
    assert event.value == pytest.approx(expected, rel=0.0, abs=1e-15)
    assert center == pytest.approx(0.09765625)
    assert event.value != pytest.approx(0.123456789)
    # Handwritten delivery timetable: slot end 40 ns + chain 3 ns + ADC 2 ns.
    chain, adc = event.chain_delay_s, event.adc_latency_s
    assert chain == pytest.approx(3e-9)
    assert adc == pytest.approx(2e-9)
    table = delivery_timetable(
        source_slot=0,
        slot_period_s=PERIOD,
        last_dependent_sample_s=event.sample_ids and 39e-9,
        adc_delay_s=adc,
        chain_delay_s=chain,
        control_delay_s=0.0,
    )
    assert event.measured_s == pytest.approx(table["measured_s"])
    assert event.available_s == pytest.approx(table["available_s"])
    assert event.available_s == pytest.approx(45e-9)
    # Not due before available_s; due exactly at the boundary.
    assert due_window_events([event], 44.9e-9) == []
    assert [e.event_id for e in due_window_events([event], 45e-9)] == [event.event_id]
    # Control value uses the delivered window value only.
    assert window_control_value(event, 2.0, 0.1) == pytest.approx(
        control_law(event.value, 2.0, 0.1)
    )
    # Rebuilding from the same stored block is deterministic and side-effect free.
    again = make_window_event(
        channel, _slot_block(slot=0, codes=130, hidden_value=-999.0), FULL, _source(0)
    )
    assert again.event_id == event.event_id
    assert again.value == pytest.approx(event.value)
    assert again.triggers_control is True

    # Unbound valid windows are delivered as records but not control-eligible.
    unbound = make_window_event(channel, block, FULL, _source(0, binding_id=None))
    assert unbound.valid is True
    assert unbound.triggers_control is False
    assert window_control_value(unbound, 2.0, 0.1) is None
    # Distinct sources with the same value stay distinct.
    other = make_window_event(channel, block, FULL, _source(0, experiment="exp-b"))
    assert other.value == pytest.approx(event.value)
    assert other.event_id != event.event_id
    deduped = dedupe_window_events([event, again, other])
    assert len(deduped) == 2
    assert {e.source["experiment_id"] for e in deduped} == {"exp-a", "exp-b"}
    # Retry with same identity (including explicit source) dedupes to one.
    same = dedupe_window_events([event.to_dict(), event.to_dict()])
    assert len(same) == 1


def test_code_center_controls_are_invariant_within_bin() -> None:
    run = _prepared()
    channel = run.channels["hd"]
    # 8-bit +/-5 V: one bin is 10/256 = 0.0390625 V wide.  Both hidden analog
    # values fall in bin 128, so the delivered code-center window is identical.
    lsb = 10.0 / 256.0
    v_a, v_b = 0.01, 0.02
    code_a, sat_a = adc_quantize_code(v_a, -5.0, 5.0, 8)
    code_b, sat_b = adc_quantize_code(v_b, -5.0, 5.0, 8)
    assert code_a == code_b == 128
    assert not sat_a and not sat_b
    block_a = _slot_block(codes=code_a, hidden_value=v_a)
    block_b = _slot_block(codes=code_b, hidden_value=v_b)
    ev_a = make_window_event(channel, block_a, FULL, _source(0))
    ev_b = make_window_event(channel, block_b, FULL, _source(0))
    assert ev_a.valid and ev_b.valid
    assert ev_a.value == pytest.approx(ev_b.value, rel=0.0, abs=1e-15)
    assert ev_a.value == pytest.approx(adc_code_center(128, -5.0, 5.0, 8))
    assert window_control_value(ev_a, 2.0, 0.1) == pytest.approx(
        window_control_value(ev_b, 2.0, 0.1), rel=0.0, abs=1e-15
    )
    # One hidden value crosses the quantization boundary -> code 129 and the
    # delivered control input changes.
    v_c = -5.0 + 129.5 * lsb + 1e-3
    code_c, sat_c = adc_quantize_code(v_c, -5.0, 5.0, 8)
    assert code_c == 129 and not sat_c
    ev_c = make_window_event(channel, _slot_block(codes=code_c, hidden_value=v_c), FULL, _source(0))
    assert ev_c.valid
    assert ev_c.value == pytest.approx(adc_code_center(129, -5.0, 5.0, 8))
    assert ev_c.value > ev_a.value
    assert window_control_value(ev_c, 2.0, 0.1) > window_control_value(ev_a, 2.0, 0.1)


def test_invalid_window_never_schedules() -> None:
    run = _prepared()
    channel = run.channels["hd"]
    cases = [
        (_slot_block(missing=True), "missing_samples"),
        (_slot_block(saturated=True), "saturated_samples"),
        (
            _slot_block(),
            "missing_codes",
        ),
    ]
    # Missing codes case: digital window cannot fall back to hidden voltage.
    no_codes = _slot_block()
    no_codes["samples"]["codes"] = [None] * 40
    cases[2] = (no_codes, "missing_codes")
    for block, expected_reason in cases:
        event = make_window_event(channel, block, FULL, _source(0))
        assert event.valid is False
        assert event.value is None
        assert event.reason and expected_reason in event.reason
        assert event.triggers_control is False
        # Invalid value is never treated as zero.
        assert window_control_value(event, 2.0, 0.1) is None
        assert event.to_dict()["value"] is None
    # Invalid calibration marks the window invalid and never schedules.
    cal_bad = copy.deepcopy(channel.calibration)
    cal_bad["valid"] = False
    cal_bad["invalid_reason"] = "calibration_expired"
    bad_channel = copy.copy(channel)
    object.__setattr__(bad_channel, "calibration", cal_bad)
    event = make_window_event(bad_channel, _slot_block(), FULL, _source(0))
    assert event.valid is False and event.value is None
    assert event.reason == "calibration_expired"
    assert event.triggers_control is False
    assert window_control_value(event, 1.0, 0.0) is None

    # Calibration review required also blocks control eligibility.
    class _Decision:
        calibration_status = "review_required"

    class _ReviewChannel:
        receiver_id = "hd"
        unit = "voltage"
        quantized = True
        adc = copy.deepcopy(channel.adc)
        calibration = copy.deepcopy(channel.calibration)
        run_plan = channel.run_plan
        decision = _Decision()

    review_ev = make_window_event(_ReviewChannel(), _slot_block(), FULL, _source(0))
    assert review_ev.valid is False
    assert review_ev.reason == "calibration_review_required"
    assert review_ev.triggers_control is False
    assert window_control_value(review_ev, 1.0, 0.0) is None


def test_delivery_delays_two_channels_sampleblock_timestamp_and_integration() -> None:
    # 83 ns receiver-chain delay plus 2 ns ADC latency = 85 ns after slot end.
    run83 = _prepared(delivery_latency_s=83e-9)
    ch83 = run83.channels["hd"]
    assert ch83.run_plan.delivery_latency_s == pytest.approx(85e-9)
    ev83 = make_window_event(ch83, _slot_block(slot=0, codes=128), FULL, _source(0))
    assert ev83.chain_delay_s == pytest.approx(83e-9)
    assert ev83.adc_latency_s == pytest.approx(2e-9)
    assert ev83.measured_s == pytest.approx(40e-9)
    assert ev83.available_s == pytest.approx(125e-9)
    table = delivery_timetable(
        source_slot=0,
        slot_period_s=PERIOD,
        last_dependent_sample_s=39e-9,
        adc_delay_s=2e-9,
        chain_delay_s=83e-9,
        control_delay_s=0.0,
    )
    assert ev83.available_s == pytest.approx(table["available_s"])
    assert table["target_slot"] == 4
    assert table["target_slot_start_s"] == pytest.approx(160e-9)

    # A SampleBlock whose delivery_times_s already include ADC latency must not
    # have ADC latency added a second time.
    run = _prepared(delivery_latency_s=3e-9)
    ch = run.channels["hd"]
    n = 40
    t = np.arange(slot := 0, n, dtype=float) * 1e-9
    codes = np.full(n, 130, dtype=np.int64)
    block = SampleBlock(
        indices=np.arange(n, dtype=np.int64),
        nominal_times=t.copy(),
        actual_times=t,
        analog_v=np.full(n, 0.1, dtype=float),
        observation_v=np.full(n, 0.1, dtype=float),
        codes=codes,
        missing=np.zeros(n, dtype=bool),
        saturated=np.zeros(n, dtype=bool),
        low=-5.0,
        high=5.0,
        bits=8,
        encoding="synthetic_equal_width",
        delivery_times_s=t + 2e-9,
        clock_name="clock",
        clock_version="clock_v1",
        jitter_source="none",
        unit="V",
    )
    ev = make_window_event(ch, block, FULL, _source(0))
    assert ev.valid
    assert ev.measured_s == pytest.approx(40e-9)
    assert ev.available_s == pytest.approx(45e-9)
    assert ev.available_s == pytest.approx(ev.measured_s + 3e-9 + 2e-9, abs=1e-18)
    # Jittered last dependent sample later than slot end moves completion time.
    late = copy.deepcopy(block)
    late_times = t.copy()
    late_times[-1] = 40.5e-9
    late_block = SampleBlock(
        indices=late.indices,
        nominal_times=late.nominal_times,
        actual_times=late_times,
        analog_v=late.analog_v,
        observation_v=late.observation_v,
        codes=late.codes,
        missing=late.missing,
        saturated=late.saturated,
        low=late.low,
        high=late.high,
        bits=late.bits,
        encoding=late.encoding,
        delivery_times_s=late_times + 2e-9,
        clock_name=late.clock_name,
        clock_version=late.clock_version,
        jitter_source="jitter",
        unit=late.unit,
    )
    # Window [0, 40) ns excludes the 40.5 ns sample from dependent ids; the
    # completion time then stays at slot end, not jitter from outside.
    ev_late = make_window_event(ch, late_block, FULL, _source(0))
    assert ev_late.valid
    assert ev_late.measured_s == pytest.approx(40e-9)
    # Including it in an absolute window moves the completion time to 40.5 ns.
    abs_window = {"name": "wide", "start_s": 0.0, "stop_s": 45e-9, "integration": "rectangular"}
    ev_wide = make_window_event(ch, late_block, abs_window, _source(0))
    assert ev_wide.measured_s == pytest.approx(40.5e-9)
    assert ev_wide.available_s == pytest.approx(45.5e-9)

    # Session integration: pending windows are delivered at the next slot
    # boundary after available_s, before that slot's optical events, and
    # survive checkpoint serialization.
    slot_run = _prepared(delivery_latency_s=3e-9, slots=4)
    session = open_session(slot_run)
    transitions = []
    for _ in range(3):
        tr = advance(session)
        session = tr.session
        transitions.append(tr)
    # available_s = 45 ns; boundary 40 ns is too early, boundary 80 ns delivers.
    assert transitions[0].engineering["delivered_windows"] == []
    assert transitions[1].engineering["delivered_windows"] == []
    delivered = transitions[2].engineering["delivered_windows"]
    slots_delivered = {int(item["slot"]) for item in delivered}
    assert slots_delivered == {0}
    for item in delivered:
        assert item["channel"] == "hd"
        assert item["valid"] is True
        assert item["triggers_control"] is False  # no explicit binding in shortcut
        assert item["available_s"] == pytest.approx(45e-9)
        assert item["window_name"] in {"full", "inner"}
    # Checkpoint round trip preserves pending/delivered window state.
    state_after_two = transitions[1].session.engineering_state
    extra = json.loads(json.dumps(serialize_lab_state(state_after_two)))
    restored = deserialize_lab_state(state_after_two.state.copy(), extra)
    assert restored.delivered_window_ids == set(state_after_two.delivered_window_ids)
    assert len(restored.pending_windows) == len(state_after_two.pending_windows)
    assert {w["event_id"] for w in restored.pending_windows} == {
        w["event_id"] for w in state_after_two.pending_windows
    }

    # Two-channel delivery timing: primary and secondary both emit window
    # events with their own channel identity, not merged.
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    proj = copy.deepcopy(doc["project"])
    proj["network"]["instances"] = [
        {
            "id": "src_a",
            "kind": "coherent",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"alpha": [1.0, 0.0]},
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
            "params": {"alpha": [1.0, 0.0]},
        },
        {
            "id": "hd_b",
            "kind": "homodyne",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"phi": 0.0},
        },
    ]
    proj["network"]["connections"] = [
        {"id": "w0", "source": ["src_a", "out"], "target": ["hd_a", "in"]},
        {"id": "w1", "source": ["src_b", "out"], "target": ["hd_b", "in"]},
    ]
    eng = copy.deepcopy(doc["engineering"])
    eng["delays"] = {}
    eng["receivers"] = {
        "hd_a": copy.deepcopy(eng["receivers"]["hd"]),
        "hd_b": copy.deepcopy(eng["receivers"]["hd"]),
    }
    run2 = prepare_engineering_run(proj, _settings(4), None, None, eng)
    assert set(run2.channels) == {"hd_a", "hd_b"}
    state = initialize_lab_engineering_state(run2)
    step = advance_lab_engineering(
        run2,
        state,
        0,
        {"hd_a": 0.5, "hd_b": 0.5},
        slot_end_s=PERIOD,
    )
    pending = step.state.pending_windows
    assert {w["channel"] for w in pending} == {"hd_a", "hd_b"}
    # Same value/block shape but different channel sources stay distinct.
    ids = [w["event_id"] for w in pending]
    assert len(ids) == len(set(ids)) == 4
    assert all(not w["triggers_control"] for w in pending)
    assert all(w["available_s"] == pytest.approx(45e-9) for w in pending)


def test_explicit_signal_binding_marks_only_bound_channel_eligible() -> None:
    p8 = Path(__file__).resolve().parent / "fixtures" / "p8"
    doc = json.loads((p8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    run = prepare_engineering_run(doc, _settings(4))
    assert run.signal_plan is not None
    bindings = {
        (b["channel"], b["window_name"], b["binding_id"])
        for b in run.signal_plan.window_control_bindings
    }
    assert ("hd1", "full", "b_phase") in bindings
    assert ("hd1", "inner", "b_phase") in bindings
    assert all(channel == "hd1" for channel, _w, _b in bindings)
    session = open_session(run)
    transitions = []
    for _ in range(3):
        tr = advance(session)
        session = tr.session
        transitions.append(tr)
    delivered = transitions[2].engineering["delivered_windows"]
    by_key = {(item["channel"], item["window_name"]): item for item in delivered}
    assert set(by_key) == {
        ("hd1", "full"),
        ("hd1", "inner"),
        ("hd2", "full"),
        ("hd2", "inner"),
    }
    for name in ("full", "inner"):
        bound = by_key[("hd1", name)]
        unbound = by_key[("hd2", name)]
        assert bound["valid"] is True and unbound["valid"] is True
        assert bound["triggers_control"] is True
        assert bound["binding_id"] == "b_phase"
        assert unbound["triggers_control"] is False
        assert unbound["binding_id"] is None
        assert window_control_value(bound, 2.0, 0.1) is not None
        assert window_control_value(unbound, 2.0, 0.1) is None
        assert bound["available_s"] == pytest.approx(45e-9)
        assert unbound["available_s"] == pytest.approx(45e-9)
        assert bound["source"]["session_identity"]
        assert bound["hidden"] is False


def _schedule_binding(**overrides: Any) -> dict[str, Any]:
    binding: dict[str, Any] = {
        "binding_id": "b_phase",
        "channel": "hd1",
        "window_name": "full",
        "target_instance": "pm1",
        "target_param": "theta",
        "controller_gain": 2.0,
        "controller_offset": 0.1,
        "computation_delay_s": 0.0,
        "driver_delay_s": 0.0,
        "period_s": PERIOD,
        "hold": "slot_hold",
        "policy_version": "v1",
    }
    binding.update(overrides)
    return binding


def _schedule_delivered(
    *, slot: int = 0, available_s: float = 40e-9, **overrides: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_id": f"ev-{slot}",
        "source": {"experiment_id": "exp"},
        "setting": "default",
        "round": 0,
        "channel": "hd1",
        "slot": slot,
        "window_name": "full",
        "value": 0.25,
        "unit": "V",
        "calibration_version": "synthetic-v1",
        "valid": True,
        "reason": "",
        "triggers_control": True,
        "binding_id": "b_phase",
        "available_s": available_s,
    }
    payload.update(overrides)
    return payload


def test_schedule_window_control_boundaries_limit_and_issuance_slot() -> None:
    binding = _schedule_binding()
    cases = [
        # source_slot, driver_delay_s, available_s, expected target_slot
        (0, 0.0, 40e-9, 1),
        (0, 40e-9, 40e-9, 2),
        (0, 50e-9, 43e-9, 3),
        (0, 120e-9, 40e-9, 4),
        (1, 0.0, 80e-9, 2),
        (2, 0.0, 120e-9, 3),
    ]
    for source_slot, delay_s, available_s, expected in cases:
        scheduled = schedule_window_control(
            _schedule_binding(driver_delay_s=delay_s),
            _schedule_delivered(slot=source_slot, available_s=available_s),
        )
        assert scheduled is not None
        assert scheduled.target_slot == expected

    started = time.perf_counter()
    with pytest.raises(WindowControlError) as huge:
        schedule_window_control(
            _schedule_binding(driver_delay_s=1e15), _schedule_delivered()
        )
    elapsed = time.perf_counter() - started
    assert huge.value.code == "target_slot_too_large"
    assert elapsed < 0.5

    with pytest.raises(WindowControlError) as huge_target:
        schedule_window_control(
            binding, _schedule_delivered(), {"required_target_slot": 10**7}
        )
    assert huge_target.value.code == "target_slot_too_large"

    with pytest.raises(WindowControlError) as late:
        schedule_window_control(binding, _schedule_delivered(), issuance_slot=2)
    assert late.value.code == "control_arrives_late"
    assert late.value.details["target_slot"] == 1
    assert late.value.details["issuance_slot"] == 2

    allowed = schedule_window_control(binding, _schedule_delivered(), issuance_slot=1)
    assert allowed is not None
    assert allowed.target_slot == 1
    assert allowed.issuance_slot == 1
