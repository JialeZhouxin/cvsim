"""Unconditional cross-slot joint moments for linear Gaussian TDM runs.

A :class:`MomentQuery` names one or more targets, each a fixed real linear
combination of ideal homodyne readouts at offsets relative to a window start.
Windows start at fixed absolute slots or on a sliding schedule.  Each pending
window stores the accumulated target mean ``u``, its covariance ``V_u`` and
its cross-covariance ``C`` with every currently live joint-state coordinate in
xxpp order.

For a measurement of the quadrature ``q = cos(phi) x_j + sin(phi) p_j`` with
window weights ``W`` (one entry per target) the unconditional update is

* ``u  <- u + W E[q]``;
* ``V_u <- V_u + W Var(q) W^T + C_uq W^T + W C_uq^T``;
* ``C_ur <- C_ur + W Cov(q, r)`` and the measured columns are removed.

All windows read the same pre-measurement joint blocks and each physical event
is consumed once.  Unqueried measurements are traced out; no conditional state,
posterior, sample or replay record is produced.  Incomplete, missing-sample and
invalid-calibration results carry ``valid=False`` and NaN arrays, never zeros.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np

from cvsim.tdm._validation import is_finite_real, is_int
from cvsim.tdm.errors import ConfigMismatchError, RunError, StateError
from cvsim.tdm.network import EventKey

if TYPE_CHECKING:
    from cvsim.tdm.compiler import Plan
    from cvsim.tdm.config import RunConfig
    from cvsim.tdm.runtime import RunState, StepResult


@dataclass(frozen=True)
class MomentTerm:
    """One readout contribution to a target.

    Attributes:
        instance: Homodyne device instance id (must have a fixed finite angle).
        offset: Non-negative slot offset relative to the window start.
        weight: Finite real weight.
    """

    instance: str
    offset: int
    weight: float


@dataclass(frozen=True)
class MomentTarget:
    """Named linear combination of homodyne readouts.

    Attributes:
        name: Target name unique within its query.
        terms: Non-empty tuple of :class:`MomentTerm`.
    """

    name: str
    terms: tuple[MomentTerm, ...]

    def __post_init__(self) -> None:
        if isinstance(self.terms, (list, tuple)):
            object.__setattr__(self, "terms", tuple(self.terms))


@dataclass(frozen=True)
class MomentQuery:
    """A moment query with fixed starts or a sliding start schedule.

    ``starts`` is a tuple of distinct explicit start slots.  Alternatively
    ``sliding_first`` enables a sliding rule starting at that slot, every
    ``sliding_period`` slots (default 1), up to and including ``sliding_last``
    when it is not ``None`` (``None`` keeps creating windows every period).
    Fixed and sliding schedules are mutually exclusive.

    Attributes:
        name: Query name unique within a run.
        targets: Named targets; the result mean/covariance are indexed in order.
        starts: Explicit non-negative start slots.
        sliding_first: First sliding start slot, or ``None`` for fixed starts.
        sliding_last: Inclusive last sliding start, or ``None`` for no limit.
        sliding_period: Positive start spacing for sliding windows.
    """

    name: str
    targets: tuple[MomentTarget, ...]
    starts: tuple[int, ...] = ()
    sliding_first: int | None = None
    sliding_last: int | None = None
    sliding_period: int = 1

    def __post_init__(self) -> None:
        if isinstance(self.targets, (list, tuple)):
            object.__setattr__(self, "targets", tuple(self.targets))
        if isinstance(self.starts, (list, tuple)):
            object.__setattr__(self, "starts", tuple(self.starts))


@dataclass(frozen=True, eq=False)
class MomentResult:
    """Unconditional joint moments of one completed or invalidated window.

    Attributes:
        query: Query name.
        start_slot: Window start slot.
        end_slot: Exclusive end slot ``start + max_offset + 1``.
        valid: Whether all required readouts were accumulated.
        reason: ``None`` for valid results, else ``"incomplete"``,
            ``"missing_sample"``, ``"invalid_calibration"`` or another explicit
            invalidation reason.
        target_names: Target names in mean/covariance index order.
        mean: Target means, shape ``(b,)`` (NaN when invalid).
        covariance: Target covariance, shape ``(b, b)`` (NaN when invalid).
    """

    query: str
    start_slot: int
    end_slot: int
    valid: bool
    reason: str | None
    target_names: tuple[str, ...]
    mean: np.ndarray
    covariance: np.ndarray

    def copy(self) -> MomentResult:
        """Return an independent copy with fresh arrays."""

        return MomentResult(
            query=self.query,
            start_slot=self.start_slot,
            end_slot=self.end_slot,
            valid=self.valid,
            reason=self.reason,
            target_names=self.target_names,
            mean=self.mean.copy(),
            covariance=self.covariance.copy(),
        )


@dataclass
class _PendingWindow:
    query_name: str
    start_slot: int
    end_slot: int
    target_names: tuple[str, ...]
    mean: np.ndarray
    covariance: np.ndarray
    cross: np.ndarray
    contributions: dict[tuple[int, str], np.ndarray]
    required_keys: frozenset[EventKey]

    def copy(self) -> _PendingWindow:
        return _PendingWindow(
            query_name=self.query_name,
            start_slot=self.start_slot,
            end_slot=self.end_slot,
            target_names=self.target_names,
            mean=self.mean.copy(),
            covariance=self.covariance.copy(),
            cross=self.cross.copy(),
            contributions={key: value.copy() for key, value in self.contributions.items()},
            required_keys=self.required_keys,
        )


@dataclass
class MomentState:
    """Per-run moment bookkeeping attached to an unconditional RunState."""

    queries: tuple[MomentQuery, ...]
    pending: dict[tuple[str, int], _PendingWindow] = field(default_factory=dict)
    results: list[MomentResult] = field(default_factory=list)

    def copy(self) -> MomentState:
        return MomentState(
            queries=self.queries,
            pending={key: window.copy() for key, window in self.pending.items()},
            results=[result.copy() for result in self.results],
        )


def _as_query_tuple(queries: object) -> tuple[MomentQuery, ...]:
    if isinstance(queries, (str, bytes)) or not isinstance(queries, Sequence):
        raise RunError("queries must be a sequence of MomentQuery")
    return tuple(queries)


def validate_moment_queries(plan: Plan, queries: Sequence[MomentQuery]) -> None:
    """Validate moment queries against a compiled plan.

    Checks instance kind/source, fixed homodyne angle, scalar weights, offsets,
    target/query dimensions, duplicate names and start schedule rules.  Adaptive
    feed-forward plans and heterodyne devices are rejected explicitly.

    Args:
        plan: Compiled plan whose homodyne devices supply the readouts.
        queries: Queries to validate.

    Returns:
        ``None``.

    Raises:
        RunError: for any unsupported or malformed query/plan combination.
    """

    qtuple = _as_query_tuple(queries)
    if not qtuple:
        raise RunError("at least one MomentQuery is required")
    homodynes = {
        event.instance: event for event in plan.events if event.kind == "homodyne"
    }
    heterodynes = sorted(
        {event.instance for event in plan.events if event.kind == "heterodyne"}
    )
    if heterodynes:
        raise RunError(
            "unconditional moments do not support heterodyne measurement "
            f"{heterodynes[0]!r}"
        )
    if plan.feedforward:
        binding = plan.feedforward[0]
        raise RunError(
            "unconditional moments do not support adaptive readout controls "
            f"(feed-forward binding targeting {binding.target_instance!r})"
        )
    seen_queries: set[str] = set()
    for query in qtuple:
        if not isinstance(query, MomentQuery):
            raise RunError("queries must contain MomentQuery objects")
        if not isinstance(query.name, str) or not query.name:
            raise RunError("MomentQuery name must be a non-empty string")
        if query.name in seen_queries:
            raise RunError(f"duplicate MomentQuery name {query.name!r}")
        seen_queries.add(query.name)
        if not query.targets:
            raise RunError(f"query {query.name!r} must define at least one target")
        seen_targets: set[str] = set()
        for target in query.targets:
            if not isinstance(target, MomentTarget):
                raise RunError("query targets must be MomentTarget objects")
            if not isinstance(target.name, str) or not target.name:
                raise RunError("MomentTarget name must be a non-empty string")
            if target.name in seen_targets:
                raise RunError(
                    f"query {query.name!r} has duplicate target name {target.name!r}"
                )
            seen_targets.add(target.name)
            if not target.terms:
                raise RunError(
                    f"query {query.name!r} target {target.name!r} has no terms"
                )
            for term in target.terms:
                if not isinstance(term, MomentTerm):
                    raise RunError("target terms must be MomentTerm objects")
                if term.instance not in homodynes:
                    raise RunError(
                        f"query {query.name!r}: instance {term.instance!r} is not a "
                        "homodyne measurement in this plan"
                    )
                if not is_int(term.offset) or term.offset < 0:
                    raise RunError(
                        f"query {query.name!r}: term offset must be a non-negative "
                        f"integer, got {term.offset!r}"
                    )
                if not is_finite_real(term.weight):
                    raise RunError(
                        f"query {query.name!r}: term weight must be a finite real "
                        f"scalar, got {term.weight!r}"
                    )
                angle = homodynes[term.instance].params.get("phi")
                if not is_finite_real(angle):
                    raise RunError(
                        f"query {query.name!r}: homodyne {term.instance!r} must have "
                        "a fixed finite angle, not a feed-forward reference"
                    )
        starts = query.starts
        has_sliding = query.sliding_first is not None
        if starts and has_sliding:
            raise RunError(
                f"query {query.name!r}: starts and sliding_first are mutually exclusive"
            )
        if not starts and not has_sliding:
            raise RunError(
                f"query {query.name!r}: provide starts or sliding_first"
            )
        if starts:
            if query.sliding_last is not None or query.sliding_period != 1:
                raise RunError(
                    f"query {query.name!r}: fixed starts cannot set sliding_last/period"
                )
            if any(not is_int(start) or start < 0 for start in starts):
                raise RunError(
                    f"query {query.name!r}: starts must be non-negative integers"
                )
            if len(set(starts)) != len(starts):
                raise RunError(f"query {query.name!r}: starts must be distinct")
        else:
            first = query.sliding_first
            if first is None or not is_int(first) or first < 0:
                raise RunError(
                    f"query {query.name!r}: sliding_first must be a non-negative integer"
                )
            if not is_int(query.sliding_period) or query.sliding_period < 1:
                raise RunError(
                    f"query {query.name!r}: sliding_period must be a positive integer"
                )
            last = query.sliding_last
            if last is not None and (not is_int(last) or last < first):
                raise RunError(
                    f"query {query.name!r}: sliding_last must be an integer >= sliding_first"
                )


def moment_fingerprint(queries: Sequence[MomentQuery]) -> str:
    """Return a stable digest of the query definitions and schedules."""

    data = [
        {
            "name": query.name,
            "targets": [
                {
                    "name": target.name,
                    "terms": [
                        [term.instance, term.offset, float(term.weight)]
                        for term in target.terms
                    ],
                }
                for target in query.targets
            ],
            "starts": list(query.starts),
            "sliding_first": query.sliding_first,
            "sliding_last": query.sliding_last,
            "sliding_period": query.sliding_period,
        }
        for query in queries
    ]
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _invalid_result(window: _PendingWindow, reason: str) -> MomentResult:
    targets = len(window.target_names)
    return MomentResult(
        query=window.query_name,
        start_slot=window.start_slot,
        end_slot=window.end_slot,
        valid=False,
        reason=reason,
        target_names=window.target_names,
        mean=np.full(targets, np.nan, dtype=float),
        covariance=np.full((targets, targets), np.nan, dtype=float),
    )


def _emit_result(
    state: RunState, result: MomentResult, delta: Any | None
) -> None:
    if delta is not None:
        delta.moment_results.append(result)
    if state.config.history == "full" and state.moment_state is not None:
        state.moment_state.results.append(result)


def _create_window(query: MomentQuery, start_slot: int, nmode: int) -> _PendingWindow:
    targets = len(query.targets)
    contributions: dict[tuple[int, str], np.ndarray] = {}
    max_offset = 0
    for index, target in enumerate(query.targets):
        for term in target.terms:
            absolute_slot = start_slot + term.offset
            key = (absolute_slot, term.instance)
            weights = contributions.get(key)
            if weights is None:
                weights = np.zeros(targets, dtype=float)
                contributions[key] = weights
            weights[index] += float(term.weight)
            max_offset = max(max_offset, int(term.offset))
    required_keys = frozenset(
        EventKey(instance, "out", absolute_slot, "homodyne")
        for absolute_slot, instance in contributions
    )
    return _PendingWindow(
        query_name=query.name,
        start_slot=start_slot,
        end_slot=start_slot + max_offset + 1,
        target_names=tuple(target.name for target in query.targets),
        mean=np.zeros(targets, dtype=float),
        covariance=np.zeros((targets, targets), dtype=float),
        cross=np.zeros((targets, 2 * nmode), dtype=float),
        contributions=contributions,
        required_keys=required_keys,
    )


def _query_starts_at(query: MomentQuery, slot: int) -> bool:
    if query.starts:
        return slot in query.starts
    first = query.sliding_first
    if first is None or slot < first:
        return False
    last = query.sliding_last
    if last is not None and slot > last:
        return False
    return (slot - first) % query.sliding_period == 0


def begin_slot(state: RunState, slot: int, delta: Any | None = None) -> None:
    """Create pending windows whose schedule starts at ``slot``.

    Called once when a slot opens (after delay arrivals, before any event).
    The initial cross-covariance has zero columns aligned with the current
    joint state.
    """

    moment_state = state.moment_state
    if state.run_kind != "unconditional" or moment_state is None:
        return
    for query in moment_state.queries:
        if not _query_starts_at(query, slot):
            continue
        key = (query.name, slot)
        if key in moment_state.pending:
            raise StateError(f"moment window {key!r} already exists")
        moment_state.pending[key] = _create_window(query, slot, state.tdm.nmode)


def on_add_mode(state: RunState) -> None:
    """Insert zero cross-covariance columns for a newly appended source mode."""

    moment_state = state.moment_state
    if state.run_kind != "unconditional" or moment_state is None:
        return
    for window in moment_state.pending.values():
        old = window.cross
        targets, columns = old.shape
        old_modes = columns // 2
        expanded = np.zeros((targets, columns + 2), dtype=float)
        expanded[:, :old_modes] = old[:, :old_modes]
        expanded[:, old_modes + 1 : old_modes + 1 + old_modes] = old[:, old_modes:]
        window.cross = expanded


def on_gate(state: RunState, physical: Sequence[int], X: np.ndarray) -> None:
    """Transform the cross-covariance columns acted on by a local gate."""

    moment_state = state.moment_state
    if state.run_kind != "unconditional" or moment_state is None:
        return
    if not moment_state.pending:
        return
    m = state.tdm.nmode
    indices = list(physical)
    J = indices + [m + index for index in indices]
    X_expected = np.asarray(X, dtype=float)
    if X_expected.shape != (2 * len(indices), 2 * len(indices)):
        raise StateError("moment gate transform has the wrong shape")
    for window in moment_state.pending.values():
        if window.cross.shape[1] != 2 * m:
            raise StateError("moment cross-covariance is not aligned with the state")
        window.cross[:, J] = window.cross[:, J] @ X_expected.T


def on_discard(state: RunState, physical: int) -> None:
    """Remove the discarded mode's columns from every pending window."""

    moment_state = state.moment_state
    if state.run_kind != "unconditional" or moment_state is None:
        return
    m = state.tdm.nmode
    if not 0 <= physical < m:
        raise StateError("discarded mode index out of range for moments")
    keep = [index for index in range(m) if index != physical]
    reduced = keep + [m + index for index in keep]
    for window in moment_state.pending.values():
        window.cross = window.cross[:, reduced]


