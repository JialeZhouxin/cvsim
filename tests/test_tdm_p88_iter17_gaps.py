"""P8.8 iter17: 覆盖 checkpoint.py 与 grouping.py 的核心校验及异常路径。"""

from __future__ import annotations

import base64
import hashlib
import json

import numpy as np
import pytest

from cvsim.gaussian import GaussianState
from cvsim.tdm.checkpoint import (
    CHECKPOINT_SCHEMA,
    MAX_ARRAYS,
    MAX_META_BYTES,
    MAX_TOTAL_ARRAY_BYTES,
    CheckpointBundle,
    CheckpointError,
    _dec_process,
    _dec_slices,
    _load_arrays,
)
from cvsim.tdm.grouping import GroupedState, GroupingError
from cvsim.tdm.state import EventKey


def test_checkpoint_from_bytes_rejections() -> None:
    with pytest.raises(CheckpointError) as exc:
        CheckpointBundle.from_bytes("not-bytes")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_checkpoint"

    with pytest.raises(CheckpointError) as exc:
        CheckpointBundle.from_bytes(b"{" * (MAX_META_BYTES + MAX_TOTAL_ARRAY_BYTES * 2 + 1))
    assert exc.value.code == "checkpoint_too_large"

    for bad_raw, code in (
        (b"{bad", "invalid_checkpoint"),
        (b"[]", "invalid_checkpoint"),
        (json.dumps({"schema": "other"}).encode(), "unsupported_checkpoint_schema"),
        (json.dumps({"schema": CHECKPOINT_SCHEMA, "arrays": []}).encode(), "invalid_checkpoint"),
        (
            json.dumps(
                {"schema": CHECKPOINT_SCHEMA, "arrays": {"a": 123}, "meta": {}, "digest": "x"}
            ).encode(),
            "invalid_checkpoint",
        ),
        (
            json.dumps(
                {"schema": CHECKPOINT_SCHEMA, "arrays": {"a": "!!!"}, "meta": {}, "digest": "x"}
            ).encode(),
            "invalid_checkpoint",
        ),
        (
            json.dumps(
                {"schema": CHECKPOINT_SCHEMA, "arrays": {}, "meta": [], "digest": "x"}
            ).encode(),
            "invalid_checkpoint",
        ),
    ):
        with pytest.raises(CheckpointError) as exc:
            CheckpointBundle.from_bytes(bad_raw)
        assert exc.value.code == code

    ok_raw = json.dumps(
        {
            "schema": CHECKPOINT_SCHEMA,
            "arrays": {"a": base64.b64encode(b"\x00" * 8).decode("ascii")},
            "meta": {"k": 1},
            "digest": "abc",
        }
    ).encode()
    bundle = CheckpointBundle.from_bytes(ok_raw)
    assert bundle.arrays["a"] == b"\x00" * 8


