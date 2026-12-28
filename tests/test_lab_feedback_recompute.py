"""P8D D3: closed-loop feedback recompute and local refinement acceptance."""

from __future__ import annotations

import copy
import csv
import dataclasses
import io
import json
import math
import time
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.engineering_run import (
    prepare_engineering_run,
)
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    plan_recompute,
    recompute_feedback_session,
)
from cvsim.lab.experiment_session import advance, finish_session, open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.policy import apply_policy_to_state

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9
FULL_WINDOW = {
    "name": "full",
    "start_s": 0.0,
    "stop_s": PERIOD,
    "integration": "rectangular",
}


def _doc(
    *,
    slots: int = 8,
    delivery_latency_s: float = 3e-9,
    gain: float = 2.0,
    offset: float = 0.1,
) -> dict[str, Any]:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] in {"hd1", "hd2"}:
            inst["params"]["phi"] = 0.0
        if inst["id"] == "pm1":
            inst["params"]["theta"] = 0.0
    doc["project"]["run_defaults"]["acquisition_slots"] = slots
    doc["engineering"]["delivery"]["latency_s"] = delivery_latency_s
    doc["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    graph = doc["signal_graph"]
    for dev in graph["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": gain, "offset": offset}
        elif dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
        elif dev["id"] == "drv":
            dev["params"] = {"delay_s": 0.0, "hold": "slot_hold"}
        elif dev["id"] == "adc":
            dev["params"]["delivery_latency_s"] = 0.0
    return doc


def _settings(slots: int = 8) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }


def _prepare(doc: dict[str, Any] | None = None, *, slots: int = 8) -> Any:
    return prepare_engineering_run(doc or _doc(slots=slots), _settings(slots))


def _commit(store: ExperimentStore, exp: str, branch_key: str, transition: Any) -> Any:
    branch = store.get_branch(branch_key, exp)
    return store.commit(
        {
            "experiment_id": exp,
            "branch_id": branch_key,
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
    )


def _make_store(
    tmp_path: Path,
    *,
    exp_id: str = "fb",
    slots: int = 8,
    committed: int | None = None,
    commit_step: int | None = 1,
    doc: dict[str, Any] | None = None,
) -> tuple[ExperimentStore, Any, Any]:
    run = _prepare(doc, slots=slots)
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    total = slots if committed is None else committed
    session = open_session(run)
    if commit_step is None:
        # One single commit containing all slots (no reliable mid-history checkpoint).
        while not session.settled:
            transition = advance(session, unit="slot")
            session = transition.session
        _commit(store, exp_id, store.get_branch("main", exp_id)["branch_id"], transition)
        return store, run, session
    done = 0
    while done < total:
        take = min(commit_step, total - done)
        transition = advance(session, unit=take)
        session = transition.session
        _commit(store, exp_id, store.get_branch("main", exp_id)["branch_id"], transition)
        done += take
    return store, run, session


def _preview(
    store: ExperimentStore,
    exp_id: str,
    change: dict[str, Any],
    *,
    slot_start: int = 2,
    slot_stop: int = 4,
) -> Any:
    return plan_recompute(
        store,
        {
            "experiment_id": exp_id,
            "branch": "main",
            "detector": "hd1",
            "slot_start": slot_start,
            "slot_stop": slot_stop,
        },
        change,
    )


def _norm_control(ctrl: Any) -> dict[str, Any]:
    if dataclasses.is_dataclass(ctrl):
        raw = dataclasses.asdict(ctrl)
    elif isinstance(ctrl, dict):
        raw = dict(ctrl)
    else:
        raw = dict(vars(ctrl))
    return {
        "target_slot": int(raw.get("target_slot", raw.get("effective_slot", 0))),
        "target_instance": str(raw.get("target_instance", raw.get("physical_leaf", ""))),
        "target_param": str(raw.get("target_param", raw.get("param", ""))),
        "value": float(raw.get("value", 0.0)),
        "gain": raw.get("gain"),
        "offset": raw.get("offset"),
        "applied_slot": raw.get("applied_slot"),
    }


def _pending_controls(session: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in getattr(session.run_state, "pending_controls", ()) or ():
        out.append(_norm_control(item))
    eng = getattr(session, "engineering_state", None)
    if eng is not None:
        for item in getattr(eng, "pending_controls", ()) or ():
            out.append(_norm_control(item))
    return sorted(
        out,
        key=lambda c: (
            c["target_slot"],
            c["target_instance"],
            c["target_param"],
            c["value"],
            str(c.get("applied_slot")),
        ),
    )


def _phase(session: Any) -> dict[str, Any] | None:
    eng = getattr(session, "engineering_state", None)
    frozen = getattr(eng, "frozen_slot_inputs", None) if eng is not None else None
    if frozen is None:
        return None
    return {
        "slot": int(frozen.get("slot", -1)),
        "phase_increments": {
            str(k): float(v)
            for k, v in dict(frozen.get("phase_increments", {}) or {}).items()
        },
        "lo_phases": {
            str(k): float(v) for k, v in dict(frozen.get("lo_phases", {}) or {}).items()
        },
        "applied_control_ids": list(frozen.get("applied_control_ids", []) or []),
    }


def _approx(a: Any, b: Any, tol: float = 1e-12) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        if a is None or b is None:
            return False
        return abs(float(a) - float(b)) <= tol * max(1.0, abs(float(a)), abs(float(b)))
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a) == set(b) and all(_approx(a[k], b[k], tol) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(
            _approx(x, y, tol) for x, y in zip(a, b, strict=True)
        )
    return a == b


def _strict_trace(
    run: Any,
    *,
    slots: int = 8,
    policy: dict[str, Any] | None = None,
    policy_at: int | None = None,
) -> dict[str, Any]:
    """Independent strict session from slot 0, event by event."""
    session = open_session(run)
    if policy is not None and (policy_at is None or policy_at == 0):
        session = dataclasses.replace(
            session,
            run_state=apply_policy_to_state(session.run_state, policy),
            identity=session.identity + ":reference",
        )
    applied = policy is None or policy_at == 0
    events: list[dict[str, Any]] = []
    optical: list[dict[str, Any]] = []
    windows: dict[int, dict[str, dict[str, Any]]] = {}
    phases: dict[int, dict[str, Any]] = {}
    controls: list[dict[str, Any]] = []
    delivered_windows: list[dict[str, Any]] = []
    prev_completed = session.completed_slots
    guard = 0
    while session.completed_slots < slots or not session.settled:
        guard += 1
        if guard > 10000:
            raise AssertionError("strict reference did not settle")
        if (
            policy is not None
            and not applied
            and policy_at is not None
            and session.completed_slots >= policy_at
        ):
            session = dataclasses.replace(
                session,
                run_state=apply_policy_to_state(session.run_state, policy),
                identity=session.identity + ":reference",
            )
            applied = True
        transition = advance(session, unit="event")
        session = transition.session
        slot = int(
            transition.slot
            if transition.slot is not None
            else session.run_state.slot
        )
        recs = []
        for rec in transition.records:
            payload = dict(rec)
            recs.append(payload)
            if payload.get("op") == "homodyne":
                optical.append(
                    {
                        "slot": int(payload.get("slot", slot)),
                        "instance": str(payload.get("instance")),
                        "op": payload.get("op"),
                        "value": float(payload.get("value")),
                    }
                )
        eng = transition.engineering or {}
        for win in eng.get("windows", []) or []:
            payload = dict(win)
            wslot = int(
                payload.get("slot")
                if payload.get("slot") is not None
                else math.floor(float(payload.get("start_s", 0.0)) / PERIOD + 1e-9)
            )
            windows.setdefault(wslot, {})[
                f"{payload.get('detector')}:{payload.get('name')}"
            ] = payload
        for item in eng.get("delivered_windows", []) or []:
            delivered_windows.append(dict(item))
        for item in eng.get("window_controls", []) or []:
            controls.append(dict(item))
        if transition.completed_slots > prev_completed:
            prev_completed = transition.completed_slots
            phase = _phase(session)
            if phase is not None:
                phases[int(phase["slot"])] = phase
        events.append(
            {
                "slot": slot,
                "event_index": int(
                    transition.event_index
                    if transition.event_index is not None
                    else session.run_state.event_index
                ),
                "completed_slots": int(transition.completed_slots),
                "records": [
                    {
                        "slot": int(r.get("slot", slot)),
                        "instance": r.get("instance"),
                        "op": r.get("op"),
                        "value": r.get("value"),
                    }
                    for r in recs
                ],
                "pending_controls": _pending_controls(session),
            }
        )
        if session.settled and session.completed_slots >= slots:
            break
    return {
        "session": session,
        "events": events,
        "optical": optical,
        "windows": windows,
        "phases": phases,
        "controls": controls,
        "delivered_windows": delivered_windows,
    }


def _query_rows(
    store: ExperimentStore,
    exp_id: str,
    branch_key: str,
    *,
    kind: str,
    commit_id: str | None = "HEAD",
    device: str | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = None
    for _ in range(1000):
        page = store.query_results(
            exp_id,
            branch_key,
            commit_id=commit_id,
            kind=kind,
            device=device,
            limit=1000,
            cursor=cursor,
        )
        rows.extend(page.get("rows") or [])
        if not page.get("has_more") or page.get("next_cursor") is None:
            break
        cursor = page["next_cursor"]
    return rows


def _parent_snapshot(store: ExperimentStore, exp_id: str) -> dict[str, Any]:
    exp = store.get_experiment(exp_id)
    branch = store.get_branch("main", exp_id)
    lineage = store.resolve_lineage(exp_id, branch["branch_id"])["lineage"]
    rows = _query_rows(store, exp_id, branch["branch_id"], kind=None)
    return {
        "experiment": copy.deepcopy(exp),
        "branch": copy.deepcopy(branch),
        "lineage": [item["commit_id"] for item in lineage],
        "result_count": len(rows),
        "reports": store.list_reports(exp_id, branch["branch_id"]),
    }


def _four_setting_doc(
    *,
    slots: int = 6,
    quadratures: tuple[str, ...] = ("x", "p"),
    repeat: int = 0,
) -> dict[str, Any]:
    doc = _doc(slots=slots)
    net = doc["project"]["network"]
    net["instances"].extend(
        [
            {
                "id": "sig3",
                "kind": "coherent",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"alpha": [0.7, 0.1]},
            },
            {
                "id": "hd3",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
            {
                "id": "sig4",
                "kind": "coherent",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"alpha": [0.3, -0.4]},
            },
            {
                "id": "hd4",
                "kind": "homodyne",
                "version": 1,
                "basis": "discrete_orthogonal",
                "params": {"phi": 0.0},
            },
        ]
    )
    net["connections"].extend(
        [
            {"id": "w3", "source": ["sig3", "out"], "target": ["hd3", "in"]},
            {"id": "w4", "source": ["sig4", "out"], "target": ["hd4", "in"]},
        ]
    )
    doc["project"]["observations"]["xingqi"] = {
        "roles": {"A": "hd1", "B": "hd2", "C": "hd3", "D": "hd4"},
        "readout_offset": 1,
    }
    doc["project"]["run_defaults"]["quadratures"] = list(quadratures)
    doc["project"]["run_defaults"]["repeat"] = repeat
    doc["project"]["run_defaults"]["acquisition_slots"] = slots
    eng = doc["engineering"]
    eng["receivers"]["hd3"] = copy.deepcopy(eng["receivers"]["hd2"])
    eng["receivers"]["hd4"] = copy.deepcopy(eng["receivers"]["hd2"])
    return doc


def _four_setting_store(
    tmp_path: Path,
    exp_id: str,
    *,
    quadratures: tuple[str, ...],
    slots: int = 6,
    repeat: int = 0,
    commit_each_slot: bool = True,
) -> tuple[ExperimentStore, Any, Any]:
    doc = _four_setting_doc(slots=slots, quadratures=quadratures, repeat=repeat)
    settings = _settings(slots)
    settings["quadratures"] = list(quadratures)
    settings["repeat"] = repeat
    run = prepare_engineering_run(doc, settings)
    assert [item.name for item in run.prepared.setting_runs] == list(quadratures)
    store = ExperimentStore(tmp_path / f"{exp_id}.db")
    store.create_experiment(exp_id, run, engineering_run=run)
    session = open_session(run)
    units = len(quadratures) * slots
    done = 0
    while done < units and session.phase not in ("completed", "cancelled"):
        transition = advance(session, unit="slot")
        session = transition.session
        if commit_each_slot:
            _commit(store, exp_id, store.get_branch("main", exp_id)["branch_id"], transition)
        done += 1
    if session.settled and session.phase not in ("completed", "cancelled"):
        finished = finish_session(session, "completed")
        session = finished.session
        _commit(store, exp_id, store.get_branch("main", exp_id)["branch_id"], finished)
    return store, run, session


def _gain_change_doc(doc: dict[str, Any], gain: float, offset: float = 0.0) -> None:
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": gain, "offset": offset}


def _setting_report_view(report: dict[str, Any], setting: str) -> dict[str, Any]:
    meta = report["recompute"]
    rows = report["rows"]
    return {
        "setting": report["source"]["setting"],
        "row_settings": [row["setting"] for row in rows],
        "row_repeats": [row["repeat"] for row in rows],
        "values": [
            row["delivery"]["record"]["value"]
            if row["delivery"]["record"] is not None
            else None
            for row in rows
        ],
        "windows": [
            [
                (
                    item["name"],
                    item["new"],
                    item["original"],
                    item["difference"],
                    item["new_valid"],
                    item["difference_reason"],
                )
                for item in row["windows"]
            ]
            for row in rows
        ],
        "phase": {
            key: {
                "phase_increments": value["phase_increments"],
                "lo_phases": value["lo_phases"],
            }
            for key, value in meta["phase_by_slot"].items()
        },
        "first_phase": (
            None
            if meta["first_different_phase"] is None
            else {
                "slot": meta["first_different_phase"]["slot"],
                "target": meta["first_different_phase"]["target"],
                "original": meta["first_different_phase"]["original"],
                "new": meta["first_different_phase"]["new"],
            }
        ),
        "first_optical": (
            None
            if meta["first_optical_difference"] is None
            else {
                "slot": meta["first_optical_difference"]["slot"],
                "instance": meta["first_optical_difference"]["instance"],
                "difference": meta["first_optical_difference"]["difference"],
            }
        ),
        "delivered": sorted(
            (item["channel"], item["slot"], item["window_name"], item["value"])
            for item in meta["delivered_windows"]
        ),
        "pending_windows": sorted(
            (item.get("channel"), item.get("slot"), item.get("window_name"), item.get("value"))
            for item in meta["pending_windows"]
        ),
        "controls": sorted(
            (
                item.get("target_slot"),
                item.get("target_instance"),
                item.get("target_param"),
                item.get("value"),
            )
            for item in meta["control_log"]
        ),
        "control_settings": {
            str(item.get("setting")) for item in meta["control_log"]
        },
        "delivered_settings": {
            str(item.get("setting")) for item in meta["delivered_windows"]
        },
        "active_setting": meta["active_state"]["setting"],
    }


def test_feedback_report_keeps_setting_when_order_reversed(tmp_path: Path) -> None:
    runs = {
        "xonly": ("x",),
        "ponly": ("p",),
        "xp": ("x", "p"),
        "px": ("p", "x"),
    }
    views: dict[str, dict[str, dict[str, Any]]] = {}
    for exp_id, quadratures in runs.items():
        store, _run, _session = _four_setting_store(
            tmp_path, exp_id, quadratures=quadratures
        )
        views[exp_id] = {}
        for setting in set(quadratures):
            preview = plan_recompute(
                store,
                {
                    "experiment_id": exp_id,
                    "branch": "main",
                    "detector": "hd1",
                    "setting": setting,
                    "slot_start": 2,
                    "slot_stop": 4,
                },
                {
                    "kind": "control_gain",
                    "binding_id": "b_phase",
                    "gain": 6.0,
                    "offset": 0.0,
                },
            )
            assert preview.setting == setting
            report = recompute_feedback_session(
                store,
                preview,
                experiment_id=f"{exp_id}-{setting}",
            )
            report_dict = report.to_dict()
            view = _setting_report_view(report_dict, setting)
            assert view["setting"] == setting
            assert set(view["row_settings"]) == {setting}
            assert set(view["row_repeats"]) == {0}
            assert view["control_settings"] <= {setting}
            assert view["delivered_settings"] <= {setting}
            assert view["active_setting"] == setting
            assert len(view["values"]) == 2
            views[exp_id][setting] = view
    # Both settings really exist and differ physically in every run.
    assert views["xp"]["x"]["values"][0] != pytest.approx(
        views["xp"]["p"]["values"][0], abs=1e-6
    )
    assert views["px"]["p"]["values"][0] != pytest.approx(
        views["px"]["x"]["values"][0], abs=1e-6
    )
    assert views["xonly"]["x"]["values"][0] == pytest.approx(
        0.8634418579582799, abs=1e-9
    )
    assert views["ponly"]["p"]["values"][0] == pytest.approx(
        0.156770531597689, abs=1e-9
    )
    # Same setting is identical across single-setting and both orderings.
    for setting in ("x", "p"):
        expected = views[f"{setting}only"][setting]
        for exp_id in ("xp", "px"):
            got = views[exp_id][setting]
            assert _approx(got["values"], expected["values"], 1e-12)
            assert _approx(got["windows"], expected["windows"], 1e-12)
            assert got["phase"] == expected["phase"]
            assert got["first_phase"] == expected["first_phase"]
            assert got["first_optical"] == expected["first_optical"]
            assert _approx(got["delivered"], expected["delivered"], 1e-12)
            assert _approx(got["pending_windows"], expected["pending_windows"], 1e-12)
            assert _approx(got["controls"], expected["controls"], 1e-12)


def test_feedback_report_setting_persistence_export_and_history(
    tmp_path: Path,
) -> None:
    from cvsim.lab.experiment_export import (
        analysis_report_to_csv,
        export_analysis_report,
    )

    store, _run, _session = _four_setting_store(
        tmp_path, "persist", quadratures=("x", "p")
    )
    parent_before = _parent_snapshot(store, "persist")
    reports: dict[str, dict[str, Any]] = {}
    for setting in ("x", "p"):
        preview = plan_recompute(
            store,
            {
                "experiment_id": "persist",
                "branch": "main",
                "detector": "hd1",
                "setting": setting,
                "slot_start": 2,
                "slot_stop": 4,
            },
            {
                "kind": "control_gain",
                "binding_id": "b_phase",
                "gain": 6.0 if setting == "x" else 8.0,
                "offset": 0.0,
            },
        )
        report = recompute_feedback_session(
            store,
            preview,
            experiment_id=f"persist-{setting}",
        ).to_dict()
        reports[setting] = report
        stored = store.put_report(
            "persist", "persist/main", report["report_id"], report
        )
        assert stored["payload"] == report
        fetched = store.get_report("persist", "persist/main", report["report_id"])
        assert fetched is not None and fetched["payload"] == report
        meta = report["recompute"]
        # Refresh query from the derived experiment, filtered by setting.
        derived_id = meta["new_experiment_id"]
        assert derived_id != "persist"
        row = report["rows"][0]
        record_value = row["delivery"]["record"]["value"]
        page = store.query_results(
            derived_id,
            f"{derived_id}/main",
            setting=setting,
            kind="record",
            device="hd1",
            start_slot=2,
            end_slot=3,
            limit=100,
        )
        slot2 = [
            item
            for item in page["rows"]
            if int((item.get("payload") or {}).get("slot", -1)) == 2
            and (item.get("payload") or {}).get("op") == "engineering"
            and (item.get("payload") or {}).get("instance") == "hd1"
        ]
        assert len(slot2) == 1
        assert float(slot2[0]["payload"]["value"]) == pytest.approx(
            record_value, abs=1e-12
        )
        # JSON export and CSV rows agree line by line.
        exported = export_analysis_report(report)
        assert exported["report"]["source"]["setting"] == setting
        assert exported["report"]["rows"] == report["rows"]
        csv_text = analysis_report_to_csv(report)
        parsed = list(csv.reader(io.StringIO(csv_text)))
        header, csv_rows = parsed[0], parsed[1:]
        assert len(csv_rows) == len(report["rows"]) * len(report["rows"][0]["windows"])
        for csv_row, json_row in zip(csv_rows, [
            (row, window)
            for row in report["rows"]
            for window in row["windows"]
        ], strict=True):
            json_row_data, json_window = json_row
            cells = dict(zip(header, csv_row, strict=True))
            assert cells["setting"] == setting
            assert cells["detector"] == "hd1"
            assert int(cells["slot"]) == json_row_data["slot"]
            assert cells["window"] == json_window["name"]
            assert float(cells["new"]) == pytest.approx(json_window["new"], abs=1e-12)
            assert float(cells["original"]) == pytest.approx(
                json_window["original"], abs=1e-12
            )
            assert cells["new_valid"] == "true"
        assert analysis_report_to_csv(exported["report"]) == csv_text
    # The two reports from the same parent commit stay distinct; parent intact.
    assert (
        reports["x"]["recompute"]["new_experiment_id"]
        != reports["p"]["recompute"]["new_experiment_id"]
    )
    assert reports["x"]["rows"][0]["delivery"]["record"]["value"] != pytest.approx(
        reports["p"]["rows"][0]["delivery"]["record"]["value"], abs=1e-6
    )
    parent_after = _parent_snapshot(store, "persist")
    for key in ("experiment", "branch", "lineage", "result_count"):
        assert parent_after[key] == parent_before[key], key
    assert parent_after["reports"][: len(parent_before["reports"])] == parent_before["reports"]
    listed = store.list_reports("persist", "persist/main")
    assert {item["report_id"] for item in listed} >= {
        reports["x"]["report_id"],
        reports["p"]["report_id"],
    }
    # A historical wrong report is retained verbatim; the corrected report is
    # stored separately and never overwrites it.
    legacy = copy.deepcopy(reports["x"])
    legacy["report_id"] = "legacy-wrong-report"
    legacy["rows"][0]["delivery"]["record"]["value"] = reports["p"]["rows"][0][
        "delivery"
    ]["record"]["value"]
    store.put_report("persist", "persist/main", "legacy-wrong-report", legacy)
    preview_x = plan_recompute(
        store,
        {
            "experiment_id": "persist",
            "branch": "main",
            "detector": "hd1",
            "setting": "x",
            "slot_start": 2,
            "slot_stop": 4,
        },
        {
            "kind": "control_gain",
            "binding_id": "b_phase",
            "gain": 6.0,
            "offset": 0.0,
        },
    )
    corrected = recompute_feedback_session(
        store, preview_x, experiment_id="persist-x-corrected"
    ).to_dict()
    assert corrected["rows"][0]["delivery"]["record"]["value"] == pytest.approx(
        reports["x"]["rows"][0]["delivery"]["record"]["value"], abs=1e-12
    )
    stored_legacy = store.get_report("persist", "persist/main", "legacy-wrong-report")
    assert stored_legacy is not None and stored_legacy["payload"] == legacy
    assert store.get_report("persist", "persist/main", reports["x"]["report_id"])[
        "payload"
    ] == reports["x"]


def test_feedback_report_isolates_repeat_rounds(tmp_path: Path) -> None:
    views: dict[int, dict[str, Any]] = {}
    for repeat in (0, 1):
        exp_id = f"rep{repeat}"
        store, _run, _session = _four_setting_store(
            tmp_path, exp_id, quadratures=("x",), repeat=repeat
        )
        preview = plan_recompute(
            store,
            {
                "experiment_id": exp_id,
                "branch": "main",
                "detector": "hd1",
                "setting": "x",
                "slot_start": 2,
                "slot_stop": 4,
            },
            {
                "kind": "control_gain",
                "binding_id": "b_phase",
                "gain": 6.0,
                "offset": 0.0,
            },
        )
        report = recompute_feedback_session(
            store, preview, experiment_id=f"{exp_id}-derived"
        ).to_dict()
        views[repeat] = _setting_report_view(report, "x")
        assert set(views[repeat]["row_repeats"]) == {repeat}
        meta = report["recompute"]
        assert all(
            int(item.get("repeat", -1)) == repeat
            for item in meta["control_log"]
        )
        assert all(
            int(item.get("repeat", -1)) == repeat
            for item in meta["delivered_windows"]
        )
    assert views[0]["values"] != views[1]["values"]
    assert views[0]["values"][0] != pytest.approx(views[1]["values"][0], abs=1e-9)


def test_feedback_report_isolates_same_parent_policy_children(
    tmp_path: Path,
) -> None:
    doc = _four_setting_doc(slots=6, quadratures=("x",))
    settings = _settings(6)
    settings["quadratures"] = ["x"]
    run = prepare_engineering_run(doc, settings)
    store = ExperimentStore(tmp_path / "policy-split.db")
    store.create_experiment("pol", run, engineering_run=run)
    session = open_session(run)
    for _ in range(2):
        transition = advance(session)
        session = transition.session
        _commit(store, "pol", store.get_branch("main", "pol")["branch_id"], transition)
    parent_before = _parent_snapshot(store, "pol")
    results: dict[float, dict[str, Any]] = {}
    for gain in (6.0, 8.0):
        preview = plan_recompute(
            store,
            {
                "experiment_id": "pol",
                "branch": "main",
                "detector": "hd1",
                "setting": "x",
                "slot_start": 2,
                "slot_stop": 4,
            },
            {
                "kind": "policy",
                "policy_patch": {
                    "controls": {"pm1.theta": {"gain": gain, "offset": 0.0}}
                },
                "effective_from_slot": 2,
            },
        )
        report = recompute_feedback_session(
            store, preview, branch_name=f"child-{int(gain)}"
        ).to_dict()
        results[gain] = _setting_report_view(report, "x")
        assert report["recompute"]["branch"]["branch"] == f"child-{int(gain)}"
    assert results[6.0]["controls"] != results[8.0]["controls"]
    assert results[6.0]["first_optical"] != results[8.0]["first_optical"]
    # Parent commits, results and report history remain untouched.
    parent_after = _parent_snapshot(store, "pol")
    assert parent_after["branch"] == parent_before["branch"]
    assert parent_after["lineage"] == parent_before["lineage"]
    assert parent_after["result_count"] == parent_before["result_count"]
    assert parent_after["reports"] == parent_before["reports"]
    assert parent_after["experiment"]["metadata"] == parent_before["experiment"]["metadata"]


def test_feedback_alias_preview_execute_export(tmp_path: Path) -> None:
    from cvsim.lab.experiment_export import (
        analysis_report_to_csv,
        export_analysis_report,
    )

    window = {
        "name": "full",
        "start_s": 0.0,
        "stop_s": 30e-9,
        "integration": "rectangular",
    }
    cases = [
        (
            "window",
            {"kind": "window", "windows": [copy.deepcopy(window)]},
            ["feedback_window", "control_window", "window"],
            "control_window",
            [
                ("window", "kind"),
                ("feedback_window", "kind"),
                ("feedback_window", "type"),
                ("control_window", "category"),
            ],
        ),
        (
            "control_gain",
            {
                "kind": "control_gain",
                "binding_id": "b_phase",
                "gain": 6.0,
                "offset": 0.0,
            },
            ["controller_gain", "control_gain"],
            "control_gain",
            [
                ("control_gain", "kind"),
                ("controller_gain", "kind"),
                ("controller_gain", "category"),
            ],
        ),
        (
            "control_delay",
            {
                "kind": "control_delay",
                "binding_id": "b_phase",
                "driver_delay_s": 50e-9,
            },
            ["feedback_delay", "delay_control", "control_delay"],
            "control_delay",
            [
                ("control_delay", "kind"),
                ("feedback_delay", "kind"),
                ("delay_control", "type"),
            ],
        ),
    ]

    def physical_view(report: dict[str, Any]) -> dict[str, Any]:
        meta = report["recompute"]
        return {
            "phase": meta["phase_by_slot"],
            "optical": [
                (
                    int(item["slot"]),
                    str(item["instance"]),
                    item.get("op"),
                    float(item["value"]),
                )
                for item in meta["optical_records"]
            ],
            "rows": [
                (
                    int(row["slot"]),
                    float(row["delivery"]["record"]["value"]),
                    [
                        (
                            item["name"],
                            item["new"],
                            item["original"],
                            item["new_valid"],
                            item["difference"],
                        )
                        for item in row["windows"]
                    ],
                )
                for row in report["rows"]
            ],
            "controls": sorted(
                (
                    int(item.get("target_slot", -1)),
                    str(item.get("target_instance", item.get("physical_leaf", ""))),
                    str(item.get("target_param", item.get("param", ""))),
                    round(float(item.get("value", 0.0)), 12),
                )
                for item in meta["control_log"]
            ),
            "first_phase": meta.get("first_different_phase_slot"),
            "first_optical": meta.get("first_optical_difference"),
        }

    for group, standard, names, expected_operation, exec_variants in cases:
        exp_id = f"alias-{group}"
        store, _run, _session = _make_store(tmp_path, exp_id=exp_id, slots=8)
        base_plan = _preview(store, exp_id, standard)
        assert base_plan.category == {"window": "window"}.get(group, group)
        assert base_plan.operation == expected_operation
        base_dict = base_plan.to_dict()

        for name in names:
            for field in ("kind", "type", "category"):
                request = {
                    key: copy.deepcopy(value)
                    for key, value in standard.items()
                    if key not in {"kind", "type", "category"}
                }
                request[field] = name
                plan = _preview(store, exp_id, request)
                assert plan.to_dict() == base_dict, (group, name, field)
                assert plan.category == base_plan.category
                assert plan.operation == expected_operation

        # Conflicting alias fields fail in preview with a stable code.
        conflict = copy.deepcopy(standard)
        conflict["type"] = "control_delay" if group != "control_delay" else "control_gain"
        with pytest.raises(RecomputeError) as conflict_exc:
            _preview(store, exp_id, conflict)
        assert conflict_exc.value.code == "conflicting_change_kind"
        assert set(conflict_exc.value.details["fields"]) >= {"kind", "type"}
        # Same canonical category via different alias fields is accepted.
        same = copy.deepcopy(standard)
        same_alias = {
            "window": "control_window",
            "control_gain": "controller_gain",
            "control_delay": "feedback_delay",
        }[group]
        same["type"] = same_alias
        same["category"] = same_alias
        assert _preview(store, exp_id, same).to_dict() == base_dict

        standard_report: dict[str, Any] | None = None
        for index, (name, field) in enumerate(exec_variants):
            request = {
                key: copy.deepcopy(value)
                for key, value in standard.items()
                if key not in {"kind", "type", "category"}
            }
            request[field] = name
            plan = _preview(store, exp_id, request)
            assert plan.operation == expected_operation
            report = recompute_feedback_session(
                store,
                plan,
                command_id=f"c1-{group}-{index}",
                digest=f"digest-{group}-{index}",
                experiment_id=f"alias-{group}-derived-{index}",
            ).to_dict()
            meta = report["recompute"]
            assert meta["category"] == base_plan.category
            assert meta["operation"] == expected_operation
            assert meta["feedback"]["operation"] == expected_operation
            assert meta["change_summary"]["kind"] == base_plan.category
            assert meta["change_summary"]["operation"] == expected_operation
            variant = meta["derived_experiment"]["variant"]
            assert variant["variant_kind"] == expected_operation
            derived_meta = store.get_experiment(meta["new_experiment_id"])["metadata"]
            assert derived_meta["recompute_category"] == base_plan.category
            assert derived_meta["recompute_operation"] == expected_operation
            assert derived_meta["change"]["operation"] == expected_operation
            assert derived_meta["change"]["raw"]["kind"] == base_plan.category
            for stale in ("type", "category", "change_kind"):
                assert stale not in derived_meta["change"]["raw"]
            exported = export_analysis_report(report)
            assert exported["report"]["recompute"]["operation"] == expected_operation
            assert exported["report"]["rows"] == report["rows"]
            csv_text = analysis_report_to_csv(report)
            csv_rows = list(csv.reader(io.StringIO(csv_text)))
            assert len(csv_rows) == 1 + sum(
                len(row["windows"]) for row in report["rows"]
            )
            if standard_report is None:
                standard_report = report
            else:
                assert _approx(
                    physical_view(report), physical_view(standard_report), 1e-12
                ), (group, name, field)
                assert analysis_report_to_csv(report) == analysis_report_to_csv(
                    standard_report
                )
        assert standard_report is not None

    # Future policy gain and frozen control_gain are distinct operations.
    gain_store, _gain_run, _gain_session = _make_store(
        tmp_path, exp_id="alias-gain-scope", slots=8, committed=4
    )
    future_policy = _preview(
        gain_store,
        "alias-gain-scope",
        {
            "kind": "gain",
            "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
            "effective_from_slot": 4,
        },
    )
    assert future_policy.category == "policy"
    assert future_policy.operation == "future_policy"
    assert future_policy.preview_kind == "policy_branch"
    assert future_policy.requires_new_branch is True
    assert future_policy.requires_new_experiment is False
    future_alias = _preview(
        gain_store,
        "alias-gain-scope",
        {
            "type": "future_gain",
            "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
            "effective_from_slot": 4,
        },
    )
    assert future_alias.to_dict() == future_policy.to_dict()
    frozen_gain = _preview(
        gain_store,
        "alias-gain-scope",
        {
            "kind": "control_gain",
            "binding_id": "b_phase",
            "gain": 6.0,
            "offset": 0.0,
        },
    )
    assert frozen_gain.category == "control_gain"
    assert frozen_gain.operation == "control_gain"
    assert frozen_gain.preview_kind == "feedback_resim"
    assert frozen_gain.requires_new_experiment is True
    assert frozen_gain.requires_new_branch is False


def _dual_chain_doc(slots: int = 8) -> dict[str, Any]:
    doc = _doc(slots=slots)
    doc["engineering"]["receivers"].pop("hd2", None)
    net = doc["project"]["network"]
    net["instances"].append(
        {
            "id": "pm2",
            "kind": "phase",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"theta": 0.0},
        }
    )
    net["instances"].append(
        {
            "id": "pm3",
            "kind": "phase",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"theta": 0.0},
        }
    )
    for conn in net["connections"]:
        if conn["id"] == "w2":
            conn["target"] = ["pm2", "in"]
    net["connections"].append(
        {"id": "w2b", "source": ["pm2", "out"], "target": ["pm3", "in"]}
    )
    net["connections"].append(
        {"id": "w2c", "source": ["pm3", "out"], "target": ["hd2", "in"]}
    )
    sg = doc["signal_graph"]
    old_connections = list(sg["connections"])
    mapping: dict[str, str] = {}
    new_devices: list[dict[str, Any]] = []
    for device in list(sg["devices"]):
        new_id = device["id"] + "2" if device["id"] != "lo" else "lo2"
        mapping[device["id"]] = new_id
        clone = copy.deepcopy(device)
        clone["id"] = new_id
        if device["kind"] == "mixer_beamsplitter":
            clone["physical_ref"] = "hd2"
        if device["kind"] == "integrator":
            clone["params"] = {
                "windows": [
                    {
                        "name": "win_b",
                        "start_s": 10e-9,
                        "stop_s": 30e-9,
                        "integration": "rectangular",
                    },
                    {
                        "name": "shared",
                        "start_s": 10e-9,
                        "stop_s": 30e-9,
                        "integration": "rectangular",
                    },
                ],
                "calibration_version": "synthetic-v1",
                "output_mode": "calibrated_analog",
            }
        new_devices.append(clone)
    sg["devices"].extend(new_devices)
    for device in sg["devices"]:
        if device["id"] == "integ":
            device["params"] = {
                "windows": [
                    {
                        "name": "win_a",
                        "start_s": 0.0,
                        "stop_s": 20e-9,
                        "integration": "rectangular",
                    },
                    {
                        "name": "shared",
                        "start_s": 0.0,
                        "stop_s": 20e-9,
                        "integration": "rectangular",
                    },
                ],
                "calibration_version": "synthetic-v1",
                "output_mode": "calibrated_analog",
            }
    for conn in old_connections:
        clone_conn = copy.deepcopy(conn)
        clone_conn["id"] = conn["id"] + "_b"
        clone_conn["source"] = [
            mapping.get(conn["source"][0], conn["source"][0]),
            conn["source"][1],
        ]
        clone_conn["target"] = [
            mapping.get(conn["target"][0], conn["target"][0]),
            conn["target"][1],
        ]
        sg["connections"].append(clone_conn)
    sg["bindings"].append(
        {
            "id": "b_sig2",
            "device": "mix2",
            "port": "signal",
            "physical_instance": "hd2",
            "physical_port": "in",
        }
    )
    sg["bindings"].append(
        {
            "id": "b_phase2",
            "device": "drv2",
            "port": "out",
            "physical_instance": "pm2",
            "physical_port": "theta",
        }
    )
    doc["engineering"]["windows"] = [
        {"name": "win_a", "start_s": 0.0, "stop_s": 20e-9, "integration": "rectangular"},
        {"name": "win_b", "start_s": 10e-9, "stop_s": 30e-9, "integration": "rectangular"},
        {"name": "shared", "start_s": 0.0, "stop_s": 20e-9, "integration": "rectangular"},
    ]
    return doc


