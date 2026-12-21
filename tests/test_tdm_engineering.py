from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from cvsim.tdm.engineering import (
    EngineeringError,
    bind_engineering,
    pack_engineering_project,
    parse_engineering,
    unpack_engineering_project,
)
from cvsim.tdm.network_io import parse_design

FIXTURE = Path(__file__).parent / "fixtures" / "p5" / "receiver.json"


def _doc() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_bind_physical_leaf() -> None:
    doc = _doc()
    project = doc["project"]
    design = parse_design(project)
    spec = parse_engineering(doc["engineering"])
    source_map = {
        "hd": {"origin": ["project", "hd"], "definition_stack": [], "leaf_id": "hd"},
        "dly": {"origin": ["project", "dly"], "definition_stack": [], "leaf_id": "dly"},
    }
    plan = bind_engineering(spec, design, source_map)
    assert not plan.is_legacy
    assert "hd" in plan.bound_receivers
    dec = plan.bound_receivers["hd"]
    assert dec.actual_model == "strong_lo_linear_v1"
    assert dec.calibration_status == "valid"
    assert "dly" in plan.bound_delays
    assert abs(plan.bound_delays["dly"]["deviation_s"] - 0.1e-9) < 1e-18
    assert plan.bound_delays["dly"]["nominal_slots"] == 3
    assert plan.source_paths["hd"]["origin"] == ["project", "hd"]
    assert plan.bound_delays["dly"]["source_path"]["origin"] == ["project", "dly"]
    assert plan.capabilities["sampled"]["available"] is True
    assert plan.capabilities["predictable_moments"]["available"] is True
    assert plan.capabilities["posterior"]["available"] is True
    assert plan.capabilities["feedforward"]["available"] is True
    assert plan.capabilities["internal_photocurrent"]["available"] is True
    assert len(plan.fingerprint) == 64
    assert plan.assumptions and any("合成参数" in a for a in plan.assumptions)

    # Layout-only changes do not affect the fingerprint.
    moved = copy.deepcopy(project)
    moved["layout"]["nodes"]["hd"] = {"name": "moved", "x": 999, "y": 123}
    moved["layout"]["view"]["zoom"] = 2.0
    plan_moved = bind_engineering(spec, parse_design(moved), source_map)
    assert plan_moved.fingerprint == plan.fingerprint

    # Physical parameter changes affect the fingerprint.
    changed = copy.deepcopy(project)
    changed["network"]["instances"][0]["params"]["alpha"] = [0.8, 0.0]
    plan_changed = bind_engineering(spec, parse_design(changed), source_map)
    assert plan_changed.fingerprint != plan.fingerprint

    # Roundtrip through engineering_project_v1 wrapper is lossless.
    packed = pack_engineering_project(project, doc["engineering"])
    assert packed["schema"] == "engineering_project_v1"
    project_back, eng_back = unpack_engineering_project(packed)
    assert project_back == project
    assert eng_back == doc["engineering"]
    # Plain optical export drops engineering silently only when requested empty.
    assert pack_engineering_project(project, None) == project


