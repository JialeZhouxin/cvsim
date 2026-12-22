"""P8C1: coherent reference-field propagation and receiver normalization."""

from __future__ import annotations

import math

import pytest

from cvsim.tdm.processes import advance_processes, initialize_processes
from cvsim.tdm.receiver import (
    ReceiverError,
    linearize_receiver,
    resolve_receiver,
)
from cvsim.tdm.temporal_delay import SlotWindowBasis
from tests.p8_reference import complex_beamsplitter, complex_phase


def _source(value: float = 1e-3, phase: float = 0.0, **extra: object) -> dict:
    out = {"power_w": value, "phase": phase, "wavelength_m": 1.55e-6, "polarization": "H"}
    out.update(extra)
    return out


def _plan(
    devices: list[dict],
    connections: list[dict],
    receivers: dict,
    *,
    power: float = 1e-3,
    phase: float = 0.0,
    source_extra: dict | None = None,
) -> dict:
    extra = dict(source_extra or {})
    return {
        "sources": {"src": _source(power, phase, **extra)},
        "devices": devices,
        "connections": connections,
        "receivers": receivers,
    }


def _split_plan(theta: float = -math.pi / 4.0, phi: float = 0.0, *, power: float = 1e-3) -> dict:
    return _plan(
        devices=[
            {"id": "bs", "kind": "optical_beamsplitter", "params": {"theta": theta, "phi": phi}},
            {"id": "mixA", "kind": "mixer_beamsplitter", "physical_ref": "HD_A"},
            {"id": "mixB", "kind": "mixer_beamsplitter", "physical_ref": "HD_B"},
        ],
        connections=[
            {"id": "c0", "source": ["src", "out"], "target": ["bs", "in0"]},
            {"id": "c1", "source": ["bs", "out0"], "target": ["mixA", "lo"]},
            {"id": "c2", "source": ["bs", "out1"], "target": ["mixB", "lo"]},
        ],
        receivers={
            "HD_A": {
                "mixer": "mixA",
                "ports": {"lo": {"metadata": {"wavelength_m": 1.55e-6, "polarization": "H"}}},
            },
            "HD_B": {
                "mixer": "mixB",
                "ports": {"lo": {"metadata": {"wavelength_m": 1.55e-6, "polarization": "H"}}},
            },
        },
        power=power,
    )


def test_split_power_and_phase_match_complex_transfer() -> None:
    from cvsim.tdm.reference_field import propagate_reference

    plan = _split_plan()
    fields = propagate_reference(plan, 0, period_s=40e-9)
    assert set(fields) == {"HD_A", "HD_B"}
    expected_out0, expected_out1 = complex_beamsplitter(math.sqrt(1e-3), 0j, -math.pi / 4.0, 0.0)
    assert fields["HD_A"].power_w == pytest.approx(0.5e-3, rel=1e-12)
    assert fields["HD_B"].power_w == pytest.approx(0.5e-3, rel=1e-12)
    assert fields["HD_A"].amplitude == pytest.approx(expected_out0, rel=1e-12)
    assert fields["HD_B"].amplitude == pytest.approx(expected_out1, rel=1e-12)
    assert fields["HD_A"].receiver_id == "HD_A"
    assert fields["HD_A"].transmission == pytest.approx(0.5, rel=1e-12)
    assert fields["HD_A"].source_id == "src"
    assert fields["HD_A"].source_identity == fields["HD_B"].source_identity
    assert fields["HD_A"].random_source == fields["HD_B"].random_source

    # 1 mW -> two 0.5 mW arms -> four 0.25 mW paths.
    four = _plan(
        devices=[
            {"id": "bs0", "kind": "optical_beamsplitter", "params": {"theta": -math.pi / 4}},
            {"id": "bs1", "kind": "optical_beamsplitter", "params": {"theta": -math.pi / 4}},
            {"id": "bs2", "kind": "optical_beamsplitter", "params": {"theta": -math.pi / 4}},
            {"id": "m1", "kind": "mixer_beamsplitter"},
            {"id": "m2", "kind": "mixer_beamsplitter"},
            {"id": "m3", "kind": "mixer_beamsplitter"},
            {"id": "m4", "kind": "mixer_beamsplitter"},
        ],
        connections=[
            {"source": ["src", "out"], "target": ["bs0", "in0"]},
            {"source": ["bs0", "out0"], "target": ["bs1", "in0"]},
            {"source": ["bs0", "out1"], "target": ["bs2", "in0"]},
            {"source": ["bs1", "out0"], "target": ["m1", "lo"]},
            {"source": ["bs1", "out1"], "target": ["m2", "lo"]},
            {"source": ["bs2", "out0"], "target": ["m3", "lo"]},
            {"source": ["bs2", "out1"], "target": ["m4", "lo"]},
        ],
        receivers={f"HD{i}": {"mixer": f"m{i}"} for i in (1, 2, 3, 4)},
    )
    four_fields = propagate_reference(four, 0, period_s=40e-9)
    assert [four_fields[f"HD{i}"].power_w for i in (1, 2, 3, 4)] == pytest.approx(
        [0.25e-3] * 4, rel=1e-12
    )


