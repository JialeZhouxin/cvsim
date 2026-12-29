"""Third-round independent review regressions (T1-T3) for CVSim P9.

All tests exercise the real Lab session path:
    prepare_engineering_run -> open_session -> advance
"""

from __future__ import annotations

import json
import math
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import advance, open_session
from tests.p9_reference import dense_gaussian_condition
from tests.test_lab_p9_subslot import _two_branch_subslot_project

PERIOD = 40e-9


def _collect_events_by_kind(trs: list[Any], kind: str) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for tr in trs:
        eng = tr.engineering or {}
        sched = eng.get("subslot_schedule") or {}
        for ev in sched.get("ordered_events") or []:
            eid = str(ev.get("event_id", ""))
            if ev.get("kind") == kind and eid not in seen_ids:
                seen_ids.add(eid)
                out.append(dict(ev))
    return out


def _collect_slot_emitted_raw(trs: list[Any], kind: str) -> list[tuple[int, dict[str, Any]]]:
    """Return raw emitted events per transition slot to catch cross-slot duplicates."""
    out: list[tuple[int, dict[str, Any]]] = []
    for tr in trs:
        eng = tr.engineering or {}
        sched = eng.get("subslot_schedule") or {}
        slot_idx = int((eng.get("summary") or {}).get("slot", -1))
        for ev in sched.get("ordered_events") or []:
            if ev.get("kind") == kind:
                out.append((slot_idx, dict(ev)))
    return out


def test_t1_10ns_delivery_does_not_leak_future_computed_value() -> None:
    """At 10 ns delivery, subslot_control_deferred must NOT leak 13 ns computed value."""
    doc = _two_branch_subslot_project(
        driver_delay_s=32e-9,
        compute_delay_s=3e-9,
        chain_delivery_s=2e-9,
        slots=5,
        seed=7,
    )
    run = prepare_engineering_run(doc)
    s = open_session(run)
    for _ in range(20):
        tr = advance(s, unit="event")
        eng = tr.engineering or {}
        t_now = float(tr.session.engineering_state.state.time_s)
        if t_now < 13e-9 - 1e-15:
            blob = json.dumps(eng.get("window_controls") or [], default=str)
            assert "0.699778871839" not in blob, (
                f"Future 13 ns computed control value leaked at t={t_now}: {blob}"
            )
            for c in eng.get("window_controls") or []:
                if c.get("kind") == "subslot_control_deferred":
                    assert c.get("value") is None, (
                        f"Deferred control leaked value before compute_s: {c}"
                    )
        else:
            break
        s = tr.session


def test_t1_driver_delay_27ns_boundary_40ns_applies_in_slot1() -> None:
    """driver_delay_s=27 ns gives effective_s=40 ns: must stay pending in slot 0, apply slot 1."""
    doc = _two_branch_subslot_project(
        driver_delay_s=27e-9,
        compute_delay_s=3e-9,
        chain_delivery_s=2e-9,
        slots=5,
        seed=7,
    )
    run = prepare_engineering_run(doc)

    for mode in ("slot", "event"):
        s = open_session(run)
        slot0_trs: list[Any] = []
        while s.completed_slots < 1:
            tr = advance(s, unit=mode)
            slot0_trs.append(tr)
            s = tr.session
        slot0_applied = [
            c
            for tr in slot0_trs
            for c in (tr.engineering or {}).get("window_controls") or []
            if c.get("kind") == "subslot_control_applied"
            and math.isclose(float(c.get("effective_s", -1.0)), 40e-9, abs_tol=1e-15)
        ]
        assert slot0_applied == [], (
            f"mode={mode}: 40 ns control wrongly applied in slot 0: {slot0_applied}"
        )
        # Must remain pending across the boundary into slot 1.
        pending = s.engineering_state.subslot_state.get("pending_controls") or []
        assert any(
            math.isclose(float(c.get("effective_s", -1.0)), 40e-9, abs_tol=1e-15) for c in pending
        ), f"mode={mode}: 40 ns control missing from pending_controls after slot 0"

        slot1_trs: list[Any] = []
        while s.completed_slots < 2:
            tr = advance(s, unit=mode)
            slot1_trs.append(tr)
            s = tr.session
        slot1_applied = [
            c
            for tr in slot1_trs
            for c in (tr.engineering or {}).get("window_controls") or []
            if c.get("kind") == "subslot_control_applied"
            and math.isclose(float(c.get("effective_s", -1.0)), 40e-9, abs_tol=1e-15)
        ]
        assert len(slot1_applied) == 1, (
            f"mode={mode}: expected exactly 1 apply in slot 1, got {slot1_applied}"
        )
        assert int(slot1_applied[0]["applied_slot"]) == 1