def accumulate_measurement(
    state: RunState,
    *,
    instance: str,
    slot: int,
    mode: EventKey,
    physical: int,
    phi: float,
    delta: Any | None = None,
) -> tuple[MomentResult, ...]:
    """Accumulate one ideal homodyne event and unconditionally discard its mode.

    All pending windows read the same pre-measurement state and cross blocks.
    An event contributes at most once to each window; windows whose last
    required contribution arrives are finalised.  The measured mode is then
    traced out for every window.
    """

    moment_state = state.moment_state
    if state.run_kind != "unconditional" or moment_state is None:
        raise RunError("moment accumulation requires an unconditional run state")
    tdm = state.tdm
    m = tdm.nmode
    if not is_int(physical) or not 0 <= physical < m:
        raise StateError("measured mode index out of range")
    if not is_finite_real(phi):
        raise RunError("homodyne angle must be a finite real number")
    V = tdm.state.V
    rbar = tdm.state.rbar
    qvec = np.zeros(2 * m, dtype=float)
    qvec[physical] = math.cos(float(phi))
    qvec[m + physical] = math.sin(float(phi))
    mean_q = float(qvec @ rbar)
    variance_q = float(qvec @ V @ qvec)
    if variance_q < 0.0:
        if variance_q > -1e-10:
            variance_q = 0.0
        else:
            raise StateError(f"negative homodyne variance {variance_q!r}")
    keep = [index for index in range(m) if index != physical]
    reduced = keep + [m + index for index in keep]
    covariance_q_rest = qvec @ V[:, reduced] if m > 1 else np.zeros(0, dtype=float)

    completed: list[MomentResult] = []
    for key in list(moment_state.pending):
        window = moment_state.pending[key]
        if window.cross.shape[1] != 2 * m:
            raise StateError("moment cross-covariance is not aligned with the state")
        weights = window.contributions.pop((slot, instance), None)
        old_cross = window.cross
        if weights is None:
            window.cross = old_cross[:, reduced]
            continue
        cross_uq = old_cross @ qvec
        new_cross = old_cross[:, reduced] + np.outer(weights, covariance_q_rest)
        new_covariance = (
            window.covariance
            + variance_q * np.outer(weights, weights)
            + np.outer(cross_uq, weights)
            + np.outer(weights, cross_uq)
        )
        new_covariance = 0.5 * (new_covariance + new_covariance.T)
        window.cross = new_cross
        window.mean = window.mean + weights * mean_q
        window.covariance = new_covariance
        if not window.contributions:
            result = MomentResult(
                query=window.query_name,
                start_slot=window.start_slot,
                end_slot=window.end_slot,
                valid=True,
                reason=None,
                target_names=window.target_names,
                mean=window.mean.copy(),
                covariance=window.covariance.copy(),
            )
            moment_state.pending.pop(key, None)
            _emit_result(state, result, delta)
            completed.append(result)

    tdm.discard(mode)
    return tuple(completed)


