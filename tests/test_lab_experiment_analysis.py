"""P7A read-only waveform re-windowing tests (V11a window part, V14b)."""

from __future__ import annotations

import copy
import json
import random
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from cvsim.lab import engineering_run as engineering_run_module
from cvsim.lab import experiment_analysis, experiment_session
from cvsim.lab.experiment_analysis import (
    AnalysisError,
    analyze_windows,
    normalize_windows,
    resolve_analysis_source,
)
from cvsim.lab.experiment_branch import fork_branch
from cvsim.lab.experiment_commands import configure_default_service, reset_default_service
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.server import app
from cvsim.tdm import digitizer as digitizer_module
from cvsim.tdm import engineering_runtime as runtime_module
from cvsim.tdm import response as response_module

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9

client = TestClient(app)


def _doc(*, windows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    if windows is not None:
        doc["engineering"]["windows"] = windows
    return doc


def _settings(slots: int = 6, *, warmup: int = 0, repeat: int = 0) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": warmup,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": repeat,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def _prepared(
    tmp_path: Path,
    *,
    exp_id: str = "p7-readonly",
    slots: int = 6,
    retain: bool = True,
    windows: list[dict[str, Any]] | None = None,
    warmup: int = 0,
    repeat: int = 0,
    store: ExperimentStore | None = None,
):
    doc = _doc(windows=windows)
    if not retain:
        doc["engineering"]["storage"]["retain_waveforms"] = False
    run = engineering_run_module.prepare_engineering_run(
        doc["project"],
        _settings(slots, warmup=warmup, repeat=repeat),
        None,
        None,
        doc["engineering"],
    )
    own_store = store is None
    if store is None:
        store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = experiment_session.open_session(run)
    transitions: list[experiment_session.Transition] = []
    for _ in range(slots):
        transition = experiment_session.advance(session)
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
        transitions.append(transition)
    return store, run, transitions


def _independent_window(block: dict[str, Any], a_abs: float, b_abs: float) -> float:
    samples = block["samples"]
    times = [float(t) for t in samples["times_s"]]
    recon = [float(v) for v in samples["reconstructed_v"]]
    inside = [i for i, t in enumerate(times) if a_abs <= t < b_abs]
    edges = [a_abs]
    for left, right in zip(inside[:-1], inside[1:], strict=True):
        edges.append(0.5 * (times[left] + times[right]))
    edges.append(b_abs)
    total = 0.0
    for pos, idx in enumerate(inside):
        total += ((edges[pos + 1] - edges[pos]) / (b_abs - a_abs)) * recon[idx]
    return total


def _window_results(store: ExperimentStore, exp_id: str) -> dict[tuple[int, str], dict[str, Any]]:
    out: dict[tuple[int, str], dict[str, Any]] = {}
    cursor = None
    while True:
        page = store.query_results(exp_id, "main", kind="window", limit=1000, cursor=cursor)
        for row in page["rows"]:
            payload = row["payload"]
            slot = int(round(float(payload["start_s"]) / PERIOD))
            out[(slot, str(payload["name"]))] = row
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    return out


def _snapshot(store: ExperimentStore, exp_id: str) -> dict[str, Any]:
    branch = store.get_branch("main", exp_id)
    stats = store.stats()
    commits = store._execute(
        "SELECT commit_id, version, result_rows FROM commits ORDER BY order_index"
    ).fetchall()
    results = store._execute("SELECT COUNT(*) AS c FROM results").fetchone()["c"]
    blocks = store._execute("SELECT COUNT(*) AS c FROM waveform_blocks").fetchone()["c"]
    return {
        "branch": dict(branch),
        "stats": stats,
        "commits": [(r["commit_id"], r["version"], r["result_rows"]) for r in commits],
        "results": int(results),
        "blocks": int(blocks),
    }


def test_rewindow_is_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    windows = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}]
    store, _run, _ = _prepared(tmp_path, slots=6, windows=windows)
    before = _snapshot(store, "p7-readonly")
    np_state = np.random.get_state()
    py_state = random.getstate()

    def forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read-only re-windowing must not call physical recomputation")

    monkeypatch.setattr(engineering_run_module, "advance_lab_engineering", forbid)
    monkeypatch.setattr(engineering_run_module, "_process_slot_waveform", forbid)
    monkeypatch.setattr(digitizer_module, "digitize", forbid)
    monkeypatch.setattr(response_module, "advance_response", forbid)
    monkeypatch.setattr(response_module, "initialize_response", forbid)
    monkeypatch.setattr(runtime_module, "advance_engineering", forbid)
    monkeypatch.setattr(experiment_session, "advance", forbid)
    monkeypatch.setattr(
        experiment_analysis,
        "reextract_window_rows",
        experiment_analysis.reextract_window_rows,
    )

    source = resolve_analysis_source(
        store,
        "p7-readonly",
        "main",
        {"detector": "hd", "slot_start": 2, "slot_stop": 6},
    )
    assert source.setting == "default"
    assert source.repeat == 0
    assert source.slot_period_s == pytest.approx(PERIOD)
    assert source.clock["period_s"] == pytest.approx(1e-9)
    assert source.calibration_version == "synthetic-v1"
    assert source.unit == "voltage"
    assert [b["slot"] for b in source.blocks] == [2, 3, 4]
    # Slot 5 is processed but its record is still pending delivery (45 ns).
    assert source.coverage[5]["status"] == "missing"
    assert source.coverage[5]["reason"] == "waveform_not_delivered"

    # Re-extracting the original window reproduces the saved result.
    same = analyze_windows(
        store,
        source,
        [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}],
    )
    assert same.read_only is True
    assert len(same.rows) == 3
    saved = _window_results(store, "p7-readonly")
    blocks = {(b["slot"], b["detector"]): b["payload"] for b in source.blocks}
    for row in same.rows:
        slot = row["slot"]
        w = row["windows"][0]
        original = saved[(slot, "full")]["payload"]
        assert w["original_valid"] is True
        assert w["original"] == pytest.approx(original["value"], abs=1e-15)
        independent = _independent_window(blocks[(slot, "hd")], slot * PERIOD, (slot + 1) * PERIOD)
        assert w["new"] == pytest.approx(independent, abs=1e-12)
        assert w["difference"] == pytest.approx(0.0, abs=1e-12)
        assert w["weights"] == pytest.approx(original["weights"], abs=1e-15)

    # A changed window pairs with the original single window and gives a new
    # value equal to an independent weighted integration.
    changed = analyze_windows(
        store,
        source,
        [{"name": "inner", "start_s": 10e-9, "stop_s": 30e-9}],
    )
    for row in changed.rows:
        slot = row["slot"]
        w = row["windows"][0]
        independent = _independent_window(
            blocks[(slot, "hd")], slot * PERIOD + 10e-9, slot * PERIOD + 30e-9
        )
        assert w["new"] == pytest.approx(independent, abs=1e-12)
        assert w["original"] == pytest.approx(saved[(slot, "full")]["payload"]["value"], abs=1e-15)
        assert w["original_window"]["name"] == "full"
        assert w["difference"] == pytest.approx(w["new"] - w["original"], abs=1e-15)
        assert w["difference"] != pytest.approx(0.0, abs=1e-9)
    assert changed.summary["windows"]["inner"]["paired_valid_count"] == 3
    assert changed.summary["windows"]["inner"]["mean_difference"] is not None
    assert changed.summary["coverage_complete"] is False
    assert changed.summary["missing_reasons"] == {"waveform_not_delivered": 1}

    # Nothing physical or persistent changed: commits, cursor, RNG, blocks.
    after = _snapshot(store, "p7-readonly")
    assert after["branch"] == before["branch"]
    assert after["stats"] == before["stats"]
    assert after["commits"] == before["commits"]
    assert after["results"] == before["results"]
    assert after["blocks"] == before["blocks"]
    assert random.getstate() == py_state
    np_after = np.random.get_state()
    assert np_after[0] == np_state[0]
    assert np.array_equal(np_after[1], np_state[1])
    assert np_after[2:] == np_state[2:]


