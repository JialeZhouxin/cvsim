"""P8C2: classical coherent reference hand-off to Gaussian quantum fields."""

from __future__ import annotations

import math
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from cvsim.gaussian.gates import beamsplitter as gaussian_beamsplitter
from cvsim.gaussian.gates import phase as gaussian_phase
from cvsim.gaussian.observables import homodyne_mean, homodyne_var
from cvsim.gaussian.state import GaussianState
from cvsim.tdm.receiver import C_LIGHT, PLANCK_H
from cvsim.tdm.reference_field import (
    ReferenceField,
    ReferenceFieldError,
    coherent_mode_from_reference,
    mix_reference_with_signal,
    propagate_reference,
    reference_homodyne_detection,
    reference_to_coherent_state,
    request_reference_use,
    validate_reference_mode,
)
from cvsim.tdm.temporal_delay import SlotWindowBasis
from tests.p8_reference import complex_phase, homodyne_x_mean


def _field(
    power_w: float = 1e-3,
    phase: float = 0.0,
    *,
    state_kind: str = "known_coherent",
    wavelength_m: float = 1.55e-6,
    polarization: str = "H",
    **kwargs,
) -> ReferenceField:
    return ReferenceField.from_power(
        power_w,
        phase,
        wavelength_m=wavelength_m,
        polarization=polarization,
        state_kind=state_kind,
        known_coherent=state_kind == "known_coherent",
        source_id="lo",
        **kwargs,
    )


def _expected_alpha(field: ReferenceField, window_s: float = 40e-9) -> complex:
    freq = C_LIGHT / field.wavelength_m
    photon_number = field.power_w * window_s / (PLANCK_H * freq)
    return math.sqrt(photon_number) * complex(math.cos(field.phase), math.sin(field.phase))


def test_reference_used_for_detection_or_coherent_injection() -> None:
    field = _field()
    window = 40e-9
    expected_alpha = _expected_alpha(field, window)

    mode = coherent_mode_from_reference(field, window_s=window)
    assert mode.photon_number == pytest.approx(expected_alpha.real**2, rel=1e-12)
    assert mode.amplitude == pytest.approx(expected_alpha, rel=1e-12)
    assert mode.units["power"] == "W" and mode.units["time"] == "s"
    assert mode.boundary["strong_lo_linearization"] is True
    assert "P7" in mode.boundary["waveform_synthesis"]
    assert any("P7" in item for item in mode.assumptions)

    state = reference_to_coherent_state(field, window_s=window)
    assert state.nmode == 1
    assert state.rbar == pytest.approx(
        np.array([math.sqrt(2.0) * expected_alpha.real, math.sqrt(2.0) * expected_alpha.imag]),
        rel=1e-12,
    )
    assert pytest.approx(0.5 * np.eye(2), rel=1e-12) == state.V

    # Request 1: terminal strong-LO homodyne detection.
    signal = GaussianState.coherent(1.0)
    detection = request_reference_use(field, "homodyne_detection", signal_state=signal, phi=0.0)
    assert detection.mean == pytest.approx(math.sqrt(2.0), rel=1e-12)
    assert detection.variance == pytest.approx(0.5, rel=1e-12)
    assert detection.reference_power_w == pytest.approx(field.power_w)
    assert detection.reference_phase == pytest.approx(field.phase)
    assert detection.boundary["readout_mode"] == "terminal_homodyne"
    assert "P7" in detection.boundary["waveform_synthesis"]

    # Request 2: promote the reference to a coherent Gaussian input and mix it.
    squeezed = GaussianState.squeezed(0.3, 0.1)
    mixed = request_reference_use(
        field,
        "coherent_injection",
        signal_state=squeezed,
        window_s=window,
        T=0.5,
        signal_modes=["sig"],
        output_modes=["out_sig", "out_lo"],
    )
    # Independent explicit two-mode Gaussian evolution.
    joint = GaussianState.product(squeezed, GaussianState.coherent(expected_alpha))
    expected = gaussian_beamsplitter(joint, 0, 1, -math.acos(math.sqrt(0.5)), 0.0)
    assert mixed.state.rbar == pytest.approx(expected.rbar, rel=1e-12)
    assert pytest.approx(expected.V, rel=1e-12) == mixed.state.V
    assert mixed.modes == ("out_sig", "out_lo")
    assert mixed.signal_modes == ("sig",)
    assert mixed.reference_mode == "slot_rect"
    assert mixed.meta["input_modes"] == ["sig", "slot_rect"]
    assert mixed.meta["output_modes"] == ["out_sig", "out_lo"]
    assert mixed.meta["reference_mode_index"] == 1
    assert mixed.meta["T"] == pytest.approx(0.5)
    assert mixed.meta["boundary"]["reference_plane"] == field.reference_plane

    # Power/frequency/time-mode scaling: double window doubles |alpha|^2.
    doubled = coherent_mode_from_reference(field, window_s=2 * window)
    assert doubled.photon_number == pytest.approx(2.0 * mode.photon_number, rel=1e-12)
    assert abs(doubled.amplitude) == pytest.approx(math.sqrt(2.0) * abs(mode.amplitude), rel=1e-12)
    freq = 2.0 * C_LIGHT / field.wavelength_m
    high_freq = coherent_mode_from_reference(
        field, window_s=window, frequency_hz=freq, wavelength_m=C_LIGHT / freq
    )
    assert high_freq.photon_number == pytest.approx(mode.photon_number / 2.0, rel=1e-12)

    # Rejections: only power, unknown fluctuation/entanglement, missing time mode.
    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(_field(state_kind="power_only"), window_s=window)
    assert exc.value.code == "unknown_quantum_state"
    with pytest.raises(ReferenceFieldError) as exc:
        reference_to_coherent_state(
            _field(state_kind="known_coherent", entangled=True), window_s=window
        )
    assert exc.value.code == "unknown_quantum_state"
    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(field)
    assert exc.value.code == "missing_time_mode"
    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(field, window_s=window, frequency_hz=1.9e14)
    assert exc.value.code == "mode_mismatch"
    # Same light cannot be reused as unreduced LO and independent signal.
    with pytest.raises(ReferenceFieldError) as exc:
        mix_reference_with_signal(field, signal, window_s=window, signal_source_id="lo")
    assert exc.value.code == "reference_reused_as_signal"
    with pytest.raises(ReferenceFieldError) as exc:
        mix_reference_with_signal(field, signal, window_s=window, signal_reference=field)
    assert exc.value.code == "reference_reused_as_signal"

    # Network helper exposes the explicit coherent InputState only.
    from cvsim.tdm.network import coherent_input_from_reference, input_from_reference

    input_state = coherent_input_from_reference(field, window_s=window)
    assert input_state.kind == "coherent"
    assert input_state.alpha == pytest.approx(expected_alpha, rel=1e-12)
    assert input_from_reference(field, window_s=window).alpha == pytest.approx(
        expected_alpha, rel=1e-12
    )
    with pytest.raises(ReferenceFieldError) as exc:
        input_from_reference(_field(state_kind="power_only"), window_s=window)
    assert exc.value.code == "unknown_quantum_state"


