# ruff: noqa: E402, I001
"""P8 E2 resource, reconciliation and rollback benchmark.

Usage::

    uv run --no-sync python -m benchmarks.benchmark_tdm_p8 --smoke
    uv run --no-sync python -m benchmarks.benchmark_tdm_p8 \
        --out docs/architecture/cvsim-p8-benchmark.json

All inputs are synthetic software-verification fixtures.  Timings are
reported per physical model and host; no cross-model speedup is claimed.
P7/P6/P5/P3/P2 baseline files are never overwritten.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import hashlib
import json
import math
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

for _thread_var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_thread_var, "1")

import numpy as np

from cvsim.lab.engineering_checkpoint import (
    decode_engineering_session_checkpoint,
    encode_engineering_session_checkpoint,
)
from cvsim.lab.engineering_local import estimate_lab_state_bytes
from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_recompute import plan_recompute, recompute_feedback_session
from cvsim.lab.experiment_session import (
    advance,
    finish_session,
    open_session,
    pause_session,
    resume_session,
)
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.network import EventKey
from tests.p8_reference import (
    adc_code_center,
    cell_weighted_window,
    control_law,
    delivery_timetable,
    fixed_phase_coherent_state,
)

ROOT = Path(__file__).resolve().parent.parent
P5 = ROOT / "tests" / "fixtures" / "p5"
P7 = ROOT / "tests" / "fixtures" / "p7"
P8 = ROOT / "tests" / "fixtures" / "p8"
PERIOD = 40e-9
CHAIN_DELAY_S = 3e-9
ADC_DELAY_S = 2e-9
FULL_WINDOW = {
    "name": "full",
    "start_s": 0.0,
    "stop_s": PERIOD,
    "integration": "rectangular",
}
TOLERANCES = {
    "phase_rad": 1e-12,
    "mean": 1e-10,
    "covariance": 1e-10,
    "time_s": 1e-15,
    "window_value": 1e-12,
}
THREAD_VARS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)

FIXED_CONFIG: dict[str, Any] = {
    "seed": 0,
    "repeat": 0,
    "gate_impl": "local",
    "check_policy": "slot",
    "settings_history": "bounded",
    "budget_bytes": 128 * 1024 * 1024,
    "storage_retention": {"retain_waveforms": True, "history": "windowed"},
    "checkpoint_policy": "encode_decode_and_single_midpoint_sqlite_commit",
}

PHYSICAL_MODELS = {
    "two_path_loop_open_loop_p7": (
        "两路循环工程，engineering_v1 快捷接收链，无信号图、无反馈（固定 PM1 theta=0）"
    ),
    "two_path_loop_closed_loop_p8": (
        "两路循环工程，engineering_project_v2 + 信号图接收链与 PM1 整槽窗口控制；"
        "未启用控制变体移除相位绑定"
    ),
    "two_branch_closed_loop_p8": (
        "双支路工程，HD1 展开接收链窗口经线性控制器驱动 PM1，HD2 保留旧快捷接收链"
    ),
    "six_path_binding_p8": (
        "六路夹具，hd_a 保留快捷链、hd_b 展开接收链，延时 dly 由实际拓扑解析，无反馈"
    ),
    "xingqi_four_receivers_p8": (
        "星启版四接收链 257 槽实际光学采样，共享本振为合成参数，x/p 两组设置，"
        "无反馈配置报告为开环"
    ),
}


def _stats(samples: list[float]) -> dict[str, Any]:
    if not samples:
        return {
            "count": 0,
            "median_s": 0.0,
            "p95_s": 0.0,
            "min_s": 0.0,
            "max_s": 0.0,
            "mean_s": 0.0,
            "total_s": 0.0,
        }
    ordered = sorted(samples)
    p95 = ordered[min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)]
    return {
        "count": len(samples),
        "median_s": float(statistics.median(ordered)),
        "p95_s": float(p95),
        "min_s": float(ordered[0]),
        "max_s": float(ordered[-1]),
        "mean_s": float(statistics.fmean(ordered)),
        "total_s": float(sum(ordered)),
    }


def _settings(
    slots: int,
    *,
    quadratures: tuple[str, ...] = ("x",),
    history: str = "bounded",
) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": int(slots),
        "history": history,
        "budget_bytes": int(FIXED_CONFIG["budget_bytes"]),
        "seed": int(FIXED_CONFIG["seed"]),
        "repeat": int(FIXED_CONFIG["repeat"]),
        "gate_impl": str(FIXED_CONFIG["gate_impl"]),
        "check_policy": str(FIXED_CONFIG["check_policy"]),
        "quadratures": list(quadratures),
        "observe": [],
    }


def _receiver_chain() -> dict[str, Any]:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    return copy.deepcopy(doc["engineering"]["receivers"]["hd2"])


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _loop_v2_doc(*, slots: int, bind_phase: bool = True) -> dict[str, Any]:
    doc = _load_json(P8 / "two_path_loop_v2.json")
    doc["project"]["run_defaults"]["acquisition_slots"] = int(slots)
    doc["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    doc["engineering"]["storage"] = dict(FIXED_CONFIG["storage_retention"])
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
        elif dev["id"] == "ctrl":
            dev["params"] = {"gain": 2.0, "offset": 0.1}
    if not bind_phase:
        doc["signal_graph"]["bindings"] = [
            item for item in doc["signal_graph"]["bindings"] if item["id"] != "b_phase"
        ]
    return doc


def _loop_p7_parts(doc_v2: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    project = copy.deepcopy(doc_v2["project"])
    base = doc_v2["engineering"]
    engineering_v1 = {
        "version": "engineering_v1",
        "time_base": copy.deepcopy(base["time_base"]),
        "delays": copy.deepcopy(base["delays"]),
        "lo": copy.deepcopy(base["lo"]),
        "receivers": {"hd": _receiver_chain()},
        "windows": copy.deepcopy(base["windows"]),
        "delivery": copy.deepcopy(base["delivery"]),
        "storage": copy.deepcopy(base["storage"]),
    }
    return project, engineering_v1


def _two_branch_v2_doc(*, slots: int, bind_phase: bool = True) -> dict[str, Any]:
    doc = _load_json(P8 / "two_branch_v2.json")
    doc["project"]["run_defaults"]["acquisition_slots"] = int(slots)
    for inst in doc["project"]["network"]["instances"]:
        if inst["id"] in {"hd1", "hd2"}:
            inst["params"]["phi"] = 0.0
        if inst["id"] == "pm1":
            inst["params"]["theta"] = 0.0
    doc["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    doc["engineering"]["delivery"]["latency_s"] = CHAIN_DELAY_S
    doc["engineering"]["storage"] = dict(FIXED_CONFIG["storage_retention"])
    for dev in doc["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": 2.0, "offset": 0.1}
        elif dev["id"] == "integ":
            dev["params"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
        elif dev["id"] == "adc":
            dev["params"]["delivery_latency_s"] = ADC_DELAY_S
    if not bind_phase:
        doc["signal_graph"]["bindings"] = [
            item for item in doc["signal_graph"]["bindings"] if item["id"] != "b_phase"
        ]
    return doc


def _two_branch_p7_parts(doc_v2: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    project = copy.deepcopy(doc_v2["project"])
    base = doc_v2["engineering"]
    chain = _receiver_chain()
    engineering_v1 = {
        "version": "engineering_v1",
        "time_base": copy.deepcopy(base["time_base"]),
        "delays": copy.deepcopy(base["delays"]),
        "lo": copy.deepcopy(base["lo"]),
        "receivers": {"hd1": copy.deepcopy(chain), "hd2": copy.deepcopy(chain)},
        "windows": copy.deepcopy(base["windows"]),
        "delivery": copy.deepcopy(base["delivery"]),
        "storage": copy.deepcopy(base["storage"]),
    }
    return project, engineering_v1


def _advance_session(run: Any, slots: int) -> dict[str, Any]:
    session = open_session(run)
    slot_times: list[float] = []
    digest = hashlib.sha256()
    counts: dict[str, int] = {
        "records": 0,
        "windows": 0,
        "waveforms": 0,
        "controls": 0,
        "events": 0,
        "delivered_windows": 0,
        "window_controls": 0,
    }
    peaks = {
        "in_flight_queue_peak": 0,
        "engineering_pending_peak": 0,
        "pending_delivery_peak": 0,
        "pending_windows_peak": 0,
        "pending_controls_peak": 0,
        "active_peak": 0,
    }
    started = time.perf_counter()
    for _ in range(int(slots)):
        t0 = time.perf_counter()
        transition = advance(session, unit="slot")
        slot_times.append(time.perf_counter() - t0)
        session = transition.session
        eng = transition.engineering or {}
        for key in counts:
            counts[key] += len(eng.get(key) or [])
        digest.update(_transition_digest(transition))
        _update_peaks(peaks, session)
    wall = time.perf_counter() - started
    eng_state = session.engineering_state
    state = {
        "slot": int(session.run_state.slot),
        "completed_slots": int(session.completed_slots),
        "active_peak": int(peaks["active_peak"]),
        "in_flight_queue_peak": int(peaks["in_flight_queue_peak"]),
        "engineering_pending_peak": int(peaks["engineering_pending_peak"]),
        "pending_delivery_peak": int(peaks["pending_delivery_peak"]),
        "pending_windows_peak": int(peaks["pending_windows_peak"]),
        "pending_controls_peak": int(peaks["pending_controls_peak"]),
        "records_end": int(counts["records"]),
        "windows_end": int(counts["windows"]),
        "waveforms_end": int(counts["waveforms"]),
        "controls_end": int(counts["controls"]),
        "events_end": int(counts["events"]),
        "delivered_windows_end": int(counts["delivered_windows"]),
        "window_controls_end": int(counts["window_controls"]),
        "applied_controls_end": len(eng_state.applied_controls) if eng_state else 0,
        "pending_windows_end": len(eng_state.pending_windows) if eng_state else 0,
        "pending_controls_end": len(eng_state.pending_controls) if eng_state else 0,
        "lab_state_estimate_bytes": estimate_lab_state_bytes(eng_state)
        if eng_state
        else 0,
    }
    signal_plan = getattr(run, "signal_plan", None)
    return {
        "wall_s": float(wall),
        "slot_times": slot_times,
        "content_sha256": digest.hexdigest(),
        "delivered": {key: int(value) for key, value in counts.items()},
        "state": state,
        "control_targets": len(signal_plan.control_targets)
        if signal_plan is not None
        else 0,
        "window_control_bindings": len(signal_plan.window_control_bindings)
        if signal_plan is not None
        else 0,
        "applied_controls": len(eng_state.applied_controls) if eng_state else 0,
        "has_signal_graph": signal_plan is not None,
        "engineering_version": str(run.spec.version),
    }


def _transition_digest(transition: Any) -> bytes:
    payload = {
        "setting": transition.setting,
        "slot": transition.slot,
        "records": transition.records,
        "engineering": transition.engineering or {},
    }
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def _update_peaks(peaks: dict[str, int], session: Any) -> None:
    run_state = session.run_state
    peaks["active_peak"] = max(peaks["active_peak"], int(run_state.active_peak))
    in_flight = len(tuple(run_state.tdm.in_flight)) if hasattr(run_state.tdm, "in_flight") else 0
    peaks["in_flight_queue_peak"] = max(peaks["in_flight_queue_peak"], in_flight)
    eng_state = session.engineering_state
    if eng_state is None:
        return
    progress_pending = sum(len(item.pending) for item in eng_state.progress.values())
    peaks["engineering_pending_peak"] = max(
        peaks["engineering_pending_peak"], int(progress_pending)
    )
    peaks["pending_delivery_peak"] = max(
        peaks["pending_delivery_peak"], len(eng_state.state.pending_delivery)
    )
    peaks["pending_windows_peak"] = max(
        peaks["pending_windows_peak"], len(eng_state.pending_windows)
    )
    peaks["pending_controls_peak"] = max(
        peaks["pending_controls_peak"], len(eng_state.pending_controls)
    )


def _measure_variant(
    prepare_fn: Any, slots: int, *, repeats: int, warmup: int
) -> dict[str, Any]:
    prep_times: list[float] = []
    run_times: list[float] = []
    end_to_end: list[float] = []
    slot_times: list[float] = []
    last: dict[str, Any] | None = None
    last_run: Any = None
    for iteration in range(int(warmup) + int(repeats)):
        t0 = time.perf_counter()
        run = prepare_fn()
        prep = time.perf_counter() - t0
        result = _advance_session(run, slots)
        if iteration >= int(warmup):
            prep_times.append(prep)
            run_times.append(result["wall_s"])
            end_to_end.append(prep + result["wall_s"])
            slot_times.extend(result["slot_times"])
            last = result
            last_run = run
    assert last is not None and last_run is not None
    return {
        "feedback_mode": "closed_loop"
        if last["control_targets"]
        else "open_loop",
        "has_signal_graph": bool(last["has_signal_graph"]),
        "engineering_version": str(last["engineering_version"]),
        "control_targets": int(last["control_targets"]),
        "window_control_bindings": int(last["window_control_bindings"]),
        "applied_controls": int(last["applied_controls"]),
        "prepare_timing": _stats(prep_times),
        "timing": _stats(run_times),
        "end_to_end_timing": _stats(end_to_end),
        "slot_timing": _stats(slot_times),
        "delivered": dict(last["delivered"]),
        "state": dict(last["state"]),
        "content_sha256": last["content_sha256"],
    }


def _commit(store: ExperimentStore, experiment_id: str, transition: Any) -> Any:
    branch = store.get_branch("main", experiment_id)
    return store.commit(
        {
            "experiment_id": experiment_id,
            "branch_id": branch["branch_id"],
            "commit_id": branch["commit_id"],
            "version": branch["version"],
        },
        transition,
    )


def _db_sidecar_sizes(db_path: Path) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for suffix, label in (("", "main"), ("-wal", "wal"), ("-shm", "shm")):
        path = Path(str(db_path) + suffix)
        sizes[label] = int(path.stat().st_size) if path.exists() else 0
    return sizes


def _db_total_bytes(db_path: Path) -> int:
    return sum(_db_sidecar_sizes(db_path).values())


def _stats_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for key, value in after.items():
        if key == "path":
            continue
        if isinstance(value, int) and isinstance(before.get(key), int):
            out[key] = int(value) - int(before[key])
    return out


def _measure_checkpoint_restore(
    prepare_fn: Any,
    slots: int,
    *,
    repeats: int,
    warmup: int,
    expected_digest: str,
) -> dict[str, Any]:
    resume_slot = max(1, int(slots) // 2)
    encode_times: list[float] = []
    decode_times: list[float] = []
    commit_times: list[float] = []
    recovery_times: list[float] = []
    continue_times: list[float] = []
    slot_times: list[float] = []
    checkpoint_bytes: list[int] = []
    bundle_bytes: list[int] = []
    db_deltas: list[dict[str, Any]] = []
    matches = True
    last_counts: dict[str, int] = {}
    for _iteration in range(int(warmup) + int(repeats)):
        tmp_dir = Path(tempfile.mkdtemp(prefix="cvsim-p8-bench-ckpt-"))
        db_path = tmp_dir / "checkpoint.db"
        store = ExperimentStore(db_path)
        try:
            run = prepare_fn()
            store.create_experiment("ckpt", run, engineering_run=run)
            session = open_session(run)
            digest = hashlib.sha256()
            counts: dict[str, int] = defaultdict(int)
            for _ in range(resume_slot):
                t0 = time.perf_counter()
                transition = advance(session, unit="slot")
                slot_times.append(time.perf_counter() - t0)
                session = transition.session
                digest.update(_transition_digest(transition))
                _add_eng_counts(counts, transition)
            started = time.perf_counter()
            bundle = encode_engineering_session_checkpoint(session)
            encode_times.append(time.perf_counter() - started)
            raw_bundle = bundle.to_bytes()
            bundle_bytes.append(len(raw_bundle))
            checkpoint_bytes.append(
                sum(len(value) for value in bundle.arrays.values())
                + len(json.dumps(dict(bundle.meta), default=str).encode("utf-8"))
            )
            started = time.perf_counter()
            decoded = decode_engineering_session_checkpoint(
                bundle, session.prepared_effective, run
            )
            decode_times.append(time.perf_counter() - started)
            assert int(decoded.completed_slots) == int(session.completed_slots)
            stats_before = store.stats()
            file_before = _db_total_bytes(db_path)
            sidecar_before = _db_sidecar_sizes(db_path)
            started = time.perf_counter()
            branch = store.get_branch("main", "ckpt")
            store.commit(
                {
                    "experiment_id": "ckpt",
                    "branch_id": branch["branch_id"],
                    "commit_id": branch["commit_id"],
                    "version": branch["version"],
                },
                transition,
            )
            commit_times.append(time.perf_counter() - started)
            stats_after = store.stats()
            file_after = _db_total_bytes(db_path)
            sidecar_after = _db_sidecar_sizes(db_path)
            db_deltas.append(
                {
                    "statistics": _stats_delta(stats_before, stats_after),
                    "file_bytes": {
                        "before": int(file_before),
                        "after": int(file_after),
                        "delta": int(file_after - file_before),
                        "components_before": sidecar_before,
                        "components_after": sidecar_after,
                    },
                }
            )
        finally:
            store.close()
        started = time.perf_counter()
        recovered_store = ExperimentStore(db_path)
        try:
            recovered_branch = recovered_store.get_branch("main", "ckpt")
            recovered_session = recovered_store.load_committed(
                recovered_branch["branch_id"], recovered_branch["commit_id"]
            )
        finally:
            recovered_store.close()
        recovery_times.append(time.perf_counter() - started)
        continue_started = time.perf_counter()
        for _ in range(int(slots) - resume_slot):
            t0 = time.perf_counter()
            transition = advance(recovered_session, unit="slot")
            slot_times.append(time.perf_counter() - t0)
            recovered_session = transition.session
            digest.update(_transition_digest(transition))
            _add_eng_counts(counts, transition)
        continue_times.append(time.perf_counter() - continue_started)
        last_counts = dict(counts)
        if digest.hexdigest() != expected_digest:
            matches = False
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return {
        "feedback_mode": "closed_loop",
        "resume_slot": int(resume_slot),
        "repeats": int(repeats),
        "warmup": int(warmup),
        "matches_uninterrupted": bool(matches),
        "delivered": last_counts,
        "encode_timing": _stats(encode_times),
        "decode_timing": _stats(decode_times),
        "commit_timing": _stats(commit_times),
        "recovery_timing": _stats(recovery_times),
        "continue_timing": _stats(continue_times),
        "slot_timing": _stats(slot_times),
        "single_checkpoint_bytes": int(
            statistics.median(checkpoint_bytes) if checkpoint_bytes else 0
        ),
        "checkpoint_bundle_bytes": int(
            statistics.median(bundle_bytes) if bundle_bytes else 0
        ),
        "database_delta": db_deltas[-1]
        if db_deltas
        else {
            "statistics": {},
            "file_bytes": {"before": 0, "after": 0, "delta": 0},
        },
    }


def _add_eng_counts(counts: dict[str, int], transition: Any) -> None:
    eng = transition.engineering or {}
    for key in (
        "records",
        "windows",
        "waveforms",
        "controls",
        "events",
        "delivered_windows",
        "window_controls",
    ):
        counts[key] += len(eng.get(key) or [])


def _measure_recompute(
    prepare_fn: Any,
    *,
    slots: int,
    detector: str,
    target: str,
    repeats: int,
    warmup: int,
) -> dict[str, Any]:
    policy_plan_times: list[float] = []
    policy_exec_times: list[float] = []
    window_plan_times: list[float] = []
    window_exec_times: list[float] = []
    policy_meta: dict[str, Any] | None = None
    window_meta: dict[str, Any] | None = None
    mid = max(1, int(slots) // 2)
    slot_start = max(1, mid - 2)
    for iteration in range(int(warmup) + int(repeats)):
        tmp_dir = Path(tempfile.mkdtemp(prefix="cvsim-p8-bench-recompute-"))
        store = ExperimentStore(tmp_dir / "recompute.db")
        try:
            run = prepare_fn()
            store.create_experiment("parent", run, engineering_run=run)
            session = open_session(run)
            tr_mid = advance(session, unit=mid)
            session = tr_mid.session
            _commit(store, "parent", tr_mid)
            source = {
                "experiment_id": "parent",
                "branch": "main",
                "detector": detector,
                "slot_start": slot_start,
                "slot_stop": mid,
            }
            policy_change = {
                "kind": "policy",
                "policy_patch": {
                    "controls": {target: {"gain": 3.0, "offset": 0.0}}
                },
                "effective_from_slot": mid,
                "random_policy": "same",
            }
            t0 = time.perf_counter()
            policy_plan = plan_recompute(store, source, policy_change)
            plan_dt = time.perf_counter() - t0
            t0 = time.perf_counter()
            policy_report = recompute_feedback_session(
                store,
                policy_plan,
                command_id=f"policy-{iteration}",
                digest=f"policy-digest-{iteration}",
                branch_name=f"bench-policy-{iteration}",
            )
            exec_dt = time.perf_counter() - t0
            if iteration >= int(warmup):
                policy_plan_times.append(plan_dt)
                policy_exec_times.append(exec_dt)
                policy_meta = dict(policy_report.to_dict()["recompute"])
            new_window = {
                "name": "full",
                "start_s": 0.0,
                "stop_s": 30e-9,
                "integration": "rectangular",
            }
            window_change = {
                "kind": "window",
                "windows": [copy.deepcopy(new_window)],
            }
            t0 = time.perf_counter()
            window_plan = plan_recompute(store, source, window_change)
            plan_dt = time.perf_counter() - t0
            t0 = time.perf_counter()
            window_report = recompute_feedback_session(
                store,
                window_plan,
                command_id=f"window-{iteration}",
                digest=f"window-digest-{iteration}",
            )
            exec_dt = time.perf_counter() - t0
            if iteration >= int(warmup):
                window_plan_times.append(plan_dt)
                window_exec_times.append(exec_dt)
                window_meta = dict(window_report.to_dict()["recompute"])
        finally:
            store.close()
            shutil.rmtree(tmp_dir, ignore_errors=True)
    assert policy_meta is not None and window_meta is not None
    policy_out_end = int(policy_meta["actual_compute_range"][1])
    window_out_end = int(window_meta["actual_compute_range"][1])
    return {
        "policy_branch": {
            "execution": policy_meta["execution"],
            "checkpoint_used": policy_meta["checkpoint_used"],
            "truly_reused_slots": policy_meta["truly_reused_slots"],
            "recomputed_from_slot": policy_meta["recomputed_from_slot"],
            "actual_replayed_slots": int(
                policy_out_end - int(policy_meta["recomputed_from_slot"])
            ),
            "first_different_phase_slot": policy_meta["first_different_phase_slot"],
            "first_optical_difference_slot": policy_meta[
                "first_optical_difference_slot"
            ],
            "samples_regenerated": bool(policy_meta["samples"]["regenerated"]),
            "reused_ideal_samples": bool(
                policy_meta["samples"]["reused_ideal_samples"]
            ),
            "fallback_reason": policy_meta["fallback_reason"],
            "plan_timing": _stats(policy_plan_times),
            "execute_timing": _stats(policy_exec_times),
        },
        "feedback_resim_window": {
            "execution": window_meta["execution"],
            "checkpoint_used": window_meta["checkpoint_used"],
            "truly_reused_slots": window_meta["truly_reused_slots"],
            "recomputed_from_slot": window_meta["recomputed_from_slot"],
            "actual_replayed_slots": int(
                window_out_end - int(window_meta["recomputed_from_slot"])
            ),
            "first_different_phase_slot": window_meta["first_different_phase_slot"],
            "first_optical_difference_slot": window_meta[
                "first_optical_difference_slot"
            ],
            "samples_regenerated": bool(window_meta["samples"]["regenerated"]),
            "reused_ideal_samples": bool(
                window_meta["samples"]["reused_ideal_samples"]
            ),
            "fallback_reason": window_meta["fallback_reason"],
            "plan_timing": _stats(window_plan_times),
            "execute_timing": _stats(window_exec_times),
        },
    }


def _bench_closed_loop_case(
    model: str,
    *,
    slots: int,
    repeats: int,
    warmup: int,
    p7_builder: Any,
    v2_doc_builder: Any,
    detector: str,
    target: str,
) -> dict[str, Any]:
    p7_project, p7_engineering = p7_builder()
    p7_settings = _settings(slots)
    disabled_doc = v2_doc_builder(bind_phase=False)
    enabled_doc = v2_doc_builder(bind_phase=True)

    p7 = _measure_variant(
        lambda: prepare_engineering_run(
            p7_project, p7_settings, None, None, p7_engineering
        ),
        slots,
        repeats=repeats,
        warmup=warmup,
    )
    disabled = _measure_variant(
        lambda: prepare_engineering_run(disabled_doc, p7_settings),
        slots,
        repeats=repeats,
        warmup=warmup,
    )
    enabled = _measure_variant(
        lambda: prepare_engineering_run(enabled_doc, p7_settings),
        slots,
        repeats=repeats,
        warmup=warmup,
    )
    enabled_prefix = _measure_variant(
        lambda: prepare_engineering_run(enabled_doc, p7_settings),
        slots,
        repeats=1,
        warmup=0,
    )
    restore = _measure_checkpoint_restore(
        lambda: prepare_engineering_run(enabled_doc, p7_settings),
        slots,
        repeats=repeats,
        warmup=warmup,
        expected_digest=str(enabled_prefix["content_sha256"]),
    )
    recompute = _measure_recompute(
        lambda: prepare_engineering_run(enabled_doc, p7_settings),
        slots=slots,
        detector=detector,
        target=target,
        repeats=repeats,
        warmup=warmup,
    )
    return {
        "case": f"loop_two_path_{slots}" if model == "two_path_loop" else f"{model}_{slots}",
        "model": model,
        "slots": int(slots),
        "repeats": int(repeats),
        "warmup": int(warmup),
        "p7_open_loop": p7,
        "p8_control_disabled": disabled,
        "p8_control_enabled": enabled,
        "checkpoint_restore": restore,
        "closed_loop_recompute": recompute,
        "note": (
            "同一工程模型下分别计时；时间依赖主机负载，不同物理模型分别报告，"
            "不直接宣称加速。"
        ),
    }


def _reconciliation_report(*, slots: int) -> dict[str, Any]:
    doc = _two_branch_v2_doc(slots=slots)
    run = prepare_engineering_run(doc, _settings(slots))
    trace = _trace_for_reconciliation(run, slots)
    errors = dict.fromkeys(TOLERANCES, 0.0)
    alpha_probe = complex(0.5, 0.2)
    applied = trace["session"].engineering_state.applied_controls
    for source_slot in range(max(0, slots - 2)):
        block = trace["blocks"].get(("hd1", source_slot))
        event = trace["delivered"].get(("hd1", source_slot, "full"))
        if block is None or event is None:
            continue
        samples = block["samples"]
        times = [float(t) for t in samples["times_s"]]
        expected_times = [
            source_slot * PERIOD + index * 1e-9 for index in range(40)
        ]
        _max_error(errors, "time_s", times, expected_times)
        centers = [
            adc_code_center(int(code), -5.0, 5.0, 8) for code in samples["codes"]
        ]
        _max_error(errors, "window_value", samples["reconstructed_v"], centers)
        expected_window = cell_weighted_window(
            times, centers, source_slot * PERIOD, (source_slot + 1) * PERIOD
        )
        _max_error(errors, "window_value", event["value"], expected_window)
        timetable = delivery_timetable(
            source_slot=source_slot,
            slot_period_s=PERIOD,
            last_dependent_sample_s=times[-1],
            adc_delay_s=ADC_DELAY_S,
            chain_delay_s=CHAIN_DELAY_S,
            control_delay_s=0.0,
        )
        _max_error(errors, "time_s", event["measured_s"], timetable["measured_s"])
        _max_error(
            errors, "time_s", event["available_s"], timetable["available_s"]
        )
        expected_phase = control_law(expected_window, 2.0, 0.1)
        target_slot = int(timetable["target_slot"])
        if target_slot >= slots:
            continue
        frozen = trace["transitions"][target_slot].session.engineering_state.frozen_slot_inputs
        if frozen is not None and "pm1.theta" in frozen.get("phase_increments", {}):
            _max_error(
                errors,
                "phase_rad",
                frozen["phase_increments"]["pm1.theta"],
                expected_phase,
            )
        control = next(
            (
                item
                for item in applied
                if item["source_channel"] == "hd1"
                and int(item["source_slot"]) == source_slot
                and item["target_instance"] == "pm1"
            ),
            None,
        )
        if control is not None:
            _max_error(errors, "phase_rad", control["value"], expected_phase)
        cut = trace["transitions"][target_slot].session.run_state.slices.get(
            (target_slot, "pre_measure")
        )
        if cut is not None:
            mode = EventKey("pm1", "out", target_slot, "phase")
            expected_mean, expected_cov = fixed_phase_coherent_state(
                alpha_probe, expected_phase
            )
            _max_error(errors, "mean", cut.mean(mode), expected_mean)
            _max_error(errors, "covariance", cut.covariance([mode]), expected_cov)
    repeat = _trace_for_reconciliation(prepare_engineering_run(doc, _settings(slots)), slots)
    events_a = [
        (
            item["event_id"],
            item["channel"],
            item["slot"],
            item["window_name"],
            item["valid"],
            item["value"],
        )
        for item in trace["delivered"].values()
    ]
    events_b = [
        (
            item["event_id"],
            item["channel"],
            item["slot"],
            item["window_name"],
            item["valid"],
            item["value"],
        )
        for item in repeat["delivered"].values()
    ]
    identities_match = bool(events_a == events_b) and bool(
        [
            (item["control_id"], item["target_slot"], item["source_event_id"])
            for item in applied
        ]
        == [
            (item["control_id"], item["target_slot"], item["source_event_id"])
            for item in repeat["session"].engineering_state.applied_controls
        ]
    )
    sat_doc = _two_branch_v2_doc(slots=4)
    for inst in sat_doc["signal_graph"]["devices"]:
        if inst["id"] == "adc":
            inst["params"]["vmin"] = -0.05
            inst["params"]["vmax"] = 0.05
    sat_trace = _trace_for_reconciliation(
        prepare_engineering_run(sat_doc, _settings(4)), 4
    )
    sat_event = sat_trace["delivered"].get(("hd1", 0, "full"), {})
    return {
        "slots": int(slots),
        "tolerances": dict(TOLERANCES),
        "max_errors": errors,
        "identities_match": identities_match,
        "within_tolerance": all(
            errors[key] <= TOLERANCES[key] for key in TOLERANCES
        ),
        "saturated_window_value_is_none": sat_event.get("value") is None
        and sat_event.get("valid") is False,
    }


def _trace_for_reconciliation(run: Any, slots: int) -> dict[str, Any]:
    session = open_session(run)
    transitions: list[Any] = []
    delivered: dict[tuple[str, int, str], dict[str, Any]] = {}
    blocks: dict[tuple[str, int], dict[str, Any]] = {}
    while session.completed_slots < slots or not session.settled:
        transition = advance(session, unit="slot")
        session = transition.session
        transitions.append(transition)
        eng = transition.engineering or {}
        for window in eng.get("delivered_windows", []) or []:
            delivered[
                (str(window["channel"]), int(window["slot"]), str(window["window_name"]))
            ] = dict(window)
        for block in eng.get("waveforms", []) or []:
            blocks[(str(block["detector"]), int(block["slot"]))] = dict(block)
        if session.settled and session.completed_slots >= slots:
            break
    return {
        "session": session,
        "transitions": transitions,
        "delivered": delivered,
        "blocks": blocks,
    }


def _max_error(errors: dict[str, float], key: str, got: Any, want: Any) -> None:
    got_arr = np.asarray(got, dtype=float)
    want_arr = np.asarray(want, dtype=float)
    diff = float(np.max(np.abs(got_arr - want_arr))) if got_arr.size else 0.0
    errors[key] = max(errors.get(key, 0.0), diff)


def _six_path_report() -> dict[str, Any]:
    doc = _load_json(P8 / "six_path_v2.json")
    doc["project"]["run_defaults"]["acquisition_slots"] = 4
    doc["engineering"]["storage"] = dict(FIXED_CONFIG["storage_retention"])
    settings = _settings(4, history="full")
    run = prepare_engineering_run(doc, settings)
    trace = _advance_session(run, 4)
    rename_instances = {"hd_b": "det_z", "dly": "delay_q"}
    renamed = copy.deepcopy(doc)
    for inst in renamed["project"]["network"]["instances"]:
        inst["id"] = rename_instances.get(inst["id"], inst["id"])
    for conn in renamed["project"]["network"]["connections"]:
        for end in ("source", "target"):
            endpoint = conn[end]
            endpoint[0] = rename_instances.get(endpoint[0], endpoint[0])
    renamed["engineering"]["delays"] = {
        rename_instances.get(key, key): value
        for key, value in renamed["engineering"]["delays"].items()
    }
    for dev in renamed["signal_graph"]["devices"]:
        if dev.get("physical_ref") == "hd_b":
            dev["physical_ref"] = "det_z"
    for binding in renamed["signal_graph"]["bindings"]:
        if binding["physical_instance"] == "hd_b":
            binding["physical_instance"] = "det_z"
    renamed_run = prepare_engineering_run(renamed, settings)
    return {
        "feedback_mode": "closed_loop"
        if run.signal_plan.control_targets
        else "open_loop",
        "control_targets": len(run.signal_plan.control_targets),
        "applied_controls": int(trace["applied_controls"]),
        "settings_history": "full",
        "settings_history_note": (
            "six_path 夹具含保留端/观察切面，有界历史按运行时校验不兼容，显式使用 full；"
            "其余物理模型固定 bounded"
        ),
        "bindings": {
            cid: {"delay_id": run.channels[cid].delay_id}
            for cid in sorted(run.channels)
        },
        "renamed": {
            cid: {"delay_id": renamed_run.channels[cid].delay_id}
            for cid in sorted(renamed_run.channels)
        },
        "session": {
            **trace["delivered"],
            "applied_controls": trace["applied_controls"],
            "content_sha256": trace["content_sha256"],
        },
        "note": "探测器与延时由物理拓扑解析，改名后仍可绑定；无反馈配置报告为开环",
    }


def _setting_tail(session: Any) -> dict[str, Any]:
    eng_state = session.engineering_state
    progress_pending = {}
    for cid, progress in sorted(eng_state.progress.items()):
        progress_pending[cid] = [
            {
                "record_id": entry.get("record_id"),
                "slot": entry.get("slot"),
                "measured_s": entry.get("measured_s"),
                "available_s": entry.get("available_s"),
                "value": entry.get("value"),
                "quantized": entry.get("quantized"),
                "saturated": entry.get("saturated"),
            }
            for entry in progress.pending
        ]
    primary_pending = [
        {
            "id": entry.get("id"),
            "slot": entry.get("slot"),
            "available_s": entry.get("available_s"),
            "value": entry.get("value"),
        }
        for entry in eng_state.state.pending_delivery
    ]
    pending_windows = [
        {
            "event_id": item.get("event_id"),
            "channel": item.get("channel"),
            "slot": item.get("slot"),
            "window_name": item.get("window_name"),
            "valid": item.get("valid"),
            "value": item.get("value"),
            "available_s": item.get("available_s"),
        }
        for item in eng_state.pending_windows
    ]
    return {
        "progress_pending": progress_pending,
        "pending_delivery_primary": primary_pending,
        "pending_windows": pending_windows,
    }


def _run_xingqi_session(
    run: Any, *, slots: int, resume_slot: int | None = None
) -> dict[str, Any]:
    session = open_session(run)
    last_index = len(run.prepared.setting_runs) - 1
    per_setting: dict[str, Any] = {}
    counts: dict[str, int] = defaultdict(int)
    current: str | None = None
    slot_times: list[float] = []
    digest = hashlib.sha256()
    started = time.perf_counter()
    resumed = False
    prefix_wall = 0.0
    continue_start: float | None = None
    checkpoint_bytes = 0
    bundle_bytes = 0
    encode_s = 0.0
    decode_s = 0.0
    commit_s = 0.0
    recovery_s = 0.0
    db_delta: dict[str, Any] | None = None
    restored_at: int | None = None
    tmp_dir: Path | None = None
    store: ExperimentStore | None = None
    try:
        if resume_slot is not None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="cvsim-p8-bench-xingqi-"))
            store = ExperimentStore(tmp_dir / "xingqi.db")
            store.create_experiment("xq", run, engineering_run=run)
        while True:
            if session.settled and (current is None or current == session.setting_name):
                if current is not None:
                    per_setting[current] = {
                        "deliveries": {key: int(value) for key, value in counts.items()},
                        "tail_pending": _setting_tail(session),
                        "completed_slots": int(session.completed_slots),
                    }
                if session.setting_index == last_index:
                    transition = finish_session(session, "completed")
                    session = transition.session
                    break
                t0 = time.perf_counter()
                transition = advance(session, unit="slot")
                slot_times.append(time.perf_counter() - t0)
                session = transition.session
                current = session.setting_name
                counts = defaultdict(int)
                add_eng_counts(counts, transition)
                digest.update(_xingqi_transition_digest(transition))
                continue
            if resume_slot is not None and not resumed and current == "x":  # noqa: SIM102
                if session.completed_slots == int(resume_slot) and not session.settled:
                    prefix_wall = time.perf_counter() - started
                    paused = pause_session(session)
                    session = paused.session
                    assert store is not None and tmp_dir is not None
                    t0 = time.perf_counter()
                    bundle = encode_engineering_session_checkpoint(session)
                    encode_s = time.perf_counter() - t0
                    checkpoint_bytes = sum(
                        len(value) for value in bundle.arrays.values()
                    ) + len(
                        json.dumps(dict(bundle.meta), default=str).encode("utf-8")
                    )
                    bundle_bytes = len(bundle.to_bytes())
                    t0 = time.perf_counter()
                    decoded = decode_engineering_session_checkpoint(
                        bundle, session.prepared_effective, run
                    )
                    decode_s = time.perf_counter() - t0
                    assert int(decoded.completed_slots) == int(session.completed_slots)
                    db_path = tmp_dir / "xingqi.db"
                    stats_before = store.stats()
                    file_before = _db_total_bytes(db_path)
                    sidecar_before = _db_sidecar_sizes(db_path)
                    t0 = time.perf_counter()
                    branch = store.get_branch("main", "xq")
                    store.commit(
                        {
                            "experiment_id": "xq",
                            "branch_id": branch["branch_id"],
                            "commit_id": branch["commit_id"],
                            "version": branch["version"],
                        },
                        paused,
                    )
                    commit_s = time.perf_counter() - t0
                    stats_after = store.stats()
                    file_after = _db_total_bytes(db_path)
                    sidecar_after = _db_sidecar_sizes(db_path)
                    db_delta = {
                        "statistics": _stats_delta(stats_before, stats_after),
                        "file_bytes": {
                            "before": int(file_before),
                            "after": int(file_after),
                            "delta": int(file_after - file_before),
                            "components_before": sidecar_before,
                            "components_after": sidecar_after,
                        },
                    }
                    store.close()
                    store = None
                    t0 = time.perf_counter()
                    recovered_store = ExperimentStore(db_path)
                    try:
                        recovered_branch = recovered_store.get_branch("main", "xq")
                        recovered_session = recovered_store.load_committed(
                            recovered_branch["branch_id"], recovered_branch["commit_id"]
                        )
                    finally:
                        recovered_store.close()
                    recovery_s = time.perf_counter() - t0
                    restored_at = int(recovered_session.completed_slots)
                    assert restored_at == int(resume_slot)
                    session = resume_session(recovered_session).session
                    resumed = True
                    continue_start = time.perf_counter()
                    continue
            t0 = time.perf_counter()
            transition = advance(session, unit="slot")
            slot_times.append(time.perf_counter() - t0)
            session = transition.session
            if transition.setting != current:
                current = transition.setting
                counts = defaultdict(int)
            add_eng_counts(counts, transition)
            digest.update(_xingqi_transition_digest(transition))
    finally:
        if store is not None:
            store.close()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    total_wall = time.perf_counter() - started
    continue_wall = (
        time.perf_counter() - continue_start if continue_start is not None else total_wall
    )
    return {
        "feedback_mode": "open_loop",
        "per_setting": per_setting,
        "content_sha256": digest.hexdigest(),
        "slot_timing": _stats(slot_times),
        "timing": _stats([total_wall]),
        "restored_at": restored_at,
        "checkpoint": {
            "single_checkpoint_bytes": int(checkpoint_bytes),
            "checkpoint_bundle_bytes": int(bundle_bytes),
            "encode_s": float(encode_s),
            "decode_s": float(decode_s),
            "commit_s": float(commit_s),
        },
        "recovery_timing": _stats([recovery_s]),
        "continue_timing": _stats([continue_wall]),
        "prefix_wall_s": float(prefix_wall),
        "database_delta": db_delta
        or {
            "statistics": {},
            "file_bytes": {"before": 0, "after": 0, "delta": 0},
        },
    }


def add_eng_counts(counts: dict[str, int], transition: Any) -> None:
    _add_eng_counts(counts, transition)


def _xingqi_transition_digest(transition: Any) -> bytes:
    payload = {
        "setting": transition.setting,
        "slot": transition.slot,
        "records": transition.records,
        "engineering": transition.engineering or {},
    }
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def _xingqi_report(*, slots: int, resume_slot: int) -> dict[str, Any]:
    doc = _load_json(P8 / "four_way_shared_lo.json")
    doc.pop("note", None)
    doc["project"]["run_defaults"]["acquisition_slots"] = int(slots)
    doc["engineering"]["storage"] = dict(FIXED_CONFIG["storage_retention"])
    doc["engineering"]["windows"] = [copy.deepcopy(FULL_WINDOW)]
    settings = _settings(slots, quadratures=("x", "p"))
    run = prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])
    continuous = _run_xingqi_session(run, slots=slots)
    resumed = _run_xingqi_session(run, slots=slots, resume_slot=resume_slot)
    content_matches = continuous["content_sha256"] == resumed["content_sha256"]
    per_setting_match = {
        name: continuous["per_setting"].get(name) == resumed["per_setting"].get(name)
        for name in ("x", "p")
    }
    return {
        "feedback_mode": "open_loop",
        "control_targets": len(run.signal_plan.control_targets)
        if run.signal_plan is not None
        else 0,
        "settings": [item.name for item in run.prepared.setting_runs],
        "slots": int(slots),
        "resume_slot": int(resume_slot),
        "channel_delays": {
            cid: run.channels[cid].delay_id for cid in sorted(run.channels)
        },
        "continuous": continuous,
        "resumed": resumed,
        "content_matches": content_matches,
        "records_match": per_setting_match.get("x", False)
        and per_setting_match.get("p", False),
        "windows_match": per_setting_match.get("x", False)
        and per_setting_match.get("p", False),
        "checkpoint": dict(resumed["checkpoint"]),
        "recovery_timing": resumed["recovery_timing"],
        "database_delta": resumed["database_delta"],
        "repeats": 1,
        "warmup": 0,
        "note": (
            "真实持久 ExperimentStore + ExperimentSession 实际光学采样，"
            "x/p 各 257 槽，槽 129 暂停重启；不使用脚本喂样本；合成参数"
        ),
    }





def _closed_loop_tail_controls(session: Any) -> list[dict[str, Any]]:
    eng_state = getattr(session, "engineering_state", None)
    out: list[dict[str, Any]] = []
    for item in getattr(eng_state, "pending_controls", ()) or ():
        out.append(
            {
                "binding_id": item.get("binding_id"),
                "source_channel": item.get("source_channel"),
                "source_slot": item.get("source_slot"),
                "window_name": item.get("window_name"),
                "value": item.get("value"),
                "target_instance": item.get("target_instance"),
                "target_param": item.get("target_param"),
                "target_slot": item.get("target_slot"),
                "issuance_slot": item.get("issuance_slot"),
                "earliest_effective_s": item.get("earliest_effective_s"),
            }
        )
    return sorted(out, key=lambda item: json.dumps(item, sort_keys=True, default=str))


def _closed_loop_session_signature(session: Any, *, include_phase: bool = True) -> dict[str, Any]:
    eng_state = getattr(session, "engineering_state", None)
    frozen = getattr(eng_state, "frozen_slot_inputs", None)
    process_state = getattr(session.run_state, "process_state", None)
    signature: dict[str, Any] = {
        "setting": str(session.setting_name),
        "setting_index": int(session.setting_index),
        "completed_slots": int(session.completed_slots),
        "slot": int(session.run_state.slot),
        "event_index": int(session.run_state.event_index),
        "slot_open": bool(session.run_state.slot_open),
        "process_cached_slot": (
            int(process_state.cached_slot) if process_state is not None else None
        ),
        "process_values": (
            {
                str(key): float(value)
                for key, value in sorted(dict(process_state.cached_values).items())
            }
            if process_state is not None
            else {}
        ),
        "frozen_slot": None if not isinstance(frozen, dict) else frozen.get("slot"),
        "frozen_lo_phases": (
            {
                str(key): float(value)
                for key, value in sorted(dict(frozen.get("lo_phases", {}) or {}).items())
            }
            if isinstance(frozen, dict)
            else {}
        ),
        "frozen_phase_increments": (
            {
                str(key): float(value)
                for key, value in sorted(
                    dict(frozen.get("phase_increments", {}) or {}).items()
                )
            }
            if isinstance(frozen, dict)
            else {}
        ),
        "pending_controls": _closed_loop_tail_controls(session),
        "pending_windows": sorted(
            (
                {
                    "channel": item.get("channel"),
                    "slot": item.get("slot"),
                    "window_name": item.get("window_name"),
                    "value": item.get("value"),
                    "available_s": item.get("available_s"),
                }
                for item in (getattr(eng_state, "pending_windows", ()) or ())
            ),
            key=lambda item: json.dumps(item, sort_keys=True, default=str),
        ),
    }
    if include_phase:
        signature["phase"] = str(session.phase)
    return signature


def _run_xingqi_closed_loop_session(
    run: Any, *, slots: int, resume_slot: int | None = None
) -> dict[str, Any]:
    """Run the four-way closed-loop network with real controls and restart."""

    session = open_session(run)
    last_index = len(run.prepared.setting_runs) - 1
    per_setting: dict[str, Any] = {}
    counts: dict[str, int] = defaultdict(int)
    control_counts: dict[str, int] = defaultdict(int)
    current: str | None = None
    slot_times: list[float] = []
    digest = hashlib.sha256()
    started = time.perf_counter()
    resumed = False
    prefix_wall = 0.0
    continue_start: float | None = None
    checkpoint_bytes = 0
    bundle_bytes = 0
    encode_s = 0.0
    decode_s = 0.0
    commit_s = 0.0
    recovery_s = 0.0
    db_delta: dict[str, Any] | None = None
    db_total_delta: dict[str, Any] | None = None
    restored_at: int | None = None
    recovery_state: dict[str, Any] = {}
    final_finish_transition: Any = None
    tmp_dir: Path | None = None
    store: ExperimentStore | None = None

    def add_transition(transition: Any) -> None:
        add_eng_counts(counts, transition)
        eng = transition.engineering or {}
        for entry in eng.get("window_controls", []) or []:
            kind = str(entry.get("kind") or "unknown")
            control_counts[kind] += 1
            control_counts["total"] += 1
        digest.update(_xingqi_transition_digest(transition))

    try:
        if resume_slot is not None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="cvsim-p8-bench-xingqi-closed-"))
            store = ExperimentStore(tmp_dir / "xingqi-closed.db")
            store.create_experiment("xq", run, engineering_run=run)
            initial_stats = store.stats()
            db_path = tmp_dir / "xingqi-closed.db"
            initial_file_bytes = _db_total_bytes(db_path)
        while True:
            if session.settled and (current is None or current == session.setting_name):
                if current is not None:
                    per_setting[current] = {
                        "deliveries": {key: int(value) for key, value in counts.items()},
                        "controls": {key: int(value) for key, value in control_counts.items()},
                        "tail_pending": _setting_tail(session),
                        "tail_controls": _closed_loop_tail_controls(session),
                        "completed_slots": int(session.completed_slots),
                    }
                if session.setting_index == last_index:
                    transition = finish_session(session, "completed")
                    final_finish_transition = transition
                    session = transition.session
                    if store is not None and not resumed:
                        # Only reachable when resume_slot is None; commit the
                        # completed state for a complete database delta.
                        branch = store.get_branch("main", "xq")
                        store.commit(
                            {
                                "experiment_id": "xq",
                                "branch_id": branch["branch_id"],
                                "commit_id": branch["commit_id"],
                                "version": branch["version"],
                            },
                            transition,
                        )
                    break
                t0 = time.perf_counter()
                transition = advance(session, unit="slot")
                slot_times.append(time.perf_counter() - t0)
                session = transition.session
                current = session.setting_name
                counts = defaultdict(int)
                control_counts = defaultdict(int)
                add_transition(transition)
                continue
            if (
                resume_slot is not None
                and not resumed
                and current == "x"
                and session.completed_slots == int(resume_slot)
                and not session.settled
            ):
                prefix_wall = time.perf_counter() - started
                paused = pause_session(session)
                session = paused.session
                paused_signature = _closed_loop_session_signature(
                    session, include_phase=False
                )
                assert store is not None and tmp_dir is not None
                t0 = time.perf_counter()
                bundle = encode_engineering_session_checkpoint(session)
                encode_s = time.perf_counter() - t0
                checkpoint_bytes = sum(
                    len(value) for value in bundle.arrays.values()
                ) + len(
                    json.dumps(dict(bundle.meta), default=str).encode("utf-8")
                )
                bundle_bytes = len(bundle.to_bytes())
                t0 = time.perf_counter()
                decoded = decode_engineering_session_checkpoint(
                    bundle, session.prepared_effective, run
                )
                decode_s = time.perf_counter() - t0
                assert int(decoded.completed_slots) == int(session.completed_slots)
                decoded_signature = _closed_loop_session_signature(
                    decoded, include_phase=False
                )
                recovery_state["decoded_matches_paused"] = (
                    decoded_signature == paused_signature
                )
                stats_before = store.stats()
                file_before = _db_total_bytes(db_path)
                sidecar_before = _db_sidecar_sizes(db_path)
                t0 = time.perf_counter()
                branch = store.get_branch("main", "xq")
                store.commit(
                    {
                        "experiment_id": "xq",
                        "branch_id": branch["branch_id"],
                        "commit_id": branch["commit_id"],
                        "version": branch["version"],
                    },
                    paused,
                )
                commit_s = time.perf_counter() - t0
                stats_after = store.stats()
                file_after = _db_total_bytes(db_path)
                sidecar_after = _db_sidecar_sizes(db_path)
                db_delta = {
                    "statistics": _stats_delta(stats_before, stats_after),
                    "file_bytes": {
                        "before": int(file_before),
                        "after": int(file_after),
                        "delta": int(file_after - file_before),
                        "components_before": sidecar_before,
                        "components_after": sidecar_after,
                    },
                }
                store.close()
                store = None
                t0 = time.perf_counter()
                recovered_store = ExperimentStore(db_path)
                try:
                    recovered_branch = recovered_store.get_branch("main", "xq")
                    recovered_session = recovered_store.load_committed(
                        recovered_branch["branch_id"],
                        recovered_branch["commit_id"],
                    )
                except Exception:
                    recovered_store.close()
                    raise
                recovery_s = time.perf_counter() - t0
                store = recovered_store
                restored_at = int(recovered_session.completed_slots)
                assert restored_at == int(resume_slot)
                loaded_signature = _closed_loop_session_signature(
                    recovered_session, include_phase=False
                )
                recovery_state["loaded_matches_paused"] = (
                    loaded_signature == paused_signature
                )
                recovery_state["loaded_phase"] = str(recovered_session.phase)
                session = resume_session(recovered_session).session
                resumed_signature = _closed_loop_session_signature(
                    session, include_phase=False
                )
                recovery_state["resumed_matches_paused"] = (
                    resumed_signature == paused_signature
                )
                recovery_state["resumed_phase"] = str(session.phase)
                resumed = True
                continue_start = time.perf_counter()
                continue
            t0 = time.perf_counter()
            transition = advance(session, unit="slot")
            slot_times.append(time.perf_counter() - t0)
            session = transition.session
            if transition.setting != current:
                current = transition.setting
                counts = defaultdict(int)
                control_counts = defaultdict(int)
            add_transition(transition)
        total_wall = time.perf_counter() - started
        continue_wall = (
            time.perf_counter() - continue_start
            if continue_start is not None
            else total_wall
        )
        if store is not None and resume_slot is not None:
            # Persist the completed run and measure the whole-run DB growth
            # relative to the initial experiment creation.
            branch = store.get_branch("main", "xq")
            if final_finish_transition is not None:
                store.commit(
                    {
                        "experiment_id": "xq",
                        "branch_id": branch["branch_id"],
                        "commit_id": branch["commit_id"],
                        "version": branch["version"],
                    },
                    final_finish_transition,
                )
            final_stats = store.stats()
            final_file_bytes = _db_total_bytes(db_path)
            db_total_delta = {
                "statistics": _stats_delta(initial_stats, final_stats),
                "file_bytes": {
                    "before": int(initial_file_bytes),
                    "after": int(final_file_bytes),
                    "delta": int(final_file_bytes - initial_file_bytes),
                },
                "resumed_at_slot": restored_at,
            }
    finally:
        if store is not None:
            store.close()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # For a resumed run, report whole-run statistics alongside checkpoint
    # diagnostics. The caller compares content digests/control counts.
    return {
        "feedback_mode": "closed_loop",
        "per_setting": per_setting,
        "content_sha256": digest.hexdigest(),
        "slot_timing": _stats(slot_times),
        "timing": _stats([total_wall]),
        "restored_at": restored_at,
        "recovery_differences": recovery_state,
        "checkpoint": {
            "single_checkpoint_bytes": int(checkpoint_bytes),
            "checkpoint_bundle_bytes": int(bundle_bytes),
            "encode_s": float(encode_s),
            "decode_s": float(decode_s),
            "commit_s": float(commit_s),
        },
        "recovery_timing": _stats([recovery_s]),
        "continue_timing": _stats([continue_wall]),
        "prefix_wall_s": float(prefix_wall),
        "checkpoint_database_delta": db_delta
        or {
            "statistics": {},
            "file_bytes": {"before": 0, "after": 0, "delta": 0},
        },
        "database_total_delta": db_total_delta
        or {
            "statistics": {},
            "file_bytes": {"before": 0, "after": 0, "delta": 0},
        },
    }


def _p83_four_way_closed_loop_report(
    *, slots: int = 257, resume_slot: int = 129
) -> dict[str, Any]:
    from tests.p83_four_way import (
        four_way_feedback_doc,
        four_way_settings,
        shared_lo_processes,
    )

    procs = shared_lo_processes()
    doc = four_way_feedback_doc(
        slots=slots,
        gain=2.0,
        offset=0.0,
        driver_delay_s=50e-9,
        quadratures=("x", "p"),
    )
    settings = four_way_settings(slots=slots, quadratures=("x", "p"))
    # P8.1 long baseline runs without pre_measure slice retention; keep the
    # same observation/resource policy while retaining full causal history.
    settings["observe"] = []
    settings["budget_bytes"] = 512 * 1024 * 1024
    run = prepare_engineering_run(
        doc, settings, start={"processes": copy.deepcopy(procs)}
    )
    peak_before = _peak_working_set_bytes()
    started = time.perf_counter()
    continuous = _run_xingqi_closed_loop_session(run, slots=slots)
    resumed = _run_xingqi_closed_loop_session(
        run, slots=slots, resume_slot=resume_slot
    )
    total_wall = time.perf_counter() - started
    peak_after = _peak_working_set_bytes()
    per_setting_equal = {
        setting: {
            "deliveries": continuous["per_setting"].get(setting, {}).get("deliveries")
            == resumed["per_setting"].get(setting, {}).get("deliveries"),
            "controls": continuous["per_setting"].get(setting, {}).get("controls")
            == resumed["per_setting"].get(setting, {}).get("controls"),
            "tail_pending": continuous["per_setting"].get(setting, {}).get("tail_pending")
            == resumed["per_setting"].get(setting, {}).get("tail_pending"),
            "tail_controls": continuous["per_setting"].get(setting, {}).get("tail_controls")
            == resumed["per_setting"].get(setting, {}).get("tail_controls"),
        }
        for setting in ("x", "p")
    }
    continuous_controls = {
        setting: continuous["per_setting"].get(setting, {}).get("controls", {})
        for setting in ("x", "p")
    }
    total_applied = sum(
        int(continuous_controls[setting].get("window_control_applied", 0))
        for setting in ("x", "p")
    )
    total_scheduled = sum(
        int(continuous_controls[setting].get("window_control_scheduled", 0))
        for setting in ("x", "p")
    )
    return {
        "format": "cvsim_p8_3_four_way_closed_loop_v1",
        "note": (
            "合成参数，仅用于软件验证；四路共享本振两级分束树、"
            "HD_A 窗口驱动 pm_fb.theta、共享 AR(1)+四路独立过程；"
            "x/p 各 257 槽，槽 129 暂停重启；不替代短例独立严格对照"
        ),
        "feedback_mode": "closed_loop",
        "fixture": "tests/fixtures/p8/four_way_shared_lo.json -> v2 copy",
        "settings": [item.name for item in run.prepared.setting_runs],
        "slots": int(slots),
        "resume_slot": int(resume_slot),
        "seed": 0,
        "repeat": 0,
        "gain": 2.0,
        "driver_delay_s": 50e-9,
        "observe": [],
        "budget_bytes": int(settings["budget_bytes"]),
        "control_targets": len(run.signal_plan.control_targets)
        if run.signal_plan is not None
        else 0,
        "actual_controls": {
            "scheduled": int(total_scheduled),
            "applied": int(total_applied),
            "per_setting": continuous_controls,
        },
        "continuous": continuous,
        "resumed": resumed,
        "content_matches": continuous["content_sha256"] == resumed["content_sha256"],
        "records_match": all(
            per_setting_equal[setting]["deliveries"] for setting in ("x", "p")
        ),
        "controls_match": all(
            per_setting_equal[setting]["controls"] for setting in ("x", "p")
        ),
        "windows_match": all(
            per_setting_equal[setting]["tail_pending"] for setting in ("x", "p")
        ),
        "tail_controls_match": all(
            per_setting_equal[setting]["tail_controls"] for setting in ("x", "p")
        ),
        "per_setting_equal": per_setting_equal,
        "recovery_differences": resumed["recovery_differences"],
        "peak_working_set_before_bytes": (peak_before or {}).get("working_set_bytes"),
        "peak_working_set_bytes": (peak_after or {}).get("peak_working_set_bytes"),
        "peak_pagefile_bytes": (peak_after or {}).get("peak_pagefile_bytes"),
        "peak_measurement": _in_process_peak_label(peak_after),
        "wall_seconds": float(total_wall),
        "repeats": 1,
        "warmup": 0,
    }


# Linux /proc/<pid>/status reports VmHWM/VmRSS in kB, i.e. KiB (1024 bytes).
_PROC_STATUS_KIB_BYTES = 1024
_PROC_STATUS_PATH = Path("/proc/self/status")


def _parse_proc_status_memory(text: str) -> dict[str, int] | None:
    """Parse Linux /proc/<pid>/status memory counters into bytes.

    Only VmHWM (peak resident set) and VmRSS (current resident set) are
    extracted.  VmPeak/VmSize count virtual address space, not resident or
    pagefile/commit usage, so they are ignored.  ``peak_pagefile_bytes`` is
    intentionally absent on Linux: there is no directly measured equivalent
    here, and an unmeasured field must not be fabricated.  Returns ``None``
    when VmHWM is missing or malformed.
    """
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, raw = line.partition(":")
        if not sep or key not in ("VmHWM", "VmRSS"):
            continue
        parts = raw.split()
        if len(parts) < 2 or parts[1] != "kB":
            continue
        try:
            kib = int(parts[0])
        except ValueError:
            continue
        if kib < 0:
            continue
        values[key] = kib * _PROC_STATUS_KIB_BYTES
    if "VmHWM" not in values:
        return None
    out = {"peak_working_set_bytes": values["VmHWM"]}
    if "VmRSS" in values:
        out["working_set_bytes"] = values["VmRSS"]
    return out


def _read_proc_status_memory(path: Path) -> dict[str, int] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _parse_proc_status_memory(text)


def _in_process_peak_label(measurement: dict[str, int] | None) -> str:
    if measurement is None:
        return "unavailable"
    if sys.platform == "win32":
        return "process_high_water_in_process"
    if sys.platform.startswith("linux"):
        return "process_high_water_proc_status"
    return "process_high_water_in_process"


def _isolated_peak_label() -> str:
    if sys.platform == "win32":
        return "isolated_subprocess_psapi"
    if sys.platform.startswith("linux"):
        return "isolated_subprocess_proc_status"
    return "unavailable"


def _isolated_peak_result(payload: dict[str, Any]) -> tuple[int | None, str]:
    """Map an isolated child payload to (bytes, label) without fabricating data."""
    peak = payload.get("peak_working_set_bytes")
    if isinstance(peak, bool) or not isinstance(peak, int) or peak <= 0:
        return None, "unavailable"
    return int(peak), _isolated_peak_label()


def _peak_working_set_bytes() -> dict[str, int] | None:
    if sys.platform.startswith("linux"):
        return _read_proc_status_memory(_PROC_STATUS_PATH)
    if sys.platform != "win32":
        return None

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
        ctypes.c_uint32,
    ]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    ok = psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    )
    if not ok:
        raise OSError("GetProcessMemoryInfo failed")
    return {
        "peak_working_set_bytes": int(counters.PeakWorkingSetSize),
        "working_set_bytes": int(counters.WorkingSetSize),
        "peak_pagefile_bytes": int(counters.PeakPagefileUsage),
    }


def _run_named_case(
    name: str, *, smoke: bool, repeats: int, warmup: int
) -> dict[str, Any]:
    if name.startswith("loop_"):
        slots = int(name.rsplit("_", 1)[1])
        return _bench_closed_loop_case(
            "two_path_loop",
            slots=slots,
            repeats=repeats,
            warmup=warmup,
            p7_builder=lambda: _loop_p7_parts(_loop_v2_doc(slots=slots)),
            v2_doc_builder=lambda *, bind_phase=True, slots=slots: _loop_v2_doc(
                slots=slots, bind_phase=bind_phase
            ),
            detector="hd",
            target="pm.theta",
        )
    if name == "two_branch":
        slots = 4 if smoke else 8
        case = _bench_closed_loop_case(
            "two_branch",
            slots=slots,
            repeats=repeats,
            warmup=warmup,
            p7_builder=lambda: _two_branch_p7_parts(_two_branch_v2_doc(slots=slots)),
            v2_doc_builder=lambda *, bind_phase=True, slots=slots: _two_branch_v2_doc(
                slots=slots, bind_phase=bind_phase
            ),
            detector="hd1",
            target="pm1.theta",
        )
        case["system_reconciliation"] = _reconciliation_report(slots=min(6, slots))
        return case
    if name == "six_path":
        return _six_path_report()
    if name == "xingqi":
        slots = 4 if smoke else 257
        resume_slot = 2 if smoke else 129
        return _xingqi_report(slots=slots, resume_slot=resume_slot)
    raise ValueError(f"unknown isolated case {name!r}")


def _case_names(*, smoke: bool) -> list[str]:
    names = ["loop_8"] if smoke else ["loop_8", "loop_32", "loop_128"]
    names.extend(["two_branch", "six_path", "xingqi"])
    return names


def _isolated_case(name: str, *, smoke: bool, repeats: int, warmup: int) -> None:
    before = _peak_working_set_bytes()
    result = _run_named_case(name, smoke=smoke, repeats=repeats, warmup=warmup)
    after = _peak_working_set_bytes()
    payload = {
        "isolated_case": name,
        "platform": sys.platform,
        "peak_working_set_bytes": (after or {}).get("peak_working_set_bytes"),
        "baseline_working_set_before_case_bytes": (before or {}).get(
            "working_set_bytes"
        ),
        "current_working_set_bytes": (after or {}).get("working_set_bytes"),
        "peak_pagefile_bytes": (after or {}).get("peak_pagefile_bytes"),
        "case_result": result,
    }
    # ASCII-escaped so a Windows cp936 pipe still parses as UTF-8 in the parent.
    print(json.dumps(payload, ensure_ascii=True, allow_nan=False))


def _run_isolated(
    names: list[str], *, smoke: bool, repeats: int, warmup: int
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for name in names:
        args = [
            sys.executable,
            "-m",
            "benchmarks.benchmark_tdm_p8",
            "--isolated-case",
            name,
            "--repeats",
            str(repeats),
            "--warmup",
            str(warmup),
        ]
        if smoke:
            args.append("--smoke")
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=ROOT,
            check=False,
        )
        if proc.returncode != 0:
            results[name] = {
                "error": f"child exit {proc.returncode}",
                "stderr": proc.stderr[-2000:],
            }
            continue
        try:
            results[name] = json.loads(proc.stdout)
        except json.JSONDecodeError:
            results[name] = {
                "error": "child did not emit JSON",
                "stdout": proc.stdout[-2000:],
                "stderr": proc.stderr[-2000:],
            }
    return results


def run_all(
    *,
    smoke: bool = False,
    repeats: int = 3,
    warmup: int = 1,
    isolated: bool = True,
) -> dict[str, Any]:
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError("repeats must be an integer >= 1")
    if isinstance(warmup, bool) or not isinstance(warmup, int) or warmup < 0:
        raise ValueError("warmup must be an integer >= 0")
    repeated_names = _case_names(smoke=smoke)
    started = time.perf_counter()
    thread_env = {name: os.environ.get(name) for name in THREAD_VARS}
    fixed_config = {
        **FIXED_CONFIG,
        "thread_env": thread_env,
    }
    report: dict[str, Any] = {
        "format": "cvsim_p8_benchmark_v1",
        "note": (
            "合成参数，仅用于软件验证；时间依赖主机负载与并发，不作为硬门槛；"
            "不同物理模型分别报告耗时，不直接宣称加速"
        ),
        "smoke": bool(smoke),
        "repeats": int(repeats),
        "warmup": int(warmup),
        "timing_clock": "time.perf_counter",
        "fixed_config": fixed_config,
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "numpy": np.__version__,
            "host": platform.node() or "unknown-host",
            "cpu_count": os.cpu_count(),
            "thread_env": thread_env,
            "thread_env_note": (
                "基准启动时在导入 NumPy 前将 OMP/OPENBLAS/MKL/NUMEXPR/VECLIB 线程数"
                "默认固定为 1；各用例串行执行，避免与其他测试或探针争用"
            ),
        },
        "physical_models": dict(PHYSICAL_MODELS),
        "loop_comparisons": [],
        "two_branch_closed_loop": {},
        "six_path_bindings": {},
        "xingqi_four_receivers": {},
        "system_reconciliation": {},
        "isolated_process_peaks": {},
    }
    if isolated and sys.platform in {"win32", "linux"}:
        raw = _run_isolated(
            repeated_names, smoke=smoke, repeats=repeats, warmup=warmup
        )
        for name in repeated_names:
            payload = raw.get(name, {})
            report["isolated_process_peaks"][name] = payload
            result = payload.get("case_result")
            if not isinstance(result, dict):
                report["isolated_process_peaks"][name] = {
                    "error": payload.get("error", "missing case_result"),
                    "stderr": payload.get("stderr", ""),
                }
                continue
            result["peak_working_set_bytes"], result["peak_measurement"] = (
                _isolated_peak_result(payload)
            )
            _place_case(report, name, result)
    else:
        peak_before = _peak_working_set_bytes()
        for name in repeated_names:
            result = _run_named_case(
                name, smoke=smoke, repeats=repeats, warmup=warmup
            )
            peak_after = _peak_working_set_bytes()
            result["peak_working_set_bytes"] = (peak_after or {}).get(
                "peak_working_set_bytes"
            )
            result["peak_measurement"] = _in_process_peak_label(peak_after)
            result["peak_baseline_before_case_bytes"] = (peak_before or {}).get(
                "working_set_bytes"
            )
            _place_case(report, name, result)
        if sys.platform not in {"win32", "linux"}:
            report["isolated_process_peaks"] = {
                "skipped": "process peak working-set measurement is unavailable on this platform",
                "platform": sys.platform,
            }
    report["wall_seconds"] = float(time.perf_counter() - started)
    return report


def _place_case(report: dict[str, Any], name: str, result: dict[str, Any]) -> None:
    if name.startswith("loop_"):
        report["loop_comparisons"].append(result)
    elif name == "two_branch":
        reconciliation = result.pop("system_reconciliation", {})
        report["two_branch_closed_loop"] = result
        report["system_reconciliation"] = reconciliation
    elif name == "six_path":
        report["six_path_bindings"] = result
    elif name == "xingqi":
        report["xingqi_four_receivers"] = result


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--isolated-case", type=str, default=None)
    parser.add_argument("--p83-four-way-closed-loop", action="store_true")
    args = parser.parse_args(argv)
    if args.p83_four_way_closed_loop:
        slots = 4 if args.smoke else 257
        resume_slot = 2 if args.smoke else 129
        report = _p83_four_way_closed_loop_report(
            slots=slots, resume_slot=resume_slot
        )
        out = (
            args.out
            if args.out is not None
            else ROOT / "docs/architecture/cvsim-p8-3-long-closed-loop.json"
        )
        protected = {
            (ROOT / "docs/architecture/cvsim-p2-benchmark-report.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p5-benchmark.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p6-benchmark.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p7-benchmark.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p8-benchmark.json").resolve(),
        }
        if out.resolve() in protected:
            parser.error("--out must not overwrite earlier stage baseline files")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        print(
            json.dumps(
                {
                    "case": "p83_four_way_closed_loop",
                    "slots": slots,
                    "resume_slot": resume_slot,
                    "actual_controls": report["actual_controls"],
                    "content_matches": report["content_matches"],
                    "records_match": report["records_match"],
                    "controls_match": report["controls_match"],
                    "windows_match": report["windows_match"],
                    "tail_controls_match": report["tail_controls_match"],
                    "peak_working_set_bytes": report["peak_working_set_bytes"],
                    "wall_seconds": round(report["wall_seconds"], 3),
                },
                ensure_ascii=True,
            )
        )
        print("wrote", out)
        return
    if args.isolated_case is not None:
        _isolated_case(
            args.isolated_case,
            smoke=bool(args.smoke),
            repeats=int(args.repeats),
            warmup=int(args.warmup),
        )
        return
    if args.repeats < 1 or args.warmup < 0:
        parser.error("--repeats must be >= 1 and --warmup must be >= 0")
    report = run_all(
        smoke=bool(args.smoke),
        repeats=int(args.repeats),
        warmup=int(args.warmup),
        isolated=True,
    )
    for case in report["loop_comparisons"]:
        print(json.dumps({"case": case.get("case")}, ensure_ascii=True))
    print(json.dumps({"case": report["two_branch_closed_loop"].get("case")}, ensure_ascii=True))
    print(json.dumps({"case": "six_path_bindings"}, ensure_ascii=True))
    print(json.dumps({"case": "xingqi_four_receivers"}, ensure_ascii=True))
    if args.out is not None:
        protected = {
            (ROOT / "docs/architecture/cvsim-p2-benchmark-report.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p5-benchmark.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p6-benchmark.json").resolve(),
            (ROOT / "docs/architecture/cvsim-p7-benchmark.json").resolve(),
        }
        if args.out.resolve() in protected:
            parser.error("--out must not overwrite earlier stage baseline files")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        print("wrote", args.out)
    print("wall_seconds:", round(report["wall_seconds"], 2))


if __name__ == "__main__":
    main()
