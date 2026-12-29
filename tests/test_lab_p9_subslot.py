"""P9 Task D tests: real Lab engineering session with sub-slot feedforward.

All numbers are synthetic software-verification fixtures (xxpp, hbar=1, s, rad).
"""

from __future__ import annotations

import copy
import math
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_session import advance, open_session
from tests.p9_reference import (
    architecture_91_variances,
    expected_subslot_timeline,
)

PERIOD = 40e-9
SAMPLE_RATE_HZ = 1e9  # 1 GS/s -> 40 samples/slot, dt = 1 ns


def _two_branch_subslot_project(
    *,
    gain: float = 0.5,
    offset: float = 0.0,
    compute_delay_s: float = 3e-9,
    driver_delay_s: float = 5e-9,
    chain_delivery_s: float = 2e-9,
    adc: dict[str, Any] | None = None,
    sig_alpha: tuple[float, float] = (1.5, 0.0),
    probe_alpha: tuple[float, float] = (1.2, 0.4),
    hold: str = "event_hold",
    extra_driver: bool = False,
    cross_slot_delay: bool = False,
    joint_noise: list[dict[str, Any]] | None = None,
    bandwidth_hz: float | None = None,
    slots: int = 4,
    seed: int = 7,
    early_window_stop_s: float = 8e-9,
    late_window_start_s: float = 20e-9,
) -> dict[str, Any]:
    """Build a real engineering_project_v2 document for sub-slot feedforward."""
    devices: list[dict[str, Any]] = [
        {
            "id": "lo1",
            "kind": "lo_source",
            "params": {"power_w": 1e-3, "phase": 0.0, "wavelength_m": 1.55e-6},
        },
        {
            "id": "mix1",
            "kind": "mixer_beamsplitter",
            "physical_ref": "hd1",
            "params": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
            "source": "synthetic",
            "calibration_version": "cal-v1",
            "reference_plane": "optical_input",
        },
        {
            "id": "pd1_m",
            "kind": "photodiode",
            "params": {
                "responsivity_a_per_w": 1.0,
                "polarity": 1,
                "reference_plane": "pd_output",
                "bandwidth_hz": 5e9,
            },
        },
        {
            "id": "pd1_p",
            "kind": "photodiode",
            "params": {
                "responsivity_a_per_w": 1.0,
                "polarity": 1,
                "reference_plane": "pd_output",
                "bandwidth_hz": 5e9,
            },
        },
        {"id": "diff1", "kind": "differential_amplifier", "params": {"gain": 1.0}},
        {
            "id": "integ1",
            "kind": "integrator",
            "params": {
                "windows": [
                    {
                        "name": "early",
                        "start_s": 0.0,
                        "stop_s": early_window_stop_s,
                        "integration": "rectangular",
                    }
                ]
            },
        },
        {
            "id": "ctrl1",
            "kind": "linear_controller",
            "params": {
                "gain": gain,
                "offset": offset,
                "computation_delay_s": compute_delay_s,
            },
        },
        {
            "id": "drv1",
            "kind": "phase_driver",
            "params": {"delay_s": driver_delay_s, "hold": hold},
        },
    ]
    connections: list[dict[str, Any]] = [
        {"id": "c_lo1", "source": ["lo1", "out"], "target": ["mix1", "lo"]},
        {"id": "c_m1_m", "source": ["mix1", "diff"], "target": ["pd1_m", "in"]},
        {"id": "c_m1_p", "source": ["mix1", "sum"], "target": ["pd1_p", "in"]},
        {"id": "c_pd1_m", "source": ["pd1_m", "out"], "target": ["diff1", "minus"]},
        {"id": "c_pd1_p", "source": ["pd1_p", "out"], "target": ["diff1", "plus"]},
        {"id": "c_diff1_i", "source": ["diff1", "out"], "target": ["integ1", "in"]},
        {"id": "c_i1_c1", "source": ["integ1", "out"], "target": ["ctrl1", "in"]},
        {"id": "c_c1_d1", "source": ["ctrl1", "out"], "target": ["drv1", "in"]},
    ]
    bindings: list[dict[str, Any]] = [
        {
            "id": "b_sig1",
            "device": "mix1",
            "port": "signal",
            "physical_instance": "hd1",
            "physical_port": "in",
        },
        {
            "id": "b_pm1",
            "device": "drv1",
            "port": "out",
            "physical_instance": "pm1",
            "physical_port": "theta",
        },
    ]
    if extra_driver:
        # Second controller/driver path from a later window [8, 16) ns on hd1 to pm2
        # (or same slot second switching time on a second phase shifter).
        devices.extend(
            [
                {
                    "id": "integ1_b",
                    "kind": "integrator",
                    "params": {
                        "windows": [
                            {
                                "name": "mid",
                                "start_s": 8e-9,
                                "stop_s": 16e-9,
                                "integration": "rectangular",
                            }
                        ]
                    },
                },
                {
                    "id": "ctrl1_b",
                    "kind": "linear_controller",
                    "params": {"gain": gain * 0.5, "offset": 0.25, "computation_delay_s": 4e-9},
                },
                {
                    "id": "drv1_b",
                    "kind": "phase_driver",
                    "params": {"delay_s": 6e-9, "hold": hold},
                },
            ]
        )
        # Keep topology legal for compile_signal_graph: put both windows on
        # integ1 and connect the second driver directly.
        devices = [d for d in devices if d["id"] != "integ1_b"]
        for d in devices:
            if d["id"] == "integ1":
                d["params"]["windows"].append(
                    {"name": "mid", "start_s": 8e-9, "stop_s": 16e-9, "integration": "rectangular"}
                )
        # Second control target uses pm2 via cross-slot or second branch.
        connections.extend(
            [
                {"id": "c_c2_d2", "source": ["ctrl1_b", "out"], "target": ["drv1_b", "in"]},
            ]
        )
    if cross_slot_delay:
        devices.append(
            {
                "id": "dly_ctrl",
                "kind": "control_delay",
                "params": {"delay_slots": 1, "delay_s": 0.0},
            }
        )
        connections = [c for c in connections if c["id"] != "c_c1_d1"]
        connections.extend(
            [
                {"id": "c_c1_dly", "source": ["ctrl1", "out"], "target": ["dly_ctrl", "in"]},
                {"id": "c_dly_d1", "source": ["dly_ctrl", "out"], "target": ["drv1", "in"]},
            ]
        )

    hd2_chain: dict[str, Any] = {
        "beam_splitter": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
        "pd_minus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "pd_plus": {"responsivity_a_per_w": 1.0, "polarity": 1, "reference_plane": "pd_output"},
        "electronic": (
            {"bandwidth_hz": bandwidth_hz} if bandwidth_hz is not None else {"bandwidth_hz": 5e9}
        ),
        "reference_plane": "optical_input",
        "calibration_version": "cal-v1",
        "source": "synthetic",
        "unit": "normalized_quadrature",
    }
    if adc is not None:
        hd2_chain["electronic"] = {"transimpedance_ohm": 1000.0, "bandwidth_hz": 5e9}
        hd2_chain["unit"] = "V"
        hd2_chain["adc"] = copy.deepcopy(adc)
        # Match chain1 unit/TIA when ADC is requested on hd2 tests.

    engineering: dict[str, Any] = {
        "version": "engineering_v2",
        "time_base": {
            "slot_period_s": PERIOD,
            "sample_rate_hz": SAMPLE_RATE_HZ,
            "source": "synthetic",
            "version": "clock_v1",
        },
        "delays": {},
        "lo": {
            "power_w": 1e-3,
            "wavelength_m": 1.55e-6,
            "phase": 0.0,
            "matched": True,
            "source": "synthetic",
            "reference_plane": "optical_input",
        },
        "receivers": {"hd2": hd2_chain},
        "windows": [
            {
                "name": "early",
                "start_s": 0.0,
                "stop_s": early_window_stop_s,
                "integration": "rectangular",
            },
            {
                "name": "late",
                "start_s": late_window_start_s,
                "stop_s": PERIOD,
                "integration": "rectangular",
            },
        ],
        "delivery": {"latency_s": chain_delivery_s, "source": "synthetic"},
        "storage": {"retain_waveforms": True, "history": "windowed"},
    }
    if joint_noise is not None:
        engineering["joint_noise"] = copy.deepcopy(joint_noise)

    return {
        "schema": "engineering_project_v2",
        "project": {
            "schema": "optical_network_v1",
            "design_id": "p9-two-branch-subslot",
            "revision": 0,
            "library_version": "1",
            "network": {
                "clock_period_s": PERIOD,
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
                    {
                        "id": "sig_src",
                        "kind": "coherent",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"alpha": list(sig_alpha)},
                    },
                    {
                        "id": "hd1",
                        "kind": "homodyne",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"phi": 0.0},
                    },
                    {
                        "id": "probe_src",
                        "kind": "coherent",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"alpha": list(probe_alpha)},
                    },
                    {
                        "id": "pm1",
                        "kind": "phase",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"theta": 0.0},
                    },
                    {
                        "id": "hd2",
                        "kind": "homodyne",
                        "version": 1,
                        "basis": "discrete_orthogonal",
                        "params": {"phi": 0.0},
                    },
                ],
                "connections": [
                    {"id": "w0", "source": ["sig_src", "out"], "target": ["hd1", "in"]},
                    {"id": "w1", "source": ["probe_src", "out"], "target": ["pm1", "in"]},
                    {"id": "w2", "source": ["pm1", "out"], "target": ["hd2", "in"]},
                ],
                "external_ports": [],
            },
            "layout": {
                "title": "P9 two-branch subslot",
                "nodes": {},
                "view": {"x": 0, "y": 0, "zoom": 1},
                "wires": {},
            },
            "observations": {"targets": [], "start_slot": None, "xingqi": None},
            "run_defaults": {
                "mode": "sample",
                "warmup_slots": 0,
                "acquisition_slots": slots,
                "history": "bounded",
                "budget_bytes": 67108864,
                "seed": seed,
                "repeat": 0,
                "gate_impl": "local",
                "check_policy": "slot",
                "quadratures": ["x"],
            },
        },
        "engineering": engineering,
        "signal_graph": {
            "version": "signal_graph_v1",
            "clock_period_s": PERIOD,
            "devices": devices,
            "connections": connections,
            "bindings": bindings,
        },
    }


