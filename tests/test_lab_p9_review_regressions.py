"""Red-light regressions capturing all P9 first-round review findings (R1-R4).

Every test drives the real Lab session path:
    prepare_engineering_run -> open_session -> advance
"""

from __future__ import annotations

import copy
import math
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import advance, open_session
from tests.p9_reference import dense_gaussian_condition
from tests.test_lab_p9_subslot import _two_branch_subslot_project

PERIOD = 40e-9


def _run_slots(doc: dict[str, Any], n: int) -> list[Any]:
    run = prepare_engineering_run(doc)
    sess = open_session(run)
    out = []
    for _ in range(n):
        tr = advance(sess, unit="slot")
        out.append(tr)
        sess = tr.session
    return out


def test_r1_delayed_window_not_delivered_early() -> None:
    """With chain_delivery_s=50 ns, slot 0 (ends 40 ns) must NOT deliver the 58 ns window."""
    doc = _two_branch_subslot_project(
        chain_delivery_s=50e-9,
        compute_delay_s=3e-9,
        driver_delay_s=5e-9,
        slots=5,
        seed=7,
    )
    trs = _run_slots(doc, 3)

    dlv0 = trs[0].engineering["delivered_windows"]
    dlv1 = trs[1].engineering["delivered_windows"]
    dlv2 = trs[2].engineering["delivered_windows"]

    # At t=40 ns, NO window with available_s > 40 ns may be delivered.
    assert dlv0 == []
    # At slot 1 (40..80 ns), ONLY slot 0's 58 ns early windows (hd1 & hd2) are delivered once.
    hd1_dlv1 = [w for w in dlv1 if w["channel"] == "hd1"]
    assert len(hd1_dlv1) == 1
    assert math.isclose(hd1_dlv1[0]["available_s"], 58e-9, abs_tol=1e-15)
    assert hd1_dlv1[0]["slot"] == 0
    assert all(w["available_s"] <= 80e-9 + 1e-15 for w in dlv1)
    assert all(w["slot"] == 0 for w in dlv1)
    # At slot 2 (80..120 ns), slot 0's 90 ns late window and slot 1's 98 ns early windows arrive.
    hd1_dlv2 = [w for w in dlv2 if w["channel"] == "hd1"]
    assert len(hd1_dlv2) == 1
    assert math.isclose(hd1_dlv2[0]["available_s"], 98e-9, abs_tol=1e-15)
    assert hd1_dlv2[0]["slot"] == 1
    assert all(80e-9 - 1e-15 < w["available_s"] <= 120e-9 + 1e-15 for w in dlv2)
    # Every delivered event_id across slots 0..2 is strictly unique (delivered once).
    all_eids = [w["event_id"] for t in trs for w in t.engineering["delivered_windows"]]
    assert len(all_eids) == len(set(all_eids))


def test_r2_lo_phase_pi_changes_early_window() -> None:
    """Changing signal_graph lo1.params.phase from 0 to pi shifts mean by exact 2*sqrt(2)*alpha."""
    alpha_re = 2.0
    doc_0 = _two_branch_subslot_project(
        sig_alpha=(alpha_re, 0.0), gain=0.0, bandwidth_hz=5e9, slots=4, seed=7
    )
    doc_pi = copy.deepcopy(doc_0)
    for dev in doc_pi["signal_graph"]["devices"]:
        if dev["id"] == "lo1":
            dev["params"]["phase"] = math.pi

    trs_0 = _run_slots(doc_0, 3)
    trs_pi = _run_slots(doc_pi, 3)

    w0 = [
        [w for w in t.engineering["delivered_windows"] if w["channel"] == "hd1"][0]["value"]
        for t in trs_0
    ]
    wpi = [
        [w for w in t.engineering["delivered_windows"] if w["channel"] == "hd1"][0]["value"]
        for t in trs_pi
    ]
    pole = math.exp(-2.0 * math.pi * 5e9 * 1e-9)
    delta_in = 2.0 * math.sqrt(2.0) * alpha_re
    # Exact filtered step difference across slots 0..2 (each slot has 40 samples, early is 0..7).
    y = 0.0
    slot_diffs = []
    for _ in range(3):
        vals = []
        for k in range(40):
            y = pole * y + (1.0 - pole) * delta_in
            if k < 8:
                vals.append(y)
        slot_diffs.append(float(np.mean(vals)))
    for a, b, exp_d in zip(w0, wpi, slot_diffs, strict=True):
        assert math.isclose(float(a) - float(b), exp_d, abs_tol=1e-10), (
            f"Exact LO phase diff mismatch: {float(a) - float(b)} vs {exp_d}"
        )


