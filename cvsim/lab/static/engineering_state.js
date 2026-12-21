/* P5 C2 — pure engineering configuration state, unit conversion and guards.
   No DOM, no fetch and no physical recomputation; only config edits backed by
   the Lab API preview/validation response. */
"use strict";

export const UNIT_SCALE = Object.freeze({
  time_s_per_ns: 1e-9,
  time_ns_per_s: 1e9,
  power_w_per_mw: 1e-3,
  power_mw_per_w: 1e3,
  freq_hz_per_mhz: 1e6,
  freq_mhz_per_hz: 1e-6,
  wavelength_m_per_nm: 1e-9,
  wavelength_nm_per_m: 1e9,
});

export function nsToS(ns) { return Number(ns) * UNIT_SCALE.time_s_per_ns; }
export function sToNs(s) { return Number(s) * UNIT_SCALE.time_ns_per_s; }
export function mWToW(mw) { return Number(mw) * UNIT_SCALE.power_w_per_mw; }
export function wToMW(w) { return Number(w) * UNIT_SCALE.power_mw_per_w; }
export function MHzToHz(mhz) { return Number(mhz) * UNIT_SCALE.freq_hz_per_mhz; }
export function HzToMHz(hz) { return Number(hz) * UNIT_SCALE.freq_mhz_per_hz; }
export function nmToM(nm) { return Number(nm) * UNIT_SCALE.wavelength_m_per_nm; }
export function mToNm(m) { return Number(m) * UNIT_SCALE.wavelength_nm_per_m; }

export function cloneConfig(config) {
  return JSON.parse(JSON.stringify(config || {}));
}

export function defaultReceiverChain(periodS) {
  return {
    beam_splitter: { T: 0.5, phi: 0.0, port_order: "signal_to_diff" },
    pd_minus: { responsivity_a_per_w: 1.0, polarity: 1, reference_plane: "pd_output", source: "synthetic" },
    pd_plus: { responsivity_a_per_w: 1.0, polarity: 1, reference_plane: "pd_output", source: "synthetic" },
    electronic: { transimpedance_ohm: 1000.0, bandwidth_hz: 1e8 },
    efficiency: {
      value: 0.95,
      already_included_in_optical_path: false,
      assumed_balanced: true,
      assumed_pd_equal: true,
      source: "synthetic",
    },
    reference_plane: "optical_input",
    unit: "normalized_quadrature",
    calibration_version: "synthetic-v1",
    source: "synthetic",
  };
}

export function defaultEngineeringConfig(design) {
  const network = design?.network || design || {};
  const period = Number(network.clock_period_s ?? 40e-9);
  const instances = Array.isArray(network.instances) ? network.instances : [];
  const delays = {};
  const receivers = {};
  for (const inst of instances) {
    if (!inst || !inst.id) continue;
    if (inst.kind === "delay") {
      delays[inst.id] = {
        nominal_slots: Math.max(0, Math.trunc(Number(inst.params?.d ?? 1))),
        deviation_s: 0.0,
        unit: "s",
        source: "synthetic",
        reference_plane: "delay_out",
        version: "v1",
      };
    }
    if (inst.kind === "homodyne") {
      receivers[inst.id] = defaultReceiverChain(period);
    }
  }
  return {
    version: "engineering_v1",
    time_base: {
      slot_period_s: period,
      sample_rate_hz: 1e9,
      source: "synthetic",
      version: "clock_v1",
    },
    delays,
    lo: {
      power_w: 1e-3,
      wavelength_m: 1.55e-6,
      phase: 0.0,
      matched: true,
      source: "synthetic",
      reference_plane: "optical_input",
    },
    receivers,
    windows: [
      { name: "slot", start_s: 0.0, stop_s: period, integration: "rectangular" },
    ],
    delivery: { latency_s: 3e-9, source: "synthetic" },
    storage: { retain_waveforms: false, history: "windowed" },
  };
}

export function deviceOptions(design) {
  const instances = design?.network?.instances || design?.instances || [];
  return instances
    .filter((inst) => inst && (inst.kind === "delay" || inst.kind === "homodyne"))
    .map((inst) => ({
      id: inst.id,
      kind: inst.kind,
      label: `${inst.id} · ${inst.kind === "delay" ? "延时线" : "零差接收链"}`,
      params: { ...(inst.params || {}) },
    }));
}

