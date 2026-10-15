"""Measurement-based CV computation: cluster states + measurement patterns.

Paradigm docs: ``docs/vision-mbqc-simulator.md`` (physics, boundaries) and
``docs/vision-gaussian-simulator.md`` (frozen conventions this layer inherits).
"""

from cvsim.mbqc.cluster import append_prep, nullifier_variances, nullifiers, prepare
from cvsim.mbqc.gadgets import gate_teleportation, teleportation
from cvsim.mbqc.graph import ClusterGraph, chain, square
from cvsim.mbqc.pattern import Feedforward, Measure, MeasurementPattern

__all__ = [
    "ClusterGraph",
    "Feedforward",
    "Measure",
    "MeasurementPattern",
    "append_prep",
    "chain",
    "gate_teleportation",
    "nullifier_variances",
    "nullifiers",
    "prepare",
    "square",
    "teleportation",
]
