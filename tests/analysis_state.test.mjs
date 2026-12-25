/* P7A — offline analysis pure state tests: range endpoints, unit round-trip,
   invalid windows, stale response after branch switch, table stats and export. */
import test from "node:test";
import assert from "node:assert/strict";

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
  coverageSummary,
  createAnalysisView,
  executeRequestKey,
  flattenReportRows,
  formatDifference,
  nsToS,
  originalRecordSummary,
  parseSlotRange,
  parseWindows,
  previewPosition,
  recomputeAction,
  reportOpenRequest,
  reportTableStats,
  reportToCsv,
  reportToExportJson,
  resolveExecuteCommand,
  selectionSummary,
  sToNs,
  syncAnalysisContext,
  validityText,
  windowsToNs,
} from "../cvsim/lab/static/analysis_state.js";
import { initAnalysisPanel } from "../cvsim/lab/static/analysis_panel.js";

function context(overrides = {}) {
  return {
    experimentId: "exp-1",
    branch: "main",
    commitId: "commit-abc",
    setting: "default",
    repeat: 0,
    periodS: 40e-9,
    detectors: ["hd", "hd2"],
    ...overrides,
  };
}

function sampleReport(overrides = {}) {
  return {
    version: "analysis_report_v1",
    report_id: "rid-1234567890",
    read_only: true,
    source: {
      experiment_id: "exp-1",
      branch: "main",
      commit_id: "commit-abc",
      setting: "default",
      repeat: 0,
      detector: "hd",
      slot_start: 2,
      slot_stop: 4,
      slot_period_s: 40e-9,
      coverage: {
        2: { status: "available", reason: null, block_count: 1 },
        3: { status: "missing", reason: "waveform_not_delivered", block_count: 0 },
      },
      truncated: false,
    },
    windows: [{ name: "inner", start_s: 10e-9, stop_s: 30e-9, integration: "rectangular" }],
    rows: [
      {
        detector: "hd",
        setting: "default",
        repeat: 0,
        slot: 2,
        source: { commit_id: "commit-abc", block_id: "hd:slot:2" },
        windows: [
          {
            name: "inner",
            start_s: 82e-9,
            stop_s: 102e-9,
            unit: "voltage",
            original: 0.5,
            original_valid: true,
            original_reason: null,
            new: 0.75,
            new_valid: true,
            new_reason: null,
            difference: 0.25,
            difference_reason: null,
            quantized: true,
            exact_analog: false,
            calibration_version: "synthetic-v1",
          },
        ],
      },
    ],
    summary: {},
    missing: [{ detector: "hd", slot: 3, reason: "waveform_not_delivered" }],
    warnings: [],
    recompute_request: {
      experiment_id: "exp-1",
      branch: "main",
      commit_id: "commit-abc",
      detector: "hd",
      slot_start: 2,
      slot_stop: 4,
      setting: "default",
      repeat: 0,
      windows: [{ name: "inner", start_s: 10e-9, stop_s: 30e-9, integration: "rectangular" }],
    },
    ...overrides,
  };
}

test("slot_range_half_open_endpoints_and_units", () => {
  assert.deepEqual(parseSlotRange("2", "6"), { ok: true, slotStart: 2, slotStop: 6 });
  assert.deepEqual(parseSlotRange("0", "1"), { ok: true, slotStart: 0, slotStop: 1 });
  // stop is exclusive: equal or smaller ranges are rejected.
  assert.equal(parseSlotRange("4", "4").ok, false);
  assert.equal(parseSlotRange("5", "4").ok, false);
  assert.equal(parseSlotRange("-1", "4").ok, false);
  assert.equal(parseSlotRange("1.5", "4").ok, false);
  assert.equal(parseSlotRange("", "4").ok, false);
  assert.equal(parseSlotRange("abc", "4").ok, false);
  // ns <-> s round-trip keeps original storage precision.
  assert.ok(Math.abs(nsToS(10) - 1e-8) < 1e-22);
  assert.ok(Math.abs(sToNs(nsToS(12.5)) - 12.5) < 1e-9);
  const rows = parseWindows([{ name: "inner", start_ns: 10, stop_ns: 30 }], 40);
  assert.equal(rows.ok, true);
  assert.equal(rows.windows[0].start_s, 1e-8);
  assert.ok(Math.abs(rows.windows[0].stop_s - 3e-8) < 1e-22);
  const back = windowsToNs(rows.windows);
  assert.ok(Math.abs(back[0].start_ns - 10) < 1e-9);
  assert.ok(Math.abs(back[0].stop_ns - 30) < 1e-9);
});

test("invalid_windows_are_rejected_before_request", () => {
  assert.equal(parseWindows([{ name: "a", start_ns: 20, stop_ns: 20 }], 40).ok, false);
  assert.equal(parseWindows([{ name: "a", start_ns: -5, stop_ns: 10 }], 40).ok, false);
  assert.equal(parseWindows([{ name: "a", start_ns: 0, stop_ns: 41 }], 40).ok, false);
  assert.equal(parseWindows([{ name: "a", start_ns: NaN, stop_ns: 10 }], 40).ok, false);
  assert.equal(
    parseWindows([{ name: "a", start_ns: 0, stop_ns: 10 }, { name: "a", start_ns: 5, stop_ns: 15 }], 40).ok,
    false,
  );
  assert.equal(parseWindows([], 40).ok, false);
  // Valid boundary: full slot window [0, 40] is allowed.
  assert.equal(parseWindows([{ name: "full", start_ns: 0, stop_ns: 40 }], 40).ok, true);

  const view = createAnalysisView(context());
  view.windows = [{ name: "bad", start_ns: 30, stop_ns: 10 }];
  const built = buildAnalysisRequest(view, context());
  assert.equal(built.ok, false);
  assert.ok(built.error.includes("结束 > 起始"));
  view.windows = [{ name: "inner", start_ns: 10, stop_ns: 30 }];
  view.slotStart = "6";
  view.slotStop = "2";
  assert.equal(buildAnalysisRequest(view, context()).ok, false);
});

test("request_body_and_selection_summary", () => {
  const view = createAnalysisView(context());
  assert.equal(view.detector, "hd");
  assert.equal(view.slotStart, 0);
  assert.equal(view.slotStop, 2);
  const built = buildAnalysisRequest(view, context());
  assert.equal(built.ok, true);
  assert.equal(built.path, "/network/experiments/exp-1/branches/main/analysis/windows");
  assert.equal(built.body.detector, "hd");
  assert.equal(built.body.slot_start, 0);
  assert.equal(built.body.slot_stop, 2);
  assert.equal(built.body.commit_id, "commit-abc");
  assert.equal(built.body.windows.length, 1);
  assert.equal(built.body.windows[0].name, "inner");
  assert.ok(Math.abs(built.body.windows[0].start_s - 1e-8) < 1e-22);
  assert.ok(Math.abs(built.body.windows[0].stop_s - 3e-8) < 1e-22);
  assert.equal(built.body.windows[0].integration, "rectangular");
  const text = selectionSummary(view, context());
  assert.ok(text.includes("槽 [0, 2)"));
  assert.ok(text.includes("0..80 ns"));
  const bad = selectionSummary({ ...view, slotStart: 3, slotStop: 3 }, context());
  assert.ok(bad.includes("槽范围无效"));
});

test("late_response_after_branch_switch_is_ignored", () => {
  let view = createAnalysisView(context());
  const first = beginRequest(view, context());
  view = first.view;
  assert.equal(view.pending, true);
  // Switch branch/commit before the response arrives.
  const switched = syncAnalysisContext(view, context({ branch: "fork-0", commitId: "commit-child" }));
  assert.notEqual(switched.contextKey, view.contextKey);
  assert.equal(switched.report, null);
  assert.equal(switched.pending, false);
  const late = acceptAnalysisResponse(switched, first.token, { ok: true, body: sampleReport() });
  assert.equal(late.accepted, false);
  assert.equal(late.late, true);
  assert.equal(late.view.report, null);
  assert.equal(late.view.staleIgnored, 1);
  assert.ok(late.view.notice.includes("迟到的旧分支"));

  // A newer request's response is accepted; an older token for the same
  // context is still rejected by sequence number.
  const second = beginRequest(late.view, context({ branch: "fork-0", commitId: "commit-child" }));
  const ok = acceptAnalysisResponse(second.view, second.token, { ok: true, body: sampleReport() });
  assert.equal(ok.accepted, true);
  assert.equal(ok.view.report.report_id, "rid-1234567890");
  assert.equal(ok.view.pending, false);
  const wrongToken = acceptAnalysisResponse(
    { ...ok.view, seq: ok.view.seq + 1 },
    second.token,
    { ok: true, body: sampleReport({ report_id: "other" }) },
  );
  assert.equal(wrongToken.accepted, false);
  assert.equal(wrongToken.late, true);
  assert.equal(wrongToken.view.report.report_id, "rid-1234567890");

  const failed = acceptAnalysisResponse(
    second.view,
    second.token,
    { ok: false, status: 422, body: { detail: { code: "unknown_detector", message: "no" } } },
  );
  assert.equal(failed.accepted, false);
  assert.equal(failed.late, false);
  assert.ok(failed.view.error.includes("unknown_detector"));
});

test("context_sync_preserves_selection_and_valid_detector", () => {
  let view = createAnalysisView(context());
  assert.equal(view.detector, "hd");
  view = { ...view, detector: "hd2", report: sampleReport() };
  const same = syncAnalysisContext(view, context());
  assert.equal(same.detector, "hd2");
  assert.ok(same.report);
  const dropped = syncAnalysisContext(view, context({ detectors: ["hd"] }));
  assert.equal(dropped.detector, "hd");
  assert.equal(dropped.report, null);
});

test("flatten_rows_stats_and_missing_values_are_not_zero", () => {
  const report = sampleReport();
  const rows = flattenReportRows(report);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].slot, 2);
  assert.equal(rows[0].start_ns, 82);
  assert.equal(rows[0].stop_ns, 102);
  assert.equal(rows[0].unit, "voltage");
  assert.equal(rows[0].original, 0.5);
  assert.equal(rows[0].new_value, 0.75);
  assert.equal(rows[0].difference, 0.25);
  assert.equal(validityText(rows[0]), "有效/可比");

  const stats = reportTableStats(report);
  assert.equal(stats.rows, 1);
  assert.equal(stats.validCount, 1);
  assert.equal(stats.excludedCount, 0);
  assert.equal(stats.compared, 1);
  assert.deepEqual(stats.missingReasons, { waveform_not_delivered: 1 });
  assert.equal(stats.coverageComplete, false);

  // Missing new value and missing original stay null and are excluded, not zero.
  const partial = sampleReport({
    rows: [
      sampleReport().rows[0],
      {
        detector: "hd",
        setting: "default",
        repeat: 0,
        slot: 3,
        source: { commit_id: "commit-abc", block_id: "hd:slot:3" },
        windows: [
          {
            name: "inner",
            start_s: 122e-9,
            stop_s: 142e-9,
            unit: "voltage",
            original: null,
            original_valid: false,
            original_reason: "original_window_missing",
            new: null,
            new_valid: false,
            new_reason: "saturated_samples",
            difference: null,
            difference_reason: "saturated_samples",
          },
        ],
      },
    ],
  });
  const partialRows = flattenReportRows(partial);
  assert.equal(partialRows[1].original, null);
  assert.equal(partialRows[1].new_value, null);
  assert.equal(partialRows[1].difference, null);
  assert.equal(formatDifference(partialRows[1]), "不可比（saturated_samples）");
  assert.ok(validityText(partialRows[1]).includes("saturated_samples"));
  const partialStats = reportTableStats(partial);
  assert.equal(partialStats.validCount, 1);
  assert.equal(partialStats.excludedCount, 1);
  assert.deepEqual(partialStats.excludedReasons, { saturated_samples: 1 });
  const original = originalRecordSummary(partial);
  assert.equal(original.withOriginal, 1);
  assert.equal(original.missing, 1);
  assert.ok(original.text.includes("1/2"));
});

test("coverage_csv_json_export_and_recompute_hint", () => {
  const report = sampleReport();
  const cov = coverageSummary(report);
  assert.ok(cov.text.includes("commit-abc"));
  assert.ok(cov.text.includes("波形覆盖 1/2 槽"));
  assert.ok(cov.text.includes("waveform_not_delivered"));
  assert.deepEqual(cov.availableSlots, [2]);
  assert.deepEqual(cov.missingSlots, [3]);

  const csv = reportToCsv(report);
  const lines = csv.trim().split("\n");
  assert.equal(lines.length, 2);
  assert.ok(lines[0].startsWith("detector,setting,repeat,slot,source_commit_id"));
  assert.ok(lines[1].includes("voltage"));
  assert.ok(lines[1].includes("0.5"));
  assert.ok(lines[1].includes("0.75"));
  assert.ok(lines[1].includes("true"));

  const exported = reportToExportJson(report);
  assert.equal(exported.schema, "analysis_report_export_v1");
  assert.equal(exported.read_only, true);
  assert.equal(exported.source_commit_id, "commit-abc");
  assert.deepEqual(exported.recompute_request, report.recompute_request);

  const hint = recomputeAction({ connected: false, reason: "" });
  assert.equal(hint.enabled, false);
  assert.ok(!hint.reason.includes("P7B"));
  assert.ok(hint.reason.includes("持久实验"));
  const enabled = recomputeAction({ connected: true, enabled: true, reason: "" });
  assert.equal(enabled.enabled, true);
});

test("recompute_change_builders_validate_and_convert_units", () => {
  const view = createAnalysisView(context());
  const readout = buildRecomputeChange(view, context());
  assert.equal(readout.ok, true);
  assert.deepEqual(readout.change, {
    kind: "readout",
    channel: "hd",
    patch: { bandwidth_hz: 5e7 },
  });
  assert.equal(buildRecomputeChange({ ...view, bandwidthMhz: 0 }, context()).ok, false);
  assert.equal(buildRecomputeChange({ ...view, bandwidthMhz: "x" }, context()).ok, false);
  const reset = buildRecomputeChange({ ...view, resetHistory: true }, context());
  assert.equal(reset.change.patch.reset_history, true);

  const policy = buildRecomputeChange(
    {
      ...view,
      changeKind: "policy",
      policyTarget: "hd_i.phi",
      policyGain: 3,
      policyOffset: 0.25,
      policyEffectiveSlot: "3",
      policyRandom: "paired",
      policyBranchName: "gain-child",
    },
    context(),
  );
  assert.equal(policy.ok, true);
  assert.equal(policy.change.kind, "policy");
  assert.deepEqual(policy.change.policy_patch.controls["hd_i.phi"], {
    gain: 3,
    offset: 0.25,
  });
  assert.equal(policy.change.effective_from_slot, 3);
  assert.equal(policy.change.random_policy, "paired");
  assert.equal(policy.change.branch_name, "gain-child");
  assert.equal(
    buildRecomputeChange({ ...view, changeKind: "policy", policyTarget: "bad" }, context()).ok,
    false,
  );
  assert.equal(
    buildRecomputeChange(
      { ...view, changeKind: "policy", policyEffectiveSlot: "-1" },
      context(),
    ).ok,
    false,
  );
  assert.equal(
    buildRecomputeChange(
      { ...view, changeKind: "policy", policyGain: "NaN" },
      context(),
    ).ok,
    false,
  );

  const parameter = buildRecomputeChange(
    {
      ...view,
      changeKind: "parameter",
      paramInstance: "bs",
      paramName: "theta",
      paramValue: "-0.6",
    },
    context(),
  );
  assert.equal(parameter.ok, true);
  assert.equal(parameter.change.value, -0.6);
  assert.equal(parameter.change.instance, "bs");
  assert.equal(
    buildRecomputeChange({ ...view, changeKind: "parameter", paramInstance: "" }, context()).ok,
    false,
  );
  assert.equal(buildRecomputeChange({ ...view, changeKind: "unknown" }, context()).ok, false);
});

test("preview_request_stale_response_and_execute_command", () => {
  let view = createAnalysisView(context());
  view = { ...view, slotStart: "2", slotStop: "5" };
  const builtChange = buildRecomputeChange(view, context());
  assert.equal(builtChange.ok, true);
  const preview = buildPreviewRequest(view, context(), builtChange.change);
  assert.equal(preview.ok, true);
  assert.equal(
    preview.path,
    "/network/experiments/exp-1/branches/main/recompute/preview",
  );
  assert.equal(preview.body.slot_start, 2);
  assert.equal(preview.body.slot_stop, 5);
  assert.equal(preview.body.commit_id, "commit-abc");
  assert.equal(preview.body.change.kind, "readout");

  const began = beginPreview(view, context());
  view = began.view;
  assert.equal(view.previewPending, true);
  // A late preview response after switching branch must not overwrite state.
  const switched = syncAnalysisContext(view, context({ branch: "child", commitId: "c2" }));
  const late = acceptPreviewResponse(switched, began.token, { ok: true, body: { preview_digest: "x" } });
  assert.equal(late.accepted, false);
  assert.equal(late.late, true);
  assert.equal(late.view.preview, null);
  assert.equal(late.view.staleIgnored, 1);

  // Successful preview stores digest and plan; stale execute marks conflict.
  const ctx = context();
  let v2 = createAnalysisView(ctx);
  v2 = { ...v2, slotStart: "2", slotStop: "5" };
  const p2 = beginPreview(v2, ctx);
  const previewOk = acceptPreviewResponse(p2.view, p2.token, {
    ok: true,
    body: {
      category: "readout",
      execution: "local",
      preview_digest: "digest-1",
      history_start_slot: 1,
      checkpoint_slot: 1,
    },
  });
  assert.equal(previewOk.accepted, true);
  v2 = previewOk.view;
  assert.equal(v2.preview.preview_digest, "digest-1");
  assert.ok(v2.notice.includes("预览完成"));
  const execCtx = {
    ...ctx,
    version: 4,
    cursor: { setting: "default", phase: "acquired", slot: 2, completed_slots: 2 },
  };
  const command = buildExecuteCommand(v2, execCtx, builtChange.change, "cmd-1", preview.body);
  assert.equal(command.ok, true);
  assert.equal(command.body.op, "recompute");
  assert.equal(command.body.preview_digest, "digest-1");
  assert.equal(command.body.expected_head.version, 4);
  assert.equal(command.body.expected_head.cursor.slot, 2);
  assert.equal(command.body.source.slot_stop, 5);

  const execBegun = beginExecute(v2, execCtx);
  const stale = acceptExecuteResponse(execBegun.view, execBegun.token, {
    ok: false,
    status: 409,
    body: { detail: { code: "stale_preview", message: "preview changed" } },
  });
  assert.equal(stale.accepted, false);
  assert.equal(stale.view.previewStale, true);
  assert.equal(buildExecuteCommand(stale.view, execCtx, builtChange.change, "cmd-2").ok, false);
  assert.ok(stale.view.notice.includes("重新预览"));

  // Successful execute exposes report/comparison or child branch.
  const report = sampleReport({
    comparison: {
      paired: true,
      pairing: { paired: true, reason: "same_sample_grid_model_changed" },
      rows: [{
        key: { setting: "default", repeat: 0, channel: "hd", slot: 2, window: "inner" },
        slot: 2,
        channel: "hd",
        window: { name: "inner", start_s: 82e-9, stop_s: 102e-9 },
        left: { value: 0.5, valid: true, unit: "voltage", calibration_version: "synthetic-v1", reference_plane: "adc_input" },
        right: { value: 0.75, valid: true, unit: "voltage", calibration_version: "synthetic-v1", reference_plane: "adc_input" },
        difference: 0.25,
        difference_reason: null,
        paired: true,
      }],
      summary: {
        paired_valid: 1,
        left: { valid: 1, rows: 1, mean: 0.5 },
        right: { valid: 1, rows: 1, mean: 0.75 },
        mean_difference: 0.25,
        max_abs_difference: 0.25,
        first_divergence: { slot: 2, channel: "hd", window: "inner", left: 0.5, right: 0.75, time_s: 80e-9 },
        fallback_position: { execution: "local", recomputed_from_slot: 1, history_start_slot: 1, checkpoint_used: 1, truly_reused_slots: 1, replayed_prefix_slots: 0, new_model_slots: 2 },
      },
    },
  });
  const beg2 = beginExecute(v2, execCtx);
  const done = acceptExecuteResponse(beg2.view, beg2.token, {
    ok: true,
    body: {
      command_id: "cmd-1",
      status: "completed",
      detail: { report_id: "rid-1234567890", category: "readout", report, comparison: report.comparison },
    },
  });
  assert.equal(done.accepted, true);
  assert.equal(done.view.report.report_id, "rid-1234567890");
  assert.equal(done.view.comparison.paired, true);
  const rows = comparisonRows(done.view.comparison);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].difference, 0.25);
  assert.equal(rows[0].channel, "hd");
  const summaryText = comparisonSummaryText(done.view.comparison);
  assert.ok(summaryText.includes("可配对"));
  assert.ok(summaryText.includes("首次分歧"));
  assert.ok(summaryText.includes("真实回退位置"));

  // Independent comparison text only shows separate statistics.
  const independentText = comparisonSummaryText({
    paired: false,
    pairing: { paired: false, reason: "independent_random_policy" },
    rows: [],
    summary: {
      left: { valid: 2, mean: 0.1 },
      right: { valid: 2, mean: 0.2 },
      mean_difference: null,
    },
  });
  assert.ok(independentText.includes("仅分别统计"));
  assert.ok(independentText.includes("不计算逐样本差值"));

  // Policy execute surfaces child branch; late execute response is ignored.
  const policyView = {
    ...v2,
    preview: { preview_digest: "d2", category: "policy", execution: "branch" },
  };
  const beg3 = beginExecute(policyView, execCtx);
  const childDone = acceptExecuteResponse(beg3.view, beg3.token, {
    ok: true,
    body: {
      command_id: "cmd-3",
      status: "completed",
      detail: { branch: { branch: "child", branch_id: "exp-1/child" } },
    },
  });
  assert.equal(childDone.accepted, true);
  assert.equal(childDone.view.childBranch.branch, "child");
  assert.ok(childDone.view.notice.includes("子分支"));
  const lateExec = acceptExecuteResponse(childDone.view, beg3.token, { ok: true, body: {} });
  assert.equal(lateExec.late, true);
  assert.equal(lateExec.accepted, false);
});

test("report_reopen_and_branch_compare_requests", () => {
  const reports = buildReportsRequest(context());
  assert.equal(
    reports.path,
    "/network/experiments/exp-1/branches/main/recompute/reports",
  );
  const open = reportOpenRequest(context(), "rid-123");
  assert.equal(
    open.path,
    "/network/experiments/exp-1/branches/main/recompute/reports/rid-123",
  );
  const compare = buildBranchCompareRequest(context({ detectors: ["hd"] }), "child");
  assert.equal(compare.ok, true);
  assert.ok(compare.path.includes("/branches/main/compare?"));
  assert.ok(compare.path.includes("right_branch=child"));
  assert.ok(compare.path.includes("channel=hd"));
  assert.equal(buildBranchCompareRequest(context(), "").ok, false);
});


