"""B1/B2/B4 基准测试：统计口径、配对字段、窗口投影、归档隔离与展开预算。"""

from __future__ import annotations

import math

import numpy as np
import pytest

from benchmarks import benchmark_tdm_p3 as bench
from benchmarks.benchmark_tdm_p3 import (
    Case,
    assess_expansion,
    build_cases,
    case_factors,
    expanded_probe,
    make_unrun_result,
    projection_probe,
    run_case,
    run_stream,
    summarize,
)
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import RunError
from cvsim.tdm.expanded import run_expanded
from cvsim.tdm.moments import MomentQuery
from cvsim.tdm.xingqi import (
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_query,
    xingqi_output_query,
)
from tests.tdm_helpers import two_path_loop


def _small_xingqi_plan():
    spec = XingqiSpec(long_delay=2, readout_offset=2, name="xingqi_small_test")
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    return spec, plan


def _nullifier_weights_x(readout_offset: int) -> np.ndarray:
    """独立构造 x 象限 2x8 投影权重，输出顺序 A0,B0,C0,D0,A1,B1,C_N,D_N。"""

    order = (
        "A_0",
        "B_0",
        "C_0",
        "D_0",
        "A_1",
        "B_1",
        f"C_{readout_offset}",
        f"D_{readout_offset}",
    )
    pos = {name: i for i, name in enumerate(order)}
    inv = 1.0 / math.sqrt(2.0)
    rows = [[0.0] * 8, [0.0] * 8]

    def add(row: int, name: str, value: float) -> None:
        rows[row][pos[name]] += value

    # delta_x1 = (A0+B0) + (A1-B1)/sqrt2 - (C_N+D_N)/sqrt2
    add(0, "A_0", 1.0)
    add(0, "B_0", 1.0)
    add(0, "A_1", inv)
    add(0, "B_1", -inv)
    add(0, f"C_{readout_offset}", -inv)
    add(0, f"D_{readout_offset}", -inv)
    # delta_x2 = (C0-D0) + (A1-B1)/sqrt2 + (C_N+D_N)/sqrt2
    add(1, "C_0", 1.0)
    add(1, "D_0", -1.0)
    add(1, "A_1", inv)
    add(1, "B_1", -inv)
    add(1, f"C_{readout_offset}", inv)
    add(1, f"D_{readout_offset}", inv)
    return np.array(rows, dtype=float)


def test_comparison_changes_exactly_one_factor() -> None:
    expected_factors = {
        "gate_impl",
        "check_policy",
        "history",
        "query_kind",
        "window_mode",
        "archive",
    }
    seen: set[str] = set()
    for profile in ("smoke", "full"):
        cases = build_cases(profile)
        assert cases, profile
        names = [case.name for case in cases]
        assert len(names) == len(set(names)), "case names must be unique"
        by_name = {case.name: case for case in cases}
        pair_count = 0
        for case in cases:
            if case.compare_to is None:
                continue
            assert case.changed_factor is not None, case.name
            base = by_name[case.compare_to]
            factors = case_factors(case)
            base_factors = case_factors(base)
            assert set(factors) == set(base_factors)
            diffs = {
                key
                for key in factors
                if factors[key] != base_factors[key]
            }
            assert diffs == {case.changed_factor}, (
                case.name,
                base.name,
                diffs,
                case.changed_factor,
            )
            seen.add(case.changed_factor)
            pair_count += 1
        assert pair_count >= 4, profile
    assert expected_factors <= seen, sorted(expected_factors - seen)


def test_summary_distinguishes_slot_and_run_samples() -> None:
    summary = summarize([1.0, 2.0, 3.0, 4.0, 5.0])
    assert summary["count"] == 5
    assert summary["min_s"] == 1.0
    assert summary["median_s"] == 3.0
    assert summary["p95_s"] == pytest.approx(4.8, abs=1e-12)
    assert summary["max_s"] == 5.0
    assert summary["mean_s"] == 3.0

    empty = summarize([])
    assert empty["count"] == 0
    for key in ("min_s", "median_s", "p95_s", "max_s", "mean_s"):
        assert key in empty
        assert empty[key] is None, key
        assert empty[key] != 0.0

    case = Case(
        name="test_two_path_two_slots",
        group="test",
        network="two_path",
        slots=2,
        gate_impl="local",
        check_policy="slot",
        history="bounded",
        query_kind=None,
    )
    result = run_case(case, repeats=2, warmup=True)
    assert result["status"] == "measured"
    slot = result["timing"]["slot"]
    run = result["timing"]["run"]
    assert slot["count"] == 2 * 2  # slots * formal repeats，预跑不混入
    assert run["count"] == 2
    assert slot["p95_s"] > 0.0
    assert run["min_s"] > 0.0
    assert run["max_s"] >= run["min_s"]
    assert result["timing"]["run_tail_claim"] is False
    assert result["timing"]["warmup"]["count"] > 0
    assert result["timing"]["warmup"]["included_in_samples"] is False


