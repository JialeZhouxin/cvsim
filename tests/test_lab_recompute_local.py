"""P7B local readout recompute tests from committed sessions (V11b)."""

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
from cvsim.lab.experiment_analysis import resolve_analysis_source
from cvsim.lab.experiment_branch import fork_branch
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    plan_recompute,
    recompute_readout,
)
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _single_path_doc(
    *,
    latency_s: float = 83e-9,
    bandwidth_hz: float = 1e8,
    sample_rate_hz: float = 1e9,
    adc: bool = True,
    delay_slots: int | None = None,
) -> dict[str, Any]:
    base = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    recv = copy.deepcopy(base["engineering"]["receivers"]["hd"])
    recv["electronic"]["bandwidth_hz"] = bandwidth_hz
    if not adc:
        recv.pop("adc", None)
        recv["unit"] = "normalized_quadrature"
    engineering = copy.deepcopy(base["engineering"])
    engineering["delays"] = {}
    engineering["receivers"] = {"hd": recv}
    engineering["time_base"]["sample_rate_hz"] = sample_rate_hz
    engineering["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"},
        {"name": "inner", "start_s": 10e-9, "stop_s": 30e-9, "integration": "rectangular"},
    ]
    engineering["delivery"]["latency_s"] = latency_s
    engineering["storage"] = {"retain_waveforms": True, "history": "windowed"}
    if delay_slots is not None:
        engineering["delays"] = {
            "dly": {
                "nominal_slots": delay_slots,
                "deviation_s": 0.0,
                "unit": "s",
                "source": "synthetic",
                "reference_plane": "delay_out",
                "version": "v1",
            }
        }
    project = copy.deepcopy(base["project"])
    project["design_id"] = "p7-single-path"
    project["network"]["instances"] = [
        {
            "id": "src",
            "kind": "coherent",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"alpha": [1.0, 0.0]},
        },
        {
            "id": "hd",
            "kind": "homodyne",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"phi": 0.0},
        },
    ]
    if delay_slots is not None:
        project["network"]["instances"].append(
            {
                "id": "bs",
                "kind": "beamsplitter",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"theta": -math.pi / 4, "phi": 0.0},
            }
        )
        project["network"]["instances"].append(
            {
                "id": "dly",
                "kind": "delay",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"d": delay_slots},
            }
        )
        project["network"]["instances"][0]["id"] = "src"
        project["network"]["connections"] = [
            {"id": "w0", "source": ["src", "out"], "target": ["bs", "in0"]},
            {"id": "w1", "source": ["bs", "out0"], "target": ["hd", "in"]},
            {"id": "w2", "source": ["bs", "out1"], "target": ["dly", "in"]},
            {"id": "w3", "source": ["dly", "out"], "target": ["bs", "in1"]},
        ]
    else:
        project["network"]["connections"] = [
            {"id": "w0", "source": ["src", "out"], "target": ["hd", "in"]},
        ]
    project["network"]["external_ports"] = []
    return {"project": project, "engineering": engineering}


def _settings(slots: int = 8) -> dict[str, Any]:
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


