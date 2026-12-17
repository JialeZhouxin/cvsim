"""P3A run adapter: network design -> plan/config/queries -> progressive updates.

This module is pure Python and does not import FastAPI.  ``prepare_run``
freezes a design and validates settings, compiles every measurement setting,
builds theory queries, and runs the streaming memory preflight without
allocating any physical state.  ``iter_run`` starts each setting cold and
yields one update per committed slot plus finalization/completion updates.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

import numpy as np

from cvsim.tdm.budget import enforce_stream_budget, estimate_stream_memory
from cvsim.tdm.compiler import Plan, compile_network
from cvsim.tdm.config import (
    OBSERVATION_STAGES,
    RunConfig,
    config_fingerprint,
    validate_config,
)
from cvsim.tdm.errors import BudgetError, CausalCycleError, NetworkError, TdmError
from cvsim.tdm.moments import (
    MomentQuery,
    MomentTarget,
    MomentTerm,
    finalize_moments,
    initialize_moments,
    moment_fingerprint,
    validate_moment_queries,
)
from cvsim.tdm.network import EventKey
from cvsim.tdm.network_io import (
    NetworkDesign,
    NetworkDesignError,
    build_network,
    diagnostic,
    dump_design,
    parse_design,
)
from cvsim.tdm.runtime import initialize, step_slot
from cvsim.tdm.xingqi import (
    XINGQI_VACUUM_NORM,
    XingqiSpec,
    xingqi_nullifier_query,
    xingqi_nullifier_targets,
    xingqi_output_query,
)

__all__ = [
    "DEFAULT_BUDGET_BYTES",
    "MAX_STORED_ITEMS",
    "RUN_LIMITS",
    "NetworkRunError",
    "SettingRun",
    "PreparedRun",
    "RunUpdate",
    "prepare_run",
    "iter_run",
    "stable_mode_key",
    "serialize_moment_result",
    "summarize_prepared",
]

DEFAULT_BUDGET_BYTES = 64 * 1024 * 1024
MAX_STORED_ITEMS = 200_000
RUN_LIMITS: dict[str, int] = {
    "max_total_slots": 100_000,
    "max_delay_slots": 4096,
    "max_events_per_slot": 2048,
    "max_instances": 512,
    "max_connections": 1024,
    "max_targets": 64,
    "max_budget_bytes": 1 << 30,
}
SETTINGS_KEYS = {
    "mode",
    "warmup_slots",
    "acquisition_slots",
    "history",
    "budget_bytes",
    "seed",
    "repeat",
    "gate_impl",
    "check_policy",
    "quadratures",
    "observe",
    "processes",
}
_XINGQI_LETTERS = ("A", "B", "C", "D")


class NetworkRunError(TdmError):
    """Structured preparation/run error shared with the HTTP boundary."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        diagnostics: Sequence[dict[str, Any]] = (),
        suggestion: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.diagnostics = tuple(diagnostics)
        self.suggestion = suggestion
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class SettingRun:
    """One physically compiled measurement setting (default, or x/p axes)."""

    name: str
    design: NetworkDesign
    plan: Plan
    config: RunConfig
    queries: tuple[MomentQuery, ...]
    estimate: dict[str, Any]
    plan_version: str
    config_version: str
    query_version: str | None
    mode: str
    history: str
    warmup_slots: int
    acquisition_slots: int
    total_slots: int
    app_reserve_bytes: int
    has_keep: bool


@dataclass(frozen=True)
class PreparedRun:
    """Frozen, validated run description; iter_run can be called repeatedly."""

    design: NetworkDesign
    design_id: str
    revision: int
    settings: dict[str, Any]
    mode: str
    history: str
    budget_bytes: int
    warmup_slots: int
    acquisition_slots: int
    total_slots: int
    setting_runs: tuple[SettingRun, ...]
    xingqi: dict[str, Any] | None
    fingerprint: str


@dataclass(frozen=True)
class RunUpdate:
    """One progressive update yielded by :func:`iter_run`."""

    setting: str
    event: str
    status: str
    completed_slots: int
    last_slot: int | None
    total_slots: int
    warmup_slots: int
    acquisition_slots: int
    slot: int | None
    records: tuple[dict[str, Any], ...]
    moment_results: tuple[dict[str, Any], ...]
    retained: dict[str, Any] | None


def stable_mode_key(key: EventKey) -> str:
    """Canonical stable key label for a TDM event/mode identity."""

    return f"{key.instance}.{key.port}@{key.slot}:{key.op}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _diag(
    code: str,
    message: str,
    *,
    instance: str | None = None,
    port: str | None = None,
    connection_id: str | None = None,
    path: str | None = None,
    slot_range: list[int] | None = None,
) -> dict[str, Any]:
    return diagnostic(
        code,
        message,
        instance=instance,
        port=port,
        connection_id=connection_id,
        path=path,
        slot_range=slot_range,
    )


def _raise_settings(message: str, path: str, code: str = "invalid_settings") -> None:
    raise NetworkRunError(
        code,
        message,
        diagnostics=(_diag(code, message, path=path),),
    )


