"""Run configuration and observation result types."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm._validation import is_int
from cvsim.tdm.compiler import Plan
from cvsim.tdm.errors import RunError
from cvsim.tdm.network import EventKey, InputState, ModeId
from cvsim.tdm.state import InFlight, TdmState

MeasurementMode = Literal["sample", "replay", "mean"]
InputOverride = Sequence[InputState | None] | Mapping[int, InputState | None]
OBSERVATION_STAGES = ("pre_measure", "post_measure", "slot_end")


def _snapshot_override(override: Any) -> Any:
    if isinstance(override, Mapping):
        return MappingProxyType(dict(override))
    if isinstance(override, Sequence) and not isinstance(
        override, (str, bytes, bytearray)
    ):
        return tuple(override)
    return override


@dataclass(frozen=True)
class RunConfig:
    """Execution settings shared by both execution paths.

    ``inputs`` and per-source overrides are snapshotted into read-only
    mappings and tuples at construction; ``readouts`` is snapshotted into a
    read-only mapping and ``observe`` into a tuple. Non-mapping containers are
    left untouched so :func:`validate_config` can reject them with
    :class:`RunError`.

    Attributes:
        inputs: Per-source overrides keyed by source instance id. Each value
            maps absolute slots to ``InputState | None`` or is a per-slot
            sequence; ``None``/missing entries fall back to plan defaults.
        measurement_mode: ``"sample"`` (draw with event RNG), ``"replay"``
            (use ``readouts``) or ``"mean"`` (use the Gaussian mean outcome).
        seed: Master random seed for sampled measurements.
        repeat: Non-negative repeat index mixed into every event seed.
        readouts: Replay records keyed by measurement ``EventKey``.
        budget_bytes: Optional memory budget. The expanded path preflight and
            streaming initialize/moment/snapshot preflights refuse allocations
            whose estimated peak exceeds it. Batch sampling
            (:func:`cvsim.tdm.sampling.sample_batches`) first shrinks the
            equivalent batch chunk size within the requested size to fit the
            budget, and raises :class:`BudgetError` only when even a chunk of
            one repeat cannot fit.
        observe: Observation stages captured at every slot.
        gate_impl: Optical gate implementation for the step runtime:
            ``"dense"`` (P1 full-matrix reference, default) or ``"local"``
            (exact row/column block update). The finite-expansion path always
            uses the dense reference.
        history: ``"full"`` (P1 detailed history, default) or ``"bounded"``
            (deliver per-step records then release unreferenced history at
            each committed slot boundary). Bounded runs require ``observe=()``
            and reject ``keep`` terminals and readout feed-forward because
            those histories are unbounded or adaptive.
        check_policy: Validation policy for the step runtime: ``"strict"``
            (full uncertainty check on every event, default) or ``"slot"``
            (cheap finite/symmetry/binding checks per event, full uncertainty
            check before committing each slot boundary; public ``step_event``
            stays strict).
    """

    inputs: Mapping[str, InputOverride] = field(default_factory=dict)
    measurement_mode: MeasurementMode = "sample"
    seed: int = 0
    repeat: int = 0
    readouts: Mapping[EventKey, float | complex] = field(default_factory=dict)
    budget_bytes: int | None = None
    observe: tuple[str, ...] = OBSERVATION_STAGES
    gate_impl: Literal["dense", "local"] = "dense"
    history: Literal["full", "bounded"] = "full"
    check_policy: Literal["strict", "slot"] = "strict"
    processes: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.processes is not None:
            object.__setattr__(self, "processes", copy.deepcopy(dict(self.processes)))
        if isinstance(self.inputs, Mapping):
            frozen_inputs: dict[str, Any] = {}
            for source, override in self.inputs.items():
                frozen_inputs[source] = _snapshot_override(override)
            object.__setattr__(self, "inputs", MappingProxyType(frozen_inputs))
        if isinstance(self.readouts, Mapping):
            object.__setattr__(self, "readouts", MappingProxyType(dict(self.readouts)))
        object.__setattr__(self, "observe", tuple(self.observe))


@dataclass
class Slice:
    """Joint moments and references at one observation cut.

    ``state`` is the reduced Gaussian state over ``modes`` in the exact
    listed order, with xxpp blocks: x of each mode first, then p of each mode
    (ħ=1, vacuum V=I/2). ``outputs`` maps every produced event key to its
    stable mode id, including modes later consumed by a gate or measurement.

    Attributes:
        slot: Absolute integer slot of this slice.
        stage: ``"pre_measure"``, ``"post_measure"`` or ``"slot_end"``.
        modes: Live mode ids in the same physical order as ``state``.
        state: Reduced joint Gaussian state for ``modes``.
        readouts: Committed readout records visible at this cut.
        in_flight: Delay-line references still held at this cut.
        outputs: Event key to mode id mapping for produced outputs so far.
    """

    slot: int
    stage: str
    modes: tuple[ModeId, ...]
    state: GaussianState
    readouts: Mapping[EventKey, float | complex]
    in_flight: tuple[InFlight, ...]
    outputs: Mapping[EventKey, ModeId]

    def mode_index(self, mode: ModeId) -> int:
        """Return the positional index of a mode in this slice.

        Args:
            mode: Stable :data:`ModeId` to locate.

        Returns:
            Zero-based position in :attr:`modes` and ``state``.

        Raises:
            KeyError: if the mode is not present in this slice.
        """

        try:
            return self.modes.index(mode)
        except ValueError as exc:
            raise KeyError(f"mode {mode!r} is not present in this slice") from exc

    def mean(self, mode: ModeId) -> tuple[float, float]:
        """Return ``(⟨x⟩, ⟨p⟩)`` for one mode in this slice.

        Args:
            mode: Mode id present in :attr:`modes`.

        Returns:
            The mean vector entries for ``mode`` (xxpp, ħ=1). A coherent
            state |α⟩ has mean ``(√2 Re α, √2 Im α)``.

        Raises:
            KeyError: if the mode is not present in this slice.
        """

        index = self.mode_index(mode)
        return (float(self.state.rbar[index]), float(self.state.rbar[index + len(self.modes)]))

    def covariance(self, modes: Sequence[ModeId] | None = None) -> np.ndarray:
        """Return the covariance matrix of selected modes.

        Args:
            modes: Optional sequence of modes in the desired order. ``None``
                returns a copy of the full covariance.

        Returns:
            A ``2k × 2k`` covariance matrix in xxpp order (x block then p
            block) for ``k`` requested modes, or the full ``state.V`` copy.

        Raises:
            KeyError: if any requested mode is not present in this slice.
        """

        if modes is None:
            return self.state.V.copy()
        indices = [self.mode_index(mode) for mode in modes]
        m = len(self.modes)
        idx = indices + [i + m for i in indices]
        return self.state.V[np.ix_(idx, idx)]


@dataclass(frozen=True)
class EventLog:
    """Structured event log entry (production, arrival, consumption, ...).

    Attributes:
        action: Stable action token: ``produce``, ``arrive``, ``consume``,
            ``measure``, ``delay_write``, ``keep`` or ``discard``.
        slot: Absolute slot in which the action happened.
        instance: Device instance id (empty when not applicable).
        port: Port name (empty when not applicable).
        key: Event key of the relevant output or record.
        mode: Stable mode id involved in the action.
        due_slot: Scheduled arrival slot for delay writes and arrivals.
        detail: Optional free-form diagnostic text.
    """

    action: str
    slot: int
    instance: str = ""
    port: str = ""
    key: EventKey | None = None
    mode: ModeId | None = None
    due_slot: int | None = None
    detail: str = ""


@dataclass
class RunResult:
    """Common result shape for expanded and step execution.

    Attributes:
        plan_version: Fingerprint of the compiled plan.
        config_version: Fingerprint of the bound configuration.
        config: The validated configuration used for the run.
        slices: Observation cuts keyed by ``(slot, stage)``.
        readouts: All measurement records committed in the run.
        final_state: Final :class:`TdmState` of a finite-window run.
        logs: Ordered structured event log entries.
        metrics: Run metrics; expanded runs include memory preflight estimates.
    """

    plan_version: str
    config_version: str
    config: RunConfig
    slices: Mapping[tuple[int, str], Slice]
    readouts: Mapping[EventKey, float | complex]
    final_state: TdmState
    logs: tuple[EventLog, ...]
    metrics: Mapping[str, Any]

    def slice(self, slot: int, stage: str) -> Slice:
        """Return the observation slice at a slot/stage pair.

        Args:
            slot: Absolute slot.
            stage: Observation stage name.

        Returns:
            The stored :class:`Slice`.

        Raises:
            KeyError: if that cut was not observed.
        """

        return self.slices[(slot, stage)]


def _is_text(value: Any) -> bool:
    return isinstance(value, (str, bytes, bytearray))


def _validate_input_state(value: InputState) -> None:
    if not isinstance(value, InputState):
        raise RunError(f"input override must be InputState, got {type(value).__name__}")
    if value.kind == "vacuum":
        return
    if value.kind == "coherent":
        if _is_text(value.alpha):
            raise RunError("coherent input alpha must be a complex number")
        try:
            alpha = complex(value.alpha)
        except (AttributeError, OverflowError, TypeError, ValueError) as exc:
            raise RunError("coherent input alpha must be a complex number") from exc
        if not (math.isfinite(alpha.real) and math.isfinite(alpha.imag)):
            raise RunError("coherent input alpha must be finite")
        return
    if value.kind == "squeezed":
        if _is_text(value.r) or _is_text(value.phi):
            raise RunError("squeezed input r and phi must be real numbers")
        try:
            r = float(value.r)
            phi = float(value.phi)
        except (AttributeError, OverflowError, TypeError, ValueError) as exc:
            raise RunError("squeezed input r and phi must be real numbers") from exc
        if not (math.isfinite(r) and math.isfinite(phi)):
            raise RunError("squeezed input parameters must be finite")
        return
    raise RunError(f"unsupported input state kind {value.kind!r}")


def _validate_override(source: str, override: Any) -> None:
    if isinstance(override, Mapping):
        for slot, value in override.items():
            if not is_int(slot) or slot < 0:
                raise RunError(f"{source}: input slot must be a non-negative integer")
            if value is not None:
                _validate_input_state(value)
    elif isinstance(override, Sequence) and not isinstance(
        override, (str, bytes, bytearray)
    ):
        for value in override:
            if value is not None:
                _validate_input_state(value)
    else:
        raise RunError(f"{source}: input override must be a mapping or sequence")


def validate_config(plan: Plan, config: RunConfig) -> None:
    """Validate a config against a plan without executing anything.

    Checks the measurement mode, integer seed/repeat/budget, observation
    stages, input override containers/slots/``InputState`` values, readout
    keys and finite complex values, and rejects unknown sources.

    Args:
        plan: Compiled plan whose sources are the allowed override keys.
        config: Configuration snapshot to validate.

    Returns:
        ``None``.

    Raises:
        RunError: for any invalid mode, scalar, container, source, slot,
            observation stage, input state or readout value.
    """

    if config.measurement_mode not in ("sample", "replay", "mean"):
        raise RunError(f"unknown measurement_mode {config.measurement_mode!r}")
    if config.gate_impl not in ("dense", "local"):
        raise RunError(f"unknown gate_impl {config.gate_impl!r}")
    if config.history not in ("full", "bounded"):
        raise RunError(f"unknown history policy {config.history!r}")
    if config.check_policy not in ("strict", "slot"):
        raise RunError(f"unknown check_policy {config.check_policy!r}")
    if not is_int(config.seed):
        raise RunError("seed must be an integer")
    if not is_int(config.repeat) or config.repeat < 0:
        raise RunError("repeat must be a non-negative integer")
    if config.budget_bytes is not None and (
        not is_int(config.budget_bytes) or config.budget_bytes < 0
    ):
        raise RunError("budget_bytes must be a non-negative integer or None")
    if config.processes is not None:
        # Local import: processes -> measurement -> config would cycle at module load.
        from cvsim.tdm.processes import ProcessError, validate_process_spec

        try:
            validate_process_spec(config.processes)
        except ProcessError as exc:
            raise RunError(f"invalid processes: {exc}") from exc
    if not isinstance(config.inputs, Mapping):
        raise RunError("inputs must be a mapping")
    if not isinstance(config.readouts, Mapping):
        raise RunError("readouts must be a mapping")
    for stage in config.observe:
        if stage not in OBSERVATION_STAGES:
            raise RunError(f"unknown observation stage {stage!r}")
    if config.history == "bounded":
        if config.observe:
            raise RunError(
                "bounded history requires observe=(); observation slices would "
                "retain growing history"
            )
        if plan.feedforward:
            raise RunError(
                "bounded history does not support readout feed-forward / adaptive "
                "history; use history='full'"
            )
        keep_events = [event.instance for event in plan.events if event.kind == "keep"]
        if keep_events:
            raise RunError(
                "bounded history does not support keep terminal "
                f"{keep_events[0]!r}; retained outputs grow without bound"
            )
    for source, override in config.inputs.items():
        if source not in plan.source_defaults:
            raise RunError(f"input override references unknown source {source!r}")
        _validate_override(source, override)
    for key, readout_value in config.readouts.items():
        if not isinstance(key, EventKey):
            raise RunError("readout keys must be EventKey instances")
        if not is_int(key.slot) or key.slot < 0:
            raise RunError("readout slot must be a non-negative integer")
        try:
            readout = complex(readout_value)
        except (AttributeError, OverflowError, TypeError, ValueError) as exc:
            raise RunError("readout values must be complex numbers") from exc
        if not (math.isfinite(readout.real) and math.isfinite(readout.imag)):
            raise RunError("readout values must be finite")


def input_for(
    plan: Plan,
    config: RunConfig,
    source: str,
    slot: int,
    *,
    drain_from: int | None = None,
) -> InputState:
    """Resolve one source's input at an absolute slot.

    Args:
        plan: Compiled plan providing ``source_defaults``.
        config: Run configuration with optional per-source overrides.
        source: Source instance id.
        slot: Absolute slot.
        drain_from: Optional exclusive slot from which vacuum is forced;
            when ``slot >= drain_from`` the result is vacuum.

    Returns:
        The per-slot :class:`InputState`: vacuum during drain, otherwise the
        override (mapping by slot or sequence by index) or the plan default
        when missing/``None``.

    Raises:
        KeyError: if ``source`` has no default in the plan.
    """

    if drain_from is not None and slot >= drain_from:
        return InputState.vacuum()
    default = plan.source_defaults[source]
    override = config.inputs.get(source)
    if override is None:
        return default
    if isinstance(override, Mapping):
        value = override.get(slot)
    else:
        value = override[slot] if 0 <= slot < len(override) else None
    return default if value is None else value


def _canonical_input(state: InputState) -> dict[str, Any]:
    return {
        "kind": state.kind,
        "alpha": [state.alpha.real, state.alpha.imag],
        "r": state.r,
        "phi": state.phi,
    }


def _canonical_override(override: InputOverride) -> Any:
    if isinstance(override, Mapping):
        return {
            "mapping": [
                [int(slot), None if value is None else _canonical_input(value)]
                for slot, value in sorted(override.items())
            ]
        }
    return {
        "sequence": [
            None if value is None else _canonical_input(value) for value in override
        ]
    }


def config_fingerprint(plan: Plan, config: RunConfig) -> str:
    """Return a stable hash of the plan version and execution configuration.

    The digest includes the plan fingerprint, measurement mode, seed, repeat,
    memory budget, observation stages, canonical per-source inputs and sorted
    readout records. Equivalent mapping/sequence overrides produce the same
    digest.

    Args:
        plan: Compiled plan providing ``version``.
        config: Run configuration.

    Returns:
        Lowercase hexadecimal SHA-256 digest.

    Raises:
        TypeError: if the configuration contains containers or values that
            cannot be canonicalized.
        ValueError: if a value cannot be converted to the expected number.
    """

    processes_block: dict[str, Any] = {}
    if config.processes is not None:
        # Local import: processes -> measurement -> config would cycle at module load.
        from cvsim.tdm.processes import validate_process_spec

        processes_block["processes"] = hashlib.sha256(
            json.dumps(
                validate_process_spec(config.processes),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
    data = {
        "plan_version": plan.version,
        "measurement_mode": config.measurement_mode,
        "seed": config.seed,
        "repeat": config.repeat,
        "budget_bytes": config.budget_bytes,
        "observe": list(config.observe),
        "gate_impl": config.gate_impl,
        "history": config.history,
        "check_policy": config.check_policy,
        **processes_block,
        "inputs": {
            source: _canonical_override(override)
            for source, override in sorted(config.inputs.items())
        },
        "readouts": [
            [
                key.instance,
                key.port,
                key.slot,
                key.op,
                [complex(value).real, complex(value).imag],
            ]
            for key, value in sorted(
                config.readouts.items(),
                key=lambda item: (
                    item[0].instance,
                    item[0].port,
                    item[0].slot,
                    item[0].op,
                ),
            )
        ],
    }
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
