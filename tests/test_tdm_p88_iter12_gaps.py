"""P8.8 iter12 gap tests for project_io, reference_field, checkpoint and response."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from cvsim.tdm.checkpoint import CheckpointError, _dec_moment
from cvsim.tdm.project_io import ProjectDesignError, _parse_connections_for
from cvsim.tdm.reference_field import (
    C_LIGHT,
    ReferenceField,
    ReferenceFieldError,
    validate_reference_mode,
)
from cvsim.tdm.response import (
    ResponseError,
    ResponsePlan,
    compile_response,
    joint_noise_covariance,
    readout_covariance,
    response_matrix,
)


def test_project_io_parse_connections_validation_matrix() -> None:
    instances = {
        "src": {"id": "src", "kind": "coherent", "basis": "b1"},
        "ph1": {"id": "ph1", "kind": "phase", "basis": "b1"},
        "ph2": {"id": "ph2", "kind": "phase", "basis": "b2"},
        "hd": {"id": "hd", "kind": "homodyne", "basis": "b1"},
    }
    assert _parse_connections_for(None, "connections", instances, {}) == ()
    ok = _parse_connections_for(
        [{"id": "c1", "source": ["src", "out"], "target": ["ph1", "in"]}],
        "connections",
        instances,
        {},
    )
    assert len(ok) == 1

    cases: list[tuple[Any, str]] = [
        ("bad", "invalid_field"),
        (
            [
                {"id": "c1", "source": ["src", "out"], "target": ["ph1", "in"]},
                {"id": "c1", "source": ["ph1", "out"], "target": ["hd", "in"]},
            ],
            "duplicate_connection_id",
        ),
        ([{"id": "c", "source": ["src"], "target": ["ph1", "in"]}], "invalid_connection"),
        (
            [{"id": "c", "source": ["ghost", "out"], "target": ["ph1", "in"]}],
            "unknown_connection_endpoint",
        ),
        (
            [{"id": "c", "source": ["src", "in"], "target": ["ph1", "in"]}],
            "unknown_connection_endpoint",
        ),
        ([{"id": "c", "source": ["hd", "out"], "target": ["ph1", "in"]}], "signal_type_mismatch"),
        ([{"id": "c", "source": ["ph1", "out"], "target": ["ph2", "in"]}], "basis_mismatch"),
    ]
    for raw, code in cases:
        with pytest.raises(ProjectDesignError) as exc:
            _parse_connections_for(raw, "connections", instances, {})
        assert exc.value.code == code


def test_validate_reference_mode_strict_and_diagnostic_paths() -> None:
    ref = ReferenceField(
        receiver_id="hd",
        source_id="lo",
        source_identity="lo:0",
        power_w=1e-3,
        phase=0.0,
        wavelength_m=1.55e-6,
        frequency_hz=C_LIGHT / 1.55e-6,
        polarization="H",
        transmission=1.0,
        known_coherent=True,
        state_kind="known_coherent",
        entangled=False,
        mode_identity="rectangular",
        mode_width_s=10e-9,
        mode_basis_version="v1",
    )
    ok = validate_reference_mode(
        ref,
        target={"instance": "hd", "metadata": {"wavelength_m": 1.55e-6, "polarization": "H"}},
        basis="rectangular",
        width_s=10e-9,
        basis_version="v1",
    )
    assert ok["matched"] is True and ok["port"] == "hd"

    diag = validate_reference_mode(
        ref,
        target={"port": "lo", "metadata": {}},
        wavelength_m=1.55e-6,
        polarization="V",
        mismatch_model="nonexistent_model",
        diagnostic_only=True,
    )
    assert diag["matched"] is False and diag["mismatch_model_valid"] is False
    assert diag["port"] == "lo"

    with pytest.raises(ReferenceFieldError):
        validate_reference_mode(ref, polarization="V", diagnostic_only=False)


def test_checkpoint_dec_moment_roundtrip_and_rejections() -> None:
    assert _dec_moment(None, {}) is None
    with pytest.raises(CheckpointError) as exc:
        _dec_moment("bad", {})
    assert exc.value.code == "invalid_checkpoint"

    loaded = {
        "m": np.array([1.0]),
        "c": np.array([[2.0]]),
        "x": np.array([[0.1, 0.2]]),
        "contrib": np.array([0.5]),
    }
    state = _dec_moment(
        {
            "queries": [],
            "pending": [
                {
                    "key": ["q0", 0],
                    "query_name": "q0",
                    "start_slot": 0,
                    "end_slot": 1,
                    "target_names": ["t0"],
                    "arrays": {"mean": "m", "covariance": "c", "cross": "x"},
                    "contributions": [{"slot": 0, "instance": "hd", "array": "contrib"}],
                    "required_keys": [["hd", "out", 0, "homodyne"]],
                }
            ],
            "results": [
                {
                    "query": "q0",
                    "start_slot": 0,
                    "end_slot": 1,
                    "valid": True,
                    "target_names": ["t0"],
                    "arrays": {"mean": "m", "covariance": "c"},
                }
            ],
        },
        loaded,
    )
    assert state is not None
    assert ("q0", 0) in state.pending
    assert len(state.results) == 1

    # Wrong pending key and wrong result covariance shape rejected.
    with pytest.raises(CheckpointError) as exc:
        _dec_moment(
            {
                "pending": [
                    {
                        "key": ["wrong", 0],
                        "query_name": "q0",
                        "start_slot": 0,
                        "end_slot": 1,
                        "target_names": ["t0"],
                        "arrays": {"mean": "m", "covariance": "c", "cross": "x"},
                    }
                ]
            },
            loaded,
        )
    assert exc.value.code == "invalid_checkpoint"

    with pytest.raises(CheckpointError) as exc:
        _dec_moment(
            {
                "results": [
                    {
                        "query": "q0",
                        "start_slot": 0,
                        "end_slot": 1,
                        "valid": True,
                        "target_names": ["t0"],
                        "arrays": {"mean": "m", "covariance": "x"},
                    }
                ]
            },
            loaded,
        )
    assert exc.value.code == "invalid_checkpoint"


def test_response_matrix_covariance_shared_noise_and_compile_validation() -> None:
    id_plan = ResponsePlan(kind="identity", dt=1e-9, dc_gain=2.0, delay_s=1e-9)
    h_id = response_matrix(id_plan, 3, 3)
    np.testing.assert_allclose(h_id, np.array([[0, 0, 0], [2, 0, 0], [0, 2, 0]], dtype=float))

    sp_plan = ResponsePlan(
        kind="single_pole",
        dt=1e-9,
        fc_hz=5e7,
        dc_gain=1.0,
        electronic_noise_var=0.1,
        shared_noise_id="lo",
        shared_noise_var=0.2,
    )
    h_sp = response_matrix(sp_plan, 4, 4)
    assert h_sp.shape == (4, 4) and h_sp[0, 1] == 0.0  # strictly causal

    cov_joint = joint_noise_covariance([sp_plan, sp_plan], 2)
    assert cov_joint.shape == (4, 4)
    # Cross-channel shared noise correlation is exact.
    np.testing.assert_allclose(cov_joint[:2, 2:], 0.2 * np.eye(2))

    # readout_covariance rejects shape mismatch and smaller Gram.
    with pytest.raises(ResponseError):
        readout_covariance(np.array([1.0, 2.0]))
    with pytest.raises(ResponseError):
        readout_covariance(np.eye(2), input_cov=np.eye(3))
    with pytest.raises(ResponseError):
        readout_covariance(np.eye(2), full_gram=np.eye(3))
    with pytest.raises(ResponseError):
        readout_covariance(np.eye(2), full_gram=0.5 * np.eye(2))

    with pytest.raises(ResponseError):
        response_matrix(id_plan, -1)
    with pytest.raises(ResponseError):
        response_matrix(id_plan, 2, -1)
    with pytest.raises(ResponseError):
        joint_noise_covariance([sp_plan], -1)

    compiled = compile_response({"unit": "V"}, {"period_s": 1e-9}, {"kind": "identity"})
    assert compiled.dt == 1e-9 and compiled.unit == "V"
    for bad_basis, bad_grid in (
        ({}, {"kind": "iir"}),
        ({}, {"kind": "identity"}),
        ({"period_s": 1e-9}, {"kind": "identity", "non_causal": True}),
        ({"period_s": 1e-9}, {"kind": "single_pole"}),
    ):
        with pytest.raises(ResponseError):
            compile_response({}, bad_basis, bad_grid)