def test_rewindow_scopes_lineage_setting_and_repeat(tmp_path: Path) -> None:
    windows = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    store, run, transitions = _prepared(tmp_path, slots=4, windows=windows)
    main_branch = store.get_branch("main", "p7-readonly")
    main_head_commit = main_branch["commit_id"]
    main_lineage = store.resolve_lineage("p7-readonly", "main")["lineage"]
    assert len(main_lineage) == 4
    fork_parent_commit = main_lineage[1]["commit_id"]  # after slot 1 (slot 2 not yet produced)

    # Another experiment with the same detector/block names is never mixed in.
    store2, _, _ = _prepared(tmp_path, exp_id="other-exp", slots=2, windows=windows)
    source = resolve_analysis_source(
        store,
        "p7-readonly",
        "main",
        {"detector": "hd", "slot_start": 0, "slot_stop": 4},
    )
    assert {b["commit_id"] for b in source.blocks}.issubset(
        {item["commit_id"] for item in store.resolve_lineage("p7-readonly", "main")["lineage"]}
    )
    other_commits = {
        item["commit_id"] for item in store2.resolve_lineage("other-exp", "main")["lineage"]
    }
    assert not ({b["commit_id"] for b in source.blocks} & other_commits)
    assert store2.stats()["waveform_blocks"] > 0

    # Fork a sibling branch and advance it one slot; its rewritten slot block
    # (same "hd:slot:2" name) must not leak into the main lineage.
    fork = fork_branch(
        {
            "experiment_id": "p7-readonly",
            "branch_id": main_branch["branch_id"],
            "commit_id": fork_parent_commit,
        },
        store=store,
    )
    parent_session = store.load_committed(fork.branch_id, fork.commit_id)
    fork_transition = None
    for _ in range(2):  # slot 2 closes, then slot 3 closes and delivers slot 2
        fork_transition = experiment_session.advance(parent_session)
        parent_session = fork_transition.session
        branch_fork = store.get_branch(fork.branch_id, "p7-readonly")
        store.commit(
            {
                "experiment_id": "p7-readonly",
                "branch_id": branch_fork["branch_id"],
                "commit_id": branch_fork["commit_id"],
                "version": branch_fork["version"],
            },
            fork_transition,
        )
    fork_commit = store.get_branch(fork.branch_id, "p7-readonly")["commit_id"]
    assert fork_transition is not None and fork_transition.engineering is not None
    assert [w["slot"] for w in fork_transition.engineering["waveforms"]] == [2]
    source_main = resolve_analysis_source(
        store,
        "p7-readonly",
        "main",
        {"detector": "hd", "slot_start": 2, "slot_stop": 3},
    )
    assert len(source_main.blocks) == 1
    assert source_main.blocks[0]["commit_id"] == main_lineage[3]["commit_id"]
    assert source_main.blocks[0]["commit_id"] != fork_commit
    source_fork = resolve_analysis_source(
        store,
        "p7-readonly",
        fork.branch_id,
        {"detector": "hd", "slot_start": 2, "slot_stop": 3},
    )
    assert len(source_fork.blocks) == 1
    assert source_fork.blocks[0]["commit_id"] == fork_commit
    # Requesting the main lineage at the fork commit is valid (shared ancestor);
    # the sibling-only commit is rejected as not on the main branch lineage.
    with pytest.raises(Exception) as exc:
        resolve_analysis_source(
            store,
            "p7-readonly",
            "main",
            {"detector": "hd", "slot_start": 0, "slot_stop": 1, "commit_id": fork_commit},
        )
    assert getattr(exc.value, "code", "") == "commit_not_on_branch"

    # Same block name under another measurement setting stays distinguishable
    # at the store level; the analysis entry only accepts frozen settings.
    head_fork = fork_branch(
        {
            "experiment_id": "p7-readonly",
            "branch_id": main_branch["branch_id"],
            "commit_id": main_branch["commit_id"],
        },
        store=store,
    )
    head_session = store.load_committed(main_branch["branch_id"], main_branch["commit_id"])
    sample_transition = transitions[1]
    p_session = __import__("dataclasses").replace(head_session, setting_name="p")
    p_block = copy.deepcopy(sample_transition.engineering["waveforms"][0])
    assert p_block["slot"] == 0
    from cvsim.lab.experiment_session import Transition

    p_transition = Transition(
        session=p_session,
        kind="fork",
        setting="p",
        slot=head_session.run_state.slot,
        event_index=head_session.run_state.event_index,
        slot_open=head_session.run_state.slot_open,
        completed_slots=head_session.completed_slots,
        phase=head_session.phase,
        records=(),
        moment_results=(),
        retained=None,
        finalized=head_session.finalized,
        engineering={"waveforms": [p_block]},
    )
    store.commit(
        {
            "experiment_id": "p7-readonly",
            "branch_id": head_fork.branch_id,
            "commit_id": head_fork.commit_id,
            "version": head_fork.version,
        },
        p_transition,
    )
    page_default = store.query_waveforms_bounded(
        "p7-readonly",
        head_fork.branch_id,
        device="hd",
        slot_start=0,
        slot_stop=1,
        setting="default",
    )
    page_p = store.query_waveforms_bounded(
        "p7-readonly",
        head_fork.branch_id,
        device="hd",
        slot_start=0,
        slot_stop=1,
        setting="p",
    )
    assert {b["setting"] for b in page_default["blocks"]} == {"default"}
    assert {b["setting"] for b in page_p["blocks"]} == {"p"}
    assert len(page_p["blocks"]) == 1
    assert page_p["blocks"][0]["source"]["setting"] == "p"
    assert page_p["blocks"][0]["block_id"] == page_default["blocks"][0]["block_id"]
    with pytest.raises(AnalysisError) as bad_setting:
        resolve_analysis_source(
            store,
            "p7-readonly",
            "main",
            {"detector": "hd", "slot_start": 0, "slot_stop": 1, "setting": "p"},
        )
    assert bad_setting.value.code == "unknown_setting"

    # Repeat rounds are part of the frozen source identity.
    with pytest.raises(AnalysisError) as bad_repeat:
        resolve_analysis_source(
            store,
            "p7-readonly",
            "main",
            {"detector": "hd", "slot_start": 0, "slot_stop": 1, "repeat": 3},
        )
    assert bad_repeat.value.code == "repeat_mismatch"

    # Warmup slots are absolute committed slots; an explicit range covers them.
    store_w, _, _ = _prepared(
        tmp_path, exp_id="warm-exp", slots=4, windows=windows, warmup=2
    )
    source_w = resolve_analysis_source(
        store_w, "warm-exp", "main", {"detector": "hd", "slot_start": 0, "slot_stop": 4}
    )
    assert sorted(source_w.coverage) == [0, 1, 2, 3]
    assert all(source_w.coverage[s]["status"] == "available" for s in (0, 1, 2))

    # Cross-page reads return every block exactly once with full provenance.
    store_many, _, _ = _prepared(tmp_path, exp_id="many-exp", slots=7, windows=windows)
    pages = []
    cursor = None
    while True:
        page = store_many.query_waveforms_bounded(
            "many-exp",
            "main",
            device="hd",
            slot_start=0,
            slot_stop=7,
            setting="default",
            limit=1,
            cursor=cursor,
        )
        pages.append(page)
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    assert len(pages) == 6
    all_blocks = [b for page in pages for b in page["blocks"]]
    assert [b["slot"] for b in all_blocks] == list(range(6))
    assert len({(b["slot"], b["detector"], b["commit_id"], b["block_id"]) for b in all_blocks}) == 6
    source_paged = resolve_analysis_source(
        store_many,
        "many-exp",
        "main",
        {"detector": "hd", "slot_start": 0, "slot_stop": 6, "page_size": 1},
    )
    assert source_paged.pages_fetched == 6
    assert source_paged.truncated is False
    assert [b["slot"] for b in source_paged.blocks] == list(range(6))
    # A stale cursor from another range is rejected.
    stale = pages[0]["next_cursor"]
    with pytest.raises(Exception) as stale_exc:
        store_many.query_waveforms_bounded(
            "many-exp",
            "main",
            device="hd",
            slot_start=1,
            slot_stop=7,
            setting="default",
            limit=1,
            cursor=stale,
        )
    assert stale_exc.value.code == "stale_cursor"