def _normalize_settings(
    design: NetworkDesign, settings: Any
) -> dict[str, Any]:
    base: dict[str, Any] = dict(design.run_defaults)
    base.setdefault("observe", [])
    if settings is not None:
        if not isinstance(settings, Mapping):
            _raise_settings("settings 必须是对象", "settings")
        for key in settings:
            if key not in SETTINGS_KEYS:
                _raise_settings(f"不支持的运行设置 {key!r}", f"settings.{key}")
        base.update(settings)
    mode = base.get("mode", "sample")
    if mode not in ("theory", "sample"):
        _raise_settings(
            f"不支持的运行模式 {mode!r}，只支持 theory 或 sample",
            "settings.mode",
            code="unsupported_mode",
        )
    warmup = base.get("warmup_slots", 0)
    if not _is_int(warmup) or warmup < 0:
        _raise_settings("warmup_slots 必须是非负整数", "settings.warmup_slots")
    acquisition = base.get("acquisition_slots", 8)
    if not _is_int(acquisition) or acquisition < 1:
        _raise_settings("acquisition_slots 必须是正整数", "settings.acquisition_slots")
    history = base.get("history", "bounded")
    if history not in ("bounded", "full"):
        _raise_settings("history 必须是 bounded 或 full", "settings.history")
    budget_raw = base.get("budget_bytes")
    if budget_raw is None:
        budget = DEFAULT_BUDGET_BYTES
    elif not _is_int(budget_raw) or budget_raw < 1:
        _raise_settings("budget_bytes 必须是正整数", "settings.budget_bytes")
    else:
        budget = int(budget_raw)
    if budget > RUN_LIMITS["max_budget_bytes"]:
        _raise_settings(
            f"budget_bytes 不能超过 {RUN_LIMITS['max_budget_bytes']}",
            "settings.budget_bytes",
        )
    seed = base.get("seed", 0)
    if not _is_int(seed) or seed < 0:
        _raise_settings("seed 必须是非负整数", "settings.seed")
    repeat = base.get("repeat", 0)
    if not _is_int(repeat) or repeat < 0:
        _raise_settings("repeat 必须是非负整数", "settings.repeat")
    gate_impl = base.get("gate_impl", "local")
    if gate_impl not in ("local", "dense"):
        _raise_settings("gate_impl 必须是 local 或 dense", "settings.gate_impl")
    check_policy = base.get("check_policy", "slot")
    if check_policy not in ("slot", "strict"):
        _raise_settings("check_policy 必须是 slot 或 strict", "settings.check_policy")
    quadratures_raw = base.get("quadratures", ["x"])
    if not isinstance(quadratures_raw, list):
        _raise_settings("quadratures 必须是数组", "settings.quadratures")
    quadratures: list[str] = []
    for index, item in enumerate(quadratures_raw):
        if item not in ("x", "p") or item in quadratures:
            _raise_settings(
                "quadratures 只能包含互不重复的 x 或 p",
                f"settings.quadratures[{index}]",
            )
        quadratures.append(item)
    observe_raw = base.get("observe", [])
    if not isinstance(observe_raw, (list, tuple)):
        _raise_settings("observe 必须是数组", "settings.observe")
    observe: list[str] = []
    for index, stage in enumerate(observe_raw):
        if stage not in OBSERVATION_STAGES or stage in observe:
            _raise_settings(
                "observe 只能包含互不重复的 pre_measure/post_measure/slot_end",
                f"settings.observe[{index}]",
            )
        observe.append(str(stage))
    processes_raw = base.get("processes")
    processes: dict[str, Any] | None = None
    if processes_raw is not None:
        from cvsim.tdm.processes import ProcessError, validate_process_spec

        try:
            processes = dict(validate_process_spec(processes_raw))
        except ProcessError as exc:
            _raise_settings(str(exc), "settings.processes")
    out = {
        "mode": mode,
        "warmup_slots": int(warmup),
        "acquisition_slots": int(acquisition),
        "history": history,
        "budget_bytes": int(budget),
        "seed": int(seed),
        "repeat": int(repeat),
        "gate_impl": gate_impl,
        "check_policy": check_policy,
        "quadratures": quadratures,
        "observe": observe,
    }
    if processes is not None:
        out["processes"] = processes
    return out


def _compile_design(design: NetworkDesign) -> Plan:
    try:
        network = build_network(design)
        return compile_network(network)
    except CausalCycleError as exc:
        path_text = " -> ".join(exc.labels) if exc.labels else None
        instance = exc.path[0] if exc.path else None
        raise NetworkRunError(
            "causal_cycle",
            str(exc),
            diagnostics=(
                _diag(
                    "causal_cycle",
                    str(exc),
                    instance=instance,
                    path=path_text,
                ),
            ),
            details={
                "path": list(exc.path),
                "edges": [list(edge) for edge in exc.edges],
                "labels": list(exc.labels),
            },
        ) from exc
    except NetworkDesignError as exc:
        raise NetworkRunError(
            exc.code,
            str(exc),
            diagnostics=(exc.to_diagnostic(),),
            details={"path": exc.path},
        ) from exc
    except NetworkError as exc:
        code = exc.reason or "invalid_network"
        raise NetworkRunError(
            code,
            str(exc),
            diagnostics=(
                _diag(
                    code,
                    str(exc),
                    instance=getattr(exc, "instance", None),
                    port=getattr(exc, "port", None),
                ),
            ),
        ) from exc


