"""P8.8 iter29: 覆盖 visible.condition_visible 与 receiver.resolve_receiver/linearize_receiver。"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.tdm.receiver import ReceiverError, linearize_receiver, resolve_receiver
from cvsim.tdm.visible import VisiblePosteriorError, VisibleState, condition_visible


def test_condition_visible_unavailable_and_future_branches() -> None:
    with pytest.raises(VisiblePosteriorError):
        condition_visible("bad", {}, cutoff_s=1.0)  # type: ignore[arg-type]

    st = VisibleState(
        nmode=1,
        mean=np.zeros(2),
        cov=0.5 * np.eye(2),
        output_ids=(),
        output_available_s=(),
        transform={},
    )
    with pytest.raises(VisiblePosteriorError):
        condition_visible(st, {}, cutoff_s=float("nan"))

    # 未来记录不吸收（available_s > cutoff_s）
    st_fut = condition_visible(
        st,
        {"id": "r_fut", "y_index": 0, "value": 0.1, "available_s": 10.0},
        cutoff_s=5.0,
    )
    assert st_fut.status == "available"
    assert st_fut.delivered == []

    # 触发 quantized / saturated / nonlinear / lost_samples => posterior_unavailable
    st_q = condition_visible(
        st,
        {
            "id": "r_q",
            "y_index": 0,
            "value": 0.1,
            "available_s": 1.0,
            "quantized": True,
            "saturated": True,
            "nonlinear": True,
            "lost_samples": True,
        },
        cutoff_s=5.0,
    )
    assert st_q.status == "posterior_unavailable"
    assert "finite-bit quantization" in st_q.reason
    assert "ADC saturation" in st_q.reason
    assert "nonlinear observation" in st_q.reason
    assert "unknown lost-sample mechanism" in st_q.reason

    # 已 unavailable 后只追加元数据，且跳过重复 id / 未来记录
    st_after = condition_visible(
        st_q,
        [
            {"id": "r_q", "available_s": 1.0},
            {"id": "r_fut2", "available_s": 99.0},
            {"id": "r_new", "available_s": 2.0},
        ],
        cutoff_s=5.0,
    )
    assert len(st_after.delivered) == 2
    assert st_after.delivered[-1]["id"] == "r_new"
    assert st_after.delivered[-1]["absorbed"] is False


def test_receiver_resolve_and_linearize_rejections() -> None:
    with pytest.raises(ReceiverError):
        resolve_receiver({}, None, None)
    with pytest.raises(ReceiverError) as exc:
        resolve_receiver({"bogus": 1}, None, None)
    assert exc.value.code == "unsupported_field"
    with pytest.raises(ReceiverError) as exc:
        resolve_receiver({"beam_splitter": {}}, None, None)
    assert exc.value.code == "missing_field"
    with pytest.raises(ReceiverError) as exc:
        resolve_receiver({"beam_splitter": {"T": 1.0}}, None, None)
    assert exc.value.code == "invalid_value"
    with pytest.raises(ReceiverError) as exc:
        resolve_receiver({"beam_splitter": {"T": 0.5, "port_order": "bad"}}, None, None)
    assert exc.value.code == "incompatible_chain"
    with pytest.raises(ReceiverError):
        resolve_receiver({"beam_splitter": {"T": 0.5, "phi": float("nan")}}, None, None)
    with pytest.raises(ReceiverError) as exc:
        resolve_receiver(
            {"beam_splitter": {"T": 0.5, "port_order": "signal_to_sum"}},
            None,
            ["photocurrent"],
        )
    assert exc.value.code == "unknown_pd_current"

    dec = resolve_receiver(
        {
            "beam_splitter": {"T": 0.5},
            "pd_minus": {"responsivity_a_per_w": 0.8},
            "pd_plus": {"responsivity_a_per_w": 0.8},
            "lo": {"power_w": 1e-3, "wavelength_m": 1550e-9},
        },
        None,
        ["normalized_quadrature"],
    )
    # linearize_receiver 错误分支
    for bad_lo, bad_basis in (
        ({"power_w": -1.0, "wavelength_m": 1550e-9}, {"width_s": 1e-9}),
        ({"power_w": 0.0, "wavelength_m": 1550e-9}, {"width_s": 1e-9}),
        ({"power_w": 1e-3, "wavelength_m": 1550e-9}, "bad"),
        ({"power_w": 1e-3, "wavelength_m": 1550e-9}, {"width_s": 0.0}),
    ):
        with pytest.raises(ReceiverError):
            linearize_receiver(dec, bad_lo, bad_basis)

    rmap = linearize_receiver(
        dec, {"power_w": 1e-3, "wavelength_m": 1550e-9, "phase": 0.0}, {"width_s": 1e-9}
    )
    assert rmap.quadrature_gain > 0.0
    assert rmap.shot_var == pytest.approx(0.5)