def test_phase_loss_polarity_and_unequal_split() -> None:
    from cvsim.tdm.reference_field import propagate_reference

    theta = math.acos(math.sqrt(0.9))
    plan = _plan(
        devices=[
            {"id": "bs", "kind": "optical_beamsplitter", "params": {"theta": theta, "phi": 0.0}},
            {"id": "phA", "kind": "optical_phase", "params": {"theta": math.pi / 2}},
            {"id": "lossA", "kind": "optical_loss", "params": {"T": 0.25}},
            {"id": "m1", "kind": "mixer_beamsplitter"},
            {"id": "m2", "kind": "mixer_beamsplitter"},
            {"id": "m3", "kind": "mixer_beamsplitter"},
        ],
        connections=[
            {"source": ["src", "out"], "target": ["bs", "in0"]},
            {"source": ["bs", "out0"], "target": ["phA", "in"]},
            {"source": ["phA", "out"], "target": ["lossA", "in"]},
            {"source": ["lossA", "out"], "target": ["m1", "lo"]},
            {"source": ["bs", "out1"], "target": ["m2", "lo"]},
            {"source": ["bs", "out1"], "target": ["m3", "lo"]},
        ],
        receivers={"HD_A": {"mixer": "m1"}, "HD_B": {"mixer": "m2"}},
    )
    fields = propagate_reference(plan, 0, period_s=40e-9)
    amp0, amp1 = complex_beamsplitter(math.sqrt(1e-3), 0j, theta, 0.0)
    expected_a = complex_phase(amp0, math.pi / 2) * math.sqrt(0.25)
    assert fields["HD_A"].amplitude == pytest.approx(expected_a, rel=1e-12)
    assert fields["HD_A"].power_w == pytest.approx(1e-3 * 0.9 * 0.25, rel=1e-12)
    assert fields["HD_B"].amplitude == pytest.approx(amp1, rel=1e-12)
    assert fields["HD_B"].power_w == pytest.approx(1e-3 * 0.1, rel=1e-12)
    assert fields["HD_A"].losses[-1]["T"] == pytest.approx(0.25)
    assert fields["HD_A"].phase_shifts[-1]["theta"] == pytest.approx(math.pi / 2)

    # Input on the other port uses U's second column; polarity=+1 stays.
    swapped = _plan(
        devices=[
            {"id": "bs", "kind": "optical_beamsplitter", "params": {"theta": theta, "phi": 0.3}},
            {"id": "m1", "kind": "mixer_beamsplitter"},
            {"id": "m2", "kind": "mixer_beamsplitter"},
        ],
        connections=[
            {"source": ["src", "out"], "target": ["bs", "in1"]},
            {"source": ["bs", "out0"], "target": ["m1", "lo"]},
            {"source": ["bs", "out1"], "target": ["m2", "lo"]},
        ],
        receivers={"A": {"mixer": "m1"}, "B": {"mixer": "m2"}},
    )
    out = propagate_reference(swapped, 0, period_s=40e-9)
    e0, e1 = complex_beamsplitter(0j, math.sqrt(1e-3), theta, 0.3)
    assert out["A"].amplitude == pytest.approx(e0, rel=1e-12)
    assert out["B"].amplitude == pytest.approx(e1, rel=1e-12)

    # Flipped polarity negates the field and does not change power.
    flipped_plan = _plan(
        devices=[
            {"id": "ph", "kind": "optical_phase", "params": {"theta": 0.4, "polarity": -1}},
            {"id": "m1", "kind": "mixer_beamsplitter"},
        ],
        connections=[
            {"source": ["src", "out"], "target": ["ph", "in"]},
            {"source": ["ph", "out"], "target": ["m1", "lo"]},
        ],
        receivers={"A": {"mixer": "m1"}},
    )
    flipped = propagate_reference(flipped_plan, 0, period_s=40e-9)["A"]
    assert flipped.amplitude == pytest.approx(-complex_phase(math.sqrt(1e-3), 0.4), rel=1e-12)
    assert flipped.power_w == pytest.approx(1e-3, rel=1e-12)
    assert flipped.polarity == -1

    # Beamsplitter polarity also negates both output fields.
    bs_flip = _split_plan()
    bs_flip["devices"][0]["params"]["polarity"] = -1
    flip_fields = propagate_reference(bs_flip, 0, period_s=40e-9)
    expected_flip0, expected_flip1 = complex_beamsplitter(math.sqrt(1e-3), 0j, -math.pi / 4.0, 0.0)
    assert flip_fields["HD_A"].amplitude == pytest.approx(-expected_flip0, rel=1e-12)
    assert flip_fields["HD_B"].amplitude == pytest.approx(-expected_flip1, rel=1e-12)


