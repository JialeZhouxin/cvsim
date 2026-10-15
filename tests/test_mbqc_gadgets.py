"""Teleportation and gate-teleportation gadgets (AC6 / AC7).

Independent anchors:

* ``E|d alpha|^2 = e^{-2r}`` and ``<F> = 1/(1+e^{-2r})`` — Braunstein & Kimble,
  *Teleportation of continuous quantum variables*, PRL 80, 869 (1998).
* the ``r -> inf`` limit of the rotated gadget is the **gate-model** rotation
  ``phase(-2*phi)``, computed with the existing simulator (cross-paradigm check).
* for a coherent input the conditional output covariance is exactly ``I/2`` at
  *every* ``r`` — so that assertion is exact, not statistical.
"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.mbqc import MeasurementPattern, gate_teleportation, teleportation
from cvsim.symplectic import S_phase

ALPHA = 0.7 + 0.4j
PHI = 0.35


def _beta(state) -> complex:
    """Coherent amplitude of a 1-mode output state."""
    return complex(state.rbar[0], state.rbar[1]) / np.sqrt(2)


def _run_gadget(pattern, shots: int, seed: int):
    """Per-shot output states: (errors |d alpha|^2, fidelities, amplitudes)."""
    rng = np.random.default_rng(seed)
    states = [pattern.run(rng=rng)[0] for _ in range(shots)]
    betas = np.array([_beta(st) for st in states])
    errors = np.abs(betas - ALPHA) ** 2
    return errors, np.exp(-errors), betas, states


def _gate_model_mean(phi: float) -> np.ndarray:
    """The ideal gate-model result: displace then rotate by -2*phi."""
    circuit = GaussianCircuit(1)
    circuit.displace(0, alpha=ALPHA)
    circuit.phase(0, theta=-2 * phi)
    return circuit.run().rbar


# -- F-MBQC-6: teleportation ------------------------------------------------


def test_teleportation_output_covariance_is_the_input_covariance() -> None:
    """A coherent input keeps V = I/2 exactly (the error is a displacement)."""
    state, results = teleportation(ALPHA, r=2.0).run(rng=np.random.default_rng(0))
    assert np.abs(state.V - 0.5 * np.eye(2)).max() < 1e-12
    assert set(results) == {"mx", "mp"}


@pytest.mark.parametrize("r", [1.0, 2.0, 3.0])
def test_teleportation_error_scales_as_exp_minus_2r(r: float) -> None:
    errors, fidelities, betas, _ = _run_gadget(teleportation(ALPHA, r=r), 600, 11)
    assert errors.mean() == pytest.approx(np.exp(-2 * r), rel=0.05)
    # AC6 literal: <F> within 2% of 1/(1+e^-2r). Fixed seed => deterministic value.
    assert fidelities.mean() == pytest.approx(1 / (1 + np.exp(-2 * r)), rel=0.02)
    # the mean survives: only the displacement noise is added
    assert abs(betas.mean() - ALPHA) < 0.15 * np.exp(-r)


def test_teleportation_fidelity_improves_with_squeezing() -> None:
    """Non-vacuity: the resource really drives the quality of the gadget."""
    f_low = _run_gadget(teleportation(ALPHA, r=1.0), 400, 12)[1].mean()
    f_high = _run_gadget(teleportation(ALPHA, r=3.0), 400, 12)[1].mean()
    assert f_low < 0.93 < f_high


# -- F-MBQC-7: gate teleportation -------------------------------------------


def test_gate_teleportation_matches_the_gate_model_at_large_r() -> None:
    """Cross-paradigm: at r = 6 the gadget reproduces ``phase(-2*phi)``.

    The wrong rotation sign is far away, so a sign error cannot pass.
    """
    _, _, _, states = _run_gadget(gate_teleportation(ALPHA, phi=PHI, r=6.0), 400, 21)
    measured = np.mean([st.rbar for st in states], axis=0)
    ideal = _gate_model_mean(PHI)
    wrong_sign = GaussianCircuit(1)
    wrong_sign.displace(0, alpha=ALPHA)
    wrong_sign.phase(0, theta=+2 * PHI)
    wrong = wrong_sign.run().rbar

    assert np.abs(measured - ideal).max() < 1e-3
    assert np.abs(measured - wrong).max() > 0.3  # sign matters


def test_gate_teleportation_converges_monotonically_with_squeezing() -> None:
    """The finite-squeezing error must shrink with r (no self-derived formula).

    AC7 also asks for the *scaling law*: +2 in r should shrink the residual by
    about ``e^2`` (the resource's e^{-2r} noise).
    """
    ideal = _gate_model_mean(PHI)
    residuals = []
    for r in (2.0, 4.0, 6.0):
        _, _, _, states = _run_gadget(gate_teleportation(ALPHA, phi=PHI, r=r), 400, 22)
        residuals.append(np.abs(np.mean([st.rbar for st in states], axis=0) - ideal).max())
    assert residuals[0] > 1e-2
    assert residuals[0] > residuals[1] > residuals[2]
    assert residuals[2] < 1e-3
    for a, b in zip(residuals[:-1], residuals[1:], strict=True):
        assert a / b == pytest.approx(np.e**2, rel=0.5)


def test_gate_teleportation_coherent_input_keeps_the_input_covariance() -> None:
    state, _ = gate_teleportation(ALPHA, phi=PHI, r=2.0).run(rng=np.random.default_rng(0))
    assert np.abs(state.V - 0.5 * np.eye(2)).max() < 1e-12


def test_gate_teleportation_at_phi_zero_is_teleportation() -> None:
    _, _, _, states = _run_gadget(gate_teleportation(ALPHA, phi=0.0, r=6.0), 300, 23)
    measured = np.mean([st.rbar for st in states], axis=0)
    want = np.array([np.sqrt(2) * ALPHA.real, np.sqrt(2) * ALPHA.imag])
    assert np.abs(measured - want).max() < 1e-3


def test_gate_teleportation_is_state_dependent_for_a_squeezed_input() -> None:
    """§4.3 claim: a squeezed input is *not* mapped by ``R V R^T`` at small r.

    Built on a custom (non-cluster) resource — the documented extension point.
    ``V_in`` is read from the prepared input state (displacement does not change
    V), so the ideal map ``R V R^T`` stays an independent formula.
    """
    input_circuit = GaussianCircuit(1)
    input_circuit.squeeze(0, r=1.5, phi=0.3)
    v_in = input_circuit.run().V
    ideal_v = S_phase(1, -2 * PHI) @ v_in @ S_phase(1, -2 * PHI).T

    def squeezed_resource(r: float) -> MeasurementPattern:
        circuit = GaussianCircuit(3)
        circuit.squeeze(0, r=1.5, phi=0.3)
        circuit.displace(0, alpha=0.6 - 0.2j)
        circuit.two_mode_squeeze(1, 2, r=r)
        circuit.beamsplitter(0, 1, theta=np.pi / 4)
        pattern = MeasurementPattern(circuit)
        pattern.measure(1, phi=PHI, name="m1")
        pattern.measure(0, phi=PHI + np.pi / 2, name="m2")
        pattern.feedforward(2, source="m1", gain=-np.cos(PHI) + 1j * np.sin(PHI))
        pattern.feedforward(2, source="m2", gain=np.sin(PHI) + 1j * np.cos(PHI))
        return pattern

    def mean_v(r: float) -> np.ndarray:
        rng = np.random.default_rng(31)
        states = [squeezed_resource(r).run(rng=rng)[0] for _ in range(300)]
        return np.mean([st.V for st in states], axis=0)

    v_small = mean_v(3.0)
    v_large = mean_v(7.0)
    assert np.abs(v_small - ideal_v).max() > 0.02  # not the ideal map yet
    assert np.abs(v_large - ideal_v).max() < 5e-3  # recovered as r -> inf
    assert np.linalg.det(v_small) == pytest.approx(0.25, abs=1e-6)  # pure in, pure out


def test_gate_teleportation_requires_no_measurement_name_collision() -> None:
    pattern = gate_teleportation(ALPHA, phi=PHI, r=2.0)
    assert [op.name for op in pattern.ops if hasattr(op, "name")] == ["m1", "m2"]
    assert pattern.nmode == 3
