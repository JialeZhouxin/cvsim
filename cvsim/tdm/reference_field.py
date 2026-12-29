"""P8C: coherent reference fields, LO propagation and Gaussian hand-off.

A :class:`ReferenceField` is a classical coherent field described by a complex
envelope whose squared magnitude is power in watts (``|a|^2 = power_w``).  LO
paths propagate through explicit beamsplitters, phase shifters and loss with
the same unitary/phase conventions as :mod:`cvsim.symplectic`
(:func:`U_beamsplitter`, :func:`S_phase`), sampling shared process drift once
per slot through :mod:`cvsim.tdm.processes`.

C2 adds the explicit classical/quantum hand-off: a field may be used for a
terminal strong-LO homodyne detection or, when its coherent state and
effective temporal mode are explicitly known, promoted to a Gaussian coherent
input and mixed with another Gaussian state.  Mean-field recovery from power
alone, unknown fluctuation, or external entanglement is rejected.
"""

from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.gaussian.gates import beamsplitter as _gaussian_beamsplitter
from cvsim.gaussian.observables import homodyne_mean, homodyne_var
from cvsim.gaussian.state import GaussianState
from cvsim.symplectic import S_phase, U_beamsplitter
from cvsim.tdm.errors import TdmError
from cvsim.tdm.processes import (
    ProcessError,
    ProcessState,
    advance_processes,
    relative_phase_angle,
    resolve_reference_inputs,
)
from cvsim.tdm.receiver import (
    C_LIGHT,
    PLANCK_H,
    ReceiverDecision,
    linearize_receiver,
)
from cvsim.tdm.temporal_modes import (
    MODE_BASIS_VERSION,
    canonical_mode_identity,
    mode_identity_matches,
    phase_reference_matches,
    polarization_matches,
)

__all__ = [
    "REFERENCE_FIELD_VERSION",
    "ReferenceFieldError",
    "ReferenceField",
    "CoherentMode",
    "MixedReference",
    "DetectionResult",
    "propagate_reference",
    "receiver_map_from_reference",
    "coherent_mode_from_reference",
    "reference_to_coherent_state",
    "mix_reference_with_signal",
    "reference_homodyne_detection",
    "validate_reference_mode",
    "request_reference_use",
]

REFERENCE_FIELD_VERSION = "reference_field_v1"
_REFERENCE_PLAN_VERSION = "reference_plan_v1"
_LINEARIZATION_BOUNDARY = (
    "强本振线性化只适用于终端零差读出；有限光子计数、槽内波形细分与任意非线性后验仍需独立模型"
    "（P7 槽内波形合成边界保持）"
)
# Confirmed temporal-mode names live in :mod:`cvsim.tdm.temporal_modes` so the
# signal graph, compiler and reference propagation share one normalization.
# Only mismatch models with all three declared pieces may participate in a run.
# P8.1 deliberately ships none (no Fourier projection model).
_MISMATCH_MODEL_REQUIREMENTS = ("implementation", "applicability", "error_bound")
_MISMATCH_MODELS: dict[str, dict[str, Any]] = {}
_MISSING = object()