def _scale_check_plan(
    plan: Plan, settings: Mapping[str, Any], design: NetworkDesign
) -> None:
    total_slots = int(settings["warmup_slots"]) + int(settings["acquisition_slots"])
    limit = RUN_LIMITS["max_total_slots"]
    if total_slots > limit:
        # Constant-cost guard before any slot-looping memory estimator.
        path = (
            "settings.acquisition_slots"
            if int(settings["acquisition_slots"]) >= int(settings["warmup_slots"])
            else "settings.warmup_slots"
        )
        message = f"预热加采集共 {total_slots} 槽，超过运行上限 {limit}"
        raise NetworkRunError(
            "scale_limit",
            message,
            diagnostics=(_diag("scale_limit", message, path=path),),
            suggestion="缩短预热或采集槽数，或拆分实验后分别运行。",
            details={"total_slots": total_slots, "limit": limit},
        )
    if len(plan.events) > RUN_LIMITS["max_events_per_slot"]:
        message = (
            f"每槽事件数 {len(plan.events)} 超过上限 "
            f"{RUN_LIMITS['max_events_per_slot']}"
        )
        raise NetworkRunError(
            "scale_limit",
            message,
            diagnostics=(_diag("scale_limit", message, path="network.instances"),),
            details={"events": len(plan.events)},
        )
    if plan.delays:
        delay_id, max_delay = max(plan.delays.items(), key=lambda item: item[1])
        if int(max_delay) > RUN_LIMITS["max_delay_slots"]:
            message = (
                f"延时器 {delay_id!r} 的槽数 {max_delay} 超过上限 "
                f"{RUN_LIMITS['max_delay_slots']}"
            )
            raise NetworkRunError(
                "scale_limit",
                message,
                diagnostics=(
                    _diag("scale_limit", message, instance=delay_id, path="network"),
                ),
                details={"delay": int(max_delay), "instance": delay_id},
            )
    if len(design.instances) > RUN_LIMITS["max_instances"]:
        message = f"实例数 {len(design.instances)} 超过上限 {RUN_LIMITS['max_instances']}"
        raise NetworkRunError(
            "scale_limit",
            message,
            diagnostics=(_diag("scale_limit", message, path="network.instances"),),
        )
    if len(design.connections) > RUN_LIMITS["max_connections"]:
        message = (
            f"连线数 {len(design.connections)} 超过上限 "
            f"{RUN_LIMITS['max_connections']}"
        )
        raise NetworkRunError(
            "scale_limit",
            message,
            diagnostics=(_diag("scale_limit", message, path="network.connections"),),
        )


def _canonical_design_terms(
    terms: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, int], float]:
    out: dict[tuple[str, int], float] = {}
    for term in terms:
        weight = float(term.get("weight", 1.0))
        if weight == 0.0:
            continue
        key = (str(term.get("instance")), int(term.get("offset", 0)))
        out[key] = out.get(key, 0.0) + weight
    return {key: value for key, value in out.items() if value != 0.0}


def _standard_xingqi_targets(
    roles: Mapping[str, str], readout_offset: int
) -> dict[str, dict[tuple[str, int], float]]:
    mapping = {f"HD_{letter}": roles[letter] for letter in _XINGQI_LETTERS}
    standards: dict[str, dict[tuple[str, int], float]] = {}

    def add(target: MomentTarget) -> None:
        out: dict[tuple[str, int], float] = {}
        for term in target.terms:
            instance = mapping.get(term.instance, term.instance)
            out[(instance, int(term.offset))] = (
                out.get((instance, int(term.offset)), 0.0) + float(term.weight)
            )
        standards[target.name] = {
            key: value for key, value in out.items() if value != 0.0
        }

    for quadrature in ("x", "p"):
        for target in xingqi_nullifier_targets(
            quadrature, readout_offset=readout_offset
        ):
            add(target)
    spec = XingqiSpec(readout_offset=readout_offset, name="xingqi_standard")
    for target in xingqi_output_query(spec, "x").targets:
        add(target)
    return standards


def _xingqi_weights_standard(
    design: NetworkDesign, roles: Mapping[str, str], readout_offset: int
) -> bool:
    standards = _standard_xingqi_targets(roles, readout_offset)
    for target in design.observations.get("targets", []):
        name = target.get("name")
        if name not in standards:
            continue
        actual = _canonical_design_terms(target.get("terms", []))
        expected = standards[name]
        if set(actual) != set(expected):
            return False
        if not all(
            math.isclose(actual[key], expected[key], rel_tol=0.0, abs_tol=1e-12)
            for key in expected
        ):
            return False
    return True


def _validate_xingqi_binding(
    design: NetworkDesign,
) -> tuple[dict[str, str], int, bool] | None:
    xingqi = design.observations.get("xingqi")
    if xingqi is None:
        return None
    roles_raw = xingqi.get("roles", {})
    instances = {item["id"]: item for item in design.instances}
    roles: dict[str, str] = {}
    used: dict[str, str] = {}
    for letter in _XINGQI_LETTERS:
        path = f"observations.xingqi.roles.{letter}"
        instance_id = roles_raw.get(letter)
        if not isinstance(instance_id, str) or not instance_id:
            message = f"缺少角色 {letter} 的零差绑定"
            raise NetworkRunError(
                "xingqi_binding",
                message,
                diagnostics=(_diag("xingqi_binding", message, path=path),),
                suggestion="在观测设置里为 A、B、C、D 各绑定一个零差探测器。",
            )
        if instance_id not in instances:
            message = f"角色 {letter} 绑定的实例 {instance_id!r} 不存在"
            raise NetworkRunError(
                "xingqi_binding",
                message,
                diagnostics=(
                    _diag(
                        "xingqi_binding",
                        message,
                        instance=instance_id,
                        path=path,
                    ),
                ),
            )
        if instance_id in used:
            message = (
                f"实例 {instance_id!r} 同时绑定到角色 {used[instance_id]} 和 {letter}"
            )
            raise NetworkRunError(
                "xingqi_binding",
                message,
                diagnostics=(
                    _diag(
                        "xingqi_binding",
                        message,
                        instance=instance_id,
                        path=path,
                    ),
                ),
            )
        inst = instances[instance_id]
        if inst["kind"] != "homodyne":
            message = f"角色 {letter} 只能绑定零差探测器，{instance_id!r} 是 {inst['kind']}"
            raise NetworkRunError(
                "xingqi_binding",
                message,
                diagnostics=(
                    _diag(
                        "xingqi_binding",
                        message,
                        instance=instance_id,
                        path=path,
                    ),
                ),
            )
        phi = inst.get("params", {}).get("phi", 0.0)
        if isinstance(phi, Mapping):
            message = (
                f"绑定零差 {instance_id!r} 的角度是读数控制引用，"
                "不能再被 x/p 测量设置覆盖"
            )
            raise NetworkRunError(
                "xingqi_binding",
                message,
                diagnostics=(
                    _diag(
                        "xingqi_binding",
                        message,
                        instance=instance_id,
                        path=path,
                    ),
                ),
            )
        used[instance_id] = letter
        roles[letter] = instance_id
    readout_offset = int(xingqi.get("readout_offset", 128))
    weights_standard = _xingqi_weights_standard(design, roles, readout_offset)
    return roles, readout_offset, weights_standard