def test_t1_driver_delay_32ns_compute_13ns_runs_exactly_once_across_slots() -> None:
    """driver_delay_s=32 ns: 13 ns compute runs once in slot 0, NEVER repeated in slot 1."""
    doc = _two_branch_subslot_project(
        driver_delay_s=32e-9,
        compute_delay_s=3e-9,
        chain_delivery_s=2e-9,
        slots=5,
        seed=7,
    )
    run = prepare_engineering_run(doc)
    s = open_session(run)
    slot0_close = advance(s, unit="slot")
    slot1_close = advance(slot0_close.session, unit="slot")

    s0_cmps = [
        ev
        for ev in (slot0_close.engineering["subslot_schedule"]["ordered_events"])
        if ev.get("kind") == "compute" and math.isclose(float(ev["time_s"]), 13e-9, abs_tol=1e-15)
    ]
    s1_cmps_13 = [
        ev
        for ev in (slot1_close.engineering["subslot_schedule"]["ordered_events"])
        if ev.get("kind") == "compute" and math.isclose(float(ev["time_s"]), 13e-9, abs_tol=1e-15)
    ]
    assert len(s0_cmps) == 1
    assert s1_cmps_13 == [], f"13 ns compute repeated in slot 1: {s1_cmps_13}"

    # Verify drive at 45 ns occurred exactly once in slot 1.
    s0_drv = [
        ev
        for ev in (slot0_close.engineering["subslot_schedule"]["ordered_events"])
        if ev.get("kind") == "drive" and math.isclose(float(ev["time_s"]), 45e-9, abs_tol=1e-15)
    ]
    s1_drv = [
        ev
        for ev in (slot1_close.engineering["subslot_schedule"]["ordered_events"])
        if ev.get("kind") == "drive" and math.isclose(float(ev["time_s"]), 45e-9, abs_tol=1e-15)
    ]
    assert s0_drv == []
    assert len(s1_drv) == 1


def test_t2_max_segments_enforced_before_commit() -> None:
    """engineering.subslot={enabled:True, max_segments:1} must reject cutting into 2 segments."""
    from cvsim.lab.engineering_subslot import SubslotLabError

    doc = _two_branch_subslot_project(slots=5, seed=7)
    doc["engineering"]["subslot"] = {"enabled": True, "max_segments": 1}
    run = prepare_engineering_run(doc)

    # Whole-slot path must reject.
    with pytest.raises(SubslotLabError) as exc_slot:
        advance(open_session(run), unit="slot")
    assert exc_slot.value.code == "subslot_budget_exceeded"

    # Event path must reject before committing the second segment.
    s = open_session(run)
    with pytest.raises(SubslotLabError) as exc_ev:
        for _ in range(20):
            s = advance(s, unit="event").session
    assert exc_ev.value.code == "subslot_budget_exceeded"


def test_t2_invalid_subslot_options_rejected_and_visible_disabled() -> None:
    """Invalid types/ranges are rejected; visible_posterior=False disables posterior explicitly."""
    from cvsim.lab.engineering_subslot import SubslotLabError

    for bad_cfg in (
        {"enabled": True, "max_segments": True},
        {"enabled": True, "max_segments": 0},
        {"enabled": True, "max_events": 0},
        {"enabled": True, "retain_segments": 0},
        {"enabled": True, "visible_posterior": "yes"},
    ):
        doc = _two_branch_subslot_project(slots=2, seed=7)
        doc["engineering"]["subslot"] = bad_cfg
        with pytest.raises(SubslotLabError):
            run = prepare_engineering_run(doc)
            advance(open_session(run), unit="slot")

    # visible_posterior=False must explicitly report disabled rather than running silently.
    doc_off = _two_branch_subslot_project(slots=2, seed=7)
    doc_off["engineering"]["subslot"] = {"enabled": True, "visible_posterior": False}
    tr = advance(open_session(prepare_engineering_run(doc_off)), unit="slot")
    vis = tr.engineering["visible"]
    assert vis["status"] == "disabled"
    assert vis["mean"] is None


