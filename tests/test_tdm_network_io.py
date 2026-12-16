"""P3A A1 — 器件目录与 optical_network_v1 无损文件层。"""

from __future__ import annotations

import copy
import json

import pytest

from cvsim.tdm.catalog import device_catalog
from cvsim.tdm.compiler import compile_network
from cvsim.tdm.errors import CausalCycleError, NetworkError
from cvsim.tdm.network import (
    SUPPORTED_DEVICE_KINDS,
    ReadoutRef,
    beamsplitter,
    coherent_source,
    delay,
    discard,
    displacement,
    heterodyne,
    homodyne,
    keep,
    loss,
    network_fingerprint,
    phase_shifter,
    squeezed_source,
    vacuum_source,
)
from cvsim.tdm.network_io import (
    SCHEMA,
    NetworkDesign,
    NetworkDesignError,
    build_network,
    dump_design,
    parse_design,
)

THETA = -0.7853981633974483
READOUT = {
    "$readout": {
        "instance": "hd_x",
        "port": "out",
        "gain": -0.5,
        "offset": 0.125,
        "visible_after": 1,
        "control_delay": 0,
        "initial": 0.0,
    }
}


def _inst(raw: dict, instance_id: str) -> dict:
    return next(i for i in raw["network"]["instances"] if i["id"] == instance_id)


def _raw_design() -> dict:
    """覆盖全部 12 种器件的多分支设计（布局与展示名独立于物理）。"""

    def inst(i, kind, **params):
        return {
            "id": i,
            "kind": kind,
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": params,
        }

    def conn(cid, src, sport, dst, dport):
        return {"id": cid, "source": [src, sport], "target": [dst, dport]}

    # 索引固定：0 v, 1 v2, 2 c, 3 q, 4 bs, 5 ph, 6 dp, 7 lo, 8 dl,
    # 9 hd_x, 10 he, 11 kp, 12 dc。
    instances = [
        inst("v", "vacuum"),
        inst("v2", "vacuum"),
        inst("c", "coherent", alpha=[0.3, -0.4]),
        inst("q", "squeezed", r=-0.5, phi=0.2),
        inst("bs", "beamsplitter", theta=THETA, phi=0.35),
        inst("ph", "phase", theta=READOUT),
        inst("dp", "displace", alpha=[0.25, -0.5]),
        inst("lo", "loss", T=0.8),
        inst("dl", "delay", d=3),
        inst("hd_x", "homodyne", phi=1.2),
        inst("he", "heterodyne"),
        inst("kp", "keep"),
        inst("dc", "discard"),
    ]
    connections = [
        conn("w01", "v", "out", "bs", "in0"),
        conn("w02", "c", "out", "bs", "in1"),
        conn("w03", "bs", "out0", "ph", "in"),
        conn("w04", "ph", "out", "hd_x", "in"),
        conn("w05", "bs", "out1", "dl", "in"),
        conn("w06", "dl", "out", "he", "in"),
        conn("w07", "q", "out", "dp", "in"),
        conn("w08", "dp", "out", "lo", "in"),
        conn("w09", "lo", "out", "dc", "in"),
        conn("w10", "v2", "out", "kp", "in"),
    ]
    return {
        "schema": SCHEMA,
        "design_id": "all-kinds-1",
        "revision": 3,
        "library_version": "1",
        "network": {
            "clock_period_s": 40e-9,
            "bases": [
                {
                    "name": "discrete_orthogonal",
                    "kind": "discrete",
                    "orthogonal": True,
                    "windows": [[0, 1]],
                    "period_s": None,
                }
            ],
            "instances": instances,
            "connections": connections,
            "external_ports": [],
        },
        "layout": {
            "title": "全器件往返",
            "nodes": {
                "bs": {"name": "分束器一号", "x": 120.5, "y": 80},
                "hd_x": {"name": "零差 X", "x": 640, "y": 20},
            },
            "view": {"x": -40.0, "y": 12.5, "zoom": 0.9},
            "wires": {"w05": {"points": [[200, 100], [260, 170]]}},
        },
        "observations": {
            "targets": [
                {
                    "name": "x_out",
                    "unit": "raw",
                    "terms": [
                        {"instance": "hd_x", "port": "out", "offset": 0, "weight": 1.0}
                    ],
                }
            ],
            "start_slot": 4,
            "xingqi": None,
        },
        "run_defaults": {
            "mode": "theory",
            "warmup_slots": 4,
            "acquisition_slots": 8,
            "history": "bounded",
            "budget_bytes": 1048576,
            "seed": 7,
            "repeat": 2,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": ["x", "p"],
        },
    }


