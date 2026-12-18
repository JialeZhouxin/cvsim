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
