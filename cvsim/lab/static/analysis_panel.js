/* P7A/P7B — offline analysis and recompute panel (selection summary, window
   editor, preview/execute, comparison table and report downloads). DOM wiring
   only; pure logic lives in analysis_state.js. */
"use strict";

import {
  acceptAnalysisResponse,
  acceptExecuteResponse,
  acceptPreviewResponse,
  applyCompletedReceipt,
  beginExecute,
  beginPreview,
  beginRequest,
  buildAnalysisRequest,
  buildBranchCompareRequest,
  buildExecuteCommand,
  buildPreviewRequest,
  buildRecomputeChange,
  buildReportsRequest,
  classifyExecuteResult,
  comparisonRows,
  comparisonSummaryText,
  contextKey,
  coverageSummary,
  createAnalysisView,
  EXECUTE_COMPLETED_NOTICE,
  executeRequestKey,
  flattenReportRows,
  formatDifference,
  formatNs,
  formatValue,
  originalRecordSummary,
  parseSlotRange,
  parseWindows,
  previewPosition,
  recomputeAction,
  reportOpenRequest,
  reportTableStats,
  reportToCsv,
  reportToExportJson,
  replaceDisplayedResult,
  resolveExecuteCommand,
  selectionSummary,
  sToNs,
  syncAnalysisContext,
  validReportBody,
  validityText,
} from "./analysis_state.js";
import {
  buildSignalTimeline,
  locateTimelineInstruction,
  signalTimelineExport,
} from "./signal_graph.js";

function errorText(result) {
  const detail = result?.body?.detail;
  if (detail && typeof detail === "object") {
    return `${detail.code || "error"}：${detail.message || JSON.stringify(detail)}`;
  }
  if (typeof detail === "string") return detail;
  return `HTTP ${result?.status ?? "?"}`;
}

function previewText(preview) {
  if (!preview) return "尚无重算预览；修改变更后点击“重算预览”查看检查点、需要补算的历史、资源估计与前馈影响。";
  const position = previewPosition(preview);
  const rangeText = (range) => (Array.isArray(range) ? `[${range.join(", ")})` : "-");
  const lines = [
    `类别 ${preview.category || "-"} · 操作 ${preview.operation || "-"} · 执行方式 ${preview.execution || "-"} · 预览摘要 ${String(preview.preview_digest || "").slice(0, 12)}`,
    `父提交 ${String(preview.commit_id || "").slice(0, 12)} · 版本 v${preview.commit_version ?? "-"} · 设置 ${preview.setting || "-"}`,
    `选区 ${rangeText(position.selectionRange)} · 显示区间 ${rangeText(position.displayRange)} · 配置生效槽 ${position.effectiveFromSlot ?? "-"} · 模型生效槽 ${position.modelEffectiveSlot ?? "-"} · 实际重算起点槽 ${position.recomputedFromSlot ?? "-"}${position.note ? ` · ${position.note}` : ""}`,
    `需要补算的历史：历史起点槽 ${preview.history_start_slot ?? "-"} · 检查点槽 ${preview.checkpoint_slot ?? "-"}（${preview.checkpoint_status || "-"}）· 重放前缀 ${preview.replay_prefix_range ? `[${preview.replay_prefix_range.join(", ")})` : "无"} · 重算区间 ${preview.recompute_range ? `[${preview.recompute_range.join(", ")})` : "无"} · 输出区间 ${preview.output_range ? `[${preview.output_range.join(", ")})` : "无"}`,
    `首个可能受影响：槽 ${preview.first_affected_slot ?? "-"} · 事件 ${preview.first_affected_event ?? "-"} · 时间 ${preview.first_affected_time_s === null || preview.first_affected_time_s === undefined ? "-" : `${formatNs(preview.first_affected_time_s)} ns`} · 目标 ${preview.first_affected_control_target?.target || "-"}`,
    `配对依据：${preview.pairing?.paired ? "可配对" : "独立/不可配对"} · ${preview.pairing?.reason || "-"} · 随机策略 ${preview.random_policy || "-"}`,
    `副作用：新分支 ${preview.requires_new_branch ? "是" : "否"} · 新实验 ${preview.requires_new_experiment ? "是" : "否"} · 前馈重算 ${preview.requires_feedback_recompute ? "是" : "否"} · 受影响通道 ${(preview.affected_channels || []).join("、") || "无"}`,
  ];
  if (preview.change_summary && typeof preview.change_summary === "object") {
    const summary = preview.change_summary;
    const raw = summary.raw && typeof summary.raw === "object" ? summary.raw : {};
    const windows = Array.isArray(raw.windows)
      ? raw.windows.map((w) => `${w.name}[${formatNs(w.start_s)}..${formatNs(w.stop_s)}ns]`).join("、")
      : "";
    lines.push(`变更摘要：${summary.kind || "-"} · 操作 ${summary.operation || "-"}${windows ? ` · 窗口 ${windows}` : ""}`);
  }
  if ((preview.affected_controls || []).length) {
    lines.push(
      `受影响控制：${preview.affected_controls
        .map((item) => `${item.target || item.target_instance || item.device || "?"} gain=${item.gain ?? item.control_gain ?? "-"} offset=${item.offset ?? item.control_offset ?? "-"}`)
        .join("；")}`,
    );
  }
  const budget = preview.budget || {};
  lines.push(
    `资源估计：重算 ${budget.recompute_slots ?? "-"} 槽 · 输出 ${budget.output_slots ?? "-"} 槽 · 估算 ${budget.total_bytes ?? "-"} 字节 / 预算 ${budget.budget_bytes ?? "-"} 字节 · ${budget.within_budget === false ? "超出预算" : "预算内"}`,
  );
  if (preview.fallback_reason) lines.push(`回退原因：${preview.fallback_reason}`);
  for (const diag of preview.diagnostics || []) {
    const code = typeof diag === "string" ? diag : (diag.code || "diagnostic");
    const message = typeof diag === "object" && diag ? (diag.message || "") : "";
    lines.push(`诊断：${code}${message ? ` · ${message}` : ""}`);
  }
  return lines.join("\n");
}

