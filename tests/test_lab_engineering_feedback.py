"""P8D D1: delivered public windows drive later optical phase in real sessions."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from p8_reference import adc_code_center, cell_weighted_window, control_law

from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    deliver_due_window_events,
    initialize_lab_engineering_state,
    prepare_engineering_run,
)
from cvsim.lab.experiment_session import advance, open_session
from cvsim.tdm.network import EventKey

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
PERIOD = 40e-9
FULL_WINDOW = {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}


def _settings(slots: int = 6) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }


def _doc(
    *,
    with_adc: bool = False,
    delivery_latency_s: float = 3e-9,
    adc_latency_s: float = 0.0,
    sig_alpha: tuple[float, float] = (1.0, 0.0),
    probe_alpha: tuple[float, float] = (1.0, 0.0),
    gain: float = 2.0,
    offset: float = 0.1,
    bind_phase: bool = True,
    adc_bits: int = 8,
    adc_vmin: float = -5.0,
    adc_vmax: float = 5.0,
) -> dict[str, Any]:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] == "sig_src":
            inst["params"]["alpha"] = list(sig_alpha)
        if inst["id"] == "probe_src":
            inst["params"]["alpha"] = list(probe_alpha)
        if inst["id"] in {"hd1", "hd2"}:
            inst["params"]["phi"] = 0.0
        if inst["id"] == "pm1":
            inst["params"]["theta"] = 0.0
    doc["project"]["run_defaults"]["acquisition_slots"] = 6
    doc["engineering"]["delivery"]["latency_s"] = delivery_latency_s
    doc["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    graph = doc["signal_graph"]
    for dev in graph["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": gain, "offset": offset}
        elif dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
        elif dev["id"] == "adc":
            dev["params"].update(
                {
                    "bits": adc_bits,
                    "vmin": adc_vmin,
                    "vmax": adc_vmax,
                    "delivery_latency_s": adc_latency_s,
                }
            )
    if not with_adc:
        # Continuous-valued analog window path: remove the ADC and feed the
        # calibrated analog chain into the window integrator.
        graph["devices"] = [d for d in graph["devices"] if d["id"] != "adc"]
        graph["connections"] = [
            c
            for c in graph["connections"]
            if c["source"][0] != "adc" and c["target"][0] != "adc"
        ]
        graph["connections"].append(
            {"id": "c_filt_integ", "source": ["filt", "out"], "target": ["integ", "in"]}
        )
    if not bind_phase:
        graph["bindings"] = [b for b in graph["bindings"] if b["id"] != "b_phase"]
    return doc


def _fanout_doc(
    *,
    delay_b: float = 50e-9,
    gain_a: float = 2.0,
    offset_a: float = 0.1,
    gain_b: float = 3.0,
    offset_b: float = -0.2,
    swap: bool = False,
    with_adc: bool = True,
) -> dict[str, Any]:
    """Two-branch project with probe_src -> pm1 -> pm2 -> hd2 and two chains."""
    doc = _doc(with_adc=with_adc, gain=gain_a, offset=offset_a)
    net = doc["project"]["network"]
    net["instances"].append(
        {
            "id": "pm2",
            "kind": "phase",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"theta": 0.0},
        }
    )
    for conn in net["connections"]:
        if conn["id"] == "w2":
            conn["source"] = ["pm1", "out"]
            conn["target"] = ["pm2", "in"]
    net["connections"].append(
        {"id": "w3", "source": ["pm2", "out"], "target": ["hd2", "in"]}
    )
    graph = doc["signal_graph"]
    graph["devices"].extend(
        [
            {
                "id": "ctrl_b",
                "kind": "linear_controller",
                "params": {"gain": gain_b, "offset": offset_b},
            },
            {
                "id": "drv_b",
                "kind": "phase_driver",
                "params": {"delay_s": delay_b, "hold": "slot_hold"},
            },
        ]
    )
    graph["connections"].extend(
        [
            {"id": "c_integ_b", "source": ["integ", "out"], "target": ["ctrl_b", "in"]},
            {"id": "c_ctrl_b", "source": ["ctrl_b", "out"], "target": ["drv_b", "in"]},
        ]
    )
    graph["bindings"].append(
        {
            "id": "b_pm2",
            "device": "drv_b",
            "port": "out",
            "physical_instance": "pm2",
            "physical_port": "theta",
        }
    )
    if swap:
        graph["devices"] = list(reversed(graph["devices"]))
        graph["connections"] = list(reversed(graph["connections"]))
        graph["bindings"] = list(reversed(graph["bindings"]))
    return doc


def _mode_mean(transitions, instance: str, slot: int) -> np.ndarray:
    cut = transitions[slot].session.run_state.slices[(slot, "pre_measure")]
    mode = EventKey(instance, "out", slot, "phase")
    return np.asarray(cut.mean(mode))


def _run(run: Any, slots: int = 4):
    session = open_session(run)
    transitions = []
    for _ in range(slots):
        tr = advance(session)
        session = tr.session
        transitions.append(tr)
    return session, transitions


def _homodyne(transitions, instance: str, slot: int) -> float:
    for tr in transitions:
        for rec in tr.records:
            if (
                rec.get("op") == "homodyne"
                and rec.get("instance") == instance
                and int(rec.get("slot", -1)) == slot
            ):
                return float(rec["value"])
    raise AssertionError(f"missing homodyne record {instance}@{slot}")


def _pm1_mean(transitions, slot: int) -> tuple[np.ndarray, np.ndarray]:
    cut = transitions[slot].session.run_state.slices[(slot, "pre_measure")]
    mode = EventKey("pm1", "out", slot, "phase")
    return np.asarray(cut.mean(mode)), cut.covariance([mode])


def test_public_window_changes_later_optical_phase() -> None:
    for with_adc in (False, True):
        doc = _doc(with_adc=with_adc)
        run = prepare_engineering_run(doc, _settings())
        summary = run.signal_plan.capabilities["engineering_window_control"]
        assert summary["available"] is True
        _session, transitions = _run(run, 4)
        # Slot 0 window has available_s=43 ns -> first whole-slot target is slot 2.
        assert transitions[0].engineering["delivered_windows"] == []
        assert transitions[1].engineering["delivered_windows"] == []
        delivered = transitions[2].engineering["delivered_windows"]
        hd1 = next(
            item
            for item in delivered
            if item["channel"] == "hd1" and item["window_name"] == "full"
        )
        assert hd1["valid"] is True and hd1["triggers_control"] is True
        assert hd1["available_s"] == pytest.approx(43e-9)
        window_value = float(hd1["value"])
        if with_adc:
            assert hd1["quantized"] is True and hd1["code_reconstructed"] is True
        else:
            assert hd1["quantized"] is False

        # Independent control law: 2 rad/unit * window + 0.1 rad.
        expected_increment = control_law(window_value, 2.0, 0.1)
        eng_state = transitions[2].session.engineering_state
        applied = [
            c
            for c in eng_state.applied_controls
            if c["target_instance"] == "pm1" and c["target_param"] == "theta"
        ]
        assert len(applied) == 1
        assert applied[0]["target_slot"] == 2
        assert applied[0]["value"] == pytest.approx(expected_increment, abs=1e-12)
        assert eng_state.frozen_slot_inputs["slot"] == 2
        assert eng_state.frozen_slot_inputs["phase_increments"]["pm1.theta"] == pytest.approx(
            expected_increment, abs=1e-12
        )

        # Probe coherent α = 1 passes through PM1 then HD2.  The pre-measure
        # slice at slot 2 must carry the exact rotated mean and vacuum covariance.
        mean, cov = _pm1_mean(transitions, 2)
        assert mean == pytest.approx(
            (
                math.sqrt(2.0) * math.cos(expected_increment),
                math.sqrt(2.0) * math.sin(expected_increment),
            ),
            abs=1e-10,
        )
        np.testing.assert_allclose(cov, 0.5 * np.eye(2), atol=1e-10)

        # A baseline without the control binding keeps the unrotated state and
        # produces a different HD2 optical readout with the same random stream.
        base_run = prepare_engineering_run(_doc(with_adc=with_adc, bind_phase=False), _settings())
        _base_session, base_transitions = _run(base_run, 4)
        base_mean, _ = _pm1_mean(base_transitions, 2)
        assert base_mean == pytest.approx((math.sqrt(2.0), 0.0), abs=1e-10)
        assert _homodyne(transitions, "hd2", 2) != pytest.approx(
            _homodyne(base_transitions, "hd2", 2), abs=1e-6
        )


def test_hidden_sample_cannot_drive_target() -> None:
    doc_a = _doc(with_adc=True, sig_alpha=(1.0, 0.0))
    doc_b = _doc(with_adc=True, sig_alpha=(1.0001, 0.0))
    run_a = prepare_engineering_run(doc_a, _settings())
    run_b = prepare_engineering_run(doc_b, _settings())
    _sa, tr_a = _run(run_a, 4)
    _sb, tr_b = _run(run_b, 4)
    # Hidden optical samples differ (the internal simulator knows them) ...
    hidden_a = _homodyne(tr_a, "hd1", 0)
    hidden_b = _homodyne(tr_b, "hd1", 0)
    assert hidden_a != pytest.approx(hidden_b, abs=1e-12)
    # ... but both land in the same ADC code bin, so the delivered window and
    # the resulting control increment are identical.
    wa = next(
        w
        for w in tr_a[2].engineering["delivered_windows"]
        if w["channel"] == "hd1" and w["window_name"] == "full"
    )
    wb = next(
        w
        for w in tr_b[2].engineering["delivered_windows"]
        if w["channel"] == "hd1" and w["window_name"] == "full"
    )
    assert wa["value"] == pytest.approx(wb["value"], abs=1e-15)
    ctrl_a = next(
        c for c in tr_a[2].session.engineering_state.applied_controls
        if c["target_instance"] == "pm1"
    )
    ctrl_b = next(
        c for c in tr_b[2].session.engineering_state.applied_controls
        if c["target_instance"] == "pm1"
    )
    assert ctrl_a["value"] == pytest.approx(ctrl_b["value"], abs=1e-15)
    # The ADC window value matches the independent code-center integration.
    block = next(
        b
        for tr in tr_a
        for b in (tr.engineering or {}).get("waveforms", [])
        if b["detector"] == "hd1" and b["slot"] == 0
    )
    samples = block["samples"]
    centers = [adc_code_center(code, -5.0, 5.0, 8) for code in samples["codes"]]
    expected = cell_weighted_window(
        samples["times_s"], centers, 0.0, PERIOD
    )
    assert wa["value"] == pytest.approx(expected, abs=1e-12)


def test_invalid_saturated_window_never_drives_phase_or_changes_readout() -> None:
    doc = _doc(with_adc=True, adc_vmin=-0.05, adc_vmax=0.05)
    run = prepare_engineering_run(doc, _settings())
    _session, transitions = _run(run, 4)
    delivered = transitions[2].engineering["delivered_windows"]
    hd1 = next(
        item
        for item in delivered
        if item["channel"] == "hd1" and item["window_name"] == "full"
    )
    assert hd1["valid"] is False
    assert hd1["value"] is None
    assert hd1["triggers_control"] is False
    eng_state = transitions[2].session.engineering_state
    assert not [
        c for c in eng_state.pending_controls if c.get("target_instance") == "pm1"
    ]
    assert not [
        c for c in eng_state.applied_controls if c.get("target_instance") == "pm1"
    ]
    mean, _ = _pm1_mean(transitions, 2)
    assert mean == pytest.approx((math.sqrt(2.0), 0.0), abs=1e-10)
    # No control is treated as zero either; baseline optical readout matches.
    base_run = prepare_engineering_run(
        _doc(with_adc=True, adc_vmin=-0.05, adc_vmax=0.05, bind_phase=False), _settings()
    )
    _bs, base_transitions = _run(base_run, 4)
    assert _homodyne(transitions, "hd2", 2) == pytest.approx(
        _homodyne(base_transitions, "hd2", 2), abs=1e-12
    )


@pytest.mark.parametrize(
    ("latency_s", "expected_slot"),
    [(3e-9, 2), (83e-9, 4)],
)
def test_session_delivery_delay_moves_control_to_later_slot(
    latency_s: float, expected_slot: int
) -> None:
    doc = _doc(with_adc=True, delivery_latency_s=latency_s, adc_latency_s=0.0)
    run = prepare_engineering_run(doc, _settings(6))
    _session, transitions = _run(run, 6)
    applied_slots = [
        (index, c["target_slot"])
        for index, tr in enumerate(transitions)
        for c in tr.session.engineering_state.applied_controls
        if c.get("target_instance") == "pm1"
    ]
    assert applied_slots
    first_index, first_target = applied_slots[0]
    assert first_target == expected_slot
    assert first_index == expected_slot
    # Before the target slot the probe branch stays unrotated.
    mean_before, _ = _pm1_mean(transitions, 1)
    assert mean_before == pytest.approx((math.sqrt(2.0), 0.0), abs=1e-10)
    mean_after, _ = _pm1_mean(transitions, expected_slot)
    assert mean_after != pytest.approx((math.sqrt(2.0), 0.0), abs=1e-6)


def test_duplicate_delivery_attempt_is_idempotent() -> None:
    doc = _doc(with_adc=True, adc_latency_s=0.0)
    run = prepare_engineering_run(doc, _settings(4))
    state = initialize_lab_engineering_state(run)
    step = advance_lab_engineering(
        run,
        state,
        0,
        {"hd1": 1.0, "hd2": 1.0},
        slot_end_s=PERIOD,
        experiment_source={"session_identity": "dup", "setting": "default"},
    )
    assert step.state.pending_windows
    state1, delivered1 = deliver_due_window_events(step.state, 80e-9, run=run)
    assert any(w["channel"] == "hd1" for w in delivered1)
    n_controls = len(state1.pending_controls)
    n_log = len(state1.control_log)
    # A retry at the same boundary must not deliver or schedule a second time.
    state2, delivered2 = deliver_due_window_events(state1, 80e-9, run=run)
    assert delivered2 == []
    assert len(state2.pending_controls) == n_controls
    assert len(state2.control_log) == n_log
    assert n_controls == 1


def test_window_fanout_survives_binding_permutation() -> None:
    for swap in (False, True):
        doc = _fanout_doc(swap=swap)
        run = prepare_engineering_run(doc, _settings(6))
        _session, transitions = _run(run, 4)
        delivered = [
            item
            for tr in transitions
            for item in (tr.engineering or {}).get("delivered_windows", [])
            if item["channel"] == "hd1" and item["window_name"] == "full"
        ]
        by_slot = {item["slot"]: item for item in delivered}
        # One physical source event drives both bindings; it is delivered once
        # per source slot (slot 0 arrives at the slot-2 boundary, slot 1 at the
        # slot-3 boundary).
        assert sorted(by_slot) == [0, 1]
        event = by_slot[0]
        assert event["valid"] is True
        assert event["triggers_control"] is True
        assert event["available_s"] == pytest.approx(43e-9)
        assert set(event["binding_ids"]) == {"b_phase", "b_pm2"}
        assert len(event["control_ids"]) == 2
        assert "control_id" not in event
        assert "scheduled_control" not in event
        value = float(event["value"])
        value1 = float(by_slot[1]["value"])
        expected_pm1 = control_law(value, 2.0, 0.1)
        expected_pm2 = control_law(value, 3.0, -0.2)
        expected_pm1_next = control_law(value1, 2.0, 0.1)
        expected_pm2_next = control_law(value1, 3.0, -0.2)
        assert expected_pm1 != pytest.approx(expected_pm2, abs=1e-6)
        eng_state = transitions[3].session.engineering_state
        applied = [
            c for c in eng_state.applied_controls if c["source_event_id"] == event["event_id"]
        ]
        assert {(c["target_instance"], c["target_param"]) for c in applied} == {
            ("pm1", "theta"),
            ("pm2", "theta"),
        }
        # Driver delay 0 ns lands in slot 2; 50 ns lands in slot 3.
        by_target = {c["target_instance"]: c for c in applied}
        assert by_target["pm1"]["target_slot"] == 2
        assert by_target["pm1"]["value"] == pytest.approx(expected_pm1, abs=1e-12)
        assert by_target["pm2"]["target_slot"] == 3
        assert by_target["pm2"]["value"] == pytest.approx(expected_pm2, abs=1e-12)
        # Slot 2: only pm1 changed; pm2 holds its initial 0 rad, so the mode
        # just before HD2 carries the pm1 rotation alone.
        pm2_slot2 = _mode_mean(transitions, "pm2", 2)
        assert pm2_slot2 == pytest.approx(
            (math.sqrt(2.0) * math.cos(expected_pm1), math.sqrt(2.0) * math.sin(expected_pm1)),
            abs=1e-10,
        )
        # Slot 3 boundary delivers the slot-1 window: its pm1 instruction lands
        # in slot 3 while its pm2 instruction (50 ns) stays queued for slot 4.
        event1 = by_slot[1]
        applied1 = [
            c for c in eng_state.applied_controls if c["source_event_id"] == event1["event_id"]
        ]
        assert [(c["target_instance"], c["target_slot"]) for c in applied1] == [("pm1", 3)]
        assert applied1[0]["value"] == pytest.approx(expected_pm1_next, abs=1e-12)
        pending1 = [
            c for c in eng_state.pending_controls if c["source_event_id"] == event1["event_id"]
        ]
        assert [(c["target_instance"], c["target_slot"]) for c in pending1] == [("pm2", 4)]
        assert pending1[0]["value"] == pytest.approx(expected_pm2_next, abs=1e-12)
        # Slot 3: pm1 uses the new instruction, pm2 adds its own slot-3 increment.
        total = expected_pm1_next + expected_pm2
        pm2_slot3 = _mode_mean(transitions, "pm2", 3)
        assert pm2_slot3 == pytest.approx(
            (math.sqrt(2.0) * math.cos(total), math.sqrt(2.0) * math.sin(total)),
            abs=1e-10,
        )
        frozen2 = transitions[2].session.engineering_state.frozen_slot_inputs
        assert frozen2["phase_increments"] == {"pm1.theta": pytest.approx(expected_pm1, abs=1e-12)}
        frozen3 = transitions[3].session.engineering_state.frozen_slot_inputs
        assert set(frozen3["phase_increments"]) == {"pm1.theta", "pm2.theta"}
        assert frozen3["phase_increments"]["pm1.theta"] == pytest.approx(
            expected_pm1_next, abs=1e-12
        )
        assert frozen3["phase_increments"]["pm2.theta"] == pytest.approx(expected_pm2, abs=1e-12)


def test_window_fanout_duplicate_target_and_legacy_payload() -> None:
    from cvsim.tdm.signal_compiler import SignalCompileError

    doc = _fanout_doc()
    for binding in doc["signal_graph"]["bindings"]:
        if binding["id"] == "b_pm2":
            binding["physical_instance"] = "pm1"
            binding["physical_port"] = "theta"
    with pytest.raises(SignalCompileError) as conflict:
        prepare_engineering_run(doc, _settings(4))
    assert conflict.value.code == "duplicate_control_target"

    # Old single-binding pending payload (no binding_ids/source device) still
    # delivers and schedules exactly one instruction.
    run = prepare_engineering_run(_doc(with_adc=True), _settings(4))
    state = initialize_lab_engineering_state(run)
    step = advance_lab_engineering(
        run,
        state,
        0,
        {"hd1": 1.0, "hd2": 1.0},
        slot_end_s=PERIOD,
        experiment_source={"session_identity": "legacy", "setting": "default"},
    )
    legacy_items = []
    for item in step.state.pending_windows:
        payload = copy.deepcopy(item)
        payload.pop("window_source_device", None)
        payload.pop("binding_ids", None)
        if payload["channel"] == "hd1" and payload["window_name"] == "full":
            payload["binding_id"] = "b_phase"
            payload["triggers_control"] = True
        else:
            payload["binding_id"] = None
            payload["triggers_control"] = False
        legacy_items.append(payload)
    step.state.pending_windows = legacy_items
    state1, delivered = deliver_due_window_events(step.state, 80e-9, run=run)
    bound = next(
        w
        for w in delivered
        if w["channel"] == "hd1" and w["window_name"] == "full"
    )
    assert bound["binding_id"] == "b_phase"
    assert bound["control_id"] == bound["scheduled_control"]["control_id"]
    assert bound["scheduled_control"]["target_instance"] == "pm1"
    assert len([c for c in state1.pending_controls if c["target_instance"] == "pm1"]) == 1


def test_event_by_event_matches_slot_by_slot_with_feedback() -> None:
    doc = _doc(with_adc=False)
    run = prepare_engineering_run(doc, _settings(4))

    def _collect(unit: str, limit: int):
        session = open_session(run)
        records: list[tuple] = []
        delivered: list[tuple] = []
        for _ in range(limit):
            if session.settled:
                break
            tr = advance(session, unit=unit)
            session = tr.session
            for rec in tr.records:
                if rec.get("op") == "homodyne":
                    records.append((rec.get("instance"), rec.get("slot"), rec.get("value")))
            if tr.engineering:
                delivered.extend(
                    (item.get("event_id"), item.get("delivered_s"), item.get("value"))
                    for item in tr.engineering.get("delivered_windows", [])
                )
        state = session.engineering_state
        applied = [
            (
                item.get("control_id"),
                item.get("target_slot"),
                item.get("target_instance"),
                item.get("target_param"),
                item.get("value"),
            )
            for item in state.applied_controls
        ]
        return records, delivered, applied, copy.deepcopy(state.control_log)

    slot_run = _collect("slot", 4)
    event_run = _collect("event", 200)
    assert slot_run[0] == event_run[0]
    assert slot_run[1] == event_run[1]
    assert slot_run[2] == event_run[2]
    assert slot_run[3] == event_run[3]
    assert len(slot_run[2]) == 2
