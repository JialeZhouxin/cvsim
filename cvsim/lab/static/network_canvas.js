/* P3A A4 — SVG canvas for optical_network_v1 designs (DOM + pointer events).
   Pure design mutations stay in network_graph.js; this module only renders and
   reports user gestures (select, port click, move, pan/zoom, box select). */
"use strict";

import { el } from "./svg_kit.js";
import { slotTimeLabel } from "./network_results.js";

const NODE_W = 156;
const NODE_H = 76;

function devicePorts(device) {
  const ports = Array.isArray(device?.ports) ? device.ports : [];
  const inputs = ports.filter((p) => p.direction === "in");
  const outputs = ports.filter((p) => p.direction === "out");
  return { inputs, outputs, all: ports };
}

function portPosition(node, portDef, side, index, count) {
  const x = node.x;
  const y = node.y;
  const usable = count <= 1 ? NODE_H / 2 : 28 + index * ((NODE_H - 42) / Math.max(1, count - 1));
  return {
    x: side === "in" ? x : x + NODE_W,
    y: y + usable,
  };
}

const SIGNAL_SHORT = { optical: "光", analog: "模", digital: "数", control: "控", classical: "经" };

function portLabelText(port) {
  const arrow = port.direction === "in" ? "◀" : "▶";
  const type = SIGNAL_SHORT[port.signal] || port.signal || "";
  const unit = port.unit ? `·${port.unit}` : "";
  return `${arrow} ${port.name}·${type}${unit}`;
}

function diagnosticEndpointList(diag) {
  if (!diag || typeof diag !== "object") return [];
  const out = [];
  const seen = new Set();
  const add = (instance, port) => {
    if (!instance) return;
    const inst = String(instance);
    const prt = port === undefined || port === null || port === "" ? null : String(port);
    const key = `${inst}.${prt ?? ""}`;
    if (seen.has(key)) return;
    seen.add(key);
    out.push({ instance: inst, port: prt });
  };
  add(diag.source_instance, diag.source_port);
  add(diag.target_instance, diag.target_port);
  add(diag.instance, diag.port);
  const details = diag.details && typeof diag.details === "object" ? diag.details : {};
  if (Array.isArray(details.edges)) {
    for (const edge of details.edges) {
      if (Array.isArray(edge) && edge.length >= 4) {
        add(edge[0], edge[1]);
        add(edge[2], edge[3]);
      }
    }
  }
  if (Array.isArray(details.source) && details.source.length === 2) {
    add(details.source[0], details.source[1]);
  }
  if (Array.isArray(details.targets)) {
    for (const item of details.targets) {
      if (Array.isArray(item) && item.length >= 2) add(item[0], item[1]);
    }
  }
  return out;
}