def _general_query(
    design: NetworkDesign,
    *,
    start_slot: int,
) -> MomentQuery | None:
    targets_raw = design.observations.get("targets", [])
    if not targets_raw:
        return None
    instances = {item["id"]: item for item in design.instances}
    targets: list[MomentTarget] = []
    for t_index, target in enumerate(targets_raw):
        terms: list[MomentTerm] = []
        for term_index, term in enumerate(target.get("terms", [])):
            path = f"observations.targets[{t_index}].terms[{term_index}]"
            instance_id = str(term["instance"])
            port = term.get("port", "out")
            if port not in (None, "out"):
                message = f"观测项 {instance_id!r} 只支持端口 'out'，收到 {port!r}"
                raise NetworkRunError(
                    "invalid_observations",
                    message,
                    diagnostics=(
                        _diag(
                            "invalid_observations",
                            message,
                            instance=instance_id,
                            port=str(port),
                            path=f"{path}.port",
                        ),
                    ),
                )
            if instance_id not in instances:
                message = f"观测项引用了不存在的实例 {instance_id!r}"
                raise NetworkRunError(
                    "invalid_observations",
                    message,
                    diagnostics=(
                        _diag(
                            "invalid_observations",
                            message,
                            instance=instance_id,
                            path=f"{path}.instance",
                        ),
                    ),
                )
            inst = instances[instance_id]
            if inst["kind"] != "homodyne":
                message = (
                    f"理论目标只能引用固定零差探测器，{instance_id!r} 是 {inst['kind']}"
                )
                raise NetworkRunError(
                    "invalid_observations",
                    message,
                    diagnostics=(
                        _diag(
                            "invalid_observations",
                            message,
                            instance=instance_id,
                            path=f"{path}.instance",
                        ),
                    ),
                )
            phi = inst.get("params", {}).get("phi", 0.0)
            if isinstance(phi, Mapping):
                message = f"零差 {instance_id!r} 的角度是读数控制引用，理论统计要求固定角"
                raise NetworkRunError(
                    "invalid_observations",
                    message,
                    diagnostics=(
                        _diag(
                            "invalid_observations",
                            message,
                            instance=instance_id,
                            path=f"{path}.instance",
                        ),
                    ),
                )
            terms.append(
                MomentTerm(
                    instance=instance_id,
                    offset=int(term["offset"]),
                    weight=float(term["weight"]),
                )
            )
        if not terms:
            message = f"观测目标 {target.get('name')!r} 没有读出项"
            raise NetworkRunError(
                "invalid_observations",
                message,
                diagnostics=(
                    _diag(
                        "invalid_observations",
                        message,
                        path=f"observations.targets[{t_index}].terms",
                    ),
                ),
            )
        targets.append(MomentTarget(name=str(target["name"]), terms=tuple(terms)))
    return MomentQuery(
        name="observations",
        targets=tuple(targets),
        starts=(int(start_slot),),
    )


def _remap_query(query: MomentQuery, roles: dict[str, str]) -> MomentQuery:
    mapping = {f"HD_{letter}": roles[letter] for letter in _XINGQI_LETTERS}
    targets = tuple(
        MomentTarget(
            name=target.name,
            terms=tuple(
                MomentTerm(
                    instance=mapping.get(term.instance, term.instance),
                    offset=term.offset,
                    weight=term.weight,
                )
                for term in target.terms
            ),
        )
        for target in query.targets
    )
    return MomentQuery(
        name=query.name,
        targets=targets,
        starts=query.starts,
        sliding_first=query.sliding_first,
        sliding_last=query.sliding_last,
        sliding_period=query.sliding_period,
    )


def _xingqi_queries(
    quadrature: str,
    roles: dict[str, str],
    readout_offset: int,
    start_slot: int,
) -> tuple[MomentQuery, ...]:
    spec = XingqiSpec(readout_offset=readout_offset, name="xingqi_workbench")
    nullifier = xingqi_nullifier_query(spec, quadrature, start_slot=start_slot)
    outputs = xingqi_output_query(spec, quadrature, start_slot=start_slot)
    return (_remap_query(nullifier, roles), _remap_query(outputs, roles))


def _effective_design(
    design: NetworkDesign, roles: dict[str, str], angle: float
) -> NetworkDesign:
    raw = dump_design(design)
    bound = set(roles.values())
    for instance in raw["network"]["instances"]:
        if instance["id"] in bound:
            instance["params"]["phi"] = float(angle)
    return parse_design(raw)


