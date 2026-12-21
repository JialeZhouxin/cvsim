"""Declarative port network model for the P1 TDM kernel.

The model is deliberately small: immutable instances, named ports, explicit
connections and a single orthogonal discrete time basis.  Physical execution
lives in ``compiler.py``, ``expanded.py`` and ``runtime.py``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from cvsim.tdm._validation import is_finite_complex, is_finite_real, is_int
from cvsim.tdm.errors import (
    NetworkError,
    TdmError,
    UnsupportedDeviceError,
)

DEFAULT_BASIS = "discrete_orthogonal"

SOURCE_KINDS = frozenset({"coherent", "squeezed", "vacuum"})
OPTICAL_GATE_KINDS = frozenset({"beamsplitter", "phase", "displace", "loss"})
MEASUREMENT_KINDS = frozenset({"homodyne", "heterodyne"})
TERMINAL_KINDS = frozenset({"keep", "discard"})
SUPPORTED_DEVICE_KINDS = (
    SOURCE_KINDS | OPTICAL_GATE_KINDS | MEASUREMENT_KINDS | TERMINAL_KINDS | {"delay"}
)
CONTROL_PARAMS = {
    "beamsplitter": ("theta", "phi"),
    "phase": ("theta",),
    "displace": ("alpha",),
    "homodyne": ("phi",),
}


@dataclass(frozen=True, order=True)
class EventKey:
    """Stable event identity: instance, port, absolute slot, operation.

    Attributes:
        instance: Device instance id.
        port: Port name on that instance.
        slot: Absolute integer time slot.
        op: Operation/device kind producing the event.
    """

    instance: str
    port: str
    slot: int
    op: str


# A mode is identified by the event that produced it.  Delay moves this
# reference but never creates a new identity.
ModeId = EventKey


@dataclass(frozen=True)
class BasisSpec:
    """Declared orthogonal discrete time-mode basis.

    P1 accepts only ``kind="discrete"``, ``orthogonal=True`` and exactly one
    window ``(0, 1)`` per slot.

    Attributes:
        name: Basis name referenced by optical ports.
        kind: Time-mode kind; P1 requires ``"discrete"``.
        orthogonal: Whether slot windows are orthogonal; must be ``True``.
        windows: Half-open slot windows; P1 requires ``((0, 1),)``.
        period_s: Optional slot period; when set it must match the network clock.
    """

    name: str = DEFAULT_BASIS
    kind: str = "discrete"
    orthogonal: bool = True
    windows: tuple[tuple[int, int], ...] = ((0, 1),)
    period_s: float | None = None


@dataclass(frozen=True)
class PortSpec:
    """Named port with direction, signal kind and input basis.

    Attributes:
        name: Port name, unique within its instance.
        direction: ``"in"`` or ``"out"``.
        signal: ``"optical"`` or ``"classical"``.
        basis: Optical time-basis name; must be ``None`` for classical ports.
    """

    name: str
    direction: Literal["in", "out"]
    signal: Literal["optical", "classical"]
    basis: str | None = None


@dataclass(frozen=True)
class ReadoutRef:
    """Classical readout bound to a controllable parameter.

    The resolved parameter value is ``gain * readout + offset``.
    ``visible_after`` is the number of slots after the source readout before a
    controller may read it.  ``control_delay`` is the additional number of
    slots before the resulting instruction takes effect.  The source slot for
    target slot ``k`` is ``k - (visible_after + control_delay)``.  For total
    delay zero the source event must be strictly earlier in the same slot.

    Attributes:
        instance: Source instance id providing a classical output.
        port: Source classical output port; ``None``/empty selects the unique one.
        gain: Finite real multiplier applied to the readout.
        offset: Finite real offset added after scaling.
        visible_after: Non-negative integer controller visibility latency (slots).
        control_delay: Non-negative integer instruction latency (slots).
        initial: Finite real value used when the source slot is negative;
            required for cross-slot bindings.
    """

    instance: str
    port: str | None = None
    gain: float = 1.0
    offset: float = 0.0
    visible_after: int = 0
    control_delay: int = 0
    initial: float | None = None

    @property
    def total_delay(self) -> int:
        """Controller latency in slots.

        Returns:
            ``visible_after + control_delay``.
        """

        return self.visible_after + self.control_delay


@dataclass(frozen=True)
class InputState:
    """One independent per-slot optical input state.

    Attributes:
        kind: ``"vacuum"``, ``"coherent"`` or ``"squeezed"``.
        alpha: Coherent amplitude for ``kind="coherent"``.
        r: Squeezing parameter for ``kind="squeezed"``.
        phi: Squeezing angle (radians) for ``kind="squeezed"``.
    """

    kind: str
    alpha: complex = 0j
    r: float = 0.0
    phi: float = 0.0

    @classmethod
    def vacuum(cls) -> InputState:
        """Return a vacuum input state.

        Returns:
            A new :class:`InputState` of kind ``"vacuum"``.
        """

        return cls(kind="vacuum")

    @classmethod
    def coherent(cls, alpha: complex) -> InputState:
        """Return a coherent state |α⟩ with complex amplitude ``alpha``.

        Args:
            alpha: Complex amplitude; converted with ``complex(alpha)``.

        Returns:
            A new :class:`InputState` of kind ``"coherent"``.

        Raises:
            TypeError: if ``alpha`` cannot be converted to ``complex``.
            ValueError: if the conversion fails.
        """

        return cls(kind="coherent", alpha=complex(alpha))

    @classmethod
    def squeezed(cls, r: float, phi: float = 0.0) -> InputState:
        """Return a squeezed-vacuum state S(r, φ)=R(φ)S(r)R(−φ).

        Args:
            r: Squeezing parameter.
            phi: Squeezing angle in radians (default 0).

        Returns:
            A new :class:`InputState` of kind ``"squeezed"``.

        Raises:
            TypeError: if ``r`` or ``phi`` cannot be converted to ``float``.
            ValueError: if the conversion fails.
        """

        return cls(kind="squeezed", r=float(r), phi=float(phi))


@dataclass(frozen=True)
class Instance:
    """Immutable device instance declaration.

    A mapping ``params`` is snapshotted into a read-only mapping. A non-mapping
    value is kept as-is so :func:`validate_network` can report the structured
    ``invalid_params`` error. ``direct_dependencies`` is normalized to a tuple.

    Attributes:
        id: Non-empty unique instance identifier.
        kind: Device kind token (``coherent``, ``beamsplitter``, ...).
        ports: Declared :class:`PortSpec` entries.
        params: Device parameters; a mapping is snapshotted read-only.
        direct_dependencies: Explicit ``(input_port, output_port)`` instantaneous
            dependency pairs for declaration-only devices such as ``filter``.
    """

    id: str
    kind: str
    ports: tuple[PortSpec, ...]
    params: Mapping[str, Any] = field(default_factory=dict)
    direct_dependencies: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.params, Mapping):
            object.__setattr__(self, "params", MappingProxyType(dict(self.params)))
        object.__setattr__(self, "direct_dependencies", tuple(self.direct_dependencies))


@dataclass(frozen=True)
class Connection:
    """Directed connection between named ports.

    Attributes:
        source: ``(instance_id, port_name)`` of an output port.
        target: ``(instance_id, port_name)`` of an input port.
    """

    source: tuple[str, str]
    target: tuple[str, str]


@dataclass(frozen=True)
class Network:
    """Port network declaration.

    ``instances``, ``connections`` and ``bases`` are snapshotted to tuples.

    Attributes:
        instances: Device instances in declaration order.
        connections: Directed optical/classical connections.
        clock_period_s: Slot period in seconds; must be positive and finite.
        bases: Declared orthogonal discrete time bases.
        name: Optional human-readable label included in the fingerprint.
    """

    instances: tuple[Instance, ...]
    connections: tuple[Connection, ...]
    clock_period_s: float = 40e-9
    bases: tuple[BasisSpec, ...] = (BasisSpec(),)
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "instances", tuple(self.instances))
        object.__setattr__(self, "connections", tuple(self.connections))
        object.__setattr__(self, "bases", tuple(self.bases))


def _in(name: str, *, basis: str = DEFAULT_BASIS) -> PortSpec:
    return PortSpec(name=name, direction="in", signal="optical", basis=basis)


def _out(name: str, *, basis: str = DEFAULT_BASIS) -> PortSpec:
    return PortSpec(name=name, direction="out", signal="optical", basis=basis)


def _classical_out(name: str = "out") -> PortSpec:
    return PortSpec(name=name, direction="out", signal="classical", basis=None)


def _classical_in(name: str) -> PortSpec:
    return PortSpec(name=name, direction="in", signal="classical", basis=None)


def coherent_source(id: str, alpha: complex, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare a coherent source with one optical output ``out``.

    The emitted single-mode state is |α⟩ with mean ⟨x⟩=√2 Re α and
    ⟨p⟩=√2 Im α (ħ=1, xxpp).

    Args:
        id: Unique instance identifier.
        alpha: Complex coherent amplitude.
        basis: Optical time-basis name (default :data:`DEFAULT_BASIS`).

    Returns:
        A coherent-source :class:`Instance`.

    Raises:
        TypeError: if ``alpha`` cannot be converted to ``complex``.
        ValueError: if the conversion fails.
    """

    return Instance(
        id=id,
        kind="coherent",
        ports=(_out("out", basis=basis),),
        params={"alpha": complex(alpha)},
    )