def test_window_source_edit_targets_selected_integrator_only(tmp_path: Path) -> None:
    doc = _dual_chain_doc(slots=8)
    store, run, _session = _make_store(
        tmp_path, exp_id="dual-window", slots=8, doc=doc
    )
    before = _parent_snapshot(store, "dual-window")
    bindings = {
        (item["binding_id"], item["window_source_device"], item["window_name"])
        for item in run.signal_plan.window_control_bindings
    }
    assert bindings >= {
        ("b_phase", "integ", "win_a"),
        ("b_phase", "integ", "shared"),
        ("b_phase2", "integ2", "win_b"),
        ("b_phase2", "integ2", "shared"),
    }
    new_shared = {
        "name": "shared",
        "start_s": 5e-9,
        "stop_s": 25e-9,
        "integration": "rectangular",
    }
    # Same window name from two different source devices requires an explicit
    # binding/target/channel/source; name-only edits never guess.
    with pytest.raises(RecomputeError) as ambiguous:
        _preview(
            store,
            "dual-window",
            {"kind": "control_window", "windows": [copy.deepcopy(new_shared)]},
            slot_start=2,
            slot_stop=4,
        )
    assert ambiguous.value.code == "ambiguous_window_source"
    assert ambiguous.value.details["window_name"] == "shared"
    assert ambiguous.value.details["sources"] == ["integ", "integ2"]

    preview = _preview(
        store,
        "dual-window",
        {
            "kind": "control_window",
            "windows": [copy.deepcopy(new_shared)],
            "binding_id": "b_phase2",
        },
        slot_start=2,
        slot_stop=4,
    )
    assert preview.execution == "feedback_resim"
    assert preview.change_summary["patch_summary"]["window_source_updates"] == {
        "integ2": ["shared"]
    }
    assert preview.first_affected_control_target["binding_id"] == "b_phase2"
    assert preview.first_affected_control_target["target"] == "pm2.theta"
    assert {item["target"] for item in preview.affected_controls} == {"pm2.theta"}
    assert preview.affected_channels == ("hd2",)

    report = recompute_feedback_session(
        store, preview, experiment_id="dual-window-derived"
    ).to_dict()
    meta = report["recompute"]
    derived = store.get_engineering_prepared(meta["new_experiment_id"])
    assert derived is not None
    derived_graph = derived.stored_config["signal_graph"]
    integ_before = next(
        d for d in run.stored_config["signal_graph"]["devices"] if d["id"] == "integ"
    )
    integ_after = next(d for d in derived_graph["devices"] if d["id"] == "integ")
    integ2_before = next(
        d for d in run.stored_config["signal_graph"]["devices"] if d["id"] == "integ2"
    )
    integ2_after = next(d for d in derived_graph["devices"] if d["id"] == "integ2")
    assert integ_after["params"] == integ_before["params"]
    assert [w["name"] for w in integ2_after["params"]["windows"]] == [
        "win_b",
        "shared",
    ]
    assert integ2_after["params"]["windows"][1] == new_shared
    # Unrelated window definitions on the selected integrator stay intact.
    assert integ2_after["params"]["windows"][0] == integ2_before["params"]["windows"][0]
    assert derived_graph["bindings"] == run.stored_config["signal_graph"]["bindings"]
    assert _parent_snapshot(store, "dual-window")["experiment"]["metadata"] == before[
        "experiment"
    ]["metadata"]

    # Explicit channel/source disambiguation selects the same integrator.
    by_channel = _preview(
        store,
        "dual-window",
        {
            "kind": "control_window",
            "windows": [copy.deepcopy(new_shared)],
            "channel": "hd2",
        },
        slot_start=2,
        slot_stop=4,
    )
    assert by_channel.change_summary["patch_summary"]["window_source_updates"] == {
        "integ2": ["shared"]
    }
    assert by_channel.first_affected_control_target["target"] == "pm2.theta"
    # A different window defined only for the second source leaves its sibling
    # window untouched and still reports its selected source update.
    new_win_b = {
        "name": "win_b",
        "start_s": 15e-9,
        "stop_s": 35e-9,
        "integration": "rectangular",
    }
    selected_win_b = _preview(
        store,
        "dual-window",
        {
            "kind": "control_window",
            "windows": [copy.deepcopy(new_win_b)],
            "window_source_device": "integ2",
        },
        slot_start=2,
        slot_stop=4,
    )
    assert selected_win_b.change_summary["patch_summary"]["window_source_updates"] == {
        "integ2": ["win_b"]
    }
    assert selected_win_b.first_affected_control_target["binding_id"] == "b_phase2"