def test_catalog_covers_supported_devices_and_ports() -> None:
    catalog = device_catalog()
    devices = catalog["devices"]
    assert set(devices) == set(SUPPORTED_DEVICE_KINDS)
    assert "filter" not in devices
    assert catalog["schema"] == SCHEMA
    factories = {
        "vacuum": lambda i: vacuum_source(i),
        "coherent": lambda i: coherent_source(i, 0.1 + 0.2j),
        "squeezed": lambda i: squeezed_source(i, 0.3, 0.4),
        "beamsplitter": lambda i: beamsplitter(i, THETA, 0.2),
        "phase": lambda i: phase_shifter(i, 0.3),
        "displace": lambda i: displacement(i, 0.1 - 0.2j),
        "loss": lambda i: loss(i, 0.9),
        "delay": lambda i: delay(i, 2),
        "homodyne": lambda i: homodyne(i, 0.5),
        "heterodyne": lambda i: heterodyne(i),
        "keep": lambda i: keep(i),
        "discard": lambda i: discard(i),
    }
    for kind, entry in devices.items():
        assert entry["version"] == 1
        assert entry["runnable"] is True
        assert entry["direction"] in {"source", "forward", "sink"}
        ref = factories[kind]("probe")
        expected = [(p.name, p.direction, p.signal) for p in ref.ports]
        got = [(p["name"], p["direction"], p["signal"]) for p in entry["ports"]]
        assert got == expected, kind
        for port in entry["ports"]:
            assert port["signal"] in {"optical", "classical"}
            if port["signal"] == "optical":
                assert port["basis_required"] is True
            else:
                assert port["basis_required"] is False
        for meta in entry["params"].values():
            assert meta["type"] in {"real", "integer", "complex"}
            assert meta["unit"] in {"rad", "slots", "transmissivity", "dimensionless"}
            assert "domain" in meta and "bindable" in meta
            assert meta["modes"] and set(meta["modes"]) <= {"theory", "sample"}
    assert devices["phase"]["params"]["theta"]["bindable"] is True
    assert devices["displace"]["params"]["alpha"]["bindable"] is True
    assert devices["coherent"]["params"]["alpha"]["bindable"] is False
    assert devices["delay"]["params"]["d"]["type"] == "integer"
    assert devices["homodyne"]["params"]["phi"]["modes"] == ["theory", "sample"]


def test_roundtrip_all_supported_kinds() -> None:
    raw = _raw_design()
    design = parse_design(raw)
    assert isinstance(design, NetworkDesign)
    dumped = dump_design(design)
    assert dumped["schema"] == SCHEMA
    assert dumped["design_id"] == "all-kinds-1"
    assert dumped["revision"] == 3
    assert dumped["library_version"] == "1"
    again = parse_design(dumped)
    assert dump_design(again) == dumped
    nodes = {i["id"]: i for i in dumped["network"]["instances"]}
    assert nodes["c"]["params"]["alpha"] == [0.3, -0.4]
    assert nodes["dp"]["params"]["alpha"] == [0.25, -0.5]
    assert nodes["bs"]["params"]["theta"] == THETA
    assert nodes["ph"]["params"]["theta"] == READOUT
    assert dumped["layout"]["nodes"]["bs"]["name"] == "分束器一号"
    assert dumped["layout"]["wires"]["w05"]["points"] == [[200, 100], [260, 170]]
    assert dumped["observations"]["xingqi"] is None
    assert dumped["run_defaults"]["quadratures"] == ["x", "p"]
    net = build_network(design)
    assert net.name == ""
    by_id = {i.id: i for i in net.instances}
    assert by_id["c"].params["alpha"] == complex(0.3, -0.4)
    assert by_id["dp"].params["alpha"] == complex(0.25, -0.5)
    ref = by_id["ph"].params["theta"]
    assert isinstance(ref, ReadoutRef)
    assert ref.instance == "hd_x" and ref.port == "out"
    assert ref.gain == -0.5 and ref.offset == 0.125
    assert ref.visible_after == 1 and ref.control_delay == 0 and ref.initial == 0.0
    assert {(c.source, c.target) for c in net.connections} == {
        (tuple(c["source"]), tuple(c["target"]))
        for c in dumped["network"]["connections"]
    }
    plan = compile_network(net)
    manual = type(net)(
        instances=(
            vacuum_source("v"),
            vacuum_source("v2"),
            coherent_source("c", 0.3 - 0.4j),
            squeezed_source("q", -0.5, 0.2),
            beamsplitter("bs", THETA, 0.35),
            phase_shifter("ph", ref),
            displacement("dp", 0.25 - 0.5j),
            loss("lo", 0.8),
            delay("dl", 3),
            homodyne("hd_x", 1.2),
            heterodyne("he"),
            keep("kp"),
            discard("dc"),
        ),
        connections=tuple(net.connections),
        name="",
    )
    # 与手写核心网络指纹逐字一致；数组重排也不改变指纹。
    assert network_fingerprint(manual) == plan.version
    json.dumps(dumped, ensure_ascii=False, allow_nan=False)