test("csv_unification_preserves_header_reason_and_seconds_precision", () => {
  const report = sampleReport({
    rows: [
      {
        detector: "hd",
        setting: "default",
        repeat: 0,
        slot: 2,
        source: { commit_id: "commit-abc", block_id: "hd:slot:2" },
        windows: [
          {
            name: "inner",
            start_s: 82.123456789e-9,
            stop_s: 102.123456789e-9,
            unit: "voltage",
            original: 1.0,
            original_valid: true,
            original_reason: null,
            new: 1.5,
            new_valid: true,
            new_reason: null,
            difference: 0.5,
            difference_reason: "saturated_samples",
            quantized: true,
            exact_analog: false,
            calibration_version: "v1",
          },
        ],
      },
    ],
  });
  const lines = reportToCsv(report).trim().split("\n");
  const header = lines[0].split(",");
  assert.deepEqual(header, [
    "detector", "setting", "repeat", "slot", "source_commit_id", "source_block_id",
    "window", "start_s", "stop_s", "unit", "original", "original_valid",
    "original_reason", "new", "new_valid", "new_reason", "difference",
    "difference_reason", "quantized", "exact_analog", "calibration_version",
  ]);
  const cells = lines[1].split(",");
  assert.equal(cells.length, header.length);
  assert.equal(cells[header.indexOf("difference_reason")], "saturated_samples");
  assert.equal(cells[header.indexOf("start_s")], String(82.123456789e-9));
  assert.equal(cells[header.indexOf("stop_s")], String(102.123456789e-9));
  const flat = flattenReportRows(report)[0];
  assert.equal(flat.start_s, 82.123456789e-9);
  assert.equal(flat.stop_s, 102.123456789e-9);
});


test("late_responses_never_clear_newer_pending_requests", () => {
  const ctx = context();
  const base = createAnalysisView(ctx);
  const r1 = beginRequest(base, ctx);
  const r2 = beginRequest(r1.view, ctx);
  const lateRun = acceptAnalysisResponse(r2.view, r1.token, {
    ok: true,
    body: sampleReport({ report_id: "older" }),
  });
  assert.equal(lateRun.late, true);
  assert.equal(lateRun.accepted, false);
  assert.equal(lateRun.view.pending, true);
  assert.equal(lateRun.view.report, null);
  assert.equal(lateRun.view.seq, r2.view.seq);

  const p1 = beginPreview(base, ctx);
  const p2 = beginPreview(p1.view, ctx);
  const latePreview = acceptPreviewResponse(p2.view, p1.token, {
    ok: true,
    body: { preview_digest: "old" },
  });
  assert.equal(latePreview.late, true);
  assert.equal(latePreview.view.previewPending, true);
  assert.equal(latePreview.view.preview, null);
  const okPreview = acceptPreviewResponse(p2.view, p2.token, {
    ok: true,
    body: { preview_digest: "new", category: "readout", execution: "local" },
  });
  assert.equal(okPreview.accepted, true);
  assert.equal(okPreview.view.previewPending, false);
  assert.equal(okPreview.view.previewContextKey, null);

  const execCtx = { ...ctx, version: 2, cursor: { completed_slots: 2 } };
  const e1 = beginExecute(base, execCtx);
  const e2 = beginExecute(e1.view, execCtx);
  const lateExec = acceptExecuteResponse(e2.view, e1.token, {
    ok: true,
    body: { command_id: "old", status: "completed", detail: {} },
  });
  assert.equal(lateExec.late, true);
  assert.equal(lateExec.view.executePending, true);
  assert.equal(lateExec.view.execution, null);
});

test("context_sync_and_detector_change_clear_stale_reports_and_comparison", () => {
  const report = sampleReport();
  const rich = {
    ...createAnalysisView(context()),
    report,
    comparison: report.summary,
    preview: { preview_digest: "old" },
    reportList: [{ report_id: "r1" }],
    selectedReportId: "r1",
    branchComparison: { paired: true, rows: [] },
    branchComparePending: true,
    execution: { command_id: "c" },
    childBranch: { branch: "child" },
    pending: true,
    requestContextKey: "old",
    previewPending: true,
    previewContextKey: "old",
    previewStale: true,
    executePending: true,
  };
  const detectorChanged = syncAnalysisContext(rich, context({ detectors: ["hd2"] }));
  assert.equal(detectorChanged.detector, "hd2");
  assert.equal(detectorChanged.seq, rich.seq + 1);
  assert.equal(detectorChanged.report, null);
  assert.equal(detectorChanged.comparison, null);
  assert.equal(detectorChanged.preview, null);
  assert.equal(detectorChanged.previewPending, false);
  assert.equal(detectorChanged.previewContextKey, null);
  assert.equal(detectorChanged.executePending, false);
  assert.equal(detectorChanged.pending, false);
  assert.equal(detectorChanged.requestContextKey, null);
  assert.deepEqual(detectorChanged.reportList, []);
  assert.equal(detectorChanged.selectedReportId, null);
  assert.equal(detectorChanged.branchComparison, null);
  assert.equal(detectorChanged.branchComparePending, false);
  assert.equal(detectorChanged.execution, null);
  assert.equal(detectorChanged.childBranch, null);

  const switched = syncAnalysisContext(rich, context({ branch: "child", commitId: "c2" }));
  assert.equal(switched.pending, false);
  assert.equal(switched.requestContextKey, null);
  assert.equal(switched.branchComparison, null);
  assert.equal(switched.branchComparePending, false);
  assert.equal(switched.previewContextKey, null);
  assert.equal(switched.executePending, false);
  assert.equal(switched.reportList.length, 0);
  assert.equal(switched.execution, null);
});

test("preview_position_separates_selection_model_effective_and_recompute_start", () => {
  const frozen = {
    preview_kind: "feedback_resim",
    category: "control_gain",
    operation: "control_gain",
    effective_from_slot: 0,
    model_effective_slot: 0,
    recomputed_from_slot: 0,
    first_affected_slot: 2,
    slot_range: [4, 6],
    selection_range: [4, 6],
    display_range: [4, 6],
    change_summary: { kind: "control_gain", operation: "control_gain", selection_scope: "display_only" },
  };
  const frozenPos = previewPosition(frozen);
  assert.deepEqual(frozenPos.selectionRange, [4, 6]);
  assert.deepEqual(frozenPos.displayRange, [4, 6]);
  assert.equal(frozenPos.effectiveFromSlot, 0);
  assert.equal(frozenPos.modelEffectiveSlot, 0);
  assert.equal(frozenPos.recomputedFromSlot, 0);
  assert.equal(frozenPos.firstAffectedSlot, 2);
  assert.equal(frozenPos.selectionScope, "display_only");
  assert.ok(frozenPos.note.includes("自槽 0 生效"));
  assert.ok(frozenPos.note.includes("选区只限制结果显示"));

  const ctx = context();
  const began = beginPreview(createAnalysisView(ctx), ctx);
  const accepted = acceptPreviewResponse(began.view, began.token, {
    ok: true,
    body: {
      ...frozen,
      preview_digest: "frozen-digest",
      history_start_slot: 0,
      checkpoint_slot: 4,
    },
  });
  assert.equal(accepted.accepted, true);
  assert.ok(accepted.view.notice.includes("预览完成"));
  assert.ok(accepted.view.notice.includes("选区 [4, 6)"));
  assert.ok(accepted.view.notice.includes("模型生效槽 0"));
  assert.ok(accepted.view.notice.includes("重算起点槽 0"));
  assert.ok(accepted.view.notice.includes("首个可能受影响槽 2"));
  assert.ok(accepted.view.notice.includes("冻结配置变更自槽 0 生效"));

  const policy = {
    preview_kind: "policy_branch",
    category: "policy",
    operation: "future_policy",
    effective_from_slot: 4,
    model_effective_slot: 4,
    recomputed_from_slot: 4,
    first_affected_slot: 4,
    slot_range: [4, 8],
    selection_range: [4, 6],
    display_range: [4, 8],
    change_summary: { kind: "policy", operation: "future_policy" },
  };
  const policyPos = previewPosition(policy);
  assert.deepEqual(policyPos.selectionRange, [4, 6]);
  assert.deepEqual(policyPos.displayRange, [4, 8]);
  assert.equal(policyPos.effectiveFromSlot, 4);
  assert.equal(policyPos.modelEffectiveSlot, 4);
  assert.equal(policyPos.recomputedFromSlot, 4);
  assert.ok(policyPos.note.includes("未来策略"));
  assert.ok(policyPos.note.includes("已排队指令保持不变"));

  const summaryText = comparisonSummaryText({
    paired: true,
    pairing: { paired: true, reason: "same_seed_feedback_resimulation" },
    summary: {
      left: { valid: 1, rows: 1, mean: 1 },
      right: { valid: 1, rows: 1, mean: 2 },
      paired_valid: 1,
      mean_difference: 1,
      max_abs_difference: 1,
      first_divergence: { slot: 2, channel: "hd2", window: "full", left: 1, right: 2, time_s: 80e-9 },
      fallback_position: {
        execution: "feedback_resim",
        category: "control_gain",
        operation: "control_gain",
        effective_from_slot: 0,
        model_effective_slot: 0,
        recomputed_from_slot: 0,
        selection_range: [4, 6],
        slot_range: [4, 6],
        first_different_phase_slot: 2,
        first_optical_difference_slot: 3,
        first_actual_difference: { slot: 2, reason: null },
      },
    },
  });
  assert.ok(summaryText.includes("类别 control_gain"));
  assert.ok(summaryText.includes("操作 control_gain"));
  assert.ok(summaryText.includes("模型生效槽 0"));
  assert.ok(summaryText.includes("重算起点槽 0"));
  assert.ok(summaryText.includes("选区 [4, 6)"));
  assert.ok(summaryText.includes("首次实际差异：首次相移槽 2 · 测量槽 3 · 首次指令差异：无"));
});

test("p82_window_change_carries_selected_channel", () => {
  const ctx = context({ detector: "hd2", detectors: ["hd1", "hd2"] });
  const view = createAnalysisView(ctx);
  const built = buildRecomputeChange(
    {
      ...view,
      changeKind: "window",
      windows: [
        { name: "shared", start_ns: 10, stop_ns: 30, integration: "rectangular" },
      ],
    },
    ctx,
  );
  assert.equal(built.ok, true);
  assert.equal(built.change.kind, "window");
  assert.equal(built.change.channel, "hd2");
  assert.equal(built.change.windows.length, 1);
  assert.equal(built.change.windows[0].name, "shared");
  assert.equal(built.change.windows[0].integration, "rectangular");
  assert.ok(Math.abs(built.change.windows[0].start_s - 1e-8) < 1e-22);
  assert.ok(Math.abs(built.change.windows[0].stop_s - 3e-8) < 1e-22);
  assert.ok(built.summary.includes("hd2"));
  const noChannel = buildRecomputeChange(
    {
      ...view,
      detector: "",
      changeKind: "window",
      windows: [
        { name: "shared", start_ns: 10, stop_ns: 30, integration: "rectangular" },
      ],
    },
    ctx,
  );
  assert.equal(noChannel.ok, false);
  const preview = buildPreviewRequest(view, ctx, built.change);
  assert.equal(preview.ok, true);
  assert.equal(preview.path, "/network/experiments/exp-1/branches/main/recompute/preview");
  assert.equal(preview.body.detector, "hd2");
  assert.equal(preview.body.change.channel, "hd2");
});

test("p82_first_difference_display_separates_command_phase_measurement", () => {
  const text = comparisonSummaryText({
    paired: true,
    pairing: { paired: true, reason: "same_seed_feedback_resimulation" },
    summary: {
      left: { valid: 8, rows: 8, mean: 1 },
      right: { valid: 8, rows: 8, mean: 1 },
      paired_valid: 8,
      mean_difference: 0,
      max_abs_difference: 0,
      first_divergence: null,
      fallback_position: {
        execution: "branch",
        category: "policy",
        operation: "future_policy",
        effective_from_slot: 4,
        model_effective_slot: 4,
        recomputed_from_slot: 4,
        selection_range: [4, 6],
        slot_range: [4, 6],
        first_different_phase_slot: null,
        first_optical_difference_slot: null,
        first_actual_difference: {
          slot: null,
          reason: "control_only_difference",
          phase: null,
          measurement: null,
          first_control_issuance_slot: 4,
          first_control_target_slot: 9,
          control: {
            slot: 4,
            issuance_slot: 4,
            source_slot: 2,
            target_slot: 9,
            target: "pm1.theta",
            original: 1.8236328125,
            new: 2.58544921875,
            still_in_flight: true,
            change: "changed",
          },
        },
      },
    },
  });
  assert.ok(text.includes("首次指令差异：发令槽 4 · 目标槽 9 · pm1.theta"));
  assert.ok(text.includes("仍在途"));
  assert.ok(text.includes("首次相移槽 -"));
  assert.ok(text.includes("测量槽 -"));
  assert.ok(text.includes("control_only_difference"));
  assert.ok(!text.includes("首次实际差异：首次相移槽 - · 测量槽 - · 首次指令差异：无"));
});

test("successful_execute_is_idempotent_until_change_or_preview_changes", () => {
  const ctx = {
    ...context(),
    version: 4,
    cursor: { setting: "default", phase: "acquired", slot: 2, completed_slots: 2 },
  };
  let view = createAnalysisView(ctx);
  view = { ...view, slotStart: "2", slotStop: "5", bandwidthMhz: 50 };
  const builtChange = buildRecomputeChange(view, ctx);
  assert.equal(builtChange.ok, true);
  const change = builtChange.change;
  const p1 = beginPreview(view, ctx);
  const preview1 = acceptPreviewResponse(p1.view, p1.token, {
    ok: true,
    body: { category: "readout", execution: "local", preview_digest: "digest-1" },
  });
  view = preview1.view;

  const allocated = [];
  const allocate = () => {
    const id = `cmd-${allocated.length + 1}`;
    allocated.push(id);
    return id;
  };
  const first = resolveExecuteCommand(view, ctx, change, null, allocate);
  assert.equal(first.ok, true);
  assert.equal(first.pendingExecute.commandId, "cmd-1");
  assert.equal(first.pendingExecute.key, executeRequestKey(view, change, ctx));

  // A retry after failure reuses the same command_id and request key.
  const retry = resolveExecuteCommand(view, ctx, change, first.pendingExecute, allocate);
  assert.equal(retry.ok, true);
  assert.equal(retry.pendingExecute.commandId, "cmd-1");
  assert.equal(allocated.length, 1);

  const built = buildExecuteCommand(view, ctx, change, first.pendingExecute.commandId);
  assert.equal(built.ok, true);
  assert.equal(built.body.command_id, "cmd-1");

  // A server error does not mark the request as executed; retry keeps the id.
  const failBegun = beginExecute(view, ctx, first.pendingExecute.key);
  const failed = acceptExecuteResponse(failBegun.view, failBegun.token, {
    ok: false,
    status: 500,
    body: { detail: { code: "boom", message: "execute failed" } },
  });
  assert.equal(failed.accepted, false);
  assert.equal(failed.view.executedRequestKey, null);

  // After success the same preview/change must not allocate a second command_id.
  const begun = beginExecute(view, ctx, first.pendingExecute.key);
  const done = acceptExecuteResponse(begun.view, begun.token, {
    ok: true,
    body: {
      command_id: "cmd-1",
      status: "completed",
      detail: { report_id: "rid-1", category: "readout", report: sampleReport() },
    },
  });
  assert.equal(done.accepted, true);
  assert.equal(done.view.executedRequestKey, first.key);
  const again = resolveExecuteCommand(done.view, ctx, change, null, allocate);
  assert.equal(again.ok, false);
  assert.ok(again.error.includes("本次重算已完成。修改参数并重新预览后可再次执行。"));
  assert.equal(allocated.length, 1);
  assert.equal(buildExecuteCommand(done.view, ctx, change, "cmd-should-not-build").ok, false);

  // A changed preview digest allows a new request and a new command_id.
  const p2 = beginPreview(done.view, ctx);
  const preview2 = acceptPreviewResponse(p2.view, p2.token, {
    ok: true,
    body: { category: "readout", execution: "local", preview_digest: "digest-2" },
  });
  view = preview2.view;
  const next = resolveExecuteCommand(view, ctx, change, null, allocate);
  assert.equal(next.ok, true);
  assert.equal(next.pendingExecute.commandId, "cmd-2");
  assert.equal(allocated.length, 2);

  // Changing parameters changes the request key as well.
  const updatedChange = buildRecomputeChange({ ...view, bandwidthMhz: 80 }, ctx).change;
  assert.notEqual(
    executeRequestKey(view, updatedChange, ctx),
    executeRequestKey(view, change, ctx),
  );
});

function parseCsvRows(text) {
  const rows = [];
  let row = [];
  let field = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i += 1;
        } else {
          quoted = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"') {
      quoted = true;
    } else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\n") {
      row.push(field);
      field = "";
      rows.push(row);
      row = [];
    } else {
      field += ch;
    }
  }
  if (field !== "" || row.length) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

test("csv_export_escapes_rfc4180_and_guards_formula_prefixes", () => {
  const report = sampleReport({
    rows: [{
      detector: "=SUM(A1:A2)",
      setting: "+cmd",
      repeat: 0,
      slot: 2,
      source: { commit_id: 'c,"q"', block_id: "b\r\n1" },
      windows: [{
        name: 'w\r"x,',
        start_s: 1e-9,
        stop_s: 2e-9,
        unit: "@unit",
        original: -1.5,
        original_valid: true,
        original_reason: "-reason",
        new: 2.5,
        new_valid: true,
        new_reason: null,
        difference: -4,
        difference_reason: '=HYPERLINK("x")',
        quantized: true,
        exact_analog: false,
        calibration_version: "v1",
      }],
    }],
  });
  const csv = reportToCsv(report);
  assert.ok(csv.includes('"c,""q"""'), "comma and quotes must be RFC4180 escaped");
  assert.ok(csv.includes('"b\r\n1"'), "CR/LF fields must be quoted and kept verbatim");
  assert.ok(csv.includes('"w\r""x,"'), "CR and quote and comma must be escaped");
  const rows = parseCsvRows(csv);
  assert.equal(rows.length, 2);
  const header = rows[0];
  const cells = rows[1];
  assert.equal(cells.length, header.length);
  const cell = (name) => cells[header.indexOf(name)];
  assert.equal(cell("detector"), "'=SUM(A1:A2)");
  assert.equal(cell("setting"), "'+cmd");
  assert.equal(cell("source_commit_id"), 'c,"q"');
  assert.equal(cell("source_block_id"), "b\r\n1");
  assert.equal(cell("window"), 'w\r"x,');
  assert.equal(cell("unit"), "'@unit");
  assert.equal(cell("original"), "-1.5");
  assert.equal(cell("original_reason"), "'-reason");
  assert.equal(cell("new"), "2.5");
  assert.equal(cell("difference"), "-4");
  assert.equal(cell("difference_reason"), '\'=HYPERLINK("x")');
});


// ---------------------------------------------------------------------------
// P8.3 panel retry identity: minimal fake DOM, real initAnalysisPanel wiring
// ---------------------------------------------------------------------------

const P83_COMPLETED_NOTICE = "本次重算已完成。修改参数并重新预览后可再次执行。";

function createP83FakeDom() {
  class FakeNode {
    constructor(tag, props = {}, children = []) {
      this.nodeType = 1;
      this.tagName = String(tag || "div").toUpperCase();
      this.props = { ...props };
      this.attributes = new Map();
      for (const [key, value] of Object.entries(props)) {
        if (value === undefined || value === null) continue;
        this.attributes.set(key, String(value));
      }
      this.children = [];
      this.listeners = new Map();
      this._text = "";
      this.className = String(props.class || "");
      this.id = String(props.id || "");
      this.value = props.value === undefined ? "" : String(props.value);
      this.checked = Boolean(props.checked);
      this.disabled = Boolean(props.disabled);
      this.hidden = Boolean(props.hidden);
      this.title = String(props.title || "");
      this.dataset = {};
      for (const [key, value] of Object.entries(props)) {
        if (!key.startsWith("data-")) continue;
        const camel = key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        this.dataset[camel] = String(value);
      }
      this._append(children);
    }

    _append(children) {
      for (const child of children.flat(Infinity)) {
        if (child === null || child === undefined || child === false) continue;
        if (typeof child === "object") {
          child.parent = this;
          this.children.push(child);
        } else {
          this.children.push({ nodeType: 3, textContent: String(child), children: [] });
        }
      }
    }

    get textContent() {
      if (this._text) return this._text;
      return this.children.map((child) => child.textContent || "").join("");
    }

    set textContent(value) {
      this._text = String(value ?? "");
      this.children = [];
    }

    append(...children) {
      this._text = "";
      this._append(children);
    }

    replaceChildren(...children) {
      this.children = [];
      this._text = "";
      this._append(children);
    }

    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }

    dispatchEvent(event) {
      for (const fn of this.listeners.get(event.type) || []) fn(event);
    }

    dispatch(type) {
      this.dispatchEvent({ type, target: this });
    }

    setAttribute(key, value) {
      this.attributes.set(key, String(value));
      if (key === "class") this.className = String(value);
      if (key === "id") this.id = String(value);
    }

    removeAttribute(key) {
      this.attributes.delete(key);
    }

    getAttribute(key) {
      return this.attributes.has(key) ? this.attributes.get(key) : null;
    }

    focus() {}

    scrollIntoView() {}

    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    }

    querySelectorAll(selector) {
      const matches = (node) => {
        if (!node || node.nodeType === 3) return false;
        if (selector.startsWith("#")) return node.id === selector.slice(1);
        const classMatch = selector.match(/^\.([\w-]+)(?:\[([\w-]+)\])?$/);
        if (classMatch) {
          const classes = String(node.className || "").split(/\s+/);
          if (!classes.includes(classMatch[1])) return false;
          return classMatch[2] ? node.attributes.has(classMatch[2]) : true;
        }
        return false;
      };
      const found = [];
      const walk = (node) => {
        for (const child of node.children || []) {
          if (matches(child)) found.push(child);
          walk(child);
        }
      };
      walk(this);
      return found;
    }
  }
  const root = new FakeNode("div", {});
  const h = (tag, props = {}, ...children) => new FakeNode(tag, props, children);
  const previousDocument = globalThis.document;
  globalThis.document = {
    createTextNode: (text) => ({ nodeType: 3, textContent: String(text), children: [] }),
  };
  return {
    root,
    h,
    byId(id) { return root.querySelector(`#${id}`); },
    restore() {
      if (previousDocument === undefined) delete globalThis.document;
      else globalThis.document = previousDocument;
    },
  };
}

function p83PreviewBody(digest) {
  return {
    preview_digest: digest,
    category: "readout",
    operation: "readout",
    execution: "local",
    slot_range: [0, 2],
    selection_range: [0, 2],
    display_range: [0, 2],
    history_start_slot: 0,
    checkpoint_slot: 0,
    commit_id: "commit-abc",
    commit_version: 4,
    setting: "default",
  };
}

function p83ExecuteReceipt(commandId, extra = {}) {
  const reportId = extra.reportId || "report-1234567890";
  const report = sampleReport({
    report_id: reportId,
    source: {
      ...sampleReport().source,
      detector: "hd1",
      slot_start: 0,
      slot_stop: 2,
    },
    rows: [],
  });
  return {
    ok: true,
    status: 200,
    body: {
      command_id: commandId,
      status: "completed",
      duplicate: false,
      detail: {
        report_id: reportId,
        category: extra.category || "readout",
        execution: "local",
        report,
        comparison: report.comparison || null,
        ...(extra.detail || {}),
      },
    },
  };
}

function p83NetworkError() {
  return {
    ok: false,
    status: 0,
    network: true,
    body: { detail: { code: "network_error", message: "simulated reply loss" } },
  };
}