def test_homodyne_phase_signs_and_common_vs_relative_phase() -> None:
    # Coherent signal alpha=1 after PM1 theta=0.6: mean at phi=0/pi/2 equals
    # (sqrt2 cos0.6, sqrt2 sin0.6) with vacuum covariance I/2.
    rotated = gaussian_phase(GaussianState.coherent(1.0), 0.6)
    field0 = _field(phase=0.0)
    at_zero = reference_homodyne_detection(rotated, field0, phi=0.0)
    at_half_pi = reference_homodyne_detection(rotated, field0, phi=math.pi / 2.0)
    assert at_zero.mean == pytest.approx(math.sqrt(2.0) * math.cos(0.6), rel=1e-12)
    assert at_half_pi.mean == pytest.approx(math.sqrt(2.0) * math.sin(0.6), rel=1e-12)
    assert at_zero.variance == pytest.approx(0.5, rel=1e-12)
    assert at_half_pi.variance == pytest.approx(0.5, rel=1e-12)
    assert at_zero.phi_eff == pytest.approx(0.0)

    # Reference phase 0, pi/2, pi and reversed polarity against homodyne sign.
    signal = GaussianState.coherent(1.0)
    expected = {0.0: math.sqrt(2.0), math.pi / 2.0: 0.0, math.pi: -math.sqrt(2.0)}
    for ref_phase, mean in expected.items():
        ref = _field(phase=ref_phase)
        result = reference_homodyne_detection(signal, ref, phi=0.0)
        assert result.phi_eff == pytest.approx(ref_phase)
        assert result.mean == pytest.approx(mean, abs=1e-12)
        assert result.variance == pytest.approx(0.5, abs=1e-12)
        flipped = reference_homodyne_detection(signal, ref, phi=0.0, polarity=-1)
        assert flipped.mean == pytest.approx(-mean, abs=1e-12)
        assert flipped.polarity == -1
        assert flipped.boundary["polarity"] == -1
        assert flipped.variance == pytest.approx(0.5, abs=1e-12)

    # A reference phase shifts the measurement angle by the same amount as a
    # signal phase rotation; common perturbation cancels in relative angle.
    common = 0.37
    ref_common = _field(phase=common)
    sig_common = gaussian_phase(GaussianState.coherent(1.0), common)
    common_result = reference_homodyne_detection(sig_common, ref_common, phi=0.2)
    baseline_result = reference_homodyne_detection(signal, field0, phi=0.2)
    assert common_result.phi_eff == pytest.approx(baseline_result.phi_eff + common)
    assert common_result.mean == pytest.approx(baseline_result.mean, abs=1e-12)
    assert common_result.variance == pytest.approx(baseline_result.variance, abs=1e-12)
    # Two arms sharing the same phase perturbation keep the same relative angle.
    arm_a = reference_homodyne_detection(sig_common, ref_common, phi=0.1)
    arm_b = reference_homodyne_detection(sig_common, ref_common, phi=0.7)
    assert arm_a.phi_eff - arm_b.phi_eff == pytest.approx(0.1 - 0.7, abs=1e-12)
    # Signal drift already applied optically is not subtracted twice.
    applied = reference_homodyne_detection(
        rotated, field0, phi=0.0, signal_drift=0.25, signal_phase_applied=True
    )
    not_applied = reference_homodyne_detection(
        rotated, field0, phi=0.0, signal_drift=0.25, signal_phase_applied=False
    )
    assert applied.phi_eff == pytest.approx(0.0)
    assert not_applied.phi_eff == pytest.approx(-0.25)
    assert applied.mean == pytest.approx(at_zero.mean, abs=1e-12)
    assert not_applied.mean == pytest.approx(homodyne_mean(rotated, 0, -0.25), abs=1e-12)
    assert homodyne_var(rotated, 0, -0.25) == pytest.approx(0.5, abs=1e-12)
    assert homodyne_x_mean(1.0, 0.0, 0.0) == pytest.approx(math.sqrt(2.0))
    # Complex phase helper agrees with the symplectic S_phase convention.
    assert complex_phase(1.0, 0.6) == pytest.approx(
        complex(math.cos(0.6), math.sin(0.6)), rel=1e-12
    )


