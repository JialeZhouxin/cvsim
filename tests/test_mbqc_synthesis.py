"""Synthesis of an arbitrary single-mode Gaussian unitary from cluster cells (v1.5).

Independent anchors:

* the **gate model** (``cvsim.gaussian``: ``phase`` / ``squeeze`` / ``displace``)
  is a different code path from the measurement-based plan, and targets are built
  from *known* KAK factors — nothing here re-derives the plan's formula;
* for a coherent input the conditional output covariance is **deterministic**
  (outcome-independent), so the ``e^{-2r}`` convergence assertion has no shot
  noise;
* mean comparisons use a fixed tolerance that sits between the measured residual
  (1e-3 .. 4e-3) and the effect of a wrong rotation (0.8 .. 2.7) — so the check is
  demonstrably non-vacuous;
* the pure-squeezer case has the closed-form covariance ``diag(e^{-2lam}, e^{2lam})/2``.
"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.gaussian.circuit import GaussianCircuit
from cvsim.gaussian.state import GaussianState
from cvsim.mbqc import SynthesisPlan, kak_decompose, synthesize_gate

ALPHA = 0.7 + 0.4j
BETA = 0.25 - 0.6j
SHOTS = 1200
R_RESOURCE = 5.0
# The output mode is never measured: ``run()`` returns the *conditional* state, so
# each shot's ``rbar`` is a conditional mean and the residual scatter comes from
# the feedforward term that finite squeezing leaves uncancelled (it decays like
# e^{-2r}).  Measured |dev| at r=5 is 1e-3 .. 4e-3, while a wrong rotation angle
# moves the mean by 0.8 .. 2.7 — the tolerance sits between those two scales.
MEAN_TOL = 0.05
WRONG_MEAN_MIN = 0.3


# -- test-local linear algebra (kept independent of the implementation) -------


def _r(theta: float) -> np.ndarray:
    return np.array([[np.cos(theta), -np.sin(theta)], [np.sin(theta), np.cos(theta)]])


def _s(lam: float) -> np.ndarray:
    return np.diag([np.exp(-lam), np.exp(lam)])


def _target(phi1: float, lam: float, phi2: float) -> np.ndarray:
    return _r(phi1) @ _s(lam) @ _r(phi2)


def _gate_model(
    phi1: float, lam: float, phi2: float, *, alpha: complex = ALPHA, displacement: complex = 0.0
) -> GaussianCircuit:
    """``D(displacement) R(phi1) S(lam) R(phi2)`` on ``|alpha>`` (gate model)."""
    circuit = GaussianCircuit(1)
    circuit.displace(0, alpha=alpha)
    circuit.phase(0, theta=phi2)
    circuit.squeeze(0, r=lam, phi=0.0)
    circuit.phase(0, theta=phi1)
    if displacement != 0:
        circuit.displace(0, alpha=displacement)
    return circuit


def _conditional_state(plan: SynthesisPlan) -> GaussianState:
    state, _results = plan.run(rng=np.random.default_rng(0))
    assert isinstance(state, GaussianState)
    return state


def _sample_mean(plan: SynthesisPlan, shots: int = SHOTS, seed: int = 17) -> np.ndarray:
    compiled = plan.circuit.compile()
    rng = np.random.default_rng(seed)
    samples = np.array([compiled.run(rng=rng)[0].rbar for _ in range(shots)], dtype=float)
    return np.asarray(samples.mean(axis=0), dtype=float)


def _random_symplectics(count: int, seed: int) -> list[np.ndarray]:
    """Two independent generators: R S R products and shear/squeeze products."""
    rng = np.random.default_rng(seed)
    out: list[np.ndarray] = []
    for _ in range(count):
        if rng.random() < 0.5:
            matrix = (
                _r(rng.uniform(-np.pi, np.pi))
                @ _s(rng.uniform(0.0, 2.5))
                @ _r(rng.uniform(-np.pi, np.pi))
            )
        else:
            matrix = np.eye(2)
            for _ in range(int(rng.integers(1, 4))):
                kind = int(rng.integers(0, 3))
                if kind == 0:
                    matrix = matrix @ np.array([[1.0, rng.uniform(-2, 2)], [0.0, 1.0]])
                elif kind == 1:
                    matrix = matrix @ np.array([[1.0, 0.0], [rng.uniform(-2, 2), 1.0]])
                else:
                    matrix = matrix @ _s(rng.uniform(-1.5, 1.5))
        out.append(matrix)
    return out


# -- F-MBQC-9: KAK decomposition --------------------------------------------


def test_kak_round_trip_on_random_symplectics() -> None:
    worst = 0.0
    for matrix in _random_symplectics(300, 5):
        phi1, lam, phi2 = kak_decompose(matrix)
        assert lam >= 0.0
        worst = max(worst, float(np.abs(_target(phi1, lam, phi2) - matrix).max()))
    assert worst < 1e-10


def test_kak_decompose_is_exact_for_rotations_and_squeezers() -> None:
    phi1, lam, phi2 = kak_decompose(_r(0.8))
    assert lam == pytest.approx(0.0, abs=1e-12)
    assert np.abs(_target(phi1, lam, phi2) - _r(0.8)).max() < 1e-12

    phi1, lam, phi2 = kak_decompose(_s(1.3))
    assert lam == pytest.approx(1.3, abs=1e-12)
    assert np.abs(_target(phi1, lam, phi2) - _s(1.3)).max() < 1e-12


def test_kak_decompose_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="not symplectic"):
        kak_decompose(1.5 * np.eye(2))
    with pytest.raises(ValueError, match="2x2"):
        kak_decompose(np.eye(3))


# -- F-MBQC-10: cross-paradigm gate check -----------------------------------


@pytest.mark.parametrize(
    "factors",
    [(0.4, 0.7, -1.1), (-0.9, 0.0, 0.35), (2.1, 1.4, 2.9), (0.0, 1.0, 0.0)],
)
def test_synthesized_mean_matches_the_gate_model(
    factors: tuple[float, float, float],
) -> None:
    phi1, lam, phi2 = factors
    plan = synthesize_gate(
        _target(phi1, lam, phi2), alpha=ALPHA, displacement=BETA, r=R_RESOURCE
    )
    expected = np.asarray(_gate_model(phi1, lam, phi2, displacement=BETA).run().rbar, dtype=float)
    mean = _sample_mean(plan)
    assert np.abs(mean - expected).max() < MEAN_TOL


def test_mean_check_is_not_vacuous() -> None:
    """A wrong rotation must be far outside the tolerance (measured: 1.2 .. 2.7)."""
    phi1, lam, phi2 = 0.4, 0.7, -1.1
    plan = synthesize_gate(_target(phi1, lam, phi2), alpha=ALPHA, r=R_RESOURCE)
    mean = _sample_mean(plan)
    wrong = np.asarray(_gate_model(phi1, lam, phi2 + 1.0).run().rbar, dtype=float)
    assert np.abs(mean - wrong).max() > WRONG_MEAN_MIN


def test_mean_map_is_exact_at_any_resource_squeezing() -> None:
    """Finite squeezing degrades the covariance, not the mean map."""
    phi1, lam, phi2 = 0.9, 0.8, -0.4
    for r in (1.0, 4.0):
        plan = synthesize_gate(_target(phi1, lam, phi2), alpha=ALPHA, r=r)
        expected = np.asarray(_gate_model(phi1, lam, phi2).run().rbar, dtype=float)
        assert np.abs(_sample_mean(plan) - expected).max() < MEAN_TOL


# -- F-MBQC-11: finite-squeezing covariance ---------------------------------


def test_conditional_covariance_converges_as_exp_minus_2r() -> None:
    phi1, lam, phi2 = -0.5, 1.0, 0.8
    matrix = _target(phi1, lam, phi2)
    ideal = 0.5 * matrix @ matrix.T
    small = np.asarray(_conditional_state(synthesize_gate(matrix, alpha=ALPHA, r=2.0)).V)
    large = np.asarray(_conditional_state(synthesize_gate(matrix, alpha=ALPHA, r=6.0)).V)
    dev_small = float(np.abs(small - ideal).max())
    dev_large = float(np.abs(large - ideal).max())
    assert dev_small > 20.0 * dev_large  # theory: e^{2 * (6 - 2)} = 2981
    assert dev_large < 1e-3


def test_synthesized_squeezing_covariance_is_the_closed_form() -> None:
    """A pure squeezer S(lam) gives ``V = diag(e^{-2lam}, e^{2lam}) / 2`` exactly."""
    lam = 1.0
    state = _conditional_state(synthesize_gate(_s(lam), alpha=ALPHA, r=6.0))
    expected = 0.5 * np.diag([np.exp(-2 * lam), np.exp(2 * lam)])
    assert np.abs(np.asarray(state.V) - expected).max() < 1e-3
    evals = np.linalg.eigvalsh(np.asarray(state.V))
    assert np.log(evals[1] / evals[0]) == pytest.approx(4.0 * lam, abs=0.01)


# -- F-MBQC-12: plan structure and honest boundaries ------------------------


def test_plan_is_a_three_cell_chain() -> None:
    plan = synthesize_gate(_target(0.3, 0.5, -0.7))
    assert plan.nmode == 7
    assert [cell.index for cell in plan.cells] == [0, 1, 2]
    assert plan.cells[0].input_mode == 0
    for previous, following in zip(plan.cells[:-1], plan.cells[1:], strict=True):
        assert following.input_mode == previous.output_mode
    modes = [0] + [cell.ancilla_mode for cell in plan.cells]
    modes += [cell.output_mode for cell in plan.cells]
    assert sorted(modes) == list(range(7))
    assert all(cell.weight > 0.0 for cell in plan.cells)
    assert plan.cells[0].weight == 1.0 and plan.cells[2].weight == 1.0
    assert plan.cells[1].weight == pytest.approx(float(np.exp(-plan.lam)))
    assert np.abs(plan.ideal_symplectic() - plan.symplectic).max() < 1e-10
    # Cell.symplectic is public API; the per-cell formula must compose back to
    # the plan's target (independent anchor: the target itself).
    composed = np.eye(2)
    for cell in plan.cells:
        composed = cell.symplectic() @ composed
    assert np.abs(composed - plan.ideal_symplectic()).max() < 1e-12


def test_plan_rejects_bad_arguments() -> None:
    with pytest.raises(ValueError, match="not symplectic"):
        synthesize_gate(2.0 * np.eye(2))
    with pytest.raises(ValueError, match="must be positive"):
        synthesize_gate(_s(0.5), r=0.0)


def test_complex_feedforward_gains_do_not_round_trip_through_ir() -> None:
    """Honest boundary: ``circuit_v1`` IR ``$ref gain`` must be a real number.

    The gains of a weight-``w`` cell are complex whenever ``w * sin(2 phi) != 0``,
    so a synthesized plan serializes but cannot be read back.
    """
    plan = synthesize_gate(_target(0.3, 0.5, -0.7))
    with pytest.raises(ValueError, match="gain must be a number"):
        GaussianCircuit.from_ir(plan.circuit.to_ir())
