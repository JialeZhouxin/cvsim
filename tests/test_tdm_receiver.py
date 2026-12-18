from __future__ import annotations

import copy
import json
import math
from pathlib import Path

import pytest

from cvsim.tdm.errors import TdmError
from cvsim.tdm.receiver import (
    C_LIGHT,
    PLANCK_H,
    ReceiverError,
    linearize_receiver,
    resolve_receiver,
)
from cvsim.tdm.temporal_delay import SlotWindowBasis

FIXTURE = Path(__file__).parent / "fixtures" / "p5" / "balanced_receiver.json"


def _binding() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_receiver_power_polarity() -> None:
    raw = _binding()
    basis = SlotWindowBasis(period_s=40e-9, nominal_slots=0, width_s=40e-9)
    dec = resolve_receiver(raw, None, ["normalized_quadrature", "photocurrent"])
    assert dec.actual_model == "strong_lo_linear_v1"
    assert dec.calibration_status == "valid"
    assert abs(dec.leakage) < 1e-15
    rmap = linearize_receiver(dec, raw["lo"], basis)
    freq = C_LIGHT / raw["lo"]["wavelength_m"]
    beta_sq = raw["lo"]["power_w"] * 40e-9 / (PLANCK_H * freq)
    assert abs(abs(rmap.beta) ** 2 - beta_sq) / beta_sq < 1e-12
    gain = rmap.quadrature_gain
    # ideal linear gain √2|β|, vacuum shot variance = gain²/2 = |β|².
    assert abs(gain - math.sqrt(2.0 * beta_sq)) < 1e-6 * gain
    assert abs(0.5 * gain * gain - beta_sq) / beta_sq < 1e-12
    assert abs(rmap.shot_var - 0.5) < 1e-12
    # 4x power: gain x2, shot variance x4, normalized vacuum stays 1/2.
    raw4 = copy.deepcopy(raw)
    raw4["lo"]["power_w"] = 4.0 * raw["lo"]["power_w"]
    dec4 = resolve_receiver(raw4, None, ["normalized_quadrature"])
    rmap4 = linearize_receiver(dec4, raw4["lo"], basis)
    assert abs(rmap4.quadrature_gain / gain - 2.0) < 1e-12
    assert abs(rmap4.quadrature_gain**2 / gain**2 - 4.0) < 1e-12
    assert abs(rmap4.shot_var - 0.5) < 1e-12
    # normalized quadrature removes gain scale.
    x_val = 0.37
    assert abs(rmap4.normalized_quadrature(rmap4.mean_current(x_val)) - x_val) < 1e-12

    # Flipped polarity negates mean/control, variance unchanged.
    raw_flip = copy.deepcopy(raw)
    raw_flip["pd_minus"]["polarity"] = -1
    raw_flip["pd_plus"]["polarity"] = -1
    dec_flip = resolve_receiver(raw_flip, None, ["normalized_quadrature"])
    rmap_flip = linearize_receiver(dec_flip, raw_flip["lo"], basis)
    assert abs(rmap_flip.quadrature_gain + gain) < 1e-6 * gain
    assert abs(rmap_flip.mean_current(x_val) + rmap.mean_current(x_val)) < 1e-9 * abs(gain)
    assert abs(rmap_flip.shot_var - 0.5) < 1e-12
    assert abs(rmap_flip.quadrature_gain**2 - gain**2) < 1e-6 * gain**2

    # Reference plane and assumptions are recorded explicitly.
    assert dec.assumptions and any("强相干本振" in a for a in dec.assumptions)
    assert any("合成参数" in a for a in dec.assumptions)
    # Non-finite / negative power rejected.
    bad = copy.deepcopy(raw)
    bad["lo"]["power_w"] = -1.0
    with pytest.raises(ReceiverError):
        resolve_receiver(bad, None, ["normalized_quadrature"])
    bad2 = copy.deepcopy(raw)
    bad2["lo"]["power_w"] = float("nan")
    with pytest.raises(ReceiverError):
        resolve_receiver(bad2, None, ["normalized_quadrature"])


