"""P8.8 D-group gap tests for cvsim.tdm.machine and cvsim.tdm.component_models."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from cvsim.tdm.component_models import (
    _convert,
    _is_zeroish,
    _lenient_leaf_params,
    _review_calibration,
)
from cvsim.tdm.machine import (
    MachineError,
    _apply_calibration,
    _as_complex_pair,
    _distribution_offset,
)


def test_component_models_convert_zeroish_and_review_calibration() -> None:
    assert _convert(0.5, None) == 0.5
    assert _convert(0.5, {"kind": "identity"}) == 0.5
    assert _convert(10.0, {"kind": "db_to_transmissivity"}) == pytest.approx(0.1, rel=1e-12)
    assert _convert(180.0, {"kind": "deg_to_rad"}) == pytest.approx(math.pi, rel=1e-12)
    assert _convert(math.pi, {"kind": "rad_to_deg"}) == pytest.approx(180.0, rel=1e-12)
    with pytest.raises(ValueError, match="unsupported conversion"):
        _convert(1.0, {"kind": "mystery"})

    assert _is_zeroish(False) is True
    assert _is_zeroish(True) is False
    assert _is_zeroish(0.0) is True
    assert _is_zeroish(1e-9) is False
    assert _is_zeroish("none") is True
    assert _is_zeroish("0.5") is False
    assert _is_zeroish([0]) is False

    definition = SimpleNamespace(
        instances=[
            {"id": "l1", "kind": "loss", "params": {"T": 0.9}},
            {"id": "p1", "kind": "phase", "params": {"theta": 0.25}},
        ],
        parameters=[
            {
                "name": "att_db",
                "target": {"path": ["l1"], "field": "T"},
                "conversion": {"kind": "db_to_transmissivity"},
            },
            {
                "name": "skip_map",
                "target": {"path": ["p1"], "field": "theta"},
                "conversion": {"kind": "identity"},
            },
            {
                "name": "bad_num",
                "target": {"path": ["p1"], "field": "theta"},
                "conversion": {"kind": "deg_to_rad"},
            },
        ],
        parameter_evidence={
            "ev1": {"calibration_version": "v2", "dependencies": ["cal1"]},
            "skip": "not-a-map",
            "no_ver": {},
        },
    )
    leaf = _lenient_leaf_params(
        definition,
        {"att_db": 3.0, "skip_map": {"$readout": "hd"}, "bad_num": "not-num"},
    )
    assert leaf["l1"]["T"] == pytest.approx(10.0 ** (-0.3), rel=1e-12)

    review = _review_calibration(
        definition,
        effective_params={"theta": 0.5},
        leaf_params=leaf,
        calibration=[
            {
                "id": "cal1",
                "version": "v1",
                "depends_on": [
                    "instance:missing",
                    "param:ghost",
                    "field:l1.nope",
                    "field:no_such_field",
                ],
                "conditions": {
                    "internal_loss": "zero",
                    "total_loss": 0.1,
                    "efficiency": 0.9,
                    "theta": 0.1,
                },
            }
        ],
    )
    assert len(review) == 1
    reasons = set(review[0]["reasons"])
    assert "calibration_version_mismatch:ev1" in reasons
    assert "missing_dependency:instance:missing" in reasons
    assert "missing_dependency:param:ghost" in reasons
    assert "missing_dependency:field:l1.nope" in reasons
    assert "missing_dependency:field:no_such_field" in reasons
    assert "internal_loss_conflicts:internal_loss" in reasons
    assert "internal_loss_conflicts:total_loss" in reasons
    assert "explicit_loss_conflicts_total_efficiency:efficiency" in reasons
    assert "condition_mismatch:theta" in reasons


def test_machine_complex_pair_distributions_and_calibrations() -> None:
    assert _as_complex_pair(1 - 2j, "k") == [1.0, -2.0]
    assert _as_complex_pair([0.5, -0.5], "k") == [0.5, -0.5]
    for bad_pair in (1.5, "bad", [1.0]):
        with pytest.raises(MachineError) as exc:
            _as_complex_pair(bad_pair, "k")
        assert exc.value.code == "invalid_parameter_type"

    # Fixed / zero / none distribution offsets for real & complex.
    assert _distribution_offset(
        {"kind": "fixed", "value": 0.2},
        param_spec={"type": "real"},
        key="p.x",
        master_seed=1,
        machine_index=0,
        machine_id="m0",
    ) == pytest.approx(0.2)
    assert _distribution_offset(
        {"kind": "zero", "offset": [0.1, -0.2]},
        param_spec={"type": "complex"},
        key="p.a",
        master_seed=1,
        machine_index=0,
        machine_id="m0",
    ) == [0.1, -0.2]

    # Deterministic normal & uniform draws isolate different machine indices.
    d_n0 = _distribution_offset(
        {"kind": "normal", "mean": 0.0, "std": 0.1},
        param_spec={"type": "real"},
        key="p.x",
        master_seed=7,
        machine_index=0,
        machine_id="m0",
    )
    d_n1 = _distribution_offset(
        {"kind": "normal", "mean": 0.0, "std": 0.1},
        param_spec={"type": "real"},
        key="p.x",
        master_seed=7,
        machine_index=1,
        machine_id="m1",
    )
    assert d_n0 != d_n1

    dc = _distribution_offset(
        {"kind": "normal", "mean": [0.0, 0.0], "std": 0.1},
        param_spec={"type": "complex"},
        key="p.a",
        master_seed=7,
        machine_index=0,
        machine_id="m0",
    )
    assert isinstance(dc, list) and len(dc) == 2

    du = _distribution_offset(
        {"kind": "uniform", "low": -0.5, "high": 0.5, "bounds": [-1.0, 1.0]},
        param_spec={"type": "real"},
        key="p.u",
        master_seed=7,
        machine_index=0,
        machine_id="m0",
    )
    assert -0.5 <= du <= 0.5

    # Distribution validation rejections.
    for dist, pspec, code in (
        ({"kind": "normal", "std": 0.1}, {"type": "integer"}, "invalid_distribution"),
        ({"kind": "normal", "std": -1.0}, {"type": "real"}, "invalid_distribution"),
        ({"kind": "uniform", "low": 2.0, "high": 1.0}, {"type": "real"}, "invalid_distribution"),
        ({"kind": "cauchy"}, {"type": "real"}, "invalid_distribution"),
        (
            {"kind": "uniform", "low": 0.0, "high": 1.0, "bounds": [0.0]},
            {"type": "real"},
            "invalid_distribution",
        ),
        (
            {"kind": "uniform", "low": 2.0, "high": 3.0, "bounds": [0.0, 1.0]},
            {"type": "real"},
            "machine_parameter_out_of_bounds",
        ),
    ):
        with pytest.raises(MachineError) as exc:
            _distribution_offset(
                dist,
                param_spec=pspec,
                key="p.x",
                master_seed=1,
                machine_index=0,
                machine_id="m0",
            )
        assert exc.value.code == code

    # Calibration matrix: replacement, correction, scale, version filter, invalid & conflicts.
    val, rec, path = _apply_calibration(
        key="hd.phi",
        instance="hd",
        base=0.1,
        nominal=0.1,
        complex_type=False,
        calibrations={
            "hd.phi": [
                {"kind": "correction", "value": 0.2, "independent": True, "version": "v1"},
                {"kind": "scale", "value": 2.0, "independent": True, "version": "v1"},
                {"kind": "replacement", "value": 9.0, "version": "v2"},
                {"kind": "replacement", "value": 8.0, "valid": False, "version": "v1"},
            ]
        },
        calibration_version="v1",
        param_names={"phi"},
    )
    assert val == pytest.approx((0.1 + 0.2) * 2.0, rel=1e-12)
    assert rec is not None and len(rec["applied"]) == 2
    assert len(path) == 2

    cval, _, _ = _apply_calibration(
        key="src.alpha",
        instance="src",
        base=[1.0, 2.0],
        nominal=[1.0, 2.0],
        complex_type=True,
        calibrations={
            "src.alpha": [
                {"kind": "correction", "value": [0.5, -0.5], "independent": True},
                {"kind": "scale", "value": [2.0, 1.0], "independent": True},
            ]
        },
        calibration_version=None,
        param_names={"alpha"},
    )
    assert cval == [3.0, 1.5]

    cval_rep, _, _ = _apply_calibration(
        key="src.alpha",
        instance="src",
        base=[1.0, 2.0],
        nominal=[1.0, 2.0],
        complex_type=True,
        calibrations={"src.alpha": {"kind": "replacement", "value": [0.0, 1.0]}},
        calibration_version=None,
        param_names={"alpha"},
    )
    assert cval_rep == [0.0, 1.0]

    for cals, expected_code in (
        ({"hd.phi": "bad"}, "invalid_calibration"),
        ({"hd.phi": {"kind": "unknown", "value": 1.0}}, "invalid_calibration"),
        ({"hd.phi": {"kind": "correction", "value": 0.1}}, "calibration_not_independent"),
        (
            {"hd.phi": {"kind": "replacement", "value": 0.1, "replaces": "hd.phi"}},
            "calibration_conflict",
        ),
        (
            {
                "hd.phi": [
                    {"kind": "correction", "value": 0.1, "independent": True},
                    {"kind": "replacement", "value": 0.2},
                ]
            },
            "calibration_conflict",
        ),
        (
            {
                "hd.phi": [
                    {"kind": "replacement", "value": 0.2},
                    {"kind": "correction", "value": 0.1, "independent": True},
                ]
            },
            "calibration_conflict",
        ),
    ):
        with pytest.raises(MachineError) as exc:
            _apply_calibration(
                key="hd.phi",
                instance="hd",
                base=0.1,
                nominal=0.1,
                complex_type=False,
                calibrations=cals,
                calibration_version=None,
                param_names={"phi"},
            )
        assert exc.value.code == expected_code

    # Alias conflict on loss/efficiency double counting.
    with pytest.raises(MachineError) as exc:
        _apply_calibration(
            key="att.T",
            instance="att",
            base=0.9,
            nominal=0.9,
            complex_type=False,
            calibrations={
                "att.T": {"kind": "replacement", "value": 0.8},
                "att.efficiency": {"value": 0.9},
            },
            calibration_version=None,
            param_names={"T"},
        )
    assert exc.value.code == "calibration_conflict"
