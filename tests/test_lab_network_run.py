"""P3A A2 adapter tests: network -> TDM plan/config/query -> run updates."""

from __future__ import annotations

import copy
import json
import math
from typing import Any

import numpy as np
import pytest

from cvsim.lab import network_run
from cvsim.lab.network_run import (
    NetworkRunError,
    PreparedRun,
    RunUpdate,
    iter_run,
    prepare_run,
    stable_mode_key,
)
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.moments import (
    MomentQuery,
    initialize_moments,
)
from cvsim.tdm.network import (
    Connection,
    Network,
    ReadoutRef,
    beamsplitter,
    coherent_source,
    delay,
    heterodyne,
    homodyne,
    squeezed_source,
    vacuum_source,
)
from cvsim.tdm.network_io import build_network, parse_design
from cvsim.tdm.runtime import initialize, step_slot
from cvsim.tdm.xingqi import (
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_db,
    xingqi_nullifier_targets,
)
from tests.tdm_helpers import six_path_network, two_path_loop
from tests.test_p0_xingqi_reference import _case, _independent_covariance
from tests.test_tdm_xingqi_theory import _nullifier_weights

BIG_BUDGET = 64 * 1024 * 1024


def _param_to_raw(value: Any) -> Any:
    if isinstance(value, ReadoutRef):
        return {
            "$readout": {
                "instance": value.instance,
                "port": value.port,
                "gain": value.gain,
                "offset": value.offset,
                "visible_after": value.visible_after,
                "control_delay": value.control_delay,
                "initial": value.initial,
            }
        }
    if isinstance(value, complex):
        return [value.real, value.imag]
    return value


