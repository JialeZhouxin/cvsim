"""Measurement replay, sampling, feed-forward resolution and event RNG."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.circuit_common import real_phi
from cvsim.gaussian.observables import (
    _heterodyne_params,
    heterodyne_mean,
    heterodyne_sample,
    homodyne_mean,
    homodyne_sample,
    homodyne_var,
)
from cvsim.tdm._validation import is_finite_complex, is_finite_real, is_int
from cvsim.tdm.compiler import CompiledReadout, Plan, PlannedEvent
from cvsim.tdm.config import RunConfig
from cvsim.tdm.errors import (
    DuplicateEventError,
    MissingReadoutError,
    RunError,
    UnavailableReadoutError,
)
from cvsim.tdm.network import EventKey, ModeId, ReadoutRef
from cvsim.tdm.policy import resolve_policy_gain_offset
from cvsim.tdm.state import TdmState


@dataclass(frozen=True)
class MeasurementRecord:
    """One committed measurement outcome.

    Attributes:
        key: Event key ``(instance, "out", slot, kind)`` of the record.
        value: Real homodyne outcome (``float``) or complex heterodyne outcome.
    """

    key: EventKey
    value: float | complex


def read_committed_readout(
    key: EventKey,
    readouts: Mapping[EventKey, float | complex],
    *,
    now_slot: int,
    visible_after: int = 0,
) -> float | complex:
    """Read a committed record only at or after its visibility slot.

    The record's visibility time is ``key.slot + visible_after``; reading is
    allowed when that is ``<= now_slot``.

    Args:
        key: Event key of the measurement record.
        readouts: Committed records available in the run state.
        now_slot: Current controller-visible absolute slot (non-negative).
        visible_after: Extra controller latency in slots (non-negative).

    Returns:
        The stored outcome (float for homodyne, complex for heterodyne).

    Raises:
        RunError: if ``now_slot`` or ``visible_after`` is not a non-negative
            integer.
        UnavailableReadoutError: if the record is not visible yet.
        MissingReadoutError: if no committed record exists for ``key``.
    """

    if not is_int(now_slot) or now_slot < 0:
        raise RunError("now_slot must be a non-negative integer")
    if not is_int(visible_after) or visible_after < 0:
        raise RunError("visible_after must be a non-negative integer")
    visible_slot = key.slot + visible_after
    if visible_slot > now_slot:
        raise UnavailableReadoutError(
            f"{key}: record is not visible until slot {visible_slot} "
            f"(now {now_slot})"
        )
    if key not in readouts:
        raise MissingReadoutError(f"{key}: no committed record")
    return readouts[key]


def event_seed(seed: int, repeat: int, source: str, key: EventKey) -> int:
    """Return a stable per-event PRNG seed.

    The seed is the first 16 bytes (big-endian) of the SHA-256 digest of the
    JSON array ``[int(seed), int(repeat), str(source), key.instance,
    key.port, int(key.slot), key.op]``. It depends only on those values, not
    on process hashing, declaration order or global RNG state.

    Args:
        seed: Master run seed.
        repeat: Repeat index.
        source: Physical random-source label (for example ``"homodyne"``).
        key: Stable event key of the measurement.

    Returns:
        A non-negative 128-bit integer seed.

    Raises:
        TypeError: if ``seed`` or ``repeat`` cannot be converted to ``int``.
        ValueError: if the conversion fails.
    """

    payload = json.dumps(
        [
            int(seed),
            int(repeat),
            str(source),
            key.instance,
            key.port,
            int(key.slot),
            key.op,
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:16], "big")


def event_rng(seed: int, repeat: int, source: str, key: EventKey) -> np.random.Generator:
    """Return a fresh NumPy generator seeded for one measurement event.

    Args:
        seed: Master run seed.
        repeat: Repeat index.
        source: Physical random-source label (``"homodyne"`` or
            ``"heterodyne"``).
        key: Stable event key of the measurement.

    Returns:
        ``np.random.default_rng(event_seed(...))``; identical arguments give
        an identically seeded generator.

    Raises:
        TypeError: if ``seed`` or ``repeat`` cannot be converted to ``int``.
        ValueError: if the conversion fails.
    """

    return np.random.default_rng(event_seed(seed, repeat, source, key))


def resolve_readout_value(
    compiled: CompiledReadout,
    slot: int,
    readouts: dict[EventKey, float | complex],
    *,
    gain: float | None = None,
    offset: float | None = None,
) -> float | complex:
    """Resolve a compiled feed-forward binding at a target slot.

    For target slot ``k`` the source slot is
    ``k - (visible_after + control_delay)``. A negative source slot uses the
    finite ``initial`` value. Otherwise the stored record is scaled as
    ``value = complex(raw) * gain + offset`` and returned as ``float`` when its
    imaginary part is zero, else ``complex``.

    Args:
        compiled: Resolved source/target binding with gain and delays.
        slot: Absolute target slot.
        readouts: Committed measurement records keyed by :class:`EventKey`.

    Returns:
        ``float`` or complex control value.

    Raises:
        UnavailableReadoutError: if the cold-start initial value is absent, or
            a zero-total-delay record is not yet available in this slot.
        MissingReadoutError: if a cross-slot source record is missing.
        RunError: if the scaled value is non-finite.
    """

    source_slot = compiled.source_slot(slot)
    if source_slot < 0:
        if compiled.initial is None:
            raise UnavailableReadoutError(
                f"{compiled.target_instance}.{compiled.target_param}: no readout "
                f"available at slot {slot} and no initial value"
            )
        return float(compiled.initial)
    key = EventKey(
        compiled.source_instance,
        compiled.source_port,
        source_slot,
        compiled.source_kind,
    )
    if key not in readouts:
        if compiled.total_delay == 0:
            raise UnavailableReadoutError(
                f"{compiled.target_instance}.{compiled.target_param}: record {key} "
                "is not yet available at this point of the slot"
            )
        raise MissingReadoutError(
            f"{compiled.target_instance}.{compiled.target_param}: missing record {key}"
        )
    raw = readouts[key]
    applied_gain = compiled.gain if gain is None else float(gain)
    applied_offset = compiled.offset if offset is None else float(offset)
    value = complex(raw) * applied_gain + applied_offset
    if not is_finite_complex(value):
        raise RunError(f"{compiled.target_instance}.{compiled.target_param}: non-finite readout")
    if value.imag == 0.0:
        return float(value.real)
    return value


def resolve_event_params(
    plan: Plan,
    event: PlannedEvent,
    slot: int,
    readouts: dict[EventKey, float | complex],
    *,
    pending: dict[tuple[str, str], float | complex] | None = None,
    require_pending: bool = False,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve fixed parameters and visible readout references for one event.

    Fixed parameters are copied unchanged. A :class:`ReadoutRef` is replaced
    by the pending queued control (cross-slot, when supplied/required) or by
    :func:`resolve_readout_value`. Angles for beamsplitter/phase/homodyne
    ``theta``/``phi`` pass through :func:`cvsim.circuit_common.real_phi` and
    must be real and finite; displacement ``alpha`` is finite complex.

    Args:
        plan: Compiled plan containing feed-forward bindings.
        event: Planned event whose parameters are resolved.
        slot: Absolute slot being executed.
        readouts: Committed readout records.
        pending: Optional ``(target_instance, target_param) -> value`` map of
            already queued cross-slot controls for this slot.
        require_pending: When ``True``, a cross-slot control with a
            non-negative source slot must be present in ``pending``, otherwise
            :class:`MissingReadoutError` is raised.

    Returns:
        A new plain ``dict`` mapping parameter names to resolved values.

    Raises:
        RunError: for an unresolved reference, non-real angle, or non-finite
            angle/displacement.
        MissingReadoutError: for a required pending control or missing record.
        UnavailableReadoutError: for a record not yet visible at this cut.
    """

    out: dict[str, Any] = {}
    for name, value in event.params.items():
        if not isinstance(value, ReadoutRef):
            out[name] = value
            continue
        binding = plan._feedforward_by_target.get((event.instance, name))
        if binding is None:
            raise RunError(f"{event.instance}.{name}: unresolved readout reference")
        if (
            binding.total_delay > 0
            and pending is not None
            and (event.instance, name) in pending
        ):
            resolved = pending[(event.instance, name)]
        elif (
            binding.total_delay > 0
            and require_pending
            and binding.source_slot(slot) >= 0
        ):
            raise MissingReadoutError(
                f"{event.instance}.{name}: control for slot {slot} was not queued"
            )
        else:
            overlay = resolve_policy_gain_offset(policy, event.instance, name, slot)
            if overlay is None:
                resolved = resolve_readout_value(binding, slot, readouts)
            else:
                resolved = resolve_readout_value(
                    binding, slot, readouts, gain=overlay[0], offset=overlay[1]
                )
        if event.kind in {"beamsplitter", "phase", "homodyne"} and name in {
            "theta",
            "phi",
        }:
            try:
                resolved = real_phi(resolved, f"{event.kind}.{name}")
            except ValueError as exc:
                raise RunError(str(exc)) from exc
            if not is_finite_real(resolved):
                raise RunError(f"{event.instance}.{name}: angle must be finite")
        elif event.kind == "displace" and name == "alpha":
            resolved = complex(resolved)
            if not is_finite_complex(resolved):
                raise RunError(f"{event.instance}.{name}: displacement must be finite")
        out[name] = resolved
    return out


