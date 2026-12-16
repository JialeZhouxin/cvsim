"""T2: dense joint state, stable mode identities and lifecycle (V07a)."""

from __future__ import annotations

import math

import numpy as np
import pytest
from tdm_helpers import mode_id

from cvsim.gaussian.gates import beamsplitter, displace, phase, two_mode_squeeze
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.errors import StateError
from cvsim.tdm.network import InputState
from cvsim.tdm.state import TdmState

ATOL = 1e-12


def test_in_flight_refs_stay_stable_after_removing_low_mode() -> None:
    tdm = TdmState.empty()
    m0 = mode_id("src", "out", 0, "coherent")
    m1 = mode_id("src", "out", 1, "coherent")
    m2 = mode_id("src", "out", 2, "squeezed")
    tdm.inject(m0, InputState.coherent(0.3))
    tdm.inject(m1, InputState.coherent(-0.2 + 0.1j))
    tdm.inject(m2, InputState.squeezed(0.25))
    before = tdm.copy()
    before_m1 = before.reduced([m1])

    tdm.move_to_in_flight(m1, "dly", 2)
    assert tdm.status(m1) == "in_flight"
    assert tdm.physical(m1) == 1
    assert [(entry.mode, entry.due_slot) for entry in tdm.in_flight] == [(m1, 2)]

    # Measuring/discarding a lower physical mode must update the in-flight
    # mode's index while keeping its stable identity.
    tdm.discard(m0)
    assert tdm.nmode == 2
    assert tdm.status(m1) == "in_flight"
    assert tdm.physical(m1) == 0
    assert tdm.physical(m2) == 1
    after_m1 = tdm.reduced([m1])
    np.testing.assert_allclose(after_m1.V, before_m1.V, atol=ATOL, rtol=0)
    np.testing.assert_allclose(after_m1.rbar, before_m1.rbar, atol=ATOL, rtol=0)

    # An old handle cannot resolve to the mode now occupying its old index.
    with pytest.raises(StateError):
        tdm.reduced([m0])
    with pytest.raises(StateError):
        tdm.discard(m0)
    with pytest.raises(StateError):
        tdm.inject(m0, InputState.vacuum())

    assert tdm.pop_due("dly", 0) == ()
    assert tdm.pop_due("dly", 2) == (m1,)
    assert tdm.status(m1) == "active"
    assert tdm.in_flight == ()

    m3 = mode_id("src", "out", 3, "coherent")
    tdm.inject(m3, InputState.coherent(0.5))
    assert tdm.nmode == 3
    assert tdm.status(m3) == "active"
    assert m3 in tdm.mode_ids and m0 not in tdm.mode_ids


def test_projection_order_preserves_noncontiguous_and_reversed_modes() -> None:
    st = GaussianState.vacuum(4)
    for mode, alpha in enumerate((0.2 + 0.1j, -0.3, 0.4 - 0.2j, 0.1j)):
        st = displace(st, alpha, mode)
    st = two_mode_squeeze(st, 0.35, 0, 3)
    st = beamsplitter(st, 1, 2, 0.4, 0.15)
    ids = [mode_id("m", "out", i, "src") for i in range(4)]
    tdm = TdmState.from_state(st, ids)

    for requested in (
        [ids[2], ids[0]],
        [ids[3], ids[1]],
        [ids[3], ids[2], ids[1], ids[0]],
    ):
        order = [ids.index(mid) for mid in requested]
        m = st.nmode
        idx = order + [i + m for i in order]
        expected_V = st.V[np.ix_(idx, idx)]
        expected_r = st.rbar[idx]
        got = tdm.reduced(requested)
        np.testing.assert_allclose(got.V, expected_V, atol=ATOL, rtol=0)
        np.testing.assert_allclose(got.rbar, expected_r, atol=ATOL, rtol=0)

    # Non-vacuity: reversed order is not silently sorted to ascending indices.
    forward = tdm.reduced([ids[0], ids[1]])
    reverse = tdm.reduced([ids[1], ids[0]])
    assert not np.allclose(forward.V, reverse.V, atol=1e-8, rtol=0)


