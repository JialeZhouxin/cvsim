"""P4 acceptance checks: long dual-axis recovery and six-path retained state."""

from __future__ import annotations

from typing import Any

import numpy as np

from cvsim.lab.experiment_session import (
    advance,
    finish_session,
    open_session,
)
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.checkpoint import CheckpointBundle, decode_checkpoint, encode_checkpoint
from cvsim.tdm.network_io import parse_design
from cvsim.tdm.xingqi import xingqi_nullifier_db
from tests.tdm_helpers import six_path_network
from tests.test_lab_network_run import _network_to_raw


def _roundtrip(session: Any, prepared: Any) -> Any:
    bundle = encode_checkpoint(session)
    return decode_checkpoint(CheckpointBundle.from_bytes(bundle.to_bytes()), prepared)


def _run_xingqi_long(interrupt: bool) -> dict[str, Any]:
    from tests.test_lab_network_run import _xingqi_raw

    raw = _xingqi_raw("baseline")
    prepared = prepare_run(parse_design(raw), {"quadratures": ["x", "p"]})
    session = open_session(prepared, None, {"setting": "x"})
    results: dict[str, Any] = {}
    last_index = len(prepared.setting_runs) - 1
    did_129 = False
    did_axis = False
    total_completed: dict[str, int] = {}
    while True:
        if session.settled and session.setting_index == last_index:
            transition = finish_session(session, "completed")
            for result in transition.moment_results:
                results[result["query"]] = result
            session = transition.session
            total_completed[session.setting_name] = session.completed_slots
            break
        if (
            interrupt
            and session.setting_name == "x"
            and session.completed_slots == 129
            and not did_129
        ):
            session = _roundtrip(session, prepared)
            did_129 = True
        if (
            interrupt
            and session.setting_name == "p"
            and session.phase in ("not_started", "warmup", "acquisition")
            and session.completed_slots == 0
            and not did_axis
        ):
            session = _roundtrip(session, prepared)
            did_axis = True
        transition = advance(session, unit="slot")
        for result in transition.moment_results:
            results[result["query"]] = result
        session = transition.session
        if session.phase == "settled":
            total_completed[session.setting_name] = session.completed_slots
    return {
        "session": session,
        "results": results,
        "completed": total_completed,
        "prepared": prepared,
    }


def test_v10b_v14b_four_path_long_arm_resume_matches_reference() -> None:
    from tests.test_p0_xingqi_reference import _case

    reference = _run_xingqi_long(False)
    resumed = _run_xingqi_long(True)
    assert resumed["completed"] == {"x": 257, "p": 257}
    assert resumed["session"].phase == "completed"
    assert set(resumed["results"]) == set(reference["results"])
    db_axis: dict[str, float] = {}
    for quadrature in ("x", "p"):
        qname = f"xingqi_{quadrature}_nullifiers"
        got = resumed["results"][qname]
        ref = reference["results"][qname]
        assert got["valid"] is True
        assert got["start_slot"] == 128 and got["end_slot"] == 257
        np.testing.assert_allclose(got["mean"], ref["mean"], atol=1e-12, rtol=0)
        np.testing.assert_allclose(got["covariance"], ref["covariance"], atol=1e-12, rtol=0)
        compact_cov = np.asarray(got["covariance"], dtype=float)
        for name, variance in zip(got["target_names"], np.diag(compact_cov), strict=True):
            db_axis[name] = xingqi_nullifier_db(float(variance))
    ordered = [
        db_axis["delta_p_1"],
        db_axis["delta_x_1"],
        db_axis["delta_p_2"],
        db_axis["delta_x_2"],
    ]
    np.testing.assert_allclose(
        ordered, _case("baseline")["expected"]["nullifier_db"], atol=1e-10, rtol=0
    )


def _run_six(interrupt: bool) -> tuple[Any, list[dict[str, Any]]]:
    raw = _network_to_raw(
        six_path_network(),
        design_id="six",
        run_defaults={
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 8,
            "history": "full",
            "budget_bytes": 64 * 1024 * 1024,
            "seed": 3,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    )
    prepared = prepare_run(parse_design(raw), None)
    session = open_session(prepared, None, {})
    records: list[dict[str, Any]] = []
    did = False
    while True:
        if session.settled:
            transition = finish_session(session, "completed")
            records.extend(transition.records)
            session = transition.session
            break
        if interrupt and session.completed_slots == 4 and not did:
            session = _roundtrip(session, prepared)
            did = True
        transition = advance(session, unit="slot")
        records.extend(transition.records)
        session = transition.session
    return session, records


def test_v14b_six_path_retained_state_survives_resume() -> None:
    ref_session, ref_records = _run_six(False)
    got_session, got_records = _run_six(True)
    assert ref_session.phase == "completed" and got_session.phase == "completed"
    assert len(ref_records) == len(got_records) == 16
    assert got_records == ref_records
    assert got_session.last_retained == ref_session.last_retained
    assert got_session.last_retained is not None
    assert got_session.last_retained["ordering"] == ref_session.last_retained["ordering"]
    assert got_session.run_state.active_peak == ref_session.run_state.active_peak == 22
    assert len(got_session.run_state.tdm.order) == 18
    assert len(got_session.last_retained["mode_keys"]) == 16
    assert got_session.run_state.container_peaks == ref_session.run_state.container_peaks
