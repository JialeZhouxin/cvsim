"""Linear-Gaussian visible posterior restricted to delivered records.

``VisibleState`` holds the joint distribution of the quantum subsystem and
all *potential* public readouts (oracle signals before delivery).  A controller
only receives :meth:`condition_visible` updates for records whose availability
time is at or before the requested cutoff.  Conditioning uses the actual
``D = Cov(B, y)`` and ``S = Cov(y)`` (not the ideal ``H Vq Hᵀ + R`` shortcut,
which is only a special case), solves via factorization/pseudo-inverse on the
retained eigenspace, skips exact duplicates and linearly dependent consistent
observations, and raises on inconsistent singular observations.

Finite-bit codes, saturation events or hidden random phases make the exact
posterior non-Gaussian; those deliveries return ``posterior_unavailable`` with
the reason and last available time rather than silently pretending an exact
linear update.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.errors import TdmError

VISIBLE_VERSION = "visible_v1"


class VisiblePosteriorError(TdmError):
    """Base error for visible-conditioning failures."""


class InconsistentObservationError(VisiblePosteriorError):
    """Raised when a singular/redundant observation contradicts the state."""


@dataclass
class VisibleState:
    """Joint visible state: quantum modes plus public readout variables.

    Attributes:
        nmode: Number of quantum modes ``m`` (xxpp quantum block size ``2m``).
        mean: Joint mean of ``[quantum (2m), readout outputs (k)]``.
        cov: Joint covariance of the same ordering.
        output_ids: Stable identifiers for each readout-output variable.
        output_available_s: Earliest time each readout output can be delivered.
        transform: Provenance of the linear transform (H, R, cutoff, version).
        delivered: Metadata of absorbed public records.
        status: ``"available"`` or ``"posterior_unavailable"``.
        reason: Reason when the exact posterior is unavailable.
        last_available_s: Last information cutoff with a valid exact state.
        version: Visible model version.
    """

    nmode: int
    mean: np.ndarray
    cov: np.ndarray
    output_ids: tuple[str, ...]
    output_available_s: tuple[float, ...]
    transform: dict[str, Any]
    delivered: list[dict[str, Any]] = field(default_factory=list)
    status: str = "available"
    reason: str = ""
    last_available_s: float | None = None
    version: str = VISIBLE_VERSION

    @property
    def n_outputs(self) -> int:
        return len(self.output_ids)

    @property
    def quantum_mean(self) -> np.ndarray:
        return self.mean[: 2 * self.nmode].copy()

    @property
    def quantum_cov(self) -> np.ndarray:
        return self.cov[: 2 * self.nmode, : 2 * self.nmode].copy()

    def output_mean(self) -> np.ndarray:
        return self.mean[2 * self.nmode :].copy()

    def output_cov(self) -> np.ndarray:
        return self.cov[2 * self.nmode :, 2 * self.nmode :].copy()

    def mode_conditional(self, mode: int) -> tuple[float, float, float, float]:
        """Return ``(mean_x, mean_p, var_x, var_p)`` for one quantum mode."""
        m = self.nmode
        if not 0 <= mode < m:
            raise VisiblePosteriorError("mode out of range")
        ix, ip = mode, m + mode
        return (
            float(self.mean[ix]),
            float(self.mean[ip]),
            float(self.cov[ix, ix]),
            float(self.cov[ip, ip]),
        )

    def copy(self) -> VisibleState:
        return VisibleState(
            nmode=self.nmode,
            mean=self.mean.copy(),
            cov=self.cov.copy(),
            output_ids=self.output_ids,
            output_available_s=self.output_available_s,
            transform=dict(self.transform),
            delivered=[dict(d) for d in self.delivered],
            status=self.status,
            reason=self.reason,
            last_available_s=self.last_available_s,
            version=self.version,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "nmode": self.nmode,
            "mean": self.mean.tolist(),
            "cov": self.cov.tolist(),
            "output_ids": list(self.output_ids),
            "output_available_s": list(self.output_available_s),
            "delivered": list(self.delivered),
            "status": self.status,
            "reason": self.reason,
            "last_available_s": self.last_available_s,
        }


def _omega(n: int) -> np.ndarray:
    eye = np.eye(n)
    zero = np.zeros((n, n))
    return np.block([[zero, eye], [-eye, zero]])


def _parse_transform(transform: Mapping[str, Any], nmode: int) -> dict[str, Any]:
    if not isinstance(transform, Mapping):
        raise VisiblePosteriorError("transform must be a mapping")
    allowed = {
        "H",
        "R",
        "output_ids",
        "output_available_s",
        "cutoff_s",
        "efficiency",
        "version",
        "description",
        "source",
        "correlated_noise",
        "phase_drift",
    }
    unknown = set(transform) - allowed
    if unknown:
        raise VisiblePosteriorError(f"transform 含未知字段: {sorted(unknown)}")
    if "H" not in transform:
        raise VisiblePosteriorError("transform missing linear map H")
    H = np.asarray(transform["H"], dtype=float)
    if H.ndim == 1:
        H = H[None, :]
    if H.ndim != 2 or H.shape[1] != 2 * nmode:
        raise VisiblePosteriorError(f"H must have shape (k, {2 * nmode}), got {H.shape}")
    if not np.all(np.isfinite(H)):
        raise VisiblePosteriorError("H contains non-finite values")
    k = H.shape[0]
    R_raw = transform.get("R")
    R: np.ndarray
    if R_raw is None:
        eta = transform.get("efficiency")
        if eta is not None:
            eta_arr = np.atleast_1d(np.asarray(eta, dtype=float))
            if eta_arr.shape[0] == 1 and k > 1:
                eta_arr = np.full(k, eta_arr[0])
            if eta_arr.shape[0] != k:
                raise VisiblePosteriorError("efficiency length must match H rows")
            R = np.zeros((k, k), dtype=float)
            for i, e in enumerate(eta_arr):
                if not math.isfinite(e) or e < 0.0 or e > 1.0:
                    raise VisiblePosteriorError("efficiency must be in [0, 1]")
                if e == 0.0:
                    R[i, i] = float("inf")
                else:
                    R[i, i] = (1.0 - e) / (2.0 * e)
        else:
            R = np.zeros((k, k), dtype=float)
    else:
        R = np.asarray(R_raw, dtype=float)
        if R.ndim == 0:
            R = float(R) * np.eye(k)
        elif R.ndim == 1:
            R = np.diag(R)
        if R.shape != (k, k):
            raise VisiblePosteriorError(f"R must have shape ({k},{k})")
        if np.any(np.isnan(R)):
            raise VisiblePosteriorError("R contains NaN")
    if np.any(np.isinf(R)):
        # Infinite-noise channels carry no information; replace diagonal with a
        # large sentinel but mark the channel as zero-information.
        zero_info = np.isinf(np.diag(R))
        R = np.where(np.isinf(R), 0.0, R)
    else:
        zero_info = np.zeros(k, dtype=bool)
    R = 0.5 * (R + R.T)
    if np.min(np.linalg.eigvalsh(R)) < -1e-10:
        raise VisiblePosteriorError("noise covariance R must be positive semidefinite")
    ids = transform.get("output_ids")
    if ids is None:
        output_ids = tuple(f"y{i}" for i in range(k))
    else:
        output_ids = tuple(str(v) for v in ids)
        if len(output_ids) != k:
            raise VisiblePosteriorError("output_ids length must match H rows")
    avail = transform.get("output_available_s")
    if avail is None:
        cutoff = float(transform.get("cutoff_s", 0.0))
        output_available = tuple(cutoff for _ in range(k))
    else:
        output_available = tuple(float(v) for v in avail)
        if len(output_available) != k:
            raise VisiblePosteriorError("output_available_s length must match H rows")
    return {
        "H": H,
        "R": R,
        "zero_info": zero_info,
        "output_ids": output_ids,
        "output_available_s": output_available,
        "cutoff_s": float(transform.get("cutoff_s", 0.0)),
        "version": transform.get("version", "visible_transform_v1"),
        "description": transform.get("description", ""),
        "phase_drift": bool(transform.get("phase_drift", False)),
        "correlated_noise": bool(transform.get("correlated_noise", False)),
    }


def predict_visible(state: GaussianState, transform: Mapping[str, Any]) -> VisibleState:
    """Build the joint visible distribution before any delivery.

    Args:
        state: Quantum Gaussian state (xxpp, ħ=1).
        transform: Mapping with linear map ``H`` (shape ``(k, 2m)``), noise
            covariance ``R`` (or per-channel ``efficiency`` / ``cutoff_s``),
            and optional ``output_ids``/``output_available_s``.

    Returns:
        A :class:`VisibleState` whose readout variables are *not yet* public.

    Raises:
        VisiblePosteriorError: for shape errors or a non-physical quantum block.
    """

    if not isinstance(state, GaussianState):
        raise VisiblePosteriorError("state must be a GaussianState")
    m = state.nmode
    parsed = _parse_transform(transform, m)
    H = parsed["H"]
    R = parsed["R"]
    k = H.shape[0]
    Vx = np.asarray(state.V, dtype=float)
    mx = np.asarray(state.rbar, dtype=float)
    # Only the quantum block is checked against the uncertainty relation.
    if np.min(np.linalg.eigvalsh(Vx + 0.5j * _omega(m))) < -1e-10:
        raise VisiblePosteriorError("quantum block violates uncertainty relation")
    cross = Vx @ H.T
    V_joint = np.block([[Vx, cross], [cross.T, H @ Vx @ H.T + R]])
    V_joint = 0.5 * (V_joint + V_joint.T)
    mean = np.concatenate([mx, H @ mx])
    status = "available"
    reason = ""
    if parsed["phase_drift"]:
        status = "posterior_unavailable"
        reason = "hidden random LO phase drift makes the posterior non-Gaussian"
    return VisibleState(
        nmode=m,
        mean=mean,
        cov=V_joint,
        output_ids=parsed["output_ids"],
        output_available_s=parsed["output_available_s"],
        transform=parsed,
        delivered=[],
        status=status,
        reason=reason,
        last_available_s=parsed["cutoff_s"] if status == "available" else None,
    )


def _parse_delivered(delivered: Any) -> list[dict[str, Any]]:
    if isinstance(delivered, Mapping):
        return [dict(delivered)]
    out: list[dict[str, Any]] = []
    for item in delivered:
        if not isinstance(item, Mapping):
            raise VisiblePosteriorError("delivered records must be mappings")
        out.append(dict(item))
    return out


def condition_visible(
    state: VisibleState,
    delivered: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    cutoff_s: float,
) -> VisibleState:
    """Absorb delivered public records available at or before ``cutoff_s``.

    Args:
        state: Current :class:`VisibleState`.
        delivered: One record or a sequence of records. Each record carries
            ``id``, ``y_index`` or ``y_indices``, ``value`` (scalar or vector),
            optional ``available_s``, and optional nonlinear flags
            (``quantized``, ``saturated``, ``nonlinear``).
        cutoff_s: Information cutoff: records with ``available_s > cutoff_s``
            are ignored (never leak future information).

    Returns:
        Updated :class:`VisibleState`.

    Raises:
        InconsistentObservationError: when a singular (redundant) observation
            disagrees with the current distribution.
    """

    if not isinstance(state, VisibleState):
        raise VisiblePosteriorError("state must be a VisibleState")
    records = _parse_delivered(delivered)
    if not math.isfinite(float(cutoff_s)):
        raise VisiblePosteriorError("cutoff_s must be finite")
    cutoff = float(cutoff_s)
    new_state = state.copy()
    m2 = 2 * new_state.nmode
    seen_ids = {rec.get("id") for rec in new_state.delivered if rec.get("id") is not None}
    if new_state.status != "available":
        # Once the exact posterior is unavailable, never silently resume exact
        # updates; only record metadata of newly delivered items.
        for rec in records:
            if rec.get("id") in seen_ids:
                continue
            avail = float(rec.get("available_s", cutoff))
            if avail > cutoff:
                continue
            new_state.delivered.append(
                {
                    "id": rec.get("id"),
                    "available_s": avail,
                    "cutoff_s": cutoff,
                    "absorbed": False,
                    "reason": "posterior_unavailable",
                }
            )
            seen_ids.add(rec.get("id"))
        return new_state

    for rec in records:
        rec_id = rec.get("id")
        if rec_id is not None and rec_id in seen_ids:
            continue
        available = float(rec.get("available_s", rec.get("delivered_s", cutoff)))
        if available > cutoff:
            # Not yet public at this cutoff; ignore and do not record as absorbed.
            continue
        if (
            rec.get("quantized", False)
            or rec.get("saturated", False)
            or rec.get("nonlinear", False)
            or rec.get("lost_samples", False)
        ):
            new_state.status = "posterior_unavailable"
            bits = []
            if rec.get("quantized"):
                bits.append("finite-bit quantization")
            if rec.get("saturated"):
                bits.append("ADC saturation")
            if rec.get("nonlinear"):
                bits.append("nonlinear observation")
            if rec.get("lost_samples"):
                bits.append("unknown lost-sample mechanism")
            new_state.reason = (
                f"record {rec_id!r}: "
                + ", ".join(bits or ["unsupported likelihood"])
                + " has no exact linear-Gaussian posterior"
            )
            new_state.delivered.append(
                {
                    "id": rec_id,
                    "available_s": available,
                    "cutoff_s": cutoff,
                    "absorbed": False,
                    "reason": "posterior_unavailable",
                }
            )
            if rec_id is not None:
                seen_ids.add(rec_id)
            return new_state

        # Resolve y indices.
        if "y_indices" in rec:
            y_idx = [int(i) for i in rec["y_indices"]]
            value = np.atleast_1d(np.asarray(rec["value"], dtype=float))
        elif "y_index" in rec:
            y_idx = [int(rec["y_index"])]
            value = np.atleast_1d(np.asarray(rec["value"], dtype=float))
        else:
            raise VisiblePosteriorError(f"record {rec_id!r} missing y_index/y_indices")
        if len(y_idx) != value.shape[0]:
            raise VisiblePosteriorError("value length must match observation index count")
        k_total = new_state.n_outputs
        if any(i < 0 or i >= k_total for i in y_idx):
            raise VisiblePosteriorError("observation y_index out of range")
        full_idx = [m2 + i for i in y_idx]
        # Zero-information channels (η=0) carry no information: no division.
        zinfo = new_state.transform.get("zero_info", np.zeros(k_total, dtype=bool))
        keep_mask = np.asarray([not bool(zinfo[i]) for i in y_idx], dtype=bool)
        if not np.any(keep_mask):
            new_state.delivered.append(
                {
                    "id": rec_id,
                    "available_s": available,
                    "cutoff_s": cutoff,
                    "absorbed": True,
                    "information_rank": 0,
                    "note": "efficiency_zero_no_information",
                }
            )
            if rec_id is not None:
                seen_ids.add(rec_id)
            new_state.last_available_s = max(
                new_state.last_available_s if new_state.last_available_s is not None else -math.inf,
                available,
            )
            continue
        if not np.all(keep_mask):
            keep_positions = [i for i, keep in enumerate(keep_mask) if keep]
            full_idx = [full_idx[i] for i in keep_positions]
            y_idx = [y_idx[i] for i in keep_positions]
            value = value[keep_mask]
        D = new_state.cov[:, full_idx]  # Cov(z, y_sel), shape (N, d)
        S = new_state.cov[np.ix_(full_idx, full_idx)]
        S = 0.5 * (S + S.T)
        mu_y = new_state.mean[full_idx]
        innovation = value - mu_y
        evals, evecs = np.linalg.eigh(S)
        lam_max = float(evals[-1]) if evals.size else 0.0
        tol = max(1e-12 * max(lam_max, 1.0), 1e-15)
        positive = evals > tol
        rank = int(np.count_nonzero(positive))
        if rank < len(evals):
            # Innovation must lie in the range of S (consistency check).
            null_vecs = evecs[:, ~positive]
            residual = null_vecs.T @ innovation
            scale = math.sqrt(float(np.sum(innovation**2)) if innovation.size else 0.0)
            if np.max(np.abs(residual)) > 1e-8 * max(1.0, scale):
                raise InconsistentObservationError(
                    f"record {rec_id!r}: singular observation inconsistent with "
                    f"current distribution (residual {float(np.max(np.abs(residual))):.3e})"
                )
        if rank == 0:
            # Exact duplicate or linearly dependent consistent observation: do
            # not shrink the covariance again.
            new_state.delivered.append(
                {
                    "id": rec_id,
                    "available_s": available,
                    "cutoff_s": cutoff,
                    "absorbed": True,
                    "information_rank": 0,
                    "note": "no_new_information",
                }
            )
            if rec_id is not None:
                seen_ids.add(rec_id)
            new_state.last_available_s = max(
                new_state.last_available_s if new_state.last_available_s is not None else -math.inf,
                available,
            )
            continue
        # Solve on the retained eigenspace (avoids explicit inverse).
        U = evecs[:, positive]
        lam = evals[positive]
        proj = U.T @ innovation
        gain_coeff = proj / lam
        delta_mean = D @ (U @ gain_coeff)
        # Cov update: D U diag(1/lam) U^T D^T
        DU = D @ U
        delta_cov = (DU / lam[None, :]) @ DU.T
        new_state.mean = new_state.mean + delta_mean
        new_state.cov = new_state.cov - delta_cov
        new_state.cov = 0.5 * (new_state.cov + new_state.cov.T)
        new_state.delivered.append(
            {
                "id": rec_id,
                "available_s": available,
                "cutoff_s": cutoff,
                "absorbed": True,
                "information_rank": rank,
                "y_indices": list(y_idx),
                "value": [float(v) for v in value],
            }
        )
        if rec_id is not None:
            seen_ids.add(rec_id)
        new_state.last_available_s = max(
            new_state.last_available_s if new_state.last_available_s is not None else -math.inf,
            available,
        )
    return new_state


def visible_full_variance(
    prior: VisibleState, posterior: VisibleState, quantum_index: int
) -> dict[str, float]:
    """Decompose ``Var(B) = Var(B|y) + Var(E[B|y])`` for one quantum variable.

    Args:
        prior: State before conditioning.
        posterior: State after conditioning.
        quantum_index: Index into the ``2m`` quantum block (e.g. ``m + mode``).

    Returns:
        Mapping with ``prior_var``, ``conditional_var``, ``explained_var`` and
        ``total_var`` (the last equals ``prior_var`` analytically).
    """
    prior_var = float(prior.cov[quantum_index, quantum_index])
    conditional_var = float(posterior.cov[quantum_index, quantum_index])
    explained = prior_var - conditional_var
    # Analytic Var(E[B|y]) = D S^{-1} Dᵀ equals the variance reduction.
    return {
        "prior_var": prior_var,
        "conditional_var": conditional_var,
        "explained_var": explained,
        "total_var": conditional_var + explained,
    }


def conditional_mean_and_variance(
    state: VisibleState, *, quantum_index: int
) -> tuple[float, float]:
    """Return mean and variance of one quantum variable of the visible state."""
    return (
        float(state.mean[quantum_index]),
        float(state.cov[quantum_index, quantum_index]),
    )
