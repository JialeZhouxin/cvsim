"""P8.8 iter9 gap tests for window_control, network_io _parse_layout, engineering adc and state."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.engineering import EngineeringError, parse_receiver_adc
from cvsim.tdm.network import EventKey
from cvsim.tdm.network_io import NetworkDesignError, _parse_layout
from cvsim.tdm.state import StateError, TdmState
from cvsim.tdm.window_control import WindowControlError, _samples_from_block


def test_window_control_samples_from_block_matrix() -> None:
    ch_q = SimpleNamespace(
        unit="V",
        quantized=True,
        adc={"bits": 4, "vmin": -2.0, "vmax": 2.0, "delivery_latency_s": 1e-9},
    )
    ch_a = SimpleNamespace(unit="V", quantized=False, adc=None)

    # Quantized missing codes returns explicit reason (no fallback to hidden analog).
    blk_none, slot_none, reason = _samples_from_block(
        {"slot": 2, "samples": {"times_s": [0.0, 1e-9], "codes": [1, None]}},
        ch_q,
        slot=0,
        period_s=40e-9,
    )
    assert blk_none is None and slot_none == 2 and reason == "missing_codes"

    # Quantized valid codes without reconstructed_v builds NaN recon cleanly.
    blk_q, _, reason_q = _samples_from_block(
        {"slot": 1, "samples": {"times_s": [0.0, 1e-9], "codes": [1, 2]}},
        ch_q,
        slot=0,
        period_s=40e-9,
    )
    assert blk_q is not None and reason_q == "" and list(blk_q.codes) == [1, 2]

    # Analog missing values returns explicit reason.
    blk_na, _, reason_na = _samples_from_block(
        {"times_s": [0.0, 1e-9]}, ch_a, slot=0, period_s=40e-9
    )
    assert blk_na is None and reason_na == "missing_samples"

    # Analog valid values.
    blk_a, _, reason_a = _samples_from_block(
        {"times_s": [0.0, 1e-9], "values": [0.2, 0.4]}, ch_a, slot=0, period_s=40e-9
    )
    assert blk_a is not None and reason_a == "" and len(blk_a.analog_v) == 2

    bad_blocks: list[Any] = [
        "not-a-map",
        {},
        {"times_s": "bad"},
        {"times_s": [0.0], "sample_indices": [0, 1]},
        {"times_s": [0.0], "missing": [False, True]},
        {"times_s": [0.0], "saturated": [False, True]},
        {"times_s": [0.0], "values": [0.1, 0.2]},
    ]
    for blk in bad_blocks:
        with pytest.raises(WindowControlError) as exc:
            _samples_from_block(blk, ch_a, slot=0, period_s=40e-9)
        assert exc.value.code == "invalid_block"


def test_network_io_parse_layout_and_engineering_adc_matrix() -> None:
    assert _parse_layout(None, {"a"}, {"c1"})["title"] == ""
    ok = _parse_layout(
        {
            "title": "demo",
            "nodes": {"a": {"name": "A", "x": 1e9, "y": -1e9}},
            "view": {"x": 0.0, "y": 0.0, "zoom": 100.0},
            "wires": {"c1": {"points": [[0.0, 1.0]]}},
        },
        {"a"},
        {"c1"},
    )
    assert ok["nodes"]["a"]["x"] == 1e6 and ok["view"]["zoom"] == 8.0

    for raw, code in (
        ({"title": 123}, "invalid_field"),
        ({"nodes": {"ghost": {}}}, "unknown_layout_instance"),
        ({"nodes": {"a": {"name": 1}}}, "invalid_field"),
        ({"view": {"zoom": 0.0}}, "invalid_parameter_value"),
        ({"wires": {"ghost": {}}}, "unknown_wire_id"),
        ({"wires": {"c1": {"points": "bad"}}}, "invalid_field"),
        ({"wires": {"c1": {"points": [[1.0]]}}}, "invalid_field"),
    ):
        with pytest.raises(NetworkDesignError) as exc:
            _parse_layout(raw, {"a"}, {"c1"})
        assert exc.value.code == code

    for raw_adc, code in (
        ("bad", "invalid_type"),
        ({"bits": 4, "vmin": -1.0, "vmax": 1.0, "extra": 1}, "unsupported_field"),
        ({"vmin": -1.0, "vmax": 1.0}, "missing_field"),
        ({"bits": True, "vmin": -1.0, "vmax": 1.0}, "invalid_type"),
        ({"bits": 0, "vmin": -1.0, "vmax": 1.0}, "invalid_value"),
        ({"bits": 4, "vmin": 1.0, "vmax": 1.0}, "invalid_value"),
        ({"bits": 4, "vmin": -1.0, "vmax": 1.0, "saturation": "yes"}, "invalid_type"),
        ({"bits": 4, "vmin": -1.0, "vmax": 1.0, "encoding": 123}, "invalid_type"),
        ({"bits": 4, "vmin": -1.0, "vmax": 1.0, "thresholds": "123"}, "invalid_type"),
        ({"bits": 4, "vmin": -1.0, "vmax": 1.0, "thresholds": [0.0]}, "invalid_value"),
        ({"bits": 4, "vmin": -1.0, "vmax": 1.0, "source": 123}, "invalid_type"),
    ):
        with pytest.raises(EngineeringError) as exc:
            parse_receiver_adc(raw_adc)
        assert exc.value.code == code


def test_tdm_state_replace_modes_validation_matrix() -> None:
    k0 = EventKey("s", "out", 0, "emit")
    k1 = EventKey("s", "out", 1, "emit")
    k2 = EventKey("s", "out", 2, "emit")
    vac1 = GaussianState.vacuum(1)
    tdm = TdmState(state=vac1, mode_ids=(k0,))

    for ins, outs, st, trusted, match in (
        ([], [], vac1, False, "equal length"),
        ([k0], [k1, k2], vac1, False, "equal length"),
        ([k0], [k1], GaussianState.vacuum(2), False, "mode count"),
        ([k0, k0], [k1, k2], vac1, False, "unique"),
        ([k0], [k0], vac1, False, "already exists"),
        ([k0], [k1], vac1, True, "trusted"),
    ):
        with pytest.raises(StateError, match=match):
            tdm.replace_modes(ins, outs, st, _trusted=trusted)

    # Trusted fast path succeeds when per-event uncertainty checking is disabled.
    fast = TdmState(state=vac1, mode_ids=(k0,), verify_uncertainty=False)
    assert fast.replace_modes([k0], [k1], vac1.copy(), _trusted=True) == (k1,)
    assert fast.order == [k1]
