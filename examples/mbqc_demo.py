"""MBQC demo: user-defined cluster state + teleportation gadgets.

Runnable evidence for the measurement-based paradigm layer
(``docs/vision-mbqc-simulator.md``).  Five checks, all against independent
physics — nothing here restates a library formula as its own expected value:

1. **Nullifier self-check** on a user-defined graph (not a preset lattice):
   ``Var(p_a - sum_b A_ab x_b)`` must equal ``e^{-2 r_a}/2`` for every node.
2. **Teleportation**: ``E|d alpha|^2 = e^{-2r}`` and ``<F> = 1/(1+e^{-2r})``
   (Braunstein & Kimble, PRL 80, 869 (1998)).
3. **Gate teleportation**: at r = 6 the gadget reproduces the gate model's
   ``phase(-2 phi)`` to < 1e-3 (cross-paradigm check).
4. **Gate synthesis (v1.5)**: ``synthesize_gate`` turns any single-mode Gaussian
   unitary into three cluster cells; its mean map matches the gate-model circuit,
   and its conditional covariance converges to ``0.5 M M^T`` like ``e^{-2r}``.
5. **Adaptive basis**: a probe's homodyne angle is driven by a prior outcome
   (``phi=ParamRef("click", gain=...)``); a bright field fixes the prior outcome
   at 1, so the resolved angle has a checkable effect on the mean.

Exit: exit code 0 means every assert passed.
"""

from __future__ import annotations

# repo-local import: this script is run from the repo root
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cvsim.circuit_common import ParamRef
from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.mbqc import (
    ClusterGraph,
    gate_teleportation,
    nullifier_variances,
    prepare,
    synthesize_gate,
    teleportation,
)


def check_nullifiers() -> None:
    """A hand-made 5-node graph with per-mode squeezing (no preset lattice)."""
    graph = ClusterGraph(
        nmode=5,
        edges=[(0, 2), (2, 4), (1, 2), (3, 4)],  # not a chain, not a square
        squeezing=(0.5, 1.0, 1.5, 2.0, 2.5),
        weight=0.8,
    )
    state = prepare(graph)
    got = nullifier_variances(state, graph)
    want = np.exp(-2 * graph.squeezing_vector()) / 2
    print("nullifier self-check (Var(N_a) vs e^{-2r_a}/2)")
    for node, (g, w) in enumerate(zip(got, want, strict=True)):
        print(f"  node {node}: {g:.12f} vs {w:.12f}")
    assert np.allclose(got, want, rtol=1e-9), f"nullifier mismatch: {got} vs {want}"


def check_teleportation() -> None:
    alpha = 0.7 + 0.4j
    print(f"teleportation of |alpha> with alpha = {alpha}")
    for r in (1.0, 2.0, 3.0):
        pattern = teleportation(alpha, r=r)
        rng = np.random.default_rng(20261015)
        errors, fidelities = [], []
        for _ in range(600):
            state, _ = pattern.run(rng=rng)
            beta = complex(state.rbar[0], state.rbar[1]) / np.sqrt(2)
            err = abs(beta - alpha) ** 2
            errors.append(err)
            fidelities.append(np.exp(-err))
        print(
            f"  r={r}: E|da|^2={np.mean(errors):.5f} (e^-2r={np.exp(-2 * r):.5f}), "
            f"<F>={np.mean(fidelities):.4f} (1/(1+e^-2r)={1 / (1 + np.exp(-2 * r)):.4f})"
        )
        assert abs(np.mean(errors) - np.exp(-2 * r)) < 0.15 * np.exp(-2 * r)
        assert abs(np.mean(fidelities) - 1 / (1 + np.exp(-2 * r))) < 0.02


