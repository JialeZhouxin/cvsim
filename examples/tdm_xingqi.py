"""星启版四源理论基线与独立采样示例（P2 T5/T6）。

用法（PowerShell）::

    uv run --no-sync python -m examples.tdm_xingqi --mode theory --case baseline --slots 257
    uv run --no-sync python -m examples.tdm_xingqi --mode sample --case baseline \
        --slots 257 --repeats 4096 --seed 0

``theory`` 用无条件跨槽矩运行 x/p 两个独立测量设置，报告中列出四条零化子的
方差与 dB、A/B 端口方差、有效起止槽、未完成原因和资源。``sample`` 用批量共享
协方差但逐轮独立均值的采样路径，分别采集压缩 x、压缩 p、真空 x、真空 p 四组；
每组只实际采样同一窗口的八个零差事件，其他零差按迹丢弃（线性、无反馈时窗口
边缘分布不变），随后按事件键组成四条六项零化子，使用 ddof=1 的样本方差与
Bonferroni/F 比值的联合区间判定理论值覆盖情况。预声明见
``docs/architecture/cvsim-p2-sampling-predeclaration.md``。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
from scipy import stats as _scipy_stats

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig, config_fingerprint
from cvsim.tdm.moments import (
    finalize_moments,
    initialize_moments,
)
from cvsim.tdm.runtime import step_slot
from cvsim.tdm.sampling import (
    linear_combination_variance,
    sample_batches,
    variance_ratio_interval,
)
from cvsim.tdm.xingqi import (
    XINGQI_CASES,
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_db,
    xingqi_nullifier_event_terms,
    xingqi_nullifier_query,
    xingqi_output_keys,
    xingqi_output_query,
)

NULLIFIER_ORDER: tuple[str, ...] = (
    "delta_p_1",
    "delta_x_1",
    "delta_p_2",
    "delta_x_2",
)

_SAMPLE_GROUP_KINDS: tuple[tuple[str, str], ...] = (
    ("squeezed", "x"),
    ("squeezed", "p"),
    ("vacuum", "x"),
    ("vacuum", "p"),
)


def _theory_config(*, check_policy: str = "slot") -> RunConfig:
    return RunConfig(
        measurement_mode="mean",
        observe=(),
        gate_impl="local",
        check_policy=check_policy,
        history="bounded",
    )


def _sample_config(*, seed: int) -> RunConfig:
    return RunConfig(
        measurement_mode="sample",
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="bounded",
        seed=int(seed),
    )


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, np.ndarray):
        return _plain(value.tolist())
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, complex):
        return [float(value.real), float(value.imag)]
    return value


def _result_or_reason(delivered, query_name: str):
    for result in delivered:
        if result.query == query_name:
            return result
    return None


def _compact_entries(result: Any, quadrature: str) -> dict[str, dict[str, Any]]:
    """Build the two nullifier report entries for one quadrature's result."""

    entries: dict[str, dict[str, Any]] = {}
    for name in (
        f"delta_{quadrature}_1",
        f"delta_{quadrature}_2",
    ):
        entry: dict[str, Any] = {
            "valid": bool(result is not None and result.valid),
            "reason": None if result is not None and result.valid else (
                result.reason if result is not None else "window_not_started"
            ),
            "variance": None,
            "db": None,
            "valid_count": 0,
        }
        if result is not None and result.valid:
            index = list(result.target_names).index(name)
            variance = float(result.covariance[index, index])
            entry["variance"] = variance
            entry["db"] = xingqi_nullifier_db(variance)
            entry["valid_count"] = 1
        entries[name] = entry
    return entries


