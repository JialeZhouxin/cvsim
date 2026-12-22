/* P8 E1 — pure signal graph, receiver-chain expand/collapse, display unit
   round-trip, diagnostic endpoint location and timeline export tests. */
import test from "node:test";
import assert from "node:assert/strict";

import {
  SIGNAL_KINDS,
  SIGNAL_DEVICE_CATALOG,
  addSignalBinding,
  addSignalConnection,
  addSignalDevice,
  buildSignalTimeline,
  collapseReceiverChain,
  createSignalView,
  diagnosticEndpoints,
  duplicateSignalDevice,
  emptySignalGraph,
  expandReceiverChain,
  formatParamForDisplay,
  locateTimelineInstruction,
  parseParamForDisplay,
  integratorImpactList,
  removeSignalConnection,
  removeSignalDevice,
  resolveSelectedSignalDevice,
  setIntegratorWindow,
  setIntegratorWindowBySelection,
  setPhaseDriverTarget,
  setPhaseDriverTargetBySelection,
  signalTimelineExport,
  updateSignalParam,
} from "../cvsim/lab/static/signal_graph.js";
import { buildRecomputeChange } from "../cvsim/lab/static/analysis_state.js";
import {
  configToProject,
  createEngineeringView,
  redoConfig,
  undoConfig,
  updateWorkspace,
} from "../cvsim/lab/static/engineering_state.js";

function opticalDesign() {
  return {
    schema: "optical_network_v1",
    design_id: "signal-e1",
    network: {
      clock_period_s: 40e-9,
      instances: [
        { id: "hd1", kind: "homodyne", params: { phi: 0 } },
        { id: "hd2", kind: "homodyne", params: { phi: 0 } },
        { id: "pm1", kind: "phase", params: { theta: 0 } },
      ],
      connections: [],
    },
  };
}

function receiverConfig(withAdc = true) {
  const hd1 = {
    beam_splitter: { T: 0.5, phi: 0.0, port_order: "signal_to_diff" },
    pd_minus: { responsivity_a_per_w: 2e-8, polarity: 1, reference_plane: "pd_output" },
    pd_plus: { responsivity_a_per_w: 2e-8, polarity: 1, reference_plane: "pd_output" },
    electronic: { transimpedance_ohm: 1000.0, bandwidth_hz: 1e8 },
    reference_plane: "optical_input",
    unit: "normalized_quadrature",
    source: "synthetic",
    calibration_version: "synthetic-v1",
  };
  if (withAdc) {
    hd1.unit = "V";
    hd1.adc = {
      bits: 8,
      vmin: -5.0,
      vmax: 5.0,
      encoding: "synthetic_equal_width",
      saturation: true,
      source: "synthetic",
    };
  }
  return {
    version: "engineering_v1",
    time_base: { slot_period_s: 40e-9, sample_rate_hz: 1e9, source: "synthetic", version: "clock_v1" },
    delays: {},
    lo: { power_w: 1e-3, wavelength_m: 1.55e-6, phase: 0.0, matched: true, source: "synthetic" },
    receivers: { hd1, hd2: { ...hd1, adc: undefined } },
    windows: [{ name: "slot", start_s: 0.0, stop_s: 40e-9, integration: "rectangular" }],
    delivery: { latency_s: 3e-9, source: "synthetic" },
    storage: { retain_waveforms: false, history: "windowed" },
  };
}

test("signal_catalog_exposes_four_classes_and_port_metadata", () => {
  assert.deepEqual(SIGNAL_KINDS, ["optical", "analog", "digital", "control"]);
  assert.equal(SIGNAL_DEVICE_CATALOG.mixer_beamsplitter.ports.length, 4);
  for (const kind of ["lo_source", "mixer_beamsplitter", "photodiode", "adc", "integrator", "linear_controller", "phase_driver"]) {
    const dev = SIGNAL_DEVICE_CATALOG[kind];
    assert.ok(dev, `missing catalog entry ${kind}`);
    for (const port of dev.ports) {
      assert.equal(typeof port.name, "string");
      assert.ok(["in", "out"].includes(port.direction));
      assert.ok(SIGNAL_KINDS.includes(port.signal));
      assert.equal(typeof port.unit, "string");
    }
  }
  const adc = SIGNAL_DEVICE_CATALOG.adc.ports;
  assert.deepEqual(adc.map((p) => [p.name, p.direction, p.signal, p.unit]), [
    ["in", "in", "analog", "V"],
    ["out", "out", "digital", "code"],
  ]);
  const mixer = SIGNAL_DEVICE_CATALOG.mixer_beamsplitter.ports;
  assert.ok(mixer.some((p) => p.name === "lo" && p.direction === "in" && p.signal === "optical"));
});