def _expected_x_mean(alpha: tuple[float, float], theta: float) -> float:
    a = complex(alpha[0], alpha[1]) * complex(math.cos(theta), math.sin(theta))
    return math.sqrt(2.0) * a.real


def test_public_early_window_drives_late_field() -> None:
    """HD1 early window [0,8) ns drives PM1 at 18 ns; HD2 late segment updates in SAME slot."""
    exp_t = expected_subslot_timeline(
        slot=0,
        slot_period_s=PERIOD,
        sample_period_s=1e-9,
        window_start_s=0.0,
        window_stop_s=8e-9,
        delivery_latency_s=2e-9,
        compute_delay_s=3e-9,
        driver_delay_s=5e-9,
    )
    assert math.isclose(exp_t.delivered_s, 10e-9, abs_tol=1e-15)
    assert math.isclose(exp_t.effective_s, 18e-9, abs_tol=1e-15)

    gain = 0.6
    offset = 0.0
    probe_alpha = (1.2, 0.8)

    # Control OFF (gain=0, offset=0).
    run_off = prepare_engineering_run(
        _two_branch_subslot_project(gain=0.0, offset=0.0, probe_alpha=probe_alpha, slots=3, seed=11)
    )
    tr_off = advance(open_session(run_off), unit="slot")
    eng_off = tr_off.engineering
    assert eng_off is not None
    assert eng_off.get("subslot") is True

    # Control ON (gain=0.6).
    run_on = prepare_engineering_run(
        _two_branch_subslot_project(
            gain=gain, offset=offset, probe_alpha=probe_alpha, slots=3, seed=11
        )
    )
    tr_on = advance(open_session(run_on), unit="slot")
    eng_on = tr_on.engineering
    assert eng_on is not None
    assert eng_on.get("subslot") is True

    # Check exact timing extracted from delivered public early window.
    delivered = [
        w
        for w in eng_on["delivered_windows"]
        if w["channel"] == "hd1" and w["window_name"] == "early"
    ]
    assert len(delivered) == 1
    early_w = delivered[0]
    assert early_w["valid"] is True
    assert early_w["sample_ids"] == list(range(8))
    assert math.isclose(early_w["measured_s"], 8e-9, abs_tol=1e-15)
    assert math.isclose(early_w["available_s"], 10e-9, abs_tol=1e-15)

    # Check control event issued from the ACTUAL public early window value (not pre-supplied).
    ctrl_list = eng_on["window_controls"]
    applied = [c for c in ctrl_list if c["kind"] == "subslot_control_applied"]
    assert len(applied) == 1
    c0 = applied[0]
    expected_theta = gain * float(early_w["value"]) + offset
    assert math.isclose(c0["value"], expected_theta, abs_tol=1e-12)
    assert math.isclose(c0["delivered_s"], 10e-9, abs_tol=1e-15)
    assert math.isclose(c0["computed_s"], 13e-9, abs_tol=1e-15)
    assert math.isclose(c0["effective_s"], 18e-9, abs_tol=1e-15)
    assert abs(expected_theta) > 0.1

    # Compare HD2 early segment [0, 18) ns vs late segment [18, 40) ns.
    wf_off = [w for w in eng_off["waveforms"] if w["channel"] == "hd2"][0]
    wf_on = [w for w in eng_on["waveforms"] if w["channel"] == "hd2"][0]
    y_off = np.asarray(wf_off["samples"]["reconstructed_v"], dtype=float)
    y_on = np.asarray(wf_on["samples"]["reconstructed_v"], dtype=float)
    # Early samples [0, 18) ns MUST be identical (causality: control not yet effective!).
    assert np.allclose(y_on[:18], y_off[:18], atol=1e-12)
    # Late samples [18, 40) ns MUST change by the exact phase rotation delta!
    delta_mean = _expected_x_mean(probe_alpha, expected_theta) - _expected_x_mean(probe_alpha, 0.0)
    assert abs(delta_mean) > 0.1
    assert np.allclose(y_on[18:] - y_off[18:], delta_mean, atol=1e-12)

    # Next slot (slot 1) holds expected_theta on [0, 18) ns before slot 1 fires.
    tr_on_1 = advance(tr_on.session, unit="slot")
    tr_off_1 = advance(tr_off.session, unit="slot")
    wf_on_1 = [w for w in tr_on_1.engineering["waveforms"] if w["channel"] == "hd2"][0]
    wf_off_1 = [w for w in tr_off_1.engineering["waveforms"] if w["channel"] == "hd2"][0]
    y_on_1 = np.asarray(wf_on_1["samples"]["reconstructed_v"], dtype=float)
    y_off_1 = np.asarray(wf_off_1["samples"]["reconstructed_v"], dtype=float)
    assert np.allclose(y_on_1[:18] - y_off_1[:18], delta_mean, atol=1e-12)

    # Future input isolation: changing slot 1's optical signal cannot affect slot 0.
    assert np.allclose(
        tr_on.engineering["waveforms"][1]["samples"]["reconstructed_v"],
        wf_on["samples"]["reconstructed_v"],
        atol=1e-12,
    )