def _theory_window_summary(
    compact: dict[str, dict[str, Any]],
) -> tuple[bool, str | None]:
    """Return the all-valid window flag and its unfinished reason."""

    expected = set(NULLIFIER_ORDER)
    missing = expected.difference(compact)
    extra = set(compact).difference(expected)
    reasons = {
        str(entry["reason"])
        for entry in compact.values()
        if not entry["valid"] and entry["reason"] is not None
    }
    if missing:
        reasons.add("missing_nullifier_entry")
    if extra:
        reasons.add("unexpected_nullifier_entry")
    valid_window = set(compact) == expected and all(
        bool(entry["valid"]) for entry in compact.values()
    )
    if valid_window:
        unfinished_reason = None
    elif reasons:
        ordered = sorted(reasons)
        unfinished_reason = ordered[0] if len(ordered) == 1 else ",".join(ordered)
    else:
        unfinished_reason = "no_completed_nullifier_window"
    return bool(valid_window), unfinished_reason


def run_theory_case(case_id: str, slots: int = 257) -> dict[str, Any]:
    """Run the unconditional theory for both axes of one fixed case."""

    spec = XingqiSpec.for_case(case_id)
    start_slot = spec.readout_offset
    expected_end = start_slot + spec.readout_offset + 1
    compact: dict[str, dict[str, Any]] = {}
    output_x = None
    resources: dict[str, Any] = {}
    results_meta: dict[str, Any] = {}
    for quadrature in ("x", "p"):
        network = build_xingqi_network(spec, quadrature=quadrature)
        plan = compile_network(network)
        config = _theory_config()
        queries = (
            xingqi_output_query(spec, quadrature),
            xingqi_nullifier_query(spec, quadrature),
        )
        state = initialize_moments(plan, config, queries)
        delivered: list[Any] = []
        steps = 0
        while steps < slots:
            step = step_slot(plan, state)
            state = step.state
            delivered.extend(step.moment_results)
            steps += 1
        # Pending windows are not failures while paused; here acquisition ends.
        finalized = finalize_moments(plan, state) if state.moment_state.pending else None
        if finalized is not None:
            delivered.extend(finalized.moment_results)
            state = finalized.state
        output_result = _result_or_reason(delivered, f"xingqi_{quadrature}_outputs")
        compact_result = _result_or_reason(
            delivered, f"xingqi_{quadrature}_nullifiers"
        )
        if quadrature == "x" and output_result is not None and output_result.valid:
            output_x = output_result
        compact.update(_compact_entries(compact_result, quadrature))
        results_meta[quadrature] = {
            "network": network.name,
            "plan_version": plan.version,
            "config_version": config_fingerprint(plan, config),
            "output_valid": bool(output_result is not None and output_result.valid),
            "nullifier_valid": bool(compact_result is not None and compact_result.valid),
            "nullifier_start_slot": (
                compact_result.start_slot if compact_result is not None else None
            ),
            "nullifier_end_slot": (
                compact_result.end_slot if compact_result is not None else None
            ),
            "nullifier_reason": (
                None if compact_result is not None and compact_result.valid else (
                    compact_result.reason if compact_result is not None else "window_not_started"
                )
            ),
        }
        resources[quadrature] = {
            "nmode_end": int(state.tdm.nmode),
            "active_mode_peak": int(state.active_peak),
            "container_peaks": dict(state.container_peaks),
            "logs_end": len(state.logs),
            "named_outputs_end": len(state.named_outputs),
            "moment_pending": len(state.moment_state.pending),
            "moment_results_retained": len(state.moment_state.results),
            "tdm_records": len(state.tdm.records),
            "slices_end": len(state.slices),
            "readouts_end": len(state.readouts),
            "consumed_end": len(state.consumed),
        }
    valid_window, unfinished_reason = _theory_window_summary(compact)
    a_var = b_var = None
    if output_x is not None:
        a_var = float(output_x.covariance[0, 0])
        b_var = float(output_x.covariance[1, 1])
    report: dict[str, Any] = {
        "mode": "theory",
        "case": case_id,
        "solver": "unconditional cross-slot moments (bounded, local gates, slot check)",
        "spec": dataclasses.asdict(spec),
        "slots_requested": int(slots),
        "window_start_slot": int(start_slot),
        "window_end_slot_exclusive": int(expected_end),
        "valid_window": bool(valid_window),
        "unfinished_reason": unfinished_reason,
        "nullifier_order": list(NULLIFIER_ORDER),
        "nullifier_variance": {
            name: compact.get(name, {}).get("variance") for name in NULLIFIER_ORDER
        },
        "nullifier_db": {
            name: compact.get(name, {}).get("db") for name in NULLIFIER_ORDER
        },
        "port_var_x_A": a_var,
        "port_var_x_B": b_var,
        "details": compact,
        "resources": resources,
        "results": results_meta,
    }
    return _plain(report)