test("place_wire_duplicate_undo_redo_and_shape_guard", () => {
  const graph = emptySignalGraph(40e-9);
  let view = createSignalView(graph);
  let res = addSignalDevice(view.graph, "lo_source");
  assert.equal(res.ok, true);
  view = { ...view, graph: res.graph };
  const loId = res.deviceId;
  res = addSignalDevice(view.graph, "mixer_beamsplitter");
  assert.equal(res.ok, true);
  view = { ...view, graph: res.graph };
  const mixId = res.deviceId;
  res = addSignalConnection(view.graph, { instance: loId, port: "out" }, { instance: mixId, port: "lo" });
  assert.equal(res.ok, true);
  view = { ...view, graph: res.graph };
  const connId = res.connectionId;
  // Signal mismatch connections remain as draft so backend validation can
  // highlight both endpoints instead of silently dropping the user's wire.
  res = addSignalConnection(view.graph, { instance: mixId, port: "diff" }, { instance: mixId, port: "lo" });
  assert.equal(res.ok, true);
  view = { ...view, graph: res.graph };
  assert.equal(res.graph.connections.length, 2);
  // Duplicate creates an independent device without copying bindings.
  const dup = duplicateSignalDevice(view.graph, mixId);
  assert.equal(dup.ok, true);
  assert.notEqual(dup.deviceId, mixId);
  assert.equal(dup.graph.devices.length, 3);
  const removed = removeSignalConnection(view.graph, connId);
  assert.equal(removed.ok, true);
  assert.equal(removed.graph.connections.length, 1);
  const deleted = removeSignalDevice(removed.graph, mixId);
  assert.equal(deleted.ok, true);
  assert.ok(deleted.graph.connections.every((c) => c.source[0] !== mixId && c.target[0] !== mixId));
  const param = updateSignalParam(view.graph, mixId, "T", 0.55);
  assert.equal(param.ok, true);
  assert.equal(param.graph.devices.find((d) => d.id === mixId).params.T, 0.55);
  const bad = updateSignalParam(view.graph, mixId, "T", Number.NaN);
  assert.equal(bad.ok, false);
  // Workspace history snapshots include both config and signal graph.
  const design = opticalDesign();
  const config = receiverConfig(false);
  let eng = createEngineeringView(design, config, view.graph);
  const next = updateSignalParam(eng.signalGraph, mixId, "T", 0.6).graph;
  eng = updateWorkspace(eng, { config: eng.config, signalGraph: next });
  assert.equal(eng.history.length, 1);
  const undone = undoConfig(eng);
  assert.equal(undone.signalGraph.devices.find((d) => d.id === mixId).params.T, 0.5);
  const redone = redoConfig(undone);
  assert.equal(redone.signalGraph.devices.find((d) => d.id === mixId).params.T, 0.6);
  const doc = configToProject(design, redone.config, redone.signalGraph);
  assert.equal(doc.schema, "engineering_project_v2");
  assert.equal(doc.engineering.version, "engineering_v2");
  assert.equal(doc.signal_graph.devices.length, 2);
});

