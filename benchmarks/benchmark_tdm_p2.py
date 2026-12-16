"""P2 T7 benchmarks: comparison matrix, bounded lengths and memory accounting.

Run from the repository root::

    uv run --no-sync python -m benchmarks.benchmark_tdm_p2 --slots 257 514 1028

The report is written to ``docs/architecture/cvsim-p2-benchmark-report.json``
unless ``--output`` is supplied; ``benchmarks/latest.json`` is never touched.
Peak process working sets are measured in isolated child processes by invoking
this module with ``--isolated-case <name>`` on Windows via ctypes/psapi
``GetProcessMemoryInfo``; Python temporary peaks use ``tracemalloc`` on a
separate pass so timings are not polluted.  Runtime array bytes are exact
``ndarray.nbytes`` sums; container/record counts are separate from caller-side
archives and allocator/process-RSS peaks.
"""

from __future__ import annotations

import argparse
import gc
import json
import math
import statistics
import subprocess
import sys
import time
import tracemalloc
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

from cvsim.tdm.budget import estimate_stream_memory
from cvsim.tdm.compiler import Plan, compile_network
from cvsim.tdm.config import OBSERVATION_STAGES, RunConfig
from cvsim.tdm.moments import MomentQuery, initialize_moments
from cvsim.tdm.network import (
    Connection,
    Network,
    beamsplitter,
    coherent_source,
    delay,
    homodyne,
)
from cvsim.tdm.runtime import RunState, initialize, step_slot
from cvsim.tdm.xingqi import (
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_query,
    xingqi_nullifier_targets,
)

DEFAULT_OUTPUT = Path("docs/architecture/cvsim-p2-benchmark-report.json")


def _two_path_loop(d: int = 3, *, alpha: complex = 0.7) -> Network:
    return Network(
        instances=(
            coherent_source("src", alpha),
            beamsplitter("bs", -math.pi / 4, 0.0),
            homodyne("hd", 0.0),
            delay("dly", d),
        ),
        connections=(
            Connection(source=("src", "out"), target=("bs", "in0")),
            Connection(source=("bs", "out0"), target=("hd", "in")),
            Connection(source=("bs", "out1"), target=("dly", "in")),
            Connection(source=("dly", "out"), target=("bs", "in1")),
        ),
        name="two_path_loop",
    )


def _xingqi_plan() -> tuple[XingqiSpec, Plan]:
    spec = XingqiSpec.for_case("baseline")
    return spec, compile_network(build_xingqi_network(spec, quadrature="x"))


def _config(
    *,
    gate_impl: str = "dense",
    check_policy: str = "strict",
    history: str = "full",
    observe: tuple[str, ...] = (),
    measurement_mode: str = "mean",
    seed: int = 0,
) -> RunConfig:
    return RunConfig(
        measurement_mode=measurement_mode,
        observe=observe,
        gate_impl=gate_impl,
        check_policy=check_policy,
        history=history,
        seed=seed,
    )


def _peak_working_set_bytes() -> dict[str, int]:
    """Windows process memory counters via ctypes psapi GetProcessMemoryInfo."""

    if sys.platform != "win32":
        raise RuntimeError("process peak measurement is implemented for Windows only")
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    ok = psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    )
    if not ok:
        raise OSError("GetProcessMemoryInfo failed")
    return {
        "peak_working_set_bytes": int(counters.PeakWorkingSetSize),
        "working_set_bytes": int(counters.WorkingSetSize),
        "peak_pagefile_bytes": int(counters.PeakPagefileUsage),
    }


def _array_bytes(state: RunState) -> dict[str, int]:
    tdm = state.tdm
    v_bytes = int(tdm.state.V.nbytes)
    mean_bytes = int(tdm.state.rbar.nbytes)
    pending = 0
    retained = 0
    if state.moment_state is not None:
        for window in state.moment_state.pending.values():
            pending += int(
                window.mean.nbytes + window.covariance.nbytes + window.cross.nbytes
            )
        for result in state.moment_state.results:
            retained += int(result.mean.nbytes + result.covariance.nbytes)
    slice_bytes = sum(
        int(value.state.V.nbytes + value.state.rbar.nbytes)
        for value in state.slices.values()
    )
    return {
        "covariance_bytes": v_bytes,
        "mean_bytes": mean_bytes,
        "moment_pending_arrays_bytes": pending,
        "moment_retained_arrays_bytes": retained,
        "slice_arrays_bytes": slice_bytes,
        "runtime_arrays_bytes": v_bytes + mean_bytes + pending + retained + slice_bytes,
    }


