"""P8.8 iter38: 覆盖 engineering_checkpoint.decode_engineering_session_checkpoint
与 network_jobs.results 的参数校验及拒绝分支。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cvsim.lab.engineering_checkpoint import (
    ENGINEERING_CHECKPOINT_SCHEMA,
    ENGINEERING_CHECKPOINT_VERSION,
    LAB_ENGINEERING_SESSION_KIND,
    decode_engineering_session_checkpoint,
)
from cvsim.lab.network_jobs import MAX_PAGE_SIZE, NetworkJobManager, NetworkRunError
from cvsim.tdm.checkpoint import CheckpointBundle, CheckpointError, _hash_json


def test_decode_engineering_session_checkpoint_rejections() -> None:
    import cvsim.lab.experiment_session  # noqa: F401 - 确保 Session 类已注册

    with pytest.raises(TypeError):
        decode_engineering_session_checkpoint("bad", None)  # type: ignore[arg-type]

    for meta, code in (
        ("bad", "invalid_checkpoint"),
        ({"schema": "wrong"}, "unsupported_checkpoint_schema"),
        (
            {"schema": ENGINEERING_CHECKPOINT_SCHEMA, "format_version": "0"},
            "unsupported_checkpoint_version",
        ),
        (
            {
                "schema": ENGINEERING_CHECKPOINT_SCHEMA,
                "format_version": ENGINEERING_CHECKPOINT_VERSION,
                "kind": "other",
            },
            "invalid_checkpoint",
        ),
    ):
        with pytest.raises(CheckpointError) as exc:
            decode_engineering_session_checkpoint(
                CheckpointBundle(meta=meta, arrays={}, digest="d"), None
            )  # type: ignore[arg-type]
        assert exc.value.code == code

    bad_digest_meta = {
        "schema": ENGINEERING_CHECKPOINT_SCHEMA,
        "format_version": ENGINEERING_CHECKPOINT_VERSION,
        "kind": LAB_ENGINEERING_SESSION_KIND,
        "array_specs": {},
    }
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(
            CheckpointBundle(meta=bad_digest_meta, arrays={}, digest="wrong"), None
        )
    assert exc.value.code == "checkpoint_bad_digest"

    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(
            CheckpointBundle(meta=bad_digest_meta, arrays={}, digest=_hash_json(bad_digest_meta)),
            None,
        )
    assert exc.value.code == "invalid_checkpoint"

    overlap_meta = {
        "schema": ENGINEERING_CHECKPOINT_SCHEMA,
        "format_version": ENGINEERING_CHECKPOINT_VERSION,
        "kind": LAB_ENGINEERING_SESSION_KIND,
        "array_specs": {},
        "session": {"array_specs": {"x": {}}},
        "engineering": {"array_specs": {"x": {}}},
    }
    with pytest.raises(CheckpointError) as exc:
        decode_engineering_session_checkpoint(
            CheckpointBundle(meta=overlap_meta, arrays={"x": b""}, digest=_hash_json(overlap_meta)),
            None,
        )
    assert exc.value.code in {"invalid_checkpoint", "checkpoint_bad_array_digest"}


def test_network_jobs_results_query_validations() -> None:
    mgr = NetworkJobManager()
    fake_prepared = SimpleNamespace(
        mode="sample",
        total_slots=4,
        setting_runs=(SimpleNamespace(name="s0"),),
    )
    fake_job = SimpleNamespace(
        prepared=fake_prepared,
        records=[],
        moments=[],
        retained=[],
        status="completed",
        run_id="r1",
    )
    mgr._jobs["r1"] = fake_job  # type: ignore[assignment]
    mgr._lookup_locked = lambda run_id, _now: fake_job  # type: ignore[method-assign]

    for kwargs in (
        {"channel": "bogus"},
        {"start_slot": -1},
        {"start_slot": True},
        {"end_slot": 0},
        {"end_slot": True},
        {"limit": 0},
        {"limit": MAX_PAGE_SIZE + 1},
        {"setting": "missing"},
        {"cursor": "!!!not-base64!!!"},
        {"channel": "records", "modes": "m0"},
        {"channel": "retained", "modes": " , "},
        {"channel": "retained", "modes": "m0,m0"},
    ):
        with pytest.raises(NetworkRunError) as exc:
            mgr.results("r1", **kwargs)  # type: ignore[arg-type]
        assert exc.value.code == "invalid_result_query"
