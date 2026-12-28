"""P8.8 iter14: 覆盖 signal_graph._validate_port_metadata_keys、
reference_field 校验/兼容/反序列化、signal_compiler._resolve_alias/_dep_pairs、
以及 incremental._resolve_change 的真实分支。"""

from __future__ import annotations

import math

import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.incremental import Change, IncrementalCache, IncrementalError, _resolve_change
from cvsim.tdm.network import Connection, Instance, Network, PortSpec
from cvsim.tdm.reference_field import (
    ReferenceField,
    ReferenceFieldError,
    _check_field_compatibility,
    _field_from_mapping,
)
from cvsim.tdm.runtime import RunConfig
from cvsim.tdm.signal_compiler import _dep_pairs, _FlatDevice, _resolve_alias
from cvsim.tdm.signal_graph import (
    SignalDevice,
    SignalGraphError,
    SignalPort,
    _validate_port_metadata_keys,
)


def test_validate_port_metadata_keys_optical_checks() -> None:
    port = SignalPort(
        name="out",
        direction="out",
        signal="optical",
        unit="sqrt_W",
        clock="slot",
        fanout="single",
        metadata={},
    )
    _validate_port_metadata_keys(
        port,
        {
            "wavelength_m": 1550e-9,
            "polarization": "H",
            "basis": "rect",
            "width_s": 1e-9,
            "basis_version": "v1",
            "phase_reference": "lo",
        },
        location="dev.ports.out",
        instance="dev",
    )
    for meta, code in (
        ({"unknown_x": 1}, "unsupported_field"),
        ({"wavelength_m": -1.0}, "invalid_value"),
        ({"polarization": 123}, "invalid_type"),
        ({"basis": 123}, "invalid_type"),
        ({"width_s": 0.0}, "invalid_value"),
        ({"basis_version": 42}, "invalid_type"),
        ({"phase_reference": []}, "invalid_type"),
    ):
        with pytest.raises(SignalGraphError) as exc:
            _validate_port_metadata_keys(port, meta, location="dev.ports.out", instance="dev")
        assert exc.value.code == code


