import test from "node:test";
import assert from "node:assert/strict";
import {
  wrapSelection,
  unwrapComponent,
  cloneSelection,
  deriveLocalDefinitionVersion,
  createProjectHistory,
  upgradeToProject,
  scopeDefinitionView,
  applyScopedEdit,
} from "../cvsim/lab/static/network_hierarchy.js";

const devices = {
  coherent: { ports: [{ name: "out", direction: "out", signal: "optical" }], params: {} },
  phase: {
    ports: [
      { name: "in", direction: "in", signal: "optical" },
      { name: "out", direction: "out", signal: "optical" },
    ],
    params: {},
  },
  beamsplitter: {
    ports: [
      { name: "in0", direction: "in", signal: "optical" },
      { name: "in1", direction: "in", signal: "optical" },
      { name: "out0", direction: "out", signal: "optical" },
      { name: "out1", direction: "out", signal: "optical" },
    ],
    params: {},
  },
  delay: {
    ports: [
      { name: "in", direction: "in", signal: "optical" },
      { name: "out", direction: "out", signal: "optical" },
    ],
    params: {},
  },
  homodyne: {
    ports: [
      { name: "in", direction: "in", signal: "optical" },
      { name: "out", direction: "out", signal: "classical" },
    ],
    params: {},
  },
};

function blankV1(instances, connections, observations = null) {
  return {
    schema: "optical_network_v1",
    design_id: "hier-test",
    revision: 0,
    library_version: "1",
    network: {
      clock_period_s: 40e-9,
      bases: [{
        name: "discrete_orthogonal", kind: "discrete", orthogonal: true,
        windows: [[0, 1]], period_s: null,
      }],
      instances,
      connections,
      external_ports: [],
    },
    layout: {
      title: "hier",
      nodes: Object.fromEntries(instances.map((inst, i) => [inst.id, {
        name: inst.id, x: 40 + i * 150, y: 80,
      }])),
      view: { x: 0, y: 0, zoom: 1 },
      wires: {},
    },
    observations: observations || { targets: [], start_slot: null, xingqi: null },
    run_defaults: {},
  };
}

function leaf(id, kind, params = {}) {
  return { id, kind, version: 1, basis: "discrete_orthogonal", params };
}

function sortedInstances(project) {
  return [...project.network.instances].sort((a, b) => a.id.localeCompare(b.id));
}

function connectionSet(project) {
  return new Set(project.network.connections.map((c) =>
    `${c.id}:${c.source[0]}.${c.source[1]}->${c.target[0]}.${c.target[1]}`));
}

test("wrap_unwrap_preserves_boundary", () => {
  const loop = blankV1(
    [
      leaf("src", "coherent", { alpha: [0.7, 0] }),
      leaf("bs", "beamsplitter", { theta: -0.7853981633974483, phi: 0 }),
      leaf("hd", "homodyne", { phi: 0 }),
      leaf("dly", "delay", { d: 3 }),
    ],
    [
      { id: "w0", source: ["src", "out"], target: ["bs", "in0"] },
      { id: "w1", source: ["bs", "out0"], target: ["hd", "in"] },
      { id: "w2", source: ["bs", "out1"], target: ["dly", "in"] },
      { id: "w3", source: ["dly", "out"], target: ["bs", "in1"] },
    ],
  );
  const wrapped = wrapSelection(loop, ["bs", "dly"], {
    devices, definitionId: "loop_pkg", instanceId: "pkg",
  });
  assert.equal(wrapped.ok, true, JSON.stringify(wrapped.diagnostics));
  assert.equal(wrapped.definitionId, "loop_pkg");
  assert.equal(wrapped.instanceId, "pkg");
  assert.equal(wrapped.project.schema, "optical_network_v2");
  const comp = wrapped.project.network.instances.find((i) => i.id === "pkg");
  assert.equal(comp.kind, "component");
  assert.equal(comp.physical_map.bs, "bs");
  assert.equal(comp.physical_map.dly, "dly");
  const def = wrapped.project.definitions.find((d) => d.definition_id === "loop_pkg");
  assert.deepEqual(def.instances.map((i) => i.id).sort(), ["bs", "dly"]);
  assert.deepEqual(def.ports.map((p) => `${p.direction}:${p.endpoint.join(".")}`).sort(), [
    "in:bs.in0",
    "out:bs.out0",
  ]);
  assert.equal(wrapped.project.network.connections.length, 2);
  assert.ok(wrapped.project.network.connections.every((c) =>
    (c.source[0] === "pkg" && c.source[1] === "out0" && c.target[0] === "hd")
    || (c.source[0] === "src" && c.target[0] === "pkg" && c.target[1] === "in0")));

  const unwrapped = unwrapComponent(wrapped.project, "pkg", { devices });
  assert.equal(unwrapped.ok, true, JSON.stringify(unwrapped.diagnostics));
  assert.deepEqual(unwrapped.project.network.instances.map((i) => i.id).sort(),
    ["bs", "dly", "hd", "src"]);
  const restoredBs = unwrapped.project.network.instances.find((i) => i.id === "bs");
  assert.deepEqual(restoredBs.params, { theta: -0.7853981633974483, phi: 0 });
  assert.deepEqual(unwrapped.project.network.connections.length, 4);
  assert.deepEqual([...connectionSet(unwrapped.project)], [...connectionSet(loop)]);
});