def _state_metrics(state: RunState) -> dict[str, Any]:
    tdm = state.tdm
    record_status = Counter(
        str(getattr(record, "status", "unknown"))
        for record in tdm.records.values()
    )
    arrays = _array_bytes(state)
    try:
        in_flight = len(tdm.in_flight)
    except TypeError:
        in_flight = len(tuple(tdm.in_flight))
    return {
        "slot": state.slot,
        "active_modes_end": tdm.nmode,
        "active_modes_peak": state.active_peak,
        "queue_modes_in_flight_end": in_flight,
        "delay_available_end": len(state.delay_available),
        "pending_controls_end": len(state.pending_controls),
        "records_len_end": len(tdm.records),
        "record_status_counts_end": dict(record_status),
        "container_lengths_end": {
            "logs": len(state.logs),
            "readouts": len(state.readouts),
            "consumed": len(state.consumed),
            "named_outputs": len(state.named_outputs),
            "slices": len(state.slices),
            "moment_pending": (
                len(state.moment_state.pending) if state.moment_state else 0
            ),
            "moment_results_retained": (
                len(state.moment_state.results) if state.moment_state else 0
            ),
        },
        "container_peaks": dict(state.container_peaks),
        "arrays": arrays,
        "readouts_end": len(state.readouts),
        "logs_end": len(state.logs),
        "slices_end": len(state.slices),
    }


def _stats(times: list[float]) -> dict[str, float]:
    if not times:
        return {
            "count": 0,
            "median_s": float("nan"),
            "p95_s": float("nan"),
            "max_s": float("nan"),
            "min_s": float("nan"),
            "mean_s": float("nan"),
            "total_s": 0.0,
        }
    return {
        "count": len(times),
        "median_s": float(statistics.median(times)),
        "p95_s": float(np.percentile(times, 95)),
        "max_s": float(max(times)),
        "min_s": float(min(times)),
        "mean_s": float(statistics.fmean(times)),
        "total_s": float(sum(times)),
    }


def _run(
    plan: Plan,
    config: RunConfig,
    slots: int,
    *,
    query: MomentQuery | None = None,
    archive_delivered: bool = False,
    track_tracemalloc: bool = False,
) -> dict[str, Any]:
    if track_tracemalloc:
        tracemalloc.start()
    init_began = time.perf_counter()
    if query is not None:
        state = initialize_moments(plan, config, (query,))
    else:
        state = initialize(plan, config)
    init_s = time.perf_counter() - init_began
    times: list[float] = []
    delivered_moment_results = 0
    delivered_log_records = 0
    delivered_readout_records = 0
    archived: list[Any] = []
    archived_array_bytes = 0
    for _ in range(slots):
        began = time.perf_counter()
        result = step_slot(plan, state)
        times.append(time.perf_counter() - began)
        state = result.state
        delivered_log_records += len(result.events)
        delivered_readout_records += len(result.records)
        delivered_moment_results += len(result.moment_results)
        if archive_delivered:
            archived.append(
                (tuple(result.events), tuple(result.records), tuple(result.moment_results))
            )
            for moment_result in result.moment_results:
                archived_array_bytes += int(
                    moment_result.mean.nbytes + moment_result.covariance.nbytes
                )
    tracemalloc_info = None
    if track_tracemalloc:
        current_bytes, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        # Drop the state after measuring the live peak; then measure what a
        # caller archive keeps independently of runtime containers.
        del state
        gc.collect()
        tracemalloc_info = {
            "current_bytes_with_state_and_archive": int(current_bytes),
            "peak_bytes": int(peak_bytes),
            "note": "tracemalloc tracks Python allocations, not ndarray buffers",
        }
        # Re-run metrics not possible after deletion; caller must ask track on
        # a separate run before metrics are needed below.
        return {
            "init_s": init_s,
            "slot_timing": _stats(times),
            "delivered": {
                "moment_results": delivered_moment_results,
                "log_records": delivered_log_records,
                "readout_records": delivered_readout_records,
                "archived_chunk_count": len(archived) if archive_delivered else 0,
                "archived_moment_array_bytes": archived_array_bytes,
            },
            "tracemalloc": tracemalloc_info,
        }
    metrics = _state_metrics(state)
    return {
        "init_s": float(init_s),
        "slot_timing": _stats(times),
        "delivered": {
            "moment_results": delivered_moment_results,
            "log_records": delivered_log_records,
            "readout_records": delivered_readout_records,
            "archived_chunk_count": len(archived) if archive_delivered else 0,
            "archived_moment_array_bytes": archived_array_bytes,
        },
        "state": metrics,
    }


