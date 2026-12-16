/* P3A A4 — optical network pure graph operations (zero DOM, node-testable).
   Designs are plain optical_network_v1 objects; every operation returns a new
   object and never mutates the input draft. */
"use strict";

const DEFAULT_BASIS = "discrete_orthogonal";

function clone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function diag(code, message, opts = {}) {
  return {
    code,
    message,
    instance: opts.instance ?? null,
    port: opts.port ?? null,
    connection_id: opts.connection_id ?? null,
    path: opts.path ?? null,
    slot_range: opts.slot_range ?? null,
  };
}

function deviceMap(catalog) {
  if (!catalog) return null;
  if (catalog.devices) return catalog.devices;
  if (catalog.catalog && catalog.catalog.devices) return catalog.catalog.devices;
  return catalog;
}

function portDef(device, portName) {
  if (!device || !Array.isArray(device.ports)) return null;
  return device.ports.find((p) => p.name === portName) || null;
}

function endpointPair(endpoint) {
  if (Array.isArray(endpoint)) return { instance: endpoint[0], port: endpoint[1] };
  return { instance: endpoint?.instance, port: endpoint?.port };
}

export function blankDesign(options = {}) {
  const title = typeof options.title === "string" ? options.title : "";
  const nodes = {};
  for (const [id, pos] of Object.entries(options.nodes || {})) {
    nodes[id] = {
      name: typeof pos.name === "string" ? pos.name : id,
      x: Number.isFinite(pos.x) ? pos.x : 0,
      y: Number.isFinite(pos.y) ? pos.y : 0,
    };
  }
  return {
    schema: "optical_network_v1",
    design_id: typeof options.design_id === "string" ? options.design_id : "untitled",
    revision: Number.isInteger(options.revision) ? options.revision : 0,
    library_version: "1",
    network: {
      clock_period_s: 40e-9,
      bases: [{
        name: DEFAULT_BASIS,
        kind: "discrete",
        orthogonal: true,
        windows: [[0, 1]],
        period_s: null,
      }],
      instances: [],
      connections: [],
      external_ports: [],
    },
    layout: { title, nodes, view: { x: 0, y: 0, zoom: 1 }, wires: {} },
    observations: { targets: [], start_slot: null, xingqi: null },
    run_defaults: {
      mode: "sample",
      warmup_slots: 0,
      acquisition_slots: 8,
      history: "bounded",
      budget_bytes: null,
      seed: 0,
      repeat: 0,
      gate_impl: "local",
      check_policy: "slot",
      quadratures: ["x"],
    },
  };
}

export function checkConnection(design, from, to, catalog) {
  const src = endpointPair(from);
  const dst = endpointPair(to);
  if (!src.instance || !src.port || !dst.instance || !dst.port) {
    return diag("unknown_connection_endpoint", "连接端点必须包含实例 ID 和端口名", {
      path: "network.connections",
    });
  }
  const instances = new Map((design.network?.instances || []).map((i) => [i.id, i]));
  const srcInst = instances.get(src.instance);
  const dstInst = instances.get(dst.instance);
  if (!srcInst || !dstInst) {
    return diag("unknown_connection_endpoint", `未知实例 ${!srcInst ? src.instance : dst.instance}`, {
      instance: !srcInst ? src.instance : dst.instance,
      path: "network.connections",
    });
  }
  const devices = deviceMap(catalog);
  const srcDev = devices?.[srcInst.kind];
  const dstDev = devices?.[dstInst.kind];
  if (!devices || !srcDev || !dstDev) {
    return diag("unknown_connection_endpoint", "器件表缺失，无法校验端口", {
      path: "network.connections",
    });
  }
  const srcPort = portDef(srcDev, src.port);
  const dstPort = portDef(dstDev, dst.port);
  if (!srcPort || srcPort.direction !== "out") {
    return diag("unknown_connection_endpoint", `${src.instance}.${src.port} 不是输出端口`, {
      instance: src.instance, port: src.port, path: "network.connections",
    });
  }
  if (!dstPort || dstPort.direction !== "in") {
    return diag("unknown_connection_endpoint", `${dst.instance}.${dst.port} 不是输入端口`, {
      instance: dst.instance, port: dst.port, path: "network.connections",
    });
  }
  if (srcPort.signal !== dstPort.signal) {
    return diag("signal_mismatch", `${src.instance}.${src.port} 与 ${dst.instance}.${dst.port} 信号类型不兼容`, {
      instance: dst.instance, port: dst.port, path: "network.connections",
    });
  }
  if (srcPort.signal !== "optical") {
    return diag("unsupported_connection", "经典读数通过器件参数引用绑定，不建立光学连线", {
      instance: src.instance, port: src.port, path: "network.connections",
    });
  }
  const connections = design.network?.connections || [];
  const fanout = connections.find((c) => c.source[0] === src.instance && c.source[1] === src.port);
  if (fanout) {
    return diag("optical_fanout", `光学输出 ${src.instance}.${src.port} 不能复制扇出`, {
      instance: src.instance, port: src.port, connection_id: fanout.id,
      path: "network.connections",
    });
  }
  const driven = connections.find((c) => c.target[0] === dst.instance && c.target[1] === dst.port);
  if (driven) {
    return diag("duplicate_drive", `输入端口 ${dst.instance}.${dst.port} 已被 ${driven.id} 驱动`, {
      instance: dst.instance, port: dst.port, connection_id: driven.id,
      path: "network.connections",
    });
  }
  return null;
}

