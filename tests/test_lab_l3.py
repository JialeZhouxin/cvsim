"""L3: Save/Load + Measure once — /sample, homodyne phi, conditioning chain,
singular conditional-state handling (A5/A6)."""

from __future__ import annotations

import numpy as np
import pytest
from conftest import gaussian_rbar, gaussian_V, wigner_result

from cvsim.lab import load_circuit, run_circuit, sample_circuit

TMSV = {"id": "s", "op": "two_mode_squeeze", "params": {"r": 0.6}, "modes": [0, 1]}


def _homodyne(phi=0.0, *, name="h", mode=0):
    params = {"phi": phi, "name": name}
    return {"id": name, "op": "measure_homodyne", "params": params, "modes": [mode]}


def _heterodyne(*, name="h", mode=0):
    return {"id": name, "op": "measure_heterodyne", "params": {"name": name}, "modes": [mode]}


def _circuit(ops, *, nmode=2, seed=7, wigner_mode=0):
    return {
        "schema": "circuit_v1",
        "seed": seed,
        "nmode": nmode,
        "ops": ops,
        "view": {"wigner_mode": wigner_mode, "lim": 4.0, "n": 32},
        "ui": {},
    }


# --- S1a: homodyne phi ------------------------------------------------------


def test_load_homodyne_phi_default_zero():
    data = _circuit([TMSV, _homodyne()])
    res = run_circuit(load_circuit(data))
    assert len(res.measured) == 1
    entry = res.measured[0]
    assert entry["op"] == "measure_homodyne"
    assert entry["phi"] == 0.0
    assert isinstance(entry["outcome"], float)


def test_load_homodyne_phi_kept():
    data = _circuit([TMSV, _homodyne(1.5)])
    res = run_circuit(load_circuit(data))
    assert res.measured[0]["phi"] == 1.5


# --- S1b: sample_circuit core ------------------------------------------------


def test_sample_heterodyne_removes_mode():
    data = _circuit([TMSV, _heterodyne()])
    res = sample_circuit(load_circuit(data), np.random.default_rng(7))
    assert len(res.measured) == 1
    entry = res.measured[0]
    assert entry["op"] == "measure_heterodyne"
    assert isinstance(entry["outcome"], list) and len(entry["outcome"]) == 2
    assert res.nmode == 1


def test_sample_homodyne_removes_mode():
    """v1 semantics (design §0): homodyne removes the measured mode."""
    data = _circuit([TMSV, _homodyne()])
    res = sample_circuit(load_circuit(data), np.random.default_rng(7))
    assert res.nmode == 1
    entry = res.measured[0]
    assert entry["op"] == "measure_homodyne"
    assert isinstance(entry["outcome"], float)


def test_sample_same_seed_reproducible():
    data = _circuit([TMSV, _heterodyne()])
    c = load_circuit(data)
    r1 = sample_circuit(c, np.random.default_rng(42))
    r2 = sample_circuit(c, np.random.default_rng(42))
    assert r1.measured == r2.measured
    np.testing.assert_allclose(gaussian_rbar(r1), gaussian_rbar(r2), atol=0.0)
    np.testing.assert_allclose(gaussian_V(r1), gaussian_V(r2), atol=0.0)


def test_sample_multi_measurement_chain():
    """homodyne(mode0) → heterodyne(mode1): ordered conditioning chain; each
    measurement removes its mode (v1 semantics) → all modes gone."""
    data = _circuit(
        [
            TMSV,
            _homodyne(name="a", mode=0),
            {"id": "b", "op": "measure_heterodyne", "params": {"name": "b"}, "modes": [1]},
        ]
    )
    res = sample_circuit(load_circuit(data), np.random.default_rng(7))
    assert [m["op"] for m in res.measured] == ["measure_homodyne", "measure_heterodyne"]
    assert isinstance(res.measured[0]["outcome"], float)
    assert isinstance(res.measured[1]["outcome"], list)
    assert res.nmode == 0  # both measured modes removed
    assert wigner_result(res) is None  # no mode left to view — honest empty result