def test_reference_mode_compatibility_is_symmetric() -> None:
    from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

    width = 40e-9
    version = MODE_BASIS_VERSION

    def mode_field(
        mode: str,
        *,
        width_s: float | None = width,
        basis_version: str | None = version,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return _field(
            mode_identity=mode,
            mode_width_s=width_s,
            mode_basis_version=basis_version,
            **kwargs,
        )

    def port(
        basis: str,
        *,
        width_s: float | None = width,
        basis_version: str | None = version,
        **kwargs: Any,
    ) -> dict[str, Any]:
        payload = {"port": "hd1.lo", "metadata": {"basis": basis, **kwargs}}
        if width_s is not None:
            payload["metadata"]["width_s"] = width_s
        if basis_version is not None:
            payload["metadata"]["basis_version"] = basis_version
        return payload

    # Exact same basis declarations, including container-only declarations.
    for mode in ("slot_rect", "fourier_mode", "discrete_orthogonal"):
        result = validate_reference_mode(mode_field(mode), target=port(mode))
        assert result["matched"] is True, (mode, result)
        assert result["reason"] == ""
        assert result["port"] == "hd1.lo"

    # Confirmed synonyms and the discrete container's declared slot member work
    # in both directions.
    for ref_mode, port_basis in (
        ("rectangular", "slot_rect"),
        ("slot_rect", "rectangular"),
        ("slot_rect", "discrete_orthogonal"),
        ("discrete_orthogonal", "slot_rect"),
    ):
        assert validate_reference_mode(mode_field(ref_mode), target=port(port_basis))[
            "matched"
        ] is True

    def assert_symmetric_reject(a_field, a_port, b_field, b_port) -> ReferenceFieldError:
        errors: list[ReferenceFieldError] = []
        for field_obj, target_port in ((a_field, a_port), (b_field, b_port)):
            with pytest.raises(ReferenceFieldError) as exc:
                validate_reference_mode(field_obj, target=target_port)
            assert exc.value.code == "mode_mismatch"
            assert exc.value.details["port"] == "hd1.lo"
            assert exc.value.details["checks"]
            errors.append(exc.value)
        return errors[0]

    # Concrete modes cross-reject symmetrically; the Fourier mode is not a
    # member of the discrete slot container and no projection model is added.
    err = assert_symmetric_reject(
        mode_field("slot_rect"), port("fourier_mode"),
        mode_field("fourier_mode"), port("slot_rect"),
    )
    assert "时间模不匹配" in err.details["checks"][0]
    for ref_mode, port_basis in (
        ("fourier_mode", "discrete_orthogonal"),
        ("discrete_orthogonal", "fourier_mode"),
    ):
        assert_symmetric_reject(
            mode_field(ref_mode), port(port_basis),
            mode_field(port_basis), port(ref_mode),
        )

    # Different physical time width or basis version reject both ways.
    err = assert_symmetric_reject(
        mode_field("slot_rect"), port("slot_rect", width_s=20e-9),
        mode_field("slot_rect", width_s=20e-9), port("slot_rect"),
    )
    assert any("时间模宽度不匹配" in item for item in err.details["checks"])
    err = assert_symmetric_reject(
        mode_field("slot_rect"), port("slot_rect", basis_version="temporal_basis_v2"),
        mode_field("slot_rect", basis_version="temporal_basis_v2"), port("slot_rect"),
    )
    assert any("时间基底版本不匹配" in item for item in err.details["checks"])

    # Missing physical metadata is never treated as a match, in either direction.
    err = assert_symmetric_reject(
        mode_field("slot_rect", width_s=None), port("slot_rect"),
        mode_field("slot_rect"), port("slot_rect", width_s=None),
    )
    assert any("缺少时间模宽度" in item for item in err.details["checks"])
    err = assert_symmetric_reject(
        mode_field("slot_rect", basis_version=None), port("slot_rect"),
        mode_field("slot_rect"), port("slot_rect", basis_version=None),
    )
    assert any("缺少时间基底版本" in item for item in err.details["checks"])

    # Wavelength and polarization mismatches reject symmetrically.
    err = assert_symmetric_reject(
        mode_field("slot_rect", wavelength_m=1.55e-6),
        port("slot_rect", wavelength_m=1.31e-6),
        mode_field("slot_rect", wavelength_m=1.31e-6),
        port("slot_rect", wavelength_m=1.55e-6),
    )
    assert any("波长" in item for item in err.details["checks"])
    err = assert_symmetric_reject(
        mode_field("slot_rect", polarization="H"), port("slot_rect", polarization="V"),
        mode_field("slot_rect", polarization="V"), port("slot_rect", polarization="H"),
    )
    assert any("偏振" in item for item in err.details["checks"])

    # Arbitrary or unimplemented mismatch model names are rejected before run
    # with port and missing conditions, but read-only diagnostics still expose
    # matched=False and the reason.
    for model in ("magic_overlap_v9", "declared_overlap_v1"):
        with pytest.raises(ReferenceFieldError) as exc:
            validate_reference_mode(
                mode_field("slot_rect"),
                target=port("fourier_mode"),
                mismatch_model=model,
            )
        assert exc.value.code == "mode_mismatch_model_unavailable"
        assert exc.value.details["mismatch_model"] == model
        assert exc.value.details["port"] == "hd1.lo"
        assert exc.value.details["missing"] == [
            "implementation",
            "applicability",
            "error_bound",
        ]
        assert "hd1.lo" in str(exc.value)
        diagnostic = validate_reference_mode(
            mode_field("slot_rect"),
            target=port("fourier_mode"),
            mismatch_model=model,
            diagnostic_only=True,
        )
        assert diagnostic["matched"] is False
        assert diagnostic["mismatch_model_valid"] is False
        assert diagnostic["missing_conditions"] == [
            "implementation",
            "applicability",
            "error_bound",
        ]
        assert diagnostic["port"] == "hd1.lo"
        assert "时间模不匹配" in diagnostic["reason"]
        assert "不可用" in diagnostic["reason"]


def test_mode_mismatch_pre_rejection_and_linearization_boundary() -> None:
    from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

    width = 40e-9
    version = MODE_BASIS_VERSION
    field = _field(
        wavelength_m=1.55e-6,
        polarization="H",
        mode_identity="slot_rect",
        mode_width_s=width,
        mode_basis_version=version,
    )
    good = validate_reference_mode(
        field,
        wavelength_m=1.55e-6,
        polarization="H",
        basis="slot_rect",
        width_s=width,
        basis_version=version,
    )
    assert good["matched"] is True
    # Wavelength, polarization and temporal mode mismatch require an explicit
    # applicable model; otherwise pre-run validation rejects with reasons.
    for kwargs in (
        {"wavelength_m": 1.31e-6},
        {"polarization": "V"},
        {"basis": "slot_rect"},
    ):
        if kwargs == {"basis": "slot_rect"}:
            field_tm = _field(
                mode_identity="fourier_mode",
                mode_width_s=width,
                mode_basis_version=version,
            )
            with pytest.raises(ReferenceFieldError) as exc:
                validate_reference_mode(
                    field_tm,
                    basis="slot_rect",
                    width_s=width,
                    basis_version=version,
                )
        else:
            with pytest.raises(ReferenceFieldError) as exc:
                validate_reference_mode(
                    field,
                    width_s=width,
                    basis_version=version,
                    **kwargs,
                )
        assert exc.value.code == "mode_mismatch"
        assert exc.value.details["checks"]
    # An arbitrary/unimplemented model string cannot be used as a pass.
    with pytest.raises(ReferenceFieldError) as exc:
        validate_reference_mode(
            field, wavelength_m=1.31e-6, mismatch_model="declared_overlap_v1"
        )
    assert exc.value.code == "mode_mismatch_model_unavailable"
    diagnostic = validate_reference_mode(
        field,
        wavelength_m=1.31e-6,
        mismatch_model="declared_overlap_v1",
        diagnostic_only=True,
    )
    assert diagnostic["matched"] is False
    assert diagnostic["mismatch_model"] == "declared_overlap_v1"
    assert diagnostic["mismatch_model_valid"] is False
    assert "波长" in diagnostic["reason"]

    # Propagate_reference pre-rejects receiver metadata mismatch unless a
    # valid implemented model is declared; arbitrary names fail before run and
    # report the receiver port plus missing conditions.
    plan = {
        "sources": {"src": {"power_w": 1e-3, "wavelength_m": 1.55e-6, "polarization": "H"}},
        "devices": [{"id": "m", "kind": "mixer_beamsplitter"}],
        "connections": [{"source": ["src", "out"], "target": ["m", "lo"]}],
        "receivers": {
            "HD": {
                "mixer": "m",
                "ports": {"lo": {"metadata": {"wavelength_m": 1.31e-6}}},
            }
        },
    }
    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(plan, 0, period_s=40e-9)
    assert exc.value.code == "mode_mismatch"
    assert exc.value.details["port"] == "m.lo"
    plan["receivers"]["HD"]["mode_mismatch_model"] = "declared_overlap_v1"
    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(plan, 0, period_s=40e-9)
    assert exc.value.code == "mode_mismatch_model_unavailable"
    assert exc.value.details["port"] == "m.lo"
    assert exc.value.details["missing"] == [
        "implementation",
        "applicability",
        "error_bound",
    ]

    # Linearization and P7 sub-slot waveform synthesis boundary are recorded.
    signal = GaussianState.coherent(1.0)
    detection = reference_homodyne_detection(signal, field)
    assert detection.linearization == "strong_lo_linear_v1"
    assert detection.boundary["strong_lo_linearization"] is True
    assert "P7" in detection.boundary["waveform_synthesis"]
    mode = coherent_mode_from_reference(field, window_s=40e-9)
    assert "P7" in mode.boundary["waveform_synthesis"]
    assert mode.boundary["units"] == "W, s, Hz, m, rad"
    assert mode.boundary["reference_plane"] == "optical_input"
    basis = SlotWindowBasis(period_s=40e-9, nominal_slots=0, width_s=40e-9)
    mode_basis = coherent_mode_from_reference(field, time_basis=basis)
    assert mode_basis.window_s == pytest.approx(40e-9)
    assert mode_basis.effective_time_mode
    with pytest.raises(ReferenceFieldError) as exc:
        coherent_mode_from_reference(field, window_s=20e-9, time_basis=basis)
    assert exc.value.code == "time_mode_mismatch"


def _p8_session_doc(*, lo_phase: float = 0.0, lo_loss_t: float | None = None) -> dict:
    import json
    from pathlib import Path

    doc = json.loads(
        (Path(__file__).resolve().parent / "fixtures" / "p8" / "two_branch_v2.json").read_text(
            encoding="utf-8"
        )
    )
    doc["project"]["run_defaults"]["acquisition_slots"] = 16
    doc["engineering"]["windows"] = [
        {"name": "full", "start_s": 0.0, "stop_s": 40e-9, "integration": "rectangular"}
    ]
    graph = doc["signal_graph"]
    tail = "lo"
    if lo_phase != 0.0:
        graph["devices"].append(
            {
                "id": "lo_ph",
                "kind": "optical_phase",
                "params": {"theta": float(lo_phase)},
                "source": "synthetic",
            }
        )
        for conn in graph["connections"]:
            if conn["id"] == "c_lo":
                conn["source"] = ["lo_ph", "out"]
        graph["connections"].append(
            {"id": "c_lo_ph", "source": ["lo", "out"], "target": ["lo_ph", "in"]}
        )
        tail = "lo_ph"
    if lo_loss_t is not None:
        graph["devices"].append(
            {
                "id": "lo_loss",
                "kind": "optical_loss",
                "params": {"T": float(lo_loss_t)},
                "source": "synthetic",
            }
        )
        for conn in graph["connections"]:
            if conn["id"] == "c_lo":
                conn["source"] = ["lo_loss", "out"]
        graph["connections"].append(
            {"id": "c_lo_loss", "source": [tail, "out"], "target": ["lo_loss", "in"]}
        )
    for instance in doc["project"]["network"]["instances"]:
        if instance["id"] == "sig_src":
            instance["params"]["alpha"] = [1.0, 0.0]
        if instance["id"] in {"hd1", "hd2"}:
            instance["params"]["phi"] = 0.0
    return doc


def _p8_settings(slots: int = 16) -> dict:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "full",
        "budget_bytes": 128 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
        "observe": ["pre_measure"],
    }


