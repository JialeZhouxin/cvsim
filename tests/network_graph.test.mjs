/* P3A A4 — optical network graph leaf tests (node --test, zero deps). */
import test from "node:test";
import assert from "node:assert/strict";

import {
  blankDesign,
  applyEdit,
  checkConnection,
  copySelection,
} from "../cvsim/lab/static/network_graph.js";
import { createHistory } from "../cvsim/lab/static/editor.js";

const CATALOG = {
  schema: "optical_network_v1",
  library_version: "1",
  devices: {
    vacuum: {
      label: "真空源", version: 1, direction: "source", runnable: true,
      modes: ["theory", "sample"],
      ports: [{ name: "out", direction: "out", signal: "optical", basis_required: true }],
      params: {},
    },
    coherent: {
      label: "相干源", version: 1, direction: "source", runnable: true,
      modes: ["theory", "sample"],
      ports: [{ name: "out", direction: "out", signal: "optical", basis_required: true }],
      params: { alpha: { type: "complex", domain: { kind: "finite" }, default: [0, 0] } },
    },
    beamsplitter: {
      label: "分束器", version: 1, direction: "forward", runnable: true,
      modes: ["theory", "sample"],
      ports: [
        { name: "in0", direction: "in", signal: "optical", basis_required: true },
        { name: "in1", direction: "in", signal: "optical", basis_required: true },
        { name: "out0", direction: "out", signal: "optical", basis_required: true },
        { name: "out1", direction: "out", signal: "optical", basis_required: true },
      ],
      params: {
        theta: { type: "real", domain: { kind: "finite" }, default: -Math.PI / 4 },
        phi: { type: "real", domain: { kind: "finite" }, default: 0 },
      },
    },
    phase: {
      label: "相移器", version: 1, direction: "forward", runnable: true,
      modes: ["theory", "sample"],
      ports: [
        { name: "in", direction: "in", signal: "optical", basis_required: true },
        { name: "out", direction: "out", signal: "optical", basis_required: true },
      ],
      params: { theta: { type: "real", domain: { kind: "finite" }, default: 0 } },
    },
    delay: {
      label: "延时线", version: 1, direction: "forward", runnable: true,
      modes: ["theory", "sample"],
      ports: [
        { name: "in", direction: "in", signal: "optical", basis_required: true },
        { name: "out", direction: "out", signal: "optical", basis_required: true },
      ],
      params: { d: { type: "integer", domain: { kind: "integer", min: 1 }, default: 1 } },
    },
    homodyne: {
      label: "零差探测器", version: 1, direction: "forward", runnable: true,
      modes: ["theory", "sample"],
      ports: [
        { name: "in", direction: "in", signal: "optical", basis_required: true },
        { name: "out", direction: "out", signal: "classical", basis_required: false },
      ],
      params: { phi: { type: "real", domain: { kind: "finite" }, default: 0 } },
    },
    keep: {
      label: "保留端", version: 1, direction: "sink", runnable: true,
      modes: ["theory", "sample"],
      ports: [{ name: "in", direction: "in", signal: "optical", basis_required: true }],
      params: {},
    },
  },
};

function inst(id, kind, params = {}) {
  return { id, kind, version: 1, basis: "discrete_orthogonal", params };
}
function conn(id, source, target) {
  return { id, source, target };
}

function baseDesign() {
  return blankDesign({
    design_id: "graph-test",
    revision: 3,
    title: "图操作测试",
    nodes: {
      src: { x: 20, y: 40 },
      bs: { x: 220, y: 40 },
      dly: { x: 420, y: 120 },
    },
  });
}

function withCore(design) {
  let d = applyEdit(design, { type: "add_instance", instance: inst("src", "coherent", { alpha: [0.7, 0] }) });
  d = applyEdit(d, { type: "add_instance", instance: inst("bs", "beamsplitter", { theta: -Math.PI / 4, phi: 0 }) });
  d = applyEdit(d, { type: "add_instance", instance: inst("dly", "delay", { d: 1 }) });
  d = applyEdit(d, { type: "add_instance", instance: inst("hd", "homodyne", { phi: 0 }) });
  d = applyEdit(d, { type: "connect", catalog: CATALOG, connection: conn("w0", ["src", "out"], ["bs", "in0"]) });
  d = applyEdit(d, { type: "connect", catalog: CATALOG, connection: conn("w1", ["bs", "out0"], ["hd", "in"]) });
  d = applyEdit(d, { type: "connect", catalog: CATALOG, connection: conn("w2", ["bs", "out1"], ["dly", "in"]) });
  d = applyEdit(d, { type: "connect", catalog: CATALOG, connection: conn("w3", ["dly", "out"], ["bs", "in1"]) });
  return d;
}

