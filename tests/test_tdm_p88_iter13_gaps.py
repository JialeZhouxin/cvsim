"""P8.8 iter13: 补充 network.validate_readout_ref、experiment_session._setting_index、
budget.estimate_engineering_components 与 project_io._parse_definitions 的校验分支测试。"""

from __future__ import annotations

import pytest

from cvsim.lab.experiment_session import SessionError, _setting_index
from cvsim.tdm.budget import estimate_engineering_components
from cvsim.tdm.errors import NetworkError, RunError
from cvsim.tdm.network import Instance, ReadoutRef, validate_readout_ref
from cvsim.tdm.project_io import (
    ProjectDesignError,
    _parse_definitions,
    _parse_parameters,
    parse_project,
    validate_project_structure,
)


def _make_target() -> Instance:
    return Instance(id="ps1", kind="phase_shift", params={"phi": 0.0}, ports=())


def test_validate_readout_ref_rejects_invalid_domains() -> None:
    target = _make_target()
    # 合法边界
    validate_readout_ref(
        ReadoutRef(
            instance="r0",
            visible_after=0,
            control_delay=0,
            gain=1.0,
            offset=0.0,
            initial=None,
        ),
        target=target,
        param="phi",
    )
    validate_readout_ref(
        ReadoutRef(
            instance="r0",
            visible_after=1,
            control_delay=2,
            gain=1.5,
            offset=-0.25,
            initial=0.1,
        ),
        target=target,
        param="phi",
    )

    with pytest.raises(NetworkError) as exc:
        validate_readout_ref(
            ReadoutRef(instance="r0", visible_after=-1, control_delay=0),
            target=target,
            param="phi",
        )
    assert exc.value.reason == "invalid_readout_visibility"

    with pytest.raises(NetworkError) as exc:
        validate_readout_ref(
            ReadoutRef(instance="r0", visible_after=True, control_delay=0),  # type: ignore[arg-type]
            target=target,
            param="phi",
        )
    assert exc.value.reason == "invalid_readout_visibility"

    with pytest.raises(NetworkError) as exc:
        validate_readout_ref(
            ReadoutRef(instance="r0", visible_after=0, control_delay=-1),
            target=target,
            param="phi",
        )
    assert exc.value.reason == "invalid_control_delay"

    with pytest.raises(NetworkError) as exc:
        validate_readout_ref(
            ReadoutRef(instance="r0", visible_after=0, control_delay=0, gain=float("inf")),
            target=target,
            param="phi",
        )
    assert exc.value.reason == "invalid_readout_scale"

    with pytest.raises(NetworkError) as exc:
        validate_readout_ref(
            ReadoutRef(instance="r0", visible_after=0, control_delay=0, offset=float("nan")),
            target=target,
            param="phi",
        )
    assert exc.value.reason == "invalid_readout_scale"

    with pytest.raises(NetworkError) as exc:
        validate_readout_ref(
            ReadoutRef(instance="r0", visible_after=0, control_delay=0, initial=float("inf")),
            target=target,
            param="phi",
        )
    assert exc.value.reason == "invalid_readout_initial"


class _FakeSettingRun:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakePrepared:
    def __init__(self, names: list[str]) -> None:
        self.setting_runs = tuple(_FakeSettingRun(n) for n in names)


def test_setting_index_variants_and_errors() -> None:
    prepared = _FakePrepared(["s0", "s1"])
    assert _setting_index(prepared, {}) == 0  # type: ignore[arg-type]
    assert _setting_index(prepared, {"setting": 1}) == 1  # type: ignore[arg-type]
    assert _setting_index(prepared, {"setting": "s1"}) == 1  # type: ignore[arg-type]
    assert _setting_index(prepared, {"setting_index": 1}) == 1  # type: ignore[arg-type]
    assert _setting_index(prepared, {"setting": None, "setting_index": None}) == 0  # type: ignore[arg-type]

    for bad_start, expected_code in (
        ({"setting": 2}, "unknown_setting"),
        ({"setting": -1}, "unknown_setting"),
        ({"setting": "missing"}, "unknown_setting"),
        ({"setting": True}, "invalid_start"),
        ({"setting_index": True}, "unknown_setting"),
        ({"setting_index": 5}, "unknown_setting"),
    ):
        with pytest.raises(SessionError) as exc:
            _setting_index(prepared, bad_start)  # type: ignore[arg-type]
        assert exc.value.code == expected_code