function p83PanelHarness(context = {}, options = {}) {
  const dom = createP83FakeDom();
  const calls = [];
  const ctxRef = {
    current: {
      experimentId: "exp-1",
      branch: "main",
      commitId: "commit-abc",
      version: 4,
      cursor: { setting: "default", phase: "acquired", slot: 2, completed_slots: 2 },
      setting: "default",
      repeat: 0,
      periodS: 40e-9,
      detectors: ["hd1", "hd2"],
      ...context,
    },
  };
  let responder = async () => ({ ok: true, status: 200, body: { reports: [] } });
  const api = async (method, path, body) => {
    const entry = {
      method,
      path,
      body: body === undefined ? undefined : JSON.parse(JSON.stringify(body)),
    };
    calls.push(entry);
    return responder(method, path, entry.body, entry);
  };
  const download = typeof options.download === "function" ? options.download : () => {};
  const onOpenBranch = typeof options.onOpenBranch === "function" ? options.onOpenBranch : null;
  const onOpenExperiment = typeof options.onOpenExperiment === "function" ? options.onOpenExperiment : null;
  const panel = initAnalysisPanel({
    root: dom.root,
    h: dom.h,
    api,
    getContext: () => ctxRef.current,
    recompute: () => ({ connected: true, enabled: true }),
    download,
    onOpenBranch,
    onOpenExperiment,
  });
  return {
    dom,
    panel,
    calls,
    ctxRef,
    setResponder(fn) { responder = fn; },
    posts(filter) {
      return calls.filter((c) => c.method === "POST" && filter(c));
    },
    previews() { return this.posts((c) => c.path.includes("/recompute/preview")); },
    executes() { return this.posts((c) => c.path.includes("/recompute/execute")); },
    notice() { return dom.byId("analysis-notice")?.textContent || ""; },
    executeDisabled() { return Boolean(dom.byId("analysis-execute-btn")?.disabled); },
    executeTitle() { return dom.byId("analysis-execute-btn")?.title || ""; },
    close() { dom.restore(); },
  };
}

function p83ReadoutResponder(state) {
  return async (method, path, body) => {
    if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
    if (path.includes("/recompute/preview")) {
      if (typeof state.preview === "function") return state.preview(body);
      return { ok: true, status: 200, body: p83PreviewBody(state.digest || "digest-1") };
    }
    if (path.includes("/recompute/execute")) {
      if (typeof state.execute === "function") return state.execute(body);
      return p83ExecuteReceipt(body.command_id);
    }
    return { ok: false, status: 404, body: null };
  };
}

test("p83_lost_reply_direct_and_same_preview_retry_reuse_command_id", async () => {
  // Row 1: lost reply then direct execute reuses the same command id.
  const direct = p83PanelHarness();
  try {
    let executes = 0;
    direct.setResponder(p83ReadoutResponder({
      execute(body) {
        executes += 1;
        return executes === 1 ? p83NetworkError() : p83ExecuteReceipt(body.command_id);
      },
    }));
    await direct.panel.preview();
    assert.equal(direct.previews().length, 1);
    assert.equal("command_id" in direct.previews()[0].body, false);
    await direct.panel.execute();
    assert.ok(direct.notice().includes("网络错误"));
    assert.equal(direct.executeDisabled(), false);
    await direct.panel.execute();
    const requests = direct.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
    assert.deepEqual(requests[0].body, requests[1].body);
    assert.ok(direct.notice().includes(P83_COMPLETED_NOTICE));
    assert.equal(direct.executeDisabled(), true);
    assert.equal(direct.executeTitle(), P83_COMPLETED_NOTICE);
  } finally {
    direct.close();
  }

  // Row 2: lost reply then unchanged re-preview (once or more) keeps the id.
  const retry = p83PanelHarness();
  try {
    let executes = 0;
    retry.setResponder(p83ReadoutResponder({
      digest: "same-digest",
      execute(body) {
        executes += 1;
        return executes === 1 ? p83NetworkError() : p83ExecuteReceipt(body.command_id);
      },
    }));
    await retry.panel.preview();
    await retry.panel.execute();
    await retry.panel.preview();
    await retry.panel.preview();
    const previews = retry.previews();
    assert.equal(previews.length, 3);
    assert.ok(previews.every((item) => !("command_id" in item.body)));
    await retry.panel.execute();
    const requests = retry.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
    assert.deepEqual(requests[0].body, requests[1].body);
    assert.ok(retry.notice().includes(P83_COMPLETED_NOTICE));
    assert.equal(retry.executeDisabled(), true);
  } finally {
    retry.close();
  }
});

test("p83_preview_failure_and_late_responses_preserve_pending_command", async () => {
  const h = p83PanelHarness();
  try {
    let executes = 0;
    let previews = 0;
    h.setResponder(p83ReadoutResponder({
      preview() {
        previews += 1;
        if (previews === 2) {
          return {
            ok: false,
            status: 500,
            body: { detail: { code: "preview_boom", message: "preview failed" } },
          };
        }
        return { ok: true, status: 200, body: p83PreviewBody("digest-1") };
      },
      execute(body) {
        executes += 1;
        return executes === 1 ? p83NetworkError() : p83ExecuteReceipt(body.command_id);
      },
    }));
    await h.panel.preview();
    await h.panel.execute();
    await h.panel.preview(); // failure
    assert.ok(h.notice().includes("重算预览失败"));
    assert.equal(h.executeDisabled(), true);
    await h.panel.preview(); // recovery with same digest
    assert.equal(h.executeDisabled(), false);
    await h.panel.execute();
    const requests = h.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
  } finally {
    h.close();
  }

  // Late preview response after branch switch must not clear or overwrite.
  const late = p83PanelHarness();
  try {
    let releasePreview;
    let previewCalls = 0;
    let executes = 0;
    late.setResponder(async (method, path, body) => {
      if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
      if (path.includes("/recompute/preview")) {
        previewCalls += 1;
        if (previewCalls === 2) {
          return new Promise((resolve) => { releasePreview = resolve; });
        }
        return { ok: true, status: 200, body: p83PreviewBody("digest-1") };
      }
      if (path.includes("/recompute/execute")) {
        executes += 1;
        return executes === 1 ? p83NetworkError() : p83ExecuteReceipt(body.command_id);
      }
      return { ok: false, status: 404, body: null };
    });
    await late.panel.preview();
    await late.panel.execute();
    const pending = late.panel.preview(); // deferred
    await Promise.resolve();
    assert.equal(typeof releasePreview, "function");
    late.ctxRef.current = { ...late.ctxRef.current, branch: "other", commitId: "commit-other" };
    late.panel.syncContext();
    releasePreview({ ok: true, status: 200, body: p83PreviewBody("digest-other") });
    await pending;
    assert.ok(late.notice().includes("忽略迟到"));
    assert.equal(late.panel.getView().preview, null);
    // Switch back and re-preview the original request: original command id persists.
    late.ctxRef.current = { ...late.ctxRef.current, branch: "main", commitId: "commit-abc" };
    late.panel.syncContext();
    await late.panel.preview();
    await late.panel.execute();
    const requests = late.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
  } finally {
    late.close();
  }
});

test("p83_confirmed_success_blocks_same_preview_and_allows_substantive_change", async () => {
  const h = p83PanelHarness();
  try {
    let previewCounter = 0;
    h.setResponder(async (method, path, body) => {
      if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
      if (path.includes("/recompute/preview")) {
        previewCounter += 1;
        return {
          ok: true,
          status: 200,
          body: p83PreviewBody(`digest-${previewCounter}`),
        };
      }
      if (path.includes("/recompute/execute")) {
        return p83ExecuteReceipt(body.command_id);
      }
      return { ok: false, status: 404, body: null };
    });
    await h.panel.preview();
    await h.panel.execute();
    assert.equal(h.executeDisabled(), true);
    const firstCommand = h.executes()[0].body.command_id;
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));

    // Unchanged re-preview: server returns the same plan digest.
    previewCounter = 0;
    const samePreview = h.setResponder;
    samePreview(async (method, path, body) => {
      if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
      if (path.includes("/recompute/preview")) {
        return { ok: true, status: 200, body: p83PreviewBody("digest-1") };
      }
      if (path.includes("/recompute/execute")) {
        return p83ExecuteReceipt(body.command_id);
      }
      return { ok: false, status: 404, body: null };
    });
    await h.panel.preview();
    assert.equal(h.executeDisabled(), true);
    assert.equal(h.executeTitle(), P83_COMPLETED_NOTICE);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
    assert.equal(h.executes().length, 1);
    // Programmatic execute while completed is refused without any request.
    const refused = await h.panel.execute();
    assert.equal(refused, null);
    assert.equal(h.executes().length, 1);

    // Substantive change: new digest yields a new command id.
    h.setResponder(async (method, path, body) => {
      if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
      if (path.includes("/recompute/preview")) {
        return { ok: true, status: 200, body: p83PreviewBody("digest-2") };
      }
      if (path.includes("/recompute/execute")) {
        return p83ExecuteReceipt(body.command_id);
      }
      return { ok: false, status: 404, body: null };
    });
    await h.panel.preview();
    assert.equal(h.executeDisabled(), false);
    await h.panel.execute();
    const commands = h.executes().map((item) => item.body.command_id);
    assert.equal(commands.length, 2);
    assert.notEqual(commands[0], commands[1]);
    assert.equal(commands[0], firstCommand);

    // Input event with no actual value change does not invalidate preview.
    const bandwidth = h.dom.byId("analysis-bandwidth-mhz");
    const previewsBeforeNoop = h.previews().length;
    bandwidth.value = String(h.panel.getView().bandwidthMhz);
    bandwidth.dispatch("input");
    assert.notEqual(h.panel.getView().preview, null);
    assert.equal(h.previews().length, previewsBeforeNoop);
    await h.panel.execute(); // still the completed request
    assert.equal(h.executes().length, 2);
  } finally {
    h.close();
  }
});

test("p83_substantive_changes_allocate_new_command_ids", async () => {
  const h = p83PanelHarness();
  try {
    let previewSeq = 0;
    h.setResponder(async (method, path, body) => {
      if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
      if (path.includes("/recompute/preview")) {
        previewSeq += 1;
        return { ok: true, status: 200, body: p83PreviewBody(`digest-${previewSeq}`) };
      }
      if (path.includes("/recompute/execute")) {
        return p83ExecuteReceipt(body.command_id);
      }
      return { ok: false, status: 404, body: null };
    });

    // Policy gain: success then a real gain change must use a fresh command id.
    const kind = h.dom.byId("analysis-change-kind");
    kind.value = "policy";
    kind.dispatch("change");
    const gain = h.dom.byId("analysis-policy-gain");
    gain.value = "4";
    gain.dispatch("input");
    await h.panel.preview();
    await h.panel.execute();
    const first = h.executes()[0];
    assert.equal(first.body.change.kind, "policy");
    assert.equal(first.body.change.policy_patch.controls["hd_i.phi"].gain, 4);
    const firstId = first.body.command_id;

    gain.value = "5";
    gain.dispatch("input");
    assert.equal(h.panel.getView().preview, null);
    await h.panel.preview();
    await h.panel.execute();
    const gainRequest = h.executes()[1];
    assert.equal(gainRequest.body.change.policy_patch.controls["hd_i.phi"].gain, 5);
    assert.notEqual(gainRequest.body.command_id, firstId);

    // Window source channel: switch detector under window change.
    kind.value = "window";
    kind.dispatch("change");
    const detector = h.dom.byId("analysis-detector-select");
    detector.value = "hd2";
    detector.dispatch("change");
    await h.panel.preview();
    await h.panel.execute();
    const windowRequest = h.executes()[2];
    assert.equal(windowRequest.body.change.kind, "window");
    assert.equal(windowRequest.body.change.channel, "hd2");
    assert.notEqual(windowRequest.body.command_id, gainRequest.body.command_id);

    // Slot selection change.
    const slotStart = h.dom.byId("analysis-slot-start");
    slotStart.value = "1";
    slotStart.dispatch("input");
    await h.panel.preview();
    await h.panel.execute();
    const slotRequest = h.executes()[3];
    assert.equal(slotRequest.body.source.slot_start, 1);
    assert.notEqual(slotRequest.body.command_id, windowRequest.body.command_id);

    // Parent commit/version/cursor change after syncContext.
    h.ctxRef.current = {
      ...h.ctxRef.current,
      commitId: "commit-next",
      version: 5,
      cursor: { setting: "default", phase: "acquired", slot: 3, completed_slots: 3 },
    };
    h.panel.syncContext();
    await h.panel.preview();
    await h.panel.execute();
    const parentRequest = h.executes()[4];
    assert.equal(parentRequest.body.expected_head.commit_id, "commit-next");
    assert.equal(parentRequest.body.expected_head.version, 5);
    assert.equal(parentRequest.body.expected_head.cursor.slot, 3);
    assert.notEqual(parentRequest.body.command_id, slotRequest.body.command_id);

    // Pending id after lost reply is not reused once parameters really change.
    const fresh = p83PanelHarness();
    try {
      let calls = 0;
      fresh.setResponder(async (method, path, body) => {
        if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
        if (path.includes("/recompute/preview")) {
          calls += 1;
          return { ok: true, status: 200, body: p83PreviewBody(`fresh-${calls}`) };
        }
        if (path.includes("/recompute/execute")) {
          if (calls === 1) return p83NetworkError();
          return p83ExecuteReceipt(body.command_id);
        }
        return { ok: false, status: 404, body: null };
      });
      await fresh.panel.preview();
      await fresh.panel.execute();
      const lostId = fresh.executes()[0].body.command_id;
      const freshBandwidth = fresh.dom.byId("analysis-bandwidth-mhz");
      freshBandwidth.value = "80";
      freshBandwidth.dispatch("input");
      await fresh.panel.preview();
      await fresh.panel.execute();
      const changedRequest = fresh.executes()[1];
      assert.equal(changedRequest.body.change.patch.bandwidth_hz, 80e6);
      assert.notEqual(changedRequest.body.command_id, lostId);
    } finally {
      fresh.close();
    }
  } finally {
    h.close();
  }
});

test("p83_request_key_includes_execution_semantics_and_single_flight", async () => {
  const baseCtx = {
    ...context(),
    version: 4,
    cursor: { setting: "default", phase: "acquired", slot: 2, completed_slots: 2 },
  };
  let view = createAnalysisView(baseCtx);
  const change = buildRecomputeChange(view, baseCtx).change;
  const p = beginPreview(view, baseCtx);
  view = acceptPreviewResponse(p.view, p.token, {
    ok: true,
    body: { category: "readout", execution: "local", preview_digest: "digest-1" },
  }).view;
  const key = executeRequestKey(view, change, baseCtx);
  // Every execution semantic changes the key.
  assert.notEqual(executeRequestKey(view, change, { ...baseCtx, version: 5 }), key);
  assert.notEqual(
    executeRequestKey(view, change, {
      ...baseCtx,
      cursor: { ...baseCtx.cursor, completed_slots: 3 },
    }),
    key,
  );
  assert.notEqual(executeRequestKey(view, change, { ...baseCtx, branch: "other" }), key);
  assert.notEqual(executeRequestKey(view, change, { ...baseCtx, commitId: "commit-2" }), key);
  assert.notEqual(executeRequestKey(view, { ...change, channel: "hd2" }, baseCtx), key);
  assert.notEqual(
    executeRequestKey(
      view,
      buildRecomputeChange({ ...view, bandwidthMhz: 60 }, baseCtx).change,
      baseCtx,
    ),
    key,
  );
  const changedPreview = acceptPreviewResponse(
    beginPreview(view, baseCtx).view,
    beginPreview(view, baseCtx).token,
    { ok: true, body: { category: "readout", execution: "local", preview_digest: "digest-2" } },
  ).view;
  assert.notEqual(executeRequestKey(changedPreview, change, baseCtx), key);
  // Key is independent of object key order.
  const reordered = { channel: change.channel, patch: change.patch, kind: change.kind };
  assert.equal(executeRequestKey(view, reordered, baseCtx), key);

  // Single flight: double preview/execute clicks while pending send one request.
  const h = p83PanelHarness();
  try {
    let releasePreview;
    let releaseExecute;
    let executeCalls = 0;
    h.setResponder(async (method, path, body) => {
      if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
      if (path.includes("/recompute/preview")) {
        return new Promise((resolve) => { releasePreview = resolve; });
      }
      if (path.includes("/recompute/execute")) {
        executeCalls += 1;
        return new Promise((resolve) => { releaseExecute = resolve; });
      }
      return { ok: false, status: 404, body: null };
    });
    const p1 = h.panel.preview();
    const p2 = h.panel.preview();
    await Promise.resolve();
    assert.equal(h.previews().length, 1);
    assert.equal(await p2, null);
    releasePreview({ ok: true, status: 200, body: p83PreviewBody("digest-1") });
    await p1;
    const e1 = h.panel.execute();
    const e2 = h.panel.execute();
    await Promise.resolve();
    assert.equal(h.executes().length, 1);
    assert.equal(await e2, null);
    const commandId = h.executes()[0].body.command_id;
    releaseExecute({
      ok: true,
      status: 200,
      body: p83ExecuteReceipt(commandId).body,
    });
    await e1;
    assert.equal(executeCalls, 1);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
  } finally {
    h.close();
  }
});

// ---------------------------------------------------------------------------
// P8.4 panel command lifecycle: parameter restored to the original value
// ---------------------------------------------------------------------------

function p84Canonical(value) {
  if (Array.isArray(value)) return value.map((item) => p84Canonical(item));
  if (value && typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort()) {
      if (value[key] === undefined) continue;
      out[key] = p84Canonical(value[key]);
    }
    return out;
  }
  return value;
}

function p84DigestService() {
  const seen = new Map();
  let counter = 0;
  return (body) => {
    const key = JSON.stringify(p84Canonical(body));
    if (!seen.has(key)) {
      counter += 1;
      seen.set(key, `p84-digest-${counter}`);
    }
    return seen.get(key);
  };
}

function p84Deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function p84SetBandwidth(h, value) {
  const input = h.dom.byId("analysis-bandwidth-mhz");
  input.value = String(value);
  input.dispatch("input");
}

function p84ReadoutResponder({ digestOf, execute } = {}) {
  const digest = digestOf || p84DigestService();
  return p83ReadoutResponder({
    preview(body) {
      return { ok: true, status: 200, body: p83PreviewBody(digest(body)) };
    },
    execute: execute || ((body) => p83ExecuteReceipt(body.command_id)),
  });
}

test("p84_lost_reply_restore", async () => {
  // Lost reply, middle preview B, clear input, restore 50 and retry same command.
  const h = p83PanelHarness();
  try {
    let executes = 0;
    const digestOf = p84DigestService();
    h.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executes += 1;
        if (executes === 1) return p83NetworkError();
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await h.panel.preview();
    const digestA = h.panel.getView().preview.preview_digest;
    await h.panel.execute();
    assert.equal(h.executes().length, 1);
    assert.ok(h.notice().includes("网络错误"));
    const first = h.executes()[0];
    assert.equal(first.body.change.patch.bandwidth_hz, 50000000);

    // Middle preview B: different request, different digest, no command id.
    p84SetBandwidth(h, 51);
    assert.equal(h.panel.getView().preview, null);
    assert.equal(h.executeDisabled(), true);
    await h.panel.preview();
    const digestB = h.panel.getView().preview.preview_digest;
    assert.notEqual(digestB, digestA);
    const previewB = h.previews()[1];
    assert.equal(previewB.body.change.patch.bandwidth_hz, 51000000);
    assert.equal("command_id" in previewB.body, false);
    assert.equal(h.executes().length, 1);

    // Clear input: invalid request cannot preview or execute.
    p84SetBandwidth(h, "");
    assert.equal(h.panel.getView().preview, null);
    assert.equal(h.executeDisabled(), true);
    assert.equal(await h.panel.preview(), null);
    assert.ok(h.notice().includes("带宽"));
    assert.equal(await h.panel.execute(), null);
    assert.equal(h.executes().length, 1);

    // Enter 50 again and retry: same digest, same command id and request body.
    p84SetBandwidth(h, 50);
    await h.panel.preview();
    assert.equal(h.panel.getView().preview.preview_digest, digestA);
    assert.equal(h.executeDisabled(), false);
    await h.panel.execute();
    const requests = h.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
    assert.deepEqual(requests[0].body, requests[1].body);
    assert.equal(requests[0].path, requests[1].path);
    assert.ok(h.previews().every((item) => !("command_id" in item.body)));
    assert.equal(h.executeDisabled(), true);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
  } finally {
    h.close();
  }

  // Preview failure of the intermediate B, then restore A.
  const f = p83PanelHarness();
  try {
    let previews = 0;
    let executes = 0;
    const digestOf = p84DigestService();
    f.setResponder(async (method, path, body) => {
      if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
      if (path.includes("/recompute/preview")) {
        previews += 1;
        if (previews === 2) {
          return {
            ok: false,
            status: 422,
            body: { detail: { code: "preview_failed", message: "合成预览失败" } },
          };
        }
        return { ok: true, status: 200, body: p83PreviewBody(digestOf(body)) };
      }
      if (path.includes("/recompute/execute")) {
        executes += 1;
        if (executes === 1) return p83NetworkError();
        return p83ExecuteReceipt(body.command_id);
      }
      return { ok: false, status: 404, body: null };
    });
    await f.panel.preview();
    await f.panel.execute();
    p84SetBandwidth(f, 51);
    await f.panel.preview();
    assert.ok(f.notice().includes("重算预览失败"));
    assert.equal(f.executeDisabled(), true);
    assert.equal(await f.panel.execute(), null);
    assert.equal(f.executes().length, 1);
    p84SetBandwidth(f, 50);
    await f.panel.preview();
    assert.equal(f.executeDisabled(), false);
    await f.panel.execute();
    assert.equal(f.executes().length, 2);
    assert.equal(f.executes()[0].body.command_id, f.executes()[1].body.command_id);
    assert.deepEqual(f.executes()[0].body, f.executes()[1].body);
  } finally {
    f.close();
  }
});

test("p84_success_restore", async () => {
  const h = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    let executeCalls = 0;
    h.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executeCalls += 1;
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await h.panel.preview();
    await h.panel.execute();
    assert.equal(h.executes().length, 1);
    assert.equal(h.executeDisabled(), true);
    assert.equal(h.executeTitle(), P83_COMPLETED_NOTICE);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));

    // Change 50 -> 51 -> 50 and re-preview: still completed, still disabled.
    p84SetBandwidth(h, 51);
    p84SetBandwidth(h, 50);
    await h.panel.preview();
    assert.ok(h.panel.getView().preview?.preview_digest);
    assert.equal(h.executeDisabled(), true);
    assert.equal(h.executeTitle(), P83_COMPLETED_NOTICE);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
    h.dom.byId("analysis-execute-btn").dispatch("click");
    await Promise.resolve();
    assert.equal(await h.panel.execute(), null);
    assert.equal(h.executes().length, 1);
    assert.equal(executeCalls, 1);
  } finally {
    h.close();
  }
});

test("p84_inflight_restore", async () => {
  // In-flight A, restore after editing, duplicate click/call sends nothing.
  const h = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    const gate = p84Deferred();
    let executeCalls = 0;
    h.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executeCalls += 1;
        if (executeCalls === 1) return gate.promise;
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await h.panel.preview();
    const pending = h.panel.execute();
    await Promise.resolve();
    assert.equal(h.executes().length, 1);
    const commandId = h.executes()[0].body.command_id;
    p84SetBandwidth(h, 51);
    p84SetBandwidth(h, 50);
    await h.panel.preview();
    assert.equal(h.executeDisabled(), true);
    h.dom.byId("analysis-execute-btn").dispatch("click");
    await Promise.resolve();
    assert.equal(await h.panel.execute(), null);
    assert.equal(h.executes().length, 1);
    gate.resolve(p83ExecuteReceipt(commandId));
    await pending;
    assert.equal(h.executes().length, 1);
    assert.equal(h.executeDisabled(), true);
    assert.equal(h.executeTitle(), P83_COMPLETED_NOTICE);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));

    // No leftover lock: a really new request can still be executed.
    p84SetBandwidth(h, 51);
    await h.panel.preview();
    assert.equal(h.executeDisabled(), false);
    await h.panel.execute();
    const requests = h.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[1].body.change.patch.bandwidth_hz, 51000000);
    assert.notEqual(requests[1].body.command_id, commandId);
  } finally {
    h.close();
  }

  // In-flight A released with network failure: same-id retry allowed.
  const f = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    const gate = p84Deferred();
    let executes = 0;
    f.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executes += 1;
        if (executes === 1) return gate.promise;
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await f.panel.preview();
    const pending = f.panel.execute();
    await Promise.resolve();
    assert.equal(f.executes().length, 1);
    const commandId = f.executes()[0].body.command_id;
    p84SetBandwidth(f, 51);
    p84SetBandwidth(f, 50);
    await f.panel.preview();
    assert.equal(f.executeDisabled(), true);
    f.dom.byId("analysis-execute-btn").dispatch("click");
    await Promise.resolve();
    assert.equal(await f.panel.execute(), null);
    assert.equal(f.executes().length, 1);
    gate.resolve(p83NetworkError());
    await pending;
    assert.equal(f.executes().length, 1);
    assert.ok(f.notice().includes("网络错误"));
    assert.ok(f.notice().includes(commandId));
    assert.equal(f.executeDisabled(), false);
    await f.panel.execute();
    const requests = f.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
    assert.deepEqual(requests[0].body, requests[1].body);
    assert.equal(f.executeDisabled(), true);
    assert.equal(f.executeTitle(), P83_COMPLETED_NOTICE);
  } finally {
    f.close();
  }
});

