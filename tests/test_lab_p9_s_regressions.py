"""Second-round independent review regressions (S1-S4) for CVSim P9.

All tests drive the real Lab session path:
    prepare_engineering_run -> open_session -> advance
"""

from __future__ import annotations

import copy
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


def _collect_all_dlv(trs: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tr in trs:
        eng = tr.engineering or {}
        for w in eng.get("delivered_windows") or []:
            out.append(dict(w))
    return out


def _collect_all_applied_ctrls(trs: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tr in trs:
        eng = tr.engineering or {}
        for c in eng.get("window_controls") or []:
            if c.get("kind") == "subslot_control_applied":
                out.append(dict(c))
    return out


def _same_branch_feedback_doc(
    *,
    gain: float = 0.0,
    offset: float = 0.0,
    bandwidth_hz: float = 5e9,
    slots: int = 4,
    seed: int = 7,
    compute_delay_s: float = 3e-9,
    driver_delay_s: float = 5e-9,
    chain_delivery_s: float = 2e-9,
) -> dict[str, Any]:
    """Swap w0 and w2 targets so HD1's early window drives its OWN upstream PM1."""
    doc = _two_branch_subslot_project(
        gain=gain,
        offset=offset,
        bandwidth_hz=bandwidth_hz,
        slots=slots,
        seed=seed,
        compute_delay_s=compute_delay_s,
        driver_delay_s=driver_delay_s,
        chain_delivery_s=chain_delivery_s,
    )
    for conn in doc["project"]["network"]["connections"]:
        if conn["id"] == "w0":
            conn["target"] = ["hd2", "in"]
        elif conn["id"] == "w2":
            conn["target"] = ["hd1", "in"]
    return doc


def test_s1_first_event_does_not_leak_future_drive_value() -> None:
    """First event advance must NOT expose 18 ns future drive value or future events."""
    doc = _two_branch_subslot_project(slots=4, seed=7)
    run = prepare_engineering_run(doc)
    s = open_session(run)
    tr0 = advance(s, unit="event")
    eng = tr0.engineering or {}
    sched = eng.get("subslot_schedule") or {}
    ordered = sched.get("ordered_events") or []
    t_now = float(tr0.session.engineering_state.state.time_s)
    # No event strictly in the future relative to current committed time may appear.
    future_events = [e for e in ordered if float(e.get("time_s", 0.0)) > t_now + 1e-15]
    assert future_events == [], f"Future events leaked at t={t_now}: {future_events}"
    # No drive event or control value may appear on the very first event (t=0 ns).
    blob = json.dumps(
        {"engineering": eng, "session_subslot": tr0.session.engineering_state.subslot_state},
        default=str,
    )
    assert "0.699778871839" not in blob, "Future 18 ns drive value leaked on first event!"
    assert not any(e.get("kind") == "drive" for e in ordered)


def test_s1_event_to_slot_switch_no_duplicate_and_monotonic_cursor() -> None:
    """Stepping event past 10 ns delivery then switching to slot must never duplicate deliveries."""
    doc = _two_branch_subslot_project(slots=4, seed=7)
    run = prepare_engineering_run(doc)

    # Pure event run across slot 0.
    s_ev = open_session(run)
    ev_trs = []
    seen_event_seqs: list[int] = []
    seen_times: list[float] = []
    while s_ev.completed_slots < 1:
        tr = advance(s_ev, unit="event")
        ev_trs.append(tr)
        seen_event_seqs.append(int(tr.engineering["summary"]["event_seq"]))
        seen_times.append(float(tr.session.engineering_state.state.time_s))
        s_ev = tr.session
        assert len(ev_trs) < 40, "Event loop did not close slot 0"

    # Monotonic sub-slot event_seq must uniquely identify every committed event.
    assert seen_event_seqs == list(range(1, len(ev_trs) + 1)), (
        f"Non-monotonic event_seq: {seen_event_seqs}"
    )
    # Engineering clock must advance monotonically with committed physical time.
    assert seen_times[-1] == pytest.approx(PERIOD, abs=1e-15)
    assert any(0.0 < t < PERIOD for t in seen_times), f"Clock stayed at 0 until close: {seen_times}"

    # Pure event delivery uniqueness.
    ev_dlv_ids = [w["event_id"] for w in _collect_all_dlv(ev_trs)]
    assert len(ev_dlv_ids) == len(set(ev_dlv_ids)), f"Duplicate in pure event: {ev_dlv_ids}"

    # Now switch from event -> slot right after the 10 ns delivery milestone.
    s_mix = open_session(run)
    mix_trs = []
    while True:
        tr = advance(s_mix, unit="event")
        mix_trs.append(tr)
        s_mix = tr.session
        if tr.engineering and tr.engineering.get("delivered_windows"):
            break
    # Visible posterior must update as soon as a window is delivered inside the slot.
    assert mix_trs[-1].engineering.get("visible") is not None
    tr_rest = advance(s_mix, unit="slot")
    mix_trs.append(tr_rest)

    mix_dlv_ids = [w["event_id"] for w in _collect_all_dlv(mix_trs)]
    assert len(mix_dlv_ids) == len(set(mix_dlv_ids)), (
        f"Duplicate delivered_window on event->slot switch: {mix_dlv_ids}"
    )
    mix_ctrl_ids = [c["control_id"] for c in _collect_all_applied_ctrls(mix_trs)]
    assert len(mix_ctrl_ids) == len(set(mix_ctrl_ids)), (
        f"Duplicate applied control on event->slot switch: {mix_ctrl_ids}"
    )
    assert set(mix_dlv_ids) == set(ev_dlv_ids)


def test_s2_same_branch_positive_delay_feedback_changes_late_field() -> None:
    """HD1 early window driving its own upstream PM1 at 18 ns must flip the late field."""
    doc_0 = _same_branch_feedback_doc(gain=0.0, offset=0.0, bandwidth_hz=5e9, slots=4, seed=7)
    doc_pi = _same_branch_feedback_doc(gain=0.0, offset=math.pi, bandwidth_hz=5e9, slots=4, seed=7)

    tr0 = advance(open_session(prepare_engineering_run(doc_0)), unit="slot")
    trpi = advance(open_session(prepare_engineering_run(doc_pi)), unit="slot")

    wf0 = np.asarray(
        [w for w in tr0.engineering["waveforms"] if w["channel"] == "hd1"][0]["samples"][
            "reconstructed_v"
        ],
        dtype=float,
    )
    wfpi = np.asarray(
        [w for w in trpi.engineering["waveforms"] if w["channel"] == "hd1"][0]["samples"][
            "reconstructed_v"
        ],
        dtype=float,
    )
    # Before 18 ns: strictly identical bit-for-bit.
    assert np.allclose(wf0[:18], wfpi[:18], atol=1e-13)
    # At/after 18 ns: phase flip by pi shifts mean by -2 * sqrt(2) * 1.2 (through 5 GHz filter).
    pole = math.exp(-2.0 * math.pi * 5e9 * 1e-9)
    expected_step = -2.0 * math.sqrt(2.0) * 1.2
    expected_diff = np.zeros(40, dtype=float)
    y = 0.0
    for k in range(18, 40):
        y = pole * y + (1.0 - pole) * expected_step
        expected_diff[k] = y
    assert np.allclose(wfpi - wf0, expected_diff, atol=1e-10), (
        "Same-branch feedback did not alter late field! "
        f"max err={np.max(np.abs((wfpi - wf0) - expected_diff))}"
    )


def test_s2_tampered_future_cache_rejected() -> None:
    """Mutating in_slot future cache (e.g. held_phase_increments=12345) must NEVER be accepted."""
    from cvsim.lab.engineering_subslot import SubslotLabError

    doc = _two_branch_subslot_project(slots=4, seed=7)
    run = prepare_engineering_run(doc)
    s = open_session(run)
    tr0 = advance(s, unit="event")
    s_bad = tr0.session
    sub = s_bad.engineering_state.subslot_state
    assert isinstance(sub, dict) and isinstance(sub.get("in_slot"), dict)
    # Either final_subslot_state must not exist at all, or mutating it must be rejected.
    if "final_subslot_state" in sub["in_slot"]:
        sub["in_slot"]["final_subslot_state"]["held_phase_increments"]["pm1.theta"] = 12345.0
        with pytest.raises(SubslotLabError):
            advance(s_bad, unit="slot")
        pytest.fail("in_slot must not store mutable final_subslot_state future cache")
    # Also test injecting a bogus final_subslot_state key is rejected.
    sub["in_slot"]["final_subslot_state"] = {"held_phase_increments": {"pm1.theta": 12345.0}}
    with pytest.raises(SubslotLabError):
        advance(s_bad, unit="slot")


def test_s3_phase_flip_updates_filter_tail_posterior_sign() -> None:
    """With gain=0, offset=pi at 18 ns, tail:hd2:s0 posterior mean must tend to -1.697056."""
    doc_0 = _two_branch_subslot_project(gain=0.0, offset=0.0, bandwidth_hz=5e9, slots=4, seed=7)
    doc_pi = _two_branch_subslot_project(
        gain=0.0, offset=math.pi, bandwidth_hz=5e9, slots=4, seed=7
    )

    tr0 = advance(open_session(prepare_engineering_run(doc_0)), unit="slot")
    trpi = advance(open_session(prepare_engineering_run(doc_pi)), unit="slot")

    def _tail_mean(tr: Any) -> float:
        vis = tr.engineering["visible"]
        idx = vis["active_ids"].index("tail:hd2:s0")
        return float(vis["mean"][idx])

    m0 = _tail_mean(tr0)
    mpi = _tail_mean(trpi)
    expected = math.sqrt(2.0) * 1.2  # 1.697056274847714
    assert math.isclose(m0, expected, abs_tol=1e-6), f"m0={m0}, expected={expected}"
    assert math.isclose(mpi, -expected, abs_tol=1e-6), f"mpi={mpi}, expected={-expected}"


def test_s3_phase_flip_squeezed_posterior_matches_dense_reference() -> None:
    """Phase flip at 18 ns with squeezed input & 5 GHz filter matches dense Gaussian reference."""
    r = 0.6
    doc = _two_branch_subslot_project(
        gain=0.0,
        offset=math.pi / 2.0,
        bandwidth_hz=5e9,
        slots=2,
        seed=13,
    )
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] == "probe_src":
            inst["kind"] = "squeezed"
            inst["params"] = {"r": r, "phi": 0.0}

    run = prepare_engineering_run(doc)
    s = open_session(run)
    trs = []
    for _ in range(2):
        tr = advance(s, unit="slot")
        trs.append(tr)
        s = tr.session

    # Independently construct dense Gaussian for slot 0 & slot 1 with exact phase switch:
    # Slot 0: hd2 theta=0 on [0,18), pi/2 on [18,40). Slot 1: hd2 theta=pi/2 on [0,40).
    n = 40
    total_n = 2 * n
    pole = math.exp(-2.0 * math.pi * 5e9 * 1e-9)
    H = np.zeros((total_n, total_n), dtype=float)
    for k in range(total_n):
        for j in range(k + 1):
            H[k, j] = (1.0 - pole) * (pole ** (k - j))

    # Build q_mat for hd2 (phi_eff = -theta) and hd1 (coherent).
    q_hd2 = np.zeros((total_n, 2), dtype=float)
    for k in range(total_n):
        th = 0.0 if k < 18 else (math.pi / 2.0)
        q_hd2[k] = [math.cos(-th), math.sin(-th)]
    V_sq = 0.5 * np.diag([math.exp(-2.0 * r), math.exp(2.0 * r)])
    dV = V_sq - 0.5 * np.eye(2)
    C_u1 = 0.5 * float(n) * np.eye(total_n)
    C_u2 = np.zeros((total_n, total_n), dtype=float)
    for sl in range(2):
        idx = slice(sl * n, (sl + 1) * n)
        C_u2[idx, idx] = 0.5 * float(n) * np.eye(n) + q_hd2[idx] @ dV @ q_hd2[idx].T

    mu_u1 = np.full(total_n, math.sqrt(2.0) * 1.5, dtype=float)
    mu_u2 = np.zeros(total_n, dtype=float)

    # Full joint input [u1 (80), u2 (80)].
    mu_in = np.concatenate([mu_u1, mu_u2])
    C_in = np.block([[C_u1, np.zeros((total_n, total_n))], [np.zeros((total_n, total_n)), C_u2]])
    M_y1 = np.hstack([H, np.zeros_like(H)])
    M_y2 = np.hstack([np.zeros_like(H), H])

    obs_rows: list[np.ndarray] = []
    obs_vals: list[float] = []
    for sl in range(2):
        for w in trs[sl].engineering["delivered_windows"]:
            ch = w["channel"]
            row = np.zeros(2 * total_n, dtype=float)
            M_ch = M_y1 if ch == "hd1" else M_y2
            for gidx, wt in zip(w["sample_ids"], w["weights"], strict=True):
                row += float(wt) * M_ch[int(gidx), :]
            obs_rows.append(row)
            obs_vals.append(float(w["value"]))

        vis = trs[sl].engineering["visible"]
        q_rows = []
        for aid in vis["active_ids"]:
            r_vec = np.zeros(2 * total_n, dtype=float)
            if aid == f"mode:hd1:s{sl}":
                r_vec[sl * n : (sl + 1) * n] = 1.0 / n
            elif aid == f"mode:hd2:s{sl}":
                r_vec[total_n + sl * n : total_n + (sl + 1) * n] = 1.0 / n
            elif aid == f"tail:hd1:s{sl}":
                r_vec[:] = M_y1[(sl + 1) * n - 1, :]
            elif aid == f"tail:hd2:s{sl}":
                r_vec[:] = M_y2[(sl + 1) * n - 1, :]
            else:
                raise AssertionError(f"Unexpected active_id {aid}")
            q_rows.append(r_vec)
        M_tot = np.vstack([np.stack(q_rows, axis=0), np.stack(obs_rows, axis=0)])
        mu_tot = M_tot @ mu_in
        C_tot = M_tot @ C_in @ M_tot.T
        nq = len(q_rows)
        ref_mu, ref_cov = dense_gaussian_condition(
            mu_tot,
            C_tot,
            obs_indices=list(range(nq, M_tot.shape[0])),
            obs_values=np.asarray(obs_vals, dtype=float),
        )
        assert np.allclose(vis["mean"], ref_mu[:nq], atol=1e-9), (
            f"slot {sl} mean mismatch: {vis['mean']} vs {ref_mu[:nq]}"
        )
        assert np.allclose(vis["covariance"], ref_cov[:nq, :nq], atol=1e-9), (
            f"slot {sl} cov mismatch:\n{vis['covariance']}\nvs\n{ref_cov[:nq, :nq]}"
        )


def test_s4_lo_phase_pi_exact_paired_mean_diff() -> None:
    """Changing lo1.params.phase 0->pi with fixed seed shifts early window by 2*sqrt(2)*alpha."""
    alpha_re = 1.5
    doc_0 = _two_branch_subslot_project(
        sig_alpha=(alpha_re, 0.0), gain=0.0, bandwidth_hz=5e9, slots=2, seed=7
    )
    doc_pi = copy.deepcopy(doc_0)
    for dev in doc_pi["signal_graph"]["devices"]:
        if dev["id"] == "lo1":
            dev["params"]["phase"] = math.pi

    tr0 = advance(open_session(prepare_engineering_run(doc_0)), unit="slot")
    trpi = advance(open_session(prepare_engineering_run(doc_pi)), unit="slot")
    w0 = [w for w in tr0.engineering["delivered_windows"] if w["channel"] == "hd1"][0]["value"]
    wpi = [w for w in trpi.engineering["delivered_windows"] if w["channel"] == "hd1"][0]["value"]

    pole = math.exp(-2.0 * math.pi * 5e9 * 1e-9)
    # Exact filtered step difference across samples 0..7 (8 samples, rectangular average).
    delta_in = 2.0 * math.sqrt(2.0) * alpha_re
    y = 0.0
    filtered = []
    for _ in range(8):
        y = pole * y + (1.0 - pole) * delta_in
        filtered.append(y)
    expected_diff = float(np.mean(filtered))
    assert math.isclose(float(w0) - float(wpi), expected_diff, abs_tol=1e-10), (
        f"Exact paired LO phase diff mismatch: {float(w0) - float(wpi)} vs {expected_diff}"
    )


def test_s2_zero_delay_same_branch_cycle_rejected() -> None:
    """Zero-delay feedback cycle (0+0+0) on the same branch must be rejected, never broken."""
    from cvsim.lab.engineering_subslot import SubslotLabError

    doc = _same_branch_feedback_doc(
        gain=0.5,
        chain_delivery_s=0.0,
        compute_delay_s=0.0,
        driver_delay_s=0.0,
        slots=2,
        seed=7,
    )
    run = prepare_engineering_run(doc)
    with pytest.raises(SubslotLabError) as exc:
        advance(open_session(run), unit="slot")
    assert exc.value.code == "zero_delay_cycle"


def test_s1_mid_slot_delivery_does_not_forge_cutoff_or_stale_mean() -> None:
    """In slot 1, mid-slot delivery at 50 ns computes a real updated posterior (not stale s0)."""
    doc = _two_branch_subslot_project(slots=3, seed=7)
    run = prepare_engineering_run(doc)
    tr0 = advance(open_session(run), unit="slot")  # close slot 0 at 40 ns
    s0_mean = list(tr0.engineering["visible"]["mean"])
    s = tr0.session
    while s.completed_slots < 2:
        tr = advance(s, unit="event")
        if tr.engineering and tr.engineering.get("delivered_windows"):
            vis = tr.engineering.get("visible")
            assert vis is not None
            assert vis["status"] == "available"
            assert vis["cutoff_s"] == pytest.approx(50e-9, abs=1e-15)
            assert vis["mean"] is not None
            assert vis["covariance"] is not None
            assert any(aid.endswith(":s1") for aid in vis["active_ids"])
            assert vis["mean"] != s0_mean
            return
        s = tr.session
    pytest.fail("Did not observe mid-slot delivery in slot 1")


def test_s2_same_branch_nonzero_gain_follows_public_window() -> None:
    """With gain=0.5 on same-branch feedback, late field matches exact public window delta."""
    gain = 0.5
    doc_off = _same_branch_feedback_doc(gain=0.0, offset=0.0, bandwidth_hz=5e9, slots=2, seed=7)
    doc_on = _same_branch_feedback_doc(gain=gain, offset=0.0, bandwidth_hz=5e9, slots=2, seed=7)

    tr_off = advance(open_session(prepare_engineering_run(doc_off)), unit="slot")
    tr_on = advance(open_session(prepare_engineering_run(doc_on)), unit="slot")

    early_val = float(
        [w for w in tr_on.engineering["delivered_windows"] if w["channel"] == "hd1"][0]["value"]
    )
    wf_off = np.asarray(
        [w for w in tr_off.engineering["waveforms"] if w["channel"] == "hd1"][0]["samples"][
            "reconstructed_v"
        ],
        dtype=float,
    )
    wf_on = np.asarray(
        [w for w in tr_on.engineering["waveforms"] if w["channel"] == "hd1"][0]["samples"][
            "reconstructed_v"
        ],
        dtype=float,
    )
    assert np.allclose(wf_off[:18], wf_on[:18], atol=1e-13)
    theta_eff = gain * early_val
    # In _same_branch_feedback_doc, hd1 receives probe_src alpha=(1.2, 0.4) via pm1.
    rbar = np.array([math.sqrt(2.0) * 1.2, math.sqrt(2.0) * 0.4], dtype=float)
    q_on = np.array([math.cos(-theta_eff), math.sin(-theta_eff)], dtype=float)
    q_off = np.array([1.0, 0.0], dtype=float)
    delta_in = float((q_on - q_off) @ rbar)
    pole = math.exp(-2.0 * math.pi * 5e9 * 1e-9)
    expected_diff = np.zeros(40, dtype=float)
    y = 0.0
    for k in range(18, 40):
        y = pole * y + (1.0 - pole) * delta_in
        expected_diff[k] = y
    assert np.allclose(wf_on - wf_off, expected_diff, atol=1e-10)


def test_s2_in_slot_validation_rejects_corrupted_prefix() -> None:
    """Corrupted in_slot (out-of-range cursor, missing block, NaN, bad identity) is rejected."""
    from dataclasses import replace

    from cvsim.lab.engineering_subslot import SubslotLabError

    doc = _two_branch_subslot_project(slots=2, seed=7)
    run = prepare_engineering_run(doc)
    base_sess = advance(open_session(run), unit="event").session

    def _clone_mutated(mutator: Any) -> Any:
        eng = base_sess.engineering_state.copy()
        eng.subslot_state = copy.deepcopy(base_sess.engineering_state.subslot_state)
        mutator(eng.subslot_state["in_slot"])
        return replace(base_sess, engineering_state=eng)

    # 1) out-of-range sample_cursor
    with pytest.raises(SubslotLabError):
        advance(_clone_mutated(lambda s: s["sample_cursor"].__setitem__("hd1", 999)), unit="slot")

    # 2) missing prefix field
    with pytest.raises(SubslotLabError):
        advance(_clone_mutated(lambda s: s.pop("channel_norm_prefix")), unit="slot")

    # 3) config_identity mismatch
    with pytest.raises(SubslotLabError):
        advance(
            _clone_mutated(lambda s: s.__setitem__("config_identity", "wrong-identity")),
            unit="slot",
        )

    # 4) non-finite current_time_s
    with pytest.raises(SubslotLabError):
        advance(
            _clone_mutated(lambda s: s.__setitem__("current_time_s", float("nan"))),
            unit="slot",
        )


def test_s3_quantized_path_returns_posterior_unavailable() -> None:
    """Quantized channels must return posterior_unavailable (never spoof Gaussian posterior)."""
    doc = _two_branch_subslot_project(slots=2, seed=7)
    hd2 = doc["engineering"]["receivers"]["hd2"]
    hd2["unit"] = "V"
    hd2["electronic"]["transimpedance_ohm"] = 1000.0
    hd2["adc"] = {
        "bits": 4,
        "vmin": -4.0,
        "vmax": 4.0,
        "saturation": True,
        "encoding": "synthetic_equal_width",
        "source": "synthetic",
    }
    tr = advance(open_session(prepare_engineering_run(doc)), unit="slot")
    vis = tr.engineering["visible"]
    assert vis["status"] == "posterior_unavailable"
    assert vis["mean"] is None
    assert vis["covariance"] is None
    assert vis["reason"]