def test_shared_reference_is_sampled_once() -> None:
    from cvsim.tdm.reference_field import propagate_reference

    plan = _split_plan()
    plan["devices"].append({"id": "phB", "kind": "optical_phase", "params": {"theta": 0.0}})
    plan["connections"][2] = {"id": "c2", "source": ["bs", "out1"], "target": ["phB", "in"]}
    plan["connections"].append({"id": "c3", "source": ["phB", "out"], "target": ["mixB", "lo"]})
    process_spec = {
        "processes": [
            {"id": "LO", "kind": "independent", "sigma": 0.2, "mean": 0.0, "domain": "environment"},
            {
                "id": "BERR",
                "kind": "independent",
                "sigma": 0.05,
                "mean": 0.0,
                "domain": "environment",
            },
        ],
        "bindings": [
            {
                "instance": "*",
                "event_kind": "lo_source",
                "param": "phase",
                "terms": [{"process": "LO", "weight": 1.0}],
            },
            {
                "instance": "phB",
                "event_kind": "optical_phase",
                "param": "theta",
                "terms": [{"process": "BERR", "weight": 1.0}],
            },
        ],
    }
    state0 = initialize_processes(process_spec, {"seed": 3, "repeat": 1})
    # Read twice at same slot: cached value is reused, never resampled.
    state1, values = advance_processes(state0, 0)
    fields_a = propagate_reference(plan, 0, state0, period_s=40e-9)
    fields_b = propagate_reference(plan, 0, state0, period_s=40e-9)
    assert fields_a["HD_A"].phase == pytest.approx(values["LO"], abs=1e-12)
    assert fields_b["HD_A"].phase == pytest.approx(fields_a["HD_A"].phase, abs=1e-12)
    assert fields_a["HD_A"].random_source == fields_b["HD_A"].random_source
    assert fields_a["HD_B"].random_source == fields_b["HD_B"].random_source
    # Branch error only shifts HD_B and is recorded as a device drift source.
    assert fields_a["HD_B"].phase == pytest.approx(values["LO"] + values["BERR"], abs=1e-12)
    assert fields_a["HD_B"].drift_sources[-1]["instance"] == "phB"
    assert fields_a["HD_B"].drift_sources[-1]["param"] == "theta"
    assert fields_a["HD_A"].random_source != fields_a["HD_B"].random_source
    # The cached process state stayed at the same slot and was not advanced by
    # a second sample.
    assert state1.cached_slot == 0
    assert state0.cached_slot is None


