"""P8 E2: benchmark script smoke contract and report fields."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_linux_proc_status_memory_units_and_unavailable_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchmarks import benchmark_tdm_p8 as bench

    sample = (
        "Name:\tpython\n"
        "VmPeak:\t  999999 kB\n"
        "VmSize:\t  888888 kB\n"
        "VmHWM:\t  204800 kB\n"
        "VmRSS:\t  102400 kB\n"
        "Threads:\t1\n"
    )
    parsed = bench._parse_proc_status_memory(sample)
    assert parsed == {
        "peak_working_set_bytes": 204800 * 1024,
        "working_set_bytes": 102400 * 1024,
    }
    # Passing KiB through as bytes would yield 204800 and must fail here.
    assert parsed["peak_working_set_bytes"] != 204800
    # Linux measurements must not fabricate a Windows pagefile/commit peak.
    assert "peak_pagefile_bytes" not in parsed
    for text in (
        "",
        "VmRSS: 102400 kB\n",
        "VmHWM: 204800 MB\n",
        "VmHWM: nope kB\n",
        "VmHWM: -1 kB\n",
    ):
        assert bench._parse_proc_status_memory(text) is None
    missing = tmp_path / "no-such-status"
    empty = tmp_path / "empty-status"
    empty.write_text("", encoding="utf-8")
    assert bench._read_proc_status_memory(missing) is None
    assert bench._read_proc_status_memory(empty) is None
    if sys.platform.startswith("linux"):
        monkeypatch.setattr(bench, "_PROC_STATUS_PATH", missing)
        assert bench._peak_working_set_bytes() is None


def test_peak_working_set_is_real_process_measurement() -> None:
    from benchmarks import benchmark_tdm_p8 as bench

    measurement = bench._peak_working_set_bytes()
    assert isinstance(measurement, dict)
    peak = measurement["peak_working_set_bytes"]
    current = measurement["working_set_bytes"]
    assert isinstance(peak, int) and peak > 0
    assert isinstance(current, int) and current > 0
    assert peak >= current
    if sys.platform.startswith("linux"):
        import resource

        # ru_maxrss is KiB on Linux; cross-check scale against VmHWM bytes.
        other_peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
        assert 0.5 <= peak / other_peak <= 2.0
        pages = int(Path("/proc/self/statm").read_text(encoding="utf-8").split()[1])
        other_current = pages * os.sysconf("SC_PAGE_SIZE")
        assert current == pytest.approx(other_current, rel=0.2)
        assert peak >= 1024 * 1024  # bytes scale, not KiB
        assert "peak_pagefile_bytes" not in measurement
    elif sys.platform == "win32":
        assert measurement["peak_pagefile_bytes"] > 0


@pytest.mark.parametrize(
    ("platform_name", "expected_label"),
    (
        ("win32", "isolated_subprocess_psapi"),
        ("linux", "isolated_subprocess_proc_status"),
    ),
)
def test_isolated_report_marks_unavailable_peak(
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    expected_label: str,
) -> None:
    from benchmarks import benchmark_tdm_p8 as bench

    payloads = {
        "loop_8": {
            "isolated_case": "loop_8",
            "peak_working_set_bytes": 123456789,
            "case_result": {"case": "loop_two_path_8", "model": "two_path_loop"},
        },
        "two_branch": {
            "isolated_case": "two_branch",
            "peak_working_set_bytes": None,
            "case_result": {"case": "two_branch_4", "model": "two_branch"},
        },
        "six_path": {
            "isolated_case": "six_path",
            "case_result": {"feedback_mode": "open_loop"},
        },
        "xingqi": {
            "isolated_case": "xingqi",
            "peak_working_set_bytes": 987654321,
            "case_result": {"feedback_mode": "open_loop"},
        },
    }

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        name = args[args.index("--isolated-case") + 1]
        return subprocess.CompletedProcess(args, 0, json.dumps(payloads[name]), "")

    monkeypatch.setattr(bench.subprocess, "run", fake_run)
    monkeypatch.setattr(bench.sys, "platform", platform_name)
    report = bench.run_all(smoke=True, isolated=True, repeats=1, warmup=0)

    loop = report["loop_comparisons"][0]
    assert loop["peak_working_set_bytes"] == 123456789
    assert loop["peak_measurement"] == expected_label
    branch = report["two_branch_closed_loop"]
    assert "peak_working_set_bytes" in branch
    assert branch["peak_working_set_bytes"] is None
    assert branch["peak_measurement"] == "unavailable"
    six = report["six_path_bindings"]
    assert "peak_working_set_bytes" in six
    assert six["peak_working_set_bytes"] is None
    assert six["peak_measurement"] == "unavailable"
    xingqi = report["xingqi_four_receivers"]
    assert xingqi["peak_working_set_bytes"] == 987654321
    assert xingqi["peak_measurement"] == expected_label


def test_benchmark_p8_smoke_report_and_metrics() -> None:
    from benchmarks import benchmark_tdm_p8 as bench

    report = bench.run_all(smoke=True, isolated=False, repeats=1, warmup=0)
    assert report["format"] == "cvsim_p8_benchmark_v1"
    assert report["smoke"] is True
    fixed = report["fixed_config"]
    assert fixed["seed"] == 0 and fixed["repeat"] == 0
    assert fixed["gate_impl"] == "local" and fixed["check_policy"] == "slot"
    assert fixed["settings_history"] == "bounded"
    assert fixed["storage_retention"] == {
        "retain_waveforms": True,
        "history": "windowed",
    }
    assert fixed["thread_env"] == {
        "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS"),
        "OPENBLAS_NUM_THREADS": os.environ.get("OPENBLAS_NUM_THREADS"),
        "MKL_NUM_THREADS": os.environ.get("MKL_NUM_THREADS"),
        "NUMEXPR_NUM_THREADS": os.environ.get("NUMEXPR_NUM_THREADS"),
        "VECLIB_MAXIMUM_THREADS": os.environ.get("VECLIB_MAXIMUM_THREADS"),
    }
    assert all(
        fixed["thread_env"][name] == "1"
        for name in (
            "OMP_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "NUMEXPR_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
        )
    )
    loop_cases = report["loop_comparisons"]
    assert loop_cases and loop_cases[0]["slots"] == 8
    case = loop_cases[0]
    assert case["case"] == "loop_two_path_8"
    assert case["model"] == "two_path_loop"
    assert isinstance(case["peak_working_set_bytes"], int)
    assert case["peak_working_set_bytes"] > 0
    assert case["peak_measurement"] in {
        "process_high_water_in_process",
        "process_high_water_proc_status",
    }

    p7 = case["p7_open_loop"]
    disabled = case["p8_control_disabled"]
    enabled = case["p8_control_enabled"]
    assert p7["feedback_mode"] == "open_loop"
    assert disabled["feedback_mode"] == "open_loop"
    assert enabled["feedback_mode"] == "closed_loop"
    assert p7["has_signal_graph"] is False
    assert disabled["has_signal_graph"] is True
    assert enabled["has_signal_graph"] is True
    assert disabled["control_targets"] == 0
    assert disabled["applied_controls"] == 0
    assert enabled["control_targets"] == 1
    assert enabled["applied_controls"] >= 1
    for variant in (p7, disabled, enabled):
        timing = variant["timing"]
        assert {
            "count",
            "median_s",
            "p95_s",
            "min_s",
            "max_s",
            "mean_s",
            "total_s",
        } <= set(timing)
        assert timing["count"] >= 1 and timing["median_s"] > 0.0
        assert variant["slot_timing"]["count"] == 8
        state = variant["state"]
        assert state["in_flight_queue_peak"] >= 0
        assert state["engineering_pending_peak"] >= 0
        assert state["records_end"] >= 0
        assert state["windows_end"] >= 0

    restore = case["checkpoint_restore"]
    assert restore["feedback_mode"] == "closed_loop"
    assert restore["matches_uninterrupted"] is True
    assert restore["single_checkpoint_bytes"] > 0
    assert restore["encode_timing"]["count"] >= 1
    assert restore["decode_timing"]["count"] >= 1
    assert restore["recovery_timing"]["median_s"] >= 0.0
    assert "statistics" in restore["database_delta"]
    assert "file_bytes" in restore["database_delta"]
    assert restore["database_delta"]["file_bytes"]["delta"] >= 0

    recompute = case["closed_loop_recompute"]
    policy = recompute["policy_branch"]
    assert policy["execution"] == "branch"
    assert policy["checkpoint_used"] == 4
    assert policy["truly_reused_slots"] == 4
    assert policy["actual_replayed_slots"] == 4
    assert policy["samples_regenerated"] is True
    assert policy["reused_ideal_samples"] is False
    assert policy["plan_timing"]["median_s"] > 0.0
    assert policy["execute_timing"]["median_s"] > 0.0
    window = recompute["feedback_resim_window"]
    assert window["execution"] == "feedback_resim"
    assert window["recomputed_from_slot"] == 0
    assert window["actual_replayed_slots"] == 8
    assert window["samples_regenerated"] is True
    assert window["reused_ideal_samples"] is False
    assert window["first_different_phase_slot"] is not None
    assert window["first_optical_difference_slot"] is not None

    branch_case = report["two_branch_closed_loop"]
    assert branch_case["model"] == "two_branch"
    assert branch_case["p8_control_enabled"]["feedback_mode"] == "closed_loop"
    assert branch_case["p8_control_enabled"]["applied_controls"] >= 1
    assert branch_case["checkpoint_restore"]["matches_uninterrupted"] is True
    assert branch_case["closed_loop_recompute"]["policy_branch"]["actual_replayed_slots"] == 2
    assert (
        branch_case["closed_loop_recompute"]["feedback_resim_window"][
            "actual_replayed_slots"
        ]
        == 4
    )

    six = report["six_path_bindings"]
    assert six["feedback_mode"] == "open_loop"
    assert six["control_targets"] == 0
    assert six["bindings"]["hd_b"]["delay_id"] == "dly"
    assert six["bindings"]["hd_a"]["delay_id"] is None
    assert six["renamed"]["det_z"]["delay_id"] == "delay_q"
    assert six["renamed"]["hd_a"]["delay_id"] is None
    assert six["session"]["records"] > 0
    assert six["session"]["windows"] > 0
    assert six["applied_controls"] == 0

    xingqi = report["xingqi_four_receivers"]
    assert xingqi["feedback_mode"] == "open_loop"
    assert xingqi["settings"] == ["x", "p"]
    assert xingqi["slots"] == 4
    assert xingqi["resume_slot"] == 2
    assert xingqi["content_matches"] is True
    assert xingqi["records_match"] is True
    assert xingqi["windows_match"] is True
    assert xingqi["checkpoint"]["single_checkpoint_bytes"] > 0
    assert "file_bytes" in xingqi["database_delta"]
    assert xingqi["recovery_timing"]["median_s"] >= 0.0
    for section in ("continuous", "resumed"):
        per_setting = xingqi[section]["per_setting"]
        assert sorted(per_setting) == ["p", "x"]
        for name in ("x", "p"):
            entry = per_setting[name]
            assert entry["deliveries"]["windows"] > 0
            assert entry["deliveries"]["records"] > 0
            assert "tail_pending" in entry
            assert "pending_windows" in entry["tail_pending"]
            assert "progress_pending" in entry["tail_pending"]
    for name in ("x", "p"):
        assert (
            xingqi["continuous"]["per_setting"][name]["deliveries"]
            == xingqi["resumed"]["per_setting"][name]["deliveries"]
        )
        assert xingqi["continuous"]["per_setting"][name]["tail_pending"] == (
            xingqi["resumed"]["per_setting"][name]["tail_pending"]
        )

    recon = report["system_reconciliation"]
    assert set(recon["tolerances"]) == {
        "phase_rad",
        "mean",
        "covariance",
        "time_s",
        "window_value",
    }
    for key, tolerance in recon["tolerances"].items():
        assert recon["max_errors"][key] <= tolerance
    assert recon["identities_match"] is True