def test_unrun_has_no_elapsed_measurement() -> None:
    case = build_cases("smoke")[0]
    result = make_unrun_result(case, "not selected in this profile")
    assert result["status"] == "not_run"
    assert result["elapsed_s"] is None
    for block in ("slot", "run"):
        summary = result["timing"][block]
        assert summary["count"] == 0
        for key in ("min_s", "median_s", "p95_s", "max_s", "mean_s"):
            assert summary[key] is None
    assert result["reason"] == "not selected in this profile"


def test_window_projection_matches_compact_targets() -> None:
    spec, plan = _small_xingqi_plan()
    config = RunConfig(
        measurement_mode="mean",
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="bounded",
    )
    weights = _nullifier_weights_x(spec.readout_offset)
    compact = xingqi_nullifier_query(spec, "x", start_slot=spec.readout_offset)
    outputs = xingqi_output_query(spec, "x", start_slot=spec.readout_offset)
    slots = spec.readout_offset + 3
    fixed = projection_probe(plan, config, compact, outputs, weights, slots=slots)
    assert fixed["valid"]
    assert fixed["windows"] == 1
    assert fixed["max_abs_diff_covariance"] <= 1e-10
    assert fixed["max_abs_diff_mean"] <= 1e-11
    assert fixed["pending_slot_end_peak"] >= 0

    compact_sliding = MomentQuery(
        name=f"{compact.name}_sliding",
        targets=compact.targets,
        sliding_first=spec.readout_offset,
        sliding_period=1,
    )
    outputs_sliding = MomentQuery(
        name=f"{outputs.name}_sliding",
        targets=outputs.targets,
        sliding_first=spec.readout_offset,
        sliding_period=1,
    )
    slide_slots = spec.readout_offset + 5
    sliding = projection_probe(
        plan, config, compact_sliding, outputs_sliding, weights, slots=slide_slots
    )
    assert sliding["valid"]
    assert sliding["windows"] >= 2
    assert sliding["max_abs_diff_covariance"] <= 1e-10
    assert sliding["max_abs_diff_mean"] <= 1e-11
    assert sliding["pending_in_slot_peak"] >= sliding["pending_slot_end_peak"]


def test_archive_is_not_live_state() -> None:
    spec, plan = _small_xingqi_plan()
    config = RunConfig(
        measurement_mode="mean",
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="bounded",
    )
    query = xingqi_nullifier_query(spec, "x", start_slot=spec.readout_offset)
    slots = spec.readout_offset + 3
    plain = run_stream(plan, config, slots, query=query, archive_delivered=False)
    archived = run_stream(plan, config, slots, query=query, archive_delivered=True)

    plain_mem = plain["memory"]
    archived_mem = archived["memory"]
    assert plain_mem["archive"]["enabled"] is False
    assert plain_mem["archive"]["archived_moment_array_bytes"] == 0
    assert archived_mem["archive"]["enabled"] is True
    assert archived_mem["archive"]["archived_chunk_count"] == slots
    assert archived_mem["archive"]["delivered_moment_results"] >= 1
    assert archived_mem["archive"]["archived_moment_array_bytes"] > 0

    # 运行时活跃态和容器字节不因调用方归档而改变；归档单独列账。
    assert archived_mem["runtime_arrays_bytes"] == plain_mem["runtime_arrays_bytes"]
    assert archived_mem["live_state"]["total_bytes"] == plain_mem["live_state"]["total_bytes"]
    assert archived_mem["container_lengths_end"]["logs"] == 0
    assert archived_mem["container_lengths_end"]["readouts"] == 0
    assert archived_mem["container_lengths_end"]["moment_results_retained"] == 0


