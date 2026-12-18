from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.benchmark_tdm_p5 import measure_case, storage_lower_bound_bytes
from cvsim.tdm.budget import (
    BudgetError,
    enforce_engineering_budget,
    estimate_engineering_components,
    estimate_snapshot_memory,
    estimate_stream_memory,
)


def test_engineering_budget_separates_history() -> None:
    history = storage_lower_bound_bytes(
        slots=257,
        channels=4,
        samples_per_slot=40,
        axes=1,
        retain_waveforms=False,
        modes=133,
    )
    waveform = storage_lower_bound_bytes(
        slots=257,
        channels=4,
        samples_per_slot=40,
        axes=1,
        retain_waveforms=True,
        modes=133,
    )
    # 4 channels * 257 slots * 40 points = 41120 points, float64 = 328960 B.
    assert history["points"] == waveform["points"] == 41120
    assert waveform["sample_float_bytes"] == 328960
    # Current P4 estimator only knows state/history; waveform retention must be
    # strictly larger and distinguishable before running.
    assert waveform["total_bytes"] > history["total_bytes"]
    assert waveform["total_bytes"] - history["total_bytes"] == waveform["waveform_bytes"]
    assert history["waveform_bytes"] == 0
    # State lower bound: 133 modes dense covariance 4 m^2 * 8 = 32 m^2 bytes.
    assert history["state_bytes"] == 32 * 133 * 133
    assert history["total_bytes"] == history["state_bytes"] + history["history_bytes"]
    with pytest.raises(ValueError):
        storage_lower_bound_bytes(slots=1, channels=0)


def test_measure_case_reports_timings_and_storage() -> None:
    pure = measure_case("two_path", persist=False, capture="history", repeats=1, slots=4)
    assert pure["restored_slot"] == 4
    assert pure["db_bytes"] == 0
    assert pure["advance_s"]["median"] >= 0.0
    assert pure["capture"] == "history" and pure["storage_lower_bound_bytes"] == 0
    wf = measure_case("two_path", persist=False, capture="waveform", repeats=1, slots=4)
    assert wf["storage_lower_bound_bytes"] > pure["storage_lower_bound_bytes"]
    persisted = measure_case("two_path", persist=True, capture="window", repeats=1, slots=4)
    assert persisted["db_bytes"] > 0
    assert persisted["commit_s"]["median"] >= 0.0
    assert persisted["log_bytes"] > 0
    assert persisted["restored_slot"] == 4
    assert persisted["storage_lower_bound_bytes"] > 0
    with pytest.raises(ValueError):
        measure_case("two_path", persist=False, capture="bad")


def test_engineering_stream_budget_columns_and_chunking() -> None:
    # Same T0 dimensions: 4 channels x 257 slots x 40 points = 41120 points.
    full = estimate_engineering_components(
        slots=257,
        channels=4,
        points_per_slot=40,
        retain_waveforms=True,
        mode_bytes=1000,
        cross_moment_bytes=2000,
        container_bytes=3000,
        chunk_slots=257,
    )
    assert full["points"] == 41120
    assert full["single_column_float64_bytes"] == 328960
    # voltage float64 + timestamps float64 + int16 codes + missing flag =
    # 19 B/point plus 40 B block metadata: matches the T0 822400 B column.
    assert full["archive_bytes"] == 822400
    assert full["mode_bytes"] == 1000
    assert full["cross_moment_bytes"] == 2000
    assert full["container_bytes"] == 3000
    assert full["total_bytes"] == (
        full["mode_bytes"]
        + full["cross_moment_bytes"]
        + full["container_bytes"]
        + full["filter_history_bytes"]
        + full["adc_block_bytes"]
        + full["temporary_bytes"]
        + full["archive_bytes"]
        + full["sqlite_log_bytes"]
    )
    chunked = estimate_engineering_components(
        slots=257,
        channels=4,
        points_per_slot=40,
        retain_waveforms=True,
        mode_bytes=1000,
        cross_moment_bytes=2000,
        container_bytes=3000,
        chunk_slots=4,
    )
    assert chunked["adc_block_bytes"] < full["adc_block_bytes"]
    assert chunked["archive_bytes"] == full["archive_bytes"]
    assert chunked["working_points"] == 4 * 4 * 40
    # History-only has no archive column yet keeps the same mode/cross bytes.
    history_only = estimate_engineering_components(
        slots=257,
        channels=4,
        points_per_slot=40,
        retain_waveforms=False,
        mode_bytes=1000,
        cross_moment_bytes=2000,
        container_bytes=3000,
        chunk_slots=257,
    )
    assert history_only["archive_bytes"] == 0
    assert full["total_bytes"] - history_only["total_bytes"] == 822400
    # Insufficient budget refuses before running even after chunking.
    with pytest.raises(BudgetError) as exc:
        enforce_engineering_budget(chunked, chunked["total_bytes"] - 1)
    assert "engineering stream estimate" in str(exc.value)
    assert enforce_engineering_budget(full, full["total_bytes"])["within_budget"] is True


def test_estimate_stream_memory_reports_engineering_extra() -> None:
    from cvsim.lab.network_run import prepare_run
    from cvsim.tdm.network_io import parse_design

    fixture = Path(__file__).resolve().parent / "fixtures" / "p4" / "two_path_v1.json"
    raw = json.loads(fixture.read_text(encoding="utf-8"))
    raw["run_defaults"] = {
        **raw.get("run_defaults", {}),
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 8,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
    }
    prepared = prepare_run(parse_design(raw), None)
    setting = prepared.setting_runs[0]
    base = estimate_stream_memory(setting.plan, setting.config, slots=8)
    extra = estimate_stream_memory(
        setting.plan,
        setting.config,
        slots=8,
        engineering={
            "channels": 1,
            "points_per_slot": 40,
            "retain_waveforms": True,
            "chunk_slots": 1,
        },
    )
    assert "engineering_bytes" not in base
    assert extra["engineering_bytes"] > 0
    assert extra["engineering_breakdown"]["points"] == 8 * 40
    assert (
        extra["estimated_peak_bytes"]
        == sum(base["breakdown_bytes"].values()) + extra["engineering_bytes"]
    )
    assert sum(extra["breakdown_bytes"].values()) == base["estimated_peak_bytes"]
    # Snapshot estimate includes optional engineering state bytes.
    from cvsim.tdm.runtime import initialize

    state = initialize(setting.plan, setting.config)
    snap = estimate_snapshot_memory(state)
    with_eng = estimate_snapshot_memory(state, extra_state_bytes=1024)
    assert with_eng["estimated_peak_bytes"] == snap["estimated_peak_bytes"] + 2048
