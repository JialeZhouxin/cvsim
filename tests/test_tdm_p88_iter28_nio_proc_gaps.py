"""P8.8 iter28: 覆盖 network_io._parse_params/_parse_instances 与
processes.initialize_processes 的校验分支。"""

from __future__ import annotations

import pytest

from cvsim.tdm.catalog import device_catalog
from cvsim.tdm.network_io import NetworkDesignError, _parse_instances, _parse_params
from cvsim.tdm.processes import ProcessError, initialize_processes


def test_network_io_parse_params_and_instances_errors() -> None:
    def _pe(kind: str, raw: dict) -> str:
        with pytest.raises(NetworkDesignError) as exc:
            _parse_params(kind, raw, "p")
        return exc.value.code

    assert _pe("vacuum", {"extra": 1}) == "unsupported_parameter"
    assert (
        _pe("phase", {"theta": {"$readout": {"instance": "h1"}, "extra": 1}}) == "unsupported_field"
    )
    assert _pe("coherent", {"alpha": 1.0}) == "invalid_parameter_type"
    assert _pe("delay", {"d": True}) == "invalid_parameter_type"
    assert _pe("delay", {"d": 1.5}) == "invalid_parameter_value"
    assert _pe("delay", {"d": 0}) == "invalid_parameter_value"
    assert _pe("phase", {"theta": True}) == "invalid_parameter_type"
    assert _pe("phase", {"theta": float("inf")}) == "invalid_parameter_value"
    assert _pe("loss", {"T": 1.5}) == "invalid_parameter_value"
    # 合法 complex 与 integer
    assert _parse_params("coherent", {"alpha": [0.2, -0.1]}, "p") == {"alpha": [0.2, -0.1]}
    assert _parse_params("delay", {"d": 2}, "p") == {"d": 2}

    catalog = device_catalog()["devices"]
    bases = {"discrete_orthogonal"}

    def _ie(raw) -> str:
        with pytest.raises(NetworkDesignError) as exc:
            _parse_instances(raw, catalog, bases)
        return exc.value.code

    assert _ie("bad") == "invalid_field"
    assert (
        _ie([{"id": "a", "kind": "vacuum"}, {"id": "a", "kind": "vacuum"}])
        == "duplicate_instance_id"
    )
    assert _ie([{"id": "a", "kind": "alien"}]) == "unsupported_device_kind"
    assert _ie([{"id": "a", "kind": "vacuum", "version": True}]) == "invalid_field"
    assert _ie([{"id": "a", "kind": "vacuum", "version": 99}]) == "unsupported_instance_version"
    assert _ie([{"id": "a", "kind": "vacuum", "basis": "nope"}]) == "undeclared_basis"


def test_initialize_processes_branches() -> None:
    spec = {
        "processes": [
            {
                "id": "p1",
                "kind": "ar1",
                "domain": "environment",
                "a": 0.5,
                "sigma": 0.1,
                "mean": 0.0,
                "initial": 0.2,
                "initial_std": 0.05,
            }
        ],
        "bindings": [],
    }
    st = initialize_processes(spec, "run-id")
    assert st.identity["identity"] == "run-id"
    assert "p1" in st.memory

    st2 = initialize_processes(spec, {"seed": 7, "repeat": 2})
    assert st2.seed == 7
    assert st2.repeat == 2

    with pytest.raises(ProcessError):
        initialize_processes(spec, 123)  # type: ignore[arg-type]
    with pytest.raises(ProcessError):
        initialize_processes(spec, {"seed": True})
    with pytest.raises(ProcessError):
        initialize_processes(spec, {"repeat": -1})
