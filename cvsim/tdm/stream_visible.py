"""P9 Task C: multi-slot streaming linear-Gaussian visible posterior.

Maintains the joint Gaussian distribution over currently active variables
(remaining quantum modes, filter/response states, correlated noise memory) and
pending public readout variables.  Every delivery at or before ``cutoff_s``
updates the joint state with the *actual* cross-covariance ``D = Cov(z, y)``
and innovation covariance ``S = Cov(y)`` via eigendecomposition pseudo-inverse,
ignoring future records and duplicate consistent records, rejecting
contradictory singular observations, and retiring unreferenced variables only
*after* their information has been absorbed.

Non-Gaussian mechanisms (finite-bit quantization, saturation, hidden random LO
phase drift, unknown lost samples) transition the stream to
``status="posterior_unavailable"`` with the explicit reason and last valid
cutoff; stale means/variances are never returned as the current posterior.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.tdm.errors import TdmError

STREAM_VISIBLE_VERSION = "stream_visible_v1"
_UNAVAILABLE_FLAGS = (
    ("quantized", "finite-bit quantization"),
    ("saturated", "ADC saturation"),
    ("phase_drift", "hidden random LO phase drift"),
    ("nonlinear", "nonlinear observation"),
    ("lost_samples", "unknown lost-sample mechanism"),
)


class StreamVisibleError(TdmError):
    """Structured error raised by the streaming visible posterior."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "stream_visible_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class StreamTransition:
    """One causal transition extending, evolving or retiring stream variables."""

    new_active_ids: tuple[str, ...] = ()
    new_active_mean: np.ndarray | None = None
    new_active_cov: np.ndarray | None = None
    new_obs_ids: tuple[str, ...] = ()
    obs_matrix: np.ndarray | None = None
    obs_noise_cov: np.ndarray | None = None
    obs_available_s: tuple[float, ...] = ()
    retire_ids: tuple[str, ...] = ()
    phase_drift: bool = False


