"""Synthesis of an arbitrary single-mode Gaussian unitary from cluster cells.

A **cell** (a macronode) is a two-node cluster state — two momentum-squeezed
nodes joined by a CZ edge of weight ``w`` — measured with the standard
teleportation-style two-mode homodyne, with the outcomes fed forward:

    input --BS(pi/4)-- ancilla(w) --CZ-- output
                  \\--> homodyne(phi)          \\--> homodyne(phi + pi/2)

In the ideal (``r -> inf``) limit this cell realizes the single-mode symplectic

    M(w, phi) = R(pi/2) . S(-ln w) . R(-2 phi)

with feedforward gains (see :attr:`Cell.gains`)

    g_ancilla = -sin(phi)/w - i w cos(phi),    g_input = -cos(phi)/w + i w sin(phi)

so the **edge weight is the squeezing knob** and the **measurement angle is the
rotation knob**.  Cross-check of the derivation: the same algebra run on the
two-mode-squeezed resource of :mod:`cvsim.mbqc.gadgets` (``x_2 = x_1``,
``p_2 = -p_1``, ``w = 1``) yields ``-cos(phi) + i sin(phi)`` and
``sin(phi) + i cos(phi)`` — exactly the verified ``gate_teleportation`` gains,
once the ``(x, p)`` response is converted to the ``alpha`` convention (÷ √2).

Any single-mode Gaussian unitary has a Cartan (KAK) decomposition
``U = D(beta) . R(phi1) . S(lam) . R(phi2)``, so **three cells chained** realize
it: rotation cell, squeezing cell, rotation cell.  The exact parameter map is::

    cell 0:  w = 1,        phi = (pi/2 - phi2) / 2     ->  R(phi2)
    cell 1:  w = exp(-lam), phi = 0                    ->  R(pi/2) S(lam)
    cell 2:  w = 1,        phi = (pi - phi1) / 2       ->  R(phi1 - pi/2)

Honest boundaries (``docs/vision-mbqc-simulator.md`` §5):

* the *mean* map of every cell is exactly its ideal symplectic at any ``r`` (the
  gains do not depend on ``r``); finite squeezing only degrades the conditional
  *covariance*, and that deviation vanishes as ``e^{-2r}``;
* each cell is its own two-node cluster; the cells are coupled by the beam
  splitter of the next cell's Bell measurement.  A single pre-prepared ``chain``
  with cross-cell CZ edges (the macronode scheme) is *not* what this module
  builds — see the vision doc for why that is left to a later round;
* Gaussian (CV Clifford) resources only: this synthesizes *Gaussian* unitaries,
  it does not add universality.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from cvsim.circuit_common import ParamRef
from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.gaussian.state import GaussianState

__all__ = ["Cell", "SynthesisPlan", "kak_decompose", "synthesize_gate"]

_BS_THETA = np.pi / 4
_SQUEEZE_PHI = np.pi / 2  # momentum squeezing: Var(p) = e^{-2r}/2
_DET_TOL = 1e-9
_NCELL = 3  # rotation, squeezing, rotation


def _R(theta: float) -> np.ndarray:
    """Quadrature rotation: ``(x, p) -> R(theta) (x, p)`` (same as ``phase``)."""
    return np.array(
        [[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]], dtype=float
    )


def _S(lam: float) -> np.ndarray:
    """Squeezer: ``diag(e^{-lam}, e^{lam})`` (same as ``squeeze(r=lam, phi=0)``)."""
    return np.array([[np.exp(-lam), 0.0], [0.0, np.exp(lam)]], dtype=float)


def kak_decompose(symplectic: np.ndarray) -> tuple[float, float, float]:
    """Split a 2x2 symplectic matrix into ``R(phi1) S(lam) R(phi2)``.

    ``lam >= 0``.  Uses the polar decomposition ``S = P O`` followed by the
    eigen-decomposition of ``P``, which is sign-robust (no eigenvector branch
    hunting).  Raises ``ValueError`` unless ``S`` is real 2x2 with ``det = 1``.
    """
    matrix = np.asarray(symplectic, dtype=float)
    if matrix.shape != (2, 2):
        raise ValueError(f"symplectic must be a 2x2 matrix, got shape {matrix.shape}")
    det = float(np.linalg.det(matrix))
    if abs(det - 1.0) > _DET_TOL:
        raise ValueError(f"matrix is not symplectic: det = {det!r}, expected 1.0")
    evals, q = np.linalg.eigh(matrix @ matrix.T)
    lam = 0.25 * float(np.log(evals[1] / evals[0]))
    if np.linalg.det(q) < 0:  # make the eigenbasis a rotation, not a reflection
        q = q.copy()
        q[:, 1] *= -1.0
    positive = q @ np.diag(np.sqrt(evals)) @ q.T
    rest = q.T @ np.linalg.solve(positive, matrix)
    return (
        float(np.arctan2(q[1, 0], q[0, 0])),
        lam,
        float(np.arctan2(rest[1, 0], rest[0, 0])),
    )


@dataclass(frozen=True)
class Cell:
    """One two-node cluster cell: resource edge weight + measurement basis.

    ``phi`` is the homodyne angle of the *ancilla* node; the input node is
    measured at ``phi + pi/2``.  The ideal symplectic realized by the cell is
    :meth:`symplectic`.
    """

    index: int
    weight: float
    phi: float
    input_mode: int
    ancilla_mode: int
    output_mode: int

    @property
    def gains(self) -> tuple[complex, complex]:
        """Feedforward gains ``(ancilla outcome, input outcome)``."""
        w = self.weight
        phi = self.phi
        return (
            -np.sin(phi) / w - 1j * w * np.cos(phi),
            -np.cos(phi) / w + 1j * w * np.sin(phi),
        )

    def symplectic(self) -> np.ndarray:
        """Ideal (``r -> inf``) symplectic realized by this cell."""
        ideal = _R(np.pi / 2) @ _S(-np.log(self.weight)) @ _R(-2.0 * self.phi)
        return np.asarray(ideal, dtype=float)


@dataclass(frozen=True)
class SynthesisPlan:
    """A measurement-based program realizing one single-mode Gaussian unitary.

    The compiled ``circuit`` prepares the coherent input ``|alpha>`` on mode 0,
    runs the cell sequence, and applies ``D(displacement)`` on the last output
    mode, so the realized unitary is ``D(displacement) R(phi1) S(lam) R(phi2)``.
    """

    symplectic: np.ndarray
    displacement: complex
    alpha: complex
    phi1: float
    lam: float
    phi2: float
    cells: tuple[Cell, ...]
    circuit: GaussianCircuit

    @property
    def nmode(self) -> int:
        return self.circuit.nmode

    def ideal_symplectic(self) -> np.ndarray:
        """``R(phi1) S(lam) R(phi2)`` — the exact mean map of the plan."""
        return np.asarray(_R(self.phi1) @ _S(self.lam) @ _R(self.phi2), dtype=float)

    def run(
        self, *, rng: np.random.Generator | None = None
    ) -> GaussianState | tuple[GaussianState, dict[str, float]]:
        """Execute the compiled circuit (see :meth:`GaussianCircuit.run`)."""
        return self.circuit.run(rng=rng)


def synthesize_gate(
    symplectic: np.ndarray,
    *,
    alpha: complex = 0.0,
    displacement: complex = 0.0,
    r: float = 3.0,
) -> SynthesisPlan:
    """Build the cluster-cell program realizing a single-mode Gaussian unitary.

    ``symplectic`` is the 2x2 symplectic part (see :func:`kak_decompose`);
    ``alpha`` prepares the input coherent state on mode 0 and ``displacement``
    is applied to the output mode, so the realized unitary is
    ``D(displacement) . S_symplectic``.  ``r`` is the squeezing of every
    resource node: the mean map is exact for any ``r > 0``, while the
    conditional covariance converges to the ideal one as ``e^{-2r}``.
    """
    if not r > 0:
        raise ValueError(f"resource squeezing r must be positive, got {r!r}")
    phi1, lam, phi2 = kak_decompose(symplectic)
    params = (
        (1.0, (np.pi / 2.0 - phi2) / 2.0),
        (float(np.exp(-lam)), 0.0),
        (1.0, (np.pi - phi1) / 2.0),
    )

    circuit = GaussianCircuit(1 + 2 * _NCELL)
    circuit.displace(0, alpha=complex(alpha))
    # Resource: one two-node cluster (p-squeezed nodes + CZ edge) per cell,
    # all prepared up front — the cells never share a mode.
    for index, (weight, _phi) in enumerate(params):
        circuit.squeeze(2 * index + 1, r=r, phi=_SQUEEZE_PHI)
        circuit.squeeze(2 * index + 2, r=r, phi=_SQUEEZE_PHI)
        circuit.cz(2 * index + 1, 2 * index + 2, weight=weight)

    # Measurement sequence: Bell measurement per cell, feedforward, then the
    # output of a cell becomes the input of the next cell's beam splitter.
    cells: list[Cell] = []
    source = 0
    for index, (weight, phi) in enumerate(params):
        ancilla, output = 2 * index + 1, 2 * index + 2
        circuit.beamsplitter(source, ancilla, theta=_BS_THETA)
        cell = Cell(
            index=index,
            weight=weight,
            phi=phi,
            input_mode=source,
            ancilla_mode=ancilla,
            output_mode=output,
        )
        name_ancilla, name_input = f"m{index}a", f"m{index}b"
        circuit.measure_homodyne(ancilla, phi=phi, name=name_ancilla)
        circuit.measure_homodyne(source, phi=phi + np.pi / 2.0, name=name_input)
        gain_ancilla, gain_input = cell.gains
        circuit.displace(output, alpha=ParamRef(name_ancilla, gain=gain_ancilla))
        circuit.displace(output, alpha=ParamRef(name_input, gain=gain_input))
        cells.append(cell)
        source = output

    if displacement != 0:
        circuit.displace(source, alpha=complex(displacement))

    return SynthesisPlan(
        symplectic=np.asarray(symplectic, dtype=float),
        displacement=complex(displacement),
        alpha=complex(alpha),
        phi1=phi1,
        lam=lam,
        phi2=phi2,
        cells=tuple(cells),
        circuit=circuit,
    )