def test_selection_does_not_move_frozen_model_start(tmp_path: Path) -> None:
    doc = _doc(slots=8)
    store, parent_run, _ = _make_store(
        tmp_path, exp_id="frozen-selection", slots=8, doc=doc
    )
    before = _parent_snapshot(store, "frozen-selection")
    original = _strict_trace(parent_run, slots=8)
    preview = _preview(
        store,
        "frozen-selection",
        {"kind": "control_gain", "binding_id": "b_phase", "gain": 6.0, "offset": 0.0},
        slot_start=4,
        slot_stop=6,
    )
    data = preview.to_dict()
    assert data["category"] == "control_gain"
    assert data["operation"] == "control_gain"
    assert data["slot_range"] == [4, 6]
    assert data["selection_range"] == [4, 6]
    assert data["display_range"] == [4, 6]
    assert data["actual_compute_range"] == [0, 8]
    assert data["effective_from_slot"] == 0
    assert data["model_effective_slot"] == 0
    assert data["recomputed_from_slot"] == 0
    assert data["change_summary"]["slot_range"] == [4, 6]
    assert data["change_summary"]["selection_range"] == [4, 6]
    assert data["change_summary"]["effective_from_slot"] == 0
    assert data["change_summary"]["model_effective_slot"] == 0
    assert data["change_summary"]["recomputed_from_slot"] == 0
    assert data["change_summary"]["selection_scope"] == "display_only"
    assert data["first_affected_slot"] == data["first_affected_control_target"]["target_slot"]
    assert data["first_affected_slot"] < 4
    assert any(
        item.get("code") == "frozen_config_effective_from_slot_zero"
        for item in data["diagnostics"]
    )

    report = recompute_feedback_session(
        store, preview, experiment_id="frozen-selection-derived"
    ).to_dict()
    meta = report["recompute"]
    assert meta["effective_from_slot"] == 0
    assert meta["model_effective_slot"] == 0
    assert meta["recomputed_from_slot"] == 0
    assert meta["slot_range"] == [4, 6]
    assert meta["selection_range"] == [4, 6]
    assert meta["display_range"] == [4, 6]
    assert meta["output_range"] == [4, 8]
    assert meta["actual_compute_range"] == [0, 8]
    assert meta["change_summary"]["effective_from_slot"] == 0
    assert meta["change_summary"]["model_effective_slot"] == 0
    assert meta["change_summary"]["recomputed_from_slot"] == 0
    assert meta["feedback"]["selection_scope"] == "display_only"
    assert sorted(int(row["slot"]) for row in report["rows"]) == [4, 5]

    # Independent strict session from slot 0 on the modified original project.
    mutated = copy.deepcopy(doc)
    for dev in mutated["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": 6.0, "offset": 0.0}
    reference_run = prepare_engineering_run(mutated, _settings(8))
    reference = _strict_trace(reference_run, slots=8)
    for slot in range(8):
        got = meta["phase_by_slot"][str(slot)]
        assert _approx(
            got["phase_increments"],
            reference["phases"][slot]["phase_increments"],
            1e-12,
        ), slot
        assert _approx(
            got["lo_phases"], reference["phases"][slot]["lo_phases"], 1e-12
        ), slot
    got_optical = [
        (
            int(item["slot"]),
            str(item["instance"]),
            item.get("op"),
            float(item["value"]),
        )
        for item in meta["optical_records"]
    ]
    ref_optical = [
        (
            int(item["slot"]),
            str(item["instance"]),
            item.get("op"),
            float(item["value"]),
        )
        for item in reference["optical"]
    ]
    assert len(got_optical) == len(ref_optical)
    for got, expected in zip(got_optical, ref_optical, strict=True):
        assert got[:3] == expected[:3]
        assert got[3] == pytest.approx(expected[3], abs=1e-12)

    old_phase = float(
        original["phases"][2]["phase_increments"].get("pm1.theta", 0.0)
    )
    new_phase = float(
        meta["phase_by_slot"]["2"]["phase_increments"].get("pm1.theta", 0.0)
    )
    ref_phase = float(
        reference["phases"][2]["phase_increments"].get("pm1.theta", 0.0)
    )
    assert new_phase == pytest.approx(ref_phase, abs=1e-12)
    assert abs(new_phase - old_phase) > 1e-6
    assert meta["first_different_phase_slot"] == 2
    assert meta["first_optical_difference_slot"] is not None
    assert meta["first_optical_difference_slot"] < 4
    assert meta["first_actual_difference"]["slot"] == min(
        meta["first_different_phase_slot"], meta["first_optical_difference_slot"]
    )
    assert meta["first_actual_difference"]["phase"]["slot"] == 2
    assert meta["first_actual_difference"]["measurement"] is not None
    assert _parent_snapshot(store, "frozen-selection") == before


def test_future_gain_preserves_issued_controls(tmp_path: Path) -> None:
    # Normal delay: policy effective slot 4 applies to new commands only; the
    # parent prefix 0..3 is untouched and identical-gain policy has no diff.
    store, parent_run, _ = _make_store(
        tmp_path, exp_id="future-gain", slots=8, committed=4, doc=_doc(slots=8)
    )
    before = _parent_snapshot(store, "future-gain")
    original = _strict_trace(parent_run, slots=8)
    preview = _preview(
        store,
        "future-gain",
        {
            "kind": "future_gain",
            "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
            "effective_from_slot": 4,
            "random_policy": "same",
        },
        slot_start=4,
        slot_stop=6,
    )
    data = preview.to_dict()
    assert data["category"] == "policy"
    assert data["operation"] == "future_policy"
    assert data["effective_from_slot"] == 4
    assert data["model_effective_slot"] == 4
    assert data["recomputed_from_slot"] == 4
    assert data["first_affected_slot"] == 4
    assert data["slot_range"] == [4, 8]
    assert data["selection_range"] == [4, 6]
    assert data["display_range"] == [4, 8]
    assert data["actual_compute_range"] == [4, 8]
    report = recompute_feedback_session(
        store, preview, branch_name="future-gain-child"
    ).to_dict()
    meta = report["recompute"]
    assert meta["category"] == "policy"
    assert meta["operation"] == "future_policy"
    assert meta["effective_from_slot"] == 4
    assert meta["model_effective_slot"] == 4
    assert meta["recomputed_from_slot"] == 4
    assert meta["selection_range"] == [4, 6]
    assert meta["checkpoint_used"] == 4
    # Past slots 0..3 are replayed unchanged from the parent prefix.
    for slot in range(4):
        assert _approx(
            meta["phase_by_slot"][str(slot)]["phase_increments"],
            original["phases"][slot]["phase_increments"],
            1e-12,
        ), slot
    assert meta["first_actual_difference"]["slot"] == 4
    assert meta["first_actual_difference"]["control"]["target"] == "pm1.theta"
    assert meta["first_different_phase_slot"] == 4
    assert meta["first_optical_difference_slot"] == 4
    child_meta = store.get_branch("future-gain-child", "future-gain")["metadata"]
    assert child_meta["policy"]["controls"]["pm1.theta"]["gain"] == 3.0
    assert child_meta["change"]["effective_from_slot"] == 4
    after = _parent_snapshot(store, "future-gain")
    assert after["branch"] == before["branch"]
    assert after["lineage"] == before["lineage"]
    assert after["result_count"] == before["result_count"]
    assert after["experiment"]["metadata"] == before["experiment"]["metadata"]

    # Same gain/offset as the parent policy emits no observable difference.
    same = _preview(
        store,
        "future-gain",
        {
            "kind": "policy",
            "policy_patch": {"controls": {"pm1.theta": {"gain": 2.0, "offset": 0.1}}},
            "effective_from_slot": 4,
            "random_policy": "same",
        },
        slot_start=4,
        slot_stop=6,
    )
    same_report = recompute_feedback_session(
        store, same, branch_name="future-gain-same"
    ).to_dict()
    same_meta = same_report["recompute"]
    assert same_meta["first_different_phase_slot"] is None
    assert same_meta["first_optical_difference_slot"] is None
    assert same_meta["first_actual_difference"]["slot"] is None
    assert same_meta["first_actual_difference"]["reason"] == "no_observable_difference"

    # Effective slot earlier than the next unexecuted slot is rejected.
    with pytest.raises(RecomputeError) as past:
        _preview(
            store,
            "future-gain",
            {
                "kind": "future_gain",
                "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
                "effective_from_slot": 3,
            },
            slot_start=4,
            slot_stop=6,
        )
    assert past.value.code == "policy_in_past"

    # Delayed driver: controls queued before the effective slot cross it and
    # keep their old gain; the first actual difference can occur after both
    # the effective slot and the selection.
    delayed_doc = _doc(slots=8)
    for dev in delayed_doc["signal_graph"]["devices"]:
        if dev["id"] == "drv":
            dev["params"]["delay_s"] = 120e-9
    delayed_store, _delayed_run, _ = _make_store(
        tmp_path, exp_id="future-delay", slots=8, committed=4, doc=delayed_doc
    )
    fork = delayed_store.load_committed("future-delay/main")
    queued = {
        (int(item["target_slot"]), float(item["value"]))
        for item in (
            _norm_control(c) for c in fork.engineering_state.pending_controls
        )
        if item["target_instance"] == "pm1"
    }
    assert queued, "delayed controls must be queued in flight at the fork commit"
    delayed_preview = _preview(
        delayed_store,
        "future-delay",
        {
            "kind": "future_gain",
            "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
            "effective_from_slot": 4,
            "random_policy": "same",
        },
        slot_start=4,
        slot_stop=6,
    )
    delayed_report = recompute_feedback_session(
        delayed_store, delayed_preview, branch_name="future-delay-child"
    ).to_dict()
    delayed_meta = delayed_report["recompute"]
    queued_by_target = {
        int(item.get("target_slot")): float(item.get("value", 0.0))
        for item in delayed_meta["control_log"]
        if item.get("source_slot") is not None and int(item.get("source_slot")) < 4
    }
    for target_slot, value in queued:
        assert queued_by_target[target_slot] == pytest.approx(value, abs=1e-12)
    for slot, value in queued:
        assert float(
            delayed_meta["phase_by_slot"][str(slot)]["phase_increments"]["pm1.theta"]
        ) == pytest.approx(value, abs=1e-12)
    # New command from source slot 2 (delivered after policy takes effect at 4)
    # uses the new gain and changes optical output only at slot 7.
    new_slot7 = float(
        delayed_meta["phase_by_slot"]["7"]["phase_increments"].get("pm1.theta", 0.0)
    )
    old_slot4 = float(original["phases"][4]["phase_increments"].get("pm1.theta", 0.0))
    assert new_slot7 == pytest.approx(3.0 * (old_slot4 - 0.1) / 2.0, abs=1e-9)
    assert delayed_meta["first_different_phase_slot"] == 7
    assert delayed_meta["first_actual_difference"]["slot"] == 7
    assert delayed_meta["first_optical_difference_slot"] == 7
    assert delayed_meta["first_actual_difference"]["slot"] > delayed_meta["model_effective_slot"]
    assert delayed_meta["selection_range"] == [4, 6]


def _change_spec(kind: str) -> tuple[dict[str, Any], Any]:
    """Change request plus independent doc mutation for a strict reference."""
    if kind == "control_window":
        new_window = {
            "name": "full",
            "start_s": 0.0,
            "stop_s": 30e-9,
            "integration": "rectangular",
        }
        change = {"kind": "window", "windows": [copy.deepcopy(new_window)]}

        def mutate(doc: dict[str, Any]) -> None:
            doc["engineering"]["windows"] = [copy.deepcopy(new_window)]
            for dev in doc["signal_graph"]["devices"]:
                if dev["id"] == "integ":
                    dev["params"]["windows"] = [copy.deepcopy(new_window)]

        return change, mutate
    if kind == "bandwidth":
        change = {"kind": "readout", "channel": "hd1", "patch": {"bandwidth_hz": 5e7}}

        def mutate(doc: dict[str, Any]) -> None:
            for dev in doc["signal_graph"]["devices"]:
                if dev["id"] == "filt":
                    dev["params"]["fc_hz"] = 5e7

        return change, mutate
    if kind == "control_delay":
        change = {
            "kind": "control_delay",
            "binding_id": "b_phase",
            "driver_delay_s": 50e-9,
        }

        def mutate(doc: dict[str, Any]) -> None:
            for dev in doc["signal_graph"]["devices"]:
                if dev["id"] == "drv":
                    dev["params"]["delay_s"] = 50e-9

        return change, mutate
    if kind == "control_gain_zero":
        change = {"kind": "control_gain", "binding_id": "b_phase", "gain": 0.0, "offset": 0.0}

        def mutate(doc: dict[str, Any]) -> None:
            for dev in doc["signal_graph"]["devices"]:
                if dev["id"] == "ctrl":
                    dev["params"] = {"gain": 0.0, "offset": 0.0}

        return change, mutate
    raise AssertionError(kind)


def test_preview_modes_are_distinct_readonly_and_report_ranges(tmp_path: Path) -> None:
    store, run, _ = _make_store(tmp_path, exp_id="preview", slots=8, committed=4)
    before = _parent_snapshot(store, "preview")
    before_exps = sorted(item["experiment_id"] for item in store.list_experiments())
    # 1) original record / layout query.
    layout = _preview(store, "preview", {"kind": "layout"})
    assert layout.preview_kind == "original_record"
    assert layout.execution == "none"
    assert layout.to_dict()["preview_only"] is True
    # 2) offline re-windowing of an unbound window name.
    offline = _preview(
        store,
        "preview",
        {
            "kind": "window",
            "windows": [
                {"name": "inner", "start_s": 10e-9, "stop_s": 30e-9, "integration": "rectangular"}
            ],
        },
    )
    assert offline.preview_kind == "offline_window"
    assert offline.execution == "offline_analysis"
    # 3) readout-only change on the legacy unbound shortcut channel hd2.
    readout_only = _preview(
        store,
        "preview",
        {"kind": "readout", "channel": "hd2", "patch": {"bandwidth_hz": 5e7}},
    )
    assert readout_only.preview_kind == "readout_only"
    assert readout_only.execution in {"local", "full_recompute"}
    assert readout_only.requires_feedback_recompute is False
    # 4) future policy branch.
    policy = _preview(
        store,
        "preview",
        {
            "kind": "policy",
            "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
            "effective_from_slot": 4,
        },
    )
    assert policy.preview_kind == "policy_branch"
    assert policy.execution == "branch"
    assert policy.requires_new_branch is True
    assert policy.first_affected_control_target is not None
    assert policy.first_affected_control_target["target"] == "pm1.theta"
    assert policy.first_affected_control_target["target_slot"] == 4
    assert policy.response_history is not None
    assert policy.checkpoint_slot is not None
    assert policy.to_dict()["actual_compute_range"] == [4, 8]
    assert policy.to_dict()["display_range"] == [4, 8]
    # 5) closed-loop resimulation changes (window / bandwidth / delay).
    for kind in ("control_window", "bandwidth", "control_delay"):
        change, _mutate = _change_spec(kind)
        plan = _preview(store, "preview", change)
        data = plan.to_dict()
        assert plan.preview_kind == "feedback_resim", kind
        assert plan.execution == "feedback_resim", kind
        assert plan.requires_feedback_recompute is True
        assert plan.requires_new_experiment is True
        assert plan.requires_new_branch is False
        assert plan.first_affected_control_target is not None
        assert plan.first_affected_control_target["target_slot"] >= 2
        assert any(item["target_slot"] >= 4 for item in plan.affected_controls)
        assert plan.response_history is not None
        assert data["actual_compute_range"] == [0, 8]
        assert data["display_range"] == [2, 4]
        assert data["output_range"] == [2, 8]
        assert data["budget"]["recompute_slots"] == 8 or data["budget"]["recompute_slots"] >= 8
        assert data["pairing"]["paired"] is True
        assert data["checkpoint_slot"] is not None, (
            kind,
            data["checkpoint_status"],
            data["diagnostics"],
        )
        assert data["fallback_reason"] in {
            "response_model_change_requires_new_history",
            "frozen_engineering_config_changed",
            "no_checkpoint_before_start",
        }
    # Preview is strictly read-only: no new experiment/branch/commit/report.
    after = _parent_snapshot(store, "preview")
    assert after == before
    assert sorted(item["experiment_id"] for item in store.list_experiments()) == before_exps


