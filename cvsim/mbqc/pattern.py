"""Measurement patterns — the *program* of a measurement-based computation.

A pattern declares, in program order, the homodyne measurements to perform on
the resource and the outcome-driven displacements to apply.  It compiles to a
plain :class:`~cvsim.gaussian.circuit.GaussianCircuit`, so execution reuses the
one existing executor (ADR-0002 decision 1) — there is no second engine here.

Resource + pattern::

    from cvsim.mbqc import MeasurementPattern, chain

    p = MeasurementPattern(chain(3, squeezing=2.0))
    p.measure(0, phi=0.0, name="m0")
    p.measure(1, phi=ParamRef("m0", gain=1.0), name="m1")   # adaptive basis
    p.feedforward(2, source="m1", gain=-1.0)
    state, results = p.run(rng=np.random.default_rng(0))
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from cvsim.circuit_common import ParamRef
from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.gaussian.state import GaussianState
from cvsim.mbqc.cluster import append_prep
from cvsim.mbqc.graph import ClusterGraph

__all__ = ["Feedforward", "Measure", "MeasurementPattern"]


@dataclass(frozen=True)
class Measure:
    """One homodyne measurement: mode ``node`` in basis angle ``phi``."""

    node: int
    phi: float | ParamRef = 0.0
    name: str = ""


@dataclass(frozen=True)
class Feedforward:
    """One outcome-driven displacement of ``node`` by ``gain * outcome``."""

    node: int
    source: str
    gain: float | complex = 1.0


class MeasurementPattern:
    """An ordered measurement program on a resource circuit or cluster graph.

    ``resource`` may be a :class:`~cvsim.mbqc.graph.ClusterGraph` (prepared for
    you) or an already-prepared :class:`GaussianCircuit` (any resource you can
    build with the normal gate API).
    """

    def __init__(self, resource: GaussianCircuit | ClusterGraph) -> None:
        if isinstance(resource, ClusterGraph):
            circuit = GaussianCircuit(resource.nmode)
            append_prep(circuit, resource)
        elif isinstance(resource, GaussianCircuit):
            circuit = resource
        else:
            raise TypeError(
                "resource must be a ClusterGraph or a GaussianCircuit, "
                f"got {type(resource).__name__}"
            )
        self._circuit = circuit
        self._ops: list[Measure | Feedforward] = []
        self._names: set[str] = set()

    def _check_node(self, node: int) -> None:
        """Reject an index that would silently wrap (``-1`` is the last mode)."""
        if not 0 <= node < self._circuit.nmode:
            raise IndexError(f"mode {node} out of range for nmode={self._circuit.nmode}")

    # -- declaration -----------------------------------------------------

    def measure(
        self,
        node: int,
        *,
        phi: float | ParamRef = 0.0,
        name: str | None = None,
    ) -> MeasurementPattern:
        """Append a homodyne measurement of ``node`` (default name ``m<node>``)."""
        self._check_node(node)
        if name is None:
            name = f"m{node}"
        if name in self._names:
            raise ValueError(f"measurement name {name!r} is already used in this pattern")
        self._names.add(name)
        self._circuit.measure_homodyne(node, phi=phi, name=name)
        self._ops.append(Measure(node, phi, name))
        return self

    def feedforward(
        self,
        node: int,
        *,
        source: str,
        gain: float | complex = 1.0,
    ) -> MeasurementPattern:
        """Append ``displace(node, ParamRef(source, gain))``."""
        self._check_node(node)
        self._circuit.displace(node, alpha=ParamRef(source, gain=gain))
        self._ops.append(Feedforward(node, source, gain))
        return self

    # -- introspection / execution ---------------------------------------

    @property
    def nmode(self) -> int:
        return self._circuit.nmode

    @property
    def ops(self) -> tuple[Measure | Feedforward, ...]:
        """The declared ops, in program order."""
        return tuple(self._ops)

    def to_circuit(self) -> GaussianCircuit:
        """The compiled circuit (same object; ops are appended as declared)."""
        return self._circuit

    def run(
        self, *, rng: np.random.Generator | None = None
    ) -> GaussianState | tuple[GaussianState, dict[str, float]]:
        """Run the compiled circuit (see :meth:`GaussianCircuit.run`)."""
        return self._circuit.run(rng=rng)
