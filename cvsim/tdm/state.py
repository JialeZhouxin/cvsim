"""Dense joint state with stable mode identities and lifecycle tracking.

``TdmState.state`` is a Gaussian state in xxpp order
(``r = (x_1..x_m, p_1..p_m)^T``, ħ=1, vacuum ``V = I/2``).
``TdmState.mode_ids`` lists the stable ids bound to physical indices in that
same order. Delays move references only; removed modes shift later physical
indices while every live mode keeps its stable id.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

import numpy as np

from cvsim.gaussian.observables import heterodyne_condition, homodyne_condition
from cvsim.gaussian.state import GaussianState
from cvsim.tdm._validation import is_finite_complex, is_finite_real, is_int
from cvsim.tdm.errors import StateError
from cvsim.tdm.network import EventKey, InputState, ModeId

ModeStatus = Literal["active", "in_flight", "kept", "consumed", "discarded"]
LIVE_STATUSES = frozenset({"active", "in_flight", "kept"})


def _empty_gaussian() -> GaussianState:
    return GaussianState(V=np.zeros((0, 0), dtype=float), rbar=np.zeros(0, dtype=float))


def _check_gaussian(
    state: GaussianState, *, uncertainty: bool = True, tolerant: bool = True
) -> None:
    if not isinstance(state, GaussianState):
        raise StateError("state must be a GaussianState")
    m = state.nmode
    if m == 0:
        if state.V.shape != (0, 0) or state.rbar.shape != (0,):
            raise StateError("empty state has wrong array shape")
        return
    if not (np.all(np.isfinite(state.V)) and np.all(np.isfinite(state.rbar))):
        raise StateError("state contains non-finite values")
    if tolerant:
        if not np.allclose(state.V, state.V.T, atol=1e-12, rtol=0):
            raise StateError("covariance is not symmetric")
    elif not np.array_equal(state.V, state.V.T):
        raise StateError("covariance is not symmetric")
    if uncertainty and not state.is_physical(atol=1e-10):
        raise StateError("state violates the uncertainty relation")


def input_state_to_gaussian(input_state: InputState) -> GaussianState:
    """Build the single-mode Gaussian state for one input declaration.

    Args:
        input_state: Declared input state kind and parameters.

    Returns:
        A single-mode :class:`GaussianState`: vacuum, coherent |α⟩ with
        ``⟨x⟩=√2 Re α, ⟨p⟩=√2 Im α``, or squeezed vacuum
        ``S(r, φ)=R(φ)S(r)R(−φ)`` (ħ=1, xxpp).

    Raises:
        StateError: for non-finite parameters or an unsupported kind.
    """

    return TdmState._single_state(input_state)


@dataclass(frozen=True)
class ModeRecord:
    """Current physical binding and lifecycle of one stable mode id.

    Attributes:
        mode: Stable mode id (:class:`EventKey` of the producing event).
        status: ``"active"``, ``"in_flight"``, ``"kept"``, ``"consumed"`` or
            ``"discarded"``.
        physical: Current physical mode index, or ``None`` after removal.
    """

    mode: ModeId
    status: ModeStatus
    physical: int | None


@dataclass(frozen=True)
class InFlight:
    """Reference held by a delay line.

    Attributes:
        mode: Stable id of the delayed mode.
        delay: Delay instance id owning the queue.
        due_slot: Absolute slot at which the mode becomes active again.
        sequence: Monotonic insertion tie-breaker for deterministic ordering.
    """

    mode: ModeId
    delay: str
    due_slot: int
    sequence: int = 0


class TdmState:
    """Dense Gaussian state plus stable mode references and delay queues.

    Physical mode order is the order of ``order``/``mode_ids``; the associated
    :class:`GaussianState` uses xxpp blocks (all x, then all p) with ħ=1 and
    vacuum ``V = I/2``. A mode id is minted by its producing event and never
    reused. Live modes are ``active`` (usable by gates), ``in_flight`` (held
    by a delay) or ``kept`` (retained, not gate-consumable); ``consumed`` and
    ``discarded`` modes have no physical index.

    Attributes:
        state: Joint Gaussian state over the current physical modes.
        order: Physical index → stable mode id.
        records: Stable mode id → :class:`ModeRecord` lifecycle entry.
    """

    def __init__(
        self,
        state: GaussianState | None = None,
        mode_ids: tuple[ModeId, ...] = (),
        statuses: tuple[ModeStatus, ...] | None = None,
        *,
        verify_uncertainty: bool = True,
    ) -> None:
        """Create a state bound to existing mode ids.

        Args:
            state: Optional Gaussian state; default is the valid empty state.
            mode_ids: Stable ids matching ``state.nmode`` in physical order.
            statuses: Optional live statuses matching ``mode_ids`` (default
                all ``"active"``).

        Raises:
            StateError: for count/duplicate mismatches, non-live statuses or
                an invalid/nonphysical Gaussian state.
        """

        self.state = _empty_gaussian() if state is None else state
        ids = tuple(mode_ids)
        self._verify_uncertainty = bool(verify_uncertainty)
        self._retired_below = 0
        if len(ids) != self.state.nmode:
            raise StateError(
                f"mode id count {len(ids)} does not match state nmode {self.state.nmode}"
            )
        if len(set(ids)) != len(ids):
            raise StateError("mode ids must be unique")
        if statuses is not None and len(statuses) != len(ids):
            raise StateError("status count must match mode id count")
        self.order: list[ModeId] = list(ids)
        self.records: dict[ModeId, ModeRecord] = {}
        for index, mode in enumerate(ids):
            status: ModeStatus = statuses[index] if statuses is not None else "active"
            if status not in LIVE_STATUSES:
                raise StateError(f"initial mode {mode!r} must be active/in_flight/kept")
            self.records[mode] = ModeRecord(mode=mode, status=status, physical=index)
        self._queues: dict[str, dict[int, list[InFlight]]] = {}
        self._sequence = 0
        if self._verify_uncertainty:
            self.validate()
        else:
            if self.state.nmode != len(self.order):
                raise StateError("state mode count does not match physical mode order")
            _check_gaussian(self.state, uncertainty=False, tolerant=False)

    @classmethod
    def empty(cls) -> TdmState:
        """Return an empty, valid :class:`TdmState` with zero modes.

        Returns:
            A new state with no modes and valid empty Gaussian arrays.
        """

        return cls()

    @classmethod
    def with_initial_vacuum(cls, delays: Mapping[str, int]) -> TdmState:
        """Create the cold-start vacuum tail in one allocation.

        For each delay id in sorted order and each position ``0..d-1`` an
        independent vacuum mode ``EventKey(delay, "inflight", position,
        "initial")`` is created in flight with due slot ``position``. This
        reproduces the sequential :meth:`add_single` + :meth:`move_to_in_flight`
        construction (mode order, insertion sequence and queue order) without
        repeated matrix growth or per-mode uncertainty checks.

        Args:
            delays: Mapping delay instance id → positive integer slots.

        Returns:
            A validated :class:`TdmState` over ``sum(delays.values())`` vacuum
            modes.

        Raises:
            StateError: for a non-positive/non-integer delay.
        """

        modes: list[ModeId] = []
        records: dict[ModeId, ModeRecord] = {}
        queues: dict[str, dict[int, list[InFlight]]] = {}
        sequence = 0
        for delay_id, delay_slots in sorted(delays.items()):
            if not isinstance(delay_id, str) or not delay_id:
                raise StateError("delay id must be a non-empty string")
            if not is_int(delay_slots) or delay_slots < 1:
                raise StateError(
                    f"delay {delay_id!r} must be a positive integer, got {delay_slots!r}"
                )
            by_slot: dict[int, list[InFlight]] = {}
            for position in range(delay_slots):
                mode = EventKey(delay_id, "inflight", position, "initial")
                modes.append(mode)
                records[mode] = ModeRecord(
                    mode=mode, status="in_flight", physical=len(modes) - 1
                )
                by_slot[position] = [
                    InFlight(
                        mode=mode,
                        delay=delay_id,
                        due_slot=position,
                        sequence=sequence,
                    )
                ]
                sequence += 1
            queues[delay_id] = by_slot
        nmode = len(modes)
        new = object.__new__(cls)
        new.state = GaussianState(
            V=np.eye(2 * nmode, dtype=float) * 0.5,
            rbar=np.zeros(2 * nmode, dtype=float),
        )
        new.order = modes
        new.records = records
        new._queues = queues
        new._sequence = sequence
        new._verify_uncertainty = True
        new._retired_below = 0
        new.validate()
        return new

    @classmethod
    def from_state(
        cls,
        state: GaussianState,
        mode_ids: tuple[ModeId, ...] | list[ModeId],
        statuses: tuple[ModeStatus, ...] | list[ModeStatus] | None = None,
    ) -> TdmState:
        """Bind a copy of an existing Gaussian state to fresh mode ids.

        Args:
            state: Gaussian state to copy (caller's arrays are not shared).
            mode_ids: Stable ids matching ``state.nmode`` in physical order.
            statuses: Optional live statuses matching ``mode_ids`` (default
                all ``"active"``).

        Returns:
            A new :class:`TdmState` owning an independent copy of ``state``.

        Raises:
            StateError: if counts mismatch, ids duplicate, or the state is
                nonphysical/non-finite.
        """

        ids = tuple(mode_ids)
        status_tuple = None if statuses is None else tuple(statuses)
        return cls(state.copy(), ids, status_tuple)

    @property
    def nmode(self) -> int:
        """Number of physical modes currently in the joint state.

        Returns:
            ``state.nmode``.
        """

        return self.state.nmode

    @property
    def mode_ids(self) -> tuple[ModeId, ...]:
        """Stable mode ids in current physical xxpp mode order.

        Returns:
            Tuple of live mode ids.
        """

        return tuple(self.order)

    @property
    def in_flight(self) -> tuple[InFlight, ...]:
        """All queued delay references ordered by ``(due_slot, sequence)``.

        Returns:
            Tuple of :class:`InFlight` entries across all delay queues.
        """

        entries = [
            entry
            for by_slot in self._queues.values()
            for queue in by_slot.values()
            for entry in queue
        ]
        return tuple(sorted(entries, key=lambda entry: (entry.due_slot, entry.sequence)))

    def _is_retired(self, mode: ModeId) -> bool:
        return (
            mode not in self.records
            and isinstance(mode, EventKey)
            and mode.slot < self._retired_below
        )

    def _record(self, mode: ModeId) -> ModeRecord:
        record = self.records.get(mode)
        if record is None:
            if self._is_retired(mode):
                raise StateError(
                    f"mode {mode!r} was retired before slot {self._retired_below}"
                )
            raise StateError(f"unknown mode {mode!r}")
        return record

    def _require_live(self, mode: ModeId) -> ModeRecord:
        record = self._record(mode)
        if record.status not in LIVE_STATUSES or record.physical is None:
            raise StateError(f"mode {mode!r} is {record.status} and no longer available")
        return record

    def _require_active(self, mode: ModeId) -> int:
        record = self._record(mode)
        if record.status != "active" or record.physical is None:
            raise StateError(f"mode {mode!r} is {record.status}, expected active")
        return record.physical

    def status(self, mode: ModeId) -> ModeStatus:
        """Return the lifecycle status recorded for ``mode``.

        Args:
            mode: Stable mode id, including removed ones.

        Returns:
            One of ``active``, ``in_flight``, ``kept``, ``consumed`` or
            ``discarded``.

        Raises:
            StateError: if ``mode`` was never created.
        """

        return self._record(mode).status

    def physical(self, mode: ModeId) -> int | None:
        """Return the physical mode index for ``mode`` or ``None`` if removed.

        Args:
            mode: Stable mode id.

        Returns:
            Zero-based physical mode index, or ``None`` for removed modes.

        Raises:
            StateError: if ``mode`` was never created.
        """

        return self._record(mode).physical

    @staticmethod
    def _single_state(input_state: InputState) -> GaussianState:
        if input_state.kind == "vacuum":
            return GaussianState.vacuum(1)
        if input_state.kind == "coherent":
            alpha = complex(input_state.alpha)
            if not is_finite_complex(alpha):
                raise StateError("coherent input alpha must be finite")
            return GaussianState.coherent(alpha)
        if input_state.kind == "squeezed":
            if not (
                math.isfinite(float(input_state.r))
                and math.isfinite(float(input_state.phi))
            ):
                raise StateError("squeezed input parameters must be finite")
            return GaussianState.squeezed(float(input_state.r), float(input_state.phi))
        raise StateError(f"unsupported input state kind {input_state.kind!r}")

    def inject(self, mode: ModeId, input_state: InputState) -> ModeId:
        """Create and append a new active mode from a declared input state.

        Args:
            mode: Fresh stable mode id; reusing an existing id is rejected.
            input_state: Vacuum, coherent or squeezed input declaration.

        Returns:
            ``mode`` for convenient chaining.

        Raises:
            StateError: if ``mode`` already exists, the input kind is
                unsupported, parameters are non-finite, or validation fails.
        """

        if mode in self.records:
            raise StateError(f"mode id {mode!r} already exists; source events need a new id")
        if self._is_retired(mode):
            raise StateError(f"mode id {mode!r} was retired")
        self.add_single(mode, self._single_state(input_state))
        return mode

    def add_single(
        self,
        mode: ModeId,
        single: GaussianState,
        *,
        status: ModeStatus = "active",
    ) -> ModeId:
        """Append a single-mode Gaussian state under a fresh mode id.

        The state is copied into the joint state (via ``copy`` when empty or
        :meth:`GaussianState.product` otherwise), so the caller keeps ownership
        of ``single``.

        Args:
            mode: Fresh stable mode id.
            single: Single-mode Gaussian state to append.
            status: Initial live status (``active``, ``in_flight`` or ``kept``).

        Returns:
            ``mode``.

        Raises:
            StateError: if ``mode`` exists, ``single`` is not a physical
                single-mode state, or ``status`` is not a live status.
        """

        if mode in self.records:
            raise StateError(f"mode id {mode!r} already exists")
        if self._is_retired(mode):
            raise StateError(f"mode id {mode!r} was retired")
        if status not in LIVE_STATUSES:
            raise StateError(f"cannot add a mode with status {status!r}")
        if not isinstance(single, GaussianState) or single.nmode != 1:
            raise StateError("add_single requires a single-mode GaussianState")
        _check_gaussian(single, uncertainty=False)
        new_state = single.copy() if self.nmode == 0 else GaussianState.product(self.state, single)
        if new_state.nmode != len(self.order) + 1:
            raise StateError("state mode count does not match physical mode order")
        if self._verify_uncertainty:
            # Validate the prospective state before touching any container, so
            # a rejected append leaves the state and lifecycle untouched. The
            # full uncertainty check runs exactly once on the formed state.
            self._validate_bindings()
            _check_gaussian(new_state, uncertainty=True)
        else:
            # Cheap slot-policy path: finite/exact-symmetry only; the full
            # uncertainty check remains mandatory at slot end.
            _check_gaussian(new_state, uncertainty=False, tolerant=False)
        self.state = new_state
        self.order.append(mode)
        self.records[mode] = ModeRecord(mode=mode, status=status, physical=len(self.order) - 1)
        return mode

    def move_to_in_flight(self, mode: ModeId, delay: str, due_slot: int) -> None:
        """Park an active mode in a delay queue for an absolute arrival slot.

        The mode stays in the joint state; only its lifecycle status changes.
        A monotonic insertion sequence keeps ordering deterministic.

        Args:
            mode: Currently active mode id.
            delay: Non-empty delay instance id selecting a queue.
            due_slot: Non-negative absolute slot at which the mode arrives.

        Raises:
            StateError: if ``mode`` is not active or already queued, or
                ``delay``/``due_slot`` are invalid.
        """

        self._require_active(mode)
        if not isinstance(delay, str) or not delay:
            raise StateError("delay id must be a non-empty string")
        if not is_int(due_slot) or due_slot < 0:
            raise StateError("due_slot must be a non-negative integer")
        if any(
            entry.mode == mode
            for by_slot in self._queues.values()
            for queue in by_slot.values()
            for entry in queue
        ):
            raise StateError(f"mode {mode!r} is already in flight")
        record = self._record(mode)
        self.records[mode] = ModeRecord(mode=mode, status="in_flight", physical=record.physical)
        self._queues.setdefault(delay, {}).setdefault(due_slot, []).append(
            InFlight(mode=mode, delay=delay, due_slot=due_slot, sequence=self._sequence)
        )
        self._sequence += 1

    def activate(self, mode: ModeId) -> None:
        """Mark an in-flight mode active when its scheduled arrival is reached.

        Does not remove any queue entry (use :meth:`pop_due`) and keeps the
        physical index unchanged.

        Args:
            mode: Mode currently in flight.

        Raises:
            StateError: if ``mode`` is not in flight.
        """

        record = self._record(mode)
        if record.status != "in_flight" or record.physical is None:
            raise StateError(f"mode {mode!r} is {record.status}, expected in_flight")
        self.records[mode] = ModeRecord(
            mode=mode, status="active", physical=record.physical
        )

    def mark_in_flight(self, mode: ModeId) -> None:
        """Park an active mode for an absolute-slot delay without a queue entry.

        The finite-expansion path keeps its own arrival list; the runtime uses
        :meth:`move_to_in_flight`. The physical index is preserved.

        Args:
            mode: Currently active mode id.

        Raises:
            StateError: if ``mode`` is not active.
        """

        physical = self._require_active(mode)
        self.records[mode] = ModeRecord(
            mode=mode, status="in_flight", physical=physical
        )

    def pop_due(self, delay: str, slot: int) -> tuple[ModeId, ...]:
        """Pop every delay entry due at ``slot`` and reactivate each mode.

        Args:
            delay: Delay instance id selecting a queue.
            slot: Absolute slot being started.

        Returns:
            Mode ids due exactly at ``slot`` in insertion-sequence order, now
            marked active.

        Raises:
            StateError: if the queue still holds any entry due before ``slot``
                (a missed arrival) or an entry refers to an unknown mode.
        """

        by_slot = self._queues.get(delay)
        if not by_slot:
            return ()
        missed_slots = [due_slot for due_slot in by_slot if due_slot < slot]
        if missed_slots:
            missed_count = sum(len(by_slot[due_slot]) for due_slot in missed_slots)
            raise StateError(
                f"delay {delay!r}: missed {missed_count} due reference(s) before slot {slot}"
            )
        due_entries = by_slot.pop(slot, None)
        if due_entries is None:
            return ()
        due = sorted(due_entries, key=lambda entry: entry.sequence)
        for entry in due:
            record = self._record(entry.mode)
            self.records[entry.mode] = ModeRecord(
                mode=entry.mode, status="active", physical=record.physical
            )
        return tuple(entry.mode for entry in due)

    def replace_modes(
        self,
        inputs: tuple[ModeId, ...] | list[ModeId],
        outputs: tuple[ModeId, ...] | list[ModeId],
        new_state: GaussianState,
        *,
        _trusted: bool = False,
    ) -> tuple[ModeId, ...]:
        """Replace gate input modes with fresh output modes in one update.

        Input ``i`` and output ``i`` share the same physical mode position;
        inputs become ``consumed`` with no physical index and outputs become
        ``active`` with the input's index. ``new_state`` must already be the
        transformed full joint state in the current xxpp ordering.

        Args:
            inputs: Non-empty distinct active input mode ids in port order.
            outputs: Equally long distinct fresh output ids in port order.
            new_state: Full Gaussian state with the same number of modes.
            _trusted: Internal runtime fast path: the caller already updated
                the exclusive working state's affected blocks and checked
                their finite/symmetric values; full uncertainty/binding checks
                remain mandatory at slot end.

        Returns:
            Tuple of the newly bound output ids.

        Raises:
            StateError: for empty/mismatched lists, repeated ids, existing
                output ids, non-active or duplicate physical inputs, or an
                invalid/nonphysical replacement state.
        """

        ins = tuple(inputs)
        outs = tuple(outputs)
        if not ins or len(ins) != len(outs):
            raise StateError("replace_modes needs non-empty input/output lists of equal length")
        if not isinstance(new_state, GaussianState) or new_state.nmode != self.nmode:
            raise StateError("replacement state must have the same mode count")
        if len(set(ins)) != len(ins) or len(set(outs)) != len(outs):
            raise StateError("input and output mode ids must be unique")
        for mode in outs:
            if mode in self.records:
                raise StateError(f"output mode id {mode!r} already exists")
            if self._is_retired(mode):
                raise StateError(f"output mode id {mode!r} was retired")
        phys = [self._require_active(mode) for mode in ins]
        if len(set(phys)) != len(phys):
            raise StateError("gate inputs must refer to distinct physical modes")
        if _trusted and self._verify_uncertainty:
            raise StateError(
                "trusted replacement is only valid when per-event uncertainty checking is disabled"
            )
        if not _trusted:
            _check_gaussian(
                new_state,
                uncertainty=self._verify_uncertainty,
                tolerant=self._verify_uncertainty,
            )
        self.state = new_state
        for old, new, index in zip(ins, outs, phys, strict=True):
            self.records[old] = ModeRecord(mode=old, status="consumed", physical=None)
            self.records[new] = ModeRecord(mode=new, status="active", physical=index)
            self.order[index] = new
        if self._verify_uncertainty:
            self._validate_bindings()
        else:
            # Cheap post-mutation checks; full bindings are verified at slot end.
            if self.state.nmode != len(self.order):
                raise StateError("state mode count does not match physical mode order")
            for old, new, index in zip(ins, outs, phys, strict=True):
                if self.order[index] != new or self.records[new].physical != index:
                    raise StateError("gate replacement broke a physical binding")
                if self.records[old].status != "consumed":
                    raise StateError("gate input was not marked consumed")
        return outs

    def keep(self, mode: ModeId) -> None:
        """Retain an active mode in the joint state without consuming it.

        A kept mode remains live and counted in mode metrics, but it is no
        longer active, so later gates cannot use it.

        Args:
            mode: Active mode id.

        Raises:
            StateError: if ``mode`` is not active.
        """

        self._require_active(mode)
        record = self._record(mode)
        self.records[mode] = ModeRecord(mode=mode, status="kept", physical=record.physical)

    def _remove_mode_with_state(
        self, mode: ModeId, new_state: GaussianState, status: ModeStatus
    ) -> None:
        physical = self._require_active(mode)
        if new_state.nmode != self.nmode - 1:
            raise StateError("measurement/discard must remove exactly one mode")
        _check_gaussian(
            new_state,
            uncertainty=self._verify_uncertainty,
            tolerant=self._verify_uncertainty,
        )
        self.order.pop(physical)
        self.records[mode] = ModeRecord(mode=mode, status=status, physical=None)
        # Live records are exactly the entries in ``order``; tombstones have
        # physical=None. Updating by order costs O(live modes), not O(history).
        for index in range(physical, len(self.order)):
            other = self.order[index]
            record = self.records[other]
            self.records[other] = ModeRecord(
                mode=other, status=record.status, physical=index
            )
        self.state = new_state
        if self._verify_uncertainty:
            self._validate_bindings()
        else:
            if self.state.nmode != len(self.order):
                raise StateError("state mode count does not match physical mode order")
            for index in range(physical, len(self.order)):
                other = self.order[index]
                if self.records[other].physical != index:
                    raise StateError("mode removal broke a physical binding")

    def discard(self, mode: ModeId) -> None:
        """Trace out (discard) an active mode and remove it physically.

        Uses :meth:`GaussianState.remove_mode` and shifts later physical
        indices down while preserving stable ids and lifecycle records.

        Args:
            mode: Active mode id to discard.

        Raises:
            StateError: if ``mode`` is not active or removal fails validation.
        """

        physical = self._require_active(mode)
        new_state = self.state.remove_mode(physical)
        self._remove_mode_with_state(mode, new_state, "discarded")

    def condition_homodyne(self, mode: ModeId, phi: float, outcome: float) -> float:
        """Condition an active mode on a real homodyne outcome and delete it.

        Applies :func:`cvsim.gaussian.observables.homodyne_condition` to the
        quadrature ``x_φ = x cos φ + p sin φ``. That function leaves a singular
        measured mode, so this method removes the mode exactly once and marks
        it ``consumed``; higher physical indices are shifted down.

        Args:
            mode: Active mode id to measure.
            phi: Quadrature angle in radians (finite real).
            outcome: Measured real value (finite).

        Returns:
            ``float(outcome)``.

        Raises:
            StateError: if ``mode`` is not active, parameters are not finite
                real numbers, or the conditioned state fails validation.
        """

        physical = self._require_active(mode)
        if not is_finite_real(phi):
            raise StateError("homodyne angle must be a finite real number")
        if not is_finite_real(outcome):
            raise StateError("homodyne outcome must be a finite real number")
        conditioned = homodyne_condition(self.state, physical, float(phi), float(outcome))
        # Homodyne conditioning deliberately leaves a singular mode; the
        # caller removes it exactly once before validating the final state.
        new_state = conditioned.remove_mode(physical)
        self._remove_mode_with_state(mode, new_state, "consumed")
        return float(outcome)

    def condition_heterodyne(self, mode: ModeId, outcome: complex) -> complex:
        """Condition an active mode on a complex heterodyne outcome and delete it.

        Applies :func:`cvsim.gaussian.observables.heterodyne_condition`
        (dual-quadrature POVM, ``β = (x + i p)/√2``), which already removes
        the measured mode. This method records that single deletion exactly
        once and marks the mode ``consumed``.

        Args:
            mode: Active mode id to measure.
            outcome: Finite complex heterodyne outcome β.

        Returns:
            ``complex(outcome)``.

        Raises:
            StateError: if ``mode`` is not active, ``outcome`` is not a finite
                number, or the conditioned state fails validation.
        """

        physical = self._require_active(mode)
        if isinstance(outcome, bool) or not isinstance(outcome, (int, float, complex)):
            raise StateError("heterodyne outcome must be a finite complex number")
        beta = complex(outcome)
        if not is_finite_complex(beta):
            raise StateError("heterodyne outcome must be finite")
        # heterodyne_condition already removes the measured mode.
        new_state = heterodyne_condition(self.state, physical, beta)
        self._remove_mode_with_state(mode, new_state, "consumed")
        return beta

    def reduced(self, mode_ids: tuple[ModeId, ...] | list[ModeId]) -> GaussianState:
        """Return the reduced Gaussian state for selected live modes.

        Mode ids may refer to active, in-flight or kept modes. The result is
        ordered exactly as requested and keeps xxpp blocks:
        ``idx = physical + [index + nmode for index in physical]``.

        Args:
            mode_ids: Live mode ids in the desired order; empty selects the
                valid empty state.

        Returns:
            A new :class:`GaussianState` over the requested modes.

        Raises:
            StateError: for duplicate or unknown/non-live mode ids.
        """

        ids = tuple(mode_ids)
        if not ids:
            return _empty_gaussian()
        if len(set(ids)) != len(ids):
            raise StateError("reduced() mode ids must be unique")
        physical: list[int] = []
        for mode in ids:
            record = self._require_live(mode)
            if record.physical is None:
                raise StateError(f"mode {mode!r} has no physical index")
            physical.append(record.physical)
        m = self.nmode
        idx = physical + [i + m for i in physical]
        return GaussianState(
            V=self.state.V[np.ix_(idx, idx)],
            rbar=self.state.rbar[idx],
        )

    def _validate_bindings(self) -> None:
        if self.state.nmode != len(self.order):
            raise StateError("state mode count does not match physical mode order")
        if len(set(self.order)) != len(self.order):
            raise StateError("physical mode order contains duplicate ids")
        for index, mode in enumerate(self.order):
            record = self.records.get(mode)
            if record is None:
                raise StateError(f"mode {mode!r} is missing a lifecycle record")
            if record.status not in LIVE_STATUSES or record.physical != index:
                raise StateError(f"mode {mode!r} has an inconsistent physical binding")
        for mode, record in self.records.items():
            if record.status in LIVE_STATUSES:
                if record.physical is None or not 0 <= record.physical < len(self.order):
                    raise StateError(f"live mode {mode!r} has an invalid physical index")
                if self.order[record.physical] != mode:
                    raise StateError(f"live mode {mode!r} is bound to the wrong index")
            elif record.physical is not None:
                raise StateError(f"removed mode {mode!r} still has a physical index")

    def set_uncertainty_checks(self, enabled: bool) -> None:
        """Enable or defer the expensive full uncertainty check.

        Disabling is only for an exclusive internal working copy in the
        validated whole-slot policy: finite/symmetry and lifecycle checks still
        run on every mutation; the full uncertainty check runs explicitly at
        slot end. Public states are always returned with checks enabled.

        Args:
            enabled: Whether ``validate()`` performs the uncertainty test.

        Returns:
            ``None``.
        """

        self._verify_uncertainty = bool(enabled)

    def compact_retired(self, boundary_slot: int) -> int:
        """Drop tombstones for removed modes and remember the retired boundary.

        Only consumed/discarded :class:`EventKey` tombstones whose slot is
        before ``boundary_slot`` are dropped; all live modes (active,
        in-flight, kept) and uncovered tombstones stay. IDs removed in slots
        before ``boundary_slot`` cannot be reused or looked up again, so
        compaction never revives a stale handle.

        Args:
            boundary_slot: Committed slot boundary (non-negative integer).

        Returns:
            Number of tombstone records removed.

        Raises:
            StateError: for an invalid boundary.
        """

        if not is_int(boundary_slot) or boundary_slot < 0:
            raise StateError("boundary_slot must be a non-negative integer")
        boundary = int(boundary_slot)
        before = len(self.records)
        self.records = {
            mode: record
            for mode, record in self.records.items()
            if record.status in LIVE_STATUSES
            or not (isinstance(mode, EventKey) and mode.slot < boundary)
        }
        self._retired_below = max(self._retired_below, boundary)
        return before - len(self.records)

    def validate(self, *, uncertainty: bool | None = None) -> None:
        """Check consistency of state arrays, physical order and records.

        Args:
            uncertainty: Optional override for the uncertainty check; ``None``
                uses the state's current check setting (enabled by default).

        Returns:
            ``None``.

        Raises:
            StateError: if the mode count or physical bindings disagree, or
                the state arrays are non-finite, asymmetric or violate the
                uncertainty relation.
        """

        self._validate_bindings()
        check = self._verify_uncertainty if uncertainty is None else bool(uncertainty)
        _check_gaussian(self.state, uncertainty=check, tolerant=check)

    def copy(self) -> TdmState:
        """Return an independent copy of the state.

        Copies the Gaussian arrays, record/order containers and all delay queue
        lists; the returned state shares no mutable structure with ``self``.

        Returns:
            A new :class:`TdmState`.
        """

        new = object.__new__(TdmState)
        new.state = self.state.copy()
        new.records = dict(self.records)
        new.order = list(self.order)
        new._queues = {
            delay: {due_slot: list(queue) for due_slot, queue in by_slot.items()}
            for delay, by_slot in self._queues.items()
        }
        new._sequence = self._sequence
        new._verify_uncertainty = self._verify_uncertainty
        new._retired_below = self._retired_below
        return new
