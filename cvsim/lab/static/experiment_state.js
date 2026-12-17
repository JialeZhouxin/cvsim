/* P4 C1 — pure experiment view state, command ledger and progress helpers.
   No DOM, no fetch; experiments panel and Node leaf tests share this module. */
"use strict";

export const COMMAND_STATUS_LABELS = Object.freeze({
  accepted: "请求中",
  running: "推进中",
  pause_requested: "暂停请求中",
  committed: "已提交",
  paused: "已暂停",
  needs_verification: "待核对",
  completed: "已完成",
  cancelled: "已取消",
  failed: "失败",
  stopped: "已停止",
});

export const PHASE_LABELS = Object.freeze({
  not_started: "未开始",
  warmup: "预热",
  acquisition: "采集",
  running: "推进中",
  paused: "已暂停",
  settled: "已结算",
  completed: "已完成",
  cancelled: "已取消",
  cutoff: "已截断",
  unavailable: "不可读",
});

export function commandStatusLabel(status) {
  return COMMAND_STATUS_LABELS[status] || String(status || "未知");
}

export function phaseLabel(phase) {
  return PHASE_LABELS[phase] || String(phase || "未知");
}

/** Pure display state for a branch phase. Pause never implies finalization. */
export function phaseDisplay(phase, { cancelReason = null } = {}) {
  const label = phaseLabel(phase);
  const paused = phase === "paused";
  const terminal = phase === "completed" || phase === "cancelled" || phase === "cutoff";
  const finalized = phase === "completed" || phase === "settled" || phase === "cancelled" || phase === "cutoff";
  const active = ["running", "warmup", "acquisition", "not_started"].includes(phase);
  return {
    phase: phase || "unknown",
    label,
    running: active,
    paused,
    finalized,
    terminal,
    canResume: paused,
    canStep: !terminal && !paused,
    canPause: !terminal && !paused,
    canCancel: !terminal,
    cancelReason: cancelReason || null,
  };
}

export function emptyExperimentView() {
  return {
    experimentId: null,
    currentBranchId: null,
    branches: {},
    commands: {},
    notice: null,
  };
}

function cloneBranch(branch) {
  return {
    ...branch,
    status: { ...(branch.status || {}) },
    cursor: { ...(branch.cursor || branch.status?.cursor || {}) },
    settings_progress: Array.isArray(branch.settings_progress)
      ? branch.settings_progress.map((item) => ({ ...item }))
      : [],
    checkpoints: Array.isArray(branch.checkpoints) ? branch.checkpoints.map((item) => ({ ...item })) : [],
  };
}

function normalizeBranch(branch) {
  const out = cloneBranch(branch);
  out.branch_id = out.branch_id || out.branch;
  out.status = out.status || {};
  out.cursor = out.cursor || out.status.cursor || {};
  return out;
}

/** Build view state from GET /network/experiments/{id}. Keeps branch selection. */
export function applyExperimentDetail(view, detail) {
  const base = view ? { ...view, branches: { ...(view.branches || {}) }, commands: { ...(view.commands || {}) } } : emptyExperimentView();
  if (!detail) return base;
  base.experimentId = detail.experiment_id;
  for (const raw of detail.branches || []) {
    const branch = normalizeBranch(raw);
    base.branches[branch.branch_id] = branch;
  }
  if (!base.currentBranchId || !base.branches[base.currentBranchId]) {
    const main = Object.values(base.branches).find((item) => item.branch === "main");
    base.currentBranchId = main ? main.branch_id : Object.keys(base.branches)[0] || null;
  }
  return base;
}

export function selectBranch(view, branchId) {
  if (!view || !view.branches || !view.branches[branchId]) return view;
  return { ...view, currentBranchId: branchId };
}

export function currentBranch(view) {
  if (!view || !view.currentBranchId) return null;
  return view.branches?.[view.currentBranchId] || null;
}