def squeezed_source(
    id: str, r: float, phi: float = 0.0, *, basis: str = DEFAULT_BASIS
) -> Instance:
    """Declare a squeezed-vacuum source with one optical output ``out``.

    Uses the convention S(r, φ)=R(φ)S(r)R(−φ) of
    :meth:`cvsim.gaussian.state.GaussianState.squeezed`.

    Args:
        id: Unique instance identifier.
        r: Squeezing parameter.
        phi: Squeezing angle in radians (default 0).
        basis: Optical time-basis name.

    Returns:
        A squeezed-source :class:`Instance`.

    Raises:
        TypeError: if ``r`` or ``phi`` cannot be converted to ``float``.
        ValueError: if the conversion fails.
    """

    return Instance(
        id=id,
        kind="squeezed",
        ports=(_out("out", basis=basis),),
        params={"r": float(r), "phi": float(phi)},
    )


def vacuum_source(id: str, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare a vacuum source with one optical output ``out``.

    Args:
        id: Unique instance identifier.
        basis: Optical time-basis name.

    Returns:
        A vacuum-source :class:`Instance`.
    """

    return Instance(id=id, kind="vacuum", ports=(_out("out", basis=basis),), params={})


def beamsplitter(
    id: str,
    theta: float | ReadoutRef,
    phi: float | ReadoutRef = 0.0,
    *,
    basis: str = DEFAULT_BASIS,
) -> Instance:
    """Declare a two-mode beamsplitter with canonical optical ports.

    Ports are ``in0``/``in1`` and ``out0``/``out1``. In mode space the gate uses
    the convention of :func:`cvsim.symplectic.S_beamsplitter`:
    ``out0 = cos θ in0 + e^{iφ} sin θ in1``,
    ``out1 = -e^{-iφ} sin θ in0 + cos θ in1`` (matrix
    ``U = [[cos θ, e^{iφ} sin θ], [-e^{-iφ} sin θ, cos θ]]`` on
    ``(in0, in1)``), embedded in xxpp as
    ``S = [[Re U, -Im U], [Im U, Re U]]``. For ``θ = -π/4`` and ``φ = 0``:
    ``out0 = (in0 - in1)/√2`` and ``out1 = (in0 + in1)/√2``.

    Args:
        id: Unique instance identifier.
        theta: Mixing angle in radians, or a :class:`ReadoutRef`.
        phi: Relative phase in radians, or a :class:`ReadoutRef`.
        basis: Optical time-basis name.

    Returns:
        A beamsplitter :class:`Instance`.
    """

    return Instance(
        id=id,
        kind="beamsplitter",
        ports=(
            _in("in0", basis=basis),
            _in("in1", basis=basis),
            _out("out0", basis=basis),
            _out("out1", basis=basis),
        ),
        params={"theta": theta, "phi": phi},
    )


def phase_shifter(id: str, theta: float | ReadoutRef, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare a single-mode phase shifter.

    Applies the rotation R(θ) of :func:`cvsim.symplectic.S_phase` on mode
    ``in`` → ``out``: ``a → e^{iθ} a``, i.e. x→x cos θ − p sin θ and
    p→p cos θ + x sin θ.

    Args:
        id: Unique instance identifier.
        theta: Phase angle in radians, or a :class:`ReadoutRef`.
        basis: Optical time-basis name.

    Returns:
        A phase-shifter :class:`Instance`.
    """

    return Instance(
        id=id,
        kind="phase",
        ports=(_in("in", basis=basis), _out("out", basis=basis)),
        params={"theta": theta},
    )


def displacement(
    id: str, alpha: complex | ReadoutRef, *, basis: str = DEFAULT_BASIS
) -> Instance:
    """Declare a single-mode displacement D(α).

    Adds ``√2 Re α`` to x and ``√2 Im α`` to p on mode ``in`` → ``out``
    (ħ=1, xxpp; :func:`cvsim.symplectic.d_displace`).

    Args:
        id: Unique instance identifier.
        alpha: Complex displacement amplitude, or a :class:`ReadoutRef`.
        basis: Optical time-basis name.

    Returns:
        A displacement :class:`Instance`.
    """

    return Instance(
        id=id,
        kind="displace",
        ports=(_in("in", basis=basis), _out("out", basis=basis)),
        params={"alpha": alpha},
    )


def loss(id: str, T: float, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare a pure-loss channel with transmissivity ``T``.

    Uses :func:`cvsim.gaussian.channels.loss` with a vacuum environment
    (``nbar=0``): per mode ``X = √T I₂`` and ``Y = (1−T) I₂/2``. The
    parameter must lie in ``[0, 1]``; :func:`validate_network` checks it.

    Args:
        id: Unique instance identifier.
        T: Transmissivity in ``[0, 1]``.
        basis: Optical time-basis name.

    Returns:
        A loss :class:`Instance`.

    Raises:
        TypeError: if ``T`` cannot be converted to ``float``.
        ValueError: if the conversion fails.
    """

    return Instance(
        id=id,
        kind="loss",
        ports=(_in("in", basis=basis), _out("out", basis=basis)),
        params={"T": float(T)},
    )


def delay(id: str, d: int, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare an integer-slot delay line.

    Output emitted at absolute slot ``k`` is the input written at slot
    ``k - d``; the initial ``d`` slots come from independent vacuum modes.
    The delay must be a positive integer and is validated later; it only
    changes arrival time (no extra phase or loss).

    Args:
        id: Unique instance identifier.
        d: Positive integer delay in clock slots.
        basis: Optical time-basis name.

    Returns:
        A delay :class:`Instance`.
    """

    return Instance(
        id=id,
        kind="delay",
        ports=(_in("in", basis=basis), _out("out", basis=basis)),
        params={"d": d},
    )


def homodyne(id: str, phi: float | ReadoutRef = 0.0, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare an ideal homodyne measurement with real outcome.

    Measures the quadrature ``x_φ = x cos φ + p sin φ`` and conditions through
    :func:`cvsim.gaussian.observables.homodyne_condition`. That function leaves
    a singular measured mode, so TDM removes the mode exactly once after
    conditioning (see :meth:`TdmState.condition_homodyne`).

    Args:
        id: Unique instance identifier.
        phi: Measurement angle in radians, or a :class:`ReadoutRef`.
        basis: Optical time-basis name.

    Returns:
        A homodyne :class:`Instance` with optical input ``in`` and classical
        output ``out``.
    """

    return Instance(
        id=id,
        kind="homodyne",
        ports=(_in("in", basis=basis), _classical_out("out")),
        params={"phi": phi},
    )


def heterodyne(id: str, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare an ideal heterodyne measurement with complex outcome β.

    Conditions through :func:`cvsim.gaussian.observables.heterodyne_condition`
    with the dual-quadrature POVM ``|β⟩⟨β|/π``, where ``β = (x + i p)/√2``.
    That function already removes the measured mode; TDM records the deletion
    once (see :meth:`TdmState.condition_heterodyne`).

    Args:
        id: Unique instance identifier.
        basis: Optical time-basis name.

    Returns:
        A heterodyne :class:`Instance` with optical input ``in`` and classical
        output ``out``.
    """

    return Instance(
        id=id,
        kind="heterodyne",
        ports=(_in("in", basis=basis), _classical_out("out")),
        params={},
    )


def keep(id: str, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare a terminal that keeps its input mode in the joint state.

    Args:
        id: Unique instance identifier.
        basis: Optical time-basis name.

    Returns:
        A keep :class:`Instance` with optical input ``in``.
    """

    return Instance(id=id, kind="keep", ports=(_in("in", basis=basis),), params={})


def discard(id: str, *, basis: str = DEFAULT_BASIS) -> Instance:
    """Declare a terminal that traces out (discards) its input mode.

    Args:
        id: Unique instance identifier.
        basis: Optical time-basis name.

    Returns:
        A discard :class:`Instance` with optical input ``in``.
    """

    return Instance(id=id, kind="discard", ports=(_in("in", basis=basis),), params={})


def filter_instance(id: str, b0: float, a1: float = 0.5) -> Instance:
    """Classical filter declaration y_k = b0*x_k + a1*y_{k-1}.

    This is a *declaration* device used to test causal dependency checking.
    P1 has no numeric filter execution; ``compile_network`` rejects it.
    Direct dependency ``x -> y`` is declared only when ``b0 != 0``.

    Args:
        id: Unique instance identifier.
        b0: Direct-path gain; non-zero adds the instantaneous ``x -> y`` edge.
        a1: Recursive gain (default 0.5); P1 does not execute it.

    Returns:
        A filter :class:`Instance` with classical ports ``x`` and ``y``.

    Raises:
        TypeError: if ``b0`` or ``a1`` cannot be converted to ``float``.
        ValueError: if the conversion fails.
    """

    direct = (("x", "y"),) if float(b0) != 0.0 else ()
    return Instance(
        id=id,
        kind="filter",
        ports=(_classical_in("x"), _classical_out("y")),
        params={"b0": float(b0), "a1": float(a1)},
        direct_dependencies=direct,
    )


def input_from_instance(instance: Instance) -> InputState:
    """Return the default per-slot input state of a source instance.

    Args:
        instance: A source instance of kind ``coherent``, ``squeezed`` or
            ``vacuum``. Other kinds are rejected.

    Returns:
        The corresponding :class:`InputState`; coherent states carry
        ⟨x⟩=√2 Re α and ⟨p⟩=√2 Im α, squeezed states use
        S(r, φ)=R(φ)S(r)R(−φ).

    Raises:
        TdmError: if ``instance.kind`` is not a source kind.
        KeyError: if a source instance is missing a required parameter.
    """

    if instance.kind == "coherent":
        return InputState.coherent(instance.params["alpha"])
    if instance.kind == "squeezed":
        return InputState.squeezed(instance.params["r"], instance.params["phi"])
    if instance.kind == "vacuum":
        return InputState.vacuum()
    raise TdmError(f"instance {instance.id!r} is not a source")


def coherent_input_from_reference(
    reference: Any,
    *,
    window_s: float | None = None,
    time_basis: Any = None,
    window: Any = None,
    frequency_hz: float | None = None,
    wavelength_m: float | None = None,
    require_known_coherent: bool = True,
) -> InputState:
    """Promote an explicit known coherent reference field to a network input.

    Requires a declared coherent state and an explicit effective temporal mode
    (``window_s``/``time_basis``/``window``); mean-field recovery from power
    alone, unknown fluctuations or external entanglement is rejected.
    """

    from cvsim.tdm.reference_field import coherent_mode_from_reference

    mode = coherent_mode_from_reference(
        reference,
        window_s=window_s,
        time_basis=time_basis,
        window=window,
        frequency_hz=frequency_hz,
        wavelength_m=wavelength_m,
        require_known_coherent=require_known_coherent,
    )
    return InputState.coherent(mode.amplitude)


def input_from_reference(
    reference: Any,
    *,
    window_s: float | None = None,
    time_basis: Any = None,
    window: Any = None,
    frequency_hz: float | None = None,
    wavelength_m: float | None = None,
    require_known_coherent: bool = True,
) -> InputState:
    """Alias of :func:`coherent_input_from_reference` for network inputs."""

    return coherent_input_from_reference(
        reference,
        window_s=window_s,
        time_basis=time_basis,
        window=window,
        frequency_hz=frequency_hz,
        wavelength_m=wavelength_m,
        require_known_coherent=require_known_coherent,
    )


def validate_readout_ref(ref: ReadoutRef, *, target: Instance, param: str) -> None:
    """Validate the scalar domains of one readout binding.

    Visibility and control latency must be non-negative integers; gain, offset
    and an optional initial value must be finite real numbers. The compiler
    additionally requires an explicit ``initial`` when ``total_delay > 0``.

    Args:
        ref: Readout binding attached to a controllable parameter.
        target: Instance that declares the binding (used in error details).
        param: Controllable parameter name (used in error details).

    Returns:
        ``None``.

    Raises:
        NetworkError: with reason ``invalid_readout_visibility``,
            ``invalid_control_delay``, ``invalid_readout_scale`` or
            ``invalid_readout_initial``.
    """

    if not is_int(ref.visible_after) or ref.visible_after < 0:
        raise NetworkError(
            f"{target.id}.{param}: visible_after must be a non-negative integer",
            instance=target.id,
            port=param,
            reason="invalid_readout_visibility",
        )
    if not is_int(ref.control_delay) or ref.control_delay < 0:
        raise NetworkError(
            f"{target.id}.{param}: control_delay must be a non-negative integer",
            instance=target.id,
            port=param,
            reason="invalid_control_delay",
        )
    if not is_finite_real(ref.gain) or not is_finite_real(ref.offset):
        raise NetworkError(
            f"{target.id}.{param}: readout gain/offset must be finite real numbers",
            instance=target.id,
            port=param,
            reason="invalid_readout_scale",
        )
    if ref.initial is not None and not is_finite_real(ref.initial):
        raise NetworkError(
            f"{target.id}.{param}: readout initial value must be finite or None",
            instance=target.id,
            port=param,
            reason="invalid_readout_initial",
        )


def _expected_port_set(kind: str) -> set[tuple[str, str, str]] | None:
    sets = {
        "coherent": {("out", "out", "optical")},
        "squeezed": {("out", "out", "optical")},
        "vacuum": {("out", "out", "optical")},
        "beamsplitter": {
            ("in0", "in", "optical"),
            ("in1", "in", "optical"),
            ("out0", "out", "optical"),
            ("out1", "out", "optical"),
        },
        "phase": {("in", "in", "optical"), ("out", "out", "optical")},
        "displace": {("in", "in", "optical"), ("out", "out", "optical")},
        "loss": {("in", "in", "optical"), ("out", "out", "optical")},
        "delay": {("in", "in", "optical"), ("out", "out", "optical")},
        "homodyne": {("in", "in", "optical"), ("out", "out", "classical")},
        "heterodyne": {("in", "in", "optical"), ("out", "out", "classical")},
        "keep": {("in", "in", "optical")},
        "discard": {("in", "in", "optical")},
    }
    return sets.get(kind)


def _validate_control_param(value: Any, *, kind: str, param: str, target: Instance) -> None:
    if isinstance(value, ReadoutRef):
        validate_readout_ref(value, target=target, param=param)
        return
    if kind == "displace" and param == "alpha":
        if not is_finite_complex(value):
            raise NetworkError(
                f"{target.id}.{param}: alpha must be a finite complex number or ReadoutRef",
                instance=target.id,
                port=param,
                reason="invalid_parameter",
            )
        return
    if not is_finite_real(value):
        raise NetworkError(
            f"{target.id}.{param}: expected a finite real number or ReadoutRef",
            instance=target.id,
            port=param,
            reason="invalid_parameter",
        )


def _validate_instance_params(instance: Instance) -> None:
    kind = instance.kind
    params = instance.params
    if not isinstance(params, Mapping):
        raise NetworkError(
            f"{instance.id}: params must be a mapping",
            instance=instance.id,
            reason="invalid_params",
        )

    required: dict[str, set[str]] = {
        "coherent": {"alpha"},
        "squeezed": {"r", "phi"},
        "vacuum": set(),
        "beamsplitter": {"theta", "phi"},
        "phase": {"theta"},
        "displace": {"alpha"},
        "loss": {"T"},
        "delay": {"d"},
        "homodyne": {"phi"},
        "heterodyne": set(),
        "keep": set(),
        "discard": set(),
    }
    if kind not in required:
        return
    allowed = required[kind]
    extra = sorted(set(params) - allowed)
    if extra:
        name = extra[0]
        raise NetworkError(
            f"{instance.id}.{name}: unsupported parameter for {kind}",
            instance=instance.id,
            port=name,
            reason="unsupported_parameter",
        )
    missing = sorted(allowed - set(params))
    if missing:
        name = missing[0]
        raise NetworkError(
            f"{instance.id}.{name}: missing parameter for {kind}",
            instance=instance.id,
            port=name,
            reason="missing_parameter",
        )

    if kind == "coherent":
        if not is_finite_complex(params["alpha"]):
            raise NetworkError(
                f"{instance.id}.alpha must be a finite complex number",
                instance=instance.id,
                port="alpha",
                reason="invalid_parameter",
            )
    elif kind == "squeezed":
        for name in ("r", "phi"):
            if not is_finite_real(params[name]):
                raise NetworkError(
                    f"{instance.id}.{name} must be finite real",
                    instance=instance.id,
                    port=name,
                    reason="invalid_parameter",
                )
    elif kind in CONTROL_PARAMS:
        for name in CONTROL_PARAMS[kind]:
            if name in params:
                _validate_control_param(params[name], kind=kind, param=name, target=instance)
    elif kind == "loss":
        value = params["T"]
        if not is_finite_real(value) or not 0.0 <= float(value) <= 1.0:
            raise NetworkError(
                f"{instance.id}.T must be a finite real number in [0, 1]",
                instance=instance.id,
                port="T",
                reason="invalid_parameter",
            )
    elif kind == "delay":
        value = params["d"]
        if not is_int(value) or value < 1:
            raise NetworkError(
                f"{instance.id}.d must be a positive integer, got {value!r}",
                instance=instance.id,
                port="d",
                reason="invalid_delay",
            )


def _validate_bases(network: Network) -> dict[str, BasisSpec]:
    if not network.bases:
        raise NetworkError("network must declare at least one time basis", reason="missing_basis")
    clock = network.clock_period_s
    if not is_finite_real(clock) or float(clock) <= 0.0:
        raise NetworkError(
            "clock_period_s must be positive and finite",
            reason="invalid_clock_period",
        )
    out: dict[str, BasisSpec] = {}
    for basis in network.bases:
        if not isinstance(basis, BasisSpec) or not basis.name:
            raise NetworkError("basis name must be a non-empty string", reason="invalid_basis")
        if basis.name in out:
            raise NetworkError(
                f"duplicate basis {basis.name!r}", reason="duplicate_basis"
            )
        if basis.kind != "discrete":
            raise NetworkError(
                f"basis {basis.name!r}: P1 only accepts discrete orthogonal modes, "
                f"got kind={basis.kind!r}",
                reason="unsupported_basis_kind",
            )
        if not basis.orthogonal:
            raise NetworkError(
                f"basis {basis.name!r}: overlapping/non-orthogonal windows are not allowed",
                reason="non_orthogonal_basis",
            )
        if basis.period_s is not None:
            if not is_finite_real(basis.period_s) or float(basis.period_s) <= 0.0:
                raise NetworkError(
                    f"basis {basis.name!r}: period_s must be positive and finite",
                    reason="invalid_basis_period",
                )
            if not math.isclose(
                float(basis.period_s), float(clock), rel_tol=1e-12, abs_tol=1e-18
            ):
                raise NetworkError(
                    f"basis {basis.name!r}: period {basis.period_s} does not match "
                    f"network clock {clock}",
                    reason="basis_clock_mismatch",
                )
        if not basis.windows:
            raise NetworkError(
                f"basis {basis.name!r}: windows must not be empty",
                reason="invalid_window",
            )
        seen: set[tuple[int, int]] = set()
        for window in basis.windows:
            if (
                not isinstance(window, tuple)
                or len(window) != 2
                or not is_int(window[0])
                or not is_int(window[1])
                or window[0] < 0
                or window[0] >= window[1]
            ):
                raise NetworkError(
                    f"basis {basis.name!r}: invalid time window {window!r}",
                    reason="invalid_window",
                )
            if window in seen:
                raise NetworkError(
                    f"basis {basis.name!r}: duplicate time window {window!r}",
                    reason="duplicate_window",
                )
            for other in seen:
                if window[0] < other[1] and other[0] < window[1]:
                    raise NetworkError(
                        f"basis {basis.name!r}: overlapping time windows {other!r} and {window!r}",
                        reason="overlapping_windows",
                    )
            seen.add(window)
        if len(basis.windows) != 1 or basis.windows[0] != (0, 1):
            raise NetworkError(
                f"basis {basis.name!r}: P1 supports exactly one (0, 1) window per slot",
                reason="unsupported_time_window",
            )
        out[basis.name] = basis
    return out


def validate_network(network: Network, *, executable: bool = True) -> None:
    """Validate declarations, ports, connections and parameter domains.

    Checks unique instance/port ids, declared optical bases and clock period,
    exact port sets for supported devices, parameter names and scalar domains
    (finite angles/amplitudes, ``T`` in ``[0, 1]``, positive integer ``d``,
    readout-binding fields), and the connection rules: one driver per input,
    no implicit optical fan-out, matching signal/basis, and every optical
    output consumed. Error messages carry the failing instance, port and a
    stable ``reason`` token.

    Args:
        network: Declarative port network to inspect.
        executable: When ``True`` (default) reject devices P1 cannot execute
            (for example ``filter``) and validate device parameters. When
            ``False`` only structural/declaration checks run; this is used by
            :func:`check_causality`.

    Returns:
        ``None``.

    Raises:
        UnsupportedDeviceError: for a non-P1 device kind when ``executable``.
        NetworkError: for any invalid declaration, port, connection, basis or
            parameter value.
    """

    bases = _validate_bases(network)
    port_maps: dict[str, dict[str, PortSpec]] = {}
    seen_ids: set[str] = set()
    for inst in network.instances:
        if not isinstance(inst, Instance) or not inst.id:
            raise NetworkError("instance id must be a non-empty string", reason="invalid_instance")
        if inst.id in seen_ids:
            raise NetworkError(
                f"duplicate instance id {inst.id!r}",
                instance=inst.id,
                reason="duplicate_instance_id",
            )
        seen_ids.add(inst.id)
        if not inst.kind:
            raise NetworkError(
                f"{inst.id}: device kind must not be empty",
                instance=inst.id,
                reason="invalid_kind",
            )
        if executable and inst.kind not in SUPPORTED_DEVICE_KINDS:
            raise UnsupportedDeviceError(
                f"{inst.id}: device kind {inst.kind!r} is not executable in P1",
                instance=inst.id,
                reason="unsupported_device",
            )
        ports: dict[str, PortSpec] = {}
        for port in inst.ports:
            if not isinstance(port, PortSpec) or not port.name:
                raise NetworkError(
                    f"{inst.id}: port name must be a non-empty string",
                    instance=inst.id,
                    reason="invalid_port",
                )
            if port.name in ports:
                raise NetworkError(
                    f"{inst.id}: duplicate port {port.name!r}",
                    instance=inst.id,
                    port=port.name,
                    reason="duplicate_port",
                )
            if port.direction not in ("in", "out"):
                raise NetworkError(
                    f"{inst.id}.{port.name}: direction must be 'in' or 'out'",
                    instance=inst.id,
                    port=port.name,
                    reason="invalid_direction",
                )
            if port.signal not in ("optical", "classical"):
                raise NetworkError(
                    f"{inst.id}.{port.name}: signal must be 'optical' or 'classical'",
                    instance=inst.id,
                    port=port.name,
                    reason="invalid_signal",
                )
            if port.signal == "optical":
                if port.basis is None or port.basis not in bases:
                    raise NetworkError(
                        f"{inst.id}.{port.name}: optical port basis {port.basis!r} is not declared",
                        instance=inst.id,
                        port=port.name,
                        reason="missing_basis",
                    )
            elif port.basis is not None:
                raise NetworkError(
                    f"{inst.id}.{port.name}: classical port must not carry an optical basis",
                    instance=inst.id,
                    port=port.name,
                    reason="classical_basis_forbidden",
                )
            ports[port.name] = port
        expected = _expected_port_set(inst.kind)
        if executable and expected is not None:
            actual = {(p.name, p.direction, p.signal) for p in inst.ports}
            if actual != expected:
                raise NetworkError(
                    f"{inst.id}: ports do not match device kind {inst.kind!r}",
                    instance=inst.id,
                    reason="invalid_ports",
                )
        for in_port, out_port in inst.direct_dependencies:
            if in_port not in ports or ports[in_port].direction != "in":
                raise NetworkError(
                    f"{inst.id}: direct dependency input {in_port!r} is not an input port",
                    instance=inst.id,
                    port=in_port,
                    reason="invalid_dependency",
                )
            if out_port not in ports or ports[out_port].direction != "out":
                raise NetworkError(
                    f"{inst.id}: direct dependency output {out_port!r} is not an output port",
                    instance=inst.id,
                    port=out_port,
                    reason="invalid_dependency",
                )
        if executable:
            _validate_instance_params(inst)
        port_maps[inst.id] = ports

    incoming: dict[tuple[str, str], list[tuple[str, str]]] = {}
    outgoing: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for conn in network.connections:
        try:
            src_id, src_port_name = conn.source
            dst_id, dst_port_name = conn.target
        except (TypeError, ValueError) as exc:
            raise NetworkError(
                f"invalid connection {conn!r}",
                reason="invalid_connection",
            ) from exc
        if src_id not in port_maps:
            raise NetworkError(
                f"connection source instance {src_id!r} is not declared",
                instance=src_id,
                reason="missing_instance",
            )
        if dst_id not in port_maps:
            raise NetworkError(
                f"connection target instance {dst_id!r} is not declared",
                instance=dst_id,
                reason="missing_instance",
            )
        if src_port_name not in port_maps[src_id]:
            raise NetworkError(
                f"connection source port {src_id}.{src_port_name} is not declared",
                instance=src_id,
                port=src_port_name,
                reason="missing_port",
            )
        if dst_port_name not in port_maps[dst_id]:
            raise NetworkError(
                f"connection target port {dst_id}.{dst_port_name} is not declared",
                instance=dst_id,
                port=dst_port_name,
                reason="missing_port",
            )
        src_port = port_maps[src_id][src_port_name]
        dst_port = port_maps[dst_id][dst_port_name]
        if src_port.direction != "out":
            raise NetworkError(
                f"connection source {src_id}.{src_port_name} is not an output",
                instance=src_id,
                port=src_port_name,
                reason="direction_mismatch",
            )
        if dst_port.direction != "in":
            raise NetworkError(
                f"connection target {dst_id}.{dst_port_name} is not an input",
                instance=dst_id,
                port=dst_port_name,
                reason="direction_mismatch",
            )
        if src_port.signal != dst_port.signal:
            raise NetworkError(
                f"signal type mismatch: {src_id}.{src_port_name} ({src_port.signal}) "
                f"cannot drive {dst_id}.{dst_port_name} ({dst_port.signal})",
                instance=dst_id,
                port=dst_port_name,
                reason="signal_type_mismatch",
            )
        if src_port.signal == "optical" and src_port.basis != dst_port.basis:
            raise NetworkError(
                f"basis mismatch: {src_id}.{src_port_name} ({src_port.basis}) "
                f"cannot drive {dst_id}.{dst_port_name} ({dst_port.basis})",
                instance=dst_id,
                port=dst_port_name,
                reason="basis_mismatch",
            )
        outgoing.setdefault((src_id, src_port_name), []).append((dst_id, dst_port_name))
        incoming.setdefault((dst_id, dst_port_name), []).append((src_id, src_port_name))

    sorted_instances = sorted(network.instances, key=lambda inst: inst.id)
    for inst in sorted_instances:
        for port_name in sorted(port_maps[inst.id]):
            port = port_maps[inst.id][port_name]
            if port.direction != "in":
                continue
            drivers = incoming.get((inst.id, port_name), [])
            if len(drivers) == 0:
                raise NetworkError(
                    f"{inst.id}.{port_name}: missing input connection",
                    instance=inst.id,
                    port=port_name,
                    reason="missing_input",
                )
            if len(drivers) > 1:
                raise NetworkError(
                    f"{inst.id}.{port_name}: duplicate drive from {drivers!r}",
                    instance=inst.id,
                    port=port_name,
                    reason="duplicate_drive",
                )
    for inst in sorted_instances:
        for port_name in sorted(port_maps[inst.id]):
            port = port_maps[inst.id][port_name]
            if port.direction != "out" or port.signal != "optical":
                continue
            consumers = outgoing.get((inst.id, port_name), [])
            if len(consumers) == 0:
                raise NetworkError(
                    f"{inst.id}.{port_name}: unconnected optical output",
                    instance=inst.id,
                    port=port_name,
                    reason="unconnected_output",
                )
            if len(consumers) > 1:
                raise NetworkError(
                    f"{inst.id}.{port_name}: implicit optical fan-out to {consumers!r}; "
                    "insert a beamsplitter and define the unused input",
                    instance=inst.id,
                    port=port_name,
                    reason="optical_fanout",
                )


def network_fingerprint(network: Network) -> str:
    """Return a stable content hash independent of declaration order.

    The SHA-256 digest covers the network name, clock, sorted time bases,
    sorted instances (ports, canonicalized parameters and direct
    dependencies) and sorted connections. Equivalent frozen containers and
    reordered declarations produce the same digest.

    Args:
        network: Declarative port network.

    Returns:
        Lowercase hexadecimal SHA-256 digest of the canonical JSON encoding.
    """

    def canonical(value: Any) -> Any:
        if isinstance(value, ReadoutRef):
            return {
                "__readout_ref__": {
                    "instance": value.instance,
                    "port": value.port,
                    "gain": value.gain,
                    "offset": value.offset,
                    "visible_after": value.visible_after,
                    "control_delay": value.control_delay,
                    "initial": value.initial,
                }
            }
        if isinstance(value, complex):
            return {"__complex__": [value.real, value.imag]}
        if isinstance(value, Mapping):
            items = sorted(value.items(), key=lambda kv: str(kv[0]))
            return {str(key): canonical(val) for key, val in items}
        if isinstance(value, (list, tuple)):
            return [canonical(item) for item in value]
        return value

    data = {
        "name": network.name,
        "clock_period_s": network.clock_period_s,
        "bases": [
            {
                "name": basis.name,
                "kind": basis.kind,
                "orthogonal": basis.orthogonal,
                "windows": [list(window) for window in basis.windows],
                "period_s": basis.period_s,
            }
            for basis in sorted(network.bases, key=lambda item: item.name)
        ],
        "instances": [
            {
                "id": inst.id,
                "kind": inst.kind,
                "ports": [
                    {
                        "name": port.name,
                        "direction": port.direction,
                        "signal": port.signal,
                        "basis": port.basis,
                    }
                    for port in sorted(inst.ports, key=lambda item: item.name)
                ],
                "params": canonical(dict(inst.params)),
                "direct_dependencies": sorted(inst.direct_dependencies),
            }
            for inst in sorted(network.instances, key=lambda item: item.id)
        ],
        "connections": sorted(
            [
                {"source": list(conn.source), "target": list(conn.target)}
                for conn in network.connections
            ],
            key=lambda item: (item["source"], item["target"]),
        ),
    }
    blob = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
