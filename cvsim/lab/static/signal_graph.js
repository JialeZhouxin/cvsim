/* P8 E1 — pure signal graph model, receiver-chain expansion, diagnostic
   endpoint location, display-unit helpers and public control timeline.
   No DOM, no fetch and no physics computation; the Lab API is the authority
   for validation, calibration and timeline values. */
"use strict";

export const SIGNAL_GRAPH_VERSION = "signal_graph_v1";
export const SIGNAL_CATALOG_VERSION = "signal_library_v1";
export const SIGNAL_KINDS = Object.freeze(["optical", "analog", "digital", "control"]);

const SIGNAL_SHORT = Object.freeze({
  optical: "光",
  analog: "模",
  digital: "数",
  control: "控",
  classical: "经",
});

function _port(name, direction, signal, unit, { fanout = null, metadata = {} } = {}) {
  let base = {};
  if (signal === "optical") {
    base = {
      wavelength_m: 1.55e-6,
      polarization: "matched",
      basis: "discrete_orthogonal",
      phase_reference: "optical_input",
    };
  } else if (signal === "analog") {
    base = { reference_plane: "chain" };
  } else if (signal === "digital") {
    base = {
      encoding: "synthetic_equal_width",
      sample_timing: { clock: "clock_v1", sample_rate_hz: 1e9 },
      available_lag_s: 0.0,
    };
  } else if (signal === "control") {
    base = { target: null, param: "theta", unit: "rad", hold: "slot_hold" };
  }
  return {
    name,
    direction,
    signal,
    unit,
    clock: "network",
    fanout: fanout || (signal === "digital" ? "readonly_fanout" : "single"),
    metadata: { ...base, ...metadata },
  };
}

function _sparam(type, def, { required = false, domain = null, label = "" } = {}) {
  return {
    type,
    default: def,
    required,
    domain: domain || { kind: "finite" },
    label: label || type,
  };
}

const FINITE = { kind: "finite" };
const POSITIVE = { kind: "positive" };
const NONNEG = { kind: "nonnegative" };

/** Frontend mirror of cvsim.tdm.catalog.signal_device_catalog for palette,
 *  port labels, default parameters and unit display. Backend stays strict. */
export const SIGNAL_DEVICE_CATALOG = Object.freeze({
  lo_source: {
    label: "共享本振源",
    version: 1,
    ports: [_port("out", "out", "optical", "optical_field", { metadata: { phase_reference: "shared_lo" } })],
    params: {
      power_w: _sparam("real", null, { domain: NONNEG, label: "源功率 W" }),
      phase: _sparam("real", null, { label: "源相位 rad" }),
      wavelength_m: _sparam("real", null, { domain: POSITIVE, label: "波长 m" }),
      frequency_hz: _sparam("real", null, { domain: POSITIVE, label: "频率 Hz" }),
      polarization: _sparam("string", null, { label: "偏振" }),
      reference_phase: _sparam("real", null, { label: "参考相位 rad" }),
      mode_identity: _sparam("string", null, { label: "时间模身份" }),
      state_kind: _sparam("string", null, {
        domain: { kind: "enum", values: ["power_only", "known_coherent"] },
        label: "量子态已知程度",
      }),
      entangled: _sparam("bool", null, { label: "是否已有外部纠缠" }),
      source_id: _sparam("string", null, { label: "源标识" }),
    },
  },
  mixer_beamsplitter: {
    label: "混频分束器",
    version: 1,
    ports: [
      _port("signal", "in", "optical", "optical_field"),
      _port("lo", "in", "optical", "optical_field", { metadata: { phase_reference: "optical_input" } }),
      _port("diff", "out", "optical", "optical_field"),
      _port("sum", "out", "optical", "optical_field"),
    ],
    params: {
      T: _sparam("real", 0.5, { domain: { kind: "range", min: 0.0, max: 1.0 }, label: "信号透射率 T" }),
      phi: _sparam("real", 0.0, { label: "混频相对相位 φ" }),
      port_order: _sparam("string", "signal_to_diff", {
        domain: { kind: "enum", values: ["signal_to_diff", "signal_to_sum"] },
        label: "混频端口顺序",
      }),
    },
  },
  optical_beamsplitter: {
    label: "显式光学分束器",
    version: 1,
    ports: [
      _port("in0", "in", "optical", "optical_field"),
      _port("in1", "in", "optical", "optical_field"),
      _port("out0", "out", "optical", "optical_field"),
      _port("out1", "out", "optical", "optical_field"),
    ],
    params: {
      theta: _sparam("real", -Math.PI / 4, { label: "混合角 θ" }),
      phi: _sparam("real", 0.0, { label: "相对相位 φ" }),
      polarity: _sparam("integer", 1, { domain: { kind: "enum", values: [1, -1] }, label: "极性" }),
    },
  },
  optical_phase: {
    label: "光学相移",
    version: 1,
    ports: [
      _port("in", "in", "optical", "optical_field"),
      _port("out", "out", "optical", "optical_field"),
    ],
    params: {
      theta: _sparam("real", 0.0, { label: "相移 θ rad" }),
      polarity: _sparam("integer", 1, { domain: { kind: "enum", values: [1, -1] }, label: "极性" }),
    },
  },
  optical_loss: {
    label: "光学损耗",
    version: 1,
    ports: [
      _port("in", "in", "optical", "optical_field"),
      _port("out", "out", "optical", "optical_field"),
    ],
    params: {
      T: _sparam("real", 0.9, { domain: { kind: "range", min: 0.0, max: 1.0 }, label: "功率透射率 T" }),
      polarity: _sparam("integer", 1, { domain: { kind: "enum", values: [1, -1] }, label: "极性" }),
    },
  },
  photodiode: {
    label: "光电二极管",
    version: 1,
    ports: [
      _port("in", "in", "optical", "optical_field"),
      _port("out", "out", "analog", "A"),
    ],
    params: {
      responsivity_a_per_w: _sparam("real", 1.0, { required: true, domain: NONNEG, label: "响应度 A/W" }),
      polarity: _sparam("integer", 1, { domain: { kind: "enum", values: [1, -1] }, label: "极性" }),
      bandwidth_hz: _sparam("real", null, { domain: POSITIVE, label: "带宽 Hz" }),
      dark_current_a: _sparam("real", 0.0, { domain: NONNEG, label: "暗电流 A" }),
      reference_plane: _sparam("string", "pd_output", { label: "参考面" }),
    },
  },
  differential_amplifier: {
    label: "差分放大器",
    version: 1,
    ports: [
      _port("minus", "in", "analog", "A"),
      _port("plus", "in", "analog", "A"),
      _port("out", "out", "analog", "A"),
    ],
    params: {
      gain: _sparam("real", 1.0, { label: "差分增益" }),
      bandwidth_hz: _sparam("real", null, { domain: POSITIVE, label: "带宽 Hz" }),
    },
  },
  transimpedance: {
    label: "跨阻级",
    version: 1,
    ports: [
      _port("in", "in", "analog", "A"),
      _port("out", "out", "analog", "V"),
    ],
    params: {
      transimpedance_ohm: _sparam("real", 1000.0, { required: true, domain: POSITIVE, label: "跨阻 Ω" }),
      bandwidth_hz: _sparam("real", null, { domain: POSITIVE, label: "带宽 Hz" }),
    },
  },
  linear_filter: {
    label: "线性滤波器",
    version: 1,
    ports: [
      _port("in", "in", "analog", "any"),
      _port("out", "out", "analog", "any"),
    ],
    params: {
      model: _sparam("string", "single_pole", {
        domain: { kind: "enum", values: ["fir", "single_pole", "delay_only", "unknown"] },
        label: "滤波器模型",
      }),
      fir_coeffs: _sparam("real_list", null, { label: "FIR 系数" }),
      fc_hz: _sparam("real", 1e8, { domain: POSITIVE, label: "截止频率 Hz" }),
      bandwidth_hz: _sparam("real", null, { domain: POSITIVE, label: "带宽 Hz" }),
      dc_gain: _sparam("real", 1.0, { label: "直流增益" }),
      delay_s: _sparam("real", 0.0, { domain: NONNEG, label: "纯延时 s" }),
      delay_slots: _sparam("integer", 0, { domain: { kind: "integer", min: 0 }, label: "延时槽" }),
      unit: _sparam("string", "any", { label: "输出单位" }),
    },
  },
  adc: {
    label: "模数转换器",
    version: 1,
    ports: [
      _port("in", "in", "analog", "V"),
      _port("out", "out", "digital", "code", {
        metadata: {
          encoding: "synthetic_equal_width",
          sample_timing: { clock: "clock_v1", sample_rate_hz: 1e9 },
          available_lag_s: 0.0,
        },
      }),
    ],
    params: {
      bits: _sparam("integer", 8, { required: true, domain: { kind: "integer", min: 1 }, label: "位数" }),
      vmin: _sparam("real", -5.0, { required: true, label: "低端 V" }),
      vmax: _sparam("real", 5.0, { required: true, label: "高端 V" }),
      encoding: _sparam("string", "synthetic_equal_width", {
        domain: { kind: "enum", values: ["synthetic_equal_width", "explicit_device_codebook"] },
        label: "编码",
      }),
      thresholds: _sparam("real_list", null, { label: "阈值" }),
      saturation: _sparam("bool", true, { label: "饱和标记" }),
      delivery_latency_s: _sparam("real", 0.0, { domain: NONNEG, label: "交付延迟 s" }),
      source: _sparam("string", "synthetic", { label: "来源" }),
    },
  },
  integrator: {
    label: "积分窗提取器",
    version: 1,
    ports: [
      _port("in", "in", "digital", "code", {
        metadata: {
          encoding: "any",
          sample_timing: { clock: "any", sample_rate_hz: "any" },
          available_lag_s: "any",
        },
      }),
      _port("out", "out", "digital", "window_value", {
        metadata: {
          encoding: "window_value_v1",
          sample_timing: { clock: "clock_v1", sample_rate_hz: 1e9 },
          available_lag_s: 0.0,
        },
      }),
    ],
    params: {
      windows: _sparam("windows", null, { required: true, label: "积分窗" }),
      calibration_version: _sparam("string", "synthetic-v1", { label: "标定版本" }),
      output_mode: _sparam("string", "calibrated_analog", {
        domain: { kind: "enum", values: ["calibrated_analog", "code_center"] },
        label: "窗口数值约定",
      }),
    },
  },
  linear_controller: {
    label: "线性控制器",
    version: 1,
    ports: [
      _port("in", "in", "digital", "window_value", {
        metadata: {
          encoding: "any",
          sample_timing: { clock: "any", sample_rate_hz: "any" },
          available_lag_s: "any",
        },
      }),
      _port("out", "out", "control", "rad"),
    ],
    params: {
      gain: _sparam("real", 1.0, { label: "控制增益" }),
      offset: _sparam("real", 0.0, { label: "控制偏置" }),
      computation_delay_s: _sparam("real", null, { domain: NONNEG, label: "控制计算延迟 s" }),
      sub_slot: _sparam("bool", false, { label: "槽内生效请求" }),
      effective_offset_s: _sparam("real", 0.0, { label: "槽内生效偏移 s" }),
    },
  },
  phase_driver: {
    label: "相位驱动",
    version: 1,
    ports: [
      _port("in", "in", "control", "rad"),
      _port("out", "out", "control", "rad"),
    ],
    params: {
      delay_s: _sparam("real", 0.0, { domain: NONNEG, label: "驱动延迟 s" }),
      hold: _sparam("string", "slot_hold", {
        domain: { kind: "enum", values: ["slot_hold", "event_hold"] },
        label: "保持规则",
      }),
      sub_slot: _sparam("bool", false, { label: "槽内生效请求" }),
    },
  },
  adder: {
    label: "模拟加法器",
    version: 1,
    ports: [
      _port("a", "in", "analog", "any"),
      _port("b", "in", "analog", "any"),
      _port("out", "out", "analog", "any"),
    ],
    params: {
      gain_a: _sparam("real", 1.0, { label: "a 增益" }),
      gain_b: _sparam("real", 1.0, { label: "b 增益" }),
    },
  },
  signal_delay: {
    label: "信号延时",
    version: 1,
    ports: [
      _port("in", "in", "analog", "any"),
      _port("out", "out", "analog", "any"),
    ],
    params: {
      delay_slots: _sparam("integer", 1, {
        required: true,
        domain: { kind: "integer", min: 1 },
        label: "延时槽数",
      }),
    },
  },
  control_delay: {
    label: "控制延时",
    version: 1,
    ports: [
      _port("in", "in", "control", "rad"),
      _port("out", "out", "control", "rad"),
    ],
    params: {
      delay_slots: _sparam("integer", 1, { domain: { kind: "integer", min: 0 }, label: "延时槽数" }),
      delay_s: _sparam("real", 0.0, { domain: NONNEG, label: "延时 s" }),
    },
  },
});

