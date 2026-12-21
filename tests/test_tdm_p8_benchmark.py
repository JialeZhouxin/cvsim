"""P8 E2: benchmark script smoke contract and report fields."""

from __future__ import annotations

import os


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