def _build_store(tmp_path: Path, doc: dict[str, Any], *, exp_id: str = "p7-local", slots: int = 8):
    run = prepare_engineering_run(
        doc["project"], _settings(slots), None, None, doc["engineering"]
    )
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    for _ in range(slots):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", exp_id)
        store.commit(
            {
                "experiment_id": exp_id,
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    return store, run


def _ideal_samples_from_store(
    store: ExperimentStore,
    exp_id: str,
    run,
    slots: int,
    *,
    branch_ref: str = "main",
    setting: str | None = None,
):
    """Collect ideal homodyne values from committed records (test reference)."""
    samples: dict[int, dict[str, float]] = {}
    cursor = None
    branch_ref = (
        store.get_branch(branch_ref, exp_id)["branch_id"]
        if "/" not in branch_ref
        else branch_ref
    )
    while True:
        page = store.query_results(
            exp_id,
            branch_ref,
            kind="record",
            setting=setting,
            limit=1000,
            cursor=cursor,
        )
        for row in page["rows"]:
            if setting is not None and row.get("setting") != setting:
                continue
            payload = row["payload"]
            if payload.get("op") != "homodyne":
                continue
            instance = str(payload["instance"])
            if instance not in run.channels:
                continue
            slot = int(payload["slot"])
            if 0 <= slot < slots:
                samples.setdefault(slot, {})[instance] = float(payload["value"])
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    return samples


def _continuous_reference(
    run_old,
    run_new,
    samples,
    *,
    switch_slot: int,
    slots: int,
    channel: str = "hd",
    reset_slot: int | None = None,
):
    """Independent continuous loop using ``advance_lab_engineering`` directly."""
    from dataclasses import replace

    from cvsim.tdm.response import initialize_response

    state = initialize_lab_engineering_state(run_old)
    windows: dict[int, dict[str, dict[str, Any]]] = {}
    records: dict[int, dict[str, Any]] = {}
    waveforms: dict[int, dict[str, Any]] = {}
    for slot in range(slots):
        if reset_slot is not None and slot == reset_slot:
            ch = run_new.channels[channel]
            fresh = initialize_response(ch.response_plan, 1)
            state = state.copy()
            state.progress[channel].response_state = replace(
                fresh,
                sample_index=slot * int(ch.points_per_slot),
                last_time_s=slot * int(ch.points_per_slot) * float(ch.response_plan.dt),
            )
        active = run_new if slot >= switch_slot else run_old
        step = advance_lab_engineering(
            active, state, slot, samples[slot], slot_end_s=(slot + 1) * PERIOD
        )
        state = step.state
        for row in step.windows:
            if row["detector"] != channel:
                continue
            w_slot = int(math.floor(float(row["start_s"]) / PERIOD + 1e-9))
            windows.setdefault(w_slot, {})[row["name"]] = row
        for rec in step.records:
            if rec["instance"] == channel:
                records[int(rec["slot"])] = rec
        for block in step.waveforms:
            if block["detector"] == channel:
                waveforms[int(block["slot"])] = block
    pending = {
        int(entry["slot"]): dict(entry)
        for entry in state.progress[channel].pending
    }
    return {
        "state": state,
        "windows": windows,
        "records": records,
        "waveforms": waveforms,
        "pending": pending,
    }


def _snapshot(store: ExperimentStore, exp_id: str) -> dict[str, Any]:
    branch = store.get_branch("main", exp_id)
    return {
        "branch": dict(branch),
        "stats": store.stats(),
        "session": store.load_committed(branch["branch_id"], branch["commit_id"]).to_dict(),
    }


def test_local_from_committed_session_matches_continuous_run(tmp_path: Path) -> None:
    doc = _single_path_doc(latency_s=83e-9, bandwidth_hz=1e8, adc=True)
    store, run_old = _build_store(tmp_path, doc, slots=8)
    before = _snapshot(store, "p7-local")
    source = resolve_analysis_source(
        store, "p7-local", "main", {"detector": "hd", "slot_start": 2, "slot_stop": 6}
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 2e8}},
    )
    # 83 ns latency spans three slots; 200 MHz single-pole tail decays within
    # one slot, so one slot of lookback is sufficient and provable.
    assert plan.execution == "local"
    assert plan.history_start_slot == 1
    assert plan.checkpoint_slot == 1
    assert plan.output_range == (2, 8)
    assert plan.recompute_range == (1, 8)
    assert plan.pairing["paired"] is True

    report = recompute_readout(store, plan)
    data = report.to_dict()
    assert data["read_only"] is True
    assert data["source"]["detector"] == "hd"
    meta = data["recompute"]
    assert meta["execution"] == "local"
    assert meta["checkpoint_used"] == 1
    assert meta["truly_reused_slots"] == 1
    assert meta["replayed_prefix_slots"] == 0
    assert meta["new_model_slots"] == 7
    assert meta["total_computed_slots"] == 7
    assert meta["cached_hit_slots"] == 0
    assert meta["optical_replay_slots"] == 8
    assert meta["optical_replay_ms"] >= 0.0
    assert meta["original_unchanged"] is True
    assert meta["fallback_reason"] is None
    assert meta["samples"]["verified_by_replay"] is True
    assert meta["pairing"]["paired"] is True

    # Independent continuous reference: old model for slot 0, new bandwidth
    # from slot 1 onward, driven by the raw advance function.
    doc_new = _single_path_doc(latency_s=83e-9, bandwidth_hz=2e8, adc=True)
    run_new = prepare_engineering_run(
        doc_new["project"], _settings(8), None, None, doc_new["engineering"]
    )
    samples = _ideal_samples_from_store(store, "p7-local", run_old, 8)
    reference = _continuous_reference(run_old, run_new, samples, switch_slot=1, slots=8)

    assert [row["slot"] for row in data["rows"]] == [2, 3, 4, 5]
    by_slot = {row["slot"]: row for row in data["rows"]}
    for slot in (2, 3, 4, 5):
        row = by_slot[slot]
        for item in row["windows"]:
            ref_window = reference["windows"][slot][item["name"]]
            assert item["new_valid"] == bool(ref_window["valid"])
            if ref_window["valid"]:
                assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)
            else:
                assert item["new"] is None
                assert item["new_reason"] == ref_window["reason"]
                assert item["difference"] is None
        # Delivery state matches the independent loop, including pending slots.
        delivery = row["delivery"]
        if slot in reference["records"]:
            ref_rec = reference["records"][slot]
            assert delivery["delivered"] is True
            assert delivery["pending"] is False
            assert delivery["record"]["available_s"] == pytest.approx(ref_rec["available_s"])
            assert delivery["record"]["delivered_s"] == pytest.approx(ref_rec["delivered_s"])
            assert row["windows"][0]["delivery"]["quantized"] is True
        else:
            ref_pending = reference["pending"][slot]
            assert delivery["delivered"] is False
            assert delivery["pending"] is True
            assert row["windows"][0]["delivery"]["available_s"] == pytest.approx(
                ref_pending["available_s"]
            )
    # 83 ns delivery: slots 2, 3 and 4 are delivered by slot 8; slot 5 waits.
    assert by_slot[2]["delivery"]["delivered"] is True
    assert by_slot[3]["delivery"]["delivered"] is True
    assert by_slot[4]["delivery"]["delivered"] is True
    assert by_slot[5]["delivery"]["pending"] is True
    pending_slots = {entry["slot"] for entry in meta["pending"]}
    assert {5, 6, 7}.issubset(pending_slots)
    assert data["summary"]["missing_reasons"] == {"pending_delivery": 1}

    # Waveform blocks for delivered slots match reference samples/codes/times.
    blocks = {block["slot"]: block for block in meta["blocks"]}
    assert set(blocks) >= {2, 3}
    for slot in (2, 3):
        ref_block = reference["waveforms"][slot]
        block = blocks[slot]
        assert block["quantized"] is True
        assert block["sample_count"] == ref_block["sample_count"] == 40
        assert block["times_s"] == pytest.approx(ref_block["samples"]["times_s"], abs=1e-18)
        assert block["sample_indices"] == ref_block["samples"]["sample_indices"]
        assert block["codes"] == ref_block["samples"]["codes"]
        assert block["reconstructed_v"] == pytest.approx(
            ref_block["samples"]["reconstructed_v"], abs=1e-15
        )
        assert block["delivered_s"] == pytest.approx(ref_block["delivered_s"])
        assert block["valid"] == ref_block["valid"]
    # Filter state and pending queue match the independent final state.
    ref_progress = reference["state"].progress["hd"]
    assert meta["filter_state"]["sample_index"] == ref_progress.response_state.sample_index
    assert meta["filter_state"]["slot"] == ref_progress.slot

    # Parent experiment and committed session are untouched.
    after = _snapshot(store, "p7-local")
    assert after["branch"] == before["branch"]
    assert after["stats"] == before["stats"]
    assert after["session"] == before["session"]