@pytest.mark.parametrize("kind", ["control_window", "bandwidth", "control_delay"])
def test_feedback_resim_matches_strict_reference_event_windows_controls_and_phase(
    tmp_path: Path, kind: str
) -> None:
    store, parent_run, _ = _make_store(tmp_path, exp_id="cfg", slots=8)
    parent_before = _parent_snapshot(store, "cfg")
    change, mutate = _change_spec(kind)
    preview = _preview(store, "cfg", change)
    assert preview.execution == "feedback_resim"
    parent_expected_slot = int(preview.first_affected_control_target["target_slot"])
    assert parent_expected_slot >= 2
    assert any(item["target_slot"] >= 4 for item in preview.affected_controls)
    report = recompute_feedback_session(
        store, preview, command_id=f"cmd-{kind}", digest=f"digest-{kind}"
    )
    report_dict = report.to_dict()
    meta = report_dict["recompute"]
    new_exp_id = meta["new_experiment_id"]
    assert new_exp_id and new_exp_id != "cfg"
    derived = meta["derived_experiment"]
    assert derived["parent"]["experiment_id"] == "cfg"
    assert derived["parent"]["commit_id"] == parent_before["branch"]["commit_id"]
    assert derived["engineering_identity"] != parent_run.identity
    assert derived["prepared_fingerprint"] == parent_run.prepared.fingerprint
    assert derived["signal_plan_fingerprint"] != parent_run.signal_plan.fingerprint
    if kind != "control_delay":
        assert derived["engineering_fingerprint"] != parent_run.engineering_fingerprint
    assert derived["calibration_rebuilt"] is True
    assert derived["reconstructed_from_parent_checkpoint"] is False
    # Frozen engineering config change cannot reuse the old checkpoint state.
    assert meta["checkpoint_used"] is None
    assert meta["recomputed_from_slot"] == 0
    assert meta["truly_reused_slots"] == 0
    assert meta["compatible_checkpoint"] is False
    assert meta["samples"]["regenerated"] is True
    assert meta["samples"]["reused_ideal_samples"] is False
    if kind == "bandwidth":
        assert meta["response_history"]["required"] is True
        assert meta["fallback_reason"] == "response_model_change_requires_new_history"
    else:
        assert meta["fallback_reason"] in {
            "frozen_engineering_config_changed",
            "no_checkpoint_before_start",
        }
    # Parent experiment commits, results and reports are byte-stable.
    assert _parent_snapshot(store, "cfg") == parent_before

    # Independent strict reference built directly from the mutated source doc.
    ref_doc = _doc(slots=8)
    mutate(ref_doc)
    ref_run = _prepare(ref_doc, slots=8)
    ref = _strict_trace(ref_run, slots=8)
    # Event sequence and subsequent optical readouts: compare reference with
    # stored target experiment records in commit order, not just control logs.
    target_rows = _query_rows(store, new_exp_id, f"{new_exp_id}/main", kind="record")
    target_optical = [
        {
            "slot": int((row.get("payload") or {}).get("slot", 0)),
            "instance": str((row.get("payload") or {}).get("instance")),
            "op": (row.get("payload") or {}).get("op"),
            "value": float((row.get("payload") or {}).get("value")),
        }
        for row in target_rows
        if (row.get("payload") or {}).get("op") == "homodyne"
    ]
    assert len(target_optical) == len(ref["optical"])
    for got, expected in zip(target_optical, ref["optical"], strict=True):
        assert got["slot"] == expected["slot"]
        assert got["instance"] == expected["instance"]
        assert got["op"] == expected["op"]
        assert got["value"] == pytest.approx(expected["value"], abs=1e-12)
    # Report optical records and first optical difference agree with reference.
    assert len(meta["optical_records"]) == len(ref["optical"])
    for got, expected in zip(meta["optical_records"], ref["optical"], strict=True):
        assert got["slot"] == expected["slot"]
        assert got["instance"] == expected["instance"]
        assert float(got["value"]) == pytest.approx(expected["value"], abs=1e-12)
    # Valid windows per slot: reference vs target stored window results.
    target_window_rows = _query_rows(store, new_exp_id, f"{new_exp_id}/main", kind="window")
    target_windows: dict[int, dict[str, dict[str, Any]]] = {}
    for row in target_window_rows:
        payload = row.get("payload") or {}
        if str(payload.get("detector")) != "hd1":
            continue
        slot = int(
            payload.get("slot")
            if payload.get("slot") is not None
            else math.floor(float(payload.get("start_s", 0.0)) / PERIOD + 1e-9)
        )
        target_windows.setdefault(slot, {})[str(payload.get("name"))] = payload
    for slot in range(8):
        assert slot in target_windows
        for _key, ref_win in ref["windows"][slot].items():
            if str(ref_win.get("detector")) != "hd1":
                continue
            name = str(ref_win.get("name"))
            got_win = target_windows[slot].get(name)
            assert got_win is not None, (slot, name)
            assert bool(got_win.get("valid")) is bool(ref_win.get("valid"))
            if ref_win.get("valid"):
                assert float(got_win["value"]) == pytest.approx(float(ref_win["value"]), abs=1e-12)
    # Report rows in the selection [2,4) carry regenerated target windows.
    by_slot = {row["slot"]: row for row in report_dict["rows"]}
    assert sorted(by_slot) == [2, 3]
    for slot in (2, 3):
        for item in by_slot[slot]["windows"]:
            ref_win = ref["windows"][slot][f"hd1:{item['name']}"]
            assert item["new_valid"] is bool(ref_win["valid"])
            if ref_win.get("valid"):
                assert item["new"] == pytest.approx(float(ref_win["value"]), abs=1e-12)
            assert item["regenerated"] is True
    # Control timing and phase increments per slot match the strict reference.
    for slot in range(8):
        ref_phase = ref["phases"][slot]
        got_phase = meta["phase_by_slot"][str(slot)]
        assert _approx(
            got_phase["phase_increments"], ref_phase["phase_increments"], 1e-12
        ), slot
        assert _approx(got_phase["lo_phases"], ref_phase["lo_phases"], 1e-12), slot
    # First differing phase is a real physical phase change at/after slot 4.
    ref_phase_values = [
        float(ref["phases"][slot]["phase_increments"].get("pm1.theta", 0.0))
        for slot in range(8)
    ]
    # Reference without control change gives the original phase sequence.
    original_ref = _strict_trace(parent_run, slots=8)
    original_phase_values = [
        float(original_ref["phases"][slot]["phase_increments"].get("pm1.theta", 0.0))
        for slot in range(8)
    ]
    expected_first_phase_slot = next(
        slot
        for slot in range(8)
        if abs(ref_phase_values[slot] - original_phase_values[slot]) > 1e-12
    )
    assert expected_first_phase_slot == parent_expected_slot
    assert any(
        abs(ref_phase_values[slot] - original_phase_values[slot]) > 1e-12
        for slot in range(4, 8)
    )
    assert meta["first_different_phase_slot"] == expected_first_phase_slot
    assert meta["first_different_phase"]["slot"] == expected_first_phase_slot
    assert meta["first_different_phase"]["target"] == "pm1.theta"
    # V11b: independent full reference proves real optical readout changes.
    ref_diff = next(
        (
            (got, old)
            for got, old in zip(ref["optical"], original_ref["optical"], strict=True)
            if got["slot"] == expected_first_phase_slot
            and abs(float(got["value"]) - float(old["value"])) > 1e-9
        ),
        None,
    )
    assert ref_diff is not None, kind
    ref_got, ref_old = ref_diff
    assert ref_got["instance"] == "hd2"
    assert meta["first_optical_difference"] is not None
    assert meta["first_optical_difference"]["slot"] == ref_got["slot"]
    assert meta["first_optical_difference"]["instance"] == ref_got["instance"]
    assert meta["first_optical_difference"]["difference"] == pytest.approx(
        ref_got["value"] - ref_old["value"], abs=1e-9
    )
    assert meta["optical_differences"]["changed_slots"]
    assert any(slot >= 4 for slot in meta["optical_differences"]["changed_slots"])
    # Final active state, delivered/pending windows and pending controls.
    target_session = store.load_committed(f"{new_exp_id}/main", "HEAD")
    ref_session = ref["session"]
    assert target_session.phase == "completed"
    assert target_session.settled is True
    assert ref_session.settled is True
    assert int(target_session.run_state.active_peak) == int(ref_session.run_state.active_peak)
    assert int(target_session.completed_slots) == int(ref_session.completed_slots) == 8
    assert _approx(_pending_controls(target_session), _pending_controls(ref_session), 1e-12)
    assert _approx(
        meta["pending_controls"]["engineering"],
        [
            dict(item)
            for item in (
                getattr(target_session.engineering_state, "pending_controls", ()) or ()
            )
        ],
        1e-12,
    ) or meta["pending_controls"]["engineering"] == []
    got_all_pending = sorted(
        [
            _norm_control(item)
            for item in (
                list(meta["pending_controls"]["engineering"])
                + list(meta["pending_controls"]["optical"])
            )
        ],
        key=lambda c: (
            c["target_slot"],
            c["target_instance"],
            c["target_param"],
            c["value"],
            str(c.get("applied_slot")),
        ),
    )
    assert _approx(got_all_pending, _pending_controls(ref_session), 1e-12)
    # Target's undelivered window queue matches the strict reference exactly.
    ref_pending = sorted(
        [
            (w.get("event_id"), w.get("value"), w.get("available_s"))
            for w in ref_session.engineering_state.pending_windows
        ],
        key=lambda x: str(x[0]),
    )
    got_pending = sorted(
        [
            (w.get("event_id"), w.get("value"), w.get("available_s"))
            for w in meta["pending_windows"]
        ],
        key=lambda x: str(x[0]),
    )
    assert _approx(got_pending, ref_pending, 1e-12)
    # Control timeline preserves target slots and values from the reference.
    ref_controls = [_norm_control(item) for item in ref_session.engineering_state.control_log]
    got_controls = [_norm_control(item) for item in meta["control_log"]]
    assert len(got_controls) == len(ref_controls)
    for got, expected in zip(got_controls, ref_controls, strict=True):
        assert got["target_slot"] == expected["target_slot"]
        assert got["target_instance"] == expected["target_instance"]
        assert got["value"] == pytest.approx(expected["value"], abs=1e-12)


def test_feedback_full_fallback_without_checkpoint_and_parent_preserved(tmp_path: Path) -> None:
    # Single commit at slot 8: no checkpoint before selection start [2,4).
    store, run, _ = _make_store(tmp_path, exp_id="nocp", slots=8, commit_step=None)
    before = _parent_snapshot(store, "nocp")
    change, _mutate = _change_spec("control_window")
    preview = _preview(store, "nocp", change)
    assert preview.execution == "feedback_resim"
    assert preview.checkpoint_slot is None
    assert preview.fallback_reason == "no_checkpoint_before_start"
    report = recompute_feedback_session(
        store, preview, command_id="cmd-nocp", digest="digest-nocp"
    )
    meta = report.to_dict()["recompute"]
    assert meta["checkpoint_used"] is None
    assert meta["recomputed_from_slot"] == 0
    assert meta["fallback_reason"] == "no_checkpoint_before_start"
    assert meta["new_experiment_id"]
    diagnostics = [item["code"] for item in preview.diagnostics]
    assert "no_checkpoint" in diagnostics
    assert _parent_snapshot(store, "nocp") == before


def test_policy_branch_reuses_nonzero_prefix_and_matches_strict_reference(
    tmp_path: Path,
) -> None:
    store, parent_run, _ = _make_store(tmp_path, exp_id="pol", slots=8, committed=4)
    before = _parent_snapshot(store, "pol")
    change = {
        "kind": "policy",
        "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
        "effective_from_slot": 4,
        "random_policy": "same",
    }
    preview = _preview(store, "pol", change)
    assert preview.preview_kind == "policy_branch"
    assert preview.execution == "branch"
    assert preview.checkpoint_slot == 4
    assert preview.first_affected_slot == 4
    assert preview.replay_prefix_range == (4, 4) or preview.replay_prefix_range is None
    report = recompute_feedback_session(
        store, preview, command_id="cmd-policy", digest="digest-policy"
    )
    meta = report.to_dict()["recompute"]
    branch = meta["branch"]
    assert branch["branch"] != "main"
    assert branch["parent_commit_id"] == before["branch"]["commit_id"]
    assert branch["policy"]["controls"]["pm1.theta"]["gain"] == 3.0
    assert branch["metadata"]["parent_commit_id"] == before["branch"]["commit_id"]
    assert (
        branch["metadata"]["parent_policy_version"] is not None
        or "parent_commit_id" in branch["metadata"]
    )
    assert meta["checkpoint_used"] == 4
    assert meta["truly_reused_slots"] == 4
    assert meta["recomputed_from_slot"] == 4
    assert meta["new_experiment_id"] is None
    assert meta["samples"]["regenerated"] is True
    assert meta["samples"]["reused_ideal_samples"] is False
    # Parent branch is untouched and a child branch now exists.
    assert store.get_branch("main", "pol")["commit_id"] == before["branch"]["commit_id"]
    assert len(store.list_branches("pol")) == 2
    assert _parent_snapshot(store, "pol")["lineage"] == before["lineage"]

    # Strict segmented reference from slot 0: old prefix slots 0..3, then the
    # new policy from slot 4 onward, advanced event by event.
    policy = branch["policy"]
    reference = _strict_trace(parent_run, slots=8, policy=policy, policy_at=4)
    fork_head = branch["fork_commit_id"]
    child_start = store.load_committed(branch["branch_id"], fork_head)
    assert int(child_start.completed_slots) == 4
    # Advance child from its fork commit event by event and compare to the
    # strict reference suffix event-by-event.
    child_session = child_start
    child_events: list[dict[str, Any]] = []
    ref_events = reference["events"]
    # Reference events before slot 4 are the old-prefix events; skip events
    # whose completed slot count is <= 4 and slot < 4.
    ref_suffix = [
        ev for ev in ref_events if not (ev["slot"] < 4 and ev["completed_slots"] <= 4)
    ]
    # Build reference suffix more precisely by re-running events from the
    # boundary after 4 slots with the policy applied.
    prefix_session = open_session(parent_run)
    for _ in range(4):
        prefix_session = advance(prefix_session, unit="slot").session
    prefix_session = dataclasses.replace(
        prefix_session,
        run_state=apply_policy_to_state(prefix_session.run_state, policy),
        identity=prefix_session.identity + ":strict",
    )
    ref_boundary_events: list[dict[str, Any]] = []
    while not (prefix_session.settled and prefix_session.completed_slots >= 8):
        transition = advance(prefix_session, unit="event")
        prefix_session = transition.session
        recs = [
            {
                "slot": int(r.get("slot", transition.slot or 0)),
                "instance": r.get("instance"),
                "op": r.get("op"),
                "value": r.get("value"),
            }
            for r in transition.records
            if r.get("op") == "homodyne"
        ]
        ref_boundary_events.append(
            {
                "slot": int(
                    transition.slot
                    if transition.slot is not None
                    else prefix_session.run_state.slot
                ),
                "event_index": int(
                    transition.event_index
                    if transition.event_index is not None
                    else prefix_session.run_state.event_index
                ),
                "completed_slots": int(transition.completed_slots),
                "records": recs,
                "pending_controls": _pending_controls(prefix_session),
            }
        )
    while not (child_session.settled and child_session.completed_slots >= 8):
        transition = advance(child_session, unit="event")
        child_session = transition.session
        recs = [
            {
                "slot": int(r.get("slot", transition.slot or 0)),
                "instance": r.get("instance"),
                "op": r.get("op"),
                "value": r.get("value"),
            }
            for r in transition.records
            if r.get("op") == "homodyne"
        ]
        child_events.append(
            {
                "slot": int(
                    transition.slot
                    if transition.slot is not None
                    else child_session.run_state.slot
                ),
                "event_index": int(
                    transition.event_index
                    if transition.event_index is not None
                    else child_session.run_state.event_index
                ),
                "completed_slots": int(transition.completed_slots),
                "records": recs,
                "pending_controls": _pending_controls(child_session),
            }
        )
    assert len(child_events) == len(ref_boundary_events)
    for offset, (got_ev, exp_ev) in enumerate(
        zip(child_events, ref_boundary_events, strict=True)
    ):
        assert got_ev["slot"] == exp_ev["slot"], offset
        assert got_ev["event_index"] == exp_ev["event_index"], offset
        assert got_ev["completed_slots"] == exp_ev["completed_slots"], offset
        assert _approx(got_ev["records"], exp_ev["records"], 1e-12), offset
        assert _approx(
            got_ev["pending_controls"], exp_ev["pending_controls"], 1e-12
        ), offset
    # Final readout, pending queue and committed final session match reference.
    final_child = store.load_committed(branch["branch_id"], "HEAD")
    assert final_child.phase == "completed"
    assert final_child.settled is True
    assert int(final_child.completed_slots) == 8
    assert _approx(_pending_controls(final_child), _pending_controls(prefix_session), 1e-12)
    # Phase differences and real optical readout differences vs original parent.
    parent_trace = _strict_trace(parent_run, slots=8)
    # Use captured target phases in metadata for all slots.
    orig_phase = {str(k): v for k, v in parent_trace["phases"].items()}
    first_phase_diff = next(
        slot
        for slot in range(8)
        if abs(
            float(meta["phase_by_slot"][str(slot)]["phase_increments"].get("pm1.theta", 0.0))
            - float(orig_phase[str(slot)]["phase_increments"].get("pm1.theta", 0.0))
        )
        > 1e-12
    )
    assert first_phase_diff >= 4
    assert meta["first_different_phase_slot"] == first_phase_diff
    assert meta["first_optical_difference"] is not None
    assert meta["first_optical_difference"]["slot"] >= 4
    assert meta["first_optical_difference"]["instance"] == "hd2"
    assert abs(float(meta["first_optical_difference"]["difference"])) > 1e-9


def test_feedback_rejections_and_closed_loop_off_reproduces_open_loop(
    tmp_path: Path,
) -> None:
    store, run, _ = _make_store(tmp_path, exp_id="rej", slots=8)
    # Unknown control target is rejected with a stable code.
    with pytest.raises(RecomputeError) as unknown:
        _preview(
            store,
            "rej",
            {"kind": "control_gain", "target": "nope.theta", "gain": 1.0},
        )
    assert unknown.value.code == "unknown_control_target"
    # Unknown binding / unsupported feedback combination is rejected.
    with pytest.raises(RecomputeError) as bogus_binding:
        _preview(
            store,
            "rej",
            {
                "kind": "window",
                "windows": [copy.deepcopy(FULL_WINDOW)],
                "binding_id": "bogus",
            },
        )
    assert bogus_binding.value.code == "unknown_control_target"
    with pytest.raises(RecomputeError) as bypass:
        _preview(
            store,
            "rej",
            {
                "kind": "window",
                "windows": [copy.deepcopy(FULL_WINDOW)],
                "feeds_control": False,
            },
        )
    assert bypass.value.code == "unsupported_feedback_combination"
    # v1 legacy engineering project has no signal bindings; feedback control
    # changes are explicitly rejected instead of silently running open loop.
    doc_v1 = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc_v1["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    run_v1 = prepare_engineering_run(
        doc_v1["project"], _settings(4), None, None, doc_v1["engineering"]
    )
    store_v1 = ExperimentStore(tmp_path / "v1.db")
    store_v1.create_experiment("v1", run_v1, engineering_run=run_v1)
    session = open_session(run_v1)
    for _ in range(4):
        transition = advance(session)
        session = transition.session
        _commit(store_v1, "v1", store_v1.get_branch("main", "v1")["branch_id"], transition)
    with pytest.raises(RecomputeError) as v1_reject:
        plan_recompute(
            store_v1,
            {
                "experiment_id": "v1",
                "branch": "main",
                "detector": "hd",
                "slot_start": 1,
                "slot_stop": 3,
            },
            {"kind": "control_delay", "driver_delay_s": 10e-9},
        )
    assert v1_reject.value.code == "feedback_unavailable"
    # Control gain 0 + offset 0 must reproduce an independent open-loop
    # reference where the phase binding is removed from the signal graph.
    change, _mutate = _change_spec("control_gain_zero")
    preview = _preview(store, "rej", change)
    assert preview.execution == "feedback_resim"
    report = recompute_feedback_session(
        store, preview, command_id="cmd-off", digest="digest-off"
    )
    meta = report.to_dict()["recompute"]
    new_exp = meta["new_experiment_id"]
    assert new_exp
    open_doc = _doc(slots=8)
    open_doc["signal_graph"]["bindings"] = [
        item for item in open_doc["signal_graph"]["bindings"] if item["id"] != "b_phase"
    ]
    open_run = _prepare(open_doc, slots=8)
    open_ref = _strict_trace(open_run, slots=8)
    target_rows = _query_rows(store, new_exp, f"{new_exp}/main", kind="record")
    target_optical = [
        {
            "slot": int((row.get("payload") or {}).get("slot", 0)),
            "instance": str((row.get("payload") or {}).get("instance")),
            "op": (row.get("payload") or {}).get("op"),
            "value": float((row.get("payload") or {}).get("value")),
        }
        for row in target_rows
        if (row.get("payload") or {}).get("op") == "homodyne"
    ]
    assert len(target_optical) == len(open_ref["optical"])
    for got, expected in zip(target_optical, open_ref["optical"], strict=True):
        assert got["slot"] == expected["slot"]
        assert got["instance"] == expected["instance"]
        assert got["value"] == pytest.approx(expected["value"], abs=1e-12)
    for slot in range(8):
        assert float(
            meta["phase_by_slot"][str(slot)]["phase_increments"].get("pm1.theta", 0.0)
        ) == pytest.approx(
            float(open_ref["phases"][slot]["phase_increments"].get("pm1.theta", 0.0)),
            abs=1e-12,
        )
    assert (
        meta["first_different_phase_slot"]
        == preview.first_affected_control_target["target_slot"]
    )
    assert meta["first_different_phase_slot"] >= 2
    assert meta["first_optical_difference_slot"] is not None
    assert meta["first_optical_difference_slot"] >= 2


