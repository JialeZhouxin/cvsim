/* P4A A4 — hierarchical project operations (zero DOM, node-testable).
   Projects are plain optical_network_v2 objects.  Every operation returns a
   new document and never mutates the input; layout/display names never enter
   physical identities. */
"use strict";

const DEFAULT_BASIS = "discrete_orthogonal";

function clone(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

function deepEqual(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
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
  if (!catalog) return {};
  if (catalog.devices) return catalog.devices;
  if (catalog.catalog && catalog.catalog.devices) return catalog.catalog.devices;
  return catalog;
}

function sanitizeId(value) {
  return String(value).replace(/[^A-Za-z0-9_]/g, "_");
}

function uniqueName(base, taken) {
  if (!taken.has(base)) {
    taken.add(base);
    return base;
  }
  let n = 2;
  while (taken.has(`${base}_${n}`)) n += 1;
  const out = `${base}_${n}`;
  taken.add(out);
  return out;
}

function blankNetworkDefaults() {
  return {
    clock_period_s: 40e-9,
    bases: [{
      name: DEFAULT_BASIS,
      kind: "discrete",
      orthogonal: true,
      windows: [[0, 1]],
      period_s: null,
    }],
  };
}

export function isV2Project(doc) {
  return Boolean(doc && doc.schema === "optical_network_v2");
}

export function upgradeToProject(design) {
  const next = clone(design);
  if (isV2Project(next)) return next;
  const defaults = blankNetworkDefaults();
  return {
    schema: "optical_network_v2",
    design_id: next.design_id || "untitled",
    revision: Number.isInteger(next.revision) ? next.revision : 0,
    library_version: typeof next.library_version === "string" ? next.library_version : "1",
    network: {
      clock_period_s: next.network?.clock_period_s ?? defaults.clock_period_s,
      bases: next.network?.bases ?? defaults.bases,
      instances: clone(next.network?.instances || []),
      connections: clone(next.network?.connections || []),
      external_ports: [],
    },
    definitions: [],
    layout: clone(next.layout || {
      title: "", nodes: {}, view: { x: 0, y: 0, zoom: 1 }, wires: {},
    }),
    observations: clone(next.observations || { targets: [], start_slot: null, xingqi: null }),
    run_defaults: clone(next.run_defaults || {}),
  };
}

export function normalizeProject(parsed, options = {}) {
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("项目文件内容不是对象");
  }
  if (parsed.schema !== "optical_network_v2") {
    throw new Error(`不支持的项目格式 ${parsed.schema}`);
  }
  if (typeof parsed.design_id !== "string" || !parsed.design_id) {
    throw new Error("缺少有效的 design_id");
  }
  if (!parsed.network || !Array.isArray(parsed.network.instances)
      || !Array.isArray(parsed.network.connections)) {
    throw new Error("项目缺少有效的 network.instances/connections");
  }
  if (!Array.isArray(parsed.definitions)) {
    throw new Error("项目缺少 definitions 数组");
  }
  const next = clone(parsed);
  const instanceIds = new Set(next.network.instances.map((inst) => inst?.id));
  const nodeKeys = Object.keys(next.layout?.nodes || {});
  for (const key of nodeKeys) {
    if (!instanceIds.has(key)) {
      throw new Error(`布局引用了不存在的实例 ${key}`);
    }
  }
  const defaults = blankNetworkDefaults();
  next.library_version = typeof next.library_version === "string" ? next.library_version : "1";
  next.revision = Number.isInteger(next.revision) ? next.revision : 0;
  next.network.clock_period_s = next.network.clock_period_s ?? defaults.clock_period_s;
  next.network.bases = next.network.bases ?? defaults.bases;
  next.network.external_ports = [];
  next.layout = next.layout || { title: "", nodes: {}, view: { x: 0, y: 0, zoom: 1 }, wires: {} };
  next.layout.title = next.layout.title ?? "";
  next.layout.nodes = next.layout.nodes || {};
  next.layout.view = next.layout.view || { x: 0, y: 0, zoom: 1 };
  next.layout.wires = next.layout.wires || {};
  next.observations = next.observations || { targets: [], start_slot: null, xingqi: null };
  next.observations.targets = next.observations.targets || [];
  next.run_defaults = next.run_defaults || {};
  for (const inst of next.network.instances) {
    if (!inst || typeof inst !== "object" || typeof inst.id !== "string" || !inst.id) {
      throw new Error("network.instances 中存在缺少 id 的实例");
    }
    inst.params = inst.params || {};
    if (inst.kind === "component") {
      if (typeof inst.definition_id !== "string" || !Number.isInteger(inst.definition_version)) {
        throw new Error(`组合实例 ${inst.id} 缺少定义版本`);
      }
      inst.model = inst.model || "per_device";
    } else {
      inst.version = inst.version ?? 1;
      inst.basis = inst.basis ?? DEFAULT_BASIS;
    }
  }
  for (const definition of next.definitions) {
    if (!definition || typeof definition.definition_id !== "string"
        || !Number.isInteger(definition.version)
        || !Array.isArray(definition.instances)
        || !Array.isArray(definition.connections)) {
      throw new Error("组合定义缺少必要字段");
    }
    definition.ports = Array.isArray(definition.ports) ? definition.ports : [];
    definition.parameters = Array.isArray(definition.parameters) ? definition.parameters : [];
    definition.models = Array.isArray(definition.models) ? definition.models : ["per_device"];
    definition.parameter_evidence = definition.parameter_evidence || {};
    definition.calibration = Array.isArray(definition.calibration) ? definition.calibration : [];
  }
  void options;
  return next;
}

export function findDefinition(project, definitionId, version) {
  return (project.definitions || []).find((def) => def.definition_id === definitionId
    && def.version === version) || null;
}

function leafPortSpec(devices, kind, portName) {
  const dev = deviceMap(devices)[kind];
  const port = (dev?.ports || []).find((p) => p.name === portName);
  if (!port) return null;
  return {
    name: port.name,
    direction: port.direction,
    signal: port.signal,
    basis: port.signal === "optical" ? DEFAULT_BASIS : null,
    unit: "raw",
    capacity: 1,
  };
}

function instancePorts(project, inst, devices) {
  if (!inst) return [];
  if (inst.kind !== "component") {
    const dev = deviceMap(devices)[inst.kind];
    return (dev?.ports || []).map((p) => ({
      ...p,
      basis: p.signal === "optical" ? (inst.basis || DEFAULT_BASIS) : null,
      unit: "raw",
    }));
  }
  const def = findDefinition(project, inst.definition_id, inst.definition_version);
  return (def?.ports || []).map((p) => ({ ...clone(p) }));
}

