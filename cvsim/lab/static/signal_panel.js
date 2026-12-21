/* P8 E1 — signal graph editor panel. DOM wiring only; graph edits, unit
   display and receiver-chain expansion live in signal_graph.js. */
"use strict";

import { initNetworkCanvas } from "./network_canvas.js";
import { engineeringDiagnostics } from "./engineering_state.js";
import {
  SIGNAL_DEVICE_CATALOG,
  SIGNAL_KINDS,
  addSignalBinding,
  addSignalConnection,
  addSignalDevice,
  collapseReceiverChain,
  displayUnitForParam,
  duplicateSignalDevice,
  emptySignalGraph,
  expandReceiverChain,
  formatParamForDisplay,
  parseParamForDisplay,
  removeSignalBinding,
  removeSignalConnection,
  removeSignalDevice,
  resolveSelectedSignalDevice,
  setIntegratorWindowBySelection,
  setPhaseDriverTargetBySelection,
  signalKindShort,
  signalPortLabel,
  updateSignalParam,
} from "./signal_graph.js";

const SIGNAL_DEVICE_GROUP = Object.freeze({
  lo_source: "optical",
  mixer_beamsplitter: "optical",
  optical_beamsplitter: "optical",
  optical_phase: "optical",
  optical_loss: "optical",
  photodiode: "optical",
  differential_amplifier: "analog",
  transimpedance: "analog",
  linear_filter: "analog",
  adder: "analog",
  signal_delay: "analog",
  adc: "digital",
  integrator: "digital",
  linear_controller: "digital",
  phase_driver: "control",
  control_delay: "control",
});

const SIGNAL_GROUP_LABEL = Object.freeze({
  optical: "光信号器件",
  analog: "模拟电信号器件",
  digital: "数字信号器件",
  control: "控制信号器件",
});

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

function svgEl(tag, attrs = {}) {
  const NS = "http://www.w3.org/2000/svg";
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    node.setAttribute(key, String(value));
  }
  return node;
}