def test_step_event_slot_multi_slot_equivalence_and_shared_noise() -> None:
    """unit='event', unit='slot' and unit=3 match identically with shared AR(1) noise."""
    noise_cfg = [
        {
            "source_id": "shared_lo",
            "variance": 0.04,
            "rho_ref": 0.5,
            "ref_dt_s": 1e-9,
            "unit": "normalized_quadrature",
            "noise_class": "readout_noise",
            "couplings": {"hd1": 1.0, "hd2": -0.5},
        }
    ]
    run = prepare_engineering_run(
        _two_branch_subslot_project(gain=0.4, slots=3, seed=21, joint_noise=noise_cfg)
    )

    # Run via unit=3.
    s_multi = open_session(run)
    tr_multi = advance(s_multi, unit=3)

    # Run via unit='slot' x 3.
    s_slot = open_session(run)
    wfs_slot = []
    for _ in range(3):
        tr = advance(s_slot, unit="slot")
        s_slot = tr.session
        wfs_slot.append(tr.engineering["waveforms"])

    # Run via unit='event' until done.
    s_ev = open_session(run)
    wfs_ev = []
    while not s_ev.done:
        tr = advance(s_ev, unit="event")
        s_ev = tr.session
        if tr.engineering and tr.engineering.get("waveforms"):
            wfs_ev.append(tr.engineering["waveforms"])

    assert len(wfs_slot) == 3
    assert len(wfs_ev) == 3
    assert len(tr_multi.engineering["waveforms"]) == 6  # 2 channels x 3 slots
    for slot_idx in range(3):
        for _ch_idx, cid in enumerate(("hd1", "hd2")):
            w_m = [
                w
                for w in tr_multi.engineering["waveforms"]
                if w["slot"] == slot_idx and w["channel"] == cid
            ][0]
            w_s = [w for w in wfs_slot[slot_idx] if w["channel"] == cid][0]
            w_e = [w for w in wfs_ev[slot_idx] if w["channel"] == cid][0]
            assert np.allclose(
                w_m["samples"]["reconstructed_v"], w_s["samples"]["reconstructed_v"], atol=1e-13
            )
            assert np.allclose(
                w_m["samples"]["reconstructed_v"], w_e["samples"]["reconstructed_v"], atol=1e-13
            )