def test_feedback_recompute_command_api_idempotency_and_export(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from cvsim.lab.experiment_commands import (
        configure_default_service,
        reset_default_service,
    )
    from cvsim.lab.experiment_export import export_analysis_report
    from cvsim.lab.server import app

    store, run, _ = _make_store(tmp_path, exp_id="api-fb", slots=8)
    before = _parent_snapshot(store, "api-fb")
    change, _mutate = _change_spec("bandwidth")
    client = TestClient(app)
    configure_default_service(store=store)
    try:
        preview_resp = client.post(
            "/network/experiments/api-fb/branches/main/recompute/preview",
            json={
                "source": {"slot_start": 2, "slot_stop": 4},
                "change": change,
            },
        )
        assert preview_resp.status_code == 200, preview_resp.text
        preview = preview_resp.json()
        assert preview["preview_kind"] == "feedback_resim"
        assert preview["requires_new_experiment"] is True
        assert preview["first_affected_control_target"] is not None
        assert preview["response_history"] is not None
        assert preview["output_range"] == [2, 8]
        assert preview["actual_compute_range"] == [0, 8]
        assert preview["display_range"] == [2, 4]
        assert preview["preview_digest"]
        assert _parent_snapshot(store, "api-fb") == before
        parent_session = store.load_committed(
            before["branch"]["branch_id"], before["branch"]["commit_id"]
        )
        body = {
            "command_id": "cmd-api-fb",
            "op": "recompute",
            "source": {
                "experiment_id": "api-fb",
                "branch": "main",
                "slot_start": 2,
                "slot_stop": 4,
            },
            "change": change,
            "preview_digest": preview["preview_digest"],
            "expected_head": {
                "commit_id": before["branch"]["commit_id"],
                "version": before["branch"]["version"],
            },
            "expected_cursor": {
                "setting": parent_session.setting_name,
                "setting_index": parent_session.setting_index,
                "phase": parent_session.phase,
                "slot": parent_session.run_state.slot,
                "event_index": parent_session.run_state.event_index,
                "slot_open": bool(parent_session.run_state.slot_open),
                "completed_slots": parent_session.completed_slots,
            },
        }
        first = client.post(
            "/network/experiments/api-fb/branches/main/recompute/execute",
            json=body,
        )
        assert first.status_code == 200, first.text
        receipt = first.json()
        assert receipt["status"] == "completed"
        detail = receipt["detail"]
        report = detail["report"]
        assert report["recompute"]["preview_kind"] == "feedback_resim"
        assert report["recompute"]["execution"] == "feedback_resim"
        assert report["recompute"]["new_experiment_id"] == detail["new_experiment_id"]
        assert (
            report["recompute"]["fallback_reason"]
            == "response_model_change_requires_new_history"
        )
        assert report["recompute"]["checkpoint_used"] is None
        assert report["recompute"]["samples"]["regenerated"] is True
        fallback = detail["comparison"]["summary"]["fallback_position"]
        assert fallback["preview_kind"] == "feedback_resim"
        assert fallback["new_experiment_id"] == detail["new_experiment_id"]
        # Duplicate command retry returns the same report/new experiment.
        dup = client.post(
            "/network/experiments/api-fb/branches/main/recompute/execute",
            json=body,
        )
        assert dup.status_code == 200, dup.text
        dup_receipt = dup.json()
        assert dup_receipt["duplicate"] is True
        assert dup_receipt["detail"]["report_id"] == detail["report_id"]
        assert dup_receipt["detail"]["new_experiment_id"] == detail["new_experiment_id"]
        # Parent experiment commits/results stay unchanged; report is stored on the parent.
        after = _parent_snapshot(store, "api-fb")
        assert after["experiment"] == before["experiment"]
        assert after["branch"] == before["branch"]
        assert after["lineage"] == before["lineage"]
        assert after["result_count"] == before["result_count"]
        stored = store.get_report(
            "api-fb", before["branch"]["branch_id"], report["report_id"]
        )
        assert stored is not None and stored["kind"] == "recompute_feedback"
        export_resp = client.get(
            f"/network/experiments/api-fb/branches/main/recompute/reports/{report['report_id']}/export",
            params={"format": "json"},
        )
        assert export_resp.status_code == 200, export_resp.text
        exported = export_resp.json()
        assert exported["report"]["recompute"]["new_experiment_id"] == detail["new_experiment_id"]
        assert exported["checksum"]["value"]
        exported = export_analysis_report(report)
        assert exported["report"]["recompute"]["preview_kind"] == "feedback_resim"
    finally:
        reset_default_service()


def _independent_hd2_windows(
    doc: dict[str, Any], *, slots: int = 8
) -> dict[tuple[int, str], dict[str, Any]]:
    run = prepare_engineering_run(doc, _settings(slots))
    session = open_session(run)
    out: dict[tuple[int, str], dict[str, Any]] = {}
    for _ in range(slots):
        transition = advance(session, unit="slot")
        session = transition.session
        for window in (transition.engineering or {}).get("windows", []) or []:
            if str(window.get("detector")) != "hd2":
                continue
            slot = int(math.floor(float(window["start_s"]) / PERIOD + 1e-9))
            out[(slot, str(window.get("name")))] = dict(window)
    return out


def test_p82_same_name_window_identity(tmp_path: Path) -> None:
    from cvsim.lab.experiment_export import (
        analysis_report_to_csv,
        export_analysis_report,
    )

    doc = _dual_chain_doc(slots=8)
    store, run, _session = _make_store(
        tmp_path, exp_id="p82-window", slots=8, doc=doc
    )
    before = _parent_snapshot(store, "p82-window")
    source = {
        "experiment_id": "p82-window",
        "branch": "main",
        "detector": "hd2",
        "slot_start": 2,
        "slot_stop": 4,
    }
    same_shared = {
        "name": "shared",
        "start_s": 10e-9,
        "stop_s": 30e-9,
        "integration": "rectangular",
    }
    same_change = {
        "kind": "window",
        "binding_id": "b_phase2",
        "windows": [copy.deepcopy(same_shared)],
    }
    preview = plan_recompute(store, source, same_change)
    assert preview.execution == "feedback_resim"
    assert preview.change_summary["patch_summary"]["window_source_updates"] == {
        "integ2": ["shared"]
    }
    report = recompute_feedback_session(
        store, preview, experiment_id="p82-window-same"
    ).to_dict()
    assert len(report["rows"]) == 2
    for offset, row in enumerate(report["rows"]):
        slot = 2 + offset
        shared_rows = [w for w in row["windows"] if w["name"] == "shared"]
        assert len(shared_rows) == 1
        item = shared_rows[0]
        assert item["original_valid"] is True and item["new_valid"] is True
        assert item["original"] is not None and item["new"] is not None
        assert item["difference"] == pytest.approx(0.0, abs=1e-12)
        assert item["window_source_device"] == "integ2"
        assert item["original_window"]["window_source_device"] == "integ2"
        assert item["start_s"] == pytest.approx((slot + 0.25) * PERIOD, abs=1e-18)
        assert item["stop_s"] == pytest.approx((slot + 0.75) * PERIOD, abs=1e-18)
        assert item["original_window"]["start_s"] == pytest.approx(
            (slot + 0.25) * PERIOD, abs=1e-18
        )
        assert item["delivery"]["delivered"] is True
    # Slot 2 both sides trace to integ2's [90, 110) ns window.
    slot2_shared = next(
        w for w in report["rows"][0]["windows"] if w["name"] == "shared"
    )
    assert slot2_shared["original_window"]["start_s"] == pytest.approx(90e-9, abs=1e-18)
    assert slot2_shared["stop_s"] == pytest.approx(110e-9, abs=1e-18)

    # Modify the second chain's shared window to [5, 25) ns and compare with an
    # independent run whose integ2 definition was edited before running.
    new_shared = {
        "name": "shared",
        "start_s": 5e-9,
        "stop_s": 25e-9,
        "integration": "rectangular",
    }
    preview_edit = plan_recompute(
        store,
        source,
        {
            "kind": "window",
            "binding_id": "b_phase2",
            "windows": [copy.deepcopy(new_shared)],
        },
    )
    report_edit = recompute_feedback_session(
        store, preview_edit, experiment_id="p82-window-edit"
    ).to_dict()
    independent_doc = copy.deepcopy(doc)
    for device in independent_doc["signal_graph"]["devices"]:
        if device["id"] == "integ2":
            device["params"]["windows"][1] = copy.deepcopy(new_shared)
    expected = _independent_hd2_windows(independent_doc, slots=8)
    for offset, row in enumerate(report_edit["rows"]):
        slot = 2 + offset
        item = next(w for w in row["windows"] if w["name"] == "shared")
        assert item["window_source_device"] == "integ2"
        assert item["new_valid"] is True
        assert item["original_valid"] is True
        assert item["new"] == pytest.approx(expected[(slot, "shared")]["value"], abs=1e-12)
        assert item["start_s"] == pytest.approx((slot + 0.125) * PERIOD, abs=1e-18)
        assert item["stop_s"] == pytest.approx((slot + 0.625) * PERIOD, abs=1e-18)
        assert item["window_source_device"] == expected[(slot, "shared")][
            "window_source_device"
        ]
    derived = store.get_engineering_prepared(
        report_edit["recompute"]["new_experiment_id"]
    )
    assert derived is not None
    derived_graph = derived.stored_config["signal_graph"]
    integ_before = next(
        d for d in run.stored_config["signal_graph"]["devices"] if d["id"] == "integ"
    )
    integ_after = next(
        d for d in derived_graph["devices"] if d["id"] == "integ"
    )
    assert integ_after["params"] == integ_before["params"]
    assert derived_graph["bindings"] == run.stored_config["signal_graph"]["bindings"]

    # Swapping device and binding order in the graph must not change results.
    reordered = _dual_chain_doc(slots=8)
    reordered["signal_graph"]["devices"] = list(
        reversed(reordered["signal_graph"]["devices"])
    )
    reordered["signal_graph"]["bindings"] = list(
        reversed(reordered["signal_graph"]["bindings"])
    )
    reordered["signal_graph"]["connections"] = list(
        reversed(reordered["signal_graph"]["connections"])
    )
    reordered_store, _r_run, _ = _make_store(
        tmp_path, exp_id="p82-window-reorder", slots=8, doc=reordered
    )
    reordered_preview = plan_recompute(
        reordered_store,
        source | {"experiment_id": "p82-window-reorder"},
        same_change,
    )
    reordered_report = recompute_feedback_session(
        reordered_store,
        reordered_preview,
        experiment_id="p82-window-reorder-derived",
    ).to_dict()
    for row_a, row_b in zip(report["rows"], reordered_report["rows"], strict=True):
        shared_a = next(w for w in row_a["windows"] if w["name"] == "shared")
        shared_b = next(w for w in row_b["windows"] if w["name"] == "shared")
        for key in (
            "name",
            "window_source_device",
            "original",
            "new",
            "difference",
            "start_s",
            "stop_s",
        ):
            assert shared_a[key] == shared_b[key], key

    # Reopening the database and exporting JSON/CSV keep the same values.
    store.put_report(
        "p82-window", "p82-window/main", report_edit["report_id"], report_edit
    )
    db_path = tmp_path / "p82-window.db"
    store.close()
    reopened = ExperimentStore(db_path)
    stored = reopened.get_report(
        "p82-window", "p82-window/main", report_edit["report_id"]
    )
    assert stored is not None
    assert stored["payload"]["rows"] == report_edit["rows"]
    exported = export_analysis_report(report_edit)
    assert exported["report"]["rows"] == report_edit["rows"]
    csv_rows = list(csv.reader(io.StringIO(analysis_report_to_csv(report_edit))))
    header, body = csv_rows[0], csv_rows[1:]
    assert len(body) == len(report_edit["rows"]) * len(report_edit["rows"][0]["windows"])
    for cells, (_row, window) in zip(
        [dict(zip(header, item, strict=True)) for item in body],
        [
            (row, window)
            for row in report_edit["rows"]
            for window in row["windows"]
        ],
        strict=True,
    ):
        assert cells["detector"] == "hd2"
        assert cells["window"] == window["name"]
        assert float(cells["new"]) == pytest.approx(window["new"], abs=1e-12)
        assert float(cells["original"]) == pytest.approx(window["original"], abs=1e-12)
    reopened.close()

    after = _parent_snapshot(ExperimentStore(db_path), "p82-window")
    for key in ("experiment", "branch", "lineage", "result_count"):
        assert after[key] == before[key], key
    assert after["reports"][: len(before["reports"])] == before["reports"]


def test_p82_ambiguous_legacy_window_marks_recompute(tmp_path: Path) -> None:
    from cvsim.lab.experiment_compat import assess_report_compatibility

    doc = _dual_chain_doc(slots=8)
    store, _run, _session = _make_store(
        tmp_path, exp_id="p82-compat", slots=8, doc=doc
    )
    preview = plan_recompute(
        store,
        {
            "experiment_id": "p82-compat",
            "branch": "main",
            "detector": "hd2",
            "slot_start": 2,
            "slot_stop": 4,
        },
        {
            "kind": "window",
            "binding_id": "b_phase2",
            "windows": [
                {
                    "name": "shared",
                    "start_s": 10e-9,
                    "stop_s": 30e-9,
                    "integration": "rectangular",
                }
            ],
        },
    )
    report = recompute_feedback_session(
        store, preview, experiment_id="p82-compat-derived"
    ).to_dict()
    current = assess_report_compatibility(report)
    assert current["needs_recompute"] is False, current
    legacy = copy.deepcopy(report)
    legacy["rows"][0]["windows"][0]["original_reason"] = "ambiguous_original_window"
    legacy["rows"][0]["windows"][0]["difference_reason"] = "ambiguous_original_window"
    marked = assess_report_compatibility(legacy)
    assert marked["needs_recompute"] is True
    assert marked["original_preserved"] is True
    assert any(
        item["code"] == "ambiguous_window_source" for item in marked["reasons"]
    )
    assert legacy["rows"][0]["windows"][0]["original_reason"] == "ambiguous_original_window"


def test_p82_feedback_change_contract(tmp_path: Path) -> None:
    doc = _doc(slots=8)
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"]["computation_delay_s"] = 50e-9
    store, _run, _session = _make_store(
        tmp_path, exp_id="p82-change", slots=8, doc=doc
    )
    before = _parent_snapshot(store, "p82-change")
    source = {
        "experiment_id": "p82-change",
        "branch": "main",
        "detector": "hd1",
        "slot_start": 2,
        "slot_stop": 4,
    }
    # Missing window definition is rejected in preview with the missing field.
    with pytest.raises(RecomputeError) as missing_window:
        plan_recompute(
            store, source, {"kind": "feedback_window", "binding_id": "b_phase"}
        )
    assert missing_window.value.code == "missing_field"
    assert "window" in json.dumps(missing_window.value.details, ensure_ascii=False)
    assert sorted(item["experiment_id"] for item in store.list_experiments()) == [
        "p82-change"
    ]

    # Standard names and aliases resolve to the same preview for every field.
    full_window = [
        {"name": "full", "start_s": 0.0, "stop_s": 30e-9, "integration": "rectangular"}
    ]
    alias_cases = [
        (
            {"kind": "window", "windows": copy.deepcopy(full_window)},
            ("feedback_window", "control_window"),
        ),
        (
            {
                "kind": "control_gain",
                "binding_id": "b_phase",
                "gain": 6.0,
                "offset": 0.0,
            },
            ("controller_gain",),
        ),
        (
            {
                "kind": "control_delay",
                "binding_id": "b_phase",
                "driver_delay_s": 0.0,
            },
            ("feedback_delay", "delay_control"),
        ),
    ]
    for standard, aliases in alias_cases:
        base = plan_recompute(store, source, standard).to_dict()
        for alias in aliases:
            for field in ("kind", "type", "category"):
                request = {
                    key: copy.deepcopy(value)
                    for key, value in standard.items()
                    if key not in {"kind", "type", "category"}
                }
                request[field] = alias
                assert plan_recompute(store, source, request).to_dict() == base

    # value=0 and control_delay_s=0 mean the same total-zero override.
    zero_value = plan_recompute(
        store,
        source,
        {"kind": "feedback_delay", "binding_id": "b_phase", "value": 0},
    )
    zero_total = plan_recompute(
        store,
        source,
        {"kind": "control_delay", "binding_id": "b_phase", "control_delay_s": 0},
    )
    assert zero_value.to_dict() == zero_total.to_dict()
    zero_plan = zero_value.to_dict()
    assert zero_plan["change_summary"]["control_delay"]["new"] == {
        "computation_delay_s": 0.0,
        "driver_delay_s": 0.0,
        "control_delay_s": 0.0,
    }
    assert zero_plan["first_affected_control_target"]["target_slot"] == 2

    report_a = recompute_feedback_session(
        store, zero_value, experiment_id="p82-delay-zero-a"
    ).to_dict()
    report_b = recompute_feedback_session(
        store, zero_total, experiment_id="p82-delay-zero-b"
    ).to_dict()
    meta_a, meta_b = report_a["recompute"], report_b["recompute"]
    assert meta_a["control_log"] == meta_b["control_log"]
    assert meta_a["phase_by_slot"] == meta_b["phase_by_slot"]
    assert meta_a["optical_records"] == meta_b["optical_records"]
    for exp_id in ("p82-delay-zero-a", "p82-delay-zero-b"):
        derived = store.get_engineering_prepared(exp_id)
        assert derived is not None
        graph_devices = {
            dev["id"]: dev for dev in derived.stored_config["signal_graph"]["devices"]
        }
        assert graph_devices["ctrl"]["params"]["computation_delay_s"] == 0.0
        assert graph_devices["drv"]["params"]["delay_s"] == 0.0
    bound_logs = [item for item in meta_a["control_log"] if item.get("binding_id") == "b_phase"]
    assert bound_logs
    assert int(bound_logs[0]["target_slot"]) == 2
    for key, expected in (
        ("compute_delay_s", 0.0),
        ("driver_delay_s", 0.0),
        ("control_delay_s", 0.0),
    ):
        assert bound_logs[0][key] == pytest.approx(expected, abs=1e-18)
    timeline_zero = [
        item for item in meta_a["control_timeline"] if item.get("binding_id") == "b_phase"
    ]
    assert timeline_zero[0]["target_slot"] == 2
    assert timeline_zero[0]["compute_delay_s"] == pytest.approx(0.0, abs=1e-18)
    assert timeline_zero[0]["driver_delay_s"] == pytest.approx(0.0, abs=1e-18)
    assert timeline_zero[0]["control_delay_s"] == pytest.approx(0.0, abs=1e-18)

    # Changing only the driver delay preserves the 50 ns computation delay.
    driver_only = plan_recompute(
        store,
        source,
        {"kind": "feedback_delay", "binding_id": "b_phase", "driver_delay_s": 0},
    )
    driver_plan = driver_only.to_dict()
    assert driver_plan["change_summary"]["control_delay"]["new"] == {
        "computation_delay_s": 50e-9,
        "driver_delay_s": 0.0,
        "control_delay_s": 50e-9,
    }
    assert driver_plan["first_affected_control_target"]["target_slot"] == 3
    report_driver = recompute_feedback_session(
        store, driver_only, experiment_id="p82-delay-driver-only"
    ).to_dict()
    meta_driver = report_driver["recompute"]
    derived_driver = store.get_engineering_prepared("p82-delay-driver-only")
    assert derived_driver is not None
    driver_devices = {
        dev["id"]: dev
        for dev in derived_driver.stored_config["signal_graph"]["devices"]
    }
    assert driver_devices["ctrl"]["params"]["computation_delay_s"] == 50e-9
    assert driver_devices["drv"]["params"]["delay_s"] == 0.0
    driver_logs = [
        item for item in meta_driver["control_log"] if item.get("binding_id") == "b_phase"
    ]
    assert driver_logs
    assert int(driver_logs[0]["target_slot"]) == 3
    assert driver_logs[0]["compute_delay_s"] == pytest.approx(50e-9, abs=1e-18)
    assert driver_logs[0]["driver_delay_s"] == pytest.approx(0.0, abs=1e-18)
    assert driver_logs[0]["control_delay_s"] == pytest.approx(50e-9, abs=1e-18)

    # Synonymous delay fields with conflicting numbers reject in preview.
    with pytest.raises(RecomputeError) as conflict_delay:
        plan_recompute(
            store,
            source,
            {
                "kind": "feedback_delay",
                "binding_id": "b_phase",
                "delay_s": 5e-8,
                "driver_delay_s": 0,
            },
        )
    assert conflict_delay.value.code == "conflicting_change_fields"
    assert set(conflict_delay.value.details["fields"]) == {
        "delay_s",
        "driver_delay_s",
    }

    # Explicit offline and explicit closed-loop window operations conflict.
    with pytest.raises(RecomputeError) as conflict_op:
        plan_recompute(
            store,
            source,
            {
                "kind": "feedback_window",
                "type": "offline_window",
                "windows": copy.deepcopy(full_window),
            },
        )
    assert conflict_op.value.code == "conflicting_change_kind"

    # Generic window without a bound name remains an offline re-windowing.
    offline = plan_recompute(
        store,
        source,
        {
            "kind": "window",
            "windows": [
                {
                    "name": "inner",
                    "start_s": 10e-9,
                    "stop_s": 30e-9,
                    "integration": "rectangular",
                }
            ],
        },
    )
    assert offline.preview_kind == "offline_window"
    assert offline.execution == "offline_analysis"

    after = _parent_snapshot(store, "p82-change")
    for key in ("experiment", "branch", "lineage", "result_count"):
        assert after[key] == before[key], key
    assert after["reports"][: len(before["reports"])] == before["reports"]


def _scheduled_controls(trace: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for item in trace["controls"]:
        if item.get("kind") != "window_control_scheduled":
            continue
        out[(str(item.get("binding_id")), int(item.get("source_slot", 0)))] = dict(item)
    return out


def _report_scheduled_controls(meta: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for item in meta["control_log"]:
        if item.get("kind") != "window_control_scheduled":
            continue
        out[(str(item.get("binding_id")), int(item.get("source_slot", 0)))] = dict(item)
    return out


def test_p82_first_command_vs_phase(tmp_path: Path) -> None:
    # 1) Frozen gain from slot 0: scope pairing is selection-independent and
    # the first control difference is a real issuance at slot 2.
    doc = _doc(slots=8)
    store, parent_run, _session = _make_store(
        tmp_path, exp_id="p82-frozen", slots=8, doc=doc
    )
    scope_plans = []
    for start, stop in ((2, 4), (4, 6)):
        scope_plans.append(
            plan_recompute(
                store,
                {
                    "experiment_id": "p82-frozen",
                    "branch": "main",
                    "detector": "hd1",
                    "slot_start": start,
                    "slot_stop": stop,
                },
                {
                    "kind": "control_gain",
                    "binding_id": "b_phase",
                    "gain": 6.0,
                    "offset": 0.0,
                },
            )
        )
    assert scope_plans[0].pairing == scope_plans[1].pairing
    assert scope_plans[0].pairing["paired_slots"] == list(range(0, 8))
    assert scope_plans[0].pairing["unchanged_prefix_slots"] == []
    assert scope_plans[0].first_affected_control_target["target_slot"] == 2
    assert scope_plans[1].first_affected_control_target["target_slot"] == 2
    report = recompute_feedback_session(
        store, scope_plans[1], experiment_id="p82-frozen-gain"
    ).to_dict()
    meta = report["recompute"]
    actual = meta["first_actual_difference"]
    assert meta["pairing"]["unchanged_prefix_slots"] == [0, 1]
    assert actual["phase"]["slot"] == 2
    phase_entry = actual["phase"]["by_target"]["pm1.theta"]
    assert set(phase_entry) == {"original", "new", "difference"}
    expected_original = 2.125390625
    expected_new = 6.076171875
    expected_difference = expected_new - expected_original
    # Same-control slot and window math as the strict trace; cross-platform
    # BLAS dot kernels differ by 1-2 ulp, far below the 1e-12 control threshold.
    assert phase_entry["original"] == pytest.approx(
        expected_original, rel=0, abs=1e-12
    )
    assert phase_entry["new"] == pytest.approx(expected_new, rel=0, abs=1e-12)
    assert phase_entry["difference"] == pytest.approx(
        expected_difference, rel=0, abs=1e-12
    )
    assert phase_entry["difference"] == phase_entry["new"] - phase_entry["original"]
    assert actual["measurement"] is not None
    assert actual["measurement"]["slot"] == 2
    control = actual["control"]
    assert control is not None
    assert control["issuance_slot"] == 2
    assert control["target_slot"] == 2
    assert control["source_slot"] == 0
    assert control["target"] == "pm1.theta"
    assert control["original"] == pytest.approx(2.125390625, abs=1e-12)
    assert control["new"] == pytest.approx(6.076171875, abs=1e-12)
    assert control["change"] == "changed"
    assert control["applied"] is True and control["still_in_flight"] is False
    assert actual["first_control_issuance_slot"] == 2
    assert actual["first_control_target_slot"] == 2
    assert actual["slot"] == 2
    # Independent strict continuation with the modified parent configuration.
    ref_doc = _doc(slots=8)
    for dev in ref_doc["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": 6.0, "offset": 0.0}
    ref_run = prepare_engineering_run(ref_doc, _settings(8))
    reference = _strict_trace(ref_run, slots=8)
    for slot in range(8):
        assert meta["phase_by_slot"][str(slot)]["phase_increments"] == pytest.approx(
            reference["phases"][slot]["phase_increments"], abs=1e-12
        )
    ref_optical = {
        (int(item["slot"]), str(item["instance"])): float(item["value"])
        for item in reference["optical"]
    }
    for item in meta["optical_records"]:
        key = (int(item["slot"]), str(item["instance"]))
        assert float(item["value"]) == pytest.approx(ref_optical[key], abs=1e-12)
    ref_controls = _scheduled_controls(reference)
    report_controls = _report_scheduled_controls(meta)
    for key, ref_item in ref_controls.items():
        got = report_controls[key]
        assert got["target_slot"] == ref_item["target_slot"]
        assert got["issuance_slot"] == ref_item["issuance_slot"]
        assert float(got["value"]) == pytest.approx(float(ref_item["value"]), abs=1e-12)

    # 2) Future gain with 120 ns driver delay: instruction is issued in slot 4
    # for target slot 7; phase and measurement first differ at slot 7.
    for delay, control_only in ((120e-9, False), (200e-9, True)):
        delayed_doc = _doc(slots=8)
        for dev in delayed_doc["signal_graph"]["devices"]:
            if dev["id"] == "drv":
                dev["params"] = {"delay_s": delay, "hold": "slot_hold"}
        delayed_store, delayed_parent, _ = _make_store(
            tmp_path,
            exp_id=f"p82-future-{int(delay * 1e9)}",
            slots=8,
            committed=4,
            doc=delayed_doc,
        )
        preview = plan_recompute(
            delayed_store,
            {
                "experiment_id": f"p82-future-{int(delay * 1e9)}",
                "branch": "main",
                "detector": "hd1",
                "slot_start": 4,
                "slot_stop": 6,
            },
            {
                "kind": "future_gain",
                "policy_patch": {
                    "controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}
                },
                "effective_from_slot": 4,
                "random_policy": "same",
            },
        )
        delayed_report = recompute_feedback_session(
            delayed_store,
            preview,
            branch_name=f"p82-child-{int(delay * 1e9)}",
        ).to_dict()
        delayed_meta = delayed_report["recompute"]
        delayed_actual = delayed_meta["first_actual_difference"]
        delayed_control = delayed_actual["control"]
        assert delayed_control is not None
        assert delayed_control["issuance_slot"] == 4
        assert delayed_control["source_slot"] == 2
        assert delayed_control["target_slot"] == 7 if not control_only else 9
        assert delayed_control["original"] == pytest.approx(1.8236328125, abs=1e-12)
        assert delayed_control["new"] == pytest.approx(2.58544921875, abs=1e-12)
        original_trace = _strict_trace(delayed_parent, slots=8)
        original_controls = _scheduled_controls(original_trace)
        old_cmd = original_controls[("b_phase", 2)]
        assert delayed_control["original"] == pytest.approx(
            float(old_cmd["value"]), abs=1e-12
        )
        child_branch = delayed_store.get_branch(
            f"p82-child-{int(delay * 1e9)}",
            f"p82-future-{int(delay * 1e9)}",
        )
        child_policy = child_branch.get("policy") or (
            child_branch.get("metadata") or {}
        ).get("policy")
        assert child_policy is not None
        reference = _strict_trace(
            delayed_parent,
            slots=8,
            policy=child_policy,
            policy_at=4,
        )
        reference_controls = _scheduled_controls(reference)
        new_cmd = reference_controls[("b_phase", 2)]
        assert delayed_control["new"] == pytest.approx(float(new_cmd["value"]), abs=1e-12)
        assert int(new_cmd["issuance_slot"]) == 4
        assert int(new_cmd["target_slot"]) == (9 if control_only else 7)
        # Instructions issued before the policy effective slot are unchanged.
        for source_slot in (0, 1):
            old_item = original_controls[("b_phase", source_slot)]
            new_item = reference_controls[("b_phase", source_slot)]
            assert int(new_item["issuance_slot"]) < 4
            assert float(new_item["value"]) == pytest.approx(
                float(old_item["value"]), abs=1e-12
            )
            assert int(new_item["target_slot"]) == int(old_item["target_slot"])
        if control_only:
            assert pytest.approx(delay) == 200e-9
            assert delayed_actual["slot"] is None
            assert delayed_actual["phase"] is None
            assert delayed_actual["measurement"] is None
            assert delayed_actual["reason"] == "control_only_difference"
            assert delayed_actual["first_control_issuance_slot"] == 4
            assert delayed_actual["first_control_target_slot"] == 9
            assert delayed_control["applied"] is False
            assert delayed_control["still_in_flight"] is True
            old_slot_phases = {
                str(slot): copy.deepcopy(value)
                for slot, value in original_trace["phases"].items()
            }
            for slot, value in old_slot_phases.items():
                assert delayed_meta["phase_by_slot"][slot]["phase_increments"] == (
                    pytest.approx(value["phase_increments"], abs=1e-12)
                )
        else:
            assert delayed_actual["phase"]["slot"] == 7
            assert delayed_actual["measurement"]["slot"] == 7
            assert delayed_actual["slot"] == 7
            assert delayed_actual["first_control_issuance_slot"] == 4
            assert delayed_actual["first_control_target_slot"] == 7

    # 3) Negative control: same gain and offset produces no difference in any
    # of the three categories.
    same_store, _, _ = _make_store(
        tmp_path, exp_id="p82-same-gain", slots=8, doc=_doc(slots=8)
    )
    same_preview = plan_recompute(
        same_store,
        {
            "experiment_id": "p82-same-gain",
            "branch": "main",
            "detector": "hd1",
            "slot_start": 4,
            "slot_stop": 6,
        },
        {
            "kind": "control_gain",
            "binding_id": "b_phase",
            "gain": 2.0,
            "offset": 0.1,
        },
    )
    same_report = recompute_feedback_session(
        same_store, same_preview, experiment_id="p82-same-gain-derived"
    ).to_dict()
    same_actual = same_report["recompute"]["first_actual_difference"]
    assert same_actual["control"] is None
    assert same_actual["phase"] is None
    assert same_actual["measurement"] is None
    assert same_actual["slot"] is None
    assert same_actual["reason"] == "no_observable_difference"


def _p82_physical_report(report: dict[str, Any]) -> dict[str, Any]:
    def _strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: _strip(item)
                for key, item in value.items()
                if not (isinstance(key, str) and key.endswith("commit_id"))
            }
        if isinstance(value, list):
            return [_strip(item) for item in value]
        return value

    out = _strip(copy.deepcopy(report))
    for key in (
        "report_id",
        "base_report_id",
        "recompute_request",
        "execution",
        "comparison",
    ):
        out.pop(key, None)
    source = out.get("source")
    if isinstance(source, dict):
        source.pop("lineage_commit_ids", None)
    meta = out.get("recompute")
    if isinstance(meta, dict):
        for key in (
            "elapsed_ms",
            "preview_digest",
            "request_digest",
            "change_digest",
            "derived_experiment",
            "final_head",
            "parent",
            "branch",
            "new_experiment_id",
            "source_command_id",
        ):
            meta.pop(key, None)
    for row in out.get("rows", []):
        row_source = row.get("source")
        if isinstance(row_source, dict):
            for key in ("commit_id", "new_experiment_id", "new_branch_id"):
                row_source.pop(key, None)
        for window in row.get("windows", []):
            original = window.get("original_window")
            if isinstance(original, dict):
                original.pop("source_commit_id", None)
    return out


def test_p82_retry_after_report_insert_failure(tmp_path: Path) -> None:
    from cvsim.lab.experiment_store import StoreError

    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }
    derived_id = "xp~fb~p82retry"

    def _run(store: ExperimentStore, exp_id: str, setting: str = "x"):
        source = {
            "experiment_id": exp_id,
            "branch": "main",
            "detector": "hd1",
            "setting": setting,
            "slot_start": 2,
            "slot_stop": 4,
        }
        plan = plan_recompute(store, source, change)
        return plan, recompute_feedback_session(
            store,
            plan,
            command_id="cmd-p82",
            digest="digest-p82",
            experiment_id=derived_id,
        ).to_dict()

    # Independent no-fault baseline.
    base_store, _base_run, _base_session = _four_setting_store(
        tmp_path / "baseline", "xp", quadratures=("x", "p"), slots=6
    )
    base_plan, baseline = _run(base_store, "xp")
    base_meta = baseline["recompute"]
    assert baseline["source"]["setting"] == "x"
    assert len(base_meta["optical_records"]) == 24
    assert len(base_meta["delivered_windows"]) == 16
    assert baseline["rows"][0]["delivery"]["record"]["value"] == pytest.approx(
        0.8634418579582799, abs=1e-15
    )
    assert base_meta["first_different_phase"]["slot"] == 2
    assert base_meta["first_optical_difference"]["slot"] == 2
    assert base_meta["first_actual_difference"]["phase"]["slot"] == 2
    assert base_meta["first_actual_difference"]["measurement"]["slot"] == 2

    # Partial commit failure after three derived slots: retry must verify the
    # committed prefix by isolated replay and commit only the remaining steps.
    store, _run_data, _session = _four_setting_store(
        tmp_path / "partial", "xp", quadratures=("x", "p"), slots=6
    )
    plan = plan_recompute(
        store,
        {
            "experiment_id": "xp",
            "branch": "main",
            "detector": "hd1",
            "setting": "x",
            "slot_start": 2,
            "slot_stop": 4,
        },
        change,
    )
    original_commit = store.commit
    state = {"calls": 0}

    def flaky_commit(expected_head, transition, command=None):
        state["calls"] += 1
        if state["calls"] == 4:
            raise StoreError("storage_failure", "simulated commit failure")
        return original_commit(expected_head, transition, command)

    store.commit = flaky_commit  # type: ignore[method-assign]
    try:
        with pytest.raises(RecomputeError) as partial_fail:
            recompute_feedback_session(
                store,
                plan,
                command_id="cmd-p82",
                digest="digest-p82",
                experiment_id=derived_id,
            )
    finally:
        store.commit = original_commit  # type: ignore[method-assign]
    assert partial_fail.value.code == "storage_failure"
    partial_branch = store.get_branch("main", derived_id)
    partial_head = store.load_committed(partial_branch["branch_id"], partial_branch["commit_id"])
    assert partial_head.completed_slots == 3
    assert len(store.resolve_lineage(derived_id, partial_branch["branch_id"])["lineage"]) == 3
    recovered_partial = recompute_feedback_session(
        store,
        plan,
        command_id="cmd-p82",
        digest="digest-p82",
        experiment_id=derived_id,
    ).to_dict()
    assert _p82_physical_report(recovered_partial) == _p82_physical_report(baseline)
    assert len(
        store.resolve_lineage(derived_id, partial_branch["branch_id"])["lineage"]
    ) == 13
    page = store.query_results(
        derived_id, partial_branch["branch_id"], commit_id="HEAD", limit=1000
    )
    assert len(page["rows"]) == 136

    # Retry again after completion: same report content and no duplicate rows.
    repeated = recompute_feedback_session(
        store,
        plan,
        command_id="cmd-p82",
        digest="digest-p82",
        experiment_id=derived_id,
    ).to_dict()
    assert _p82_physical_report(repeated) == _p82_physical_report(baseline)
    assert len(
        store.resolve_lineage(derived_id, partial_branch["branch_id"])["lineage"]
    ) == 13
    page_after = store.query_results(
        derived_id, partial_branch["branch_id"], commit_id="HEAD", limit=1000
    )
    assert len(page_after["rows"]) == 136
    assert sorted(item["experiment_id"] for item in store.list_experiments()) == [
        "xp",
        derived_id,
    ]

    # Reversed setting order (p before x) queried for p matches a single-setting p run.
    single_store, _single_run, _single_session = _four_setting_store(
        tmp_path / "single-p", "xp", quadratures=("p",), slots=6
    )
    _single_plan, single_p = _run(single_store, "xp", "p")
    px_store, _px_run, _px_session = _four_setting_store(
        tmp_path / "px", "px", quadratures=("p", "x"), slots=6
    )
    px_plan = plan_recompute(
        px_store,
        {
            "experiment_id": "px",
            "branch": "main",
            "detector": "hd1",
            "setting": "p",
            "slot_start": 2,
            "slot_stop": 4,
        },
        change,
    )
    px_p = recompute_feedback_session(
        px_store,
        px_plan,
        command_id="cmd-px",
        digest="digest-px",
        experiment_id="px~fb~p",
    ).to_dict()
    assert px_p["source"]["setting"] == "p"
    assert _p82_physical_report(px_p)["recompute"]["optical_records"] == (
        _p82_physical_report(single_p)["recompute"]["optical_records"]
    )
    assert _p82_physical_report(px_p)["rows"] == _p82_physical_report(single_p)["rows"]
    px_p_retry = recompute_feedback_session(
        px_store,
        px_plan,
        command_id="cmd-px",
        digest="digest-px",
        experiment_id="px~fb~p",
    ).to_dict()
    assert _p82_physical_report(px_p_retry) == _p82_physical_report(px_p)

    # Historical empty report is flagged for recompute without rewriting the
    # original; a legal no-delivery report with optical trace stays valid.
    from cvsim.lab.experiment_compat import assess_report_compatibility

    broken = copy.deepcopy(repeated)
    broken["recompute"]["optical_records"] = []
    broken["recompute"]["records_by_slot"] = []
    broken["recompute"]["delivered_windows"] = []
    for row in broken["rows"]:
        row["delivery"]["record"] = None
        for window in row["windows"]:
            window["new"] = None
            window["new_valid"] = False
    broken_before = copy.deepcopy(broken)
    broken_compat = assess_report_compatibility(broken)
    assert broken_compat["needs_recompute"] is True
    assert broken_compat["original_preserved"] is True
    assert any(item["code"] == "empty_report_trace" for item in broken_compat["reasons"])
    assert broken == broken_before

    legal_no_delivery = copy.deepcopy(baseline)
    legal_no_delivery["recompute"]["delivered_windows"] = []
    for row in legal_no_delivery["rows"]:
        for window in row["windows"]:
            window["triggers_control"] = False
    legal_compat = assess_report_compatibility(legal_no_delivery)
    assert legal_compat["needs_recompute"] is False, legal_compat

    conflicting = copy.deepcopy(repeated)
    conflicting["rows"][0]["source"]["new_experiment_id"] = "other-derived"
    conflict_compat = assess_report_compatibility(conflicting)
    assert conflict_compat["needs_recompute"] is True
    assert any(item["code"] == "source_conflict" for item in conflict_compat["reasons"])


def test_feedback_readout_bandwidth_dual_chain_only_target_filter_changes(
    tmp_path: Path,
) -> None:
    doc = _dual_chain_doc(slots=8)
    store, run, _session = _make_store(
        tmp_path, exp_id="dual-bw-same", slots=8, doc=doc
    )
    before = _parent_snapshot(store, "dual-bw-same")
    preview = _preview(
        store,
        "dual-bw-same",
        {"kind": "readout", "channel": "hd1", "patch": {"bandwidth_hz": 5e7}},
    )
    assert preview.preview_kind == "feedback_resim"
    report = recompute_feedback_session(
        store, preview, experiment_id="dual-bw-same-derived"
    ).to_dict()
    meta = report["recompute"]
    assert meta["derived_experiment"]["variant"]["changed_channels"] == ["hd1"]
    assert meta["change_summary"]["patch_summary"]["bandwidth_hz"]["new"] == 5e7
    derived = store.get_engineering_prepared("dual-bw-same-derived")
    assert derived is not None
    assert derived.channels["hd1"].response_plan is not None
    assert derived.channels["hd1"].response_plan.fc_hz == pytest.approx(5e7)
    assert derived.channels["hd2"].response_plan is not None
    assert derived.channels["hd2"].response_plan.fc_hz == pytest.approx(
        run.channels["hd2"].response_plan.fc_hz
    )
    devices = {
        dev["id"]: dev for dev in derived.stored_config["signal_graph"]["devices"]
    }
    assert devices["filt"]["params"]["fc_hz"] == pytest.approx(5e7)
    assert devices["filt2"]["params"]["fc_hz"] == pytest.approx(1e8)
    assert _parent_snapshot(store, "dual-bw-same") == before


def test_feedback_readout_bandwidth_dual_chain_different_bandwidth_only_target_changes(
    tmp_path: Path,
) -> None:
    doc = _dual_chain_doc(slots=8)
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "filt2":
            dev["params"]["fc_hz"] = 2e8
    store, run, _session = _make_store(
        tmp_path, exp_id="dual-bw-diff", slots=8, doc=doc
    )
    assert run.channels["hd2"].response_plan.fc_hz == pytest.approx(2e8)
    preview = _preview(
        store,
        "dual-bw-diff",
        {"kind": "readout", "channel": "hd1", "patch": {"bandwidth_hz": 5e7}},
    )
    recompute_feedback_session(
        store, preview, experiment_id="dual-bw-diff-hd1"
    )
    derived = store.get_engineering_prepared("dual-bw-diff-hd1")
    assert derived is not None
    assert derived.channels["hd1"].response_plan.fc_hz == pytest.approx(5e7)
    assert derived.channels["hd2"].response_plan.fc_hz == pytest.approx(2e8)
    devices = {
        dev["id"]: dev for dev in derived.stored_config["signal_graph"]["devices"]
    }
    assert devices["filt"]["params"]["fc_hz"] == pytest.approx(5e7)
    assert devices["filt2"]["params"]["fc_hz"] == pytest.approx(2e8)

    preview_hd2 = _preview(
        store,
        "dual-bw-diff",
        {"kind": "readout", "channel": "hd2", "patch": {"bandwidth_hz": 3e7}},
    )
    recompute_feedback_session(
        store, preview_hd2, experiment_id="dual-bw-diff-hd2"
    )
    derived_hd2 = store.get_engineering_prepared("dual-bw-diff-hd2")
    assert derived_hd2 is not None
    assert derived_hd2.channels["hd1"].response_plan.fc_hz == pytest.approx(1e8)
    assert derived_hd2.channels["hd2"].response_plan.fc_hz == pytest.approx(3e7)
    devices_hd2 = {
        dev["id"]: dev
        for dev in derived_hd2.stored_config["signal_graph"]["devices"]
    }
    assert devices_hd2["filt"]["params"]["fc_hz"] == pytest.approx(1e8)
    assert devices_hd2["filt2"]["params"]["fc_hz"] == pytest.approx(3e7)


def test_feedback_readout_legacy_target_bandwidth_does_not_touch_signal_filter(
    tmp_path: Path,
) -> None:
    from cvsim.lab.engineering_local import build_feedback_run_variant

    doc = _doc(slots=8)
    run = _prepare(doc, slots=8)
    variant, meta = build_feedback_run_variant(
        run,
        run.prepared,
        {"kind": "readout", "channel": "hd2", "patch": {"bandwidth_hz": 5e7}},
    )
    assert meta["changed_channels"] == ["hd2"]
    assert variant.channels["hd2"].response_plan.fc_hz == pytest.approx(5e7)
    assert variant.channels["hd1"].response_plan.fc_hz == pytest.approx(1e8)
    devices = {
        dev["id"]: dev for dev in variant.stored_config["signal_graph"]["devices"]
    }
    assert devices["filt"]["params"]["fc_hz"] == pytest.approx(1e8)


def _single_channel_feedback_doc(slots: int = 6) -> dict[str, Any]:
    doc = json.loads((P8 / "two_path_loop_v2.json").read_text(encoding="utf-8"))
    doc["project"]["run_defaults"]["acquisition_slots"] = slots
    return doc


def _single_channel_preview(
    store: ExperimentStore, exp_id: str, change: dict[str, Any]
) -> Any:
    return plan_recompute(
        store,
        {
            "experiment_id": exp_id,
            "branch": "main",
            "detector": "hd",
            "slot_start": 2,
            "slot_stop": 4,
        },
        change,
    )


def test_feedback_readout_clock_single_channel_preview_execute_reopen(
    tmp_path: Path,
) -> None:
    doc = _single_channel_feedback_doc(slots=6)
    store, run, _session = _make_store(
        tmp_path, exp_id="clock-single", slots=6, doc=doc
    )
    assert sorted(run.channels) == ["hd"]
    change = {
        "kind": "readout",
        "channel": "hd",
        "patch": {
            "clock": {
                "period_s": 5e-10,
                "origin_s": 1e-10,
                "jitter": {"1": 1e-11},
                "missing": [5],
            }
        },
    }
    preview = _single_channel_preview(store, "clock-single", change)
    assert preview.preview_kind == "feedback_resim"
    assert preview.change_summary["patch_summary"]["clock"]["new_period_s"] == pytest.approx(5e-10)
    report = recompute_feedback_session(
        store, preview, experiment_id="clock-single-derived"
    ).to_dict()
    assert report["recompute"]["new_experiment_id"] == "clock-single-derived"
    derived = store.get_engineering_prepared("clock-single-derived")
    assert derived is not None
    clock = derived.channels["hd"].clock
    assert clock.period_s == pytest.approx(5e-10, rel=1e-9)
    assert clock.origin_s == pytest.approx(1e-10)
    assert clock.drift == 0.0
    assert clock.jitter[1] == pytest.approx(1e-11)
    assert tuple(clock.missing) == (5,)
    assert derived.channels["hd"].response_plan is not None
    assert derived.channels["hd"].response_plan.dt == pytest.approx(5e-10, rel=1e-9)
    time_base = derived.stored_config["config"]["time_base"]
    assert time_base["sample_rate_hz"] == pytest.approx(2e9)
    assert time_base["sample_clock"]["origin_s"] == pytest.approx(1e-10)

    store.close()
    reopened = ExperimentStore(tmp_path / "clock-single.db")
    try:
        reopened_run = reopened.get_engineering_prepared("clock-single-derived")
        assert reopened_run is not None
        assert reopened_run.channels["hd"].clock.period_s == pytest.approx(
            5e-10, rel=1e-9
        )
        assert reopened_run.channels["hd"].clock.origin_s == pytest.approx(1e-10)
        assert tuple(reopened_run.channels["hd"].clock.missing) == (5,)
        assert reopened_run.channels["hd"].response_plan is not None
        assert reopened_run.channels["hd"].response_plan.dt == pytest.approx(
            5e-10, rel=1e-9
        )
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "clock_patch",
    [
        {"drift": 0.01},
        {"allow_reversal": True},
        {"version": "clock_v2", "period_s": 5e-10},
    ],
)
def test_feedback_readout_clock_unpersistable_fields_rejected_consistently(
    tmp_path: Path, clock_patch: dict[str, Any]
) -> None:
    from cvsim.lab.engineering_local import (
        LocalRefinementError,
        build_feedback_run_variant,
    )

    doc = _single_channel_feedback_doc(slots=4)
    store, run, _session = _make_store(
        tmp_path, exp_id="clock-unsupported", slots=4, doc=doc
    )
    with pytest.raises(RecomputeError) as preview_exc:
        _single_channel_preview(
            store,
            "clock-unsupported",
            {"kind": "readout", "channel": "hd", "patch": {"clock": clock_patch}},
        )
    assert preview_exc.value.code == "unsupported_readout_change"
    with pytest.raises(LocalRefinementError) as variant_exc:
        build_feedback_run_variant(
            run,
            run.prepared,
            {"kind": "readout", "channel": "hd", "patch": {"clock": clock_patch}},
        )
    assert variant_exc.value.code == "unsupported_readout_change"
    assert variant_exc.value.details == preview_exc.value.details