function portSpecFor(project, inst, portName, devices) {
  return instancePorts(project, inst, devices).find((p) => p.name === portName) || null;
}

function rewriteReadoutParams(instance, mapRef) {
  const out = clone(instance);
  const visit = (value) => {
    if (Array.isArray(value)) return value.map(visit);
    if (!value || typeof value !== "object") return value;
    if (Object.keys(value).length === 1 && value.$readout && typeof value.$readout === "object") {
      const next = mapRef(value.$readout);
      if (next === null) return value;
      return { $readout: next };
    }
    const result = {};
    for (const [key, child] of Object.entries(value)) result[key] = visit(child);
    return result;
  };
  out.params = visit(out.params || {});
  return out;
}

function readoutRefs(instance) {
  const refs = [];
  const visit = (value) => {
    if (Array.isArray(value)) {
      value.forEach(visit);
      return;
    }
    if (!value || typeof value !== "object") return;
    if (Object.keys(value).length === 1 && value.$readout && typeof value.$readout === "object") {
      refs.push(value.$readout);
      return;
    }
    Object.values(value).forEach(visit);
  };
  visit(instance.params || {});
  return refs;
}

function collectPhysicalIds(value, out = new Set()) {
  if (typeof value === "string") {
    out.add(value);
  } else if (Array.isArray(value)) {
    value.forEach((item) => collectPhysicalIds(item, out));
  } else if (value && typeof value === "object") {
    Object.values(value).forEach((item) => collectPhysicalIds(item, out));
  }
  return out;
}

function allTakenPhysicalIds(project) {
  const taken = new Set();
  for (const inst of project.network.instances) {
    if (inst.kind !== "component") taken.add(inst.id);
    if (inst.physical_map) collectPhysicalIds(inst.physical_map, taken);
  }
  return taken;
}

function fillPhysicalMapForDefinition(project, def, prefix, taken, depth = 0) {
  if (!def || depth > 16) return {};
  const out = {};
  for (const child of def.instances || []) {
    if (child.kind === "component") {
      const childDef = findDefinition(project, child.definition_id, child.definition_version);
      out[child.id] = fillPhysicalMapForDefinition(
        project, childDef, `${prefix}_${sanitizeId(child.id)}`, taken, depth + 1,
      );
    } else {
      const base = `${prefix}_${sanitizeId(child.id)}`;
      out[child.id] = uniqueName(base, taken);
    }
  }
  return out;
}

function normalizedPhysicalMapForInstance(project, inst, taken) {
  if (!inst || inst.kind !== "component") return {};
  const existing = clone(inst.physical_map || {});
  const def = findDefinition(project, inst.definition_id, inst.definition_version);
  if (!def) return existing;
  const filled = fillPhysicalMapForDefinition(project, def, sanitizeId(inst.id), taken);
  const merge = (base, extra) => {
    const out = clone(base);
    for (const [key, value] of Object.entries(extra)) {
      if (out[key] === undefined) out[key] = value;
      else if (out[key] && typeof out[key] === "object" && typeof value === "object") {
        out[key] = merge(out[key], value);
      }
    }
    return out;
  };
  return merge(filled, existing);
}

function normalizeConnectionsForWrap(conn) {
  return {
    id: String(conn.id),
    source: [String(conn.source[0]), String(conn.source[1])],
    target: [String(conn.target[0]), String(conn.target[1])],
  };
}

function endpointKey(endpoint) {
  return `${endpoint[0]}.${endpoint[1]}`;
}

function portObject(name, direction, spec, endpoint) {
  return {
    name,
    direction,
    signal: spec?.signal || "optical",
    basis: spec?.signal === "classical" ? null : (spec?.basis || DEFAULT_BASIS),
    unit: spec?.unit || "raw",
    endpoint: [String(endpoint[0]), String(endpoint[1])],
    capacity: 1,
    time_reference: { clock: "network", offset_slots: 0 },
  };
}

function conversionApply(conversion, value) {
  const kind = conversion?.kind || "identity";
  if (kind === "identity") return value;
  const num = Number(value);
  if (kind === "db_to_transmissivity") return 10 ** (-num / 10);
  if (kind === "deg_to_rad") return (num * Math.PI) / 180;
  if (kind === "rad_to_deg") return (num * 180) / Math.PI;
  return value;
}

function resolveComponentParams(definition, params) {
  const overrides = new Map();
  for (const binding of definition.parameters || []) {
    const value = params && binding.name in params
      ? params[binding.name]
      : binding.default;
    if (value === undefined) continue;
    const converted = conversionApply(binding.conversion, value);
    const path = binding.target.path || [];
    const field = binding.target.field;
    const key = `${path.join(".")}:${field}`;
    overrides.set(key, converted);
  }
  return overrides;
}

function applyParamOverrides(definition, params) {
  const overrides = resolveComponentParams(definition, params);
  const result = new Map();
  for (const item of definition.instances || []) {
    const copy = clone(item);
    if (copy.kind !== "component") {
      for (const [key, value] of overrides.entries()) {
        const [pathText, field] = key.split(":");
        if (pathText === copy.id && Object.prototype.hasOwnProperty.call(copy.params || {}, field)) {
          copy.params[field] = value;
        } else if (pathText === copy.id) {
          copy.params[field] = value;
        } else if (pathText.includes(".")) {
          const [first, ...rest] = pathText.split(".");
          if (first === copy.id && rest.length === 1 && copy.params
              && Object.prototype.hasOwnProperty.call(copy.params, rest[0])) {
            // Binding targets a nested leaf field; cannot be pushed into a
            // child component's own definition without a child parameter.
          }
        }
      }
    } else {
      copy.params = copy.params || {};
      for (const [key, value] of overrides.entries()) {
        const [pathText, field] = key.split(":");
        if (pathText === copy.id) {
          copy.params[field] = value;
        }
      }
    }
    result.set(copy.id, copy);
  }
  return result;
}

function layoutForNewNodes(project, ids, parentNode, parentId) {
  const nodes = {};
  ids.forEach((id, index) => {
    const old = project.layout.nodes?.[id];
    const baseX = parentNode ? parentNode.x : 120;
    const baseY = parentNode ? parentNode.y : 100;
    nodes[id] = {
      name: old?.name || id,
      x: Number.isFinite(old?.x) ? old.x : baseX + (index % 3) * 180,
      y: Number.isFinite(old?.y) ? old.y : baseY + Math.floor(index / 3) * 110,
    };
  });
  void parentId;
  return nodes;
}

