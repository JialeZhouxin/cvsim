"""P8.8 iter11 gap tests for sampling, measurement, network_io run_defaults and digitizer."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from cvsim.tdm.digitizer import AdcSpec, Calibration, DigitizerError
from cvsim.tdm.errors import MissingReadoutError, RunError, UnavailableReadoutError
from cvsim.tdm.measurement import read_committed_readout, resolve_readout_value
from cvsim.tdm.network import EventKey
from cvsim.tdm.network_io import NetworkDesignError, _parse_run_defaults
from cvsim.tdm.sampling import BatchSampleResult


def test_sampling_batch_result_readout_matrix() -> None:
    k0 = EventKey("hd", "out", 0, "homodyne")
    k1 = EventKey("hd", "out", 1, "homodyne")
    res = BatchSampleResult(
        repeat_ids=(0, 1),
        slots=2,
        readouts={k0: np.array([1.0, 2.0]), k1: np.array([3.0, 4.0])},
        means=np.zeros((2, 0)),
        covariance=np.zeros((0, 0)),
        mode_ids=(),
        batches=1,
        sampled_keys=(k0, k1),
    )
    assert res.readout_matrix([]).shape == (2, 0)
    np.testing.assert_allclose(
        res.readout_matrix([k0, k1]),
        np.array([[1.0, 3.0], [2.0, 4.0]]),
    )
    with pytest.raises(RunError, match="not sampled"):
        res.readout_matrix([EventKey("hd", "out", 5, "homodyne")])


def test_measurement_read_committed_and_resolve_readout_boundaries() -> None:
    k0 = EventKey("hd", "out", 0, "homodyne")
    k1 = EventKey("hd", "out", 1, "homodyne")
    assert read_committed_readout(k0, {k0: 1.5}, now_slot=0, visible_after=0) == 1.5
    with pytest.raises(RunError):
        read_committed_readout(k0, {k0: 1.5}, now_slot=-1)
    with pytest.raises(RunError):
        read_committed_readout(k0, {k0: 1.5}, now_slot=0, visible_after=-1)
    with pytest.raises(UnavailableReadoutError):
        read_committed_readout(k1, {k1: 1.5}, now_slot=0, visible_after=1)
    with pytest.raises(MissingReadoutError):
        read_committed_readout(k0, {}, now_slot=2)

    def _compiled(
        *, delay: int, initial: float | None = None, gain: float = 2.0, offset: float = 0.5
    ) -> Any:
        return SimpleNamespace(
            target_instance="pm",
            target_param="theta",
            source_instance="hd",
            source_port="out",
            source_kind="homodyne",
            total_delay=delay,
            initial=initial,
            gain=gain,
            offset=offset,
            source_slot=lambda s, d=delay: s - d,
        )

    assert resolve_readout_value(_compiled(delay=1, initial=0.3), 0, {}) == pytest.approx(0.3)
    with pytest.raises(UnavailableReadoutError):
        resolve_readout_value(_compiled(delay=1, initial=None), 0, {})
    with pytest.raises(UnavailableReadoutError):
        resolve_readout_value(_compiled(delay=0), 0, {})
    with pytest.raises(MissingReadoutError):
        resolve_readout_value(_compiled(delay=1), 1, {})
    assert resolve_readout_value(_compiled(delay=1), 1, {k0: 1.0}) == pytest.approx(2.5)
    assert resolve_readout_value(_compiled(delay=1), 1, {k0: 1.0 + 0.5j}) == pytest.approx(
        2.5 + 1.0j
    )
    with pytest.raises(RunError, match="non-finite"):
        resolve_readout_value(_compiled(delay=1), 1, {k0: float("inf")})


def test_network_io_parse_run_defaults_and_digitizer_validation() -> None:
    assert _parse_run_defaults(None)["mode"] == "sample"
    assert (
        _parse_run_defaults({"budget_bytes": 1024, "quadratures": ["x", "p"]})["budget_bytes"]
        == 1024
    )
    for bad in (
        {"mode": "bad"},
        {"history": "bad"},
        {"gate_impl": "bad"},
        {"check_policy": "bad"},
        {"quadratures": "xp"},
        {"quadratures": ["x", "x"]},
        {"unknown": 1},
    ):
        with pytest.raises(NetworkDesignError):
            _parse_run_defaults(bad)

    for kwargs in (
        {"bits": True, "vmin": -1.0, "vmax": 1.0},
        {"bits": 2, "vmin": True, "vmax": 1.0},
        {"bits": 2, "vmin": float("nan"), "vmax": 1.0},
        {"bits": 2, "vmin": 1.0, "vmax": 1.0},
        {"bits": 2, "vmin": -1.0, "vmax": 1.0, "encoding": "bogus"},
        {
            "bits": 1,
            "vmin": -1.0,
            "vmax": 1.0,
            "encoding": "explicit_device_codebook",
            "thresholds": (0.0, 1.0),
        },
        {
            "bits": 1,
            "vmin": -1.0,
            "vmax": 1.0,
            "encoding": "explicit_device_codebook",
            "thresholds": (0.0, 0.5, 0.5),
        },
        {"bits": 2, "vmin": -1.0, "vmax": 1.0, "delivery_latency_s": -1.0},
    ):
        with pytest.raises(DigitizerError):
            AdcSpec(**kwargs)  # type: ignore[arg-type]

    for kwargs in (
        {"measured_vacuum_variance": float("nan")},
        {"dark_noise_var": -1.0},
        {"normalization_constant": float("inf")},
        {"min_samples": 0},
        {"invalid_action": "guess"},
    ):
        with pytest.raises(DigitizerError):
            Calibration(**kwargs)  # type: ignore[arg-type]
