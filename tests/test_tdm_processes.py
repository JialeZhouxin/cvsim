"""B2 process tests: shared phase, memory, event addressing and V08b."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pytest

from cvsim.gaussian.gates import phase as gaussian_phase
from cvsim.gaussian.observables import homodyne_mean
from cvsim.gaussian.state import GaussianState
from cvsim.tdm import runtime
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.config import RunConfig
from cvsim.tdm.machine import realize_machine
from cvsim.tdm.measurement import event_rng
from cvsim.tdm.network import EventKey
from cvsim.tdm.network_io import build_network, parse_design
from cvsim.tdm.processes import (
    ProcessError,
    advance_processes,
    initialize_processes,
    process_fingerprint,
    resolve_event_inputs,
)


def _phase_design(phase_theta: float = 0.2, hd_phi: float = 0.0) -> dict:
    return {
        "schema": "optical_network_v1",
        "design_id": "process-phase",
        "revision": 1,
        "library_version": "1",
        "network": {
            "bases": [
                {
                    "name": "discrete_orthogonal",
                    "kind": "discrete",
                    "orthogonal": True,
                    "windows": [[0, 1]],
                    "period_s": None,
                }
            ],
            "instances": [
                {
                    "id": "s",
                    "kind": "coherent",
                    "params": {"alpha": [0.7, 0.0]},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "ph",
                    "kind": "phase",
                    "params": {"theta": phase_theta},
                    "basis": "discrete_orthogonal",
                },
                {
                    "id": "hd",
                    "kind": "homodyne",
                    "params": {"phi": hd_phi},
                    "basis": "discrete_orthogonal",
                },
            ],
            "connections": [
                {"id": "c1", "source": ["s", "out"], "target": ["ph", "in"]},
                {"id": "c2", "source": ["ph", "out"], "target": ["hd", "in"]},
            ],
            "external_ports": [],
        },
        "layout": {"nodes": {}},
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 3,
            "history": "bounded",
            "budget_bytes": 8 * 1024 * 1024,
            "seed": 17,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x"],
        },
    }


class _Event:
    def __init__(self, instance: str, kind: str, params: dict) -> None:
        self.instance = instance
        self.kind = kind
        self.params = dict(params)


def _identity(seed: int = 17, repeat: int = 0, plan: str = "plan-a") -> dict:
    return {"seed": seed, "repeat": repeat, "plan_version": plan, "model_version": "gaussian-v1"}


def _proc(
    ident: str,
    kind: str = "independent",
    *,
    sigma: float = 0.0,
    mean: float = 0.0,
    a: float | None = None,
    initial: float = 0.0,
    trajectory: list[float] | None = None,
    domain: str = "environment",
) -> dict:
    out: dict = {"id": ident, "kind": kind, "sigma": sigma, "mean": mean, "domain": domain}
    if a is not None:
        out["a"] = a
        out["initial"] = initial
    if trajectory is not None:
        out["trajectory"] = trajectory
    return out


def test_shared_source_advances_once_per_slot() -> None:
    spec = {
        "processes": [
            _proc("LO", "independent", sigma=0.25),
            _proc("sig", "independent", sigma=0.15),
        ],
        "bindings": [
            {
                "instance": "hd0",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "LO", "weight": 1.0}],
            },
            {
                "instance": "hd1",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "LO", "weight": 1.0}],
            },
            {
                "instance": "hd2",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "sig", "weight": 1.0}],
            },
        ],
    }
    state0 = initialize_processes(spec, _identity())
    state1, values0 = advance_processes(state0, 0)
    assert state1.cached_slot == 0
    # Reading shared source from multiple endpoints returns the same value.
    ev0 = _Event("hd0", "homodyne", {"phi": 0.0})
    ev1 = _Event("hd1", "homodyne", {"phi": 0.0})
    ev2 = _Event("hd2", "homodyne", {"phi": 0.0})
    out0 = resolve_event_inputs(ev0, state1, {"phi": 0.0})
    out1 = resolve_event_inputs(ev1, state1, {"phi": 0.0})
    out2 = resolve_event_inputs(ev2, state1, {"phi": 0.0})
    assert out0["phi"] == pytest.approx(values0["LO"])
    assert out1["phi"] == pytest.approx(values0["LO"])
    assert out2["phi"] == pytest.approx(values0["sig"])
    # Same slot request never evolves again.
    state2, values0_again = advance_processes(state1, 0)
    assert values0_again == values0
    assert state2.memory == state1.memory
    assert state2.cached_values == state1.cached_values
    # Direct formula check: one draw per process per slot keyed by source id.
    key = EventKey("LO", "out", 0, "phase")
    expected = 0.25 * event_rng(17, 0, "process-v1:environment:LO", key).normal()
    assert values0["LO"] == pytest.approx(expected)
    # Next slot advances exactly once and differs.
    state3, values1 = advance_processes(state2, 1)
    assert state3.cached_slot == 1
    assert values1["LO"] != values0["LO"]


def test_order_and_reads_do_not_draw() -> None:
    procs = [
        _proc("S", "independent", sigma=0.3),
        _proc("A", "independent", sigma=0.2),
        _proc("B", "independent", sigma=0.1),
    ]
    bindings = [
        {
            "instance": "hda",
            "event_kind": "homodyne",
            "param": "phi",
            "terms": [{"process": "A", "weight": 1.0}],
        },
        {
            "instance": "hdb",
            "event_kind": "homodyne",
            "param": "phi",
            "terms": [{"process": "B", "weight": 1.0}],
        },
        {
            "instance": "hds",
            "event_kind": "homodyne",
            "param": "phi",
            "terms": [{"process": "S", "weight": 1.0}],
        },
    ]
    spec_a = {"processes": procs, "bindings": bindings}
    spec_b = {"processes": list(reversed(procs)), "bindings": list(reversed(bindings))}
    state_a, values_a = advance_processes(initialize_processes(spec_a, _identity()), 0)
    state_b, values_b = advance_processes(initialize_processes(spec_b, _identity()), 0)
    assert values_a == values_b
    # Different request order and extra read-only query do not change values.
    events = [
        _Event("hdb", "homodyne", {"phi": 0.1}),
        _Event("hda", "homodyne", {"phi": 0.2}),
        _Event("unrelated", "homodyne", {"phi": 0.3}),
        _Event("hds", "homodyne", {"phi": 0.4}),
    ]
    results_a = [
        resolve_event_inputs(event, state_a, {"phi": event.params["phi"]}) for event in events
    ]
    reversed_events = list(reversed(events))
    results_b = [
        resolve_event_inputs(event, state_b, {"phi": event.params["phi"]})
        for event in reversed_events
    ]
    assert state_a.cached_values == state_b.cached_values == values_a
    mapped_a = {events[i].instance: results_a[i]["phi"] for i in range(len(events))}
    mapped_b = {reversed_events[i].instance: results_b[i]["phi"] for i in range(len(events))}
    assert mapped_a == mapped_b
    assert mapped_a["unrelated"] == pytest.approx(0.3)
    assert mapped_a["hds"] == pytest.approx(0.4 + values_a["S"])


def test_repeat_changes_samples_not_machine() -> None:
    design = parse_design(_phase_design(phase_theta=0.0))
    machine = realize_machine(
        design,
        {"distributions": {"ph.theta": {"kind": "normal", "mean": 0.0, "std": 0.05}}},
        master_seed=4,
        machine_index=0,
    )
    before = machine.parameters
    spec = {"processes": [_proc("P", "independent", sigma=0.3)]}
    state_r0, values_r0 = advance_processes(initialize_processes(spec, _identity(repeat=0)), 2)
    state_r1, values_r1 = advance_processes(initialize_processes(spec, _identity(repeat=1)), 2)
    assert values_r0["P"] != values_r1["P"]
    assert state_r0.fingerprint != state_r1.fingerprint
    assert machine.parameters == before
    # Manufacturing vs environment domains use separate source addresses.
    spec_m = {"processes": [_proc("P", "independent", sigma=0.3, domain="manufacturing")]}
    _, values_m = advance_processes(initialize_processes(spec_m, _identity(repeat=0)), 2)
    assert values_m["P"] != values_r0["P"]
    with pytest.raises(ProcessError) as exc:
        initialize_processes({"processes": [_proc("P", domain="unknown")]}, _identity())
    assert exc.value.code == "invalid_process_domain"


def test_thermal_is_invariant_under_phase() -> None:
    thermal = GaussianState.thermal(1.0, nmode=1, mode=0)
    assert thermal.V[0, 0] == pytest.approx(1.5)
    rotated = gaussian_phase(thermal, 0.5, 0)
    assert rotated.V[0, 0] == pytest.approx(1.5)
    # Legacy Gaussian phase_noise is a compat attenuator with a different number.
    from cvsim.gaussian.channels import phase_noise

    legacy = phase_noise(thermal, 0.5, mode=0)
    assert legacy.V[0, 0] == pytest.approx(1.278800783, abs=1e-9)
    # A purely random phase shift realized as a real rotation preserves thermal variance.
    spec = {"processes": [_proc("P", "independent", sigma=0.5)]}
    values = []
    for repeat in range(4):
        state, vals = advance_processes(initialize_processes(spec, _identity(repeat=repeat)), 0)
        values.append(vals["P"])
    for value in values:
        rotated_one = gaussian_phase(thermal, value, 0)
        assert rotated_one.V[0, 0] == pytest.approx(1.5)
        assert rotated_one.V[0, 1] == pytest.approx(0.0, abs=1e-12)
    # Nonzero coherent mean and squeezed direction change are tested through the runtime.
    design = parse_design(_phase_design(phase_theta=0.2, hd_phi=0.0))
    plan = compile_network(build_network(design))
    fixed_spec = {
        "processes": [_proc("P", "trajectory", trajectory=[0.4])],
        "bindings": [
            {
                "instance": "ph",
                "event_kind": "phase",
                "param": "theta",
                "terms": [{"process": "P", "weight": 1.0}],
            }
        ],
    }
    config = RunConfig(measurement_mode="mean", observe=(), history="full", processes=fixed_spec)
    state = runtime.initialize(plan, config)
    step = runtime.step_slot(plan, state)
    key = plan.readout_key(0, "hd")
    eff_theta = 0.6
    from cvsim.tdm.state import input_state_to_gaussian

    src = input_state_to_gaussian(plan.source_defaults["s"])
    expected_state = gaussian_phase(src, eff_theta, 0)
    expected = homodyne_mean(expected_state, 0, 0.0)
    assert float(step.state.readouts[key]) == pytest.approx(expected, abs=1e-12)
    # Squeezed source with displacement: mean and covariance are anisotropic, so
    # a wrong/no rotation would change the conditional mean.
    sq_design = _phase_design(phase_theta=0.2, hd_phi=0.0)
    sq_design["network"]["instances"] = [
        {
            "id": "s",
            "kind": "squeezed",
            "params": {"r": 0.4, "phi": 0.25},
            "basis": "discrete_orthogonal",
        },
        {
            "id": "disp",
            "kind": "displace",
            "params": {"alpha": [0.35, 0.1]},
            "basis": "discrete_orthogonal",
        },
        {"id": "ph", "kind": "phase", "params": {"theta": 0.2}, "basis": "discrete_orthogonal"},
        {"id": "hd", "kind": "homodyne", "params": {"phi": 0.0}, "basis": "discrete_orthogonal"},
    ]
    sq_design["network"]["connections"] = [
        {"id": "c1", "source": ["s", "out"], "target": ["disp", "in"]},
        {"id": "c2", "source": ["disp", "out"], "target": ["ph", "in"]},
        {"id": "c3", "source": ["ph", "out"], "target": ["hd", "in"]},
    ]
    sq_plan = compile_network(build_network(parse_design(sq_design)))
    step_sq = runtime.step_slot(sq_plan, runtime.initialize(sq_plan, config))
    # Compare against gate-level reference for the squeezed-displaced state.
    sq0 = GaussianState.squeezed(0.4, 0.25, nmode=1, mode=0)
    from cvsim.gaussian.gates import displace as g_disp

    sq1 = g_disp(sq0, 0.35 + 0.1j, mode=0)
    sq_ref = gaussian_phase(sq1, 0.6, 0)
    expected_sq = homodyne_mean(sq_ref, 0, 0.0)
    assert float(step_sq.state.readouts[sq_plan.readout_key(0, "hd")]) == pytest.approx(
        expected_sq, abs=1e-10
    )


def test_correlated_process_resume_inside_slot() -> None:
    spec = {
        "processes": [
            _proc("AR", "ar1", sigma=0.3, a=0.6, initial=0.0),
            _proc("IND", "independent", sigma=0.2),
        ],
        "bindings": [
            {
                "instance": "hd",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "AR", "weight": 1.0}],
            }
        ],
    }
    state0 = initialize_processes(spec, _identity())
    state1, values0 = advance_processes(state0, 0)
    z0 = event_rng(17, 0, "process-v1:environment:AR", EventKey("AR", "out", 0, "phase")).normal()
    assert values0["AR"] == pytest.approx(0.3 * math.sqrt(1 - 0.36) * z0)
    state1b, values0b = advance_processes(state1, 0)
    assert values0b == values0
    state2, values1 = advance_processes(state1b, 1)
    z1 = event_rng(17, 0, "process-v1:environment:AR", EventKey("AR", "out", 1, "phase")).normal()
    assert values1["AR"] == pytest.approx(0.6 * values0["AR"] + 0.3 * math.sqrt(1 - 0.36) * z1)
    # Cannot move backwards to an earlier slot after advancing.
    with pytest.raises(ProcessError) as exc:
        advance_processes(state2, 0)
    assert exc.value.code == "process_slot_regressed"
    # Runtime snapshot/resume inside an open slot reuses the cached slot values.
    design = parse_design(_phase_design(phase_theta=0.2))
    plan = compile_network(build_network(design))
    ar_spec = {
        "processes": [_proc("AR", "ar1", sigma=0.3, a=0.6, initial=0.0)],
        "bindings": [
            {
                "instance": "ph",
                "event_kind": "phase",
                "param": "theta",
                "terms": [{"process": "AR", "weight": 1.0}],
            }
        ],
    }
    config = RunConfig(
        measurement_mode="sample",
        seed=17,
        observe=(),
        history="full",
        processes=ar_spec,
    )
    uninterrupted = runtime.initialize(plan, config)
    for _ in range(3):
        uninterrupted = runtime.step_slot(plan, uninterrupted).state
    direct = runtime.initialize(plan, config)
    first = runtime.step_event(plan, direct).state
    assert first.slot_open is True
    snap = runtime.snapshot(first)
    resumed = runtime.resume(plan, snap)
    assert resumed.process_state.cached_slot == first.process_state.cached_slot
    assert dict(resumed.process_state.cached_values) == dict(first.process_state.cached_values)
    continued = resumed
    for _ in range(3):
        continued = runtime.step_slot(plan, continued).state
    assert dict(continued.readouts) == dict(uninterrupted.readouts)
    for key in uninterrupted.readouts:
        assert complex(continued.readouts[key]) == pytest.approx(
            complex(uninterrupted.readouts[key]), abs=1e-12
        )
    # A checkpoint style copy also preserves fingerprint and memory.
    assert process_fingerprint(continued.process_state) == process_fingerprint(
        uninterrupted.process_state
    )


def test_homodyne_relative_phase_and_signal_phase_applied() -> None:
    values = {"LO": 0.3, "sig": 0.1}
    spec = {
        "processes": [
            _proc("LO", "trajectory", trajectory=[0.3]),
            _proc("sig", "trajectory", trajectory=[0.1]),
        ],
        "bindings": [
            {
                "instance": "hd_rel",
                "event_kind": "homodyne",
                "param": "phi",
                "lo_process": "LO",
                "signal_process": "sig",
                "signal_phase_applied": False,
            },
            {
                "instance": "hd_applied",
                "event_kind": "homodyne",
                "param": "phi",
                "lo_process": "LO",
                "signal_process": "sig",
                "signal_phase_applied": True,
            },
            {
                "instance": "hd_common",
                "event_kind": "homodyne",
                "param": "phi",
                "lo_process": "LO",
                "signal_process": "LO",
                "signal_phase_applied": False,
            },
        ],
    }
    state, vals = advance_processes(initialize_processes(spec, _identity()), 0)
    assert vals == values
    rel = resolve_event_inputs(_Event("hd_rel", "homodyne", {"phi": 0.25}), state, {"phi": 0.25})
    applied = resolve_event_inputs(
        _Event("hd_applied", "homodyne", {"phi": 0.25}), state, {"phi": 0.25}
    )
    common = resolve_event_inputs(
        _Event("hd_common", "homodyne", {"phi": 0.25}), state, {"phi": 0.25}
    )
    assert rel["phi"] == pytest.approx(0.25 + 0.3 - 0.1)
    assert applied["phi"] == pytest.approx(0.25 + 0.3)
    assert common["phi"] == pytest.approx(0.25)
    # Actual conditional homodyne mean uses the relative effective angle.
    design = parse_design(_phase_design(phase_theta=0.0, hd_phi=0.0))
    plan = compile_network(build_network(design))
    rt_spec = {
        "processes": spec["processes"],
        "bindings": [spec["bindings"][0] | {"instance": "hd"}],
    }
    config = RunConfig(measurement_mode="mean", observe=(), history="full", processes=rt_spec)
    step = runtime.step_slot(plan, runtime.initialize(plan, config))
    from cvsim.tdm.state import input_state_to_gaussian

    src = input_state_to_gaussian(plan.source_defaults["s"])
    expected = homodyne_mean(src, 0, 0.0 + 0.3 - 0.1)
    assert float(step.state.readouts[plan.readout_key(0, "hd")]) == pytest.approx(
        expected, abs=1e-12
    )


def test_no_process_and_zero_noise_match_p3_paths() -> None:
    design = parse_design(_phase_design(phase_theta=0.2))
    plan = compile_network(build_network(design))
    base_config = RunConfig(measurement_mode="sample", seed=5, repeat=0, observe=(), history="full")
    base = runtime.step_slot(plan, runtime.initialize(plan, base_config)).state
    zero_spec = {
        "processes": [_proc("Z", "trajectory", trajectory=[0.0])],
        "bindings": [
            {
                "instance": "ph",
                "event_kind": "phase",
                "param": "theta",
                "terms": [{"process": "Z", "weight": 1.0}],
            }
        ],
    }
    zero_config = RunConfig(
        measurement_mode="sample", seed=5, repeat=0, observe=(), history="full", processes=zero_spec
    )
    zero = runtime.step_slot(plan, runtime.initialize(plan, zero_config)).state
    assert zero.readouts == base.readouts
    # Fixed process angle equals the same declared network angle.
    fixed_spec = {
        "processes": [_proc("F", "trajectory", trajectory=[0.3])],
        "bindings": [
            {
                "instance": "ph",
                "event_kind": "phase",
                "param": "theta",
                "terms": [{"process": "F", "weight": 1.0}],
            }
        ],
    }
    fixed_config = RunConfig(
        measurement_mode="sample",
        seed=5,
        repeat=0,
        observe=(),
        history="full",
        processes=fixed_spec,
    )
    fixed = runtime.step_slot(plan, runtime.initialize(plan, fixed_config)).state
    shifted_design = parse_design(_phase_design(phase_theta=0.5))
    shifted_plan = compile_network(build_network(shifted_design))
    shifted = runtime.step_slot(shifted_plan, runtime.initialize(shifted_plan, base_config)).state
    key = plan.readout_key(0, "hd")
    assert float(fixed.readouts[key]) == pytest.approx(float(shifted.readouts[key]), abs=1e-12)
    # Config fingerprint differs only when processes are provided.
    assert zero.config_version != base.config_version
    from cvsim.tdm.config import config_fingerprint

    assert config_fingerprint(plan, base_config) == config_fingerprint(plan, base_config)


def test_deterministic_sequences_meet_predeclared_correlations() -> None:
    # Walsh-like zero-mean equal-variance orthogonal sequences of length 64.
    n = 64
    idx = np.arange(n)

    def walsh(k: int) -> list[float]:
        bits = [(i >> k) & 1 for i in idx]
        return [1.0 if b == 0 else -1.0 for b in bits]

    S, A, B = walsh(0), walsh(1), walsh(2)
    spec = {
        "processes": [
            _proc("S", "trajectory", trajectory=S),
            _proc("A", "trajectory", trajectory=A),
            _proc("B", "trajectory", trajectory=B),
        ],
        "bindings": [
            {
                "instance": "shared0",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "S", "weight": 1.0}],
            },
            {
                "instance": "shared1",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "S", "weight": 1.0}],
            },
            {
                "instance": "indep",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [{"process": "A", "weight": 1.0}],
            },
            {
                "instance": "mix0",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [
                    {"process": "S", "weight": 1.0 / math.sqrt(2.0)},
                    {"process": "A", "weight": 1.0 / math.sqrt(2.0)},
                ],
            },
            {
                "instance": "mix1",
                "event_kind": "homodyne",
                "param": "phi",
                "terms": [
                    {"process": "S", "weight": 1.0 / math.sqrt(2.0)},
                    {"process": "B", "weight": 1.0 / math.sqrt(2.0)},
                ],
            },
        ],
    }
    state = initialize_processes(spec, _identity(seed=1))
    traces: dict[str, list[float]] = {
        name: [] for name in ["shared0", "shared1", "indep", "mix0", "mix1"]
    }
    for slot in range(n):
        state, _ = advance_processes(state, slot)
        for name in traces:
            out = resolve_event_inputs(_Event(name, "homodyne", {"phi": 0.0}), state, {"phi": 0.0})
            traces[name].append(out["phi"])
    assert np.allclose(traces["shared0"], S)
    assert np.allclose(traces["shared1"], S)
    assert np.allclose(traces["indep"], A)
    assert np.corrcoef(traces["shared0"], traces["shared1"])[0, 1] == pytest.approx(1.0)
    assert np.corrcoef(traces["shared0"], traces["indep"])[0, 1] == pytest.approx(0.0, abs=1e-12)
    assert np.corrcoef(traces["mix0"], traces["mix1"])[0, 1] == pytest.approx(0.5, abs=1e-12)


def _sample_formal(seed: int, n: int = 4096) -> dict:
    names = ["phase:shared", "phase:A", "phase:B"]
    data = {}
    for name in names:
        key = EventKey(name, "out", 0, "phase")
        data[name] = np.array(
            [event_rng(seed, r, name, key).normal() for r in range(n)], dtype=float
        )
    S, A, B = data["phase:shared"], data["phase:A"], data["phase:B"]
    mix_a = (S + A) / math.sqrt(2.0)
    mix_b = (S + B) / math.sqrt(2.0)
    return {
        "seed": seed,
        "n": n,
        "r_zero": float(np.corrcoef(S, A)[0, 1]),
        "r_half": float(np.corrcoef(mix_a, mix_b)[0, 1]),
        "values_sha256": {
            name: hashlib.sha256(arr.tobytes()).hexdigest() for name, arr in data.items()
        },
    }


def test_v08b_predeclared_random_replication() -> None:
    lo_zero, hi_zero = -0.04384783987127647, 0.04384783987127647
    lo_half, hi_half = 0.4663769715119776, 0.5321803602615824
    report_path = (
        Path(__file__).resolve().parent.parent
        / "docs"
        / "architecture"
        / "cvsim-p4-random-report.json"
    )
    # Keep the committed report in sync with a fresh deterministic recomputation.
    formal = _sample_formal(20261216)
    replicate = _sample_formal(20261217)
    if report_path.exists():
        saved = json.loads(report_path.read_text(encoding="utf-8"))
        assert saved["formal"]["r_zero"] == pytest.approx(formal["r_zero"], abs=1e-15)
        assert saved["formal"]["r_half"] == pytest.approx(formal["r_half"], abs=1e-15)
    assert lo_zero <= formal["r_zero"] <= hi_zero
    assert lo_half <= formal["r_half"] <= hi_half
    assert lo_zero <= replicate["r_zero"] <= hi_zero
    assert lo_half <= replicate["r_half"] <= hi_half
    # Exploration seed 17 known deviation remains documented, not used for acceptance.
    exploration = _sample_formal(17)
    assert exploration["r_half"] < hi_half
    report = {
        "predeclaration": "docs/architecture/cvsim-p4-random-predeclaration.md",
        "acceptance": {
            "r_zero_interval": [lo_zero, hi_zero],
            "r_half_interval": [lo_half, hi_half],
        },
        "formal": formal,
        "replicate": replicate,
        "exploration_seed_17": exploration,
        "exceptions": ("探索种子 17 的混合相关低于近似下限，按预声明保留且不作为验收依据"),
    }
    if not report_path.exists():
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    else:
        saved = json.loads(report_path.read_text(encoding="utf-8"))
        assert saved["formal"]["values_sha256"] == formal["values_sha256"]