const PARAM_DISPLAY = Object.freeze({
  delay_s: { unit: "ns", exponent: 9 },
  computation_delay_s: { unit: "ns", exponent: 9 },
  delivery_latency_s: { unit: "ns", exponent: 9 },
  effective_offset_s: { unit: "ns", exponent: 9 },
  fc_hz: { unit: "MHz", exponent: -6 },
  bandwidth_hz: { unit: "MHz", exponent: -6 },
  wavelength_m: { unit: "nm", exponent: 9 },
});

// Move the decimal point on the canonical decimal string so unit conversion
// neither rounds nor accumulates binary floating-point drift on write-back.
function shiftDecimalString(source, exponent) {
  const match = /^([+-]?)(\d+)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/.exec(String(source).trim());
  if (!match) return null;
  const sign = match[1] === "-" ? "-" : "";
  const intPart = match[2];
  const fracPart = match[3] || "";
  const rawDigits = intPart + fracPart;
  let digits = rawDigits;
  let point = intPart.length + Number(match[4] || 0) + exponent;
  let start = 0;
  while (start < digits.length && digits[start] === "0") start += 1;
  if (start === digits.length) return "0";
  digits = digits.slice(start);
  point -= start;
  if (point <= 0) return `${sign}0.${"0".repeat(-point)}${digits}`;
  if (point >= digits.length) return `${sign}${digits}${"0".repeat(point - digits.length)}`;
  return `${sign}${digits.slice(0, point)}.${digits.slice(point)}`;
}

function trimDecimalString(text) {
  if (!text || !text.includes(".")) return text || "";
  return text.replace(/0+$/, "").replace(/\.$/, "");
}

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function finiteNumber(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const num = Number(value);
    if (Number.isFinite(num)) return num;
  }
  return null;
}

export function signalKindShort(signal) {
  return SIGNAL_SHORT[signal] || String(signal || "");
}

export function signalPortLabel(port) {
  const arrow = port.direction === "in" ? "◀" : "▶";
  const unit = port.unit ? `·${port.unit}` : "";
  return `${arrow} ${port.name}·${signalKindShort(port.signal)}${unit}`;
}

export function displayUnitForParam(name) {
  return PARAM_DISPLAY[name]?.unit || null;
}

/** Format a stored SI parameter for display without writing it back. */
export function formatParamForDisplay(name, value) {
  const scale = PARAM_DISPLAY[name];
  const num = finiteNumber(value);
  if (num === null) return "";
  if (!scale) return String(num);
  const shifted = shiftDecimalString(String(num), scale.exponent);
  return shifted === null ? String(num) : trimDecimalString(shifted);
}

/** Parse an edited display string back to SI; returns full precision. */
export function parseParamForDisplay(name, text) {
  const raw = String(text ?? "").trim();
  if (raw === "") return { ok: false, error: "数值不能为空" };
  const num = Number(raw);
  if (!Number.isFinite(num)) return { ok: false, error: "需要有限实数" };
  const scale = PARAM_DISPLAY[name];
  if (!scale) return { ok: true, value: num };
  const shifted = shiftDecimalString(raw, -scale.exponent);
  const value = shifted === null ? NaN : Number(shifted);
  if (!Number.isFinite(value)) return { ok: false, error: "需要有限实数" };
  return { ok: true, value };
}

export function emptySignalGraph(periodS = 40e-9) {
  const period = finiteNumber(periodS);
  return {
    version: SIGNAL_GRAPH_VERSION,
    clock_period_s: period && period > 0 ? period : 40e-9,
    devices: [],
    connections: [],
    bindings: [],
  };
}

export function cloneSignalGraph(graph) {
  return graph ? clone(graph) : null;
}

function normalizeGraph(graph, periodS = 40e-9) {
  const base = graph ? clone(graph) : emptySignalGraph(periodS);
  base.version = SIGNAL_GRAPH_VERSION;
  base.clock_period_s = finiteNumber(base.clock_period_s) || finiteNumber(periodS) || 40e-9;
  base.devices = Array.isArray(base.devices) ? base.devices : [];
  base.connections = Array.isArray(base.connections) ? base.connections : [];
  base.bindings = Array.isArray(base.bindings) ? base.bindings : [];
  if (!Array.isArray(base.definitions) && base.definitions) delete base.definitions;
  return base;
}

export function nextSignalId(graph, base) {
  const taken = new Set((graph?.devices || []).map((d) => d.id));
  const clean = String(base || "dev").replace(/[^A-Za-z0-9_]/g, "_") || "dev";
  if (!taken.has(clean)) return clean;
  let n = 2;
  while (taken.has(`${clean}_${n}`)) n += 1;
  return `${clean}_${n}`;
}

function nextUniqueId(taken, base) {
  const clean = String(base || "id").replace(/[^A-Za-z0-9_]/g, "_") || "id";
  if (!taken.has(clean)) return clean;
  let n = 2;
  while (taken.has(`${clean}_${n}`)) n += 1;
  return `${clean}_${n}`;
}

