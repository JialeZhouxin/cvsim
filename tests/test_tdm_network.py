"""T1: port networks, validation and causal dependency checks (V02a)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from tdm_helpers import six_path_network, two_path_loop, wire

from cvsim.tdm.compiler import check_causality, compile_network
from cvsim.tdm.errors import (
    CausalCycleError,
    NetworkError,
    UnsupportedDeviceError,
)
from cvsim.tdm.network import (
    DEFAULT_BASIS,
    BasisSpec,
    Connection,
    Instance,
    Network,
    PortSpec,
    beamsplitter,
    coherent_source,
    delay,
    discard,
    filter_instance,
    homodyne,
    keep,
    phase_shifter,
    vacuum_source,
    validate_network,
)

REPO = Path(__file__).resolve().parents[1]


def test_two_path_loop_compiles_and_maps_ports() -> None:
    plan = compile_network(two_path_loop(3))

    assert plan.sources == ("src",)
    assert plan.delays == {"dly": 3}
    assert plan.order == ("src", "bs", "hd", "dly")
    assert check_causality(two_path_loop(3)) == plan.order

    # Port-order routing is explicit in the plan, not inferred from source names.
    bs_event = plan.event("bs")
    assert [(p.port, p.source_instance, p.source_port) for p in bs_event.inputs] == [
        ("in0", "src", "out"),
        ("in1", "dly", "out"),
    ]
    assert bs_event.inputs[1].delayed is True
    assert bs_event.outputs == ("out0", "out1")
    assert plan.event("dly").inputs[0].source_instance == "bs"


def test_six_path_plan_is_independent_of_declaration_order() -> None:
    net = six_path_network()
    shuffled = Network(
        instances=tuple(reversed(net.instances)),
        connections=tuple(reversed(net.connections)),
        name=net.name,
    )

    plan = compile_network(net)
    plan_shuffled = compile_network(shuffled)

    assert plan.order == plan_shuffled.order
    assert plan.version == plan_shuffled.version
    assert len(plan.events) == len(net.instances)
    assert plan.order.index("bs01") < plan.order.index("mix")
    assert plan.order.index("bs23") < plan.order.index("mix")
    assert plan.order.index("bs45") < plan.order.index("ph") < plan.order.index("keep_b")
    assert plan.order.index("bs45") < plan.order.index("dly")

    # The cross-pair mixer keeps both explicit input sources.
    mix_inputs = {p.port: (p.source_instance, p.source_port) for p in plan.event("mix").inputs}
    assert mix_inputs == {
        "in0": ("bs01", "out0"),
        "in1": ("bs23", "out0"),
    }


# --- structural validation -------------------------------------------------


def test_rejects_duplicate_instance_ids() -> None:
    net = Network(
        instances=(vacuum_source("dup"), vacuum_source("dup")),
        connections=(),
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert "duplicate" in str(exc.value).lower()
    assert "dup" in str(exc.value)


def test_rejects_missing_optical_input() -> None:
    net = two_path_loop(1)
    without_return = tuple(c for c in net.connections if c.target != ("bs", "in1"))
    broken = Network(instances=net.instances, connections=without_return)
    with pytest.raises(NetworkError) as exc:
        validate_network(broken)
    assert exc.value.reason == "missing_input"
    assert exc.value.instance == "bs"
    assert exc.value.port == "in1"


def test_rejects_unconnected_optical_output() -> None:
    net = Network(instances=(vacuum_source("s"),), connections=())
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "unconnected_output"
    assert exc.value.instance == "s"
    assert exc.value.port == "out"


def test_rejects_duplicate_drive_of_one_input() -> None:
    s1, s2, s3 = (coherent_source(f"s{i}", 0.1 * i) for i in (1, 2, 3))
    net = Network(
        instances=(
            s1,
            s2,
            s3,
            beamsplitter("bs", 0.2),
            homodyne("hd"),
            keep("kp"),
        ),
        connections=(
            wire(("s1", "out"), ("bs", "in0")),
            wire(("s2", "out"), ("bs", "in0")),
            wire(("s3", "out"), ("bs", "in1")),
            wire(("bs", "out0"), ("hd", "in")),
            wire(("bs", "out1"), ("kp", "in")),
        ),
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "duplicate_drive"
    assert exc.value.instance == "bs"
    assert exc.value.port == "in0"


def test_rejects_implicit_optical_fanout() -> None:
    s = coherent_source("s", 0.3)
    v1, v2 = vacuum_source("v1"), vacuum_source("v2")
    net = Network(
        instances=(
            s,
            v1,
            v2,
            beamsplitter("bs1", 0.2),
            beamsplitter("bs2", 0.4),
            homodyne("hd1"),
            homodyne("hd2"),
            discard("d1"),
            discard("d2"),
        ),
        connections=(
            wire(("s", "out"), ("bs1", "in0")),
            wire(("s", "out"), ("bs2", "in0")),
            wire(("v1", "out"), ("bs1", "in1")),
            wire(("v2", "out"), ("bs2", "in1")),
            wire(("bs1", "out0"), ("hd1", "in")),
            wire(("bs1", "out1"), ("d1", "in")),
            wire(("bs2", "out0"), ("hd2", "in")),
            wire(("bs2", "out1"), ("d2", "in")),
        ),
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "optical_fanout"
    assert exc.value.instance == "s"
    assert exc.value.port == "out"


def test_rejects_signal_type_mismatch() -> None:
    f = filter_instance("f", 1.0)
    net = Network(
        instances=(vacuum_source("src"), f),
        connections=(wire(("src", "out"), ("f", "x")),),
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(net, executable=False)
    assert exc.value.reason == "signal_type_mismatch"
    assert "f" in str(exc.value) and "x" in str(exc.value)

    net2 = Network(
        instances=(
            vacuum_source("src"),
            homodyne("hd"),
            phase_shifter("ph", 0.1),
            keep("kp"),
        ),
        connections=(
            wire(("src", "out"), ("hd", "in")),
            wire(("hd", "out"), ("ph", "in")),
            wire(("ph", "out"), ("kp", "in")),
        ),
    )
    with pytest.raises(NetworkError) as exc2:
        validate_network(net2)
    assert exc2.value.reason == "signal_type_mismatch"


def test_rejects_basis_mismatch_between_ports() -> None:
    bases = (BasisSpec("a"), BasisSpec("b"))
    net = Network(
        instances=(
            vacuum_source("s1", basis="a"),
            vacuum_source("s2", basis="b"),
            beamsplitter("bs", 0.2, basis="b"),
            homodyne("hd", basis="b"),
            keep("kp", basis="b"),
        ),
        connections=(
            wire(("s1", "out"), ("bs", "in0")),
            wire(("s2", "out"), ("bs", "in1")),
            wire(("bs", "out0"), ("hd", "in")),
            wire(("bs", "out1"), ("kp", "in")),
        ),
        bases=bases,
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "basis_mismatch"
    assert "a" in str(exc.value) and "b" in str(exc.value)


@pytest.mark.parametrize("d", [0, -1, 1.5, True])
def test_delay_must_be_positive_integer(d: object) -> None:
    net = Network(instances=(delay("dly", d),), connections=())  # type: ignore[arg-type]
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == "invalid_delay"
    assert exc.value.instance == "dly"


@pytest.mark.parametrize(
    "basis,reason",
    [
        (
            BasisSpec(name="bad", windows=((0, 1), (0, 1))),
            "duplicate_window",
        ),
        (
            BasisSpec(name="bad", windows=((0, 2), (1, 3))),
            "overlapping_windows",
        ),
        (
            BasisSpec(name="bad", orthogonal=False),
            "non_orthogonal_basis",
        ),
        (
            BasisSpec(name="bad", kind="overlapping"),
            "unsupported_basis_kind",
        ),
    ],
)
def test_rejects_non_orthogonal_or_overlapping_basis(
    basis: BasisSpec, reason: str
) -> None:
    net = Network(instances=(), connections=(), bases=(basis,))
    with pytest.raises(NetworkError) as exc:
        validate_network(net)
    assert exc.value.reason == reason
    assert "bad" in str(exc.value)


@pytest.mark.parametrize("kind", ["thermal", "phase_noise", "amplifier"])
def test_rejects_unsupported_noise_or_environment_device(kind: str) -> None:
    bad = Instance(
        id=f"bad_{kind}",
        kind=kind,
        ports=(PortSpec("out", "out", "optical", basis=DEFAULT_BASIS),),
        params={"nbar": 0.2},
    )
    with pytest.raises(UnsupportedDeviceError) as exc:
        validate_network(Network(instances=(bad,), connections=()))
    assert exc.value.instance == bad.id
    assert kind in str(exc.value)


def test_rejects_nonzero_thermal_environment_in_loss() -> None:
    bad_loss = Instance(
        id="loss",
        kind="loss",
        ports=(
            PortSpec("in", "in", "optical", basis=DEFAULT_BASIS),
            PortSpec("out", "out", "optical", basis=DEFAULT_BASIS),
        ),
        params={"T": 0.9, "nbar": 0.1},
    )
    with pytest.raises(NetworkError) as exc:
        validate_network(Network(instances=(bad_loss,), connections=()))
    assert exc.value.reason == "unsupported_parameter"
    assert exc.value.instance == "loss"


# --- causality -------------------------------------------------------------


def test_direct_filter_loop_is_rejected_with_cycle_path() -> None:
    f = filter_instance("f", 1.0)
    net = Network(
        instances=(f,),
        connections=(Connection(("f", "y"), ("f", "x")),),
    )
    with pytest.raises(CausalCycleError) as exc:
        check_causality(net)
    text = str(exc.value)
    assert "cycle" in text.lower()
    assert "f" in text
    with pytest.raises(CausalCycleError):
        compile_network(net)


def test_pure_history_filter_passes_dependency_check_but_is_not_executable() -> None:
    f = filter_instance("f", 0.0, a1=0.5)
    net = Network(
        instances=(f,),
        connections=(Connection(("f", "y"), ("f", "x")),),
    )
    assert check_causality(net) == ("f",)
    with pytest.raises(UnsupportedDeviceError) as exc:
        compile_network(net)
    assert exc.value.instance == "f"
    assert "filter" in str(exc.value)


def test_delayed_feedback_loop_is_not_an_instantaneous_cycle() -> None:
    plan = compile_network(two_path_loop(1))
    assert plan.order == ("src", "bs", "hd", "dly")
    # The strict delay breaks the loop; no source is dropped by the check.
    assert set(plan.order) == {i.id for i in plan.network.instances}


# --- module boundary -------------------------------------------------------


def test_tdm_imports_only_gaussian_and_shared_modules() -> None:
    tdm_dir = REPO / "cvsim" / "tdm"
    files = sorted(tdm_dir.glob("*.py"))
    assert files, "cvsim/tdm is missing"
    allowed_roots = {
        "cvsim.tdm",
        "cvsim.gaussian",
        "cvsim.conventions",
        "cvsim.symplectic",
        "cvsim.circuit_common",
    }
    forbidden = {"cvsim.lab", "cvsim.fock", "cvsim.bosonic", "tests"}

    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imports.append(node.module)
        for name in imports:
            if name.startswith("cvsim.") or name == "cvsim":
                assert any(
                    name == root or name.startswith(root + ".") for root in allowed_roots
                ), f"{path} imports {name} outside the TDM allowlist"
            for bad in forbidden:
                assert not (name == bad or name.startswith(bad + ".")), (
                    f"{path} imports forbidden module {name}"
                )
