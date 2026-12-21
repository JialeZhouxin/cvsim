/* P3A A4–A6 — free optical network workbench controller.
   All design mutations go through network_graph.js; this module wires the
   palette, SVG canvas, inspector, validation, jobs and result views to the
   Lab HTTP API.  No external URLs, no build step, no framework. */
"use strict";

import {
  blankDesign,
  applyEdit,
  checkConnection,
  copySelection,
} from "./network_graph.js";
import {
  parseParam,
  formatParam,
  parseLossDb,
  formatLossDb,
} from "./network_params.js";
import {
  acceptUpdate,
  summarizeWindow,
  summarizeProgress,
  slotTimeLabel,
} from "./network_results.js";
import { initNetworkCanvas } from "./network_canvas.js";
import {
  addDefinitionParameter,
  applyScopedEdit,
  checkUpgradeImpact,
  cloneSelection,
  deriveLocalDefinitionVersion,
  findDefinition,
  isV2Project,
  normalizeProject,
  scopeDefinitionView,
  unwrapComponent as unwrapProjectComponent,
  updateInstanceModel,
  updateInstanceParam,
  upgradeInstance,
  wrapSelection,
} from "./network_hierarchy.js";
import { renderComponentPanel } from "./network_component_panel.js";
import { initExperimentPanel } from "./experiment_panel.js";
import { initEngineeringPanel } from "./engineering_panel.js";
import { initSignalPanel } from "./signal_panel.js";
import { createSeqGuard, makeRefCountedBusy, requestLab } from "./request.js";

