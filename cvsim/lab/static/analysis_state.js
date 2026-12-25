/* P7A — pure offline analysis state: slot-range validation, unit round-trip,
   stale-response fencing, report flattening, CSV/JSON export and coverage text.
   No DOM, no fetch and no physics: re-windowing is computed by the Lab API. */
"use strict";

export const ANALYSIS_SCHEMA = "analysis_report_export_v1";
export const ANALYSIS_DEFAULT_WINDOW_NS = Object.freeze({ name: "inner", start_ns: 10, stop_ns: 30 });

export function nsToS(ns) { return Number(ns) * 1e-9; }
export function sToNs(s) { return Number(s) * 1e9; }

export function formatNs(seconds, digits = 6) {
  if (seconds === null || seconds === undefined) return "-";
  const value = Number(seconds);
  if (!Number.isFinite(value)) return "-";
  return `${Number((value * 1e9).toFixed(digits))}`;
}

function formatNsPublic(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value)) return "-";
  const ns = value * 1e9;
  const text = String(ns);
  if (text.length <= 16) return text;
  return String(Number(ns.toPrecision(12)));
}

export function parseSlotRange(startText, stopText) {
  const parse = (raw, label) => {
    const text = String(raw ?? "").trim();
    if (!/^\d+$/.test(text)) {
      return { ok: false, error: `${label} 必须是非负整数` };
    }
    const value = Number(text);
    if (!Number.isSafeInteger(value)) return { ok: false, error: `${label} 过大` };
    return { ok: true, value };
  };
  const a = parse(startText, "起始槽");
  if (!a.ok) return a;
  const b = parse(stopText, "结束槽");
  if (!b.ok) return b;
  if (b.value <= a.value) {
    return { ok: false, error: "槽范围是左闭右开 [start, stop)，结束槽必须大于起始槽" };
  }
  return { ok: true, slotStart: a.value, slotStop: b.value };
}

export function parseWindows(rows, periodNs) {
  if (!Array.isArray(rows) || !rows.length) {
    return { ok: false, error: "至少需要一个积分窗", windows: [] };
  }
  const period = Number(periodNs);
  const out = [];
  const seen = new Set();
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i] || {};
    const name = String(row.name ?? `w${i}`).trim();
    if (!name) return { ok: false, error: `窗口 ${i + 1} 名称不能为空`, windows: [] };
    if (seen.has(name)) return { ok: false, error: `窗口名称 ${name} 重复`, windows: [] };
    seen.add(name);
    const startNs = Number(row.start_ns);
    const stopNs = Number(row.stop_ns);
    if (!Number.isFinite(startNs) || !Number.isFinite(stopNs)) {
      return { ok: false, error: `窗口 ${name} 起止必须是有限实数`, windows: [] };
    }
    if (startNs < 0) return { ok: false, error: `窗口 ${name} 起点不能为负`, windows: [] };
    if (Number.isFinite(period) && stopNs > period + 1e-9) {
      return { ok: false, error: `窗口 ${name} 超出槽周期 ${period} ns`, windows: [] };
    }
    if (stopNs <= startNs) {
      return { ok: false, error: `窗口 ${name} 必须满足结束 > 起始`, windows: [] };
    }
    out.push({
      name,
      start_ns: startNs,
      stop_ns: stopNs,
      integration: String(row.integration || "rectangular"),
      start_s: nsToS(startNs),
      stop_s: nsToS(stopNs),
    });
  }
  return { ok: true, windows: out };
}

export function windowsToNs(windows) {
  return (windows || []).map((item) => ({
    name: item.name,
    start_ns: sToNs(item.start_s ?? item.start_ns),
    stop_ns: sToNs(item.stop_s ?? item.stop_ns),
    integration: item.integration || "rectangular",
  }));
}

export function contextKey(ctx) {
  if (!ctx) return "";
  return [
    ctx.experimentId || "",
    ctx.branch || "",
    ctx.commitId || ctx.commit || "",
    ctx.setting || "",
    ctx.repeat ?? "",
  ].join("|");
}

export function createAnalysisView(context = null) {
  const ctx = context || {};
  const detectors = Array.isArray(ctx.detectors) ? ctx.detectors : [];
  return {
    contextKey: contextKey(ctx),
    seq: 0,
    requestContextKey: null,
    pending: false,
    report: null,
    error: null,
    notice: "选择探测器和槽范围后执行离线分析（只读原波形，不推进实验）",
    originalOnly: false,
    staleIgnored: 0,
    detector: ctx.detector && (detectors.length === 0 || detectors.includes(ctx.detector))
      ? ctx.detector
      : (detectors[0] || ctx.detector || ""),
    slotStart: ctx.slotStart ?? 0,
    slotStop: ctx.slotStop ?? 2,
    windows: [{
      name: ANALYSIS_DEFAULT_WINDOW_NS.name,
      start_ns: ANALYSIS_DEFAULT_WINDOW_NS.start_ns,
      stop_ns: ANALYSIS_DEFAULT_WINDOW_NS.stop_ns,
      integration: "rectangular",
    }],
    changeKind: "readout",
    bandwidthMhz: 50,
    resetHistory: false,
    policyTarget: "hd_i.phi",
    policyGain: 3,
    policyOffset: 0,
    policyEffectiveSlot: "",
    policyRandom: "same",
    policyBranchName: "",
    paramInstance: "",
    paramName: "",
    paramValue: "",
    preview: null,
    previewPending: false,
    previewStale: false,
    previewContextKey: null,
    executePending: false,
    executedRequestKey: null,
    execution: null,
    comparison: null,
    childBranch: null,
    childExperiment: null,
    reportList: [],
    selectedReportId: null,
    branchComparison: null,
    branchComparePending: false,
    resultSource: null,
    resultPrevious: false,
    resultEpoch: 0,
  };
}