def _comparison_cases() -> list[dict[str, Any]]:
    cases = []
    configs = [
        (
            "dense_strict_full",
            "dense",
            "strict",
            "full",
            "baseline: dense gates, strict checks, full history",
        ),
        ("local_strict_full", "local", "strict", "full", "change gate_impl dense -> local"),
        ("local_slot_full", "local", "slot", "full", "change check_policy strict -> slot"),
        ("local_slot_bounded", "local", "slot", "bounded", "change history full -> bounded"),
    ]
    for label, gate, check, history, change in configs:
        cases.append(
            {
                "label": label,
                "network": "two_path_loop_d3",
                "config": {
                    "measurement_mode": "mean",
                    "observe": [],
                    "gate_impl": gate,
                    "check_policy": check,
                    "history": history,
                },
                "change_from_previous": change,
                "slots": 5,
            }
        )
        cases.append(
            {
                "label": label,
                "network": "xingqi_baseline_x",
                "config": {
                    "measurement_mode": "mean",
                    "observe": [],
                    "gate_impl": gate,
                    "check_policy": check,
                    "history": history,
                },
                "change_from_previous": change,
                "slots": 4,
            }
        )
    return cases


def _case_spec(name: str) -> tuple[Plan, RunConfig, int, MomentQuery | None]:
    spec, xingqi_plan = _xingqi_plan()
    if name == "two_path_loop_d3":
        plan = compile_network(_two_path_loop(3))
        # Caller only uses the config in case definitions; this branch is not
        # used for direct isolated names.
        raise ValueError("two_path_loop_d3 needs a config from the comparison matrix")
    if name == "xingqi_baseline_x":
        return xingqi_plan, _config(observe=()), 4, None
    if name == "sliding":
        return xingqi_plan, _config(
            gate_impl="local", check_policy="slot", history="bounded", observe=()
        ), 130, MomentQuery(
            name="sliding_x",
            targets=tuple(xingqi_nullifier_targets("x", readout_offset=spec.readout_offset)),
            sliding_first=0,
            sliding_last=None,
            sliding_period=1,
        )
    if name.startswith("bounded_"):
        slots = int(name.split("_", 1)[1])
        return (
            xingqi_plan,
            _config(
                gate_impl="local", check_policy="slot", history="bounded", observe=()
            ),
            slots,
            xingqi_nullifier_query(spec, "x"),
        )
    if name == "dense_tdm_short":
        return xingqi_plan, _config(observe=()), 4, None
    if name == "t0_reference":
        return xingqi_plan, _config(
            observe=tuple(OBSERVATION_STAGES),
            measurement_mode="sample",
            seed=0,
        ), 4, None
    if name == "caller_archive_257":
        return (
            xingqi_plan,
            _config(
                gate_impl="local", check_policy="slot", history="bounded", observe=()
            ),
            257,
            xingqi_nullifier_query(spec, "x"),
        )
    raise ValueError(f"unknown isolated case {name!r}")


def _isolated_case(name: str) -> None:
    start_peak = _peak_working_set_bytes()
    plan, config, slots, query = _case_spec(name)
    if name == "caller_archive_257":
        result = _run(plan, config, slots, query=query, archive_delivered=True)
    else:
        result = _run(plan, config, slots, query=query)
    end_peak = _peak_working_set_bytes()
    payload = {
        "isolated_case": name,
        "platform": sys.platform,
        "tool": "ctypes psapi GetProcessMemoryInfo",
        "peak_working_set_bytes": end_peak["peak_working_set_bytes"],
        "baseline_working_set_before_case_bytes": start_peak["working_set_bytes"],
        "current_working_set_bytes": end_peak["working_set_bytes"],
        "peak_pagefile_bytes": end_peak["peak_pagefile_bytes"],
        "result": result,
    }
    print(json.dumps(payload, ensure_ascii=False))