test("expand_and_collapse_receiver_chain_preserves_other_receivers", () => {
  const design = opticalDesign();
  const config = receiverConfig(true);
  const graph = emptySignalGraph(40e-9);
  const expanded = expandReceiverChain(graph, config, design, "hd1", {
    windowName: "slot",
    targetInstance: "pm1",
  });
  assert.equal(expanded.ok, true, expanded.error);
  const kinds = expanded.graph.devices.map((d) => d.kind).sort();
  assert.deepEqual(kinds, [
    "adc",
    "differential_amplifier",
    "integrator",
    "linear_controller",
    "linear_filter",
    "lo_source",
    "mixer_beamsplitter",
    "phase_driver",
    "photodiode",
    "photodiode",
    "transimpedance",
  ]);
  assert.equal(expanded.config.version, "engineering_v2");
  assert.equal(expanded.config.receivers.hd1, undefined);
  assert.ok(expanded.config.receivers.hd2, "shortcut hd2 receiver must remain");
  const mixer = expanded.graph.devices.find((d) => d.kind === "mixer_beamsplitter");
  assert.equal(mixer.physical_ref, "hd1");
  const driver = expanded.graph.devices.find((d) => d.kind === "phase_driver");
  const integrator = expanded.graph.devices.find((d) => d.kind === "integrator");
  const adc = expanded.graph.devices.find((d) => d.kind === "adc");
  assert.ok(expanded.graph.connections.some((c) => c.source[0] === adc.id && c.target[0] === integrator.id));
  const binding = expanded.graph.bindings.find((b) => b.device === driver.id);
  assert.deepEqual([binding.physical_instance, binding.physical_port], ["pm1", "theta"]);
  assert.ok(expanded.graph.bindings.some((b) => b.device === mixer.id && b.physical_instance === "hd1"));

  const collapsed = collapseReceiverChain(expanded.graph, expanded.config, design, "hd1");
  assert.equal(collapsed.ok, true, collapsed.error);
  assert.ok(collapsed.config.receivers.hd1);
  assert.equal(collapsed.config.receivers.hd1.beam_splitter.T, 0.5);
  assert.equal(collapsed.config.receivers.hd1.adc.bits, 8);
  assert.equal(collapsed.config.receivers.hd1.unit, "V");
  assert.ok(collapsed.config.receivers.hd2);
  assert.equal(collapsed.graph.devices.length, 0);

  // Window and target selection update the compiled graph deterministically.
  const withWindow = setIntegratorWindow(expanded.graph, integrator.id, {
    name: "inner", start_s: 10e-9, stop_s: 30e-9, integration: "rectangular",
  });
  assert.equal(withWindow.ok, true);
  assert.equal(withWindow.graph.devices.find((d) => d.id === integrator.id).params.windows[0].name, "inner");
  const retargeted = setPhaseDriverTarget(expanded.graph, driver.id, "hd2");
  assert.equal(retargeted.ok, true);
  const b2 = retargeted.graph.bindings.find((b) => b.device === driver.id);
  assert.equal(b2.physical_instance, "hd2");
  const noTarget = setPhaseDriverTarget(retargeted.graph, driver.id, "");
  assert.equal(noTarget.ok, true);
  assert.ok(!noTarget.graph.bindings.some((b) => b.device === driver.id));
  const addBind = addSignalBinding(noTarget.graph, {
    id: "b_extra", device: mixer.id, port: "signal", physical_instance: "hd1", physical_port: "in",
  });
  assert.equal(addBind.ok, true);
  assert.ok(addBind.graph.bindings.some((b) => b.id === "b_extra"));
  assert.equal(addBind.graph.bindings.length, 2);
});

