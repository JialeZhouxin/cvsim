"""B3 分组探针测试：结构推演表、标识转移和 xxpp 微基准保护。"""

from __future__ import annotations

import math

import numpy as np
import pytest

from benchmarks.tdm_group_probe import (
    cross_block_is_zero,
    measure_merge,
    measure_scan,
    merge_xxpp_covariances,
    merge_xxpp_means,
    scan_cross_blocks,
    trace_groups,
)
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.network import (
    Connection,
    EventKey,
    Network,
    beamsplitter,
    coherent_source,
    homodyne,
    keep,
)
from cvsim.tdm.xingqi import XingqiSpec, build_xingqi_network
from tests.tdm_helpers import conditional_network, six_path_network, two_path_loop


def _wire(source: tuple[str, str], target: tuple[str, str]) -> Connection:
    return Connection(source=source, target=target)


def _three_source_remove_middle() -> Network:
    """s0+s1, then mix one branch with s2, then measure the middle mode."""

    instances = (
        coherent_source("s0", 0.2),
        coherent_source("s1", 0.3),
        coherent_source("s2", 0.4),
        beamsplitter("bs01", -math.pi / 4, 0.0),
        beamsplitter("bs12", -math.pi / 4, 0.0),
        homodyne("hd", 0.0),
        keep("k0"),
        keep("k1"),
    )
    connections = (
        _wire(("s0", "out"), ("bs01", "in0")),
        _wire(("s1", "out"), ("bs01", "in1")),
        _wire(("bs01", "out0"), ("bs12", "in0")),
        _wire(("s2", "out"), ("bs12", "in1")),
        _wire(("bs12", "out0"), ("hd", "in")),
        _wire(("bs01", "out1"), ("k0", "in")),
        _wire(("bs12", "out1"), ("k1", "in")),
    )
    return Network(instances=instances, connections=connections, name="remove_middle")


def _group_members(slot_trace) -> set[frozenset]:
    return {frozenset(group) for group in slot_trace.end_groups.groups}


def _peak_members(slot_trace) -> set[frozenset]:
    return {frozenset(group) for group in slot_trace.peak_groups.groups}


def test_delay_moves_identity() -> None:
    plan = compile_network(two_path_loop(3))
    trace = trace_groups(plan, 8)
    assert len(trace.slots) == 8

    slot0 = trace.slots[0]
    initial = EventKey("dly", "inflight", 0, "initial")
    assert slot0.arrived_modes["dly"] == initial
    written = slot0.delay_writes["dly"]
    assert written == EventKey("bs", "out1", 0, "beamsplitter")
    assert slot0.end_modes == 3
    assert slot0.peak_modes == 4

    # 槽 3 到达的模式必须就是槽 0 写入的同一稳定标识，延时不能新建标识。
    slot3 = trace.slots[3]
    assert slot3.arrived_modes["dly"] == written
    assert slot3.arrived_modes["dly"] == slot0.delay_writes["dly"]
    # 到达后与当前新源合并，峰值活跃模式数仍为 4。
    assert slot3.peak_modes == 4
    assert slot3.end_modes == 3


def test_remove_middle_does_not_split_group() -> None:
    plan = compile_network(_three_source_remove_middle())
    trace = trace_groups(plan, 1)
    slot = trace.slots[0]

    # 三个源经两次分束进入同一组；测量掉中间一个模式后，剩余两个模式仍在同组。
    assert slot.peak_modes == 3
    assert slot.end_modes == 2
    expected = frozenset(
        {
            EventKey("bs01", "out1", 0, "beamsplitter"),
            EventKey("bs12", "out1", 0, "beamsplitter"),
        }
    )
    assert _group_members(slot) == {expected}
    assert slot.end_groups.sizes == (2,)
    assert slot.peak_groups.sizes == (3,)


