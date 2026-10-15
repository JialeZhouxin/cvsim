"""Complex feedforward gain: p-quadrature correction (F-MBQC-4, AC4).

``ParamRef.gain`` is typed ``float | complex`` so that ``gain=1j`` expresses a
**p** correction (it was annotated ``float``, rejecting the value for type
checkers even though a displacement accepts it at run time).

The prior outcome is made deterministic (threshold on a bright coherent state
-> click = 1), so the expected displacement is exact: ``√2 * gain``.
"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.circuit_common import ParamRef
from cvsim.gaussian.circuit import GaussianCircuit


def _feedforward(gain: complex) -> GaussianCircuit:
    c = GaussianCircuit(2)
    c.displace(0, alpha=5.0)
    c.measure_threshold(0, name="click")  # deterministic 1
    c.displace(1, alpha=ParamRef("click", gain=gain))
    return c


def test_complex_gain_displaces_the_p_quadrature() -> None:
    """gain = 1j must move p, and must not be truncated to its real part."""
    state, _ = _feedforward(1j).run(rng=np.random.default_rng(0))
    assert state.rbar[1] == pytest.approx(0.0, abs=1e-12)  # x of mode 1
    assert state.rbar[3] == pytest.approx(np.sqrt(2), rel=1e-12)  # p of mode 1


def test_real_gain_displaces_the_x_quadrature() -> None:
    """Contrast: the same op with a real gain moves x instead (non-vacuity)."""
    state, _ = _feedforward(1.0).run(rng=np.random.default_rng(0))
    assert state.rbar[1] == pytest.approx(np.sqrt(2), rel=1e-12)
    assert state.rbar[3] == pytest.approx(0.0, abs=1e-12)


def test_feedforward_scales_with_the_outcome() -> None:
    """gain 0.5 and 2.0 land at 0.5x and 2x —the outcome really multiplies."""
    a, _ = _feedforward(0.5).run(rng=np.random.default_rng(0))
    b, _ = _feedforward(2.0).run(rng=np.random.default_rng(0))
    assert a.rbar[1] == pytest.approx(0.5 * np.sqrt(2), rel=1e-12)
    assert b.rbar[1] == pytest.approx(2.0 * np.sqrt(2), rel=1e-12)
