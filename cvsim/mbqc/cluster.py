"""Cluster-state preparation and the nullifier self-check.

Preparation is a direct symplectic composition (no measurements involved, so no
circuit is needed): momentum-squeeze every mode, then CZ every edge.  The
nullifier variance is the objective acceptance test for **any** user graph —
see ``docs/vision-mbqc-simulator.md`` §4.1.
"""

from __future__ import annotations

import numpy as np

from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.gaussian.gates import cz, squeeze
from cvsim.gaussian.state import GaussianState
from cvsim.mbqc.graph import ClusterGraph

__all__ = ["append_prep", "nullifier_variances", "nullifiers", "prepare"]

_SQUEEZE_PHI = np.pi / 2  # momentum squeezing: Var(p) = e^{-2r}/2


def prepare(graph: ClusterGraph) -> GaussianState:
    """Prepare the cluster state declared by ``graph`` from vacuum."""
    state = GaussianState.vacuum(graph.nmode)
    for mode, r in enumerate(graph.squeezing_vector()):
        state = squeeze(state, float(r), mode, _SQUEEZE_PHI)
    for a, b in graph.edges:
        state = cz(state, graph.weight, a, b)
    return state


def append_prep(circuit: GaussianCircuit, graph: ClusterGraph) -> GaussianCircuit:
    """Append the cluster preparation ops to ``circuit`` (mutates and returns it).

    Used by the measurement-pattern layer, which needs the resource as circuit
    ops rather than as a state.
    """
    if circuit.nmode != graph.nmode:
        raise ValueError(f"circuit has {circuit.nmode} modes, graph has {graph.nmode}")
    for mode, r in enumerate(graph.squeezing_vector()):
        circuit.squeeze(mode, r=float(r), phi=float(_SQUEEZE_PHI))
    for a, b in graph.edges:
        circuit.cz(a, b, weight=graph.weight)
    return circuit


def nullifiers(graph: ClusterGraph) -> np.ndarray:
    """Nullifier coefficient matrix ``N``, shape ``(nmode, 2 * nmode)`` in xxpp.

    Row ``a`` is ``p_a - sum_b A_ab x_b``: the operator that the cluster state
    squeezes to zero (up to ``e^{-2r_a}``).
    """
    n = graph.nmode
    N = np.zeros((n, 2 * n))
    N[:, :n] = -graph.adjacency()
    N[:, n:] = np.eye(n)
    return N


def nullifier_variances(state: GaussianState, graph: ClusterGraph) -> np.ndarray:
    """Variance of every nullifier in ``state``, shape ``(nmode,)``.

    For a correctly prepared cluster this equals ``e^{-2r_a} / 2`` per mode.
    """
    if state.nmode != graph.nmode:
        raise ValueError(f"state has {state.nmode} modes, graph has {graph.nmode}")
    N = nullifiers(graph)
    return np.asarray(np.einsum("ij,jk,ik->i", N, state.V, N), dtype=float)