test("expand_and_collapse_preserves_efficiency_and_calibration_declarations", () => {
  const design = opticalDesign();
  const config = JSON.parse(JSON.stringify(receiverConfig(true)));
  const receiver = config.receivers.hd1;
  receiver.source = "calibrated";
  receiver.calibration_version = "cal-v2";
  receiver.reference_plane = "optical_input";
  receiver.note = "lab calibrated receiver";
  receiver.efficiency = {
    value: 0.87,
    already_included_in_optical_path: false,
    assumed_balanced: false,
    assumed_pd_equal: true,
    pd_responsivity: { pd_minus: 2e-8, pd_plus: 2.1e-8 },
    pd_polarity: { pd_minus: 1, pd_plus: -1 },
    source: "measured",
    calibration_version: "cal-v2",
  };
  receiver.pd_minus.source = "measured";
  receiver.pd_minus.calibration_version = "pd-cal-1";
  receiver.pd_minus.reference_plane = "pd_input";
  receiver.pd_minus.bandwidth_hz = 2e8;
  receiver.pd_plus.source = "measured";
  receiver.pd_plus.calibration_version = "pd-cal-2";
  receiver.pd_plus.reference_plane = "pd_output";
  receiver.pd_plus.bandwidth_hz = 3e8;

  const expanded = expandReceiverChain(emptySignalGraph(40e-9), config, design, "hd1", {
    windowName: "slot",
    targetInstance: "pm1",
  });
  assert.equal(expanded.ok, true, expanded.error);
  const mixer = expanded.graph.devices.find((d) => d.kind === "mixer_beamsplitter");
  assert.deepEqual(mixer.efficiency, receiver.efficiency);
  assert.equal(mixer.note, "lab calibrated receiver");
  assert.equal(mixer.source, "calibrated");
  assert.equal(mixer.calibration_version, "cal-v2");
  assert.equal(mixer.reference_plane, "optical_input");
  const pdMinus = expanded.graph.devices.find((d) => d.id === expanded.info.ids.pdm);
  const pdPlus = expanded.graph.devices.find((d) => d.id === expanded.info.ids.pdp);
  assert.ok(pdMinus && pdPlus);
  assert.equal(pdMinus.params.reference_plane, "pd_input");
  assert.equal(pdMinus.params.bandwidth_hz, 2e8);
  assert.equal(pdMinus.source, "measured");
  assert.equal(pdMinus.calibration_version, "pd-cal-1");
  assert.equal(pdPlus.params.reference_plane, "pd_output");
  assert.equal(pdPlus.params.bandwidth_hz, 3e8);
  assert.equal(pdPlus.source, "measured");
  assert.equal(pdPlus.calibration_version, "pd-cal-2");

  const collapsed = collapseReceiverChain(expanded.graph, expanded.config, design, "hd1");
  assert.equal(collapsed.ok, true, collapsed.error);
  const restored = collapsed.config.receivers.hd1;
  assert.deepEqual(restored.efficiency, receiver.efficiency);
  assert.equal(restored.note, "lab calibrated receiver");
  assert.equal(restored.source, "calibrated");
  assert.equal(restored.calibration_version, "cal-v2");
  assert.deepEqual(restored.pd_minus, receiver.pd_minus);
  assert.deepEqual(restored.pd_plus, receiver.pd_plus);

  // Re-expanding the collapsed chain keeps the same calibration declaration.
  const reexpanded = expandReceiverChain(collapsed.graph, collapsed.config, design, "hd1", {
    windowName: "slot",
    targetInstance: "pm1",
  });
  assert.equal(reexpanded.ok, true, reexpanded.error);
  assert.deepEqual(
    reexpanded.graph.devices.find((d) => d.kind === "mixer_beamsplitter").efficiency,
    receiver.efficiency,
  );
});

test("display_conversions_do_not_roundtrip_write_back", () => {
  const design = opticalDesign();
  const graph = addSignalDevice(emptySignalGraph(40e-9), "linear_filter").graph;
  const filter = graph.devices[0];
  assert.equal(formatParamForDisplay("delay_s", 3.000000001e-9), "3.000000001");
  assert.equal(formatParamForDisplay("fc_hz", 123456789.0), "123.456789");
  assert.equal(formatParamForDisplay("wavelength_m", 1.550000001e-6), "1550.000001");
  const parsed = parseParamForDisplay("delay_s", "3.000000001");
  assert.equal(parsed.ok, true);
  assert.equal(parsed.value, 3.000000001e-9);
  assert.equal(parseParamForDisplay("delay_s", "abc").ok, false);
  assert.equal(parseParamForDisplay("delay_s", "").ok, false);
  // Displaying/formatting has no side effect on the stored graph.
  const before = JSON.stringify(graph);
  formatParamForDisplay("fc_hz", filter.params.fc_hz);
  formatParamForDisplay("delay_s", filter.params.delay_s);
  assert.equal(JSON.stringify(graph), before);
  // Only an explicit edit writes back the parsed value.
  const updated = updateSignalParam(graph, filter.id, "delay_s", parsed.value);
  assert.equal(updated.ok, true);
  assert.equal(updated.graph.devices[0].params.delay_s, 3.000000001e-9);
  assert.equal(updated.graph.devices[0].params.fc_hz, filter.params.fc_hz);
  // Engineering config view round-trip keeps stored seconds unchanged.
  const config = receiverConfig(false);
  const eng = createEngineeringView(design, config, updated.graph);
  assert.equal(eng.config.time_base.slot_period_s, 40e-9);
  assert.equal(eng.config.receivers.hd1.electronic.bandwidth_hz, 1e8);
});

