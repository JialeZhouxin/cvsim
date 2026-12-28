"""P8.8 iter20: 覆盖 engineering_run.reextract_window_rows 的样本索引、
量化码字与 ADC 元数据校验分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.engineering_run import EngineeringLabError, reextract_window_rows


def _fake_channel() -> SimpleNamespace:
    return SimpleNamespace(
        receiver_id="h1",
        unit="V",
        quantized=True,
        adc={"vmin": -1.0, "vmax": 1.0, "bits": 4, "encoding": "synthetic_equal_width"},
        calibration={},
        clock=SimpleNamespace(name="clk", version="v1", fs_hz=1e9),
        run_plan=SimpleNamespace(slot_period_s=10e-9, delivery_latency_s=0.0),
    )


def _base_block(samples: dict, **extra) -> dict:
    return {
        "slot": 0,
        "detector": "h1",
        "quantized": False,
        "samples": samples,
        **extra,
    }


def _fake_run(ch: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(channels={"h1": ch}, spec=SimpleNamespace(windows=()))


def test_reextract_window_rows_sample_indices_and_adc_errors() -> None:
    ch = _fake_channel()
    run = _fake_run(ch)
    windows = [{"name": "w1", "start_s": 0.0, "stop_s": 10e-9}]

    # sample_indices 各类非法输入
    base_samples = {"times_s": [0.0, 1e-9], "reconstructed_v": [0.1, 0.2]}
    for bad_idx, expected in (
        ("bad", "invalid_samples"),
        (None, "invalid_samples"),
        ([0], "sample_length_mismatch"),
        (["x", "y"], "invalid_samples"),
        ([0.5, 1.0], "invalid_samples"),
        ([-1, 0], "invalid_samples"),
        ([1, 1], "invalid_sample_indices"),
    ):
        with pytest.raises(EngineeringLabError) as exc:
            reextract_window_rows(
                run,  # type: ignore[arg-type]
                _base_block({**base_samples, "sample_indices": bad_idx}),
                windows=windows,
                channel_id="h1",
            )
        assert exc.value.code == expected

    # n == 0 返回空列表
    assert (
        reextract_window_rows(
            run,  # type: ignore[arg-type]
            _base_block({"times_s": [], "reconstructed_v": [], "sample_indices": []}),
            windows=windows,
            channel_id="h1",
        )
        == []
    )

    # quantized=True 但缺失 adc 元数据
    ch_no_adc = _fake_channel()
    ch_no_adc.adc = None
    with pytest.raises(EngineeringLabError) as exc:
        reextract_window_rows(
            _fake_run(ch_no_adc),  # type: ignore[arg-type]
            _base_block(
                {**base_samples, "sample_indices": [0, 1], "codes": [1, 2]}, quantized=True
            ),
            windows=windows,
            channel_id="h1",
        )
    assert exc.value.code == "missing_adc_info"

    # quantized=True 非法 codes（[True, 1] 会被 numpy 转为 int64 [1, 1]）
    for bad_codes in ([1.5, 2], ["oops", 1]):
        with pytest.raises(EngineeringLabError) as exc:
            reextract_window_rows(
                run,  # type: ignore[arg-type]
                _base_block(
                    {**base_samples, "sample_indices": [0, 1], "codes": bad_codes}, quantized=True
                ),
                windows=windows,
                channel_id="h1",
            )
        assert exc.value.code == "invalid_samples"

    # quantized=True 的非法 adc 元数据
    with pytest.raises(EngineeringLabError) as exc:
        reextract_window_rows(
            run,  # type: ignore[arg-type]
            _base_block(
                {**base_samples, "sample_indices": [0, 1], "codes": [None, 2]},
                quantized=True,
                adc={"vmin": "bad", "vmax": 1.0, "bits": 4},
            ),
            windows=windows,
            channel_id="h1",
        )
    assert exc.value.code == "invalid_adc_info"
