"""Fifth-round independent review regressions (V1-V2) for CVSim P9.

Uses the real public start={"processes": ...} entry with no new engineering.lo
schema fields, reusing _ar1_lo_processes / _fixed_lo_processes from
tests/test_lab_reference_interference.py.
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import advance, open_session, pause_session
from cvsim.lab.experiment_store import ExperimentStore
from tests.test_lab_p9_subslot import _two_branch_subslot_project
from tests.test_lab_reference_interference import _ar1_lo_processes, _fixed_lo_processes


def _ar1_lo1_process(*, seed: int = 42) -> dict[str, Any]:
    p = copy.deepcopy(_ar1_lo_processes(seed=seed))
    p["bindings"][0]["instance"] = "lo1"
    return p


def _fixed_lo1_process(value: float = 0.5) -> dict[str, Any]:
    p = copy.deepcopy(_fixed_lo_processes(value))
    p["bindings"][0]["instance"] = "lo1"
    return p


def test_v1_ar1_lo_drift_marks_posterior_unavailable_not_available() -> None:
    """Real AR(1) LO phase drift via start.processes must return posterior_unavailable."""
    doc = _two_branch_subslot_project(slots=4, seed=7)
    p = _ar1_lo1_process(seed=42)
    run = prepare_engineering_run(doc, start={"processes": p})
    s = open_session(run)

    seen_cutoffs: dict[int, dict[str, Any]] = {}
    while s.completed_slots < 2:
        tr = advance(s, unit="event")
        t_ns = round(float(tr.session.engineering_state.state.time_s) * 1e9)
        if tr.engineering and tr.engineering.get("visible") is not None and t_ns in (10, 40, 50):
            seen_cutoffs[t_ns] = dict(tr.engineering["visible"])
        s = tr.session

    assert {10, 40, 50}.issubset(seen_cutoffs.keys()), f"Missing cutoffs: {sorted(seen_cutoffs)}"
    for t_ns in (10, 40, 50):
        vis = seen_cutoffs[t_ns]
        assert vis["status"] == "posterior_unavailable", f"t={t_ns}ns wrongly {vis['status']}"
        assert vis["mean"] is None
        assert vis["covariance"] is None
        assert "phase drift" in str(vis["reason"]).lower()
        # Must not leak the hidden AR(1) phase realization (-0.10861194931608857 rad).
        blob = json.dumps(vis, default=str)
        assert "0.108611949" not in blob

    # Remaining slots stay unavailable as well.
    while s.completed_slots < 4:
        tr = advance(s, unit="slot")
        assert tr.engineering["visible"]["status"] == "posterior_unavailable"
        assert tr.engineering["visible"]["mean"] is None
        s = tr.session


def test_v1_fixed_lo_phase_and_unrelated_process_remain_available() -> None:
    """Known fixed 0.5 rad process and unrelated process must keep posterior available."""
    doc = _two_branch_subslot_project(slots=4, seed=7)

    # 1) Fixed deterministic 0.5 rad LO phase process.
    run_fx = prepare_engineering_run(doc, start={"processes": _fixed_lo1_process(0.5)})
    s_fx = open_session(run_fx)
    for _ in range(4):
        tr = advance(s_fx, unit="slot")
        vis = tr.engineering["visible"]
        assert vis["status"] == "available", f"Fixed LO phase falsely disabled: {vis}"
        assert vis["mean"] is not None and vis["covariance"] is not None
        s_fx = tr.session

    # 2) Unrelated AR(1) process bound to another unused instance.
    p_unrel = _ar1_lo1_process(seed=42)
    p_unrel["bindings"][0]["instance"] = "unused_lo"
    run_unrel = prepare_engineering_run(doc, start={"processes": p_unrel})
    run_base = prepare_engineering_run(doc)
    s_u = open_session(run_unrel)
    s_b = open_session(run_base)
    for _ in range(2):
        tu = advance(s_u, unit="slot")
        tb = advance(s_b, unit="slot")
        assert tu.engineering["visible"]["status"] == "available"
        assert np.allclose(tu.engineering["visible"]["mean"], tb.engineering["visible"]["mean"])
        s_u = tu.session
        s_b = tb.session

    # 3) Zero-sigma / zero-initial_std AR(1) is deterministic -> remains available.
    p_det = _ar1_lo1_process(seed=42)
    p_det["processes"][0]["sigma"] = 0.0
    p_det["processes"][0]["initial_std"] = 0.0
    run_det = prepare_engineering_run(doc, start={"processes": p_det})
    tr_det = advance(open_session(run_det), unit="slot")
    assert tr_det.engineering["visible"]["status"] == "available"


@pytest.mark.parametrize("stop_mode", ["slot", "mid_slot_deliver"])
def test_v2_hidden_drift_sqlite_resume_and_cached_slot(tmp_path: Path, stop_mode: str) -> None:
    """SQLite close/reopen preserves unavailable posterior, waveforms, controls & cached_slot."""
    doc = _two_branch_subslot_project(slots=4, seed=7)
    run = prepare_engineering_run(doc, start={"processes": _ar1_lo1_process(seed=42)})

    # Uninterrupted reference across 3 slots.
    s_ref = open_session(run)
    ref_trs = []
    for _ in range(3):
        tr = advance(s_ref, unit="slot")
        ref_trs.append(tr)
        s_ref = tr.session
    assert s_ref.run_state.process_state is not None
    assert s_ref.run_state.process_state.cached_slot == 2

    db = tmp_path / f"v2_drift_{stop_mode}.db"
    st = ExperimentStore(db)
    st.create_experiment("v2_exp", run, engineering_run=run)
    bid = "v2_exp/main"

    def _commit(store: ExperimentStore, tr_obj: Any) -> None:
        br = store.get_branch(bid, "v2_exp")
        store.commit(
            {
                "experiment_id": "v2_exp",
                "branch_id": bid,
                "commit_id": br["commit_id"],
                "version": br["version"],
            },
            tr_obj,
        )

    s = open_session(run)
    got_wfs: dict[tuple[int, str], np.ndarray] = {}
    if stop_mode == "slot":
        tr0 = advance(s, unit="slot")
        _commit(st, tr0)
        assert tr0.session.run_state.process_state.cached_slot == 0
        for w in tr0.engineering["waveforms"]:
            got_wfs[(0, w["channel"])] = np.asarray(w["samples"]["reconstructed_v"], dtype=float)
        paused = pause_session(tr0.session)
        _commit(st, paused)
    else:
        while s.completed_slots < 1:
            tr_ev = advance(s, unit="event")
            _commit(st, tr_ev)
            s = tr_ev.session
            if tr_ev.engineering and tr_ev.engineering.get("delivered_windows"):
                assert tr_ev.engineering["visible"]["status"] == "posterior_unavailable"
                assert s.run_state.process_state.cached_slot == 0
                break
        paused = pause_session(s)
        _commit(st, paused)
    st.close()

    st2 = ExperimentStore(db)
    s_res = st2.load_committed(bid)
    assert s_res.run_state.process_state is not None
    assert s_res.run_state.process_state.cached_slot == 0
    if s_res.phase == "paused":
        from cvsim.lab.experiment_session import resume_session

        s_res = resume_session(s_res).session
    while s_res.completed_slots < 3:
        tr = advance(s_res, unit="slot")
        sl = tr.session.completed_slots - 1
        assert tr.engineering["visible"]["status"] == "posterior_unavailable"
        assert tr.engineering["visible"]["mean"] is None
        assert tr.engineering["visible"]["covariance"] is None
        assert tr.session.run_state.process_state.cached_slot == sl
        for w in tr.engineering["waveforms"]:
            got_wfs[(sl, w["channel"])] = np.asarray(w["samples"]["reconstructed_v"], dtype=float)
        s_res = tr.session
    st2.close()

    for sl, tr_ref in enumerate(ref_trs):
        for w in tr_ref.engineering["waveforms"]:
            key = (sl, w["channel"])
            assert np.allclose(
                got_wfs[key],
                np.asarray(w["samples"]["reconstructed_v"], dtype=float),
                atol=1e-13,
            )


def test_v2_hidden_drift_api_and_export_consistency(tmp_path: Path) -> None:
    """Real FastAPI detail API and JSON export agree on hidden drift unavailability."""
    from fastapi.testclient import TestClient

    from cvsim.lab import server
    from cvsim.lab.experiment_commands import configure_default_service, reset_default_service

    doc = _two_branch_subslot_project(slots=2, seed=7)
    db = tmp_path / "v2_api.db"
    st = ExperimentStore(db)
    configure_default_service(store=st)
    try:
        client = TestClient(server.app)
        resp = client.post(
            "/network/experiments",
            json={
                "experiment_id": "v2-api-drift",
                "project": doc["project"],
                "engineering": doc["engineering"],
                "signal_graph": doc["signal_graph"],
                "start": {"processes": _ar1_lo1_process(seed=42)},
            },
        )
        assert resp.status_code in (200, 201), resp.text
        init_cursor = resp.json()["branches"][0]["status"]["cursor"]
        step = client.post(
            "/network/experiments/v2-api-drift/branches/main/commands",
            json={
                "op": "step_slot",
                "command_id": "v2_c1",
                "expected_commit_id": None,
                "expected_version": 0,
                "expected_cursor": init_cursor,
            },
        )
        assert step.status_code in (200, 202), step.text
        detail = client.get("/network/experiments/v2-api-drift").json()
        vis = detail["branches"][0]["status"]["engineering"]["visible"]
        assert vis["status"] == "posterior_unavailable"
        assert vis["mean"] is None
        assert vis["covariance"] is None
        assert math.isclose(float(vis["cutoff_s"]), 40e-9, abs_tol=1e-15)
        # Prior was initialized at t0=0.0 and never updated past the hidden drift slot.
        assert vis["last_available_s"] == pytest.approx(0.0, abs=1e-15)
        exp_json = client.get(
            "/network/experiments/v2-api-drift/branches/main/export?format=json"
        ).json()
        assert len(exp_json.get("rows", [])) > 0
        assert "0.108611949" not in json.dumps(exp_json)
    finally:
        reset_default_service()
        st.close()


@pytest.mark.parametrize("const_kind", ["fixed", "none", "zero"])
def test_w1_constant_process_aliases_match_fixed_and_stay_available(const_kind: str) -> None:
    """fixed, none, and zero are all deterministic constants in processes.py."""
    doc = _two_branch_subslot_project(slots=2, seed=7)
    p_ref = _fixed_lo1_process(0.0)
    p_alias = copy.deepcopy(p_ref)
    if const_kind == "fixed":
        p_alias["processes"] = [{"id": "lo_fixed", "kind": "fixed", "value": 0.0}]
    else:
        p_alias["processes"] = [{"id": "lo_fixed", "kind": const_kind}]

    run_ref = prepare_engineering_run(doc, start={"processes": p_ref})
    run_alias = prepare_engineering_run(doc, start={"processes": p_alias})
    s_ref = open_session(run_ref)
    s_alias = open_session(run_alias)
    for slot_idx in range(2):
        tr_ref = advance(s_ref, unit="slot")
        tr_alias = advance(s_alias, unit="slot")
        vis_ref = tr_ref.engineering["visible"]
        vis_alias = tr_alias.engineering["visible"]
        assert vis_alias["status"] == "available", (
            f"kind={const_kind} slot={slot_idx} falsely marked unavailable: {vis_alias}"
        )
        assert np.allclose(vis_alias["mean"], vis_ref["mean"], atol=1e-15)
        assert np.allclose(vis_alias["covariance"], vis_ref["covariance"], atol=1e-15)
        w_ref = [
            float(w["value"])
            for w in sorted(
                tr_ref.engineering["delivered_windows"], key=lambda x: str(x["channel"])
            )
        ]
        w_alias = [
            float(w["value"])
            for w in sorted(
                tr_alias.engineering["delivered_windows"], key=lambda x: str(x["channel"])
            )
        ]
        assert np.allclose(w_alias, w_ref, atol=1e-15)
        s_ref = tr_ref.session
        s_alias = tr_alias.session


@pytest.mark.parametrize(
    ("proc_def", "expected_status"),
    [
        ({"id": "lo_p", "kind": "fixed", "value": 0.5}, "available"),
        ({"id": "lo_p", "kind": "none"}, "available"),
        ({"id": "lo_p", "kind": "zero"}, "available"),
        ({"id": "lo_p", "kind": "trajectory", "trajectory": [0.0, 0.5]}, "available"),
        ({"id": "lo_p", "kind": "independent", "mean": 0.0, "sigma": 0.0}, "available"),
        ({"id": "lo_p", "kind": "independent", "mean": 0.0, "sigma": 0.2}, "posterior_unavailable"),
        ({"id": "lo_p", "kind": "ar1", "mean": 0.0, "sigma": 0.0, "a": 0.8}, "available"),
        (
            {"id": "lo_p", "kind": "ar1", "mean": 0.0, "sigma": 0.2, "a": 0.8},
            "posterior_unavailable",
        ),
    ],
)
def test_w1_all_valid_process_kinds_classified_accurately(
    proc_def: dict[str, Any], expected_status: str
) -> None:
    """Cover every legal process kind from cvsim.tdm.processes._KINDS."""
    doc = _two_branch_subslot_project(slots=2, seed=7)
    p = {
        "schema": "process_spec_v1",
        "seed": 42,
        "repeat": 0,
        "processes": [proc_def],
        "bindings": [
            {
                "instance": "lo1",
                "event_kind": "lo_source",
                "param": "phase",
                "terms": [{"process": "lo_p", "weight": 1.0}],
            }
        ],
    }
    run = prepare_engineering_run(doc, start={"processes": p})
    tr = advance(open_session(run), unit="slot")
    assert tr.engineering["visible"]["status"] == expected_status


def test_w1_unknown_drift_source_remains_conservative() -> None:
    """Unknown process id / unknown kind / unstructured drift record stay conservative."""
    from types import SimpleNamespace

    from cvsim.lab.engineering_subslot import _is_hidden_random_lo_drift

    ps_unknown_kind = SimpleNamespace(spec={"processes": [{"id": "x", "kind": "mystery"}]})
    assert _is_hidden_random_lo_drift(
        [{"terms": [{"process": "x", "weight": 1.0}]}], ps_unknown_kind
    )
    assert _is_hidden_random_lo_drift(
        [{"terms": [{"process": "missing", "weight": 1.0}]}], ps_unknown_kind
    )
    assert _is_hidden_random_lo_drift([{"source_id": "static_unstructured"}], None)
    assert _is_hidden_random_lo_drift(["opaque_entry"], None)
    # Zero weight binding must NOT be flagged even for an unknown/random process.
    assert not _is_hidden_random_lo_drift(
        [{"terms": [{"process": "x", "weight": 0.0}]}], ps_unknown_kind
    )
