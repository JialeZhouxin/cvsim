"""Versioned, integrity-checked checkpoint bundles for experiment sessions.

Structure metadata is versioned JSON; numeric arrays are stored separately as
fixed little-endian float64 binary blobs with declared shapes and SHA-256
digests.  Decoding rejects bad digests, oversized allocations, malformed
indices and plan/config mismatch, then rebuilds fresh mutable objects through
the existing TDM validation/resume paths.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import numpy as np

from cvsim.gaussian.state import GaussianState
from cvsim.tdm.config import EventLog, Slice
from cvsim.tdm.errors import TdmError
from cvsim.tdm.moments import (
    MomentQuery,
    MomentResult,
    MomentState,
    MomentTarget,
    MomentTerm,
    _PendingWindow,
)
from cvsim.tdm.network import EventKey
from cvsim.tdm.processes import (
    ProcessError,
    ProcessState,
    process_fingerprint,
    validate_process_spec,
)
from cvsim.tdm.runtime import PendingControl, RunState
from cvsim.tdm.state import InFlight, ModeRecord, TdmState

__all__ = [
    "CHECKPOINT_SCHEMA",
    "CHECKPOINT_VERSION",
    "MAX_ARRAY_BYTES",
    "MAX_TOTAL_ARRAY_BYTES",
    "MAX_ARRAYS",
    "MAX_META_BYTES",
    "CheckpointError",
    "CheckpointBundle",
    "encode_checkpoint",
    "decode_checkpoint",
]

_SESSION_CLS: Any = None


def register_session_class(cls: Any) -> None:
    """Let the Lab layer register its Session type without a reverse import."""

    global _SESSION_CLS
    _SESSION_CLS = cls


CHECKPOINT_SCHEMA = "cvsim_checkpoint_v1"
CHECKPOINT_VERSION = 1
MAX_ARRAYS = 4096
MAX_ARRAY_BYTES = 64 * 1024 * 1024
MAX_TOTAL_ARRAY_BYTES = 256 * 1024 * 1024
MAX_META_BYTES = 16 * 1024 * 1024


class CheckpointError(TdmError):
    """Structured checkpoint encoding/decoding error."""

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


@dataclass(frozen=True)
class CheckpointBundle:
    """JSON metadata plus fixed-type numeric array blobs and a digest."""

    meta: Mapping[str, Any]
    arrays: Mapping[str, bytes]
    digest: str

    def to_bytes(self) -> bytes:
        envelope = {
            "schema": CHECKPOINT_SCHEMA,
            "digest": self.digest,
            "meta": _thaw_mapping(self.meta),
            "arrays": {
                name: base64.b64encode(bytes(data)).decode("ascii")
                for name, data in self.arrays.items()
            },
        }
        return json.dumps(
            envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, raw: bytes) -> CheckpointBundle:
        if not isinstance(raw, (bytes, bytearray)):
            raise CheckpointError("invalid_checkpoint", "检查点数据必须是字节串")
        if len(raw) > MAX_META_BYTES + MAX_TOTAL_ARRAY_BYTES * 2:
            raise CheckpointError("checkpoint_too_large", "检查点文件超过允许上限")
        try:
            envelope = json.loads(bytes(raw).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CheckpointError("invalid_checkpoint", "检查点 JSON 无法解析") from exc
        if not isinstance(envelope, dict):
            raise CheckpointError("invalid_checkpoint", "检查点外层必须是对象")
        if envelope.get("schema") != CHECKPOINT_SCHEMA:
            raise CheckpointError("unsupported_checkpoint_schema", "不支持的检查点格式")
        arrays_raw = envelope.get("arrays")
        if not isinstance(arrays_raw, dict):
            raise CheckpointError("invalid_checkpoint", "arrays 必须是对象")
        arrays: dict[str, bytes] = {}
        for name, text in arrays_raw.items():
            if not isinstance(name, str) or not isinstance(text, str):
                raise CheckpointError("invalid_checkpoint", "数组条目格式无效")
            try:
                arrays[name] = base64.b64decode(text.encode("ascii"), validate=True)
            except Exception as exc:  # noqa: BLE001
                raise CheckpointError("invalid_checkpoint", "数组 base64 无效") from exc
        meta = envelope.get("meta")
        digest = envelope.get("digest")
        if not isinstance(meta, dict) or not isinstance(digest, str):
            raise CheckpointError("invalid_checkpoint", "缺少 meta 或 digest")
        return cls(meta=meta, arrays=arrays, digest=digest)


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _hash_json(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _thaw_mapping(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _thaw_mapping(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_mapping(item) for item in value]
    return value


def _enc_number(value: float | int) -> Any:
    number = float(value)
    if math.isnan(number):
        return {"$number": "nan"}
    if math.isinf(number):
        return {"$number": "inf" if number > 0 else "-inf"}
    return number


def _dec_number(value: Any, path: str) -> float:
    if isinstance(value, dict) and set(value) == {"$number"}:
        token = value["$number"]
        if token == "nan":
            return float("nan")
        if token == "inf":
            return float("inf")
        if token == "-inf":
            return float("-inf")
        raise CheckpointError("invalid_checkpoint", f"{path} 数值标记无效")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CheckpointError("invalid_checkpoint", f"{path} 必须是数值")
    return float(value)


def _enc_value(value: Any) -> Any:
    if isinstance(value, complex):
        return {"$complex": [_enc_number(value.real), _enc_number(value.imag)]}
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        return _enc_number(value)
    return value


def _dec_value(value: Any, path: str) -> float | complex:
    if isinstance(value, dict) and "$complex" in value:
        pair = value["$complex"]
        if not isinstance(pair, list) or len(pair) != 2:
            raise CheckpointError("invalid_checkpoint", f"{path} 复数格式无效")
        return complex(_dec_number(pair[0], path), _dec_number(pair[1], path))
    return _dec_number(value, path)


def _enc_key(key: EventKey) -> list[Any]:
    if not isinstance(key, EventKey):
        raise CheckpointError("invalid_checkpoint", "事件键必须是 EventKey")
    return [key.instance, key.port, int(key.slot), key.op]


def _dec_key(value: Any, path: str) -> EventKey:
    if not isinstance(value, list) or len(value) != 4:
        raise CheckpointError("invalid_checkpoint", f"{path} 事件键格式无效")
    instance, port, slot, op = value
    if not isinstance(instance, str) or not isinstance(port, str) or not isinstance(op, str):
        raise CheckpointError("invalid_checkpoint", f"{path} 事件键字段类型无效")
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        raise CheckpointError("invalid_checkpoint", f"{path} 事件键槽号无效")
    return EventKey(instance, port, slot, op)


def _add_array(arrays: dict[str, bytes], specs: dict[str, Any], name: str, arr: Any) -> None:
    data = np.ascontiguousarray(np.asarray(arr, dtype="<f8"), dtype="<f8")
    raw = data.tobytes(order="C")
    shape = [int(dim) for dim in data.shape]
    count = 1
    for dim in shape:
        if dim < 0:
            raise CheckpointError("invalid_checkpoint", f"{name} 形状无效")
        count *= dim
    if count * 8 != len(raw):
        raise CheckpointError("invalid_checkpoint", f"{name} 数组长度与形状不符")
    if len(raw) > MAX_ARRAY_BYTES:
        raise CheckpointError("checkpoint_too_large", f"{name} 超过单数组上限")
    if len(arrays) >= MAX_ARRAYS:
        raise CheckpointError("checkpoint_too_large", "数组数量超过上限")
    arrays[name] = raw
    specs[name] = {
        "dtype": "<f8",
        "shape": shape,
        "nbytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _load_arrays(meta: Mapping[str, Any], arrays: Mapping[str, bytes]) -> dict[str, np.ndarray]:
    specs = meta.get("array_specs")
    if not isinstance(specs, Mapping):
        raise CheckpointError("invalid_checkpoint", "缺少 array_specs")
    if len(specs) > MAX_ARRAYS or len(arrays) > MAX_ARRAYS:
        raise CheckpointError("checkpoint_too_large", "数组数量超过上限")
    unknown = sorted(set(arrays) - set(specs))
    missing = sorted(set(specs) - set(arrays))
    if unknown or missing:
        raise CheckpointError(
            "invalid_checkpoint",
            "数组集合与元数据不一致",
            details={"unknown": unknown, "missing": missing},
        )
    out: dict[str, np.ndarray] = {}
    total = 0
    for name, spec in specs.items():
        if not isinstance(spec, Mapping):
            raise CheckpointError("invalid_checkpoint", f"{name} 数组描述无效")
        if spec.get("dtype") != "<f8":
            raise CheckpointError("invalid_checkpoint", f"{name} 数组类型不受支持")
        shape = spec.get("shape")
        if not isinstance(shape, list) or any(
            not isinstance(dim, int) or isinstance(dim, bool) or dim < 0 for dim in shape
        ):
            raise CheckpointError("invalid_checkpoint", f"{name} 形状无效")
        count = 1
        for dim in shape:
            count *= dim
        nbytes = count * 8
        declared = spec.get("nbytes")
        if declared != nbytes or nbytes > MAX_ARRAY_BYTES:
            raise CheckpointError(
                "checkpoint_too_large",
                f"{name} 声明大小与形状不符或超过上限",
                details={"name": name, "nbytes": nbytes},
            )
        total += nbytes
        if total > MAX_TOTAL_ARRAY_BYTES:
            raise CheckpointError("checkpoint_too_large", "数组总大小超过上限")
        raw = arrays[name]
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != nbytes:
            raise CheckpointError("invalid_checkpoint", f"{name} 字节长度不符")
        if hashlib.sha256(bytes(raw)).hexdigest() != spec.get("sha256"):
            raise CheckpointError(
                "checkpoint_bad_array_digest",
                f"{name} 数组校验失败",
                details={"name": name},
            )
        out[name] = np.frombuffer(bytes(raw), dtype="<f8").reshape(shape).copy()
    return out


def _enc_gaussian(
    arrays: dict[str, bytes], specs: dict[str, Any], prefix: str, state: GaussianState
) -> None:
    _add_array(arrays, specs, f"{prefix}.V", state.V)
    _add_array(arrays, specs, f"{prefix}.rbar", state.rbar)


def _dec_gaussian(
    loaded: Mapping[str, np.ndarray], prefix: str, *, expected_modes: int | None = None
) -> GaussianState:
    V = loaded[f"{prefix}.V"]
    rbar = loaded[f"{prefix}.rbar"]
    if V.ndim != 2 or V.shape[0] != V.shape[1] or rbar.ndim != 1:
        raise CheckpointError("invalid_checkpoint", f"{prefix} 高斯数组形状无效")
    if V.shape[0] != rbar.shape[0] or V.shape[0] % 2 != 0:
        raise CheckpointError("invalid_checkpoint", f"{prefix} 高斯数组维度不匹配")
    if expected_modes is not None and V.shape[0] != 2 * expected_modes:
        raise CheckpointError("invalid_checkpoint", f"{prefix} 模式数与数组不匹配")
    return GaussianState(V=V.copy(), rbar=rbar.copy())


def _enc_process(state: ProcessState) -> dict[str, Any]:
    return {
        "spec": _thaw_mapping(state.spec),
        "identity": _thaw_mapping(state.identity),
        "seed": int(state.seed),
        "repeat": int(state.repeat),
        "algorithm": state.algorithm,
        "branch_policy": state.branch_policy,
        "branch_tag": state.branch_tag,
        "memory": {str(k): _enc_number(v) for k, v in state.memory.items()},
        "cached_slot": state.cached_slot,
        "cached_values": {str(k): _enc_number(v) for k, v in state.cached_values.items()},
        "fingerprint": state.fingerprint,
    }


def _dec_process(raw: Any) -> ProcessState | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "process 描述无效")
    try:
        spec = copy.deepcopy(dict(raw["spec"]))
        normalized = validate_process_spec(spec)
    except (ProcessError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"过程配置无效：{exc}") from exc
    try:
        state = ProcessState(
            spec=MappingProxyType(spec),
            identity=MappingProxyType(copy.deepcopy(dict(raw["identity"]))),
            seed=int(raw["seed"]),
            repeat=int(raw["repeat"]),
            algorithm=str(raw["algorithm"]),
            branch_policy=str(raw["branch_policy"]),
            branch_tag=raw.get("branch_tag"),
            memory=MappingProxyType(
                {str(k): _dec_number(v, "process.memory") for k, v in raw["memory"].items()}
            ),
            cached_slot=raw.get("cached_slot"),
            cached_values=MappingProxyType(
                {
                    str(k): _dec_number(v, "process.cached_values")
                    for k, v in raw["cached_values"].items()
                }
            ),
            fingerprint="",
            _processes=tuple(MappingProxyType(item) for item in normalized["processes"]),
            _bindings=tuple(MappingProxyType(item) for item in normalized["bindings"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"过程状态字段无效：{exc}") from exc
    cached_slot = state.cached_slot
    if cached_slot is not None and (
        not isinstance(cached_slot, int) or isinstance(cached_slot, bool) or cached_slot < 0
    ):
        raise CheckpointError("invalid_checkpoint", "process.cached_slot 无效")
    fp = process_fingerprint(state)
    if fp != raw.get("fingerprint"):
        raise CheckpointError("checkpoint_bad_digest", "过程状态指纹不匹配")
    return ProcessState(
        spec=state.spec,
        identity=state.identity,
        seed=state.seed,
        repeat=state.repeat,
        algorithm=state.algorithm,
        branch_policy=state.branch_policy,
        branch_tag=state.branch_tag,
        memory=state.memory,
        cached_slot=state.cached_slot,
        cached_values=state.cached_values,
        fingerprint=fp,
        _processes=state._processes,
        _bindings=state._bindings,
    )


def _enc_moment_query(query: MomentQuery) -> dict[str, Any]:
    return {
        "name": query.name,
        "targets": [
            {
                "name": target.name,
                "terms": [
                    {
                        "instance": term.instance,
                        "offset": int(term.offset),
                        "weight": _enc_number(term.weight),
                    }
                    for term in target.terms
                ],
            }
            for target in query.targets
        ],
        "starts": [int(item) for item in query.starts],
        "sliding_first": query.sliding_first,
        "sliding_last": query.sliding_last,
        "sliding_period": int(query.sliding_period),
    }


def _dec_moment_query(raw: Any) -> MomentQuery:
    if not isinstance(raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "moment query 格式无效")
    try:
        return MomentQuery(
            name=str(raw["name"]),
            targets=tuple(
                MomentTarget(
                    name=str(target["name"]),
                    terms=tuple(
                        MomentTerm(
                            instance=str(term["instance"]),
                            offset=int(term["offset"]),
                            weight=_dec_number(term["weight"], "moment.term.weight"),
                        )
                        for term in target["terms"]
                    ),
                )
                for target in raw["targets"]
            ),
            starts=tuple(int(item) for item in raw.get("starts", [])),
            sliding_first=raw.get("sliding_first"),
            sliding_last=raw.get("sliding_last"),
            sliding_period=int(raw.get("sliding_period", 1)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"moment query 字段无效：{exc}") from exc


def _enc_moment(
    arrays: dict[str, bytes], specs: dict[str, Any], moment: MomentState
) -> dict[str, Any]:
    pending_payloads: list[dict[str, Any]] = []
    for index, (_key, window) in enumerate(
        sorted(moment.pending.items(), key=lambda item: (item[0][0], item[0][1]))
    ):
        prefix = f"moment.pending.{index}"
        _add_array(arrays, specs, f"{prefix}.mean", window.mean)
        _add_array(arrays, specs, f"{prefix}.covariance", window.covariance)
        _add_array(arrays, specs, f"{prefix}.cross", window.cross)
        contributions: list[dict[str, Any]] = []
        for c_index, ((slot, instance), weights) in enumerate(sorted(window.contributions.items())):
            name = f"{prefix}.contrib.{c_index}"
            _add_array(arrays, specs, name, weights)
            contributions.append({"slot": int(slot), "instance": str(instance), "array": name})
        pending_payloads.append(
            {
                "key": [str(window.query_name), int(window.start_slot)],
                "query_name": window.query_name,
                "start_slot": int(window.start_slot),
                "end_slot": int(window.end_slot),
                "target_names": list(window.target_names),
                "contributions": contributions,
                "required_keys": [_enc_key(key_item) for key_item in sorted(window.required_keys)],
                "arrays": {
                    "mean": f"{prefix}.mean",
                    "covariance": f"{prefix}.covariance",
                    "cross": f"{prefix}.cross",
                },
            }
        )
    results_payloads: list[dict[str, Any]] = []
    for index, result in enumerate(moment.results):
        prefix = f"moment.result.{index}"
        _add_array(arrays, specs, f"{prefix}.mean", result.mean)
        _add_array(arrays, specs, f"{prefix}.covariance", result.covariance)
        results_payloads.append(
            {
                "query": result.query,
                "start_slot": int(result.start_slot),
                "end_slot": int(result.end_slot),
                "valid": bool(result.valid),
                "reason": result.reason,
                "target_names": list(result.target_names),
                "arrays": {
                    "mean": f"{prefix}.mean",
                    "covariance": f"{prefix}.covariance",
                },
            }
        )
    return {
        "queries": [_enc_moment_query(query) for query in moment.queries],
        "pending": pending_payloads,
        "results": results_payloads,
    }


def _dec_moment(raw: Any, loaded: Mapping[str, np.ndarray]) -> MomentState | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "moment 描述无效")
    queries = tuple(_dec_moment_query(item) for item in raw.get("queries", []))
    pending: dict[tuple[str, int], _PendingWindow] = {}
    for item in raw.get("pending", []):
        try:
            key = (str(item["key"][0]), int(item["key"][1]))
            names = item["arrays"]
            mean = loaded[names["mean"]]
            covariance = loaded[names["covariance"]]
            cross = loaded[names["cross"]]
            contributions: dict[tuple[int, str], np.ndarray] = {}
            for contribution in item.get("contributions", []):
                contributions[(int(contribution["slot"]), str(contribution["instance"]))] = loaded[
                    contribution["array"]
                ].copy()
            required = frozenset(
                _dec_key(key_item, "moment.required_key")
                for key_item in item.get("required_keys", [])
            )
            if (
                key != (str(item["query_name"]), int(item["start_slot"]))
                or len(mean.shape) != 1
                or covariance.shape != (mean.shape[0], mean.shape[0])
                or cross.ndim != 2
                or cross.shape[0] != mean.shape[0]
            ):
                raise CheckpointError("invalid_checkpoint", "未完成矩窗口数组形状无效")
            window = _PendingWindow(
                query_name=str(item["query_name"]),
                start_slot=int(item["start_slot"]),
                end_slot=int(item["end_slot"]),
                target_names=tuple(str(name) for name in item["target_names"]),
                mean=mean.copy(),
                covariance=covariance.copy(),
                cross=cross.copy(),
                contributions=contributions,
                required_keys=required,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CheckpointError("invalid_checkpoint", f"未完成矩窗口字段无效：{exc}") from exc
        pending[key] = window
    results: list[MomentResult] = []
    for item in raw.get("results", []):
        try:
            names = item["arrays"]
            mean = loaded[names["mean"]].copy()
            covariance = loaded[names["covariance"]].copy()
            if mean.ndim != 1 or covariance.shape != (mean.shape[0], mean.shape[0]):
                raise CheckpointError("invalid_checkpoint", "矩结果数组形状无效")
            results.append(
                MomentResult(
                    query=str(item["query"]),
                    start_slot=int(item["start_slot"]),
                    end_slot=int(item["end_slot"]),
                    valid=bool(item["valid"]),
                    reason=item.get("reason"),
                    target_names=tuple(str(name) for name in item["target_names"]),
                    mean=mean,
                    covariance=covariance,
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CheckpointError("invalid_checkpoint", f"矩结果字段无效：{exc}") from exc
    return MomentState(queries=queries, pending=pending, results=results)


def _enc_in_flight(entry: InFlight) -> dict[str, Any]:
    return {
        "mode": _enc_key(entry.mode),
        "delay": entry.delay,
        "due_slot": int(entry.due_slot),
        "sequence": int(entry.sequence),
    }


def _dec_in_flight(raw: Any, path: str) -> InFlight:
    if not isinstance(raw, Mapping):
        raise CheckpointError("invalid_checkpoint", f"{path} 在途队列项无效")
    try:
        return InFlight(
            mode=_dec_key(raw["mode"], path),
            delay=str(raw["delay"]),
            due_slot=int(raw["due_slot"]),
            sequence=int(raw["sequence"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"{path} 在途队列字段无效") from exc


def _enc_pending(entry: PendingControl) -> dict[str, Any]:
    return {
        "target_slot": int(entry.target_slot),
        "target_instance": entry.target_instance,
        "target_param": entry.target_param,
        "source_key": _enc_key(entry.source_key),
        "value": _enc_value(entry.value),
        "visible_slot": int(entry.visible_slot),
        "effective_slot": int(entry.effective_slot),
    }


def _dec_pending(raw: Any) -> PendingControl:
    if not isinstance(raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "控制队列项无效")
    try:
        return PendingControl(
            target_slot=int(raw["target_slot"]),
            target_instance=str(raw["target_instance"]),
            target_param=str(raw["target_param"]),
            source_key=_dec_key(raw["source_key"], "pending.source_key"),
            value=_dec_value(raw["value"], "pending.value"),
            visible_slot=int(raw["visible_slot"]),
            effective_slot=int(raw["effective_slot"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"控制队列字段无效：{exc}") from exc


def _enc_log(entry: EventLog) -> dict[str, Any]:
    return {
        "action": entry.action,
        "slot": int(entry.slot),
        "instance": entry.instance,
        "port": entry.port,
        "key": None if entry.key is None else _enc_key(entry.key),
        "mode": None if entry.mode is None else _enc_key(entry.mode),
        "due_slot": entry.due_slot,
        "detail": entry.detail,
    }


def _dec_log(raw: Any) -> EventLog:
    if not isinstance(raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "事件日志项无效")
    try:
        return EventLog(
            action=str(raw["action"]),
            slot=int(raw["slot"]),
            instance=str(raw.get("instance", "")),
            port=str(raw.get("port", "")),
            key=None if raw.get("key") is None else _dec_key(raw["key"], "log.key"),
            mode=None if raw.get("mode") is None else _dec_key(raw["mode"], "log.mode"),
            due_slot=raw.get("due_slot"),
            detail=str(raw.get("detail", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"事件日志字段无效：{exc}") from exc


def _enc_slices(
    arrays: dict[str, bytes], specs: dict[str, Any], slices: Mapping[tuple[int, str], Slice]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, (_key, value) in enumerate(sorted(slices.items())):
        prefix = f"slice.{index}"
        _enc_gaussian(arrays, specs, f"{prefix}.state", value.state)
        out.append(
            {
                "slot": int(value.slot),
                "stage": value.stage,
                "modes": [_enc_key(mode) for mode in value.modes],
                "state": prefix + ".state",
                "readouts": [[_enc_key(k), _enc_value(v)] for k, v in value.readouts.items()],
                "in_flight": [_enc_in_flight(entry) for entry in value.in_flight],
                "outputs": [[_enc_key(k), _enc_key(v)] for k, v in value.outputs.items()],
            }
        )
    return out


def _dec_slices(raw: Any, loaded: Mapping[str, np.ndarray]) -> dict[tuple[int, str], Slice]:
    out: dict[tuple[int, str], Slice] = {}
    if not isinstance(raw, list):
        raise CheckpointError("invalid_checkpoint", "slices 必须是数组")
    for item in raw:
        if not isinstance(item, Mapping):
            raise CheckpointError("invalid_checkpoint", "slice 项无效")
        try:
            prefix = str(item["state"])
            modes = tuple(_dec_key(mode, "slice.modes") for mode in item["modes"])
            state = _dec_gaussian(loaded, prefix, expected_modes=len(modes))
            readouts = {
                _dec_key(k, "slice.readouts"): _dec_value(v, "slice.readouts")
                for k, v in item["readouts"]
            }
            in_flight = tuple(
                _dec_in_flight(entry, "slice.in_flight") for entry in item["in_flight"]
            )
            outputs = {
                _dec_key(k, "slice.outputs"): _dec_key(v, "slice.outputs")
                for k, v in item["outputs"]
            }
            sl = Slice(
                slot=int(item["slot"]),
                stage=str(item["stage"]),
                modes=modes,
                state=state,
                readouts=readouts,
                in_flight=in_flight,
                outputs=outputs,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CheckpointError("invalid_checkpoint", f"slice 字段无效：{exc}") from exc
        out[(sl.slot, sl.stage)] = sl
    return out


def encode_checkpoint(session: Any) -> CheckpointBundle:
    """Encode a Session into a versioned metadata + binary array bundle."""

    if _SESSION_CLS is None or not isinstance(session, _SESSION_CLS):
        raise TypeError("encode_checkpoint expects an experiment Session")
    arrays: dict[str, bytes] = {}
    specs: dict[str, Any] = {}
    state = session.run_state
    tdm = state.tdm
    _enc_gaussian(arrays, specs, "tdm.state", tdm.state)
    tdm_meta = {
        "order": [_enc_key(mode) for mode in tdm.order],
        "records": [
            [
                record.mode.instance,
                record.mode.port,
                int(record.mode.slot),
                record.mode.op,
                record.status,
                record.physical,
            ]
            for record in tdm.records.values()
        ],
        "queues": {
            str(delay): [
                {
                    "due_slot": int(due_slot),
                    "entries": [_enc_in_flight(entry) for entry in entries],
                }
                for due_slot, entries in sorted(by_slot.items())
            ]
            for delay, by_slot in tdm._queues.items()
        },
        "sequence": int(tdm._sequence),
        "verify_uncertainty": bool(tdm._verify_uncertainty),
        "retired_below": int(tdm._retired_below),
    }
    moment_meta = (
        _enc_moment(arrays, specs, state.moment_state) if state.moment_state is not None else None
    )
    slices_meta = _enc_slices(arrays, specs, state.slices)
    run_meta = {
        "plan_version": state.plan_version,
        "config_version": state.config_version,
        "slot": int(state.slot),
        "event_index": int(state.event_index),
        "slot_open": bool(state.slot_open),
        "delay_available": [[str(k), _enc_key(v)] for k, v in state.delay_available.items()],
        "named_outputs": [[_enc_key(k), _enc_key(v)] for k, v in state.named_outputs.items()],
        "readouts": [[_enc_key(k), _enc_value(v)] for k, v in state.readouts.items()],
        "consumed": [_enc_key(key) for key in state.consumed],
        "pending_controls": [_enc_pending(entry) for entry in state.pending_controls],
        "logs": [_enc_log(entry) for entry in state.logs],
        "slices": slices_meta,
        "active_peak": int(state.active_peak),
        "drain_from": state.drain_from,
        "container_peaks": {str(k): int(v) for k, v in state.container_peaks.items()},
        "run_kind": state.run_kind,
        "query_version": state.query_version,
        "tdm": tdm_meta,
        "moment": moment_meta,
        "process": _enc_process(state.process_state) if state.process_state is not None else None,
        "control_policy": _thaw_mapping(state.control_policy)
        if state.control_policy is not None
        else None,
        "policy_version": state.policy_version,
        "random_policy": state.random_policy,
        "random_tag": state.random_tag,
    }
    setting = session.setting
    session_meta = {
        "machine_identity": session.machine_identity,
        "machine_id": session.machine.machine_id if session.machine else None,
        "machine_version": session.machine.version if session.machine else None,
        "setting_index": int(session.setting_index),
        "setting_name": session.setting_name,
        "phase": session.phase,
        "paused_phase": session.paused_phase,
        "completed_slots": int(session.completed_slots),
        "acquired_slots": int(session.acquired_slots),
        "finalized": bool(session.finalized),
        "settled": bool(session.settled),
        "cancel_reason": session.cancel_reason,
        "drain_cutoff": session.drain_cutoff,
        "retain_final_state": bool(session.retain_final_state),
        "record_indices": [dict(item) for item in session.record_indices],
        "moment_indices": [dict(item) for item in session.moment_indices],
        "last_retained": copy.deepcopy(session.last_retained),
        "start": _thaw_mapping(session.start),
        "identity": session.identity,
        "prepared_fingerprint": session.prepared_effective.fingerprint,
        "setting": {
            "name": setting.name,
            "plan_version": setting.plan_version,
            "config_version": setting.config_version,
            "query_version": setting.query_version,
            "mode": setting.mode,
            "history": setting.history,
            "warmup_slots": int(setting.warmup_slots),
            "acquisition_slots": int(setting.acquisition_slots),
            "total_slots": int(setting.total_slots),
        },
    }
    meta = {
        "schema": CHECKPOINT_SCHEMA,
        "format_version": CHECKPOINT_VERSION,
        "kind": "session",
        "session": session_meta,
        "run_state": run_meta,
        "array_specs": specs,
    }
    digest = _hash_json(meta)
    return CheckpointBundle(
        meta=MappingProxyType(meta),
        arrays=MappingProxyType(arrays),
        digest=digest,
    )


def decode_checkpoint(bundle: CheckpointBundle, prepared: Any) -> Any:
    """Validate and rebuild a fresh Session from a bundle and prepared run."""

    from cvsim.tdm import moments as _moments
    from cvsim.tdm import runtime as _runtime

    if _SESSION_CLS is None:
        raise CheckpointError(
            "session_class_unregistered",
            "恢复检查点前需要先加载实验会话模块",
        )
    if not isinstance(bundle, CheckpointBundle):
        raise TypeError("decode_checkpoint expects a CheckpointBundle")
    meta_raw = bundle.meta
    if not isinstance(meta_raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "检查点 meta 必须是对象")
    try:
        meta_json = _canonical_json(_thaw_mapping(meta_raw))
    except (TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", "检查点 meta 无法规范化") from exc
    if len(meta_json.encode("utf-8")) > MAX_META_BYTES:
        raise CheckpointError("checkpoint_too_large", "检查点 meta 超过上限")
    meta = json.loads(meta_json)
    if meta.get("schema") != CHECKPOINT_SCHEMA:
        raise CheckpointError(
            "unsupported_checkpoint_schema",
            f"不支持的检查点格式 {meta.get('schema')!r}",
        )
    if meta.get("format_version") != CHECKPOINT_VERSION:
        raise CheckpointError("unsupported_checkpoint_version", "检查点版本不受支持")
    if meta.get("kind") != "session":
        raise CheckpointError("invalid_checkpoint", "需要 session 类型检查点")
    expected_digest = _hash_json(meta)
    if bundle.digest != expected_digest:
        raise CheckpointError("checkpoint_bad_digest", "检查点摘要校验失败")
    if "array_specs" not in meta:
        raise CheckpointError("invalid_checkpoint", "检查点缺少数组描述")
    loaded = _load_arrays(meta, bundle.arrays)
    if hasattr(prepared, "prepared") and hasattr(prepared.prepared, "setting_runs"):
        prepared = prepared.prepared
    if not hasattr(prepared, "setting_runs"):
        raise CheckpointError("incompatible_checkpoint", "需要 PreparedRun 解码检查点")
    session_meta = meta.get("session")
    if not isinstance(session_meta, dict):
        raise CheckpointError("invalid_checkpoint", "检查点缺少 session")
    setting_meta = session_meta.get("setting", {})
    setting_index = session_meta.get("setting_index")
    if (
        not isinstance(setting_index, int)
        or isinstance(setting_index, bool)
        or not 0 <= setting_index < len(prepared.setting_runs)
    ):
        raise CheckpointError("invalid_checkpoint", "检查点设置索引越界")
    setting = prepared.setting_runs[setting_index]
    mismatches: list[str] = []
    if setting_meta.get("plan_version") != setting.plan_version:
        mismatches.append("plan_version")
    if setting_meta.get("config_version") != setting.config_version:
        mismatches.append("config_version")
    if setting_meta.get("query_version") != setting.query_version:
        mismatches.append("query_version")
    if session_meta.get("prepared_fingerprint") != prepared.fingerprint:
        mismatches.append("prepared_fingerprint")
    if session_meta.get("setting_name") != setting.name:
        mismatches.append("setting_name")
    if mismatches:
        raise CheckpointError(
            "incompatible_checkpoint",
            "检查点与当前计划/配置不匹配",
            details={"mismatches": mismatches},
        )
    run_meta = meta.get("run_state")
    if not isinstance(run_meta, dict):
        raise CheckpointError("invalid_checkpoint", "检查点缺少运行状态")
    if (
        run_meta.get("plan_version") != setting.plan_version
        or run_meta.get("config_version") != setting.config_version
    ):
        raise CheckpointError(
            "incompatible_checkpoint",
            "检查点内运行状态与计划/配置指纹不匹配",
        )
    tdm_meta = run_meta.get("tdm")
    if not isinstance(tdm_meta, dict):
        raise CheckpointError("invalid_checkpoint", "缺少 TDM 状态描述")
    try:
        order = [_dec_key(mode, "tdm.order") for mode in tdm_meta["order"]]
        gaussian = _dec_gaussian(loaded, "tdm.state", expected_modes=len(order))
        records: dict[EventKey, ModeRecord] = {}
        for item in tdm_meta["records"]:
            if not isinstance(item, list) or len(item) != 6:
                raise CheckpointError("invalid_checkpoint", "tdm.records 项格式无效")
            instance, port, slot, op, status, physical = item
            if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
                raise CheckpointError("invalid_checkpoint", "tdm.records 槽号无效")
            mode = EventKey(str(instance), str(port), slot, str(op))
            if status not in {"active", "in_flight", "kept", "consumed", "discarded"}:
                raise CheckpointError("invalid_checkpoint", f"未知模式状态 {status!r}")
            if physical is not None and (
                not isinstance(physical, int) or isinstance(physical, bool)
            ):
                raise CheckpointError("invalid_checkpoint", "模式物理索引无效")
            records[mode] = ModeRecord(mode=mode, status=status, physical=physical)
        queues: dict[str, dict[int, list[InFlight]]] = {}
        raw_queues = tdm_meta.get("queues", {})
        if not isinstance(raw_queues, Mapping):
            raise CheckpointError("invalid_checkpoint", "tdm.queues 必须是对象")
        for delay, entries in raw_queues.items():
            if not isinstance(delay, str) or not delay:
                raise CheckpointError("invalid_checkpoint", "延时队列 id 无效")
            for bucket in entries:
                due_slot = bucket["due_slot"]
                if not isinstance(due_slot, int) or isinstance(due_slot, bool) or due_slot < 0:
                    raise CheckpointError("invalid_checkpoint", "延时队列槽号无效")
                queue: list[InFlight] = []
                for entry_raw in bucket["entries"]:
                    entry = _dec_in_flight(entry_raw, "tdm.queues")
                    if entry.delay != delay or entry.due_slot != due_slot:
                        raise CheckpointError("invalid_checkpoint", "在途队列项与队列键不一致")
                    queue.append(entry)
                queues.setdefault(delay, {})[due_slot] = queue
        retired_below = tdm_meta.get("retired_below", 0)
        if (
            not isinstance(retired_below, int)
            or isinstance(retired_below, bool)
            or retired_below < 0
        ):
            raise CheckpointError("invalid_checkpoint", "retired_below 无效")
        sequence = tdm_meta.get("sequence", 0)
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
            raise CheckpointError("invalid_checkpoint", "tdm sequence 无效")
        tdm = object.__new__(TdmState)
        tdm.state = gaussian.copy()
        tdm.order = list(order)
        tdm.records = records
        tdm._queues = queues
        tdm._sequence = sequence
        tdm._verify_uncertainty = True
        tdm._retired_below = retired_below
        for _delay, by_slot in queues.items():
            for _due_slot_value, queue in by_slot.items():
                for entry in queue:
                    record = records.get(entry.mode)
                    if record is None or record.status != "in_flight":
                        raise CheckpointError(
                            "invalid_checkpoint",
                            f"在途模式 {entry.mode!r} 状态不一致",
                        )
        tdm.validate(uncertainty=True)
    except CheckpointError:
        raise
    except (KeyError, TypeError, ValueError, TdmError) as exc:
        raise CheckpointError("invalid_checkpoint", f"TDM 状态无效：{exc}") from exc
    moment_state = _dec_moment(run_meta.get("moment"), loaded)
    process_state = _dec_process(run_meta.get("process"))
    slices = _dec_slices(run_meta.get("slices"), loaded)
    try:
        readouts = {
            _dec_key(k, "readouts"): _dec_value(v, "readouts") for k, v in run_meta["readouts"]
        }
        consumed = {_dec_key(k, "consumed") for k in run_meta["consumed"]}
        named_outputs = {
            _dec_key(k, "named_outputs"): _dec_key(v, "named_outputs")
            for k, v in run_meta["named_outputs"]
        }
        delay_available = {
            str(delay): _dec_key(mode, "delay_available")
            for delay, mode in run_meta["delay_available"]
        }
        pending = [_dec_pending(item) for item in run_meta.get("pending_controls", [])]
        logs = [_dec_log(item) for item in run_meta.get("logs", [])]
        state = RunState(
            plan_version=str(run_meta["plan_version"]),
            config_version=str(run_meta["config_version"]),
            config=setting.config,
            tdm=tdm,
            slot=int(run_meta["slot"]),
            event_index=int(run_meta["event_index"]),
            slot_open=bool(run_meta["slot_open"]),
            delay_available=delay_available,
            named_outputs=named_outputs,
            readouts=readouts,
            consumed=consumed,
            pending_controls=pending,
            logs=logs,
            slices=slices,
            active_peak=int(run_meta["active_peak"]),
            drain_from=run_meta.get("drain_from"),
            container_peaks={
                str(k): int(v) for k, v in run_meta.get("container_peaks", {}).items()
            },
            run_kind=str(run_meta.get("run_kind", "conditional")),
            moment_state=moment_state,
            query_version=str(run_meta.get("query_version", "")),
            process_state=process_state,
            control_policy=(
                copy.deepcopy(run_meta["control_policy"])
                if run_meta.get("control_policy") is not None
                else None
            ),
            policy_version=str(run_meta.get("policy_version", "")),
            random_policy=str(run_meta.get("random_policy", "same")),
            random_tag=str(run_meta.get("random_tag", "")),
        )
    except CheckpointError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"运行状态字段无效：{exc}") from exc
    if state.run_kind == "unconditional":
        if moment_state is None:
            raise CheckpointError("invalid_checkpoint", "无条件运行缺少矩状态")
        try:
            state = _moments.resume_moments(
                setting.plan,
                state,
                config=setting.config,
                queries=setting.queries,
                policy=state.control_policy,
            )
        except TdmError as exc:
            raise CheckpointError("incompatible_checkpoint", f"矩状态恢复失败：{exc}") from exc
    else:
        try:
            state = _runtime.resume(
                setting.plan,
                state,
                config=setting.config,
                policy=state.control_policy,
            )
        except TdmError as exc:
            raise CheckpointError("incompatible_checkpoint", f"运行状态恢复失败：{exc}") from exc
    if moment_state is not None:
        try:
            _moments.validate_moment_state(setting.plan, state)
        except TdmError as exc:
            raise CheckpointError("invalid_checkpoint", f"矩状态校验失败：{exc}") from exc
    try:
        session = _SESSION_CLS(
            prepared_effective=prepared,
            machine=None,
            machine_identity=session_meta.get("machine_identity"),
            setting_index=setting_index,
            setting_name=setting.name,
            run_state=state,
            phase=str(session_meta["phase"]),
            paused_phase=session_meta.get("paused_phase"),
            completed_slots=int(session_meta["completed_slots"]),
            acquired_slots=int(session_meta["acquired_slots"]),
            finalized=bool(session_meta["finalized"]),
            settled=bool(session_meta["settled"]),
            cancel_reason=session_meta.get("cancel_reason"),
            drain_cutoff=session_meta.get("drain_cutoff"),
            retain_final_state=bool(session_meta.get("retain_final_state", True)),
            record_indices=tuple(dict(item) for item in session_meta.get("record_indices", [])),
            moment_indices=tuple(dict(item) for item in session_meta.get("moment_indices", [])),
            last_retained=copy.deepcopy(session_meta.get("last_retained")),
            start=dict(session_meta.get("start", {})),
            identity=str(session_meta.get("identity", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointError("invalid_checkpoint", f"会话字段无效：{exc}") from exc
    return session


# ---------------------------------------------------------------------------
# Engineering (P5) checkpoint extension — independent version
# ---------------------------------------------------------------------------

ENGINEERING_CHECKPOINT_SCHEMA = "cvsim_engineering_checkpoint_v1"
ENGINEERING_CHECKPOINT_VERSION = 2


def _enc_state_array(arrays: dict[str, bytes], specs: dict[str, Any], name: str, arr: Any) -> None:
    _add_array(arrays, specs, name, np.asarray(arr))


def encode_engineering_checkpoint(
    state: Any,
    *,
    config_fingerprint: str = "",
    plan_version: str = "engineering_v1",
    design_id: str = "",
    grid_dt: float | None = None,
    extra_meta: Mapping[str, Any] | None = None,
) -> CheckpointBundle:
    """Encode an engineering run state into an independent-version bundle.

    Old v1 decoders reject this bundle because ``meta.schema`` is
    :data:`ENGINEERING_CHECKPOINT_SCHEMA` (not ``CHECKPOINT_SCHEMA``).
    The bundle reuses the same JSON metadata, array descriptions, canonical
    hash and digest envelope as the v1 kernel checkpoints.
    """
    from cvsim.tdm.engineering_runtime import EngineeringRunState

    if not isinstance(state, EngineeringRunState):
        raise CheckpointError("invalid_checkpoint", "需要 EngineeringRunState 编码工程检查点")
    arrays: dict[str, bytes] = {}
    specs: dict[str, Any] = {}

    # Delay stream inputs and outputs as registered arrays.
    def enc_gaussian(prefix: str, g: Any) -> None:
        if g is None:
            return
        _enc_state_array(arrays, specs, f"{prefix}.V", g.V)
        _enc_state_array(arrays, specs, f"{prefix}.rbar", g.rbar)

    delay = state.delay_state
    input_meta = []
    for slot, g in sorted(delay.input_history.items()):
        if not isinstance(slot, int) or slot < 0:
            raise CheckpointError("invalid_checkpoint", "输入历史槽号必须为非负整数")
        key = f"input.{slot}"
        enc_gaussian(key, g)
        input_meta.append({"slot": int(slot), "nmode": int(g.nmode)})
    output_meta = []
    for (did, slot), g in sorted(delay.outputs.items()):
        key = f"output.{did}.{slot}"
        enc_gaussian(key, g)
        output_meta.append({"delay_id": str(did), "slot": int(slot), "nmode": int(g.nmode)})
    delay_output_meta = {
        f"{did}\x1f{slot}": dict(meta)
        for (did, slot), meta in sorted(delay.output_meta.items())
    }

    visible_meta = None
    if state.visible is not None:
        vis = state.visible
        _enc_state_array(arrays, specs, "visible.mean", vis.mean)
        _enc_state_array(arrays, specs, "visible.cov", vis.cov)
        transform = dict(vis.transform)
        transform.pop("H", None)
        transform.pop("R", None)
        transform.pop("zero_info", None)
        visible_meta = {
            "nmode": int(vis.nmode),
            "output_ids": list(vis.output_ids),
            "output_available_s": list(vis.output_available_s),
            "transform": _thaw_mapping(transform),
            "delivered": [dict(d) for d in vis.delivered],
            "status": vis.status,
            "reason": vis.reason,
            "last_available_s": vis.last_available_s,
            "version": vis.version,
        }
        visible_has_transform = True
    else:
        visible_has_transform = False

    # Pending delivery / control queues are JSON-safe scalars only.
    meta_state = {
        "slot": int(state.slot),
        "time_s": float(state.time_s),
        "rng_cursor": int(state.rng_cursor),
        "last_random_key": str(state.last_random_key),
        "cancelled": bool(state.cancelled),
        "delay_slot": int(delay.slot),
        "delay_drained": bool(delay.drained),
        "delay_max_slot": delay.max_slot,
        "input_history": input_meta,
        "outputs": output_meta,
        "delay_output_meta": delay_output_meta,
        "internal_samples": [dict(x) for x in state.internal_samples],
        "pending_delivery": [
            {k: (list(v) if isinstance(v, tuple) else v) for k, v in r.items()}
            for r in state.pending_delivery
        ],
        "public_records": {
            k: {kk: (list(vv) if isinstance(vv, tuple) else vv) for kk, vv in v.items()}
            for k, v in state.public_records.items()
        },
        "delivered_order": list(state.delivered_order),
        "delivered_ids": sorted(state.delivered_ids),
        "pending_controls": [dict(c) for c in state.pending_controls],
        "effective_controls": [dict(c) for c in state.effective_controls],
        "visible": visible_meta,
        "visible_has_transform": visible_has_transform,
        "waveform_blocks": [dict(b) for b in state.waveform_blocks],
        "events": [dict(e) for e in state.events],
    }
    meta: dict[str, Any] = {
        "schema": ENGINEERING_CHECKPOINT_SCHEMA,
        "format_version": ENGINEERING_CHECKPOINT_VERSION,
        "kind": "engineering_session",
        "config_fingerprint": str(config_fingerprint),
        "plan_version": str(plan_version),
        "design_id": str(design_id),
        "grid_dt": grid_dt,
        "array_specs": specs,
        "state": meta_state,
    }
    if extra_meta:
        meta["extra"] = _thaw_mapping(dict(extra_meta))
    digest = _hash_json(meta)
    return CheckpointBundle(meta=meta, arrays=arrays, digest=digest)


def decode_engineering_checkpoint(
    bundle: CheckpointBundle,
    *,
    expected_config_fingerprint: str | None = None,
    expected_design_id: str | None = None,
    expected_plan_version: str | None = None,
) -> dict[str, Any]:
    """Decode and validate an engineering checkpoint bundle.

    Returns:
        Mapping with ``state`` (:class:`EngineeringRunState`), ``config_fingerprint``,
        ``plan_version``, ``design_id``, ``grid_dt`` and ``extra``.

    Raises:
        CheckpointError: on wrong schema/version, bad digest, corrupted arrays,
            time reversal, dimension mismatch or incompatible configuration.
    """
    if not isinstance(bundle, CheckpointBundle):
        raise CheckpointError("invalid_checkpoint", "需要 CheckpointBundle 解码工程检查点")
    meta_raw = bundle.meta
    if not isinstance(meta_raw, Mapping):
        raise CheckpointError("invalid_checkpoint", "检查点 meta 必须是对象")
    meta_json = _canonical_json(_thaw_mapping(meta_raw))
    if len(meta_json.encode("utf-8")) > MAX_META_BYTES:
        raise CheckpointError("checkpoint_too_large", "检查点 meta 超过上限")
    meta = json.loads(meta_json)
    if meta.get("schema") != ENGINEERING_CHECKPOINT_SCHEMA:
        raise CheckpointError(
            "unsupported_checkpoint_schema",
            f"需要工程检查点 {ENGINEERING_CHECKPOINT_SCHEMA!r}，收到 {meta.get('schema')!r}",
        )
    if meta.get("format_version") != ENGINEERING_CHECKPOINT_VERSION:
        raise CheckpointError("unsupported_checkpoint_version", "工程检查点版本不受支持")
    if meta.get("kind") != "engineering_session":
        raise CheckpointError("invalid_checkpoint", "需要 engineering_session 类型检查点")
    if _hash_json(meta) != bundle.digest:
        raise CheckpointError("checkpoint_bad_digest", "检查点摘要校验失败")
    if (
        expected_config_fingerprint is not None
        and meta.get("config_fingerprint") != expected_config_fingerprint
    ):
        raise CheckpointError("incompatible_checkpoint", "工程检查点配置指纹不匹配")
    if expected_design_id is not None and meta.get("design_id") != expected_design_id:
        raise CheckpointError("incompatible_checkpoint", "工程检查点设计标识不匹配")
    if expected_plan_version is not None and meta.get("plan_version") != expected_plan_version:
        raise CheckpointError("incompatible_checkpoint", "工程检查点模型版本不匹配")
    state_meta = meta.get("state")
    if not isinstance(state_meta, dict):
        raise CheckpointError("invalid_checkpoint", "检查点缺少 state")
    loaded = _load_arrays(meta, bundle.arrays)

    from cvsim.gaussian.state import GaussianState
    from cvsim.tdm.engineering_runtime import DelayStreamState, EngineeringRunState

    def dec_gaussian(prefix: str, nmode: int) -> GaussianState:
        V = loaded[f"{prefix}.V"]
        rbar = loaded[f"{prefix}.rbar"]
        if V.shape != (2 * nmode, 2 * nmode) or rbar.shape != (2 * nmode,):
            raise CheckpointError("invalid_checkpoint", f"{prefix} 数组维数不匹配")
        if not (np.all(np.isfinite(V)) and np.all(np.isfinite(rbar))):
            raise CheckpointError("invalid_checkpoint", f"{prefix} 含非有限值")
        if not np.allclose(V, V.T, atol=1e-12, rtol=0.0):
            raise CheckpointError("invalid_checkpoint", f"{prefix} 协方差不对称")
        return GaussianState(V=V, rbar=rbar)

    delay = DelayStreamState()
    for entry in state_meta.get("input_history", []):
        slot = int(entry["slot"])
        nmode = int(entry["nmode"])
        if nmode < 1 or nmode > 4096:
            raise CheckpointError("invalid_checkpoint", "输入模式数越界")
        delay.input_history[slot] = dec_gaussian(f"input.{slot}", nmode)
    for entry in state_meta.get("outputs", []):
        did = str(entry["delay_id"])
        slot = int(entry["slot"])
        nmode = int(entry["nmode"])
        if nmode < 1 or nmode > 4096:
            raise CheckpointError("invalid_checkpoint", "输出模式数越界")
        delay.outputs[(did, slot)] = dec_gaussian(f"output.{did}.{slot}", nmode)
    for key, value in state_meta.get("delay_output_meta", {}).items():
        did, slot_text = key.split("\x1f")
        delay.output_meta[(did, int(slot_text))] = dict(value)
    delay.slot = int(state_meta.get("delay_slot", 0))
    delay.drained = bool(state_meta.get("delay_drained", False))
    max_slot = state_meta.get("delay_max_slot")
    delay.max_slot = None if max_slot is None else int(max_slot)

    slot = int(state_meta["slot"])
    time_s = float(state_meta["time_s"])
    if slot < 0 or time_s < 0.0:
        raise CheckpointError("invalid_checkpoint", "检查点时间/槽游标不能为负")
    # Time reversal check: committed time must be consistent with slot cursor.
    if state_meta.get("grid_dt") is not None and float(meta["grid_dt"]) <= 0:
        raise CheckpointError("invalid_checkpoint", "grid_dt 必须为正")
    if slot > 0 and time_s <= 0.0:
        raise CheckpointError("invalid_checkpoint", "时间游标倒退（slot>0 但 time_s<=0）")

    visible = None
    if state_meta.get("visible") is not None:
        vmeta = state_meta["visible"]
        mean = loaded["visible.mean"]
        cov = loaded["visible.cov"]
        nmode = int(vmeta["nmode"])
        if mean.shape != (2 * nmode + len(vmeta["output_ids"]),) or cov.shape != (
            mean.shape[0],
            mean.shape[0],
        ):
            raise CheckpointError("invalid_checkpoint", "可见后验数组维数不匹配")
        from cvsim.tdm.visible import VisibleState

        transform = dict(vmeta.get("transform", {}))
        # The numerical H/R are not needed for continuation of delivered-only
        # updates when outputs already exist; mark them absent explicitly.
        transform.pop("H", None)
        transform.pop("R", None)
        transform.setdefault("zero_info", [False] * len(vmeta["output_ids"]))
        visible = VisibleState(
            nmode=nmode,
            mean=mean,
            cov=cov,
            output_ids=tuple(vmeta["output_ids"]),
            output_available_s=tuple(float(x) for x in vmeta["output_available_s"]),
            transform=transform,
            delivered=[dict(d) for d in vmeta.get("delivered", [])],
            status=str(vmeta.get("status", "available")),
            reason=str(vmeta.get("reason", "")),
            last_available_s=vmeta.get("last_available_s"),
            version=str(vmeta.get("version", "visible_v1")),
        )

    def listify(record: dict[str, Any]) -> dict[str, Any]:
        out = dict(record)
        if "window" in out and isinstance(out["window"], list):
            out["window"] = tuple(out["window"])
        return out

    state = EngineeringRunState(
        slot=slot,
        time_s=time_s,
        delay_state=delay,
        internal_samples=[dict(x) for x in state_meta.get("internal_samples", [])],
        pending_delivery=[listify(r) for r in state_meta.get("pending_delivery", [])],
        public_records={
            k: listify(v) for k, v in state_meta.get("public_records", {}).items()
        },
        delivered_order=list(state_meta.get("delivered_order", [])),
        delivered_ids=set(state_meta.get("delivered_ids", [])),
        pending_controls=[dict(c) for c in state_meta.get("pending_controls", [])],
        effective_controls=[dict(c) for c in state_meta.get("effective_controls", [])],
        visible=visible,
        rng_cursor=int(state_meta.get("rng_cursor", 0)),
        last_random_key=str(state_meta.get("last_random_key", "")),
        events=[dict(e) for e in state_meta.get("events", [])],
        cancelled=bool(state_meta.get("cancelled", False)),
        waveform_blocks=[dict(b) for b in state_meta.get("waveform_blocks", [])],
    )
    return {
        "state": state,
        "config_fingerprint": meta.get("config_fingerprint", ""),
        "plan_version": meta.get("plan_version", ""),
        "design_id": meta.get("design_id", ""),
        "grid_dt": meta.get("grid_dt"),
        "extra": meta.get("extra", {}),
    }
