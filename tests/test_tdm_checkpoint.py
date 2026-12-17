"""B4 checkpoint codec: boundaries, pending moments, zero modes and rejection."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from cvsim.lab.experiment_session import advance, finish_session, open_session
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.checkpoint import (
    CheckpointBundle,
    CheckpointError,
    decode_checkpoint,
    encode_checkpoint,
)
from cvsim.tdm.network import Connection, Network, coherent_source, delay, homodyne
from cvsim.tdm.network_io import dump_design, parse_design

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p4"
ROOT = Path(__file__).resolve().parent.parent


def _raw_from_network(network, design_id: str, settings: dict | None = None) -> dict:
    from tests.test_lab_network_run import _network_to_raw

    base = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "full",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 7,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    if settings:
        base.update({k: v for k, v in settings.items() if k != "observe"})
    return _network_to_raw(network, design_id=design_id, run_defaults=base)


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
            Connection(("sa", "out"), ("dly_a", "in")),
            Connection(("dly_a", "out"), ("hda", "in")),
            Connection(("sb", "out"), ("dly_b", "in")),
            Connection(("dly_b", "out"), ("hdb", "in")),
        ),
        name="dual-delay",
    )


def _advance_until(session, predicate, *, unit="event", limit=1000):
    guard = 0
    while not predicate(session):
        if session.done:
            raise AssertionError("session settled before reaching target cursor")
        session = advance(session, unit=unit).session
        guard += 1
        if guard > limit:
            raise AssertionError("too many transitions")
    return session


def _run_to_end(session):
    while not session.done:
        session = advance(session, unit="slot").session
    if session.phase == "settled":
        session = finish_session(session, "completed").session
    return session


def _assert_sessions_equal(a, b) -> None:
    assert a.setting_index == b.setting_index
    assert a.setting_name == b.setting_name
    assert a.phase == b.phase
    assert a.completed_slots == b.completed_slots
    assert a.acquired_slots == b.acquired_slots
    assert a.finalized == b.finalized
    assert a.settled == b.settled
    assert a.cancel_reason == b.cancel_reason
    assert a.drain_cutoff == b.drain_cutoff
    assert a.record_indices == b.record_indices
    assert a.moment_indices == b.moment_indices
    assert a.last_retained == b.last_retained
    assert a.identity == b.identity
    sa, sb = a.run_state, b.run_state
    assert (sa.slot, sa.event_index, sa.slot_open) == (sb.slot, sb.event_index, sb.slot_open)
    assert sa.active_peak == sb.active_peak
    assert sa.drain_from == sb.drain_from
    assert sa.container_peaks == sb.container_peaks
    assert sa.run_kind == sb.run_kind
    assert sa.query_version == sb.query_version
    assert set(sa.readouts) == set(sb.readouts)
    for key, value in sa.readouts.items():
        assert complex(value) == pytest.approx(complex(sb.readouts[key]), abs=1e-15)
    assert set(sa.consumed) == set(sb.consumed)
    assert sa.delay_available == sb.delay_available
    assert sa.named_outputs == sb.named_outputs
    assert sa.pending_controls == sb.pending_controls
    assert sa.logs == sb.logs
    assert set(sa.slices) == set(sb.slices)
    assert tuple(sa.tdm.mode_ids) == tuple(sb.tdm.mode_ids)
    assert tuple(sa.tdm.in_flight) == tuple(sb.tdm.in_flight)
    assert sa.tdm._retired_below == sb.tdm._retired_below
    assert sa.tdm._sequence == sb.tdm._sequence
    assert sa.tdm.records == sb.tdm.records
    np.testing.assert_array_equal(sa.tdm.state.V, sb.tdm.state.V)
    np.testing.assert_array_equal(sa.tdm.state.rbar, sb.tdm.state.rbar)
    if sa.moment_state is not None:
        assert set(sa.moment_state.pending) == set(sb.moment_state.pending)
        for key in sa.moment_state.pending:
            wa, wb = sa.moment_state.pending[key], sb.moment_state.pending[key]
            np.testing.assert_array_equal(wa.mean, wb.mean)
            np.testing.assert_array_equal(wa.covariance, wb.covariance)
            np.testing.assert_array_equal(wa.cross, wb.cross)
            assert set(wa.contributions) == set(wb.contributions)
            for ckey in wa.contributions:
                np.testing.assert_array_equal(wa.contributions[ckey], wb.contributions[ckey])
            assert wa.required_keys == wb.required_keys
        assert len(sa.moment_state.results) == len(sb.moment_state.results)
    if sa.process_state is not None:
        assert sb.process_state is not None
        assert sa.process_state.fingerprint == sb.process_state.fingerprint
        assert dict(sa.process_state.memory) == dict(sb.process_state.memory)
        assert dict(sa.process_state.cached_values) == dict(sb.process_state.cached_values)


def test_restart_at_four_event_boundaries(tmp_path: Path) -> None:
    from tests.tdm_helpers import feedforward_measure_network

    # Boundary 1: mid-slot after a delay write.
    raw1 = _raw_from_network(_dual_delay_network(), "ckpt-delay")
    prepared1 = prepare_run(parse_design(raw1), None)
    plan1 = prepared1.setting_runs[0].plan
    delay_index = next(i for i, e in enumerate(plan1.events) if e.kind == "delay")
    session1 = open_session(prepared1, None, {})
    session1 = _advance_until(
        session1,
        lambda s: (
            s.run_state.slot == 0
            and s.run_state.slot_open
            and s.run_state.event_index == delay_index + 1
        ),
        unit="event",
    )
    assert session1.run_state.slot_open is True
    assert session1.run_state.event_index < len(plan1.events)

    # Boundary 2: measurement committed mid-slot, control pending for slot 2.
    from cvsim.tdm.network import Connection, keep, vacuum_source

    ff_base = feedforward_measure_network(visible_after=1, control_delay=1)
    ff_net = Network(
        instances=ff_base.instances + (vacuum_source("z_src"), keep("zz")),
        connections=ff_base.connections + (Connection(("z_src", "out"), ("zz", "in")),),
        name="ckpt-ff",
    )
    raw2 = _raw_from_network(
        ff_net,
        "ckpt-ff",
        {"acquisition_slots": 5},
    )
    prepared2 = prepare_run(parse_design(raw2), None)
    plan2 = prepared2.setting_runs[0].plan
    hy_index = next(i for i, e in enumerate(plan2.events) if e.instance == "hy")
    session2 = open_session(prepared2, None, {})
    session2 = _advance_until(
        session2,
        lambda s: (
            s.run_state.slot == 0
            and s.run_state.slot_open
            and s.run_state.event_index == hy_index + 1
        ),
        unit="event",
    )
    assert plan2.readout_key(0, "hy") in session2.run_state.readouts
    assert any(entry.target_slot == 2 for entry in session2.run_state.pending_controls)

    # Boundary 3: slot 1 finished, queued control not yet effective until slot 2.
    session3 = _advance_until(
        session2,
        lambda s: s.run_state.slot == 1 and not s.run_state.slot_open and s.completed_slots == 2,
        unit="slot",
    )
    assert any(
        entry.target_slot == 2 and entry.effective_slot == 2
        for entry in session3.run_state.pending_controls
    )

    # Boundary 4: regular slot-end with bounded history and retired tombstones.
    raw4 = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    prepared4 = prepare_run(parse_design(raw4), None)
    session4 = open_session(prepared4, None, {})
    session4 = advance(session4, unit="slot").session
    assert session4.run_state.slot == 0 and not session4.run_state.slot_open

    cases = [
        (session1, prepared1),
        (session2, prepared2),
        (session3, prepared2),
        (session4, prepared4),
    ]
    for boundary, (session, prepared) in enumerate(cases, start=1):
        bundle = encode_checkpoint(session)
        path = tmp_path / f"boundary-{boundary}.ckpt"
        path.write_bytes(bundle.to_bytes())
        loaded = CheckpointBundle.from_bytes(path.read_bytes())
        decoded = decode_checkpoint(loaded, prepared)
        _assert_sessions_equal(decoded, session)
        # Continue both original and restored sessions to completion.
        ended_a = _run_to_end(session)
        ended_b = _run_to_end(decoded)
        assert ended_a.phase == ended_b.phase == "completed"
        assert len(ended_a.record_indices) == len(ended_b.record_indices)
        assert len(ended_a.moment_indices) == len(ended_b.moment_indices)
        np.testing.assert_allclose(
            ended_a.run_state.tdm.state.V, ended_b.run_state.tdm.state.V, atol=1e-12
        )
        np.testing.assert_allclose(
            ended_a.run_state.tdm.state.rbar, ended_b.run_state.tdm.state.rbar, atol=1e-12
        )
        assert (
            end_records_json := json.dumps(
                [dict(item) for item in ended_b.record_indices], allow_nan=False
            )
        )
        # Restored session state must be fresh objects, not shared arrays.
        assert not np.shares_memory(decoded.run_state.tdm.state.V, session.run_state.tdm.state.V)


def test_restart_in_new_process(tmp_path: Path) -> None:
    raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    prepared = prepare_run(parse_design(raw), None)
    session = open_session(prepared, None, {})
    session = _advance_until(
        session,
        lambda s: s.completed_slots == 2,
        unit="slot",
    )
    bundle_path = tmp_path / "state.ckpt"
    bundle_path.write_bytes(encode_checkpoint(session).to_bytes())
    design_path = tmp_path / "design.json"
    design_path.write_text(json.dumps(dump_design(prepared.design)), encoding="utf-8")
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(prepared.settings), encoding="utf-8")
    script_path = tmp_path / "resume_child.py"
    script_path.write_text(
        """