export function defaultSignalParams(kind, ctx = {}) {
  const dev = SIGNAL_DEVICE_CATALOG[kind];
  if (!dev) return {};
  const period = finiteNumber(ctx.periodS) || finiteNumber(ctx.clockPeriodS) || 40e-9;
  const windows = Array.isArray(ctx.windows) && ctx.windows.length
    ? clone(ctx.windows)
    : [{ name: "slot", start_s: 0.0, stop_s: period, integration: "rectangular" }];
  const params = {};
  for (const [name, spec] of Object.entries(dev.params || {})) {
    if (spec.default !== null && spec.default !== undefined) {
      params[name] = clone(spec.default);
    }
  }
  if (kind === "lo_source") {
    return {};
  }
  if (kind === "adc") {
    params.bits = 8;
    params.vmin = -5.0;
    params.vmax = 5.0;
    params.encoding = "synthetic_equal_width";
    params.saturation = true;
    params.delivery_latency_s = 0.0;
    params.source = "synthetic";
  } else if (kind === "integrator") {
    params.windows = clone(windows);
    params.calibration_version = "synthetic-v1";
    params.output_mode = "calibrated_analog";
  } else if (kind === "linear_filter") {
    params.model = "single_pole";
    params.fc_hz = 1e8;
    params.dc_gain = 1.0;
    params.delay_s = 0.0;
    params.delay_slots = 0;
    params.unit = "any";
  } else if (kind === "photodiode") {
    params.responsivity_a_per_w = 1.0;
    params.polarity = 1;
    params.dark_current_a = 0.0;
    params.reference_plane = "pd_output";
  } else if (kind === "transimpedance") {
    params.transimpedance_ohm = 1000.0;
  } else if (kind === "mixer_beamsplitter") {
    params.T = 0.5;
    params.phi = 0.0;
    params.port_order = "signal_to_diff";
  } else if (kind === "linear_controller") {
    params.gain = 1.0;
    params.offset = 0.0;
    params.sub_slot = false;
  } else if (kind === "phase_driver") {
    params.delay_s = 0.0;
    params.hold = "slot_hold";
    params.sub_slot = false;
  } else if (kind === "signal_delay") {
    params.delay_slots = 1;
  } else if (kind === "control_delay") {
    params.delay_slots = 1;
    params.delay_s = 0.0;
  } else if (kind === "optical_phase") {
    params.theta = 0.0;
    params.polarity = 1;
  } else if (kind === "optical_loss") {
    params.T = 0.9;
    params.polarity = 1;
  } else if (kind === "optical_beamsplitter") {
    params.theta = -Math.PI / 4;
    params.phi = 0.0;
    params.polarity = 1;
  }
  return params;
}

export function createSignalDevice(graph, kind, ctx = {}) {
  const dev = SIGNAL_DEVICE_CATALOG[kind];
  if (!dev) return null;
  const id = nextSignalId(graph, kind);
  const device = {
    id,
    kind,
    params: defaultSignalParams(kind, ctx),
  };
  if (kind === "mixer_beamsplitter") {
    device.source = "synthetic";
    device.calibration_version = "synthetic-v1";
    device.reference_plane = "optical_input";
  }
  return device;
}

export function createSignalView(graph = null, ctx = {}) {
  return {
    graph: graph ? normalizeGraph(graph, ctx.periodS) : emptySignalGraph(ctx.periodS),
    selectedId: null,
    selectedWireId: null,
    pendingPort: null,
    layout: {},
    diagnostics: [],
    notice: "",
  };
}

export function addSignalDevice(graph, kind, ctx = {}) {
  const device = createSignalDevice(graph, kind, ctx);
  if (!device) return { ok: false, error: `未知信号器件 ${kind}`, graph };
  const next = normalizeGraph(graph);
  next.devices.push(device);
  return { ok: true, graph: next, device, deviceId: device.id };
}

export function removeSignalDevice(graph, deviceId) {
  const next = normalizeGraph(graph);
  if (!next.devices.some((d) => d.id === deviceId)) {
    return { ok: false, error: `器件 ${deviceId} 不存在`, graph };
  }
  next.devices = next.devices.filter((d) => d.id !== deviceId);
  next.connections = next.connections.filter(
    (c) => c.source[0] !== deviceId && c.target[0] !== deviceId,
  );
  next.bindings = next.bindings.filter((b) => b.device !== deviceId);
  return { ok: true, graph: next };
}

export function duplicateSignalDevice(graph, deviceId) {
  const next = normalizeGraph(graph);
  const source = next.devices.find((d) => d.id === deviceId);
  if (!source) return { ok: false, error: `器件 ${deviceId} 不存在`, graph };
  const id = nextSignalId(next, `${source.id}_copy`);
  const copy = {
    id,
    kind: source.kind,
    params: clone(source.params || {}),
  };
  // A duplicate is a new physical instance candidate; do not copy its
  // physical_ref/bindings or it would silently claim the same optical leaf.
  next.devices.push(copy);
  return { ok: true, graph: next, deviceId: id, device: copy };
}

function validateParamValue(name, value, spec, periodS) {
  if (value === undefined) return { ok: false, error: `参数 ${name} 不能为空` };
  const type = spec?.type || "real";
  if (value === null) {
    if (type === "real_list") return { ok: true, value: null };
    return { ok: false, error: `参数 ${name} 不能为 null` };
  }
  if (type === "real") {
    if (typeof value === "boolean" || typeof value !== "number" || !Number.isFinite(value)) {
      return { ok: false, error: `参数 ${name} 必须是有限实数` };
    }
    const domain = spec.domain || {};
    if (domain.kind === "range" && (value < domain.min || value > domain.max)) {
      return { ok: false, error: `参数 ${name} 必须在 [${domain.min}, ${domain.max}] 内` };
    }
    if (domain.kind === "positive" && value <= 0) {
      return { ok: false, error: `参数 ${name} 必须为正` };
    }
    if (domain.kind === "nonnegative" && value < 0) {
      return { ok: false, error: `参数 ${name} 不能为负` };
    }
    return { ok: true, value };
  }
  if (type === "integer") {
    if (typeof value === "boolean" || !Number.isInteger(value)) {
      return { ok: false, error: `参数 ${name} 必须是整数` };
    }
    const domain = spec.domain || {};
    if (domain.kind === "enum" && !domain.values.includes(value)) {
      return { ok: false, error: `参数 ${name} 只能是 ${domain.values.join(" / ")}` };
    }
    if (domain.min !== undefined && value < domain.min) {
      return { ok: false, error: `参数 ${name} 不能小于 ${domain.min}` };
    }
    if (domain.max !== undefined && value > domain.max) {
      return { ok: false, error: `参数 ${name} 不能大于 ${domain.max}` };
    }
    return { ok: true, value };
  }
  if (type === "bool") {
    if (typeof value !== "boolean") return { ok: false, error: `参数 ${name} 必须是布尔值` };
    return { ok: true, value };
  }
  if (type === "string") {
    if (typeof value !== "string") return { ok: false, error: `参数 ${name} 必须是字符串` };
    const domain = spec.domain || {};
    if (domain.kind === "enum" && !domain.values.includes(value)) {
      return { ok: false, error: `参数 ${name} 只能是 ${domain.values.join(" / ")}` };
    }
    return { ok: true, value };
  }
  if (type === "real_list") {
    if (!Array.isArray(value) || value.some((item) => typeof item !== "number" || !Number.isFinite(item))) {
      return { ok: false, error: `参数 ${name} 必须是有限实数数组` };
    }
    return { ok: true, value: value.slice() };
  }
  if (type === "windows") {
    if (!Array.isArray(value) || !value.length) {
      return { ok: false, error: `参数 ${name} 至少需要一个窗口` };
    }
    const period = finiteNumber(periodS) || 40e-9;
    const out = [];
    const seen = new Set();
    for (let i = 0; i < value.length; i += 1) {
      const w = value[i] || {};
      const wname = String(w.name ?? `w${i}`).trim();
      if (!wname) return { ok: false, error: "窗口名称不能为空" };
      if (seen.has(wname)) return { ok: false, error: `窗口名称 ${wname} 重复` };
      seen.add(wname);
      const start = finiteNumber(w.start_s);
      const stop = finiteNumber(w.stop_s);
      if (start === null || stop === null) return { ok: false, error: `窗口 ${wname} 起止必须是有限实数` };
      if (start < 0) return { ok: false, error: `窗口 ${wname} 起点不能为负` };
      if (stop <= start) return { ok: false, error: `窗口 ${wname} 必须满足结束 > 起始` };
      if (stop > period + 1e-18) return { ok: false, error: `窗口 ${wname} 超出槽周期` };
      const integration = w.integration || "rectangular";
      if (!["rectangular", "midpoint"].includes(integration)) {
        return { ok: false, error: `窗口 ${wname} 不支持的积分规则 ${integration}` };
      }
      out.push({ name: wname, start_s: start, stop_s: stop, integration });
    }
    return { ok: true, value: out };
  }
  return { ok: true, value };
}

export function updateSignalParam(graph, deviceId, name, value) {
  const next = normalizeGraph(graph);
  const device = next.devices.find((d) => d.id === deviceId);
  if (!device) return { ok: false, error: `器件 ${deviceId} 不存在`, graph };
  const devSpec = SIGNAL_DEVICE_CATALOG[device.kind];
  if (!devSpec) return { ok: false, error: `未知信号器件 ${device.kind}`, graph };
  const spec = devSpec.params?.[name];
  if (!spec) return { ok: false, error: `器件 ${device.kind} 不支持参数 ${name}`, graph };
  const checked = validateParamValue(name, value, spec, next.clock_period_s);
  if (!checked.ok) return { ok: false, error: checked.error, graph };
  device.params = { ...(device.params || {}), [name]: checked.value };
  return { ok: true, graph: next };
}

export function addSignalConnection(graph, source, target, options = {}) {
  const next = normalizeGraph(graph);
  const srcDev = next.devices.find((d) => d.id === source?.instance);
  const dstDev = next.devices.find((d) => d.id === target?.instance);
  if (!srcDev || !dstDev) return { ok: false, error: "连线引用了不存在的实例", graph };
  const srcPort = SIGNAL_DEVICE_CATALOG[srcDev.kind]?.ports?.find((p) => p.name === source.port);
  const dstPort = SIGNAL_DEVICE_CATALOG[dstDev.kind]?.ports?.find((p) => p.name === target.port);
  if (!srcPort) return { ok: false, error: `不存在的端口 ${source.instance}.${source.port}`, graph };
  if (!dstPort) return { ok: false, error: `不存在的端口 ${target.instance}.${target.port}`, graph };
  if (srcPort.direction !== "out") return { ok: false, error: "连线起点必须是输出端口", graph };
  if (dstPort.direction !== "in") return { ok: false, error: "连线终点必须是输入端口", graph };
  const taken = new Set(next.connections.map((c) => c.id));
  const id = options.id && !taken.has(options.id)
    ? options.id
    : nextUniqueId(taken, options.id || "c");
  const connection = {
    id,
    source: [source.instance, source.port],
    target: [target.instance, target.port],
  };
  next.connections.push(connection);
  return { ok: true, graph: next, connectionId: id, connection };
}