def _build_setting(
    design: NetworkDesign,
    effective: NetworkDesign,
    name: str,
    settings: Mapping[str, Any],
    *,
    roles: dict[str, str] | None,
    readout_offset: int,
    mode: str,
    include_general: bool = True,
) -> tuple[SettingRun, Plan, list[MomentQuery]]:
    plan = _compile_design(effective)
    _scale_check_plan(plan, settings, effective)
    history = str(settings["history"])
    observe = [str(stage) for stage in settings["observe"]]
    total_slots = int(settings["warmup_slots"]) + int(settings["acquisition_slots"])

    # Build and validate theory queries before bounded-history diagnostics so
    # unsupported observations fail with a precise code.
    queries: list[MomentQuery] = []
    if mode == "theory":
        for event in plan.events:
            if event.kind == "heterodyne":
                message = f"无条件理论统计不支持外差测量 {event.instance!r}"
                raise NetworkRunError(
                    "invalid_observations",
                    message,
                    diagnostics=(
                        _diag(
                            "invalid_observations",
                            message,
                            instance=event.instance,
                            path="network.instances",
                        ),
                    ),
                )
        if plan.feedforward:
            binding = plan.feedforward[0]
            target = getattr(binding, "target_instance", None)
            message = f"无条件理论统计不支持前馈控制（目标 {target!r}）"
            raise NetworkRunError(
                "invalid_observations",
                message,
                diagnostics=(
                    _diag(
                        "invalid_observations",
                        message,
                        instance=target,
                        path="network.instances",
                    ),
                ),
            )
        if roles is not None:
            obs_start = design.observations.get("start_slot")
            start = readout_offset if obs_start is None else int(obs_start)
            queries.extend(_xingqi_queries(name, roles, readout_offset, start))
        if include_general:
            general_start = design.observations.get("start_slot")
            general_query = _general_query(
                design,
                start_slot=0 if general_start is None else int(general_start),
            )
            if general_query is not None:
                queries.append(general_query)
        if not queries:
            message = "理论统计至少需要一个固定零差目标"
            raise NetworkRunError(
                "invalid_observations",
                message,
                diagnostics=(
                    _diag(
                        "invalid_observations",
                        message,
                        path="observations.targets",
                    ),
                ),
            )
        target_total = sum(len(query.targets) for query in queries)
        if target_total > RUN_LIMITS["max_targets"]:
            message = (
                f"目标总数 {target_total} 超过上限 {RUN_LIMITS['max_targets']}"
            )
            raise NetworkRunError(
                "scale_limit",
                message,
                diagnostics=(
                    _diag("scale_limit", message, path="observations.targets"),
                ),
            )
        try:
            validate_moment_queries(plan, tuple(queries))
        except Exception as exc:
            message = f"理论观测与网络不兼容：{exc}"
            raise NetworkRunError(
                "invalid_observations",
                message,
                diagnostics=(
                    _diag(
                        "invalid_observations",
                        message,
                        path="observations.targets",
                    ),
                ),
            ) from exc

    measurement_mode: Literal["mean", "sample"] = (
        "mean" if mode == "theory" else "sample"
    )
    history_policy = cast(Literal["full", "bounded"], str(settings["history"]))
    gate_impl = cast(Literal["dense", "local"], str(settings["gate_impl"]))
    check_policy = cast(Literal["strict", "slot"], str(settings["check_policy"]))
    if history == "bounded":
        diagnostics_list: list[dict[str, Any]] = []
        if observe:
            message = "有界历史要求 observe=()，不能保留观察切面"
            diagnostics_list.append(
                _diag(
                    "bounded_observe",
                    message,
                    path="settings.observe",
                    slot_range=[0, total_slots],
                )
            )
        for event in plan.events:
            if event.kind == "keep":
                message = (
                    f"有界历史不支持保留端 {event.instance!r}，"
                    "保留输出会随槽数无限增长"
                )
                diagnostics_list.append(
                    _diag(
                        "bounded_keep",
                        message,
                        instance=event.instance,
                        port="in",
                    )
                )
        if plan.feedforward:
            binding = plan.feedforward[0]
            target = getattr(binding, "target_instance", None)
            message = f"有界历史不支持前馈控制（目标 {target!r}）"
            diagnostics_list.append(
                _diag(
                    "bounded_feedforward",
                    message,
                    instance=target,
                )
            )
        if diagnostics_list:
            full_config = RunConfig(
                measurement_mode=measurement_mode,
                seed=int(settings["seed"]),
                repeat=int(settings["repeat"]),
                budget_bytes=int(settings["budget_bytes"]),
                observe=(),
                gate_impl=gate_impl,
                history="full",
                check_policy=check_policy,
                processes=settings.get("processes"),
            )
            full_estimate: dict[str, Any] | None
            try:
                full_estimate = estimate_stream_memory(
                    plan,
                    full_config,
                    tuple(queries) if mode == "theory" else None,
                    slots=total_slots,
                )
            except Exception:
                full_estimate = None
            message = "有界历史与当前网络或设置不兼容"
            raise NetworkRunError(
                "bounded_incompatible",
                message,
                diagnostics=tuple(diagnostics_list),
                suggestion=(
                    "请显式选择有限全历史 history='full' 并确认预估内存在预算内，"
                    "或调整网络去掉保留端/前馈并清空观察切面。"
                ),
                details={
                    "full_history_estimate": full_estimate,
                    "suggested_settings": {"history": "full", "observe": []},
                },
            )

    config = RunConfig(
        measurement_mode=measurement_mode,
        seed=int(settings["seed"]),
        repeat=int(settings["repeat"]),
        budget_bytes=int(settings["budget_bytes"]),
        observe=tuple(observe),
        gate_impl=gate_impl,
        history=history_policy,
        check_policy=check_policy,
        processes=settings.get("processes"),
    )
    try:
        validate_config(plan, config)
    except Exception as exc:
        message = f"运行配置无效：{exc}"
        raise NetworkRunError(
            "invalid_settings",
            message,
            diagnostics=(_diag("invalid_settings", message, path="settings"),),
        ) from exc

    query_tuple = tuple(queries)
    query_arg: Sequence[MomentQuery] | None = (
        query_tuple if mode == "theory" else None
    )
    budget = int(settings["budget_bytes"])
    estimate: dict[str, Any]
    try:
        estimate = enforce_stream_budget(
            plan, config, query_arg, slots=total_slots
        )
    except BudgetError as exc:
        try:
            estimate = estimate_stream_memory(
                plan, config, query_arg, slots=total_slots
            )
        except Exception:
            estimate = {
                "estimated_peak_bytes": 0,
                "budget_bytes": budget,
                "mode_peak": 0,
            }
        reserve = _app_result_reserve_bytes(
            plan, config, query_tuple, total_slots, history
        )
        required = int(estimate["estimated_peak_bytes"]) + reserve
        _raise_budget_error(budget, estimate, reserve, required, str(exc), total_slots)
    reserve = _app_result_reserve_bytes(
        plan, config, query_tuple, total_slots, history
    )
    required = int(estimate["estimated_peak_bytes"]) + reserve
    if required > budget:
        _raise_budget_error(
            budget,
            estimate,
            reserve,
            required,
            (
                f"stream memory estimate {estimate['estimated_peak_bytes']} bytes "
                f"+ result reserve {reserve} bytes exceeds budget {budget} bytes"
            ),
            total_slots,
            slot_range=[0, total_slots],
        )
    query_version = (
        moment_fingerprint(query_tuple) if mode == "theory" else None
    )
    has_keep = any(event.kind == "keep" for event in plan.events)
    run = SettingRun(
        name=name,
        design=effective,
        plan=plan,
        config=config,
        queries=query_tuple,
        estimate=estimate,
        plan_version=plan.version,
        config_version=config_fingerprint(plan, config),
        query_version=query_version,
        mode=mode,
        history=history,
        warmup_slots=int(settings["warmup_slots"]),
        acquisition_slots=int(settings["acquisition_slots"]),
        total_slots=total_slots,
        app_reserve_bytes=reserve,
        has_keep=has_keep,
    )
    return run, plan, queries