@dataclass
class VisibleStreamState:
    """Joint Gaussian state over active variables and pending observations."""

    active_ids: tuple[str, ...]
    pending_obs_ids: tuple[str, ...]
    mean: np.ndarray
    cov: np.ndarray
    obs_available_s: dict[str, float] = field(default_factory=dict)
    delivered_values: dict[str, list[float]] = field(default_factory=dict)
    delivered_log: list[dict[str, Any]] = field(default_factory=list)
    cutoff_s: float = 0.0
    status: str = "available"
    reason: str = ""
    last_available_s: float | None = 0.0
    version: str = STREAM_VISIBLE_VERSION

    @property
    def all_ids(self) -> tuple[str, ...]:
        return self.active_ids + self.pending_obs_ids

    def _index_of(self, var_id: str) -> int:
        ids = self.all_ids
        try:
            return ids.index(var_id)
        except ValueError as exc:
            raise StreamVisibleError(
                f"变量 {var_id!r} 不在当前可见流状态中", code="unknown_variable"
            ) from exc

    def mean_of(self, var_id: str) -> float:
        """Raw joint mean entry (for inspecting prior/test state)."""
        return float(self.mean[self._index_of(var_id)])

    def variance(self, var_id: str) -> float:
        """Raw joint variance entry (for inspecting prior/test state)."""
        idx = self._index_of(var_id)
        return float(self.cov[idx, idx])

    def current_mean(self, var_id: str) -> float | None:
        """Return current posterior mean, or ``None`` when unavailable."""
        if self.status != "available":
            return None
        return self.mean_of(var_id)

    def current_variance(self, var_id: str) -> float | None:
        """Return current posterior variance, or ``None`` when unavailable."""
        if self.status != "available":
            return None
        return self.variance(var_id)

    def copy(self) -> VisibleStreamState:
        return VisibleStreamState(
            active_ids=self.active_ids,
            pending_obs_ids=self.pending_obs_ids,
            mean=self.mean.copy(),
            cov=self.cov.copy(),
            obs_available_s=dict(self.obs_available_s),
            delivered_values={k: list(v) for k, v in self.delivered_values.items()},
            delivered_log=[copy.deepcopy(item) for item in self.delivered_log],
            cutoff_s=self.cutoff_s,
            status=self.status,
            reason=self.reason,
            last_available_s=self.last_available_s,
            version=self.version,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "active_ids": list(self.active_ids),
            "pending_obs_ids": list(self.pending_obs_ids),
            "mean": self.mean.tolist(),
            "cov": self.cov.tolist(),
            "obs_available_s": dict(self.obs_available_s),
            "delivered_values": {k: list(v) for k, v in sorted(self.delivered_values.items())},
            "delivered_log": [copy.deepcopy(item) for item in self.delivered_log],
            "cutoff_s": float(self.cutoff_s),
            "status": self.status,
            "reason": self.reason,
            "last_available_s": (
                None if self.last_available_s is None else float(self.last_available_s)
            ),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> VisibleStreamState:
        if raw.get("version") != STREAM_VISIBLE_VERSION:
            raise StreamVisibleError(
                f"不支持的流式可见状态版本 {raw.get('version')!r}",
                code="unsupported_version",
            )
        mean = np.asarray(raw["mean"], dtype=float)
        cov = np.asarray(raw["cov"], dtype=float)
        active = tuple(str(x) for x in raw.get("active_ids", ()))
        pending = tuple(str(x) for x in raw.get("pending_obs_ids", ()))
        n = len(active) + len(pending)
        if mean.shape != (n,) or cov.shape != (n, n):
            raise StreamVisibleError("流式可见状态维度损坏", code="corrupted_state")
        if not (np.all(np.isfinite(mean)) and np.all(np.isfinite(cov))):
            raise StreamVisibleError("流式可见状态含非有限值", code="corrupted_state")
        last_avail = raw.get("last_available_s")
        return cls(
            active_ids=active,
            pending_obs_ids=pending,
            mean=mean,
            cov=0.5 * (cov + cov.T),
            obs_available_s={
                str(k): float(v) for k, v in dict(raw.get("obs_available_s", {})).items()
            },
            delivered_values={
                str(k): [float(x) for x in v]
                for k, v in dict(raw.get("delivered_values", {})).items()
            },
            delivered_log=[copy.deepcopy(dict(x)) for x in raw.get("delivered_log", [])],
            cutoff_s=float(raw.get("cutoff_s", 0.0)),
            status=str(raw.get("status", "available")),
            reason=str(raw.get("reason", "")),
            last_available_s=None if last_avail is None else float(last_avail),
            version=str(raw["version"]),
        )


def initialize_visible_stream(
    *,
    active_ids: Sequence[str],
    mean: np.ndarray,
    cov: np.ndarray,
    cutoff_s: float = 0.0,
) -> VisibleStreamState:
    """Initialize a streaming visible posterior from a prior joint Gaussian."""
    ids = tuple(str(x) for x in active_ids)
    if len(set(ids)) != len(ids):
        raise StreamVisibleError("active_ids 含重复变量")
    n = len(ids)
    mu = np.asarray(mean, dtype=float).reshape(-1)
    C = np.asarray(cov, dtype=float)
    if mu.shape != (n,) or C.shape != (n, n):
        raise StreamVisibleError(f"初态维度不匹配：expected {n}, got {mu.shape}/{C.shape}")
    if not (np.all(np.isfinite(mu)) and np.all(np.isfinite(C))):
        raise StreamVisibleError("初态含非有限值")
    C = 0.5 * (C + C.T)
    if n > 0 and float(np.min(np.linalg.eigvalsh(C))) < -1e-10:
        raise StreamVisibleError("初态协方差非半正定", code="non_psd_covariance")
    t0 = float(cutoff_s)
    return VisibleStreamState(
        active_ids=ids,
        pending_obs_ids=(),
        mean=mu.copy(),
        cov=C.copy(),
        cutoff_s=t0,
        status="available",
        reason="",
        last_available_s=t0,
    )


def _append_active(
    st: VisibleStreamState,
    new_ids: Sequence[str],
    new_mean: np.ndarray | None,
    new_cov: np.ndarray | None,
) -> None:
    if not new_ids:
        return
    ids = tuple(str(x) for x in new_ids)
    if set(ids) & set(st.all_ids):
        raise StreamVisibleError("新增活跃变量标识与已有变量冲突")
    k = len(ids)
    mu_new = (
        np.zeros(k, dtype=float)
        if new_mean is None
        else np.asarray(new_mean, dtype=float).reshape(-1)
    )
    C_new = np.zeros((k, k), dtype=float) if new_cov is None else np.asarray(new_cov, dtype=float)
    if mu_new.shape != (k,) or C_new.shape != (k, k):
        raise StreamVisibleError("新增活跃变量维度不匹配")
    C_new = 0.5 * (C_new + C_new.T)
    n_act = len(st.active_ids)
    n_obs = len(st.pending_obs_ids)
    n_old = n_act + n_obs
    n_tot = n_old + k
    mu_full = np.zeros(n_tot, dtype=float)
    C_full = np.zeros((n_tot, n_tot), dtype=float)
    # New active variables sit right after existing active variables.
    old_act_idx = list(range(n_act))
    new_act_idx = list(range(n_act, n_act + k))
    obs_idx = list(range(n_act + k, n_tot))
    mu_full[old_act_idx] = st.mean[:n_act]
    mu_full[new_act_idx] = mu_new
    mu_full[obs_idx] = st.mean[n_act:]
    C_full[np.ix_(old_act_idx, old_act_idx)] = st.cov[:n_act, :n_act]
    C_full[np.ix_(new_act_idx, new_act_idx)] = C_new
    if n_obs > 0:
        C_full[np.ix_(old_act_idx, obs_idx)] = st.cov[:n_act, n_act:]
        C_full[np.ix_(obs_idx, old_act_idx)] = st.cov[n_act:, :n_act]
        C_full[np.ix_(obs_idx, obs_idx)] = st.cov[n_act:, n_act:]
    st.active_ids = st.active_ids + ids
    st.mean = mu_full
    st.cov = 0.5 * (C_full + C_full.T)


def _append_observations(
    st: VisibleStreamState,
    new_obs_ids: Sequence[str],
    H: np.ndarray | None,
    R: np.ndarray | None,
    avail: Sequence[float],
) -> None:
    if not new_obs_ids:
        return
    ids = tuple(str(x) for x in new_obs_ids)
    if set(ids) & set(st.all_ids):
        raise StreamVisibleError("新增观测变量标识与已有变量冲突")
    k = len(ids)
    n_act = len(st.active_ids)
    if H is None:
        raise StreamVisibleError("新增观测缺少线性矩阵 obs_matrix")
    H_arr = np.asarray(H, dtype=float)
    if H_arr.shape != (k, n_act):
        raise StreamVisibleError(f"obs_matrix 形状应为 ({k}, {n_act})，收到 {H_arr.shape}")
    R_arr = np.zeros((k, k), dtype=float) if R is None else np.asarray(R, dtype=float)
    if R_arr.shape != (k, k):
        raise StreamVisibleError(f"obs_noise_cov 形状应为 ({k}, {k})，收到 {R_arr.shape}")
    R_arr = 0.5 * (R_arr + R_arr.T)
    if float(np.min(np.linalg.eigvalsh(R_arr))) < -1e-10:
        raise StreamVisibleError("观测噪声协方差非半正定", code="non_psd_covariance")
    if len(avail) == 0:
        avail_tuple = tuple(st.cutoff_s for _ in range(k))
    elif len(avail) == k:
        avail_tuple = tuple(float(v) for v in avail)
    else:
        raise StreamVisibleError("obs_available_s 长度必须与 new_obs_ids 一致")

    # Extend joint [all_existing, new_obs] using the true existing covariances.
    mu_act = st.mean[:n_act]
    mu_y = H_arr @ mu_act
    # Cov([active, pending_obs], y) = Cov([active, pending_obs], active) @ H^T
    cross = st.cov[:, :n_act] @ H_arr.T
    cov_yy = H_arr @ st.cov[:n_act, :n_act] @ H_arr.T + R_arr
    cov_yy = 0.5 * (cov_yy + cov_yy.T)
    st.mean = np.concatenate([st.mean, mu_y])
    st.cov = 0.5 * (
        np.block([[st.cov, cross], [cross.T, cov_yy]])
        + np.block([[st.cov, cross], [cross.T, cov_yy]]).T
    )
    st.pending_obs_ids = st.pending_obs_ids + ids
    for oid, t in zip(ids, avail_tuple, strict=True):
        st.obs_available_s[oid] = t


def _drop_indices(st: VisibleStreamState, drop_set: set[str]) -> None:
    if not drop_set:
        return
    ids = st.all_ids
    keep_idx = [i for i, name in enumerate(ids) if name not in drop_set]
    st.active_ids = tuple(name for name in st.active_ids if name not in drop_set)
    st.pending_obs_ids = tuple(name for name in st.pending_obs_ids if name not in drop_set)
    st.mean = st.mean[keep_idx].copy()
    st.cov = st.cov[np.ix_(keep_idx, keep_idx)].copy()
    for name in drop_set:
        st.obs_available_s.pop(name, None)


def advance_visible_stream(
    state: VisibleStreamState,
    transition: StreamTransition | None,
    delivered: Sequence[Mapping[str, Any]],
    *,
    cutoff_s: float,
) -> VisibleStreamState:
    """Advance the streaming visible posterior up to information cutoff ``cutoff_s``."""
    if not isinstance(state, VisibleStreamState):
        raise StreamVisibleError("state 必须是 VisibleStreamState")
    if not math.isfinite(float(cutoff_s)):
        raise StreamVisibleError("cutoff_s 必须是有限值")
    cutoff = float(cutoff_s)
    st = state.copy()
    st.cutoff_s = max(st.cutoff_s, cutoff)

    if st.status != "available":
        for rec in delivered:
            rec_id = str(rec.get("id", ""))
            avail = float(rec.get("available_s", cutoff))
            if avail > cutoff or rec_id in st.delivered_values:
                continue
            st.delivered_log.append(
                {
                    "id": rec_id,
                    "available_s": avail,
                    "cutoff_s": cutoff,
                    "absorbed": False,
                    "reason": "posterior_unavailable",
                }
            )
        return st

    if transition is not None:
        if transition.phase_drift:
            st.status = "posterior_unavailable"
            st.reason = "hidden random LO phase drift makes the posterior non-Gaussian"
            return st
        _append_active(
            st, transition.new_active_ids, transition.new_active_mean, transition.new_active_cov
        )
        _append_observations(
            st,
            transition.new_obs_ids,
            transition.obs_matrix,
            transition.obs_noise_cov,
            transition.obs_available_s,
        )

    due_records: list[Mapping[str, Any]] = []
    for rec in delivered:
        avail = float(rec.get("available_s", cutoff))
        if avail <= cutoff + 1e-18:
            due_records.append(rec)

    for rec in due_records:
        rec_id = str(rec.get("id", ""))
        avail = float(rec.get("available_s", cutoff))
        reasons = [msg for key, msg in _UNAVAILABLE_FLAGS if bool(rec.get(key, False))]
        if reasons:
            st.status = "posterior_unavailable"
            st.reason = (
                f"record {rec_id!r}: "
                + ", ".join(reasons)
                + " has no exact linear-Gaussian posterior"
            )
            st.delivered_log.append(
                {
                    "id": rec_id,
                    "available_s": avail,
                    "cutoff_s": cutoff,
                    "absorbed": False,
                    "reason": "posterior_unavailable",
                }
            )
            return st

        if "obs_ids" in rec:
            obs_ids = [str(x) for x in rec["obs_ids"]]
            vals = np.atleast_1d(np.asarray(rec["value"], dtype=float)).reshape(-1)
        elif "obs_id" in rec:
            obs_ids = [str(rec["obs_id"])]
            vals = np.atleast_1d(np.asarray(rec["value"], dtype=float)).reshape(-1)
        else:
            raise StreamVisibleError(f"record {rec_id!r} 缺少 obs_id/obs_ids")
        if len(obs_ids) != vals.shape[0] or not np.all(np.isfinite(vals)):
            raise StreamVisibleError(f"record {rec_id!r} 观测值维度或数值非法")

        # Idempotent duplicate check (same record id).
        if rec_id and rec_id in st.delivered_values:
            prev_vals = np.asarray(st.delivered_values[rec_id], dtype=float)
            if prev_vals.shape != vals.shape or np.max(np.abs(prev_vals - vals)) > 1e-9 * max(
                1.0, float(np.max(np.abs(prev_vals)))
            ):
                raise StreamVisibleError(
                    f"重复记录 {rec_id!r} 数值矛盾", code="inconsistent_observation"
                )
            continue

        all_ids = st.all_ids
        if any(oid not in all_ids for oid in obs_ids):
            raise StreamVisibleError(
                f"record {rec_id!r} 引用的观测变量不存在或已回收：{obs_ids}",
                code="unknown_variable",
            )
        idx = [all_ids.index(oid) for oid in obs_ids]
        D = st.cov[:, idx]
        S = 0.5 * (st.cov[np.ix_(idx, idx)] + st.cov[np.ix_(idx, idx)].T)
        innov = vals - st.mean[idx]
        evals, evecs = np.linalg.eigh(S)
        lam_max = float(evals[-1]) if evals.size else 0.0
        tol = max(1e-12 * max(lam_max, 1.0), 1e-15)
        keep = evals > tol
        rank = int(np.count_nonzero(keep))
        if rank < len(evals):
            null_res = evecs[:, ~keep].T @ innov
            scale = max(1.0, float(np.linalg.norm(innov)))
            if float(np.max(np.abs(null_res))) > 1e-8 * scale:
                raise StreamVisibleError(
                    f"record {rec_id!r}: singular observation inconsistent with "
                    "current distribution",
                    code="inconsistent_observation",
                )
        if rank > 0:
            U = evecs[:, keep]
            lam = evals[keep]
            st.mean = st.mean + D @ (U @ ((U.T @ innov) / lam))
            DU = D @ U
            st.cov = st.cov - (DU / lam[None, :]) @ DU.T
            st.cov = 0.5 * (st.cov + st.cov.T)
        if rec_id:
            st.delivered_values[rec_id] = [float(v) for v in vals]
        st.delivered_log.append(
            {
                "id": rec_id,
                "obs_ids": obs_ids,
                "value": [float(v) for v in vals],
                "available_s": avail,
                "cutoff_s": cutoff,
                "absorbed": True,
                "information_rank": rank,
            }
        )
        st.last_available_s = max(
            st.last_available_s if st.last_available_s is not None else -math.inf,
            avail,
        )

    # Retire requested active variables and already-absorbed observations only
    # *after* all due deliveries at this cutoff have updated the joint state.
    if transition is not None and transition.retire_ids:
        retire = set(transition.retire_ids)
        absorbed_obs = {
            oid
            for entry in st.delivered_log
            if entry.get("absorbed")
            for oid in entry.get("obs_ids", [])
        }
        retire |= absorbed_obs & set(st.pending_obs_ids)
        _drop_indices(st, retire)
    st.last_available_s = max(
        st.last_available_s if st.last_available_s is not None else -math.inf,
        cutoff,
    )
    return st


def propagate_visible_active(
    state: VisibleStreamState,
    *,
    ids_out: Sequence[str],
    A: np.ndarray,
    b: np.ndarray | None = None,
    Q: np.ndarray | None = None,
    cutoff_s: float | None = None,
) -> VisibleStreamState:
    """Propagate active variables linearly: ``x_new = A @ x_old + b + w``, ``w ~ N(0, Q)``.

    Preserves exact cross-covariances between the new active variables and all
    pending delayed observations in ``state.pending_obs_ids``.
    """
    if not isinstance(state, VisibleStreamState):
        raise StreamVisibleError("state 必须是 VisibleStreamState")
    st = state.copy()
    if cutoff_s is not None:
        c = float(cutoff_s)
        if not math.isfinite(c):
            raise StreamVisibleError("cutoff_s 必须是有限值")
        st.cutoff_s = max(st.cutoff_s, c)
    if st.status != "available":
        return st
    new_ids = tuple(str(x) for x in ids_out)
    if len(set(new_ids)) != len(new_ids):
        raise StreamVisibleError("ids_out 含重复变量")
    if set(new_ids) & set(st.pending_obs_ids):
        raise StreamVisibleError("ids_out 与待交付观测变量冲突")
    n_old = len(st.active_ids)
    n_new = len(new_ids)
    n_obs = len(st.pending_obs_ids)
    A_arr = np.asarray(A, dtype=float)
    if A_arr.shape != (n_new, n_old):
        raise StreamVisibleError(f"A 形状应为 ({n_new}, {n_old})，收到 {A_arr.shape}")
    if not np.all(np.isfinite(A_arr)):
        raise StreamVisibleError("A 含非有限值")
    b_arr = np.zeros(n_new, dtype=float) if b is None else np.asarray(b, dtype=float).reshape(-1)
    if b_arr.shape != (n_new,) or not np.all(np.isfinite(b_arr)):
        raise StreamVisibleError(f"b 形状应为 ({n_new},) 且有限")
    Q_arr = np.zeros((n_new, n_new), dtype=float) if Q is None else np.asarray(Q, dtype=float)
    if Q_arr.shape != (n_new, n_new) or not np.all(np.isfinite(Q_arr)):
        raise StreamVisibleError(f"Q 形状应为 ({n_new}, {n_new}) 且有限")
    Q_arr = 0.5 * (Q_arr + Q_arr.T)
    if n_new > 0 and float(np.min(np.linalg.eigvalsh(Q_arr))) < -1e-10:
        raise StreamVisibleError("过程噪声协方差 Q 非半正定", code="non_psd_covariance")

    mu_old_act = st.mean[:n_old]
    mu_obs = st.mean[n_old:]
    mu_new_act = A_arr @ mu_old_act + b_arr

    C_aa = st.cov[:n_old, :n_old]
    C_ao = st.cov[:n_old, n_old:]
    C_oo = st.cov[n_old:, n_old:]
    C_new_aa = A_arr @ C_aa @ A_arr.T + Q_arr
    C_new_aa = 0.5 * (C_new_aa + C_new_aa.T)
    if n_obs > 0:
        C_new_ao = A_arr @ C_ao
        st.mean = np.concatenate([mu_new_act, mu_obs])
        cov_full = np.block([[C_new_aa, C_new_ao], [C_new_ao.T, C_oo]])
        st.cov = 0.5 * (cov_full + cov_full.T)
    else:
        st.mean = mu_new_act
        st.cov = C_new_aa
    st.active_ids = new_ids
    return st