def test_r2_squeezed_half_slots_have_cross_covariance() -> None:
    """Two normalized half-slots of a flat-top squeezed mode have var=(V+0.5)/2, cov=(V-0.5)/2."""
    r = 0.6
    V_sq = 0.5 * math.exp(-2.0 * r)
    expected_var = 0.5 * (V_sq + 0.5)
    expected_cov = 0.5 * (V_sq - 0.5)
    assert expected_cov < -0.15

    # Build squeezed-source project with 1 GS/s and clean high bandwidth.
    doc_base = _two_branch_subslot_project(slots=1, seed=0, gain=0.0)
    for inst in doc_base["project"]["network"]["instances"]:
        if inst["id"] == "sig_src":
            inst["kind"] = "squeezed"
            inst["params"] = {"r": r, "phi": 0.0}

    n_mc = 256
    h1 = np.empty(n_mc, dtype=float)
    h2 = np.empty(n_mc, dtype=float)
    for seed in range(n_mc):
        doc = copy.deepcopy(doc_base)
        doc["project"]["run_defaults"]["seed"] = seed
        tr = _run_slots(doc, 1)[0]
        wf = [w for w in tr.engineering["waveforms"] if w["channel"] == "hd1"][0]
        y = np.asarray(wf["samples"]["reconstructed_v"], dtype=float)
        # Normalized orthogonal half-slot modes: a_H = sqrt(p) * mean(y_H), p = 1/2.
        # Full-slot mode a_0 = mean(y) = (a_H1 + a_H2) / sqrt(2) has Var(a_0) = V_sq.
        h1[seed] = float(np.mean(y[:20])) / math.sqrt(2.0)
        h2[seed] = float(np.mean(y[20:])) / math.sqrt(2.0)
    emp_cov = float(np.cov(h1, h2, ddof=1)[0, 1])
    emp_var1 = float(np.var(h1, ddof=1))
    emp_var2 = float(np.var(h2, ddof=1))
    emp_var_full = float(np.var((h1 + h2) / math.sqrt(2.0), ddof=1))
    # Under independent per-ADC sampling, emp_cov would be ~0 instead of expected_cov (< -0.17).
    assert abs(emp_var1 - expected_var) < 0.15
    assert abs(emp_var2 - expected_var) < 0.15
    assert abs(emp_cov - expected_cov) < 0.10
    assert abs(emp_var_full - V_sq) < 0.10


def test_r2_joint_noise_only_whole_slot_not_ignored() -> None:
    """A whole-slot (slot_hold) project specifying engineering.joint_noise must not ignore it."""
    noise_low = [
        {
            "source_id": "shared_el",
            "variance": 0.0,
            "rho_ref": 0.5,
            "ref_dt_s": 1e-9,
            "unit": "normalized_quadrature",
            "noise_class": "readout_noise",
            "couplings": {"hd1": 1.0, "hd2": -0.5},
        }
    ]
    noise_high = copy.deepcopy(noise_low)
    noise_high[0]["variance"] = 2.0

    doc_low = _two_branch_subslot_project(hold="slot_hold", joint_noise=noise_low, slots=2, seed=11)
    doc_high = _two_branch_subslot_project(
        hold="slot_hold", joint_noise=noise_high, slots=2, seed=11
    )

    # Whole-slot (slot_hold) delivers slot 0 waveform at slot 1 boundary (40+2=42 ns > 40 ns).
    trs_low = _run_slots(doc_low, 2)
    trs_high = _run_slots(doc_high, 2)
    w_low = [
        w
        for w in trs_low[1].engineering["waveforms"]
        if w.get("channel", w.get("detector")) == "hd2"
    ][0]
    w_high = [
        w
        for w in trs_high[1].engineering["waveforms"]
        if w.get("channel", w.get("detector")) == "hd2"
    ][0]
    assert not np.allclose(
        w_low["samples"]["reconstructed_v"],
        w_high["samples"]["reconstructed_v"],
        atol=1e-3,
    )


