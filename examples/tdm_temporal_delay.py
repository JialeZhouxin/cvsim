"""P5 时间模、亚槽延时与真空检验示例。

运行：
    uv run --no-sync python -m examples.tdm_temporal_delay

输出三种延时（1、2、128 槽，含 ±0.1 ns 偏差）的来源槽、权重、真空检验和资源记录。
所有数值均为合成参数，仅用于软件验证。
"""

from __future__ import annotations

import json

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.engineering import parse_engineering
from cvsim.tdm.engineering_runtime import (
    DelayStreamState,
    advance_delays,
    compile_delays,
    delay_output_joint,
)
from cvsim.tdm.temporal_delay import SlotWindowBasis, project_delay

PERIOD = 40e-9


def main() -> None:
    print("== P5 时间模与亚槽延时示例（合成参数，仅用于软件验证） ==")
    results = []
    for nominal, residual in ((1, 0.1e-9), (1, 0.0), (2, 0.1e-9), (2, -0.1e-9), (128, 0.0)):
        basis = SlotWindowBasis(period_s=PERIOD, nominal_slots=nominal)
        proj = project_delay(basis, [0], residual)
        row = {s: float(proj.K[0, i]) for i, s in enumerate(proj.source_slots)}
        diag = proj.channel_diagnostics()
        raw = {
            "version": "engineering_v1",
            "time_base": {"slot_period_s": PERIOD, "sample_rate_hz": 1e9},
            "delays": {"dly": {"nominal_slots": nominal, "deviation_s": residual, "unit": "s"}},
        }
        plan = parse_engineering(raw)
        schedule = compile_delays(plan, plan)
        # 真空检验：冷启动全真空输入，输出协方差必须精确为 I/2。
        state = DelayStreamState()
        for k in range(4):
            advance_delays(state, schedule, k, inputs={k: GaussianState.vacuum(1)})
        vac_out = state.outputs[("dly", 0)]
        vac_err = float(np.max(np.abs(vac_out.V - 0.5 * np.eye(2))))
        # 单槽相干脉冲均值检验
        inputs = {k: GaussianState.vacuum(1) for k in range(6)}
        inputs[1] = GaussianState.coherent(0.5)
        state2 = DelayStreamState()
        for k in range(4):
            advance_delays(state2, schedule, k, inputs={k: inputs[k]})
        joint = delay_output_joint(state2, schedule, "dly", [2, 3])
        entry = {
            "nominal_slots": nominal,
            "residual_s": residual,
            "total_delay_s": nominal * PERIOD + residual,
            "source_slots": proj.source_slots,
            "weights": row,
            "max_singular_value": diag["max_singular_value"],
            "cp": diag["cp"],
            "vacuum_error": vac_err,
            "in_flight_segments": schedule.in_flight_segments["dly"],
            "mode_budget": schedule.mode_budget,
            "joint_mean": [float(v) for v in joint.rbar],
            "joint_cov_trace": float(np.trace(joint.V)),
            "assumptions": list(schedule.assumptions),
        }
        results.append(entry)
        print(json.dumps(entry, ensure_ascii=True))
    print(
        "resource_record:",
        json.dumps(
            {
                "period_s": PERIOD,
                "cases": len(results),
                "max_mode_budget": max(r["mode_budget"] for r in results),
            }
        ),
    )


if __name__ == "__main__":
    main()
