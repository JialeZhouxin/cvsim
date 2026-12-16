"""Optical-gate dispatch: dense reference and local block update.

``apply_optical_gate`` stays as the finite-expansion/reference path and embeds
the library gate into the full joint covariance. ``apply_local_gate`` updates
only the acted modes' rows/columns and the cross blocks ``J×K``/``K×J`` of the
joint covariance, keeping K×K untouched. Both use the same gate conventions
(``cvsim.symplectic``) and the same port order.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from cvsim.gaussian.channels import loss
from cvsim.gaussian.gates import beamsplitter, displace, phase
from cvsim.gaussian.state import GaussianState
from cvsim.symplectic import S_beamsplitter, S_phase, d_displace


def apply_optical_gate(
    state: GaussianState,
    kind: str,
    params: Mapping[str, Any],
    physical: Sequence[int],
) -> GaussianState:
    """Apply one compiled optical gate to the joint Gaussian state.

    Both execution paths call this helper so that parameter order and sign
    conventions stay identical. ``physical`` lists the xxpp mode indices of the
    gate inputs in port order: ``(in0, in1)`` for a beamsplitter and ``(in,)``
    for the single-mode gates.

    Args:
        state: Joint Gaussian state in xxpp order (ħ=1, vacuum V=I/2).
        kind: ``"beamsplitter"``, ``"phase"``, ``"displace"`` or ``"loss"``.
        params: Resolved event parameters: ``theta``/``phi``, ``alpha`` or ``T``.
        physical: Physical mode indices in port order.

    Returns:
        A new Gaussian state in the same xxpp mode ordering.

    Raises:
        ValueError: if ``kind`` is not an optical gate handled here.
        IndexError: if a physical mode index is out of range.
    """

    if kind == "beamsplitter":
        return beamsplitter(
            state,
            physical[0],
            physical[1],
            float(params["theta"]),
            float(params["phi"]),
        )
    if kind == "phase":
        return phase(state, float(params["theta"]), physical[0])
    if kind == "displace":
        return displace(state, complex(params["alpha"]), physical[0])
    if kind == "loss":
        return loss(state, float(params["T"]), physical[0])
    raise ValueError(f"unsupported optical gate kind {kind!r}")


def local_affine(
    kind: str, params: Mapping[str, Any]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return the local ``(X, Y, d)`` of one optical gate.

    The local vector is ordered ``x_0..x_{k-1}, p_0..p_{k-1}`` with the gate
    ports in their declared order (no sorting). ``X`` and ``Y`` are the
    Gaussian channel maps ``V_J -> X V_J X^T + Y``; ``d`` is the displacement
    added to the local mean vector. Sign and phase conventions reuse
    :func:`cvsim.symplectic.S_beamsplitter`, :func:`S_phase` and
    :func:`d_displace`, so they cannot drift from the dense reference.

    Args:
        kind: ``"beamsplitter"``, ``"phase"``, ``"displace"`` or ``"loss"``.
        params: Resolved event parameters (``theta``/``phi``, ``alpha``, ``T``).

    Returns:
        ``(X, Y, d)`` with shapes ``(2k, 2k)``, ``(2k, 2k)``, ``(2k,)`` where
        ``k`` is 2 for a beamsplitter and 1 otherwise.

    Raises:
        ValueError: for an unsupported kind or an out-of-range loss T.
    """

    if kind == "beamsplitter":
        X = np.asarray(
            S_beamsplitter(2, 0, 1, float(params["theta"]), float(params["phi"])),
            dtype=float,
        )
        return X, np.zeros((4, 4), dtype=float), np.zeros(4, dtype=float)
    if kind == "phase":
        X = np.asarray(S_phase(1, float(params["theta"]), 0), dtype=float)
        return X, np.zeros((2, 2), dtype=float), np.zeros(2, dtype=float)
    if kind == "displace":
        return (
            np.eye(2, dtype=float),
            np.zeros((2, 2), dtype=float),
            np.asarray(d_displace(1, complex(params["alpha"]), 0), dtype=float),
        )
    if kind == "loss":
        transmissivity = float(params["T"])
        if not 0.0 <= transmissivity <= 1.0:
            raise ValueError(f"T must be in [0,1], got {transmissivity}")
        X = np.sqrt(transmissivity) * np.eye(2, dtype=float)
        Y = (1.0 - transmissivity) / 2.0 * np.eye(2, dtype=float)
        return X, Y, np.zeros(2, dtype=float)
    raise ValueError(f"unsupported optical gate kind {kind!r}")