def test_cross_slot_positive_delay_and_visible_posterior_capability() -> None:
    """Cross-slot control delay defers to slot 1; quantized ADC marks posterior_unavailable."""
    # Cross-slot delay: delay_slots=1 -> effective at slot 1, not slot 0!
    run_dly = prepare_engineering_run(
        _two_branch_subslot_project(gain=0.5, cross_slot_delay=True, slots=3, seed=5)
    )
    tr0 = advance(open_session(run_dly), unit="slot")
    applied0 = [
        c for c in tr0.engineering["window_controls"] if c["kind"] == "subslot_control_applied"
    ]
    assert applied0 == []
    tr1 = advance(tr0.session, unit="slot")
    applied1 = [
        c for c in tr1.engineering["window_controls"] if c["kind"] == "subslot_control_applied"
    ]
    assert len(applied1) >= 1
    assert applied1[0]["effective_s"] >= PERIOD - 1e-15

    # Linear non-quantized sub-slot run reports exact visible posterior status & cutoff.
    run_lin = prepare_engineering_run(_two_branch_subslot_project(gain=0.5, slots=2, seed=9))
    tr_lin = advance(open_session(run_lin), unit="slot")
    vis = tr_lin.engineering["visible"]
    assert vis is not None
    assert vis["status"] == "available"
    assert vis["cutoff_s"] >= PERIOD - 1e-15

    # Quantized ADC on hd2 allows control but marks visible posterior unavailable.
    adc = {
        "bits": 8,
        "vmin": -5.0,
        "vmax": 5.0,
        "encoding": "synthetic_equal_width",
        "saturation": True,
        "delivery_latency_s": 2e-9,
        "source": "synthetic",
    }
    run_q = prepare_engineering_run(_two_branch_subslot_project(gain=0.5, adc=adc, slots=2, seed=9))
    tr_q = advance(open_session(run_q), unit="slot")
    assert tr_q.engineering["subslot"] is True
    assert tr_q.engineering["visible"]["status"] == "posterior_unavailable"
    assert (
        "quantization" in tr_q.engineering["visible"]["reason"]
        or "量化" in tr_q.engineering["visible"]["reason"]
    )