export function delaySummary(config, delayId, design) {
  const item = config?.delays?.[delayId];
  if (!item) return null;
  const period = Number(config?.time_base?.slot_period_s ?? design?.network?.clock_period_s ?? 40e-9);
  const nominalSlots = Number(item.nominal_slots ?? 0);
  const deviationS = Number(item.deviation_s ?? 0);
  const totalS = nominalSlots * period + deviationS;
  return {
    id: delayId,
    nominal_slots: nominalSlots,
    deviation_ns: sToNs(deviationS),
    total_ns: sToNs(totalS),
    period_ns: sToNs(period),
    source: item.source || "synthetic",
    reference_plane: item.reference_plane || "delay_out",
    unsupported_reason:
      totalS < 0
        ? "物理延时为负，后端会拒绝"
        : null,
  };
}

export function receiverFormValues(config, receiverId, design) {
  const chain = config?.receivers?.[receiverId];
  if (!chain) return null;
  const adc = chain.adc || null;
  const eff = chain.efficiency || null;
  return {
    receiver_id: receiverId,
    bs_t: Number(chain.beam_splitter?.T ?? 0.5),
    bs_phi: Number(chain.beam_splitter?.phi ?? 0),
    bs_port_order: chain.beam_splitter?.port_order || "signal_to_diff",
    pd_minus_r: chain.pd_minus?.responsivity_a_per_w ?? null,
    pd_plus_r: chain.pd_plus?.responsivity_a_per_w ?? null,
    pd_minus_polarity: chain.pd_minus?.polarity ?? 1,
    pd_plus_polarity: chain.pd_plus?.polarity ?? 1,
    tia_ohm: chain.electronic?.transimpedance_ohm ?? null,
    bandwidth_mhz: chain.electronic?.bandwidth_hz != null ? HzToMHz(chain.electronic.bandwidth_hz) : null,
    unit: chain.unit || "normalized_quadrature",
    reference_plane: chain.reference_plane || "optical_input",
    calibration_version: chain.calibration_version || "v0",
    adc_enabled: Boolean(adc),
    adc_bits: adc?.bits ?? 12,
    adc_vmin: adc?.vmin ?? -1.0,
    adc_vmax: adc?.vmax ?? 1.0,
    adc_saturation: adc?.saturation ?? true,
    adc_encoding: adc?.encoding || "synthetic_equal_width",
    efficiency_value: eff?.value ?? null,
    efficiency_already_included: Boolean(eff?.already_included_in_optical_path),
    efficiency_assumed_balanced: eff?.assumed_balanced ?? true,
    efficiency_assumed_pd_equal: eff?.assumed_pd_equal ?? true,
    lo_power_mw: wToMW(config?.lo?.power_w ?? 0),
    lo_wavelength_nm: config?.lo?.wavelength_m != null ? mToNm(config.lo.wavelength_m) : null,
    lo_phase: config?.lo?.phase ?? 0,
    lo_matched: config?.lo?.matched !== false,
  };
}

export function patchReceiver(config, receiverId, patch) {
  const next = cloneConfig(config);
  next.receivers = next.receivers || {};
  const chain = next.receivers[receiverId] || defaultReceiverChain(next.time_base?.slot_period_s ?? 40e-9);
  next.receivers[receiverId] = chain;
  if (patch.beam_splitter) chain.beam_splitter = { ...(chain.beam_splitter || {}), ...patch.beam_splitter };
  if (patch.pd_minus) chain.pd_minus = { ...(chain.pd_minus || {}), ...patch.pd_minus };
  if (patch.pd_plus) chain.pd_plus = { ...(chain.pd_plus || {}), ...patch.pd_plus };
  if (patch.electronic) chain.electronic = { ...(chain.electronic || {}), ...patch.electronic };
  if (patch.efficiency !== undefined) {
    if (patch.efficiency === null) delete chain.efficiency;
    else chain.efficiency = { ...(chain.efficiency || {}), ...patch.efficiency };
  }
  if (patch.adc !== undefined) {
    if (patch.adc === null) delete chain.adc;
    else chain.adc = { ...(chain.adc || {}), ...patch.adc };
  }
  for (const key of ["unit", "reference_plane", "calibration_version", "source"]) {
    if (patch[key] !== undefined) chain[key] = patch[key];
  }
  return next;
}

