"""Fourth-round independent review regressions (U1-U2) for CVSim P9.

- U1: Budget guards run BEFORE any O(n^2) dense matrix allocation (filter,
  coherent/squeezed covariance, joint noise, mid-slot & whole-slot paths).
- U2: Permanent regressions for two-way positive-delay feedback loops (18/38 ns
  and 18/45 ns) and exact dense-Gaussian mid-slot checks at 10 ns & 50 ns for
  both 5 GHz and 20 MHz photodiode bandwidths.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.engineering_subslot import SubslotLabError
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore
from tests.p9_reference import dense_gaussian_condition
from tests.test_lab_p9_subslot import _two_branch_subslot_project

PERIOD = 40e-9


def _install_alloc_sentinel(monkeypatch: pytest.MonkeyPatch, limit_bytes: int) -> list[int]:
    """Fail immediately if np.zeros or np.eye tries to allocate > limit_bytes for a 2D array."""
    orig_zeros = np.zeros
    orig_eye = np.eye
    seen: list[int] = []

    def _guard_zeros(shape: Any, dtype: Any = float, *args: Any, **kwargs: Any) -> np.ndarray:
        if isinstance(shape, (tuple, list)) and len(shape) == 2:
            nbytes = int(shape[0]) * int(shape[1]) * np.dtype(dtype).itemsize
            seen.append(nbytes)
            if nbytes > limit_bytes:
                raise AssertionError(
                    f"Oversized np.zeros{tuple(shape)} ({nbytes} B > {limit_bytes} B) allocated "
                    "before budget check!"
                )
        return orig_zeros(shape, dtype, *args, **kwargs)

    def _guard_eye(
        N: int, M: int | None = None, k: int = 0, dtype: Any = float, *args: Any, **kwargs: Any
    ) -> np.ndarray:
        cols = N if M is None else M
        nbytes = int(N) * int(cols) * np.dtype(dtype).itemsize
        seen.append(nbytes)
        if nbytes > limit_bytes:
            raise AssertionError(
                f"Oversized np.eye({N}, {cols}) ({nbytes} B > {limit_bytes} B) allocated "
                "before budget check!"
            )
        return orig_eye(N, M, k, dtype, *args, **kwargs)

    monkeypatch.setattr(np, "zeros", _guard_zeros)
    monkeypatch.setattr(np, "eye", _guard_eye)
    return seen


@pytest.mark.parametrize(
    ("budget_bytes", "sample_rate_hz", "expected_n"),
    [
        (1_000_000, 10e9, 400),  # 400^2 * 8 = 1,280,000 > 1,000,000
        (67_108_864, 75e9, 3000),  # 3000^2 * 8 = 72,000,000 > 67,108,864
    ],
)
def test_u1_coherent_filter_matrix_budget_checked_before_alloc(
    monkeypatch: pytest.MonkeyPatch,
    budget_bytes: int,
    sample_rate_hz: float,
    expected_n: int,
) -> None:
    """Coherent 2-slot fixture must reject oversized filter/cov matrices BEFORE allocating."""
    doc = _two_branch_subslot_project(slots=2, seed=7)
    doc["project"]["run_defaults"]["budget_bytes"] = int(budget_bytes)
    doc["engineering"]["time_base"]["sample_rate_hz"] = float(sample_rate_hz)

    run = prepare_engineering_run(doc)
    sess = open_session(run)
    _install_alloc_sentinel(monkeypatch, int(budget_bytes))

    with pytest.raises(SubslotLabError) as exc:
        advance(sess, unit="slot")
    assert exc.value.code == "subslot_budget_exceeded"
    details = exc.value.details or {}
    assert int(details["needed_bytes"]) >= expected_n * expected_n * 8
    assert int(details["budget_bytes"]) == int(budget_bytes)
    # Session must remain completely uncommitted after rejection.
    assert sess.completed_slots == 0
    assert sess.engineering_state.subslot_state is None


def test_u1_normal_budget_succeeds_without_false_rejection() -> None:
    """Normal budget (64 MB at 1 GS/s, n=40) must execute cleanly."""
    doc = _two_branch_subslot_project(slots=2, seed=7)
    doc["project"]["run_defaults"]["budget_bytes"] = 67_108_864
    doc["engineering"]["time_base"]["sample_rate_hz"] = 1e9
    tr = advance(open_session(prepare_engineering_run(doc)), unit="slot")
    assert tr.session.completed_slots == 1
    assert tr.engineering["visible"]["status"] == "available"


def test_u1_squeezed_and_joint_noise_budget_checked_before_alloc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Squeezed + shared AR(1) noise with small budget must reject BEFORE oversized alloc."""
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
    doc = _two_branch_subslot_project(slots=2, seed=7, joint_noise=noise)
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] == "probe_src":
            inst["kind"] = "squeezed"
            inst["params"] = {"r": 0.5, "phi": 0.0}
    doc["project"]["run_defaults"]["budget_bytes"] = 1_000_000
    doc["engineering"]["time_base"]["sample_rate_hz"] = 10e9

    run = prepare_engineering_run(doc)
    sess = open_session(run)
    _install_alloc_sentinel(monkeypatch, 1_000_000)

    with pytest.raises(SubslotLabError) as exc:
        advance(sess, unit="slot")
    assert exc.value.code == "subslot_budget_exceeded"
    assert sess.completed_slots == 0