export function removeSignalConnection(graph, connectionId) {
  const next = normalizeGraph(graph);
  if (!next.connections.some((c) => c.id === connectionId)) {
    return { ok: false, error: `连线 ${connectionId} 不存在`, graph };
  }
  next.connections = next.connections.filter((c) => c.id !== connectionId);
  return { ok: true, graph: next };
}

export function addSignalBinding(graph, binding) {
  const next = normalizeGraph(graph);
  const b = binding || {};
  if (!b.id || !b.device || !b.port || !b.physical_instance || !b.physical_port) {
    return { ok: false, error: "外部绑定需要 id、器件端口与物理叶端口", graph };
  }
  if (next.bindings.some((item) => item.id === b.id)) {
    return { ok: false, error: `外部绑定 ID ${b.id} 重复`, graph };
  }
  next.bindings.push({
    id: String(b.id),
    device: String(b.device),
    port: String(b.port),
    physical_instance: String(b.physical_instance),
    physical_port: String(b.physical_port),
  });
  return { ok: true, graph: next };
}

export function removeSignalBinding(graph, bindingId) {
  const next = normalizeGraph(graph);
  if (!next.bindings.some((b) => b.id === bindingId)) {
    return { ok: false, error: `外部绑定 ${bindingId} 不存在`, graph };
  }
  next.bindings = next.bindings.filter((b) => b.id !== bindingId);
  return { ok: true, graph: next };
}

export function setIntegratorWindow(graph, integratorId, windowSpec) {
  const next = normalizeGraph(graph);
  const device = next.devices.find((d) => d.id === integratorId);
  if (!device) return { ok: false, error: `器件 ${integratorId} 不存在`, graph };
  if (device.kind !== "integrator") return { ok: false, error: "只有积分器支持选择窗口", graph };
  const checked = validateParamValue("windows", [windowSpec], {
    type: "windows",
    domain: FINITE,
  }, next.clock_period_s);
  if (!checked.ok) return { ok: false, error: checked.error, graph };
  device.params = { ...(device.params || {}), windows: checked.value };
  return { ok: true, graph: next };
}

export function setPhaseDriverTarget(graph, driverId, targetInstance, param = "theta") {
  const next = normalizeGraph(graph);
  const device = next.devices.find((d) => d.id === driverId);
  if (!device) return { ok: false, error: `器件 ${driverId} 不存在`, graph };
  const target = String(targetInstance || "").trim();
  const targetPort = String(param || "theta");
  if (target) {
    const duplicate = next.bindings.find(
      (b) =>
        b.device !== driverId
        && String(b.physical_instance || "") === target
        && String(b.physical_port || "theta") === targetPort,
    );
    if (duplicate) {
      return {
        ok: false,
        code: "duplicate_control_target",
        error: `目标 ${target}.${targetPort} 已由绑定 ${duplicate.id} 占用，拒绝争写同一目标`,
        graph,
      };
    }
  }
  const previous = next.bindings.find((b) => b.device === driverId && b.port === "out");
  next.bindings = next.bindings.filter((b) => !(b.device === driverId && b.port === "out"));
  if (target) {
    const taken = new Set(next.bindings.map((b) => b.id));
    const base = previous?.id && !taken.has(previous.id) ? previous.id : `${driverId}_b_phase`;
    next.bindings.push({
      id: nextUniqueId(taken, base),
      device: driverId,
      port: "out",
      physical_instance: target,
      physical_port: targetPort,
    });
  }
  return { ok: true, graph: next, binding: next.bindings.find((b) => b.device === driverId && b.port === "out") || null };
}

function _walkSignalConnections(graph, startId, direction) {
  const adjacency = new Map();
  for (const conn of graph.connections || []) {
    const source = conn?.source?.[0];
    const target = conn?.target?.[0];
    if (!source || !target) continue;
    const from = direction === "downstream" ? source : target;
    const to = direction === "downstream" ? target : source;
    if (!adjacency.has(from)) adjacency.set(from, []);
    adjacency.get(from).push(to);
    if (direction === "both") {
      if (!adjacency.has(to)) adjacency.set(to, []);
      adjacency.get(to).push(from);
    }
  }
  const seen = new Set();
  const stack = [String(startId)];
  while (stack.length) {
    const current = stack.pop();
    if (seen.has(current)) continue;
    seen.add(current);
    for (const nxt of adjacency.get(current) || []) {
      if (!seen.has(nxt)) stack.push(nxt);
    }
  }
  return seen;
}

/** Resolve one chain member (integrator/controller/driver) to the requested
 *  device kind using only stable device ids and explicit connections. */
export function resolveSelectedSignalDevice(graph, selectedId, kind) {
  const g = normalizeGraph(graph);
  const label = kind === "integrator" ? "积分器" : kind === "phase_driver" ? "相位驱动器" : kind;
  const candidates = g.devices.filter((d) => d.kind === kind);
  if (!candidates.length) {
    return { ok: false, error: `尚无${label}可绑定${kind === "integrator" ? "窗口" : "目标"}`, candidates: [] };
  }
  const selected = selectedId ? g.devices.find((d) => d.id === selectedId) : null;
  if (selected && selected.kind === kind) {
    return { ok: true, device: selected, auto: false, candidates };
  }
  if (selected) {
    const reachable = _walkSignalConnections(g, selected.id, "both");
    const matches = candidates.filter((d) => reachable.has(d.id));
    if (matches.length === 1) {
      return { ok: true, device: matches[0], auto: false, candidates };
    }
    if (matches.length > 1) {
      return {
        ok: false,
        error: `选中器件 ${selected.id} 的下游/上游存在多个${label}，请明确选中要编辑的器件`,
        candidates: matches,
      };
    }
    return {
      ok: false,
      error: `选中器件 ${selected.id} 不属于${label}链路，请选中要编辑的${label}`,
      candidates,
    };
  }
  if (candidates.length === 1) {
    return { ok: true, device: candidates[0], auto: true, candidates };
  }
  return {
    ok: false,
    error: `存在多个${label}，请先选中要编辑的器件，避免同时改写其它链路`,
    candidates,
  };
}

export function integratorImpactList(graph, integratorId) {
  const g = normalizeGraph(graph);
  const integrator = g.devices.find((d) => d.id === integratorId);
  if (!integrator || integrator.kind !== "integrator") {
    return { ok: false, error: `积分器 ${integratorId} 不存在`, bindings: [] };
  }
  const downstream = _walkSignalConnections(g, integrator.id, "downstream");
  const driverIds = new Set(
    g.devices.filter((d) => d.kind === "phase_driver" && downstream.has(d.id)).map((d) => d.id),
  );
  const bindings = (g.bindings || [])
    .filter((b) => driverIds.has(String(b.device)) && b.port === "out")
    .map((b) => ({
      binding_id: b.id,
      driver_id: b.device,
      target_instance: b.physical_instance,
      target_port: b.physical_port || "theta",
      target: `${b.physical_instance}.${b.physical_port || "theta"}`,
    }));
  return {
    ok: true,
    integratorId: integrator.id,
    windows: clone(integrator.params?.windows || []),
    bindings,
  };
}

export function setIntegratorWindowBySelection(graph, selectedId, windowSpec) {
  const resolved = resolveSelectedSignalDevice(graph, selectedId, "integrator");
  if (!resolved.ok) return { ...resolved, graph };
  const applied = setIntegratorWindow(graph, resolved.device.id, windowSpec);
  if (!applied.ok) return { ...applied, graph };
  return {
    ...applied,
    deviceId: resolved.device.id,
    autoSelected: resolved.auto,
    impact: integratorImpactList(applied.graph, resolved.device.id),
  };
}

export function setPhaseDriverTargetBySelection(graph, selectedId, targetInstance, param = "theta") {
  const resolved = resolveSelectedSignalDevice(graph, selectedId, "phase_driver");
  if (!resolved.ok) return { ...resolved, graph };
  const applied = setPhaseDriverTarget(graph, resolved.device.id, targetInstance, param);
  if (!applied.ok) return { ...applied, graph };
  return {
    ...applied,
    deviceId: resolved.device.id,
    autoSelected: resolved.auto,
  };
}

function findWindow(config, name, periodS) {
  const windows = Array.isArray(config?.windows) ? config.windows : [];
  if (name) {
    const found = windows.find((w) => w && w.name === name);
    if (found) return clone(found);
  }
  if (windows.length) return clone(windows[0]);
  return { name: "slot", start_s: 0.0, stop_s: periodS, integration: "rectangular" };
}