def test_keep_grows_across_slots() -> None:
    plan = compile_network(conditional_network())
    trace = trace_groups(plan, 3)

    assert [slot.end_modes for slot in trace.slots] == [1, 2, 3]
    for index, slot in enumerate(trace.slots):
        kept = EventKey("bs", "out1", index, "beamsplitter")
        assert any(kept in group for group in slot.end_groups.groups)

    # 第 0 槽保留的模式到第 2 槽仍在同一个组里，保留不等于丢弃或拆组。
    kept0 = EventKey("bs", "out1", 0, "beamsplitter")
    final = trace.slots[2]
    assert kept0 in {mode for group in final.end_groups.groups for mode in group}
    assert final.end_groups.sizes == (1, 1, 1)
    assert trace.slots[2].peak_modes == 4


def test_xxpp_merge_preserves_remote_entries() -> None:
    a, b = 2, 3
    rng = np.random.default_rng(7)
    cov_a = np.arange(1, (2 * a) ** 2 + 1, dtype=float).reshape(2 * a, 2 * a) * 0.1
    cov_b = (
        np.arange(1, (2 * b) ** 2 + 1, dtype=float).reshape(2 * b, 2 * b) * 0.2
        + rng.normal(scale=1e-3, size=(2 * b, 2 * b))
    )
    cov_a = (cov_a + cov_a.T) / 2.0
    cov_b = (cov_b + cov_b.T) / 2.0
    # 远端非零相关：a 的 x_0 与 p_last，b 的 x_last 与 p_0。
    cov_a[0, 2 * a - 1] = cov_a[2 * a - 1, 0] = 0.37
    cov_b[0, 2 * b - 1] = cov_b[2 * b - 1, 0] = -0.41

    mean_a = np.array([1.1, -2.3, 4.7, -5.9])
    mean_b = np.array([0.31, 0.62, -0.93, 1.24, -1.55, 2.86])

    merged = merge_xxpp_covariances(cov_a, cov_b)
    assert merged.shape == (2 * (a + b), 2 * (a + b))
    # 合并后的局部顺序必须是 [x_A, x_B, p_A, p_B]，即全部 x 在前、p 在后。
    map_a = list(range(a)) + list(range(a + b, a + b + a))
    map_b = list(range(a, a + b)) + list(range(a + b + a, 2 * (a + b)))
    np.testing.assert_allclose(merged[np.ix_(map_a, map_a)], cov_a, atol=0, rtol=0)
    np.testing.assert_allclose(merged[np.ix_(map_b, map_b)], cov_b, atol=0, rtol=0)
    # 独立组之间的交叉块必须保持为零，不能把远端相关复制到对方组。
    cross = merged[np.ix_(map_a, map_b)]
    assert np.count_nonzero(cross) == 0

    merged_mean = merge_xxpp_means(mean_a, mean_b)
    expected = np.concatenate(
        [mean_a[:a], mean_b[:b], mean_a[a:], mean_b[b:]]
    )
    np.testing.assert_array_equal(merged_mean, expected)
    # 非对称位移的每个条目都落在正确象限。
    assert merged_mean[0] == mean_a[0] != mean_a[a]
    assert merged_mean[a] == mean_b[0]
    assert merged_mean[a + b] == mean_a[a]
    assert merged_mean[a + b + a] == mean_b[b]


def test_tiny_nonzero_is_not_independence() -> None:
    block = np.zeros((2, 2), dtype=float)
    assert cross_block_is_zero(block)
    block[1, 1] = np.nextafter(0.0, 1.0)
    assert not cross_block_is_zero(block)
    block[1, 1] = 1e-300
    assert not cross_block_is_zero(block)
    block[1, 1] = 0.0
    block[0, 1] = -np.nextafter(0.0, 1.0)
    assert not cross_block_is_zero(block)

    # 全局 x 全在前 p 全在后时，最后一项微小非零也必须被完整交叉块扫描发现。
    sizes = (2, 3)
    total = sum(sizes)
    cov = np.zeros((2 * total, 2 * total), dtype=float)
    cov[np.diag_indices(2 * total)] = 0.5
    assert not scan_cross_blocks(cov, sizes)
    # 组 0 的最后一个 p 与组 1 的最后一个 p 是交叉块中最靠后的条目。
    p0_last = total + (sizes[0] - 1)
    p1_last = total + sum(sizes) - 1
    cov[p0_last, p1_last] = np.nextafter(0.0, 1.0)
    cov[p1_last, p0_last] = np.nextafter(0.0, 1.0)
    assert scan_cross_blocks(cov, sizes)