export function syncAnalysisContext(view, ctx) {
  const key = contextKey(ctx);
  const detectors = Array.isArray(ctx?.detectors) ? ctx.detectors : [];
  if (view.contextKey === key) {
    if (detectors.length && view.detector && !detectors.includes(view.detector)) {
      return {
        ...view,
        detector: detectors[0],
        seq: view.seq + 1,
        pending: false,
        requestContextKey: null,
        report: null,
        comparison: null,
        originalOnly: false,
        error: null,
        preview: null,
        previewPending: false,
        previewStale: false,
        previewContextKey: null,
        executePending: false,
        executedRequestKey: null,
        execution: null,
        childBranch: null,
        childExperiment: null,
        reportList: [],
        selectedReportId: null,
        branchComparison: null,
        branchComparePending: false,
        resultSource: null,
        resultPrevious: false,
        resultEpoch: view.resultEpoch + 1,
        notice: "探测器已变化，旧分析结果、预览与对比已清空；进行中的旧请求响应将被忽略",
      };
    }
    return view;
  }
  const nextDetector = detectors.includes(view.detector) ? view.detector : (detectors[0] || view.detector || "");
  return {
    ...view,
    contextKey: key,
    seq: view.seq + 1,
    pending: false,
    requestContextKey: null,
    report: null,
    error: null,
    originalOnly: false,
    detector: nextDetector,
    preview: null,
    previewPending: false,
    previewStale: false,
    previewContextKey: null,
    executePending: false,
    executedRequestKey: null,
    execution: null,
    comparison: null,
    childBranch: null,
    childExperiment: null,
    reportList: [],
    selectedReportId: null,
    branchComparison: null,
    branchComparePending: false,
    resultSource: null,
    resultPrevious: false,
    resultEpoch: view.resultEpoch + 1,
    notice: "已切换实验、分支或提交，清空旧分析结果；进行中的旧请求响应将被忽略",
  };
}

export function buildAnalysisRequest(view, ctx) {
  if (!ctx?.experimentId || !ctx?.branch) {
    return { ok: false, error: "请先选择持久实验和分支" };
  }
  if (!view.detector) return { ok: false, error: "请选择探测器" };
  const range = parseSlotRange(view.slotStart, view.slotStop);
  if (!range.ok) return { ok: false, error: range.error };
  const periodNs = Number(ctx.periodS ? sToNs(ctx.periodS) : 40);
  const windows = parseWindows(view.windows, periodNs);
  if (!windows.ok) return { ok: false, error: windows.error };
  return {
    ok: true,
    path: `/network/experiments/${encodeURIComponent(ctx.experimentId)}/branches/${encodeURIComponent(ctx.branch)}/analysis/windows`,
    body: {
      detector: view.detector,
      slot_start: range.slotStart,
      slot_stop: range.slotStop,
      setting: ctx.setting || undefined,
      repeat: ctx.repeat,
      commit_id: ctx.commitId || undefined,
      windows: windows.windows.map((item) => ({
        name: item.name,
        start_s: item.start_s,
        stop_s: item.stop_s,
        integration: item.integration,
      })),
    },
    request: {
      experimentId: ctx.experimentId,
      branch: ctx.branch,
      commitId: ctx.commitId || null,
      detector: view.detector,
      slotStart: range.slotStart,
      slotStop: range.slotStop,
      setting: ctx.setting || "default",
      periodS: ctx.periodS || 40e-9,
      windows: windows.windows,
    },
  };
}

export function beginRequest(view, ctx) {
  const seq = view.seq + 1;
  const resultEpoch = view.resultEpoch + 1;
  const cleared = replaceDisplayedResult(view, null);
  return {
    view: {
      ...cleared,
      seq,
      resultEpoch,
      pending: true,
      requestContextKey: contextKey(ctx),
      previewPending: false,
      previewContextKey: null,
      error: null,
      notice: "正在读取已提交波形并重提积分窗（只读）…",
    },
    token: { seq, resultEpoch, contextKey: contextKey(ctx), requestContextKey: contextKey(ctx) },
  };
}

function ignoredResponse(view, token, kind) {
  const justSwitched = token && token.contextKey !== view.contextKey
    && view.resultEpoch === token.resultEpoch + 1 && !view.error && !view.branchComparePending;
  return {
    accepted: false,
    late: true,
    view: {
      ...view,
      staleIgnored: view.staleIgnored + 1,
      ...(justSwitched ? { notice: `忽略迟到的旧分支/旧${kind}响应，当前选择未被覆盖` } : {}),
    },
  };
}

export function validReportBody(report) {
  const records = (items) => Array.isArray(items) && items.every(isPlainObject);
  return isPlainObject(report)
    && records(report.rows)
    && report.rows.every((row) => records(row.windows))
    && (report.windows == null || records(report.windows))
    && (report.missing == null || records(report.missing))
    && (report.comparison == null || (isPlainObject(report.comparison)
      && (report.comparison.rows == null || records(report.comparison.rows))));
}

export function acceptAnalysisResponse(view, token, result) {
  if (
    !token
    || token.seq !== view.seq
    || token.contextKey !== view.contextKey
    || view.requestContextKey !== token.contextKey
    || token.resultEpoch !== view.resultEpoch
  ) {
    return ignoredResponse(view, token, "请求");
  }
  if (!result?.ok) {
    const detail = result?.body?.detail;
    const text = detail && typeof detail === "object"
      ? `${detail.code || "error"}：${detail.message || JSON.stringify(detail)}`
      : (typeof detail === "string" ? detail : `HTTP ${result?.status ?? "?"}`);
    return {
      accepted: false,
      late: false,
      view: { ...view, pending: false, requestContextKey: null, error: text, notice: `离线分析失败：${text}` },
    };
  }
  const report = result.body;
  if (!validReportBody(report) || !nonEmptyString(report.report_id)) {
    const text = "响应缺少有效报告";
    return {
      accepted: false,
      late: false,
      view: { ...view, pending: false, requestContextKey: null, error: text, notice: `离线分析失败：${text}` },
    };
  }
  const missingCount = Array.isArray(report?.missing) ? report.missing.length : 0;
  const displayed = replaceDisplayedResult(
    { ...view, pending: false, requestContextKey: null },
    {
      source: "offline",
      report,
      selectedReportId: null,
      comparison: report.comparison ?? null,
      execution: null,
      childBranch: null,
      childExperiment: null,
      previous: false,
    },
  );
  return {
    accepted: true,
    late: false,
    view: {
      ...displayed,
      resultEpoch: view.resultEpoch + 1,
      error: null,
      notice: `离线分析完成：${flattenReportRows(report).length} 行，缺失槽 ${missingCount}，报告 ${String(report?.report_id || "").slice(0, 8)}`,
    },
  };
}