def test_tmsv_conditional_correlation_matches_analytic_reference() -> None:
    v = math.cosh(1.2) / 2.0
    c = math.sinh(1.2) / 2.0
    state = GaussianState.product(GaussianState.tmsv(0.6), GaussianState.tmsv(0.6))
    state = beamsplitter(state, 1, 2, math.pi / 4, 0.0)
    ids = [mode_id("m", "out", i, "src") for i in range(4)]
    tdm = TdmState.from_state(state, ids)

    before = tdm.reduced([ids[0], ids[3]])
    assert abs(before.V[0, 1]) < ATOL

    tdm.condition_homodyne(ids[1], 0.0, 0.0)
    assert tdm.nmode == 3
    assert tdm.status(ids[1]) == "consumed"
    after = tdm.reduced([ids[0], ids[3]])
    expected = -c * c / (2.0 * v)
    assert after.V[0, 1] == pytest.approx(-0.31459235326154256, abs=ATOL, rel=0)
    assert after.V[0, 1] == pytest.approx(expected, abs=1e-14, rel=0)

    # Ignoring the same outcome means taking the marginal, not conditioning.
    marginal = TdmState.from_state(state, ids)
    marginal.discard(ids[1])
    red = marginal.reduced([ids[0], ids[3]])
    assert red.V[0, 1] == pytest.approx(0.0, abs=1e-14, rel=0)


def test_measure_rebinds_exactly_once_and_allows_empty_then_reinjection() -> None:
    tdm = TdmState.empty()
    m0 = mode_id("src", "out", 0)
    m1 = mode_id("src", "out", 1)
    tdm.inject(m0, InputState.coherent(0.4))
    tdm.inject(m1, InputState.vacuum())

    tdm.condition_homodyne(m0, 0.2, 0.1)
    assert tdm.nmode == 1
    assert tdm.status(m0) == "consumed"
    with pytest.raises(StateError):
        tdm.condition_homodyne(m0, 0.2, 0.1)

    out = tdm.condition_heterodyne(m1, 0.1 + 0.2j)
    assert isinstance(out, complex)
    assert tdm.nmode == 0
    assert tdm.status(m1) == "consumed"
    assert tdm.state.V.shape == (0, 0)
    assert tdm.state.rbar.shape == (0,)
    tdm.validate()

    m2 = mode_id("src", "out", 2)
    tdm.inject(m2, InputState.coherent(0.2))
    assert tdm.nmode == 1 and tdm.status(m2) == "active"

    # The public GaussianState factories still reject empty construction; the
    # TDM state handles the empty endpoint itself.
    with pytest.raises(ValueError):
        GaussianState.vacuum(0)
    with pytest.raises(ValueError):
        GaussianState.product()


def test_gate_transfers_ownership_and_never_revives_old_handles() -> None:
    tdm = TdmState.empty()
    m0 = mode_id("src", "out", 0)
    m1 = mode_id("src", "out", 1)
    tdm.inject(m0, InputState.coherent(0.3 + 0.1j))
    tdm.inject(m1, InputState.coherent(-0.2))

    bs_state = beamsplitter(tdm.state, 0, 1, -math.pi / 4, 0.0)
    o0 = mode_id("bs", "out0", 0, "beamsplitter")
    o1 = mode_id("bs", "out1", 0, "beamsplitter")
    tdm.replace_modes([m0, m1], [o0, o1], bs_state)
    assert tdm.status(m0) == "consumed" and tdm.status(m1) == "consumed"
    assert tdm.status(o0) == "active" and tdm.status(o1) == "active"
    assert tdm.physical(o0) == 0 and tdm.physical(o1) == 1
    with pytest.raises(StateError):
        tdm.reduced([m0])
    with pytest.raises(StateError):
        tdm.reduced([m1])

    # Reusing the same port produces a fresh identity; the previous output
    # handle stays invalid.
    phased = phase(tdm.state, 0.4, 0)
    o2 = mode_id("ph", "out", 0, "phase")
    tdm.replace_modes([o0], [o2], phased)
    assert tdm.status(o0) == "consumed"
    assert tdm.status(o2) == "active"
    assert tdm.status(o1) == "active"
    with pytest.raises(StateError):
        tdm.reduced([o0])
    assert tdm.reduced([o2, o1]).V.shape == (4, 4)


