"""The measurement-pattern layer compiles onto the existing executor (F-MBQC-5, AC5).

A pattern is a *declaration* (ordered measurements + outcome-driven
displacements); it lowers to a plain ``GaussianCircuit`` and reuses ``run()``
(ADR-0002 decision 1 — no second execution engine).
"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.circuit_common import ParamRef
from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.mbqc import MeasurementPattern, append_prep, chain, prepare


def test_pattern_without_ops_reproduces_cluster_prep() -> None:
    """Two independent prep paths: pattern(graph) vs prepare(graph)."""
    graph = chain(3, squeezing=1.5, weight=0.8)
    via_pattern = MeasurementPattern(graph).run()
    direct = prepare(graph)
    assert np.abs(via_pattern.V - direct.V).max() < 1e-12
    assert np.abs(via_pattern.rbar - direct.rbar).max() < 1e-12


def test_pattern_records_program_order_and_op_count() -> None:
    graph = chain(3, squeezing=1.0)
    pattern = MeasurementPattern(graph)
    pattern.measure(0, phi=0.0, name="m0")
    pattern.measure(1, phi=0.0, name="m1")
    pattern.feedforward(2, source="m1", gain=-1.0)
    assert [type(op).__name__ for op in pattern.ops] == [
        "Measure",
        "Measure",
        "Feedforward",
    ]
    # 3 squeezes + 2 CZ edges (prep) + 3 declared ops
    assert len(pattern.to_circuit()) == 5 + 3
    assert pattern.nmode == 3


def test_pattern_default_measurement_name() -> None:
    pattern = MeasurementPattern(chain(2, squeezing=1.0))
    pattern.measure(1)
    assert pattern.ops[0].name == "m1"


def test_pattern_is_seed_deterministic_and_seed_sensitive() -> None:
    graph = chain(3, squeezing=1.0)
    pattern = MeasurementPattern(graph)
    pattern.measure(0, phi=0.0, name="m0")
    pattern.measure(1, phi=0.0, name="m1")
    pattern.feedforward(2, source="m1", gain=-1.0)

    a = pattern.run(rng=np.random.default_rng(7))[1]
    b = pattern.run(rng=np.random.default_rng(7))[1]
    c = pattern.run(rng=np.random.default_rng(8))[1]
    assert a == b
    assert a != c


def test_pattern_accepts_a_custom_resource_circuit() -> None:
    """A pattern may run on any GaussianCircuit, not just a cluster graph."""
    resource = GaussianCircuit(2)
    resource.two_mode_squeeze(0, 1, r=2.0)
    pattern = MeasurementPattern(resource)
    pattern.measure(1, phi=0.0, name="m1")
    pattern.feedforward(0, source="m1", gain=-1.0)
    state, results = pattern.run(rng=np.random.default_rng(0))
    assert "m1" in results
    assert state.nmode == 1


def test_pattern_matches_the_hand_written_equivalent_circuit() -> None:
    """AC5: the compiled circuit is bit-identical to the hand-written one."""
    graph = chain(3, squeezing=1.5)
    pattern = MeasurementPattern(graph)
    pattern.measure(0, phi=0.3, name="m0")
    pattern.measure(1, phi=0.0, name="m1")
    pattern.feedforward(2, source="m1", gain=-1.0)

    hand = GaussianCircuit(3)
    append_prep(hand, graph)
    hand.measure_homodyne(0, phi=0.3, name="m0")
    hand.measure_homodyne(1, phi=0.0, name="m1")
    hand.displace(2, alpha=ParamRef("m1", gain=-1.0))

    via_pattern = pattern.run(rng=np.random.default_rng(5))
    via_hand = hand.run(rng=np.random.default_rng(5))
    assert via_pattern[1] == via_hand[1]  # same outcomes
    assert np.array_equal(via_pattern[0].rbar, via_hand[0].rbar)
    # centered covariance (never a scalar like <n>)
    assert np.abs(via_pattern[0].V - via_hand[0].V).max() == 0.0


def test_pattern_rejects_duplicate_measurement_name() -> None:
    pattern = MeasurementPattern(chain(2, squeezing=1.0))
    pattern.measure(0, name="dup")
    with pytest.raises(ValueError, match="already used"):
        pattern.measure(1, name="dup")


def test_pattern_rejects_feedforward_from_unmeasured_source() -> None:
    pattern = MeasurementPattern(chain(2, squeezing=1.0))
    pattern.feedforward(1, source="never_measured", gain=1.0)
    with pytest.raises(ValueError, match="has not been measured yet"):
        pattern.run(rng=np.random.default_rng(0))


def test_pattern_rejects_unknown_resource_type() -> None:
    with pytest.raises(TypeError, match="ClusterGraph or a GaussianCircuit"):
        MeasurementPattern("not a resource")  # type: ignore[arg-type]


def test_pattern_rejects_out_of_range_nodes() -> None:
    """A negative index must not silently wrap to the last mode."""
    pattern = MeasurementPattern(chain(3, squeezing=1.0))
    for bad in (-1, 3):
        with pytest.raises(IndexError, match="out of range"):
            pattern.measure(bad)
        with pytest.raises(IndexError, match="out of range"):
            pattern.feedforward(bad, source="m0", gain=1.0)