def test_reference_field_post_init_compat_and_mapping() -> None:
    # amplitude -> power & phase 推算
    f_amp = ReferenceField(source_id="lo1", amplitude=3.0 + 4.0j, power_w=0.0, phase=0.0)
    assert math.isclose(f_amp.power_w, 25.0)
    assert math.isclose(f_amp.phase, math.atan2(4.0, 3.0))

    # power & phase -> amplitude 推算
    f_pow = ReferenceField(source_id="lo2", amplitude=0j, power_w=4.0, phase=math.pi / 2)
    assert math.isclose(f_pow.amplitude.real, 0.0, abs_tol=1e-12)
    assert math.isclose(f_pow.amplitude.imag, 2.0)

    # 非法标量校验
    for kwargs, code in (
        ({"power_w": -1.0}, "invalid_value"),
        ({"wavelength_m": 0.0}, "invalid_value"),
        ({"polarity": 2}, "invalid_value"),
        ({"transmission": -0.1}, "invalid_value"),
        ({"slot": -1}, "invalid_slot"),
        ({"slot": True}, "invalid_slot"),
        ({"mode_width_s": 0.0}, "invalid_value"),
        ({"mode_basis_version": "   "}, "invalid_value"),
    ):
        with pytest.raises(ReferenceFieldError) as exc:
            ReferenceField(source_id="lo", **kwargs)
        assert exc.value.code == code

    # 兼容性：真空直接通过
    vac = ReferenceField(source_id="vacuum", wavelength_m=1.0e-6)
    base = ReferenceField(
        source_id="lo",
        wavelength_m=1.55e-6,
        polarization="H",
        mode_identity="rectangular",
        mode_width_s=1e-9,
        mode_basis_version="v1",
    )
    _check_field_compatibility(vac, base)
    _check_field_compatibility(base, vac)
    _check_field_compatibility(base, base)

    def _mismatch(other: ReferenceField, expected_field: str) -> None:
        with pytest.raises(ReferenceFieldError) as exc:
            _check_field_compatibility(base, other)
        assert exc.value.code == "mode_mismatch"
        assert exc.value.details["field"] == expected_field

    _mismatch(ReferenceField(source_id="b", wavelength_m=1.31e-6), "wavelength_m")
    _mismatch(
        ReferenceField(source_id="b", wavelength_m=1.55e-6, polarization="V"),
        "polarization",
    )
    _mismatch(
        ReferenceField(
            source_id="b",
            wavelength_m=1.55e-6,
            polarization="H",
            mode_identity="gaussian",
        ),
        "mode_identity",
    )
    _mismatch(
        ReferenceField(
            source_id="b",
            wavelength_m=1.55e-6,
            polarization="H",
            mode_identity="rectangular",
            mode_width_s=None,
        ),
        "mode_width_s",
    )
    _mismatch(
        ReferenceField(
            source_id="b",
            wavelength_m=1.55e-6,
            polarization="H",
            mode_identity="rectangular",
            mode_width_s=2e-9,
        ),
        "mode_width_s",
    )
    _mismatch(
        ReferenceField(
            source_id="b",
            wavelength_m=1.55e-6,
            polarization="H",
            mode_identity="rectangular",
            mode_width_s=1e-9,
            mode_basis_version=None,
        ),
        "mode_basis_version",
    )
    _mismatch(
        ReferenceField(
            source_id="b",
            wavelength_m=1.55e-6,
            polarization="H",
            mode_identity="rectangular",
            mode_width_s=1e-9,
            mode_basis_version="v2",
        ),
        "mode_basis_version",
    )

    # _field_from_mapping 三种振幅格式
    f1 = _field_from_mapping(
        {
            "source_id": "a",
            "amplitude": [1.0, 2.0],
            "mode_width_s": 1e-9,
            "mode_basis_version": "v1",
        }
    )
    assert f1.amplitude == 1.0 + 2.0j
    assert f1.mode_width_s == 1e-9
    assert f1.mode_basis_version == "v1"
    f2 = _field_from_mapping({"source_id": "b", "complex_field": {"real": -1.0, "imag": 0.5}})
    assert f2.amplitude == -1.0 + 0.5j
    f3 = _field_from_mapping({"source_id": "c", "amplitude": 2.0})
    assert f3.amplitude == 2.0 + 0j