def test_snapshot_does_not_share_arrays_records_or_queues() -> None:
    tdm = TdmState.empty()
    m0 = mode_id("src", "out", 0)
    m1 = mode_id("src", "out", 1)
    tdm.inject(m0, InputState.coherent(0.2))
    tdm.inject(m1, InputState.squeezed(0.2))
    tdm.move_to_in_flight(m1, "dly", 3)
    snap = tdm.copy()

    snap.discard(m0)
    assert tdm.nmode == 2
    assert snap.nmode == 1
    assert tdm.in_flight == snap.in_flight  # m1 still queued in both
    assert snap.pop_due("dly", 3) == (m1,)
    assert snap.status(m1) == "active"
    assert tdm.status(m1) == "in_flight"
    assert not np.shares_memory(snap.state.V, tdm.state.V)


def test_validate_rejects_nonphysical_and_nonfinite_state() -> None:
    m = mode_id("m", "out", 0)
    nonphysical = GaussianState(V=np.eye(2) * 0.1, rbar=np.zeros(2))
    with pytest.raises(StateError):
        TdmState.from_state(nonphysical, [m])

    nonfinite = GaussianState(V=np.array([[np.nan, 0.0], [0.0, 0.5]]), rbar=np.zeros(2))
    with pytest.raises(StateError):
        TdmState.from_state(nonfinite, [m])


def test_add_single_rejects_nonphysical_state_without_mutating() -> None:
    tdm = TdmState.empty()
    m0 = mode_id("src", "out", 0, "coherent")
    m1 = mode_id("src", "out", 1, "coherent")
    bad = mode_id("src", "out", 2, "coherent")
    tdm.inject(m0, InputState.coherent(0.3))
    tdm.move_to_in_flight(m0, "dly", 4)
    state_V = tdm.state.V.copy()
    state_rbar = tdm.state.rbar.copy()
    order = list(tdm.order)
    records = dict(tdm.records)
    queues = {
        delay: {slot: list(queue) for slot, queue in by_slot.items()}
        for delay, by_slot in tdm._queues.items()
    }
    sequence = tdm._sequence

    with pytest.raises(StateError, match="uncertainty"):
        tdm.add_single(bad, GaussianState(V=np.diag([-1.0, 0.5]), rbar=np.zeros(2)))

    np.testing.assert_array_equal(tdm.state.V, state_V)
    np.testing.assert_array_equal(tdm.state.rbar, state_rbar)
    assert tdm.order == order
    assert tdm.records == records
    assert tdm._queues == queues
    assert tdm._sequence == sequence
    assert tdm.nmode == 1
    assert bad not in tdm.records
    # A valid append still works after the rejected attempt.
    tdm.add_single(m1, GaussianState.vacuum(1))
    assert tdm.nmode == 2
    assert tdm.status(m1) == "active"

    # Rejecting the first mode of an empty state leaves it empty.
    empty = TdmState.empty()
    with pytest.raises(StateError, match="uncertainty"):
        empty.add_single(bad, GaussianState(V=np.diag([-1.0, 0.5]), rbar=np.zeros(2)))
    assert empty.nmode == 0
    assert empty.order == []
    assert empty.records == {}
    assert empty.state.V.shape == (0, 0)
    assert empty.state.rbar.shape == (0,)


def test_add_single_uses_one_uncertainty_check_and_cheap_policy_stays_cheap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[float] = []
    original = GaussianState.is_physical

    def counting_is_physical(self: GaussianState, *, atol: float = 1e-10) -> bool:
        calls.append(atol)
        return original(self, atol=atol)

    monkeypatch.setattr(GaussianState, "is_physical", counting_is_physical)
    tdm = TdmState.empty()
    m0 = mode_id("src", "out", 0)
    m1 = mode_id("src", "out", 1)
    tdm.add_single(m0, GaussianState.vacuum(1))
    assert len(calls) == 1
    tdm.add_single(m1, GaussianState.coherent(0.2))
    assert len(calls) == 2

    # The deferred slot policy stays cheap: only finite/exact-symmetry checks
    # run per append, so a symmetric nonphysical state is accepted until the
    # explicit slot-end validation.
    deferred = TdmState.empty()
    deferred.set_uncertainty_checks(False)
    deferred.add_single(
        mode_id("src", "out", 2),
        GaussianState(V=np.diag([-1.0, 0.5]), rbar=np.zeros(2)),
    )
    assert len(calls) == 2
    assert deferred.nmode == 1
    with pytest.raises(StateError, match="uncertainty"):
        deferred.validate(uncertainty=True)