// ---------------------------------------------------------------------------
// Wrap / unwrap
// ---------------------------------------------------------------------------

export function wrapSelection(projectOrDesign, ids, options = {}) {
  const project = upgradeToProject(projectOrDesign);
  const devices = options.devices || options.catalog || {};
  const diagnostics = [];
  const selected = [...new Set(ids || [])].filter((id) =>
    project.network.instances.some((inst) => inst.id === id));
  if (!selected.length) {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag("empty_selection", "请先选择要封装的器件", { path: "selection" })],
    };
  }
  const selectedSet = new Set(selected);
  const instanceMap = new Map(project.network.instances.map((inst) => [inst.id, inst]));

  // Reject internal control dependencies that point outside the selection.
  for (const id of selected) {
    const inst = instanceMap.get(id);
    for (const ref of readoutRefs(inst)) {
      if (ref.instance && !selectedSet.has(ref.instance)) {
        diagnostics.push(diag(
          "external_readout_dependency",
          `实例 ${id} 的读数引用 ${ref.instance} 位于所选子图之外，封装后无法保持控制绑定`,
          { instance: id, port: ref.port, path: "parameters" },
        ));
      }
    }
  }
  if (diagnostics.length) {
    return { ok: false, project: projectOrDesign, diagnostics };
  }

  const definitionId = uniqueName(
    String(options.definitionId || `${selected[0]}_pkg`),
    new Set((project.definitions || []).map((def) => def.definition_id)),
  );
  const takenInstances = new Set(project.network.instances.map((inst) => inst.id));
  const componentId = uniqueName(String(options.instanceId || `${selected[0]}_pkg`), takenInstances);
  const takenPhysical = allTakenPhysicalIds(project);

  const takenPorts = new Set();
  const inPorts = [];
  const outPorts = [];
  const portByInternalEndpoint = new Map();
  const portByExternalRef = new Map();

  const definitionInstances = [];
  const physicalMap = {};
  for (const id of selected) {
    const inst = instanceMap.get(id);
    if (inst.kind === "component") {
      const child = {
        id: inst.id,
        kind: "component",
        definition_id: inst.definition_id,
        definition_version: inst.definition_version,
        basis: inst.basis || DEFAULT_BASIS,
        params: clone(inst.params || {}),
        model: inst.model || "per_device",
      };
      definitionInstances.push(child);
      physicalMap[inst.id] = normalizedPhysicalMapForInstance(project, inst, takenPhysical);
    } else {
      definitionInstances.push({
        id: inst.id,
        kind: inst.kind,
        version: inst.version ?? 1,
        basis: inst.basis || DEFAULT_BASIS,
        params: clone(inst.params || {}),
      });
      physicalMap[inst.id] = inst.id;
    }
  }

  const internalConnections = [];
  const externalConnections = [];
  for (const rawConn of project.network.connections || []) {
    const conn = normalizeConnectionsForWrap(rawConn);
    const srcSelected = selectedSet.has(conn.source[0]);
    const dstSelected = selectedSet.has(conn.target[0]);
    if (srcSelected && dstSelected) {
      internalConnections.push(conn);
      continue;
    }
    if (srcSelected && !dstSelected) {
      const inst = instanceMap.get(conn.source[0]);
      const spec = portSpecFor(project, inst, conn.source[1], devices);
      const key = endpointKey(conn.source);
      let port = portByInternalEndpoint.get(key);
      if (!port) {
        port = portObject(`out${outPorts.length}`, "out", spec, conn.source);
        outPorts.push(port);
        if (takenPorts.has(port.name)) {
          diagnostics.push(diag("duplicate_port", `端口名 ${port.name} 冲突`, { path: "ports" }));
          break;
        }
        takenPorts.add(port.name);
        portByInternalEndpoint.set(key, port);
      }
      externalConnections.push({
        ...conn,
        source: [componentId, port.name],
      });
      continue;
    }
    if (!srcSelected && dstSelected) {
      const inst = instanceMap.get(conn.target[0]);
      const spec = portSpecFor(project, inst, conn.target[1], devices);
      const key = endpointKey(conn.target);
      let port = portByInternalEndpoint.get(key);
      if (!port) {
        port = portObject(`in${inPorts.length}`, "in", spec, conn.target);
        inPorts.push(port);
        if (takenPorts.has(port.name)) {
          diagnostics.push(diag("duplicate_port", `端口名 ${port.name} 冲突`, { path: "ports" }));
          break;
        }
        takenPorts.add(port.name);
        portByInternalEndpoint.set(key, port);
      }
      externalConnections.push({
        ...conn,
        target: [componentId, port.name],
      });
      continue;
    }
    externalConnections.push({ ...conn });
  }
  if (diagnostics.length) {
    return { ok: false, project: projectOrDesign, diagnostics };
  }

  const ensureClassicalOut = (selectedId, sourcePort, preferred) => {
    const inst = instanceMap.get(selectedId);
    const ports = instancePorts(project, inst, devices);
    let portName = sourcePort;
    let spec = null;
    if (portName) {
      spec = ports.find((p) => p.name === portName && p.signal === "classical" && p.direction === "out");
    }
    if (!spec) {
      const candidates = ports.filter((p) => p.signal === "classical" && p.direction === "out");
      if (candidates.length === 1) {
        spec = candidates[0];
        portName = spec.name;
      } else if (candidates.length > 1 && preferred) {
        spec = candidates.find((p) => p.name === preferred) || null;
      }
    }
    if (!spec) {
      diagnostics.push(diag(
        "ambiguous_classical_port",
        `实例 ${selectedId} 没有可唯一确定的经典输出端口`,
        { instance: selectedId, port: sourcePort || null, path: "observations" },
      ));
      return null;
    }
    const key = endpointKey([selectedId, portName]);
    let port = portByInternalEndpoint.get(key);
    if (!port) {
      port = portObject(`out${outPorts.length}`, "out", spec, [selectedId, portName]);
      outPorts.push(port);
      takenPorts.add(port.name);
      portByInternalEndpoint.set(key, port);
    }
    portByExternalRef.set(`${selectedId}:${portName}`, port.name);
    return port.name;
  };

  // Expose classical outputs for wrapped detectors and for external references.
  for (const id of selected) {
    const inst = instanceMap.get(id);
    const hasClassicalOut = instancePorts(project, inst, devices)
      .some((p) => p.signal === "classical" && p.direction === "out");
    if (hasClassicalOut) {
      for (const spec of instancePorts(project, inst, devices)
        .filter((p) => p.signal === "classical" && p.direction === "out")) {
        ensureClassicalOut(id, spec.name, spec.name);
      }
    }
  }

  const mapExternalReadout = (ref) => {
    if (!selectedSet.has(ref.instance)) return null;
    const portName = ensureClassicalOut(ref.instance, ref.port, "out");
    if (!portName) return null;
    return { ...ref, instance: componentId, port: portName };
  };
  let failed = false;
  const rewrittenInstances = project.network.instances.map((inst) => {
    if (selectedSet.has(inst.id)) return inst;
    const copy = rewriteReadoutParams(inst, mapExternalReadout);
    return copy;
  });
  if (failed || diagnostics.length) {
    return { ok: false, project: projectOrDesign, diagnostics };
  }
  // Map observations and xingqi roles.
  const observations = clone(project.observations || { targets: [], start_slot: null, xingqi: null });
  for (const target of observations.targets || []) {
    for (const term of target.terms || []) {
      if (!selectedSet.has(term.instance)) continue;
      const requested = term.port || "out";
      const portName = ensureClassicalOut(term.instance, requested, requested);
      if (!portName) {
        failed = true;
        break;
      }
      term.instance = componentId;
      term.port = portName;
    }
    if (failed) break;
  }
  if (!failed && observations.xingqi && observations.xingqi.roles) {
    const roleEntries = Object.entries(observations.xingqi.roles);
    for (const [role, value] of roleEntries) {
      if (!value || !selectedSet.has(value)) continue;
      const inst = instanceMap.get(value);
      const classicalOuts = instancePorts(project, inst, devices)
        .filter((p) => p.signal === "classical" && p.direction === "out");
      if (!classicalOuts.length) {
        diagnostics.push(diag(
          "xingqi_binding",
          `星启角色 ${role} 绑定的实例 ${value} 没有经典输出`,
          { instance: value, path: `observations.xingqi.roles.${role}` },
        ));
        failed = true;
        break;
      }
      const portName = ensureClassicalOut(value, classicalOuts[0].name, classicalOuts[0].name);
      if (!portName) {
        failed = true;
        break;
      }
      // Role points to the component instance; this is unambiguous only when
      // the wrapped component exposes exactly one classical output.
      observations.xingqi.roles[role] = componentId;
    }
  }
  if (failed || diagnostics.length) {
    return { ok: false, project: projectOrDesign, diagnostics };
  }
  const classicalOutPorts = outPorts.filter((port) => port.signal === "classical");
  if (observations.xingqi && observations.xingqi.roles
      && Object.values(observations.xingqi.roles).includes(componentId)
      && classicalOutPorts.length > 1) {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag(
        "ambiguous_xingqi_role",
        "封装后组件有多个经典输出，星启角色无法仅用实例 ID 唯一绑定",
        { path: "observations.xingqi" },
      )],
    };
  }

  const definition = {
    definition_id: definitionId,
    version: 1,
    instances: definitionInstances,
    connections: internalConnections,
    ports: [...inPorts, ...outPorts],
    parameters: [],
    models: ["per_device", "mzi_equivalent"],
    parameter_evidence: {},
    calibration: [],
  };
  const componentInstance = {
    id: componentId,
    kind: "component",
    definition_id: definitionId,
    definition_version: 1,
    basis: instanceMap.get(selected[0]).basis || DEFAULT_BASIS,
    params: {},
    model: "per_device",
    physical_map: physicalMap,
  };
  const next = clone(project);
  next.schema = "optical_network_v2";
  next.definitions = [...(next.definitions || []), definition];
  const firstIndex = next.network.instances.findIndex((inst) => selectedSet.has(inst.id));
  const untouched = rewrittenInstances.map((inst) => {
    if (selectedSet.has(inst.id)) return null;
    // Keep rewritten external control references.
    const original = instanceMap.get(inst.id);
    return deepEqual(inst, original) ? clone(original) : inst;
  }).filter((inst) => inst !== null);
  // Rebuild root instance ordering: replace first selected position.
  const before = next.network.instances.slice(0, firstIndex).filter((inst) => !selectedSet.has(inst.id));
  const after = next.network.instances.slice(firstIndex).filter((inst) => !selectedSet.has(inst.id));
  const beforeRewritten = before.map((inst) => rewrittenInstances.find((item) => item.id === inst.id));
  const afterRewritten = after.map((inst) => rewrittenInstances.find((item) => item.id === inst.id));
  next.network.instances = [...beforeRewritten, componentInstance, ...afterRewritten];
  next.network.connections = externalConnections;
  next.observations = observations;
  next.definitions = next.definitions.map((def) => {
    if (def.definition_id === definitionId && def.version === 1) return clone(definition);
    return def;
  });

  const layoutNodes = clone(next.layout.nodes || {});
  const selectedNodes = selected.map((id) => layoutNodes[id] || { x: 120, y: 100 });
  const cx = selectedNodes.reduce((sum, node) => sum + (Number.isFinite(node.x) ? node.x : 0), 0)
    / Math.max(1, selectedNodes.length);
  const cy = selectedNodes.reduce((sum, node) => sum + (Number.isFinite(node.y) ? node.y : 0), 0)
    / Math.max(1, selectedNodes.length);
  for (const id of selected) delete layoutNodes[id];
  layoutNodes[componentId] = {
    name: String(options.name || definitionId),
    x: cx,
    y: cy,
  };
  next.layout.nodes = layoutNodes;
  const rootConnectionIds = new Set(externalConnections.map((conn) => conn.id));
  const wires = {};
  for (const [key, value] of Object.entries(next.layout.wires || {})) {
    if (rootConnectionIds.has(key)) wires[key] = value;
  }
  next.layout.wires = wires;
  void untouched;
  return {
    ok: true,
    project: next,
    instanceId: componentId,
    definitionId,
    definitionVersion: 1,
    ports: [...inPorts, ...outPorts],
    physicalMap,
    diagnostics: [],
  };
}

