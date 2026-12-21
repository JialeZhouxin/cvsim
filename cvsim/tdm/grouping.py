"""Strict state grouping for TDM networks (P6A / V07c).

Independent sources and initial delay vacua start in separate Gaussian groups.
Single-mode gates stay inside their group; any multi-input gate merges the
complete groups of its inputs before applying the local gate.  Splitting is
allowed only when the complete cross-covariance block between the two sides is
exactly zero (full-block proof, no tolerance and no automatic zeroing of weak
correlations).  The default dense runtime is untouched; this module is an
opt-in strict executor / state container used for equivalence checks and cost
measurement.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.gaussian.observables import (
    heterodyne_condition,
    heterodyne_mean,
    heterodyne_sample,
    homodyne_condition,
    homodyne_mean,
    homodyne_sample,
)
from cvsim.gaussian.state import GaussianState
from cvsim.tdm._gates import apply_local_gate, apply_optical_gate
from cvsim.tdm.budget import enforce_grouping_budget, estimate_grouping_memory
from cvsim.tdm.compiler import Plan
from cvsim.tdm.config import (
    RunConfig,
    Slice,
    input_for,
    validate_config,
)
from cvsim.tdm.errors import (
    BudgetError,
    DuplicateEventError,
    MissingReadoutError,
    RunError,
    StateError,
)
from cvsim.tdm.measurement import (
    MeasurementRecord,
    event_rng,
    resolve_event_params,
)
from cvsim.tdm.network import (
    MEASUREMENT_KINDS,
    OPTICAL_GATE_KINDS,
    SOURCE_KINDS,
    EventKey,
    InputState,
    ModeId,
)
from cvsim.tdm.state import InFlight, input_state_to_gaussian

GROUPING_VERSION = "strict_grouping_v1"
_COV_BYTES_PER_MODE2 = 32
_MEAN_BYTES_PER_MODE = 16
# Diagnostic event lists are capped so long runs cannot grow without bound;
# aggregate counters stay exact and truncation is reported explicitly.
MAX_MERGE_EVENTS = 256
MAX_SPLIT_ATTEMPTS = 256


class GroupingError(StateError):
    """Structured strict-grouping error."""

    def __init__(self, message: str, *, code: str = "grouping_error") -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class MergeRecord:
    left_size: int
    right_size: int
    combined_size: int
    copied_bytes: int
    elapsed_s: float
    gate: str = ""


@dataclass(frozen=True)
class SplitResult:
    proven: bool
    applied: bool
    reason: str
    scanned_entries: int
    cross_block_max_abs: float
    new_group_ids: tuple[int, ...] = ()
    copied_bytes: int = 0
    elapsed_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "proven": self.proven,
            "applied": self.applied,
            "reason": self.reason,
            "scanned_entries": self.scanned_entries,
            "cross_block_max_abs": self.cross_block_max_abs,
            "new_group_ids": list(self.new_group_ids),
            "copied_bytes": self.copied_bytes,
            "elapsed_s": self.elapsed_s,
        }


@dataclass
class _Group:
    gid: int
    modes: list[ModeId]
    state: GaussianState


def _sub_state(state: GaussianState, local_indices: Sequence[int]) -> GaussianState:
    m = state.nmode
    idx = [int(i) for i in local_indices]
    if not idx:
        return GaussianState(V=np.zeros((0, 0)), rbar=np.zeros(0))
    xxpp = idx + [m + i for i in idx]
    return GaussianState(
        V=state.V[np.ix_(xxpp, xxpp)].copy(),
        rbar=state.rbar[xxpp].copy(),
    )


class GroupedState:
    """Multiple independent Gaussian blocks with stable mode identities."""

    def __init__(self) -> None:
        self.groups: dict[int, _Group] = {}
        self._mode_group: dict[ModeId, int] = {}
        self._status: dict[ModeId, str] = {}
        self._queues: dict[str, dict[int, list[InFlight]]] = {}
        self._sequence = 0
        self._next_gid = 1
        self.force_single_group = False
        self.merge_events: list[MergeRecord] = []
        self.merge_events_dropped = 0
        self.merge_count = 0
        self.same_group_merge_count = 0
        self.merge_copy_bytes = 0
        self.merge_copy_time_s = 0.0
        self.split_count = 0
        self.split_scan_count = 0
        self.split_scan_entries = 0
        self.split_scan_time_s = 0.0
        self.split_copy_bytes = 0
        self.split_copy_time_s = 0.0
        self.split_attempts: list[dict[str, Any]] = []
        self.split_attempts_total = 0
        self.split_attempts_dropped = 0
        self.peak_group_count = 0
        self.peak_mode_count = 0
        self.peak_grouped_bytes = 0
        self.peak_single_bytes = 0

    def footprint_bytes(self) -> dict[str, int]:
        """Estimate live grouped state bytes, including queues and diagnostics."""

        covariance = sum(int(g.state.V.nbytes) for g in self.groups.values())
        mean = sum(int(g.state.rbar.nbytes) for g in self.groups.values())
        bookkeeping = (
            len(self._mode_group) * 64
            + len(self._status) * 48
            + sum(
                len(entries) * 128
                for by_slot in self._queues.values()
                for entries in by_slot.values()
            )
            + sum(len(group.modes) for group in self.groups.values()) * 64
        )
        diagnostics = (
            len(self.merge_events) * 160
            + len(self.split_attempts) * 320
        )
        total = covariance + mean + bookkeeping + diagnostics
        return {
            "covariance_bytes": int(covariance),
            "mean_bytes": int(mean),
            "bookkeeping_bytes": int(bookkeeping),
            "diagnostics_bytes": int(diagnostics),
            "state_bytes": int(total),
        }

    # -- construction ------------------------------------------------------

    @classmethod
    def empty(cls) -> GroupedState:
        return cls()

    @classmethod
    def with_initial_vacuum(cls, delays: Mapping[str, int]) -> GroupedState:
        state = cls()
        for delay_id, slots in sorted(delays.items()):
            for position in range(int(slots)):
                mode = EventKey(delay_id, "inflight", position, "initial")
                state._add_group(
                    [mode],
                    GaussianState.vacuum(1),
                    status="in_flight",
                )
                state._queues.setdefault(delay_id, {}).setdefault(position, []).append(
                    InFlight(
                        mode=mode,
                        delay=delay_id,
                        due_slot=position,
                        sequence=state._sequence,
                    )
                )
                state._sequence += 1
        state._note_peaks()
        return state

    def copy(self) -> GroupedState:
        clone = GroupedState()
        for gid, group in self.groups.items():
            clone.groups[gid] = _Group(
                gid=gid,
                modes=list(group.modes),
                state=group.state.copy(),
            )
        clone._mode_group = dict(self._mode_group)
        clone._status = dict(self._status)
        clone._queues = {
            delay: {slot: list(entries) for slot, entries in by_slot.items()}
            for delay, by_slot in self._queues.items()
        }
        clone._sequence = self._sequence
        clone._next_gid = self._next_gid
        clone.force_single_group = self.force_single_group
        clone.merge_events = list(self.merge_events)
        for name in (
            "merge_events_dropped",
            "merge_count",
            "same_group_merge_count",
            "merge_copy_bytes",
            "merge_copy_time_s",
            "split_count",
            "split_scan_count",
            "split_scan_entries",
            "split_scan_time_s",
            "split_copy_bytes",
            "split_copy_time_s",
            "split_attempts_total",
            "split_attempts_dropped",
            "peak_group_count",
            "peak_mode_count",
            "peak_grouped_bytes",
            "peak_single_bytes",
        ):
            setattr(clone, name, getattr(self, name))
        clone.split_attempts = [dict(item) for item in self.split_attempts]
        return clone

    # -- properties --------------------------------------------------------

    @property
    def nmode(self) -> int:
        return sum(len(group.modes) for group in self.groups.values())

    @property
    def mode_ids(self) -> tuple[ModeId, ...]:
        out: list[ModeId] = []
        for gid in sorted(self.groups):
            out.extend(self.groups[gid].modes)
        return tuple(out)

    @property
    def group_sizes(self) -> tuple[int, ...]:
        return tuple(len(self.groups[gid].modes) for gid in sorted(self.groups))

    @property
    def in_flight(self) -> tuple[InFlight, ...]:
        entries = [
            entry
            for by_slot in self._queues.values()
            for queue in by_slot.values()
            for entry in queue
        ]
        return tuple(sorted(entries, key=lambda entry: (entry.due_slot, entry.sequence)))

    def status(self, mode: ModeId) -> str:
        if mode not in self._status:
            raise GroupingError(f"unknown mode {mode!r}")
        return self._status[mode]

    def compact_removed(self, boundary_slot: int) -> int:
        """Drop consumed/discarded tombstones from slots before the boundary."""

        removed = 0
        for mode, status in list(self._status.items()):
            if (
                status in {"consumed", "discarded"}
                and isinstance(mode, EventKey)
                and mode.slot < boundary_slot
            ):
                del self._status[mode]
                removed += 1
        return removed

    # -- validation --------------------------------------------------------

    def validate_group(self, gid: int, *, uncertainty: bool = True) -> None:
        """Validate one live group's binding and Gaussian state."""

        if gid not in self.groups:
            raise GroupingError(f"unknown group {gid}")
        group = self.groups[gid]
        if group.gid != gid:
            raise GroupingError(f"group {gid} has mismatched gid {group.gid}")
        if not group.modes:
            raise GroupingError(f"group {gid} has no modes")
        if len(group.modes) != group.state.nmode:
            raise GroupingError(
                f"group {gid} mode count {len(group.modes)} does not match "
                f"state nmode {group.state.nmode}"
            )
        if len(set(group.modes)) != len(group.modes):
            raise GroupingError(f"group {gid} contains duplicate modes")
        for mode in group.modes:
            if self._mode_group.get(mode) != gid:
                raise GroupingError(f"mode {mode!r} is not mapped to group {gid}")
            if self._status.get(mode) not in {"active", "in_flight", "kept"}:
                raise GroupingError(f"grouped mode {mode!r} is not live")
        state = group.state
        if not (np.all(np.isfinite(state.V)) and np.all(np.isfinite(state.rbar))):
            raise GroupingError(f"group {gid} state contains non-finite values")
        if uncertainty:
            if not np.allclose(state.V, state.V.T, atol=1e-12, rtol=0):
                raise GroupingError(f"group {gid} covariance is not symmetric")
            if not state.is_physical(atol=1e-10):
                raise GroupingError(f"group {gid} state violates the uncertainty relation")
        elif not np.array_equal(state.V, state.V.T):
            raise GroupingError(f"group {gid} covariance is not symmetric")

    def validate(self, *, uncertainty: bool = True) -> None:
        """Validate group bindings and Gaussian states like ``TdmState.validate``.

        With ``uncertainty=False`` only finiteness, exact symmetry and
        structural consistency are checked (slot-policy cheap check).  With
        ``uncertainty=True`` symmetry is checked to ``1e-12`` and every group
        state must satisfy the uncertainty relation.
        """

        live: set[ModeId] = set()
        for gid in self.groups:
            self.validate_group(gid, uncertainty=uncertainty)
            live.update(self.groups[gid].modes)
        if len(live) != sum(len(group.modes) for group in self.groups.values()):
            raise GroupingError("mode appears in multiple groups")
        if set(self._mode_group) != live:
            raise GroupingError("live group mode map is inconsistent")
        live_status = {
            mode
            for mode, status in self._status.items()
            if status in {"active", "in_flight", "kept"}
        }
        if live_status != live:
            raise GroupingError("live lifecycle status does not match live groups")

    # -- group bookkeeping -------------------------------------------------

    def _record_merge(self, record: MergeRecord) -> None:
        if len(self.merge_events) < MAX_MERGE_EVENTS:
            self.merge_events.append(record)
        else:
            self.merge_events_dropped += 1

    def _record_split_attempt(self, item: dict[str, Any]) -> None:
        self.split_attempts_total += 1
        if len(self.split_attempts) < MAX_SPLIT_ATTEMPTS:
            self.split_attempts.append(item)
        else:
            self.split_attempts_dropped += 1

    def _note_peaks(self) -> None:
        sizes = [len(group.modes) for group in self.groups.values()]
        total = sum(sizes)
        grouped = _COV_BYTES_PER_MODE2 * sum(size * size for size in sizes)
        single = _COV_BYTES_PER_MODE2 * total * total
        self.peak_group_count = max(self.peak_group_count, len(sizes))
        self.peak_mode_count = max(self.peak_mode_count, total)
        self.peak_grouped_bytes = max(self.peak_grouped_bytes, grouped)
        self.peak_single_bytes = max(self.peak_single_bytes, single)

    def _add_group(
        self,
        modes: Sequence[ModeId],
        state: GaussianState,
        *,
        status: str = "active",
        overwrite: bool = False,
    ) -> int:
        ids = list(modes)
        if len(ids) != state.nmode:
            raise GroupingError("group mode count does not match state nmode")
        if len(set(ids)) != len(ids):
            raise GroupingError("group modes must be unique")
        if not overwrite:
            for mode in ids:
                if mode in self._status:
                    raise GroupingError(f"mode {mode!r} already exists")
        gid = self._next_gid
        self._next_gid += 1
        self.groups[gid] = _Group(gid=gid, modes=ids, state=state.copy())
        for mode in ids:
            self._mode_group[mode] = gid
            if not (overwrite and mode in self._status):
                self._status[mode] = status
        self._note_peaks()
        return gid

    def add_group_with_state(
        self,
        modes: Sequence[ModeId],
        state: GaussianState,
        *,
        status: str = "active",
    ) -> int:
        """Expose explicit group construction (used by split/counterexample tests)."""

        return self._add_group(modes, state, status=status)

    def _group_and_index(self, mode: ModeId) -> tuple[_Group, int]:
        if self._status.get(mode) != "active":
            raise GroupingError(f"mode {mode!r} is not active")
        gid = self._mode_group.get(mode)
        if gid is None or gid not in self.groups:
            raise GroupingError(f"mode {mode!r} has no live group")
        group = self.groups[gid]
        try:
            local = group.modes.index(mode)
        except ValueError as exc:  # pragma: no cover - invariant guard
            raise GroupingError(f"mode {mode!r} is not in its group") from exc
        return group, local

    def _remove_mode_from_group(
        self,
        group: _Group,
        local: int,
        mode: ModeId,
        status: str,
        new_state: GaussianState,
    ) -> None:
        group.modes.pop(local)
        group.state = new_state
        self._mode_group.pop(mode, None)
        self._status[mode] = status
        if not group.modes:
            del self.groups[group.gid]
        self._note_peaks()

    # -- state operations --------------------------------------------------

    def inject(self, mode: ModeId, input_state: InputState) -> ModeId:
        single = input_state_to_gaussian(input_state)
        self._add_group([mode], single, status="active")
        return mode

    def merge_groups(self, gids: Sequence[int], *, gate: str = "") -> int:
        ordered: list[int] = []
        for gid in gids:
            if gid not in self.groups:
                raise GroupingError(f"unknown group {gid}")
            if gid not in ordered:
                ordered.append(gid)
        if not ordered:
            raise GroupingError("merge_groups requires at least one group")
        target_gid = ordered[0]
        target = self.groups[target_gid]
        for other_gid in ordered[1:]:
            other = self.groups[other_gid]
            left_size = len(target.modes)
            right_size = len(other.modes)
            start = time.perf_counter_ns()
            merged = GaussianState.product(target.state, other.state)
            elapsed = max(time.perf_counter_ns() - start, 1) / 1e9
            copied = (
                _COV_BYTES_PER_MODE2 * merged.nmode * merged.nmode
                + _MEAN_BYTES_PER_MODE * 2 * merged.nmode
            )
            target.modes.extend(other.modes)
            target.state = merged
            for mode in other.modes:
                self._mode_group[mode] = target_gid
            del self.groups[other_gid]
            record = MergeRecord(
                left_size=left_size,
                right_size=right_size,
                combined_size=merged.nmode,
                copied_bytes=copied,
                elapsed_s=elapsed,
                gate=gate,
            )
            self._record_merge(record)
            self.merge_count += 1
            self.merge_copy_bytes += copied
            self.merge_copy_time_s += elapsed
        self._note_peaks()
        return target_gid

    def apply_gate(
        self,
        kind: str,
        params: Mapping[str, Any],
        input_modes: Sequence[ModeId],
        output_modes: Sequence[ModeId],
        *,
        gate_impl: str = "local",
    ) -> tuple[ModeId, ...]:
        if gate_impl not in ("dense", "local"):
            raise GroupingError(
                f"unsupported gate_impl {gate_impl!r}",
                code="unsupported_gate_impl",
            )
        ins = list(input_modes)
        outs = list(output_modes)
        if not ins or len(ins) != len(outs):
            raise GroupingError("gate needs non-empty equal-length inputs/outputs")
        if len(set(ins)) != len(ins) or len(set(outs)) != len(outs):
            raise GroupingError("gate mode ids must be unique")
        for mode in outs:
            if mode in self._status:
                raise GroupingError(f"output mode {mode!r} already exists")
        gids: list[int] = []
        for mode in ins:
            self._group_and_index(mode)
            gid = self._mode_group[mode]
            if gid not in gids:
                gids.append(gid)
        if self.force_single_group and gids:
            # Cost baseline: force all groups into a single dense group.
            all_gids = sorted(self.groups)
            if len(all_gids) > 1:
                target_gid = self.merge_groups(all_gids, gate=kind)
                gids = [target_gid]
        if len(ins) >= 2 and len(gids) == 1:
            self.same_group_merge_count += 1
        target_gid = self.merge_groups(gids, gate=kind)
        group = self.groups[target_gid]
        local_indices = [group.modes.index(mode) for mode in ins]
        if gate_impl == "local":
            new_state = apply_local_gate(group.state, kind, params, local_indices)
        else:
            new_state = apply_optical_gate(group.state, kind, params, local_indices)
        group.state = new_state
        for old, new in zip(ins, outs, strict=True):
            pos = group.modes.index(old)
            group.modes[pos] = new
            self._mode_group.pop(old, None)
            self._status[old] = "consumed"
            self._mode_group[new] = target_gid
            self._status[new] = "active"
        self._note_peaks()
        return tuple(outs)

    def condition_homodyne(self, mode: ModeId, phi: float, outcome: float) -> float:
        group, local = self._group_and_index(mode)
        conditioned = homodyne_condition(group.state, local, float(phi), float(outcome))
        new_state = conditioned.remove_mode(local)
        self._remove_mode_from_group(group, local, mode, "consumed", new_state)
        return float(outcome)

    def condition_heterodyne(self, mode: ModeId, outcome: complex) -> complex:
        group, local = self._group_and_index(mode)
        new_state = heterodyne_condition(group.state, local, complex(outcome))
        self._remove_mode_from_group(group, local, mode, "consumed", new_state)
        return complex(outcome)

    def discard(self, mode: ModeId) -> None:
        group, local = self._group_and_index(mode)
        new_state = group.state.remove_mode(local)
        self._remove_mode_from_group(group, local, mode, "discarded", new_state)

    def keep(self, mode: ModeId) -> None:
        self._group_and_index(mode)
        self._status[mode] = "kept"

    def move_to_in_flight(self, mode: ModeId, delay: str, due_slot: int) -> None:
        self._group_and_index(mode)
        if any(
            entry.mode == mode
            for by_slot in self._queues.values()
            for queue in by_slot.values()
            for entry in queue
        ):
            raise GroupingError(f"mode {mode!r} is already in flight")
        self._status[mode] = "in_flight"
        self._queues.setdefault(delay, {}).setdefault(due_slot, []).append(
            InFlight(mode=mode, delay=delay, due_slot=due_slot, sequence=self._sequence)
        )
        self._sequence += 1

    def pop_due(self, delay: str, slot: int) -> tuple[ModeId, ...]:
        by_slot = self._queues.get(delay)
        if not by_slot:
            return ()
        missed = [due for due in by_slot if due < slot]
        if missed:
            raise GroupingError(f"delay {delay!r}: missed arrivals before slot {slot}")
        entries = by_slot.pop(slot, None)
        if entries is None:
            return ()
        entries = sorted(entries, key=lambda entry: entry.sequence)
        for entry in entries:
            if self._status.get(entry.mode) != "in_flight":
                raise GroupingError(f"delay {delay!r}: mode {entry.mode!r} not in flight")
            self._status[entry.mode] = "active"
        return tuple(entry.mode for entry in entries)

    def reduced(self, mode_ids: Sequence[ModeId]) -> GaussianState:
        ids = list(mode_ids)
        if not ids:
            return GaussianState(V=np.zeros((0, 0)), rbar=np.zeros(0))
        if len(set(ids)) != len(ids):
            raise GroupingError("reduced modes must be unique")
        grouped: dict[int, list[int]] = {}
        request_order: dict[ModeId, int] = {}
        for order, mode in enumerate(ids):
            if self._status.get(mode) not in {"active", "in_flight", "kept"}:
                raise GroupingError(f"mode {mode!r} is not live")
            gid = self._mode_group.get(mode)
            if gid is None:
                raise GroupingError(f"mode {mode!r} has no group")
            local = self.groups[gid].modes.index(mode)
            grouped.setdefault(gid, []).append(local)
            request_order[mode] = order
        total = len(ids)
        V = np.zeros((2 * total, 2 * total), dtype=float)
        rbar = np.zeros(2 * total, dtype=float)
        for gid, locals_ in grouped.items():
            sub = _sub_state(self.groups[gid].state, locals_)
            # Requested positions for this group's modes, in request order.
            positions = [
                idx for idx, mode in enumerate(ids) if self._mode_group.get(mode) == gid
            ]
            xpos = list(positions)
            ppos = [total + pos for pos in positions]
            idx = xpos + ppos
            rbar[idx] = sub.rbar
            V[np.ix_(idx, idx)] = sub.V
        return GaussianState(V=V, rbar=rbar)

    # -- proving splits ----------------------------------------------------

    def prove_split(
        self,
        gid: int,
        left_modes: Sequence[ModeId],
        right_modes: Sequence[ModeId] | None = None,
        *,
        apply: bool = True,
    ) -> SplitResult:
        """Split ``gid`` only when the complete cross block is exactly zero."""

        if gid not in self.groups:
            raise GroupingError(f"unknown group {gid}")
        group = self.groups[gid]
        left = list(left_modes)
        if right_modes is None:
            left_set = set(left)
            right = [mode for mode in group.modes if mode not in left_set]
        else:
            right = list(right_modes)
        if not left or not right:
            raise GroupingError("split requires two non-empty sides")
        if len(set(left)) != len(left) or len(set(right)) != len(right):
            raise GroupingError("split sides must not repeat modes")
        if set(left) & set(right):
            raise GroupingError("split sides must be disjoint")
        if set(left) | set(right) != set(group.modes):
            raise GroupingError("split sides must cover the whole group")
        m = len(group.modes)
        li = [group.modes.index(mode) for mode in left]
        ri = [group.modes.index(mode) for mode in right]
        l_idx = li + [m + i for i in li]
        r_idx = ri + [m + i for i in ri]
        start = time.perf_counter_ns()
        cross = group.state.V[np.ix_(l_idx, r_idx)]
        elapsed = max(time.perf_counter_ns() - start, 1) / 1e9
        scanned = int(cross.size)
        self.split_scan_count += 1
        self.split_scan_entries += scanned
        self.split_scan_time_s += elapsed
        max_abs = float(np.max(np.abs(cross))) if cross.size else 0.0
        if np.any(cross != 0.0):
            result = SplitResult(
                proven=False,
                applied=False,
                reason="cross_covariance_nonzero",
                scanned_entries=scanned,
                cross_block_max_abs=max_abs,
                elapsed_s=elapsed,
            )
            self._record_split_attempt(result.to_dict())
            return result
        if not apply:
            result = SplitResult(
                proven=True,
                applied=False,
                reason="cross_covariance_exact_zero",
                scanned_entries=scanned,
                cross_block_max_abs=max_abs,
                elapsed_s=elapsed,
            )
            self._record_split_attempt(result.to_dict())
            return result
        left_state = _sub_state(group.state, li)
        right_state = _sub_state(group.state, ri)
        copy_start = time.perf_counter_ns()
        copied = _COV_BYTES_PER_MODE2 * (
            left_state.nmode * left_state.nmode + right_state.nmode * right_state.nmode
        ) + _MEAN_BYTES_PER_MODE * 2 * (left_state.nmode + right_state.nmode)
        group.modes = list(left)
        group.state = left_state
        for mode in left:
            self._mode_group[mode] = gid
        right_gid = self._add_group(right, right_state, overwrite=True)
        copy_elapsed = max(time.perf_counter_ns() - copy_start, 1) / 1e9
        self.split_copy_bytes += copied
        self.split_copy_time_s += copy_elapsed
        self.split_count += 1
        self._note_peaks()
        result = SplitResult(
            proven=True,
            applied=True,
            reason="cross_covariance_exact_zero",
            scanned_entries=scanned,
            cross_block_max_abs=max_abs,
            new_group_ids=(gid, right_gid),
            copied_bytes=copied,
            elapsed_s=elapsed,
        )
        self._record_split_attempt(result.to_dict())
        return result

    def split_by_zero_blocks(self, gid: int) -> tuple[int, ...]:
        """Split ``gid`` along exact-zero block connectivity if possible."""

        if gid not in self.groups:
            raise GroupingError(f"unknown group {gid}")
        group = self.groups[gid]
        modes = list(group.modes)
        m = len(modes)
        if m < 2:
            return ()
        parent = list(range(m))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        start = time.perf_counter_ns()
        entries = 0
        V = group.state.V
        for i in range(m):
            for j in range(i + 1, m):
                block = V[np.ix_([i, m + i], [j, m + j])]
                other = V[np.ix_([j, m + j], [i, m + i])]
                entries += int(block.size + other.size)
                if np.any(block != 0.0) or np.any(other != 0.0):
                    union(i, j)
        elapsed = max(time.perf_counter_ns() - start, 1) / 1e9
        self.split_scan_count += 1
        self.split_scan_entries += entries
        self.split_scan_time_s += elapsed
        components: dict[int, list[int]] = {}
        for i in range(m):
            components.setdefault(find(i), []).append(i)
        if len(components) <= 1:
            self._record_split_attempt(
                {
                    "proven": False,
                    "applied": False,
                    "reason": "connected_blocks",
                    "scanned_entries": entries,
                    "cross_block_max_abs": 0.0,
                    "new_group_ids": [],
                    "copied_bytes": 0,
                    "elapsed_s": elapsed,
                }
            )
            return ()
        ordered_components = sorted(
            components.values(), key=lambda idxs: min(idxs)
        )
        # First component stays in the original group; later ones get new groups.
        copy_start = time.perf_counter_ns()
        new_gids: list[int] = [gid]
        sub_states = [_sub_state(group.state, idxs) for idxs in ordered_components]
        first_idx = ordered_components[0]
        group.modes = [modes[i] for i in first_idx]
        group.state = sub_states[0]
        for idxs, sub in zip(ordered_components[1:], sub_states[1:], strict=True):
            modes_sub = [modes[i] for i in idxs]
            new_gid = self._add_group(modes_sub, sub, overwrite=True)
            new_gids.append(new_gid)
        copied = _COV_BYTES_PER_MODE2 * sum(
            sub.nmode * sub.nmode for sub in sub_states
        ) + _MEAN_BYTES_PER_MODE * 2 * sum(sub.nmode for sub in sub_states)
        copy_elapsed = max(time.perf_counter_ns() - copy_start, 1) / 1e9
        self.split_copy_bytes += copied
        self.split_copy_time_s += copy_elapsed
        self.split_count += 1
        self._note_peaks()
        self._record_split_attempt(
            {
                "proven": True,
                "applied": True,
                "reason": "connected_blocks_split",
                "scanned_entries": entries,
                "cross_block_max_abs": 0.0,
                "new_group_ids": new_gids,
                "copied_bytes": copied,
                "elapsed_s": elapsed,
            }
        )
        return tuple(new_gids[1:])

    # -- cost report -------------------------------------------------------

    def cost_report(self) -> dict[str, Any]:
        sizes = list(self.group_sizes)
        total = sum(sizes)
        grouped = _COV_BYTES_PER_MODE2 * sum(size * size for size in sizes)
        single = _COV_BYTES_PER_MODE2 * total * total
        return {
            "version": GROUPING_VERSION,
            "group_sizes": sizes,
            "group_count": len(sizes),
            "mode_count": total,
            "grouped_covariance_bytes": grouped,
            "single_covariance_bytes": single,
            "cross_covariance_bytes": single - grouped,
            "peak_group_count": self.peak_group_count,
            "peak_mode_count": self.peak_mode_count,
            "peak_grouped_covariance_bytes": self.peak_grouped_bytes,
            "peak_single_covariance_bytes": self.peak_single_bytes,
            "merge_count": self.merge_count,
            "same_group_merge_count": self.same_group_merge_count,
            "merge_copy_bytes": self.merge_copy_bytes,
            "merge_copy_time_s": self.merge_copy_time_s,
            "split_count": self.split_count,
            "split_scan_count": self.split_scan_count,
            "split_scan_entries": self.split_scan_entries,
            "split_scan_time_s": self.split_scan_time_s,
            "split_copy_bytes": self.split_copy_bytes,
            "split_copy_time_s": self.split_copy_time_s,
            "merge_events_limit": MAX_MERGE_EVENTS,
            "merge_events_total": self.merge_count,
            "merge_events_dropped": self.merge_events_dropped,
            "merge_events_truncated": self.merge_events_dropped > 0,
            "merge_events": [
                {
                    "left_size": item.left_size,
                    "right_size": item.right_size,
                    "combined_size": item.combined_size,
                    "copied_bytes": item.copied_bytes,
                    "elapsed_s": item.elapsed_s,
                    "gate": item.gate,
                }
                for item in self.merge_events
            ],
            "split_attempts_limit": MAX_SPLIT_ATTEMPTS,
            "split_attempts_total": self.split_attempts_total,
            "split_attempts_dropped": self.split_attempts_dropped,
            "split_attempts_truncated": self.split_attempts_dropped > 0,
            "split_attempts": [dict(item) for item in self.split_attempts],
        }


