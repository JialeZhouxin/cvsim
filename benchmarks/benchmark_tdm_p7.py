# ruff: noqa: E402, I001
"""P7C resource and acceptance benchmark for incremental, grouping and local paths.

Usage::

    uv run --no-sync python -m benchmarks.benchmark_tdm_p7 --slots 257 514 1028 \
        --out docs/architecture/cvsim-p7-benchmark.json

All inputs are synthetic software-verification fixtures.  P2/P6 baseline files
are never overwritten unless the caller explicitly passes their path to
``--out``.  Timings depend on host load; they are recorded for comparison.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

for _thread_var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_thread_var, "1")

import numpy as np

from cvsim.lab.engineering_checkpoint import (
    decode_engineering_session_checkpoint as _decode_eng_session,
)
from cvsim.lab.engineering_checkpoint import (
    encode_engineering_session_checkpoint as _encode_eng_session,
)
from cvsim.lab.engineering_local import (
    estimate_lab_state_bytes,
    recompute_lab_engineering_full,
    recompute_lab_engineering_range,
    retain_lab_checkpoints,
)
from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    initialize_lab_engineering_state,
    prepare_engineering_run,
)
from cvsim.lab.experiment_analysis import resolve_analysis_source
from cvsim.lab.experiment_recompute import (
    build_readout_overrides,
    plan_recompute,
    recompute_readout,
)
from cvsim.lab.experiment_session import advance as advance_session
from cvsim.lab.experiment_session import open_session as open_experiment_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm import runtime
from cvsim.tdm.budget import (
    estimate_grouping_memory,
    estimate_incremental_memory,
    estimate_stream_memory,
)
from cvsim.tdm.compiler import Plan, compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import BudgetError
from cvsim.tdm.grouping import GroupedState, run_grouped
from cvsim.tdm.incremental import (
    Change,
    IncrementalRunner,
    compare_runs,
    replace_parameter,
    run_incremental_stream,
)
from cvsim.tdm.moments import MomentQuery, initialize_moments
from cvsim.tdm.network import (
    Connection,
    Network,
    beamsplitter,
    coherent_source,
    delay,
    homodyne,
    keep,
    phase_shifter,
)
from cvsim.tdm.runtime import RunState
from cvsim.tdm.xingqi import (
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_query,
)

ROOT = Path(__file__).resolve().parent.parent
P5_FIXTURE_DIR = ROOT / "tests" / "fixtures" / "p5"
PERIOD = 40e-9


def _stats(samples: list[float]) -> dict[str, float]:
    if not samples:
        return {
            "count": 0,
            "median_s": 0.0,
            "p95_s": 0.0,
            "max_s": 0.0,
            "min_s": 0.0,
            "mean_s": 0.0,
            "total_s": 0.0,
        }
    ordered = sorted(samples)
    p95 = ordered[min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)]
    return {
        "count": len(samples),
        "median_s": float(statistics.median(ordered)),
        "p95_s": float(p95),
        "max_s": float(max(ordered)),
        "min_s": float(min(ordered)),
        "mean_s": float(statistics.fmean(ordered)),
        "total_s": float(sum(ordered)),
    }


def _timed(fn: Any, *, repeats: int, warmup: int) -> tuple[list[float], Any]:
    result: Any = None
    for _ in range(int(warmup)):
        result = fn()
    samples: list[float] = []
    for _ in range(int(repeats)):
        began = time.perf_counter()
        result = fn()
        samples.append(time.perf_counter() - began)
    return samples, result


def _wire(source: tuple[str, str], target: tuple[str, str]) -> Connection:
    return Connection(source=source, target=target)


def _two_path_loop(d: int = 2) -> Network:
    return Network(
        instances=(
            coherent_source("src", 0.7),
            beamsplitter("bs", -math.pi / 4, 0.0),
            homodyne("hd", 0.0),
            delay("dly", d),
        ),
        connections=(
            _wire(("src", "out"), ("bs", "in0")),
            _wire(("bs", "out0"), ("hd", "in")),
            _wire(("bs", "out1"), ("dly", "in")),
            _wire(("dly", "out"), ("bs", "in1")),
        ),
        name="two_path_loop_p7",
    )


def _sample_config(
    *, history: str = "full", budget_bytes: int | None = None
) -> RunConfig:
    return RunConfig(
        measurement_mode="sample",
        seed=5,
        repeat=0,
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history=history,
        budget_bytes=budget_bytes,
    )


def _independent_keep_network(channels: int = 4) -> Network:
    instances: list[Any] = []
    connections: list[Connection] = []
    for i in range(channels):
        instances.extend(
            [
                coherent_source(f"s{i}", 0.2 + 0.03 * i),
                phase_shifter(f"ph{i}", 0.1 * (i + 1)),
                keep(f"k{i}"),
            ]
        )
        connections.extend(
            [
                _wire((f"s{i}", "out"), (f"ph{i}", "in")),
                _wire((f"ph{i}", "out"), (f"k{i}", "in")),
            ]
        )
    return Network(
        instances=tuple(instances),
        connections=tuple(connections),
        name="independent_keep_p7",
    )


def _merge_split_network(channels: int = 4) -> Network:
    instances: list[Any] = []
    connections: list[Connection] = []
    for pair in range(channels // 2):
        i0 = 2 * pair
        i1 = i0 + 1
        bs = f"bs{pair}"
        instances.extend(
            [
                coherent_source(f"s{i0}", 0.2 + 0.03 * i0),
                coherent_source(f"s{i1}", 0.2 + 0.03 * i1),
                phase_shifter(f"ph{i0}", 0.1 * (i0 + 1)),
                phase_shifter(f"ph{i1}", 0.1 * (i1 + 1)),
                beamsplitter(bs, 0.0, 0.0),
                keep(f"k{i0}"),
                keep(f"k{i1}"),
            ]
        )
        connections.extend(
            [
                _wire((f"s{i0}", "out"), (f"ph{i0}", "in")),
                _wire((f"s{i1}", "out"), (f"ph{i1}", "in")),
                _wire((f"ph{i0}", "out"), (bs, "in0")),
                _wire((f"ph{i1}", "out"), (bs, "in1")),
                _wire((bs, "out0"), (f"k{i0}", "in")),
                _wire((bs, "out1"), (f"k{i1}", "in")),
            ]
        )
    return Network(
        instances=tuple(instances),
        connections=tuple(connections),
        name="merge_split_p7",
    )


def _replay_config_no_measure(*, observe: tuple[str, ...] = ("slot_end",)) -> RunConfig:
    return RunConfig(
        measurement_mode="replay",
        readouts={},
        observe=observe,
        history="full",
        gate_impl="local",
        check_policy="slot",
        seed=0,
        repeat=0,
    )


def _xingqi_plan(case_id: str = "baseline") -> tuple[XingqiSpec, Plan]:
    spec = XingqiSpec.for_case(case_id)
    return spec, compile_network(build_xingqi_network(spec, quadrature="x"))


def _xingqi_config(*, measurement_mode: str = "mean") -> RunConfig:
    return RunConfig(
        measurement_mode=measurement_mode,
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="bounded",
        seed=0,
        repeat=0,
    )


def _aligned_slice(sl: Any) -> tuple[tuple[Any, ...], np.ndarray, np.ndarray]:
    order = tuple(sorted(sl.modes))
    idx = [sl.modes.index(mode) for mode in order]
    m = len(order)
    xxpp = idx + [m + i for i in idx]
    return (
        order,
        np.asarray(sl.state.V[np.ix_(xxpp, xxpp)], dtype=float),
        np.asarray(sl.state.rbar[xxpp], dtype=float),
    )


def _run_dense(plan: Plan, config: RunConfig, slots: int) -> tuple[Any, dict[Any, Any]]:
    state = runtime.initialize(plan, config)
    slices: dict[Any, Any] = {}
    for _ in range(slots):
        step = runtime.step_slot(plan, state)
        state = step.state
        for item in step.slices:
            slices[(item.slot, item.stage)] = item
    return state, slices


def _state_arrays_bytes(tdm: Any) -> int:
    return int(tdm.state.V.nbytes) + int(tdm.state.rbar.nbytes)


def _state_metrics(state: RunState) -> dict[str, Any]:
    tdm = state.tdm
    try:
        in_flight = len(tdm.in_flight)
    except TypeError:
        in_flight = len(tuple(tdm.in_flight))
    pending = len(state.moment_state.pending) if state.moment_state else 0
    retained = len(state.moment_state.results) if state.moment_state else 0
    record_status = Counter(
        str(getattr(record, "status", "unknown")) for record in tdm.records.values()
    )
    return {
        "slot": state.slot,
        "active_modes_end": tdm.nmode,
        "active_modes_peak": state.active_peak,
        "queue_modes_in_flight_end": in_flight,
        "delay_available_end": len(state.delay_available),
        "pending_controls_end": len(state.pending_controls),
        "records_len_end": len(tdm.records),
        "record_status_counts_end": dict(record_status),
        "moment_pending_end": pending,
        "moment_results_retained": retained,
        "moment_pending_peak": int(state.container_peaks.get("moment_windows", 0)),
        "logs_end": len(state.logs),
        "readouts_end": len(state.readouts),
        "container_peaks": dict(state.container_peaks),
        "runtime_arrays_bytes": _state_arrays_bytes(tdm),
        "runtime_arrays_bytes_peak": int(
            getattr(state, "_p7_arrays_peak", _state_arrays_bytes(tdm))
        ),
    }


def _run_timed_slots(
    plan: Plan,
    config: RunConfig,
    slots: int,
    *,
    query: MomentQuery | None = None,
) -> dict[str, Any]:
    if query is not None:
        state = initialize_moments(plan, config, (query,))
    else:
        state = runtime.initialize(plan, config)
    slot_times: list[float] = []
    delivered_events = 0
    delivered_records = 0
    delivered_moments = 0
    moment_details: list[dict[str, Any]] = []
    arrays_peak = _state_arrays_bytes(state.tdm)
    for _ in range(slots):
        began = time.perf_counter()
        step = runtime.step_slot(plan, state)
        slot_times.append(time.perf_counter() - began)
        state = step.state
        arrays_peak = max(arrays_peak, _state_arrays_bytes(state.tdm))
        delivered_events += len(step.events)
        delivered_records += len(step.records)
        delivered_moments += len(step.moment_results)
        for result in step.moment_results:
            covariance = np.asarray(result.covariance, dtype=float)
            mean = np.asarray(result.mean, dtype=float)
            moment_details.append(
                {
                    "name": getattr(result, "name", None)
                    or getattr(result, "query", None),
                    "target_names": list(getattr(result, "target_names", ()) or ()),
                    "mean": [float(v) for v in mean.reshape(-1)],
                    "variance_diag": [float(v) for v in np.diag(covariance)],
                    "mean_shape": list(mean.shape),
                    "covariance_shape": list(covariance.shape),
                }
            )
    state._p7_arrays_peak = arrays_peak
    moment_names = moment_details[-2:]
    return {
        "slot_timing": _stats(slot_times),
        "delivered": {
            "events": delivered_events,
            "records": delivered_records,
            "moment_results": delivered_moments,
        },
        "moment_results_tail": moment_names,
        "moment_results_details": moment_details[-2:],
        "state": _state_metrics(state),
    }


def _peak_working_set_bytes() -> dict[str, int]:
    if sys.platform != "win32":
        raise RuntimeError("process peak measurement is implemented for Windows only")

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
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
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
        ctypes.c_uint32,
    ]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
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


def _state_footprint(state: RunState) -> int:
    from cvsim.tdm.budget import estimate_state_footprint

    return int(estimate_state_footprint(state)["state_bytes"])


def _bench_incremental(*, repeats: int, warmup: int) -> dict[str, Any]:
    network = _two_path_loop(2)
    plan = compile_network(network)
    config = _sample_config()
    slots = 48
    split_slot = slots // 2
    checkpoints = [0, slots // 4, split_slot]
    change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.35,
        effective_slot=split_slot,
        new_network=replace_parameter(network, "bs", "theta", 0.35),
    )
    setup_times: list[float] = []
    cold_times: list[float] = []
    hit_times: list[float] = []
    disabled_times: list[float] = []
    full_times: list[float] = []
    verified = False
    max_diff = 0.0
    result = None
    for iteration in range(warmup + repeats):
        began = time.perf_counter()
        runner = IncrementalRunner(
            plan, config, slots=slots, checkpoint_slots=checkpoints
        )
        setup = time.perf_counter() - began
        began = time.perf_counter()
        applied = runner.apply(change, verify=False)
        cold = time.perf_counter() - began
        began = time.perf_counter()
        hit = runner.apply(change, verify=False)
        hit_time = time.perf_counter() - began
        began = time.perf_counter()
        disabled = runner.apply(change, enabled=False)
        disabled_time = time.perf_counter() - began
        began = time.perf_counter()
        reference = runner.full_reference(change)
        full = time.perf_counter() - began
        diff = compare_runs(applied, reference, atol=1e-10)
        verified = bool(diff["matches"])
        max_diff = max(
            max_diff,
            float(diff.get("max_abs_V", 0.0) or 0.0),
            float(diff.get("readout_max_diff", 0.0) or 0.0),
        )
        if applied.mode != "incremental" or hit.mode != "incremental":
            verified = False
        if disabled.mode != "full":
            verified = False
        result = applied
        if iteration >= warmup:
            setup_times.append(setup)
            cold_times.append(cold)
            hit_times.append(hit_time)
            disabled_times.append(disabled_time)
            full_times.append(full)
    assert result is not None
    end_to_end = [s + c for s, c in zip(setup_times, cold_times, strict=True)]
    estimate = estimate_incremental_memory(
        plan, config, slots=slots, checkpoint_slots=checkpoints
    )
    tiny_rejected = False
    try:
        IncrementalRunner(
            plan,
            _sample_config(budget_bytes=1),
            slots=slots,
            checkpoint_slots=checkpoints,
        )
    except BudgetError:
        tiny_rejected = True
    runner_for_snapshots = IncrementalRunner(
        plan, config, slots=slots, checkpoint_slots=checkpoints
    )
    footprints = [
        _state_footprint(state)
        for state in runner_for_snapshots.cache.snapshots.values()
    ]
    snapshot_budget = max(footprints) if footprints else 0
    estimate_snapshot_bound = int(estimate["snapshot_state_bytes"])
    bounded = IncrementalRunner(
        plan,
        config,
        slots=slots,
        checkpoint_slots=checkpoints,
        snapshot_budget_bytes=estimate_snapshot_bound,
    )
    bounded_applied = bounded.apply(change, verify=True)
    bounded_match = compare_runs(bounded_applied, reference, atol=1e-10)["matches"]
    return {
        "case": "incremental_resource_accounting",
        "slots": slots,
        "change_slot": split_slot,
        "repeats": repeats,
        "warmup": warmup,
        "runner_setup": _stats(setup_times),
        "apply_cold": _stats(cold_times),
        "apply_plan_cache_hit": _stats(hit_times),
        "apply_disabled_full_fallback": _stats(disabled_times),
        "full_reference": _stats(full_times),
        "end_to_end_first_change": _stats(end_to_end),
        "speedup_apply_cold_vs_full": float(
            statistics.median(full_times) / statistics.median(cold_times)
        ),
        "speedup_disabled_vs_full": float(
            statistics.median(full_times) / statistics.median(disabled_times)
        ),
        "verification_matches_full": verified,
        "verification_max_abs_difference": max_diff,
        "mode": result.mode,
        "checkpoint_used": result.checkpoint_used,
        "recomputed_from_slot": result.recomputed_from_slot,
        "reused_slots": result.reused_slots,
        "replayed_slots": result.replayed_slots,
        "recomputed_slots": result.recomputed_slots,
        "budget_estimate": estimate,
        "tiny_budget_rejected_before_allocation": tiny_rejected,
        "snapshot_report": bounded.snapshot_report(),
        "actual_snapshot_max_bytes": snapshot_budget,
        "preflight_snapshot_bound_bytes": estimate_snapshot_bound,
        "bounded_apply": {
            "mode": bounded_applied.mode,
            "checkpoint_used": bounded_applied.checkpoint_used,
            "matches_full": bool(bounded_match),
        },
        "notes": [
            "warmup iterations are excluded from the timing statistics",
            "disabled apply runs the strict full path and reports "
            "fallback_reason=incremental_disabled",
        ],
    }


def _bench_incremental_stream(*, repeats: int, warmup: int) -> dict[str, Any]:
    plan = compile_network(_two_path_loop(2))
    config = _sample_config(history="bounded")
    slots = 64
    checkpoints = [0, 16, 32, 48, 64]
    batches: list[int] = []

    def run() -> Any:
        batches.clear()
        return run_incremental_stream(
            plan,
            config,
            slots=slots,
            batch_size=8,
            checkpoint_slots=checkpoints,
            on_batch=lambda batch: batches.append(len(batch["records"])),
        )

    samples, result = _timed(run, repeats=repeats, warmup=warmup)
    assert result is not None
    footprints = {
        slot: _state_footprint(state) for slot, state in result.snapshots.items()
    }
    budget = max(footprints.values()) if footprints else 0
    estimate_full = estimate_incremental_memory(
        plan, config, slots=slots, checkpoint_slots=checkpoints
    )
    estimate_snapshot_bound = int(estimate_full["snapshot_state_bytes"])
    bounded = run_incremental_stream(
        plan,
        config,
        slots=slots,
        batch_size=8,
        checkpoint_slots=checkpoints,
        snapshot_budget_bytes=estimate_snapshot_bound,
        on_batch=lambda batch: None,
    )
    estimate_stream = estimate_incremental_memory(
        plan,
        config,
        slots=slots,
        checkpoint_slots=checkpoints,
        retain_timeline=False,
        retain_result=False,
    )
    tiny_rejected = False
    try:
        run_incremental_stream(
            plan,
            _sample_config(history="bounded", budget_bytes=1),
            slots=slots,
            batch_size=8,
            checkpoint_slots=checkpoints,
            on_batch=lambda batch: None,
        )
    except BudgetError:
        tiny_rejected = True
    return {
        "case": "incremental_stream_batched_snapshots",
        "slots": slots,
        "batch_size": 8,
        "repeats": repeats,
        "warmup": warmup,
        "timing": _stats(samples),
        "accounting": result.accounting,
        "batch_record_lengths_last_run": list(batches),
        "snapshots_unbounded": sorted(result.snapshots),
        "snapshot_budget_report": dict(bounded.snapshot_report),
        "actual_snapshot_max_bytes": budget,
        "preflight_snapshot_bound_bytes": estimate_snapshot_bound,
        "snapshot_budget_retained_slots": sorted(bounded.snapshots),
        "estimate_full_return": estimate_full,
        "estimate_stream": estimate_stream,
        "tiny_budget_rejected_before_allocation": tiny_rejected,
    }


def _bench_grouping(*, repeats: int, warmup: int) -> dict[str, Any]:
    independent_network = _independent_keep_network(4)
    independent_plan = compile_network(independent_network)
    replay = _replay_config_no_measure()
    dense_state = None
    independent_result = None
    dense_samples: list[float] = []
    grouped_samples: list[float] = []
    dense_slices: dict[Any, Any] = {}
    for iteration in range(warmup + repeats):
        began = time.perf_counter()
        dense_state, dense_slices = _run_dense(independent_plan, replay, 6)
        dense_time = time.perf_counter() - began
        began = time.perf_counter()
        independent_result = run_grouped(independent_plan, replay, slots=6)
        grouped_time = time.perf_counter() - began
        if iteration >= warmup:
            dense_samples.append(dense_time)
            grouped_samples.append(grouped_time)
    assert dense_state is not None and independent_result is not None
    key = (5, "slot_end")
    d_order, d_v, d_r = _aligned_slice(dense_slices[key])
    g_order, g_v, g_r = _aligned_slice(independent_result.slices[key])
    same_modes = d_order == g_order
    diff_v = float(np.max(np.abs(d_v - g_v))) if same_modes and d_v.size else None
    diff_r = float(np.max(np.abs(d_r - g_r))) if same_modes and d_r.size else None

    merge_plan = compile_network(_merge_split_network(4))
    dense_merge: list[float] = []
    grouped_merge: list[float] = []
    merge_result = None
    dense_slices_m: dict[Any, Any] = {}
    for iteration in range(warmup + repeats):
        began = time.perf_counter()
        _dense_state_m, dense_slices_m = _run_dense(merge_plan, replay, 3)
        dense_time_m = time.perf_counter() - began
        began = time.perf_counter()
        merge_result = run_grouped(merge_plan, replay, slots=3, auto_split=True)
        grouped_time_m = time.perf_counter() - began
        if iteration >= warmup:
            dense_merge.append(dense_time_m)
            grouped_merge.append(grouped_time_m)
    assert merge_result is not None
    m_order, m_v, _m_r = _aligned_slice(dense_slices_m[(2, "slot_end")])
    gm_order, gm_v, _gm_r = _aligned_slice(merge_result.slices[(2, "slot_end")])
    merge_same = m_order == gm_order
    merge_diff_v = float(np.max(np.abs(m_v - gm_v))) if merge_same and m_v.size else None

    stream_plan = compile_network(_two_path_loop(2))
    stream_config = _sample_config(history="full")
    records: list[Any] = []
    events: list[dict[str, Any]] = []
    stream_samples: list[float] = []
    streamed = None
    for iteration in range(warmup + repeats):
        records.clear()
        events.clear()
        began = time.perf_counter()
        streamed = run_grouped(
            stream_plan,
            stream_config,
            slots=64,
            record_batch_size=7,
            record_consumer=records.extend,
            event_batch_size=4,
            event_consumer=events.extend,
            snapshot_slots=[0, 32, 64],
        )
        if iteration >= warmup:
            stream_samples.append(time.perf_counter() - began)
    assert streamed is not None
    legacy_estimate = estimate_grouping_memory(
        stream_plan, stream_config, slots=64, snapshot_slots=[0, 32, 64]
    )
    stream_estimate = estimate_grouping_memory(
        stream_plan,
        stream_config,
        slots=64,
        snapshot_slots=[0, 32, 64],
        retain_records=False,
        event_batch_size=4,
    )
    tiny_rejected = False
    try:
        run_grouped(
            stream_plan,
            _sample_config(history="full", budget_bytes=1),
            slots=8,
            record_batch_size=4,
            record_consumer=lambda batch: None,
            event_batch_size=2,
            event_consumer=lambda batch: None,
        )
    except BudgetError:
        tiny_rejected = True
    from cvsim.gaussian.state import GaussianState
    from cvsim.tdm.network import EventKey

    m0 = EventKey("s0", "out", 0, "coherent")
    m1 = EventKey("s1", "out", 0, "coherent")
    product = GaussianState.product(
        GaussianState.coherent(0.2), GaussianState.coherent(0.23)
    )
    weak = GroupedState.empty()
    weak_gid = weak.add_group_with_state([m0, m1], product)
    weak.groups[weak_gid].state.V[0, 1] = 1e-300
    weak.groups[weak_gid].state.V[1, 0] = 1e-300
    weak_proven = not weak.prove_split(weak_gid, [m0], [m1]).proven
    return {
        "case": "grouping_resource_accounting",
        "repeats": repeats,
        "warmup": warmup,
        "independent_four_channel": {
            "slots": 6,
            "dense": _stats(dense_samples),
            "grouped": _stats(grouped_samples),
            "speedup_grouped_vs_dense": float(
                statistics.median(dense_samples) / statistics.median(grouped_samples)
            ),
            "same_final_modes": same_modes,
            "final_V_max_abs_diff": diff_v,
            "final_rbar_max_abs_diff": diff_r,
            "final_modes": dense_state.tdm.nmode,
            "group_count": independent_result.cost["group_count"],
            "peak_grouped_covariance_bytes": independent_result.cost[
                "peak_grouped_covariance_bytes"
            ],
            "peak_single_covariance_bytes": independent_result.cost[
                "peak_single_covariance_bytes"
            ],
            "peak_covariance_byte_ratio": (
                independent_result.cost["peak_single_covariance_bytes"]
                / independent_result.cost["peak_grouped_covariance_bytes"]
                if independent_result.cost["peak_grouped_covariance_bytes"]
                else None
            ),
        },
        "merge_split": {
            "slots": 3,
            "dense": _stats(dense_merge),
            "grouped": _stats(grouped_merge),
            "same_final_modes": merge_same,
            "final_V_max_abs_diff": merge_diff_v,
            "merge_count": merge_result.cost["merge_count"],
            "split_count": merge_result.cost["split_count"],
            "same_group_merge_count": merge_result.cost["same_group_merge_count"],
            "merge_copy_bytes": merge_result.cost["merge_copy_bytes"],
            "split_copy_bytes": merge_result.cost["split_copy_bytes"],
            "split_scan_entries": merge_result.cost["split_scan_entries"],
            "merge_events_retained": len(merge_result.cost["merge_events"]),
            "split_attempts_retained": len(merge_result.cost["split_attempts"]),
            "merge_events_limit": merge_result.cost["merge_events_limit"],
            "split_attempts_limit": merge_result.cost["split_attempts_limit"],
        },
        "stream_two_path_64": {
            "slots": 64,
            "timing": _stats(stream_samples),
            "accounting": streamed.accounting,
            "records_last_run": len(records),
            "events_last_run": len(events),
            "final_active_modes": streamed.state.nmode,
            "legacy_estimate": legacy_estimate,
            "stream_estimate": stream_estimate,
            "tiny_budget_rejected_before_allocation": tiny_rejected,
        },
        "weak_1e_300_counterexample_kept_unsplit": weak_proven,
    }


def _prepare_local_fixture() -> Any:
    doc = json.loads((P5_FIXTURE_DIR / "receiver.json").read_text(encoding="utf-8"))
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


def _local_samples(slots: int) -> dict[int, dict[str, float]]:
    return {
        slot: {"hd": 0.3 + 0.1 * slot + 0.05 * ((-1) ** slot)}
        for slot in range(slots)
    }


def _local_base(run: Any, slots: int, samples: dict[int, dict[str, float]]) -> dict[str, Any]:
    state = initialize_lab_engineering_state(run)
    checkpoints: dict[int, Any] = {}
    records: list[dict[str, Any]] = []
    for slot in range(slots):
        checkpoints[slot] = state.copy()
        step = advance_lab_engineering(
            run,
            state,
            slot,
            samples[slot],
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
        records.extend(step.records)
    checkpoints[slots] = state.copy()
    return {"checkpoints": checkpoints, "records": records}


def _bench_local(*, repeats: int, warmup: int) -> dict[str, Any]:
    run = _prepare_local_fixture()
    slots = 8
    start_slot = 4
    change = {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 2e8}}
    import shutil
    import tempfile

    tmp_dir = Path(tempfile.mkdtemp(prefix="cvsim-p7-bench-local-"))
    store = ExperimentStore(tmp_dir / "local.db")
    try:
        exp_id = "p7-bench-local"
        store.create_experiment(exp_id, run, engineering_run=run)
        session = open_experiment_session(run)
        for _ in range(slots):
            transition = advance_session(session)
            session = transition.session
            branch = store.get_branch("main", exp_id)
            store.commit(
                {
                    "experiment_id": exp_id,
                    "branch_id": branch["branch_id"],
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                },
                transition,
            )
        source = resolve_analysis_source(
            store,
            exp_id,
            "main",
            {"detector": "hd", "slot_start": start_slot, "slot_stop": 6},
        )
        preview_plan = plan_recompute(store, source, change)
        history_start = int(preview_plan.history_start_slot or 0)
        output_end = int(preview_plan.output_range[1])
        overrides, _ = build_readout_overrides(run, "hd", change["patch"])
        samples: dict[int, dict[str, float]] = {}
        cursor = None
        while True:
            page = store.query_results(exp_id, "main", kind="record", limit=1000, cursor=cursor)
            for row in page["rows"]:
                payload = row.get("payload") or {}
                if payload.get("op") == "homodyne" and payload.get("instance") == "hd":
                    samples.setdefault(int(payload["slot"]), {})["hd"] = float(payload["value"])
            if not page.get("has_more") or page.get("next_cursor") is None:
                break
            cursor = page["next_cursor"]
        plan_samples: list[float] = []
        execute_samples: list[float] = []
        end_to_end_samples: list[float] = []
        optical_replay_ms_samples: list[float] = []
        full_samples: list[float] = []
        matched = False
        last_meta: dict[str, Any] = {}
        for iteration in range(warmup + repeats):
            began_total = time.perf_counter()
            began = time.perf_counter()
            plan = plan_recompute(store, source, change)
            plan_time = time.perf_counter() - began
            began = time.perf_counter()
            report = recompute_readout(store, plan)
            execute_time = time.perf_counter() - began
            total_time = time.perf_counter() - began_total
            report_dict = report.to_dict()
            last_meta = dict(report_dict.get("recompute") or {})
            began = time.perf_counter()
            full_result = recompute_lab_engineering_full(
                run,
                start_slot=history_start,
                stop_slot=output_end,
                ideal_samples_by_slot=samples,
                channel_overrides=overrides,
            )
            full_time = time.perf_counter() - began
            # Compare report rows with the strict full reference of the same
            # model and grid.
            full_windows: dict[tuple[int, str], dict[str, Any]] = {}
            for row in full_result.windows:
                if row.get("detector") != "hd":
                    continue
                row_slot = int(round(float(row["start_s"]) / PERIOD))
                full_windows[(row_slot, str(row["name"]))] = row
            matched = True
            for row in report_dict.get("rows", []):
                for item in row.get("windows", []):
                    ref = full_windows.get((int(row["slot"]), str(item["name"])))
                    if ref is None:
                        matched = False
                        continue
                    if item.get("new_valid") != bool(ref.get("valid")) or (
                        ref.get("valid")
                        and abs(float(item.get("new")) - float(ref.get("value"))) > 1e-10
                    ):
                        matched = False
            if iteration >= warmup:
                plan_samples.append(plan_time)
                execute_samples.append(execute_time)
                end_to_end_samples.append(total_time)
                optical_replay_ms_samples.append(
                    float(last_meta.get("optical_replay_ms", 0.0))
                )
                full_samples.append(full_time)
    finally:
        store.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    base = _local_base(run, 6, _local_samples(6))
    checkpoints = {slot: base["checkpoints"][slot] for slot in (0, 2, 4)}
    sizes = {
        slot: estimate_lab_state_bytes(state) for slot, state in checkpoints.items()
    }
    budget = max(sizes.values())
    retained, retention_report = retain_lab_checkpoints(
        checkpoints, budget_bytes=budget, policy="latest"
    )
    tiny_rejected = False
    try:
        retain_lab_checkpoints(checkpoints, budget_bytes=1)
    except BudgetError:
        tiny_rejected = True
    bounded_result = recompute_lab_engineering_range(
        run,
        retained,
        start_slot=2,
        stop_slot=6,
        ideal_samples_by_slot=_local_samples(6),
        mode="offline",
    )
    return {
        "case": "local_refinement_resource_accounting",
        "slots": slots,
        "selection": [start_slot, 6],
        "repeats": repeats,
        "warmup": warmup,
        "path": "plan_recompute+recompute_readout (frozen-input strict optical replay included)",
        "plan_preview": _stats(plan_samples),
        "execute_recompute_readout": _stats(execute_samples),
        "end_to_end_plan_and_execute": _stats(end_to_end_samples),
        "full_reference_same_model": _stats(full_samples),
        "optical_replay_ms": _stats(optical_replay_ms_samples),
        "optical_replay_slots": int(last_meta.get("optical_replay_slots", 0)),
        "reused_filter_prefix_slots": last_meta.get("truly_reused_slots"),
        "replayed_prefix_slots": last_meta.get("replayed_prefix_slots"),
        "new_model_slots": last_meta.get("new_model_slots"),
        "cached_hit_slots": last_meta.get("cached_hit_slots"),
        "report_execution": last_meta.get("execution"),
        "report_fallback_reason": last_meta.get("fallback_reason"),
        "matches_full_same_model_grid_delivery": matched,
        "checkpoint_budget_retention": retention_report,
        "bounded_checkpoint_used": bounded_result.checkpoint_used,
        "bounded_records_match_full": bounded_result.records
        == recompute_lab_engineering_full(
            run,
            start_slot=2,
            stop_slot=6,
            ideal_samples_by_slot=_local_samples(6),
        ).records,
        "tiny_checkpoint_budget_rejected": tiny_rejected,
    }


def _bench_xingqi_case(
    slots: int, *, repeats: int, warmup: int, case_id: str = "baseline"
) -> dict[str, Any]:
    spec, plan = _xingqi_plan(case_id)
    config = _xingqi_config()
    query = xingqi_nullifier_query(spec, "x")
    estimate = estimate_stream_memory(plan, config, (query,), slots=slots)
    samples, result = _timed(
        lambda: _run_timed_slots(plan, config, slots, query=query),
        repeats=repeats,
        warmup=warmup,
    )
    assert result is not None
    sampling_config = _xingqi_config(measurement_mode="sample")
    # Conditional sampling at the same scale is a separate control case;
    # one measured pass limits benchmark wall time without reusing moment data.
    sampling_samples, sampling_result = _timed(
        lambda: _run_timed_slots(plan, sampling_config, slots),
        repeats=1,
        warmup=0,
    )
    assert sampling_result is not None
    return {
        "case": f"xingqi_{case_id}_{slots}",
        "case_id": case_id,
        "slots": slots,
        "repeats": repeats,
        "warmup": warmup,
        "config": {
            "measurement_mode": "mean",
            "gate_impl": "local",
            "check_policy": "slot",
            "history": "bounded",
            "observe": [],
            "query": query.name,
        },
        "timing": _stats(samples),
        "state": result["state"],
        "delivered": result["delivered"],
        "moment_results_tail": result["moment_results_tail"],
        "stream_estimate": estimate,
        "sampling_conditional_control": {
            "note": (
                "同规模条件采样对照：measurement_mode=sample，仅用于对照开销，"
                "不代表无条件矩优化"
            ),
            "repeats": 1,
            "warmup": 0,
            "timing": _stats(sampling_samples),
            "state": sampling_result["state"],
            "delivered": sampling_result["delivered"],
        },
    }


def _bench_xingqi(slots_list: list[int], *, repeats: int, warmup: int) -> dict[str, Any]:
    entries = [
        _bench_xingqi_case(slots, repeats=repeats, warmup=warmup)
        for slots in slots_list
    ]
    fault_slots = min(slots_list)
    fault = _bench_xingqi_case(
        fault_slots, repeats=1, warmup=0, case_id="tap_a_to_b"
    )
    _spec, matrix_plan = _xingqi_plan("baseline")
    optimization_matrix = []
    for label, gate, check, history in (
        ("dense_strict_full", "dense", "strict", "full"),
        ("local_strict_full", "local", "strict", "full"),
        ("local_slot_full", "local", "slot", "full"),
        ("local_slot_bounded", "local", "slot", "bounded"),
    ):
        config = RunConfig(
            measurement_mode="mean",
            observe=(),
            gate_impl=gate,
            check_policy=check,
            history=history,
            seed=0,
        )
        samples, result = _timed(
            lambda c=config: _run_timed_slots(matrix_plan, c, 4),
            repeats=repeats,
            warmup=warmup,
        )
        assert result is not None
        optimization_matrix.append(
            {
                "label": label,
                "slots": 4,
                "config": {
                    "measurement_mode": "mean",
                    "observe": [],
                    "gate_impl": gate,
                    "check_policy": check,
                    "history": history,
                },
                "timing": _stats(samples),
                "state": result["state"],
                "delivered": result["delivered"],
            }
        )
    return {
        "case": "xingqi_lengths_and_toggles",
        "slots_requested": list(slots_list),
        "entries": entries,
        "port_fault_tap_a_to_b": {
            "case": fault["case"],
            "slots": fault["slots"],
            "timing": fault["timing"],
            "state": fault["state"],
            "delivered": fault["delivered"],
            "note": "tap_a_to_b 交换 A/B 段损耗（端口故障预设），运行保持有限并完成",
        },
        "optimization_matrix_4_slots": optimization_matrix,
    }


def _four_receiver_fixture() -> tuple[dict[str, Any], dict[str, Any]]:
    project = json.loads(
        (P5_FIXTURE_DIR / "xingqi_v1.json").read_text(encoding="utf-8")
    )
    doc = json.loads(
        (P5_FIXTURE_DIR / "receiver.json").read_text(encoding="utf-8")
    )
    engineering = copy.deepcopy(doc["engineering"])
    chain = engineering["receivers"]["hd"]
    engineering["receivers"] = {
        cid: copy.deepcopy(chain) for cid in ("HD_A", "HD_B", "HD_C", "HD_D")
    }
    engineering["delays"] = {}
    engineering["windows"] = [
        {"name": "w0", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    ]
    engineering["storage"] = {"retain_waveforms": True, "history": "windowed"}
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 257,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return project, {"engineering": engineering, "settings": settings}


def _four_receiver_session_run(
    run: Any,
    *,
    slots: int = 257,
    resume_slot: int | None = None,
) -> dict[str, Any]:
    """Run a real ExperimentSession, optionally persisting and recovering.

    For ``resume_slot`` the prefix is advanced and persisted to a real SQLite
    ``ExperimentStore``, the store is closed, reopened from disk, and the
    committed session is restored before continuing.  Recovery wall time
    excludes the full 257-slot run and only covers reopening the database and
    decoding the committed session.
    """
    import shutil
    import tempfile

    digest = hashlib.sha256()
    counts = {"records": 0, "windows": 0, "waveforms": 0, "controls": 0, "events": 0}
    slot_times: list[float] = []
    checkpoint_bundle_bytes = 0
    checkpoint_encode_s = 0.0
    checkpoint_decode_s = 0.0
    store_commit_s = 0.0
    recovery_wall_s = 0.0
    continue_wall_s = 0.0
    resumed_total_wall_s = 0.0
    restored_at: int | None = None
    tmp_dir: Path | None = None
    store: ExperimentStore | None = None
    try:
        session = open_experiment_session(run)
        if resume_slot is not None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="cvsim-p7-bench-p5-"))
            store = ExperimentStore(tmp_dir / "p5.db")
            store.create_experiment("p5-recover", run, engineering_run=run)
        resumed_total_started = time.perf_counter()
        for slot in range(slots):
            if resume_slot is not None and slot == resume_slot:
                resumed_total_s = time.perf_counter() - resumed_total_started
                resumed_total_wall_s = float(resumed_total_s)
                assert store is not None and tmp_dir is not None
                started = time.perf_counter()
                bundle = _encode_eng_session(session)
                checkpoint_encode_s = time.perf_counter() - started
                checkpoint_bundle_bytes = sum(
                    len(v) for v in bundle.arrays.values()
                ) + len(json.dumps(dict(bundle.meta), default=str).encode("utf-8"))
                started = time.perf_counter()
                decoded_session = _decode_eng_session(
                    bundle, session.prepared_effective, run
                )
                checkpoint_decode_s = time.perf_counter() - started
                assert int(decoded_session.completed_slots) == int(session.completed_slots)
                started = time.perf_counter()
                branch = store.get_branch("main", "p5-recover")
                store.commit(
                    {
                        "experiment_id": "p5-recover",
                        "branch_id": branch["branch_id"],
                        "commit_id": branch["commit_id"],
                        "version": branch["version"],
                    },
                    session,
                )
                store_commit_s = time.perf_counter() - started
                store.close()
                store = None
                # Real recovery: reopen the SQLite file and decode the commit.
                recovery_started = time.perf_counter()
                recovered_store = ExperimentStore(tmp_dir / "p5.db")
                try:
                    recovered_branch = recovered_store.get_branch("main", "p5-recover")
                    recovered_session = recovered_store.load_committed(
                        recovered_branch["branch_id"],
                        recovered_branch["commit_id"],
                    )
                finally:
                    recovered_store.close()
                recovery_wall_s = time.perf_counter() - recovery_started
                restored_at = int(recovered_session.completed_slots)
                session = recovered_session
                continue_started = time.perf_counter()
            started = time.perf_counter()
            transition = advance_session(session)
            slot_time = time.perf_counter() - started
            session = transition.session
            if resume_slot is not None and slot >= resume_slot:
                # include slot time in continue wall after first recovered slot
                pass
            if resume_slot is not None and restored_at is not None and slot >= resume_slot:
                continue_wall_s = time.perf_counter() - continue_started
            # The first slot after recovery includes continue time; record the
            # pure per-step time below.
            slot_times.append(slot_time)
            eng = transition.engineering or {}
            for name in ("records", "windows", "waveforms", "controls", "events"):
                counts[name] += len(eng.get(name) or [])
            for item in (*(eng.get("records") or ()), *(eng.get("windows") or ())):
                digest.update(
                    json.dumps(item, sort_keys=True, default=str).encode("utf-8")
                )
        if resume_slot is not None and restored_at is not None:
            continue_wall_s = time.perf_counter() - continue_started
        progress_pending = {
            cid: len(prog.pending)
            for cid, prog in sorted(session.engineering_state.progress.items())
        }
        primary_pending = len(session.engineering_state.state.pending_delivery)
        return {
            "slot_timing": _stats(slot_times),
            "records": counts["records"],
            "windows": counts["windows"],
            "waveforms": counts["waveforms"],
            "controls": counts["controls"],
            "events": counts["events"],
            "content_sha256": digest.hexdigest(),
            "restored_at": restored_at,
            "checkpoint_bundle_bytes": checkpoint_bundle_bytes,
            "checkpoint_encode_s": checkpoint_encode_s,
            "checkpoint_decode_s": checkpoint_decode_s,
            "store_commit_s": store_commit_s,
            "recovery_wall_s": recovery_wall_s,
            "continue_wall_s": continue_wall_s,
            "resumed_total_wall_s": resumed_total_wall_s + recovery_wall_s + continue_wall_s,
            "final_slot": int(session.run_state.slot),
            "primary_pending_delivery": primary_pending,
            "progress_pending": progress_pending,
            "lab_state_estimate_bytes": estimate_lab_state_bytes(session.engineering_state),
        }
    finally:
        if store is not None:
            store.close()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _four_receiver_run(run: Any, *, resume_slot: int | None = None) -> dict[str, Any]:
    """Legacy lab-only uninterrupted run retained for the isolated peak case."""

    state = initialize_lab_engineering_state(run)
    digest = hashlib.sha256()
    records_count = 0
    windows_count = 0
    waveforms_count = 0
    controls_count = 0
    events_count = 0
    slot_times: list[float] = []
    for slot in range(257):
        samples = {
            cid: 0.1 * ((slot + index) % 5 - 2) + 0.01 * index
            for index, cid in enumerate(sorted(run.channels))
        }
        began = time.perf_counter()
        step = advance_lab_engineering(
            run, state, slot, samples, slot_end_s=(slot + 1) * PERIOD
        )
        slot_times.append(time.perf_counter() - began)
        state = step.state
        records_count += len(step.records)
        windows_count += len(step.windows)
        waveforms_count += len(step.waveforms)
        controls_count += len(step.controls)
        events_count += len(step.events)
        for item in (*step.records, *step.windows):
            digest.update(
                json.dumps(item, sort_keys=True, default=str).encode("utf-8")
            )
    return {
        "slot_timing": _stats(slot_times),
        "records": records_count,
        "windows": windows_count,
        "waveforms": waveforms_count,
        "controls": controls_count,
        "events": events_count,
        "content_sha256": digest.hexdigest(),
        "final_slot": int(state.state.slot),
        "primary_pending_delivery": len(state.state.pending_delivery),
        "progress_pending": {
            cid: len(prog.pending) for cid, prog in sorted(state.progress.items())
        },
        "lab_state_estimate_bytes": estimate_lab_state_bytes(state),
    }


def _bench_p5_four_receivers(*, repeats: int, warmup: int) -> dict[str, Any]:
    project, extra = _four_receiver_fixture()
    run = prepare_engineering_run(
        project, extra["settings"], None, None, extra["engineering"]
    )
    uninterrupted = _four_receiver_session_run(run, slots=257)
    resumed_times: list[float] = []
    recovered = None
    for iteration in range(warmup + repeats):
        recovered = _four_receiver_session_run(run, slots=257, resume_slot=129)
        if iteration >= warmup:
            resumed_times.append(float(recovered["resumed_total_wall_s"]))
    assert recovered is not None
    return {
        "case": "p5_four_receivers_257",
        "channels": sorted(run.channels),
        "slots": 257,
        "repeats": repeats,
        "warmup": warmup,
        "path": "real ExperimentStore + ExperimentSession persist/reopen/load_committed recovery",
        "uninterrupted": uninterrupted,
        "resumed_at_129": recovered,
        "content_matches_after_recovery": (
            uninterrupted["content_sha256"] == recovered["content_sha256"]
        ),
        "records_match": uninterrupted["records"] == recovered["records"],
        "windows_match": uninterrupted["windows"] == recovered["windows"],
        "recovery_wall_s": float(recovered["recovery_wall_s"]),
        "checkpoint_encode_s": float(recovered["checkpoint_encode_s"]),
        "checkpoint_decode_s": float(recovered["checkpoint_decode_s"]),
        "store_commit_s": float(recovered["store_commit_s"]),
        "continue_wall_s": float(recovered["continue_wall_s"]),
        "resumed_total_wall_timing": _stats(resumed_times),
        "note": (
            "四接收链 257 槽真实持久会话恢复：槽 129 编码并提交 SQLite，关闭后重开库与"
            "load_committed 解码恢复再继续；恢复墙钟只计重开+解码，不含完整 257 槽运行，"
            "编码/解码/继续运行分列；与不中断运行逐记录/窗口摘要比对"
        ),
    }


def _isolated_case(name: str) -> None:
    start_peak = _peak_working_set_bytes()
    if name.startswith("xingqi_"):
        slots = int(name.rsplit("_", 1)[1])
        spec, plan = _xingqi_plan("baseline")
        query = xingqi_nullifier_query(spec, "x")
        result = _run_timed_slots(plan, _xingqi_config(), slots, query=query)
        summary = {
            "case": name,
            "slots": slots,
            "state": result["state"],
            "delivered": result["delivered"],
            "timing": result["slot_timing"],
        }
    elif name.startswith("sampling_"):
        slots = int(name.rsplit("_", 1)[1])
        _spec, plan = _xingqi_plan("baseline")
        result = _run_timed_slots(
            plan, _xingqi_config(measurement_mode="sample"), slots
        )
        summary = {
            "case": name,
            "slots": slots,
            "state": result["state"],
            "delivered": result["delivered"],
            "timing": result["slot_timing"],
        }
    elif name == "p5_four_receivers_257":
        project, extra = _four_receiver_fixture()
        run = prepare_engineering_run(
            project, extra["settings"], None, None, extra["engineering"]
        )
        summary = _four_receiver_run(run)
    else:
        raise ValueError(f"unknown isolated case {name!r}")
    end_peak = _peak_working_set_bytes()
    payload = {
        "isolated_case": name,
        "platform": sys.platform,
        "tool": "ctypes psapi GetProcessMemoryInfo",
        "peak_working_set_bytes": end_peak["peak_working_set_bytes"],
        "baseline_working_set_before_case_bytes": start_peak["working_set_bytes"],
        "current_working_set_bytes": end_peak["working_set_bytes"],
        "peak_pagefile_bytes": end_peak["peak_pagefile_bytes"],
        "result": summary,
    }
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False))


def _run_isolated(names: list[str]) -> dict[str, Any]:
    peaks: dict[str, Any] = {}
    for name in names:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "benchmarks.benchmark_tdm_p7",
                "--isolated-case",
                name,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=ROOT,
            check=False,
        )
        if proc.returncode != 0:
            peaks[name] = {
                "error": f"child exit {proc.returncode}",
                "stderr": proc.stderr[-2000:],
            }
        else:
            try:
                peaks[name] = json.loads(proc.stdout)
            except json.JSONDecodeError:
                peaks[name] = {
                    "error": "child did not emit JSON",
                    "stdout": proc.stdout[-2000:],
                    "stderr": proc.stderr[-2000:],
                }
    return peaks


def run_all(
    *,
    slots_list: list[int],
    repeats: int = 3,
    warmup: int = 1,
    include_isolated: bool = True,
) -> dict[str, Any]:
    began = time.perf_counter()
    thread_env = {
        name: os.environ.get(name)
        for name in (
            "OMP_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
        )
    }
    report: dict[str, Any] = {
        "format": "cvsim_p7_benchmark_v1",
        "note": "合成参数，仅用于软件验证；时间依赖主机负载，不作为硬门槛",
        "slots_requested": list(slots_list),
        "repeats": int(repeats),
        "warmup": int(warmup),
        "timing_clock": "time.perf_counter",
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "numpy": np.__version__,
            "host": platform.node() or "unknown-host",
            "cpu_count": os.cpu_count(),
            "thread_env": thread_env,
            "thread_env_note": (
                "基准启动时在导入 NumPy 前将 OMP/OPENBLAS/MKL/NUMEXPR/VECLIB 线程数"
                "默认固定为 1；各批次串行执行，避免与全量回归并行造成线程争用"
            ),
        },
        "cases": [
            _bench_incremental(repeats=repeats, warmup=warmup),
            _bench_incremental_stream(repeats=repeats, warmup=warmup),
            _bench_grouping(repeats=repeats, warmup=warmup),
            _bench_local(repeats=repeats, warmup=warmup),
            _bench_xingqi(slots_list, repeats=repeats, warmup=warmup),
            _bench_p5_four_receivers(repeats=repeats, warmup=warmup),
        ],
        "isolated_process_peaks": {},
    }
    if include_isolated:
        if sys.platform != "win32":
            report["isolated_process_peaks"] = {
                "skipped": "process peak working-set measurement uses Windows psapi only",
                "platform": sys.platform,
            }
        else:
            names = [f"xingqi_{slots}" for slots in slots_list]
            names.extend(f"sampling_{slots}" for slots in slots_list)
            names.append("p5_four_receivers_257")
            report["isolated_process_peaks"] = _run_isolated(names)
    report["wall_seconds"] = float(time.perf_counter() - began)
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slots", type=int, nargs="+", default=[257, 514, 1028])
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--skip-isolated", action="store_true")
    parser.add_argument("--isolated-case", type=str, default=None)
    args = parser.parse_args(argv)
    if args.isolated_case is not None:
        _isolated_case(args.isolated_case)
        return
    if args.repeats < 1 or args.warmup < 0:
        parser.error("--repeats must be >= 1 and --warmup must be >= 0")
    report = run_all(
        slots_list=list(args.slots),
        repeats=args.repeats,
        warmup=args.warmup,
        include_isolated=not args.skip_isolated,
    )
    for case in report["cases"]:
        print(json.dumps({"case": case.get("case")}, ensure_ascii=True))
    if args.out is not None:
        if args.out.resolve() in {
            (ROOT / "docs/architecture/cvsim-p2-benchmark-report.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p6-benchmark.json").resolve(),
        }:
            parser.error("--out must not overwrite P2/P6 baseline files")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        print("wrote", args.out)
    print("wall_seconds:", round(report["wall_seconds"], 2))


if __name__ == "__main__":
    main()