export function expandReceiverChain(graph, config, design, receiverId, options = {}) {
  const periodS = finiteNumber(config?.time_base?.slot_period_s)
    || finiteNumber(design?.network?.clock_period_s)
    || finiteNumber(options.periodS)
    || 40e-9;
  const nextGraph = normalizeGraph(graph, periodS);
  if (nextGraph.devices.some((d) => d.kind === "mixer_beamsplitter" && d.physical_ref === receiverId)) {
    return { ok: false, error: `接收链 ${receiverId} 已展开`, graph: nextGraph, config: clone(config) };
  }
  const cfg = config?.receivers?.[receiverId];
  if (!cfg) {
    return { ok: false, error: `缺少接收链 ${receiverId} 的快捷配置`, graph: nextGraph, config: clone(config) };
  }
  const windowSpec = findWindow(config, options.windowName, periodS);
  const windows = [windowSpec];
  const takenDevices = new Set(nextGraph.devices.map((d) => d.id));
  const takeId = (suffix) => {
    const id = nextUniqueId(takenDevices, `${receiverId}_${suffix}`);
    takenDevices.add(id);
    return id;
  };
  const ids = {
    lo: takeId("lo"),
    mix: takeId("mix"),
    pdm: takeId("pdm"),
    pdp: takeId("pdp"),
    diff: takeId("diff"),
    tia: takeId("tia"),
    filt: takeId("filt"),
    adc: cfg.adc ? takeId("adc") : null,
    integ: takeId("integ"),
    ctrl: takeId("ctrl"),
    drv: takeId("drv"),
  };
  const takenConn = new Set(nextGraph.connections.map((c) => c.id));
  const takeConn = (suffix) => {
    const id = nextUniqueId(takenConn, `${receiverId}_${suffix}`);
    takenConn.add(id);
    return id;
  };
  const photodiodeDevice = (id, pdCfg = {}) => {
    const params = {
      responsivity_a_per_w: finiteNumber(pdCfg?.responsivity_a_per_w) ?? 1.0,
      polarity: pdCfg?.polarity ?? 1,
      reference_plane: pdCfg?.reference_plane || "pd_output",
      dark_current_a: 0.0,
    };
    const bandwidth = finiteNumber(pdCfg?.bandwidth_hz);
    if (bandwidth !== null) params.bandwidth_hz = bandwidth;
    const darkCurrent = finiteNumber(pdCfg?.dark_current_a);
    if (darkCurrent !== null) params.dark_current_a = darkCurrent;
    const device = { id, kind: "photodiode", params };
    if (typeof pdCfg?.source === "string" && pdCfg.source) device.source = pdCfg.source;
    if (typeof pdCfg?.calibration_version === "string" && pdCfg.calibration_version) {
      device.calibration_version = pdCfg.calibration_version;
    }
    return device;
  };
  const mixerDevice = {
    id: ids.mix,
    kind: "mixer_beamsplitter",
    physical_ref: receiverId,
    params: {
      T: finiteNumber(cfg.beam_splitter?.T) ?? 0.5,
      phi: finiteNumber(cfg.beam_splitter?.phi) ?? 0.0,
      port_order: cfg.beam_splitter?.port_order || "signal_to_diff",
    },
    source: cfg.source || "synthetic",
    calibration_version: cfg.calibration_version || "synthetic-v1",
    reference_plane: cfg.reference_plane || "optical_input",
  };
  // Keep calibration claims and free-form notes on the mixer device so the
  // backend can fold them back into the receiver chain without losing them.
  if (cfg.efficiency !== undefined && cfg.efficiency !== null) {
    mixerDevice.efficiency = clone(cfg.efficiency);
  }
  if (typeof cfg.note === "string") mixerDevice.note = cfg.note;
  const devices = [
    { id: ids.lo, kind: "lo_source", params: {} },
    mixerDevice,
    photodiodeDevice(ids.pdm, cfg.pd_minus),
    photodiodeDevice(ids.pdp, cfg.pd_plus),
    { id: ids.diff, kind: "differential_amplifier", params: { gain: 1.0 } },
    {
      id: ids.tia,
      kind: "transimpedance",
      params: { transimpedance_ohm: finiteNumber(cfg.electronic?.transimpedance_ohm) ?? 1000.0 },
    },
    {
      id: ids.filt,
      kind: "linear_filter",
      params: {
        model: "single_pole",
        fc_hz: finiteNumber(cfg.electronic?.bandwidth_hz) ?? 1e8,
        dc_gain: 1.0,
        delay_s: 0.0,
        delay_slots: 0,
        unit: "any",
      },
    },
  ];
  const adcCfg = cfg.adc || null;
  if (ids.adc) {
    const adcParams = {
      bits: adcCfg.bits,
      vmin: adcCfg.vmin,
      vmax: adcCfg.vmax,
      encoding: adcCfg.encoding || "synthetic_equal_width",
      saturation: adcCfg.saturation !== false,
      delivery_latency_s: finiteNumber(adcCfg.delivery_latency_s) ?? 0.0,
      source: adcCfg.source || "synthetic",
    };
    if (Array.isArray(adcCfg.thresholds)) adcParams.thresholds = adcCfg.thresholds.slice();
    devices.push({ id: ids.adc, kind: "adc", params: adcParams });
  }
  devices.push(
    {
      id: ids.integ,
      kind: "integrator",
      params: {
        windows: clone(windows),
        calibration_version: cfg.calibration_version || "synthetic-v1",
        output_mode: "calibrated_analog",
      },
    },
    { id: ids.ctrl, kind: "linear_controller", params: { gain: 1.0, offset: 0.0 } },
    { id: ids.drv, kind: "phase_driver", params: { delay_s: 0.0, hold: "slot_hold" } },
  );
  const connections = [
    { id: takeConn("c_lo"), source: [ids.lo, "out"], target: [ids.mix, "lo"] },
    { id: takeConn("c_diff"), source: [ids.mix, "diff"], target: [ids.pdm, "in"] },
    { id: takeConn("c_sum"), source: [ids.mix, "sum"], target: [ids.pdp, "in"] },
    { id: takeConn("c_pdm"), source: [ids.pdm, "out"], target: [ids.diff, "minus"] },
    { id: takeConn("c_pdp"), source: [ids.pdp, "out"], target: [ids.diff, "plus"] },
    { id: takeConn("c_diff_out"), source: [ids.diff, "out"], target: [ids.tia, "in"] },
    { id: takeConn("c_tia"), source: [ids.tia, "out"], target: [ids.filt, "in"] },
  ];
  if (ids.adc) {
    connections.push(
      { id: takeConn("c_filt"), source: [ids.filt, "out"], target: [ids.adc, "in"] },
      { id: takeConn("c_adc"), source: [ids.adc, "out"], target: [ids.integ, "in"] },
    );
  } else {
    connections.push(
      { id: takeConn("c_filt_integ"), source: [ids.filt, "out"], target: [ids.integ, "in"] },
    );
  }
  connections.push(
    { id: takeConn("c_integ"), source: [ids.integ, "out"], target: [ids.ctrl, "in"] },
    { id: takeConn("c_ctrl"), source: [ids.ctrl, "out"], target: [ids.drv, "in"] },
  );
  const takenBind = new Set(nextGraph.bindings.map((b) => b.id));
  const takeBind = (suffix) => {
    const id = nextUniqueId(takenBind, `${receiverId}_${suffix}`);
    takenBind.add(id);
    return id;
  };
  const bindings = [{
    id: takeBind("b_sig"),
    device: ids.mix,
    port: "signal",
    physical_instance: receiverId,
    physical_port: "in",
  }];
  if (options.targetInstance) {
    bindings.push({
      id: takeBind("b_phase"),
      device: ids.drv,
      port: "out",
      physical_instance: options.targetInstance,
      physical_port: options.targetParam || "theta",
    });
  }
  nextGraph.devices.push(...devices);
  nextGraph.connections.push(...connections);
  nextGraph.bindings.push(...bindings);
  const nextConfig = clone(config);
  nextConfig.receivers = { ...(nextConfig.receivers || {}) };
  delete nextConfig.receivers[receiverId];
  nextConfig.version = "engineering_v2";
  return {
    ok: true,
    graph: nextGraph,
    config: nextConfig,
    info: { receiverId, ids, window: windowSpec },
  };
}