@dataclass
class GroupedRunResult:
    state: GroupedState
    slots: int
    records: tuple[MeasurementRecord, ...]
    readouts: dict[EventKey, float | complex]
    slices: dict[tuple[int, str], Slice]
    metrics: dict[str, Any]
    cost: dict[str, Any]
    snapshots: dict[int, GroupedState] = field(default_factory=dict)
    accounting: dict[str, Any] = field(default_factory=dict)


def run_grouped(
    plan: Plan,
    config: RunConfig,
    *,
    slots: int,
    auto_split: bool = False,
    record_batch_size: int | None = None,
    record_consumer: Callable[[list[MeasurementRecord]], None] | None = None,
    event_batch_size: int | None = None,
    event_consumer: Callable[[list[dict[str, Any]]], None] | None = None,
    snapshot_slots: Iterable[int] | None = None,
    snapshot_budget_bytes: int | None = None,
    snapshot_policy: str = "latest",
) -> GroupedRunResult:
    """Execute ``slots`` slots with strict grouped state storage.

    The legacy call (no consumers) retains and returns the full record tuple
    and internal event/readout containers.  Long runs can pass
    ``record_consumer`` and/or ``event_consumer`` to receive every item in
    batches without archiving it; no record is silently dropped.  Requested
    snapshots are copied under ``snapshot_budget_bytes`` (latest or earliest
    retention with explicit eviction accounting) and all growing archives are
    priced by the preflight budget before the vacuum state is allocated.
    """

    if not isinstance(plan, Plan):
        raise GroupingError("plan must be a compiled Plan")
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
        raise GroupingError("slots must be a positive integer")
    if plan.feedforward:
        raise GroupingError(
            "grouped executor does not support feed-forward plans",
            code="feedforward_unsupported",
        )
    if config.processes is not None:
        raise GroupingError(
            "grouped executor does not support shared processes",
            code="processes_unsupported",
        )
    if config.gate_impl not in ("dense", "local"):
        raise GroupingError(
            f"grouped executor does not support gate_impl {config.gate_impl!r}",
            code="unsupported_gate_impl",
        )
    if config.check_policy not in ("strict", "slot"):
        raise GroupingError(
            f"grouped executor does not support check_policy {config.check_policy!r}",
            code="unsupported_check_policy",
        )
    validate_config(plan, config)
    if record_batch_size is not None and (
        isinstance(record_batch_size, bool)
        or not isinstance(record_batch_size, int)
        or record_batch_size < 1
    ):
        raise GroupingError("record_batch_size must be a positive integer")
    if event_batch_size is not None and (
        isinstance(event_batch_size, bool)
        or not isinstance(event_batch_size, int)
        or event_batch_size < 1
    ):
        raise GroupingError("event_batch_size must be a positive integer")
    if record_consumer is not None and not callable(record_consumer):
        raise GroupingError("record_consumer must be callable")
    if event_consumer is not None and not callable(event_consumer):
        raise GroupingError("event_consumer must be callable")
    if event_batch_size is not None and event_consumer is None:
        raise GroupingError(
            "event_batch_size requires event_consumer; events are never silently dropped",
            code="event_consumer_required",
        )
    if snapshot_budget_bytes is not None and (
        isinstance(snapshot_budget_bytes, bool)
        or not isinstance(snapshot_budget_bytes, int)
        or snapshot_budget_bytes < 0
    ):
        raise GroupingError("snapshot_budget_bytes must be a non-negative integer")
    if snapshot_policy not in {"latest", "earliest"}:
        raise GroupingError("snapshot_policy must be 'latest' or 'earliest'")
    requested_snapshots: set[int] = set()
    if snapshot_slots is not None:
        for item in snapshot_slots:
            if isinstance(item, bool) or not isinstance(item, int) or item < 0 or item > slots:
                raise GroupingError("snapshot_slots must be integers in [0, slots]")
            requested_snapshots.add(item)
    retain_events = event_consumer is None and event_batch_size is None
    preflight = estimate_grouping_memory(
        plan,
        config,
        slots=slots,
        snapshot_slots=sorted(requested_snapshots),
        snapshot_budget_bytes=snapshot_budget_bytes,
        snapshot_policy=snapshot_policy,
        retain_records=record_consumer is None,
        event_batch_size=event_batch_size if not retain_events else None,
        record_batch_size=record_batch_size,
        auto_split=auto_split,
    )
    enforce_grouping_budget(preflight, config.budget_bytes)
    state = GroupedState.with_initial_vacuum(plan.delays)
    named_outputs: dict[EventKey, ModeId] = {}
    readouts: dict[EventKey, float | complex] = {}
    consumed: set[EventKey] = set()
    slices: dict[tuple[int, str], Slice] = {}
    all_records: list[MeasurementRecord] = []
    events: list[dict[str, Any]] = []
    delay_available: dict[str, ModeId] = {}
    record_buffer: list[MeasurementRecord] = []
    record_batch = (
        int(record_batch_size)
        if record_batch_size is not None
        else 1
    )
    record_delivered = 0
    record_batches = 0
    event_delivered = 0
    event_batches = 0
    snapshots: dict[int, GroupedState] = {}
    snapshot_sizes: dict[int, int] = {}
    snapshot_bytes_retained = 0
    snapshots_evicted: set[int] = set()

    def flush_records(*, force: bool = False) -> None:
        nonlocal record_delivered, record_batches
        if record_consumer is None:
            return
        if not record_buffer:
            return
        if not force and len(record_buffer) < record_batch:
            return
        batch = list(record_buffer)
        record_buffer.clear()
        record_consumer(batch)
        record_delivered += len(batch)
        record_batches += 1

    def flush_events() -> None:
        nonlocal event_delivered, event_batches
        if not events:
            return
        if event_consumer is not None:
            batch = list(events)
            events.clear()
            event_consumer(batch)
            event_delivered += len(batch)
            event_batches += 1
        else:
            event_delivered += len(events)
            event_batches += 1
            events.clear()

    def retain_snapshot(slot: int) -> None:
        nonlocal snapshot_bytes_retained
        if slot not in requested_snapshots:
            return
        footprint = state.footprint_bytes()["state_bytes"]
        if snapshot_budget_bytes is not None:
            if footprint > snapshot_budget_bytes:
                raise BudgetError(
                    f"grouped snapshot at slot {slot} needs {footprint} bytes > "
                    f"snapshot budget {snapshot_budget_bytes} bytes"
                )
            if snapshot_policy == "earliest":
                if snapshot_bytes_retained + footprint > snapshot_budget_bytes:
                    snapshots_evicted.add(slot)
                    return
            else:
                while (
                    snapshots
                    and snapshot_bytes_retained + footprint > snapshot_budget_bytes
                ):
                    victim = min(snapshots)
                    snapshot_bytes_retained -= snapshot_sizes.pop(victim)
                    snapshots.pop(victim)
                    snapshots_evicted.add(victim)
        snapshots[slot] = state.copy()
        snapshot_sizes[slot] = int(footprint)
        snapshot_bytes_retained += int(footprint)

    def capture(slot: int, stage: str) -> None:
        if stage not in config.observe:
            return
        ids = state.mode_ids
        slices[(slot, stage)] = Slice(
            slot=slot,
            stage=stage,
            modes=ids,
            state=state.reduced(ids),
            readouts=dict(readouts),
            in_flight=state.in_flight,
            outputs=dict(named_outputs),
        )

    def consume_input(event: Any, port_input: Any, slot: int) -> ModeId:
        if port_input.delayed:
            delay_id = port_input.source_instance
            if delay_id not in delay_available:
                raise GroupingError(
                    f"{event.instance}.{port_input.port}: no arrival from delay {delay_id!r}"
                )
            return delay_available.pop(delay_id)
        source_event = plan.event(port_input.source_instance)
        key = EventKey(
            port_input.source_instance,
            port_input.source_port,
            slot,
            source_event.kind,
        )
        if key not in named_outputs:
            raise GroupingError(f"{event.instance}.{port_input.port}: source {key} not produced")
        return named_outputs[key]

    for slot in range(slots):
        retain_snapshot(slot)
        delay_available = {}
        for delay_id in sorted(plan.delays):
            due = state.pop_due(delay_id, slot)
            if len(due) != 1:
                raise GroupingError(
                    f"{delay_id}: expected one arrival at slot {slot}, got {len(due)}"
                )
            delay_available[delay_id] = due[0]
            key = EventKey(delay_id, "out", slot, "delay")
            named_outputs[key] = due[0]
            events.append({"action": "arrive", "slot": slot, "instance": delay_id})
        for index, event in enumerate(plan.events):
            if index == plan.pre_measure_pos:
                capture(slot, "pre_measure")
            kind = event.kind
            touched: list[int] = []
            if kind in SOURCE_KINDS:
                mode = EventKey(event.instance, "out", slot, kind)
                input_state = input_for(plan, config, event.instance, slot, drain_from=None)
                state.inject(mode, input_state)
                touched.append(state._mode_group[mode])
                named_outputs[mode] = mode
                events.append({"action": "produce", "slot": slot, "instance": event.instance})
            elif kind in OPTICAL_GATE_KINDS:
                inputs = tuple(
                    consume_input(event, port_input, slot) for port_input in event.inputs
                )
                params = resolve_event_params(plan, event, slot, readouts)
                outputs = tuple(
                    EventKey(event.instance, port, slot, kind)
                    for port in event.output_ports
                )
                state.apply_gate(
                    kind,
                    params,
                    inputs,
                    outputs,
                    gate_impl=config.gate_impl,
                )
                touched.append(state._mode_group[outputs[0]])
                for output in outputs:
                    named_outputs[output] = output
                events.append(
                    {
                        "action": "gate",
                        "slot": slot,
                        "instance": event.instance,
                        "modes": len(inputs),
                    }
                )
            elif kind in MEASUREMENT_KINDS:
                mode = consume_input(event, event.inputs[0], slot)
                params = resolve_event_params(plan, event, slot, readouts)
                readout_key = EventKey(event.instance, "out", slot, kind)
                if readout_key in consumed or readout_key in readouts:
                    raise DuplicateEventError(
                        f"measurement record {readout_key} consumed twice"
                    )
                group, local = state._group_and_index(mode)
                touched_gid = group.gid
                if kind == "homodyne":
                    phi = float(params.get("phi", 0.0))
                    if config.measurement_mode == "replay":
                        if readout_key not in config.readouts:
                            raise MissingReadoutError(
                                f"missing readout record for {readout_key}"
                            )
                        raw = config.readouts[readout_key]
                        outcome = float(complex(raw).real)
                        if isinstance(raw, complex) and raw.imag != 0.0:
                            raise RunError(f"{readout_key}: homodyne outcome must be real")
                    elif config.measurement_mode == "mean":
                        outcome = homodyne_mean(group.state, local, phi)
                    else:
                        rng = event_rng(config.seed, config.repeat, "homodyne", readout_key)
                        outcome = homodyne_sample(
                            group.state, local, phi, rng=rng
                        )
                    state.condition_homodyne(mode, phi, outcome)
                    value: float | complex = float(outcome)
                else:
                    if config.measurement_mode == "replay":
                        if readout_key not in config.readouts:
                            raise MissingReadoutError(
                                f"missing readout record for {readout_key}"
                            )
                        outcome_c = complex(config.readouts[readout_key])
                    elif config.measurement_mode == "mean":
                        outcome_c = heterodyne_mean(group.state, local)
                    else:
                        rng = event_rng(config.seed, config.repeat, "heterodyne", readout_key)
                        outcome_c = heterodyne_sample(group.state, local, rng=rng)
                    state.condition_heterodyne(mode, outcome_c)
                    value = complex(outcome_c)
                if touched_gid in state.groups:
                    touched.append(touched_gid)
                readouts[readout_key] = value
                consumed.add(readout_key)
                record = MeasurementRecord(key=readout_key, value=value)
                if record_consumer is not None:
                    record_buffer.append(record)
                    flush_records()
                else:
                    all_records.append(record)
                events.append(
                    {
                        "action": "measure",
                        "slot": slot,
                        "instance": event.instance,
                        "value": value,
                    }
                )
            elif kind == "keep":
                mode = consume_input(event, event.inputs[0], slot)
                state.keep(mode)
                named_outputs[EventKey(event.instance, "in", slot, kind)] = mode
                events.append({"action": "keep", "slot": slot, "instance": event.instance})
            elif kind == "discard":
                mode = consume_input(event, event.inputs[0], slot)
                touched_gid = state._group_and_index(mode)[0].gid
                state.discard(mode)
                if touched_gid in state.groups:
                    touched.append(touched_gid)
                events.append({"action": "discard", "slot": slot, "instance": event.instance})
            elif kind == "delay":
                mode = consume_input(event, event.inputs[0], slot)
                d = int(plan.delays[event.instance])
                state.move_to_in_flight(mode, event.instance, slot + d)
                events.append({"action": "delay_write", "slot": slot, "instance": event.instance})
            else:  # pragma: no cover - compiler rejects unknown kinds
                raise GroupingError(f"unsupported event kind {kind!r}")
            # Mirror dense check_policy: strict validates the full uncertainty
            # relation after every state-changing event; slot defers the full
            # check to slot end and only runs finite/symmetry checks per event.
            for gid in touched:
                if gid in state.groups:
                    state.validate_group(
                        gid, uncertainty=config.check_policy == "strict"
                    )
            if index == plan.post_measure_pos - 1:
                capture(slot, "post_measure")
        if delay_available:
            raise GroupingError(
                f"slot {slot}: unconsumed delayed outputs {sorted(delay_available)}"
            )
        if plan.pre_measure_pos == len(plan.events):
            capture(slot, "pre_measure")
        if plan.post_measure_pos == len(plan.events):
            capture(slot, "post_measure")
        state.validate(uncertainty=True)
        capture(slot, "slot_end")
        if auto_split:
            for gid in sorted(state.groups):
                if gid in state.groups:
                    state.split_by_zero_blocks(gid)
        if config.history == "bounded":
            named_outputs.clear()
            readouts.clear()
            consumed.clear()
            delay_available.clear()
            slices.clear()
            state.compact_removed(slot + 1)
        state._note_peaks()
        if (
            event_consumer is not None or event_batch_size is not None
        ) and (
            event_batch_size is None or (slot + 1) % int(event_batch_size) == 0
        ):
            flush_events()

    retain_snapshot(slots)
    flush_records(force=True)
    if event_consumer is not None or event_batch_size is not None:
        flush_events()

    cost = state.cost_report()
    metrics = {
        "slot": slots,
        "active_modes": state.nmode,
        "group_count": len(state.groups),
        "peak_group_count": state.peak_group_count,
        "peak_mode_count": state.peak_mode_count,
        "peak_grouped_covariance_bytes": state.peak_grouped_bytes,
        "peak_single_covariance_bytes": state.peak_single_bytes,
        "records": len(all_records) if record_consumer is None else record_delivered,
    }
    accounting = {
        "legacy_full_return": record_consumer is None and retain_events,
        "records_delivered": (
            record_delivered if record_consumer is not None else len(all_records)
        ),
        "records_retained": len(all_records),
        "record_batches": record_batches,
        "events_delivered": event_delivered,
        "events_retained": len(events),
        "event_batches": event_batches,
        "snapshots_requested": sorted(requested_snapshots),
        "snapshots_retained": sorted(snapshots),
        "snapshots_evicted": sorted(snapshots_evicted),
        "snapshots_bytes": int(snapshot_bytes_retained),
        "snapshot_policy": snapshot_policy,
        "budget_preflight": preflight,
    }
    return GroupedRunResult(
        state=state,
        slots=slots,
        records=tuple(all_records),
        readouts=readouts,
        slices=slices,
        metrics=metrics,
        cost=cost,
        snapshots=snapshots,
        accounting=accounting,
    )
