"""B3 结构性分组推演与 xxpp 合并/扫描微基准。

仅消费编译后的 :class:`~cvsim.tdm.compiler.Plan` 事件，不进入生产执行路径。
分组规则按“制备与耦合历史合并”：初始延时真空和每个新源各自独立成组；
单输入单输出门保留所在组；分束器合并双方完整组；延时只转交同一模式标识；
测量和丢弃只移除被消耗模式；keep 继续保留在组内。
"""

from __future__ import annotations

import statistics
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.tdm.compiler import Plan, PlannedEvent
from cvsim.tdm.network import (
    MEASUREMENT_KINDS,
    OPTICAL_GATE_KINDS,
    SOURCE_KINDS,
    EventKey,
)

ModeId = EventKey
_COV_MODE_BYTES = 32  # 2m x 2m float64
_MEAN_MODE_BYTES = 16  # 2m float64


def _check_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _check_repeats(repeats: object) -> int:
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError(f"repeats must be a positive integer, got {repeats!r}")
    return repeats


def _stats(samples: Sequence[float]) -> dict[str, Any]:
    values = [float(value) for value in samples]
    if not values:
        return {
            "count": 0,
            "min_s": None,
            "median_s": None,
            "p95_s": None,
            "max_s": None,
            "mean_s": None,
        }
    if any(not np.isfinite(value) or value <= 0.0 for value in values):
        raise ValueError("timing samples must be positive finite seconds")
    return {
        "count": len(values),
        "min_s": min(values),
        "median_s": float(statistics.median(values)),
        "p95_s": float(np.percentile(values, 95)),
        "max_s": max(values),
        "mean_s": float(statistics.fmean(values)),
    }


@dataclass(frozen=True)
class GroupView:
    """One deterministic snapshot of live mode groups."""

    groups: tuple[tuple[ModeId, ...], ...]

    @classmethod
    def from_sets(cls, group_map: dict[int, set[ModeId]]) -> GroupView:
        members = [
            tuple(sorted(group)) for group in group_map.values() if group
        ]
        members.sort(key=lambda group: (-len(group), group))
        return cls(groups=tuple(members))

    @property
    def sizes(self) -> tuple[int, ...]:
        return tuple(len(group) for group in self.groups)

    @property
    def group_count(self) -> int:
        return len(self.groups)

    @property
    def mode_count(self) -> int:
        return sum(self.sizes)

    @property
    def single_covariance_bytes(self) -> int:
        total = self.mode_count
        return _COV_MODE_BYTES * total * total

    @property
    def grouped_covariance_bytes(self) -> int:
        return _COV_MODE_BYTES * sum(size * size for size in self.sizes)

    @property
    def cross_covariance_bytes(self) -> int:
        return self.single_covariance_bytes - self.grouped_covariance_bytes

    @property
    def single_mean_bytes(self) -> int:
        return _MEAN_MODE_BYTES * self.mode_count

    @property
    def grouped_mean_bytes(self) -> int:
        return _MEAN_MODE_BYTES * self.mode_count

    @property
    def mapping_bytes(self) -> int:
        # Structural lower bound: int64 group id per mode + int64 group offsets.
        return 8 * self.mode_count + 8 * self.group_count

    @property
    def merge_workspace_bytes(self) -> int:
        ordered = sorted(self.sizes, reverse=True)
        if len(ordered) < 2:
            return 0
        a, b = ordered[0], ordered[1]
        combined = a + b
        # Extra temporary merged covariance block plus index maps for one pair.
        return _COV_MODE_BYTES * combined * combined + 8 * 2 * combined

    def summary(self) -> dict[str, Any]:
        return {
            "sizes": list(self.sizes),
            "mode_count": self.mode_count,
            "group_count": self.group_count,
            "grouped_covariance_bytes": self.grouped_covariance_bytes,
            "single_covariance_bytes": self.single_covariance_bytes,
            "cross_covariance_bytes": self.cross_covariance_bytes,
            "grouped_mean_bytes": self.grouped_mean_bytes,
            "single_mean_bytes": self.single_mean_bytes,
            "mapping_bytes": self.mapping_bytes,
            "merge_workspace_bytes": self.merge_workspace_bytes,
        }


@dataclass(frozen=True)
class MergeRecord:
    slot: int
    instance: str
    left_size: int
    right_size: int
    combined_size: int
    same_group: bool