test("wrap_rewrites_external_readout_and_observations", () => {
  const raw = blankV1(
    [
      leaf("y_src", "coherent", { alpha: [0.2, 0] }),
      leaf("hy", "homodyne", { phi: 0 }),
      leaf("i_src", "coherent", { alpha: [0, 1] }),
      leaf("hd_i", "homodyne", {
        phi: {
          $readout: {
            instance: "hy", port: "out", gain: 2, offset: 0,
            visible_after: 0, control_delay: 1, initial: 0,
          },
        },
      }),
    ],
    [
      { id: "w0", source: ["y_src", "out"], target: ["hy", "in"] },
      { id: "w1", source: ["i_src", "out"], target: ["hd_i", "in"] },
    ],
    {
      targets: [{
        name: "y", unit: "raw",
        terms: [{ instance: "hy", port: "out", offset: 0, weight: 1 }],
      }],
      start_slot: null,
      xingqi: { roles: { A: "hy", B: null, C: null, D: null }, readout_offset: 128 },
    },
  );
  const wrapped = wrapSelection(raw, ["hy"], {
    devices, definitionId: "det_pkg", instanceId: "det",
  });
  assert.equal(wrapped.ok, true, JSON.stringify(wrapped.diagnostics));
  const hd = wrapped.project.network.instances.find((i) => i.id === "hd_i");
  assert.equal(hd.params.phi.$readout.instance, "det");
  assert.equal(hd.params.phi.$readout.port, "out0");
  assert.equal(wrapped.project.observations.targets[0].terms[0].instance, "det");
  assert.equal(wrapped.project.observations.targets[0].terms[0].port, "out0");
  assert.equal(wrapped.project.observations.xingqi.roles.A, "det");
  const det = wrapped.project.network.instances.find((i) => i.id === "det");
  assert.equal(det.physical_map.hy, "hy");

  const unwrapped = unwrapComponent(wrapped.project, "det", { devices });
  assert.equal(unwrapped.ok, true, JSON.stringify(unwrapped.diagnostics));
  const restored = unwrapped.project.network.instances.find((i) => i.id === "hd_i");
  assert.equal(restored.params.phi.$readout.instance, "hy");
  assert.equal(restored.params.phi.$readout.port, "out");
  assert.equal(unwrapped.project.observations.targets[0].terms[0].instance, "hy");
  assert.equal(unwrapped.project.observations.xingqi.roles.A, "hy");
});

test("wrap_rejects_external_control_dependency", () => {
  const raw = blankV1(
    [
      leaf("src", "coherent", { alpha: [1, 0] }),
      leaf("hy", "homodyne", { phi: 0 }),
      leaf("hd", "homodyne", {
        phi: {
          $readout: {
            instance: "hy", port: "out", gain: 1, offset: 0,
            visible_after: 0, control_delay: 0, initial: 0,
          },
        },
      }),
    ],
    [
      { id: "w0", source: ["src", "out"], target: ["hy", "in"] },
      { id: "w1", source: ["src", "out"], target: ["hd", "in"] },
    ],
  );
  const out = wrapSelection(raw, ["hd"], { devices });
  assert.equal(out.ok, false);
  assert.ok(out.diagnostics.some((d) => d.code === "external_readout_dependency"));
  assert.equal(out.project, raw);
});