const POLL_MS = 120;
const MAX_FETCH_PAGES = 40;

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "dataset") {
      for (const [k, v] of Object.entries(value)) node.dataset[k] = String(v);
    } else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value === true) {
      node.setAttribute(key, "");
    } else {
      node.setAttribute(key, String(value));
    }
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function deepEqual(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

function createHistory(max = 50) {
  const stack = [];
  const redoStack = [];
  return {
    push(state) {
      stack.push(state);
      if (stack.length > max) stack.shift();
      redoStack.length = 0;
    },
    undo(current) {
      if (!stack.length) return null;
      redoStack.push(current);
      return stack.pop();
    },
    redo(current) {
      if (!redoStack.length) return null;
      stack.push(current);
      return redoStack.pop();
    },
    clear() { stack.length = 0; redoStack.length = 0; },
    canUndo: () => stack.length > 0,
    canRedo: () => redoStack.length > 0,
  };
}

const state = {
  schema: null,
  catalog: null,
  devices: {},
  clockPeriodS: 40e-9,
  design: blankDesign(),
  history: createHistory(80),
  selection: new Set(),
  pendingPort: null,
  diagnostic: null,
  dirty: false,
  titleSnapshot: null,
  copyNotice: null,
  validation: {
    pending: false,
    body: null,
    error: null,
    checked: false,
  },
  activeJob: null,
  runError: null,
  jobToken: 0,
  submitting: false,
  settingsError: null,
  scope: null,
  rootProject: null,
  componentNotice: null,
};

let dom = {};
let canvas = null;
let experimentPanel = null;
let engineeringPanel = null;
let signalPanel = null;
const validationGuard = createSeqGuard();
const runGuard = createSeqGuard();
let validateTimer = null;
let validationBusy = makeRefCountedBusy(() => {});

function devicesList() {
  return Object.values(state.devices || {});
}

function deviceForInstance(inst, design = state.design) {
  if (!inst) return null;
  if (inst.kind !== "component") return state.devices[inst.kind] || null;
  let project = design;
  if (!project || project.schema !== "optical_network_v2") {
    project = state.rootProject || state.design;
  }
  const def = isV2Project(project)
    ? findDefinition(project, inst.definition_id, inst.definition_version)
    : null;
  if (!def) return null;
  return {
    label: `${def.definition_id}@${def.version}`,
    component: true,
    ports: (def.ports || []).map((port) => ({
      ...port,
      basis_required: port.signal === "optical",
    })),
    params: {},
  };
}

function measurementInstances() {
  return state.design.network.instances.filter((inst) => {
    const dev = deviceForInstance(inst);
    return dev?.ports?.some((p) => p.signal === "classical" && p.direction === "out");
  });
}

function defaultMeasurementPort(instanceId) {
  const inst = state.design.network.instances.find((item) => item.id === instanceId);
  const dev = deviceForInstance(inst);
  const out = (dev?.ports || []).find((p) => p.signal === "classical" && p.direction === "out");
  return out?.name || "out";
}

function instanceLabel(id) {
  const node = state.design.layout.nodes?.[id];
  if (node?.name && node.name !== id) return `${node.name} (${id})`;
  return id;
}

function semanticDesign(design = state.design) {
  if (design && design.schema === "optical_network_v2") {
    return {
      schema: design.schema,
      network: design.network,
      observations: design.observations,
      definitions: design.definitions || [],
    };
  }
  return {
    network: design.network,
    observations: design.observations,
  };
}

function currentSemanticTarget() {
  return state.scope ? state.rootProject : state.design;
}

function setStatus(message, kind = "") {
  if (!dom.status) return;
  dom.status.textContent = message;
  dom.status.className = `status${kind ? ` status--${kind}` : ""}`;
}

function scheduleValidate(delay = 180) {
  if (validateTimer) clearTimeout(validateTimer);
  validateTimer = setTimeout(() => {
    validateTimer = null;
    runValidate();
  }, delay);
}

function makeDiagnosticButton(diag) {
  const label = diag.instance
    ? `${diag.instance}${diag.port ? `.${diag.port}` : ""}`
    : (diag.path || diag.connection_id || "design");
  const text = `${diag.code}: ${diag.message}` + (label ? ` [${label}]` : "");
  const item = h("button", {
    type: "button",
    class: "diagnostic",
    "data-code": diag.code,
    "data-instance": diag.instance || "",
    "data-port": diag.port || "",
    "data-path": diag.path || "",
    "data-connection-id": diag.connection_id || "",
    title: "点击定位到器件/端口",
  }, text);
  item.addEventListener("click", () => {
    state.diagnostic = diag;
    if (diag.instance && state.design.network.instances.some((i) => i.id === diag.instance)) {
      state.selection = new Set([diag.instance]);
      state.pendingPort = null;
      renderInspector();
    } else if (diag.connection_id) {
      state.selection = new Set([`wire:${diag.connection_id}`]);
      renderInspector();
    }
    canvas?.render();
    setStatus(`已定位：${label || diag.code}`, "warn");
  });
  return item;
}

function renderErrorBlock(err, container) {
  container.replaceChildren();
  if (!err) return;
  const detail = err.detail && typeof err.detail === "object" ? err.detail : null;
  if (detail) {
    container.append(h("p", { class: "error-title" }, detail.message || detail.code || "请求失败"));
    if (detail.code) container.append(h("p", { class: "hint mono" }, `code: ${detail.code}`));
    const diags = Array.isArray(detail.diagnostics) ? detail.diagnostics : [];
    if (diags.length) {
      const list = h("div", { class: "diagnostics" });
      for (const diag of diags) list.append(makeDiagnosticButton(diag));
      container.append(list);
    }
    if (detail.suggestion) container.append(h("p", { class: "hint" }, `建议：${detail.suggestion}`));
    if (detail.details && typeof detail.details === "object") {
      const details = detail.details;
      if (details.required_bytes !== undefined) {
        container.append(h("p", { class: "hint mono" },
          `预算 ${details.budget_bytes} 字节，预估 ${details.estimated_peak_bytes} + 预留 ${details.app_reserve_bytes} = ${details.required_bytes} 字节`));
      }
      if (details.path && typeof details.path === "string") {
        container.append(h("p", { class: "hint mono" }, `回路：${details.path}`));
      }
    }
  } else if (err.kind === "network") {
    container.append(h("p", { class: "error-title" }, `网络错误：${err.detail || "无法连接服务"}`));
  } else {
    container.append(h("p", { class: "error-title" }, String(err.detail || err.message || "请求失败")));
  }
}

function renderPalette() {
  if (!dom.palette) return;
  dom.palette.replaceChildren();
  const groups = [
    ["source", "光源"],
    ["forward", "前向器件"],
    ["sink", "输出端"],
  ];
  for (const [direction, title] of groups) {
    const items = Object.entries(state.devices || {})
      .filter(([, dev]) => dev.direction === direction)
      .map(([kind, dev]) => ({ kind, dev }));
    if (!items.length) continue;
    const group = h("div", { class: "palette__group" },
      h("h2", { class: "palette__title" }, title));
    for (const { kind, dev } of items) {
      const btn = h("button", {
        type: "button",
        class: "palette-item",
        draggable: "true",
        "data-kind": kind,
      },
        h("span", { class: "palette-item__label" }, dev.label || kind),
        h("span", { class: "palette-item__kind mono" }, kind),
        h("span", { class: "palette-item__ports mono" },
          (dev.ports || []).map((p) => `${p.direction === "in" ? "◀" : "▶"}${p.name}${p.signal === "classical" ? "·经典" : "·光"}`).join(" ")));
      btn.addEventListener("click", () => addDevice(kind));
      btn.addEventListener("dragstart", (ev) => {
        ev.dataTransfer?.setData("text/plain", `cvsim-device:${kind}`);
        ev.dataTransfer?.setData("application/x-cvsim-kind", kind);
      });
      group.append(btn);
    }
    dom.palette.append(group);
  }
}

let addCounter = 1;
function nextInstanceId(kind) {
  const taken = new Set(state.design.network.instances.map((i) => i.id));
  let candidate = kind;
  if (taken.has(candidate)) {
    let n = 2;
    while (taken.has(`${kind}_${n}`)) n += 1;
    candidate = `${kind}_${n}`;
  }
  return candidate;
}

function defaultParams(device) {
  const out = {};
  for (const [key, def] of Object.entries(device?.params || {})) {
    out[key] = clone(def.default);
  }
  return out;
}

function addDevice(kind, point = null) {
  const device = state.devices[kind];
  if (!device) return;
  const id = nextInstanceId(kind);
  const index = state.design.network.instances.length;
  const x = point && Number.isFinite(point.x) ? point.x : 80 + (index % 4) * 210;
  const y = point && Number.isFinite(point.y) ? point.y : 60 + Math.floor(index / 4) * 120;
  const next = applyEdit(state.design, {
    type: "add_instance",
    instance: {
      id,
      kind,
      version: device.version,
      basis: state.schema?.default_basis?.name || "discrete_orthogonal",
      params: defaultParams(device),
    },
    x,
    y,
    name: id,
  });
  commitDesign(next, { select: id, status: `已添加 ${device.label || kind} (${id})` });
}

// Apply one edited in-scope view to the root project.  Definition edits
// materialize the instance's local definition version on first change; layout
// and display-only changes leave the root untouched.
function applyScopedChange(nextView) {
  const applied = applyScopedEdit(state.rootProject, state.scope, nextView);
  if (!applied.ok) return applied;
  if (applied.changed) {
    state.rootProject = applied.project;
    state.scope = { ...state.scope, ...applied.scope, edited: true };
  }
  return applied;
}

function commitDesign(next, opts = {}) {
  if (!next || next === state.design) {
    if (opts.status) setStatus(opts.status, "warn");
    return false;
  }
  let changedRoot = true;
  if (state.scope) {
    const applied = applyScopedChange(next);
    if (!applied.ok) {
      state.componentNotice = applied.diagnostics
        .map((d) => `${d.code}: ${d.message}`).join("；") || "内部编辑未应用";
      setStatus("内部编辑未应用，请查看诊断", "warn");
      renderAll();
      return false;
    }
    changedRoot = applied.changed;
    if (changedRoot && next.layout) {
      next.layout.title = `${state.scope.definitionId}@${state.scope.version} 内部`;
    }
  }
  state.history.push(clone(state.design));
  state.design = next;
  if (changedRoot) state.dirty = true;
  state.copyNotice = null;
  state.componentNotice = null;
  if (opts.select !== undefined) {
    state.selection = opts.select instanceof Set
      ? new Set(opts.select)
      : (opts.select ? new Set([opts.select]) : new Set());
  }
  if (!opts.keepDiagnostic && changedRoot) state.diagnostic = null;
  renderAll();
  if (opts.status) setStatus(opts.status);
  if (changedRoot) scheduleValidate();
  return true;
}

function defaultScopeLayout(def) {
  const nodes = {};
  (def.instances || []).forEach((inst, index) => {
    nodes[inst.id] = {
      name: inst.id,
      x: 80 + (index % 3) * 200,
      y: 80 + Math.floor(index / 3) * 120,
    };
  });
  return nodes;
}

function enterScope(instanceId) {
  if (state.scope) {
    setStatus("当前只支持一层内部编辑，请先通过面包屑返回总览", "warn");
    return;
  }
  if (!isV2Project(state.design)) {
    setStatus("仅组合器件项目支持进入内部", "warn");
    return;
  }
  const inst = state.design.network.instances.find((item) => item.id === instanceId);
  if (!inst || inst.kind !== "component") {
    setStatus("请双击组合器件进入内部", "warn");
    return;
  }
  const view = scopeDefinitionView(state.design, instanceId);
  if (!view.ok) {
    state.componentNotice = view.diagnostics.map((d) => `${d.code}: ${d.message}`).join("；");
    renderAll();
    return;
  }
  const def = view.definition;
  state.rootProject = state.design;
  state.scope = {
    rootInstanceId: instanceId,
    definitionId: def.definition_id,
    version: def.version,
    localized: false,
    edited: false,
    outerHistory: state.history,
    outerSelection: new Set(state.selection),
  };
  state.history = createHistory(80);
  state.design = {
    schema: "optical_network_v1",
    design_id: state.rootProject.design_id,
    revision: state.rootProject.revision,
    library_version: state.rootProject.library_version,
    network: {
      clock_period_s: state.rootProject.network.clock_period_s,
      bases: clone(state.rootProject.network.bases),
      instances: clone(def.instances || []),
      connections: clone(def.connections || []),
      external_ports: [],
    },
    layout: {
      title: `${def.definition_id}@${def.version} 内部`,
      nodes: defaultScopeLayout(def),
      view: { x: 0, y: 0, zoom: 1 },
      wires: {},
    },
    observations: clone(state.rootProject.observations),
    run_defaults: clone(state.rootProject.run_defaults),
  };
  state.selection = new Set();
  state.pendingPort = null;
  state.diagnostic = null;
  state.componentNotice = null;
  state.validation = { pending: false, body: null, error: null, checked: false };
  renderAll();
  setStatus(`已进入 ${instanceId} 内部（定义 ${def.definition_id}@${def.version}，编辑时生成局部版本）`);
}

function exitScope() {
  if (!state.scope) return;
  const rootId = state.scope.rootInstanceId;
  const edited = Boolean(state.scope.edited);
  const outerHistory = state.scope.outerHistory;
  const outerSelection = state.scope.outerSelection;
  state.design = state.rootProject;
  state.rootProject = null;
  state.scope = null;
  if (edited) {
    state.history.clear();
    state.selection = new Set([rootId]);
    state.dirty = true;
  } else {
    state.history = outerHistory || createHistory(80);
    state.selection = outerSelection ? new Set(outerSelection) : new Set([rootId]);
  }
  state.pendingPort = null;
  state.componentNotice = null;
  renderAll();
  setStatus("已返回项目总览");
  if (edited) scheduleValidate(0);
}

function wrapSelected() {
  if (state.scope) {
    setStatus("请先返回总览再封装选中器件", "warn");
    return;
  }
  const ids = [...state.selection].filter((id) => !id.startsWith("wire:"));
  if (!ids.length) {
    setStatus("请先选择要封装的器件", "warn");
    return;
  }
  const result = wrapSelection(state.design, ids, { devices: state.devices });
  if (!result.ok) {
    state.componentNotice = result.diagnostics.map((d) => `${d.code}: ${d.message}`).join("；");
    setStatus("封装未完成，请查看诊断", "warn");
    renderAll();
    return;
  }
  commitDesign(result.project, {
    select: result.instanceId,
    status: `已封装为组合器件 ${result.instanceId}（定义 ${result.definitionId}@1）`,
  });
}

function unwrapSelectedComponent(instanceId = null) {
  if (state.scope) {
    setStatus("请先返回总览再展开组合器件", "warn");
    return;
  }
  let id = instanceId;
  if (!id) {
    const ids = [...state.selection].filter((sel) => !sel.startsWith("wire:"));
    if (ids.length !== 1) {
      setStatus("请选择一个组合器件再展开", "warn");
      return;
    }
    id = ids[0];
  }
  if (!isV2Project(state.design)) {
    setStatus("当前是平面文件，没有可展开的组合器件", "warn");
    return;
  }
  const result = unwrapProjectComponent(state.design, id, { devices: state.devices });
  if (!result.ok) {
    state.componentNotice = result.diagnostics.map((d) => `${d.code}: ${d.message}`).join("；");
    setStatus("展开未完成，请查看诊断", "warn");
    renderAll();
    return;
  }
  commitDesign(result.project, {
    select: new Set(result.instanceIds || []),
    status: `已把 ${id} 展开为 ${ (result.instanceIds || []).length } 个器件`,
  });
}

function componentSetModel(instanceId, model) {
  const next = updateInstanceModel(state.design, instanceId, model);
  if (next === state.design) return;
  commitDesign(next, { select: instanceId, status: `已把 ${instanceId} 的模型设为 ${model}` });
}

function componentSetParam(instanceId, name, value) {
  const next = updateInstanceParam(state.design, instanceId, name, value);
  if (next === state.design) return;
  commitDesign(next, { select: instanceId, status: `已更新 ${instanceId}.${name}` });
}

function componentUpgrade(instanceId, version) {
  const result = upgradeInstance(state.design, instanceId, version);
  if (!result.ok) {
    state.componentNotice = (result.diagnostics || [])
      .map((d) => `${d.code}: ${d.message}`).join("；") || "升级存在阻塞绑定";
    setStatus("升级被阻止，请查看绑定影响", "warn");
    renderAll();
    return;
  }
  state.componentNotice = (result.impacts || []).length
    ? `已升级，提示：${result.impacts.map((i) => i.code).join(", ")}`
    : null;
  commitDesign(result.project, { select: instanceId, status: `已把 ${instanceId} 升级到 v${version}` });
}

function componentAddBinding(instanceId, binding) {
  const derived = deriveLocalDefinitionVersion(state.design, instanceId, (def) => {
    def.parameters = Array.isArray(def.parameters) ? def.parameters : [];
    def.parameters.push(clone(binding));
    delete def.content_hash;
  });
  if (!derived.ok) {
    state.componentNotice = derived.diagnostics.map((d) => `${d.code}: ${d.message}`).join("；");
    renderAll();
    return;
  }
  const initialValue = binding.default !== undefined ? binding.default : 0;
  const withValue = updateInstanceParam(derived.project, instanceId, binding.name, initialValue);
  commitDesign(withValue, {
    select: instanceId,
    status: `已添加参数绑定 ${binding.name}（本地版本 v${derived.version}）`,
  });
}

function undo() {
  const prev = state.history.undo(clone(state.design));
  if (!prev) return;
  applyLoadedOrRestored(prev, "已撤销");
}

function redo() {
  const next = state.history.redo(clone(state.design));
  if (!next) return;
  applyLoadedOrRestored(next, "已重做");
}

function applyLoadedOrRestored(design, message) {
  const restored = clone(design);
  let changedRoot = true;
  if (state.scope) {
    const applied = applyScopedChange(restored);
    if (!applied.ok) {
      state.componentNotice = applied.diagnostics
        .map((d) => `${d.code}: ${d.message}`).join("；") || "撤销未能同步到项目";
      setStatus("撤销未应用，请查看诊断", "warn");
      renderAll();
      return;
    }
    changedRoot = applied.changed;
    if (changedRoot && restored.layout) {
      restored.layout.title = `${state.scope.definitionId}@${state.scope.version} 内部`;
    }
  }
  state.design = restored;
  if (changedRoot) state.dirty = true;
  state.diagnostic = null;
  state.pendingPort = null;
  state.copyNotice = null;
  const ids = new Set(state.design.network.instances.map((i) => i.id));
  state.selection = new Set([...state.selection].filter((id) => {
    if (id.startsWith("wire:")) {
      return state.design.network.connections.some((c) => `wire:${c.id}` === id);
    }
    return ids.has(id);
  }));
  renderAll();
  setStatus(message);
  if (changedRoot) scheduleValidate();
}

function deleteSelection() {
  const ids = [...state.selection].filter((id) => !id.startsWith("wire:"));
  const wireIds = [...state.selection]
    .filter((id) => id.startsWith("wire:"))
    .map((id) => id.slice(5));
  let next = state.design;
  for (const cid of wireIds) {
    next = applyEdit(next, { type: "disconnect", connection_id: cid });
  }
  if (ids.length) next = applyEdit(next, { type: "remove_instances", ids });
  if (next === state.design) {
    setStatus("没有选中的对象可删除", "warn");
    return;
  }
  commitDesign(next, { select: null, status: "已删除选中对象" });
}

function duplicateSelection() {
  const ids = [...state.selection].filter((id) => !id.startsWith("wire:"));
  if (!ids.length) {
    setStatus("请先选择要复制的器件", "warn");
    return;
  }
  const usesHierarchy = !state.scope && isV2Project(state.design);
  if (usesHierarchy) {
    const result = cloneSelection(state.design, ids, { devices: state.devices });
    if (!result.ok) {
      state.componentNotice = result.diagnostics.map((d) => `${d.code}: ${d.message}`).join("；");
      renderAll();
      return;
    }
    state.copyNotice = "复制已生成独立实例与物理身份；控制引用已随选区重映射";
    commitDesign(result.project, {
      select: new Set(result.instanceIds),
      status: `已复制 ${ids.length} 个对象`,
    });
    state.copyNotice = "复制已生成独立实例与物理身份；控制引用已随选区重映射";
    renderInspector();
    return;
  }
  if (state.scope) {
    const hasComponent = ids.some((id) => state.design.network.instances.find((i) => i.id === id)?.kind === "component");
    if (hasComponent) {
      setStatus("内部编辑暂不支持复制嵌套组合器件，请返回总览复制", "warn");
      return;
    }
  }
  const newIds = [];
  const copied = copySelection(state.design, ids, (oldId) => {
    const taken = new Set(state.design.network.instances.map((i) => i.id));
    let base = `${oldId}_copy`;
    let candidate = base;
    let n = 2;
    while (taken.has(candidate) || newIds.includes(candidate)) {
      candidate = `${base}_${n}`;
      n += 1;
    }
    newIds.push(candidate);
    return candidate;
  });
  const mapping = new Map();
  ids.forEach((oldId, idx) => mapping.set(oldId, newIds[idx]));
  const externalRefs = [];
  for (const oldId of ids) {
    const src = state.design.network.instances.find((i) => i.id === oldId);
    for (const [key, value] of Object.entries(src?.params || {})) {
      if (value && typeof value === "object" && value.$readout) {
        const refInst = value.$readout.instance;
        if (refInst && !mapping.has(refInst)) {
          externalRefs.push(`${oldId}.${key} → ${refInst}`);
        }
      }
    }
  }
  state.copyNotice = externalRefs.length
    ? `复制后跨选区读数引用仍指向原实例，请确认或重新绑定：${externalRefs.join("；")}`
    : null;
  commitDesign(copied, {
    select: new Set(newIds),
    status: `已复制 ${ids.length} 个器件` + (externalRefs.length ? "（存在跨选区引用待确认）" : ""),
  });
  // commitDesign clears copyNotice; restore explicit prompt after commit.
  if (externalRefs.length) {
    state.copyNotice = `复制后跨选区读数引用仍指向原实例，请确认或重新绑定：${externalRefs.join("；")}`;
    renderInspector();
  }
}

function onPortClick(instanceId, portName, portDef) {
  const endpoint = { instance: instanceId, port: portName };
  if (!state.pendingPort) {
    if (portDef.direction !== "out") {
      setStatus("请从输出端口开始接线", "warn");
      return;
    }
    if (portDef.signal !== "optical") {
      setStatus("经典读数通过可绑定参数的读数引用绑定，不能绘制光学连线", "warn");
      state.diagnostic = {
        code: "unsupported_connection",
        message: "经典读数不建立光学连线",
        instance: instanceId,
        port: portName,
        connection_id: null,
        path: "network.connections",
        slot_range: null,
      };
      canvas?.render();
      return;
    }
    state.pendingPort = endpoint;
    setStatus(`已选择 ${instanceId}.${portName}，点击目标输入端口完成接线（Esc 取消）`);
    updateToolbar();
    canvas?.render();
    return;
  }
  if (state.pendingPort.instance === instanceId && state.pendingPort.port === portName) {
    state.pendingPort = null;
    setStatus("已取消接线");
    updateToolbar();
    canvas?.render();
    return;
  }
  if (portDef.direction !== "in") {
    setStatus("接线终点必须是输入端口；点击其他输出端口可切换起点", "warn");
    state.pendingPort = endpoint;
    updateToolbar();
    canvas?.render();
    return;
  }
  const problem = checkConnection(state.design, state.pendingPort, endpoint, state.catalog);
  if (problem) {
    state.diagnostic = problem;
    state.pendingPort = null;
    setStatus(`${problem.code}: ${problem.message}`, "error");
    updateToolbar();
    renderInspector();
    canvas?.render();
    return;
  }
  const connectionId = nextConnectionId();
  const next = applyEdit(state.design, {
    type: "connect",
    connection: {
      id: connectionId,
      source: [state.pendingPort.instance, state.pendingPort.port],
      target: [instanceId, portName],
    },
    catalog: state.catalog,
  });
  state.pendingPort = null;
  commitDesign(next, {
    status: `已连接 ${endpoint.instance}.${portName}`,
  });
}

function nextConnectionId() {
  const taken = new Set(state.design.network.connections.map((c) => c.id));
  let n = state.design.network.connections.length + 1;
  let id = `w${n}`;
  while (taken.has(id)) {
    n += 1;
    id = `w${n}`;
  }
  return id;
}

function cancelPendingWire() {
  if (state.pendingPort) {
    state.pendingPort = null;
    setStatus("已取消接线");
    updateToolbar();
    canvas?.render();
  }
}

function selectInstance(id, additive = false) {
  if (additive) {
    if (state.selection.has(id)) state.selection.delete(id);
    else state.selection.add(id);
  } else {
    state.selection = new Set([id]);
  }
  state.pendingPort = null;
  state.componentNotice = null;
  renderInspector();
  renderComponentInspector();
  updateToolbar();
  canvas?.render();
}

function selectWire(id) {
  state.selection = new Set([`wire:${id}`]);
  state.pendingPort = null;
  renderInspector();
  renderComponentInspector();
  updateToolbar();
  canvas?.render();
}

function renderSettingsControls() {
  if (!dom.settingsPanel) return;
  const defaults = state.design.run_defaults || {};
  const panel = dom.settingsPanel;
  panel.replaceChildren();
  panel.append(h("h2", { class: "inspector__title" }, "运行设置"));
  const field = (label, input) => {
    const row = h("label", { class: "field" }, h("span", { class: "field__label" }, label), input);
    return row;
  };
  const select = (id, options, value) => {
    const s = h("select", { id, class: "select mono" });
    for (const [val, label] of options) {
      const opt = h("option", { value: val }, label);
      if (val === value) opt.selected = true;
      s.append(opt);
    }
    s.addEventListener("change", onSettingsChanged);
    return s;
  };
  const textInput = (id, value, attrs = {}) => {
    const inp = h("input", { id, class: "input mono", type: "text", value: value ?? "", ...attrs });
    inp.addEventListener("change", onSettingsChanged);
    return inp;
  };
  const row1 = h("div", { class: "field-grid" },
    field("模式 mode", select("setting-mode",
      [["sample", "sample · 单轮采样"], ["theory", "theory · 理论矩"]], defaults.mode || "sample")),
    field("历史 history", select("setting-history",
      [["bounded", "bounded · 有界"], ["full", "full · 全历史"]], defaults.history || "bounded")),
    field("预热槽数 warmup_slots", textInput("setting-warmup", defaults.warmup_slots ?? 0, { inputmode: "numeric" })),
    field("采集槽数 acquisition_slots", textInput("setting-acquisition", defaults.acquisition_slots ?? 8, { inputmode: "numeric" })),
  );
  const row2 = h("div", { class: "field-grid" },
    field("预算 budget_bytes", textInput("setting-budget", defaults.budget_bytes ?? "", { placeholder: "留空使用默认", inputmode: "numeric" })),
    field("种子 seed", textInput("setting-seed", defaults.seed ?? 0, { inputmode: "numeric" })),
    field("重复 repeat", textInput("setting-repeat", defaults.repeat ?? 0, { inputmode: "numeric" })),
    field("门实现 gate_impl", select("setting-gate",
      [["local", "local"], ["dense", "dense"]], defaults.gate_impl || "local")),
    field("检查策略 check_policy", select("setting-check",
      [["slot", "slot"], ["strict", "strict"]], defaults.check_policy || "slot")),
  );
  const quads = Array.isArray(defaults.quadratures) ? defaults.quadratures : ["x"];
  const qx = h("input", { id: "setting-quad-x", type: "checkbox", value: "x" });
  qx.checked = quads.includes("x");
  qx.addEventListener("change", onSettingsChanged);
  const qp = h("input", { id: "setting-quad-p", type: "checkbox", value: "p" });
  qp.checked = quads.includes("p");
  qp.addEventListener("change", onSettingsChanged);
  const quadRow = h("div", { class: "field-row" },
    h("span", { class: "field__label" }, "测量轴 quadratures"),
    h("label", { class: "check" }, qx, " x"),
    h("label", { class: "check" }, qp, " p"),
  );
  const errorBox = h("div", { id: "settings-error", class: "field-error" });
  if (state.settingsError) errorBox.textContent = state.settingsError;
  panel.append(row1, row2, quadRow, errorBox);
}

export function mergeRunDefaults(currentDefaults, parsedFields) {
  const current = currentDefaults && typeof currentDefaults === "object" ? currentDefaults : {};
  const next = clone(current);
  next.mode = parsedFields.mode;
  next.history = parsedFields.history;
  next.gate_impl = parsedFields.gate_impl;
  next.check_policy = parsedFields.check_policy;
  next.quadratures = parsedFields.quadratures;
  if (parsedFields.warmup_slots.ok) next.warmup_slots = parsedFields.warmup_slots.value;
  if (parsedFields.acquisition_slots.ok) next.acquisition_slots = parsedFields.acquisition_slots.value;
  if (parsedFields.budget_bytes.ok) next.budget_bytes = parsedFields.budget_bytes.value;
  if (parsedFields.seed.ok) next.seed = parsedFields.seed.value;
  if (parsedFields.repeat.ok) next.repeat = parsedFields.repeat.value;
  return next;
}

function collectSettings(updateDesign = false, pushHistory = false) {
  const getVal = (id) => dom.settingsPanel?.querySelector(`#${id}`)?.value ?? "";
  const mode = getVal("setting-mode") || "sample";
  const history = getVal("setting-history") || "bounded";
  const gate = getVal("setting-gate") || "local";
  const check = getVal("setting-check") || "slot";
  const warmup = parseParam({ type: "integer", domain: { kind: "integer", min: 0 } }, getVal("setting-warmup"));
  const acq = parseParam({ type: "integer", domain: { kind: "integer", min: 1 } }, getVal("setting-acquisition"));
  const repeat = parseParam({ type: "integer", domain: { kind: "integer", min: 0 } }, getVal("setting-repeat"));
  const seed = parseParam({ type: "integer", domain: { kind: "integer", min: 0 } }, getVal("setting-seed"));
  const budgetRaw = getVal("setting-budget").trim();
  let budget;
  if (!budgetRaw) budget = { ok: true, value: null };
  else budget = parseParam({ type: "integer", domain: { kind: "integer", min: 1 } }, budgetRaw);
  const errors = [];
  if (!warmup.ok) errors.push(`预热槽数：${warmup.error}`);
  if (!acq.ok) errors.push(`采集槽数：${acq.error}`);
  if (!repeat.ok) errors.push(`重复次数：${repeat.error}`);
  if (!seed.ok) errors.push(`种子：${seed.error}`);
  if (!budget.ok) errors.push(`预算：${budget.error}`);
  const quads = [];
  if (dom.settingsPanel?.querySelector("#setting-quad-x")?.checked) quads.push("x");
  if (dom.settingsPanel?.querySelector("#setting-quad-p")?.checked) quads.push("p");
  const errorText = errors.join("；");
  state.settingsError = errorText || null;
  const errBox = dom.settingsPanel?.querySelector("#settings-error");
  if (errBox) errBox.textContent = errorText;
  const rawDefaults = {
    mode,
    warmup_slots: warmup.ok ? warmup.value : getVal("setting-warmup"),
    acquisition_slots: acq.ok ? acq.value : getVal("setting-acquisition"),
    history,
    budget_bytes: budget.ok ? budget.value : getVal("setting-budget"),
    seed: seed.ok ? seed.value : getVal("setting-seed"),
    repeat: repeat.ok ? repeat.value : getVal("setting-repeat"),
    gate_impl: gate,
    check_policy: check,
    quadratures: quads,
  };
  if (updateDesign) {
    // Never persist raw text that failed numeric parsing; update only valid fields.
    const nextDefaults = mergeRunDefaults(state.design.run_defaults, {
      mode,
      history,
      gate_impl: gate,
      check_policy: check,
      quadratures: quads,
      warmup_slots: warmup,
      acquisition_slots: acq,
      budget_bytes: budget,
      seed,
      repeat,
    });
    const next = applyEdit(state.design, { type: "set_run_defaults", run_defaults: nextDefaults });
    if (!deepEqual(next.run_defaults, state.design.run_defaults)) {
      let applied = { ok: true, changed: true };
      if (state.scope) applied = applyScopedChange(next);
      if (!applied.ok) {
        setStatus("运行设置未同步到项目", "warn");
      } else if (applied.changed) {
        if (pushHistory) state.history.push(clone(state.design));
        state.design = next;
        state.dirty = true;
        scheduleValidate();
        renderMeta();
      }
    }
  }
  if (errors.length) return { settings: rawDefaults, valid: false, error: errorText };
  return {
    settings: {
      mode,
      warmup_slots: warmup.value,
      acquisition_slots: acq.value,
      history,
      budget_bytes: budget.value,
      seed: seed.value,
      repeat: repeat.value,
      gate_impl: gate,
      check_policy: check,
      quadratures: quads,
    },
    valid: true,
    error: null,
  };
}

function onSettingsChanged() {
  collectSettings(true, true);
  updateToolbar();
  if (state.activeJob) renderRunPanel();
}

function renderObservations() {
  if (!dom.observationsPanel) return;
  const panel = dom.observationsPanel;
  const obs = state.design.observations || { targets: [], start_slot: 0, xingqi: null };
  const measurements = measurementInstances();
  panel.replaceChildren();
  panel.append(h("h2", { class: "inspector__title" }, "观测设置"));

  const startRow = h("label", { class: "field" },
    h("span", { class: "field__label" }, "起始槽 start_slot"),
    h("input", {
      id: "start-slot-input", class: "input mono", type: "text",
      inputmode: "numeric", value: obs.start_slot ?? "",
      placeholder: "留空默认 0",
    }),
  );
  startRow.querySelector("input").addEventListener("change", (ev) => {
    const text = ev.target.value.trim();
    if (!text) {
      updateObservations({ ...obs, start_slot: null });
      return;
    }
    const parsed = parseParam({ type: "integer", domain: { kind: "integer", min: 0 } }, text);
    if (!parsed.ok) {
      setStatus(`起始槽：${parsed.error}`, "error");
      ev.target.value = obs.start_slot ?? "";
      return;
    }
    updateObservations({ ...obs, start_slot: parsed.value });
  });
  panel.append(startRow);

  const targetsWrap = h("div", { class: "targets" });
  for (let idx = 0; idx < obs.targets.length; idx += 1) {
    const target = obs.targets[idx];
    const card = h("div", { class: "target-card", "data-target-index": idx });
    const nameInput = h("input", {
      class: "input mono", type: "text", value: target.name ?? "",
      "data-target-name": idx, placeholder: "目标名",
    });
    nameInput.addEventListener("change", (ev) => {
      const value = ev.target.value.trim();
      if (!value) {
        setStatus("目标名不能为空", "error");
        ev.target.value = target.name ?? "";
        return;
      }
      const nextObs = clone(obs);
      nextObs.targets[idx].name = value;
      updateObservations(nextObs);
    });
    const unitInput = h("input", {
      class: "input mono target-unit", type: "text", value: target.unit ?? "raw",
      "data-target-unit": idx, placeholder: "单位",
    });
    unitInput.addEventListener("change", (ev) => {
      const value = ev.target.value.trim();
      if (!value) {
        setStatus("目标单位不能为空", "error");
        ev.target.value = target.unit ?? "raw";
        return;
      }
      const nextObs = clone(obs);
      nextObs.targets[idx].unit = value;
      updateObservations(nextObs);
    });
    const removeBtn = h("button", { type: "button", class: "btn btn--ghost btn--small" }, "删除目标");
    removeBtn.addEventListener("click", () => {
      const nextObs = clone(obs);
      nextObs.targets.splice(idx, 1);
      updateObservations(nextObs);
    });
    card.append(h("div", { class: "target-card__head" }, nameInput, unitInput, removeBtn));
    for (let tidx = 0; tidx < (target.terms || []).length; tidx += 1) {
      const term = target.terms[tidx];
      const instSelect = h("select", { class: "select mono", "data-term-instance": `${idx}:${tidx}` });
      for (const m of measurements) {
        const opt = h("option", { value: m.id }, instanceLabel(m.id));
        if (m.id === term.instance) opt.selected = true;
        instSelect.append(opt);
      }
      if (!measurements.some((m) => m.id === term.instance) && term.instance) {
        const opt = h("option", { value: term.instance, selected: "selected" }, `${term.instance}（非测量）`);
        instSelect.append(opt);
      }
      instSelect.addEventListener("change", (ev) => {
        const nextObs = clone(obs);
        nextObs.targets[idx].terms[tidx].instance = ev.target.value;
        updateObservations(nextObs);
      });
      const portInput = h("input", { class: "input mono term-port", type: "text", value: term.port ?? "out", title: "端口" });
      const offsetInput = h("input", { class: "input mono term-offset", type: "text", inputmode: "numeric", value: term.offset ?? 0, title: "偏移槽" });
      const weightInput = h("input", { class: "input mono term-weight", type: "text", value: term.weight ?? 1, title: "权重" });
      const commitTerm = (field, raw, def, ev) => {
        const parsed = parseParam(def, raw);
        if (!parsed.ok) {
          setStatus(`目标项：${parsed.error}`, "error");
          return false;
        }
        const nextObs = clone(obs);
        nextObs.targets[idx].terms[tidx][field] = parsed.value;
        updateObservations(nextObs);
        return true;
      };
      portInput.addEventListener("change", (ev) => {
        const val = ev.target.value.trim();
        if (!val) {
          setStatus("端口不能为空", "error");
          ev.target.value = term.port ?? "out";
          return;
        }
        const nextObs = clone(obs);
        nextObs.targets[idx].terms[tidx].port = val;
        updateObservations(nextObs);
      });
      offsetInput.addEventListener("change", (ev) => {
        commitTerm("offset", ev.target.value, { type: "integer", domain: { kind: "integer", min: 0 } }, ev);
      });
      weightInput.addEventListener("change", (ev) => {
        commitTerm("weight", ev.target.value, { type: "real" }, ev);
      });
      const delTerm = h("button", { type: "button", class: "btn btn--ghost btn--tiny", title: "删除该项" }, "×");
      delTerm.addEventListener("click", () => {
        const nextObs = clone(obs);
        nextObs.targets[idx].terms.splice(tidx, 1);
        if (!nextObs.targets[idx].terms.length) nextObs.targets.splice(idx, 1);
        updateObservations(nextObs);
      });
      card.append(h("div", { class: "term-row" },
        instSelect,
        h("span", { class: "term-field" }, h("span", { class: "hint" }, "port "), portInput),
        h("span", { class: "term-field" }, h("span", { class: "hint" }, "offset "), offsetInput),
        h("span", { class: "term-field" }, h("span", { class: "hint" }, "weight "), weightInput),
        delTerm,
      ));
    }
    const addTerm = h("button", { type: "button", class: "btn btn--ghost btn--small", "data-add-term": idx }, "＋ 加一项");
    addTerm.addEventListener("click", () => {
      if (!measurements.length) {
        setStatus("请先添加零差或外差探测器", "warn");
        return;
      }
      const nextObs = clone(obs);
      const source = measurements[0];
      nextObs.targets[idx].terms.push({ instance: source.id, port: defaultMeasurementPort(source.id), offset: 0, weight: 1.0 });
      updateObservations(nextObs);
    });
    card.append(addTerm);
    targetsWrap.append(card);
  }
  const addTargetBtn = h("button", { type: "button", id: "add-target-btn", class: "btn btn--ghost btn--small" }, "＋ 观测目标");
  addTargetBtn.addEventListener("click", () => {
    if (!measurements.length) {
      setStatus("请先添加零差或外差探测器", "warn");
      return;
    }
    const nextObs = clone(obs);
    const source = measurements[0];
    const taken = new Set(nextObs.targets.map((t) => t.name));
    let n = nextObs.targets.length + 1;
    let name = `target_${n}`;
    while (taken.has(name)) {
      n += 1;
      name = `target_${n}`;
    }
    nextObs.targets.push({
      name,
      unit: "raw",
      terms: [{ instance: source.id, port: defaultMeasurementPort(source.id), offset: 0, weight: 1.0 }],
    });
    updateObservations(nextObs);
  });
  targetsWrap.append(addTargetBtn);
  panel.append(targetsWrap);

  const xingqi = obs.xingqi;
  const roles = xingqi?.roles || {};
  const xgSection = h("div", { class: "xingqi-section" },
    h("h3", { class: "inspector__subtitle" }, "星启版四路零化子绑定"));
  const rolesGrid = h("div", { class: "roles-grid" });
  for (const letter of ["A", "B", "C", "D"]) {
    const sel = h("select", { class: "select mono", id: `xg-role-${letter}`, "data-role": letter });
    sel.append(h("option", { value: "" }, "未绑定"));
    for (const m of measurements) {
      const opt = h("option", { value: m.id }, instanceLabel(m.id));
      if (roles[letter] === m.id) opt.selected = true;
      sel.append(opt);
    }
    if (roles[letter] && !measurements.some((m) => m.id === roles[letter])) {
      sel.append(h("option", { value: roles[letter], selected: "selected" }, `${roles[letter]}（非测量）`));
    }
    sel.addEventListener("change", (ev) => {
      const nextObs = clone(obs);
      const current = nextObs.xingqi || {
        roles: { A: null, B: null, C: null, D: null },
        readout_offset: 128,
      };
      current.roles = { A: null, B: null, C: null, D: null, ...(current.roles || {}) };
      current.roles[letter] = ev.target.value || null;
      if (!current.roles.A && !current.roles.B && !current.roles.C && !current.roles.D) {
        nextObs.xingqi = null;
      } else {
        nextObs.xingqi = {
          roles: current.roles,
          readout_offset: current.readout_offset ?? 128,
        };
      }
      updateObservations(nextObs);
    });
    rolesGrid.append(h("label", { class: "field" },
      h("span", { class: "field__label" }, `角色 ${letter}`), sel));
  }
  const offsetInput = h("input", {
    id: "xg-offset", class: "input mono", type: "text", inputmode: "numeric",
    value: xingqi?.readout_offset ?? 128,
  });
  offsetInput.addEventListener("change", (ev) => {
    const parsed = parseParam({ type: "integer", domain: { kind: "integer", min: 0 } }, ev.target.value);
    if (!parsed.ok) {
      setStatus(`读出偏移：${parsed.error}`, "error");
      ev.target.value = obs.xingqi?.readout_offset ?? 128;
      return;
    }
    if (!obs.xingqi) {
      setStatus("请先为 A-D 绑定零差探测器", "warn");
      return;
    }
    const nextObs = clone(obs);
    nextObs.xingqi.readout_offset = parsed.value;
    updateObservations(nextObs);
  });
  xgSection.append(rolesGrid, h("label", { class: "field" },
    h("span", { class: "field__label" }, "读出偏移 readout_offset"), offsetInput));
  xgSection.append(h("p", { class: "hint" },
    "星启版理论模式自动生成四路零化子查询；读出偏移独立于实际延时器槽数（延时槽数在器件参数中设置）。"));
  panel.append(xgSection);
}

function updateObservations(nextObs) {
  const next = applyEdit(state.design, { type: "set_observations", observations: nextObs });
  commitDesign(next, { status: "已更新观测设置" });
}

function readoutEditor(inst, key, def, value) {
  const ref = clone(value.$readout);
  const measurements = measurementInstances();
  const wrap = h("div", { class: "readout-editor", "data-param": key, "data-instance-id": inst.id });
  wrap.append(h("div", { class: "param__label-row" },
    h("strong", {}, def.label || key),
    h("span", { class: "hint mono" }, `${key} · $readout`),
  ));
  const errorBox = h("div", { class: "field-error" });
  const fields = {};
  const addField = (name, label, input) => {
    fields[name] = input;
    wrap.append(h("label", { class: "field field--compact" },
      h("span", { class: "field__label" }, label), input));
  };
  const srcSelect = h("select", { class: "select mono", "data-ref-field": "instance" });
  for (const m of measurements) {
    const opt = h("option", { value: m.id }, instanceLabel(m.id));
    if (m.id === ref.instance) opt.selected = true;
    srcSelect.append(opt);
  }
  if (!measurements.some((m) => m.id === ref.instance)) {
    srcSelect.append(h("option", { value: ref.instance || "", selected: "selected" }, `${ref.instance || "(未绑定)"}`));
  }
  addField("instance", "控制来源实例", srcSelect);
  const portInput = h("input", { class: "input mono", type: "text", value: ref.port ?? "out", "data-ref-field": "port" });
  addField("port", "来源端口 port", portInput);
  const gainInput = h("input", { class: "input mono", type: "text", value: ref.gain ?? 1, "data-ref-field": "gain" });
  addField("gain", "增益 gain", gainInput);
  const offsetInput = h("input", { class: "input mono", type: "text", value: ref.offset ?? 0, "data-ref-field": "offset" });
  addField("offset", "偏移 offset", offsetInput);
  const visInput = h("input", { class: "input mono", type: "text", inputmode: "numeric", value: ref.visible_after ?? 0, "data-ref-field": "visible_after" });
  addField("visible_after", "可见延时 visible_after", visInput);
  const delayInput = h("input", { class: "input mono", type: "text", inputmode: "numeric", value: ref.control_delay ?? 0, "data-ref-field": "control_delay" });
  addField("control_delay", "作用延时 control_delay", delayInput);
  const initInput = h("input", {
    class: "input mono", type: "text",
    value: ref.initial === null || ref.initial === undefined ? "" : ref.initial,
    placeholder: "留空表示无初值", "data-ref-field": "initial",
  });
  addField("initial", "跨槽初值 initial", initInput);
  const apply = () => {
    const gain = parseParam({ type: "real" }, gainInput.value);
    const offset = parseParam({ type: "real" }, offsetInput.value);
    const visible = parseParam({ type: "integer", domain: { kind: "integer", min: 0 } }, visInput.value);
    const delay = parseParam({ type: "integer", domain: { kind: "integer", min: 0 } }, delayInput.value);
    const initialText = initInput.value.trim();
    const initial = initialText === "" ? { ok: true, value: null } : parseParam({ type: "real" }, initialText);
    const instance = srcSelect.value;
    const portText = portInput.value.trim();
    const errors = [];
    if (!instance) errors.push("控制来源实例不能为空");
    if (!gain.ok) errors.push(`增益：${gain.error}`);
    if (!offset.ok) errors.push(`偏移：${offset.error}`);
    if (!visible.ok) errors.push(`可见延时：${visible.error}`);
    if (!delay.ok) errors.push(`作用延时：${delay.error}`);
    if (!initial.ok) errors.push(`初值：${initial.error}`);
    if (errors.length) {
      errorBox.textContent = errors.join("；");
      return;
    }
    const nextRef = {
      instance,
      port: portText || null,
      gain: gain.value,
      offset: offset.value,
      visible_after: visible.value,
      control_delay: delay.value,
      initial: initial.value,
    };
    const next = applyEdit(state.design, {
      type: "set_param",
      id: inst.id,
      key,
      value: { $readout: nextRef },
    });
    commitDesign(next, { select: inst.id, status: `已更新 ${inst.id}.${key} 读数引用` });
  };
  for (const el of [srcSelect, portInput, gainInput, offsetInput, visInput, delayInput, initInput]) {
    el.addEventListener("change", apply);
  }
  wrap.append(h("div", { class: "param__actions" },
    h("button", {
      type: "button", class: "btn btn--ghost btn--tiny",
      onclick: () => {
        const literal = clone(def.default);
        const next = applyEdit(state.design, { type: "set_param", id: inst.id, key, value: literal });
        commitDesign(next, { select: inst.id, status: `已恢复 ${inst.id}.${key} 为数值` });
      },
    }, "改回数值"),
  ));
  wrap.append(errorBox);
  return wrap;
}

function renderParamField(inst, key, def, value) {
  if (value && typeof value === "object" && value.$readout) {
    return readoutEditor(inst, key, def, value);
  }
  const wrap = h("div", { class: "param-field", "data-param": key, "data-type": def.type, "data-instance-id": inst.id });
  const labelRow = h("div", { class: "param__label-row" },
    h("strong", {}, def.label || key),
    h("span", { class: "hint mono" }, `${key} · ${def.type}${def.unit ? ` · ${def.unit}` : ""}`),
  );
  wrap.append(labelRow);
  const errorBox = h("div", { class: "field-error" });
  const applyValue = (parsed) => {
    if (!parsed.ok) {
      errorBox.textContent = parsed.error;
      return;
    }
    const next = applyEdit(state.design, {
      type: "set_param", id: inst.id, key, value: parsed.value,
    });
    if (next === state.design) return;
    commitDesign(next, { select: inst.id, status: `已更新 ${inst.id}.${key}` });
  };
  if (def.type === "complex") {
    const reVal = Array.isArray(value) ? value[0] : 0;
    const imVal = Array.isArray(value) ? value[1] : 0;
    const reInput = h("input", { class: "input mono param-complex-re", type: "text", value: reVal, "data-param-key": key, "data-field": "re" });
    const imInput = h("input", { class: "input mono param-complex-im", type: "text", value: imVal, "data-param-key": key, "data-field": "im" });
    const onComplexChange = () => {
      const parsed = parseParam({ type: "complex" }, [reInput.value, imInput.value]);
      if (!parsed.ok) {
        errorBox.textContent = parsed.error;
        return;
      }
      applyValue({ ok: true, value: parsed.value });
    };
    reInput.addEventListener("change", onComplexChange);
    imInput.addEventListener("change", onComplexChange);
    wrap.append(h("div", { class: "complex-row" },
      h("label", { class: "field field--compact" }, h("span", { class: "field__label" }, "实部 re"), reInput),
      h("label", { class: "field field--compact" }, h("span", { class: "field__label" }, "虚部 im"), imInput),
    ));
  } else if (def.type === "integer") {
    const input = h("input", {
      class: "input mono param-value", type: "text", inputmode: "numeric",
      value: formatParam(def, value), "data-param-key": key, "data-field": "value",
    });
    input.addEventListener("change", () => {
      applyValue(parseParam(def, input.value));
    });
    wrap.append(h("label", { class: "field field--compact" },
      h("span", { class: "field__label" }, def.label || key), input));
  } else {
    const input = h("input", {
      class: "input mono param-value", type: "text", inputmode: "decimal",
      step: "any", value: formatParam(def, value), "data-param-key": key, "data-field": "value",
    });
    input.addEventListener("change", () => {
      applyValue(parseParam(def, input.value));
    });
    wrap.append(h("label", { class: "field field--compact" },
      h("span", { class: "field__label" }, def.label || key), input));
    if (key === "T") {
      const dbInput = h("input", {
        class: "input mono param-loss-db", type: "text", inputmode: "decimal",
        value: formatLossDb(value), title: "损耗 dB，换算 T=10^(-L/10)",
        "data-param-key": key, "data-field": "loss-db",
      });
      dbInput.addEventListener("change", () => {
        const parsed = parseLossDb(dbInput.value);
        if (!parsed.ok) {
          errorBox.textContent = parsed.error;
          return;
        }
        applyValue({ ok: true, value: parsed.value });
      });
      wrap.append(h("label", { class: "field field--compact" },
        h("span", { class: "field__label" }, "损耗 dB（辅助换算）"), dbInput));
    }
  }
  if (def.bindable) {
    const measurements = measurementInstances();
    const sourceSelect = h("select", { class: "select mono param-source" });
    sourceSelect.append(h("option", { value: "literal" }, "数值"));
    sourceSelect.append(h("option", { value: "readout" }, "读数引用 ReadoutRef"));
    sourceSelect.value = "literal";
    sourceSelect.addEventListener("change", () => {
      if (sourceSelect.value === "readout") {
        if (!measurements.length) {
          errorBox.textContent = "请先添加零差或外差探测器作为控制来源";
          sourceSelect.value = "literal";
          return;
        }
        const ref = {
          instance: measurements[0].id,
          port: "out",
          gain: 1.0,
          offset: 0.0,
          visible_after: 0,
          control_delay: 0,
          initial: null,
        };
        const next = applyEdit(state.design, {
          type: "set_param", id: inst.id, key, value: { $readout: ref },
        });
        commitDesign(next, { select: inst.id, status: `已把 ${inst.id}.${key} 改为读数引用` });
      }
    });
    wrap.append(h("label", { class: "field field--compact" },
      h("span", { class: "field__label" }, "参数来源"), sourceSelect));
  }
  wrap.append(errorBox);
  return wrap;
}

function renderInspector() {
  if (!dom.inspector) return;
  dom.inspector.replaceChildren();
  if (state.copyNotice) {
    dom.inspector.append(h("div", { class: "notice notice--warn" }, state.copyNotice));
  }
  const ids = [...state.selection];
  if (!ids.length) {
    dom.inspector.append(h("p", { class: "hint" },
      "在画布上点选器件或连线以编辑参数；从左侧器件库点击或拖入元件开始搭建。"));
    return;
  }
  if (ids.length > 1) {
    dom.inspector.append(h("p", {}, `已选中 ${ids.length} 个对象。可使用工具栏“复制选中”或“删除”。`));
    return;
  }
  const id = ids[0];
  if (id.startsWith("wire:")) {
    const cid = id.slice(5);
    const conn = state.design.network.connections.find((c) => c.id === cid);
    if (!conn) {
      dom.inspector.append(h("p", { class: "hint" }, "连线已不存在"));
      return;
    }
    dom.inspector.append(
      h("h2", { class: "inspector__title" }, "连线"),
      h("p", { class: "mono" }, `${conn.id}: ${conn.source[0]}.${conn.source[1]} → ${conn.target[0]}.${conn.target[1]}`),
      h("button", {
        type: "button", id: "disconnect-btn", class: "btn btn--ghost",
        onclick: () => {
          commitDesign(applyEdit(state.design, { type: "disconnect", connection_id: cid }), {
            select: null, status: "已断开连线",
          });
        },
      }, "断开连线"),
    );
    return;
  }
  const inst = state.design.network.instances.find((i) => i.id === id);
  if (!inst) {
    dom.inspector.append(h("p", { class: "hint" }, "所选实例已不存在"));
    return;
  }
  if (inst.kind === "component") {
    const nodeLayoutComp = state.design.layout.nodes?.[id] || {};
    dom.inspector.append(
      h("h2", { class: "inspector__title" }, `组合器件 · ${inst.definition_id}@${inst.definition_version}`),
      h("p", { class: "hint mono" }, `ID: ${inst.id} · 模型 ${inst.model || "per_device"} · 基底 ${inst.basis}`),
      h("p", { class: "hint" }, "在右侧组合面板切换模型、编辑绑定或展开；双击可进入内部局部编辑。"),
    );
    const renameComp = h("input", {
      id: "rename-input", class: "input", type: "text",
      value: nodeLayoutComp.name ?? inst.id, placeholder: "显示名（不改变物理身份）",
    });
    renameComp.addEventListener("change", (ev) => {
      const next = applyEdit(state.design, { type: "rename_instance", id: inst.id, name: ev.target.value });
      commitDesign(next, { select: inst.id, status: `已改显示名 ${inst.id}` });
    });
    dom.inspector.append(h("label", { class: "field" },
      h("span", { class: "field__label" }, "显示名（不改变实例 ID 与物理身份）"), renameComp));
    return;
  }
  const dev = state.devices[inst.kind] || {};
  const nodeLayout = state.design.layout.nodes?.[id] || {};
  dom.inspector.append(
    h("h2", { class: "inspector__title" }, `${inst.kind} · ${dev.label || inst.kind}`),
    h("p", { class: "hint mono" }, `ID: ${inst.id} · 版本 ${inst.version} · 基底 ${inst.basis}`),
  );
  const renameInput = h("input", {
    id: "rename-input", class: "input", type: "text",
    value: nodeLayout.name ?? inst.id, placeholder: "显示名",
  });
  renameInput.addEventListener("change", (ev) => {
    const name = ev.target.value;
    const next = applyEdit(state.design, { type: "rename_instance", id: inst.id, name });
    commitDesign(next, { select: inst.id, status: `已改显示名 ${inst.id}` });
  });
  dom.inspector.append(h("label", { class: "field" },
    h("span", { class: "field__label" }, "显示名（不改变实例 ID 和绑定）"), renameInput));
  if (inst.kind === "homodyne") {
    const addObs = h("button", { type: "button", id: "add-observation-btn", class: "btn btn--ghost btn--small" }, "添加为观测目标");
    addObs.addEventListener("click", () => {
      const obs = clone(state.design.observations || { targets: [], start_slot: 0, xingqi: null });
      const taken = new Set(obs.targets.map((t) => t.name));
      let name = inst.id;
      let n = 2;
      while (taken.has(name)) {
        name = `${inst.id}_${n}`;
        n += 1;
      }
      obs.targets = obs.targets || [];
      obs.targets.push({
        name,
        unit: "raw",
        terms: [{ instance: inst.id, port: "out", offset: 0, weight: 1.0 }],
      });
      updateObservations(obs);
    });
    dom.inspector.append(addObs);
  }
  const params = dev.params || {};
  for (const [key, def] of Object.entries(params)) {
    const value = inst.params?.[key];
    dom.inspector.append(renderParamField(inst, key, def, value));
  }
  if (!Object.keys(params).length) {
    dom.inspector.append(h("p", { class: "hint" }, "该器件没有可编辑参数。"));
  }
}

function renderMeta() {
  if (dom.titleInput && document.activeElement !== dom.titleInput) {
    dom.titleInput.value = state.design.layout?.title || "";
  }
  if (dom.meta) {
    const d = state.design;
    const schemaLabel = state.scope ? "definition-scope" : (d.schema || "optical_network_v1");
    const defCount = state.scope ? 1 : (d.definitions || []).length;
    const scopeText = state.scope
      ? ` · 内部 ${state.scope.rootInstanceId} (${state.scope.definitionId}@${state.scope.version})`
      : "";
    dom.meta.textContent = `design_id=${d.design_id} · revision=${d.revision} · ${schemaLabel} · 定义 ${defCount} · 器件 ${d.network.instances.length} · 连线 ${d.network.connections.length}${scopeText}`;
  }
}

function updateToolbar() {
  if (dom.undoBtn) dom.undoBtn.disabled = !state.history.canUndo();
  if (dom.redoBtn) dom.redoBtn.disabled = !state.history.canRedo();
  const nodeCount = [...state.selection].filter((id) => !id.startsWith("wire:")).length;
  const wireCount = [...state.selection].filter((id) => id.startsWith("wire:")).length;
  if (dom.deleteBtn) dom.deleteBtn.disabled = nodeCount + wireCount === 0;
  if (dom.duplicateBtn) dom.duplicateBtn.disabled = nodeCount === 0;
  const onlyNodeId = nodeCount === 1 ? [...state.selection].find((id) => !id.startsWith("wire:")) : null;
  const onlyInst = onlyNodeId ? state.design.network.instances.find((i) => i.id === onlyNodeId) : null;
  if (dom.wrapBtn) dom.wrapBtn.disabled = Boolean(state.scope) || nodeCount === 0;
  if (dom.unwrapBtn) dom.unwrapBtn.disabled = Boolean(state.scope) || !(onlyInst && onlyInst.kind === "component");
  if (dom.cancelPendingBtn) dom.cancelPendingBtn.hidden = !state.pendingPort;
  if (dom.runBtn) dom.runBtn.disabled = state.submitting;
}

function renderBreadcrumb() {
  if (!dom.scopeBreadcrumb) return;
  dom.scopeBreadcrumb.replaceChildren();
  if (!state.scope) {
    dom.scopeBreadcrumb.hidden = true;
    return;
  }
  dom.scopeBreadcrumb.hidden = false;
  const back = h("button", { type: "button", id: "scope-back-btn", class: "btn btn--ghost btn--small" }, "总览");
  back.addEventListener("click", exitScope);
  dom.scopeBreadcrumb.append(
    back,
    h("span", { class: "hint" }, " / "),
    h("span", { class: "mono small" },
      `实例 ${state.scope.rootInstanceId} · 定义 ${state.scope.definitionId}@${state.scope.version}（局部编辑）`),
  );
}

function renderComponentInspector() {
  if (!dom.componentPanel) return;
  let instanceId = null;
  if (!state.scope && state.selection.size === 1) {
    const [only] = [...state.selection];
    if (!only.startsWith("wire:")) {
      const inst = state.design.network.instances.find((item) => item.id === only);
      if (inst && inst.kind === "component") instanceId = inst.id;
    }
  }
  renderComponentPanel(dom.componentPanel, {
    h,
    project: state.scope ? null : state.design,
    instanceId,
    devices: state.devices,
    validationBody: state.validation.body,
    notice: state.componentNotice,
    onNotice: (message) => {
      state.componentNotice = message;
      renderComponentInspector();
      setStatus(message, "warn");
    },
    actions: {
      setModel: componentSetModel,
      setParam: componentSetParam,
      enter: enterScope,
      unwrap: unwrapSelectedComponent,
      upgrade: componentUpgrade,
      addBinding: componentAddBinding,
    },
  });
}

function renderAll() {
  renderMeta();
  renderPalette();
  state.selection = new Set([...state.selection].filter((id) => (id.startsWith("wire:")
    ? state.design.network.connections.some((c) => `wire:${c.id}` === id)
    : state.design.network.instances.some((i) => i.id === id))));
  canvas?.render();
  renderBreadcrumb();
  renderInspector();
  renderComponentInspector();
  renderSettingsControls();
  renderObservations();
  renderValidationState();
  renderRunPanel();
  updateToolbar();
  if (engineeringPanel) engineeringPanel.syncDesign();
}

function renderValidationState() {
  if (!dom.validationStatus || !dom.diagnostics) return;
  dom.validationStatus.replaceChildren();
  dom.diagnostics.replaceChildren();
  if (dom.validationInfo) {
    dom.validationInfo.replaceChildren();
    delete dom.validationInfo.dataset.fingerprint;
  }
  if (dom.validationSuggestion) dom.validationSuggestion.textContent = "";
  const v = state.validation;
  if (v.pending) {
    dom.validationStatus.textContent = "正在校验...";
    dom.validationStatus.className = "status";
    if (dom.validationInfo) {
    dom.validationInfo.replaceChildren();
    delete dom.validationInfo.dataset.fingerprint;
  }
    if (dom.validationSuggestion) dom.validationSuggestion.textContent = "";
    return;
  }
  if (v.error) {
    dom.validationStatus.textContent = "校验请求失败";
    dom.validationStatus.className = "status status--error";
    renderErrorBlock(v.error, dom.diagnostics);
    return;
  }
  if (!v.body) {
    dom.validationStatus.textContent = "尚未校验";
    dom.validationStatus.className = "status";
    return;
  }
  const body = v.body;
  if (body.can_run) {
    dom.validationStatus.textContent = "校验通过 · 可运行";
    dom.validationStatus.className = "status status--ok";
  } else {
    const errorDetail = body.error || null;
    const count = Array.isArray(body.diagnostics) ? body.diagnostics.length : 0;
    dom.validationStatus.textContent = `不可运行 · ${count || 1} 个问题`;
    dom.validationStatus.className = "status status--error";
    const list = h("div", { class: "diagnostics" });
    for (const diag of body.diagnostics || []) list.append(makeDiagnosticButton(diag));
    if (!list.childNodes.length && errorDetail) {
      list.append(h("p", { class: "error-title" }, errorDetail.message || "不可运行"));
    }
    dom.diagnostics.append(list);
    if (errorDetail?.suggestion) dom.validationSuggestion.textContent = `建议：${errorDetail.suggestion}`;
    else if (body.suggestion) dom.validationSuggestion.textContent = `建议：${body.suggestion}`;
    if (body.details?.required_bytes !== undefined) {
      dom.validationInfo.append(h("p", { class: "hint mono" },
        `预算 ${body.details.budget_bytes} 字节；预估 ${body.details.estimated_peak_bytes} + 预留 ${body.details.app_reserve_bytes} = ${body.details.required_bytes} 字节`));
    }
    return;
  }
  const period = body.clock_period_s ?? state.clockPeriodS;
  const info = [];
  if (body.fingerprint) {
    dom.validationInfo.dataset.fingerprint = body.fingerprint;
    info.push(h("p", { class: "mono small" }, `设计指纹 ${body.fingerprint}`));
  }
  info.push(h("p", { class: "mono small" },
    `生效设置：mode=${body.mode} history=${body.history} warmup=${body.warmup_slots} acquisition=${body.acquisition_slots} total=${body.total_slots} budget=${body.budget_bytes} B`));
  info.push(h("p", { class: "mono small" },
    `输出范围：[0, ${body.total_slots}) 槽，采集区间 [${body.warmup_slots}, ${body.total_slots})，总时长 ${slotTimeLabel(body.total_slots, period)}`));
  for (const run of body.settings_runs || []) {
    const est = run.estimate || {};
    const peak = est.estimated_peak_bytes;
    const r = run.app_reserve_bytes;
    info.push(h("div", { class: "setting-summary" },
      h("p", { class: "mono small" },
        `测量设置 ${run.name}：plan=${run.plan_version} · config=${run.config_version} · query=${run.query_version ?? "—"}`),
      h("p", { class: "mono small" },
        `估算内存峰值 ${peak ?? "—"} B · 结果/响应预留 ${r ?? "—"} B · 合计 ${Number.isFinite(peak) && Number.isFinite(r) ? peak + r : "—"} B`),
      h("p", { class: "hint" },
        `模式峰值 ${est.mode_peak ?? "—"} 模，末槽 ${est.mode_end_simulated ?? "—"} 模；预热 ${run.warmup_slots} 槽，采集 ${run.acquisition_slots} 槽，运行 ${run.total_slots} 槽；查询数 ${(run.queries || []).length}`),
    ));
  }
  if (body.xingqi) {
    info.push(h("p", { class: "mono small" },
      `星启权重：${body.xingqi.weights_standard ? "标准权重" : "非标准权重（不显示 dB）"}；归一化 ${body.xingqi.vacuum_norm}；零化子顺序 ${(body.xingqi.nullifier_order || []).join(", ")}`));
  }
  if (body.project) {
    const proj = body.project;
    info.push(h("p", { class: "mono small" },
      `组合项目身份 ${proj.identity || "—"} · 定义 ${(proj.definitions || []).length} · 展开实例 ${proj.expansion?.expanded_instances ?? "—"} · 展开事件 ${proj.expansion?.expanded_events ?? "—"}`));
    for (const [path, choice] of Object.entries(proj.model_choices || body.model_choices || {})) {
      info.push(h("p", { class: "mono small" },
        `实例 ${path} 模型：请求 ${choice.requested_model || choice.requested} → 实际 ${choice.actual_model || choice.actual}${choice.reason ? `（${choice.reason}）` : ""}${choice.fallback ? " [逐件回退]" : ""}`));
      for (const rev of choice.calibration_to_review || []) {
        info.push(h("p", { class: "notice notice--warn" },
          `标定待复核 ${path} / ${rev.id}@${rev.version ?? "?"}: ${(rev.reasons || []).join(", ")}`));
      }
    }
    for (const item of proj.diagnostics || []) {
      info.push(h("p", { class: "notice notice--warn" }, `${item.code}: ${item.message}`));
    }
  }
  if (body.execution_order?.length) {
    const details = h("details", { class: "execution-order" },
      h("summary", {}, `执行顺序（${body.execution_order.reduce((n, s) => n + (s.events?.length || 0), 0)} 个事件）`));
    for (const setting of body.execution_order) {
      details.append(h("p", { class: "mono small" }, `设置 ${setting.setting}:`));
      const ol = h("ol", { class: "execution-list" });
      for (const ev of setting.events || []) {
        ol.append(h("li", { class: "mono small" },
          `${ev.kind} ${ev.instance} (rank ${ev.rank})` +
          (ev.inputs?.length ? ` ← ${ev.inputs.map((i) => `${i.delayed ? "延时 " : ""}${i.source_instance}.${i.source_port}→${i.port}`).join(", ")}` : "")));
      }
      details.append(ol);
    }
    info.push(details);
  }
  dom.validationInfo.append(...info);
}

function localErrorBlock(detail) {
  const wrap = h("div", { class: "diagnostics" });
  renderErrorBlock({ detail }, wrap);
  return wrap;
}

function renderRunPanel() {
  if (dom.diagnostics) {
    // validation diagnostics live separately; runtime error is separate.
  }
  if (dom.runError) {
    dom.runError.replaceChildren();
    if (state.runError) renderErrorBlock(state.runError, dom.runError);
  }
  if (!dom.runStatus) return;
  const job = state.activeJob;
  dom.runStatus.replaceChildren();
  dom.runStatus.className = "run-status";
  if (!job) {
    dom.runStatus.append(h("p", { class: "hint" }, "尚未启动运行。"));
    if (dom.progressList) dom.progressList.replaceChildren();
    if (dom.resultsBody) {
      dom.resultsBody.replaceChildren(h("p", { class: "hint" }, "运行完成后将在这里显示记录或理论窗口。"));
    }
    if (dom.resultsMeta) dom.resultsMeta.replaceChildren();
    if (dom.cancelBtn) dom.cancelBtn.disabled = true;
    if (dom.releaseBtn) dom.releaseBtn.disabled = true;
    if (dom.channelSelect) dom.channelSelect.disabled = true;
    return;
  }
  const status = job.snapshot?.status || job.status || "queued";
  const historical = job.submittedSemantic
    && !deepEqual(semanticDesign(currentSemanticTarget()), job.submittedSemantic);
  const statusText = {
    queued: "排队中",
    running: "采集中",
    cancelling: "取消中",
    completed: "已完成",
    failed: "失败",
    cancelled: "取消",
    released: "已释放",
  }[status] || status || "未知";
  dom.runStatus.append(
    h("p", { class: "result-identity mono small", id: "result-identity" },
      `run_id=${job.runId} · design=${job.designId} rev=${job.revision} · mode=${job.mode} · history=${job.history} · 状态：${statusText}`),
  );
  if (historical) {
    dom.runStatus.append(h("p", { class: "notice notice--warn", id: "historical-banner" },
      "历史结果：当前设计已修改，以下结果对应提交时的设计与设置。"));
  }
  if (job.error) {
    const errorBox = h("div", { class: "run-error" });
    renderErrorBlock({ detail: job.error }, errorBox);
    dom.runStatus.append(errorBox);
  }
  if (dom.cancelBtn) dom.cancelBtn.disabled = ["completed", "failed", "cancelled", "released"].includes(status);
  if (dom.releaseBtn) dom.releaseBtn.disabled = !["completed", "failed", "cancelled"].includes(status);
  if (dom.channelSelect) dom.channelSelect.disabled = false;

  if (dom.progressList) {
    dom.progressList.replaceChildren();
    const progress = summarizeProgress(job.snapshot || {});
    for (const item of progress.settings) {
      const raw = (job.snapshot?.settings || []).find((s) => s.name === item.name) || {};
      const stateLabel = {
        not_started: "尚未开始",
        running: "采集中",
        completed: "已完成",
        failed: "失败",
        cancelled: "取消",
      }[item.status] || item.status;
      const last = item.last_slot === null ? "—" : item.last_slot;
      const period = job.clockPeriodS ?? state.clockPeriodS;
      const warm = item.warmup_slots;
      const total = item.total_slots;
      const acq = item.acquisition_slots;
      const line = h("div", { class: "progress-item", "data-setting": item.name, "data-status": item.status },
        h("div", { class: "progress-item__head" },
          h("strong", {}, `设置 ${item.name}`),
          h("span", { class: `badge badge--${item.status}` }, stateLabel),
        ),
        h("p", { class: "mono small", "data-role": "counts" },
          `已完成 ${item.completed_slots}/${total} 槽 · 末槽 ${last} · 预热 ${warm} 槽 · 采集 ${acq} 槽 · 采集区间 [${warm}, ${total})`),
        h("p", { class: "mono small", "data-role": "slots" },
          `总执行 ${total} 槽 · 总时长 ${slotTimeLabel(total, period)} · 末槽时间 ${item.last_slot === null ? "—" : slotTimeLabel(item.last_slot, period)}`),
        raw.finalized ? h("p", { class: "hint" }, "理论窗口已补齐（finalized）") : null,
      );
      dom.progressList.append(line);
    }
    if (!progress.settings.length) {
      dom.progressList.append(h("p", { class: "hint" }, "等待调度..."));
    }
  }
  renderResults();
}

function formatNumber(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return String(value);
}

function formatRecordValue(value) {
  if (value && typeof value === "object" && "re" in value && "im" in value) {
    const re = Number(value.re);
    const im = Number(value.im);
    if (Number.isFinite(re) && Number.isFinite(im)) {
      return `${formatNumber(re)} ${im < 0 ? "-" : "+"} ${formatNumber(Math.abs(im))}i`;
    }
  }
  return formatNumber(value);
}

function resultOptions() {
  if (!dom.channelSelect) return "records";
  return dom.channelSelect.value;
}

function renderResults() {
  if (!dom.resultsBody) return;
  if (dom.resultsMeta) dom.resultsMeta.replaceChildren();
  dom.resultsBody.replaceChildren();
  const job = state.activeJob;
  if (!job) {
    dom.resultsBody.append(h("p", { class: "hint" }, "运行完成后将在这里显示记录或理论窗口。"));
    return;
  }
  if (dom.channelSelect) {
    dom.channelSelect.value = job.resultsChannel || (job.mode === "theory" ? "moments" : "records");
  }
  const selectedChannel = job.resultsChannel || (job.mode === "theory" ? "moments" : "records");
  if (dom.retainedModesWrap) dom.retainedModesWrap.hidden = selectedChannel !== "retained";
  if (dom.resultsMeta) {
    const res = job.results;
    if (res) {
      dom.resultsMeta.append(
        h("span", { class: "mono small" },
          `通道 ${res.channel} · 单位 ${res.unit || "raw"} · 总数 ${res.total_items ?? "—"} · 区间 [${res.start_slot}, ${res.end_slot})`),
      );
    } else if (job.resultsError) {
      dom.resultsMeta.append(h("span", { class: "status status--error" }, job.resultsError));
    }
  }
  if (job.resultsError) {
    dom.resultsBody.append(h("p", { class: "error-title", id: "results-error" }, job.resultsError));
  }
  const res = job.results;
  if (!res) {
    dom.resultsBody.append(h("p", { class: "hint" }, "等待结果数据..."));
    return;
  }
  const items = Array.isArray(res.items) ? res.items : [];
  if (res.truncated) {
    dom.resultsBody.append(h("p", { class: "notice notice--warn", id: "results-truncated" },
      `结果较大，仅加载前 ${items.length} 条，共 ${res.total_items ?? "未知"} 条；其余条目已截断，可在后端按区间或游标查询剩余结果。`));
  }
  if (selectedChannel === "records") {
    renderRecordsResults(res, items, job);
  } else if (selectedChannel === "moments") {
    renderMomentsResults(res, items, job);
  } else {
    renderRetainedResults(res, items, job);
  }
}

function renderRecordsResults(res, items, job) {
  if (!items.length) {
    const note = job.status && !["completed"].includes(job.status)
      ? "尚无可提交的单轮记录（采集中）。"
      : "没有单轮记录：当前设计可能没有测量节点。";
    dom.resultsBody.append(h("p", { class: "hint" }, note));
    return;
  }
  const table = h("table", { class: "result-table", id: "records-table" },
    h("thead", {}, h("tr", {},
      h("th", {}, "设置"), h("th", {}, "slot"), h("th", {}, "实例"), h("th", {}, "端口"),
      h("th", {}, "操作"), h("th", {}, "读数"), h("th", {}, "单位"),
    )));
  const tbody = h("tbody");
  for (const item of items) {
    const valueText = formatRecordValue(item.value);
    const tr = h("tr", {
      "data-setting": item.setting ?? "",
      "data-slot": item.slot ?? "",
      "data-instance": item.instance ?? "",
      "data-port": item.port ?? "",
      "data-op": item.op ?? "",
    },
      h("td", { class: "mono" }, item.setting ?? "—"),
      h("td", { class: "mono" }, String(item.slot ?? "—")),
      h("td", { class: "mono" }, item.instance ?? "—"),
      h("td", { class: "mono" }, item.port ?? "—"),
      h("td", { class: "mono" }, item.op ?? "—"),
      h("td", { class: "mono", "data-value": valueText }, valueText),
      h("td", { class: "mono" }, res.unit || "raw"),
    );
    tbody.append(tr);
  }
  table.append(tbody);
  dom.resultsBody.append(h("div", { class: "table-wrap" }, table));
}

function renderMomentsResults(res, items, job) {
  if (!items.length) {
    dom.resultsBody.append(h("p", { class: "hint" },
      job.status && !["completed"].includes(job.status)
        ? "理论窗口尚未提交（采集中）。"
        : "没有理论矩窗口。"));
    return;
  }
  const xg = job.xingqi;
  for (const item of items) {
    const names = Array.isArray(item.target_names) ? item.target_names : [];
    const standard = xg?.weights_standard === true && xg?.vacuum_norm === 2;
    const isNullifier = standard && names.length > 0
      && names.every((n) => /^delta_[xp]_[12]$/.test(String(n)));
    const summary = summarizeWindow(item, {
      xingqi: isNullifier,
      standard: isNullifier,
      vacuumNorm: xg?.vacuum_norm ?? 2,
    });
    const statusLabel = summary.valid ? "有效" : {
      incomplete: "未完成（窗口尚未提交完整）",
      not_started: "尚未开始",
      non_finite: "无效（非有限结果）",
    }[summary.reason] || `无效（${summary.reason}）`;
    const card = h("article", {
      class: `moment-card${summary.valid ? " is-valid" : " is-invalid"}`,
      "data-setting": item.setting ?? "",
      "data-query": item.query ?? "",
      "data-start-slot": summary.start_slot,
      "data-end-slot": summary.end_slot,
      "data-valid": summary.valid ? "true" : "false",
      "data-reason": summary.reason || "",
    });
    card.append(h("h3", { class: "moment-card__title" },
      `${item.setting ?? "default"} · ${item.query ?? "query"}`));
    card.append(
      h("p", { class: "mono small" }, `区间 ${summary.range}（结束槽不含）· 状态：${statusLabel}`),
      h("p", { class: "mono small" }, `目标顺序：${summary.target_names.join(", ") || "—"}`),
    );
    const unitMap = res.target_units && typeof res.target_units === "object"
      ? res.target_units[item.query] : null;
    if (unitMap && summary.target_names.some((n) => unitMap[n] && unitMap[n] !== "raw")) {
      card.append(h("p", { class: "mono small" },
        `目标单位：${summary.target_names.map((n) => `${n}=${unitMap[n] ?? "raw"}`).join(", ")}`));
    }
    if (!summary.valid) {
      card.append(h("p", { class: "hint" }, "无效窗口不输出统计量，也不计算零化子 dB。"));
      dom.resultsBody.append(card);
      continue;
    }
    const meanTable = h("table", { class: "result-table result-table--compact" },
      h("thead", {}, h("tr", {}, h("th", {}, "目标"), h("th", {}, "均值"), h("th", {}, "方差"),
        isNullifier ? h("th", {}, "零化子 dB") : null)),
    );
    const meanBody = h("tbody");
    summary.target_names.forEach((name, idx) => {
      const db = isNullifier && summary.db ? summary.db[idx] : null;
      const dbCell = h("td", { class: "mono" });
      if (db !== null && db !== undefined) {
        dbCell.setAttribute("data-value", String(db));
        dbCell.setAttribute("data-db", "true");
        dbCell.textContent = `${db.toFixed(9)} dB`;
      } else {
        dbCell.textContent = "—";
      }
      meanBody.append(h("tr", { "data-target": name },
        h("td", { class: "mono" }, name),
        h("td", { class: "mono", "data-value": formatNumber(summary.mean[idx]) }, formatNumber(summary.mean[idx])),
        h("td", { class: "mono", "data-value": formatNumber(summary.variance[idx]) }, formatNumber(summary.variance[idx])),
        isNullifier ? dbCell : null,
      ));
    });
    meanTable.append(meanBody);
    card.append(h("div", { class: "table-wrap" }, meanTable));
    if (xg && !standard && String(item.query || "").includes("nullifiers")) {
      card.append(h("p", { class: "notice notice--warn" },
        "星启版权重或归一化已修改，仅显示原始统计量，不给出 dB 结论。"));
    }
    if (xg && standard && isNullifier) {
      card.append(h("p", { class: "hint" }, `真空归一化 ${xg.vacuum_norm}；dB = -10 log10(var / 2)，仅标准四路权重下成立。`));
    }
    const covTable = h("table", { class: "result-table result-table--compact cov-table" });
    const headRow = h("tr", {}, h("th", {}, "协方差"), ...summary.target_names.map((n) => h("th", {}, n)));
    covTable.append(h("thead", {}, headRow));
    const covBody = h("tbody");
    summary.covariance.forEach((row, r) => {
      covBody.append(h("tr", {}, h("th", {}, summary.target_names[r]),
        ...row.map((val) => h("td", { class: "mono", "data-value": formatNumber(val) }, formatNumber(val)))));
    });
    covTable.append(covBody);
    card.append(h("div", { class: "table-wrap" }, covTable));
    dom.resultsBody.append(card);
  }
}

function renderRetainedResults(res, items, job) {
  if (!items.length) {
    dom.resultsBody.append(h("p", { class: "hint" },
      "没有保留态。保留态需要 history=full、网络包含保留端，并在全历史中查询。"));
    return;
  }
  const shown = items.slice(0, 50);
  for (const item of shown) {
    const card = h("article", { class: "moment-card retained-card", "data-slot": item.slot ?? "", "data-setting": item.setting ?? "" });
    card.append(h("h3", { class: "moment-card__title" },
      `${item.setting ?? "default"} · 槽 ${item.slot} · 保留输出`));
    card.append(h("p", { class: "mono small" }, `mode_keys: ${(item.mode_keys || []).join(", ")}`));
    card.append(h("p", { class: "mono small" }, `output_keys: ${(item.output_keys || []).join(", ")}`));
    card.append(h("p", { class: "mono small" }, `ordering: ${item.ordering || "xxpp"}`));
    const mean = Array.isArray(item.mean) ? item.mean : [];
    const cov = Array.isArray(item.covariance) ? item.covariance : [];
    const meanRow = h("p", { class: "mono small" }, "mean: ",
      ...mean.map((v) => h("span", { "data-value": formatNumber(v) }, `${formatNumber(v)} `)));
    card.append(meanRow);
    const table = h("table", { class: "result-table result-table--compact" });
    table.append(h("tbody", {}, ...cov.map((row, r) => h("tr", {},
      h("th", {}, String(r)),
      ...row.map((v) => h("td", { class: "mono", "data-value": formatNumber(v) }, formatNumber(v)))))));
    card.append(h("div", { class: "table-wrap" }, table));
    dom.resultsBody.append(card);
  }
  if (items.length > shown.length) {
    dom.resultsBody.append(h("p", { class: "hint" },
      `仅显示前 ${shown.length} 条，共 ${items.length} 条保留态；可用 API 分页/窗口查询完整数据。`));
  }
}

function projectForRun() {
  if (state.scope && state.rootProject) return state.rootProject;
  return state.design;
}

async function runValidate() {
  const target = projectForRun();
  const projectMode = isV2Project(target);
  const payload = projectMode
    ? { project: target, settings: collectSettings(false, false).settings }
    : { design: target, settings: collectSettings(false, false).settings };
  const seq = validationGuard.next();
  state.validation.pending = true;
  state.validation.error = null;
  renderValidationState();
  await requestLab(projectMode ? "/network/projects/validate" : "/network/validate", {
    payload,
    seq,
    guard: validationGuard,
    fetchImpl: globalThis.fetch,
    onOk: (body) => {
      if (!validationGuard.isCurrent(seq)) return;
      state.validation.pending = false;
      state.validation.checked = true;
      state.validation.body = body;
      state.validation.error = null;
      renderValidationState();
      renderComponentInspector();
    },
    onError: (err) => {
      if (!validationGuard.isCurrent(seq)) return;
      state.validation.pending = false;
      state.validation.checked = true;
      state.validation.body = null;
      state.validation.error = err;
      renderValidationState();
      renderComponentInspector();
    },
  }).catch(() => {});
}

async function startRun() {
  if (state.submitting) return;
  const collected = collectSettings(true, false);
  state.runError = null;
  if (!collected.valid) {
    state.runError = {
      detail: {
        code: "invalid_settings",
        message: collected.error,
        diagnostics: [{ code: "invalid_settings", message: collected.error, instance: null, port: null, connection_id: null, path: "settings", slot_range: null }],
        suggestion: "修正运行设置中的非法输入后再启动。",
        details: {},
      },
    };
    renderRunPanel();
    return;
  }
  state.submitting = true;
  updateToolbar();
  const target = projectForRun();
  const projectMode = isV2Project(target);
  const designSnapshot = clone(target);
  const settings = collected.settings;
  const seq = runGuard.next();
  await requestLab(projectMode ? "/network/projects/runs" : "/network/runs", {
    payload: projectMode
      ? { project: designSnapshot, settings }
      : { design: designSnapshot, settings },
    seq,
    guard: runGuard,
    fetchImpl: globalThis.fetch,
    onOk: (body) => {
      if (!runGuard.isCurrent(seq)) return;
      state.submitting = false;
      state.runError = null;
      beginActiveJob(body, designSnapshot);
    },
    onError: (err) => {
      if (!runGuard.isCurrent(seq)) return;
      state.submitting = false;
      state.runError = err;
      setStatus("启动运行失败", "error");
      renderRunPanel();
      updateToolbar();
    },
  });
}

function beginActiveJob(snapshot, designSnapshot) {
  state.jobToken += 1;
  const token = state.jobToken;
  const totalSlots = snapshot.total_slots ?? ((snapshot.warmup_slots ?? 0) + (snapshot.acquisition_slots ?? 0));
  const job = {
    token,
    runId: snapshot.run_id,
    designId: snapshot.design_id,
    revision: snapshot.revision,
    fingerprint: snapshot.fingerprint,
    mode: snapshot.mode,
    history: snapshot.history,
    settings: snapshot.identities || snapshot.settings || [],
    totalSlots,
    clockPeriodS: state.schema?.clock_period_s ?? state.clockPeriodS,
    xingqi: snapshot.xingqi || null,
    snapshot,
    status: snapshot.status || "queued",
    submittedSemantic: clone(semanticDesign(designSnapshot)),
    resultsChannel: snapshot.mode === "theory" ? "moments" : "records",
    retainedModes: "",
    results: null,
    resultsError: null,
    error: null,
    pollErrors: 0,
  };
  state.activeJob = job;
  if (dom.channelSelect) {
    dom.channelSelect.value = job.resultsChannel;
  }
  setStatus(`已提交运行 ${job.runId}`);
  renderRunPanel();
  updateToolbar();
  pollJob(job, token);
}

async function pollJob(job, token) {
  const isActive = () => state.activeJob === job && state.jobToken === token;
  if (!isActive()) return;
  if (job.status === "released") return;
  // 1) status GET; parse JSON completely before the identity check.
  let statusResp;
  try {
    const resp = await fetch(`/network/runs/${encodeURIComponent(job.runId)}`, { method: "GET" });
    let body = null;
    try { body = await resp.json(); } catch { body = null; }
    if (!isActive()) return;
    if (!resp.ok) {
      const detail = body && body.detail !== undefined ? body.detail : null;
      job.error = { detail };
      job.status = "failed";
      job.snapshot = { ...(job.snapshot || {}), status: "failed" };
      renderRunPanel();
      return;
    }
    statusResp = body;
  } catch (err) {
    if (!isActive()) return;
    job.pollErrors += 1;
    if (job.pollErrors <= 5) {
      setStatus(`查询进度暂时失败，正在重试（${job.pollErrors}/5）`, "warn");
      setTimeout(() => { if (isActive()) pollJob(job, token); }, 300);
      return;
    }
    job.error = { detail: { code: "network_error", message: "查询运行进度失败", diagnostics: [], suggestion: "检查服务连接后重新查询。", details: {} } };
    renderRunPanel();
    return;
  }
  job.pollErrors = 0;
  if (!acceptUpdate(job, statusResp)) return;
  job.snapshot = statusResp;
  job.status = statusResp.status;
  if (statusResp.error) job.error = { detail: statusResp.error };
  else if (statusResp.status === "failed" && !job.error) job.error = { detail: { code: "run_failed", message: "运行失败", diagnostics: [], suggestion: null, details: {} } };
  else if (statusResp.status !== "failed") job.error = null;
  renderRunPanel();
  // 2) results GET (identity checked again after parse).
  if (["running", "completed", "failed", "cancelled", "cancelling"].includes(job.status)) {
    await fetchResults(job, token);
    if (!isActive()) return;
  }
  const terminal = ["completed", "failed", "cancelled", "released"].includes(job.status);
  if (terminal) {
    if (dom.progressList) renderRunPanel();
    return;
  }
  setTimeout(() => { if (isActive()) pollJob(job, token); }, POLL_MS);
}

async function fetchResults(job, token) {
  const channel = job.resultsChannel || (job.mode === "theory" ? "moments" : "records");
  const terminal = ["completed", "failed", "cancelled"].includes(job.status);
  let cursor = null;
  const allItems = [];
  let first = null;
  let pages = 0;
  let truncated = false;
  do {
    const params = new URLSearchParams({
      channel,
      start_slot: "0",
      end_slot: String(job.totalSlots),
      limit: "500",
    });
    if (cursor) params.set("cursor", cursor);
    if (channel === "retained" && job.retainedModes.trim()) {
      params.set("modes", job.retainedModes.trim());
    }
    let resp;
    try {
      resp = await fetch(`/network/runs/${encodeURIComponent(job.runId)}/results?${params.toString()}`, { method: "GET" });
    } catch (err) {
      if (state.activeJob !== job || state.jobToken !== token) return;
      job.resultsError = "查询结果暂时失败，下一轮重试";
      renderRunPanel();
      return;
    }
    let body = null;
    try { body = await resp.json(); } catch { body = null; }
    // parse complete before identity acceptance; stale response cannot overwrite.
    if (state.activeJob !== job || state.jobToken !== token) return;
    if (!resp.ok) {
      const detail = body && body.detail !== undefined ? body.detail : null;
      job.resultsError = detail?.message || `结果查询失败（HTTP ${resp.status}）`;
      renderRunPanel();
      return;
    }
    if (!acceptUpdate(job, body)) return;
    if (!first) first = body;
    if (body.channel !== channel) return;
    allItems.push(...(Array.isArray(body.items) ? body.items : []));
    cursor = body.next_cursor || null;
    pages += 1;
    if (!terminal) break;
    if (pages >= MAX_FETCH_PAGES) {
      truncated = Boolean(cursor);
      break;
    }
  } while (cursor);
  if (state.activeJob !== job || state.jobToken !== token) return;
  if (first) {
    job.results = {
      ...first,
      items: allItems,
      next_cursor: cursor,
      truncated,
      loaded_items: allItems.length,
    };
    job.resultsError = null;
    job.totalSlots = first.end_slot ?? job.totalSlots;
    renderRunPanel();
  }
}

async function refetchResultsForCurrent() {
  const job = state.activeJob;
  if (!job) return;
  job.results = null;
  job.resultsError = null;
  await fetchResults(job, job.token);
}

function cancelOrRelease() {
  const job = state.activeJob;
  if (!job) return;
  const terminal = ["completed", "failed", "cancelled", "released"].includes(job.status);
  if (terminal) {
    fetch(`/network/runs/${encodeURIComponent(job.runId)}`, { method: "DELETE" })
      .then(async (resp) => {
        let body = null;
        try { body = await resp.json(); } catch { body = null; }
        if (state.activeJob !== job) return;
        if (!resp.ok) {
          job.error = { detail: body?.detail || { code: "release_failed", message: "释放失败", diagnostics: [] } };
          renderRunPanel();
          return;
        }
        state.jobToken += 1;
        job.status = "released";
        job.snapshot = { ...(job.snapshot || {}), status: "released" };
        job.results = null;
        setStatus("已释放运行结果");
        renderRunPanel();
        updateToolbar();
      })
      .catch(() => {
        if (state.activeJob !== job) return;
        setStatus("释放请求失败", "error");
      });
    return;
  }
  setStatus("正在请求取消运行...");
  fetch(`/network/runs/${encodeURIComponent(job.runId)}`, { method: "DELETE" })
    .then(async (resp) => {
      let body = null;
      try { body = await resp.json(); } catch { body = null; }
      if (state.activeJob !== job) return;
      if (!resp.ok) {
        job.error = { detail: body?.detail || { code: "cancel_failed", message: "取消失败", diagnostics: [] } };
        renderRunPanel();
        return;
      }
      setStatus("已请求取消，等待当前槽提交完成");
      if (body && body.status) {
        job.snapshot = { ...(job.snapshot || {}), ...body };
        job.status = body.status;
        renderRunPanel();
        if (["cancelled", "completed", "failed"].includes(job.status)) {
          fetchResults(job, job.token);
        }
      }
    })
    .catch(() => {
      if (state.activeJob !== job) return;
      setStatus("取消请求失败", "error");
    });
}

function newBlankDesign() {
  if (state.dirty && !window.confirm("当前画布有未保存修改，确定新建空白画布并放弃这些修改吗？")) {
    setStatus("已取消新建，保留当前画布与撤销记录");
    return;
  }
  state.design = blankDesign({});
  state.scope = null;
  state.rootProject = null;
  state.componentNotice = null;
  state.history.clear();
  state.selection = new Set();
  state.pendingPort = null;
  state.diagnostic = null;
  state.dirty = false;
  state.copyNotice = null;
  state.titleSnapshot = null;
  state.validation = { pending: false, body: null, error: null, checked: false };
  state.runError = null;
  if (state.submitting) state.submitting = false;
  renderAll();
  if (dom.titleInput) dom.titleInput.value = "";
  if (dom.status) setStatus("已新建空白画布");
  scheduleValidate(0);
}

function saveDesign() {
  const payload = clone(state.scope && state.rootProject ? state.rootProject : state.design);
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${payload.design_id || "optical_network"}.json`;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  state.dirty = false;
  setStatus(`已导出 ${a.download}`);
}

function clampCoord(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return 0;
  return Math.max(-1e6, Math.min(1e6, value));
}

function requireViewNumber(value, label) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new Error(`${label} 必须是有限实数；当前画布未改变`);
  }
  return value;
}

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function loadError(message) {
  return new Error(`${message}；当前画布未改变`);
}

function rejectUnknownFields(obj, allowed, prefix) {
  for (const key of Object.keys(obj)) {
    if (!allowed.has(key)) {
      const path = prefix ? `${prefix}.${key}` : key;
      throw loadError(`文件包含不支持的字段 ${path}`);
    }
  }
}

function requireNonEmptyString(value, label) {
  if (typeof value !== "string" || !value) {
    throw loadError(`${label} 必须是非空字符串`);
  }
  return value;
}

function requireFiniteNumber(value, label) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw loadError(`${label} 必须是有限实数`);
  }
  return value;
}

function requireNonNegInt(value, label, minimum = 0) {
  if (typeof value !== "number" || !Number.isInteger(value) || value < minimum) {
    throw loadError(`${label} 必须是不小于 ${minimum} 的整数`);
  }
  return value;
}

function validateReadoutParam(value, path) {
  if (!isPlainObject(value)) {
    throw loadError(`${path} 必须是对象`);
  }
  rejectUnknownFields(
    value,
    new Set(["instance", "port", "gain", "offset", "visible_after", "control_delay", "initial"]),
    path,
  );
  requireNonEmptyString(value.instance, `${path}.instance`);
  if (value.port !== undefined && value.port !== null && typeof value.port !== "string") {
    throw loadError(`${path}.port 必须是字符串或 null`);
  }
  if (value.gain !== undefined) requireFiniteNumber(value.gain, `${path}.gain`);
  if (value.offset !== undefined) requireFiniteNumber(value.offset, `${path}.offset`);
  if (value.visible_after !== undefined) {
    requireNonNegInt(value.visible_after, `${path}.visible_after`);
  }
  if (value.control_delay !== undefined) {
    requireNonNegInt(value.control_delay, `${path}.control_delay`);
  }
  if (value.initial !== undefined && value.initial !== null) {
    requireFiniteNumber(value.initial, `${path}.initial`);
  }
}

function validateParamValue(spec, value, path) {
  if (isPlainObject(value) && "$readout" in value) {
    if (spec.bindable !== true || Object.keys(value).length !== 1) {
      throw loadError(`${path} 的读数引用格式非法`);
    }
    validateReadoutParam(value.$readout, `${path}.$readout`);
    return;
  }
  if (spec.type === "complex") {
    if (!Array.isArray(value) || value.length !== 2) {
      throw loadError(`${path} 必须是 [re, im] 复数`);
    }
    requireFiniteNumber(value[0], `${path}[0]`);
    requireFiniteNumber(value[1], `${path}[1]`);
    return;
  }
  if (spec.type === "integer") {
    if (typeof value !== "number" || !Number.isInteger(value)) {
      throw loadError(`${path} 必须是整数`);
    }
    const minimum = spec.domain?.min;
    if (typeof minimum === "number" && value < minimum) {
      throw loadError(`${path} 必须是不小于 ${minimum} 的整数`);
    }
    return;
  }
  requireFiniteNumber(value, path);
  if (spec.domain?.kind === "range") {
    if (value < spec.domain.min || value > spec.domain.max) {
      throw loadError(`${path} 必须在 [${spec.domain.min}, ${spec.domain.max}] 内`);
    }
  }
}

function normalizeLoadedBases(raw) {
  if (raw === undefined || raw === null) {
    return [{
      name: "discrete_orthogonal",
      kind: "discrete",
      orthogonal: true,
      windows: [[0, 1]],
      period_s: null,
    }];
  }
  if (!Array.isArray(raw)) throw loadError("network.bases 必须是数组");
  if (!raw.length) throw loadError("network.bases 至少需要一个时间基底");
  const out = [];
  const seen = new Set();
  raw.forEach((item, index) => {
    const path = `network.bases[${index}]`;
    if (!isPlainObject(item)) throw loadError(`${path} 必须是对象`);
    rejectUnknownFields(item, new Set(["name", "kind", "orthogonal", "windows", "period_s"]), path);
    const name = requireNonEmptyString(item.name, `${path}.name`);
    if (seen.has(name)) throw loadError(`重复的基底 ${name}`);
    seen.add(name);
    const kind = item.kind ?? "discrete";
    if (kind !== "discrete") throw loadError(`基底 ${name} 只支持离散正交时间模`);
    if ((item.orthogonal ?? true) !== true) throw loadError(`基底 ${name} 必须正交`);
    const windows = item.windows ?? [[0, 1]];
    if (!Array.isArray(windows) || !windows.length) {
      throw loadError(`${path}.windows 必须是非空数组`);
    }
    windows.forEach((window, widx) => {
      const wpath = `${path}.windows[${widx}]`;
      if (!Array.isArray(window) || window.length !== 2) {
        throw loadError(`${wpath} 时间窗必须是 [start, end]`);
      }
      requireNonNegInt(window[0], `${wpath}[0]`);
      requireNonNegInt(window[1], `${wpath}[1]`);
      if (window[0] >= window[1]) throw loadError(`${wpath} 时间窗必须满足 start < end`);
    });
    if (windows.length !== 1 || windows[0][0] !== 0 || windows[0][1] !== 1) {
      throw loadError(`${path}.windows 当前只支持每槽单个 (0, 1) 正交时间窗`);
    }
    let period = null;
    if (item.period_s !== undefined && item.period_s !== null) {
      period = requireFiniteNumber(item.period_s, `${path}.period_s`);
      if (period <= 0) throw loadError(`${path}.period_s 必须为正`);
    }
    out.push({ name, kind: "discrete", orthogonal: true, windows: [[0, 1]], period_s: period });
  });
  return out;
}

function normalizeLoadedObservations(raw) {
  const rawObs = raw === undefined || raw === null ? {} : raw;
  if (!isPlainObject(rawObs)) throw loadError("observations 必须是对象");
  rejectUnknownFields(rawObs, new Set(["targets", "start_slot", "xingqi"]), "observations");
  const rawTargets = rawObs.targets ?? [];
  if (!Array.isArray(rawTargets)) throw loadError("observations.targets 必须是数组");
  const targets = rawTargets.map((item, index) => {
    const path = `observations.targets[${index}]`;
    if (!isPlainObject(item)) throw loadError(`${path} 必须是对象`);
    rejectUnknownFields(item, new Set(["name", "unit", "terms"]), path);
    const name = requireNonEmptyString(item.name, `${path}.name`);
    const unit = item.unit === undefined ? "raw" : requireNonEmptyString(item.unit, `${path}.unit`);
    if (!Array.isArray(item.terms)) throw loadError(`${path}.terms 必须是数组`);
    const terms = item.terms.map((term, tidx) => {
      const tpath = `${path}.terms[${tidx}]`;
      if (!isPlainObject(term)) throw loadError(`${tpath} 必须是对象`);
      rejectUnknownFields(term, new Set(["instance", "port", "offset", "weight"]), tpath);
      const instance = requireNonEmptyString(term.instance, `${tpath}.instance`);
      const port = term.port === undefined ? "out" : term.port;
      if (port !== null && typeof port !== "string") {
        throw loadError(`${tpath}.port 必须是字符串或 null`);
      }
      const offset = term.offset === undefined ? 0 : requireNonNegInt(term.offset, `${tpath}.offset`);
      const weight = term.weight === undefined ? 1.0 : requireFiniteNumber(term.weight, `${tpath}.weight`);
      return { instance, port, offset, weight };
    });
    return { name, unit, terms };
  });
  const rawStartSlot = rawObs.start_slot;
  let startSlot = null;
  if (rawStartSlot !== null && rawStartSlot !== undefined) {
    if (typeof rawStartSlot !== "number" || !Number.isInteger(rawStartSlot) || rawStartSlot < 0) {
      throw loadError("observations.start_slot 必须是非负整数");
    }
    startSlot = rawStartSlot;
  }
  const rawXg = rawObs.xingqi;
  let xingqi = null;
  if (rawXg !== undefined && rawXg !== null) {
    if (!isPlainObject(rawXg)) throw loadError("observations.xingqi 必须是对象");
    rejectUnknownFields(rawXg, new Set(["roles", "readout_offset"]), "observations.xingqi");
    const rawRoles = rawXg.roles ?? {};
    if (!isPlainObject(rawRoles)) throw loadError("observations.xingqi.roles 必须是对象");
    rejectUnknownFields(rawRoles, new Set(["A", "B", "C", "D"]), "observations.xingqi.roles");
    const roles = {};
    for (const key of ["A", "B", "C", "D"]) {
      const value = rawRoles[key];
      if (value !== undefined && value !== null) {
        requireNonEmptyString(value, `observations.xingqi.roles.${key}`);
        roles[key] = value;
      } else {
        roles[key] = null;
      }
    }
    let readoutOffset = 128;
    if (rawXg.readout_offset !== undefined) {
      if (typeof rawXg.readout_offset !== "number"
          || !Number.isInteger(rawXg.readout_offset) || rawXg.readout_offset < 0) {
        throw loadError("observations.xingqi.readout_offset 必须是非负整数");
      }
      readoutOffset = rawXg.readout_offset;
    }
    xingqi = { roles, readout_offset: readoutOffset };
  }
  return { targets, start_slot: startSlot, xingqi };
}

function normalizeLoadedRunDefaults(raw) {
  const defaults = blankDesign().run_defaults;
  if (raw === undefined || raw === null) return defaults;
  if (!isPlainObject(raw)) throw loadError("run_defaults 必须是对象");
  rejectUnknownFields(raw, new Set([
    "mode", "warmup_slots", "acquisition_slots", "history", "budget_bytes",
    "seed", "repeat", "gate_impl", "check_policy", "quadratures",
  ]), "run_defaults");
  const mode = raw.mode ?? defaults.mode;
  if (mode !== "theory" && mode !== "sample") throw loadError("run_defaults.mode 必须是 theory 或 sample");
  const warmup = raw.warmup_slots === undefined
    ? defaults.warmup_slots : requireNonNegInt(raw.warmup_slots, "run_defaults.warmup_slots");
  const acquisition = raw.acquisition_slots === undefined
    ? defaults.acquisition_slots : requireNonNegInt(raw.acquisition_slots, "run_defaults.acquisition_slots", 1);
  const history = raw.history ?? defaults.history;
  if (history !== "bounded" && history !== "full") {
    throw loadError("run_defaults.history 必须是 bounded 或 full");
  }
  const budget = raw.budget_bytes === undefined || raw.budget_bytes === null
    ? null : requireNonNegInt(raw.budget_bytes, "run_defaults.budget_bytes", 1);
  const seed = raw.seed === undefined
    ? defaults.seed : requireNonNegInt(raw.seed, "run_defaults.seed");
  const repeat = raw.repeat === undefined
    ? defaults.repeat : requireNonNegInt(raw.repeat, "run_defaults.repeat");
  const gate = raw.gate_impl ?? defaults.gate_impl;
  if (gate !== "local" && gate !== "dense") throw loadError("run_defaults.gate_impl 必须是 local 或 dense");
  const check = raw.check_policy ?? defaults.check_policy;
  if (check !== "slot" && check !== "strict") {
    throw loadError("run_defaults.check_policy 必须是 slot 或 strict");
  }
  const rawQuads = raw.quadratures ?? defaults.quadratures;
  if (!Array.isArray(rawQuads)) throw loadError("run_defaults.quadratures 必须是数组");
  const quadratures = [];
  rawQuads.forEach((quad, index) => {
    if ((quad !== "x" && quad !== "p") || quadratures.includes(quad)) {
      throw loadError(`run_defaults.quadratures[${index}] 只能是互不重复的 x 或 p`);
    }
    quadratures.push(quad);
  });
  return {
    mode,
    warmup_slots: warmup,
    acquisition_slots: acquisition,
    history,
    budget_bytes: budget,
    seed,
    repeat,
    gate_impl: gate,
    check_policy: check,
    quadratures,
  };
}

export function normalizeLoadedDesign(parsed, devices = state.devices) {
  if (!isPlainObject(parsed)) {
    throw loadError("文件内容不是对象");
  }
  if (parsed.schema !== undefined && parsed.schema !== "optical_network_v1") {
    throw loadError(`不支持的文件格式 ${parsed.schema}`);
  }
  rejectUnknownFields(parsed, new Set([
    "schema", "design_id", "revision", "library_version",
    "network", "layout", "observations", "run_defaults",
  ]), "");
  if (parsed.library_version !== undefined && typeof parsed.library_version !== "string") {
    throw loadError("library_version 必须是字符串");
  }
  if (typeof parsed.design_id !== "string" || !parsed.design_id) {
    throw loadError("缺少有效的 design_id");
  }
  const designId = parsed.design_id;
  const revision = parsed.revision === undefined
    ? 0 : requireNonNegInt(parsed.revision, "revision");
  if (!isPlainObject(parsed.network)
      || !Array.isArray(parsed.network.instances)
      || !Array.isArray(parsed.network.connections)) {
    throw loadError("文件缺少有效的 network.instances/connections");
  }
  rejectUnknownFields(
    parsed.network,
    new Set(["clock_period_s", "bases", "instances", "connections", "external_ports"]),
    "network",
  );
  const catalogDevices = devices || {};
  let clockPeriod = 40e-9;
  if (parsed.network.clock_period_s !== undefined) {
    clockPeriod = requireFiniteNumber(parsed.network.clock_period_s, "network.clock_period_s");
    if (clockPeriod <= 0) throw loadError("network.clock_period_s 必须为正");
  }
  const bases = normalizeLoadedBases(parsed.network.bases);
  const baseNames = new Set(bases.map((b) => b.name));
  const externalPorts = parsed.network.external_ports ?? [];
  if (!Array.isArray(externalPorts)) throw loadError("network.external_ports 必须是数组");
  if (externalPorts.length) {
    throw loadError("当前版本不支持把未实现封装当作有效器件，请先留空 network.external_ports");
  }
  const instanceIds = new Set();
  const instanceKinds = new Map();
  const instances = parsed.network.instances.map((inst, index) => {
    const path = `network.instances[${index}]`;
    if (!isPlainObject(inst)) throw loadError(`${path} 必须是对象`);
    rejectUnknownFields(inst, new Set(["id", "kind", "version", "basis", "params"]), path);
    const id = requireNonEmptyString(inst.id, `${path}.id`);
    if (instanceIds.has(id)) throw loadError(`重复的实例 ID ${id}`);
    instanceIds.add(id);
    const kind = requireNonEmptyString(inst.kind, `${path}.kind`);
    const device = catalogDevices[kind];
    if (!device) throw loadError(`文件包含未知器件类型 ${kind}`);
    const version = inst.version === undefined ? device.version : inst.version;
    if (typeof version !== "number" || !Number.isInteger(version)) {
      throw loadError(`${path}.version 必须是整数`);
    }
    if (version !== device.version) {
      throw loadError(`${kind} 只支持版本 ${device.version}`);
    }
    const basis = inst.basis ?? "discrete_orthogonal";
    if (typeof basis !== "string" || !baseNames.has(basis)) {
      throw loadError(`实例 ${id} 使用了未声明的基底 ${basis}`);
    }
    const params = inst.params === undefined ? {} : inst.params;
    if (!isPlainObject(params)) throw loadError(`${path}.params 必须是对象`);
    for (const [key, value] of Object.entries(params)) {
      const specs = device.params || {};
      if (!(key in specs)) throw loadError(`${kind} 不支持参数 ${key}`);
      validateParamValue(specs[key], value, `${path}.params.${key}`);
    }
    instanceKinds.set(id, kind);
    return { id, kind, version, basis, params: clone(params) };
  });
  const connectionIds = new Set();
  const connections = parsed.network.connections.map((conn, index) => {
    const path = `network.connections[${index}]`;
    if (!isPlainObject(conn)) throw loadError(`${path} 必须是对象`);
    rejectUnknownFields(conn, new Set(["id", "source", "target"]), path);
    const id = requireNonEmptyString(conn.id, `${path}.id`);
    if (connectionIds.has(id)) throw loadError(`重复的连线 ID ${id}`);
    connectionIds.add(id);
    const endpoints = [];
    for (const [key, direction] of [["source", "out"], ["target", "in"]]) {
      const epath = `${path}.${key}`;
      const endpoint = conn[key];
      if (!Array.isArray(endpoint) || endpoint.length !== 2
          || typeof endpoint[0] !== "string" || typeof endpoint[1] !== "string") {
        throw loadError(`${epath} 必须是 [实例 ID, 端口名]`);
      }
      const [instId, portName] = endpoint;
      if (!instanceKinds.has(instId)) {
        throw loadError(`连线 ${id} 引用了不存在的实例 ${instId}`);
      }
      const device = catalogDevices[instanceKinds.get(instId)];
      const port = (device?.ports || []).find((p) => p.name === portName);
      if (!port || port.direction !== direction) {
        throw loadError(`实例 ${instId} 没有方向为 ${direction} 的端口 ${portName}`);
      }
      endpoints.push([instId, portName]);
    }
    return { id, source: endpoints[0], target: endpoints[1] };
  });
  const rawLayout = parsed.layout === undefined || parsed.layout === null ? {} : parsed.layout;
  if (!isPlainObject(rawLayout)) throw loadError("layout 必须是对象");
  rejectUnknownFields(rawLayout, new Set(["title", "nodes", "view", "wires"]), "layout");
  const title = rawLayout.title ?? "";
  if (typeof title !== "string") throw loadError("layout.title 必须是字符串");
  const rawNodes = rawLayout.nodes ?? {};
  if (!isPlainObject(rawNodes)) throw loadError("layout.nodes 必须是对象");
  const nodes = {};
  for (const [nodeId, item] of Object.entries(rawNodes)) {
    const path = `layout.nodes.${nodeId}`;
    if (!instanceIds.has(nodeId)) throw loadError(`布局引用了不存在的实例 ${nodeId}`);
    if (!isPlainObject(item)) throw loadError(`${path} 必须是对象`);
    rejectUnknownFields(item, new Set(["name", "x", "y"]), path);
    const name = item.name === undefined ? nodeId : item.name;
    if (typeof name !== "string") throw loadError(`${path}.name 必须是字符串`);
    const x = item.x === undefined ? 0 : requireFiniteNumber(item.x, `${path}.x`);
    const y = item.y === undefined ? 0 : requireFiniteNumber(item.y, `${path}.y`);
    nodes[nodeId] = {
      name,
      x: Math.max(-1e6, Math.min(1e6, x)),
      y: Math.max(-1e6, Math.min(1e6, y)),
    };
  }
  if (rawLayout.view !== undefined
      && (rawLayout.view === null || typeof rawLayout.view !== "object" || Array.isArray(rawLayout.view))) {
    throw loadError("layout.view 必须是对象");
  }
  const rawView = rawLayout.view || {};
  rejectUnknownFields(rawView, new Set(["x", "y", "zoom"]), "layout.view");
  const viewX = rawView.x === undefined ? 0 : requireViewNumber(rawView.x, "layout.view.x");
  const viewY = rawView.y === undefined ? 0 : requireViewNumber(rawView.y, "layout.view.y");
  const rawZoom = rawView.zoom === undefined ? 1 : requireViewNumber(rawView.zoom, "layout.view.zoom");
  if (rawZoom <= 0) {
    throw loadError("layout.view.zoom 必须为正");
  }
  const view = {
    x: viewX,
    y: viewY,
    zoom: Math.max(0.05, Math.min(8, rawZoom)),
  };
  const rawWires = rawLayout.wires ?? {};
  if (!isPlainObject(rawWires)) throw loadError("layout.wires 必须是对象");
  const wires = {};
  for (const [wireId, wire] of Object.entries(rawWires)) {
    const path = `layout.wires.${wireId}`;
    if (!connectionIds.has(wireId)) throw loadError(`连线布局引用了不存在的连线 ${wireId}`);
    if (!isPlainObject(wire)) throw loadError(`${path} 必须是对象`);
    rejectUnknownFields(wire, new Set(["points"]), path);
    const rawPoints = wire.points ?? [];
    if (!Array.isArray(rawPoints)) throw loadError(`${path}.points 折点必须是数组`);
    const points = rawPoints.map((p, pidx) => {
      const ppath = `${path}.points[${pidx}]`;
      if (!Array.isArray(p) || p.length !== 2) throw loadError(`${ppath} 折点必须是 [x, y]`);
      return [
        Math.max(-1e6, Math.min(1e6, requireFiniteNumber(p[0], `${ppath}[0]`))),
        Math.max(-1e6, Math.min(1e6, requireFiniteNumber(p[1], `${ppath}[1]`))),
      ];
    });
    wires[wireId] = { points };
  }
  const observations = normalizeLoadedObservations(parsed.observations);
  const runDefaults = normalizeLoadedRunDefaults(parsed.run_defaults);
  return {
    schema: "optical_network_v1",
    design_id: designId,
    revision,
    library_version: typeof parsed.library_version === "string" ? parsed.library_version : "1",
    network: {
      clock_period_s: clockPeriod,
      bases,
      instances,
      connections,
      external_ports: [],
    },
    layout: {
      title,
      nodes,
      view,
      wires,
    },
    observations,
    run_defaults: runDefaults,
  };
}

async function openDesignFile(file, preloadedEngineering = null, preloadedSignalGraph = null) {
  if (!file) return;
  let parsed;
  let pendingEngineering = preloadedEngineering;
  let pendingSignalGraph = preloadedSignalGraph;
  try {
    const text = await file.text();
    parsed = JSON.parse(text);
  } catch (err) {
    setStatus("文件不是合法 JSON，已保留当前画布和撤销栈", "error");
    renderMeta();
    return;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    setStatus("文件内容不是对象，已保留当前画布和撤销栈", "error");
    return;
  }
  if (parsed.schema === "engineering_project_v1" || parsed.schema === "engineering_project_v2") {
    if (!parsed.project || typeof parsed.project !== "object") {
      setStatus("工程文件缺少 project 字段；当前画布未改变。", "error");
      return;
    }
    pendingEngineering = parsed.engineering || null;
    pendingSignalGraph = parsed.schema === "engineering_project_v2"
      ? (parsed.signal_graph || null)
      : null;
    parsed = parsed.project;
  }
  if (parsed.schema === "circuit_v1") {
    setStatus("这是旧五线谱 circuit_v1 文件，请到旧工作台 index.html 打开；当前画布未改变。", "warn");
    return;
  }
  if (parsed.schema === "optical_network_v2") {
    const rawLib = parsed.library_version === undefined ? "1" : parsed.library_version;
    const currentLib = String(state.schema?.library_version ?? "1");
    if (typeof rawLib !== "string" || rawLib !== currentLib) {
      setStatus(`器件库版本不匹配：文件 ${String(rawLib)}，当前 ${currentLib}；当前画布未改变。`, "error");
      return;
    }
    let normalizedProject;
    try {
      normalizedProject = normalizeProject(parsed, { devices: state.devices });
    } catch (err) {
      setStatus(`组合项目文件无效：${err.message}；当前画布未改变。`, "error");
      return;
    }
    if (state.dirty && !window.confirm(`当前画布有未保存修改，确定打开 ${file.name} 并放弃这些修改吗？`)) {
      setStatus("已取消打开文件，保留当前画布与撤销记录");
      return;
    }
    state.scope = null;
    state.rootProject = null;
    state.componentNotice = null;
    state.design = normalizedProject;
    state.history.clear();
    state.selection = new Set();
    state.pendingPort = null;
    state.diagnostic = null;
    state.dirty = false;
    state.copyNotice = null;
    state.validation = { pending: false, body: null, error: null, checked: false };
    state.runError = null;
    renderAll();
    setStatus(`已打开组合项目 ${file.name}`);
    scheduleValidate(0);
    if (pendingEngineering && engineeringPanel) engineeringPanel.loadConfig(pendingEngineering, pendingSignalGraph);
    return;
  }
  if (parsed.schema !== "optical_network_v1") {
    setStatus(`不支持的文件格式 ${parsed.schema ?? "(缺失)"}，请使用 optical_network_v1 或 optical_network_v2 文件；当前画布未改变。`, "error");
    return;
  }
  const rawLibraryVersion = parsed.library_version === undefined ? "1" : parsed.library_version;
  if (typeof rawLibraryVersion !== "string") {
    setStatus("library_version 必须是字符串；当前画布未改变。", "error");
    return;
  }
  const currentLibraryVersion = String(state.schema?.library_version ?? "1");
  if (rawLibraryVersion !== currentLibraryVersion) {
    setStatus(`器件库版本不匹配：文件 ${rawLibraryVersion}，当前 ${currentLibraryVersion}；当前画布未改变。`, "error");
    return;
  }
  let normalized;
  try {
    normalized = normalizeLoadedDesign(parsed);
  } catch (err) {
    setStatus(`${err.message}`, "error");
    return;
  }
  if (state.dirty && !window.confirm(`当前画布有未保存修改，确定打开 ${file.name} 并放弃这些修改吗？`)) {
    setStatus("已取消打开文件，保留当前画布与撤销记录");
    return;
  }
  state.scope = null;
  state.rootProject = null;
  state.componentNotice = null;
  state.design = normalized;
  state.history.clear();
  state.selection = new Set();
  state.pendingPort = null;
  state.diagnostic = null;
  state.dirty = false;
  state.copyNotice = null;
  state.validation = { pending: false, body: null, error: null, checked: false };
  state.runError = null;
  renderAll();
  setStatus(`已打开 ${file.name}`);
  scheduleValidate(0);
  if (pendingEngineering && engineeringPanel) engineeringPanel.loadConfig(pendingEngineering, pendingSignalGraph);
}

function bindEvents() {
  dom.newBtn?.addEventListener("click", newBlankDesign);
  dom.undoBtn?.addEventListener("click", undo);
  dom.redoBtn?.addEventListener("click", redo);
  dom.deleteBtn?.addEventListener("click", deleteSelection);
  dom.duplicateBtn?.addEventListener("click", duplicateSelection);
  dom.wrapBtn?.addEventListener("click", wrapSelected);
  dom.unwrapBtn?.addEventListener("click", () => unwrapSelectedComponent());
  dom.fitBtn?.addEventListener("click", () => canvas?.fit());
  dom.zoomInBtn?.addEventListener("click", () => canvas?.zoomBy(1.15));
  dom.zoomOutBtn?.addEventListener("click", () => canvas?.zoomBy(1 / 1.15));
  dom.cancelPendingBtn?.addEventListener("click", cancelPendingWire);
  dom.saveBtn?.addEventListener("click", saveDesign);
  dom.loadInput?.addEventListener("change", (ev) => {
    const file = ev.target.files?.[0];
    ev.target.value = "";
    openDesignFile(file);
  });
  dom.validateBtn?.addEventListener("click", () => runValidate());
  dom.runBtn?.addEventListener("click", () => startRun());
  dom.cancelBtn?.addEventListener("click", cancelOrRelease);
  dom.releaseBtn?.addEventListener("click", () => {
    const job = state.activeJob;
    if (!job) return;
    if (!["completed", "failed", "cancelled"].includes(job.status)) {
      setStatus("任务尚未结束，请先取消", "warn");
      return;
    }
    cancelOrRelease();
  });
  dom.channelSelect?.addEventListener("change", () => {
    const job = state.activeJob;
    if (!job) return;
    job.resultsChannel = dom.channelSelect.value;
    job.results = null;
    job.resultsError = null;
    renderRunPanel();
    refetchResultsForCurrent();
  });
  dom.retainedModesInput?.addEventListener("change", () => {
    const job = state.activeJob;
    if (!job) return;
    job.retainedModes = dom.retainedModesInput.value;
    job.results = null;
    refetchResultsForCurrent();
  });
  dom.toggleResultsBtn?.addEventListener("click", () => {
    const collapsed = dom.resultPanel.classList.toggle("is-collapsed");
    dom.toggleResultsBtn.textContent = collapsed ? "展开" : "收起";
    dom.toggleResultsBtn.setAttribute("aria-expanded", collapsed ? "false" : "true");
  });
  dom.titleInput?.addEventListener("focus", () => {
    state.titleSnapshot = clone(state.design);
  });
  dom.titleInput?.addEventListener("input", () => {
    const value = dom.titleInput.value;
    const next = applyEdit(state.design, { type: "set_title", title: value });
    if (next !== state.design) {
      state.design = next;
      state.dirty = true;
      renderMeta();
    }
  });
  dom.titleInput?.addEventListener("change", () => {
    if (state.titleSnapshot) {
      state.history.push(state.titleSnapshot);
      state.titleSnapshot = null;
    }
    state.dirty = true;
    state.copyNotice = null;
    updateToolbar();
    scheduleValidate();
  });
  window.addEventListener("keydown", (ev) => {
    const tag = ev.target?.tagName?.toLowerCase();
    const typing = tag === "input" || tag === "textarea" || tag === "select";
    if (ev.key === "Escape") {
      if (state.pendingPort) {
        cancelPendingWire();
        ev.preventDefault();
      }
      return;
    }
    if (typing) return;
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z" && !ev.shiftKey) {
      ev.preventDefault();
      undo();
    } else if (((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z" && ev.shiftKey)
        || ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "y")) {
      ev.preventDefault();
      redo();
    } else if (ev.key === "Delete" || ev.key === "Backspace") {
      if (state.selection.size) {
        ev.preventDefault();
        deleteSelection();
      }
    } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "d") {
      ev.preventDefault();
      duplicateSelection();
    }
  });
  window.addEventListener("beforeunload", (ev) => {
    if (state.dirty) {
      ev.preventDefault();
      ev.returnValue = "";
    }
  });
  const wrap = dom.canvasWrap;
  if (wrap) {
    wrap.addEventListener("dragover", (ev) => {
      if (ev.dataTransfer?.types?.includes("text/plain")) ev.preventDefault();
    });
    wrap.addEventListener("drop", (ev) => {
      const raw = ev.dataTransfer?.getData("application/x-cvsim-kind")
        || ev.dataTransfer?.getData("text/plain") || "";
      const kind = raw.startsWith("cvsim-device:") ? raw.slice("cvsim-device:".length) : raw;
      if (!kind || !state.devices[kind]) return;
      ev.preventDefault();
      const rect = dom.canvas.getBoundingClientRect();
      const world = canvas?.clientToWorld?.({ clientX: ev.clientX, clientY: ev.clientY })
        || { x: 80, y: 60 };
      const point = {
        x: Math.round((ev.clientX - rect.left) * 1),
        y: Math.round((ev.clientY - rect.top) * 1),
      };
      void point;
      // Place dropped device relative to the current view transform.
      const view = canvas?.getView?.() || { x: 0, y: 0, zoom: 1 };
      addDevice(kind, {
        x: Math.round((ev.clientX - rect.left - view.x) / view.zoom),
        y: Math.round((ev.clientY - rect.top - view.y) / view.zoom),
      });
      void world;
    });
  }
}

async function init() {
  dom = {
    palette: document.getElementById("palette"),
    canvas: document.getElementById("network-canvas"),
    canvasWrap: document.getElementById("canvas-wrap"),
    status: document.getElementById("canvas-status"),
    meta: document.getElementById("design-meta"),
    titleInput: document.getElementById("title-input"),
    inspector: document.getElementById("inspector"),
    componentPanel: document.getElementById("component-panel"),
    scopeBreadcrumb: document.getElementById("scope-breadcrumb"),
    settingsPanel: document.getElementById("settings-panel"),
    observationsPanel: document.getElementById("observations-panel"),
    validationStatus: document.getElementById("validation-status"),
    diagnostics: document.getElementById("diagnostics"),
    validationSuggestion: document.getElementById("validation-suggestion"),
    validationInfo: document.getElementById("validation-info"),
    runStatus: document.getElementById("run-status"),
    runError: document.getElementById("run-error"),
    progressList: document.getElementById("progress-list"),
    resultsMeta: document.getElementById("results-meta"),
    resultsBody: document.getElementById("results-body"),
    channelSelect: document.getElementById("channel-select"),
    retainedModesWrap: document.getElementById("retained-modes-wrap"),
    retainedModesInput: document.getElementById("retained-modes"),
    resultPanel: document.getElementById("result-panel"),
    toggleResultsBtn: document.getElementById("toggle-results"),
    newBtn: document.getElementById("new-btn"),
    undoBtn: document.getElementById("undo-btn"),
    redoBtn: document.getElementById("redo-btn"),
    deleteBtn: document.getElementById("delete-btn"),
    duplicateBtn: document.getElementById("duplicate-btn"),
    wrapBtn: document.getElementById("wrap-btn"),
    unwrapBtn: document.getElementById("unwrap-btn"),
    fitBtn: document.getElementById("fit-btn"),
    zoomInBtn: document.getElementById("zoom-in-btn"),
    zoomOutBtn: document.getElementById("zoom-out-btn"),
    cancelPendingBtn: document.getElementById("cancel-pending-btn"),
    saveBtn: document.getElementById("save-btn"),
    loadInput: document.getElementById("load-input"),
    validateBtn: document.getElementById("validate-btn"),
    runBtn: document.getElementById("run-btn"),
    cancelBtn: document.getElementById("cancel-btn"),
    releaseBtn: document.getElementById("release-btn"),
  };
  canvas = initNetworkCanvas(dom.canvas, {
    getDesign: () => state.design,
    getCatalog: () => state.devices,
    getDefinitions: () => {
      if (state.scope && state.rootProject?.definitions) return state.rootProject.definitions;
      if (state.design?.definitions?.length) return state.design.definitions;
      return state.rootProject?.definitions || [];
    },
    getSelection: () => state.selection,
    getPending: () => state.pendingPort,
    getDiagnostic: () => state.diagnostic,
    onNodeClick: (id, ev) => selectInstance(id, Boolean(ev?.shiftKey)),
    onNodeDoubleClick: (id) => {
      const inst = state.design.network.instances.find((item) => item.id === id);
      if (inst?.kind === "component") enterScope(id);
    },
    onWireClick: (id) => selectWire(id),
    onPortClick: (inst, port, def) => onPortClick(inst, port, def),
    onNodeMove: (id, x, y) => {
      const next = applyEdit(state.design, { type: "move_instance", id, x, y });
      commitDesign(next, { select: id, keepDiagnostic: true, status: `已移动 ${id}` });
    },
    onBoxSelect: (ids) => {
      state.selection = new Set(ids);
      state.pendingPort = null;
      renderInspector();
      updateToolbar();
      canvas.render();
      setStatus(`框选了 ${ids.length} 个器件`);
    },
    onBackgroundClick: () => {
      cancelPendingWire();
      state.selection = new Set();
      renderInspector();
      updateToolbar();
      canvas.render();
    },
    onViewChange: (view) => {
      state.design = applyEdit(state.design, { type: "set_layout_view", view });
      // Pan/zoom inside a component scope is ephemeral view layout.
      if (!state.scope) state.dirty = true;
    },
  });
  bindEvents();
  try {
    const resp = await fetch("/network/schema");
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const schemaBody = await resp.json();
    state.schema = schemaBody;
    state.catalog = schemaBody.catalog;
    state.devices = schemaBody.catalog?.devices || {};
    state.clockPeriodS = schemaBody.clock_period_s ?? 40e-9;
    const versionEl = document.getElementById("version-tag");
    if (versionEl) versionEl.textContent = `optical_network_v1 · library ${schemaBody.library_version}`;
  } catch (err) {
    setStatus("无法加载 /network/schema，请确认 Lab 服务已启动", "error");
    if (dom.palette) dom.palette.replaceChildren(h("p", { class: "hint" }, "器件表加载失败"));
    return;
  }
  renderAll();
  const experimentRoot = document.getElementById("experiment-body");
  if (experimentRoot) {
    experimentPanel = initExperimentPanel({
      root: experimentRoot,
      panel: document.getElementById("experiment-panel"),
      h,
      getDesign: () => clone(projectForRun()),
      getSettings: () => collectSettings(false, false).settings,
    });
    if (experimentPanel) experimentPanel.refresh().catch(() => {});
  }
  const engineeringRoot = document.getElementById("engineering-body");
  if (engineeringRoot) {
    engineeringPanel = initEngineeringPanel({
      root: engineeringRoot,
      panel: document.getElementById("engineering-panel"),
      h,
      getDesign: () => clone(projectForRun()),
      getSettings: () => collectSettings(false, false).settings,
      experimentPanel,
      onLocateInstance: (instanceId) => {
        if (!instanceId) return;
        if (state.design.network.instances.some((inst) => inst.id === instanceId)) {
          state.scope = null;
          state.selection = new Set([instanceId]);
          state.pendingPort = null;
          renderInspector();
          updateToolbar();
          canvas?.render();
          setStatus(`已定位受控器件 ${instanceId}`);
        }
      },
    });
  }
  const signalRoot = document.getElementById("signal-body");
  if (signalRoot && engineeringPanel) {
    signalPanel = initSignalPanel({
      root: signalRoot,
      h,
      getDesign: () => clone(projectForRun()),
      engineeringPanel,
    });
    engineeringPanel.attachSignalPanel?.(signalPanel);
  }
  window.addEventListener("cvsim-engineering-open", (ev) => {
    const doc = ev.detail;
    if (!doc || !doc.project) return;
    const file = new File([JSON.stringify(doc.project)], "engineering-project.json", { type: "application/json" });
    openDesignFile(file, doc.engineering, doc.signal_graph || null);
  });
  setStatus("空白画布就绪：从左侧器件库添加器件，点击输出端口再点输入端口接线");
  scheduleValidate(0);
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => { init().catch((err) => setStatus(String(err), "error")); });
  } else {
    init().catch((err) => setStatus(String(err), "error"));
  }
}
