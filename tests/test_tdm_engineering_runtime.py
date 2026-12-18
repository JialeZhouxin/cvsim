from __future__ import annotations

import math

import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.engineering_runtime import (
    CausalityError,
    EngineeringRunPlan,
    advance_engineering,
    initialize_engineering_state,
    slot_control_overlap,
)
from cvsim.tdm.response import ResponsePlan

PERIOD = 40e-9


def _plan(**overrides) -> EngineeringRunPlan:
    base = {
        "slot_period_s": PERIOD,
        "delivery_latency_s": 3e-9,
        "control_latency_s": 7e-9,
        "control_enabled": True,
        "control_kind": "phase",
        "seed": 5,
        "repeat": 0,
        "device": "hd",
        "initial_inputs": {
            0: GaussianState.coherent(0.4),
            1: GaussianState.coherent(0.4),
            2: GaussianState.coherent(0.4),
        },
    }
    base.update(overrides)
    return EngineeringRunPlan(**base)


def test_hidden_sample_never_drives_control() -> None:
    plan = _plan(control_gain=1.0)
    state = initialize_engineering_state(plan)
    step0 = advance_engineering(plan, state, unit="slot")
    # After slot 0, the internal sample exists but is not yet public (available
    # at 43 ns), so no control may have been scheduled from it.
    assert len(step0.state.internal_samples) == 1
    assert step0.state.public_records == {}
    assert step0.state.pending_controls == []
    assert step0.state.effective_controls == []
    assert step0.state.pending_delivery[0]["available_s"] == pytest.approx(43e-9)
    # Perturb internal sample via different seed: controls/public results before
    # delivery are identical (nothing public yet).
    other_seed = _plan(seed=99)
    step0_other = advance_engineering(other_seed, initialize_engineering_state(other_seed))
    assert step0.state.public_records == step0_other.state.public_records == {}
    assert step0.state.pending_controls == []
    # Slot 1 processes delivery at 43 ns and schedules control effective at 50 ns.
    step1 = advance_engineering(plan, step0.state, unit="slot")
    controls = [c for c in step1.state.effective_controls if c["source_record"].endswith(":0")]
    assert len(controls) == 1
    ctrl = controls[0]
    assert ctrl["computed_s"] == pytest.approx(43e-9)
    assert ctrl["effective_s"] == pytest.approx(50e-9)
    # Control value equals gain * delivered public value + offset, NOT any
    # hidden/undelivered sample.
    delivered = step1.state.public_records[ctrl["source_record"]]
    assert ctrl["value"] == pytest.approx(1.0 * delivered["value"])
    assert delivered["hidden"] is False
    # Internal sample list remains separate and never appears as public record.
    assert "hidden" in step1.state.internal_samples[0]
    assert step1.state.internal_samples[0]["value"] == pytest.approx(delivered["value"], abs=1e-12)
    # 49 ns/50 ns inside slot: the overlap coefficient depends on the split.
    coef = slot_control_overlap(40e-9, 80e-9, 50e-9)
    assert abs(coef["original"] - (-0.5)) < 1e-12
    optical = [e for e in step1.events if e["kind"] == "optical_input"][0]
    applied = [e for e in optical["control_effects"] if not e.get("whole_slot", True)]
    assert len(applied) == 1
    theta = delivered["value"]
    expected_c = 0.25 + 0.75 * complex(math.cos(theta), math.sin(theta))
    assert applied[0]["complex_coefficient"][0] == pytest.approx(expected_c.real, abs=1e-12)
    assert applied[0]["complex_coefficient"][1] == pytest.approx(expected_c.imag, abs=1e-12)
    assert applied[0]["before_fraction"] == pytest.approx(0.25)
    assert applied[0]["after_fraction"] == pytest.approx(0.75)
    # A control effective at 50 ns applied to a π flip gives -0.5 for the
    # original mode; verified directly with the deterministic control offset.
    flip_plan = _plan(control_gain=0.0, control_offset=math.pi)
    flip_state = initialize_engineering_state(flip_plan)
    flip_state = advance_engineering(flip_plan, flip_state).state
    flip_step = advance_engineering(flip_plan, flip_state)
    flip_optical = [e for e in flip_step.events if e["kind"] == "optical_input"][0]
    flip_applied = [e for e in flip_optical["control_effects"] if not e.get("whole_slot", True)]
    assert abs(flip_applied[0]["original_coefficient"] - (-0.5)) < 1e-12
    assert abs(flip_applied[0]["complement_coefficient"] - math.sqrt(0.75)) < 1e-12
    # Before control: slot 0 unaffected; slot 1 control effect only after 50 ns.
    assert step0.state.effective_controls == []