def test_zero_change_reproduces_original_records(tmp_path: Path) -> None:
    doc = _single_path_doc(latency_s=3e-9, bandwidth_hz=1e8, adc=True)
    store, _ = _build_store(tmp_path, doc, exp_id="p7-zero", slots=6)
    source = resolve_analysis_source(
        store, "p7-zero", "main", {"detector": "hd", "slot_start": 2, "slot_stop": 4}
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 1e8}},
    )
    assert plan.category == "noop" and plan.execution == "none"
    report = recompute_readout(store, plan)
    data = report.to_dict()
    assert data["recompute"]["execution"] == "local_zero_change"
    assert data["recompute"]["effective_change"] is False
    assert [row["slot"] for row in data["rows"]] == [2, 3]
    for row in data["rows"]:
        for item in row["windows"]:
            assert item["new_valid"] is True
            assert item["original_valid"] is True
            assert item["new"] == pytest.approx(item["original"], abs=1e-15)
            assert item["difference"] == pytest.approx(0.0, abs=1e-15)


def test_recompute_readout_grid_change_is_independent(tmp_path: Path) -> None:
    doc = _single_path_doc(latency_s=3e-9, bandwidth_hz=1e8, sample_rate_hz=1e9, adc=True)
    store, run_old = _build_store(tmp_path, doc, exp_id="p7-grid", slots=6)
    source = resolve_analysis_source(
        store, "p7-grid", "main", {"detector": "hd", "slot_start": 2, "slot_stop": 4}
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"clock": {"sample_rate_hz": 2e9}}},
    )
    assert plan.execution == "full_recompute"
    assert plan.history_start_slot == 0
    assert plan.checkpoint_slot is None
    assert plan.pairing["paired"] is False
    assert plan.pairing["grid_changed"] is True
    assert plan.fallback_reason == "grid_changed_no_shared_noise_process"

    report = recompute_readout(store, plan)
    data = report.to_dict()
    meta = data["recompute"]
    assert meta["grid_changed"] is True
    assert meta["pairing"]["paired"] is False
    assert meta["pairing"]["independent_branch"] is True
    assert meta["truly_reused_slots"] == 0
    assert meta["fallback_reason"] == "grid_changed_no_shared_noise_process"
    # Independent reference uses the new clock from slot 0 without local API.
    doc_new = _single_path_doc(
        latency_s=3e-9, bandwidth_hz=1e8, sample_rate_hz=2e9, adc=True
    )
    run_new = prepare_engineering_run(
        doc_new["project"], _settings(6), None, None, doc_new["engineering"]
    )
    samples = _ideal_samples_from_store(store, "p7-grid", run_old, 6)
    reference = _continuous_reference(run_old, run_new, samples, switch_slot=0, slots=6)
    by_slot = {row["slot"]: row for row in data["rows"]}
    for slot in (2, 3):
        for item in by_slot[slot]["windows"]:
            ref_window = reference["windows"][slot][item["name"]]
            assert item["new_valid"] == bool(ref_window["valid"])
            if ref_window["valid"]:
                assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)
        block = next(b for b in meta["blocks"] if b["slot"] == slot)
        ref_block = reference["waveforms"][slot]
        assert block["sample_count"] == ref_block["sample_count"] == 80
        assert block["codes"] == ref_block["samples"]["codes"]
        assert block["times_s"] == pytest.approx(ref_block["samples"]["times_s"], abs=1e-18)