def validate_moment_state(plan: Plan, state: RunState) -> None:
    """Validate the moment attachment of a run state (cheap structural checks)."""

    kind = state.run_kind
    moment_state = state.moment_state
    if kind == "conditional":
        if moment_state is not None or state.query_version:
            raise ConfigMismatchError(
                "conditional run state cannot carry moment queries"
            )
        return
    if kind != "unconditional":
        raise StateError(f"unknown run kind {kind!r}")
    if moment_state is None:
        raise ConfigMismatchError(
            "unconditional run state is missing its moment bookkeeping"
        )
    if not isinstance(moment_state, MomentState):
        raise StateError("moment_state must be a MomentState")
    if state.query_version != moment_fingerprint(moment_state.queries):
        raise ConfigMismatchError(
            "run state moment query version does not match its bound queries"
        )
    for key, window in moment_state.pending.items():
        if key != (window.query_name, window.start_slot):
            raise StateError("pending moment window is stored under the wrong key")
        targets = len(window.target_names)
        if window.mean.shape != (targets,) or window.covariance.shape != (targets, targets):
            raise StateError("pending moment window has wrong mean/covariance shape")
        if window.cross.shape != (targets, 2 * state.tdm.nmode):
            raise StateError("pending moment cross-covariance is misaligned")
        if not (
            np.all(np.isfinite(window.mean))
            and np.all(np.isfinite(window.covariance))
            and np.all(np.isfinite(window.cross))
        ):
            raise StateError("pending moment window contains non-finite values")
        if not window.contributions:
            raise StateError("completed moment window is still pending")
        for absolute_slot, instance in window.contributions:
            if not is_int(absolute_slot) or absolute_slot < window.start_slot:
                raise StateError("pending moment contribution has an invalid slot")
            if not isinstance(instance, str) or not instance:
                raise StateError("pending moment contribution has an invalid instance")