def test_four_way_shared_process_sampled_once_per_slot() -> None:
    from cvsim.tdm.reference_field import propagate_reference

    arms = ("A", "B", "C", "D")
    devices = []
    connections = []
    receivers = {}
    for letter in arms:
        devices.append(
            {"id": f"ph{letter}", "kind": "optical_phase", "params": {"theta": 0.0}}
        )
        devices.append(
            {
                "id": f"mix{letter}",
                "kind": "mixer_beamsplitter",
                "physical_ref": f"HD_{letter}",
            }
        )
        connections.append(
            {"id": f"lo_{letter}", "source": ["src", "out"], "target": [f"ph{letter}", "in"]}
        )
        connections.append(
            {
                "id": f"ph_mix_{letter}",
                "source": [f"ph{letter}", "out"],
                "target": [f"mix{letter}", "lo"],
            }
        )
        receivers[f"HD_{letter}"] = {
            "mixer": f"mix{letter}",
            "ports": {"lo": {"metadata": {"wavelength_m": 1.55e-6, "polarization": "H"}}},
        }
    plan = _plan(devices=devices, connections=connections, receivers=receivers)
    offsets = {"A": 0.1, "B": 0.2, "C": 0.3, "D": 0.4}
    process_spec = {
        "schema": "process_spec_v1",
        "seed": 5,
        "repeat": 0,
        "processes": [
            {"id": "LO", "kind": "independent", "sigma": 0.05, "mean": 0.0, "domain": "environment"}
        ]
        + [
            {
                "id": f"ERR_{letter}",
                "kind": "fixed",
                "value": offsets[letter],
                "domain": "environment",
            }
            for letter in arms
        ],
        "bindings": [
            {
                "instance": "*",
                "event_kind": "lo_source",
                "param": "phase",
                "terms": [{"process": "LO", "weight": 1.0}],
            }
        ]
        + [
            {
                "instance": f"ph{letter}",
                "event_kind": "optical_phase",
                "param": "theta",
                "terms": [{"process": f"ERR_{letter}", "weight": 1.0}],
            }
            for letter in arms
        ],
    }
    state = initialize_processes(process_spec, {"seed": 5, "repeat": 0})
    last_fields: dict | None = None
    for slot in (0, 1):
        state_before = state
        state_slot, values = advance_processes(state_before, slot)
        fields_a = propagate_reference(plan, slot, state_before, period_s=40e-9)
        fields_b = propagate_reference(plan, slot, state_before, period_s=40e-9)
        shared = float(values["LO"])
        for letter in arms:
            expected_phase = shared + offsets[letter]
            got = fields_a[f"HD_{letter}"]
            repeated = fields_b[f"HD_{letter}"]
            assert got.phase == pytest.approx(expected_phase, abs=1e-12)
            assert repeated.phase == pytest.approx(got.phase, abs=1e-12)
            assert repeated.random_source == got.random_source
            assert got.drift_sources[0]["terms"][0]["process"] == "LO"
            assert got.drift_sources[0]["terms"][0]["value"] == pytest.approx(
                shared, abs=1e-12
            )
            assert got.drift_sources[-1]["instance"] == f"ph{letter}"
        # One slot advance produces one shared LO value reused by all four arms.
        assert state_before.cached_slot == (None if slot == 0 else slot - 1)
        assert state_slot.cached_slot == slot
        assert len({fields_a[f"HD_{letter}"].random_source for letter in arms}) == 4
        last_fields = fields_a
        state = state_slot
    assert last_fields is not None
    assert len({last_fields[f"HD_{letter}"].phase for letter in arms}) == 4


