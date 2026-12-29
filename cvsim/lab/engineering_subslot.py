"""P9 Task D/E: causal, incremental sub-slot execution engine for Lab.

Implements a single physical-time frontier state machine shared by both
:func:`advance_subslot_event` (one atomic physical milestone per call) and
:func:`advance_subslot_slot` (loops the exact same frontier stepper until the
slot closes at ``t1``).

Key invariants (fixing R1-R4 and S1-S3):
- No whole-slot precomputation and no mutable ``final_subslot_state`` cache:
  ``in_slot`` stores *only* committed prefix samples, committed phase history,
  currently sealed windows and currently effective controls.
- Same-branch positive-delay feedback (e.g. HD1 early window driving its own
  upstream PM1 at 18 ns) works naturally because samples at ``t >= t_eff`` have
  not been generated yet when the drive takes effect.
- Causal lower-triangular Cholesky sampling uses the exact full-slot covariance
  ``Sigma[i, j] = 0.5 * n * delta_ij + q_i^T (V_src - 0.5 I_2) q_j`` so prefix
  samples never depend on future phases or future random draws.
- The streaming linear-Gaussian visible posterior shares the exact per-sample
  ``(mu_u, Sigma_u)`` from the actual piecewise phase trajectory with zero
  ``first_mean``/``slot_anchor`` placeholders.
- Zero-delay feedback cycles are explicitly rejected rather than broken by an
  arbitrary channel ordering.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from cvsim.tdm.digitizer import (
    AdcSpec,
    Calibration,
    SampleBlock,
    WindowSpec,
    digitize,
    extract_windows,
)
from cvsim.tdm.errors import TdmError
from cvsim.tdm.field_projection import project_piecewise_phase
from cvsim.tdm.joint_noise import (
    JointNoiseSourceSpec,
    JointNoiseState,
    advance_joint_noise,
    initialize_joint_noise,
)
from cvsim.tdm.measurement import event_rng
from cvsim.tdm.network import EventKey
from cvsim.tdm.reference_field import propagate_reference
from cvsim.tdm.response import advance_response, initialize_response
from cvsim.tdm.stream_visible import (
    VisibleStreamState,
    advance_visible_stream,
    initialize_visible_stream,
)
from cvsim.tdm.subslot import DEFAULT_MAX_SUBSLOT_SEGMENTS
from cvsim.tdm.timebase import sample_times
from cvsim.tdm.window_control import make_window_event, schedule_window_control

SUBSLOT_RUNTIME_VERSION = "subslot_runtime_v1"
IN_SLOT_VERSION = "subslot_in_slot_v2"
MAX_RETAINED_SEGMENT_SLOTS = 16
MAX_RETAINED_CONTROL_LOG = MAX_RETAINED_SEGMENT_SLOTS * 4
MAX_RETAINED_DELIVERED_IDS = MAX_RETAINED_SEGMENT_SLOTS * 4
MAX_RETAINED_VISIBLE_LOG = MAX_RETAINED_SEGMENT_SLOTS * 2

_REQUIRED_SUBSLOT_FIELDS = (
    "version",
    "config_identity",
    "joint_noise_state",
    "visible_stream_state",
    "visible_meta",
    "pending_windows",
    "pending_controls",
    "delivered_window_ids",
    "held_phase_increments",
    "control_log",
    "slot_phase_segments",
    "last_slot_done",
)

_REQUIRED_IN_SLOT_FIELDS = (
    "version",
    "config_identity",
    "slot",
    "t0",
    "t1",
    "current_time_s",
    "event_seq",
    "phase_cursor",
    "sample_cursor",
    "channel_norm_prefix",
    "channel_mu_prefix",
    "channel_q_prefix",
    "channel_resp_state",
    "channel_phys_prefix",
    "channel_codes_prefix",
    "channel_sat_prefix",
    "channel_missing_prefix",
    "sealed_windows",
    "emitted_events",
    "segment_bounds",
    "segment_phases",
    "applied_control_ids",
    "applied_control_events",
    "delivered_windows_slot",
    "ch_event_records",
    "computed_control_ids",
)


class SubslotLabError(TdmError):
    """Structured error raised by the Lab sub-slot execution path."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "subslot_lab_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


def has_subslot_config(run: Any) -> bool:
    """Return True only when an engineering run opts into P9 sub-slot features."""
    if run is None:
        return False
    signal_plan = getattr(run, "signal_plan", None)
    if signal_plan is not None:
        for target in getattr(signal_plan, "control_targets", ()) or ():
            if isinstance(target, Mapping) and str(target.get("hold", "slot_hold")) == "event_hold":
                return True
    spec = getattr(run, "spec", None)
    raw = getattr(spec, "raw", None) if spec is not None else None
    if isinstance(raw, Mapping):
        sub_cfg = raw.get("subslot")
        if isinstance(sub_cfg, Mapping) and bool(sub_cfg.get("enabled", False)):
            return True
    return False


def _joint_noise_specs(run: Any) -> list[JointNoiseSourceSpec]:
    spec = getattr(run, "spec", None)
    raw = getattr(spec, "raw", None) if spec is not None else None
    if not isinstance(raw, Mapping):
        return []
    entries = raw.get("joint_noise")
    if not isinstance(entries, (list, tuple)):
        return []
    return [JointNoiseSourceSpec.from_dict(item) for item in entries]


def _subslot_config(run: Any) -> dict[str, Any]:
    """Parse and strictly validate optional ``engineering.subslot`` budget/policy options."""
    spec = getattr(run, "spec", None)
    raw = getattr(spec, "raw", None) if spec is not None else None
    sub_cfg = raw.get("subslot") if isinstance(raw, Mapping) else None
    if sub_cfg is None:
        return {
            "max_segments": DEFAULT_MAX_SUBSLOT_SEGMENTS,
            "max_events": None,
            "retain_segments": MAX_RETAINED_SEGMENT_SLOTS,
            "visible_posterior": True,
        }
    if not isinstance(sub_cfg, Mapping):
        raise SubslotLabError("engineering.subslot 必须是对象", code="invalid_subslot_config")
    max_seg = sub_cfg.get("max_segments", DEFAULT_MAX_SUBSLOT_SEGMENTS)
    if isinstance(max_seg, bool) or not isinstance(max_seg, int) or max_seg < 1:
        raise SubslotLabError(
            f"engineering.subslot.max_segments 必须是正整数，收到 {max_seg!r}",
            code="invalid_subslot_config",
        )
    max_ev = sub_cfg.get("max_events")
    if max_ev is not None and (
        isinstance(max_ev, bool) or not isinstance(max_ev, int) or max_ev < 1
    ):
        raise SubslotLabError(
            f"engineering.subslot.max_events 必须是正整数，收到 {max_ev!r}",
            code="invalid_subslot_config",
        )
    retain_seg = sub_cfg.get("retain_segments", MAX_RETAINED_SEGMENT_SLOTS)
    if isinstance(retain_seg, bool) or not isinstance(retain_seg, int) or retain_seg < 1:
        raise SubslotLabError(
            f"engineering.subslot.retain_segments 必须是正整数，收到 {retain_seg!r}",
            code="invalid_subslot_config",
        )
    vis_post = sub_cfg.get("visible_posterior", True)
    if not isinstance(vis_post, bool):
        raise SubslotLabError(
            f"engineering.subslot.visible_posterior 必须是布尔值，收到 {vis_post!r}",
            code="invalid_subslot_config",
        )
    return {
        "max_segments": int(max_seg),
        "max_events": int(max_ev) if max_ev is not None else None,
        "retain_segments": int(retain_seg),
        "visible_posterior": bool(vis_post),
    }


def _max_segments(run: Any) -> int:
    return int(_subslot_config(run)["max_segments"])


def _budget_bytes(run: Any) -> int:
    settings = getattr(getattr(run, "prepared", None), "settings", None)
    if isinstance(settings, Mapping) and settings.get("budget_bytes") is not None:
        return int(settings["budget_bytes"])
    return 67_108_864


def _check_dense_alloc_budget(run: Any, n: int, label: str) -> None:
    if n <= 0:
        return
    needed = int(n) * int(n) * 8
    limit = _budget_bytes(run)
    if needed > limit:
        raise SubslotLabError(
            f"{label} 需要稠密矩阵 {needed} B，超过预算 {limit} B",
            code="subslot_budget_exceeded",
            details={"needed_bytes": needed, "budget_bytes": limit, "n": int(n)},
        )


def _check_zero_delay_cycles(
    zero_edges: Sequence[tuple[str, str]],
    chains: Mapping[str, Sequence[str]],
) -> None:
    """Detect both self-loops and multi-hop zero-delay feedback cycles via DFS."""
    if not zero_edges:
        return
    # Map optical instance -> receiver channels that depend on it.
    inst_to_receivers: dict[str, set[str]] = {}
    for ch_id, chain in chains.items():
        for node in chain:
            inst_to_receivers.setdefault(str(node), set()).add(str(ch_id))
    adj: dict[str, set[str]] = {}
    for src_ch, target_inst in zero_edges:
        for dst_ch in inst_to_receivers.get(str(target_inst), ()):
            adj.setdefault(str(src_ch), set()).add(str(dst_ch))
    visiting: set[str] = set()
    visited: set[str] = set()

    def _dfs(node: str) -> None:
        visiting.add(node)
        for nxt in sorted(adj.get(node, ())):
            if nxt in visiting:
                raise SubslotLabError(
                    f"检测到零时延反馈环：{node} -> {nxt}",
                    code="zero_delay_cycle",
                    details={"from": node, "to": nxt},
                )
            if nxt not in visited:
                _dfs(nxt)
        visiting.remove(node)
        visited.add(node)

    for node in sorted(adj):
        if node not in visited:
            _dfs(node)


def _build_optical_graph(
    run: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[tuple[str, str]]]]:
    design = run.prepared.design
    instances = {str(item["id"]): dict(item) for item in design.instances}
    incoming: dict[str, list[tuple[str, str]]] = {}
    for conn in design.connections:
        src_id = str(conn["source"][0])
        src_port = str(conn["source"][1])
        dst_id = str(conn["target"][0])
        incoming.setdefault(dst_id, []).append((src_id, src_port))
    return instances, incoming


def _chain_upstream_to_source(
    receiver_id: str,
    instances: Mapping[str, Mapping[str, Any]],
    incoming: Mapping[str, Sequence[tuple[str, str]]],
) -> list[str]:
    """Return optical chain ``[source, ..., phase_shifters..., receiver]``."""
    chain: list[str] = []
    cur = receiver_id
    seen: set[str] = set()
    while True:
        if cur in seen:
            raise SubslotLabError(
                f"接收链 {receiver_id} 的上游光路存在环：{cur}",
                code="unsupported_subslot_topology",
                details={"device": cur, "receiver": receiver_id},
            )
        seen.add(cur)
        chain.append(cur)
        prevs = incoming.get(cur, [])
        if not prevs:
            break
        if len(prevs) > 1:
            raise SubslotLabError(
                f"槽内分段当前仅支持单输入直通支路，节点 {cur} 有多路输入",
                code="unsupported_subslot_topology",
                details={"device": cur, "receiver": receiver_id},
            )
        cur = prevs[0][0]
    chain.reverse()
    return chain


def _source_coherent_alpha(inst: Mapping[str, Any]) -> complex:
    kind = str(inst.get("kind", "vacuum"))
    params = inst.get("params", {}) or {}
    if kind == "vacuum":
        return 0.0 + 0.0j
    if kind == "coherent":
        alpha = params.get("alpha", [0.0, 0.0])
        if isinstance(alpha, complex):
            return alpha
        if isinstance(alpha, (list, tuple)) and len(alpha) == 2:
            return complex(float(alpha[0]), float(alpha[1]))
        return complex(float(alpha), 0.0)
    if kind == "squeezed":
        return 0.0 + 0.0j
    raise SubslotLabError(
        f"槽内分段暂不支持源器件类型 {kind!r}（{inst.get('id')}）",
        code="unsupported_subslot_topology",
        details={"device": str(inst.get("id", "")), "kind": kind},
    )


def _source_quadrature_cov(inst: Mapping[str, Any]) -> np.ndarray:
    kind = str(inst.get("kind", "vacuum"))
    params = inst.get("params", {}) or {}
    if kind == "squeezed":
        r = float(params.get("r", 0.0))
        phi = float(params.get("phi", 0.0))
        base = 0.5 * np.diag([math.exp(-2.0 * r), math.exp(2.0 * r)])
        c, s = math.cos(phi / 2.0), math.sin(phi / 2.0)
        R = np.array([[c, -s], [s, c]], dtype=float)
        return np.asarray(R @ base @ R.T, dtype=float)
    return 0.5 * np.eye(2, dtype=float)


def validate_subslot_topology(run: Any) -> dict[str, list[str]]:
    """Validate that all receivers in a sub-slot run have supported linear chains."""
    instances, incoming = _build_optical_graph(run)
    chains: dict[str, list[str]] = {}
    for cid in sorted(run.channels):
        chain = _chain_upstream_to_source(cid, instances, incoming)
        _source_coherent_alpha(instances[chain[0]])
        for node_id in chain[1:-1]:
            kind = str(instances[node_id].get("kind"))
            if kind not in ("phase", "loss"):
                raise SubslotLabError(
                    f"槽内分段暂不支持中间器件 {kind!r}（{node_id}）",
                    code="unsupported_subslot_topology",
                    details={"device": node_id, "kind": kind, "receiver": cid},
                )
        chains[cid] = chain
    return chains


