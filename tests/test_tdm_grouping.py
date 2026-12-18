"""P6-2 strict grouping (V07c) tests.

Verifies independent groups, cross-group merge, conditioned/long-delay
alignment with the dense reference, exact-zero split proofs, weak-correlation
counterexamples and scan/copy cost reporting.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from typing import Any

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm import runtime
from cvsim.tdm.config import RunConfig
from cvsim.tdm.grouping import (
    MAX_MERGE_EVENTS,
    MAX_SPLIT_ATTEMPTS,
    GroupedState,
    GroupingError,
    run_grouped,
)
from cvsim.tdm.network import (
    Connection,
    EventKey,
    Network,
    beamsplitter,
    coherent_source,
    delay,
    keep,
    phase_shifter,
    squeezed_source,
)
from tests.tdm_helpers import conditional_network, two_path_loop


def _wire(a: tuple[str, str], b: tuple[str, str]) -> Connection:
    return Connection(source=a, target=b)


def _config(
    plan,
    *,
    mode: str = "replay",
    slots: int = 3,
    values: dict | None = None,
    seed: int = 3,
    observe: tuple[str, ...] = ("slot_end",),
    history: str = "full",
    gate_impl: str = "local",
    check_policy: str = "slot",
) -> RunConfig:
    if mode == "replay":
        readouts = {}
        for slot in range(slots):
            for event in plan.events:
                if event.kind == "homodyne":
                    key = plan.readout_key(slot, event.instance)
                    readouts[key] = (
                        values.get((slot, event.instance)) if values else 0.2 + 0.05 * slot
                    )
                elif event.kind == "heterodyne":
                    key = plan.readout_key(slot, event.instance)
                    readouts[key] = (
                        values.get((slot, event.instance))
                        if values
                        else complex(0.2 + 0.05 * slot, -0.1)
                    )
        return RunConfig(
            measurement_mode="replay",
            readouts=readouts,
            observe=observe,
            history=history,
            gate_impl=gate_impl,
            check_policy=check_policy,
            seed=seed,
            repeat=0,
        )
    return RunConfig(
        measurement_mode=mode,
        observe=observe,
        history=history,
        gate_impl=gate_impl,
        check_policy=check_policy,
        seed=seed,
        repeat=0,
    )


def _dense_run(plan, config, slots: int):
    state = runtime.initialize(plan, config)
    slices: dict[tuple[int, str], Any] = {}
    records = []
    for _ in range(slots):
        step = runtime.step_slot(plan, state)
        state = step.state
        records.extend(step.records)
        for item in step.slices:
            slices[(item.slot, item.stage)] = item
    return state, tuple(records), slices


def _align_state(ids, V, rbar, order):
    idx = [ids.index(mode) for mode in order]
    m = len(order)
    xxpp = idx + [m + i for i in idx]
    return V[np.ix_(xxpp, xxpp)], rbar[xxpp]


def _assert_readouts_equal(a, b, *, atol: float | None = None) -> None:
    assert set(a) == set(b)
    for key in a:
        va = complex(a[key])
        vb = complex(b[key])
        if atol is None:
            assert va == vb
        else:
            assert abs(va - vb) <= atol


def _assert_aligned(a_state, a_ids, b_state, b_ids, *, atol: float = 1e-12) -> None:
    order = sorted(a_ids)
    assert order == sorted(b_ids)
    ids_a = [a_ids.index(mode) for mode in order]
    m = len(order)
    ia = ids_a + [m + i for i in ids_a]
    ids_b = [b_ids.index(mode) for mode in order]
    ib = ids_b + [m + i for i in ids_b]
    np.testing.assert_allclose(
        a_state.V[np.ix_(ia, ia)], b_state.V[np.ix_(ib, ib)], atol=atol, rtol=0
    )
    np.testing.assert_allclose(a_state.rbar[ia], b_state.rbar[ib], atol=atol, rtol=0)


def _two_channel_phase_keep() -> Network:
    return Network(
        instances=(
            coherent_source("s0", 0.4),
            coherent_source("s1", -0.2 + 0.1j),
            phase_shifter("ph0", 0.3),
            phase_shifter("ph1", -0.4),
            keep("k0"),
            keep("k1"),
        ),
        connections=(
            _wire(("s0", "out"), ("ph0", "in")),
            _wire(("s1", "out"), ("ph1", "in")),
            _wire(("ph0", "out"), ("k0", "in")),
            _wire(("ph1", "out"), ("k1", "in")),
        ),
        name="two-independent-kept",
    )


def _two_source_bs_keep(*, theta: float = -math.pi / 4, second_bs: bool = False) -> Network:
    instances = [
        coherent_source("s0", 0.4 + 0.1j),
        squeezed_source("s1", 0.35, 0.2),
        beamsplitter("bs", theta, 0.0),
    ]
    connections = [
        _wire(("s0", "out"), ("bs", "in0")),
        _wire(("s1", "out"), ("bs", "in1")),
    ]
    if second_bs:
        instances.append(beamsplitter("bs2", 0.4, 0.1))
        connections.extend(
            [
                _wire(("bs", "out0"), ("bs2", "in0")),
                _wire(("bs", "out1"), ("bs2", "in1")),
                _wire(("bs2", "out0"), ("k0", "in")),
                _wire(("bs2", "out1"), ("k1", "in")),
            ]
        )
        instances.extend([keep("k0"), keep("k1")])
    else:
        connections.extend(
            [
                _wire(("bs", "out0"), ("k0", "in")),
                _wire(("bs", "out1"), ("k1", "in")),
            ]
        )
        instances.extend([keep("k0"), keep("k1")])
    return Network(
        instances=tuple(instances),
        connections=tuple(connections),
        name="two-source-bs-keep",
    )


def test_independent_groups_keep_separate_and_match_dense() -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(_two_channel_phase_keep())
    config = _config(plan, mode="mean", slots=2)
    grouped = run_grouped(plan, config, slots=2)
    dense_state, _, dense_slices = _dense_run(plan, config, 2)
    assert grouped.cost["group_sizes"] == [1, 1, 1, 1]
    assert grouped.cost["merge_count"] == 0
    assert grouped.cost["merge_copy_bytes"] == 0
    assert grouped.cost["grouped_covariance_bytes"] == 32 * 4
    assert grouped.cost["single_covariance_bytes"] == 32 * 16
    assert grouped.cost["cross_covariance_bytes"] == 32 * 12
    _assert_aligned(
        grouped.state.reduced(grouped.state.mode_ids),
        list(grouped.state.mode_ids),
        dense_state.tdm.reduced(list(dense_state.tdm.mode_ids)),
        list(dense_state.tdm.mode_ids),
    )
    for key in (0, 1):
        g_slice = grouped.slices[(key, "slot_end")]
        d_slice = dense_slices[(key, "slot_end")]
        _assert_aligned(g_slice.state, list(g_slice.modes), d_slice.state, list(d_slice.modes))


def test_beamsplitter_merges_groups_and_same_group_gate() -> None:
    from cvsim.tdm.compiler import compile_network

    network = _two_source_bs_keep()
    plan = compile_network(network)
    config = _config(plan, mode="mean", slots=2)
    grouped = run_grouped(plan, config, slots=2)
    dense_state, _, dense_slices = _dense_run(plan, config, 2)
    # Two slots each merge two singleton source groups into a kept pair.
    assert grouped.cost["merge_count"] == 2
    # BS is the only multi-input optical gate; each slot's BS sees two
    # distinct singleton source groups, so no same-group merges occur.
    assert grouped.cost["same_group_merge_count"] == 0
    assert grouped.cost["group_sizes"] == [2, 2]
    assert grouped.cost["merge_copy_bytes"] > 0
    assert grouped.cost["merge_copy_time_s"] > 0.0
    assert grouped.cost["grouped_covariance_bytes"] < grouped.cost["single_covariance_bytes"]
    _assert_aligned(
        grouped.state.reduced(grouped.state.mode_ids),
        list(grouped.state.mode_ids),
        dense_state.tdm.reduced(list(dense_state.tdm.mode_ids)),
        list(dense_state.tdm.mode_ids),
    )
    # Second BS acting inside the already-merged group records same-group gates.
    plan2 = compile_network(_two_source_bs_keep(second_bs=True))
    config2 = _config(plan2, mode="mean", slots=1)
    grouped2 = run_grouped(plan2, config2, slots=1)
    dense_state2, _, _ = _dense_run(plan2, config2, 1)
    assert grouped2.cost["merge_count"] == 1
    assert grouped2.cost["same_group_merge_count"] == 1
    assert grouped2.cost["group_sizes"] == [2]
    _assert_aligned(
        grouped2.state.reduced(grouped2.state.mode_ids),
        list(grouped2.state.mode_ids),
        dense_state2.tdm.reduced(list(dense_state2.tdm.mode_ids)),
        list(dense_state2.tdm.mode_ids),
    )


@pytest.mark.parametrize("measurement_kind", ["homodyne", "heterodyne"])
def test_conditioned_network_matches_dense_reference(measurement_kind: str) -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(conditional_network(measurement_kind=measurement_kind))
    config = _config(plan, mode="replay", slots=3)
    grouped = run_grouped(plan, config, slots=3)
    dense_state, dense_records, dense_slices = _dense_run(plan, config, 3)
    _assert_aligned(
        grouped.state.reduced(grouped.state.mode_ids),
        list(grouped.state.mode_ids),
        dense_state.tdm.reduced(list(dense_state.tdm.mode_ids)),
        list(dense_state.tdm.mode_ids),
    )
    assert [r.key for r in grouped.records] == [r.key for r in dense_records]
    _assert_readouts_equal(grouped.readouts, dense_state.readouts)
    for slot in range(3):
        g_slice = grouped.slices[(slot, "slot_end")]
        d_slice = dense_slices[(slot, "slot_end")]
        _assert_aligned(g_slice.state, list(g_slice.modes), d_slice.state, list(d_slice.modes))
        _assert_readouts_equal(g_slice.readouts, d_slice.readouts)


def test_sample_mode_matches_dense_readouts_and_two_path_loop_cost() -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(two_path_loop(3, source_kind="coherent"))
    config = _config(plan, mode="sample", slots=8, seed=5)
    grouped = run_grouped(plan, config, slots=8)
    dense_state, dense_records, dense_slices = _dense_run(plan, config, 8)
    _assert_aligned(
        grouped.state.reduced(grouped.state.mode_ids),
        list(grouped.state.mode_ids),
        dense_state.tdm.reduced(list(dense_state.tdm.mode_ids)),
        list(dense_state.tdm.mode_ids),
    )
    assert [r.key for r in grouped.records] == [r.key for r in dense_records]
    _assert_readouts_equal(
        {record.key: record.value for record in grouped.records},
        {record.key: record.value for record in dense_records},
        atol=1e-12,
    )
    _assert_readouts_equal(grouped.readouts, dense_state.readouts, atol=1e-12)
    for slot in range(8):
        g_slice = grouped.slices[(slot, "slot_end")]
        d_slice = dense_slices[(slot, "slot_end")]
        _assert_aligned(g_slice.state, list(g_slice.modes), d_slice.state, list(d_slice.modes))
        _assert_readouts_equal(g_slice.readouts, d_slice.readouts, atol=1e-12)
    cost = grouped.cost
    assert cost["merge_count"] > 0
    assert cost["merge_copy_bytes"] > 0
    assert cost["peak_mode_count"] >= 4
    assert cost["peak_grouped_covariance_bytes"] <= cost["peak_single_covariance_bytes"]
    assert cost["split_scan_count"] == 0
    assert grouped.metrics["active_modes"] == dense_state.tdm.nmode


def test_proven_split_exact_zero_and_weak_correlation_counterexample() -> None:
    m0 = EventKey("s", "out", 0, "coherent")
    m1 = EventKey("s", "out", 1, "coherent")
    product = GaussianState.product(
        GaussianState.coherent(0.5), GaussianState.coherent(-0.2 + 0.1j)
    )
    state = GroupedState.empty()
    gid = state.add_group_with_state([m0, m1], product)
    check = state.prove_split(gid, [m0], [m1], apply=False)
    assert check.proven is True and check.applied is False
    assert check.scanned_entries == 4
    assert check.cross_block_max_abs == 0.0
    assert state.group_sizes == (2,)
    result = state.prove_split(gid, [m0], [m1])
    assert result.proven is True and result.applied is True
    assert result.new_group_ids == (gid, 2)
    assert sorted(state.group_sizes) == [1, 1]
    assert result.scanned_entries == 4
    assert result.copied_bytes > 0
    assert state.split_count == 1
    assert state.split_scan_count == 2
    assert state.split_scan_entries == 8
    assert state.split_scan_time_s > 0.0
    assert state.split_copy_bytes > 0
    assert state.split_copy_time_s > 0.0
    # The split state is exactly the original product state.
    restored = state.reduced([m0, m1])
    np.testing.assert_allclose(restored.V, product.V, atol=0, rtol=0)
    np.testing.assert_allclose(restored.rbar, product.rbar, atol=0, rtol=0)

    # Weak correlation counterexample: 1e-300 cross terms are not zeroed and
    # the group must not split.
    weak = product.copy()
    weak.V[0, 1] = weak.V[1, 0] = 1e-300
    weak_state = GroupedState.empty()
    weak_gid = weak_state.add_group_with_state([m0, m1], weak)
    weak_result = weak_state.prove_split(weak_gid, [m0], [m1])
    assert weak_result.proven is False and weak_result.applied is False
    assert weak_result.reason == "cross_covariance_nonzero"
    assert weak_result.cross_block_max_abs == pytest.approx(1e-300)
    assert weak_state.group_sizes == (2,)
    assert weak_state.split_count == 0
    kept = weak_state.groups[weak_gid].state
    assert kept.V[0, 1] == 1e-300 and kept.V[1, 0] == 1e-300

    # Single zero entry in a genuinely entangled pair is not a proof either.
    tmsv = GaussianState.tmsv(0.3)
    ent_state = GroupedState.empty()
    ent_gid = ent_state.add_group_with_state([m0, m1], tmsv)
    ent_result = ent_state.prove_split(ent_gid, [m0], [m1])
    assert ent_result.proven is False and ent_state.group_sizes == (2,)


def test_split_by_zero_blocks_and_weak_connection_counterexample() -> None:
    modes = [
        EventKey("s", "out", 0, "squeezed"),
        EventKey("s", "out", 1, "squeezed"),
        EventKey("s", "out", 2, "coherent"),
    ]
    product = GaussianState.product(
        GaussianState.tmsv(0.3), GaussianState.coherent(0.4)
    )
    state = GroupedState.empty()
    gid = state.add_group_with_state(modes, product)
    new_gids = state.split_by_zero_blocks(gid)
    assert len(new_gids) == 1
    assert sorted(state.group_sizes) == [1, 2]
    assert state.split_count == 1
    assert state.split_scan_entries > 0
    assert state.split_copy_bytes > 0
    restored = state.reduced(modes)
    np.testing.assert_allclose(restored.V, product.V, atol=0, rtol=0)
    np.testing.assert_allclose(restored.rbar, product.rbar, atol=0, rtol=0)

    weak = product.copy()
    # x of mode 1 and p of mode 2 carry a tiny nonzero link.
    weak.V[1, 3 + 2] = weak.V[3 + 2, 1] = 1e-300
    weak_state = GroupedState.empty()
    weak_gid = weak_state.add_group_with_state(modes, weak)
    assert weak_state.split_by_zero_blocks(weak_gid) == ()
    assert weak_state.group_sizes == (3,)
    assert weak_state.split_count == 0
    assert weak_state.split_scan_entries > 0
    kept = weak_state.groups[weak_gid].state
    assert kept.V[1, 5] == 1e-300 and kept.V[5, 1] == 1e-300


def test_grouped_state_rejects_invalid_split_and_unsupported_plans() -> None:
    m0 = EventKey("s", "out", 0, "coherent")
    m1 = EventKey("s", "out", 1, "coherent")
    m2 = EventKey("s", "out", 2, "coherent")
    state = GroupedState.empty()
    gid = state.add_group_with_state(
        [m0, m1], GaussianState.product(GaussianState.vacuum(1), GaussianState.vacuum(1))
    )
    with pytest.raises(GroupingError):
        state.prove_split(gid, [m0], [m2])  # mode not in group
    with pytest.raises(GroupingError):
        state.prove_split(gid, [m0], [m0])  # overlapping sides
    # Feed-forward plans are explicitly rejected, not silently approximated.
    from cvsim.tdm.compiler import compile_network
    from tests.tdm_helpers import feedforward_measure_network

    ff_plan = compile_network(feedforward_measure_network())
    with pytest.raises(GroupingError) as exc:
        run_grouped(ff_plan, _config(ff_plan, mode="mean", slots=2), slots=2)
    assert "feed-forward" in str(exc.value)


def test_auto_split_scans_and_keeps_entangled_groups() -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(_two_source_bs_keep())
    config = _config(plan, mode="mean", slots=1)
    grouped = run_grouped(plan, config, slots=1, auto_split=True)
    # The BS outputs are entangled; scanning must not split and must not zero
    # any cross block.
    assert grouped.cost["split_scan_count"] >= 1
    assert grouped.cost["split_scan_entries"] > 0
    assert grouped.cost["split_count"] == 0
    assert grouped.cost["group_sizes"] == [2]
    # Vacuum identity BS (theta=0) leaves an exactly block-diagonal product:
    # the strict exact-zero proof splits it into two singletons.
    plan_zero = compile_network(_two_source_bs_keep(theta=0.0))
    grouped_zero = run_grouped(
        plan_zero, _config(plan_zero, mode="mean", slots=1), slots=1, auto_split=True
    )
    assert grouped_zero.cost["split_scan_count"] >= 1
    assert grouped_zero.cost["group_sizes"] == [1, 1]
    assert grouped_zero.cost["split_count"] == 1


def _merge_split_remerge_network() -> Network:
    return Network(
        instances=(
            coherent_source("s0", 0.3),
            coherent_source("s1", -0.2 + 0.1j),
            beamsplitter("bs_merge", 0.0, 0.0),
            delay("dly0", 1),
            delay("dly1", 1),
            beamsplitter("bs_remix", math.pi / 4, 0.0),
            keep("k0"),
            keep("k1"),
        ),
        connections=(
            _wire(("s0", "out"), ("bs_merge", "in0")),
            _wire(("s1", "out"), ("bs_merge", "in1")),
            _wire(("bs_merge", "out0"), ("dly0", "in")),
            _wire(("bs_merge", "out1"), ("dly1", "in")),
            _wire(("dly0", "out"), ("bs_remix", "in0")),
            _wire(("dly1", "out"), ("bs_remix", "in1")),
            _wire(("bs_remix", "out0"), ("k0", "in")),
            _wire(("bs_remix", "out1"), ("k1", "in")),
        ),
        name="merge-split-remerge",
    )


def test_split_then_remerge_next_slot_matches_dense() -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(_merge_split_remerge_network())
    config = _config(plan, mode="mean", slots=2)
    grouped = run_grouped(plan, config, slots=2, auto_split=True)
    dense_state, _, dense_slices = _dense_run(plan, config, 2)
    # Slot 0: bs_merge merges two sources, auto-split proves its theta=0 output
    # is a product and splits it; bs_remix merges the two initial delay vacua.
    # Slot 1: the split delay modes arrive in separate groups and bs_remix
    # re-merges them (plus the fresh source merge).
    assert grouped.cost["merge_count"] == 4
    assert grouped.cost["same_group_merge_count"] == 0
    assert grouped.cost["split_count"] == 2
    assert sorted(grouped.cost["group_sizes"]) == [1, 1, 2, 2]
    _assert_aligned(
        grouped.state.reduced(grouped.state.mode_ids),
        list(grouped.state.mode_ids),
        dense_state.tdm.reduced(list(dense_state.tdm.mode_ids)),
        list(dense_state.tdm.mode_ids),
    )
    for slot in range(2):
        g_slice = grouped.slices[(slot, "slot_end")]
        d_slice = dense_slices[(slot, "slot_end")]
        _assert_aligned(g_slice.state, list(g_slice.modes), d_slice.state, list(d_slice.modes))
    json.dumps(grouped.cost)


def test_bounded_history_matches_dense_and_releases_history() -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(two_path_loop(3, source_kind="coherent"))
    config = _config(
        plan,
        mode="sample",
        slots=6,
        seed=11,
        observe=(),
        history="bounded",
    )
    grouped = run_grouped(plan, config, slots=6)
    dense_state, dense_records, _ = _dense_run(plan, config, 6)
    assert grouped.readouts == {}
    assert dense_state.readouts == {}
    assert grouped.slices == {}
    assert dense_state.slices == {}
    assert [r.key for r in grouped.records] == [r.key for r in dense_records]
    _assert_readouts_equal(
        {r.key: r.value for r in grouped.records},
        {r.key: r.value for r in dense_records},
        atol=1e-12,
    )
    _assert_aligned(
        grouped.state.reduced(grouped.state.mode_ids),
        list(grouped.state.mode_ids),
        dense_state.tdm.reduced(list(dense_state.tdm.mode_ids)),
        list(dense_state.tdm.mode_ids),
    )
    # Only live modes remain; tombstones from committed slots are compacted.
    assert set(grouped.state._status) == set(grouped.state.mode_ids)
    assert set(dense_state.tdm.records) == set(dense_state.tdm.mode_ids)
    assert grouped.state.in_flight == dense_state.tdm.in_flight


def test_run_grouped_rejects_processes_and_unsupported_config_values() -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(two_path_loop(2))
    base = _config(plan, mode="mean", slots=1, observe=())
    process_spec = {
        "processes": [
            {
                "id": "P",
                "kind": "independent",
                "sigma": 0.0,
                "mean": 0.0,
                "domain": "environment",
            }
        ],
        "bindings": [
            {
                "instance": "bs",
                "event_kind": "beamsplitter",
                "param": "theta",
                "terms": [{"process": "P", "weight": 1.0}],
            }
        ],
    }
    with pytest.raises(GroupingError) as exc:
        run_grouped(plan, replace(base, processes=process_spec), slots=1)
    assert exc.value.code == "processes_unsupported"
    assert "processes" in str(exc.value)

    bad_gate = replace(base, gate_impl="magic")  # type: ignore[arg-type]
    with pytest.raises(GroupingError) as exc_gate:
        run_grouped(plan, bad_gate, slots=1)
    assert exc_gate.value.code == "unsupported_gate_impl"

    bad_policy = replace(base, check_policy="loose")  # type: ignore[arg-type]
    with pytest.raises(GroupingError) as exc_policy:
        run_grouped(plan, bad_policy, slots=1)
    assert exc_policy.value.code == "unsupported_check_policy"


@pytest.mark.parametrize("gate_impl", ["local", "dense"])
@pytest.mark.parametrize("check_policy", ["strict", "slot"])
def test_gate_impl_and_check_policy_match_dense(
    gate_impl: str, check_policy: str
) -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(conditional_network(measurement_kind="heterodyne"))
    config = _config(
        plan,
        mode="replay",
        slots=2,
        gate_impl=gate_impl,
        check_policy=check_policy,
        observe=("pre_measure", "post_measure", "slot_end"),
    )
    grouped = run_grouped(plan, config, slots=2)
    dense_state, dense_records, dense_slices = _dense_run(plan, config, 2)
    _assert_aligned(
        grouped.state.reduced(grouped.state.mode_ids),
        list(grouped.state.mode_ids),
        dense_state.tdm.reduced(list(dense_state.tdm.mode_ids)),
        list(dense_state.tdm.mode_ids),
    )
    assert [r.key for r in grouped.records] == [r.key for r in dense_records]
    _assert_readouts_equal(grouped.readouts, dense_state.readouts)
    for key, g_slice in grouped.slices.items():
        d_slice = dense_slices[key]
        _assert_aligned(g_slice.state, list(g_slice.modes), d_slice.state, list(d_slice.modes))
        _assert_readouts_equal(g_slice.readouts, d_slice.readouts)


def test_grouped_state_validate_detects_invalid_states() -> None:
    m0 = EventKey("s", "out", 0, "coherent")
    nonphysical = GaussianState(V=np.zeros((2, 2)), rbar=np.zeros(2))
    state = GroupedState.empty()
    state.add_group_with_state([m0], nonphysical)
    state.validate(uncertainty=False)  # finite and symmetric cheap check passes
    with pytest.raises(GroupingError):
        state.validate(uncertainty=True)

    asymmetric = GaussianState(
        V=np.array([[0.5, 0.1], [0.0, 0.5]]), rbar=np.zeros(2)
    )
    state2 = GroupedState.empty()
    state2.add_group_with_state([m0], asymmetric)
    with pytest.raises(GroupingError):
        state2.validate(uncertainty=False)


def test_long_run_caps_diagnostic_history_and_keeps_bounded_state_small() -> None:
    from cvsim.tdm.compiler import compile_network

    plan = compile_network(two_path_loop(2))
    slots = MAX_MERGE_EVENTS + 44
    config = _config(
        plan,
        mode="mean",
        slots=slots,
        observe=(),
        history="bounded",
    )
    grouped = run_grouped(plan, config, slots=slots)
    cost = grouped.cost
    assert cost["merge_count"] == slots
    assert len(cost["merge_events"]) == MAX_MERGE_EVENTS
    assert cost["merge_events_total"] == slots
    assert cost["merge_events_dropped"] == slots - MAX_MERGE_EVENTS
    assert cost["merge_events_truncated"] is True
    assert grouped.readouts == {}
    assert grouped.slices == {}
    assert set(grouped.state._status) == set(grouped.state.mode_ids)
    json.dumps(cost)

    split_state = GroupedState.empty()
    vacuum_pair = GaussianState.product(GaussianState.vacuum(1), GaussianState.vacuum(1))
    for i in range(MAX_SPLIT_ATTEMPTS + 44):
        m0 = EventKey("s", "out", 2 * i, "coherent")
        m1 = EventKey("s", "out", 2 * i + 1, "coherent")
        gid = split_state.add_group_with_state([m0, m1], vacuum_pair)
        assert split_state.prove_split(gid, [m0], [m1]).applied is True
    split_cost = split_state.cost_report()
    assert split_cost["split_count"] == MAX_SPLIT_ATTEMPTS + 44
    assert len(split_cost["split_attempts"]) == MAX_SPLIT_ATTEMPTS
    assert split_cost["split_attempts_total"] == MAX_SPLIT_ATTEMPTS + 44
    assert split_cost["split_attempts_dropped"] == 44
    assert split_cost["split_attempts_truncated"] is True
    json.dumps(split_cost)