def test_run_no_rng_deterministic():
    """/run stays pure: no RNG anywhere; /sample does not perturb it."""
    data = _circuit([TMSV, {"id": "l", "op": "loss", "params": {"T": 0.8}, "modes": [0]}])
    c = load_circuit(data)
    a = run_circuit(c)
    b = run_circuit(c)
    np.testing.assert_allclose(gaussian_V(a), gaussian_V(b), atol=0.0)
    assert a.measured == b.measured
    sample_circuit(c, np.random.default_rng(1))  # must not affect run
    c2 = run_circuit(c)
    np.testing.assert_allclose(gaussian_V(c2), gaussian_V(b), atol=0.0)


# --- S1d: singular conditional-state view -----------------------------------


def test_sample_homodyne_removed_mode_not_viewable():
    """v1: homodyne removes the measured mode — no singular state remains.
    The remaining mode is regular and viewable; the measured mode is gone."""
    data = _circuit(
        [TMSV, _homodyne()],
        wigner_mode=0,
    )
    res = sample_circuit(load_circuit(data), np.random.default_rng(7))
    assert res.nmode == 1
    assert wigner_result(res) is not None  # remaining mode is regular
    assert res.meters["singular"] is False
    assert res.meters["purity"] is not None
    assert isinstance(res.meters["mean_photon"], float)


def test_sample_homodyne_other_mode_wigner_ok():
    """Unmeasured mode stays positive definite → normal Wigner grid."""
    data = _circuit(
        [TMSV, _homodyne()],
        wigner_mode=0,
    )
    res = sample_circuit(load_circuit(data), np.random.default_rng(7))
    assert wigner_result(res) is not None
    assert wigner_result(res)[2].shape == (32, 32)
    assert res.meters["singular"] is False


def test_sample_heterodyne_view_mode_valid():
    data = _circuit([TMSV, _heterodyne()])
    res = sample_circuit(load_circuit(data), np.random.default_rng(7))
    assert res.nmode == 1
    assert wigner_result(res) is not None
    assert wigner_result(res)[2].shape == (32, 32)


def test_sample_heterodyne_conditioned_removes_mode_and_keeps_meters():
    """After heterodyne the conditioned state is regular: purity/meters fine."""
    data = _circuit([TMSV, _heterodyne()])
    res = sample_circuit(load_circuit(data), np.random.default_rng(7))
    assert res.meters["singular"] is False
    assert res.meters["purity"] is not None


def test_sample_homodyne_phi_controls_variance():
    """PRD §4 #6: squeezed vacuum, homodyne along x vs p — empirical
    outcome variance follows the analytic ½e^{∓2r} (squeeze phi=0:
    V_xx=½e⁻²ʳ, V_pp=½e²ʳ). Sampling must actually use phi.
    (Single-mode homodyne circuit ends with 0 modes — honest empty result.)"""
    from cvsim.gaussian import GaussianState, homodyne_var, squeeze

    r = 0.6
    st = squeeze(GaussianState.vacuum(1), r, 0, 0.0)
    vx_analytic = homodyne_var(st, 0, 0.0)
    vp_analytic = homodyne_var(st, 0, np.pi / 2)
    assert abs(vp_analytic - 0.5 * np.exp(2 * r)) < 1e-12
    assert vp_analytic > vx_analytic

    def shots(phi, n=4000):
        circuit = load_circuit(
            _circuit(
                [
                    {"id": "sq", "op": "squeeze", "params": {"r": r, "phi": 0.0}, "modes": [0]},
                    _homodyne(phi, name="h", mode=0),
                ],
                nmode=1,
            )
        )
        out = []
        for k in range(n):
            res = sample_circuit(circuit, np.random.default_rng(k))
            out.append(res.measured[0]["outcome"])
        return np.array(out)

    vx = shots(0.0).var()
    vp = shots(np.pi / 2).var()
    assert abs(vx - vx_analytic) < 0.1 * vx_analytic
    assert abs(vp - vp_analytic) < 0.1 * vp_analytic
    assert vp > vx


# --- P0/V08a T3: the Lab must resolve a $ref measurement angle --------------
#
# Architecture §2.4 "自适应零差": the Lab callback read only fixed params, so an
# adaptive ``phi`` fell back to 0 and the second readout diverged from the core.