def test_u1_event_path_budget_checked_before_alloc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-slot event path must also reject BEFORE allocating oversized matrices."""
    doc = _two_branch_subslot_project(slots=2, seed=7)
    doc["project"]["run_defaults"]["budget_bytes"] = 1_000_000
    doc["engineering"]["time_base"]["sample_rate_hz"] = 10e9

    run = prepare_engineering_run(doc)
    sess = open_session(run)
    _install_alloc_sentinel(monkeypatch, 1_000_000)

    with pytest.raises(SubslotLabError) as exc:
        for _ in range(15):
            sess = advance(sess, unit="event").session
    assert exc.value.code == "subslot_budget_exceeded"


def _two_way_feedback_doc(
    *,
    gain1: float,
    gain2: float,
    driver_delay_1_s: float = 5e-9,
    driver_delay_2_s: float = 5e-9,
    bandwidth_hz: float = 5e9,
    slots: int = 3,
    seed: int = 7,
) -> dict[str, Any]:
    """Two-way positive-delay loop: HD1 [0,8)->PM1(hd2), HD2 [20,28)->PM2(hd1)."""
    doc = _two_branch_subslot_project(
        gain=gain1,
        offset=0.0,
        bandwidth_hz=bandwidth_hz,
        slots=slots,
        seed=seed,
        chain_delivery_s=2e-9,
        compute_delay_s=3e-9,
        driver_delay_s=driver_delay_1_s,
    )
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

    # Replace legacy hd2 receiver with explicit signal_graph branch 2.
    doc["engineering"]["receivers"].pop("hd2", None)
    doc["engineering"]["windows"] = [
        {"name": "early", "start_s": 0.0, "stop_s": 8e-9, "integration": "rectangular"},
        {"name": "second", "start_s": 20e-9, "stop_s": 28e-9, "integration": "rectangular"},
    ]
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
                    "bandwidth_hz": bandwidth_hz,
                },
            },
            {
                "id": "pd2_p",
                "kind": "photodiode",
                "params": {
                    "responsivity_a_per_w": 1.0,
                    "polarity": 1,
                    "reference_plane": "pd_output",
                    "bandwidth_hz": bandwidth_hz,
                },
            },
            {"id": "diff2", "kind": "differential_amplifier", "params": {"gain": 1.0}},
            {
                "id": "integ2",
                "kind": "integrator",
                "params": {
                    "windows": [
                        {
                            "name": "second",
                            "start_s": 20e-9,
                            "stop_s": 28e-9,
                            "integration": "rectangular",
                        }
                    ]
                },
            },
            {
                "id": "ctrl2",
                "kind": "linear_controller",
                "params": {"gain": gain2, "offset": 0.0, "computation_delay_s": 3e-9},
            },
            {
                "id": "drv2",
                "kind": "phase_driver",
                "params": {"delay_s": driver_delay_2_s, "hold": "event_hold"},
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
    return doc


@pytest.mark.parametrize(
    ("driver_delay_2_s", "expected_s0_second_eff"),
    [
        (5e-9, 38e-9),  # [20,28) -> 30 deliver -> 33 compute -> 38 drive (slot 0)
        (12e-9, 45e-9),  # [20,28) -> 30 deliver -> 33 compute -> 45 drive (slot 1)
    ],
)
def test_u2_two_way_positive_delay_feedback_three_slots(
    tmp_path: Path,
    driver_delay_2_s: float,
    expected_s0_second_eff: float,
) -> None:
    """Two-way loop across 3 slots matches zero-gain diff + exact drive schedule + SQLite resume."""
    gain1, gain2 = 0.5, 0.25
    bw = 5e9
    doc_on = _two_way_feedback_doc(
        gain1=gain1,
        gain2=gain2,
        driver_delay_1_s=5e-9,
        driver_delay_2_s=driver_delay_2_s,
        bandwidth_hz=bw,
        slots=3,
        seed=7,
    )
    doc_off = _two_way_feedback_doc(
        gain1=0.0,
        gain2=0.0,
        driver_delay_1_s=5e-9,
        driver_delay_2_s=driver_delay_2_s,
        bandwidth_hz=bw,
        slots=3,
        seed=7,
    )
    run_on = prepare_engineering_run(doc_on)
    run_off = prepare_engineering_run(doc_off)

    s_on = open_session(run_on)
    s_off = open_session(run_off)
    trs_on = []
    trs_off = []
    for _ in range(3):
        t_on = advance(s_on, unit="slot")
        t_off = advance(s_off, unit="slot")
        trs_on.append(t_on)
        trs_off.append(t_off)
        s_on = t_on.session
        s_off = t_off.session

    # Collect all applied drives across 3 slots.
    drives: list[dict[str, Any]] = []
    for tr in trs_on:
        for ev in tr.engineering["subslot_schedule"]["ordered_events"]:
            if ev.get("kind") == "drive":
                drives.append(dict(ev))
    pm1_times = sorted(float(e["time_s"]) for e in drives if e["target"] == "pm1.theta")
    pm2_times = sorted(float(e["time_s"]) for e in drives if e["target"] == "pm2.theta")
    assert math.isclose(pm1_times[0], 18e-9, abs_tol=1e-15)
    assert math.isclose(pm2_times[0], expected_s0_second_eff, abs_tol=1e-15)
    # Check unique drive per target per source_slot.
    assert len({(e["target"], e["source_slot"]) for e in drives}) == len(drives)

    # Build exact piecewise delta_in per sample for hd1 (driven by pm2) & hd2 (driven by pm1).
    n = 40
    total_n = 3 * n
    pole = math.exp(-2.0 * math.pi * bw * 1e-9)
    rbar_hd1 = np.array([math.sqrt(2.0) * 1.5, 0.0], dtype=float)  # sig_src
    rbar_hd2 = np.array([math.sqrt(2.0) * 1.2, math.sqrt(2.0) * 0.4], dtype=float)  # probe_src

    def _theta_traj(target: str) -> np.ndarray:
        evs = sorted(
            [(float(e["time_s"]), float(e["value"])) for e in drives if e["target"] == target]
        )
        out = np.zeros(total_n, dtype=float)
        cur = 0.0
        idx_e = 0
        for k in range(total_n):
            t_k = k * 1e-9
            while idx_e < len(evs) and evs[idx_e][0] <= t_k + 1e-15:
                cur = evs[idx_e][1]
                idx_e += 1
            out[k] = cur
        return out

    def _filter_diff(theta: np.ndarray, rbar: np.ndarray) -> np.ndarray:
        d_in = np.array(
            [
                (np.array([math.cos(-th), math.sin(-th)]) - np.array([1.0, 0.0])) @ rbar
                for th in theta
            ]
        )
        y = np.zeros_like(d_in)
        cur = 0.0
        for k in range(total_n):
            cur = pole * cur + (1.0 - pole) * d_in[k]
            y[k] = cur
        return y

    wf_on_1 = np.concatenate(
        [
            [w for w in tr.engineering["waveforms"] if w["channel"] == "hd1"][0]["samples"][
                "reconstructed_v"
            ]
            for tr in trs_on
        ]
    )
    wf_off_1 = np.concatenate(
        [
            [w for w in tr.engineering["waveforms"] if w["channel"] == "hd1"][0]["samples"][
                "reconstructed_v"
            ]
            for tr in trs_off
        ]
    )
    wf_on_2 = np.concatenate(
        [
            [w for w in tr.engineering["waveforms"] if w["channel"] == "hd2"][0]["samples"][
                "reconstructed_v"
            ]
            for tr in trs_on
        ]
    )
    wf_off_2 = np.concatenate(
        [
            [w for w in tr.engineering["waveforms"] if w["channel"] == "hd2"][0]["samples"][
                "reconstructed_v"
            ]
            for tr in trs_off
        ]
    )
    exp_diff_1 = _filter_diff(_theta_traj("pm2.theta"), rbar_hd1)
    exp_diff_2 = _filter_diff(_theta_traj("pm1.theta"), rbar_hd2)
    assert float(np.max(np.abs((wf_on_1 - wf_off_1) - exp_diff_1))) < 1e-11
    assert float(np.max(np.abs((wf_on_2 - wf_off_2) - exp_diff_2))) < 1e-11

    # Verify SQLite close/reopen after slot 0 reproduces slot 1..2 identically.
    db = tmp_path / f"twoway_{int(driver_delay_2_s * 1e9)}.db"
    st = ExperimentStore(db)
    st.create_experiment("tw", run_on, engineering_run=run_on)
    bid = "tw/main"
    br = st.get_branch(bid, "tw")
    st.commit(
        {
            "experiment_id": "tw",
            "branch_id": bid,
            "commit_id": br["commit_id"],
            "version": br["version"],
        },
        trs_on[0],
    )
    st.close()
    st2 = ExperimentStore(db)
    s_rec = st2.load_committed(bid)
    rec_1 = advance(s_rec, unit="slot")
    rec_2 = advance(rec_1.session, unit="slot")
    st2.close()
    for ch in ("hd1", "hd2"):
        for sl, tr_ref, tr_got in ((1, trs_on[1], rec_1), (2, trs_on[2], rec_2)):
            a = [w for w in tr_ref.engineering["waveforms"] if w["channel"] == ch][0]["samples"][
                "reconstructed_v"
            ]
            b = [w for w in tr_got.engineering["waveforms"] if w["channel"] == ch][0]["samples"][
                "reconstructed_v"
            ]
            assert np.allclose(a, b, atol=1e-13), f"ch={ch} slot={sl} SQLite resume mismatch"


@pytest.mark.parametrize("hd1_bw_hz", [5e9, 20e6])
def test_u2_mid_slot_dense_gaussian_both_bandwidths(hd1_bw_hz: float) -> None:
    """Mid-slot posteriors at 10 ns and 50 ns match dense Gaussian for 5 GHz and 20 MHz HD1."""
    doc = _two_branch_subslot_project(gain=0.0, offset=0.0, bandwidth_hz=5e9, slots=2, seed=7)
    # Configure HD1 bandwidth directly on BOTH photodiodes (pd1_m and pd1_p).
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] in ("pd1_m", "pd1_p"):
            dev["params"]["bandwidth_hz"] = float(hd1_bw_hz)

    run = prepare_engineering_run(doc)
    s = open_session(run)

    # Capture mid-slot 10 ns (slot 0) and 50 ns (slot 1) transitions.
    mid_10: Any = None
    mid_50: Any = None
    tr_s0_close: Any = None
    while s.completed_slots < 2:
        tr = advance(s, unit="event")
        t_now = float(tr.session.engineering_state.state.time_s)
        if tr.engineering and tr.engineering.get("delivered_windows"):
            if mid_10 is None and math.isclose(t_now, 10e-9, abs_tol=1e-15):
                mid_10 = tr
            elif mid_50 is None and math.isclose(t_now, 50e-9, abs_tol=1e-15):
                mid_50 = tr
        if tr.session.completed_slots == 1 and tr_s0_close is None:
            tr_s0_close = tr
        s = tr.session

    assert mid_10 is not None and mid_50 is not None and tr_s0_close is not None

    n_full = 40
    var_sample = 0.5 * float(n_full)  # 20.0
    pole1 = math.exp(-2.0 * math.pi * hd1_bw_hz * 1e-9)
    pole2 = math.exp(-2.0 * math.pi * 5e9 * 1e-9)

    def _filter_mat(length: int, pole: float) -> np.ndarray:
        H = np.zeros((length, length), dtype=float)
        for k in range(length):
            for j in range(k + 1):
                H[k, j] = (1.0 - pole) * (pole ** (k - j))
        return H

    # Full 2-slot horizon: [u1 (0..79), u2 (0..79)].
    total_n = 2 * n_full
    H1 = _filter_mat(total_n, pole1)
    H2 = _filter_mat(total_n, pole2)
    mu_in = np.concatenate(
        [
            np.full(total_n, math.sqrt(2.0) * 1.5, dtype=float),
            np.full(total_n, math.sqrt(2.0) * 1.2, dtype=float),
        ]
    )
    C_in = var_sample * np.eye(2 * total_n, dtype=float)
    M_y1 = np.hstack([H1, np.zeros_like(H1)])
    M_y2 = np.hstack([np.zeros_like(H2), H2])

    obs_rows: list[np.ndarray] = []
    obs_vals: list[float] = []

    def _check_cutoff(tr_mid: Any, slot_idx: int, prefix_len: int) -> None:
        for w in tr_mid.engineering["delivered_windows"]:
            ch = w["channel"]
            row = np.zeros(2 * total_n, dtype=float)
            M_ch = M_y1 if ch == "hd1" else M_y2
            for gidx, wt in zip(w["sample_ids"], w["weights"], strict=True):
                row += float(wt) * M_ch[int(gidx), :]
            obs_rows.append(row)
            obs_vals.append(float(w["value"]))

        vis = tr_mid.engineering["visible"]
        assert vis["status"] == "available"
        sl0 = slot_idx * n_full
        sl_end = sl0 + prefix_len
        q_rows: list[np.ndarray] = []
        for aid in vis["active_ids"]:
            r_vec = np.zeros(2 * total_n, dtype=float)
            if aid == f"mode:hd1:s{slot_idx}":
                r_vec[sl0:sl_end] = 1.0 / float(prefix_len)
            elif aid == f"mode:hd2:s{slot_idx}":
                r_vec[total_n + sl0 : total_n + sl_end] = 1.0 / float(prefix_len)
            elif aid == f"tail:hd1:s{slot_idx}":
                r_vec[:] = M_y1[sl_end - 1, :]
            elif aid == f"tail:hd2:s{slot_idx}":
                r_vec[:] = M_y2[sl_end - 1, :]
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
        assert float(np.max(np.abs(np.asarray(vis["mean"]) - ref_mu[:nq]))) < 1e-12
        assert float(np.max(np.abs(np.asarray(vis["covariance"]) - ref_cov[:nq, :nq]))) < 1e-12

    _check_cutoff(mid_10, slot_idx=0, prefix_len=10)
    # Also add remaining slot-0 delivered observations before checking slot-1 50 ns.
    for w in tr_s0_close.engineering["delivered_windows"]:
        ch = w["channel"]
        row = np.zeros(2 * total_n, dtype=float)
        M_ch = M_y1 if ch == "hd1" else M_y2
        for gidx, wt in zip(w["sample_ids"], w["weights"], strict=True):
            row += float(wt) * M_ch[int(gidx), :]
        obs_rows.append(row)
        obs_vals.append(float(w["value"]))
    _check_cutoff(mid_50, slot_idx=1, prefix_len=10)
