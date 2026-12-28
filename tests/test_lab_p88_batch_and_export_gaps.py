"""P8.8 D-group gap tests for experiment_batch, experiment_export and experiment_analysis."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.lab.experiment_analysis import _json_safe as _analysis_json_safe
from cvsim.lab.experiment_batch import (
    BatchError,
    _finite_matrix,
    _finite_vector,
    _normalize_machines,
    _normalize_repeats,
    _normalize_settings,
    plan_batch,
)
from cvsim.lab.experiment_export import _surface_reason
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.network_io import parse_design

P4 = Path(__file__).resolve().parent / "fixtures" / "p4"


def _prepared() -> Any:
    raw = json.loads((P4 / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = 2
    return prepare_run(parse_design(raw), None)


def test_batch_normalizers_and_vector_matrix_validation() -> None:
    prepared = _prepared()

    # _normalize_machines accepts None, string, mapping and rejects invalid specs.
    assert _normalize_machines(None)[0].machine_id == "nominal"
    assert _normalize_machines("m-single")[0].machine_id == "m-single"
    mapped = _normalize_machines([{"machine_id": "m2", "version": 3}])
    assert mapped[0].machine_id == "m2" and mapped[0].version == 3
    for bad in (123, [], [{"snapshot": "not-a-snapshot"}]):
        with pytest.raises(BatchError) as exc:
            _normalize_machines(bad)
        assert exc.value.code == "invalid_machines"

    # _normalize_repeats accepts int or sorted unique sequence.
    assert _normalize_repeats(3) == (0, 1, 2)
    assert _normalize_repeats([2, 0, 1]) == (0, 1, 2)
    for bad in (0, True, [], [-1], [1, 1], "abc"):
        with pytest.raises(BatchError) as exc:
            _normalize_repeats(bad)
        assert exc.value.code == "invalid_repeats"

    # _normalize_settings validates setting_names and PreparedRun presence.
    prep, idxs = _normalize_settings(prepared)
    assert prep is prepared and len(idxs) >= 1
    first_name = prepared.setting_runs[0].name
    _, named_idxs = _normalize_settings({"prepared": prepared, "settings": [first_name]})
    assert named_idxs == (0,)
    for bad, code in (
        ("not-prepared", "invalid_settings"),
        ({"prepared": prepared, "settings": "bad"}, "invalid_settings"),
        ({"prepared": prepared, "settings": ["ghost"]}, "unknown_setting"),
        ({"prepared": prepared, "settings": [first_name, first_name]}, "invalid_settings"),
        ({"prepared": prepared, "settings": []}, "invalid_settings"),
    ):
        with pytest.raises(BatchError) as exc:
            _normalize_settings(bad)
        assert exc.value.code == code

    # plan_batch requires frozen MachineSnapshot instances; bare strings are rejected.
    with pytest.raises(BatchError) as exc:
        plan_batch(["m1", "m2"], 2, prepared)
    assert exc.value.code == "invalid_machines"

    # _finite_vector and _finite_matrix handle None, non-finite and shape/type errors.
    assert _finite_vector(None, 2, "v") is None
    assert _finite_vector([1.0, float("nan")], 2, "v") is None
    np.testing.assert_allclose(_finite_vector([1.0, -2.0], 2, "v"), np.array([1.0, -2.0]))
    for bad in ("abc", ["x"], [[1.0]], [1.0, 2.0, 3.0]):
        with pytest.raises(BatchError) as exc:
            _finite_vector(bad, 2, "v")
        assert exc.value.code == "invalid_record"

    assert _finite_matrix(None, 2, "m") is None
    assert _finite_matrix([[1.0, float("inf")], [0.0, 1.0]], 2, "m") is None
    np.testing.assert_allclose(
        _finite_matrix([[1.0, 0.0], [0.0, 2.0]], 2, "m"), np.diag([1.0, 2.0])
    )
    for bad in ("abc", [[1.0, 2.0]], [[1.0]]):
        with pytest.raises(BatchError) as exc:
            _finite_matrix(bad, 2, "m")
        assert exc.value.code == "invalid_record"


def test_analysis_json_safe_and_export_surface_reason() -> None:
    assert _analysis_json_safe(np.float64(2.5)) == 2.5
    assert _analysis_json_safe({"k": [np.int64(3), 1 + 2j]}) == {"k": [3, {"re": 1.0, "im": 2.0}]}
    assert _analysis_json_safe(Path("x/y")) == Path("x/y")

    # _surface_reason compares unit, calibration_version and reference_plane.
    full = {"unit": "V", "calibration_version": "c1", "reference_plane": "pd"}
    assert _surface_reason(full, full) is None
    assert _surface_reason({}, full) == "unit_missing"
    assert _surface_reason({**full, "unit": "A"}, full) == "unit_mismatch"
    assert _surface_reason({**full, "calibration_version": None}, full) == "calibration_missing"
    assert _surface_reason({**full, "calibration_version": "c2"}, full) == "calibration_mismatch"
    assert _surface_reason({**full, "reference_plane": None}, full) == "reference_plane_missing"
    assert _surface_reason({**full, "reference_plane": "lo"}, full) == "reference_plane_mismatch"