def test_zero_lo_rejects_normalized_output() -> None:
    from cvsim.tdm.reference_field import (
        ReferenceField,
        propagate_reference,
        receiver_map_from_reference,
    )

    plan = _split_plan(power=0.0)
    fields = propagate_reference(plan, 0, period_s=40e-9)
    assert fields["HD_A"].power_w == 0.0
    assert fields["HD_A"].amplitude == 0j
    assert fields["HD_B"].power_w == 0.0
    # Dark port (one input unconnected) is also zero power but still traceable.
    one_port = _plan(
        devices=[{"id": "m1", "kind": "mixer_beamsplitter"}],
        connections=[],
        receivers={"HD_A": {"mixer": "m1"}},
        power=0.0,
    )
    dark = propagate_reference(one_port, 0, period_s=40e-9)["HD_A"]
    assert dark.power_w == 0.0

    binding = {
        "beam_splitter": {"T": 0.5, "port_order": "signal_to_diff"},
        "pd_minus": {"responsivity_a_per_w": 2e-8, "polarity": 1},
        "pd_plus": {"responsivity_a_per_w": 2e-8, "polarity": 1},
        "lo": {"power_w": 0.0, "wavelength_m": 1.55e-6, "phase": 0.0, "matched": True},
    }
    with pytest.raises(ReceiverError) as exc_info:
        resolve_receiver(binding, None, ["normalized_quadrature"])
    assert exc_info.value.code == "zero_lo"

    decision = resolve_receiver(
        {
            **binding,
            "lo": {"power_w": 1e-3, "wavelength_m": 1.55e-6, "phase": 0.0, "matched": True},
        },
        None,
        ["normalized_quadrature"],
    )
    basis = SlotWindowBasis(period_s=40e-9, nominal_slots=0, width_s=40e-9)
    with pytest.raises(ReceiverError) as exc_info:
        linearize_receiver(
            decision,
            {"power_w": 0.0, "wavelength_m": 1.55e-6, "phase": 0.0},
            basis,
        )
    assert exc_info.value.code == "zero_lo"
    zero_field = ReferenceField.from_power(0.0, phase=0.3, wavelength_m=1.55e-6)
    with pytest.raises(ReceiverError) as exc_info:
        receiver_map_from_reference(decision, zero_field, basis)
    assert exc_info.value.code == "zero_lo"

    # Actual propagated arm power and phase feed the receiver map.
    live = propagate_reference(_split_plan(), 0, period_s=40e-9)["HD_A"]
    receiver_map = receiver_map_from_reference(decision, live, basis)
    assert receiver_map.power_w == pytest.approx(live.power_w, rel=1e-12)
    assert receiver_map.phase == pytest.approx(live.phase, abs=1e-12)
    assert receiver_map.shot_var == pytest.approx(0.5, rel=1e-12)
    assert receiver_map.beta == pytest.approx(
        math.sqrt(live.power_w * 40e-9 / (6.62607015e-34 * 299792458.0 / 1.55e-6)), rel=1e-9
    )


def test_receiver_mode_metadata_and_unknown_model_rejected() -> None:
    from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference
    from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

    width = 40e-9
    version = MODE_BASIS_VERSION

    def make_plan(
        source_basis: str,
        receiver_basis: str,
        *,
        source_width: float | None = width,
        receiver_width: float | None = width,
        source_version: str | None = version,
        receiver_version: str | None = version,
        mismatch_model: str | None = None,
    ) -> dict:
        source_meta = {
            "wavelength_m": 1.55e-6,
            "polarization": "H",
            "basis": source_basis,
        }
        receiver_meta = {
            "wavelength_m": 1.55e-6,
            "polarization": "H",
            "basis": receiver_basis,
        }
        if source_width is not None:
            source_meta["width_s"] = source_width
        if receiver_width is not None:
            receiver_meta["width_s"] = receiver_width
        if source_version is not None:
            source_meta["basis_version"] = source_version
        if receiver_version is not None:
            receiver_meta["basis_version"] = receiver_version
        receiver = {"mixer": "m", "ports": {"lo": {"metadata": receiver_meta}}}
        if mismatch_model is not None:
            receiver["mode_mismatch_model"] = mismatch_model
        return {
            "sources": {"src": {"power_w": 1e-3, "phase": 0.0, "metadata": source_meta}},
            "devices": [{"id": "m", "kind": "mixer_beamsplitter"}],
            "connections": [{"source": ["src", "out"], "target": ["m", "lo"]}],
            "receivers": {"HD": receiver},
        }

    equal = propagate_reference(make_plan("slot_rect", "slot_rect"), 0, period_s=width)
    assert equal["HD"].power_w == pytest.approx(1e-3, rel=1e-12)
    assert equal["HD"].mode_width_s == pytest.approx(width)
    assert equal["HD"].mode_basis_version == version
    synonym = propagate_reference(make_plan("rectangular", "slot_rect"), 0, period_s=width)
    assert synonym["HD"].power_w == pytest.approx(1e-3, rel=1e-12)

    cases = [
        ("slot_rect", "fourier_mode", {}),
        ("fourier_mode", "slot_rect", {}),
        ("slot_rect", "slot_rect", {"receiver_width": 20e-9}),
        (
            "slot_rect",
            "slot_rect",
            {"source_basis": "slot_rect", "receiver_version": "temporal_basis_v2"},
        ),
        ("slot_rect", "slot_rect", {"receiver_width": None}),
        ("slot_rect", "slot_rect", {"source_version": None}),
    ]
    for source_basis, receiver_basis, overrides in cases:
        if "source_basis" in overrides:
            source_basis = overrides["source_basis"]
        plan = make_plan(
            source_basis,
            receiver_basis,
            **{k: v for k, v in overrides.items() if k != "source_basis"},
        )
        with pytest.raises(ReferenceFieldError) as exc:
            propagate_reference(plan, 0, period_s=width)
        assert exc.value.code == "mode_mismatch"
        assert exc.value.details["port"] == "m.lo"
        assert exc.value.details["checks"]

    for mismatch_model in ("declared_overlap_v1", "magic_overlap_v9"):
        plan = make_plan(
            "slot_rect",
            "fourier_mode",
            mismatch_model=mismatch_model,
        )
        with pytest.raises(ReferenceFieldError) as exc:
            propagate_reference(plan, 0, period_s=width)
        assert exc.value.code == "mode_mismatch_model_unavailable"
        assert exc.value.details["port"] == "m.lo"
        assert exc.value.details["mismatch_model"] == mismatch_model
        assert exc.value.details["missing"] == [
            "implementation",
            "applicability",
            "error_bound",
        ]


