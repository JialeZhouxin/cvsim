/* P5 C2 — engineering pure state tests: roundtrip, units, late results, gates. */
import test from "node:test";
import assert from "node:assert/strict";

import {
  acceptBranchResult,
  acceptPreview,
  capabilityRows,
  configFromProject,
  configToProject,
  createEngineeringView,
  defaultEngineeringConfig,
  delaySummary,
  describeEngineeringView,
  deviceOptions,
  gateActions,
  mWToW,
  mToNm,
  MHzToHz,
  nsToS,
  patchDelay,
  patchLo,
  patchReceiver,
  patchStorage,
  redoConfig,
  selectDevice,
  undoConfig,
  updateConfig,
} from "../cvsim/lab/static/engineering_state.js";

function design() {
  return {
    schema: "optical_network_v1",
    network: {
      clock_period_s: 40e-9,
      instances: [
        { id: "src", kind: "coherent", params: {} },
        { id: "hd", kind: "homodyne", params: { phi: 0.0 } },
        { id: "dly", kind: "delay", params: { d: 3 } },
      ],
      connections: [],
    },
  };
}

test("config_roundtrip_and_selection_copy", () => {
  const d = design();
  const config = defaultEngineeringConfig(d);
  assert.equal(config.version, "engineering_v1");
  assert.equal(config.delays.dly.nominal_slots, 3);
  assert.equal(config.receivers.hd.beam_splitter.T, 0.5);
  assert.ok(config.receivers.hd.efficiency.assumed_balanced);
  const doc = configToProject(d, config);
  assert.equal(doc.schema, "engineering_project_v1");
  const restored = configFromProject(doc);
  assert.deepEqual(restored, config);
  // Editing a copy does not mutate the original config.
  const changed = patchReceiver(config, "hd", { beam_splitter: { T: 0.55 } });
  assert.equal(changed.receivers.hd.beam_splitter.T, 0.55);
  assert.equal(config.receivers.hd.beam_splitter.T, 0.5);
  // Device options reflect detector and delay devices, not sources.
  const options = deviceOptions(d);
  assert.deepEqual(options.map((item) => item.id).sort(), ["dly", "hd"]);
  const view = createEngineeringView(d, config);
  assert.equal(view.selectedId, options[0].id);
  assert.equal(selectDevice(view, "hd").selectedId, "hd");
});

test("unit_conversion_and_delay_summary", () => {
  assert.equal(mWToW(1), 1e-3);
  assert.ok(Math.abs(nsToS(0.1) - 0.1e-9) < 1e-22);
  assert.equal(MHzToHz(100), 100e6);
  assert.equal(mToNm(1.55e-6) >= 1549.999 && mToNm(1.55e-6) <= 1550.001, true);
  const d = design();
  const config = patchDelay(defaultEngineeringConfig(d), "dly", { deviation_s: nsToS(0.1) });
  const summary = delaySummary(config, "dly", d);
  assert.equal(summary.nominal_slots, 3);
  assert.equal(summary.deviation_ns, 0.10000000000000002);
  assert.ok(Math.abs(summary.total_ns - 120.1) < 1e-9);
  assert.equal(summary.unsupported_reason, null);
});

test("undo_redo_and_storage_patch", () => {
  const d = design();
  const base = defaultEngineeringConfig(d);
  let view = createEngineeringView(d, base);
  view = updateConfig(view, patchLo(view.config, { power_w: 2e-3 }));
  view = updateConfig(view, patchStorage(view.config, { retain_waveforms: true }));
  assert.equal(view.history.length, 2);
  assert.equal(view.config.storage.retain_waveforms, true);
  const undone = undoConfig(view);
  assert.equal(undone.config.storage.retain_waveforms, false);
  const redone = redoConfig(undone);
  assert.equal(redone.config.storage.retain_waveforms, true);
  // Undo on empty history is a no-op.
  assert.equal(undoConfig(createEngineeringView(d)).history.length, 0);
});

test("late_result_and_branch_guard", () => {
  const d = design();
  let view = createEngineeringView(d);
  view = { ...view, activeToken: "new-token" };
  const late = acceptPreview(view, "old-token", { can_run: true });
  assert.equal(late.accepted, false);
  assert.equal(late.reason, "late_result");
  const accepted = acceptPreview(view, "new-token", {
    can_run: true,
    engineering: { plan_fingerprint: "fp", channels: { hd: { model: "strong_lo_linear_v1", unit: "normalized_quadrature" } } },
  });
  assert.equal(accepted.accepted, true);
  assert.equal(accepted.view.validationState, "valid");
  // Results from another branch or experiment never pollute current state.
  const wrongBranch = acceptBranchResult(view, { experimentId: "exp", branch: "main" }, { experiment_id: "exp", branch: "child" });
  assert.equal(wrongBranch.accepted, false);
  assert.equal(wrongBranch.reason, "stale_branch");
  const staleExp = acceptBranchResult(view, { experimentId: "exp", branch: "main" }, { experiment_id: "other", branch: "main" });
  assert.equal(staleExp.accepted, false);
  const ok = acceptBranchResult(view, { experimentId: "exp", branch: "main" }, { experiment_id: "exp", branch: "main", rows: [] });
  assert.equal(ok.accepted, true);
});

