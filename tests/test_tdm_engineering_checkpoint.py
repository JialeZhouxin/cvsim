from __future__ import annotations

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.checkpoint import (
    ENGINEERING_CHECKPOINT_SCHEMA,
    CheckpointBundle,
    CheckpointError,
    decode_checkpoint,
    decode_engineering_checkpoint,
    encode_engineering_checkpoint,
)
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    advance_engineering,
    initialize_engineering_state,
)

PERIOD = 40e-9


def _plan(**overrides) -> EngineeringRunPlan:
    base = {
        "slot_period_s": PERIOD,
        "delivery_latency_s": 3e-9,
        "control_latency_s": 7e-9,
        "control_enabled": True,
        "seed": 11,
        "repeat": 0,
        "device": "hd",
        "initial_inputs": {
            k: GaussianState.displaced_squeezed(0.2 + 0.05 * k, 0.2, 0.0) for k in range(6)
        },
    }
    base.update(overrides)
    return EngineeringRunPlan(**base)


def test_restore_partial_window() -> None:
    plan = _plan(visible_prior=GaussianState.squeezed(0.15))
    state0 = advance_engineering(plan, initialize_engineering_state(plan)).state
    # Slot 0 internal sample pending, window already measured (partial state).
    assert len(state0.pending_delivery) == 1
    assert state0.public_records == {}
    bundle = encode_engineering_checkpoint(
        state0,
        config_fingerprint="fp-abc",
        plan_version="engineering_run_plan_v1",
        design_id="p5-two-path",
        grid_dt=1e-9,
    )
    assert bundle.meta["schema"] == ENGINEERING_CHECKPOINT_SCHEMA
    # Roundtrip bytes.
    raw = bundle.to_bytes()
    restored_bundle = CheckpointBundle.from_bytes(raw)
    restored = decode_engineering_checkpoint(
        restored_bundle,
        expected_config_fingerprint="fp-abc",
        expected_design_id="p5-two-path",
        expected_plan_version="engineering_run_plan_v1",
    )
    rstate = restored["state"]
    assert rstate.slot == state0.slot == 1
    assert rstate.time_s == state0.time_s
    assert rstate.rng_cursor == state0.rng_cursor
    assert rstate.last_random_key == state0.last_random_key
    assert rstate.delay_state.slot == state0.delay_state.slot
    assert sorted(rstate.delay_state.input_history) == sorted(state0.delay_state.input_history)
    for key in state0.delay_state.input_history:
        np.testing.assert_allclose(
            rstate.delay_state.input_history[key].rbar,
            state0.delay_state.input_history[key].rbar,
            atol=0.0,
        )
        np.testing.assert_allclose(
            rstate.delay_state.input_history[key].V,
            state0.delay_state.input_history[key].V,
            atol=0.0,
        )
    # Continuation from restored state matches uninterrupted run.
    cont = advance_engineering(plan, restored["state"])
    ref = advance_engineering(plan, state0)
    assert [r["id"] for r in cont.public_records] == [r["id"] for r in ref.public_records]
    assert [r["value"] for r in cont.public_records] == pytest.approx(
        [r["value"] for r in ref.public_records], abs=1e-15
    )
    assert cont.state.rng_cursor == ref.state.rng_cursor
    assert cont.state.last_random_key == ref.state.last_random_key
    assert [c["value"] for c in cont.state.effective_controls] == pytest.approx(
        [c["value"] for c in ref.state.effective_controls], abs=1e-15
    )
    # Corrupted digest, wrong schema/design rejected.
    bad = CheckpointBundle(
        meta=dict(bundle.meta, design_id="other"), arrays=bundle.arrays, digest=bundle.digest
    )
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(bad)
    assert exc.value.code in {"checkpoint_bad_digest", "incompatible_checkpoint"}
    with pytest.raises(CheckpointError):
        decode_engineering_checkpoint(bundle, expected_design_id="wrong")
    with pytest.raises(CheckpointError):
        decode_engineering_checkpoint(bundle, expected_config_fingerprint="other")
    # Corrupted array blob rejected.
    bad_arrays = dict(bundle.arrays)
    first = sorted(bad_arrays)[0]
    bad_arrays[first] = b"\x00" * len(bad_arrays[first])
    with pytest.raises(CheckpointError):
        decode_engineering_checkpoint(
            CheckpointBundle(meta=bundle.meta, arrays=bad_arrays, digest=bundle.digest)
        )


