"""P8.8 iter30: 覆盖 experiment_batch.aggregate_machine_results 的直接与非直接模式分支。"""

from __future__ import annotations

import numpy as np
import pytest

from cvsim.lab.experiment_batch import BatchError, aggregate_machine_results


def test_aggregate_machine_results_errors_and_modes() -> None:
    for bad in ("not-a-list", ["bad"], [{"machine_id": ""}]):
        with pytest.raises(BatchError) as exc:
            aggregate_machine_results(bad)  # type: ignore[arg-type]
        assert exc.value.code == "invalid_record"

    # 非直接模式：含 declared_missing、invalid_mean(None)、invalid_covariance(None) 和正常行
    agg = aggregate_machine_results(
        [
            {"machine_id": "m1", "repeat": 0, "missing": True},
            {"machine_id": "m1", "repeat": 1, "mean": None, "covariance": [[1.0]]},
            {"machine_id": "m1", "repeat": 2, "mean": [1.0, 2.0], "covariance": None},
            {
                "machine_id": "m1",
                "repeat": 3,
                "mean": [1.0, 2.0],
                "covariance": [[0.5, 0.0], [0.0, 0.5]],
            },
            {
                "machine_id": "m2",
                "repeat": 0,
                "mean": [3.0, 4.0],
                "covariance": [[0.5, 0.0], [0.0, 0.5]],
            },
        ],
        direct=False,
    )
    assert agg["machine_count"] == 2
    assert agg["missing"] == 3
    assert agg["overall"]["mean"] == pytest.approx([2.0, 3.0])

    with pytest.raises(BatchError) as exc:
        aggregate_machine_results([{"machine_id": "m1", "mean": "bad", "covariance": [[1.0]]}])
    assert exc.value.code == "invalid_record"

    # 直接模式：no_samples、non_finite、维度不匹配、1D 数组自动 reshape
    agg_dir = aggregate_machine_results(
        [
            {"machine_id": "m1", "repeat": 0},
            {"machine_id": "m1", "repeat": 1, "samples": [[1.0, float("nan")]]},
            {"machine_id": "m1", "repeat": 2, "samples": [1.0, 2.0]},
            {"machine_id": "m1", "repeat": 3, "samples": [[3.0, 4.0]]},
        ],
        direct=True,
    )
    assert agg_dir["missing"] == 2
    assert agg_dir["overall"]["mean"] == pytest.approx([2.0, 3.0])

    agg_empty = aggregate_machine_results(
        [{"machine_id": "m1", "repeat": 0, "samples": np.empty((0, 2))}],
        direct=True,
    )
    assert agg_empty["missing"] == 1

    with pytest.raises(BatchError) as exc:
        aggregate_machine_results([{"machine_id": "m1", "samples": object()}], direct=True)
    assert exc.value.code == "invalid_record"

    with pytest.raises(BatchError) as exc:
        aggregate_machine_results(
            [
                {"machine_id": "m1", "samples": [[1.0, 2.0]]},
                {"machine_id": "m1", "samples": [[1.0, 2.0, 3.0]]},
            ],
            direct=True,
        )
    assert exc.value.code == "invalid_record"
