"""P8.8 iter56: 为 90.00% 干净全量验收留出安全缓冲（state.replace_modes、
network_io._parse_connections、processes._parse_process trajectory/ar1）。"""

from __future__ import annotations

import pytest

from cvsim.gaussian import GaussianState
from cvsim.tdm.errors import StateError
from cvsim.tdm.network_io import NetworkDesignError, _parse_connections
from cvsim.tdm.processes import ProcessError, _parse_process
from cvsim.tdm.state import EventKey, TdmState


def test_tdm_state_replace_modes_rejections() -> None:
    k0 = EventKey("s1", "out", 0, "emit")
    k1 = EventKey("s1", "out", 1, "emit")
    k2 = EventKey("s1", "out", 2, "emit")
    k3 = EventKey("s1", "out", 3, "emit")
    st = TdmState(state=GaussianState.vacuum(2), mode_ids=[k0, k1])

    with pytest.raises(StateError):
        st.replace_modes([], [], GaussianState.vacuum(2))
    with pytest.raises(StateError):
        st.replace_modes([k0], [k2], GaussianState.vacuum(1))
    with pytest.raises(StateError):
        st.replace_modes([k0, k0], [k2, k3], GaussianState.vacuum(2))
    with pytest.raises(StateError):
        st.replace_modes([k0], [k1], GaussianState.vacuum(2))
    with pytest.raises(StateError, match="trusted replacement"):
        st.replace_modes([k0], [k2], GaussianState.vacuum(2), _trusted=True)


def test_network_io_parse_connections_rejections() -> None:
    instances = {
        "s1": {"id": "s1", "kind": "vacuum"},
        "h1": {"id": "h1", "kind": "homodyne"},
    }
    assert _parse_connections(None, instances) == ()

    for bad, code in (
        ("bad", "invalid_field"),
        (
            [
                {"id": "c1", "source": ["s1", "out"], "target": ["h1", "in"]},
                {"id": "c1", "source": ["s1", "out"], "target": ["h1", "in"]},
            ],
            "duplicate_connection_id",
        ),
        ([{"id": "c1", "source": ["s1"], "target": ["h1", "in"]}], "invalid_connection"),
        ([{"id": "c1", "source": [123, "out"], "target": ["h1", "in"]}], "invalid_connection"),
        (
            [{"id": "c1", "source": ["ghost", "out"], "target": ["h1", "in"]}],
            "unknown_connection_endpoint",
        ),
        (
            [{"id": "c1", "source": ["s1", "in"], "target": ["h1", "in"]}],
            "unknown_connection_endpoint",
        ),
    ):
        with pytest.raises(NetworkDesignError) as exc:
            _parse_connections(bad, instances)
        assert exc.value.code == code


def test_processes_parse_process_trajectory_and_ar1_rejections() -> None:
    for bad in (
        "bad",
        {"id": "", "kind": "fixed"},
        {"id": "p", "kind": "unknown_kind"},
        {"id": "p", "kind": "fixed", "domain": "alien"},
        {"id": "p", "kind": "trajectory", "trajectory": "bad"},
        {"id": "p", "kind": "trajectory", "trajectory": []},
        {"id": "p", "kind": "independent", "sigma": -1.0},
        {"id": "p", "kind": "ar1", "a": 1.0, "sigma": 0.1},
    ):
        with pytest.raises(ProcessError):
            _parse_process(bad)

    tr = _parse_process({"id": "pt", "kind": "trajectory", "trajectory": [0.1, 0.2]})
    assert tr["trajectory"] == [0.1, 0.2]
