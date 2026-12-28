"""P8.8 iter7 gap tests for moments validation, incremental _compare_states and receiver."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.errors import ConfigMismatchError, RunError, StateError
from cvsim.tdm.incremental import _compare_states
from cvsim.tdm.moments import (
    MomentState,
    _PendingWindow,
    _validate_invalidation_filters,
    moment_fingerprint,
    validate_moment_state,
)
from cvsim.tdm.network import EventKey
from cvsim.tdm.receiver import PortResponse, ReceiverError
from cvsim.tdm.state import TdmState


def _simple_state_with_modes(
    keys: list[EventKey], *, V: np.ndarray, rbar: np.ndarray
) -> SimpleNamespace:
    tdm = TdmState(state=GaussianState(V=V, rbar=rbar), mode_ids=tuple(keys))
    return SimpleNamespace(tdm=tdm)


def test_incremental_compare_states_permuted_and_mismatched_modes() -> None:
    k0 = EventKey("s", "out", 0, "emit")
    k1 = EventKey("s", "out", 1, "emit")
    v_base = np.diag([0.5, 0.8, 0.5, 0.8])
    r_base = np.array([0.1, 0.2, -0.1, -0.2])
    a = _simple_state_with_modes([k0, k1], V=v_base, rbar=r_base)
    # Permute mode ordering (0, 1) -> (1, 0) in xxpp layout.
    perm = [1, 0, 3, 2]
    b = _simple_state_with_modes([k1, k0], V=v_base[np.ix_(perm, perm)], rbar=r_base[perm])
    same, dv, dr = _compare_states(a, b)  # type: ignore[arg-type]
    assert same is True and dv == pytest.approx(0.0) and dr == pytest.approx(0.0)

    k2 = EventKey("s", "out", 2, "emit")
    c = _simple_state_with_modes([k0, k2], V=v_base, rbar=r_base)
    same_m, dv_m, dr_m = _compare_states(a, c)  # type: ignore[arg-type]
    assert same_m is False and dv_m == float("inf") and dr_m == float("inf")


def test_moments_validation_state_and_invalidation_filters() -> None:
    k0 = EventKey("hd", "out", 0, "homodyne")
    plan = SimpleNamespace()
    tdm = TdmState(state=GaussianState.vacuum(1), mode_ids=(k0,))

    # Conditional state must not carry moment bookkeeping.
    bad_cond = SimpleNamespace(
        run_kind="conditional", moment_state=None, query_version="x", tdm=tdm
    )
    with pytest.raises(ConfigMismatchError):
        validate_moment_state(plan, bad_cond)  # type: ignore[arg-type]

    # Unknown run kind.
    with pytest.raises(StateError):
        validate_moment_state(
            plan,
            SimpleNamespace(run_kind="weird", moment_state=None, query_version="", tdm=tdm),  # type: ignore[arg-type]
        )

    # Missing moment_state / wrong type / mismatched fingerprint.
    with pytest.raises(ConfigMismatchError):
        validate_moment_state(
            plan,
            SimpleNamespace(run_kind="unconditional", moment_state=None, query_version="", tdm=tdm),  # type: ignore[arg-type]
        )
    with pytest.raises(StateError):
        validate_moment_state(
            plan,
            SimpleNamespace(
                run_kind="unconditional", moment_state="bad", query_version="", tdm=tdm
            ),  # type: ignore[arg-type]
        )

    ms_empty = MomentState(queries=(), pending={})
    with pytest.raises(ConfigMismatchError):
        validate_moment_state(
            plan,
            SimpleNamespace(
                run_kind="unconditional", moment_state=ms_empty, query_version="wrong", tdm=tdm
            ),  # type: ignore[arg-type]
        )

    # Pending window invariant violations.
    fp = moment_fingerprint(())

    def _win(
        *,
        mean: np.ndarray | None = None,
        cross: np.ndarray | None = None,
        contributions: tuple[tuple[int, str], ...] = ((0, "hd"),),
    ) -> _PendingWindow:
        return _PendingWindow(
            query_name="q0",
            start_slot=0,
            end_slot=1,
            target_names=("t0",),
            mean=np.zeros(1) if mean is None else mean,
            covariance=np.eye(1),
            cross=np.zeros((1, 2)) if cross is None else cross,
            contributions=contributions,
            required_keys=frozenset(),
        )

    bad_wins = [
        (("wrong", 0), _win()),
        (("q0", 0), _win(mean=np.zeros(2))),
        (("q0", 0), _win(cross=np.zeros((1, 4)))),
        (("q0", 0), _win(mean=np.array([float("nan")]))),
        (("q0", 0), _win(contributions=())),
        (("q0", 0), _win(contributions=((-1, "hd"),))),
        (("q0", 0), _win(contributions=((0, ""),))),
    ]
    for key, win in bad_wins:
        ms = MomentState(queries=(), pending={key: win})
        with pytest.raises(StateError):
            validate_moment_state(
                plan,
                SimpleNamespace(
                    run_kind="unconditional", moment_state=ms, query_version=fp, tdm=tdm
                ),  # type: ignore[arg-type]
            )

    # _validate_invalidation_filters rejections.
    st_ok = SimpleNamespace(
        moment_state=MomentState(queries=(SimpleNamespace(name="q1"),), pending={})
    )
    names, starts, key_set = _validate_invalidation_filters(st_ok, "drift", ["q1"], [0], [k0])  # type: ignore[arg-type]
    assert names == {"q1"} and starts == {0} and key_set == frozenset({k0})
    for args in (
        ("", None, None, None),
        ("r", ["ghost"], None, None),
        ("r", None, [-1], None),
        ("r", None, None, ["not-key"]),
        ("r", None, None, [EventKey("hd", "out", -1, "homodyne")]),
        ("r", None, None, [EventKey("hd", "out", 0, "phase")]),
    ):
        with pytest.raises(RunError):
            _validate_invalidation_filters(st_ok, *args)  # type: ignore[arg-type]


def test_receiver_port_response_validation_bounds() -> None:
    resp = PortResponse(responsivity_a_per_w=0.8, quantum_efficiency=0.9, bandwidth_hz=1e8)
    assert resp.polarity == 1
    for kwargs in (
        {"responsivity_a_per_w": -0.1},
        {"quantum_efficiency": 1.2},
        {"polarity": 0},
        {"bandwidth_hz": 0.0},
        {"dark_current_a": -1e-9},
    ):
        with pytest.raises(ReceiverError):
            PortResponse(**kwargs)  # type: ignore[arg-type]