def test_t3_resolve_lo_phases_does_not_swallow_tdm_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """resolve_lo_phases must NOT silently fall back to phase 0 on TdmError."""
    from cvsim.lab import engineering_subslot
    from cvsim.tdm.errors import TdmError

    doc = _two_branch_subslot_project(slots=2, seed=7)
    run = prepare_engineering_run(doc)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise TdmError("forced reference error")

    monkeypatch.setattr(engineering_subslot, "propagate_reference", _boom)
    with pytest.raises(engineering_subslot.SubslotLabError) as exc:
        engineering_subslot.resolve_lo_phases(run, 0)
    assert exc.value.code == "reference_propagation_failed"


def test_t3_mid_slot_delivery_updates_real_posterior_not_placeholder() -> None:
    """At 10 ns delivery (slot 0) and 50 ns (slot 1), visible posterior must be real & exact."""
    doc = _two_branch_subslot_project(gain=0.0, offset=0.0, bandwidth_hz=5e9, slots=2, seed=7)
    run = prepare_engineering_run(doc)
    s = open_session(run)
    mid_tr = None
    while s.completed_slots < 1:
        tr = advance(s, unit="event")
        if tr.engineering and tr.engineering.get("delivered_windows"):
            mid_tr = tr
            break
        s = tr.session
    assert mid_tr is not None
    vis = mid_tr.engineering["visible"]
    assert vis is not None
    assert vis["status"] == "available", f"Expected real mid-slot posterior, got {vis}"
    assert math.isclose(float(vis["cutoff_s"]), 10e-9, abs_tol=1e-15)
    assert vis["mean"] is not None and vis["covariance"] is not None
    assert "mode:hd1:s0" in vis["active_ids"] or "tail:hd1:s0" in vis["active_ids"]

    # Independent dense reference for slot 0 prefix [0, 10) ns (only 10 samples, early [0,8)).
    n_pre = 10
    pole = math.exp(-2.0 * math.pi * 5e9 * 1e-9)
    H = np.zeros((n_pre, n_pre), dtype=float)
    for k in range(n_pre):
        for j in range(k + 1):
            H[k, j] = (1.0 - pole) * (pole ** (k - j))
    w_early = np.zeros(n_pre, dtype=float)
    w_early[:8] = 1.0 / 8.0
    mu_u1 = np.full(n_pre, math.sqrt(2.0) * 1.5, dtype=float)
    mu_u2 = np.full(n_pre, math.sqrt(2.0) * 1.2, dtype=float)
    mu_in = np.concatenate([mu_u1, mu_u2])
    # Full-slot vacuum/coherent variance per sample is 0.5 * 40 = 20.
    C_in = 20.0 * np.eye(2 * n_pre, dtype=float)
    M_y1 = np.hstack([H, np.zeros_like(H)])
    M_y2 = np.hstack([np.zeros_like(H), H])
    dlv = mid_tr.engineering["delivered_windows"]
    q_rows = []
    for aid in vis["active_ids"]:
        r_vec = np.zeros(2 * n_pre, dtype=float)
        if aid == "mode:hd1:s0":
            r_vec[:n_pre] = 1.0 / float(n_pre)
        elif aid == "mode:hd2:s0":
            r_vec[n_pre:] = 1.0 / float(n_pre)
        elif aid == "tail:hd1:s0":
            r_vec[:] = M_y1[n_pre - 1, :]
        elif aid == "tail:hd2:s0":
            r_vec[:] = M_y2[n_pre - 1, :]
        else:
            raise AssertionError(f"Unexpected active_id {aid}")
        q_rows.append(r_vec)
    obs_rows = []
    obs_vals = []
    for w in dlv:
        M_ch = M_y1 if w["channel"] == "hd1" else M_y2
        row = np.zeros(2 * n_pre, dtype=float)
        for gidx, wt in zip(w["sample_ids"], w["weights"], strict=True):
            row += float(wt) * M_ch[int(gidx), :]
        obs_rows.append(row)
        obs_vals.append(float(w["value"]))
    M_tot = np.vstack([np.stack(q_rows, axis=0), np.stack(obs_rows, axis=0)])
    nq = len(q_rows)
    ref_mu, ref_cov = dense_gaussian_condition(
        M_tot @ mu_in,
        M_tot @ C_in @ M_tot.T,
        obs_indices=list(range(nq, M_tot.shape[0])),
        obs_values=np.asarray(obs_vals, dtype=float),
    )
    assert float(np.max(np.abs(np.asarray(vis["mean"]) - ref_mu[:nq]))) < 1e-12
    assert float(np.max(np.abs(np.asarray(vis["covariance"]) - ref_cov[:nq, :nq]))) < 1e-12


