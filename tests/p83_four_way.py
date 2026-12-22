"""P8.3 synthetic xingqi four-way feedback fixture and independent references.

All numbers are synthetic software-verification parameters.  The original
``tests/fixtures/p8/four_way_shared_lo.json`` is never modified: every helper
deep-copies it and constructs an explicit ``engineering_project_v2`` document
with a ``signal_graph_v1`` shared-LO splitter tree and four receiver chains.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tests.p8_reference import complex_beamsplitter, complex_phase

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
FOUR_WAY_FIXTURE = P8 / "four_way_shared_lo.json"
PERIOD = 40e-9
FULL_WINDOW = {
    "name": "full",
    "start_s": 0.0,
    "stop_s": PERIOD,
    "integration": "rectangular",
}
ARMS = ("A", "B", "C", "D")
ARM_DETECTORS = {arm: f"HD_{arm}" for arm in ARMS}
LO_POWER_W = 1e-3
LO_WAVELENGTH_M = 1.55e-6


def base_fixture() -> dict[str, Any]:
    """Return a fresh deep copy of the original v1 four-way fixture."""

    return json.loads(FOUR_WAY_FIXTURE.read_text(encoding="utf-8"))


def _arm_phase_map(
    arm_phases: Mapping[str, float] | Sequence[float] | None,
) -> dict[str, float]:
    if arm_phases is None:
        return dict.fromkeys(ARMS, 0.0)
    if isinstance(arm_phases, Mapping):
        return {arm: float(arm_phases.get(arm, 0.0)) for arm in ARMS}
    values = [float(item) for item in arm_phases]
    if len(values) != len(ARMS):
        raise ValueError("arm_phases 需要 4 个值")
    return dict(zip(ARMS, values, strict=True))


def _signal_graph(
    *,
    gain: float,
    offset: float,
    driver_delay_s: float,
    computation_delay_s: float,
    adc_delay_s: float,
    arm_phases: Mapping[str, float],
) -> dict[str, Any]:
    devices: list[dict[str, Any]] = [
        {
            "id": "lo",
            "kind": "lo_source",
            "params": {
                "power_w": LO_POWER_W,
                "phase": 0.0,
                "wavelength_m": LO_WAVELENGTH_M,
                "state_kind": "known_coherent",
                "source_id": "lo",
            },
        },
        {
            "id": "bs0",
            "kind": "optical_beamsplitter",
            "params": {"theta": -math.pi / 4.0, "phi": 0.0},
        },
        {
            "id": "bs1",
            "kind": "optical_beamsplitter",
            "params": {"theta": -math.pi / 4.0, "phi": 0.0},
        },
        {
            "id": "bs2",
            "kind": "optical_beamsplitter",
            "params": {"theta": -math.pi / 4.0, "phi": 0.0},
        },
    ]
    connections: list[dict[str, Any]] = [
        {"id": "lo_bs0", "source": ["lo", "out"], "target": ["bs0", "in0"]},
        {"id": "bs0_bs1", "source": ["bs0", "out0"], "target": ["bs1", "in0"]},
        {"id": "bs0_bs2", "source": ["bs0", "out1"], "target": ["bs2", "in0"]},
    ]
    # signal_graph_v1 requires every declared input to have an explicit
    # driver, so the unused splitter ports are driven by zero-power dark
    # sources; only ``lo`` carries the 1 mW synthetic LO.
    for bs_id in ("bs0", "bs1", "bs2"):
        dark_id = f"lo_dark_{bs_id}"
        devices.append(
            {
                "id": dark_id,
                "kind": "lo_source",
                "params": {
                    "power_w": 0.0,
                    "phase": 0.0,
                    "wavelength_m": LO_WAVELENGTH_M,
                        "state_kind": "known_coherent",
                    "source_id": dark_id,
                },
            }
        )
        connections.append(
            {
                "id": f"dark_{bs_id}",
                "source": [dark_id, "out"],
                "target": [bs_id, "in1"],
            }
        )
    splitter_outputs = {
        "A": ["bs1", "out0"],
        "B": ["bs1", "out1"],
        "C": ["bs2", "out0"],
        "D": ["bs2", "out1"],
    }
    bindings: list[dict[str, Any]] = []
    for arm in ARMS:
        detector = ARM_DETECTORS[arm]
        devices.append(
            {
                "id": f"ph_{arm}",
                "kind": "optical_phase",
                "params": {"theta": float(arm_phases[arm]), "polarity": 1},
            }
        )
        connections.append(
            {
                "id": f"bs_ph_{arm}",
                "source": splitter_outputs[arm],
                "target": [f"ph_{arm}", "in"],
            }
        )
        connections.append(
            {
                "id": f"ph_mix_{arm}",
                "source": [f"ph_{arm}", "out"],
                "target": [f"mix_{arm}", "lo"],
            }
        )
        devices.extend(
            [
                {
                    "id": f"mix_{arm}",
                    "kind": "mixer_beamsplitter",
                    "physical_ref": detector,
                    "params": {"T": 0.5, "phi": 0.0, "port_order": "signal_to_diff"},
                    "source": "synthetic",
                    "calibration_version": "synthetic-v1",
                    "reference_plane": "optical_input",
                },
                {
                    "id": f"pd_minus_{arm}",
                    "kind": "photodiode",
                    "params": {
                        "responsivity_a_per_w": 2e-8,
                        "polarity": 1,
                        "reference_plane": "pd_output",
                    },
                },
                {
                    "id": f"pd_plus_{arm}",
                    "kind": "photodiode",
                    "params": {
                        "responsivity_a_per_w": 2e-8,
                        "polarity": 1,
                        "reference_plane": "pd_output",
                    },
                },
                {
                    "id": f"diff_{arm}",
                    "kind": "differential_amplifier",
                    "params": {"gain": 1.0},
                },
                {
                    "id": f"tia_{arm}",
                    "kind": "transimpedance",
                    "params": {"transimpedance_ohm": 1000.0},
                },
                {
                    "id": f"filt_{arm}",
                    "kind": "linear_filter",
                    "params": {
                        "model": "single_pole",
                        "fc_hz": 1e8,
                        "dc_gain": 1.0,
                    },
                },
                {
                    "id": f"adc_{arm}",
                    "kind": "adc",
                    "params": {
                        "bits": 8,
                        "vmin": -5.0,
                        "vmax": 5.0,
                        "encoding": "synthetic_equal_width",
                        "saturation": True,
                        "delivery_latency_s": float(adc_delay_s),
                        "source": "synthetic",
                    },
                },
                {
                    "id": f"integ_{arm}",
                    "kind": "integrator",
                    "params": {
                        "windows": [copy.deepcopy(FULL_WINDOW)],
                        "calibration_version": "synthetic-v1",
                        "output_mode": "calibrated_analog",
                    },
                },
            ]
        )
        chain_connections = [
            (f"c_diff_{arm}", f"mix_{arm}", "diff", f"pd_minus_{arm}", "in"),
            (f"c_sum_{arm}", f"mix_{arm}", "sum", f"pd_plus_{arm}", "in"),
            (
                f"c_pdm_{arm}",
                f"pd_minus_{arm}",
                "out",
                f"diff_{arm}",
                "minus",
            ),
            (f"c_pdp_{arm}", f"pd_plus_{arm}", "out", f"diff_{arm}", "plus"),
            (f"c_diff_out_{arm}", f"diff_{arm}", "out", f"tia_{arm}", "in"),
            (f"c_tia_{arm}", f"tia_{arm}", "out", f"filt_{arm}", "in"),
            (f"c_filt_{arm}", f"filt_{arm}", "out", f"adc_{arm}", "in"),
            (f"c_adc_{arm}", f"adc_{arm}", "out", f"integ_{arm}", "in"),
        ]
        for conn_id, src, src_port, dst, dst_port in chain_connections:
            connections.append(
                {
                    "id": conn_id,
                    "source": [src, src_port],
                    "target": [dst, dst_port],
                }
            )
        bindings.append(
            {
                "id": f"b_sig_{arm}",
                "device": f"mix_{arm}",
                "port": "signal",
                "physical_instance": detector,
                "physical_port": "in",
            }
        )
    # Only arm A drives the feedback phase shifter inserted before HD_B.
    ctrl_params: dict[str, Any] = {"gain": float(gain), "offset": float(offset)}
    if float(computation_delay_s) != 0.0:
        ctrl_params["computation_delay_s"] = float(computation_delay_s)
    devices.extend(
        [
            {"id": "ctrl_A", "kind": "linear_controller", "params": ctrl_params},
            {
                "id": "drv_A",
                "kind": "phase_driver",
                "params": {
                    "delay_s": float(driver_delay_s),
                    "hold": "slot_hold",
                },
            },
        ]
    )
    connections.extend(
        [
            {
                "id": "c_integ_A",
                "source": ["integ_A", "out"],
                "target": ["ctrl_A", "in"],
            },
            {
                "id": "c_ctrl_A",
                "source": ["ctrl_A", "out"],
                "target": ["drv_A", "in"],
            },
        ]
    )
    bindings.append(
        {
            "id": "b_phase",
            "device": "drv_A",
            "port": "out",
            "physical_instance": "pm_fb",
            "physical_port": "theta",
        }
    )
    return {
        "version": "signal_graph_v1",
        "clock_period_s": PERIOD,
        "note": (
            "P8.3 星启版四路闭环合成夹具：单本振两级等分树、四路独立相移与接收链，"
            "HD_A 窗口驱动 HD_B 前的 pm_fb.theta"
        ),
        "devices": devices,
        "connections": connections,
        "bindings": bindings,
    }


def four_way_feedback_doc(
    *,
    slots: int = 6,
    gain: float = 2.0,
    offset: float = 0.0,
    driver_delay_s: float = 0.0,
    computation_delay_s: float = 0.0,
    adc_delay_s: float = 0.0,
    delivery_latency_s: float = 3e-9,
    quadratures: Sequence[str] = ("x", "p"),
    repeat: int = 0,
    arm_phases: Mapping[str, float] | Sequence[float] | None = None,
    pm_fb_theta: float = 0.0,
    retain_waveforms: bool = True,
    history: str = "windowed",
) -> dict[str, Any]:
    """Build an explicit engineering_project_v2 four-way closed-loop document."""

    doc = copy.deepcopy(base_fixture())
    phases = _arm_phase_map(arm_phases)
    project = doc["project"]
    project["run_defaults"]["acquisition_slots"] = int(slots)
    project["run_defaults"]["quadratures"] = list(quadratures)
    project["run_defaults"]["repeat"] = int(repeat)
    project["run_defaults"]["seed"] = 0
    network = project["network"]
    for instance in network["instances"]:
        if instance["id"] in ARM_DETECTORS.values():
            instance.setdefault("params", {})["phi"] = 0.0
    # Insert the feedback phase shifter between E_B.out and HD_B.in.
    if not any(item["id"] == "pm_fb" for item in network["instances"]):
        network["instances"].append(
            {
                "id": "pm_fb",
                "kind": "phase",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": float(pm_fb_theta)},
            }
        )
    rewired = False
    for conn in network["connections"]:
        if conn["source"] == ["E_B", "out"] and conn["target"] == ["HD_B", "in"]:
            conn["target"] = ["pm_fb", "in"]
            rewired = True
    if not rewired:
        raise ValueError("四路样例中找不到 E_B.out -> HD_B.in 连线")
    if not any(conn["id"] == "w27b" for conn in network["connections"]):
        network["connections"].append(
            {
                "id": "w27b",
                "source": ["pm_fb", "out"],
                "target": ["HD_B", "in"],
            }
        )
    engineering = doc["engineering"]
    engineering["version"] = "engineering_v2"
    engineering["receivers"] = {}
    engineering["windows"] = [copy.deepcopy(FULL_WINDOW)]
    engineering["delivery"]["latency_s"] = float(delivery_latency_s)
    engineering["storage"] = {
        "retain_waveforms": bool(retain_waveforms),
        "history": str(history),
    }
    doc["schema"] = "engineering_project_v2"
    doc["signal_graph"] = _signal_graph(
        gain=float(gain),
        offset=float(offset),
        driver_delay_s=float(driver_delay_s),
        computation_delay_s=float(computation_delay_s),
        adc_delay_s=float(adc_delay_s),
        arm_phases=phases,
    )
    doc["note"] = (
        "P8.3 合成四路闭环夹具：由 tests/fixtures/p8/four_way_shared_lo.json 深复制转换，"
        "保留四源、延时线、A-D 角色与原始探测器"
    )
    return doc


def set_arm_phase(doc: dict[str, Any], arm: str, theta: float) -> None:
    """Mutate one optical arm phase in an already built v2 document."""

    for device in doc["signal_graph"]["devices"]:
        if device["id"] == f"ph_{arm}":
            params = device.setdefault("params", {})
            params["theta"] = float(theta)
            return
    raise KeyError(f"signal graph missing ph_{arm}")


def set_control_gain(
    doc: dict[str, Any], gain: float, offset: float = 0.0
) -> None:
    for device in doc["signal_graph"]["devices"]:
        if device["id"] == "ctrl_A":
            params = device.setdefault("params", {})
            params["gain"] = float(gain)
            params["offset"] = float(offset)
            return
    raise KeyError("signal graph missing ctrl_A")


def four_way_settings(
    *,
    slots: int = 6,
    quadratures: Sequence[str] = ("x", "p"),
    repeat: int = 0,
    history: str = "full",
) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": int(slots),
        "history": str(history),
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": int(repeat),
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": list(quadratures),
        "observe": ["pre_measure"],
    }


def shared_lo_processes(
    *,
    seed: int = 0,
    repeat: int = 0,
    shared: bool = True,
    arms: bool = True,
    arm_sigma: float = 0.05,
    shared_sigma: float = 0.2,
    shared_a: float = 0.8,
    shared_initial: float = 0.0,
    lo_instance: str = "lo",
) -> dict[str, Any]:
    processes: list[dict[str, Any]] = []
    bindings: list[dict[str, Any]] = []
    if shared:
        processes.append(
            {
                "id": "LO_AR",
                "kind": "ar1",
                "domain": "environment",
                "mean": 0.0,
                "sigma": float(shared_sigma),
                "a": float(shared_a),
                "initial": float(shared_initial),
            }
        )
        bindings.append(
            {
                "instance": lo_instance,
                "event_kind": "lo_source",
                "param": "phase",
                "terms": [{"process": "LO_AR", "weight": 1.0}],
            }
        )
    if arms:
        for arm in ARMS:
            pid = f"ARM_{arm}"
            processes.append(
                {
                    "id": pid,
                    "kind": "independent",
                    "domain": "environment",
                    "mean": 0.0,
                    "sigma": float(arm_sigma),
                }
            )
            bindings.append(
                {
                    "instance": f"ph_{arm}",
                    "event_kind": "optical_phase",
                    "param": "theta",
                    "terms": [{"process": pid, "weight": 1.0}],
                }
            )
    return {
        "schema": "process_spec_v1",
        "seed": int(seed),
        "repeat": int(repeat),
        "processes": processes,
        "bindings": bindings,
    }


# ---------------------------------------------------------------------------
# Independent optical expectation for the shared-LO splitter tree
# ---------------------------------------------------------------------------


def arm_expected_amplitude(
    arm: str,
    *,
    shared_lo_phase: float,
    fixed_phase: float,
    drift_value: float = 0.0,
    power_w: float = LO_POWER_W,
) -> complex:
    """Complex amplitude at one receiver, built from independent matrices."""

    source = complex(math.sqrt(float(power_w)), 0.0)
    source = complex_phase(source, float(shared_lo_phase))
    out0, out1 = complex_beamsplitter(source, 0j, -math.pi / 4.0, 0.0)
    a0, a1 = complex_beamsplitter(out0, 0j, -math.pi / 4.0, 0.0)
    c0, c1 = complex_beamsplitter(out1, 0j, -math.pi / 4.0, 0.0)
    base = {"A": a0, "B": a1, "C": c0, "D": c1}[arm]
    return complex_phase(base, float(fixed_phase) + float(drift_value))


def wrap_angle(value: float) -> float:
    return (float(value) + math.pi) % (2.0 * math.pi) - math.pi


def angle_difference(a: float, b: float) -> float:
    return wrap_angle(float(a) - float(b))


__all__ = [
    "ARMS",
    "ARM_DETECTORS",
    "FOUR_WAY_FIXTURE",
    "FULL_WINDOW",
    "LO_POWER_W",
    "LO_WAVELENGTH_M",
    "PERIOD",
    "angle_difference",
    "arm_expected_amplitude",
    "base_fixture",
    "four_way_feedback_doc",
    "four_way_settings",
    "set_arm_phase",
    "set_control_gain",
    "shared_lo_processes",
    "wrap_angle",
]


# ---------------------------------------------------------------------------
# Session trace snapshots and alignment helpers
# ---------------------------------------------------------------------------


def _norm_control(ctrl: Any) -> dict[str, Any]:
    import dataclasses

    if dataclasses.is_dataclass(ctrl):
        raw = dataclasses.asdict(ctrl)
    elif isinstance(ctrl, Mapping):
        raw = dict(ctrl)
    else:
        raw = dict(vars(ctrl))
    return {
        "target_slot": int(raw.get("target_slot", raw.get("effective_slot", 0))),
        "target_instance": str(raw.get("target_instance", raw.get("physical_leaf", ""))),
        "target_param": str(raw.get("target_param", raw.get("param", ""))),
        "value": float(raw.get("value", 0.0)),
        "gain": raw.get("gain"),
        "offset": raw.get("offset"),
        "applied_slot": raw.get("applied_slot"),
        "control_id": raw.get("control_id"),
        "source_slot": raw.get("source_slot"),
        "issuance_slot": raw.get("issuance_slot"),
        "binding_id": raw.get("binding_id"),
        "source_channel": raw.get("source_channel"),
        "window_name": raw.get("window_name"),
        "status": raw.get("status"),
        "computed_s": _opt_float(raw.get("computed_s")),
        "available_s": _opt_float(raw.get("available_s")),
        "delivered_s": _opt_float(raw.get("delivered_s")),
        "earliest_effective_s": _opt_float(raw.get("earliest_effective_s")),
        "compute_delay_s": _opt_float(raw.get("compute_delay_s")),
        "driver_delay_s": _opt_float(raw.get("driver_delay_s")),
        "control_delay_s": _opt_float(raw.get("control_delay_s")),
    }


normalize_pending_control = _norm_control


def pending_controls_snapshot(session: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in getattr(session.run_state, "pending_controls", ()) or ():
        out.append(_norm_control(item))
    eng = getattr(session, "engineering_state", None)
    if eng is not None:
        for item in getattr(eng, "pending_controls", ()) or ():
            out.append(_norm_control(item))
    return sorted(
        out,
        key=lambda c: (
            c["target_slot"],
            c["target_instance"],
            c["target_param"],
            c["value"],
            str(c.get("applied_slot")),
            str(c.get("control_id")),
        ),
    )


def _norm_applied_control(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "control_id": entry.get("control_id"),
        "binding_id": entry.get("binding_id"),
        "source_channel": entry.get("source_channel"),
        "source_slot": int(entry.get("source_slot", -1)),
        "window_name": entry.get("window_name"),
        "source_value": _opt_float(entry.get("source_value")),
        "gain": _opt_float(entry.get("gain")),
        "offset": _opt_float(entry.get("offset")),
        "value": _opt_float(entry.get("value")),
        "target_instance": entry.get("target_instance"),
        "target_param": entry.get("target_param"),
        "target_slot": int(entry.get("target_slot", -1)),
        "issuance_slot": entry.get("issuance_slot"),
        "applied_slot": entry.get("applied_slot"),
        "available_s": _opt_float(entry.get("available_s")),
        "delivered_s": _opt_float(entry.get("delivered_s")),
        "earliest_effective_s": _opt_float(entry.get("earliest_effective_s")),
        "compute_delay_s": _opt_float(entry.get("compute_delay_s")),
        "driver_delay_s": _opt_float(entry.get("driver_delay_s")),
        "control_delay_s": _opt_float(entry.get("control_delay_s")),
    }


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    return float(value)


def applied_controls_snapshot(session: Any) -> list[dict[str, Any]]:
    eng = getattr(session, "engineering_state", None)
    if eng is None:
        return []
    return sorted(
        (_norm_applied_control(item) for item in getattr(eng, "applied_controls", ()) or ()),
        key=lambda c: (
            c["target_slot"],
            str(c["control_id"]),
            c["value"] if c["value"] is not None else 0.0,
        ),
    )


def pending_windows_snapshot(session: Any) -> list[dict[str, Any]]:
    eng = getattr(session, "engineering_state", None)
    if eng is None:
        return []
    out: list[dict[str, Any]] = []
    for item in getattr(eng, "pending_windows", ()) or ():
        out.append(
            {
                "event_id": item.get("event_id"),
                "setting": item.get("setting"),
                "round": int(item.get("round", 0) or 0),
                "channel": item.get("channel"),
                "slot": int(item.get("slot", -1)),
                "window_name": item.get("window_name"),
                "valid": bool(item.get("valid")),
                "value": _opt_float(item.get("value")),
                "unit": item.get("unit"),
                "measured_s": _opt_float(item.get("measured_s")),
                "available_s": _opt_float(item.get("available_s")),
                "triggers_control": bool(item.get("triggers_control")),
                "binding_id": item.get("binding_id"),
                "window_source_device": item.get("window_source_device"),
            }
        )
    return sorted(
        out,
        key=lambda w: (
            str(w["channel"]),
            int(w["slot"]),
            str(w["window_name"]),
            str(w["event_id"]),
        ),
    )


def normalize_control_log_entry(
    entry: Mapping[str, Any], *, setting: str | None = None, repeat: int = 0
) -> dict[str, Any]:
    return {
        "setting": setting,
        "repeat": int(repeat),
        "kind": entry.get("kind"),
        "control_id": entry.get("control_id"),
        "binding_id": entry.get("binding_id"),
        "source_channel": entry.get("source_channel"),
        "source_slot": int(entry.get("source_slot", -1)),
        "window_name": entry.get("window_name"),
        "source_value": _opt_float(entry.get("source_value")),
        "gain": _opt_float(entry.get("gain")),
        "offset": _opt_float(entry.get("offset")),
        "value": _opt_float(entry.get("value")),
        "target_instance": entry.get("target_instance"),
        "target_param": entry.get("target_param"),
        "target_slot": int(entry.get("target_slot", -1)),
        "issuance_slot": entry.get("issuance_slot"),
        "applied_slot": entry.get("applied_slot"),
        "status": entry.get("status"),
        "superseded_by": entry.get("superseded_by"),
        "policy_version": entry.get("policy_version"),
        "computed_s": _opt_float(entry.get("computed_s")),
        "available_s": _opt_float(entry.get("available_s")),
        "delivered_s": _opt_float(entry.get("delivered_s")),
        "earliest_effective_s": _opt_float(entry.get("earliest_effective_s")),
        "compute_delay_s": _opt_float(entry.get("compute_delay_s")),
        "driver_delay_s": _opt_float(entry.get("driver_delay_s")),
        "control_delay_s": _opt_float(entry.get("control_delay_s")),
    }


def control_log_snapshot(session: Any) -> list[dict[str, Any]]:
    eng = getattr(session, "engineering_state", None)
    if eng is None:
        return []
    setting = str(session.setting_name)
    repeat = int(getattr(session.setting.config, "repeat", 0))
    return [
        normalize_control_log_entry(entry, setting=setting, repeat=repeat)
        for entry in getattr(eng, "control_log", ()) or ()
        if isinstance(entry, Mapping)
    ]


def snapshot_session(session: Any) -> dict[str, Any]:
    eng = getattr(session, "engineering_state", None)
    frozen = getattr(eng, "frozen_slot_inputs", None) if eng is not None else None
    frozen = frozen if isinstance(frozen, Mapping) else {}
    return {
        "setting": str(session.setting_name),
        "repeat": int(getattr(session.setting.config, "repeat", 0)),
        "setting_index": int(session.setting_index),
        "phase": str(session.phase),
        "settled": bool(session.settled),
        "finalized": bool(session.finalized),
        "completed_slots": int(session.completed_slots),
        "slot": int(session.run_state.slot),
        "event_index": int(session.run_state.event_index),
        "slot_open": bool(session.run_state.slot_open),
        "frozen_slot": None if not frozen else int(frozen.get("slot", -1)),
        "lo_phases": {
            str(k): float(v) for k, v in sorted(dict(frozen.get("lo_phases", {}) or {}).items())
        },
        "phase_increments": {
            str(k): float(v)
            for k, v in sorted(dict(frozen.get("phase_increments", {}) or {}).items())
        },
        "held_phase_increments": {
            str(k): float(v)
            for k, v in sorted(
                dict(getattr(eng, "held_phase_increments", {}) or {}).items()
            )
        },
        "pending_controls": pending_controls_snapshot(session),
        "pending_windows": pending_windows_snapshot(session),
        "applied_controls": applied_controls_snapshot(session),
        "delivered_window_ids": sorted(
            str(item)
            for item in (getattr(eng, "delivered_window_ids", ()) or ())
        ),
        "control_log": control_log_snapshot(session),
    }


SLOT_SNAPSHOT_PHYSICAL_KEYS = (
    "lo_phases",
    "phase_increments",
    "held_phase_increments",
    "pending_controls",
    "pending_windows",
    "applied_controls",
)


def normalize_window_payload(
    payload: Mapping[str, Any], *, slot: int, setting: str | None = None, repeat: int = 0
) -> dict[str, Any]:
    return {
        "setting": setting,
        "repeat": int(repeat),
        "detector": str(payload.get("detector")),
        "name": str(payload.get("name")),
        "slot": int(slot),
        "start_s": _opt_float(payload.get("start_s")),
        "stop_s": _opt_float(payload.get("stop_s")),
        "value": _opt_float(payload.get("value")),
        "valid": bool(payload.get("valid")),
        "reason": payload.get("reason"),
        "unit": payload.get("unit"),
        "quantized": payload.get("quantized"),
        "exact_analog": payload.get("exact_analog"),
        "triggers_control": payload.get("triggers_control"),
        "calibration_version": payload.get("calibration_version"),
        "reference_plane": payload.get("reference_plane"),
        "window_source_device": payload.get("window_source_device"),
        "window_index": payload.get("window_index"),
    }


def normalize_delivered_window(
    payload: Mapping[str, Any],
    *,
    setting: str | None = None,
    repeat: int | None = None,
) -> dict[str, Any]:
    resolved_setting = payload.get("setting") or setting
    resolved_repeat = (
        int(repeat)
        if repeat is not None
        else int(payload.get("round", payload.get("repeat", 0)) or 0)
    )
    return {
        "setting": resolved_setting,
        "repeat": resolved_repeat,
        "event_id": payload.get("event_id"),
        "channel": payload.get("channel"),
        "slot": int(payload.get("slot", -1)),
        "window_name": payload.get("window_name"),
        "value": _opt_float(payload.get("value")),
        "valid": bool(payload.get("valid")),
        "reason": payload.get("reason"),
        "unit": payload.get("unit"),
        "measured_s": _opt_float(payload.get("measured_s")),
        "available_s": _opt_float(payload.get("available_s")),
        "delivered_s": _opt_float(payload.get("delivered_s")),
        "triggers_control": bool(payload.get("triggers_control")),
        "binding_id": payload.get("binding_id"),
        "binding_ids": list(payload.get("binding_ids") or []),
        "window_source_device": payload.get("window_source_device"),
        "calibration_version": payload.get("calibration_version"),
        "quantized": payload.get("quantized"),
        "adc_latency_s": _opt_float(payload.get("adc_latency_s")),
        "chain_delay_s": _opt_float(payload.get("chain_delay_s")),
    }


def strict_four_way_trace(
    run: Any,
    *,
    policy: Mapping[str, Any] | None = None,
    policy_setting: str | None = None,
    policy_from_slot: int | None = None,
) -> dict[str, Any]:
    """Independent event-by-event trace from slot 0 (no recompute helpers)."""

    import dataclasses

    from cvsim.lab.experiment_session import advance, finish_session, open_session
    from cvsim.tdm.policy import apply_policy_to_state

    session = open_session(run)
    repeat_map = {
        str(item.name): int(getattr(item.config, "repeat", 0))
        for item in run.prepared.setting_runs
    }
    events: list[dict[str, Any]] = []
    optical: dict[tuple[str, int, int, str], dict[str, Any]] = {}
    eng_records: dict[tuple[str, int, int, str], dict[str, Any]] = {}
    windows: dict[tuple[str, int, str, int, str], dict[str, Any]] = {}
    delivered: dict[tuple[str, int, str, int, str], dict[str, Any]] = {}
    window_controls: list[dict[str, Any]] = []
    slot_states: dict[tuple[str, int, int], dict[str, Any]] = {}
    setting_finals: dict[str, dict[str, Any]] = {}
    policy_applied = policy is None
    guard = 0
    while session.phase not in ("completed", "cancelled"):
        guard += 1
        if guard > 200000:
            raise AssertionError("strict four-way reference did not converge")
        if (
            policy is not None
            and not policy_applied
            and policy_from_slot is not None
            and session.setting_name == (policy_setting or session.setting_name)
            and session.completed_slots >= int(policy_from_slot)
        ):
            session = dataclasses.replace(
                session,
                run_state=apply_policy_to_state(session.run_state, policy),
                identity=session.identity + ":strict",
            )
            policy_applied = True
        if session.settled:
            setting_finals.setdefault(str(session.setting_name), snapshot_session(session))
            if session.setting_index + 1 >= len(session.prepared_effective.setting_runs):
                transition = finish_session(session, "completed")
                session = transition.session
                setting_finals[str(session.setting_name)] = snapshot_session(session)
                events.append(
                    {
                        "setting": session.setting_name,
                        "repeat": repeat_map.get(str(session.setting_name), 0),
                        "slot": int(session.run_state.slot),
                        "event_index": int(session.run_state.event_index),
                        "completed_slots": int(session.completed_slots),
                        "kind": transition.kind,
                        "records": [],
                    }
                )
                break
        transition = advance(session, unit="event")
        session = transition.session
        setting = str(
            transition.setting
            if transition.setting is not None
            else session.setting_name
        )
        repeat = repeat_map.get(setting, 0)
        slot = int(
            transition.slot
            if transition.slot is not None
            else session.run_state.slot
        )
        optical_count = 0
        eng_count = 0
        for rec in transition.records:
            payload = dict(rec)
            op = payload.get("op")
            if op == "homodyne":
                instance = str(payload.get("instance"))
                record_slot = int(payload.get("slot", slot))
                optical[(setting, repeat, record_slot, instance)] = {
                    "setting": setting,
                    "repeat": repeat,
                    "slot": record_slot,
                    "instance": instance,
                    "op": op,
                    "value": float(payload.get("value")),
                    "port": payload.get("port"),
                }
                optical_count += 1
            elif op == "engineering":
                instance = str(payload.get("instance"))
                record_slot = int(payload.get("slot", slot))
                eng_records[(setting, repeat, record_slot, instance)] = {
                    "setting": setting,
                    "repeat": repeat,
                    "slot": record_slot,
                    "instance": instance,
                    "op": op,
                    "port": payload.get("port"),
                    "record_id": payload.get("record_id"),
                    "value": float(payload.get("value")),
                    "normalized_value": float(payload.get("normalized_value")),
                    "measured_s": _opt_float(payload.get("measured_s")),
                    "available_s": _opt_float(payload.get("available_s")),
                    "delivered_s": _opt_float(payload.get("delivered_s")),
                    "valid": bool(payload.get("valid")),
                    "reason": payload.get("reason"),
                    "quantized": payload.get("quantized"),
                    "saturated": payload.get("saturated"),
                    "window": list(payload.get("window") or []),
                }
                eng_count += 1
        eng = transition.engineering or {}
        for win in eng.get("windows", []) or []:
            payload = dict(win)
            start_s = float(payload.get("start_s", 0.0))
            window_slot = int(payload.get("slot", round(start_s / PERIOD)))
            if slot >= 0 and not isinstance(payload.get("slot"), int):
                window_slot = slot
            norm = normalize_window_payload(
                payload, slot=window_slot, setting=setting, repeat=repeat
            )
            windows[(setting, repeat, norm["detector"], window_slot, norm["name"])] = norm
        for item in eng.get("delivered_windows", []) or []:
            norm = normalize_delivered_window(item, setting=setting, repeat=repeat)
            delivered[
                (
                    str(norm["setting"]),
                    int(norm["repeat"]),
                    str(norm["channel"]),
                    int(norm["slot"]),
                    str(norm["window_name"]),
                )
            ] = norm
        for item in eng.get("window_controls", []) or []:
            window_controls.append(
                normalize_control_log_entry(item, setting=setting, repeat=repeat)
            )
        if not session.run_state.slot_open and int(session.completed_slots) > 0:
            closed_slot = int(session.run_state.slot)
            snap = snapshot_session(session)
            slot_states[(setting, repeat, closed_slot)] = snap
            if session.settled:
                setting_finals.setdefault(setting, snap)
        events.append(
            {
                "setting": setting,
                "repeat": repeat,
                "slot": slot,
                "event_index": int(session.run_state.event_index),
                "completed_slots": int(session.completed_slots),
                "kind": transition.kind,
                "optical_records": optical_count,
                "engineering_records": eng_count,
            }
        )
    final_snapshot = snapshot_session(session)
    return {
        "session": session,
        "events": events,
        "optical": optical,
        "eng_records": eng_records,
        "windows": windows,
        "delivered_windows": delivered,
        "window_controls": window_controls,
        "slot_states": slot_states,
        "setting_finals": setting_finals,
        "final_snapshot": final_snapshot,
        "repeat_map": repeat_map,
    }


def index_control_log(
    entries: Sequence[Mapping[str, Any]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    out: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in entries:
        key = (
            entry.get("setting"),
            int(entry.get("repeat", 0)),
            entry.get("kind"),
            entry.get("binding_id"),
            entry.get("source_channel"),
            int(entry.get("source_slot", -1)),
            entry.get("window_name"),
            entry.get("target_instance"),
            entry.get("target_param"),
            int(entry.get("target_slot", -1)),
            entry.get("issuance_slot"),
        )
        out[key] = dict(entry)
    return out


def index_delivered_windows(
    entries: Sequence[Mapping[str, Any]] | Mapping[Any, Mapping[str, Any]],
) -> dict[tuple[Any, ...], dict[str, Any]]:
    values = entries.values() if isinstance(entries, Mapping) else entries
    out: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in values:
        norm = normalize_delivered_window(entry)
        key = (
            norm["setting"],
            int(norm["repeat"]),
            str(norm["channel"]),
            int(norm["slot"]),
            str(norm["window_name"]),
        )
        out[key] = norm
    return out


def derived_store_trace(
    store: Any,
    experiment_id: str,
    *,
    branch: str = "main",
) -> dict[str, Any]:
    """Read the committed derived experiment trajectory from SQLite rows."""

    branch_row = store.get_branch(branch, experiment_id)
    branch_id = branch_row["branch_id"]
    run = store.get_engineering_prepared(experiment_id)
    repeat_map = {
        str(item.name): int(getattr(item.config, "repeat", 0))
        for item in run.prepared.setting_runs
    }
    optical: dict[tuple[str, int, int, str], dict[str, Any]] = {}
    eng_records: dict[tuple[str, int, int, str], dict[str, Any]] = {}
    windows: dict[tuple[str, int, str, int, str], dict[str, Any]] = {}
    cursor = None
    rows: list[dict[str, Any]] = []
    for _ in range(1000):
        page = store.query_results(
            experiment_id, branch_id, commit_id="HEAD", limit=1000, cursor=cursor
        )
        rows.extend(page.get("rows") or [])
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    for row in rows:
        payload = dict(row.get("payload") or {})
        setting = str(row.get("setting"))
        repeat = repeat_map.get(setting, 0)
        kind = row.get("kind")
        if kind == "record":
            op = payload.get("op")
            slot = int(payload.get("slot", row.get("slot", 0)))
            instance = str(payload.get("instance"))
            if op == "homodyne":
                optical[(setting, repeat, slot, instance)] = {
                    "setting": setting,
                    "repeat": repeat,
                    "slot": slot,
                    "instance": instance,
                    "op": op,
                    "value": float(payload.get("value")),
                    "port": payload.get("port"),
                }
            elif op == "engineering":
                eng_records[(setting, repeat, slot, instance)] = {
                    "setting": setting,
                    "repeat": repeat,
                    "slot": slot,
                    "instance": instance,
                    "op": op,
                    "port": payload.get("port"),
                    "record_id": payload.get("record_id"),
                    "value": float(payload.get("value")),
                    "normalized_value": float(payload.get("normalized_value")),
                    "measured_s": _opt_float(payload.get("measured_s")),
                    "available_s": _opt_float(payload.get("available_s")),
                    "delivered_s": _opt_float(payload.get("delivered_s")),
                    "valid": bool(payload.get("valid")),
                    "reason": payload.get("reason"),
                    "quantized": payload.get("quantized"),
                    "saturated": payload.get("saturated"),
                    "window": list(payload.get("window") or []),
                }
        elif kind == "window":
            slot = int(row.get("slot"))
            norm = normalize_window_payload(
                payload, slot=slot, setting=setting, repeat=repeat
            )
            windows[(setting, repeat, norm["detector"], slot, norm["name"])] = norm
    lineage = store.resolve_lineage(experiment_id, branch_id)["lineage"]
    slot_states: dict[tuple[str, int, int], dict[str, Any]] = {}
    setting_finals: dict[str, dict[str, Any]] = {}
    last_session = None
    for item in lineage:
        commit_id = str(item["commit_id"])
        sess = store.load_committed(branch_id, commit_id)
        last_session = sess
        snap = snapshot_session(sess)
        setting = snap["setting"]
        repeat = snap["repeat"]
        setting_finals[setting] = snap
        if int(sess.completed_slots) > 0 and not sess.run_state.slot_open:
            slot = int(sess.run_state.slot)
            slot_states[(setting, repeat, slot)] = snap
    window_controls: list[dict[str, Any]] = []
    for setting in sorted(setting_finals):
        window_controls.extend(setting_finals[setting].get("control_log") or [])
    return {
        "session": last_session,
        "optical": optical,
        "eng_records": eng_records,
        "windows": windows,
        "window_controls": window_controls,
        "slot_states": slot_states,
        "setting_finals": setting_finals,
        "final_snapshot": snapshot_session(last_session) if last_session else None,
        "repeat_map": repeat_map,
    }


IDENTITY_FIELDS = frozenset(
    {"event_id", "control_id", "source_event_id", "record_id", "id"}
)


def strip_identity_fields(value: Any) -> Any:
    """Drop run-local hashes so strict and derived traces align semantically."""

    if isinstance(value, Mapping):
        return {
            key: strip_identity_fields(item)
            for key, item in value.items()
            if key not in IDENTITY_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [strip_identity_fields(item) for item in value]
    return value


def max_float_error(got: Any, want: Any, *, path: str = "") -> tuple[float, str]:
    """Return the maximum absolute/relative float mismatch for JSON-like data."""

    if isinstance(got, bool) or isinstance(want, bool):
        if bool(got) != bool(want):
            return (float("inf"), path or "<bool>")
        return (0.0, "")
    if isinstance(got, (int, float)) and isinstance(want, (int, float)):
        a = float(got)
        b = float(want)
        diff = abs(a - b)
        scale = max(1.0, abs(a), abs(b))
        return (diff / scale, path)
    if isinstance(got, Mapping) and isinstance(want, Mapping):
        worst = (0.0, "")
        if set(map(str, got)) != set(map(str, want)):
            return (
                float("inf"),
                f"{path}:keys {sorted(map(str, got))} != {sorted(map(str, want))}",
            )
        for key in got:
            err, where = max_float_error(got[key], want[key], path=f"{path}.{key}")
            if err > worst[0]:
                worst = (err, where)
        return worst
    if isinstance(got, (list, tuple)) and isinstance(want, (list, tuple)):
        if len(got) != len(want):
            return (float("inf"), f"{path}:len {len(got)} != {len(want)}")
        worst = (0.0, "")
        for index, (a, b) in enumerate(zip(got, want, strict=True)):
            err, where = max_float_error(a, b, path=f"{path}[{index}]")
            if err > worst[0]:
                worst = (err, where)
        return worst
    if got != want:
        return (float("inf"), f"{path}: {got!r} != {want!r}")
    return (0.0, "")


__all__ += [
    "SLOT_SNAPSHOT_PHYSICAL_KEYS",
    "applied_controls_snapshot",
    "control_log_snapshot",
    "derived_store_trace",
    "index_control_log",
    "index_delivered_windows",
    "max_float_error",
    "normalize_control_log_entry",
    "normalize_pending_control",
    "normalize_delivered_window",
    "normalize_window_payload",
    "pending_controls_snapshot",
    "pending_windows_snapshot",
    "snapshot_session",
    "strip_identity_fields",
    "strict_four_way_trace",
]
