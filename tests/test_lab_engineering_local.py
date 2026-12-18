"""P6-3 local refinement (V11b) tests.

Compares checkpoint-based local waveform refinement with same-model full
recomputation, checks feedback downstream updates, offline diagnostics and
grid-change pairing declarations.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.lab.engineering_local import (
    LocalRefinementError,
    full_engineering_feedback,
    recompute_engineering_feedback,
    recompute_lab_engineering_full,
    recompute_lab_engineering_range,
)
from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    build_response_model,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    serialize_lab_state,
)
from cvsim.tdm.digitizer import AdcSpec
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    advance_engineering,
    initialize_engineering_state,
)
from cvsim.tdm.response import ResponsePlan
from cvsim.tdm.timebase import SampleClock, sample_times

P5 = Path(__file__).resolve().parent / "fixtures" / "p5"
PERIOD = 40e-9


def _doc() -> dict[str, Any]:
    return json.loads((P5 / "receiver.json").read_text(encoding="utf-8"))


def _prepared():
    doc = _doc()
    doc["engineering"]["storage"] = {"retain_waveforms": True, "history": "windowed"}
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return prepare_engineering_run(
        doc["project"], settings, None, None, doc["engineering"]
    )


def _prepared_custom(
    *,
    slot_controls: bool = False,
    adc: bool = False,
    visible: bool = False,
):
    doc = _doc()
    engineering = doc["engineering"]
    engineering["storage"] = {"retain_waveforms": True, "history": "windowed"}
    if slot_controls:
        engineering["slot_controls"] = [
            {"slot": 0, "effective_s": 50e-9, "target": "hd", "flip_phase": True}
        ]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    run = prepare_engineering_run(
        doc["project"], settings, None, None, engineering
    )
    if adc:
        # engineering receiver binding does not accept an `adc` field yet;
        # inject the supported channel-level ADC specification directly.
        spec = AdcSpec(
            bits=8,
            vmin=-5.0,
            vmax=5.0,
            encoding="synthetic_equal_width",
            saturation=True,
            delivery_latency_s=0.0,
        )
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
    if visible:
        channel = run.channels[run.primary]
        plan = replace(
            channel.run_plan,
            visible_prior=GaussianState.squeezed(0.3),
            visible_H=np.array([[1.0, 0.0]]),
        )
        run = replace(
            run,
            channels={
                **run.channels,
                run.primary: replace(channel, run_plan=plan),
            },
        )
    return run


def _prepared_with_sample_period(period_s: float):
    doc = _doc()
    doc["engineering"]["storage"] = {"retain_waveforms": True, "history": "windowed"}
    doc["engineering"]["time_base"]["sample_rate_hz"] = 1.0 / period_s
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return prepare_engineering_run(
        doc["project"], settings, None, None, doc["engineering"]
    )


def _samples_map(slots: int) -> dict[int, dict[str, float]]:
    return {
        slot: {"hd": 0.3 + 0.1 * slot + 0.05 * ((-1) ** slot)}
        for slot in range(slots)
    }


def _run_lab_base(run, slots: int, samples_map):
    state = initialize_lab_engineering_state(run)
    checkpoints: dict[int, Any] = {}
    records: list[dict[str, Any]] = []
    windows: list[dict[str, Any]] = []
    waveforms: list[dict[str, Any]] = []
    controls: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    visible = None
    for slot in range(slots):
        checkpoints[slot] = state.copy()
        step = advance_lab_engineering(
            run,
            state,
            slot,
            samples_map[slot],
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
        records.extend(step.records)
        windows.extend(step.windows)
        waveforms.extend(step.waveforms)
        controls.extend(step.controls)
        events.extend(step.events)
        visible = step.visible
    checkpoints[slots] = state.copy()
    return {
        "state": state,
        "checkpoints": checkpoints,
        "records": records,
        "windows": windows,
        "waveforms": waveforms,
        "controls": controls,
        "events": events,
        "visible": visible,
    }


def _state_signature(state) -> str:
    return json.dumps(serialize_lab_state(state), sort_keys=True)


def test_local_waveform_recompute_matches_full_same_model() -> None:
    run = _prepared()
    samples = _samples_map(6)
    base = _run_lab_base(run, 6, samples)
    checkpoints_before = copy.deepcopy(
        {k: _state_signature(v) for k, v in base["checkpoints"].items()}
    )
    local = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        mode="offline",
    )
    full = recompute_lab_engineering_full(
        run,
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
    )
    assert local.mode == "offline"
    assert local.original_unchanged is True
    assert local.checkpoint_used == 2
    assert local.recomputed_from_slot == 2
    assert local.reused_prefix_slots == 2
    assert local.fallback_reason is None
    assert local.derived_id and local.derived_id != full.derived_id
    assert local.records == full.records
    assert local.windows == full.windows
    assert local.waveforms == full.waveforms
    assert local.controls == full.controls
    assert local.events == full.events
    assert local.visible == full.visible
    assert _state_signature(local.state) == _state_signature(full.state)
    # Same-model local recompute delivers exactly the records that the
    # uninterrupted run delivered while processing slots >= 2 (including the
    # slot-1 record that was still pending at the slot-2 checkpoint).
    assert list(local.records) == base["records"][1:]
    assert local.pairing["paired"] is True
    assert local.pairing["paired_slots"] == [2, 3, 4, 5]
    assert local.pairing["unpaired_slots"] == []
    # Original checkpoints and base result are untouched by offline refinement.
    assert {
        k: _state_signature(v) for k, v in base["checkpoints"].items()
    } == checkpoints_before


def test_local_grid_change_marks_unpaired_range_and_preserves_original() -> None:
    run = _prepared()
    samples = _samples_map(5)
    base = _run_lab_base(run, 5, samples)
    base_state_sig = _state_signature(base["state"])
    channel = run.channels["hd"]
    fine_clock = SampleClock(
        name="fine",
        period_s=0.25e-9,
        origin_s=channel.clock.origin_s,
        drift=channel.clock.drift,
        jitter=dict(channel.clock.jitter),
        missing=channel.clock.missing,
        source="synthetic",
        version="clock_v1",
    )
    old_grid = sample_times(channel.clock, 2 * PERIOD, 3 * PERIOD)
    new_grid = sample_times(fine_clock, 2 * PERIOD, 3 * PERIOD)
    assert new_grid.count > old_grid.count
    new_plan = replace(
        channel.response_plan,
        dt=fine_clock.period_s,
    )
    overrides = {
        "hd": {
            "clock": fine_clock,
            "response_plan": new_plan,
            "points_per_slot": new_grid.count,
        }
    }
    local = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=4,
        ideal_samples_by_slot=samples,
        channel_overrides=overrides,
        mode="offline",
    )
    assert local.original_unchanged is True
    assert _state_signature(base["state"]) == base_state_sig
    assert local.pairing["paired"] is False
    assert local.pairing["grid_changed"] is True
    assert local.pairing["paired_slots"] == []
    assert local.pairing["unpaired_slots"] == [2, 3]
    assert local.pairing["independent_branch"] is True
    assert local.pairing["reason"] == "grid_changed_no_common_noise_process"
    # Refined waveform uses the finer grid; original run keeps the old grid.
    assert local.waveforms
    refined_slot2 = next(w for w in local.waveforms if w["slot"] == 2)
    base_slot2 = next(w for w in base["waveforms"] if w["slot"] == 2)
    assert refined_slot2["sample_count"] > base_slot2["sample_count"]
    assert "filter_history_reset" in local.pairing["diagnostics"]
    # A segmented full run with the same override boundary matches the local run.
    full = recompute_lab_engineering_full(
        run,
        start_slot=2,
        stop_slot=4,
        ideal_samples_by_slot=samples,
        channel_overrides=overrides,
    )
    assert local.records == full.records
    assert local.waveforms == full.waveforms
    assert _state_signature(local.state) == _state_signature(full.state)


def test_local_recompute_checkpoint_selection_and_fallback() -> None:
    run = _prepared()
    samples = _samples_map(5)
    base = _run_lab_base(run, 5, samples)
    # A checkpoint slightly earlier than start_slot is advanced with the
    # unchanged base model before the local range starts.
    early = {1: base["checkpoints"][1]}
    local = recompute_lab_engineering_range(
        run,
        early,
        start_slot=2,
        stop_slot=5,
        ideal_samples_by_slot=samples,
    )
    assert local.checkpoint_used == 1
    assert local.recomputed_from_slot == 2
    assert local.reused_prefix_slots == 2
    full = recompute_lab_engineering_full(
        run, start_slot=2, stop_slot=5, ideal_samples_by_slot=samples
    )
    assert local.records == full.records
    assert _state_signature(local.state) == _state_signature(full.state)

    # No usable checkpoint before start_slot: explicit full fallback from 0.
    late_only = {4: base["checkpoints"][4]}
    fallback = recompute_lab_engineering_range(
        run,
        late_only,
        start_slot=2,
        stop_slot=5,
        ideal_samples_by_slot=samples,
    )
    assert fallback.mode == "full_fallback"
    assert fallback.fallback_reason == "no_checkpoint_before_start"
    assert fallback.checkpoint_used is None
    assert fallback.recomputed_from_slot == 0
    assert fallback.reused_prefix_slots == 0
    assert fallback.records == full.records
    assert _state_signature(fallback.state) == _state_signature(full.state)
    # Invalid range/samples rejected explicitly.
    with pytest.raises(LocalRefinementError):
        recompute_lab_engineering_range(
            run,
            base["checkpoints"],
            start_slot=3,
            stop_slot=3,
            ideal_samples_by_slot=samples,
        )
    with pytest.raises(LocalRefinementError):
        recompute_lab_engineering_range(
            run,
            base["checkpoints"],
            start_slot=2,
            stop_slot=4,
            ideal_samples_by_slot={0: samples[0]},
        )


def _feedback_plan() -> tuple[EngineeringRunPlan, dict[int, dict[str, float]]]:
    plan = EngineeringRunPlan(
        slot_period_s=PERIOD,
        delivery_latency_s=3e-9,
        control_latency_s=7e-9,
        control_enabled=True,
        control_gain=1.0,
        control_offset=0.0,
        control_kind="phase",
        seed=5,
        repeat=0,
        device="hd",
        external_meta={slot: {"mean": 0.0, "variance": 0.0} for slot in range(8)},
    )
    samples = {slot: {"hd": 0.2 + 0.1 * slot} for slot in range(8)}
    plan = replace(
        plan,
        external_samples={slot: samples[slot]["hd"] for slot in range(8)},
    )
    return plan, samples


def _run_feedback_base(plan, slots: int):
    state = initialize_engineering_state(plan)
    checkpoints = {}
    public: list[dict[str, Any]] = []
    controls: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    for slot in range(slots):
        checkpoints[slot] = state.copy()
        step = advance_engineering(plan, state)
        state = step.state
        public.extend(step.public_records)
        controls.extend(step.control_events)
        events.extend(step.events)
    checkpoints[slots] = state.copy()
    return state, checkpoints, public, controls, events


def test_feedback_refinement_updates_all_downstream_controls() -> None:
    plan, samples = _feedback_plan()
    base_state, checkpoints, base_public, base_controls, base_events = _run_feedback_base(
        plan, 7
    )
    # Change the ideal record at slot 2; later deliveries and controls must update.
    modified = copy.deepcopy(samples)
    modified[2]["hd"] = 1.75
    local = recompute_engineering_feedback(
        plan,
        checkpoints,
        start_slot=2,
        stop_slot=7,
        external_samples={slot: modified[slot]["hd"] for slot in range(2, 7)},
    )
    full = full_engineering_feedback(
        plan,
        start_slot=2,
        stop_slot=7,
        external_samples={slot: modified[slot]["hd"] for slot in range(2, 7)},
    )
    assert local.mode == "local"
    assert local.checkpoint_used == 2
    assert local.recomputed_from_slot == 2
    assert local.reused_prefix_slots == 2
    assert local.fallback_reason is None
    assert local.public_records == full.public_records
    assert local.controls == full.controls
    assert local.events == full.events
    assert local.state.slot == full.state.slot == 7
    assert local.state.public_records == full.state.public_records
    assert local.state.effective_controls == full.state.effective_controls
    assert local.state.pending_controls == full.state.pending_controls
    # Downstream controls after slot 2 differ from the base trajectory.
    local_after = [
        (c["source_record"], c["value"])
        for c in local.controls
        if c["source_record"].endswith(":2") or c["source_record"].endswith(":3")
    ]
    base_after = [
        (c["source_record"], c["value"])
        for c in base_controls
        if c["source_record"].endswith(":2") or c["source_record"].endswith(":3")
    ]
    assert local_after != base_after
    # Controls derived from slots before the modified slot remain unchanged
    # (the slot-1 control is delivered inside the recomputed slot-2 step and
    # keeps its prefix value).
    base_by_record = {c["source_record"]: c for c in base_controls}
    local_before = [c for c in local.controls if c["source_record"].endswith((":0", ":1"))]
    assert local_before
    for ctrl in local_before:
        assert ctrl == base_by_record[ctrl["source_record"]]
    # Controls from slot 2 onward are present: the refined path updated all
    # downstream events within the recomputed range.
    assert any(c["source_record"].endswith(":2") for c in local.controls)
    assert any(e["kind"] == "control_effective" and e["slot"] >= 3 for e in local.events)


def test_feedback_refinement_falls_back_without_checkpoint() -> None:
    plan, samples = _feedback_plan()
    _, checkpoints, _, _, _ = _run_feedback_base(plan, 6)
    modified = {slot: samples[slot]["hd"] for slot in range(6)}
    modified[2] = 1.75
    local = recompute_engineering_feedback(
        plan,
        {5: checkpoints[5]},
        start_slot=2,
        stop_slot=6,
        external_samples={slot: modified[slot] for slot in range(2, 6)},
    )
    assert local.mode == "full_fallback"
    assert local.fallback_reason == "no_checkpoint_before_start"
    assert local.checkpoint_used is None
    assert local.recomputed_from_slot == 0
    full = full_engineering_feedback(
        plan,
        start_slot=2,
        stop_slot=6,
        external_samples={slot: modified[slot] for slot in range(2, 6)},
    )
    assert local.public_records == full.public_records
    assert local.controls == full.controls
    assert local.state.effective_controls == full.state.effective_controls
    assert local.state.pending_controls == full.state.pending_controls


def test_grid_change_40ns_to_60ns_at_start_slot_zero_is_detected() -> None:
    run = _prepared_with_sample_period(40e-9)
    samples = _samples_map(4)
    channel = run.channels["hd"]
    new_clock = SampleClock(
        name=channel.clock.name,
        period_s=60e-9,
        origin_s=channel.clock.origin_s,
        drift=channel.clock.drift,
        jitter=dict(channel.clock.jitter),
        missing=channel.clock.missing,
        source=channel.clock.source,
        version=channel.clock.version,
    )
    new_plan = replace(channel.response_plan, dt=60e-9, fc_hz=1e6)
    overrides = {"hd": {"clock": new_clock, "response_plan": new_plan}}
    checkpoints = {0: initialize_lab_engineering_state(run)}
    local = recompute_lab_engineering_range(
        run,
        checkpoints,
        start_slot=0,
        stop_slot=2,
        ideal_samples_by_slot=samples,
        channel_overrides=overrides,
    )
    assert local.pairing["grid_changed"] is True
    assert local.pairing["paired"] is False
    assert local.pairing["independent_branch"] is True
    assert local.pairing["unpaired_slots"] == [0, 1]
    assert "grid_resampled" in local.pairing["diagnostics"]
    full = recompute_lab_engineering_full(
        run,
        start_slot=0,
        stop_slot=2,
        ideal_samples_by_slot=samples,
        channel_overrides=overrides,
    )
    assert local.records == full.records
    assert local.windows == full.windows
    assert local.waveforms == full.waveforms
    assert _state_signature(local.state) == _state_signature(full.state)


def test_response_plan_override_rebuilds_full_model_and_validates_inputs() -> None:
    run = _prepared()
    samples = _samples_map(8)
    base = _run_lab_base(run, 6, samples)
    channel = run.channels["hd"]
    identity_plan = ResponsePlan(
        kind="identity",
        dt=channel.clock.period_s,
        dc_gain=1.0,
        unit=channel.response_plan.unit,
    )
    expected_identity = build_response_model(identity_plan)
    local = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=4,
        ideal_samples_by_slot=samples,
        channel_overrides={"hd": {"response_plan": identity_plan}},
    )
    assert local.waveforms
    overridden_blocks = [block for block in local.waveforms if block["slot"] >= 2]
    assert overridden_blocks
    for block in overridden_blocks:
        response = block["response"]
        assert response == expected_identity
        assert response["kind"] == "identity"
        assert response["pole"] is None
        assert response["fc_hz"] is None
        assert response["tail_samples"] == 0
        assert response["delay_samples"] == 0
        assert response["version"] == channel.response_plan.version
        assert response["content_hash"] != channel.response_model["content_hash"]

    delayed_plan = replace(
        channel.response_plan,
        kind="single_pole",
        fc_hz=50e6,
        delay_s=2e-9,
    )
    expected_delayed = build_response_model(delayed_plan)
    local_delayed = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=4,
        ideal_samples_by_slot=samples,
        channel_overrides={"hd": {"response_plan": delayed_plan}},
    )
    assert local_delayed.waveforms
    delayed_blocks = [
        block for block in local_delayed.waveforms if block["slot"] >= 2
    ]
    assert delayed_blocks
    assert delayed_blocks[0]["response"] == expected_delayed
    response = delayed_blocks[0]["response"]
    assert response["kind"] == "single_pole"
    assert response["pole"] == pytest.approx(delayed_plan.pole)
    assert response["tail_samples"] == 1
    assert response["delay_samples"] == 2
    assert response["content_hash"] == expected_delayed["content_hash"]

    for bad_channel, expected_code in (
        ({"response_plan": None}, "invalid_response_plan"),
        ({"response_plan": "single_pole"}, "invalid_response_plan"),
        ({"clock": {"period_s": 1e-9}}, "invalid_clock_override"),
        ({"clock": None}, "invalid_clock_override"),
        ({"adc": "8bit"}, "invalid_adc_override"),
        ({"adc": {"bits": 8}}, "invalid_adc_override"),
    ):
        with pytest.raises(LocalRefinementError) as exc:
            recompute_lab_engineering_range(
                run,
                base["checkpoints"],
                start_slot=2,
                stop_slot=4,
                ideal_samples_by_slot=samples,
                channel_overrides={"hd": bad_channel},
            )
        assert exc.value.code == expected_code


def test_clock_origin_and_drift_overrides_align_state_and_match_full() -> None:
    run = _prepared()
    samples = _samples_map(8)
    base = _run_lab_base(run, 6, samples)
    channel = run.channels["hd"]
    origin_clock = SampleClock(
        name="origin-clock",
        period_s=1e-9,
        origin_s=2e-9,
        drift=0.0,
        source="synthetic",
        version="clock_v1",
    )
    origin_overrides = {"hd": {"clock": origin_clock}}
    local_origin = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        channel_overrides=origin_overrides,
    )
    full_origin = recompute_lab_engineering_full(
        run,
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        channel_overrides=origin_overrides,
    )
    assert local_origin.pairing["grid_changed"] is True
    assert local_origin.records == full_origin.records
    assert local_origin.windows == full_origin.windows
    assert local_origin.waveforms == full_origin.waveforms
    assert _state_signature(local_origin.state) == _state_signature(
        full_origin.state
    )
    origin_state = local_origin.state.progress["hd"].response_state
    assert origin_state is not None
    assert origin_state.last_time_s == pytest.approx(
        origin_state.sample_index * channel.response_plan.dt
    )

    drift_clock = SampleClock(
        name="drift-clock",
        period_s=1e-9,
        origin_s=2e-9,
        drift=0.01,
        source="synthetic",
        version="clock_v1",
    )
    drift_overrides = {"hd": {"clock": drift_clock}}
    local_drift = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        channel_overrides=drift_overrides,
    )
    full_drift = recompute_lab_engineering_full(
        run,
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        channel_overrides=drift_overrides,
    )
    assert local_drift.records == full_drift.records
    assert local_drift.windows == full_drift.windows
    assert local_drift.waveforms == full_drift.waveforms
    assert _state_signature(local_drift.state) == _state_signature(
        full_drift.state
    )
    assert local_drift.waveforms
    drift_model = local_drift.waveforms[-1]["response"]
    assert drift_model["dt"] == pytest.approx(1.01e-9, rel=1e-12)
    drift_state = local_drift.state.progress["hd"].response_state
    assert drift_state is not None
    assert drift_state.last_time_s == pytest.approx(
        drift_state.sample_index * drift_model["dt"], rel=1e-12
    )
    # An explicit response plan whose dt disagrees with the drifted clock is
    # rejected with a stable LocalRefinementError code, never a bare ResponseError.
    with pytest.raises(LocalRefinementError) as exc:
        recompute_lab_engineering_range(
            run,
            base["checkpoints"],
            start_slot=2,
            stop_slot=6,
            ideal_samples_by_slot=samples,
            channel_overrides={
                "hd": {
                    "clock": drift_clock,
                    "response_plan": channel.response_plan,
                }
            },
        )
    assert exc.value.code == "response_clock_incompatible"


def test_mismatched_checkpoint_keys_rejected_for_lab_and_feedback() -> None:
    run = _prepared()
    samples = _samples_map(5)
    base = _run_lab_base(run, 5, samples)
    with pytest.raises(LocalRefinementError) as exc:
        recompute_lab_engineering_range(
            run,
            {2: base["checkpoints"][1]},
            start_slot=2,
            stop_slot=5,
            ideal_samples_by_slot=samples,
        )
    assert exc.value.code == "checkpoint_slot_mismatch"

    plan, feedback_samples = _feedback_plan()
    _, checkpoints, _, _, _ = _run_feedback_base(plan, 5)
    with pytest.raises(LocalRefinementError) as exc:
        recompute_engineering_feedback(
            plan,
            {2: checkpoints[1]},
            start_slot=2,
            stop_slot=5,
            external_samples={
                slot: feedback_samples[slot]["hd"] for slot in range(2, 5)
            },
        )
    assert exc.value.code == "checkpoint_slot_mismatch"


def test_local_recompute_nonempty_controls_and_visible_posterior() -> None:
    run = _prepared_custom(slot_controls=True, visible=True)
    # Constant samples keep repeated singular visible observations consistent.
    samples = {slot: {"hd": 0.4} for slot in range(6)}
    base = _run_lab_base(run, 6, samples)
    assert base["controls"]
    assert any(e["kind"] == "control_effective" for e in base["events"])
    assert base["visible"] is not None
    assert base["visible"]["status"] == "available"
    assert base["visible"]["mean"]
    assert base["visible"]["covariance"]
    local = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        mode="feedforward",
    )
    full = recompute_lab_engineering_full(
        run,
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
    )
    assert local.controls and full.controls
    assert local.events and full.events
    assert local.visible is not None and full.visible is not None
    assert local.controls == full.controls
    assert local.events == full.events
    assert local.visible == full.visible
    assert local.records == full.records
    assert local.windows == full.windows
    assert local.waveforms == full.waveforms
    assert _state_signature(local.state) == _state_signature(full.state)


def test_local_recompute_nonempty_adc_controls_and_visible() -> None:
    run = _prepared_custom(slot_controls=True, adc=True, visible=True)
    assert run.channels["hd"].quantized is True
    samples = _samples_map(6)
    base = _run_lab_base(run, 6, samples)
    assert base["controls"]
    assert base["visible"] is not None
    assert base["visible"]["status"] == "posterior_unavailable"
    assert base["windows"] and all(w["quantized"] for w in base["windows"])
    assert base["waveforms"] and all(w["quantized"] for w in base["waveforms"])
    local = recompute_lab_engineering_range(
        run,
        base["checkpoints"],
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        mode="feedforward",
    )
    full = recompute_lab_engineering_full(
        run,
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=samples,
    )
    assert local.controls and full.controls
    assert local.visible is not None and full.visible is not None
    assert local.windows and all(w["quantized"] for w in local.windows)
    assert local.waveforms and all(w["quantized"] for w in local.waveforms)
    assert all(
        len(w["samples"]["codes"]) == w["sample_count"]
        for w in local.waveforms
    )
    assert local.controls == full.controls
    assert local.events == full.events
    assert local.visible == full.visible
    assert local.records == full.records
    assert local.windows == full.windows
    assert local.waveforms == full.waveforms
    assert _state_signature(local.state) == _state_signature(full.state)


def test_default_lab_config_has_no_visible_posterior_configured() -> None:
    # Engineering JSON has no visible-prior field, so the default Lab path
    # leaves visible unconfigured; non-empty visible is exercised by attaching
    # a visible_prior to the primary run plan above.
    run = _prepared()
    assert run.channels[run.primary].run_plan.visible_prior is None
    samples = _samples_map(3)
    base = _run_lab_base(run, 3, samples)
    assert base["visible"] is None
    assert base["controls"] == []