test("clone_remaps_controls_and_roles", () => {
  const raw = blankV1(
    [
      leaf("y_src", "coherent", { alpha: [0.2, 0] }),
      leaf("hy", "homodyne", { phi: 0 }),
      leaf("i_src", "coherent", { alpha: [0, 1] }),
      leaf("hd_i", "homodyne", {
        phi: {
          $readout: {
            instance: "hy", port: "out", gain: 2, offset: 0,
            visible_after: 0, control_delay: 1, initial: 0,
          },
        },
      }),
    ],
    [
      { id: "w0", source: ["y_src", "out"], target: ["hy", "in"] },
      { id: "w1", source: ["i_src", "out"], target: ["hd_i", "in"] },
    ],
    {
      targets: [{
        name: "y", unit: "raw",
        terms: [{ instance: "hy", port: "out", offset: 0, weight: 1 }],
      }],
      start_slot: null,
      xingqi: { roles: { A: "hy", B: null, C: null, D: null }, readout_offset: 128 },
    },
  );
  const wrapped = wrapSelection(raw, ["hy"], {
    devices, definitionId: "det_pkg", instanceId: "det",
  });
  assert.equal(wrapped.ok, true);
  let project = wrapped.project;
  // Connect the controlled homodyne to the wrapped detector.
  const hd = project.network.instances.find((i) => i.id === "hd_i");
  hd.params.phi.$readout.instance = "det";
  hd.params.phi.$readout.port = "out0";
  project.observations.targets[0].terms[0] = {
    instance: "det", port: "out0", offset: 0, weight: 1,
  };
  project.observations.xingqi.roles.A = "det";

  const cloned = cloneSelection(project, ["det", "hd_i"], { devices });
  assert.equal(cloned.ok, true);
  const newDetId = cloned.idMap.det;
  const newHdId = cloned.idMap.hd_i;
  const newDet = cloned.project.network.instances.find((i) => i.id === newDetId);
  const newHd = cloned.project.network.instances.find((i) => i.id === newHdId);
  assert.ok(newDet.physical_map.hy !== "hy");
  assert.equal(newHd.params.phi.$readout.instance, newDetId);
  assert.equal(newHd.params.phi.$readout.port, "out0");
  assert.equal(cloned.project.observations.targets[0].terms[0].instance, newDetId);
  assert.equal(cloned.project.observations.xingqi.roles.A, newDetId);
  // Original detector and bindings remain intact.
  assert.equal(cloned.project.network.instances.find((i) => i.id === "det").physical_map.hy, "hy");
});

test("local_edit_keeps_sibling_revision", () => {
  const raw = blankV1(
    [
      leaf("src", "coherent", { alpha: [0.7, 0] }),
      leaf("ph_a", "phase", { theta: 0.1 }),
      leaf("ph_b", "phase", { theta: 0.1 }),
    ],
    [],
  );
  const wrapped = wrapSelection(raw, ["ph_a"], { devices, definitionId: "phase_pkg", instanceId: "pkg_a" });
  assert.equal(wrapped.ok, true);
  let project = wrapped.project;
  // Create a second sibling instance pinned to the same definition version.
  const sibling = cloneSelection(project, ["pkg_a"], { devices });
  assert.equal(sibling.ok, true);
  project = sibling.project;
  const firstId = "pkg_a";
  const siblingId = sibling.idMap.pkg_a;
  assert.notEqual(siblingId, firstId);
  const edited = deriveLocalDefinitionVersion(project, firstId, (def) => {
    const ph = def.instances.find((i) => i.id === "ph_a");
    ph.params.theta = 0.5;
  });
  assert.equal(edited.ok, true);
  assert.equal(edited.version, 2);
  const editedInst = edited.project.network.instances.find((i) => i.id === firstId);
  const siblingInst = edited.project.network.instances.find((i) => i.id === siblingId);
  assert.equal(editedInst.definition_version, 2);
  assert.equal(siblingInst.definition_version, 1);
  const v1 = edited.project.definitions.find((d) => d.definition_id === "phase_pkg" && d.version === 1);
  const v2 = edited.project.definitions.find((d) => d.definition_id === "phase_pkg" && d.version === 2);
  assert.equal(v1.instances.find((i) => i.id === "ph_a").params.theta, 0.1);
  assert.equal(v2.instances.find((i) => i.id === "ph_a").params.theta, 0.5);
  assert.equal(v2.content_hash, undefined);
  assert.equal(editedInst.physical_map.ph_a, "ph_a");
  assert.equal(siblingInst.physical_map.ph_a !== "ph_a", true);
});

test("undo_restores_graph_and_selection", () => {
  const initial = upgradeToProject(blankV1(
    [leaf("src", "coherent", { alpha: [1, 0] }), leaf("hd", "homodyne", { phi: 0 })],
    [],
  ));
  const history = createProjectHistory(10);
  const selection = ["src", "hd"];
  history.push(initial, selection);
  const changed = cloneSelection(initial, ["src"], { devices }).project;
  const undo = history.undo(changed, ["src_copy"]);
  assert.ok(undo);
  assert.deepEqual(undo.project, initial);
  assert.deepEqual(undo.selection, selection);
  const redo = history.redo(undo.project, undo.selection);
  assert.ok(redo);
  assert.deepEqual(redo.project, changed);
  assert.deepEqual(redo.selection, ["src_copy"]);
});