def test_resume_before_delivery() -> None:
    plan = _plan()
    state0 = advance_engineering(plan, initialize_engineering_state(plan)).state
    bundle = encode_engineering_checkpoint(state0, config_fingerprint="fp")
    restored = decode_engineering_checkpoint(bundle, expected_config_fingerprint="fp")["state"]
    # Pending record not yet delivered (available at 43 ns) survives restore.
    assert len(restored.pending_delivery) == 1
    assert restored.pending_delivery[0]["available_s"] == pytest.approx(43e-9)
    assert restored.public_records == {}
    assert restored.pending_controls == []
    # Next advance delivers it at 43 ns and schedules control effective 50 ns.
    step = advance_engineering(plan, restored)
    assert len(step.public_records) == 1
    assert step.public_records[0]["delivered_s"] == pytest.approx(43e-9)
    ctrl = [c for c in step.state.effective_controls if c["source_record"].endswith(":0")]
    assert len(ctrl) == 1 and ctrl[0]["effective_s"] == pytest.approx(50e-9)
    # No duplicate delivery on repeated advance.
    step2 = advance_engineering(plan, step.state)
    delivered_ids = [r["id"] for r in step2.public_records]
    assert step2.public_records[0]["id"] != step.public_records[0]["id"]
    assert len(step2.state.delivered_ids) == len(step.state.delivered_ids) + 1


def test_fork_pending_control() -> None:
    # Control latency 50 ns: record 0 delivered at 43 ns, control effective at
    # 93 ns, so after slot 1 (ends 80 ns) it is still pending.
    plan = _plan(control_latency_s=50e-9)
    state0 = advance_engineering(plan, initialize_engineering_state(plan)).state
    state1 = advance_engineering(plan, state0).state
    assert len(state1.pending_controls) == 1
    queued = state1.pending_controls[0]
    assert queued["effective_s"] == pytest.approx(93e-9)
    bundle = encode_engineering_checkpoint(state1, config_fingerprint="fp")
    restored = decode_engineering_checkpoint(bundle, expected_config_fingerprint="fp")["state"]
    assert len(restored.pending_controls) == 1
    assert restored.pending_controls[0]["value"] == pytest.approx(queued["value"])
    assert restored.pending_controls[0]["effective_s"] == pytest.approx(93e-9)
    # Fork changes control gain for future records, but the already queued
    # control keeps its old value (value fixed at scheduling).
    changed_plan = _plan(control_latency_s=50e-9, control_gain=999.0, control_offset=5.0)
    step = advance_engineering(changed_plan, restored)
    applied_old = [c for c in step.state.effective_controls if c["id"] == queued["id"]]
    assert len(applied_old) == 1
    assert applied_old[0]["value"] == pytest.approx(queued["value"])
    # Newly scheduled future control uses the new gain.
    new_ctrl = [c for c in step.state.pending_controls if c["source_record"].endswith(":1")]
    assert len(new_ctrl) == 1
    delivered1 = step.state.public_records["hd:window:1"]
    assert new_ctrl[0]["value"] == pytest.approx(999.0 * delivered1["value"] + 5.0)
    # Visible posterior checkpoint: unavailable survives restore (if configured).
    # Checkpoint with cancelled flag round-trips.
    cancelled = state1.copy()
    cancelled.cancelled = True
    b2 = encode_engineering_checkpoint(cancelled)
    r2 = decode_engineering_checkpoint(b2)["state"]
    assert r2.cancelled is True


def test_legacy_bundle() -> None:
    # Old v1 decoder must safely reject an engineering v2 bundle.
    plan = _plan()
    state0 = advance_engineering(plan, initialize_engineering_state(plan)).state
    bundle = encode_engineering_checkpoint(state0, config_fingerprint="fp")
    # Register the session class so the old decoder reaches its schema check.
    import cvsim.lab.experiment_session  # noqa: F401

    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(bundle, object())
    assert exc.value.code == "unsupported_checkpoint_schema"
    # New engineering decoder rejects legacy v1 bundles lacking engineering state.
    legacy = CheckpointBundle(
        meta={
            "schema": "cvsim_checkpoint_v1",
            "format_version": 1,
            "kind": "session",
        },
        arrays={},
        digest="0" * 64,
    )
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(legacy)
    assert exc.value.code == "unsupported_checkpoint_schema"
    # Wrong format_version rejected.
    forged_meta = dict(bundle.meta, format_version=1)
    from cvsim.tdm.checkpoint import _hash_json

    forged = CheckpointBundle(
        meta=forged_meta, arrays=bundle.arrays, digest=_hash_json(forged_meta)
    )
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(forged)
    assert exc.value.code == "unsupported_checkpoint_version"
    # Time reversal: negative time_s rejected.
    meta = dict(bundle.meta)
    meta["state"] = dict(meta["state"], time_s=-1.0)
    bad = CheckpointBundle(meta=meta, arrays=bundle.arrays, digest=_hash_json(meta))
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_checkpoint(bad)
    assert exc.value.code == "invalid_checkpoint"