export function initSignalPanel({
  root,
  h,
  getDesign,
  engineeringPanel,
}) {
  if (!root || !h || !engineeringPanel) return null;
  const el = (id) => root.querySelector(`#${id}`);
  let selectedId = null;
  let selectedWireId = null;
  let pendingPort = null;
  let noticeText = "";
  let layout = {};
  let canvas = null;

  const view = () => engineeringPanel.getView?.() || {};
  const config = () => view().config || {};
  const design = () => getDesign?.() || { network: { instances: [] } };
  const periodS = () => Number(config()?.time_base?.slot_period_s
    ?? design()?.network?.clock_period_s ?? 40e-9) || 40e-9;
  const graph = () => {
    const current = view().signalGraph;
    return current ? clone(current) : emptySignalGraph(periodS());
  };
  const diagnostics = () => engineeringDiagnostics(view());

  function setNotice(text) {
    noticeText = text || "";
    const node = el("signal-status");
    if (node) node.textContent = noticeText;
  }

  function ensureLayout(current) {
    const ids = new Set(current.devices.map((d) => d.id));
    for (const id of Object.keys(layout)) {
      if (!ids.has(id)) delete layout[id];
    }
    current.devices.forEach((dev, index) => {
      if (!layout[dev.id]) {
        const col = index % 4;
        const row = Math.floor(index / 4);
        layout[dev.id] = { x: 60 + col * 205, y: 50 + row * 118 };
      }
    });
  }

  function canvasDesign() {
    const current = graph();
    ensureLayout(current);
    const nodes = {};
    for (const dev of current.devices) {
      nodes[dev.id] = { name: dev.id, ...layout[dev.id] };
    }
    return {
      network: {
        instances: current.devices.map((dev) => ({
          id: dev.id,
          kind: dev.kind,
          params: clone(dev.params || {}),
        })),
        connections: current.connections.map((conn) => ({
          id: conn.id,
          source: conn.source.slice(),
          target: conn.target.slice(),
        })),
      },
      layout: {
        nodes,
        view: { x: 0, y: 0, zoom: 1 },
        wires: {},
      },
    };
  }

  function selectionSet() {
    const out = new Set();
    if (selectedId) out.add(selectedId);
    if (selectedWireId) out.add(`wire:${selectedWireId}`);
    return out;
  }

  function applyGraph(nextGraph, statusText = "") {
    // Use the engineering view's shared history so undo/redo covers config
    // and signal graph edits atomically.
    engineeringPanel.applyWorkspace({ signalGraph: nextGraph }, { pushHistory: true });
    if (statusText) setNotice(statusText);
    render();
  }

  function applyWorkspace(next, statusText = "") {
    engineeringPanel.applyWorkspace(next, { pushHistory: true });
    if (statusText) setNotice(statusText);
    render();
  }

  function buildLayout() {
    root.replaceChildren();
    const receiverSelect = h("select", { id: "signal-receiver-select", class: "select mono" });
    const windowSelect = h("select", { id: "signal-window-select", class: "select mono" });
    const targetSelect = h("select", { id: "signal-target-select", class: "select mono" });
    const btn = (id, text, cls = "btn btn--ghost btn--small") =>
      h("button", { id, type: "button", class: cls }, text);
    const toolbar = h("div", { class: "signal-toolbar exp-row" },
      h("label", { class: "field exp-field" },
        h("span", { class: "field__label" }, "接收链实例"),
        receiverSelect),
      h("div", { class: "signal-toolbar-actions exp-row" },
        btn("signal-expand-btn", "展开接收链", "btn btn--primary btn--small"),
        btn("signal-collapse-btn", "折叠接收链"),
      ),
      h("label", { class: "field exp-field" },
        h("span", { class: "field__label" }, "控制窗口"),
        windowSelect),
      h("label", { class: "field exp-field" },
        h("span", { class: "field__label" }, "目标相移器"),
        targetSelect),
      h("div", { class: "signal-toolbar-actions exp-row" },
        btn("signal-undo-btn", "撤销"),
        btn("signal-redo-btn", "重做"),
        btn("signal-duplicate-btn", "复制选中"),
        btn("signal-delete-btn", "删除选中"),
        btn("signal-clear-pending-btn", "取消接线"),
      ),
    );

    const palette = h("div", { id: "signal-palette", class: "signal-palette" });
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("id", "signal-canvas");
    svg.setAttribute("class", "network-canvas signal-canvas");
    svg.setAttribute("role", "application");
    svg.setAttribute("aria-label", "信号网络画布");
    const canvasWrap = h("div", { id: "signal-canvas-wrap", class: "signal-canvas-wrap" }, svg);
    const statusNode = h("div", { id: "signal-status", class: "status", role: "status", "aria-live": "polite" });
    const summaryNode = h("div", { id: "signal-summary", class: "hint small mono" });
    const inspector = h("div", { id: "signal-inspector", class: "signal-inspector" });
    const connections = h("div", { id: "signal-connections", class: "signal-list" });
    const bindings = h("div", { id: "signal-bindings", class: "signal-list" });
    const diagnosticsNode = h("div", { id: "signal-diagnostics", class: "diagnostics small" });

    root.append(
      toolbar,
      h("div", { class: "signal-grid" },
        h("section", { class: "signal-palette-wrap", "aria-label": "信号器件库" },
          h("h3", { class: "section-title" }, "信号器件库（点击放置）"),
          palette,
          h("p", { class: "hint small" }, "端口：方向、名称、类型与单位；失败时保留草稿并高亮源端与目标端。"),
        ),
        h("section", { class: "signal-canvas-panel", "aria-label": "信号图" },
          canvasWrap,
          statusNode,
          summaryNode,
        ),
        h("section", { class: "signal-side", "aria-label": "信号器件参数与连线" },
          inspector,
          h("h3", { class: "section-title" }, "连线"),
          connections,
          h("h3", { class: "section-title" }, "外部绑定"),
          bindings,
          h("h3", { class: "section-title" }, "校验诊断"),
          diagnosticsNode,
        ),
      ),
    );

    canvas = initNetworkCanvas(svg, {
      classPrefix: "signal-",
      getDesign: () => canvasDesign(),
      getCatalog: () => SIGNAL_DEVICE_CATALOG,
      getSelection: () => selectionSet(),
      getPending: () => pendingPort,
      getDiagnostics: () => diagnostics(),
      onNodeClick: (id) => {
        selectedId = id;
        selectedWireId = null;
        pendingPort = null;
        render();
      },
      onWireClick: (id) => {
        selectedWireId = id;
        selectedId = null;
        pendingPort = null;
        render();
      },
      onPortClick: (instanceId, portName, portDef) => onPortClick(instanceId, portName, portDef),
      onNodeMove: (id, x, y) => {
        layout[id] = { x, y };
        canvas?.render();
      },
      onBackgroundClick: () => {
        selectedId = null;
        selectedWireId = null;
        pendingPort = null;
        render();
      },
      onViewChange: () => {},
    });

    const addPalette = (btnEl, kind) => {
      btnEl.addEventListener("click", () => {
        const current = graph();
        const res = addSignalDevice(current, kind, {
          periodS: periodS(),
          windows: config()?.windows || [],
        });
        if (!res.ok) {
          setNotice(res.error);
          return;
        }
        selectedId = res.deviceId;
        selectedWireId = null;
        applyGraph(res.graph, `已放置 ${SIGNAL_DEVICE_CATALOG[kind]?.label || kind} (${res.deviceId})`);
      });
      btnEl.addEventListener("dragstart", (ev) => {
        ev.dataTransfer?.setData("text/plain", `cvsim-signal-device:${kind}`);
        ev.dataTransfer?.setData("application/x-cvsim-signal-kind", kind);
      });
    };

    for (const signal of SIGNAL_KINDS) {
      const items = Object.entries(SIGNAL_DEVICE_CATALOG)
        .filter(([kind]) => (SIGNAL_DEVICE_GROUP[kind] || "analog") === signal);
      if (!items.length) continue;
      const group = h("div", { class: "signal-palette-group", "data-signal": signal },
        h("h4", { class: "palette__title" }, SIGNAL_GROUP_LABEL[signal] || signal));
      for (const [kind, dev] of items) {
        const btnEl = h("button", {
          type: "button",
          class: "signal-palette-item",
          draggable: "true",
          "data-kind": kind,
          "data-signal": signal,
        },
          h("span", { class: "signal-palette-item__label" }, dev.label || kind),
          h("span", { class: "signal-palette-item__kind mono" }, kind),
          h("span", { class: "signal-palette-item__ports mono" },
            (dev.ports || []).map((port) => signalPortLabel(port)).join(" ")),
        );
        addPalette(btnEl, kind);
        group.append(btnEl);
      }
      palette.append(group);
    }

    if (canvasWrap) {
      canvasWrap.addEventListener("dragover", (ev) => {
        if (ev.dataTransfer?.types?.includes("text/plain")) ev.preventDefault();
      });
      canvasWrap.addEventListener("drop", (ev) => {
        const raw = ev.dataTransfer?.getData("application/x-cvsim-signal-kind")
          || ev.dataTransfer?.getData("text/plain") || "";
        const kind = raw.startsWith("cvsim-signal-device:") ? raw.slice("cvsim-signal-device:".length) : raw;
        if (!kind || !SIGNAL_DEVICE_CATALOG[kind]) return;
        ev.preventDefault();
        const current = graph();
        const res = addSignalDevice(current, kind, {
          periodS: periodS(),
          windows: config()?.windows || [],
        });
        if (!res.ok) { setNotice(res.error); return; }
        const view0 = canvas?.getView?.() || { x: 40, y: 30, zoom: 1 };
        const rect = svg.getBoundingClientRect();
        const world = canvas?.clientToWorld?.({ clientX: ev.clientX, clientY: ev.clientY });
        if (world) layout[res.deviceId] = { x: Math.round(world.x), y: Math.round(world.y) };
        else layout[res.deviceId] = { x: 60, y: 50 };
        selectedId = res.deviceId;
        applyGraph(res.graph, `已放置 ${SIGNAL_DEVICE_CATALOG[kind]?.label || kind} (${res.deviceId})`);
      });
    }

    receiverSelect.addEventListener("change", () => render());
    windowSelect.addEventListener("change", onWindowChange);
    targetSelect.addEventListener("change", onTargetChange);
    el("signal-expand-btn").addEventListener("click", onExpand);
    el("signal-collapse-btn").addEventListener("click", onCollapse);
    el("signal-undo-btn").addEventListener("click", () => { engineeringPanel.undo?.(); render(); });
    el("signal-redo-btn").addEventListener("click", () => { engineeringPanel.redo?.(); render(); });
    el("signal-duplicate-btn").addEventListener("click", onDuplicate);
    el("signal-delete-btn").addEventListener("click", onDelete);
    el("signal-clear-pending-btn").addEventListener("click", () => {
      pendingPort = null;
      setNotice("已取消接线");
      render();
    });
  }

  function onPortClick(instanceId, portName, portDef) {
    const endpoint = { instance: instanceId, port: portName };
    if (!pendingPort) {
      if (portDef.direction !== "out") {
        setNotice("请从输出端口开始接线");
        return;
      }
      pendingPort = endpoint;
      setNotice(`已选择 ${instanceId}.${portName}，点击目标输入端口完成接线`);
      render();
      return;
    }
    if (pendingPort.instance === instanceId && pendingPort.port === portName) {
      pendingPort = null;
      setNotice("已取消接线");
      render();
      return;
    }
    if (portDef.direction !== "in") {
      pendingPort = endpoint;
      setNotice(`接线终点必须是输入端口；已改选起点 ${instanceId}.${portName}`);
      render();
      return;
    }
    const result = addSignalConnection(graph(), pendingPort, endpoint);
    if (!result.ok) {
      setNotice(result.error);
      pendingPort = null;
      render();
      return;
    }
    pendingPort = null;
    selectedId = null;
    selectedWireId = result.connectionId;
    applyGraph(result.graph, `已连接 ${endpoint.instance}.${endpoint.port}（草稿，等待后端校验）`);
  }

  function receiverOptions() {
    const instances = design()?.network?.instances || [];
    return instances.filter((inst) => ["homodyne", "heterodyne", "detector"].includes(inst.kind));
  }

  function windowOptions() {
    const names = [];
    for (const w of config()?.windows || []) {
      if (w?.name && !names.includes(w.name)) names.push(w.name);
    }
    for (const dev of graph().devices) {
      if (dev.kind !== "integrator") continue;
      for (const w of dev.params?.windows || []) {
        if (w?.name && !names.includes(w.name)) names.push(w.name);
      }
    }
    if (!names.length) names.push("slot");
    return names;
  }

  function syncSelectOptions() {
    const receiverSelect = el("signal-receiver-select");
    const windowSelect = el("signal-window-select");
    const targetSelect = el("signal-target-select");
    if (!receiverSelect || !windowSelect || !targetSelect) return;
    const receivers = receiverOptions();
    const prevReceiver = receiverSelect.value;
    receiverSelect.replaceChildren();
    for (const inst of receivers) {
      receiverSelect.append(h("option", { value: inst.id }, `${inst.id} · ${inst.kind}`));
    }
    if (!receivers.length) receiverSelect.append(h("option", { value: "" }, "无接收链实例"));
    receiverSelect.disabled = receivers.length === 0;
    if (receivers.some((i) => i.id === prevReceiver)) receiverSelect.value = prevReceiver;
    else if (receivers.length) receiverSelect.value = receivers[0].id;

    const currentGraph = graph();
    const selectedIntegrator = resolveSelectedSignalDevice(currentGraph, selectedId, "integrator");
    let windows = windowOptions();
    if (selectedIntegrator.ok) {
      const own = (selectedIntegrator.device.params?.windows || [])
        .map((w) => w?.name)
        .filter(Boolean);
      if (own.length) windows = own;
    }
    const prevWindow = windowSelect.value;
    windowSelect.replaceChildren();
    for (const name of windows) windowSelect.append(h("option", { value: name }, name));
    if (windows.includes(prevWindow)) windowSelect.value = prevWindow;
    else windowSelect.value = windows[0] || "slot";

    const phases = (design()?.network?.instances || []).filter((inst) => inst.kind === "phase");
    const prevTarget = targetSelect.value;
    targetSelect.replaceChildren(h("option", { value: "" }, "不控制"));
    for (const inst of phases) targetSelect.append(h("option", { value: inst.id }, `${inst.id} · phase`));
    targetSelect.disabled = phases.length === 0;
    const selectedDriver = resolveSelectedSignalDevice(currentGraph, selectedId, "phase_driver");
    const binding = selectedDriver.ok
      ? currentGraph.bindings.find(
        (b) => b.device === selectedDriver.device.id && b.port === "out",
      )
      : null;
    if (binding?.physical_instance && phases.some((p) => p.id === binding.physical_instance)) {
      targetSelect.value = binding.physical_instance;
    } else if (!selectedDriver.ok && selectedDriver.error && selectedDriver.candidates?.length > 1) {
      targetSelect.value = "";
    } else if (phases.some((p) => p.id === prevTarget)) {
      targetSelect.value = prevTarget;
    } else {
      targetSelect.value = "";
    }
  }

  function onExpand() {
    const receiverId = el("signal-receiver-select")?.value;
    if (!receiverId) { setNotice("请先选择接收链实例"); return; }
    const result = expandReceiverChain(graph(), config(), design(), receiverId, {
      windowName: el("signal-window-select")?.value,
      targetInstance: el("signal-target-select")?.value || null,
    });
    if (!result.ok) {
      setNotice(result.error);
      return;
    }
    const created = result.graph.devices.length;
    selectedId = result.info?.ids?.mix || null;
    selectedWireId = null;
    pendingPort = null;
    applyWorkspace({ config: result.config, signalGraph: result.graph },
      `已展开接收链 ${receiverId}（共 ${created} 个信号器件）`);
    setTimeout(() => { canvas?.fit?.(); render(); }, 30);
  }

  function onCollapse() {
    const receiverId = el("signal-receiver-select")?.value;
    if (!receiverId) { setNotice("请先选择接收链实例"); return; }
    const result = collapseReceiverChain(graph(), config(), design(), receiverId);
    if (!result.ok) {
      setNotice(result.error);
      return;
    }
    selectedId = null;
    selectedWireId = null;
    pendingPort = null;
    applyWorkspace({ config: result.config, signalGraph: result.graph },
      `已折叠接收链 ${receiverId}`);
  }

  function onWindowChange() {
    const name = el("signal-window-select")?.value;
    const currentConfig = config();
    const windows = currentConfig?.windows || [];
    const selected = windows.find((w) => w.name === name) || {
      name,
      start_s: 0.0,
      stop_s: periodS(),
      integration: "rectangular",
    };
    const current = graph();
    const res = setIntegratorWindowBySelection(current, selectedId, clone(selected));
    if (!res.ok) {
      setNotice(res.error);
      return;
    }
    const impacts = (res.impact?.bindings || [])
      .map((b) => `${b.target}（${b.binding_id}）`)
      .join("、");
    applyGraph(
      res.graph,
      `积分器 ${res.deviceId} 窗口已设为 ${selected.name}${impacts ? `；下游影响：${impacts}` : "；下游无绑定目标"}`,
    );
  }

  function onTargetChange() {
    const target = el("signal-target-select")?.value || "";
    const current = graph();
    const res = setPhaseDriverTargetBySelection(current, selectedId, target);
    if (!res.ok) {
      setNotice(res.error);
      return;
    }
    applyGraph(
      res.graph,
      target
        ? `驱动器 ${res.deviceId} 控制目标已设为 ${target}.theta`
        : `驱动器 ${res.deviceId} 已取消控制目标`,
    );
  }

  function onDuplicate() {
    if (!selectedId) { setNotice("请先选中一个信号器件"); return; }
    const result = duplicateSignalDevice(graph(), selectedId);
    if (!result.ok) { setNotice(result.error); return; }
    selectedId = result.deviceId;
    selectedWireId = null;
    applyGraph(result.graph, `已复制为 ${result.deviceId}`);
  }

  function onDelete() {
    if (selectedWireId) {
      const result = removeSignalConnection(graph(), selectedWireId);
      if (!result.ok) { setNotice(result.error); return; }
      const removed = selectedWireId;
      selectedWireId = null;
      applyGraph(result.graph, `已删除连线 ${removed}`);
      return;
    }
    if (!selectedId) { setNotice("请先选中器件或连线"); return; }
    const result = removeSignalDevice(graph(), selectedId);
    if (!result.ok) { setNotice(result.error); return; }
    const removed = selectedId;
    selectedId = null;
    delete layout[removed];
    applyGraph(result.graph, `已删除器件 ${removed}`);
  }

  function addParamEditor(dev, devSpec, host) {
    for (const [name, spec] of Object.entries(devSpec.params || {})) {
      const value = dev.params?.[name];
      const fieldId = `signal-param-${dev.id}-${name}`;
      if (spec.type === "windows") {
        const summary = (value || []).map((w) => `${w.name}[${formatParamForDisplay("delay_s", w.start_s)}..]`).join(", ")
          || "未设置";
        host.append(h("div", { class: "signal-port-row mono small", "data-param": name }, `窗口：${summary}`));
        continue;
      }
      if (spec.type === "bool") {
        const input = h("input", {
          id: fieldId, type: "checkbox", "data-param": name,
        });
        input.checked = Boolean(value);
        input.addEventListener("change", () => {
          const res = updateSignalParam(graph(), dev.id, name, input.checked);
          if (!res.ok) { setNotice(res.error); render(); return; }
          applyGraph(res.graph, `已更新 ${dev.id}.${name}`);
        });
        host.append(h("label", { class: "field exp-field" },
          h("span", { class: "field__label" }, spec.label || name),
          h("span", {}, input, ` ${name}`)));
        continue;
      }
      if (spec.type === "string" && spec.domain?.kind === "enum") {
        const select = h("select", { id: fieldId, class: "select mono", "data-param": name });
        for (const option of spec.domain.values) select.append(h("option", { value: String(option) }, String(option)));
        if (value !== undefined && value !== null) select.value = String(value);
        select.addEventListener("change", () => {
          const res = updateSignalParam(graph(), dev.id, name, select.value);
          if (!res.ok) { setNotice(res.error); render(); return; }
          applyGraph(res.graph, `已更新 ${dev.id}.${name}`);
        });
        host.append(h("label", { class: "field exp-field" },
          h("span", { class: "field__label" }, spec.label || name), select));
        continue;
      }
      const displayUnit = displayUnitForParam(name);
      const text = value === undefined || value === null
        ? ""
        : (displayUnit ? formatParamForDisplay(name, value) : String(value));
      const input = h("input", {
        id: fieldId,
        class: "input mono",
        type: "text",
        value: text,
        "data-param": name,
      });
      input.addEventListener("change", () => {
        let parsed;
        if (displayUnit) {
          parsed = parseParamForDisplay(name, input.value);
        } else {
          const raw = input.value.trim();
          if (raw === "") parsed = { ok: false, error: "数值不能为空" };
          else if (spec.type === "integer") {
            const num = Number(raw);
            parsed = Number.isInteger(num) ? { ok: true, value: num } : { ok: false, error: "需要整数" };
          } else if (spec.type === "string") {
            parsed = { ok: true, value: raw };
          } else if (spec.type === "real_list") {
            try {
              const valueParsed = raw === "null" ? null : JSON.parse(raw);
              parsed = { ok: true, value: valueParsed };
            } catch {
              parsed = { ok: false, error: "需要 JSON 数值数组" };
            }
          } else {
            const num = Number(raw);
            parsed = Number.isFinite(num) ? { ok: true, value: num } : { ok: false, error: "需要有限实数" };
          }
        }
        if (!parsed.ok) {
          setNotice(`${dev.id}.${name}：${parsed.error}`);
          render();
          return;
        }
        const res = updateSignalParam(graph(), dev.id, name, parsed.value);
        if (!res.ok) {
          setNotice(res.error);
          render();
          return;
        }
        applyGraph(res.graph, `已更新 ${dev.id}.${name}`);
      });
      const unitLabel = displayUnit ? ` (${displayUnit})` : "";
      host.append(h("label", { class: "field exp-field" },
        h("span", { class: "field__label" }, `${spec.label || name}${unitLabel}`), input));
    }
  }

  function renderInspector() {
    const host = el("signal-inspector");
    if (!host) return;
    host.replaceChildren();
    const current = graph();
    if (selectedWireId) {
      const conn = current.connections.find((c) => c.id === selectedWireId);
      host.append(
        h("h3", { class: "section-title" }, "连线"),
        h("p", { class: "mono small" }, conn
          ? `${conn.id}: ${conn.source.join(".")} → ${conn.target.join(".")}`
          : `连线 ${selectedWireId} 已不存在`),
        h("button", {
          type: "button", id: "signal-disconnect-btn", class: "btn btn--ghost btn--small",
          onclick: () => {
            const res = removeSignalConnection(graph(), selectedWireId);
            if (!res.ok) { setNotice(res.error); return; }
            const removed = selectedWireId;
            selectedWireId = null;
            applyGraph(res.graph, `已断开连线 ${removed}`);
          },
        }, "断开连线"),
      );
      return;
    }
    if (!selectedId) {
      host.append(h("p", { class: "hint small" },
        "点击信号器件编辑参数；点击输出端口再点击输入端口接线。端口显示名称、方向、类型与单位。"));
      return;
    }
    const dev = current.devices.find((d) => d.id === selectedId);
    if (!dev) {
      selectedId = null;
      host.append(h("p", { class: "hint small" }, "所选信号器件已不存在"));
      return;
    }
    const devSpec = SIGNAL_DEVICE_CATALOG[dev.kind] || { label: dev.kind, ports: [], params: {} };
    host.append(
      h("h3", { class: "section-title" }, `${dev.kind} · ${devSpec.label || dev.kind}`),
      h("p", { class: "hint mono small" }, `ID ${dev.id}${dev.physical_ref ? ` · 物理叶 ${dev.physical_ref}` : ""}`),
    );
    const portList = h("ul", { class: "port-list" });
    for (const port of devSpec.ports || []) {
      portList.append(h("li", {
        class: "mono small",
        "data-port": port.name,
        "data-direction": port.direction,
        "data-signal": port.signal,
        "data-unit": port.unit,
      }, `${signalPortLabel(port)} · 名称 ${port.name} · 方向 ${port.direction} · 类型 ${port.signal} · 单位 ${port.unit} · 扇出 ${port.fanout || "single"}`));
    }
    host.append(portList);
    const paramBox = h("div", { class: "signal-params" });
    addParamEditor(dev, devSpec, paramBox);
    host.append(paramBox);

    if (devSpec.ports?.length) {
      const portSelect = h("select", { id: "signal-binding-port", class: "select mono" });
      for (const port of devSpec.ports) {
        portSelect.append(h("option", { value: port.name },
          `${signalPortLabel(port)} (${port.direction}/${port.signal}/${port.unit})`));
      }
      const instSelect = h("select", { id: "signal-binding-physical", class: "select mono" });
      for (const inst of design()?.network?.instances || []) {
        instSelect.append(h("option", { value: inst.id }, `${inst.id} · ${inst.kind}`));
      }
      const physicalPortInput = h("input", {
        id: "signal-binding-physical-port", class: "input mono", type: "text", value: "in",
      });
      host.append(
        h("div", { class: "signal-binding-add exp-row" },
          h("label", { class: "field exp-field" },
            h("span", { class: "field__label" }, "绑定端口"), portSelect),
          h("label", { class: "field exp-field" },
            h("span", { class: "field__label" }, "物理实例"), instSelect),
          h("label", { class: "field exp-field" },
            h("span", { class: "field__label" }, "物理端口/参数"), physicalPortInput),
          h("button", {
            type: "button", id: "signal-add-binding-btn", class: "btn btn--ghost btn--small",
            onclick: () => {
              const port = portSelect.value;
              const physical = instSelect.value;
              const physicalPort = physicalPortInput.value.trim();
              if (!physical || !physicalPort) { setNotice("外部绑定需要物理实例与端口"); return; }
              const taken = new Set(graph().bindings.map((b) => b.id));
              let id = `${dev.id}_b_${port}`;
              if (taken.has(id)) id = `${id}_${taken.size + 1}`;
              const res = addSignalBinding(graph(), {
                id,
                device: dev.id,
                port,
                physical_instance: physical,
                physical_port: physicalPort,
              });
              if (!res.ok) { setNotice(res.error); return; }
              applyGraph(res.graph, `已添加外部绑定 ${id}`);
            },
          }, "添加绑定"),
        ),
      );
    }
  }

  function renderConnections() {
    const host = el("signal-connections");
    if (!host) return;
    host.replaceChildren();
    const current = graph();
    if (!current.connections.length) {
      host.append(h("p", { class: "hint small" }, "暂无信号连线"));
      return;
    }
    for (const conn of current.connections) {
      const selected = conn.id === selectedWireId;
      host.append(h("div", {
        class: `signal-connection-row${selected ? " is-selected" : ""}`,
        "data-connection-id": conn.id,
      },
        h("span", { class: "mono small" }, `${conn.id}: ${conn.source.join(".")} → ${conn.target.join(".")}`),
        h("button", {
          type: "button",
          class: "btn btn--ghost btn--tiny signal-remove-conn",
          "data-remove-conn": conn.id,
          onclick: () => {
            const res = removeSignalConnection(graph(), conn.id);
            if (!res.ok) { setNotice(res.error); return; }
            if (selectedWireId === conn.id) selectedWireId = null;
            applyGraph(res.graph, `已删除连线 ${conn.id}`);
          },
        }, "删除"),
      ));
    }
  }

  function renderBindings() {
    const host = el("signal-bindings");
    if (!host) return;
    host.replaceChildren();
    const current = graph();
    if (!current.bindings.length) {
      host.append(h("p", { class: "hint small" }, "暂无外部绑定"));
      return;
    }
    for (const binding of current.bindings) {
      host.append(h("div", {
        class: "signal-binding-row",
        "data-binding-id": binding.id,
      },
        h("span", { class: "mono small" },
          `${binding.id}: ${binding.device}.${binding.port} ↔ ${binding.physical_instance}.${binding.physical_port}`),
        h("button", {
          type: "button",
          class: "btn btn--ghost btn--tiny signal-remove-binding",
          "data-remove-binding": binding.id,
          onclick: () => {
            const res = removeSignalBinding(graph(), binding.id);
            if (!res.ok) { setNotice(res.error); return; }
            applyGraph(res.graph, `已删除外部绑定 ${binding.id}`);
          },
        }, "删除"),
      ));
    }
  }

  function renderDiagnostics() {
    const host = el("signal-diagnostics");
    if (!host) return;
    host.replaceChildren();
    const list = diagnostics();
    if (!list.length) {
      host.append(h("p", { class: "hint small" }, "暂无信号图诊断"));
      return;
    }
    for (const diag of list) {
      const label = [
        diag.source_instance ? `源 ${diag.source_instance}${diag.source_port ? `.${diag.source_port}` : ""}` : null,
        diag.target_instance ? `目标 ${diag.target_instance}${diag.target_port ? `.${diag.target_port}` : ""}` : null,
        diag.instance ? `实例 ${diag.instance}${diag.port ? `.${diag.port}` : ""}` : null,
      ].filter(Boolean).join(" · ");
      host.append(h("button", {
        type: "button",
        class: "diagnostic signal-diagnostic",
        "data-code": diag.code || "",
        "data-source-instance": diag.source_instance || diag.instance || "",
        "data-source-port": diag.source_port || diag.port || "",
        "data-target-instance": diag.target_instance || "",
        "data-target-port": diag.target_port || "",
        onclick: () => {
          const targetInst = diag.source_instance || diag.target_instance || diag.instance;
          if (targetInst && graph().devices.some((d) => d.id === targetInst)) {
            selectedId = targetInst;
            selectedWireId = null;
            render();
          }
          setNotice(`${diag.code || "diagnostic"}: ${diag.message || ""}`);
        },
      }, `${diag.code || "diagnostic"}: ${diag.message || ""}${label ? ` [${label}]` : ""}`));
    }
  }

  function renderSummary() {
    const node = el("signal-summary");
    if (!node) return;
    const current = graph();
    const currentView = view();
    const stateText = currentView.validationState === "validating"
      ? "正在校验"
      : (currentView.preview?.can_run ? "校验通过" : (currentView.preview ? "校验未通过" : "尚未校验"));
    node.textContent = `信号图 ${current.devices.length} 器件 · ${current.connections.length} 连线 · ${current.bindings.length} 绑定 · 状态 ${stateText}`;
  }

  function render() {
    if (!el("signal-canvas")) return;
    syncSelectOptions();
    renderInspector();
    renderConnections();
    renderBindings();
    renderDiagnostics();
    renderSummary();
    const v = view();
    el("signal-undo-btn").disabled = !(v.history?.length > 0);
    el("signal-redo-btn").disabled = !(v.redoStack?.length > 0);
    el("signal-duplicate-btn").disabled = !selectedId;
    el("signal-delete-btn").disabled = !selectedId && !selectedWireId;
    el("signal-clear-pending-btn").hidden = !pendingPort;
    el("signal-status").textContent = noticeText;
    canvas?.render();
  }

  function sync() {
    const current = graph();
    if (selectedId && !current.devices.some((d) => d.id === selectedId)) selectedId = null;
    if (selectedWireId && !current.connections.some((c) => c.id === selectedWireId)) selectedWireId = null;
    render();
  }

  buildLayout();
  engineeringPanel.subscribe?.(sync);
  sync();

  return {
    sync,
    render,
    getGraph: () => graph(),
    selectDevice(id) {
      selectedId = id;
      selectedWireId = null;
      render();
    },
    locateDevice(id) {
      if (!id) return;
      selectedId = id;
      selectedWireId = null;
      render();
    },
    fit() { canvas?.fit?.(); },
  };
}