def test_feedback_readout_dual_chain_clock_rejected_consistently(
    tmp_path: Path,
) -> None:
    from cvsim.lab.engineering_local import (
        LocalRefinementError,
        build_feedback_run_variant,
    )

    doc = _dual_chain_doc(slots=8)
    store, run, _session = _make_store(
        tmp_path, exp_id="dual-clock", slots=8, doc=doc
    )
    change = {
        "kind": "readout",
        "channel": "hd1",
        "patch": {"clock": {"sample_rate_hz": 2e9}},
    }
    with pytest.raises(RecomputeError) as preview_exc:
        _preview(store, "dual-clock", change)
    assert preview_exc.value.code == "unsupported_readout_change"
    assert preview_exc.value.details["channel"] == "hd1"
    with pytest.raises(LocalRefinementError) as variant_exc:
        build_feedback_run_variant(run, run.prepared, change)
    assert variant_exc.value.code == "unsupported_readout_change"
    assert variant_exc.value.details == preview_exc.value.details


def _dual_integrator_same_channel_doc(slots: int = 8) -> dict[str, Any]:
    """Same readout chain hd1 driven by two integrators with same-named windows."""

    doc = _doc(slots=slots)
    net = doc["project"]["network"]
    net["instances"].append(
        {
            "id": "pm2",
            "kind": "phase",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {"theta": 0.0},
        }
    )
    for conn in net["connections"]:
        if conn["id"] == "w2":
            conn["target"] = ["pm2", "in"]
    net["connections"].append(
        {"id": "w2b", "source": ["pm2", "out"], "target": ["hd2", "in"]}
    )
    sg = doc["signal_graph"]
    # Let the two photodiode branches terminate at separate integrators on the
    # same receiver chain: pd_minus -> tia/filter/adc -> integ and pd_plus ->
    # integ2.  The compiler walks both photodiode outputs independently.
    sg["devices"] = [dev for dev in sg["devices"] if dev["id"] != "diff"]
    sg["connections"] = [
        conn
        for conn in sg["connections"]
        if conn["id"] not in {"c_pdm", "c_pdp", "c_diff_out"}
    ]
    sg["connections"].extend(
        [
            {"id": "c_pdm_tia", "source": ["pd_minus", "out"], "target": ["tia", "in"]},
            {"id": "c_pdp_integ2", "source": ["pd_plus", "out"], "target": ["integ2", "in"]},
        ]
    )
    sg["devices"].extend(
        [
            {
                "id": "integ2",
                "kind": "integrator",
                "params": {
                    "windows": [
                        {
                            "name": "full",
                            "start_s": 10e-9,
                            "stop_s": 30e-9,
                            "integration": "rectangular",
                        }
                    ]
                },
            },
            {
                "id": "ctrl2",
                "kind": "linear_controller",
                "params": {"gain": 2.0, "offset": 0.1},
            },
            {
                "id": "drv2",
                "kind": "phase_driver",
                "params": {"delay_s": 0.0, "hold": "slot_hold"},
            },
        ]
    )
    sg["connections"].extend(
        [
            {"id": "c_integ2", "source": ["integ2", "out"], "target": ["ctrl2", "in"]},
            {"id": "c_ctrl2", "source": ["ctrl2", "out"], "target": ["drv2", "in"]},
        ]
    )
    sg["bindings"].append(
        {
            "id": "b_pm2",
            "device": "drv2",
            "port": "out",
            "physical_instance": "pm2",
            "physical_port": "theta",
        }
    )
    return doc


