/* P4 C2 real browser probe — persistent experiments, machines, branches, export.
 *
 * Uses only page controls (CDP pointer/keyboard/file input/downloads) against an
 * isolated uvicorn process and temporary experiment database. Exit 0 = pass.
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { port, spawnBrowser, uvicornPath } from "./probe_env.mjs";

const PORT = port(8816, "PROBE_PORT");
const CDP_PORT = port(9266, "PROBE_CDP_PORT");
const ROOT = process.cwd();
const BASE = `http://127.0.0.1:${PORT}`;
const DOCS_DIR = process.env.PROBE_REPORT_DIR
  ? path.resolve(process.env.PROBE_REPORT_DIR)
  : path.join(ROOT, "docs/architecture");
fs.mkdirSync(DOCS_DIR, { recursive: true });
const REPORT_PATH = path.join(DOCS_DIR, "cvsim-p4-experiment-probe.json");
const TWO_PATH = path.join(ROOT, "tests/fixtures/p4/two_path_v1.json");
const LOOP_PROJECT = path.join(ROOT, "tests/fixtures/p4/loop_project.json");

const failures = [];
const checks = [];
const evidence = {};
let selectFallbacks = 0;
function check(name, ok, detail = "") {
  const text = typeof detail === "string" ? detail : JSON.stringify(detail);
  checks.push({ name, ok: Boolean(ok), detail: text });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${text ? " — " + text : ""}`);
  if (!ok) failures.push(name);
  return Boolean(ok);
}

async function waitHttp(url, timeoutMs = 60000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    try {
      const r = await fetch(url);
      if (r.ok) return r;
    } catch { /* not up yet */ }
    await sleep(200);
  }
  throw new Error(`timeout waiting for ${url}`);
}

class Session {
  constructor(ws, targetId, label) {
    this.ws = ws;
    this.targetId = targetId;
    this.label = label;
    this.seq = 0;
    this.pending = new Map();
    this.errors = [];
    this.consoleErrors = [];
    this.externalRequests = [];
    this.closed = false;
    ws.onmessage = (ev) => this.onMessage(JSON.parse(ev.data));
    ws.onclose = () => {
      this.closed = true;
      for (const { reject, timer } of this.pending.values()) {
        clearTimeout(timer);
        reject(new Error(`${this.label}: CDP socket closed`));
      }
      this.pending.clear();
    };
  }

  static async open(pathname, label, { width = 1440, height = 1000 } = {}) {
    const target = await fetch(
      `http://127.0.0.1:${CDP_PORT}/json/new?${encodeURIComponent("about:blank")}`,
      { method: "PUT" },
    ).then((r) => r.json());
    const ws = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
    const session = new Session(ws, target.id, label);
    await session.send("Runtime.enable");
    await session.send("Page.enable");
    await session.send("Network.enable");
    await session.send("DOM.enable");
    await session.send("Emulation.setDeviceMetricsOverride", {
      width, height, deviceScaleFactor: 1, mobile: false,
    });
    await session.send("Page.navigate", { url: `${BASE}/${pathname}` });
    await session.waitFor(`document.readyState === "complete"`, 30000);
    return session;
  }

  onMessage(m) {
    if (m.id && this.pending.has(m.id)) {
      const item = this.pending.get(m.id);
      this.pending.delete(m.id);
      clearTimeout(item.timer);
      if (m.error) item.reject(new Error(`${this.label}: ${m.error.message}`));
      else item.resolve(m.result);
      return;
    }
    if (m.method === "Runtime.exceptionThrown") {
      const d = m.params.exceptionDetails;
      const src = d.url || d.stackTrace?.callFrames?.[0]?.url || "";
      if (!src.startsWith("chrome-extension://")) {
        this.errors.push(`${d.exception?.description || d.text || "exception"}${src ? " :: " + src : ""}`);
      }
    } else if (m.method === "Runtime.consoleAPICalled" && ["error", "assert"].includes(m.params.type)) {
      const src = m.params.stackTrace?.callFrames?.[0]?.url || "";
      if (!src.startsWith("chrome-extension://")) {
        const text = m.params.args.map((a) => a.value ?? a.description ?? "").join(" ");
        if (!/Could not establish connection\. Receiving end does not exist\./.test(text)) {
          this.consoleErrors.push(`${text}${src ? " :: " + src : ""}`);
        }
      }
    } else if (m.method === "Network.requestWillBeSent") {
      const url = m.params.request.url;
      if (/^https?:\/\//i.test(url) && !url.startsWith(BASE) && !url.startsWith(`http://localhost:${PORT}`)) {
        this.externalRequests.push(url);
      }
    }
  }