def _hd1_means(doc: dict, slots: int = 16) -> tuple[list[float], list[float]]:
    from cvsim.lab.engineering_run import prepare_engineering_run
    from cvsim.lab.experiment_session import advance, open_session

    run = prepare_engineering_run(doc, _p8_settings(slots))
    session = open_session(run)
    values: list[float] = []
    frozen_lo: list[float] = []
    for _ in range(slots):
        tr = advance(session)
        session = tr.session
        frozen = session.engineering_state.frozen_slot_inputs
        if frozen is not None:
            frozen_lo.append(float(frozen["lo_phases"]["hd1"]))
        for rec in tr.records:
            if rec.get("op") == "homodyne" and rec.get("instance") == "hd1":
                values.append(float(rec["value"]))
    return values, frozen_lo


def _fixed_lo_processes(value: float = 0.5, *, seed: int = 0) -> dict:
    return {
        "schema": "process_spec_v1",
        "seed": seed,
        "processes": [{"id": "lo_fixed", "kind": "fixed", "value": float(value)}],
        "bindings": [
            {
                "instance": "lo",
                "event_kind": "lo_source",
                "param": "phase",
                "terms": [{"process": "lo_fixed", "weight": 1.0}],
            }
        ],
    }


def test_engineering_start_processes_roundtrip() -> None:
    from cvsim.lab.engineering_run import prepare_engineering_run
    from cvsim.lab.experiment_session import SessionError, advance, open_session
    from cvsim.lab.experiment_store import ExperimentStore

    doc = _p8_session_doc()
    procs = _fixed_lo_processes(0.5)
    run = prepare_engineering_run(
        doc, _p8_settings(4), start={"processes": procs}
    )
    assert run.prepared.settings.get("processes") is not None
    session = open_session(run, None, {"processes": procs})
    transition = advance(session)
    frozen = transition.session.engineering_state.frozen_slot_inputs
    assert frozen is not None
    assert frozen["lo_phases"]["hd1"] == pytest.approx(0.5, abs=1e-12)
    assert frozen["lo_phases"]["hd2"] == pytest.approx(0.5, abs=1e-12)
    # Deliberately replacing the process or its seed is still rejected.
    for wrong in (_fixed_lo_processes(0.6), _fixed_lo_processes(0.5, seed=1)):
        with pytest.raises(SessionError) as exc:
            open_session(run, None, {"processes": wrong})
        assert exc.value.code == "engineering_prepared_mismatch"
    # Store rebuild preserves the frozen process configuration and fingerprint.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        store = ExperimentStore(Path(tmp) / "proc.db")
        store.create_experiment("proc", run, engineering_run=run)
        rebuilt = store.get_engineering_prepared("proc")
        assert rebuilt is not None
        assert rebuilt.prepared.fingerprint == run.prepared.fingerprint
        rebuilt_session = open_session(rebuilt)
        rebuilt_frozen = advance(rebuilt_session).session.engineering_state.frozen_slot_inputs
        assert rebuilt_frozen["lo_phases"]["hd1"] == pytest.approx(0.5, abs=1e-12)