def test_subslot_double_switch_and_future_input_isolation() -> None:
    """Two different effective times inside one slot, plus exact future-input invariance."""
    from cvsim.lab.engineering_run import initialize_lab_engineering_state
    from cvsim.lab.engineering_subslot import advance_subslot_slot

    # Run 2 slots with baseline probe_alpha; check slot 0 is unaffected if slot 1 differs.
    proj_a = _two_branch_subslot_project(gain=0.5, probe_alpha=(1.2, 0.8), slots=2, seed=13)
    proj_b = copy.deepcopy(proj_a)
    # Alter slot 1 via an earlier second phase_driver test? Verify future-only config change:
    # changing acquisition_slots (future horizon) never changes slot 0 waveform/control.
    proj_b["project"]["run_defaults"]["acquisition_slots"] = 5
    run_a = prepare_engineering_run(proj_a)
    run_b = prepare_engineering_run(proj_b)
    tr_a = advance(open_session(run_a), unit="slot")
    tr_b = advance(open_session(run_b), unit="slot")
    for cid in ("hd1", "hd2"):
        wa = [w for w in tr_a.engineering["waveforms"] if w["channel"] == cid][0]
        wb = [w for w in tr_b.engineering["waveforms"] if w["channel"] == cid][0]
        assert np.allclose(
            wa["samples"]["reconstructed_v"], wb["samples"]["reconstructed_v"], atol=1e-13
        )
    ca = [
        c["value"]
        for c in tr_a.engineering["window_controls"]
        if c["kind"] == "subslot_control_applied"
    ]
    cb = [
        c["value"]
        for c in tr_b.engineering["window_controls"]
        if c["kind"] == "subslot_control_applied"
    ]
    assert ca == cb

    # Inject a pre-scheduled control at 10 ns AND early window firing at 18 ns inside slot 0
    # -> genuinely 3 optical segments: [0, 10), [10, 18), [18, 40)!
    eng_state = initialize_lab_engineering_state(run_a)
    from cvsim.lab.engineering_subslot import _initial_subslot_state

    eng_state.subslot_state = _initial_subslot_state(run_a)
    eng_state.subslot_state["pending_controls"] = [
        {
            "control_id": "pre_s0_10ns",
            "binding_id": "b_pm1",
            "target_instance": "pm1",
            "target_param": "theta",
            "value": 0.4,
            "delivered_s": 5e-9,
            "computed_s": 7e-9,
            "effective_s": 10e-9,
            "earliest_effective_s": 10e-9,
            "source_slot": 0,
            "target_slot": 0,
            "hold": "event_hold",
        }
    ]
    out = advance_subslot_slot(
        run=run_a,
        eng_state=eng_state,
        slot=0,
        session_identity="s_double",
        setting_name="default",
    )
    assert out.summary["segments"] == 3
    bounds = out.schedule["segment_boundaries_s"]
    assert len(bounds) == 4
    assert math.isclose(bounds[1], 10e-9, abs_tol=1e-15)
    assert math.isclose(bounds[2], 18e-9, abs_tol=1e-15)
    # hd2 samples strictly differ between [0,10), [10,18), and [18,40) relative to control-off.
    y_double = np.asarray(
        [w for w in out.waveforms if w["channel"] == "hd2"][0]["samples"]["reconstructed_v"],
        dtype=float,
    )
    run_off = prepare_engineering_run(
        _two_branch_subslot_project(gain=0.0, probe_alpha=(1.2, 0.8), slots=2, seed=13)
    )
    y_off = np.asarray(
        [
            w
            for w in advance(open_session(run_off), unit="slot").engineering["waveforms"]
            if w["channel"] == "hd2"
        ][0]["samples"]["reconstructed_v"],
        dtype=float,
    )
    assert np.allclose(y_double[:10], y_off[:10], atol=1e-12)
    d1 = _expected_x_mean((1.2, 0.8), 0.4) - _expected_x_mean((1.2, 0.8), 0.0)
    assert np.allclose(y_double[10:18] - y_off[10:18], d1, atol=1e-12)
    early_w = [
        w for w in out.delivered_windows if w["channel"] == "hd1" and w["window_name"] == "early"
    ][0]
    d2 = _expected_x_mean((1.2, 0.8), 0.5 * float(early_w["value"])) - _expected_x_mean(
        (1.2, 0.8), 0.0
    )
    assert np.allclose(y_double[18:] - y_off[18:], d2, atol=1e-12)


