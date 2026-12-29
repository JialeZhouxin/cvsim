"""P8.8 B-group gap tests for cvsim.tdm.reference_field."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.reference_field import (
    C_LIGHT,
    PLANCK_H,
    ReferenceField,
    ReferenceFieldError,
    _as_receiver_plan,
    _endpoint,
    _normalize_device_list,
    _port_metadata,
    _time_mode_checks,
    _window_duration,
    coherent_mode_from_reference,
    mix_reference_with_signal,
    propagate_reference,
    reference_homodyne_detection,
    request_reference_use,
)


def _known_field(**overrides: Any) -> ReferenceField:
    base: dict[str, Any] = {
        "receiver_id": "hd1",
        "source_id": "lo1",
        "source_identity": "lo1:0",
        "power_w": 1e-3,
        "phase": 0.3,
        "wavelength_m": 1.55e-6,
        "frequency_hz": C_LIGHT / 1.55e-6,
        "polarization": "H",
        "transmission": 1.0,
        "known_coherent": True,
        "state_kind": "known_coherent",
        "entangled": False,
        "mode_identity": "rect",
    }
    base.update(overrides)
    return ReferenceField(**base)


def test_receiver_plan_extraction_and_endpoint_forms() -> None:
    assert _as_receiver_plan(None) is None
    assert _as_receiver_plan({}) is None
    inner = {"devices": [{"id": "d1"}]}
    assert _as_receiver_plan(SimpleNamespace(signal_plan={"lo": {"reference": inner}})) == inner
    assert _as_receiver_plan({"lo": {"sources": {"s": {}}}}) == {"sources": {"s": {}}}
    assert _as_receiver_plan({"reference": inner}) == inner

    # _port_metadata reads ports[p].metadata, ports[p], or port_metadata[p].
    dev_a = {"ports": {"out": {"metadata": {"polarization": "H"}}}}
    dev_b = {"ports": {"out": {"polarization": "V"}}}
    dev_c = {"port_metadata": {"out": {"wavelength_m": 1.55e-6}}}
    assert _port_metadata(dev_a, "out")["polarization"] == "H"
    assert _port_metadata(dev_b, "out")["polarization"] == "V"
    assert _port_metadata(dev_c, "out")["wavelength_m"] == 1.55e-6
    assert _port_metadata({}, "out") == {}

    # _endpoint accepts "inst.port", 2-sequence and mapping, rejecting bad forms.
    assert _endpoint("bs.out0", location="c") == ("bs", "out0")
    assert _endpoint(["bs", "out1"], location="c") == ("bs", "out1")
    assert _endpoint({"device": "src", "port": "out"}, location="c") == ("src", "out")
    for bad in ("noport", 123, ["only_one"]):
        with pytest.raises(ReferenceFieldError) as exc:
            _endpoint(bad, location="connection.source")
        assert exc.value.code == "invalid_reference_plan"


def test_normalize_device_list_variants_and_missing_id() -> None:
    # devices as mapping, existing device merged with sources params + metadata.
    devices, conns = _normalize_device_list(
        {
            "devices": {"s1": {"kind": "lo_source", "params": {"phase": 0.2}}},
            "sources": {
                "s1": {"power_w": 2e-3, "phase": 0.9, "metadata": {"polarization": "H"}},
            },
            "connections": [{"source": "s1.out", "target": "m1.lo"}],
        }
    )
    assert devices["s1"]["params"]["phase"] == 0.2  # setdefault keeps explicit device param
    assert devices["s1"]["params"]["power_w"] == 2e-3
    assert devices["s1"]["ports"]["out"]["metadata"]["polarization"] == "H"
    assert len(conns) == 1

    # sources as sequence creates default lo_source entries.
    devices2, _ = _normalize_device_list({"sources": ["s_seq"]})
    assert devices2["s_seq"]["kind"] == "lo_source"

    # Missing device id rejected.
    with pytest.raises(ReferenceFieldError) as exc:
        _normalize_device_list({"devices": [{"kind": "optical_beamsplitter"}]})
    assert exc.value.code == "invalid_reference_plan"


def test_time_mode_checks_matrix() -> None:
    assert (
        _time_mode_checks(
            reference_mode=None, reference_width=None, reference_version=None, port_meta={}
        )
        == []
    )
    # Missing declarations on both sides.
    msgs = _time_mode_checks(
        reference_mode="",
        reference_width=None,
        reference_version=None,
        port_meta={"basis": "  "},
    )
    assert any("端口缺少时间模基底声明" in m for m in msgs)
    assert any("参考场缺少时间模身份声明" in m for m in msgs)
    assert any("缺少时间模宽度" in m for m in msgs)
    assert any("缺少时间基底版本" in m for m in msgs)

    # Mismatched mode, width and version + invalid port width.
    bad = _time_mode_checks(
        reference_mode="rect",
        reference_width=10e-9,
        reference_version="v1",
        port_meta={"basis": "gauss", "width_s": -1.0, "basis_version": "v2"},
    )
    assert any("时间模不匹配" in m for m in bad)
    assert any("端口时间模宽度非法" in m for m in bad)
    assert any("时间基底版本不匹配" in m for m in bad)

    bad_str_w = _time_mode_checks(
        reference_mode="rect",
        reference_width=10e-9,
        reference_version="v1",
        port_meta={"basis": "rect", "width_s": "abc", "basis_version": "v1"},
    )
    assert any("端口时间模宽度非法" in m for m in bad_str_w)

    mismatch_w = _time_mode_checks(
        reference_mode="rect",
        reference_width=10e-9,
        reference_version=None,
        port_meta={"basis": "rect", "width_s": 20e-9, "basis_version": "v1"},
    )
    assert any("时间模宽度不匹配" in m for m in mismatch_w)
    assert any("参考场缺少时间基底版本" in m for m in mismatch_w)

    one_sided = _time_mode_checks(
        reference_mode="rect",
        reference_width=None,
        reference_version="v1",
        port_meta={"basis": "rect", "width_s": 20e-9},
    )
    assert any("参考场缺少时间模宽度" in m for m in one_sided)
    assert any("端口缺少时间基底版本" in m for m in one_sided)

    port_miss_w = _time_mode_checks(
        reference_mode="rect",
        reference_width=10e-9,
        reference_version="v1",
        port_meta={"basis": "rect", "basis_version": "v1"},
    )
    assert any("端口缺少时间模宽度" in m for m in port_miss_w)


def test_window_duration_and_coherent_mode_validation() -> None:
    # time_basis object & mapping forms.
    assert _window_duration(None, time_basis=SimpleNamespace(width_s=10e-9, version="v2")) == (
        10e-9,
        "v2",
    )
    assert _window_duration(
        None, time_basis={"start_s": 1e-9, "stop_s": 6e-9, "version": "rect"}
    ) == (pytest.approx(5e-9), "rect")
    # window object & mapping forms.
    assert _window_duration(None, window={"start_s": 0.0, "stop_s": 8e-9, "name": "win_a"}) == (
        pytest.approx(8e-9),
        "win_a",
    )
    assert _window_duration(None, window=SimpleNamespace(duration_s=4e-9, integration="gauss")) == (
        4e-9,
        "gauss",
    )

    for kwargs, code in (
        ({"window_s": None}, "missing_time_mode"),
        ({"window_s": -1e-9}, "invalid_value"),
        ({"window_s": None, "time_basis": object()}, "missing_time_mode"),
        (
            {"window_s": 1e-9, "time_basis": {"width_s": 2e-9}},
            "time_mode_mismatch",
        ),
        ({"window_s": None, "time_basis": {"width_s": 0.0}}, "invalid_value"),
        ({"window_s": None, "window": object()}, "invalid_window"),
        (
            {"window_s": 1e-9, "window": {"start_s": 0.0, "stop_s": 2e-9}},
            "time_mode_mismatch",
        ),
        (
            {"window_s": None, "window": {"start_s": 2.0, "stop_s": 2.0}},
            "invalid_value",
        ),
    ):
        with pytest.raises(ReferenceFieldError) as exc:
            _window_duration(**kwargs)
        assert exc.value.code == code

    # Independent analytic coherent amplitude: |alpha|^2 = P * dt / (h * nu).
    field = _known_field(power_w=2.5e-6, phase=0.4)
    dt = 20e-9
    mode = coherent_mode_from_reference(field, window_s=dt)
    nu = C_LIGHT / 1.55e-6
    expected_amp = math.sqrt(2.5e-6 * dt / (PLANCK_H * nu)) * complex(math.cos(0.4), math.sin(0.4))
    assert mode.amplitude == pytest.approx(expected_amp, rel=1e-12)

    # Zero power is a valid known coherent vacuum (distinct from missing/unknown).
    zero_mode = coherent_mode_from_reference(_known_field(power_w=0.0), window_s=dt)
    assert zero_mode.amplitude == 0j

    # Entangled, unknown, bad frequency/wavelength and mismatch are rejected.
    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(_known_field(entangled=True), window_s=dt)
    assert exc.value.code == "unknown_quantum_state"

    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(
            _known_field(known_coherent=False, state_kind="power_only"), window_s=dt
        )
    assert exc.value.code == "unknown_quantum_state"

    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(field, window_s=dt, frequency_hz=0.0)
    assert exc.value.code == "invalid_value"

    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(field, window_s=dt, wavelength_m=-1.0)
    assert exc.value.code == "invalid_value"

    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(field, window_s=dt, frequency_hz=nu * 1.1)
    assert exc.value.code == "mode_mismatch"


def test_mix_homodyne_and_request_dispatch_boundaries() -> None:
    sig = GaussianState.coherent(0.2 + 0.1j)
    field = _known_field(power_w=1e-15, phase=0.25)
    dt = 1e-9

    # Known-coherent reference mixing at polarity=+1 preserves exact beamsplitter output.
    plus = mix_reference_with_signal(
        field, sig, window_s=dt, T=0.5, polarity=1, signal_modes=("rect",)
    )
    assert plus.reference_mode.startswith("rect:")
    assert plus.state.nmode == 2
    assert np.allclose(plus.state.V, 0.5 * np.eye(4), atol=1e-12)

    # Validation rejections on mix_reference_with_signal.
    with pytest.raises(ReferenceFieldError) as exc:
        mix_reference_with_signal(field, "not-a-state", window_s=dt)  # type: ignore[arg-type]
    assert exc.value.code == "invalid_type"
    for kwargs in (
        {"signal_mode_index": True},
        {"signal_mode_index": 2},
        {"T": 1.5},
        {"polarity": 0},
        {"signal_modes": ("a", "b")},
        {"output_modes": ("only_one",)},
    ):
        with pytest.raises(ReferenceFieldError) as exc:
            mix_reference_with_signal(field, sig, window_s=dt, **kwargs)
        assert exc.value.code == "invalid_value"

    # Terminal homodyne detection rejects zero LO, bad polarity, bad index, bad state.
    with pytest.raises(ReferenceFieldError) as exc:
        reference_homodyne_detection("bad", field)  # type: ignore[arg-type]
    assert exc.value.code == "invalid_type"
    with pytest.raises(ReferenceFieldError) as exc:
        reference_homodyne_detection(sig, _known_field(power_w=0.0))
    assert exc.value.code == "zero_lo"
    with pytest.raises(ReferenceFieldError) as exc:
        reference_homodyne_detection(sig, field, polarity=2)
    assert exc.value.code == "invalid_value"
    with pytest.raises(ReferenceFieldError) as exc:
        reference_homodyne_detection(sig, field, mode_index=1)
    assert exc.value.code == "invalid_value"

    weak = reference_homodyne_detection(sig, field, strong_lo=False)
    assert weak.linearization == "weak_lo_unsupported"

    # request_reference_use dispatches both supported verbs and rejects others.
    with pytest.raises(ReferenceFieldError) as exc:
        request_reference_use(field, "homodyne_detection")
    assert exc.value.code == "missing_field"
    det = request_reference_use(field, "strong_lo_homodyne", signal_state=sig)
    assert det.polarity == 1
    mixed = request_reference_use(field, "coherent_injection", signal_state=sig, window_s=dt)
    assert mixed.state.nmode == 2
    with pytest.raises(ReferenceFieldError) as exc:
        request_reference_use(field, "quantum_teleport", signal_state=sig)
    assert exc.value.code == "unsupported_request"

    # Zero-power source in propagate_reference yields valid zero field, distinct from missing.
    plan = {
        "sources": {"src": {"power_w": 0.0, "phase": 0.0, "wavelength_m": 1.55e-6}},
        "devices": [{"id": "mix", "kind": "mixer_beamsplitter"}],
        "connections": [{"source": "src.out", "target": "mix.lo"}],
        "receivers": {"HD": {"mixer": "mix"}},
    }
    fields = propagate_reference(plan, 0, period_s=40e-9)
    assert fields["HD"].power_w == 0.0
    assert fields["HD"].amplitude == 0j


def test_mix_reference_negative_polarity_xxpp_and_uninvolved_modes() -> None:
    dt = 1e-9
    T = 0.5
    field = _known_field(power_w=1e-15, phase=0.25)
    nu = C_LIGHT / 1.55e-6
    a_lo = math.sqrt(1e-15 * dt / (PLANCK_H * nu)) * complex(math.cos(0.25), math.sin(0.25))

    # 1 模信号：用独立分束公式核对正极性，再核对负极性反转全部 4 个 xxpp 坐标
    a_sig = 0.2 + 0.1j
    sig1 = GaussianState.coherent(a_sig)
    out0 = math.sqrt(T) * a_sig - math.sqrt(1.0 - T) * a_lo
    out1 = math.sqrt(1.0 - T) * a_sig + math.sqrt(T) * a_lo
    expected_plus = np.array(
        [
            math.sqrt(2.0) * out0.real,
            math.sqrt(2.0) * out1.real,
            math.sqrt(2.0) * out0.imag,
            math.sqrt(2.0) * out1.imag,
        ],
        dtype=float,
    )
    plus1 = mix_reference_with_signal(field, sig1, window_s=dt, T=T, polarity=1)
    minus1 = mix_reference_with_signal(field, sig1, window_s=dt, T=T, polarity=-1)
    assert np.allclose(plus1.state.rbar, expected_plus, atol=1e-12)
    assert np.allclose(minus1.state.rbar, -expected_plus, atol=1e-12)
    assert np.allclose(minus1.state.V, plus1.state.V, atol=1e-12)
    assert minus1.meta["polarity"] == -1
    assert np.allclose(minus1.meta["mean"], minus1.state.rbar, atol=1e-12)

    # 2 模信号 + 非真空协方差（含交叉关联），轮流选信号 0 和 1
    a0, a1 = 0.2 + 0.1j, 0.4 + 0.5j
    r2 = np.array(
        [
            math.sqrt(2.0) * a0.real,
            math.sqrt(2.0) * a1.real,
            math.sqrt(2.0) * a0.imag,
            math.sqrt(2.0) * a1.imag,
        ],
        dtype=float,
    )
    V2 = np.array(
        [
            [0.9, 0.1, 0.05, 0.0],
            [0.1, 1.2, 0.0, -0.04],
            [0.05, 0.0, 0.7, 0.02],
            [0.0, -0.04, 0.02, 0.8],
        ],
        dtype=float,
    )
    sig2 = GaussianState(V=V2.copy(), rbar=r2.copy())
    r2_before = sig2.rbar.copy()
    V2_before = sig2.V.copy()

    for idx, expected_signs in (
        (0, np.array([-1.0, 1.0, -1.0, -1.0, 1.0, -1.0])),
        (1, np.array([1.0, -1.0, -1.0, 1.0, -1.0, -1.0])),
    ):
        p2 = mix_reference_with_signal(
            field,
            sig2,
            window_s=dt,
            T=T,
            polarity=1,
            signal_mode_index=idx,
            signal_modes=("sigA", "sigB"),
            output_modes=("oA", "oB", "oLO"),
        )
        m2 = mix_reference_with_signal(
            field,
            sig2,
            window_s=dt,
            T=T,
            polarity=-1,
            signal_mode_index=idx,
            signal_modes=("sigA", "sigB"),
            output_modes=("oA", "oB", "oLO"),
        )
        assert p2.state.nmode == 3
        assert m2.state.nmode == 3
        assert np.allclose(m2.state.rbar, p2.state.rbar * expected_signs, atol=1e-12)
        assert np.allclose(m2.state.V, p2.state.V, atol=1e-12)
        assert m2.output_modes == ("oA", "oB", "oLO")
        assert m2.signal_modes == ("sigA", "sigB")
        assert m2.meta["polarity"] == -1
        assert np.allclose(m2.meta["mean"], m2.state.rbar, atol=1e-12)
        assert m2.meta["output_modes"] == ["oA", "oB", "oLO"]
        # 未参与的信号模式保持与输入完全一致
        uninvolved = 1 - idx
        assert m2.state.rbar[uninvolved] == pytest.approx(r2[uninvolved], abs=1e-12)
        assert m2.state.rbar[3 + uninvolved] == pytest.approx(r2[2 + uninvolved], abs=1e-12)
        # 输入态未被原地篡改
        assert np.array_equal(sig2.rbar, r2_before)
        assert np.array_equal(sig2.V, V2_before)

    # 通过 request_reference_use 混光入口验证负极性同样生效
    req_m = request_reference_use(
        field, "coherent_injection", signal_state=sig1, window_s=dt, T=T, polarity=-1
    )
    assert req_m.meta["polarity"] == -1
    assert np.allclose(req_m.state.rbar, -expected_plus, atol=1e-12)