def _ar1_lo_processes(*, seed: int = 0) -> dict:
    return {
        "schema": "process_spec_v1",
        "seed": seed,
        "repeat": 0,
        "processes": [
            {
                "id": "LO_AR",
                "kind": "ar1",
                "domain": "environment",
                "mean": 0.0,
                "sigma": 0.2,
                "a": 0.8,
                "initial": 0.0,
            }
        ],
        "bindings": [
            {
                "instance": "*",
                "event_kind": "lo_source",
                "param": "phase",
                "terms": [{"process": "LO_AR", "weight": 1.0}],
            }
        ],
    }


def test_engineering_shared_lo_fixed_and_memory_processes_roundtrip() -> None:
    from cvsim.lab.engineering_run import prepare_engineering_run
    from cvsim.lab.experiment_session import advance, open_session
    from cvsim.lab.experiment_store import ExperimentStore
    from cvsim.tdm.processes import advance_processes, initialize_processes

    fixed = _fixed_lo_processes(0.5)
    fixed_run = prepare_engineering_run(
        _p8_session_doc(), _p8_settings(64), start={"processes": fixed}
    )
    session = open_session(fixed_run)
    hd1_values: list[float] = []
    for _ in range(64):
        transition = advance(session)
        session = transition.session
        frozen = session.engineering_state.frozen_slot_inputs
        assert frozen["lo_phases"]["hd1"] == pytest.approx(0.5, abs=1e-12)
        assert frozen["lo_phases"]["hd2"] == pytest.approx(0.5, abs=1e-12)
        for rec in transition.records:
            if rec.get("op") == "homodyne" and rec.get("instance") == "hd1":
                hd1_values.append(float(rec["value"]))
    assert len(hd1_values) == 64
    # Analytic mean x_phi = sqrt(2) cos(phi) for coherent alpha=1.
    assert float(np.mean(hd1_values)) == pytest.approx(
        math.sqrt(2.0) * math.cos(0.5), abs=0.30
    )

    procs = _ar1_lo_processes()
    expected_state = initialize_processes(procs, {"seed": 0, "repeat": 0})
    expected_lo: list[float] = []
    for slot in range(6):
        expected_state, values = advance_processes(expected_state, slot)
        expected_lo.append(float(values["LO_AR"]))
    run = prepare_engineering_run(
        _p8_session_doc(), _p8_settings(6), start={"processes": procs}
    )
    reference = open_session(run)
    reference_events: list[Any] = []
    reference_lo: list[dict[str, float]] = []
    seen_lo_slots: set[int] = set()
    while not reference.settled:
        transition = advance(reference, unit="event")
        reference_events.append((transition.records, transition.engineering))
        reference = transition.session
        frozen = reference.engineering_state.frozen_slot_inputs
        if frozen is not None and frozen["slot"] not in seen_lo_slots:
            seen_lo_slots.add(frozen["slot"])
            reference_lo.append(dict(frozen["lo_phases"]))
    assert len(reference_lo) == 6
    for slot, lo in enumerate(reference_lo):
        assert lo["hd1"] == pytest.approx(expected_lo[slot], abs=1e-12)
        assert lo["hd2"] == pytest.approx(expected_lo[slot], abs=1e-12)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        import json
        from dataclasses import replace

        from cvsim.lab.engineering_run import (
            deserialize_lab_state,
            serialize_lab_state,
        )

        store = ExperimentStore(Path(tmp) / "ar1.db")
        store.create_experiment("ar1", run, engineering_run=run)
        resumed = open_session(run)
        events: list[Any] = []
        saved = False
        while not resumed.settled:
            transition = advance(resumed, unit="event")
            events.append((transition.records, transition.engineering))
            resumed = transition.session
            if (
                not saved
                and resumed.run_state.slot == 2
                and resumed.run_state.slot_open
                and resumed.engineering_state.pending_ideal
            ):
                extra = json.loads(
                    json.dumps(
                        serialize_lab_state(
                            resumed.engineering_state, run=run, session=resumed
                        )
                    )
                )
                restored = deserialize_lab_state(
                    resumed.engineering_state.state.copy(), extra, run=run
                )
                assert (
                    serialize_lab_state(restored, run=run, session=resumed) == extra
                )
                resumed = replace(resumed, engineering_state=restored)
                saved = True
        assert saved
        assert events == reference_events


