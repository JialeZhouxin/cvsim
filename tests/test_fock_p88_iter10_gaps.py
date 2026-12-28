"""P8.8 iter10 gap tests for cvsim.fock.gates kerr/apply_unitary and error bounds."""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.fock.density import FockDensity
from cvsim.fock.gates import apply_unitary, beamsplitter, cx, kerr, two_mode_squeeze
from cvsim.fock.state import FockState


def test_fock_kerr_and_apply_unitary_density_and_2mode() -> None:
    # Kerr on FockDensity matches pure-state phase evolution |n> -> exp(i*chi*n^2)|n>.
    chi = 0.25
    psi = FockState.coherent(cutoff=5, alpha=0.4)
    rho = FockDensity.from_pure(psi)
    rho_out = kerr(rho, chi)
    psi_out = kerr(psi, chi)
    assert np.allclose(rho_out.rho, np.outer(psi_out.amps, psi_out.amps.conj()), atol=1e-12)
    with pytest.raises(IndexError):
        kerr(rho, chi, mode=1)

    # apply_unitary on FockDensity (1-mode + bad shape) and FockState (1-mode & 2-mode).
    n = np.arange(4)
    u1 = np.diag(np.exp(1j * 0.3 * n))
    rho4 = FockDensity.from_pure(FockState.vacuum(cutoff=4))
    assert np.allclose(apply_unitary(rho4, u1).rho, rho4.rho, atol=1e-12)
    with pytest.raises(ValueError, match="FockDensity U"):
        apply_unitary(rho4, np.eye(2))

    s1 = FockState.fock(1, cutoff=4)
    assert np.allclose(apply_unitary(s1, u1).amps, np.exp(1j * 0.3) * s1.amps, atol=1e-12)
    with pytest.raises(ValueError, match="1-mode"):
        apply_unitary(s1, np.eye(2))

    s2 = FockState.vacuum(cutoff=3, nmode=2)
    u_full = np.eye(9, dtype=complex)
    assert np.allclose(apply_unitary(s2, u_full).amps, s2.amps, atol=1e-12)
    with pytest.raises(ValueError, match="full-space"):
        apply_unitary(s2, np.eye(3))
    with pytest.raises(ValueError, match="single mode"):
        apply_unitary(s2, np.eye(3), modes=[0, 1])
    with pytest.raises(IndexError):
        apply_unitary(s2, np.eye(3), modes=[2])
    with pytest.raises(ValueError, match="single-mode"):
        apply_unitary(s2, np.eye(2), modes=[0])
    u3 = np.diag([1.0, 1j, -1.0])
    assert apply_unitary(s2, u3, modes=[0]).nmode == 2
    assert apply_unitary(s2, u3, modes=[1]).nmode == 2

    # 2-mode gates reject invalid mode arguments cleanly.
    for fn in (
        lambda: beamsplitter(s2, 0.3, 0.0, mode1=0, mode2=0),
        lambda: beamsplitter(s1, 0.3, 0.0, mode1=0, mode2=1),
        lambda: two_mode_squeeze(s1, 0.2, mode1=0, mode2=1),
        lambda: two_mode_squeeze(s2, 0.2, mode1=0, mode2=0),
        lambda: cx(s1, 0.2, mode1=0, mode2=1),
        lambda: cx(s2, 0.2, mode1=0, mode2=0),
    ):
        with pytest.raises((ValueError, IndexError)):
            fn()
