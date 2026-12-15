"""T6: deterministic event RNG, four resume points and in-memory snapshots."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from tdm_helpers import (
    assert_slices_close,
    feedforward_measure_network,
    tdm_aligned,
    two_path_loop,
    wire,
)

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig, config_fingerprint
from cvsim.tdm.errors import (
    ConfigMismatchError,
    MissingReadoutError,
    StateError,
    UnavailableReadoutError,
)
from cvsim.tdm.measurement import (
    event_rng,
    event_seed,
    read_committed_readout,
)
from cvsim.tdm.network import (
    EventKey,
    Network,
    coherent_source,
    delay,
    homodyne,
    keep,
    vacuum_source,
)
from cvsim.tdm.runtime import (
    initialize,
    resume,
    snapshot,
    step_event,
    step_slot,
)

ATOL = 1e-12


def _completed(plan, state) -> bool:
    return (
        not state.slot_open
        and state.event_index == len(plan.events)
        and bool(plan.events)
    )


def _cursor(plan, state) -> int:
    return state.slot * len(plan.events) + state.event_index


def _advance_to(plan, state, target_slot: int):
    while not (_completed(plan, state) and state.slot >= target_slot):
        before = _cursor(plan, state)
        state = step_slot(plan, state).state
        assert _cursor(plan, state) >= before
    return state


def _freeze(state):
    return {
        "V": state.tdm.state.V.copy(),
        "rbar": state.tdm.state.rbar.copy(),
        "in_flight": tuple(state.tdm.in_flight),
        "mode_ids": tuple(state.tdm.mode_ids),
        "readouts": dict(state.readouts),
        "pending": tuple(state.pending_controls),
        "logs_len": len(state.logs),
        "cursor": (state.slot, state.event_index, state.slot_open),
        "consumed": frozenset(state.consumed),
        "active_peak": state.active_peak,
        "delay_available": dict(state.delay_available),
        "named_outputs": dict(state.named_outputs),
        "slices": {
            key: (
                tuple(value.modes),
                value.state.V.copy(),
                value.state.rbar.copy(),
                dict(value.readouts),
                tuple(value.in_flight),
                dict(value.outputs),
            )
            for key, value in state.slices.items()
        },
    }


def _assert_frozen(state, frozen) -> None:
    np.testing.assert_array_equal(state.tdm.state.V, frozen["V"])
    np.testing.assert_array_equal(state.tdm.state.rbar, frozen["rbar"])
    assert tuple(state.tdm.in_flight) == frozen["in_flight"]
    assert tuple(state.tdm.mode_ids) == frozen["mode_ids"]
    assert dict(state.readouts) == frozen["readouts"]
    assert tuple(state.pending_controls) == frozen["pending"]
    assert len(state.logs) == frozen["logs_len"]
    assert (state.slot, state.event_index, state.slot_open) == frozen["cursor"]
    assert frozenset(state.consumed) == frozen["consumed"]
    assert state.active_peak == frozen["active_peak"]
    assert dict(state.delay_available) == frozen["delay_available"]
    assert dict(state.named_outputs) == frozen["named_outputs"]
    assert set(state.slices) == set(frozen["slices"])
    for key, value in state.slices.items():
        modes, V, rbar, readouts, in_flight, outputs = frozen["slices"][key]
        assert tuple(value.modes) == modes
        np.testing.assert_array_equal(value.state.V, V)
        np.testing.assert_array_equal(value.state.rbar, rbar)
        assert dict(value.readouts) == readouts
        assert tuple(value.in_flight) == in_flight
        assert dict(value.outputs) == outputs


def _assert_same_horizon(plan, a, b) -> None:
    assert (a.slot, a.event_index, a.slot_open) == (b.slot, b.event_index, b.slot_open)
    assert set(a.slices) == set(b.slices)
    for key in a.slices:
        assert_slices_close(a.slices[key], b.slices[key])
    assert set(a.readouts) == set(b.readouts)
    for key, value in a.readouts.items():
        assert complex(value) == complex(b.readouts[key]) or abs(
            complex(value) - complex(b.readouts[key])
        ) <= ATOL
    assert a.logs == b.logs
    assert a.pending_controls == b.pending_controls
    assert tuple(a.tdm.mode_ids) == tuple(b.tdm.mode_ids)
    assert tuple(a.tdm.in_flight) == tuple(b.tdm.in_flight)
    ids_a, r_a, v_a = tdm_aligned(a.tdm)
    ids_b, r_b, v_b = tdm_aligned(b.tdm)
    assert ids_a == ids_b
    np.testing.assert_allclose(r_a, r_b, atol=ATOL, rtol=0)
    np.testing.assert_allclose(v_a, v_b, atol=ATOL, rtol=0)
    measure_keys = [log.key for log in a.logs if log.action == "measure"]
    assert len(measure_keys) == len(set(measure_keys))
    assert set(measure_keys) == set(a.readouts)
    assert plan.version == a.plan_version


def _check_snapshot_resume(plan, config, snap, target_slot: int = 3) -> None:
    reference = _advance_to(plan, initialize(plan, config), target_slot)
    frozen = _freeze(snap)

    branch_a = _advance_to(plan, resume(plan, snap), target_slot)
    branch_b = _advance_to(plan, resume(plan, snap), target_slot)
    _assert_same_horizon(plan, branch_a, reference)
    _assert_same_horizon(plan, branch_b, reference)
    _assert_frozen(snap, frozen)

    direct = resume(plan, snap)
    assert not np.shares_memory(direct.tdm.state.V, snap.tdm.state.V)
    assert not np.shares_memory(direct.tdm.state.rbar, snap.tdm.state.rbar)
    for key, value in snap.slices.items():
        if value.state.V.size:
            assert not np.shares_memory(
                direct.slices[key].state.V, value.state.V
            )


def _dual_delay_network() -> Network:
    return Network(
        instances=(
            coherent_source("sa", 0.3),
            delay("dly_a", 1),
            homodyne("hda", 0.0),
            coherent_source("sb", -0.2 + 0.1j),
            delay("dly_b", 1),
            homodyne("hdb", 0.2),
        ),
        connections=(
            wire(("sa", "out"), ("dly_a", "in")),
            wire(("dly_a", "out"), ("hda", "in")),
            wire(("sb", "out"), ("dly_b", "in")),
            wire(("dly_b", "out"), ("hdb", "in")),
        ),
    )


def _feedforward_observe_network() -> Network:
    base = feedforward_measure_network(
        visible_after=1,
        control_delay=1,
        initial_angle=0.0,
        initial_alpha=0.0,
    )
    return Network(
        instances=base.instances + (vacuum_source("z_src"), keep("zz")),
        connections=base.connections + (wire(("z_src", "out"), ("zz", "in")),),
    )


def _snapshot_after_event(plan, config, instance: str, slot: int = 0):
    state = initialize(plan, config)
    target_index = next(
        index for index, event in enumerate(plan.events) if event.instance == instance
    )
    while True:
        state = step_event(plan, state).state
        if state.slot == slot and state.event_index == target_index + 1:
            break
        if state.slot > slot or (
            state.slot == slot and state.event_index > target_index + 1
        ):
            raise AssertionError(f"missed target event {instance!r} in slot {slot}")
    assert state.slot == slot and state.event_index == target_index + 1
    return state


def test_four_snapshot_points_resume_independently() -> None:
    # 1. After a delay write, with another delay write still pending in-slot.
    delay_plan = compile_network(_dual_delay_network())
    delay_config = RunConfig(measurement_mode="mean")
    delay_snap = _snapshot_after_event(delay_plan, delay_config, "dly_a")
    assert delay_snap.slot_open is True
    assert delay_snap.event_index < len(delay_plan.events)
    _check_snapshot_resume(delay_plan, delay_config, delay_snap)

    # 2. Measurement committed, controller visibility only at the next slot.
    ff_plan = compile_network(_feedforward_observe_network())
    ff_config = RunConfig(measurement_mode="mean")
    measure_snap = _snapshot_after_event(ff_plan, ff_config, "hy")
    assert measure_snap.slot_open is True
    key0 = ff_plan.readout_key(0, "hy")
    assert key0 in measure_snap.readouts
    with pytest.raises(UnavailableReadoutError):
        read_committed_readout(
            key0, measure_snap.readouts, now_slot=0, visible_after=1
        )
    _check_snapshot_resume(ff_plan, ff_config, measure_snap)

    # 3. Control queued for slot 2 after slot 1, hence visible but not effective.
    control_state = _advance_to(ff_plan, initialize(ff_plan, ff_config), 1)
    assert any(
        entry.target_slot == 2 and entry.effective_slot == 2
        for entry in control_state.pending_controls
    )
    assert read_committed_readout(
        key0, control_state.readouts, now_slot=1, visible_after=1
    ) == pytest.approx(0.4, abs=ATOL)
    control_snap = snapshot(control_state)
    _check_snapshot_resume(ff_plan, ff_config, control_snap)

    # 4. A regular slot-end boundary.
    loop_plan = compile_network(two_path_loop(2, source_kind="vacuum"))
    loop_config = RunConfig(measurement_mode="mean")
    slot_snap = step_slot(loop_plan, initialize(loop_plan, loop_config)).state
    assert slot_snap.slot == 0 and _completed(loop_plan, slot_snap)
    _check_snapshot_resume(loop_plan, loop_config, slot_snap)


def test_event_seed_is_a_stable_digest_and_changes_with_seed_repeat_source_and_key() -> None:
    key = EventKey("hd", "out", 0, "homodyne")
    payload = [7, 2, "homodyne", "hd", "out", 0, "homodyne"]
    expected = int.from_bytes(
        hashlib.sha256(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        ).digest()[:16],
        "big",
    )
    assert event_seed(7, 2, "homodyne", key) == expected
    assert event_seed(7, 3, "homodyne", key) != expected
    assert event_seed(8, 2, "homodyne", key) != expected
    assert event_seed(7, 2, "heterodyne", key) != expected
    assert event_seed(7, 2, "homodyne", EventKey("hd", "out", 1, "homodyne")) != expected
    assert event_rng(7, 2, "homodyne", key).normal() != (
        event_rng(7, 3, "homodyne", key).normal()
    )
    assert event_rng(7, 2, "homodyne", key).normal() == (
        event_rng(7, 2, "homodyne", key).normal()
    )


def _sample_readouts(plan, config, slots=3):
    state = initialize(plan, config)
    for _ in range(slots):
        state = step_slot(plan, state).state
    return state.readouts


def test_unrelated_order_and_read_only_observation_do_not_change_sampling() -> None:
    base_loop = two_path_loop(1)
    base_plan = compile_network(base_loop)
    config = RunConfig(measurement_mode="sample", seed=7, repeat=2)
    base = _sample_readouts(base_plan, config)

    reversed_network = Network(
        instances=tuple(reversed(base_loop.instances)),
        connections=tuple(reversed(base_loop.connections)),
        name=base_loop.name,
    )
    reversed_plan = compile_network(reversed_network)
    assert reversed_plan.version == base_plan.version
    assert [(e.instance, e.kind, tuple(e.output_ports)) for e in reversed_plan.events] == [
        (e.instance, e.kind, tuple(e.output_ports)) for e in base_plan.events
    ]
    assert _sample_readouts(reversed_plan, config) == base

    observed = RunConfig(
        measurement_mode="sample", seed=7, repeat=2, observe=("pre_measure",)
    )
    assert _sample_readouts(base_plan, observed) == base

    extra_network = Network(
        instances=base_loop.instances + (vacuum_source("zz_src"), keep("zz_keep")),
        connections=base_loop.connections + (wire(("zz_src", "out"), ("zz_keep", "in")),),
    )
    extra_plan = compile_network(extra_network)
    extra = _sample_readouts(extra_plan, config)
    for slot in range(3):
        assert extra[base_plan.readout_key(slot, "hd")] == base[
            base_plan.readout_key(slot, "hd")
        ]
    assert extra_plan.version != base_plan.version

    changed = _sample_readouts(
        base_plan, RunConfig(measurement_mode="sample", seed=7, repeat=3)
    )
    assert changed != base


def test_sampling_reproduces_in_a_fresh_python_process() -> None:
    base_plan = compile_network(two_path_loop(1))
    config = RunConfig(measurement_mode="sample", seed=7, repeat=2)
    local = _sample_readouts(base_plan, config, slots=2)
    key = base_plan.readout_key(0, "hd")
    local_seed = event_seed(7, 2, "homodyne", key)

    code = """
