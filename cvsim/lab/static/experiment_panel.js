/* P4 C1 — persistent experiment panel (machines, commands, branches, export).
   DOM wiring only; pure state transitions live in experiment_state.js. */
"use strict";

import {
  applyCommandReceipt,
  applyExperimentDetail,
  axisProgress,
  commandStatusLabel,
  createCommandLedger,
  currentBranch,
  exportSummary,
  phaseDisplay,
  selectBranch,
  summarizeBranch,
} from "./experiment_state.js";

function parseInteger(raw, label, { min = 0 } = {}) {
  const text = String(raw ?? "").trim();
  if (!/^[+-]?\d+$/.test(text)) throw new Error(`${label} 需要整数`);
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value < min) throw new Error(`${label} 不能小于 ${min}`);
  return value;
}

function parseNumber(raw, label) {
  const text = String(raw ?? "").trim();
  if (!text) return null;
  const value = Number(text);
  if (!Number.isFinite(value)) throw new Error(`${label} 需要有限实数`);
  return value;
}

function errorText(result) {
  const detail = result?.body?.detail;
  if (detail && typeof detail === "object") {
    return `${detail.code || "error"}：${detail.message || JSON.stringify(detail)}`;
  }
  if (typeof detail === "string") return detail;
  return `HTTP ${result?.status ?? "?"}`;
}

