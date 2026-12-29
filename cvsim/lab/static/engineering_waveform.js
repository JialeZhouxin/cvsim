/* P5 C2 — pure waveform view model, shared time axis and gap/validity labels.
   Produces plain data and SVG path strings; DOM creation stays in the panel. */
"use strict";

function asList(value) {
  return Array.isArray(value) ? value : [];
}

export function waveformBlocksFrom(list) {
  const out = [];
  for (const item of list || []) {
    if (!item) continue;
    const payload = item.payload ? item.payload : item;
    if (!payload.samples) continue;
    const detector = item.detector || payload.detector || item.channel || payload.channel || "";
    out.push({
      block_id: item.block_id || payload.block_id || `${detector}:slot:${payload.slot}`,
      detector,
      slot: Number(item.slot ?? payload.slot ?? 0),
      commit_id: item.commit_id || null,
      payload,
    });
  }
  return out.sort((a, b) => String(a.detector).localeCompare(String(b.detector)) || a.slot - b.slot);
}

export function waveformDomain(blocks) {
  let min = Infinity;
  let max = -Infinity;
  for (const block of blocks) {
    for (const time of asList(block.payload.samples?.times_s)) {
      const t = Number(time);
      if (!Number.isFinite(t)) continue;
      if (t < min) min = t;
      if (t > max) max = t;
    }
    if (!Number.isFinite(min) && block.payload.window) {
      const [a, b] = block.payload.window;
      min = Math.min(min, Number(a));
      max = Math.max(max, Number(b));
    }
  }
  if (!Number.isFinite(min) || !Number.isFinite(max)) return [0, 1];
  if (max <= min) return [min, min + 1];
  return [min, max];
}

/** Split one block series at missing or saturated samples into drawable segments. */
export function blockSegments(block) {
  const samples = block.payload.samples || {};
  const times = asList(samples.times_s);
  const values = samples.reconstructed_v ?? samples.analog ?? [];
  const missing = asList(samples.missing);
  const saturated = asList(samples.saturated);
  const segments = [];
  const gaps = [];
  const markers = [];
  let current = [];
  let gapStart = null;
  for (let i = 0; i < times.length; i += 1) {
    const t = Number(times[i]);
    const v = values[i];
    const isMissing = Boolean(missing[i]);
    const isSaturated = Boolean(saturated[i]);
    if (isMissing || v === null || v === undefined || !Number.isFinite(Number(v))) {
      if (current.length) {
        segments.push(current);
        current = [];
      }
      if (gapStart === null) gapStart = t;
      continue;
    }
    if (gapStart !== null) {
      gaps.push({ start_s: gapStart, stop_s: t, reason: "missing_sample" });
      gapStart = null;
    }
    if (isSaturated) markers.push({ time_s: t, reason: "saturated", code: samples.codes?.[i] ?? null });
    current.push([t, Number(v)]);
  }
  if (current.length) segments.push(current);
  if (gapStart !== null) {
    const last = Number(times[times.length - 1] ?? gapStart);
    gaps.push({ start_s: gapStart, stop_s: last, reason: "missing_sample" });
  }
  return { segments, gaps, markers };
}

export function codesView(block) {
  const samples = block.payload.samples || {};
  const times = asList(samples.times_s);
  const codes = asList(samples.codes);
  return {
    detector: block.detector,
    slot: block.slot,
    unit: "code",
    quantized: Boolean(block.payload.quantized),
    points: times.map((t, i) => ({
      time_s: Number(t),
      code: codes[i] === null || codes[i] === undefined ? -1 : Number(codes[i]),
      missing: Boolean(samples.missing?.[i]),
      saturated: Boolean(samples.saturated?.[i]),
    })),
  };
}

export function buildWaveformView({ blocks = [], windows = [], visible = null, deliveryLatencyS = 0 } = {}) {
  const normalized = waveformBlocksFrom(blocks);
  const domain = waveformDomain(normalized);
  const series = {};
  for (const block of normalized) {
    const split = blockSegments(block);
    const key = block.detector;
    if (!series[key]) {
      series[key] = {
        detector: key,
        unit: block.payload.unit || "normalized_quadrature",
        quantized: Boolean(block.payload.quantized),
        segments: [],
        gaps: [],
        markers: [],
        blocks: [],
        codes: [],
      };
    }
    const target = series[key];
    target.segments.push(...split.segments);
    target.gaps.push(...split.gaps.map((g) => ({ ...g, slot: block.slot, reason: g.reason })));
    target.markers.push(...split.markers.map((m) => ({ ...m, slot: block.slot })));
    target.blocks.push({
      block_id: block.block_id,
      slot: block.slot,
      valid: Boolean(block.payload.valid),
      reasons: asList(block.payload.reasons),
      delivered_s: block.payload.delivered_s ?? null,
      status: block.payload.valid ? "valid" : (asList(block.payload.reasons)[0] || "invalid"),
    });
    target.codes.push(codesView(block));
  }
  const windowViews = (windows || []).map((w) => {
    const payload = w.payload || w;
    return {
      detector: payload.detector,
      name: payload.name,
      start_s: Number(payload.start_s),
      stop_s: Number(payload.stop_s),
      value: payload.value,
      valid: Boolean(payload.valid),
      reason: payload.reason || (payload.valid ? null : "invalid"),
      quantized: Boolean(payload.quantized),
      exact_analog: Boolean(payload.exact_analog),
      triggers_control: Boolean(payload.triggers_control),
      unit: payload.unit || "normalized_quadrature",
    };
  });
  return {
    domain,
    delivery_latency_s: Number(deliveryLatencyS || 0),
    series,
    windows: windowViews,
    labels: statusLabels({ blocks: normalized, windows: windowViews, visible }),
    visible: visible ? { ...visible } : null,
  };
}

