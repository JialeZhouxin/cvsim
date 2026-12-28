"""P8.8 iter55: 突破 90.00% 并留出余量（hierarchy._Expander._resolve_endpoint
全部异常与正常解析分支、experiment_analysis._original_window_rows 分页截断与
window_control._channel_delays/_window_definition/_channel_period_s）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.experiment_analysis import _original_window_rows
from cvsim.tdm.hierarchy import ProjectFlattenError, _Expander
from cvsim.tdm.window_control import (
    WindowControlError,
    _channel_delays,
    _channel_period_s,
    _window_definition,
)


def test_hierarchy_resolve_endpoint_all_branches() -> None:
    exp = object.__new__(_Expander)
    scope = {
        "leaf_ok": {
            "kind": "leaf",
            "physical_id": "p_leaf",
            "ports": {
                "out": {"direction": "out", "signal": "classical"},
                "in": {"direction": "in", "signal": "optical"},
            },
        },
        "leaf_ambig": {
            "kind": "leaf",
            "physical_id": "p_amb",
            "ports": {
                "c1": {"direction": "out", "signal": "classical"},
                "c2": {"direction": "out", "signal": "classical"},
            },
        },
        "comp1": {
            "kind": "component",
            "ports": {
                "ext_out": {"physical_id": "p_inner", "leaf_port": "out0", "signal": "optical"},
            },
        },
    }

    assert exp._resolve_endpoint(scope, "leaf_ok", None, path=("root",)) == ("p_leaf", "out")
    assert exp._resolve_endpoint(
        scope, "leaf_ok", "in", path=("root",), require_signal="optical"
    ) == ("p_leaf", "in")
    assert exp._resolve_endpoint(
        scope, "comp1", "ext_out", path=("root",), require_signal="optical"
    ) == ("p_inner", "out0")

    for inst_id, port_name, req_sig, code in (
        ("missing", "out", None, "unknown_reference"),
        ("leaf_ambig", None, None, "ambiguous_readout_port"),
        ("leaf_ok", "bad_port", None, "unknown_reference"),
        ("leaf_ok", "in", "classical", "signal_type_mismatch"),
        ("comp1", "bad_ext", None, "unknown_reference"),
        ("comp1", "ext_out", "classical", "signal_type_mismatch"),
    ):
        with pytest.raises(ProjectFlattenError) as exc:
            exp._resolve_endpoint(scope, inst_id, port_name, path=("root",), require_signal=req_sig)
        assert exc.value.code == code


def test_original_window_rows_pagination_truncation() -> None:
    src = SimpleNamespace(
        experiment_id="e1",
        branch_id="b1",
        commit_id="c1",
        setting="s0",
        detector="hd1",
        slot_start=0,
        slot_stop=2,
        slot_period_s=10e-9,
    )

    class _LoopStore:
        def query_results(self, *args, **kwargs):
            return {"rows": [], "has_more": True, "next_cursor": "loop"}

    rows, warns = _original_window_rows(_LoopStore(), src)  # type: ignore[arg-type]
    assert rows == {}
    assert "original_window_query_truncated" in warns


def test_window_control_small_helpers() -> None:
    assert _channel_period_s({"period_s": 20e-9}) == pytest.approx(20e-9)
    with pytest.raises(WindowControlError):
        _channel_period_s({"period_s": -1.0})
    with pytest.raises(WindowControlError):
        _channel_period_s({})

    name, a, b, integ = _window_definition({"name": "w1", "start_s": 0.0, "stop_s": 5e-9})
    assert (name, a, b, integ) == ("w1", 0.0, 5e-9, "rectangular")
    with pytest.raises(WindowControlError):
        _window_definition("bad")

    d_chain, d_adc = _channel_delays(
        {"delivery_latency_s": 3e-9, "adc": {"delivery_latency_s": 1e-9}}
    )
    assert d_chain == pytest.approx(3e-9)
    assert d_adc == pytest.approx(1e-9)
