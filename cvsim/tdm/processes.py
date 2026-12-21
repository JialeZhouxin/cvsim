"""Repeatable explicit process inputs: shared phase, memory and event RNG.

Processes are declared separately from devices.  Each physical source is
advanced exactly once per absolute slot in ``advance_processes``; all reads
inside that slot reuse the cached value.  Random draws use the P3 stable event
addressing (seed, repeat, source, event key) with a namespace that separates
manufacturing, environment and quantum-measurement sources.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from cvsim.circuit_common import real_phi
from cvsim.tdm.errors import TdmError
from cvsim.tdm.measurement import event_rng
from cvsim.tdm.network import EventKey

__all__ = [
    "PROCESS_SCHEMA",
    "PROCESS_ALGORITHM_VERSION",
    "ProcessError",
    "ProcessState",
    "initialize_processes",
    "advance_processes",
    "resolve_event_inputs",
    "resolve_reference_inputs",
    "relative_phase_angle",
    "process_fingerprint",
    "validate_process_spec",
    "retarget_process_state",
]

PROCESS_SCHEMA = "process_spec_v1"
PROCESS_ALGORITHM_VERSION = "process-v1"
_DOMAINS = ("manufacturing", "environment", "measurement")
_KINDS = ("independent", "fixed", "none", "zero", "ar1", "trajectory")
_ALLOWED_SPEC = {
    "schema",
    "version",
    "algorithm",
    "seed",
    "repeat",
    "processes",
    "bindings",
    "branch_policy",
    "branch_tag",
    "description",
}
_ALLOWED_PROC = {
    "id",
    "kind",
    "domain",
    "sigma",
    "mean",
    "value",
    "a",
    "initial",
    "initial_std",
    "trajectory",
    "reset",
}
_ALLOWED_BINDING = {
    "instance",
    "instances",
    "event_kind",
    "param",
    "terms",
    "lo_process",
    "signal_process",
    "signal_phase_applied",
    "weight",
}


class ProcessError(TdmError):
    """Structured process specification or state error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _hash_payload(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _finite(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProcessError("invalid_process", f"{path} 必须是实数")
    number = float(value)
    if not math.isfinite(number):
        raise ProcessError("invalid_process", f"{path} 必须是有限值")
    return number


def _parse_process(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ProcessError("invalid_process", "过程定义必须是对象")
    unknown = sorted(set(raw) - _ALLOWED_PROC)
    if unknown:
        raise ProcessError("invalid_process", f"过程定义包含未知字段 {unknown[0]!r}")
    ident = raw.get("id")
    if not isinstance(ident, str) or not ident:
        raise ProcessError("invalid_process", "过程需要非空 id")
    kind = raw.get("kind", "independent")
    if kind not in _KINDS:
        raise ProcessError("invalid_process", f"{ident}: 未知过程类型 {kind!r}")
    domain = raw.get("domain", "environment")
    if domain not in _DOMAINS:
        raise ProcessError(
            "invalid_process_domain",
            f"{ident}: 未知随机来源域 {domain!r}",
            details={"process": ident, "domain": domain},
        )
    out: dict[str, Any] = {"id": ident, "kind": kind, "domain": domain}
    if kind in {"fixed", "none", "zero"}:
        out["value"] = _finite(raw.get("value", raw.get("mean", 0.0)), f"{ident}.value")
        return out
    if kind == "trajectory":
        values = raw.get("trajectory")
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            raise ProcessError("invalid_process", f"{ident}: trajectory 必须是数值数组")
        out["trajectory"] = [
            _finite(item, f"{ident}.trajectory[{index}]") for index, item in enumerate(values)
        ]
        if not out["trajectory"]:
            raise ProcessError("invalid_process", f"{ident}: trajectory 不能为空")
        return out
    mean = _finite(raw.get("mean", 0.0), f"{ident}.mean")
    sigma = _finite(raw.get("sigma", 0.0), f"{ident}.sigma")
    if sigma < 0:
        raise ProcessError("invalid_process", f"{ident}: sigma 不能为负")
    out["mean"] = mean
    out["sigma"] = sigma
    if kind == "ar1":
        a = _finite(raw.get("a", 0.0), f"{ident}.a")
        if abs(a) >= 1.0:
            raise ProcessError("invalid_process", f"{ident}: 记忆系数 |a| 必须小于 1")
        out["a"] = a
        out["initial"] = _finite(raw.get("initial", mean), f"{ident}.initial")
        out["initial_std"] = _finite(raw.get("initial_std", 0.0), f"{ident}.initial_std")
        if out["initial_std"] < 0:
            raise ProcessError("invalid_process", f"{ident}: initial_std 不能为负")
        reset = raw.get("reset", "fresh")
        if reset not in {"fresh", "hold"}:
            raise ProcessError("invalid_process", f"{ident}: reset 只能是 fresh 或 hold")
        out["reset"] = reset
    return out


def validate_process_spec(spec: Any) -> dict[str, Any]:
    """Validate and normalize one process specification (copy)."""

    if not isinstance(spec, Mapping):
        raise ProcessError("invalid_process", "过程配置必须是对象")
    unknown = sorted(set(spec) - _ALLOWED_SPEC)
    if unknown:
        raise ProcessError("invalid_process", f"过程配置包含未知字段 {unknown[0]!r}")
    schema = spec.get("schema", PROCESS_SCHEMA)
    if schema != PROCESS_SCHEMA:
        raise ProcessError("unsupported_process_schema", f"不支持的过程配置版本 {schema!r}")
    algorithm = spec.get("algorithm", PROCESS_ALGORITHM_VERSION)
    if algorithm != PROCESS_ALGORITHM_VERSION:
        raise ProcessError("unsupported_process_algorithm", f"不支持的过程随机算法 {algorithm!r}")
    raw_procs = spec.get("processes", [])
    procs: list[dict[str, Any]] = []
    if isinstance(raw_procs, Mapping):
        for ident, item in raw_procs.items():
            merged = dict(item) if isinstance(item, Mapping) else {}
            merged.setdefault("id", ident)
            procs.append(_parse_process(merged))
    elif isinstance(raw_procs, Sequence) and not isinstance(raw_procs, (str, bytes)):
        procs = [_parse_process(item) for item in raw_procs]
    else:
        raise ProcessError("invalid_process", "processes 必须是数组或对象")
    by_id: dict[str, dict[str, Any]] = {}
    for item in procs:
        if item["id"] in by_id:
            raise ProcessError("duplicate_process", f"过程 {item['id']!r} 重复定义")
        by_id[item["id"]] = item
    raw_bindings = spec.get("bindings", [])
    if not isinstance(raw_bindings, Sequence) or isinstance(raw_bindings, (str, bytes)):
        raise ProcessError("invalid_process", "bindings 必须是数组")
    bindings: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_bindings):
        if not isinstance(raw, Mapping):
            raise ProcessError("invalid_process", f"bindings[{index}] 必须是对象")
        unknown_b = sorted(set(raw) - _ALLOWED_BINDING)
        if unknown_b:
            raise ProcessError(
                "invalid_process", f"bindings[{index}] 包含未知字段 {unknown_b[0]!r}"
            )
        param = raw.get("param")
        if not isinstance(param, str) or not param:
            raise ProcessError("invalid_process", f"bindings[{index}] 需要 param")
        instances = raw.get("instances")
        instance = raw.get("instance", "*")
        if instances is not None:
            if not isinstance(instances, Sequence) or isinstance(instances, (str, bytes)):
                raise ProcessError("invalid_process", f"bindings[{index}].instances 必须是数组")
            inst_list = [str(item) for item in instances]
        else:
            if not isinstance(instance, str) or not instance:
                raise ProcessError("invalid_process", f"bindings[{index}].instance 无效")
            inst_list = [instance]
        terms: list[dict[str, Any]] = []
        if "terms" in raw:
            raw_terms = raw["terms"]
            if not isinstance(raw_terms, Sequence) or isinstance(raw_terms, (str, bytes)):
                raise ProcessError("invalid_process", f"bindings[{index}].terms 必须是数组")
            for term_index, term in enumerate(raw_terms):
                if not isinstance(term, Mapping):
                    raise ProcessError(
                        "invalid_process", f"bindings[{index}].terms[{term_index}] 无效"
                    )
                pid = term.get("process")
                if pid not in by_id:
                    raise ProcessError(
                        "unknown_process",
                        f"bindings[{index}] 引用未知过程 {pid!r}",
                        details={"binding": index, "process": pid},
                    )
                weight = _finite(
                    term.get("weight", 1.0),
                    f"bindings[{index}].terms[{term_index}].weight",
                )
                if weight != 0.0:
                    terms.append({"process": pid, "weight": weight})
        lo = raw.get("lo_process")
        signal = raw.get("signal_process")
        if lo is not None or signal is not None:
            for role, pid in (("lo_process", lo), ("signal_process", signal)):
                if pid is not None and pid not in by_id:
                    raise ProcessError(
                        "unknown_process",
                        f"bindings[{index}].{role} 引用未知过程 {pid!r}",
                    )
            if lo is not None:
                terms.append({"process": str(lo), "weight": 1.0})
            if signal is not None and not bool(raw.get("signal_phase_applied", False)):
                terms.append({"process": str(signal), "weight": -1.0})
        # Combine duplicate process terms so common-mode terms cancel exactly.
        merged_terms: dict[str, float] = {}
        for term in terms:
            merged_terms[term["process"]] = merged_terms.get(term["process"], 0.0) + term["weight"]
        combined = [
            {"process": pid, "weight": weight}
            for pid, weight in merged_terms.items()
            if weight != 0.0
        ]
        event_kind = raw.get("event_kind", "*")
        if not isinstance(event_kind, str) or not event_kind:
            raise ProcessError("invalid_process", f"bindings[{index}].event_kind 无效")
        bindings.append(
            {
                "instances": inst_list,
                "event_kind": event_kind,
                "param": param,
                "terms": combined,
                "signal_phase_applied": bool(raw.get("signal_phase_applied", False)),
            }
        )
    branch_policy = spec.get("branch_policy", "same")
    if branch_policy not in {"same", "independent", "paired"}:
        raise ProcessError("invalid_process", f"不支持的随机分支策略 {branch_policy!r}")
    branch_tag = spec.get("branch_tag")
    if branch_tag is not None and (not isinstance(branch_tag, str) or not branch_tag):
        raise ProcessError("invalid_process", "branch_tag 必须是非空字符串")
    seed = spec.get("seed", 0)
    repeat = spec.get("repeat", 0)
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise ProcessError("invalid_process", "seed 必须是整数")
    if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < 0:
        raise ProcessError("invalid_process", "repeat 必须是非负整数")
    return {
        "schema": PROCESS_SCHEMA,
        "algorithm": algorithm,
        "seed": seed,
        "repeat": repeat,
        "processes": procs,
        "bindings": bindings,
        "branch_policy": branch_policy,
        "branch_tag": branch_tag,
    }


def _source_label(process: Mapping[str, Any], algorithm: str) -> str:
    return f"{algorithm}:{process['domain']}:{process['id']}"


@dataclass(frozen=True)
class ProcessState:
    """Immutable process configuration, memory and current-slot cache."""

    spec: Mapping[str, Any]
    identity: Mapping[str, Any]
    seed: int
    repeat: int
    algorithm: str
    branch_policy: str
    branch_tag: str | None
    memory: Mapping[str, float]
    cached_slot: int | None
    cached_values: Mapping[str, float]
    fingerprint: str
    _processes: tuple[Mapping[str, Any], ...] = field(default=(), repr=False, compare=False)
    _bindings: tuple[Mapping[str, Any], ...] = field(default=(), repr=False, compare=False)

    def copy(self) -> ProcessState:
        return ProcessState(
            spec=MappingProxyType(copy.deepcopy(dict(self.spec))),
            identity=MappingProxyType(copy.deepcopy(dict(self.identity))),
            seed=self.seed,
            repeat=self.repeat,
            algorithm=self.algorithm,
            branch_policy=self.branch_policy,
            branch_tag=self.branch_tag,
            memory=MappingProxyType(dict(self.memory)),
            cached_slot=self.cached_slot,
            cached_values=MappingProxyType(dict(self.cached_values)),
            fingerprint=self.fingerprint,
            _processes=self._processes,
            _bindings=self._bindings,
        )

    def process(self, ident: str) -> Mapping[str, Any]:
        for item in self._processes:
            if item["id"] == ident:
                return item
        raise ProcessError("unknown_process", f"未知过程 {ident!r}")


def process_fingerprint(state: ProcessState) -> str:
    """Stable digest of process configuration, identity and random state."""

    if not isinstance(state, ProcessState):
        raise TypeError("process_fingerprint expects a ProcessState")
    return _hash_payload(
        {
            "spec": dict(state.spec),
            "identity": dict(state.identity),
            "seed": state.seed,
            "repeat": state.repeat,
            "algorithm": state.algorithm,
            "branch_policy": state.branch_policy,
            "branch_tag": state.branch_tag,
            "memory": dict(state.memory),
            "cached_slot": state.cached_slot,
            "cached_values": dict(state.cached_values),
        }
    )


def initialize_processes(
    spec: Mapping[str, Any], identity: Mapping[str, Any] | str
) -> ProcessState:
    """Validate a process spec and build a fresh state with reset memory."""

    normalized = validate_process_spec(spec)
    if isinstance(identity, str):
        ident: dict[str, Any] = {"identity": identity}
    elif isinstance(identity, Mapping):
        ident = copy.deepcopy(dict(identity))
    else:
        raise ProcessError("invalid_process", "identity 必须是对象或字符串")
    seed = ident.get("seed", normalized["seed"])
    repeat = ident.get("repeat", normalized["repeat"])
    if not isinstance(seed, int) or isinstance(seed, bool):
        raise ProcessError("invalid_process", "identity.seed 必须是整数")
    if not isinstance(repeat, int) or isinstance(repeat, bool) or repeat < 0:
        raise ProcessError("invalid_process", "identity.repeat 必须是非负整数")
    memory: dict[str, float] = {}
    for proc in normalized["processes"]:
        if proc["kind"] == "ar1":
            initial = float(proc["initial"])
            init_std = float(proc.get("initial_std", 0.0))
            if init_std > 0.0:
                rng = event_rng(
                    seed,
                    repeat,
                    _source_label(proc, normalized["algorithm"]),
                    EventKey(proc["id"], "out", -1, "phase"),
                )
                initial = float(proc["mean"]) + (
                    initial - float(proc["mean"]) + init_std * float(rng.normal())
                )
            memory[proc["id"]] = initial
    spec_copy = MappingProxyType(copy.deepcopy(normalized))
    ident_proxy = MappingProxyType(ident)
    algorithm = normalized["algorithm"]
    # The P3 addressing is already separate per declared process; the
    # fingerprint includes identity and branch parameters so different repeats
    # or random policies never share a resumable identity.
    fingerprint = _hash_payload(
        {
            "spec_hash": _hash_payload(normalized),
            "identity": ident,
            "seed": seed,
            "repeat": repeat,
            "algorithm": algorithm,
            "branch_policy": normalized["branch_policy"],
            "branch_tag": normalized["branch_tag"],
            "memory": memory,
            "cached_slot": None,
            "cached_values": {},
        }
    )
    return ProcessState(
        spec=spec_copy,
        identity=ident_proxy,
        seed=seed,
        repeat=repeat,
        algorithm=algorithm,
        branch_policy=normalized["branch_policy"],
        branch_tag=normalized["branch_tag"],
        memory=MappingProxyType(memory),
        cached_slot=None,
        cached_values=MappingProxyType({}),
        fingerprint=fingerprint,
        _processes=tuple(MappingProxyType(item) for item in normalized["processes"]),
        _bindings=tuple(MappingProxyType(item) for item in normalized["bindings"]),
    )


def _source_key_for_branch(
    process: Mapping[str, Any], algorithm: str, branch_policy: str, branch_tag: str | None
) -> str:
    label = _source_label(process, algorithm)
    if branch_policy == "independent":
        suffix = branch_tag or "branch"
        return f"{label}:branch:{suffix}"
    # "same" and "paired" share the parent's innovation address.
    return label


def _step_process(
    proc: Mapping[str, Any],
    slot: int,
    state: ProcessState,
) -> float:
    kind = proc["kind"]
    if kind in {"fixed", "none", "zero"}:
        return float(proc["value"])
    if kind == "trajectory":
        trajectory = proc["trajectory"]
        if slot < 0 or slot >= len(trajectory):
            raise ProcessError(
                "process_trajectory_exhausted",
                f"{proc['id']}: trajectory 没有槽 {slot} 的值",
                details={"process": proc["id"], "slot": slot, "length": len(trajectory)},
            )
        return float(trajectory[slot])
    label = _source_key_for_branch(proc, state.algorithm, state.branch_policy, state.branch_tag)
    rng = event_rng(state.seed, state.repeat, label, EventKey(proc["id"], "out", slot, "phase"))
    z = float(rng.normal())
    mean = float(proc["mean"])
    sigma = float(proc["sigma"])
    if kind == "independent":
        return mean + sigma * z
    if kind == "ar1":
        a = float(proc["a"])
        previous = float(state.memory.get(proc["id"], proc["initial"]))
        innovation = sigma * math.sqrt(1.0 - a * a) * z
        return mean + a * (previous - mean) + innovation
    raise ProcessError("invalid_process", f"{proc['id']}: 未知过程类型 {kind!r}")


def advance_processes(state: ProcessState, slot: int) -> tuple[ProcessState, dict[str, float]]:
    """Advance every physical process source to absolute ``slot`` once.

    Re-requesting the cached slot returns the identical values without
    consuming randomness.  Moving to a later slot evolves each process once
    per intermediate slot so AR(1) memory stays well defined; moving backwards
    is rejected.
    """

    if not isinstance(state, ProcessState):
        raise TypeError("advance_processes expects a ProcessState")
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        raise ProcessError("invalid_process", "slot 必须是非负整数")
    if state.cached_slot == slot:
        return state.copy(), dict(state.cached_values)
    if state.cached_slot is not None and slot < state.cached_slot:
        raise ProcessError(
            "process_slot_regressed",
            f"过程已推进到槽 {state.cached_slot}，不能回到槽 {slot}",
            details={"cached_slot": state.cached_slot, "requested_slot": slot},
        )
    start = 0 if state.cached_slot is None else state.cached_slot + 1
    current = state
    values: dict[str, float] = {}
    for current_slot in range(start, slot + 1):
        memory = dict(current.memory)
        values = {}
        for proc in current._processes:
            value = _step_process(proc, current_slot, current)
            values[proc["id"]] = value
            if proc["kind"] == "ar1":
                memory[proc["id"]] = value
        current = ProcessState(
            spec=current.spec,
            identity=current.identity,
            seed=current.seed,
            repeat=current.repeat,
            algorithm=current.algorithm,
            branch_policy=current.branch_policy,
            branch_tag=current.branch_tag,
            memory=MappingProxyType(memory),
            cached_slot=current_slot,
            cached_values=MappingProxyType(values),
            fingerprint="",
            _processes=current._processes,
            _bindings=current._bindings,
        )
    fp = process_fingerprint(current)
    current = ProcessState(
        spec=current.spec,
        identity=current.identity,
        seed=current.seed,
        repeat=current.repeat,
        algorithm=current.algorithm,
        branch_policy=current.branch_policy,
        branch_tag=current.branch_tag,
        memory=current.memory,
        cached_slot=current.cached_slot,
        cached_values=current.cached_values,
        fingerprint=fp,
        _processes=current._processes,
        _bindings=current._bindings,
    )
    return current.copy(), values


def retarget_process_state(
    state: ProcessState,
    *,
    branch_policy: str,
    branch_tag: str | None,
    spec_patch: Mapping[str, Any] | None = None,
) -> ProcessState:
    """Clone a process state at a committed boundary with a new future policy.

    Memory and the cached slot are inherited; subsequent innovations use the
    new policy/tag while already generated values never change.
    """

    if branch_policy not in {"same", "independent", "paired"}:
        raise ProcessError("invalid_process", f"不支持的随机分支策略 {branch_policy!r}")
    if not isinstance(state, ProcessState):
        raise TypeError("retarget_process_state expects a ProcessState")
    spec = copy.deepcopy(dict(state.spec))
    spec["branch_policy"] = branch_policy
    spec["branch_tag"] = branch_tag
    if spec_patch:
        spec.update(copy.deepcopy(dict(spec_patch)))
    normalized = validate_process_spec(spec)
    current = ProcessState(
        spec=MappingProxyType(copy.deepcopy(normalized)),
        identity=state.identity,
        seed=state.seed,
        repeat=state.repeat,
        algorithm=state.algorithm,
        branch_policy=branch_policy,
        branch_tag=branch_tag,
        memory=state.memory,
        cached_slot=state.cached_slot,
        cached_values=state.cached_values,
        fingerprint="",
        _processes=state._processes,
        _bindings=tuple(MappingProxyType(item) for item in normalized["bindings"]),
    )
    fp = process_fingerprint(current)
    return ProcessState(
        spec=current.spec,
        identity=current.identity,
        seed=current.seed,
        repeat=current.repeat,
        algorithm=current.algorithm,
        branch_policy=current.branch_policy,
        branch_tag=current.branch_tag,
        memory=current.memory,
        cached_slot=current.cached_slot,
        cached_values=current.cached_values,
        fingerprint=fp,
        _processes=current._processes,
        _bindings=current._bindings,
    )


def relative_phase_angle(
    phi_set: float,
    delta_lo: float,
    delta_signal: float = 0.0,
    *,
    signal_phase_applied: bool = False,
) -> float:
    """Apply the shared relative-angle convention ``phi_set + dLO - dSignal``.

    When the signal drift has already been applied to the optical state, the
    signal term is omitted so it is never subtracted twice.
    """

    value = float(phi_set) + float(delta_lo)
    if not signal_phase_applied:
        value -= float(delta_signal)
    if not math.isfinite(value):
        raise ProcessError("invalid_process_value", "相对测量角必须有限")
    return float(real_phi(value, "relative_phase"))


def resolve_reference_inputs(
    event_kind: str,
    instance: str,
    params: Mapping[str, Any],
    state: ProcessState,
    *,
    aliases: Sequence[str] = (),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Apply process bindings to a reference-propagation device.

    Unlike :func:`resolve_event_inputs`, this returns both the updated
    parameter mapping and a provenance list of every matched binding/process
    value so callers can record shared versus independent drift sources.  All
    reads use the current slot cache; no additional randomness is drawn.
    """

    if not isinstance(state, ProcessState):
        raise TypeError("resolve_reference_inputs expects a ProcessState")
    if state.cached_slot is None:
        raise ProcessError(
            "process_not_advanced", "resolve_reference_inputs 前必须先推进到当前槽"
        )
    accepted = {str(event_kind), *{str(item) for item in aliases}}
    out = dict(params)
    sources: list[dict[str, Any]] = []
    for binding in state._bindings:
        kind = str(binding["event_kind"])
        if kind != "*" and kind not in accepted:
            continue
        instances = binding["instances"]
        if "*" not in instances and instance not in instances:
            continue
        param = str(binding["param"])
        delta = 0.0
        terms: list[dict[str, Any]] = []
        for term in binding["terms"]:
            pid = str(term["process"])
            if pid not in state.cached_values:
                raise ProcessError(
                    "unknown_process_value", f"当前槽缓存中没有过程 {pid!r} 的值"
                )
            value = float(term["weight"]) * float(state.cached_values[pid])
            delta += value
            terms.append(
                {
                    "process": pid,
                    "weight": float(term["weight"]),
                    "value": float(state.cached_values[pid]),
                    "contribution": value,
                }
            )
        base = out.get(param, 0.0)
        if isinstance(base, complex):
            raise ProcessError(
                "invalid_process_value",
                f"{instance}.{param}: 参考传播过程绑定不支持复数参数",
            )
        value_out = float(base) + delta
        if not math.isfinite(value_out):
            raise ProcessError(
                "invalid_process_value", f"{instance}.{param}: 参数不是有限值"
            )
        out[param] = value_out
        sources.append(
            {
                "event_kind": kind,
                "instance": instance,
                "param": param,
                "delta": float(delta),
                "terms": terms,
                "slot": int(state.cached_slot),
                "algorithm": state.algorithm,
                "seed": state.seed,
                "repeat": state.repeat,
            }
        )
    return out, sources


def resolve_event_inputs(
    event: Any,
    state: ProcessState,
    controls: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply process terms to one event's resolved parameters.

    ``controls`` are the already-resolved base parameters (including pending
    feed-forward values).  Bindings match by event kind and instance; every
    term reads the cached value for the current slot, never drawing new
    randomness.  Homodyne relative phase follows
    ``phi_eff = phi_set + delta_LO - delta_signal``; when the optical signal
    phase is already applied the binding omits the signal subtraction.
    """

    if not isinstance(state, ProcessState):
        raise TypeError("resolve_event_inputs expects a ProcessState")
    if state.cached_slot is None:
        raise ProcessError("process_not_advanced", "resolve_event_inputs 前必须先推进到当前槽")
    base: dict[str, Any] = dict(event.params)
    if controls is not None:
        base.update(dict(controls))
    params = dict(base)
    matched = False
    for binding in state._bindings:
        if binding["event_kind"] != "*" and binding["event_kind"] != event.kind:
            continue
        instances = binding["instances"]
        if "*" not in instances and event.instance not in instances:
            continue
        param = binding["param"]
        matched = True
        delta = 0.0
        for term in binding["terms"]:
            pid = term["process"]
            if pid not in state.cached_values:
                raise ProcessError(
                    "unknown_process_value",
                    f"当前槽缓存中没有过程 {pid!r} 的值",
                )
            delta += float(term["weight"]) * float(state.cached_values[pid])
        current = params.get(param, base.get(param, 0.0))
        if isinstance(current, complex):
            value: Any = current + delta
        else:
            value = float(current) + delta
        if event.kind in {"beamsplitter", "phase", "homodyne"} and param in {
            "theta",
            "phi",
        }:
            if isinstance(value, complex) or not math.isfinite(float(value)):
                raise ProcessError(
                    "invalid_process_value", f"{event.instance}.{param}: 角度必须有限实数"
                )
            value = real_phi(float(value), f"{event.kind}.{param}")
        elif not isinstance(value, complex) and not math.isfinite(float(value)):
            raise ProcessError("invalid_process_value", f"{event.instance}.{param}: 参数不是有限值")
        params[param] = value
    return params