@dataclass(frozen=True)
class SlotTrace:
    slot: int
    peak_modes: int
    end_modes: int
    peak_groups: GroupView
    end_groups: GroupView
    merges: tuple[MergeRecord, ...]
    arrived_modes: dict[str, ModeId]
    delay_writes: dict[str, ModeId]

    @property
    def peak_group_sizes(self) -> tuple[int, ...]:
        return self.peak_groups.sizes

    @property
    def end_group_sizes(self) -> tuple[int, ...]:
        return self.end_groups.sizes

    @property
    def peak_grouped_covariance_bytes(self) -> int:
        return self.peak_groups.grouped_covariance_bytes

    @property
    def peak_single_covariance_bytes(self) -> int:
        return self.peak_groups.single_covariance_bytes

    def summary(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "peak_modes": self.peak_modes,
            "end_modes": self.end_modes,
            "peak_groups": self.peak_groups.summary(),
            "end_groups": self.end_groups.summary(),
            "merge_count": len(self.merges),
            "merges": [
                {
                    "instance": record.instance,
                    "left_size": record.left_size,
                    "right_size": record.right_size,
                    "combined_size": record.combined_size,
                    "same_group": record.same_group,
                }
                for record in self.merges
            ],
            "arrived_modes": [
                {
                    "delay": delay,
                    "mode": {
                        "instance": mode.instance,
                        "port": mode.port,
                        "slot": mode.slot,
                        "op": mode.op,
                    },
                }
                for delay, mode in sorted(self.arrived_modes.items())
            ],
            "delay_writes": [
                {
                    "delay": delay,
                    "mode": {
                        "instance": mode.instance,
                        "port": mode.port,
                        "slot": mode.slot,
                        "op": mode.op,
                    },
                }
                for delay, mode in sorted(self.delay_writes.items())
            ],
        }


@dataclass(frozen=True)
class GroupTrace:
    version: str
    slots: tuple[SlotTrace, ...]
    merge_records: tuple[MergeRecord, ...]

    def slot(self, index: int) -> SlotTrace:
        return self.slots[index]

    @property
    def merge_count(self) -> int:
        return len(self.merge_records)

    @property
    def merge_frequency(self) -> dict[tuple[int, int], int]:
        counter: Counter[tuple[int, int]] = Counter()
        for record in self.merge_records:
            pair = (
                min(record.left_size, record.right_size),
                max(record.left_size, record.right_size),
            )
            counter[pair] += 1
        return dict(sorted(counter.items()))

    @property
    def distinct_merge_frequency(self) -> dict[tuple[int, int], int]:
        counter: Counter[tuple[int, int]] = Counter()
        for record in self.merge_records:
            if record.same_group:
                continue
            pair = (
                min(record.left_size, record.right_size),
                max(record.left_size, record.right_size),
            )
            counter[pair] += 1
        return dict(sorted(counter.items()))

    @property
    def same_group_merge_count(self) -> int:
        return sum(1 for record in self.merge_records if record.same_group)

    @property
    def distinct_merge_count(self) -> int:
        return sum(1 for record in self.merge_records if not record.same_group)

    def summary(self) -> dict[str, Any]:
        if not self.slots:
            max_peak = 0
            max_grouped = 0
            max_single = 0
        else:
            max_peak = max(slot.peak_modes for slot in self.slots)
            max_grouped = max(
                slot.peak_groups.grouped_covariance_bytes for slot in self.slots
            )
            max_single = max(
                slot.peak_groups.single_covariance_bytes for slot in self.slots
            )
        merge_freq = self.merge_frequency
        distinct_freq = self.distinct_merge_frequency
        same_count = self.same_group_merge_count
        distinct_count = self.distinct_merge_count
        return {
            "plan_version": self.version,
            "slots_traced": len(self.slots),
            "max_peak_modes": max_peak,
            "max_grouped_covariance_bytes": max_grouped,
            "max_single_covariance_bytes": max_single,
            "merge_count": self.merge_count,
            "same_group_merge_count": same_count,
            "distinct_group_merge_count": distinct_count,
            "merge_frequency": [
                {"sizes": [a, b], "count": count}
                for (a, b), count in merge_freq.items()
            ],
            "distinct_merge_frequency": [
                {"sizes": [a, b], "count": count}
                for (a, b), count in distinct_freq.items()
            ],
            "slot_summaries": [slot.summary() for slot in self.slots],
        }


