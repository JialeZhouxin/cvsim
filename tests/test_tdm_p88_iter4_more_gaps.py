"""P8.8 iter4 gap tests for engineering, hierarchy, runtime SlotInputs and moments."""

from __future__ import annotations

import math

import pytest

from cvsim.tdm.engineering import (
    ENGINEERING_VERSION_V2,
    PROJECT_SCHEMA,
    PROJECT_SCHEMA_V2,
    EngineeringError,
    unpack_engineering_project,
    unpack_signal_project,
)
from cvsim.tdm.hierarchy import ProjectFlattenError, _convert_value
from cvsim.tdm.runtime import SlotInputs


def test_engineering_unpack_v1_and_v2_rejections() -> None:
    with pytest.raises(EngineeringError):
        unpack_engineering_project("bad")  # type: ignore[arg-type]
    with pytest.raises(EngineeringError) as exc:
        unpack_engineering_project({"schema": PROJECT_SCHEMA_V2})
    assert exc.value.code == "unsupported_version"
    assert unpack_engineering_project({"schema": "other"}) == ({"schema": "other"}, None)
    with pytest.raises(EngineeringError):
        unpack_engineering_project({"schema": PROJECT_SCHEMA, "project": None})

    with pytest.raises(EngineeringError):
        unpack_signal_project("bad")  # type: ignore[arg-type]
    with pytest.raises(EngineeringError) as exc:
        unpack_signal_project({"schema": "bogus/v9"})
    assert exc.value.code == "unsupported_version"
    with pytest.raises(EngineeringError) as exc:
        unpack_signal_project({"schema": PROJECT_SCHEMA_V2, "extra": 1})
    assert exc.value.code == "unsupported_field"
    with pytest.raises(EngineeringError):
        unpack_signal_project({"schema": PROJECT_SCHEMA_V2, "project": None})
    with pytest.raises(EngineeringError):
        unpack_signal_project({"schema": PROJECT_SCHEMA_V2, "project": {}, "engineering": None})
    with pytest.raises(EngineeringError) as exc:
        unpack_signal_project(
            {"schema": PROJECT_SCHEMA_V2, "project": {}, "engineering": {"version": "v0"}}
        )
    assert exc.value.code == "unsupported_version"
    with pytest.raises(EngineeringError) as exc:
        unpack_signal_project(
            {
                "schema": PROJECT_SCHEMA_V2,
                "project": {},
                "engineering": {"version": ENGINEERING_VERSION_V2},
            }
        )
    assert exc.value.code == "missing_field"


def test_hierarchy_convert_value_matrix() -> None:
    assert _convert_value(0.5, {"kind": "identity"}) == 0.5
    assert _convert_value(10.0, {"kind": "db_to_transmissivity"}) == pytest.approx(0.1)
    assert _convert_value(90.0, {"kind": "deg_to_rad"}) == pytest.approx(math.pi / 2)
    assert _convert_value(math.pi / 2, {"kind": "rad_to_deg"}) == pytest.approx(90.0)
    with pytest.raises(ProjectFlattenError) as exc:
        _convert_value([1.0, 2.0], {"kind": "deg_to_rad"})
    assert exc.value.code == "invalid_parameter_type"
    with pytest.raises(ProjectFlattenError) as exc:
        _convert_value(1.0, {"kind": "mystery"})
    assert exc.value.code == "unsupported_conversion"


def test_runtime_slot_inputs_normalization_and_rejections() -> None:
    si = SlotInputs(
        slot=2,
        phase_increments={
            ("pm1", "theta"): 0.1,
            "pm2.phi": 0.2,
            "pm3": {"psi": 0.3},
        },
        lo_phases={"hd1": 0.4},
        lo_phase=0.5,
    )
    assert si.targets == {("pm1", "theta"): 0.1, ("pm2", "phi"): 0.2, ("pm3", "psi"): 0.3}
    assert si.lo_phases["hd1"] == 0.4
    assert si.lo_phase == 0.5

    for kwargs in (
        {"slot": -1},
        {"slot": True},
        {"phase_increments": "bad"},
        {"phase_increments": {("a", "b"): {"nested": 1}}},
        {"phase_increments": {"a.b": {"nested": 1}}},
        {"phase_increments": {"nodot": 0.1}},
        {"phase_increments": {123: 0.1}},
        {"phase_increments": {".theta": 0.1}},
        {"phase_increments": {"pm.theta": True}},
        {"phase_increments": {"pm.theta": float("nan")}},
        {"lo_phases": "bad"},
        {"lo_phases": {"hd": True}},
        {"lo_phases": {"hd": float("inf")}},
        {"lo_phase": True},
        {"lo_phase": float("nan")},
    ):
        with pytest.raises(ValueError):
            SlotInputs(**kwargs)  # type: ignore[arg-type]
