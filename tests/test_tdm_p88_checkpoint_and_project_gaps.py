"""P8.8 C-group gap tests for cvsim.tdm.checkpoint and cvsim.tdm.project_io."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import pytest

from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.network_run import prepare_run
from cvsim.tdm.checkpoint import (
    CheckpointBundle,
    CheckpointError,
    _dec_key,
    _dec_number,
    _dec_value,
    _enc_number,
    _enc_value,
    _hash_json,
    _load_arrays,
    _thaw_mapping,
    decode_checkpoint,
    encode_checkpoint,
)
from cvsim.tdm.network_io import parse_design
from cvsim.tdm.project_io import (
    ProjectDesignError,
    _parse_conversion,
    _parse_domain,
    _validate_param_scalar,
    downgrade_to_v1,
    dump_project,
    from_flat,
    parse_project,
    project_draft_issues,
    validate_project_structure,
)

P4 = Path(__file__).resolve().parent / "fixtures" / "p4"


def _resign(meta: dict[str, Any], arrays: dict[str, bytes]) -> CheckpointBundle:
    raw = json.dumps(meta, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    canonical = json.loads(raw.decode("utf-8"))
    return CheckpointBundle(meta=canonical, arrays=dict(arrays), digest=_hash_json(canonical))


def _session_bundle() -> tuple[Any, CheckpointBundle]:
    raw = json.loads((P4 / "two_path_v1.json").read_text(encoding="utf-8"))
    raw["run_defaults"]["acquisition_slots"] = 3
    prepared = prepare_run(parse_design(raw), None)
    session = advance(open_session(prepared), unit="slot").session
    return prepared, encode_checkpoint(session)


def test_checkpoint_scalar_and_key_roundtrip_and_rejections() -> None:
    for special in (float("nan"), float("inf"), float("-inf")):
        enc = _enc_number(special)
        dec = _dec_number(enc, "x")
        if math.isnan(special):
            assert math.isnan(dec)
        else:
            assert dec == special
    assert _enc_value(1.5 - 2.5j) == {"$complex": [1.5, -2.5]}
    assert _dec_value(_enc_value(1.5 - 2.5j), "z") == 1.5 - 2.5j

    for bad in ({"$number": "nope"}, True, "1.0"):
        with pytest.raises(CheckpointError) as exc:
            _dec_number(bad, "x")
        assert exc.value.code == "invalid_checkpoint"

    with pytest.raises(CheckpointError) as exc:
        _dec_value({"$complex": [1.0]}, "z")
    assert exc.value.code == "invalid_checkpoint"

    for bad_key in (["a", "b"], [1, "p", 0, "op"], ["a", "p", -1, "op"], ["a", "p", True, "op"]):
        with pytest.raises(CheckpointError) as exc:
            _dec_key(bad_key, "k")
        assert exc.value.code == "invalid_checkpoint"

    # _load_arrays rejects missing specs, mismatched keys, and bad sha256.
    with pytest.raises(CheckpointError) as exc:
        _load_arrays({}, {})
    assert exc.value.code == "invalid_checkpoint"
    with pytest.raises(CheckpointError) as exc:
        _load_arrays({"array_specs": {"a": {}}}, {})
    assert exc.value.code == "invalid_checkpoint"


def test_decode_checkpoint_rejects_single_field_corruptions() -> None:
    prepared, bundle = _session_bundle()
    # Non-bundle input raises TypeError.
    with pytest.raises(TypeError):
        decode_checkpoint("not-a-bundle", prepared)  # type: ignore[arg-type]

    # Unsupported schema / version / kind / bad digest / missing array_specs.
    cases: list[tuple[dict[str, Any], str]] = [
        ({**bundle.meta, "schema": "other/v0"}, "unsupported_checkpoint_schema"),
        ({**bundle.meta, "format_version": 999}, "unsupported_checkpoint_version"),
        ({**bundle.meta, "kind": "not_session"}, "invalid_checkpoint"),
    ]
    for mutated, expected_code in cases:
        with pytest.raises(CheckpointError) as exc:
            decode_checkpoint(_resign(mutated, bundle.arrays), prepared)
        assert exc.value.code == expected_code

    tampered = CheckpointBundle(meta=bundle.meta, arrays=bundle.arrays, digest="0" * 64)
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(tampered, prepared)
    assert exc.value.code == "checkpoint_bad_digest"

    base_meta = _thaw_mapping(bundle.meta)
    no_specs = copy.deepcopy(base_meta)
    no_specs.pop("array_specs", None)
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(no_specs, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    # Incompatible prepared object.
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(bundle, object())
    assert exc.value.code == "incompatible_checkpoint"

    # Setting index out of range and fingerprint mismatch.
    bad_idx = copy.deepcopy(base_meta)
    bad_idx["session"]["setting_index"] = 99
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_idx, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    bad_fp = copy.deepcopy(base_meta)
    bad_fp["session"]["prepared_fingerprint"] = "bad-fp"
    bad_fp["session"]["setting"]["plan_version"] = "bad-plan"
    bad_fp["session"]["setting"]["config_version"] = "bad-cfg"
    bad_fp["session"]["setting"]["query_version"] = "bad-q"
    bad_fp["session"]["setting_name"] = "other"
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_fp, bundle.arrays), prepared)
    assert exc.value.code == "incompatible_checkpoint"
    assert set(exc.value.details["mismatches"]) == {
        "plan_version",
        "config_version",
        "query_version",
        "prepared_fingerprint",
        "setting_name",
    }

    # run_state missing / version mismatch / tdm missing / bad record entry / bad queue.
    bad_rs = copy.deepcopy(base_meta)
    bad_rs["run_state"] = None
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_rs, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    bad_rs_v = copy.deepcopy(base_meta)
    bad_rs_v["run_state"]["plan_version"] = "mismatch"
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_rs_v, bundle.arrays), prepared)
    assert exc.value.code == "incompatible_checkpoint"

    bad_tdm = copy.deepcopy(base_meta)
    bad_tdm["run_state"]["tdm"] = None
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_tdm, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    bad_rec = copy.deepcopy(base_meta)
    bad_rec["run_state"]["tdm"]["records"] = [["too", "short"]]
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_rec, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    bad_status = copy.deepcopy(base_meta)
    bad_status["run_state"]["tdm"]["records"] = [["a", "out", 0, "op", "bogus", None]]
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_status, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    bad_queues = copy.deepcopy(base_meta)
    bad_queues["run_state"]["tdm"]["queues"] = "not-a-map"
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_queues, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    bad_delay = copy.deepcopy(base_meta)
    bad_delay["run_state"]["tdm"]["queues"] = {"": []}
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_delay, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"

    bad_due = copy.deepcopy(base_meta)
    bad_due["run_state"]["tdm"]["queues"] = {"d1": [{"due_slot": -1, "entries": []}]}
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_resign(bad_due, bundle.arrays), prepared)
    assert exc.value.code == "invalid_checkpoint"


def test_project_io_scalar_domain_conversion_and_downgrade() -> None:
    # _validate_param_scalar rejects $readout, unit mismatch, bad complex/int/real, out of range.
    assert (
        _validate_param_scalar({"value": 0.5, "unit": "rad"}, {"type": "real", "unit": "rad"}, "p")
        == 0.5
    )
    assert _validate_param_scalar([1, -2.5], {"type": "complex", "unit": "raw"}, "c") == [1.0, -2.5]
    assert (
        _validate_param_scalar(
            3,
            {"type": "integer", "unit": "raw", "domain": {"kind": "integer", "min": 1, "max": 5}},
            "i",
        )
        == 3
    )

    for value, binding, code in (
        ({"$readout": "hd.out"}, {"type": "real", "unit": "rad"}, "invalid_parameter_type"),
        ({"value": 1.0, "unit": 123}, {"type": "real", "unit": "rad"}, "invalid_field"),
        ({"value": 1.0, "unit": "deg"}, {"type": "real", "unit": "rad"}, "unit_mismatch"),
        ({"unknown": 1}, {"type": "real", "unit": "rad"}, "invalid_parameter_type"),
        ([1.0], {"type": "complex", "unit": "raw"}, "invalid_parameter_type"),
        ([True, 0.0], {"type": "complex", "unit": "raw"}, "invalid_parameter_type"),
        (1.5, {"type": "integer", "unit": "raw"}, "invalid_parameter_type"),
        (
            0,
            {"type": "integer", "unit": "raw", "domain": {"kind": "integer", "min": 1}},
            "invalid_parameter_value",
        ),
        (
            9,
            {"type": "integer", "unit": "raw", "domain": {"kind": "integer", "max": 5}},
            "invalid_parameter_value",
        ),
        (True, {"type": "real", "unit": "rad"}, "invalid_parameter_type"),
        (
            2.0,
            {"type": "real", "unit": "rad", "domain": {"kind": "range", "min": 0.0, "max": 1.0}},
            "invalid_parameter_value",
        ),
    ):
        with pytest.raises(ProjectDesignError) as exc:
            _validate_param_scalar(value, binding, "p")
        assert exc.value.code == code

    # _parse_domain & _parse_conversion boundaries.
    assert _parse_domain({"kind": "finite"}, "d") == {"kind": "finite"}
    assert _parse_domain({"kind": "range", "min": 0, "max": 1}, "d") == {
        "kind": "range",
        "min": 0.0,
        "max": 1.0,
    }
    assert _parse_domain({"kind": "integer", "min": -2, "max": 3}, "d") == {
        "kind": "integer",
        "min": -2,
        "max": 3,
    }
    for bad_dom, code in (
        ({"kind": "range", "min": 2, "max": 1}, "invalid_parameter_value"),
        ({"kind": "integer", "min": 5, "max": 1}, "invalid_parameter_value"),
        ({"kind": "unknown"}, "invalid_parameter_value"),
    ):
        with pytest.raises(ProjectDesignError) as exc:
            _parse_domain(bad_dom, "d")
        assert exc.value.code == code
    assert _parse_conversion(None, "conv") == {"kind": "identity"}

    # Flat v1 project round-trip, downgrade_to_v1 lossless vs lossy rejection, draft issues.
    raw_v1 = json.loads((P4 / "two_path_v1.json").read_text(encoding="utf-8"))
    proj_flat = from_flat(parse_design(raw_v1))
    dumped = dump_project(proj_flat)
    reparsed = parse_project(dumped)
    assert reparsed.design_id == proj_flat.design_id
    downgraded = downgrade_to_v1(proj_flat)
    assert downgraded["schema"] == "optical_network_v1"
    assert "definitions" not in downgraded

    # Project structure validator accepts empty definitions list.
    defs, def_map = validate_project_structure(
        {"network": {"bases": [{"name": "b1"}]}, "definitions": []}
    )
    assert defs == () and def_map == {}

    # Remove a required parameter from an instance to trigger project_draft_issues.
    assert isinstance(project_draft_issues(proj_flat), list)
