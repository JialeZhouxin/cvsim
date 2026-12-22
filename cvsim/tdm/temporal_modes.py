"""Orthogonalization of weighted temporal mode functions.

Given row-wise mode functions ``F`` (shape ``(k, n)``) and positive integration
weights ``w``, the Gram matrix is ``G = F diag(w) F†``.  Orthogonal modes are
obtained by a rank-revealing eigendecomposition of ``G`` so that linearly
dependent or duplicated windows collapse to their true rank instead of being
treated as independent quantum modes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.tdm.errors import TdmError

MODE_BASIS_VERSION = "temporal_basis_v1"
DEFAULT_RCOND = 1e-12
DEFAULT_MAX_CONDITION = 1e12

# Confirmed basis names shared by signal-graph wiring, project preview and
# reference propagation.  A container is a family, not a concrete mode.
BASIS_CONTAINERS = {"discrete_orthogonal": "discrete_orthogonal"}
MODE_FUNCTION_ALIASES = {
    "slot_rect": "slot_rect",
    "rectangular": "slot_rect",
    "fourier_mode": "fourier_mode",
}
CONTAINER_MEMBERS = {"discrete_orthogonal": {"slot_rect"}}
# No polarization token is treated as a wildcard: "matched" is the literal
# catalog default (unspecified on both sides), and "any"/"*" must be declared
# consistently like any other value.
POLARIZATION_WILDCARDS: frozenset[str] = frozenset()
# The LO source port marks shared phase provenance while mixer ports declare
# the generic optical input reference plane; both refer to the same plane.
PHASE_REFERENCE_ALIASES = {"shared_lo": "optical_input"}


def canonical_mode_identity(value: Any) -> tuple[str, str]:
    raw = str(value or "").strip()
    if not raw:
        return "missing", ""
    key = raw.lower()
    if key in BASIS_CONTAINERS:
        return "container", BASIS_CONTAINERS[key]
    if key in MODE_FUNCTION_ALIASES:
        return "mode", MODE_FUNCTION_ALIASES[key]
    return "unknown", raw


def mode_identity_matches(a: Any, b: Any) -> bool:
    ka, ca = canonical_mode_identity(a)
    kb, cb = canonical_mode_identity(b)
    if ka not in {"mode", "container"} or kb not in {"mode", "container"}:
        return False
    if ca == cb:
        return True
    if ka == "container" and kb == "mode":
        return cb in CONTAINER_MEMBERS.get(ca, set())
    if kb == "container" and ka == "mode":
        return ca in CONTAINER_MEMBERS.get(cb, set())
    return False


def canonical_polarization(value: Any) -> str:
    return str(value or "").strip()


def polarization_matches(a: Any, b: Any) -> bool:
    pa = canonical_polarization(a)
    pb = canonical_polarization(b)
    if not pa or not pb:
        return False
    if pa.lower() in POLARIZATION_WILDCARDS or pb.lower() in POLARIZATION_WILDCARDS:
        return True
    return pa == pb


def canonical_phase_reference(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return PHASE_REFERENCE_ALIASES.get(raw.lower(), raw)


def phase_reference_matches(a: Any, b: Any) -> bool:
    pa = canonical_phase_reference(a)
    pb = canonical_phase_reference(b)
    return bool(pa) and bool(pb) and pa == pb


class TemporalModeError(TdmError):
    """Raised for invalid mode functions or weights."""


@dataclass(frozen=True)
class ModeBasis:
    """Orthonormal temporal mode basis derived from input window functions.

    Attributes:
        functions: Input mode functions as given, shape ``(k, n)``.
        weights: Positive integration weights, shape ``(n,)``.
        gram: Weighted Gram matrix ``G = F diag(w) F†``, shape ``(k, k)``.
        coefficients: Map from original functions to orthonormal modes,
            shape ``(rank, k)`` such that ``coefficients† @ coefficients ≈ G``
            and ``<phi_a, f_i> = coefficients[a, i]``.
        basis_functions: Orthonormal mode functions ``phi_a`` in time grid,
            shape ``(rank, n)`` with ``<phi_a, phi_b> = δ_ab``.
        eigenvalues: Rank-revealing eigenvalues (descending), shape ``(k,)``.
        rank: Numerical rank.
        residual: Frobenius norm of ``G - C† C`` from dropped eigenspace.
        condition_number: ``λ_max / λ_rank`` (``inf`` if rank is 0).
        version: Basis model version.
    """

    functions: np.ndarray
    weights: np.ndarray
    gram: np.ndarray
    coefficients: np.ndarray
    basis_functions: np.ndarray
    eigenvalues: np.ndarray
    rank: int
    residual: float
    condition_number: float
    version: str = MODE_BASIS_VERSION

    def overlap(self) -> np.ndarray:
        """Weighted overlap matrix ``<phi_a, phi_b>`` (should be identity)."""
        w = self.weights
        weighted = self.basis_functions @ (w[:, None] * self.basis_functions.conj().T)
        return np.asarray(weighted, dtype=float)

    def gram_reconstruction(self) -> np.ndarray:
        """Reconstructed Gram matrix ``C† C``."""
        return np.asarray(self.coefficients.conj().T @ self.coefficients, dtype=float)

    def project(self, values: np.ndarray) -> np.ndarray:
        """Project a sampled field ``values`` (length n) onto the basis."""
        if values.shape[-1] != self.weights.shape[0]:
            raise TemporalModeError(
                f"field length {values.shape[-1]} does not match grid {self.weights.shape[0]}"
            )
        weights = self.weights
        return np.asarray(
            np.einsum("an,n,...n->...a", self.basis_functions.conj(), weights, values),
            dtype=float,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "gram": self.gram.tolist(),
            "coefficients": self.coefficients.tolist(),
            "rank": int(self.rank),
            "residual": float(self.residual),
            "condition_number": None
            if not np.isfinite(self.condition_number)
            else float(self.condition_number),
            "eigenvalues": [float(v) for v in self.eigenvalues],
            "version": self.version,
        }


def orthogonalize(
    F: np.ndarray,
    weights: np.ndarray,
    *,
    rcond: float = DEFAULT_RCOND,
    max_condition: float = DEFAULT_MAX_CONDITION,
) -> ModeBasis:
    """Orthogonalize temporal mode functions under the weighted inner product.

    Args:
        F: Mode functions, one per row, shape ``(k, n)``. Complex functions are
            rejected because the dual-quadrature mapping is not implemented.
        weights: Strictly positive integration weights ``w_n``.
        rcond: Relative eigenvalue cutoff for the numerical rank.
        max_condition: Maximum allowed ``λ_max / λ_rank``.

    Returns:
        A :class:`ModeBasis` with orthonormal functions, coefficients, rank and
        residual.

    Raises:
        TemporalModeError: for non-finite input, complex functions, non-positive
            weights, zero-norm functions or an ill-conditioned retained rank.
    """

    f = np.asarray(F)
    w = np.asarray(weights, dtype=float)
    if f.ndim != 2:
        raise TemporalModeError("F must be a 2-D array of shape (k, n)")
    if np.iscomplexobj(f):
        raise TemporalModeError(
            "complex temporal mode functions are not supported: dual-quadrature "
            "mapping is not implemented"
        )
    f = f.astype(float)
    if not np.all(np.isfinite(f)):
        raise TemporalModeError("F contains non-finite values")
    if w.ndim != 1 or w.shape[0] != f.shape[1]:
        raise TemporalModeError("weights must be a 1-D array matching F columns")
    if not np.all(np.isfinite(w)):
        raise TemporalModeError("weights contain non-finite values")
    if np.any(w <= 0.0):
        raise TemporalModeError("integration weights must be strictly positive")
    if not math_isfinite(rcond) or rcond <= 0.0:
        raise TemporalModeError("rcond must be positive and finite")
    if not math_isfinite(max_condition) or max_condition < 1.0:
        raise TemporalModeError("max_condition must be finite and >= 1")
    k = f.shape[0]
    if k == 0:
        raise TemporalModeError("F must contain at least one mode function")
    gram = (f * w[None, :]) @ f.T
    gram = 0.5 * (gram + gram.T)
    diag = np.diag(gram)
    tol_zero = 1e-15 * max(1.0, float(np.max(np.abs(diag))))
    if np.any(diag <= tol_zero):
        raise TemporalModeError(
            "mode function has zero (or negative) weighted norm; cannot normalize"
        )
    evals, evecs = np.linalg.eigh(gram)
    order = np.argsort(evals)[::-1]
    evals = evals[order]
    evecs = evecs[:, order]
    lam_max = float(evals[0])
    threshold = max(rcond * lam_max, 0.0)
    keep = evals > threshold
    rank = int(np.count_nonzero(keep))
    if rank == 0:
        raise TemporalModeError("all mode functions are numerically dependent")
    lam_r = float(evals[rank - 1])
    condition = lam_max / lam_r
    if condition > max_condition:
        raise TemporalModeError(
            f"retained modes are ill-conditioned: condition {condition:.3e} > {max_condition:.3e}"
        )
    u = evecs[:, :rank]
    lam = evals[:rank]
    # <phi_a, f_i> = (Λ^{1/2} U†)_{a i} and phi_a = Λ^{-1/2} U† f.
    coeffs = np.sqrt(lam)[:, None] * u.T
    basis = (u.T @ f) / np.sqrt(lam)[:, None]
    reconstructed = coeffs.T @ coeffs
    residual = float(np.linalg.norm(gram - reconstructed, ord="fro"))
    return ModeBasis(
        functions=f,
        weights=w,
        gram=gram,
        coefficients=coeffs,
        basis_functions=basis,
        eigenvalues=evals,
        rank=rank,
        residual=residual,
        condition_number=float(condition),
    )


def math_isfinite(value: float) -> bool:
    return isinstance(value, (int, float)) and bool(np.isfinite(float(value)))
