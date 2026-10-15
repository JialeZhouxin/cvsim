"""Measurement-based CV computation: cluster states + measurement patterns.

Paradigm docs: ``docs/vision-mbqc-simulator.md`` (physics, boundaries) and
``docs/vision-gaussian-simulator.md`` (frozen conventions this layer inherits).
"""

from cvsim.mbqc.cluster import append_prep, nullifier_variances, nullifiers, prepare
from cvsim.mbqc.graph import ClusterGraph, chain, square

__all__ = [
    "ClusterGraph",
    "append_prep",
    "chain",
    "nullifier_variances",
    "nullifiers",
    "prepare",
    "square",
]