def test_recompute_readout_fallback_and_pending_cases(tmp_path: Path) -> None:
    doc = _single_path_doc(latency_s=83e-9, bandwidth_hz=1e8, adc=True)
    store, run_old = _build_store(tmp_path, doc, exp_id="p7-fallback", slots=8)
    source = resolve_analysis_source(
        store, "p7-fallback", "main", {"detector": "hd", "slot_start": 2, "slot_stop": 6}
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 2e8}},
    )
    assert plan.execution == "local"
    assert plan.history_start_slot == 1
    # Corrupt the chosen checkpoint after preview: execution must fall back to
    # a strict recompute instead of using a damaged snapshot.
    chosen = plan.checkpoint_commit_id
    assert chosen is not None
    store._execute(
        "UPDATE commits SET checkpoint_digest=? WHERE commit_id=?", ("0" * 64, chosen)
    )
    report = recompute_readout(store, plan)
    data = report.to_dict()
    meta = data["recompute"]
    assert meta["checkpoint_used"] is None
    assert meta["truly_reused_slots"] == 0
    assert meta["replayed_prefix_slots"] == 1
    assert meta["new_model_slots"] == 7
    assert meta["checkpoint_skipped"] is not None
    assert meta["fallback_reason"] in {"no_checkpoint_before_start", "checkpoint_unusable"}
    # Values still match the independent continuous reference.
    doc_new = _single_path_doc(latency_s=83e-9, bandwidth_hz=2e8, adc=True)
    run_new = prepare_engineering_run(
        doc_new["project"], _settings(8), None, None, doc_new["engineering"]
    )
    samples = _ideal_samples_from_store(store, "p7-fallback", run_old, 8)
    reference = _continuous_reference(run_old, run_new, samples, switch_slot=1, slots=8)
    for row in data["rows"]:
        if row["slot"] >= 6:
            continue
        for item in row["windows"]:
            ref_window = reference["windows"][row["slot"]][item["name"]]
            assert item["new_valid"] == bool(ref_window["valid"])
            if ref_window["valid"]:
                assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)

    # Selection beyond the committed range is not invented; the plan output
    # range already stops at committed slots, and explicit reset is marked.
    reset_plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7, "reset_history": True}},
    )
    assert reset_plan.change_summary["reset_history"] is True
    assert reset_plan.history_start_slot == 2
    assert reset_plan.checkpoint_slot == 2
    reset_report = recompute_readout(store, reset_plan).to_dict()
    assert reset_report["recompute"]["reset_history"] is True
    assert reset_report["recompute"]["truly_reused_slots"] == 2
    assert reset_report["recompute"]["new_model_slots"] == 6


