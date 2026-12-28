"""P8.8 D-group gap tests for cross_rep, window_control and grouping."""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.bosonic.state import BosonicState
from cvsim.cross_rep import (
    CrossRepresentationError,
    _copy_state,
    _json_safe,
    convert_state,
)
from cvsim.fock.state import FockState
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.grouping import GroupedState, GroupingError
from cvsim.tdm.network import EventKey
from cvsim.tdm.window_control import (
    MAX_TARGET_SLOT,
    WindowControlError,
    _bounded_target_slot,
    _resolve_period,
)


def test_cross_rep_json_safe_copy_and_same_rep_convert() -> None:
    assert _json_safe(np.float64(1.25)) == 1.25
    assert _json_safe(np.array([1, 2])) == [1, 2]
    assert _json_safe({"a": (np.int64(3), True, None, "ok")}) == {"a": [3, True, None, "ok"]}
    assert _json_safe(object()).startswith("<object")

    # Same-representation convert_state copies state independently without aliasing.
    g = GaussianState.coherent(0.4 - 0.1j)
    g_res = convert_state(g, "gaussian", "gaussian")
    assert g_res.report.details["identity"] is True
    assert np.allclose(g_res.state.V, g.V)
    g_res.state.rbar[0] += 10.0
    assert g.rbar[0] != g_res.state.rbar[0]

    b = BosonicState.from_gaussian(g)
    b_res = convert_state(b, "bosonic", "bosonic")
    assert b_res.state.nmode == 1
    assert b_res.state.components[0] is not b.components[0]

    f = FockState.vacuum(cutoff=4)
    f_copy = _copy_state(f, "fock")
    assert f_copy is not f
    assert np.allclose(f_copy.amps, f.amps)

    # Unexpected keyword argument rejected with invalid_argument.
    with pytest.raises(CrossRepresentationError) as exc:
        convert_state(g, "gaussian", "gaussian", bogus=1)
    assert exc.value.code == "invalid_argument"


def test_window_control_resolve_period_and_bounded_target_slot() -> None:
    assert _resolve_period({}, {"period_s": 40e-9}) == pytest.approx(40e-9)
    assert _resolve_period({"slot_period_s": 25e-9}, {}) == pytest.approx(25e-9)
    assert _resolve_period({"time_base": {"slot_period_s": 10e-9}}, {}) == pytest.approx(10e-9)

    with pytest.raises(WindowControlError) as exc:
        _resolve_period({}, {})
    assert exc.value.code == "missing_period"
    with pytest.raises(WindowControlError) as exc:
        _resolve_period({}, {"period_s": 0.0})
    assert exc.value.code == "invalid_period"

    # Normal bounded slot computation and MAX_TARGET_SLOT rejection.
    assert _bounded_target_slot(2, 100e-9, 40e-9) == 3
    assert _bounded_target_slot(2, 120e-9, 40e-9) == 3
    with pytest.raises(WindowControlError) as exc:
        _bounded_target_slot(0, float("inf"), 40e-9)
    assert exc.value.code == "target_slot_too_large"
    with pytest.raises(WindowControlError) as exc:
        _bounded_target_slot(0, (MAX_TARGET_SLOT + 10) * 40e-9, 40e-9)
    assert exc.value.code == "target_slot_too_large"


def test_grouping_validate_group_rejects_corrupted_invariants() -> None:
    k0 = EventKey("s0", "out", 0, "emit")
    gs = GroupedState()
    with pytest.raises(GroupingError, match="unknown group"):
        gs.validate_group(99)

    gid = gs.add_group_with_state([k0], GaussianState.vacuum(1))
    gs.validate_group(gid)

    # Mismatched gid.
    orig = gs.groups[gid]
    orig.gid = gid + 1
    with pytest.raises(GroupingError, match="mismatched gid"):
        gs.validate_group(gid)
    orig.gid = gid

    # Empty modes list.
    saved_modes = orig.modes
    orig.modes = []
    with pytest.raises(GroupingError, match="no modes"):
        gs.validate_group(gid)

    # Mode count mismatch.
    orig.modes = [k0, k0]
    with pytest.raises(GroupingError, match="mode count"):
        gs.validate_group(gid)
    orig.modes = saved_modes

    # Non-finite state rejected.
    saved_rbar = orig.state.rbar.copy()
    orig.state.rbar[0] = float("nan")
    with pytest.raises(GroupingError, match="non-finite"):
        gs.validate_group(gid)
    orig.state.rbar[:] = saved_rbar

    # Asymmetric covariance rejected both with and without uncertainty check.
    bad_v = np.array([[0.5, 0.2], [0.0, 0.5]])
    orig.state = GaussianState(V=bad_v, rbar=orig.state.rbar.copy())
    with pytest.raises(GroupingError, match="not symmetric"):
        gs.validate_group(gid, uncertainty=True)
    with pytest.raises(GroupingError, match="not symmetric"):
        gs.validate_group(gid, uncertainty=False)
