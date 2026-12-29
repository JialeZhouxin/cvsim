"""P9 Task A: sub-slot physical-time event ordering and segment boundaries.

This module implements :func:`compile_subslot_schedule`, which orders events
within a half-open slot interval ``[start_s, stop_s)`` by physical timestamp
and causal dependency (``sample_close -> deliver -> compute -> drive ->
optical -> observe``), breaks independent ties by stable ``event_id``, defers
boundary/future events to the next slot, rejects zero-delay cycles and
conflicting same-time writes, and enforces explicit segment/event budgets before
allocating sub-segments.

Conventions: seconds (s), half-open intervals ``[start_s, stop_s)``.
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from cvsim.tdm.errors import TdmError

SUBSLOT_SCHEDULE_VERSION = "subslot_schedule_v1"
DEFAULT_MAX_SUBSLOT_SEGMENTS = 256
DEFAULT_MAX_SUBSLOT_EVENTS = 4096

_KIND_ORDER: dict[str, int] = {
    "sample_close": 0,
    "deliver": 1,
    "compute": 2,
    "drive": 3,
    "optical": 4,
    "observe": 5,
}
_VALID_KINDS = frozenset(_KIND_ORDER)


class SubslotScheduleError(TdmError):
    """Structured error raised when compiling a sub-slot event schedule."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_subslot_schedule",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class SubslotEvent:
    """One timestamped physical/control event considered for a slot window."""

    event_id: str
    kind: str
    time_s: float
    depends_on: tuple[str, ...] = ()
    target: str | None = None
    value: float | None = None
    source_slot: int | None = None
    sample_ids: tuple[int, ...] = ()
    channel: str | None = None
    window_name: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id:
            raise SubslotScheduleError("event_id 必须是非空字符串", code="invalid_subslot_event")
        if self.kind not in _VALID_KINDS:
            raise SubslotScheduleError(
                f"不支持的槽内事件类型 {self.kind!r}",
                code="invalid_subslot_event",
                details={"event_id": self.event_id, "kind": self.kind},
            )
        if isinstance(self.time_s, bool) or not isinstance(self.time_s, (int, float)):
            raise SubslotScheduleError("time_s 必须是实数", code="invalid_subslot_event")
        t = float(self.time_s)
        if not math.isfinite(t):
            raise SubslotScheduleError("time_s 必须是有限值", code="invalid_subslot_event")
        object.__setattr__(self, "time_s", t)
        if self.value is not None:
            if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
                raise SubslotScheduleError("value 必须是实数或 None", code="invalid_subslot_event")
            v = float(self.value)
            if not math.isfinite(v):
                raise SubslotScheduleError("value 必须是有限值", code="invalid_subslot_event")
            object.__setattr__(self, "value", v)
        deps = tuple(str(d) for d in self.depends_on)
        object.__setattr__(self, "depends_on", deps)
        sids = tuple(int(i) for i in self.sample_ids)
        object.__setattr__(self, "sample_ids", sids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "time_s": float(self.time_s),
            "depends_on": list(self.depends_on),
            "target": self.target,
            "value": None if self.value is None else float(self.value),
            "source_slot": self.source_slot,
            "sample_ids": list(self.sample_ids),
            "channel": self.channel,
            "window_name": self.window_name,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class SubslotSchedule:
    """Deterministic sub-slot schedule for one half-open interval ``[start_s, stop_s)``."""

    start_s: float
    stop_s: float
    ordered_events: tuple[SubslotEvent, ...]
    deferred_events: tuple[SubslotEvent, ...]
    segment_boundaries_s: tuple[float, ...]
    dependencies: Mapping[str, tuple[str, ...]]
    budget: Mapping[str, Any]
    version: str = SUBSLOT_SCHEDULE_VERSION

    @property
    def segments(self) -> tuple[tuple[float, float], ...]:
        bounds = self.segment_boundaries_s
        return tuple((bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1))

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "start_s": float(self.start_s),
            "stop_s": float(self.stop_s),
            "ordered_events": [e.to_dict() for e in self.ordered_events],
            "deferred_events": [e.to_dict() for e in self.deferred_events],
            "segment_boundaries_s": [float(b) for b in self.segment_boundaries_s],
            "dependencies": {k: list(v) for k, v in sorted(self.dependencies.items())},
            "budget": dict(self.budget),
        }


def _time_tol(start_s: float, stop_s: float) -> float:
    scale = max(1.0, abs(start_s), abs(stop_s), abs(stop_s - start_s))
    return 1e-15 * scale


