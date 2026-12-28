"""P8.8 iter47: 覆盖 checkpoint.decode_checkpoint 的各类损坏/不兼容路径
与 engineering_runtime.advance_engineering 的入口拒绝分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.tdm.checkpoint import (
    CHECKPOINT_SCHEMA,
    CHECKPOINT_VERSION,
    CheckpointBundle,
    CheckpointError,
    _hash_json,
    decode_checkpoint,
)
from cvsim.tdm.engineering_runtime import (
    CausalityError,
    EngineeringRunPlan,
    EngineeringRunState,
    advance_engineering,
)


def _bundle(
    meta: dict, arrays: dict[str, bytes] | None = None, *, bad_digest: bool = False
) -> CheckpointBundle:
    dig = "wrong" if bad_digest else _hash_json(meta)
    return CheckpointBundle(meta=meta, arrays=arrays or {}, digest=dig)


def test_decode_checkpoint_corruption_and_mismatch_paths() -> None:
    import cvsim.lab.experiment_session  # noqa: F401 - 确保 Session 已注册

    setting = SimpleNamespace(
        name="s0", plan_version="pv1", config_version="cv1", query_version="qv1"
    )
    prepared = SimpleNamespace(setting_runs=(setting,), fingerprint="pfp")

    with pytest.raises(TypeError):
        decode_checkpoint("not-a-bundle", prepared)  # type: ignore[arg-type]

    for meta, bad_digest, code in (
        ("bad", False, "invalid_checkpoint"),
        ({"schema": "other"}, False, "unsupported_checkpoint_schema"),
        (
            {"schema": CHECKPOINT_SCHEMA, "format_version": "0"},
            False,
            "unsupported_checkpoint_version",
        ),
        (
            {"schema": CHECKPOINT_SCHEMA, "format_version": CHECKPOINT_VERSION, "kind": "other"},
            False,
            "invalid_checkpoint",
        ),
        (
            {"schema": CHECKPOINT_SCHEMA, "format_version": CHECKPOINT_VERSION, "kind": "session"},
            True,
            "checkpoint_bad_digest",
        ),
        (
            {"schema": CHECKPOINT_SCHEMA, "format_version": CHECKPOINT_VERSION, "kind": "session"},
            False,
            "invalid_checkpoint",
        ),
        (
            {
                "schema": CHECKPOINT_SCHEMA,
                "format_version": CHECKPOINT_VERSION,
                "kind": "session",
                "array_specs": {},
            },
            False,
            "invalid_checkpoint",
        ),
        (
            {
                "schema": CHECKPOINT_SCHEMA,
                "format_version": CHECKPOINT_VERSION,
                "kind": "session",
                "array_specs": {},
                "session": {"setting_index": 99, "setting": {}},
            },
            False,
            "invalid_checkpoint",
        ),
        (
            {
                "schema": CHECKPOINT_SCHEMA,
                "format_version": CHECKPOINT_VERSION,
                "kind": "session",
                "array_specs": {},
                "session": {
                    "setting_index": 0,
                    "setting_name": "wrong_name",
                    "prepared_fingerprint": "wrong_fp",
                    "setting": {"plan_version": "x", "config_version": "y", "query_version": "z"},
                },
            },
            False,
            "incompatible_checkpoint",
        ),
    ):
        with pytest.raises(CheckpointError) as exc:
            b = (
                CheckpointBundle(
                    meta=meta, arrays={}, digest="bad" if bad_digest else _hash_json(meta)
                )
                if isinstance(meta, dict)
                else CheckpointBundle(meta=meta, arrays={}, digest="x")
            )  # type: ignore[arg-type]
            decode_checkpoint(b, prepared)
        assert exc.value.code == code

    # 非 PreparedRun
    good_hdr = {
        "schema": CHECKPOINT_SCHEMA,
        "format_version": CHECKPOINT_VERSION,
        "kind": "session",
        "array_specs": {},
    }
    with pytest.raises(CheckpointError) as exc:
        decode_checkpoint(_bundle(good_hdr), object())
    assert exc.value.code == "incompatible_checkpoint"

    # 匹配 session 头但缺少 run_state / tdm / plan_version 不符
    base_session = {
        "setting_index": 0,
        "setting_name": "s0",
        "prepared_fingerprint": "pfp",
        "setting": {"plan_version": "pv1", "config_version": "cv1", "query_version": "qv1"},
    }
    for extra, code in (
        ({"session": base_session}, "invalid_checkpoint"),
        (
            {
                "session": base_session,
                "run_state": {"plan_version": "wrong", "config_version": "cv1"},
            },
            "incompatible_checkpoint",
        ),
        (
            {
                "session": base_session,
                "run_state": {"plan_version": "pv1", "config_version": "cv1"},
            },
            "invalid_checkpoint",
        ),
    ):
        with pytest.raises(CheckpointError) as exc:
            decode_checkpoint(_bundle({**good_hdr, **extra}), prepared)
        assert exc.value.code == code


def test_advance_engineering_entry_rejections() -> None:
    plan = EngineeringRunPlan(slot_period_s=10e-9)
    st = EngineeringRunState()

    with pytest.raises(CausalityError, match="unit"):
        advance_engineering(plan, st, unit="bad")

    st_cancel = st.copy()
    st_cancel.cancelled = True
    with pytest.raises(CausalityError, match="cancelled"):
        advance_engineering(plan, st_cancel)