test("entering_scope_does_not_bump_definition_version", () => {
  const raw = blankV1(
    [
      leaf("src", "coherent", { alpha: [0.7, 0] }),
      leaf("ph_a", "phase", { theta: 0.1 }),
    ],
    [{ id: "w0", source: ["src", "out"], target: ["ph_a", "in"] }],
  );
  const wrapped = wrapSelection(raw, ["ph_a"], { devices, definitionId: "phase_pkg", instanceId: "pkg" });
  assert.equal(wrapped.ok, true);
  const before = JSON.stringify(wrapped.project);
  const view = scopeDefinitionView(wrapped.project, "pkg");
  assert.equal(view.ok, true);
  assert.equal(view.definitionId, "phase_pkg");
  assert.equal(view.version, 1);
  assert.equal(view.definition.version, 1);
  // Viewing only reads the current definition and leaves the project intact.
  assert.equal(JSON.stringify(wrapped.project), before);
  assert.equal(wrapped.project.definitions.length, 1);
});

test("first_scoped_edit_creates_local_version_only_then", () => {
  const raw = blankV1(
    [
      leaf("src", "coherent", { alpha: [0.7, 0] }),
      leaf("ph_a", "phase", { theta: 0.1 }),
    ],
    [{ id: "w0", source: ["src", "out"], target: ["ph_a", "in"] }],
  );
  const wrapped = wrapSelection(raw, ["ph_a"], { devices, definitionId: "phase_pkg", instanceId: "pkg" });
  assert.equal(wrapped.ok, true);
  const project = wrapped.project;
  const scope = {
    rootInstanceId: "pkg", definitionId: "phase_pkg", version: 1, localized: false, edited: false,
  };
  const baseView = {
    network: { instances: project.definitions[0].instances, connections: project.definitions[0].connections },
    observations: project.observations,
    run_defaults: project.run_defaults,
  };
  // Layout/view-only change never touches the project or creates a version.
  const layoutOnly = applyScopedEdit(project, scope, { ...baseView, layout: { nodes: {} } });
  assert.equal(layoutOnly.ok, true);
  assert.equal(layoutOnly.changed, false);
  assert.equal(layoutOnly.definition_changed, false);
  assert.deepEqual(layoutOnly.project, project);
  assert.equal(layoutOnly.project.definitions.length, 1);

  // Observations/run_defaults change updates the root without a new definition version.
  const obsEdit = applyScopedEdit(project, scope, {
    ...baseView,
    observations: { ...project.observations, start_slot: 1 },
  });
  assert.equal(obsEdit.ok, true);
  assert.equal(obsEdit.changed, true);
  assert.equal(obsEdit.definition_changed, false);
  assert.equal(obsEdit.project.definitions.length, 1);
  assert.equal(obsEdit.project.observations.start_slot, 1);
  assert.equal(obsEdit.project.network.instances.find((i) => i.id === "pkg").definition_version, 1);

  // First definition edit materializes one local version for this instance.
  const editedView = {
    ...baseView,
    network: {
      instances: [
        { ...baseView.network.instances[0], params: { theta: 0.5 } },
      ],
      connections: baseView.network.connections,
    },
  };
  const firstEdit = applyScopedEdit(project, scope, editedView);
  assert.equal(firstEdit.ok, true);
  assert.equal(firstEdit.changed, true);
  assert.equal(firstEdit.definition_changed, true);
  assert.equal(firstEdit.scope.version, 2);
  assert.equal(firstEdit.scope.localized, true);
  assert.equal(firstEdit.project.definitions.length, 2);
  assert.equal(firstEdit.project.network.instances.find((i) => i.id === "pkg").definition_version, 2);
  const v1 = firstEdit.project.definitions.find((d) => d.version === 1);
  const v2 = firstEdit.project.definitions.find((d) => d.version === 2);
  assert.equal(v1.instances[0].params.theta, 0.1);
  assert.equal(v2.instances[0].params.theta, 0.5);

  // Further edits in the same scope update the local version in place.
  const secondView = {
    ...editedView,
    network: {
      instances: [
        { ...baseView.network.instances[0], params: { theta: 0.75 } },
      ],
      connections: baseView.network.connections,
    },
  };
  const secondEdit = applyScopedEdit(firstEdit.project, firstEdit.scope, secondView);
  assert.equal(secondEdit.ok, true);
  assert.equal(secondEdit.definition_changed, true);
  assert.equal(secondEdit.scope.version, 2);
  assert.equal(secondEdit.project.definitions.length, 2);
  const v2After = secondEdit.project.definitions.find((d) => d.version === 2);
  assert.equal(v2After.instances[0].params.theta, 0.75);
  assert.equal(secondEdit.project.definitions.find((d) => d.version === 1).instances[0].params.theta, 0.1);
});
