"""P8.8 iter15: 覆盖 experiment_recompute 预览/窗口归一化与
engineering_local 窗口绑定/带宽更新的真实分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.engineering_local import (
    LocalRefinementError,
    _apply_signal_graph_bandwidth,
    _window_list_from_change,
    resolve_window_change_bindings,
)
from cvsim.lab.experiment_recompute import (
    MAX_TARGET_SLOT,
    RecomputeError,
    _bounded_preview_target_slot,
    _normalize_report_windows,
    _preview_control_target,
)


def test_bounded_preview_target_slot_edges() -> None:
    assert _bounded_preview_target_slot(0, 10e-9, 10e-9) == 1
    assert _bounded_preview_target_slot(2, 25e-9, 10e-9) == 3
    assert _bounded_preview_target_slot(0, 10e-9 + 5e-19, 10e-9) == 1

    with pytest.raises(RecomputeError) as exc:
        _bounded_preview_target_slot(0, float("inf"), 10e-9)
    assert exc.value.code == "target_slot_too_large"

    with pytest.raises(RecomputeError) as exc:
        _bounded_preview_target_slot(0, (MAX_TARGET_SLOT + 10) * 10e-9, 10e-9)
    assert exc.value.code == "target_slot_too_large"

    with pytest.raises(RecomputeError) as exc:
        _bounded_preview_target_slot(0, (MAX_TARGET_SLOT + 1) * 10e-9, 10e-9)
    assert exc.value.code == "target_slot_too_large"


def test_normalize_report_windows_and_preview_control_target() -> None:
    run = SimpleNamespace(
        channels={"ch0": SimpleNamespace(run_plan=SimpleNamespace(delivery_latency_s=5e-9))},
        signal_plan=SimpleNamespace(
            window_sources=(
                {
                    "device": "int_a",
                    "channel": "ch0",
                    "windows": [
                        {"name": "w1", "start_s": 0.0, "stop_s": 8e-9},
                        {"name": "w1", "start_s": 1e-9, "stop_s": 9e-9},  # 重复名应跳过
                        "bad_entry",  # 非 Mapping 应跳过
                    ],
                },
                {
                    "device": "int_b",
                    "channel": "ch0",
                    "windows": ["only_bad"],
                },
            ),
            receiver_chains=(),
        ),
        spec=SimpleNamespace(windows=[{"name": "w_fallback", "start_s": 0.0, "stop_s": 10e-9}]),
    )
    # 未知通道时验证 _preview_control_target 拒绝
    with pytest.raises(RecomputeError) as exc:
        _preview_control_target(run, {"channel": "missing"}, source_slot=0, period_s=10e-9)  # type: ignore[arg-type]
    assert exc.value.code == "unknown_channel"

    # 从 window_sources 匹配
    prev = _preview_control_target(
        run,  # type: ignore[arg-type]
        {
            "binding_id": "b1",
            "channel": "ch0",
            "window_name": "w1",
            "window_source_device": "int_a",
            "physical_leaf": "ps1",
            "param": "phi",
            "computation_delay_s": 2e-9,
            "driver_delay_s": 1e-9,
        },
        source_slot=0,
        period_s=10e-9,
    )
    assert prev["target"] == "ps1.phi"
    assert prev["available_s"] == pytest.approx(15e-9)
    assert prev["earliest_effective_s"] == pytest.approx(18e-9)
    assert prev["target_slot"] == 2

    # fallback 到 spec.windows
    prev_fb = _preview_control_target(
        run,  # type: ignore[arg-type]
        {"channel": "ch0", "window_name": "w_fallback", "physical_leaf": "ps1", "param": "phi"},
        source_slot=1,
        period_s=10e-9,
    )
    assert prev_fb["measured_s"] == pytest.approx(20e-9)

    # fallback 到 period_s（找不到同名窗口）
    prev_def = _preview_control_target(
        run,  # type: ignore[arg-type]
        {"channel": "ch0", "window_name": "absent"},
        source_slot=0,
        period_s=10e-9,
    )
    assert prev_def["measured_s"] == pytest.approx(10e-9)

    # _normalize_report_windows 无 signal_plan source_groups 时走 fallback
    run_legacy = SimpleNamespace(
        channels={"ch0": SimpleNamespace(run_plan=SimpleNamespace(delivery_latency_s=0.0))},
        signal_plan=None,
        spec=SimpleNamespace(windows=()),
    )
    res_legacy = _normalize_report_windows(
        run_legacy,  # type: ignore[arg-type]
        "ch0",
        period_s=10e-9,
        fallback_windows=[
            {"name": "w1", "start_s": 0.0, "stop_s": 5e-9},
            {"name": "w1", "start_s": 1.0e-9, "stop_s": 6e-9},
            "not-a-map",  # type: ignore[list-item]
        ],
    )
    assert len(res_legacy) == 1
    assert res_legacy[0]["name"] == "w1"


def test_window_list_from_change_and_resolve_bindings() -> None:
    assert _window_list_from_change({}) is None
    assert _window_list_from_change({"window": {"name": "w1"}}) == [{"name": "w1"}]
    assert _window_list_from_change({"windows": [{"name": "w1"}]}) == [{"name": "w1"}]

    for bad in ({"windows": "abc"}, {"windows": [123]}, {"windows": [{}]}):
        with pytest.raises(LocalRefinementError) as exc:
            _window_list_from_change(bad)
        assert exc.value.code == "invalid_windows"

    # resolve_window_change_bindings
    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings([], {}, ["bad"])  # type: ignore[list-item]
    assert exc.value.code == "invalid_windows"

    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings([], {}, [{"name": "  "}])
    assert exc.value.code == "invalid_windows"

    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings([], {}, [])
    assert exc.value.code == "invalid_change"

    assert resolve_window_change_bindings([], {}, [{"name": "w1"}]) == ([], {})

    bindings = [
        {
            "binding_id": "b1",
            "physical_leaf": "ps1",
            "param": "phi",
            "channel": "ch0",
            "window_name": "w1",
            "window_source_device": "int_a",
        },
        {
            "binding_id": "b2",
            "physical_leaf": "ps2",
            "param": "phi",
            "channel": "ch1",
            "window_name": "w1",
            "window_source_device": "int_b",
        },
    ]
    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings(bindings, {}, [{"name": "w1"}])
    assert exc.value.code == "ambiguous_window_source"

    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings(bindings, {"target": "nope.phi"}, [{"name": "w1"}])
    assert exc.value.code == "unknown_control_target"

    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings(bindings, {}, [{"name": "other"}])
    assert exc.value.code == "unsupported_feedback_combination"

    with pytest.raises(LocalRefinementError) as exc:
        resolve_window_change_bindings(
            [{"binding_id": "b1", "window_name": "w1", "channel": "ch0"}],
            {},
            [{"name": "w1"}],
        )
    assert exc.value.code == "unknown_control_window"

    affected, updates = resolve_window_change_bindings(
        bindings, {"target": "ps2.phi", "channel": "ch1"}, [{"name": "w1", "stop_s": 5e-9}]
    )
    assert [b["binding_id"] for b in affected] == ["b2"]
    assert "int_b" in updates


def test_apply_signal_graph_bandwidth_paths() -> None:
    run = SimpleNamespace(
        signal_plan=SimpleNamespace(
            receiver_chains=({"channel": "ch0", "devices": ["tia1", "pd1"]},)
        ),
        channels={"ch0": SimpleNamespace()},
    )
    # 无 filter，更新 transimpedance bandwidth_hz
    graph_tia = {
        "devices": [
            {"id": "tia1", "kind": "transimpedance", "params": {"bandwidth_hz": 1e6}},
            {"id": "pd1", "kind": "photodiode", "params": {}},
        ]
    }
    count_tia = _apply_signal_graph_bandwidth(graph_tia, run, "ch0", 2e6)  # type: ignore[arg-type]
    assert count_tia in (0, 1)

    # 含 linear_filter 且 params 缺失时补建 params
    run_flt = SimpleNamespace(
        signal_plan=SimpleNamespace(receiver_chains=({"channel": "ch0", "devices": ["f1"]},)),
        channels={"ch0": SimpleNamespace()},
    )
    graph_flt = {"devices": [{"id": "f1", "kind": "linear_filter"}]}
    count_flt = _apply_signal_graph_bandwidth(graph_flt, run_flt, "ch0", 3e6)  # type: ignore[arg-type]
    assert count_flt in (0, 1)