#: The exact request from the P0 plan (T3). Kept byte-for-byte: it is the
#: published reproduction case (non-zero displacement on the reference mode).
ADAPTIVE_PHI = {
    "schema": "circuit_v1",
    "nmode": 2,
    "seed": 0,
    "ops": [
        {"op": "displace", "modes": [1], "params": {"alpha": [0, 1]}},
        {"op": "measure_homodyne", "modes": [0], "params": {"phi": 0, "name": "first"}},
        {
            "op": "measure_homodyne",
            "modes": [1],
            "params": {"phi": {"$ref": "first", "gain": 2}, "name": "second"},
        },
    ],
    "view": {"wigner_mode": 0, "lim": 4.0, "n": 32},
}

#: P0 plan T3 reference values (same seed on both entry points).
PLAN_FIRST_READOUT = 0.0889046919352223
PLAN_SECOND_PHI = 0.1778093838704446
PLAN_SECOND_READOUT = 0.15672525427103945


def _core_run(payload, seed=0):
    """Run the Gaussian core entry point with a fresh generator (same seed)."""
    from cvsim.gaussian import GaussianCircuit

    state, results = GaussianCircuit.from_ir(payload).run(
        rng=np.random.default_rng(seed)
    )
    return state, results


def test_adaptive_phi_sample_matches_core():
    """Same seed ⇒ Lab ``/sample`` and the core agree on readout, angle, readout."""
    _st_core, core = _core_run(ADAPTIVE_PHI, seed=0)
    lab = sample_circuit(load_circuit(ADAPTIVE_PHI), np.random.default_rng(0))

    assert core["first"] == PLAN_FIRST_READOUT  # published reproduction value
    assert lab.measured[0]["outcome"] == core["first"]
    # The second angle is the first readout times the gain — not 0.
    assert lab.measured[1]["phi"] == pytest.approx(2 * core["first"], abs=0.0)
    assert lab.measured[1]["phi"] == pytest.approx(PLAN_SECOND_PHI, abs=1e-15)
    assert lab.measured[1]["outcome"] == core["second"]
    assert lab.measured[1]["outcome"] == pytest.approx(PLAN_SECOND_READOUT, abs=1e-15)
    # Logical mode numbers in execution order.
    assert [m["mode"] for m in lab.measured] == [0, 1]


def test_adaptive_phi_run_uses_nonzero_mean():
    """``/run`` (mean path): angle = 2 × readout, mean = √2·sin(2), seed-blind."""
    payload = {
        "schema": "circuit_v1",
        "nmode": 2,
        "ops": [
            {"op": "displace", "modes": [0], "params": {"alpha": float(1 / np.sqrt(2))}},
            {"op": "displace", "modes": [1], "params": {"alpha": [0, 1]}},
            {"op": "measure_homodyne", "modes": [0], "params": {"phi": 0, "name": "first"}},
            {
                "op": "measure_homodyne",
                "modes": [1],
                "params": {"phi": {"$ref": "first", "gain": 2}, "name": "second"},
            },
        ],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 32},
    }
    res = run_circuit(load_circuit(payload))
    assert res.measured[0]["outcome"] == pytest.approx(1.0, abs=1e-15)
    assert res.measured[1]["phi"] == pytest.approx(2.0, abs=1e-15)
    assert res.measured[1]["outcome"] == pytest.approx(np.sqrt(2) * np.sin(2.0), abs=1e-12)
    # The mean path must not depend on the seed.
    for seed in (0, 1, 99):
        same = run_circuit(load_circuit({**payload, "seed": seed}))
        assert same.measured == res.measured


def test_adaptive_phi_zero_first_readout_is_legal():
    """A first readout of exactly 0 gives angle 0 — a legal value, not an error."""
    payload = {
        "schema": "circuit_v1",
        "nmode": 2,
        "ops": [
            {"op": "measure_homodyne", "modes": [0], "params": {"phi": 0, "name": "first"}},
            {
                "op": "measure_homodyne",
                "modes": [1],
                "params": {"phi": {"$ref": "first", "gain": 2}, "name": "second"},
            },
        ],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
    }
    res = run_circuit(load_circuit(payload))
    assert res.measured[0]["outcome"] == 0.0
    assert res.measured[1]["phi"] == 0.0
    assert res.measured[1]["outcome"] == 0.0


