"""Cluster-graph and cluster-preparation contracts (F-MBQC-1 / F-MBQC-2).

Anchors are independent of the implementation: the nullifier variance is a
closed form derived from the CZ action (``docs/vision-mbqc-simulator.md`` §4.1),
not a restatement of any function body here.
"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.mbqc import (
    ClusterGraph,
    append_prep,
    chain,
    nullifier_variances,
    nullifiers,
    prepare,
    square,
)


def _chain_state(n: int, r: float):
    return prepare(chain(n, squeezing=r))


# -- F-MBQC-1: graph as data ------------------------------------------------


def test_chain_equals_hand_written_edge_list() -> None:
    """AC1: the preset generator is sugar — same state as explicit edges."""
    hand = ClusterGraph(4, [(0, 1), (1, 2), (2, 3)], squeezing=2.0)
    preset = chain(4, squeezing=2.0)
    a, b = prepare(hand), prepare(preset)
    assert np.abs(a.V - b.V).max() == 0.0
    assert np.abs(a.rbar - b.rbar).max() == 0.0


def test_edges_are_order_insensitive_and_canonical() -> None:
    assert ClusterGraph(3, [(2, 0), (1, 2)]).edges == ((0, 2), (1, 2))


def test_from_adjacency_round_trip() -> None:
    g = chain(3, squeezing=1.5, weight=0.7)
    back = ClusterGraph.from_adjacency(g.adjacency(), squeezing=1.5)
    assert back == g


def test_square_lattice_topology() -> None:
    g = square(3, 2)
    assert g.nmode == 6
    # open boundaries: nx*(ny-1) horizontal + ny*(nx-1) vertical
    assert len(g.edges) == 3 * 1 + 2 * 2


def test_graph_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="self-loop"):
        ClusterGraph(3, [(1, 1)])
    with pytest.raises(ValueError, match="out of range"):
        ClusterGraph(2, [(0, 2)])
    with pytest.raises(ValueError, match="duplicate edge"):
        ClusterGraph(3, [(0, 1), (1, 0)])
    with pytest.raises(ValueError, match="nmode must be"):
        ClusterGraph(0)
    with pytest.raises(ValueError, match="scalar or one value per mode"):
        ClusterGraph(3, [(0, 1)], squeezing=(1.0, 2.0))
    with pytest.raises(ValueError, match="must be >= 0"):
        ClusterGraph(2, [(0, 1)], squeezing=-0.5)
    with pytest.raises(ValueError, match="non-uniform couplings"):
        ClusterGraph.from_adjacency(
            np.array([[0.0, 1.0, 2.0], [1.0, 0.0, 0.0], [2.0, 0.0, 0.0]])
        )


# -- F-MBQC-2: preparation + nullifier self-check ---------------------------


def test_squeezing_is_momentum() -> None:
    """Pins the resource convention: Var(p) = e^{-2r}/2, Var(x) = e^{+2r}/2."""
    r = 1.3
    state = _chain_state(1, r)
    assert state.V[0, 0] == pytest.approx(np.exp(2 * r) / 2, rel=1e-12)
    assert state.V[1, 1] == pytest.approx(np.exp(-2 * r) / 2, rel=1e-12)


@pytest.mark.parametrize(
    "graph",
    [
        chain(5, squeezing=2.0),
        ClusterGraph(3, [(0, 1), (1, 2), (0, 2)], squeezing=1.4),  # triangle
        ClusterGraph(4, [(0, 1), (0, 2), (0, 3)], squeezing=0.8),  # star
        square(3, 3, squeezing=1.1),
    ],
    ids=["chain5", "triangle", "star", "square3x3"],
)
def test_nullifier_variance_uniform_squeezing(graph: ClusterGraph) -> None:
    """AC2: Var(N_a) = e^{-2r}/2 for any topology."""
    r = float(graph.squeezing_vector()[0])
    state = prepare(graph)
    want = np.exp(-2 * r) / 2
    got = nullifier_variances(state, graph)
    assert np.allclose(got, want, rtol=1e-9, atol=0.0), f"{got} vs {want}"


def test_nullifier_variance_nonuniform_squeezing() -> None:
    """AC2: per-mode squeezing is honoured, not averaged."""
    r = np.array([0.5, 1.5, 2.5, 1.0])
    graph = chain(4, squeezing=tuple(r))
    got = nullifier_variances(prepare(graph), graph)
    assert np.allclose(got, np.exp(-2 * r) / 2, rtol=1e-9, atol=0.0)


def test_nullifier_variance_nonunit_weight() -> None:
    """AC2: the nullifier tracks the declared weight (w ≠ 1)."""
    graph = chain(3, squeezing=1.2, weight=0.6)
    got = nullifier_variances(prepare(graph), graph)
    assert np.allclose(got, np.exp(-2 * 1.2) / 2, rtol=1e-9, atol=0.0)


def test_nullifier_check_detects_a_wrong_graph() -> None:
    """Non-vacuity: the check must fail when the declared graph is wrong.

    Guards against a nullifier that ignores either the state or the graph.
    """
    state = prepare(chain(3, squeezing=1.5))
    # same edges declared, but the coupling is switched off -> check must fail
    wrong = ClusterGraph(3, [(0, 1), (1, 2)], squeezing=1.5, weight=0.0)
    got = nullifier_variances(state, wrong)
    assert not np.allclose(got, np.exp(-3.0) / 2, rtol=1e-3)


def test_nullifiers_are_the_declared_operators() -> None:
    graph = chain(3, squeezing=1.0, weight=0.5)
    N = nullifiers(graph)
    assert N.shape == (3, 6)
    # p_a column block is the identity; x block is -A
    assert np.array_equal(N[:, 3:], np.eye(3))
    assert np.array_equal(N[:, :3], -graph.adjacency())


def test_nullifier_variances_reject_mode_mismatch() -> None:
    with pytest.raises(ValueError, match="state has 2 modes"):
        nullifier_variances(prepare(chain(2)), chain(3))


# -- two independent preparation paths must agree ---------------------------


def test_circuit_prep_matches_state_prep() -> None:
    """``append_prep`` (circuit path) ≡ ``prepare`` (direct gate path).

    Two implementations of the same resource; drift between them would be
    invisible to the nullifier test alone.
    """
    graph = square(2, 3, squeezing=1.7, weight=0.9)
    circuit = GaussianCircuit(graph.nmode)
    append_prep(circuit, graph)
    via_circuit = circuit.run()
    direct = prepare(graph)
    assert np.abs(via_circuit.V - direct.V).max() < 1e-12
    assert np.abs(via_circuit.rbar - direct.rbar).max() < 1e-12


def test_append_prep_rejects_mode_mismatch() -> None:
    with pytest.raises(ValueError, match="circuit has 2 modes"):
        append_prep(GaussianCircuit(2), chain(3))
