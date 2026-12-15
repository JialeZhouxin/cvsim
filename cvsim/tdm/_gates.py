"""Shared optical-gate dispatch for the two TDM execution paths."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cvsim.gaussian.channels import loss
from cvsim.gaussian.gates import beamsplitter, displace, phase
from cvsim.gaussian.state import GaussianState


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