def test_recompute_readout_rejects_feedback_and_infeasible(tmp_path: Path) -> None:
    doc = _single_path_doc(latency_s=3e-9, bandwidth_hz=1e8, adc=False)
    # Adding a slot control makes the readout drive later optical controls.
    doc["engineering"]["slot_controls"] = [
        {"slot": 0, "effective_s": 200e-9, "target": "hd"}
    ]
    store, _ = _build_store(tmp_path, doc, exp_id="p7-feedback", slots=6)
    source = resolve_analysis_source(
        store, "p7-feedback", "main", {"detector": "hd", "slot_start": 2, "slot_stop": 4}
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
    )
    assert plan.requires_feedback_recompute is True
    assert plan.affected_controls
    with pytest.raises(RecomputeError) as feedback_exc:
        recompute_readout(store, plan)
    assert feedback_exc.value.code == "requires_feedback_recompute"

    # Non-readout plans are rejected rather than silently recomputed.
    layout_plan = plan_recompute(store, source, {"kind": "layout"})
    with pytest.raises(RecomputeError) as not_readout:
        recompute_readout(store, layout_plan)
    assert not_readout.value.code == "not_readout_recompute"


def test_bandwidth_change_derives_tail_history_or_falls_back_without_reset(
    tmp_path: Path,
) -> None:
    """Low-bandwidth IIR tail cannot be silently reset at the selection start.

    ADC is disabled so quantization cannot mask a dropped filter state.  The
    independent reference applies the new 50 MHz single-pole model from slot 0
    and never resets the causal filter.
    """
    doc = _single_path_doc(latency_s=3e-9, bandwidth_hz=1e8, adc=False)
    store, run_old = _build_store(tmp_path, doc, exp_id="p7-iir-tail", slots=6)
    source = resolve_analysis_source(
        store, "p7-iir-tail", "main", {"detector": "hd", "slot_start": 2, "slot_stop": 5}
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
    )
    # Required tail is ~88 samples (> one 40-sample slot), so slot 2 cannot
    # prove a finite prefix: full slot-0 replay must be reported.
    assert plan.execution == "full_recompute"
    assert plan.history_start_slot == 0
    assert plan.checkpoint_slot is None
    assert plan.fallback_reason == "no_compatible_history"
    assert any(d.get("code") == "filter_history_insufficient" for d in plan.diagnostics)
    report = recompute_readout(store, plan).to_dict()
    meta = report["recompute"]
    assert meta["execution"] == "full_recompute"
    assert meta["truly_reused_slots"] == 0
    assert "filter_history_reset" not in [
        d.get("code") for d in meta["pairing"].get("diagnostics", [])
    ]

    doc_new = _single_path_doc(latency_s=3e-9, bandwidth_hz=5e7, adc=False)
    run_new = prepare_engineering_run(
        doc_new["project"], _settings(6), None, None, doc_new["engineering"]
    )
    samples = _ideal_samples_from_store(store, "p7-iir-tail", run_old, 6)
    reference = _continuous_reference(run_old, run_new, samples, switch_slot=0, slots=6)
    by_slot = {row["slot"]: row for row in report["rows"]}
    for slot in (2, 3, 4):
        for item in by_slot[slot]["windows"]:
            ref_window = reference["windows"][slot][item["name"]]
            assert item["new_valid"] is bool(ref_window["valid"])
            if ref_window["valid"]:
                assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)


