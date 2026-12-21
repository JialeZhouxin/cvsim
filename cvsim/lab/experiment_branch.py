"""Branching from committed experiments with future-control policies."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import json
from collections.abc import Mapping
from typing import Any

from cvsim.lab.experiment_session import Session, Transition
from cvsim.lab.experiment_store import ExperimentStore, StoreError
from cvsim.tdm.errors import TdmError
from cvsim.tdm.policy import (
    PolicyError,
    apply_policy_to_state,
    normalize_control_policy,
)
from cvsim.tdm.processes import ProcessError, retarget_process_state

__all__ = [
    "BranchError",
    "BranchHead",
    "normalize_random_policy",
    "fork_branch",
]


class BranchError(TdmError):
    def __init__(
        self, code: str, message: str, *, details: Mapping[str, Any] | None = None
    ) -> None:
        self.code = code
        self.message = message
        self.details = dict(details or {})
        super().__init__(message)


@dataclasses.dataclass(frozen=True)
class BranchHead:
    experiment_id: str
    branch_id: str
    branch: str
    parent_commit_id: str
    start_commit_id: str
    commit_id: str
    version: int
    policy: dict[str, Any] | None
    policy_version: str
    random_policy: str
    metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "branch_id": self.branch_id,
            "branch": self.branch,
            "parent_commit_id": self.parent_commit_id,
            "start_commit_id": self.start_commit_id,
            "commit_id": self.commit_id,
            "version": self.version,
            "policy": copy.deepcopy(self.policy),
            "policy_version": self.policy_version,
            "random_policy": self.random_policy,
            "metadata": copy.deepcopy(self.metadata),
        }


def normalize_random_policy(value: Any) -> tuple[str, str | None]:
    if value is None:
        return "same", None
    if isinstance(value, str):
        if value not in {"same", "independent", "paired"}:
            raise BranchError(
                "invalid_random_policy",
                f"不支持的随机策略 {value!r}",
                details={"random_policy": value},
            )
        return value, None
    if isinstance(value, Mapping):
        unknown = sorted(set(value) - {"policy", "tag"})
        if unknown:
            raise BranchError("invalid_random_policy", f"随机策略包含未知字段 {unknown[0]!r}")
        policy = value.get("policy", "same")
        tag = value.get("tag")
        if policy not in {"same", "independent", "paired"}:
            raise BranchError("invalid_random_policy", f"不支持的随机策略 {policy!r}")
        if tag is not None and (not isinstance(tag, str) or not tag):
            raise BranchError("invalid_random_policy", "tag 必须是非空字符串")
        return str(policy), tag
    raise BranchError("invalid_random_policy", "random_policy 必须是字符串或对象")


def _hash_payload(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _resolve_store(store: ExperimentStore | None) -> ExperimentStore:
    if store is not None:
        if not isinstance(store, ExperimentStore):
            raise BranchError("invalid_store", "store 必须是 ExperimentStore")
        return store
    try:
        from cvsim.lab.experiment_commands import default_service

        return default_service().store
    except Exception as exc:  # noqa: BLE001
        raise BranchError("store_unavailable", f"未配置实验存储：{exc}") from exc


def _resolve_parent(store: ExperimentStore, parent_commit: Any) -> tuple[str, str, str, Session]:
    if isinstance(parent_commit, BranchHead):
        experiment_id = parent_commit.experiment_id
        branch_ref = parent_commit.branch_id
        commit_ref = parent_commit.commit_id
    elif isinstance(parent_commit, Mapping):
        raw_experiment_id = parent_commit.get("experiment_id")
        if not isinstance(raw_experiment_id, str) or not raw_experiment_id:
            raise BranchError("invalid_parent", "parent_commit 需要 experiment_id")
        experiment_id = raw_experiment_id
        branch_ref = parent_commit.get("branch_id", parent_commit.get("branch"))
        commit_ref = parent_commit.get("commit_id") or "HEAD"
        if not isinstance(branch_ref, str) or not branch_ref:
            raise BranchError("invalid_parent", "parent_commit 需要 branch 或 branch_id")
    else:
        raise BranchError("invalid_parent", "parent_commit 必须是对象或 BranchHead")
    try:
        branch = store.get_branch(branch_ref, experiment_id)
        commit_id = branch["commit_id"] if commit_ref == "HEAD" else str(commit_ref)
        if commit_id is None:
            raise BranchError("no_commit", "父分支还没有提交")
        session = store.load_committed(branch["branch_id"], commit_id)
    except StoreError as exc:
        raise BranchError(exc.code, exc.message, details=exc.details) from exc
    return experiment_id, branch["branch_id"], commit_id, session


def fork_branch(
    parent_commit: Any,
    *,
    policy_patch: Mapping[str, Any] | None = None,
    random_policy: Any = "same",
    store: ExperimentStore | None = None,
    branch_name: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> BranchHead:
    """Create an independent child branch from a read-only parent commit."""

    active_store = _resolve_store(store)
    experiment_id, parent_branch_key, parent_commit_id, parent_session = _resolve_parent(
        active_store, parent_commit
    )
    random_kind, random_tag = normalize_random_policy(random_policy)
    if branch_name is not None and (
        not isinstance(branch_name, str) or not branch_name or "/" in branch_name
    ):
        raise BranchError("invalid_branch_name", "branch_name 必须是非空且不含斜杠")
    state = parent_session.run_state.copy()
    setting = parent_session.setting
    plan = setting.plan
    effective_from_slot = (
        state.slot
        if state.slot_open
        else (
            0
            if parent_session.settled
            and parent_session.setting_index + 1
            < len(parent_session.prepared_effective.setting_runs)
            else state.slot + 1
        )
    )
    policy: dict[str, Any] | None
    if isinstance(policy_patch, Mapping):
        from cvsim.tdm.policy import _TOPOLOGY_KEYS

        for key in policy_patch:
            if str(key).lower() in _TOPOLOGY_KEYS:
                raise BranchError(
                    "changed_topology_requires_new_experiment",
                    f"分支不能修改拓扑或测量定义（字段 {key!r}），请新建实验",
                    details={"field": str(key)},
                )
    if policy_patch is None:
        policy = copy.deepcopy(state.control_policy) if state.control_policy is not None else None
    else:
        if "effective_from_slot" in policy_patch:
            raw_effective = policy_patch.get("effective_from_slot")
            if (
                isinstance(raw_effective, bool)
                or not isinstance(raw_effective, int)
                or raw_effective < 0
            ):
                raise BranchError(
                    "invalid_policy",
                    "effective_from_slot 必须是非负整数",
                    details={"effective_from_slot": raw_effective},
                )
            if raw_effective < effective_from_slot:
                raise BranchError(
                    "policy_in_past",
                    f"生效槽 {raw_effective} 早于分支检查点之后的下一个未执行槽 "
                    f"{effective_from_slot}；不得改写已发生历史或已排队指令",
                    details={
                        "effective_from_slot": raw_effective,
                        "next_unexecuted_slot": effective_from_slot,
                    },
                )
            effective_from_slot = raw_effective
        base_patch: dict[str, Any] = {}
        if state.control_policy is not None:
            for target, setting_raw in state.control_policy.get("controls", {}).items():
                base_patch[target] = {
                    "gain": setting_raw.get("gain", 0.0),
                    "offset": setting_raw.get("offset", 0.0),
                }
        raw_controls = policy_patch.get("controls")
        patch_controls: Mapping[str, Any]
        if isinstance(raw_controls, Mapping):
            patch_controls = raw_controls
        else:
            patch_controls = {
                key: value
                for key, value in policy_patch.items()
                if key not in {"version", "effective_from_slot", "parent_commit_id", "controls"}
                and isinstance(key, str)
                and "." in key
            }
        merged = copy.deepcopy(base_patch)
        for target, raw in patch_controls.items():
            if isinstance(raw, Mapping):
                previous = merged.get(target, {})
                merged[target] = {
                    **previous,
                    **{
                        key: value
                        for key, value in raw.items()
                        if key in {"gain", "offset", "mode"}
                    },
                }
            else:
                merged[target] = raw
        merged_patch: dict[str, Any] = {"controls": merged}
        if "version" in policy_patch:
            merged_patch["version"] = policy_patch["version"]
        try:
            policy = normalize_control_policy(
                merged_patch,
                plan,
                effective_from_slot=effective_from_slot,
                parent_commit_id=parent_commit_id,
                engineering_run=parent_session.engineering_run,
            )
        except PolicyError as exc:
            raise BranchError(exc.code, exc.message, details=exc.details) from exc
    # Determine the child branch name before allocating identities/tags.
    existing = active_store.list_branches(experiment_id)
    existing_names = {item["branch"] for item in existing}
    if branch_name is None:
        counter = len(existing)
        while True:
            candidate = f"fork-{counter}"
            if candidate not in existing_names:
                branch_name = candidate
                break
            counter += 1
    child_branch_key = f"{experiment_id}/{branch_name}"
    try:
        if policy is not None:
            state = apply_policy_to_state(state, policy)
        state.random_policy = random_kind
        state.random_tag = random_tag or child_branch_key
        if state.process_state is not None:
            state.process_state = retarget_process_state(
                state.process_state,
                branch_policy=random_kind,
                branch_tag=(random_tag or child_branch_key)
                if random_kind == "independent"
                else None,
            )
    except (PolicyError, ProcessError) as exc:
        raise BranchError(exc.code, str(exc), details=getattr(exc, "details", {})) from exc
    fork_start = dict(parent_session.start)
    fork_start["fork"] = {
        "parent_branch_id": parent_branch_key,
        "parent_commit_id": parent_commit_id,
        "parent_policy_version": parent_session.run_state.policy_version,
        "parent_random_policy": parent_session.run_state.random_policy,
        "parent_random_tag": parent_session.run_state.random_tag,
        "policy_version": state.policy_version,
        "random_policy": random_kind,
    }
    child_identity = _hash_payload(
        {
            "parent_identity": parent_session.identity,
            "parent_commit_id": parent_commit_id,
            "parent_policy_version": parent_session.run_state.policy_version,
            "branch_id": child_branch_key,
            "policy_version": state.policy_version,
            "random_policy": random_kind,
            "random_tag": state.random_tag,
        }
    )
    child_session = dataclasses.replace(
        parent_session,
        run_state=state,
        start=fork_start,
        identity=child_identity,
    )
    branch_metadata = {
        "parent_branch_id": parent_branch_key,
        "parent_commit_id": parent_commit_id,
        "parent_policy_version": parent_session.run_state.policy_version,
        "parent_random_policy": parent_session.run_state.random_policy,
        "parent_random_tag": parent_session.run_state.random_tag,
        "policy": copy.deepcopy(policy),
        "policy_version": state.policy_version,
        "random_policy": random_kind,
        "random_tag": state.random_tag,
    }
    if metadata:
        branch_metadata.update(dict(metadata))
    try:
        try:
            child_branch = active_store.create_branch(
                experiment_id,
                branch_name,
                parent_commit_id,
                metadata=branch_metadata,
            )
        except StoreError as exc:
            if exc.code != "branch_exists":
                raise
            # A crash between create_branch and its first commit leaves a
            # version-0 branch pointing at the parent with no commits.  Reuse
            # exactly that row if it matches this fork request, otherwise the
            # name is a real conflict.
            existing_branch = active_store.get_branch(child_branch_key, experiment_id)
            existing_meta = existing_branch.get("metadata") or {}
            if (
                existing_branch.get("commit_id") != parent_commit_id
                or int(existing_branch.get("version", -1)) != 0
                or existing_meta.get("parent_commit_id") != parent_commit_id
                or existing_meta.get("parent_branch_id") != parent_branch_key
                or existing_meta.get("policy_version") != state.policy_version
                or existing_meta.get("random_policy") != random_kind
                or existing_meta.get("random_tag") != state.random_tag
                or active_store.branch_commit_count(experiment_id, child_branch_key) != 0
            ):
                raise BranchError(
                    "branch_exists", f"分支 {branch_name!r} 已存在", details=exc.details
                ) from exc
            child_branch = existing_branch
        transition = Transition(
            session=child_session,
            kind="fork",
            setting=child_session.setting_name,
            slot=state.slot,
            event_index=state.event_index,
            slot_open=state.slot_open,
            completed_slots=child_session.completed_slots,
            phase=child_session.phase,
            records=(),
            moment_results=(),
            retained=child_session.last_retained,
            finalized=child_session.finalized,
        )
        receipt = active_store.commit(
            {
                "experiment_id": experiment_id,
                "branch_id": child_branch["branch_id"],
                "commit_id": parent_commit_id,
                "version": 0,
            },
            transition,
        )
    except StoreError as exc:
        # Roll back a branch row created by this attempt if its first commit
        # failed, so clients can safely retry the same fork request.
        if "child_branch" in locals():
            with contextlib.suppress(StoreError):
                active_store.discard_uncommitted_branch(
                    experiment_id, branch_name, parent_commit_id
                )
        raise BranchError(exc.code, exc.message, details=exc.details) from exc
    return BranchHead(
        experiment_id=experiment_id,
        branch_id=child_branch["branch_id"],
        branch=branch_name,
        parent_commit_id=parent_commit_id,
        start_commit_id=parent_commit_id,
        commit_id=receipt.commit_id,
        version=receipt.version,
        policy=policy,
        policy_version=state.policy_version,
        random_policy=random_kind,
        metadata=branch_metadata,
    )