def test_reject_incompatible_chain() -> None:
    doc = _doc()
    design = parse_design(doc["project"])

    # Receiver bound to a non-detector (source) is rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["receivers"]["src"] = bad["receivers"].pop("hd")
    with pytest.raises(EngineeringError) as exc:
        bind_engineering(parse_engineering(bad), design, {})
    assert exc.value.code == "incompatible_chain"

    # Deleted target instance is rejected with location.
    bad = copy.deepcopy(doc["engineering"])
    bad["delays"] = {"gone": bad["delays"].pop("dly")}
    with pytest.raises(EngineeringError) as exc:
        bind_engineering(parse_engineering(bad), design, {})
    assert exc.value.code == "missing_target"
    assert "gone" in str(exc.value)

    # Unknown engineering version rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["version"] = "engineering_v9"
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(bad)
    assert exc.value.code == "unsupported_version"

    # Negative LO power rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["lo"]["power_w"] = -1e-3
    with pytest.raises(EngineeringError):
        parse_engineering(bad)

    # Non-finite value rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["lo"]["phase"] = float("nan")
    with pytest.raises(EngineeringError):
        parse_engineering(bad)

    # Wrong unit rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["delays"]["dly"]["unit"] = "m"
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(bad)
    assert exc.value.code == "invalid_unit"

    # Optical signal straight to ADC rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["receivers"]["hd"] = {"adc": {"bits": 8}}
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(bad)
    assert exc.value.code == "incompatible_chain"

    # Missing frequency response rejected for waveform chains.
    bad = copy.deepcopy(doc["engineering"])
    bad["receivers"]["hd"]["electronic"].pop("bandwidth_hz")
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(bad)
    assert exc.value.code == "missing_frequency_response"

    # Unknown top-level field rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["mystery"] = 1
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(bad)
    assert exc.value.code == "unsupported_field"

    # Duplicate / missing frequency or wavelength in LO rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["lo"].pop("wavelength_m")
    with pytest.raises(EngineeringError):
        parse_engineering(bad)
    # Non-monotonic window rejected.
    bad = copy.deepcopy(doc["engineering"])
    bad["windows"][0]["stop_s"] = 0.0
    with pytest.raises(EngineeringError):
        parse_engineering(bad)


def test_empty_is_legacy() -> None:
    doc = _doc()
    design = parse_design(doc["project"])
    for raw in (None, {}):
        spec = parse_engineering(raw)
        assert spec.is_empty
        plan = bind_engineering(spec, design, {})
        assert plan.is_legacy
        assert plan.fingerprint == ""
        assert plan.bound_receivers == {}
        assert plan.bound_delays == {}
        assert plan.capabilities["sampled"]["available"] is True
        assert plan.capabilities["posterior"]["available"] is False
        assert any(d["code"] == "legacy_no_engineering" for d in plan.diagnostics)
        # Legacy binding still records physical source paths.
        assert "hd" in plan.source_paths and "dly" in plan.source_paths


def test_engineering_does_not_import_lab() -> None:
    import cvsim.tdm.engineering as eng

    source = Path(eng.__file__).read_text(encoding="utf-8")
    assert "cvsim.lab" not in source


P7 = Path(__file__).parent / "fixtures" / "p7"


def _p7_doc() -> dict:
    return json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))