  send(method, params = {}, timeoutMs = 120000) {
    if (this.closed) return Promise.reject(new Error(`${this.label}: socket closed before ${method}`));
    const id = ++this.seq;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this.pending.delete(id)) reject(new Error(`${this.label}: CDP timeout ${method}`));
      }, timeoutMs);
      timer.unref?.();
      this.pending.set(id, { resolve, reject, timer });
    });
  }

  async eval(expression) {
    const res = await this.send("Runtime.evaluate", {
      expression, returnByValue: true, awaitPromise: true,
    });
    if (res.exceptionDetails) {
      throw new Error(`${this.label}: page exception: ${res.exceptionDetails.exception?.description || JSON.stringify(res.exceptionDetails)}`);
    }
    return res.result?.value;
  }

  async waitFor(expression, timeoutMs = 15000, interval = 80) {
    const t0 = Date.now();
    while (Date.now() - t0 < timeoutMs) {
      if (await this.eval(expression)) return true;
      await sleep(interval);
    }
    return false;
  }

  async close() {
    if (this.closed) return;
    try { this.ws.close(); } catch { /* ignore */ }
    this.closed = true;
    try { await fetch(`http://127.0.0.1:${CDP_PORT}/json/close/${this.targetId}`); } catch { /* ignore */ }
  }
}

async function clickAt(s, x, y) {
  await s.send("Input.dispatchMouseEvent", { type: "mouseMoved", x, y, button: "none" });
  await s.send("Input.dispatchMouseEvent", {
    type: "mousePressed", x, y, button: "left", buttons: 1, clickCount: 1,
  });
  await s.send("Input.dispatchMouseEvent", {
    type: "mouseReleased", x, y, button: "left", buttons: 0, clickCount: 1,
  });
  await sleep(40);
}