def test_estimate_engineering_components_validations() -> None:
    res = estimate_engineering_components(
        slots=4,
        channels=2,
        points_per_slot=3,
        retain_waveforms=True,
        filter_tail_samples=2,
        filter_delay_samples=1,
        chunk_slots=2,
        sqlite_log_bytes_per_slot=100,
        mode_bytes=16,
        cross_moment_bytes=8,
        container_bytes=4,
    )
    # 独立核算关键字段：points = 4 * 2 * 3 = 24
    # waveform_columns = 24 * (8 + 8 + 2 + 1) = 456; block_meta = 4 * 2 * 40 = 320
    assert res["archive_bytes"] == 456 + 320
    assert res["sqlite_log_bytes"] == 400
    assert res["archive_store_bytes"] == 2 * (456 + 320)

    res_no_retain = estimate_engineering_components(slots=0, retain_waveforms=False)
    assert res_no_retain["archive_bytes"] == 0
    assert res_no_retain["archive_store_bytes"] == 0

    for kwargs in (
        {"slots": -1},
        {"slots": True},
        {"slots": 1, "channels": 0},
        {"slots": 1, "points_per_slot": 0},
        {"slots": 1, "chunk_slots": 0},
        {"slots": 1, "filter_tail_samples": -1},
        {"slots": 1, "filter_delay_samples": -1},
    ):
        with pytest.raises(RunError):
            estimate_engineering_components(**kwargs)


def test_parse_definitions_error_branches() -> None:
    base_inst = [{"id": "s1", "kind": "squeezed", "params": {"r": 0.5}}]

    def _run(raw_def: dict) -> str:
        with pytest.raises(ProjectDesignError) as exc:
            _parse_definitions([raw_def], bases={"discrete_orthogonal"})
        return exc.value.code

    assert (
        _run({"definition_id": "d1", "version": 1, "content_hash": 123, "instances": base_inst})
        == "invalid_field"
    )
    assert _run({"definition_id": "d1", "version": 1, "instances": []}) == "invalid_field"
    assert (
        _run(
            {
                "definition_id": "d1",
                "version": 1,
                "instances": [
                    {"id": "a", "kind": "vacuum", "params": {}},
                    {"id": "a", "kind": "vacuum", "params": {}},
                ],
            }
        )
        == "duplicate_instance_id"
    )
    assert (
        _run(
            {
                "definition_id": "d1",
                "version": 1,
                "instances": [{"id": "c1", "kind": "component", "definition_id": "sub"}],
            }
        )
        == "invalid_field"
    )
    vac_inst = [{"id": "v1", "kind": "vacuum", "params": {}}]
    assert (
        _run({"definition_id": "d1", "version": 1, "instances": vac_inst, "models": []})
        == "invalid_field"
    )
    assert (
        _run({"definition_id": "d1", "version": 1, "instances": vac_inst, "models": ["nope"]})
        == "unsupported_model"
    )
    assert (
        _run(
            {
                "definition_id": "d1",
                "version": 1,
                "instances": vac_inst,
                "models": ["per_device", "per_device"],
            }
        )
        == "invalid_field"
    )
    assert (
        _run(
            {
                "definition_id": "d1",
                "version": 1,
                "instances": vac_inst,
                "models": ["mzi_equivalent"],
            }
        )
        == "invalid_field"
    )
    assert (
        _run(
            {
                "definition_id": "d1",
                "version": 1,
                "content_hash": "deadbeef",
                "instances": vac_inst,
            }
        )
        == "definition_hash_mismatch"
    )