def check_gate_teleportation() -> None:
    alpha = 0.7 + 0.4j
    phi = 0.35
    pattern = gate_teleportation(alpha, phi=phi, r=6.0)
    rng = np.random.default_rng(20261015)
    means = np.mean([pattern.run(rng=rng)[0].rbar for _ in range(400)], axis=0)

    ideal_circuit = GaussianCircuit(1)
    ideal_circuit.displace(0, alpha=alpha)
    ideal_circuit.phase(0, theta=-2 * phi)  # the gate-model equivalent
    ideal = ideal_circuit.run().rbar
    print(f"gate teleportation at phi={phi}, r=6 (gadget vs gate model)")
    print(f"  mean = {means} vs {ideal}, |diff|max = {np.abs(means - ideal).max():.2e}")
    assert np.abs(means - ideal).max() < 1e-3


def check_gate_synthesis() -> None:
    """Any single-mode Gaussian unitary, built from three cluster cells."""
    alpha = 0.7 + 0.4j
    phi1, lam, phi2 = 0.4, 0.7, -1.1
    rot = lambda t: np.array(  # noqa: E731 - tiny local helper for readability
        [[np.cos(t), -np.sin(t)], [np.sin(t), np.cos(t)]]
    )
    target = rot(phi1) @ np.diag([np.exp(-lam), np.exp(lam)]) @ rot(phi2)

    plan = synthesize_gate(target, alpha=alpha, r=5.0)
    print(f"synthesis: {len(plan.cells)} cells, {plan.nmode} modes, "
          f"KAK lam = {plan.lam:.4f} (target {lam})")
    compiled = plan.circuit.compile()
    rng = np.random.default_rng(20261015)
    means = np.mean([compiled.run(rng=rng)[0].rbar for _ in range(800)], axis=0)

    ideal_circuit = GaussianCircuit(1)
    ideal_circuit.displace(0, alpha=alpha)
    ideal_circuit.phase(0, theta=phi2)
    ideal_circuit.squeeze(0, r=lam, phi=0.0)
    ideal_circuit.phase(0, theta=phi1)
    ideal = ideal_circuit.run().rbar
    print(f"  mean = {means} vs gate model {ideal}, "
          f"|diff|max = {np.abs(means - ideal).max():.2e}")
    assert np.abs(means - ideal).max() < 0.05

    # finite squeezing: the conditional covariance approaches 0.5 M M^T like e^{-2r}
    deviations = []
    for r in (2.0, 6.0):
        state = synthesize_gate(target, alpha=alpha, r=r).run(rng=np.random.default_rng(0))[0]
        deviations.append(np.abs(state.V - 0.5 * target @ target.T).max())
    print(f"  covariance deviation: r=2 -> {deviations[0]:.3e}, r=6 -> {deviations[1]:.3e}")
    assert deviations[0] > 20 * deviations[1]


def check_adaptive_basis() -> None:
    """A basis angle driven by a prior outcome (the core adaptive-basis path).

    The bright field makes the threshold outcome deterministic (``click = 1``),
    so the resolved angle is exactly ``gain * 1`` and the homodyne mean is
    ``sqrt(2) * 3 * cos(gain)`` — observable, not a tautology.
    """
    gain = np.pi / 3
    circuit = GaussianCircuit(2)
    circuit.displace(0, alpha=5.0)  # |alpha|^2 = 25 -> threshold always clicks
    circuit.measure_threshold(0, name="click")
    circuit.displace(1, alpha=3.0)  # real mean: the rotated basis is visible
    circuit.measure_homodyne(1, phi=ParamRef("click", gain=gain), name="m1")

    compiled = circuit.compile()
    rng = np.random.default_rng(20261015)
    outcomes = np.array([compiled.run(rng=rng)[1]["m1"] for _ in range(800)])
    want = np.sqrt(2) * 3.0 * np.cos(gain)
    print(f"adaptive basis: gain={gain:.3f}, <x>={outcomes.mean():.4f} vs {want:.4f}")
    assert abs(outcomes.mean() - want) < 0.06


if __name__ == "__main__":
    check_nullifiers()
    check_teleportation()
    check_gate_teleportation()
    check_gate_synthesis()
    check_adaptive_basis()
    print("MBQC demo: all checks passed")