function uniqueId(base, taken) {
  if (!taken.has(base)) return base;
  let n = 2;
  while (taken.has(`${base}_${n}`)) n += 1;
  return `${base}_${n}`;
}

function remapReadoutParams(instance, mapping) {
  const out = clone(instance);
  const visit = (value) => {
    if (Array.isArray(value)) return value.map(visit);
    if (!value || typeof value !== "object") return value;
    if (Object.keys(value).length === 1 && value.$readout && typeof value.$readout === "object") {
      const ref = { ...value.$readout };
      if (mapping.has(ref.instance)) ref.instance = mapping.get(ref.instance);
      return { $readout: ref };
    }
    const next = {};
    for (const [k, v] of Object.entries(value)) next[k] = visit(v);
    return next;
  };
  out.params = visit(out.params || {});
  return out;
}

export function copySelection(design, ids, newId) {
  const next = clone(design);
  const selected = [...new Set(ids || [])].filter((id) =>
    next.network.instances.some((i) => i.id === id));
  if (!selected.length) return next;
  const takenInstanceIds = new Set(next.network.instances.map((i) => i.id));
  const makeId = typeof newId === "function"
    ? newId
    : (old) => `${newId === undefined ? "copy" : String(newId)}_${old}`;
  const mapping = new Map();
  for (const oldId of selected) {
    let candidate = String(makeId(oldId));
    if (candidate === oldId || takenInstanceIds.has(candidate)) {
      candidate = uniqueId(`${candidate}`, takenInstanceIds);
    }
    takenInstanceIds.add(candidate);
    mapping.set(oldId, candidate);
  }
  const sourceInstances = next.network.instances.filter((i) => mapping.has(i.id));
  const copiedInstances = sourceInstances.map((inst) => {
    const c = remapReadoutParams(inst, mapping);
    c.id = mapping.get(inst.id);
    return c;
  });
  next.network.instances.push(...copiedInstances);

  const takenConnectionIds = new Set(next.network.connections.map((c) => c.id));
  const copiedConnections = [];
  for (const conn of next.network.connections.slice()) {
    const srcIn = mapping.has(conn.source[0]);
    const dstIn = mapping.has(conn.target[0]);
    if (!srcIn || !dstIn) continue;
    let id = `${conn.id}_copy`;
    if (takenConnectionIds.has(id)) {
      // Rebuild on demand; same selection copy may use a deterministic suffix.
      const suffix = mapping.get(conn.source[0]) || "copy";
      id = uniqueId(`${conn.id}_${suffix}`, takenConnectionIds);
    }
    takenConnectionIds.add(id);
    const c = {
      id,
      source: [mapping.get(conn.source[0]), conn.source[1]],
      target: [mapping.get(conn.target[0]), conn.target[1]],
    };
    copiedConnections.push(c);
    if (next.layout.wires && next.layout.wires[conn.id]) {
      const wire = clone(next.layout.wires[conn.id]);
      wire.points = (wire.points || []).map(([x, y]) => [x + 40, y + 40]);
      next.layout.wires[id] = wire;
    }
  }
  next.network.connections.push(...copiedConnections);

  for (const oldId of selected) {
    const newInstanceId = mapping.get(oldId);
    const oldNode = next.layout.nodes[oldId] || { name: oldId, x: 0, y: 0 };
    next.layout.nodes[newInstanceId] = {
      name: `${oldNode.name} 副本`,
      x: oldNode.x + 40,
      y: oldNode.y + 40,
    };
  }

  return next;
}

