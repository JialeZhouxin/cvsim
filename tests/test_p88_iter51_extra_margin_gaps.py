"""P8.8 iter51: 覆盖 checkpoint.decode_checkpoint 的 tdm/records/queues 损坏路径
与 signal_graph._parse_scope 的 connection 信号/模式不匹配分支。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from cvsim.tdm.checkpoint import (
    CHECKPOINT_SCHEMA,
    CHECKPOINT_VERSION,
    CheckpointBundle,
    CheckpointError,
    _add_array,
    _hash_json,
    decode_checkpoint,
)
from cvsim.tdm.signal_graph import SignalGraphError, _parse_scope


def _make_tdm_bundle(tdm_meta: dict, *, nmode: int = 1) -> CheckpointBundle:
    arrays: dict[str, bytes] = {}
    specs: dict[str, dict] = {}
    _add_array(arrays, specs, "tdm.state.V", 0.5 * np.eye(2 * nmode))
    _add_array(arrays, specs, "tdm.state.rbar", np.zeros(2 * nmode))
    meta = {
        "schema": CHECKPOINT_SCHEMA,
        "format_version": CHECKPOINT_VERSION,
        "kind": "session",
        "array_specs": specs,
        "session": {
            "setting_index": 0,
            "setting_name": "s0",
            "prepared_fingerprint": "pfp",
            "setting": {"plan_version": "pv1", "config_version": "cv1", "query_version": "qv1"},
        },
        "run_state": {
            "plan_version": "pv1",
            "config_version": "cv1",
            "tdm": tdm_meta,
        },
    }
    return CheckpointBundle(meta=meta, arrays=arrays, digest=_hash_json(meta))


def test_decode_checkpoint_tdm_corruption_paths() -> None:
    import cvsim.lab.experiment_session  # noqa: F401

    setting = SimpleNamespace(
        name="s0", plan_version="pv1", config_version="cv1", query_version="qv1"
    )
    prepared = SimpleNamespace(setting_runs=(setting,), fingerprint="pfp")

    bad_tdms = [
        {"order": [], "records": ["bad"]},
        {"order": [], "records": [["s1", "out", -1, "emit", "active", 0]]},
        {"order": [], "records": [["s1", "out", 0, "emit", "unknown_status", 0]]},
        {"order": [], "records": [["s1", "out", 0, "emit", "active", "bad"]]},
        {"order": [], "records": [], "queues": "bad"},
        {"order": [], "records": [], "queues": {"": []}},
        {"order": [], "records": [], "queues": {"d1": [{"due_slot": -1, "entries": []}]}},
        {"order": [], "records": [], "queues": {}, "retired_below": -1},
        {"order": [], "records": [], "queues": {}, "sequence": -1},
        # 在途模式状态不一致
        {
            "order": [["s1", "out", 0, "emit"]],
            "records": [["s1", "out", 0, "emit", "active", 0]],
            "queues": {
                "d1": [
                    {
                        "due_slot": 1,
                        "entries": [[["s1", "out", 0, "emit"], "d1", 1, 0]],
                    }
                ]
            },
        },
    ]
    for bad in bad_tdms:
        with pytest.raises(CheckpointError) as exc:
            decode_checkpoint(_make_tdm_bundle(bad, nmode=len(bad.get("order", []))), prepared)
        assert exc.value.code == "invalid_checkpoint"


def test_signal_graph_connection_signal_and_mode_mismatches() -> None:
    # signal_type_mismatch: optical -> analog
    with pytest.raises(SignalGraphError) as exc:
        _parse_scope(
            [
                {
                    "id": "lo",
                    "kind": "lo_source",
                    "params": {"power_w": 1e-3, "wavelength_m": 1550e-9},
                },
                {
                    "id": "f1",
                    "kind": "linear_filter",
                    "params": {"model": "single_pole", "fc_hz": 1e8},
                },
            ],
            [{"id": "c1", "source": ["lo", "out"], "target": ["f1", "in"]}],
            [],
            location="root",
            defs={},
            period_s=40e-9,
        )
    assert exc.value.code == "signal_type_mismatch"

    # unsupported_mode_match / mode_mismatch: 波长不匹配
    opt_meta_a = {
        "wavelength_m": 1550e-9,
        "polarization": "H",
        "basis": "rectangular",
        "phase_reference": "lo",
    }
    opt_meta_b = {
        "wavelength_m": 1310e-9,
        "polarization": "H",
        "basis": "rectangular",
        "phase_reference": "lo",
    }
    with pytest.raises(SignalGraphError) as exc:
        _parse_scope(
            [
                {
                    "id": "lo",
                    "kind": "lo_source",
                    "params": {"power_w": 1e-3, "wavelength_m": 1550e-9},
                    "port_metadata": {"out": opt_meta_a},
                },
                {
                    "id": "pd",
                    "kind": "photodiode",
                    "params": {"responsivity_a_per_w": 0.8},
                    "port_metadata": {"in": opt_meta_b},
                },
            ],
            [{"id": "c1", "source": ["lo", "out"], "target": ["pd", "in"]}],
            [],
            location="root",
            defs={},
            period_s=40e-9,
        )
    assert exc.value.code in {"unsupported_mode_match", "mode_mismatch", "incompatible_mode"}

    # 缺少模式匹配证据 (missing metadata)
    with pytest.raises(SignalGraphError) as exc:
        _parse_scope(
            [
                {
                    "id": "lo",
                    "kind": "lo_source",
                    "params": {"power_w": 1e-3, "wavelength_m": 1550e-9},
                    "port_metadata": {"out": {"wavelength_m": 1550e-9, "width_s": None}},
                },
                {"id": "pd", "kind": "photodiode", "params": {"responsivity_a_per_w": 0.8}},
            ],
            [{"id": "c1", "source": ["lo", "out"], "target": ["pd", "in"]}],
            [],
            location="root",
            defs={},
            period_s=40e-9,
        )
    assert exc.value.code in {"unsupported_mode_match", "invalid_type", "invalid_value"}