def _same_time(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol


def _coerce_event(item: SubslotEvent | Mapping[str, Any]) -> SubslotEvent:
    if isinstance(item, SubslotEvent):
        return item
    if isinstance(item, Mapping):
        return SubslotEvent(
            event_id=str(item.get("event_id", "")),
            kind=str(item.get("kind", "")),
            time_s=float(item["time_s"]),
            depends_on=tuple(item.get("depends_on", ()) or ()),
            target=None if item.get("target") is None else str(item.get("target")),
            value=None if item.get("value") is None else float(item["value"]),
            source_slot=None if item.get("source_slot") is None else int(item["source_slot"]),
            sample_ids=tuple(item.get("sample_ids", ()) or ()),
            channel=None if item.get("channel") is None else str(item.get("channel")),
            window_name=None if item.get("window_name") is None else str(item.get("window_name")),
            metadata=dict(item.get("metadata", {}) or {}),
        )
    raise SubslotScheduleError("事件必须是 SubslotEvent 或映射", code="invalid_subslot_event")


def _cluster_by_time(
    events: Sequence[SubslotEvent], tol: float
) -> list[tuple[float, list[SubslotEvent]]]:
    """Group events whose timestamps match within ``tol`` in ascending order."""
    if not events:
        return []
    sorted_evs = sorted(events, key=lambda e: (e.time_s, _KIND_ORDER[e.kind], e.event_id))
    groups: list[tuple[float, list[SubslotEvent]]] = []
    cur_t = sorted_evs[0].time_s
    cur_items: list[SubslotEvent] = [sorted_evs[0]]
    for ev in sorted_evs[1:]:
        if _same_time(ev.time_s, cur_t, tol):
            cur_items.append(ev)
        else:
            groups.append((cur_t, cur_items))
            cur_t = ev.time_s
            cur_items = [ev]
    groups.append((cur_t, cur_items))
    return groups


def _topo_sort_group(
    group: Sequence[SubslotEvent],
    all_by_id: Mapping[str, SubslotEvent],
    group_time: float,
    tol: float,
) -> list[SubslotEvent]:
    """Topologically order events at the same physical timestamp."""
    by_id = {ev.event_id: ev for ev in group}
    indegree: dict[str, int] = dict.fromkeys(by_id, 0)
    adj: dict[str, list[str]] = {ev.event_id: [] for ev in group}
    for ev in group:
        seen_dep: set[str] = set()
        for dep in ev.depends_on:
            if dep in seen_dep:
                continue
            seen_dep.add(dep)
            if dep == ev.event_id:
                raise SubslotScheduleError(
                    f"事件 {ev.event_id!r} 存在自依赖零时延环",
                    code="zero_delay_cycle",
                    details={"event_id": ev.event_id},
                )
            if dep in by_id:
                adj[dep].append(ev.event_id)
                indegree[ev.event_id] += 1
            elif dep in all_by_id:
                dep_ev = all_by_id[dep]
                if dep_ev.time_s > group_time + tol:
                    raise SubslotScheduleError(
                        f"事件 {ev.event_id!r} (t={group_time} s) 依赖未来事件 "
                        f"{dep!r} (t={dep_ev.time_s} s)",
                        code="zero_delay_cycle",
                        details={
                            "event_id": ev.event_id,
                            "depends_on": dep,
                            "time_s": group_time,
                            "dep_time_s": dep_ev.time_s,
                        },
                    )
    heap: list[tuple[int, str]] = [
        (_KIND_ORDER[ev.kind], ev.event_id) for ev in group if indegree[ev.event_id] == 0
    ]
    heapq.heapify(heap)
    out: list[SubslotEvent] = []
    while heap:
        _, eid = heapq.heappop(heap)
        out.append(by_id[eid])
        for nxt in adj[eid]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, (_KIND_ORDER[by_id[nxt].kind], nxt))
    if len(out) != len(group):
        cycle_ids = sorted(eid for eid, deg in indegree.items() if deg > 0)
        raise SubslotScheduleError(
            f"时刻 {group_time:.12g} s 存在零时延因果环：{cycle_ids}",
            code="zero_delay_cycle",
            details={"time_s": group_time, "events": cycle_ids},
        )
    return out