def initialize_moments(
    plan: Plan, config: RunConfig, queries: Sequence[MomentQuery]
) -> RunState:
    """Explicitly start an unconditional cross-slot moment run.

    This is a separate entry from :func:`cvsim.tdm.runtime.initialize`: calling
    the conditional entry with ``measurement_mode="mean"`` still conditions on
    mean outcomes and records readouts.  Here ``measurement_mode`` must be
    ``"mean"`` to state the theory-only intent, readout replay records must be
    empty, and homodyne outcomes are integrated unconditionally.

    Args:
        plan: Compiled immutable plan.
        config: Run configuration; ``measurement_mode="mean"`` is required.
        queries: Moment queries to accumulate.

    Returns:
        A RunState with ``run_kind == "unconditional"`` and moment bookkeeping.

    Raises:
        RunError: for invalid config, unsupported queries/plans or non-Gaussian
            inputs.
    """

    from cvsim.tdm import runtime as _runtime
    from cvsim.tdm.config import validate_config

    qtuple = _as_query_tuple(queries)
    validate_config(plan, config)
    if config.measurement_mode != "mean":
        raise RunError(
            "unconditional moments require measurement_mode='mean'; theory does "
            "not sample or replay measurements"
        )
    if config.readouts:
        raise RunError("unconditional moments do not replay readout records")
    validate_moment_queries(plan, qtuple)
    if config.budget_bytes is not None:
        from cvsim.tdm.budget import enforce_stream_budget

        enforce_stream_budget(plan, config, qtuple, slots=None)
    state = _runtime.initialize(plan, config)
    state.run_kind = "unconditional"
    state.moment_state = MomentState(queries=qtuple)
    state.query_version = moment_fingerprint(qtuple)
    return state