function definitionEndpoint(def, portName) {
  const port = (def.ports || []).find((p) => p.name === portName);
  if (!port) return null;
  return { endpoint: [String(port.endpoint[0]), String(port.endpoint[1])], port };
}

function resolveDefinitionPortRef(def, requestedPort, signal, direction = "out") {
  const ports = (def.ports || []).filter((p) => !signal || p.signal === signal);
  if (requestedPort) {
    const exact = ports.find((p) => p.name === requestedPort);
    if (exact) return exact;
  }
  const candidates = ports.filter((p) => p.direction === direction);
  if (candidates.length === 1) return candidates[0];
  return null;
}

export function unwrapComponent(projectOrDesign, instanceId, options = {}) {
  const project = upgradeToProject(projectOrDesign);
  const diagnostics = [];
  const devices = options.devices || options.catalog || {};
  const component = project.network.instances.find((inst) => inst.id === instanceId);
  if (!component || component.kind !== "component") {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag("unknown_component", `实例 ${instanceId} 不是组合器件`, {
        instance: instanceId, path: "network.instances",
      })],
    };
  }
  const def = findDefinition(project, component.definition_id, component.definition_version);
  if (!def) {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag("unknown_definition", "缺少该组合实例引用的定义版本", {
        instance: instanceId, path: "definitions",
      })],
    };
  }
  const takenInstances = new Set(
    project.network.instances.filter((inst) => inst.id !== instanceId).map((inst) => inst.id),
  );
  const resolved = applyParamOverrides(def, component.params || {});
  const idMap = new Map();
  const materialized = [];
  const physicalMap = clone(component.physical_map || {});
  for (const item of def.instances || []) {
    const copy = clone(resolved.get(item.id) || item);
    let newId;
    if (copy.kind === "component") {
      newId = uniqueName(`${instanceId}_${sanitizeId(copy.id)}`, takenInstances);
      copy.id = newId;
      copy.physical_map = clone(physicalMap[item.id] || copy.physical_map || {});
      copy.basis = copy.basis || DEFAULT_BASIS;
      copy.params = copy.params || {};
      copy.model = copy.model || "per_device";
    } else {
      const mapped = physicalMap[item.id];
      const preferred = typeof mapped === "string" && mapped ? mapped : `${instanceId}_${sanitizeId(copy.id)}`;
      if (takenInstances.has(preferred)) {
        return {
          ok: false,
          project: projectOrDesign,
          diagnostics: [diag("duplicate_physical_id", `展开后物理身份 ${preferred} 与现有实例冲突`, {
            instance: item.id, path: "network.instances",
          })],
        };
      }
      takenInstances.add(preferred);
      newId = preferred;
      copy.id = newId;
      copy.basis = copy.basis || DEFAULT_BASIS;
      copy.params = copy.params || {};
      copy.version = copy.version ?? 1;
    }
    idMap.set(item.id, newId);
    materialized.push(copy);
  }
  // Rewrite readout refs inside materialized instances.
  const remappedMaterialized = materialized.map((inst) => rewriteReadoutParams(inst, (ref) => {
    if (!idMap.has(ref.instance)) return null;
    const port = ref.port;
    return { ...ref, instance: idMap.get(ref.instance), port };
  }));

  const mapEndpointForBoundary = (endpoint, signal, direction) => {
    const defPort = resolveDefinitionPortRef(def, endpoint[1], signal, direction);
    if (!defPort) return null;
    const internal = defPort.endpoint;
    const mappedId = idMap.get(internal[0]);
    if (!mappedId) return null;
    return [mappedId, internal[1]];
  };

  const connections = [];
  const connectionIds = new Set();
  for (const conn of project.network.connections || []) {
    const copy = normalizeConnectionsForWrap(conn);
    if (copy.source[0] === instanceId || copy.target[0] === instanceId) {
      if (copy.source[0] === instanceId) {
        const rewired = mapEndpointForBoundary(copy.source, "optical", "out");
        if (!rewired) {
          diagnostics.push(diag(
            "unknown_port_endpoint",
            `组件 ${instanceId} 没有可用于展开的光学输出端口 ${copy.source[1]}`,
            { instance: instanceId, port: copy.source[1], connection_id: copy.id },
          ));
          continue;
        }
        copy.source = rewired;
      }
      if (copy.target[0] === instanceId) {
        const rewired = mapEndpointForBoundary(copy.target, "optical", "in");
        if (!rewired) {
          diagnostics.push(diag(
            "unknown_port_endpoint",
            `组件 ${instanceId} 没有可用于展开的光学输入端口 ${copy.target[1]}`,
            { instance: instanceId, port: copy.target[1], connection_id: copy.id },
          ));
          continue;
        }
        copy.target = rewired;
      }
    }
    if (connectionIds.has(copy.id)) {
      copy.id = uniqueName(copy.id, connectionIds);
    } else {
      connectionIds.add(copy.id);
    }
    connections.push(copy);
  }
  const internalConnections = [];
  for (const conn of def.connections || []) {
    const copy = normalizeConnectionsForWrap(conn);
    const src = idMap.get(copy.source[0]);
    const dst = idMap.get(copy.target[0]);
    if (!src || !dst) {
      diagnostics.push(diag("broken_internal_connection", `定义内连线 ${copy.id} 端点缺失`, {
        connection_id: copy.id, path: "definitions",
      }));
      continue;
    }
    copy.source = [src, copy.source[1]];
    copy.target = [dst, copy.target[1]];
    if (connectionIds.has(copy.id)) copy.id = uniqueName(copy.id, connectionIds);
    else connectionIds.add(copy.id);
    internalConnections.push(copy);
  }
  if (diagnostics.length) {
    return { ok: false, project: projectOrDesign, diagnostics };
  }

  const resolveExternalEndpoint = (instId, portName, signal, direction) => {
    if (instId !== instanceId) return { id: instId, port: portName };
    const defPort = resolveDefinitionPortRef(def, portName, signal, direction);
    if (!defPort) return null;
    const internal = defPort.endpoint;
    const mapped = idMap.get(internal[0]);
    if (!mapped) return null;
    return { id: mapped, port: internal[1] };
  };

  const next = clone(project);
  next.network.instances = [
    ...next.network.instances
      .filter((inst) => inst.id !== instanceId)
      .map((inst) => rewriteReadoutParams(inst, (ref) => {
        if (ref.instance !== instanceId) return null;
        const resolvedEndpoint = resolveExternalEndpoint(
          ref.instance, ref.port, "classical", "out",
        );
        if (!resolvedEndpoint) return null;
        return { ...ref, instance: resolvedEndpoint.id, port: resolvedEndpoint.port };
      })),
    ...remappedMaterialized.map((inst) => rewriteReadoutParams(inst, (ref) => {
      if (!idMap.has(ref.instance)) return null;
      return { ...ref, instance: idMap.get(ref.instance), port: ref.port };
    })),
  ];
  next.network.connections = [...connections, ...internalConnections];
  const observations = clone(next.observations || { targets: [], start_slot: null, xingqi: null });
  for (const target of observations.targets || []) {
    for (const term of target.terms || []) {
      if (term.instance !== instanceId) continue;
      const resolved = resolveExternalEndpoint(
        term.instance, term.port || "out", "classical", "out",
      );
      if (!resolved) {
        diagnostics.push(diag(
          "unknown_port_endpoint",
          `观测项引用的组件端口 ${term.port || "out"} 无法展开`,
          { instance: instanceId, port: term.port || null, path: "observations" },
        ));
        continue;
      }
      term.instance = resolved.id;
      term.port = resolved.port;
    }
  }
  if (observations.xingqi && observations.xingqi.roles) {
    for (const [role, value] of Object.entries(observations.xingqi.roles)) {
      if (!value || value !== instanceId) continue;
      const defPort = resolveDefinitionPortRef(def, null, "classical", "out");
      if (!defPort) {
        diagnostics.push(diag(
          "xingqi_binding",
          `展开组件 ${instanceId} 时无法确定唯一的经典输出`,
          { instance: instanceId, path: `observations.xingqi.roles.${role}` },
        ));
        continue;
      }
      const mapped = idMap.get(defPort.endpoint[0]);
      if (!mapped) {
        diagnostics.push(diag("xingqi_binding", "展开后的经典输出实例缺失", {
          instance: instanceId, path: `observations.xingqi.roles.${role}`,
        }));
        continue;
      }
      observations.xingqi.roles[role] = mapped;
    }
  }
  if (diagnostics.length) {
    return { ok: false, project: projectOrDesign, diagnostics };
  }
  next.observations = observations;
  const layoutNodes = clone(next.layout.nodes || {});
  const parentNode = layoutNodes[instanceId] || { x: 120, y: 100 };
  delete layoutNodes[instanceId];
  const newNodes = layoutForNewNodes(project, materialized.map((inst) => inst.id), parentNode, instanceId);
  Object.assign(layoutNodes, newNodes);
  next.layout.nodes = layoutNodes;
  return {
    ok: true,
    project: next,
    instanceIds: materialized.map((inst) => inst.id),
    idMap: Object.fromEntries(idMap.entries()),
    diagnostics: [],
    definitionId: def.definition_id,
    definitionVersion: def.version,
  };
}