test("move_rename_keeps_bindings", () => {
  const draft = withCore(baseDesign());
  const beforeNetwork = JSON.stringify(draft.network);
  const moved = applyEdit(draft, { type: "move_instance", id: "bs", x: 310.5, y: 88 });
  assert.notEqual(moved, draft);
  assert.deepEqual(moved.network, draft.network);
  assert.equal(moved.layout.nodes.bs.x, 310.5);
  assert.equal(moved.layout.nodes.bs.y, 88);
  assert.equal(moved.layout.nodes.bs.name, "bs");
  assert.deepEqual(draft.layout.nodes.bs, { name: "bs", x: 220, y: 40 });

  const renamed = applyEdit(moved, { type: "rename_instance", id: "bs", name: "主分束器" });
  assert.equal(renamed.layout.nodes.bs.name, "主分束器");
  assert.deepEqual(renamed.network, draft.network);
  assert.equal(JSON.stringify(renamed.network), beforeNetwork);
  assert.deepEqual(
    renamed.network.connections.map((c) => [c.source, c.target]),
    [
      [["src", "out"], ["bs", "in0"]],
      [["bs", "out0"], ["hd", "in"]],
      [["bs", "out1"], ["dly", "in"]],
      [["dly", "out"], ["bs", "in1"]],
    ],
  );
  // Original draft is immutable through both actions.
  assert.equal(draft.layout.nodes.bs.name, "bs");
  assert.equal(draft.layout.nodes.bs.x, 220);
});

test("copy_remaps_internal_references", () => {
  let draft = withCore(baseDesign());
  draft = applyEdit(draft, { type: "add_instance", instance: inst("ph", "phase", { theta: 0.5 }) });
  draft = applyEdit(draft, { type: "connect", catalog: CATALOG, connection: conn("w4", ["dly", "out"], ["ph", "in"]) });
  draft = applyEdit(draft, { type: "add_instance", instance: inst("ctrl", "phase", { theta: 0 }) });
  // Internal readout reference from ctrl_src to src, plus an external one from ctrl to hd.
  draft = applyEdit(draft, {
    type: "set_param", id: "ctrl", key: "theta",
    value: { $readout: { instance: "hd", port: "out", gain: 1, offset: 0,
      visible_after: 0, control_delay: 0, initial: 0 } },
  });
  draft = applyEdit(draft, { type: "add_instance", instance: inst("ctrl_src", "phase", { theta: 0 }) });
  draft = applyEdit(draft, {
    type: "set_param", id: "ctrl_src", key: "theta",
    value: { $readout: { instance: "src", port: "out", gain: 1, offset: 0,
      visible_after: 0, control_delay: 0, initial: 0 } },
  });
  // Observing src through homodyne and a target on src.
  draft = applyEdit(draft, {
    type: "set_observations",
    observations: {
      targets: [{ name: "out_src", unit: "raw", terms: [{ instance: "src", port: "out", offset: 0, weight: 1 }] }],
      start_slot: 0,
      xingqi: null,
    },
  });

  const copy = copySelection(draft, ["src", "bs"], (old) => `${old}_copy`);
  assert.notEqual(copy, draft);
  const ids = copy.network.instances.map((i) => i.id);
  assert.ok(ids.includes("src_copy"));
  assert.ok(ids.includes("bs_copy"));
  assert.ok(!ids.includes("dly_copy"));
  // All connections internal to {src, bs} are remapped.
  const copied = copy.network.connections.filter((c) => c.id.includes("_copy") || c.source[0].endsWith("_copy") || c.target[0].endsWith("_copy"));
  const srcToBs = copied.find((c) => c.source[0] === "src_copy" && c.target[0] === "bs_copy");
  assert.ok(srcToBs, "internal source → beamsplitter wire must be copied");
  assert.deepEqual(srcToBs.source, ["src_copy", "out"]);
  assert.deepEqual(srcToBs.target, ["bs_copy", "in0"]);
  // The copied beamsplitter output to hd (outside selection) is not silently attached to outside.
  assert.equal(copied.filter((c) => c.source[0] === "bs_copy").length, 0);
  assert.equal(copied.length, 1);
  // Copy layout entries and offset them.
  assert.ok(copy.layout.nodes.src_copy);
  assert.equal(copy.layout.nodes.src_copy.x, draft.layout.nodes.src.x + 40);
  // Copying must not rewrite existing observation bindings.
  assert.equal(copy.observations.targets[0].terms[0].instance, "src");
  // Readout references inside selected instances are remapped; external refs stay explicit.
  const ctrl = copy.network.instances.find((i) => i.id === "ctrl");
  assert.equal(ctrl.params.theta.$readout.instance, "hd");
  const srcCopy = copy.network.instances.find((i) => i.id === "src_copy");
  assert.deepEqual(srcCopy.params.alpha, [0.7, 0]);

  // A selected control device's internal readout ref is remapped too.
  const copy2 = copySelection(draft, ["src", "ctrl_src"], (old) => `${old}_b`);
  const ctrl2 = copy2.network.instances.find((i) => i.id === "ctrl_src_b");
  assert.equal(ctrl2.params.theta.$readout.instance, "src_b");
});