function removeInstances(design, ids) {
  const drop = new Set(ids);
  const next = clone(design);
  next.network.instances = next.network.instances.filter((i) => !drop.has(i.id));
  const removedConns = new Set();
  next.network.connections = next.network.connections.filter((c) => {
    const keep = !drop.has(c.source[0]) && !drop.has(c.target[0]);
    if (!keep) removedConns.add(c.id);
    return keep;
  });
  for (const id of drop) delete next.layout.nodes[id];
  for (const cid of removedConns) delete next.layout.wires[cid];
  const targets = [];
  for (const target of next.observations.targets || []) {
    const terms = (target.terms || []).filter((t) => !drop.has(t.instance));
    if (terms.length) targets.push({ ...target, terms });
  }
  next.observations.targets = targets;
  if (next.observations.xingqi && next.observations.xingqi.roles) {
    for (const [role, value] of Object.entries(next.observations.xingqi.roles)) {
      if (drop.has(value)) next.observations.xingqi.roles[role] = null;
    }
  }
  return next;
}

export function applyEdit(design, action) {
  if (!design || !action || typeof action !== "object") return design;
  const next = clone(design);
  switch (action.type) {
    case "add_instance": {
      const inst = action.instance;
      if (!inst || !inst.id || !inst.kind) return design;
      if (next.network.instances.some((i) => i.id === inst.id)) return design;
      const copy = {
        id: String(inst.id),
        kind: String(inst.kind),
        version: inst.version ?? 1,
        basis: inst.basis ?? DEFAULT_BASIS,
        params: clone(inst.params || {}),
      };
      next.network.instances.push(copy);
      if (!next.layout.nodes[copy.id]) {
        const index = next.network.instances.length - 1;
        next.layout.nodes[copy.id] = {
          name: copy.id,
          x: Number.isFinite(action.x) ? action.x : 80 + (index % 4) * 180,
          y: Number.isFinite(action.y) ? action.y : 60 + Math.floor(index / 4) * 110,
        };
      }
      if (Number.isFinite(action.x)) next.layout.nodes[copy.id].x = action.x;
      if (Number.isFinite(action.y)) next.layout.nodes[copy.id].y = action.y;
      if (typeof action.name === "string" && action.name) next.layout.nodes[copy.id].name = action.name;
      return next;
    }
    case "remove_instances":
      return removeInstances(design, Array.isArray(action.ids) ? action.ids : [action.id]);
    case "move_instance": {
      const node = next.layout.nodes[action.id];
      if (!node) return design;
      if (Number.isFinite(action.x)) node.x = action.x;
      if (Number.isFinite(action.y)) node.y = action.y;
      return next;
    }
    case "rename_instance": {
      const node = next.layout.nodes[action.id];
      if (!node || typeof action.name !== "string") return design;
      node.name = action.name;
      return next;
    }
    case "connect": {
      const conn = action.connection;
      if (!conn || !conn.id || !Array.isArray(conn.source) || !Array.isArray(conn.target)) {
        return design;
      }
      if (next.network.connections.some((c) => c.id === conn.id)) return design;
      const problem = checkConnection(design, conn.source, conn.target, action.catalog);
      if (problem) return design;
      next.network.connections.push({
        id: String(conn.id),
        source: [String(conn.source[0]), String(conn.source[1])],
        target: [String(conn.target[0]), String(conn.target[1])],
      });
      return next;
    }
    case "disconnect": {
      if (!next.network.connections.some((c) => c.id === action.connection_id)) return design;
      next.network.connections = next.network.connections.filter((c) => c.id !== action.connection_id);
      delete next.layout.wires[action.connection_id];
      return next;
    }
    case "set_wire_points": {
      if (!next.network.connections.some((c) => c.id === action.connection_id)) return design;
      if (!Array.isArray(action.points)) return design;
      const points = [];
      for (const p of action.points) {
        if (!Array.isArray(p) || p.length !== 2 || !Number.isFinite(p[0]) || !Number.isFinite(p[1])) {
          return design;
        }
        points.push([Math.max(-1e6, Math.min(1e6, p[0])), Math.max(-1e6, Math.min(1e6, p[1]))]);
      }
      next.layout.wires[action.connection_id] = { points };
      return next;
    }
    case "set_param": {
      const inst = next.network.instances.find((i) => i.id === action.id);
      if (!inst) return design;
      inst.params = { ...(inst.params || {}), [action.key]: clone(action.value) };
      return next;
    }
    case "set_observations": {
      if (!action.observations || typeof action.observations !== "object") return design;
      next.observations = clone(action.observations);
      return next;
    }
    case "set_run_defaults": {
      if (!action.run_defaults || typeof action.run_defaults !== "object") return design;
      next.run_defaults = { ...next.run_defaults, ...clone(action.run_defaults) };
      return next;
    }
    case "set_title": {
      if (typeof action.title !== "string") return design;
      next.layout.title = action.title;
      return next;
    }
    case "set_layout_view": {
      if (action.view && typeof action.view === "object") {
        next.layout.view = { ...next.layout.view, ...clone(action.view) };
      }
      return next;
    }
    default:
      return design;
  }
}