def _raise_budget_error(
    budget: int,
    estimate: Mapping[str, Any],
    reserve: int,
    required: int,
    kernel_message: str,
    total_slots: int,
    *,
    slot_range: list[int] | None = None,
) -> None:
    message = (
        f"预估内存 {estimate['estimated_peak_bytes']} 字节加结果与响应预留 "
        f"{reserve} 字节（共 {required} 字节）超过预算 {budget} 字节"
    )
    suggestion = (
        "建议缩短采集或预热窗口、减少输出目标或保留端，或者提高 budget_bytes 后重试。"
    )
    raise NetworkRunError(
        "budget_exceeded",
        message,
        diagnostics=(
            _diag(
                "budget_exceeded",
                message,
                path="settings.budget_bytes",
                slot_range=slot_range or [0, total_slots],
            ),
        ),
        suggestion=suggestion,
        details={
            "budget_bytes": budget,
            "estimate": dict(estimate),
            "estimated_peak_bytes": int(estimate["estimated_peak_bytes"]),
            "app_reserve_bytes": reserve,
            "required_bytes": required,
            "kernel_message": kernel_message,
        },
    )


def _query_window_count(query: MomentQuery, total_slots: int) -> int:
    if query.starts:
        return len(query.starts)
    first = int(query.sliding_first or 0)
    period = max(1, int(query.sliding_period))
    last = (
        int(query.sliding_last)
        if query.sliding_last is not None
        else total_slots - 1
    )
    last = min(last, total_slots - 1)
    return (last - first) // period + 1 if last >= first else 0


def _app_result_reserve_bytes(
    plan: Plan,
    config: RunConfig,
    queries: Sequence[MomentQuery],
    total_slots: int,
    history: str,
) -> int:
    """Estimate memory for adapter-saved results plus response copies."""

    measurement_count = sum(
        1 for event in plan.events if event.kind in ("homodyne", "heterodyne")
    )
    records_bytes = 0
    if config.measurement_mode == "sample":
        records_bytes = total_slots * measurement_count * 160
    moment_bytes = 0
    for query in queries:
        b = len(query.targets)
        count = _query_window_count(query, total_slots)
        moment_bytes += count * (8 * (b + b * b) + 512)
    keep_count = sum(1 for event in plan.events if event.kind == "keep")
    retained_bytes = 0
    if history == "full" and keep_count:
        # Full history stores one retained summary per slot; slot t has
        # keep_count * t retained modes, so total memory grows as O(T^3).
        slots = max(1, total_slots)
        sum_t = slots * (slots + 1) // 2
        sum_t2 = slots * (slots + 1) * (2 * slots + 1) // 6
        retained_bytes = (
            32 * keep_count * keep_count * sum_t2
            + 144 * keep_count * sum_t
        )
    base = records_bytes + moment_bytes + retained_bytes
    return 2 * base + 4096


def _stored_item_estimate_for_setting(setting: SettingRun) -> int:
    count = 0
    if setting.mode == "sample":
        measurement_count = sum(
            1
            for event in setting.plan.events
            if event.kind in ("homodyne", "heterodyne")
        )
        count += setting.total_slots * measurement_count
    else:
        for query in setting.queries:
            count += _query_window_count(query, setting.total_slots)
    if setting.history == "full" and setting.has_keep:
        count += setting.total_slots
    return count


def _general_targets_axis_dependent(
    design: NetworkDesign, roles: Mapping[str, str]
) -> bool:
    bound = set(roles.values())
    for target in design.observations.get("targets", []):
        for term in target.get("terms", []):
            instance = str(term.get("instance"))
            weight = float(term.get("weight", 0.0))
            if instance in bound and weight != 0.0:
                return True
    return False