test("review_gate_disables_run_until_cleared", () => {
  const d = design();
  let view = createEngineeringView(d);
  view = { ...view, activeToken: "t1" };
  view = acceptPreview(view, "t1", {
    can_run: false,
    error: {
      code: "calibration_review_required",
      message: "标定待复核",
      diagnostics: [{ code: "calibration_review_required", message: "T=0.55 偏离平衡，原效率标定待复核" }],
    },
  }).view;
  let desc = describeEngineeringView(view);
  assert.equal(desc.canRun, false);
  assert.ok(desc.review.length >= 1);
  const gate = gateActions(view);
  assert.equal(gate.canCreate, false);
  assert.equal(gate.canRun, false);
  assert.ok(gate.reasons.some((item) => item.includes("待复核")));
  // Corrected preview clears the gate and shows capabilities/model.
  view = { ...view, activeToken: "t2" };
  view = acceptPreview(view, "t2", {
    can_run: true,
    engineering: {
      plan_fingerprint: "fp2",
      assumptions: ["合成参数，仅用于软件验证（无实测数据时）", "真空方差 1/2"],
      channels: { hd: { model: "strong_lo_linear_v1", unit: "normalized_quadrature", calibration_status: "valid" } },
      capabilities: {
        sampled: { available: true, reason: "ok" },
        posterior: { available: true, reason: "linear" },
        internal_photocurrent: { available: false, reason: "缺少绝对响应度" },
      },
    },
  }).view;
  desc = describeEngineeringView(view);
  assert.equal(desc.canRun, true);
  assert.ok(desc.model.includes("strong_lo_linear_v1"));
  assert.ok(desc.source.includes("合成"));
  assert.equal(gateActions(view).canRun, true);
  const caps = capabilityRows(desc.capabilities);
  assert.equal(caps.find((item) => item.name === "internal_photocurrent").available, false);
});

test("dirty_edit_invalidates_previous_preview", () => {
  const d = design();
  let view = createEngineeringView(d);
  view = { ...view, validationState: "valid", preview: { can_run: true } };
  const edited = updateConfig(view, patchReceiver(view.config, "hd", { beam_splitter: { T: 0.55 } }));
  assert.equal(edited.validationState, "dirty");
  assert.equal(edited.preview, null);
  assert.equal(gateActions(edited).canRun, false);
});

test("adc_enable_requires_voltage_unit", async () => {
  const { patchAdc } = await import("../cvsim/lab/static/engineering_state.js");
  const d = design();
  const config = defaultEngineeringConfig(d);
  assert.equal(config.receivers.hd.unit, "normalized_quadrature");
  const enabled = patchAdc(config, "hd", { bits: 8, vmin: -5, vmax: 5, saturation: true });
  assert.equal(enabled.receivers.hd.unit, "V");
  assert.equal(enabled.receivers.hd.adc.bits, 8);
  assert.equal(enabled.receivers.hd.adc.vmin, -5);
  assert.equal(enabled.receivers.hd.adc.vmax, 5);
  // Original config is untouched.
  assert.equal(config.receivers.hd.adc, undefined);
  const disabled = patchAdc(enabled, "hd", null);
  assert.equal(disabled.receivers.hd.adc, undefined);
  assert.equal(disabled.receivers.hd.unit, "V");
});

test("signal_project_v2_roundtrip_and_shape_guard", async () => {
  const {
    configToProject,
    configFromProject,
    signalGraphFromProject,
    validateSignalGraphShape,
    defaultEngineeringConfig,
  } = await import("../cvsim/lab/static/engineering_state.js");
  const d = design();
  const config = defaultEngineeringConfig(d);
  const graph = {
    version: "signal_graph_v1",
    clock_period_s: 40e-9,
    devices: [{ id: "mix", kind: "mixer_beamsplitter", params: { T: 0.5 }, physical_ref: "hd" }],
    connections: [],
    bindings: [{ id: "b1", device: "mix", port: "signal", physical_instance: "hd", physical_port: "in" }],
  };
  const doc = configToProject(d, config, graph);
  assert.equal(doc.schema, "engineering_project_v2");
  assert.equal(doc.engineering.version, "engineering_v2");
  const restored = configFromProject(doc);
  assert.equal(restored.version, "engineering_v2");
  assert.deepEqual(signalGraphFromProject(doc), graph);
  assert.equal(signalGraphFromProject({ schema: "engineering_project_v1", engineering: {} }), null);
  assert.equal(validateSignalGraphShape(graph).valid, true);
  const bad = {
    ...graph,
    devices: [...graph.devices, { id: "mix", kind: "adc", params: { gain: true, delay_s: -1 } }],
  };
  const result = validateSignalGraphShape(bad);
  assert.equal(result.valid, false);
  assert.ok(result.errors.some((item) => item.includes("重复")));
  assert.ok(result.errors.some((item) => item.includes("布尔")));
  assert.ok(result.errors.some((item) => item.includes("不能为负")));
  // v1 without graph stays byte-compatible.
  const v1 = configToProject(d, config);
  assert.equal(v1.schema, "engineering_project_v1");
  assert.equal(v1.signal_graph, undefined);
});
