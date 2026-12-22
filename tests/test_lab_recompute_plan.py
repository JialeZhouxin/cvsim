"""P7B recompute preview tests: no physics, checkpoint rules, change table."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cvsim.lab import engineering_run as engineering_run_module
from cvsim.lab import experiment_session
from cvsim.lab import experiment_store as store_module
from cvsim.lab.experiment_analysis import resolve_analysis_source
from cvsim.lab.experiment_commands import configure_default_service, reset_default_service
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    _select_checkpoint,
    plan_recompute,
)
from cvsim.lab.experiment_session import Transition, advance, open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.network_run import prepare_run
from cvsim.lab.server import app
from cvsim.tdm import digitizer as digitizer_module
from cvsim.tdm import engineering_runtime as runtime_module
from cvsim.tdm import incremental as incremental_module
from cvsim.tdm import response as response_module
from cvsim.tdm.network_io import parse_design

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
P4 = Path(__file__).resolve().parent / "fixtures" / "p4"
PERIOD = 40e-9

client = TestClient(app)


def _p7_doc() -> dict[str, Any]:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    return doc


def _p7_settings(slots: int = 6, *, budget: int = 64 * 1024 * 1024) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": budget,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def _build_engineering_store(
    tmp_path: Path,
    *,
    exp_id: str = "p7-plan",
    slots: int = 6,
    slot0_checkpoint: bool = False,
    budget: int = 64 * 1024 * 1024,
):
    doc = _p7_doc()
    run = engineering_run_module.prepare_engineering_run(
        doc["project"], _p7_settings(slots, budget=budget), None, None, doc["engineering"]
    )
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    if slot0_checkpoint:
        transition = Transition(
            session=session,
            kind="checkpoint",
            setting=session.setting_name,
            slot=session.run_state.slot,
            event_index=session.run_state.event_index,
            slot_open=session.run_state.slot_open,
            completed_slots=0,
            phase=session.phase,
            records=(),
            moment_results=(),
            retained=None,
            finalized=False,
        )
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


def _snapshot(store: ExperimentStore) -> dict[str, Any]:
    commits = store._execute(
        "SELECT commit_id, version, result_rows FROM commits ORDER BY order_index"
    ).fetchall()
    branches = store._execute(
        "SELECT branch_key, head_commit_id, head_version FROM branches"
    ).fetchall()
    return {
        "stats": store.stats(),
        "commits": [(r["commit_id"], r["version"], r["result_rows"]) for r in commits],
        "branches": [(r["branch_key"], r["head_commit_id"], r["head_version"]) for r in branches],
    }


def _source(store: ExperimentStore, exp_id: str = "p7-plan", start: int = 4, stop: int = 6):
    return resolve_analysis_source(
        store, exp_id, "main", {"detector": "hd", "slot_start": start, "slot_stop": stop}
    )


def test_preview_does_not_run_physics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ = _build_engineering_store(tmp_path, slots=6)
    before = _snapshot(store)
    source = _source(store, start=4, stop=6)

    def forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("recompute preview must not run physics or create branches")

    monkeypatch.setattr(incremental_module.IncrementalRunner, "__init__", forbid)
    monkeypatch.setattr(engineering_run_module, "advance_lab_engineering", forbid)
    monkeypatch.setattr(engineering_run_module, "_process_slot_waveform", forbid)
    monkeypatch.setattr(runtime_module, "advance_engineering", forbid)
    monkeypatch.setattr(response_module, "advance_response", forbid)
    monkeypatch.setattr(digitizer_module, "digitize", forbid)
    monkeypatch.setattr(experiment_session, "advance", forbid)
    monkeypatch.setattr(store_module.ExperimentStore, "create_branch", forbid)
    for change in (
        {"kind": "layout"},
        {
            "kind": "window",
            "windows": [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}],
        },
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
        {"kind": "readout", "channel": "hd", "patch": {"clock": {"period_s": 0.5e-9}}},
        {
            "kind": "parameter",
            "instance": "bs",
            "param": "theta",
            "value": -0.6,
            "effective_from_slot": 3,
        },
        {"kind": "delay", "instance": "dly", "value": 2},
        {"kind": "process"},
        {"kind": "topology"},
    ):
        plan = plan_recompute(store, source, change)
        data = plan.to_dict()
        assert data["preview_only"] is True
        assert data["version"] == "recompute_plan_v1"
        # The whole preview must be JSON-serializable.
        json.dumps(data)
        assert data["commit_id"] == source.commit_id
        assert data["commit_version"] == source.commit_version
        assert data["prepared_fingerprint"] == source.prepared_fingerprint
        assert "change_digest" in data and len(data["change_digest"]) == 64
        assert isinstance(data["budget"], dict)
        assert "within_budget" in data["budget"]
    after = _snapshot(store)
    assert after == before


def test_checkpoint_must_precede_first_affected_event(tmp_path: Path) -> None:
    store, _ = _build_engineering_store(tmp_path, slots=6, slot0_checkpoint=True)
    source = _source(store, start=4, stop=6)
    plan = plan_recompute(
        store, source, {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
    )
    assert plan.category == "readout"
    assert plan.first_affected_slot == 4
    assert plan.history_start_slot == 1
    assert plan.checkpoint_slot is not None
    assert plan.checkpoint_slot <= plan.history_start_slot <= plan.first_affected_slot
    assert plan.checkpoint_status == "verified"
    assert plan.execution == "local"
    assert plan.fallback_reason is None
    assert plan.recompute_range == (1, 6)
    assert plan.output_range == (4, 6)
    assert plan.pairing["paired"] is True
    assert plan.pairing["reason"] == "same_sample_grid_model_changed"
    assert plan.pairing["paired_slots"] == [4, 5]
    assert plan.affected_channels == ("hd",)

    # Slot 0 checkpoint is accepted when the history must start at slot 0.
    source_early = _source(store, start=2, stop=6)
    early = plan_recompute(
        store, source_early, {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
    )
    assert early.history_start_slot == 0
    assert early.checkpoint_slot == 0
    assert early.execution == "local"
    assert early.fallback_reason is None
    assert early.replay_prefix_range is None
    assert early.recompute_range == (0, 6)

    # Without a slot 0 checkpoint the same history start falls back to a full
    # strict recompute from slot 0.
    store2, _ = _build_engineering_store(tmp_path, exp_id="no-zero", slots=6)
    early2 = plan_recompute(
        store2,
        _source(store2, "no-zero", start=2, stop=6),
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
    )
    assert early2.history_start_slot == 0
    assert early2.checkpoint_slot is None
    assert early2.execution == "full_recompute"
    assert early2.fallback_reason == "no_compatible_history"

    # Corrupted checkpoint snapshot is skipped in favour of an earlier valid one.
    chosen = plan.checkpoint_commit_id
    assert chosen is not None
    store._execute(
        "UPDATE commits SET checkpoint_digest=? WHERE commit_id=?",
        ("0" * 64, chosen),
    )
    fallback = plan_recompute(
        store, source, {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}}
    )
    codes = [d.get("code") for d in fallback.diagnostics]
    assert "checkpoint_unusable" in codes
    if fallback.checkpoint_commit_id is not None:
        assert fallback.checkpoint_commit_id != chosen
        assert fallback.checkpoint_slot <= fallback.history_start_slot
    else:
        assert fallback.execution == "full_recompute"
        assert fallback.fallback_reason == "no_checkpoint_before_history_start"

    # Corrupting every early checkpoint forces an explicit full fallback.
    store3, _ = _build_engineering_store(tmp_path, exp_id="all-bad", slots=6)
    for row in store3._execute("SELECT commit_id FROM commits").fetchall():
        store3._execute(
            "UPDATE commits SET checkpoint_digest=? WHERE commit_id=?",
            ("0" * 64, row["commit_id"]),
        )
    # The source commit itself cannot even be loaded; build a source before
    # corrupting is required for this negative case, so use a fresh store and
    # corrupt only ancestors preceding the bound commit.
    store4, _ = _build_engineering_store(tmp_path, exp_id="anc-bad", slots=6)
    source4 = _source(store4, "anc-bad", start=4, stop=6)
    lineage = store4.resolve_lineage("anc-bad", "main", commit_id=source4.commit_id)["lineage"]
    for item in lineage[:-1]:
        store4._execute(
            "UPDATE commits SET checkpoint_digest=? WHERE commit_id=?",
            ("0" * 64, item["commit_id"]),
        )
    forced = plan_recompute(
        store4,
        source4,
        {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
    )
    assert forced.checkpoint_slot is None
    assert forced.execution == "full_recompute"
    assert forced.fallback_reason == "no_checkpoint_before_history_start"
    assert "no_checkpoint" in [d.get("code") for d in forced.diagnostics]

    # A checkpoint whose pending_ideal belongs to another slot is treated as an
    # unverified partial-slot boundary and skipped for an earlier complete one.
    store5, _ = _build_engineering_store(tmp_path, exp_id="pending", slots=6)
    head = store5.get_branch("main", "pending")
    head_session = store5.load_committed(head["branch_id"], head["commit_id"])
    pending_ideal = {(9, "hd"): 0.25}
    patched_state = dataclasses.replace(
        head_session,
        engineering_state=dataclasses.replace(
            head_session.engineering_state, pending_ideal=pending_ideal
        ),
    )
    transition = Transition(
        session=patched_state,
        kind="fork",
        setting=patched_state.setting_name,
        slot=patched_state.run_state.slot,
        event_index=patched_state.run_state.event_index,
        slot_open=patched_state.run_state.slot_open,
        completed_slots=patched_state.completed_slots,
        phase=patched_state.phase,
        records=(),
        moment_results=(),
        retained=None,
        finalized=patched_state.finalized,
    )
    receipt = store5.commit(
        {
            "experiment_id": "pending",
            "branch_id": head["branch_id"],
            "commit_id": head["commit_id"],
            "version": head["version"],
        },
        transition,
    )
    source5 = _source(store5, "pending", start=4, stop=6)
    picked = _select_checkpoint(
        store5,
        source5,
        max_completed_slots=6,
        setting="default",
        allow_partial_pending_slots={6},
    )
    assert picked["commit_id"] is not None
    assert picked["commit_id"] != receipt.commit_id
    assert picked["completed_slots"] == 6
    assert any(
        d.get("code") == "checkpoint_pending_slot_unverified" for d in picked["diagnostics"]
    )


@pytest.mark.parametrize(
    ("change", "execution", "category"),
    [
        ({"kind": "layout"}, "none", "noop"),
        ({"kind": "colour"}, "none", "noop"),
        (
            {
                "kind": "window",
                "windows": [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}],
            },
            "offline_analysis",
            "window",
        ),
        (
            {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
            "local",
            "readout",
        ),
        (
            {
                "kind": "readout",
                "channel": "hd",
                "patch": {"adc": {"bits": 10, "vmin": -5.0, "vmax": 5.0}},
            },
            "local",
            "readout",
        ),
        (
            {
                "kind": "readout",
                "channel": "hd",
                "patch": {"bandwidth_hz": 5e7, "reset_history": True},
            },
            "local",
            "readout",
        ),
        (
            {"kind": "readout", "channel": "hd", "patch": {"clock": {"period_s": 0.5e-9}}},
            "full_recompute",
            "readout",
        ),
        (
            {
                "kind": "parameter",
                "instance": "bs",
                "param": "theta",
                "value": -0.6,
                "effective_from_slot": 3,
            },
            "full_recompute",
            "parameter",
        ),
        ({"kind": "delay", "instance": "dly", "value": 2}, "full_recompute", "delay"),
        ({"kind": "process"}, "full_recompute", "process"),
        ({"kind": "topology"}, "full_recompute", "topology"),
    ],
)
def test_change_table(
    tmp_path: Path,
    change: dict[str, Any],
    execution: str,
    category: str,
) -> None:
    store, _ = _build_engineering_store(tmp_path, slots=6)
    source = _source(store, start=4, stop=6)
    plan = plan_recompute(store, source, change)
    assert plan.category == category
    assert plan.execution == execution
    if category == "noop":
        assert plan.first_affected_slot is None
        assert plan.affected_channels == ()
        assert plan.budget["recompute_slots"] == 0
    elif category == "window":
        assert plan.output_range == (4, 6)
        assert plan.fallback_reason is None
        assert plan.pairing["paired"] is True
    elif category == "readout":
        assert plan.first_affected_slot == 4
        assert plan.affected_channels == ("hd",)
        if "clock" in change["patch"]:
            assert plan.history_start_slot == 0
            assert plan.checkpoint_slot is None
            assert plan.pairing["paired"] is False
            assert plan.pairing["independent_branch"] is True
            assert plan.fallback_reason == "grid_changed_no_shared_noise_process"
        elif change["patch"].get("reset_history"):
            assert plan.history_start_slot == 4
            assert plan.checkpoint_slot is not None and plan.checkpoint_slot <= 4
            assert plan.pairing["reason"] == "explicit_history_reset"
            assert plan.fallback_reason is None
        else:
            assert plan.history_start_slot == 1
            assert plan.checkpoint_slot == 1
            assert plan.pairing["paired"] is True
            assert plan.fallback_reason is None
            assert plan.budget["recompute_slots"] > 0
    elif category == "parameter":
        # Derived experiment runs a new frozen design from slot 0; preview must
        # report full, unpaired execution and a complete budget.
        assert plan.execution == "full_recompute"
        assert plan.first_affected_slot == 0
        assert plan.requires_new_experiment is True
        assert plan.invalidation is not None
        assert plan.invalidation["reason"] == "parameter_changed"
        assert plan.checkpoint_slot is None
        assert plan.history_start_slot == 0
        assert plan.output_range == (0, 6)
        assert plan.recompute_range == (0, 6)
        assert plan.pairing["paired"] is False
        assert plan.pairing["unpaired_slots"] == [0, 1, 2, 3, 4, 5]
        assert plan.budget["recompute_slots"] == 6
        assert plan.budget["output_slots"] == 6
        assert any(
            d.get("code") == "derived_experiment_full_recompute"
            for d in plan.diagnostics
        )
    elif category == "delay":
        assert plan.execution == "full_recompute"
        assert plan.fallback_reason == "delay_routing_changed"
        assert plan.requires_new_experiment is True
        assert "delay_queue_invalidated" in [d.get("code") for d in plan.diagnostics]
        assert plan.pairing["paired"] is False
    elif category == "process":
        assert plan.fallback_reason == "shared_noise_serial_dependency"
        assert "shared_process_invalidated" in [d.get("code") for d in plan.diagnostics]
    elif category == "topology":
        assert plan.fallback_reason is None
        assert plan.requires_new_experiment is True
        assert plan.invalidation is not None
        assert plan.invalidation["reason"] == "topology_changed"
        assert "topology_changed" in [d.get("code") for d in plan.diagnostics]


def test_readout_validation_and_budget_refusal(tmp_path: Path) -> None:
    store, _ = _build_engineering_store(tmp_path, slots=6)
    source = _source(store, start=4, stop=6)
    with pytest.raises(RecomputeError) as unknown_channel:
        plan_recompute(
            store,
            source,
            {"kind": "readout", "channel": "nope", "patch": {"bandwidth_hz": 5e7}},
        )
    assert unknown_channel.value.code == "unknown_channel"
    with pytest.raises(RecomputeError) as unsupported:
        plan_recompute(
            store,
            source,
            {"kind": "readout", "channel": "hd", "patch": {"mystery": 1}},
        )
    assert unsupported.value.code == "unsupported_readout_change"
    with pytest.raises(RecomputeError) as bad_adc:
        plan_recompute(
            store,
            source,
            {
                "kind": "readout",
                "channel": "hd",
                "patch": {"adc": {"bits": True, "vmin": -5, "vmax": 5}},
            },
        )
    assert bad_adc.value.code == "invalid_adc_override"
    with pytest.raises(RecomputeError) as bad_bandwidth:
        plan_recompute(
            store,
            source,
            {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": -1}},
        )
    assert bad_bandwidth.value.code == "invalid_change"
    noop = plan_recompute(
        store, source, {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 1e8}}
    )
    assert noop.category == "noop" and noop.execution == "none"
    with pytest.raises(RecomputeError) as window_ctrl:
        plan_recompute(store, source, {"kind": "window", "feeds_control": True})
    assert window_ctrl.value.code == "control_requires_recompute"

    # A frozen budget too small for the recompute makes the preview refuse
    # instead of dropping data.  Fault-inject a smaller budget on the prepared
    # run (a real run cannot be created with a budget below its own estimate).
    store_tiny, run_tiny = _build_engineering_store(tmp_path, exp_id="tiny", slots=6)
    tiny_source = _source(store_tiny, "tiny", start=4, stop=6)
    tight = dataclasses.replace(
        run_tiny,
        prepared=dataclasses.replace(
            run_tiny.prepared,
            settings={**run_tiny.prepared.settings, "budget_bytes": 1000},
        ),
    )
    original_getter = store_tiny.get_engineering_prepared
    store_tiny.get_engineering_prepared = lambda experiment_id: tight  # type: ignore[method-assign]
    try:
        refused = plan_recompute(
            store_tiny,
            tiny_source,
            {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
        )
    finally:
        store_tiny.get_engineering_prepared = original_getter  # type: ignore[method-assign]
    assert refused.execution == "reject"
    assert refused.feasible is False
    assert refused.fallback_reason == "budget_exceeded"
    assert refused.budget["within_budget"] is False
    assert "budget_exceeded" in [d.get("code") for d in refused.diagnostics]


def _build_ff_store(tmp_path: Path, *, slots: int = 5, committed: int = 2):
    raw = json.loads((P4 / "feedforward_v1.json").read_text(encoding="utf-8"))
    project = raw.get("project", raw)
    prepared = prepare_run(parse_design(project), {})
    store = ExperimentStore(tmp_path / "ff-plan.db")
    store.create_experiment("ff", prepared)
    session = open_session(prepared)
    for _ in range(committed):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", "ff")
        store.commit(
            {
                "experiment_id": "ff",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    return store


def test_policy_preview_native_feedforward(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _build_ff_store(tmp_path, slots=5, committed=2)
    before = _snapshot(store)

    def forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("policy preview must not advance or create branches")

    monkeypatch.setattr(experiment_session, "advance", forbid)
    monkeypatch.setattr(store_module.ExperimentStore, "create_branch", forbid)
    source_req = {"experiment_id": "ff", "branch": "main"}
    plan = plan_recompute(
        store,
        source_req,
        {
            "kind": "policy",
            "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0}}},
            "effective_from_slot": 3,
            "random_policy": "same",
        },
    )
    assert plan.category == "policy"
    assert plan.execution == "branch"
    assert plan.requires_new_branch is True
    assert plan.first_affected_slot == 3
    assert plan.first_affected_time_s == pytest.approx(3 * PERIOD)
    assert plan.committed_position["next_unexecuted_slot"] == 2
    assert plan.checkpoint_slot == 2
    assert plan.checkpoint_status == "verified"
    assert plan.replay_prefix_range == (2, 3)
    assert plan.recompute_range == (3, 5)
    assert plan.output_range == (3, 5)
    assert plan.affected_controls and plan.affected_controls[0]["target"] == "hd_i.phi"
    assert plan.pairing["paired"] is True
    assert plan.pairing["paired_slots"] == [3, 4]
    assert plan.pairing["unchanged_prefix_slots"] == [0, 1, 2]
    assert plan.change_summary["policy"]["controls"]["hd_i.phi"]["gain"] == 3.0
    assert plan.change_summary["effective_from_slot"] == 3
    assert plan.invalidation is not None
    assert plan.invalidation["reason"] == "future_control_policy"
    assert plan.budget["within_budget"] is True
    # Preview leaves the store untouched and creates no branch.
    assert _snapshot(store) == before
    assert [b["branch"] for b in store.list_branches("ff")] == ["main"]

    # Default effective slot is the next unexecuted slot.
    default_slot = plan_recompute(
        store,
        source_req,
        {"kind": "policy", "policy_patch": {"controls": {"hd_i.phi": {"gain": 1.5}}}},
    )
    assert default_slot.first_affected_slot == 2
    assert default_slot.checkpoint_slot == 2

    with pytest.raises(RecomputeError) as past:
        plan_recompute(
            store,
            source_req,
            {
                "kind": "policy",
                "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0}}},
                "effective_from_slot": 1,
            },
        )
    assert past.value.code == "policy_in_past"
    assert past.value.details["next_unexecuted_slot"] == 2
    with pytest.raises(RecomputeError) as future:
        plan_recompute(
            store,
            source_req,
            {
                "kind": "policy",
                "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0}}},
                "effective_from_slot": 5,
            },
        )
    assert future.value.code == "no_future_slots"
    with pytest.raises(RecomputeError) as bad_target:
        plan_recompute(
            store,
            source_req,
            {
                "kind": "policy",
                "policy_patch": {"controls": {"nope.out": {"gain": 1.0}}},
                "effective_from_slot": 3,
            },
        )
    assert bad_target.value.code == "unsupported_policy_target"
    independent = plan_recompute(
        store,
        source_req,
        {
            "kind": "policy",
            "policy_patch": {"controls": {"hd_i.phi": {"gain": 3.0}}},
            "effective_from_slot": 3,
            "random_policy": "independent",
        },
    )
    assert independent.pairing["paired"] is False
    assert independent.pairing["reason"] == "independent_random_policy"
    assert independent.random_policy == "independent"


def test_preview_api(tmp_path: Path) -> None:
    reset_default_service()
    store, _ = _build_engineering_store(tmp_path, exp_id="api-plan", slots=6)
    before = _snapshot(store)
    configure_default_service(store=store)
    try:
        base = "/network/experiments/api-plan/branches/main/recompute/preview"
        layout = client.post(
            base,
            json={"detector": "hd", "slot_start": 4, "slot_stop": 6, "change": {"kind": "layout"}},
        )
        assert layout.status_code == 200, layout.text
        body = layout.json()
        assert body["preview_only"] is True
        assert body["execution"] == "none" and body["category"] == "noop"

        readout = client.post(
            base,
            json={
                "detector": "hd",
                "slot_start": 4,
                "slot_stop": 6,
                "change": {"kind": "readout", "channel": "hd", "patch": {"bandwidth_hz": 5e7}},
            },
        )
        assert readout.status_code == 200, readout.text
        data = readout.json()
        assert data["execution"] == "local"
        assert data["checkpoint_slot"] == 1
        assert data["first_affected_slot"] == 4
        assert data["output_range"] == [4, 6]

        bad = client.post(
            base,
            json={
                "detector": "hd",
                "slot_start": 4,
                "slot_stop": 6,
                "change": {"kind": "mystery"},
            },
        )
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "unsupported_change_kind"
        no_change = client.post(base, json={"detector": "hd", "slot_start": 4, "slot_stop": 6})
        assert no_change.status_code == 422
        # Unknown top-level field is rejected.
        extra = client.post(
            base,
            json={
                "detector": "hd",
                "slot_start": 4,
                "slot_stop": 6,
                "change": {"kind": "layout"},
                "mystery": 1,
            },
        )
        assert extra.status_code == 422
        assert extra.json()["detail"]["code"] == "unsupported_field"
        assert _snapshot(store) == before
    finally:
        reset_default_service()


def test_parameter_preview_validates_slot_range_and_parameter_membership(
    tmp_path: Path,
) -> None:
    store, _ = _build_engineering_store(tmp_path, slots=6)
    source = _source(store, start=4, stop=6)
    with pytest.raises(RecomputeError) as out_of_range:
        plan_recompute(
            store,
            source,
            {
                "kind": "parameter",
                "instance": "bs",
                "param": "theta",
                "value": -0.6,
                "effective_from_slot": 100,
            },
        )
    assert out_of_range.value.code == "invalid_change"
    with pytest.raises(RecomputeError) as negative:
        plan_recompute(
            store,
            source,
            {
                "kind": "parameter",
                "instance": "bs",
                "param": "theta",
                "value": -0.6,
                "effective_from_slot": -1,
            },
        )
    assert negative.value.code == "invalid_change"
    with pytest.raises(RecomputeError) as unknown_param:
        plan_recompute(
            store,
            source,
            {
                "kind": "parameter",
                "instance": "bs",
                "param": "nope",
                "value": -0.6,
                "effective_from_slot": 0,
            },
        )
    assert unknown_param.value.code == "unknown_parameter"
    # Valid boundary slot total_slots - 1 is accepted and still previews full
    # execution from slot 0 with a valid range.
    valid = plan_recompute(
        store,
        source,
        {
            "kind": "parameter",
            "instance": "bs",
            "param": "theta",
            "value": -0.6,
            "effective_from_slot": 5,
        },
    )
    assert valid.output_range == (0, 6)
    assert valid.execution == "full_recompute"


def test_quantized_override_requires_consistent_adc_semantics(tmp_path: Path) -> None:
    """P7 review: preview and runtime agree on quantized/ADC conflicts."""
    from cvsim.lab.engineering_local import (
        LocalRefinementError,
        _apply_channel_overrides,
    )
    from cvsim.lab.experiment_recompute import build_readout_overrides

    store, run = _build_engineering_store(tmp_path, exp_id="p7-adc", slots=6)
    channel = run.channels["hd"]
    assert channel.adc is not None
    with pytest.raises(RecomputeError) as null_adc_true:
        build_readout_overrides(run, "hd", {"adc": None, "quantized": True})
    assert null_adc_true.value.code == "invalid_quantized_override"
    with pytest.raises(RecomputeError) as adc_false:
        build_readout_overrides(
            run,
            "hd",
            {"adc": {"bits": 10, "vmin": -5.0, "vmax": 5.0}, "quantized": False},
        )
    assert adc_false.value.code == "invalid_quantized_override"
    # Runtime override validator must reject the same conflicts, not silently
    # coerce the flag in either direction.
    with pytest.raises(LocalRefinementError) as runtime_null:
        _apply_channel_overrides(
            run,
            {"hd": {"adc": None, "quantized": True}},
            start_slot=0,
            stop_slot=1,
        )
    assert runtime_null.value.code == "invalid_quantized_override"
    with pytest.raises(LocalRefinementError) as runtime_false:
        _apply_channel_overrides(
            run,
            {
                "hd": {
                    "adc": {"bits": 10, "vmin": -5.0, "vmax": 5.0},
                    "quantized": False,
                }
            },
            start_slot=0,
            stop_slot=1,
        )
    assert runtime_false.value.code == "invalid_quantized_override"
    # quantized=True without any ADC on the effective channel is rejected by
    # both builders; a channel truly without ADC cannot be marked quantized.
    no_adc_channel = dataclasses.replace(channel, adc=None, quantized=False)
    no_adc = dataclasses.replace(run, channels={**run.channels, "hd": no_adc_channel})
    with pytest.raises(RecomputeError) as no_adc_preview:
        build_readout_overrides(no_adc, "hd", {"quantized": True})
    assert no_adc_preview.value.code == "invalid_quantized_override"
    with pytest.raises(LocalRefinementError) as no_adc_runtime:
        _apply_channel_overrides(
            no_adc, {"hd": {"quantized": True}}, start_slot=0, stop_slot=1
        )
    assert no_adc_runtime.value.code == "invalid_quantized_override"
    # Turning quantization off while keeping the stored ADC is allowed and
    # consistent between preview and runtime.
    overrides, summary = build_readout_overrides(run, "hd", {"quantized": False})
    assert overrides["hd"]["quantized"] is False
    assert summary["quantized"] is False
    applied = _apply_channel_overrides(run, overrides, start_slot=0, stop_slot=1)
    assert applied[0].channels["hd"].quantized is False


def test_policy_preview_native_p4_completed_branch_reports_no_future(
    tmp_path: Path,
) -> None:
    """P7 review: completed native P4 branch never KeyErrors on position."""
    from cvsim.lab.experiment_session import finish_session

    raw = json.loads((P4 / "feedforward_v1.json").read_text(encoding="utf-8"))
    prepared = prepare_run(parse_design(raw), {})
    store = ExperimentStore(tmp_path / "ff-complete.db")
    store.create_experiment("ff-done", prepared)
    session = open_session(prepared)
    for _ in range(5):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", "ff-done")
        store.commit(
            {
                "experiment_id": "ff-done",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    finished = finish_session(session, "completed")
    branch = store.get_branch("main", "ff-done")
    store.commit(
        {
            "experiment_id": "ff-done",
            "branch_id": branch["branch_id"],
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        finished,
    )
    with pytest.raises(RecomputeError) as done:
        plan_recompute(
            store,
            {"experiment_id": "ff-done", "branch": "main"},
            {
                "kind": "policy",
                "policy_patch": {"controls": {"hd_i.phi": {"gain": 1.5}}},
            },
        )
    assert done.value.code == "no_future_slots"
    assert done.value.details["commit_id"]


def test_p82_frozen_pairing_scope_independent_of_selection(tmp_path: Path) -> None:
    import copy

    doc = json.loads(
        (
            Path(__file__).resolve().parent / "fixtures" / "p8" / "two_branch_v2.json"
        ).read_text(encoding="utf-8")
    )
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] in {"hd1", "hd2"}:
            inst["params"]["phi"] = 0.0
        if inst["id"] == "pm1":
            inst["params"]["theta"] = 0.0
    doc["project"]["run_defaults"]["acquisition_slots"] = 8
    full_window = {
        "name": "full",
        "start_s": 0.0,
        "stop_s": PERIOD,
        "integration": "rectangular",
    }
    doc["engineering"]["windows"] = [copy.deepcopy(full_window)]
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(full_window)]
        elif dev["id"] == "drv":
            dev["params"] = {"delay_s": 0.0, "hold": "slot_hold"}
        elif dev["id"] == "adc":
            dev["params"]["delivery_latency_s"] = 0.0
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }
    run = engineering_run_module.prepare_engineering_run(doc, settings)
    store = ExperimentStore(tmp_path / "p82-scope.db")
    store.create_experiment("p82-scope", run, engineering_run=run)
    session = open_session(run)
    for _ in range(8):
        transition = advance(session)
        session = transition.session
        branch = store.get_branch("main", "p82-scope")
        store.commit(
            {
                "experiment_id": "p82-scope",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }
    plans = [
        plan_recompute(
            store,
            {
                "experiment_id": "p82-scope",
                "branch": "main",
                "detector": "hd1",
                "slot_start": start,
                "slot_stop": stop,
            },
            change,
        )
        for start, stop in ((2, 4), (4, 6))
    ]
    assert plans[0].pairing == plans[1].pairing
    assert plans[0].pairing["paired_slots"] == list(range(0, 8))
    assert plans[0].pairing["unpaired_slots"] == []
    assert plans[0].pairing["unchanged_prefix_slots"] == []
    assert (
        plans[0].first_affected_control_target
        == plans[1].first_affected_control_target
    )
    first_data, second_data = (plan.to_dict() for plan in plans)
    assert first_data["selection_range"] == [2, 4]
    assert second_data["selection_range"] == [4, 6]
    assert first_data["display_range"] == [2, 4]
    assert second_data["display_range"] == [4, 6]
    assert first_data["actual_compute_range"] == [0, 8]
    assert second_data["actual_compute_range"] == [0, 8]


def test_window_preview_validates_windows_and_slot_bounds(tmp_path: Path) -> None:
    store, _ = _build_engineering_store(tmp_path, exp_id="p7-winval", slots=6)
    source = _source(store, "p7-winval", start=4, stop=6)
    legal = [
        {
            "name": "inner",
            "start_s": 10e-9,
            "stop_s": 30e-9,
            "integration": "rectangular",
        }
    ]
    legal_plan = plan_recompute(store, source, {"kind": "window", "windows": legal})
    assert legal_plan.category == "window"
    assert legal_plan.preview_kind == "offline_window"
    assert legal_plan.execution == "offline_analysis"
    full_plan = plan_recompute(
        store,
        source,
        {
            "kind": "window",
            "windows": [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}],
        },
    )
    assert full_plan.execution == "offline_analysis"

    cases = [
        ({"kind": "window"}, "invalid_windows"),
        ({"kind": "window", "windows": []}, "invalid_windows"),
        (
            {
                "kind": "window",
                "windows": [{"name": "inner", "start_s": 30e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [{"name": "inner", "start_s": -1e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [
                    {"name": "inner", "start_s": 10e-9, "stop_s": PERIOD + 1e-9}
                ],
            },
            "invalid_window",
        ),
    ]
    before = _snapshot(store)
    for change, code in cases:
        with pytest.raises(RecomputeError) as invalid:
            plan_recompute(store, source, change)
        assert invalid.value.code == code
    assert _snapshot(store) == before
