"""F-LAB-API + F-LAB-WIGNER: FastAPI /run, /health, A4 + A8 guards."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from cvsim.gaussian import GaussianState
from cvsim.lab.server import app
from cvsim.wigner import wigner_grid

client = TestClient(app)

MAIN_SCENE = {
    "schema": "circuit_v1",
    "seed": 0,
    "nmode": 2,
    "ops": [
        {"id": "s0", "op": "two_mode_squeeze", "modes": [0, 1], "params": {"r": 0.6}},
        {"id": "l0", "op": "loss", "modes": [0], "params": {"T": 0.8}},
        {"id": "l1", "op": "loss", "modes": [1], "params": {"T": 0.8}},
        {"id": "bs", "op": "beamsplitter", "modes": [0, 1], "params": {"theta": np.pi / 4}},
    ],
    "view": {"wigner_mode": 0, "lim": 5.0, "n": 64},
    "ui": {},
}


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["schema"] == "circuit_v1"


def test_run_main_scene():
    r = client.post("/run", json=MAIN_SCENE)
    assert r.status_code == 200
    body = r.json()
    assert body["nmode"] == 2
    assert len(body["V"]) == 4
    w = body["wigner"]
    assert len(w["x"]) == 64 and len(w["p"]) == 64 and len(w["W"]) == 64
    expected_meters = {"purity", "mean_photon", "mean_photon_per_mode", "log_negativity"}
    assert set(body["meters"]) >= expected_meters
    assert body["measured"] == []


def test_run_422_op_not_whitelisted():
    # 09-21-lab-gaussian-unhide-ops: `cz` is now whitelisted for gaussian, so
    # the counterexample is `measure_threshold` (still hidden: the gaussian
    # runner rejects it, gaussian_backend Q6=C).
    data = {
        "schema": "circuit_v1",
        "nmode": 2,
        "ops": [{"id": "x", "op": "measure_threshold", "modes": [0], "params": {"name": "t"}}],
    }
    r = client.post("/run", json=data)
    assert r.status_code == 422
    assert "not in Lab whitelist" in r.json()["detail"]


def test_run_200_unlocked_gaussian_ops():
    """09-21-lab-gaussian-unhide-ops: the five newly-unlocked gaussian ops must
    run. Guards that stay are asserted separately (they are correct physics,
    not regressions) — see test_run_422_* below."""
    view = {"wigner_mode": 0, "lim": 4.0, "n": 32}
    cases = [
        ("phase_noise", 2, [{"op": "phase_noise", "modes": [0], "params": {"sigma": 0.3}}]),
        ("cz", 2, [{"op": "cz", "modes": [0, 1], "params": {"weight": 1.0}}]),
        ("cx", 2, [{"op": "cx", "modes": [0, 1], "params": {"weight": 1.0}}]),
        (
            "interferometer m=2",
            2,
            [
                {"op": "interferometer", "modes": [0, 1], "params": {"U": [[0, 1], [1, 0]]}},
            ],
        ),
        (
            "interferometer m=3",
            3,
            [
                {
                    "op": "interferometer",
                    "modes": [0, 1, 2],
                    "params": {"U": [[1, 0, 0], [0, 1, 0], [0, 0, 1]]},
                },
            ],
        ),
        (
            "gaussian_channel",
            1,
            [
                {
                    "op": "gaussian_channel",
                    "modes": [],
                    "params": {"X": [[1, 0], [0, 1]], "Y": [[0, 0], [0, 0]], "d": [0.5, 0.0]},
                },
            ],
        ),
    ]
    for name, nmode, ops in cases:
        r = client.post(
            "/run",
            json={
                "schema": "circuit_v1",
                "nmode": nmode,
                "ops": ops,
                "view": view,
            },
        )
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:200]}"


def test_run_422_gaussian_channel_d_is_required():
    """gaussian core gives `d` no default → a hand-written payload omitting it
    must 422 with a diagnosable message (not silently default to 0)."""
    r = client.post(
        "/run",
        json={
            "schema": "circuit_v1",
            "nmode": 1,
            "view": {"wigner_mode": 0, "lim": 4.0, "n": 32},
            "ops": [
                {
                    "op": "gaussian_channel",
                    "modes": [],
                    "params": {"X": [[1, 0], [0, 1]], "Y": [[0, 0], [0, 0]]},
                }
            ],
        },
    )
    assert r.status_code == 422
    assert "d" in r.json()["detail"]


def test_run_422_bad_view():
    data = dict(MAIN_SCENE, view={"wigner_mode": 2, "lim": 5.0, "n": 64})
    r = client.post("/run", json=data)
    assert r.status_code == 422
    assert "wigner_mode" in r.json()["detail"]


def test_run_422_library_guard_value_error():
    """Library-side guards (loss T out of range) must map to 422, not 500."""
    data = {
        "schema": "circuit_v1",
        "nmode": 1,
        "ops": [
            {"id": "l", "op": "loss", "modes": [0], "params": {"T": 1.5}},
        ],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 32},
    }
    r = client.post("/run", json=data)
    assert r.status_code == 422


def test_wigner_vacuum_matches_direct():  # A4: Wigner(vacuum) == direct wigner_grid
    data = {
        "schema": "circuit_v1",
        "nmode": 1,
        "ops": [],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 48},
    }
    r = client.post("/run", json=data)
    assert r.status_code == 200
    body = r.json()
    _, _, W_direct = wigner_grid(GaussianState.vacuum(1), lim=4.0, n=48)
    np.testing.assert_allclose(np.asarray(body["wigner"]["W"]), W_direct, atol=1e-10)


def test_run_heterodyne_removes_mode_and_remaps_view():
    data = {
        "schema": "circuit_v1",
        "nmode": 2,
        "ops": [
            {"id": "s", "op": "two_mode_squeeze", "modes": [0, 1], "params": {"r": 0.6}},
            {"id": "h", "op": "measure_heterodyne", "modes": [0], "params": {"name": "h"}},
        ],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 32},
    }
    r = client.post("/run", json=data)
    assert r.status_code == 200
    body = r.json()
    assert body["nmode"] == 1
    assert len(body["V"]) == 2
    assert body["measured"][0]["op"] == "measure_heterodyne"


def test_sample_endpoint_reproduces_same_seed():
    body = dict(
        MAIN_SCENE,
        ops=[
            {"id": "s0", "op": "two_mode_squeeze", "modes": [0, 1], "params": {"r": 0.6}},
            {"id": "h", "op": "measure_heterodyne", "modes": [0], "params": {"name": "h"}},
        ],
        seed=7,
    )
    r1 = client.post("/sample", json=body)
    r2 = client.post("/sample", json=body)
    assert r1.status_code == 200 and r2.status_code == 200
    j1, j2 = r1.json(), r2.json()
    assert j1["measured"] == j2["measured"]
    assert j1["seed"] == 7
    assert j1["sampled"] is True
    assert "sampled" not in client.post("/run", json=body).json()


def test_sample_endpoint_homodyne_removes_mode_wigner_ok():
    """v1 semantics: homodyne removes the measured mode — remaining mode is
    regular, Wigner viewable (no singular state remains)."""
    body = dict(
        MAIN_SCENE,
        ops=[
            {"id": "s0", "op": "two_mode_squeeze", "modes": [0, 1], "params": {"r": 0.6}},
            {"id": "h", "op": "measure_homodyne", "modes": [0], "params": {"name": "h"}},
        ],
        seed=3,
        view={"wigner_mode": 0, "lim": 4.0, "n": 32},
    )
    r = client.post("/sample", json=body)
    assert r.status_code == 200
    j = r.json()
    assert j["nmode"] == 1
    assert j["wigner"] is not None
    assert j["meters"]["singular"] is False
    assert j["meters"]["purity"] is not None


def test_sample_endpoint_422_bad_seed():
    body = dict(MAIN_SCENE, seed="x")
    r = client.post("/sample", json=body)
    assert r.status_code == 422
    assert "seed" in r.json()["detail"]


def test_sample_endpoint_422_bad_circuit():
    body = {
        "schema": "circuit_v0",
        "nmode": 1,
        "ops": [{"id": "x", "op": "cz", "modes": [0], "params": {}}],
    }
    r = client.post("/sample", json=body)
    assert r.status_code == 422
    assert "circuit_v0" in r.json()["detail"]


# --- P0/V01a: retired + unknown field rejection on the real endpoints ---------

#: Illegal payloads, one per retired/unknown shape the Lab must refuse (P0 T1).
#: Each entry: (case id, payload, token the 422 detail must name).
REJECTED_PAYLOADS = [
    (
        "retired_v0",
        {"schema": "circuit_v0", "nmode": 1, "nodes": [{"id": "x", "op": "cz", "params": {}}]},
        "circuit_v0",
    ),
    (
        "top_level_edges",
        {**MAIN_SCENE, "edges": []},
        "edges",
    ),
    (
        "mode_out_of_range",
        {
            "schema": "circuit_v1",
            "nmode": 2,
            "ops": [{"id": "g", "op": "squeeze", "modes": [2], "params": {"r": 0.5}}],
            "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
        },
        "out of range",
    ),
    (
        "mode_already_removed",
        {
            "schema": "circuit_v1",
            "nmode": 2,
            "ops": [
                {"id": "h", "op": "measure_homodyne", "modes": [0], "params": {"name": "h"}},
                {"id": "g", "op": "squeeze", "modes": [0], "params": {"r": 0.5}},
            ],
            "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
        },
        "already measured",
    ),
]


@pytest.mark.parametrize("endpoint", ["/run", "/sample"])
@pytest.mark.parametrize(
    ("case", "payload", "token"),
    REJECTED_PAYLOADS,
    ids=[c[0] for c in REJECTED_PAYLOADS],
)
def test_p0_rejects_retired_or_unknown_fields(endpoint, case, payload, token):
    """Retired/unknown field shapes must 422 on both endpoints, naming the cause.

    P0 V01a contract: circuit_v0 (ADR-0011 retired), a top-level ``edges`` array
    (topology is *not* a layout field), and mode references that do not name a
    live mode. No successful result body may come back — a 200 here would be
    the silent-acceptance failure mode the architecture §2.3 D2 registers.
    """
    r = client.post(endpoint, json=payload)
    assert r.status_code == 422, f"{case}: {r.status_code} {r.text[:300]}"
    detail = r.json()["detail"]
    assert token in detail, f"{case}: detail {detail!r} does not name {token!r}"
    # No result payload leaked alongside the rejection.
    body = r.json()
    assert "V" not in body and "nmode" not in body and "meters" not in body


def test_p0_legal_ui_extension_still_accepted_unchanged():
    """A legal ``ui`` extension must not change the served physics (T1 #2)."""
    base = client.post("/run", json=MAIN_SCENE)
    assert base.status_code == 200
    with_ui = client.post(
        "/run",
        json={**MAIN_SCENE, "ui": {"staff": {"s0": 3, "bs": 5}, "position": "ignored"}},
    )
    assert with_ui.status_code == 200
    assert with_ui.json() == base.json()


# --- P0/V01a: measurement order, logical mode numbers, surviving dimensions ---


def test_p0_measurement_order_and_original_logical_modes():
    """``measured`` keeps *IR* logical mode numbers, in execution order.

    Measuring mode 2 then mode 0 on a 3-mode circuit removes modes, so physical
    coordinates shift between the two break points. The Lab must report the
    original logical index (2, then 0) — not the shifted physical one — and the
    surviving state must be the untouched mode 1 (2×2 covariance).
    """
    data = {
        "schema": "circuit_v1",
        "seed": 5,
        "nmode": 3,
        "ops": [
            {"id": "s0", "op": "squeeze", "modes": [0], "params": {"r": 0.4, "phi": 0.0}},
            {"id": "s1", "op": "squeeze", "modes": [1], "params": {"r": 0.3, "phi": 0.0}},
            {"id": "s2", "op": "squeeze", "modes": [2], "params": {"r": 0.2, "phi": 0.0}},
            {"id": "m2", "op": "measure_homodyne", "modes": [2], "params": {"name": "m2"}},
            {"id": "m0", "op": "measure_heterodyne", "modes": [0], "params": {"name": "m0"}},
        ],
        "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
    }
    for endpoint in ("/run", "/sample"):
        body = client.post(endpoint, json=data).json()
        assert [m["op"] for m in body["measured"]] == [
            "measure_homodyne",
            "measure_heterodyne",
        ], endpoint
        assert [m["mode"] for m in body["measured"]] == [2, 0], endpoint
        assert body["nmode"] == 1, endpoint
        assert len(body["V"]) == 2 and len(body["V"][0]) == 2, endpoint
        # The survivor is logical mode 1: still squeezed (V_xx = e^-2r / 2).
        assert abs(body["V"][0][0] - 0.5 * np.exp(-0.6)) < 1e-12, endpoint


def test_p0_repeated_seed_reproduces_every_measured_field():
    """Same seed + same payload ⇒ byte-identical ``measured`` (T1 #3)."""
    data = dict(
        MAIN_SCENE,
        seed=11,
        ops=[
            {"id": "s0", "op": "two_mode_squeeze", "modes": [0, 1], "params": {"r": 0.6}},
            {
                "id": "m1",
                "op": "measure_homodyne",
                "modes": [1],
                "params": {"phi": 0.3, "name": "a"},
            },
            {"id": "m0", "op": "measure_heterodyne", "modes": [0], "params": {"name": "b"}},
        ],
    )
    first = client.post("/sample", json=data)
    second = client.post("/sample", json=data)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["measured"] == second.json()["measured"]
    assert first.json()["V"] == second.json()["V"]
    assert first.json()["seed"] == 11
    # A different seed must move the sampled outcomes (not a frozen constant).
    other = client.post("/sample", json={**data, "seed": 12})
    assert other.json()["measured"] != first.json()["measured"]


# --- P0/V08a T3: adaptive measurement references must be validated -----------

#: (case id, payload, token the 422 detail must name). Each is a *legal*
#: ``circuit_v1`` document whose measurement angle cannot be resolved.
INVALID_HOMODYNE_REFS = [
    (
        "undefined_source",
        {
            "schema": "circuit_v1",
            "nmode": 2,
            "ops": [
                {"op": "displace", "modes": [1], "params": {"alpha": [0, 1]}},
                {"op": "measure_homodyne", "modes": [0], "params": {"phi": 0, "name": "first"}},
                {
                    "op": "measure_homodyne",
                    "modes": [1],
                    "params": {"phi": {"$ref": "nope", "gain": 2}, "name": "second"},
                },
            ],
            "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
        },
        "has not been measured yet",
    ),
    (
        "forward_reference",
        {
            "schema": "circuit_v1",
            "nmode": 2,
            "ops": [
                {"op": "displace", "modes": [1], "params": {"alpha": [0, 1]}},
                {
                    "op": "measure_homodyne",
                    "modes": [0],
                    "params": {"phi": {"$ref": "later", "gain": 1}, "name": "early"},
                },
                {"op": "measure_homodyne", "modes": [1], "params": {"name": "later"}},
            ],
            "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
        },
        "has not been measured yet",
    ),
    (
        "complex_angle",
        {
            "schema": "circuit_v1",
            "nmode": 2,
            "ops": [
                {"op": "displace", "modes": [1], "params": {"alpha": [0.4, 0.7]}},
                {"op": "measure_heterodyne", "modes": [1], "params": {"name": "beta"}},
                {
                    "op": "measure_homodyne",
                    "modes": [0],
                    "params": {"phi": {"$ref": "beta", "gain": 1.0}, "name": "h"},
                },
            ],
            "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
        },
        "must be real",
    ),
    (
        "unbound_symbolic_param",
        {
            "schema": "circuit_v1",
            "nmode": 1,
            "ops": [
                {"op": "measure_homodyne", "modes": [0], "params": {"phi": {"$param": "theta"},
                                                                    "name": "h"}},
            ],
            "view": {"wigner_mode": 0, "lim": 4.0, "n": 16},
        },
        "unbound symbolic parameter",
    ),
]


@pytest.mark.parametrize("endpoint", ["/run", "/sample"])
@pytest.mark.parametrize(
    ("case", "payload", "token"),
    INVALID_HOMODYNE_REFS,
    ids=[c[0] for c in INVALID_HOMODYNE_REFS],
)
def test_invalid_homodyne_reference_returns_422(endpoint, case, payload, token):
    """An unresolvable adaptive angle must 422 — never run with a default 0.

    Architecture §2.4 records the bug: an undefined ``$ref`` returned **HTTP
    200** with the angle silently replaced by 0, i.e. a physically wrong answer
    presented as success.
    """
    r = client.post(endpoint, json=payload)
    assert r.status_code == 422, f"{case}: {r.status_code} {r.text[:300]}"
    detail = r.json()["detail"]
    assert token in detail, f"{case}: detail {detail!r} does not name {token!r}"
    body = r.json()
    assert "measured" not in body and "V" not in body


def test_a8_no_private_or_other_rep_imports():
    """Vision §6.2 hard boundary: Lab only public rep imports.

    Fock public imports are legal since F7; Bosonic public imports are
    legal since B6 (same-shell third backend). Private imports stay banned.
    """
    root = Path(__file__).resolve().parents[1]
    banned = [
        "gaussian._",
        "fock._",
        "bosonic._",
    ]
    for rel in [
        "cvsim/lab/ir.py",
        "cvsim/lab/server.py",
        "cvsim/lab/__init__.py",
        "cvsim/lab/gaussian_backend.py",
    ]:
        src = (root / rel).read_text(encoding="utf-8")
        for b in banned:
            assert b not in src, f"{rel}: banned import pattern {b!r}"