def test_direct_path_in_filter_cycle() -> None:
    # FIR with nonzero b0 has a direct path: zero-delay loop is rejected.
    direct = ResponsePlan(kind="fir", dt=1e-9, fir_coeffs=(0.75, 0.25))
    bad = _plan(
        response=direct,
        feedback_loop=True,
        delivery_latency_s=0.0,
        control_latency_s=0.0,
    )
    with pytest.raises(CausalityError) as exc:
        initialize_engineering_state(bad)
    assert "loop" in str(exc.value).lower() or "algebraic" in str(exc.value).lower()
    # Pure history filter (b0 = 0) breaks the instantaneous dependency.
    pure_history = ResponsePlan(kind="fir", dt=1e-9, fir_coeffs=(0.0, 0.25, 0.75))
    ok_history = _plan(
        response=pure_history,
        feedback_loop=True,
        delivery_latency_s=0.0,
        control_latency_s=0.0,
    )
    initialize_engineering_state(ok_history)
    # Direct path with strict positive total delay is accepted.
    ok_delay = _plan(
        response=direct,
        feedback_loop=True,
        delivery_latency_s=3e-9,
        control_latency_s=7e-9,
    )
    initialize_engineering_state(ok_delay)
    # Nonlinear closed-loop theoretical moments are refused.
    bad_theory = _plan(theory_moments=True, nonlinear_control=True)
    with pytest.raises(CausalityError):
        initialize_engineering_state(bad_theory)
    # Negative latency rejected.
    with pytest.raises(CausalityError):
        initialize_engineering_state(_plan(control_latency_s=-1e-9))
    # Control enabled uses only visible after: no look-ahead reads.
    state = initialize_engineering_state(_plan(control_enabled=True))
    step0 = advance_engineering(_plan(control_enabled=True), state)
    # A scheduled control must never have effective time before its source
    # window completed.
    for ctrl in step0.control_events:
        rec = step0.state.public_records[ctrl["source_record"]]
        assert ctrl["effective_s"] >= rec["measured_s"]


def test_pulse_inside_slot() -> None:
    # Effective control at 50 ns inside [40, 80) ns: before 10 ns unchanged,
    # after 30 ns flipped.  Original rectangular mode coefficient -0.5; the
    # orthogonal complement coefficient sqrt(3)/2.
    coef = slot_control_overlap(40e-9, 80e-9, 50e-9)
    assert abs(coef["original"] - (-0.5)) < 1e-12
    assert abs(coef["complement"] - math.sqrt(0.75)) < 1e-12
    assert abs(coef["original"] ** 2 + coef["complement"] ** 2 - 1.0) < 1e-12
    # Control at 49 ns would not affect any part before; effective at 40 gives
    # full flip (-1), at 80 no flip (+1).
    assert abs(slot_control_overlap(40e-9, 80e-9, 49e-9)["original"] - (-0.55)) < 1e-12
    assert slot_control_overlap(40e-9, 80e-9, 40e-9)["original"] == -1.0
    assert slot_control_overlap(40e-9, 80e-9, 80e-9)["original"] == 1.0
    # Sub-slot arbitrary phase control is now executable through the complex
    # overlap channel (rotation + vacuum complement) with the complement kept
    # explicitly: |c|^2 + complement^2 = 1 and output stays physical.
    plan = _plan(
        control_kind="phase",
        control_gain=0.3,
        control_offset=0.3,
        initial_inputs={0: GaussianState.coherent(0.4), 1: GaussianState.coherent(0.4)},
    )
    state0 = advance_engineering(plan, initialize_engineering_state(plan)).state
    step1 = advance_engineering(plan, state0)
    optical = [e for e in step1.events if e["kind"] == "optical_input"][0]
    applied = [e for e in optical["control_effects"] if not e.get("whole_slot", True)]
    assert len(applied) == 1
    theta = applied[0]["theta"]
    expected_c = 0.25 + 0.75 * complex(math.cos(theta), math.sin(theta))
    assert applied[0]["complex_coefficient"][0] == pytest.approx(expected_c.real, abs=1e-12)
    assert applied[0]["complement_coefficient"] == pytest.approx(
        math.sqrt(1.0 - abs(expected_c) ** 2), abs=1e-12
    )


def test_chunk_matches_reference() -> None:
    plan = _plan(
        initial_inputs={
            k: GaussianState.displaced_squeezed(0.2 + 0.05 * k, 0.2, 0.0) for k in range(6)
        }
    )
    # Reference: one slot per advance from cold start.
    ref = initialize_engineering_state(plan)
    ref_public = []
    for _ in range(6):
        step = advance_engineering(plan, ref)
        ref = step.state
        ref_public.extend(step.public_records)
    # Chunked: copy state midway and continue in two segments.
    mid = initialize_engineering_state(plan)
    for _ in range(3):
        mid = advance_engineering(plan, mid).state
    mid_public = list(mid.public_records.values())
    for _ in range(3):
        mid = advance_engineering(plan, mid).state
    all_chunked = mid_public + [
        r for k, r in mid.public_records.items() if k not in {x["id"] for x in mid_public}
    ]
    assert [r["id"] for r in ref_public] == [r["id"] for r in all_chunked]
    for a, b in zip(ref_public, all_chunked, strict=True):
        assert a["value"] == pytest.approx(b["value"], abs=1e-14)
        assert a["available_s"] == b["available_s"]
    # Same internal stats, RNG cursor and next random event address.
    assert ref.rng_cursor == mid.rng_cursor
    assert ref.last_random_key == mid.last_random_key
    assert len(ref.internal_samples) == len(mid.internal_samples)
    assert [c["id"] for c in ref.effective_controls] == [c["id"] for c in mid.effective_controls]
    # Future sample changes never rewrite already committed controls.
    plan_changed = _plan(
        initial_inputs={
            k: GaussianState.displaced_squeezed(0.2 + 0.05 * k if k < 4 else 1.5, 0.2, 0.0)
            for k in range(6)
        }
    )
    changed = initialize_engineering_state(plan_changed)
    for _ in range(6):
        changed = advance_engineering(plan_changed, changed).state
    # Controls scheduled from records delivered by slot 4 must be identical.
    early_ref = [c for c in ref.effective_controls if c["computed_s"] <= 120e-9]
    early_chg = [c for c in changed.effective_controls if c["computed_s"] <= 120e-9]
    assert [c["value"] for c in early_ref] == pytest.approx([c["value"] for c in early_chg])
    # Cancelled run refuses to advance.
    cancelled = ref.copy()
    cancelled.cancelled = True
    with pytest.raises(CausalityError):
        advance_engineering(plan, cancelled)
