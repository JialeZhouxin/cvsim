"""P9 Task C: shared-source correlated-memory joint Gaussian noise model.

Advances stationary continuous-time AR(1) (Ornstein-Uhlenbeck) sources by
stable ``source_id`` and true physical timestamp ``t``, so:

- Reordering channels produces the exact same samples per ``(channel, t)``.
- Splitting a run into chunks and checkpoint/restoring reproduces identical
  trajectories and joint covariances.
- Channels on different sample clocks share the same physical source using true
  time differences ``|t_i - t_j|`` relative to the explicit ``ref_dt_s``.
- Sampling and posterior inference share the exact same covariance matrix.

Conventions: seconds (s), SI/calibrated units declared per source.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from cvsim.tdm.errors import TdmError
from cvsim.tdm.measurement import event_rng
from cvsim.tdm.network import EventKey

JOINT_NOISE_VERSION = "joint_noise_v1"
_VALID_NOISE_CLASSES = frozenset({"input_noise", "filter_tail", "shot_noise", "readout_noise"})


class JointNoiseError(TdmError):
    """Structured error raised for invalid joint-noise specs or transitions."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_joint_noise",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class JointNoiseSourceSpec:
    """One stationary AR(1) noise source shared across one or more channels."""

    source_id: str
    variance: float
    rho_ref: float
    ref_dt_s: float
    mean: float = 0.0
    unit: str = "V"
    noise_class: str = "input_noise"
    couplings: Mapping[str, float] = field(default_factory=dict)
    independent_vars: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.source_id, str) or not self.source_id:
            raise JointNoiseError("source_id 必须是非空字符串")
        if not isinstance(self.unit, str) or not self.unit:
            raise JointNoiseError(f"{self.source_id}: unit 必须是非空字符串")
        if self.noise_class not in _VALID_NOISE_CLASSES:
            raise JointNoiseError(f"{self.source_id}: 不支持的噪声类别 {self.noise_class!r}")
        var = float(self.variance)
        rho = float(self.rho_ref)
        ref_dt = float(self.ref_dt_s)
        mean = float(self.mean)
        if not (
            math.isfinite(var)
            and math.isfinite(rho)
            and math.isfinite(ref_dt)
            and math.isfinite(mean)
        ):
            raise JointNoiseError(f"{self.source_id}: 噪声参数必须是有限值")
        if var < 0.0:
            raise JointNoiseError(f"{self.source_id}: variance 不能为负")
        if ref_dt <= 0.0:
            raise JointNoiseError(f"{self.source_id}: ref_dt_s 必须为正")
        if abs(rho) >= 1.0:
            raise JointNoiseError(
                f"{self.source_id}: 记忆系数 |rho_ref| 必须严格小于 1，收到 {rho}",
                code="unstable_noise_source",
            )
        for ch, g in self.couplings.items():
            if not math.isfinite(float(g)):
                raise JointNoiseError(f"{self.source_id}: 通道 {ch!r} 耦合系数非有限")
        for ch, iv in self.independent_vars.items():
            iv_f = float(iv)
            if not math.isfinite(iv_f) or iv_f < 0.0:
                raise JointNoiseError(f"{self.source_id}: 通道 {ch!r} 独立白噪声方差必须非负且有限")
        object.__setattr__(self, "variance", var)
        object.__setattr__(self, "rho_ref", rho)
        object.__setattr__(self, "ref_dt_s", ref_dt)
        object.__setattr__(self, "mean", mean)
        object.__setattr__(self, "couplings", {str(k): float(v) for k, v in self.couplings.items()})
        object.__setattr__(
            self, "independent_vars", {str(k): float(v) for k, v in self.independent_vars.items()}
        )

    def correlation(self, dt_s: float) -> float:
        """Correlation ``rho(dt) = rho_ref ** (|dt| / ref_dt_s)``."""
        ad = abs(float(dt_s))
        if ad == 0.0:
            return 1.0
        ratio = ad / self.ref_dt_s
        if self.rho_ref < 0.0:
            if abs(ratio - round(ratio)) > 1e-9:
                raise JointNoiseError(
                    f"{self.source_id}: 负相关系数 {self.rho_ref} 不支持非整数步长 dt={ad}",
                    code="invalid_rho_for_async_clock",
                )
            return float(self.rho_ref ** int(round(ratio)))
        return float(self.rho_ref**ratio)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "variance": self.variance,
            "rho_ref": self.rho_ref,
            "ref_dt_s": self.ref_dt_s,
            "mean": self.mean,
            "unit": self.unit,
            "noise_class": self.noise_class,
            "couplings": dict(sorted(self.couplings.items())),
            "independent_vars": dict(sorted(self.independent_vars.items())),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> JointNoiseSourceSpec:
        return cls(
            source_id=str(raw["source_id"]),
            variance=float(raw["variance"]),
            rho_ref=float(raw["rho_ref"]),
            ref_dt_s=float(raw["ref_dt_s"]),
            mean=float(raw.get("mean", 0.0)),
            unit=str(raw.get("unit", "V")),
            noise_class=str(raw.get("noise_class", "input_noise")),
            couplings={str(k): float(v) for k, v in dict(raw.get("couplings", {})).items()},
            independent_vars={
                str(k): float(v) for k, v in dict(raw.get("independent_vars", {})).items()
            },
        )