def _network_to_raw(
    network: Network,
    *,
    design_id: str = "test-design",
    revision: int = 0,
    rename: dict[str, str] | None = None,
    observations: dict[str, Any] | None = None,
    run_defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rename = rename or {}
    instances = []
    for inst in network.instances:
        params = {k: _param_to_raw(v) for k, v in inst.params.items()}
        instances.append(
            {
                "id": rename.get(inst.id, inst.id),
                "kind": inst.kind,
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": params,
            }
        )
    connections = []
    for index, conn in enumerate(network.connections):
        connections.append(
            {
                "id": f"w{index}",
                "source": [rename.get(conn.source[0], conn.source[0]), conn.source[1]],
                "target": [rename.get(conn.target[0], conn.target[0]), conn.target[1]],
            }
        )
    return {
        "schema": "optical_network_v1",
        "design_id": design_id,
        "revision": revision,
        "library_version": "1",
        "network": {
            "clock_period_s": 40e-9,
            "bases": [
                {
                    "name": "discrete_orthogonal",
                    "kind": "discrete",
                    "orthogonal": True,
                    "windows": [[0, 1]],
                    "period_s": None,
                }
            ],
            "instances": instances,
            "connections": connections,
            "external_ports": [],
        },
        "layout": {"title": "", "nodes": {}, "view": {"x": 0, "y": 0, "zoom": 1}, "wires": {}},
        "observations": observations
        if observations is not None
        else {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": run_defaults
        if run_defaults is not None
        else {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 8,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    }


def _small_network() -> Network:
    return Network(
        instances=(
            coherent_source("src", 0.5),
            homodyne("hd", 0.0),
        ),
        connections=(Connection(("src", "out"), ("hd", "in")),),
        name="small",
    )


def _squeezed_pair_network() -> Network:
    return Network(
        instances=(
            squeezed_source("s", 0.5, 0.0),
            vacuum_source("v"),
            beamsplitter("bs", -math.pi / 4, 0.0),
            homodyne("hd0", 0.0),
            homodyne("hd1", 0.0),
        ),
        connections=(
            Connection(("s", "out"), ("bs", "in0")),
            Connection(("v", "out"), ("bs", "in1")),
            Connection(("bs", "out0"), ("hd0", "in")),
            Connection(("bs", "out1"), ("hd1", "in")),
        ),
        name="squeezed_pair",
    )


def _run_all(prepared: PreparedRun) -> list[RunUpdate]:
    return list(iter_run(prepared))


def _sample_design() -> dict[str, Any]:
    return _network_to_raw(
        two_path_loop(3),
        design_id="two-path",
        observations={"targets": [], "start_slot": None, "xingqi": None},
        run_defaults={
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 8,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 5,
            "repeat": 2,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )


def _xingqi_raw(
    case_id: str = "baseline",
    *,
    rename: dict[str, str] | None = None,
) -> dict[str, Any]:
    spec = XingqiSpec.for_case(case_id)
    network = build_xingqi_network(spec, quadrature="x")
    rename = rename or {}
    raw = _network_to_raw(network, design_id=f"xingqi-{case_id}", rename=rename)
    role_map = {
        "HD_A": rename.get("HD_A", "HD_A"),
        "HD_B": rename.get("HD_B", "HD_B"),
        "HD_C": rename.get("HD_C", "HD_C"),
        "HD_D": rename.get("HD_D", "HD_D"),
    }
    raw["observations"] = {
        "targets": [],
        "start_slot": None,
        "xingqi": {
            "roles": {
                "A": role_map["HD_A"],
                "B": role_map["HD_B"],
                "C": role_map["HD_C"],
                "D": role_map["HD_D"],
            },
            "readout_offset": spec.readout_offset,
        },
    }
    raw["run_defaults"] = {
        "mode": "theory",
        "warmup_slots": 128,
        "acquisition_slots": 129,
        "history": "bounded",
        "budget_bytes": BIG_BUDGET,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x", "p"],
    }
    return raw


def _results_by_query(updates: list[RunUpdate]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for update in updates:
        for result in update.moment_results:
            out.setdefault(result["query"], []).append(result)
    return out


def test_two_path_three_slot_return() -> None:
    raw = _sample_design()
    design = parse_design(raw)
    prepared = prepare_run(design, None)
    assert prepared.mode == "sample"
    assert len(prepared.setting_runs) == 1
    setting = prepared.setting_runs[0]
    assert setting.name == "default"
    assert setting.plan_version == compile_network(build_network(design)).version

    updates = _run_all(prepared)
    assert updates[0].event == "started"
    assert updates[0].completed_slots == 0 and updates[0].last_slot is None
    assert updates[0].total_slots == 8
    slot_updates = [u for u in updates if u.event == "slot"]
    assert [u.slot for u in slot_updates] == list(range(8))
    assert [u.completed_slots for u in slot_updates] == list(range(1, 9))
    assert [u.last_slot for u in slot_updates] == list(range(8))
    assert all(u.total_slots == 8 for u in updates)
    assert updates[-1].event == "completed" and updates[-1].completed_slots == 8

    # Compare the full sampled trajectory against the direct kernel with the
    # same plan/config/seed/repeat.
    plan = setting.plan
    config = RunConfig(
        measurement_mode="sample",
        seed=5,
        repeat=2,
        budget_bytes=BIG_BUDGET,
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="bounded",
    )
    state = initialize(plan, config)
    direct: list[dict[str, Any]] = []
    for _ in range(8):
        stepped = step_slot(plan, state)
        state = stepped.state
        for record in stepped.records:
            key = record.key
            direct.append(
                {
                    "instance": key.instance,
                    "port": key.port,
                    "slot": key.slot,
                    "op": key.op,
                    "value": float(record.value),
                }
            )
    got = [
        record
        for update in slot_updates
        for record in update.records
    ]
    assert len(got) == 8 == len(direct)
    assert got == direct
    assert all(r["instance"] == "hd" and r["port"] == "out" for r in got)
    assert all(r["op"] == "homodyne" for r in got)
    assert all(r["slot"] == index for index, r in enumerate(got))
    assert all(set(r) == {"instance", "port", "slot", "op", "value"} for r in got)

    # Deterministic check of the 3-slot loop return: a theory window starting
    # at slot 0 combining hd(0)+hd(3).  The fresh source x mean is sqrt(2)*0.7;
    # at slot 3 the delayed out1 (mean 0.7) has returned into in1, so hd(3)
    # mean = (sqrt(2)*0.7 - 0.7)/sqrt(2).
    raw_theory = copy.deepcopy(raw)
    raw_theory["observations"] = {
        "targets": [
            {
                "name": "return_check",
                "unit": "raw",
                "terms": [
                    {"instance": "hd", "port": "out", "offset": 0, "weight": 1.0},
                    {"instance": "hd", "port": "out", "offset": 3, "weight": 1.0},
                ],
            }
        ],
        "start_slot": 0,
        "xingqi": None,
    }
    raw_theory["run_defaults"]["mode"] = "theory"
    raw_theory["run_defaults"]["acquisition_slots"] = 4
    theory_updates = _run_all(prepare_run(parse_design(raw_theory), None))
    results = _results_by_query(theory_updates)
    assert list(results) == ["observations"]
    result = results["observations"][0]
    assert result["valid"] is True and result["reason"] is None
    assert result["start_slot"] == 0 and result["end_slot"] == 4
    fresh = 0.7
    returned = (math.sqrt(2.0) * 0.7 - 0.7) / math.sqrt(2.0)
    assert result["mean"][0] == pytest.approx(fresh + returned, abs=1e-10, rel=0)


def test_six_path_keep_requires_full() -> None:
    raw = _network_to_raw(
        six_path_network(),
        design_id="six-path",
        run_defaults={
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 8,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 11,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    design = parse_design(raw)
    with pytest.raises(NetworkRunError) as exc:
        prepare_run(design, None)
    error = exc.value
    assert error.code == "bounded_incompatible"
    assert any(d["instance"] == "keep_a" for d in error.diagnostics)
    assert error.details["full_history_estimate"]["mode_peak"] == 22
    assert "full" in error.suggestion or "全历史" in error.suggestion

    full_settings = {
        "history": "full",
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "gate_impl": "local",
        "check_policy": "slot",
        "seed": 11,
        "repeat": 0,
        "budget_bytes": BIG_BUDGET,
    }
    prepared = prepare_run(design, full_settings)
    setting = prepared.setting_runs[0]
    assert setting.estimate["mode_peak"] == 22
    assert setting.estimate["mode_end_simulated"] == 18
    updates = _run_all(prepared)
    slot_updates = [u for u in updates if u.event == "slot"]
    assert len(slot_updates) == 8
    retained_counts = [len(u.retained["mode_keys"]) for u in slot_updates]
    assert retained_counts == [2 * (slot + 1) for slot in range(8)]
    final_retained = slot_updates[-1].retained
    assert len(final_retained["mode_keys"]) == 16
    assert len(final_retained["mean"]) == 32
    assert len(final_retained["covariance"]) == 32
    assert all(len(row) == 32 for row in final_retained["covariance"])
    assert len(set(final_retained["mode_keys"])) == 16
    assert all("keep" in key for key in final_retained["output_keys"])

    # Direct core run with the same configuration.
    plan = setting.plan
    config = RunConfig(
        measurement_mode="sample",
        seed=11,
        repeat=0,
        budget_bytes=BIG_BUDGET,
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history="full",
    )
    state = initialize(plan, config)
    records: list[dict[str, Any]] = []
    for _ in range(8):
        step = step_slot(plan, state)
        state = step.state
        for record in step.records:
            key = record.key
            records.append(
                {
                    "instance": key.instance,
                    "port": key.port,
                    "slot": key.slot,
                    "op": key.op,
                    "value": float(record.value),
                }
            )
    got_records = [record for update in slot_updates for record in update.records]
    assert got_records == records
    assert len(got_records) == 16

    kept = [
        (stable_mode_key(mode), mode)
        for key, mode in state.named_outputs.items()
        if key.op == "keep" and state.tdm.physical(mode) is not None
    ]
    kept.sort(key=lambda item: item[0])
    assert [key for key, _ in kept] == final_retained["mode_keys"]
    phys = [int(state.tdm.physical(mode)) for _, mode in kept]
    m = state.tdm.nmode
    idx = phys + [p + m for p in phys]
    mean_ref = state.tdm.state.rbar[idx]
    cov_ref = state.tdm.state.V[np.ix_(idx, idx)]
    np.testing.assert_allclose(final_retained["mean"], mean_ref, atol=1e-12, rtol=0)
    np.testing.assert_allclose(final_retained["covariance"], cov_ref, atol=1e-12, rtol=0)


def test_theory_keeps_cross_covariance() -> None:
    raw = _network_to_raw(
        _squeezed_pair_network(),
        design_id="squeezed-pair",
        observations={
            "targets": [
                {
                    "name": "port0",
                    "unit": "raw",
                    "terms": [{"instance": "hd0", "port": "out", "offset": 0, "weight": 1.0}],
                },
                {
                    "name": "port1",
                    "unit": "raw",
                    "terms": [{"instance": "hd1", "port": "out", "offset": 0, "weight": 1.0}],
                },
                {
                    "name": "diff",
                    "unit": "raw",
                    "terms": [
                        {"instance": "hd0", "port": "out", "offset": 0, "weight": 1.0},
                        {"instance": "hd1", "port": "out", "offset": 0, "weight": -1.0},
                    ],
                },
            ],
            "start_slot": 0,
            "xingqi": None,
        },
        run_defaults={
            "mode": "theory",
            "warmup_slots": 0,
            "acquisition_slots": 1,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    prepared = prepare_run(parse_design(raw), None)
    setting = prepared.setting_runs[0]
    assert setting.config.measurement_mode == "mean"
    assert setting.config.observe == ()
    updates = _run_all(prepared)
    results = _results_by_query(updates)
    assert set(results) == {"observations"}
    result = results["observations"][0]
    assert set(result) == {
        "query",
        "start_slot",
        "end_slot",
        "target_names",
        "mean",
        "covariance",
        "valid",
        "reason",
    }
    assert result["query"] == "observations"
    assert result["target_names"] == ["port0", "port1", "diff"]
    assert result["valid"] is True and result["reason"] is None
    assert result["start_slot"] == 0 and result["end_slot"] == 1
    cov = np.asarray(result["covariance"], dtype=float)
    assert cov.shape == (3, 3)
    np.testing.assert_allclose(cov, cov.T, atol=1e-14, rtol=0)
    assert cov[0, 0] > 0 and cov[1, 1] > 0
    assert abs(cov[0, 1]) > 1e-3
    np.testing.assert_allclose(cov[2, 2], cov[0, 0] + cov[1, 1] - 2 * cov[0, 1], atol=1e-12, rtol=0)
    np.testing.assert_allclose(cov[0, 2], cov[0, 0] - cov[0, 1], atol=1e-12, rtol=0)
    np.testing.assert_allclose(cov[1, 2], cov[0, 1] - cov[1, 1], atol=1e-12, rtol=0)
    mean = np.asarray(result["mean"], dtype=float)
    np.testing.assert_allclose(mean, 0.0, atol=1e-12, rtol=0)

    # Same query straight through the kernel must agree exactly.
    direct_queries = (
        MomentQuery(
            name="observations",
            targets=setting.queries[0].targets,
            starts=(0,),
        ),
    )
    state = initialize_moments(
        setting.plan,
        RunConfig(
            measurement_mode="mean",
            observe=(),
            gate_impl="local",
            check_policy="slot",
            history="bounded",
            budget_bytes=BIG_BUDGET,
        ),
        direct_queries,
    )
    direct = None
    for _ in range(1):
        step = step_slot(setting.plan, state)
        state = step.state
        if step.moment_results:
            direct = step.moment_results[-1]
    assert direct is not None
    np.testing.assert_allclose(mean, direct.mean, atol=1e-12, rtol=0)
    np.testing.assert_allclose(cov, direct.covariance, atol=1e-12, rtol=0)


def test_unsupported_mode_fails_before_initialize(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("state allocation must not happen during prepare_run")

    monkeypatch.setattr(network_run, "initialize", _boom)
    monkeypatch.setattr(network_run, "initialize_moments", _boom)

    raw = _network_to_raw(
        _small_network(),
        observations={
            "targets": [
                {
                    "name": "probe",
                    "unit": "raw",
                    "terms": [{"instance": "hd", "port": "out", "offset": 0, "weight": 1.0}],
                }
            ],
            "start_slot": 0,
            "xingqi": None,
        },
        run_defaults={
            "mode": "theory",
            "warmup_slots": 0,
            "acquisition_slots": 2,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    with pytest.raises(NetworkRunError) as exc:
        prepare_run(parse_design(raw), {"mode": "replay"})
    assert exc.value.code in {"invalid_settings", "unsupported_mode"}
    assert exc.value.diagnostics

    # Theory rejects heterodyne measurements.
    hetero = Network(
        instances=(vacuum_source("v"), heterodyne("he")),
        connections=(Connection(("v", "out"), ("he", "in")),),
        name="hetero",
    )
    raw_hetero = _network_to_raw(
        hetero,
        observations={
            "targets": [
                {
                    "name": "probe",
                    "unit": "raw",
                    "terms": [{"instance": "he", "port": "out", "offset": 0, "weight": 1.0}],
                }
            ],
            "start_slot": 0,
            "xingqi": None,
        },
        run_defaults=raw["run_defaults"],
    )
    with pytest.raises(NetworkRunError) as exc_hetero:
        prepare_run(parse_design(raw_hetero), None)
    assert exc_hetero.value.code == "invalid_observations"

    # Theory needs at least one fixed target.
    raw_empty = copy.deepcopy(raw)
    raw_empty["observations"]["targets"] = []
    with pytest.raises(NetworkRunError) as exc_empty:
        prepare_run(parse_design(raw_empty), None)
    assert exc_empty.value.code == "invalid_observations"

    # A bad term port is located precisely.
    raw_port = copy.deepcopy(raw)
    raw_port["observations"]["targets"][0]["terms"][0]["port"] = "in"
    with pytest.raises(NetworkRunError) as exc_port:
        prepare_run(parse_design(raw_port), None)
    assert exc_port.value.code == "invalid_observations"
    assert exc_port.value.diagnostics[0]["path"] == "observations.targets[0].terms[0].port"


def test_sample_heterodyne_keeps_complex() -> None:
    hetero = Network(
        instances=(coherent_source("c", 0.3 - 0.2j), heterodyne("he")),
        connections=(Connection(("c", "out"), ("he", "in")),),
        name="hetero",
    )
    raw = _network_to_raw(
        hetero,
        run_defaults={
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 2,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 3,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    prepared = prepare_run(parse_design(raw), None)
    updates = _run_all(prepared)
    records = [record for u in updates if u.event == "slot" for record in u.records]
    assert len(records) == 2
    for record in records:
        assert record["instance"] == "he" and record["op"] == "heterodyne"
        assert set(record["value"]) == {"re", "im"}
        assert math.isfinite(record["value"]["re"])
        assert math.isfinite(record["value"]["im"])
        assert record["value"]["re"] != 0 or record["value"]["im"] != 0
    json.dumps(updates[1].records, allow_nan=False)


def test_budget_preflight_before_allocation_and_suggestion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("state allocation must not happen in prepare_run")

    monkeypatch.setattr(network_run, "initialize", _boom)
    monkeypatch.setattr(network_run, "initialize_moments", _boom)
    raw = _sample_design()
    design = parse_design(raw)

    with pytest.raises(NetworkRunError) as exc:
        prepare_run(design, {"budget_bytes": 1})
    err = exc.value
    assert err.code == "budget_exceeded"
    assert err.diagnostics[0]["code"] == "budget_exceeded"
    assert set(err.diagnostics[0]) == {
        "code",
        "message",
        "instance",
        "port",
        "connection_id",
        "path",
        "slot_range",
    }
    assert "缩短" in err.suggestion and "减少" in err.suggestion and "提高" in err.suggestion
    assert err.details["budget_bytes"] == 1
    assert err.details["required_bytes"] > err.details["estimate"]["estimated_peak_bytes"]

    # A budget equal to the kernel estimate still fails because the adapter
    # reserves room for saved results and response copies.
    baseline = prepare_run(design, {"budget_bytes": BIG_BUDGET})
    estimate = baseline.setting_runs[0].estimate
    exact = estimate["estimated_peak_bytes"]
    with pytest.raises(NetworkRunError) as exc2:
        prepare_run(design, {"budget_bytes": exact})
    assert exc2.value.code == "budget_exceeded"
    assert exc2.value.details["required_bytes"] > exact
    # The stated required budget is accepted.
    accepted = prepare_run(
        design, {"budget_bytes": exc2.value.details["required_bytes"]}
    )
    assert accepted.setting_runs[0].config.budget_bytes == exc2.value.details["required_bytes"]


def test_scale_check_is_constant_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("slot-looping budget estimator must not run")

    monkeypatch.setattr(network_run, "enforce_stream_budget", _boom)
    monkeypatch.setattr(network_run, "estimate_stream_memory", _boom)
    design = parse_design(_sample_design())

    # Huge slot counts are rejected before any slot-looping estimator runs.
    with pytest.raises(NetworkRunError) as exc:
        prepare_run(design, {"acquisition_slots": 10**9})
    assert exc.value.code == "scale_limit"
    assert exc.value.diagnostics[0]["path"] in {
        "settings.acquisition_slots",
        "settings.warmup_slots",
    }

    # Huge real delays are also a constant-cost rejection.
    huge_delay = Network(
        instances=(
            coherent_source("src", 0.5),
            beamsplitter("bs", -math.pi / 4, 0.0),
            homodyne("hd", 0.0),
            delay("dly", 10**9),
        ),
        connections=(
            Connection(("src", "out"), ("bs", "in0")),
            Connection(("bs", "out0"), ("hd", "in")),
            Connection(("bs", "out1"), ("dly", "in")),
            Connection(("dly", "out"), ("bs", "in1")),
        ),
        name="huge_delay",
    )
    raw = _network_to_raw(huge_delay)
    with pytest.raises(NetworkRunError) as exc_delay:
        prepare_run(parse_design(raw), None)
    assert exc_delay.value.code == "scale_limit"
    assert exc_delay.value.diagnostics[0]["instance"] == "dly"


def test_incomplete_and_not_started_windows_have_null_values() -> None:
    base = _network_to_raw(
        _small_network(),
        design_id="window-test",
        observations={
            "targets": [
                {
                    "name": "late",
                    "unit": "raw",
                    "terms": [{"instance": "hd", "port": "out", "offset": 2, "weight": 1.0}],
                }
            ],
            "start_slot": 1,
            "xingqi": None,
        },
        run_defaults={
            "mode": "theory",
            "warmup_slots": 0,
            "acquisition_slots": 1,
            "history": "bounded",
            "budget_bytes": BIG_BUDGET,
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    # Total 1 slot: slot 1 never begins.
    updates = _run_all(prepare_run(parse_design(base), None))
    results = _results_by_query(updates)["observations"]
    assert len(results) == 1
    not_started = results[0]
    assert not_started["valid"] is False
    assert not_started["reason"] == "not_started"
    assert not_started["start_slot"] == 1 and not_started["end_slot"] == 4
    assert not_started["mean"] is None and not_started["covariance"] is None
    json.dumps(updates[0].records, allow_nan=False)

    # Total 3 slots (0,1,2): the window starts at slot 1 but needs slot 3.
    incomplete = _run_all(
        prepare_run(parse_design(base), {"warmup_slots": 2, "acquisition_slots": 1})
    )
    results2 = _results_by_query(incomplete)["observations"]
    assert len(results2) == 1
    pending = results2[0]
    assert pending["valid"] is False
    assert pending["reason"] == "incomplete"
    assert pending["start_slot"] == 1 and pending["end_slot"] == 4
    assert pending["mean"] is None and pending["covariance"] is None
    finalized = [u for u in incomplete if u.event == "finalized"]
    assert len(finalized) == 1
    assert finalized[0].moment_results == (pending,)
    json.dumps([dict(u.moment_results and u.moment_results[0]) for u in finalized], allow_nan=False)


def test_xingqi_custom_ids_follow_edited_graph() -> None:
    rename = {
        "HD_A": "det_alpha",
        "HD_B": "det_beta",
        "HD_C": "det_gamma",
        "HD_D": "det_delta",
    }
    raw = _xingqi_raw("baseline", rename=rename)
    design = parse_design(raw)
    before = json.dumps(raw, sort_keys=True)
    prepared = prepare_run(design, None)
    after = json.dumps(raw, sort_keys=True)
    assert before == after  # prepare never rewrites the source document
    assert [s.name for s in prepared.setting_runs] == ["x", "p"]
    assert prepared.mode == "theory"
    assert prepared.xingqi is not None
    assert prepared.xingqi["roles"] == {
        "A": "det_alpha",
        "B": "det_beta",
        "C": "det_gamma",
        "D": "det_delta",
    }
    assert prepared.xingqi["readout_offset"] == 128
    assert prepared.xingqi["vacuum_norm"] == 2.0
    assert prepared.xingqi["nullifier_order"] == [
        "delta_p_1",
        "delta_x_1",
        "delta_p_2",
        "delta_x_2",
    ]
    assert prepared.xingqi["weights_standard"] is True
    setting_x, setting_p = prepared.setting_runs
    assert setting_x.plan_version != setting_p.plan_version
    assert setting_x.config_version != setting_p.config_version
    assert setting_x.query_version != setting_p.query_version
    assert setting_x.queries and setting_p.queries
    # Effective design copies hold the measurement angles; the original stays 0.
    for instance in setting_x.design.instances:
        if instance["id"] in rename.values():
            assert instance["params"]["phi"] == 0.0
    for instance in setting_p.design.instances:
        if instance["id"] in rename.values():
            assert instance["params"]["phi"] == pytest.approx(math.pi / 2.0)
    for instance in design.instances:
        if instance["id"] in rename.values():
            assert instance["params"]["phi"] == 0.0

    updates = _run_all(prepared)
    # Both settings start cold (slot 0 first) and run 257 slots separately.
    slot_updates = [u for u in updates if u.event == "slot"]
    assert len(slot_updates) == 2 * 257
    x_slots = [u for u in slot_updates if u.setting == "x"]
    p_slots = [u for u in slot_updates if u.setting == "p"]
    assert [x_slots[0].slot, p_slots[0].slot] == [0, 0]
    assert [x_slots[-1].last_slot, p_slots[-1].last_slot] == [256, 256]
    assert x_slots[-1].completed_slots == 257 and p_slots[-1].completed_slots == 257
    assert x_slots[-1].total_slots == 257 and p_slots[-1].total_slots == 257

    fixture = _case("baseline")["expected"]
    reference_block = _independent_covariance("baseline")
    db: dict[str, float] = {}
    blocks: dict[str, np.ndarray] = {}
    for quadrature, setting_update_list, setting in (
        ("x", x_slots, setting_x),
        ("p", p_slots, setting_p),
    ):
        results = _results_by_query(setting_update_list)
        null_name = f"xingqi_{quadrature}_nullifiers"
        out_name = f"xingqi_{quadrature}_outputs"
        assert set(results) == {null_name, out_name}
        assert len(results[null_name]) == 1 and len(results[out_name]) == 1
        compact = results[null_name][0]
        out = results[out_name][0]
        assert compact["valid"] is True and out["valid"] is True
        assert compact["start_slot"] == out["start_slot"] == 128
        assert compact["end_slot"] == out["end_slot"] == 257
        assert compact["target_names"] == [
            f"delta_{quadrature}_1",
            f"delta_{quadrature}_2",
        ]
        assert out["target_names"] == [
            "A_0",
            "B_0",
            "C_0",
            "D_0",
            "A_1",
            "B_1",
            "C_128",
            "D_128",
        ]
        # Every query term refers to the bound custom homodyne ids.
        for query in setting.queries:
            for target in query.targets:
                assert {term.instance for term in target.terms} <= set(rename.values())
        cov = np.asarray(out["covariance"], dtype=float)
        block = (
            reference_block[:8, :8]
            if quadrature == "x"
            else reference_block[8:, 8:]
        )
        np.testing.assert_allclose(cov, block, atol=1e-10, rtol=0)
        blocks[quadrature] = cov
        weights = _nullifier_weights(quadrature)
        projected = np.einsum("bi,ij,bj->b", weights, cov, weights)
        compact_cov = np.asarray(compact["covariance"], dtype=float)
        np.testing.assert_allclose(np.diag(compact_cov), projected, atol=1e-10, rtol=0)
        for name, variance in zip(compact["target_names"], np.diag(compact_cov), strict=True):
            db[name] = xingqi_nullifier_db(float(variance))

    ordered = [db["delta_p_1"], db["delta_x_1"], db["delta_p_2"], db["delta_x_2"]]
    np.testing.assert_allclose(
        ordered, fixture["nullifier_db"], atol=1e-10, rtol=0
    )
    assert blocks["x"][0, 0] == pytest.approx(fixture["port_var_x"]["A_0"], abs=1e-10, rel=0)
    assert blocks["x"][1, 1] == pytest.approx(fixture["port_var_x"]["B_0"], abs=1e-10, rel=0)


def test_xingqi_rejects_missing_duplicate_and_control_role() -> None:
    raw = _xingqi_raw("baseline")
    missing = copy.deepcopy(raw)
    missing["observations"]["xingqi"]["roles"]["C"] = None
    with pytest.raises(NetworkRunError) as exc:
        prepare_run(parse_design(missing), None)
    assert exc.value.code == "xingqi_binding"
    assert exc.value.diagnostics[0]["path"] == "observations.xingqi.roles.C"

    duplicate = copy.deepcopy(raw)
    role_a = duplicate["observations"]["xingqi"]["roles"]["A"]
    duplicate["observations"]["xingqi"]["roles"]["D"] = role_a
    with pytest.raises(NetworkRunError) as exc_dup:
        prepare_run(parse_design(duplicate), None)
    assert exc_dup.value.code == "xingqi_binding"
    assert "D" in exc_dup.value.diagnostics[0]["path"]

    wrong_kind = copy.deepcopy(raw)
    wrong_kind["observations"]["xingqi"]["roles"]["A"] = "BS1"
    with pytest.raises(NetworkRunError) as exc_kind:
        prepare_run(parse_design(wrong_kind), None)
    assert exc_kind.value.code == "xingqi_binding"
    assert exc_kind.value.diagnostics[0]["instance"] == "BS1"

    control = copy.deepcopy(raw)
    for inst in control["network"]["instances"]:
        if inst["id"] == "HD_A":
            inst["params"]["phi"] = {
                "$readout": {
                    "instance": "HD_B",
                    "port": "out",
                    "gain": 1.0,
                    "offset": 0.0,
                    "visible_after": 0,
                    "control_delay": 0,
                    "initial": 0.0,
                }
            }
    with pytest.raises(NetworkRunError) as exc_control:
        prepare_run(parse_design(control), None)
    assert exc_control.value.code == "xingqi_binding"
    assert exc_control.value.diagnostics[0]["instance"] == "HD_A"


def test_xingqi_long_delay_and_tap_swap_follow_edited_graph() -> None:
    rename = {
        "HD_A": "m_a",
        "HD_B": "m_b",
        "HD_C": "m_c",
        "HD_D": "m_d",
    }

    def _run_case(
        raw_doc: dict[str, Any],
    ) -> tuple[list[float], dict[str, list[float]], np.ndarray]:
        prepared = prepare_run(parse_design(raw_doc), None)
        updates = _run_all(prepared)
        results = _results_by_query(updates)
        db_axis: dict[str, float] = {}
        for quadrature in ("x", "p"):
            compact = results[f"xingqi_{quadrature}_nullifiers"][0]
            assert compact["valid"] is True
            for name, variance in zip(
                compact["target_names"],
                np.diag(np.asarray(compact["covariance"], dtype=float)),
                strict=True,
            ):
                db_axis[name] = xingqi_nullifier_db(float(variance))
        ordered = [
            db_axis["delta_p_1"],
            db_axis["delta_x_1"],
            db_axis["delta_p_2"],
            db_axis["delta_x_2"],
        ]
        out_x = results["xingqi_x_outputs"][0]
        cov_x = np.asarray(out_x["covariance"], dtype=float)
        assert cov_x.shape == (8, 8)
        return ordered, db_axis, cov_x

    # delay_127: only the physical long delay changes, readout offset stays 128.
    raw_delay = _xingqi_raw("baseline", rename=rename)
    for inst in raw_delay["network"]["instances"]:
        if inst["id"] == "DELAY_long":
            inst["params"]["d"] = 127
    ordered_delay, _, _ = _run_case(raw_delay)
    np.testing.assert_allclose(
        ordered_delay, _case("delay_127")["expected"]["nullifier_db"], atol=1e-10, rtol=0
    )
    assert ordered_delay[1] == pytest.approx(-3.3499404847040735, abs=1e-10, rel=0)

    # Swap the A and B output tap losses: nullifiers stay baseline while A/B
    # output variances swap.
    raw_case = _xingqi_raw("tap_a_to_b", rename=rename)
    ordered_swap, _, cov_swap_x = _run_case(raw_case)
    np.testing.assert_allclose(
        ordered_swap, _case("baseline")["expected"]["nullifier_db"], atol=1e-10, rtol=0
    )
    expected = _case("tap_a_to_b")["expected"]
    assert cov_swap_x[0, 0] == pytest.approx(
        expected["port_var_x"]["A_0"], abs=1e-10, rel=0
    )
    assert cov_swap_x[1, 1] == pytest.approx(
        expected["port_var_x"]["B_0"], abs=1e-10, rel=0
    )


def test_full_history_retained_query_keeps_xxpp_ordering() -> None:
    raw = _network_to_raw(
        six_path_network(),
        design_id="six-xxpp",
        run_defaults={
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 2,
            "history": "full",
            "budget_bytes": BIG_BUDGET,
            "seed": 2,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    updates = _run_all(prepare_run(parse_design(raw), None))
    last = [u for u in updates if u.event == "slot"][-1]
    retained = last.retained
    keys = retained["mode_keys"]
    assert keys == sorted(keys)
    assert retained["output_keys"]
    cov = np.asarray(retained["covariance"], dtype=float)
    mean = np.asarray(retained["mean"], dtype=float)
    k = len(keys)
    assert cov.shape == (2 * k, 2 * k) and mean.shape == (2 * k,)
    # xxpp: the first k entries are x and the last k entries are p; the
    # covariance is symmetric with positive variances on the diagonal.
    np.testing.assert_allclose(cov, cov.T, atol=1e-14, rtol=0)
    assert np.all(np.diag(cov) > 0)

def test_full_history_keep_reserve_scales_with_slots_and_rejects_over_budget() -> None:
    def _full_raw(acquisition: int) -> dict[str, Any]:
        return _network_to_raw(
            six_path_network(),
            design_id="six-reserve",
            run_defaults={
                "mode": "sample",
                "warmup_slots": 0,
                "acquisition_slots": acquisition,
                "history": "full",
                "budget_bytes": BIG_BUDGET,
                "seed": 11,
                "repeat": 0,
                "gate_impl": "local",
                "check_policy": "slot",
                "quadratures": ["x"],
            },
        )

    # Sample without keep keeps the original reserve arithmetic.
    sample = prepare_run(parse_design(_sample_design()), {"budget_bytes": BIG_BUDGET})
    assert sample.setting_runs[0].app_reserve_bytes == 2 * (8 * 1 * 160) + 4096

    eight = prepare_run(parse_design(_full_raw(8)), None)
    expected_retained_8 = sum(
        8 * (2 * (2 * t)) ** 2 + 16 * (2 * t) + 128 * (2 * t)
        for t in range(1, 9)
    )
    assert eight.setting_runs[0].app_reserve_bytes == (
        2 * (8 * 2 * 160 + expected_retained_8) + 4096
    )

    with pytest.raises(NetworkRunError) as exc:
        prepare_run(parse_design(_full_raw(120)), None)
    assert exc.value.code == "budget_exceeded"
    expected_retained_120 = sum(
        8 * (2 * (2 * t)) ** 2 + 16 * (2 * t) + 128 * (2 * t)
        for t in range(1, 121)
    )
    assert exc.value.details["app_reserve_bytes"] == (
        2 * (120 * 2 * 160 + expected_retained_120) + 4096
    )
    assert exc.value.details["app_reserve_bytes"] > BIG_BUDGET


def test_static_stored_item_limit_rejects_in_prepare_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(network_run, "MAX_STORED_ITEMS", 5)
    with pytest.raises(NetworkRunError) as exc:
        prepare_run(parse_design(_sample_design()), {"budget_bytes": BIG_BUDGET})
    assert exc.value.code == "scale_limit"
    assert exc.value.details["stored_items"] == 8
    assert exc.value.details["limit"] == 5


def test_xingqi_weights_standard_checks_terms_and_coefficients() -> None:
    raw = _xingqi_raw("baseline")
    standard = xingqi_nullifier_targets("x", readout_offset=128)[0]
    terms = [
        {
            "instance": term.instance,
            "port": "out",
            "offset": term.offset,
            "weight": term.weight,
        }
        for term in standard.terms
    ]
    raw["observations"]["targets"] = [
        {"name": "delta_x_1", "unit": "raw", "terms": terms}
    ]
    assert prepare_run(parse_design(raw), None).xingqi["weights_standard"] is True

    scaled = copy.deepcopy(raw)
    scaled["observations"]["targets"][0]["terms"][0]["weight"] *= 2.0
    assert prepare_run(parse_design(scaled), None).xingqi["weights_standard"] is False

    partial = copy.deepcopy(raw)
    partial["observations"]["targets"][0]["terms"] = terms[:1]
    assert prepare_run(parse_design(partial), None).xingqi["weights_standard"] is False


def test_xingqi_general_targets_axis_dependence_and_dedup() -> None:
    def _short_raw(targets: list[dict[str, Any]]) -> dict[str, Any]:
        raw = _xingqi_raw("baseline")
        for inst in raw["network"]["instances"]:
            if inst["id"] in {"DELAY_long", "DELAY_short"}:
                inst["params"]["d"] = 1
        raw["observations"]["xingqi"]["readout_offset"] = 1
        raw["observations"]["targets"] = targets
        raw["run_defaults"]["warmup_slots"] = 1
        raw["run_defaults"]["acquisition_slots"] = 3
        return raw

    bound_target = [{
        "name": "obs_bound",
        "unit": "raw",
        "terms": [{"instance": "HD_A", "port": "out", "offset": 0, "weight": 1.0}],
    }]
    dependent = prepare_run(parse_design(_short_raw(bound_target)), None)
    dep_names = {
        run.name: [query.name for query in run.queries]
        for run in dependent.setting_runs
    }
    assert "observations" in dep_names["x"]
    assert "observations" in dep_names["p"]
    dep_results: dict[str, list[dict[str, Any]]] = {}
    for update in _run_all(dependent):
        for result in update.moment_results:
            if result["query"] == "observations":
                dep_results.setdefault(update.setting, []).append(result)
    assert set(dep_results) == {"x", "p"}
    assert all(
        len(items) == 1 and items[0]["valid"] is True
        for items in dep_results.values()
    )

    independent_raw = _short_raw([{
        "name": "obs_fixed",
        "unit": "raw",
        "terms": [{"instance": "hd_extra", "port": "out", "offset": 0, "weight": 1.0}],
    }])
    independent_raw["network"]["instances"].extend([
        {
            "id": "vac_extra", "kind": "vacuum", "version": 1,
            "basis": "discrete_orthogonal", "params": {},
        },
        {
            "id": "hd_extra", "kind": "homodyne", "version": 1,
            "basis": "discrete_orthogonal", "params": {"phi": 0.4},
        },
    ])
    independent_raw["network"]["connections"].append({
        "id": "w_extra", "source": ["vac_extra", "out"], "target": ["hd_extra", "in"],
    })
    independent = prepare_run(parse_design(independent_raw), None)
    ind_names = {
        run.name: [query.name for query in run.queries]
        for run in independent.setting_runs
    }
    assert "observations" in ind_names["x"]
    assert "observations" not in ind_names["p"]
    assert "xingqi_x_nullifiers" in ind_names["x"]
    assert "xingqi_p_nullifiers" in ind_names["p"]
    ind_settings = {
        update.setting
        for update in _run_all(independent)
        for result in update.moment_results
        if result["query"] == "observations"
    }
    assert ind_settings == {"x"}