def _is_hidden_random_lo_drift(
    drift_sources: Sequence[Any],
    process_state: Any | None,
) -> bool:
    """Return True if any bound drift source introduces hidden stochastic LO phase noise.

    Deterministic processes (``fixed``, ``none``, ``zero``, ``trajectory``, or
    zero-noise ``ar1`` / ``independent``) and zero-weight bindings remain exact
    linear-Gaussian. Unknown sources/kinds remain conservatively unavailable.
    """
    if not drift_sources:
        return False
    proc_map: dict[str, Mapping[str, Any]] = {}
    if process_state is not None:
        spec = getattr(process_state, "spec", None)
        if isinstance(spec, Mapping):
            for proc in spec.get("processes", ()) or ():
                if isinstance(proc, Mapping) and proc.get("id") is not None:
                    proc_map[str(proc["id"])] = proc
    for entry in drift_sources:
        if not isinstance(entry, Mapping):
            return True
        terms = entry.get("terms")
        if not terms:
            # Static/unstructured drift record without process metadata: treat conservatively.
            return True
        for term in terms:
            if not isinstance(term, Mapping):
                return True
            if abs(float(term.get("weight", 0.0))) == 0.0:
                continue
            proc_id = str(term.get("process", ""))
            pspec = proc_map.get(proc_id)
            if pspec is None:
                return True
            kind = str(pspec.get("kind", "")).lower()
            if kind == "ar1":
                if (
                    float(pspec.get("sigma", 0.0)) > 0.0
                    or float(pspec.get("initial_std", 0.0)) > 0.0
                ):
                    return True
            elif kind == "independent":
                if float(pspec.get("sigma", pspec.get("std", 0.0))) > 0.0:
                    return True
            elif kind in ("fixed", "none", "zero", "trajectory"):
                continue
            else:
                return True
    return False


def _resolve_lo_refs(
    run: Any,
    slot: int,
    process_state: Any | None = None,
    explicit: Mapping[str, float] | None = None,
) -> tuple[dict[str, float], dict[str, bool]]:
    """Return ``(lo_phases, hidden_drift_flags)`` from runtime reference propagation."""
    if explicit is not None:
        return (
            {cid: float(explicit.get(cid, 0.0)) for cid in sorted(run.channels)},
            dict.fromkeys(sorted(run.channels), False),
        )
    period_s = float(run.channels[run.primary].run_plan.slot_period_s)
    receiver_lo_overrides: dict[str, dict[str, Any]] = {}
    spec = getattr(run, "spec", None)
    receivers_raw = getattr(spec, "receivers", {}) if spec is not None else {}
    for cid, chain_raw in dict(receivers_raw or {}).items():
        if isinstance(chain_raw, Mapping) and isinstance(chain_raw.get("lo"), Mapping):
            receiver_lo_overrides[str(cid)] = copy.deepcopy(dict(chain_raw["lo"]))
    lo_cfg = dict(getattr(spec, "lo", {}) or {}) if spec is not None else {}
    signal_plan = getattr(run, "signal_plan", None)
    refs: dict[str, Any] = {}
    if signal_plan is not None:
        try:
            refs = propagate_reference(
                signal_plan,
                int(slot),
                process_state,
                lo_config=lo_cfg,
                legacy_receivers=sorted(run.channels),
                receiver_configs=receiver_lo_overrides,
                period_s=period_s,
            )
        except TdmError as exc:
            raise SubslotLabError(
                f"参考场传播失败（槽 {slot}）：{exc}",
                code="reference_propagation_failed",
                details={"slot": int(slot)},
            ) from exc
    out_phase: dict[str, float] = {}
    out_drift: dict[str, bool] = {}
    for cid in sorted(run.channels):
        ref = refs.get(cid)
        if ref is None:
            ref = getattr(run.channels[cid], "reference_field", None)
        out_phase[cid] = float(getattr(ref, "phase", 0.0)) if ref is not None else 0.0
        drift_sources = getattr(ref, "drift_sources", ()) if ref is not None else ()
        out_drift[cid] = _is_hidden_random_lo_drift(drift_sources, process_state)
    return out_phase, out_drift


