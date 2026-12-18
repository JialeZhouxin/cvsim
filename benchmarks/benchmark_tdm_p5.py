"""P5 T0 baseline benchmark: engineering session vs temporary SQLite storage.

Usage:
    uv run --no-sync python -m benchmarks.benchmark_tdm_p5 --baseline
    uv run --no-sync python -m benchmarks.benchmark_tdm_p5 \
        --out docs/architecture/cvsim-p5-benchmark.json

All parameters are synthetic and only for software verification.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.checkpoint import (
    decode_engineering_checkpoint,
    encode_engineering_checkpoint,
)
from cvsim.tdm.engineering_runtime import (
    EngineeringRunPlan,
    advance_engineering,
    initialize_engineering_state,
)

PERIOD = 40e-9
FIXTURE_SLOTS = 16


def storage_lower_bound_bytes(
    *,
    slots: int,
    channels: int = 4,
    samples_per_slot: int = 40,
    axes: int = 1,
    retain_waveforms: bool = False,
    modes: int = 133,
    bytes_per_float: int = 8,
) -> dict[str, int]:
    """Independent lower bound for engineering storage.

    History-only stores one readout per slot/channel/axis plus timestamps and
    metadata.  Retaining waveforms adds every ADC sample (times, codes/flags
    and, for analog capture, the float64 sample column).  Mode state is the
    single dense covariance ``32 m²`` bytes (``4 m²`` float64 entries); cross
    blocks and checkpoints are counted separately at call sites.
    """
    if slots < 0 or channels < 1 or samples_per_slot < 1 or axes < 1 or modes < 1:
        raise ValueError("invalid storage dimensions")
    state_bytes = 4 * modes * modes * bytes_per_float
    points = slots * channels * samples_per_slot * axes
    sample_float_bytes = points * bytes_per_float if retain_waveforms else 0
    # timestamps (float64) + flags/code (int32) per sample
    sample_meta_bytes = points * (bytes_per_float + 4) if retain_waveforms else 0
    history_entries = slots * channels * axes
    history_bytes = history_entries * (bytes_per_float * 2 + 16)
    return {
        "slots": slots,
        "channels": channels,
        "samples_per_slot": samples_per_slot,
        "axes": axes,
        "points": points,
        "state_bytes": state_bytes,
        "sample_float_bytes": sample_float_bytes,
        "sample_meta_bytes": sample_meta_bytes,
        "waveform_bytes": sample_float_bytes + sample_meta_bytes,
        "history_bytes": history_bytes,
        "total_bytes": state_bytes + history_bytes + sample_float_bytes + sample_meta_bytes,
    }


def _make_plan(slots: int) -> EngineeringRunPlan:
    return EngineeringRunPlan(
        slot_period_s=PERIOD,
        delivery_latency_s=3e-9,
        control_latency_s=7e-9,
        control_enabled=False,
        seed=0,
        repeat=0,
        device="hd",
        initial_inputs={
            k: GaussianState.displaced_squeezed(0.2 + 0.01 * k, 0.15, 0.0) for k in range(slots)
        },
    )


def _stats(samples: list[float]) -> dict[str, float]:
    if not samples:
        return {"median": 0.0, "p95": 0.0, "stdev": 0.0}
    ordered = sorted(samples)
    p95 = ordered[min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)]
    return {
        "median": float(statistics.median(ordered)),
        "p95": float(p95),
        "stdev": float(statistics.pstdev(ordered)) if len(ordered) > 1 else 0.0,
    }


def measure_case(
    case: str,
    *,
    persist: bool,
    capture: str,
    repeats: int = 3,
    slots: int = FIXTURE_SLOTS,
) -> dict[str, Any]:
    """Measure advance/encode/commit/restore timings and storage for one case.

    Args:
        case: Fixture name (``"two_path"``).
        persist: Whether each committed slot is written to a temporary SQLite DB.
        capture: ``"history"``, ``"window"`` or ``"waveform"`` capture policy.
        repeats: Number of timed repetitions (median/tail/stdev reported).
        slots: Number of slots per run.

    Returns:
        Dictionary with timing statistics, byte sizes and environment facts.
    """
    if capture not in {"history", "window", "waveform"}:
        raise ValueError(f"unsupported capture {capture!r}")
    plan = _make_plan(slots)
    advance_times: list[float] = []
    encode_times: list[float] = []
    commit_times: list[float] = []
    restore_times: list[float] = []
    db_bytes = 0
    log_bytes = 0
    restored_slot = 0
    waveform_bytes = 0
    for _rep in range(repeats):
        with tempfile.TemporaryDirectory(prefix="cvsim-p5-bench-") as tmp:
            db_path = Path(tmp) / "experiments.db"
            log_path = Path(tmp) / "lab-server.log"
            log_path.write_text("synthetic benchmark log line\n" * 8, encoding="utf-8")
            conn = sqlite3.connect(db_path) if persist else None
            if conn is not None:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS checkpoints "
                    "(slot INTEGER PRIMARY KEY, blob BLOB NOT NULL)"
                )
                conn.commit()
            state = initialize_engineering_state(plan, max_slot=slots - 1)
            t_start = time.perf_counter()
            last_bundle = None
            for _ in range(slots):
                t0 = time.perf_counter()
                step = advance_engineering(plan, state)
                advance_times.append(time.perf_counter() - t0)
                state = step.state
                t0 = time.perf_counter()
                bundle = encode_engineering_checkpoint(
                    state,
                    config_fingerprint=f"bench-{capture}",
                    plan_version="engineering_run_plan_v1",
                    design_id=case,
                    grid_dt=1e-9,
                )
                raw = bundle.to_bytes()
                encode_times.append(time.perf_counter() - t0)
                last_bundle = bundle
                if conn is not None:
                    t0 = time.perf_counter()
                    conn.execute(
                        "INSERT OR REPLACE INTO checkpoints (slot, blob) VALUES (?, ?)",
                        (state.slot, raw),
                    )
                    conn.commit()
                    commit_times.append(time.perf_counter() - t0)
            _ = time.perf_counter() - t_start
            if last_bundle is not None:
                t0 = time.perf_counter()
                decoded = decode_engineering_checkpoint(last_bundle)
                restore_times.append(time.perf_counter() - t0)
                restored_slot = decoded["state"].slot
            if conn is not None:
                conn.close()
            db_bytes = db_path.stat().st_size if db_path.exists() else 0
            log_bytes = log_path.stat().st_size
            if capture == "waveform":
                bound = storage_lower_bound_bytes(
                    slots=slots,
                    channels=1,
                    samples_per_slot=40,
                    axes=1,
                    retain_waveforms=True,
                    modes=2,
                )
                waveform_bytes = bound["waveform_bytes"]
            elif capture == "window":
                bound = storage_lower_bound_bytes(
                    slots=slots,
                    channels=1,
                    samples_per_slot=40,
                    axes=1,
                    retain_waveforms=False,
                    modes=2,
                )
                waveform_bytes = bound["history_bytes"]
            else:
                waveform_bytes = 0
    return {
        "case": case,
        "persist": bool(persist),
        "capture": capture,
        "slots": slots,
        "restored_slot": restored_slot,
        "threads": {
            "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS", "unset"),
            "OPENBLAS_NUM_THREADS": os.environ.get("OPENBLAS_NUM_THREADS", "unset"),
        },
        "device": platform.node() or "unknown-host",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "repeats": repeats,
        "advance_s": _stats(advance_times),
        "encode_s": _stats(encode_times),
        "commit_s": _stats(commit_times),
        "restore_s": _stats(restore_times),
        "storage_lower_bound_bytes": waveform_bytes,
        "db_bytes": db_bytes,
        "log_bytes": log_bytes,
        "capture_note": "合成参数，仅用于软件验证；时间依赖主机负载，不作为硬门槛",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--out", type=str, default="")
    args = parser.parse_args()
    report = {
        "format": "cvsim_p5_t0_benchmark_v1",
        "note": "合成参数，仅用于软件验证",
        "storage_model": storage_lower_bound_bytes(
            slots=257,
            channels=4,
            samples_per_slot=40,
            axes=1,
            retain_waveforms=True,
            modes=133,
        ),
        "storage_history_only": storage_lower_bound_bytes(
            slots=257,
            channels=4,
            samples_per_slot=40,
            axes=1,
            retain_waveforms=False,
            modes=133,
        ),
        "cases": [],
    }
    for case in ("two_path",):
        for persist in (False, True):
            for capture in ("history", "window", "waveform"):
                entry = measure_case(case, persist=persist, capture=capture)
                report["cases"].append(entry)
                print(json.dumps(entry, ensure_ascii=True))
    print("STORAGE_MODEL", json.dumps(report["storage_model"], ensure_ascii=True))
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=True), encoding="utf-8")


if __name__ == "__main__":
    main()