def test_explicit_reset_history_is_the_only_path_that_clears_filter_tail(
    tmp_path: Path,
) -> None:
    doc = _single_path_doc(latency_s=3e-9, bandwidth_hz=1e8, adc=False)
    store, run_old = _build_store(tmp_path, doc, exp_id="p7-reset", slots=8)
    source = resolve_analysis_source(
        store, "p7-reset", "main", {"detector": "hd", "slot_start": 4, "slot_stop": 6}
    )
    # Without reset, 50 MHz lookback is three slots -> local from slot 1.
    keep_plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
    )
    assert keep_plan.execution == "local"
    assert keep_plan.history_start_slot == 1

    reset_plan = plan_recompute(
        store,
        source,
        {
            "kind": "readout",
            "channel": "hd",
            "patch": {"bandwidth_hz": 5e7, "reset_history": True},
        },
    )
    assert reset_plan.execution == "local"
    assert reset_plan.history_start_slot == 4
    assert reset_plan.pairing["reason"] == "explicit_history_reset"
    reset_report = recompute_readout(store, reset_plan).to_dict()
    assert reset_report["recompute"]["reset_history"] is True

    doc_new = _single_path_doc(latency_s=3e-9, bandwidth_hz=5e7, adc=False)
    run_new = prepare_engineering_run(
        doc_new["project"], _settings(8), None, None, doc_new["engineering"]
    )
    samples = _ideal_samples_from_store(store, "p7-reset", run_old, 8)
    reset_reference = _continuous_reference(
        run_old,
        run_new,
        samples,
        switch_slot=4,
        slots=8,
        reset_slot=4,
    )
    no_reset_reference = _continuous_reference(
        run_old, run_new, samples, switch_slot=4, slots=8
    )
    by_slot = {row["slot"]: row for row in reset_report["rows"]}
    for slot in (4, 5):
        for item in by_slot[slot]["windows"]:
            ref_window = reset_reference["windows"][slot][item["name"]]
            assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)
    slot4_reset = by_slot[4]["windows"][0]["new"]
    slot4_keep = no_reset_reference["windows"][4]["full"]["value"]
    assert abs(slot4_reset - slot4_keep) > 1e-4