test("p84_execute_exception_releases_lock", async () => {
  const h = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    let executes = 0;
    h.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executes += 1;
        if (executes === 1) throw new Error("synthetic execute exception");
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await h.panel.preview();
    await h.panel.execute();
    assert.equal(h.executes().length, 1);
    assert.ok(h.notice().includes("synthetic execute exception"));
    assert.equal(h.executeDisabled(), false);
    await h.panel.execute();
    const requests = h.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
    assert.deepEqual(requests[0].body, requests[1].body);
    assert.equal(h.executeDisabled(), true);
  } finally {
    h.close();
  }
});

test("p84_changed_request", async () => {
  const h = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    let receiptSeq = 0;
    h.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        receiptSeq += 1;
        return p83ExecuteReceipt(body.command_id, { reportId: `report-p84-${receiptSeq}` });
      },
    }));

    // A executes once. Equivalent numeric input keeps the preview identity.
    await h.panel.preview();
    await h.panel.execute();
    const cmdA = h.executes()[0].body.command_id;
    const previewsBefore = h.previews().length;
    p84SetBandwidth(h, "50.0");
    assert.notEqual(h.panel.getView().preview, null);
    assert.equal(h.previews().length, previewsBefore);
    assert.equal(h.executeDisabled(), true);

    const viewForNumeric = { ...h.panel.getView(), changeKind: "readout", bandwidthMhz: "50" };
    const ctx = h.ctxRef.current;
    const change50 = buildRecomputeChange(viewForNumeric, ctx).change;
    const change50Float = buildRecomputeChange({ ...viewForNumeric, bandwidthMhz: "50.0" }, ctx).change;
    assert.deepEqual(change50, change50Float);
    const reorderedReadout = Object.fromEntries(Object.entries(change50).reverse());
    assert.equal(
      executeRequestKey(viewForNumeric, reorderedReadout, ctx),
      executeRequestKey(viewForNumeric, change50, ctx),
    );

    // Keep B = 51 MHz: command id is allocated only when the user executes.
    p84SetBandwidth(h, 51);
    assert.equal(h.panel.getView().preview, null);
    await h.panel.preview();
    assert.equal(h.executeDisabled(), false);
    assert.equal(h.executes().length, 1);
    assert.ok(h.previews().every((item) => !("command_id" in item.body)));
    await h.panel.execute();
    const reqB = h.executes()[1];
    assert.equal(reqB.body.change.patch.bandwidth_hz, 51000000);
    assert.notEqual(reqB.body.command_id, cmdA);
    assert.ok(cmdA.endsWith("-1"));
    assert.ok(reqB.body.command_id.endsWith("-2"));

    // Window source change (channel/detector hd2) gets a fresh command id.
    const kind = h.dom.byId("analysis-change-kind");
    kind.value = "window";
    kind.dispatch("change");
    const detector = h.dom.byId("analysis-detector-select");
    detector.value = "hd2";
    detector.dispatch("change");
    await h.panel.preview();
    await h.panel.execute();
    const reqWindow = h.executes()[2];
    assert.equal(reqWindow.body.change.kind, "window");
    assert.equal(reqWindow.body.change.channel, "hd2");
    assert.equal(reqWindow.body.source.detector, "hd2");
    assert.notEqual(reqWindow.body.command_id, reqB.body.command_id);

    // Selection change gets a fresh command id.
    const slotStop = h.dom.byId("analysis-slot-stop");
    slotStop.value = "3";
    slotStop.dispatch("input");
    await h.panel.preview();
    await h.panel.execute();
    const reqSelection = h.executes()[3];
    assert.equal(reqSelection.body.source.slot_start, 0);
    assert.equal(reqSelection.body.source.slot_stop, 3);
    assert.notEqual(reqSelection.body.command_id, reqWindow.body.command_id);

    // Parent commit/version/cursor change gets a fresh command id.
    h.ctxRef.current = {
      ...h.ctxRef.current,
      commitId: "commit-next",
      version: 5,
      cursor: { setting: "default", phase: "acquired", slot: 3, completed_slots: 3 },
    };
    h.panel.syncContext();
    await h.panel.preview();
    await h.panel.execute();
    const reqParent = h.executes()[4];
    assert.equal(reqParent.body.expected_head.commit_id, "commit-next");
    assert.equal(reqParent.body.expected_head.version, 5);
    assert.equal(reqParent.body.expected_head.cursor.slot, 3);
    assert.notEqual(reqParent.body.command_id, reqSelection.body.command_id);
    assert.equal(h.executes().length, 5);
  } finally {
    h.close();
  }
});

test("p84_late_response", async () => {
  // Late success after switching branches must not overwrite the new view.
  const h = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    const gate = p84Deferred();
    let executes = 0;
    h.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executes += 1;
        if (executes === 1) return gate.promise;
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await h.panel.preview();
    const digestA = h.panel.getView().preview.preview_digest;
    const pendingA = h.panel.execute();
    await Promise.resolve();
    assert.equal(h.executes().length, 1);
    const cmdA = h.executes()[0].body.command_id;

    h.ctxRef.current = { ...h.ctxRef.current, branch: "other", commitId: "commit-other" };
    h.panel.syncContext();
    await h.panel.preview();
    const digestOther = h.panel.getView().preview.preview_digest;
    assert.notEqual(digestOther, digestA);
    assert.equal(h.executeDisabled(), false);

    gate.resolve(p83ExecuteReceipt(cmdA));
    await pendingA;
    const otherView = h.panel.getView();
    assert.equal(otherView.preview.preview_digest, digestOther);
    assert.equal(otherView.execution, null);
    assert.equal(otherView.report, null);
    assert.equal(otherView.executedRequestKey, null);
    assert.equal(h.executeDisabled(), false);
    assert.equal(h.executes().length, 1);

    // Returning to the original request recognizes the late success.
    h.ctxRef.current = { ...h.ctxRef.current, branch: "main", commitId: "commit-abc" };
    h.panel.syncContext();
    await h.panel.preview();
    assert.equal(h.panel.getView().preview.preview_digest, digestA);
    assert.equal(h.executeDisabled(), true);
    assert.equal(h.executeTitle(), P83_COMPLETED_NOTICE);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
    assert.equal(await h.panel.execute(), null);
    assert.equal(h.executes().length, 1);

    // The other branch request executes later as a genuinely new request.
    h.ctxRef.current = { ...h.ctxRef.current, branch: "other", commitId: "commit-other" };
    h.panel.syncContext();
    await h.panel.preview();
    assert.equal(h.executeDisabled(), false);
    await h.panel.execute();
    assert.equal(h.executes().length, 2);
    assert.notEqual(h.executes()[1].body.command_id, cmdA);
  } finally {
    h.close();
  }

  // Late failure while B is in flight must not clear B's pending request.
  const f = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    const gateA = p84Deferred();
    const gateB = p84Deferred();
    let executes = 0;
    f.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executes += 1;
        if (executes === 1) return gateA.promise;
        if (executes === 2) return gateB.promise;
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await f.panel.preview();
    const pendingA = f.panel.execute();
    await Promise.resolve();
    const cmdA = f.executes()[0].body.command_id;
    const bodyA = f.executes()[0].body;

    const slotStop = f.dom.byId("analysis-slot-stop");
    slotStop.value = "3";
    slotStop.dispatch("input");
    await f.panel.preview();
    const pendingB = f.panel.execute();
    await Promise.resolve();
    assert.equal(f.executes().length, 2);
    const cmdB = f.executes()[1].body.command_id;
    assert.notEqual(cmdB, cmdA);
    assert.equal(f.executes()[1].body.source.slot_stop, 3);

    gateA.resolve(p83NetworkError());
    await pendingA;
    assert.equal(f.executes().length, 2);
    assert.equal(f.panel.getView().executePending, true);
    assert.equal(f.panel.getView().requestContextKey, f.panel.getView().contextKey);
    assert.equal(await f.panel.execute(), null);
    assert.equal(f.executes().length, 2);

    gateB.resolve(p83ExecuteReceipt(cmdB));
    await pendingB;
    assert.equal(f.executes().length, 2);
    assert.equal(f.executeDisabled(), true);
    assert.ok(f.notice().includes(P83_COMPLETED_NOTICE));

    // Returning to A recognizes the pending unknown command and reuses it.
    slotStop.value = "2";
    slotStop.dispatch("input");
    await f.panel.preview();
    assert.equal(f.executeDisabled(), false);
    await f.panel.execute();
    const requests = f.executes();
    assert.equal(requests.length, 3);
    assert.equal(requests[2].body.command_id, cmdA);
    assert.deepEqual(requests[2].body, bodyA);
    assert.equal(f.executeDisabled(), true);
  } finally {
    f.close();
  }

  // Stale preview and head conflict require a fresh preview, never auto-run.
  const s = p83PanelHarness();
  try {
    const digestOf = p84DigestService();
    let executes = 0;
    s.setResponder(p84ReadoutResponder({
      digestOf,
      execute(body) {
        executes += 1;
        const code = executes === 1 ? "stale_preview" : executes === 3 ? "head_conflict" : null;
        if (code) {
          return {
            ok: false,
            status: 409,
            body: { detail: { code, message: "预览摘要或父提交已变化" } },
          };
        }
        return p83ExecuteReceipt(body.command_id);
      },
    }));
    await s.panel.preview();
    await s.panel.execute();
    assert.equal(s.panel.getView().previewStale, true);
    assert.equal(s.executeDisabled(), true);
    assert.ok(s.notice().includes("重新预览"));
    assert.equal(await s.panel.execute(), null);
    assert.equal(s.executes().length, 1);

    await s.panel.preview();
    assert.equal(s.panel.getView().previewStale, false);
    assert.equal(s.executeDisabled(), false);
    await s.panel.execute();
    assert.equal(s.executes().length, 2);
    assert.notEqual(s.executes()[1].body.command_id, s.executes()[0].body.command_id);

    p84SetBandwidth(s, 51);
    await s.panel.preview();
    await s.panel.execute();
    assert.equal(s.executes().length, 3);
    assert.equal(s.panel.getView().previewStale, true);
    assert.equal(s.executeDisabled(), true);
    assert.ok(s.notice().includes("重新预览"));
    assert.equal(await s.panel.execute(), null);
    assert.equal(s.executes().length, 3);

    await s.panel.preview();
    assert.equal(s.panel.getView().previewStale, false);
    assert.equal(s.executeDisabled(), false);
    await s.panel.execute();
    assert.equal(s.executes().length, 4);
    assert.notEqual(s.executes()[3].body.command_id, s.executes()[2].body.command_id);
  } finally {
    s.close();
  }
});

// ---------------------------------------------------------------------------
// P8.5 restore/export, invalid receipts and explicit rejection recovery
// ---------------------------------------------------------------------------

function p85Report(reportId, options = {}) {
  const value = options.newValue ?? 0.75;
  const comparison = {
    paired: true,
    pairing: { paired: true, reason: "same_sample_grid_model_changed" },
    rows: [{
      key: { setting: "default", repeat: 0, channel: "hd", slot: 2, window: "inner" },
      slot: 2,
      channel: "hd",
      window: { name: "inner", start_s: 82e-9, stop_s: 102e-9 },
      left: { value: 0.5, valid: true, unit: "voltage", calibration_version: "synthetic-v1", reference_plane: "adc_input" },
      right: { value, valid: true, unit: "voltage", calibration_version: "synthetic-v1", reference_plane: "adc_input" },
      difference: value - 0.5,
      difference_reason: null,
      paired: true,
    }],
    summary: {
      paired_valid: 1,
      left: { valid: 1, rows: 1, mean: 0.5 },
      right: { valid: 1, rows: 1, mean: value },
      mean_difference: value - 0.5,
      max_abs_difference: value - 0.5,
      first_divergence: { slot: 2, channel: "hd", window: "inner", left: 0.5, right: value, time_s: 80e-9 },
      fallback_position: {
        execution: "local",
        recomputed_from_slot: 1,
        history_start_slot: 1,
        checkpoint_used: 1,
        truly_reused_slots: 1,
        replayed_prefix_slots: 0,
        new_model_slots: 2,
      },
    },
  };
  return sampleReport({
    report_id: reportId,
    source: {
      ...sampleReport().source,
      detector: "hd",
      slot_start: 0,
      slot_stop: 2,
    },
    rows: [{
      detector: "hd",
      setting: "default",
      repeat: 0,
      slot: 2,
      source: { commit_id: "commit-abc", block_id: `hd:slot:2:${reportId}` },
      windows: [{
        name: "inner",
        start_s: 82e-9,
        stop_s: 102e-9,
        unit: "voltage",
        original: 0.5,
        original_valid: true,
        original_reason: null,
        new: value,
        new_valid: true,
        new_reason: null,
        difference: value - 0.5,
        difference_reason: null,
        quantized: true,
        exact_analog: false,
        calibration_version: "synthetic-v1",
      }],
    }],
    comparison,
  });
}

function p85Receipt(commandId, options = {}) {
  const explicitReport = Object.prototype.hasOwnProperty.call(options, "report") ? options.report : undefined;
  const report = explicitReport === undefined ? p85Report(options.reportId || `report-${String(commandId).slice(-10)}`, options) : explicitReport;
  const detail = {
    category: options.category || "readout",
    execution: options.execution || "local",
  };
  if (report) {
    detail.report_id = options.reportId || report.report_id;
    detail.report = report;
    detail.comparison = report.comparison || options.comparison || null;
  } else if (options.reportId) {
    detail.report_id = options.reportId;
  }
  if (options.childBranch) detail.branch = options.childBranch;
  if (options.newExperimentId) {
    detail.new_experiment_id = options.newExperimentId;
    detail.parent = options.parent || null;
  }
  if (options.detailExtra) Object.assign(detail, options.detailExtra);
  return {
    ok: options.ok ?? true,
    status: options.status ?? 200,
    body: {
      command_id: options.bodyCommandId ?? commandId,
      status: options.receiptStatus || "completed",
      duplicate: Boolean(options.duplicate),
      detail,
      ...(options.bodyExtra || {}),
    },
  };
}

function p85Responder({ execute = null, previewKind = null, preview = null } = {}) {
  const digestOf = p84DigestService();
  const reports = new Map();
  const responder = async (method, path, body) => {
    if (method === "GET") {
      if (path.includes("/recompute/reports/")) {
        const reportId = decodeURIComponent(path.split("/recompute/reports/")[1].split("?")[0]);
        if (reports.has(reportId)) {
          return { ok: true, status: 200, body: { report_id: reportId, report: reports.get(reportId) } };
        }
        return { ok: false, status: 404, body: null };
      }
      return {
        ok: true,
        status: 200,
        body: {
          reports: [...reports.values()].map((report) => ({
            report_id: report.report_id,
            kind: "recompute_readout",
            execution: report.execution || null,
          })),
        },
      };
    }
    if (path.includes("/recompute/preview")) {
      if (typeof preview === "function") return preview(body);
      const plan = p83PreviewBody(digestOf(body));
      if (previewKind) plan.preview_kind = previewKind;
      return { ok: true, status: 200, body: plan };
    }
    if (path.includes("/recompute/execute")) {
      const result = execute ? await execute(body) : p85Receipt(body.command_id);
      const report = result?.body?.detail?.report;
      if (report?.report_id) reports.set(report.report_id, report);
      return result;
    }
    return { ok: false, status: 404, body: null };
  };
  responder.reports = reports;
  return responder;
}

function p85Exports(h, downloads) {
  const start = downloads.length;
  h.dom.byId("analysis-export-json-btn").dispatch("click");
  h.dom.byId("analysis-export-csv-btn").dispatch("click");
  const added = downloads.slice(start);
  const jsonItem = added.find((item) => item.name.endsWith(".json"));
  const csvItem = added.find((item) => item.name.endsWith(".csv"));
  assert.ok(jsonItem, "JSON export must trigger a download");
  assert.ok(csvItem, "CSV export must trigger a download");
  return {
    json: JSON.parse(jsonItem.text),
    jsonRaw: jsonItem.text,
    csv: csvItem.text,
    names: added.map((item) => item.name),
  };
}

function p84SetSlotStop(h, value) {
  const input = h.dom.byId("analysis-slot-stop");
  input.value = String(value);
  input.dispatch("input");
}

function p84SetChangeKind(h, value) {
  const select = h.dom.byId("analysis-change-kind");
  select.value = value;
  select.dispatch("change");
}

test("p85_restore_export", async () => {
  const downloads = [];
  const openedExperiments = [];
  const openedBranches = [];
  const h = p83PanelHarness({}, {
    download: (text, name, type) => { downloads.push({ text, name, type }); },
    onOpenExperiment: (item) => { openedExperiments.push(item); },
    onOpenBranch: (item) => { openedBranches.push(item); },
  });
  try {
    const reportA = "report-A-11111111";
    const reportB = "report-B-22222222";
    const responder = p85Responder({
      execute(body) {
        const hz = body.change.patch.bandwidth_hz;
        if (hz === 50000000) {
          return p85Receipt(body.command_id, {
            reportId: reportA,
            newValue: 0.75,
            newExperimentId: "exp-1~r~p85-a",
            parent: { experiment_id: "exp-1", branch: "main" },
          });
        }
        return p85Receipt(body.command_id, {
          reportId: reportB,
          newValue: 0.9,
        });
      },
    });
    h.setResponder(responder);

    await h.panel.preview();
    await h.panel.execute();
    assert.equal(h.executes().length, 1);
    const aView = h.panel.getView();
    assert.equal(aView.report.report_id, reportA);
    const aExports = p85Exports(h, downloads);
    assert.equal(aExports.json.report_id, reportA);
    assert.notEqual(aView.childExperiment, null);
    h.dom.byId("analysis-open-child-btn").dispatch("click");
    assert.equal(openedExperiments.at(-1).new_experiment_id, "exp-1~r~p85-a");

    p84SetBandwidth(h, 51);
    await h.panel.preview();
    await h.panel.execute();
    assert.equal(h.executes().length, 2);
    const bView = h.panel.getView();
    assert.equal(bView.report.report_id, reportB);
    const bExports = p85Exports(h, downloads);
    assert.equal(bExports.json.report_id, reportB);
    assert.notEqual(aExports.json.report_id, bExports.json.report_id);
    assert.notEqual(aExports.csv, bExports.csv);

    // Restore 50 MHz with preview only: display, selection, comparison,
    // exports and derived entry all belong to A again.
    p84SetBandwidth(h, 50);
    await h.panel.preview();
    assert.equal(h.previews().length, 3);
    assert.equal(h.executes().length, 2);
    const restoredView = h.panel.getView();
    assert.equal(restoredView.report.report_id, reportA);
    assert.equal(restoredView.selectedReportId, reportA);
    assert.equal(h.dom.byId("analysis-report-select").value, reportA);
    assert.equal(restoredView.comparison.rows[0].difference, aExports.json.rows[0].windows[0].difference);
    assert.equal(h.executeDisabled(), true);
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
    const restored = p85Exports(h, downloads);
    assert.deepEqual(restored.json, aExports.json);
    assert.equal(restored.csv, aExports.csv);
    assert.equal(restoredView.childExperiment.new_experiment_id, "exp-1~r~p85-a");
    assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);
    h.dom.byId("analysis-open-child-btn").dispatch("click");
    assert.equal(openedExperiments.at(-1).new_experiment_id, "exp-1~r~p85-a");
    assert.equal(openedBranches.length, 0);
  } finally {
    h.close();
  }

  // P8.4 legacy path: A executed, B previewed only, then back to A.
  const legacyDownloads = [];
  const legacy = p83PanelHarness({}, {
    download: (text, name, type) => { legacyDownloads.push({ text, name, type }); },
  });
  try {
    const reportA = "report-legacy-A";
    legacy.setResponder(p85Responder({
      execute(body) {
        return p85Receipt(body.command_id, { reportId: reportA, newValue: 0.75 });
      },
    }));
    await legacy.panel.preview();
    await legacy.panel.execute();
    const firstJson = p85Exports(legacy, legacyDownloads).json;
    p84SetBandwidth(legacy, 51);
    await legacy.panel.preview();
    assert.equal(legacy.previews().length, 2);
    assert.equal(legacy.executes().length, 1);
    assert.equal(legacy.panel.getView().report.report_id, reportA);
    assert.equal(legacy.executeDisabled(), false);
    p84SetBandwidth(legacy, 50);
    await legacy.panel.preview();
    assert.equal(legacy.previews().length, 3);
    assert.equal(legacy.executes().length, 1);
    assert.equal(legacy.panel.getView().report.report_id, reportA);
    assert.equal(legacy.executeDisabled(), true);
    const restoredJson = p85Exports(legacy, legacyDownloads).json;
    assert.deepEqual(restoredJson, firstJson);
  } finally {
    legacy.close();
  }
});

test("p85_invalid_receipt_retry", async () => {
  const validReportId = "report-valid-123456";
  const cases = [
    {
      name: "null_body",
      corrupt(commandId) {
        return { ok: true, status: 200, body: null };
      },
    },
    {
      name: "empty_object",
      corrupt() {
        return { ok: true, status: 200, body: {} };
      },
    },
    {
      name: "wrong_command_id",
      corrupt() {
        return p85Receipt("other-command", { reportId: validReportId });
      },
    },
    {
      name: "incomplete_status",
      corrupt(commandId) {
        return p85Receipt(commandId, { reportId: validReportId, receiptStatus: "accepted" });
      },
    },
    {
      name: "missing_result",
      corrupt(commandId) {
        return {
          ok: true,
          status: 200,
          body: { command_id: commandId, status: "completed", detail: {} },
        };
      },
    },
    {
      name: "mismatched_report_id",
      corrupt(commandId) {
        const receipt = p85Receipt(commandId, { reportId: "report-one" });
        receipt.body.detail.report_id = "report-two";
        return receipt;
      },
    },
  ];
  for (const item of cases) {
    const h = p83PanelHarness();
    try {
      let executes = 0;
      h.setResponder(p85Responder({
        execute(body) {
          executes += 1;
          if (executes === 1) return item.corrupt(body.command_id);
          return p85Receipt(body.command_id, { reportId: validReportId });
        },
      }));
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.executes().length, 1, `${item.name}: first send`);
      const view = h.panel.getView();
      assert.notEqual(view.execution !== null || view.executedRequestKey !== null, true, `${item.name}: must not mark completed`);
      assert.equal(view.report, null, `${item.name}: no report on unknown result`);
      assert.equal(h.executeDisabled(), false, `${item.name}: retry must stay available`);
      assert.ok(!h.notice().includes(P83_COMPLETED_NOTICE), `${item.name}: no success notice`);
      assert.ok(h.notice().includes("暂时无法确认重算结果"), `${item.name}: unknown notice`);
      assert.ok(h.notice().includes("重试将使用原命令号"), `${item.name}: keep command notice`);

      await h.panel.execute();
      const requests = h.executes();
      assert.equal(requests.length, 2, `${item.name}: retry sends once`);
      assert.equal(requests[0].path, requests[1].path, `${item.name}: same path`);
      assert.equal(requests[0].body.command_id, requests[1].body.command_id, `${item.name}: same command id`);
      assert.deepEqual(requests[0].body, requests[1].body, `${item.name}: identical body`);
      assert.equal(h.panel.getView().report.report_id, validReportId, `${item.name}: valid report shown`);
      assert.equal(h.executeDisabled(), true, `${item.name}: valid receipt disables execute`);
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE), `${item.name}: success notice after retry`);
    } finally {
      h.close();
    }
  }
});