def test_adc_receiver_binding_strict_fields_and_fingerprint() -> None:
    doc = _p7_doc()
    design = parse_design(doc["project"])
    spec = parse_engineering(doc["engineering"])
    adc = spec.receivers["hd"]["adc"]
    assert adc == {
        "bits": 8,
        "vmin": -5.0,
        "vmax": 5.0,
        "encoding": "synthetic_equal_width",
        "thresholds": [],
        "saturation": True,
        "delivery_latency_s": 2e-9,
        "source": "synthetic",
    }
    plan = bind_engineering(spec, design, {})
    assert plan.bound_receivers["hd"].actual_model == "strong_lo_linear_v1"
    base_fp = plan.fingerprint
    assert len(base_fp) == 64

    # waveform/signal_kind/unit/adc are validated here, not by resolve_receiver.
    eng = copy.deepcopy(doc["engineering"])
    eng["receivers"]["hd"]["waveform"] = True
    eng["receivers"]["hd"]["signal_kind"] = "optical"
    plan_wave = bind_engineering(parse_engineering(eng), design, {})
    assert plan_wave.bound_receivers["hd"].actual_model == "strong_lo_linear_v1"

    # ADC parameters are part of the engineering fingerprint.
    changed_bits = copy.deepcopy(doc["engineering"])
    changed_bits["receivers"]["hd"]["adc"]["bits"] = 10
    assert bind_engineering(parse_engineering(changed_bits), design, {}).fingerprint != base_fp
    changed_latency = copy.deepcopy(doc["engineering"])
    changed_latency["receivers"]["hd"]["adc"]["delivery_latency_s"] = 0.0
    assert (
        bind_engineering(parse_engineering(changed_latency), design, {}).fingerprint != base_fp
    )
    changed_range = copy.deepcopy(doc["engineering"])
    changed_range["receivers"]["hd"]["adc"]["vmax"] = 10.0
    assert bind_engineering(parse_engineering(changed_range), design, {}).fingerprint != base_fp

    # Explicit device codebook is accepted when thresholds are valid.
    explicit = copy.deepcopy(doc["engineering"])
    explicit["receivers"]["hd"]["adc"]["encoding"] = "explicit_device_codebook"
    explicit["receivers"]["hd"]["adc"]["thresholds"] = [
        -5.0 + i * (10.0 / 256) for i in range(257)
    ]
    parsed = parse_engineering(explicit)
    assert len(parsed.receivers["hd"]["adc"]["thresholds"]) == 257
    assert bind_engineering(parsed, design, {}).bound_receivers["hd"]


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda c, a: c.pop("unit"), "missing_voltage_calibration"),
        (
            lambda c, a: c.__setitem__("unit", "normalized_quadrature"),
            "missing_voltage_calibration",
        ),
        (lambda c, a: c.__setitem__("unit", "A"), "missing_voltage_calibration"),
        (lambda c, a: c["electronic"].pop("transimpedance_ohm"), "missing_voltage_calibration"),
        (lambda c, a: c["pd_minus"].pop("responsivity_a_per_w"), "missing_voltage_calibration"),
        (lambda c, a: a.__setitem__("bits", True), "invalid_type"),
        (lambda c, a: a.__setitem__("bits", 8.0), "invalid_type"),
        (lambda c, a: a.__setitem__("bits", "8"), "invalid_type"),
        (lambda c, a: a.__setitem__("bits", 0), "invalid_value"),
        (lambda c, a: a.__setitem__("vmin", True), "invalid_type"),
        (lambda c, a: a.__setitem__("vmax", -5.0), "invalid_value"),
        (lambda c, a: a.__setitem__("vmin", float("nan")), "invalid_value"),
        (lambda c, a: a.__setitem__("mystery", 1), "unsupported_field"),
        (lambda c, a: a.pop("vmax"), "missing_field"),
        (lambda c, a: a.__setitem__("saturation", "yes"), "invalid_type"),
        (lambda c, a: a.__setitem__("delivery_latency_s", -1e-9), "invalid_value"),
        (lambda c, a: a.__setitem__("delivery_latency_s", True), "invalid_type"),
        (lambda c, a: a.__setitem__("encoding", "mystery"), "invalid_value"),
        (lambda c, a: a.__setitem__("thresholds", [-1.0, 1.0]), "invalid_value"),
        (lambda c, a: c.__setitem__("waveform", "yes"), "invalid_type"),
        (lambda c, a: c.__setitem__("signal_kind", 1), "invalid_type"),
    ],
)
def test_adc_receiver_rejects_invalid_fields(mutate, code: str) -> None:
    doc = _p7_doc()
    eng = copy.deepcopy(doc["engineering"])
    chain = eng["receivers"]["hd"]
    mutate(chain, chain["adc"])
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(eng)
    assert exc.value.code == code
    assert exc.value.location


def test_adc_explicit_codebook_threshold_validation() -> None:
    doc = _p7_doc()
    eng = copy.deepcopy(doc["engineering"])
    adc = eng["receivers"]["hd"]["adc"]
    adc["encoding"] = "explicit_device_codebook"
    # Wrong count.
    adc["thresholds"] = [-5.0, 0.0, 5.0]
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(eng)
    assert exc.value.code == "invalid_value"
    # Non-monotonic thresholds of correct length.
    adc["thresholds"] = [-5.0 + i * (10.0 / 256) for i in range(257)]
    adc["thresholds"][3] = adc["thresholds"][2]
    with pytest.raises(EngineeringError) as exc:
        parse_engineering(eng)
    assert exc.value.code == "invalid_value"