def test_draft_is_saveable_but_not_executable() -> None:
    raw = _raw_design()
    raw["network"]["connections"] = [
        c for c in raw["network"]["connections"] if c["id"] != "w04"
    ]
    design = parse_design(raw)
    dumped = dump_design(design)
    assert len(dumped["network"]["connections"]) == 9
    again = parse_design(dumped)
    net = build_network(again)
    with pytest.raises(NetworkError) as exc:
        compile_network(net)
    assert exc.value.reason == "missing_input"
    assert exc.value.instance == "hd_x" and exc.value.port == "in"

    raw2 = _raw_design()
    raw2["network"]["instances"].append(
        {
            "id": "v_extra",
            "kind": "vacuum",
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": {},
        }
    )
    with pytest.raises(NetworkError) as exc2:
        compile_network(build_network(parse_design(raw2)))
    assert exc2.value.reason == "unconnected_output"
    assert exc2.value.instance == "v_extra" and exc2.value.port == "out"


def test_layout_does_not_change_plan() -> None:
    raw_a = _raw_design()
    raw_b = copy.deepcopy(raw_a)
    raw_b["design_id"] = "other-design"
    raw_b["revision"] = 99
    raw_b["layout"] = {
        "title": "另一张图",
        "nodes": {
            "bs": {"name": "换了名字", "x": 999.5, "y": -400},
            "hd_x": {"name": "HD 改名", "x": -20, "y": 700},
        },
        "view": {"x": 10, "y": 20, "zoom": 2.5},
        "wires": {},
    }
    raw_b["network"]["instances"] = list(reversed(raw_b["network"]["instances"]))
    raw_b["network"]["connections"] = list(reversed(raw_b["network"]["connections"]))
    plan_a = compile_network(build_network(parse_design(raw_a)))
    plan_b = compile_network(build_network(parse_design(raw_b)))
    assert plan_a.version == plan_b.version
    assert plan_a.order == plan_b.order
    dumped_b = dump_design(parse_design(raw_b))
    assert dumped_b["layout"]["nodes"]["bs"]["name"] == "换了名字"
    assert dumped_b["design_id"] == "other-design"
    raw_c = _raw_design()
    _inst(raw_c, "bs")["params"]["theta"] = THETA + 0.1
    plan_c = compile_network(build_network(parse_design(raw_c)))
    assert plan_c.version != plan_a.version