def trace_groups(plan: Plan, slots: int) -> GroupTrace:
    """Trace the historical-merge grouping for ``slots`` cold-start slots."""

    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 0:
        raise ValueError(f"slots must be a non-negative integer, got {slots!r}")
    if not isinstance(plan, Plan):
        raise ValueError("plan must be a compiled Plan")
    if plan.feedforward:
        raise ValueError(
            "trace_groups does not model feed-forward plans; grouping is unsupported"
        )

    event_by_instance = {event.instance: event for event in plan.events}
    groups: dict[int, set[ModeId]] = {}
    mode_group: dict[ModeId, int] = {}
    live: set[ModeId] = set()
    status: dict[ModeId, str] = {}
    due: dict[tuple[str, int], ModeId] = {}
    next_gid = 0

    def add_new_group(mode: ModeId, mode_status: str) -> None:
        nonlocal next_gid
        gid = next_gid
        next_gid += 1
        groups[gid] = {mode}
        mode_group[mode] = gid
        live.add(mode)
        status[mode] = mode_status

    for delay_id, delay_slots in sorted(plan.delays.items()):
        for position in range(delay_slots):
            mode = EventKey(delay_id, "inflight", position, "initial")
            add_new_group(mode, "in_flight")
            due[(delay_id, position)] = mode

    def remove_mode(mode: ModeId) -> None:
        gid = mode_group.pop(mode)
        groups[gid].discard(mode)
        live.discard(mode)
        status.pop(mode, None)
        if not groups[gid]:
            del groups[gid]

    slot_traces: list[SlotTrace] = []
    all_merges: list[MergeRecord] = []

    for slot in range(slots):
        available: dict[str, ModeId] = {}
        arrived: dict[str, ModeId] = {}
        for delay_id in sorted(plan.delays):
            key = (delay_id, slot)
            if key not in due:
                raise ValueError(f"delay {delay_id!r}: no arrival scheduled for slot {slot}")
            mode = due.pop(key)
            status[mode] = "active"
            available[delay_id] = mode
            arrived[delay_id] = mode

        peak_modes = len(live)
        peak_bytes = _COV_MODE_BYTES * sum(len(group) ** 2 for group in groups.values())
        peak_view = GroupView.from_sets(groups)

        def consider_peak() -> None:
            nonlocal peak_modes, peak_bytes, peak_view
            count = len(live)
            grouped = _COV_MODE_BYTES * sum(
                len(group) ** 2 for group in groups.values()
            )
            if count > peak_modes or (count == peak_modes and grouped > peak_bytes):
                peak_modes = count
                peak_bytes = grouped
                peak_view = GroupView.from_sets(groups)

        slot_merges: list[MergeRecord] = []
        delay_writes: dict[str, ModeId] = {}

        def resolve_input(
            event: PlannedEvent,
            port_input: Any,
            available: dict[str, ModeId] = available,
            slot: int = slot,
        ) -> ModeId:
            if port_input.delayed:
                if port_input.source_instance not in available:
                    raise ValueError(
                        f"{event.instance}.{port_input.port}: delay "
                        f"{port_input.source_instance!r} arrived twice or not at all"
                    )
                return available.pop(port_input.source_instance)
            source_event = event_by_instance[port_input.source_instance]
            return EventKey(
                port_input.source_instance,
                port_input.source_port,
                slot,
                source_event.kind,
            )

        for event in plan.events:
            kind = event.kind
            if kind in SOURCE_KINDS:
                add_new_group(EventKey(event.instance, "out", slot, kind), "active")
            elif kind in OPTICAL_GATE_KINDS:
                input_modes = [resolve_input(event, port) for port in event.inputs]
                if any(status.get(mode) != "active" for mode in input_modes):
                    raise ValueError(
                        f"{event.instance}: gate input is not active at slot {slot}"
                    )
                input_groups: list[int] = []
                for mode in input_modes:
                    gid = mode_group[mode]
                    if gid not in input_groups:
                        input_groups.append(gid)
                same_group = len(input_groups) == 1
                if len(input_modes) >= 2 and len(event.inputs) >= 2:
                    left_size = len(groups[input_groups[0]])
                    right_size = (
                        left_size
                        if same_group
                        else len(groups[input_groups[1]])
                    )
                    record_merge = (left_size, right_size, same_group)
                else:
                    record_merge = None

                target = input_groups[0]
                for other in input_groups[1:]:
                    for member in list(groups[other]):
                        groups[target].add(member)
                        mode_group[member] = target
                    del groups[other]
                for mode in input_modes:
                    groups[target].discard(mode)
                    live.discard(mode)
                    status.pop(mode, None)
                    mode_group.pop(mode, None)
                outputs = [
                    EventKey(event.instance, port, slot, kind)
                    for port in event.output_ports
                ]
                for output in outputs:
                    groups[target].add(output)
                    mode_group[output] = target
                    live.add(output)
                    status[output] = "active"
                if record_merge is not None:
                    left_size, right_size, same_group = record_merge
                    merge = MergeRecord(
                        slot=slot,
                        instance=event.instance,
                        left_size=left_size,
                        right_size=right_size,
                        combined_size=len(groups[target]),
                        same_group=same_group,
                    )
                    slot_merges.append(merge)
                    all_merges.append(merge)
            elif kind in MEASUREMENT_KINDS:
                mode = resolve_input(event, event.inputs[0])
                if status.get(mode) != "active":
                    raise ValueError(
                        f"{event.instance}: measurement input is not active at slot {slot}"
                    )
                remove_mode(mode)
            elif kind == "keep":
                mode = resolve_input(event, event.inputs[0])
                if status.get(mode) != "active":
                    raise ValueError(
                        f"{event.instance}: keep input is not active at slot {slot}"
                    )
                status[mode] = "kept"
            elif kind == "discard":
                mode = resolve_input(event, event.inputs[0])
                if status.get(mode) != "active":
                    raise ValueError(
                        f"{event.instance}: discard input is not active at slot {slot}"
                    )
                remove_mode(mode)
            elif kind == "delay":
                mode = resolve_input(event, event.inputs[0])
                if status.get(mode) != "active":
                    raise ValueError(
                        f"{event.instance}: delay input is not active at slot {slot}"
                    )
                delay_slots = plan.delays[event.instance]
                status[mode] = "in_flight"
                due[(event.instance, slot + delay_slots)] = mode
                delay_writes[event.instance] = mode
            else:
                raise ValueError(
                    f"{event.instance}: unsupported device kind {kind!r} in group probe"
                )
            consider_peak()

        if available:
            raise ValueError(
                f"slot {slot}: unconsumed delayed outputs {sorted(available)}"
            )
        end_view = GroupView.from_sets(groups)
        slot_traces.append(
            SlotTrace(
                slot=slot,
                peak_modes=peak_modes,
                end_modes=len(live),
                peak_groups=peak_view,
                end_groups=end_view,
                merges=tuple(slot_merges),
                arrived_modes=arrived,
                delay_writes=delay_writes,
            )
        )

    return GroupTrace(
        version=plan.version,
        slots=tuple(slot_traces),
        merge_records=tuple(all_merges),
    )