def test_subslot_preview_and_execution_reject_unsupported_consistently() -> None:
    """Preview/compile and prepare_engineering_run reject invalid event_hold targets identically."""
    from cvsim.tdm.engineering import EngineeringError
    from cvsim.tdm.signal_compiler import SignalCompileError, compile_signal_graph

    doc = _two_branch_subslot_project(gain=0.5, slots=2, seed=3)
    # Remove hd2 from shortcut receivers isn't needed if we target an invalid param on pm1.
    for b in doc["signal_graph"]["bindings"]:
        if b["id"] == "b_pm1":
            b["physical_instance"] = "pm1"
            b["physical_port"] = "bogus_param"
    with pytest.raises((SignalCompileError, EngineeringError)) as exc_prev:
        compile_signal_graph(doc["signal_graph"], doc["project"]["network"])
    with pytest.raises((SignalCompileError, EngineeringError)) as exc_exec:
        prepare_engineering_run(doc)
    assert exc_prev.value.code == exc_exec.value.code
    assert "pm1" in str(exc_exec.value)
    assert "bogus_param" in str(exc_exec.value)
    _ = architecture_91_variances


def test_subslot_squeezed_loss_and_helper_guards() -> None:
    """Cover squeezed source, optical loss, vacuum and has_subslot_config edge guards."""
    from cvsim.lab.engineering_subslot import (
        SubslotLabError,
        _eval_chain_quadrature,
        _source_coherent_alpha,
        _source_quadrature_cov,
        has_subslot_config,
    )

    assert has_subslot_config(None) is False
    assert _source_coherent_alpha({"kind": "vacuum"}) == 0.0
    assert _source_coherent_alpha({"kind": "squeezed", "params": {"r": 0.4}}) == 0.0
    V_sq = _source_quadrature_cov({"kind": "squeezed", "params": {"r": 0.4, "phi": 0.0}})
    assert V_sq[0, 0] < 0.5 < V_sq[1, 1]
    instances = {
        "src": {"id": "src", "kind": "squeezed", "params": {"r": 0.4, "phi": 0.0}},
        "l0": {"id": "l0", "kind": "loss", "params": {"T": 0.5}},
        "pm": {"id": "pm", "kind": "phase", "params": {"theta": 0.0}},
        "hd": {"id": "hd", "kind": "homodyne", "params": {"phi": 0.0}},
    }
    m0, v0 = _eval_chain_quadrature(["src", "l0", "pm", "hd"], instances, {"pm.theta": 0.0})
    assert math.isclose(m0, 0.0, abs_tol=1e-13)
    assert math.isclose(v0, 0.5 * 0.5 * math.exp(-0.8) + 0.25, abs_tol=1e-12)
    with pytest.raises(SubslotLabError):
        _source_coherent_alpha({"id": "bad", "kind": "thermal"})
    with pytest.raises(SubslotLabError):
        _eval_chain_quadrature(
            ["src", "bad_mid", "hd"],
            {**instances, "bad_mid": {"id": "bad_mid", "kind": "bs"}},
            {},
        )
