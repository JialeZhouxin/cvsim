"""P9 Task E tests: SQLite ExperimentStore resume, corruption rejection and branching."""

from __future__ import annotations

import copy
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.lab.engineering_run import (
    EngineeringLabError,
    deserialize_lab_state,
    estimate_lab_state_memory,
    prepare_engineering_run,
    serialize_lab_state,
)
from cvsim.lab.engineering_subslot import MAX_RETAINED_CONTROL_LOG, SubslotLabError
from cvsim.lab.experiment_branch import fork_branch
from cvsim.lab.experiment_session import (
    advance,
    open_session,
    pause_session,
    resume_session,
)
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.tdm.policy import apply_policy_to_state, normalize_control_policy
from tests.test_lab_p9_subslot import _two_branch_subslot_project


def _settings(slots: int = 6, seed: int = 19) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": seed,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def _commit(
    store: ExperimentStore, exp: str, branch_key: str, transition: Any, **extra: Any
) -> Any:
    branch = store.get_branch(branch_key, exp)
    return store.commit(
        {
            "experiment_id": exp,
            "branch_id": branch_key,
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
        **extra,
    )


def _collect_waveforms(transitions: list[Any]) -> dict[tuple[int, str], np.ndarray]:
    out: dict[tuple[int, str], np.ndarray] = {}
    for tr in transitions:
        if tr.engineering and tr.engineering.get("waveforms"):
            for wf in tr.engineering["waveforms"]:
                out[(int(wf["slot"]), str(wf["channel"]))] = np.asarray(
                    wf["samples"]["reconstructed_v"], dtype=float
                )
    return out


def _collect_delivered(transitions: list[Any]) -> list[str]:
    out: list[str] = []
    for tr in transitions:
        if tr.engineering and tr.engineering.get("delivered_windows"):
            for w in tr.engineering["delivered_windows"]:
                out.append(str(w["event_id"]))
    return out


def _run_continuous(
    run: Any, slots: int
) -> tuple[dict[tuple[int, str], np.ndarray], list[str], dict[str, Any]]:
    s = open_session(run)
    trs = []
    for _ in range(slots):
        tr = advance(s, unit="slot")
        trs.append(tr)
        s = tr.session
    last_vis = trs[-1].engineering["visible"]
    return _collect_waveforms(trs), _collect_delivered(trs), last_vis


@pytest.mark.parametrize(
    "stop_mode",
    [
        "before_delivery",  # after sample_close (8 ns), before deliver (10 ns)
        "after_delivery_before_drive",  # after deliver (10 ns), before drive (18 ns)
        "after_drive",  # after drive (18 ns), before slot close (40 ns)
        "cross_slot_tail",  # chain_delivery_s=50 ns, slot 0 closed with 58 ns still pending
    ],
)
def test_p9_sqlite_pause_close_reopen_resume_four_milestones(
    tmp_path: Path, stop_mode: str
) -> None:
    """Pause/close/reopen/resume in real SQLite at all 4 R1 milestones matches continuous."""
    noise_cfg = [
        {
            "source_id": "shared_lo",
            "variance": 0.03,
            "rho_ref": 0.5,
            "ref_dt_s": 1e-9,
            "unit": "normalized_quadrature",
            "noise_class": "readout_noise",
            "couplings": {"hd1": 1.0, "hd2": -0.5},
        }
    ]
    delivery_s = 50e-9 if stop_mode == "cross_slot_tail" else 2e-9
    doc = _two_branch_subslot_project(
        gain=0.5,
        chain_delivery_s=delivery_s,
        probe_alpha=(1.2, 0.8),
        slots=5,
        seed=19,
        joint_noise=noise_cfg,
    )
    run = prepare_engineering_run(doc, _settings(5, 19))
    ref_wfs, ref_dlv, ref_vis = _run_continuous(run, 5)

    db_path = tmp_path / f"p9_resume_{stop_mode}.db"
    store1 = ExperimentStore(db_path)
    store1.create_experiment("exp_p9", run, engineering_run=run)
    s = open_session(run)
    part1: list[Any] = []
    if stop_mode == "cross_slot_tail":
        tr0 = advance(s, unit="slot")
        _commit(store1, "exp_p9", "exp_p9/main", tr0)
        part1.append(tr0)
        assert tr0.engineering["delivered_windows"] == []
        assert len(tr0.session.engineering_state.subslot_state["pending_windows"]) >= 1
        s = tr0.session
    else:
        target_kind = {
            "before_delivery": "sample_close",
            "after_delivery_before_drive": "deliver",
            "after_drive": "drive",
        }[stop_mode]
        for _ in range(32):
            tr_ev = advance(s, unit="event")
            _commit(store1, "exp_p9", "exp_p9/main", tr_ev)
            part1.append(tr_ev)
            s = tr_ev.session
            kind = str((tr_ev.engineering or {}).get("summary", {}).get("event_kind", ""))
            # Stop right after target milestone inside slot 0 (no future cache!).
            if kind == target_kind:
                break
        else:
            raise AssertionError(f"Milestone {target_kind} not reached inside slot 0")
        assert s.run_state.slot_open is True

    paused_tr = pause_session(s)
    _commit(store1, "exp_p9", "exp_p9/main", paused_tr)
    store1.close()

    # Reopen fresh SQLite store, load committed state, resume to completion.
    store2 = ExperimentStore(db_path)
    try:
        reloaded = store2.load_committed("exp_p9/main")
        assert reloaded.engineering_state is not None
        sub = reloaded.engineering_state.subslot_state
        assert sub is not None
        assert sub["config_identity"] == run.identity
        if stop_mode == "cross_slot_tail":
            assert sub["last_slot_done"] == 0
            assert len(sub["pending_windows"]) >= 1
        else:
            assert sub["last_slot_done"] == -1
            assert sub["in_slot"] is not None

        resumed = resume_session(reloaded).session
        part2: list[Any] = []
        while not resumed.settled:
            tr = advance(resumed, unit="event")
            part2.append(tr)
            resumed = tr.session

        got_wfs = _collect_waveforms(part1 + part2)
        got_dlv = _collect_delivered(part1 + part2)
        assert set(got_wfs) == set(ref_wfs)
        for key in ref_wfs:
            assert np.allclose(got_wfs[key], ref_wfs[key], atol=1e-13)
        # Every event delivered exactly once (no duplicate delivery on resume!).
        assert len(got_dlv) == len(set(got_dlv))
        assert set(got_dlv) == set(ref_dlv)
        last_vis = [
            t.engineering["visible"]
            for t in part2
            if t.engineering and t.engineering.get("visible")
        ][-1]
        assert last_vis["status"] == ref_vis["status"]
        assert np.allclose(last_vis["mean"], ref_vis["mean"], atol=1e-12)
        assert np.allclose(last_vis["covariance"], ref_vis["covariance"], atol=1e-12)

        # Idempotency: stale optimistic version commit is rejected.
        with pytest.raises(StoreError):
            store2.commit(
                {
                    "experiment_id": "exp_p9",
                    "branch_id": "exp_p9/main",
                    "commit_id": "stale_id",
                    "version": 0,
                },
                paused_tr,
            )
    finally:
        store2.close()


def test_p9_strict_subslot_state_validation_rejects_corruption(tmp_path: Path) -> None:
    """Missing, mismatched, wrong-version, skipped-cursor or corrupted state is rejected."""
    doc = _two_branch_subslot_project(gain=0.5, probe_alpha=(1.2, 0.8), slots=4, seed=19)
    run = prepare_engineering_run(doc, _settings(4, 19))
    db_path = tmp_path / "p9_corrupt.db"
    store = ExperimentStore(db_path)
    try:
        store.create_experiment("exp_c", run, engineering_run=run)
        tr0 = advance(open_session(run), unit="slot")
        _commit(store, "exp_c", "exp_c/main", tr0)
        reloaded = store.load_committed("exp_c/main")
        extra = serialize_lab_state(reloaded.engineering_state, run=run, session=reloaded)

        # 1) Wrong version.
        bad_ver = copy.deepcopy(extra)
        bad_ver["subslot_state"]["version"] = "subslot_runtime_v999"
        eng_bad = deserialize_lab_state(reloaded.engineering_state.state.copy(), bad_ver, run=run)
        with pytest.raises(SubslotLabError) as exc_v:
            advance(replace(reloaded, engineering_state=eng_bad), unit="slot")
        assert exc_v.value.code == "unsupported_subslot_state_version"

        # 2) Missing required field.
        bad_field = copy.deepcopy(extra)
        del bad_field["subslot_state"]["pending_windows"]
        eng_f = deserialize_lab_state(reloaded.engineering_state.state.copy(), bad_field, run=run)
        with pytest.raises(SubslotLabError) as exc_f:
            advance(replace(reloaded, engineering_state=eng_f), unit="slot")
        assert exc_f.value.code == "incomplete_subslot_state"

        # 3) Mismatched config_identity.
        bad_id = copy.deepcopy(extra)
        bad_id["subslot_state"]["config_identity"] = "deadbeef"
        eng_i = deserialize_lab_state(reloaded.engineering_state.state.copy(), bad_id, run=run)
        with pytest.raises(SubslotLabError) as exc_i:
            advance(replace(reloaded, engineering_state=eng_i), unit="slot")
        assert exc_i.value.code == "subslot_config_mismatch"

        # 4) Discontinuous cursor (last_slot_done=5 while advancing slot 1).
        bad_cur = copy.deepcopy(extra)
        bad_cur["subslot_state"]["last_slot_done"] = 5
        eng_c = deserialize_lab_state(reloaded.engineering_state.state.copy(), bad_cur, run=run)
        with pytest.raises(SubslotLabError) as exc_c:
            advance(replace(reloaded, engineering_state=eng_c), unit="slot")
        assert exc_c.value.code == "slot_already_committed"

        # 5) Deleted subslot_state after slot 0.
        bad_none = copy.deepcopy(extra)
        bad_none.pop("subslot_state", None)
        eng_n = deserialize_lab_state(reloaded.engineering_state.state.copy(), bad_none, run=run)
        with pytest.raises(SubslotLabError) as exc_n:
            advance(replace(reloaded, engineering_state=eng_n), unit="slot")
        assert exc_n.value.code == "missing_subslot_state"

        # 6) Mismatched signal_plan_fingerprint rejected at deserialize.
        bad_fp = copy.deepcopy(extra)
        bad_fp["signal_plan_fingerprint"] = "f" * 64
        with pytest.raises(EngineeringLabError):
            deserialize_lab_state(reloaded.engineering_state.state.copy(), bad_fp, run=run)
    finally:
        store.close()


def test_p9_true_branch_policy_recompute_preserves_original_and_matches_replay(
    tmp_path: Path,
) -> None:
    """Use real ExperimentStore.create_branch + set_control_policy to alter future gain."""
    doc = _two_branch_subslot_project(gain=0.5, probe_alpha=(1.2, 0.8), slots=4, seed=29)
    run = prepare_engineering_run(doc, _settings(4, 29))
    db_path = tmp_path / "p9_branch.db"
    store = ExperimentStore(db_path)
    try:
        store.create_experiment("exp_b", run, engineering_run=run)
        # Run slot 0 on main branch and commit.
        s0 = open_session(run)
        tr0 = advance(s0, unit="slot")
        fork_commit = _commit(store, "exp_b", "exp_b/main", tr0)

        # Fork a real branch at slot 0 commit with new gain=0.9 from slot 1!
        patch = {"controls": {"pm1.theta": {"gain": 0.9, "offset": 0.0}}}
        alt_head = fork_branch(
            {
                "experiment_id": "exp_b",
                "branch_id": "exp_b/main",
                "commit_id": fork_commit.commit_id,
            },
            policy_patch=patch,
            store=store,
            branch_name="gain_alt",
        )
        alt_key = alt_head.branch_id

        # Main branch continues with original gain=0.5 through slot 3.
        main_s = tr0.session
        main_trs = [tr0]
        for _ in range(3):
            tr = advance(main_s, unit="slot")
            _commit(store, "exp_b", "exp_b/main", tr)
            main_trs.append(tr)
            main_s = tr.session
        main_wfs = _collect_waveforms(main_trs)

        # Alt branch loads the committed forked session (carrying the new policy) and runs suffix.
        alt_s = store.load_committed(alt_key)
        alt_trs = [tr0]
        for _ in range(3):
            tr = advance(alt_s, unit="slot")
            _commit(store, "exp_b", alt_key, tr)
            alt_trs.append(tr)
            alt_s = tr.session
        alt_wfs = _collect_waveforms(alt_trs)

        # Independent replay from slot 0 with the exact same policy switch at slot 1.
        rep_s = open_session(run)
        rep_tr0 = advance(rep_s, unit="slot")
        rep_policy = normalize_control_policy(
            patch,
            rep_tr0.session.setting.plan,
            effective_from_slot=1,
            engineering_run=run,
        )
        rep_s = replace(
            rep_tr0.session, run_state=apply_policy_to_state(rep_tr0.session.run_state, rep_policy)
        )
        rep_trs = [rep_tr0]
        for _ in range(3):
            tr = advance(rep_s, unit="slot")
            rep_trs.append(tr)
            rep_s = tr.session
        rep_wfs = _collect_waveforms(rep_trs)

        # Slot 0 (before fork) is bit-for-bit unchanged across main and alt!
        assert np.allclose(main_wfs[(0, "hd1")], alt_wfs[(0, "hd1")], atol=1e-13)
        assert np.allclose(main_wfs[(0, "hd2")], alt_wfs[(0, "hd2")], atol=1e-13)
        # Slots 1..3 differ on hd2 late segment after gain change and match replay.
        for slot in (1, 2, 3):
            assert not np.allclose(
                main_wfs[(slot, "hd2")][18:], alt_wfs[(slot, "hd2")][18:], atol=1e-3
            )
            assert np.allclose(alt_wfs[(slot, "hd2")], rep_wfs[(slot, "hd2")], atol=1e-13)
        # Original main branch remains intact inside SQLite.
        reloaded_main = store.load_committed("exp_b/main")
        assert reloaded_main.completed_slots == 4
        assert math.isclose(
            float(reloaded_main.engineering_state.held_phase_increments["pm1.theta"]),
            float(main_s.engineering_state.held_phase_increments["pm1.theta"]),
            abs_tol=1e-13,
        )
        # Reading state does not mutate state or consume RNG.
        snap = copy.deepcopy(reloaded_main.engineering_state.subslot_state)
        _ = reloaded_main.to_dict()
        assert reloaded_main.engineering_state.subslot_state == snap
    finally:
        store.close()


def test_p9_outer_control_log_and_resident_state_bounded() -> None:
    """Long sub-slot run must bound outer eng_state.control_log as well as subslot_state."""
    doc = _two_branch_subslot_project(gain=0.5, probe_alpha=(1.2, 0.8), slots=140, seed=31)
    run = prepare_engineering_run(doc, _settings(140, 31))
    s = open_session(run)
    sizes = []
    for slot in range(140):
        tr = advance(s, unit="slot")
        s = tr.session
        assert len(s.engineering_state.control_log) <= MAX_RETAINED_CONTROL_LOG
        if slot in (79, 139):
            sizes.append(estimate_lab_state_memory(s.engineering_state)["resident_bytes"])
    assert sizes[1] <= sizes[0] * 1.05 + 1024
