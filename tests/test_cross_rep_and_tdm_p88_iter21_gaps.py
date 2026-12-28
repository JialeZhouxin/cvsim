"""P8.8 iter21: 覆盖 cross_rep.convert_state、reference_field.from_dict、
hierarchy._leaf_direct_pairs 与 window_control.schedule_window_control 分支。"""

from __future__ import annotations

import pytest

from cvsim.bosonic import BosonicState
from cvsim.cross_rep import CrossRepresentationError, convert_state
from cvsim.fock import FockState
from cvsim.gaussian import GaussianState
from cvsim.tdm.hierarchy import _leaf_direct_pairs
from cvsim.tdm.reference_field import ReferenceField, ReferenceFieldError
from cvsim.tdm.window_control import WindowControlError, schedule_window_control


def test_convert_state_dispatch_and_errors() -> None:
    g1 = GaussianState.coherent(0.2)
    g2 = GaussianState.vacuum(2)

    # 同表示：identity 与 permutation
    res_id = convert_state(g1, "gaussian", "gaussian")
    assert res_id.report.details["identity"] is True
    assert res_id.report.details["permutation"] is False

    res_perm = convert_state(g2, "gaussian", "gaussian", mode_order=(1, 0))
    assert res_perm.report.details["permutation"] is True

    # gaussian -> bosonic -> gaussian
    res_gb = convert_state(g1, "gaussian", "bosonic")
    assert isinstance(res_gb.state, BosonicState)
    res_bg = convert_state(res_gb.state, "bosonic", "gaussian")
    assert isinstance(res_bg.state, GaussianState)

    # 缺 cutoff
    with pytest.raises(CrossRepresentationError) as exc:
        convert_state(g1, "gaussian", "fock")
    assert exc.value.code == "invalid_cutoff"
    with pytest.raises(CrossRepresentationError) as exc:
        convert_state(res_gb.state, "bosonic", "fock")
    assert exc.value.code == "invalid_cutoff"

    # gaussian -> fock / bosonic -> fock / fock -> gaussian
    res_gf = convert_state(g1, "gaussian", "fock", cutoff=5)
    assert res_gf.report.cutoff == 5
    res_bf = convert_state(res_gb.state, "bosonic", "fock", cutoff=5)
    assert res_bf.report.cutoff == 5
    res_fg = convert_state(FockState.vacuum(cutoff=5), "fock", "gaussian", allow_lossy=True)
    assert isinstance(res_fg.state, GaussianState)

    # 不支持的方向 fock -> bosonic
    with pytest.raises(CrossRepresentationError) as exc:
        convert_state(res_gf.state, "fock", "bosonic")
    assert exc.value.code == "unsupported_conversion"


def test_reference_field_from_dict_branches() -> None:
    f = ReferenceField(source_id="lo0", amplitude=0.5 + 0.25j)
    assert ReferenceField.from_dict(f) is f

    with pytest.raises(ReferenceFieldError) as exc:
        ReferenceField.from_dict("bad")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_type"

    with pytest.raises(ReferenceFieldError) as exc:
        ReferenceField.from_dict({"unknown_k": 1})
    assert exc.value.code == "invalid_field"

    f_list = ReferenceField.from_dict({"source_id": "a", "amplitude": [1.0, -2.0]})
    assert f_list.amplitude == 1.0 - 2.0j

    f_map = ReferenceField.from_dict(
        {
            "source_id": "b",
            "complex_field": {"re": 0.5, "im": 0.5},
            "frequency_hz": 1.93e14,
            "mode_width_s": 1e-9,
            "mode_basis_version": "v1",
            "input_power_w": 0.5,
        }
    )
    assert f_map.amplitude == 0.5 + 0.5j
    assert f_map.mode_width_s == 1e-9
    assert f_map.mode_basis_version == "v1"

    f_scalar = ReferenceField.from_dict({"source_id": "c", "amplitude": 2.0})
    assert f_scalar.amplitude == 2.0 + 0j


def test_leaf_direct_pairs_all_kinds() -> None:
    assert _leaf_direct_pairs("vacuum") == []
    assert len(_leaf_direct_pairs("beamsplitter")) == 4
    assert _leaf_direct_pairs("phase") == [("in", "out")]
    assert _leaf_direct_pairs("homodyne") == [("in", "out")]
    assert _leaf_direct_pairs("keep") == []
    assert _leaf_direct_pairs("unknown_kind") == []


def test_schedule_window_control_rejections() -> None:
    base_bind = {
        "binding_id": "b1",
        "channel": "ch0",
        "window_name": "w1",
        "target_instance": "pm1",
        "target_param": "theta",
        "unit": "rad",
        "period_s": 40e-9,
        "hold": "slot_hold",
    }
    base_deliv = {
        "valid": True,
        "triggers_control": True,
        "value": 0.5,
        "slot": 0,
        "channel": "ch0",
        "window_name": "w1",
        "binding_id": "b1",
        "available_s": 40e-9,
    }

    assert schedule_window_control(base_bind, {**base_deliv, "valid": False}) is None
    assert schedule_window_control(base_bind, {**base_deliv, "value": None}) is None

    for bind_patch, deliv_patch, code in (
        ({}, {"hidden": True}, "hidden_not_allowed"),
        ({}, {"slot": -1}, "invalid_slot"),
        ({}, {"available_s": -1.0}, "invalid_value"),
        ({"binding_id": ""}, {}, "invalid_binding"),
        ({}, {"binding_id": "other"}, "binding_mismatch"),
        ({}, {"channel": "ch_other"}, "binding_mismatch"),
        ({}, {"window_name": "w_other"}, "binding_mismatch"),
        ({"target_instance": ""}, {}, "invalid_binding"),
        ({"target_param": ""}, {}, "invalid_binding"),
        ({"target_kind": "loss"}, {}, "unsupported_control_target"),
        ({"target_param": "phi"}, {}, "unsupported_control_target"),
        ({"unit": "deg"}, {}, "incompatible_units"),
        ({"sub_slot": True}, {}, "unsupported_subslot_control"),
    ):
        bind = {**base_bind, **bind_patch}
        deliv = {**base_deliv, **deliv_patch}
        with pytest.raises(WindowControlError) as exc:
            schedule_window_control(bind, deliv)
        assert exc.value.code == code
