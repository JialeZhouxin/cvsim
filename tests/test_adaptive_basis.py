"""Adaptive homodyne measurement bases (F-MBQC-3, AC3).

A measurement basis may be written as a prior outcome:
``measure_homodyne(m, phi=ParamRef("earlier"))``.  Before this fix the three
executors resolved ``ParamRef`` only in their gate branch, so an adaptive basis
raised ``KeyError: 'phi'``.

Anchors are independent physics, not a restatement of the implementation: a
homodyne mean is ``x̄ cos φ + p̄ sin φ`` with ``(x̄, p̄) = √2 (Re α, Im α)``
(``docs/vision-gaussian-simulator.md`` §2).  Prior outcomes are made
*deterministic* so the resolved angle is known exactly:

* threshold on a bright coherent state -> click = 1 (P(miss) = e^{-25})
* PNR on |1>                           -> n = 1
* PNR on |2>                           -> n = 2 (AC3 non-vacuity: gain * outcome)
"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.bosonic.circuit import BosonicCircuit
from cvsim.circuit_common import ParamRef
from cvsim.fock.circuit import FockCircuit
from cvsim.gaussian.circuit import GaussianCircuit

SHOTS = 2000
SEED = 20261015


def _sample_means(circuit, name: str, shots: int = SHOTS, seed: int = SEED):
    """Run a compiled circuit ``shots`` times; return (outcomes, all results)."""
    compiled = circuit.compile()
    rng = np.random.default_rng(seed)
    runs = [compiled.run(rng=rng)[1] for _ in range(shots)]
    return np.array([r[name] for r in runs]), runs


def _adaptive_gaussian(gain: float) -> GaussianCircuit:
    """Deterministic click=1 drives the basis of the probe mode.

    Resolved angle is exactly ``gain * 1``; the probe is displaced by a real
    ``alpha = 3``, so the mean is ``√2·3·cos(gain)``.
    """
    c = GaussianCircuit(2)
    c.displace(0, alpha=5.0)  # |alpha|^2 = 25 -> threshold always clicks
    c.measure_threshold(0, name="click")
    c.displace(1, alpha=3.0)
    c.measure_homodyne(1, phi=ParamRef("click", gain=gain), name="m1")
    return c


@pytest.mark.parametrize("gain", [0.0, 1.0, np.pi / 2, np.pi])
def test_adaptive_basis_uses_the_resolved_angle(gain: float) -> None:
    """The resolved value ``gain * outcome`` is what the basis actually uses.

    The four angles give means 4.24 / 2.29 / 0.00 / -4.24 — distinct by > 2,
    so the assertion cannot pass for a stale, zero, or truncated angle.
    """
    outcomes, runs = _sample_means(_adaptive_gaussian(gain), "m1")
    assert all(r["click"] == 1 for r in runs), "prior outcome must be deterministic"
    want = np.sqrt(2) * 3.0 * np.cos(gain)
    assert outcomes.mean() == pytest.approx(want, abs=0.06)


def test_adaptive_basis_fock_backend() -> None:
    """Same fix in the Fock executor: PNR on |1> gives n = 1 deterministically."""
    c = FockCircuit(2, cutoff=20, initial=[1, 0])
    c.measure_pnr(0, name="n0")
    c.displace(1, alpha=1.0)
    c.measure_homodyne(1, phi=ParamRef("n0", gain=1.0), name="m1")
    outcomes, runs = _sample_means(c, "m1", shots=1500)
    assert all(r["n0"] == 1 for r in runs)
    assert outcomes.mean() == pytest.approx(np.sqrt(2) * np.cos(1.0), abs=0.08)


def test_adaptive_basis_bosonic_backend() -> None:
    """Same fix in the Bosonic executor (sign-exposing angle pi)."""
    c = BosonicCircuit(2)
    c.displace(0, alpha=5.0)
    c.measure_threshold(0, name="click")
    c.displace(1, alpha=1.0)
    c.measure_homodyne(1, phi=ParamRef("click", gain=np.pi), name="m1")
    outcomes, runs = _sample_means(c, "m1", shots=1500)
    assert all(r["click"] == 1 for r in runs)
    assert outcomes.mean() == pytest.approx(-np.sqrt(2), abs=0.08)


def test_adaptive_basis_unknown_source_is_rejected() -> None:
    c = GaussianCircuit(1)
    c.measure_homodyne(0, phi=ParamRef("nope", gain=1.0), name="m")
    with pytest.raises(ValueError, match="has not been measured yet"):
        c.run(rng=np.random.default_rng(0))


def test_complex_basis_angle_is_rejected() -> None:
    """A complex gain on an angle is a user error, not a truncated angle."""
    c = GaussianCircuit(1)
    c.displace(0, alpha=5.0)
    c.measure_threshold(0, name="click")
    c.measure_homodyne(0, phi=ParamRef("click", gain=1j), name="m")
    with pytest.raises(ValueError, match="must be real"):
        c.run(rng=np.random.default_rng(0))


def test_adaptive_basis_resolves_gain_times_outcome() -> None:
    """AC3 non-vacuity: the prior outcome must *multiply* the gain.

    PNR on |2> gives n = 2 deterministically, so ``gain=0.5`` resolves to the
    angle 1.0 (not 0.5).  The imaginary mean makes the homodyne signal
    ``sqrt(2) sin(phi)``, which is odd in phi — so a dropped sign is visible too.
    """
    def outcomes(gain: float) -> np.ndarray:
        c = FockCircuit(2, cutoff=20, initial=[2, 0])
        c.measure_pnr(0, name="n0")
        c.displace(1, alpha=1j)
        c.measure_homodyne(1, phi=ParamRef("n0", gain=gain), name="m1")
        samples, runs = _sample_means(c, "m1", shots=1500)
        assert all(r["n0"] == 2 for r in runs), "prior outcome must be deterministic"
        return samples

    want = np.sqrt(2) * np.sin(1.0)
    assert outcomes(0.5).mean() == pytest.approx(want, abs=0.08)
    assert outcomes(-0.5).mean() == pytest.approx(-want, abs=0.08)