def test_checkpoint_load_arrays_process_and_slices_rejections() -> None:
    with pytest.raises(CheckpointError) as exc:
        _load_arrays({"array_specs": "bad"}, {})
    assert exc.value.code == "invalid_checkpoint"

    too_many = {f"a{i}": {} for i in range(MAX_ARRAYS + 1)}
    with pytest.raises(CheckpointError) as exc:
        _load_arrays({"array_specs": too_many}, {})
    assert exc.value.code == "checkpoint_too_large"

    with pytest.raises(CheckpointError) as exc:
        _load_arrays({"array_specs": {"a": "bad"}}, {"a": b""})
    assert exc.value.code == "invalid_checkpoint"

    with pytest.raises(CheckpointError) as exc:
        _load_arrays({"array_specs": {"a": {"dtype": "<f4"}}}, {"a": b""})
    assert exc.value.code == "invalid_checkpoint"

    with pytest.raises(CheckpointError) as exc:
        _load_arrays({"array_specs": {"a": {"dtype": "<f8", "shape": [-1]}}}, {"a": b""})
    assert exc.value.code == "invalid_checkpoint"

    with pytest.raises(CheckpointError) as exc:
        _load_arrays(
            {"array_specs": {"a": {"dtype": "<f8", "shape": [1], "nbytes": 16}}},
            {"a": b"\x00" * 8},
        )
    assert exc.value.code == "checkpoint_too_large"

    with pytest.raises(CheckpointError) as exc:
        _load_arrays(
            {"array_specs": {"a": {"dtype": "<f8", "shape": [1], "nbytes": 8}}},
            {"a": b"\x00" * 4},
        )
    assert exc.value.code == "invalid_checkpoint"

    arr_bytes = np.zeros(1, dtype="<f8").tobytes()
    with pytest.raises(CheckpointError) as exc:
        _load_arrays(
            {
                "array_specs": {
                    "a": {"dtype": "<f8", "shape": [1], "nbytes": 8, "sha256": "deadbeef"}
                }
            },
            {"a": arr_bytes},
        )
    assert exc.value.code == "checkpoint_bad_array_digest"

    loaded = _load_arrays(
        {
            "array_specs": {
                "a": {
                    "dtype": "<f8",
                    "shape": [1],
                    "nbytes": 8,
                    "sha256": hashlib.sha256(arr_bytes).hexdigest(),
                }
            }
        },
        {"a": arr_bytes},
    )
    assert loaded["a"].shape == (1,)

    # _dec_process
    assert _dec_process(None) is None
    with pytest.raises(CheckpointError):
        _dec_process("bad")
    with pytest.raises(CheckpointError):
        _dec_process({"spec": {"bad": 1}})

    # _dec_slices
    with pytest.raises(CheckpointError):
        _dec_slices({}, {})
    with pytest.raises(CheckpointError):
        _dec_slices(["bad"], {})
    with pytest.raises(CheckpointError):
        _dec_slices([{"state": "missing"}], {})


def test_grouping_apply_gate_pop_due_and_reduced() -> None:
    gs = GroupedState()
    k0 = EventKey("s1", "out", 0, "emit")
    k1 = EventKey("s1", "out", 1, "emit")
    k2 = EventKey("s1", "out", 2, "emit")
    k3 = EventKey("s1", "out", 3, "emit")
    gs.add_group_with_state([k0], GaussianState.vacuum(1))
    gs.add_group_with_state([k1], GaussianState.vacuum(1))

    with pytest.raises(GroupingError) as exc:
        gs.apply_gate("phase_shift", {"phi": 0.1}, [k0], [k2], gate_impl="bogus")
    assert exc.value.code == "unsupported_gate_impl"
    with pytest.raises(GroupingError):
        gs.apply_gate("phase_shift", {"phi": 0.1}, [k0], [k2, k3])
    with pytest.raises(GroupingError):
        gs.apply_gate("beamsplitter", {"T": 0.5}, [k0, k0], [k2, k3])
    with pytest.raises(GroupingError):
        gs.apply_gate("phase_shift", {"phi": 0.1}, [k0], [k1])

    # force_single_group 触发合并全部组
    gs.force_single_group = True
    outs = gs.apply_gate("phase", {"theta": 0.2}, [k0], [k2], gate_impl="dense")
    assert outs == (k2,)
    assert len(gs.groups) == 1

    # pop_due 边界与报错
    assert gs.pop_due("no_delay", 0) == ()
    gs.move_to_in_flight(k2, "d1", 5)
    assert gs.pop_due("d1", 3) == ()
    with pytest.raises(GroupingError):
        gs.pop_due("d1", 6)

    # reduced 空列表 / 重复 / 非 live
    empty = gs.reduced([])
    assert empty.V.shape == (0, 0)
    with pytest.raises(GroupingError):
        gs.reduced([k2, k2])
    with pytest.raises(GroupingError):
        gs.reduced([k0])  # already consumed
    red = gs.reduced([k2, k1])
    assert red.V.shape == (4, 4)