def test_p82_mixer_signal_port_mode_matrix() -> None:
    from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference
    from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

    width = 40e-9
    version = MODE_BASIS_VERSION

    def make_plan(
        lo_basis: str,
        signal_basis: str,
        *,
        physical_basis: str = "discrete_orthogonal",
        signal_width: float | None = width,
        signal_version: str | None = version,
        signal_wavelength: float = 1.55e-6,
        signal_polarization: str = "H",
        physical_polarization: str = "H",
        mismatch_model: str | None = None,
    ) -> dict:
        receiver: dict = {
            "mixer": "m",
            "ports": {
                "lo": {
                    "metadata": {
                        "basis": lo_basis,
                        "width_s": width,
                        "basis_version": version,
                        "wavelength_m": 1.55e-6,
                        "polarization": "H",
                    }
                },
                "signal": {
                    "metadata": {
                        "basis": signal_basis,
                        "width_s": signal_width,
                        "basis_version": signal_version,
                        "wavelength_m": signal_wavelength,
                        "polarization": signal_polarization,
                    }
                },
            },
            "signal": {
                "basis": physical_basis,
                "width_s": width,
                "basis_version": version,
                "wavelength_m": 1.55e-6,
                "polarization": physical_polarization,
            },
        }
        if mismatch_model is not None:
            receiver["mode_mismatch_model"] = mismatch_model
        return {
            "sources": {
                "src": {
                    "power_w": 1e-3,
                    "phase": 0.0,
                    "metadata": {
                        "basis": lo_basis,
                        "width_s": width,
                        "basis_version": version,
                        "wavelength_m": 1.55e-6,
                        "polarization": "H",
                    },
                }
            },
            "devices": [{"id": "m", "kind": "mixer_beamsplitter"}],
            "connections": [{"source": ["src", "out"], "target": ["m", "lo"]}],
            "receivers": {"HD": receiver},
        }

    for lo_basis, port_basis, physical in (
        ("slot_rect", "slot_rect", "slot_rect"),
        ("rectangular", "slot_rect", "discrete_orthogonal"),
        ("slot_rect", "rectangular", "slot_rect"),
        ("slot_rect", "discrete_orthogonal", "slot_rect"),
        ("fourier_mode", "fourier_mode", "fourier_mode"),
    ):
        result = propagate_reference(
            make_plan(lo_basis, port_basis, physical_basis=physical), 0, period_s=width
        )
        assert result["HD"].power_w == pytest.approx(1e-3, rel=1e-12)

    reject_cases = [
        ("slot_rect", "fourier_mode", {}),
        ("fourier_mode", "slot_rect", {}),
        ("slot_rect", "slot_rect", {"physical_basis": "fourier_mode"}),
    ]
    for lo_basis, port_basis, overrides in reject_cases:
        with pytest.raises(ReferenceFieldError) as exc:
            propagate_reference(
                make_plan(lo_basis, port_basis, **overrides), 0, period_s=width
            )
        assert exc.value.code == "mode_mismatch"
        assert exc.value.details["port"] == "m.signal"
        assert exc.value.details["checks"]

    for overrides, expected in (
        ({"signal_width": 20e-9}, "时间模宽度不匹配"),
        ({"signal_version": "temporal_basis_v2"}, "时间基底版本不匹配"),
        ({"signal_wavelength": 850e-9}, "波长不匹配"),
        ({"signal_polarization": "V"}, "偏振不匹配"),
    ):
        with pytest.raises(ReferenceFieldError) as exc:
            propagate_reference(
                make_plan("slot_rect", "slot_rect", **overrides), 0, period_s=width
            )
        assert exc.value.code == "mode_mismatch"
        assert exc.value.details["port"] == "m.signal"
        assert any(expected in item for item in exc.value.details["checks"])

    for mismatch_model in ("declared_overlap_v1", "magic_overlap_v9"):
        with pytest.raises(ReferenceFieldError) as exc:
            propagate_reference(
                make_plan(
                    "fourier_mode",
                    "slot_rect",
                    mismatch_model=mismatch_model,
                ),
                0,
                period_s=width,
            )
        assert exc.value.code == "mode_mismatch_model_unavailable"
        assert exc.value.details["port"] == "m.signal"
        assert exc.value.details["missing"] == [
            "implementation",
            "applicability",
            "error_bound",
        ]