export function flattenReportRows(report) {
  const out = [];
  for (const row of report?.rows || []) {
    const source = row.source || {};
    for (const item of row.windows || []) {
      out.push({
        detector: row.detector,
        setting: row.setting,
        repeat: row.repeat,
        slot: Number(row.slot),
        commit_id: source.commit_id || null,
        block_id: source.block_id || null,
        window: item.name,
        start_s: item.start_s,
        stop_s: item.stop_s,
        start_ns: sToNs(item.start_s),
        stop_ns: sToNs(item.stop_s),
        unit: item.unit || null,
        original: item.original ?? null,
        original_valid: Boolean(item.original_valid),
        original_reason: item.original_reason || null,
        new_value: item.new ?? null,
        new_valid: Boolean(item.new_valid),
        new_reason: item.new_reason || null,
        difference: item.difference ?? null,
        difference_reason: item.difference_reason || null,
        quantized: item.quantized ?? null,
        exact_analog: item.exact_analog ?? null,
        calibration_version: item.calibration_version || row.calibration_version || null,
      });
    }
  }
  return out;
}

export function reportTableStats(report) {
  const rows = flattenReportRows(report);
  let validCount = 0;
  const excludedReasons = {};
  let compared = 0;
  for (const row of rows) {
    if (row.new_valid && row.new_value !== null) validCount += 1;
    else {
      const reason = row.new_reason || "invalid";
      excludedReasons[reason] = (excludedReasons[reason] || 0) + 1;
    }
    if (row.difference !== null) compared += 1;
  }
  const missingReasons = {};
  for (const item of report?.missing || []) {
    const reason = String(item.reason || "missing");
    missingReasons[reason] = (missingReasons[reason] || 0) + 1;
  }
  return {
    rows: rows.length,
    validCount,
    excludedCount: rows.length - validCount,
    excludedReasons,
    compared,
    missingReasons,
    coverageComplete: (report?.missing || []).length === 0,
  };
}

export function formatValue(value, digits = 9) {
  if (value === null || value === undefined) return "-";
  const number = Number(value);
  if (!Number.isFinite(number)) return "-";
  return Number(number.toPrecision(digits)).toString();
}

export function formatDifference(row) {
  if (row.difference === null || row.difference === undefined) {
    return row.difference_reason ? `不可比（${row.difference_reason}）` : "-";
  }
  return formatValue(row.difference);
}

export function validityText(row) {
  if (row.new_valid && row.original_valid && row.difference !== null) return "有效/可比";
  const reasons = [];
  if (!row.new_valid) reasons.push(row.new_reason || "new_invalid");
  if (!row.original_valid) reasons.push(row.original_reason || "original_missing");
  if (row.difference_reason && !reasons.includes(row.difference_reason)) reasons.push(row.difference_reason);
  return reasons.length ? `排除：${reasons.join("、")}` : "有效";
}

export function coverageSummary(report) {
  if (!report) return { text: "尚未读取来源覆盖", missing: [] };
  const missing = Array.isArray(report.missing) ? report.missing : [];
  const source = report.source || {};
  const coverage = source.coverage || {};
  const slots = Object.keys(coverage).map(Number).sort((a, b) => a - b);
  const available = slots.filter((slot) => coverage[slot]?.status === "available");
  const missingText = missing.length
    ? missing.map((m) => `槽 ${m.slot}：${m.reason}`).join("；")
    : "无缺失";
  const text = [
    `来源提交 ${String(source.commit_id || "").slice(0, 12)} · 分支 ${source.branch || "-"} · 设置 ${source.setting || "-"} · 轮次 ${source.repeat ?? 0}`,
    `槽范围 [${source.slot_start}, ${source.slot_stop}) · 物理时间 ${formatNs(Number(source.slot_start) * Number(source.slot_period_s || 0))}..${formatNs(Number(source.slot_stop) * Number(source.slot_period_s || 0))} ns`,
    `波形覆盖 ${available.length}/${slots.length} 槽 · 截断 ${source.truncated ? "是" : "否"} · ${missingText}`,
  ].join("\n");
  return { text, missing, availableSlots: available, missingSlots: slots.filter((s) => coverage[s]?.status !== "available") };
}

export function selectionSummary(view, ctx) {
  if (!ctx?.experimentId) return "尚未选择持久实验；请先在上方创建或选择实验与分支";
  const periodS = Number(ctx.periodS || 40e-9);
  const range = parseSlotRange(view.slotStart, view.slotStop);
  const rangeText = range.ok
    ? `槽 [${range.slotStart}, ${range.slotStop}) · 物理时间 ${formatNs(range.slotStart * periodS)}..${formatNs(range.slotStop * periodS)} ns`
    : `槽范围无效：${range.error}`;
  const commit = ctx.commitId ? String(ctx.commitId).slice(0, 12) : "（尚无提交）";
  return `实验 ${ctx.experimentId} · 分支 ${ctx.branch || "-"} · 提交 ${commit} · 设置 ${ctx.setting || "default"} · 探测器 ${view.detector || "-"} · ${rangeText}`;
}