export function timeToX(timeS, domain, width) {
  const [a, b] = domain;
  const span = b - a || 1;
  return ((Number(timeS) - a) / span) * width;
}

export function pathFromSegments(segments, domain, width, height, valueDomain = null) {
  let min = valueDomain ? valueDomain[0] : Infinity;
  let max = valueDomain ? valueDomain[1] : -Infinity;
  if (!valueDomain) {
    for (const seg of segments) {
      for (const [, v] of seg) {
        if (v < min) min = v;
        if (v > max) max = v;
      }
    }
  }
  if (!Number.isFinite(min) || !Number.isFinite(max)) return "";
  if (max === min) {
    min -= 1;
    max += 1;
  }
  const pad = 4;
  const paths = [];
  for (const seg of segments) {
    if (!seg.length) continue;
    const parts = seg.map(([t, v], index) => {
      const x = timeToX(t, domain, width).toFixed(2);
      const y = (pad + (1 - (v - min) / (max - min)) * (height - 2 * pad)).toFixed(2);
      return `${index === 0 ? "M" : "L"}${x} ${y}`;
    });
    paths.push(parts.join(" "));
  }
  return paths.join(" ");
}

export function statusLabels({ blocks = [], windows = [], visible = null } = {}) {
  const labels = [];
  for (const block of blocks) {
    const payload = block.payload || block;
    if (!payload.valid) {
      labels.push({ kind: "undelivered_or_invalid", detector: payload.detector, slot: payload.slot, text: `未交付/无效：${(payload.reasons || ["invalid"]).join(",")}` });
    }
    const split = blockSegments(block);
    if (split.gaps.length) {
      labels.push({ kind: "missing_sample", detector: payload.detector, slot: payload.slot, text: `缺样 ${split.gaps.length} 处` });
    }
    if (split.markers.length) {
      labels.push({ kind: "saturated", detector: payload.detector, slot: payload.slot, text: `饱和 ${split.markers.length} 点` });
    }
  }
  for (const w of windows) {
    const payload = w.payload || w;
    if (!payload.valid) {
      labels.push({ kind: "window_invalid", detector: payload.detector, slot: payload.slot, text: `窗口 ${payload.name || ""} 无效：${payload.reason || "invalid"}` });
    }
  }
  if (visible && visible.status && visible.status !== "available") {
    labels.push({ kind: "posterior_unavailable", detector: "posterior", text: `后验 ${visible.status}:${visible.reason || ""}` });
  }
  return labels;
}

export function posteriorBasis(visible) {
  if (!visible) {
    return {
      status: "not_configured",
      cutoff_s: null,
      reason: "未配置可见后验",
      basis: "线性高斯可见后验未启用",
    };
  }
  return {
    status: visible.status || "unknown",
    cutoff_s: visible.last_available_s ?? null,
    reason: visible.reason || (visible.status === "available" ? "仅使用可用时刻不晚于截止的已交付公开记录" : "后验不可用"),
    basis: "线性高斯可见后验；截止时刻仅吸收已交付公开记录",
    output_ids: visible.output_ids || [],
  };
}

export function waveformSummary(view) {
  if (!view) return "无波形";
  const detectors = Object.keys(view.series || {});
  const points = detectors.reduce((acc, d) => acc + (view.series[d].segments || []).reduce((n, s) => n + s.length, 0), 0);
  const gaps = detectors.reduce((acc, d) => acc + (view.series[d].gaps || []).length, 0);
  const saturated = detectors.reduce((acc, d) => acc + (view.series[d].markers || []).length, 0);
  return `探测器 ${detectors.length} · 采样点 ${points} · 缺样段 ${gaps} · 饱和点 ${saturated} · 窗口 ${view.windows.length}`;
}

export function summarizeSubslotTiming({ deliveredWindow = null, control = null, visible = null } = {}) {
  const win = deliveredWindow || {};
  const ctrl = control || {};
  const vis = visible || {};
  const status = vis.status || "not_configured";
  const reason = status === "available" ? "" : (vis.reason || "");
  return {
    hold: ctrl.hold || "slot_hold",
    measured_s: win.measured_s ?? win.stop_s ?? null,
    delivered_s: ctrl.delivered_s ?? win.available_s ?? null,
    computed_s: ctrl.computed_s ?? null,
    effective_s: ctrl.effective_s ?? ctrl.earliest_effective_s ?? null,
    posterior_status: status,
    posterior_cutoff_s: vis.cutoff_s ?? vis.last_available_s ?? null,
    posterior_reason: reason,
  };
}

export function formatSubslotTimingSummary(timing) {
  if (!timing) return "槽内时序：未启用";
  const ns = (v) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? "-" : `${Number((Number(v) * 1e9).toFixed(3))}ns`);
  const parts = [
    `保持 ${timing.hold || "slot_hold"}`,
    `采样 ${ns(timing.measured_s)}`,
    `交付 ${ns(timing.delivered_s)}`,
    `计算 ${ns(timing.computed_s)}`,
    `生效 ${ns(timing.effective_s)}`,
    `后验 ${timing.posterior_status || "not_configured"}（截止 ${ns(timing.posterior_cutoff_s)}）`,
  ];
  if (timing.posterior_reason) parts.push(`原因：${timing.posterior_reason}`);
  return `槽内时序：${parts.join(" · ")}`;
}