def test_r3_real_posterior_not_placeholder_and_responds_to_noise() -> None:
    """Real session visible posterior must NOT use fake slot_anchor 1/4, 1/6, 1/8 variances."""
    doc_no_noise = _two_branch_subslot_project(slots=3, seed=7)
    trs_clean = _run_slots(doc_no_noise, 3)

    vars_clean = [t.engineering["visible"]["covariance"][0][0] for t in trs_clean]
    # Placeholder bug produced exactly 0.25, 1/6, 0.125 regardless of physics/noise.
    assert "slot_anchor" not in trs_clean[0].engineering["visible"]["active_ids"]
    assert not (
        math.isclose(vars_clean[0], 0.25, abs_tol=1e-6)
        and math.isclose(vars_clean[1], 1.0 / 6.0, abs_tol=1e-6)
        and math.isclose(vars_clean[2], 0.125, abs_tol=1e-6)
    )

    noise = [
        {
            "source_id": "shared_lo",
            "variance": 0.4,
            "rho_ref": 0.5,
            "ref_dt_s": 1e-9,
            "unit": "normalized_quadrature",
            "noise_class": "readout_noise",
            "couplings": {"hd1": 1.0, "hd2": -0.5},
        }
    ]
    doc_noisy = _two_branch_subslot_project(slots=3, seed=7, joint_noise=noise)
    trs_noisy = _run_slots(doc_noisy, 3)
    vars_noisy = [t.engineering["visible"]["covariance"][0][0] for t in trs_noisy]
    assert not np.allclose(vars_clean, vars_noisy, atol=1e-6)
    _ = dense_gaussian_condition


def test_r4_missing_subslot_state_after_slot0_rejected() -> None:
    """Deleting subslot_state after slot 0 commits must raise before advancing slot 1."""
    doc = _two_branch_subslot_project(slots=3, seed=7)
    run = prepare_engineering_run(doc)
    sess = open_session(run)
    tr0 = advance(sess, unit="slot")
    corrupted_eng = tr0.session.engineering_state.copy()
    corrupted_eng.subslot_state = None
    from dataclasses import replace

    bad_sess = replace(tr0.session, engineering_state=corrupted_eng)
    with pytest.raises(Exception) as exc:
        advance(bad_sess, unit="slot")
    assert "subslot" in str(exc.value).lower() or "状态" in str(exc.value)


def test_r1_delayed_window_uses_delivery_slot_issuance_and_policy() -> None:
    """A 58 ns window delivered in slot 1 uses issuance_slot=1 and slot 1 policy."""
    from dataclasses import replace

    from cvsim.tdm.policy import apply_policy_to_state, normalize_control_policy

    doc = _two_branch_subslot_project(
        gain=0.5,
        chain_delivery_s=50e-9,
        compute_delay_s=3e-9,
        driver_delay_s=5e-9,
        slots=3,
        seed=17,
    )
    run = prepare_engineering_run(doc)
    sess = open_session(run)
    # Slot 0: 58 ns window is pending, NOT delivered yet.
    tr0 = advance(sess, unit="slot")
    assert tr0.engineering["delivered_windows"] == []
    assert len(tr0.session.engineering_state.subslot_state["pending_windows"]) >= 1

    # Change control policy BEFORE slot 1 opens (effective_from_slot=1, gain=0.9).
    policy = normalize_control_policy(
        {"controls": {"pm1.theta": {"gain": 0.9, "offset": 0.0}}},
        tr0.session.setting.plan,
        effective_from_slot=1,
        engineering_run=run,
    )
    sess_p = replace(tr0.session, run_state=apply_policy_to_state(tr0.session.run_state, policy))
    tr1 = advance(sess_p, unit="slot")
    # Delayed 58 ns window is delivered in slot 1 and fires at 58+3+5 = 66 ns.
    applied = [
        c for c in tr1.engineering["window_controls"] if c.get("kind") == "subslot_control_applied"
    ]
    assert len(applied) == 1
    assert applied[0]["issuance_slot"] == 1
    assert math.isclose(applied[0]["effective_s"], 66e-9, abs_tol=1e-15)
    hd1_w = [w for w in tr1.engineering["delivered_windows"] if w["channel"] == "hd1"][0]
    assert math.isclose(
        applied[0]["value"], 0.9 * float(hd1_w["value"]), rel_tol=1e-9, abs_tol=1e-12
    )


