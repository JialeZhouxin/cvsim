from __future__ import annotations

import math

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.engineering import parse_engineering
from cvsim.tdm.engineering_runtime import (
    DelayStreamState,
    EngineeringRuntimeError,
    advance_delays,
    compile_delays,
    delay_output_joint,
    slot_control_overlap,
)
from cvsim.tdm.errors import TdmError
from tests.p5_reference import reference_delay_window

PERIOD = 40e-9


def _eng(nominal: int, deviation_s: float, **extra) -> dict:
    spec = {
        "version": "engineering_v1",
        "time_base": {"slot_period_s": PERIOD, "sample_rate_hz": 1e9},
        "delays": {
            "dly": {
                "nominal_slots": nominal,
                "deviation_s": deviation_s,
                "unit": "s",
                "source": "synthetic",
            }
        },
    }
    spec.update(extra)
    return spec


def _inputs(slots: list[int]) -> dict[int, GaussianState]:
    out: dict[int, GaussianState] = {}
    for s in slots:
        # All slots squeezed so shared-source overlap produces non-trivial
        # cross-slot covariance beyond the vacuum cancellation.
        out[s] = GaussianState.displaced_squeezed(
            0.2 + 0.05 * s + 0.1j * s, 0.25 + 0.01 * (s % 3), 0.0
        )
    return out


@pytest.mark.parametrize("nominal", [1, 2, 3])
@pytest.mark.parametrize("residual", [-0.1e-9, 0.0, 0.1e-9])
def test_stream_matches_dense_window(nominal: int, residual: float) -> None:
    raw = _eng(nominal, residual)
    plan = parse_engineering(raw)
    schedule = compile_delays(plan, plan)
    inputs = _inputs(list(range(0, 9)))
    state = DelayStreamState(max_slot=7)
    total_delay = nominal * PERIOD + residual
    for k in range(8):
        advance_delays(state, schedule, k, inputs={k: inputs[k]})
        out = state.outputs[("dly", k)]
        ref = reference_delay_window(
            output_slots=[k],
            input_states=inputs,
            period_s=PERIOD,
            width_s=PERIOD,
            total_delay_s=total_delay,
            boundary_vacuum=True,
        )
        np.testing.assert_allclose(out.rbar, ref.r_out, atol=1e-12)
        np.testing.assert_allclose(out.V, ref.V_out, atol=1e-12)
        # Output remains physical.
        assert np.all(np.linalg.eigvalsh(out.V + 0.5j * np.array([[0, 1], [-1, 0]])) >= -1e-10)
    assert state.drained
    with pytest.raises(EngineeringRuntimeError):
        advance_delays(state, schedule, 8)

    # Joint multi-slot output including cross-slot covariance matches dense.
    slots = [4, 5, 6]
    joint = delay_output_joint(state, schedule, "dly", slots)
    ref_joint = reference_delay_window(
        output_slots=slots,
        input_states=inputs,
        period_s=PERIOD,
        width_s=PERIOD,
        total_delay_s=total_delay,
        boundary_vacuum=True,
    )
    np.testing.assert_allclose(joint.rbar, ref_joint.r_out, atol=1e-12)
    np.testing.assert_allclose(joint.V, ref_joint.V_out, atol=1e-12)
    # Overlap between neighbouring outputs for nonzero residual creates cross-cov.
    if residual != 0.0:
        assert abs(joint.V[0, 1]) > 1e-5
    # Copy isolates streaming state.
    clone = state.copy()
    clone.outputs.clear()
    assert ("dly", 0) in state.outputs and clone.slot == state.slot


