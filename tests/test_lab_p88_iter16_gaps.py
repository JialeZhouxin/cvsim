"""P8.8 iter16: 覆盖 experiment_recompute._committed_ideal_samples/_pending_payload/
_control_issue_slot 与 experiment_commands._recompute_context_plan 的分支。"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from cvsim.lab.experiment_commands import CommandService
from cvsim.lab.experiment_recompute import (
    RecomputeError,
    _committed_ideal_samples,
    _control_issue_slot,
    _pending_payload,
)


class _PagedFakeStore:
    def __init__(self, pages: list[dict]) -> None:
        self._pages = pages
        self._idx = 0

    def query_results(self, *args, **kwargs):
        page = self._pages[min(self._idx, len(self._pages) - 1)]
        self._idx += 1
        return page


def test_committed_ideal_samples_all_branches() -> None:
    run = SimpleNamespace(channels={"ch0": object()})

    # 正常两页 + 过滤掉不同 setting / op / repeat / 越界 slot / 未知通道
    store = _PagedFakeStore(
        [
            {
                "rows": [
                    {
                        "setting": "other",
                        "payload": {"op": "homodyne", "instance": "ch0", "slot": 0, "value": 9.0},
                    },
                    {
                        "setting": "s0",
                        "payload": {"op": "other", "instance": "ch0", "slot": 0, "value": 9.0},
                    },
                    {
                        "setting": "s0",
                        "payload": {
                            "op": "homodyne",
                            "repeat": 1,
                            "instance": "ch0",
                            "slot": 0,
                            "value": 9.0,
                        },
                    },
                    {
                        "setting": "s0",
                        "payload": {
                            "op": "homodyne",
                            "repeat": 0,
                            "instance": "unk",
                            "slot": 0,
                            "value": 9.0,
                        },
                    },
                    {
                        "setting": "s0",
                        "payload": {
                            "op": "homodyne",
                            "repeat": 0,
                            "instance": "ch0",
                            "slot": 5,
                            "value": 9.0,
                        },
                    },
                    {
                        "setting": "s0",
                        "payload": {
                            "op": "homodyne",
                            "repeat": 0,
                            "instance": "ch0",
                            "slot": 0,
                            "value": 1.25,
                        },
                    },
                ],
                "has_more": True,
                "next_cursor": "c1",
            },
            {
                "rows": [
                    {
                        "setting": "s0",
                        "payload": {"op": "homodyne", "instance": "ch0", "slot": 1, "value": 2.5},
                    },
                ],
                "has_more": False,
                "next_cursor": None,
            },
        ]
    )
    samples, pages = _committed_ideal_samples(
        store,  # type: ignore[arg-type]
        run,  # type: ignore[arg-type]
        experiment_id="e1",
        branch_id="b1",
        commit_id="c1",
        setting="s0",
        repeat=0,
        up_to_slot=2,
    )
    assert pages == 2
    assert samples == {0: {"ch0": 1.25}, 1: {"ch0": 2.5}}

    # 冲突/非有限/非数值/非法 repeat 汇总后抛 frozen_input_conflict
    conflict_store = _PagedFakeStore(
        [
            {
                "rows": [
                    {
                        "setting": "s0",
                        "payload": {
                            "op": "homodyne",
                            "repeat": True,
                            "instance": "ch0",
                            "slot": 0,
                            "value": 1.0,
                        },
                    },
                    {
                        "setting": "s0",
                        "payload": {"op": "homodyne", "instance": "ch0", "slot": 0, "value": "bad"},
                    },
                    {
                        "setting": "s0",
                        "payload": {
                            "op": "homodyne",
                            "instance": "ch0",
                            "slot": 0,
                            "value": float("nan"),
                        },
                    },
                    {
                        "setting": "s0",
                        "payload": {"op": "homodyne", "instance": "ch0", "slot": 0, "value": 1.0},
                    },
                    {
                        "setting": "s0",
                        "payload": {"op": "homodyne", "instance": "ch0", "slot": 0, "value": 2.0},
                    },
                ],
                "has_more": False,
                "next_cursor": None,
            }
        ]
    )
    with pytest.raises(RecomputeError) as exc:
        _committed_ideal_samples(
            conflict_store,  # type: ignore[arg-type]
            run,  # type: ignore[arg-type]
            experiment_id="e1",
            branch_id="b1",
            commit_id="c1",
            setting="s0",
            repeat=0,
            up_to_slot=2,
        )
    assert exc.value.code == "frozen_input_conflict"
    assert exc.value.details["count"] == 4

    # 超过 500 页截断
    infinite_store = _PagedFakeStore([{"rows": [], "has_more": True, "next_cursor": "loop"}])
    with pytest.raises(RecomputeError) as exc:
        _committed_ideal_samples(
            infinite_store,  # type: ignore[arg-type]
            run,  # type: ignore[arg-type]
            experiment_id="e1",
            branch_id="b1",
            commit_id="c1",
            setting="s0",
            repeat=0,
            up_to_slot=2,
        )
    assert exc.value.code == "frozen_input_truncated"


@dataclass
class _DcItem:
    a: int


class _ToDictItem:
    def to_dict(self) -> dict:
        return {"b": 2}


class _PlainItem:
    def __init__(self) -> None:
        self.c = 3


def test_pending_payload_and_control_issue_slot() -> None:
    out = _pending_payload([_DcItem(a=1), {"m": 4}, _ToDictItem(), _PlainItem()])
    assert out == [{"a": 1}, {"m": 4}, {"b": 2}, {"c": 3}]

    assert _control_issue_slot({"issuance_slot": 3}, 10e-9) == 3
    assert _control_issue_slot({"issuance_slot": 2.0}, 10e-9) == 2
    assert _control_issue_slot({"issuance_slot": True, "available_s": 25e-9}, 10e-9) == 3
    assert _control_issue_slot({"available_s": float("nan")}, 10e-9) is None
    assert _control_issue_slot({}, 10e-9) is None


def test_recompute_context_plan_branches() -> None:
    view_with_plan = CommandService._recompute_context_plan(
        {"plan": {"category": "readout"}, "execution": "local", "preview_kind": "readout_only"}
    )
    assert view_with_plan.category == "readout"
    assert view_with_plan.execution == "local"

    view_fb = CommandService._recompute_context_plan(
        {"category": "window", "execution": "feedback_resim"}
    )
    assert view_fb.preview_kind == "feedback_resim"
    assert view_fb.requires_new_experiment is True

    view_explicit = CommandService._recompute_context_plan(
        {"category": "parameter", "execution": "local", "requires_new_experiment": False}
    )
    assert view_explicit.requires_new_experiment is False
