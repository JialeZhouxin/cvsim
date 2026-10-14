"""Golden Lab-response regression (payload-unification ticket, R7a).

The captured responses in ``responses/`` are the pre-refactor (dual-regime)
payloads served by all three backends. After the ADR-0008 switch every
endpoint assembles LabResult → ``serialize`` — these tests assert the served
JSON matches the goldens, except the one declared additive
change (Q4: gaussian payloads gain ``backend: "gaussian"``).

Structure is locked exactly (same key set, same list lengths, same value
*types*, same strings); **floats use a tolerance**, because the goldens were
captured on Windows (MKL/OpenBLAS) and CI runs ubuntu (OpenBLAS) — the two
BLAS/LAPACK backends differ in the last ULP. Measured on this suite
(2026-10-10): 1027 differing values, all within 1e-13 absolute, max relative
2.143e-14 (≙ ~100 ULP). ``RTOL``/``ATOL`` below leave ~4 orders of magnitude
of headroom over that, so a real wire-shape or formula regression (which
moves values by far more than 1 ULP) still fails loudly.

``ATOL`` is a floor for values that cancel to ~0: the Wigner tails legitimately
hold entries down to 2e-33, and a Linux/Windows pair can disagree on those in
the last bits. It is 12 orders below the smallest meaningful payload value
(9.3e-6), so it cannot mask drift in anything the UI reads.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

GOLDEN_DIR = Path(__file__).resolve().parent / "golden" / "responses"
sys.path.insert(0, str(GOLDEN_DIR.parent))

from capture_golden import (  # noqa: E402
    BOSONIC_RUN,
    BOSONIC_SAMPLE,
    BOSONIC_STEPS,
    FOCK_BATCH_COUNTS,
    FOCK_BATCH_HISTO,
    FOCK_RUN,
    FOCK_SAMPLE,
    GAUSSIAN_RUN,
    GAUSSIAN_SAMPLE,
)

from cvsim.lab.server import app  # noqa: E402

client = TestClient(app)

#: Cross-platform BLAS drift budget (see module docstring for the measurement).
RTOL = 1e-9
ATOL = 1e-12


def _golden(stem: str) -> dict[str, Any]:
    return json.loads((GOLDEN_DIR / f"{stem}.json").read_text(encoding="utf-8"))


def _mismatch(got: Any, want: Any, path: str) -> str | None:
    """First structural or numeric mismatch, or ``None`` if the two match.

    Recurses so a drift anywhere in a nested payload is reported with its path
    (``wigner/W/[3][17]``) instead of dumping two 2000-element lists.
    """
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return f"{path}: type {type(got).__name__} != dict"
        if set(got) != set(want):
            return f"{path}: key drift\n  got {sorted(got)}\n  want {sorted(want)}"
        for k in want:
            why = _mismatch(got[k], want[k], f"{path}/{k}")
            if why:
                return why
        return None
    if isinstance(want, list):
        if not isinstance(got, list):
            return f"{path}: type {type(got).__name__} != list"
        if len(got) != len(want):
            return f"{path}: length {len(got)} != {len(want)}"
        for i, (g, w) in enumerate(zip(got, want, strict=True)):
            why = _mismatch(g, w, f"{path}[{i}]")
            if why:
                return why
        return None
    if isinstance(want, bool) or want is None:
        return None if got == want else f"{path}: {got!r} != {want!r}"
    if isinstance(want, float):
        # bool is a subclass of int, not float, so no ordering trap here.
        if not isinstance(got, (int, float)) or isinstance(got, bool):
            return f"{path}: type {type(got).__name__} != float"
        if not math.isclose(got, want, rel_tol=RTOL, abs_tol=ATOL):
            return f"{path}: {got!r} != {want!r} (drift exceeds rtol={RTOL})"
        return None
    if isinstance(want, int):
        if not isinstance(got, int) or isinstance(got, bool):
            return f"{path}: type {type(got).__name__} != int"
        return None if got == want else f"{path}: {got!r} != {want!r}"
    return None if got == want else f"{path}: {got!r} != {want!r}"


def _assert_matches_golden(body: dict[str, Any], stem: str) -> None:
    """Structure exact, floats within the cross-platform BLAS budget."""
    why = _mismatch(body, _golden(stem), stem)
    assert why is None, f"{why}\n(run capture_golden.py to re-lock)"



def test_gaussian_run_golden():
    body = client.post("/run", json=GAUSSIAN_RUN).json()
    golden = _golden("gaussian_run")
    # Q4: the single declared additive change — gaussian self-identifies.
    assert "backend" not in golden
    assert body["backend"] == "gaussian"
    body_no_backend = {k: v for k, v in body.items() if k != "backend"}
    _assert_matches_golden(body_no_backend, "gaussian_run")


def test_gaussian_sample_golden():
    body = client.post("/sample", json=GAUSSIAN_SAMPLE).json()
    assert body["backend"] == "gaussian"  # Q4 additive
    body_no_backend = {k: v for k, v in body.items() if k != "backend"}
    _assert_matches_golden(body_no_backend, "gaussian_sample")


def test_fock_run_golden():
    _assert_matches_golden(client.post("/run", json=FOCK_RUN).json(), "fock_run")


def test_fock_sample_golden():
    _assert_matches_golden(client.post("/sample", json=FOCK_SAMPLE).json(), "fock_sample")


def test_fock_batch_histo_golden():
    _assert_matches_golden(
        client.post("/batch", json={**FOCK_BATCH_HISTO, "shots": 200}).json(), "fock_batch_histo"
    )


def test_fock_batch_counts_golden():
    _assert_matches_golden(
        client.post("/batch", json={**FOCK_BATCH_COUNTS, "shots": 50}).json(), "fock_batch_counts"
    )


def test_bosonic_run_golden():
    _assert_matches_golden(client.post("/run", json=BOSONIC_RUN).json(), "bosonic_run")


def test_bosonic_run_steps_golden():
    _assert_matches_golden(client.post("/run", json=BOSONIC_STEPS).json(), "bosonic_run_steps")


def test_bosonic_sample_golden():
    _assert_matches_golden(client.post("/sample", json=BOSONIC_SAMPLE).json(), "bosonic_sample")


def test_golden_regen_guard():
    """The capture script must stay in sync with the goldens on disk
    (re-capturing into a dirty tree would silently re-lock drifted bytes)."""
    assert GOLDEN_DIR.is_dir() and len(list(GOLDEN_DIR.glob("*.json"))) == 9
    assert (GOLDEN_DIR.parent / "capture_golden.py").is_file()


def test_mismatch_comparator_calibration():
    """Red-check for the comparator itself: it must tolerate the measured
    cross-platform BLAS drift (2.1e-14) and still go red on a real regression.

    Without this, an over-wide ATOL would silently turn every golden test
    green — the exact failure mode this file was changed to avoid.
    """
    golden = _golden("gaussian_run")
    assert _mismatch(golden, golden, "self") is None

    def bump(o: Any, factor: float) -> Any:
        if isinstance(o, dict):
            return {k: bump(v, factor) for k, v in o.items()}
        if isinstance(o, list):
            return [bump(v, factor) for v in o]
        if isinstance(o, float) and o != 0.0:
            return o * (1.0 + factor)
        return o

    # The drift actually observed Linux-vs-Windows: must stay green.
    assert _mismatch(bump(golden, 2.2e-14), golden, "drift") is None
    # A formula regression moves values far more than one ULP: must go red.
    assert _mismatch(bump(golden, 1e-6), golden, "regression") is not None
    # Structure is never tolerated.
    extra = dict(golden, unexpected=True)
    assert _mismatch(extra, golden, "extra") is not None
    missing = {k: v for k, v in golden.items() if k != "meters"}
    assert _mismatch(missing, golden, "missing") is not None