@pytest.mark.parametrize(
    ("mutate", "code", "path_part"),
    [
        (lambda d: d.update(schema="circuit_v1"), "unsupported_schema", "schema"),
        (lambda d: d.pop("schema"), "invalid_schema", "schema"),
        (lambda d: d.update(library_version="2"), "unsupported_library_version", "library_version"),
        (
            lambda d: _inst(d, "v").update(version=2),
            "unsupported_instance_version",
            "network.instances[0].version",
        ),
        (
            lambda d: d["network"]["instances"].append(copy.deepcopy(_inst(d, "v"))),
            "duplicate_instance_id",
            "network.instances[13].id",
        ),
        (
            lambda d: _inst(d, "v").update(ports=[]),
            "unsupported_field",
            "network.instances[0].ports",
        ),
        (
            lambda d: _inst(d, "v").update(extra=True),
            "unsupported_field",
            "network.instances[0].extra",
        ),
        (
            lambda d: _inst(d, "bs")["params"].update(alpha=[0.1, 0.2]),
            "unsupported_parameter",
            "network.instances[4].params.alpha",
        ),
        (
            lambda d: _inst(d, "c")["params"].update(alpha=[True, 0.0]),
            "invalid_parameter_type",
            "network.instances[2].params.alpha[0]",
        ),
        (
            lambda d: _inst(d, "c")["params"].update(alpha=[float("nan"), 0.0]),
            "invalid_parameter_value",
            "network.instances[2].params.alpha[0]",
        ),
        (
            lambda d: _inst(d, "dl")["params"].update(d=1.5),
            "invalid_parameter_value",
            "network.instances[8].params.d",
        ),
        (
            lambda d: _inst(d, "dl")["params"].update(d=True),
            "invalid_parameter_type",
            "network.instances[8].params.d",
        ),
        (
            lambda d: _inst(d, "lo")["params"].update(T=1.2),
            "invalid_parameter_value",
            "network.instances[7].params.T",
        ),
        (
            lambda d: d["network"].update(external_ports=[{"name": "out"}]),
            "unsupported_external_ports",
            "network.external_ports",
        ),
        (
            lambda d: d["network"]["connections"].append(
                {"id": "w04", "source": ["v", "out"], "target": ["kp", "in"]}
            ),
            "duplicate_connection_id",
            "network.connections[10].id",
        ),
        (
            lambda d: d["network"]["connections"].append(
                {"id": "wz", "source": ["v", "out"], "target": ["no_such", "in"]}
            ),
            "unknown_connection_endpoint",
            "network.connections[10].target[0]",
        ),
        (
            lambda d: d["network"]["connections"][0].update(extra=1),
            "unsupported_field",
            "network.connections[0].extra",
        ),
        (
            lambda d: d["layout"]["nodes"].update(ghost={"name": "x", "x": 0, "y": 0}),
            "unknown_layout_instance",
            "layout.nodes.ghost",
        ),
        (
            lambda d: d.update(unknown_section={}),
            "unsupported_field",
            "unknown_section",
        ),
    ],
)
def test_corrupt_or_unsupported_file_is_rejected_with_field_path(
    mutate, code: str, path_part: str
) -> None:
    raw = _raw_design()
    mutate(raw)
    with pytest.raises(NetworkDesignError) as exc:
        parse_design(raw)
    assert exc.value.code == code
    assert path_part in exc.value.path, (exc.value.code, exc.value.path)
    diag = exc.value.to_diagnostic()
    assert set(diag) == {
        "code",
        "message",
        "instance",
        "port",
        "connection_id",
        "path",
        "slot_range",
    }
    assert diag["code"] == code and diag["path"] == exc.value.path


def test_old_circuit_format_gets_entry_hint() -> None:
    with pytest.raises(NetworkDesignError) as exc:
        parse_design({"schema": "circuit_v1", "nmode": 1, "ops": []})
    assert exc.value.code == "unsupported_schema"
    assert "电路" in str(exc.value) or "旧" in str(exc.value)