def apply_local_gate(
    state: GaussianState,
    kind: str,
    params: Mapping[str, Any],
    physical: Sequence[int],
) -> GaussianState:
    """Apply one optical gate by local row/column block update.

    Let I be the acted mode indices in port order, J the xxpp indices
    ``I + [m + i for i in I]`` (all target x first, then p), and K the remaining
    indices. With ``A = V[J,J]``, ``C = V[J,K]`` and ``(X, Y, d)`` from
    :func:`local_affine` the updated covariance is

    * ``V[J,J] <- X A X^T + Y``;
    * ``V[J,K] <- X C`` and ``V[K,J] <- (V[J,K])^T``;
    * ``V[K,K]`` unchanged; ``rbar[J] <- X rbar[J] + d``.

    The input state is never modified and the result owns fresh arrays.

    Args:
        state: Joint Gaussian state in xxpp order.
        kind: Optical gate kind (see :func:`local_affine`).
        params: Resolved gate parameters.
        physical: Physical mode indices in port order; two distinct modes for
            a beamsplitter, one mode otherwise.

    Returns:
        A new :class:`GaussianState` in the same mode ordering.

    Raises:
        ValueError: for a wrong number/duplicate of physical modes, wrong
            local matrix shapes, or an unsupported gate/loss value.
        IndexError: if a physical index is out of range.
    """

    indices = [int(index) for index in physical]
    m = state.nmode
    if kind == "beamsplitter":
        if len(indices) != 2 or indices[0] == indices[1]:
            raise ValueError("beamsplitter needs two distinct physical modes")
    elif kind in {"phase", "displace", "loss"}:
        if len(indices) != 1:
            raise ValueError(f"{kind} needs exactly one physical mode")
    else:
        raise ValueError(f"unsupported optical gate kind {kind!r}")
    if any(index < 0 or index >= m for index in indices):
        raise IndexError(f"physical mode out of range for nmode={m}: {indices!r}")

    X, Y, d = local_affine(kind, params)
    local_dim = 2 * len(indices)
    if X.shape != (local_dim, local_dim) or Y.shape != (local_dim, local_dim):
        raise ValueError("local affine matrix shape does not match the acted modes")
    if d.shape != (local_dim,):
        raise ValueError("local displacement shape does not match the acted modes")

    J = indices + [m + index for index in indices]
    acted = set(J)
    K = [index for index in range(2 * m) if index not in acted]
    V = state.V.copy()
    rbar = state.rbar.copy()
    old_JJ = state.V[np.ix_(J, J)]
    if K:
        old_JK = state.V[np.ix_(J, K)]
        new_JJ = X @ old_JJ @ X.T + Y
        new_JK = X @ old_JK
        V[np.ix_(J, J)] = new_JJ
        V[np.ix_(J, K)] = new_JK
        V[np.ix_(K, J)] = new_JK.T
    else:
        V[np.ix_(J, J)] = X @ old_JJ @ X.T + Y
    rbar[J] = X @ state.rbar[J] + d
    # Match the dense path's float hygiene without touching K×K logically.
    V = 0.5 * (V + V.T)
    return GaussianState(V=V, rbar=rbar)


def apply_local_gate_inplace(
    state: GaussianState,
    kind: str,
    params: Mapping[str, Any],
    physical: Sequence[int],
) -> np.ndarray:
    """Apply one local gate in place on an exclusive working state.

    This is the runtime fast path for a cloned working state with slot-level
    uncertainty checking enabled: the caller owns ``state`` exclusively and a
    complete uncertainty check follows at slot end.  It performs the same
    block affine update as :func:`apply_local_gate` and returns the local
    ``X`` matrix (needed for the unconditional moment cross blocks).  The
    updated blocks are checked for finite values and the acted block is
    symmetrised exactly; unchanged ``K×K`` entries are untouched.

    Args:
        state: Exclusive working :class:`GaussianState`; V/rbar are modified.
        kind: Optical gate kind (see :func:`local_affine`).
        params: Resolved gate parameters.
        physical: Physical mode indices in port order.

    Returns:
        The local ``X`` matrix of shape ``(2k, 2k)``.

    Raises:
        ValueError: for a bad kind/port count, shape mismatch, non-finite
            updated block or out-of-range loss T.
        IndexError: if a physical mode index is out of range.
    """

    indices = [int(index) for index in physical]
    m = state.nmode
    if kind == "beamsplitter":
        if len(indices) != 2 or indices[0] == indices[1]:
            raise ValueError("beamsplitter needs two distinct physical modes")
    elif kind in {"phase", "displace", "loss"}:
        if len(indices) != 1:
            raise ValueError(f"{kind} needs exactly one physical mode")
    else:
        raise ValueError(f"unsupported optical gate kind {kind!r}")
    if any(index < 0 or index >= m for index in indices):
        raise IndexError(f"physical mode out of range for nmode={m}: {indices!r}")

    X, Y, d = local_affine(kind, params)
    local_dim = 2 * len(indices)
    if X.shape != (local_dim, local_dim) or Y.shape != (local_dim, local_dim):
        raise ValueError("local affine matrix shape does not match the acted modes")
    if d.shape != (local_dim,):
        raise ValueError("local displacement shape does not match the acted modes")

    J = indices + [m + index for index in indices]
    acted = set(J)
    K = [index for index in range(2 * m) if index not in acted]
    old_JJ = state.V[np.ix_(J, J)].copy()
    new_JJ = X @ old_JJ @ X.T + Y
    new_JJ = 0.5 * (new_JJ + new_JJ.T)
    new_mean = X @ state.rbar[J] + d
    if not (np.isfinite(new_JJ).all() and np.isfinite(new_mean).all()):
        raise ValueError("local gate update produced non-finite values")
    if K:
        old_JK = state.V[np.ix_(J, K)].copy()
        new_JK = X @ old_JK
        if not np.isfinite(new_JK).all():
            raise ValueError("local gate update produced non-finite values")
        state.V[np.ix_(J, J)] = new_JJ
        state.V[np.ix_(J, K)] = new_JK
        state.V[np.ix_(K, J)] = new_JK.T
    else:
        state.V[np.ix_(J, J)] = new_JJ
    state.rbar[J] = new_mean
    return X