def test_adaptive_phi_conditions_the_remaining_mode():
    """The resolved angle must drive conditioning, not just the ``phi`` echo.

    Mode 2 is entangled with mode 1 (TMSV), so the second measurement's angle
    changes the surviving mode's mean and covariance. Comparing against the core
    with the same seed and same effective angle rules out a display-only fix.
    """
    payload = {
        "schema": "circuit_v1",
        "nmode": 3,
        "ops": [
            {"op": "displace", "modes": [0], "params": {"alpha": [0.4, -0.3]}},
            {"op": "two_mode_squeeze", "modes": [1, 2], "params": {"r": 0.6}},
            {"op": "beamsplitter", "modes": [0, 1], "params": {"theta": 0.3, "phi": 0.2}},
            {"op": "measure_homodyne", "modes": [0], "params": {"phi": 0.1, "name": "first"}},
            {
                "op": "measure_homodyne",
                "modes": [1],
                "params": {"phi": {"$ref": "first", "gain": 1.5}, "name": "second"},
            },
        ],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
    }
    st_core, core = _core_run(payload, seed=3)
    lab = sample_circuit(load_circuit(payload), np.random.default_rng(3))
    assert lab.measured[1]["phi"] == pytest.approx(core["first"] * 1.5, abs=0.0)
    assert lab.measured[1]["outcome"] == core["second"]
    assert st_core.nmode == 1 and lab.nmode == 1
    np.testing.assert_allclose(gaussian_rbar(lab), st_core.rbar, atol=1e-14, rtol=0)
    np.testing.assert_allclose(gaussian_V(lab), st_core.V, atol=1e-14, rtol=0)


def test_adaptive_phi_after_mz_matches_core():
    """A ``mz`` before two adaptive break points: node mapping and angle together."""
    payload = {
        "schema": "circuit_v1",
        "nmode": 2,
        "ops": [
            {"op": "displace", "modes": [1], "params": {"alpha": [0.2, 0.9]}},
            {"op": "mz", "modes": [0, 1], "params": {"theta": 0.4, "phi": 0.3}},
            {"op": "measure_homodyne", "modes": [0], "params": {"phi": 0.0, "name": "first"}},
            {
                "op": "measure_homodyne",
                "modes": [1],
                "params": {"phi": {"$ref": "first", "gain": 2.0}, "name": "second"},
            },
        ],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
    }
    _st_core, core = _core_run(payload, seed=8)
    lab = sample_circuit(load_circuit(payload), np.random.default_rng(8))
    assert [m["op"] for m in lab.measured] == ["measure_homodyne", "measure_homodyne"]
    assert lab.measured[0]["outcome"] == core["first"]
    assert lab.measured[1]["phi"] == pytest.approx(2.0 * core["first"], abs=0.0)
    assert lab.measured[1]["outcome"] == core["second"]
    assert lab.nmode == 0


 # --- feedforward ParamRef resolution against the *native* outcome ----------


def test_heterodyne_ref_feedforward_scales_the_complex_outcome():
    """Complex heterodyne outcome must reach a ParamRef as a complex number.

    Regression: ``on_break`` recorded the JSON-shaped ``[re, im]`` entry into
    the core ``run_results`` dict, so ``run_op``'s ``complex(results[src] *
    gain)`` died on a list — TypeError → HTTP 500 on an otherwise legal
    payload. The runner now converts back to ``complex`` for that channel.
    """
    data = _circuit([
        {"id": "s", "op": "squeeze", "params": {"r": 1.2, "phi": 0.0}, "modes": [1]},
        _heterodyne(name="h", mode=1),
        {"id": "d", "op": "displace", "modes": [0],
         "params": {"alpha": {"$ref": "h", "gain": 1.0}}},
    ])
    res = sample_circuit(load_circuit(data), np.random.default_rng(11))
    outcome = res.measured[0]["outcome"]
    assert isinstance(outcome, list) and len(outcome) == 2  # JSON shape, unchanged
    beta = complex(outcome[0], outcome[1])
    assert beta != 0.0  # the squeezed mode gives a nonzero beta
    # alpha = beta, and displace shifts rbar by sqrt(2) * alpha on the xxpp view.
    rbar = gaussian_rbar(res)
    np.testing.assert_allclose(rbar[0], beta.real * np.sqrt(2), atol=1e-12)
    np.testing.assert_allclose(rbar[1], beta.imag * np.sqrt(2), atol=1e-12)
