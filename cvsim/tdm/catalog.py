"""Device metadata for the optical network workbench.

Generated from the P1 device factories and control parameters so the browser
catalog cannot drift from the executable kernel.  Pure Python: no FastAPI,
no I/O.
"""

from __future__ import annotations

from typing import Any

SCHEMA = "optical_network_v1"
LIBRARY_VERSION = "1"
DEFAULT_CLOCK_PERIOD_S = 40e-9
DEFAULT_BASIS = "discrete_orthogonal"

_FINITE = {"kind": "finite"}


def _param(
    type_: str,
    unit: str,
    domain: dict[str, Any],
    default: Any,
    *,
    bindable: bool = False,
    modes: tuple[str, ...] = ("theory", "sample"),
    label: str = "",
) -> dict[str, Any]:
    return {
        "type": type_,
        "unit": unit,
        "domain": domain,
        "default": default,
        "bindable": bindable,
        "modes": list(modes),
        "label": label or type_,
    }


def _port(
    name: str, direction: str, signal: str, *, basis_required: bool
) -> dict[str, Any]:
    return {
        "name": name,
        "direction": direction,
        "signal": signal,
        "basis_required": basis_required,
    }


def _optical_in(name: str) -> dict[str, Any]:
    return _port(name, "in", "optical", basis_required=True)


def _optical_out(name: str) -> dict[str, Any]:
    return _port(name, "out", "optical", basis_required=True)


def _classical_out(name: str = "out") -> dict[str, Any]:
    return _port(name, "out", "classical", basis_required=False)


SIGNAL_CATALOG_VERSION = "signal_library_v1"
SIGNAL_KINDS = ("optical", "analog", "digital", "control")