test("copy_keeps_observation_and_xingqi_bindings", () => {
  let draft = withCore(baseDesign());
  draft = applyEdit(draft, {
    type: "set_observations",
    observations: {
      targets: [{
        name: "out_hd", unit: "raw",
        terms: [{ instance: "hd", port: "out", offset: 0, weight: 1 }],
      }],
      start_slot: 0,
      xingqi: { roles: { A: "hd", B: null, C: null, D: null }, readout_offset: 128 },
    },
  });
  const copy = copySelection(draft, ["hd"], (old) => `${old}_copy`);
  assert.ok(copy.network.instances.some((i) => i.id === "hd_copy"));
  assert.equal(copy.observations.targets[0].terms[0].instance, "hd");
  assert.deepEqual(copy.observations.xingqi.roles, {
    A: "hd", B: null, C: null, D: null,
  });
  assert.equal(copy.observations.xingqi.roles.A, "hd");
  assert.equal(draft.observations.targets[0].terms[0].instance, "hd");
  assert.equal(draft.observations.xingqi.roles.A, "hd");
});

test("undo_delete_restores_wires", () => {
  let draft = withCore(baseDesign());
  draft = applyEdit(draft, {
    type: "set_observations",
    observations: {
      targets: [{ name: "out_hd", unit: "raw", terms: [{ instance: "hd", port: "out", offset: 0, weight: 1 }] }],
      start_slot: 0,
      xingqi: { roles: { A: "hd", B: null, C: null, D: null }, readout_offset: 128 },
    },
  });
  draft = applyEdit(draft, {
    type: "set_wire_points", connection_id: "w2",
    points: [[300, 100], [360, 100]],
  });
  assert.deepEqual(draft.layout.wires.w2, { points: [[300, 100], [360, 100]] });
  const hist = createHistory(10);
  hist.push(draft);
  const deleted = applyEdit(draft, { type: "remove_instances", ids: ["dly"] });
  assert.ok(!deleted.network.instances.some((i) => i.id === "dly"));
  assert.ok(!deleted.network.connections.some((c) => c.source[0] === "dly" || c.target[0] === "dly"));
  assert.equal(deleted.layout.nodes.dly, undefined);
  assert.equal(deleted.layout.wires.w2, undefined);
  assert.equal(deleted.observations.xingqi.roles.A, "hd");

  const restored = hist.undo(deleted);
  assert.deepEqual(restored, draft);
  assert.equal(restored.network.connections.length, 4);
  assert.deepEqual(restored.layout.wires.w2, { points: [[300, 100], [360, 100]] });
  const redone = hist.redo(restored);
  assert.deepEqual(redone, deleted);

  // Deleting the observed homodyne removes its term/role binding.
  const noHd = applyEdit(draft, { type: "remove_instances", ids: ["hd"] });
  assert.equal(noHd.observations.xingqi.roles.A, null);
  assert.equal(noHd.observations.targets.length, 0);
});