export function buildRecomputeChange(view, ctx = {}) {
  const kind = String(view?.changeKind || "readout");
  if (kind === "window") {
    const channel = String(view?.detector || "").trim();
    if (!channel) return { ok: false, error: "控制窗变更需要选择接收链通道" };
    const periodNs = Number(ctx?.periodS ? ctx.periodS * 1e9 : 40);
    const parsed = parseWindows(view?.windows, periodNs);
    if (!parsed.ok) return { ok: false, error: parsed.error };
    const windows = parsed.windows.map((item) => ({
      name: item.name,
      start_s: item.start_s,
      stop_s: item.stop_s,
      integration: item.integration,
    }));
    return {
      ok: true,
      change: { kind: "window", channel, windows },
      summary: `控制窗变更（${channel}）：${windows.map((w) => `${w.name}[${formatNsPublic(w.start_s)}..${formatNsPublic(w.stop_s)}ns]`).join("、")}`,
    };
  }
  if (kind === "readout") {
    if (!view.detector) return { ok: false, error: "接收链变更需要选择探测器" };
    const mhz = Number(view.bandwidthMhz);
    if (!Number.isFinite(mhz) || mhz <= 0) {
      return { ok: false, error: "带宽必须是有限正数（MHz）" };
    }
    const patch = { bandwidth_hz: mhz * 1e6 };
    if (view.resetHistory) patch.reset_history = true;
    return {
      ok: true,
      change: { kind: "readout", channel: view.detector, patch },
      summary: `接收链 ${view.detector} 带宽 ${mhz} MHz${view.resetHistory ? " · 显式复位滤波尾部" : ""}`,
    };
  }
  if (kind === "policy") {
    const target = String(view.policyTarget || "").trim();
    if (!target || !target.includes(".")) {
      return { ok: false, error: "未来控制目标必须是 instance.param" };
    }
    const gain = Number(view.policyGain);
    const offset = view.policyOffset === "" ? 0 : Number(view.policyOffset);
    if (!Number.isFinite(gain) || !Number.isFinite(offset)) {
      return { ok: false, error: "控制增益与偏置必须是有限实数" };
    }
    const randomPolicy = String(view.policyRandom || "same");
    if (!["same", "paired", "independent"].includes(randomPolicy)) {
      return { ok: false, error: "随机策略只能是 same、paired 或 independent" };
    }
    const change = {
      kind: "policy",
      policy_patch: { controls: { [target]: { gain, offset } } },
      random_policy: randomPolicy,
    };
    const rawSlot = String(view.policyEffectiveSlot ?? "").trim();
    if (rawSlot !== "") {
      if (!/^\d+$/.test(rawSlot)) {
        return { ok: false, error: "生效槽必须是非负整数，留空表示下一个未执行槽" };
      }
      change.effective_from_slot = Number(rawSlot);
    }
    if (String(view.policyBranchName || "").trim()) {
      change.branch_name = String(view.policyBranchName).trim();
    }
    return {
      ok: true,
      change,
      summary: `未来控制 ${target} 增益 ${gain} 偏置 ${offset} · 随机策略 ${randomPolicy}${rawSlot !== "" ? ` · 生效槽 ${rawSlot}` : " · 生效槽为下一个未执行槽"}`,
    };
  }
  if (kind === "parameter") {
    const instance = String(view.paramInstance || "").trim();
    const param = String(view.paramName || "").trim();
    if (!instance || !param) {
      return { ok: false, error: "参数变更需要实例与参数名" };
    }
    const raw = String(view.paramValue ?? "").trim();
    if (!raw) return { ok: false, error: "参数变更需要参数值" };
    let value;
    try {
      value = JSON.parse(raw);
    } catch {
      value = raw;
    }
    return {
      ok: true,
      change: {
        kind: "parameter",
        instance,
        param,
        value,
        effective_from_slot: 0,
      },
      summary: `冻结设计参数 ${instance}.${param} → ${raw}（新建带父来源的独立实验）`,
    };
  }
  return { ok: false, error: `不支持的重算变更类型 ${kind}` };
}

export function buildPreviewRequest(view, ctx, change) {
  if (!ctx?.experimentId || !ctx?.branch || !ctx?.commitId) {
    return { ok: false, error: "请先选择有提交的持久实验与分支" };
  }
  const range = parseSlotRange(view.slotStart, view.slotStop);
  if (!range.ok) return { ok: false, error: range.error };
  if (!change || typeof change !== "object") {
    return { ok: false, error: "缺少重算变更" };
  }
  const source = {
    detector: view.detector || undefined,
    slot_start: range.slotStart,
    slot_stop: range.slotStop,
    setting: ctx.setting || undefined,
    repeat: ctx.repeat,
    commit_id: ctx.commitId,
  };
  if (!source.detector) delete source.detector;
  return {
    ok: true,
    path: `/network/experiments/${encodeURIComponent(ctx.experimentId)}/branches/${encodeURIComponent(ctx.branch)}/recompute/preview`,
    body: { ...source, change },
    source,
  };
}

export function beginPreview(view, ctx) {
  const seq = view.seq + 1;
  const resultEpoch = view.resultEpoch + 1;
  const hasDisplayedRecompute = view.resultSource === "recompute"
    && Boolean(view.report || view.execution || view.childBranch || view.childExperiment);
  return {
    view: {
      ...view,
      seq,
      resultEpoch,
      pending: false,
      requestContextKey: null,
      previewPending: true,
      branchComparePending: false,
      previewContextKey: contextKey(ctx),
      previewStale: false,
      resultPrevious: hasDisplayedRecompute ? true : view.resultPrevious,
      error: null,
      notice: "正在计算重算预览（只读，不推进物理）…",
    },
    token: { seq, resultEpoch, contextKey: contextKey(ctx), kind: "preview" },
  };
}

function detailText(result) {
  const detail = result?.body?.detail;
  if (detail && typeof detail === "object") {
    return {
      code: detail.code || "error",
      text: `${detail.code || "error"}：${detail.message || JSON.stringify(detail)}`,
    };
  }
  if (typeof detail === "string") return { code: "error", text: detail };
  return { code: "error", text: `HTTP ${result?.status ?? "?"}` };
}

export function previewPosition(preview) {
  const plan = preview && typeof preview === "object" ? preview : {};
  const summary =
    plan.change_summary && typeof plan.change_summary === "object"
      ? plan.change_summary
      : {};
  const feedback =
    plan.feedback && typeof plan.feedback === "object" ? plan.feedback : {};
  const selectionRange = Array.isArray(plan.selection_range)
    ? plan.selection_range
    : Array.isArray(summary.selection_range)
      ? summary.selection_range
      : Array.isArray(plan.slot_range)
        ? plan.slot_range
        : null;
  const displayRange = Array.isArray(plan.display_range)
    ? plan.display_range
    : Array.isArray(plan.slot_range)
      ? plan.slot_range
      : selectionRange;
  const scope =
    summary.selection_scope ||
    feedback.selection_scope ||
    (plan.category === "policy" ? "future_policy" : "full");
  let note = "";
  if (plan.preview_kind === "feedback_resim" && plan.category !== "policy") {
    note = "冻结配置变更自槽 0 生效并完整重算；选区只限制结果显示";
  } else if (plan.category === "policy") {
    note = "未来策略从生效槽起作用于后续生成的新指令；已排队指令保持不变";
  }
  return {
    selectionRange,
    displayRange,
    effectiveFromSlot: plan.effective_from_slot ?? summary.effective_from_slot ?? null,
    modelEffectiveSlot: plan.model_effective_slot ?? summary.model_effective_slot ?? null,
    recomputedFromSlot: plan.recomputed_from_slot ?? summary.recomputed_from_slot ?? null,
    firstAffectedSlot: plan.first_affected_slot ?? null,
    selectionScope: scope,
    note,
  };
}