class ReferenceFieldError(TdmError):
    """Structured error for reference propagation or quantum hand-off."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "reference_field_invalid",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.details = dict(details or {})
        super().__init__(message)


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ReferenceFieldError(f"{name} 必须是实数", code="invalid_type")
    number = float(value)
    if not math.isfinite(number):
        raise ReferenceFieldError(f"{name} 必须是有限值", code="invalid_value")
    return number


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _first_present(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class ReferenceField:
    """Classical coherent reference field at one port or detector plane."""

    source_id: str = "lo"
    amplitude: complex = 0j
    power_w: float = 0.0
    phase: float = 0.0
    wavelength_m: float = 1.55e-6
    polarization: str = "matched"
    reference_phase: float = 0.0
    time_s: float = 0.0
    slot: int = 0
    receiver_id: str | None = None
    normalization: str = "complex_sqrt_w"
    source_identity: str = "lo"
    random_source: str = "deterministic"
    path: tuple[str, ...] = ()
    port: str | None = None
    polarity: int = 1
    transmission: float = 1.0
    frequency_hz: float | None = None
    mode_identity: str = "slot_rect"
    mode_width_s: float | None = None
    mode_basis_version: str | None = None
    reference_plane: str = "optical_input"
    unit: str = "sqrt(W)"
    assumptions: tuple[str, ...] = ()
    known_coherent: bool = False
    state_kind: str = "power_only"
    entangled: bool = False
    drift_sources: tuple[dict[str, Any], ...] = ()
    input_power_w: float | None = None
    losses: tuple[dict[str, Any], ...] = ()
    phase_shifts: tuple[dict[str, Any], ...] = ()
    origin_sources: tuple[str, ...] = ()
    version: str = REFERENCE_FIELD_VERSION

    def __post_init__(self) -> None:
        amp = complex(self.amplitude)
        power = _finite(self.power_w, "power_w")
        if power < 0.0:
            raise ReferenceFieldError("参考场功率不能为负", code="invalid_value")
        phase = _finite(self.phase, "phase")
        if abs(amp) > 0.0 and power == 0.0:
            power = float(abs(amp) ** 2)
        if abs(amp) == 0.0 and power > 0.0:
            amp = math.sqrt(power) * complex(math.cos(phase), math.sin(phase))
        if abs(amp) > 0.0 and phase == 0.0:
            phase = float(math.atan2(amp.imag, amp.real))
        wavelength = _finite(self.wavelength_m, "wavelength_m")
        if wavelength <= 0.0:
            raise ReferenceFieldError("wavelength_m 必须为正", code="invalid_value")
        if int(self.polarity) not in (1, -1):
            raise ReferenceFieldError("polarity 只能是 +1 或 -1", code="invalid_value")
        transmission = _finite(self.transmission, "transmission")
        if transmission < 0.0:
            raise ReferenceFieldError("transmission 不能为负", code="invalid_value")
        if isinstance(self.slot, bool) or not isinstance(self.slot, int) or self.slot < 0:
            raise ReferenceFieldError("slot 必须是非负整数", code="invalid_slot")
        if self.mode_width_s is not None:
            width = _finite(self.mode_width_s, "mode_width_s")
            if width <= 0.0:
                raise ReferenceFieldError("mode_width_s 必须为正", code="invalid_value")
            object.__setattr__(self, "mode_width_s", width)
        if self.mode_basis_version is not None:
            version = str(self.mode_basis_version).strip()
            if not version:
                raise ReferenceFieldError("mode_basis_version 不能为空", code="invalid_value")
            object.__setattr__(self, "mode_basis_version", version)
        object.__setattr__(self, "mode_identity", str(self.mode_identity))
        object.__setattr__(self, "amplitude", amp)
        object.__setattr__(self, "power_w", power)
        object.__setattr__(self, "phase", phase)
        object.__setattr__(self, "wavelength_m", wavelength)
        object.__setattr__(self, "polarity", int(self.polarity))
        object.__setattr__(self, "transmission", transmission)
        object.__setattr__(self, "path", tuple(str(x) for x in self.path))
        object.__setattr__(self, "assumptions", tuple(str(item) for item in self.assumptions))
        object.__setattr__(
            self,
            "origin_sources",
            tuple(str(item) for item in (self.origin_sources or (self.source_id,))),
        )
        object.__setattr__(
            self, "drift_sources", tuple(copy.deepcopy(dict(item)) for item in self.drift_sources)
        )
        object.__setattr__(self, "losses", tuple(copy.deepcopy(dict(item)) for item in self.losses))
        object.__setattr__(
            self, "phase_shifts", tuple(copy.deepcopy(dict(item)) for item in self.phase_shifts)
        )

    @classmethod
    def from_power(
        cls,
        power_w: float,
        phase: float = 0.0,
        *,
        wavelength_m: float = 1.55e-6,
        **kwargs: Any,
    ) -> ReferenceField:
        amp = math.sqrt(max(0.0, float(power_w))) * complex(
            math.cos(float(phase)), math.sin(float(phase))
        )
        return cls(
            amplitude=amp,
            power_w=float(power_w),
            phase=float(phase),
            wavelength_m=float(wavelength_m),
            **kwargs,
        )

    @property
    def complex_field(self) -> complex:
        return self.amplitude

    @property
    def envelope(self) -> complex:
        return self.amplitude

    @property
    def field(self) -> complex:
        return self.amplitude

    @property
    def power(self) -> float:
        return self.power_w

    @property
    def lo_power_w(self) -> float:
        return self.power_w

    @property
    def effective_frequency_hz(self) -> float:
        if self.frequency_hz is not None:
            freq = _finite(self.frequency_hz, "frequency_hz")
            if freq <= 0.0:
                raise ReferenceFieldError("frequency_hz 必须为正", code="invalid_value")
            return freq
        return C_LIGHT / self.wavelength_m

    @property
    def photon_flux(self) -> float:
        return self.power_w / (PLANCK_H * self.effective_frequency_hz)

    def receiver_lo(self) -> dict[str, Any]:
        """Return the ``lo`` mapping consumed by :func:`linearize_receiver`."""
        return {
            "power_w": float(self.power_w),
            "phase": float(self.phase),
            "wavelength_m": float(self.wavelength_m),
            "frequency_hz": float(self.effective_frequency_hz),
            "polarization": self.polarization,
            "matched": True,
            "reference_plane": self.reference_plane,
            "assumptions": list(self.assumptions),
        }

    def measurement_angle(
        self,
        phi_set: float,
        *,
        signal_drift: float = 0.0,
        signal_phase_applied: bool = False,
        lo_drift: float = 0.0,
    ) -> float:
        """Relative homodyne angle following ``phi_set + dLO - dSignal``."""
        return relative_phase_angle(
            float(phi_set) + float(self.phase),
            float(lo_drift),
            float(signal_drift),
            signal_phase_applied=bool(signal_phase_applied),
        )

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "version": self.version,
            "source_id": self.source_id,
            "origin_sources": list(self.origin_sources),
            "receiver_id": self.receiver_id,
            "amplitude": [float(self.amplitude.real), float(self.amplitude.imag)],
            "complex_field": [float(self.amplitude.real), float(self.amplitude.imag)],
            "power_w": float(self.power_w),
            "phase": float(self.phase),
            "wavelength_m": float(self.wavelength_m),
            "frequency_hz": float(self.effective_frequency_hz),
            "polarization": self.polarization,
            "reference_phase": float(self.reference_phase),
            "time_s": float(self.time_s),
            "slot": int(self.slot),
            "normalization": self.normalization,
            "source_identity": self.source_identity,
            "random_source": self.random_source,
            "path": list(self.path),
            "port": self.port,
            "polarity": int(self.polarity),
            "transmission": float(self.transmission),
            "mode_identity": self.mode_identity,
            "reference_plane": self.reference_plane,
            "unit": self.unit,
            "assumptions": list(self.assumptions),
            "known_coherent": bool(self.known_coherent),
            "state_kind": self.state_kind,
            "entangled": bool(self.entangled),
            "drift_sources": copy.deepcopy([dict(item) for item in self.drift_sources]),
            "input_power_w": None if self.input_power_w is None else float(self.input_power_w),
            "losses": copy.deepcopy([dict(item) for item in self.losses]),
            "phase_shifts": copy.deepcopy([dict(item) for item in self.phase_shifts]),
        }
        if self.mode_width_s is not None:
            payload["mode_width_s"] = float(self.mode_width_s)
        if self.mode_basis_version is not None:
            payload["mode_basis_version"] = self.mode_basis_version
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | ReferenceField) -> ReferenceField:
        """Reconstruct a frozen reference field from its serialized mapping."""
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            raise ReferenceFieldError("参考场序列化必须是对象", code="invalid_type")
        allowed = {
            "version",
            "source_id",
            "origin_sources",
            "receiver_id",
            "amplitude",
            "complex_field",
            "power_w",
            "phase",
            "wavelength_m",
            "frequency_hz",
            "polarization",
            "reference_phase",
            "time_s",
            "slot",
            "normalization",
            "source_identity",
            "random_source",
            "path",
            "port",
            "polarity",
            "transmission",
            "mode_identity",
            "mode_width_s",
            "mode_basis_version",
            "reference_plane",
            "unit",
            "assumptions",
            "known_coherent",
            "state_kind",
            "entangled",
            "drift_sources",
            "input_power_w",
            "losses",
            "phase_shifts",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise ReferenceFieldError(
                f"参考场序列化包含未知字段 {unknown[0]!r}", code="invalid_field"
            )
        raw_amp = (
            raw["amplitude"] if "amplitude" in raw else raw.get("complex_field", 0j)
        )
        if isinstance(raw_amp, (list, tuple)) and len(raw_amp) == 2:
            amplitude = complex(float(raw_amp[0]), float(raw_amp[1]))
        elif isinstance(raw_amp, Mapping) and {"re", "im"} <= set(raw_amp):
            amplitude = complex(float(raw_amp["re"]), float(raw_amp["im"]))
        else:
            amplitude = complex(raw_amp)
        kwargs: dict[str, Any] = {
            "version": str(raw.get("version", REFERENCE_FIELD_VERSION)),
            "source_id": str(raw.get("source_id", "lo")),
            "amplitude": amplitude,
            "power_w": float(raw.get("power_w", abs(amplitude) ** 2)),
            "phase": float(raw.get("phase", 0.0)),
            "wavelength_m": float(raw.get("wavelength_m", 1.55e-6)),
            "polarization": str(raw.get("polarization", "matched")),
            "reference_phase": float(raw.get("reference_phase", 0.0)),
            "time_s": float(raw.get("time_s", 0.0)),
            "slot": int(raw.get("slot", 0)),
            "receiver_id": raw.get("receiver_id"),
            "normalization": str(raw.get("normalization", "complex_sqrt_w")),
            "source_identity": str(raw.get("source_identity", "lo")),
            "random_source": str(raw.get("random_source", "deterministic")),
            "path": tuple(raw.get("path", ())),
            "port": raw.get("port"),
            "polarity": int(raw.get("polarity", 1)),
            "transmission": float(raw.get("transmission", 1.0)),
            "frequency_hz": (
                None if raw.get("frequency_hz") is None else float(raw["frequency_hz"])
            ),
            "mode_identity": str(raw.get("mode_identity", "slot_rect")),
            "mode_width_s": (
                None if raw.get("mode_width_s") is None else float(raw["mode_width_s"])
            ),
            "mode_basis_version": (
                None
                if raw.get("mode_basis_version") is None
                else str(raw["mode_basis_version"])
            ),
            "reference_plane": str(raw.get("reference_plane", "optical_input")),
            "unit": str(raw.get("unit", "sqrt(W)")),
            "assumptions": tuple(str(v) for v in raw.get("assumptions", ())),
            "known_coherent": bool(raw.get("known_coherent", False)),
            "state_kind": str(raw.get("state_kind", "power_only")),
            "entangled": bool(raw.get("entangled", False)),
            "drift_sources": tuple(dict(v) for v in raw.get("drift_sources", ())),
            "input_power_w": (
                None if raw.get("input_power_w") is None else float(raw["input_power_w"])
            ),
            "losses": tuple(dict(v) for v in raw.get("losses", ())),
            "phase_shifts": tuple(dict(v) for v in raw.get("phase_shifts", ())),
            "origin_sources": tuple(str(v) for v in raw.get("origin_sources", ())),
        }
        try:
            return cls(**kwargs)
        except (TypeError, ValueError) as exc:
            raise ReferenceFieldError(
                f"参考场字段无效：{exc}", code="invalid_field"
            ) from exc


# ---------------------------------------------------------------------------
# Reference plan normalization and propagation
# ---------------------------------------------------------------------------


def _as_receiver_plan(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if hasattr(raw, "signal_plan"):
        nested_signal_plan = getattr(raw, "signal_plan", None)
        if nested_signal_plan is not None:
            return _as_receiver_plan(nested_signal_plan)
    lo = _get(raw, "lo")
    if isinstance(lo, Mapping):
        nested = lo.get("reference")
        if isinstance(nested, Mapping):
            return copy.deepcopy(dict(nested))
        if "devices" in lo or "sources" in lo or "receivers" in lo:
            return copy.deepcopy(dict(lo))
    if isinstance(raw, Mapping):
        nested = raw.get("reference")
        if isinstance(nested, Mapping):
            return copy.deepcopy(dict(nested))
        if "devices" in raw or "sources" in raw or "receivers" in raw:
            return copy.deepcopy(dict(raw))
    return None


def _extract_reference_plan(
    plan: Any,
    lo_config: Mapping[str, Any] | None,
    legacy_receivers: Sequence[str] | None,
    receiver_configs: Mapping[str, Mapping[str, Any]] | None,
) -> tuple[dict[str, Any], list[str], dict[str, dict[str, Any]]]:
    ref_plan = _as_receiver_plan(plan)
    config: dict[str, Any] = {}
    if ref_plan is not None and isinstance(ref_plan.get("config"), Mapping):
        config.update(copy.deepcopy(dict(ref_plan["config"])))
    if lo_config:
        config.update(copy.deepcopy(dict(lo_config)))
    channels: list[str] = []
    rec_cfg: dict[str, dict[str, Any]] = {
        str(k): copy.deepcopy(dict(v)) for k, v in dict(receiver_configs or {}).items()
    }
    if hasattr(plan, "channels") and hasattr(plan, "spec"):
        channels = sorted(str(key) for key in plan.channels)
        if not config:
            spec_lo = getattr(getattr(plan, "spec", None), "lo", None)
            if isinstance(spec_lo, Mapping):
                config.update(copy.deepcopy(dict(spec_lo)))
    if legacy_receivers is not None:
        channels = sorted(set(channels) | {str(item) for item in legacy_receivers})
    if ref_plan is None:
        ref_plan = {
            "version": _REFERENCE_PLAN_VERSION,
            "sources": {},
            "devices": [],
            "connections": [],
            "receivers": {},
            "config": config,
        }
    else:
        ref_plan["config"] = config
    return ref_plan, channels, rec_cfg


def _port_metadata(device: Mapping[str, Any], port: str) -> Mapping[str, Any]:
    ports = device.get("ports")
    if isinstance(ports, Mapping):
        item = ports.get(port)
        if isinstance(item, Mapping):
            meta = item.get("metadata")
            if isinstance(meta, Mapping):
                return meta
            return item
    metadata = device.get("port_metadata")
    if isinstance(metadata, Mapping):
        item = metadata.get(port)
        if isinstance(item, Mapping):
            return item
    return {}


def _normalize_device_list(
    ref_plan: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    devices: dict[str, dict[str, Any]] = {}
    raw_devices = ref_plan.get("devices", [])
    if isinstance(raw_devices, Mapping):
        raw_devices = [
            {"id": str(ident), **(dict(value) if isinstance(value, Mapping) else {})}
            for ident, value in raw_devices.items()
        ]
    if isinstance(raw_devices, Sequence) and not isinstance(raw_devices, (str, bytes)):
        for item in raw_devices:
            if isinstance(item, Mapping):
                dev = copy.deepcopy(dict(item))
                ident = dev.get("id")
                if not isinstance(ident, str) or not ident:
                    raise ReferenceFieldError("参考器件缺少 id", code="invalid_reference_plan")
                devices[ident] = dev
    sources = ref_plan.get("sources", {})
    if isinstance(sources, Mapping):
        for ident, spec in sources.items():
            sid = str(ident)
            params: dict[str, Any] = {}
            port_meta: dict[str, Any] = {}
            if isinstance(spec, Mapping):
                raw_params = spec.get("params")
                if isinstance(raw_params, Mapping):
                    params.update(copy.deepcopy(dict(raw_params)))
                for key in (
                    "power_w",
                    "phase",
                    "wavelength_m",
                    "frequency_hz",
                    "polarization",
                    "reference_phase",
                    "mode_identity",
                    "state_kind",
                    "entangled",
                    "source_id",
                ):
                    if key in spec and key not in params:
                        params[key] = copy.deepcopy(spec[key])
                meta = spec.get("metadata")
                if isinstance(meta, Mapping):
                    port_meta.update(copy.deepcopy(dict(meta)))
                if isinstance(spec.get("port_metadata"), Mapping):
                    port_meta.update(copy.deepcopy(dict(spec["port_metadata"])))
            if sid in devices:
                existing = devices[sid]
                raw_dev_params = existing.get("params")
                dev_params = (
                    raw_dev_params
                    if isinstance(raw_dev_params, dict)
                    else copy.deepcopy(dict(raw_dev_params or {}))
                )
                for key, value in params.items():
                    dev_params.setdefault(key, value)
                existing["params"] = dev_params
                if port_meta:
                    ports = existing.get("ports")
                    if not isinstance(ports, dict):
                        ports = {}
                        existing["ports"] = ports
                    out_port = ports.get("out")
                    if not isinstance(out_port, dict):
                        out_port = {}
                        ports["out"] = out_port
                    out_meta = out_port.get("metadata")
                    if not isinstance(out_meta, dict):
                        out_meta = {}
                        out_port["metadata"] = out_meta
                    for key, value in port_meta.items():
                        out_meta.setdefault(key, value)
                continue
            devices[sid] = {
                "id": sid,
                "kind": "lo_source",
                "params": params,
                "ports": {"out": {"metadata": port_meta}},
            }
    elif isinstance(sources, Sequence) and not isinstance(sources, (str, bytes)):
        for sid in sources:
            ident = str(sid)
            devices.setdefault(ident, {"id": ident, "kind": "lo_source", "params": {}})
    connections = [
        copy.deepcopy(dict(c))
        for c in (ref_plan.get("connections", []) or [])
        if isinstance(c, Mapping)
    ]
    return devices, connections


def _endpoint(value: Any, *, location: str) -> tuple[str, str]:
    if isinstance(value, (str, bytes)):
        text = str(value)
        if "." in text:
            inst, port = text.rsplit(".", 1)
            return inst, port
        raise ReferenceFieldError(f"{location} 必须是 [实例, 端口]", code="invalid_reference_plan")
    if isinstance(value, Sequence) and len(value) == 2:
        return str(value[0]), str(value[1])
    if isinstance(value, Mapping):
        return str(value.get("device", value.get("instance"))), str(value.get("port"))
    raise ReferenceFieldError(f"{location} 必须是 [实例, 端口]", code="invalid_reference_plan")


def _connection_endpoints(conn: Mapping[str, Any]) -> tuple[tuple[str, str], tuple[str, str]]:
    source = conn.get("source", conn.get("from"))
    target = conn.get("target", conn.get("to"))
    return _endpoint(source, location="connection.source"), _endpoint(
        target, location="connection.target"
    )


def _topological_order(
    devices: Mapping[str, Mapping[str, Any]],
    connections: Sequence[Mapping[str, Any]],
) -> list[str]:
    indegree = dict.fromkeys(devices, 0)
    adjacency: dict[str, set[str]] = {name: set() for name in devices}
    for conn in connections:
        source, target = _connection_endpoints(conn)
        if source[0] not in devices or target[0] not in devices:
            missing = source[0] if source[0] not in devices else target[0]
            raise ReferenceFieldError(
                f"参考连接引用不存在的器件 {missing!r}", code="invalid_reference_connection"
            )
        if source[0] == target[0]:
            continue
        if target[0] not in adjacency[source[0]]:
            adjacency[source[0]].add(target[0])
            indegree[target[0]] += 1
    ready = sorted(name for name, deg in indegree.items() if deg == 0)
    order: list[str] = []
    while ready:
        name = ready.pop(0)
        order.append(name)
        for nxt in sorted(adjacency[name]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
                ready.sort()
    if len(order) != len(devices):
        raise ReferenceFieldError("参考光路存在环形连接", code="reference_cycle")
    return order


def _device_output_ports(device: Mapping[str, Any], default: Sequence[str]) -> list[str]:
    ports = device.get("ports")
    if isinstance(ports, Mapping):
        declared = [
            str(name)
            for name, spec in ports.items()
            if not isinstance(spec, Mapping) or spec.get("direction", "out") == "out"
        ]
        if declared:
            return declared
    if isinstance(ports, Sequence) and not isinstance(ports, (str, bytes)):
        declared = [
            str(item.get("name"))
            for item in ports
            if isinstance(item, Mapping) and item.get("direction", "out") == "out"
        ]
        if declared:
            return declared
    return list(default)


def _source_meta(
    *,
    device_id: str,
    params: Mapping[str, Any],
    port_meta: Mapping[str, Any],
    config: Mapping[str, Any],
) -> dict[str, Any]:
    power_raw = params.get("power_w")
    if power_raw is None:
        power_raw = config.get("power_w", 0.0)
    power = _finite(power_raw, f"{device_id}.power_w")
    if power < 0.0:
        raise ReferenceFieldError("参考源功率不能为负", code="invalid_value")
    phase_raw = params.get("phase")
    if phase_raw is None:
        phase_raw = config.get("phase", 0.0)
    phase = _finite(phase_raw, f"{device_id}.phase")
    wavelength_raw = _first_present(
        params.get("wavelength_m"),
        port_meta.get("wavelength_m"),
        config.get("wavelength_m"),
        1.55e-6,
    )
    wavelength = _finite(wavelength_raw, f"{device_id}.wavelength_m")
    if wavelength <= 0.0:
        raise ReferenceFieldError("wavelength_m 必须为正", code="invalid_value")
    freq_raw = (
        params.get("frequency_hz")
        if params.get("frequency_hz") is not None
        else config.get("frequency_hz")
    )
    if freq_raw is not None:
        freq = _finite(freq_raw, f"{device_id}.frequency_hz")
        if freq <= 0.0:
            raise ReferenceFieldError("frequency_hz 必须为正", code="invalid_value")
    else:
        freq = C_LIGHT / wavelength
    polarization = str(
        params.get("polarization")
        or port_meta.get("polarization")
        or config.get("polarization")
        or "matched"
    )
    reference_phase_raw = params.get("reference_phase")
    reference_phase = (
        _finite(reference_phase_raw, f"{device_id}.reference_phase")
        if reference_phase_raw is not None
        else phase
    )
    source_id = str(params.get("source_id") or config.get("source_id") or device_id)
    state_kind = str(params.get("state_kind") or config.get("state_kind") or "power_only")
    entangled = bool(params.get("entangled", False) or config.get("entangled", False))
    if entangled:
        state_kind = "entangled"
    known_coherent = state_kind == "known_coherent" and not entangled
    mode_identity = str(params.get("mode_identity") or port_meta.get("basis") or "slot_rect")
    width_raw = _first_present(
        params.get("mode_width_s"),
        params.get("width_s"),
        port_meta.get("width_s"),
        port_meta.get("mode_width_s"),
        config.get("mode_width_s"),
        config.get("width_s"),
    )
    if width_raw is None:
        mode_width_s: float | None = None
    else:
        mode_width_s = _finite(width_raw, f"{device_id}.mode_width_s")
        if mode_width_s <= 0.0:
            raise ReferenceFieldError("mode_width_s 必须为正", code="invalid_value")
    version_raw = _first_present(
        params.get("mode_basis_version"),
        params.get("basis_version"),
        port_meta.get("basis_version"),
        port_meta.get("mode_basis_version"),
        config.get("mode_basis_version"),
        config.get("basis_version"),
    )
    if version_raw is None:
        mode_basis_version: str | None = None
    else:
        mode_basis_version = str(version_raw).strip()
        if not mode_basis_version:
            raise ReferenceFieldError("basis_version 不能为空", code="invalid_value")
    reference_plane = str(
        config.get("reference_plane") or port_meta.get("phase_reference") or "optical_input"
    )
    return {
        "power_w": power,
        "phase": phase,
        "wavelength_m": wavelength,
        "frequency_hz": freq,
        "polarization": polarization,
        "reference_phase": reference_phase,
        "source_id": source_id,
        "state_kind": state_kind,
        "known_coherent": known_coherent,
        "entangled": entangled,
        "mode_identity": mode_identity,
        "mode_width_s": mode_width_s,
        "mode_basis_version": mode_basis_version,
        "reference_plane": reference_plane,
    }


def _random_source_label(
    process_state: ProcessState | None,
    slot: int,
    drift_sources: Sequence[Mapping[str, Any]],
) -> str:
    if process_state is None:
        return f"deterministic:slot={slot}"
    if not drift_sources:
        return (
            f"{process_state.algorithm}:seed={process_state.seed}:"
            f"repeat={process_state.repeat}:slot={slot}:no-drift"
        )
    parts: list[str] = []
    for item in drift_sources:
        terms = ",".join(
            f"{t.get('process')}={float(t.get('value', 0.0)):.12g}" for t in item.get("terms", [])
        )
        parts.append(f"{item.get('instance')}.{item.get('param')}=[{terms}]")
    return (
        f"{process_state.algorithm}:seed={process_state.seed}:"
        f"repeat={process_state.repeat}:slot={slot}:" + ";".join(parts)
    )


def _evaluate_source(
    *,
    device_id: str,
    params: Mapping[str, Any],
    port_meta: Mapping[str, Any],
    config: Mapping[str, Any],
    process_state: ProcessState | None,
    slot: int,
    time_s: float,
    aliases: Sequence[str],
) -> ReferenceField:
    meta = _source_meta(device_id=device_id, params=params, port_meta=port_meta, config=config)
    base_phase = float(meta["phase"])
    base_params = {"phase": base_phase, "theta": base_phase, "power_w": float(meta["power_w"])}
    drift: list[dict[str, Any]] = []
    resolved = dict(base_params)
    if process_state is not None:
        resolved, drift = resolve_reference_inputs(
            "lo_source", device_id, base_params, process_state, aliases=aliases
        )
    matched_params = {str(item.get("param")) for item in drift}
    if "phase" in matched_params:
        phase = float(resolved["phase"])
    elif "theta" in matched_params:
        phase = float(resolved["theta"])
    else:
        phase = base_phase
    power = float(resolved.get("power_w", meta["power_w"]))
    if not math.isfinite(phase) or not math.isfinite(power) or power < 0.0:
        raise ReferenceFieldError("参考源过程漂移产生非法复数场", code="invalid_process_value")
    amp = math.sqrt(power) * complex(math.cos(phase), math.sin(phase))
    assumptions = (
        "相干参考场复包络采用 |a|² = power_w (W) 功率归一化",
        "合成参数，仅用于软件验证（无实测数据时）"
        if config.get("source", "synthetic") == "synthetic"
        else "参考场参数来源见标定记录",
        _LINEARIZATION_BOUNDARY,
    )
    return ReferenceField(
        source_id=str(meta["source_id"]),
        amplitude=amp,
        power_w=power,
        phase=phase,
        wavelength_m=float(meta["wavelength_m"]),
        frequency_hz=float(meta["frequency_hz"]),
        polarization=str(meta["polarization"]),
        reference_phase=float(meta["reference_phase"]),
        time_s=float(time_s),
        slot=int(slot),
        normalization="complex_sqrt_w",
        source_identity=f"lo:{meta['source_id']}",
        random_source=_random_source_label(process_state, slot, drift),
        path=(device_id,),
        port="out",
        polarity=1,
        transmission=1.0,
        mode_identity=str(meta["mode_identity"]),
        mode_width_s=meta["mode_width_s"],
        mode_basis_version=meta["mode_basis_version"],
        reference_plane=str(meta["reference_plane"]),
        assumptions=assumptions,
        known_coherent=bool(meta["known_coherent"]),
        state_kind=str(meta["state_kind"]),
        entangled=bool(meta["entangled"]),
        drift_sources=tuple(drift),
        origin_sources=(str(meta["source_id"]),),
    )


def _resolve_device_params(
    *,
    device_id: str,
    kind: str,
    params: Mapping[str, Any],
    process_state: ProcessState | None,
    aliases: Sequence[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    base = copy.deepcopy(dict(params))
    if kind in {"optical_beamsplitter", "beamsplitter"}:
        base.setdefault("theta", -math.pi / 4.0)
        base.setdefault("phi", 0.0)
    elif kind in {"optical_phase", "optical_phase_shifter", "phase_shifter", "phase"}:
        base.setdefault("theta", 0.0)
    elif kind in {"optical_loss", "loss", "attenuator"}:
        base.setdefault("T", 1.0)
    if process_state is None:
        return base, []
    return resolve_reference_inputs(kind, device_id, base, process_state, aliases=aliases)


def _vacuum_field(
    *,
    config: Mapping[str, Any],
    slot: int,
    time_s: float,
    reference: ReferenceField | None = None,
) -> ReferenceField:
    wavelength_raw = config.get("wavelength_m", 1.55e-6)
    wavelength = _finite(wavelength_raw, "wavelength_m")
    polarization = str(config.get("polarization", "matched"))
    freq = config.get("frequency_hz")
    if reference is not None:
        wavelength = reference.wavelength_m
        polarization = reference.polarization
        freq = reference.effective_frequency_hz
    elif freq is not None:
        freq = _finite(freq, "frequency_hz")
    return ReferenceField(
        source_id="vacuum",
        amplitude=0j,
        power_w=0.0,
        phase=0.0,
        wavelength_m=wavelength,
        frequency_hz=float(freq) if isinstance(freq, (int, float)) else None,
        polarization=polarization,
        reference_phase=0.0,
        time_s=float(time_s),
        slot=int(slot),
        source_identity="vacuum",
        random_source="vacuum",
        mode_identity=str(config.get("mode_identity", "slot_rect")),
        mode_width_s=(
            None
            if config.get("mode_width_s", config.get("width_s")) is None
            else float(config.get("mode_width_s", config.get("width_s")))
        ),
        mode_basis_version=(
            None
            if config.get("mode_basis_version", config.get("basis_version")) is None
            else str(config.get("mode_basis_version", config.get("basis_version")))
        ),
        reference_plane=str(config.get("reference_plane", "optical_input")),
        known_coherent=True,
        state_kind="known_coherent",
        assumptions=("未连接输入按独立真空补齐",),
        origin_sources=("vacuum",),
    )


def _canonical_mode_identity(value: Any) -> tuple[str, str]:
    return canonical_mode_identity(value)


def _mode_identity_matches(a: Any, b: Any) -> bool:
    return mode_identity_matches(a, b)


_TIME_MODE_META_KEYS = (
    "basis",
    "mode_identity",
    "width_s",
    "mode_width_s",
    "basis_version",
    "mode_basis_version",
)


def _time_mode_checks(
    *,
    reference_mode: Any,
    reference_width: float | None,
    reference_version: str | None,
    port_meta: Mapping[str, Any],
) -> list[str]:
    """Compare declared time-mode identity and physical metadata symmetrically."""
    if not any(key in port_meta for key in _TIME_MODE_META_KEYS):
        return []
    checks: list[str] = []
    raw_expected = port_meta.get("basis", port_meta.get("mode_identity"))
    if raw_expected is None or not str(raw_expected).strip():
        checks.append("端口缺少时间模基底声明")
    if reference_mode is None or not str(reference_mode).strip():
        checks.append("参考场缺少时间模身份声明")
    if not checks and not _mode_identity_matches(reference_mode, raw_expected):
        checks.append(
            f"时间模不匹配: 参考场 {reference_mode!r} vs 端口 {raw_expected!r}"
        )
    port_width_raw = _first_present(
        port_meta.get("width_s"), port_meta.get("mode_width_s")
    )
    port_width: float | None
    if port_width_raw is None:
        port_width = None
    else:
        try:
            port_width = float(port_width_raw)
        except (TypeError, ValueError):
            port_width = None
            checks.append("端口时间模宽度非法")
        else:
            if not math.isfinite(port_width) or port_width <= 0.0:
                checks.append("端口时间模宽度非法")
                port_width = None
    port_version_raw = _first_present(
        port_meta.get("basis_version"), port_meta.get("mode_basis_version")
    )
    port_version = (
        None if port_version_raw is None else str(port_version_raw).strip() or None
    )
    if reference_width is None and port_width is None:
        checks.append("缺少时间模宽度，无法证明物理一致性")
    elif reference_width is None:
        checks.append("参考场缺少时间模宽度")
    elif port_width is None:
        checks.append("端口缺少时间模宽度")
    elif not math.isclose(reference_width, port_width, rel_tol=1e-12, abs_tol=0.0):
        checks.append(
            f"时间模宽度不匹配: 参考场 {reference_width} s vs 端口 {port_width} s"
        )
    if reference_version is None and port_version is None:
        checks.append("缺少时间基底版本，无法证明物理一致性")
    elif reference_version is None:
        checks.append("参考场缺少时间基底版本")
    elif port_version is None:
        checks.append("端口缺少时间基底版本")
    elif reference_version != port_version:
        checks.append(
            f"时间基底版本不匹配: 参考场 {reference_version!r} vs 端口 {port_version!r}"
        )
    return checks


def _is_vacuum_field(field_obj: ReferenceField) -> bool:
    return field_obj.source_id == "vacuum" or field_obj.source_identity == "vacuum"


def _check_field_compatibility(a: ReferenceField, b: ReferenceField) -> None:
    # An unconnected simulator input is ideal vacuum and inherits the other
    # port's mode; real zero-amplitude fields still carry declared metadata and
    # are checked like any other field.
    if _is_vacuum_field(a) or _is_vacuum_field(b):
        return
    if not math.isclose(a.wavelength_m, b.wavelength_m, rel_tol=1e-12, abs_tol=0.0):
        raise ReferenceFieldError(
            f"参考场波长不匹配: {a.wavelength_m} m vs {b.wavelength_m} m",
            code="mode_mismatch",
            details={"field": "wavelength_m", "a": a.wavelength_m, "b": b.wavelength_m},
        )
    if not polarization_matches(a.polarization, b.polarization):
        raise ReferenceFieldError(
            f"参考场偏振不匹配: {a.polarization!r} vs {b.polarization!r}",
            code="mode_mismatch",
            details={"field": "polarization", "a": a.polarization, "b": b.polarization},
        )
    if not _mode_identity_matches(a.mode_identity, b.mode_identity):
        raise ReferenceFieldError(
            f"参考场时间模不匹配: {a.mode_identity!r} vs {b.mode_identity!r}",
            code="mode_mismatch",
            details={"field": "mode_identity", "a": a.mode_identity, "b": b.mode_identity},
        )
    if a.mode_width_s is None and b.mode_width_s is None:
        pass
    elif a.mode_width_s is None or b.mode_width_s is None:
        missing_side = "a" if a.mode_width_s is None else "b"
        raise ReferenceFieldError(
            f"参考场时间模宽度缺失: {a.mode_width_s} s vs {b.mode_width_s} s",
            code="mode_mismatch",
            details={
                "field": "mode_width_s",
                "a": a.mode_width_s,
                "b": b.mode_width_s,
                "missing_side": missing_side,
            },
        )
    elif not math.isclose(a.mode_width_s, b.mode_width_s, rel_tol=1e-12, abs_tol=0.0):
        raise ReferenceFieldError(
            f"参考场时间模宽度不匹配: {a.mode_width_s} s vs {b.mode_width_s} s",
            code="mode_mismatch",
            details={"field": "mode_width_s", "a": a.mode_width_s, "b": b.mode_width_s},
        )
    if a.mode_basis_version is None and b.mode_basis_version is None:
        pass
    elif a.mode_basis_version is None or b.mode_basis_version is None:
        missing_side = "a" if a.mode_basis_version is None else "b"
        raise ReferenceFieldError(
            f"参考场时间基底版本缺失: {a.mode_basis_version!r} vs {b.mode_basis_version!r}",
            code="mode_mismatch",
            details={
                "field": "mode_basis_version",
                "a": a.mode_basis_version,
                "b": b.mode_basis_version,
                "missing_side": missing_side,
            },
        )
    elif a.mode_basis_version != b.mode_basis_version:
        raise ReferenceFieldError(
            f"参考场时间基底版本不匹配: {a.mode_basis_version!r} vs {b.mode_basis_version!r}",
            code="mode_mismatch",
            details={
                "field": "mode_basis_version",
                "a": a.mode_basis_version,
                "b": b.mode_basis_version,
            },
        )


def _combine_fields(
    inputs: Sequence[tuple[str, ReferenceField]],
    amps: Sequence[complex],
    *,
    output_port: str,
    device_id: str,
    kind: str,
    slot: int,
    time_s: float,
    extra_drift: Sequence[Mapping[str, Any]],
    polarity: int,
    transmission: float,
    phase_shift: float = 0.0,
    loss_record: Mapping[str, Any] | None = None,
    assumptions_extra: Sequence[str] = (),
) -> ReferenceField:
    fields = [item[1] for item in inputs]
    primary = next((f for f in fields if abs(f.amplitude) > 0.0), fields[0])
    origins: list[str] = []
    for f in fields:
        for src in f.origin_sources or (f.source_id,):
            if src not in origins:
                origins.append(src)
    drift: list[dict[str, Any]] = []
    seen: set[str] = set()
    for f in fields:
        for drift_item in f.drift_sources:
            key = _canonical(drift_item)
            if key not in seen:
                seen.add(key)
                drift.append(copy.deepcopy(drift_item))
    for extra_item in extra_drift:
        key = _canonical(extra_item)
        if key not in seen:
            seen.add(key)
            drift.append(copy.deepcopy(dict(extra_item)))
    shifts: list[dict[str, Any]] = []
    losses: list[dict[str, Any]] = []
    for f in fields:
        shifts.extend(copy.deepcopy(list(f.phase_shifts)))
        losses.extend(copy.deepcopy(list(f.losses)))
    if phase_shift != 0.0 or polarity == -1:
        shifts.append(
            {
                "device": device_id,
                "kind": kind,
                "theta": float(phase_shift),
                "polarity": int(polarity),
            }
        )
    if loss_record is not None:
        losses.append(copy.deepcopy(dict(loss_record)))
    nonzero = [f for f in fields if abs(f.amplitude) > 0.0]
    if len(nonzero) == 1:
        source_id = nonzero[0].source_id
    elif nonzero:
        source_id = "+".join(origins)
    else:
        source_id = "vacuum"
    source_identity = nonzero[0].source_identity if len(nonzero) == 1 else "+".join(origins)
    known = all(f.known_coherent for f in fields)
    entangled = any(f.entangled for f in fields)
    state_kind = "entangled" if entangled else ("known_coherent" if known else "power_only")
    amp = complex(amps[-1]) if amps else 0j
    power = float(abs(amp) ** 2)
    phase = float(math.atan2(amp.imag, amp.real)) if abs(amp) > 0.0 else 0.0
    path_parts: list[str] = []
    for f in fields:
        for path_item in f.path:
            if path_item not in path_parts:
                path_parts.append(path_item)
    if device_id not in path_parts:
        path_parts.append(device_id)
    assumptions = list(primary.assumptions)
    for assumption_item in assumptions_extra:
        if assumption_item not in assumptions:
            assumptions.append(assumption_item)
    input_power = sum(float(f.power_w) for f in fields)
    return ReferenceField(
        source_id=source_id,
        amplitude=amp,
        power_w=power,
        phase=phase,
        wavelength_m=primary.wavelength_m,
        frequency_hz=primary.effective_frequency_hz,
        polarization=primary.polarization,
        reference_phase=primary.reference_phase,
        time_s=float(time_s),
        slot=int(slot),
        normalization="complex_sqrt_w",
        source_identity=source_identity,
        random_source=_random_source_label_from_fields(fields, extra_drift, slot),
        path=tuple(path_parts),
        port=output_port,
        polarity=int(polarity),
        transmission=float(transmission),
        mode_identity=primary.mode_identity,
        mode_width_s=primary.mode_width_s,
        mode_basis_version=primary.mode_basis_version,
        reference_plane=primary.reference_plane,
        assumptions=tuple(assumptions),
        known_coherent=bool(known),
        state_kind=state_kind,
        entangled=bool(entangled),
        drift_sources=tuple(drift),
        input_power_w=float(input_power),
        losses=tuple(losses),
        phase_shifts=tuple(shifts),
        origin_sources=tuple(origins),
    )


def _random_source_label_from_fields(
    fields: Sequence[ReferenceField],
    extra_drift: Sequence[Mapping[str, Any]],
    slot: int,
) -> str:
    labels: list[str] = []
    for f in fields:
        if f.random_source not in labels:
            labels.append(f.random_source)
    if extra_drift:
        text = ";".join(
            f"{item.get('instance')}.{item.get('param')}=[{item.get('delta')}]"
            for item in extra_drift
        )
        labels.append(f"slot={slot}:{text}")
    return "+".join(labels) if labels else f"deterministic:slot={slot}"


def _mode_checks(
    field_obj: ReferenceField,
    port_meta: Mapping[str, Any],
) -> list[str]:
    checks: list[str] = []
    expected_wavelength = port_meta.get("wavelength_m")
    if expected_wavelength is not None:
        try:
            exp_wl = float(expected_wavelength)
        except (TypeError, ValueError):
            exp_wl = None
        if exp_wl is not None and exp_wl > 0.0 and not math.isclose(
            field_obj.wavelength_m, exp_wl, rel_tol=1e-12, abs_tol=0.0
        ):
            checks.append(f"波长不匹配: 参考场 {field_obj.wavelength_m} m vs 端口 {exp_wl} m")
    expected_pol = port_meta.get("polarization")
    if expected_pol is not None and not polarization_matches(
        field_obj.polarization, expected_pol
    ):
        checks.append(f"偏振不匹配: 参考场 {field_obj.polarization!r} vs 端口 {expected_pol!r}")
    expected_plane = port_meta.get("phase_reference") or port_meta.get("reference_plane")
    if expected_plane not in (None, "") and not phase_reference_matches(
        field_obj.reference_plane, expected_plane
    ):
        checks.append(
            f"相位参考不匹配: 参考场 {field_obj.reference_plane!r} vs 端口 {expected_plane!r}"
        )
    checks.extend(
        _time_mode_checks(
            reference_mode=field_obj.mode_identity,
            reference_width=field_obj.mode_width_s,
            reference_version=field_obj.mode_basis_version,
            port_meta=port_meta,
        )
    )
    return checks


def _validate_mismatch_model(
    mismatch_model: str, *, port_label: str | None = None
) -> None:
    name = str(mismatch_model).strip()
    spec = _MISMATCH_MODELS.get(name)
    missing: list[str] = []
    if not isinstance(spec, Mapping):
        missing = list(_MISMATCH_MODEL_REQUIREMENTS)
    else:
        missing = [key for key in _MISMATCH_MODEL_REQUIREMENTS if not spec.get(key)]
    if missing:
        details: dict[str, Any] = {
            "mismatch_model": name,
            "missing": missing,
            "missing_conditions": missing,
        }
        if port_label:
            details["port"] = port_label
        raise ReferenceFieldError(
            f"端口 {port_label or '<target>'} 的时间模失配模型 {name!r} 不可用，"
            f"缺少 {', '.join(missing)}",
            code="mode_mismatch_model_unavailable",
            details=details,
        )


def _mode_matches(
    field_obj: ReferenceField,
    port_meta: Mapping[str, Any],
    *,
    mismatch_model: str | None = None,
    port_label: str | None = None,
) -> tuple[bool, str]:
    checks = _mode_checks(field_obj, port_meta)
    return _apply_mode_checks(
        checks, mismatch_model=mismatch_model, port_label=port_label
    )


def _apply_mode_checks(
    checks: Sequence[str],
    *,
    mismatch_model: str | None = None,
    port_label: str | None = None,
) -> tuple[bool, str]:
    model_name = "" if mismatch_model is None else str(mismatch_model).strip()
    if model_name:
        _validate_mismatch_model(model_name, port_label=port_label)
    if checks:
        if model_name:
            return False, "; ".join(checks)
        details: dict[str, Any] = {
            "checks": list(checks),
            "missing": ["applicable_mismatch_model"],
            "missing_conditions": ["applicable_mismatch_model"],
        }
        if port_label:
            details["port"] = port_label
        raise ReferenceFieldError(
            f"端口 {port_label or '<target>'} 参考场与目标端口模式不匹配且未提供适用失配模型: "
            + "; ".join(checks),
            code="mode_mismatch",
            details=details,
        )
    return True, ""


def validate_reference_mode(
    reference: ReferenceField | Mapping[str, Any],
    *,
    target: Any = None,
    wavelength_m: float | None = None,
    polarization: str | None = None,
    basis: str | None = None,
    width_s: float | None = None,
    basis_version: str | None = None,
    mismatch_model: str | None = None,
    diagnostic_only: bool = False,
    port: str | None = None,
) -> dict[str, Any]:
    """Validate wavelength/polarization/time-mode overlap before a run.

    Strict calls reject incompatible modes and unavailable mismatch models
    with stable errors carrying the target port and missing conditions.
    ``diagnostic_only=True`` keeps the read-only ``matched=False``/reason view.
    """

    if isinstance(reference, Mapping):
        reference = _field_from_mapping(reference)
    port_meta: dict[str, Any] = {}
    port_label = port
    if isinstance(target, Mapping):
        raw_meta = target.get("metadata", target)
        if isinstance(raw_meta, Mapping):
            port_meta.update(dict(raw_meta))
        if port_label is None:
            raw_port = target.get("port")
            if raw_port is not None:
                port_label = str(raw_port)
            elif target.get("instance") is not None:
                port_label = str(target.get("instance"))
    if wavelength_m is not None:
        port_meta["wavelength_m"] = wavelength_m
    if polarization is not None:
        port_meta["polarization"] = polarization
    if basis is not None:
        port_meta["basis"] = basis
    if width_s is not None:
        port_meta["width_s"] = width_s
    if basis_version is not None:
        port_meta["basis_version"] = basis_version
    model_name = None if mismatch_model is None else str(mismatch_model).strip() or None
    model_valid = True
    missing_conditions: list[str] = []
    if diagnostic_only:
        checks = _mode_checks(reference, port_meta)
        ok = not checks
        reason = "; ".join(checks)
        if model_name:
            try:
                _validate_mismatch_model(model_name, port_label=port_label or "target")
            except ReferenceFieldError as exc:
                model_valid = False
                missing_conditions = list(exc.details.get("missing", []) or [])
                ok = False
                reason = (reason + "；" if reason else "") + str(exc)
    else:
        ok, reason = _mode_matches(
            reference,
            port_meta,
            mismatch_model=model_name,
            port_label=port_label or "target",
        )
    return {
        "matched": bool(ok),
        "reason": reason,
        "mismatch_model": model_name,
        "mismatch_model_valid": model_valid,
        "missing_conditions": missing_conditions,
        "port": port_label,
        "wavelength_m": reference.wavelength_m,
        "polarization": reference.polarization,
        "mode_identity": reference.mode_identity,
        "mode_width_s": reference.mode_width_s,
        "mode_basis_version": reference.mode_basis_version,
    }


def _validate_device_port_metadata(
    device_id: str,
    device: Mapping[str, Any],
    port_name: str,
    field_obj: ReferenceField,
) -> None:
    port_meta = _port_metadata(device, port_name)
    if not port_meta:
        return
    _mode_matches(field_obj, port_meta, port_label=f"{device_id}.{port_name}")


def _field_from_mapping(raw: Mapping[str, Any]) -> ReferenceField:
    amp_raw = raw.get("amplitude", raw.get("complex_field", 0j))
    if isinstance(amp_raw, (list, tuple)) and len(amp_raw) == 2:
        amp = complex(float(amp_raw[0]), float(amp_raw[1]))
    elif isinstance(amp_raw, Mapping):
        amp = complex(float(amp_raw.get("real", 0.0)), float(amp_raw.get("imag", 0.0)))
    else:
        amp = complex(amp_raw)
    return ReferenceField(
        source_id=str(raw.get("source_id", "lo")),
        amplitude=amp,
        power_w=float(raw.get("power_w", abs(amp) ** 2)),
        phase=float(raw.get("phase", math.atan2(amp.imag, amp.real) if amp else 0.0)),
        wavelength_m=float(raw.get("wavelength_m", 1.55e-6)),
        frequency_hz=raw.get("frequency_hz"),
        polarization=str(raw.get("polarization", "matched")),
        reference_phase=float(raw.get("reference_phase", 0.0)),
        time_s=float(raw.get("time_s", 0.0)),
        slot=int(raw.get("slot", 0)),
        receiver_id=raw.get("receiver_id"),
        source_identity=str(raw.get("source_identity", f"lo:{raw.get('source_id', 'lo')}")),
        random_source=str(raw.get("random_source", "deterministic")),
        path=tuple(raw.get("path", ())),
        port=raw.get("port"),
        polarity=int(raw.get("polarity", 1)),
        transmission=float(raw.get("transmission", 1.0)),
        mode_identity=str(raw.get("mode_identity", "slot_rect")),
        mode_width_s=(
            None if raw.get("mode_width_s") is None else float(raw["mode_width_s"])
        ),
        mode_basis_version=(
            None
            if raw.get("mode_basis_version") is None
            else str(raw["mode_basis_version"])
        ),
        reference_plane=str(raw.get("reference_plane", "optical_input")),
        assumptions=tuple(raw.get("assumptions", ())),
        known_coherent=bool(raw.get("known_coherent", False)),
        state_kind=str(raw.get("state_kind", "power_only")),
        entangled=bool(raw.get("entangled", False)),
        drift_sources=tuple(dict(item) for item in raw.get("drift_sources", ()) or ()),
        origin_sources=tuple(raw.get("origin_sources", ()) or ()),
    )


def propagate_reference(
    plan: Any,
    slot: int,
    process_state: ProcessState | None = None,
    *,
    lo_config: Mapping[str, Any] | None = None,
    legacy_receivers: Sequence[str] | None = None,
    receiver_configs: Mapping[str, Mapping[str, Any]] | None = None,
    period_s: float | None = None,
) -> dict[str, ReferenceField]:
    """Propagate shared coherent reference fields to every receiver/sink.

    The result maps receiver (or mixer sink) ids to :class:`ReferenceField`.
    Shared process drift is read from the slot cache once per slot; branch
    errors bound to individual optical devices are recorded separately.
    """

    if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
        raise ReferenceFieldError("slot 必须是非负整数", code="invalid_slot")
    ref_plan, channel_ids, rec_cfg = _extract_reference_plan(
        plan, lo_config, legacy_receivers, receiver_configs
    )
    config = dict(ref_plan.get("config", {}) or {})
    if period_s is None:
        period_raw = ref_plan.get("period_s")
        if period_raw is None:
            period_raw = config.get("slot_period_s", 40e-9)
        period_val = float(period_raw)
    else:
        period_val = float(period_s)
    if not math.isfinite(period_val) or period_val <= 0.0:
        raise ReferenceFieldError("period_s 必须为正有限值", code="invalid_period")
    time_s = float(slot) * period_val

    active_process: ProcessState | None = process_state
    if active_process is not None:
        if not isinstance(active_process, ProcessState):
            raise ReferenceFieldError(
                "process_state 必须是 ProcessState 或 None", code="invalid_process"
            )
        try:
            if active_process.cached_slot is None or active_process.cached_slot != slot:
                if active_process.cached_slot is not None and slot < active_process.cached_slot:
                    raise ReferenceFieldError(
                        f"过程状态已推进到槽 {active_process.cached_slot}，不能回到槽 {slot}",
                        code="process_slot_regressed",
                    )
                active_process, _values = advance_processes(active_process, slot)
        except ProcessError as exc:
            raise ReferenceFieldError(str(exc), code=exc.code) from exc

    devices, connections = _normalize_device_list(ref_plan)
    order = _topological_order(devices, connections) if devices else []
    incoming: dict[tuple[str, str], tuple[str, str]] = {}
    for conn in connections:
        source, target = _connection_endpoints(conn)
        incoming[target] = source
    fields_at: dict[tuple[str, str], ReferenceField] = {}
    mixer_fields: dict[str, ReferenceField] = {}

    def _input_field(dev_id: str, port: str) -> ReferenceField:
        source = incoming.get((dev_id, port))
        if source is None:
            return _vacuum_field(config=config, slot=slot, time_s=time_s)
        if source not in fields_at:
            raise ReferenceFieldError(
                f"参考器件 {dev_id}.{port} 的输入 {source} 尚未产生场",
                code="invalid_reference_connection",
            )
        return fields_at[source]

    for dev_id in order:
        device = devices[dev_id]
        kind = str(device.get("kind", "")).lower()
        params_raw = device.get("params", {})
        params = params_raw if isinstance(params_raw, Mapping) else {}
        if kind in {"lo_source", "laser", "reference_source", "source"}:
            field_obj = _evaluate_source(
                device_id=dev_id,
                params=params,
                port_meta=_port_metadata(device, "out"),
                config=config,
                process_state=active_process,
                slot=slot,
                time_s=time_s,
                aliases=("lo", "reference_source"),
            )
            for out_port in _device_output_ports(device, ["out"]):
                fields_at[(dev_id, out_port)] = field_obj
        elif kind in {"optical_beamsplitter", "beamsplitter"}:
            in_ports = ["in0", "in1"]
            f0 = _input_field(dev_id, in_ports[0])
            f1 = _input_field(dev_id, in_ports[1])
            _validate_device_port_metadata(dev_id, device, in_ports[0], f0)
            _validate_device_port_metadata(dev_id, device, in_ports[1], f1)
            _check_field_compatibility(f0, f1)
            resolved, drift = _resolve_device_params(
                device_id=dev_id,
                kind=kind,
                params=params,
                process_state=active_process,
                aliases=("optical_beamsplitter",),
            )
            theta = _finite(resolved.get("theta", 0.0), f"{dev_id}.theta")
            phi = _finite(resolved.get("phi", 0.0), f"{dev_id}.phi")
            pol = int(resolved.get("polarity") or 1)
            if pol not in (1, -1):
                raise ReferenceFieldError("参考器件极性只能是 +1 或 -1", code="invalid_value")
            U = np.asarray(U_beamsplitter(theta, phi), dtype=complex)
            vec = np.asarray([f0.amplitude, f1.amplitude], dtype=complex)
            out_vec = U @ vec
            if pol == -1:
                out_vec = -out_vec
            out_ports = _device_output_ports(device, ["out0", "out1"])
            if len(out_ports) < 2:
                out_ports = ["out0", "out1"]
            input_power = f0.power_w + f1.power_w
            for idx, out_port in enumerate(out_ports[:2]):
                amp = complex(out_vec[idx])
                power = float(abs(amp) ** 2)
                trans = (power / input_power) if input_power > 0.0 else 1.0
                out_field = _combine_fields(
                    [(in_ports[0], f0), (in_ports[1], f1)],
                    [complex(out_vec[idx])],
                    output_port=out_port,
                    device_id=dev_id,
                    kind=kind,
                    slot=slot,
                    time_s=time_s,
                    extra_drift=drift,
                    polarity=pol,
                    transmission=float(trans),
                    assumptions_extra=(
                        f"分束器 {dev_id}: theta={theta:.12g} rad, phi={phi:.12g} rad, "
                        f"T0=cos²θ={math.cos(theta) ** 2:.12g}, 端口顺序 (in0,in1)->(out0,out1)",
                    ),
                )
                _validate_device_port_metadata(dev_id, device, out_port, out_field)
                fields_at[(dev_id, out_port)] = out_field
        elif kind in {"optical_phase", "optical_phase_shifter", "phase_shifter", "phase"}:
            input_port = "in"
            if (dev_id, "in") not in incoming:
                candidates = [port for (iid, port) in incoming if iid == dev_id]
                if candidates:
                    input_port = sorted(candidates)[0]
            f_in = _input_field(dev_id, input_port)
            _validate_device_port_metadata(dev_id, device, input_port, f_in)
            resolved, drift = _resolve_device_params(
                device_id=dev_id,
                kind=kind,
                params=params,
                process_state=active_process,
                aliases=("optical_phase", "phase"),
            )
            theta = _finite(resolved.get("theta", 0.0), f"{dev_id}.theta")
            pol = int(resolved.get("polarity") or 1)
            if pol not in (1, -1):
                raise ReferenceFieldError("参考器件极性只能是 +1 或 -1", code="invalid_value")
            # Reuse S_phase on the quadrature vector [x, p].
            quad = np.asarray(
                [math.sqrt(2.0) * f_in.amplitude.real, math.sqrt(2.0) * f_in.amplitude.imag],
                dtype=float,
            )
            rotated = np.asarray(S_phase(1, theta, 0), dtype=float) @ quad
            amp = complex(rotated[0] / math.sqrt(2.0), rotated[1] / math.sqrt(2.0))
            if pol == -1:
                amp = -amp
            out_ports = _device_output_ports(device, ["out"])
            out_port = out_ports[0] if out_ports else "out"
            out_field = _combine_fields(
                [(input_port, f_in)],
                [0j, amp],
                output_port=out_port,
                device_id=dev_id,
                kind=kind,
                slot=slot,
                time_s=time_s,
                extra_drift=drift,
                polarity=pol,
                transmission=float(f_in.transmission),
                phase_shift=float(theta),
                assumptions_extra=(
                    f"相移器 {dev_id}: S_phase(theta={theta:.12g} rad)，a→e^{{iθ}}a",
                ),
            )
            _validate_device_port_metadata(dev_id, device, out_port, out_field)
            fields_at[(dev_id, out_port)] = out_field
        elif kind in {"optical_loss", "loss", "attenuator"}:
            input_port = "in"
            if (dev_id, "in") not in incoming:
                candidates = [port for (iid, port) in incoming if iid == dev_id]
                if candidates:
                    input_port = sorted(candidates)[0]
            f_in = _input_field(dev_id, input_port)
            _validate_device_port_metadata(dev_id, device, input_port, f_in)
            resolved, drift = _resolve_device_params(
                device_id=dev_id,
                kind=kind,
                params=params,
                process_state=active_process,
                aliases=("optical_loss", "loss"),
            )
            T = _finite(resolved.get("T", 1.0), f"{dev_id}.T")
            if not 0.0 <= T <= 1.0:
                raise ReferenceFieldError("损耗 T 必须在 [0, 1] 内", code="invalid_value")
            pol = int(resolved.get("polarity") or 1)
            if pol not in (1, -1):
                raise ReferenceFieldError("参考器件极性只能是 +1 或 -1", code="invalid_value")
            amp = f_in.amplitude * math.sqrt(T) * pol
            out_ports = _device_output_ports(device, ["out"])
            out_port = out_ports[0] if out_ports else "out"
            out_field = _combine_fields(
                [(input_port, f_in)],
                [0j, complex(amp)],
                output_port=out_port,
                device_id=dev_id,
                kind=kind,
                slot=slot,
                time_s=time_s,
                extra_drift=drift,
                polarity=pol,
                transmission=float(f_in.transmission * T),
                loss_record={
                    "device": dev_id,
                    "T": float(T),
                    "loss_db": -10.0 * math.log10(T) if T > 0.0 else float("inf"),
                },
                assumptions_extra=(f"损耗 {dev_id}: 功率透射率 T={T:.12g}，场幅乘 √T",),
            )
            _validate_device_port_metadata(dev_id, device, out_port, out_field)
            fields_at[(dev_id, out_port)] = out_field
        elif kind == "mixer_beamsplitter":
            lo_field = _input_field(dev_id, "lo")
            mixer_fields[dev_id] = lo_field
        else:
            raise ReferenceFieldError(
                f"不支持的参考传播器件 {dev_id} ({kind})", code="unsupported_reference_device"
            )

    result: dict[str, ReferenceField] = {}
    receivers = ref_plan.get("receivers", {})
    declared_receivers: dict[str, Mapping[str, Any]] = {}
    if isinstance(receivers, Mapping):
        for rid, spec in receivers.items():
            if isinstance(spec, Mapping):
                declared_receivers[str(rid)] = spec
    for rid, spec in sorted(declared_receivers.items()):
        mixer_id = spec.get("mixer")
        if isinstance(mixer_id, Mapping):
            mixer_id = mixer_id.get("id")
        mixer_id_str = str(mixer_id) if mixer_id is not None else rid
        rec_field: ReferenceField | None = None
        if mixer_id_str in mixer_fields:
            rec_field = mixer_fields[mixer_id_str]
        elif (mixer_id_str, "lo") in fields_at:
            rec_field = fields_at[(mixer_id_str, "lo")]
        elif rid in mixer_fields:
            rec_field = mixer_fields[rid]
        if rec_field is None:
            continue
        port_meta: Mapping[str, Any] = {}
        signal_meta: Mapping[str, Any] = {}
        signal_meta_declared = False
        ports = spec.get("ports")
        if isinstance(ports, Mapping):
            lo_meta = ports.get("lo")
            if isinstance(lo_meta, Mapping):
                port_meta = lo_meta.get("metadata", lo_meta)
            raw_signal_port = ports.get("signal")
            if isinstance(raw_signal_port, Mapping):
                signal_meta = raw_signal_port.get("metadata", raw_signal_port)
                signal_meta_declared = True
        # Preserve the physical signal input evidence: either an in-plan field
        # or the bound optical leaf's declared temporal basis.
        signal_field: ReferenceField | None = None
        signal_spec = spec.get("signal")
        if isinstance(signal_spec, Mapping):
            raw_input = signal_spec.get("input")
            if (
                isinstance(raw_input, Sequence)
                and not isinstance(raw_input, (str, bytes))
                and len(raw_input) == 2
            ):
                signal_field = fields_at.get((str(raw_input[0]), str(raw_input[1])))
            if signal_field is None and signal_spec.get("basis"):
                signal_width = signal_spec.get("width_s", period_val)
                signal_field = ReferenceField(
                    source_id="signal",
                    amplitude=complex(1.0),
                    power_w=1.0,
                    wavelength_m=_finite(
                        _first_present(
                            signal_spec.get("wavelength_m"),
                            config.get("wavelength_m"),
                            1.55e-6,
                        ),
                        "signal.wavelength_m",
                    ),
                    polarization=str(
                        signal_spec.get("polarization")
                        or config.get("polarization")
                        or "matched"
                    ),
                    time_s=time_s,
                    slot=slot,
                    mode_identity=str(signal_spec["basis"]),
                    mode_width_s=None if signal_width is None else float(signal_width),
                    mode_basis_version=str(
                        signal_spec.get("basis_version") or MODE_BASIS_VERSION
                    ),
                )
        mismatch_model = spec.get("mode_mismatch_model") or config.get("mode_mismatch_model")
        lo_checks = _mode_checks(rec_field, port_meta)
        signal_checks: list[str] = []
        if signal_field is not None:
            if signal_meta_declared:
                signal_checks.extend(_mode_checks(signal_field, signal_meta))
            # Both optical inputs of the mixer interfere; their temporal modes
            # and physical metadata must be compatible in either direction.
            lo_compat_meta: dict[str, Any] = {
                "basis": rec_field.mode_identity,
                "wavelength_m": rec_field.wavelength_m,
                "polarization": rec_field.polarization,
            }
            if rec_field.mode_width_s is not None:
                lo_compat_meta["width_s"] = rec_field.mode_width_s
            if rec_field.mode_basis_version is not None:
                lo_compat_meta["basis_version"] = rec_field.mode_basis_version
            signal_checks.extend(_mode_checks(signal_field, lo_compat_meta))
        model_name = str(mismatch_model) if mismatch_model else None
        mismatch_reason = ""
        if lo_checks or signal_checks:
            if lo_checks:
                chosen_port = f"{mixer_id_str}.lo"
                chosen_checks = lo_checks
            else:
                chosen_port = f"{mixer_id_str}.signal"
                chosen_checks = signal_checks
            _, mismatch_reason = _apply_mode_checks(
                chosen_checks, mismatch_model=model_name, port_label=chosen_port
            )
        elif model_name:
            _validate_mismatch_model(model_name, port_label=f"{mixer_id_str}.lo")
        assumptions = list(rec_field.assumptions)
        if mismatch_reason:
            assumptions.append(f"模式失配模型 {mismatch_model}: {mismatch_reason}")
        result[rid] = _as_receiver_field(
            rec_field, receiver_id=rid, port_meta=port_meta, assumptions=assumptions
        )
    # Mixers not explicitly listed in receivers map still expose their LO sink.
    for mixer_id, field_obj in sorted(mixer_fields.items()):
        device = devices.get(mixer_id, {})
        rid = str(device.get("receiver_id") or device.get("physical_ref") or mixer_id)
        if rid in result or rid in declared_receivers:
            continue
        port_meta = _port_metadata(device, "lo")
        mismatch_model = device.get("mode_mismatch_model") or config.get("mode_mismatch_model")
        _, mismatch_reason = _mode_matches(
            field_obj,
            port_meta,
            mismatch_model=str(mismatch_model) if mismatch_model else None,
            port_label=f"{mixer_id}.lo",
        )
        assumptions = list(field_obj.assumptions)
        if mismatch_reason:
            assumptions.append(f"模式失配模型 {mismatch_model}: {mismatch_reason}")
        result[rid] = _as_receiver_field(
            field_obj, receiver_id=rid, port_meta=port_meta, assumptions=assumptions
        )
    # Legacy shared LO receivers (engineering_v1) share one source reference.
    legacy_ids = sorted(
        {*[str(item) for item in channel_ids], *[str(item) for item in rec_cfg]} - set(result)
    )
    shared: ReferenceField | None = None
    if legacy_ids:
        source_fields = [
            item
            for (dev_id, _port), item in fields_at.items()
            if str(devices.get(dev_id, {}).get("kind", "")).lower() in {"lo_source", "laser"}
        ]
        shared = source_fields[0] if source_fields else None
        if shared is None:
            source_id = str(config.get("source_id", "lo"))
            shared = _evaluate_source(
                device_id=source_id,
                params={},
                port_meta={},
                config=config,
                process_state=active_process,
                slot=slot,
                time_s=time_s,
                aliases=("lo_source", "reference_source"),
            )
        for rid in legacy_ids:
            override = rec_cfg.get(rid, {})
            if override:
                merged_config = {**config, **override}
                field_obj = _evaluate_source(
                    device_id=str(shared.path[0]) if shared.path else "lo",
                    params={},
                    port_meta={},
                    config=merged_config,
                    process_state=active_process,
                    slot=slot,
                    time_s=time_s,
                    aliases=("lo_source", "reference_source"),
                )
            else:
                field_obj = shared
            result[rid] = _as_receiver_field(
                field_obj, receiver_id=rid, port_meta={}, assumptions=list(field_obj.assumptions)
            )
    return result


def _as_receiver_field(
    field_obj: ReferenceField,
    *,
    receiver_id: str,
    port_meta: Mapping[str, Any],
    assumptions: Sequence[str],
) -> ReferenceField:
    mode_identity = field_obj.mode_identity
    if port_meta.get("basis"):
        mode_identity = str(port_meta["basis"])
    width_raw = _first_present(
        port_meta.get("width_s"),
        port_meta.get("mode_width_s"),
        field_obj.mode_width_s,
    )
    version_raw = _first_present(
        port_meta.get("basis_version"),
        port_meta.get("mode_basis_version"),
        field_obj.mode_basis_version,
    )
    return ReferenceField(
        source_id=field_obj.source_id,
        amplitude=field_obj.amplitude,
        power_w=field_obj.power_w,
        phase=field_obj.phase,
        wavelength_m=field_obj.wavelength_m,
        frequency_hz=field_obj.effective_frequency_hz,
        polarization=field_obj.polarization,
        reference_phase=field_obj.reference_phase,
        time_s=field_obj.time_s,
        slot=field_obj.slot,
        receiver_id=receiver_id,
        normalization=field_obj.normalization,
        source_identity=field_obj.source_identity,
        random_source=field_obj.random_source,
        path=field_obj.path,
        port="lo",
        polarity=field_obj.polarity,
        transmission=field_obj.transmission,
        mode_identity=mode_identity,
        mode_width_s=None if width_raw is None else float(width_raw),
        mode_basis_version=None if version_raw is None else str(version_raw),
        reference_plane=field_obj.reference_plane,
        assumptions=tuple(assumptions),
        known_coherent=field_obj.known_coherent,
        state_kind=field_obj.state_kind,
        entangled=field_obj.entangled,
        drift_sources=field_obj.drift_sources,
        input_power_w=field_obj.input_power_w,
        losses=field_obj.losses,
        phase_shifts=field_obj.phase_shifts,
        origin_sources=field_obj.origin_sources,
    )


def receiver_map_from_reference(
    decision: ReceiverDecision,
    reference: ReferenceField | Mapping[str, Any],
    time_basis: Any,
) -> Any:
    """Call :func:`linearize_receiver` with the actual arriving LO field."""
    if isinstance(reference, Mapping):
        reference = _field_from_mapping(reference)
    return linearize_receiver(decision, reference.receiver_lo(), time_basis)


# ---------------------------------------------------------------------------
# C2: classical reference to explicit Gaussian coherent mode and interference
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CoherentMode:
    """Known coherent temporal mode converted from one reference field."""

    field: ReferenceField
    window_s: float
    frequency_hz: float
    wavelength_m: float
    photon_number: float
    amplitude: complex
    effective_time_mode: str
    reference_plane: str
    units: dict[str, str]
    assumptions: tuple[str, ...]
    boundary: dict[str, Any]
    version: str = "coherent_mode_v1"

    @property
    def alpha(self) -> complex:
        return self.amplitude

    @property
    def beta(self) -> complex:
        return self.amplitude

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "field": self.field.to_dict(),
            "window_s": float(self.window_s),
            "frequency_hz": float(self.frequency_hz),
            "wavelength_m": float(self.wavelength_m),
            "photon_number": float(self.photon_number),
            "amplitude": [float(self.amplitude.real), float(self.amplitude.imag)],
            "effective_time_mode": self.effective_time_mode,
            "reference_plane": self.reference_plane,
            "units": dict(self.units),
            "assumptions": list(self.assumptions),
            "boundary": copy.deepcopy(self.boundary),
        }


@dataclass(frozen=True)
class MixedReference:
    """Result of explicitly mixing a known coherent reference with a Gaussian state."""

    state: GaussianState
    modes: tuple[str, ...]
    signal_modes: tuple[str, ...]
    reference_mode: str
    output_modes: tuple[str, ...]
    meta: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "modes": list(self.modes),
            "signal_modes": list(self.signal_modes),
            "reference_mode": self.reference_mode,
            "output_modes": list(self.output_modes),
            "rbar": [float(v) for v in self.state.rbar],
            "covariance": [[float(v) for v in row] for row in self.state.V],
            "meta": copy.deepcopy(self.meta),
        }


@dataclass(frozen=True)
class DetectionResult:
    """Terminal strong-LO linearized homodyne detection result."""

    mean: float
    variance: float
    phi_eff: float
    polarity: int
    reference_power_w: float
    reference_phase: float
    linearization: str
    assumptions: tuple[str, ...]
    boundary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mean": float(self.mean),
            "variance": float(self.variance),
            "phi_eff": float(self.phi_eff),
            "polarity": int(self.polarity),
            "reference_power_w": float(self.reference_power_w),
            "reference_phase": float(self.reference_phase),
            "linearization": self.linearization,
            "assumptions": list(self.assumptions),
            "boundary": copy.deepcopy(self.boundary),
        }


def _coerce_field(reference: ReferenceField | Mapping[str, Any]) -> ReferenceField:
    if isinstance(reference, ReferenceField):
        return reference
    if isinstance(reference, Mapping):
        return _field_from_mapping(reference)
    raise ReferenceFieldError("reference 必须是 ReferenceField 或映射", code="invalid_type")


def _window_duration(
    window_s: float | None,
    *,
    time_basis: Any = None,
    window: Any = None,
) -> tuple[float, str]:
    if time_basis is not None:
        if hasattr(time_basis, "width_s"):
            width = float(time_basis.width_s)
            version = str(getattr(time_basis, "version", "slot_rect"))
        elif isinstance(time_basis, Mapping):
            raw = time_basis.get("width_s")
            if raw is None and "start_s" in time_basis and "stop_s" in time_basis:
                raw = float(time_basis["stop_s"]) - float(time_basis["start_s"])
            width = _finite(raw, "time_basis.width_s")
            version = str(time_basis.get("version", "rectangular"))
        else:
            raise ReferenceFieldError("time_basis 缺少 width_s", code="missing_time_mode")
        if window_s is not None and not math.isclose(
            float(window_s), width, rel_tol=1e-12, abs_tol=0.0
        ):
            raise ReferenceFieldError(
                "显式 window_s 与 time_basis.width_s 不一致", code="time_mode_mismatch"
            )
        if width <= 0.0:
            raise ReferenceFieldError("有效时间模宽度必须为正", code="invalid_value")
        return width, version
    if window is not None:
        if isinstance(window, Mapping):
            start = _finite(window.get("start_s"), "window.start_s")
            stop = _finite(window.get("stop_s"), "window.stop_s")
            width = stop - start
            mode = str(window.get("name", window.get("integration", "rectangular")))
        elif hasattr(window, "duration_s"):
            width = float(window.duration_s)
            mode = str(getattr(window, "integration", "rectangular"))
        else:
            raise ReferenceFieldError("未知 window 对象", code="invalid_window")
        if window_s is not None and not math.isclose(
            float(window_s), width, rel_tol=1e-12, abs_tol=0.0
        ):
            raise ReferenceFieldError(
                "显式 window_s 与 window 宽度不一致", code="time_mode_mismatch"
            )
        if width <= 0.0:
            raise ReferenceFieldError("有效时间模宽度必须为正", code="invalid_value")
        return width, mode
    if window_s is None:
        raise ReferenceFieldError(
            "已知相干态换算需要明确的有效时间模 window_s/time_basis", code="missing_time_mode"
        )
    width = _finite(window_s, "window_s")
    if width <= 0.0:
        raise ReferenceFieldError("window_s 必须为正", code="invalid_value")
    return width, "rectangular"


def coherent_mode_from_reference(
    reference: ReferenceField | Mapping[str, Any],
    *,
    window_s: float | None = None,
    time_basis: Any = None,
    window: Any = None,
    frequency_hz: float | None = None,
    wavelength_m: float | None = None,
    require_known_coherent: bool = True,
) -> CoherentMode:
    """Convert a known coherent reference field to one temporal-mode amplitude.

    Uses ``|α|² = P Δt / (h ν)`` and ``α = √|α|² e^{iφ}`` with vacuum
    covariance ``I/2`` in the mode.  Power alone, unknown fluctuation and
    external entanglement are rejected when quantum recovery is requested.
    """

    field_obj = _coerce_field(reference)
    if field_obj.entangled or field_obj.state_kind == "entangled":
        raise ReferenceFieldError(
            "参考场带有外部纠缠，不能凭经典平均场恢复量子态",
            code="unknown_quantum_state",
            details={"state_kind": field_obj.state_kind, "entangled": True},
        )
    known = field_obj.known_coherent or field_obj.state_kind == "known_coherent"
    if require_known_coherent and not known:
        raise ReferenceFieldError(
            "参考场仅给出功率/平均场或存在未知量子涨落，拒绝据此恢复高斯量子态",
            code="unknown_quantum_state",
            details={"state_kind": field_obj.state_kind, "known_coherent": known},
        )
    width, mode_name = _window_duration(window_s, time_basis=time_basis, window=window)
    freq = (
        field_obj.effective_frequency_hz
        if frequency_hz is None
        else _finite(frequency_hz, "frequency_hz")
    )
    if freq <= 0.0:
        raise ReferenceFieldError("frequency_hz 必须为正", code="invalid_value")
    wl = field_obj.wavelength_m if wavelength_m is None else _finite(wavelength_m, "wavelength_m")
    if wl <= 0.0:
        raise ReferenceFieldError("wavelength_m 必须为正", code="invalid_value")
    if not math.isclose(freq, C_LIGHT / wl, rel_tol=1e-9, abs_tol=0.0):
        raise ReferenceFieldError(f"频率 {freq} Hz 与波长 {wl} m 不一致", code="mode_mismatch")
    photon_number = field_obj.power_w * width / (PLANCK_H * freq)
    if photon_number < 0.0 or not math.isfinite(photon_number):
        raise ReferenceFieldError("换算得到的模光子数非法", code="invalid_value")
    amplitude = math.sqrt(photon_number) * complex(
        math.cos(field_obj.phase), math.sin(field_obj.phase)
    )
    assumptions = (
        "参考场声明为已知相干态，按单模高斯相干输入处理",
        "模光子数 |α|² = P·Δt/(hν)，复振幅相位取参考场相位",
        "模协方差取真空 I/2（ħ=1, xxpp），不包含未声明量子涨落",
        _LINEARIZATION_BOUNDARY,
        *field_obj.assumptions,
    )
    boundary = {
        "strong_lo_linearization": True,
        "waveform_synthesis": (
            "P7 slot waveform synthesis boundary unchanged; no sub-slot field synthesis"
        ),
        "reference_plane": field_obj.reference_plane,
        "effective_time_mode": mode_name,
        "units": "W, s, Hz, m, rad",
        "source_id": field_obj.source_id,
        "random_source": field_obj.random_source,
    }
    return CoherentMode(
        field=field_obj,
        window_s=float(width),
        frequency_hz=float(freq),
        wavelength_m=float(wl),
        photon_number=float(photon_number),
        amplitude=complex(amplitude),
        effective_time_mode=mode_name,
        reference_plane=field_obj.reference_plane,
        units={
            "power": "W",
            "time": "s",
            "frequency": "Hz",
            "wavelength": "m",
            "phase": "rad",
            "gaussian_quadrature": "vacuum-normalized (V_vac=I/2, ħ=1, xxpp)",
        },
        assumptions=tuple(assumptions),
        boundary=boundary,
    )


def reference_to_coherent_state(
    reference: ReferenceField | Mapping[str, Any],
    *,
    window_s: float | None = None,
    time_basis: Any = None,
    window: Any = None,
    frequency_hz: float | None = None,
    wavelength_m: float | None = None,
    require_known_coherent: bool = True,
) -> GaussianState:
    """Return the explicit single-mode Gaussian coherent state ``|α⟩``."""

    mode = coherent_mode_from_reference(
        reference,
        window_s=window_s,
        time_basis=time_basis,
        window=window,
        frequency_hz=frequency_hz,
        wavelength_m=wavelength_m,
        require_known_coherent=require_known_coherent,
    )
    return GaussianState.coherent(mode.amplitude)


def _assert_distinct_reference_source(
    reference: ReferenceField,
    signal_source_id: str | None,
    signal_reference: ReferenceField | None,
) -> None:
    if signal_reference is not None and (
        signal_reference.source_identity == reference.source_identity
        or (
            signal_reference.random_source == reference.random_source
            and signal_reference.path == reference.path
        )
    ):
        raise ReferenceFieldError(
            "禁止让同一份光同时作为未衰减本振和独立信号使用",
            code="reference_reused_as_signal",
        )
    if signal_source_id is not None and str(signal_source_id) in {
        reference.source_id,
        reference.source_identity,
        reference.receiver_id,
    }:
        raise ReferenceFieldError(
            "禁止让同一份光同时作为未衰减本振和独立信号使用",
            code="reference_reused_as_signal",
            details={"source_id": str(signal_source_id)},
        )


def mix_reference_with_signal(
    reference: ReferenceField | Mapping[str, Any],
    signal_state: GaussianState,
    *,
    window_s: float | None = None,
    time_basis: Any = None,
    window: Any = None,
    frequency_hz: float | None = None,
    signal_modes: Sequence[str] | None = None,
    signal_source_id: str | None = None,
    signal_reference: ReferenceField | None = None,
    signal_mode_index: int = 0,
    T: float = 0.5,
    theta: float | None = None,
    phi: float = 0.0,
    polarity: int = 1,
    output_modes: Sequence[str] | None = None,
) -> MixedReference:
    """Explicitly evolve a Gaussian signal jointly with a known coherent reference.

    The reference is converted to a coherent Gaussian state and appended as
    the last mode, preserving every input mode identity.  Mixing uses
    :func:`cvsim.symplectic.S_beamsplitter` with the receiver convention
    ``out0 = √T a − √(1−T) b`` (difference) and
    ``out1 = √(1−T) a + √T b`` (sum).
    """

    if not isinstance(signal_state, GaussianState):
        raise ReferenceFieldError("signal_state 必须是 GaussianState", code="invalid_type")
    ref_field = _coerce_field(reference)
    _assert_distinct_reference_source(ref_field, signal_source_id, signal_reference)
    mode = coherent_mode_from_reference(
        ref_field,
        window_s=window_s,
        time_basis=time_basis,
        window=window,
        frequency_hz=frequency_hz,
        require_known_coherent=True,
    )
    if not isinstance(signal_mode_index, int) or isinstance(signal_mode_index, bool):
        raise ReferenceFieldError("signal_mode_index 必须是整数", code="invalid_value")
    m = signal_state.nmode
    if not 0 <= signal_mode_index < m:
        raise ReferenceFieldError("signal_mode_index 超出信号态模式范围", code="invalid_value")
    if not 0.0 <= T <= 1.0:
        raise ReferenceFieldError("分束透射率 T 必须在 [0, 1] 内", code="invalid_value")
    if polarity not in (1, -1):
        raise ReferenceFieldError("极性只能是 +1 或 -1", code="invalid_value")
    mix_theta = -math.acos(math.sqrt(T)) if theta is None else _finite(theta, "theta")
    mix_phi = _finite(phi, "phi")
    base_modes = (
        tuple(str(item) for item in signal_modes)
        if signal_modes is not None
        else tuple(f"signal{i}" for i in range(m))
    )
    if len(base_modes) != m:
        raise ReferenceFieldError("signal_modes 数量必须等于信号态模式数", code="invalid_value")
    ref_mode_id = str(ref_field.mode_identity or "reference")
    if ref_mode_id in base_modes:
        ref_mode_id = f"{ref_mode_id}:{ref_field.receiver_id or ref_field.source_id}"
    input_modes = base_modes + (ref_mode_id,)
    ref_state = GaussianState.coherent(mode.amplitude)
    joint = GaussianState.product(signal_state, ref_state)
    mixed = _gaussian_beamsplitter(joint, signal_mode_index, m, mix_theta, mix_phi)
    if polarity == -1:
        # Reversed detector wiring negates the mixed means while covariance
        # stays invariant.
        rbar = mixed.rbar.copy()
        ix = signal_mode_index
        ilo = m
        rbar[ix] = -rbar[ix]
        rbar[mixed.nmode + ix] = -rbar[mixed.nmode + ix]
        rbar[ilo] = -rbar[ilo]
        rbar[mixed.nmode + ilo] = -rbar[mixed.nmode + ilo]
        mixed = GaussianState(V=mixed.V, rbar=rbar)
    out_ids = (
        tuple(str(item) for item in output_modes)
        if output_modes is not None
        else tuple(f"{item}:mixed" for item in input_modes)
    )
    if len(out_ids) != m + 1:
        raise ReferenceFieldError("output_modes 数量必须等于联合模式数", code="invalid_value")
    meta = {
        "request": "mix_and_propagate",
        "coherent_mode": mode.to_dict(),
        "T": float(T),
        "theta": float(mix_theta),
        "phi": float(mix_phi),
        "polarity": int(polarity),
        "input_modes": list(input_modes),
        "output_modes": list(out_ids),
        "reference_mode_index": int(m),
        "signal_mode_index": int(signal_mode_index),
        "mean": [float(v) for v in mixed.rbar],
        "covariance": [[float(v) for v in row] for row in mixed.V],
        "assumptions": list(mode.assumptions),
        "boundary": copy.deepcopy(mode.boundary),
    }
    return MixedReference(
        state=mixed,
        modes=out_ids,
        signal_modes=base_modes,
        reference_mode=ref_mode_id,
        output_modes=out_ids,
        meta=meta,
    )


def reference_homodyne_detection(
    signal_state: GaussianState,
    reference: ReferenceField | Mapping[str, Any],
    *,
    mode_index: int = 0,
    phi: float = 0.0,
    polarity: int = 1,
    signal_drift: float = 0.0,
    signal_phase_applied: bool = False,
    lo_drift: float = 0.0,
    strong_lo: bool = True,
    signal_source_id: str | None = None,
    signal_reference: ReferenceField | None = None,
) -> DetectionResult:
    """Terminal strong-LO homodyne detection with the actual reference phase."""

    if not isinstance(signal_state, GaussianState):
        raise ReferenceFieldError("signal_state 必须是 GaussianState", code="invalid_type")
    ref_field = _coerce_field(reference)
    _assert_distinct_reference_source(ref_field, signal_source_id, signal_reference)
    if ref_field.power_w <= 0.0:
        raise ReferenceFieldError("本振功率为零，拒绝终端零差归一化输出", code="zero_lo")
    if polarity not in (1, -1):
        raise ReferenceFieldError("极性只能是 +1 或 -1", code="invalid_value")
    if mode_index < 0 or mode_index >= signal_state.nmode:
        raise ReferenceFieldError("mode_index 超出信号态范围", code="invalid_value")
    phi_eff = ref_field.measurement_angle(
        phi,
        signal_drift=signal_drift,
        signal_phase_applied=signal_phase_applied,
        lo_drift=lo_drift,
    )
    mean = float(polarity) * float(homodyne_mean(signal_state, mode_index, phi_eff))
    variance = float(homodyne_var(signal_state, mode_index, phi_eff))
    assumptions = (
        "强相干本振线性化：终端零差读出，不承诺有限本振精确光子计数",
        "相对测量角 phi_eff = phi_set + LO 相位/漂移 - 信号漂移（信号已入态时不重复扣除）",
        _LINEARIZATION_BOUNDARY,
        *ref_field.assumptions,
    )
    boundary = {
        "strong_lo_linearization": bool(strong_lo),
        "waveform_synthesis": "P7 slot waveform synthesis boundary unchanged",
        "reference_power_w": float(ref_field.power_w),
        "reference_phase": float(ref_field.phase),
        "polarity": int(polarity),
        "readout_mode": "terminal_homodyne",
    }
    return DetectionResult(
        mean=mean,
        variance=variance,
        phi_eff=phi_eff,
        polarity=int(polarity),
        reference_power_w=float(ref_field.power_w),
        reference_phase=float(ref_field.phase),
        linearization="strong_lo_linear_v1" if strong_lo else "weak_lo_unsupported",
        assumptions=assumptions,
        boundary=boundary,
    )


def request_reference_use(
    reference: ReferenceField | Mapping[str, Any],
    request: str,
    *,
    signal_state: GaussianState | None = None,
    **kwargs: Any,
) -> Any:
    """Dispatch the two supported classical/quantum requests explicitly.

    ``"homodyne_detection"``/``"strong_lo_homodyne"`` runs terminal linearized
    detection; ``"coherent_injection"``/``"mix_and_propagate"`` converts the
    reference to an explicit Gaussian coherent input and mixes it.
    """

    normalized = str(request).lower()
    if signal_state is None:
        raise ReferenceFieldError("需要 signal_state 作为信号输入", code="missing_field")
    if normalized in {"homodyne_detection", "strong_lo_homodyne", "detection", "homodyne"}:
        return reference_homodyne_detection(signal_state, reference, **kwargs)
    if normalized in {"coherent_injection", "mix_and_propagate", "mix"}:
        return mix_reference_with_signal(reference, signal_state, **kwargs)
    raise ReferenceFieldError(f"不支持的参考场用途请求 {request!r}", code="unsupported_request")