def resume_moments(
    plan: Plan,
    state: RunState,
    *,
    config: RunConfig | None = None,
    queries: Sequence[MomentQuery] | None = None,
    policy: Any | None = None,
) -> RunState:
    """Validate and resume an unconditional run, optionally checking queries.

    Args:
        plan: Plan that will execute the resumed state.
        state: Snapshotted or live unconditional run state.
        config: Optional configuration to compare with the bound config.
        queries: Optional moment queries to compare with the bound queries.

    Returns:
        An independent :class:`~cvsim.tdm.runtime.RunState`.

    Raises:
        ConfigMismatchError: if config or query definitions differ.
        RunError: if state is not an unconditional run state.
    """

    from cvsim.tdm import runtime as _runtime

    if getattr(state, "run_kind", "conditional") != "unconditional":
        raise RunError("state is not an unconditional moments run")
    if queries is not None:
        qtuple = _as_query_tuple(queries)
        validate_moment_queries(plan, qtuple)
        expected = moment_fingerprint(qtuple)
        if expected != getattr(state, "query_version", ""):
            raise ConfigMismatchError(
                f"run state belongs to moment queries {state.query_version}, not {expected}"
            )
    resume_fn = _runtime.resume
    return resume_fn(plan, state, config=config, policy=policy)