export function acceptPreviewResponse(view, token, result) {
  if (
    !token
    || token.seq !== view.seq
    || token.contextKey !== view.contextKey
    || view.previewContextKey !== token.contextKey
    || token.resultEpoch !== view.resultEpoch
  ) {
    return ignoredResponse(view, token, "预览");
  }
  if (!result?.ok) {
    const detail = detailText(result);
    return {
      accepted: false,
      late: false,
      view: {
        ...view,
        previewPending: false,
        previewContextKey: null,
        preview: null,
        previewStale: false,
        error: detail.text,
        notice: `重算预览失败：${detail.text}`,
      },
    };
  }
  const preview = result.body || {};
  const execution = preview.execution || "-";
  const fallback = preview.fallback_reason ? ` · 回退原因 ${preview.fallback_reason}` : "";
  const position = previewPosition(preview);
  const selectionText = position.selectionRange
    ? `[${position.selectionRange.join(", ")})`
    : "-";
  const displayText = position.displayRange
    ? `[${position.displayRange.join(", ")})`
    : "-";
  const hasDisplayedRecompute = view.resultSource === "recompute"
    && Boolean(view.report || view.execution || view.childBranch || view.childExperiment);
  return {
    accepted: true,
    late: false,
    view: {
      ...view,
      previewPending: false,
      previewContextKey: null,
      preview,
      previewStale: false,
      resultPrevious: hasDisplayedRecompute ? true : view.resultPrevious,
      error: null,
      notice: `预览完成：${preview.category || "-"}/${preview.operation || "-"}/${execution} · 选区 ${selectionText} · 显示区间 ${displayText} · 配置生效槽 ${position.effectiveFromSlot ?? "-"} · 模型生效槽 ${position.modelEffectiveSlot ?? "-"} · 重算起点槽 ${position.recomputedFromSlot ?? "-"} · 首个可能受影响槽 ${position.firstAffectedSlot ?? "-"} · 历史起点槽 ${preview.history_start_slot ?? "-"} · 检查点 ${preview.checkpoint_slot ?? "-"}${position.note ? ` · ${position.note}` : ""}${fallback}`,
    },
  };
}

export const EXECUTE_COMPLETED_NOTICE = "本次重算已完成。修改参数并重新预览后可再次执行。";

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function nonEmptyString(value) {
  return typeof value === "string" && value.length > 0;
}

function hasStructuredDetail(result) {
  if (!isPlainObject(result?.body)) return false;
  const detail = result.body.detail;
  if (typeof detail === "string") return detail.trim().length > 0;
  if (Array.isArray(detail)) return detail.length > 0;
  return isPlainObject(detail) && Object.keys(detail).length > 0;
}

function classifyRejectedOrUnknown(result) {
  const status = typeof result?.status === "number" ? result.status : 0;
  const network = Boolean(result?.network) || status === 0;
  if (
    result?.ok === false
    && !network
    && status >= 400
    && status < 500
    && hasStructuredDetail(result)
  ) {
    const detail = result.body.detail;
    const code = isPlainObject(detail) && nonEmptyString(detail.code)
      ? detail.code
      : `http_${status}`;
    return { kind: "rejected", reason: code };
  }
  return { kind: "unknown", reason: network ? "network_error" : `http_${status}` };
}

function validateCompletedReceipt(receipt, commandId, change, preview) {
  if (!isPlainObject(receipt)) return { kind: "unknown", reason: "empty_body" };
  if (!nonEmptyString(commandId)) return { kind: "unknown", reason: "missing_command_id" };
  if (!nonEmptyString(receipt.command_id)) {
    return { kind: "unknown", reason: "missing_receipt_command_id" };
  }
  if (receipt.command_id !== commandId) {
    return { kind: "unknown", reason: "command_id_mismatch" };
  }
  if (receipt.status !== "completed") {
    return { kind: "unknown", reason: `status_${receipt.status || "missing"}` };
  }
  const detail = receipt.detail;
  if (!isPlainObject(detail)) return { kind: "unknown", reason: "missing_detail" };
  const changeKind = change?.kind;
  if (changeKind === "policy") {
    const branch = detail.branch;
    if (
      isPlainObject(branch)
      && nonEmptyString(branch.branch)
      && nonEmptyString(branch.branch_id)
    ) {
      return { kind: "success", reason: "completed" };
    }
    return { kind: "unknown", reason: "missing_branch" };
  }
  if (changeKind === "parameter") {
    if (nonEmptyString(detail.new_experiment_id)) {
      return { kind: "success", reason: "completed" };
    }
    return { kind: "unknown", reason: "missing_derived_experiment" };
  }
  // Readout and offline/window changes (including feedback_resim) require a
  // report whose id and command binding agree with the sent command.
  const report = detail.report;
  if (!isPlainObject(report)) return { kind: "unknown", reason: "missing_report" };
  if (!nonEmptyString(detail.report_id)) {
    return { kind: "unknown", reason: "missing_report_id" };
  }
  if (report.report_id !== detail.report_id) {
    return { kind: "unknown", reason: "report_id_mismatch" };
  }
  if (!validReportBody(report)) return { kind: "unknown", reason: "invalid_report" };
  if (
    isPlainObject(report.execution)
    && "command_id" in report.execution
    && report.execution.command_id !== commandId
  ) {
    return { kind: "unknown", reason: "report_command_id_mismatch" };
  }
  const feedback = preview?.preview_kind === "feedback_resim"
    || preview?.execution === "feedback_resim";
  if (feedback && !nonEmptyString(detail.new_experiment_id)) {
    return { kind: "unknown", reason: "missing_derived_experiment" };
  }
  return { kind: "success", reason: "completed" };
}