export function collapseReceiverChain(graph, config, design, receiverId) {
  if (!graph) return { ok: false, error: "没有信号图", graph: null, config: clone(config) };
  const nextGraph = normalizeGraph(graph);
  const mixer = nextGraph.devices.find(
    (d) => d.kind === "mixer_beamsplitter" && d.physical_ref === receiverId,
  );
  if (!mixer) {
    return { ok: false, error: `接收链 ${receiverId} 尚未展开`, graph: nextGraph, config: clone(config) };
  }
  const removed = new Set([mixer.id]);
  let changed = true;
  while (changed) {
    changed = false;
    for (const conn of nextGraph.connections) {
      if (removed.has(conn.source[0]) && !removed.has(conn.target[0])) {
        removed.add(conn.target[0]);
        changed = true;
      }
    }
  }
  // Include a dedicated LO source feeding this mixer when it has no other
  // consumers; a shared LO subgraph is preserved for the remaining chains.
  for (const conn of nextGraph.connections) {
    if (conn.target[0] === mixer.id && conn.target[1] === "lo") {
      const loId = conn.source[0];
      const lo = nextGraph.devices.find((d) => d.id === loId);
      if (lo?.kind === "lo_source") {
        const consumers = nextGraph.connections.filter((c) => c.source[0] === loId);
        const usedOutside = nextGraph.connections.some(
          (c) => c.source[0] === loId && !removed.has(c.target[0]),
        );
        if (!usedOutside && consumers.length) removed.add(loId);
      }
    }
  }
  const byId = new Map(nextGraph.devices.map((d) => [d.id, d]));
  const chainDevices = [...removed].map((id) => byId.get(id)).filter(Boolean);
  const mixerDev = chainDevices.find((d) => d.id === mixer.id);
  const pdmConn = nextGraph.connections.find(
    (c) => c.source[0] === mixer.id && c.source[1] === "diff",
  );
  const pdpConn = nextGraph.connections.find(
    (c) => c.source[0] === mixer.id && c.source[1] === "sum",
  );
  const pdm = pdmConn ? byId.get(pdmConn.target[0]) : chainDevices.find((d) => d.kind === "photodiode");
  const pdp = pdpConn ? byId.get(pdpConn.target[0]) : chainDevices.filter((d) => d.kind === "photodiode").at(-1);
  const tia = chainDevices.find((d) => d.kind === "transimpedance");
  const filt = chainDevices.find((d) => d.kind === "linear_filter");
  const adc = chainDevices.find((d) => d.kind === "adc");
  const pdEntry = (pd) => {
    const entry = {
      responsivity_a_per_w: finiteNumber(pd?.params?.responsivity_a_per_w) ?? 1.0,
      polarity: pd?.params?.polarity ?? 1,
      reference_plane: pd?.params?.reference_plane || "pd_output",
      source: pd?.source || "synthetic",
    };
    const bandwidth = finiteNumber(pd?.params?.bandwidth_hz);
    if (bandwidth !== null) entry.bandwidth_hz = bandwidth;
    const darkCurrent = finiteNumber(pd?.params?.dark_current_a);
    if (darkCurrent !== null && darkCurrent !== 0) entry.dark_current_a = darkCurrent;
    if (typeof pd?.calibration_version === "string" && pd.calibration_version) {
      entry.calibration_version = pd.calibration_version;
    }
    return entry;
  };
  const receiverCfg = {
    beam_splitter: {
      T: finiteNumber(mixerDev.params?.T) ?? 0.5,
      phi: finiteNumber(mixerDev.params?.phi) ?? 0.0,
      port_order: mixerDev.params?.port_order || "signal_to_diff",
    },
    pd_minus: pdEntry(pdm),
    pd_plus: pdEntry(pdp),
    electronic: {
      transimpedance_ohm: finiteNumber(tia?.params?.transimpedance_ohm) ?? 1000.0,
      bandwidth_hz: finiteNumber(filt?.params?.fc_hz)
        ?? finiteNumber(filt?.params?.bandwidth_hz)
        ?? finiteNumber(tia?.params?.bandwidth_hz)
        ?? 1e8,
    },
    reference_plane: mixerDev.reference_plane || "optical_input",
    unit: adc ? "V" : "normalized_quadrature",
    calibration_version: mixerDev.calibration_version || "synthetic-v1",
    source: mixerDev.source || "synthetic",
  };
  if (mixerDev.efficiency !== undefined && mixerDev.efficiency !== null) {
    receiverCfg.efficiency = clone(mixerDev.efficiency);
  }
  if (typeof mixerDev.note === "string") receiverCfg.note = mixerDev.note;
  if (adc) {
    receiverCfg.adc = {
      bits: adc.params?.bits,
      vmin: adc.params?.vmin,
      vmax: adc.params?.vmax,
      encoding: adc.params?.encoding || "synthetic_equal_width",
      saturation: adc.params?.saturation !== false,
      delivery_latency_s: finiteNumber(adc.params?.delivery_latency_s) ?? 0.0,
      source: adc.params?.source || "synthetic",
    };
    if (Array.isArray(adc.params?.thresholds)) receiverCfg.adc.thresholds = adc.params.thresholds.slice();
  }
  nextGraph.devices = nextGraph.devices.filter((d) => !removed.has(d.id));
  nextGraph.connections = nextGraph.connections.filter(
    (c) => !removed.has(c.source[0]) && !removed.has(c.target[0]),
  );
  nextGraph.bindings = nextGraph.bindings.filter((b) => !removed.has(b.device));
  const nextConfig = clone(config);
  nextConfig.receivers = { ...(nextConfig.receivers || {}), [receiverId]: receiverCfg };
  nextConfig.version = nextGraph.devices.length ? "engineering_v2" : "engineering_v1";
  return {
    ok: true,
    graph: nextGraph,
    config: nextConfig,
    info: { receiverId, removed: [...removed] },
  };
}

/** Extract all (instance, port) endpoints from one backend diagnostic. */
export function diagnosticEndpoints(diag) {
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
  if (Array.isArray(details.source) && details.source.length === 2) {
    add(details.source[0], details.source[1]);
  }
  if (Array.isArray(details.targets)) {
    for (const item of details.targets) {
      if (Array.isArray(item) && item.length >= 2) add(item[0], item[1]);
    }
  }
  if (Array.isArray(details.edges)) {
    for (const edge of details.edges) {
      if (Array.isArray(edge) && edge.length >= 4) {
        add(edge[0], edge[1]);
        add(edge[2], edge[3]);
      }
    }
  }
  if ((diag.source_instance || diag.target_instance) && Array.isArray(details.path)) {
    for (const item of details.path) {
      if (typeof item === "string" && item) add(item, null);
    }
  }
  return out;
}

function branchStatusFrom(detail, branchName, branchStatus) {
  if (branchStatus && typeof branchStatus === "object") return branchStatus;
  const branches = Array.isArray(detail?.branches) ? detail.branches : [];
  if (branchName) {
    const found = branches.find((b) => b.branch === branchName);
    if (found?.status) return found.status;
  }
  if (branches[0]?.status) return branches[0].status;
  return detail?.status || null;
}

function numberOrNull(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const num = Number(value);
    if (Number.isFinite(num)) return num;
  }
  return null;
}

function windowFromRow(row) {
  const payload = row.payload && typeof row.payload === "object" ? row.payload : {};
  const channel = String(row.channel || "");
  const [channelInst, ...channelRest] = channel.split(".");
  const slot = numberOrNull(row.slot ?? payload.slot);
  return {
    detector: String(payload.detector || row.device || channelInst || ""),
    window_name: String(payload.name || payload.window_name || row.window_name || channelRest.join(".") || "w"),
    slot: slot ?? 0,
    value: payload.value !== undefined ? payload.value : (row.value ?? null),
    valid: row.valid !== undefined ? Boolean(row.valid) : Boolean(payload.valid),
    reason: row.reason ?? payload.reason ?? null,
    unit: row.unit || payload.unit || null,
    triggers_control: payload.triggers_control !== undefined
      ? Boolean(payload.triggers_control)
      : Boolean(row.triggers_control),
    start_s: numberOrNull(payload.start_s ?? (Array.isArray(row.window) ? row.window[0] : null)),
    stop_s: numberOrNull(payload.stop_s ?? (Array.isArray(row.window) ? row.window[1] : null)),
    quantized: Boolean(payload.quantized ?? row.quantized),
    exact_analog: payload.exact_analog !== undefined ? Boolean(payload.exact_analog) : (row.exact_analog ?? null),
  };
}

function readoutFromRow(row) {
  const payload = row.payload && typeof row.payload === "object" ? row.payload : {};
  const channel = String(row.channel || "");
  const [channelInst, ...channelRest] = channel.split(".");
  const value = payload.value !== undefined ? payload.value : (row.value ?? null);
  return {
    slot: numberOrNull(row.slot ?? payload.slot) ?? 0,
    instance: String(payload.instance || row.device || channelInst || ""),
    port: String(payload.port || channelRest.join(".") || "out"),
    value: value === undefined ? null : value,
    valid: row.valid !== undefined ? Boolean(row.valid) : (payload.valid !== undefined ? Boolean(payload.valid) : true),
    reason: row.reason ?? payload.reason ?? null,
    unit: row.unit || payload.unit || null,
    measured_s: numberOrNull(payload.measured_s ?? row.measured_s),
    available_s: numberOrNull(payload.available_s ?? row.available_s),
    delivered_s: numberOrNull(payload.delivered_s ?? row.delivered_s),
  };
}

function controlFields(entry) {
  if (!entry || typeof entry !== "object") return null;
  return {
    control_id: entry.control_id || entry.record_id || entry.id || null,
    binding_id: entry.binding_id || null,
    source_event_id: entry.source_event_id || null,
    source_channel: entry.source_channel || entry.channel || null,
    source_slot: numberOrNull(entry.source_slot ?? entry.slot),
    window_name: entry.window_name || null,
    source_value: numberOrNull(entry.source_value),
    gain: numberOrNull(entry.gain),
    offset: numberOrNull(entry.offset),
    value: numberOrNull(entry.value),
    unit: entry.unit || "rad",
    policy_version: entry.policy_version || null,
    computed_s: numberOrNull(entry.computed_s),
    available_s: numberOrNull(entry.available_s),
    delivered_s: numberOrNull(entry.delivered_s),
    earliest_effective_s: numberOrNull(entry.earliest_effective_s),
    target_slot: numberOrNull(entry.target_slot),
    target_instance: entry.target_instance || null,
    target_param: entry.target_param || null,
    superseded_by: entry.superseded_by || null,
    applied_slot: numberOrNull(entry.applied_slot),
    status: entry.status || null,
  };
}

function mergeDefined(target, source) {
  for (const [key, value] of Object.entries(source)) {
    if (value !== null && value !== undefined) target[key] = value;
  }
  return target;
}