def _index_maps(left_modes: int, right_modes: int) -> tuple[np.ndarray, np.ndarray]:
    if left_modes < 0 or right_modes < 0:
        raise ValueError("mode counts must be non-negative")
    total = left_modes + right_modes
    map_a = np.array(
        list(range(left_modes))
        + list(range(left_modes + right_modes, left_modes + right_modes + left_modes)),
        dtype=np.intp,
    )
    map_b = np.array(
        list(range(left_modes, left_modes + right_modes))
        + list(range(left_modes + right_modes + left_modes, 2 * total)),
        dtype=np.intp,
    )
    return map_a, map_b


def merge_xxpp_covariances(cov_a: np.ndarray, cov_b: np.ndarray) -> np.ndarray:
    """Merge two independent group covariance blocks into local xxpp order.

    Input blocks are each in their own xxpp order ``[x_A, p_A]`` and
    ``[x_B, p_B]``.  The result uses ``[x_A, x_B, p_A, p_B]`` (all x before
    all p) and keeps all original entries at their exact positions; cross
    blocks between independent groups are zero.
    """

    a = np.asarray(cov_a, dtype=float)
    b = np.asarray(cov_b, dtype=float)
    for name, matrix in (("cov_a", a), ("cov_b", b)):
        if matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1]:
            raise ValueError(f"{name} must be a square 2m x 2m matrix")
        if matrix.shape[0] % 2 != 0:
            raise ValueError(f"{name} dimension must be even (xxpp for m modes)")
    left = a.shape[0] // 2
    right = b.shape[0] // 2
    map_a, map_b = _index_maps(left, right)
    out = np.zeros((2 * (left + right), 2 * (left + right)), dtype=float)
    out[np.ix_(map_a, map_a)] = a
    out[np.ix_(map_b, map_b)] = b
    return out