def test_p82_same_channel_dual_integrator_same_name_window(tmp_path: Path) -> None:
    from cvsim.lab.experiment_export import (
        analysis_report_to_csv,
        export_analysis_report,
    )

    doc = _dual_integrator_same_channel_doc(slots=8)
    store, run, _session = _make_store(
        tmp_path, exp_id="p82-same-channel", slots=8, doc=doc
    )
    assert run.signal_plan is not None
    bindings = {
        (b["binding_id"], b["window_source_device"], b["window_name"])
        for b in run.signal_plan.window_control_bindings
    }
    assert bindings >= {
        ("b_phase", "integ", "full"),
        ("b_pm2", "integ2", "full"),
    }
    source = {
        "experiment_id": "p82-same-channel",
        "branch": "main",
        "detector": "hd1",
        "slot_start": 2,
        "slot_stop": 4,
    }
    preview = plan_recompute(
        store,
        source,
        {
            "kind": "window",
            "binding_id": "b_phase",
            "windows": [copy.deepcopy(FULL_WINDOW)],
        },
    )
    assert preview.execution == "feedback_resim"
    report = recompute_feedback_session(
        store, preview, experiment_id="p82-same-channel-same"
    ).to_dict()
    assert len(report["rows"]) == 2
    for offset, row in enumerate(report["rows"]):
        slot = 2 + offset
        full_rows = [w for w in row["windows"] if w["name"] == "full"]
        assert len(full_rows) == 2, row["windows"]
        by_source = {w["window_source_device"]: w for w in full_rows}
        assert set(by_source) == {"integ", "integ2"}
        for source_device, expected_start, expected_stop in (
            ("integ", slot * PERIOD, (slot + 1) * PERIOD),
            ("integ2", slot * PERIOD + 10e-9, slot * PERIOD + 30e-9),
        ):
            item = by_source[source_device]
            assert item["original_valid"] is True
            assert item["new_valid"] is True
            assert item["original"] is not None and item["new"] is not None
            assert item["difference"] == pytest.approx(0.0, abs=1e-12)
            assert item["difference_reason"] is None
            assert item["start_s"] == pytest.approx(expected_start, abs=1e-18)
            assert item["stop_s"] == pytest.approx(expected_stop, abs=1e-18)
            assert item["original_window"]["window_source_device"] == source_device
            assert item["original_window"]["start_s"] == pytest.approx(
                expected_start, abs=1e-18
            )
            assert item["original_window"]["stop_s"] == pytest.approx(
                expected_stop, abs=1e-18
            )
            assert item["delivery"]["delivered"] is True
    exported = export_analysis_report(report)
    assert [len(row["windows"]) for row in exported["report"]["rows"]] == [2, 2]
    for row in exported["report"]["rows"]:
        assert {
            w["window_source_device"] for w in row["windows"] if w["name"] == "full"
        } == {"integ", "integ2"}
    csv_rows = list(csv.reader(io.StringIO(analysis_report_to_csv(report))))
    header, body = csv_rows[0], csv_rows[1:]
    assert len(body) == len(report["rows"]) * 2
    per_slot: dict[int, list[dict[str, str]]] = {}
    for cells in body:
        record = dict(zip(header, cells, strict=True))
        assert record["window"] == "full"
        assert record["detector"] == "hd1"
        per_slot.setdefault(int(record["slot"]), []).append(record)
    for slot in (2, 3):
        rows = per_slot[slot]
        assert len(rows) == 2
        intervals = sorted(
            (float(record["start_s"]), float(record["stop_s"])) for record in rows
        )
        assert intervals[0] == pytest.approx(
            (slot * PERIOD, (slot + 1) * PERIOD), abs=1e-18
        )
        assert intervals[1] == pytest.approx(
            (slot * PERIOD + 10e-9, slot * PERIOD + 30e-9), abs=1e-18
        )
        assert all(
            float(record["difference"]) == pytest.approx(0.0, abs=1e-12)
            for record in rows
        )


def test_p82_same_channel_dual_integrator_readout_report(tmp_path: Path) -> None:
    from cvsim.lab.experiment_recompute import recompute_readout

    doc = _dual_integrator_same_channel_doc(slots=8)
    doc["signal_graph"]["bindings"] = [
        binding
        for binding in doc["signal_graph"]["bindings"]
        if binding["id"] not in {"b_phase", "b_pm2"}
    ]
    store, run, _session = _make_store(
        tmp_path, exp_id="p82-same-channel-readout", slots=8, doc=doc
    )
    assert run.signal_plan is not None
    assert not run.signal_plan.window_control_bindings
    preview = plan_recompute(
        store,
        {
            "experiment_id": "p82-same-channel-readout",
            "branch": "main",
            "detector": "hd1",
            "slot_start": 2,
            "slot_stop": 4,
        },
        {"kind": "readout", "channel": "hd1", "patch": {"bandwidth_hz": 5e7}},
    )
    assert preview.execution in {"local", "full_recompute"}
    report = recompute_readout(store, preview).to_dict()
    assert len(report["rows"]) == 2
    for row in report["rows"]:
        full_rows = [w for w in row["windows"] if w["name"] == "full"]
        assert len(full_rows) == 2, row["windows"]
        assert {
            w["window_source_device"] for w in full_rows
        } == {"integ", "integ2"}
        assert all(w["new_valid"] is True for w in full_rows)
        assert all(w["original_valid"] is True for w in full_rows)


def test_feedback_control_preview_rejects_huge_delay_fast(tmp_path: Path) -> None:
    doc = _doc(slots=8)
    store, _run, _session = _make_store(
        tmp_path, exp_id="p82-huge-delay", slots=8, doc=doc
    )
    source = {
        "experiment_id": "p82-huge-delay",
        "branch": "main",
        "detector": "hd1",
        "slot_start": 2,
        "slot_stop": 4,
    }
    started = time.perf_counter()
    with pytest.raises(RecomputeError) as exc:
        plan_recompute(
            store,
            source,
            {
                "kind": "feedback_delay",
                "binding_id": "b_phase",
                "value": 1e15,
            },
        )
    elapsed = time.perf_counter() - started
    assert exc.value.code == "target_slot_too_large"
    assert elapsed < 1.0


def test_p82_preview_target_uses_effective_overrides(tmp_path: Path) -> None:
    doc = _doc(slots=8)
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"]["computation_delay_s"] = 50e-9
    store, _run, _session = _make_store(
        tmp_path, exp_id="p82-override-preview", slots=8, doc=doc
    )
    source = {
        "experiment_id": "p82-override-preview",
        "branch": "main",
        "detector": "hd1",
        "slot_start": 2,
        "slot_stop": 4,
    }
    zero = plan_recompute(
        store,
        source,
        {"kind": "feedback_delay", "binding_id": "b_phase", "value": 0},
    ).to_dict()
    expected_zero = {
        "computation_delay_s": 0.0,
        "driver_delay_s": 0.0,
        "control_delay_s": 0.0,
    }
    assert zero["change_summary"]["control_delay"]["new"] == expected_zero
    zero_target = zero["first_affected_control_target"]
    assert zero_target["target_slot"] == 2
    for key, expected in expected_zero.items():
        assert zero_target[key] == pytest.approx(expected, abs=1e-18)
    assert zero_target["earliest_effective_s"] == pytest.approx(
        zero_target["available_s"], abs=1e-18
    )
    assert zero["affected_controls"][0]["target_slot"] == 2
    assert zero["affected_controls"][0]["control_delay_s"] == pytest.approx(
        0.0, abs=1e-18
    )
    assert zero["affected_controls"][0]["computation_delay_s"] == pytest.approx(
        0.0, abs=1e-18
    )
    assert zero["affected_controls"][0]["driver_delay_s"] == pytest.approx(
        0.0, abs=1e-18
    )
    assert any(
        item["computation_delay_s"] == pytest.approx(50e-9, abs=1e-18)
        for item in zero["affected_controls"]
    )

    driver_only = plan_recompute(
        store,
        source,
        {"kind": "feedback_delay", "binding_id": "b_phase", "driver_delay_s": 0},
    ).to_dict()
    driver_target = driver_only["first_affected_control_target"]
    assert driver_target["target_slot"] == 3
    assert driver_target["computation_delay_s"] == pytest.approx(50e-9, abs=1e-18)
    assert driver_target["driver_delay_s"] == pytest.approx(0.0, abs=1e-18)
    assert driver_target["control_delay_s"] == pytest.approx(50e-9, abs=1e-18)

    gain = plan_recompute(
        store,
        source,
        {
            "kind": "control_gain",
            "binding_id": "b_phase",
            "gain": 6.0,
            "offset": 0.0,
        },
    ).to_dict()
    gain_target = gain["first_affected_control_target"]
    assert gain_target["controller_gain"] == pytest.approx(6.0)
    assert gain_target["controller_offset"] == pytest.approx(0.0)
    assert gain_target["target_slot"] == 3
    assert gain_target["computation_delay_s"] == pytest.approx(50e-9, abs=1e-18)
    assert gain_target["control_delay_s"] == pytest.approx(50e-9, abs=1e-18)
    assert gain["affected_controls"][0]["controller_gain"] == pytest.approx(6.0)
    assert gain["affected_controls"][0]["controller_offset"] == pytest.approx(0.0)


