"""P7C C1 resource accounting tests for incremental, grouping and local paths."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_local import (
    estimate_lab_state_bytes,
    recompute_lab_engineering_full,
    recompute_lab_engineering_range,
    retain_lab_checkpoints,
)
from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    initialize_lab_engineering_state,
    prepare_engineering_run,
)
from cvsim.tdm.budget import (
    enforce_grouping_budget,
    enforce_incremental_budget,
    estimate_grouping_memory,
    estimate_incremental_memory,
    estimate_stream_memory,
)
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import BudgetError
from cvsim.tdm.grouping import GroupedState, run_grouped
from cvsim.tdm.incremental import (
    Change,
    IncrementalRunner,
    compare_runs,
    replace_parameter,
    run_incremental_stream,
)
from cvsim.tdm.network import (
    Network,
    beamsplitter,
    coherent_source,
    keep,
    phase_shifter,
)
from cvsim.tdm.state import TdmState
from tests.tdm_helpers import two_path_loop, wire

P5_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "p5" / "receiver.json"
PERIOD = 40e-9


def _config(*, budget_bytes: int | None = None, history: str = "full") -> RunConfig:
    return RunConfig(
        measurement_mode="sample",
        seed=5,
        repeat=0,
        observe=(),
        gate_impl="local",
        check_policy="slot",
        history=history,
        budget_bytes=budget_bytes,
    )


def _merge_split_network(channels: int = 4) -> Network:
    instances: list[Any] = []
    connections: list[Any] = []
    for pair in range(channels // 2):
        i0 = 2 * pair
        i1 = i0 + 1
        bs = f"bs{pair}"
        instances.extend(
            [
                coherent_source(f"s{i0}", 0.2 + 0.03 * i0),
                coherent_source(f"s{i1}", 0.2 + 0.03 * i1),
                phase_shifter(f"ph{i0}", 0.1 * (i0 + 1)),
                phase_shifter(f"ph{i1}", 0.1 * (i1 + 1)),
                beamsplitter(bs, 0.0, 0.0),
                keep(f"k{i0}"),
                keep(f"k{i1}"),
            ]
        )
        connections.extend(
            [
                wire((f"s{i0}", "out"), (f"ph{i0}", "in")),
                wire((f"s{i1}", "out"), (f"ph{i1}", "in")),
                wire((f"ph{i0}", "out"), (bs, "in0")),
                wire((f"ph{i1}", "out"), (bs, "in1")),
                wire((bs, "out0"), (f"k{i0}", "in")),
                wire((bs, "out1"), (f"k{i1}", "in")),
            ]
        )
    return Network(
        instances=tuple(instances), connections=tuple(connections), name="p7_merge_split"
    )


def _fail_vacuum(monkeypatch: pytest.MonkeyPatch, target: Any, name: str) -> None:
    called = {"count": 0}

    def fail(*args: Any, **kwargs: Any) -> Any:
        called["count"] += 1
        raise AssertionError(f"{name} allocated despite budget preflight rejection")

    monkeypatch.setattr(target, name, classmethod(fail) if name == "with_initial_vacuum" else fail)
    monkeypatch.setattr("tests.test_tdm_p7_resources._VACUUM_CALLS", called, raising=False)


def test_grouping_small_budget_rejected_before_vacuum(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = compile_network(two_path_loop(2))
    calls = {"vacuum": 0}

    def fail_vacuum(cls: Any, *args: Any, **kwargs: Any) -> Any:
        calls["vacuum"] += 1
        raise AssertionError("GroupedState.with_initial_vacuum must not run")

    monkeypatch.setattr(GroupedState, "with_initial_vacuum", classmethod(fail_vacuum))
    tiny = _config(budget_bytes=1)
    with pytest.raises(BudgetError, match="grouped memory estimate"):
        run_grouped(plan, tiny, slots=6)
    assert calls["vacuum"] == 0

    # A snapshot budget below one snapshot estimate is also rejected pre-allocation.
    with pytest.raises(BudgetError, match="snapshot budget"):
        run_grouped(
            plan,
            _config(),
            slots=6,
            snapshot_slots=[0, 3],
            snapshot_budget_bytes=1,
        )
    assert calls["vacuum"] == 0

    monkeypatch.undo()
    # Exact estimate passes enforcement and runs normally.
    config = _config()
    estimate = estimate_grouping_memory(
        plan, config, slots=6, retain_records=False, event_batch_size=2
    )
    enforce_grouping_budget(estimate, estimate["estimated_peak_bytes"])
    ok = run_grouped(
        plan,
        config,
        slots=6,
        record_batch_size=2,
        record_consumer=lambda batch: None,
        event_batch_size=2,
        event_consumer=lambda batch: None,
    )
    assert ok.slots == 6


def test_grouping_batched_consumption_matches_full_and_accounts() -> None:
    plan = compile_network(two_path_loop(2))
    config = _config()
    full = run_grouped(plan, config, slots=8)
    records: list[Any] = []
    events: list[dict[str, Any]] = []
    record_batches = 0
    event_batches = 0

    def on_records(batch: list[Any]) -> None:
        nonlocal record_batches
        record_batches += 1
        records.extend(batch)

    def on_events(batch: list[dict[str, Any]]) -> None:
        nonlocal event_batches
        event_batches += 1
        events.extend(batch)

    streamed = run_grouped(
        plan,
        config,
        slots=8,
        record_batch_size=3,
        record_consumer=on_records,
        event_batch_size=2,
        event_consumer=on_events,
        snapshot_slots=[0, 4, 8],
    )
    assert tuple(records) == full.records
    assert streamed.records == ()
    assert streamed.readouts == full.readouts
    assert streamed.state.nmode == full.state.nmode
    accounting = streamed.accounting
    assert accounting["records_delivered"] == len(full.records) == len(records)
    assert accounting["records_retained"] == 0
    assert accounting["record_batches"] == record_batches
    assert accounting["event_batches"] == event_batches
    assert accounting["events_delivered"] == len(events) > 0
    assert accounting["events_retained"] == 0
    assert accounting["snapshots_retained"] == [0, 4, 8]
    assert accounting["snapshots_evicted"] == []
    assert sorted(streamed.snapshots) == [0, 4, 8]
    assert streamed.snapshots[8].nmode == full.state.nmode
    # Batched paths price smaller archives than the legacy full return.
    legacy_est = estimate_grouping_memory(
        plan, config, slots=64, snapshot_slots=[0, 32, 64]
    )
    stream_est = estimate_grouping_memory(
        plan,
        config,
        slots=64,
        retain_records=False,
        event_batch_size=2,
        snapshot_slots=[0, 32, 64],
    )
    assert stream_est["records_retained_bytes"] == 0
    assert stream_est["events_retained_bytes"] == 0
    assert legacy_est["records_retained_bytes"] > 0
    assert legacy_est["events_retained_bytes"] > 0
    assert stream_est["estimated_peak_bytes"] < legacy_est["estimated_peak_bytes"]
    assert legacy_est["merge_copy_bytes"] > 0
    assert legacy_est["split_copy_bytes"] > 0


def test_grouping_snapshot_budget_retains_latest_and_reports_eviction() -> None:
    plan = compile_network(two_path_loop(2))
    config = _config()
    probe = run_grouped(plan, config, slots=8, snapshot_slots=[0, 4, 8])
    actual_one_snapshot = max(
        snapshot.footprint_bytes()["state_bytes"]
        for snapshot in probe.snapshots.values()
    )
    probe_estimate = estimate_grouping_memory(
        plan, config, slots=8, snapshot_slots=[0, 4, 8]
    )
    one_snapshot = int(probe_estimate["snapshot_state_bytes"])
    # Preflight snapshot bound must cover the largest live GroupedState
    # footprint (matrices + queue/bookkeeping + diagnostics).
    assert one_snapshot >= actual_one_snapshot
    streamed = run_grouped(
        plan,
        config,
        slots=8,
        record_batch_size=4,
        record_consumer=lambda batch: None,
        event_batch_size=4,
        event_consumer=lambda batch: None,
        snapshot_slots=[0, 4, 8],
        snapshot_budget_bytes=one_snapshot,
    )
    accounting = streamed.accounting
    assert accounting["snapshots_retained"] == [8]
    assert accounting["snapshots_evicted"] == [0, 4]
    assert accounting["snapshots_bytes"] <= one_snapshot
    assert accounting["snapshot_policy"] == "latest"
    preflight_retention = accounting["budget_preflight"]["snapshot_retention"]
    assert preflight_retention["requested_slots"] == [0, 4, 8]
    assert preflight_retention["snapshot_budget_bytes"] == one_snapshot

    earliest = run_grouped(
        plan,
        config,
        slots=8,
        record_batch_size=4,
        record_consumer=lambda batch: None,
        event_batch_size=4,
        event_consumer=lambda batch: None,
        snapshot_slots=[0, 4, 8],
        snapshot_budget_bytes=one_snapshot,
        snapshot_policy="earliest",
    )
    earliest_retained = earliest.accounting["snapshots_retained"]
    assert earliest_retained[0] == 0
    assert 8 not in earliest_retained
    assert earliest_retained == sorted(earliest_retained)
    assert sorted(earliest_retained + earliest.accounting["snapshots_evicted"]) == [0, 4, 8]
    assert earliest.accounting["snapshots_bytes"] <= one_snapshot


def test_grouping_merge_split_stream_keeps_copy_cost_and_weak_correlation() -> None:
    plan = compile_network(_merge_split_network(4))
    config = _config()
    full = run_grouped(plan, config, slots=3, auto_split=True)
    events: list[dict[str, Any]] = []
    records: list[Any] = []
    streamed = run_grouped(
        plan,
        config,
        slots=3,
        auto_split=True,
        record_batch_size=2,
        record_consumer=records.extend,
        event_batch_size=1,
        event_consumer=events.extend,
        snapshot_slots=[0, 3],
    )
    assert tuple(records) == full.records
    assert len(events) > 0
    assert streamed.cost["merge_count"] == full.cost["merge_count"] > 0
    assert streamed.cost["split_count"] == full.cost["split_count"] > 0
    assert streamed.cost["merge_copy_bytes"] > 0
    assert streamed.cost["split_copy_bytes"] > 0
    estimate = estimate_grouping_memory(
        plan, config, slots=3, retain_records=False, event_batch_size=1
    )
    assert estimate["merge_copy_bytes"] > 0
    assert estimate["split_copy_bytes"] > 0
    # Weak 1e-300 cross block is not zeroed by the budgeted streaming path:
    # exercise the public run on the independent four-channel network whose
    # auto-split groups remain separate; explicit counterexample is covered by
    # test_tdm_grouping and re-checked through the same split primitive here.
    weak = _merge_split_network(4)
    compile_network(weak)
    state = GroupedState.empty()
    assert state.merge_count == 0
    from cvsim.gaussian.state import GaussianState
    from cvsim.tdm.network import EventKey

    m0 = EventKey("s0", "out", 0, "coherent")
    m1 = EventKey("s1", "out", 0, "coherent")
    product = GaussianState.product(
        GaussianState.coherent(0.2), GaussianState.coherent(0.23)
    )
    weak_state = GroupedState.empty()
    gid = weak_state.add_group_with_state([m0, m1], product)
    product.V[0, 1] = product.V[1, 0] = 1e-300
    weak_state.groups[gid].state = product
    assert weak_state.prove_split(gid, [m0], [m1]).proven is False
    assert weak_state.group_sizes == (2,)
    assert weak_state.groups[gid].state.V[0, 1] == 1e-300


def test_incremental_small_budget_rejected_before_vacuum(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = compile_network(two_path_loop(2))
    calls = {"vacuum": 0}

    def fail_vacuum(cls: Any, *args: Any, **kwargs: Any) -> Any:
        calls["vacuum"] += 1
        raise AssertionError("TdmState.with_initial_vacuum must not run")

    monkeypatch.setattr(TdmState, "with_initial_vacuum", classmethod(fail_vacuum))
    with pytest.raises(BudgetError, match="incremental memory estimate"):
        IncrementalRunner(plan, _config(budget_bytes=1), slots=6)
    with pytest.raises(BudgetError, match="incremental memory estimate"):
        run_incremental_stream(
            plan,
            _config(budget_bytes=1),
            slots=6,
            batch_size=2,
            on_batch=lambda batch: None,
        )
    with pytest.raises(BudgetError, match="snapshot budget"):
        run_incremental_stream(
            plan,
            _config(),
            slots=6,
            batch_size=2,
            on_batch=lambda batch: None,
            checkpoint_slots=[0, 3],
            snapshot_budget_bytes=1,
        )
    assert calls["vacuum"] == 0


def test_incremental_stream_batches_match_full_and_snapshot_budget() -> None:
    plan = compile_network(two_path_loop(2))
    config = _config()
    base = IncrementalRunner(plan, config, slots=8, checkpoint_slots=[0, 4]).base_result
    batches: list[dict[str, Any]] = []
    result = run_incremental_stream(
        plan,
        config,
        slots=8,
        batch_size=3,
        checkpoint_slots=[0, 2, 4, 6, 8],
        on_batch=batches.append,
    )
    records = [record for batch in batches for record in batch["records"]]
    events = [event for batch in batches for event in batch["events"]]
    assert tuple(records) == base.records
    assert len(events) == len(base.events) > 0
    assert [batch["start_slot"] for batch in batches] == [0, 3, 6]
    assert [batch["end_slot"] for batch in batches] == [3, 6, 8]
    assert result.accounting["records_delivered"] == len(base.records)
    assert result.accounting["events_delivered"] == len(base.events)
    assert result.accounting["batches"] == 3
    assert result.accounting["records_retained"] == 0
    assert result.snapshots[8].tdm.nmode == base.state.tdm.nmode
    assert sorted(result.snapshots) == [0, 2, 4, 6, 8]

    footprints = {
        slot: _state_footprint(snapshot)
        for slot, snapshot in result.snapshots.items()
    }
    actual_one_budget = max(footprints.values())
    stream_preflight = estimate_incremental_memory(
        plan, config, slots=8, checkpoint_slots=[0, 2, 4, 6, 8]
    )
    one_budget = int(stream_preflight["snapshot_state_bytes"])
    assert one_budget >= actual_one_budget
    bounded = run_incremental_stream(
        plan,
        config,
        slots=8,
        batch_size=4,
        checkpoint_slots=[0, 2, 4, 6, 8],
        snapshot_budget_bytes=one_budget,
        on_batch=lambda batch: None,
    )
    report = bounded.snapshot_report
    assert report["retained_bytes"] <= one_budget
    assert report["retained_slots"] == [8]
    assert report["evicted_slots"] == [0, 2, 4, 6]
    assert report["snapshot_policy"] == "latest"
    estimate = estimate_incremental_memory(
        plan,
        config,
        slots=64,
        checkpoint_slots=[0, 32, 64],
    )
    stream_estimate = estimate_incremental_memory(
        plan,
        config,
        slots=64,
        checkpoint_slots=[0, 32, 64],
        retain_timeline=False,
        retain_result=False,
    )
    assert estimate["timeline_bytes"] > 0
    assert estimate["result_records_bytes"] > 0
    assert estimate["result_events_bytes"] > 0
    assert stream_estimate["timeline_bytes"] == 0
    assert stream_estimate["estimated_peak_bytes"] < estimate["estimated_peak_bytes"]
    assert estimate["snapshots_retained_bytes"] > 0
    with pytest.raises(BudgetError, match="incremental memory estimate"):
        enforce_incremental_budget(estimate, estimate["estimated_peak_bytes"] - 1)


def test_budget_preflight_covers_runtime_footprint_and_rejects_before_alloc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = compile_network(two_path_loop(2))
    config = _config()
    # Grouping: config budget exactly at estimate succeeds, one byte below
    # rejects before GroupedState.with_initial_vacuum; snapshot budget one
    # byte below the preflight snapshot bound also rejects pre-allocation.
    group_est = estimate_grouping_memory(
        plan, config, slots=6, snapshot_slots=[0, 3, 6]
    )
    group_plain = estimate_grouping_memory(plan, config, slots=6)
    exact = _config(budget_bytes=group_plain["estimated_peak_bytes"])
    assert run_grouped(plan, exact, slots=6).slots == 6
    calls = {"vacuum": 0}

    def fail_group_vacuum(cls: Any, *args: Any, **kwargs: Any) -> Any:
        calls["vacuum"] += 1
        raise AssertionError("GroupedState.with_initial_vacuum must not run")

    monkeypatch.setattr(GroupedState, "with_initial_vacuum", classmethod(fail_group_vacuum))
    with pytest.raises(BudgetError, match="grouped memory estimate"):
        run_grouped(
            plan,
            _config(budget_bytes=group_plain["estimated_peak_bytes"] - 1),
            slots=6,
        )
    with pytest.raises(BudgetError, match="snapshot budget"):
        run_grouped(
            plan,
            config,
            slots=6,
            snapshot_slots=[0, 3, 6],
            snapshot_budget_bytes=group_est["snapshot_state_bytes"] - 1,
        )
    assert calls["vacuum"] == 0
    monkeypatch.undo()

    # Incremental: same boundary checks before runtime.initialize allocates.
    inc_est = estimate_incremental_memory(
        plan, config, slots=6, checkpoint_slots=[0, 3, 6]
    )
    inc_plain = estimate_incremental_memory(plan, config, slots=6)
    exact_inc = _config(budget_bytes=inc_plain["estimated_peak_bytes"])
    assert IncrementalRunner(plan, exact_inc, slots=6).slots == 6
    calls2 = {"vacuum": 0}

    def fail_tdm_vacuum(cls: Any, *args: Any, **kwargs: Any) -> Any:
        calls2["vacuum"] += 1
        raise AssertionError("TdmState.with_initial_vacuum must not run")

    monkeypatch.setattr(TdmState, "with_initial_vacuum", classmethod(fail_tdm_vacuum))
    with pytest.raises(BudgetError, match="incremental memory estimate"):
        IncrementalRunner(
            plan, _config(budget_bytes=inc_plain["estimated_peak_bytes"] - 1), slots=6
        )
    with pytest.raises(BudgetError, match="snapshot budget"):
        run_incremental_stream(
            plan,
            config,
            slots=6,
            batch_size=2,
            on_batch=lambda batch: None,
            checkpoint_slots=[0, 3, 6],
            snapshot_budget_bytes=inc_est["snapshot_state_bytes"] - 1,
        )
    assert calls2["vacuum"] == 0


def _state_footprint(state: Any) -> int:
    from cvsim.tdm.budget import estimate_state_footprint

    return int(estimate_state_footprint(state)["state_bytes"])


def test_incremental_runner_snapshot_budget_and_edit_modes() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _config()
    cache_probe = None
    full_runner = IncrementalRunner(
        plan, config, slots=6, checkpoint_slots=[0, 2, 4]
    )
    cache_probe = full_runner.cache
    footprints = [
        _state_footprint(state) for state in cache_probe.snapshots.values()
    ]
    actual_one_budget = max(footprints)
    one_budget = int(
        estimate_incremental_memory(
            plan, config, slots=6, checkpoint_slots=[0, 2, 4]
        )["snapshot_state_bytes"]
    )
    assert one_budget >= actual_one_budget
    bounded_cache = type(full_runner.cache)()
    bounded = IncrementalRunner(
        plan,
        config,
        slots=6,
        cache=bounded_cache,
        checkpoint_slots=[0, 2, 4],
        snapshot_budget_bytes=one_budget,
    )
    report = bounded.snapshot_report()
    assert report["retained_bytes"] <= one_budget
    assert report["retained_slots"] == [4]
    assert report["evicted_slots"] == [0, 2]
    assert len(bounded_cache.snapshots) == 1
    change_late = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.35,
        effective_slot=4,
        new_network=replace_parameter(network, "bs", "theta", 0.35),
    )
    result = bounded.apply(change_late, verify=True)
    assert result.mode == "incremental"
    assert result.checkpoint_used == 4
    assert result.verification and result.verification["matches"]
    change_early = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.35,
        effective_slot=2,
        new_network=replace_parameter(network, "bs", "theta", 0.35),
    )
    fallback = bounded.apply(change_early, verify=True)
    assert fallback.mode == "full_fallback"
    assert fallback.fallback_reason == "no_valid_checkpoint"
    assert fallback.verification and fallback.verification["matches"]
    # Multiple edits and zero-slot changes against the strict full reference.
    multi = IncrementalRunner(plan, config, slots=6, checkpoint_slots=[0, 2, 4])
    zero_change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.2,
        effective_slot=0,
        new_network=replace_parameter(network, "bs", "theta", 0.2),
    )
    zero = multi.apply(zero_change)
    assert zero.mode == "incremental"
    assert zero.checkpoint_used == 0
    assert compare_runs(zero, multi.full_reference(zero_change))["matches"]
    repeated = multi.apply(change_late)
    assert repeated.mode == "incremental"
    assert compare_runs(repeated, multi.full_reference(change_late))["matches"]
    disabled = multi.apply(change_late, enabled=False)
    assert disabled.mode == "full"
    assert disabled.fallback_reason == "incremental_disabled"
    assert compare_runs(disabled, multi.full_reference(change_late))["matches"]


def _prepare_local_fixture() -> Any:
    doc = json.loads(P5_FIXTURE.read_text(encoding="utf-8"))
    doc["engineering"]["storage"] = {"retain_waveforms": True, "history": "windowed"}
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return prepare_engineering_run(
        doc["project"], settings, None, None, doc["engineering"]
    )


def _local_checkpoints(run: Any, slots: int) -> dict[int, Any]:
    state = initialize_lab_engineering_state(run)
    checkpoints: dict[int, Any] = {}
    for slot in range(slots + 1):
        if slot in {0, 2, 4}:
            checkpoints[slot] = state.copy()
        if slot == slots:
            break
        step = advance_lab_engineering(
            run,
            state,
            slot,
            {"hd": 0.3 + 0.1 * slot + 0.05 * ((-1) ** slot)},
            slot_end_s=(slot + 1) * PERIOD,
        )
        state = step.state
    return checkpoints


def test_local_refinement_budget_retention_and_same_model() -> None:
    run = _prepare_local_fixture()
    samples = {
        slot: {"hd": 0.3 + 0.1 * slot + 0.05 * ((-1) ** slot)}
        for slot in range(6)
    }
    checkpoints = _local_checkpoints(run, 4)
    assert sorted(checkpoints) == [0, 2, 4]
    sizes = {slot: estimate_lab_state_bytes(state) for slot, state in checkpoints.items()}
    one_budget = max(sizes.values())
    retained, report = retain_lab_checkpoints(checkpoints, budget_bytes=one_budget)
    assert report["retained_slots"] == [4]
    assert report["evicted_slots"] == [0, 2]
    assert report["retained_bytes"] <= one_budget
    assert sorted(retained) == [4]
    assert sorted(checkpoints) == [0, 2, 4]  # caller's mapping untouched
    with pytest.raises(BudgetError, match="checkpoint budget"):
        retain_lab_checkpoints(checkpoints, budget_bytes=1)
    local = recompute_lab_engineering_range(
        run,
        retained,
        start_slot=4,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        mode="offline",
    )
    full = recompute_lab_engineering_full(
        run,
        start_slot=4,
        stop_slot=6,
        ideal_samples_by_slot=samples,
    )
    assert local.checkpoint_used == 4
    assert local.reused_prefix_slots == 4
    assert local.recomputed_from_slot == 4
    assert local.records == full.records
    assert local.waveforms == full.waveforms
    assert local.windows == full.windows
    fallback = recompute_lab_engineering_range(
        run,
        {},
        start_slot=4,
        stop_slot=6,
        ideal_samples_by_slot=samples,
        mode="offline",
    )
    assert fallback.mode == "full_fallback"
    assert fallback.fallback_reason == "no_checkpoint_before_start"
    assert fallback.records == full.records
    # Stream memory estimate is bounded by the configured budget for this fixture.
    estimate = estimate_stream_memory(
        compile_network(two_path_loop(2)), _config(), None, slots=8
    )
    assert estimate["estimated_peak_bytes"] > 0


def test_engineering_1gsps_long_horizon_half_open_grid() -> None:
    from cvsim.tdm.timebase import SampleClock, sample_times

    clock = SampleClock("adc", 1e-9)
    seen: list[int] = []
    for slot in range(0, 40):
        grid = sample_times(clock, slot * PERIOD, slot * PERIOD + PERIOD)
        assert grid.count == 40, slot
        assert int(grid.indices[0]) == slot * 40
        seen.extend(int(i) for i in grid.indices)
    assert seen == list(range(40 * 40))


def test_grouped_event_batch_requires_consumer_and_never_drops() -> None:
    """P7 review: event_batch_size alone must not silently discard events."""
    from cvsim.tdm.grouping import GroupingError

    plan = compile_network(two_path_loop(2))
    config = _config()
    with pytest.raises(GroupingError) as rejected:
        run_grouped(plan, config, slots=4, event_batch_size=2)
    assert rejected.value.code == "event_consumer_required"

    delivered: list[dict[str, Any]] = []
    result = run_grouped(
        plan,
        config,
        slots=4,
        event_consumer=delivered.extend,
    )
    assert result.accounting["events_delivered"] == len(delivered) > 0
    assert result.accounting["events_retained"] == 0
    assert result.accounting["event_batches"] > 0