import json, sys
from pathlib import Path
from cvsim.lab.experiment_session import open_session, advance, finish_session
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.checkpoint import CheckpointBundle, decode_checkpoint
from cvsim.tdm.network_io import parse_design

tmp = Path(sys.argv[1])
design = parse_design(json.loads((tmp / "design.json").read_text(encoding="utf-8")))
settings = json.loads((tmp / "settings.json").read_text(encoding="utf-8"))
prepared = prepare_run(design, settings)
bundle = CheckpointBundle.from_bytes((tmp / "state.ckpt").read_bytes())
session = decode_checkpoint(bundle, prepared)
t = advance(session, unit="slot")
session = t.session
while not session.done:
    session = advance(session, unit="slot").session
if session.phase == "settled":
    session = finish_session(session, "completed").session
print(json.dumps({
    "phase": session.phase,
    "records": len(session.record_indices),
    "slots": session.completed_slots,
}))
""",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, str(script_path), str(tmp_path)],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    ended = _run_to_end(session)
    assert result["phase"] == "completed"
    assert result["slots"] == ended.completed_slots
    assert result["records"] == len(ended.record_indices)


def test_pending_joint_moment_survives_restart() -> None:
    raw = {
        "schema": "optical_network_v1",
        "design_id": "ckpt-moment",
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
                    "id": "s",
                    "kind": "squeezed",
                    "params": {"r": 0.4, "phi": 0.1},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "d",
                    "kind": "displace",
                    "params": {"alpha": [0.3, 0.0]},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "hd",
                    "kind": "homodyne",
                    "params": {"phi": 0.0},
                    "basis": "discrete_orthogonal",
                },
            ],
            "connections": [
                {"id": "c1", "source": ["s", "out"], "target": ["d", "in"]},
                {"id": "c2", "source": ["d", "out"], "target": ["hd", "in"]},
            ],
            "external_ports": [],
        },
        "layout": {"nodes": {}},
        "observations": {
            "targets": [
                {
                    "name": "late",
                    "unit": "raw",
                    "terms": [
                        {"instance": "hd", "port": "out", "offset": 0, "weight": 1.0},
                        {"instance": "hd", "port": "out", "offset": 3, "weight": 0.5},
                    ],
                }
            ],
            "start_slot": 0,
            "xingqi": None,
        },
        "run_defaults": {
            "mode": "theory",
            "warmup_slots": 0,
            "acquisition_slots": 3,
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
    session = open_session(prepared, None, {})
    session = _advance_until(session, lambda s: s.completed_slots == 2, unit="slot")
    pending = session.run_state.moment_state.pending
    assert pending
    key = next(iter(pending))
    window = pending[key]
    assert window.required_keys
    bundle = encode_checkpoint(session)
    decoded = decode_checkpoint(CheckpointBundle.from_bytes(bundle.to_bytes()), prepared)
    _assert_sessions_equal(decoded, session)
    decoded_window = decoded.run_state.moment_state.pending[key]
    np.testing.assert_array_equal(decoded_window.cross, window.cross)
    assert decoded_window.required_keys == window.required_keys
    a = _run_to_end(session)
    b = _run_to_end(decoded)
    assert len(a.moment_indices) == len(b.moment_indices)
    assert a.moment_indices == b.moment_indices
    # Cross terms affect final result numerically.
    results_a = a.run_state.moment_state.results
    results_b = b.run_state.moment_state.results
    assert len(results_a) == len(results_b)
    for ra, rb in zip(results_a, results_b, strict=True):
        np.testing.assert_allclose(ra.mean, rb.mean, atol=1e-12, equal_nan=True)
        np.testing.assert_allclose(ra.covariance, rb.covariance, atol=1e-12, equal_nan=True)
        assert ra.reason == rb.reason
    assert b.moment_indices
    assert all(item["reason"] == "incomplete" for item in b.moment_indices)


def test_zero_modes_and_retired_ids() -> None:
    network = Network(
        instances=(
            coherent_source("s", 0.4),
            homodyne("hd", 0.0),
        ),
        connections=(Connection(("s", "out"), ("hd", "in")),),
        name="zero-mode",
    )
    raw = _raw_from_network(
        network,
        "ckpt-zero",
        {"acquisition_slots": 3, "history": "bounded"},
    )
    prepared = prepare_run(parse_design(raw), {"observe": []})
    session = advance(open_session(prepared, None, {}), unit="slot").session
    tdm = session.run_state.tdm
    assert tdm.nmode == 0
    assert tdm.order == []
    assert tdm.state.V.shape == (0, 0) and tdm.state.rbar.shape == (0,)
    assert tdm._retired_below >= 1
    bundle = encode_checkpoint(session)
    decoded = decode_checkpoint(CheckpointBundle.from_bytes(bundle.to_bytes()), prepared)
    _assert_sessions_equal(decoded, session)
    assert decoded.run_state.tdm.nmode == 0
    assert decoded.run_state.tdm._retired_below == tdm._retired_below
    a = _run_to_end(session)
    b = _run_to_end(decoded)
    assert [dict(item) for item in a.record_indices] == [dict(item) for item in b.record_indices]
    # Full history keeps retired tombstones; they survive restart.
    raw_full = _raw_from_network(
        network,
        "ckpt-full-zero",
        {"acquisition_slots": 2, "history": "full"},
    )
    prepared_full = prepare_run(parse_design(raw_full), {"observe": []})
    full_session = advance(open_session(prepared_full, None, {}), unit="slot").session
    tombstones = [
        record
        for record in full_session.run_state.tdm.records.values()
        if record.status == "consumed"
    ]
    assert tombstones
    decoded_full = decode_checkpoint(
        CheckpointBundle.from_bytes(encode_checkpoint(full_session).to_bytes()), prepared_full
    )
    _assert_sessions_equal(decoded_full, full_session)
    assert decoded_full.run_state.tdm.records == full_session.run_state.tdm.records


def test_tampered_or_incompatible_checkpoint_rejected() -> None:
    raw = json.loads((FIXTURES / "two_path_v1.json").read_text(encoding="utf-8"))
    prepared = prepare_run(parse_design(raw), None)
    session = advance(open_session(prepared, None, {}), unit="slot").session
    bundle = encode_checkpoint(session)
    arrays = dict(bundle.arrays)
    first_name = sorted(arrays)[0]
    tampered = bytearray(arrays[first_name])
    tampered[0] ^= 0xFF
    arrays[first_name] = bytes(tampered)
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(
            CheckpointBundle(meta=bundle.meta, arrays=arrays, digest=bundle.digest), prepared
        )
    assert exc.value.code == "checkpoint_bad_array_digest"
    # Bad top-level digest.
    with pytest.raises(CheckpointError) as exc2:
        decode_checkpoint(
            CheckpointBundle(meta=bundle.meta, arrays=bundle.arrays, digest="0" * 64), prepared
        )
    assert exc2.value.code == "checkpoint_bad_digest"
    # Tampered metadata rejected by digest.
    meta0 = json.loads(bundle.to_bytes())["meta"]
    meta2 = json.loads(json.dumps(meta0))
    meta2["session"]["phase"] = "completed"
    with pytest.raises(CheckpointError) as exc3:
        decode_checkpoint(
            CheckpointBundle(meta=meta2, arrays=bundle.arrays, digest=bundle.digest), prepared
        )
    assert exc3.value.code == "checkpoint_bad_digest"

    def resigned(meta: dict) -> CheckpointBundle:
        blob = json.dumps(meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
        return CheckpointBundle(meta=meta, arrays=bundle.arrays, digest=digest)

    # Oversized declared shape rejected before allocation.
    meta_big = json.loads(json.dumps(meta0))
    spec = meta_big["array_specs"][first_name]
    spec["shape"] = [10**9]
    spec["nbytes"] = 8 * 10**9
    with pytest.raises(CheckpointError) as exc4:
        decode_checkpoint(resigned(meta_big), prepared)
    assert exc4.value.code == "checkpoint_too_large"
    # Out-of-range slot index in a readout key rejected.
    meta_idx = json.loads(json.dumps(meta0))
    meta_idx["run_state"]["tdm"]["order"][0][2] = -1
    with pytest.raises(CheckpointError) as exc5:
        decode_checkpoint(resigned(meta_idx), prepared)
    assert exc5.value.code == "invalid_checkpoint"
    # Unknown schema / version.
    meta_schema = json.loads(json.dumps(meta0))
    meta_schema["schema"] = "future_checkpoint_v9"
    with pytest.raises(CheckpointError) as exc6:
        decode_checkpoint(resigned(meta_schema), prepared)
    assert exc6.value.code == "unsupported_checkpoint_schema"
    # Incompatible config (different slots/seed) is rejected with affected items.
    raw_other = json.loads(json.dumps(raw))
    raw_other["run_defaults"]["acquisition_slots"] = 9
    other_prepared = prepare_run(parse_design(raw_other), None)
    with pytest.raises(CheckpointError) as exc7:
        decode_checkpoint(bundle, other_prepared)
    assert exc7.value.code == "incompatible_checkpoint"
    assert exc7.value.details.get("mismatches")
    # Corrupted outer bytes rejected.
    with pytest.raises(CheckpointError):
        CheckpointBundle.from_bytes(b"not-json")
    with pytest.raises(CheckpointError):
        CheckpointBundle.from_bytes(b"{}")