def moment_results(state: RunState) -> tuple[MomentResult, ...]:
    """Return completed results retained by the state (full history only)."""

    if getattr(state, "run_kind", "conditional") != "unconditional":
        return ()
    moment_state = getattr(state, "moment_state", None)
    if moment_state is None:
        return ()
    return tuple(moment_state.results)


def _validate_invalidation_filters(
    state: RunState,
    reason: str,
    query_names: Iterable[str] | None,
    start_slots: Iterable[int] | None,
    keys: Iterable[EventKey] | None,
) -> tuple[set[str] | None, set[int] | None, frozenset[EventKey] | None]:
    if not isinstance(reason, str) or not reason:
        raise RunError("invalidation reason must be a non-empty string")
    known_queries = {
        query.name for query in state.moment_state.queries
    } if state.moment_state is not None else set()
    names: set[str] | None = None
    if query_names is not None:
        names = set(query_names)
        unknown = names - known_queries
        if unknown:
            raise RunError(f"unknown moment query name {sorted(unknown)[0]!r}")
    starts: set[int] | None = None
    if start_slots is not None:
        starts = set(start_slots)
        if any(not is_int(start) or start < 0 for start in starts):
            raise RunError("start_slots must be non-negative integers")
    key_set: frozenset[EventKey] | None = None
    if keys is not None:
        collected = list(keys)
        for key in collected:
            if not isinstance(key, EventKey):
                raise RunError("keys must be EventKey instances")
            if not is_int(key.slot) or key.slot < 0:
                raise RunError("key slot must be a non-negative integer")
            if key.op != "homodyne":
                raise RunError("keys must refer to homodyne measurement events")
        key_set = frozenset(collected)
    return names, starts, key_set