test("p85_reject_requires_preview", async () => {
  const rejects = [
    { code: "command_conflict", status: 409 },
    { code: "stale_preview", status: 409 },
    { code: "head_conflict", status: 409 },
    { code: "invalid_request", status: 422 },
  ];
  for (const item of rejects) {
    const h = p83PanelHarness();
    try {
      let executes = 0;
      h.setResponder(p85Responder({
        execute(body) {
          executes += 1;
          if (executes === 1) {
            return {
              ok: false,
              status: item.status,
              body: { detail: { code: item.code, message: `synthetic ${item.code}` } },
            };
          }
          return p85Receipt(body.command_id, { reportId: "report-after-preview" });
        },
      }));
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.executes().length, 1, `${item.code}: first send`);
      assert.equal(h.executeDisabled(), true, `${item.code}: disabled after rejection`);
      assert.ok(h.notice().includes(item.code), `${item.code}: reason shown`);
      assert.ok(h.notice().includes("重新预览"), `${item.code}: asks to re-preview`);
      assert.equal(h.panel.getView().previewStale, true, `${item.code}: preview invalidated`);
      assert.equal(await h.panel.execute(), null, `${item.code}: direct call blocked`);
      h.dom.byId("analysis-execute-btn").dispatch("click");
      await Promise.resolve();
      await Promise.resolve();
      assert.equal(h.executes().length, 1, `${item.code}: button blocked`);

      // Failed re-preview stays blocked.
      const originalResponder = p85Responder({
        preview() {
          return { ok: false, status: 422, body: { detail: { code: "preview_failed", message: "synthetic preview failure" } } };
        },
        execute: () => p85Receipt("unused"),
      });
      h.setResponder(originalResponder);
      await h.panel.preview();
      assert.equal(h.executeDisabled(), true, `${item.code}: disabled after failed preview`);
      assert.equal(await h.panel.execute(), null, `${item.code}: direct call blocked after failed preview`);
      assert.equal(h.executes().length, 1, `${item.code}: no send after failed preview`);

      // Successful re-preview enables a fresh command id only on user click.
      h.setResponder(p85Responder({
        execute(body) {
          return p85Receipt(body.command_id, { reportId: "report-after-preview" });
        },
      }));
      await h.panel.preview();
      assert.equal(h.executeDisabled(), false, `${item.code}: enabled after re-preview`);
      assert.equal(h.executes().length, 1, `${item.code}: re-preview never auto-sends`);
      await h.panel.execute();
      const requests = h.executes();
      assert.equal(requests.length, 2, `${item.code}: manual execute after re-preview`);
      assert.notEqual(requests[1].body.command_id, requests[0].body.command_id, `${item.code}: new command id`);
      assert.equal(h.executeDisabled(), true, `${item.code}: completed`);
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE), `${item.code}: success after retry`);
    } finally {
      h.close();
    }
  }

  // 503 storage_failure is unknown, not a rejection: keep the original id.
  const storage = p83PanelHarness();
  try {
    let executes = 0;
    storage.setResponder(p85Responder({
      execute(body) {
        executes += 1;
        if (executes === 1) {
          return {
            ok: false,
            status: 503,
            body: { detail: { code: "storage_failure", message: "synthetic disk failure" } },
          };
        }
        return p85Receipt(body.command_id, { reportId: "report-after-503" });
      },
    }));
    await storage.panel.preview();
    await storage.panel.execute();
    assert.equal(storage.executeDisabled(), false, "503 keeps retry available");
    assert.ok(storage.notice().includes("暂时无法确认重算结果"), "503 unknown notice");
    assert.ok(storage.notice().includes("重试将使用原命令号"), "503 keeps command id notice");
    await storage.panel.execute();
    const requests = storage.executes();
    assert.equal(requests.length, 2);
    assert.equal(requests[0].body.command_id, requests[1].body.command_id);
    assert.deepEqual(requests[0].body, requests[1].body);
    assert.equal(storage.executeDisabled(), true);
  } finally {
    storage.close();
  }
});