def _group_spec(signal_spec: XingqiSpec, source: str) -> XingqiSpec:
    if source == "squeezed":
        return signal_spec
    return replace(
        signal_spec,
        squeeze_r=(0.0, 0.0, 0.0, 0.0),
        name=f"{signal_spec.name}_vacuum",
    )


def _expected_half_width_db(n: int, alpha: float, comparisons: int) -> float:
    tail = alpha / (2.0 * comparisons)
    df = n - 1
    f_high = float(_scipy_stats.f.ppf(1.0 - tail, df, df))
    return 10.0 * math.log10(f_high)


# The actual sampling orchestrator is defined after the helper above; keeping it
# separate makes the public report function easy to test.
def sampling_report(
    case_id: str = "baseline",
    *,
    slots: int = 257,
    repeats: int = 1024,
    seed: int = 0,
    alpha: float = 0.05,
    comparisons: int = 4,
    batch_size: int = 4096,
) -> dict[str, Any]:
    """Run the four independent acquisition groups and return a JSON report."""

    if repeats < 2:
        raise ValueError("repeats must be at least 2 for a ddof=1 sample variance")
    signal_spec = XingqiSpec.for_case(case_id)
    start_slot = signal_spec.readout_offset
    required_slots = start_slot + signal_spec.readout_offset + 1
    if slots < required_slots:
        raise ValueError(
            f"slots={slots} cannot complete window start {start_slot} with readout offset "
            f"{signal_spec.readout_offset}; need at least {required_slots} slots"
        )
    repeat_ids = tuple(range(int(repeats)))
    observed_keys = xingqi_output_keys(signal_spec, start_slot=start_slot)
    group_seeds = {
        "squeezed_x": int(seed) + 0,
        "squeezed_p": int(seed) + 1,
        "vacuum_x": int(seed) + 2,
        "vacuum_p": int(seed) + 3,
    }
    groups: dict[str, Any] = {}
    timings: dict[str, float] = {}
    for source, quadrature in _SAMPLE_GROUP_KINDS:
        name = f"{source}_{quadrature}"
        spec = _group_spec(signal_spec, source)
        plan = compile_network(build_xingqi_network(spec, quadrature=quadrature))
        config = _sample_config(seed=group_seeds[name])
        began = time.perf_counter()
        batch = sample_batches(
            plan,
            config,
            slots=int(slots),
            repeat_ids=repeat_ids,
            batch_size=int(batch_size),
            observed_keys=observed_keys,
        )
        elapsed = time.perf_counter() - began
        timings[name] = elapsed
        groups[name] = {
            "spec": spec,
            "quadrature": quadrature,
            "plan": plan,
            "config": config,
            "batch": batch,
            "elapsed_seconds": elapsed,
        }

    statistics: dict[str, dict[str, Any]] = {}
    for quadrature in ("x", "p"):
        signal = groups[f"squeezed_{quadrature}"]["batch"]
        vacuum = groups[f"vacuum_{quadrature}"]["batch"]
        terms = xingqi_nullifier_event_terms(
            signal_spec, quadrature, start_slot=start_slot
        )
        for name, readout_terms in terms.items():
            signal_est = linear_combination_variance(signal.readouts, readout_terms)
            vacuum_est = linear_combination_variance(vacuum.readouts, readout_terms)
            interval = variance_ratio_interval(
                signal_est,
                vacuum_est,
                alpha=float(alpha),
                comparisons=int(comparisons),
            )
            sampled_db = (
                -10.0 * math.log10(interval.ratio) if interval.valid else float("nan")
            )
            statistics[name] = {
                "quadrature": quadrature,
                "signal": dataclasses.asdict(signal_est),
                "vacuum": dataclasses.asdict(vacuum_est),
                "valid": interval.valid,
                "reason": interval.reason,
                "ratio": interval.ratio,
                "ratio_low": interval.ratio_low,
                "ratio_high": interval.ratio_high,
                "sampled_db": sampled_db,
                "db_low": interval.db_low,
                "db_high": interval.db_high,
                "alpha": interval.alpha,
                "comparisons": interval.comparisons,
                "df_signal": interval.df_signal,
                "df_vacuum": interval.df_vacuum,
            }

    theory = run_theory_case(case_id, slots=slots)
    coverage = {}
    for name in NULLIFIER_ORDER:
        entry = statistics[name]
        theoretical = theory["nullifier_db"].get(name)
        inside = (
            entry["valid"]
            and theoretical is not None
            and math.isfinite(float(theoretical))
            and entry["db_low"] <= float(theoretical) <= entry["db_high"]
        )
        coverage[name] = {
            "theory_db": theoretical,
            "sampled_db": entry["sampled_db"],
            "db_low": entry["db_low"],
            "db_high": entry["db_high"],
            "covered": bool(inside),
        }
    all_valid = all(statistics[name]["valid"] for name in NULLIFIER_ORDER)
    all_covered = all(coverage[name]["covered"] for name in NULLIFIER_ORDER)
    if not all_valid:
        decision = "invalid_statistics"
    elif all_covered:
        decision = "consistent_with_theory"
    else:
        decision = "outside_joint_interval_review_required"
    half_width = _expected_half_width_db(int(repeats), float(alpha), int(comparisons))
    report: dict[str, Any] = {
        "mode": "sample",
        "case": case_id,
        "slots": int(slots),
        "repeats": int(repeats),
        "base_seed": int(seed),
        "alpha": float(alpha),
        "comparisons": int(comparisons),
        "expected_half_width_db_at_ratio_one": half_width,
        "predeclared_rule": (
            "All four 95% Bonferroni simultaneous F intervals (alpha/8 per tail) are "
            "valid and contain the unconditional theoretical dB values. No reseeding or "
            "choosing favorable subsets; any miss is reported and reviewed."
        ),
        "path": "batch-shared-covariance; only the eight window homodyne events sampled per repeat",
        "sampling_window": {
            "start_slot": int(start_slot),
            "end_slot_exclusive": int(required_slots),
            "observed_keys": [str(key) for key in observed_keys],
        },
        "theory": theory,
        "nullifier_order": list(NULLIFIER_ORDER),
        "statistics": statistics,
        "coverage": coverage,
        "all_valid": bool(all_valid),
        "all_covered": bool(all_covered),
        "decision": decision,
        "groups": {},
        "timings_seconds": timings,
        "total_sampling_seconds": float(sum(timings.values())),
    }
    for name, group in groups.items():
        batch = group["batch"]
        report["groups"][name] = {
            "seed": group_seeds[name],
            "repeats": int(repeats),
            "quadrature": group["quadrature"],
            "plan_version": group["plan"].version,
            "config_version": config_fingerprint(group["plan"], group["config"]),
            "elapsed_seconds": float(group["elapsed_seconds"]),
            "path": batch.path,
            "batches": list(batch.batches),
            "sampled_keys": [str(key) for key in batch.sampled_keys],
            "readout_keys": [f"{key.instance}@{key.slot}" for key in observed_keys],
        }
    return _plain(report)


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("theory", "sample"), default="theory")
    parser.add_argument("--case", choices=XINGQI_CASES, default="baseline")
    parser.add_argument("--slots", type=int, default=257)
    parser.add_argument("--repeats", type=int, default=1024)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--alpha", type=float, default=0.05)
    parser.add_argument("--comparisons", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=4096)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.mode == "theory":
        report = run_theory_case(args.case, slots=args.slots)
    else:
        report = sampling_report(
            args.case,
            slots=args.slots,
            repeats=args.repeats,
            seed=args.seed,
            alpha=args.alpha,
            comparisons=args.comparisons,
            batch_size=args.batch_size,
        )
    _print_json(report)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