def test_move_to_in_flight_rejects_mode_still_in_queue_after_activate() -> None:
    tdm = TdmState.empty()
    mode = mode_id("src", "out", 0, "coherent")
    tdm.inject(mode, InputState.coherent(0.2))
    tdm.move_to_in_flight(mode, "D", 2)
    tdm.activate(mode)
    assert tdm.status(mode) == "active"
    in_flight = tdm.in_flight
    records = dict(tdm.records)
    queues = {
        delay: {slot: list(queue) for slot, queue in by_slot.items()}
        for delay, by_slot in tdm._queues.items()
    }
    sequence = tdm._sequence

    with pytest.raises(StateError):
        tdm.move_to_in_flight(mode, "D", 3)
    with pytest.raises(StateError):
        tdm.move_to_in_flight(mode, "other", 4)

    assert tdm.in_flight == in_flight
    assert tdm.records == records
    assert tdm._queues == queues
    assert tdm._sequence == sequence
    assert tdm.status(mode) == "active"
    assert tdm.pop_due("D", 2) == (mode,)
    assert tdm.pop_due("D", 3) == ()
    assert tdm.pop_due("other", 4) == ()


def test_compact_retired_only_drops_covered_tombstones() -> None:
    tdm = TdmState.empty()
    m0 = mode_id("src", "out", 0, "coherent")
    m1 = mode_id("src", "out", 1, "coherent")
    m2 = mode_id("src", "out", 2, "coherent")
    for mode in (m0, m1, m2):
        tdm.inject(mode, InputState.vacuum())
    tdm.discard(m0)
    tdm.condition_homodyne(m1, 0.0, 0.0)
    tdm.keep(m2)

    # boundary 0 covers no slot-0 tombstone yet: both tombstones stay.
    assert tdm.compact_retired(0) == 0
    assert tdm.status(m0) == "discarded"
    assert tdm.status(m1) == "consumed"
    with pytest.raises(StateError, match="already exists"):
        tdm.inject(m0, InputState.vacuum())
    with pytest.raises(StateError, match="already exists"):
        tdm.inject(m1, InputState.vacuum())
    assert tdm.status(m2) == "kept"

    # boundary 1 covers slot 0 only.
    assert tdm.compact_retired(1) == 1
    assert m0 not in tdm.records
    assert m1 in tdm.records
    with pytest.raises(StateError, match="retired"):
        tdm.status(m0)
    with pytest.raises(StateError, match="retired"):
        tdm.inject(m0, InputState.vacuum())
    with pytest.raises(StateError, match="already exists"):
        tdm.inject(m1, InputState.vacuum())
    assert tdm.status(m2) == "kept"
    assert tdm.physical(m2) is not None

    # boundary 2 covers slot 1; the live kept record survives.
    assert tdm.compact_retired(2) == 1
    assert m1 not in tdm.records
    with pytest.raises(StateError, match="retired"):
        tdm.status(m1)
    with pytest.raises(StateError, match="retired"):
        tdm.inject(m1, InputState.vacuum())
    assert tdm.status(m2) == "kept"
    assert tdm.mode_ids == (m2,)

    # Non-EventKey ids are not covered by the slot boundary: keep the tombstone.
    legacy = "legacy-mode"  # type: ignore[assignment]
    legacy_tdm = TdmState.empty()
    legacy_tdm.add_single(legacy, GaussianState.vacuum(1))
    legacy_tdm.discard(legacy)
    assert legacy_tdm.compact_retired(10) == 0
    assert legacy_tdm.status(legacy) == "discarded"
    with pytest.raises(StateError, match="already exists"):
        legacy_tdm.inject(legacy, InputState.vacuum())