def merge_xxpp_means(mean_a: np.ndarray, mean_b: np.ndarray) -> np.ndarray:
    """Merge two group means from ``[x_A,p_A]``/``[x_B,p_B]`` to x-then-p."""

    a = np.asarray(mean_a, dtype=float)
    b = np.asarray(mean_b, dtype=float)
    for name, vector in (("mean_a", a), ("mean_b", b)):
        if vector.ndim != 1 or vector.shape[0] % 2 != 0:
            raise ValueError(f"{name} must be a 1-D vector of even length")
    left = a.shape[0] // 2
    right = b.shape[0] // 2
    out = np.empty(2 * (left + right), dtype=float)
    out[:left] = a[:left]
    out[left : left + right] = b[:right]
    out[left + right : 2 * left + right] = a[left:]
    out[2 * left + right :] = b[right:]
    return out


def group_xxpp_indices(sizes: Sequence[int], group_index: int) -> np.ndarray:
    """Return global x-all-first xxpp indices for one contiguous mode group."""

    parsed = [_check_positive_int(size, "sizes") for size in sizes]
    if not parsed:
        raise ValueError("sizes must be non-empty")
    if isinstance(group_index, bool) or not isinstance(group_index, int):
        raise ValueError("group_index must be an integer")
    if not 0 <= group_index < len(parsed):
        raise IndexError("group_index out of range")
    total = sum(parsed)
    offset = sum(parsed[:group_index])
    count = parsed[group_index]
    x_indices = list(range(offset, offset + count))
    p_indices = list(range(total + offset, total + offset + count))
    return np.array(x_indices + p_indices, dtype=np.intp)


def cross_block_is_zero(block: np.ndarray) -> bool:
    """Exact zero test: any tiny nonzero entry means the groups are coupled."""

    array = np.asarray(block)
    if array.size == 0:
        return True
    return not bool(np.any(array != 0.0))


def scan_cross_blocks(cov: np.ndarray, sizes: Sequence[int]) -> bool:
    """Return ``True`` if any cross-group block of a full cov is nonzero.

    The full covariance is in global xxpp order: all ``x`` coordinates of
    every group first, then all ``p`` coordinates.  Every entry is checked
    with exact ``!= 0.0``; no numerical tolerance is applied.
    """

    parsed = [_check_positive_int(size, "sizes") for size in sizes]
    if len(parsed) < 1:
        raise ValueError("sizes must be non-empty")
    matrix = np.asarray(cov)
    total = sum(parsed)
    if matrix.shape != (2 * total, 2 * total):
        raise ValueError(
            f"cov shape must be {(2 * total, 2 * total)}, got {matrix.shape}"
        )
    if len(parsed) < 2:
        return False
    indices = [group_xxpp_indices(parsed, index) for index in range(len(parsed))]
    for i in range(len(parsed)):
        for j in range(i + 1, len(parsed)):
            if not cross_block_is_zero(matrix[np.ix_(indices[i], indices[j])]):
                return True
            if not cross_block_is_zero(matrix[np.ix_(indices[j], indices[i])]):
                return True
    return False


def _time_call(function: Callable[[], Any]) -> float:
    start = time.perf_counter_ns()
    function()
    elapsed_ns = time.perf_counter_ns() - start
    # 计时分辨率限制下也不输出零耗时；正常矩阵操作远高于 1 ns。
    return max(elapsed_ns, 1) / 1e9


def _measure(function: Callable[[], Any], repeats: int) -> dict[str, Any]:
    function()
    samples = [_time_call(function) for _ in range(repeats)]
    return _stats(samples)


