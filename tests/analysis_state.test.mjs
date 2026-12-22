/* P7A — offline analysis pure state tests: range endpoints, unit round-trip,
   invalid windows, stale response after branch switch, table stats and export. */
import test from "node:test";
import assert from "node:assert/strict";

import {
  acceptAnalysisResponse,
  acceptExecuteResponse,
  acceptPreviewResponse,
  beginExecute,
  beginPreview,
  beginRequest,
  buildAnalysisRequest,
  buildBranchCompareRequest,
  buildExecuteCommand,
  buildPreviewRequest,
  buildRecomputeChange,
  buildReportsRequest,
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

function p83PanelHarness(context = {}) {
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
  const panel = initAnalysisPanel({
    root: dom.root,
    h: dom.h,
    api,
    getContext: () => ctxRef.current,
    recompute: () => ({ connected: true, enabled: true }),
    download: () => {},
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