def test_early_neighbor_changes_cycle() -> None:
    raw = _eng(3, 0.1e-9)
    plan = parse_engineering(raw)
    schedule = compile_delays(plan, plan)
    # Template: output slot 0 gets source -4 (0.0025) and -3 (0.9975) for N=3.
    row = schedule.source_row("dly", 0)
    assert abs(row[-4] - 0.0025) < 1e-12
    assert abs(row[-3] - 0.9975) < 1e-12
    row4 = schedule.source_row("dly", 4)
    assert abs(row4[0] - 0.0025) < 1e-12  # early neighbour from slot 0
    assert abs(row4[1] - 0.9975) < 1e-12
    # Changing input slot 0 changes output slot 4 through the early neighbour.
    inputs_a = {s: GaussianState.vacuum(1) for s in range(6)}
    inputs_b = dict(inputs_a)
    inputs_b[0] = GaussianState.coherent(1.0)
    state_a = DelayStreamState()
    state_b = DelayStreamState()
    for k in range(5):
        advance_delays(state_a, schedule, k, inputs={k: inputs_a[k]})
        advance_delays(state_b, schedule, k, inputs={k: inputs_b[k]})
    out_a = state_a.outputs[("dly", 4)]
    out_b = state_b.outputs[("dly", 4)]
    expected_shift = 0.0025 * math.sqrt(2.0) * 1.0
    assert abs((out_b.rbar[0] - out_a.rbar[0]) - expected_shift) < 1e-12
    # Output slot 2 (before slot 0 has arrived through N=3) is unaffected.
    np.testing.assert_allclose(
        state_a.outputs[("dly", 2)].rbar, state_b.outputs[("dly", 2)].rbar, atol=1e-14
    )
    # Cold start vacuum: all-vacuum inputs -> output covariance exactly vacuum I/2.
    vac = DelayStreamState()
    for k in range(4):
        advance_delays(vac, schedule, k, inputs={k: GaussianState.vacuum(1)})
    out = vac.outputs[("dly", 0)]
    np.testing.assert_allclose(out.V, 0.5 * np.eye(2), atol=1e-12)


def test_reject_unsupported_delay_paths() -> None:
    # Negative physical delay rejected at parse and compile.
    with pytest.raises(TdmError):
        parse_engineering(_eng(0, -1e-9))
    # Slot-internal control without subdivision support is explicitly rejected.
    raw = _eng(1, 0.0)
    raw["slot_controls"] = [{"slot": 1, "effective_s": 50e-9}]
    with pytest.raises(EngineeringRuntimeError) as exc:
        compile_delays(parse_engineering(raw), parse_engineering(raw))
    assert "细分" in str(exc.value)
    # Slot control coefficients: [40,80) ns split at 50 ns.
    coef = slot_control_overlap(40e-9, 80e-9, 50e-9)
    assert abs(coef["original"] - (-0.5)) < 1e-12
    assert abs(coef["complement"] - math.sqrt(0.75)) < 1e-12
    assert abs(coef["original"] ** 2 + coef["complement"] ** 2 - 1.0) < 1e-12
    # Whole-slot flipped at slot start, unchanged if effective at/after stop.
    assert slot_control_overlap(40e-9, 80e-9, 40e-9)["original"] == -1.0
    assert slot_control_overlap(40e-9, 80e-9, 80e-9)["original"] == 1.0

    # Mode budget: sub-slot residual creates 2 in-flight segments, not 128.
    plan = parse_engineering(_eng(128, 0.1e-9))
    schedule = compile_delays(plan, plan)
    assert schedule.in_flight_segments["dly"] == 2
    assert schedule.mode_budget == 2
    # Zero residual is a single exact segment.
    plan0 = parse_engineering(_eng(128, 0.0))
    schedule0 = compile_delays(plan0, plan0)
    assert schedule0.in_flight_segments["dly"] == 1
    assert schedule0.source_row("dly", 5) == {-123: 1.0}

    # Series/loop topology with omitted complement recoupling rejected.
    raw_loop = parse_engineering(_eng(1, 0.0))
    # Construct a raw spec mapping with feedback topology to trigger check.
    with pytest.raises(EngineeringRuntimeError):
        compile_delays(
            {"slot_period_s": PERIOD},
            {
                "version": "engineering_v1",
                "time_base": {"slot_period_s": PERIOD},
                "delays": {"dly": {"nominal_slots": 1, "deviation_s": 0.0}},
                "feedback_topology": "loop",
            },
            subdivision_supported=True,
        )
    # Missing slot period cannot silently default to 40 ns.
    with pytest.raises(EngineeringRuntimeError):
        compile_delays({}, {"version": "engineering_v1", "delays": {"dly": {"nominal_slots": 1}}})