def prepare_run(
    design: NetworkDesign | Mapping[str, Any],
    settings: Mapping[str, Any] | None = None,
) -> PreparedRun:
    """Freeze and validate a run without allocating any physical state."""

    if isinstance(design, Mapping):
        try:
            parsed = parse_design(design)
        except NetworkDesignError as exc:
            raise NetworkRunError(
                exc.code,
                str(exc),
                diagnostics=(exc.to_diagnostic(),),
                details={"path": exc.path},
            ) from exc
    elif isinstance(design, NetworkDesign):
        # Deep, validated copy so later caller mutation cannot affect the run.
        parsed = parse_design(dump_design(design))
    else:
        raise NetworkRunError(
            "invalid_design",
            "design 必须是 NetworkDesign 或 optical_network_v1 对象",
            diagnostics=(_diag("invalid_design", "design 类型错误", path="design"),),
        )
    normalized = _normalize_settings(parsed, settings)
    mode = str(normalized["mode"])
    history = str(normalized["history"])
    xingqi_binding = _validate_xingqi_binding(parsed)
    setting_runs: list[SettingRun] = []
    xingqi_meta: dict[str, Any] | None = None
    if xingqi_binding is not None:
        roles, readout_offset, weights_standard = xingqi_binding
        quadratures = list(normalized["quadratures"])
        if not quadratures:
            _raise_settings(
                "星启版测量需要至少选择 x 或 p 一组测量设置",
                "settings.quadratures",
            )
        xingqi_meta = {
            "roles": roles,
            "readout_offset": readout_offset,
            "vacuum_norm": XINGQI_VACUUM_NORM,
            "nullifier_order": ["delta_p_1", "delta_x_1", "delta_p_2", "delta_x_2"],
            "output_order": [
                "A_0",
                "B_0",
                "C_0",
                "D_0",
                "A_1",
                "B_1",
                f"C_{readout_offset}",
                f"D_{readout_offset}",
            ],
            "weights_standard": bool(weights_standard),
            "settings_by_quadrature": {
                quad: quad for quad in quadratures
            },
        }
        general_axis_dependent = _general_targets_axis_dependent(parsed, roles)
        for index, quadrature in enumerate(quadratures):
            angle = 0.0 if quadrature == "x" else math.pi / 2.0
            effective = _effective_design(parsed, roles, angle)
            run, _, _ = _build_setting(
                parsed,
                effective,
                quadrature,
                normalized,
                roles=roles,
                readout_offset=readout_offset,
                mode=mode,
                include_general=general_axis_dependent or index == 0,
            )
            setting_runs.append(run)
    else:
        run, _, _ = _build_setting(
            parsed,
            parsed,
            "default",
            normalized,
            roles=None,
            readout_offset=0,
            mode=mode,
        )
        setting_runs.append(run)

    total_slots = int(normalized["warmup_slots"]) + int(normalized["acquisition_slots"])
    stored_items = sum(
        _stored_item_estimate_for_setting(run) for run in setting_runs
    )
    if stored_items > MAX_STORED_ITEMS:
        message = (
            f"预计保存结果条目 {stored_items} 超过上限 {MAX_STORED_ITEMS}"
        )
        path = (
            "settings.acquisition_slots"
            if int(normalized["acquisition_slots"]) >= int(normalized["warmup_slots"])
            else "settings.warmup_slots"
        )
        raise NetworkRunError(
            "scale_limit",
            message,
            diagnostics=(_diag("scale_limit", message, path=path),),
            suggestion="缩短采集或预热窗口、减少输出目标或保留端后重试。",
            details={"stored_items": stored_items, "limit": MAX_STORED_ITEMS},
        )
    dumped = dump_design(parsed)
    identity_blob = json.dumps(
        {
            "design": {
                "network": dumped["network"],
                "observations": dumped["observations"],
            },
            "settings": normalized,
            "settings_runs": [
                {
                    "name": run.name,
                    "plan_version": run.plan_version,
                    "config_version": run.config_version,
                    "query_version": run.query_version,
                }
                for run in setting_runs
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    fingerprint = hashlib.sha256(identity_blob.encode("utf-8")).hexdigest()
    return PreparedRun(
        design=parsed,
        design_id=parsed.design_id,
        revision=parsed.revision,
        settings=normalized,
        mode=mode,
        history=history,
        budget_bytes=int(normalized["budget_bytes"]),
        warmup_slots=int(normalized["warmup_slots"]),
        acquisition_slots=int(normalized["acquisition_slots"]),
        total_slots=total_slots,
        setting_runs=tuple(setting_runs),
        xingqi=xingqi_meta,
        fingerprint=fingerprint,
    )


def _serialize_record(record: Any) -> dict[str, Any]:
    key = record.key
    value = record.value
    if isinstance(value, complex) or np.iscomplexobj(value):
        z = complex(value)
        payload: Any = {"re": float(z.real), "im": float(z.imag)}
    else:
        payload = float(value)
    return {
        "instance": key.instance,
        "port": key.port,
        "slot": int(key.slot),
        "op": key.op,
        "value": payload,
    }


def serialize_moment_result(result: Any) -> dict[str, Any]:
    """Convert a kernel MomentResult to the JSON-safe result boundary."""

    valid = bool(result.valid)
    reason = result.reason
    mean: list[float] | None = None
    covariance: list[list[float]] | None = None
    if valid:
        mean_arr = np.asarray(result.mean, dtype=float)
        cov_arr = np.asarray(result.covariance, dtype=float)
        if np.all(np.isfinite(mean_arr)) and np.all(np.isfinite(cov_arr)):
            mean = [float(item) for item in mean_arr]
            covariance = [
                [float(item) for item in row] for row in cov_arr
            ]
        else:
            valid = False
            reason = "non_finite"
    if not valid:
        reason = reason or "invalid"
        mean = None
        covariance = None
    return {
        "query": result.query,
        "start_slot": int(result.start_slot),
        "end_slot": int(result.end_slot),
        "target_names": list(result.target_names),
        "mean": mean,
        "covariance": covariance,
        "valid": valid,
        "reason": reason,
    }


def _synthetic_not_started(
    query: MomentQuery, start: int
) -> dict[str, Any]:
    max_offset = max(
        int(term.offset) for target in query.targets for term in target.terms
    )
    return {
        "query": query.name,
        "start_slot": int(start),
        "end_slot": int(start) + max_offset + 1,
        "target_names": [target.name for target in query.targets],
        "mean": None,
        "covariance": None,
        "valid": False,
        "reason": "not_started",
    }


def _retained_summary(state: Any) -> dict[str, Any] | None:
    tdm = state.tdm
    entries: list[tuple[str, str, int]] = []
    for key, mode in state.named_outputs.items():
        if key.op != "keep":
            continue
        physical = tdm.physical(mode)
        if physical is None:
            continue
        entries.append((stable_mode_key(mode), stable_mode_key(key), int(physical)))
    if not entries:
        return None
    entries.sort(key=lambda item: item[0])
    modes = tdm.nmode
    indices = [item[2] for item in entries]
    xxpp = indices + [index + modes for index in indices]
    mean = tdm.state.rbar[xxpp]
    covariance = tdm.state.V[np.ix_(xxpp, xxpp)]
    return {
        "mode_keys": [item[0] for item in entries],
        "output_keys": [item[1] for item in entries],
        "mean": [float(item) for item in mean],
        "covariance": [[float(item) for item in row] for row in covariance],
        "ordering": "xxpp",
    }


def iter_run(prepared: PreparedRun) -> Iterator[RunUpdate]:
    """Yield progress, sample records, moment windows and completion updates.

    Each measurement setting starts cold.  Stopping iteration (for example
    closing the generator after a yielded slot) leaves no background work;
    the last yielded update only contains committed data.
    """

    if not isinstance(prepared, PreparedRun):
        raise TypeError("iter_run expects a PreparedRun")
    for setting in prepared.setting_runs:
        total = setting.total_slots
        yield RunUpdate(
            setting=setting.name,
            event="started",
            status="running",
            completed_slots=0,
            last_slot=None,
            total_slots=total,
            warmup_slots=setting.warmup_slots,
            acquisition_slots=setting.acquisition_slots,
            slot=None,
            records=(),
            moment_results=(),
            retained=None,
        )
        if setting.mode == "theory":
            state: Any = initialize_moments(
                setting.plan, setting.config, setting.queries
            )
        else:
            state = initialize(setting.plan, setting.config)
        completed = 0
        last_retained: dict[str, Any] | None = None
        for slot in range(total):
            step = step_slot(setting.plan, state)
            state = step.state
            completed += 1
            records = (
                tuple(_serialize_record(record) for record in step.records)
                if setting.mode == "sample"
                else ()
            )
            moment_payloads = tuple(
                serialize_moment_result(result)
                for result in step.moment_results
            )
            retained = None
            if setting.history == "full" and setting.has_keep:
                retained = _retained_summary(state)
                if retained is not None:
                    last_retained = retained
            yield RunUpdate(
                setting=setting.name,
                event="slot",
                status="running",
                completed_slots=completed,
                last_slot=slot,
                total_slots=total,
                warmup_slots=setting.warmup_slots,
                acquisition_slots=setting.acquisition_slots,
                slot=slot,
                records=records,
                moment_results=moment_payloads,
                retained=retained,
            )
        if setting.mode == "theory":
            finalized = finalize_moments(setting.plan, state)
            state = finalized.state
            remaining = [
                serialize_moment_result(result)
                for result in finalized.moment_results
            ]
            for query in setting.queries:
                if query.starts:
                    for start in query.starts:
                        if int(start) >= total:
                            remaining.append(
                                _synthetic_not_started(query, int(start))
                            )
            remaining.sort(
                key=lambda item: (
                    int(item["start_slot"]),
                    str(item["query"]),
                )
            )
            yield RunUpdate(
                setting=setting.name,
                event="finalized",
                status="running",
                completed_slots=completed,
                last_slot=completed - 1 if completed else None,
                total_slots=total,
                warmup_slots=setting.warmup_slots,
                acquisition_slots=setting.acquisition_slots,
                slot=None,
                records=(),
                moment_results=tuple(remaining),
                retained=None,
            )
        yield RunUpdate(
            setting=setting.name,
            event="completed",
            status="completed",
            completed_slots=completed,
            last_slot=completed - 1 if completed else None,
            total_slots=total,
            warmup_slots=setting.warmup_slots,
            acquisition_slots=setting.acquisition_slots,
            slot=None,
            records=(),
            moment_results=(),
            retained=last_retained if setting.history == "full" else None,
        )


def _setting_summary(run: SettingRun) -> dict[str, Any]:
    return {
        "name": run.name,
        "mode": run.mode,
        "history": run.history,
        "warmup_slots": run.warmup_slots,
        "acquisition_slots": run.acquisition_slots,
        "total_slots": run.total_slots,
        "plan_version": run.plan_version,
        "config_version": run.config_version,
        "query_version": run.query_version,
        "queries": [
            {
                "name": query.name,
                "targets": [
                    {
                        "name": target.name,
                        "terms": [
                            {
                                "instance": term.instance,
                                "offset": term.offset,
                                "weight": term.weight,
                            }
                            for term in target.terms
                        ],
                    }
                    for target in query.targets
                ],
                "starts": list(query.starts),
            }
            for query in run.queries
        ],
        "estimate": dict(run.estimate),
        "app_reserve_bytes": run.app_reserve_bytes,
    }


def summarize_prepared(prepared: PreparedRun) -> dict[str, Any]:
    """JSON-safe summary used by the validation endpoint and tests."""

    if not isinstance(prepared, PreparedRun):
        raise TypeError("summarize_prepared expects a PreparedRun")
    return {
        "design_id": prepared.design_id,
        "revision": prepared.revision,
        "mode": prepared.mode,
        "history": prepared.history,
        "budget_bytes": prepared.budget_bytes,
        "warmup_slots": prepared.warmup_slots,
        "acquisition_slots": prepared.acquisition_slots,
        "total_slots": prepared.total_slots,
        "settings": dict(prepared.settings),
        "xingqi": None if prepared.xingqi is None else dict(prepared.xingqi),
        "fingerprint": prepared.fingerprint,
        "settings_runs": [_setting_summary(run) for run in prepared.setting_runs],
        "clock_period_s": prepared.design.clock_period_s,
    }
