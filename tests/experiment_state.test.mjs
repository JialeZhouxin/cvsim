/* P4 C1 — experiment view state, command ledger and progress leaf tests. */
import test from "node:test";
import assert from "node:assert/strict";

import {
  applyCommandReceipt,
  applyExperimentDetail,
  axisProgress,
  buildBranchCommand,
  commandNeedsNewId,
  commandStatusLabel,
  createCommandLedger,
  currentBranch,
  exportSummary,
  phaseDisplay,
  selectBranch,
  summarizeBranch,
} from "../cvsim/lab/static/experiment_state.js";

function detail() {
  const cursor = {
    setting: "default",
    setting_index: 0,
    phase: "not_started",
    slot: 0,
    event_index: 0,
    slot_open: false,
    completed_slots: 0,
  };
  return {
    experiment_id: "exp-1",
    identity: "id-1",
    branches: [
      {
        branch_id: "exp-1/main",
        branch: "main",
        version: 1,
        commit_id: "c-main-1",
        status: {
          phase: "not_started",
          setting_index: 0,
          setting: "default",
          completed_slots: 0,
          cursor,
        },
        cursor,
        settings_progress: [
          { name: "x", total_slots: 3, warmup_slots: 0, acquisition_slots: 3, completed_slots: 0 },
          { name: "p", total_slots: 3, warmup_slots: 0, acquisition_slots: 3, completed_slots: 0 },
        ],
        checkpoints: [],
        diagnostics: [],
      },
      {
        branch_id: "exp-1/child",
        branch: "child",
        version: 1,
        commit_id: "c-child-1",
        status: { phase: "paused", setting_index: 0, completed_slots: 1, cursor: { ...cursor, phase: "paused", completed_slots: 1 } },
        cursor: { ...cursor, phase: "paused", completed_slots: 1 },
        settings_progress: [],
        checkpoints: [],
        diagnostics: [],
      },
    ],
  };
}

function receipt(over = {}) {
  return {
    command_id: "cmd-1",
    status: "committed",
    experiment_id: "exp-1",
    branch_id: "exp-1/main",
    commit_id: "c-main-2",
    parent_commit_id: "c-main-1",
    version: 2,
    cursor: {
      setting: "default",
      setting_index: 0,
      phase: "not_started",
      slot: 0,
      event_index: 1,
      slot_open: true,
      completed_slots: 1,
    },
    ...over,
  };
}

test("late_response_keeps_current_branch", () => {
  let view = applyExperimentDetail(null, detail());
  view = selectBranch(view, "exp-1/child");
  assert.equal(view.currentBranchId, "exp-1/child");
  // A committed receipt for main arrives after the user switched to child.
  const request = { branchId: "exp-1/main", commandId: "cmd-1" };
  const result = applyCommandReceipt(view, request, receipt());
  assert.equal(result.accepted, false);
  assert.equal(result.reason, "late_response_other_branch");
  assert.equal(result.view.currentBranchId, "exp-1/child");
  assert.equal(result.view.branches["exp-1/main"].version, 1);
  assert.equal(result.view.branches["exp-1/main"].commit_id, "c-main-1");
  // Selecting main again still shows the original committed head.
  const back = selectBranch(result.view, "exp-1/main");
  assert.equal(currentBranch(back).version, 1);
  // A refreshed detail must not steal the user's branch selection either.
  const refreshed = applyExperimentDetail(back, detail());
  assert.equal(refreshed.currentBranchId, "exp-1/main");
  const refreshedChild = applyExperimentDetail(view, detail());
  assert.equal(refreshedChild.currentBranchId, "exp-1/child");
});

test("retry_reuses_command_id", () => {
  const ledger = createCommandLedger("cmd");
  const view = applyExperimentDetail(null, detail());
  const branch = view.branches["exp-1/main"];
  const first = ledger.create("step_slot", branch);
  assert.equal(first.command_id, "cmd-1");
  assert.equal(first.expected_version, 1);
  assert.equal(first.expected_commit_id, "c-main-1");
  assert.equal(first.expected_cursor.slot, 0);
  // Network failure: retry reuses the identical command id and body.
  const retry = ledger.retry(first.command_id);
  assert.deepEqual(retry, first);
  assert.equal(ledger.pending(), 1);
  // A client-only retry marker is excluded from the semantic request identity.
  assert.equal(commandNeedsNewId("network"), false);
  assert.equal(commandNeedsNewId("http"), true);
  // After commit, the ledger entry resolves and a second step needs a new id.
  ledger.resolve(first.command_id, receipt({ command_id: "cmd-1" }));
  assert.equal(ledger.retry("cmd-1"), null);
  assert.equal(ledger.pending(), 0);
  assert.ok(ledger.commandIds().includes("cmd-1"));
});

