"""Versioned future-control policy overrides shared by runtime and checkpoints."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

from cvsim.tdm.errors import TdmError

__all__ = [
    "PolicyError",
    "normalize_control_policy",
    "policy_fingerprint",
    "apply_policy_to_state",
    "validate_control_policy",
    "resolve_policy_gain_offset",
]

_TOPOLOGY_KEYS = {
    "topology",
    "instances",
    "connections",
    "definitions",
    "network",
    "plan",
    "plan_version",
    "observations",
    "measurement",
    "measurements",
    "devices",
    "models",
    "model_choices",
    "time_base",
    "bases",
    "settings",
    "design",
    "revision",
}
_ALLOWED_MODES = {"replacement", "replace", "add"}


class PolicyError(TdmError):
    def __init__(
        self, code: str, message: str, *, details: Mapping[str, Any] | None = None
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


def _finite(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError("invalid_policy", f"{path} 必须是实数")
    number = float(value)
    if not math.isfinite(number):
        raise PolicyError("invalid_policy", f"{path} 必须是有限值")
    return number


def _canonical(payload: Any) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def policy_fingerprint(policy: Mapping[str, Any] | None) -> str:
    if policy is None:
        return ""
    payload = copy.deepcopy(dict(policy))
    payload.pop("parent_commit_id", None)
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def normalize_control_policy(
    policy_patch: Mapping[str, Any] | None,
    plan: Any,
    *,
    effective_from_slot: int,
    version: str | None = None,
    parent_commit_id: str | None = None,
    engineering_run: Any | None = None,
) -> dict[str, Any] | None:
    """Validate a future-control patch against existing control bindings.

    Native feed-forward targets are validated against ``plan.feedforward``.
    Engineering signal-graph targets are validated independently against the
    compiled ``signal_plan.window_control_bindings`` (never by mixing the two
    namespaces).
    """

    if (
        not isinstance(effective_from_slot, int)
        or isinstance(effective_from_slot, bool)
        or effective_from_slot < 0
    ):
        raise PolicyError("invalid_policy", "effective_from_slot 必须是非负整数")
    if policy_patch is None:
        return None
    if not isinstance(policy_patch, Mapping):
        raise PolicyError("invalid_policy", "policy_patch 必须是对象")
    for key in policy_patch:
        if str(key).lower() in _TOPOLOGY_KEYS:
            raise PolicyError(
                "changed_topology_requires_new_experiment",
                f"分支不能修改拓扑或测量定义（字段 {key!r}），请新建实验",
                details={"field": str(key)},
            )
    controls_raw = policy_patch.get("controls")
    if controls_raw is None:
        controls_raw = {
            key: value
            for key, value in policy_patch.items()
            if key not in {"version", "effective_from_slot", "parent_commit_id", "controls"}
        }
    if not isinstance(controls_raw, Mapping):
        raise PolicyError("invalid_policy", "controls 必须是目标到增益/偏置的对象")
    native_bindings = {
        (binding.target_instance, binding.target_param): binding for binding in plan.feedforward
    }
    engineering_bindings: dict[tuple[str, str], tuple[float, float]] = {}
    if engineering_run is not None:
        signal_plan = getattr(engineering_run, "signal_plan", None)
        if signal_plan is not None:
            for item in getattr(signal_plan, "window_control_bindings", ()) or ():
                if not isinstance(item, Mapping):
                    continue
                instance = item.get("physical_leaf", item.get("target_instance"))
                param = item.get("param", item.get("target_param"))
                if not isinstance(instance, str) or not instance:
                    continue
                if not isinstance(param, str) or not param:
                    continue
                default_gain = _finite(
                    item.get("controller_gain", item.get("gain", 1.0)),
                    f"{instance}.{param}.gain",
                )
                default_offset = _finite(
                    item.get("controller_offset", item.get("offset", 0.0)),
                    f"{instance}.{param}.offset",
                )
                engineering_bindings[(instance, param)] = (default_gain, default_offset)
    controls: dict[str, dict[str, float]] = {}
    for target, raw in controls_raw.items():
        if not isinstance(target, str) or "." not in target:
            if str(target).lower() in _TOPOLOGY_KEYS:
                raise PolicyError(
                    "changed_topology_requires_new_experiment",
                    f"分支不能修改拓扑字段 {target!r}",
                )
            raise PolicyError(
                "unsupported_policy_target",
                f"策略目标 {target!r} 必须写成 instance.param",
            )
        instance, param = target.split(".", 1)
        binding = native_bindings.get((instance, param))
        eng_default: tuple[float, float] | None = None
        if binding is None:
            eng_default = engineering_bindings.get((instance, param))
            binding = None
        if binding is None and eng_default is None:
            raise PolicyError(
                "unsupported_policy_target",
                f"目标 {target!r} 没有已声明的未来控制绑定",
                details={"target": target},
            )
        if not isinstance(raw, Mapping):
            raise PolicyError(
                "invalid_policy",
                f"目标 {target!r} 的策略必须是含 gain/offset 的对象",
            )
        unknown = sorted(set(raw) - {"gain", "offset", "version", "mode"})
        if unknown:
            if str(unknown[0]).lower() in _TOPOLOGY_KEYS:
                raise PolicyError(
                    "changed_topology_requires_new_experiment",
                    f"分支不能修改拓扑或测量定义（字段 {unknown[0]!r}）",
                )
            raise PolicyError("invalid_policy", f"{target}: 未知策略字段 {unknown[0]!r}")
        mode = raw.get("mode", "replacement")
        if mode not in _ALLOWED_MODES:
            raise PolicyError("invalid_policy", f"{target}: 不支持的策略模式 {mode!r}")
        if binding is not None:
            default_gain = binding.gain
            default_offset = binding.offset
        else:
            assert eng_default is not None
            default_gain, default_offset = eng_default
        gain = _finite(raw.get("gain", default_gain), f"{target}.gain")
        offset = _finite(raw.get("offset", default_offset), f"{target}.offset")
        if mode == "add":
            gain = default_gain + gain
            offset = default_offset + offset
        controls[target] = {"gain": gain, "offset": offset}
    if not controls:
        raise PolicyError("invalid_policy", "policy_patch 没有有效的控制目标")
    requested_version = version or policy_patch.get("version")
    if requested_version is not None and (
        not isinstance(requested_version, str) or not requested_version
    ):
        raise PolicyError("invalid_policy", "版本必须是非空字符串")
    policy = {
        "policy_version": requested_version or "",
        "effective_from_slot": int(effective_from_slot),
        "controls": controls,
    }
    if parent_commit_id is not None:
        policy["parent_commit_id"] = str(parent_commit_id)
    if not policy["policy_version"]:
        policy["policy_version"] = policy_fingerprint(policy)[:16]
    return policy


def apply_policy_to_state(state: Any, policy: Mapping[str, Any] | None) -> Any:
    """Return a copied RunState carrying a validated future-control policy."""

    clone = state.copy()
    if policy is None:
        clone.control_policy = None
        clone.policy_version = ""
        return clone
    normalized = copy.deepcopy(dict(policy))
    controls = normalized.get("controls")
    effective_from = normalized.get("effective_from_slot", 0)
    if (
        not isinstance(controls, Mapping)
        or not isinstance(effective_from, int)
        or isinstance(effective_from, bool)
        or effective_from < 0
    ):
        raise PolicyError("invalid_policy", "控制策略结构无效")
    for target, setting in controls.items():
        if not isinstance(target, str) or not isinstance(setting, Mapping):
            raise PolicyError("invalid_policy", "控制策略目标格式无效")
        _finite(setting.get("gain", 0.0), f"{target}.gain")
        _finite(setting.get("offset", 0.0), f"{target}.offset")
        if not target or "." not in target:
            raise PolicyError("unsupported_policy_target", f"无效目标 {target!r}")
    fingerprint = policy_fingerprint(normalized)
    clone.control_policy = normalized
    clone.policy_version = fingerprint
    return clone


def validate_control_policy(state: Any) -> None:
    policy = getattr(state, "control_policy", None)
    version = getattr(state, "policy_version", "")
    if policy is None:
        if version:
            raise PolicyError("invalid_policy", "状态带有策略摘要但没有策略内容")
        return
    if not isinstance(policy, Mapping):
        raise PolicyError("invalid_policy", "控制策略必须是对象")
    expected = policy_fingerprint(policy)
    if version != expected:
        raise PolicyError("policy_version_mismatch", "控制策略摘要与状态不匹配")


def resolve_policy_gain_offset(
    policy: Mapping[str, Any] | None,
    target_instance: str,
    target_param: str,
    target_slot: int,
) -> tuple[float, float] | None:
    if policy is None:
        return None
    effective_from = int(policy.get("effective_from_slot", 0))
    if target_slot < effective_from:
        return None
    controls = policy.get("controls", {})
    setting = controls.get(f"{target_instance}.{target_param}")
    if setting is None:
        return None
    return float(setting.get("gain", 0.0)), float(setting.get("offset", 0.0))