export function classifyExecuteResult(result, commandId, change, preview) {
  if (!isPlainObject(result)) return { kind: "unknown", reason: "missing_response" };
  if (result.ok !== true) return classifyRejectedOrUnknown(result);
  const status = typeof result.status === "number" ? result.status : 0;
  if (status === 202) return { kind: "unknown", reason: "http_202_incomplete" };
  if (status < 200 || status >= 300) {
    return { kind: "unknown", reason: `http_${status}` };
  }
  return validateCompletedReceipt(result.body, commandId, change, preview);
}

function canonicalJsonValue(value) {
  if (Array.isArray(value)) return value.map((item) => canonicalJsonValue(item));
  if (value && typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort()) {
      if (value[key] === undefined) continue;
      out[key] = canonicalJsonValue(value[key]);
    }
    return out;
  }
  return value;
}

function executeRequestParts(view, ctx, change, source = null) {
  const src = source || {
    detector: view?.detector || undefined,
    slot_start: Number(view?.slotStart),
    slot_stop: Number(view?.slotStop),
    setting: ctx?.setting || undefined,
    repeat: ctx?.repeat,
    commit_id: ctx?.commitId,
  };
  if (!src.detector) delete src.detector;
  const body = {
    op: "recompute",
    change: change ?? null,
    source: src,
    preview_digest: view?.preview?.preview_digest ?? null,
    expected_head: {
      commit_id: ctx?.commitId ?? null,
      version: Number(ctx?.version ?? 0),
      cursor: ctx?.cursor ?? null,
    },
  };
  if (change?.branch_name) body.branch_name = change.branch_name;
  const path = `/network/experiments/${encodeURIComponent(ctx?.experimentId ?? "")}/branches/${encodeURIComponent(ctx?.branch ?? "")}/recompute/execute`;
  return { path, body };
}

export function executeRequestKey(view, change, ctx = {}) {
  const parts = executeRequestParts(view, ctx, change);
  return JSON.stringify(canonicalJsonValue(parts));
}

export function resolveExecuteCommand(view, ctx, change, pendingExecute, allocateCommandId) {
  const key = executeRequestKey(view, change, ctx);
  if (view?.executedRequestKey && view.executedRequestKey === key) {
    return {
      ok: false,
      key,
      pendingExecute,
      error: EXECUTE_COMPLETED_NOTICE,
    };
  }
  if (pendingExecute && pendingExecute.key === key && pendingExecute.commandId) {
    return { ok: true, key, pendingExecute };
  }
  const commandId = typeof allocateCommandId === "function" ? allocateCommandId() : null;
  if (!commandId) return { ok: false, key, pendingExecute, error: "缺少命令标识" };
  return { ok: true, key, pendingExecute: { key, commandId } };
}

export function buildExecuteCommand(view, ctx, change, commandId, source = null) {
  if (!view?.preview?.preview_digest) {
    return { ok: false, error: "请先执行重算预览，再执行重算" };
  }
  if (view.previewStale) {
    return { ok: false, error: "预览已过期，请重新预览后再执行" };
  }
  if (view.executedRequestKey && view.executedRequestKey === executeRequestKey(view, change, ctx)) {
    return { ok: false, error: EXECUTE_COMPLETED_NOTICE };
  }
  if (!ctx?.experimentId || !ctx?.branch || !ctx?.commitId) {
    return { ok: false, error: "请先选择持久实验与分支" };
  }
  if (!ctx.cursor || typeof ctx.cursor !== "object") {
    return { ok: false, error: "缺少当前分支游标，无法校验执行位置" };
  }
  if (!commandId) return { ok: false, error: "缺少命令标识" };
  const parts = executeRequestParts(view, ctx, change, source);
  return {
    ok: true,
    path: parts.path,
    body: {
      command_id: String(commandId),
      ...parts.body,
    },
  };
}

export function beginExecute(view, ctx, requestKey = null) {
  const seq = view.seq + 1;
  const resultEpoch = view.resultEpoch + 1;
  const cleared = replaceDisplayedResult(view, null);
  return {
    view: {
      ...cleared,
      seq,
      resultEpoch,
      executePending: true,
      pending: false,
      requestContextKey: contextKey(ctx),
      previewPending: false,
      previewContextKey: null,
      error: null,
      notice: "正在执行重算（策略变更写子分支，冻结配置新建带父来源实验）…",
    },
    token: {
      seq,
      resultEpoch,
      contextKey: contextKey(ctx),
      requestContextKey: contextKey(ctx),
      kind: "execute",
      requestKey,
    },
  };
}

export function replaceDisplayedResult(view, result) {
  if (!result) {
    return {
      ...view,
      resultSource: null,
      resultPrevious: false,
      executePending: false,
      execution: null,
      executedRequestKey: null,
      report: null,
      selectedReportId: null,
      comparison: null,
      childBranch: null,
      childExperiment: null,
      originalOnly: false,
      branchComparison: null,
      branchComparePending: false,
    };
  }
  const source = result.source || null;
  const report = isPlainObject(result.report) ? result.report : null;
  const execution = source === "recompute" ? (result.execution || null) : null;
  const childBranch = source === "recompute" && isPlainObject(result.childBranch) ? result.childBranch : null;
  const childExperiment = source === "recompute" && isPlainObject(result.childExperiment)
    ? result.childExperiment
    : null;
  let comparison = null;
  if (source === "recompute") {
    comparison = result.comparison ?? report?.comparison ?? null;
  } else if (report) {
    comparison = report.comparison ?? null;
  }
  let selectedReportId = null;
  if (source === "recompute" || source === "history") {
    selectedReportId = result.selectedReportId ?? report?.report_id ?? null;
  }
  return {
    ...view,
    resultSource: source,
    resultPrevious: Boolean(result.previous),
    execution,
    executedRequestKey: source === "recompute"
      ? (result.requestKey ?? view.executedRequestKey ?? null)
      : null,
    report,
    selectedReportId,
    comparison,
    childBranch,
    childExperiment,
    originalOnly: false,
    branchComparison: null,
    branchComparePending: false,
    error: null,
  };
}

