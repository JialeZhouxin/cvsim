"""P8.8 iter10 gap tests for experiment_branch, temporal_delay, approximation and xingqi."""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.lab.experiment_branch import (
    BranchError,
    BranchHead,
    _resolve_parent,
    _resolve_store,
    normalize_random_policy,
)
from cvsim.tdm.approximation import (
    ApproximationError,
    _group_indices,
    _validated_covariance,
)
from cvsim.tdm.errors import NetworkError
from cvsim.tdm.temporal_delay import (
    DelayBoundary,
    SlotWindowBasis,
    TemporalDelayError,
    _normalize_boundary,
)
from cvsim.tdm.xingqi import XingqiSpec, xingqi_nullifier_event_terms


def test_experiment_branch_helpers_and_rejections() -> None:
    assert normalize_random_policy(None) == ("same", None)
    assert normalize_random_policy("paired") == ("paired", None)
    assert normalize_random_policy({"policy": "independent", "tag": "t1"}) == ("independent", "t1")
    for bad in (
        "bogus",
        {"policy": "same", "extra": 1},
        {"policy": "bogus"},
        {"policy": "same", "tag": ""},
        123,
    ):
        with pytest.raises(BranchError) as exc:
            normalize_random_policy(bad)
        assert exc.value.code == "invalid_random_policy"

    with pytest.raises(BranchError) as exc:
        _resolve_store("not-a-store")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_store"

    with pytest.raises(BranchError) as exc:
        _resolve_parent(None, "bad")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_parent"
    with pytest.raises(BranchError) as exc:
        _resolve_parent(None, {"experiment_id": ""})  # type: ignore[arg-type]
    assert exc.value.code == "invalid_parent"
    with pytest.raises(BranchError) as exc:
        _resolve_parent(None, {"experiment_id": "e", "branch": ""})  # type: ignore[arg-type]
    assert exc.value.code == "invalid_parent"
    assert isinstance(
        BranchHead(
            experiment_id="e",
            branch="b",
            branch_id="e/b",
            commit_id="c",
            parent_commit_id=None,
            start_commit_id="c",
            version=0,
            policy={},
            policy_version="",
            random_policy="same",
            metadata={},
        ),
        BranchHead,
    )


def test_temporal_delay_basis_and_boundary_validation() -> None:
    for kwargs in (
        {"period_s": True, "nominal_slots": 0},
        {"period_s": float("nan"), "nominal_slots": 0},
        {"period_s": 0.0, "nominal_slots": 0},
        {"period_s": 1e-9, "nominal_slots": True},
        {"period_s": 1e-9, "nominal_slots": -1},
        {"period_s": 1e-9, "nominal_slots": 0, "width_s": 2e-9},
    ):
        with pytest.raises(TemporalDelayError):
            SlotWindowBasis(**kwargs)  # type: ignore[arg-type]

    assert isinstance(_normalize_boundary(None), DelayBoundary)
    b = DelayBoundary(kind="vacuum")
    assert _normalize_boundary(b) is b
    assert _normalize_boundary({"kind": "vacuum"}).kind == "vacuum"
    assert _normalize_boundary("vacuum").kind == "vacuum"
    with pytest.raises(TemporalDelayError):
        _normalize_boundary(123)


def test_approximation_group_indices_and_covariance_validation() -> None:
    groups = _group_indices(2, [[0], [1]])
    assert [g.tolist() for g in groups] == [[0, 2], [1, 3]]
    for bad in ("bad", [], ["bad"], [[True]], [[5]], [[0], [0, 1]], [[]], [[0]]):
        with pytest.raises(ApproximationError):
            _group_indices(2, bad)  # type: ignore[arg-type]

    assert _validated_covariance(0.5 * np.eye(2)).shape == (2, 2)
    for bad_v in (
        "bad",
        np.eye(3),
        np.array([[float("nan"), 0.0], [0.0, 0.5]]),
        np.array([[0.5, 0.2], [0.0, 0.5]]),
        0.1 * np.eye(2),
    ):
        with pytest.raises(ApproximationError):
            _validated_covariance(bad_v)


def test_xingqi_nullifier_event_terms_and_rejections() -> None:
    spec = XingqiSpec()
    terms = xingqi_nullifier_event_terms(spec, "x", start_slot=spec.readout_offset)
    assert len(terms) == 2
    assert all(len(entries) == 6 for entries in terms.values())

    with pytest.raises(NetworkError):
        xingqi_nullifier_event_terms("bad", "x")  # type: ignore[arg-type]
    with pytest.raises(NetworkError):
        xingqi_nullifier_event_terms(spec, "x", start_slot=-1)