def test_r2_unsupported_topology_rejected_at_preview() -> None:
    """Thermal source and multi-input merge must be rejected at prepare_engineering_run."""
    from cvsim.lab.engineering_subslot import SubslotLabError
    from cvsim.tdm.project_io import ProjectDesignError

    doc_th = _two_branch_subslot_project(slots=2, seed=5)
    for inst in doc_th["project"]["network"]["instances"]:
        if inst["id"] == "sig_src":
            inst["kind"] = "thermal"
            inst["params"] = {"nbar": 1.0}
    with pytest.raises((SubslotLabError, ProjectDesignError)) as exc_th:
        prepare_engineering_run(doc_th)
    assert "thermal" in str(exc_th.value) or "sig_src" in str(exc_th.value)

    doc_bs = _two_branch_subslot_project(slots=2, seed=5)
    doc_bs["project"]["network"]["instances"].extend(
        [
            {
                "id": "aux_src",
                "kind": "vacuum",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {},
            },
            {
                "id": "bs_mix",
                "kind": "beamsplitter",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": math.pi / 4.0, "phi": 0.0},
            },
            {
                "id": "hd_aux",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
        ]
    )
    doc_bs["project"]["network"]["connections"] = [
        c for c in doc_bs["project"]["network"]["connections"] if c["id"] != "w0"
    ] + [
        {"id": "wb0", "source": ["sig_src", "out"], "target": ["bs_mix", "in0"]},
        {"id": "wb1", "source": ["aux_src", "out"], "target": ["bs_mix", "in1"]},
        {"id": "wb2", "source": ["bs_mix", "out0"], "target": ["hd1", "in"]},
        {"id": "wb3", "source": ["bs_mix", "out1"], "target": ["hd_aux", "in"]},
    ]
    with pytest.raises(SubslotLabError) as exc_bs:
        prepare_engineering_run(doc_bs)
    assert exc_bs.value.code == "unsupported_subslot_topology"
    assert "bs_mix" in str(exc_bs.value)


def _dense_filter_mats(pole: float, n: int) -> tuple[np.ndarray, np.ndarray]:
    H = np.zeros((n, n), dtype=float)
    h_tail = np.zeros(n, dtype=float)
    b = 1.0 - pole
    for k in range(n):
        h_tail[k] = pole ** (k + 1)
        for j in range(k + 1):
            H[k, j] = b * (pole ** (k - j))
    return H, h_tail


def test_r3_three_slot_correlated_posterior_matches_dense_reference() -> None:
    """Compare 3-slot streaming posterior against independent dense Gaussian reference."""
    noise_var = 0.4
    rho_ref = 0.5
    ref_dt = 1e-9
    couplings = {"hd1": 1.0, "hd2": -0.5}
    noise_cfg = [
        {
            "source_id": "shared_lo",
            "variance": noise_var,
            "rho_ref": rho_ref,
            "ref_dt_s": ref_dt,
            "unit": "normalized_quadrature",
            "noise_class": "readout_noise",
            "couplings": couplings,
        }
    ]
    sig_alpha = (1.5, 0.0)
    probe_alpha = (1.2, 0.4)
    doc = _two_branch_subslot_project(
        gain=0.0,
        sig_alpha=sig_alpha,
        probe_alpha=probe_alpha,
        joint_noise=noise_cfg,
        bandwidth_hz=5e9,
        slots=3,
        seed=23,
    )
    trs = _run_slots(doc, 3)

    # Independently build the joint Gaussian over ALL 3 slots:
    # - modes x_hd1_s0..s2, x_hd2_s0..s2 (coherent: var=0.5 each)
    # - shared AR(1) noise samples across t=0..119 ns + slot-end anchors t=40, 80, 120 ns
    # - single-pole filter (fc = 5 GHz, dt = 1 ns -> a = exp(-2*pi*5))
    # - exact orthogonal shot noise covariance 0.5*40*(I - 11^T/40) per slot per channel
    # - all delivered windows from slots 0..s at each slot cutoff t_end = (s+1)*40 ns
    n_per_slot = 40
    total_n = 3 * n_per_slot
    pole = math.exp(-2.0 * math.pi * 5e9 * 1e-9)
    H_full, _ = _dense_filter_mats(pole, total_n)

    def _rho(dt: float) -> float:
        return rho_ref ** (abs(dt) / ref_dt)

    # Build full sample-space covariance of noise_end(40,80,120) and input samples u_ch(0..119).
    # Order of latent vector L:
    #   [mode_hd1_s0..2 (3), mode_hd2_s0..2 (3), noise_end_s0..2 (3),
    #    tail_hd1_s0..2 (3), tail_hd2_s0..2 (3)]
    # And all sample inputs: u_hd1(120), u_hd2(120) = mode + shot_orth + g * eta(t).
    ts_all = np.arange(total_n, dtype=float) * 1e-9
    t_anchors = np.array([40e-9, 80e-9, 120e-9], dtype=float)

    # Exact covariance of [eta(0..119 ns), eta(40,80,120 ns)].
    t_n_all = np.concatenate([ts_all, t_anchors])
    m_na = t_n_all.shape[0]
    C_eta = np.zeros((m_na, m_na), dtype=float)
    for i in range(m_na):
        for j in range(i, m_na):
            v = noise_var * _rho(t_n_all[i] - t_n_all[j])
            C_eta[i, j] = v
            C_eta[j, i] = v

    # Covariance of input vectors [x_modes (6), shot_hd1 (120), shot_hd2 (120), eta_all (123)].
    n_modes = 6
    n_src = n_modes + 2 * total_n + m_na
    mu_src = np.zeros(n_src, dtype=float)
    mu_src[:3] = math.sqrt(2.0) * sig_alpha[0]
    mu_src[3:6] = math.sqrt(2.0) * probe_alpha[0]
    C_src = np.zeros((n_src, n_src), dtype=float)
    C_src[:6, :6] = 0.5 * np.eye(6)
    orth_slot = (
        0.5
        * float(n_per_slot)
        * (np.eye(n_per_slot) - np.ones((n_per_slot, n_per_slot)) / float(n_per_slot))
    )
    for s in range(3):
        sl_h1 = slice(6 + s * n_per_slot, 6 + (s + 1) * n_per_slot)
        sl_h2 = slice(6 + total_n + s * n_per_slot, 6 + total_n + (s + 1) * n_per_slot)
        C_src[sl_h1, sl_h1] = orth_slot
        C_src[sl_h2, sl_h2] = orth_slot
    C_src[6 + 2 * total_n :, 6 + 2 * total_n :] = C_eta

    # Build linear map M_u mapping src -> [u_hd1(120), u_hd2(120)].
    M_u = np.zeros((2 * total_n, n_src), dtype=float)
    for s in range(3):
        for k in range(n_per_slot):
            t_idx = s * n_per_slot + k
            M_u[t_idx, s] = 1.0
            M_u[t_idx, 6 + t_idx] = 1.0
            M_u[t_idx, 6 + 2 * total_n + t_idx] = couplings["hd1"]
            M_u[total_n + t_idx, 3 + s] = 1.0
            M_u[total_n + t_idx, 6 + total_n + t_idx] = 1.0
            M_u[total_n + t_idx, 6 + 2 * total_n + t_idx] = couplings["hd2"]

    # Filtered outputs: y_hd1 = H_full @ u_hd1, y_hd2 = H_full @ u_hd2.
    M_y1 = H_full @ M_u[:total_n, :]
    M_y2 = H_full @ M_u[total_n:, :]

    # Helper rows for all queryable variables in each slot s:
    # active_ids at end of slot s are ordered:
    #   [mode:hd1:s<s>, mode:hd2:s<s>, tail:hd1:s<s>, tail:hd2:s<s>, noise:shared_lo:s<s>]
    all_obs_rows: list[np.ndarray] = []
    all_obs_vals: list[float] = []
    for s in range(3):
        dlv = trs[s].engineering["delivered_windows"]
        for w in dlv:
            ch = w["channel"]
            sids = [int(i) for i in w["sample_ids"]]
            wts = [float(x) for x in w["weights"]]
            row = np.zeros(n_src, dtype=float)
            M_ch = M_y1 if ch == "hd1" else M_y2
            for gidx, wt in zip(sids, wts, strict=True):
                row += wt * M_ch[gidx, :]
            all_obs_rows.append(row)
            all_obs_vals.append(float(w["value"]))

        # Build query matrix mapping src -> session's active_ids ordering at slot s.
        vis = trs[s].engineering["visible"]
        assert vis["status"] == "available"
        q_rows: list[np.ndarray] = []
        for aid in vis["active_ids"]:
            r = np.zeros(n_src, dtype=float)
            if aid == f"mode:hd1:s{s}":
                r[s] = 1.0
            elif aid == f"mode:hd2:s{s}":
                r[3 + s] = 1.0
            elif aid == f"tail:hd1:s{s}":
                r[:] = M_y1[(s + 1) * n_per_slot - 1, :]
            elif aid == f"tail:hd2:s{s}":
                r[:] = M_y2[(s + 1) * n_per_slot - 1, :]
            elif aid == f"noise:shared_lo:s{s}":
                r[6 + 2 * total_n + total_n + s] = 1.0
            else:
                raise AssertionError(f"Unexpected active_id {aid!r}")
            q_rows.append(r)
        M_q = np.stack(q_rows, axis=0)
        M_o = np.stack(all_obs_rows, axis=0)
        M_tot = np.vstack([M_q, M_o])
        mu_tot = M_tot @ mu_src
        C_tot = M_tot @ C_src @ M_tot.T
        n_q = M_q.shape[0]
        ref_mu, ref_cov = dense_gaussian_condition(
            mu_tot,
            C_tot,
            obs_indices=list(range(n_q, n_q + M_o.shape[0])),
            obs_values=np.asarray(all_obs_vals, dtype=float),
        )
        got_mu = np.asarray(vis["mean"], dtype=float)
        got_cov = np.asarray(vis["covariance"], dtype=float)
        assert np.allclose(got_mu, ref_mu[:n_q], atol=1e-10, rtol=1e-10), (
            f"slot {s} mean mismatch: {got_mu} vs {ref_mu[:n_q]}"
        )
        assert np.allclose(got_cov, ref_cov[:n_q, :n_q], atol=1e-10, rtol=1e-10), (
            f"slot {s} cov mismatch:\n{got_cov}\nvs\n{ref_cov[:n_q, :n_q]}"
        )
    # Changing noise variance/rho must change the posterior covariance strictly.
    doc_alt = copy.deepcopy(doc)
    doc_alt["engineering"]["joint_noise"][0]["variance"] = 1.2
    doc_alt["engineering"]["joint_noise"][0]["rho_ref"] = 0.8
    trs_alt = _run_slots(doc_alt, 3)
    assert not np.allclose(
        trs[2].engineering["visible"]["covariance"],
        trs_alt[2].engineering["visible"]["covariance"],
        atol=1e-5,
    )
