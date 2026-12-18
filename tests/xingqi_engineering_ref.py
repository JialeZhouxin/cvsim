"""Independent time-expanded linear-optics reference for P5 C3 xingqi checks.

This module propagates each live optical mode as a linear combination of
independent source/loss/delay-noise quadrature blocks.  It is intentionally
separate from the TDM runtime: it uses the compiled plan only for gate order
and parameters and re-derives the xingqi readout covariances with sub-slot
rectangular delay projections and correlated delay vacuum completion.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

import numpy as np

from cvsim.tdm._gates import local_affine
from cvsim.tdm.config import input_for
from cvsim.tdm.engineering import parse_engineering
from cvsim.tdm.engineering_runtime import compile_delays
from cvsim.tdm.state import input_state_to_gaussian
from cvsim.tdm.xingqi import xingqi_nullifier_terms

ModeCoeff = dict[int, np.ndarray]


class LinearBlock:
    """Independent input quadrature block covariance tracker."""

    def __init__(self) -> None:
        self.vars: dict[int, np.ndarray] = {}
        self._next = 0

    def new(self, cov: np.ndarray | None = None) -> int:
        idx = self._next
        self._next += 1
        self.vars[idx] = (
            0.5 * np.eye(2, dtype=float) if cov is None else np.asarray(cov, dtype=float).copy()
        )
        return idx

    def identity_mode(self, block: int) -> ModeCoeff:
        return {block: np.eye(2, dtype=float)}


def _combine(terms: list[tuple[float, ModeCoeff]]) -> ModeCoeff:
    out: ModeCoeff = {}
    for coeff, mode in terms:
        if coeff == 0.0:
            continue
        for block, mat in mode.items():
            if block in out:
                out[block] = out[block] + coeff * mat
            else:
                out[block] = coeff * mat
    # Drop numerical zeros.
    return {block: mat for block, mat in out.items() if np.max(np.abs(mat)) > 1e-15}


def _scale(mode: ModeCoeff, coeff: float) -> ModeCoeff:
    return _combine([(coeff, mode)])


def _apply_gate(
    kind: str, params: Mapping[str, Any], inputs: list[ModeCoeff], blocks: LinearBlock
) -> list[ModeCoeff]:
    X, Y, _d = local_affine(kind, params)
    k = len(inputs)
    # local row order is x_0..x_{k-1}, p_0..p_{k-1}; build vector-valued dicts
    rows: list[dict[int, np.ndarray]] = []
    for mode in inputs:
        rows.append({b: mat[0] for b, mat in mode.items()})
    for mode in inputs:
        rows.append({b: mat[1] for b, mat in mode.items()})

    def row_lin(weights: np.ndarray) -> dict[int, np.ndarray]:
        out: dict[int, np.ndarray] = {}
        for idx, w in enumerate(weights):
            if abs(w) < 1e-18:
                continue
            for b, vec in rows[idx].items():
                if b in out:
                    out[b] = out[b] + w * vec
                else:
                    out[b] = w * vec
        return out

    new_rows = [row_lin(X[i]) for i in range(2 * k)]
    outputs: list[ModeCoeff] = []
    for j in range(k):
        xr = new_rows[j]
        pr = new_rows[k + j]
        keys = set(xr) | set(pr)
        mat: ModeCoeff = {}
        for b in keys:
            v = np.zeros((2, 2), dtype=float)
            if b in xr:
                v[0] = xr[b]
            if b in pr:
                v[1] = pr[b]
            if np.max(np.abs(v)) > 1e-15:
                mat[b] = v
        if kind == "loss":
            t = float(params["T"])
            if t < 1.0:
                vac = blocks.new()
                mat[vac] = math.sqrt(1.0 - t) * np.eye(2, dtype=float)
            outputs.append(mat)
        else:
            outputs.append(mat)
    return outputs


def _cross_cov(a: ModeCoeff, b: ModeCoeff, blocks: LinearBlock) -> np.ndarray:
    out = np.zeros((2, 2), dtype=float)
    for block in a.keys() & b.keys():
        out += a[block] @ blocks.vars[block] @ b[block].T
    return out


def _delay_schedule(
    plan_delays: Mapping[str, int], residuals: Mapping[str, float], period_s: float
):
    delays_raw = {
        delay_id: {
            "nominal_slots": int(plan_delays[delay_id]),
            "deviation_s": float(residuals.get(delay_id, 0.0)),
            "unit": "s",
        }
        for delay_id in plan_delays
    }
    spec = parse_engineering(
        {
            "version": "engineering_v1",
            "time_base": {"slot_period_s": period_s, "sample_rate_hz": 1.0 / 1e-9},
            "delays": delays_raw,
        }
    )
    return compile_delays(spec, spec)


def _delay_factors(
    schedule, delay_id: str, horizon: int
) -> tuple[dict[int, dict[int, float]], np.ndarray]:
    rows = [schedule.source_row(delay_id, k) for k in range(horizon)]
    columns = sorted({s for row in rows for s in row})
    col_idx = {s: i for i, s in enumerate(columns)}
    K = np.zeros((horizon, len(columns)), dtype=float)
    for k, row in enumerate(rows):
        for s, c in row.items():
            K[k, col_idx[s]] = c
    Z = np.eye(horizon, dtype=float) - K @ K.T
    Z = 0.5 * (Z + Z.T)
    if float(np.max(np.abs(Z))) < 1e-12:
        W = np.zeros((horizon, horizon), dtype=float)
        return rows, W
    try:
        W = np.linalg.cholesky(Z)
        # Keep only the banded numerical support; exact Toeplitz Z is banded.
        W[np.abs(W) <= 1e-14] = 0.0
        return rows, W
    except np.linalg.LinAlgError:
        # Symmetric eigendecomposition fallback: Z = W_latent W_latent^T.
        vals, vecs = np.linalg.eigh(Z)
        if float(np.min(vals)) < -1e-9:
            raise ValueError(
                f"delay channel Y is not positive semidefinite: min eig {vals[0]}"
            ) from None
        vals = np.clip(vals, 0.0, None)
        W = vecs @ np.diag(np.sqrt(vals))
        return rows, W


def simulate_linear_network(
    plan: Any,
    config: Any,
    *,
    horizon: int,
    period_s: float = 40e-9,
    delay_residuals: Mapping[str, float] | None = None,
) -> tuple[dict[tuple[str, int], ModeCoeff], LinearBlock]:
    """Propagate all slots and return homodyne input mode coefficients.

    Returns ``readouts[(homodyne_instance, slot)]`` and the independent block
    covariance tracker.  Only homodyne terminals are recorded; all other
    terminal modes are dropped after use.
    """

    residuals = dict(delay_residuals or {})
    schedule = _delay_schedule(plan.delays, residuals, period_s)
    delay_rows: dict[str, dict[int, dict[int, float]]] = {}
    delay_W: dict[str, np.ndarray] = {}
    for delay_id in plan.delays:
        rows, W = _delay_factors(schedule, delay_id, horizon)
        delay_rows[delay_id] = rows
        delay_W[delay_id] = W
    blocks = LinearBlock()
    readouts: dict[tuple[str, int], ModeCoeff] = {}
    delay_inputs: dict[str, dict[int, ModeCoeff]] = {d: {} for d in plan.delays}
    delay_latent: dict[tuple[str, int], int] = {}
    delay_boundary: dict[tuple[str, int], int] = {}

    def delay_output(delay_id: str, slot: int) -> ModeCoeff:
        terms: list[tuple[float, ModeCoeff]] = []
        for source_slot, coeff in delay_rows[delay_id][slot].items():
            if source_slot in delay_inputs[delay_id]:
                mode = delay_inputs[delay_id][source_slot]
            elif source_slot < 0:
                key = (delay_id, source_slot)
                block = delay_boundary.get(key)
                if block is None:
                    block = blocks.new()
                    delay_boundary[key] = block
                mode = blocks.identity_mode(block)
            else:
                raise ValueError(
                    f"delay {delay_id} at slot {slot} reads future/unavailable source {source_slot}"
                )
            terms.append((float(coeff), mode))
        out = _combine(terms)
        for j in range(horizon):
            w = float(delay_W[delay_id][slot, j])
            if abs(w) <= 1e-14:
                continue
            key = (delay_id, j)
            block = delay_latent.get(key)
            if block is None:
                block = blocks.new()
                delay_latent[key] = block
            out = _combine([(1.0, out), (w, blocks.identity_mode(block))])
        return out

    for slot in range(horizon):
        named: dict[tuple[str, str], ModeCoeff] = {}
        for event in plan.events:
            kind = event.kind
            if kind in {"vacuum", "coherent", "squeezed"}:
                state = input_state_to_gaussian(input_for(plan, config, event.instance, slot))
                block = blocks.new(state.V)
                mode = blocks.identity_mode(block)
                named[(event.instance, "out")] = mode
            elif kind in {"beamsplitter", "phase", "displace", "loss"}:
                inputs: list[ModeCoeff] = []
                for port in event.inputs:
                    if port.delayed:
                        inputs.append(delay_output(port.source_instance, slot))
                    else:
                        key = (port.source_instance, port.source_port)
                        if key not in named:
                            raise ValueError(f"missing source {key}")
                        inputs.append(named[key])
                outputs = _apply_gate(kind, event.params, inputs, blocks)
                for port_name, mode in zip(event.output_ports, outputs, strict=True):
                    named[(event.instance, port_name)] = mode
            elif kind == "delay":
                port = event.inputs[0]
                if port.delayed:
                    mode = delay_output(port.source_instance, slot)
                else:
                    mode = named[(port.source_instance, port.source_port)]
                delay_inputs[event.instance][slot] = mode
            elif kind == "homodyne":
                port = event.inputs[0]
                if port.delayed:
                    mode = delay_output(port.source_instance, slot)
                else:
                    mode = named[(port.source_instance, port.source_port)]
                readouts[(event.instance, slot)] = mode
            elif kind in {"keep", "discard"}:
                pass
            else:
                raise ValueError(f"unsupported device kind {kind!r} in linear reference")
    return readouts, blocks


def quadrature_cov(
    readouts: Mapping[tuple[str, int], ModeCoeff],
    blocks: LinearBlock,
    key_a: tuple[str, int],
    phi_a: float,
    key_b: tuple[str, int],
    phi_b: float,
) -> float:
    cross = _cross_cov(readouts[key_a], readouts[key_b], blocks)
    ua = np.array([math.cos(phi_a), math.sin(phi_a)], dtype=float)
    ub = np.array([math.cos(phi_b), math.sin(phi_b)], dtype=float)
    return float(ua @ cross @ ub)


def nullifier_covariance(
    readouts: Mapping[tuple[str, int], ModeCoeff],
    blocks: LinearBlock,
    *,
    quadrature: str,
    start_slot: int,
    readout_offset: int,
) -> tuple[float, float, dict[str, list[tuple[str, int, float]]]]:
    phi = 0.0 if quadrature == "x" else math.pi / 2.0
    terms = xingqi_nullifier_terms(quadrature, readout_offset=readout_offset)
    names = sorted(terms)
    variances: dict[str, float] = {}
    for name in names:
        entries = terms[name]
        var = 0.0
        for inst_a, off_a, w_a in entries:
            for inst_b, off_b, w_b in entries:
                key_a = (inst_a, start_slot + off_a)
                key_b = (inst_b, start_slot + off_b)
                var += w_a * w_b * quadrature_cov(readouts, blocks, key_a, phi, key_b, phi)
        variances[name] = float(var)
    ordered = [variances[name] for name in names]
    return ordered[0], ordered[1], {name: list(terms[name]) for name in names}