export function applyCompletedReceipt(view, requestKey, receipt) {
  const safeReceipt = isPlainObject(receipt) ? receipt : {};
  const detail = isPlainObject(safeReceipt.detail) ? safeReceipt.detail : {};
  const report = isPlainObject(detail.report) ? detail.report : null;
  const comparison = detail.comparison || report?.comparison || null;
  const childBranch = isPlainObject(detail.branch) ? detail.branch : null;
  const childExperiment = detail.new_experiment_id
    ? { new_experiment_id: detail.new_experiment_id, parent: detail.parent || null }
    : null;
  let notice;
  if (report) {
    notice = `${EXECUTE_COMPLETED_NOTICE}报告 ${String(detail.report_id || report.report_id || "").slice(0, 8)} · 类别 ${detail.category || report?.recompute?.execution || "-"} · 原实验未改`;
  } else if (childBranch) {
    notice = `${EXECUTE_COMPLETED_NOTICE}已创建子分支 ${childBranch.branch}（${childBranch.branch_id}）；可在实验面板切换到该分支运行、暂停并对比`;
  } else if (childExperiment) {
    notice = `${EXECUTE_COMPLETED_NOTICE}已新建带父来源的实验 ${childExperiment.new_experiment_id}；原实验保持不变`;
  } else {
    notice = `${EXECUTE_COMPLETED_NOTICE}命令 ${safeReceipt.command_id || ""}`;
  }
  const displayed = replaceDisplayedResult(view, {
    source: "recompute",
    report,
    selectedReportId: report?.report_id || null,
    comparison,
    execution: safeReceipt,
    childBranch,
    childExperiment,
    previous: false,
    requestKey: requestKey || view.executedRequestKey || null,
  });
  return {
    ...displayed,
    resultEpoch: view.resultEpoch + 1,
    executePending: false,
    requestContextKey: null,
    previewStale: false,
    error: null,
    notice,
  };
}

export function acceptExecuteResponse(view, token, result) {
  if (
    !token
    || token.seq !== view.seq
    || token.contextKey !== view.contextKey
    || view.requestContextKey !== token.contextKey
    || token.resultEpoch !== view.resultEpoch
  ) {
    return {
      accepted: false,
      late: true,
      view: {
        ...view,
        staleIgnored: view.staleIgnored + 1,
      },
    };
  }
  if (!result?.ok) {
    const detail = detailText(result);
    const classified = classifyRejectedOrUnknown(result);
    const rejected = classified.kind === "rejected";
    const conflict = detail.code === "stale_preview" || detail.code === "head_conflict";
    return {
      accepted: false,
      late: false,
      view: {
        ...view,
        executePending: false,
        requestContextKey: null,
        previewStale: rejected ? true : view.previewStale,
        error: detail.text,
        notice: rejected
          ? (conflict
            ? `执行冲突（预览已过期或分支版本已前进）：${detail.text}；请重新预览`
            : `执行被拒绝：${detail.text}；请重新预览`)
          : `暂时无法确认重算结果：${detail.text}；可手动重试`,
      },
    };
  }
  return {
    accepted: true,
    late: false,
    view: applyCompletedReceipt(view, token.requestKey, result.body),
  };
}

export function comparisonRows(comparison) {
  return (comparison?.rows || []).map((row) => ({
    setting: row.key?.setting ?? row.setting ?? null,
    repeat: row.key?.repeat ?? row.repeat ?? 0,
    channel: row.channel ?? row.key?.channel ?? null,
    slot: Number(row.slot ?? row.key?.slot ?? 0),
    window: row.window?.name ?? row.key?.window ?? null,
    start_ns: sToNs(row.window?.start_s ?? 0),
    stop_ns: sToNs(row.window?.stop_s ?? 0),
    unit: row.left?.unit || row.right?.unit || null,
    left: row.left?.value ?? null,
    left_valid: Boolean(row.left?.valid),
    left_reason: row.left?.reason || null,
    right: row.right?.value ?? null,
    right_valid: Boolean(row.right?.valid),
    right_reason: row.right?.reason || null,
    difference: row.difference ?? null,
    difference_reason: row.difference_reason || null,
    paired: Boolean(row.paired),
    left_calibration: row.left?.calibration_version || null,
    right_calibration: row.right?.calibration_version || null,
    left_plane: row.left?.reference_plane || null,
    right_plane: row.right?.reference_plane || null,
  }));
}

export function comparisonSummaryText(comparison) {
  if (!comparison) return "尚无比对结果";
  const summary = comparison.summary || {};
  const pairing = comparison.pairing || {};
  const left = summary.left || {};
  const right = summary.right || {};
  const first = summary.first_divergence;
  const fallback = summary.fallback_position || {};
  const actualDiff = fallback.first_actual_difference || {};
  const controlDiff = actualDiff.control || null;
  const phaseSlot = actualDiff.phase?.slot ?? fallback.first_different_phase_slot;
  const measurementSlot = actualDiff.measurement?.slot ?? fallback.first_optical_difference_slot;
  const controlText = controlDiff
    ? `首次指令差异：发令槽 ${controlDiff.issuance_slot ?? controlDiff.slot ?? "-"} · 目标槽 ${controlDiff.target_slot ?? "-"} · ${controlDiff.target || "-"} · 原 ${formatValue(controlDiff.original)} / 新 ${formatValue(controlDiff.new)}${controlDiff.still_in_flight ? " · 仍在途" : ""}`
    : "首次指令差异：无";
  const lines = [
    `配对依据：${comparison.paired ? "可配对" : "独立/不可配对"} · ${pairing.reason || "-"}`,
    comparison.paired
      ? `左 ${left.valid ?? 0}/${left.rows ?? 0} 有效 · 右 ${right.valid ?? 0}/${right.rows ?? 0} 有效 · 可比对 ${summary.paired_valid ?? 0} · 平均差 ${formatValue(summary.mean_difference)} · 最大绝对差 ${formatValue(summary.max_abs_difference)}`
      : `独立轨迹仅分别统计：左均值 ${formatValue(left.mean)}（${left.valid ?? 0} 个）· 右均值 ${formatValue(right.mean)}（${right.valid ?? 0} 个）；不计算逐样本差值`,
    first
      ? `首次分歧：槽 ${first.slot} · ${first.channel || "-"} · 窗口 ${first.window || "-"} · 左 ${formatValue(first.left)} / 右 ${formatValue(first.right)}${first.time_s !== null && first.time_s !== undefined ? ` · ${formatNs(first.time_s)} ns` : ""}`
      : controlDiff
        ? `首次分歧（测量）：无；指令差异见下（发令槽 ${controlDiff.issuance_slot ?? controlDiff.slot ?? "-"} · 目标槽 ${controlDiff.target_slot ?? "-"}）`
        : "首次分歧：无（或未提供）",
    `真实回退位置：执行 ${fallback.execution || "-"} · 类别 ${fallback.category || "-"} · 操作 ${fallback.operation || "-"} · 配置生效槽 ${fallback.effective_from_slot ?? "-"} · 模型生效槽 ${fallback.model_effective_slot ?? "-"} · 重算起点槽 ${fallback.recomputed_from_slot ?? "-"} · 选区 ${Array.isArray(fallback.selection_range ?? fallback.slot_range) ? `[${(fallback.selection_range ?? fallback.slot_range).join(", ")})` : "-"} · 历史起点槽 ${fallback.history_start_slot ?? "-"} · 检查点 ${fallback.checkpoint_used ?? "-"} · 复用 ${fallback.truly_reused_slots ?? 0} · 重放前缀 ${fallback.replayed_prefix_slots ?? 0} · 新模型 ${fallback.new_model_slots ?? 0}${fallback.fallback_reason ? ` · 原因 ${fallback.fallback_reason}` : ""}`,
    `首次实际差异：首次相移槽 ${phaseSlot ?? "-"} · 测量槽 ${measurementSlot ?? "-"} · ${controlText}${actualDiff.reason ? ` · 原因 ${actualDiff.reason}` : ""}`,
  ];
  return lines.join("\n");
}