test("p85_receipt_shapes", () => {
  const readout = { kind: "readout", channel: "hd", patch: { bandwidth_hz: 50000000 } };
  const windowChange = {
    kind: "window",
    channel: "hd2",
    windows: [{ name: "shared", start_s: 10e-9, stop_s: 30e-9, integration: "rectangular" }],
  };
  const policy = {
    kind: "policy",
    policy_patch: { controls: { "hd_i.phi": { gain: 3, offset: 0 } } },
    random_policy: "same",
  };
  const parameter = {
    kind: "parameter",
    instance: "bs",
    param: "theta",
    value: -0.6,
    effective_from_slot: 0,
  };
  const previewLocal = { preview_digest: "digest-local", preview_kind: "readout_only", execution: "local", category: "readout" };
  const previewFeedback = { preview_digest: "digest-fb", preview_kind: "feedback_resim", execution: "feedback_resim", category: "readout" };
  const previewPolicy = { preview_digest: "digest-pol", preview_kind: "policy_branch", execution: "branch", category: "policy" };

  const reportMismatch = p85Receipt("cmd-shape", { reportId: "report-good" });
  reportMismatch.body.detail.report_id = "report-other";

  const reportCommandMismatchReport = p85Report("report-cmd", { newValue: 0.8 });
  reportCommandMismatchReport.execution = { command_id: "cmd-other" };
  const reportCommandMismatch = {
    ok: true,
    status: 200,
    body: {
      command_id: "cmd-shape",
      status: "completed",
      detail: { report_id: "report-cmd", report: reportCommandMismatchReport },
    },
  };

  const missingCommand = p85Receipt("cmd-shape", { reportId: "report-nc" });
  delete missingCommand.body.command_id;

  const cases = [
    { name: "readout_report", result: p85Receipt("cmd-shape", { reportId: "report-r" }), commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "success" },
    { name: "window_report", result: p85Receipt("cmd-shape", { reportId: "report-w", category: "window", execution: "offline_analysis" }), commandId: "cmd-shape", change: windowChange, preview: { ...previewLocal, category: "window", preview_kind: "offline_window", execution: "offline_analysis" }, kind: "success" },
    { name: "feedback_resim_report_and_experiment", result: p85Receipt("cmd-shape", { reportId: "report-fb", newExperimentId: "exp-1~r~cmd-shape" }), commandId: "cmd-shape", change: readout, preview: previewFeedback, kind: "success" },
    { name: "feedback_resim_missing_experiment", result: p85Receipt("cmd-shape", { reportId: "report-fb" }), commandId: "cmd-shape", change: readout, preview: previewFeedback, kind: "unknown" },
    { name: "policy_branch", result: p85Receipt("cmd-shape", { report: null, category: "policy", execution: "branch", childBranch: { branch: "recompute-cmd-shape", branch_id: "exp-1/recompute-cmd-shape" } }), commandId: "cmd-shape", change: policy, preview: previewPolicy, kind: "success" },
    { name: "policy_missing_branch_id", result: p85Receipt("cmd-shape", { report: null, category: "policy", execution: "branch", childBranch: { branch: "recompute-cmd-shape" } }), commandId: "cmd-shape", change: policy, preview: previewPolicy, kind: "unknown" },
    { name: "policy_dominant_over_feedback_preview", result: p85Receipt("cmd-shape", { report: null, category: "policy", execution: "branch", childBranch: { branch: "child-fb", branch_id: "exp-1/child-fb" } }), commandId: "cmd-shape", change: policy, preview: previewFeedback, kind: "success" },
    { name: "parameter_experiment", result: p85Receipt("cmd-shape", { report: null, category: "parameter", execution: "derived_experiment", newExperimentId: "exp-1~r~cmd-shape" }), commandId: "cmd-shape", change: parameter, preview: previewLocal, kind: "success" },
    { name: "parameter_missing_experiment", result: p85Receipt("cmd-shape", { report: null, category: "parameter", execution: "derived_experiment" }), commandId: "cmd-shape", change: parameter, preview: previewLocal, kind: "unknown" },
    { name: "duplicate_receipt", result: p85Receipt("cmd-shape", { reportId: "report-dup", duplicate: true }), commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "success" },
    { name: "report_id_mismatch", result: reportMismatch, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "report_execution_command_mismatch", result: reportCommandMismatch, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "missing_report", result: { ok: true, status: 200, body: { command_id: "cmd-shape", status: "completed", detail: {} } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "unknown_command_id", result: p85Receipt("other-cmd", { reportId: "report-x" }), commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "missing_command_id", result: missingCommand, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "status_running", result: p85Receipt("cmd-shape", { reportId: "report-run", receiptStatus: "running" }), commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "status_accepted", result: p85Receipt("cmd-shape", { reportId: "report-acc", receiptStatus: "accepted" }), commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "empty_body", result: { ok: true, status: 200, body: null }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "body_array", result: { ok: true, status: 200, body: [] }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "network_error", result: { ok: false, status: 0, network: true, body: { detail: { code: "network_error", message: "lost" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "http_500", result: { ok: false, status: 500, body: { detail: { code: "internal_error", message: "boom" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "http_503_storage_failure", result: { ok: false, status: 503, body: { detail: { code: "storage_failure", message: "disk" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "http_202_incomplete", result: { ok: true, status: 202, body: { command_id: "cmd-shape", status: "accepted" } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "reject_command_conflict", result: { ok: false, status: 409, body: { detail: { code: "command_conflict", message: "mismatch" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "rejected", reason: "command_conflict" },
    { name: "reject_stale_preview", result: { ok: false, status: 409, body: { detail: { code: "stale_preview", message: "stale" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "rejected", reason: "stale_preview" },
    { name: "reject_head_conflict", result: { ok: false, status: 409, body: { detail: { code: "head_conflict", message: "head" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "rejected", reason: "head_conflict" },
    { name: "reject_invalid_request", result: { ok: false, status: 422, body: { detail: { code: "invalid_request", message: "bad" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "rejected", reason: "invalid_request" },
    { name: "reject_4xx_without_body", result: { ok: false, status: 409, body: null }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "reject_4xx_without_detail", result: { ok: false, status: 409, body: { message: "no detail" } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
    { name: "reject_flagged_network", result: { ok: false, status: 409, network: true, body: { detail: { code: "command_conflict", message: "x" } } }, commandId: "cmd-shape", change: readout, preview: previewLocal, kind: "unknown" },
  ];
  for (const item of cases) {
    const outcome = classifyExecuteResult(item.result, item.commandId, item.change, item.preview);
    assert.equal(outcome.kind, item.kind, `${item.name}: kind`);
    assert.equal(typeof outcome.reason, "string", `${item.name}: reason`);
    assert.ok(outcome.reason.length > 0, `${item.name}: non-empty reason`);
    if (item.reason) assert.equal(outcome.reason, item.reason, `${item.name}: reason`);
  }
});

test("p85_result_targets", async () => {
  const downloads = [];
  const openedBranches = [];
  const openedExperiments = [];
  const h = p83PanelHarness({}, {
    download: (text, name, type) => { downloads.push({ text, name, type }); },
    onOpenBranch: (item) => { openedBranches.push(item); },
    onOpenExperiment: (item) => { openedExperiments.push(item); },
  });
  try {
    const branchOne = { branch: "child-one", branch_id: "exp-1/child-one" };
    const newExperiment = { new_experiment_id: "exp-1~r~cmd-two", parent: { experiment_id: "exp-1", branch: "main" } };
    const plainReportId = "report-plain-333333";
    const atomicBranch = { branch: "branch-four", branch_id: "exp-1/branch-four" };
    let stage = 0;
    const responder = p85Responder({
      execute(body) {
        stage += 1;
        if (stage === 1) {
          return p85Receipt(body.command_id, { report: null, category: "policy", execution: "branch", childBranch: branchOne });
        }
        if (stage === 2) {
          return p85Receipt(body.command_id, {
            report: null,
            category: "parameter",
            execution: "derived_experiment",
            newExperimentId: newExperiment.new_experiment_id,
            parent: newExperiment.parent,
          });
        }
        if (stage === 3) {
          return p85Receipt(body.command_id, { reportId: plainReportId, newValue: 0.8, category: "readout", execution: "local" });
        }
        return p85Receipt(body.command_id, { report: null, category: "policy", execution: "branch", childBranch: atomicBranch });
      },
    });
    h.setResponder(responder);

    // 1. child branch (no report)
    p84SetChangeKind(h, "policy");
    await h.panel.preview();
    await h.panel.execute();
    let view = h.panel.getView();
    assert.equal(view.report, null);
    assert.equal(view.selectedReportId, null);
    assert.equal(view.comparison, null);
    assert.equal(view.childBranch.branch, "child-one");
    assert.equal(view.childExperiment, null);
    assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);
    h.dom.byId("analysis-open-child-btn").dispatch("click");
    assert.deepEqual(openedBranches.at(-1), branchOne);
    assert.equal(openedExperiments.length, 0);
    const noReportDownloads = downloads.length;
    h.dom.byId("analysis-export-json-btn").dispatch("click");
    h.dom.byId("analysis-export-csv-btn").dispatch("click");
    assert.equal(downloads.length, noReportDownloads, "no report must not export previous data");
    assert.ok(h.notice().includes("尚无分析报告可导出"));

    // 2. derived experiment (no report)
    p84SetChangeKind(h, "parameter");
    const instanceInput = h.dom.byId("analysis-param-instance");
    instanceInput.value = "bs";
    instanceInput.dispatch("input");
    const nameInput = h.dom.byId("analysis-param-name");
    nameInput.value = "theta";
    nameInput.dispatch("input");
    const valueInput = h.dom.byId("analysis-param-value");
    valueInput.value = "-0.6";
    valueInput.dispatch("input");
    await h.panel.preview();
    await h.panel.execute();
    view = h.panel.getView();
    assert.equal(view.report, null);
    assert.equal(view.childBranch, null);
    assert.equal(view.childExperiment.new_experiment_id, newExperiment.new_experiment_id);
    assert.deepEqual(view.childExperiment.parent, newExperiment.parent);
    assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);
    h.dom.byId("analysis-open-child-btn").dispatch("click");
    assert.deepEqual(openedExperiments.at(-1), view.childExperiment);
    assert.equal(openedBranches.length, 1);

    // 3. pure report
    p84SetChangeKind(h, "readout");
    await h.panel.preview();
    await h.panel.execute();
    view = h.panel.getView();
    assert.equal(view.report.report_id, plainReportId);
    assert.equal(view.selectedReportId, plainReportId);
    assert.equal(Number(view.comparison.rows[0].difference.toFixed(6)), 0.3);
    assert.equal(view.childBranch, null);
    assert.equal(view.childExperiment, null);
    assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
    assert.equal(h.dom.byId("analysis-report-select").value, plainReportId);
    const reportDownloads = p85Exports(h, downloads);
    assert.equal(reportDownloads.json.report_id, plainReportId);

    // Manual open of a saved historical report still works.
    h.dom.byId("analysis-report-select").value = plainReportId;
    h.dom.byId("analysis-report-select").dispatch("change");
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(h.panel.getView().report.report_id, plainReportId);
    assert.ok(h.notice().includes("已重新打开报告"));
    assert.equal(h.panel.getView().selectedReportId, plainReportId);

    // 4. atomic branch receipt clears the old report and comparison.
    p84SetChangeKind(h, "policy");
    const gain = h.dom.byId("analysis-policy-gain");
    gain.value = "5";
    gain.dispatch("input");
    await h.panel.preview();
    await h.panel.execute();
    view = h.panel.getView();
    assert.equal(view.report, null);
    assert.equal(view.selectedReportId, null);
    assert.equal(view.comparison, null);
    assert.equal(view.childBranch.branch, "branch-four");
    assert.equal(view.childExperiment, null);
    const beforeBranchExport = downloads.length;
    h.dom.byId("analysis-export-json-btn").dispatch("click");
    h.dom.byId("analysis-export-csv-btn").dispatch("click");
    assert.equal(downloads.length, beforeBranchExport, "cleared report must not export old data");
    assert.ok(h.notice().includes("尚无分析报告可导出"));
    h.dom.byId("analysis-open-child-btn").dispatch("click");
    assert.deepEqual(openedBranches.at(-1), atomicBranch);
  } finally {
    h.close();
  }
});

test("p85_late_result_isolation", async () => {
  // 1. Late success for A while B is displayed on the same branch.
  {
    const h = p83PanelHarness();
    try {
      const gateA = p84Deferred();
      let executes = 0;
      h.setResponder(p85Responder({
        execute(body) {
          executes += 1;
          if (executes === 1) return gateA.promise;
          return p85Receipt(body.command_id, { reportId: "report-B-late", newValue: 0.9 });
        },
      }));
      await h.panel.preview();
      const pendingA = h.panel.execute();
      await Promise.resolve();
      assert.equal(h.executes().length, 1);
      const cmdA = h.executes()[0].body.command_id;

      p84SetBandwidth(h, 51);
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.executes().length, 2);
      const bView = h.panel.getView();
      assert.equal(bView.report.report_id, "report-B-late");
      const bNotice = h.notice();
      const bDigest = bView.preview.preview_digest;
      const cmdB = bView.execution.command_id;
      assert.equal(h.executeDisabled(), true);

      gateA.resolve(p85Receipt(cmdA, { reportId: "report-A-late", newValue: 0.75 }));
      await pendingA;
      const afterLate = h.panel.getView();
      assert.equal(afterLate.report.report_id, "report-B-late");
      assert.equal(afterLate.execution.command_id, cmdB);
      assert.equal(afterLate.preview.preview_digest, bDigest);
      assert.equal(h.notice(), bNotice);
      assert.equal(h.executeDisabled(), true);
      assert.equal(afterLate.executePending, false);
      assert.equal(h.executes().length, 2);

      // Back to A: only confirmed A recovers its result.
      p84SetBandwidth(h, 50);
      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, "report-A-late");
      assert.equal(h.executeDisabled(), true);
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
      assert.equal(h.executes().length, 2);
    } finally {
      h.close();
    }
  }

  // 2. Late explicit rejection for A while B is displayed.
  {
    const h = p83PanelHarness();
    try {
      const gateA = p84Deferred();
      let executes = 0;
      h.setResponder(p85Responder({
        execute(body) {
          executes += 1;
          if (executes === 1) return gateA.promise;
          if (executes === 2) return p85Receipt(body.command_id, { reportId: "report-B-reject", newValue: 0.9 });
          return p85Receipt(body.command_id, { reportId: "report-A-after-reject", newValue: 0.75 });
        },
      }));
      await h.panel.preview();
      const pendingA = h.panel.execute();
      await Promise.resolve();
      const cmdA = h.executes()[0].body.command_id;
      p84SetBandwidth(h, 51);
      await h.panel.preview();
      await h.panel.execute();
      const bView = h.panel.getView();
      const bNotice = h.notice();
      const bDigest = bView.preview.preview_digest;
      assert.equal(bView.report.report_id, "report-B-reject");
      assert.equal(bView.previewStale, false);

      gateA.resolve({
        ok: false,
        status: 409,
        body: { detail: { code: "command_conflict", message: "same id different body" } },
      });
      await pendingA;
      const afterLate = h.panel.getView();
      assert.equal(afterLate.report.report_id, "report-B-reject");
      assert.equal(afterLate.preview.preview_digest, bDigest);
      assert.equal(afterLate.previewStale, false);
      assert.equal(h.notice(), bNotice);
      assert.equal(h.executeDisabled(), true);
      assert.equal(h.executes().length, 2);

      // A's rejected attempt ended: switching back requires a fresh preview,
      // and only a user click then allocates a new command id.
      p84SetBandwidth(h, 50);
      assert.equal(h.panel.getView().preview, null);
      assert.equal(h.executeDisabled(), true);
      await h.panel.preview();
      assert.equal(h.executeDisabled(), false);
      assert.equal(h.executes().length, 2);
      await h.panel.execute();
      const requests = h.executes();
      assert.equal(requests.length, 3);
      assert.notEqual(requests[2].body.command_id, cmdA);
      assert.equal(h.panel.getView().report.report_id, "report-A-after-reject");
    } finally {
      h.close();
    }
  }

  // 3. Late unknown result for A while B is displayed keeps A's command id.
  {
    const h = p83PanelHarness();
    try {
      const gateA = p84Deferred();
      let executes = 0;
      h.setResponder(p85Responder({
        execute(body) {
          executes += 1;
          if (executes === 1) return gateA.promise;
          if (executes === 2) return p85Receipt(body.command_id, { reportId: "report-B-unknown", newValue: 0.9 });
          return p85Receipt(body.command_id, { reportId: "report-A-unknown", newValue: 0.75 });
        },
      }));
      await h.panel.preview();
      const pendingA = h.panel.execute();
      await Promise.resolve();
      const cmdA = h.executes()[0].body.command_id;
      const bodyA = h.executes()[0].body;
      p84SetBandwidth(h, 51);
      await h.panel.preview();
      await h.panel.execute();
      const bView = h.panel.getView();
      const bNotice = h.notice();
      const bDigest = bView.preview.preview_digest;
      assert.equal(bView.report.report_id, "report-B-unknown");

      gateA.resolve({
        ok: false,
        status: 503,
        body: { detail: { code: "storage_failure", message: "synthetic disk failure" } },
      });
      await pendingA;
      const afterLate = h.panel.getView();
      assert.equal(afterLate.report.report_id, "report-B-unknown");
      assert.equal(afterLate.preview.preview_digest, bDigest);
      assert.equal(h.notice(), bNotice);
      assert.equal(h.executeDisabled(), true);
      assert.equal(h.executes().length, 2);

      p84SetBandwidth(h, 50);
      await h.panel.preview();
      assert.equal(h.executeDisabled(), false);
      await h.panel.execute();
      const requests = h.executes();
      assert.equal(requests.length, 3);
      assert.equal(requests[2].body.command_id, cmdA);
      assert.deepEqual(requests[2].body, bodyA);
      assert.equal(h.panel.getView().report.report_id, "report-A-unknown");
      assert.equal(h.executeDisabled(), true);
    } finally {
      h.close();
    }
  }

  // 4. Suspended historical report read must not replace the newer result.
  {
    const h = p83PanelHarness();
    try {
      const digestOf = p84DigestService();
      const gateOpenA = p84Deferred();
      const reports = new Map();
      let openACalls = 0;
      h.setResponder(async (method, path, body) => {
        if (method === "GET") {
          if (path.includes("/recompute/reports/")) {
            const id = decodeURIComponent(path.split("/recompute/reports/")[1].split("?")[0]);
            if (id === "report-open-A") {
              openACalls += 1;
              if (openACalls === 1) return gateOpenA.promise;
            }
            return { ok: true, status: 200, body: { report_id: id, report: reports.get(id) } };
          }
          return {
            ok: true,
            status: 200,
            body: {
              reports: [...reports.values()].map((report) => ({
                report_id: report.report_id,
                kind: "recompute_readout",
              })),
            },
          };
        }
        if (path.includes("/recompute/preview")) {
          return { ok: true, status: 200, body: p83PreviewBody(digestOf(body)) };
        }
        if (path.includes("/recompute/execute")) {
          const hz = body.change.patch.bandwidth_hz;
          const result = hz === 50000000
            ? p85Receipt(body.command_id, { reportId: "report-open-A", newValue: 0.75 })
            : p85Receipt(body.command_id, { reportId: "report-open-B", newValue: 0.9 });
          reports.set(result.body.detail.report.report_id, result.body.detail.report);
          return result;
        }
        return { ok: false, status: 404, body: null };
      });
      await h.panel.preview();
      await h.panel.execute();
      p84SetBandwidth(h, 51);
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, "report-open-B");

      // Suspend manual open of historical report A.
      const select = h.dom.byId("analysis-report-select");
      select.value = "report-open-A";
      select.dispatch("change");
      await Promise.resolve();
      assert.equal(openACalls, 1);

      // Switch to B request and display B while the read is suspended.
      p84SetBandwidth(h, 51);
      // Force a fresh preview/restore of B by touching and restoring input.
      p84SetBandwidth(h, 50);
      p84SetBandwidth(h, 51);
      await h.panel.preview();
      const bView = h.panel.getView();
      assert.equal(bView.report.report_id, "report-open-B");
      const bNotice = h.notice();
      assert.equal(select.value, "report-open-B");

      gateOpenA.resolve({
        ok: true,
        status: 200,
        body: { report_id: "report-open-A", report: reports.get("report-open-A") },
      });
      await new Promise((resolve) => setTimeout(resolve, 0));
      const afterLate = h.panel.getView();
      assert.equal(afterLate.report.report_id, "report-open-B");
      assert.equal(afterLate.selectedReportId, "report-open-B");
      assert.equal(h.notice(), bNotice);
      assert.equal(select.value, "report-open-B");

      // Manual historical open still works when no newer result supersedes it.
      select.value = "report-open-A";
      select.dispatch("change");
      await new Promise((resolve) => setTimeout(resolve, 0));
      assert.equal(h.panel.getView().report.report_id, "report-open-A");
      assert.equal(h.panel.getView().selectedReportId, "report-open-A");
      assert.ok(h.notice().includes("已重新打开报告"));
    } finally {
      h.close();
    }
  }

  // 5. Branch switch, parent head change, double click and preview failure.
  {
    const h = p83PanelHarness();
    try {
      const gateA = p84Deferred();
      let executes = 0;
      let failPreview = false;
      const digestOf = p84DigestService();
      h.setResponder(async (method, path, body) => {
        if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
        if (path.includes("/recompute/preview")) {
          if (failPreview) {
            failPreview = false;
            return { ok: false, status: 422, body: { detail: { code: "preview_failed", message: "synthetic preview failure" } } };
          }
          return { ok: true, status: 200, body: p83PreviewBody(digestOf(body)) };
        }
        if (path.includes("/recompute/execute")) {
          executes += 1;
          if (executes === 1) return gateA.promise;
          return p85Receipt(body.command_id, { reportId: `report-branch-${executes}`, newValue: 0.9 });
        }
        return { ok: false, status: 404, body: null };
      });
      await h.panel.preview();
      const pendingA = h.panel.execute();
      const duplicateCall = h.panel.execute();
      await Promise.resolve();
      assert.equal(h.executes().length, 1);
      assert.equal(await duplicateCall, null);
      const cmdA = h.executes()[0].body.command_id;

      // Branch switch while A is in flight.
      h.ctxRef.current = { ...h.ctxRef.current, branch: "other", commitId: "commit-other", version: 5 };
      h.panel.syncContext();
      failPreview = true;
      await h.panel.preview();
      assert.equal(h.panel.getView().preview, null);
      assert.equal(h.executeDisabled(), true);
      await h.panel.preview();
      assert.equal(h.executeDisabled(), false);
      await h.panel.execute();
      assert.equal(h.executes().length, 2);
      const otherView = h.panel.getView();
      const otherNotice = h.notice();
      const otherPreview = otherView.preview.preview_digest;
      assert.equal(otherView.report.report_id, "report-branch-2");

      gateA.resolve(p85Receipt(cmdA, { reportId: "report-main-A", newValue: 0.75 }));
      await pendingA;
      assert.equal(h.panel.getView().report.report_id, "report-branch-2");
      assert.equal(h.panel.getView().preview.preview_digest, otherPreview);
      assert.equal(h.notice(), otherNotice);
      assert.equal(h.executeDisabled(), true);
      assert.equal(h.executes().length, 2);

      // Parent head change while a new request is in flight.
      const gateB = p84Deferred();
      executes = 2;
      h.setResponder(async (method, path, body) => {
        if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
        if (path.includes("/recompute/preview")) return { ok: true, status: 200, body: p83PreviewBody(digestOf(body)) };
        if (path.includes("/recompute/execute")) {
          executes += 1;
          if (executes === 3) return gateB.promise;
          return p85Receipt(body.command_id, { reportId: "report-head-C", newValue: 0.8 });
        }
        return { ok: false, status: 404, body: null };
      });
      p84SetBandwidth(h, 52);
      await h.panel.preview();
      const pendingB = h.panel.execute();
      await Promise.resolve();
      h.ctxRef.current = {
        ...h.ctxRef.current,
        commitId: "commit-next",
        version: 6,
        cursor: { setting: "default", phase: "acquired", slot: 3, completed_slots: 3 },
      };
      h.panel.syncContext();
      await h.panel.preview();
      await h.panel.execute();
      const headView = h.panel.getView();
      const headNotice = h.notice();
      assert.equal(headView.report.report_id, "report-head-C");
      gateB.resolve(p85Receipt("ignored-cmd", { reportId: "report-head-late", newValue: 0.1 }));
      await pendingB;
      assert.equal(h.panel.getView().report.report_id, "report-head-C");
      assert.equal(h.notice(), headNotice);

      // Return to the original context: only confirmed results recover.
      h.ctxRef.current = {
        ...h.ctxRef.current,
        branch: "main",
        commitId: "commit-abc",
        version: 4,
        cursor: { setting: "default", phase: "acquired", slot: 2, completed_slots: 2 },
      };
      h.panel.syncContext();
      p84SetBandwidth(h, 50);
      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, "report-main-A");
      assert.equal(h.executeDisabled(), true);
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
    } finally {
      h.close();
    }
  }
});

// ---------------------------------------------------------------------------
// P8.6 result source switching: delayed list, failed execute, offline/history
// sources and interleaved late responses
// ---------------------------------------------------------------------------

function p86OptionValues(h) {
  const select = h.dom.byId("analysis-report-select");
  return (select?.children || [])
    .filter((child) => child.tagName === "OPTION")
    .map((child) => child.value);
}

function p86ResultSource(h) {
  const node = h.dom.byId("analysis-result-source");
  return {
    text: node?.textContent || "",
    source: node?.dataset?.source || "",
    reportId: node?.dataset?.reportId || "",
    previous: node?.dataset?.previous || "",
  };
}

async function p86Settle() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

async function p86WaitSignal(promise, label, timeoutMs = 2000) {
  let timer = null;
  try {
    await Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error(`等待超时：${label}`)), timeoutMs);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

function p86Responder({ execute = null, preview = null, reports = [] } = {}) {
  const digestOf = p84DigestService();
  const base = p85Responder({
    preview(body) {
      if (typeof preview === "function") {
        const custom = preview(body, digestOf);
        if (custom) return custom;
      }
      const plan = p83PreviewBody(digestOf(body));
      const hz = body?.change?.kind === "readout" ? body.change.patch?.bandwidth_hz : null;
      if (hz === 50000000) plan.preview_kind = "feedback_resim";
      return { ok: true, status: 200, body: plan };
    },
    execute,
  });
  for (const report of reports) base.reports.set(report.report_id, report);
  return base;
}

function p86AReceipt(commandId, reportId, extra = {}) {
  return p85Receipt(commandId, {
    reportId,
    newValue: extra.newValue ?? 0.75,
    newExperimentId: extra.newExperimentId || "exp-1~r~p86-a",
    parent: extra.parent || { experiment_id: "exp-1", branch: "main" },
    ...extra,
  });
}

function p86ProtectedClicks(h, downloads, openedExperiments, openedBranches) {
  const beforeDownloads = downloads.length;
  const beforeExperiments = openedExperiments.length;
  const beforeBranches = openedBranches.length;
  h.dom.byId("analysis-export-json-btn").dispatch("click");
  h.dom.byId("analysis-export-csv-btn").dispatch("click");
  h.dom.byId("analysis-original-btn").dispatch("click");
  h.dom.byId("analysis-open-child-btn").dispatch("click");
  return {
    downloads: downloads.length - beforeDownloads,
    experiments: openedExperiments.length - beforeExperiments,
    branches: openedBranches.length - beforeBranches,
  };
}

test("p86_delayed_report_list", async () => {
  const downloads = [];
  const openedExperiments = [];
  const openedBranches = [];
  const h = p83PanelHarness({}, {
    download: (text, name, type) => { downloads.push({ text, name, type }); },
    onOpenExperiment: (item) => { openedExperiments.push(item); },
    onOpenBranch: (item) => { openedBranches.push(item); },
  });
  try {
    const reportA = "report-A-11111111";
    const reportB = "report-B-22222222";
    const entered = p84Deferred();
    const release = p84Deferred();
    let holdNextList = false;
    const base = p86Responder({
      execute(body) {
        const hz = body.change.patch.bandwidth_hz;
        if (hz === 50000000) {
          return p86AReceipt(body.command_id, reportA, { newValue: 0.75 });
        }
        return p85Receipt(body.command_id, { reportId: reportB, newValue: 0.9 });
      },
    });
    h.setResponder(async (method, path, body) => {
      if (method === "GET" && path.endsWith("/recompute/reports") && holdNextList) {
        holdNextList = false;
        entered.resolve();
        await release.promise;
      }
      return base(method, path, body);
    });

    await h.panel.preview();
    await h.panel.execute();
    assert.equal(h.executes().length, 1);
    assert.equal(h.panel.getView().report.report_id, reportA);
    assert.equal(h.panel.getView().childExperiment.new_experiment_id, "exp-1~r~p86-a");
    const aExports = p85Exports(h, downloads);
    assert.equal(aExports.json.report_id, reportA);

    p84SetBandwidth(h, 51);
    await h.panel.preview();
    assert.equal(h.panel.getView().report.report_id, reportA);
    assert.equal(h.panel.getView().selectedReportId, reportA);
    const previewBSource = p86ResultSource(h);
    const previewOnly = p85Exports(h, downloads);
    assert.equal(previewOnly.json.report_id, reportA);
    assert.equal(previewOnly.csv, aExports.csv);
    assert.equal(h.executes().length, 1);

    holdNextList = true;
    const executing = h.panel.execute();
    let savedBeforeList = null;
    try {
      await p86WaitSignal(entered.promise, "B 成功后的报告列表 GET");
      assert.equal(h.dom.byId("analysis-report-select").value, reportB);
      const view = h.panel.getView();
      assert.equal(view.report.report_id, reportB);
      assert.equal(view.selectedReportId, reportB);
      assert.equal(view.resultSource, "recompute");
      assert.equal(view.childExperiment, null);
      assert.equal(view.childBranch, null);
      assert.ok(p86ResultSource(h).text.includes(reportB));
      assert.ok(!p86ResultSource(h).text.includes("上次已完成的结果"));
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
      assert.equal(h.executeDisabled(), true);
      savedBeforeList = p85Exports(h, downloads);
      assert.equal(savedBeforeList.json.report_id, reportB);
      assert.equal(savedBeforeList.json.rows[0].windows[0].new, 0.9);
      assert.match(savedBeforeList.csv, /,0\.9,/);
    } finally {
      release.resolve();
      await executing;
    }
    assert.equal(h.dom.byId("analysis-report-select").value, reportB);
    assert.equal(h.panel.getView().report.report_id, reportB);
    assert.equal(p86OptionValues(h).filter((value) => value === reportB).length, 1);
    assert.ok(p86OptionValues(h).includes(reportA));
    const savedAfter = p85Exports(h, downloads);
    assert.equal(savedAfter.json.report_id, reportB);
    assert.equal(savedAfter.csv, savedBeforeList.csv);
    assert.equal(h.executes().length, 2);
    assert.equal(openedBranches.length, 0);
    assert.ok(previewBSource.text.includes("上次已完成的结果"));
    assert.ok(previewBSource.text.includes(reportA));
  } finally {
    h.close();
  }

  for (const variant of ["missing", "status_503", "throws"]) {
    const downloads = [];
    const h2 = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
    });
    try {
      const reportA = `report-A-${variant}`;
      const reportB = `report-B-${variant}`;
      let listMode = "normal";
      const base = p86Responder({
        execute(body) {
          if (body.change.patch.bandwidth_hz === 50000000) {
            return p86AReceipt(body.command_id, reportA, { newValue: 0.75 });
          }
          return p85Receipt(body.command_id, { reportId: reportB, newValue: 0.9 });
        },
      });
      h2.setResponder(async (method, path, body) => {
        if (method === "GET" && path.endsWith("/recompute/reports")) {
          if (listMode === "missing") {
            const result = await base(method, path, body);
            return {
              ...result,
              body: {
                ...result.body,
                reports: result.body.reports.filter((item) => item.report_id !== reportB),
              },
            };
          }
          if (listMode === "status_503") {
            return { ok: false, status: 503, body: { detail: { code: "storage_failure", message: "synthetic list failure" } } };
          }
          if (listMode === "throws") throw new Error("synthetic list exception");
        }
        return base(method, path, body);
      });
      await h2.panel.preview();
      await h2.panel.execute();
      p84SetBandwidth(h2, 51);
      await h2.panel.preview();
      listMode = variant;
      await h2.panel.execute();
      assert.equal(h2.panel.getView().report.report_id, reportB, `${variant}: B shown despite list`);
      assert.equal(h2.dom.byId("analysis-report-select").value, reportB, `${variant}: dropdown follows B`);
      assert.ok(p86OptionValues(h2).includes(reportB), `${variant}: B option added`);
      assert.equal(h2.dom.byId("analysis-execute-btn").disabled, true, `${variant}: completed locked`);
      assert.equal(h2.executes().length, 2, `${variant}: list problem does not trigger retry`);
      const exported = p85Exports(h2, downloads);
      assert.equal(exported.json.report_id, reportB);
      assert.equal(exported.json.rows[0].windows[0].new, 0.9);
      assert.match(exported.csv, /,0\.9,/);
      listMode = "normal";
      await h2.panel.reloadReports();
      assert.equal(h2.panel.getView().report.report_id, reportB);
      assert.equal(h2.dom.byId("analysis-report-select").value, reportB);
      assert.equal(p86OptionValues(h2).filter((value) => value === reportB).length, 1);
      assert.equal(h2.executes().length, 2);
    } finally {
      h2.close();
    }
  }
});

test("p86_failed_after_success", async () => {
  const cases = [
    { name: "pending_success", kind: "pending" },
    {
      name: "empty_200",
      kind: "unknown",
      respond: () => ({ ok: true, status: 200, body: null }),
    },
    {
      name: "wrong_command_id",
      kind: "unknown",
      respond: () => p85Receipt("other-command", { reportId: "report-B-other" }),
    },
    {
      name: "status_503",
      kind: "unknown",
      respond: () => ({
        ok: false,
        status: 503,
        body: { detail: { code: "storage_failure", message: "synthetic disk failure" } },
      }),
    },
    {
      name: "reject_409_command_conflict",
      kind: "rejected",
      code: "command_conflict",
      respond: () => ({
        ok: false,
        status: 409,
        body: { detail: { code: "command_conflict", message: "synthetic same id different body" } },
      }),
    },
    {
      name: "reject_422_invalid_request",
      kind: "rejected",
      code: "invalid_request",
      respond: () => ({
        ok: false,
        status: 422,
        body: { detail: { code: "invalid_request", message: "synthetic invalid request" } },
      }),
    },
  ];
  for (const item of cases) {
    const downloads = [];
    const openedExperiments = [];
    const openedBranches = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
      onOpenExperiment: (entry) => { openedExperiments.push(entry); },
      onOpenBranch: (entry) => { openedBranches.push(entry); },
    });
    try {
      const reportA = `report-A-${item.name}`;
      const reportB = `report-B-${item.name}`;
      const derivedA = "exp-1~r~p86-a";
      const gate = p84Deferred();
      let bAttempts = 0;
      let failNextPreview = false;
      const base = p86Responder({
        preview() {
          if (failNextPreview) {
            failNextPreview = false;
            return {
              ok: false,
              status: 422,
              body: { detail: { code: "preview_failed", message: "synthetic preview failure" } },
            };
          }
          return null;
        },
        execute(body) {
          const hz = body.change.patch.bandwidth_hz;
          if (hz === 50000000) {
            return p86AReceipt(body.command_id, reportA, { newValue: 0.75, newExperimentId: derivedA });
          }
          bAttempts += 1;
          if (bAttempts === 1) {
            if (item.kind === "pending") return gate.promise;
            return item.respond(body.command_id);
          }
          return p85Receipt(body.command_id, { reportId: reportB, newValue: 0.9 });
        },
      });
      h.setResponder(base);

      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.executes().length, 1, `${item.name}: A execute`);
      const aExports = p85Exports(h, downloads);
      assert.equal(aExports.json.report_id, reportA);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);
      h.dom.byId("analysis-open-child-btn").dispatch("click");
      assert.equal(openedExperiments.at(-1).new_experiment_id, derivedA);
      const openedAfterA = openedExperiments.length;

      p84SetBandwidth(h, 51);
      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, reportA, `${item.name}: A kept after preview B`);
      assert.equal(h.panel.getView().selectedReportId, reportA, `${item.name}: A selected after preview B`);
      const previewBSource = p86ResultSource(h);
      assert.equal(p85Exports(h, downloads).json.report_id, reportA, `${item.name}: A export while previewing B`);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false, `${item.name}: A entry while previewing B`);
      assert.equal(h.dom.byId("analysis-open-child-btn").disabled, false);
      assert.equal(h.executeDisabled(), false, `${item.name}: B ready to execute`);
      assert.equal(h.executes().length, 1);
      assert.equal(openedBranches.length, 0);

      if (item.kind === "pending") {
        const pending = h.panel.execute();
        await Promise.resolve();
        assert.equal(h.executes().length, 2, `${item.name}: B sent once`);
        const cmdB = h.executes()[1].body.command_id;
        assert.equal(h.panel.getView().report, null, `${item.name}: A cleared at B start`);
        assert.equal(h.panel.getView().selectedReportId, null);
        assert.equal(h.panel.getView().childExperiment, null);
        assert.equal(h.panel.getView().childBranch, null);
        assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
        assert.equal(h.dom.byId("analysis-export-json-btn").disabled, true);
        assert.equal(h.dom.byId("analysis-export-csv-btn").disabled, true);
        const pendingClicks = p86ProtectedClicks(h, downloads, openedExperiments, openedBranches);
        assert.deepEqual(
          { d: pendingClicks.downloads, e: pendingClicks.experiments, b: pendingClicks.branches },
          { d: 0, e: 0, b: 0 },
          `${item.name}: no old side effects while pending`,
        );
        assert.ok(h.notice().includes("正在执行重算"), `${item.name}: pending notice kept after clicks`);
        gate.resolve(p85Receipt(cmdB, { reportId: reportB, newValue: 0.9 }));
        await pending;
        assert.equal(h.panel.getView().report.report_id, reportB);
        assert.equal(h.panel.getView().selectedReportId, reportB);
        assert.equal(h.dom.byId("analysis-report-select").value, reportB);
        assert.ok(p86ResultSource(h).text.includes(reportB));
        assert.ok(!p86ResultSource(h).text.includes("上次已完成的结果"));
        const bExports = p85Exports(h, downloads);
        assert.equal(bExports.json.report_id, reportB);
        assert.equal(bExports.json.rows[0].windows[0].new, 0.9);
        assert.match(bExports.csv, /,0\.9,/);
        assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
        assert.equal(h.executeDisabled(), true);
        assert.equal(h.executes().length, 2);
        assert.equal(openedExperiments.length, openedAfterA);
        assert.ok(previewBSource.text.includes("上次已完成的结果"));
        assert.ok(previewBSource.text.includes(reportA));
        continue;
      }

      await h.panel.execute();
      assert.equal(h.executes().length, 2, `${item.name}: B first send`);
      const firstB = h.executes()[1];
      let view = h.panel.getView();
      assert.equal(view.report, null, `${item.name}: no old A report`);
      assert.equal(view.selectedReportId, null, `${item.name}: no old selection`);
      assert.equal(view.execution, null, `${item.name}: no old receipt`);
      assert.equal(view.childBranch, null, `${item.name}: no old branch entry`);
      assert.equal(view.childExperiment, null, `${item.name}: no old experiment entry`);
      assert.equal(view.resultSource, null, `${item.name}: no result source`);
      assert.equal(p86ResultSource(h).text.includes(reportA), false, `${item.name}: source does not mention A`);
      const noticeBefore = h.notice();
      if (item.kind === "unknown") {
        assert.ok(noticeBefore.includes("暂时无法确认重算结果"), `${item.name}: unknown notice`);
        assert.ok(noticeBefore.includes("重试将使用原命令号"), `${item.name}: retry notice`);
        assert.ok(noticeBefore.includes(firstB.body.command_id), `${item.name}: command id in notice`);
        assert.equal(h.executeDisabled(), false, `${item.name}: retry enabled`);
      } else {
        assert.ok(noticeBefore.includes(item.code), `${item.name}: rejection reason`);
        assert.ok(noticeBefore.includes("重新预览"), `${item.name}: re-preview required`);
        assert.equal(h.executeDisabled(), true, `${item.name}: disabled after rejection`);
      }
      const guarded = p86ProtectedClicks(h, downloads, openedExperiments, openedBranches);
      assert.equal(guarded.downloads, 0, `${item.name}: no export of old data`);
      assert.equal(guarded.experiments, 0, `${item.name}: no old experiment open`);
      assert.equal(guarded.branches, 0, `${item.name}: no old branch open`);
      assert.equal(h.notice(), noticeBefore, `${item.name}: error notice preserved`);
      assert.equal(h.dom.byId("analysis-export-json-btn").disabled, true, `${item.name}: JSON disabled`);
      assert.equal(h.dom.byId("analysis-export-csv-btn").disabled, true, `${item.name}: CSV disabled`);
      assert.equal(h.dom.byId("analysis-original-btn").disabled, true, `${item.name}: original disabled`);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true, `${item.name}: child hidden`);
      assert.equal(p86OptionValues(h).includes(reportA), true, `${item.name}: history option remains`);

      if (item.kind === "unknown") {
        await h.panel.execute();
        assert.equal(h.executes().length, 3, `${item.name}: manual retry once`);
        const retry = h.executes()[2];
        assert.equal(retry.path, firstB.path, `${item.name}: retry path`);
        assert.equal(retry.body.command_id, firstB.body.command_id, `${item.name}: retry command id`);
        assert.deepEqual(retry.body, firstB.body, `${item.name}: retry body`);
        view = h.panel.getView();
        assert.equal(view.report.report_id, reportB);
        assert.equal(view.selectedReportId, reportB);
        assert.equal(h.dom.byId("analysis-report-select").value, reportB);
        const bExports = p85Exports(h, downloads);
        assert.equal(bExports.json.report_id, reportB);
        assert.equal(bExports.json.rows[0].windows[0].new, 0.9);
        assert.match(bExports.csv, /,0\.9,/);
        assert.equal(h.executeDisabled(), true);
        assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
      } else {
        assert.equal(await h.panel.execute(), null, `${item.name}: direct call blocked`);
        h.dom.byId("analysis-execute-btn").dispatch("click");
        await Promise.resolve();
        await Promise.resolve();
        assert.equal(h.executes().length, 2, `${item.name}: blocked clicks send nothing`);
        failNextPreview = true;
        await h.panel.preview();
        assert.equal(h.executeDisabled(), true, `${item.name}: failed preview keeps disabled`);
        assert.equal(await h.panel.execute(), null, `${item.name}: direct call blocked after failed preview`);
        assert.equal(h.executes().length, 2, `${item.name}: no send after failed preview`);
        await h.panel.preview();
        assert.equal(h.executeDisabled(), false, `${item.name}: enabled after re-preview`);
        assert.equal(h.executes().length, 2, `${item.name}: re-preview does not auto-send`);
        await h.panel.execute();
        assert.equal(h.executes().length, 3, `${item.name}: manual execute after re-preview`);
        const retry = h.executes()[2];
        assert.notEqual(retry.body.command_id, firstB.body.command_id, `${item.name}: fresh command id`);
        assert.equal(h.panel.getView().report.report_id, reportB);
        assert.equal(h.dom.byId("analysis-report-select").value, reportB);
        const bExports = p85Exports(h, downloads);
        assert.equal(bExports.json.report_id, reportB);
        assert.equal(bExports.json.rows[0].windows[0].new, 0.9);
        assert.match(bExports.csv, /,0\.9,/);
        assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
      }
      assert.equal(openedBranches.length, 0);
      assert.equal(openedExperiments.length, openedAfterA);
      assert.ok(previewBSource.text.includes("上次已完成的结果"));
      assert.ok(previewBSource.text.includes(reportA));
    } finally {
      h.close();
    }
  }
});

test("p86_offline_after_execute", async () => {
  const downloads = [];
  const openedExperiments = [];
  const openedBranches = [];
  const h = p83PanelHarness({}, {
    download: (text, name, type) => { downloads.push({ text, name, type }); },
    onOpenExperiment: (entry) => { openedExperiments.push(entry); },
    onOpenBranch: (entry) => { openedBranches.push(entry); },
  });
  try {
    const reportA = "report-A-33333333";
    const reportL = "report-L-44444444";
    const derivedA = "exp-1~r~p86-a3";
    const reportAObj = {
      ...p85Report(reportA, { newValue: 0.75 }),
      recompute: { mode: "closed_loop", execution: "local" },
    };
    const reportLObj = {
      ...p85Report(reportL, { newValue: 0.6 }),
      read_only: true,
      comparison: null,
    };
    const enteredAnalysis = p84Deferred();
    const analysisGate = p84Deferred();
    let analysisCalls = 0;
    const base = p86Responder({
      execute(body) {
        return p85Receipt(body.command_id, {
          report: reportAObj,
          reportId: reportA,
          newExperimentId: derivedA,
          parent: { experiment_id: "exp-1", branch: "main" },
        });
      },
    });
    h.setResponder(async (method, path, body) => {
      if (method === "POST" && path.includes("/analysis/windows")) {
        analysisCalls += 1;
        enteredAnalysis.resolve();
        await analysisGate.promise;
        return { ok: true, status: 200, body: reportLObj };
      }
      return base(method, path, body);
    });

    await h.panel.preview();
    await h.panel.execute();
    assert.equal(h.executes().length, 1);
    assert.equal(h.panel.getView().report.report_id, reportA);
    assert.equal(h.panel.getView().comparison.rows[0].right.value, 0.75);
    assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
    assert.equal(h.dom.byId("analysis-timeline-section").dataset.generatedFrom, "closed_loop_report");
    const aExports = p85Exports(h, downloads);
    assert.equal(aExports.json.report_id, reportA);
    assert.equal(aExports.json.rows[0].windows[0].new, 0.75);

    const running = h.panel.runAnalysis();
    await p86WaitSignal(enteredAnalysis.promise, "离线分析 POST");
    assert.equal(analysisCalls, 1);
    assert.equal(h.panel.getView().pending, true);
    assert.equal(h.panel.getView().report, null);
    assert.equal(h.panel.getView().childExperiment, null);
    assert.equal(h.panel.getView().selectedReportId, null);
    assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
    const noticeDuring = h.notice();
    assert.ok(noticeDuring.includes("正在读取已提交波形"), "reading notice");
    const guardedDuring = p86ProtectedClicks(h, downloads, openedExperiments, openedBranches);
    assert.equal(guardedDuring.downloads, 0, "no export during offline read");
    assert.equal(guardedDuring.experiments, 0, "no old experiment open during offline read");
    assert.equal(h.notice(), noticeDuring, "reading notice preserved");

    analysisGate.resolve();
    const runResult = await running;
    assert.equal(runResult.accepted.accepted, true);
    const viewL = h.panel.getView();
    assert.equal(viewL.report.report_id, reportL);
    assert.equal(viewL.resultSource, "offline");
    assert.equal(viewL.selectedReportId, null);
    assert.equal(viewL.comparison, null);
    assert.equal(viewL.execution, null);
    assert.equal(viewL.childBranch, null);
    assert.equal(viewL.childExperiment, null);
    assert.equal(viewL.pending, false);
    assert.equal(h.dom.byId("analysis-report-select").value, "");
    assert.ok(p86ResultSource(h).text.includes("离线分析"));
    assert.ok(p86ResultSource(h).text.includes(reportL));
    assert.ok(h.dom.byId("analysis-table").textContent.includes("0.6"));
    assert.ok(!h.dom.byId("analysis-table").textContent.includes("0.75"));
    assert.ok(h.dom.byId("analysis-compare-summary").textContent.includes("尚无比对结果"));
    assert.equal(h.dom.byId("analysis-timeline-section").dataset.generatedFrom, "branch_status");
    assert.ok(!h.dom.byId("analysis-timeline-summary").textContent.includes(reportA));
    assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
    const openBefore = openedExperiments.length;
    p86ProtectedClicks(h, downloads, openedExperiments, openedBranches);
    assert.equal(openedExperiments.length, openBefore);
    assert.equal(openedBranches.length, 0);

    const lExports = p85Exports(h, downloads);
    assert.equal(lExports.json.report_id, reportL);
    assert.equal(lExports.json.comparison, null);
    assert.equal(lExports.json.rows[0].windows[0].new, 0.6);
    assert.match(lExports.csv, /,0\.6,/);
    assert.ok(!lExports.csv.split("\n")[0].includes("report_id"), "CSV must not contain report id column");
    assert.equal(h.executes().length, 1, "offline analysis must not execute recompute");

    await h.panel.reloadReports();
    assert.equal(h.panel.getView().report.report_id, reportL);
    assert.equal(h.panel.getView().resultSource, "offline");
    assert.equal(h.dom.byId("analysis-report-select").value, "");
    const optionsAfterReload = p86OptionValues(h);
    assert.ok(optionsAfterReload.includes(reportA));
    assert.ok(!optionsAfterReload.includes(reportL), "offline report must not join saved list");
    assert.ok(h.dom.byId("analysis-compare-summary").textContent.includes("尚无比对结果"));
    assert.equal(h.executes().length, 1);

    await h.panel.preview();
    assert.equal(h.panel.getView().report.report_id, reportA);
    assert.equal(h.panel.getView().selectedReportId, reportA);
    assert.equal(h.dom.byId("analysis-report-select").value, reportA);
    assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
    assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);
    assert.equal(h.panel.getView().resultSource, "recompute");
    assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
    assert.equal(h.executes().length, 1);
    const restoredExports = p85Exports(h, downloads);
    assert.equal(restoredExports.json.report_id, reportA);
    assert.equal(restoredExports.csv, aExports.csv);
    h.dom.byId("analysis-open-child-btn").dispatch("click");
    assert.equal(openedExperiments.at(-1).new_experiment_id, derivedA);
  } finally {
    h.close();
  }
});

test("p86_history_after_execute", async () => {
  const reportA = "report-A-55555555";
  const derivedA = "exp-1~r~p86-a4";
  const makeReport = (id, options) => {
    const base = p85Report(id, { newValue: options.newValue });
    if (options.comparison === false) base.comparison = null;
    if (options.recompute) base.recompute = options.recompute;
    return base;
  };
  const scenarios = [
    {
      name: "with_comparison",
      reportId: "report-H-66666666",
      newValue: 0.82,
      comparison: true,
      legacyMarkers: true,
    },
    {
      name: "without_comparison",
      reportId: "report-H-77777777",
      newValue: 0.33,
      comparison: false,
      legacyMarkers: false,
    },
  ];
  for (const scenario of scenarios) {
    const downloads = [];
    const openedExperiments = [];
    const openedBranches = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
      onOpenExperiment: (entry) => { openedExperiments.push(entry); },
      onOpenBranch: (entry) => { openedBranches.push(entry); },
    });
    try {
      const reportH = scenario.reportId;
      const hReport = makeReport(reportH, scenario);
      const hEnvelope = {
        report_id: reportH,
        report: hReport,
        ...(scenario.legacyMarkers
          ? {
            kind: "recompute_readout",
            needs_recompute: true,
            compatibility: { needs_recompute: true, original_preserved: true },
          }
          : {}),
      };
      const base = p86Responder({
        reports: [hReport],
        execute(body) {
          return p85Receipt(body.command_id, {
            report: p85Report(reportA, { newValue: 0.75 }),
            reportId: reportA,
            newExperimentId: derivedA,
            parent: { experiment_id: "exp-1", branch: "main" },
          });
        },
      });
      h.setResponder(async (method, path, body) => {
        if (method === "GET" && path.includes(`/recompute/reports/${reportH}`)) {
          return { ok: true, status: 200, body: hEnvelope };
        }
        return base(method, path, body);
      });

      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, reportA);
      const aExports = p85Exports(h, downloads);
      assert.equal(aExports.json.report_id, reportA);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);

      const select = h.dom.byId("analysis-report-select");
      select.value = reportH;
      select.dispatch("change");
      await p86Settle();
      const viewH = h.panel.getView();
      assert.equal(viewH.report.report_id, reportH, `${scenario.name}: H shown`);
      assert.equal(viewH.selectedReportId, reportH, `${scenario.name}: H selected`);
      assert.equal(select.value, reportH, `${scenario.name}: dropdown selects H`);
      assert.equal(viewH.execution, null, `${scenario.name}: old receipt cleared`);
      assert.equal(viewH.childBranch, null, `${scenario.name}: old branch cleared`);
      assert.equal(viewH.childExperiment, null, `${scenario.name}: old experiment cleared`);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true, `${scenario.name}: child hidden`);
      assert.equal(h.dom.byId("analysis-open-child-btn").disabled, true);
      const beforeChild = openedExperiments.length;
      h.dom.byId("analysis-open-child-btn").dispatch("click");
      assert.equal(openedExperiments.length, beforeChild, `${scenario.name}: no old entry opened`);
      assert.equal(openedBranches.length, 0);
      assert.equal(viewH.resultSource, "history", `${scenario.name}: history source`);
      assert.ok(p86ResultSource(h).text.includes("历史报告"), `${scenario.name}: history label`);
      assert.ok(p86ResultSource(h).text.includes(reportH), `${scenario.name}: H id shown`);
      if (scenario.comparison) {
        assert.notEqual(viewH.comparison, null);
        assert.equal(viewH.comparison.rows[0].right.value, scenario.newValue);
        assert.ok(h.dom.byId("analysis-compare-summary").textContent.includes(String(scenario.newValue)));
      } else {
        assert.equal(viewH.comparison, null);
        assert.ok(h.dom.byId("analysis-compare-summary").textContent.includes("尚无比对结果"));
      }
      assert.ok(h.dom.byId("analysis-table").textContent.includes(String(scenario.newValue)));
      assert.ok(!h.dom.byId("analysis-table").textContent.includes("0.75"));
      const hExports = p85Exports(h, downloads);
      assert.equal(hExports.json.report_id, reportH);
      assert.equal(hExports.json.rows[0].windows[0].new, scenario.newValue);
      assert.deepEqual(hExports.json.comparison, scenario.comparison ? viewH.comparison : null);
      assert.match(hExports.csv, new RegExp(`,${String(scenario.newValue).replace(".", "\\.")},`));
      assert.ok(!hExports.csv.split("\n")[0].includes("report_id"), "CSV must not contain report id column");

      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, reportA, `${scenario.name}: re-preview restores A`);
      assert.equal(h.panel.getView().selectedReportId, reportA);
      assert.equal(h.dom.byId("analysis-report-select").value, reportA);
      assert.equal(h.panel.getView().resultSource, "recompute");
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);
      assert.ok(p86ResultSource(h).text.includes(reportA));
      assert.equal(h.executes().length, 1, `${scenario.name}: re-preview never executes`);
      assert.equal(p85Exports(h, downloads).json.report_id, reportA);
    } finally {
      h.close();
    }
  }

  const failures = [
    {
      name: "not_found",
      body: () => ({
        ok: false,
        status: 404,
        body: { detail: { code: "unknown_report", message: "synthetic missing report" } },
      }),
    },
    {
      name: "empty_body",
      body: () => ({ ok: true, status: 200, body: null }),
    },
    {
      name: "outer_id_mismatch",
      body: (reportH, hReport) => ({
        ok: true,
        status: 200,
        body: { report_id: "report-OTHER", report: hReport },
      }),
    },
    {
      name: "inner_id_mismatch",
      body: (reportH, hReport) => ({
        ok: true,
        status: 200,
        body: { report_id: reportH, report: { ...hReport, report_id: "report-OTHER" } },
      }),
    },
    {
      name: "missing_report",
      body: (reportH) => ({
        ok: true,
        status: 200,
        body: { report_id: reportH, report: null },
      }),
    },
  ];
  for (const failure of failures) {
    const downloads = [];
    const openedExperiments = [];
    const openedBranches = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
      onOpenExperiment: (entry) => { openedExperiments.push(entry); },
      onOpenBranch: (entry) => { openedBranches.push(entry); },
    });
    try {
      const reportH = `report-H-${failure.name}`;
      const hReport = makeReport(reportH, { newValue: 0.66, comparison: true });
      const base = p86Responder({
        reports: [hReport],
        execute(body) {
          return p85Receipt(body.command_id, {
            report: p85Report(reportA, { newValue: 0.75 }),
            reportId: reportA,
            newExperimentId: derivedA,
            parent: { experiment_id: "exp-1", branch: "main" },
          });
        },
      });
      h.setResponder(async (method, path, body) => {
        if (method === "GET" && path.includes(`/recompute/reports/${reportH}`)) {
          return failure.body(reportH, hReport);
        }
        return base(method, path, body);
      });
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, reportA);
      p85Exports(h, downloads);
      const select = h.dom.byId("analysis-report-select");
      select.value = reportH;
      select.dispatch("change");
      await p86Settle();
      const view = h.panel.getView();
      assert.equal(view.report, null, `${failure.name}: no old A report`);
      assert.equal(view.selectedReportId, null, `${failure.name}: invalid selection cleared`);
      assert.equal(view.resultSource, null, `${failure.name}: no result source`);
      assert.equal(view.execution, null, `${failure.name}: old receipt cleared`);
      assert.equal(view.childBranch, null);
      assert.equal(view.childExperiment, null);
      assert.equal(select.value, "", `${failure.name}: dropdown cleared`);
      assert.equal(p86OptionValues(h).includes(reportH), true, `${failure.name}: H option remains`);
      assert.equal(p86OptionValues(h).includes(reportA), true, `${failure.name}: A option remains`);
      const noticeBefore = h.notice();
      assert.ok(noticeBefore.includes("重新打开报告失败"), `${failure.name}: failure notice`);
      assert.ok(!noticeBefore.includes("已重新打开报告"), `${failure.name}: no success notice`);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);
      const guarded = p86ProtectedClicks(h, downloads, openedExperiments, openedBranches);
      assert.equal(guarded.downloads, 0, `${failure.name}: no old export`);
      assert.equal(guarded.experiments, 0, `${failure.name}: no old experiment open`);
      assert.equal(guarded.branches, 0, `${failure.name}: no old branch open`);
      assert.equal(h.notice(), noticeBefore, `${failure.name}: failure notice preserved`);
      assert.equal(h.dom.byId("analysis-export-json-btn").disabled, true);
      assert.equal(h.dom.byId("analysis-export-csv-btn").disabled, true);
      assert.equal(h.dom.byId("analysis-original-btn").disabled, true);
      assert.ok(h.dom.byId("analysis-table").textContent.includes("尚无表格数据"));

      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, reportA, `${failure.name}: A restorable`);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
      assert.equal(h.executes().length, 1);
    } finally {
      h.close();
    }
  }
});