export function buildSignalTimeline({
  periodS = 40e-9,
  rows = [],
  detail = null,
  branch = null,
  commitId = null,
  branchStatus = null,
  report = null,
} = {}) {
  const period = numberOrNull(periodS) || 40e-9;
  const status = branchStatusFrom(detail, branch, branchStatus);
  const eng = status?.engineering && typeof status.engineering === "object" ? status.engineering : null;
  const recompute = report?.recompute && typeof report.recompute === "object" ? report.recompute : null;

  const windowRows = [];
  const readouts = [];
  for (const row of Array.isArray(rows) ? rows : []) {
    if (!row || typeof row !== "object") continue;
    if (row.kind === "window") windowRows.push(windowFromRow(row));
    else if (row.kind === "record") readouts.push(readoutFromRow(row));
  }
  const windows = windowRows.slice();
  const controlLog = Array.isArray(recompute?.control_log)
    ? recompute.control_log
    : (Array.isArray(eng?.control_log) ? eng.control_log : []);

  const bindingMap = new Map();
  const planBindings = detail?.metadata?.engineering?.signal_plan?.window_control_bindings;
  if (Array.isArray(planBindings)) {
    for (const item of planBindings) {
      if (!item || typeof item !== "object") continue;
      if (item.binding_id) bindingMap.set(String(item.binding_id), item);
    }
  }
  const attachBinding = (item) => {
    const binding = item.binding_id ? bindingMap.get(String(item.binding_id)) : null;
    if (binding) {
      item.target_device = binding.target_device || binding.controller_device || null;
      item.controller_device = binding.controller_device || null;
      item.physical_leaf = binding.physical_leaf || null;
    }
    return item;
  };

  const controlMap = new Map();
  const mergeControl = (entry, kindHint = null) => {
    const fields = controlFields(entry);
    if (!fields || !fields.control_id) return;
    const prev = controlMap.get(fields.control_id) || {
      control_id: fields.control_id,
      status: null,
    };
    const merged = mergeDefined({ ...prev }, fields);
    if (kindHint === "window_control_applied" || entry.kind === "window_control_applied") {
      merged.status = "applied";
    } else if (kindHint === "window_control_overridden" || entry.kind === "window_control_overridden") {
      merged.status = "overridden";
    } else if (kindHint === "window_control_scheduled" || entry.kind === "window_control_scheduled") {
      if (!["applied", "overridden"].includes(merged.status)) merged.status = "scheduled";
    } else if (entry.status && !["applied", "overridden"].includes(merged.status)) {
      merged.status = entry.status;
    }
    controlMap.set(fields.control_id, merged);
  };
  for (const entry of controlLog) {
    if (!entry || typeof entry !== "object") continue;
    mergeControl(entry, entry.kind || null);
  }
  const appliedList = Array.isArray(eng?.applied_controls) ? eng.applied_controls : [];
  for (const entry of appliedList) mergeControl({ ...entry, status: "applied" }, "window_control_applied");
  const overriddenList = Array.isArray(eng?.overridden_controls) ? eng.overridden_controls : [];
  for (const entry of overriddenList) mergeControl({ ...entry, status: "overridden" }, "window_control_overridden");
  const pendingControlsRaw = Array.isArray(recompute?.pending_controls?.engineering)
    ? recompute.pending_controls.engineering
    : (Array.isArray(eng?.pending_controls_items)
      ? eng.pending_controls_items
      : (Array.isArray(eng?.pending_controls) ? eng.pending_controls : []));
  for (const entry of pendingControlsRaw) {
    mergeControl(entry, entry?.status === "scheduled" ? "window_control_scheduled" : null);
  }
  // Applied evidence from frozen slot inputs if logs were not materialized.
  const frozen = recompute ? null : (eng?.frozen_slot_inputs && typeof eng.frozen_slot_inputs === "object"
    ? eng.frozen_slot_inputs
    : null);
  const appliedIds = new Set();
  const overriddenIds = new Set();
  for (const entry of appliedList) {
    if (entry?.control_id) appliedIds.add(String(entry.control_id));
  }
  for (const entry of overriddenList) {
    if (entry?.control_id) overriddenIds.add(String(entry.control_id));
  }
  for (const entry of controlLog) {
    if (entry?.kind === "window_control_applied" && entry.control_id) appliedIds.add(String(entry.control_id));
    if (entry?.kind === "window_control_overridden" && entry.control_id) overriddenIds.add(String(entry.control_id));
  }
  if (Array.isArray(frozen?.applied_control_ids)) {
    for (const id of frozen.applied_control_ids) if (id) appliedIds.add(String(id));
  }
  if (Array.isArray(frozen?.overridden_control_ids)) {
    for (const id of frozen.overridden_control_ids) if (id) overriddenIds.add(String(id));
  }
  for (const entry of controlMap.values()) {
    if (appliedIds.has(entry.control_id)) entry.status = "applied";
    else if (overriddenIds.has(entry.control_id)) entry.status = "overridden";
  }

  const instructions = [];
  for (const entry of controlMap.values()) {
    let status = entry.status || "scheduled";
    if (status === "scheduled" || status === "pending") status = "waiting";
    const item = attachBinding({
      key: entry.control_id,
      control_id: entry.control_id,
      binding_id: entry.binding_id,
      source_event_id: entry.source_event_id,
      source_channel: entry.source_channel,
      source_slot: entry.source_slot ?? 0,
      window_name: entry.window_name,
      source_value: entry.source_value,
      gain: entry.gain,
      offset: entry.offset,
      value: entry.value,
      unit: entry.unit || "rad",
      policy_version: entry.policy_version,
      computed_s: entry.computed_s,
      available_s: entry.available_s,
      delivered_s: entry.delivered_s ?? entry.available_s,
      earliest_effective_s: entry.earliest_effective_s,
      target_slot: entry.target_slot,
      target_instance: entry.target_instance,
      target_param: entry.target_param,
      superseded_by: entry.superseded_by,
      applied_slot: entry.applied_slot,
      status,
      kind: "control",
    });
    instructions.push(item);
  }

  const pendingWindowsRaw = Array.isArray(recompute?.pending_windows)
    ? recompute.pending_windows
    : (Array.isArray(eng?.pending_windows) ? eng.pending_windows : []);
  const seenEventIds = new Set();
  for (const pw of pendingWindowsRaw) {
    if (!pw || typeof pw !== "object") continue;
    const eventId = pw.event_id || `pending-${pw.slot}-${pw.channel}-${pw.window_name}`;
    seenEventIds.add(String(eventId));
    const status = pw.valid === false ? "invalid" : "pending_delivery";
    const item = {
      key: `event:${eventId}`,
      control_id: null,
      event_id: eventId,
      binding_id: pw.binding_id || null,
      source_event_id: eventId,
      source_channel: pw.channel || null,
      source_slot: numberOrNull(pw.slot) ?? 0,
      window_name: pw.window_name || null,
      source_value: numberOrNull(pw.value),
      unit: pw.unit || null,
      measured_s: numberOrNull(pw.measured_s),
      available_s: numberOrNull(pw.available_s),
      delivered_s: null,
      reason: pw.reason || null,
      targets_control: Boolean(pw.triggers_control),
      status,
      kind: "window_event",
    };
    if (status === "invalid") item.reason = item.reason || "invalid_window";
    attachBinding(item);
    instructions.push(item);
    const existing = windows.find(
      (w) => w.slot === item.source_slot && w.detector === item.source_channel && w.window_name === item.window_name,
    );
    if (!existing) {
      windows.push({
        detector: item.source_channel || "",
        window_name: item.window_name || "w",
        slot: item.source_slot,
        value: pw.value ?? null,
        valid: pw.valid !== false,
        reason: pw.reason || null,
        unit: pw.unit || null,
        triggers_control: Boolean(pw.triggers_control),
        start_s: null,
        stop_s: null,
        quantized: Boolean(pw.quantized),
        exact_analog: null,
      });
    }
  }
  const invalidWindowKeys = new Set(
    instructions.filter((i) => i.status === "invalid" && i.event_id).map((i) => String(i.event_id)),
  );
  for (const w of windowRows) {
    if (w.valid) continue;
    if (w.triggers_control === false && !w.reason) continue;
    const eventKey = `${w.detector}:${w.window_name}:${w.slot}`;
    if (invalidWindowKeys.has(eventKey)) continue;
    const existingInvalid = instructions.some(
      (i) => i.status === "invalid" && i.source_channel === w.detector
        && i.window_name === w.window_name && i.source_slot === w.slot,
    );
    if (existingInvalid) continue;
    instructions.push(attachBinding({
      key: `invalid:${eventKey}`,
      control_id: null,
      event_id: null,
      binding_id: null,
      source_event_id: null,
      source_channel: w.detector,
      source_slot: w.slot,
      window_name: w.window_name,
      source_value: null,
      unit: w.unit,
      measured_s: null,
      available_s: null,
      delivered_s: null,
      reason: w.reason || "invalid_window",
      targets_control: Boolean(w.triggers_control),
      status: "invalid",
      kind: "window",
    }));
  }
  instructions.sort((a, b) => (
    (a.source_slot ?? 0) - (b.source_slot ?? 0)
    || (a.target_slot ?? 1e9) - (b.target_slot ?? 1e9)
    || String(a.control_id || a.key || "").localeCompare(String(b.control_id || b.key || ""))
  ));
  const firstEffectiveSlot = instructions
    .filter((item) => item.status === "applied")
    .map((item) => item.target_slot ?? item.applied_slot)
    .filter((v) => v !== null && v !== undefined)
    .reduce((min, v) => (min === null || v < min ? v : min), null);

  // Phase per slot: report phase_by_slot when present, otherwise hold applied
  // increments forward from backend applied controls / frozen inputs.
  const phaseBySlot = new Map();
  if (recompute?.phase_by_slot && typeof recompute.phase_by_slot === "object") {
    for (const [key, value] of Object.entries(recompute.phase_by_slot)) {
      if (!value || typeof value !== "object") continue;
      const slot = numberOrNull(value.slot ?? key);
      if (slot === null) continue;
      phaseBySlot.set(slot, {
        slot,
        phase_increments: { ...(value.phase_increments || {}) },
        applied_control_ids: Array.isArray(value.applied_control_ids) ? value.applied_control_ids.slice() : [],
      });
    }
  } else {
    const maxCandidates = [
      ...windows.map((w) => w.slot),
      ...readouts.map((r) => r.slot),
      ...instructions.flatMap((i) => [i.source_slot, i.target_slot].filter((v) => v !== null && v !== undefined)),
      numberOrNull(eng?.engineering_slot),
      numberOrNull(frozen?.slot),
    ].filter((v) => v !== null && v !== undefined);
    const maxSlot = maxCandidates.length ? Math.max(...maxCandidates) : 0;
    const applied = instructions
      .filter((i) => i.status === "applied" && i.target_slot !== null && i.target_slot !== undefined)
      .slice()
      .sort((a, b) => a.target_slot - b.target_slot);
    const held = {};
    for (let slot = 0; slot <= maxSlot; slot += 1) {
      const appliedIdsAt = [];
      for (const item of applied) {
        if (item.target_slot === slot && item.target_instance && item.target_param && item.value !== null) {
          held[`${item.target_instance}.${item.target_param}`] = item.value;
          appliedIdsAt.push(item.control_id);
        }
      }
      let increments = { ...held };
      if (frozen && numberOrNull(frozen.slot) === slot && frozen.phase_increments) {
        increments = { ...frozen.phase_increments };
      }
      phaseBySlot.set(slot, {
        slot,
        phase_increments: increments,
        applied_control_ids: appliedIdsAt,
      });
    }
    if (frozen && numberOrNull(frozen.slot) !== null && !phaseBySlot.has(numberOrNull(frozen.slot))) {
      phaseBySlot.set(numberOrNull(frozen.slot), {
        slot: numberOrNull(frozen.slot),
        phase_increments: { ...(frozen.phase_increments || {}) },
        applied_control_ids: Array.isArray(frozen.applied_control_ids) ? frozen.applied_control_ids.slice() : [],
      });
    }
  }

  const deliveries = instructions
    .filter((item) => item.source_event_id || item.event_id)
    .map((item) => ({
      event_id: item.event_id || item.source_event_id,
      control_id: item.control_id,
      channel: item.source_channel,
      window_name: item.window_name,
      source_slot: item.source_slot,
      delivered_s: item.delivered_s,
      available_s: item.available_s,
      measured_s: item.measured_s,
      valid: item.status !== "invalid",
      reason: item.reason,
      status: item.status,
    }));

  const slotNumbers = new Set([
    ...windows.map((w) => w.slot),
    ...readouts.map((r) => r.slot),
    ...instructions.map((i) => i.source_slot),
    ...phaseBySlot.keys(),
  ].filter((v) => v !== null && v !== undefined));
  const slots = [...slotNumbers].sort((a, b) => a - b).map((slot) => ({
    slot,
    windows: windows.filter((w) => w.slot === slot),
    deliveries: deliveries.filter((d) => d.source_slot === slot),
    instructions: instructions.filter((i) => i.source_slot === slot),
    phase: phaseBySlot.get(slot) || { slot, phase_increments: {}, applied_control_ids: [] },
    readouts: readouts.filter((r) => r.slot === slot),
  }));

  return {
    periodS: period,
    branch: branch || null,
    commitId: commitId || null,
    slots,
    windows,
    instructions,
    deliveries,
    readouts,
    firstEffectiveSlot,
    hasReport: Boolean(recompute),
    reportId: report?.report_id || null,
    generatedFrom: recompute ? "closed_loop_report" : "branch_status",
  };
}

