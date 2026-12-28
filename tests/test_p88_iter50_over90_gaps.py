"""P8.8 iter50: 覆盖 visible.mode_conditional、response.frequency_response、
experiment_branch._resolve_store、experiment_api.experiment_list/get、
experiment_commands.submit_command/get_command 与 engineering_local legacy 窗口合并。"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cvsim.lab import experiment_api, experiment_commands
from cvsim.lab.engineering_local import build_feedback_run_variant
from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.experiment_branch import BranchError, _resolve_store
from cvsim.lab.experiment_store import ExperimentStore
from cvsim.tdm.hierarchy import _Expander
from cvsim.tdm.response import ResponsePlan
from cvsim.tdm.visible import VisiblePosteriorError, VisibleState

P7 = Path(__file__).resolve().parent / "fixtures" / "p7"


def test_visible_mode_conditional_and_response_freq() -> None:
    st = VisibleState(
        nmode=1,
        mean=np.array([0.2, -0.3]),
        cov=np.diag([0.6, 0.4]),
        output_ids=(),
        output_available_s=(),
        transform={},
    )
    assert st.mode_conditional(0) == pytest.approx((0.2, -0.3, 0.6, 0.4))
    with pytest.raises(VisiblePosteriorError):
        st.mode_conditional(1)

    # identity / fir / single_pole 频响解析验证
    r_id = ResponsePlan(kind="identity", dt=1e-9, dc_gain=2.0, delay_s=1e-9, unit="V")
    assert r_id.frequency_response(0.0) == pytest.approx(2.0 + 0j)
    # f = 1/(4*dt) => exp(-j pi/2) = -j
    assert r_id.frequency_response(0.25e9) == pytest.approx(-2.0j)

    r_fir = ResponsePlan(kind="fir", dt=1e-9, dc_gain=1.0, fir_coeffs=(0.5, 0.5), unit="V")
    assert r_fir.frequency_response(0.0) == pytest.approx(1.0 + 0j)
    assert abs(r_fir.frequency_response(0.5e9)) < 1e-12  # Nyquist 零点

    r_sp = ResponsePlan(kind="single_pole", dt=1e-9, fc_hz=1e8, dc_gain=1.5, unit="V")
    assert r_sp.frequency_response(0.0) == pytest.approx(1.5 + 0j)
    assert abs(r_sp.frequency_response(1e8)) < 1.5


def test_branch_resolve_store_and_commands_helpers(tmp_path) -> None:
    with pytest.raises(BranchError) as exc:
        _resolve_store("bad")  # type: ignore[arg-type]
    assert exc.value.code == "invalid_store"

    store = ExperimentStore(tmp_path / "cmd50.db")
    try:
        assert _resolve_store(store) is store
        with pytest.raises(experiment_commands.CommandError):
            experiment_commands.get_command("e1", "main", "missing", store=store)

        with pytest.raises(experiment_commands.CommandError):
            experiment_commands.submit_command("missing", "main", {"kind": "step"}, store=store)
    finally:
        store.close()


def test_experiment_api_list_and_get_errors(tmp_path, monkeypatch) -> None:
    store = ExperimentStore(tmp_path / "api50.db")
    monkeypatch.setattr(experiment_api, "_store", lambda: store)
    app = FastAPI()
    app.include_router(experiment_api.router)
    try:
        with TestClient(app) as client:
            prefix = experiment_api.router.prefix
            assert client.get(f"{prefix}/experiments").status_code == 200
            assert client.get(f"{prefix}/experiments").json() == {"experiments": []}
            assert client.get(f"{prefix}/experiments/nonexistent").status_code == 404
    finally:
        store.close()


def test_hierarchy_override_key_paths() -> None:
    fl = object.__new__(_Expander)
    fl.overrides = {"a.b": {"theta": 0.5}, "leaf": {"r": 0.2}, "bad": "not-map"}
    assert fl._override_key(("a", "b"), []) == {"theta": 0.5}
    assert fl._override_key(("x", "leaf"), []) == {"r": 0.2}
    assert fl._override_key(("bad",), []) == {}


def test_engineering_local_legacy_window_merge() -> None:
    doc = json.loads((P7 / "adc_voltage_project.json").read_text(encoding="utf-8"))
    settings = {
        "mode": "sample",
        "warmup_slots": 0,
        "acquisition_slots": 2,
        "history": "bounded",
        "budget_bytes": 64 * 1024 * 1024,
        "seed": 0,
        "repeat": 0,
        "gate_impl": "local",
        "check_policy": "slot",
        "quadratures": ["x"],
    }
    run = prepare_engineering_run(doc["project"], settings, None, None, doc["engineering"])
    v, meta = build_feedback_run_variant(
        run,
        run.prepared,
        {
            "kind": "control_window",
            "windows": [
                {"name": "full", "start_s": 0.0, "stop_s": 20e-9, "integration": "rectangular"},
                {
                    "name": "extra_w",
                    "start_s": 20e-9,
                    "stop_s": 40e-9,
                    "integration": "rectangular",
                },
            ],
        },
    )
    assert meta["variant_kind"] == "control_window"
    names = {w["name"] for w in v.spec.windows}
    assert "extra_w" in names
    assert math.isfinite(float(v.spec.windows[0]["stop_s"]))