export function initAnalysisPanel({
  root,
  h,
  api,
  getContext,
  onViewOriginal = null,
  recompute = null,
  download = null,
  onOpenBranch = null,
  onOpenExperiment = null,
  onLocateInstruction = null,
}) {
  if (!root) return null;
  const el = (id) => root.querySelector(`#${id}`);
  let view = createAnalysisView(getContext?.() || {});
  let windowRows = view.windows.map((w) => ({ ...w }));
  const pageNonce = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
  let executeCounter = 0;
  // P8.4: keyed by the full execute request key, not by a single pending slot.
  // Editing parameters can invalidate the preview but must not forget which
  // command ids were sent, confirmed, or still await a reply.
  const executeRecords = new Map();
  let executeSendCounter = 0;
  let activeExecuteSendId = null;
  let reportLoadToken = 0;
  let reportOpenToken = 0;
  let compareToken = 0;
  let timelineData = null;
  let selectedControlId = null;
  let renderedTimeline = null;

  const field = (label, input, kind = null) =>
    h("label", { class: `field exp-field${kind ? " analysis-change-field" : ""}`, ...(kind ? { "data-change-kind": kind } : {}) },
      h("span", { class: "field__label" }, label), input);
  const input = (id, extra = {}) => h("input", { id, class: "input mono", type: "text", ...extra });

  // -- DOM -----------------------------------------------------------------
  const detectorSelect = h("select", { id: "analysis-detector-select", class: "select mono" });
  const slotStartInput = input("analysis-slot-start", { value: String(view.slotStart) });
  const slotStopInput = input("analysis-slot-stop", { value: String(view.slotStop) });
  const windowTable = h("div", { id: "analysis-windows-editor", class: "analysis-windows" });
  const addWindowBtn = h("button", { id: "analysis-add-window-btn", type: "button", class: "btn btn--ghost btn--small" }, "添加窗口");
  const selectionNode = h("div", { id: "analysis-selection", class: "exp-detail mono small" }, "");
  const noticeNode = h("div", { id: "analysis-notice", class: "status exp-notice", role: "status", "aria-live": "polite" });
  const resultSourceNode = h("div", { id: "analysis-result-source", class: "status exp-result-source", role: "status", "aria-live": "polite" });
  const coverageNode = h("pre", { id: "analysis-coverage", class: "exp-detail mono small analysis-coverage" }, "");
  const summaryNode = h("div", { id: "analysis-summary", class: "hint small" }, "");
  const tableNode = h("div", { id: "analysis-table", class: "table-wrap analysis-table" });
  const btn = (id, text, cls = "btn btn--ghost btn--small") =>
    h("button", { id, type: "button", class: cls }, text);
  const originalBtn = btn("analysis-original-btn", "查看原记录");
  const runBtn = btn("analysis-run-btn", "离线分析", "btn btn--primary btn--small");
  const recomputeBtn = btn("analysis-recompute-btn", "重新仿真");
  const exportJsonBtn = btn("analysis-export-json-btn", "保存报告 JSON");
  const exportCsvBtn = btn("analysis-export-csv-btn", "保存报告 CSV");

  // B4 recompute controls
  const changeKindSelect = h("select", { id: "analysis-change-kind", class: "select mono" },
    h("option", { value: "readout" }, "readout · 接收链/带宽精算"),
    h("option", { value: "policy" }, "policy · 未来控制策略分支"),
    h("option", { value: "window" }, "window · 控制窗变更（闭环重算）"),
    h("option", { value: "parameter" }, "parameter · 冻结设计参数（新实验）"),
  );
  const bandwidthInput = input("analysis-bandwidth-mhz", { value: String(view.bandwidthMhz) });
  const resetHistoryInput = h("input", { id: "analysis-reset-history", type: "checkbox" });
  const policyTargetInput = input("analysis-policy-target", { value: view.policyTarget });
  const policyGainInput = input("analysis-policy-gain", { value: String(view.policyGain) });
  const policyOffsetInput = input("analysis-policy-offset", { value: String(view.policyOffset) });
  const policyEffectiveInput = input("analysis-policy-effective-slot", { value: String(view.policyEffectiveSlot), placeholder: "留空=下一个未执行槽" });
  const policyRandomSelect = h("select", { id: "analysis-policy-random", class: "select mono" },
    h("option", { value: "same" }, "same · 原样随机身份"),
    h("option", { value: "paired" }, "paired · 配对条件分布"),
    h("option", { value: "independent" }, "independent · 独立重抽"),
  );
  const policyBranchInput = input("analysis-policy-branch-name", { value: "", placeholder: "可选，默认 recompute-<命令>" });
  const paramInstanceInput = input("analysis-param-instance", { value: "", placeholder: "如 bs" });
  const paramNameInput = input("analysis-param-name", { value: "", placeholder: "如 theta" });
  const paramValueInput = input("analysis-param-value", { value: "", placeholder: "JSON 值，如 -0.6" });
  const readoutField = field("带宽 (MHz)", bandwidthInput, "readout");
  const resetField = h("label", { class: "field exp-field analysis-change-field", "data-change-kind": "readout" },
    h("span", { class: "field__label" }, "显式复位"), resetHistoryInput);
  const policyTargetField = field("控制目标", policyTargetInput, "policy");
  const policyGainField = field("增益", policyGainInput, "policy");
  const policyOffsetField = field("偏置", policyOffsetInput, "policy");
  const policyEffectiveField = field("生效槽", policyEffectiveInput, "policy");
  const policyRandomField = field("随机策略", policyRandomSelect, "policy");
  const policyBranchField = field("子分支名", policyBranchInput, "policy");
  const paramInstanceField = field("实例", paramInstanceInput, "parameter");
  const paramNameField = field("参数名", paramNameInput, "parameter");
  const paramValueField = field("参数值", paramValueInput, "parameter");
  const previewBtn = btn("analysis-preview-btn", "重算预览", "btn btn--primary btn--small");
  const executeBtn = btn("analysis-execute-btn", "执行重算");
  const openChildBtn = btn("analysis-open-child-btn", "打开子分支/新实验");
  openChildBtn.hidden = true;
  const previewNode = h("pre", { id: "analysis-preview", class: "exp-detail mono small analysis-preview" }, "");
  const compareBranchSelect = h("select", { id: "analysis-compare-branch", class: "select mono" });
  const compareBtn = btn("analysis-compare-btn", "对比分支结果");
  const compareSummaryNode = h("pre", { id: "analysis-compare-summary", class: "exp-detail mono small" }, "尚无分支对比");
  const compareTableNode = h("div", { id: "analysis-compare-table", class: "table-wrap analysis-table" });
  const configDiffNode = h("pre", { id: "analysis-config-diff", class: "exp-detail mono small" }, "");
  const reportSelect = h("select", { id: "analysis-report-select", class: "select mono" },
    h("option", { value: "" }, "选择已保存报告重新打开"),
  );
  const reloadReportsBtn = btn("analysis-reload-reports-btn", "刷新报告列表");
  const timelineSummary = h("pre", { id: "analysis-timeline-summary", class: "exp-detail mono small" }, "尚无信号时间线");
  const timelineDetail = h("pre", { id: "analysis-timeline-detail", class: "exp-detail mono small" }, "点击指令可定位来源窗口与受控器件");
  const timelineTable = h("div", { id: "analysis-timeline-table", class: "table-wrap analysis-table" });
  const timelineExportBtn = btn("analysis-timeline-export-btn", "导出时间线 JSON");

  root.replaceChildren(
    h("div", { class: "exp-section analysis-panel", id: "analysis-section" },
      h("h3", { class: "section-title" }, "历史波形分析与结果对比（P7）"),
      h("p", { class: "hint small" },
        "只读已提交波形与固定积分记录；换窗不推进游标、不消耗随机数、不改父实验。缺块或缺原值时留空并注明原因。"),
      selectionNode,
      h("div", { class: "exp-row" },
        field("探测器", detectorSelect),
        field("起始槽（含）", slotStartInput),
        field("结束槽（不含）", slotStopInput),
      ),
      h("div", { class: "analysis-window-head" },
        h("span", { class: "hint small" }, "积分窗（槽内相对，单位 ns）"), addWindowBtn),
      windowTable,
      h("div", { class: "exp-row" },
        originalBtn, runBtn, recomputeBtn, exportJsonBtn, exportCsvBtn),
      noticeNode,
      resultSourceNode,
      h("div", { class: "analysis-grid" },
        h("div", {}, h("h4", { class: "section-title" }, "来源与覆盖率"), coverageNode),
        h("div", {}, h("h4", { class: "section-title" }, "统计"), summaryNode),
      ),
      tableNode,
      h("div", { class: "exp-section analysis-recompute", id: "analysis-recompute-section" },
        h("h4", { class: "section-title" }, "重新仿真：预览、执行与回退位置"),
        h("p", { class: "hint small" },
          "先预览检查点、需要补算的历史、前馈影响与资源；预览结果会校验父提交、版本、位置与请求摘要。策略变更写子分支，冻结配置变更新建带父来源实验。"),
        h("div", { class: "exp-row" },
          field("变更类型", changeKindSelect),
          readoutField, resetField,
          policyTargetField, policyGainField, policyOffsetField,
          policyEffectiveField, policyRandomField, policyBranchField,
          paramInstanceField, paramNameField, paramValueField,
        ),
        h("div", { class: "exp-row" }, previewBtn, executeBtn, openChildBtn),
        previewNode,
      ),
      h("div", { class: "exp-section analysis-timeline", id: "analysis-timeline-section" },
        h("h4", { class: "section-title" }, "信号时间线：来源槽、窗口、交付、指令、实际相移与后续读数"),
        h("p", { class: "hint small" },
          "并排展示来源窗口与公开控制记录；点选指令定位来源窗口和受控器件；导出只含稳定来源、策略与时间，不公开隐藏样本。"),
        h("div", { class: "exp-row" }, timelineExportBtn),
        timelineSummary,
        timelineDetail,
        timelineTable,
      ),
      h("div", { class: "exp-section analysis-compare", id: "analysis-compare-section" },
        h("h4", { class: "section-title" }, "配置差异与并排对比"),
        h("div", { class: "exp-row" },
          h("label", { class: "field exp-field" },
            h("span", { class: "field__label" }, "已保存报告（重新打开）"), reportSelect),
          h("label", { class: "field exp-field" },
            h("span", { class: "field__label" }, "对比分支"), compareBranchSelect),
          compareBtn,
          reloadReportsBtn,
        ),
        configDiffNode,
        compareSummaryNode,
        compareTableNode,
      ),
    ),
  );

  // -- context / sync --------------------------------------------------------
  function context() {
    return getContext?.() || {};
  }

  function refreshDetectorOptions(ctx) {
    const detectors = Array.isArray(ctx.detectors) ? ctx.detectors : [];
    const previous = detectorSelect.value || view.detector;
    detectorSelect.replaceChildren();
    if (!detectors.length) {
      detectorSelect.append(h("option", { value: "" }, "无探测器"));
      detectorSelect.disabled = true;
      return;
    }
    detectorSelect.disabled = false;
    for (const item of detectors) detectorSelect.append(h("option", { value: item }, item));
    if (detectors.includes(previous)) detectorSelect.value = previous;
    else detectorSelect.value = detectors[0];
    if (!view.detector || !detectors.includes(view.detector)) view = { ...view, detector: detectorSelect.value };
  }

  function refreshBranchOptions(ctx) {
    const branches = Array.isArray(ctx.branches) ? ctx.branches : [];
    const current = ctx.branch || "";
    const previous = compareBranchSelect.value;
    compareBranchSelect.replaceChildren();
    const others = branches.filter((b) => b && b !== current);
    for (const item of branches) {
      if (!item || item === current) continue;
      compareBranchSelect.append(h("option", { value: item }, item));
    }
    if (!others.length) {
      compareBranchSelect.append(h("option", { value: "" }, "无其它分支"));
      compareBranchSelect.disabled = true;
    } else {
      compareBranchSelect.disabled = false;
      if (others.includes(previous)) compareBranchSelect.value = previous;
      else compareBranchSelect.value = others[0];
    }
  }

  function refreshRecomputeFields() {
    changeKindSelect.value = view.changeKind;
    bandwidthInput.value = String(view.bandwidthMhz);
    resetHistoryInput.checked = Boolean(view.resetHistory);
    policyTargetInput.value = String(view.policyTarget ?? "");
    policyGainInput.value = String(view.policyGain ?? "");
    policyOffsetInput.value = String(view.policyOffset ?? "");
    policyEffectiveInput.value = String(view.policyEffectiveSlot ?? "");
    policyRandomSelect.value = String(view.policyRandom || "same");
    policyBranchInput.value = String(view.policyBranchName ?? "");
    for (const node of root.querySelectorAll(".analysis-change-field[data-change-kind]")) {
      node.hidden = node.dataset.changeKind !== view.changeKind;
    }
  }

  const NUMERIC_RECOMPUTE_FIELDS = new Set(["bandwidthMhz", "policyGain", "policyOffset"]);

  function sameInputValue(current, next, numeric = false) {
    if (typeof current === "boolean" || typeof next === "boolean") {
      return Boolean(current) === Boolean(next);
    }
    const a = String(current ?? "").trim();
    const b = String(next ?? "").trim();
    if (a === b) return true;
    if (numeric && a !== "" && b !== "") {
      const na = Number(a);
      const nb = Number(b);
      return Number.isFinite(na) && Number.isFinite(nb) && na === nb;
    }
    return false;
  }

  function changedFields(patch) {
    const changed = {};
    for (const [key, value] of Object.entries(patch)) {
      if (!sameInputValue(view[key], value, NUMERIC_RECOMPUTE_FIELDS.has(key))) {
        changed[key] = value;
      }
    }
    return changed;
  }

  function invalidateSelection(patch) {
    const keepsDisplayed = !("report" in patch) && !("selectedReportId" in patch);
    const hasRecomputeResult = view.resultSource === "recompute"
      && Boolean(view.report || view.execution || view.childBranch || view.childExperiment);
    view = {
      ...view,
      ...patch,
      seq: view.seq + 1,
      pending: false,
      requestContextKey: null,
      previewPending: false,
      previewContextKey: null,
      executePending: false,
      ...(keepsDisplayed
        ? (hasRecomputeResult ? { resultPrevious: true } : {})
        : {
          resultSource: null,
          resultPrevious: false,
          execution: null,
          executedRequestKey: null,
          childBranch: null,
          childExperiment: null,
        }),
    };
    return view;
  }

  function renderWindowEditor() {
    windowTable.replaceChildren();
    windowRows.forEach((row, index) => {
      const nameInput = input(`analysis-window-name-${index}`, { value: row.name });
      const startInput = input(`analysis-window-start-${index}`, { value: String(row.start_ns) });
      const stopInput = input(`analysis-window-stop-${index}`, { value: String(row.stop_ns) });
      const removeBtn = h("button", {
        id: `analysis-window-remove-${index}`, type: "button", class: "btn btn--ghost btn--small",
      }, "移除");
      const sync = () => {
        const current = windowRows[index];
        const next = {
          ...current,
          name: nameInput.value.trim(),
          start_ns: Number(startInput.value),
          stop_ns: Number(stopInput.value),
        };
        if (
          sameInputValue(current.name, next.name)
          && sameInputValue(current.start_ns, next.start_ns, true)
          && sameInputValue(current.stop_ns, next.stop_ns, true)
        ) {
          return;
        }
        windowRows[index] = next;
        invalidateSelection({ windows: windowRows.map((w) => ({ ...w })), preview: null, previewStale: false });
        renderSelection();
      };
      nameInput.addEventListener("input", sync);
      startInput.addEventListener("input", sync);
      stopInput.addEventListener("input", sync);
      removeBtn.addEventListener("click", () => {
        windowRows = windowRows.filter((_, i) => i !== index);
        if (!windowRows.length) windowRows = [{ name: "w", start_ns: 0, stop_ns: 40 }];
        invalidateSelection({ windows: windowRows.map((w) => ({ ...w })), preview: null, previewStale: false });
        renderWindowEditor();
        renderSelection();
      });
      windowTable.append(
        h("div", { class: "exp-row analysis-window-row" },
          field(`名称 ${index + 1}`, nameInput),
          field("起始 ns", startInput),
          field("结束 ns", stopInput),
          removeBtn,
        ),
      );
    });
  }

  function currentExecuteKey() {
    const builtChange = buildRecomputeChange(view, context());
    return builtChange.ok ? executeRequestKey(view, builtChange.change, context()) : null;
  }

  function executeDecision() {
    const ctx = context();
    const builtChange = buildRecomputeChange(view, ctx);
    if (!builtChange.ok) {
      return {
        ok: false,
        state: "invalid_change",
        ctx,
        builtChange,
        error: builtChange.error,
        key: null,
        record: null,
      };
    }
    const change = builtChange.change;
    const key = executeRequestKey(view, change, ctx);
    const record = executeRecords.get(key) || null;
    const hasPreview = Boolean(view.preview?.preview_digest) && !view.previewStale;
    const preflight = buildExecuteCommand(view, ctx, change, "__preflight__");
    if (!preflight.ok) {
      const state = preflight.error === EXECUTE_COMPLETED_NOTICE
        ? "completed"
        : (view.previewStale ? "stale" : (hasPreview ? "invalid_context" : "no_preview"));
      return {
        ok: false,
        state,
        ctx,
        builtChange,
        change,
        key,
        record,
        error: preflight.error,
        preflight,
      };
    }
    if (
      (record && record.status === "completed")
      || (view.executedRequestKey && view.executedRequestKey === key)
    ) {
      return {
        ok: false,
        state: "completed",
        ctx,
        builtChange,
        change,
        key,
        record,
        error: EXECUTE_COMPLETED_NOTICE,
        preflight,
      };
    }
    if (record && record.status === "inflight") {
      return {
        ok: false,
        state: "inflight",
        ctx,
        builtChange,
        change,
        key,
        record,
        error: "相同请求正在执行，请等待响应（不会重复发送）",
        preflight,
      };
    }
    if (record && record.status === "unknown") {
      return {
        ok: true,
        state: "unknown",
        ctx,
        builtChange,
        change,
        key,
        record,
        pendingExecute: { key, commandId: record.commandId },
        preflight,
      };
    }
    return {
      ok: true,
      state: "new",
      ctx,
      builtChange,
      change,
      key,
      record: null,
      pendingExecute: null,
      preflight,
    };
  }

  function recordExecuteOutcome(record, result, sendContext) {
    const outcome = classifyExecuteResult(
      result,
      sendContext.commandId,
      sendContext.change,
      sendContext.preview,
    );
    if (outcome.kind === "success") {
      record.status = "completed";
      record.receipt = result.body;
      return outcome;
    }
    if (outcome.kind === "rejected") {
      if (executeRecords.get(record.key) === record) executeRecords.delete(record.key);
      return outcome;
    }
    // Network failure, read interruption, 5xx and malformed/incomplete bodies
    // all leave the write result unknown; keep the command id for retry.
    record.status = "unknown";
    return outcome;
  }

  function unknownExecuteNotice(result, outcome, commandId) {
    const reason = errorText(result);
    if (outcome.reason === "network_error" || result?.network || result?.status === 0) {
      return `网络错误：${reason}；暂时无法确认重算结果，重试将使用原命令号，重试将复用命令标识 ${commandId}。`;
    }
    return `执行结果未确认：${reason}；暂时无法确认重算结果，重试将使用原命令号（${commandId}）。`;
  }

  function renderPreview() {
    previewNode.textContent = previewText(view.preview);
    const hasPreview = Boolean(view.preview?.preview_digest) && !view.previewStale;
    const decision = executeDecision();
    const completed = decision.state === "completed";
    const inflight = decision.state === "inflight";
    executeBtn.disabled = !decision.ok || view.executePending || view.previewPending;
    executeBtn.title = completed
      ? EXECUTE_COMPLETED_NOTICE
      : inflight
        ? "相同请求正在执行，请等待响应"
        : view.executePending
          ? "正在执行重算，请等待响应"
          : !hasPreview
            ? (view.previewStale ? "预览已过期，请重新预览" : "请先执行重算预览")
            : (!decision.ok ? decision.error : "");
    previewBtn.disabled = view.previewPending || view.executePending;
    const child = view.childBranch || view.childExperiment;
    openChildBtn.hidden = !child;
    openChildBtn.disabled = !child;
    if (view.childBranch) openChildBtn.title = `打开子分支 ${view.childBranch.branch}`;
    else if (view.childExperiment) openChildBtn.title = `打开新实验 ${view.childExperiment.new_experiment_id}`;
    else openChildBtn.title = "";
  }

  function renderComparison() {
    const comparison = view.comparison || view.branchComparison || view.report?.comparison || null;
    compareSummaryNode.textContent = comparison
      ? comparisonSummaryText(comparison)
      : "尚无比对结果；执行离线分析/重算后显示报告对比，或选择另一分支点击“对比分支结果”。";
    configDiffNode.textContent = "";
    compareTableNode.replaceChildren();
    if (!comparison) return;
    const changed = (comparison.config_diff || []).filter((item) => item.changed);
    configDiffNode.textContent = changed.length
      ? `配置差异（${changed.length} 项）：\n${changed.slice(0, 40).map((item) => `${item.path}: ${JSON.stringify(item.left)} → ${JSON.stringify(item.right)}`).join("\n")}`
      : "配置差异：两侧冻结配置、窗口或策略无差异";
    const rows = comparisonRows(comparison);
    if (!rows.length) {
      compareTableNode.append(h("p", { class: "hint small" }, "对比没有可对齐的窗口/读数行"));
      return;
    }
    const head = comparison.paired
      ? ["设置", "轮次", "通道", "槽", "窗口", "左侧值", "右侧值", "差值（右-左）", "单位", "标定/参考面", "状态/原因"]
      : ["设置", "轮次", "通道", "槽", "窗口", "左侧值", "右侧值", "差值", "单位", "标定/参考面", "配对依据"];
    const trs = [h("tr", {}, ...head.map((t) => h("th", {}, t)))];
    for (const row of rows) {
      const status = comparison.paired
        ? (row.difference !== null
          ? "有效可比"
          : `不可比（${row.difference_reason || "unpaired"}）`)
        : `独立轨迹，不作逐样本差值（${row.paired ? "" : (comparison.pairing?.reason || "unpaired")}）`;
      const cells = [
        row.setting ?? "-",
        String(row.repeat ?? 0),
        row.channel ?? "-",
        String(row.slot),
        `${row.window || "-"} [${formatNs(row.start_ns)}..${formatNs(row.stop_ns)}ns]`,
        row.left_valid ? formatValue(row.left) : `-（${row.left_reason || "invalid"}）`,
        row.right_valid ? formatValue(row.right) : `-（${row.right_reason || "invalid"}）`,
        comparison.paired
          ? (row.difference === null ? `不可比（${row.difference_reason || "-"}）` : formatValue(row.difference))
          : "—",
        row.unit || "-",
        `${row.left_calibration || "缺标定"} / ${row.left_plane || "-"} ↔ ${row.right_calibration || "缺标定"} / ${row.right_plane || "-"}`,
        status,
      ];
      trs.push(h("tr", {
        class: "analysis-compare-row",
        "data-slot": String(row.slot),
        "data-paired": String(comparison.paired),
      }, ...cells.map((text) => h("td", {}, String(text)))));
    }
    compareTableNode.append(h("table", { class: "analysis-table-el" },
      h("thead", {}, trs[0]),
      h("tbody", {}, ...trs.slice(1)),
    ));
  }

  function renderReportOptions() {
    reportSelect.replaceChildren(h("option", { value: "" }, "选择已保存报告重新打开"));
    const items = Array.isArray(view.reportList) ? view.reportList : [];
    const seen = new Set();
    for (const item of items) {
      const id = item?.report_id;
      if (!id || seen.has(id)) continue;
      seen.add(id);
      const label = `${item.kind || "report"} · ${String(id).slice(0, 10)} · ${item.execution?.category || item.execution?.execution || ""}`;
      reportSelect.append(h("option", { value: id }, label));
    }
    // A confirmed recompute or opened history report that has not reached the
    // saved list yet still needs its full id selectable; offline reports never
    // join the saved list.
    const currentId = view.report?.report_id || view.selectedReportId || null;
    if (
      (view.resultSource === "recompute" || view.resultSource === "history")
      && currentId
      && !seen.has(currentId)
    ) {
      const label = `${view.resultSource === "history" ? "历史报告" : "重算报告"} · ${currentId}`;
      reportSelect.append(h("option", { value: currentId }, label));
      seen.add(currentId);
    }
    if (view.resultSource === "offline") {
      reportSelect.value = "";
    } else if (view.selectedReportId && seen.has(view.selectedReportId)) {
      reportSelect.value = view.selectedReportId;
    } else if (
      !view.selectedReportId
      && view.report?.report_id
      && seen.has(view.report.report_id)
    ) {
      reportSelect.value = view.report.report_id;
    } else {
      reportSelect.value = "";
    }
  }

  function resultSourceState() {
    const hasResult = Boolean(view.report || view.execution || view.childBranch || view.childExperiment);
    if (!hasResult) {
      let text = "当前没有可用的分析结果";
      if (view.executePending) text = "正在执行重算，等待结果…";
      else if (view.pending) text = "正在读取离线分析结果…";
      else if (view.previewPending) text = "正在计算重算预览；当前没有可用的分析结果";
      return { source: "", reportId: "", previous: false, text };
    }
    let source = view.resultSource;
    if (!source) {
      if (view.execution || view.childBranch || view.childExperiment) source = "recompute";
      else if (view.report) source = "history";
    }
    const reportId = view.report?.report_id || "";
    const previous = Boolean(view.resultSource === "recompute" && view.resultPrevious);
    let label = "分析结果";
    if (source === "offline") label = "离线分析";
    else if (source === "history") label = "历史报告";
    else if (source === "recompute") label = previous ? "上次已完成的结果" : "重算结果";
    let target = "";
    if (reportId) target = `报告 ${reportId}`;
    else if (view.childBranch?.branch) target = `子分支 ${view.childBranch.branch}`;
    else if (view.childExperiment?.new_experiment_id) target = `新实验 ${view.childExperiment.new_experiment_id}`;
    else if (view.execution?.command_id) target = `命令 ${view.execution.command_id}`;
    const suffix = previous ? "（参数或预览已变化；导出与入口仍属于该结果）" : "";
    return {
      source,
      reportId,
      previous,
      text: `${label}${target ? ` · ${target}` : ""}${suffix}`,
    };
  }

  function renderResultSource() {
    const info = resultSourceState();
    resultSourceNode.textContent = info.text;
    resultSourceNode.dataset.source = info.source;
    resultSourceNode.dataset.reportId = info.reportId;
    resultSourceNode.dataset.previous = String(info.previous);
    resultSourceNode.dataset.hasResult = String(Boolean(view.report || view.execution || view.childBranch || view.childExperiment));
    resultSourceNode.className = `status exp-result-source${view.error ? " status--error" : ""}`;
  }

  const TIMELINE_STATUS_LABELS = {
    pending_delivery: "待交付",
    waiting: "等待生效",
    applied: "已应用",
    overridden: "已覆盖",
    invalid: "无效",
  };

  function timelineStatusLabel(status) {
    return TIMELINE_STATUS_LABELS[status] || String(status || "-");
  }

  function buildTimelineNow() {
    const ctx = context();
    const data = timelineData || {};
    return buildSignalTimeline({
      periodS: data.periodS || ctx.periodS || 40e-9,
      rows: data.rows || [],
      detail: data.detail || null,
      branch: data.branch || ctx.branch || null,
      commitId: data.commitId || ctx.commitId || null,
      branchStatus: data.branchStatus || null,
      report: view.report || null,
    });
  }

  function locateTimelineInstructionById(controlId) {
    const timeline = renderedTimeline || buildTimelineNow();
    const located = locateTimelineInstruction(timeline, controlId);
    selectedControlId = controlId;
    if (!located) {
      timelineDetail.textContent = `未找到指令 ${controlId}`;
      view = { ...view, notice: `未找到时间线指令 ${controlId}` };
      renderTimeline();
      return null;
    }
    const ins = located.instruction;
    const sw = located.sourceWindow;
    const target = located.target;
    const lines = [
      `指令 ${ins.control_id || ins.event_id || "-"} · 状态 ${timelineStatusLabel(ins.status)}（${ins.status}）`,
      `来源窗口 ${sw.detector || "-"}.${sw.window_name || "-"} · 来源槽 ${sw.slot} · 窗口值 ${formatValue(sw.value)} ${sw.unit || ""} · 有效 ${sw.valid ? "true" : `false（${sw.reason || "invalid"}）`}`,
      `交付/可用 ${ins.delivered_s !== null && ins.delivered_s !== undefined ? `${formatNs(ins.delivered_s)} ns` : "-"} · 计算 ${ins.computed_s !== undefined && ins.computed_s !== null ? `${formatNs(ins.computed_s)} ns` : "-"} · 最早生效 ${ins.earliest_effective_s !== undefined && ins.earliest_effective_s !== null ? `${formatNs(ins.earliest_effective_s)} ns` : "-"}`,
      `受控器件 ${target.instance || "-"}.${target.param || "-"} · 目标槽 ${ins.target_slot ?? "-"} · 指令值 ${formatValue(ins.value)} ${ins.unit || "rad"} · 增益 ${formatValue(ins.gain)} · 偏置 ${formatValue(ins.offset)}`,
      `策略 ${ins.policy_version || "-"} · 控制设备 ${target.target_device || target.controller_device || "-"}${ins.superseded_by ? ` · 被 ${ins.superseded_by} 覆盖` : ""}`,
    ];
    timelineDetail.textContent = lines.join("\n");
    if (typeof onLocateInstruction === "function") onLocateInstruction(located);
    renderTimeline();
    return located;
  }

  function renderTimeline() {
    const timeline = buildTimelineNow();
    renderedTimeline = timeline;
    const ctx = context();
    const source = [
      timelineData?.experimentId || ctx.experimentId || "-",
      timeline.branch || ctx.branch || "-",
      timeline.commitId ? String(timeline.commitId).slice(0, 12) : "-",
      timeline.generatedFrom === "closed_loop_report" ? `报告 ${String(timeline.reportId || "").slice(0, 8)}` : "分支公开状态",
    ];
    timelineSummary.textContent = [
      `来源 ${source[0]} · 分支 ${source[1]} · 提交 ${source[2]} · ${source[3]}`,
      `首次生效槽 ${timeline.firstEffectiveSlot ?? "无"} · 指令 ${timeline.instructions.length} 条 · 窗口 ${timeline.windows.length} 条 · 读数 ${timeline.readouts.length} 条`,
      timeline.hasReport ? "当前时间线来自闭环重算报告（公开交付窗与控制日志）" : "当前时间线来自分支公开状态（control_log / pending_windows / applied_controls）",
    ].join("\n");
    const firstSlot = timeline.firstEffectiveSlot ?? "";
    timelineSummary.dataset.firstEffectiveSlot = String(firstSlot);
    const section = root.querySelector("#analysis-timeline-section");
    if (section) {
      section.dataset.firstEffectiveSlot = String(firstSlot);
      section.dataset.generatedFrom = timeline.generatedFrom || "";
    }
    timelineTable.replaceChildren();
    if (!timeline.slots.length) {
      timelineTable.append(h("p", { class: "hint small" }, "尚无窗口或控制记录；请先创建工程实验并推进槽。"));
      return;
    }
    const head = ["来源槽", "窗口值/有效性", "交付", "指令（目标=值·状态）", "实际相移", "后续读数"];
    const trs = [h("tr", {}, ...head.map((text) => h("th", {}, text)))];
    for (const slot of timeline.slots) {
      const firstWindow = slot.windows[0] || null;
      const phaseEntries = Object.entries(slot.phase?.phase_increments || {});
      const firstPhaseValue = phaseEntries.length ? phaseEntries[0][1] : "";
      const windowCell = slot.windows.length
        ? slot.windows.map((w) => `${w.detector}.${w.window_name}=${formatValue(w.value)} ${w.unit || ""} · valid=${w.valid}${w.valid ? "" : `（${w.reason || "invalid"}）`}${w.triggers_control ? " · 绑定控制" : ""}`).join("；")
        : "-";
      const deliveryCell = slot.deliveries.length
        ? slot.deliveries.map((d) => `${d.event_id || d.control_id || "-"} · 交付 ${d.delivered_s !== null && d.delivered_s !== undefined ? `${formatNs(d.delivered_s)} ns` : "-"} · 可用 ${d.available_s !== null && d.available_s !== undefined ? `${formatNs(d.available_s)} ns` : "-"} · ${timelineStatusLabel(d.status)}`).join("；")
        : "-";
      const instructionCell = h("div", { class: "timeline-instructions" });
      if (!slot.instructions.length) {
        instructionCell.append(document.createTextNode("-"));
      }
      for (const ins of slot.instructions) {
        const key = ins.control_id || ins.key || ins.event_id;
        const text = [
          `${ins.control_id || ins.event_id || ins.window_name || "窗口"}`,
          ins.status === "pending_delivery" || ins.status === "invalid"
            ? `${ins.source_channel || "-"}.${ins.window_name || "-"} @槽${ins.source_slot}`
            : `${ins.target_instance || "-"}.${ins.target_param || "-"}=${formatValue(ins.value)} ${ins.unit || "rad"} → 槽${ins.target_slot ?? "-"}`,
          timelineStatusLabel(ins.status),
          ins.policy_version ? `策略 ${ins.policy_version}` : "",
        ].filter(Boolean).join(" · ");
        const btnEl = h("button", {
          type: "button",
          class: `timeline-instruction${selectedControlId === key ? " is-selected" : ""}`
            + (ins.status === "invalid" ? " is-invalid" : ""),
          "data-control-id": ins.control_id || "",
          "data-timeline-key": key,
          "data-status": ins.status || "",
          "data-control-value": ins.value === null || ins.value === undefined ? "" : String(ins.value),
          "data-source-slot": String(ins.source_slot ?? ""),
          "data-source-channel": ins.source_channel || "",
          "data-window-name": ins.window_name || "",
          "data-window-value": ins.source_value === null || ins.source_value === undefined ? "" : String(ins.source_value),
          "data-target-instance": ins.target_instance || "",
          "data-target-param": ins.target_param || "",
          "data-target-slot": ins.target_slot === null || ins.target_slot === undefined ? "" : String(ins.target_slot),
          "data-policy-version": ins.policy_version || "",
          title: "点击定位来源窗口与受控器件",
        }, text);
        btnEl.addEventListener("click", () => {
          locateTimelineInstructionById(key);
        });
        instructionCell.append(btnEl);
      }
      const phaseCell = phaseEntries.length
        ? phaseEntries.map(([target, value]) => `${target}=${formatValue(value)} rad`).join("；")
        : "0";
      const readoutCell = slot.readouts.length
        ? slot.readouts.slice(0, 6).map((r) => `${r.instance}.${r.port}=${formatValue(r.value)}${r.unit ? ` ${r.unit}` : ""}`).join("；")
          + (slot.readouts.length > 6 ? ` 等 ${slot.readouts.length} 条` : "")
        : "-";
      trs.push(h("tr", {
        class: "timeline-slot-row",
        "data-slot": String(slot.slot),
        "data-window-valid": firstWindow ? String(Boolean(firstWindow.valid)) : "",
        "data-window-value": firstWindow && firstWindow.value !== null && firstWindow.value !== undefined ? String(firstWindow.value) : "",
        "data-phase-value": firstPhaseValue === "" ? "" : String(firstPhaseValue),
      }, ...[
        String(slot.slot),
        windowCell,
        deliveryCell,
        instructionCell,
        phaseCell,
        readoutCell,
      ].map((cell, index) => h("td", {
        "data-column": ["slot", "window", "delivery", "instruction", "phase", "readout"][index],
      }, cell))));
    }
    timelineTable.append(h("table", { class: "analysis-table-el timeline-table-el" },
      h("thead", {}, trs[0]),
      h("tbody", {}, ...trs.slice(1)),
    ));
  }

  function updateTimeline(data) {
    timelineData = data || null;
    renderTimeline();
  }

  function onExportTimeline() {
    const timeline = buildTimelineNow();
    if (!timeline) {
      view = { ...view, notice: "尚无时间线可导出" };
      renderSelection();
      return null;
    }
    const ctx = context();
    const payload = signalTimelineExport(timeline, {
      experiment_id: timelineData?.experimentId || ctx.experimentId || null,
      branch: timeline.branch || ctx.branch || null,
      branch_id: timelineData?.branchId || null,
      commit_id: timeline.commitId || ctx.commitId || null,
      setting: ctx.setting || "default",
      repeat: ctx.repeat ?? 0,
      period_s: ctx.periodS || timeline.periodS || 40e-9,
    });
    const exp = payload.source.experiment_id || "experiment";
    const branch = payload.source.branch || "main";
    save(`${exp}-${branch}-timeline.json`, JSON.stringify(payload, null, 2), "application/json");
    view = { ...view, notice: `已导出信号时间线 JSON：首次生效槽 ${payload.first_effective_slot ?? "无"}，指令 ${payload.instructions.length} 条，不含隐藏样本` };
    renderSelection();
    return payload;
  }

  function renderSelection() {
    const ctx = context();
    selectionNode.textContent = selectionSummary(view, ctx);
    noticeNode.textContent = view.notice || "";
    noticeNode.className = `status exp-notice${view.error ? " status--error" : ""}`;
    renderResultSource();
    const periodNs = Number(ctx.periodS ? sToNs(ctx.periodS) : 40);
    const parsed = parseWindows(view.windows, periodNs);
    windowTable.dataset.valid = String(parsed.ok);
    if (!parsed.ok) windowTable.dataset.error = parsed.error;
    else delete windowTable.dataset.error;
    const recomputeContext = typeof recompute === "function"
      ? recompute(ctx)
      : { connected: Boolean(recompute), enabled: false };
    const action = recomputeAction(recomputeContext || { connected: Boolean(recompute), enabled: false });
    recomputeBtn.disabled = !action.enabled;
    recomputeBtn.title = action.reason || "";
    if (!action.enabled && action.reason) {
      recomputeBtn.setAttribute("data-reason", action.reason);
    } else {
      recomputeBtn.removeAttribute("data-reason");
    }
    renderReport();
    renderPreview();
    renderComparison();
    renderReportOptions();
    const hasResult = Boolean(view.report || view.execution || view.childBranch || view.childExperiment);
    exportJsonBtn.disabled = !(view.report || view.branchComparison || hasResult);
    exportCsvBtn.disabled = !(view.report || hasResult);
    originalBtn.disabled = !view.report;
    renderTimeline();
  }

  function renderReport() {
    const report = view.report;
    const coverage = coverageSummary(report);
    coverageNode.textContent = coverage.text;
    const stats = reportTableStats(report);
    const original = originalRecordSummary(report);
    const excluded = Object.entries(stats.excludedReasons)
      .map(([reason, count]) => `${reason}×${count}`)
      .join("、");
    summaryNode.textContent = report
      ? [
        `有效样本 ${stats.validCount}/${stats.rows} · 排除 ${stats.excludedCount}${excluded ? `（${excluded}）` : ""} · 可比对 ${stats.compared} 行`,
        original.text,
        `窗口 ${(report.windows || []).map((w) => `${w.name}[${formatNs(w.start_s)}..${formatNs(w.stop_s)}ns]`).join("、")}`,
      ].join("\n")
      : "尚无分析报告；缺样或缺失原值不纳入统计，不按零补齐。";
    tableNode.replaceChildren();
    const rows = flattenReportRows(report);
    if (!rows.length) {
      tableNode.append(h("p", { class: "hint small" }, report ? "选区没有可用波形行" : "尚无表格数据"));
      return;
    }
    const head = view.originalOnly
      ? ["槽", "物理时间 (ns)", "探测器", "窗口", "原记录", "原值", "单位", "原记录状态"]
      : ["槽", "物理时间 (ns)", "探测器", "窗口", "原值", "新值", "差值", "单位", "状态/原因", "来源提交"];
    const trs = [h("tr", {}, ...head.map((t) => h("th", {}, t)))];
    for (const row of rows) {
      const cells = view.originalOnly
        ? [
            String(row.slot),
            `${formatNs(row.start_ns)}..${formatNs(row.stop_ns)}`,
            row.detector,
            row.window,
            row.original_valid ? "有" : "缺失",
            formatValue(row.original),
            row.unit || "-",
            row.original_valid ? "有效" : (row.original_reason || "original_missing"),
          ]
        : [
            String(row.slot),
            `${formatNs(row.start_ns)}..${formatNs(row.stop_ns)}`,
            row.detector,
            row.window,
            formatValue(row.original),
            formatValue(row.new_value),
            formatDifference(row),
            row.unit || "-",
            validityText(row),
            row.commit_id ? String(row.commit_id).slice(0, 8) : "-",
          ];
      trs.push(h("tr", {
        class: "analysis-row",
        "data-slot": String(row.slot),
        "data-valid": String(row.new_valid),
      }, ...cells.map((text) => h("td", {}, String(text)))));
    }
    tableNode.append(h("table", { class: "analysis-table-el" },
      h("thead", {}, trs[0]),
      h("tbody", {}, ...trs.slice(1)),
    ));
  }

  // -- actions -------------------------------------------------------------
  function save(name, text, type) {
    if (typeof download === "function") return download(text, name, type);
    const blob = new Blob([text], { type });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 500);
    return undefined;
  }

  function exportName(ext) {
    const report = view.report;
    const exp = report?.source?.experiment_id || context().experimentId || "analysis";
    const branch = report?.source?.branch || context().branch || "main";
    return `${exp}-${branch}-analysis.${ext}`;
  }

  async function onRun() {
    const ctx = context();
    const built = buildAnalysisRequest(view, ctx);
    if (!built.ok) {
      view = { ...view, error: built.error, notice: built.error };
      renderSelection();
      return null;
    }
    reportOpenToken += 1;
    compareToken += 1;
    const started = beginRequest(view, ctx);
    view = started.view;
    renderSelection();
    let result;
    try {
      result = await api("POST", built.path, built.body);
    } catch (err) {
      result = {
        ok: false,
        status: 0,
        network: true,
        body: { detail: { code: "network_error", message: String(err?.message || err) } },
      };
    }
    const accepted = acceptAnalysisResponse(view, started.token, result);
    view = accepted.view;
    if (accepted.accepted) {
      reportOpenToken += 1;
      compareToken += 1;
    }
    renderSelection();
    return { built, result, accepted };
  }

  function viewOriginalAction() {
    if (!view.report) return;
    view = { ...view, originalOnly: !view.originalOnly, notice: view.originalOnly ? "仅查看原记录（不显示换窗值）" : "已返回原值与新值对比" };
    if (typeof onViewOriginal === "function") onViewOriginal(view.report);
    renderSelection();
  }

  async function onRecompute() {
    const ctx = context();
    const recomputeContext = typeof recompute === "function"
      ? recompute(ctx)
      : { connected: false, enabled: false };
    const action = recomputeAction(recomputeContext || {});
    if (!action.enabled) {
      view = { ...view, notice: action.reason || "当前选区不能直接重新仿真" };
      renderSelection();
      return null;
    }
    const section = root.querySelector("#analysis-recompute-section");
    if (section && typeof section.scrollIntoView === "function") {
      section.scrollIntoView({ block: "nearest" });
    }
    previewBtn.focus?.();
    // Trigger the existing preview flow so the button is a real entry point,
    // not a disabled placeholder.  The pending state temporarily disables the
    // preview button (which drops focus), so restore focus once it completes.
    const result = await onPreview();
    if (!previewBtn.disabled) previewBtn.focus?.();
    return result;
  }

  async function onPreview() {
    if (view.previewPending || view.executePending) return null;
    const ctx = context();
    const builtChange = buildRecomputeChange(view, ctx);
    if (!builtChange.ok) {
      view = { ...view, error: builtChange.error, notice: builtChange.error };
      renderSelection();
      return null;
    }
    const built = buildPreviewRequest(view, ctx, builtChange.change);
    if (!built.ok) {
      view = { ...view, error: built.error, notice: built.error };
      renderSelection();
      return null;
    }
    const started = beginPreview(view, ctx);
    view = started.view;
    renderSelection();
    let result;
    try {
      result = await api("POST", built.path, built.body);
    } catch (err) {
      result = {
        ok: false,
        status: 0,
        network: true,
        body: { detail: { code: "network_error", message: String(err?.message || err) } },
      };
    }
    const accepted = acceptPreviewResponse(view, started.token, result);
    view = accepted.view;
    if (accepted.accepted) {
      const requestKey = executeRequestKey(view, builtChange.change, ctx);
      const record = executeRecords.get(requestKey);
      // 只有重新预览同一请求，才允许在途回执重新接管当前显示。
      if (record?.status === "inflight") record.previewEpoch = view.resultEpoch;
      if (record && record.status === "completed" && record.receipt) {
        view = applyCompletedReceipt(view, requestKey, record.receipt);
        reportLoadToken += 1;
        reportOpenToken += 1;
        compareToken += 1;
      } else if (
        view.executedRequestKey
        && view.executedRequestKey === requestKey
        && view.execution
      ) {
        view = applyCompletedReceipt(view, requestKey, view.execution);
        reportLoadToken += 1;
        reportOpenToken += 1;
        compareToken += 1;
      }
    }
    renderSelection();
    return { builtChange, built, result, accepted };
  }

  async function onExecute() {
    if (view.previewPending) return null;
    const decision = executeDecision();
    if (!decision.ok) {
      const message = decision.error || "当前请求不能执行";
      if (decision.state === "completed" || decision.state === "inflight") {
        view = { ...view, notice: message, error: null };
      } else if (decision.state === "stale" && view.error) {
        view = { ...view, notice: view.notice || message, error: view.error };
      } else {
        view = { ...view, error: message, notice: message };
      }
      renderSelection();
      return null;
    }
    if (view.executePending) return null;
    const { ctx, builtChange, change, key, pendingExecute } = decision;
    const resolved = resolveExecuteCommand(view, ctx, change, pendingExecute, () => {
      executeCounter += 1;
      return `ui-recompute-${pageNonce}-${executeCounter}`;
    });
    if (!resolved.ok) {
      view = { ...view, notice: resolved.error };
      renderSelection();
      return null;
    }
    const source = {
      detector: view.detector || undefined,
      slot_start: Number(view.slotStart),
      slot_stop: Number(view.slotStop),
      setting: ctx.setting || undefined,
      repeat: ctx.repeat,
      commit_id: ctx.commitId,
    };
    if (!source.detector) delete source.detector;
    const built = buildExecuteCommand(view, ctx, change, resolved.pendingExecute.commandId, source);
    if (!built.ok) {
      view = { ...view, error: built.error, notice: built.error };
      renderSelection();
      return null;
    }
    const sendId = ++executeSendCounter;
    const sendChange = JSON.parse(JSON.stringify(change));
    const sendPreview = view.preview ? { ...view.preview } : null;
    const record = {
      key,
      commandId: resolved.pendingExecute.commandId,
      status: "inflight",
      path: built.path,
      body: built.body,
      sendId,
    };
    // Register before the first await so a concurrent click/call sees it.
    executeRecords.set(key, record);
    activeExecuteSendId = sendId;
    reportOpenToken += 1;
    compareToken += 1;
    const started = beginExecute(view, ctx, key);
    view = started.view;
    renderSelection();
    let result;
    let accepted;
    try {
      try {
        result = await api("POST", built.path, built.body);
      } catch (err) {
        result = {
          ok: false,
          status: 0,
          network: true,
          body: { detail: { code: "network_error", message: String(err?.message || err) } },
        };
      }
      const outcome = recordExecuteOutcome(record, result, {
        commandId: record.commandId,
        change: sendChange,
        preview: sendPreview,
      });
      // First judge the command result by its send-time key and command id,
      // then decide whether the current view may display it.
      const currentCtxKey = contextKey(context());
      const currentKey = currentExecuteKey();
      const hasValidPreview = Boolean(view.preview?.preview_digest) && !view.previewStale;
      const tokenCurrent = started.token.seq === view.seq
        && started.token.contextKey === view.contextKey
        && view.requestContextKey === started.token.contextKey
        && currentCtxKey === started.token.contextKey
        && started.token.resultEpoch === view.resultEpoch;
      const sameRequestNow = currentKey === key && hasValidPreview
        && currentCtxKey === started.token.contextKey && view.contextKey === currentCtxKey;
      if (tokenCurrent || (sameRequestNow && record.previewEpoch === view.resultEpoch)) {
        if (outcome.kind === "success" || outcome.kind === "rejected") {
          const base = tokenCurrent
            ? view
            : {
                ...view,
                requestContextKey: view.contextKey,
                executePending: true,
              };
          const token = tokenCurrent
            ? started.token
            : {
                seq: base.seq,
                resultEpoch: base.resultEpoch,
                contextKey: base.contextKey,
                requestContextKey: base.contextKey,
                kind: "execute",
                requestKey: key,
              };
          accepted = acceptExecuteResponse(base, token, result);
          view = accepted.view;
          reportLoadToken += 1;
          reportOpenToken += 1;
          compareToken += 1;
          // Render the confirmed or rejected outcome before refreshing the
          // saved report list; list latency/failure only affects options.
          renderSelection();
          if (accepted.accepted) {
            loadReports().catch(() => {});
          }
        } else {
          view = {
            ...view,
            executePending: false,
            requestContextKey: null,
            error: errorText(result),
            notice: unknownExecuteNotice(result, outcome, record.commandId),
          };
          accepted = { accepted: false, late: false };
        }
      } else {
        view = {
          ...view,
          staleIgnored: (view.staleIgnored || 0) + 1,
          ...(sameRequestNow && outcome.kind === "rejected" ? { previewStale: true } : {}),
        };
        accepted = { accepted: false, late: true };
      }
    } finally {
      // Release only this send's lock; another in-flight request keeps its own.
      if (executeRecords.get(key) === record && record.status === "inflight") {
        record.status = "unknown";
      }
      if (activeExecuteSendId === sendId) {
        activeExecuteSendId = null;
        if (view.executePending) {
          view = { ...view, executePending: false, requestContextKey: null };
        }
      }
      renderSelection();
    }
    return { builtChange, built, result, accepted };
  }

  async function loadReports() {
    const ctx = context();
    const built = buildReportsRequest(ctx);
    if (!built.ok) return null;
    const token = ++reportLoadToken;
    const ctxKey = view.contextKey;
    let result;
    try {
      result = await api("GET", built.path);
    } catch (err) {
      return null;
    }
    if (token !== reportLoadToken || view.contextKey !== ctxKey || contextKey(context()) !== ctxKey) return null;
    if (!result?.ok) return null;
    const reports = Array.isArray(result.body?.reports) ? result.body.reports : [];
    view = { ...view, reportList: reports };
    renderReportOptions();
    return reports;
  }

  function isPlainRecord(value) {
    return Boolean(value) && typeof value === "object" && !Array.isArray(value);
  }

  async function onOpenReport() {
    const reportId = reportSelect.value;
    if (!reportId) return null;
    const ctx = context();
    const built = reportOpenRequest(ctx, reportId);
    if (!built.ok) return null;
    const token = ++reportOpenToken;
    const ctxKey = view.contextKey;
    const resultEpoch = view.resultEpoch + 1;
    const seq = view.seq + 1;
    compareToken += 1;
    const cleared = replaceDisplayedResult(view, null);
    view = {
      ...cleared,
      seq,
      resultEpoch,
      pending: false,
      requestContextKey: null,
      previewPending: false,
      previewContextKey: null,
      selectedReportId: null,
      error: null,
      notice: `正在读取历史报告 ${reportId}…`,
    };
    renderSelection();
    let result;
    try {
      result = await api("GET", built.path);
    } catch (err) {
      result = {
        ok: false,
        status: 0,
        network: true,
        body: { detail: { code: "network_error", message: String(err?.message || err) } },
      };
    }
    if (
      token !== reportOpenToken
      || view.contextKey !== ctxKey
      || contextKey(context()) !== ctxKey
      || view.resultEpoch !== resultEpoch
    ) {
      return result;
    }
    const fail = (text) => {
      view = {
        ...view,
        selectedReportId: null,
        error: text,
        notice: `重新打开报告失败：${text}`,
      };
      renderSelection();
      return result;
    };
    if (!result?.ok) return fail(errorText(result));
    const body = result.body;
    if (!isPlainRecord(body)) return fail("响应缺少有效报告");
    const outerId = body.report_id;
    if (typeof outerId !== "string" || !outerId) return fail("响应缺少报告标识");
    if (outerId !== reportId) return fail(`报告标识不符：请求 ${reportId}，返回 ${outerId}`);
    if (!validReportBody(body.report)) return fail("响应缺少有效报告");
    const report = { ...body.report, report_id: body.report.report_id ?? outerId };
    if (typeof report.report_id !== "string" || !report.report_id) {
      return fail("响应缺少有效报告");
    } else if (report.report_id !== reportId) {
      return fail(`报告标识不符：请求 ${reportId}，报告为 ${report.report_id}`);
    }
    const displayed = replaceDisplayedResult(view, {
      source: "history",
      report,
      selectedReportId: reportId,
      comparison: report.comparison ?? null,
      execution: null,
      childBranch: null,
      childExperiment: null,
      previous: false,
    });
    const markerNote = body.needs_recompute ? "（旧报告标记：需重新计算，原件保留）" : "";
    view = {
      ...displayed,
      resultEpoch: view.resultEpoch + 1,
      selectedReportId: reportId,
      error: null,
      notice: `已重新打开报告 ${reportId}（${report?.source?.detector || "-"} 槽 ${report?.source?.slot_start ?? "-"}..${report?.source?.slot_stop ?? "-"}）${markerNote}`,
    };
    renderSelection();
    return result;
  }

  async function onCompareBranches() {
    const detector = view.detector;
    const ctx = { ...context(), detector: view.detector };
    const scope = [ctx.experimentId || "", ctx.branch || "", detector].join("|");
    const right = compareBranchSelect.value;
    const built = buildBranchCompareRequest(ctx, right);
    if (!built.ok) {
      view = { ...view, error: built.error, notice: built.error };
      renderSelection();
      return null;
    }
    const token = ++compareToken;
    const startEpoch = view.resultEpoch;
    view = { ...view, branchComparePending: true, notice: `正在对比分支结果 ${right}…` };
    renderSelection();
    let result;
    try {
      result = await api("GET", built.path);
    } catch (err) {
      result = {
        ok: false,
        status: 0,
        network: true,
        body: { detail: { code: "network_error", message: String(err?.message || err) } },
      };
    }
    if (token !== compareToken) return result;
    if (view.resultEpoch !== startEpoch) return result;
    const currentCtx = { ...context(), detector: view.detector };
    const currentScope = [
      currentCtx.experimentId || "",
      currentCtx.branch || "",
      view.detector,
    ].join("|");
    if (currentScope !== scope || view.detector !== detector) {
      view = {
        ...view,
        branchComparePending: false,
        notice: "分支对比响应到达时实验、分支或探测器已变化，已忽略；请重新点击对比",
      };
      renderSelection();
      return result;
    }
    // Commit-bound context refreshes (e.g. a finishing run) do not change
    // branch-head comparison semantics, but sync the view key before applying
    // so a later periodic sync does not clear the fresh comparison.
    if (view.contextKey !== contextKey(currentCtx)) {
      view = syncAnalysisContext(view, currentCtx);
      if (view.detector !== detector) {
        view = {
          ...view,
          branchComparePending: false,
          notice: "分支对比响应到达时探测器列表已变化，已忽略；请重新点击对比",
        };
        renderSelection();
        return result;
      }
    }
    if (!result.ok) {
      view = { ...view, branchComparePending: false, error: errorText(result), notice: `分支对比失败：${errorText(result)}` };
      renderSelection();
      return result;
    }
    view = {
      ...view,
      branchComparePending: false,
      branchComparison: result.body,
      error: null,
      notice: `分支对比完成：${result.body?.paired ? "可配对" : "独立轨迹"} · ${result.body?.summary?.rows ?? 0} 行`,
    };
    renderSelection();
    return result;
  }

  function onOpenChild() {
    if (!view.childBranch && !view.childExperiment) return;
    if (view.childBranch && typeof onOpenBranch === "function") {
      onOpenBranch(view.childBranch);
      return;
    }
    if (view.childExperiment && typeof onOpenExperiment === "function") {
      onOpenExperiment(view.childExperiment);
    }
  }

  function onExport(kind) {
    if (!view.report) {
      if (view.branchComparison && kind === "json") {
        save("branch-comparison.json", JSON.stringify(view.branchComparison, null, 2), "application/json");
        view = { ...view, notice: "已准备分支对比 JSON" };
        renderSelection();
        return;
      }
      const hasValidRecomputeTarget = view.resultSource === "recompute"
        && Boolean(view.execution || view.childBranch || view.childExperiment);
      if (hasValidRecomputeTarget) {
        view = { ...view, notice: "尚无分析报告可导出；请先执行离线分析或重算" };
        renderSelection();
      }
      return;
    }
    view = { ...view, notice: `已准备 ${view.report.source?.detector || ""} 槽 ${view.report.source?.slot_start}..${view.report.source?.slot_stop} 报告 ${kind.toUpperCase()}` };
    if (kind === "json") {
      save(exportName("json"), JSON.stringify(reportToExportJson(view.report), null, 2), "application/json");
    } else {
      save(exportName("csv"), reportToCsv(view.report), "text/csv");
    }
    renderSelection();
  }

  function changeUpdated(patch) {
    const changed = changedFields(patch);
    if (!Object.keys(changed).length) return;
    invalidateSelection({ ...changed, preview: null, previewStale: false, notice: "变更参数已修改，请重新预览" });
    renderSelection();
  }

  detectorSelect.addEventListener("change", () => {
    if (sameInputValue(view.detector, detectorSelect.value)) return;
    reportLoadToken += 1;
    reportOpenToken += 1;
    compareToken += 1;
    const cleared = replaceDisplayedResult(view, null);
    view = {
      ...cleared,
      detector: detectorSelect.value,
      seq: view.seq + 1,
      resultEpoch: view.resultEpoch + 1,
      pending: false,
      requestContextKey: null,
      reportList: [],
      selectedReportId: null,
      branchComparison: null,
      branchComparePending: false,
      resultSource: null,
      resultPrevious: false,
      preview: null,
      previewPending: false,
      previewStale: false,
      previewContextKey: null,
      executePending: false,
      error: null,
      notice: "探测器已切换，旧报告、预览与对比清空",
    };
    renderSelection();
  });
  slotStartInput.addEventListener("input", () => {
    const changed = changedFields({ slotStart: slotStartInput.value });
    if (!Object.keys(changed).length) return;
    invalidateSelection({ ...changed, preview: null, previewStale: false });
    renderSelection();
  });
  slotStopInput.addEventListener("input", () => {
    const changed = changedFields({ slotStop: slotStopInput.value });
    if (!Object.keys(changed).length) return;
    invalidateSelection({ ...changed, preview: null, previewStale: false });
    renderSelection();
  });
  addWindowBtn.addEventListener("click", () => {
    const periodNs = Number(context().periodS ? sToNs(context().periodS) : 40);
    windowRows.push({ name: `w${windowRows.length}`, start_ns: 0, stop_ns: periodNs });
    invalidateSelection({ windows: windowRows.map((w) => ({ ...w })), preview: null, previewStale: false });
    renderWindowEditor();
    renderSelection();
  });
  originalBtn.addEventListener("click", viewOriginalAction);
  runBtn.addEventListener("click", () => { onRun().catch(() => {}); });
  recomputeBtn.addEventListener("click", () => { onRecompute().catch(() => {}); });
  exportJsonBtn.addEventListener("click", () => onExport("json"));
  exportCsvBtn.addEventListener("click", () => onExport("csv"));
  changeKindSelect.addEventListener("change", () => {
    if (changeKindSelect.value === view.changeKind) return;
    invalidateSelection({
      changeKind: changeKindSelect.value,
      preview: null,
      previewStale: false,
      notice: "变更类型已切换，请设置参数并重新预览",
    });
    refreshRecomputeFields();
    renderSelection();
  });
  bandwidthInput.addEventListener("input", () => changeUpdated({ bandwidthMhz: bandwidthInput.value }));
  resetHistoryInput.addEventListener("change", () => changeUpdated({ resetHistory: resetHistoryInput.checked }));
  policyTargetInput.addEventListener("input", () => changeUpdated({ policyTarget: policyTargetInput.value }));
  policyGainInput.addEventListener("input", () => changeUpdated({ policyGain: policyGainInput.value }));
  policyOffsetInput.addEventListener("input", () => changeUpdated({ policyOffset: policyOffsetInput.value }));
  policyEffectiveInput.addEventListener("input", () => changeUpdated({ policyEffectiveSlot: policyEffectiveInput.value }));
  policyRandomSelect.addEventListener("change", () => changeUpdated({ policyRandom: policyRandomSelect.value }));
  policyBranchInput.addEventListener("input", () => changeUpdated({ policyBranchName: policyBranchInput.value }));
  paramInstanceInput.addEventListener("input", () => changeUpdated({ paramInstance: paramInstanceInput.value }));
  paramNameInput.addEventListener("input", () => changeUpdated({ paramName: paramNameInput.value }));
  paramValueInput.addEventListener("input", () => changeUpdated({ paramValue: paramValueInput.value }));
  previewBtn.addEventListener("click", () => { onPreview().catch(() => {}); });
  executeBtn.addEventListener("click", () => { onExecute().catch(() => {}); });
  openChildBtn.addEventListener("click", onOpenChild);
  compareBtn.addEventListener("click", () => { onCompareBranches().catch(() => {}); });
  reloadReportsBtn.addEventListener("click", () => { loadReports().catch(() => {}); });
  reportSelect.addEventListener("change", () => { onOpenReport().catch(() => {}); });
  timelineExportBtn.addEventListener("click", () => { onExportTimeline(); });

  function syncContext() {
    const ctx = context();
    const before = view.contextKey;
    const detectorBefore = view.detector;
    view = syncAnalysisContext(view, ctx);
    refreshDetectorOptions(ctx);
    refreshBranchOptions(ctx);
    refreshRecomputeFields();
    if (view.contextKey !== before || view.detector !== detectorBefore) {
      reportLoadToken += 1;
      reportOpenToken += 1;
      compareToken += 1;
    }
    if (view.contextKey !== before) {
      slotStartInput.value = String(view.slotStart);
      slotStopInput.value = String(view.slotStop);
      loadReports().catch(() => {});
    }
    renderSelection();
    return view;
  }

  refreshDetectorOptions(context());
  refreshBranchOptions(context());
  refreshRecomputeFields();
  renderWindowEditor();
  renderSelection();
  loadReports().catch(() => {});

  return {
    getView: () => view,
    getWindowRows: () => windowRows.map((w) => ({ ...w })),
    syncContext,
    runAnalysis: onRun,
    viewOriginal: viewOriginalAction,
    preview: onPreview,
    execute: onExecute,
    openReport: onOpenReport,
    compareBranches: onCompareBranches,
    reloadReports: loadReports,
    updateTimeline,
    locateInstruction: locateTimelineInstructionById,
    renderTimeline,
    setNotice: (text, kind = "") => {
      view = { ...view, notice: text, error: kind === "error" ? text : null };
      renderSelection();
    },
  };
}
