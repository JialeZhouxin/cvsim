"""P8.8 iter48: 定点覆盖连续未覆盖黄金代码段（moments.on_discard、
fock_backend m>2 marginal、cross_rep._kernel_bosonic_to_fock 错误路径、
project_io.validate_project_structure、digitizer.sample_gaussian_value、
engineering_local control_delay 其余参数别名）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from cvsim.bosonic import BosonicState
from cvsim.cross_rep import CrossRepresentationError, TruncationPolicy, _kernel_bosonic_to_fock
from cvsim.fock import FockDensity, FockState
from cvsim.gaussian import GaussianState
from cvsim.lab.engineering_local import LocalRefinementError, build_feedback_run_variant
from cvsim.lab.engineering_run import prepare_engineering_run
from cvsim.lab.fock_backend import _fock_mean_photon, _fock_mode_probs
from cvsim.tdm.digitizer import DigitizerError, sample_gaussian_value
from cvsim.tdm.errors import StateError
from cvsim.tdm.moments import on_discard
from cvsim.tdm.project_io import ProjectDesignError, validate_project_structure

P8 = Path(__file__).resolve().parent / "fixtures" / "p8"


def test_moments_on_discard_branches() -> None:
    # 非 unconditional 时直接返回
    on_discard(SimpleNamespace(run_kind="conditional", moment_state=None), 0)  # type: ignore[arg-type]

    win = SimpleNamespace(cross=np.arange(8, dtype=float).reshape(2, 4))
    st = SimpleNamespace(
        run_kind="unconditional",
        moment_state=SimpleNamespace(pending={"w0": win}),
        tdm=SimpleNamespace(nmode=2),
    )
    with pytest.raises(StateError):
        on_discard(st, 2)  # type: ignore[arg-type]
    on_discard(st, 0)  # type: ignore[arg-type]
    # 移除 mode 0 后保留 [1, 3] 列（xxpp 布局）
    assert np.array_equal(win.cross, np.array([[1.0, 3.0], [5.0, 7.0]]))


def test_fock_backend_three_mode_marginal_fallback() -> None:
    # 3 模 |1, 0, 2>：验证纯态与密度矩阵的 m>2 回退路径
    amps = np.zeros((3, 3, 3), dtype=complex)
    amps[1, 0, 2] = 1.0
    st3 = FockState(amps=amps)
    p0 = _fock_mode_probs(st3, 0)
    assert p0 == pytest.approx([0.0, 1.0, 0.0])
    assert _fock_mean_photon(st3, 2) == pytest.approx(2.0)

    rho3 = FockDensity.from_pure(st3)
    p2 = _fock_mode_probs(rho3, 2)
    assert p2 == pytest.approx([0.0, 0.0, 1.0])
    # 注：3 模 FockDensity 调用 _fock_mean_photon(rho3, 0) 会因 observables._dens_joint_pn
    # reshape(N, N) 抛出 ValueError，而 fock_backend.py:56 仅捕获 IndexError（已记录为缺陷 3）。


def test_kernel_bosonic_to_fock_error_mapping() -> None:
    bs3 = BosonicState.from_gaussian(GaussianState.vacuum(3))
    with pytest.raises(CrossRepresentationError) as exc:
        _kernel_bosonic_to_fock(
            bs3,
            cutoff=3,
            policy=TruncationPolicy(),
            direction="bosonic->fock",
            source="bosonic",
            mode_order=(0, 1, 2),
        )
    assert exc.value.code == "unsupported_mode_count"


def test_validate_project_structure_collects_bases() -> None:
    defs, by_key = validate_project_structure(
        {
            "schema": "optical_network_v2",
            "network": {"bases": [{"name": "custom_b"}]},
            "definitions": [
                {
                    "definition_id": "d1",
                    "version": 1,
                    "instances": [
                        {"id": "v1", "kind": "vacuum", "basis": "custom_b", "params": {}}
                    ],
                }
            ],
        }
    )
    assert len(defs) == 1
    assert ("d1", 1) in by_key

    with pytest.raises(ProjectDesignError):
        validate_project_structure({"definitions": ["not-a-map"]})


def test_sample_gaussian_value_reproducibility_and_error() -> None:
    with pytest.raises(DigitizerError):
        sample_gaussian_value(seed=0, repeat=0, source="adc0", index=0, variance=-1.0)
    v1 = sample_gaussian_value(seed=42, repeat=0, source="adc0", index=7, variance=0.25)
    v2 = sample_gaussian_value(seed=42, repeat=0, source="adc0", index=7, variance=0.25)
    v3 = sample_gaussian_value(seed=42, repeat=0, source="adc0", index=8, variance=0.25)
    assert v1 == v2
    assert v1 != v3


def test_build_feedback_run_variant_delay_aliases() -> None:
    doc = json.loads((P8 / "two_branch_v2.json").read_text(encoding="utf-8"))
    run = prepare_engineering_run(
        doc, {"mode": "sample", "acquisition_slots": 4, "warmup_slots": 0}
    )
    prepared = run.prepared

    # delay_s / control_delay_s / value 三种别名 + 负值拒绝
    for key in ("delay_s", "control_delay_s", "value"):
        v, meta = build_feedback_run_variant(
            run, prepared, {"kind": "control_delay", "target": "pm1.theta", key: 3e-9}
        )
        assert meta["variant_kind"] == "control_delay"
        assert v.signal_plan.fingerprint != run.signal_plan.fingerprint

    with pytest.raises(LocalRefinementError) as exc:
        build_feedback_run_variant(
            run, prepared, {"kind": "control_delay", "target": "pm1.theta", "driver_delay_s": -1e-9}
        )
    assert exc.value.code == "invalid_change"