def test_p82_control_difference_schedule_fields_and_overridden_entries() -> None:
    from cvsim.lab.experiment_recompute import (
        _collect_control_instructions,
        _first_control_difference,
    )

    def entry(kind: str, control_id: str, **overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "kind": kind,
            "control_id": control_id,
            "binding_id": "b_phase",
            "source_channel": "hd1",
            "source_slot": 0,
            "window_name": "full",
            "window_source_device": "integ",
            "value": 1.0,
            "gain": 2.0,
            "offset": 0.1,
            "target_instance": "pm1",
            "target_param": "theta",
            "target_slot": 3,
            "available_s": 43e-9,
            "delivered_s": 43e-9,
            "earliest_effective_s": 93e-9,
            "compute_delay_s": 50e-9,
            "driver_delay_s": 0.0,
            "control_delay_s": 50e-9,
            "issuance_slot": 2,
        }
        base.update(overrides)
        return base

    base_map = _collect_control_instructions(
        [entry("window_control_scheduled", "c-base")], period_s=PERIOD
    )
    split_map = _collect_control_instructions(
        [
            entry(
                "window_control_scheduled",
                "c-base",
                compute_delay_s=0.0,
                driver_delay_s=50e-9,
                control_delay_s=50e-9,
            )
        ],
        period_s=PERIOD,
    )
    first, diffs = _first_control_difference(split_map, base_map, total_slots=8)
    assert first is not None and len(diffs) == 1
    assert first["change"] == "changed"
    assert set(first["changed_fields"]) == {"compute_delay_s", "driver_delay_s"}
    assert first["changed_fields"]["compute_delay_s"]["original"] == pytest.approx(
        50e-9, abs=1e-18
    )
    assert first["changed_fields"]["compute_delay_s"]["new"] == 0.0
    assert first["changed_fields"]["driver_delay_s"]["original"] == 0.0
    assert first["changed_fields"]["driver_delay_s"]["new"] == pytest.approx(
        50e-9, abs=1e-18
    )

    issuance_map = _collect_control_instructions(
        [entry("window_control_scheduled", "c-base", issuance_slot=4)],
        period_s=PERIOD,
    )
    first_issuance, _ = _first_control_difference(issuance_map, base_map, total_slots=8)
    assert first_issuance is not None
    assert first_issuance["change"] == "changed"
    assert first_issuance["changed_fields"]["issuance_slot"] == {
        "original": 2,
        "new": 4,
    }

    total_map = _collect_control_instructions(
        [
            entry(
                "window_control_scheduled",
                "c-base",
                driver_delay_s=10e-9,
                control_delay_s=60e-9,
                earliest_effective_s=103e-9,
            )
        ],
        period_s=PERIOD,
    )
    first_total, _ = _first_control_difference(total_map, base_map, total_slots=8)
    assert first_total is not None
    assert set(first_total["changed_fields"]) == {"driver_delay_s", "control_delay_s"}
    assert first_total["changed_fields"]["control_delay_s"]["original"] == pytest.approx(
        50e-9, abs=1e-18
    )
    assert first_total["changed_fields"]["control_delay_s"]["new"] == pytest.approx(
        60e-9, abs=1e-18
    )

    overridden_map = _collect_control_instructions(
        [
            entry("window_control_scheduled", "c-win", value=2.0, source_slot=0),
            entry(
                "window_control_overridden",
                "c-win",
                value=2.0,
                source_slot=0,
                status="overridden",
                superseded_by="c-keep",
            ),
            entry("window_control_scheduled", "c-keep", value=1.0, source_slot=1),
            entry("window_control_applied", "c-keep", value=1.0, source_slot=1),
        ],
        period_s=PERIOD,
    )
    applied_map = _collect_control_instructions(
        [
            entry("window_control_scheduled", "c-keep", value=1.0, source_slot=1),
            entry("window_control_applied", "c-keep", value=1.0, source_slot=1),
        ],
        period_s=PERIOD,
    )
    assert len(overridden_map) == 1
    assert next(iter(overridden_map.values()))["applied"] is True
    assert _first_control_difference(overridden_map, applied_map, total_slots=8) == (
        None,
        [],
    )


def test_policy_branch_partial_commit_retry_matches_baseline(tmp_path: Path) -> None:
    """P8.2: partial policy branch commits recover by isolated replay."""
    import shutil

    from cvsim.lab.experiment_store import StoreError

    change = {
        "kind": "policy",
        "policy_patch": {"controls": {"pm1.theta": {"gain": 3.0, "offset": 0.0}}},
        "effective_from_slot": 4,
        "random_policy": "same",
    }
    setup = tmp_path / "setup"
    setup.mkdir()
    setup_store, _setup_run, _setup_session = _make_store(
        setup, exp_id="pol", slots=8, committed=4
    )
    db_path = setup_store.path
    setup_store.close()
    base_db = tmp_path / "baseline.db"
    fail_db = tmp_path / "fail.db"
    shutil.copyfile(db_path, base_db)
    shutil.copyfile(db_path, fail_db)

    base_store = ExperimentStore(base_db)
    base_plan = _preview(base_store, "pol", change)
    baseline = recompute_feedback_session(
        base_store,
        base_plan,
        command_id="cmd-pol",
        digest="digest-pol",
        branch_name="child",
    ).to_dict()
    base_meta = baseline["recompute"]
    assert base_meta["first_actual_difference"]["slot"] == 4
    assert base_meta["first_actual_difference"]["phase"]["slot"] == 4
    assert base_meta["first_actual_difference"]["measurement"]["slot"] == 4
    base_slots = {
        int(rec.get("slot", -1))
        for rec in base_meta["optical_records"]
        if isinstance(rec.get("slot"), int)
    }
    assert {4, 5} <= base_slots

    store = ExperimentStore(fail_db)
    parent_before = _parent_snapshot(store, "pol")
    parent_before_core = {
        "branch": parent_before["branch"],
        "lineage": parent_before["lineage"],
        "result_count": parent_before["result_count"],
        "reports": parent_before["reports"],
        "metadata": parent_before["experiment"]["metadata"],
    }
    plan = _preview(store, "pol", change)
    original_commit = store.commit
    state = {"calls": 0}

    def flaky_commit(expected_head, transition, command=None):
        state["calls"] += 1
        if state["calls"] == 3:
            raise StoreError("storage_failure", "simulated commit failure")
        return original_commit(expected_head, transition, command)

    store.commit = flaky_commit  # type: ignore[method-assign]
    try:
        with pytest.raises(RecomputeError) as failed:
            recompute_feedback_session(
                store,
                plan,
                command_id="cmd-pol",
                digest="digest-pol",
                branch_name="child",
            )
    finally:
        store.commit = original_commit  # type: ignore[method-assign]
    assert failed.value.code == "storage_failure"
    partial_child = store.get_branch("child", "pol")
    partial_head = store.load_committed(
        partial_child["branch_id"], partial_child["commit_id"]
    )
    assert int(partial_head.completed_slots) == 5

    recovered = recompute_feedback_session(
        store,
        plan,
        command_id="cmd-pol",
        digest="digest-pol",
        branch_name="child",
    ).to_dict()
    recovered_meta = recovered["recompute"]
    assert _p82_physical_report(recovered) == _p82_physical_report(baseline)
    assert recovered_meta["first_actual_difference"]["slot"] == 4
    assert recovered_meta["first_actual_difference"]["phase"]["slot"] == 4
    assert recovered_meta["first_actual_difference"]["measurement"]["slot"] == 4
    assert recovered_meta["optical_records"] == base_meta["optical_records"]
    recovered_slots = {
        int(rec.get("slot", -1))
        for rec in recovered_meta["optical_records"]
        if isinstance(rec.get("slot"), int)
    }
    assert {4, 5} <= recovered_slots
    for slot_key, phase_value in base_meta["phase_by_slot"].items():
        got_phase = recovered_meta["phase_by_slot"][slot_key]
        assert got_phase["phase_increments"] == pytest.approx(
            phase_value["phase_increments"], abs=1e-12
        )
        assert got_phase["lo_phases"] == pytest.approx(
            phase_value["lo_phases"], abs=1e-12
        )
    assert recovered_meta["pending_controls"] == base_meta["pending_controls"]
    assert recovered_meta["pending_windows"] == base_meta["pending_windows"]
    assert recovered_meta["final_readouts"] == base_meta["final_readouts"]
    final_child = store.get_branch("child", "pol")
    lineage = store.resolve_lineage("pol", final_child["branch_id"])["lineage"]
    base_child = base_store.get_branch("child", "pol")
    base_lineage = base_store.resolve_lineage("pol", base_child["branch_id"])["lineage"]
    assert len(lineage) == len(base_lineage)
    assert sorted(item["branch"] for item in store.list_branches("pol")) == [
        "child",
        "main",
    ]
    parent_after = _parent_snapshot(store, "pol")
    assert {
        "branch": parent_after["branch"],
        "lineage": parent_after["lineage"],
        "result_count": parent_after["result_count"],
        "reports": parent_after["reports"],
        "metadata": parent_after["experiment"]["metadata"],
    } == parent_before_core

    # Fully committed policy branch retry recovers the same report id and does
    # not append duplicate commits or rows.
    third = recompute_feedback_session(
        store,
        plan,
        command_id="cmd-pol",
        digest="digest-pol",
        branch_name="child",
    ).to_dict()
    assert third["report_id"] == recovered["report_id"]
    assert _p82_physical_report(third) == _p82_physical_report(recovered)
    assert (
        len(store.resolve_lineage("pol", final_child["branch_id"])["lineage"])
        == len(lineage)
    )
    assert sorted(item["branch"] for item in store.list_branches("pol")) == [
        "child",
        "main",
    ]

    conflict_plan = _preview(
        store,
        "pol",
        {
            "kind": "policy",
            "policy_patch": {"controls": {"pm1.theta": {"gain": 4.0, "offset": 0.0}}},
            "effective_from_slot": 4,
            "random_policy": "same",
        },
    )
    with pytest.raises(RecomputeError) as conflict:
        recompute_feedback_session(
            store, conflict_plan, command_id="cmd-pol", digest="digest-pol", branch_name="child"
        )
    assert conflict.value.code == "branch_conflict"
    assert _parent_snapshot(store, "pol")["branch"] == parent_before["branch"]
    base_store.close()
    store.close()


def test_p82_moment_results_retry_recovers_with_tolerance(tmp_path: Path) -> None:
    """P8.2: committed moment rows are part of isolated recovery verification."""
    import cvsim.lab.experiment_session as session_module
    from cvsim.lab.experiment_store import StoreError

    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }
    base_store, _base_run, _base_session = _four_setting_store(
        tmp_path / "moment-base", "xpm", quadratures=("x", "p"), slots=6
    )
    fail_store, _fail_run, _fail_session = _four_setting_store(
        tmp_path / "moment-fail", "xpm", quadratures=("x", "p"), slots=6
    )
    source = {
        "experiment_id": "xpm",
        "branch": "main",
        "detector": "hd1",
        "setting": "x",
        "slot_start": 2,
        "slot_stop": 4,
    }
    base_plan = plan_recompute(base_store, source, change)
    fail_plan = plan_recompute(fail_store, source, change)
    original_advance = session_module.advance

    def moment_advance(session: Any, **kwargs: Any) -> Any:
        transition = original_advance(session, **kwargs)
        slot = int(
            transition.slot
            if transition.slot is not None
            else transition.session.run_state.slot
        )
        moment = {
            "query": "observations",
            "start_slot": max(0, slot - 1),
            "end_slot": slot,
            "target_names": ["q0", "q1"],
            "mean": [0.1 * (slot + 1), -0.2 * (slot + 1)],
            "covariance": [[1.0 + 0.01 * slot, 0.0], [0.0, 2.0 + 0.02 * slot]],
            "valid": True,
            "reason": "",
        }
        return dataclasses.replace(transition, moment_results=(moment,))

    session_module.advance = moment_advance
    try:
        baseline = recompute_feedback_session(
            base_store,
            base_plan,
            command_id="cmd-moment",
            digest="digest-moment",
            experiment_id="xpm~fb~moment",
        ).to_dict()
        original_commit = fail_store.commit
        state = {"calls": 0}

        def flaky_commit(expected_head, transition, command=None):
            state["calls"] += 1
            if state["calls"] == 4:
                raise StoreError("storage_failure", "simulated commit failure")
            return original_commit(expected_head, transition, command)

        fail_store.commit = flaky_commit  # type: ignore[method-assign]
        try:
            with pytest.raises(RecomputeError) as failed:
                recompute_feedback_session(
                    fail_store,
                    fail_plan,
                    command_id="cmd-moment",
                    digest="digest-moment",
                    experiment_id="xpm~fb~moment",
                )
        finally:
            fail_store.commit = original_commit  # type: ignore[method-assign]
        assert failed.value.code == "storage_failure"
        derived_branch = fail_store.get_branch("main", "xpm~fb~moment")
        partial_moments = _query_rows(
            fail_store,
            "xpm~fb~moment",
            derived_branch["branch_id"],
            kind="moment",
        )
        assert partial_moments
        # Tolerate a tiny floating perturbation in a committed moment row.
        first_moment = partial_moments[0]
        perturbed = copy.deepcopy(first_moment["payload"])
        perturbed["mean"][0] = float(perturbed["mean"][0]) + 1e-13
        fail_store._execute(
            "UPDATE results SET payload_json=? WHERE commit_id=? AND row_index=?",
            (
                json.dumps(perturbed, sort_keys=True, separators=(",", ":")),
                first_moment["commit_id"],
                first_moment["row_index"],
            ),
        )
        recovered = recompute_feedback_session(
            fail_store,
            fail_plan,
            command_id="cmd-moment",
            digest="digest-moment",
            experiment_id="xpm~fb~moment",
        ).to_dict()
        assert _p82_physical_report(recovered) == _p82_physical_report(baseline)
        moments_after = _query_rows(
            fail_store,
            "xpm~fb~moment",
            derived_branch["branch_id"],
            kind="moment",
        )
        base_branch = base_store.get_branch("main", "xpm~fb~moment")
        base_moments = _query_rows(
            base_store, "xpm~fb~moment", base_branch["branch_id"], kind="moment"
        )
        assert len(moments_after) == len(base_moments) == 12
        # Fully committed retry also recovers moment evidence without appending.
        repeated = recompute_feedback_session(
            fail_store,
            fail_plan,
            command_id="cmd-moment",
            digest="digest-moment",
            experiment_id="xpm~fb~moment",
        ).to_dict()
        assert repeated["report_id"] == recovered["report_id"]
        assert _p82_physical_report(repeated) == _p82_physical_report(recovered)
        assert (
            len(
                _query_rows(
                    fail_store,
                    "xpm~fb~moment",
                    derived_branch["branch_id"],
                    kind="moment",
                )
            )
            == 12
        )
    finally:
        session_module.advance = original_advance
        base_store.close()
        fail_store.close()


def test_p82_recovery_rows_moment_tolerance_and_deterministic_fields() -> None:
    from cvsim.lab.experiment_recompute import _recovery_rows_match

    expected = [
        (
            "moment",
            "x",
            {
                "query": "observations",
                "start_slot": 0,
                "end_slot": 2,
                "target_names": ["q0"],
                "mean": [0.25],
                "covariance": [[1.5]],
                "valid": True,
                "reason": "",
            },
        )
    ]
    within = copy.deepcopy(expected)
    within[0][2]["mean"][0] += 1e-13  # type: ignore[index]
    assert _recovery_rows_match(within, expected)
    beyond = copy.deepcopy(expected)
    beyond[0][2]["mean"][0] += 1e-6  # type: ignore[index]
    assert not _recovery_rows_match(beyond, expected)
    wrong_reason = copy.deepcopy(expected)
    wrong_reason[0][2]["reason"] = "invalid"  # type: ignore[index]
    assert not _recovery_rows_match(wrong_reason, expected)
    wrong_slot = copy.deepcopy(expected)
    wrong_slot[0][2]["start_slot"] = 1  # type: ignore[index]
    assert not _recovery_rows_match(wrong_slot, expected)


def test_feedback_report_rejects_incomplete_reference_evidence(tmp_path: Path) -> None:
    from cvsim.lab.experiment_store import StoreError

    change = {
        "kind": "control_gain",
        "binding_id": "b_phase",
        "gain": 6.0,
        "offset": 0.0,
    }
    store, _run, _session = _make_store(
        tmp_path / "ref-fail", exp_id="ref-fail", slots=6, committed=4
    )
    source = {
        "experiment_id": "ref-fail",
        "branch": "main",
        "detector": "hd1",
        "slot_start": 2,
        "slot_stop": 4,
    }
    plan = plan_recompute(store, source, change)
    original_load = store.load_committed

    def flaky_load(
        branch_id: str,
        commit_id: str | None = "HEAD",
        *,
        experiment_id: str | None = None,
    ) -> Any:
        if branch_id == plan.branch_id:
            raise StoreError("storage_failure", "simulated parent load failure")
        return original_load(branch_id, commit_id, experiment_id=experiment_id)

    store.load_committed = flaky_load  # type: ignore[method-assign]
    try:
        with pytest.raises(RecomputeError) as failed:
            recompute_feedback_session(
                store,
                plan,
                command_id="cmd-ref-load",
                digest="digest-ref-load",
                experiment_id="ref-fail-derived",
            )
    finally:
        store.load_committed = original_load  # type: ignore[method-assign]
    assert failed.value.code == "reference_recovery_failed"
    store.close()

    # Parent replay failure also fails explicitly instead of emitting a partial
    # comparison as a successful report.
    import cvsim.lab.experiment_session as session_module

    replay_store, replay_run, _replay_session = _make_store(
        tmp_path / "ref-replay", exp_id="ref-replay", slots=6, committed=4
    )
    replay_plan = plan_recompute(
        replay_store,
        {
            "experiment_id": "ref-replay",
            "branch": "main",
            "detector": "hd1",
            "slot_start": 2,
            "slot_stop": 4,
        },
        change,
    )
    original_open = session_module.open_session
    parent_identity = str(replay_run.identity)

    def flaky_open(prepared: Any, machine: Any = None, start: Any = None) -> Any:
        if str(getattr(prepared, "identity", "")) == parent_identity:
            raise RuntimeError("simulated parent replay failure")
        return original_open(prepared, machine, start)

    session_module.open_session = flaky_open
    try:
        with pytest.raises(RecomputeError) as replay_failed:
            recompute_feedback_session(
                replay_store,
                replay_plan,
                command_id="cmd-ref-replay",
                digest="digest-ref-replay",
                experiment_id="ref-replay-derived",
            )
    finally:
        session_module.open_session = original_open
        replay_store.close()
    assert replay_failed.value.code == "reference_recovery_failed"


def test_report_snapshot_recovery_rejects_setting_or_repeat_mismatch(
    tmp_path: Path,
) -> None:
    from cvsim.lab.experiment_recompute import _recover_lineage_report_snapshot

    store, _run, _session = _four_setting_store(
        tmp_path / "snapshots", "snaps", quadratures=("x", "p"), slots=4
    )
    branch = store.get_branch("main", "snaps")
    ok = _recover_lineage_report_snapshot(
        store, "snaps", branch["branch_id"], "x", 0
    )
    assert ok["setting"] == "x"
    assert ok["repeat"] == 0
    assert ok["settled"] is True
    assert int(ok["completed_slots"]) == 4
    with pytest.raises(RecomputeError) as repeat_mismatch:
        _recover_lineage_report_snapshot(
            store, "snaps", branch["branch_id"], "x", 1
        )
    assert repeat_mismatch.value.code == "report_snapshot_mismatch"
    with pytest.raises(RecomputeError) as missing_setting:
        _recover_lineage_report_snapshot(
            store, "snaps", branch["branch_id"], "missing", 0
        )
    assert missing_setting.value.code == "report_snapshot_unavailable"
    store.close()


def test_p82_feedback_window_preview_rejects_invalid_windows(tmp_path: Path) -> None:
    store, _run, _session = _make_store(
        tmp_path / "winval", exp_id="winval", slots=8
    )
    before = _parent_snapshot(store, "winval")
    source = {
        "experiment_id": "winval",
        "branch": "main",
        "detector": "hd1",
        "slot_start": 2,
        "slot_stop": 4,
    }

    def preview(change: dict[str, Any]) -> Any:
        return plan_recompute(store, source, change)

    legal = preview(
        {
            "kind": "window",
            "windows": [
                {
                    "name": "full",
                    "start_s": 0.0,
                    "stop_s": 30e-9,
                    "integration": "rectangular",
                }
            ],
        }
    )
    assert legal.preview_kind == "feedback_resim"
    assert legal.execution == "feedback_resim"
    full_slot = preview(
        {
            "kind": "window",
            "windows": [
                {
                    "name": "full",
                    "start_s": 0.0,
                    "stop_s": PERIOD,
                    "integration": "rectangular",
                }
            ],
        }
    )
    assert full_slot.preview_kind == "feedback_resim"
    cases = [
        ({"kind": "window", "windows": []}, "invalid_windows"),
        (
            {
                "kind": "window",
                "windows": [{"name": "full", "start_s": 30e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [
                    {"name": "full", "start_s": 0.0, "stop_s": PERIOD + 1e-9}
                ],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [{"name": "full", "start_s": -1e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
        ({"kind": "feedback_window", "binding_id": "b_phase"}, "missing_field"),
        (
            {
                "kind": "window",
                "windows": [
                    {"name": "inner", "start_s": 0.0, "stop_s": PERIOD + 1e-9}
                ],
            },
            "invalid_window",
        ),
        (
            {
                "kind": "window",
                "windows": [{"name": "inner", "start_s": 30e-9, "stop_s": 10e-9}],
            },
            "invalid_window",
        ),
    ]
    for change, code in cases:
        with pytest.raises(RecomputeError) as invalid:
            preview(change)
        assert invalid.value.code == code
    assert _parent_snapshot(store, "winval") == before
    store.close()
