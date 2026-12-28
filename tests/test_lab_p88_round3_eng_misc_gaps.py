"""P8.8 round3: 覆盖 engineering_run._json_safe/_unit_for_chain/预算拒绝、
engineering_local._grid_changed 与 experiment_api 工程双分支 compare 路由。"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cvsim.lab import experiment_api
from cvsim.lab.engineering_local import _grid_changed
from cvsim.lab.engineering_run import _json_safe, _unit_for_chain, prepare_engineering_run
from cvsim.lab.experiment_branch import fork_branch
from cvsim.lab.experiment_session import advance, open_session
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.lab.network_run import NetworkRunError
from cvsim.tdm.engineering import EngineeringError
from cvsim.tdm.errors import BudgetError
from cvsim.tdm.timebase import SampleClock

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"
PERIOD = 40e-9


def _settings(slots: int = 3, budget_bytes: int = 64 * 1024 * 1024) -> dict[str, Any]:
    return {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": slots,
        "history": "bounded",
        "budget_bytes": budget_bytes,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }


def test_engineering_run_helpers_and_budget_rejection() -> None:
    # _json_safe 覆盖 ndarray / complex / numpy 标量
    out = _json_safe(
        {
            "arr": np.array([1.0, 2.0]),
            "c": 1.0 - 0.5j,
            "f": np.float64(2.5),
            "i": np.int64(3),
            "t": (1, 2),
        }
    )
    assert out["arr"] == [1.0, 2.0]
    assert out["c"] == {"re": 1.0, "im": -0.5}
    assert out["f"] == pytest.approx(2.5)
    assert out["i"] == 3
    assert out["t"] == [1, 2]

    # _unit_for_chain 覆盖全部 3 种合法单位与非法单位
    assert _unit_for_chain({"unit": "A"}) == "photocurrent"
    assert _unit_for_chain({"unit": "V"}) == "voltage"
    assert _unit_for_chain({"unit": "normalized_quadrature"}) == "normalized_quadrature"
    with pytest.raises(EngineeringError) as exc:
        _unit_for_chain({"unit": "W"})
    assert exc.value.code == "invalid_unit"

    # 极小预算触发 NetworkRunError；中等偏小预算穿透基础准备后触发 engineering BudgetError
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc.pop("note", None)
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    with pytest.raises(NetworkRunError):
        prepare_engineering_run(doc, _settings(slots=3, budget_bytes=1))

    with pytest.raises(BudgetError) as b_exc:
        prepare_engineering_run(doc, _settings(slots=3, budget_bytes=12000))
    assert getattr(b_exc.value, "details", {}).get("budget_bytes") == 12000


def test_grid_changed_checks_all_clock_fields() -> None:
    base = SampleClock(name="c", period_s=1e-9, origin_s=0.0, drift=0.0, jitter={}, missing=())
    assert _grid_changed(base, base, 0, 2, PERIOD) is False
    for alt in (
        dataclasses.replace(base, period_s=2e-9),
        dataclasses.replace(base, origin_s=1e-10),
        dataclasses.replace(base, drift=1e-6),
        dataclasses.replace(base, jitter={0: 1e-12}),
        dataclasses.replace(base, missing=(1,)),
        dataclasses.replace(base, allow_reversal=True),
    ):
        assert _grid_changed(base, alt, 0, 2, PERIOD) is True


def test_experiment_api_engineering_branch_compare(tmp_path: Path, monkeypatch) -> None:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    doc.pop("note", None)
    doc["engineering"]["windows"] = [{"name": "full", "start_s": 0.0, "stop_s": PERIOD}]
    run = prepare_engineering_run(doc, _settings(slots=2))
    store = ExperimentStore(tmp_path / "cmp-r3.db")
    monkeypatch.setattr(experiment_api, "_store", lambda: store)
    try:
        exp_id = "p88-cmp-r3"
        store.create_experiment(exp_id, run, engineering_run=run)
        session = open_session(run)
        for _ in range(2):
            tr = advance(session)
            session = tr.session
            br = store.get_branch("main", exp_id)
            store.commit(
                {
                    "experiment_id": exp_id,
                    "branch_id": br["branch_id"],
                    "commit_id": br["commit_id"],
                    "version": br["version"],
                },
                tr,
            )
        br = store.get_branch("main", exp_id)
        fork_branch(
            {
                "experiment_id": exp_id,
                "branch_id": br["branch_id"],
                "commit_id": br["commit_id"],
            },
            store=store,
            branch_name="child",
        )

        app = FastAPI()
        app.include_router(experiment_api.router)
        prefix = experiment_api.router.prefix
        with TestClient(app) as client:
            r1 = client.get(
                f"{prefix}/experiments/{exp_id}/branches/main/compare?right_branch=child&channel=hd"
            )
            assert r1.status_code == 200, r1.text
            body1 = r1.json()
            assert body1["left"]["branch"] == "main"
            assert body1["right"]["branch"] == "child"
            assert "rows" in body1
            r2 = client.get(
                f"{prefix}/experiments/{exp_id}/branches/main/compare?right_branch=child"
            )
            assert r2.status_code == 200, r2.text
            assert r2.json()["summary"] == body1["summary"]
    finally:
        store.close()