def _signal_port(
    name: str,
    direction: str,
    signal: str,
    unit: str,
    *,
    fanout: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if fanout is None:
        fanout = "readonly_fanout" if signal == "digital" else "single"
    base_meta: dict[str, Any] = {}
    if signal == "optical":
        base_meta = {
            "wavelength_m": 1.55e-6,
            "polarization": "matched",
            "basis": DEFAULT_BASIS,
            "phase_reference": "optical_input",
        }
    elif signal == "analog":
        base_meta = {"reference_plane": "chain"}
    elif signal == "digital":
        base_meta = {
            "encoding": "synthetic_equal_width",
            "sample_timing": {"clock": "clock_v1", "sample_rate_hz": 1e9},
            "available_lag_s": 0.0,
        }
    elif signal == "control":
        base_meta = {
            "target": None,
            "param": "theta",
            "unit": "rad",
            "hold": "slot_hold",
        }
    if metadata:
        base_meta.update(metadata)
    return {
        "name": name,
        "direction": direction,
        "signal": signal,
        "unit": unit,
        "clock": "network",
        "fanout": fanout,
        "metadata": base_meta,
    }


def _sparam(
    type_: str,
    default: Any = None,
    *,
    required: bool = False,
    domain: dict[str, Any] | None = None,
    label: str = "",
) -> dict[str, Any]:
    return {
        "type": type_,
        "default": default,
        "required": required,
        "domain": domain or _FINITE,
        "label": label or type_,
    }


def signal_device_catalog() -> dict[str, Any]:
    """Return the versioned P8 engineering signal device library.

    These devices are deliberately separate from :func:`device_catalog` so the
    optical network file layer keeps its P1 device set untouched.  Every port
    declares direction, signal class, unit, clock and fanout rule plus the
    class-specific metadata required by P8 (optical mode/reference, digital
    encoding/timing, control target/parameter/hold).
    """
    positive = {"kind": "positive"}
    nonneg = {"kind": "nonnegative"}
    devices: dict[str, dict[str, Any]] = {
        "lo_source": {
            "label": "共享本振源",
            "version": 1,
            "ports": [
                _signal_port(
                    "out",
                    "out",
                    "optical",
                    "optical_field",
                    metadata={"phase_reference": "shared_lo"},
                )
            ],
            "params": {
                "power_w": _sparam("real", None, domain=nonneg, label="源功率 W"),
                "phase": _sparam("real", None, label="源相位 rad"),
                "wavelength_m": _sparam("real", None, domain=positive, label="波长 m"),
                "frequency_hz": _sparam("real", None, domain=positive, label="频率 Hz"),
                "polarization": _sparam("string", None, label="偏振"),
                "reference_phase": _sparam("real", None, label="参考相位 rad"),
                "mode_identity": _sparam("string", None, label="时间模身份"),
                "state_kind": _sparam(
                    "string",
                    None,
                    domain={"kind": "enum", "values": ["power_only", "known_coherent"]},
                    label="量子态已知程度",
                ),
                "entangled": _sparam("bool", None, label="是否已有外部纠缠"),
                "source_id": _sparam("string", None, label="源标识"),
            },
        },
        "mixer_beamsplitter": {
            "label": "混频分束器",
            "version": 1,
            "ports": [
                _signal_port("signal", "in", "optical", "optical_field"),
                _signal_port("lo", "in", "optical", "optical_field"),
                _signal_port("diff", "out", "optical", "optical_field"),
                _signal_port("sum", "out", "optical", "optical_field"),
            ],
            "params": {
                "T": _sparam(
                    "real",
                    0.5,
                    domain={"kind": "range", "min": 0.0, "max": 1.0},
                    label="信号透射率 T",
                ),
                "phi": _sparam("real", 0.0, label="混频相对相位 φ"),
                "port_order": _sparam(
                    "string",
                    "signal_to_diff",
                    domain={"kind": "enum", "values": ["signal_to_diff", "signal_to_sum"]},
                    label="混频端口顺序",
                ),
            },
        },
        "optical_beamsplitter": {
            "label": "显式光学分束器",
            "version": 1,
            "ports": [
                _signal_port("in0", "in", "optical", "optical_field"),
                _signal_port("in1", "in", "optical", "optical_field"),
                _signal_port("out0", "out", "optical", "optical_field"),
                _signal_port("out1", "out", "optical", "optical_field"),
            ],
            "params": {
                "theta": _sparam("real", -0.7853981633974483, label="混合角 θ"),
                "phi": _sparam("real", 0.0, label="相对相位 φ"),
                "polarity": _sparam(
                    "integer", None, domain={"kind": "enum", "values": [1, -1]}, label="极性"
                ),
            },
        },
        "optical_phase": {
            "label": "光学相移",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "optical", "optical_field"),
                _signal_port("out", "out", "optical", "optical_field"),
            ],
            "params": {
                "theta": _sparam("real", None, label="相移 θ rad"),
                "polarity": _sparam(
                    "integer", None, domain={"kind": "enum", "values": [1, -1]}, label="极性"
                ),
            },
        },
        "optical_loss": {
            "label": "光学损耗",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "optical", "optical_field"),
                _signal_port("out", "out", "optical", "optical_field"),
            ],
            "params": {
                "T": _sparam(
                    "real",
                    None,
                    domain={"kind": "range", "min": 0.0, "max": 1.0},
                    label="功率透射率 T",
                ),
                "polarity": _sparam(
                    "integer", None, domain={"kind": "enum", "values": [1, -1]}, label="极性"
                ),
            },
        },
        "photodiode": {
            "label": "光电二极管",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "optical", "optical_field"),
                _signal_port("out", "out", "analog", "A"),
            ],
            "params": {
                "responsivity_a_per_w": _sparam(
                    "real", None, required=True, domain=nonneg, label="响应度 A/W"
                ),
                "polarity": _sparam(
                    "integer", 1, domain={"kind": "enum", "values": [1, -1]}, label="极性"
                ),
                "bandwidth_hz": _sparam("real", None, domain=positive, label="带宽 Hz"),
                "dark_current_a": _sparam("real", 0.0, domain=nonneg, label="暗电流 A"),
                "reference_plane": _sparam("string", "pd_output", label="参考面"),
            },
        },
        "differential_amplifier": {
            "label": "差分放大器",
            "version": 1,
            "ports": [
                _signal_port("minus", "in", "analog", "A"),
                _signal_port("plus", "in", "analog", "A"),
                _signal_port("out", "out", "analog", "A"),
            ],
            "params": {
                "gain": _sparam("real", 1.0, label="差分增益"),
                "bandwidth_hz": _sparam("real", None, domain=positive, label="带宽 Hz"),
            },
        },
        "transimpedance": {
            "label": "跨阻级",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "analog", "A"),
                _signal_port("out", "out", "analog", "V"),
            ],
            "params": {
                "transimpedance_ohm": _sparam(
                    "real", None, required=True, domain=positive, label="跨阻 Ω"
                ),
                "bandwidth_hz": _sparam("real", None, domain=positive, label="带宽 Hz"),
            },
        },
        "linear_filter": {
            "label": "线性滤波器",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "analog", "any"),
                _signal_port("out", "out", "analog", "any"),
            ],
            "params": {
                "model": _sparam(
                    "string",
                    "unknown",
                    domain={
                        "kind": "enum",
                        "values": ["fir", "single_pole", "delay_only", "unknown"],
                    },
                    label="滤波器模型",
                ),
                "fir_coeffs": _sparam("real_list", None, label="FIR 系数"),
                "fc_hz": _sparam("real", None, domain=positive, label="截止频率 Hz"),
                "bandwidth_hz": _sparam("real", None, domain=positive, label="带宽 Hz"),
                "dc_gain": _sparam("real", 1.0, label="直流增益"),
                "delay_s": _sparam("real", 0.0, domain=nonneg, label="纯延时 s"),
                "delay_slots": _sparam(
                    "integer", 0, domain={"kind": "integer", "min": 0}, label="延时槽"
                ),
                "unit": _sparam("string", "any", label="输出单位"),
            },
        },
        "adc": {
            "label": "模数转换器",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "analog", "V"),
                _signal_port(
                    "out",
                    "out",
                    "digital",
                    "code",
                    metadata={
                        "encoding": "synthetic_equal_width",
                        "sample_timing": {"clock": "clock_v1", "sample_rate_hz": 1e9},
                        "available_lag_s": 0.0,
                    },
                ),
            ],
            "params": {
                "bits": _sparam(
                    "integer",
                    None,
                    required=True,
                    domain={"kind": "integer", "min": 1},
                    label="位数",
                ),
                "vmin": _sparam("real", None, required=True, label="低端 V"),
                "vmax": _sparam("real", None, required=True, label="高端 V"),
                "encoding": _sparam(
                    "string",
                    "synthetic_equal_width",
                    domain={
                        "kind": "enum",
                        "values": ["synthetic_equal_width", "explicit_device_codebook"],
                    },
                    label="编码",
                ),
                "thresholds": _sparam("real_list", None, label="阈值"),
                "saturation": _sparam("bool", True, label="饱和标记"),
                "delivery_latency_s": _sparam("real", 0.0, domain=nonneg, label="交付延迟 s"),
                "source": _sparam("string", "synthetic", label="来源"),
            },
        },
        "integrator": {
            "label": "积分窗提取器",
            "version": 1,
            "ports": [
                _signal_port(
                    "in",
                    "in",
                    "digital",
                    "code",
                    metadata={
                        "encoding": "any",
                        "sample_timing": {
                            "clock": "any",
                            "sample_rate_hz": "any",
                        },
                        "available_lag_s": "any",
                    },
                ),
                _signal_port(
                    "out",
                    "out",
                    "digital",
                    "window_value",
                    metadata={
                        "encoding": "window_value_v1",
                        "sample_timing": {"clock": "clock_v1", "sample_rate_hz": 1e9},
                        "available_lag_s": 0.0,
                    },
                ),
            ],
            "params": {
                "windows": _sparam("windows", None, required=True, label="积分窗"),
                "calibration_version": _sparam("string", "synthetic-v1", label="标定版本"),
                "output_mode": _sparam(
                    "string",
                    "calibrated_analog",
                    domain={"kind": "enum", "values": ["calibrated_analog", "code_center"]},
                    label="窗口数值约定",
                ),
            },
        },
        "linear_controller": {
            "label": "线性控制器",
            "version": 1,
            "ports": [
                _signal_port(
                    "in",
                    "in",
                    "digital",
                    "window_value",
                    metadata={
                        "encoding": "any",
                        "sample_timing": {
                            "clock": "any",
                            "sample_rate_hz": "any",
                        },
                        "available_lag_s": "any",
                    },
                ),
                _signal_port("out", "out", "control", "rad"),
            ],
            "params": {
                "gain": _sparam("real", 1.0, label="控制增益"),
                "offset": _sparam("real", 0.0, label="控制偏置"),
                "computation_delay_s": _sparam("real", None, domain=nonneg, label="控制计算延迟 s"),
                "sub_slot": _sparam("bool", False, label="槽内生效请求"),
                "effective_offset_s": _sparam("real", 0.0, label="槽内生效偏移 s"),
            },
        },
        "phase_driver": {
            "label": "相位驱动",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "control", "rad"),
                _signal_port("out", "out", "control", "rad"),
            ],
            "params": {
                "delay_s": _sparam("real", 0.0, domain=nonneg, label="驱动延迟 s"),
                "hold": _sparam(
                    "string",
                    "slot_hold",
                    domain={"kind": "enum", "values": ["slot_hold", "event_hold"]},
                    label="保持规则",
                ),
                "sub_slot": _sparam("bool", False, label="槽内生效请求"),
            },
        },
        "adder": {
            "label": "模拟加法器",
            "version": 1,
            "ports": [
                _signal_port("a", "in", "analog", "any"),
                _signal_port("b", "in", "analog", "any"),
                _signal_port("out", "out", "analog", "any"),
            ],
            "params": {
                "gain_a": _sparam("real", 1.0, label="a 增益"),
                "gain_b": _sparam("real", 1.0, label="b 增益"),
            },
        },
        "signal_delay": {
            "label": "信号延时",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "analog", "any"),
                _signal_port("out", "out", "analog", "any"),
            ],
            "params": {
                "delay_slots": _sparam(
                    "integer",
                    None,
                    required=True,
                    domain={"kind": "integer", "min": 1},
                    label="延时槽数",
                ),
            },
        },
        "control_delay": {
            "label": "控制延时",
            "version": 1,
            "ports": [
                _signal_port("in", "in", "control", "rad"),
                _signal_port("out", "out", "control", "rad"),
            ],
            "params": {
                "delay_slots": _sparam(
                    "integer", 0, domain={"kind": "integer", "min": 0}, label="延时槽数"
                ),
                "delay_s": _sparam("real", 0.0, domain=nonneg, label="延时 s"),
            },
        },
    }
    return {
        "schema": "signal_device_catalog_v1",
        "library_version": SIGNAL_CATALOG_VERSION,
        "signal_kinds": list(SIGNAL_KINDS),
        "devices": devices,
    }


