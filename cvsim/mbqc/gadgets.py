"""Verified MBQC gadgets — ready-made measurement patterns.

Each gadget is a :class:`~cvsim.mbqc.pattern.MeasurementPattern` on a finite
squeezed resource.  Physics, anchors and honest finite-squeezing behaviour:
``docs/vision-mbqc-simulator.md`` §4.2 (teleportation) and §4.3 (gate
teleportation).

Conventions: the sum port is the input mode ``0``, the difference port is mode
``1``, the output is mode ``2``; a beam splitter gives ``x_0' = (x_0+x_1)/√2``,
``x_1' = (x_1-x_0)/√2``, which fixes the sign of the x feedforward gain to -1.
"""

from __future__ import annotations

import numpy as np

from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.mbqc.pattern import MeasurementPattern

__all__ = ["gate_teleportation", "teleportation"]

_BS_THETA = np.pi / 4


def _entangled_input(alpha: complex, r: float) -> GaussianCircuit:
    """Input coherent state on mode 0 + TMSV(r) on modes 1,2, then the 50:50 BS."""
    circuit = GaussianCircuit(3)
    circuit.displace(0, alpha=alpha)
    circuit.two_mode_squeeze(1, 2, r=r)
    circuit.beamsplitter(0, 1, theta=_BS_THETA)
    return circuit


def teleportation(alpha: complex = 0.0, *, r: float = 1.0) -> MeasurementPattern:
    """Teleport the coherent state ``|alpha>`` through a TMSV of squeezing ``r``.

    Both bases are fixed (``x`` on the difference port, ``p`` on the sum port).
    The output is the single remaining mode, and ``run()`` also returns the
    outcomes under ``"mx"`` / ``"mp"``.

    Finite squeezing is honest: the output *covariance* is the input's, and the
    error is a random displacement with ``E|d alpha|^2 = e^{-2r}``, giving
    ``<F> = 1/(1+e^{-2r})`` (Braunstein & Kimble 1998).
    """
    pattern = MeasurementPattern(_entangled_input(alpha, r))
    pattern.measure(1, phi=0.0, name="mx")
    pattern.measure(0, phi=np.pi / 2, name="mp")
    pattern.feedforward(2, source="mx", gain=-1.0)
    pattern.feedforward(2, source="mp", gain=1j)
    return pattern


def gate_teleportation(
    alpha: complex = 0.0,
    *,
    phi: float = 0.0,
    r: float = 1.0,
) -> MeasurementPattern:
    """Teleport ``|alpha>`` **and** rotate it: the pattern implements ``R(-2*phi)``.

    Both homodyne bases are rotated by ``phi`` and the feedforward gains become
    ``-cos(phi) + i sin(phi)`` (difference port) and ``sin(phi) + i cos(phi)``
    (sum port).  In the ``r -> inf`` limit the mean maps as::

        x' =  cos(2 phi) x + sin(2 phi) p
        p' = -sin(2 phi) x + cos(2 phi) p

    i.e. the gate-model equivalent is ``phase(-2 phi)``.  At ``phi = 0`` this is
    exactly :func:`teleportation`.  For finite ``r`` the output covariance is the
    Schur complement of the joint state (state-dependent, not a fixed channel);
    see ``docs/vision-mbqc-simulator.md`` §4.3.
    """
    pattern = MeasurementPattern(_entangled_input(alpha, r))
    pattern.measure(1, phi=phi, name="m1")
    pattern.measure(0, phi=phi + np.pi / 2, name="m2")
    pattern.feedforward(2, source="m1", gain=-np.cos(phi) + 1j * np.sin(phi))
    pattern.feedforward(2, source="m2", gain=np.sin(phi) + 1j * np.cos(phi))
    return pattern