def compile_subslot_schedule(
    events: Sequence[SubslotEvent | Mapping[str, Any]],
    *,
    start_s: float,
    stop_s: float,
    max_segments: int = DEFAULT_MAX_SUBSLOT_SEGMENTS,
    max_events: int = DEFAULT_MAX_SUBSLOT_EVENTS,
) -> SubslotSchedule:
    """Compile a deterministic sub-slot schedule for ``[start_s, stop_s)``.

    Args:
        events: Candidate timestamped events (any declaration order).
        start_s: Inclusive start of the slot interval (seconds).
        stop_s: Exclusive end of the slot interval (seconds).
        max_segments: Hard ceiling on optical sub-segments in the interval.
        max_events: Hard ceiling on total events processed in one call.

    Returns:
        A :class:`SubslotSchedule` with ordered in-slot events, deferred
        boundary/future events, segment boundaries, dependency map and budget.

    Raises:
        SubslotScheduleError: for invalid windows, duplicate ids, zero-delay
            cycles, conflicting same-time writes or budget exhaustion.
    """
    if isinstance(start_s, bool) or isinstance(stop_s, bool):
        raise SubslotScheduleError("窗口边界不能是布尔值", code="invalid_subslot_window")
    t0 = float(start_s)
    t1 = float(stop_s)
    if not (math.isfinite(t0) and math.isfinite(t1)) or t1 <= t0:
        raise SubslotScheduleError(
            f"槽内调度区间非法：[{start_s}, {stop_s})",
            code="invalid_subslot_window",
        )
    if max_segments < 1 or max_events < 1:
        raise SubslotScheduleError("预算上限必须为正整数", code="invalid_subslot_window")
    if len(events) > max_events:
        raise SubslotScheduleError(
            f"槽内事件数 {len(events)} 超过预算上限 {max_events}",
            code="subslot_budget_exceeded",
            details={"events": len(events), "max_events": max_events},
        )
    tol = _time_tol(t0, t1)
    coerced = [_coerce_event(item) for item in events]
    all_by_id: dict[str, SubslotEvent] = {}
    for ev in coerced:
        if ev.event_id in all_by_id:
            raise SubslotScheduleError(
                f"事件标识重复：{ev.event_id!r}",
                code="duplicate_event_id",
                details={"event_id": ev.event_id},
            )
        all_by_id[ev.event_id] = ev

    in_slot: list[SubslotEvent] = []
    deferred: list[SubslotEvent] = []
    for ev in coerced:
        if ev.time_s < t0 - tol:
            raise SubslotScheduleError(
                f"事件 {ev.event_id!r} 时间 {ev.time_s} s 早于当前区间起点 {t0} s",
                code="invalid_subslot_event",
                details={"event_id": ev.event_id, "time_s": ev.time_s, "start_s": t0},
            )
        if ev.time_s >= t1 - tol:
            deferred.append(ev)
        else:
            in_slot.append(ev)

    groups = _cluster_by_time(in_slot, tol)
    ordered: list[SubslotEvent] = []
    interior_cuts: list[float] = []
    for group_t, group_items in groups:
        # Reject conflicting same-time writes to the same target.
        writes: dict[str, tuple[float | None, str]] = {}
        for ev in group_items:
            if ev.kind == "drive" and ev.target is not None:
                prev = writes.get(ev.target)
                if prev is not None:
                    prev_val, prev_id = prev
                    same_val = (
                        prev_val is None
                        and ev.value is None
                        or (
                            prev_val is not None
                            and ev.value is not None
                            and abs(prev_val - ev.value)
                            <= 1e-15 * max(1.0, abs(prev_val), abs(ev.value))
                        )
                    )
                    if not same_val:
                        raise SubslotScheduleError(
                            f"时刻 {group_t:.12g} s 对目标 {ev.target!r} 存在冲突写入："
                            f"{prev_id} ({prev_val}) 与 {ev.event_id} ({ev.value})",
                            code="conflicting_write",
                            details={
                                "time_s": group_t,
                                "target": ev.target,
                                "events": [prev_id, ev.event_id],
                            },
                        )
                else:
                    writes[ev.target] = (ev.value, ev.event_id)
        sorted_group = _topo_sort_group(group_items, all_by_id, group_t, tol)
        ordered.extend(sorted_group)
        if writes and t0 + tol < group_t < t1 - tol:
            interior_cuts.append(group_t)

    n_segments = 1 + len(interior_cuts)
    if n_segments > max_segments:
        raise SubslotScheduleError(
            f"槽内分段数 {n_segments} 超过预算上限 {max_segments}",
            code="subslot_budget_exceeded",
            details={"segments": n_segments, "max_segments": max_segments},
        )
    boundaries = (t0, *interior_cuts, t1)
    deferred.sort(key=lambda e: (e.time_s, _KIND_ORDER[e.kind], e.event_id))
    deps = {ev.event_id: ev.depends_on for ev in ordered}
    budget = {
        "events_in_slot": len(ordered),
        "events_deferred": len(deferred),
        "segments": n_segments,
        "max_segments": int(max_segments),
        "max_events": int(max_events),
    }
    return SubslotSchedule(
        start_s=t0,
        stop_s=t1,
        ordered_events=tuple(ordered),
        deferred_events=tuple(deferred),
        segment_boundaries_s=boundaries,
        dependencies=deps,
        budget=budget,
    )