def test_missing_and_truncated_blocks_are_reported(tmp_path: Path) -> None:
    windows = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    # No waveform retention: every slot is reported missing, never zero-filled.
    store_nr, _, _ = _prepared(
        tmp_path, exp_id="noretain", slots=4, retain=False, windows=windows
    )
    source_nr = resolve_analysis_source(
        store_nr, "noretain", "main", {"detector": "hd", "slot_start": 0, "slot_stop": 4}
    )
    assert source_nr.blocks == ()
    assert {c["reason"] for c in source_nr.coverage.values()} == {"waveforms_not_retained"}
    report_nr = analyze_windows(
        store_nr, source_nr, [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    )
    assert report_nr.rows == ()
    assert report_nr.summary["coverage_complete"] is False
    assert report_nr.summary["missing_reasons"] == {"waveforms_not_retained": 4}
    assert report_nr.summary["windows"]["full"]["new_valid_count"] == 0

    # Retained experiment: simulate a missing archived block and a missing
    # original integral record, and a tiny block budget truncation.
    store, _, _ = _prepared(tmp_path, exp_id="gaps", slots=6, windows=windows)
    store._execute("DELETE FROM waveform_blocks WHERE slot=2 AND detector='hd'")
    # Also remove the saved original window rows for slot 3 by matching payload.
    rows = store._execute(
        "SELECT commit_id, row_index, payload_json FROM results WHERE kind='window'"
    ).fetchall()
    removed = 0
    for row in rows:
        payload = json.loads(row["payload_json"])
        if float(payload.get("start_s", -1.0)) == pytest.approx(3 * PERIOD):
            store._execute(
                "DELETE FROM results WHERE commit_id=? AND row_index=?",
                (row["commit_id"], row["row_index"]),
            )
            removed += 1
    assert removed >= 1
    source = resolve_analysis_source(
        store, "gaps", "main", {"detector": "hd", "slot_start": 0, "slot_stop": 6}
    )
    assert source.coverage[2]["status"] == "missing"
    assert source.coverage[2]["reason"] == "waveform_not_archived"
    assert source.coverage[5]["reason"] == "waveform_not_delivered"
    assert [b["slot"] for b in source.blocks] == [0, 1, 3, 4]
    report = analyze_windows(
        store, source, [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    )
    assert [row["slot"] for row in report.rows] == [0, 1, 3, 4]
    by_slot = {row["slot"]: row["windows"][0] for row in report.rows}
    # Slot 3's waveform exists so the new value is computed, but the original
    # record is absent: reported as null with a reason, not back-filled.
    assert by_slot[3]["new_valid"] is True and by_slot[3]["new"] is not None
    assert by_slot[3]["original"] is None
    assert by_slot[3]["original_valid"] is False
    assert by_slot[3]["original_reason"] == "original_window_missing"
    assert by_slot[3]["difference"] is None
    assert by_slot[3]["difference_reason"] == "original_window_missing"
    # Other slots compare normally.
    assert by_slot[0]["difference"] == pytest.approx(0.0, abs=1e-12)
    assert report.summary["windows"]["full"]["paired_valid_count"] == 3
    assert report.summary["missing_reasons"] == {
        "waveform_not_archived": 1,
        "waveform_not_delivered": 1,
    }

    # Tiny block budget marks truncation explicitly instead of hiding blocks.
    truncated = resolve_analysis_source(
        store,
        "gaps",
        "main",
        {"detector": "hd", "slot_start": 0, "slot_stop": 6, "max_blocks": 1},
    )
    assert truncated.truncated is True
    assert len(truncated.blocks) == 1
    assert "max_blocks_reached" in truncated.warnings
    assert truncated.coverage[1]["reason"] == "query_truncated"
    report_t = analyze_windows(
        store, truncated, [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    )
    assert len(report_t.rows) == 1
    assert report_t.summary["coverage_complete"] is False

    # Invalid window requests are rejected before any read.
    with pytest.raises(AnalysisError) as ctrl:
        normalize_windows(
            [{"name": "w", "start_s": 0.0, "stop_s": PERIOD, "triggers_control": True}],
            PERIOD,
        )
    assert ctrl.value.code == "control_requires_recompute"
    with pytest.raises(AnalysisError) as bad_range:
        resolve_analysis_source(
            store, "gaps", "main", {"detector": "hd", "slot_start": 3, "slot_stop": 3}
        )
    assert bad_range.value.code == "invalid_range"
    with pytest.raises(AnalysisError) as bad_det:
        resolve_analysis_source(
            store, "gaps", "main", {"detector": "nope", "slot_start": 0, "slot_stop": 1}
        )
    assert bad_det.value.code == "unknown_detector"


def test_analysis_api_read_only_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reset_default_service()
    store = ExperimentStore(tmp_path / "api-analysis.db")
    windows = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    doc = _doc(windows=windows)
    run = engineering_run_module.prepare_engineering_run(
        doc["project"], _settings(6), None, None, doc["engineering"]
    )
    store.create_experiment("api-exp", run, engineering_run=run)
    session = experiment_session.open_session(run)
    for _ in range(6):
        transition = experiment_session.advance(session)
        session = transition.session
        branch = store.get_branch("main", "api-exp")
        store.commit(
            {
                "experiment_id": "api-exp",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    configure_default_service(store=store)
    try:
        before = _snapshot(store, "api-exp")
        response = client.post(
            "/network/experiments/api-exp/branches/main/analysis/windows",
            json={
                "detector": "hd",
                "slot_start": 2,
                "slot_stop": 6,
                "windows": [{"name": "inner", "start_s": 10e-9, "stop_s": 30e-9}],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["read_only"] is True
        assert body["source"]["commit_id"] == before["branch"]["commit_id"]
        assert body["source"]["detector"] == "hd"
        assert [row["slot"] for row in body["rows"]] == [2, 3, 4]
        assert body["summary"]["missing_reasons"] == {"waveform_not_delivered": 1}
        assert body["report_id"]
        for row in body["rows"]:
            w = row["windows"][0]
            assert w["new_valid"] is True
            assert w["difference"] is not None
        # CSV form keeps units, timing and validity.
        csv_resp = client.post(
            "/network/experiments/api-exp/branches/main/analysis/windows",
            json={
                "detector": "hd",
                "slot_start": 2,
                "slot_stop": 4,
                "windows": [{"name": "inner", "start_s": 10e-9, "stop_s": 30e-9}],
                "format": "csv",
            },
        )
        assert csv_resp.status_code == 200, csv_resp.text
        csv_body = csv_resp.json()
        assert csv_body["format"] == "csv"
        lines = csv_body["csv"].strip().splitlines()
        assert lines[0].startswith("detector,setting,repeat,slot,source_commit_id")
        assert len(lines) == 3
        assert "normalized_quadrature" in lines[1] or ",voltage," in lines[1]

        # Invalid control-coupled requests and unknown fields are rejected.
        ctrl = client.post(
            "/network/experiments/api-exp/branches/main/analysis/windows",
            json={
                "detector": "hd",
                "slot_start": 2,
                "slot_stop": 4,
                "windows": [
                    {"name": "inner", "start_s": 10e-9, "stop_s": 30e-9, "triggers_control": True}
                ],
            },
        )
        assert ctrl.status_code == 422, ctrl.text
        assert ctrl.json()["detail"]["code"] == "control_requires_recompute"
        unknown = client.post(
            "/network/experiments/api-exp/branches/main/analysis/windows",
            json={
                "detector": "hd",
                "slot_start": 2,
                "slot_stop": 4,
                "windows": [{"name": "w", "start_s": 0.0, "stop_s": PERIOD}],
                "mystery": 1,
            },
        )
        assert unknown.status_code == 422
        assert unknown.json()["detail"]["code"] == "unsupported_field"
        # Unknown experiment maps to 404.
        missing_exp = client.post(
            "/network/experiments/nope/branches/main/analysis/windows",
            json={
                "detector": "hd",
                "slot_start": 0,
                "slot_stop": 1,
                "windows": [{"name": "w", "start_s": 0.0, "stop_s": PERIOD}],
            },
        )
        assert missing_exp.status_code == 404
        after = _snapshot(store, "api-exp")
        assert after["branch"] == before["branch"]
        assert after["commits"] == before["commits"]
        assert after["results"] == before["results"]
        assert after["blocks"] == before["blocks"]
    finally:
        reset_default_service()


def test_report_export_and_recompute_request(tmp_path: Path) -> None:
    from cvsim.lab.experiment_export import (
        ANALYSIS_EXPORT_SCHEMA,
        analysis_report_to_csv,
        export_analysis_report,
        export_checksum,
    )

    windows = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    store, _, _ = _prepared(tmp_path, exp_id="export-exp", slots=5, windows=windows)
    source = resolve_analysis_source(
        store,
        "export-exp",
        "main",
        {"detector": "hd", "slot_start": 1, "slot_stop": 4},
    )
    report = analyze_windows(
        store, source, [{"name": "inner", "start_s": 10e-9, "stop_s": 30e-9}]
    )
    data = report.to_dict()
    exported = export_analysis_report(data)
    assert exported["schema"] == ANALYSIS_EXPORT_SCHEMA
    assert exported["read_only"] is True
    assert exported["source_commit_id"] == source.commit_id
    assert exported["checksum"]["value"] == export_checksum(exported)
    assert exported["recompute_request"] == data["recompute_request"]
    csv_text = analysis_report_to_csv(data)
    lines = csv_text.strip().splitlines()
    assert lines[0].startswith("detector,setting,repeat,slot,source_commit_id")
    assert len(lines) == 1 + len(report.rows)
    assert "normalized_quadrature" in lines[1] or ",voltage," in lines[1]

    # The export locates the source commit and reproduces the same report_id.
    req = data["recompute_request"]
    again_source = resolve_analysis_source(
        store,
        req["experiment_id"],
        req["branch"],
        {
            "detector": req["detector"],
            "slot_start": req["slot_start"],
            "slot_stop": req["slot_stop"],
            "setting": req["setting"],
            "repeat": req["repeat"],
            "commit_id": req["commit_id"],
        },
    )
    again = analyze_windows(store, again_source, req["windows"])
    assert again.report_id == report.report_id
    assert again.to_dict()["rows"] == data["rows"]


def test_original_window_query_pushdown_failures_and_resource_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P7 review: originals query is range-pushed and never silently drops."""
    from cvsim.tdm.errors import TdmError

    windows = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    store, _run, _ = _prepared(tmp_path, slots=6, windows=windows)
    source = resolve_analysis_source(
        store,
        "p7-readonly",
        "main",
        {"detector": "hd", "slot_start": 2, "slot_stop": 5},
    )
    original_query = store.query_results
    seen: list[dict[str, Any]] = []

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(dict(kwargs))
        return original_query(*args, **kwargs)

    store.query_results = spy  # type: ignore[method-assign]
    try:
        report = analyze_windows(store, source, windows)
    finally:
        store.query_results = original_query  # type: ignore[method-assign]
    window_calls = [call for call in seen if call.get("kind") == "window"]
    assert window_calls
    assert all(
        call.get("start_slot") == 2 and call.get("end_slot") == 5
        for call in window_calls
    )
    assert report.summary["windows"]["full"]["original_valid_count"] == 3

    # Query failure is surfaced as a warning and originals stay missing.
    def failing(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("kind") == "window":
            raise TdmError("simulated original query failure")
        return original_query(*args, **kwargs)

    store.query_results = failing  # type: ignore[method-assign]
    try:
        failed = analyze_windows(store, source, windows)
    finally:
        store.query_results = original_query  # type: ignore[method-assign]
    failed_dict = failed.to_dict()
    assert "original_query_failed" in failed_dict["warnings"]
    assert all(
        row["windows"][0]["original"] is None
        and row["windows"][0]["difference_reason"] == "original_window_missing"
        for row in failed_dict["rows"]
    )

    # Page cap truncation is explicit and does not look like complete coverage.
    def endless(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("kind") == "window":
            return {
                "rows": [],
                "has_more": True,
                "next_cursor": "next",
                "bound_commit_id": source.commit_id,
                "count": 0,
            }
        return original_query(*args, **kwargs)

    monkeypatch.setattr(experiment_analysis, "_MAX_PAGES", 1)
    store.query_results = endless  # type: ignore[method-assign]
    try:
        truncated = analyze_windows(store, source, windows)
    finally:
        store.query_results = original_query  # type: ignore[method-assign]
    assert "original_window_query_truncated" in truncated.to_dict()["warnings"]

    # Explicit request resource caps produce structured errors before reads.
    with pytest.raises(AnalysisError) as too_many_slots:
        resolve_analysis_source(
            store,
            "p7-readonly",
            "main",
            {"detector": "hd", "slot_start": 0, "slot_stop": 4097},
        )
    assert too_many_slots.value.code == "slot_range_too_large"
    with pytest.raises(AnalysisError) as too_many_windows:
        normalize_windows(
            [
                {"name": f"w{i}", "start_s": 0.0, "stop_s": PERIOD}
                for i in range(65)
            ],
            PERIOD,
        )
    assert too_many_windows.value.code == "too_many_windows"
    with pytest.raises(AnalysisError) as too_many_blocks:
        resolve_analysis_source(
            store,
            "p7-readonly",
            "main",
            {"detector": "hd", "slot_start": 0, "slot_stop": 2, "max_blocks": 20001},
        )
    assert too_many_blocks.value.code == "max_blocks_too_large"


def test_query_results_pushes_slot_range_into_sql(tmp_path: Path) -> None:
    """P7 review: query_results filters slot overlap in SQL, not only Python."""
    windows = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    store, _run, _ = _prepared(tmp_path, exp_id="sql-range", slots=6, windows=windows)
    baseline = store.query_results("sql-range", "main", kind="window", limit=1000)
    assert len(baseline["rows"]) == 6
    sliced = store.query_results(
        "sql-range",
        "main",
        kind="window",
        start_slot=2,
        end_slot=5,
        limit=1000,
    )
    assert sorted(int(row["slot"]) for row in sliced["rows"]) == [2, 3, 4]
    # A window query crossing another kind's slot columns still follows the
    # document overlap rule (eff_end <= start or eff_start >= end excluded).
    assert store.query_results(
        "sql-range",
        "main",
        commit_id=baseline["bound_commit_id"],
        kind="window",
        start_slot=5,
        end_slot=6,
        limit=1000,
    )["count"] == 1
