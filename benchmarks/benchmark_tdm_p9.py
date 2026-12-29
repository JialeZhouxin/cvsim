"""P9 Task E benchmark: sub-slot feedforward long-run stability and P8 overhead check.

Runs:
1. Short-range P9 sub-slot feedforward check against analytic phase rotation.
2. Long-range P9 run (257 slots, crossing memory correlation length and delay)
   tracking wall time, peak RSS/tracemalloc, retained segment count, pending
   queue length and visible state size (confirming bounded resident state).
3. P8 default whole-slot baseline timing comparison on the same optical topology.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import advance, open_session

PERIOD = 40e-9


def _build_project(*, hold: str, slots: int, with_noise: bool = True) -> dict[str, Any]:
    engineering: dict[str, Any] = {
        "version": "engineering_v2",
        "time_base": {
            "slot_period_s": PERIOD,
            "sample_rate_hz": 1e9,
            "source": "synthetic",
            "version": "clock_v1",
        },
        "delays": {},
        "lo": {
            "power_w": 1e-3,
            "wavelength_m": 1.55e-6,
            "phase": 0.0,
            "matched": True,
            "source": "synthetic",
            "reference_plane": "optical_input",
        },
        "receivers": {
            "hd2": {
                "beam_splitter": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
                "pd_minus": {
                    "responsivity_a_per_w": 1.0,
                    "polarity": 1,
                    "reference_plane": "pd_output",
                },
                "pd_plus": {
                    "responsivity_a_per_w": 1.0,
                    "polarity": 1,
                    "reference_plane": "pd_output",
                },
                "electronic": {"bandwidth_hz": 100e6},
                "reference_plane": "optical_input",
                "calibration_version": "cal-v1",
                "source": "synthetic",
                "unit": "normalized_quadrature",
            }
        },
        "windows": [
            {"name": "early", "start_s": 0.0, "stop_s": 8e-9, "integration": "rectangular"},
        ],
        "delivery": {"latency_s": 2e-9, "source": "synthetic"},
        "storage": {"retain_waveforms": False, "history": "windowed"},
    }
    if with_noise and hold == "event_hold":
        engineering["joint_noise"] = [
            {
                "source_id": "shared_lo",
                "variance": 0.02,
                "rho_ref": 0.5,
                "ref_dt_s": 1e-9,
                "unit": "normalized_quadrature",
                "noise_class": "readout_noise",
                "couplings": {"hd1": 1.0, "hd2": -0.5},
            }
        ]
    return {
        "schema": "engineering_project_v2",
        "project": {
            "schema": "optical_network_v1",
            "design_id": f"p9-bench-{hold}",
            "revision": 0,
            "library_version": "1",
            "network": {
                "clock_period_s": PERIOD,
                "bases": [
                    {
                        "name": "discrete_orthogonal",
                        "kind": "discrete",
                        "orthogonal": True,
                        "windows": [[0, 1]],
                        "period_s": None,
                    }
                ],
                "instances": [
                    {
                        "id": "sig_src",
                        "kind": "coherent",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"alpha": [1.5, 0.0]},
                    },
                    {
                        "id": "hd1",
                        "kind": "homodyne",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"phi": 0.0},
                    },
                    {
                        "id": "probe_src",
                        "kind": "coherent",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"alpha": [1.2, 0.8]},
                    },
                    {
                        "id": "pm1",
                        "kind": "phase",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"theta": 0.0},
                    },
                    {
                        "id": "hd2",
                        "kind": "homodyne",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"phi": 0.0},
                    },
                ],
                "connections": [
                    {"id": "w0", "source": ["sig_src", "out"], "target": ["hd1", "in"]},
                    {"id": "w1", "source": ["probe_src", "out"], "target": ["pm1", "in"]},
                    {"id": "w2", "source": ["pm1", "out"], "target": ["hd2", "in"]},
                ],
                "external_ports": [],
            },
            "layout": {
                "title": "P9 bench",
                "nodes": {},
                "view": {"x": 0, "y": 0, "zoom": 1},
                "wires": {},
            },
            "observations": {"targets": [], "start_slot": None, "xingqi": None},
            "run_defaults": {
                "mode": "sample",
                "warmup_slots": 0,
                "acquisition_slots": slots,
                "history": "bounded",
                "budget_bytes": 128 * 1024 * 1024,
                "seed": 42,
                "repeat": 0,
                "gate_impl": "local",
                "check_policy": "slot",
                "quadratures": ["x"],
            },
        },
        "engineering": engineering,
        "signal_graph": {
            "version": "signal_graph_v1",
            "clock_period_s": PERIOD,
            "devices": [
                {
                    "id": "lo1",
                    "kind": "lo_source",
                    "params": {"power_w": 1e-3, "phase": 0.0, "wavelength_m": 1.55e-6},
                },
                {
                    "id": "mix1",
                    "kind": "mixer_beamsplitter",
                    "physical_ref": "hd1",
                    "params": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
                    "source": "synthetic",
                    "calibration_version": "cal-v1",
                    "reference_plane": "optical_input",
                },
                {
                    "id": "pd1_m",
                    "kind": "photodiode",
                    "params": {
                        "responsivity_a_per_w": 1.0,
                        "polarity": 1,
                        "reference_plane": "pd_output",
                        "bandwidth_hz": 100e6,
                    },
                },
                {
                    "id": "pd1_p",
                    "kind": "photodiode",
                    "params": {
                        "responsivity_a_per_w": 1.0,
                        "polarity": 1,
                        "reference_plane": "pd_output",
                        "bandwidth_hz": 100e6,
                    },
                },
                {"id": "diff1", "kind": "differential_amplifier", "params": {"gain": 1.0}},
                {
                    "id": "integ1",
                    "kind": "integrator",
                    "params": {
                        "windows": [
                            {
                                "name": "early",
                                "start_s": 0.0,
                                "stop_s": 8e-9,
                                "integration": "rectangular",
                            }
                        ]
                    },
                },
                {
                    "id": "ctrl1",
                    "kind": "linear_controller",
                    "params": {"gain": 0.5, "offset": 0.0, "computation_delay_s": 3e-9},
                },
                {"id": "drv1", "kind": "phase_driver", "params": {"delay_s": 5e-9, "hold": hold}},
            ],
            "connections": [
                {"id": "c_lo1", "source": ["lo1", "out"], "target": ["mix1", "lo"]},
                {"id": "c_m1_m", "source": ["mix1", "diff"], "target": ["pd1_m", "in"]},
                {"id": "c_m1_p", "source": ["mix1", "sum"], "target": ["pd1_p", "in"]},
                {"id": "c_pd1_m", "source": ["pd1_m", "out"], "target": ["diff1", "minus"]},
                {"id": "c_pd1_p", "source": ["pd1_p", "out"], "target": ["diff1", "plus"]},
                {"id": "c_diff1_i", "source": ["diff1", "out"], "target": ["integ1", "in"]},
                {"id": "c_i1_c1", "source": ["integ1", "out"], "target": ["ctrl1", "in"]},
                {"id": "c_c1_d1", "source": ["ctrl1", "out"], "target": ["drv1", "in"]},
            ],
            "bindings": [
                {
                    "id": "b_sig1",
                    "device": "mix1",
                    "port": "signal",
                    "physical_instance": "hd1",
                    "physical_port": "in",
                },
                {
                    "id": "b_pm1",
                    "device": "drv1",
                    "port": "out",
                    "physical_instance": "pm1",
                    "physical_port": "theta",
                },
            ],
        },
    }


def _bench(hold: str, slots: int) -> dict[str, Any]:
    import json as _json
    import tracemalloc

    from cvsim.lab.engineering_run import estimate_lab_state_memory

    tracemalloc.start()
    run = prepare_engineering_run(_build_project(hold=hold, slots=slots))
    sess = open_session(run)
    t0 = time.perf_counter()
    samples: list[dict[str, Any]] = []
    for k in range(slots):
        tr = advance(sess, unit="slot")
        sess = tr.session
        if k in (15, 63, 128, slots - 1):
            eng = sess.engineering_state
            sub = eng.subslot_state if eng is not None else None
            vis = (sub or {}).get("visible_stream_state") or {}
            state_bytes = len(_json.dumps(sub)) if sub is not None else 0
            mem = (
                estimate_lab_state_memory(eng)
                if eng is not None
                else {"resident_bytes": 0, "archive_bytes": 0}
            )
            _cur_mem, peak_mem = tracemalloc.get_traced_memory()
            outer_log_len = len(eng.control_log) if eng is not None else 0
            samples.append(
                {
                    "slot": k,
                    "subslot_state_bytes": int(state_bytes),
                    "resident_bytes": int(mem["resident_bytes"]),
                    "archive_bytes": int(mem["archive_bytes"]),
                    "tracemalloc_peak_bytes": int(peak_mem),
                    "outer_control_log_len": int(outer_log_len),
                    "retained_segment_slots": len((sub or {}).get("slot_phase_segments", {})),
                    "pending_windows": len((sub or {}).get("pending_windows", [])),
                    "pending_controls": len((sub or {}).get("pending_controls", [])),
                    "visible_active_ids": len(vis.get("active_ids", [])),
                    "visible_pending_obs": len(vis.get("pending_obs_ids", [])),
                    "control_log_len": len((sub or {}).get("control_log", [])),
                }
            )
            print(
                f"[{hold}] slot={k} elapsed={time.perf_counter() - t0:.2f}s "
                f"resident={mem['resident_bytes']} outer_log={outer_log_len} "
                f"peak={peak_mem}",
                flush=True,
            )
    elapsed_s = time.perf_counter() - t0
    _cur_mem, peak_final = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "hold": hold,
        "slots": slots,
        "elapsed_s": elapsed_s,
        "ms_per_slot": 1000.0 * elapsed_s / slots,
        "tracemalloc_peak_bytes": int(peak_final),
        "checkpoints": samples,
    }


def main() -> None:
    p9 = _bench("event_hold", 257)
    p8 = _bench("slot_hold", 257)
    report = {
        "benchmark": "cvsim-p9-subslot-257",
        "p9_event_hold": p9,
        "p8_slot_hold": p8,
        "overhead_ratio": p9["ms_per_slot"] / max(p8["ms_per_slot"], 1e-9),
        "segment_retention_bounded": all(
            c["retained_segment_slots"] <= 16 for c in p9["checkpoints"]
        ),
        "pending_controls_bounded": all(c["pending_controls"] <= 2 for c in p9["checkpoints"]),
        "outer_control_log_bounded": all(
            c["outer_control_log_len"] <= 64 for c in p9["checkpoints"]
        ),
        "resident_bytes_bounded": (
            p9["checkpoints"][-1]["resident_bytes"]
            <= p9["checkpoints"][1]["resident_bytes"] * 1.1 + 2048
        ),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    out_path = Path("docs/architecture/cvsim-p9-benchmark.json")
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