export function patchAdc(config, receiverId, adc) {
  // ADC codes represent volts: enabling the ADC switches the chain output
  // unit to V so the backend's voltage-calibration check sees a valid chain.
  const next = cloneConfig(config);
  next.receivers = next.receivers || {};
  const chain = next.receivers[receiverId] || defaultReceiverChain(next.time_base?.slot_period_s ?? 40e-9);
  next.receivers[receiverId] = chain;
  if (adc === null) {
    delete chain.adc;
  } else {
    chain.adc = { ...(chain.adc || {}), ...adc };
    chain.unit = "V";
  }
  return next;
}

export function patchLo(config, patch) {
  const next = cloneConfig(config);
  next.lo = { ...(next.lo || {}), ...patch };
  return next;
}

export function patchDelay(config, delayId, patch) {
  const next = cloneConfig(config);
  next.delays = next.delays || {};
  next.delays[delayId] = { ...(next.delays[delayId] || { nominal_slots: 0, unit: "s" }), ...patch };
  return next;
}

export function patchStorage(config, patch) {
  const next = cloneConfig(config);
  next.storage = { ...(next.storage || {}), ...patch };
  return next;
}

function snapshotFor(view) {
  return {
    config: cloneConfig(view.config),
    signalGraph: view.signalGraph ? cloneConfig(view.signalGraph) : null,
  };
}

function restoreSnapshot(snapshot) {
  if (snapshot && typeof snapshot === "object" && snapshot.config && typeof snapshot.config === "object") {
    return {
      config: cloneConfig(snapshot.config),
      signalGraph: snapshot.signalGraph ? cloneConfig(snapshot.signalGraph) : null,
    };
  }
  return { config: cloneConfig(snapshot), signalGraph: undefined };
}

/** Editable view with separate engineering undo/redo stacks. */
export function createEngineeringView(design, config = null, signalGraph = null) {
  const resolved = config ? cloneConfig(config) : defaultEngineeringConfig(design);
  const devices = deviceOptions(design);
  const first = devices[0]?.id || null;
  return {
    config: resolved,
    signalGraph: signalGraph ? cloneConfig(signalGraph) : null,
    designSignature: JSON.stringify(design?.network?.instances || []),
    selectedId: first,
    history: [],
    redoStack: [],
    preview: null,
    previewToken: null,
    previewError: null,
    validationState: "dirty",
    activeToken: null,
    lastExperiment: null,
    lastBranch: null,
  };
}

export function updateConfig(view, nextConfig, { pushHistory = true, selectedId = undefined } = {}) {
  if (!view) return view;
  const next = {
    ...view,
    config: cloneConfig(nextConfig),
    validationState: "dirty",
    preview: null,
    previewError: null,
  };
  if (pushHistory) {
    next.history = [...view.history, snapshotFor(view)].slice(-80);
  }
  next.redoStack = pushHistory ? [] : [...view.redoStack];
  if (selectedId !== undefined) next.selectedId = selectedId;
  return next;
}

/** Replace the signal graph while sharing the same undo/redo stack as config. */
export function updateSignalGraph(view, nextGraph, { pushHistory = true } = {}) {
  if (!view) return view;
  const next = {
    ...view,
    signalGraph: nextGraph ? cloneConfig(nextGraph) : null,
    validationState: "dirty",
    preview: null,
    previewError: null,
  };
  if (pushHistory) next.history = [...view.history, snapshotFor(view)].slice(-80);
  next.redoStack = pushHistory ? [] : [...view.redoStack];
  return next;
}

/** Atomically update engineering config and/or signal graph with one history entry. */
export function updateWorkspace(view, patch = {}, { pushHistory = true } = {}) {
  if (!view) return view;
  const next = {
    ...view,
    config: patch.config !== undefined ? cloneConfig(patch.config) : view.config,
    signalGraph: patch.signalGraph !== undefined
      ? (patch.signalGraph ? cloneConfig(patch.signalGraph) : null)
      : (view.signalGraph || null),
    validationState: "dirty",
    preview: null,
    previewError: null,
  };
  if (pushHistory) next.history = [...view.history, snapshotFor(view)].slice(-80);
  next.redoStack = pushHistory ? [] : [...view.redoStack];
  return next;
}