for (const source of ["offline", "history"]) {
  for (const order of ["read-first", "execute-first"]) {
    for (const outcome of ["success", "rejected", "unknown"]) {
      test(`p86_review_late_execute ${source} ${order} ${outcome}`, async () => {
        const h = p83PanelHarness();
        const exec = p84Deferred();
        const read = p84Deferred();
        const report = p85Report("report-new-source");
        const base = p86Responder({ execute: () => exec.promise });
        h.setResponder((method, path, body) => {
          if (path.endsWith("/analysis/windows") || path.endsWith("/reports/report-new-source")) {
            return read.promise;
          }
          return base(method, path, body);
        });
        try {
          await h.panel.preview();
          const executing = h.panel.execute();
          const command = h.executes()[0].body.command_id;
          h.dom.byId("analysis-report-select").value = report.report_id;
          const reading = source === "offline" ? h.panel.runAnalysis() : h.panel.openReport();
          const finishRead = async () => {
            const body = source === "offline" ? report : { report_id: report.report_id, report };
            read.resolve({ ok: true, status: 200, body });
            await reading;
          };
          if (order === "read-first") await finishRead();
          const notice = h.notice();
          const rejected = { ok: false, status: 409, body: { detail: { code: "command_conflict" } } };
          exec.resolve(outcome === "success" ? p86AReceipt(command, "report-A")
            : outcome === "unknown" ? p83NetworkError() : rejected);
          await executing;
          assert.equal(h.notice(), notice);
          if (order === "execute-first") await finishRead();
          const v = h.panel.getView();
          assert.equal(v.resultSource, source);
          assert.equal(v.report.report_id, report.report_id);
          assert.equal(v.childExperiment, null);
          assert.equal(v.pending || v.executePending, false);
          assert.equal(h.executes().length, 1);
          if (outcome === "success") {
            await h.panel.preview();
            assert.equal(h.panel.getView().report.report_id, "report-A");
            assert.equal(h.executes().length, 1);
          } else if (outcome === "rejected") {
            assert.equal(h.executeDisabled(), true);
            await h.panel.preview();
            assert.equal(h.executeDisabled(), false);
          } else {
            await h.panel.execute();
            assert.equal(h.executes()[1].body.command_id, command);
          }
        } finally {
          exec.resolve(p83NetworkError());
          read.resolve({ ok: false, status: 404 });
          await p86Settle();
          h.close();
        }
      });
    }
  }
}

test("p86_review_preserve_history_notice", async () => {
  for (const start of ["preview", "runAnalysis"]) {
    for (const readFirst of [true, false]) {
      const h = p83PanelHarness();
      const old = p84Deferred();
      const history = p84Deferred();
      try {
        h.setResponder((method) => method === "POST" ? old.promise : history.promise);
        const pending = h.panel[start]();
        h.dom.byId("analysis-report-select").value = "missing";
        const opening = h.panel.openReport();
        const fail = async () => {
          history.resolve({ ok: false, status: 404, body: { detail: "not found" } });
          await opening;
        };
        if (readFirst) await fail();
        const notice = h.notice();
        old.resolve(p83NetworkError());
        await pending;
        assert.equal(h.notice(), notice);
        if (!readFirst) await fail();
        assert.match(h.notice(), /重新打开报告失败/);
      } finally {
        h.close();
      }
    }
  }
});

test("p86_review_invalid_reports", async () => {
  for (const fields of [{}, { rows: {} }, { rows: [null] }, { rows: [{ windows: {} }] },
    { rows: [], windows: {} }, { rows: [], missing: [null] }, { rows: [], comparison: { rows: {} } }]) {
    const h = p83PanelHarness();
    try {
      const report = { report_id: "invalid", ...fields };
      const receipt = p83ExecuteReceipt("invalid-body");
      receipt.body.detail = { report_id: report.report_id, report };
      assert.equal(classifyExecuteResult(receipt, "invalid-body", { kind: "readout" }).kind, "unknown");
      h.setResponder((method) => ({ ok: true, status: 200,
        body: method === "GET" ? { report_id: "invalid", report } : report }));
      await h.panel.runAnalysis();
      assert.match(h.notice(), /离线分析失败/);
      assert.equal(h.panel.getView().report, null);
      h.dom.byId("analysis-report-select").value = "invalid";
      await h.panel.openReport();
      assert.match(h.notice(), /重新打开报告失败/);
      assert.equal(h.panel.getView().report, null);
    } finally {
      h.close();
    }
  }
});

test("p86_review_legacy_export_id", async () => {
  const downloads = [];
  const h = p83PanelHarness({}, { download: (text, name, type) => downloads.push({ text, name, type }) });
  try {
    const report = p85Report("old-H");
    delete report.report_id;
    h.setResponder(() => ({ ok: true, status: 200, body: { report_id: "old-H", report } }));
    h.dom.byId("analysis-report-select").value = "old-H";
    await h.panel.openReport();
    assert.equal(h.dom.byId("analysis-result-source").dataset.reportId, "old-H");
    assert.equal(p85Exports(h, downloads).json.report_id, "old-H");
    assert.equal(report.report_id, undefined);
  } finally {
    h.close();
  }
});

test("p86_review_preview_cancels_pending_compare", async () => {
  const h = p83PanelHarness({ branches: ["main", "child"] });
  const gate = p84Deferred();
  const base = p86Responder();
  try {
    h.setResponder((method, path, body) => path.includes("/compare") ? gate.promise : base(method, path, body));
    h.dom.byId("analysis-compare-branch").value = "child";
    const comparing = h.panel.compareBranches();
    assert.equal(h.panel.getView().branchComparePending, true);
    await h.panel.preview();
    const notice = h.notice();
    gate.resolve({ ok: true, body: p85Report("old").comparison });
    await comparing;
    assert.equal(h.panel.getView().branchComparePending, false);
    assert.equal(h.panel.getView().branchComparison, null);
    assert.equal(h.notice(), notice);
  } finally {
    h.close();
  }
});

