"""Calibrated receiver chain: balanced mixing, photodiodes and normalization.

Conventions (architecture §6.2, plan B1):
    difference port d = √T a − √(1−T) b
    sum port        s = √(1−T) a + √T b
    photocurrent    I = g_+ n_s − g_- n_d
with ``a`` signal, ``b`` local oscillator (``b = β + δb``), ``g∓`` the
response coefficients of the two ports. Expanding:

    I = A a†a + L b†b + G (a†b + b†a)
    A = g_+(1−T) − g_- T
    L = g_+ T − g_-(1−T)       (LO DC leakage coefficient)
    G = (g_+ + g_-) √(T(1−T))  (interference coefficient)

For a strong coherent LO ``β = |β| e^{iφ}`` with ``|β|² = P_LO Δt / (hν)``
the linearized signal term is ``G √2 |β| x_φ``.  The LO fluctuation term
``L √2 |β| x_lo`` is retained whenever the mix is unbalanced; an ideal
balanced equal-response receiver has ``L = 0`` so the shared LO noise cancels.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.tdm.errors import TdmError

RECEIVER_VERSION = "receiver_v1"
PLANCK_H = 6.62607015e-34
C_LIGHT = 299792458.0


class ReceiverError(TdmError):
    """Raised for incompatible receiver configurations or invalid requests."""

    def __init__(self, message: str, *, code: str = "receiver_invalid") -> None:
        self.code = code
        super().__init__(message)


def _hash_payload(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _finite(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReceiverError(f"{path} 必须是实数", code="invalid_field")
    number = float(value)
    if not math.isfinite(number):
        raise ReceiverError(f"{path} 必须是有限实数", code="invalid_field")
    return number


def _require_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ReceiverError(f"{path} 必须是对象", code="invalid_field")
    return value


@dataclass(frozen=True)
class PortResponse:
    """One photodiode port response.

    Attributes:
        responsivity_a_per_w: Absolute current responsivity in A/W, or ``None``
            when only a normalized calibration value is known.
        quantum_efficiency: Optional photon-to-electron efficiency.
        polarity: ``+1`` or ``-1`` (flipped wiring negates the output).
        bandwidth_hz: Optional 3 dB bandwidth for waveform models.
        dark_current_a: Optional dark current (A).
        reference_plane: Reference plane of this response.
        source: Provenance (``synthetic``/``vendor``/``measured``/``assumption``).
        calibration_version: Calibration record version.
    """

    responsivity_a_per_w: float | None = None
    quantum_efficiency: float | None = None
    polarity: int = 1
    bandwidth_hz: float | None = None
    dark_current_a: float = 0.0
    reference_plane: str = "pd_output"
    source: str = "assumption"
    calibration_version: str = "v0"

    def __post_init__(self) -> None:
        if self.responsivity_a_per_w is not None:
            r = float(self.responsivity_a_per_w)
            if not math.isfinite(r) or r < 0.0:
                raise ReceiverError("responsivity_a_per_w must be finite and >= 0")
            object.__setattr__(self, "responsivity_a_per_w", r)
        if self.quantum_efficiency is not None:
            q = float(self.quantum_efficiency)
            if not math.isfinite(q) or not 0.0 <= q <= 1.0:
                raise ReceiverError("quantum_efficiency must be in [0, 1]")
            object.__setattr__(self, "quantum_efficiency", q)
        if self.polarity not in (1, -1):
            raise ReceiverError("polarity must be +1 or -1")
        if self.bandwidth_hz is not None:
            b = float(self.bandwidth_hz)
            if not math.isfinite(b) or b <= 0.0:
                raise ReceiverError("bandwidth_hz must be positive and finite")
            object.__setattr__(self, "bandwidth_hz", b)
        if not math.isfinite(float(self.dark_current_a)) or self.dark_current_a < 0.0:
            raise ReceiverError("dark_current_a must be finite and >= 0")


@dataclass(frozen=True)
class ReceiverDecision:
    """Resolved receiver model with capability table and provenance.

    Attributes:
        actual_model: ``"strong_lo_linear_v1"`` or
            ``"strong_lo_linear_unbalanced_v1"``.
        beam_splitter_T: Signal transmissivity ``T`` of the 2x2 mixer.
        g_minus: Difference-port response coefficient (includes polarity).
        g_plus: Sum-port response coefficient (includes polarity).
        leakage: ``L = g_+ T − g_-(1−T)``.
        interference: ``G = (g_+ + g_-) √(T(1−T))``.
        signal_absorption: ``A = g_+(1−T) − g_- T``.
        calibration_status: ``"valid"``, ``"review_required"`` or ``"rejected"``.
        diagnostics: List of structured diagnostics.
        available_outputs: Mapping output name -> availability and reason.
        assumptions: Declared physical assumptions.
        dependency_fingerprint: Hash of all depended parameters/versions.
        overridden_losses: Loss terms explicitly replaced or counted once.
        shared_lo_noise: Identifier of the shared LO noise source.
        warnings: Non-fatal notes (e.g. review required).
    """

    actual_model: str
    beam_splitter_T: float
    g_minus: float
    g_plus: float
    leakage: float
    interference: float
    signal_absorption: float
    calibration_status: str
    diagnostics: tuple[dict[str, Any], ...]
    available_outputs: dict[str, dict[str, Any]]
    assumptions: tuple[str, ...]
    dependency_fingerprint: str
    overridden_losses: tuple[dict[str, Any], ...] = ()
    shared_lo_noise: str = "lo:shared"
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": RECEIVER_VERSION,
            "actual_model": self.actual_model,
            "beam_splitter_T": self.beam_splitter_T,
            "g_minus": self.g_minus,
            "g_plus": self.g_plus,
            "leakage": self.leakage,
            "interference": self.interference,
            "signal_absorption": self.signal_absorption,
            "calibration_status": self.calibration_status,
            "diagnostics": list(self.diagnostics),
            "available_outputs": self.available_outputs,
            "assumptions": list(self.assumptions),
            "dependency_fingerprint": self.dependency_fingerprint,
            "overridden_losses": list(self.overridden_losses),
            "shared_lo_noise": self.shared_lo_noise,
            "warnings": list(self.warnings),
        }


def _parse_port(raw: Any, name: str) -> PortResponse:
    if isinstance(raw, PortResponse):
        return raw
    data = dict(_require_mapping(raw, name))
    allowed = {
        "responsivity_a_per_w",
        "quantum_efficiency",
        "polarity",
        "bandwidth_hz",
        "dark_current_a",
        "reference_plane",
        "source",
        "calibration_version",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ReceiverError(f"{name} 含未知字段: {sorted(unknown)}", code="unsupported_field")
    return PortResponse(**data)


def _normalized_response(port: PortResponse) -> float | None:
    """Effective dimensionless response coefficient or None if unknown."""
    pol = float(port.polarity)
    if port.responsivity_a_per_w is not None:
        return pol * port.responsivity_a_per_w
    if port.quantum_efficiency is not None:
        return pol * port.quantum_efficiency
    return None


def resolve_receiver(
    binding: Mapping[str, Any] | Any,
    effective_params: Mapping[str, Any] | None,
    requested_outputs: Sequence[str] | None,
) -> ReceiverDecision:
    """Resolve the actual receiver model, diagnostics and capabilities.

    Args:
        binding: Receiver binding mapping with keys ``beam_splitter``
            (``T``, optional ``port_order``), ``pd_minus``, ``pd_plus``,
            ``lo``, ``efficiency`` (optional claim with ``value`` and
            ``already_included_in_optical_path``/``includes_detector``),
            ``electronic`` (gain, transimpedance_ohm, bandwidth_hz),
            ``reference_plane``, ``technical_noise``, ``calibration_version``.
        effective_params: Machine parameters applied before calibration review.
            Recognized keys override matching binding entries (for example
            ``beam_splitter.T`` or flat ``T``); recorded in fingerprint.
        requested_outputs: Requested output names. Defaults to all known names.

    Returns:
        A :class:`ReceiverDecision`.

    Raises:
        ReceiverError: for negative/non-finite power, invalid transmissivity,
            unsupported port order, duplicated loss counting or missing
            required calibration data for a requested output.
    """

    data = dict(binding) if isinstance(binding, Mapping) else dict(getattr(binding, "__dict__", {}))
    if not data:
        raise ReceiverError("receiver binding is empty")
    allowed = {
        "beam_splitter",
        "pd_minus",
        "pd_plus",
        "lo",
        "efficiency",
        "electronic",
        "reference_plane",
        "technical_noise",
        "calibration_version",
        "shared_lo_noise",
        "source",
        "schema",
        "note",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ReceiverError(f"接收链含未知字段: {sorted(unknown)}", code="unsupported_field")

    eff = dict(effective_params or {})
    diagnostics: list[dict[str, Any]] = []
    warnings: list[str] = []

    # --- Beam splitter / mixer -------------------------------------------
    bs = dict(_require_mapping(data.get("beam_splitter", {}), "beam_splitter"))
    T_raw = bs.get("T", eff.get("beam_splitter.T", bs.get("t_signal")))
    if T_raw is None:
        raise ReceiverError("缺少 beam_splitter.T", code="missing_field")
    T = _finite(T_raw, "beam_splitter.T")
    if not 0.0 < T < 1.0:
        raise ReceiverError("beam_splitter.T 必须在 (0, 1) 内", code="invalid_value")
    port_order = bs.get("port_order", "signal_to_diff")
    if port_order not in {"signal_to_diff", "signal_to_sum"}:
        raise ReceiverError(
            "不支持的混频端口顺序；只支持 signal_to_diff/signal_to_sum",
            code="incompatible_chain",
        )
    if port_order == "signal_to_sum":
        # Swapping ports is equivalent to T -> 1-T with the same response
        # convention (difference port then takes the other output).
        T = 1.0 - T
    for label, val in (("beam_splitter.T", T_raw), ("beam_splitter.phi", bs.get("phi", 0.0))):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise ReceiverError(f"{label} 必须是有限实数")

    # --- Photodiode responses ---------------------------------------------
    pd_minus = _parse_port(data.get("pd_minus", {}), "pd_minus")
    pd_plus = _parse_port(data.get("pd_plus", {}), "pd_plus")
    gm = _normalized_response(pd_minus)
    gp = _normalized_response(pd_plus)
    if gm is None or gp is None:
        if requested_outputs is not None and any(
            o in {"photocurrent", "voltage", "waveform"} for o in requested_outputs
        ):
            raise ReceiverError(
                "缺少单管响应度（A/W 或量子效率），无法输出电流或电压",
                code="unknown_pd_current",
            )
        if (
            pd_minus.quantum_efficiency is None
            and pd_plus.quantum_efficiency is None
            and requested_outputs is not None
        ):
            raise ReceiverError("缺少单管响应度与归一化效率标定", code="unknown_pd_current")
    # Use unit normalized responses when only a normalized calibration exists,
    # and mark internal photocurrent as unavailable.
    g_m = gm if gm is not None else 1.0 * pd_minus.polarity
    g_p = gp if gp is not None else 1.0 * pd_plus.polarity
    balanced = abs(g_m - g_p) < 1e-12 and abs(T - 0.5) < 1e-12
    A = g_p * (1.0 - T) - g_m * T
    L = g_p * T - g_m * (1.0 - T)
    G = (g_p + g_m) * math.sqrt(T * (1.0 - T))
    if abs(G) < 1e-15:
        raise ReceiverError(
            "干涉项系数为零（两端响应抵消或分束比退化），无法线性读出",
            code="incompatible_chain",
        )

    # --- Loss accounting: count once --------------------------------------
    overridden: list[dict[str, Any]] = []
    eff_claim = data.get("efficiency")
    if eff_claim is not None:
        claim = dict(_require_mapping(eff_claim, "efficiency"))
        value = _finite(claim.get("value"), "efficiency.value")
        if not 0.0 < value <= 1.0:
            raise ReceiverError("efficiency.value 必须在 (0, 1] 内", code="invalid_value")
        if claim.get("already_included_in_optical_path") and not claim.get("replaces", False):
            raise ReceiverError(
                f"效率 {value:.4f} 已在光路端口损耗 E_port 中计入，重复计损已拒绝",
                code="duplicate_loss",
            )
        overridden.append(
            {
                "value": value,
                "scope": "replaces_optical_and_detector" if claim.get("replaces") else "detector",
                "source": claim.get("source", "assumption"),
                "calibration_version": claim.get("calibration_version", "v0"),
            }
        )
        # Apply at detector reference plane (effective transmission).
        scale = math.sqrt(value)
        g_m *= scale
        g_p *= scale
        A *= value
        L = g_p * T - g_m * (1.0 - T)
        G = (g_p + g_m) * math.sqrt(T * (1.0 - T))

    # --- LO validation -----------------------------------------------------
    lo = dict(_require_mapping(data.get("lo", {}), "lo"))
    power = _finite(lo.get("power_w"), "lo.power_w")
    if power < 0.0:
        raise ReceiverError("lo.power_w 不能为负", code="invalid_value")
    if power <= 0.0:
        raise ReceiverError("本振功率为零，拒绝归一化输出", code="zero_lo")
    freq = lo.get("frequency_hz")
    wavelength = lo.get("wavelength_m")
    if freq is None and wavelength is None:
        raise ReceiverError("lo 缺少 frequency_hz 或 wavelength_m", code="missing_field")
    if wavelength is not None:
        wavelength = _finite(wavelength, "lo.wavelength_m")
        if wavelength <= 0.0:
            raise ReceiverError("lo.wavelength_m 必须为正", code="invalid_value")
    phase = _finite(lo.get("phase", 0.0), "lo.phase")
    if lo.get("matched") is False:
        raise ReceiverError(
            "本振与信号的偏振/空间/时间匹配未声明，拒绝开放工程读出",
            code="unmatched_lo",
        )
    reference_plane = data.get("reference_plane", "optical_input")

    # --- Electronic chain (unknown response => photocurrent/voltage unavailable)
    electronic = dict(data.get("electronic", {})) if data.get("electronic") else {}
    has_gain = any(k in electronic for k in ("transimpedance_ohm", "gain_v_per_a"))
    has_bandwidth = "bandwidth_hz" in electronic or pd_minus.bandwidth_hz is not None

    # --- Calibration review on unbalanced / PD change ---------------------
    calibration_version = data.get("calibration_version", "v0")
    calibration_status = "valid"
    if eff_claim is not None:
        claim = dict(_require_mapping(eff_claim, "efficiency"))
        claimed_balanced = claim.get("assumed_balanced", True)
        claimed_pd_equal = claim.get("assumed_pd_equal", True)
        if claimed_balanced and not balanced:
            calibration_status = "review_required"
            warnings.append(
                f"分束比 T={T:.6g} 偏离 0.5，原整机效率标定 "
                f"{claim.get('value')} 依赖平衡条件，待复核"
            )
        if claimed_pd_equal and abs(g_m + g_p) > 1e-12 and abs(g_m - g_p) > 1e-12:
            calibration_status = "review_required"
            warnings.append("两端响应度不等，原平衡标定待复核")
        if claim.get("pd_responsivity") is not None:
            for port_name, port in (("pd_minus", pd_minus), ("pd_plus", pd_plus)):
                old = claim["pd_responsivity"].get(port_name)
                new = port.responsivity_a_per_w
                if old is not None and new is not None and abs(float(old) - float(new)) > 1e-12:
                    calibration_status = "review_required"
                    warnings.append(f"{port_name} 响应度已改变，原标定待复核")
        if claim.get("pd_polarity") is not None:
            for port_name, port in (("pd_minus", pd_minus), ("pd_plus", pd_plus)):
                old_pol = claim["pd_polarity"].get(port_name)
                if old_pol is not None and int(old_pol) != int(port.polarity):
                    calibration_status = "review_required"
                    warnings.append(f"{port_name} 极性已改变，原标定待复核")
        if calibration_status == "review_required":
            # Explicit linear model can proceed with full parameters; otherwise
            # reject when asked for a calibrated quantitative output.
            full = all(p.responsivity_a_per_w is not None for p in (pd_minus, pd_plus))
            if (
                not full
                and requested_outputs is not None
                and any(o in {"photocurrent", "voltage"} for o in requested_outputs)
            ):
                raise ReceiverError(
                    "平衡标定已失效，且缺少显式线性模型所需的两管响应度",
                    code="calibration_review_required",
                )
            diagnostics.append(
                {
                    "code": "calibration_review_required",
                    "message": "原标定依赖旧平衡/响应条件，已标记待复核",
                    "model": "explicit_linear_unbalanced",
                }
            )

    actual_model = (
        "strong_lo_linear_v1"
        if balanced and calibration_status == "valid"
        else "strong_lo_linear_unbalanced_v1"
    )

    # --- Capability table --------------------------------------------------
    absolute_pd = (
        pd_minus.responsivity_a_per_w is not None and pd_plus.responsivity_a_per_w is not None
    )
    explicit_requests = requested_outputs is not None
    if requested_outputs is not None:
        requested = list(requested_outputs)
    else:
        requested = [
            "normalized_quadrature",
            "photocurrent",
            "voltage",
            "waveform",
            "internal_photodiode_current",
        ]
    outputs: dict[str, dict[str, Any]] = {}
    for name in requested:
        if name == "normalized_quadrature":
            outputs[name] = {
                "available": True,
                "reason": "强本振线性化后按同链标定归一化",
                "unit": "vacuum-normalized quadrature (vacuum variance 1/2)",
            }
        elif name == "photocurrent":
            avail = absolute_pd
            outputs[name] = {
                "available": avail,
                "reason": "缺少单管响应度（A/W），内部光电流不可用"
                if not avail
                else "按 A/W 和参考面换算",
                "unit": "A",
            }
        elif name == "voltage":
            avail = absolute_pd and has_gain
            reason = (
                "缺少跨阻增益，电压不可用"
                if not has_gain
                else ("缺少单管响应度（A/W）" if not absolute_pd else "跨阻后电压")
            )
            outputs[name] = {"available": avail, "reason": reason, "unit": "V"}
        elif name == "waveform":
            avail = absolute_pd and has_gain
            outputs[name] = {
                "available": avail,
                "reason": "需要单管响应度（A/W）、电子增益和有限带宽"
                if not avail
                else "按响应算子传播",
                "unit": "V",
                "has_bandwidth": has_bandwidth,
            }
        elif name == "internal_photodiode_current":
            avail = (
                absolute_pd and pd_minus.reference_plane == pd_plus.reference_plane == "pd_output"
            )
            outputs[name] = {
                "available": avail,
                "reason": "需要两只光电二极管的独立参考面绝对响应模型"
                if not avail
                else "单管电流（按响应度与参考面）",
                "unit": "A",
            }
        else:
            raise ReceiverError(f"不支持的接收链输出 {name!r}", code="unsupported_output")
    if explicit_requests:
        missing = [n for n, info in outputs.items() if not info["available"]]
        if missing:
            details = "; ".join(f"{n}: {outputs[n]['reason']}" for n in missing)
            raise ReceiverError(f"请求的接收链输出不可用（{details}）", code="unknown_pd_current")

    fp_payload = {
        "version": RECEIVER_VERSION,
        "T": T,
        "port_order": port_order,
        "pd_minus": pd_minus.__dict__,
        "pd_plus": pd_plus.__dict__,
        "lo": {"power_w": power, "frequency_hz": freq, "wavelength_m": wavelength, "phase": phase},
        "efficiency": None if eff_claim is None else dict(eff_claim),
        "electronic": electronic,
        "reference_plane": reference_plane,
        "calibration_version": calibration_version,
        "effective_params": {k: str(v) for k, v in sorted(eff.items())},
    }
    fingerprint = _hash_payload(fp_payload)
    assumptions = (
        "强相干本振线性化（有限本振精确计数不支持）",
        "信号与本振偏振、空间和模式匹配",
        "单管响应为线性增益；未建模相位漂移按后验不可用处理",
        "真空方差 1/2，ħ=1，xxpp",
        "合成参数，仅用于软件验证（无实测数据时）"
        if data.get("source", "synthetic") == "synthetic"
        else "参数来源见标定记录",
    )
    if balanced:
        diagnostics.append(
            {"code": "balanced_equal_response", "message": "平衡等响应，本振共模噪声抵消"}
        )
    else:
        diagnostics.append(
            {
                "code": "unbalanced_or_unequal_response",
                "message": "保留本振涨落泄漏项 L 与共享技术噪声",
                "leakage": L,
            }
        )
    return ReceiverDecision(
        actual_model=actual_model,
        beam_splitter_T=T,
        g_minus=g_m,
        g_plus=g_p,
        leakage=L,
        interference=G,
        signal_absorption=A,
        calibration_status=calibration_status,
        diagnostics=tuple(diagnostics),
        available_outputs=outputs,
        assumptions=assumptions,
        dependency_fingerprint=fingerprint,
        overridden_losses=tuple(overridden),
        shared_lo_noise=data.get("shared_lo_noise", "lo:shared"),
        warnings=tuple(warnings),
    )


@dataclass(frozen=True)
class ReceiverMap:
    """Linearly mapped receiver readout for one LO/time-basis configuration.

    Attributes:
        decision: Source decision.
        beta: Complex LO amplitude in the mode (``|β|² = P Δt / (hν)``).
        photon_flux: ``P_LO / (hν)`` in photons/s.
        window_s: Integration window / rectangular mode duration.
        quadrature_gain: Current response per unit ``x_φ`` (signal terms).
        lo_noise_gain: Current response per unit LO quadrature fluctuation.
        dc_current: Mean DC current from LO leakage and dark current.
        shot_var: Variance of readout in normalized quadrature units for a
            vacuum signal (1/2 for an ideal balanced receiver).
        normalized_scale: Current per unit normalized quadrature.
        time_basis: Declared temporal basis version.
        version: Map model version.
    """

    decision: ReceiverDecision
    beta: complex
    photon_flux: float
    window_s: float
    quadrature_gain: float
    lo_noise_gain: float
    dc_current: float
    shot_var: float
    normalized_scale: float
    frequency_hz: float = 0.0
    time_basis: str = "rectangular"
    version: str = "receiver_map_v1"

    @property
    def phase(self) -> float:
        return float(np.angle(self.beta))

    @property
    def power_w(self) -> float:
        return self.photon_flux * PLANCK_H * self.frequency_hz

    def mean_current(self, x_phi: float) -> float:
        """Mean photocurrent for signal quadrature mean ``x_phi``."""
        return self.dc_current + self.quadrature_gain * float(x_phi)

    def mean_voltage(self, x_phi: float, transimpedance_ohm: float) -> float:
        """Mean voltage after transimpedance gain."""
        return self.mean_current(x_phi) * float(transimpedance_ohm)

    def normalized_quadrature(self, current: float) -> float:
        """Convert a current to the normalized quadrature scale."""
        if abs(self.normalized_scale) < 1e-30:
            raise ReceiverError("receiver gain is zero; cannot normalize", code="zero_gain")
        return (float(current) - self.dc_current) / self.normalized_scale

    def predict_quadrature_variance(self, signal_var: float = 0.5) -> float:
        """Variance of the normalized readout for a given signal quadrature variance.

        For an unbalanced mixer the shared LO fluctuation adds
        ``(L/G)² · 1/2`` in normalized quadrature units.
        """
        G = abs(self.decision.interference)
        ratio_sq = 0.0 if G == 0.0 else (self.decision.leakage / G) ** 2
        return float(signal_var) + ratio_sq * 0.5

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "decision": self.decision.to_dict(),
            "beta_real": self.beta.real,
            "beta_imag": self.beta.imag,
            "photon_flux": self.photon_flux,
            "window_s": self.window_s,
            "quadrature_gain": self.quadrature_gain,
            "lo_noise_gain": self.lo_noise_gain,
            "dc_current": self.dc_current,
            "shot_var": self.shot_var,
            "normalized_scale": self.normalized_scale,
            "frequency_hz": self.frequency_hz,
            "time_basis": self.time_basis,
        }


def _lo_frequency(lo: Mapping[str, Any]) -> float:
    if lo.get("frequency_hz") is not None:
        return _finite(lo["frequency_hz"], "lo.frequency_hz")
    wavelength = _finite(lo["wavelength_m"], "lo.wavelength_m")
    if wavelength <= 0.0:
        raise ReceiverError("lo.wavelength_m must be positive")
    return C_LIGHT / wavelength


def linearize_receiver(
    decision: ReceiverDecision,
    lo: Mapping[str, Any],
    time_basis: Any,
) -> ReceiverMap:
    """Linearize a resolved receiver for a given LO and temporal basis.

    Args:
        decision: Result of :func:`resolve_receiver`.
        lo: LO mapping with ``power_w``, ``phase`` and ``frequency_hz`` or
            ``wavelength_m``.
        time_basis: :class:`cvsim.tdm.temporal_delay.SlotWindowBasis` or mapping
            with ``width_s`` (rectangular window) and optional ``version``.

    Returns:
        A :class:`ReceiverMap`.

    Raises:
        ReceiverError: for non-positive window, negative power or missing
            mode function overlap.
    """

    lo_map = dict(_require_mapping(lo, "lo"))
    power = _finite(lo_map.get("power_w"), "lo.power_w")
    if power < 0.0:
        raise ReceiverError("lo.power_w must be >= 0", code="invalid_value")
    if power <= 0.0:
        raise ReceiverError("本振功率为零，拒绝归一化输出", code="zero_lo")
    freq = _lo_frequency(lo_map)
    phase = _finite(lo_map.get("phase", 0.0), "lo.phase")
    if hasattr(time_basis, "width_s"):
        width = float(time_basis.width_s)
        basis_version = getattr(time_basis, "version", "slot_rect")
    elif isinstance(time_basis, Mapping):
        width = _finite(time_basis.get("width_s"), "time_basis.width_s")
        basis_version = str(time_basis.get("version", "slot_rect"))
    else:
        raise ReceiverError("time_basis needs width_s (rectangular mode window)")
    if width <= 0.0:
        raise ReceiverError("time window must be positive")
    photon_flux = power / (PLANCK_H * freq)
    beta_abs = math.sqrt(photon_flux * width)
    beta = beta_abs * complex(math.cos(phase), math.sin(phase))
    G = decision.interference
    L = decision.leakage
    quadrature_gain = G * math.sqrt(2.0) * beta_abs
    lo_noise_gain = L * math.sqrt(2.0) * beta_abs
    # DC: LO photons leaking through unbalanced mixer + dark currents are not in
    # decision; include the LO DC term L |β|².
    dc_current = L * beta_abs * beta_abs
    # Normalized quadrature current scale for a balanced unit-response chain:
    # x_φ maps to G√2|β|, ideal G=1 gives √2|β|.
    normalized_scale = quadrature_gain
    shot_var = 0.5 * (1.0 + (L / G) ** 2)
    if abs(normalized_scale) < 1e-30:
        shot_var = float("inf")
        normalized_scale = 0.0
    return ReceiverMap(
        decision=decision,
        beta=beta,
        photon_flux=photon_flux,
        window_s=width,
        quadrature_gain=quadrature_gain,
        lo_noise_gain=lo_noise_gain,
        dc_current=dc_current,
        shot_var=shot_var,
        normalized_scale=normalized_scale,
        frequency_hz=freq,
        time_basis=basis_version,
    )
