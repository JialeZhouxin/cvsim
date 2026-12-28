"""P8.8 iter24: 覆盖 engineering_runtime 与 digitizer 的纯校验和边缘分支。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from cvsim.gaussian import GaussianState
from cvsim.tdm.digitizer import (
    Calibration,
    DigitizerError,
    SampleBlock,
    WindowSpec,
    _parse_calibration,
    extract_windows,
)
from cvsim.tdm.engineering_runtime import (
    CausalityError,
    DelaySchedule,
    DelayStreamState,
    EngineeringRunPlan,
    EngineeringRuntimeError,
    advance_delays,
    response_has_direct_term,
    validate_engineering_plan,
)


def test_response_has_direct_term_and_validate_engineering_plan() -> None:
    assert response_has_direct_term(None) is False
    assert response_has_direct_term(SimpleNamespace(kind="identity", delay_samples=1)) is False
    assert response_has_direct_term(SimpleNamespace(kind="identity", delay_samples=0)) is True
    assert (
        response_has_direct_term(
            SimpleNamespace(kind="fir", delay_samples=0, fir_coeffs=(0.0, 1.0))
        )
        is False
    )
    assert (
        response_has_direct_term(
            SimpleNamespace(kind="fir", delay_samples=0, fir_coeffs=(0.5, 0.5))
        )
        is True
    )
    assert response_has_direct_term(SimpleNamespace(kind="single_pole", delay_samples=0)) is True
    assert response_has_direct_term(SimpleNamespace(kind="custom", delay_samples=0)) is True

    # validate_engineering_plan 各类拒绝
    for kwargs in (
        {"slot_period_s": 0.0},
        {"slot_period_s": 10e-9, "delivery_latency_s": -1e-9},
        {"slot_period_s": 10e-9, "control_kind": "squeeze"},
        {"slot_period_s": 10e-9, "theory_moments": True, "nonlinear_control": True},
        {
            "slot_period_s": 10e-9,
            "feedback_loop": True,
            "response": SimpleNamespace(kind="identity", delay_samples=0),
            "delivery_latency_s": 0.0,
            "control_latency_s": 0.0,
        },
    ):
        with pytest.raises(CausalityError):
            validate_engineering_plan(EngineeringRunPlan(**kwargs))

    sched = DelaySchedule(
        period_s=10e-9,
        width_s=10e-9,
        delay_ids=(),
        in_flight_segments=0,
        mode_budget=0,
        templates={},
        assumptions=(),
    )
    with pytest.raises(CausalityError):
        validate_engineering_plan(
            EngineeringRunPlan(slot_period_s=10e-9, delay_id="missing", delay_schedule=sched)
        )


def test_advance_delays_errors() -> None:
    sched = DelaySchedule(
        period_s=10e-9,
        width_s=10e-9,
        delay_ids=(),
        in_flight_segments=0,
        mode_budget=0,
        templates={},
        assumptions=(),
    )
    state = DelayStreamState(slot=1, max_slot=2)

    with pytest.raises(EngineeringRuntimeError, match="non-negative"):
        advance_delays(state, sched, 1, inputs={-1: GaussianState.vacuum(1)})
    with pytest.raises(EngineeringRuntimeError, match="single-mode"):
        advance_delays(state, sched, 1, inputs={0: GaussianState.vacuum(2)})
    state.input_history[0] = GaussianState.vacuum(1)
    with pytest.raises(EngineeringRuntimeError, match="different state"):
        advance_delays(state, sched, 1, inputs={0: GaussianState.coherent(0.5)})
    with pytest.raises(EngineeringRuntimeError, match="behind cursor"):
        advance_delays(state, sched, 0)
    # 推进至 max_slot 后 drained=True
    advance_delays(state, sched, 2, inputs={0: GaussianState.vacuum(1)})
    assert state.drained is True
    with pytest.raises(EngineeringRuntimeError, match="drained"):
        advance_delays(state, sched, 3)


def test_digitizer_parse_calibration_and_extract_windows() -> None:
    cal = Calibration(lo_on=True, measured_vacuum_variance=0.5)
    assert _parse_calibration(cal) is cal
    with pytest.raises(DigitizerError, match="未知字段"):
        _parse_calibration({"unknown_field": 1})

    with pytest.raises(DigitizerError, match="SampleBlock"):
        extract_windows("bad", [], cal)  # type: ignore[arg-type]

    t = np.array([0.0, 1e-9, 2e-9])
    block = SampleBlock(
        indices=np.array([0, 1, 2], dtype=np.int64),
        nominal_times=t,
        actual_times=t,
        analog_v=np.array([0.2, 0.2, 0.2]),
        observation_v=np.array([0.2, 0.2, 0.2]),
        codes=np.array([0, 0, 0], dtype=np.int64),
        missing=np.array([False, False, False]),
        saturated=np.array([False, False, False]),
        low=-1.0,
        high=1.0,
        bits=4,
        encoding="synthetic_equal_width",
        delivery_times_s=t,
        clock_name="clk",
        clock_version="v1",
        jitter_source="none",
        unit="V",
    )
    ws = [WindowSpec(start_s=0.0, stop_s=2.5e-9, name="w1")]

    # invalid / lo_off / non_positive_denom / missing_vacuum / zero norm
    wb_inv = extract_windows(block, ws, Calibration(valid=False, invalid_reason="stale"))
    assert bool(wb_inv.valid[0]) is False
    wb_off = extract_windows(block, ws, Calibration(lo_on=False, normalization_constant=1.0))
    assert bool(wb_off.valid[0]) is False
    wb_neg = extract_windows(
        block,
        ws,
        Calibration(
            lo_on=True, measured_vacuum_variance=0.1, dark_noise_var=0.5, subtract_dark=True
        ),
    )
    assert bool(wb_neg.valid[0]) is False
    wb_miss = extract_windows(block, ws, Calibration(lo_on=True))
    assert bool(wb_miss.valid[0]) is False
    wb_zero = extract_windows(block, ws, Calibration(lo_on=True, normalization_constant=0.0))
    assert bool(wb_zero.valid[0]) is False
    # 正常 mapping 窗口 + covariance 校验
    wb_ok = extract_windows(block, [{"start_s": 0.0, "stop_s": 2.5e-9, "name": "wm"}], cal)
    assert bool(wb_ok.valid[0]) is True
    with pytest.raises(DigitizerError):
        wb_ok.covariance(np.eye(1))