def invalidate_moments(
    plan: Plan,
    state: RunState,
    *,
    reason: str,
    query_names: Iterable[str] | None = None,
    start_slots: Iterable[int] | None = None,
    keys: Iterable[EventKey] | None = None,
) -> StepResult:
    """Invalidate pending windows without zero-filling their moments.

    Filters combine by AND: ``query_names`` selects queries, ``start_slots``
    selects window starts and ``keys`` selects any pending window whose full
    readout set contains one of the given homodyne event keys.  With no filter
    all pending windows are invalidated.  Invalid results carry ``valid=False``,
    the given reason and NaN mean/covariance; they are delivered in
    ``StepResult.moment_results`` and retained only in full-history states.

    Args:
        plan: Compiled plan bound to ``state``.
        state: Unconditional run state (not mutated; a copy is returned).
        reason: Non-empty invalidation reason token.
        query_names: Optional query-name filter.
        start_slots: Optional window-start filter.
        keys: Optional homodyne event-key filter (for dropped samples).

    Returns:
        A :class:`StepResult` whose state has the affected windows removed.

    Raises:
        RunError: for a non-unconditional state, bad reason/filters or keys.
        ConfigMismatchError: if plan/config/query binding differs.
    """

    from cvsim.tdm import runtime as _runtime

    if getattr(state, "run_kind", "conditional") != "unconditional" or state.moment_state is None:
        raise RunError("invalidate_moments requires an unconditional moments run")
    names, starts, key_set = _validate_invalidation_filters(
        state, reason, query_names, start_slots, keys
    )
    clone = _runtime.resume(plan, state)
    delta = _runtime._Delta()
    moment_state = clone.moment_state
    assert moment_state is not None
    for key in list(moment_state.pending):
        window = moment_state.pending[key]
        if names is not None and window.query_name not in names:
            continue
        if starts is not None and window.start_slot not in starts:
            continue
        if key_set is not None and not (window.required_keys & key_set):
            continue
        moment_state.pending.pop(key)
        _emit_result(clone, _invalid_result(window, reason), delta)
    return _runtime._new_step_result(plan, clone, delta)


def mark_missing_samples(
    plan: Plan, state: RunState, keys: Iterable[EventKey]
) -> StepResult:
    """Invalidate pending windows that depend on dropped homodyne readouts."""

    return invalidate_moments(plan, state, reason="missing_sample", keys=keys)


def finalize_moments(plan: Plan, state: RunState) -> StepResult:
    """Finish acquisition: every still-pending window becomes invalid.

    Pending windows are marked ``reason="incomplete"`` with NaN moments; they
    are not zero-filled and are never reported as successful.  Already
    completed results are returned unchanged.

    Args:
        plan: Compiled plan bound to ``state``.
        state: Unconditional run state (not mutated).

    Returns:
        A :class:`StepResult` carrying only the newly invalidated results and
        the updated run state.
    """

    from cvsim.tdm import runtime as _runtime

    if getattr(state, "run_kind", "conditional") != "unconditional" or state.moment_state is None:
        raise RunError("finalize_moments requires an unconditional moments run")
    clone = _runtime.resume(plan, state)
    delta = _runtime._Delta()
    moment_state = clone.moment_state
    assert moment_state is not None
    for key in list(moment_state.pending):
        window = moment_state.pending.pop(key)
        _emit_result(clone, _invalid_result(window, "incomplete"), delta)
    return _runtime._new_step_result(plan, clone, delta)
