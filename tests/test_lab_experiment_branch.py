"""B6 branch tests: future gain policy, paired/independent random policies, isolation."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from cvsim.lab.experiment_branch import (
    BranchError,
    BranchHead,
    fork_branch,
)
from cvsim.lab.experiment_session import (
    advance,
    finish_session,
    open_session,
)
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.network_run import prepare_run
from cvsim.tdm import runtime
from cvsim.tdm.config import RunConfig
from cvsim.tdm.measurement import event_rng
from cvsim.tdm.network import EventKey
from cvsim.tdm.network_io import parse_design
from cvsim.tdm.policy import (
    apply_policy_to_state,
    normalize_control_policy,
    policy_fingerprint,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"


def _ff_raw(*, visible: int = 1, delay: int = 1, history: str = "full", processes=None) -> dict:
    from tests.tdm_helpers import feedforward_measure_network
    from tests.test_lab_network_run import _network_to_raw

    network = feedforward_measure_network(visible_after=visible, control_delay=delay)
    return _network_to_raw(
        network,
        design_id="branch-ff",
        run_defaults={
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 5,
            "history": history,
            "budget_bytes": 64 * 1024 * 1024,
            "seed": 9,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )


def _prepared_ff(**kwargs):
    raw = _ff_raw(**kwargs)
    settings = {}
    return prepare_run(parse_design(raw), settings)


def _replay_config(plan, *, visible: int = 1, delay: int = 1) -> RunConfig:
    values: dict[EventKey, float | complex] = {}
    for slot in range(5):
        for instance, value in (("hy", 0.4), ("hd_i", 0.0), ("hd_v", 0.0)):
            key = plan.readout_key(slot, instance)
            values[key] = value
    return RunConfig(
        measurement_mode="replay",
        readouts=values,
        history="full",
        observe=(),
        gate_impl="local",
        check_policy="slot",
        budget_bytes=64 * 1024 * 1024,
        seed=0,
        repeat=0,
    )


def _advance_to_event(plan, state, slot: int, instance: str):
    index = next(i for i, e in enumerate(plan.events) if e.instance == instance)
    while True:
        if state.slot == slot and state.event_index == index + 1 and state.slot_open:
            return state
        state = runtime.step_event(plan, state).state


def _mode_mean(state, instance: str, slot: int, kind: str) -> np.ndarray:
    tdm = state.tdm
    mode = EventKey(instance, "out", slot, kind)
    physical = tdm.physical(mode)
    assert physical is not None
    m = tdm.nmode
    return np.array([tdm.state.rbar[physical], tdm.state.rbar[m + physical]])


def test_queued_gain_is_not_retroactive() -> None:

    raw = _ff_raw(visible=1, delay=1)
    prepared = prepare_run(parse_design(raw), None)
    plan = prepared.setting_runs[0].plan
    config = _replay_config(plan)
    # Parent and forked child at slot 0.
    parent = runtime.step_slot(plan, runtime.initialize(plan, config)).state
    policy = normalize_control_policy(
        {"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        plan,
        effective_from_slot=1,
    )
    child = apply_policy_to_state(parent, policy)
    assert child.policy_version == policy_fingerprint(policy)
    # Slot 1: control for slot 2 was queued during slot 0, before the fork.
    parent = runtime.step_slot(plan, parent).state
    child = runtime.step_slot(plan, child).state
    p2 = [e for e in parent.pending_controls if e.target_slot == 2 and e.target_instance == "disp"]
    c2 = [e for e in child.pending_controls if e.target_slot == 2 and e.target_instance == "disp"]
    assert len(p2) == 1 and len(c2) == 1
    assert p2[0].value == pytest.approx(0.2, abs=1e-12)
    assert c2[0].value == pytest.approx(0.2, abs=1e-12)
    # The control for slot 3 was newly generated after the fork.
    p3 = [e for e in parent.pending_controls if e.target_slot == 3 and e.target_instance == "disp"]
    c3 = [e for e in child.pending_controls if e.target_slot == 3 and e.target_instance == "disp"]
    assert p3[0].value == pytest.approx(0.2, abs=1e-12)
    assert c3[0].value == pytest.approx(0.4, abs=1e-12)
    # Advance both to just after the slot-2 disp event; queued value is the same.
    parent_disp2 = _advance_to_event(plan, parent, 2, "disp")
    child_disp2 = _advance_to_event(plan, child, 2, "disp")
    mean_p2 = _mode_mean(parent_disp2, "disp", 2, "displace")
    mean_c2 = _mode_mean(child_disp2, "disp", 2, "displace")
    np.testing.assert_allclose(mean_p2, mean_c2, atol=1e-12)
    # Slot 3 uses the divergent gain: check quantum state before measurement.
    parent_to3 = parent
    while not (
        parent_to3.slot == 2
        and not parent_to3.slot_open
        and parent_to3.event_index == len(plan.events)
    ):
        parent_to3 = runtime.step_event(plan, parent_to3).state
    child_to3 = child
    while not (
        child_to3.slot == 2
        and not child_to3.slot_open
        and child_to3.event_index == len(plan.events)
    ):
        child_to3 = runtime.step_event(plan, child_to3).state
    parent_disp3 = _advance_to_event(plan, parent_to3, 3, "disp")
    child_disp3 = _advance_to_event(plan, child_to3, 3, "disp")
    mean_p3 = _mode_mean(parent_disp3, "disp", 3, "displace")
    mean_c3 = _mode_mean(child_disp3, "disp", 3, "displace")
    # alpha = 0.2 vs 0.4 on the displaced vacuum mode: x mean difference is sqrt(2)*0.2.
    difference = mean_c3 - mean_p3
    assert difference[0] == pytest.approx(math.sqrt(2.0) * 0.2, abs=1e-12)
    assert difference[1] == pytest.approx(0.0, abs=1e-12)
    # Replay readouts are fixed, so the difference proves the quantum state changed.
    assert parent_disp3.readouts == child_disp3.readouts


def test_zero_delay_same_slot_feedforward_policy() -> None:
    raw = _ff_raw(visible=0, delay=0)
    prepared = prepare_run(parse_design(raw), None)
    plan = prepared.setting_runs[0].plan
    config = _replay_config(plan, visible=0, delay=0)
    parent = runtime.initialize(plan, config)
    policy = normalize_control_policy(
        {"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        plan,
        effective_from_slot=0,
    )
    child = apply_policy_to_state(parent, policy)
    parent = runtime.step_slot(plan, parent).state
    child = runtime.step_slot(plan, child).state
    # Zero-delay controls are resolved inline, never queued.
    assert parent.pending_controls == [] and child.pending_controls == []
    parent_disp = _advance_to_event(plan, runtime.initialize(plan, config), 0, "disp")
    child_disp = _advance_to_event(
        plan, apply_policy_to_state(runtime.initialize(plan, config), policy), 0, "disp"
    )
    mp = _mode_mean(parent_disp, "disp", 0, "displace")
    mc = _mode_mean(child_disp, "disp", 0, "displace")
    # Replay hy=0.4: gain 0.5 -> alpha 0.2; gain 1.0 -> alpha 0.4.
    assert mc[0] - mp[0] == pytest.approx(math.sqrt(2.0) * 0.2, abs=1e-12)
    assert mp[0] == pytest.approx(math.sqrt(2.0) * 0.2, abs=1e-12)
    assert mc[0] == pytest.approx(math.sqrt(2.0) * 0.4, abs=1e-12)


def _setup_parent(tmp_path: Path, *, processes=None, prepared=None):
    store = ExperimentStore(tmp_path / "experiments.db")
    if prepared is None:
        prepared = _prepared_ff(processes=processes)
    store.create_experiment("exp", prepared)
    session = open_session(prepared, None, {})
    t1 = advance(session, unit="slot")
    receipt = store.commit(
        {"experiment_id": "exp", "branch": "main", "commit_id": None, "version": 0},
        t1,
    )
    return store, prepared, receipt


def _branch_step(store: ExperimentStore, branch_id: str, *, unit: str = "slot"):
    branch = store.get_branch(branch_id)
    session = store.load_committed(branch_id)
    transition = advance(session, unit=unit)
    receipt = store.commit(
        {
            "experiment_id": branch["experiment_id"],
            "branch_id": branch_id,
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
    )
    return transition.session, receipt


def test_unmodified_child_matches_parent(tmp_path: Path) -> None:
    store, prepared, parent_receipt = _setup_parent(tmp_path)
    parent_head_before = store.get_branch("exp/main")
    child_head = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": parent_receipt.commit_id},
        policy_patch=None,
        random_policy="same",
        store=store,
        branch_name="child",
    )
    assert isinstance(child_head, BranchHead)
    assert child_head.parent_commit_id == parent_receipt.commit_id
    # Parent head is untouched by forking.
    assert store.get_branch("exp/main")["commit_id"] == parent_receipt.commit_id
    assert parent_head_before["commit_id"] == parent_receipt.commit_id
    parent_session = store.load_committed("exp/main")
    child_session = store.load_committed(child_head.branch_id)
    assert parent_session.run_state.slot == child_session.run_state.slot
    assert parent_session.run_state.control_policy is None
    assert child_session.run_state.control_policy is None
    np.testing.assert_array_equal(
        parent_session.run_state.tdm.state.V, child_session.run_state.tdm.state.V
    )
    assert dict(parent_session.run_state.readouts) == dict(child_session.run_state.readouts)
    # Continue both two slots; unmodified same-policy child matches parent exactly.
    p_session, c_session = parent_session, child_session
    for _ in range(2):
        p_session, _ = _branch_step(store, "exp/main")
        c_session, _ = _branch_step(store, child_head.branch_id)
        assert dict(c_session.run_state.readouts) == dict(p_session.run_state.readouts)
        np.testing.assert_array_equal(
            c_session.run_state.tdm.state.V, p_session.run_state.tdm.state.V
        )
    # Parent results pages are unchanged by child commits; child includes prefix.
    parent_prefix = store.query_results(
        "exp", "main", commit_id=parent_receipt.commit_id, limit=100
    )["rows"]
    child_rows = store.query_results("exp", child_head.branch_id, limit=100)["rows"]
    child_prefix = [r for r in child_rows if r["commit_id"] == parent_receipt.commit_id]
    assert len(child_prefix) == len(parent_prefix)
    assert len(child_rows) > len(child_prefix)
    assert store.get_branch("exp/main")["commit_id"] != parent_receipt.commit_id


def test_paired_noise_is_not_a_copied_measurement(tmp_path: Path) -> None:
    store, prepared, r1 = _setup_parent(tmp_path)
    head = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        policy_patch={"controls": {"hd_i.phi": {"gain": 1.0, "offset": 0.0}}},
        random_policy="paired",
        store=store,
        branch_name="paired",
    )
    child = store.load_committed(head.branch_id)
    assert child.run_state.control_policy["controls"]["hd_i.phi"]["gain"] == 1.0
    assert child.run_state.random_policy == "paired"
    parent = store.load_committed("exp/main")
    # Advance both from slot 0 to the end of slot 3.
    for _ in range(3):
        parent, _ = _branch_step(store, "exp/main")
        child, _ = _branch_step(store, head.branch_id)
    plan = prepared.setting_runs[0].plan
    seed = prepared.setting_runs[0].config.seed
    repeat = prepared.setting_runs[0].config.repeat
    # hy at slot 1 has the same distribution in both branches -> paired base
    # random yields the same value (recomputed from each branch own state).
    y1_p = float(parent.run_state.readouts[plan.readout_key(1, "hy")])
    y1_c = float(child.run_state.readouts[plan.readout_key(1, "hy")])
    assert y1_c == pytest.approx(y1_p, abs=1e-12)
    # hd_i at slot 3 uses the new control gain in the child: phi_p=2*y1,
    # phi_c=y1. Paired noise uses the same base normal z but each own
    # conditional distribution, so the child readout is not a copied outcome.
    key = EventKey("hd_i", "out", 3, "homodyne")
    z = float(event_rng(seed, repeat, "homodyne", key).normal())
    var = 0.5  # coherent |i> has vacuum homodyne variance 1/2
    mu_p = math.sqrt(2.0) * math.sin(2.0 * y1_p)
    mu_c = math.sqrt(2.0) * math.sin(y1_c)
    out_p = float(parent.run_state.readouts[key])
    out_c = float(child.run_state.readouts[key])
    assert out_p == pytest.approx(mu_p + math.sqrt(var) * z, abs=1e-9)
    assert out_c == pytest.approx(mu_c + math.sqrt(var) * z, abs=1e-9)
    assert out_c != pytest.approx(out_p, abs=1e-9)
    # Independent branch redraws future measurement randomness.
    ind_head = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        policy_patch={"controls": {"hd_i.phi": {"gain": 1.0, "offset": 0.0}}},
        random_policy="independent",
        store=store,
        branch_name="independent",
    )
    ind = store.load_committed(ind_head.branch_id)
    assert ind.run_state.random_policy == "independent"
    _, _ = _branch_step(store, ind_head.branch_id)
    # Compare with a fresh paired run's slot 1 hy; independent uses new stream.
    ind_after1 = store.load_committed(ind_head.branch_id)
    parent_slot1 = store.load_committed("exp/main", r1.commit_id)
    parent_slot1, _ = _branch_step(store, "exp/main")
    # Re-run from same parent commit in isolation is not needed; compare against
    # the recorded parent's slot-1 hy readout.
    # parent_slot1 now points at slot 2, so load commit for slot 1 from main history.
    main_commits = []
    # Use branch result rows to find hy slot 1 instead.
    rows = store.query_results("exp", "main", channel="hy.out", limit=100)["rows"]
    hy_slot1_parent = next(r["payload"]["value"] for r in rows if r["payload"]["slot"] == 1)
    assert float(ind_after1.run_state.readouts[plan.readout_key(1, "hy")]) != pytest.approx(
        float(hy_slot1_parent), abs=1e-9
    )


def test_process_and_measurement_random_policy_memory_inheritance(tmp_path: Path) -> None:
    proc_spec = {
        "processes": [
            {"id": "AR", "kind": "ar1", "sigma": 0.2, "a": 0.5, "initial": 0.0},
            {"id": "IND", "kind": "independent", "sigma": 0.1},
        ],
        "bindings": [],
    }
    raw = _ff_raw()
    raw["run_defaults"]["history"] = "full"
    prepared = prepare_run(parse_design(raw), {"history": "full", "processes": proc_spec})
    store, prepared, r1 = _setup_parent(tmp_path, prepared=prepared)
    parent_after_fork = store.load_committed("exp/main")
    parent_memory = dict(parent_after_fork.run_state.process_state.memory)
    assert parent_memory
    paired = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        random_policy="paired",
        store=store,
        branch_name="proc-paired",
    )
    independent = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        random_policy="independent",
        store=store,
        branch_name="proc-ind",
    )
    # Fork inherits past process memory.
    p_child = store.load_committed(paired.branch_id)
    i_child = store.load_committed(independent.branch_id)
    assert dict(p_child.run_state.process_state.memory) == parent_memory
    assert dict(i_child.run_state.process_state.memory) == parent_memory
    assert p_child.run_state.process_state.cached_slot == 0
    # Advance one slot on each branch.
    parent_s, _ = _branch_step(store, "exp/main")
    paired_s, _ = _branch_step(store, paired.branch_id)
    ind_s, _ = _branch_step(store, independent.branch_id)
    # Paired process innovations are shared with the parent; independent redraws.
    assert dict(paired_s.run_state.process_state.cached_values) == dict(
        parent_s.run_state.process_state.cached_values
    )
    assert dict(ind_s.run_state.process_state.cached_values) != dict(
        parent_s.run_state.process_state.cached_values
    )
    # Both branches inherited the previous slot-0 value in memory before step.
    assert dict(paired_s.run_state.process_state.memory)["AR"] != parent_memory["AR"]


def test_child_cannot_mutate_parent_and_interleaving_is_order_invariant(tmp_path: Path) -> None:
    store, prepared, r1 = _setup_parent(tmp_path)
    child_a = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        policy_patch={"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        random_policy="paired",
        store=store,
        branch_name="a",
    )
    child_b = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        policy_patch={"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        random_policy="paired",
        store=store,
        branch_name="b",
    )
    parent_head = store.get_branch("exp/main")
    parent_rows_before = store.query_results("exp", "main", limit=100)["rows"]
    parent_session_before = store.load_committed("exp/main")
    parent_v_before = parent_session_before.run_state.tdm.state.V.copy()
    # Interleave: A slot1, B slot1, A slot2, B slot2, ...
    a_final = b_final = None
    for _ in range(3):
        a_final, _ = _branch_step(store, child_a.branch_id)
        b_final, _ = _branch_step(store, child_b.branch_id)
    assert dict(a_final.run_state.readouts) == dict(b_final.run_state.readouts)
    np.testing.assert_array_equal(a_final.run_state.tdm.state.V, b_final.run_state.tdm.state.V)
    # Parent head, state and result pages are exactly unchanged.
    assert store.get_branch("exp/main")["commit_id"] == parent_head["commit_id"]
    assert store.get_branch("exp/main")["version"] == parent_head["version"]
    parent_after = store.load_committed("exp/main")
    np.testing.assert_array_equal(parent_after.run_state.tdm.state.V, parent_v_before)
    assert dict(parent_after.run_state.readouts) == dict(parent_session_before.run_state.readouts)
    parent_rows_after = store.query_results("exp", "main", limit=100)["rows"]
    assert parent_rows_before == parent_rows_after
    # A branch with a stale parent commit can still fork from the old commit.
    child_c = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        policy_patch={"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        random_policy="paired",
        store=store,
        branch_name="c",
    )
    c_session, _ = _branch_step(store, child_c.branch_id)
    a_slot1_equivalent = store.load_committed(child_c.branch_id)
    # Continuing C three slots reproduces A/B identically.
    for _ in range(2):
        a_slot1_equivalent, _ = _branch_step(store, child_c.branch_id)
    assert dict(a_slot1_equivalent.run_state.readouts) == dict(a_final.run_state.readouts)


def test_changed_topology_requires_new_experiment(tmp_path: Path) -> None:
    store, prepared, r1 = _setup_parent(tmp_path)
    parent = {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id}
    with pytest.raises(BranchError) as exc:
        fork_branch(parent, policy_patch={"instances": []}, store=store, branch_name="bad1")
    assert exc.value.code == "changed_topology_requires_new_experiment"
    with pytest.raises(BranchError) as exc2:
        fork_branch(parent, policy_patch={"plan_version": "other"}, store=store, branch_name="bad2")
    assert exc2.value.code == "changed_topology_requires_new_experiment"
    with pytest.raises(BranchError) as exc3:
        fork_branch(
            parent,
            policy_patch={"controls": {"missing.alpha": {"gain": 1.0}}},
            store=store,
            branch_name="bad3",
        )
    assert exc3.value.code == "unsupported_policy_target"
    with pytest.raises(BranchError) as exc4:
        fork_branch(parent, random_policy="bogus", store=store)
    assert exc4.value.code == "invalid_random_policy"
    with pytest.raises(BranchError) as exc5:
        fork_branch(parent, store=store, branch_name="main")
    assert exc5.value.code == "branch_exists"
    # Existing branches were not polluted by failed fork attempts.
    assert {b["branch"] for b in store.list_branches("exp")} == {"main"}


def test_unmodified_policy_checkpoint_requires_matching_policy(tmp_path: Path) -> None:
    from cvsim.tdm.checkpoint import CheckpointBundle, decode_checkpoint, encode_checkpoint

    store, prepared, r1 = _setup_parent(tmp_path)
    head = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": r1.commit_id},
        policy_patch={"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        random_policy="same",
        store=store,
        branch_name="policy",
    )
    child = store.load_committed(head.branch_id)
    assert child.run_state.policy_version
    bundle = CheckpointBundle.from_bytes(encode_checkpoint(child).to_bytes())
    decoded = decode_checkpoint(bundle, prepared)
    assert decoded.run_state.policy_version == child.run_state.policy_version
    assert decoded.run_state.control_policy["controls"]["disp.alpha"]["gain"] == 1.0
    # Ordinary resume without the matching policy rejects the state.
    session = open_session(prepared, None, {})
    session = advance(session, unit="slot").session
    policy = normalize_control_policy(
        {"controls": {"disp.alpha": {"gain": 1.0, "offset": 0.0}}},
        session.setting.plan,
        effective_from_slot=1,
    )
    child_state = apply_policy_to_state(store.load_committed(head.branch_id).run_state, policy)
    with pytest.raises(Exception) as exc:
        runtime.resume(session.setting.plan, child_state)
    assert "policy" in str(exc.value)
    ok = runtime.resume(session.setting.plan, child_state, policy=policy)
    assert ok.policy_version == policy_fingerprint(policy)


def test_four_path_unfinished_window_same_model_branch(tmp_path: Path) -> None:
    raw = {
        "schema": "optical_network_v1",
        "design_id": "branch-four",
        "revision": 1,
        "library_version": "1",
        "network": {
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
                    "id": "s0",
                    "kind": "coherent",
                    "params": {"alpha": [0.3, 0.0]},
                    "basis": "discrete_orthogonal",
                },
                {"id": "s1", "kind": "vacuum", "params": {}, "basis": "discrete_orthogonal"},
                {
                    "id": "s2",
                    "kind": "squeezed",
                    "params": {"r": 0.3, "phi": 0.2},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "s3",
                    "kind": "coherent",
                    "params": {"alpha": [0.0, 0.2]},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "h0",
                    "kind": "homodyne",
                    "params": {"phi": 0.0},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "h1",
                    "kind": "homodyne",
                    "params": {"phi": 0.2},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "h2",
                    "kind": "homodyne",
                    "params": {"phi": -0.1},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "h3",
                    "kind": "homodyne",
                    "params": {"phi": 0.4},
                    "basis": "discrete_orthogonal",
                },
            ],
            "connections": [
                {"id": "c0", "source": ["s0", "out"], "target": ["h0", "in"]},
                {"id": "c1", "source": ["s1", "out"], "target": ["h1", "in"]},
                {"id": "c2", "source": ["s2", "out"], "target": ["h2", "in"]},
                {"id": "c3", "source": ["s3", "out"], "target": ["h3", "in"]},
            ],
            "external_ports": [],
        },
        "layout": {"nodes": {}},
        "observations": {
            "targets": [
                {
                    "name": f"out{i}",
                    "unit": "raw",
                    "terms": [{"instance": f"h{i}", "port": "out", "offset": 0, "weight": 1.0}],
                }
                for i in range(4)
            ]
            + [
                {
                    "name": "late",
                    "unit": "raw",
                    "terms": [{"instance": "h0", "port": "out", "offset": 2, "weight": 1.0}],
                }
            ],
            "start_slot": 0,
            "xingqi": None,
        },
        "run_defaults": {
            "mode": "theory",
            "warmup_slots": 0,
            "acquisition_slots": 5,
            "history": "bounded",
            "budget_bytes": 16 * 1024 * 1024,
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    }
    prepared = prepare_run(parse_design(raw), None)
    store = ExperimentStore(tmp_path / "experiments.db")
    store.create_experiment("four", prepared)
    session = open_session(prepared, None, {})
    t1 = advance(session, unit="slot")
    r1 = store.commit(
        {"experiment_id": "four", "branch": "main", "commit_id": None, "version": 0}, t1
    )
    child = fork_branch(
        {"experiment_id": "four", "branch": "main", "commit_id": r1.commit_id},
        policy_patch=None,
        random_policy="same",
        store=store,
        branch_name="same-model",
    )
    p_session = store.load_committed("four/main")
    c_session = store.load_committed(child.branch_id)
    assert p_session.run_state.moment_state.pending
    assert set(c_session.run_state.moment_state.pending) == set(
        p_session.run_state.moment_state.pending
    )
    p_moments: list[dict] = []
    c_moments: list[dict] = []
    for _ in range(4):
        p_trans = advance(p_session, unit="slot")
        c_trans = advance(c_session, unit="slot")
        p_moments.extend(p_trans.moment_results)
        c_moments.extend(c_trans.moment_results)
        branch = store.get_branch("four/main")
        store.commit(
            {
                "experiment_id": "four",
                "branch": "main",
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            p_trans,
        )
        c_branch = store.get_branch(child.branch_id)
        store.commit(
            {
                "experiment_id": "four",
                "branch_id": child.branch_id,
                "commit_id": c_branch["commit_id"],
                "version": c_branch["version"],
            },
            c_trans,
        )
        p_session, c_session = p_trans.session, c_trans.session
    p_fin = finish_session(p_session, "completed")
    c_fin = finish_session(c_session, "completed")
    p_moments.extend(p_fin.moment_results)
    c_moments.extend(c_fin.moment_results)
    assert p_moments == c_moments
    assert p_moments and any(item["valid"] for item in p_moments)
    # Changing model/topology is refused rather than silently forked.
    with pytest.raises(BranchError) as exc:
        fork_branch(
            {"experiment_id": "four", "branch": "main", "commit_id": r1.commit_id},
            policy_patch={"models": ["other"]},
            store=store,
            branch_name="bad-model",
        )
    assert exc.value.code == "changed_topology_requires_new_experiment"


def test_fork_branch_commit_failure_rolls_back_and_retry_succeeds(tmp_path: Path) -> None:
    """P7 review: uncommitted fork branch is rolled back for clean retry."""
    from cvsim.lab.experiment_store import StoreError

    store, prepared, parent_receipt = _setup_parent(tmp_path)
    original_commit = store.commit
    state = {"failed": False}

    def flaky_commit(expected, transition, command=None):
        if not state["failed"]:
            state["failed"] = True
            raise StoreError("storage_failure", "simulated fork commit failure")
        return original_commit(expected, transition, command)

    store.commit = flaky_commit  # type: ignore[method-assign]
    with pytest.raises(BranchError) as failed:
        fork_branch(
            {"experiment_id": "exp", "branch": "main", "commit_id": parent_receipt.commit_id},
            policy_patch=None,
            random_policy="same",
            store=store,
            branch_name="child-retry",
        )
    assert failed.value.code == "storage_failure"
    store.commit = original_commit  # type: ignore[method-assign]
    assert [b["branch"] for b in store.list_branches("exp")] == ["main"]
    assert store.get_branch("exp/main")["commit_id"] == parent_receipt.commit_id

    # Retrying the same fork name creates exactly one committed child branch.
    child = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": parent_receipt.commit_id},
        policy_patch=None,
        random_policy="same",
        store=store,
        branch_name="child-retry",
    )
    assert child.commit_id != parent_receipt.commit_id
    assert child.version == 1
    branch = store.get_branch(child.branch_id)
    assert branch["commit_id"] == child.commit_id
    assert branch["version"] == 1
    assert sorted(b["branch"] for b in store.list_branches("exp")) == ["child-retry", "main"]


def test_branch_tx_retry_recovers_uncommitted_branch_row(tmp_path: Path) -> None:
    """A crash after branch creation but before first commit can be retried."""
    store, _prepared_branch, parent_receipt = _setup_parent(tmp_path)
    # Simulate the crash window: branch row exists at parent with version 0.
    store.create_branch(
        "exp",
        "crash-child",
        parent_receipt.commit_id,
        metadata={
            "parent_branch_id": "exp/main",
            "parent_commit_id": parent_receipt.commit_id,
            "policy_version": "",
            "random_policy": "same",
            "random_tag": "exp/crash-child",
        },
    )
    child = fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": parent_receipt.commit_id},
        policy_patch=None,
        random_policy="same",
        store=store,
        branch_name="crash-child",
    )
    assert child.branch == "crash-child"
    assert child.version == 1
    assert store.get_branch(child.branch_id)["commit_id"] == child.commit_id


def test_no_head_branch_rejects_explicit_commit_and_raw_payload_errors(tmp_path: Path) -> None:
    """P7 review: ancestry checks need HEAD; malformed payload filters don't leak ValueError."""
    from cvsim.lab.experiment_store import StoreError

    store, _prepared_branch, parent_receipt = _setup_parent(tmp_path)
    fork_branch(
        {"experiment_id": "exp", "branch": "main", "commit_id": parent_receipt.commit_id},
        policy_patch=None,
        store=store,
        branch_name="side",
    )
    # Simulate a branch row with no HEAD (e.g. an empty main before commits):
    # an explicit commit from a sibling branch must not be accepted.
    store._execute(
        "UPDATE branches SET head_commit_id=NULL, head_version=0 WHERE branch_key='exp/side'"
    )
    with pytest.raises(StoreError) as no_head:
        store.resolve_lineage("exp", "side", commit_id=parent_receipt.commit_id)
    assert no_head.value.code == "no_commit"
    with pytest.raises(StoreError) as no_head_query:
        store.query_results("exp", "side", commit_id=parent_receipt.commit_id)
    assert no_head_query.value.code == "no_commit"

    # Malformed non-numeric payload fields are skipped under time/window
    # filters rather than surfacing a raw ValueError.
    row = store._execute(
        "SELECT commit_id, row_index, payload_json FROM results WHERE commit_id=? LIMIT 1",
        (parent_receipt.commit_id,),
    ).fetchone()
    assert row is not None
    import json as _json

    payload = _json.loads(row["payload_json"])
    payload["measured_s"] = "not-a-number"
    payload["window"] = ["bad", None]
    store._execute(
        "UPDATE results SET payload_json=? WHERE commit_id=? AND row_index=?",
        (_json.dumps(payload), row["commit_id"], row["row_index"]),
    )
    filtered = store.query_results(
        "exp",
        "main",
        commit_id=parent_receipt.commit_id,
        time_start_s=0.0,
        time_end_s=1.0,
        info_start_s=0.0,
        info_end_s=1.0,
        limit=1000,
    )
    assert isinstance(filtered["rows"], list)
