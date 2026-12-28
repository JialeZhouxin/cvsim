"""P8.8 iter53: 安全余量补测（network_io._parse_observations、
processes.retarget_process_state、experiment_branch._resolve_parent）。"""

from __future__ import annotations

import pytest

from cvsim.lab.experiment_branch import BranchError, _resolve_parent
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.network_io import NetworkDesignError, _parse_observations
from cvsim.tdm.processes import ProcessError, initialize_processes, retarget_process_state


def test_network_io_parse_observations_branches() -> None:
    assert _parse_observations(None) == {"targets": [], "start_slot": None, "xingqi": None}

    for bad in (
        {"targets": "bad"},
        {"targets": [{"name": "t0", "unit": "", "terms": []}]},
        {"targets": [{"name": "t0", "terms": "bad"}]},
        {"targets": [{"name": "t0", "terms": [{"instance": "h1", "port": 123}]}]},
        {"xingqi": {"roles": {"A": ""}}},
    ):
        with pytest.raises(NetworkDesignError):
            _parse_observations(bad)

    parsed = _parse_observations(
        {
            "targets": [
                {
                    "name": "t0",
                    "unit": "V",
                    "terms": [{"instance": "h1", "port": "out", "offset": 0, "weight": 1.0}],
                }
            ],
            "start_slot": 1,
            "xingqi": {"roles": {"A": "h1", "B": None, "C": None, "D": None}, "readout_offset": 16},
        }
    )
    assert parsed["start_slot"] == 1
    assert parsed["xingqi"]["readout_offset"] == 16


def test_retarget_process_state_and_resolve_parent(tmp_path) -> None:
    st = initialize_processes({"processes": [], "bindings": []}, {"seed": 0, "repeat": 0})
    with pytest.raises(ProcessError):
        retarget_process_state(st, branch_policy="bogus", branch_tag=None)
    with pytest.raises(TypeError):
        retarget_process_state("bad", branch_policy="same", branch_tag=None)  # type: ignore[arg-type]

    cloned = retarget_process_state(st, branch_policy="independent", branch_tag="tag1")
    assert cloned.branch_policy == "independent"
    assert cloned.branch_tag == "tag1"

    store = ExperimentStore(tmp_path / "br53.db")
    try:
        for bad in (
            "bad",
            {},
            {"experiment_id": "e1"},
            {"experiment_id": "e1", "branch": "main"},
        ):
            with pytest.raises(BranchError):
                _resolve_parent(store, bad)
    finally:
        store.close()