@dataclass(frozen=True)
class JointNoiseState:
    """Immutable streaming state for shared correlated-memory noise sources."""

    specs: Mapping[str, JointNoiseSourceSpec]
    last_time_s: Mapping[str, float | None]
    last_value: Mapping[str, float]
    seed: int = 0
    repeat: int = 0
    version: str = JOINT_NOISE_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "seed": int(self.seed),
            "repeat": int(self.repeat),
            "specs": {sid: sp.to_dict() for sid, sp in sorted(self.specs.items())},
            "last_time_s": {
                sid: (None if t is None else float(t))
                for sid, t in sorted(self.last_time_s.items())
            },
            "last_value": {sid: float(v) for sid, v in sorted(self.last_value.items())},
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> JointNoiseState:
        if raw.get("version") != JOINT_NOISE_VERSION:
            raise JointNoiseError(
                f"不支持的联合噪声状态版本 {raw.get('version')!r}",
                code="unsupported_version",
            )
        specs = {
            str(sid): JointNoiseSourceSpec.from_dict(sp)
            for sid, sp in dict(raw.get("specs", {})).items()
        }
        last_time = {
            str(sid): (None if t is None else float(t))
            for sid, t in dict(raw.get("last_time_s", {})).items()
        }
        last_val = {str(sid): float(v) for sid, v in dict(raw.get("last_value", {})).items()}
        return cls(
            specs=specs,
            last_time_s=last_time,
            last_value=last_val,
            seed=int(raw.get("seed", 0)),
            repeat=int(raw.get("repeat", 0)),
            version=str(raw["version"]),
        )


@dataclass(frozen=True)
class JointNoiseBlock:
    """Samples, covariance and successor state produced by one advance."""

    samples: Mapping[str, np.ndarray]
    times_s: Mapping[str, tuple[float, ...]]
    channel_order: tuple[str, ...]
    covariance: np.ndarray
    source_ids: tuple[str, ...]
    state: JointNoiseState
    transitions: Mapping[str, Mapping[str, Any]]
    version: str = JOINT_NOISE_VERSION


def initialize_joint_noise(
    sources: Sequence[JointNoiseSourceSpec],
    *,
    seed: int = 0,
    repeat: int = 0,
) -> JointNoiseState:
    """Validate and initialize a joint-noise state."""
    specs: dict[str, JointNoiseSourceSpec] = {}
    last_time: dict[str, float | None] = {}
    last_val: dict[str, float] = {}
    for src in sources:
        if not isinstance(src, JointNoiseSourceSpec):
            raise JointNoiseError("sources 项必须是 JointNoiseSourceSpec")
        if src.source_id in specs:
            raise JointNoiseError(
                f"噪声源 {src.source_id!r} 配置冲突（重复定义）",
                code="duplicate_source_id",
            )
        specs[src.source_id] = src
        last_time[src.source_id] = None
        last_val[src.source_id] = src.mean
    return JointNoiseState(
        specs=specs,
        last_time_s=last_time,
        last_value=last_val,
        seed=int(seed),
        repeat=int(repeat),
    )


def _time_key(t_s: float) -> int:
    """Canonical integer picosecond key for stable event RNG addressing."""
    return int(round(float(t_s) * 1e12))


def _unique_sorted_times(values: Sequence[float], tol: float = 1e-15) -> list[float]:
    if not values:
        return []
    ordered = sorted(float(v) for v in values)
    out = [ordered[0]]
    for v in ordered[1:]:
        if abs(v - out[-1]) > tol * max(1.0, abs(v), abs(out[-1])):
            out.append(v)
    return out


def _lookup_time(mapping: Mapping[int, float], t_s: float) -> float:
    return mapping[_time_key(t_s)]