def _build_fork_store(
    tmp_path: Path,
    exp_id: str,
    *,
    prefix_slots: int = 2,
    total_slots: int = 5,
    random_policy: Any = "same",
    policy_patch: dict[str, Any] | None = None,
):
    doc = _single_path_doc(latency_s=3e-9, bandwidth_hz=1e8, adc=False)
    run = prepare_engineering_run(
        doc["project"], _settings(total_slots), None, None, doc["engineering"]
    )
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    for _ in range(prefix_slots):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", exp_id)
        store.commit(
            {
                "experiment_id": exp_id,
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    branch_ref = "main"
    if random_policy != "same" or policy_patch is not None:
        child = fork_branch(
            {"experiment_id": exp_id, "branch_id": "main", "commit_id": "HEAD"},
            policy_patch=policy_patch,
            random_policy=random_policy,
            store=store,
            branch_name="child",
        )
        branch_ref = child.branch_id
        session = store.load_committed(child.branch_id, child.commit_id)
    for _ in range(prefix_slots, total_slots):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch(branch_ref, exp_id)
        store.commit(
            {
                "experiment_id": exp_id,
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    return store, run, branch_ref


def test_branch_independent_and_paired_recompute_uses_branch_identity(
    tmp_path: Path,
) -> None:
    for random_policy in (
        {"policy": "independent", "tag": "p7-independent"},
        {"policy": "paired", "tag": "p7-paired"},
    ):
        exp_id = f"p7-{random_policy['policy']}"
        store, run_old, branch_ref = _build_fork_store(
            tmp_path,
            exp_id,
            prefix_slots=2,
            total_slots=5,
            random_policy=random_policy,
        )
        source = resolve_analysis_source(
            store,
            exp_id,
            branch_ref,
            {"detector": "hd", "slot_start": 2, "slot_stop": 4},
        )
        plan = plan_recompute(
            store,
            source,
            {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
        )
        assert plan.execution == "full_recompute"
        report = recompute_readout(store, plan).to_dict()
        meta = report["recompute"]
        assert meta["samples"]["verified_by_replay"] is True
        # Replayed samples must equal the child branch records, including the
        # parent-shared prefix and branch-identity suffix.
        samples = _ideal_samples_from_store(
            store, exp_id, run_old, 5, branch_ref=branch_ref
        )
        doc_new = _single_path_doc(latency_s=3e-9, bandwidth_hz=5e7, adc=False)
        run_new = prepare_engineering_run(
            doc_new["project"], _settings(5), None, None, doc_new["engineering"]
        )
        reference = _continuous_reference(run_old, run_new, samples, switch_slot=0, slots=5)
        by_slot = {row["slot"]: row for row in report["rows"]}
        for slot in (2, 3):
            for item in by_slot[slot]["windows"]:
                ref_window = reference["windows"][slot][item["name"]]
                assert item["new_valid"] is bool(ref_window["valid"])
                if ref_window["valid"]:
                    assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)


def test_multi_setting_and_repeat_recompute_filters_frozen_inputs(
    tmp_path: Path,
) -> None:
    # Repeat identity: report and rows must carry the configured repeat, not 0.
    doc = _single_path_doc(latency_s=3e-9, bandwidth_hz=1e8, adc=False)
    settings = _settings(4)
    settings["repeat"] = 1
    run = prepare_engineering_run(
        doc["project"], settings, None, None, doc["engineering"]
    )
    store = ExperimentStore(tmp_path / "p7-repeat.db")
    store.create_experiment("p7-repeat", run, engineering_run=run)
    session = open_session(run)
    for _ in range(4):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", "p7-repeat")
        store.commit(
            {
                "experiment_id": "p7-repeat",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    source = resolve_analysis_source(
        store,
        "p7-repeat",
        "main",
        {"detector": "hd", "slot_start": 1, "slot_stop": 3, "repeat": 1},
    )
    plan = plan_recompute(
        store,
        source,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
    )
    report = recompute_readout(store, plan).to_dict()
    assert report["source"]["repeat"] == 1
    assert all(row["repeat"] == 1 for row in report["rows"])
    assert report["recompute"]["samples"]["verified_by_replay"] is True

    # Two-setting x/p experiment: rows and replay are scoped to the requested
    # setting and never mix identical slot numbers across quadratures.
    xingqi = json.loads(
        (Path(__file__).resolve().parent / "fixtures" / "p5" / "xingqi_v1.json").read_text(
            encoding="utf-8"
        )
    )
    base = json.loads(
        (
            Path(__file__).resolve().parent
            / "fixtures"
            / "p7"
            / "adc_voltage_project.json"
        ).read_text(encoding="utf-8")
    )
    engineering = copy.deepcopy(base["engineering"])
    engineering["delays"] = {}
    engineering["receivers"] = {"HD_A": copy.deepcopy(base["engineering"]["receivers"]["hd"])}
    engineering["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    ]
    engineering["delivery"]["latency_s"] = 3e-9
    engineering["storage"] = {"retain_waveforms": True, "history": "windowed"}
    multi_settings = _settings(2)
    multi_settings["quadratures"] = ["x", "p"]
    multi_run = prepare_engineering_run(
        xingqi, multi_settings, None, None, engineering
    )
    multi_store = ExperimentStore(tmp_path / "p7-multi.db")
    multi_store.create_experiment("p7-multi", multi_run, engineering_run=multi_run)
    multi_session = open_session(multi_run)
    for _ in range(4):
        transition = advance(multi_session)
        multi_session = transition.session
        branch = multi_store.get_branch("main", "p7-multi")
        multi_store.commit(
            {
                "experiment_id": "p7-multi",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    assert multi_session.setting_name == "p"
    for setting in ("x", "p"):
        source_m = resolve_analysis_source(
            multi_store,
            "p7-multi",
            "main",
            {"detector": "HD_A", "slot_start": 0, "slot_stop": 2, "setting": setting},
        )
        assert source_m.setting == setting
        plan_m = plan_recompute(
            multi_store,
            source_m,
            {"kind": "readout", "channel": "HD_A", "patch": {"bandwidth_hz": 5e7}},
        )
        report_m = recompute_readout(multi_store, plan_m).to_dict()
        meta_m = report_m["recompute"]
        assert meta_m["samples"]["verified_by_replay"] is True
        assert [row["slot"] for row in report_m["rows"]] == [0, 1]
        assert all(row["setting"] == setting for row in report_m["rows"])
        samples_m = _ideal_samples_from_store(
            multi_store, "p7-multi", multi_run, 2, setting=setting
        )
        # Reject values from the other setting; each slot must match the
        # selected setting's committed sample.
        assert set(samples_m) == {0, 1}
        doc_new = _single_path_doc(latency_s=3e-9, bandwidth_hz=5e7, adc=False)
        # The xingqi network uses the same engineering channel; build the new
        # response model with the matching unit (voltage) and compare windows
        # against an independent continuous run driven by the scoped samples.
        eng_new = copy.deepcopy(engineering)
        eng_new["receivers"]["HD_A"]["electronic"]["bandwidth_hz"] = 5e7
        run_new = prepare_engineering_run(
            xingqi, multi_settings, None, None, eng_new
        )
        reference = _continuous_reference(
            multi_run, run_new, samples_m, switch_slot=0, slots=2, channel="HD_A"
        )
        by_slot = {row["slot"]: row for row in report_m["rows"]}
        for slot in (0, 1):
            for item in by_slot[slot]["windows"]:
                ref_window = reference["windows"][slot][item["name"]]
                assert item["new_valid"] is bool(ref_window["valid"])
                if ref_window["valid"]:
                    assert item["new"] == pytest.approx(ref_window["value"], abs=1e-12)