def _normalize_pairs(sizes: Sequence[int | Sequence[int]]) -> list[tuple[int, int]]:
    if isinstance(sizes, (str, bytes)):
        raise ValueError("sizes must be a sequence of ints or (a, b) pairs")
    pairs: list[tuple[int, int]] = []
    for item in sizes:
        if isinstance(item, int) and not isinstance(item, bool):
            value = _check_positive_int(item, "size")
            pairs.append((value, value))
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
            if len(item) != 2:
                raise ValueError("each merge size pair must have two entries")
            pairs.append(
                (
                    _check_positive_int(item[0], "left size"),
                    _check_positive_int(item[1], "right size"),
                )
            )
        else:
            raise ValueError(f"unsupported merge size entry {item!r}")
    if not pairs:
        raise ValueError("sizes must be non-empty")
    return pairs


def _synthetic_cov(modes: int, offset: float) -> np.ndarray:
    size = 2 * modes
    raw = np.arange(1, size * size + 1, dtype=float).reshape(size, size) * 0.01 + offset
    return raw + np.eye(size, dtype=float) * 0.5


def _synthetic_mean(modes: int, offset: float) -> np.ndarray:
    return (np.arange(2 * modes, dtype=float) + 1.0) * 0.25 + offset


def _merge_preserved_error(
    cov_a: np.ndarray, cov_b: np.ndarray, mean_a: np.ndarray, mean_b: np.ndarray
) -> float:
    merged_cov = merge_xxpp_covariances(cov_a, cov_b)
    merged_mean = merge_xxpp_means(mean_a, mean_b)
    left = cov_a.shape[0] // 2
    right = cov_b.shape[0] // 2
    map_a, map_b = _index_maps(left, right)
    errors = [
        float(np.max(np.abs(merged_cov[np.ix_(map_a, map_a)] - cov_a))),
        float(np.max(np.abs(merged_cov[np.ix_(map_b, map_b)] - cov_b))),
        float(np.max(np.abs(merged_cov[np.ix_(map_a, map_b)]))),
        float(np.max(np.abs(merged_cov[np.ix_(map_b, map_a)]))),
    ]
    expected_mean = np.concatenate(
        [mean_a[:left], mean_b[:right], mean_a[left:], mean_b[right:]]
    )
    errors.append(float(np.max(np.abs(merged_mean - expected_mean))))
    return max(errors)


def _replace_mapping(keys_a: list[int], keys_b: list[int]) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for key in keys_a:
        mapping[key] = 0
    for key in keys_b:
        mapping[key] = 0
    return mapping


def measure_merge(
    sizes: Sequence[int | Sequence[int]], repeats: int
) -> dict[str, Any]:
    """Microbenchmark xxpp merge, index gather and replacement mapping."""

    count = _check_repeats(repeats)
    pairs = _normalize_pairs(sizes)
    entries: list[dict[str, Any]] = []
    for left, right in pairs:
        cov_a = _synthetic_cov(left, 0.0)
        cov_b = _synthetic_cov(right, 1.0)
        mean_a = _synthetic_mean(left, 0.0)
        mean_b = _synthetic_mean(right, 1.0)
        combined = left + right
        map_a, map_b = _index_maps(left, right)
        keys_a = list(range(left))
        keys_b = list(range(left, combined))

        def merge_call(
            cov_a: np.ndarray = cov_a,
            cov_b: np.ndarray = cov_b,
            mean_a: np.ndarray = mean_a,
            mean_b: np.ndarray = mean_b,
            map_a: np.ndarray = map_a,
            map_b: np.ndarray = map_b,
        ) -> None:
            merged_cov = merge_xxpp_covariances(cov_a, cov_b)
            merged_mean = merge_xxpp_means(mean_a, mean_b)
            # Touch the remote entries so the operation cannot be optimized away.
            _ = merged_cov[np.ix_(map_a, map_a)]
            _ = merged_cov[np.ix_(map_b, map_b)]
            _ = merged_mean[0] + merged_mean[-1]

        error = _merge_preserved_error(cov_a, cov_b, mean_a, mean_b)
        timing = _measure(merge_call, count)

        def index_call(
            left: int = left, right: int = right
        ) -> tuple[np.ndarray, np.ndarray]:
            return _index_maps(left, right)

        def mapping_call(
            keys_a: list[int] = keys_a, keys_b: list[int] = keys_b
        ) -> dict[int, int]:
            return _replace_mapping(keys_a, keys_b)

        index_timing = _measure(index_call, count)
        mapping_timing = _measure(mapping_call, count)
        single_bytes = _COV_MODE_BYTES * combined * combined
        entries.append(
            {
                "pair": [left, right],
                "combined_modes": combined,
                "single_matrix_bytes": single_bytes,
                "input_matrices_bytes": _COV_MODE_BYTES
                * (left * left + right * right),
                "mean_bytes": _MEAN_MODE_BYTES * combined,
                "mapping_bytes": 8 * combined,
                "peak_extra_bytes": single_bytes + _MEAN_MODE_BYTES * combined,
                "preserved_error": error,
                "timing": timing,
                "breakdown": {
                    "xxpp_merge": timing,
                    "index_gather": index_timing,
                    "replacement_mapping": mapping_timing,
                },
                "note": (
                    "只测进程内结构化复制成本；不含 Python 对象头、"
                    "分配器缓存或完整分组执行器开销"
                ),
            }
        )
    return {
        "repeats": count,
        "entries": entries,
        "note": "所有临时矩阵均在基准进程内生成，未修改生产存储",
    }


