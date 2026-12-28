"""P8.8 round2: 真实工程状态下覆盖 engineering_run.deserialize_lab_state 的
版本/完整性/指纹校验以及 estimate_lab_state_memory 计费路径。"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from cvsim.lab.engineering_run import (
    EngineeringLabError,
    deserialize_lab_state,
    estimate_lab_state_memory,
    initialize_lab_engineering_state,
    prepare_engineering_run,
    serialize_lab_state,
)

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"
PERIOD = 40e-9


def _p8_run():
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    doc["project"]["run_defaults"]["acquisition_slots"] = 4
    doc["engineering"]["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": PERIOD, "integration": "rectangular"}
    ]
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 4,
        "history": "full",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    return prepare_engineering_run(doc, settings)


def test_deserialize_lab_state_roundtrip_and_mismatch_guards() -> None:
    run = _p8_run()
    state = initialize_lab_engineering_state(run)
    raw = serialize_lab_state(state)

    # 正常往返还原
    restored = deserialize_lab_state(state.state, raw, run=run)
    assert restored.signal_plan_fingerprint == state.signal_plan_fingerprint
    assert restored.engineering_fingerprint == state.engineering_fingerprint
    assert restored.prepared_fingerprint == state.prepared_fingerprint

    # 不支持的版本
    bad_ver = copy.deepcopy(raw)
    bad_ver["version"] = "lab_state_v999"
    with pytest.raises(EngineeringLabError) as exc:
        deserialize_lab_state(state.state, bad_ver, run=run)
    assert exc.value.code == "unsupported_lab_state_version"

    # 缺少必填字段
    incomplete = copy.deepcopy(raw)
    incomplete.pop("control_log", None)
    with pytest.raises(EngineeringLabError) as exc:
        deserialize_lab_state(state.state, incomplete, run=run)
    assert exc.value.code == "incomplete_lab_state"

    # 信号计划指纹不一致
    bad_sig_fp = copy.deepcopy(raw)
    bad_sig_fp["signal_plan_fingerprint"] = "deadbeef"
    with pytest.raises(EngineeringLabError) as exc:
        deserialize_lab_state(state.state, bad_sig_fp, run=run)
    assert exc.value.code == "signal_fingerprint_mismatch"

    # 信号图不一致
    bad_graph = copy.deepcopy(raw)
    bad_graph["signal_graph"] = {"tampered": True}
    with pytest.raises(EngineeringLabError) as exc:
        deserialize_lab_state(state.state, bad_graph, run=run)
    assert exc.value.code == "signal_graph_mismatch"

    # 工程指纹不一致
    bad_eng_fp = copy.deepcopy(raw)
    bad_eng_fp["engineering_fingerprint"] = "wrong-eng"
    with pytest.raises(EngineeringLabError) as exc:
        deserialize_lab_state(state.state, bad_eng_fp, run=run)
    assert exc.value.code == "incompatible_lab_state"

    # 准备指纹不一致
    bad_prep_fp = copy.deepcopy(raw)
    bad_prep_fp["prepared_fingerprint"] = "wrong-prep"
    with pytest.raises(EngineeringLabError) as exc:
        deserialize_lab_state(state.state, bad_prep_fp, run=run)
    assert exc.value.code == "incompatible_lab_state"

    # 带 pending_ideal / held_phase_increments / delivered_window_ids 还原
    enriched = copy.deepcopy(raw)
    enriched["pending_ideal"] = [[1, "hd1", 0.25]]
    enriched["held_phase_increments"] = {"pm1.theta": 0.125}
    enriched["delivered_window_ids"] = ["w-0"]
    restored2 = deserialize_lab_state(state.state, enriched, run=run)
    assert restored2.pending_ideal[(1, "hd1")] == pytest.approx(0.25)
    assert restored2.held_phase_increments["pm1.theta"] == pytest.approx(0.125)
    assert restored2.delivered_window_ids == {"w-0"}


def test_estimate_lab_state_memory_real_and_invalid() -> None:
    with pytest.raises(EngineeringLabError) as exc:
        estimate_lab_state_memory("not-a-state")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_state"

    run = _p8_run()
    state = initialize_lab_engineering_state(run)
    mem = estimate_lab_state_memory(state)
    assert mem["resident_bytes"] > 0
    assert mem["total_bytes"] >= mem["resident_bytes"]
