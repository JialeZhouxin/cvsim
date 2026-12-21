"""Lab engineering-session checkpoint wrapper (nested v1 session + B6 state).

Kept under ``cvsim.lab`` so the TDM kernel never imports the Lab layer; the
outer schema remains ``cvsim_engineering_checkpoint_v1`` so old v1 decoders
reject engineering sessions with ``unsupported_checkpoint_schema``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any

from cvsim.tdm import checkpoint as _kernel
from cvsim.tdm.checkpoint import (
    ENGINEERING_CHECKPOINT_SCHEMA,
    ENGINEERING_CHECKPOINT_VERSION,
    CheckpointBundle,
    CheckpointError,
    _canonical_json,
    _hash_json,
    _load_arrays,
    _thaw_mapping,
    decode_checkpoint,
    decode_engineering_checkpoint,
    encode_checkpoint,
    encode_engineering_checkpoint,
)

LAB_ENGINEERING_SESSION_KIND = "lab_engineering_session"


def _signal_graph_fingerprint(graph: Mapping[str, Any] | None) -> str | None:
    if graph is None:
        return None
    blob = json.dumps(
        graph, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    import hashlib

    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def encode_engineering_session_checkpoint(session: Any) -> CheckpointBundle:
    """Encode a Lab Session that carries engineering state."""
    from cvsim.lab.engineering_run import (
        LAB_STATE_VERSION,
        _random_process_position,
        serialize_lab_state,
    )

    if _kernel._SESSION_CLS is None or not isinstance(session, _kernel._SESSION_CLS):
        raise TypeError("encode_engineering_session_checkpoint expects a Session")
    if getattr(session, "engineering_run", None) is None or getattr(
        session, "engineering_state", None
    ) is None:
        raise CheckpointError("invalid_checkpoint", "会话不含工程状态")
    inner_source = replace(session, engineering_run=None, engineering_state=None)
    inner_session = encode_checkpoint(inner_source)
    eng_state = session.engineering_state
    run = session.engineering_run
    lab_extra = serialize_lab_state(eng_state, run=run, session=session)
    if (
        lab_extra.get("version") == LAB_STATE_VERSION
        and lab_extra.get("random_process_position")
        != _random_process_position(session.run_state, eng_state.state)
    ):
        raise CheckpointError("invalid_checkpoint", "随机过程位置编码不一致")
    signal_plan = getattr(run, "signal_plan", None)
    signal_fp = (
        str(signal_plan.fingerprint) if signal_plan is not None else None
    )
    graph_fp = _signal_graph_fingerprint(lab_extra.get("signal_graph"))
    eng_bundle = encode_engineering_checkpoint(
        eng_state.state,
        config_fingerprint=str(run.engineering_fingerprint),
        plan_version="engineering_run_v1",
        design_id=str(session.prepared_effective.design_id),
        extra_meta={
            "lab": lab_extra,
            "primary": str(run.primary),
            "stored_config_hash": str(run.stored_config_hash),
            "signal_plan_fingerprint": signal_fp,
            "signal_graph_fingerprint": graph_fp,
            "engineering_version": str(run.spec.version),
        },
    )
    inner_arrays = dict(inner_session.arrays)
    eng_arrays = dict(eng_bundle.arrays)
    overlap = sorted(set(inner_arrays) & set(eng_arrays))
    if overlap:
        raise CheckpointError("invalid_checkpoint", f"检查点数组名冲突：{overlap[0]!r}")
    arrays: dict[str, bytes] = {}
    arrays.update(eng_arrays)
    arrays.update(inner_arrays)
    specs: dict[str, Any] = {}
    specs.update(eng_bundle.meta["array_specs"])
    specs.update(inner_session.meta["array_specs"])
    meta: dict[str, Any] = {
        "schema": ENGINEERING_CHECKPOINT_SCHEMA,
        "format_version": ENGINEERING_CHECKPOINT_VERSION,
        "kind": LAB_ENGINEERING_SESSION_KIND,
        "config_fingerprint": str(run.engineering_fingerprint),
        "plan_version": "engineering_run_v1",
        "design_id": str(session.prepared_effective.design_id),
        "lab_state_version": str(lab_extra.get("version", LAB_STATE_VERSION)),
        "signal_plan_fingerprint": signal_fp,
        "signal_graph_fingerprint": graph_fp,
        "engineering_version": str(run.spec.version),
        "array_specs": specs,
        "session": _thaw_mapping(inner_session.meta),
        "engineering": _thaw_mapping(eng_bundle.meta),
    }
    digest = _hash_json(meta)
    return CheckpointBundle(
        meta=MappingProxyType(meta),
        arrays=MappingProxyType(arrays),
        digest=digest,
    )


def decode_engineering_session_checkpoint(
    bundle: CheckpointBundle,
    prepared: Any,
    engineering_run: Any | None = None,
) -> Any:
    """Decode a lab engineering session checkpoint with exact validation."""
    from cvsim.lab.engineering_run import deserialize_lab_state

    if _kernel._SESSION_CLS is None:
        raise CheckpointError(
            "session_class_unregistered", "恢复检查点前需要先加载实验会话模块"
        )
    if not isinstance(bundle, CheckpointBundle):
        raise TypeError("decode_engineering_session_checkpoint expects a CheckpointBundle")
    meta_raw = bundle.meta
    if not isinstance(meta_raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "检查点 meta 必须是对象")
    meta_json = _canonical_json(_thaw_mapping(meta_raw))
    if len(meta_json.encode("utf-8")) > _kernel.MAX_META_BYTES:
        raise CheckpointError("checkpoint_too_large", "检查点 meta 超过上限")
    meta = json.loads(meta_json)
    if meta.get("schema") != ENGINEERING_CHECKPOINT_SCHEMA:
        raise CheckpointError(
            "unsupported_checkpoint_schema",
            f"需要工程检查点 {ENGINEERING_CHECKPOINT_SCHEMA!r}，收到 {meta.get('schema')!r}",
        )
    if meta.get("format_version") != ENGINEERING_CHECKPOINT_VERSION:
        raise CheckpointError("unsupported_checkpoint_version", "工程检查点版本不受支持")
    if meta.get("kind") != LAB_ENGINEERING_SESSION_KIND:
        raise CheckpointError("invalid_checkpoint", "需要 lab_engineering_session 类型检查点")
    if _hash_json(meta) != bundle.digest:
        raise CheckpointError("checkpoint_bad_digest", "检查点摘要校验失败")
    _load_arrays(meta, bundle.arrays)
    inner_meta = meta.get("session")
    eng_meta = meta.get("engineering")
    if not isinstance(inner_meta, dict) or not isinstance(eng_meta, dict):
        raise CheckpointError("invalid_checkpoint", "检查点缺少嵌套会话或工程块")
    inner_arrays = {
        name: bytes(bundle.arrays[name]) for name in inner_meta.get("array_specs", {})
    }
    eng_arrays = {
        name: bytes(bundle.arrays[name]) for name in eng_meta.get("array_specs", {})
    }
    if set(inner_arrays) & set(eng_arrays):
        raise CheckpointError("invalid_checkpoint", "嵌套检查点数组名重叠")
    if engineering_run is None:
        if hasattr(prepared, "channels") and hasattr(prepared, "prepared"):
            engineering_run = prepared
        else:
            raise CheckpointError(
                "incompatible_checkpoint", "解码工程会话检查点需要 PreparedEngineeringRun"
            )
    base_prepared = getattr(prepared, "prepared", prepared)
    inner_bundle = CheckpointBundle(
        meta=inner_meta,
        arrays=inner_arrays,
        digest=_hash_json(inner_meta),
    )
    base_session = decode_checkpoint(inner_bundle, base_prepared)
    if eng_meta.get("config_fingerprint") != str(engineering_run.engineering_fingerprint):
        raise CheckpointError("incompatible_checkpoint", "工程检查点配置指纹不匹配")
    if eng_meta.get("design_id") != str(engineering_run.prepared.design_id):
        raise CheckpointError("incompatible_checkpoint", "工程检查点设计标识不匹配")
    eng_bundle = CheckpointBundle(
        meta=eng_meta,
        arrays=eng_arrays,
        digest=_hash_json(eng_meta),
    )
    decoded_eng = decode_engineering_checkpoint(
        eng_bundle,
        expected_config_fingerprint=str(engineering_run.engineering_fingerprint),
        expected_design_id=str(engineering_run.prepared.design_id),
        expected_plan_version="engineering_run_v1",
    )
    extra = decoded_eng["extra"]
    if extra.get("stored_config_hash") != str(engineering_run.stored_config_hash):
        raise CheckpointError("incompatible_checkpoint", "工程配置内容摘要不匹配")
    signal_plan = getattr(engineering_run, "signal_plan", None)
    expected_signal_fp = (
        str(signal_plan.fingerprint) if signal_plan is not None else None
    )
    if (
        "signal_plan_fingerprint" in meta
        and meta.get("signal_plan_fingerprint") != expected_signal_fp
    ):
        raise CheckpointError(
            "incompatible_checkpoint",
            "工程检查点信号计划指纹与当前配置不一致",
            details={
                "stored": meta.get("signal_plan_fingerprint"),
                "expected": expected_signal_fp,
            },
        )
    if "signal_plan_fingerprint" in extra and extra.get(
        "signal_plan_fingerprint"
    ) != expected_signal_fp:
        raise CheckpointError(
            "incompatible_checkpoint",
            "工程检查点信号计划指纹与当前配置不一致",
            details={
                "stored": extra.get("signal_plan_fingerprint"),
                "expected": expected_signal_fp,
            },
        )
    lab_extra = extra.get("lab", {})
    if not isinstance(lab_extra, Mapping):
        raise CheckpointError("invalid_checkpoint", "工程检查点缺少 lab 状态")
    expected_graph_fp = _signal_graph_fingerprint(lab_extra.get("signal_graph"))
    if (
        "signal_graph_fingerprint" in meta
        and meta.get("signal_graph_fingerprint") != expected_graph_fp
    ):
        raise CheckpointError(
            "incompatible_checkpoint",
            "工程检查点信号图摘要不一致",
            details={
                "stored": meta.get("signal_graph_fingerprint"),
                "computed": expected_graph_fp,
            },
        )
    if (
        "signal_graph_fingerprint" in extra
        and extra.get("signal_graph_fingerprint") != expected_graph_fp
    ):
        raise CheckpointError(
            "incompatible_checkpoint",
            "工程检查点信号图摘要不一致",
            details={
                "stored": extra.get("signal_graph_fingerprint"),
                "computed": expected_graph_fp,
            },
        )
    try:
        lab_state = deserialize_lab_state(
            decoded_eng["state"], lab_extra, run=engineering_run
        )
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "invalid_checkpoint")
        raise CheckpointError(
            code if code in {"signal_fingerprint_mismatch", "signal_graph_mismatch"}
            else "invalid_checkpoint",
            f"工程会话状态解码失败：{exc}",
            details={"reason": code},
        ) from exc
    from cvsim.lab.engineering_run import _random_process_position

    stored_position = lab_state.random_process_position
    actual_position = _random_process_position(
        base_session.run_state, decoded_eng["state"]
    )
    if stored_position is not None and stored_position != actual_position:
        raise CheckpointError(
            "checkpoint_inconsistent",
            "工程检查点随机过程位置与内嵌会话不一致",
            details={"stored": stored_position, "actual": actual_position},
        )
    if extra.get("primary") != engineering_run.primary:
        raise CheckpointError("incompatible_checkpoint", "主接收链与当前工程配置不一致")
    return replace(
        base_session,
        engineering_run=engineering_run,
        engineering_state=lab_state,
    )