// ---------------------------------------------------------------------------
// Clone with independent physical identities, controls and roles
// ---------------------------------------------------------------------------

export function cloneSelection(projectOrDesign, ids, options = {}) {
  const project = upgradeToProject(projectOrDesign);
  const diagnostics = [];
  const selected = [...new Set(ids || [])].filter((id) =>
    project.network.instances.some((inst) => inst.id === id));
  if (!selected.length) {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag("empty_selection", "请先选择要复制的实例", { path: "selection" })],
    };
  }
  const takenInstances = new Set(project.network.instances.map((inst) => inst.id));
  const idMap = new Map();
  for (const oldId of selected) {
    const base = String(options.makeId ? options.makeId(oldId) : `${oldId}_copy`);
    const newId = uniqueName(base, takenInstances);
    idMap.set(oldId, newId);
  }
  const takenPhysical = allTakenPhysicalIds(project);
  const newInstances = [];
  for (const inst of project.network.instances) {
    if (!idMap.has(inst.id)) continue;
    const newId = idMap.get(inst.id);
    const copy = rewriteReadoutParams(inst, (ref) => {
      if (!idMap.has(ref.instance)) return null;
      return { ...ref, instance: idMap.get(ref.instance) };
    });
    copy.id = newId;
    if (copy.kind === "component") {
      const def = findDefinition(project, copy.definition_id, copy.definition_version);
      const baseMap = normalizedPhysicalMapForInstance(project, inst, new Set());
      const remap = (value, pathKey) => {
        if (typeof value === "string") {
          return uniqueName(`${newId}_${sanitizeId(pathKey || value)}`, takenPhysical);
        }
        const out = {};
        for (const [key, child] of Object.entries(value || {})) {
          out[key] = remap(child, key);
        }
        return out;
      };
      copy.physical_map = remap(baseMap, "");
      void def;
    }
    newInstances.push(copy);
  }
  const newConnections = [];
  const takenConnections = new Set(project.network.connections.map((conn) => conn.id));
  for (const conn of project.network.connections || []) {
    if (!idMap.has(conn.source[0]) || !idMap.has(conn.target[0])) continue;
    const copy = {
      id: uniqueName(`${conn.id}_copy`, takenConnections),
      source: [idMap.get(conn.source[0]), conn.source[1]],
      target: [idMap.get(conn.target[0]), conn.target[1]],
    };
    newConnections.push(copy);
  }
  const next = clone(project);
  next.network.instances = [...next.network.instances, ...newInstances];
  next.network.connections = [...next.network.connections, ...newConnections];
  for (const oldId of selected) {
    const node = next.layout.nodes?.[oldId] || { name: oldId, x: 0, y: 0 };
    const newId = idMap.get(oldId);
    next.layout.nodes[newId] = {
      name: `${node.name || oldId} 副本`,
      x: (Number.isFinite(node.x) ? node.x : 0) + 40,
      y: (Number.isFinite(node.y) ? node.y : 0) + 40,
    };
  }
  // Remap observation terms/xingqi roles only when the whole referenced object
  // is cloned; controls inside the clone already point to cloned instances.
  if (options.remapObservations !== false) {
    for (const target of next.observations.targets || []) {
      for (const term of target.terms || []) {
        if (idMap.has(term.instance)) {
          const oldId = term.instance;
          term.instance = idMap.get(oldId);
        }
      }
    }
    if (next.observations.xingqi && next.observations.xingqi.roles) {
      for (const [role, value] of Object.entries(next.observations.xingqi.roles)) {
        if (value && idMap.has(value)) {
          next.observations.xingqi.roles[role] = idMap.get(value);
        }
      }
    }
  }
  return {
    ok: true,
    project: next,
    idMap: Object.fromEntries(idMap.entries()),
    instanceIds: [...idMap.values()],
    diagnostics,
  };
}