def test_t3_multi_hop_zero_delay_cycle_rejected() -> None:
    """Two-branch instantaneous feedback cycle (HD1->PM2, HD2->PM1, zero delays) is rejected."""
    from cvsim.lab.engineering_subslot import SubslotLabError

    doc = _two_branch_subslot_project(
        gain=0.5,
        chain_delivery_s=0.0,
        compute_delay_s=0.0,
        driver_delay_s=0.0,
        slots=2,
        seed=7,
    )
    # Make branch 1 feed a phase modulator on branch 2, and branch 2 feed pm1 on branch 1.
    insts = doc["project"]["network"]["instances"]
    insts.append(
        {
            "id": "pm2",
            "kind": "phase",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"theta": 0.0},
        }
    )
    conns = doc["project"]["network"]["connections"]
    for c in conns:
        if c["id"] == "w0":
            c["target"] = ["pm2", "in"]
    conns.append({"id": "w3", "source": ["pm2", "out"], "target": ["hd1", "in"]})

    sg = doc["signal_graph"]
    sg["devices"].extend(
        [
            {
                "id": "lo2",
                "kind": "lo_source",
                "params": {"power_w": 1e-3, "phase": 0.0, "wavelength_m": 1.55e-6},
            },
            {
                "id": "mix2",
                "kind": "mixer_beamsplitter",
                "physical_ref": "hd2",
                "params": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
                "source": "synthetic",
                "calibration_version": "cal-v1",
                "reference_plane": "optical_input",
            },
            {
                "id": "pd2_m",
                "kind": "photodiode",
                "params": {
                    "responsivity_a_per_w": 1.0,
                    "polarity": 1,
                    "reference_plane": "pd_output",
                    "bandwidth_hz": 5e9,
                },
            },
            {
                "id": "pd2_p",
                "kind": "photodiode",
                "params": {
                    "responsivity_a_per_w": 1.0,
                    "polarity": 1,
                    "reference_plane": "pd_output",
                    "bandwidth_hz": 5e9,
                },
            },
            {"id": "diff2", "kind": "differential_amplifier", "params": {"gain": 1.0}},
            {
                "id": "integ2",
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
                "id": "ctrl2",
                "kind": "linear_controller",
                "params": {"gain": 0.5, "offset": 0.0, "computation_delay_s": 0.0},
            },
            {
                "id": "drv2",
                "kind": "phase_driver",
                "params": {"delay_s": 0.0, "hold": "event_hold"},
            },
        ]
    )
    sg["connections"].extend(
        [
            {"id": "c_lo2", "source": ["lo2", "out"], "target": ["mix2", "lo"]},
            {"id": "c_m2_m", "source": ["mix2", "diff"], "target": ["pd2_m", "in"]},
            {"id": "c_m2_p", "source": ["mix2", "sum"], "target": ["pd2_p", "in"]},
            {"id": "c_pd2_m", "source": ["pd2_m", "out"], "target": ["diff2", "minus"]},
            {"id": "c_pd2_p", "source": ["pd2_p", "out"], "target": ["diff2", "plus"]},
            {"id": "c_diff2_i", "source": ["diff2", "out"], "target": ["integ2", "in"]},
            {"id": "c_i2_c2", "source": ["integ2", "out"], "target": ["ctrl2", "in"]},
            {"id": "c_c2_d2", "source": ["ctrl2", "out"], "target": ["drv2", "in"]},
        ]
    )
    sg["bindings"].extend(
        [
            {
                "id": "b_sig2",
                "device": "mix2",
                "port": "signal",
                "physical_instance": "hd2",
                "physical_port": "in",
            },
            {
                "id": "b_pm2",
                "device": "drv2",
                "port": "out",
                "physical_instance": "pm2",
                "physical_port": "theta",
            },
        ]
    )
    # Remove duplicate legacy receiver definition for hd2 (signal_graph defines mix2).
    doc["engineering"]["receivers"].pop("hd2", None)
    # Swap targets so drv1 controls pm1 (on hd2) and drv2 controls pm2 (on hd1) -> 2-hop cycle!
    doc["engineering"]["delivery"]["latency_s"] = 0.0
    run = prepare_engineering_run(doc)
    with pytest.raises(SubslotLabError) as exc:
        advance(open_session(run), unit="slot")
    assert exc.value.code == "zero_delay_cycle"