export function locateTimelineInstruction(timeline, controlId) {
  if (!timeline || !controlId) return null;
  const instruction = (timeline.instructions || []).find(
    (item) => item.control_id === controlId || item.key === controlId,
  );
  if (!instruction) return null;
  const sourceWindow = (timeline.windows || []).find(
    (w) => w.slot === instruction.source_slot
      && w.window_name === instruction.window_name
      && (!instruction.source_channel || w.detector === instruction.source_channel),
  ) || {
    detector: instruction.source_channel || null,
    window_name: instruction.window_name || null,
    slot: instruction.source_slot,
    value: instruction.source_value,
    valid: instruction.status !== "invalid",
    reason: instruction.reason || null,
    unit: instruction.unit,
  };
  const target = {
    instance: instruction.target_instance || instruction.physical_leaf || null,
    param: instruction.target_param,
    target_slot: instruction.target_slot,
    target_device: instruction.target_device || null,
    controller_device: instruction.controller_device || null,
    binding_id: instruction.binding_id || null,
    status: instruction.status,
  };
  return { instruction, sourceWindow, target };
}

function safeReadoutValue(value) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" || typeof value === "boolean" || value === null) return value;
  if (value && typeof value === "object" && "re" in value && "im" in value) {
    return { re: numberOrNull(value.re) ?? 0, im: numberOrNull(value.im) ?? 0 };
  }
  return null;
}

function safeInstruction(item) {
  return {
    control_id: item.control_id ?? null,
    event_id: item.event_id ?? null,
    binding_id: item.binding_id ?? null,
    source_event_id: item.source_event_id ?? null,
    source_channel: item.source_channel ?? null,
    source_slot: item.source_slot ?? null,
    window_name: item.window_name ?? null,
    source_value: item.source_value ?? null,
    gain: item.gain ?? null,
    offset: item.offset ?? null,
    value: item.value ?? null,
    unit: item.unit ?? null,
    policy_version: item.policy_version ?? null,
    computed_s: item.computed_s ?? null,
    available_s: item.available_s ?? null,
    delivered_s: item.delivered_s ?? null,
    earliest_effective_s: item.earliest_effective_s ?? null,
    target_slot: item.target_slot ?? null,
    target_instance: item.target_instance ?? null,
    target_param: item.target_param ?? null,
    target_device: item.target_device ?? null,
    controller_device: item.controller_device ?? null,
    superseded_by: item.superseded_by ?? null,
    applied_slot: item.applied_slot ?? null,
    reason: item.reason ?? null,
    status: item.status ?? null,
  };
}

function safeWindow(item) {
  return {
    detector: item.detector ?? null,
    window_name: item.window_name ?? null,
    slot: item.slot ?? null,
    value: item.value ?? null,
    valid: Boolean(item.valid),
    reason: item.reason ?? null,
    unit: item.unit ?? null,
    triggers_control: Boolean(item.triggers_control),
    start_s: item.start_s ?? null,
    stop_s: item.stop_s ?? null,
    quantized: Boolean(item.quantized),
    exact_analog: item.exact_analog ?? null,
  };
}

function safeDelivery(item) {
  return {
    event_id: item.event_id ?? null,
    control_id: item.control_id ?? null,
    channel: item.channel ?? null,
    window_name: item.window_name ?? null,
    source_slot: item.source_slot ?? null,
    delivered_s: item.delivered_s ?? null,
    available_s: item.available_s ?? null,
    measured_s: item.measured_s ?? null,
    valid: Boolean(item.valid),
    reason: item.reason ?? null,
    status: item.status ?? null,
  };
}

function safeReadout(item) {
  return {
    slot: item.slot ?? null,
    instance: item.instance ?? null,
    port: item.port ?? null,
    value: safeReadoutValue(item.value),
    valid: Boolean(item.valid),
    reason: item.reason ?? null,
    unit: item.unit ?? null,
    measured_s: item.measured_s ?? null,
    available_s: item.available_s ?? null,
    delivered_s: item.delivered_s ?? null,
  };
}

export function signalTimelineExport(timeline, source = {}) {
  if (!timeline) return null;
  const policyVersions = [...new Set(
    (timeline.instructions || []).map((item) => item.policy_version).filter(Boolean),
  )].sort();
  return {
    schema: "signal_timeline_export_v1",
    read_only: true,
    generated_by: "lab-signal-timeline",
    source: {
      experiment_id: source.experiment_id ?? null,
      branch: source.branch ?? timeline.branch ?? null,
      branch_id: source.branch_id ?? null,
      commit_id: source.commit_id ?? timeline.commitId ?? null,
      setting: source.setting ?? null,
      repeat: source.repeat ?? null,
      period_s: source.period_s ?? timeline.periodS ?? null,
      generated_from: timeline.generatedFrom || "branch_status",
      report_id: timeline.reportId ?? null,
    },
    first_effective_slot: timeline.firstEffectiveSlot ?? null,
    policy_versions: policyVersions,
    instructions: (timeline.instructions || []).map(safeInstruction),
    slots: (timeline.slots || []).map((slot) => ({
      slot: slot.slot,
      windows: (slot.windows || []).map(safeWindow),
      deliveries: (slot.deliveries || []).map(safeDelivery),
      instructions: (slot.instructions || []).map(safeInstruction),
      phase: {
        slot: slot.phase?.slot ?? slot.slot,
        phase_increments: { ...(slot.phase?.phase_increments || {}) },
        applied_control_ids: [...(slot.phase?.applied_control_ids || [])],
      },
      readouts: (slot.readouts || []).map(safeReadout),
    })),
  };
}