def device_catalog() -> dict[str, Any]:
    """Return the versioned device library used by files and the canvas.

    The returned mapping is freshly built and JSON-serializable.  Device
    kinds equal :data:`cvsim.tdm.network.SUPPORTED_DEVICE_KINDS`; the
    declaration-only ``filter`` device is deliberately absent.
    """

    modes_both = ("theory", "sample")
    devices: dict[str, dict[str, Any]] = {
        "vacuum": {
            "label": "真空源",
            "version": 1,
            "direction": "source",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_out("out")],
            "params": {},
        },
        "coherent": {
            "label": "相干源",
            "version": 1,
            "direction": "source",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_out("out")],
            "params": {
                "alpha": _param(
                    "complex", "dimensionless", _FINITE, [0.0, 0.0], label="振幅 α"
                )
            },
        },
        "squeezed": {
            "label": "压缩源",
            "version": 1,
            "direction": "source",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_out("out")],
            "params": {
                "r": _param("real", "dimensionless", _FINITE, 0.0, label="压缩 r"),
                "phi": _param("real", "rad", _FINITE, 0.0, label="压缩角 φ"),
            },
        },
        "beamsplitter": {
            "label": "分束器",
            "version": 1,
            "direction": "forward",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [
                _optical_in("in0"),
                _optical_in("in1"),
                _optical_out("out0"),
                _optical_out("out1"),
            ],
            "params": {
                "theta": _param(
                    "real", "rad", _FINITE, -0.7853981633974483,
                    bindable=True, label="混合角 θ",
                ),
                "phi": _param(
                    "real", "rad", _FINITE, 0.0, bindable=True, label="相对相位 φ"
                ),
            },
        },
        "phase": {
            "label": "相移器",
            "version": 1,
            "direction": "forward",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_in("in"), _optical_out("out")],
            "params": {
                "theta": _param(
                    "real", "rad", _FINITE, 0.0, bindable=True, label="相移 θ"
                )
            },
        },
        "displace": {
            "label": "位移器",
            "version": 1,
            "direction": "forward",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_in("in"), _optical_out("out")],
            "params": {
                "alpha": _param(
                    "complex", "dimensionless", _FINITE, [0.0, 0.0],
                    bindable=True, label="位移 α",
                )
            },
        },
        "loss": {
            "label": "损耗",
            "version": 1,
            "direction": "forward",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_in("in"), _optical_out("out")],
            "params": {
                "T": _param(
                    "real", "transmissivity",
                    {"kind": "range", "min": 0.0, "max": 1.0},
                    0.95, label="透射率 T",
                )
            },
        },
        "delay": {
            "label": "延时线",
            "version": 1,
            "direction": "forward",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_in("in"), _optical_out("out")],
            "params": {
                "d": _param(
                    "integer", "slots",
                    {"kind": "integer", "min": 1},
                    1, label="延时槽数 d",
                )
            },
        },
        "homodyne": {
            "label": "零差探测器",
            "version": 1,
            "direction": "forward",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_in("in"), _classical_out("out")],
            "params": {
                "phi": _param(
                    "real", "rad", _FINITE, 0.0, bindable=True,
                    label="测量角 φ",
                )
            },
        },
        "heterodyne": {
            "label": "外差探测器",
            "version": 1,
            "direction": "forward",
            "runnable": True,
            "modes": ["sample"],
            "ports": [_optical_in("in"), _classical_out("out")],
            "params": {},
        },
        "keep": {
            "label": "保留端",
            "version": 1,
            "direction": "sink",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_in("in")],
            "params": {},
        },
        "discard": {
            "label": "丢弃端",
            "version": 1,
            "direction": "sink",
            "runnable": True,
            "modes": list(modes_both),
            "ports": [_optical_in("in")],
            "params": {},
        },
    }
    return {
        "schema": SCHEMA,
        "library_version": LIBRARY_VERSION,
        "default_clock_period_s": DEFAULT_CLOCK_PERIOD_S,
        "default_basis": {
            "name": DEFAULT_BASIS,
            "kind": "discrete",
            "orthogonal": True,
            "windows": [[0, 1]],
            "period_s": None,
        },
        "devices": devices,
    }