// ---------------------------------------------------------------------------
// Local definition edit, publish and explicit upgrade
// ---------------------------------------------------------------------------

export function deriveLocalDefinitionVersion(projectOrDesign, instanceId, mutate, options = {}) {
  const project = upgradeToProject(projectOrDesign);
  const component = project.network.instances.find((inst) => inst.id === instanceId);
  if (!component || component.kind !== "component") {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag("unknown_component", `实例 ${instanceId} 不是组合器件`, {
        instance: instanceId, path: "network.instances",
      })],
    };
  }
  const baseDef = findDefinition(project, component.definition_id, component.definition_version);
  if (!baseDef) {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag("unknown_definition", "缺少组合实例引用的定义版本", {
        instance: instanceId, path: "definitions",
      })],
    };
  }
  const next = clone(project);
  const maxVersion = (next.definitions || [])
    .filter((def) => def.definition_id === baseDef.definition_id)
    .reduce((max, def) => Math.max(max, def.version), 0);
  const newVersion = maxVersion + 1;
  const newDef = clone(baseDef);
  newDef.version = newVersion;
  delete newDef.content_hash;
  if (typeof mutate === "function") {
    mutate(newDef);
    delete newDef.content_hash;
  }
  next.definitions.push(newDef);
  const target = next.network.instances.find((inst) => inst.id === instanceId);
  target.definition_version = newVersion;
  return {
    ok: true,
    project: next,
    definitionId: baseDef.definition_id,
    version: newVersion,
    diagnostics: [],
  };
}

