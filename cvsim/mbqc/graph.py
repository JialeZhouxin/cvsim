"""Cluster-state graphs — the resource is user data, not a hard-coded lattice.

A :class:`ClusterGraph` is the *declaration* of a continuous-variable cluster
state: vertices are optical modes, edges are CZ couplings, and every vertex
carries its own squeezing strength.  Nothing here assumes a lattice —
:func:`chain` / :func:`square` are convenience generators over the same data
model, not privileged code paths.

Physics and conventions: ``docs/vision-mbqc-simulator.md`` §4.1.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import numpy as np

__all__ = ["ClusterGraph", "chain", "square"]


def _normalize_edges(
    nmode: int, edges: Iterable[Sequence[int]]
) -> tuple[tuple[int, int], ...]:
    """Validate and canonicalize edges to sorted ``(low, high)`` pairs."""
    out: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for edge in edges:
        a, b = int(edge[0]), int(edge[1])
        if a == b:
            raise ValueError(f"self-loop at mode {a}: a cluster edge joins two distinct modes")
        if not (0 <= a < nmode and 0 <= b < nmode):
            raise ValueError(f"edge ({a}, {b}) out of range for nmode={nmode}")
        key = (a, b) if a < b else (b, a)
        if key in seen:
            raise ValueError(f"duplicate edge {key}")
        seen.add(key)
        out.append(key)
    out.sort()
    return tuple(out)


@dataclass(frozen=True)
class ClusterGraph:
    """A CV cluster state declaration.

    Parameters
    ----------
    nmode:
        Number of modes (vertices).  Must be >= 1.
    edges:
        CZ couplings as mode pairs; order-insensitive, self-loops and
        duplicates are rejected.
    squeezing:
        Momentum-squeezing strength ``r`` — either one scalar for all modes or
        one value per mode.  Normalized to a per-mode tuple on construction.
    weight:
        Uniform CZ coupling strength on every edge (v1: one weight per graph).

    Examples
    --------
    >>> from cvsim.mbqc import ClusterGraph
    >>> g = ClusterGraph(4, [(0, 1), (1, 2), (2, 3)], squeezing=2.0)
    >>> g.adjacency().shape
    (4, 4)
    """

    nmode: int
    edges: tuple[tuple[int, int], ...] = ()
    squeezing: float | tuple[float, ...] = 1.0
    weight: float = 1.0

    def __post_init__(self) -> None:
        nmode = int(self.nmode)
        if nmode < 1:
            raise ValueError(f"nmode must be >= 1, got {self.nmode}")
        object.__setattr__(self, "nmode", nmode)
        object.__setattr__(self, "edges", _normalize_edges(nmode, self.edges))
        object.__setattr__(self, "weight", float(self.weight))

        sq: np.ndarray = np.asarray(self.squeezing, dtype=float).reshape(-1)
        if sq.size == 1:
            sq = np.repeat(sq, nmode)
        elif sq.size != nmode:
            raise ValueError(
                f"squeezing must be a scalar or one value per mode ({nmode}), got {sq.size}"
            )
        if np.any(sq < 0):
            raise ValueError("squeezing r must be >= 0")
        object.__setattr__(self, "squeezing", tuple(float(x) for x in sq))

    # -- constructors ----------------------------------------------------

    @classmethod
    def from_adjacency(
        cls,
        adjacency: np.ndarray,
        squeezing: float | tuple[float, ...] = 1.0,
    ) -> ClusterGraph:
        """Build from a symmetric adjacency matrix.

        v1 carries a single uniform CZ weight per graph, so every non-zero
        coupling must have the same value; that common value becomes the
        graph's ``weight`` (there is no separate parameter to override it).
        """
        A = np.asarray(adjacency, dtype=float)
        if A.ndim != 2 or A.shape[0] != A.shape[1]:
            raise ValueError(f"adjacency must be square, got shape {A.shape}")
        if not np.allclose(A, A.T):
            raise ValueError("adjacency must be symmetric")
        if np.any(np.diag(A) != 0.0):
            raise ValueError("adjacency diagonal must be zero (no self-loops)")
        nonzero = A[A != 0.0]
        weight = float(nonzero[0]) if nonzero.size else 1.0
        if nonzero.size and not np.allclose(nonzero, weight):
            raise ValueError(
                "adjacency has non-uniform couplings; v1 supports one CZ weight per graph"
            )
        n = A.shape[0]
        edges = [(i, j) for i in range(n) for j in range(i + 1, n) if A[i, j] != 0.0]
        return cls(nmode=n, edges=tuple(edges), squeezing=squeezing, weight=weight)

    # -- accessors -------------------------------------------------------

    def adjacency(self) -> np.ndarray:
        """Symmetric adjacency matrix with ``weight`` on every edge."""
        A = np.zeros((self.nmode, self.nmode))
        for a, b in self.edges:
            A[a, b] = self.weight
            A[b, a] = self.weight
        return A

    def squeezing_vector(self) -> np.ndarray:
        """Per-mode squeezing strengths, shape ``(nmode,)``."""
        return np.asarray(self.squeezing, dtype=float)


def chain(
    n: int,
    *,
    squeezing: float | tuple[float, ...] = 1.0,
    weight: float = 1.0,
) -> ClusterGraph:
    """1D cluster (linear chain) on ``n`` modes."""
    if n < 1:
        raise ValueError(f"n must be >= 1, got {n}")
    return ClusterGraph(
        nmode=n,
        edges=tuple((i, i + 1) for i in range(n - 1)),
        squeezing=squeezing,
        weight=weight,
    )


def square(
    nx: int,
    ny: int,
    *,
    squeezing: float | tuple[float, ...] = 1.0,
    weight: float = 1.0,
) -> ClusterGraph:
    """2D square lattice ``nx`` by ``ny`` (open boundary conditions)."""
    if nx < 1 or ny < 1:
        raise ValueError(f"nx, ny must be >= 1, got ({nx}, {ny})")
    edges: list[tuple[int, int]] = []
    for row in range(ny):
        for col in range(nx):
            node = row * nx + col
            if col + 1 < nx:
                edges.append((node, node + 1))
            if row + 1 < ny:
                edges.append((node, node + nx))
    return ClusterGraph(nmode=nx * ny, edges=tuple(edges), squeezing=squeezing, weight=weight)
