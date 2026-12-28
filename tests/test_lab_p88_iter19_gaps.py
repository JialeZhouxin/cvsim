"""P8.8 iter19: 覆盖 engineering_run._pending_record_from_entry 全部校验与默认分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.engineering_run import EngineeringLabError, _pending_record_from_entry


def test_pending_record_from_entry_branches() -> None:
    channel = SimpleNamespace(
        receiver_id="h1",
        quantized=True,
        run_plan=SimpleNamespace(delivery_latency_s=3e-9),
    )

    for bad in (
        "not-a-map",
        {"record_id": "r1"},
        {"block": {"slot": 0}},
        {"block": {"slot": 0}, "record_id": "r1", "slot": True},
        {"block": {"slot": 0}, "record_id": "r1", "slot": -1},
        {"block": {"slot": "bad"}, "record_id": "r1", "slot": 0},
        {"block": {"slot": 1}, "record_id": "r1", "slot": 0},
        {"block": {"slot": 0}, "record_id": "r1", "slot": 0, "value": 1.0, "window": [0.0]},
        {"block": {"slot": 0}, "record_id": "r1", "slot": 0, "value": 1.0, "window": [2.0, 1.0]},
    ):
        with pytest.raises(EngineeringLabError) as exc:
            _pending_record_from_entry(bad, channel, 10e-9)  # type: ignore[arg-type]
        assert exc.value.code == "invalid_pending_entry"

    rec = _pending_record_from_entry(
        {
            "block": {"slot": 2, "saturated_any": True},
            "record_id": "r2",
            "slot": 2,
            "value": 0.75,
        },
        channel,  # type: ignore[arg-type]
        10e-9,
    )
    assert rec["id"] == "r2"
    assert rec["slot"] == 2
    assert rec["device"] == "h1"
    assert rec["measured_s"] == pytest.approx(30e-9)
    assert rec["available_s"] == pytest.approx(33e-9)
    assert rec["window"] == pytest.approx([20e-9, 30e-9])
    assert rec["quantized"] is True
    assert rec["saturated"] is True

    rec2 = _pending_record_from_entry(
        {
            "block": {"slot": 1, "detector": "det_x"},
            "record_id": "r3",
            "value": -0.5,
            "measured_s": 12e-9,
            "available_s": 15e-9,
            "window": [10e-9, 12e-9],
            "quantized": False,
            "saturated": False,
            "device": "custom_det",
        },
        channel,  # type: ignore[arg-type]
        10e-9,
    )
    assert rec2["device"] == "custom_det"
    assert rec2["measured_s"] == pytest.approx(12e-9)
    assert rec2["available_s"] == pytest.approx(15e-9)
    assert rec2["quantized"] is False
    assert rec2["saturated"] is False