def test_t1_cross_two_slots_delay_and_sqlite_reopen(tmp_path: Any) -> None:
    """driver_delay_s=72 ns -> effective_s=85 ns (slot 2): compute/drive each once across DB."""
    from cvsim.lab.experiment_store import ExperimentStore

    doc = _two_branch_subslot_project(
        driver_delay_s=72e-9,
        compute_delay_s=3e-9,
        chain_delivery_s=2e-9,
        slots=4,
        seed=7,
    )
    run = prepare_engineering_run(doc)
    db_path = tmp_path / "t1_cross2.db"
    st = ExperimentStore(db_path)
    st.create_experiment("t1_x2", run, engineering_run=run)
    bid = "t1_x2/main"
    s = open_session(run)
    all_cmps: list[tuple[int, dict[str, Any]]] = []
    all_drvs: list[tuple[int, dict[str, Any]]] = []

    for slot_idx in range(3):
        tr = advance(s, unit="slot")
        branch = st.get_branch(bid, "t1_x2")
        st.commit(
            {
                "experiment_id": "t1_x2",
                "branch_id": bid,
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            tr,
        )
        sched = tr.engineering["subslot_schedule"]["ordered_events"]
        all_cmps.extend((slot_idx, e) for e in sched if e.get("kind") == "compute")
        all_drvs.extend((slot_idx, e) for e in sched if e.get("kind") == "drive")
        st.close()
        st = ExperimentStore(db_path)
        s = st.load_committed(bid)

    st.close()
    cmps_13 = [
        (sl, e) for sl, e in all_cmps if math.isclose(float(e["time_s"]), 13e-9, abs_tol=1e-15)
    ]
    drvs_85 = [
        (sl, e) for sl, e in all_drvs if math.isclose(float(e["time_s"]), 85e-9, abs_tol=1e-15)
    ]
    assert [sl for sl, _ in cmps_13] == [0], f"13 ns compute duplicated or misplaced: {cmps_13}"
    assert [sl for sl, _ in drvs_85] == [2], f"85 ns drive duplicated or misplaced: {drvs_85}"


def test_t2_max_segments_same_time_multi_target_counts_one_cut() -> None:
    """Two simultaneous targets at 18 ns count as ONE cut point (allowed by max_segments=2)."""
    doc = _two_branch_subslot_project(slots=2, seed=7)
    doc["engineering"]["subslot"] = {"enabled": True, "max_segments": 2}
    # Add second phase shifter pm2 on branch 1 driven via a second controller+driver from integ1
    # (no control fan-out allowed) so both pm1 and pm2 switch at exact same 18 ns.
    doc["project"]["network"]["instances"].append(
        {
            "id": "pm2",
            "kind": "phase",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"theta": 0.0},
        }
    )
    for c in doc["project"]["network"]["connections"]:
        if c["id"] == "w0":
            c["target"] = ["pm2", "in"]
    doc["project"]["network"]["connections"].append(
        {"id": "w3", "source": ["pm2", "out"], "target": ["hd1", "in"]}
    )
    doc["signal_graph"]["devices"].extend(
        [
            {
                "id": "ctrl1b",
                "kind": "linear_controller",
                "params": {"gain": 0.25, "offset": 0.0, "computation_delay_s": 3e-9},
            },
            {
                "id": "drv1b",
                "kind": "phase_driver",
                "params": {"delay_s": 5e-9, "hold": "event_hold"},
            },
        ]
    )
    doc["signal_graph"]["connections"].extend(
        [
            {"id": "c_i1_c1b", "source": ["integ1", "out"], "target": ["ctrl1b", "in"]},
            {"id": "c_c1b_d1b", "source": ["ctrl1b", "out"], "target": ["drv1b", "in"]},
        ]
    )
    doc["signal_graph"]["bindings"].append(
        {
            "id": "b_pm2",
            "device": "drv1b",
            "port": "out",
            "physical_instance": "pm2",
            "physical_port": "theta",
        }
    )
    run = prepare_engineering_run(doc)
    tr = advance(open_session(run), unit="slot")
    assert tr.engineering["summary"]["segments"] == 2
    assert len(tr.engineering["subslot_schedule"]["segment_boundaries_s"]) == 3