export function undoConfig(view) {
  if (!view || view.history.length === 0) return view;
  const previous = restoreSnapshot(view.history[view.history.length - 1]);
  return {
    ...view,
    config: previous.config,
    signalGraph: previous.signalGraph !== undefined ? previous.signalGraph : (view.signalGraph || null),
    history: view.history.slice(0, -1),
    redoStack: [...view.redoStack, snapshotFor(view)].slice(-80),
    validationState: "dirty",
    preview: null,
    previewError: null,
  };
}

export function redoConfig(view) {
  if (!view || view.redoStack.length === 0) return view;
  const restored = restoreSnapshot(view.redoStack[view.redoStack.length - 1]);
  return {
    ...view,
    config: restored.config,
    signalGraph: restored.signalGraph !== undefined ? restored.signalGraph : (view.signalGraph || null),
    history: [...view.history, snapshotFor(view)].slice(-80),
    redoStack: view.redoStack.slice(0, -1),
    validationState: "dirty",
    preview: null,
    previewError: null,
  };
}

export function selectDevice(view, deviceId) {
  if (!view) return view;
  return { ...view, selectedId: deviceId };
}

export const SIGNAL_KINDS = Object.freeze(["optical", "analog", "digital", "control"]);
export const SIGNAL_GRAPH_VERSION = "signal_graph_v1";
export const ENGINEERING_PROJECT_SCHEMA_V1 = "engineering_project_v1";
export const ENGINEERING_PROJECT_SCHEMA_V2 = "engineering_project_v2";

export function hasActiveSignalGraph(graph) {
  return Boolean(graph && Array.isArray(graph.devices) && graph.devices.length > 0);
}

export function effectiveEngineeringConfig(config, signalGraph = null) {
  const next = cloneConfig(config || {});
  if (hasActiveSignalGraph(signalGraph)) next.version = "engineering_v2";
  return next;
}

export function configToProject(design, config, signalGraph = null) {
  if (signalGraph) {
    const engineering = cloneConfig(config);
    engineering.version = "engineering_v2";
    return {
      schema: ENGINEERING_PROJECT_SCHEMA_V2,
      project: JSON.parse(JSON.stringify(design)),
      engineering,
      signal_graph: cloneConfig(signalGraph),
    };
  }
  return {
    schema: ENGINEERING_PROJECT_SCHEMA_V1,
    project: JSON.parse(JSON.stringify(design)),
    engineering: cloneConfig(config),
  };
}

export function configFromProject(document) {
  if (!document || typeof document !== "object") return null;
  if (
    document.schema !== ENGINEERING_PROJECT_SCHEMA_V1 &&
    document.schema !== ENGINEERING_PROJECT_SCHEMA_V2
  ) {
    return null;
  }
  if (!document.engineering || typeof document.engineering !== "object") return null;
  return cloneConfig(document.engineering);
}

export function signalGraphFromProject(document) {
  if (!document || document.schema !== ENGINEERING_PROJECT_SCHEMA_V2) return null;
  if (!document.signal_graph || typeof document.signal_graph !== "object") return null;
  return cloneConfig(document.signal_graph);
}