def _pattern_covariance(
    sizes: Sequence[int], pattern: str
) -> tuple[np.ndarray, bool]:
    total = sum(sizes)
    cov = np.zeros((2 * total, 2 * total), dtype=float)
    cov[np.diag_indices(2 * total)] = 0.5
    expected = False
    if pattern == "zero":
        expected = False
    elif pattern == "early_nonzero":
        # 第一对组的最早 x-x 交叉项。
        first_group = group_xxpp_indices(sizes, 0)[0]
        second_group = group_xxpp_indices(sizes, 1)[0]
        cov[first_group, second_group] = 1e-3
        cov[second_group, first_group] = 1e-3
        expected = True
    elif pattern == "last_tiny_nonzero":
        last_left = group_xxpp_indices(sizes, len(sizes) - 2)[-1]
        last_right = group_xxpp_indices(sizes, len(sizes) - 1)[-1]
        tiny = float(np.nextafter(0.0, 1.0))
        cov[last_left, last_right] = tiny
        cov[last_right, last_left] = tiny
        expected = True
    else:
        raise ValueError(f"unknown scan pattern {pattern!r}")
    return cov, expected


def measure_scan(sizes: Sequence[int], repeats: int) -> dict[str, Any]:
    """Microbenchmark full cross-block scans on three controlled inputs."""

    count = _check_repeats(repeats)
    if isinstance(sizes, (str, bytes)):
        raise ValueError("sizes must be a sequence of positive group sizes")
    parsed = [_check_positive_int(size, "sizes") for size in sizes]
    if len(parsed) < 2:
        raise ValueError("at least two groups are required for cross-block scans")
    total = sum(parsed)
    patterns: dict[str, Any] = {}
    for name in ("zero", "early_nonzero", "last_tiny_nonzero"):
        cov, expected = _pattern_covariance(parsed, name)
        detected = scan_cross_blocks(cov, parsed)
        if detected != expected:
            raise AssertionError(
                f"scan pattern {name} expected {expected}, got {detected}"
            )
        def scan_call(cov: np.ndarray = cov, parsed: list[int] = parsed) -> bool:
            return scan_cross_blocks(cov, parsed)

        timing = _measure(scan_call, count)
        patterns[name] = {
            "expected": expected,
            "detected": detected,
            "timing": timing,
            "note": "exact != 0.0 check; tiny nonzero entries count as coupling",
        }
    return {
        "repeats": count,
        "sizes": parsed,
        "matrix_modes": total,
        "covariance_bytes": _COV_MODE_BYTES * total * total,
        "patterns": patterns,
        "note": (
            "完整交叉块扫描只测检查成本；未假定任何相关项可忽略，"
            "也未据此改变生产执行器"
        ),
    }


__all__ = [
    "GroupTrace",
    "GroupView",
    "MergeRecord",
    "SlotTrace",
    "cross_block_is_zero",
    "group_xxpp_indices",
    "measure_merge",
    "measure_scan",
    "merge_xxpp_covariances",
    "merge_xxpp_means",
    "scan_cross_blocks",
    "trace_groups",
]
