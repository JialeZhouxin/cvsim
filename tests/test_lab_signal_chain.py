"""P8B B1: expanded engineering devices match the shortcut receiver chain."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    initialize_lab_engineering_state,
    prepare_engineering_run,
)
from cvsim.lab.experiment_session import advance, open_session
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.engineering import pack_signal_project
from cvsim.tdm.network_io import build_network, parse_design
from cvsim.tdm.signal_compiler import compile_signal_graph, fold_signal_graph
from cvsim.tdm.signal_graph import parse_signal_graph

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _p7_doc() -> dict[str, Any]:
    return json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))


def _settings(slots: int = 6) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def _expanded_graph(
    *,
    T: float = 0.5,
    pd_minus_r: float = 2e-8,
    pd_plus_r: float = 2e-8,
    pd_minus_pol: int = 1,
    pd_plus_pol: int = 1,
    efficiency: dict[str, Any] | None = None,
) -> dict[str, Any]:
    windows = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"},
        {"name": "inner", "start_s": 10e-9, "stop_s": 30e-9, "integration": "rectangular"},
    ]
    mixer: dict[str, Any] = {
        "id": "mix",
        "kind": "mixer_beamsplitter",
        "physical_ref": "hd",
        "params": {"T": T, "phi": 0.0, "port_order": "signal_to_diff"},
        "source": "synthetic",
        "calibration_version": "synthetic-v1",
        "reference_plane": "optical_input",
    }
    if efficiency is not None:
        mixer["efficiency"] = copy.deepcopy(efficiency)
    return {
        "version": "signal_graph_v1",
        "clock_period_s": PERIOD,
        "devices": [
            {"id": "lo", "kind": "lo_source", "params": {}},
            mixer,
            {
                "id": "pd_minus",
                "kind": "photodiode",
                "params": {
                    "responsivity_a_per_w": pd_minus_r,
                    "polarity": pd_minus_pol,
                    "reference_plane": "pd_output",
                },
            },
            {
                "id": "pd_plus",
                "kind": "photodiode",
                "params": {
                    "responsivity_a_per_w": pd_plus_r,
                    "polarity": pd_plus_pol,
                    "reference_plane": "pd_output",
                },
            },
            {"id": "diff", "kind": "differential_amplifier", "params": {"gain": 1.0}},
            {"id": "tia", "kind": "transimpedance", "params": {"transimpedance_ohm": 1000.0}},
            {
                "id": "filt",
                "kind": "linear_filter",
                "params": {"model": "single_pole", "fc_hz": 1e8, "dc_gain": 1.0},
            },
            {
                "id": "adc",
                "kind": "adc",
                "params": {
                    "bits": 8,
                    "vmin": -5.0,
                    "vmax": 5.0,
                    "encoding": "synthetic_equal_width",
                    "saturation": True,
                    "delivery_latency_s": 2e-9,
                    "source": "synthetic",
                },
            },
            {"id": "integ", "kind": "integrator", "params": {"windows": windows}},
        ],
        "connections": [
            {"id": "c_lo", "source": ["lo", "out"], "target": ["mix", "lo"]},
            {"id": "c_diff", "source": ["mix", "diff"], "target": ["pd_minus", "in"]},
            {"id": "c_sum", "source": ["mix", "sum"], "target": ["pd_plus", "in"]},
            {"id": "c_pdm", "source": ["pd_minus", "out"], "target": ["diff", "minus"]},
            {"id": "c_pdp", "source": ["pd_plus", "out"], "target": ["diff", "plus"]},
            {"id": "c_diff_out", "source": ["diff", "out"], "target": ["tia", "in"]},
            {"id": "c_tia", "source": ["tia", "out"], "target": ["filt", "in"]},
            {"id": "c_filt", "source": ["filt", "out"], "target": ["adc", "in"]},
            {"id": "c_adc", "source": ["adc", "out"], "target": ["integ", "in"]},
        ],
        "bindings": [
            {
                "id": "b_sig",
                "device": "mix",
                "port": "signal",
                "physical_instance": "hd",
                "physical_port": "in",
            }
        ],
    }


def _expanded_document(graph: dict[str, Any]) -> dict[str, Any]:
    doc = _p7_doc()
    engineering = copy.deepcopy(doc["engineering"])
    engineering["version"] = "engineering_v2"
    engineering["receivers"] = {}
    engineering["windows"] = []
    return pack_signal_project(doc["project"], engineering, graph)


def _folded_engineering(
    graph: dict[str, Any], *, base_extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    doc = _p7_doc()
    design = parse_design(doc["project"])
    optical_plan = compile_network(build_network(design))
    base = copy.deepcopy(doc["engineering"])
    base["receivers"] = {}
    base["version"] = "engineering_v1"
    if base_extra:
        base.update(copy.deepcopy(base_extra))
    return fold_signal_graph(graph, optical_plan, base)


def _run_session(run, slots: int = 4):
    session = open_session(run)
    transitions = []
    for _ in range(slots):
        tr = advance(session)
        session = tr.session
        transitions.append(tr)
    return session, transitions


def test_expanded_receiver_matches_calibrated_chain() -> None:
    doc = _p7_doc()
    settings = _settings(6)
    run_original = prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])
    graph = _expanded_graph()
    expanded_doc = _expanded_document(graph)
    run_expanded = prepare_engineering_run(expanded_doc, settings)
    folded = _folded_engineering(graph)
    run_folded = prepare_engineering_run(doc["project"], settings, None, None, folded)

    assert set(run_expanded.channels) == {"hd"}
    assert run_expanded.signal_plan is not None
    plan = run_expanded.signal_plan
    assert set(plan.receiver_chains) == {"hd"}
    assert plan.order == (
        "mix",
        "lo",
        "pd_minus",
        "pd_plus",
        "diff",
        "tia",
        "filt",
        "adc",
        "integ",
    ) or set(plan.order) == {
        "lo",
        "mix",
        "pd_minus",
        "pd_plus",
        "diff",
        "tia",
        "filt",
        "adc",
        "integ",
    }
    assert {b["resolved_device"] for b in plan.bindings_resolved} == {"mix"}
    assert any(
        b["physical_instance"] == "hd" and b["physical_port"] == "in"
        for b in plan.bindings_resolved
    )

    runs = {"original": run_original, "expanded": run_expanded, "folded": run_folded}
    # Per-item chain parameters and provenance.
    for _name, run in runs.items():
        ch = run.channels["hd"]
        d = ch.decision
        assert ch.unit == "voltage"
        assert ch.quantized is True
        assert ch.points_per_slot == 40
        assert d.actual_model == "strong_lo_linear_v1"
        assert d.calibration_status == "valid"
        assert d.beam_splitter_T == pytest.approx(0.5)
        assert d.g_minus == pytest.approx(2e-8)
        assert d.g_plus == pytest.approx(2e-8)
        assert d.leakage == pytest.approx(0.0, abs=1e-15)
        assert d.interference == pytest.approx(2e-8)
        assert ch.response_plan is not None
        assert ch.response_plan.kind == "single_pole"
        assert ch.response_plan.fc_hz == pytest.approx(1e8)
        assert ch.response_plan.tail_samples == 1
        assert ch.adc["bits"] == 8
        assert ch.adc["delivery_latency_s"] == pytest.approx(2e-9)
        assert ch.scale == pytest.approx(
            d.interference * (math.sqrt(2.0) * abs(run.channels["hd"].receiver_map.beta)) * 1000.0
        )
        assert ch.run_plan.delivery_latency_s == pytest.approx(5e-9)
    fingerprints = {r.channels["hd"].decision.dependency_fingerprint for r in runs.values()}
    assert len(fingerprints) == 1
    response_hashes = {r.channels["hd"].response_model["content_hash"] for r in runs.values()}
    assert len(response_hashes) == 1
    adc_configs = {json.dumps(r.channels["hd"].adc, sort_keys=True) for r in runs.values()}
    assert len(adc_configs) == 1

    # Run the same number of slots through the public session path and compare
    # ideal records, engineering windows, ADC codes and filter tails.
    transitions = {}
    for name, run in runs.items():
        _session, trs = _run_session(run, 4)
        transitions[name] = trs
    baseline = transitions["original"]
    for name in ("expanded", "folded"):
        other = transitions[name]
        assert len(other) == len(baseline)
        for tr_a, tr_b in zip(baseline, other, strict=True):
            assert tr_a.slot == tr_b.slot
            ideal_a = [r for r in tr_a.records if r.get("op") != "engineering"]
            ideal_b = [r for r in tr_b.records if r.get("op") != "engineering"]
            assert ideal_a == ideal_b
            eng_a = tr_a.engineering or {}
            eng_b = tr_b.engineering or {}
            assert len(eng_a["windows"]) == len(eng_b["windows"])
            for wa, wb in zip(eng_a["windows"], eng_b["windows"], strict=True):
                for key in (
                    "name",
                    "detector",
                    "valid",
                    "reason",
                    "unit",
                    "quantized",
                    "exact_analog",
                    "calibration_version",
                    "start_s",
                    "stop_s",
                    "triggers_control",
                ):
                    assert wa.get(key) == wb.get(key), (key, wa, wb)
                if wa["valid"]:
                    assert wa["value"] == pytest.approx(wb["value"], rel=0.0, abs=1e-12)
                else:
                    assert wa["value"] is None and wb["value"] is None
                assert wa.get("weights") == pytest.approx(wb.get("weights"), abs=0.0)
            assert len(eng_a["records"]) == len(eng_b["records"])
            for ra, rb in zip(eng_a["records"], eng_b["records"], strict=True):
                for key in (
                    "instance",
                    "slot",
                    "unit",
                    "valid",
                    "reason",
                    "measured_s",
                    "available_s",
                    "quantized",
                    "saturated",
                    "calibration_version",
                ):
                    assert ra.get(key) == rb.get(key), (key, ra, rb)
                assert ra["value"] == pytest.approx(rb["value"], rel=0.0, abs=1e-15)
                assert ra["normalized_value"] == pytest.approx(
                    rb["normalized_value"], rel=0.0, abs=1e-15
                )
            # Waveform codes, timestamps and filter-tail samples match.
            assert len(eng_a["waveforms"]) == len(eng_b["waveforms"])
            for ba, bb in zip(eng_a["waveforms"], eng_b["waveforms"], strict=True):
                sa = ba["samples"]
                sb = bb["samples"]
                assert sa["times_s"] == sb["times_s"]
                assert sa["sample_indices"] == sb["sample_indices"]
                assert sa["codes"] == sb["codes"]
                assert sa["missing"] == sb["missing"]
                assert sa["saturated"] == sb["saturated"]
                ra = [float(x) for x in sa["reconstructed_v"]]
                rb = [float(x) for x in sb["reconstructed_v"]]
                assert ra == pytest.approx(rb, rel=0.0, abs=1e-12)

    # Second equivalence check with reversed polarity on both photodiodes.
    doc_flip = _p7_doc()
    chain_flip = copy.deepcopy(doc_flip["engineering"]["receivers"]["hd"])
    chain_flip["pd_minus"]["polarity"] = -1
    chain_flip["pd_plus"]["polarity"] = -1
    doc_flip["engineering"]["receivers"]["hd"] = chain_flip
    run_orig_flip = prepare_engineering_run(
        doc_flip["project"], settings, None, None, doc_flip["engineering"]
    )
    run_exp_flip = prepare_engineering_run(
        _expanded_document(_expanded_graph(pd_minus_pol=-1, pd_plus_pol=-1)), settings
    )
    _s, tr_orig = _run_session(run_orig_flip, 2)
    _s, tr_exp = _run_session(run_exp_flip, 2)
    for a, b in zip(tr_orig, tr_exp, strict=True):
        for wa, wb in zip(
            (a.engineering or {})["windows"], (b.engineering or {})["windows"], strict=True
        ):
            assert wa["valid"] == wb["valid"]
            if wa["valid"]:
                assert wa["value"] == pytest.approx(wb["value"], abs=1e-12)
        for ra, rb in zip(
            (a.engineering or {})["records"], (b.engineering or {})["records"], strict=True
        ):
            assert ra["value"] == pytest.approx(rb["value"], abs=1e-15)


def _review_project(graph: dict[str, Any]) -> dict[str, Any]:
    return _expanded_document(graph)


def test_calibration_invalidation_recovery_and_saturation() -> None:
    settings = _settings(4)
    claim = {
        "value": 0.95,
        "already_included_in_optical_path": False,
        "assumed_balanced": True,
        "assumed_pd_equal": True,
        "pd_responsivity": {"pd_minus": 2e-8, "pd_plus": 2e-8},
        "pd_polarity": {"pd_minus": 1, "pd_plus": 1},
        "source": "synthetic",
        "calibration_version": "synthetic-v1",
    }
    base = prepare_engineering_run(_review_project(_expanded_graph(efficiency=claim)), settings)
    assert base.requires_review is False
    assert base.channels["hd"].decision.calibration_status == "valid"

    # 50:50 -> 55:45 invalidates the balanced calibration.
    unbal = prepare_engineering_run(
        _review_project(_expanded_graph(T=0.55, efficiency=claim)), settings
    )
    assert unbal.requires_review is True
    dec = unbal.channels["hd"].decision
    assert dec.calibration_status == "review_required"
    assert any("平衡" in w or "分束" in w for w in dec.warnings)
    # Detailed linear parameters still expose explicit linear outputs.
    assert dec.available_outputs["photocurrent"]["available"] is True
    # Preview gates running while review is required.
    assert unbal.channels["hd"].decision.actual_model == "strong_lo_linear_unbalanced_v1"

    # Changing one photodiode responsivity invalidates the old calibration.
    pd_change = prepare_engineering_run(
        _review_project(_expanded_graph(pd_plus_r=2.5e-8, efficiency=claim)), settings
    )
    assert pd_change.requires_review is True
    assert any("响应度" in w for w in pd_change.channels["hd"].decision.warnings)

    # Reversing both photodiode polarities invalidates the old calibration too.
    flipped = prepare_engineering_run(
        _review_project(_expanded_graph(pd_minus_pol=-1, pd_plus_pol=-1, efficiency=claim)),
        settings,
    )
    assert flipped.requires_review is True
    assert any("极性" in w for w in flipped.channels["hd"].decision.warnings)

    # A new calibration record that reflects the changed condition restores
    # validity (no stale balanced assumption remains).
    new_claim = {
        "value": 0.9,
        "already_included_in_optical_path": False,
        "assumed_balanced": False,
        "assumed_pd_equal": False,
        "pd_responsivity": {"pd_minus": 2e-8, "pd_plus": 2e-8},
        "pd_polarity": {"pd_minus": 1, "pd_plus": 1},
        "source": "synthetic",
        "calibration_version": "synthetic-v2",
    }
    recovered = prepare_engineering_run(
        _review_project(_expanded_graph(T=0.55, efficiency=new_claim)), settings
    )
    assert recovered.requires_review is False
    assert recovered.channels["hd"].decision.calibration_status == "valid"

    # Over-range analog input saturates the ADC and invalidates the window.
    run = prepare_engineering_run(_review_project(_expanded_graph()), settings)
    state = initialize_lab_engineering_state(run)
    step = advance_lab_engineering(
        run,
        state,
        0,
        {"hd": 1.0e6},
        slot_end_s=PERIOD,
    )
    assert step.windows and all(not w["valid"] for w in step.windows)
    assert all(w["reason"] == "saturated_samples" for w in step.windows)
    # The record may still be pending due to delivery latency; drive one more
    # slot boundary so slot 0 is delivered and check saturation flags.
    state2 = step.state
    step2 = advance_lab_engineering(run, state2, 1, {"hd": 0.0}, slot_end_s=2 * PERIOD)
    all_records = list(step.records) + list(step2.records)
    assert any(r["slot"] == 0 and r["saturated"] is True for r in all_records)
    rec0 = next(r for r in all_records if r["slot"] == 0)
    assert rec0["valid"] is False and rec0["reason"] == "adc_saturated"
    # A saturated digital window must not be treated as zero; value is None.
    assert all(w["value"] is None for w in step.windows)


def test_unknown_topology_rejected_and_differential_only_hides_single_current() -> None:
    from cvsim.tdm.signal_compiler import SignalCompileError

    # Differential-only photodiode reference plane: voltage/ADC still work,
    # but single-photodiode current capability is explicitly unavailable.
    graph = _expanded_graph()
    for dev in graph["devices"]:
        if dev["kind"] == "photodiode":
            dev["params"]["reference_plane"] = "diff_only"
    run = prepare_engineering_run(_expanded_document(graph), _settings(2))
    ch = run.channels["hd"]
    assert ch.decision.available_outputs["voltage"]["available"] is True
    assert ch.decision.available_outputs["photocurrent"]["available"] is True
    assert ch.decision.available_outputs["internal_photodiode_current"]["available"] is False
    assert run.engineering_plan.capabilities["internal_photocurrent"]["available"] is False

    # Unknown analog device inside the receiver chain is rejected.
    bad = _expanded_graph()
    bad["devices"].append({"id": "add", "kind": "adder", "params": {"gain_a": 1.0, "gain_b": 1.0}})
    bad["connections"] = [c for c in bad["connections"] if c["id"] != "c_filt"]
    bad["connections"].append(
        {"id": "c_filt_add", "source": ["filt", "out"], "target": ["add", "a"]}
    )
    bad["connections"].append(
        {"id": "c_add_adc", "source": ["add", "out"], "target": ["adc", "in"]}
    )
    bad["bindings"].append(
        {
            "id": "b_add_b",
            "device": "add",
            "port": "b",
            "physical_instance": "hd",
            "physical_port": "in",
        }
    )
    parsed = parse_signal_graph(bad)
    doc = _p7_doc()
    from cvsim.tdm.compiler import compile_network
    from cvsim.tdm.network_io import build_network, parse_design

    optical_plan = compile_network(build_network(parse_design(doc["project"])))
    with pytest.raises(SignalCompileError) as exc:
        compile_signal_graph(parsed, optical_plan)
    assert exc.value.code == "unsupported_topology"
    assert "add" in str(exc.value)