/** Pure structural checks for a signal graph draft; physics lives in Python. */
export function validateSignalGraphShape(graph) {
  const errors = [];
  if (!graph || typeof graph !== "object") {
    return { valid: false, errors: ["signal_graph 必须是对象"] };
  }
  if (graph.version !== SIGNAL_GRAPH_VERSION) {
    errors.push(`未知信号图版本 ${String(graph.version)}`);
  }
  const devices = Array.isArray(graph.devices) ? graph.devices : [];
  const ids = new Set();
  for (const dev of devices) {
    if (!dev || typeof dev.id !== "string" || !dev.id) {
      errors.push("器件缺少稳定 ID");
      continue;
    }
    if (ids.has(dev.id)) errors.push(`重复的器件 ID ${dev.id}`);
    ids.add(dev.id);
    if (dev.params && typeof dev.params === "object") {
      for (const [name, value] of Object.entries(dev.params)) {
        if (typeof value === "boolean" && name !== "saturation" && name !== "sub_slot") {
          errors.push(`${dev.id}.params.${name} 不能使用布尔值冒充数值`);
        } else if (typeof value === "number" && !Number.isFinite(value)) {
          errors.push(`${dev.id}.params.${name} 必须是有限数值`);
        }
      }
    }
    if (typeof dev.params?.delay_s === "number" && dev.params.delay_s < 0) {
      errors.push(`${dev.id}.params.delay_s 不能为负`);
    }
  }
  const connections = Array.isArray(graph.connections) ? graph.connections : [];
  const connIds = new Set();
  for (const conn of connections) {
    if (!conn || typeof conn.id !== "string" || !conn.id) {
      errors.push("连线缺少 ID");
      continue;
    }
    if (connIds.has(conn.id)) errors.push(`重复的连线 ID ${conn.id}`);
    connIds.add(conn.id);
    for (const key of ["source", "target"]) {
      const end = conn[key];
      if (!Array.isArray(end) || end.length !== 2 || !ids.has(end[0])) {
        errors.push(`连线 ${conn.id}.${key} 引用了不存在的实例`);
      }
    }
  }
  const bindings = Array.isArray(graph.bindings) ? graph.bindings : [];
  const bindIds = new Set();
  for (const binding of bindings) {
    if (!binding || typeof binding.id !== "string" || !binding.id) {
      errors.push("外部绑定缺少 ID");
      continue;
    }
    if (bindIds.has(binding.id)) errors.push(`重复的外部绑定 ID ${binding.id}`);
    bindIds.add(binding.id);
    if (!ids.has(binding.device)) errors.push(`外部绑定 ${binding.id} 引用了不存在的器件`);
    if (!binding.physical_instance || !binding.physical_port) {
      errors.push(`外部绑定 ${binding.id} 缺少物理叶引用`);
    }
  }
  return { valid: errors.length === 0, errors };
}

export function configFingerprint(config) {
  const text = JSON.stringify(config || {});
  let hash = 2166136261;
  for (let i = 0; i < text.length; i += 1) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `cfg-${(hash >>> 0).toString(16)}`;
}

/** Accept a validation/preview response only if it matches the active token. */
export function acceptPreview(view, token, response) {
  if (!view) return { accepted: false, reason: "no_view", view };
  if (!token || view.activeToken !== token) {
    return { accepted: false, reason: "late_result", view };
  }
  return {
    accepted: true,
    reason: null,
    view: {
      ...view,
      preview: response || null,
      previewToken: token,
      previewError: response?.error || null,
      validationState: response?.can_run ? "valid" : "review",
    },
  };
}

export function setPreviewError(view, token, message) {
  if (!view || view.activeToken !== token) {
    return { accepted: false, reason: "late_result", view };
  }
  return {
    accepted: true,
    reason: null,
    view: {
      ...view,
      preview: null,
      previewError: { code: "request_failed", message: String(message || "校验请求失败") },
      validationState: "error",
    },
  };
}

/** Ignore command/result responses belonging to another experiment/branch. */
export function acceptBranchResult(view, request, response) {
  if (!view) return { accepted: false, reason: "no_view", view };
  if (!request || !response) return { accepted: false, reason: "missing_request", view };
  if (request.experimentId && response.experiment_id && response.experiment_id !== request.experimentId) {
    return { accepted: false, reason: "stale_experiment", view };
  }
  if (request.branch && response.branch && response.branch !== request.branch) {
    return { accepted: false, reason: "stale_branch", view };
  }
  if (request.token && response.token && request.token !== response.token) {
    return { accepted: false, reason: "late_response_other_branch", view };
  }
  return { accepted: true, reason: null, view: { ...view, lastBranchResult: response } };
}