test("reject_fanout_preserves_draft", () => {
  const draft = withCore(baseDesign());
  const diag = checkConnection(
    draft,
    { instance: "src", port: "out" },
    { instance: "dly", port: "in" },
    CATALOG,
  );
  assert.ok(diag);
  assert.equal(diag.code, "optical_fanout");
  assert.equal(diag.instance, "src");
  assert.equal(diag.port, "out");
  assert.deepEqual(Object.keys(diag).sort(), [
    "code", "connection_id", "instance", "message", "path", "port", "slot_range",
  ]);
  const next = applyEdit(draft, {
    type: "connect",
    catalog: CATALOG,
    connection: conn("w_fanout", ["src", "out"], ["dly", "in"]),
  });
  assert.deepEqual(next, draft);
  assert.equal(next.network.connections.length, 4);

  // Target already driven is rejected too.
  const dupDrive = checkConnection(
    draft,
    { instance: "bs", port: "out1" },
    { instance: "bs", port: "in0" },
    CATALOG,
  );
  assert.ok(dupDrive);
  assert.equal(dupDrive.code, "optical_fanout");
  const dupTarget = applyEdit(draft, {
    type: "connect", catalog: CATALOG,
    connection: conn("w_dup_target", ["bs", "out1"], ["hd", "in"]),
  });
  assert.deepEqual(dupTarget, draft);

  // Wrong directions / signal mismatch produce a structured diagnostic.
  const wrong = checkConnection(
    draft, { instance: "hd", port: "out" }, { instance: "dly", port: "in" }, CATALOG,
  );
  assert.ok(wrong);
  assert.equal(wrong.code, "signal_mismatch");
  const unknown = checkConnection(
    draft, { instance: "src", port: "out" }, { instance: "missing", port: "in" }, CATALOG,
  );
  assert.ok(unknown);
  assert.equal(unknown.code, "unknown_connection_endpoint");

  // A legal disconnect then connect succeeds and keeps immutable draft.
  const disconnected = applyEdit(draft, { type: "disconnect", connection_id: "w0" });
  assert.equal(disconnected.network.connections.length, 3);
  const reconnected = applyEdit(disconnected, {
    type: "connect", catalog: CATALOG,
    connection: conn("w0b", ["src", "out"], ["bs", "in0"]),
  });
  assert.equal(reconnected.network.connections.length, 4);
  assert.equal(draft.network.connections.length, 4);
});

import { normalizeLoadedDesign, mergeRunDefaults } from "../cvsim/lab/static/network_app.js";

const LOAD_BASE = {
  schema: "optical_network_v1",
  design_id: "load_case",
  network: {
    instances: [{ id: "c1", kind: "coherent", version: 1, basis: "discrete_orthogonal", params: {} }],
    connections: [],
  },
};

test("normalizeLoadedDesign mirrors backend layout defaults, zoom clamp and start_slot", () => {
  const normalized = normalizeLoadedDesign({
    ...LOAD_BASE,
    layout: { view: { x: 3, y: -4, zoom: 99 } },
    observations: { start_slot: 2, targets: [] },
  }, CATALOG.devices);
  assert.equal(normalized.library_version, "1");
  assert.deepEqual(normalized.layout.view, { x: 3, y: -4, zoom: 8 });
  assert.equal(normalized.observations.start_slot, 2);

  const lowZoom = normalizeLoadedDesign({
    ...LOAD_BASE,
    library_version: "2",
    layout: { view: { zoom: 0.01 } },
    observations: {},
  }, CATALOG.devices);
  assert.equal(lowZoom.library_version, "2");
  assert.equal(lowZoom.layout.view.zoom, 0.05);
  assert.equal(lowZoom.observations.start_slot, null);
});

test("normalizeLoadedDesign rejects invalid start_slot, zoom and library_version", () => {
  for (const start_slot of ["1", -1, 1.5, true, {}]) {
    assert.throws(
      () => normalizeLoadedDesign({ ...LOAD_BASE, observations: { start_slot } }, CATALOG.devices),
      /observations\.start_slot 必须是非负整数/,
    );
  }
  for (const zoom of [0, -1, "1", null]) {
    assert.throws(
      () => normalizeLoadedDesign({ ...LOAD_BASE, layout: { view: { zoom } } }, CATALOG.devices),
      /layout\.view\.zoom/,
    );
  }
  for (const view of [null, [], "x"]) {
    assert.throws(
      () => normalizeLoadedDesign({ ...LOAD_BASE, layout: { view } }, CATALOG.devices),
      /layout\.view 必须是对象/,
    );
  }
  for (const library_version of [1, null, {}, []]) {
    assert.throws(
      () => normalizeLoadedDesign({ ...LOAD_BASE, library_version }, CATALOG.devices),
      /library_version 必须是字符串/,
    );
  }
  assert.throws(
    () => normalizeLoadedDesign({
      ...LOAD_BASE,
      network: {
        instances: [{ id: "u1", kind: "flux_capacitor", version: 1, basis: "discrete_orthogonal", params: {} }],
        connections: [],
      },
    }, CATALOG.devices),
    /未知器件类型 flux_capacitor/,
  );
});

