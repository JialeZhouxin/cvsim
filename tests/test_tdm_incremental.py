"""P6-1 incremental recompute (V11a) tests.

Covers cache keys, layout-only reuse, fixed-record window re-extraction,
parameter/measurement/future-gain invalidation with prefix reuse, delay and
shared-noise full fallbacks, missing checkpoints and the disabled switch.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace as dataclass_replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import (
    advance_lab_engineering,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    reextract_window_rows,
)
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.incremental import (
    Change,
    IncrementalCache,
    IncrementalError,
    IncrementalRunner,
    compare_runs,
    compute_invalidation,
    dependency_key,
    replace_parameter,
)
from cvsim.tdm.moments import MomentResult
from cvsim.tdm.network import (
    InputState,
    Network,
    coherent_source,
    homodyne,
    phase_shifter,
)
from tests.tdm_helpers import (
    feedforward_measure_network,
    two_path_loop,
    wire,
)

P5 = Path(__file__).resolve().parent / "fixtures" / "p5"
PERIOD = 40e-9


def _doc() -> dict[str, Any]:
    return json.loads((P5 / "receiver.json").read_text(encoding="utf-8"))


def _sample_config(plan, *, seed: int = 5, processes: dict | None = None) -> RunConfig:
    return RunConfig(
        measurement_mode="sample",
        seed=seed,
        repeat=0,
        observe=("slot_end",),
        gate_impl="local",
        check_policy="slot",
        history="full",
        processes=processes,
    )


def _replay_config(plan, slots: int, *, processes: dict | None = None) -> RunConfig:
    values: dict[Any, float] = {}
    for slot in range(slots):
        for event in plan.events:
            if event.kind == "homodyne":
                values[plan.readout_key(slot, event.instance)] = 0.35 + 0.1 * slot
            elif event.kind == "heterodyne":
                values[plan.readout_key(slot, event.instance)] = complex(
                    0.2 + 0.05 * slot, -0.1
                )
    return RunConfig(
        measurement_mode="replay",
        readouts=values,
        observe=("slot_end",),
        gate_impl="local",
        check_policy="slot",
        history="full",
        seed=0,
        repeat=0,
        processes=processes,
    )


def _assert_runs_match(a, b, *, atol: float = 1e-11) -> None:
    diff = compare_runs(a, b, atol=atol)
    assert diff["matches"], diff
    assert diff["max_abs_V"] <= atol
    assert diff["max_abs_rbar"] <= atol
    assert diff["readout_max_diff"] <= atol


def test_dependency_key_layers_and_plan_cache_hit() -> None:
    network = two_path_loop(2)
    plan_a = compile_network(network)
    plan_b = compile_network(two_path_loop(2))
    config = _sample_config(plan_a)
    key = dependency_key(plan_a, config, slots=6)
    assert dependency_key(plan_b, config, slots=6) == key
    # Layout-only change is represented outside the Network (project layout),
    # so the physics key is identical.
    assert dependency_key(compile_network(two_path_loop(2)), config, slots=6) == key
    # Time range, observation, precision, random seed and process layers differ.
    assert dependency_key(plan_a, config, slots=5)["time_range"] != key["time_range"]
    obs_cfg = RunConfig(**{**config.__dict__, "observe": ("pre_measure",)})
    assert dependency_key(plan_a, obs_cfg, slots=6)["observation"] != key["observation"]
    strict_cfg = RunConfig(**{**config.__dict__, "gate_impl": "dense", "check_policy": "strict"})
    assert dependency_key(plan_a, strict_cfg, slots=6)["precision"] != key["precision"]
    seed_cfg = RunConfig(**{**config.__dict__, "seed": 9})
    assert dependency_key(plan_a, seed_cfg, slots=6)["random"] != key["random"]
    clock_network = Network(
        instances=two_path_loop(2).instances,
        connections=two_path_loop(2).connections,
        clock_period_s=50e-9,
    )
    clock_plan = compile_network(clock_network)
    assert dependency_key(clock_plan, config, slots=6)["clock"] != key["clock"]
    assert key["model"] and key["design"]
    # Visibility-affecting config layers are part of the key.
    bounded_cfg = RunConfig(
        **{**config.__dict__, "history": "bounded", "observe": ()}
    )
    assert dependency_key(plan_a, bounded_cfg, slots=6)["history"] != key["history"]
    budget_cfg = RunConfig(**{**config.__dict__, "budget_bytes": 1024})
    assert (
        dependency_key(plan_a, budget_cfg, slots=6)["budget_bytes"]
        != key["budget_bytes"]
    )
    input_cfg = RunConfig(
        **{
            **config.__dict__,
            "inputs": {"src": {0: InputState.coherent(0.25)}},
        }
    )
    assert dependency_key(plan_a, input_cfg, slots=6)["inputs"] != key["inputs"]
    proc_spec = {
        "processes": [
            {"id": "LO", "kind": "independent", "sigma": 0.2, "domain": "environment"}
        ],
        "bindings": [
            {
                "instance": "hd",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "LO", "weight": 1.0}],
            }
        ],
    }
    proc_cfg = RunConfig(**{**config.__dict__, "processes": proc_spec})
    assert dependency_key(plan_a, proc_cfg, slots=6)["random"] != key["random"]
    # Compiled-plan cache reports miss first, then hit for the same network.
    cache = IncrementalCache()
    first, hit1 = cache.compile(network)
    second, hit2 = cache.compile(two_path_loop(2))
    assert hit1 is False and hit2 is True
    assert first.version == second.version
    assert cache.stats()["plan_hits"] == 1
    assert cache.stats()["plan_misses"] == 1


def test_layout_change_reuses_all_physics() -> None:
    plan = compile_network(two_path_loop(2))
    config = _replay_config(plan, 6)
    runner = IncrementalRunner(plan, config, slots=6)
    change = Change(category="layout", meta={"color": "red", "node_x": 120})
    result = runner.apply(change)
    assert result.mode == "cached"
    assert result.fallback_reason is None
    assert result.recomputed_from_slot is None
    assert result.reused_slots == 6
    assert result.cache_hits == (
        "design_physics",
        "compiled_plan",
        "checkpoints",
        "observables",
    )
    _assert_runs_match(result, runner.base_result)
    # Disabled switch forces strict full semantics even for layout changes.
    disabled = runner.apply(change, enabled=False, verify=True)
    assert disabled.mode == "full"
    assert disabled.fallback_reason == "incremental_disabled"
    assert disabled.checkpoint_used is None
    assert disabled.recomputed_from_slot == 0
    assert disabled.reused_slots == 0
    assert disabled.replayed_slots == 0
    assert disabled.recomputed_slots == 6
    assert disabled.verification and disabled.verification["matches"]
    _assert_runs_match(disabled, runner.base_result)
    disabled_runner = IncrementalRunner(plan, config, slots=6, enabled=False)
    disabled_default = disabled_runner.apply(change)
    assert disabled_default.mode == "full"
    assert disabled_default.fallback_reason == "incremental_disabled"


def test_window_change_rejected_and_disabled_fallback() -> None:
    plan = compile_network(two_path_loop(2))
    config = _replay_config(plan, 6)
    runner = IncrementalRunner(plan, config, slots=6)
    change = Change(
        category="window",
        meta={"windows": [{"name": "first_half", "start_s": 0.0, "stop_s": 20e-9}]},
    )
    invalidation = compute_invalidation(plan, change, slots=6)
    assert invalidation.requires_reextraction is True
    with pytest.raises(IncrementalError) as exc_info:
        runner.apply(change)
    assert exc_info.value.code == "window_change_unsupported"
    with pytest.raises(IncrementalError) as full_exc:
        runner.full_reference(change)
    assert full_exc.value.code == "window_change_unsupported"
    # Disabled switch still takes the strict full/disabled fallback path rather
    # than returning a cached result that pretends re-extraction happened.
    disabled = runner.apply(change, enabled=False, verify=True)
    assert disabled.mode == "full"
    assert disabled.fallback_reason == "incremental_disabled"
    assert disabled.checkpoint_used is None
    assert disabled.recomputed_from_slot == 0
    assert disabled.reused_slots == 0
    assert disabled.replayed_slots == 0
    assert disabled.recomputed_slots == 6
    assert disabled.verification and disabled.verification["matches"]
    _assert_runs_match(disabled, runner.base_result)


def test_window_reextract_from_fixed_stored_record() -> None:
    doc = _doc()
    doc["engineering"]["delivery"]["latency_s"] = 0.0
    doc["engineering"]["storage"] = {"retain_waveforms": True, "history": "windowed"}
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 3,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    run = prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])
    state = initialize_lab_engineering_state(run)
    step = advance_lab_engineering(
        run, state, 0, {"hd": 0.6}, slot_end_s=PERIOD
    )
    assert len(step.waveforms) == 1
    block = copy.deepcopy(step.waveforms[0])
    before = copy.deepcopy(block)
    new_windows = [
        {"name": "first_half", "start_s": 0.0, "stop_s": 20e-9, "integration": "rectangular"},
        {"name": "second_half", "start_s": 20e-9, "stop_s": 40e-9, "integration": "rectangular"},
    ]
    rows_a = reextract_window_rows(run, block, windows=new_windows)
    rows_b = reextract_window_rows(run, block, windows=new_windows)
    assert block == before  # original stored record untouched
    assert len(rows_a) == 2
    for row in rows_a:
        assert row["valid"] is True
        assert row["detector"] == "hd"
        assert row["weights"] and abs(sum(row["weights"]) - 1.0) < 1e-12
    assert rows_a == rows_b  # deterministic, no random draws
    # The full-slot window is reproduced from the same fixed record.
    again = reextract_window_rows(
        run,
        block,
        windows=[{"name": "w0", "start_s": 0.0, "stop_s": 40e-9}],
    )
    original = [w for w in step.windows if w["detector"] == "hd"]
    assert again[0]["value"] == pytest.approx(original[0]["value"], abs=1e-12)
    # Changing windows never alters the record or recomputes optics: the two
    # non-overlapping halves average back to the full-slot integral.
    assert 0.5 * (rows_a[0]["value"] + rows_a[1]["value"]) == pytest.approx(
        original[0]["value"], abs=1e-6
    )
    # Invalid/missing windows still reject without RNG: window past record end.
    empty = reextract_window_rows(
        run, block, windows=[{"name": "late", "start_s": 50e-9, "stop_s": 60e-9}]
    )
    assert empty[0]["valid"] is False
    assert empty[0]["reason"] == "insufficient_samples"


def test_parameter_change_reuses_prefix_and_matches_full() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _sample_config(plan)
    runner = IncrementalRunner(plan, config, slots=6, checkpoint_slots=[0, 2])
    new_network = replace_parameter(network, "bs", "theta", 0.35)
    change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.35,
        effective_slot=2,
        new_network=new_network,
    )
    result = runner.apply(change, verify=True)
    assert result.mode == "incremental"
    assert result.fallback_reason is None
    assert result.checkpoint_used == 2
    assert result.recomputed_from_slot == 2
    assert result.reused_slots == 2
    assert result.replayed_slots == 0
    assert result.recomputed_slots == 4
    assert result.verification is not None and result.verification["matches"], result.verification
    assert result.verification["events_equal"] is True
    assert result.verification["moment_results_equal"] is True
    full = runner.full_reference(change)
    _assert_runs_match(result, full)
    # Suffix really differs from the base run (otherwise the test is vacuous).
    base = runner.base_result
    assert not compare_runs(result, base)["matches"]
    # Re-running with a pre-populated cache hits the compiled-plan cache.
    runner.apply(change)  # populates cache
    again = runner.apply(change)
    assert again.mode == "incremental"
    assert "plan_cache" in again.cache_hits
    assert again.checkpoint_used == 2
    assert again.replayed_slots == 0


def test_default_checkpoint_policy_and_replay_statistics() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _sample_config(plan)
    cache = IncrementalCache()
    runner = IncrementalRunner(plan, config, slots=6, cache=cache)
    # Default policy keeps only slot 0 instead of copying every slot state.
    assert runner.checkpoints == (0,)
    assert len(cache.snapshots) == 1
    change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.35,
        effective_slot=3,
        new_network=replace_parameter(network, "bs", "theta", 0.35),
    )
    result = runner.apply(change, verify=True)
    assert result.mode == "incremental"
    assert result.checkpoint_used == 0
    # Actual execution resumed at slot 0 and replayed slots 0..2 before the
    # changed suffix; the old code reported recomputed_from_slot=3.
    assert result.recomputed_from_slot == 0
    assert result.reused_slots == 0
    assert result.replayed_slots == 3
    assert result.recomputed_slots == 3
    assert result.verification and result.verification["matches"]
    assert result.verification["events_equal"] is True
    assert result.verification["moment_results_equal"] is True
    # Explicit denser checkpoints still work and are stored once each.
    explicit_cache = IncrementalCache()
    explicit = IncrementalRunner(
        plan,
        config,
        slots=6,
        cache=explicit_cache,
        checkpoint_slots=[0, 3],
    )
    assert explicit.checkpoints == (0, 3)
    assert len(explicit_cache.snapshots) == 2
    explicit_result = explicit.apply(change, verify=True)
    assert explicit_result.checkpoint_used == 3
    assert explicit_result.recomputed_from_slot == 3
    assert explicit_result.reused_slots == 3
    assert explicit_result.replayed_slots == 0
    assert explicit_result.recomputed_slots == 3
    assert explicit_result.verification and explicit_result.verification["matches"]


def test_snapshot_cache_namespaced_by_full_dependencies() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config_a = _sample_config(plan, seed=5)
    config_b = _sample_config(plan, seed=9)
    cache = IncrementalCache()
    IncrementalRunner(
        plan, config_a, slots=4, cache=cache, checkpoint_slots=[0, 2]
    )
    runner_b = IncrementalRunner(
        plan, config_b, slots=4, cache=cache, checkpoint_slots=[0, 2]
    )
    # Four snapshots under two distinct full-dependency namespaces.
    assert len(cache.snapshots) == 4
    assert len({key[0] for key in cache.snapshots}) == 2
    change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.35,
        effective_slot=2,
        new_network=replace_parameter(network, "bs", "theta", 0.35),
    )
    result_b = runner_b.apply(change, verify=True)
    assert result_b.mode == "incremental"
    assert result_b.checkpoint_used == 2
    assert result_b.recomputed_from_slot == 2
    assert result_b.reused_slots == 2
    assert result_b.replayed_slots == 0
    assert result_b.recomputed_slots == 2
    assert result_b.verification and result_b.verification["matches"]
    _assert_runs_match(result_b, runner_b.full_reference(change))


def test_parameter_change_effective_at_zero_is_full_but_matches_reference() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _sample_config(plan)
    runner = IncrementalRunner(plan, config, slots=5, checkpoint_slots=[0, 2])
    change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.35,
        effective_slot=0,
        new_network=replace_parameter(network, "bs", "theta", 0.35),
    )
    result = runner.apply(change, verify=True)
    assert result.recomputed_from_slot == 0
    assert result.reused_slots == 0
    assert result.checkpoint_used == 0
    assert result.replayed_slots == 0
    assert result.recomputed_slots == 5
    assert result.verification and result.verification["matches"]
    full = runner.full_reference(change)
    _assert_runs_match(result, full)


def test_measurement_angle_change_and_future_gain_policy() -> None:
    # Measurement angle change from slot 2: prefix state/readouts reused.
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _sample_config(plan)
    runner = IncrementalRunner(plan, config, slots=6, checkpoint_slots=[0, 2])
    change = Change(
        category="parameter",
        instance="hd",
        param="phi",
        value=0.6,
        effective_slot=2,
        new_network=replace_parameter(network, "hd", "phi", 0.6),
    )
    result = runner.apply(change, verify=True)
    assert result.mode == "incremental"
    assert result.checkpoint_used == 2
    assert result.recomputed_from_slot == 2
    assert result.reused_slots == 2
    assert result.replayed_slots == 0
    assert result.recomputed_slots == 4
    assert result.verification and result.verification["matches"]
    # Readouts in slots 0,1 equal base; slots >=2 differ due to changed quadrature.
    for slot in range(6):
        key = plan.readout_key(slot, "hd")
        if slot < 2:
            assert result.readouts[key] == pytest.approx(
                runner.base_result.readouts[key], abs=0.0
            )
        else:
            assert result.readouts[key] != pytest.approx(
                runner.base_result.readouts[key], abs=1e-12
            )

    # Future gain policy: queued controls before the fork keep the old gain.
    ff_plan = compile_network(feedforward_measure_network(visible_after=1, control_delay=1))
    ff_config = _sample_config(ff_plan, seed=11)
    ff_runner = IncrementalRunner(
        ff_plan, ff_config, slots=6, checkpoint_slots=[0, 2]
    )
    gain_change = Change(
        category="gain",
        effective_slot=2,
        policy_patch={"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        meta={"target": "disp.alpha"},
    )
    gain_result = ff_runner.apply(gain_change, verify=True)
    assert gain_result.mode == "incremental"
    assert gain_result.recomputed_from_slot == 2
    assert gain_result.reused_slots == 2
    assert gain_result.replayed_slots == 0
    assert gain_result.recomputed_slots == 4
    assert gain_result.checkpoint_used == 2
    assert gain_result.verification and gain_result.verification["matches"]
    _assert_runs_match(gain_result, ff_runner.full_reference(gain_change))
    # Queued control from slot 0 for target slot 2 was scheduled before the
    # fork and keeps the parent gain (0.5); controls scheduled after slot 2 use 1.0.
    assert not compare_runs(gain_result, ff_runner.base_result)["matches"]


def test_delay_and_shared_noise_changes_fall_back_to_full() -> None:
    network = two_path_loop(3)
    plan = compile_network(network)
    config = _sample_config(plan)
    runner = IncrementalRunner(plan, config, slots=5)
    delay_change = Change(category="delay", instance="dly", value=2)
    delay_result = runner.apply(delay_change)
    assert delay_result.mode == "full_fallback"
    assert delay_result.fallback_reason == "delay_routing_changed"
    assert delay_result.invalidation.full_recompute is True
    assert delay_result.checkpoint_used is None
    new_plan = compile_network(replace_parameter(network, "dly", "d", 2))
    ref = IncrementalRunner(new_plan, config, slots=5).base_result
    _assert_runs_match(delay_result, ref)

    # Shared noise process change invalidates serial history from slot 0.
    noise_network = Network(
        instances=(
            coherent_source("s", 0.7),
            phase_shifter("ph", 0.2),
            homodyne("hd", 0.0),
        ),
        connections=(
            wire(("s", "out"), ("ph", "in")),
            wire(("ph", "out"), ("hd", "in")),
        ),
        name="noise-change",
    )
    noise_plan = compile_network(noise_network)
    spec_a = {
        "processes": [{"id": "LO", "kind": "independent", "sigma": 0.2, "domain": "environment"}],
        "bindings": [
            {
                "instance": "hd",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "LO", "weight": 1.0}],
            }
        ],
    }
    spec_b = {
        "processes": [{"id": "LO", "kind": "independent", "sigma": 0.5, "domain": "environment"}],
        "bindings": spec_a["bindings"],
    }
    cfg_a = _sample_config(noise_plan, processes=spec_a)
    noise_runner = IncrementalRunner(noise_plan, cfg_a, slots=4)
    cfg_b = _sample_config(noise_plan, processes=spec_b)
    noise_change = Change(category="process", value=cfg_b)
    noise_result = noise_runner.apply(noise_change)
    assert noise_result.mode == "full_fallback"
    assert noise_result.fallback_reason == "shared_noise_serial_dependency"
    assert noise_result.invalidation.full_recompute is True
    noise_ref = IncrementalRunner(noise_plan, cfg_b, slots=4).base_result
    _assert_runs_match(noise_result, noise_ref)
    assert not compare_runs(noise_result, noise_runner.base_result)["matches"]


def test_missing_checkpoint_and_disabled_switch_fall_back() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _replay_config(plan, 6)
    # Only a checkpoint after the invalidation point exists -> cannot reuse it.
    runner = IncrementalRunner(plan, config, slots=6, checkpoint_slots=[5])
    change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.3,
        effective_slot=2,
        new_network=replace_parameter(network, "bs", "theta", 0.3),
    )
    result = runner.apply(change)
    assert result.mode == "full_fallback"
    assert result.fallback_reason == "no_valid_checkpoint"
    assert result.checkpoint_used is None
    _assert_runs_match(result, runner.full_reference(change))

    # Disable switch: always strict full recompute with explicit reason.
    runner_full = IncrementalRunner(plan, config, slots=6)
    disabled = runner_full.apply(change, enabled=False)
    assert disabled.mode == "full"
    assert disabled.fallback_reason == "incremental_disabled"
    assert disabled.checkpoint_used is None
    assert disabled.recomputed_from_slot == 0
    assert disabled.reused_slots == 0
    assert disabled.replayed_slots == 0
    assert disabled.recomputed_slots == 6
    _assert_runs_match(disabled, runner_full.full_reference(change))
    assert not compare_runs(disabled, runner_full.base_result)["matches"]


def test_topology_change_falls_back_to_full() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _replay_config(plan, 4)
    runner = IncrementalRunner(plan, config, slots=4, checkpoint_slots=[0, 2])
    # Same topology (only a parameter value changed) stays incremental.
    new_network = two_path_loop(2, theta=0.2)
    change = Change(
        category="parameter",
        instance="bs",
        param="theta",
        value=0.2,
        effective_slot=2,
        new_network=new_network,
    )
    result = runner.apply(change, verify=True)
    assert result.mode == "incremental"
    assert result.fallback_reason is None
    assert result.invalidation is not None
    assert result.invalidation.reason == "parameter_changed"
    assert result.invalidation.topology_changed is False
    assert result.checkpoint_used == 2
    assert result.recomputed_from_slot == 2
    assert result.reused_slots == 2
    assert result.replayed_slots == 0
    assert result.recomputed_slots == 2
    assert result.verification and result.verification["matches"]
    _assert_runs_match(result, runner.full_reference(change))

    # A delay parameter edit under the parameter category takes the explicit
    # delay-routing full fallback.
    delay_net = replace_parameter(network, "dly", "d", 1)
    delay_change = Change(
        category="parameter",
        instance="dly",
        param="d",
        value=1,
        effective_slot=2,
        new_network=delay_net,
    )
    full = runner.apply(delay_change, verify=True)
    assert full.mode == "full_fallback"
    assert full.fallback_reason == "delay_routing_changed"
    assert full.invalidation is not None
    assert full.invalidation.full_recompute is True
    assert full.checkpoint_used is None
    assert full.verification and full.verification["matches"]
    _assert_runs_match(full, runner.full_reference(delay_change))

    # A real topology change (feed-forward binding removed) triggers the
    # dedicated topology_changed branch.
    ff_network = feedforward_measure_network(visible_after=1, control_delay=1)
    ff_plan = compile_network(ff_network)
    ff_config = _sample_config(ff_plan, seed=11)
    ff_runner = IncrementalRunner(ff_plan, ff_config, slots=5, checkpoint_slots=[0, 2])
    topo_network = replace_parameter(ff_network, "disp", "alpha", 0.25)
    topo_change = Change(
        category="parameter",
        instance="disp",
        param="alpha",
        value=0.25,
        effective_slot=2,
        new_network=topo_network,
    )
    topo_result = ff_runner.apply(topo_change, verify=True)
    assert topo_result.mode == "full_fallback"
    assert topo_result.fallback_reason == "topology_changed"
    assert topo_result.invalidation is not None
    assert topo_result.invalidation.reason == "topology_changed"
    assert topo_result.invalidation.topology_changed is True
    assert topo_result.invalidation.full_recompute is True
    assert topo_result.checkpoint_used is None
    assert topo_result.recomputed_from_slot == 0
    assert topo_result.reused_slots == 0
    assert topo_result.replayed_slots == 0
    assert topo_result.recomputed_slots == 5
    assert topo_result.verification and topo_result.verification["matches"]
    _assert_runs_match(topo_result, ff_runner.full_reference(topo_change))
    assert not compare_runs(topo_result, ff_runner.base_result)["matches"]


def test_compare_runs_checks_events_and_moment_windows() -> None:
    plan = compile_network(two_path_loop(2))
    config = _replay_config(plan, 4)
    runner = IncrementalRunner(plan, config, slots=4)
    base = runner.base_result
    assert base.events

    # Event list changes are detected even when final state matches.
    changed_event = dataclass_replace(base.events[0], detail="mutated")
    same_count = dataclass_replace(
        base, events=(changed_event,) + base.events[1:]
    )
    diff = compare_runs(base, same_count)
    assert diff["matches"] is False
    assert diff["event_count_equal"] is True
    assert diff["events_equal"] is False
    assert diff["events_max_diff"] == float("inf")
    missing_event = dataclass_replace(base, events=base.events[:-1])
    diff = compare_runs(base, missing_event)
    assert diff["matches"] is False
    assert diff["event_count_equal"] is False
    assert diff["events_equal"] is False

    moment = MomentResult(
        query="q",
        start_slot=0,
        end_slot=2,
        valid=True,
        reason=None,
        target_names=("x",),
        mean=np.array([0.25]),
        covariance=np.array([[0.5]]),
    )
    with_moment = dataclass_replace(base, moment_results=(moment,))
    # Empty vs non-empty moment results differ.
    assert compare_runs(base, with_moment)["matches"] is False
    # Identical moment results compare equal.
    with_moment_copy = dataclass_replace(
        base, moment_results=(moment.copy(),)
    )
    same = compare_runs(with_moment, with_moment_copy)
    assert same["matches"] is True, same
    assert same["moment_keys_equal"] is True
    assert same["moment_windows_equal"] is True
    assert same["moment_results_equal"] is True
    assert same["moment_max_diff"] == 0.0
    # Numerical mean differences are detected.
    shifted = dataclass_replace(moment, mean=moment.mean + 1e-3)
    shifted_result = dataclass_replace(base, moment_results=(shifted,))
    diff = compare_runs(with_moment, shifted_result)
    assert diff["matches"] is False
    assert diff["moment_keys_equal"] is True
    assert diff["moment_windows_equal"] is True
    assert diff["moment_results_equal"] is False
    assert diff["moment_max_diff"] > 1e-10
    # Window range changes are detected.
    shifted_window = dataclass_replace(moment, start_slot=1, end_slot=3)
    window_result = dataclass_replace(base, moment_results=(shifted_window,))
    diff = compare_runs(with_moment, window_result)
    assert diff["matches"] is False
    assert diff["moment_keys_equal"] is False
    assert diff["moment_windows_equal"] is False
    # Matching invalid (NaN) moment windows are treated as equal.
    invalid = MomentResult(
        query="q",
        start_slot=0,
        end_slot=2,
        valid=False,
        reason="incomplete",
        target_names=("x",),
        mean=np.full(1, np.nan),
        covariance=np.full((1, 1), np.nan),
    )
    invalid_a = dataclass_replace(base, moment_results=(invalid,))
    invalid_b = dataclass_replace(base, moment_results=(invalid.copy(),))
    diff = compare_runs(invalid_a, invalid_b)
    assert diff["matches"] is True, diff


def test_input_validation_errors_are_structured() -> None:
    network = two_path_loop(2)
    plan = compile_network(network)
    config = _sample_config(plan)
    runner = IncrementalRunner(plan, config, slots=4)
    with pytest.raises(IncrementalError) as exc_info:
        runner.apply(Change(category="delay", instance="dly", value=1.9))
    assert exc_info.value.code == "invalid_delay_value"
    with pytest.raises(IncrementalError) as exc_info:
        runner.apply(Change(category="delay", instance="dly", value=True))
    assert exc_info.value.code == "invalid_delay_value"
    with pytest.raises(IncrementalError) as exc_info:
        runner.apply(
            Change(
                category="parameter",
                instance="dly",
                param="d",
                value=1.9,
                new_network=None,
            )
        )
    assert exc_info.value.code == "invalid_delay_value"
    with pytest.raises(IncrementalError) as exc_info:
        replace_parameter(network, "dly", "d", 1.9)
    assert exc_info.value.code == "invalid_delay_value"
    with pytest.raises(IncrementalError) as exc_info:
        replace_parameter(network, "bs", "theta", "not-a-number")
    assert exc_info.value.code == "invalid_change"
    with pytest.raises(IncrementalError) as exc_info:
        replace_parameter(network, "missing", "theta", 0.1)
    assert exc_info.value.code == "unknown_instance"
    with pytest.raises(IncrementalError) as exc_info:
        replace_parameter(network, "bs", "missing", 0.1)
    assert exc_info.value.code == "unknown_parameter"
    with pytest.raises(IncrementalError) as exc_info:
        compute_invalidation(
            plan,
            Change(
                category="parameter",
                instance="missing",
                param="theta",
                value=0.1,
            ),
            slots=4,
        )
    assert exc_info.value.code == "unknown_instance"
    with pytest.raises(IncrementalError) as exc_info:
        compute_invalidation(
            plan,
            Change(category="delay", instance="missing", value=2),
            slots=4,
        )
    assert exc_info.value.code == "unknown_instance"