def test_t3_all_event_milestones_sqlite_reopen_mixed_step(tmp_path: Any) -> None:
    """Reopen SQLite at every single event milestone of slot 0, then switch to slot step."""
    from cvsim.lab.experiment_store import ExperimentStore

    doc = _two_branch_subslot_project(slots=3, seed=7)
    run = prepare_engineering_run(doc)

    # Reference uninterrupted run across slots 0..1.
    s_ref = open_session(run)
    ref_ids: list[str] = []
    for _ in range(2):
        tr = advance(s_ref, unit="slot")
        ref_ids.extend(str(w["event_id"]) for w in tr.engineering["delivered_windows"])
        s_ref = tr.session

    # Count events in slot 0.
    s_cnt = open_session(run)
    n_ev = 0
    while s_cnt.completed_slots < 1:
        s_cnt = advance(s_cnt, unit="event").session
        n_ev += 1

    for cut in range(1, n_ev):
        db = tmp_path / f"cut_{cut}.db"
        exp = f"e{cut}"
        bid = f"{exp}/main"
        st = ExperimentStore(db)
        st.create_experiment(exp, run, engineering_run=run)
        s = open_session(run)
        got_ids: list[str] = []
        for _ in range(cut):
            tr = advance(s, unit="event")
            branch = st.get_branch(bid, exp)
            st.commit(
                {
                    "experiment_id": exp,
                    "branch_id": bid,
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                },
                tr,
            )
            got_ids.extend(str(w["event_id"]) for w in tr.engineering["delivered_windows"])
            s = tr.session
        st.close()
        st = ExperimentStore(db)
        s_res = st.load_committed(bid)
        while s_res.completed_slots < 2:
            tr = advance(s_res, unit="slot")
            got_ids.extend(str(w["event_id"]) for w in tr.engineering["delivered_windows"])
            s_res = tr.session
        st.close()
        assert got_ids == ref_ids, f"cut={cut}: got {got_ids} != ref {ref_ids}"


def test_t3_phase_drift_marks_posterior_unavailable() -> None:
    """Unit check: internal reference_field.drift_sources marks posterior_unavailable.

    Note: engineering.lo does not yet expose a phase_drift schema field for
    JSON project authoring, so this verifies the runtime guard directly.
    """
    from dataclasses import replace

    doc = _two_branch_subslot_project(slots=2, seed=7)
    run = prepare_engineering_run(doc)
    # Attach a real non-empty drift_sources tuple onto hd1's reference_field.
    ch1 = run.channels["hd1"]
    drifted_ref = replace(
        ch1.reference_field,
        drift_sources=({"source_id": "lo_drift", "kind": "ornstein_uhlenbeck"},),
    )
    run.channels["hd1"] = replace(ch1, reference_field=drifted_ref)
    tr = advance(open_session(run), unit="slot")
    vis = tr.engineering["visible"]
    assert vis["status"] == "posterior_unavailable"
    assert "phase drift" in vis["reason"].lower()
    assert vis["mean"] is None
    assert vis["covariance"] is None