test("normalizeLoadedDesign rejects corrupted fields without coercing them silently", () => {
  const withExtra = { ...LOAD_BASE, unexpected: 1 };
  assert.throws(() => normalizeLoadedDesign(withExtra, CATALOG.devices), /不支持的字段 unexpected/);
  const badTarget = {
    ...LOAD_BASE,
    observations: { targets: [null] },
  };
  assert.throws(() => normalizeLoadedDesign(badTarget, CATALOG.devices), /observations\.targets\[0\] 必须是对象/);
  const duplicateInstance = {
    ...LOAD_BASE,
    network: {
      instances: [
        { id: "c1", kind: "coherent", version: 1, basis: "discrete_orthogonal", params: {} },
        { id: "c1", kind: "coherent", version: 1, basis: "discrete_orthogonal", params: {} },
      ],
      connections: [],
    },
  };
  assert.throws(() => normalizeLoadedDesign(duplicateInstance, CATALOG.devices), /重复的实例 ID c1/);
  const duplicateConnection = {
    ...LOAD_BASE,
    network: {
      instances: [
        ...LOAD_BASE.network.instances,
        { id: "h1", kind: "homodyne", version: 1, basis: "discrete_orthogonal", params: {} },
      ],
      connections: [
        { id: "w0", source: ["c1", "out"], target: ["h1", "in"] },
        { id: "w0", source: ["c1", "out"], target: ["h1", "in"] },
      ],
    },
  };
  assert.throws(() => normalizeLoadedDesign(duplicateConnection, CATALOG.devices), /重复的连线 ID w0/);
  const badEndpoint = {
    ...LOAD_BASE,
    network: {
      instances: LOAD_BASE.network.instances,
      connections: [{ id: "w0", source: ["c1", "out"], target: ["missing", "in"] }],
    },
  };
  assert.throws(() => normalizeLoadedDesign(badEndpoint, CATALOG.devices), /不存在的实例 missing/);
  for (const seed of [-1, 1.5, "0"]) {
    assert.throws(
      () => normalizeLoadedDesign({ ...LOAD_BASE, run_defaults: { seed } }, CATALOG.devices),
      /run_defaults\.seed/,
    );
  }
  assert.throws(
    () => normalizeLoadedDesign({ ...LOAD_BASE, network: {
      instances: [{ id: "c1", kind: "coherent", version: 1, basis: "discrete_orthogonal", params: { alpha: [1] } }],
      connections: [],
    } }, CATALOG.devices),
    /params\.alpha 必须是 \[re, im\] 复数/,
  );
  assert.throws(
    () => normalizeLoadedDesign({ ...LOAD_BASE, network: {
      instances: [{ id: "c1", kind: "coherent", version: 1, basis: "discrete_orthogonal", params: { nope: 1 } }],
      connections: [],
    } }, CATALOG.devices),
    /不支持参数 nope/,
  );
  assert.throws(
    () => normalizeLoadedDesign({ ...LOAD_BASE, observations: { targets: [
      { name: "a", terms: [{ instance: "c1", port: "out", offset: -1, weight: 1 }] },
    ] } }, CATALOG.devices),
    /terms\[0\]\.offset/,
  );
});

test("mergeRunDefaults keeps legal values and skips failed numeric parses", () => {
  const current = blankDesign().run_defaults;
  const merged = mergeRunDefaults(current, {
    mode: "theory",
    history: "full",
    gate_impl: "local",
    check_policy: "slot",
    quadratures: ["x"],
    warmup_slots: { ok: false, value: null },
    acquisition_slots: { ok: true, value: 12 },
    budget_bytes: { ok: true, value: 4096 },
    seed: { ok: false, value: null },
    repeat: { ok: true, value: 2 },
  });
  assert.equal(merged.mode, "theory");
  assert.equal(merged.history, "full");
  assert.equal(merged.gate_impl, "local");
  assert.equal(merged.check_policy, "slot");
  assert.deepEqual(merged.quadratures, ["x"]);
  assert.equal(merged.warmup_slots, current.warmup_slots);
  assert.equal(merged.acquisition_slots, 12);
  assert.equal(merged.budget_bytes, 4096);
  assert.equal(merged.seed, current.seed);
  assert.equal(merged.repeat, 2);
  assert.equal(current.mode, blankDesign().run_defaults.mode);
});