def measure_mode(
    state: TdmState,
    mode: ModeId,
    *,
    event: PlannedEvent,
    slot: int,
    params: dict[str, Any],
    config: RunConfig,
    readouts: dict[EventKey, float | complex],
    consumed: set[EventKey],
    branch_policy: str = "same",
    branch_tag: str = "",
) -> MeasurementRecord:
    """Apply one ideal measurement and condition the TDM joint state.

    ``measurement_mode`` selects the outcome: ``"replay"`` takes the value
    from ``config.readouts``, ``"mean"`` uses the Gaussian mean
    (:func:`cvsim.gaussian.observables.homodyne_mean` or
    :func:`cvsim.gaussian.observables.heterodyne_mean`), and ``"sample"``
    draws from :func:`event_rng` with the matching Gaussian sample function.
    Homodyne conditions through :meth:`TdmState.condition_homodyne` (which
    removes the mode once after ``homodyne_condition``); heterodyne uses
    :meth:`TdmState.condition_heterodyne` (``heterodyne_condition`` already
    removes it). The readout key is registered in ``consumed``.

    Args:
        state: Mutable TDM state whose active mode is measured.
        mode: Stable id of the active measured mode.
        event: Planned measurement event (``homodyne`` or ``heterodyne``).
        slot: Absolute slot being executed.
        params: Resolved event parameters (angle for homodyne).
        config: Run configuration (mode, seed, repeat, replay records).
        readouts: Committed measurement records.
        consumed: Set of readout keys already consumed.

    Returns:
        A :class:`MeasurementRecord` with the committed key and value.

    Raises:
        DuplicateEventError: if the record key was already consumed or exists.
        MissingReadoutError: if replay mode lacks the required record.
        RunError: for an inactive input, invalid parameters, non-finite or
            non-real outcomes, or an unsupported event kind.
    """

    readout_key = EventKey(event.instance, "out", slot, event.kind)
    if readout_key in consumed:
        raise DuplicateEventError(f"measurement record {readout_key} consumed twice")
    if readout_key in readouts:
        raise DuplicateEventError(f"measurement record {readout_key} already exists")
    physical = state.physical(mode)
    if physical is None or state.status(mode) != "active":
        raise RunError(f"measurement input mode {mode!r} is not active")

    if event.kind == "homodyne":
        phi = float(params.get("phi", 0.0))
        if not is_finite_real(phi):
            raise RunError(f"{event.instance}.phi: angle must be finite")
        if config.measurement_mode == "replay":
            if readout_key not in config.readouts:
                raise MissingReadoutError(f"missing readout record for {readout_key}")
            raw = config.readouts[readout_key]
            outcome = float(complex(raw).real)
            if isinstance(raw, complex) and raw.imag != 0.0:
                raise RunError(f"{readout_key}: homodyne outcome must be real")
            if not is_finite_real(outcome):
                raise RunError(f"{readout_key}: homodyne outcome must be finite")
        elif config.measurement_mode == "mean":
            outcome = homodyne_mean(state.state, physical, phi)
        else:
            if branch_policy == "independent":
                label = f"homodyne:branch:{branch_tag}"
                rng = event_rng(config.seed, config.repeat, label, readout_key)
                outcome = homodyne_sample(state.state, physical, phi, rng=rng)
            elif branch_policy == "paired":
                base_rng = event_rng(config.seed, config.repeat, "homodyne", readout_key)
                z = float(base_rng.normal())
                mu = homodyne_mean(state.state, physical, phi)
                variance = homodyne_var(state.state, physical, phi)
                if variance <= 1e-14:
                    raise RunError(f"homodyne variance too small at {event.instance}")
                outcome = mu + math.sqrt(variance) * z
            else:
                rng = event_rng(config.seed, config.repeat, "homodyne", readout_key)
                outcome = homodyne_sample(state.state, physical, phi, rng=rng)
        state.condition_homodyne(mode, phi, outcome)
        consumed.add(readout_key)
        return MeasurementRecord(key=readout_key, value=float(outcome))

    if event.kind == "heterodyne":
        if config.measurement_mode == "replay":
            if readout_key not in config.readouts:
                raise MissingReadoutError(f"missing readout record for {readout_key}")
            raw = complex(config.readouts[readout_key])
            if not is_finite_complex(raw):
                raise RunError(f"{readout_key}: heterodyne outcome must be finite")
            outcome_c = raw
        elif config.measurement_mode == "mean":
            outcome_c = heterodyne_mean(state.state, physical)
        else:
            if branch_policy == "independent":
                label = f"heterodyne:branch:{branch_tag}"
                rng = event_rng(config.seed, config.repeat, label, readout_key)
                outcome_c = heterodyne_sample(state.state, physical, rng=rng)
            elif branch_policy == "paired":
                base_rng = event_rng(config.seed, config.repeat, "heterodyne", readout_key)
                base_z = base_rng.normal(size=2)
                mean_vec, cov_mat = _heterodyne_params(state.state, physical)
                z_vec = mean_vec + np.linalg.cholesky(cov_mat) @ base_z
                outcome_c = complex((z_vec[0] + 1j * z_vec[1]) / np.sqrt(2.0))
            else:
                rng = event_rng(config.seed, config.repeat, "heterodyne", readout_key)
                outcome_c = heterodyne_sample(state.state, physical, rng=rng)
        state.condition_heterodyne(mode, outcome_c)
        consumed.add(readout_key)
        return MeasurementRecord(key=readout_key, value=complex(outcome_c))

    raise RunError(f"{event.instance}: not a measurement event ({event.kind})")