def test_engineering_shared_lo_process_branch_and_recompute(tmp_path: Path) -> None:
    from cvsim.lab.engineering_run import prepare_engineering_run
    from cvsim.lab.experiment_branch import fork_branch
    from cvsim.lab.experiment_recompute import plan_recompute, recompute_feedback_session
    from cvsim.lab.experiment_session import advance, open_session
    from cvsim.lab.experiment_store import ExperimentStore

    procs = _ar1_lo_processes()
    run = prepare_engineering_run(
        _p8_session_doc(), _p8_settings(6), start={"processes": procs}
    )
    store = ExperimentStore(tmp_path / "ar1-branch.db")
    store.create_experiment("ar1b", run, engineering_run=run)
    parent = open_session(run)
    for _ in range(2):
        transition = advance(parent)
        parent = transition.session
        branch = store.get_branch("main", "ar1b")
        store.commit(
            {
                "experiment_id": "ar1b",
                "branch_id": branch["branch_id"],
                "commit_id": branch["commit_id"],
                "version": branch["version"],
            },
            transition,
        )
    head = store.get_branch("main", "ar1b")
    parent_commit = {
        "experiment_id": "ar1b",
        "branch_id": "ar1b/main",
        "commit_id": head["commit_id"],
    }
    paired = fork_branch(
        parent_commit,
        policy_patch={"controls": {"pm1.theta": {"gain": 4.0, "offset": 0.0}}},
        random_policy="same",
        store=store,
        branch_name="paired",
    )
    independent = fork_branch(
        parent_commit,
        random_policy={"policy": "independent", "tag": "indep-1"},
        store=store,
        branch_name="independent",
    )

    def _tail(session: Any, count: int) -> tuple[list[dict[str, float]], list[float]]:
        lo_phases: list[dict[str, float]] = []
        hd1: list[float] = []
        for _ in range(count):
            transition = advance(session)
            session = transition.session
            frozen = session.engineering_state.frozen_slot_inputs
            assert frozen is not None
            lo_phases.append(dict(frozen["lo_phases"]))
            for rec in transition.records:
                if rec.get("op") == "homodyne" and rec.get("instance") == "hd1":
                    hd1.append(float(rec["value"]))
        return lo_phases, hd1

    parent_lo, parent_hd1 = _tail(parent, 4)
    paired_session = store.load_committed(paired.branch_id, paired.commit_id)
    paired_lo, paired_hd1 = _tail(paired_session, 4)
    independent_session = store.load_committed(
        independent.branch_id, independent.commit_id
    )
    assert independent_session.run_state.random_policy == "independent"
    assert independent_session.run_state.process_state is not None
    assert independent_session.run_state.process_state.branch_policy == "independent"
    independent_lo, _independent_hd1 = _tail(independent_session, 4)
    assert paired_lo == parent_lo
    assert paired_hd1 == parent_hd1
    assert independent_lo != parent_lo
    assert any(
        abs(independent_lo[i]["hd1"] - parent_lo[i]["hd1"]) > 1e-9 for i in range(4)
    )

    # Full recompute of a frozen config change keeps the shared process frozen
    # in the derived experiment and matches an independent strict reference.
    preview = plan_recompute(
        store,
        {
            "experiment_id": "ar1b",
            "branch": "main",
            "detector": "hd1",
            "setting": "default",
            "slot_start": 2,
            "slot_stop": 4,
        },
        {
            "kind": "control_gain",
            "binding_id": "b_phase",
            "gain": 4.0,
            "offset": 0.0,
        },
    )
    assert preview.execution == "feedback_resim"
    report = recompute_feedback_session(
        store, preview, experiment_id="ar1b-derived"
    ).to_dict()
    meta = report["recompute"]
    derived_run = store.get_engineering_prepared(meta["new_experiment_id"])
    assert derived_run is not None
    assert derived_run.prepared.settings.get("processes") == run.prepared.settings.get(
        "processes"
    )
    mut_doc = _p8_session_doc()
    for dev in mut_doc["signal_graph"]["devices"]:
        if dev["id"] == "ctrl":
            dev["params"] = {"gain": 4.0, "offset": 0.0}
    strict_run = prepare_engineering_run(
        mut_doc, _p8_settings(6), start={"processes": procs}
    )
    strict = open_session(strict_run)
    strict_optical: list[dict[str, Any]] = []
    strict_lo: dict[str, dict[str, float]] = {}
    while not strict.settled:
        transition = advance(strict, unit="event")
        strict = transition.session
        for rec in transition.records:
            if rec.get("op") == "homodyne":
                strict_optical.append(
                    {
                        "slot": int(rec.get("slot", 0)),
                        "instance": str(rec.get("instance")),
                        "op": rec.get("op"),
                        "value": float(rec.get("value")),
                    }
                )
        frozen = strict.engineering_state.frozen_slot_inputs
        if frozen is not None:
            strict_lo[str(int(frozen["slot"]))] = dict(frozen["lo_phases"])
    assert len(meta["optical_records"]) == len(strict_optical)
    for got, expected in zip(meta["optical_records"], strict_optical, strict=True):
        assert int(got["slot"]) == expected["slot"]
        assert str(got["instance"]) == expected["instance"]
        assert got["op"] == expected["op"]
        assert float(got["value"]) == pytest.approx(expected["value"], abs=1e-12)
    for slot_key, expected_lo in strict_lo.items():
        if slot_key in meta["phase_by_slot"]:
            assert meta["phase_by_slot"][slot_key]["lo_phases"] == expected_lo