def test_p82_unknown_basis_partial_time_metadata_and_polarization_strict() -> None:
    from cvsim.tdm.reference_field import (
        ReferenceField,
        ReferenceFieldError,
        validate_reference_mode,
    )
    from cvsim.tdm.temporal_modes import (
        MODE_BASIS_VERSION,
        canonical_mode_identity,
        mode_identity_matches,
    )

    width = 40e-9
    version = MODE_BASIS_VERSION
    assert canonical_mode_identity("my_basis")[0] not in {"mode", "container"}
    assert mode_identity_matches("my_basis", "my_basis") is False

    field = ReferenceField.from_power(
        1e-3,
        0.0,
        wavelength_m=1.55e-6,
        polarization="H",
        mode_identity="slot_rect",
        mode_width_s=width,
        mode_basis_version=version,
    )
    # width_s/basis_version without a basis declaration must not skip checks.
    with pytest.raises(ReferenceFieldError) as exc:
        validate_reference_mode(
            field,
            target={
                "port": "hd1.lo",
                "metadata": {"width_s": width, "basis_version": version},
            },
        )
    assert exc.value.code == "mode_mismatch"
    assert any("缺少时间模基底声明" in item for item in exc.value.details["checks"])

    # Identical unregistered basis names are not a confirmed match.
    unknown = ReferenceField.from_power(
        1e-3,
        0.0,
        wavelength_m=1.55e-6,
        polarization="H",
        mode_identity="my_basis",
        mode_width_s=width,
        mode_basis_version=version,
    )
    with pytest.raises(ReferenceFieldError) as exc2:
        validate_reference_mode(
            unknown,
            target={
                "port": "hd1.lo",
                "metadata": {
                    "basis": "my_basis",
                    "width_s": width,
                    "basis_version": version,
                },
            },
        )
    assert exc2.value.code == "mode_mismatch"
    assert any("时间模不匹配" in item for item in exc2.value.details["checks"])

    # "matched" is a literal catalog default, never a polarization wildcard.
    with pytest.raises(ReferenceFieldError) as exc3:
        validate_reference_mode(
            field,
            target={
                "port": "hd1.lo",
                "metadata": {
                    "basis": "slot_rect",
                    "width_s": width,
                    "basis_version": version,
                    "polarization": "matched",
                },
            },
        )
    assert exc3.value.code == "mode_mismatch"
    assert any("偏振不匹配" in item for item in exc3.value.details["checks"])