test("diagnostic_endpoints_locate_source_target_and_cycle_edges", () => {
  const mismatch = diagnosticEndpoints({
    code: "signal_type_mismatch",
    instance: "mix",
    port: "diff",
    source_instance: "mix",
    source_port: "diff",
    target_instance: "adc",
    target_port: "in",
  });
  assert.deepEqual(mismatch, [
    { instance: "mix", port: "diff" },
    { instance: "adc", port: "in" },
  ]);
  const missing = diagnosticEndpoints({ code: "missing_input", instance: "mix", port: "lo" });
  assert.deepEqual(missing, [{ instance: "mix", port: "lo" }]);
  const cycle = diagnosticEndpoints({
    code: "causal_cycle",
    instance: null,
    path: "signal_graph",
    details: { edges: [["drv", "out", "drv", "in"]], path: ["drv", "drv"] },
  });
  assert.deepEqual(cycle, [
    { instance: "drv", port: "out" },
    { instance: "drv", port: "in" },
  ]);
});

test("timeline_classifies_statuses_locates_and_export_hides_samples", () => {
  const detail = {
    experiment_id: "exp-signal",
    metadata: { engineering: { signal_plan: { window_control_bindings: [] } } },
    branches: [{
      branch: "main",
      branch_id: "b-main",
      commit_id: "commit-123",
      status: {
        engineering: {
          engineering_slot: 3,
          pending_windows: [{
            event_id: "ev-pending",
            channel: "hd1",
            window_name: "slot",
            slot: 2,
            value: 0.4,
            unit: "V",
            valid: true,
            reason: null,
            triggers_control: true,
            available_s: 83e-9,
            measured_s: 80e-9,
            binding_id: "bind-hd1-slot",
            hidden: false,
          }],
          pending_controls_items: [{
            control_id: "ctrl-wait",
            binding_id: "bind-hd1-slot",
            source_event_id: "ev-2",
            source_channel: "hd1",
            source_slot: 2,
            window_name: "slot",
            source_value: 0.4,
            gain: 1.0,
            offset: 0.0,
            value: 0.4,
            policy_version: "policy_v1",
            computed_s: 83e-9,
            available_s: 83e-9,
            delivered_s: 83e-9,
            earliest_effective_s: 83e-9,
            target_slot: 4,
            target_instance: "pm1",
            target_param: "theta",
            status: "scheduled",
          }],
          applied_controls: [{
            control_id: "ctrl-applied",
            binding_id: "bind-hd1-slot",
            source_event_id: "ev-0",
            source_channel: "hd1",
            source_slot: 0,
            window_name: "slot",
            source_value: 0.25,
            gain: 2.0,
            offset: 0.1,
            value: 0.6,
            policy_version: "policy_v1",
            computed_s: 43e-9,
            available_s: 43e-9,
            delivered_s: 43e-9,
            earliest_effective_s: 43e-9,
            target_slot: 2,
            target_instance: "pm1",
            target_param: "theta",
            status: "applied",
            applied_slot: 2,
          }],
          overridden_controls: [{
            control_id: "ctrl-old",
            binding_id: "bind-hd1-slot",
            source_event_id: "ev-0b",
            source_channel: "hd1",
            source_slot: 0,
            window_name: "slot",
            source_value: 0.2,
            gain: 1.0,
            offset: 0.0,
            value: 0.2,
            policy_version: "policy_v1",
            computed_s: 43e-9,
            available_s: 43e-9,
            delivered_s: 43e-9,
            earliest_effective_s: 43e-9,
            target_slot: 2,
            target_instance: "pm1",
            target_param: "theta",
            status: "overridden",
            superseded_by: "ctrl-applied",
          }],
          control_log: [
            { kind: "window_control_scheduled", control_id: "ctrl-applied", binding_id: "bind-hd1-slot", source_event_id: "ev-0", source_channel: "hd1", source_slot: 0, window_name: "slot", source_value: 0.25, gain: 2.0, offset: 0.1, value: 0.6, policy_version: "policy_v1", computed_s: 43e-9, available_s: 43e-9, delivered_s: 43e-9, earliest_effective_s: 43e-9, target_slot: 2, target_instance: "pm1", target_param: "theta", status: "scheduled" },
            { kind: "window_control_applied", control_id: "ctrl-applied", binding_id: "bind-hd1-slot", source_event_id: "ev-0", source_channel: "hd1", source_slot: 0, window_name: "slot", source_value: 0.25, gain: 2.0, offset: 0.1, value: 0.6, policy_version: "policy_v1", computed_s: 43e-9, available_s: 43e-9, delivered_s: 43e-9, earliest_effective_s: 43e-9, target_slot: 2, target_instance: "pm1", target_param: "theta", status: "applied", applied_slot: 2 },
            { kind: "window_control_overridden", control_id: "ctrl-old", source_slot: 0, target_slot: 2, value: 0.2, status: "overridden", superseded_by: "ctrl-applied" },
          ],
          frozen_slot_inputs: { slot: 2, phase_increments: { "pm1.theta": 0.6 } },
          held_phase_increments: { "pm1.theta": 0.6 },
        },
      },
    }],
  };
  const rows = [
    { kind: "window", slot: 0, device: "hd1", valid: true, unit: "V", payload: { detector: "hd1", name: "slot", value: 0.25, valid: true, unit: "V", triggers_control: true, start_s: 0, stop_s: 40e-9, sample_ids: [1, 2], weights: [0.5, 0.5] } },
    { kind: "window", slot: 1, device: "hd1", valid: false, reason: "saturated", unit: "V", payload: { detector: "hd1", name: "slot", value: null, valid: false, reason: "saturated", unit: "V", triggers_control: true, start_s: 0, stop_s: 40e-9 } },
    { kind: "window", slot: 2, device: "hd1", valid: true, unit: "V", payload: { detector: "hd1", name: "slot", value: 0.4, valid: true, unit: "V", triggers_control: true, start_s: 0, stop_s: 40e-9 } },
    { kind: "record", slot: 2, channel: "hd2.out", payload: { instance: "hd2", port: "out", value: 0.123, unit: "V", hidden: false } },
    { kind: "record", slot: 3, channel: "pm1.out", payload: { instance: "pm1", port: "out", value: 0.5, unit: "V" } },
  ];
  const timeline = buildSignalTimeline({
    periodS: 40e-9,
    rows,
    detail,
    branch: "main",
    commitId: "commit-123",
  });
  const statuses = new Set(timeline.instructions.map((item) => item.status));
  assert.ok(statuses.has("applied"));
  assert.ok(statuses.has("waiting"));
  assert.ok(statuses.has("overridden"));
  assert.ok(statuses.has("pending_delivery"));
  assert.ok(statuses.has("invalid"));
  assert.equal(timeline.firstEffectiveSlot, 2);
  const slot0 = timeline.slots.find((s) => s.slot === 0);
  assert.equal(slot0.windows[0].value, 0.25);
  assert.ok(slot0.instructions.some((i) => i.control_id === "ctrl-applied" && i.status === "applied"));
  const slot2 = timeline.slots.find((s) => s.slot === 2);
  assert.equal(slot2.phase.phase_increments["pm1.theta"], 0.6);
  assert.ok(slot2.readouts.some((r) => r.instance === "hd2" && r.value === 0.123));
  const located = locateTimelineInstruction(timeline, "ctrl-applied");
  assert.equal(located.instruction.control_id, "ctrl-applied");
  assert.equal(located.sourceWindow.slot, 0);
  assert.equal(located.sourceWindow.window_name, "slot");
  assert.equal(located.target.instance, "pm1");
  assert.equal(located.target.param, "theta");

  const exported = signalTimelineExport(timeline, {
    experiment_id: "exp-signal",
    branch: "main",
    branch_id: "b-main",
    commit_id: "commit-123",
    setting: "default",
    repeat: 0,
    period_s: 40e-9,
  });
  assert.equal(exported.schema, "signal_timeline_export_v1");
  assert.equal(exported.source.commit_id, "commit-123");
  assert.equal(exported.first_effective_slot, 2);
  const text = JSON.stringify(exported);
  for (const forbidden of ["hidden", "sample_ids", "weights", "ideal_samples", "external_samples", "ideal_samples_by_slot"]) {
    assert.equal(text.includes(`"${forbidden}"`), false, `export leaked ${forbidden}`);
  }
  assert.ok(exported.instructions.some((item) => item.control_id === "ctrl-applied"
    && item.policy_version === "policy_v1" && item.computed_s === 43e-9));
});