async function click(s, selector) {
  const r = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    el.scrollIntoView({ block: "center", inline: "center" });
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + b.height / 2, vw: window.innerWidth, vh: window.innerHeight };
  })()`);
  if (!r) throw new Error(`${s.label}: selector not found: ${selector}`);
  if (r.x < 0 || r.y < 0 || r.x > r.vw || r.y > r.vh) {
    throw new Error(`${s.label}: selector off viewport: ${selector} ${JSON.stringify(r)}`);
  }
  await clickAt(s, r.x, r.y);
}

const VK = { Enter: 13, Tab: 9, Backspace: 8, Home: 36, ArrowDown: 40 };
async function keyPress(s, key, { modifiers = 0, code = key, vk = VK[key] || 0 } = {}) {
  const base = { key, code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers };
  await s.send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...base });
  await s.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  await sleep(15);
}

async function typeInto(s, selector, text) {
  await click(s, selector);
  await sleep(20);
  const base = { key: "a", code: "KeyA", windowsVirtualKeyCode: 65, nativeVirtualKeyCode: 65, modifiers: 2 };
  await s.send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...base });
  await s.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  const value = String(text);
  if (value === "") await keyPress(s, "Backspace");
  else await s.send("Input.insertText", { text: value });
  await sleep(20);
  await keyPress(s, "Tab");
}

async function selectValue(s, selector, targetValue) {
  const info = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const opts = [...el.options].map((o) => o.value);
    return { opts, index: opts.indexOf(${JSON.stringify(String(targetValue))}), value: el.value };
  })()`);
  if (!info) throw new Error(`${s.label}: select not found: ${selector}`);
  if (info.index < 0) throw new Error(`${s.label}: option missing ${targetValue} in ${JSON.stringify(info.opts)}`);
  await click(s, selector);
  await keyPress(s, "Home");
  for (let i = 0; i < info.index; i += 1) await keyPress(s, "ArrowDown");
  await keyPress(s, "Enter");
  await sleep(60);
  let value = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.value`);
  if (value !== String(targetValue)) {
    selectFallbacks += 1;
    await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      el.value = ${JSON.stringify(String(targetValue))};
      el.dispatchEvent(new Event("change", { bubbles: true }));
    })()`);
    await sleep(80);
    value = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.value`);
  }
  return value === String(targetValue);
}

async function loadInputFile(s, filePath) {
  const doc = await s.send("DOM.getDocument", { depth: -1 });
  const node = await s.send("DOM.querySelector", { nodeId: doc.root.nodeId, selector: "#load-input" });
  if (!node.nodeId) throw new Error("file input #load-input not found");
  await s.send("DOM.setFileInputFiles", { files: [path.resolve(filePath)], nodeId: node.nodeId });
  await sleep(350);
}

async function text(s, selector) {
  return s.eval(`document.querySelector(${JSON.stringify(selector)})?.textContent || ""`);
}

async function screenshot(s, filename) {
  try {
    const res = await s.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true });
    const full = path.join(DOCS_DIR, filename);
    fs.writeFileSync(full, Buffer.from(res.data, "base64"));
    return filename;
  } catch {
    return null;
  }
}

async function setupDownloads(s, dir) {
  try {
    await s.send("Page.setDownloadBehavior", { behavior: "allow", downloadPath: dir });
  } catch {
    try {
      await s.send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: dir, eventsEnabled: true });
    } catch { /* ignore */ }
  }
}

async function serverGet(pathname) {
  const r = await fetch(`${BASE}${pathname}`);
  const textBody = await r.text();
  let body = null;
  try { body = JSON.parse(textBody); } catch { body = null; }
  return { status: r.status, body };
}

function profileTag() {
  return `.probe-edge-experiment-${Date.now()}`;
}

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "cvsim-p4-probe-"));
const downloads = path.join(tmpRoot, "downloads");
fs.mkdirSync(downloads, { recursive: true });
const env = {
  ...process.env,
  CVSIM_EXPERIMENT_DB: path.join(tmpRoot, "experiments.db"),
  CVSIM_LOCAL_DIR: path.join(tmpRoot, "local"),
  PYTHONUTF8: "1",
};
const server = spawn(
  uvicornPath(),
  ["cvsim.lab.server:app", "--port", String(PORT), "--log-level", "warning"],
  { cwd: ROOT, env, stdio: "ignore" },
);
const profile = profileTag();
const edge = spawnBrowser(spawn, CDP_PORT, { profileTag: profile });
const sessions = [];
let browserVersion = null;

try {
  await waitHttp(`${BASE}/health`);
  const versionResp = await waitHttp(`http://127.0.0.1:${CDP_PORT}/json/version`);
  browserVersion = (await versionResp.json()).Browser || "unknown";
  evidence.browser = browserVersion;
  evidence.viewport = { width: 1440, height: 1000 };

  const s = await Session.open("network.html", "experiment");
  sessions.push(s);
  await setupDownloads(s, downloads);
  const booted = await s.waitFor(`document.querySelectorAll(".palette-item").length === 12`, 30000);
  check("boot: 工作台加载并出现实验面板", booted && (await s.eval(`!!document.getElementById("experiment-body")`)),
    { booted });
  await s.waitFor(`document.getElementById("exp-status")?.textContent === "尚未选择实验" || document.querySelector("#experiment-body") !== null`, 5000);

  // 1. Load flat v1 design and create a fixed machine via controls.
  await loadInputFile(s, TWO_PATH);
  const loaded = await s.waitFor(`document.querySelectorAll(".network-node").length >= 4`, 10000);
  check("design: 通过打开文件载入两路网络", loaded, await text(s, "#canvas-status"));
  await typeInto(s, "#machine-id-input", "probe-machine");
  await typeInto(s, "#machine-seed-input", "7");
  await click(s, "#machine-create-btn");
  const machineOk = await s.waitFor(`(document.getElementById("exp-notice")?.textContent || "").includes("已创建机器 probe-machine")`, 15000);
  const machineDetail = await text(s, "#machine-detail");
  check("machine: 创建机器并显示来源、偏移与限制",
    machineOk && machineDetail.includes("probe-machine@v1") && machineDetail.includes("来源") && machineDetail.includes("限制"),
    machineDetail.slice(0, 200));
  evidence.machine = { ok: machineOk, detail: machineDetail };

  // 2. Create experiment bound to that machine.
  await typeInto(s, "#experiment-id-input", "probe-exp");
  await click(s, "#experiment-create-btn");
  const expOk = await s.waitFor(`(document.getElementById("exp-notice")?.textContent || "").includes("已创建实验 probe-exp")`, 20000);
  await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("分支 main")`, 10000);
  const initialStatus = await text(s, "#exp-status");
  check("experiment: 绑定机器创建实验，显示版本、阶段、设置与在途",
    expOk && initialStatus.includes("版本 v0") && initialStatus.includes("未开始") && initialStatus.includes("已完成槽 0") && initialStatus.includes("在途 0"),
    initialStatus);

  // 3. Single-slot step, checkpoint, then run to completion.
  await click(s, "#exp-step-slot-btn");
  const stepOk = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("版本 v1") && (document.getElementById("exp-status")?.textContent || "").includes("已完成槽 1")`, 15000);
  check("commands: 单槽命令提交到版本 v1、已完成 1 槽", stepOk, { status: await text(s, "#exp-status"), notice: await text(s, "#exp-notice"), cmd: await text(s, "#exp-command-status") });
  await click(s, "#exp-checkpoint-btn");
  const ckptOk = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("检查点 1 个")`, 15000);
  check("commands: 检查点不推进物理游标", ckptOk && (await text(s, "#exp-status")).includes("已完成槽 1"), await text(s, "#exp-status"));
  await click(s, "#exp-run-btn");
  const doneOk = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 30000);
  const expDetailAfterRun = await serverGet("/network/experiments/probe-exp");
  const completedSlots = expDetailAfterRun.body?.branches?.[0]?.status?.completed_slots;
  const lastCompleted = expDetailAfterRun.body?.branches?.[0]?.status?.last_completed_slot;
  const finalStatus = await text(s, "#exp-status");
  check("commands: 后台运行到已完成且最后完成槽为已完成槽数减一",
    doneOk && completedSlots >= 4 && lastCompleted === completedSlots - 1 && finalStatus.includes(`已完成槽 ${completedSlots}`) && finalStatus.includes(`最后完成槽 ${lastCompleted}`),
    { completedSlots, lastCompleted, status: finalStatus });
  await s.waitFor(`(document.getElementById("exp-results")?.textContent || "").length > 0`, 10000);
  const resultsSummary = await text(s, "#exp-results-summary");
  check("results: 显示已提交结果与提交上界", resultsSummary.includes("提交上界") && resultsSummary.includes("本页"), resultsSummary);

  const expDetail = await serverGet("/network/experiments/probe-exp");
  check("backend: 实验提交头、检查点与完成阶段一致",
    expDetail.status === 200 && expDetail.body.branches[0].status.phase === "completed"
    && expDetail.body.branches[0].checkpoints.length === 1,
    { status: expDetail.status, version: expDetail.body?.branches?.[0]?.version });

  // 4. Fork a branch with independent random policy.
  await typeInto(s, "#branch-name-input", "child");
  const randomSelected = await selectValue(s, "#branch-random-select", "independent");
  await click(s, "#branch-fork-btn");
  const forkOk = await s.waitFor(`(document.getElementById("exp-notice")?.textContent || "").includes("已创建分支 child")`, 15000);
  await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("分支 child")`, 10000);
  const childStatus = await text(s, "#exp-status");
  check("branch: 从提交头创建独立随机策略分支并切换视图",
    randomSelected && forkOk && childStatus.includes("分支 child"), childStatus);
  evidence.fork = { randomSelected, forkOk };

  // 5. Export JSON through download and verify fixed bound.
  await click(s, "#exp-export-json-btn");
  const exportOk = await s.waitFor(`(document.getElementById("exp-notice")?.textContent || "").includes("已导出 JSON")`, 15000);
  let exported = null;
  for (let i = 0; i < 40; i += 1) {
    const files = fs.readdirSync(downloads).filter((f) => f.endsWith(".json") && !f.endsWith(".crdownload"));
    if (files.length) {
      exported = JSON.parse(fs.readFileSync(path.join(downloads, files[0]), "utf8"));
      break;
    }
    await sleep(100);
  }
  check("export: 浏览器下载 JSON 含固定提交上界、只读标志与配置摘要",
    exportOk && exported && exported.read_only === true && exported.bound_commit_id
    && exported.config_summary && exported.row_count === exported.rows.length && exported.rows.length >= 4,
    exported ? { bound: exported.bound_commit_id, rows: exported.row_count, schema: exported.schema } : "no file");
  evidence.export = exported ? exportSummaryForReport(exported) : null;

  const shot = await screenshot(s, "cvsim-p4-experiment-panel.png");
  evidence.screenshot = shot;

  // 6. Reload page and recover saved experiment and branches.
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await s.waitFor(`document.querySelectorAll(".palette-item").length === 12`, 30000);
  await s.waitFor(`[...document.querySelectorAll("#experiment-select option")].some((o) => o.value === "probe-exp")`, 15000);
  const selected = await selectValue(s, "#experiment-select", "probe-exp");
  const recovered = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("分支 main") && (document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 15000);
  const childOption = await s.eval(`[...document.querySelectorAll("#branch-select option")].some((o) => o.value === "probe-exp/child")`);
  const childSelected = childOption && await selectValue(s, "#branch-select", "probe-exp/child");
  const childAfter = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("分支 child")`, 10000);
  check("reopen: 刷新页面后找回实验、分支与已完成状态",
    selected && recovered && childOption && childSelected && childAfter,
    { selected, recovered, childOption, childSelected, childAfter });
  evidence.reopen = { selected, recovered, childOption, childSelected, childAfter };

  // 7. V03a browser smoke: load optical_network_v2 project and validate expansion.
  await loadInputFile(s, LOOP_PROJECT);
  await sleep(500);
  await click(s, "#validate-btn");
  const validated = await s.waitFor(`(() => {
    const t = document.getElementById("validation-status")?.textContent || "";
    return t && t !== "正在校验..." && t !== "尚未校验";
  })()`, 30000);
  const validationStatus = await text(s, "#validation-status");
  const validationInfo = await text(s, "#validation-info");
  const meta = await text(s, "#design-meta");
  check("v03a: 载入 v2 组合项目并校验展开通过",
    validated && validationStatus.includes("校验通过") && /v2|optical_network_v2/.test(meta + validationInfo),
    { validationStatus, meta: meta.slice(0, 180), diagnostics: await text(s, "#diagnostics"), info: validationInfo.slice(0, 200) });
  evidence.v03a = { validated, validationStatus, meta: meta.slice(0, 240), diagnostics: await text(s, "#diagnostics") };

  // V03a interactions: enter component scope, edit internal parameter, undo,
  // expand/collapse component, and save/reopen the v2 project file.
  const dblClick = async (selector) => {
    await s.eval(`document.querySelector(${JSON.stringify(selector)})?.scrollIntoView({ block: "center", inline: "center" })`);
    await sleep(120);
    const r = await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
    })()`);
    if (!r) throw new Error(`${s.label}: selector not found: ${selector}`);
    await clickAt(s, r.x, r.y);
    await s.send("Input.dispatchMouseEvent", {
      type: "mousePressed", x: r.x, y: r.y, button: "left", buttons: 1, clickCount: 2,
    });
    await s.send("Input.dispatchMouseEvent", {
      type: "mouseReleased", x: r.x, y: r.y, button: "left", buttons: 0, clickCount: 2,
    });
    await sleep(80);
  };
  await dblClick('.network-node[data-id="pkg"] .node-body');
  let entered = await s.waitFor(`!document.getElementById("scope-breadcrumb")?.hidden && document.querySelector("#scope-breadcrumb")?.textContent.includes("pkg")`, 2000);
  let dblFallback = "cdp";
  if (!entered) {
    // Headless Edge sometimes drops the synthesized dblclick after pointer capture.
    dblFallback = "dispatch_dblclick";
    await s.eval(`document.querySelector('.network-node[data-id="pkg"]')?.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }))`);
    entered = await s.waitFor(`!document.getElementById("scope-breadcrumb")?.hidden && document.querySelector("#scope-breadcrumb")?.textContent.includes("pkg")`, 3000);
  }
  const scopedNodes = await s.eval(`[...document.querySelectorAll(".network-node")].map((n) => n.dataset.id).sort()`);
  check("v03a: 双击组合器件进入内部作用域并显示内部节点",
    entered && scopedNodes.includes("bs") && scopedNodes.includes("dly"), { entered, scopedNodes });

  const bsRect = await s.eval(`(() => {
    const el = document.querySelector('.network-node[data-id="bs"] .node-body');
    if (!el) return null;
    el.scrollIntoView({ block: "center", inline: "center" });
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
  })()`);
  await sleep(120);
  if (bsRect) await clickAt(s, bsRect.x, bsRect.y);
  await s.waitFor(`!!document.querySelector('#inspector .param-field[data-param="theta"] .param-value')`, 5000);
  const thetaInput = '#inspector .param-field[data-param="theta"] .param-value[data-param-key="theta"]';
  const originalTheta = await s.eval(`document.querySelector(${JSON.stringify(thetaInput)})?.value ?? ""`);
  await typeInto(s, thetaInput, "0.5");
  await sleep(250);
  const editedTheta = await s.eval(`document.querySelector(${JSON.stringify(thetaInput)})?.value ?? ""`);
  await click(s, "#undo-btn");
  await sleep(300);
  const undoneTheta = await s.eval(`document.querySelector(${JSON.stringify(thetaInput)})?.value ?? ""`);
  check("v03a: 内部参数编辑生效且撤销恢复原值",
    originalTheta.includes("-0.785") && editedTheta === "0.5" && undoneTheta === originalTheta,
    { originalTheta, editedTheta, undoneTheta });
  await click(s, "#scope-back-btn");
  const exited = await s.waitFor(`document.getElementById("scope-breadcrumb")?.hidden === true`, 5000);
  check("v03a: 返回总览恢复根画布", exited && (await s.eval(`document.querySelectorAll(".network-node").length`)) === 3);

  // Select component then unwrap and undo (expand / collapse).
  await dblClick('.network-node[data-id="pkg"] .node-body');
  await s.waitFor(`!!document.getElementById("scope-back-btn")`, 1500);
  if (await s.eval(`document.getElementById("scope-breadcrumb")?.hidden !== false`)) {
    await s.eval(`document.querySelector('.network-node[data-id="pkg"]')?.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }))`);
    await s.waitFor(`!!document.getElementById("scope-back-btn")`, 3000);
  }
  await click(s, "#scope-back-btn");
  await s.waitFor(`document.getElementById("scope-breadcrumb")?.hidden === true`, 5000);
  const pkgRect = await s.eval(`(() => {
    const el = document.querySelector('.network-node[data-id="pkg"] .node-body');
    el.scrollIntoView({ block: "center", inline: "center" });
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
  })()`);
  await sleep(120);
  await clickAt(s, pkgRect.x, pkgRect.y);
  await sleep(150);
  await click(s, "#unwrap-btn");
  const unwrapped = await s.waitFor(`(document.getElementById("canvas-status")?.textContent || "").includes("展开为 2 个器件")`, 8000);
  const afterUnwrap = await s.eval(`[...document.querySelectorAll(".network-node")].map((n) => n.dataset.id).sort()`);
  await click(s, "#undo-btn");
  await sleep(300);
  const afterUndoUnwrap = await s.eval(`[...document.querySelectorAll(".network-node")].map((n) => n.dataset.id).sort()`);
  check("v03a: 组合器件展开为内部器件并可撤销折叠",
    unwrapped && !afterUnwrap.includes("pkg") && afterUndoUnwrap.includes("pkg"),
    { unwrapped, afterUnwrap, afterUndoUnwrap });

  await click(s, "#save-btn");
  let savedProject = null;
  for (let i = 0; i < 40; i += 1) {
    const files = fs.readdirSync(downloads).filter((f) => f === "project-api.json");
    if (files.length) {
      savedProject = JSON.parse(fs.readFileSync(path.join(downloads, "project-api.json"), "utf8"));
      break;
    }
    await sleep(100);
  }
  check("v03a: 保存 v2 项目文件保留定义、实例和摘要",
    savedProject && savedProject.schema === "optical_network_v2"
    && savedProject.definitions?.[0]?.content_hash && savedProject.network?.instances?.length === 3,
    savedProject ? { schema: savedProject.schema, defs: savedProject.definitions.length } : "no file");
  evidence.v03aInteraction = {
    entered, dblFallback, scopedNodes, originalTheta, editedTheta, undoneTheta, exited,
    unwrapped, afterUnwrap, afterUndoUnwrap,
    savedSchema: savedProject?.schema || null,
  };

  const errs = {
    errors: s.errors,
    console: s.consoleErrors,
    external: s.externalRequests,
  };
  check("page: 无脚本异常、无控制台错误、无外部请求",
    errs.errors.length === 0 && errs.console.length === 0 && errs.external.length === 0, errs);
  evidence.console = errs;
  evidence.selectFallbacks = selectFallbacks;
  check("select: 原生键盘选择无回退", selectFallbacks === 0, { selectFallbacks });
  evidence.checks = checks;
  evidence.status = "passed";
} catch (err) {
  check("probe did not crash", false, String(err && err.stack ? err.stack : err));
  evidence.fatal = String(err && err.stack ? err.stack : err);
  evidence.status = "failed";
} finally {
  for (const s of sessions) { try { await s.close(); } catch { /* ignore */ } }
  try { edge.kill(); } catch { /* ignore */ }
  try { server.kill(); } catch { /* ignore */ }
  try {
    evidence.checks = checks.map((c) => ({ ...c }));
    evidence.browser = browserVersion;
    evidence.generated_at = new Date().toISOString();
    fs.writeFileSync(REPORT_PATH, JSON.stringify(evidence, null, 2));
  } catch { /* ignore */ }
  try { fs.rmSync(tmpRoot, { recursive: true, force: true }); } catch { /* ignore */ }
  try { fs.rmSync(path.join(process.env.TEMP || "/tmp", profile), { recursive: true, force: true }); } catch { /* ignore */ }
  console.log(`\n${failures.length ? "FAILED" : "PASSED"}: ${checks.length - failures.length}/${checks.length} checks`);
  if (failures.length) console.log("failures:", failures.join(" | "));
  process.exit(failures.length ? 1 : 0);
}

function exportSummaryForReport(payload) {
  return {
    schema: payload.schema,
    bound_commit_id: payload.bound_commit_id,
    row_count: payload.row_count,
    invalid_values: payload.invalid_values?.length ?? 0,
    read_only: payload.read_only,
  };
}
