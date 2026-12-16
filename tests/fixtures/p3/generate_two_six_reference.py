"""生成 P3 浏览器探针的两路/六路单轮采样参照。

独立拓扑与 tests/tdm_helpers.py 对应；实例 ID 采用新工作台自动生成的
稳定 ID，以便单轮采样使用同一组随机输入逐读数对照。运行：
    PYTHONUTF8=1 uv run --no-sync python tests/fixtures/p3/generate_two_six_reference.py
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from cvsim.lab.network_run import iter_run, prepare_run
from cvsim.tdm.network import (
    Connection,
    Network,
    ReadoutRef,
    beamsplitter,
    coherent_source,
    delay,
    discard,
    homodyne,
    keep,
    phase_shifter,
)


def param_raw(value):
    if isinstance(value, ReadoutRef):
        return {"$readout": {
            "instance": value.instance, "port": value.port, "gain": value.gain,
            "offset": value.offset, "visible_after": value.visible_after,
            "control_delay": value.control_delay, "initial": value.initial,
        }}
    if isinstance(value, complex):
        return [value.real, value.imag]
    return value


def raw_design(network, *, observations=None, run_defaults=None):
    instances = []
    for inst in network.instances:
        instances.append({
            "id": inst.id, "kind": inst.kind, "version": 1,
            "basis": "discrete_orthogonal",
            "params": {k: param_raw(v) for k, v in inst.params.items()},
        })
    connections = [
        {"id": f"w{i}", "source": list(c.source), "target": list(c.target)}
        for i, c in enumerate(network.connections, 1)
    ]
    return {
        "schema": "optical_network_v1", "design_id": "ref", "revision": 0,
        "library_version": "1",
        "network": {
            "clock_period_s": 40e-9,
            "bases": [{"name": "discrete_orthogonal", "kind": "discrete",
                       "orthogonal": True, "windows": [[0, 1]], "period_s": None}],
            "instances": instances, "connections": connections, "external_ports": [],
        },
        "layout": {"title": "", "nodes": {}, "view": {"x": 0, "y": 0, "zoom": 1}, "wires": {}},
        "observations": observations or {"targets": [], "start_slot": None, "xingqi": None},
        "run_defaults": run_defaults or {
            "mode": "sample", "warmup_slots": 0, "acquisition_slots": 8,
            "history": "bounded", "budget_bytes": 64 * 1024 * 1024,
            "seed": 0, "repeat": 0, "gate_impl": "local",
            "check_policy": "slot", "quadratures": ["x"],
        },
    }


def run_ref(design):
    prepared = prepare_run(design, None)
    records = []
    moments = []
    retained = []
    for update in iter_run(prepared):
        for rec in update.records:
            records.append({"setting": update.setting, **rec})
        for moment in update.moment_results:
            moments.append({"setting": update.setting, **moment})
        if update.retained is not None:
            retained.append({
                "setting": update.setting, "slot": update.slot, **update.retained,
            })
    return {"records": records, "moments": moments, "retained": retained}


def two_path_ui():
    network = Network(
        instances=(
            coherent_source("coherent", 0.7),
            beamsplitter("beamsplitter", -math.pi / 4, 0.0),
            homodyne("homodyne", 0.0),
            delay("delay", 3),
        ),
        connections=(
            Connection(("coherent", "out"), ("beamsplitter", "in0")),
            Connection(("beamsplitter", "out0"), ("homodyne", "in")),
            Connection(("beamsplitter", "out1"), ("delay", "in")),
            Connection(("delay", "out"), ("beamsplitter", "in1")),
        ),
        name="two_path_loop",
    )
    return raw_design(network)


def six_path_ui():
    network = Network(
        instances=(
            coherent_source("coherent", 0.31 + 0.11j),
            coherent_source("coherent_2", -0.27 + 0.19j),
            coherent_source("coherent_3", 0.23 - 0.29j),
            coherent_source("coherent_4", 0.41 + 0.07j),
            coherent_source("coherent_5", -0.17 - 0.23j),
            coherent_source("coherent_6", 0.29 - 0.13j),
            beamsplitter("beamsplitter", -math.pi / 4, 0.0),
            beamsplitter("beamsplitter_2", -math.pi / 4, 0.0),
            beamsplitter("beamsplitter_3", -math.pi / 4, 0.0),
            beamsplitter("beamsplitter_4", -math.pi / 4, 0.3),
            delay("delay", 2),
            phase_shifter("phase", 0.37),
            homodyne("homodyne", 0.2),
            homodyne("homodyne_2", -0.15),
            discard("discard"),
            discard("discard_2"),
            keep("keep"),
            keep("keep_2"),
        ),
        connections=(
            Connection(("coherent", "out"), ("beamsplitter", "in0")),
            Connection(("coherent_2", "out"), ("beamsplitter", "in1")),
            Connection(("coherent_3", "out"), ("beamsplitter_2", "in0")),
            Connection(("coherent_4", "out"), ("beamsplitter_2", "in1")),
            Connection(("coherent_5", "out"), ("beamsplitter_3", "in0")),
            Connection(("coherent_6", "out"), ("beamsplitter_3", "in1")),
            Connection(("beamsplitter", "out0"), ("beamsplitter_4", "in0")),
            Connection(("beamsplitter_2", "out0"), ("beamsplitter_4", "in1")),
            Connection(("beamsplitter", "out1"), ("homodyne", "in")),
            Connection(("beamsplitter_2", "out1"), ("discard", "in")),
            Connection(("beamsplitter_3", "out0"), ("delay", "in")),
            Connection(("beamsplitter_3", "out1"), ("phase", "in")),
            Connection(("delay", "out"), ("homodyne_2", "in")),
            Connection(("phase", "out"), ("keep_2", "in")),
            Connection(("beamsplitter_4", "out0"), ("discard_2", "in")),
            Connection(("beamsplitter_4", "out1"), ("keep", "in")),
        ),
        name="six_path",
    )
    observations = {
        "targets": [
            {"name": "mon_a", "unit": "raw", "terms": [
                {"instance": "homodyne", "port": "out", "offset": 0, "weight": 1.0}]},
            {"name": "mon_b", "unit": "raw", "terms": [
                {"instance": "homodyne_2", "port": "out", "offset": 0, "weight": 1.0}]},
        ],
        "start_slot": None,
        "xingqi": None,
    }
    return raw_design(
        network,
        observations=observations,
        run_defaults={
            "mode": "sample", "warmup_slots": 0, "acquisition_slots": 8,
            "history": "full", "budget_bytes": 64 * 1024 * 1024,
            "seed": 0, "repeat": 0, "gate_impl": "local", "check_policy": "slot",
            "quadratures": ["x"],
        },
    )


def main():
    output = {"two_path": run_ref(two_path_ui()), "six_path": run_ref(six_path_ui())}
    target = Path(__file__).with_name("two_six_reference.json")
    text = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
    target.write_text(text, encoding="utf-8")
    print(f"wrote {target}")


if __name__ == "__main__":
    main()