def test_unbalance_invalidates_efficiency() -> None:
    raw = _binding()
    raw["beam_splitter"]["T"] = 0.55
    raw_no_eff = copy.deepcopy(raw)
    raw["efficiency"] = {
        "value": 0.95,
        "already_included_in_optical_path": False,
        "assumed_balanced": True,
        "assumed_pd_equal": True,
        "assumed_negative": False,
        "pd_responsivity": {"pd_minus": 1.0, "pd_plus": 1.0},
        "source": "synthetic",
    }
    # Same response: normalized leakage moves from 0 to 0.1 (before the
    # separately declared efficiency scales both terms by √0.95).
    dec_no_eff = resolve_receiver(raw_no_eff, None, ["photocurrent"])
    assert abs(dec_no_eff.leakage - 0.1) < 1e-12
    dec = resolve_receiver(raw, None, ["photocurrent"])
    assert abs(dec.leakage - 0.1 * math.sqrt(0.95)) < 1e-12
    assert abs(dec.interference - 2.0 * math.sqrt(0.55 * 0.45) * math.sqrt(0.95)) < 1e-12
    # Normalized leakage ratio L/G is unchanged by the efficiency scaling.
    assert abs(dec.leakage / dec.interference - 0.1 / (2.0 * math.sqrt(0.55 * 0.45))) < 1e-12
    # Changing PD2 responsivity invalidates the old balanced calibration.
    raw2 = copy.deepcopy(raw)
    raw2["pd_plus"]["responsivity_a_per_w"] = 1.3
    dec2 = resolve_receiver(raw2, None, ["photocurrent"])
    assert dec2.calibration_status == "review_required"
    assert dec2.actual_model == "strong_lo_linear_unbalanced_v1"
    assert any("待复核" in w for w in dec2.warnings)
    # Explicit linear model reports LO leakage/noise when parameters exist.
    assert abs(dec2.leakage - math.sqrt(0.95) * (1.3 * 0.55 - 1.0 * 0.45)) < 1e-12
    # If full PD parameters are missing and photocurrent requested -> reject.
    raw3 = copy.deepcopy(raw2)
    del raw3["pd_plus"]["responsivity_a_per_w"]
    raw3["pd_plus"].pop("quantum_efficiency", None)
    with pytest.raises(ReceiverError) as excinfo:
        resolve_receiver(raw3, None, ["photocurrent"])
    assert excinfo.value.code in {"unknown_pd_current", "calibration_review_required"}
    # Balanced T=0.5 baseline has zero leakage for reference.
    base = _binding()
    dec0 = resolve_receiver(base, None, ["photocurrent"])
    assert abs(dec0.leakage) < 1e-15


def test_one_loss_only() -> None:
    raw = _binding()
    # 0.95 already counted in the optical path: adding it again is rejected.
    raw["efficiency"] = {
        "value": 0.95,
        "already_included_in_optical_path": True,
        "source": "synthetic",
    }
    with pytest.raises(ReceiverError) as excinfo:
        resolve_receiver(raw, None, ["normalized_quadrature"])
    assert excinfo.value.code == "duplicate_loss"
    assert "E_port" in str(excinfo.value) or "重复计损" in str(excinfo.value)

    # Explicit replacement is allowed and applied once (amplitude scales √0.95).
    raw2 = _binding()
    raw2["efficiency"] = {
        "value": 0.95,
        "already_included_in_optical_path": False,
        "replaces": True,
        "source": "synthetic",
    }
    dec = resolve_receiver(raw2, None, ["normalized_quadrature"])
    base = resolve_receiver(_binding(), None, ["normalized_quadrature"])
    assert abs(dec.interference / base.interference - math.sqrt(0.95)) < 1e-12
    assert len(dec.overridden_losses) == 1
    # Same efficiency cannot be counted twice via both fields.
    raw3 = copy.deepcopy(raw2)
    raw3["efficiency"]["replaces"] = False
    raw3["efficiency"]["already_included_in_optical_path"] = True
    with pytest.raises(ReceiverError):
        resolve_receiver(raw3, None, ["normalized_quadrature"])


def test_unknown_pd_current() -> None:
    raw = _binding()
    raw["pd_minus"] = {"quantum_efficiency": 0.9, "polarity": 1}
    raw["pd_plus"] = {"quantum_efficiency": 0.9, "polarity": 1}
    # Normalized quadrature still available, but current/voltage unavailable.
    dec = resolve_receiver(raw, None, None)
    assert dec.available_outputs["normalized_quadrature"]["available"] is True
    assert dec.available_outputs["photocurrent"]["available"] is False
    assert dec.available_outputs["voltage"]["available"] is False
    assert "响应度" in dec.available_outputs["photocurrent"]["reason"]
    # Waveform/current request without A/W responsivity is rejected.
    with pytest.raises(ReceiverError) as excinfo:
        resolve_receiver(raw, None, ["photocurrent"])
    assert excinfo.value.code == "unknown_pd_current"
    with pytest.raises(ReceiverError):
        resolve_receiver(raw, None, ["voltage"])
    # Unsupported output name rejected with diagnostics.
    with pytest.raises(ReceiverError):
        resolve_receiver(_binding(), None, ["internal_magic"])
    # Unmatched LO rejected.
    raw2 = _binding()
    raw2["lo"]["matched"] = False
    with pytest.raises(ReceiverError) as excinfo:
        resolve_receiver(raw2, None, ["normalized_quadrature"])
    assert excinfo.value.code == "unmatched_lo"
    # Optical output directly to ADC is rejected by engineering parser later;
    # receiver binding unknown fields rejected here.
    raw3 = _binding()
    raw3["adc"] = {"bits": 8}
    with pytest.raises(TdmError):
        resolve_receiver(raw3, None, ["normalized_quadrature"])