test("two_steps_use_new_cursor", () => {
  let view = applyExperimentDetail(null, detail());
  const ledger = createCommandLedger("step");
  const first = ledger.create("step_slot", view.branches["exp-1/main"]);
  const updated = applyCommandReceipt(view, { branchId: "exp-1/main", commandId: first.command_id }, receipt({ command_id: first.command_id }));
  assert.equal(updated.accepted, true);
  view = updated.view;
  const branch = view.branches["exp-1/main"];
  assert.equal(branch.version, 2);
  assert.equal(branch.commit_id, "c-main-2");
  assert.equal(branch.cursor.completed_slots, 1);
  // The next legal step must be bound to the newly committed head and cursor.
  const second = ledger.create("step_slot", branch);
  assert.notEqual(second.command_id, first.command_id);
  assert.equal(second.expected_version, 2);
  assert.equal(second.expected_commit_id, "c-main-2");
  assert.equal(second.expected_cursor.completed_slots, 1);
  assert.equal(second.expected_cursor.event_index, 1);
  // Reusing the stale first command body instead is detected as cursor conflict.
  const stale = buildBranchCommand({
    op: "step_slot",
    branch: { ...branch, version: 1, commit_id: "c-main-1", cursor: first.expected_cursor },
    commandId: "step-stale",
  });
  assert.equal(stale.expected_cursor.completed_slots, 0);
  // A stale receipt with an older version never rewinds the current head.
  const rewound = applyCommandReceipt(view, { branchId: "exp-1/main", commandId: "old" }, receipt({
    command_id: "old",
    version: 1,
    commit_id: "c-main-1",
  }));
  assert.equal(rewound.accepted, false);
  assert.equal(rewound.reason, "stale_version");
  assert.equal(rewound.view.branches["exp-1/main"].version, 2);
  // Duplicate retry of the committed receipt is accepted without rewinding.
  const replay = applyCommandReceipt(view, { branchId: "exp-1/main", commandId: first.command_id }, receipt({
    command_id: first.command_id,
    version: 2,
    duplicate: true,
  }));
  assert.equal(replay.accepted, true);
  assert.equal(replay.view.branches["exp-1/main"].version, 2);
});

test("axis_progress_is_independent", () => {
  const progress = axisProgress({
    branch_id: "exp-1/main",
    status: { phase: "in_progress", setting_index: 1, setting: "p" },
    settings_progress: [
      { name: "x", total_slots: 3, warmup_slots: 0, acquisition_slots: 3, completed_slots: 3 },
      { name: "p", total_slots: 3, warmup_slots: 0, acquisition_slots: 3, completed_slots: 1 },
    ],
  });
  assert.equal(progress.length, 2);
  assert.equal(progress[0].name, "x");
  assert.equal(progress[0].completed_slots, 3);
  assert.equal(progress[0].last_completed_slot, 2);
  assert.equal(progress[0].status, "completed");
  assert.equal(progress[1].name, "p");
  assert.equal(progress[1].completed_slots, 1);
  assert.equal(progress[1].last_completed_slot, 0);
  assert.equal(progress[1].status, "in_progress");
  assert.equal(progress[1].is_current, true);
  const summary = summarizeBranch({
    branch_id: "exp-1/main",
    branch: "main",
    version: 4,
    commit_id: "c4",
    status: {
      phase: "in_progress",
      setting_index: 1,
      completed_slots: 1,
      last_completed_slot: 0,
      cursor: { setting: "p", setting_index: 1, phase: "in_progress", slot: 2, event_index: 0, slot_open: true, completed_slots: 1 },
    },
    settings_progress: [
      { name: "x", total_slots: 3, warmup_slots: 0, acquisition_slots: 3, completed_slots: 3 },
      { name: "p", total_slots: 3, warmup_slots: 0, acquisition_slots: 3, completed_slots: 1 },
    ],
  });
  assert.equal(summary.setting, "p");
  assert.equal(summary.in_flight, 1);
  assert.equal(summary.next_event, "slot 2 event 0");
  assert.equal(summary.settings[0].completed_slots, 3);
  assert.equal(summary.settings[1].completed_slots, 1);
});

test("pause_is_not_finalize", () => {
  const paused = phaseDisplay("paused");
  assert.equal(paused.paused, true);
  assert.equal(paused.label, "已暂停");
  assert.equal(paused.finalized, false);
  assert.equal(paused.terminal, false);
  assert.equal(paused.canResume, true);
  assert.equal(paused.canStep, false);
  const completed = phaseDisplay("completed");
  assert.equal(completed.finalized, true);
  assert.equal(completed.terminal, true);
  assert.equal(completed.canResume, false);
  const cancelled = phaseDisplay("cancelled", { cancelReason: "cutoff" });
  assert.equal(cancelled.finalized, true);
  assert.equal(cancelled.cancelReason, "cutoff");
  const view = applyExperimentDetail(null, detail());
  const child = summarizeBranch(view.branches["exp-1/child"]);
  assert.equal(child.phase, "paused");
  assert.equal(child.phaseDisplay.finalized, false);
  assert.equal(child.phaseDisplay.canResume, true);
  assert.equal(child.completed_slots, 1);
  assert.equal(commandStatusLabel("needs_verification"), "待核对");
  assert.equal(commandStatusLabel("pause_requested"), "暂停请求中");
  const accepted = applyCommandReceipt(view, { branchId: "exp-1/main", commandId: "run-1" }, receipt({
    command_id: "run-1",
    status: "accepted",
    version: 1,
  }));
  assert.equal(accepted.accepted, true);
  assert.equal(accepted.view.branches["exp-1/main"].version, 1);
  assert.equal(accepted.view.branches["exp-1/main"].status.last_command.label, "请求中");
  const exported = exportSummary({
    schema: "cvsim_export_v1",
    bound_commit_id: "c-9",
    row_count: 2,
    rows: [{}, {}],
    invalid_values: [{ reason: "incomplete" }],
    config_summary: { filters: { setting: "x" } },
  });
  assert.equal(exported.bound, "c-9");
  assert.equal(exported.rows, 2);
  assert.equal(exported.invalid, 1);
  assert.deepEqual(exported.filters, { setting: "x" });
});