def _run_comparison_matrix() -> list[dict[str, Any]]:
    plan_two = compile_network(_two_path_loop(3))
    _spec, plan_xingqi = _xingqi_plan()
    results: list[dict[str, Any]] = []
    for case in _comparison_cases():
        plan = plan_two if case["network"] == "two_path_loop_d3" else plan_xingqi
        config = RunConfig(
            measurement_mode=case["config"]["measurement_mode"],
            observe=tuple(case["config"]["observe"]),
            gate_impl=case["config"]["gate_impl"],
            check_policy=case["config"]["check_policy"],
            history=case["config"]["history"],
            seed=0,
        )
        entry = dict(case)
        entry["result"] = _run(plan, config, case["slots"])
        results.append(entry)
    return results


def _run_bounded_lengths(slots_list: list[int]) -> list[dict[str, Any]]:
    spec, plan = _xingqi_plan()
    config = _config(
        gate_impl="local", check_policy="slot", history="bounded", observe=()
    )
    query = xingqi_nullifier_query(spec, "x")
    entries = []
    for slots in slots_list:
        estimate = estimate_stream_memory(plan, config, (query,), slots=slots)
        result = _run(plan, config, slots, query=query)
        entries.append(
            {
                "name": f"bounded_{slots}",
                "slots": slots,
                "config": {
                    "measurement_mode": "mean",
                    "observe": [],
                    "gate_impl": "local",
                    "check_policy": "slot",
                    "history": "bounded",
                },
                "query": query.name,
                "stream_estimate": estimate,
                "result": result,
            }
        )
    return entries


def _run_sliding() -> dict[str, Any]:
    plan, config, slots, query = _case_spec("sliding")
    estimate = estimate_stream_memory(plan, config, (query,), slots=slots)
    result = _run(plan, config, slots, query=query)
    return {
        "name": "sliding_130",
        "slots": slots,
        "config": {
            "measurement_mode": "mean",
            "observe": [],
            "gate_impl": "local",
            "check_policy": "slot",
            "history": "bounded",
        },
        "query": query.name,
        "stream_estimate": estimate,
        "result": result,
    }


def _run_t0_reference() -> dict[str, Any]:
    plan, config, slots, query = _case_spec("t0_reference")
    result = _run(plan, config, slots, query=query)
    return {
        "name": "t0_reference_four_source_4_slots",
        "config": {
            "measurement_mode": "sample",
            "seed": 0,
            "repeat": 0,
            "observe": list(OBSERVATION_STAGES),
            "gate_impl": "dense",
            "check_policy": "strict",
            "history": "full",
        },
        "slots": slots,
        "result": result,
        "note": "same P1/T0 default config as the T0 short benchmark",
    }


def _run_caller_archive() -> dict[str, Any]:
    spec, plan = _xingqi_plan()
    config = _config(
        gate_impl="local", check_policy="slot", history="bounded", observe=()
    )
    query = xingqi_nullifier_query(spec, "x")
    result = _run(plan, config, 257, query=query, archive_delivered=True)
    return {
        "name": "caller_archive_257_bounded_fixed_nullifier",
        "slots": 257,
        "note": (
            "caller keeps delivered logs/records/moment results separately; "
            "runtime clears its live containers"
        ),
        "result": result,
    }


def _run_tracemalloc() -> dict[str, Any]:
    # Use a fresh small bounded run so tracemalloc is not polluted by the main
    # benchmark's state; return peak/current before dropping the state in _run.
    spec, plan = _xingqi_plan()
    config = _config(
        gate_impl="local", check_policy="slot", history="bounded", observe=()
    )
    query = xingqi_nullifier_query(spec, "x")
    result = _run(
        plan, config, 257, query=query, archive_delivered=False, track_tracemalloc=True
    )
    return {
        "name": "bounded_257_with_moment_query",
        "note": (
            "tracemalloc tracks Python allocations only; "
            "ndarray buffers are reported separately"
        ),
        "result": result,
    }