export function normalizeCursor(cursor) {
  const c = cursor || {};
  return {
    setting: c.setting ?? "",
    setting_index: c.setting_index ?? 0,
    phase: c.phase ?? "not_started",
    slot: c.slot ?? 0,
    event_index: c.event_index ?? 0,
    slot_open: Boolean(c.slot_open),
    completed_slots: c.completed_slots ?? 0,
  };
}

/** Build a branch command bound to the branch's committed head and cursor. */
export function buildBranchCommand({ op, branch, commandId, extra = {} }) {
  const b = normalizeBranch(branch || {});
  return {
    command_id: commandId,
    op,
    expected_commit_id: b.commit_id ?? null,
    expected_version: b.version ?? 0,
    expected_cursor: normalizeCursor(b.cursor || b.status?.cursor),
    ...extra,
  };
}

/** Command ledger: retries reuse the same command id and semantic body. */
export function createCommandLedger(prefix = "cmd") {
  let seq = 0;
  const pending = new Map();
  const history = [];
  return {
    create(op, branch, extra = {}) {
      seq += 1;
      const commandId = `${prefix}-${seq}`;
      const body = buildBranchCommand({ op, branch, commandId, extra });
      pending.set(commandId, { body, sent: false, status: "pending" });
      history.push(commandId);
      return { ...body, expected_cursor: { ...body.expected_cursor } };
    },
    retry(commandId) {
      const entry = pending.get(commandId);
      if (!entry) return null;
      return { ...entry.body, expected_cursor: { ...entry.body.expected_cursor } };
    },
    markSent(commandId) {
      const entry = pending.get(commandId);
      if (entry) entry.sent = true;
      return entry ? { ...entry.body } : null;
    },
    resolve(commandId, receipt) {
      const entry = pending.get(commandId);
      if (!entry) return null;
      entry.status = receipt?.status || "unknown";
      entry.receipt = receipt ? { ...receipt } : null;
      if (receipt && ["committed", "paused", "cancelled", "completed", "failed", "needs_verification"].includes(receipt.status)) {
        pending.delete(commandId);
      }
      return entry.receipt;
    },
    pending: () => pending.size,
    commandIds: () => history.slice(),
  };
}

/**
 * Apply one command receipt to the view. Responses from another branch or an
 * older version must never replace the currently selected branch state.
 */
export function applyCommandReceipt(view, request, receipt) {
  const base = view || emptyExperimentView();
  if (!receipt) return { accepted: false, reason: "missing_receipt", view: base };
  if (!request || !request.commandId) {
    return { accepted: false, reason: "missing_request", view: base };
  }
  if (receipt.command_id !== request.commandId) {
    return { accepted: false, reason: "stale_command", view: base };
  }
  if (base.experimentId && receipt.experiment_id && receipt.experiment_id !== base.experimentId) {
    return { accepted: false, reason: "stale_experiment", view: base };
  }
  const requestBranch = request.branchId || receipt.branch_id;
  if (!requestBranch || requestBranch !== base.currentBranchId) {
    return { accepted: false, reason: "late_response_other_branch", view: base };
  }
  if (receipt.branch_id && receipt.branch_id !== requestBranch) {
    return { accepted: false, reason: "stale_branch", view: base };
  }
  const current = base.branches[requestBranch];
  if (!current) return { accepted: false, reason: "unknown_branch", view: base };
  const status = receipt.status || "unknown";
  const provisional = ["accepted", "running", "pause_requested"].includes(status);
  const next = cloneBranch(current);
  next.commands = { ...(next.commands || {}), [receipt.command_id]: { ...receipt } };
  if (!provisional) {
    const incomingVersion = typeof receipt.version === "number" ? receipt.version : null;
    const currentVersion = typeof next.version === "number" ? next.version : 0;
    if (incomingVersion !== null && incomingVersion < currentVersion) {
      return { accepted: false, reason: "stale_version", view: base };
    }
    if (incomingVersion !== null) next.version = incomingVersion;
    if (receipt.commit_id) next.commit_id = receipt.commit_id;
    if (receipt.cursor) {
      next.cursor = normalizeCursor(receipt.cursor);
      next.status = { ...next.status, phase: next.cursor.phase, cursor: { ...next.cursor } };
    }
  }
  next.status = {
    ...next.status,
    last_command: { command_id: receipt.command_id, status, label: commandStatusLabel(status) },
  };
  const branches = { ...base.branches, [requestBranch]: next };
  return {
    accepted: true,
    reason: null,
    view: { ...base, branches, commands: { ...(base.commands || {}), [receipt.command_id]: { ...receipt } } },
  };
}