import json
import math
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.measurement import event_seed
from cvsim.tdm.network import (
    Connection, Network, beamsplitter, coherent_source, delay, homodyne
)
from cvsim.tdm.runtime import initialize, step_slot

net = Network(
    instances=(
        coherent_source("src", 0.7),
        beamsplitter("bs", -math.pi / 4, 0.0),
        homodyne("hd", 0.0),
        delay("dly", 1),
    ),
    connections=(
        Connection(("src", "out"), ("bs", "in0")),
        Connection(("bs", "out0"), ("hd", "in")),
        Connection(("bs", "out1"), ("dly", "in")),
        Connection(("dly", "out"), ("bs", "in1")),
    ),
)
plan = compile_network(net)
cfg = RunConfig(measurement_mode="sample", seed=7, repeat=2)
state = initialize(plan, cfg)
for _ in range(2):
    state = step_slot(plan, state).state
readouts = [
    [k.instance, k.port, k.slot, k.op, v]
    for k, v in sorted(
        state.readouts.items(),
        key=lambda kv: (kv[0].instance, kv[0].port, kv[0].slot, kv[0].op),
    )
]
print(json.dumps({
    "seed": event_seed(7, 2, "homodyne", plan.readout_key(0, "hd")),
    "readouts": readouts,
}))
"""
    root = Path(__file__).resolve().parent.parent
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    remote = json.loads(completed.stdout)
    local_payload = [
        [k.instance, k.port, k.slot, k.op, v]
        for k, v in sorted(
            local.items(),
            key=lambda kv: (kv[0].instance, kv[0].port, kv[0].slot, kv[0].op),
        )
    ]
    assert remote["seed"] == local_seed
    assert remote["readouts"] == local_payload


def test_resume_rejects_wrong_plan_config_and_cursor() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    config = RunConfig(measurement_mode="replay", readouts={plan.readout_key(0, "hd"): 0.2})
    state = initialize(plan, config)
    assert resume(plan, state, config=config).slot == 0

    other_plan = compile_network(
        two_path_loop(1, theta=-math.pi / 3, source_kind="vacuum")
    )
    assert other_plan.version != plan.version
    with pytest.raises(ConfigMismatchError):
        resume(other_plan, state)
    with pytest.raises(ConfigMismatchError):
        resume(plan, state, config=RunConfig(measurement_mode="mean"))

    bad = snapshot(state)
    bad.event_index = -1
    with pytest.raises(StateError):
        resume(plan, bad)
    bad = snapshot(state)
    bad.event_index = len(plan.events) + 1
    with pytest.raises(StateError):
        resume(plan, bad)
    # Closed slot with a cursor stopped in the middle of the event list.
    bad = snapshot(state)
    bad.slot_open = False
    bad.event_index = 1
    with pytest.raises(StateError):
        resume(plan, bad)
    with pytest.raises(StateError):
        step_slot(plan, bad)
    bad = snapshot(state)
    bad.slot_open = True
    bad.event_index = len(plan.events)
    with pytest.raises(StateError):
        resume(plan, bad)


def test_missing_record_failure_leaves_state_unchanged_and_fresh_run_succeeds() -> None:
    plan = compile_network(two_path_loop(1, source_kind="vacuum"))
    key = plan.readout_key(0, "hd")
    config = RunConfig(measurement_mode="replay", readouts={})
    state = initialize(plan, config)
    frozen = _freeze(state)
    with pytest.raises(MissingReadoutError):
        step_slot(plan, state)
    _assert_frozen(state, frozen)
    assert state.logs == [] and state.readouts == {} and state.consumed == set()
    assert state.config_version == config_fingerprint(plan, config)

    # The failed configuration is an immutable snapshot, so the same state
    # cannot be repaired by mutating readouts in place.
    with pytest.raises(TypeError):
        config.readouts[key] = 0.3  # type: ignore[index]
    with pytest.raises(MissingReadoutError):
        step_slot(plan, state)
    _assert_frozen(state, frozen)

    # A fresh run with the record declared up front starts cleanly.
    fresh_config = RunConfig(measurement_mode="replay", readouts={key: 0.3})
    fresh = step_slot(plan, initialize(plan, fresh_config))
    assert fresh.state.readouts[key] == pytest.approx(0.3, abs=ATOL)
    assert [log.key for log in fresh.state.logs if log.action == "measure"] == [key]
    assert len(fresh.records) == 1
    _assert_frozen(state, frozen)
