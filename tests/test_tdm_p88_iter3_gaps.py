"""P8.8 iter3 gap tests for policy, digitizer, compute_gate, visible, response and state."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.lab.compute_gate import ComputeGate, gate_busy_error
from cvsim.tdm.digitizer import AdcSpec, DigitizerError, digitize
from cvsim.tdm.policy import (
    PolicyError,
    apply_policy_to_state,
    normalize_control_policy,
    validate_control_policy,
)
from cvsim.tdm.response import ResponseError, ResponsePlan
from cvsim.tdm.state import StateError, _check_gaussian
from cvsim.tdm.timebase import SampleClock
from cvsim.tdm.visible import VisiblePosteriorError, _parse_transform


def test_compute_gate_blocking_timeout_release_and_error_payload() -> None:
    gate = ComputeGate()
    with pytest.raises(ValueError, match="non-empty"):
        gate.try_acquire("")
    assert gate.release("nobody") is False
    assert gate.try_acquire("owner-1", blocking=True, timeout=0.1) is True
    assert gate.is_busy() is True
    assert gate.try_acquire("owner-2", blocking=True, timeout=0.05) is False
    assert gate.release("owner-2") is False
    assert gate.release("owner-1") is True
    assert gate.is_busy() is False
    err = gate_busy_error("owner-1", "owner-2")
    assert err["code"] == "compute_busy"
    assert err["details"] == {"owner": "owner-1", "requested_owner": "owner-2"}


def test_policy_normalization_apply_and_validation_matrix() -> None:
    binding = SimpleNamespace(target_instance="pm1", target_param="theta", gain=1.0, offset=0.2)
    plan = SimpleNamespace(feedforward=(binding,))
    eng = SimpleNamespace(
        signal_plan=SimpleNamespace(
            window_control_bindings=[
                {
                    "physical_leaf": "pm2",
                    "param": "phi",
                    "controller_gain": 2.0,
                    "controller_offset": 0.5,
                },
                "skip-non-map",
                {"physical_leaf": "", "param": "phi"},
                {"physical_leaf": "pm3", "param": ""},
            ]
        )
    )
    assert normalize_control_policy(None, plan, effective_from_slot=0) is None
    patched = normalize_control_policy(
        {
            "pm1.theta": {"mode": "add", "gain": 0.5, "offset": -0.1},
            "pm2.phi": {"gain": 3.0},
        },
        plan,
        effective_from_slot=2,
        parent_commit_id="parent-1",
        engineering_run=eng,
    )
    assert patched is not None
    assert patched["controls"]["pm1.theta"] == pytest.approx({"gain": 1.5, "offset": 0.1})
    assert patched["controls"]["pm2.phi"] == pytest.approx({"gain": 3.0, "offset": 0.5})
    assert patched["parent_commit_id"] == "parent-1"

    bad_cases: list[tuple[Any, int, str]] = [
        ({}, -1, "invalid_policy"),
        ("bad", 0, "invalid_policy"),
        ({"topology": {}}, 0, "changed_topology_requires_new_experiment"),
        ({"controls": "bad"}, 0, "invalid_policy"),
        ({"badtarget": {"gain": 1.0}}, 0, "unsupported_policy_target"),
        ({"ghost.theta": {"gain": 1.0}}, 0, "unsupported_policy_target"),
        ({"pm1.theta": "bad"}, 0, "invalid_policy"),
        ({"pm1.theta": {"extra": 1}}, 0, "invalid_policy"),
        ({"pm1.theta": {"topology": 1}}, 0, "changed_topology_requires_new_experiment"),
        ({"pm1.theta": {"mode": "mul"}}, 0, "invalid_policy"),
        ({"controls": {}}, 0, "invalid_policy"),
        ({"pm1.theta": {"gain": 1.0}, "version": ""}, 0, "invalid_policy"),
    ]
    for raw, slot, code in bad_cases:
        with pytest.raises(PolicyError) as exc:
            normalize_control_policy(raw, plan, effective_from_slot=slot)
        assert exc.value.code == code

    class _FakeState:
        def __init__(self) -> None:
            self.control_policy: Any = None
            self.policy_version = ""

        def copy(self) -> _FakeState:
            c = _FakeState()
            c.control_policy = self.control_policy
            c.policy_version = self.policy_version
            return c

    st = _FakeState()
    cleared = apply_policy_to_state(st, None)
    assert cleared.control_policy is None and cleared.policy_version == ""
    validate_control_policy(cleared)

    applied = apply_policy_to_state(st, patched)
    validate_control_policy(applied)

    applied.policy_version = "tampered"
    with pytest.raises(PolicyError) as exc:
        validate_control_policy(applied)
    assert exc.value.code == "policy_version_mismatch"

    bad_st = _FakeState()
    bad_st.policy_version = "orphan"
    with pytest.raises(PolicyError) as exc:
        validate_control_policy(bad_st)
    assert exc.value.code == "invalid_policy"

    bad_st.control_policy = "not-a-map"
    with pytest.raises(PolicyError) as exc:
        validate_control_policy(bad_st)
    assert exc.value.code == "invalid_policy"

    for bad_pol, code in (
        ({"controls": "bad"}, "invalid_policy"),
        ({"controls": {"no_dot": {"gain": 1.0}}}, "unsupported_policy_target"),
        ({"controls": {"pm1.theta": "bad"}}, "invalid_policy"),
    ):
        with pytest.raises(PolicyError) as exc:
            apply_policy_to_state(st, bad_pol)
        assert exc.value.code == code


def test_digitizer_mapping_shapes_indices_and_jitter_reversal() -> None:
    clock = SampleClock(name="c", period_s=1e-9, origin_s=0.0, drift=0.0, jitter={1: -2e-9})
    adc_map = {"bits": 4, "vmin": -2.0, "vmax": 2.0, "encoding": "synthetic_equal_width"}

    # Mapping block with explicit indices and 2-D single-column array.
    blk = digitize({"values": [[0.1], [0.2]], "sample_index": 5}, clock, adc_map)
    assert list(blk.indices) == [3, 4]

    blk_arr = digitize(
        np.array([0.0, 1.0]), clock, AdcSpec(bits=4, vmin=-2.0, vmax=2.0), indices=np.array([2, 3])
    )
    assert list(blk_arr.indices) == [2, 3]

    # Jitter reversal rejected without allow_reversal=True.
    with pytest.raises(DigitizerError, match="allow_reversal"):
        digitize(np.array([0.0, 0.5]), clock, adc_map)

    for bad_args, match in (
        ((np.array([0.0]), "not-a-clock", adc_map), "SampleClock"),
        ((np.array([0.0]), clock, {**adc_map, "unknown": 1}), "未知字段"),
        ((np.array([0.0]), clock, "bad-adc"), "AdcSpec"),
        ((np.zeros((2, 2)), clock, adc_map), "one channel"),
        ((np.array([0.0, 1.0]), clock, adc_map), "allow_reversal"),
    ):
        with pytest.raises(DigitizerError, match=match):
            digitize(*bad_args)  # type: ignore[arg-type]

    with pytest.raises(DigitizerError, match="length"):
        digitize(np.array([0.0, 1.0]), clock, adc_map, indices=np.array([0]))
    with pytest.raises(DigitizerError, match="increasing"):
        digitize(np.array([0.0, 1.0]), clock, adc_map, indices=np.array([2, 2]))


def test_visible_parse_transform_response_and_state_validation() -> None:
    parsed = _parse_transform(
        {"H": [1.0, 0.0], "efficiency": 0.0, "output_ids": ["y0"], "output_available_s": [1e-9]},
        nmode=1,
    )
    assert bool(parsed["zero_info"][0]) is True

    parsed_diag = _parse_transform({"H": np.eye(2), "R": [0.1, 0.2]}, nmode=1)
    assert parsed_diag["R"].shape == (2, 2)

    for raw, match in (
        ("bad", "mapping"),
        ({"H": [1.0, 0.0], "extra": 1}, "未知字段"),
        ({}, "missing linear map"),
        ({"H": [1.0, 0.0, 0.0]}, "shape"),
        ({"H": [float("nan"), 0.0]}, "non-finite"),
        ({"H": np.eye(2), "efficiency": [0.5, 0.5, 0.5]}, "length"),
        ({"H": [1.0, 0.0], "efficiency": 1.5}, r"\[0, 1\]"),
        ({"H": np.eye(2), "R": [[0.1]]}, "shape"),
        ({"H": [1.0, 0.0], "R": [[float("nan")]]}, "NaN"),
        ({"H": [1.0, 0.0], "R": [[-1.0]]}, "positive semidefinite"),
        ({"H": [1.0, 0.0], "output_ids": ["a", "b"]}, "output_ids"),
        ({"H": [1.0, 0.0], "output_available_s": [0.0, 1.0]}, "output_available_s"),
    ):
        with pytest.raises(VisiblePosteriorError, match=match):
            _parse_transform(raw, nmode=1)

    # ResponsePlan validation matrix.
    for kwargs in (
        {"kind": "iir", "dt": 1e-9},
        {"kind": "identity", "dt": 0.0},
        {"kind": "fir", "dt": 1e-9, "fir_coeffs": (float("nan"),)},
        {"kind": "single_pole", "dt": 1e-9, "fc_hz": None},
        {"kind": "single_pole", "dt": 1e-9, "fc_hz": 1e15},
        {"kind": "identity", "dt": 1e-9, "dc_gain": -1.0},
        {"kind": "identity", "dt": 1e-9, "delay_s": -1e-9},
        {"kind": "identity", "dt": 1e-9, "shared_noise_var": -1.0},
        {"kind": "identity", "dt": 1e-9, "initial_state": "random"},
    ):
        with pytest.raises(ResponseError):
            ResponsePlan(**kwargs)

    # _check_gaussian guards non-Gaussian, non-finite, asymmetric and unphysical states.
    with pytest.raises(StateError, match="GaussianState"):
        _check_gaussian("bad")  # type: ignore[arg-type]
    bad_empty = GaussianState(V=np.zeros((0, 0)), rbar=np.zeros(0))
    _check_gaussian(bad_empty)
    asym = GaussianState(V=np.array([[0.5, 0.2], [0.0, 0.5]]), rbar=np.zeros(2))
    with pytest.raises(StateError, match="not symmetric"):
        _check_gaussian(asym, tolerant=True)
    with pytest.raises(StateError, match="not symmetric"):
        _check_gaussian(asym, tolerant=False)
    unphys = GaussianState(V=0.1 * np.eye(2), rbar=np.zeros(2))
    with pytest.raises(StateError, match="uncertainty"):
        _check_gaussian(unphys, uncertainty=True)
