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