def test_parse_parameters_and_parse_project_error_branches() -> None:
    from cvsim.tdm.catalog import LIBRARY_VERSION, device_catalog

    catalog = device_catalog()["devices"]
    leaf_inst = {"s1": {"id": "s1", "kind": "squeezed", "params": {"r": 0.5, "angle": 0.0}}}
    assert _parse_parameters(None, "p", leaf_inst, {}, catalog) == ()
    with pytest.raises(ProjectDesignError) as exc:
        _parse_parameters("bad", "p", leaf_inst, {}, catalog)
    assert exc.value.code == "invalid_field"

    def _param_err(item: list[dict]) -> str:
        with pytest.raises(ProjectDesignError) as exc:
            _parse_parameters(item, "p", leaf_inst, {}, catalog)
        return exc.value.code

    r_unit = str(catalog["squeezed"]["params"]["r"]["unit"])
    p_ok = {
        "name": "r_ext",
        "type": "real",
        "unit": r_unit,
        "target": {"path": ["s1"], "field": "r"},
    }
    assert _param_err([p_ok, dict(p_ok)]) == "duplicate_parameter_name"
    assert _param_err([{**p_ok, "type": "bool"}]) == "invalid_field"
    assert _param_err([{**p_ok, "unit": ""}]) == "invalid_field"
    assert _param_err([{**p_ok, "type": "integer"}]) == "invalid_parameter_type"
    assert _param_err([{**p_ok, "conversion": {"kind": "db_to_transmissivity"}}]) == "unit_mismatch"
    assert _param_err([{**p_ok, "conversion": {"kind": "deg_to_rad"}}]) == "unit_mismatch"
    assert _param_err([{**p_ok, "unit": "rad"}]) == "unit_mismatch"
    assert _param_err([p_ok, {**p_ok, "name": "r_ext2"}]) == "duplicate_parameter_target"

    parsed = _parse_parameters(
        [{**p_ok, "default": 0.25, "label": "Squeezing"}],
        "p",
        leaf_inst,
        {},
        catalog,
    )
    assert parsed[0]["default"] == 0.25
    assert parsed[0]["label"] == "Squeezing"

    # parse_project 各类拒绝路径
    for bad_raw, code in (
        ("not-a-mapping", "invalid_design"),
        ({}, "invalid_schema"),
        ({"schema": "circuit_v1"}, "unsupported_schema"),
        ({"schema": "other_v9"}, "unsupported_schema"),
        (
            {"schema": "optical_network_v2", "design_id": "d", "library_version": 123},
            "invalid_field",
        ),
        (
            {"schema": "optical_network_v2", "design_id": "d", "library_version": "0.0.0"},
            "unsupported_library_version",
        ),
        (
            {
                "schema": "optical_network_v2",
                "design_id": "d",
                "library_version": LIBRARY_VERSION,
                "network": {"clock_period_s": -1.0, "instances": []},
            },
            "invalid_parameter_value",
        ),
        (
            {
                "schema": "optical_network_v2",
                "design_id": "d",
                "library_version": LIBRARY_VERSION,
                "network": {"instances": "bad"},
            },
            "invalid_field",
        ),
        (
            {
                "schema": "optical_network_v2",
                "design_id": "d",
                "library_version": LIBRARY_VERSION,
                "network": {
                    "instances": [
                        {"id": "s1", "kind": "squeezed", "params": {"r": 0.5}},
                        {"id": "s1", "kind": "squeezed", "params": {"r": 0.5}},
                    ]
                },
            },
            "duplicate_instance_id",
        ),
        (
            {
                "schema": "optical_network_v2",
                "design_id": "d",
                "library_version": LIBRARY_VERSION,
                "network": {"instances": [], "external_ports": "bad"},
            },
            "invalid_field",
        ),
        (
            {
                "schema": "optical_network_v2",
                "design_id": "d",
                "library_version": LIBRARY_VERSION,
                "network": {"instances": [], "external_ports": [{"name": "x"}]},
            },
            "unsupported_external_ports",
        ),
    ):
        with pytest.raises(ProjectDesignError) as exc:
            parse_project(bad_raw)  # type: ignore[arg-type]
        assert exc.value.code == code

    with pytest.raises(ProjectDesignError) as exc:
        parse_project(
            {
                "schema": "optical_network_v2",
                "design_id": "d",
                "library_version": LIBRARY_VERSION,
                "network": {
                    "instances": [{"id": "s1", "kind": "squeezed", "params": {"r": object()}}]
                },
            }
        )
    assert exc.value.code == "invalid_design"

    with pytest.raises(ProjectDesignError) as exc:
        validate_project_structure({"schema": "optical_network_v2", "definitions": "bad"})
    assert exc.value.code == "invalid_field"