def test_diagnostic_points_to_bound_ports() -> None:
    loop = _minimal_two_path(short_delay=False)
    net = build_network(parse_design(loop))
    with pytest.raises(CausalCycleError) as exc:
        compile_network(net)
    err = exc.value
    assert err.path and err.path[0] == err.path[-1] == "bs"
    assert err.edges == (("bs", "out1", "bs", "in1"),)
    assert err.labels == ("bs.out1 -> bs.in1",)
    assert "bs.out1 -> bs.in1" in str(err)

    ok = _minimal_two_path(short_delay=True)
    assert compile_network(build_network(parse_design(ok))).order

    missing = _raw_design()
    missing["network"]["connections"] = [
        c for c in missing["network"]["connections"] if c["id"] != "w04"
    ]
    with pytest.raises(NetworkError) as e_missing:
        compile_network(build_network(parse_design(missing)))
    assert (e_missing.value.instance, e_missing.value.port, e_missing.value.reason) == (
        "hd_x",
        "in",
        "missing_input",
    )

    dup = _raw_design()
    dup["network"]["connections"].append(
        {"id": "wdu", "source": ["q", "out"], "target": ["hd_x", "in"]}
    )
    with pytest.raises(NetworkError) as e_dup:
        compile_network(build_network(parse_design(dup)))
    assert e_dup.value.reason == "duplicate_drive"
    assert e_dup.value.instance == "hd_x" and e_dup.value.port == "in"

    fan = _raw_design()
    fan["network"]["connections"].append(
        {"id": "wfan", "source": ["bs", "out1"], "target": ["hd_x", "in2"]}
    )
    with pytest.raises(NetworkDesignError) as e_fan:
        parse_design(fan)
    assert e_fan.value.path == "network.connections[10].target[1]"

    fan2 = _raw_design()
    fan2["network"]["instances"].append(
        {"id": "kp2", "kind": "keep", "version": 1, "basis": "discrete_orthogonal", "params": {}}
    )
    fan2["network"]["connections"].append(
        {"id": "wfan2", "source": ["lo", "out"], "target": ["kp2", "in"]}
    )
    with pytest.raises(NetworkError) as e_fan2:
        compile_network(build_network(parse_design(fan2)))
    assert e_fan2.value.reason == "optical_fanout"
    assert e_fan2.value.instance == "lo" and e_fan2.value.port == "out"

    sig = _raw_design()
    sig["network"]["connections"].append(
        {"id": "wsig", "source": ["he", "out"], "target": ["kp", "in"]}
    )
    with pytest.raises(NetworkError) as e_sig:
        compile_network(build_network(parse_design(sig)))
    assert e_sig.value.reason == "signal_type_mismatch"
    assert e_sig.value.instance == "kp" and e_sig.value.port == "in"

    basis = _raw_design()
    basis["network"]["bases"].append(
        {
            "name": "b2",
            "kind": "discrete",
            "orthogonal": True,
            "windows": [[0, 1]],
            "period_s": None,
        }
    )
    _inst(basis, "q")["basis"] = "b2"
    _inst(basis, "dp")["basis"] = "b2"
    with pytest.raises(NetworkError) as e_basis:
        compile_network(build_network(parse_design(basis)))
    assert e_basis.value.reason == "basis_mismatch"
    assert e_basis.value.instance == "lo" and e_basis.value.port == "in"

    future = _raw_design()
    _inst(future, "ph")["params"]["theta"] = {
        "$readout": {
            "instance": "hd_x",
            "port": "out",
            "gain": 1.0,
            "offset": 0.0,
            "visible_after": 2,
            "control_delay": 0,
            "initial": None,
        }
    }
    with pytest.raises(NetworkError) as e_future:
        compile_network(build_network(parse_design(future)))
    assert e_future.value.reason == "missing_readout_initial"
    assert e_future.value.instance == "ph" and e_future.value.port == "theta"


def _minimal_two_path(*, short_delay: bool) -> dict:
    def inst(i, kind, **params):
        return {
            "id": i,
            "kind": kind,
            "version": 1,
            "basis": "discrete_orthogonal",
            "params": params,
        }

    def conn(cid, src, sport, dst, dport):
        return {"id": cid, "source": [src, sport], "target": [dst, dport]}

    instances = [
        inst("src", "coherent", alpha=[0.7, 0.0]),
        inst("bs", "beamsplitter", theta=THETA, phi=0.0),
        inst("hd", "homodyne", phi=0.0),
    ]
    connections = [
        conn("w1", "src", "out", "bs", "in0"),
        conn("w2", "bs", "out0", "hd", "in"),
    ]
    if short_delay:
        instances.append(inst("dly", "delay", d=3))
        connections.extend(
            [
                conn("w3", "bs", "out1", "dly", "in"),
                conn("w4", "dly", "out", "bs", "in1"),
            ]
        )
    else:
        connections.append(conn("w3", "bs", "out1", "bs", "in1"))
    return {
        "schema": SCHEMA,
        "design_id": "loop",
        "revision": 1,
        "library_version": "1",
        "network": {
            "clock_period_s": 40e-9,
            "bases": [
                {
                    "name": "discrete_orthogonal",
                    "kind": "discrete",
                    "orthogonal": True,
                    "windows": [[0, 1]],
                    "period_s": None,
                }
            ],
            "instances": instances,
            "connections": connections,
            "external_ports": [],
        },
        "layout": {
            "title": "",
            "nodes": {},
            "view": {"x": 0, "y": 0, "zoom": 1},
            "wires": {},
        },
        "observations": {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": {
            "mode": "sample",
            "warmup_slots": 0,
            "acquisition_slots": 8,
            "history": "bounded",
            "budget_bytes": None,
            "seed": 0,
            "repeat": 0,
            "gate_impl": "local",
            "check_policy": "slot",
            "quadratures": [],
        },
    }