export function buildBranchCompareRequest(ctx, rightBranch) {
  if (!ctx?.experimentId || !ctx?.branch) {
    return { ok: false, error: "请先选择持久实验与分支" };
  }
  if (!rightBranch) return { ok: false, error: "请选择要对比的另一分支" };
  const params = new URLSearchParams();
  params.set("right_branch", String(rightBranch));
  const channel = ctx.detector || (ctx.detectors || [])[0] || "";
  if (channel) params.set("channel", String(channel));
  return {
    ok: true,
    path: `/network/experiments/${encodeURIComponent(ctx.experimentId)}/branches/${encodeURIComponent(ctx.branch)}/compare?${params.toString()}`,
  };
}

export function buildReportsRequest(ctx) {
  if (!ctx?.experimentId || !ctx?.branch) {
    return { ok: false, error: "请先选择持久实验与分支" };
  }
  const base = `/network/experiments/${encodeURIComponent(ctx.experimentId)}/branches/${encodeURIComponent(ctx.branch)}/recompute/reports`;
  return { ok: true, path: base };
}

export function reportOpenRequest(ctx, reportId) {
  if (!ctx?.experimentId || !ctx?.branch || !reportId) {
    return { ok: false, error: "缺少实验、分支或报告标识" };
  }
  return {
    ok: true,
    path: `/network/experiments/${encodeURIComponent(ctx.experimentId)}/branches/${encodeURIComponent(ctx.branch)}/recompute/reports/${encodeURIComponent(reportId)}`,
  };
}

export function recomputeAction(context = {}) {
  if (context.connected) {
    return {
      enabled: Boolean(context.enabled),
      label: "重新仿真",
      reason: context.enabled ? "" : (context.reason || "当前变更不能直接重算"),
    };
  }
  return {
    enabled: false,
    label: "重新仿真",
    reason: context.reason || "请先选择已提交的持久实验分支、探测器与槽范围",
  };
}

export function originalRecordSummary(report) {
  const rows = flattenReportRows(report);
  const withOriginal = rows.filter((r) => r.original_valid && r.original !== null).length;
  const missing = rows.length - withOriginal;
  return {
    total: rows.length,
    withOriginal,
    missing,
    text: `原记录可用 ${withOriginal}/${rows.length} 行${missing ? `（缺失 ${missing} 行，不补零）` : ""}`,
  };
}

function csvCell(value) {
  if (value === null || value === undefined) return "";
  if (typeof value === "boolean") return value ? "true" : "false";
  if (typeof value === "number") return String(value);
  let text = String(value);
  // Prevent spreadsheet formula injection on string cells while keeping
  // numeric cells (including negative numbers) as plain numbers.
  if (/^[=+\-@\t\r]/.test(text) || /^\s+[=+\-@]/.test(text)) text = `'${text}`;
  if (/[",\r\n]/.test(text)) return `"${text.replace(/"/g, '""')}"`;
  return text;
}

export function reportToCsv(report) {
  const header = [
    "detector", "setting", "repeat", "slot", "source_commit_id", "source_block_id",
    "window", "start_s", "stop_s", "unit", "original", "original_valid",
    "original_reason", "new", "new_valid", "new_reason", "difference",
    "difference_reason", "quantized", "exact_analog", "calibration_version",
  ];
  const lines = [header.join(",")];
  for (const row of flattenReportRows(report)) {
    lines.push([
      row.detector, row.setting, row.repeat, row.slot, row.commit_id, row.block_id,
      row.window, row.start_s ?? nsToS(row.start_ns), row.stop_s ?? nsToS(row.stop_ns), row.unit,
      row.original, row.original_valid, row.original_reason,
      row.new_value, row.new_valid, row.new_reason, row.difference,
      row.difference_reason, row.quantized, row.exact_analog, row.calibration_version,
    ].map(csvCell).join(","));
  }
  return `${lines.join("\n")}\n`;
}

export function reportToExportJson(report) {
  return {
    schema: ANALYSIS_SCHEMA,
    read_only: true,
    generated_by: "lab-analysis-panel",
    source_commit_id: report?.source?.commit_id ?? null,
    experiment_id: report?.source?.experiment_id ?? null,
    branch: report?.source?.branch ?? null,
    recompute_request: report?.recompute_request ?? null,
    source: report?.source ?? null,
    windows: report?.windows ?? [],
    summary: report?.summary ?? {},
    missing: report?.missing ?? [],
    rows: report?.rows ?? [],
    warnings: report?.warnings ?? [],
    report_id: report?.report_id ?? null,
    version: report?.version ?? null,
    comparison: report?.comparison ?? null,
    recompute: report?.recompute ?? null,
    execution: report?.execution ?? null,
  };
}