def advance_joint_noise(
    state: JointNoiseState,
    *,
    times_s: Mapping[str, Sequence[float]],
    source_ids: Sequence[str] | None = None,
    budget_bytes: int | None = None,
) -> JointNoiseBlock:
    """Advance shared correlated-memory noise sources across channel timestamps.

    Returns exact samples (invariant to channel declaration order and chunk
    boundaries), the exact joint covariance matrix ordered by
    ``[ch0 t0..t_{n0-1}, ch1 t0..t_{n1-1}, ...]``, transition metadata needed
    by linear-Gaussian inference, and the successor state.
    """
    if not isinstance(state, JointNoiseState):
        raise JointNoiseError("state 必须是 JointNoiseState")
    if source_ids is None:
        selected_ids = tuple(sorted(state.specs))
    else:
        selected_ids = tuple(dict.fromkeys(str(s) for s in source_ids))
        for sid in selected_ids:
            if sid not in state.specs:
                raise JointNoiseError(f"未知噪声源 {sid!r}", code="unknown_source_id")

    channel_order = tuple(str(ch) for ch in times_s)
    channel_times: dict[str, tuple[float, ...]] = {}
    for ch in channel_order:
        raw_t = [float(v) for v in times_s[ch]]
        if any(not math.isfinite(v) for v in raw_t):
            raise JointNoiseError(f"通道 {ch!r} 含非有限时间戳")
        channel_times[ch] = tuple(raw_t)

    # Check unit consistency across sources coupled to the same channel.
    channel_unit: dict[str, str] = {}
    for sid in selected_ids:
        sp = state.specs[sid]
        for ch in channel_order:
            if ch in sp.couplings:
                prev_u = channel_unit.get(ch)
                if prev_u is not None and prev_u != sp.unit:
                    raise JointNoiseError(
                        f"通道 {ch!r} 上的噪声源单位不一致：{prev_u} vs {sp.unit}",
                        code="incompatible_units",
                    )
                channel_unit[ch] = sp.unit

    # 1) Advance each shared source on the sorted unique physical timestamps.
    new_last_time = dict(state.last_time_s)
    new_last_val = dict(state.last_value)
    source_trajectories: dict[str, dict[int, float]] = {}
    transitions: dict[str, dict[str, Any]] = {}
    for sid in selected_ids:
        sp = state.specs[sid]
        req_times: list[float] = []
        for ch in channel_order:
            if ch in sp.couplings or ch in sp.independent_vars:
                req_times.extend(channel_times[ch])
        uniq = _unique_sorted_times(req_times)
        prev_t = state.last_time_s.get(sid)
        prev_x = float(state.last_value.get(sid, sp.mean))
        traj: dict[int, float] = {}
        first_a: float | None = None
        for t in uniq:
            tk = _time_key(t)
            rng = event_rng(
                state.seed,
                state.repeat,
                f"joint_noise:{sid}",
                EventKey(sid, "sample", tk, "z"),
            )
            z = float(rng.normal())
            if prev_t is None:
                val = sp.mean + math.sqrt(sp.variance) * z
                first_a = 0.0
            else:
                dt = t - prev_t
                if dt < -1e-15 * max(1.0, abs(t), abs(prev_t)):
                    raise JointNoiseError(
                        f"噪声源 {sid!r} 请求时刻 {t} s 早于上一状态 {prev_t} s",
                        code="time_regression",
                    )
                if abs(dt) <= 1e-15 * max(1.0, abs(t), abs(prev_t)):
                    val = prev_x
                    if first_a is None:
                        first_a = 1.0
                else:
                    a = sp.correlation(dt)
                    if first_a is None:
                        first_a = a
                    innov_std = math.sqrt(max(0.0, sp.variance * (1.0 - a * a)))
                    val = sp.mean + a * (prev_x - sp.mean) + innov_std * z
            traj[tk] = val
            prev_t = t
            prev_x = val
        new_last_time[sid] = prev_t
        new_last_val[sid] = prev_x
        source_trajectories[sid] = traj
        transitions[sid] = {
            "prev_time_s": state.last_time_s.get(sid),
            "last_time_s": prev_t,
            "first_decay": 0.0 if first_a is None else float(first_a),
            "rho_ref": sp.rho_ref,
            "ref_dt_s": sp.ref_dt_s,
            "variance": sp.variance,
            "noise_class": sp.noise_class,
        }

    # 2) Assemble per-channel samples (shared contributions + independent white noise).
    samples: dict[str, np.ndarray] = {}
    indep_var_by_channel: dict[str, float] = {}
    for ch in channel_order:
        ts = channel_times[ch]
        arr = np.zeros(len(ts), dtype=float)
        for sid in selected_ids:
            sp = state.specs[sid]
            g = float(sp.couplings.get(ch, 0.0))
            if g != 0.0:
                traj = source_trajectories[sid]
                for i, t in enumerate(ts):
                    arr[i] += g * _lookup_time(traj, t)
        indep_v = sum(float(state.specs[sid].independent_vars.get(ch, 0.0)) for sid in selected_ids)
        indep_var_by_channel[ch] = indep_v
        if indep_v > 0.0:
            std = math.sqrt(indep_v)
            for i, t in enumerate(ts):
                tk = _time_key(t)
                rng = event_rng(
                    state.seed,
                    state.repeat,
                    f"joint_noise_indep:{ch}",
                    EventKey(ch, "sample", tk, "e"),
                )
                arr[i] += std * float(rng.normal())
        samples[ch] = arr

    # 3) Build exact joint covariance matrix across all (channel, time) pairs.
    flat_times: list[float] = []
    flat_ch: list[str] = []
    for ch in channel_order:
        for t in channel_times[ch]:
            flat_times.append(t)
            flat_ch.append(ch)
    total = len(flat_times)
    if budget_bytes is not None and total > 0:
        needed = int(total) * int(total) * 8
        if needed > int(budget_bytes):
            raise JointNoiseError(
                f"联合噪声协方差需要 {needed} B，超过预算 {int(budget_bytes)} B",
                code="joint_noise_budget_exceeded",
            )
    cov = np.zeros((total, total), dtype=float)
    for sid in selected_ids:
        sp = state.specs[sid]
        g_vec = np.array([float(sp.couplings.get(ch, 0.0)) for ch in flat_ch], dtype=float)
        if not np.any(g_vec != 0.0):
            continue
        for i in range(total):
            if g_vec[i] == 0.0:
                continue
            for j in range(i, total):
                if g_vec[j] == 0.0:
                    continue
                c = (
                    g_vec[i]
                    * g_vec[j]
                    * sp.variance
                    * sp.correlation(flat_times[i] - flat_times[j])
                )
                cov[i, j] += c
                if j != i:
                    cov[j, i] += c
    for i, ch in enumerate(flat_ch):
        cov[i, i] += indep_var_by_channel[ch]
    cov = 0.5 * (cov + cov.T)
    if total > 0 and float(np.min(np.linalg.eigvalsh(cov))) < -1e-10:
        raise JointNoiseError("构造的联合噪声协方差非半正定", code="non_psd_covariance")

    new_state = JointNoiseState(
        specs=dict(state.specs),
        last_time_s=new_last_time,
        last_value=new_last_val,
        seed=state.seed,
        repeat=state.repeat,
        version=state.version,
    )
    return JointNoiseBlock(
        samples=samples,
        times_s=channel_times,
        channel_order=channel_order,
        covariance=cov,
        source_ids=selected_ids,
        state=new_state,
        transitions=transitions,
    )