def resolve_lo_phases(
    run: Any,
    slot: int,
    process_state: Any | None = None,
    explicit: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Resolve effective per-channel LO phases from reference propagation."""
    phases, _drift = _resolve_lo_refs(run, slot, process_state=process_state, explicit=explicit)
    return phases


def _eval_chain_state(
    chain: Sequence[str],
    instances: Mapping[str, Mapping[str, Any]],
    phase_overrides: Mapping[str, float],
    lo_phase: float = 0.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float, float]:
    """Return ``(rbar_src, V_src, q_eff, mean, var)`` for one linear chain."""
    src = instances[chain[0]]
    alpha = _source_coherent_alpha(src)
    V = _source_quadrature_cov(src)
    total_phase = 0.0
    for node_id in chain[1:-1]:
        inst = instances[node_id]
        kind = str(inst.get("kind"))
        params = inst.get("params", {}) or {}
        if kind == "phase":
            theta = float(params.get("theta", 0.0)) + float(
                phase_overrides.get(f"{node_id}.theta", 0.0)
            )
            total_phase += theta
        elif kind == "loss":
            t = float(params.get("T", 1.0))
            alpha *= math.sqrt(t)
            V = t * V + 0.5 * (1.0 - t) * np.eye(2, dtype=float)
        else:
            raise SubslotLabError(
                f"槽内分段暂不支持中间器件 {kind!r}（{node_id}）",
                code="unsupported_subslot_topology",
                details={"device": node_id, "kind": kind},
            )
    hd = instances[chain[-1]]
    phi_set = float((hd.get("params") or {}).get("phi", 0.0))
    phi_eff = phi_set + float(lo_phase) - total_phase
    rbar_src = np.array([math.sqrt(2.0) * alpha.real, math.sqrt(2.0) * alpha.imag], dtype=float)
    q_eff = np.array([math.cos(phi_eff), math.sin(phi_eff)], dtype=float)
    mean = float(q_eff @ rbar_src)
    var = float(q_eff @ V @ q_eff)
    return rbar_src, 0.5 * (V + V.T), q_eff, mean, max(0.0, var)


def _eval_chain_quadrature(
    chain: Sequence[str],
    instances: Mapping[str, Mapping[str, Any]],
    phase_overrides: Mapping[str, float],
    lo_phase: float = 0.0,
) -> tuple[float, float]:
    """Compatibility wrapper returning ``(mean, var)`` for one linear chain."""
    _rbar, _V, _q, mean, var = _eval_chain_state(chain, instances, phase_overrides, lo_phase)
    return mean, var


def _response_filter_pole(channel: Any) -> float:
    plan = channel.response_plan
    assert plan is not None
    if plan.kind == "single_pole" and plan.pole is not None and float(plan.pole) > 0.0:
        return float(plan.pole)
    return 0.0


def _response_filter_matrices(
    channel: Any, n: int, *, budget_bytes: int | None = None
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float, float]:
    """Build exact linear filter matrices for one channel over ``n`` samples."""
    plan = channel.response_plan
    assert plan is not None
    if n == 0:
        return (
            np.zeros((0, 0), dtype=float),
            np.zeros(0, dtype=float),
            np.zeros(0, dtype=float),
            1.0,
            0.0,
        )
    if budget_bytes is not None:
        needed = int(n) * int(n) * 8
        if needed > int(budget_bytes):
            raise SubslotLabError(
                f"response[{getattr(channel, 'name', '')}] 滤波矩阵需要 {needed} B，"
                f"超过预算 {int(budget_bytes)} B",
                code="subslot_budget_exceeded",
                details={
                    "needed_bytes": needed,
                    "budget_bytes": int(budget_bytes),
                    "n": int(n),
                },
            )
    if plan.kind == "single_pole" and plan.pole is not None and float(plan.pole) > 0.0:
        a = float(plan.pole)
        dc = float(plan.dc_gain)
        b = (1.0 - a) * dc
        H: np.ndarray = np.zeros((n, n), dtype=float)
        h_tail = np.zeros(n, dtype=float)
        for k in range(n):
            h_tail[k] = a ** (k + 1)
            for j in range(k + 1):
                H[k, j] = b * (a ** (k - j))
        return H, h_tail, H[-1, :].copy(), float(a**n), a
    dc = float(plan.dc_gain) if plan.kind == "identity" else float(getattr(plan, "dc_gain", 1.0))
    H = dc * np.eye(n, dtype=float)
    return H, np.zeros(n, dtype=float), np.zeros(n, dtype=float), 0.0, 0.0


def _templates_for_channel(run: Any, cid: str) -> list[dict[str, Any]]:
    signal_plan = getattr(run, "signal_plan", None)
    if signal_plan is not None:
        for src in getattr(signal_plan, "window_sources", ()) or ():
            if isinstance(src, Mapping) and str(src.get("channel")) == cid:
                return [copy.deepcopy(dict(w)) for w in src.get("windows", ()) or ()]
    return [copy.deepcopy(dict(w)) for w in (run.spec.windows or ())]


def _build_binding_tables(
    run: Any,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], set[str]]:
    bindings_by_source: dict[tuple[str, str], list[dict[str, Any]]] = {}
    target_instances: set[str] = set()
    signal_plan = getattr(run, "signal_plan", None)
    if signal_plan is not None:
        for b in getattr(signal_plan, "window_control_bindings", ()) or ():
            if isinstance(b, Mapping):
                ch_k = str(b.get("channel", ""))
                wn_k = str(b.get("window_name", ""))
                bindings_by_source.setdefault((ch_k, wn_k), []).append(copy.deepcopy(dict(b)))
                if b.get("physical_leaf"):
                    target_instances.add(str(b["physical_leaf"]))
    for items in bindings_by_source.values():
        items.sort(
            key=lambda b: (
                str(b.get("binding_id", "")),
                str(b.get("physical_leaf", "")),
                str(b.get("param", "")),
            )
        )
    return bindings_by_source, target_instances


def _schedule_control_for_window(
    ev_dict: Mapping[str, Any],
    binding: Mapping[str, Any],
    *,
    period_s: float,
    issuance_slot: int,
    control_policy: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    from cvsim.tdm.policy import policy_fingerprint, resolve_policy_gain_offset

    b_sched = copy.deepcopy(dict(binding))
    b_sched.setdefault("period_s", period_s)
    bid = str(b_sched.get("binding_id"))
    per_b = copy.deepcopy(dict(ev_dict))
    per_b["binding_id"] = bid
    per_b["binding_ids"] = [bid]
    per_b["triggers_control"] = bool(ev_dict.get("valid", False))
    policy_override: dict[str, Any] | None = None
    if control_policy is not None:
        overlay = resolve_policy_gain_offset(
            control_policy,
            str(b_sched.get("physical_leaf", "")),
            str(b_sched.get("param", "theta")),
            int(issuance_slot),
        )
        if overlay is not None:
            policy_override = {
                "gain": float(overlay[0]),
                "offset": float(overlay[1]),
                "policy_version": policy_fingerprint(control_policy),
            }
    sc = schedule_window_control(b_sched, per_b, policy_override, issuance_slot=int(issuance_slot))
    if sc is None:
        return None
    ctrl_dict = sc.to_dict()
    ctrl_dict["effective_s"] = float(sc.earliest_effective_s)
    return ctrl_dict


def _initial_subslot_state(run: Any) -> dict[str, Any]:
    specs = _joint_noise_specs(run)
    jn_state: dict[str, Any] | None = None
    if specs:
        seed = int(run.prepared.settings.get("seed", 0))
        repeat = int(run.prepared.settings.get("repeat", 0))
        jn_state = initialize_joint_noise(specs, seed=seed, repeat=repeat).to_dict()
    return {
        "version": SUBSLOT_RUNTIME_VERSION,
        "config_identity": str(run.identity),
        "joint_noise_state": jn_state,
        "visible_stream_state": None,
        "visible_meta": {
            "noise_last_t": {},
            "obs_mode_deps": {},
            "tail_ids": {},
            "noise_ids": {},
        },
        "pending_windows": [],
        "pending_controls": [],
        "delivered_window_ids": [],
        "computed_control_ids": [],
        "applied_control_ids": [],
        "held_phase_increments": {},
        "control_log": [],
        "slot_phase_segments": {},
        "last_slot_done": -1,
        "in_slot": None,
    }


def _validate_in_slot_state(
    run: Any,
    in_slot_raw: Any,
    *,
    slot: int,
    t0: float,
    t1: float,
    grids: Mapping[str, Any],
) -> dict[str, Any]:
    """Strictly validate an in-progress sub-slot prefix state (no future caches allowed)."""
    if not isinstance(in_slot_raw, Mapping):
        raise SubslotLabError("in_slot 状态必须是对象", code="corrupted_subslot_state")
    if "final_subslot_state" in in_slot_raw:
        raise SubslotLabError(
            "检测到非法的未来缓存字段 final_subslot_state",
            code="corrupted_subslot_state",
        )
    allowed = set(_REQUIRED_IN_SLOT_FIELDS)
    unknown = set(in_slot_raw.keys()) - allowed
    if unknown:
        raise SubslotLabError(
            f"in_slot 状态含未知字段：{sorted(unknown)}",
            code="corrupted_subslot_state",
        )
    missing = [k for k in _REQUIRED_IN_SLOT_FIELDS if k not in in_slot_raw]
    if missing:
        raise SubslotLabError(
            f"in_slot 状态缺少必需字段：{missing}",
            code="incomplete_subslot_state",
        )
    in_slot = copy.deepcopy(dict(in_slot_raw))
    if in_slot.get("version") != IN_SLOT_VERSION:
        raise SubslotLabError(
            f"不支持的在途状态版本 {in_slot.get('version')!r}",
            code="unsupported_subslot_state_version",
        )
    if in_slot.get("config_identity") != str(run.identity):
        raise SubslotLabError(
            "in_slot 模型身份与当前准备运行不一致",
            code="subslot_config_mismatch",
        )
    if int(in_slot["slot"]) != int(slot):
        raise SubslotLabError(
            f"in_slot 槽号 {in_slot['slot']} 与目标槽 {slot} 不一致",
            code="subslot_cursor_gap",
        )
    cur_t = float(in_slot["current_time_s"])
    if not math.isfinite(cur_t) or cur_t < t0 - 1e-15 or cur_t > t1 + 1e-15:
        raise SubslotLabError(
            f"in_slot current_time_s={cur_t} 越界或非有限",
            code="corrupted_subslot_state",
        )
    seq = int(in_slot["event_seq"])
    if seq < 0:
        raise SubslotLabError("in_slot event_seq 为负", code="corrupted_subslot_state")
    for k, v in dict(in_slot["phase_cursor"]).items():
        if not math.isfinite(float(v)):
            raise SubslotLabError(f"phase_cursor[{k}] 非有限", code="corrupted_subslot_state")
    for cid in sorted(run.channels):
        n_c = int(grids[cid].count)
        sc = int(in_slot["sample_cursor"].get(cid, -1))
        if sc < 0 or sc > n_c:
            raise SubslotLabError(
                f"sample_cursor[{cid}]={sc} 越界 [0, {n_c}]",
                code="corrupted_subslot_state",
            )
        for field_name in (
            "channel_norm_prefix",
            "channel_mu_prefix",
            "channel_q_prefix",
            "channel_phys_prefix",
            "channel_codes_prefix",
            "channel_sat_prefix",
            "channel_missing_prefix",
        ):
            arr = in_slot[field_name].get(cid)
            if not isinstance(arr, list) or len(arr) != sc:
                raise SubslotLabError(
                    f"in_slot.{field_name}[{cid}] 长度与 sample_cursor 不一致",
                    code="corrupted_subslot_state",
                )
        for val in in_slot["channel_norm_prefix"][cid]:
            if not math.isfinite(float(val)):
                raise SubslotLabError(
                    f"channel_norm_prefix[{cid}] 含非有限值",
                    code="corrupted_subslot_state",
                )
    return in_slot


def _validate_and_load_subslot_state(run: Any, eng_state: Any, slot: int) -> dict[str, Any]:
    raw_sub = getattr(eng_state, "subslot_state", None)
    has_prior_progress = (
        int(slot) > 0
        or int(getattr(getattr(eng_state, "state", None), "slot", 0)) > 0
        or any(
            int(getattr(p, "slot", -1)) >= 0
            for p in (getattr(eng_state, "progress", {}) or {}).values()
        )
    )
    if raw_sub is None:
        if has_prior_progress:
            raise SubslotLabError(
                f"槽 {slot} 推进前缺少 subslot_state 检查点状态，拒绝静默重置",
                code="missing_subslot_state",
                details={"slot": int(slot)},
            )
        return _initial_subslot_state(run)
    if not isinstance(raw_sub, Mapping):
        raise SubslotLabError("subslot_state 必须是对象", code="corrupted_subslot_state")
    sub = copy.deepcopy(dict(raw_sub))
    if sub.get("version") != SUBSLOT_RUNTIME_VERSION:
        raise SubslotLabError(
            f"不支持的槽内运行状态版本 {sub.get('version')!r}",
            code="unsupported_subslot_state_version",
        )
    missing_fields = [k for k in _REQUIRED_SUBSLOT_FIELDS if k not in sub]
    if missing_fields:
        raise SubslotLabError(
            f"subslot_state 缺少必需字段：{missing_fields}",
            code="incomplete_subslot_state",
            details={"missing": missing_fields},
        )
    stored_id = sub.get("config_identity")
    if stored_id != str(run.identity):
        raise SubslotLabError(
            "subslot_state 模型身份与当前准备运行不一致",
            code="subslot_config_mismatch",
            details={"stored": stored_id, "expected": str(run.identity)},
        )
    last_done = int(sub["last_slot_done"])
    if last_done >= int(slot):
        raise SubslotLabError(
            f"槽 {slot} 已在槽内调度中提交，拒绝重复推进",
            code="slot_already_committed",
        )
    if last_done != int(slot) - 1:
        raise SubslotLabError(
            f"subslot_state 游标不连续：期望 last_slot_done={slot - 1}，收到 {last_done}",
            code="subslot_cursor_gap",
            details={"last_slot_done": last_done, "slot": int(slot)},
        )
    jn_specs = _joint_noise_specs(run)
    if jn_specs:
        if sub.get("joint_noise_state") is None:
            raise SubslotLabError(
                "配置了 joint_noise，但 subslot_state.joint_noise_state 缺失",
                code="missing_joint_noise_state",
            )
        JointNoiseState.from_dict(sub["joint_noise_state"])
    if int(slot) > 0 and bool(_subslot_config(run)["visible_posterior"]):
        if sub.get("visible_stream_state") is None:
            raise SubslotLabError(
                f"槽 {slot} 推进前缺少 visible_stream_state 状态",
                code="missing_visible_stream_state",
            )
        vchk = VisibleStreamState.from_dict(sub["visible_stream_state"])
        if vchk.cov.size and float(np.min(np.linalg.eigvalsh(vchk.cov))) < -1e-9:
            raise SubslotLabError(
                "visible_stream_state 协方差非半正定",
                code="non_psd_covariance",
            )
    if not isinstance(sub["pending_windows"], list) or not isinstance(
        sub["pending_controls"], list
    ):
        raise SubslotLabError(
            "pending_windows/pending_controls 必须是列表", code="corrupted_subslot_state"
        )
    for pw in sub["pending_windows"]:
        if not isinstance(pw, Mapping) or "event_dict" not in pw or "available_s" not in pw:
            raise SubslotLabError("pending_windows 条目损坏", code="corrupted_subslot_state")
        if not math.isfinite(float(pw["available_s"])):
            raise SubslotLabError(
                "pending_windows.available_s 非有限", code="corrupted_subslot_state"
            )
    for pc in sub["pending_controls"]:
        if not isinstance(pc, Mapping) or "control_id" not in pc or "effective_s" not in pc:
            raise SubslotLabError("pending_controls 条目损坏", code="corrupted_subslot_state")
        if not math.isfinite(float(pc["effective_s"])):
            raise SubslotLabError(
                "pending_controls.effective_s 非有限", code="corrupted_subslot_state"
            )
    return sub


def _init_in_slot_state(
    run: Any, eng_state: Any, sub: dict[str, Any], slot: int, t0: float, t1: float
) -> dict[str, Any]:
    from cvsim.lab.engineering_run import ChannelProgress, _response_to_dict

    channels_sorted = sorted(run.channels)
    resp_states: dict[str, Any] = {}
    for cid in channels_sorted:
        ch = run.channels[cid]
        prog = eng_state.progress.get(cid) or ChannelProgress()
        rs = prog.response_state or initialize_response(ch.response_plan, 1)
        resp_states[cid] = _response_to_dict(rs)
    held = {str(k): float(v) for k, v in dict(sub.get("held_phase_increments", {})).items()}
    return {
        "version": IN_SLOT_VERSION,
        "config_identity": str(run.identity),
        "slot": int(slot),
        "t0": float(t0),
        "t1": float(t1),
        "current_time_s": float(t0),
        "event_seq": 0,
        "phase_cursor": dict(held),
        "sample_cursor": dict.fromkeys(channels_sorted, 0),
        "channel_norm_prefix": {cid: [] for cid in channels_sorted},
        "channel_mu_prefix": {cid: [] for cid in channels_sorted},
        "channel_q_prefix": {cid: [] for cid in channels_sorted},
        "channel_resp_state": resp_states,
        "channel_phys_prefix": {cid: [] for cid in channels_sorted},
        "channel_codes_prefix": {cid: [] for cid in channels_sorted},
        "channel_sat_prefix": {cid: [] for cid in channels_sorted},
        "channel_missing_prefix": {cid: [] for cid in channels_sorted},
        "sealed_windows": [],
        "emitted_events": [],
        "segment_bounds": [float(t0)],
        "segment_phases": [dict(held)],
        "applied_control_ids": [],
        "applied_control_events": [],
        "delivered_windows_slot": [],
        "ch_event_records": {cid: [] for cid in channels_sorted},
        "computed_control_ids": [],
    }


def _make_sample_block_from_prefix(
    channel: Any, grid: Any, in_slot: Mapping[str, Any], cid: str, count: int
) -> SampleBlock:
    times = np.asarray(grid.actual_times[:count], dtype=float)
    nom = np.asarray(grid.nominal_times[:count], dtype=float)
    idxs = np.asarray(grid.indices[:count], dtype=np.int64)
    missing = np.asarray(in_slot["channel_missing_prefix"][cid][:count], dtype=bool)
    saturated = np.asarray(in_slot["channel_sat_prefix"][cid][:count], dtype=bool)
    phys_list = in_slot["channel_phys_prefix"][cid][:count]
    phys = np.asarray([np.nan if v is None else float(v) for v in phys_list], dtype=float)
    codes_raw = in_slot["channel_codes_prefix"][cid][:count]
    codes = np.asarray([-1 if c is None else int(c) for c in codes_raw], dtype=np.int64)
    if channel.adc is not None:
        adc = AdcSpec(**channel.adc)
        return SampleBlock(
            indices=idxs,
            nominal_times=nom,
            actual_times=times,
            analog_v=phys.copy(),
            observation_v=phys.copy(),
            codes=codes,
            missing=missing,
            saturated=saturated,
            low=float(adc.vmin),
            high=float(adc.vmax),
            bits=int(adc.bits),
            encoding=str(adc.encoding),
            delivery_times_s=times.copy(),
            clock_name=channel.clock.name,
            clock_version=channel.clock.version,
            jitter_source=(
                "none" if not channel.clock.jitter else f"{channel.clock.source}:jitter"
            ),
            unit=channel.unit,
        )
    return SampleBlock(
        indices=idxs,
        nominal_times=nom,
        actual_times=times,
        analog_v=phys.copy(),
        observation_v=phys.copy(),
        codes=np.full(count, -1, dtype=np.int64),
        missing=missing,
        saturated=np.zeros(count, dtype=bool),
        low=0.0,
        high=0.0,
        bits=0,
        encoding="synthetic_analog",
        delivery_times_s=times.copy(),
        clock_name=channel.clock.name,
        clock_version=channel.clock.version,
        jitter_source=("none" if not channel.clock.jitter else f"{channel.clock.source}:jitter"),
        unit=channel.unit,
    )


def _advance_channel_samples_before(
    *,
    run: Any,
    sub: dict[str, Any],
    in_slot: dict[str, Any],
    grids: Mapping[str, Any],
    chains: Mapping[str, Sequence[str]],
    instances: Mapping[str, Mapping[str, Any]],
    lo_map: Mapping[str, float],
    setting_name: str,
    cutoff_exclusive_s: float,
    include_all_remaining: bool = False,
) -> None:
    """Advance every channel's samples strictly before ``cutoff_exclusive_s``.

    Samples at ``t == cutoff_exclusive_s`` belong to the segment *after* any
    drive taking effect at ``cutoff_exclusive_s``, ensuring strict causality.
    """
    from cvsim.lab.engineering_run import _response_from_dict, _response_to_dict

    channels_sorted = sorted(run.channels)
    period_s = float(run.channels[run.primary].run_plan.slot_period_s)
    eps = 1e-18 * max(1.0, period_s)
    seed = int(run.prepared.settings.get("seed", 0))
    repeat = int(run.prepared.settings.get("repeat", 0))

    # Determine which new samples fall strictly before cutoff_exclusive_s.
    new_slices: dict[str, tuple[int, int]] = {}
    times_map_batch: dict[str, list[float]] = {}
    for cid in channels_sorted:
        grid = grids[cid]
        n_c = int(grid.count)
        start = int(in_slot["sample_cursor"][cid])
        end = start
        while end < n_c:
            t_s = float(grid.actual_times[end])
            if include_all_remaining or t_s < cutoff_exclusive_s - eps:
                end += 1
            else:
                break
        if end > start:
            new_slices[cid] = (start, end)
            times_map_batch[cid] = [float(v) for v in grid.actual_times[start:end]]
    if not new_slices:
        return

    # Advance shared AR(1) noise strictly over the new timestamps (never future times).
    jn_batch: dict[str, np.ndarray] = {}
    if sub.get("joint_noise_state") is not None and times_map_batch:
        total_jn = sum(len(v) for v in times_map_batch.values())
        _check_dense_alloc_budget(run, total_jn, "joint_noise covariance")
        jn_state = JointNoiseState.from_dict(sub["joint_noise_state"])
        jn_blk = advance_joint_noise(
            jn_state, times_s=times_map_batch, budget_bytes=_budget_bytes(run)
        )
        jn_batch = {cid: np.asarray(jn_blk.samples[cid], dtype=float) for cid in times_map_batch}
        sub["joint_noise_state"] = jn_blk.state.to_dict()

    phase_cursor = dict(in_slot["phase_cursor"])
    for cid in channels_sorted:
        if cid not in new_slices:
            continue
        start, end = new_slices[cid]
        k = end - start
        ch = run.channels[cid]
        grid = grids[cid]
        n_c = int(grid.count)
        rbar_src, V_src, q_eff, mu_cur, _v_cur = _eval_chain_state(
            chains[cid], instances, phase_cursor, lo_map.get(cid, 0.0)
        )
        dV = V_src - 0.5 * np.eye(2, dtype=float)
        is_coherent = float(np.max(np.abs(dV))) <= 1e-15

        # Append new deterministic (q_i, mu_i) prefix entries.
        q_prefix = list(in_slot["channel_q_prefix"][cid])
        mu_prefix = list(in_slot["channel_mu_prefix"][cid])
        for _ in range(k):
            q_prefix.append([float(q_eff[0]), float(q_eff[1])])
            mu_prefix.append(float(mu_cur))

        # Causal lower-triangular Cholesky on the prefix [0..end):
        # row i depends ONLY on q_0..q_i and z_0..z_i (exact match to full slot).
        z_prefix = np.empty(end, dtype=float)
        for i in range(end):
            rng = event_rng(
                seed,
                repeat,
                f"subslot_field:{setting_name}:{cid}",
                EventKey(cid, "sample", int(grid.indices[i]), "x"),
            )
            z_prefix[i] = float(rng.normal())

        if is_coherent:
            scale_s = math.sqrt(0.5 * float(n_c))
            norm_new = np.full(k, float(mu_cur), dtype=float) + scale_s * z_prefix[start:end]
        else:
            _check_dense_alloc_budget(run, end, f"channel[{cid}] causal covariance")
            q_mat = np.asarray(q_prefix, dtype=float)
            cov_pref = (0.5 * float(n_c)) * np.eye(end, dtype=float) + q_mat @ dV @ q_mat.T
            cov_pref = 0.5 * (cov_pref + cov_pref.T)
            try:
                L_pref = np.linalg.cholesky(cov_pref)
            except np.linalg.LinAlgError:
                jitter = 1e-12 * max(1.0, float(np.max(np.diag(cov_pref))))
                L_pref = np.linalg.cholesky(cov_pref + jitter * np.eye(end, dtype=float))
            mu_new = np.asarray(mu_prefix[start:end], dtype=float)
            norm_new = mu_new + L_pref[start:end, :] @ z_prefix

        if cid in jn_batch:
            norm_new = norm_new + jn_batch[cid]

        # Advance channel response filter strictly on the new samples.
        resp_plan = ch.response_plan
        assert resp_plan is not None
        rs_in = _response_from_dict(in_slot["channel_resp_state"][cid])
        if rs_in is None:
            rs_in = initialize_response(resp_plan, 1)
        until_s = (int(grid.indices[end - 1]) + 1) * float(resp_plan.dt)
        resp_blk = advance_response(resp_plan, rs_in, norm_new.reshape((k, 1)), until_s=until_s)
        filtered = np.asarray(resp_blk.values[:, 0], dtype=float)
        physical = ch.scale * filtered + ch.offset
        adc_spec = AdcSpec(**ch.adc) if ch.adc is not None else None
        if adc_spec is not None:
            sblk = digitize(
                type("B", (), {"values": physical, "indices": grid.indices[start:end]})(),
                ch.clock,
                adc_spec,
                indices=np.asarray(grid.indices[start:end], dtype=np.int64),
            )
            recon = sblk.reconstructed_voltages()
            phys_new = [None if not np.isfinite(v) else float(v) for v in recon]
            codes_new: list[Any] = [int(c) for c in sblk.codes]
            sat_new = [bool(v) for v in sblk.saturated]
            miss_new = [bool(v) for v in sblk.missing]
        else:
            miss_new = [bool(v) for v in grid.missing[start:end]]
            codes_new = [None] * k
            sat_new = [False] * k
            phys_new = [
                None if m or not np.isfinite(v) else float(v)
                for v, m in zip(physical, miss_new, strict=True)
            ]

        in_slot["channel_norm_prefix"][cid].extend(float(v) for v in norm_new)
        in_slot["channel_q_prefix"][cid] = q_prefix
        in_slot["channel_mu_prefix"][cid] = mu_prefix
        in_slot["channel_resp_state"][cid] = _response_to_dict(resp_blk.state)
        in_slot["channel_phys_prefix"][cid].extend(phys_new)
        in_slot["channel_codes_prefix"][cid].extend(codes_new)
        in_slot["channel_sat_prefix"][cid].extend(sat_new)
        in_slot["channel_missing_prefix"][cid].extend(miss_new)
        in_slot["sample_cursor"][cid] = int(end)


def _window_close_time_s(grid: Any, abs_start: float, abs_stop: float) -> float:
    eps = 1e-18 * max(1.0, abs_stop)
    covered = [float(t) for t in grid.actual_times if abs_start - eps <= float(t) < abs_stop - eps]
    return max([abs_stop, *covered]) if covered else abs_stop


def _append_joint_vars_and_obs(
    vstate: VisibleStreamState,
    *,
    new_active_ids: Sequence[str],
    new_active_mean: np.ndarray,
    new_obs_ids: Sequence[str],
    new_obs_avail_s: Sequence[float],
    H_active: np.ndarray,
    R_joint: np.ndarray,
    budget_bytes: int | None = None,
) -> VisibleStreamState:
    """Append linearly-coupled active vars (mode/tail/noise) and pending observations."""
    st = vstate.copy()
    if st.status != "available":
        return st
    na_new = len(new_active_ids)
    no_new = len(new_obs_ids)
    n_tot_new = na_new + no_new
    if n_tot_new == 0:
        return st
    n_act_old = len(st.active_ids)
    n_obs_old = len(st.pending_obs_ids)
    H = np.asarray(H_active, dtype=float)
    R = 0.5 * (np.asarray(R_joint, dtype=float) + np.asarray(R_joint, dtype=float).T)
    assert H.shape == (n_tot_new, n_act_old)
    assert R.shape == (n_tot_new, n_tot_new)
    min_eig = float(np.min(np.linalg.eigvalsh(R))) if n_tot_new > 0 else 0.0
    if min_eig < -1e-9:
        raise SubslotLabError(
            f"联合可见新息协方差非半正定（min_eig={min_eig:.3e}）",
            code="non_psd_covariance",
        )
    if min_eig < 0.0:
        R = R + (-min_eig + 1e-15) * np.eye(n_tot_new, dtype=float)

    mu_old_act = st.mean[:n_act_old]
    mu_new = H @ mu_old_act + np.asarray(new_active_mean, dtype=float)
    cross = st.cov[:, :n_act_old] @ H.T
    cov_nn = H @ st.cov[:n_act_old, :n_act_old] @ H.T + R
    cov_nn = 0.5 * (cov_nn + cov_nn.T)

    old_n = n_act_old + n_obs_old
    new_n = old_n + n_tot_new
    if budget_bytes is not None and new_n * new_n * 8 > int(budget_bytes):
        raise SubslotLabError(
            f"visible 联合协方差需要 {new_n * new_n * 8} B，超过预算 {int(budget_bytes)} B",
            code="subslot_budget_exceeded",
            details={
                "needed_bytes": new_n * new_n * 8,
                "budget_bytes": int(budget_bytes),
                "n": new_n,
            },
        )
    mu_full = np.zeros(new_n, dtype=float)
    C_full = np.zeros((new_n, new_n), dtype=float)

    idx_oa = list(range(0, n_act_old))
    idx_na = list(range(n_act_old, n_act_old + na_new))
    idx_oo = list(range(n_act_old + na_new, old_n + na_new))
    idx_no = list(range(old_n + na_new, new_n))

    mu_full[idx_oa] = st.mean[:n_act_old]
    mu_full[idx_oo] = st.mean[n_act_old:]
    mu_full[idx_na] = mu_new[:na_new]
    mu_full[idx_no] = mu_new[na_new:]

    C_full[np.ix_(idx_oa, idx_oa)] = st.cov[:n_act_old, :n_act_old]
    if n_obs_old > 0:
        C_full[np.ix_(idx_oa, idx_oo)] = st.cov[:n_act_old, n_act_old:]
        C_full[np.ix_(idx_oo, idx_oa)] = st.cov[n_act_old:, :n_act_old]
        C_full[np.ix_(idx_oo, idx_oo)] = st.cov[n_act_old:, n_act_old:]

    if na_new > 0:
        C_full[np.ix_(idx_oa, idx_na)] = cross[:n_act_old, :na_new]
        C_full[np.ix_(idx_na, idx_oa)] = cross[:n_act_old, :na_new].T
        if n_obs_old > 0:
            C_full[np.ix_(idx_oo, idx_na)] = cross[n_act_old:, :na_new]
            C_full[np.ix_(idx_na, idx_oo)] = cross[n_act_old:, :na_new].T
        C_full[np.ix_(idx_na, idx_na)] = cov_nn[:na_new, :na_new]
    if no_new > 0:
        C_full[np.ix_(idx_oa, idx_no)] = cross[:n_act_old, na_new:]
        C_full[np.ix_(idx_no, idx_oa)] = cross[:n_act_old, na_new:].T
        if n_obs_old > 0:
            C_full[np.ix_(idx_oo, idx_no)] = cross[n_act_old:, na_new:]
            C_full[np.ix_(idx_no, idx_oo)] = cross[n_act_old:, na_new:].T
        C_full[np.ix_(idx_no, idx_no)] = cov_nn[na_new:, na_new:]
    if na_new > 0 and no_new > 0:
        C_full[np.ix_(idx_na, idx_no)] = cov_nn[:na_new, na_new:]
        C_full[np.ix_(idx_no, idx_na)] = cov_nn[:na_new, na_new:].T

    st.active_ids = st.active_ids + tuple(new_active_ids)
    st.pending_obs_ids = st.pending_obs_ids + tuple(new_obs_ids)
    st.mean = mu_full
    st.cov = 0.5 * (C_full + C_full.T)
    for oid, av in zip(new_obs_ids, new_obs_avail_s, strict=True):
        st.obs_available_s[str(oid)] = float(av)
    return st


def _build_and_update_visible_stream_exact(
    *,
    run: Any,
    sub: dict[str, Any],
    in_slot: Mapping[str, Any],
    slot: int,
    t0: float,
    t1: float,
    channels_sorted: Sequence[str],
    grids: Mapping[str, Any],
    chains: Mapping[str, Sequence[str]],
    instances: Mapping[str, Mapping[str, Any]],
    lo_map: Mapping[str, float],
    channel_sample_blocks: Mapping[str, SampleBlock],
    delivered_this_slot: Sequence[dict[str, Any]],
    waveforms_out: Sequence[dict[str, Any]],
    jn_specs: Sequence[JointNoiseSourceSpec],
    cutoff_s: float | None = None,
    override_counts: Mapping[str, int] | None = None,
    runtime_phase_drift: bool = False,
) -> tuple[VisibleStreamState, dict[str, Any]]:
    """Exact linear-Gaussian slot posterior using actual per-sample (mu_u, Sigma_u).

    Every variable — ``mode:<cid>:s<s>``, ``tail:<cid>:s<s>``,
    ``noise:<sid>:s<s>``, and every window observation — is projected from the
    exact same per-sample piecewise phase trajectory ``(mu_u, Sigma_u)``.
    When ``cutoff_s`` / ``override_counts`` are supplied (mid-slot query), ONLY
    the already-committed prefix ``0..override_counts[cid]`` is consulted.
    """
    eff_cutoff_s = float(t1 if cutoff_s is None else cutoff_s)
    vmeta = copy.deepcopy(dict(sub.get("visible_meta", {})))
    noise_last_t: dict[str, float] = {
        str(k): float(v) for k, v in dict(vmeta.get("noise_last_t", {})).items()
    }
    obs_mode_deps: dict[str, list[str]] = {
        str(k): [str(x) for x in v] for k, v in dict(vmeta.get("obs_mode_deps", {})).items()
    }
    tail_ids_prev: dict[str, str] = {
        str(k): str(v) for k, v in dict(vmeta.get("tail_ids", {})).items()
    }
    noise_ids_prev: dict[str, str] = {
        str(k): str(v) for k, v in dict(vmeta.get("noise_ids", {})).items()
    }

    any_quantized = any(bool(ch.quantized) for ch in run.channels.values())
    any_saturated = any(bool(w.get("saturated_any", False)) for w in waveforms_out)
    any_missing = any(bool(w.get("missing_any", False)) for w in waveforms_out)
    lo_cfg = dict(getattr(getattr(run, "spec", None), "lo", {}) or {})
    any_phase_drift = (
        bool(runtime_phase_drift)
        or bool(lo_cfg.get("phase_drift", False))
        or any(
            bool(getattr(ch, "phase_drift", False))
            or bool(getattr(getattr(ch, "reference_field", None), "drift_sources", ()))
            for ch in run.channels.values()
        )
    )

    if sub.get("visible_stream_state") is not None:
        vstate = VisibleStreamState.from_dict(sub["visible_stream_state"])
    else:
        init_ids: list[str] = []
        init_mu: list[float] = []
        init_var: list[float] = []
        for cid in channels_sorted:
            pole_init = _response_filter_pole(run.channels[cid])
            if pole_init > 0.0:
                tid = f"tail:{cid}:init"
                init_ids.append(tid)
                init_mu.append(0.0)
                init_var.append(0.0)
                tail_ids_prev[cid] = tid
        for sp in jn_specs:
            nid = f"noise:{sp.source_id}:init"
            init_ids.append(nid)
            init_mu.append(float(sp.mean))
            init_var.append(float(sp.variance))
            noise_ids_prev[sp.source_id] = nid
        vstate = initialize_visible_stream(
            active_ids=init_ids,
            mean=np.asarray(init_mu, dtype=float),
            cov=np.diag(np.asarray(init_var, dtype=float)) if init_ids else np.zeros((0, 0)),
            cutoff_s=t0,
        )

    if any_quantized or any_saturated or any_missing or any_phase_drift:
        from cvsim.tdm.stream_visible import StreamTransition

        tr_unavail = StreamTransition(phase_drift=True) if any_phase_drift else None
        vstate = advance_visible_stream(
            vstate,
            tr_unavail,
            [
                {
                    "id": f"unavail:s{slot}",
                    "obs_id": (
                        vstate.active_ids[0]
                        if vstate.active_ids
                        else f"mode:{channels_sorted[0]}:s{slot}"
                    ),
                    "value": 0.0,
                    "available_s": eff_cutoff_s,
                    "quantized": any_quantized,
                    "saturated": any_saturated,
                    "lost_samples": any_missing,
                }
            ],
            cutoff_s=eff_cutoff_s,
        )
        vmeta["tail_ids"] = tail_ids_prev
        vmeta["noise_ids"] = noise_ids_prev
        vmeta["noise_last_t"] = noise_last_t
        vmeta["obs_mode_deps"] = obs_mode_deps
        return vstate, vmeta

    if vstate.status != "available":
        vmeta["tail_ids"] = tail_ids_prev
        vmeta["noise_ids"] = noise_ids_prev
        vmeta["noise_last_t"] = noise_last_t
        vmeta["obs_mode_deps"] = obs_mode_deps
        return vstate, vmeta

    act_index = {aid: i for i, aid in enumerate(vstate.active_ids)}
    n_act_old = len(vstate.active_ids)

    # Precompute exact per-channel (mu_u, Sigma_u, H_in, h_tail, h_tail_next, a_end, pole).
    ch_mats: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, float, float]] = {}
    ch_times: dict[str, np.ndarray] = {}
    ch_n: dict[str, int] = {}
    ch_mu_u: dict[str, np.ndarray] = {}
    ch_sigma_u: dict[str, np.ndarray] = {}
    budget = _budget_bytes(run)
    for cid in channels_sorted:
        n_full = int(grids[cid].count)
        n_c = int(override_counts[cid]) if override_counts is not None else n_full
        # Always guard the full-slot filter/covariance size up front so even mid-slot
        # calls reject an over-budget project before committing any partial state.
        _check_dense_alloc_budget(run, n_full, f"channel[{cid}] dense matrix")
        ch_n[cid] = n_c
        ch_times[cid] = np.asarray(grids[cid].actual_times[:n_c], dtype=float)
        ch_mats[cid] = _response_filter_matrices(run.channels[cid], n_c, budget_bytes=budget)
        mu_u = np.asarray(in_slot["channel_mu_prefix"][cid][:n_c], dtype=float)
        q_mat = np.asarray(in_slot["channel_q_prefix"][cid][:n_c], dtype=float)
        _rbar_s, V_src, _q_s, _m_s, _v_s = _eval_chain_state(
            chains[cid], instances, {}, lo_map.get(cid, 0.0)
        )
        dV = V_src - 0.5 * np.eye(2, dtype=float)
        sigma_u: np.ndarray
        if n_c == 0:
            sigma_u = np.zeros((0, 0), dtype=float)
        elif float(np.max(np.abs(dV))) <= 1e-15:
            _check_dense_alloc_budget(run, n_c, f"visible[{cid}] covariance")
            sigma_u = (0.5 * float(n_full)) * np.eye(n_c, dtype=float)
        else:
            _check_dense_alloc_budget(run, n_c, f"visible[{cid}] covariance")
            sigma_u = (0.5 * float(n_full)) * np.eye(n_c, dtype=float) + q_mat @ dV @ q_mat.T
            sigma_u = 0.5 * (sigma_u + sigma_u.T)
        ch_mu_u[cid] = mu_u
        ch_sigma_u[cid] = sigma_u

    # Build joint row specs: [mode_new..., tail_new..., noise_new..., obs_new...].
    new_active_ids: list[str] = []
    new_active_bias: list[float] = []
    mode_ids_slot: dict[str, str] = {}
    tail_ids_new: dict[str, str] = {}
    noise_ids_new: dict[str, str] = {}
    row_specs: list[dict[str, Any]] = []

    for cid in channels_sorted:
        mid = f"mode:{cid}:s{slot}"
        mode_ids_slot[cid] = mid
        new_active_ids.append(mid)
        n_c = ch_n[cid]
        w_m = np.full(n_c, 1.0 / float(n_c), dtype=float) if n_c else np.zeros(0, dtype=float)
        new_active_bias.append(float(w_m @ ch_mu_u[cid]) if n_c else 0.0)
        row_specs.append({"kind": "mode", "channel": cid, "sample_w": w_m})

    for cid in channels_sorted:
        _H_in, _h_tail, h_tail_next, a_end, pole_c = ch_mats[cid]
        if pole_c > 0.0:
            tid_new = f"tail:{cid}:s{slot}"
            tail_ids_new[cid] = tid_new
            new_active_ids.append(tid_new)
            new_active_bias.append(float(h_tail_next @ ch_mu_u[cid]) if ch_n[cid] else 0.0)
            row_specs.append(
                {
                    "kind": "tail",
                    "channel": cid,
                    "a_end": a_end,
                    "prev_id": tail_ids_prev.get(cid),
                    "sample_w": h_tail_next,
                }
            )

    for sp in jn_specs:
        nid_new = f"noise:{sp.source_id}:s{slot}"
        noise_ids_new[sp.source_id] = nid_new
        new_active_ids.append(nid_new)
        prev_t = noise_last_t.get(sp.source_id)
        if prev_t is None:
            new_active_bias.append(float(sp.mean))
            row_specs.append(
                {
                    "kind": "noise",
                    "source_id": sp.source_id,
                    "prev_id": None,
                    "t_end": float(eff_cutoff_s),
                    "decay": 0.0,
                }
            )
        else:
            decay = sp.correlation(float(eff_cutoff_s) - prev_t)
            new_active_bias.append(float(sp.mean) * (1.0 - decay))
            row_specs.append(
                {
                    "kind": "noise",
                    "source_id": sp.source_id,
                    "prev_id": noise_ids_prev.get(sp.source_id),
                    "t_end": float(eff_cutoff_s),
                    "decay": decay,
                }
            )

    new_obs_ids: list[str] = []
    new_obs_avail_s: list[float] = []
    for cid in channels_sorted:
        sblk = channel_sample_blocks[cid]
        idx_pos = {int(gidx): pos for pos, gidx in enumerate(sblk.indices)}
        n_c = int(sblk.indices.shape[0])
        H_in, h_tail, _htn, _aend, pole_c = ch_mats[cid]
        for ev_rec in in_slot["ch_event_records"].get(cid, []):
            if not bool(ev_rec.get("valid", False)) or ev_rec.get("value") is None:
                continue
            sids = ev_rec.get("sample_ids") or []
            wts = ev_rec.get("weights") or []
            if not sids or len(sids) != len(wts) or n_c == 0:
                continue
            w_row: np.ndarray = np.zeros(n_c, dtype=float)
            for gidx, wt in zip(sids, wts, strict=True):
                pos = idx_pos.get(int(gidx))
                if pos is not None:
                    w_row[pos] += float(wt)
            w_sum = float(np.sum(w_row))
            if w_sum <= 0.0:
                continue
            if abs(w_sum - 1.0) > 1e-12:
                w_row = w_row / w_sum
            oid = f"obs:{ev_rec['event_id']}"
            new_obs_ids.append(oid)
            new_obs_avail_s.append(float(ev_rec["available_s"]))
            obs_mode_deps[oid] = [mode_ids_slot[cid]]
            scale = float(run.channels[cid].scale)
            sw = scale * (w_row @ H_in)
            new_active_bias.append(float(run.channels[cid].offset) + float(sw @ ch_mu_u[cid]))
            row_specs.append(
                {
                    "kind": "obs",
                    "channel": cid,
                    "sample_w": sw,
                    "tail_coeff": scale * float(w_row @ h_tail) if pole_c > 0.0 else 0.0,
                    "prev_tail_id": tail_ids_prev.get(cid),
                }
            )

    n_rows = len(row_specs)
    H_active = np.zeros((n_rows, n_act_old), dtype=float)
    ch_weights_q: dict[tuple[int, str], np.ndarray] = {}
    ch_weights_noise: dict[tuple[int, str], np.ndarray] = {}

    for r, spec_r in enumerate(row_specs):
        kind = spec_r["kind"]
        if kind == "mode":
            cid = spec_r["channel"]
            ch_weights_q[(r, cid)] = spec_r["sample_w"]
        elif kind == "tail":
            cid = spec_r["channel"]
            pid = spec_r["prev_id"]
            if pid and pid in act_index:
                H_active[r, act_index[pid]] = float(spec_r["a_end"])
            sw = spec_r["sample_w"]
            ch_weights_q[(r, cid)] = sw
            ch_weights_noise[(r, cid)] = sw
            for sp in jn_specs:
                g = float(sp.couplings.get(cid, 0.0))
                if g == 0.0:
                    continue
                prev_nid = noise_ids_prev.get(sp.source_id)
                pt = noise_last_t.get(sp.source_id)
                if prev_nid and prev_nid in act_index and pt is not None:
                    rhos = np.array([sp.correlation(float(t) - pt) for t in ch_times[cid]])
                    H_active[r, act_index[prev_nid]] += g * float(sw @ rhos)
        elif kind == "noise":
            pid = spec_r["prev_id"]
            if pid and pid in act_index:
                H_active[r, act_index[pid]] = float(spec_r["decay"])
        elif kind == "obs":
            cid = spec_r["channel"]
            sw = spec_r["sample_w"]
            ch_weights_q[(r, cid)] = sw
            ch_weights_noise[(r, cid)] = sw
            pt_id = spec_r["prev_tail_id"]
            if pt_id and pt_id in act_index and spec_r["tail_coeff"] != 0.0:
                H_active[r, act_index[pt_id]] = float(spec_r["tail_coeff"])
            for sp in jn_specs:
                g = float(sp.couplings.get(cid, 0.0))
                if g == 0.0:
                    continue
                prev_nid = noise_ids_prev.get(sp.source_id)
                pt = noise_last_t.get(sp.source_id)
                if prev_nid and prev_nid in act_index and pt is not None:
                    rhos = np.array([sp.correlation(float(t) - pt) for t in ch_times[cid]])
                    H_active[r, act_index[prev_nid]] += g * float(sw @ rhos)

    _check_dense_alloc_budget(run, n_rows, "visible R_joint")
    R_joint = np.zeros((n_rows, n_rows), dtype=float)
    # (a) Exact quantum covariance block from per-channel Sigma_u (ZERO first_mean assumptions).
    for cid in channels_sorted:
        if ch_n[cid] == 0:
            continue
        rows_c = [r for r in range(n_rows) if (r, cid) in ch_weights_q]
        if not rows_c:
            continue
        W_c = np.stack([ch_weights_q[(r, cid)] for r in rows_c], axis=0)
        R_joint[np.ix_(rows_c, rows_c)] += W_c @ ch_sigma_u[cid] @ W_c.T

    # (b) Shared AR(1) noise innovation conditioned on previous slot's noise state.
    for sp in jn_specs:
        prev_t = noise_last_t.get(sp.source_id)
        var_s = float(sp.variance)
        row_list: list[tuple[int, np.ndarray, np.ndarray]] = []
        for r, spec_r in enumerate(row_specs):
            if spec_r["kind"] == "noise" and spec_r["source_id"] == sp.source_id:
                row_list.append((r, np.array([float(spec_r["t_end"])]), np.array([1.0])))
            elif spec_r["kind"] in ("tail", "obs"):
                cid = spec_r["channel"]
                g = float(sp.couplings.get(cid, 0.0))
                if g != 0.0 and (r, cid) in ch_weights_noise:
                    row_list.append((r, ch_times[cid], g * ch_weights_noise[(r, cid)]))
        if var_s <= 0.0 or not row_list:
            continue
        all_ts_set = sorted({float(t) for _, ts, _ in row_list for t in ts})
        uniq_ts: list[float] = []
        for t in all_ts_set:
            if not uniq_ts or abs(t - uniq_ts[-1]) > 1e-15 * max(1.0, abs(t)):
                uniq_ts.append(t)
        ts_arr = np.asarray(uniq_ts, dtype=float)
        m_t = ts_arr.shape[0]
        _check_dense_alloc_budget(run, m_t, f"joint_noise[{sp.source_id}] K_innov")
        K_innov = np.zeros((m_t, m_t), dtype=float)
        rho_prev = (
            np.array([sp.correlation(float(t) - prev_t) for t in ts_arr], dtype=float)
            if prev_t is not None
            else np.zeros(m_t, dtype=float)
        )
        for i in range(m_t):
            for j in range(i, m_t):
                c_ij = var_s * (sp.correlation(ts_arr[i] - ts_arr[j]) - rho_prev[i] * rho_prev[j])
                K_innov[i, j] = c_ij
                K_innov[j, i] = c_ij
        G = np.zeros((len(row_list), m_t), dtype=float)
        row_indices = [item[0] for item in row_list]
        for li, (_r, ts, wv) in enumerate(row_list):
            for t, w_val in zip(ts, wv, strict=True):
                idx_t = int(np.argmin(np.abs(ts_arr - float(t))))
                G[li, idx_t] += float(w_val)
        R_joint[np.ix_(row_indices, row_indices)] += G @ K_innov @ G.T

    # (c) Independent white noise per channel.
    for cid in channels_sorted:
        indep_v = sum(float(sp.independent_vars.get(cid, 0.0)) for sp in jn_specs)
        if indep_v <= 0.0:
            continue
        rows_c = [r for r in range(n_rows) if (r, cid) in ch_weights_noise]
        if not rows_c:
            continue
        W_c = np.stack([ch_weights_noise[(r, cid)] for r in rows_c], axis=0)
        R_joint[np.ix_(rows_c, rows_c)] += indep_v * (W_c @ W_c.T)

    vstate = _append_joint_vars_and_obs(
        vstate,
        new_active_ids=new_active_ids,
        new_active_mean=np.asarray(new_active_bias, dtype=float),
        new_obs_ids=new_obs_ids,
        new_obs_avail_s=new_obs_avail_s,
        H_active=H_active,
        R_joint=R_joint,
        budget_bytes=budget,
    )

    delivered_recs: list[dict[str, Any]] = []
    for ev_d in delivered_this_slot:
        if not bool(ev_d.get("valid", False)) or ev_d.get("value") is None:
            continue
        oid = f"obs:{ev_d['event_id']}"
        if oid not in vstate.pending_obs_ids:
            continue
        delivered_recs.append(
            {
                "id": f"win:{ev_d['event_id']}",
                "obs_id": oid,
                "value": float(ev_d["value"]),
                "available_s": float(ev_d.get("available_s", t1)),
            }
        )

    vstate = advance_visible_stream(vstate, None, delivered_recs, cutoff_s=eff_cutoff_s)

    absorbed_obs = {
        oid
        for entry in vstate.delivered_log
        if entry.get("absorbed")
        for oid in entry.get("obs_ids", [])
    }
    retire_set: set[str] = set(absorbed_obs & set(vstate.pending_obs_ids))
    for oid in list(retire_set):
        obs_mode_deps.pop(oid, None)
    for cid, old_tid in tail_ids_prev.items():
        if cid in tail_ids_new and old_tid != tail_ids_new[cid]:
            retire_set.add(old_tid)
    for sid, old_nid in noise_ids_prev.items():
        if sid in noise_ids_new and old_nid != noise_ids_new[sid]:
            retire_set.add(old_nid)
    still_referenced_modes = {
        mid
        for oid in vstate.pending_obs_ids
        if oid not in retire_set
        for mid in obs_mode_deps.get(oid, [])
    }
    current_slot_modes = set(mode_ids_slot.values())
    for aid in list(vstate.active_ids):
        if (
            aid.startswith("mode:")
            and aid not in current_slot_modes
            and aid not in still_referenced_modes
        ):
            retire_set.add(aid)
    if retire_set:
        from cvsim.tdm.stream_visible import _drop_indices

        _drop_indices(vstate, retire_set)

    if len(vstate.delivered_log) > MAX_RETAINED_VISIBLE_LOG:
        vstate.delivered_log = vstate.delivered_log[-MAX_RETAINED_VISIBLE_LOG:]
        keep_ids = {str(x.get("id")) for x in vstate.delivered_log if x.get("id")}
        vstate.delivered_values = {
            k: v for k, v in vstate.delivered_values.items() if k in keep_ids
        }

    for sp in jn_specs:
        noise_last_t[sp.source_id] = float(eff_cutoff_s)
    tail_ids_prev.update(tail_ids_new)
    noise_ids_prev.update(noise_ids_new)
    vmeta["noise_last_t"] = noise_last_t
    vmeta["obs_mode_deps"] = obs_mode_deps
    vmeta["tail_ids"] = tail_ids_prev
    vmeta["noise_ids"] = noise_ids_prev
    return vstate, vmeta


def _visible_payload(vstate: VisibleStreamState) -> dict[str, Any]:
    return {
        "status": vstate.status,
        "reason": vstate.reason,
        "cutoff_s": float(vstate.cutoff_s),
        "last_available_s": vstate.last_available_s,
        "active_ids": list(vstate.active_ids),
        "pending_obs_ids": list(vstate.pending_obs_ids),
        "mean": [float(v) for v in vstate.mean] if vstate.status == "available" else None,
        "covariance": (
            [[float(v) for v in row] for row in vstate.cov]
            if vstate.status == "available"
            else None
        ),
    }


@dataclass(frozen=True)
class SubslotStepOutput:
    """Artifacts emitted by executing one frontier step (or full slot) in sub-slot mode."""

    engineering_state: Any
    records: tuple[dict[str, Any], ...]
    windows: tuple[dict[str, Any], ...]
    waveforms: tuple[dict[str, Any], ...]
    delivered_windows: tuple[dict[str, Any], ...]
    window_controls: tuple[dict[str, Any], ...]
    visible: dict[str, Any] | None
    schedule: dict[str, Any]
    summary: dict[str, Any]
    slot_closed: bool = True
    event_kind: str = "slot"
    event_time_s: float = 0.0
    process_state: Any | None = None


def _step_subslot_frontier(
    *,
    run: Any,
    eng_state: Any,
    sub: dict[str, Any],
    in_slot: dict[str, Any],
    slot: int,
    session_identity: str,
    setting_name: str,
    control_policy: Mapping[str, Any] | None,
    lo_phases: Mapping[str, float] | None,
    process_state: Any | None,
    grids: Mapping[str, Any],
    chains: Mapping[str, Sequence[str]],
    instances: Mapping[str, Mapping[str, Any]],
    bindings_by_source: Mapping[tuple[str, str], list[dict[str, Any]]],
    target_instances: set[str],
    lo_map: Mapping[str, float],
    jn_specs: Sequence[JointNoiseSourceSpec],
    runtime_phase_drift: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], SubslotStepOutput]:
    """Advance the single causal state machine by exactly ONE physical frontier time.

    Never computes samples, windows, or controls after ``t_next``.
    """
    from cvsim.lab.engineering_run import ChannelProgress, _response_from_dict

    period_s = float(run.channels[run.primary].run_plan.slot_period_s)
    t0 = float(in_slot["t0"])
    t1 = float(in_slot["t1"])
    eps = 1e-18 * max(1.0, t1)
    channels_sorted = sorted(run.channels)
    cur_t = float(in_slot["current_time_s"])
    seq = int(in_slot["event_seq"])

    sub_cfg = _subslot_config(run)
    max_segments = int(sub_cfg["max_segments"])
    max_events = sub_cfg["max_events"]
    retain_segments = int(sub_cfg["retain_segments"])
    visible_posterior_enabled = bool(sub_cfg["visible_posterior"])

    delivered_ids: set[str] = {str(x) for x in sub.get("delivered_window_ids", [])}
    applied_ids: set[str] = {
        str(x)
        for x in (
            list(sub.get("applied_control_ids", [])) + list(in_slot.get("applied_control_ids", []))
        )
    }
    computed_ids: set[str] = {
        str(x)
        for x in (
            list(sub.get("computed_control_ids", []))
            + list(in_slot.get("computed_control_ids", []))
        )
    }
    sealed_keys: set[str] = {str(x) for x in in_slot.get("sealed_windows", [])}

    if max_events is not None and seq + 1 > int(max_events):
        raise SubslotLabError(
            f"槽内事件数超出预算 max_events={max_events}",
            code="subslot_budget_exceeded",
            details={"event_seq": seq + 1, "max_events": int(max_events)},
        )

    # Pre-check zero-delay self-cycles from pending controls.
    step_delivered: list[dict[str, Any]] = []
    step_controls: list[dict[str, Any]] = []
    step_emitted_kinds: list[str] = []

    if seq == 0:
        # Initial slot-start frontier at t0: apply carried-over controls due <= t0,
        # emit optical start event. Nothing in the future is evaluated yet!
        t_next = t0
        in_slot["emitted_events"].append(
            {
                "event_id": f"opt:s{slot}:start",
                "kind": "optical",
                "time_s": t0,
                "source_slot": int(slot),
                "channel": None,
                "window_name": None,
                "target": None,
                "value": None,
            }
        )
        step_emitted_kinds.append("optical")
        still_pc: list[dict[str, Any]] = []
        for ctrl in sorted(
            sub["pending_controls"],
            key=lambda c: (float(c["effective_s"]), str(c["control_id"])),
        ):
            eff = float(ctrl["effective_s"])
            cid_ctrl = str(ctrl["control_id"])
            if eff <= t0 + eps:
                key = f"{ctrl['target_instance']}.{ctrl['target_param']}"
                in_slot["phase_cursor"][key] = float(ctrl["value"])
                in_slot["segment_phases"][0] = dict(in_slot["phase_cursor"])
                if cid_ctrl not in applied_ids:
                    applied_ids.add(cid_ctrl)
                    ev_c = {
                        "kind": "subslot_control_applied",
                        **copy.deepcopy(ctrl),
                        "applied_slot": int(slot),
                    }
                    in_slot["applied_control_events"].append(ev_c)
                    step_controls.append(ev_c)
                    in_slot["emitted_events"].append(
                        {
                            "event_id": f"drv:{cid_ctrl}",
                            "kind": "drive",
                            "time_s": t0,
                            "source_slot": int(ctrl.get("source_slot", slot)),
                            "channel": None,
                            "window_name": None,
                            "target": key,
                            "value": float(ctrl["value"]),
                        }
                    )
                    step_emitted_kinds.append("drive")
            else:
                still_pc.append(ctrl)
        sub["pending_controls"] = still_pc
        kept_applied_0 = sorted(applied_ids)[-MAX_RETAINED_DELIVERED_IDS:]
        in_slot["applied_control_ids"] = kept_applied_0
        sub["applied_control_ids"] = kept_applied_0
        in_slot["current_time_s"] = t0
        in_slot["event_seq"] = 1
        out_kind = "optical"
        closed = False
    else:
        # Determine next earliest *real* physical milestone from currently known items.
        candidates: list[float] = [t1]
        for cid in channels_sorted:
            for idx, tmpl in enumerate(_templates_for_channel(run, cid)):
                w_name = str(tmpl.get("name", f"w{idx}"))
                wk = f"{cid}:{w_name}"
                if wk in sealed_keys:
                    continue
                s_rel = float(tmpl.get("start_s", 0.0))
                e_rel = float(tmpl.get("stop_s", period_s))
                if s_rel < 0.0 or e_rel > period_s + eps:
                    continue
                wc_s = _window_close_time_s(grids[cid], t0 + s_rel, t0 + e_rel)
                if wc_s <= t1 + eps:
                    candidates.append(max(cur_t, wc_s))
        for pw in sub["pending_windows"]:
            av = float(pw["available_s"])
            if av <= t1 + eps:
                candidates.append(max(cur_t, av))
        for pc in sub["pending_controls"]:
            cid_ctrl = str(pc["control_id"])
            cmp_s = float(pc.get("computed_s", pc["effective_s"]))
            eff_s = float(pc["effective_s"])
            if cid_ctrl not in computed_ids and cmp_s <= t1 + eps:
                candidates.append(max(cur_t, cmp_s))
            if eff_s <= t1 + eps:
                candidates.append(max(cur_t, eff_s))

        t_next = min(candidates)
        if t_next > t1:
            t_next = t1
        at_slot_end = t_next >= t1 - eps

        # 1) Advance samples strictly before t_next (at slot end, include all remaining).
        _advance_channel_samples_before(
            run=run,
            sub=sub,
            in_slot=in_slot,
            grids=grids,
            chains=chains,
            instances=instances,
            lo_map=lo_map,
            setting_name=setting_name,
            cutoff_exclusive_s=t_next,
            include_all_remaining=at_slot_end,
        )

        # 2) Seal any windows closing at or before t_next using ONLY prefix samples.
        for cid in channels_sorted:
            ch = run.channels[cid]
            for idx, tmpl in enumerate(_templates_for_channel(run, cid)):
                w_name = str(tmpl.get("name", f"w{idx}"))
                wk = f"{cid}:{w_name}"
                if wk in sealed_keys:
                    continue
                s_rel = float(tmpl.get("start_s", 0.0))
                e_rel = float(tmpl.get("stop_s", period_s))
                if s_rel < 0.0 or e_rel > period_s + eps:
                    continue
                wc_s = _window_close_time_s(grids[cid], t0 + s_rel, t0 + e_rel)
                if wc_s <= t_next + eps:
                    count = int(in_slot["sample_cursor"][cid])
                    sblk = _make_sample_block_from_prefix(ch, grids[cid], in_slot, cid, count)
                    matching = bindings_by_source.get((cid, w_name), [])
                    binding_ids = [
                        str(b.get("binding_id")) for b in matching if b.get("binding_id")
                    ]
                    src_payload: dict[str, Any] = {
                        "source": {
                            "engineering_identity": run.identity,
                            "session_identity": session_identity,
                            "settings_fingerprint": run.prepared.fingerprint,
                            "config_fingerprint": run.engineering_fingerprint,
                        },
                        "setting": setting_name,
                        "round": int(run.prepared.settings.get("repeat", 0)),
                        "slot": int(slot),
                    }
                    if len(binding_ids) == 1:
                        src_payload["binding_id"] = binding_ids[0]
                    elif len(binding_ids) > 1:
                        src_payload["binding_ids"] = binding_ids
                    ev = make_window_event(ch, sblk, tmpl, src_payload, subslot_mode=True)
                    ev_dict = ev.to_dict()
                    sealed_keys.add(wk)
                    in_slot["ch_event_records"][cid].append(ev_dict)
                    in_slot["emitted_events"].append(
                        {
                            "event_id": f"samp:{ev.event_id[:12]}",
                            "kind": "sample_close",
                            "time_s": float(ev.measured_s),
                            "source_slot": int(slot),
                            "sample_ids": list(ev.sample_ids),
                            "channel": cid,
                            "window_name": w_name,
                            "target": None,
                            "value": None,
                        }
                    )
                    step_emitted_kinds.append("sample_close")
                    sub["pending_windows"].append(
                        {
                            "event_dict": ev_dict,
                            "source_slot": int(slot),
                            "channel": cid,
                            "window_name": w_name,
                            "available_s": float(ev.available_s),
                            "measured_s": float(ev.measured_s),
                            "bindings": copy.deepcopy(matching),
                        }
                    )

        # 3) Deliver all pending windows whose available_s <= t_next (strictly once!).
        still_pw: list[dict[str, Any]] = []
        zero_edges: list[tuple[str, str]] = []
        for pw in sorted(
            sub["pending_windows"],
            key=lambda item: (
                float(item["available_s"]),
                int(item.get("source_slot", 0)),
                str(item["event_dict"]["event_id"]),
            ),
        ):
            av = float(pw["available_s"])
            ev_dict = copy.deepcopy(dict(pw["event_dict"]))
            eid = str(ev_dict["event_id"])
            if av <= t_next + eps:
                if eid not in delivered_ids:
                    delivered_ids.add(eid)
                    in_slot["delivered_windows_slot"].append(ev_dict)
                    step_delivered.append(ev_dict)
                    in_slot["emitted_events"].append(
                        {
                            "event_id": f"dlv:{eid[:12]}",
                            "kind": "deliver",
                            "time_s": av,
                            "source_slot": int(pw.get("source_slot", slot)),
                            "channel": str(pw.get("channel", "")),
                            "window_name": str(pw.get("window_name", "")),
                            "target": None,
                            "value": None,
                        }
                    )
                    step_emitted_kinds.append("deliver")
                    for b in pw.get("bindings", []):
                        ctrl_dict = _schedule_control_for_window(
                            ev_dict,
                            b,
                            period_s=period_s,
                            issuance_slot=int(slot),
                            control_policy=control_policy,
                        )
                        if ctrl_dict is None:
                            continue
                        eff_s = float(ctrl_dict["effective_s"])
                        cmp_s_ctrl = float(ctrl_dict.get("computed_s", eff_s))
                        if eff_s <= av + eps:
                            zero_edges.append(
                                (str(pw.get("channel", "")), str(ctrl_dict["target_instance"]))
                            )
                        sub["pending_controls"].append(ctrl_dict)
                        if eff_s >= t1 - eps:
                            pub_ctrl = copy.deepcopy(ctrl_dict)
                            # Never leak uncomputed control value before computed_s!
                            if t_next < cmp_s_ctrl - eps:
                                pub_ctrl["value"] = None
                                pub_ctrl["gain"] = None
                                pub_ctrl["offset"] = None
                                pub_ctrl["status"] = "pending_compute"
                            in_slot["applied_control_events"].append(
                                {"kind": "subslot_control_deferred", **pub_ctrl}
                            )
                            step_controls.append({"kind": "subslot_control_deferred", **pub_ctrl})
            else:
                still_pw.append(pw)
        _check_zero_delay_cycles(zero_edges, chains)
        sub["pending_windows"] = still_pw

        # 4) Emit compute milestones due <= t_next.
        for pc in sorted(
            sub["pending_controls"],
            key=lambda c: (float(c.get("computed_s", c["effective_s"])), str(c["control_id"])),
        ):
            cid_ctrl = str(pc["control_id"])
            cmp_s = float(pc.get("computed_s", pc["effective_s"]))
            if cid_ctrl not in computed_ids and cmp_s <= t_next + eps:
                computed_ids.add(cid_ctrl)
                in_slot["emitted_events"].append(
                    {
                        "event_id": f"cmp:{cid_ctrl}",
                        "kind": "compute",
                        "time_s": cmp_s,
                        "source_slot": int(pc.get("source_slot", slot)),
                        "channel": None,
                        "window_name": None,
                        "target": None,
                        "value": None,
                    }
                )
                step_emitted_kinds.append("compute")

        # 5) Apply drive controls due <= t_next strictly inside half-open [t0, t1).
        # Controls with effective_s == t1 remain pending and apply at slot+1 start!
        still_pc = []
        changed_phase = False
        due_controls: list[dict[str, Any]] = []
        for pc in sorted(
            sub["pending_controls"],
            key=lambda c: (float(c["effective_s"]), str(c["control_id"])),
        ):
            eff_s = float(pc["effective_s"])
            if eff_s <= t_next + eps and eff_s < t1 - eps:
                due_controls.append(pc)
            else:
                still_pc.append(pc)
        # Enforce max_segments BEFORE mutating state (same-time multi-target counts as 1 cut).
        if (
            due_controls
            and t_next > float(in_slot["segment_bounds"][-1]) + eps
            and len(in_slot["segment_phases"]) + 1 > max_segments
        ):
            raise SubslotLabError(
                f"光学分段数超出预算 max_segments={max_segments}",
                code="subslot_budget_exceeded",
                details={
                    "segments_needed": len(in_slot["segment_phases"]) + 1,
                    "max_segments": max_segments,
                    "time_s": float(t_next),
                },
            )
        for pc in due_controls:
            cid_ctrl = str(pc["control_id"])
            eff_s = float(pc["effective_s"])
            key = f"{pc['target_instance']}.{pc['target_param']}"
            in_slot["phase_cursor"][key] = float(pc["value"])
            changed_phase = True
            if cid_ctrl not in applied_ids:
                applied_ids.add(cid_ctrl)
                ev_c = {
                    "kind": "subslot_control_applied",
                    **copy.deepcopy(pc),
                    "applied_slot": int(slot),
                }
                in_slot["applied_control_events"].append(ev_c)
                step_controls.append(ev_c)
                in_slot["emitted_events"].append(
                    {
                        "event_id": f"drv:{cid_ctrl}",
                        "kind": "drive",
                        "time_s": eff_s,
                        "source_slot": int(pc.get("source_slot", slot)),
                        "channel": None,
                        "window_name": None,
                        "target": key,
                        "value": float(pc["value"]),
                    }
                )
                step_emitted_kinds.append("drive")
        sub["pending_controls"] = still_pc
        if changed_phase:
            if t_next > float(in_slot["segment_bounds"][-1]) + eps:
                in_slot["segment_bounds"].append(float(t_next))
                in_slot["segment_phases"].append(dict(in_slot["phase_cursor"]))
            else:
                in_slot["segment_phases"][-1] = dict(in_slot["phase_cursor"])

        # Keep ALL IDs still referenced by pending_controls + bounded history across slots.
        pending_ctrl_ids = {str(c["control_id"]) for c in sub["pending_controls"]}
        kept_computed = (
            sorted(computed_ids & pending_ctrl_ids)
            + sorted(computed_ids - pending_ctrl_ids)[-MAX_RETAINED_DELIVERED_IDS:]
        )
        kept_applied = sorted(applied_ids)[-MAX_RETAINED_DELIVERED_IDS:]
        in_slot["sealed_windows"] = sorted(sealed_keys)
        in_slot["applied_control_ids"] = kept_applied
        in_slot["computed_control_ids"] = kept_computed
        sub["applied_control_ids"] = kept_applied
        sub["computed_control_ids"] = kept_computed
        sub["delivered_window_ids"] = sorted(delivered_ids)[-MAX_RETAINED_DELIVERED_IDS:]
        in_slot["current_time_s"] = float(t_next)
        in_slot["event_seq"] = seq + 1
        closed = at_slot_end
        if closed:
            out_kind = "slot_close"
        elif "drive" in step_emitted_kinds:
            out_kind = "drive"
        elif "compute" in step_emitted_kinds:
            out_kind = "compute"
        elif "deliver" in step_emitted_kinds:
            out_kind = "deliver"
        elif "sample_close" in step_emitted_kinds:
            out_kind = "sample_close"
        else:
            out_kind = "event"

    # Build committed-only schedule snapshot (NEVER contains future events!).
    bounds_now = list(in_slot["segment_bounds"])
    if float(t_next) > bounds_now[-1] + eps:
        bounds_now.append(float(t_next))
    sched_dict: dict[str, Any] = {
        "start_s": t0,
        "stop_s": t1,
        "current_time_s": float(t_next),
        "segment_boundaries_s": bounds_now,
        "ordered_events": copy.deepcopy(in_slot["emitted_events"]),
        "phase_projections": [],
    }

    new_eng = eng_state.copy()
    new_eng.state.time_s = float(t_next)

    if not closed:
        # Real mid-slot linear-Gaussian posterior using ONLY committed prefix [0..sample_cursor).
        # Never mutates sub["visible_stream_state"] (slot close commits the full-slot update).
        mid_vis: dict[str, Any] | None = None
        if not visible_posterior_enabled:
            mid_vis = {
                "status": "disabled",
                "reason": "项目配置已关闭可见后验",
                "cutoff_s": float(t_next),
                "last_available_s": None,
                "active_ids": [],
                "pending_obs_ids": [],
                "mean": None,
                "covariance": None,
            }
        elif in_slot["delivered_windows_slot"]:
            mid_blocks = {
                cid: _make_sample_block_from_prefix(
                    run.channels[cid],
                    grids[cid],
                    in_slot,
                    cid,
                    int(in_slot["sample_cursor"][cid]),
                )
                for cid in channels_sorted
            }
            mid_wfs = [
                {
                    "channel": cid,
                    "saturated_any": any(bool(x) for x in in_slot["channel_sat_prefix"][cid]),
                    "missing_any": any(bool(x) for x in in_slot["channel_missing_prefix"][cid]),
                }
                for cid in channels_sorted
            ]
            mid_vs, _mid_vmeta = _build_and_update_visible_stream_exact(
                run=run,
                sub=copy.deepcopy(sub),
                in_slot=in_slot,
                slot=slot,
                t0=t0,
                t1=t1,
                channels_sorted=channels_sorted,
                grids=grids,
                chains=chains,
                instances=instances,
                lo_map=lo_map,
                channel_sample_blocks=mid_blocks,
                delivered_this_slot=in_slot["delivered_windows_slot"],
                waveforms_out=mid_wfs,
                jn_specs=jn_specs,
                cutoff_s=float(t_next),
                override_counts=in_slot["sample_cursor"],
                runtime_phase_drift=runtime_phase_drift,
            )
            mid_vis = _visible_payload(mid_vs)
        elif sub.get("visible_stream_state") is not None:
            mid_vis = _visible_payload(VisibleStreamState.from_dict(sub["visible_stream_state"]))
        sub["in_slot"] = in_slot
        if mid_vis is not None:
            sub["last_visible_snapshot"] = copy.deepcopy(mid_vis)
        new_eng.subslot_state = sub
        new_eng.pending_windows = copy.deepcopy(sub["pending_windows"])
        new_eng.pending_controls = copy.deepcopy(sub["pending_controls"])
        new_eng.delivered_window_ids = set(sub["delivered_window_ids"])
        out = SubslotStepOutput(
            engineering_state=new_eng,
            records=(),
            windows=(),
            waveforms=(),
            delivered_windows=tuple(copy.deepcopy(step_delivered)),
            window_controls=tuple(copy.deepcopy(step_controls)),
            visible=mid_vis,
            schedule=sched_dict,
            summary={
                "slot": int(slot),
                "subslot": True,
                "event_kind": out_kind,
                "event_time_s": float(t_next),
                "event_seq": int(in_slot["event_seq"]),
                "delivered_windows": len(step_delivered),
                "window_controls": len(step_controls),
            },
            slot_closed=False,
            event_kind=out_kind,
            event_time_s=float(t_next),
            process_state=process_state,
        )
        return sub, in_slot, out

    # Slot closed at t1: assemble exact waveforms, windows, records, projections & posterior.
    waveforms_out: list[dict[str, Any]] = []
    windows_out: list[dict[str, Any]] = []
    records_out: list[dict[str, Any]] = []
    channel_sample_blocks: dict[str, SampleBlock] = {}
    for cid in channels_sorted:
        ch = run.channels[cid]
        grid = grids[cid]
        n_c = int(grid.count)
        sblk = _make_sample_block_from_prefix(ch, grid, in_slot, cid, n_c)
        channel_sample_blocks[cid] = sblk
        missing = [bool(v) for v in in_slot["channel_missing_prefix"][cid]]
        saturated = [bool(v) for v in in_slot["channel_sat_prefix"][cid]]
        codes = list(in_slot["channel_codes_prefix"][cid])
        phys = list(in_slot["channel_phys_prefix"][cid])
        quantized = ch.adc is not None
        wf_cols: dict[str, Any] = {
            "times_s": [float(v) for v in grid.actual_times],
            "sample_indices": [int(v) for v in grid.indices],
            "codes": codes,
            "missing": missing,
            "saturated": saturated,
            "reconstructed_v": phys,
        }
        if not quantized:
            wf_cols["analog"] = True
        blk = {
            "block_id": f"{run.identity}:{cid}:subslot:{slot}",
            "channel": cid,
            "detector": cid,
            "slot": int(slot),
            "samples": wf_cols,
            "unit": ch.unit,
            "quantized": quantized,
            "adc": ch.adc,
            "clock": {
                "name": ch.clock.name,
                "period_s": ch.clock.period_s,
                "version": ch.clock.version,
            },
            "valid": not any(missing),
            "reasons": ["missing_samples"] if any(missing) else [],
            "saturated_any": any(saturated),
            "missing_any": any(missing),
            "subslot": True,
            "time_range_s": [t0, t1],
            "sample_count": n_c,
            "response": dict(ch.response_model),
            "response_model": dict(ch.response_model),
            "calibration": dict(ch.calibration),
            "calibration_version": str(ch.calibration.get("version", "cal-v1")),
        }
        waveforms_out.append(blk)
        cal = Calibration(**ch.calibration)
        specs = [
            WindowSpec(
                start_s=t0 + float(t.get("start_s", 0.0)),
                stop_s=t0 + float(t.get("stop_s", period_s)),
                name=str(t.get("name", f"w{i}")),
                integration=str(t.get("integration", "rectangular")),
            )
            for i, t in enumerate(_templates_for_channel(run, cid))
            if float(t.get("start_s", 0.0)) >= 0.0
            and float(t.get("stop_s", period_s)) <= period_s + eps
        ]
        if specs:
            wb = extract_windows(sblk, specs, cal, use_quantized=quantized)
            for i, spec_w in enumerate(specs):
                valid = bool(wb.valid[i])
                windows_out.append(
                    {
                        "channel": cid,
                        "slot": int(slot),
                        "name": spec_w.name,
                        "start_s": float(spec_w.start_s),
                        "stop_s": float(spec_w.stop_s),
                        "value": (
                            float(wb.values[i]) if valid and np.isfinite(wb.values[i]) else None
                        ),
                        "valid": valid,
                        "reason": (
                            "" if valid else (wb.reasons[i] if wb.reasons else "window_invalid")
                        ),
                        "sample_ids": [int(x) for x in wb.dependent_ids[i]],
                        "unit": ch.unit,
                        "quantized": quantized,
                    }
                )
        records_out.append(
            {
                "id": f"{cid}:subslot:{slot}",
                "record_id": f"{cid}:subslot:{slot}",
                "slot": int(slot),
                "instance": cid,
                "device": cid,
                "port": "out",
                "op": "homodyne",
                "value": (
                    float(np.nanmean(sblk.observation_v)) if sblk.observation_v.size else 0.0
                ),
                "unit": ch.unit,
                "quantized": bool(ch.quantized),
                "saturated": bool(blk["saturated_any"]),
                "missing": bool(blk["missing_any"]),
                "measured_s": t1,
                "available_s": float(t1 + float(ch.run_plan.delivery_latency_s)),
                "subslot": True,
            }
        )
        prog = new_eng.progress.setdefault(cid, ChannelProgress())
        prog.response_state = _response_from_dict(in_slot["channel_resp_state"][cid])
        prog.slot = int(slot)

    # Analytic piecewise-phase projection summary over actual committed segments.
    seg_bounds = list(in_slot["segment_bounds"])
    seg_phases = list(in_slot["segment_phases"])
    seg_states: list[tuple[float, float, dict[str, float]]] = []
    for i, a in enumerate(seg_bounds):
        b = seg_bounds[i + 1] if i + 1 < len(seg_bounds) else t1
        if b > a + eps:
            seg_states.append((float(a), float(b), dict(seg_phases[i])))
    phase_proj_summary: list[dict[str, Any]] = []
    for key in sorted(target_instances):
        param_key = f"{key}.theta"
        pieces = [(a, b, ph.get(param_key, 0.0)) for a, b, ph in seg_states]
        if len(pieces) > 1:
            proj = project_piecewise_phase(t0, t1, pieces, keep_complement=True)
            phase_proj_summary.append(
                {
                    "target": param_key,
                    "segments": len(pieces),
                    "orig_coeff": [float(proj.K[0, 0].real), float(proj.K[0, 0].imag)],
                    "complement_norm": float(proj.metadata.get("complement_norm", 0.0)),
                }
            )
    sched_dict["phase_projections"] = phase_proj_summary

    if not visible_posterior_enabled:
        visible_status = "disabled"
        visible_payload: dict[str, Any] = {
            "status": "disabled",
            "reason": "项目配置已关闭可见后验",
            "cutoff_s": t1,
            "last_available_s": None,
            "active_ids": [],
            "pending_obs_ids": [],
            "mean": None,
            "covariance": None,
        }
        sub["visible_stream_state"] = None
    else:
        # Exact linear-Gaussian visible posterior using ACTUAL per-sample (mu_u, Sigma_u).
        vstate, vmeta = _build_and_update_visible_stream_exact(
            run=run,
            sub=sub,
            in_slot=in_slot,
            slot=slot,
            t0=t0,
            t1=t1,
            channels_sorted=channels_sorted,
            grids=grids,
            chains=chains,
            instances=instances,
            lo_map=lo_map,
            channel_sample_blocks=channel_sample_blocks,
            delivered_this_slot=in_slot["delivered_windows_slot"],
            waveforms_out=waveforms_out,
            jn_specs=jn_specs,
            runtime_phase_drift=runtime_phase_drift,
        )
        sub["visible_stream_state"] = vstate.to_dict()
        sub["visible_meta"] = vmeta
        visible_payload = _visible_payload(vstate)
        visible_status = vstate.status
    sub["last_visible_snapshot"] = copy.deepcopy(visible_payload)

    # Commit bounded runtime state.
    sub["held_phase_increments"] = dict(in_slot["phase_cursor"])
    sub_ctrl_log = list(sub.get("control_log", [])) + list(in_slot["applied_control_events"])
    sub["control_log"] = sub_ctrl_log[-MAX_RETAINED_CONTROL_LOG:]
    seg_hist = dict(sub.get("slot_phase_segments", {}))
    seg_hist[str(slot)] = [
        {"start_s": float(a), "stop_s": float(b), "phases": dict(ph)} for a, b, ph in seg_states
    ]
    if len(seg_hist) > retain_segments:
        for old_k in sorted(seg_hist, key=int)[:-retain_segments]:
            seg_hist.pop(old_k, None)
    sub["slot_phase_segments"] = seg_hist
    sub["last_slot_done"] = int(slot)
    sub["in_slot"] = None

    new_eng.subslot_state = sub
    new_eng.held_phase_increments = dict(sub["held_phase_increments"])
    new_eng.pending_controls = copy.deepcopy(sub["pending_controls"])
    new_eng.pending_windows = copy.deepcopy(sub["pending_windows"])
    new_eng.delivered_window_ids = set(sub["delivered_window_ids"])
    outer_log = list(new_eng.control_log) + copy.deepcopy(list(in_slot["applied_control_events"]))
    new_eng.control_log = outer_log[-MAX_RETAINED_CONTROL_LOG:]
    new_eng.state.slot = int(slot) + 1
    new_eng.state.time_s = t1

    summary = {
        "slot": int(slot),
        "subslot": True,
        "segments": len(seg_states),
        "records": len(records_out),
        "windows": len(windows_out),
        "waveforms": len(waveforms_out),
        "delivered_windows": len(step_delivered),
        "pending_windows": len(sub["pending_windows"]),
        "window_controls": len(step_controls),
        "visible_status": visible_status,
        "event_seq": int(in_slot["event_seq"]),
        "event_time_s": t1,
        "event_kind": "slot_close",
    }
    out = SubslotStepOutput(
        engineering_state=new_eng,
        records=tuple(records_out),
        windows=tuple(windows_out),
        waveforms=tuple(waveforms_out),
        delivered_windows=tuple(copy.deepcopy(step_delivered)),
        window_controls=tuple(copy.deepcopy(step_controls)),
        visible=visible_payload,
        schedule=sched_dict,
        summary=summary,
        slot_closed=True,
        event_kind="slot_close",
        event_time_s=t1,
        process_state=process_state,
    )
    return sub, in_slot, out


def _prepare_slot_context(
    run: Any,
    eng_state: Any,
    slot: int,
    lo_phases: Mapping[str, float] | None,
    process_state: Any | None,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, list[str]],
    dict[str, dict[str, Any]],
    dict[tuple[str, str], list[dict[str, Any]]],
    set[str],
    dict[str, float],
    list[JointNoiseSourceSpec],
    bool,
    Any | None,
]:
    from cvsim.tdm.processes import advance_processes

    period_s = float(run.channels[run.primary].run_plan.slot_period_s)
    t0 = slot * period_s
    t1 = t0 + period_s
    sub = _validate_and_load_subslot_state(run, eng_state, slot)
    instances, _incoming = _build_optical_graph(run)
    chains = validate_subslot_topology(run)
    bindings_by_source, target_instances = _build_binding_tables(run)
    adv_process_state = process_state
    if process_state is not None and (
        getattr(process_state, "cached_slot", None) is None
        or int(process_state.cached_slot) < int(slot)
    ):
        adv_process_state, _proc_vals = advance_processes(process_state, int(slot))
    lo_map, drift_flags = _resolve_lo_refs(
        run, slot, process_state=adv_process_state, explicit=lo_phases
    )
    any_runtime_drift = any(bool(v) for v in drift_flags.values())
    jn_specs = _joint_noise_specs(run)
    grids = {cid: sample_times(run.channels[cid].clock, t0, t1) for cid in sorted(run.channels)}
    raw_in = sub.get("in_slot")
    if raw_in is not None:
        in_slot = _validate_in_slot_state(run, raw_in, slot=slot, t0=t0, t1=t1, grids=grids)
    else:
        in_slot = _init_in_slot_state(run, eng_state, sub, slot, t0, t1)
    return (
        sub,
        in_slot,
        grids,
        chains,
        instances,
        bindings_by_source,
        target_instances,
        lo_map,
        jn_specs,
        any_runtime_drift,
        adv_process_state,
    )


def advance_subslot_event(
    *,
    run: Any,
    eng_state: Any,
    slot: int,
    session_identity: str,
    setting_name: str,
    control_policy: Mapping[str, Any] | None = None,
    lo_phases: Mapping[str, float] | None = None,
    process_state: Any | None = None,
) -> SubslotStepOutput:
    """Advance the single causal sub-slot state machine by one physical frontier."""
    (
        sub,
        in_slot,
        grids,
        chains,
        instances,
        bindings,
        targets,
        lo_map,
        jn_specs,
        any_drift,
        adv_ps,
    ) = _prepare_slot_context(run, eng_state, slot, lo_phases, process_state)
    _sub, _in, out = _step_subslot_frontier(
        run=run,
        eng_state=eng_state,
        sub=sub,
        in_slot=in_slot,
        slot=slot,
        session_identity=session_identity,
        setting_name=setting_name,
        control_policy=control_policy,
        lo_phases=lo_phases,
        process_state=adv_ps,
        grids=grids,
        chains=chains,
        instances=instances,
        bindings_by_source=bindings,
        target_instances=targets,
        lo_map=lo_map,
        jn_specs=jn_specs,
        runtime_phase_drift=any_drift,
    )
    return out


def advance_subslot_slot(
    *,
    run: Any,
    eng_state: Any,
    slot: int,
    session_identity: str,
    setting_name: str,
    control_policy: Mapping[str, Any] | None = None,
    lo_phases: Mapping[str, float] | None = None,
    process_state: Any | None = None,
) -> SubslotStepOutput:
    """Finish the current slot by looping the exact same causal frontier stepper.

    Emits each delivered window and applied control *strictly once* even when
    continuing from a mid-slot ``advance_subslot_event`` checkpoint.
    """
    (
        sub,
        in_slot,
        grids,
        chains,
        instances,
        bindings,
        targets,
        lo_map,
        jn_specs,
        any_drift,
        adv_ps,
    ) = _prepare_slot_context(run, eng_state, slot, lo_phases, process_state)
    cur_eng = eng_state
    all_dlv: list[dict[str, Any]] = []
    all_ctrls: list[dict[str, Any]] = []
    last_out: SubslotStepOutput | None = None
    max_iters = max(64, _max_segments(run) * 8)
    for _ in range(max_iters):
        sub, in_slot, out = _step_subslot_frontier(
            run=run,
            eng_state=cur_eng,
            sub=sub,
            in_slot=in_slot,
            slot=slot,
            session_identity=session_identity,
            setting_name=setting_name,
            control_policy=control_policy,
            lo_phases=lo_phases,
            process_state=adv_ps,
            grids=grids,
            chains=chains,
            instances=instances,
            bindings_by_source=bindings,
            target_instances=targets,
            lo_map=lo_map,
            jn_specs=jn_specs,
            runtime_phase_drift=any_drift,
        )
        cur_eng = out.engineering_state
        all_dlv.extend(out.delivered_windows)
        all_ctrls.extend(out.window_controls)
        last_out = out
        if out.slot_closed:
            break
    if last_out is None or not last_out.slot_closed:
        raise SubslotLabError(
            f"槽 {slot} 超过最大推进步数 {max_iters}（可能存在异常事件环）",
            code="subslot_budget_exceeded",
        )
    final_summary = dict(last_out.summary)
    final_summary["delivered_windows"] = len(all_dlv)
    final_summary["window_controls"] = len(all_ctrls)
    return SubslotStepOutput(
        engineering_state=last_out.engineering_state,
        records=last_out.records,
        windows=last_out.windows,
        waveforms=last_out.waveforms,
        delivered_windows=tuple(all_dlv),
        window_controls=tuple(all_ctrls),
        visible=last_out.visible,
        schedule=last_out.schedule,
        summary=final_summary,
        slot_closed=True,
        event_kind="slot",
        event_time_s=last_out.event_time_s,
        process_state=adv_ps,
    )