test("analysis_window_change_request_uses_exact_seconds", () => {
  const built = buildRecomputeChange({
    changeKind: "window",
    detector: "hd1",
    windows: [{ name: "slot", start_ns: 0, stop_ns: 30, integration: "rectangular" }],
  }, { periodS: 40e-9 });
  assert.equal(built.ok, true);
  assert.equal(built.change.kind, "window");
  assert.equal(built.change.windows[0].name, "slot");
  assert.equal(built.change.windows[0].start_s, 0);
  assert.ok(Math.abs(built.change.windows[0].stop_s - 30e-9) < 1e-22);
});

function dualChainGraph() {
  const graph = emptySignalGraph(40e-9);
  const winA = { name: "win_a", start_s: 0, stop_s: 10e-9, integration: "rectangular" };
  const winAShared = { name: "shared", start_s: 0, stop_s: 20e-9, integration: "rectangular" };
  const winB = { name: "win_b", start_s: 10e-9, stop_s: 30e-9, integration: "rectangular" };
  const winBShared = { name: "shared", start_s: 10e-9, stop_s: 40e-9, integration: "rectangular" };
  graph.devices = [
    { id: "integ_a", kind: "integrator", params: { windows: [winA, winAShared] } },
    { id: "ctrl_a", kind: "linear_controller", params: { gain: 2.0, offset: 0.1 } },
    { id: "drv_a", kind: "phase_driver", params: { delay_s: 0, hold: "slot_hold" } },
    { id: "integ_b", kind: "integrator", params: { windows: [winB, winBShared] } },
    { id: "ctrl_b", kind: "linear_controller", params: { gain: 3.0, offset: 0.2 } },
    { id: "drv_b", kind: "phase_driver", params: { delay_s: 5e-9, hold: "slot_hold" } },
  ];
  graph.connections = [
    { id: "ca1", source: ["integ_a", "out"], target: ["ctrl_a", "in"] },
    { id: "ca2", source: ["ctrl_a", "out"], target: ["drv_a", "in"] },
    { id: "cb1", source: ["integ_b", "out"], target: ["ctrl_b", "in"] },
    { id: "cb2", source: ["ctrl_b", "out"], target: ["drv_b", "in"] },
  ];
  graph.bindings = [
    { id: "b_a", device: "drv_a", port: "out", physical_instance: "pm1", physical_port: "theta" },
    { id: "b_b", device: "drv_b", port: "out", physical_instance: "pm2", physical_port: "theta" },
  ];
  return graph;
}