def windowed_noise_covariance(
    noise_cov: np.ndarray,
    *,
    filter_matrices: Mapping[str, np.ndarray],
    window_weights: Mapping[str, np.ndarray],
    channel_order: Sequence[str],
) -> np.ndarray:
    """Propagate a joint sample-level noise covariance through filters and windows."""
    cov = np.asarray(noise_cov, dtype=float)
    blocks_m: list[np.ndarray] = []
    col_sizes: list[int] = []
    for ch in channel_order:
        H = np.asarray(filter_matrices[ch], dtype=float)
        W = np.asarray(window_weights[ch], dtype=float)
        M = W @ H
        blocks_m.append(M)
        col_sizes.append(int(M.shape[1]))
    total_cols = sum(col_sizes)
    total_rows = sum(int(m.shape[0]) for m in blocks_m)
    if cov.shape != (total_cols, total_cols):
        raise JointNoiseError(f"noise_cov 形状 {cov.shape} 与通道总样本数 {total_cols} 不匹配")
    M_full = np.zeros((total_rows, total_cols), dtype=float)
    r0 = 0
    c0 = 0
    for m in blocks_m:
        rn, cn = m.shape
        M_full[r0 : r0 + rn, c0 : c0 + cn] = m
        r0 += rn
        c0 += cn
    out = M_full @ cov @ M_full.T
    return np.asarray(0.5 * (out + out.T), dtype=float)
