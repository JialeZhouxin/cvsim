"""B3 batch planning, chunk invariance, failure isolation and aggregation."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from cvsim.lab.experiment_batch import (
    BatchError,
    aggregate_machine_results,
    execute_batch,
    plan_batch,
    select_batch_route,
)
from cvsim.lab.experiment_session import advance, finish_session, open_session
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.machine import realize_machine
from cvsim.tdm.network_io import parse_design

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"


def _prepared():
    raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = 2
    design = parse_design(raw)
    prepared = prepare_run(design, None)
    return design, prepared


def test_plan_batch_unique_identities_and_order_are_chunk_invariant() -> None:
    design, prepared = _prepared()
    m0 = realize_machine(design, {}, master_seed=1, machine_index=0)
    m1 = realize_machine(
        design,
        {"parameters": {"hd.phi": {"offset": 0.1}}},
        master_seed=1,
        machine_index=1,
    )
    plan_a = plan_batch([m0, m1], 2, prepared)
    # Input order of machines does not change sorted identities.
    plan_b = plan_batch([m1, m0], 2, prepared)
    assert [t.task_id for t in plan_a.tasks] == [t.task_id for t in plan_b.tasks]
    assert len(plan_a.tasks) == 2 * 2
    assert len({t.task_id for t in plan_a.tasks}) == 4
    # Sorted by machine, repeat, setting.
    keys = [(t.machine_id, t.repeat, t.setting_index) for t in plan_a.tasks]
    assert keys == sorted(keys)
    # Chunk sizes preserve exact task identities and order.
    flat = [task.task_id for chunk in plan_a.chunks(2) for task in chunk]
    assert flat == [t.task_id for t in plan_a.tasks]
    assert flat == [task.task_id for chunk in plan_b.chunks(3) for task in chunk]
    with pytest.raises(BatchError) as exc:
        plan_a.chunks(0)
    assert exc.value.code == "invalid_chunk_size"
    # Duplicate machines with same identity would collide.
    with pytest.raises(BatchError) as exc2:
        plan_batch([m0, m0], 1, prepared)
    assert exc2.value.code == "duplicate_task"


def test_execute_batch_chunking_and_failure_isolation() -> None:
    design, prepared = _prepared()
    m0 = realize_machine(design, {}, master_seed=1, machine_index=0)
    m1 = realize_machine(
        design,
        {"parameters": {"hd.phi": {"offset": 0.1}}},
        master_seed=1,
        machine_index=1,
    )
    plan = plan_batch([m0, m1], 2, prepared)
    res_single = execute_batch(plan, chunk_size=1)
    res_full = execute_batch(plan)
    assert len(res_single.results) == 4
    assert [r.task_id for r in res_single.results] == [t.task_id for t in plan.tasks]
    assert [r.task_id for r in res_full.results] == [r.task_id for r in res_single.results]
    for a, b in zip(res_single.results, res_full.results, strict=False):
        assert a.status == b.status == "completed"
        assert a.records == b.records
        assert a.session_summary["setting"] == b.session_summary["setting"]
    # Each task's random inputs match a standalone session for the same machine/repeat.
    for result in res_full.results:
        task = result.task
        assert result.records
        assert result.session_summary["machine_identity"] == task.machine_identity
        assert result.session_summary["completed_slots"] == 2
    json.dumps(res_full.to_dict(), allow_nan=False)

    # Failure isolation: one task raises, completed ones stay intact.
    def runner(task, prepared_arg):
        if task.repeat == 1 and task.machine_id == m0.machine_id:
            raise RuntimeError("injected failure")
        return  # default path executes the task

    failed = execute_batch(plan, runner=runner)
    statuses = {r.task_id: r.status for r in failed.results}
    assert list(statuses.values()).count("failed") == 1
    assert list(statuses.values()).count("completed") == 3
    failed_result = next(r for r in failed.results if r.status == "failed")
    assert failed_result.error["code"] == "task_failed"
    assert "injected failure" in failed_result.error["message"]
    # Completed tasks are byte-identical to a clean run.
    for result in failed.results:
        if result.status == "completed":
            clean = next(r for r in res_full.results if r.task_id == result.task_id)
            assert result.records == clean.records


def test_execute_batch_matches_standalone_sessions() -> None:
    design, prepared = _prepared()
    machine = realize_machine(
        design,
        {"parameters": {"hd.phi": {"offset": 0.05}}},
        master_seed=3,
        machine_index=2,
    )
    plan = plan_batch([machine], [0, 1], prepared)
    results = execute_batch(plan).results
    for result in results:
        task = result.task
        task_prepared = prepared
        if task.repeat != prepared.settings.get("repeat", 0):
            task_prepared = prepare_run(design, {**prepared.settings, "repeat": task.repeat})
        session = open_session(
            task_prepared,
            machine,
            {"setting_index": task.setting_index},
        )
        records = []
        while not session.done:
            transition = advance(session, unit="slot")
            records.extend(transition.records)
            session = transition.session
        session = finish_session(session, "completed").session
        assert result.records == tuple(records)
        assert result.session_summary["machine_identity"] == machine.identity
    # Repeat 0 and repeat 1 differ because quantum sampling uses repeat in the seed.
    assert results[0].records != results[1].records


def test_route_selection_marks_batch_eligibility() -> None:
    design, prepared = _prepared()
    setting = prepared.setting_runs[0]
    route = select_batch_route(setting)
    assert route["route"] == "shared_covariance"
    assert route["reasons"] == []
    assert route["budget"]["budget_bytes"] == prepared.budget_bytes
    # Feed-forward, heterodyne or processes require per-repeat execution.
    from cvsim.lab.network_run import prepare_run as _prepare

    raw = {
        "schema": "optical_network_v1",
        "design_id": "route-test",
        "revision": 1,
        "library_version": "1",
        "network": {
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
                {"id": "s", "kind": "vacuum", "params": {}, "basis": "discrete_orthogonal"},
                {"id": "h", "kind": "heterodyne", "params": {}, "basis": "discrete_orthogonal"},
            ],
            "connections": [{"id": "c1", "source": ["s", "out"], "target": ["h", "in"]}],
            "external_ports": [],
        },
        "layout": {"nodes": {}},
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 1,
            "history": "bounded",
            "budget_bytes": 8 * 1024 * 1024,
            "seed": 1,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    }
    hetero = _prepare(parse_design(raw), None)
    route_hetero = select_batch_route(hetero.setting_runs[0])
    assert route_hetero["route"] == "per_repeat"
    assert "heterodyne" in route_hetero["reasons"]
    process_prepared = prepare_run(
        design,
        {
            "processes": {
                "processes": [{"id": "P", "kind": "independent", "sigma": 0.1}],
                "bindings": [],
            },
            "acquisition_slots": 2,
        },
    )
    route_proc = select_batch_route(process_prepared.setting_runs[0])
    assert route_proc["route"] == "per_repeat"
    assert "phase_process_or_trajectory" in route_proc["reasons"]
    # Theory requires per-repeat path for moment accumulation.
    theory_raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    theory_raw["observations"] = {
        "targets": [
            {
                "name": "hd",
                "unit": "raw",
                "terms": [{"instance": "hd", "port": "out", "offset": 0, "weight": 1.0}],
            }
        ],
        "start_slot": 0,
        "xingqi": None,
    }
    theory = prepare_run(
        parse_design(theory_raw),
        {"mode": "theory", "acquisition_slots": 2},
    )
    route_theory = select_batch_route(theory.setting_runs[0])
    assert route_theory["route"] == "per_repeat"
    assert "theory_mode" in route_theory["reasons"]


def test_aggregate_uses_E_V_plus_Cov_mu_and_never_double_counts_direct_readouts() -> None:
    # Two machines each with 3 repeats. Each repeat has noise-trajectory mean
    # mu_i and quantum covariance V_i. E[V] + Cov(mu) is the right combined law.
    rng = np.random.default_rng(7)
    records = []
    for machine_idx, machine_id in enumerate(["m0", "m1"]):
        for repeat in range(3):
            mu = [float(machine_idx * 1.0 + rng.normal(0, 0.5)), float(rng.normal(0, 1.0))]
            V = [[0.25 + 0.1 * repeat, 0.05], [0.05, 0.5]]
            records.append(
                {
                    "machine_id": machine_id,
                    "repeat": repeat,
                    "mean": mu,
                    "covariance": V,
                }
            )
    summary = aggregate_machine_results(records)
    m0 = [r for r in records if r["machine_id"] == "m0"]
    mus = np.asarray([r["mean"] for r in m0])
    Vs = np.asarray([r["covariance"] for r in m0])
    expected_within = Vs.mean(axis=0) + np.cov(mus, rowvar=False, ddof=1)
    got = np.asarray(summary["within_machine"]["m0"]["combined_covariance"])
    np.testing.assert_allclose(got, expected_within, atol=1e-12, rtol=0)
    assert summary["within_machine"]["m0"]["n"] == 3
    assert summary["within_machine"]["m0"]["missing"] == 0
    assert summary["effective_samples"] == 6
    # Between-machine covariance across the two machine means.
    machine_means = np.asarray([summary["within_machine"][mid]["mean"] for mid in ["m0", "m1"]])
    expected_between = np.cov(machine_means, rowvar=False, ddof=1)
    np.testing.assert_allclose(
        np.asarray(summary["between_machine"]["covariance"]),
        expected_between,
        atol=1e-12,
        rtol=0,
    )
    assert summary["covariance_source"] == "E[V]+Cov(mu)"
    # Mean intervals are reported only with enough samples.
    assert summary["within_machine"]["m0"]["mean_interval"] is not None

    # Direct readout statistics: covariance already includes both quantum and
    # inter-repeat variation, so no extra quantum covariance may be added.
    direct_records = [
        {
            "machine_id": "m0",
            "repeat": 0,
            "samples": [[1.0, 0.0], [2.0, 0.5]],
            "covariance": [[999.0, 0.0], [0.0, 999.0]],  # must be ignored
        },
        {
            "machine_id": "m0",
            "repeat": 1,
            "samples": [[3.0, -0.5], [4.0, 0.25]],
            "covariance": [[999.0, 0.0], [0.0, 999.0]],
        },
    ]
    direct = aggregate_machine_results(direct_records, direct=True)
    rows = np.asarray([[1.0, 0.0], [2.0, 0.5], [3.0, -0.5], [4.0, 0.25]])
    expected_cov = np.cov(rows, rowvar=False, ddof=1)
    np.testing.assert_allclose(
        np.asarray(direct["within_machine"]["m0"]["combined_covariance"]),
        expected_cov,
        atol=1e-12,
        rtol=0,
    )
    assert direct["covariance_source"] == "direct_readout_statistics"
    assert direct["effective_samples"] == 4

    # Missing and insufficient samples are explicit, with null intervals.
    sparse = [
        {"machine_id": "m0", "repeat": 0, "mean": [1.0], "covariance": [[0.5]]},
        {"machine_id": "m0", "repeat": 1, "mean": None, "covariance": None},
    ]
    insufficient = aggregate_machine_results(sparse)
    assert insufficient["within_machine"]["m0"]["n"] == 1
    assert insufficient["within_machine"]["m0"]["missing"] == 1
    assert insufficient["within_machine"]["m0"]["combined_covariance"] is None
    assert insufficient["within_machine"]["m0"]["mean_interval"] is None
    assert insufficient["within_machine"]["m0"]["intervals_reason"] == "insufficient_samples"
    assert insufficient["between_machine"]["covariance"] is None
    assert insufficient["between_machine"]["reason"] == "insufficient_machines"