export function initExperimentPanel({ root, panel, h, getDesign, getSettings }) {
  if (!root || !panel) return null;
  const seq = { fork: 0, notice: "" };
  // Server deduplicates command ids per experiment; a per-page nonce keeps a
  // reloaded browser from replaying an id whose body belonged to an old tab.
  const pageNonce = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
  const ledger = createCommandLedger(`exp-cmd-${pageNonce}`);
  let view = applyExperimentDetail(null, null);
  let machines = [];
  let experiments = [];
  let selectedExperimentId = null;
  let pendingFork = null;
  let lastFailedCommandId = null;
  let pollTimer = null;
  let pollCount = 0;
  let pollToken = 0;
  let pollBusy = false;
  let activeCommandId = null;
  let detailSeq = 0;
  let resultsSeq = 0;

  const el = (id) => root.querySelector(`#${id}`);
  const notice = (text, kind = "") => {
    const node = el("exp-notice");
    if (!node) return;
    node.textContent = text || "";
    node.className = `status exp-notice${kind ? ` status--${kind}` : ""}`;
  };

  async function api(method, path, body) {
    const init = { method, headers: {} };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    try {
      const resp = await fetch(path, init);
      let payload = null;
      try { payload = await resp.json(); } catch { payload = null; }
      return { ok: resp.ok, status: resp.status, body: payload };
    } catch (err) {
      return { ok: false, status: 0, network: true, body: { detail: { code: "network_error", message: String(err?.message || err) } } };
    }
  }

  function buildLayout() {
    root.replaceChildren();
    const control = (id, label, input) => h("label", { class: "field exp-field" },
      h("span", { class: "field__label" }, label), input);

    const machineId = h("input", { id: "machine-id-input", class: "input mono", type: "text", placeholder: "lab-01" });
    const machineSeed = h("input", { id: "machine-seed-input", class: "input mono", type: "text", placeholder: "0", value: "0" });
    const machineIndex = h("input", { id: "machine-index-input", class: "input mono", type: "text", placeholder: "0", value: "0" });
    const machineCreate = h("button", { id: "machine-create-btn", type: "button", class: "btn btn--ghost btn--small" }, "创建机器");
    const machineSelect = h("select", { id: "machine-select", class: "select mono" });
    const machineDetail = h("div", { id: "machine-detail", class: "exp-detail mono small" }, "尚未选择机器");
    root.append(
      h("div", { class: "exp-section" },
        h("h3", { class: "section-title" }, "机器"),
        h("div", { class: "exp-row" },
          control("", "机器 ID", machineId),
          control("", "主种子", machineSeed),
          control("", "机器序号", machineIndex),
          machineCreate,
        ),
        h("div", { class: "exp-row" }, control("", "选择机器", machineSelect)),
        machineDetail,
      ),
    );

    const expId = h("input", { id: "experiment-id-input", class: "input mono", type: "text", placeholder: "留空自动生成" });
    const expCreate = h("button", { id: "experiment-create-btn", type: "button", class: "btn btn--ghost btn--small" }, "创建实验");
    const expSelect = h("select", { id: "experiment-select", class: "select mono" });
    const expRefresh = h("button", { id: "exp-refresh-btn", type: "button", class: "btn btn--ghost btn--small" }, "刷新实验");
    const branchSelect = h("select", { id: "branch-select", class: "select mono" });
    const expDeleteNote = h("span", { class: "hint" }, "临时运行与实验互不删除；释放临时结果不影响实验库。");
    root.append(
      h("div", { class: "exp-section" },
        h("h3", { class: "section-title" }, "实验与分支"),
        h("div", { class: "exp-row" },
          control("", "实验 ID", expId), expCreate, expRefresh, expSelect,
        ),
        h("div", { class: "exp-row" }, control("", "分支", branchSelect), expDeleteNote),
      ),
    );

    const branchName = h("input", { id: "branch-name-input", class: "input mono", type: "text", placeholder: "child" });
    const randomSelect = h("select", { id: "branch-random-select", class: "select mono" },
      h("option", { value: "same" }, "same · 原样随机身份"),
      h("option", { value: "independent" }, "independent · 独立重抽"),
      h("option", { value: "paired" }, "paired · 配对条件分布"),
    );
    const policyTarget = h("input", { id: "branch-policy-target", class: "input mono", type: "text", placeholder: "instance.param" });
    const gainInput = h("input", { id: "branch-gain-input", class: "input mono", type: "text", placeholder: "增益" });
    const offsetInput = h("input", { id: "branch-offset-input", class: "input mono", type: "text", placeholder: "偏置" });
    const forkBtn = h("button", { id: "branch-fork-btn", type: "button", class: "btn btn--ghost btn--small" }, "从当前提交创建分支");
    root.append(
      h("div", { class: "exp-section" },
        h("h3", { class: "section-title" }, "未来控制分支"),
        h("div", { class: "exp-row" },
          control("", "分支名", branchName), control("", "随机策略", randomSelect),
          control("", "控制目标", policyTarget), control("", "增益", gainInput), control("", "偏置", offsetInput),
          forkBtn,
        ),
        h("p", { class: "hint" }, "只影响分支上尚未生成的跨槽控制值；已排队控制与父实验历史保持不变。"),
      ),
    );

    const btn = (id, text, cls = "btn btn--ghost btn--small") => h("button", { id, type: "button", class: cls }, text);
    root.append(
      h("div", { class: "exp-section" },
        h("h3", { class: "section-title" }, "命令"),
        h("div", { class: "exp-row" },
          btn("exp-run-btn", "运行", "btn btn--primary btn--small"),
          btn("exp-pause-btn", "暂停"),
          btn("exp-step-event-btn", "单事件"),
          btn("exp-step-slot-btn", "单槽"),
          btn("exp-checkpoint-btn", "检查点"),
          btn("exp-cancel-btn", "取消"),
          btn("exp-retry-btn", "重试上次命令"),
          btn("exp-export-json-btn", "导出 JSON"),
          btn("exp-export-csv-btn", "导出 CSV"),
        ),
        h("div", { id: "exp-command-status", class: "status mono small" }, "无命令"),
      ),
    );
    root.append(
      h("div", { class: "exp-section exp-grid" },
        h("div", {},
          h("h3", { class: "section-title" }, "分支状态"),
          h("div", { id: "exp-status", class: "exp-detail mono small" }, "尚未选择实验"),
          h("div", { id: "exp-progress", class: "exp-progress" }),
          h("div", { id: "exp-diagnostics", class: "diagnostics small" }),
        ),
        h("div", {},
          h("h3", { class: "section-title" }, "已提交结果"),
          h("div", { id: "exp-results-summary", class: "hint small" }, ""),
          h("div", { id: "exp-results", class: "exp-results" }),
        ),
      ),
    );
    root.append(h("p", { id: "exp-notice", class: "status exp-notice", role: "status", "aria-live": "polite" }));

    machineCreate.addEventListener("click", onMachineCreate);
    expCreate.addEventListener("click", onExperimentCreate);
    expRefresh.addEventListener("click", () => refreshAll(true));
    machineSelect.addEventListener("change", () => renderMachineDetail());
    expSelect.addEventListener("change", () => {
      stopPolling();
      activeCommandId = null;
      lastFailedCommandId = null;
      selectedExperimentId = expSelect.value || null;
      view = applyExperimentDetail(null, null);
      loadSelectedExperiment().catch(() => {});
    });
    branchSelect.addEventListener("change", () => {
      view = selectBranch(view, branchSelect.value);
      renderStatus();
      loadResults().catch(() => {});
    });
    for (const [id, op, extra] of [
      ["exp-run-btn", "run", {}],
      ["exp-pause-btn", "pause", {}],
      ["exp-step-event-btn", "step_event", {}],
      ["exp-step-slot-btn", "step_slot", {}],
      ["exp-checkpoint-btn", "checkpoint", {}],
      ["exp-cancel-btn", "cancel", {}],
    ]) {
      el(id).addEventListener("click", () => submitOp(op, extra));
    }
    el("exp-retry-btn").addEventListener("click", onRetry);
    el("exp-export-json-btn").addEventListener("click", () => downloadExport("json"));
    el("exp-export-csv-btn").addEventListener("click", () => downloadExport("csv"));
    el("branch-fork-btn").addEventListener("click", onFork);
  }

  function currentMachine() {
    return machines.find((item) => `${item.machine_id}@${item.version}` === el("machine-select").value) || null;
  }

  function renderMachineList() {
    const select = el("machine-select");
    const previous = select.value;
    select.replaceChildren(h("option", { value: "" }, "不绑定机器（理想器件）"));
    for (const item of machines) {
      select.append(h("option", { value: `${item.machine_id}@${item.version}` },
        `${item.machine_id}@v${item.version} · ${String(item.identity || "").slice(0, 10)}`));
    }
    if ([...select.options].some((opt) => opt.value === previous)) select.value = previous;
    renderMachineDetail();
  }

  function renderMachineDetail() {
    const node = el("machine-detail");
    if (!node) return;
    const machine = currentMachine();
    if (!machine) {
      node.textContent = "未绑定机器；实验使用设计标称值。";
      return;
    }
    const values = machine.resolved_parameters?.values || {};
    const records = machine.resolved_parameters?.records || {};
    const lines = [
      `机器 ${machine.machine_id}@v${machine.version} 身份 ${String(machine.identity).slice(0, 12)} · 主种子 ${machine.master_seed} · 序号 ${machine.machine_index}`,
      `标定版本 ${machine.calibration_version || "无"} · 随机算法 ${machine.random_algorithm}`,
    ];
    for (const [key, value] of Object.entries(values).slice(0, 12)) {
      const record = records[key] || {};
      const shown = typeof value === "object" && value !== null && "re" in value
        ? `${Number(value.re).toFixed(6)}${value.im >= 0 ? "+" : ""}${Number(value.im).toFixed(6)}i`
        : typeof value === "number" ? Number(value).toFixed(6) : JSON.stringify(value);
      lines.push(`${key} = ${shown} · 来源 ${record.source || "nominal"} · 偏移 ${JSON.stringify(record.offset ?? 0)}`);
    }
    for (const limit of machine.limitations || []) lines.push(`限制：${limit}`);
    node.textContent = lines.join("\n");
  }

  function renderExperimentList() {
    const select = el("experiment-select");
    const previous = selectedExperimentId || select.value;
    select.replaceChildren(h("option", { value: "" }, "选择实验"));
    for (const item of experiments) {
      select.append(h("option", { value: item.experiment_id }, item.experiment_id));
    }
    if (previous && [...select.options].some((opt) => opt.value === previous)) {
      select.value = previous;
      selectedExperimentId = previous;
    }
  }

  function renderBranches() {
    const select = el("branch-select");
    const items = Object.values(view.branches || {});
    select.replaceChildren();
    for (const branch of items) {
      select.append(h("option", { value: branch.branch_id }, `${branch.branch} · v${branch.version ?? 0}`));
    }
    if (view.currentBranchId && [...select.options].some((opt) => opt.value === view.currentBranchId)) {
      select.value = view.currentBranchId;
    }
  }

  function renderStatus() {
    renderBranches();
    const branch = currentBranch(view);
    const statusNode = el("exp-status");
    const progressNode = el("exp-progress");
    const diagNode = el("exp-diagnostics");
    if (!branch) {
      statusNode.textContent = "尚未选择实验";
      progressNode.replaceChildren();
      diagNode.replaceChildren();
      el("exp-results").replaceChildren();
      el("exp-results-summary").textContent = "";
      return;
    }
    const summary = summarizeBranch(branch);
    const display = phaseDisplay(summary.phase, { cancelReason: branch.status?.cancel_reason });
    statusNode.textContent = [
      `实验 ${view.experimentId} · 分支 ${summary.branch} · 版本 v${summary.version ?? 0}`,
      `提交 ${summary.commit_id || "无"}`,
      `阶段 ${display.label}（${summary.phase}）· 已提交 finalized=${display.finalized ? "true" : "false"} · 可恢复=${display.canResume ? "true" : "false"}`,
      `设置 ${summary.setting ?? "-"} · 已完成槽 ${summary.completed_slots} · 最后完成槽 ${summary.last_completed_slot ?? "无"}`,
      `下一事件 ${summary.next_event} · 在途 ${summary.in_flight} · 记录 ${summary.record_count} · 矩 ${summary.moment_count}`,
      `检查点 ${summary.checkpoints.length} 个${summary.checkpoints.length ? "：" + summary.checkpoints.map((c) => c.name || c.command_id).join(", ") : ""}`,
      `阶段显示 ${phaseDisplay(summary.phase).label}`,
    ].join("\n");
    const cmd = branch.status?.last_command;
    el("exp-command-status").textContent = cmd
      ? `最近命令 ${cmd.command_id} · ${cmd.label || commandStatusLabel(cmd.status)}`
      : "无命令";
    el("exp-retry-btn").disabled = !lastFailedCommandId;

    const progress = axisProgress(branch);
    progressNode.replaceChildren();
    for (const item of progress) {
      progressNode.append(h("p", {
        class: "mono small",
        "data-setting": item.name,
        "data-completed": item.completed_slots,
        "data-last": item.last_completed_slot ?? "",
        "data-status": item.status,
      }, `${item.name}: ${item.completed_slots}/${item.total_slots} 槽 · 最后完成槽 ${item.last_completed_slot ?? "无"} · ${item.status}`));
    }
    if (!progress.length) progressNode.append(h("p", { class: "hint small" }, "暂无设置进度"));
    diagNode.replaceChildren();
    for (const diagnostic of summary.diagnostics) {
      diagNode.append(h("p", { class: "notice notice--warn small" }, diagnostic.message || JSON.stringify(diagnostic)));
    }
    const verification = branch.verification;
    if (verification && verification.ok === false) {
      diagNode.append(h("p", { class: "notice notice--warn small" },
        `分支校验失败；最后有效提交 ${verification.last_valid_commit_id || "无"}`));
    }
  }

  async function loadResults() {
    const branch = currentBranch(view);
    if (!branch || !view.experimentId) return;
    const expId = view.experimentId;
    const branchId = branch.branch_id;
    const branchName = branch.branch;
    const token = ++resultsSeq;
    const query = new URLSearchParams({ limit: "20" });
    const result = await api("GET", `/network/experiments/${encodeURIComponent(expId)}/branches/${encodeURIComponent(branchName)}/results?${query}`);
    if (
      token !== resultsSeq
      || view.experimentId !== expId
      || currentBranch(view)?.branch_id !== branchId
    ) return;
    const box = el("exp-results");
    const summaryNode = el("exp-results-summary");
    if (!result.ok) {
      summaryNode.textContent = `结果读取失败：${errorText(result)}`;
      return;
    }
    const payload = result.body;
    const rows = payload.rows || [];
    const invalid = rows.filter((row) => row.valid === false).length;
    summaryNode.textContent = `提交上界 ${payload.bound_commit_id || "无"} · 本页 ${rows.length} 条 · 无效 ${invalid} 条 · 分支 ${payload.branch_id}`;
    box.replaceChildren();
    for (const row of rows.slice(0, 12)) {
      const payloadValue = row.payload || {};
      const label = row.kind === "record"
        ? `${row.channel} slot ${row.slot} = ${JSON.stringify(payloadValue.value)}`
        : `[${row.start_slot}, ${row.end_slot}) ${row.channel} valid=${row.valid}${row.valid ? "" : ` reason=${row.reason || "invalid"}`}`;
      box.append(h("p", {
        class: "mono small",
        "data-kind": row.kind,
        "data-valid": String(row.valid),
        "data-commit": row.commit_id,
      }, label));
    }
    if (!rows.length) box.append(h("p", { class: "hint small" }, "暂无已提交结果"));
  }

  async function loadSelectedExperiment() {
    if (!selectedExperimentId) {
      detailSeq += 1;
      resultsSeq += 1;
      renderStatus();
      return;
    }
    const expId = selectedExperimentId;
    const token = ++detailSeq;
    const result = await api("GET", `/network/experiments/${encodeURIComponent(expId)}`);
    if (token !== detailSeq || selectedExperimentId !== expId) return;
    if (!result.ok) {
      notice(`读取实验失败：${errorText(result)}`, "error");
      return;
    }
    const detail = result.body;
    if (!detail || detail.experiment_id !== expId) return;
    // Keep an existing branch selection in the view; drop branches from other experiments.
    if (view.experimentId !== detail.experiment_id) view = applyExperimentDetail(null, null);
    view = applyExperimentDetail(view, detail);
    if (!view.currentBranchId || !view.branches[view.currentBranchId]) {
      view = selectBranch(view, detail.branches?.[0]?.branch_id || null);
    }
    renderStatus();
    await loadResults();
  }

  async function refreshAll(showNotice = false) {
    const [machinesResp, experimentsResp] = await Promise.all([
      api("GET", "/network/machines"),
      api("GET", "/network/experiments"),
    ]);
    if (machinesResp.ok) machines = machinesResp.body?.machines || [];
    else notice(`读取机器失败：${errorText(machinesResp)}`, "error");
    if (experimentsResp.ok) experiments = experimentsResp.body?.experiments || [];
    else notice(`读取实验失败：${errorText(experimentsResp)}`, "error");
    renderMachineList();
    renderExperimentList();
    if (selectedExperimentId) await loadSelectedExperiment();
    else renderStatus();
    if (showNotice && machinesResp.ok && experimentsResp.ok) {
      notice(`已刷新：${machines.length} 台机器，${experiments.length} 个实验`, "ok");
    }
  }

  async function onMachineCreate() {
    try {
      const machineId = el("machine-id-input").value.trim();
      const masterSeed = parseInteger(el("machine-seed-input").value, "主种子", { min: -(2 ** 31) });
      const machineIndex = parseInteger(el("machine-index-input").value || "0", "机器序号", { min: 0 });
      const spec = machineId ? { machine_id: machineId } : {};
      notice("正在创建机器…");
      const result = await api("POST", "/network/machines", {
        design: getDesign(),
        spec,
        master_seed: masterSeed,
        machine_index: machineIndex,
      });
      if (!result.ok) {
        notice(`创建机器失败：${errorText(result)}`, "error");
        return;
      }
      const machine = result.body;
      await refreshAll(false);
      el("machine-select").value = `${machine.machine_id}@${machine.version}`;
      renderMachineDetail();
      notice(`已创建机器 ${machine.machine_id}@v${machine.version}`, "ok");
    } catch (err) {
      notice(String(err.message || err), "error");
    }
  }

  async function createExperimentWith(extraBody = {}) {
    try {
      const experimentId = el("experiment-id-input").value.trim();
      const body = {
        design: getDesign(),
        settings: getSettings(),
        ...extraBody,
      };
      if (experimentId) body.experiment_id = experimentId;
      const machine = currentMachine();
      if (machine) body.machine = { machine_id: machine.machine_id, version: machine.version };
      notice("正在创建实验…");
      const result = await api("POST", "/network/experiments", body);
      if (!result.ok) {
        notice(`创建实验失败：${errorText(result)}`, "error");
        return result;
      }
      selectedExperimentId = result.body.experiment_id;
      view = applyExperimentDetail(null, null);
      await refreshAll(false);
      await loadSelectedExperiment();
      notice(`已创建实验 ${selectedExperimentId}${extraBody.engineering ? "（工程配置）" : ""}`, "ok");
      return result;
    } catch (err) {
      const message = String(err.message || err);
      notice(message, "error");
      return { ok: false, status: 0, body: { detail: { code: "client_error", message } } };
    }
  }

  async function onExperimentCreate() {
    return createExperimentWith({});
  }

  function stopPolling() {
    pollToken += 1;
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = null;
    pollBusy = false;
    pollCount = 0;
  }

  function startPolling() {
    if (pollTimer || pollBusy) return;
    const token = ++pollToken;
    pollCount = 0;
    const tick = async () => {
      pollTimer = null;
      pollBusy = true;
      try {
        if (token !== pollToken) return;
        pollCount += 1;
        const expId = selectedExperimentId;
        if (!expId || pollCount > 600) {
          if (token === pollToken) stopPolling();
          return;
        }
        const result = await api("GET", `/network/experiments/${encodeURIComponent(expId)}`);
        if (token !== pollToken || selectedExperimentId !== expId) return;
        if (result.ok) {
          view = applyExperimentDetail(view, result.body);
          renderStatus();
        }
        const activeId = activeCommandId;
        let commandActive = false;
        if (activeId) {
          const branch = currentBranch(view);
          const branchName = branch?.branch || "main";
          const cmdResp = await api(
            "GET",
            `/network/experiments/${encodeURIComponent(expId)}/branches/${encodeURIComponent(branchName)}/commands/${encodeURIComponent(activeId)}`,
          );
          if (token !== pollToken || selectedExperimentId !== expId) return;
          if (cmdResp.ok) {
            const status = cmdResp.body?.status;
            commandActive = ["accepted", "running", "pause_requested"].includes(status);
            if (!commandActive) {
              const applied = applyCommandReceipt(view, { branchId: branch?.branch_id, commandId: activeId }, cmdResp.body);
              if (applied.accepted) {
                view = applied.view;
                renderStatus();
              }
              activeCommandId = null;
            }
          } else if (cmdResp.network || cmdResp.status === 0 || cmdResp.status >= 500) {
            // Transient failure: keep the active command and retry instead of
            // stopping while work is still running on the server.
            commandActive = true;
            notice(`轮询暂时失败：${errorText(cmdResp)}；保留命令 ${activeId} 并继续重试`, "warn");
          } else {
            activeCommandId = null;
            commandActive = false;
            notice(`命令状态读取失败：${errorText(cmdResp)}`, "error");
          }
        } else if (result.ok) {
          const branch = currentBranch(view);
          const cmd = branch?.status?.last_command;
          commandActive = Boolean(cmd && ["accepted", "running", "pause_requested"].includes(cmd.status));
        }
        if (!commandActive) {
          if (token !== pollToken) return;
          stopPolling();
          // Re-fetch the detail after the command is terminal instead of
          // re-applying the stale snapshot fetched at tick start.
          await loadSelectedExperiment();
          await loadResults();
          return;
        }
        if (token === pollToken) pollTimer = setTimeout(tick, 180);
      } finally {
        pollBusy = false;
      }
    };
    pollBusy = true;
    tick();
  }

  async function submitOp(op, extra = {}, command = null, commandId = null) {
    const branch = currentBranch(view);
    if (!branch || !view.experimentId) {
      notice("请先选择实验与分支", "warn");
      return null;
    }
    const created = commandId ? null : ledger.create(op, branch, extra);
    const id = commandId || created.command_id;
    const body = command || created || ledger.retry(id);
    if (!body) {
      notice("没有可重试的命令", "warn");
      return null;
    }
    ledger.markSent(id);
    lastFailedCommandId = null;
    renderStatus();
    notice(`发送命令 ${id}（${op}）…`);
    const result = await api(
      "POST",
      `/network/experiments/${encodeURIComponent(view.experimentId)}/branches/${encodeURIComponent(branch.branch)}/commands`,
      body,
    );
    if (!result.ok) {
      if (result.network || result.status === 0) {
        lastFailedCommandId = id;
        notice(`网络错误：${errorText(result)}；重试将复用命令 ID ${id}`, "error");
      } else {
        ledger.resolve(id, { status: "failed", command_id: id });
        notice(`命令失败：${errorText(result)}`, "error");
      }
      renderStatus();
      return null;
    }
    const receipt = result.body;
    ledger.resolve(id, receipt);
    const applied = applyCommandReceipt(view, { branchId: branch.branch_id, commandId: id }, receipt);
    if (!applied.accepted) {
      notice(`忽略过期回执：${applied.reason}`, "warn");
      return receipt;
    }
    view = applied.view;
    renderStatus();
    notice(`命令 ${id} → ${commandStatusLabel(receipt.status)}（v${receipt.version ?? "-"}）`, "ok");
    if (["accepted", "running", "pause_requested"].includes(receipt.status)) {
      activeCommandId = id;
      startPolling();
    } else {
      activeCommandId = null;
      await Promise.all([loadSelectedExperiment(), loadResults()]);
    }
    return receipt;
  }

  function onRetry() {
    if (!lastFailedCommandId) return;
    const branch = currentBranch(view);
    if (!branch) return;
    const body = ledger.retry(lastFailedCommandId);
    if (!body) {
      lastFailedCommandId = null;
      renderStatus();
      return;
    }
    submitOp(body.op, {}, body, lastFailedCommandId);
  }

  async function onFork() {
    const branch = currentBranch(view);
    const expId = view.experimentId;
    if (!expId || !branch) {
      notice("请先选择实验与分支", "warn");
      return;
    }
    try {
      const branchName = el("branch-name-input").value.trim();
      const randomPolicy = el("branch-random-select").value;
      const target = el("branch-policy-target").value.trim();
      const gain = parseNumber(el("branch-gain-input").value, "增益");
      const offset = parseNumber(el("branch-offset-input").value, "偏置");
      const payload = {
        parent_branch: branch.branch,
        random_policy: randomPolicy,
      };
      if (branchName) payload.branch_name = branchName;
      if (target) {
        const control = {};
        if (gain !== null) control.gain = gain;
        if (offset !== null) control.offset = offset;
        payload.policy_patch = { controls: { [target]: control } };
      }
      // Reuse the same command id while the previous identical fork request failed.
      if (pendingFork && JSON.stringify(pendingFork.payload) === JSON.stringify(payload)) {
        pendingFork.payload = payload;
        payload.command_id = pendingFork.commandId;
      } else {
        seq.fork += 1;
        pendingFork = { commandId: `ui-fork-${pageNonce}-${seq.fork}`, payload: { ...payload } };
        payload.command_id = pendingFork.commandId;
      }
      notice(`创建分支 ${payload.command_id}…`);
      const result = await api(
        "POST",
        `/network/experiments/${encodeURIComponent(expId)}/branches`,
        payload,
      );
      if (!result.ok) {
        notice(`创建分支失败：${errorText(result)}`, "error");
        return;
      }
      const head = result.body;
      pendingFork = null;
      if (selectedExperimentId !== expId) return;
      const detail = await api("GET", `/network/experiments/${encodeURIComponent(expId)}`);
      if (selectedExperimentId !== expId) return;
      if (detail.ok) {
        view = applyExperimentDetail(view, detail.body);
        view = selectBranch(view, head.branch_id);
      }
      renderStatus();
      await loadResults();
      notice(`已创建分支 ${head.branch}（${head.branch_id}）随机策略 ${head.random_policy}`, "ok");
    } catch (err) {
      notice(String(err.message || err), "error");
    }
  }

  async function downloadExport(format) {
    const branch = currentBranch(view);
    if (!view.experimentId || !branch) {
      notice("请先选择实验与分支", "warn");
      return;
    }
    const url = `/network/experiments/${encodeURIComponent(view.experimentId)}/branches/${encodeURIComponent(branch.branch)}/export?format=${format}`;
    try {
      const resp = await fetch(url);
      if (!resp.ok) {
        let body = null;
        try { body = await resp.json(); } catch { body = null; }
        notice(`导出失败：${errorText({ status: resp.status, body })}`, "error");
        return;
      }
      if (format === "json") {
        const payload = await resp.json();
        const summary = exportSummary(payload);
        const text = JSON.stringify(payload, null, 2);
        downloadBlob(text, `${view.experimentId}-${branch.branch}-export.json`, "application/json");
        notice(`已导出 JSON：上界 ${summary.bound}，${summary.rows} 条，无效 ${summary.invalid} 条，校验模式 ${summary.schema}`, "ok");
      } else {
        const text = await resp.text();
        downloadBlob(text, `${view.experimentId}-${branch.branch}-export.csv`, "text/csv");
        notice(`已导出 CSV：分支 ${branch.branch}`, "ok");
      }
    } catch (err) {
      notice(`导出失败：${String(err.message || err)}`, "error");
    }
  }

  function downloadBlob(text, filename, type) {
    const blob = new Blob([text], { type });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 500);
  }

  buildLayout();
  renderStatus();
  return {
    refresh: refreshAll,
    getView: () => view,
    getLedger: () => ledger,
    pollOnce: loadSelectedExperiment,
    _api: api,
    createExperimentWith,
    runCommand: submitOp,
    selectExperiment: async (experimentId) => {
      stopPolling();
      activeCommandId = null;
      lastFailedCommandId = null;
      selectedExperimentId = experimentId;
      renderExperimentList();
      view = applyExperimentDetail(null, null);
      await loadSelectedExperiment();
    },
    selectBranch: (branchId) => {
      view = selectBranch(view, branchId);
      renderStatus();
      return loadResults();
    },
    exportCurrent: downloadExport,
  };
}