def run_all(
    *,
    slots_list: list[int],
    include_isolated: bool = True,
    include_tracemalloc: bool = True,
) -> dict[str, Any]:
    began = time.perf_counter()
    report: dict[str, Any] = {
        "mode": "benchmark_tdm_p2",
        "platform": sys.platform,
        "python": sys.version,
        "measurement_scope": {
            "runtime_arrays": (
                "ndarray.nbytes (V, rbar, pending/retained moment arrays, slices)"
            ),
            "python_temporary": "tracemalloc peak in a separate pass",
            "process_peak": (
                "Windows isolated child PeakWorkingSetSize via ctypes psapi "
                "GetProcessMemoryInfo"
            ),
            "caller_archive": (
                "delivered logs/records/moment results kept by caller, "
                "separate from runtime containers"
            ),
            "allocator_cache": "not treated as a leak by itself",
        },
        "comparison_matrix": _run_comparison_matrix(),
        "t0_reference": _run_t0_reference(),
        "bounded_lengths": _run_bounded_lengths(slots_list),
        "sliding_query": _run_sliding(),
        "caller_archive": _run_caller_archive(),
        "isolated_process_peaks": {},
        "tracemalloc": None,
    }
    if include_tracemalloc:
        report["tracemalloc"] = _run_tracemalloc()
    if include_isolated:
        for name in [
            "dense_tdm_short",
            "bounded_257",
            "bounded_514",
            "bounded_1028",
            "sliding",
            "t0_reference",
            "caller_archive_257",
        ]:
            proc = subprocess.run(
                [sys.executable, "-m", "benchmarks.benchmark_tdm_p2", "--isolated-case", name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                cwd=Path(__file__).resolve().parent.parent,
                check=False,
            )
            if proc.returncode != 0:
                report["isolated_process_peaks"][name] = {
                    "error": f"child exit {proc.returncode}",
                    "stderr": proc.stderr[-2000:],
                }
            else:
                try:
                    report["isolated_process_peaks"][name] = json.loads(proc.stdout)
                except json.JSONDecodeError:
                    report["isolated_process_peaks"][name] = {
                        "error": "child did not emit JSON",
                        "stdout": proc.stdout[-2000:],
                        "stderr": proc.stderr[-2000:],
                    }
    report["wall_seconds"] = float(time.perf_counter() - began)
    return report


def _print_summary(report: dict[str, Any]) -> None:
    print("P2 T7 benchmark")
    print("comparison matrix:")
    for entry in report["comparison_matrix"]:
        result = entry["result"]
        timing = result["slot_timing"]
        arrays = result["state"]["arrays"]["runtime_arrays_bytes"]
        print(
            f"  {entry['network']:22s} {entry['label']:20s} "
            f"median={timing['median_s']:.6f}s max={timing['max_s']:.6f}s "
            f"runtime_arrays={arrays}B active_end={result['state']['active_modes_end']}"
        )
    print("T0 reference:", report["t0_reference"]["result"]["slot_timing"])
    print("bounded lengths:")
    for entry in report["bounded_lengths"]:
        result = entry["result"]
        state = result["state"]
        print(
            f"  slots={entry['slots']:4d} median={result['slot_timing']['median_s']:.6f}s "
            f"p95={result['slot_timing']['p95_s']:.6f}s "
            f"max={result['slot_timing']['max_s']:.6f}s "
            f"active_end={state['active_modes_end']} active_peak={state['active_modes_peak']} "
            f"peaks={state['container_peaks']} arrays={state['arrays']['runtime_arrays_bytes']}B"
        )
    sliding = report["sliding_query"]["result"]
    print(
        "sliding 130 slots:",
        "median=", round(sliding["slot_timing"]["median_s"], 6),
        "end_pending=", sliding["state"]["container_lengths_end"]["moment_pending"],
        "pending_peak=", sliding["state"]["container_peaks"].get("moment_windows"),
    )
    print("tracemalloc:", report.get("tracemalloc", {}).get("result", {}).get("tracemalloc"))
    print("isolated process peaks:", sorted(report["isolated_process_peaks"]))
    print("wall_seconds:", round(report["wall_seconds"], 2))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slots", type=int, nargs="+", default=[257, 514, 1028])
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--skip-isolated", action="store_true")
    parser.add_argument("--skip-tracemalloc", action="store_true")
    parser.add_argument("--isolated-case", choices=[
        "dense_tdm_short", "bounded_257", "bounded_514", "bounded_1028",
        "sliding", "t0_reference", "caller_archive_257",
    ])
    args = parser.parse_args(argv)
    if args.isolated_case is not None:
        _isolated_case(args.isolated_case)
        return
    report = run_all(
        slots_list=list(args.slots),
        include_isolated=not args.skip_isolated,
        include_tracemalloc=not args.skip_tracemalloc,
    )
    report["slots_requested"] = list(args.slots)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    _print_summary(report)
    print("wrote", args.output)


if __name__ == "__main__":
    main()