def test_1157_estimate_without_allocation(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = XingqiSpec.for_case("baseline")
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    called: list[str] = []

    def forbidden(*args, **kwargs):
        called.append("called")
        raise AssertionError("run_expanded must not be called during estimation")

    monkeypatch.setattr(bench, "run_expanded", forbidden)
    monkeypatch.setattr(bench, "expanded_probe", forbidden)
    monkeypatch.setattr(bench, "_execute_expanded_isolated", forbidden)

    budget = 512 * 1024 * 1024
    result = assess_expansion(plan, 257, budget, 10**9)
    assert result["total_modes"] == 1157
    assert result["single_matrix_bytes"] == 32 * 1157 * 1157 == 42_836_768
    assert result["temporary_copies"] == 3
    assert result["extra_temporary_bytes"] == 3 * 42_836_768
    assert result["estimated_peak_bytes"] == 171_347_072
    assert result["mean_vector_bytes"] == 16 * 1157
    assert result["status"] == "estimated"
    assert result["execution_status"] == "not_run"
    assert result["allocation_attempted"] is False
    assert result["elapsed_s"] is None
    assert "not whole-process" in result["peak_scope_note"].lower()
    assert called == []


def test_tiny_budget_stops_before_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = compile_network(two_path_loop(3))
    called: list[str] = []

    def forbidden(*args, **kwargs):
        called.append("called")
        raise AssertionError("kernel or child must not run after budget rejection")

    monkeypatch.setattr(bench, "run_expanded", forbidden)
    monkeypatch.setattr(bench, "expanded_probe", forbidden)
    monkeypatch.setattr(bench, "_execute_expanded_isolated", forbidden)

    result = assess_expansion(plan, 2, budget_bytes=64, time_budget_s=30.0, allow_execution=True)
    assert result["status"] == "rejected"
    assert result["execution_status"] == "not_run"
    assert result["reason"] == "memory_budget_exceeded"
    assert result["estimate"]["estimated_peak_bytes"] > 64
    assert result["allocation_attempted"] is False
    assert result["elapsed_s"] is None
    assert called == []

    # 预算拒绝只影响展开尝试，流式小例子仍沿用原路径可用。
    case = Case(
        name="test_stream_after_reject",
        group="test",
        network="two_path",
        slots=2,
        gate_impl="local",
        check_policy="slot",
        history="bounded",
        query_kind=None,
    )
    streamed = run_case(case, repeats=1, warmup=False)
    assert streamed["status"] == "measured"
    assert streamed["timing"]["slot"]["median_s"] > 0.0


def test_expanded_result_is_not_moment_result() -> None:
    plan = compile_network(two_path_loop(3))
    probe = expanded_probe(plan, 2, budget_bytes=1_000_000)
    assert probe["result_kind"] == "expanded_dense"
    assert probe["is_moment_result"] is False
    assert probe["has_moment_query"] is False
    comparison = probe["comparison"]
    assert comparison["same_readouts"] is True
    assert comparison["max_abs_final_covariance_diff"] <= 1e-10
    assert comparison["max_abs_final_mean_diff"] <= 1e-10
    assert comparison["max_abs_readout_diff"] <= 1e-12
    assert comparison["physics_check"]["passed"] is True

    # 展开路径必须拒绝有界历史配置。
    bounded = RunConfig(
        measurement_mode="mean",
        observe=(),
        gate_impl="dense",
        check_policy="strict",
        history="bounded",
        budget_bytes=1_000_000,
    )
    with pytest.raises(RunError, match="bounded"):
        run_expanded(plan, 2, bounded)

    # 预算允许且显式要求时，在独立子进程执行并返回同一类展开结果。
    decision = assess_expansion(
        plan, 2, budget_bytes=1_000_000, time_budget_s=30.0, allow_execution=True
    )
    assert decision["status"] == "measured"
    assert decision["execution_status"] == "measured"
    assert decision["elapsed_s"] is not None and decision["elapsed_s"] > 0.0
    assert decision["result"]["result_kind"] == "expanded_dense"
    assert decision["result"]["is_moment_result"] is False
    assert decision["result"]["comparison"]["physics_check"]["passed"] is True
