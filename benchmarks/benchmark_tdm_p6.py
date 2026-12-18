"""P6 micro-benchmarks: incremental reuse, strict grouping, local refinement.

Usage:
    uv run --no-sync python -m benchmarks.benchmark_tdm_p6
    uv run --no-sync python -m benchmarks.benchmark_tdm_p6 \
        --out docs/architecture/cvsim-p6-benchmark.json

All inputs are synthetic software-verification fixtures.  Timings depend on
host load and are recorded for comparison, not enforced as CI thresholds.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import time
from pathlib import Path
from typing import Any

import numpy as np

from cvsim.gaussian.gates import beamsplitter as gaussian_beamsplitter
from cvsim.gaussian.gates import squeeze as gaussian_squeeze
from cvsim.gaussian.state import GaussianState
from cvsim.lab.engineering_local import (
    recompute_lab_engineering_full,
    recompute_lab_engineering_range,
)
from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    initialize_lab_engineering_state,
    prepare_engineering_run,
)
from cvsim.tdm import runtime
from cvsim.tdm.approximation import ApproximationPolicy, decouple_state
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.grouping import run_grouped
from cvsim.tdm.incremental import (
    Change,
    IncrementalRunner,
    compare_runs,
    replace_parameter,
)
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

ROOT = Path(__file__).resolve().parent.parent
P5_FIXTURE = ROOT / "tests" / "fixtures" / "p5" / "receiver.json"
PERIOD = 40e-9


def _require_repeats(repeats: int) -> int:
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError("repeats must be an integer >= 1")
    return repeats


def _stats(samples: list[float]) -> dict[str, float]:
    if not samples:
        raise ValueError("_stats requires at least one sample")
    ordered = sorted(samples)
    p95 = ordered[min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)]
    return {
        "median_s": float(statistics.median(ordered)),
        "p95_s": float(p95),
        "min_s": float(ordered[0]),
        "max_s": float(ordered[-1]),
    }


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
        name="two_path_loop_bench",
    )


def _sample_config() -> RunConfig:
    return RunConfig(
        measurement_mode="sample",
        seed=5,
        repeat=0,
        observe=("slot_end",),
        gate_impl="local",
        check_policy="slot",
        history="full",
        processes=None,
    )


def bench_incremental(*, slots: int = 48, repeats: int = 5) -> dict[str, Any]:
    _require_repeats(repeats)
    network = _two_path_loop(2)
    plan = compile_network(network)
    config = _sample_config()
    checkpoint_slots = [0, slots // 4, slots // 2]
    split_slot = slots // 2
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
    plan_cache_hit_times: list[float] = []
    full_times: list[float] = []
    verified = False
    cold_cache_hits: list[str] = []
    cold_cache_misses: list[str] = []
    warm_cache_hits: list[str] = []
    warm_cache_misses: list[str] = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        runner = IncrementalRunner(
            plan,
            config,
            slots=slots,
            checkpoint_slots=checkpoint_slots,
        )
        setup_times.append(time.perf_counter() - t0)
        t0 = time.perf_counter()
        result = runner.apply(change, verify=False)
        cold_times.append(time.perf_counter() - t0)
        cold_cache_hits = list(result.cache_hits)
        cold_cache_misses = list(result.cache_misses)
        # Second apply on the same runner only hits the compiled-plan cache;
        # the changed suffix is still recomputed from the checkpoint.
        t0 = time.perf_counter()
        warm_result = runner.apply(change, verify=False)
        plan_cache_hit_times.append(time.perf_counter() - t0)
        warm_cache_hits = list(warm_result.cache_hits)
        warm_cache_misses = list(warm_result.cache_misses)
        t0 = time.perf_counter()
        full = runner.full_reference(change)
        full_times.append(time.perf_counter() - t0)
        diff = compare_runs(result, full, atol=1e-10)
        verified = bool(diff["matches"]) and result.mode == "incremental"
    end_to_end_first = [
        setup + cold for setup, cold in zip(setup_times, cold_times, strict=True)
    ]
    end_to_end_two = [
        setup + cold + warm
        for setup, cold, warm in zip(
            setup_times, cold_times, plan_cache_hit_times, strict=True
        )
    ]
    full_median = statistics.median(full_times)
    return {
        "case": "incremental_vs_full",
        "slots": slots,
        "change_slot": split_slot,
        "repeats": repeats,
        "runner_setup": _stats(setup_times),
        "apply_cold_plan_cache_miss": _stats(cold_times),
        "apply_plan_cache_hit": _stats(plan_cache_hit_times),
        "end_to_end_first_change": _stats(end_to_end_first),
        "end_to_end_two_changes": _stats(end_to_end_two),
        "full_reference": _stats(full_times),
        "speedup_apply_cold_vs_full": float(
            full_median / statistics.median(cold_times)
        ),
        "speedup_plan_cache_hit_vs_full": float(
            full_median / statistics.median(plan_cache_hit_times)
        ),
        "speedup_end_to_end_first_vs_full": float(
            full_median / statistics.median(end_to_end_first)
        ),
        "speedup_end_to_end_two_changes_vs_full": float(
            full_median / statistics.median(end_to_end_two)
        ),
        "recomputed_from_slot": result.recomputed_from_slot,
        "reused_slots": result.reused_slots,
        "verified_matches_full": verified,
        "cold_apply_cache_hits": cold_cache_hits,
        "cold_apply_cache_misses": cold_cache_misses,
        "plan_cache_hit_apply_cache_hits": warm_cache_hits,
        "plan_cache_hit_apply_cache_misses": warm_cache_misses,
        "field_notes": {
            "runner_setup": "构建 IncrementalRunner：编译基线计划并跑完基线时间线与检查点",
            "apply_cold_plan_cache_miss": "首次 apply：新网络计划未缓存（含编译），重算受影响后缀",
            "apply_plan_cache_hit": (
                "同一 runner 再次 apply 同一变更：仅编译计划缓存命中，仍需重算受影响后缀，"
                "不是结果缓存命中"
            ),
            "end_to_end_first_change": (
                "runner_setup + apply_cold_plan_cache_miss；首次增量端到端总耗时，"
                "可能慢于单次全量"
            ),
            "end_to_end_two_changes": (
                "runner_setup + 首次 apply + 计划缓存命中 apply 的累计耗时"
            ),
            "full_reference": (
                "在已预热新网络计划缓存的 runner 内按同分段语义跑全量；不含 runner_setup"
            ),
        },
    }


def _independent_keep_network(channels: int) -> Network:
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
        name="independent_keep_bench",
    )


def _replay_config_no_measure() -> RunConfig:
    return RunConfig(
        measurement_mode="replay",
        readouts={},
        observe=("slot_end",),
        history="full",
        gate_impl="local",
        check_policy="slot",
        seed=0,
        repeat=0,
    )


def _run_dense(plan: Any, config: RunConfig, slots: int) -> tuple[Any, dict[Any, Any]]:
    state = runtime.initialize(plan, config)
    slices: dict[Any, Any] = {}
    for _ in range(slots):
        step = runtime.step_slot(plan, state)
        state = step.state
        for item in step.slices:
            slices[(item.slot, item.stage)] = item
    return state, slices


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


def bench_grouping(*, channels: int = 4, slots: int = 6, repeats: int = 5) -> dict[str, Any]:
    _require_repeats(repeats)
    network = _independent_keep_network(channels)
    plan = compile_network(network)
    config = _replay_config_no_measure()
    dense_times: list[float] = []
    grouped_times: list[float] = []
    grouped_result: Any = None
    dense_state: Any = None
    dense_slices: dict[Any, Any] = {}
    for _ in range(repeats):
        t0 = time.perf_counter()
        dense_state, dense_slices = _run_dense(plan, config, slots)
        dense_times.append(time.perf_counter() - t0)
        t0 = time.perf_counter()
        grouped_result = run_grouped(plan, config, slots=slots)
        grouped_times.append(time.perf_counter() - t0)
    key = (slots - 1, "slot_end")
    dense_order, dense_v, dense_r = _aligned_slice(dense_slices[key])
    grouped_order, grouped_v, grouped_r = _aligned_slice(grouped_result.slices[key])
    same_modes = dense_order == grouped_order
    max_diff: float | None = (
        float(np.max(np.abs(dense_v - grouped_v)))
        if same_modes and dense_v.size
        else None
    )
    r_max_diff: float | None = (
        float(np.max(np.abs(dense_r - grouped_r)))
        if same_modes and dense_r.size
        else None
    )
    cost = grouped_result.cost
    return {
        "case": "strict_grouping_vs_dense",
        "channels": channels,
        "slots": slots,
        "repeats": repeats,
        "final_modes": dense_state.tdm.nmode,
        "dense": _stats(dense_times),
        "grouped": _stats(grouped_times),
        "speedup_grouped_vs_dense": float(
            statistics.median(dense_times) / statistics.median(grouped_times)
        ),
        "same_final_modes": same_modes,
        "final_V_max_abs_diff": max_diff,
        "final_rbar_max_abs_diff": r_max_diff,
        "group_count": cost["group_count"],
        "grouped_covariance_bytes": cost["grouped_covariance_bytes"],
        "single_covariance_bytes": cost["single_covariance_bytes"],
        "peak_grouped_covariance_bytes": cost["peak_grouped_covariance_bytes"],
        "peak_single_covariance_bytes": cost["peak_single_covariance_bytes"],
        "peak_covariance_byte_ratio": (
            float(cost["peak_single_covariance_bytes"])
            / float(cost["peak_grouped_covariance_bytes"])
            if cost["peak_grouped_covariance_bytes"]
            else None
        ),
        "merge_count": cost["merge_count"],
        "split_count": cost["split_count"],
        "note": "仅无合并无拆分的独立通道，展示分组协方差与时间收益",
    }


def _merge_split_network(channels: int) -> Network:
    if channels < 2 or channels % 2 != 0:
        raise ValueError("channels must be an even integer >= 2")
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
        name="merge_split_bench",
    )


def bench_grouping_merge_split(
    *, channels: int = 4, slots: int = 3, repeats: int = 5
) -> dict[str, Any]:
    """Grouped benchmark covering actual merges plus exact zero-block splits."""

    _require_repeats(repeats)
    network = _merge_split_network(channels)
    plan = compile_network(network)
    config = _replay_config_no_measure()
    dense_times: list[float] = []
    grouped_times: list[float] = []
    grouped_result: Any = None
    dense_state: Any = None
    dense_slices: dict[Any, Any] = {}
    for _ in range(repeats):
        t0 = time.perf_counter()
        dense_state, dense_slices = _run_dense(plan, config, slots)
        dense_times.append(time.perf_counter() - t0)
        t0 = time.perf_counter()
        grouped_result = run_grouped(plan, config, slots=slots, auto_split=True)
        grouped_times.append(time.perf_counter() - t0)
    key = (slots - 1, "slot_end")
    dense_order, dense_v, dense_r = _aligned_slice(dense_slices[key])
    grouped_order, grouped_v, grouped_r = _aligned_slice(grouped_result.slices[key])
    same_modes = dense_order == grouped_order
    max_diff: float | None = (
        float(np.max(np.abs(dense_v - grouped_v)))
        if same_modes and dense_v.size
        else None
    )
    r_max_diff: float | None = (
        float(np.max(np.abs(dense_r - grouped_r)))
        if same_modes and dense_r.size
        else None
    )
    cost = grouped_result.cost
    return {
        "case": "strict_grouping_merge_split_vs_dense",
        "channels": channels,
        "slots": slots,
        "repeats": repeats,
        "final_modes": dense_state.tdm.nmode,
        "dense": _stats(dense_times),
        "grouped": _stats(grouped_times),
        "speedup_grouped_vs_dense": float(
            statistics.median(dense_times) / statistics.median(grouped_times)
        ),
        "same_final_modes": same_modes,
        "final_V_max_abs_diff": max_diff,
        "final_rbar_max_abs_diff": r_max_diff,
        "group_count": cost["group_count"],
        "grouped_covariance_bytes": cost["grouped_covariance_bytes"],
        "single_covariance_bytes": cost["single_covariance_bytes"],
        "peak_grouped_covariance_bytes": cost["peak_grouped_covariance_bytes"],
        "peak_single_covariance_bytes": cost["peak_single_covariance_bytes"],
        "peak_covariance_byte_ratio": (
            float(cost["peak_single_covariance_bytes"])
            / float(cost["peak_grouped_covariance_bytes"])
            if cost["peak_grouped_covariance_bytes"]
            else None
        ),
        "merge_count": cost["merge_count"],
        "split_count": cost["split_count"],
        "same_group_merge_count": cost["same_group_merge_count"],
        "merge_copy_bytes": cost["merge_copy_bytes"],
        "split_copy_bytes": cost["split_copy_bytes"],
        "merge_copy_time_s": cost["merge_copy_time_s"],
        "split_copy_time_s": cost["split_copy_time_s"],
        "split_scan_count": cost["split_scan_count"],
        "split_scan_entries": cost["split_scan_entries"],
        "merge_events_retained": len(cost["merge_events"]),
        "merge_events_truncated": cost["merge_events_truncated"],
        "split_attempts_retained": len(cost["split_attempts"]),
        "split_attempts_truncated": cost["split_attempts_truncated"],
        "note": (
            "theta=0 分束器实际合并两组后由自动零块拆分恢复独立组；"
            "小规模下合并/拆分复制开销可能使总耗时高于稠密路径"
        ),
    }


def _prepare_local_fixture() -> Any:
    doc = json.loads(P5_FIXTURE.read_text(encoding="utf-8"))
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


def _samples_map(slots: int) -> dict[int, dict[str, float]]:
    return {
        slot: {"hd": 0.3 + 0.1 * slot + 0.05 * ((-1) ** slot)}
        for slot in range(slots)
    }


def _run_lab_base(run: Any, slots: int, samples_map: dict[int, dict[str, float]]) -> dict[str, Any]:
    state = initialize_lab_engineering_state(run)
    checkpoints: dict[int, Any] = {}
    records: list[dict[str, Any]] = []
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
    checkpoints[slots] = state.copy()
    return {"checkpoints": checkpoints, "records": records}


def bench_local_refinement(
    *, slots: int = 6, start_slot: int = 2, repeats: int = 5
) -> dict[str, Any]:
    _require_repeats(repeats)
    run = _prepare_local_fixture()
    samples = _samples_map(slots)
    base = _run_lab_base(run, slots, samples)
    checkpoints = base["checkpoints"]
    local_times: list[float] = []
    full_times: list[float] = []
    matched = False
    local_result: Any = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        local_result = recompute_lab_engineering_range(
            run,
            checkpoints,
            start_slot=start_slot,
            stop_slot=slots,
            ideal_samples_by_slot=samples,
            mode="offline",
        )
        local_times.append(time.perf_counter() - t0)
        t0 = time.perf_counter()
        full_result = recompute_lab_engineering_full(
            run,
            start_slot=start_slot,
            stop_slot=slots,
            ideal_samples_by_slot=samples,
        )
        full_times.append(time.perf_counter() - t0)
        matched = bool(
            local_result.records == full_result.records
            and local_result.waveforms == full_result.waveforms
            and local_result.windows == full_result.windows
        )
    return {
        "case": "local_refinement_vs_full",
        "slots": slots,
        "start_slot": start_slot,
        "repeats": repeats,
        "local": _stats(local_times),
        "full": _stats(full_times),
        "speedup_local_vs_full": float(
            statistics.median(full_times) / statistics.median(local_times)
        ),
        "reused_prefix_slots": local_result.reused_prefix_slots,
        "recomputed_from_slot": local_result.recomputed_from_slot,
        "matches_full_same_model": matched,
    }


def bench_approximation(*, nmode: int = 12, repeats: int = 20) -> dict[str, Any]:
    _require_repeats(repeats)
    state = GaussianState.vacuum(nmode)
    for i in range(0, nmode, 2):
        state = gaussian_squeeze(state, 0.08, mode=i)
        state = gaussian_beamsplitter(state, i, (i + 2) % nmode, 0.01, 0.0)
    groups = [(i, i + 1) for i in range(0, nmode, 2)]
    weights = [0.05 * ((i % 3) - 1) for i in range(2 * nmode)]
    policy = ApproximationPolicy(tolerance=1e3)
    times: list[float] = []
    outcome: Any = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        outcome = decouple_state(state, groups, weights, policy=policy)
        times.append(time.perf_counter() - t0)
    return {
        "case": "controlled_approximation_diagnostic",
        "nmode": nmode,
        "group_count": len(groups),
        "repeats": repeats,
        "decouple_call": _stats(times),
        "status": outcome.report.status,
        "proven_bound": outcome.report.proven_bound,
        "actual_error": outcome.report.actual_error,
        "note": "近似调用本身是诊断与切面构造，不代表比严格路径更快的端到端收益",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=str, default="")
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be >= 1")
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
        "format": "cvsim_p6_benchmark_v2",
        "note": "合成参数，仅用于软件验证；时间依赖主机负载，不作为硬门槛",
        "repeats": args.repeats,
        "warmup": "无预热：每个用例的全部 repeats 次调用都计入统计",
        "timing_clock": "time.perf_counter",
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "numpy": np.__version__,
            "host": platform.node() or "unknown-host",
            "cpu_count": os.cpu_count(),
            "thread_env": thread_env,
            "thread_env_note": (
                "未设置的环境变量记为 null，表示使用库默认线程数；"
                "结果受 BLAS/OpenMP 线程数影响"
            ),
        },
        "cases": [
            bench_incremental(repeats=args.repeats),
            bench_grouping(repeats=args.repeats),
            bench_grouping_merge_split(repeats=args.repeats),
            bench_local_refinement(repeats=args.repeats),
            bench_approximation(repeats=args.repeats),
        ],
    }
    for case in report["cases"]:
        print(json.dumps(case, ensure_ascii=True, allow_nan=False))
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
