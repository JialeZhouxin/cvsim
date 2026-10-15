"""Measurement-based CV computation: cluster states + measurement patterns.

Paradigm docs: ``docs/vision-mbqc-simulator.md`` (physics, boundaries) and
``docs/vision-gaussian-simulator.md`` (frozen conventions this layer inherits).
"""

from cvsim.mbqc.cluster import append_prep, nullifier_variances, nullifiers, prepare
from cvsim.mbqc.gadgets import gate_teleportation, teleportation
from cvsim.mbqc.graph import ClusterGraph, chain, square
from cvsim.mbqc.pattern import Feedforward, Measure, MeasurementPattern
from cvsim.mbqc.synthesis import Cell, SynthesisPlan, kak_decompose, synthesize_gate

__all__ = [
    "Cell",
    "ClusterGraph",
    "Feedforward",
    "Measure",
    "MeasurementPattern",
    "SynthesisPlan",
    "append_prep",
    "chain",
    "gate_teleportation",
    "kak_decompose",
    "nullifier_variances",
    "nullifiers",
    "prepare",
    "square",
    "synthesize_gate",
    "teleportation",
]