def test_p82_field_compatibility_rejects_zero_amplitude_and_partial_time_metadata() -> None:
    from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference
    from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

    width = 40e-9
    version = MODE_BASIS_VERSION

    def make_plan(meta_a: dict, meta_b: dict, *, power_a: float = 0.0) -> dict:
        return {
            "sources": {
                "a": {"power_w": power_a, "phase": 0.0, "metadata": meta_a},
                "b": {"power_w": 1e-3, "phase": 0.0, "metadata": meta_b},
            },
            "devices": [
                {
                    "id": "bs",
                    "kind": "optical_beamsplitter",
                    "params": {"theta": -math.pi / 4.0, "phi": 0.0},
                },
                {"id": "m", "kind": "mixer_beamsplitter"},
            ],
            "connections": [
                {"source": ["a", "out"], "target": ["bs", "in0"]},
                {"source": ["b", "out"], "target": ["bs", "in1"]},
                {"source": ["bs", "out0"], "target": ["m", "lo"]},
            ],
            "receivers": {
                "HD": {
                    "mixer": "m",
                    "ports": {
                        "lo": {
                            "metadata": {
                                "wavelength_m": 1.55e-6,
                                "polarization": "H",
                                "basis": "slot_rect",
                                "width_s": width,
                                "basis_version": version,
                            }
                        }
                    },
                }
            },
        }

    base_meta = {
        "wavelength_m": 1.55e-6,
        "polarization": "H",
        "basis": "slot_rect",
        "width_s": width,
        "basis_version": version,
    }
    conflict_meta = dict(base_meta, wavelength_m=850e-9)
    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(
            make_plan(base_meta, conflict_meta, power_a=0.0), 0, period_s=width
        )
    assert exc.value.code == "mode_mismatch"
    assert exc.value.details["field"] == "wavelength_m"

    no_width = {k: v for k, v in base_meta.items() if k != "width_s"}
    with pytest.raises(ReferenceFieldError) as exc2:
        propagate_reference(make_plan(base_meta, no_width, power_a=1e-3), 0, period_s=width)
    assert exc2.value.code == "mode_mismatch"
    assert exc2.value.details["field"] == "mode_width_s"

    no_version = {k: v for k, v in base_meta.items() if k != "basis_version"}
    with pytest.raises(ReferenceFieldError) as exc3:
        propagate_reference(
            make_plan(base_meta, no_version, power_a=1e-3), 0, period_s=width
        )
    assert exc3.value.code == "mode_mismatch"
    assert exc3.value.details["field"] == "mode_basis_version"


def test_p82_intermediate_lo_device_port_metadata_checked() -> None:
    from cvsim.tdm.reference_field import ReferenceFieldError, propagate_reference
    from cvsim.tdm.temporal_modes import MODE_BASIS_VERSION

    width = 40e-9
    version = MODE_BASIS_VERSION
    source = {
        "power_w": 1e-3,
        "phase": 0.0,
        "metadata": {
            "wavelength_m": 1.55e-6,
            "polarization": "H",
            "basis": "slot_rect",
            "width_s": width,
            "basis_version": version,
        },
    }
    matching_meta = {
        "wavelength_m": 1.55e-6,
        "polarization": "H",
        "basis": "slot_rect",
        "width_s": width,
        "basis_version": version,
    }

    def make_plan(ports: dict) -> dict:
        return {
            "sources": {"src": source},
            "devices": [
                {"id": "ph", "kind": "optical_phase", "params": {"theta": 0.1}, "ports": ports},
                {"id": "m", "kind": "mixer_beamsplitter"},
            ],
            "connections": [
                {"source": ["src", "out"], "target": ["ph", "in"]},
                {"source": ["ph", "out"], "target": ["m", "lo"]},
            ],
            "receivers": {
                "HD": {
                    "mixer": "m",
                    "ports": {"lo": {"metadata": dict(matching_meta)}},
                }
            },
        }

    with pytest.raises(ReferenceFieldError) as exc:
        propagate_reference(
            make_plan(
                {
                    "in": {
                        "direction": "in",
                        "metadata": {"wavelength_m": 850e-9, "polarization": "H"},
                    },
                    "out": {"direction": "out", "metadata": dict(matching_meta)},
                }
            ),
            0,
            period_s=width,
        )
    assert exc.value.code == "mode_mismatch"
    assert exc.value.details["port"] == "ph.in"

    bad_out = dict(matching_meta, basis="fourier_mode")
    with pytest.raises(ReferenceFieldError) as exc2:
        propagate_reference(
            make_plan(
                {
                    "in": {"direction": "in", "metadata": dict(matching_meta)},
                    "out": {"direction": "out", "metadata": bad_out},
                }
            ),
            0,
            period_s=width,
        )
    assert exc2.value.code == "mode_mismatch"
    assert exc2.value.details["port"] == "ph.out"