def test_group_table_matches_plan_section_one() -> None:
    two = trace_groups(compile_network(two_path_loop(3)), 8).slots[7]
    assert two.peak_modes == 4
    assert two.peak_groups.sizes == (2, 1, 1)
    assert two.peak_grouped_covariance_bytes == 32 * (4 + 1 + 1) == 192
    assert two.peak_single_covariance_bytes == 32 * 4 * 4 == 512

    six = trace_groups(compile_network(six_path_network()), 8).slots[7]
    assert six.peak_modes == 22
    assert sorted(six.peak_groups.sizes) == sorted([4] + [2] * 3 + [1] * 12)
    assert six.peak_grouped_covariance_bytes == 32 * (16 + 3 * 4 + 12) == 1280
    assert six.peak_single_covariance_bytes == 32 * 22 * 22 == 15488

    spec = XingqiSpec.for_case("baseline")
    plan = compile_network(build_xingqi_network(spec, quadrature="x"))
    trace = trace_groups(plan, 1028)
    slot0 = trace.slots[0]
    assert slot0.peak_modes == 133
    assert slot0.peak_groups.sizes == (6,) + (1,) * 127
    assert slot0.peak_grouped_covariance_bytes == 32 * (36 + 127) == 5216
    assert slot0.peak_single_covariance_bytes == 32 * 133 * 133 == 566048
    for index in (127, 128, 256, 513, 1027):
        slot = trace.slots[index]
        assert slot.peak_modes == 133
        assert slot.peak_groups.sizes == (133,)
        assert slot.peak_grouped_covariance_bytes == 566048
        assert slot.peak_single_covariance_bytes == 566048
        assert slot.end_modes == 129


def test_merge_and_scan_microbenchmarks_report_structure_and_timing() -> None:
    merged = measure_merge([(2, 3), (4, 4)], repeats=3)
    assert merged["repeats"] == 3
    assert [entry["pair"] for entry in merged["entries"]] == [[2, 3], [4, 4]]
    first = merged["entries"][0]
    assert first["combined_modes"] == 5
    assert first["single_matrix_bytes"] == 32 * 5 * 5
    assert first["preserved_error"] == 0.0
    assert first["timing"]["count"] == 3
    assert first["timing"]["median_s"] > 0.0
    assert first["timing"]["p95_s"] >= first["timing"]["median_s"]

    scan = measure_scan((1, 2, 4), repeats=3)
    assert scan["repeats"] == 3
    assert scan["sizes"] == [1, 2, 4]
    patterns = scan["patterns"]
    assert set(patterns) == {"zero", "early_nonzero", "last_tiny_nonzero"}
    assert patterns["zero"]["detected"] is False
    assert patterns["early_nonzero"]["detected"] is True
    assert patterns["last_tiny_nonzero"]["detected"] is True
    for name, entry in patterns.items():
        assert entry["timing"]["count"] == 3, name
        assert entry["timing"]["median_s"] > 0.0, name
        assert entry["timing"]["p95_s"] >= entry["timing"]["median_s"], name


@pytest.mark.parametrize(
    ("cov_a", "cov_b"),
    [
        (np.zeros((3, 3)), np.zeros((1, 1))),
        (np.zeros((2, 2)), np.zeros((2, 3))),
    ],
)
def test_merge_rejects_non_xxpp_inputs(cov_a: np.ndarray, cov_b: np.ndarray) -> None:
    with pytest.raises(ValueError):
        merge_xxpp_covariances(cov_a, cov_b)