def test_engineering_session_uses_arriving_lo_power_and_phase() -> None:
    from cvsim.lab.engineering_run import prepare_engineering_run

    base_doc = _p8_session_doc()
    base_run = prepare_engineering_run(base_doc, _p8_settings(2))
    assert base_run.signal_plan.lo["reference"]["receivers"]["hd1"]["mixer"] == "mix"
    assert base_run.channels["hd1"].reference_field.power_w == pytest.approx(1e-3, rel=1e-12)
    assert base_run.channels["hd1"].reference_field.phase == pytest.approx(0.0)
    assert base_run.channels["hd1"].receiver_map.phase == pytest.approx(0.0)

    phase_doc = _p8_session_doc(lo_phase=math.pi / 2, lo_loss_t=0.25)
    phase_run = prepare_engineering_run(phase_doc, _p8_settings(2))
    ref = phase_run.channels["hd1"].reference_field
    assert ref.power_w == pytest.approx(0.25e-3, rel=1e-12)
    assert ref.phase == pytest.approx(math.pi / 2)
    assert ref.losses[-1]["T"] == pytest.approx(0.25)
    assert phase_run.channels["hd1"].receiver_map.power_w == pytest.approx(0.25e-3, rel=1e-12)
    assert phase_run.channels["hd1"].receiver_map.phase == pytest.approx(math.pi / 2)
    # Legacy hd2 receiver without explicit LO graph still uses the shared source.
    assert phase_run.channels["hd2"].reference_field.power_w == pytest.approx(1e-3, rel=1e-12)

    base_values, base_frozen = _hd1_means(_p8_session_doc(), 16)
    half_values, half_frozen = _hd1_means(_p8_session_doc(lo_phase=math.pi / 2), 16)
    pi_values, pi_frozen = _hd1_means(_p8_session_doc(lo_phase=math.pi), 16)
    assert base_frozen and half_frozen and pi_frozen
    assert base_frozen[-1] == pytest.approx(0.0)
    assert half_frozen[-1] == pytest.approx(math.pi / 2)
    assert pi_frozen[-1] == pytest.approx(math.pi)
    # The same coherent amplitude alpha=1 has x_phi mean sqrt2 cos(phi); LO
    # phase changes the actual measurement distribution, not just labels.
    assert float(np.mean(base_values)) > 0.8
    assert abs(float(np.mean(half_values))) < 0.6
    assert float(np.mean(pi_values)) < -0.8
    assert not np.allclose(base_values, half_values)