test("dual_integrator_and_driver_edits_are_selection_scoped_and_duplicate_target_safe", () => {
  const original = dualChainGraph();
  const snapshot = JSON.stringify(original);

  // Multiple chains without explicit selection refuse to guess.
  const ambiguousWindow = setIntegratorWindowBySelection(original, null, {
    name: "shared", start_s: 0, stop_s: 15e-9, integration: "rectangular",
  });
  assert.equal(ambiguousWindow.ok, false);
  assert.ok(ambiguousWindow.error.includes("多个积分器"));
  assert.equal(JSON.stringify(original), snapshot);
  const ambiguousTarget = setPhaseDriverTargetBySelection(original, null, "pm3");
  assert.equal(ambiguousTarget.ok, false);
  assert.ok(ambiguousTarget.error.includes("多个相位驱动器"));
  assert.equal(JSON.stringify(original), snapshot);

  // Select the second chain by stable device id: only integ_b changes.
  const changedWindow = setIntegratorWindowBySelection(original, "integ_b", {
    name: "shared", start_s: 5e-9, stop_s: 35e-9, integration: "rectangular",
  });
  assert.equal(changedWindow.ok, true, changedWindow.error);
  assert.equal(changedWindow.deviceId, "integ_b");
  assert.equal(changedWindow.autoSelected, false);
  const integA = changedWindow.graph.devices.find((d) => d.id === "integ_a");
  const integB = changedWindow.graph.devices.find((d) => d.id === "integ_b");
  assert.deepEqual(integA, original.devices.find((d) => d.id === "integ_a"));
  assert.deepEqual(integB.params.windows, [{
    name: "shared", start_s: 5e-9, stop_s: 35e-9, integration: "rectangular",
  }]);
  assert.deepEqual(changedWindow.graph.bindings, original.bindings);
  assert.deepEqual(changedWindow.graph.connections, original.connections);
  assert.deepEqual(changedWindow.impact.bindings.map((b) => b.binding_id), ["b_b"]);

  // Selection can also target a controller in the chain; driver edit only
  // rewrites drv_b and keeps drv_a binding/fields intact.
  const resolvedDriver = resolveSelectedSignalDevice(original, "ctrl_b", "phase_driver");
  assert.equal(resolvedDriver.ok, true);
  assert.equal(resolvedDriver.device.id, "drv_b");
  const retargeted = setPhaseDriverTargetBySelection(original, "drv_b", "pm3");
  assert.equal(retargeted.ok, true, retargeted.error);
  assert.equal(retargeted.deviceId, "drv_b");
  const drvB = retargeted.graph.devices.find((d) => d.id === "drv_b");
  assert.deepEqual(drvB, original.devices.find((d) => d.id === "drv_b"));
  assert.deepEqual(
    retargeted.graph.bindings.find((b) => b.id === "b_a"),
    original.bindings.find((b) => b.id === "b_a"),
  );
  const bB = retargeted.graph.bindings.find((b) => b.id === "b_b");
  assert.equal(bB.physical_instance, "pm3");
  assert.equal(bB.physical_port, "theta");
  assert.equal(retargeted.graph.bindings.length, 2);

  // Competing write to pm1 is rejected without damaging the draft.
  const draftBefore = JSON.stringify(retargeted.graph);
  const duplicate = setPhaseDriverTargetBySelection(retargeted.graph, "drv_b", "pm1");
  assert.equal(duplicate.ok, false);
  assert.equal(duplicate.code, "duplicate_control_target");
  assert.ok(duplicate.error.includes("pm1.theta"));
  assert.equal(JSON.stringify(duplicate.graph), draftBefore);
  const unchangedB = duplicate.graph.bindings.find((b) => b.id === "b_b");
  assert.equal(unchangedB.physical_instance, "pm3");

  // Clearing only removes drv_b's binding; drv_a's binding survives.
  const cleared = setPhaseDriverTargetBySelection(retargeted.graph, "drv_b", "");
  assert.equal(cleared.ok, true);
  assert.deepEqual(cleared.graph.bindings.map((b) => b.id), ["b_a"]);

  // A shared integrator reports both downstream targets and drivers.
  const shared = dualChainGraph();
  shared.devices = shared.devices.filter((d) => d.id !== "integ_b");
  shared.connections = shared.connections.filter((c) => !c.id.startsWith("cb"));
  shared.connections.push(
    { id: "c_shared_a", source: ["integ_a", "out"], target: ["ctrl_a", "in"] },
  );
  shared.devices.push(
    { id: "ctrl_c", kind: "linear_controller", params: { gain: 4.0, offset: 0.0 } },
    { id: "drv_c", kind: "phase_driver", params: { delay_s: 0, hold: "slot_hold" } },
  );
  shared.connections.push(
    { id: "c_shared_b1", source: ["integ_a", "out"], target: ["ctrl_c", "in"] },
    { id: "c_shared_b2", source: ["ctrl_c", "out"], target: ["drv_c", "in"] },
  );
  shared.bindings.push({
    id: "b_c", device: "drv_c", port: "out", physical_instance: "pm4", physical_port: "theta",
  });
  const impact = integratorImpactList(shared, "integ_a");
  assert.equal(impact.ok, true);
  assert.deepEqual(
    impact.bindings.map((b) => [b.binding_id, b.target]).sort(),
    [["b_a", "pm1.theta"], ["b_c", "pm4.theta"]],
  );
  // Editing one driver on the shared integrator leaves the other target.
  const sharedRetarget = setPhaseDriverTargetBySelection(shared, "drv_c", "pm5");
  assert.equal(sharedRetarget.ok, true);
  assert.equal(
    sharedRetarget.graph.bindings.find((b) => b.id === "b_a").physical_instance,
    "pm1",
  );
  assert.equal(
    sharedRetarget.graph.bindings.find((b) => b.id === "b_c").physical_instance,
    "pm5",
  );
});