def test_signal_compiler_resolve_alias_and_dep_pairs() -> None:
    assert _resolve_alias("x", None) == "x"
    assert _resolve_alias("x", {"x": "leaf_x"}) == "leaf_x"
    assert _resolve_alias("x", {"x": {"physical_id": "phys_x"}}) == "phys_x"
    assert _resolve_alias("x", {"events": {"x": {"original_leaf_id": "orig_x"}}}) == "orig_x"
    assert _resolve_alias("y", {"events": {"x": {}}}) == "y"

    def _flat(kind: str, params: dict | None = None) -> _FlatDevice:
        ports = (
            SignalPort(
                name="in",
                direction="in",
                signal="analog",
                unit="V",
                clock="continuous",
                fanout="single",
                metadata={},
            ),
            SignalPort(
                name="out",
                direction="out",
                signal="analog",
                unit="V",
                clock="continuous",
                fanout="single",
                metadata={},
            ),
        )
        dev = SignalDevice(id="d1", kind=kind, params=params or {}, ports=ports)
        return _FlatDevice(path=("d1",), device=dev, physical_leaf=None)

    period = 10e-9
    assert _dep_pairs(_flat("lo_source"), period) == ([], [])
    assert _dep_pairs(_flat("differential_amplifier"), period)[0][0][2] is True
    assert _dep_pairs(_flat("linear_filter", {"model": "single_pole"}), period)[0] == [
        ("in", "out", True, 0.0, False)
    ]
    assert _dep_pairs(
        _flat("linear_filter", {"model": "fir", "fir_coeffs": [0.5, 0.5], "delay_s": 2e-9}),
        period,
    )[0] == [("in", "out", True, 2e-9, False)]
    assert _dep_pairs(
        _flat("linear_filter", {"model": "fir", "fir_coeffs": [0.0, 1.0], "delay_s": 2e-9}),
        period,
    )[0] == [("in", "out", False, 2e-9 + period, False)]
    assert _dep_pairs(
        _flat("linear_filter", {"model": "delay_only", "delay_slots": 2}),
        period,
    )[0] == [("in", "out", False, 2 * period, False)]
    assert _dep_pairs(
        _flat("linear_filter", {"model": "delay_only"}),
        period,
    )[0] == [("in", "out", False, period, False)]
    pairs_unk, diags = _dep_pairs(_flat("linear_filter", {"model": "mystery"}), period)
    assert pairs_unk[0][4] is True
    assert diags[0]["code"] == "unknown_dependency_assumed_direct"
    assert _dep_pairs(_flat("phase_driver", {"delay_s": 5e-9}), period)[0] == [
        ("in", "out", False, 5e-9, False)
    ]
    assert _dep_pairs(_flat("signal_delay", {"delay_slots": 3}), period)[0] == [
        ("in", "out", False, 3 * period, False)
    ]
    assert _dep_pairs(_flat("control_delay", {"delay_slots": 1, "delay_s": 5e-9}), period)[0] == [
        ("in", "out", False, period + 5e-9, False)
    ]
    assert _dep_pairs(_flat("adc", {"delivery_latency_s": 1e-9}), period)[0] == [
        ("in", "out", True, 1e-9, False)
    ]
    assert _dep_pairs(_flat("custom_unknown_kind"), period)[0][0][4] is True


def test_incremental_resolve_change_errors_and_paths() -> None:
    net = Network(
        instances=(
            Instance(
                id="s1",
                kind="squeezed",
                ports=(PortSpec("out", "out", "optical", basis="discrete_orthogonal"),),
                params={"r": 0.3, "phi": 0.0},
            ),
            Instance(
                id="h1",
                kind="homodyne",
                ports=(
                    PortSpec("in", "in", "optical", basis="discrete_orthogonal"),
                    PortSpec("out", "out", "classical"),
                ),
                params={"phi": 0.0},
            ),
        ),
        connections=(Connection(("s1", "out"), ("h1", "in")),),
    )
    plan = compile_network(net)
    cfg = RunConfig()
    cache = IncrementalCache()

    with pytest.raises(IncrementalError):
        _resolve_change(plan, cfg, Change(category="parameter"), slots=2, cache=cache)
    with pytest.raises(IncrementalError):
        _resolve_change(plan, cfg, Change(category="delay"), slots=2, cache=cache)
    with pytest.raises(IncrementalError):
        _resolve_change(plan, cfg, Change(category="gain"), slots=2, cache=cache)
    with pytest.raises(IncrementalError):
        _resolve_change(plan, cfg, Change(category="bogus"), slots=2, cache=cache)

    out_layout = _resolve_change(plan, cfg, Change(category="layout"), slots=2, cache=cache)
    assert out_layout["new_plan"] is plan
    assert out_layout["direct_new"] is False

    out_proc = _resolve_change(
        plan, cfg, Change(category="process", value=cfg), slots=2, cache=cache
    )
    assert out_proc["new_config"] is cfg
    assert out_proc["direct_new"] is True

    out_proc2 = _resolve_change(
        plan, cfg, Change(category="process", value=(), new_config=cfg), slots=2, cache=cache
    )
    assert out_proc2["new_config"] is cfg

    out_proc3 = _resolve_change(
        plan, cfg, Change(category="process", value=()), slots=2, cache=cache
    )
    assert out_proc3["new_config"].processes == {}