export function initNetworkCanvas(svg, api) {
  const NS = svg.namespaceURI || "http://www.w3.org/2000/svg";
  const prefix = api?.classPrefix || "";
  const cls = (base) => `${prefix}${base}`;
  const nodeClass = cls("network-node");
  const portClass = cls("port");
  const wireClass = cls("wire");
  const wireHitClass = cls("wire-hit");
  svg.setAttribute("tabindex", "0");
  let viewport = svg.querySelector("[data-layer='viewport']");
  if (!viewport) {
    viewport = el("g", { "data-layer": "viewport" });
    svg.appendChild(viewport);
  }
  let edgesLayer = viewport.querySelector("[data-layer='edges']");
  if (!edgesLayer) {
    edgesLayer = el("g", { "data-layer": "edges" });
    viewport.appendChild(edgesLayer);
  }
  let nodesLayer = viewport.querySelector("[data-layer='nodes']");
  if (!nodesLayer) {
    nodesLayer = el("g", { "data-layer": "nodes" });
    viewport.appendChild(nodesLayer);
  }
  let transientLayer = viewport.querySelector("[data-layer='transient']");
  if (!transientLayer) {
    transientLayer = el("g", { "data-layer": "transient" });
    viewport.appendChild(transientLayer);
  }

  let view = { x: 40, y: 30, zoom: 1 };
  let dragState = null;
  let panState = null;
  let boxState = null;
  let dragPreview = null; // {id,x,y} during move (not committed to design)
  let pending = null;
  let diagnostic = null;
  let suppressClick = false;

  function designView() {
    const d = api.getDesign();
    const v = d?.layout?.view || {};
    return {
      x: Number.isFinite(v.x) ? v.x : 0,
      y: Number.isFinite(v.y) ? v.y : 0,
      zoom: Number.isFinite(v.zoom) && v.zoom > 0 ? v.zoom : 1,
    };
  }

  function syncViewFromDesign() {
    view = designView();
    applyTransform();
  }

  function applyTransform() {
    viewport.setAttribute("transform", `translate(${view.x} ${view.y}) scale(${view.zoom})`);
  }

  function nodeBox(id, design) {
    const nodeLayout = design?.layout?.nodes?.[id] || { x: 0, y: 0 };
    let x = Number.isFinite(nodeLayout.x) ? nodeLayout.x : 0;
    let y = Number.isFinite(nodeLayout.y) ? nodeLayout.y : 0;
    if (dragPreview && dragPreview.id === id) {
      x = dragPreview.x;
      y = dragPreview.y;
    }
    return { x, y, w: NODE_W, h: NODE_H };
  }

  function portGeometry(design, catalog, definitions) {
    const geometry = new Map();
    const instances = design?.network?.instances || [];
    for (const inst of instances) {
      let dev = catalog?.[inst.kind];
      if (inst.kind === "component") {
        const def = (definitions || []).find((item) =>
          item.definition_id === inst.definition_id
          && item.version === inst.definition_version);
        if (def) {
          dev = {
            label: `${def.definition_id}@${def.version}`,
            ports: (def.ports || []).map((port) => ({
              ...port,
              basis_required: port.signal === "optical",
            })),
            component: true,
            definition: def,
          };
        }
      }
      const { inputs, outputs, all } = devicePorts(dev);
      const box = nodeBox(inst.id, design);
      const map = new Map();
      inputs.forEach((p, idx) => {
        const pos = portPosition(box, p, "in", idx, inputs.length);
        map.set(p.name, { ...pos, def: p });
      });
      outputs.forEach((p, idx) => {
        const pos = portPosition(box, p, "out", idx, outputs.length);
        map.set(p.name, { ...pos, def: p });
      });
      geometry.set(inst.id, { box, ports: map, inputs, outputs, all, dev });
    }
    return geometry;
  }

  function edgePath(a, b, wireLayout) {
    if (wireLayout && Array.isArray(wireLayout.points) && wireLayout.points.length) {
      const pts = [[a.x, a.y], ...wireLayout.points.map((p) => [p[0], p[1]]), [b.x, b.y]];
      return pts.map((p, idx) => `${idx === 0 ? "M" : "L"} ${p[0]} ${p[1]}`).join(" ");
    }
    const dx = Math.max(36, Math.abs(b.x - a.x) * 0.45);
    return `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`;
  }

  function render() {
    const design = api.getDesign();
    const catalog = api.getCatalog();
    const selection = api.getSelection ? api.getSelection() : new Set();
    const currentPending = api.getPending ? api.getPending() : pending;
    const diagnostics = api.getDiagnostics
      ? (api.getDiagnostics() || []).filter(Boolean)
      : (() => {
          const one = api.getDiagnostic ? api.getDiagnostic() : diagnostic;
          return one ? [one] : [];
        })();
    const currentDiag = diagnostics[0] || null;
    view = { ...view };
    applyTransform();
    edgesLayer.replaceChildren();
    nodesLayer.replaceChildren();
    transientLayer.replaceChildren();
    if (!design) return;
    const definitions = api.getDefinitions
      ? api.getDefinitions()
      : (design.definitions || []);
    const geometry = portGeometry(design, catalog, definitions);
    const nodeErrors = new Map();
    const errorConnections = new Set();
    for (const diag of diagnostics) {
      const endpoints = diagnosticEndpointList(diag);
      for (const ep of endpoints) {
        if (!nodeErrors.has(ep.instance)) nodeErrors.set(ep.instance, new Set());
        if (ep.port) nodeErrors.get(ep.instance).add(ep.port);
      }
      const details = diag.details && typeof diag.details === "object" ? diag.details : {};
      if (details.connection_id) errorConnections.add(String(details.connection_id));
      if (diag.source_instance && diag.target_instance) {
        for (const conn of design.network.connections || []) {
          const exact = conn.source[0] === diag.source_instance
            && conn.source[1] === diag.source_port
            && conn.target[0] === diag.target_instance
            && conn.target[1] === diag.target_port;
          if (exact) errorConnections.add(conn.id);
        }
      }
    }

    for (const conn of design.network.connections || []) {
      const src = geometry.get(conn.source[0]);
      const dst = geometry.get(conn.target[0]);
      if (!src || !dst) continue;
      const a = src.ports.get(conn.source[1]);
      const b = dst.ports.get(conn.target[1]);
      if (!a || !b) continue;
      const d = edgePath(a, b, design.layout?.wires?.[conn.id]);
      const selected = selection.has(`wire:${conn.id}`) || selection.has(conn.id);
      const wireError = errorConnections.has(conn.id);
      const hit = el("path", {
        d, class: wireHitClass, "data-connection-id": conn.id, "data-wire-id": conn.id,
        fill: "none",
      });
      const path = el("path", {
        d, class: `${wireClass}${selected ? " is-selected" : ""}${wireError ? " has-error" : ""}`,
        "data-connection-id": conn.id, "data-wire-id": conn.id,
        "data-has-error": wireError ? "true" : null,
        title: `${conn.source[0]}.${conn.source[1]} → ${conn.target[0]}.${conn.target[1]}`,
      });
      const onClick = (ev) => {
        ev.stopPropagation();
        api.onWireClick?.(conn.id, ev);
      };
      hit.addEventListener("click", onClick);
      path.addEventListener("click", onClick);
      edgesLayer.append(hit, path);
    }

    const instances = design.network.instances || [];
    for (const inst of instances) {
      const ginfo = geometry.get(inst.id);
      if (!ginfo) continue;
      const nodeLayout = design.layout.nodes?.[inst.id] || {};
      const display = typeof nodeLayout.name === "string" ? nodeLayout.name : inst.id;
      const box = ginfo.box;
      const selected = selection.has(inst.id);
      const errorPorts = nodeErrors.get(inst.id) || null;
      const isError = Boolean(errorPorts);
      const g = el("g", {
        class: `${nodeClass}${selected ? " is-selected" : ""}${isError ? " has-error" : ""}`,
        "data-id": inst.id,
        "data-instance": inst.id,
        "data-kind": inst.kind,
        "data-has-error": isError ? "true" : null,
        transform: `translate(${box.x} ${box.y})`,
      });
      const rect = el("rect", {
        class: "node-body", x: 0, y: 0, width: NODE_W, height: NODE_H, rx: 8,
      });
      const label = el("text", { class: "node-label", x: 10, y: 21 });
      label.textContent = display.length > 18 ? `${display.slice(0, 17)}…` : display;
      const title = el("title", {});
      title.textContent = `${display} (${inst.id}) · ${ginfo.dev?.label || inst.kind}`;
      const kind = el("text", { class: "node-kind", x: 10, y: 37 });
      let subtitle = ginfo.dev?.label || inst.kind;
      if (inst.kind === "component") {
        subtitle = `${inst.definition_id}@${inst.definition_version} · ${inst.model || "per_device"}`;
      } else if (inst.kind === "delay") {
        const slots = inst.params?.d;
        const period = design.network.clock_period_s ?? 40e-9;
        subtitle = `延时 ${slots} 槽 · ${slotTimeLabel(slots, period)}`;
      }
      kind.textContent = subtitle.length > 20 ? `${subtitle.slice(0, 19)}…` : subtitle;
      const idText = el("text", { class: "node-id", x: 10, y: NODE_H - 8 });
      idText.textContent = inst.id.length > 22 ? `${inst.id.slice(0, 21)}…` : inst.id;
      g.append(title, rect, label, kind, idText);

      const onPointerDown = (ev) => {
        if (ev.button !== undefined && ev.button !== 0) return;
        if (ev.target.closest?.("[data-port]")) return;
        ev.stopPropagation();
        suppressClick = false;
        if (ev.shiftKey) {
          // Dispatch selection once here and swallow the trailing click.
          suppressClick = true;
          api.onNodeClick?.(inst.id, ev);
          return;
        }
        const rectSvg = svg.getBoundingClientRect();
        dragState = {
          id: inst.id,
          startClientX: ev.clientX,
          startClientY: ev.clientY,
          rectLeft: rectSvg.left,
          rectTop: rectSvg.top,
          origX: box.x,
          origY: box.y,
          moved: false,
        };
        dragPreview = { id: inst.id, x: box.x, y: box.y };
        svg.setPointerCapture?.(ev.pointerId);
      };
      g.addEventListener("pointerdown", onPointerDown);
      g.addEventListener("click", (ev) => {
        ev.stopPropagation();
        if (suppressClick) {
          suppressClick = false;
          return;
        }
        api.onNodeClick?.(inst.id, ev);
      });
      g.addEventListener("dblclick", (ev) => {
        ev.stopPropagation();
        api.onNodeDoubleClick?.(inst.id, ev);
      });

      for (const [portName, pinfo] of ginfo.ports) {
        const isPending = currentPending
          && currentPending.instance === inst.id && currentPending.port === portName;
        const portError = Boolean(errorPorts && errorPorts.has(portName));
        const unit = pinfo.def.unit ? String(pinfo.def.unit) : "";
        const circle = el("circle", {
          class: `${portClass} port--${pinfo.def.direction} port--${pinfo.def.signal}`
            + (isPending ? " is-pending" : "") + (portError ? " is-error" : ""),
          cx: pinfo.x - box.x,
          cy: pinfo.y - box.y,
          r: 7,
          "data-instance": inst.id,
          "data-instance-id": inst.id,
          "data-port": portName,
          "data-direction": pinfo.def.direction,
          "data-signal": pinfo.def.signal,
          "data-unit": unit || null,
          "data-has-error": portError ? "true" : null,
        });
        const ptitle = el("title", {});
        ptitle.textContent = `${inst.id}.${portName} (方向 ${pinfo.def.direction} · 类型 ${pinfo.def.signal}`
          + `${unit ? ` · 单位 ${unit}` : ""}${pinfo.def.fanout ? ` · 扇出 ${pinfo.def.fanout}` : ""})`;
        circle.append(ptitle);
        circle.addEventListener("click", (ev) => {
          ev.stopPropagation();
          api.onPortClick?.(inst.id, portName, pinfo.def, ev);
        });
        const ptext = el("text", {
          class: "port-label",
          x: pinfo.def.direction === "in" ? 10 : NODE_W - 10,
          y: pinfo.y - box.y + 4,
          "text-anchor": pinfo.def.direction === "in" ? "start" : "end",
        });
        ptext.textContent = portLabelText(pinfo.def);
        ptext.addEventListener("click", (ev) => {
          ev.stopPropagation();
          api.onPortClick?.(inst.id, portName, pinfo.def, ev);
        });
        g.append(circle, ptext);
      }
      nodesLayer.appendChild(g);
    }

    if (currentPending && api.getDesign) {
      const ginfo = geometry.get(currentPending.instance);
      const pinfo = ginfo?.ports.get(currentPending.port);
      if (pinfo) {
        const ring = el("circle", {
          class: "pending-ring", cx: pinfo.x, cy: pinfo.y, r: 12,
        });
        edgesLayer.appendChild(ring);
      }
    }
    for (const instanceId of nodeErrors.keys()) {
      const ginfo = geometry.get(instanceId);
      if (!ginfo) continue;
      const ring = el("rect", {
        class: "error-ring",
        "data-instance": instanceId,
        x: ginfo.box.x - 4, y: ginfo.box.y - 4,
        width: NODE_W + 8, height: NODE_H + 8, rx: 10,
      });
      edgesLayer.appendChild(ring);
    }
    if (boxState?.rect) {
      const r = boxState.rect;
      transientLayer.appendChild(el("rect", {
        class: "selection-box", x: r.x, y: r.y, width: r.w, height: r.h,
      }));
    }
  }

  function clientToWorld(ev) {
    const rect = svg.getBoundingClientRect();
    const rootX = ev.clientX - rect.left;
    const rootY = ev.clientY - rect.top;
    return { x: (rootX - view.x) / view.zoom, y: (rootY - view.y) / view.zoom };
  }

  svg.addEventListener("pointerdown", (ev) => {
    if (ev.button !== undefined && ev.button !== 0) return;
    if (ev.target.closest?.(".network-node, .wire, .wire-hit, [data-port]")) return;
    ev.preventDefault();
    if (ev.shiftKey && !api.getPending?.()) {
      const p = clientToWorld(ev);
      boxState = { startClientX: ev.clientX, startClientY: ev.clientY, startWorld: p, rect: { x: p.x, y: p.y, w: 0, h: 0 } };
    } else {
      panState = { startClientX: ev.clientX, startClientY: ev.clientY, origX: view.x, origY: view.y, moved: false };
    }
    svg.setPointerCapture?.(ev.pointerId);
  });

  svg.addEventListener("pointermove", (ev) => {
    if (dragState) {
      const dx = ev.clientX - dragState.startClientX;
      const dy = ev.clientY - dragState.startClientY;
      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) dragState.moved = true;
      dragPreview = {
        id: dragState.id,
        x: dragState.origX + dx / view.zoom,
        y: dragState.origY + dy / view.zoom,
      };
      render();
      return;
    }
    if (boxState) {
      const p = clientToWorld(ev);
      boxState.rect = {
        x: Math.min(boxState.startWorld.x, p.x),
        y: Math.min(boxState.startWorld.y, p.y),
        w: Math.abs(p.x - boxState.startWorld.x),
        h: Math.abs(p.y - boxState.startWorld.y),
      };
      render();
      return;
    }
    if (panState) {
      view.x = panState.origX + (ev.clientX - panState.startClientX);
      view.y = panState.origY + (ev.clientY - panState.startClientY);
      if (Math.abs(ev.clientX - panState.startClientX) > 2 || Math.abs(ev.clientY - panState.startClientY) > 2) {
        panState.moved = true;
      }
      applyTransform();
    }
  });

  function finishPointer(ev) {
    if (dragState) {
      const state = dragState;
      const preview = dragPreview;
      dragState = null;
      dragPreview = null;
      if (state.moved && preview) {
        suppressClick = true;
        api.onNodeMove?.(state.id, Math.round(preview.x), Math.round(preview.y));
      } else {
        suppressClick = true;
        api.onNodeClick?.(state.id, ev);
      }
      render();
      return;
    }
    if (boxState) {
      const state = boxState;
      boxState = null;
      const rect = state.rect;
      if (rect && rect.w > 4 && rect.h > 4) {
        const design = api.getDesign();
        const ids = [];
        for (const inst of design?.network?.instances || []) {
          const nodeLayout = design.layout.nodes?.[inst.id] || { x: 0, y: 0 };
          const x = nodeLayout.x ?? 0;
          const y = nodeLayout.y ?? 0;
          if (x + NODE_W >= rect.x && x <= rect.x + rect.w
              && y + NODE_H >= rect.y && y <= rect.y + rect.h) {
            ids.push(inst.id);
          }
        }
        api.onBoxSelect?.(ids, ev);
      }
      render();
      return;
    }
    if (panState) {
      const state = panState;
      panState = null;
      if (state.moved) {
        api.onViewChange?.({ x: view.x, y: view.y, zoom: view.zoom });
      } else {
        api.onBackgroundClick?.(ev);
      }
    }
  }
  svg.addEventListener("pointerup", finishPointer);
  svg.addEventListener("pointercancel", (ev) => {
    dragState = null;
    dragPreview = null;
    panState = null;
    boxState = null;
    render();
    finishPointer(ev);
  });

  svg.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const rect = svg.getBoundingClientRect();
    const rootX = ev.clientX - rect.left;
    const rootY = ev.clientY - rect.top;
    const beforeX = (rootX - view.x) / view.zoom;
    const beforeY = (rootY - view.y) / view.zoom;
    const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
    const nextZoom = Math.max(0.1, Math.min(4, view.zoom * factor));
    view.zoom = nextZoom;
    view.x = rootX - beforeX * nextZoom;
    view.y = rootY - beforeY * nextZoom;
    applyTransform();
    api.onViewChange?.({ x: view.x, y: view.y, zoom: view.zoom });
  }, { passive: false });

  function fit() {
    const design = api.getDesign();
    const instances = design?.network?.instances || [];
    const rect = svg.getBoundingClientRect();
    if (!instances.length) {
      view = { x: 40, y: 30, zoom: 1 };
      applyTransform();
      api.onViewChange?.({ x: view.x, y: view.y, zoom: view.zoom });
      return;
    }
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const inst of instances) {
      const nodeLayout = design.layout.nodes?.[inst.id] || { x: 0, y: 0 };
      const x = nodeLayout.x ?? 0;
      const y = nodeLayout.y ?? 0;
      minX = Math.min(minX, x);
      minY = Math.min(minY, y);
      maxX = Math.max(maxX, x + NODE_W);
      maxY = Math.max(maxY, y + NODE_H);
    }
    const pad = 40;
    const width = Math.max(1, rect.width || 900);
    const height = Math.max(1, rect.height || 600);
    const zoom = Math.max(0.25, Math.min(2, Math.min(
      (width - pad * 2) / Math.max(1, maxX - minX),
      (height - pad * 2) / Math.max(1, maxY - minY),
    )));
    view = {
      zoom,
      x: pad - minX * zoom + Math.max(0, (width - pad * 2 - (maxX - minX) * zoom) / 2),
      y: pad - minY * zoom + Math.max(0, (height - pad * 2 - (maxY - minY) * zoom) / 2),
    };
    applyTransform();
    api.onViewChange?.({ x: view.x, y: view.y, zoom: view.zoom });
  }

  function zoomBy(factor) {
    const rect = svg.getBoundingClientRect();
    const cx = (rect.width || 900) / 2;
    const cy = (rect.height || 600) / 2;
    const worldX = (cx - view.x) / view.zoom;
    const worldY = (cy - view.y) / view.zoom;
    view.zoom = Math.max(0.1, Math.min(4, view.zoom * factor));
    view.x = cx - worldX * view.zoom;
    view.y = cy - worldY * view.zoom;
    applyTransform();
    api.onViewChange?.({ x: view.x, y: view.y, zoom: view.zoom });
  }

  return {
    render,
    fit,
    zoomBy,
    syncViewFromDesign,
    setPending(p) { pending = p; },
    setDiagnostic(d) { diagnostic = d; },
    getView() { return { ...view }; },
    clientToWorld,
  };
}