// Read-only scope entry: viewing a component's interior must not bump its
// definition version, change the project or dirty the document.
export function scopeDefinitionView(projectOrDesign, instanceId) {
  const project = upgradeToProject(projectOrDesign);
  const component = project.network.instances.find((inst) => inst.id === instanceId);
  if (!component || component.kind !== "component") {
    return {
      ok: false,
      diagnostics: [diag("unknown_component", `实例 ${instanceId} 不是组合器件`, {
        instance: instanceId, path: "network.instances",
      })],
    };
  }
  const def = findDefinition(project, component.definition_id, component.definition_version);
  if (!def) {
    return {
      ok: false,
      diagnostics: [diag("unknown_definition", "缺少组合实例引用的定义版本", {
        instance: instanceId, path: "definitions",
      })],
    };
  }
  return {
    ok: true,
    definitionId: def.definition_id,
    version: def.version,
    definition: clone(def),
    diagnostics: [],
  };
}

// Apply an edited in-scope view to the root project.  The first edit that
// changes the definition body derives one local definition version for this
// instance; later edits in the same scope session update that version.  Edits
// limited to observations/run_defaults update the root without a new version,
// and layout-only changes leave the root untouched.
export function applyScopedEdit(projectOrDesign, scope, nextView) {
  const project = upgradeToProject(projectOrDesign);
  const instanceId = scope && scope.rootInstanceId;
  const component = project.network.instances.find((inst) => inst.id === instanceId);
  if (!component || component.kind !== "component") {
    return {
      ok: false,
      project: projectOrDesign,
      scope,
      changed: false,
      definition_changed: false,
      diagnostics: [diag("unknown_component", `实例 ${instanceId} 不是组合器件`, {
        instance: instanceId, path: "network.instances",
      })],
    };
  }
  const def = findDefinition(project, scope.definitionId, scope.version);
  if (!def) {
    return {
      ok: false,
      project: projectOrDesign,
      scope,
      changed: false,
      definition_changed: false,
      diagnostics: [diag("unknown_definition", `缺少定义版本 ${scope.definitionId}@${scope.version}`, {
        instance: instanceId, path: "definitions",
      })],
    };
  }
  const nextInstances = clone(nextView?.network?.instances || []);
  const nextConnections = clone(nextView?.network?.connections || []);
  const defChanged = !deepEqual(def.instances || [], nextInstances)
    || !deepEqual(def.connections || [], nextConnections);
  const obsChanged = nextView?.observations !== undefined
    && !deepEqual(project.observations, nextView.observations);
  const defaultsChanged = nextView?.run_defaults !== undefined
    && !deepEqual(project.run_defaults, nextView.run_defaults);
  if (!defChanged && !obsChanged && !defaultsChanged) {
    return {
      ok: true,
      project,
      scope,
      changed: false,
      definition_changed: false,
      diagnostics: [],
    };
  }
  const mutateDefinition = (targetDef) => {
    targetDef.instances = clone(nextInstances);
    targetDef.connections = clone(nextConnections);
    const childIds = new Set(targetDef.instances.map((inst) => inst.id));
    targetDef.ports = (targetDef.ports || []).filter((port) => Array.isArray(port.endpoint)
      && childIds.has(port.endpoint[0]));
  };
  let nextProject;
  let nextScope = { ...scope };
  if (defChanged) {
    if (!scope.localized) {
      const derived = deriveLocalDefinitionVersion(project, instanceId, mutateDefinition);
      if (!derived.ok) {
        return {
          ok: false,
          project: projectOrDesign,
          scope,
          changed: false,
          definition_changed: false,
          diagnostics: derived.diagnostics,
        };
      }
      nextProject = derived.project;
      nextScope = { ...scope, version: derived.version, localized: true };
    } else {
      nextProject = clone(project);
      const targetDef = findDefinition(nextProject, scope.definitionId, scope.version);
      if (!targetDef) {
        return {
          ok: false,
          project: projectOrDesign,
          scope,
          changed: false,
          definition_changed: false,
          diagnostics: [diag("unknown_definition", `缺少定义版本 ${scope.definitionId}@${scope.version}`, {
            instance: instanceId, path: "definitions",
          })],
        };
      }
      mutateDefinition(targetDef);
      delete targetDef.content_hash;
    }
  } else {
    nextProject = clone(project);
  }
  if (obsChanged) nextProject.observations = clone(nextView.observations);
  if (defaultsChanged) nextProject.run_defaults = clone(nextView.run_defaults);
  return {
    ok: true,
    project: nextProject,
    scope: nextScope,
    changed: true,
    definition_changed: defChanged,
    diagnostics: [],
  };
}

