"""P5 工程联合仿真示例：接收链、响应、ADC、可见后验与因果前馈。

运行：
    uv run --no-sync python -m examples.tdm_engineering

输出可复算配置、波形片段、窗口、条件态范围、前馈时刻、差异诊断和资源记录。
所有参数均为合成参数，仅用于软件验证，不代表真机达标。
"""

from __future__ import annotations

import json
import math

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.digitizer import AdcSpec, Calibration, digitize, extract_windows
from cvsim.tdm.receiver import linearize_receiver, resolve_receiver
from cvsim.tdm.response import (
    ResponsePlan,
    advance_response,
    initialize_response,
)
from cvsim.tdm.temporal_delay import SlotWindowBasis
from cvsim.tdm.timebase import SampleClock
from cvsim.tdm.visible import condition_visible, predict_visible, visible_full_variance

PERIOD = 40e-9


def main() -> None:
    print("== P5 工程联合仿真示例（合成参数，仅用于软件验证） ==")
    dt = 1e-9
    clock = SampleClock("adc-1gsps", dt, missing=(7,), jitter={12: 0.05e-9})
    basis = SlotWindowBasis(period_s=PERIOD, nominal_slots=0, width_s=PERIOD)
    binding = {
        "beam_splitter": {"T": 0.5, "port_order": "signal_to_diff"},
        "pd_minus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "pd_plus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "lo": {"power_w": 1e-3, "wavelength_m": 1.55e-6, "phase": 0.0, "matched": True},
        "electronic": {"transimpedance_ohm": 1000.0, "bandwidth_hz": 1e8},
        "reference_plane": "optical_input",
        "source": "synthetic",
    }
    decision = resolve_receiver(binding, None, ["normalized_quadrature", "photocurrent"])
    rmap = linearize_receiver(decision, binding["lo"], basis)
    print(
        "receiver:",
        json.dumps(
            {
                "model": decision.actual_model,
                "leakage": decision.leakage,
                "interference": decision.interference,
                "calibration": decision.calibration_status,
                "available_outputs": decision.available_outputs,
                "fingerprint": decision.dependency_fingerprint,
                "assumptions": list(decision.assumptions),
            },
            ensure_ascii=True,
        ),
    )

    # 响应：单极点低通 + FIR 示例
    response = ResponsePlan(kind="single_pole", dt=dt, fc_hz=50e6, dc_gain=1.0)
    state = initialize_response(response, channels=1)
    t = np.arange(40) * dt
    analog = rmap.normalized_quadrature(rmap.mean_current(0.0)) + 0.5 * np.cos(
        2 * math.pi * 5e6 * t
    )
    # Add a small waveform fragment: filtered analog voltage before ADC.
    filtered_values = []
    st = state
    for chunk in range(4):
        seg = analog[chunk * 10 : (chunk + 1) * 10, None]
        block = advance_response(response, st, seg, until_s=(chunk + 1) * 10 * dt)
        st = block.state
        filtered_values.extend(float(v) for v in block.values[:, 0])
    adc = AdcSpec(bits=12, vmin=-1.5, vmax=1.5)
    samples = digitize(
        type("B", (), {"values": np.asarray(filtered_values), "indices": np.arange(40)})(),
        clock,
        adc,
    )
    calibration = Calibration(
        lo_on=True,
        measured_vacuum_variance=0.5,
        normalization_constant=1.0,
        reference_plane="adc_input",
        version="synthetic-v1",
        min_samples=2,
    )
    windows = [
        {"name": "slot0", "start_s": 0.0, "stop_s": 40e-9},
        {"name": "overlap", "start_s": 20e-9, "stop_s": 60e-9},
    ]
    wb = extract_windows(samples, windows, calibration)
    print(
        "waveform_fragment:",
        json.dumps(
            {
                "times_first8_ns": [round(float(v) / 1e-9, 4) for v in samples.actual_times[:8]],
                "codes_first8": [int(c) for c in samples.codes[:8]],
                "missing_first8": [bool(v) for v in samples.missing[:8]],
                "filtered_first4": filtered_values[:4],
                "response_dc_gain": float(response.frequency_response(0.0).real),
            },
            ensure_ascii=True,
        ),
    )
    print(
        "windows:",
        json.dumps(
            {
                "names": list(wb.names),
                "values": [None if not np.isfinite(v) else float(v) for v in wb.values],
                "valid": [bool(v) for v in wb.valid],
                "reasons": list(wb.reasons),
                "triggers_control": [bool(v) for v in wb.triggers_control],
                "unit": wb.unit,
                "quantized": wb.quantized,
                "exact_analog": wb.exact_analog,
                "weights_sum": [float(w) for w in wb.weights.sum(axis=1)],
            },
            ensure_ascii=True,
        ),
    )

    # 可见后验：双模压缩，测 A 的 x，B 的 x 条件均值范围
    from cvsim.gaussian.gates import two_mode_squeeze

    tmsv = two_mode_squeeze(GaussianState.vacuum(2), 0.6, 0, 1)
    H = np.array([[1.0, 0.0, 0.0, 0.0]])
    for eta in (1.0, 0.5, 1e-9):
        R = 0.0 if eta == 1.0 else (1.0 - eta) / (2.0 * eta)
        vis = predict_visible(tmsv, {"H": H, "R": np.array([[R]]), "output_ids": ["A_x"]})
        post = condition_visible(
            vis,
            {"id": "m", "y_index": 0, "value": 0.4, "available_s": 40e-9},
            cutoff_s=40e-9,
        )
        fv = visible_full_variance(vis, post, 1)
        print(
            "visible_eta:",
            json.dumps(
                {
                    "eta": eta,
                    "B_x_mean": float(post.mean[1]),
                    "B_x_var": float(post.cov[1, 1]),
                    "total_var": fv["total_var"],
                    "explained_var": fv["explained_var"],
                }
            ),
        )

    # 因果前馈时刻示例：窗口 [0,40) ns，交付 43 ns，驱动 7 ns，控制 50 ns 生效
    from cvsim.tdm.engineering_runtime import (
        EngineeringRunPlan,
        advance_engineering,
        initialize_engineering_state,
        slot_control_overlap,
    )

    run_plan = EngineeringRunPlan(
        slot_period_s=PERIOD,
        delivery_latency_s=3e-9,
        control_latency_s=7e-9,
        control_enabled=True,
        control_gain=0.0,
        control_offset=math.pi,
        seed=0,
        initial_inputs={0: GaussianState.coherent(0.3), 1: GaussianState.coherent(0.3)},
    )
    rs = initialize_engineering_state(run_plan)
    s0 = advance_engineering(run_plan, rs)
    s1 = advance_engineering(run_plan, s0.state)
    ctrl = s1.state.effective_controls[0]
    coef = slot_control_overlap(40e-9, 80e-9, ctrl["effective_s"])
    print(
        "feedforward:",
        json.dumps(
            {
                "window_end_s": 40e-9,
                "delivered_s": s1.state.public_records[ctrl["source_record"]]["delivered_s"],
                "effective_s": ctrl["effective_s"],
                "original_coefficient": coef["original"],
                "complement_coefficient": coef["complement"],
                "before_fraction": coef["before_fraction"],
                "after_fraction": coef["after_fraction"],
            }
        ),
    )
    print(
        "resource_record:",
        json.dumps(
            {
                "period_s": PERIOD,
                "samples_per_window_aligned": 40,
                "non_integer_ratio_points": [len([i for i in range(40) if i / 987.5e6 < 40e-9])],
                "state_note": "合成参数；未连接外部设备或实测标定",
            }
        ),
    )


if __name__ == "__main__":
    main()