/** Per-setting progress: completing one axis never advances another. */
export function axisProgress(branchOrDetail) {
  const branch = branchOrDetail?.branch_id || branchOrDetail?.settings_progress
    ? branchOrDetail
    : branchOrDetail?.branches || {};
  const settings = Array.isArray(branch.settings_progress) ? branch.settings_progress : [];
  const status = branch.status || branch;
  const currentIndex = status.setting_index ?? -1;
  const currentPhase = status.phase ?? status.cursor?.phase ?? "not_started";
  return settings.map((item, index) => {
    const total = Number(item.total_slots ?? 0);
    const rawDone = Number(item.completed_slots ?? 0);
    const done = Math.max(0, Math.min(total, Number.isFinite(rawDone) ? rawDone : 0));
    const current = index === currentIndex;
    let state = item.status;
    if (!state) {
      if (currentPhase === "completed") state = "completed";
      else if (done >= total && total > 0) state = "completed";
      else if (current && currentPhase === "paused") state = "paused";
      else if (current) state = "in_progress";
      else state = "pending";
    }
    return {
      ...item,
      name: item.name,
      completed_slots: done,
      last_completed_slot: done > 0 ? done - 1 : null,
      is_current: current,
      status: state,
      is_axis_complete: total > 0 && done >= total,
    };
  });
}

export function summarizeBranch(branch) {
  const status = branch?.status || {};
  const cursor = branch?.cursor || status.cursor || {};
  const settings = axisProgress(branch || {});
  const current = settings.find((item) => item.is_current) || settings[0] || null;
  const phase = status.phase || cursor.phase || "not_started";
  return {
    branch: branch?.branch,
    branch_id: branch?.branch_id,
    version: branch?.version ?? status.version ?? null,
    commit_id: branch?.commit_id ?? status.commit_id ?? null,
    phase,
    phaseDisplay: phaseDisplay(phase, { cancelReason: status.cancel_reason }),
    setting: cursor.setting ?? status.setting ?? null,
    completed_slots: status.completed_slots ?? cursor.completed_slots ?? 0,
    last_completed_slot: status.last_completed_slot ?? ((cursor.completed_slots ?? 0) > 0 ? (cursor.completed_slots ?? 0) - 1 : null),
    in_flight: cursor.slot_open ? 1 : 0,
    next_event: cursor.slot_open ? `slot ${cursor.slot} event ${cursor.event_index}` : `slot ${cursor.slot}`,
    settings,
    current_setting: current ? { ...current } : null,
    checkpoints: Array.isArray(branch?.checkpoints) ? branch.checkpoints : [],
    record_count: status.record_count ?? 0,
    moment_count: status.moment_count ?? 0,
    diagnostics: Array.isArray(branch?.diagnostics) ? branch.diagnostics : [],
  };
}

export function commandNeedsNewId(resultKind) {
  return resultKind !== "network";
}

export function exportSummary(exportPayload) {
  if (!exportPayload) return { bound: null, rows: 0, invalid: 0, schema: null };
  return {
    bound: exportPayload.bound_commit_id || null,
    rows: Number(exportPayload.row_count ?? (exportPayload.rows || []).length),
    invalid: Array.isArray(exportPayload.invalid_values) ? exportPayload.invalid_values.length : 0,
    schema: exportPayload.schema || null,
    filters: exportPayload.config_summary?.filters || null,
  };
}