test("p86_late_result_sources", async () => {
  // 1. Suspended history read released after a newer offline result.
  {
    const downloads = [];
    const openedExperiments = [];
    const openedBranches = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
      onOpenExperiment: (entry) => { openedExperiments.push(entry); },
      onOpenBranch: (entry) => { openedBranches.push(entry); },
    });
    try {
      const reportA = "report-A-late1";
      const reportH = "report-H-late1";
      const reportL = "report-L-late1";
      const hReport = p85Report(reportH, { newValue: 0.81 });
      const lReport = { ...p85Report(reportL, { newValue: 0.62 }), comparison: null };
      const openEntered = p84Deferred();
      const openGate = p84Deferred();
      const base = p86Responder({
        reports: [hReport],
        execute(body) {
          return p85Receipt(body.command_id, {
            report: p85Report(reportA, { newValue: 0.75 }),
            reportId: reportA,
            newExperimentId: "exp-1~r~p86-a5",
            parent: { experiment_id: "exp-1", branch: "main" },
          });
        },
      });
      h.setResponder(async (method, path, body) => {
        if (method === "GET" && path.includes(`/recompute/reports/${reportH}`)) {
          openEntered.resolve();
          await openGate.promise;
          return { ok: true, status: 200, body: { report_id: reportH, report: hReport } };
        }
        if (method === "POST" && path.includes("/analysis/windows")) {
          return { ok: true, status: 200, body: lReport };
        }
        return base(method, path, body);
      });
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, reportA);
      const select = h.dom.byId("analysis-report-select");
      select.value = reportH;
      select.dispatch("change");
      await p86WaitSignal(openEntered.promise, "历史报告读取进入");
      assert.equal(h.panel.getView().report, null, "reading history clears old A");
      assert.ok(h.notice().includes("正在读取历史报告"));

      await h.panel.runAnalysis();
      assert.equal(h.panel.getView().report.report_id, reportL);
      assert.equal(h.panel.getView().resultSource, "offline");
      const lExports = p85Exports(h, downloads);
      assert.equal(lExports.json.report_id, reportL);
      await p86Settle();
      const noticeBeforeRelease = h.notice();
      const tableBeforeRelease = h.dom.byId("analysis-table").textContent;
      const optionsBeforeRelease = p86OptionValues(h);
      openGate.resolve();
      await p86Settle();
      assert.equal(h.panel.getView().report.report_id, reportL, "late history must not replace L");
      assert.equal(h.panel.getView().resultSource, "offline");
      assert.equal(h.panel.getView().selectedReportId, null);
      assert.equal(select.value, "");
      assert.equal(h.notice(), noticeBeforeRelease, "late history must not change notice");
      assert.equal(h.dom.byId("analysis-table").textContent, tableBeforeRelease);
      assert.deepEqual(p86OptionValues(h), optionsBeforeRelease);
      assert.ok(p86ResultSource(h).text.includes("离线分析"));
      assert.equal(p86ResultSource(h).text.includes(reportH), false);
      assert.equal(p85Exports(h, downloads).json.report_id, reportL);
      assert.equal(openedExperiments.length, 0);
      assert.equal(openedBranches.length, 0);
    } finally {
      h.close();
    }
  }

  // 2. Suspended offline analysis released after a newer history report.
  {
    const downloads = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
    });
    try {
      const reportA = "report-A-late2";
      const reportH = "report-H-late2";
      const reportL = "report-L-late2";
      const hReport = p85Report(reportH, { newValue: 0.83 });
      const lReport = { ...p85Report(reportL, { newValue: 0.61 }), comparison: null };
      const analysisEntered = p84Deferred();
      const analysisGate = p84Deferred();
      const base = p86Responder({
        reports: [hReport],
        execute(body) {
          return p85Receipt(body.command_id, {
            report: p85Report(reportA, { newValue: 0.75 }),
            reportId: reportA,
            newExperimentId: "exp-1~r~p86-a5",
            parent: { experiment_id: "exp-1", branch: "main" },
          });
        },
      });
      h.setResponder(async (method, path, body) => {
        if (method === "POST" && path.includes("/analysis/windows")) {
          analysisEntered.resolve();
          await analysisGate.promise;
          return { ok: true, status: 200, body: lReport };
        }
        if (method === "GET" && path.includes(`/recompute/reports/${reportH}`)) {
          return { ok: true, status: 200, body: { report_id: reportH, report: hReport } };
        }
        return base(method, path, body);
      });
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, reportA);
      const running = h.panel.runAnalysis();
      await p86WaitSignal(analysisEntered.promise, "离线分析进入");
      assert.equal(h.panel.getView().report, null);
      assert.equal(h.panel.getView().pending, true);

      const select = h.dom.byId("analysis-report-select");
      select.value = reportH;
      select.dispatch("change");
      await p86Settle();
      assert.equal(h.panel.getView().report.report_id, reportH, "newer history H shown");
      assert.equal(h.panel.getView().resultSource, "history");
      assert.equal(h.panel.getView().selectedReportId, reportH);
      assert.equal(h.panel.getView().pending, false, "superseded offline read not stuck");
      assert.equal(select.value, reportH);
      assert.ok(h.notice().includes("已重新打开报告"));
      const hExports = p85Exports(h, downloads);
      assert.equal(hExports.json.report_id, reportH);
      await p86Settle();
      const noticeBeforeRelease = h.notice();
      const tableBeforeRelease = h.dom.byId("analysis-table").textContent;
      const optionsBeforeRelease = p86OptionValues(h);
      const compareBeforeRelease = h.dom.byId("analysis-compare-summary").textContent;

      analysisGate.resolve();
      const runResult = await running;
      assert.equal(runResult.accepted.accepted, false, "late offline rejected");
      assert.equal(runResult.accepted.late, true);
      assert.equal(h.panel.getView().report.report_id, reportH, "late offline must not replace H");
      assert.equal(h.panel.getView().resultSource, "history");
      assert.equal(h.panel.getView().selectedReportId, reportH);
      assert.equal(h.panel.getView().pending, false);
      assert.equal(select.value, reportH);
      assert.equal(h.notice(), noticeBeforeRelease, "late offline must not change notice");
      assert.equal(h.dom.byId("analysis-table").textContent, tableBeforeRelease);
      assert.deepEqual(p86OptionValues(h), optionsBeforeRelease);
      assert.equal(h.dom.byId("analysis-compare-summary").textContent, compareBeforeRelease);
      assert.ok(p86ResultSource(h).text.includes("历史报告"));
      assert.equal(p85Exports(h, downloads).json.report_id, reportH);
    } finally {
      h.close();
    }
  }

  // 3. Suspended report list GET released after a newer offline result.
  {
    const downloads = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
    });
    try {
      const reportA = "report-A-late3";
      const reportB = "report-B-late3";
      const reportH = "report-H-late3";
      const reportL = "report-L-late3";
      const hReport = p85Report(reportH, { newValue: 0.86 });
      const lReport = { ...p85Report(reportL, { newValue: 0.63 }), comparison: null };
      const listEntered = p84Deferred();
      const listRelease = p84Deferred();
      let holdList = false;
      const base = p86Responder({
        reports: [hReport],
        execute(body) {
          if (body.change.patch.bandwidth_hz === 50000000) {
            return p85Receipt(body.command_id, {
              report: p85Report(reportA, { newValue: 0.75 }),
              reportId: reportA,
              newExperimentId: "exp-1~r~p86-a5",
              parent: { experiment_id: "exp-1", branch: "main" },
            });
          }
          return p85Receipt(body.command_id, {
            report: p85Report(reportB, { newValue: 0.9 }),
            reportId: reportB,
          });
        },
      });
      h.setResponder(async (method, path, body) => {
        if (method === "GET" && path.endsWith("/recompute/reports") && holdList) {
          holdList = false;
          listEntered.resolve();
          await listRelease.promise;
        }
        if (method === "POST" && path.includes("/analysis/windows")) {
          return { ok: true, status: 200, body: lReport };
        }
        return base(method, path, body);
      });
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, reportA);
      p84SetBandwidth(h, 51);
      await h.panel.preview();
      holdList = true;
      const executing = h.panel.execute();
      let noticeBeforeRelease = "";
      let tableBeforeRelease = "";
      let optionsBeforeRelease = [];
      try {
        await p86WaitSignal(listEntered.promise, "B 成功后的列表 GET");
        assert.equal(h.panel.getView().report.report_id, reportB);
        await h.panel.runAnalysis();
        assert.equal(h.panel.getView().report.report_id, reportL);
        assert.equal(h.panel.getView().resultSource, "offline");
        assert.equal(h.panel.getView().selectedReportId, null);
        assert.equal(h.dom.byId("analysis-report-select").value, "", "offline keeps dropdown empty");
        assert.ok(h.notice().includes("离线分析完成"));
        const lExports = p85Exports(h, downloads);
        assert.equal(lExports.json.report_id, reportL);
        await p86Settle();
        noticeBeforeRelease = h.notice();
        tableBeforeRelease = h.dom.byId("analysis-table").textContent;
        optionsBeforeRelease = p86OptionValues(h);
      } finally {
        listRelease.resolve();
        await executing;
      }
      await p86Settle();
      assert.equal(h.panel.getView().report.report_id, reportL, "late list must not replace L");
      assert.equal(h.panel.getView().resultSource, "offline");
      assert.equal(h.panel.getView().selectedReportId, null);
      assert.equal(h.dom.byId("analysis-report-select").value, "", "list refresh must not auto-select saved report");
      assert.equal(h.notice(), noticeBeforeRelease, "late list must not change notice");
      assert.equal(h.dom.byId("analysis-table").textContent, tableBeforeRelease);
      const optionsAfter = p86OptionValues(h);
      assert.ok(optionsAfter.includes(reportA));
      assert.ok(optionsAfter.includes(reportB));
      assert.ok(optionsAfter.includes(reportH));
      assert.ok(!optionsAfter.includes(reportL), "offline L never joins saved list");
      assert.equal(optionsAfter.filter((value) => value === reportB).length, 1);
      assert.ok(noticeBeforeRelease.includes("已准备"));
      assert.equal(h.executes().length, 2);
      assert.equal(p85Exports(h, downloads).json.report_id, reportL);
    } finally {
      h.close();
    }
  }

  // 4. Suspended branch compare released after a newer recompute result, plus
  // legal independent branch comparison export when no report is displayed.
  {
    const downloads = [];
    const openedExperiments = [];
    const openedBranches = [];
    const h = p83PanelHarness({ branches: ["main", "child"] }, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
      onOpenExperiment: (entry) => { openedExperiments.push(entry); },
      onOpenBranch: (entry) => { openedBranches.push(entry); },
    });
    try {
      const reportA = "report-A-late4";
      const reportB = "report-B-late4";
      const comparePayload = p85Report("report-compare-late4", { newValue: 0.99 }).comparison;
      const compareEntered = p84Deferred();
      const compareGate = p84Deferred();
      const base = p86Responder({
        execute(body) {
          if (body.change.patch.bandwidth_hz === 50000000) {
            return p85Receipt(body.command_id, {
              report: p85Report(reportA, { newValue: 0.75 }),
              reportId: reportA,
              newExperimentId: "exp-1~r~p86-a5",
              parent: { experiment_id: "exp-1", branch: "main" },
            });
          }
          return p85Receipt(body.command_id, {
            report: p85Report(reportB, { newValue: 0.9 }),
            reportId: reportB,
          });
        },
      });
      h.setResponder(async (method, path, body) => {
        if (method === "GET" && path.includes("/compare")) {
          compareEntered.resolve();
          await compareGate.promise;
          return { ok: true, status: 200, body: comparePayload };
        }
        return base(method, path, body);
      });
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, reportA);
      h.dom.byId("analysis-compare-branch").value = "child";
      h.dom.byId("analysis-compare-btn").dispatch("click");
      await p86WaitSignal(compareEntered.promise, "分支对比 GET");
      assert.equal(h.panel.getView().branchComparePending, true);

      p84SetBandwidth(h, 51);
      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.panel.getView().report.report_id, reportB);
      assert.equal(h.panel.getView().resultSource, "recompute");
      assert.equal(h.panel.getView().branchComparison, null);
      assert.equal(h.panel.getView().branchComparePending, false);
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
      const compareSummaryB = h.dom.byId("analysis-compare-summary").textContent;
      assert.ok(compareSummaryB.includes("0.9"), "shows B comparison");
      assert.ok(!compareSummaryB.includes("0.49"), "must not show stale branch comparison");
      const bExports = p85Exports(h, downloads);
      assert.equal(bExports.json.report_id, reportB);
      await p86Settle();
      const noticeBeforeRelease = h.notice();
      const tableBeforeRelease = h.dom.byId("analysis-table").textContent;

      compareGate.resolve();
      await p86Settle();
      assert.equal(h.panel.getView().report.report_id, reportB, "late compare must not replace B");
      assert.equal(h.panel.getView().branchComparison, null);
      assert.equal(h.panel.getView().branchComparePending, false);
      assert.equal(h.panel.getView().selectedReportId, reportB);
      assert.equal(h.dom.byId("analysis-report-select").value, reportB);
      assert.equal(h.notice(), noticeBeforeRelease, "late compare must not change notice");
      assert.equal(h.dom.byId("analysis-table").textContent, tableBeforeRelease);
      assert.equal(h.dom.byId("analysis-compare-summary").textContent, compareSummaryB);
      assert.equal(p85Exports(h, downloads).json.report_id, reportB);
      assert.equal(openedExperiments.length, 0);
      assert.equal(openedBranches.length, 0);
    } finally {
      h.close();
    }

    const legalDownloads = [];
    const legal = p83PanelHarness({ branches: ["main", "child"] }, {
      download: (text, name, type) => { legalDownloads.push({ text, name, type }); },
    });
    try {
      const comparePayload = p85Report("report-compare-legal", { newValue: 0.98 }).comparison;
      legal.setResponder(async (method, path, body) => {
        if (method === "GET" && path.includes("/compare")) {
          return { ok: true, status: 200, body: comparePayload };
        }
        if (method === "GET") return { ok: true, status: 200, body: { reports: [] } };
        return { ok: false, status: 404, body: null };
      });
      legal.dom.byId("analysis-compare-branch").value = "child";
      legal.dom.byId("analysis-compare-btn").dispatch("click");
      await p86Settle();
      assert.notEqual(legal.panel.getView().branchComparison, null);
      assert.equal(legal.panel.getView().report, null);
      legal.dom.byId("analysis-export-json-btn").dispatch("click");
      assert.equal(legalDownloads.length, 1);
      assert.match(legalDownloads[0].name, /branch-comparison\.json$/);
      assert.equal(JSON.parse(legalDownloads[0].text).rows[0].right.value, 0.98);
      assert.ok(legal.notice().includes("已准备分支对比 JSON"));
      assert.equal(legal.panel.getView().resultSource, null);
    } finally {
      legal.close();
    }
  }

  // 5a. Execute in flight while switching branch.
  {
    const downloads = [];
    const openedExperiments = [];
    const openedBranches = [];
    const h = p83PanelHarness({ branches: ["main", "other"] }, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
      onOpenExperiment: (entry) => { openedExperiments.push(entry); },
      onOpenBranch: (entry) => { openedBranches.push(entry); },
    });
    try {
      const reportA = "report-A-late5a";
      const reportB = "report-B-late5a";
      const derivedA = "exp-1~r~p86-a5a";
      const derivedB = "exp-other~r~p86-b5a";
      const gateA = p84Deferred();
      let executes = 0;
      const base = p86Responder({
        execute(body) {
          executes += 1;
          if (executes === 1) return gateA.promise;
          return p85Receipt(body.command_id, {
            report: p85Report(reportB, { newValue: 0.9 }),
            reportId: reportB,
            newExperimentId: derivedB,
            parent: { experiment_id: "exp-1", branch: "other" },
          });
        },
      });
      h.setResponder(base);
      await h.panel.preview();
      const pendingA = h.panel.execute();
      await Promise.resolve();
      assert.equal(h.executes().length, 1);
      const cmdA = h.executes()[0].body.command_id;
      assert.equal(h.panel.getView().report, null, "A display cleared while in flight");

      h.ctxRef.current = {
        ...h.ctxRef.current,
        branch: "other",
        commitId: "commit-other",
        version: 5,
        cursor: { setting: "default", phase: "acquired", slot: 3, completed_slots: 3 },
      };
      h.panel.syncContext();
      const switchNotice = h.notice();
      assert.ok(switchNotice.includes("已切换实验、分支或提交"));
      assert.equal(h.panel.getView().report, null);
      assert.equal(h.panel.getView().resultSource, null);
      const guarded = p86ProtectedClicks(h, downloads, openedExperiments, openedBranches);
      assert.equal(guarded.downloads, 0);
      assert.equal(h.notice(), switchNotice);

      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.executes().length, 2);
      const viewB = h.panel.getView();
      assert.equal(viewB.report.report_id, reportB);
      assert.equal(viewB.resultSource, "recompute");
      assert.equal(viewB.childExperiment.new_experiment_id, derivedB);
      assert.equal(h.dom.byId("analysis-report-select").value, reportB);
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
      const bExports = p85Exports(h, downloads);
      assert.equal(bExports.json.report_id, reportB);
      await p86Settle();
      const bNotice = h.notice();
      const bTable = h.dom.byId("analysis-table").textContent;

      gateA.resolve(p85Receipt(cmdA, {
        report: p85Report(reportA, { newValue: 0.75 }),
        reportId: reportA,
        newExperimentId: derivedA,
        parent: { experiment_id: "exp-1", branch: "main" },
      }));
      await pendingA;
      assert.equal(h.panel.getView().report.report_id, reportB, "late A must not replace B");
      assert.equal(h.panel.getView().resultSource, "recompute");
      assert.equal(h.panel.getView().selectedReportId, reportB);
      assert.equal(h.dom.byId("analysis-report-select").value, reportB);
      assert.equal(h.notice(), bNotice);
      assert.equal(h.dom.byId("analysis-table").textContent, bTable);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedB);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, false);
      assert.equal(p85Exports(h, downloads).json.report_id, reportB);
      assert.equal(h.executeDisabled(), true);
      assert.equal(h.executes().length, 2);

      h.ctxRef.current = {
        ...h.ctxRef.current,
        branch: "main",
        commitId: "commit-abc",
        version: 4,
        cursor: { setting: "default", phase: "acquired", slot: 2, completed_slots: 2 },
      };
      h.panel.syncContext();
      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, reportA, "confirmed A restored");
      assert.equal(h.panel.getView().resultSource, "recompute");
      assert.equal(h.panel.getView().selectedReportId, reportA);
      assert.equal(h.dom.byId("analysis-report-select").value, reportA);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
      assert.equal(h.executes().length, 2, "restore sends no execute");
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
      assert.equal(p85Exports(h, downloads).json.report_id, reportA);
    } finally {
      h.close();
    }
  }

  // 5b. Execute in flight while switching detector.
  {
    const downloads = [];
    const openedExperiments = [];
    const openedBranches = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
      onOpenExperiment: (entry) => { openedExperiments.push(entry); },
      onOpenBranch: (entry) => { openedBranches.push(entry); },
    });
    try {
      const reportA = "report-A-late5b";
      const derivedA = "exp-1~r~p86-a5b";
      const gateA = p84Deferred();
      let executes = 0;
      const base = p86Responder({
        execute(body) {
          executes += 1;
          return gateA.promise;
        },
      });
      h.setResponder(base);
      await h.panel.preview();
      const pendingA = h.panel.execute();
      await Promise.resolve();
      assert.equal(h.executes().length, 1);
      const cmdA = h.executes()[0].body.command_id;
      const det = h.dom.byId("analysis-detector-select");
      det.value = "hd2";
      det.dispatch("change");
      const switchNotice = h.notice();
      assert.equal(h.panel.getView().detector, "hd2");
      assert.ok(switchNotice.includes("探测器已切换"));
      assert.equal(h.panel.getView().report, null);
      assert.equal(h.panel.getView().childExperiment, null);
      assert.equal(h.dom.byId("analysis-open-child-btn").hidden, true);

      gateA.resolve(p85Receipt(cmdA, {
        report: p85Report(reportA, { newValue: 0.75 }),
        reportId: reportA,
        newExperimentId: derivedA,
        parent: { experiment_id: "exp-1", branch: "main" },
      }));
      await pendingA;
      assert.equal(h.panel.getView().detector, "hd2");
      assert.equal(h.panel.getView().report, null, "late A must not appear on other detector");
      assert.equal(h.panel.getView().resultSource, null);
      assert.equal(h.panel.getView().childExperiment, null);
      assert.equal(h.notice(), switchNotice, "detector notice preserved");
      assert.equal(h.dom.byId("analysis-report-select").value, "");
      assert.equal(h.executeDisabled(), true);
      const guarded = p86ProtectedClicks(h, downloads, openedExperiments, openedBranches);
      assert.equal(guarded.downloads, 0);
      assert.equal(guarded.experiments, 0);
      assert.equal(h.notice(), switchNotice);
      assert.equal(h.panel.getView().executePending, false);

      det.value = "hd1";
      det.dispatch("change");
      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, reportA, "confirmed A restored on hd1");
      assert.equal(h.panel.getView().selectedReportId, reportA);
      assert.equal(h.dom.byId("analysis-report-select").value, reportA);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
      assert.equal(h.executes().length, 1);
      assert.equal(p85Exports(h, downloads).json.report_id, reportA);
    } finally {
      h.close();
    }
  }

  // 5c. Execute in flight while the parent commit advances.
  {
    const downloads = [];
    const h = p83PanelHarness({}, {
      download: (text, name, type) => { downloads.push({ text, name, type }); },
    });
    try {
      const reportA = "report-A-late5c";
      const reportC = "report-C-late5c";
      const derivedA = "exp-1~r~p86-a5c";
      const derivedC = "exp-1~r~p86-c5c";
      const gateA = p84Deferred();
      let executes = 0;
      const base = p86Responder({
        execute(body) {
          executes += 1;
          if (executes === 1) return gateA.promise;
          return p85Receipt(body.command_id, {
            report: p85Report(reportC, { newValue: 0.8 }),
            reportId: reportC,
            newExperimentId: derivedC,
            parent: { experiment_id: "exp-1", branch: "main" },
          });
        },
      });
      h.setResponder(base);
      await h.panel.preview();
      const pendingA = h.panel.execute();
      await Promise.resolve();
      assert.equal(h.executes().length, 1);
      const cmdA = h.executes()[0].body.command_id;

      h.ctxRef.current = {
        ...h.ctxRef.current,
        commitId: "commit-next",
        version: 5,
        cursor: { setting: "default", phase: "acquired", slot: 3, completed_slots: 3 },
      };
      h.panel.syncContext();
      const headNotice = h.notice();
      assert.ok(headNotice.includes("已切换实验、分支或提交"));
      assert.equal(h.panel.getView().report, null);
      const guardedHead = p86ProtectedClicks(h, downloads, [], []);
      assert.equal(guardedHead.downloads, 0);
      assert.equal(h.notice(), headNotice);

      await h.panel.preview();
      await h.panel.execute();
      assert.equal(h.executes().length, 2, "new head execute sent");
      const cmdC = h.executes()[1].body.command_id;
      assert.notEqual(cmdC, cmdA);
      assert.equal(h.executes()[1].body.expected_head.commit_id, "commit-next");
      assert.equal(h.panel.getView().report.report_id, reportC);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedC);
      assert.equal(h.dom.byId("analysis-report-select").value, reportC);
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
      const cExports = p85Exports(h, downloads);
      assert.equal(cExports.json.report_id, reportC);
      await p86Settle();
      const cNotice = h.notice();
      const cTable = h.dom.byId("analysis-table").textContent;

      gateA.resolve(p85Receipt(cmdA, {
        report: p85Report(reportA, { newValue: 0.75 }),
        reportId: reportA,
        newExperimentId: derivedA,
        parent: { experiment_id: "exp-1", branch: "main" },
      }));
      await pendingA;
      assert.equal(h.panel.getView().report.report_id, reportC, "late A must not replace newer head result");
      assert.equal(h.panel.getView().selectedReportId, reportC);
      assert.equal(h.dom.byId("analysis-report-select").value, reportC);
      assert.equal(h.notice(), cNotice);
      assert.equal(h.dom.byId("analysis-table").textContent, cTable);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedC);
      assert.equal(p85Exports(h, downloads).json.report_id, reportC);
      assert.equal(h.executeDisabled(), true);
      assert.equal(h.executes().length, 2);

      h.ctxRef.current = {
        ...h.ctxRef.current,
        commitId: "commit-abc",
        version: 4,
        cursor: { setting: "default", phase: "acquired", slot: 2, completed_slots: 2 },
      };
      h.panel.syncContext();
      await h.panel.preview();
      assert.equal(h.panel.getView().report.report_id, reportA, "confirmed A restored on old head");
      assert.equal(h.panel.getView().selectedReportId, reportA);
      assert.equal(h.dom.byId("analysis-report-select").value, reportA);
      assert.equal(h.panel.getView().childExperiment.new_experiment_id, derivedA);
      assert.equal(h.executes().length, 2, "restore sends no execute");
      assert.ok(h.notice().includes(P83_COMPLETED_NOTICE));
    } finally {
      h.close();
    }
  }
});