export function engineeringDiagnostics(view) {
  const preview = view?.preview || null;
  const err = preview?.error || view?.previewError || null;
  const out = [];
  const seen = new Set();
  const add = (diag) => {
    if (!diag || typeof diag !== "object") return;
    const key = [diag.code, diag.message, diag.source_instance, diag.source_port, diag.target_instance, diag.target_port, diag.instance, diag.port].join("|");
    if (seen.has(key)) return;
    seen.add(key);
    out.push(diag);
  };
  for (const d of Array.isArray(preview?.diagnostics) ? preview.diagnostics : []) add(d);
  for (const d of Array.isArray(err?.diagnostics) ? err.diagnostics : []) add(d);
  for (const d of Array.isArray(view?.previewError?.diagnostics) ? view.previewError.diagnostics : []) add(d);
  return out;
}

export function describeEngineeringView(view) {
  if (!view) {
    return {
      model: "未检查", source: "-", domain: "-", review: [], missing: [],
      capabilities: {}, canRun: false, diagnostics: [], signalPlan: null, signalCapabilities: {},
    };
  }
  const preview = view.preview;
  const eng = preview?.engineering || null;
  const err = preview?.error || view.previewError || null;
  const review = [];
  const missing = [];
  const diagnostics = engineeringDiagnostics(view);
  for (const d of diagnostics) {
    if (d.code === "calibration_review_required") review.push(d.message || "标定待复核");
    else if (d.code === "missing_field" || d.code === "unknown_pd_current") missing.push(d.message || d.code);
  }
  if (err && !review.length && err.code === "calibration_review_required") {
    review.push(err.message || "标定待复核");
  }
  const channels = eng?.channels || {};
  const modelLines = Object.entries(channels).map(([id, ch]) => `${id}: ${ch.model || "未解析"} · ${ch.unit || "-"} · ${ch.calibration_status || "-"}`);
  const source = eng?.assumptions?.find((item) => String(item).includes("合成")) || eng?.assumptions?.[0] || "-";
  const domain = eng?.delay_schedule?.assumptions?.join("；") || eng?.assumptions?.slice(1).join("；") || "-";
  const signalCapabilities = preview?.signal_capabilities || eng?.signal_capabilities || {};
  const capabilities = { ...(eng?.capabilities || {}), ...(signalCapabilities || {}) };
  const canRun = Boolean(preview?.can_run) && !err;
  return {
    model: modelLines.length ? modelLines.join(" | ") : "未检查",
    source,
    domain,
    review,
    missing,
    diagnostics,
    capabilities,
    signalCapabilities,
    signalPlan: preview?.signal_plan || eng?.signal_plan || null,
    canRun,
    fingerprint: eng?.plan_fingerprint || null,
    configHash: eng?.config_hash || null,
    budget: eng?.budget || null,
    channels,
    raw: eng,
  };
}

export function capabilityRows(capabilities) {
  return Object.entries(capabilities || {}).map(([name, info]) => ({
    name,
    available: Boolean(info?.available),
    reason: info?.reason || (info?.available ? "可用" : "不可用"),
    label: info?.available ? "可用" : "不可用",
  }));
}

export function gateActions(view) {
  const summary = describeEngineeringView(view);
  const validating = view?.validationState === "validating";
  return {
    canValidate: Boolean(view) && !validating,
    canCreate: Boolean(view) && summary.canRun,
    canRun: Boolean(view) && summary.canRun,
    reasons: [
      ...(view?.validationState === "dirty" ? ["配置已修改，需重新校验"] : []),
      ...(validating ? ["正在校验"] : []),
      ...summary.review,
      ...summary.missing,
      ...(view?.previewError && !summary.review.length && !summary.missing.length
        ? [view.previewError.message || "校验失败"]
        : []),
    ],
  };
}

/** Side-by-side ideal (raw TDM) and engineering rows without physics math. */
export function compareIdealAndEngineering(rows) {
  const groups = { ideal: [], engineering: [], window: [] };
  for (const row of rows || []) {
    if (row.kind === "window") groups.window.push(row);
    else if (row.channel === "hd.eng" || String(row.channel || "").endsWith(".eng")) groups.engineering.push(row);
    else if (row.kind === "record") groups.ideal.push(row);
  }
  return {
    idealCount: groups.ideal.length,
    engineeringCount: groups.engineering.length,
    windowCount: groups.window.length,
    ideal: groups.ideal,
    engineering: groups.engineering,
    windows: groups.window,
    note: "并列展示后端已提交的理想与工程读数；前端不重算物理量。",
  };
}
