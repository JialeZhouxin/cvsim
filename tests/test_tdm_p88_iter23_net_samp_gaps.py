"""P8.8 iter23: 覆盖 network._validate_instance_params/_validate_bases
与 sampling._validate_batch_request 的校验分支。"""

from __future__ import annotations

import pytest

from cvsim.tdm.compiler import compile_network
from cvsim.tdm.errors import NetworkError, RunError
from cvsim.tdm.network import (
    BasisSpec,
    Connection,
    Instance,
    Network,
    PortSpec,
    _validate_bases,
    _validate_instance_params,
)
from cvsim.tdm.runtime import RunConfig
from cvsim.tdm.sampling import _validate_batch_request
from cvsim.tdm.state import EventKey


def test_validate_instance_params_and_bases() -> None:
    # 非 mapping params
    with pytest.raises(NetworkError) as exc:
        _validate_instance_params(Instance("a", "vacuum", (), params="bad"))  # type: ignore[arg-type]
    assert exc.value.reason == "invalid_params"

    # 未知器件直接跳过
    _validate_instance_params(Instance("u", "custom_kind", (), params={"x": 1}))

    for inst, reason in (
        (Instance("a", "vacuum", (), params={"extra": 1}), "unsupported_parameter"),
        (Instance("a", "coherent", (), params={}), "missing_parameter"),
        (Instance("a", "coherent", (), params={"alpha": float("nan")}), "invalid_parameter"),
        (
            Instance("a", "squeezed", (), params={"r": float("inf"), "phi": 0.0}),
            "invalid_parameter",
        ),
        (Instance("a", "loss", (), params={"T": 1.5}), "invalid_parameter"),
        (Instance("a", "delay", (), params={"d": 0}), "invalid_delay"),
    ):
        with pytest.raises(NetworkError) as exc:
            _validate_instance_params(inst)
        assert exc.value.reason == reason

    # _validate_bases
    for bases, clock, reason in (
        ((), 40e-9, "missing_basis"),
        ((BasisSpec("b0"),), 0.0, "invalid_clock_period"),
        ((BasisSpec(""),), 40e-9, "invalid_basis"),
        ((BasisSpec("b0"), BasisSpec("b0")), 40e-9, "duplicate_basis"),
        ((BasisSpec("b0", kind="continuous"),), 40e-9, "unsupported_basis_kind"),
        ((BasisSpec("b0", orthogonal=False),), 40e-9, "non_orthogonal_basis"),
        ((BasisSpec("b0", period_s=-1.0),), 40e-9, "invalid_basis_period"),
        ((BasisSpec("b0", period_s=10e-9),), 40e-9, "basis_clock_mismatch"),
        ((BasisSpec("b0", windows=()),), 40e-9, "invalid_window"),
        ((BasisSpec("b0", windows=((1, 0),)),), 40e-9, "invalid_window"),
        ((BasisSpec("b0", windows=((0, 1), (0, 1))),), 40e-9, "duplicate_window"),
        ((BasisSpec("b0", windows=((0, 2), (1, 3))),), 40e-9, "overlapping_windows"),
        ((BasisSpec("b0", windows=((0, 2),)),), 40e-9, "unsupported_time_window"),
    ):
        net = Network(instances=(), connections=(), bases=bases, clock_period_s=clock)
        with pytest.raises(NetworkError) as exc:
            _validate_bases(net)
        assert exc.value.reason == reason

    ok_map = _validate_bases(
        Network(
            instances=(),
            connections=(),
            bases=(BasisSpec("discrete_orthogonal", period_s=40e-9),),
            clock_period_s=40e-9,
        )
    )
    assert "discrete_orthogonal" in ok_map


def _simple_homodyne_plan():
    net = Network(
        instances=(
            Instance(
                id="s1",
                kind="vacuum",
                ports=(PortSpec("out", "out", "optical", basis="discrete_orthogonal"),),
            ),
            Instance(
                id="h1",
                kind="homodyne",
                ports=(
                    PortSpec("in", "in", "optical", basis="discrete_orthogonal"),
                    PortSpec("out", "out", "classical"),
                ),
                params={"phi": 0.0},
            ),
        ),
        connections=(Connection(("s1", "out"), ("h1", "in")),),
    )
    return compile_network(net)


def test_validate_batch_request_rejections() -> None:
    plan = _simple_homodyne_plan()
    cfg = RunConfig(measurement_mode="sample")

    with pytest.raises(RunError, match="measurement_mode"):
        _validate_batch_request(
            plan,
            RunConfig(measurement_mode="mean"),
            slots=2,
            repeat_ids=[0],
            batch_size=2,
            observed_keys=None,
        )
    with pytest.raises(RunError, match="replay readout"):
        _validate_batch_request(
            plan,
            RunConfig(
                measurement_mode="sample", readouts={EventKey("h1", "out", 0, "homodyne"): 0.0}
            ),
            slots=2,
            repeat_ids=[0],
            batch_size=2,
            observed_keys=None,
        )

    for kwargs in (
        {"slots": 0, "repeat_ids": [0], "batch_size": 1, "observed_keys": None},
        {"slots": 2, "repeat_ids": [0], "batch_size": 0, "observed_keys": None},
        {"slots": 2, "repeat_ids": "01", "batch_size": 1, "observed_keys": None},
        {"slots": 2, "repeat_ids": [], "batch_size": 1, "observed_keys": None},
        {"slots": 2, "repeat_ids": [-1], "batch_size": 1, "observed_keys": None},
        {"slots": 2, "repeat_ids": [0, 0], "batch_size": 1, "observed_keys": None},
        {"slots": 2, "repeat_ids": [0], "batch_size": 1, "observed_keys": ["bad"]},
        {
            "slots": 2,
            "repeat_ids": [0],
            "batch_size": 1,
            "observed_keys": [
                EventKey("h1", "out", 0, "homodyne"),
                EventKey("h1", "out", 0, "homodyne"),
            ],
        },
        {
            "slots": 2,
            "repeat_ids": [0],
            "batch_size": 1,
            "observed_keys": [EventKey("h1", "out", 0, "emit")],
        },
        {
            "slots": 2,
            "repeat_ids": [0],
            "batch_size": 1,
            "observed_keys": [EventKey("missing", "out", 0, "homodyne")],
        },
        {
            "slots": 2,
            "repeat_ids": [0],
            "batch_size": 1,
            "observed_keys": [EventKey("h1", "out", 5, "homodyne")],
        },
    ):
        with pytest.raises(RunError):
            _validate_batch_request(plan, cfg, **kwargs)  # type: ignore[arg-type]

    # 合法返回
    k0 = EventKey("h1", "out", 0, "homodyne")
    ids, obs = _validate_batch_request(
        plan, cfg, slots=2, repeat_ids=[0, 1], batch_size=2, observed_keys=[k0]
    )
    assert ids == (0, 1)
    assert obs == frozenset({k0})

    # heterodyne 被拒绝
    net_het = Network(
        instances=(
            Instance(
                id="s1",
                kind="vacuum",
                ports=(PortSpec("out", "out", "optical", basis="discrete_orthogonal"),),
            ),
            Instance(
                id="hd1",
                kind="heterodyne",
                ports=(
                    PortSpec("in", "in", "optical", basis="discrete_orthogonal"),
                    PortSpec("out", "out", "classical"),
                ),
            ),
        ),
        connections=(Connection(("s1", "out"), ("hd1", "in")),),
    )
    with pytest.raises(RunError, match="heterodyne"):
        _validate_batch_request(
            compile_network(net_het), cfg, slots=2, repeat_ids=[0], batch_size=1, observed_keys=None
        )