export function checkUpgradeImpact(projectOrDesign, instanceId, targetVersion) {
  const project = upgradeToProject(projectOrDesign);
  const component = project.network.instances.find((inst) => inst.id === instanceId);
  const diagnostics = [];
  if (!component || component.kind !== "component") {
    return {
      ok: false,
      canUpgrade: false,
      diagnostics: [diag("unknown_component", `实例 ${instanceId} 不是组合器件`, {
        instance: instanceId, path: "network.instances",
      })],
      impacts: [],
    };
  }
  const current = findDefinition(project, component.definition_id, component.definition_version);
  const target = findDefinition(project, component.definition_id, targetVersion);
  if (!current || !target) {
    return {
      ok: false,
      canUpgrade: false,
      diagnostics: [diag("unknown_definition", `缺少定义版本 ${targetVersion}`, {
        instance: instanceId, path: "definitions",
      })],
      impacts: [],
    };
  }
  const impacts = [];
  const targetPorts = new Map((target.ports || []).map((port) => [port.name, port]));
  const currentPorts = new Map((current.ports || []).map((port) => [port.name, port]));
  for (const [name, oldPort] of currentPorts.entries()) {
    if (!targetPorts.has(name)) {
      const used = (project.network.connections || []).some((conn) =>
        (conn.source[0] === instanceId && conn.source[1] === name)
        || (conn.target[0] === instanceId && conn.target[1] === name));
      impacts.push({
        code: "removed_port",
        message: `目标版本移除了端口 ${name}`,
        instance: instanceId,
        port: name,
        blocking: used,
      });
    } else {
      const np = targetPorts.get(name);
      if (np.direction !== oldPort.direction || np.signal !== oldPort.signal
          || (np.signal === "optical" && np.basis !== oldPort.basis)) {
        impacts.push({
          code: "changed_port",
          message: `端口 ${name} 的方向或信号类型发生变化`,
          instance: instanceId,
          port: name,
          blocking: true,
        });
      }
    }
  }
  for (const [name] of targetPorts.entries()) {
    if (!currentPorts.has(name)) {
      impacts.push({
        code: "added_port",
        message: `目标版本新增端口 ${name}`,
        instance: instanceId,
        port: name,
        blocking: false,
      });
    }
  }
  const targetParams = new Map((target.parameters || []).map((p) => [p.name, p]));
  for (const [name, value] of Object.entries(component.params || {})) {
    if (!targetParams.has(name)) {
      impacts.push({
        code: "removed_parameter",
        message: `目标版本移除了参数 ${name}（当前值 ${JSON.stringify(value)}）`,
        instance: instanceId,
        path: `network.instances.${instanceId}.params.${name}`,
        blocking: true,
      });
    } else {
      const oldBinding = (current.parameters || []).find((p) => p.name === name);
      const nextBinding = targetParams.get(name);
      if (oldBinding && (oldBinding.unit !== nextBinding.unit || oldBinding.type !== nextBinding.type)) {
        impacts.push({
          code: "changed_parameter_binding",
          message: `参数 ${name} 的单位或类型已变化`,
          instance: instanceId,
          path: `network.instances.${instanceId}.params.${name}`,
          blocking: true,
        });
      }
    }
  }
  for (const [name, binding] of targetParams.entries()) {
    if (!(name in (component.params || {})) && binding.default === undefined) {
      impacts.push({
        code: "unbound_parameter",
        message: `目标版本新增未绑定参数 ${name}`,
        instance: instanceId,
        path: `network.instances.${instanceId}.params.${name}`,
        blocking: true,
      });
    }
  }
  for (const impact of impacts) {
    if (impact.blocking) {
      diagnostics.push(diag(impact.code, impact.message, {
        instance: instanceId, port: impact.port || null, path: impact.path || null,
      }));
    }
  }
  return {
    ok: diagnostics.length === 0,
    canUpgrade: diagnostics.length === 0,
    diagnostics,
    impacts,
  };
}

export function upgradeInstance(projectOrDesign, instanceId, targetVersion, options = {}) {
  const project = upgradeToProject(projectOrDesign);
  const check = checkUpgradeImpact(project, instanceId, targetVersion);
  if (!check.canUpgrade && !options.force) {
    return { ok: false, project: projectOrDesign, diagnostics: check.diagnostics, impacts: check.impacts };
  }
  const next = clone(project);
  const target = next.network.instances.find((inst) => inst.id === instanceId);
  const def = findDefinition(next, target.definition_id, targetVersion);
  if (!def) {
    return {
      ok: false,
      project: projectOrDesign,
      diagnostics: [diag("unknown_definition", "目标定义版本不存在", {
        instance: instanceId, path: "definitions",
      })],
      impacts: check.impacts,
    };
  }
  if (!(def.models || []).includes(target.model || "per_device")) {
    target.model = "per_device";
  }
  target.definition_version = targetVersion;
  return {
    ok: true,
    project: next,
    diagnostics: [],
    impacts: check.impacts,
  };
}

// ---------------------------------------------------------------------------
// History with selection snapshots
// ---------------------------------------------------------------------------

export function createProjectHistory(max = 50) {
  const stack = [];
  const redoStack = [];
  return {
    push(project, selection = []) {
      stack.push(clone({ project, selection: [...selection] }));
      if (stack.length > max) stack.shift();
      redoStack.length = 0;
    },
    undo(currentProject, currentSelection = []) {
      if (!stack.length) return null;
      redoStack.push(clone({ project: currentProject, selection: [...currentSelection] }));
      return stack.pop();
    },
    redo(currentProject, currentSelection = []) {
      if (!redoStack.length) return null;
      stack.push(clone({ project: currentProject, selection: [...currentSelection] }));
      return redoStack.pop();
    },
    clear() {
      stack.length = 0;
      redoStack.length = 0;
    },
    canUndo: () => stack.length > 0,
    canRedo: () => redoStack.length > 0,
  };
}

// ---------------------------------------------------------------------------
// Project editing helpers used by the component panel
// ---------------------------------------------------------------------------

export function updateInstanceModel(project, instanceId, model) {
  const next = clone(project);
  const inst = next.network.instances.find((item) => item.id === instanceId);
  if (!inst || inst.kind !== "component") return project;
  if (!model) {
    delete inst.model;
  } else {
    inst.model = String(model);
  }
  return next;
}

export function updateInstanceParam(project, instanceId, name, value) {
  const next = clone(project);
  const inst = next.network.instances.find((item) => item.id === instanceId);
  if (!inst) return project;
  if (value === undefined) {
    delete inst.params[name];
  } else {
    inst.params = { ...(inst.params || {}), [name]: clone(value) };
  }
  return next;
}

export function addDefinitionParameter(project, definitionId, version, binding) {
  const next = clone(project);
  const def = findDefinition(next, definitionId, version);
  if (!def) return { ok: false, project, diagnostics: [diag("unknown_definition", "定义版本不存在")] };
  if (!Array.isArray(def.parameters)) def.parameters = [];
  if (def.parameters.some((item) => item.name === binding.name)) {
    return {
      ok: false,
      project,
      diagnostics: [diag("duplicate_parameter", `参数 ${binding.name} 已存在`, { path: "parameters" })],
    };
  }
  def.parameters.push(clone(binding));
  delete def.content_hash;
  return { ok: true, project: next, diagnostics: [] };
}
