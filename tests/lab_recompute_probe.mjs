/* P7B B4 real browser probe — preview, execute, stale preview, pause/restart,
 * child branch compare, downloads, reopen, narrow layout. Uses page controls
 * with CDP against an isolated uvicorn process and temporary database. */
import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { port, spawnBrowser, uvicornPath } from "./probe_env.mjs";

const PORT = port(8851, "PROBE_PORT");
const CDP_PORT = port(9341, "PROBE_CDP_PORT");
const ROOT = process.cwd();
const BASE = `http://127.0.0.1:${PORT}`;
const DOCS_DIR = process.env.PROBE_REPORT_DIR
  ? path.resolve(process.env.PROBE_REPORT_DIR)
  : path.join(ROOT, "docs/architecture");
fs.mkdirSync(DOCS_DIR, { recursive: true });
const REPORT_PATH = path.join(DOCS_DIR, "cvsim-p7-recompute-probe.json");
const P7_FIXTURE = path.join(ROOT, "tests/fixtures/p7/adc_voltage_project.json");
const FF_FIXTURE = path.join(ROOT, "tests/fixtures/p4/feedforward_v1.json");

const P8_FIXTURE = path.join(ROOT, "tests/fixtures/p8/two_branch_v2.json");

function buildDualChainDoc(slots = 6) {
  const doc = JSON.parse(fs.readFileSync(P8_FIXTURE, "utf8"));
  for (const inst of doc.project.network.instances) {
    if (inst.id === "hd1" || inst.id === "hd2") inst.params.phi = 0.0;
    if (inst.id === "pm1") inst.params.theta = 0.0;
  }
  doc.project.run_defaults.acquisition_slots = slots;
  doc.engineering.delivery.latency_s = 3e-9;
  const fullWindow = { name: "full", start_s: 0.0, stop_s: 4e-8, integration: "rectangular" };
  doc.engineering.windows = [fullWindow];
  const graph = doc.signal_graph;
  for (const device of graph.devices) {
    if (device.id === "ctrl") device.params = { gain: 2.0, offset: 0.1 };
    else if (device.id === "integ") device.params.windows = [JSON.parse(JSON.stringify(fullWindow))];
    else if (device.id === "drv") device.params = { delay_s: 0.0, hold: "slot_hold" };
    else if (device.id === "adc") device.params.delivery_latency_s = 0.0;
  }
  delete doc.engineering.receivers.hd2;
  const net = doc.project.network;
  net.instances.push({ id: "pm2", kind: "phase", version: 1, basis: "discrete_orthogonal", params: { theta: 0.0 } });
  net.instances.push({ id: "pm3", kind: "phase", version: 1, basis: "discrete_orthogonal", params: { theta: 0.0 } });
  for (const conn of net.connections) {
    if (conn.id === "w2") conn.target = ["pm2", "in"];
  }
  net.connections.push({ id: "w2b", source: ["pm2", "out"], target: ["pm3", "in"] });
  net.connections.push({ id: "w2c", source: ["pm3", "out"], target: ["hd2", "in"] });
  const oldConnections = JSON.parse(JSON.stringify(graph.connections));
  const mapping = {};
  const newDevices = [];
  for (const device of graph.devices) {
    const newId = device.id === "lo" ? "lo2" : `${device.id}2`;
    mapping[device.id] = newId;
    const clone = JSON.parse(JSON.stringify(device));
    clone.id = newId;
    if (device.kind === "mixer_beamsplitter") clone.physical_ref = "hd2";
    if (device.kind === "integrator") {
      clone.params = {
        windows: [
          { name: "win_b", start_s: 1e-8, stop_s: 3e-8, integration: "rectangular" },
          { name: "shared", start_s: 1e-8, stop_s: 3e-8, integration: "rectangular" },
        ],
        calibration_version: "synthetic-v1",
        output_mode: "calibrated_analog",
      };
    }
    newDevices.push(clone);
  }
  graph.devices.push(...newDevices);
  for (const device of graph.devices) {
    if (device.id === "integ") {
      device.params = {
        windows: [
          { name: "win_a", start_s: 0.0, stop_s: 2e-8, integration: "rectangular" },
          { name: "shared", start_s: 0.0, stop_s: 2e-8, integration: "rectangular" },
        ],
        calibration_version: "synthetic-v1",
        output_mode: "calibrated_analog",
      };
    }
  }
  for (const conn of oldConnections) {
    const cloneConn = JSON.parse(JSON.stringify(conn));
    cloneConn.id = `${conn.id}_b`;
    cloneConn.source = [mapping[conn.source[0]] || conn.source[0], conn.source[1]];
    cloneConn.target = [mapping[conn.target[0]] || conn.target[0], conn.target[1]];
    graph.connections.push(cloneConn);
  }
  graph.bindings.push({ id: "b_sig2", device: "mix2", port: "signal", physical_instance: "hd2", physical_port: "in" });
  graph.bindings.push({ id: "b_phase2", device: "drv2", port: "out", physical_instance: "pm2", physical_port: "theta" });
  doc.engineering.windows = [
    { name: "win_a", start_s: 0.0, stop_s: 2e-8, integration: "rectangular" },
    { name: "win_b", start_s: 1e-8, stop_s: 3e-8, integration: "rectangular" },
    { name: "shared", start_s: 0.0, stop_s: 2e-8, integration: "rectangular" },
  ];
  return doc;
}

const failures = [];
const checks = [];
const evidence = {};
let selectFallbacks = 0;
let stepLabel = "init";

function check(name, ok, detail = "") {
  const text = typeof detail === "string" ? detail : JSON.stringify(detail);
  checks.push({ name, ok: Boolean(ok), detail: text });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${text ? " — " + text : ""}`);
  if (!ok) failures.push(name);
  return Boolean(ok);
}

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
    } else if (ch === "\r") {
      if (text[i + 1] === "\n") i += 1;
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
  return rows.filter((cells) => !(cells.length === 1 && cells[0] === ""));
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
    this.dialogs = [];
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
    if (m.method === "Page.javascriptDialogOpening") {
      this.dialogs.push(m.params.message || "");
      const id = ++this.seq;
      this.ws.send(JSON.stringify({
        id, method: "Page.handleJavaScriptDialog", params: { accept: true },
      }));
    } else if (m.method === "Runtime.exceptionThrown") {
      const d = m.params.exceptionDetails;
      const src = d.url || d.stackTrace?.callFrames?.[0]?.url || "";
      if (!src.startsWith("chrome-extension://")) {
        this.errors.push(`${d.exception?.description || d.text || "exception"}${src ? " :: " + src : ""}`);
      }
    } else if (m.method === "Runtime.consoleAPICalled" && ["error", "assert"].includes(m.params.type)) {
      const src = m.params.stackTrace?.callFrames?.[0]?.url || "";
      if (!src.startsWith("chrome-extension://")) {
        const text = m.params.args.map((a) => a.value ?? a.description ?? "").join(" ");
        this.consoleErrors.push(`${text}${src ? " :: " + src : ""}`);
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
    }, 15000);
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
  await s.send("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", buttons: 1, clickCount: 1 });
  await s.send("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", buttons: 0, clickCount: 1 });
  await sleep(45);
}

async function click(s, selector) {
  const r = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    el.scrollIntoView({ block: "center", inline: "center" });
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
  })()`);
  if (!r) throw new Error(`${s.label}: selector not found: ${selector}`);
  await clickAt(s, r.x, r.y);
}

const VK = { Enter: 13, Tab: 9, Backspace: 8, Home: 36, ArrowDown: 40 };
async function keyPress(s, key, { modifiers = 0, code = key, vk = VK[key] || 0 } = {}) {
  const base = { key, code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers };
  await s.send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...base });
  await s.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  await sleep(18);
}

async function typeInto(s, selector, text, { submit = true } = {}) {
  await click(s, selector);
  await sleep(20);
  const base = { key: "a", code: "KeyA", windowsVirtualKeyCode: 65, nativeVirtualKeyCode: 65, modifiers: 2 };
  await s.send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...base });
  await s.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  const value = String(text);
  if (value === "") await keyPress(s, "Backspace");
  else await s.send("Input.insertText", { text: value });
  await sleep(25);
  if (submit) {
    await keyPress(s, "Enter");
    await keyPress(s, "Tab");
  }
  await sleep(70);
}

async function selectValue(s, selector, targetValue) {
  if (selector === "#analysis-detector-select") {
    await s.send("Page.bringToFront");
    const focused = await s.eval(`(async () => {
      const el = document.getElementById("analysis-detector-select");
      el.scrollIntoView({ block: "center", behavior: "instant" });
      el.focus();
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      return document.visibilityState === "visible" && document.activeElement === el;
    })()`);
    if (!focused) throw new Error(`${stepLabel}: 探测器选择框未获得焦点`);
  }
  const info = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const opts = [...el.options].map((o) => o.value);
    return { opts, index: opts.indexOf(${JSON.stringify(String(targetValue))}) };
  })()`);
  if (!info) throw new Error(`${s.label}: select not found: ${selector}`);
  if (info.index < 0) throw new Error(`${s.label}: option ${targetValue} missing: ${JSON.stringify(info.opts)}`);
  await click(s, selector);
  await keyPress(s, "Home");
  for (let i = 0; i < info.index; i += 1) await keyPress(s, "ArrowDown");
  await keyPress(s, "Enter");
  await sleep(70);
  let value = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.value`);
  // Native select popups commit asynchronously in headless Chromium; give the
  // keyboard selection a short settle window before counting a fallback.
  for (let i = 0; i < 5 && value !== String(targetValue); i += 1) {
    await sleep(60);
    value = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.value`);
  }
  if (value !== String(targetValue)) {
    selectFallbacks += 1;
    console.log(`SELECT_FALLBACK ${selector} wanted=${targetValue} got=${value}`);
    await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      el.value = ${JSON.stringify(String(targetValue))};
      el.dispatchEvent(new Event("change", { bubbles: true }));
    })()`);
    await sleep(90);
    value = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.value`);
  }
  return value === String(targetValue);
}

async function loadInputFile(s, filePath) {
  const doc = await s.send("DOM.getDocument", { depth: -1 });
  const node = await s.send("DOM.querySelector", { nodeId: doc.root.nodeId, selector: "#load-input" });
  if (!node.nodeId) throw new Error("file input #load-input not found");
  await s.send("DOM.setFileInputFiles", { files: [path.resolve(filePath)], nodeId: node.nodeId });
  await sleep(600);
}

async function text(s, selector) {
  return s.eval(`document.querySelector(${JSON.stringify(selector)})?.textContent || ""`);
}

async function screenshot(s, filename) {
  try {
    const res = await s.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true });
    fs.writeFileSync(path.join(DOCS_DIR, filename), Buffer.from(res.data, "base64"));
    return filename;
  } catch { return null; }
}

async function setupDownloads(s, dir) {
  try { await s.send("Page.setDownloadBehavior", { behavior: "allow", downloadPath: dir }); } catch {
    try { await s.send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: dir, eventsEnabled: true }); } catch { /* ignore */ }
  }
}

async function serverGet(pathname) {
  const r = await fetch(`${BASE}${pathname}`);
  const bodyText = await r.text();
  let body = null;
  try { body = JSON.parse(bodyText); } catch { body = null; }
  return { status: r.status, body };
}

async function boot(s) {
  await s.send("Page.bringToFront");
  return s.waitFor(`document.querySelectorAll(".palette-item").length === 12`, 30000);
}

async function waitForFixtureNodes(s, filePath) {
  const doc = JSON.parse(fs.readFileSync(filePath, "utf8"));
  const ids = doc.project.network.instances.map((node) => node.id).sort();
  const ready = await s.waitFor(
    `JSON.stringify([...document.querySelectorAll(".network-node")].map(node => node.dataset.id).sort()) === JSON.stringify(${JSON.stringify(ids)})`,
    10000,
  );
  if (!ready) throw new Error(`${stepLabel}: 导入后画布节点与夹具不一致`);
  return ready;
}

async function waitDownload(downloads, predicate, timeoutMs = 8000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const files = fs.readdirSync(downloads).filter(predicate);
    if (files.length) {
      const file = path.join(downloads, files[files.length - 1]);
      const stat = fs.statSync(file);
      if (stat.size > 0) return file;
    }
    await sleep(100);
  }
  return null;
}

function hasForbiddenKeys(value, forbidden) {
  if (Array.isArray(value)) return value.some((item) => hasForbiddenKeys(item, forbidden));
  if (value && typeof value === "object") {
    return Object.entries(value).some(([key, item]) => forbidden.includes(key) || hasForbiddenKeys(item, forbidden));
  }
  return false;
}

const tmpRoot = fs.mkdtempSync(path.join(ROOT, ".probe-p7-"));
const downloads = path.join(tmpRoot, "downloads");
fs.mkdirSync(downloads, { recursive: true });
const envDb = process.env.CVSIM_EXPERIMENT_DB
  ? path.resolve(process.env.CVSIM_EXPERIMENT_DB)
  : path.join(tmpRoot, "experiments.db");
const envLocal = process.env.CVSIM_LOCAL_DIR
  ? path.resolve(process.env.CVSIM_LOCAL_DIR)
  : path.join(tmpRoot, "local");
const env = {
  ...process.env,
  CVSIM_EXPERIMENT_DB: envDb,
  CVSIM_LOCAL_DIR: envLocal,
  PYTHONUTF8: "1",
};
function spawnServer() {
  return spawn(
    uvicornPath(),
    ["cvsim.lab.server:app", "--port", String(PORT), "--log-level", "warning"],
    { cwd: ROOT, env, stdio: "ignore" },
  );
}
let server = spawnServer();
const profile = `.probe-edge-p7-${Date.now()}`;
const edge = spawnBrowser(spawn, CDP_PORT, { profileTag: profile });
const sessions = [];
let browserVersion = null;

try {
  await waitHttp(`${BASE}/health`);
  const versionResp = await waitHttp(`http://127.0.0.1:${CDP_PORT}/json/version`);
  browserVersion = (await versionResp.json()).Browser || "unknown";
  evidence.browser = browserVersion;
  evidence.viewport = { width: 1440, height: 1000 };

  // Prepare an engineering fixture copy with one full window and 120 slots so
  // pause/restart/resume can be exercised through the UI.
  const p7Doc = JSON.parse(fs.readFileSync(P7_FIXTURE, "utf8"));
  p7Doc.project.run_defaults.acquisition_slots = 120;
  p7Doc.engineering.windows = [{ name: "full", start_s: 0.0, stop_s: 4e-8, integration: "rectangular" }];
  p7Doc.engineering.storage = { retain_waveforms: true, history: "windowed" };
  const p7Path = path.join(tmpRoot, "p7-engineering-probe.json");
  fs.writeFileSync(p7Path, JSON.stringify(p7Doc, null, 2));

  const s = await Session.open("network.html", "recompute");
  sessions.push(s);
  await setupDownloads(s, downloads);
  check("boot: 网络工作台与工程面板加载", await boot(s)
    && await s.eval(`!!document.getElementById("analysis-recompute-btn") && !!document.getElementById("analysis-preview-btn")`));

  // 1. Build engineering experiment via UI, run, pause, restart, resume.
  stepLabel = "load-p7";
  await loadInputFile(s, p7Path);
  await waitForFixtureNodes(s, p7Path);
  await s.waitFor(`document.querySelectorAll("#analysis-detector-select option").length >= 1`, 10000);
  await click(s, "#eng-validate-btn");
  const validOk = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 20000);
  await typeInto(s, "#experiment-id-input", "p7-probe");
  await typeInto(s, "#setting-acquisition", "120");
  await click(s, "#eng-create-btn");
  const created = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已创建工程实验 p7-probe")`, 20000);
  check("create: 工程实验 p7-probe 创建", validOk && created, await text(s, "#eng-notice"));

  stepLabel = "run-pause";
  await click(s, "#eng-run-btn");
  await sleep(120);
  await click(s, "#eng-pause-btn");
  const pausedOk = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已暂停")`, 15000);
  const pausedDetail = await serverGet("/network/experiments/p7-probe");
  const pausedBranch = pausedDetail.body?.branches?.[0];
  check("pause: 后台推进可暂停并停在完整提交", pausedOk
    && pausedBranch?.status?.phase === "paused"
    && pausedBranch?.status?.completed_slots >= 1,
    { phase: pausedBranch?.status?.phase, completed: pausedBranch?.status?.completed_slots });

  stepLabel = "restart";
  try { server.kill(); } catch { /* ignore */ }
  await sleep(500);
  server = spawnServer();
  await waitHttp(`${BASE}/health`);
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);
  await loadInputFile(s, p7Path);
  await waitForFixtureNodes(s, p7Path);
  await s.waitFor(`[...document.querySelectorAll("#experiment-select option")].some((o) => o.value === "p7-probe")`, 15000);
  await selectValue(s, "#experiment-select", "p7-probe");
  const pausedRecovered = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已暂停")`, 15000);
  await click(s, "#eng-resume-btn");
  const completedOk = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 90000);
  await sleep(500);
  const completedDetail = await serverGet("/network/experiments/p7-probe");
  const doneBranch = completedDetail.body?.branches?.[0];
  check("restart: 重启服务后恢复暂停实验并推进至完成", pausedRecovered && completedOk
    && doneBranch?.status?.phase === "completed",
    { recovered: pausedRecovered, completed: completedOk, phase: doneBranch?.status?.phase });
  evidence.pause_restart = {
    paused: pausedBranch?.status?.completed_slots,
    final_phase: doneBranch?.status?.phase,
    final_commit: doneBranch?.commit_id,
  };

  // 2. Offline re-window demo: slots [2, 6), 10..30 ns vs archived full.
  stepLabel = "offline-analysis";
  const commitBefore = doneBranch?.commit_id;
  await selectValue(s, "#analysis-detector-select", "hd");
  await typeInto(s, "#analysis-slot-start", "2");
  await typeInto(s, "#analysis-slot-stop", "6");
  // Window editor defaults to inner 10..30 ns; ensure values explicitly.
  await typeInto(s, "#analysis-window-name-0", "inner");
  await typeInto(s, "#analysis-window-start-0", "10");
  await typeInto(s, "#analysis-window-stop-0", "30");
  const slotInputs = await s.eval(`({ start: document.getElementById("analysis-slot-start")?.value, stop: document.getElementById("analysis-slot-stop")?.value, winStart: document.getElementById("analysis-window-start-0")?.value })`);
  check("inputs: 槽范围与窗口输入生效", slotInputs.start === "2" && slotInputs.stop === "6"
    && slotInputs.winStart === "10", slotInputs);
  await click(s, "#analysis-run-btn");
  const analysisReady = await s.waitFor(`document.querySelectorAll("#analysis-table tbody tr.analysis-row").length === 4`, 20000);
  const rowCells = await s.eval(`[...document.querySelectorAll("#analysis-table tbody tr.analysis-row")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent))`);
  const analysisNotice = await text(s, "#analysis-notice");
  const commitAfterAnalysis = (await serverGet("/network/experiments/p7-probe")).body?.branches?.[0]?.commit_id;
  check("offline: 四行原值/新值/差值且父提交未变", analysisReady && rowCells.length === 4
    && rowCells.every((cells) => cells[4] !== "-" && cells[5] !== "-" && !String(cells[6]).startsWith("不可比"))
    && commitAfterAnalysis === commitBefore,
    { notice: analysisNotice, row0: rowCells[0] });

  stepLabel = "analysis-export";
  await click(s, "#analysis-export-json-btn");
  const analysisFile = await waitDownload(downloads, (f) => f.includes("p7-probe-main-analysis") && f.endsWith(".json"));
  const analysisExport = analysisFile ? JSON.parse(fs.readFileSync(analysisFile, "utf8")) : null;
  check("offline-export: JSON 含来源与校验字段，无内部理想轨迹", Boolean(analysisExport)
    && analysisExport.schema === "analysis_report_export_v1"
    && analysisExport.read_only === true
    && analysisExport.source_commit_id
    && analysisExport.rows?.length === 4
    && analysisExport.recompute_request?.detector === "hd"
    && !hasForbiddenKeys(analysisExport, ["hidden", "ideal_samples", "ideal_samples_by_slot", "external_samples"]),
    analysisFile ? path.basename(analysisFile) : "no file");

  // 3. Readout bandwidth preview -> stale checkpoint -> execute report.
  stepLabel = "readout-preview";
  await selectValue(s, "#analysis-change-kind", "readout");
  await typeInto(s, "#analysis-bandwidth-mhz", "50");
  const recomputeButtonState = await s.eval(`(() => {
    const btn = document.getElementById("analysis-recompute-btn");
    return { disabled: Boolean(btn?.disabled), reason: btn?.getAttribute("data-reason") || "" };
  })()`);
  await click(s, "#analysis-recompute-btn");
  const previewReady = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout")`, 20000);
  const previewText = await text(s, "#analysis-preview");
  const recomputeEntry = await s.eval(`({
    focused: document.activeElement?.id === "analysis-preview-btn",
    preview: (document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout"),
    disabled: Boolean(document.getElementById("analysis-recompute-btn")?.disabled),
  })`);
  check("recompute-entry: 重新仿真按钮可用并触发预览与聚焦", !recomputeButtonState.disabled
    && previewReady && recomputeEntry.focused && recomputeEntry.preview && !recomputeEntry.disabled,
    { recomputeButtonState, recomputeEntry });
  check("preview: 带宽变更显示检查点、补算历史、配对与资源", previewReady
    && previewText.includes("需要补算的历史")
    && previewText.includes("检查点槽")
    && previewText.includes("资源估计")
    && previewText.includes("可配对"),
    previewText.slice(0, 280));

  stepLabel = "stale-preview";
  // Tamper the next execute request preview_digest so the server rejects the
  // stale summary and the UI must ask for a fresh preview.
  await s.eval(`(() => {
    window.__probeOriginalFetch2 = window.fetch;
    window.__probeTamperStale = true;
    window.fetch = async (...args) => {
      const opts = args[1];
      if (window.__probeTamperStale && String(opts?.method || "").toUpperCase() === "POST"
          && String(args[0] || "").includes("/recompute/execute")) {
        window.__probeTamperStale = false;
        const body = JSON.parse(opts.body);
        body.preview_digest = "stale-preview-digest";
        opts.body = JSON.stringify(body);
      }
      return window.__probeOriginalFetch2(...args);
    };
    return true;
  })()`);
  await click(s, "#analysis-execute-btn");
  const staleShown = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("重新预览")`, 15000);
  const staleNotice = await text(s, "#analysis-notice");
  const execDisabled = await s.eval(`document.getElementById("analysis-execute-btn")?.disabled`);
  await s.eval(`(() => { window.fetch = window.__probeOriginalFetch2; return true; })()`);
  check("stale-preview: 过期预览摘要被拒并禁用执行，要求重新预览", staleShown
    && staleNotice.includes("重新预览") && execDisabled === true,
    { notice: staleNotice, disabled: execDisabled });

  stepLabel = "readout-execute";
  await click(s, "#analysis-preview-btn");
  await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && !document.getElementById("analysis-execute-btn")?.disabled`, 20000);
  await click(s, "#analysis-execute-btn");
  const execDone = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 30000);
  await sleep(400);
  const compareSummary = await text(s, "#analysis-compare-summary");
  const compareRows = await s.eval(`document.querySelectorAll("#analysis-compare-table tbody tr.analysis-compare-row").length`);
  const configDiff = await text(s, "#analysis-config-diff");
  const execReportRow0 = await s.eval(`(() => { const tr = document.querySelector("#analysis-table tbody tr.analysis-row"); return tr ? [...tr.querySelectorAll("td")].map((td) => td.textContent) : null; })()`);
  check("execute: 局部/全量精算生成独立报告、对比摘要、回退位置与配置差异", execDone
    && compareRows === 4
    && compareSummary.includes("真实回退位置")
    && compareSummary.includes("可配对")
    && compareSummary.includes("首次实际差异")
    && compareSummary.includes("首次指令差异")
    && compareSummary.includes("首次相移槽")
    && compareSummary.includes("测量槽")
    && configDiff.includes("bandwidth")
    && execReportRow0 && !String(execReportRow0[6]).startsWith("不可比"),
    { summary: compareSummary.slice(0, 320), configDiff: configDiff.slice(0, 200) });

  stepLabel = "report-export";
  await click(s, "#analysis-export-json-btn");
  let recomputeFile = null;
  let recomputeExport = null;
  for (let i = 0; i < 80; i += 1) {
    const files = fs.readdirSync(downloads).filter((f) => f.includes("p7-probe-main-analysis") && f.endsWith(".json"));
    for (const name of files) {
      try {
        const parsed = JSON.parse(fs.readFileSync(path.join(downloads, name), "utf8"));
        if (parsed?.comparison && parsed?.execution) {
          recomputeFile = path.join(downloads, name);
          recomputeExport = parsed;
          break;
        }
      } catch { /* still writing */ }
    }
    if (recomputeFile) break;
    await sleep(100);
  }
  const report = recomputeExport || null;
  check("report-export: 含配置差异、配对依据、回退位置与数据来源，无内部理想轨迹", Boolean(report)
    && report.comparison?.paired === true
    && (report.comparison?.config_diff || []).some((item) => item.changed && String(item.path).includes("bandwidth"))
    && report.comparison?.summary?.fallback_position?.execution === "full_recompute"
    && "checkpoint_used" in (report.recompute || {})
    && report.execution?.command_id
    && report.source?.commit_id
    && !hasForbiddenKeys(recomputeExport, ["hidden", "ideal_samples", "ideal_samples_by_slot", "external_samples"]),
    recomputeFile ? path.basename(recomputeFile) : "no file");
  evidence.readout_report = {
    report_id: report?.report_id,
    source_commit: report?.source?.commit_id,
    fallback: report?.comparison?.summary?.fallback_position,
    first_divergence: report?.comparison?.summary?.first_divergence,
  };
  await click(s, "#analysis-export-csv-btn");
  const csvFile = await waitDownload(downloads, (f) => f.includes("p7-probe-main-analysis") && f.endsWith(".csv"));
  check("report-export: CSV 下载", Boolean(csvFile) && fs.readFileSync(csvFile, "utf8").includes("original,original_valid"));
  // Narrow viewport still shows fallback reason without horizontal overflow.
  await s.send("Emulation.setDeviceMetricsOverride", {
    width: 760, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
  await sleep(300);
  const narrowOk = await s.eval(`document.documentElement.scrollWidth <= window.innerWidth + 2`);
  const narrowSummary = await text(s, "#analysis-compare-summary");
  check("layout: 窄屏无横向溢出且能读到回退位置", narrowOk && narrowSummary.includes("真实回退位置"),
    { narrowOk });
  await s.send("Emulation.setDeviceMetricsOverride", {
    width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
  await sleep(200);

  // 4. Reopen persisted report after reload.
  stepLabel = "reopen-report";
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);
  await loadInputFile(s, p7Path);
  await waitForFixtureNodes(s, p7Path);
  await s.waitFor(`[...document.querySelectorAll("#experiment-select option")].some((o) => o.value === "p7-probe")`, 15000);
  await selectValue(s, "#experiment-select", "p7-probe");
  const reportsReady = await s.waitFor(`document.querySelectorAll("#analysis-report-select option").length >= 2`, 20000);
  const reportOptions = await s.eval(`[...document.querySelectorAll("#analysis-report-select option")].map((o) => o.value)`);
  const targetReportId = reportOptions.find((v) => v) || "";
  if (targetReportId) await selectValue(s, "#analysis-report-select", targetReportId);
  const reopened = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("已重新打开报告")`, 15000);
  const reopenedRows = await s.eval(`document.querySelectorAll("#analysis-table tbody tr.analysis-row").length`);
  const reopenedSummary = await text(s, "#analysis-compare-summary");
  check("reopen: 刷新页面后从报告列表重新打开持久报告与对比", reportsReady && reopened
    && reopenedRows === 4 && reopenedSummary.includes("真实回退位置"),
    { reportId: targetReportId, options: reportOptions.length });

  // 5. Feedforward fixture: policy preview/execute, late response, child compare.
  stepLabel = "load-ff";
  await loadInputFile(s, FF_FIXTURE);
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 7`, 10000);
  await sleep(500);
  await selectValue(s, "#setting-mode", "sample");
  await typeInto(s, "#setting-acquisition", "5");
  await typeInto(s, "#experiment-id-input", "ff-probe");
  await click(s, "#experiment-create-btn");
  const ffCreated = await s.waitFor(`(document.getElementById("exp-notice")?.textContent || "").includes("已创建实验 ff-probe")`, 20000);
  check("ff: 前馈网络创建独立实验 ff-probe", ffCreated, await text(s, "#exp-notice"));
  stepLabel = "ff-step";
  for (let i = 0; i < 2; i += 1) {
    await click(s, "#exp-step-slot-btn");
    await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("已完成槽 ${i + 1}")`, 15000);
  }
  await sleep(400);

  stepLabel = "policy-preview";
  await selectValue(s, "#analysis-change-kind", "policy");
  await typeInto(s, "#analysis-slot-start", "0");
  await typeInto(s, "#analysis-slot-stop", "2");
  await typeInto(s, "#analysis-policy-target", "hd_i.phi");
  await typeInto(s, "#analysis-policy-gain", "3");
  await typeInto(s, "#analysis-policy-offset", "0");
  await typeInto(s, "#analysis-policy-effective-slot", "2");
  await selectValue(s, "#analysis-policy-random", "same");
  await typeInto(s, "#analysis-policy-branch-name", "child-probe");
  await click(s, "#analysis-preview-btn");
  const policyPreviewOk = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 policy")`, 20000);
  const policyPreviewText = await text(s, "#analysis-preview");
  check("policy-preview: 显示检查点、首次受影响事件、受影响控制与配对依据", policyPreviewOk
    && policyPreviewText.includes("执行方式 branch")
    && policyPreviewText.includes("首个可能受影响：槽 2")
    && policyPreviewText.includes("配置生效槽 2")
    && policyPreviewText.includes("模型生效槽 2")
    && policyPreviewText.includes("实际重算起点槽 2")
    && policyPreviewText.includes("hd_i.phi")
    && policyPreviewText.includes("可配对"),
    policyPreviewText.slice(0, 320));

  stepLabel = "policy-execute";
  await click(s, "#analysis-execute-btn");
  const policyExecDone = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("已创建子分支 child-probe")`, 20000);
  const childVisible = await s.eval(`!(document.getElementById("analysis-open-child-btn")?.hidden)`);
  const branchesAfterPolicy = await serverGet("/network/experiments/ff-probe");
  const branchNames = (branchesAfterPolicy.body?.branches || []).map((b) => b.branch);
  check("policy-execute: 写子分支、父实验未改、可打开子分支", policyExecDone
    && childVisible && branchNames.includes("child-probe") && branchNames.includes("main"),
    { branches: branchNames, notice: await text(s, "#analysis-notice") });

  stepLabel = "policy-open-child";
  await click(s, "#analysis-open-child-btn");
  const childListed = await s.waitFor(`[...document.querySelectorAll("#branch-select option")].some((o) => o.textContent.startsWith("child-probe"))`, 12000);
  const childValue = await s.eval(`(() => [...document.querySelectorAll("#branch-select option")].find((o) => o.textContent.startsWith("child-probe"))?.value || null)()`);
  const mainValue = await s.eval(`(() => [...document.querySelectorAll("#branch-select option")].find((o) => o.textContent.startsWith("main"))?.value || null)()`);
  const childSelected = await s.waitFor(`document.getElementById("branch-select")?.value === ${JSON.stringify(childValue || "")}`, 10000);
  check("policy-open-child: 刷新分支列表并切换子分支", childListed && childSelected && Boolean(childValue) && Boolean(mainValue),
    { childValue, mainValue });
  await selectValue(s, "#branch-select", mainValue);
  await sleep(500);

  stepLabel = "late-preview";
  // Delay the next preview response in the page and switch branch before it lands.
  await s.eval(`(() => {
    window.__probeOriginalFetch = window.fetch;
    window.__probeLateHits = 0;
    window.fetch = async (...args) => {
      const response = await window.__probeOriginalFetch(...args);
      const url = args[0];
      const opts = args[1];
      if ((opts?.method || "").toUpperCase() === "POST" && String(url || "").includes("/recompute/preview")) {
        window.__probeLateHits += 1;
        await new Promise((resolve) => setTimeout(resolve, 1600));
      }
      return response;
    };
    return true;
  })()`);
  await click(s, "#analysis-preview-btn");
  await sleep(80);
  const switched = await s.eval(`(() => {
    const sel = document.getElementById("branch-select");
    sel.value = ${JSON.stringify(childValue || "")};
    sel.dispatchEvent(new Event("change", { bubbles: true }));
    return sel.value;
  })()`);
  await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("忽略迟到")`, 6000);
  const lateNotice = await text(s, "#analysis-notice");
  const latePreview = await s.eval(`document.getElementById("analysis-preview")?.textContent || ""`);
  const lateHits = await s.eval(`window.__probeLateHits || 0`);
  await s.eval(`(() => { window.fetch = window.__probeOriginalFetch; return true; })()`);
  check("late-response: 切换分支后忽略迟到旧预览响应", switched === childValue
    && lateHits >= 1 && lateNotice.includes("忽略迟到"),
    { switched, lateHits, notice: lateNotice.slice(0, 180), preview: latePreview.slice(0, 120) });

  stepLabel = "child-run";
  await sleep(400);
  await click(s, "#exp-run-btn");
  const childDone = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 60000);
  await sleep(500);
  check("child: 切换到子分支并运行至完成", childDone, await text(s, "#exp-status"));
  await selectValue(s, "#branch-select", mainValue);
  await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("已完成槽 2")`, 10000);
  await click(s, "#exp-run-btn");
  const mainDone = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 60000);
  await sleep(700);
  check("main: 父分支推进至完成以对齐对比", mainDone, await text(s, "#exp-status"));

  stepLabel = "branch-compare";
  // Wait for the main branch head to settle and the 700 ms polling sync to
  // catch up so a context refresh cannot invalidate the compare request.
  let compareStableSig = "";
  for (let i = 0; i < 12; i += 1) {
    const detail = await serverGet("/network/experiments/ff-probe");
    const mainBranch = (detail.body?.branches || []).find((b) => b.branch === "main");
    const sig = `${mainBranch?.commit_id}|${mainBranch?.version}|${mainBranch?.status?.phase}`;
    if (sig === compareStableSig && mainBranch?.status?.phase === "completed") break;
    compareStableSig = sig;
    await sleep(500);
  }
  await sleep(1400);
  await selectValue(s, "#analysis-detector-select", "hd_i");
  await sleep(1200);
  await s.waitFor(`[...document.querySelectorAll("#analysis-compare-branch option")].some((o) => o.value === "child-probe")`, 10000);
  await sleep(150);
  const compareDeadline = Date.now() + 8000;
  let compareSelected = false;
  while (!compareSelected && Date.now() < compareDeadline) {
    const hasOption = await s.eval(`[...document.querySelectorAll("#analysis-compare-branch option")].some((o) => o.value === "child-probe")`);
    if (hasOption) {
      try {
        compareSelected = await selectValue(s, "#analysis-compare-branch", "child-probe");
      } catch {
        compareSelected = false;
      }
    }
    if (!compareSelected) await sleep(120);
  }
  if (!compareSelected) throw new Error("recompute: compare branch child-probe not selectable");
  let compareDone = false;
  for (let attempt = 0; attempt < 4 && !compareDone; attempt += 1) {
    await click(s, "#analysis-compare-btn");
    compareDone = await s.waitFor(`(document.getElementById("analysis-compare-summary")?.textContent || "").includes("首次分歧")`, 8000);
    if (!compareDone) await sleep(700);
  }
  await sleep(300);
  const branchSummary = await text(s, "#analysis-compare-summary");
  const branchDiff = await text(s, "#analysis-config-diff");
  const branchRows = await s.eval(`document.querySelectorAll("#analysis-compare-table tbody tr.analysis-compare-row").length`);
  check("compare: 父子结果并排显示配置差异、测量值、首次分歧与配对依据", compareDone
    && branchRows > 0
    && branchSummary.includes("首次分歧：槽 4")
    && branchSummary.includes("配对依据")
    && branchDiff.includes("policy"),
    { summary: branchSummary.slice(0, 320), diff: branchDiff.slice(0, 200), rows: branchRows, notice: await text(s, "#analysis-notice") });
  await click(s, "#analysis-export-json-btn");
  const compareFile = await waitDownload(downloads, (f) => f === "branch-comparison.json");
  const compareExport = compareFile ? JSON.parse(fs.readFileSync(compareFile, "utf8")) : null;
  check("compare-export: 分支对比 JSON 含数据来源与配对依据", Boolean(compareExport)
    && compareExport.paired === true
    && compareExport.summary?.first_divergence?.slot === 4
    && !hasForbiddenKeys(compareExport, ["hidden", "ideal_samples", "external_samples"]),
    compareFile ? path.basename(compareFile) : "no file");

  // 6. P8.2 dual-chain same-name window change through the real page: choose
  // hd2, submit integ2.shared [10,30) ns, verify request channel, export,
  // reopen and CSV consistency; first-difference display separates metrics.
  stepLabel = "p82-dual-load";
  const nearP82 = (a, b, tol = 1e-12) => typeof a === "number" && Math.abs(a - b) <= tol;
  const canonP82 = (value) => {
    if (Array.isArray(value)) return value.map(canonP82);
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.keys(value).sort().map((key) => [key, canonP82(value[key])]));
    }
    return value;
  };
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);
  const dualDoc = buildDualChainDoc(6);
  const dualPath = path.join(tmpRoot, "p82-dual-chain.json");
  fs.writeFileSync(dualPath, JSON.stringify(dualDoc, null, 2));
  await loadInputFile(s, dualPath);
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 6`, 10000);
  await s.waitFor(`document.querySelectorAll("#analysis-detector-select option").length >= 1`, 10000);
  await click(s, "#eng-validate-btn");
  const dualValid = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 30000);
  await typeInto(s, "#experiment-id-input", "p82-probe");
  await typeInto(s, "#setting-acquisition", "6");
  await click(s, "#eng-create-btn");
  const dualCreated = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已创建工程实验 p82-probe")`, 30000);
  await click(s, "#eng-run-btn");
  const dualDone = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 120000);
  check("p82-dual: 双链同名窗夹具创建工程实验并完成", dualValid && dualCreated && dualDone,
    { valid: dualValid, created: dualCreated, done: dualDone, notice: await text(s, "#eng-notice") });

  stepLabel = "p82-dual-window";
  await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd2")`, 10000);
  await selectValue(s, "#analysis-detector-select", "hd2");
  await typeInto(s, "#analysis-slot-start", "2");
  await typeInto(s, "#analysis-slot-stop", "4");
  await selectValue(s, "#analysis-change-kind", "window");
  await typeInto(s, "#analysis-window-name-0", "shared");
  await typeInto(s, "#analysis-window-start-0", "10");
  await typeInto(s, "#analysis-window-stop-0", "30");
  await s.eval(`(() => {
    window.__p82Fetch = window.fetch;
    window.__p82Requests = [];
    window.fetch = async (...args) => {
      const url = String(args[0] || "");
      const opts = args[1];
      if ((opts?.method || "").toUpperCase() === "POST"
          && (url.includes("/recompute/preview") || url.includes("/recompute/execute"))) {
        try { window.__p82Requests.push({ url, body: JSON.parse(opts.body) }); } catch { /* ignore */ }
      }
      return window.__p82Fetch(...args);
    };
    return true;
  })()`);
  await click(s, "#analysis-preview-btn");
  const dualPreviewOk = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window")`, 30000);
  const dualPreviewText = await text(s, "#analysis-preview");
  await click(s, "#analysis-execute-btn");
  const dualExecOk = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 60000);
  await sleep(700);
  const p82Requests = await s.eval(`window.__p82Requests || []`);
  await s.eval(`(() => { if (window.__p82Fetch) window.fetch = window.__p82Fetch; return true; })()`);
  const p82PreviewReq = p82Requests.find((r) => r.url.includes("/recompute/preview"));
  const p82ExecReq = p82Requests.find((r) => r.url.includes("/recompute/execute"));
  const p82ReqOk = Boolean(p82PreviewReq && p82ExecReq
    && p82PreviewReq.body?.change?.kind === "window"
    && p82PreviewReq.body?.change?.channel === "hd2"
    && p82PreviewReq.body?.change?.windows?.length === 1
    && p82PreviewReq.body.change.windows[0].name === "shared"
    && nearP82(p82PreviewReq.body.change.windows[0].start_s, 10e-9, 1e-18)
    && nearP82(p82PreviewReq.body.change.windows[0].stop_s, 30e-9, 1e-18)
    && p82ExecReq.body?.change?.channel === "hd2"
    && p82ExecReq.body?.source?.detector === "hd2");
  check("p82-dual-window: 真实页面选择 hd2 提交同名窗并请求携带 channel=hd2",
    dualPreviewOk && dualExecOk && p82ReqOk
      && dualPreviewText.includes("类别 window")
      && dualPreviewText.includes("操作 control_window")
      && dualPreviewText.includes("设置 default"),
    { preview: dualPreviewText.slice(0, 320), requests: p82Requests.map((r) => ({ url: r.url, change: r.body?.change, detector: r.body?.source?.detector })) });

  const dualSummary = await text(s, "#analysis-compare-summary");
  const dualReportPath = path.join(downloads, "p82-probe-main-analysis.json");
  if (fs.existsSync(dualReportPath)) fs.rmSync(dualReportPath);
  await click(s, "#analysis-export-json-btn");
  const dualReportFile = await waitDownload(downloads, (f) => f === "p82-probe-main-analysis.json", 12000);
  const dualReport = dualReportFile ? JSON.parse(fs.readFileSync(dualReportFile, "utf8")) : null;
  const dualRows = dualReport?.rows || [];
  const dualShared = (dualRows[0]?.windows || []).find((w) => w.name === "shared");
  const allSharedZero = dualRows.length === 2 && dualRows.every((row) => {
    const item = (row.windows || []).find((w) => w.name === "shared");
    return Boolean(item) && item.original_valid === true && item.new_valid === true
      && nearP82(item.difference, 0, 1e-12)
      && nearP82(item.original, item.new, 1e-15)
      && item.window_source_device === "integ2"
      && item.original_window?.window_source_device === "integ2";
  });
  check("p82-dual-window-export: 同名窗原值重算差值为零，来源为 integ2 的 [90,110) ns",
    dualExecOk && dualSummary.includes("首次实际差异")
      && dualSummary.includes("首次指令差异：无")
      && dualSummary.includes("原因 no_observable_difference")
      && Boolean(dualReport)
      && dualReport.source?.detector === "hd2"
      && dualReport.recompute?.change_summary?.raw?.channel === "hd2"
      && dualReport.recompute?.first_actual_difference?.reason === "no_observable_difference"
      && allSharedZero
      && nearP82(dualShared?.start_s, 90e-9, 1e-18)
      && nearP82(dualShared?.stop_s, 110e-9, 1e-18),
    {
      summary: dualSummary.slice(0, 360),
      rows: dualRows.length,
      shared: dualShared,
      optical: dualReport?.recompute?.optical_records?.length,
      delivered: dualReport?.recompute?.delivered_windows?.length,
    });
  evidence.p82_dual_window = {
    summary: dualSummary.slice(0, 600),
    report_id: dualReport?.report_id,
    request_preview: p82PreviewReq?.body?.change,
    shared: dualShared,
  };

  // Reopen saved report after reload and re-export JSON/CSV for consistency.
  stepLabel = "p82-dual-reopen";
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);
  await loadInputFile(s, dualPath);
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 6`, 10000);
  await s.waitFor(`[...document.querySelectorAll("#experiment-select option")].some((o) => o.value === "p82-probe")`, 15000);
  await selectValue(s, "#experiment-select", "p82-probe");
  const dualReportsReady = await s.waitFor(`document.querySelectorAll("#analysis-report-select option").length >= 2`, 20000);
  const dualReportOptions = await s.eval(`[...document.querySelectorAll("#analysis-report-select option")].map((o) => o.value)`);
  const targetDualReportId = dualReport?.report_id && dualReportOptions.includes(dualReport.report_id)
    ? dualReport.report_id
    : (dualReportOptions.find((v) => v) || "");
  if (targetDualReportId) await selectValue(s, "#analysis-report-select", targetDualReportId);
  const dualReopened = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("已重新打开报告")`, 15000);
  const dualReopenedRows = await s.eval(`document.querySelectorAll("#analysis-table tbody tr.analysis-row").length`);
  const dualReopenedSummary = await text(s, "#analysis-compare-summary");
  if (fs.existsSync(dualReportPath)) fs.rmSync(dualReportPath);
  await click(s, "#analysis-export-json-btn");
  const reopenedDualFile = await waitDownload(downloads, (f) => f === "p82-probe-main-analysis.json", 12000);
  const reopenedDualReport = reopenedDualFile ? JSON.parse(fs.readFileSync(reopenedDualFile, "utf8")) : null;
  const dualCsvPath = path.join(downloads, "p82-probe-main-analysis.csv");
  if (fs.existsSync(dualCsvPath)) fs.rmSync(dualCsvPath);
  await click(s, "#analysis-export-csv-btn");
  const dualCsvFile = await waitDownload(downloads, (f) => f === "p82-probe-main-analysis.csv", 12000);
  const dualCsvText = dualCsvFile ? fs.readFileSync(dualCsvFile, "utf8") : "";
  const dualCsvRows = parseCsvRows(dualCsvText);
  const dualCsvHeader = dualCsvRows[0] || [];
  const csvCol = (name) => dualCsvHeader.indexOf(name);
  const sharedCsvCells = dualCsvRows.slice(1).find((cells) =>
    cells[csvCol("slot")] === "2" && cells[csvCol("window")] === "shared");
  const dualCsvOk = Boolean(sharedCsvCells)
    && nearP82(Number(sharedCsvCells[csvCol("new")]), -0.56640625, 1e-12)
    && nearP82(Number(sharedCsvCells[csvCol("difference")]), 0, 1e-12);
  const dualExpectedRows = dualRows.length * ((dualRows[0]?.windows || []).length);
  const dualReopenFlags = {
    ready: Boolean(dualReportsReady),
    reopened: Boolean(dualReopened),
    rowsOk: dualReopenedRows === dualExpectedRows,
    summaryOk: dualReopenedSummary.includes("首次实际差异"),
    reportOk: Boolean(reopenedDualReport),
    rowsEqual: JSON.stringify(canonP82(reopenedDualReport?.rows)) === JSON.stringify(canonP82(dualReport?.rows)),
    opticalEqual: JSON.stringify(canonP82(reopenedDualReport?.recompute?.optical_records)) === JSON.stringify(canonP82(dualReport?.recompute?.optical_records)),
    csvLenOk: dualCsvRows.length === 1 + dualRows.length * ((dualRows[0]?.windows || []).length),
    csvOk: dualCsvOk,
  };
  check("p82-dual-reopen: 刷新重开报告与 JSON/CSV 导出数值一致",
    Object.values(dualReopenFlags).every(Boolean),
    {
      flags: dualReopenFlags,
      reportId: targetDualReportId,
      options: dualReportOptions.length,
      rows: dualReopenedRows,
      csvLines: dualCsvRows.length,
      sharedCsv: sharedCsvCells,
      reopenedSummary: dualReopenedSummary.slice(-260),
    });

  // 7. P8.3: lost reply after a real successful write, unchanged re-preview
  // and retry must keep the same command_id and produce one derived result.
  stepLabel = "p83-retry-create";
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);
  await loadInputFile(s, dualPath);
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 6`, 10000);
  await s.waitFor(`document.querySelectorAll("#analysis-detector-select option").length >= 1`, 10000);
  await click(s, "#eng-validate-btn");
  const p83Valid = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 30000);
  await typeInto(s, "#experiment-id-input", "p83-probe");
  await typeInto(s, "#setting-acquisition", "6");
  await click(s, "#eng-create-btn");
  const p83Created = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已创建工程实验 p83-probe")`, 30000);
  await click(s, "#eng-run-btn");
  const p83Done = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 120000);
  check("p83-retry: 独立双链改窗实验创建并完成", p83Valid && p83Created && p83Done,
    { valid: p83Valid, created: p83Created, done: p83Done, notice: await text(s, "#eng-notice") });

  stepLabel = "p83-retry-window";
  await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd2")`, 10000);
  await selectValue(s, "#analysis-detector-select", "hd2");
  await typeInto(s, "#analysis-slot-start", "2");
  await typeInto(s, "#analysis-slot-stop", "4");
  await selectValue(s, "#analysis-change-kind", "window");
  await typeInto(s, "#analysis-window-name-0", "shared");
  await typeInto(s, "#analysis-window-start-0", "10");
  await typeInto(s, "#analysis-window-stop-0", "30");
  const p83ParentBefore = await serverGet("/network/experiments/p83-probe");
  const p83ParentCommitBefore = p83ParentBefore.body?.branches?.find((b) => b.branch === "main")?.commit_id
    || p83ParentBefore.body?.branches?.[0]?.commit_id;
  const p83ExperimentsBefore = await serverGet("/network/experiments");
  const p83ExperimentIdsBefore = (p83ExperimentsBefore.body?.experiments || []).map((item) => item.experiment_id).sort();
  const p83ReportsBefore = await serverGet("/network/experiments/p83-probe/branches/main/recompute/reports");
  const p83ReportIdsBefore = (p83ReportsBefore.body?.reports || []).map((item) => item.report_id).sort();
  await s.eval(`(() => {
    window.__p83Fetch = window.fetch;
    window.__p83Requests = [];
    window.__p83ExecResults = [];
    window.__p83DropOnce = true;
    window.fetch = async (...args) => {
      const url = String(args[0] || "");
      const opts = args[1];
      const method = String(opts?.method || "GET").toUpperCase();
      let body = null;
      try { body = opts?.body ? JSON.parse(opts.body) : null; } catch { body = null; }
      if (method === "POST" && (url.includes("/recompute/preview") || url.includes("/recompute/execute"))) {
        window.__p83Requests.push({ url, method, body });
      }
      const response = await window.__p83Fetch(...args);
      if (method === "POST" && url.includes("/recompute/execute")) {
        let data = null;
        try { data = await response.clone().json(); } catch { data = null; }
        window.__p83ExecResults.push({ url, status: response.status, body, data });
        if (window.__p83DropOnce) {
          window.__p83DropOnce = false;
          throw new TypeError("Failed to fetch");
        }
      }
      return response;
    };
    return true;
  })()`);
  let p83Requests = [];
  let p83ExecResults = [];
  let p83NetworkNotice = "";
  let p83RetryPreviewText = "";
  let p83RetryNotice = "";
  let p83RetryButton = {};
  let p83Recovery = {};
  try {
    await click(s, "#analysis-preview-btn");
    const p83PreviewOk = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window")`, 30000);
    if (!p83PreviewOk) throw new Error("p83 preview not ready");
    await click(s, "#analysis-execute-btn");
    const p83NetworkShown = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("网络错误")`, 30000);
    p83NetworkNotice = await text(s, "#analysis-notice");
    if (!p83NetworkShown) throw new Error("p83 lost reply notice not shown");
    // The real server write already happened; query it while the page is in error state.
    const midExperiments = await serverGet("/network/experiments");
    const midIds = (midExperiments.body?.experiments || []).map((item) => item.experiment_id).sort();
    const midReports = await serverGet("/network/experiments/p83-probe/branches/main/recompute/reports");
    const midReportIds = (midReports.body?.reports || []).map((item) => item.report_id).sort();
    p83Recovery.mid = {
      new_experiments: midIds.filter((id) => !p83ExperimentIdsBefore.includes(id)),
      new_reports: midReportIds.filter((id) => !p83ReportIdsBefore.includes(id)),
    };

    // Unchanged re-preview then retry must keep the pending command id.
    await click(s, "#analysis-preview-btn");
    const p83RepreviewOk = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    p83RetryPreviewText = await text(s, "#analysis-preview");
    p83Recovery.repreview_disabled = await s.eval(`Boolean(document.getElementById("analysis-execute-btn")?.disabled)`);
    if (!p83RepreviewOk) throw new Error("p83 re-preview not ready");
    await click(s, "#analysis-execute-btn");
    const retryDone = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 60000);
    p83RetryNotice = await text(s, "#analysis-notice");
    p83RetryButton = await s.eval(`({
      disabled: Boolean(document.getElementById("analysis-execute-btn")?.disabled),
      title: document.getElementById("analysis-execute-btn")?.title || "",
    })`);
    if (!retryDone) throw new Error("p83 retry did not complete");
    await sleep(400);
    p83Requests = await s.eval(`window.__p83Requests || []`);
    p83ExecResults = await s.eval(`window.__p83ExecResults || []`);
    const afterExperiments = await serverGet("/network/experiments");
    const afterIds = (afterExperiments.body?.experiments || []).map((item) => item.experiment_id).sort();
    const afterReports = await serverGet("/network/experiments/p83-probe/branches/main/recompute/reports");
    const afterReportIds = (afterReports.body?.reports || []).map((item) => item.report_id).sort();
    const parentAfter = await serverGet("/network/experiments/p83-probe");
    const parentCommitAfter = parentAfter.body?.branches?.find((b) => b.branch === "main")?.commit_id
      || parentAfter.body?.branches?.[0]?.commit_id;
    p83Recovery.after = {
      new_experiments: afterIds.filter((id) => !p83ExperimentIdsBefore.includes(id)),
      new_reports: afterReportIds.filter((id) => !p83ReportIdsBefore.includes(id)),
      parent_commit_unchanged: parentCommitAfter === p83ParentCommitBefore,
    };
  } finally {
    await s.eval(`(() => { if (window.__p83Fetch) window.fetch = window.__p83Fetch; return true; })()`);
  }
  const p83Previews = p83Requests.filter((r) => r.url.includes("/recompute/preview"));
  const p83Executes = p83Requests.filter((r) => r.url.includes("/recompute/execute"));
  const p83SameBody = p83Executes.length === 2
    && JSON.stringify(canonP82(p83Executes[0].body)) === JSON.stringify(canonP82(p83Executes[1].body));
  const p83SameCommand = p83Executes.length === 2
    && Boolean(p83Executes[0].body?.command_id)
    && p83Executes[0].body.command_id === p83Executes[1].body.command_id;
  const p83PreviewNoCommand = p83Previews.length >= 2
    && p83Previews.every((r) => r.body && !("command_id" in r.body));
  const p83PreviewSame = p83Previews.length === 2
    && JSON.stringify(canonP82(p83Previews[0].body)) === JSON.stringify(canonP82(p83Previews[1].body));
  const firstExec = p83ExecResults[0]?.data || null;
  const secondExec = p83ExecResults[1]?.data || null;
  const firstDetail = firstExec?.detail || {};
  const secondDetail = secondExec?.detail || {};
  const p83ReceiptOk = Boolean(firstExec && secondExec)
    && firstExec.command_id === secondExec.command_id
    && firstExec.command_id === p83Executes[0]?.body?.command_id
    && firstExec.status === "completed" && firstExec.duplicate === false
    && secondExec.status === "completed" && secondExec.duplicate === true
    && Boolean(firstDetail.report_id)
    && firstDetail.report_id === secondDetail.report_id
    && Boolean(firstDetail.new_experiment_id)
    && firstDetail.new_experiment_id === secondDetail.new_experiment_id
    && JSON.stringify(canonP82(firstDetail.report)) === JSON.stringify(canonP82(secondDetail.report));
  const p83CountsOk = p83Recovery.mid?.new_experiments?.length === 1
    && p83Recovery.mid?.new_reports?.length === 1
    && p83Recovery.mid.new_reports[0] === firstDetail.report_id
    && p83Recovery.mid.new_experiments[0] === firstDetail.new_experiment_id
    && p83Recovery.after?.new_experiments?.length === 1
    && p83Recovery.after?.new_reports?.length === 1
    && p83Recovery.after.new_reports[0] === firstDetail.report_id
    && p83Recovery.after.new_experiments[0] === firstDetail.new_experiment_id
    && p83Recovery.after.parent_commit_unchanged === true;
  const p83NoticeButtonOk = p83NetworkNotice.includes("重试将复用命令标识")
    && p83NetworkNotice.includes(p83Executes[0]?.body?.command_id || "__missing__")
    && p83RetryPreviewText.includes("操作 control_window")
    && p83Recovery.repreview_disabled === false
    && p83RetryNotice.includes("本次重算已完成。修改参数并重新预览后可再次执行。")
    && p83RetryNotice.includes("原实验未改")
    && p83RetryButton.disabled === true
    && p83RetryButton.title === "本次重算已完成。修改参数并重新预览后可再次执行。";
  check("p83-retry: 回包丢失后原样预览再执行同号同内容，只写入一份结果与报告",
    p83PreviewNoCommand && p83PreviewSame && p83SameCommand && p83SameBody
      && p83ReceiptOk && p83CountsOk && p83NoticeButtonOk,
    {
      previews: p83Previews.map((r) => ({ has_command: r.body && "command_id" in r.body, digest: r.body?.preview_digest })),
      executes: p83Executes.map((r) => ({
        command_id: r.body?.command_id,
        preview_digest: r.body?.preview_digest,
        change: r.body?.change,
      })),
      exec_results: p83ExecResults.map((r) => ({
        status: r.status,
        command_id: r.data?.command_id,
        duplicate: r.data?.duplicate,
        report_id: r.data?.detail?.report_id,
        new_experiment_id: r.data?.detail?.new_experiment_id,
        body_status: r.status,
      })),
      recovery: p83Recovery,
      network_notice: p83NetworkNotice.slice(0, 180),
      retry_notice: p83RetryNotice.slice(0, 220),
      retry_button: p83RetryButton,
      flags: {
        preview_no_command: p83PreviewNoCommand,
        preview_same: p83PreviewSame,
        same_command: p83SameCommand,
        same_body: p83SameBody,
        receipt: p83ReceiptOk,
        counts: p83CountsOk,
        notice_button: p83NoticeButtonOk,
      },
    });
  evidence.p83_retry = {
    command_id: p83Executes[0]?.body?.command_id,
    preview_digest: p83Executes[0]?.body?.preview_digest,
    report_id: firstDetail.report_id,
    new_experiment_id: firstDetail.new_experiment_id,
    recovery: p83Recovery,
    requests: p83Requests.map((r) => ({
      url: r.url,
      command_id: r.body?.command_id,
      change: r.body?.change,
    })),
    exec_results: p83ExecResults.map((r) => ({
      status: r.status,
      command_id: r.data?.command_id,
      duplicate: r.data?.duplicate,
      report_id: r.data?.detail?.report_id,
      new_experiment_id: r.data?.detail?.new_experiment_id,
    })),
    network_notice: p83NetworkNotice,
    retry_notice: p83RetryNotice,
    retry_button: p83RetryButton,
  };

  // 8. P8.4: readout 50 -> 51 -> 50 MHz restore and dual-chain window restore
  // through real page controls. The probe records natural requests and real
  // responses; it only drops or holds the reply delivered to the page and
  // never rewrites command_id, request body, or a successful response.
  stepLabel = "p84-prepare";
  const p84Doc = JSON.parse(fs.readFileSync(P7_FIXTURE, "utf8"));
  p84Doc.project.run_defaults.acquisition_slots = 6;
  p84Doc.engineering.windows = [{ name: "full", start_s: 0.0, stop_s: 4e-8, integration: "rectangular" }];
  p84Doc.engineering.storage = { retain_waveforms: true, history: "windowed" };
  const p84Path = path.join(tmpRoot, "p84-readout-6.json");
  fs.writeFileSync(p84Path, JSON.stringify(p84Doc, null, 2));

  const p84RestoreFetch = () => s.eval(`(() => {
    if (window.__p84OrigFetch) {
      window.fetch = window.__p84OrigFetch;
      delete window.__p84OrigFetch;
    }
    return true;
  })()`);

  // Headless Edge can leave the CDP tab hidden after the long probe; Chromium
  // defers network work on background tabs, so keep the page in front for P8.4.
  const p84Front = async (label) => {
    await s.send("Page.bringToFront");
    const visible = await s.waitFor(`document.visibilityState === "visible"`, 3000);
    if (Array.isArray(p84Evidence.visibility)) p84Evidence.visibility.push({ step: label, visible });
    return visible;
  };

  const p84InstallFetch = async (opts = {}) => {
    await p84Front(`install:${stepLabel}`);
    return s.eval(`(() => {
    if (window.__p84OrigFetch) {
      window.fetch = window.__p84OrigFetch;
      delete window.__p84OrigFetch;
    }
    window.__p84OrigFetch = window.fetch;
    window.__p84Requests = [];
    window.__p84PreviewSamples = [];
    window.__p84ExecSamples = [];
    window.__p84Phases = [];
    window.__p84State = {
      dropNext: ${opts.dropNext ? "true" : "false"},
      holdNext: ${opts.holdNext ? "true" : "false"},
      release: null,
    };
    window.fetch = (...args) => {
      const url = String(args[0] || "");
      const reqOpts = args[1] || {};
      const method = String(reqOpts.method || "GET").toUpperCase();
      const isPreview = method === "POST" && url.includes("/recompute/preview");
      const isExecute = method === "POST" && url.includes("/recompute/execute");
      if (!isPreview && !isExecute) return window.__p84OrigFetch(...args);
      let body = null;
      try { body = reqOpts.body ? JSON.parse(reqOpts.body) : null; } catch { body = null; }
      window.__p84Requests.push({ url, method, body });
      return (async () => {
        window.__p84Phases.push(["start", url]);
        const response = await window.__p84OrigFetch(...args);
        window.__p84Phases.push(["head", url, response.status]);
        // Read the real response body once and hand the page an equivalent
        // response; never rewrite command_id, request body or result content.
        let text = "";
        try { text = await response.text(); } catch { text = ""; }
        window.__p84Phases.push(["body", url, text.length]);
        let data = null;
        try { data = JSON.parse(text); } catch { data = null; }
        if (isPreview) {
          window.__p84PreviewSamples.push({ url, status: response.status, body, data });
          return new Response(text, {
            status: response.status,
            statusText: response.statusText,
            headers: response.headers,
          });
        }
        window.__p84ExecSamples.push({ url, status: response.status, body, data });
        if (window.__p84State.dropNext) {
          window.__p84State.dropNext = false;
          throw new TypeError("Failed to fetch");
        }
        if (window.__p84State.holdNext) {
          window.__p84State.holdNext = false;
          await new Promise((resolve) => { window.__p84State.release = resolve; });
        }
        return new Response(text, {
          status: response.status,
          statusText: response.statusText,
          headers: response.headers,
        });
      })();
    };
    return true;
  })()`);
  };

  const p84Collect = () => s.eval(`({
    requests: window.__p84Requests || [],
    previews: window.__p84PreviewSamples || [],
    executes: window.__p84ExecSamples || [],
    phases: window.__p84Phases || [],
  })`);

  const p84Button = () => s.eval(`({
    disabled: Boolean(document.getElementById("analysis-execute-btn")?.disabled),
    title: document.getElementById("analysis-execute-btn")?.title || "",
    notice: document.getElementById("analysis-notice")?.textContent || "",
    preview_text: document.getElementById("analysis-preview")?.textContent || "",
  })`);

  const p84CreateExperiment = async (filePath, expId) => {
    const navToken = `p84=${encodeURIComponent(expId)}-${Date.now()}`;
    await s.eval(`(() => { window.__p84NavMarker = ${JSON.stringify(navToken)}; return true; })()`);
    await s.send("Page.navigate", { url: `${BASE}/network.html?${navToken}` });
    const reloaded = await s.waitFor(
      `window.__p84NavMarker !== ${JSON.stringify(navToken)} && location.search.includes(${JSON.stringify(navToken)}) && document.readyState === "complete" && document.querySelectorAll(".palette-item").length === 12`,
      30000,
    );
    await p84Front(`create:${expId}`);
    await boot(s);
    await loadInputFile(s, filePath);
    const nodesReady = await waitForFixtureNodes(s, filePath);
    await click(s, "#eng-validate-btn");
    const valid = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 30000);
    if (!valid) {
      return {
        valid,
        created: false,
        done: false,
        selected: false,
        reloaded,
        nodesReady,
        engStatus: await text(s, "#eng-status"),
        nodeCount: await s.eval(`document.querySelectorAll(".network-node").length`),
      };
    }
    await typeInto(s, "#experiment-id-input", expId);
    await typeInto(s, "#setting-acquisition", "6");
    await click(s, "#eng-create-btn");
    const created = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已创建工程实验 ${expId}")`, 30000);
    if (!created) {
      return {
        valid,
        created,
        done: false,
        selected: false,
        reloaded,
        nodesReady,
        engNotice: await text(s, "#eng-notice"),
        expNotice: await text(s, "#exp-notice"),
        experimentIdValue: await s.eval(`document.getElementById("experiment-id-input")?.value`),
        createDisabled: await s.eval(`Boolean(document.getElementById("eng-create-btn")?.disabled)`),
      };
    }
    await click(s, "#eng-run-btn");
    const done = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 120000);
    let contextSynced = true;
    if (done) {
      const detail = await serverGet(`/network/experiments/${expId}`);
      const mainBranch = (detail.body?.branches || []).find((b) => b.branch === "main");
      const headCommit = String(mainBranch?.commit_id || "");
      if (headCommit) {
        contextSynced = await s.waitFor(
          `(document.getElementById("analysis-selection")?.textContent || "").includes(${JSON.stringify(headCommit.slice(0, 12))})`,
          20000,
        );
      }
    }
    const selected = await s.waitFor(`document.getElementById("experiment-select")?.value === ${JSON.stringify(expId)}`, 15000);
    return { valid, created, done, selected, reloaded, nodesReady, contextSynced };
  };

  const p84Snapshot = async (expId) => {
    const detail = await serverGet(`/network/experiments/${expId}`);
    const main = detail.body?.branches?.find((b) => b.branch === "main");
    if (detail.status !== 200 || detail.body?.experiment_id !== expId || !main?.commit_id) {
      throw new Error(`Invalid experiment snapshot: ${expId} (HTTP ${detail.status})`);
    }
    const results = await serverGet(`/network/experiments/${expId}/branches/main/results?limit=1000`);
    const reports = await serverGet(`/network/experiments/${expId}/branches/main/recompute/reports`);
    if (results.status !== 200 || !Array.isArray(results.body?.rows)
      || reports.status !== 200 || !Array.isArray(reports.body?.reports)
      || reports.body.reports.some((r) => !r?.report_id)) {
      throw new Error(`Invalid results or reports: ${expId} (HTTP ${results.status}/${reports.status})`);
    }
    const rows = results.body.rows;
    return {
      commit_id: main.commit_id ?? null,
      version: main.version ?? null,
      branch_id: main.branch_id ?? null,
      fork_commit_id: main.fork_commit_id ?? null,
      parent_branch_key: main.parent_branch_key ?? null,
      phase: main.status?.phase ?? null,
      completed_slots: main.status?.completed_slots ?? null,
      checkpoints_sig: JSON.stringify(main.checkpoints || []),
      metadata_sig: JSON.stringify(main.metadata || {}),
      results_sig: JSON.stringify(rows),
      result_count: rows.length,
      report_ids: (reports.body?.reports || []).map((r) => r.report_id).sort(),
    };
  };

  const p84CoreEqual = (a, b) => Boolean(a && b)
    && a.commit_id === b.commit_id
    && a.version === b.version
    && a.branch_id === b.branch_id
    && a.fork_commit_id === b.fork_commit_id
    && a.parent_branch_key === b.parent_branch_key
    && a.phase === b.phase
    && a.completed_slots === b.completed_slots
    && a.checkpoints_sig === b.checkpoints_sig
    && a.metadata_sig === b.metadata_sig
    && a.results_sig === b.results_sig
    && a.result_count === b.result_count;

  const p84AllExperimentIds = async () => {
    const list = await serverGet("/network/experiments");
    if (list.status !== 200 || !Array.isArray(list.body?.experiments) || !list.body.experiments.length) {
      throw new Error(`Invalid experiment list (HTTP ${list.status})`);
    }
    return list.body.experiments.map((item) => item.experiment_id).sort();
  };

  const p84SetReadout = async () => {
    await selectValue(s, "#analysis-change-kind", "readout");
    await selectValue(s, "#analysis-detector-select", "hd");
    await typeInto(s, "#analysis-slot-start", "4");
    await typeInto(s, "#analysis-slot-stop", "6");
    await typeInto(s, "#analysis-bandwidth-mhz", "50");
  };

  const p84Digests = (collected) => (collected.previews || []).map((item) => ({
    digest: item.data?.preview_digest || null,
    execution: item.data?.execution || null,
    category: item.data?.category || null,
    change: item.body?.change || null,
    has_command: Boolean(item.body && "command_id" in item.body),
  }));

  const p84ExecSummary = (collected) => (collected.executes || []).map((item) => ({
    command_id: item.data?.command_id ?? item.body?.command_id ?? null,
    duplicate: item.data?.duplicate ?? null,
    report_id: item.data?.detail?.report_id ?? null,
    new_experiment_id: item.data?.detail?.new_experiment_id ?? null,
    category: item.data?.detail?.category ?? null,
    execution: item.data?.detail?.execution ?? null,
    status: item.data?.status ?? null,
    body: item.body || null,
  }));

  const p84Evidence = { readout: {}, dual: {}, reopen: {}, visibility: [] };
  evidence.p84 = p84Evidence;

  // --- A1 readout: lost reply, 50 -> 51 -> 50 restore, same-id retry -------
  stepLabel = "p84-readout-a1";
  const a1Create = await p84CreateExperiment(p84Path, "p84-a1");
  await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 10000);
  await p84SetReadout();
  const a1Before = await p84Snapshot("p84-a1");
  const a1ExpsBefore = await p84AllExperimentIds();
  await p84InstallFetch({ dropNext: true });
  let a1Collected = null;
  let a1Button = null;
  let a1RetryButton = null;
  let a1NetNotice = "";
  let a1Mid = null;
  let a1After = null;
  let a1MidExps = [];
  let a1AfterExps = [];
  try {
    await click(s, "#analysis-preview-btn");
    const pvA = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await click(s, "#analysis-execute-btn");
    const netShown = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("网络错误")`, 30000);
    a1NetNotice = await text(s, "#analysis-notice");
    a1Mid = await p84Snapshot("p84-a1");
    a1MidExps = await p84AllExperimentIds();
    await typeInto(s, "#analysis-bandwidth-mhz", "51");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await typeInto(s, "#analysis-bandwidth-mhz", "50");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    a1RetryButton = await p84Button();
    await click(s, "#analysis-execute-btn");
    const done = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 60000);
    await sleep(300);
    a1Button = await p84Button();
    a1Collected = await p84Collect();
    a1After = await p84Snapshot("p84-a1");
    a1AfterExps = await p84AllExperimentIds();
    if (!pvA || !netShown || !done) throw new Error("p84-a1 flow did not complete");
  } finally {
    await p84RestoreFetch();
  }
  const a1Digests = p84Digests(a1Collected);
  const a1Executes = p84ExecSummary(a1Collected);
  const a1ExecReqs = (a1Collected.requests || []).filter((r) => r.url.includes("/recompute/execute"));
  const a1PreviewReqs = (a1Collected.requests || []).filter((r) => r.url.includes("/recompute/preview"));
  const a1SameBody = a1ExecReqs.length === 2
    && JSON.stringify(canonP82(a1ExecReqs[0].body)) === JSON.stringify(canonP82(a1ExecReqs[1].body));
  const a1SameCommand = a1ExecReqs.length === 2
    && Boolean(a1ExecReqs[0].body?.command_id)
    && a1ExecReqs[0].body.command_id === a1ExecReqs[1].body.command_id;
  const a1DigestOk = a1Digests.length === 3
    && a1Digests[0].digest === a1Digests[2].digest
    && a1Digests[0].digest !== a1Digests[1].digest
    && a1Digests[0].execution === "local"
    && a1Digests[0].change?.patch?.bandwidth_hz === 50000000
    && a1Digests[1].change?.patch?.bandwidth_hz === 51000000
    && a1Digests[2].change?.patch?.bandwidth_hz === 50000000
    && a1Digests.every((item) => item.has_command === false);
  const a1ReceiptOk = a1Executes.length === 2
    && a1Executes[0].duplicate === false
    && a1Executes[1].duplicate === true
    && a1Executes[0].command_id === a1Executes[1].command_id
    && a1Executes[0].command_id === a1ExecReqs[0]?.body?.command_id
    && Boolean(a1Executes[0].report_id)
    && a1Executes[0].report_id === a1Executes[1].report_id
    && a1Executes[0].new_experiment_id == null
    && a1Executes[1].new_experiment_id == null;
  const a1CountsOk = a1Before.report_ids.length === 0
    && a1Mid.report_ids.length === 1
    && a1After.report_ids.length === 1
    && a1Mid.report_ids[0] === a1Executes[0].report_id
    && a1After.report_ids[0] === a1Executes[0].report_id
    && JSON.stringify(a1ExpsBefore) === JSON.stringify(a1MidExps)
    && JSON.stringify(a1ExpsBefore) === JSON.stringify(a1AfterExps)
    && p84CoreEqual(a1Before, a1Mid)
    && p84CoreEqual(a1Before, a1After);
  const a1ButtonOk = a1NetNotice.includes("重试将复用命令标识")
    && a1NetNotice.includes(a1ExecReqs[0]?.body?.command_id || "__missing__")
    && a1RetryButton.disabled === false
    && a1Button.disabled === true
    && a1Button.title === "本次重算已完成。修改参数并重新预览后可再次执行。"
    && a1Button.notice.includes("本次重算已完成。修改参数并重新预览后可再次执行。");
  check("p84-readout-a1: 50->51->50 丢包改回后同号同请求重试，只新增一份报告且无派生实验",
    a1Create.valid && a1Create.created && a1Create.done
      && a1PreviewReqs.length === 3 && a1ExecReqs.length === 2
      && a1DigestOk && a1SameCommand && a1SameBody && a1ReceiptOk && a1CountsOk && a1ButtonOk,
    {
      create: a1Create,
      previews: a1Digests,
      executes: a1ExecReqs.map((r) => ({ body: r.body, path: r.url })),
      receipts: a1Executes.map(({ body, ...rest }) => rest),
      before: { report_ids: a1Before.report_ids, result_count: a1Before.result_count },
      mid: { report_ids: a1Mid?.report_ids, exps: a1MidExps.length },
      after: { report_ids: a1After?.report_ids, exps: a1AfterExps.length },
      button: a1Button,
      network_notice: a1NetNotice.slice(0, 220),
    });
  p84Evidence.readout.a1 = {
    preview_digests: a1Digests.map((item) => item.digest),
    preview_executions: a1Digests.map((item) => item.execution),
    preview_paths: a1PreviewReqs.map((r) => r.url),
    execute_path: a1ExecReqs[0]?.url,
    execute_count: a1ExecReqs.length,
    command_id: a1ExecReqs[0]?.body?.command_id,
    same_command: a1SameCommand,
    same_body: a1SameBody,
    receipts: a1Executes.map(({ body, ...rest }) => rest),
    report_id: a1Executes[0]?.report_id,
    derived_experiment_id: a1Executes[0]?.new_experiment_id ?? null,
    button: a1Button,
    retry_button: a1RetryButton,
    network_notice: a1NetNotice,
    before_report_ids: a1Before.report_ids,
    mid_report_ids: a1Mid?.report_ids,
    after_report_ids: a1After?.report_ids,
    before_experiments: a1ExpsBefore.length,
    mid_experiments: a1MidExps.length,
    after_experiments: a1AfterExps.length,
    parent_core_unchanged: p84CoreEqual(a1Before, a1After),
  };

  // --- A2 readout: confirmed success stays disabled after restore ----------
  stepLabel = "p84-readout-a2";
  const a2Create = await p84CreateExperiment(p84Path, "p84-a2");
  await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 10000);
  await p84SetReadout();
  const a2Before = await p84Snapshot("p84-a2");
  const a2ExpsBefore = await p84AllExperimentIds();
  await p84InstallFetch({});
  let a2Collected = null;
  let a2Button = null;
  let a2AfterButton = null;
  try {
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await click(s, "#analysis-execute-btn");
    const done = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 60000);
    a2Button = await p84Button();
    await typeInto(s, "#analysis-bandwidth-mhz", "51");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await typeInto(s, "#analysis-bandwidth-mhz", "50");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    // Real click and a dispatched click on the disabled button must not send.
    await click(s, "#analysis-execute-btn");
    await s.eval(`(() => { document.getElementById("analysis-execute-btn")?.dispatchEvent(new MouseEvent("click", { bubbles: true })); return true; })()`);
    await sleep(300);
    a2AfterButton = await p84Button();
    a2Collected = await p84Collect();
    if (!done) throw new Error("p84-a2 execute did not complete");
  } finally {
    await p84RestoreFetch();
  }
  const a2Digests = p84Digests(a2Collected);
  const a2Executes = p84ExecSummary(a2Collected);
  const a2ExecReqs = (a2Collected.requests || []).filter((r) => r.url.includes("/recompute/execute"));
  const a2PreviewReqs = (a2Collected.requests || []).filter((r) => r.url.includes("/recompute/preview"));
  const a2SnapshotAfter = await p84Snapshot("p84-a2");
  const a2ExpsAfter = await p84AllExperimentIds();
  const a2Ok = a2Create.valid && a2Create.created && a2Create.done
    && a2PreviewReqs.length === 3
    && a2Digests.length === 3
    && a2Digests[0].digest === a2Digests[2].digest
    && a2Digests[0].digest !== a2Digests[1].digest
    && a2ExecReqs.length === 1
    && a2Executes.length === 1
    && a2Executes[0].duplicate === false
    && Boolean(a2Executes[0].report_id)
    && a2Executes[0].new_experiment_id == null
    && a2Button.disabled === true
    && a2Button.title === "本次重算已完成。修改参数并重新预览后可再次执行。"
    && a2Button.notice.includes("本次重算已完成。修改参数并重新预览后可再次执行。")
    && a2AfterButton.disabled === true
    && a2AfterButton.title === "本次重算已完成。修改参数并重新预览后可再次执行。"
    && a2AfterButton.notice.includes("本次重算已完成。修改参数并重新预览后可再次执行。")
    && a2Before.report_ids.length === 0
    && a2SnapshotAfter.report_ids.length === 1
    && a2SnapshotAfter.report_ids[0] === a2Executes[0].report_id
    && JSON.stringify(a2ExpsBefore) === JSON.stringify(a2ExpsAfter)
    && p84CoreEqual(a2Before, a2SnapshotAfter);
  check("p84-readout-a2: 首次成功后 50->51->50 改回保持禁用，执行请求仍只有 1 次",
    a2Ok,
    {
      previews: a2Digests,
      executes: a2ExecReqs.map((r) => ({ body: r.body, path: r.url })),
      receipts: a2Executes.map(({ body, ...rest }) => rest),
      first_button: a2Button,
      after_button: a2AfterButton,
      report_ids: a2SnapshotAfter.report_ids,
      experiments_delta: a2ExpsAfter.length - a2ExpsBefore.length,
    });
  p84Evidence.readout.a2 = {
    preview_digests: a2Digests.map((item) => item.digest),
    preview_paths: a2PreviewReqs.map((r) => r.url),
    execute_path: a2ExecReqs[0]?.url,
    execute_count: a2ExecReqs.length,
    command_id: a2ExecReqs[0]?.body?.command_id,
    receipts: a2Executes.map(({ body, ...rest }) => rest),
    report_id: a2Executes[0]?.report_id,
    derived_experiment_id: a2Executes[0]?.new_experiment_id ?? null,
    first_button: a2Button,
    button: a2AfterButton,
    before_report_ids: a2Before.report_ids,
    after_report_ids: a2SnapshotAfter.report_ids,
    before_experiments: a2ExpsBefore.length,
    after_experiments: a2ExpsAfter.length,
    parent_core_unchanged: p84CoreEqual(a2Before, a2SnapshotAfter),
  };

  // --- A3 readout: held in-flight reply, restore, only one send -----------
  stepLabel = "p84-readout-a3";
  const a3Create = await p84CreateExperiment(p84Path, "p84-a3");
  await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 10000);
  await p84SetReadout();
  const a3Before = await p84Snapshot("p84-a3");
  const a3ExpsBefore = await p84AllExperimentIds();
  await p84InstallFetch({ holdNext: true });
  let a3Collected = null;
  let a3InFlightButton = null;
  let a3Button = null;
  let a3After = null;
  let a3AfterExps = [];
  try {
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await click(s, "#analysis-execute-btn");
    const held = await s.waitFor(`(window.__p84ExecSamples || []).length === 1`, 60000);
    await typeInto(s, "#analysis-bandwidth-mhz", "51");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await typeInto(s, "#analysis-bandwidth-mhz", "50");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 readout") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    a3InFlightButton = await p84Button();
    await click(s, "#analysis-execute-btn");
    await s.eval(`(() => { document.getElementById("analysis-execute-btn")?.dispatchEvent(new MouseEvent("click", { bubbles: true })); return true; })()`);
    await sleep(200);
    const pendingReqs = (await p84Collect()).requests.filter((r) => r.url.includes("/recompute/execute"));
    if (pendingReqs.length !== 1) throw new Error(`p84-a3 duplicate send: ${pendingReqs.length}`);
    await s.eval(`(() => { if (window.__p84State && window.__p84State.release) { window.__p84State.release(); return true; } return false; })()`);
    const done = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 60000);
    await sleep(300);
    a3Button = await p84Button();
    a3Collected = await p84Collect();
    a3After = await p84Snapshot("p84-a3");
    a3AfterExps = await p84AllExperimentIds();
    if (!held || !done) throw new Error("p84-a3 flow did not complete");
  } finally {
    await p84RestoreFetch();
  }
  const a3Digests = p84Digests(a3Collected);
  const a3Executes = p84ExecSummary(a3Collected);
  const a3ExecReqs = (a3Collected.requests || []).filter((r) => r.url.includes("/recompute/execute"));
  const a3PreviewReqs = (a3Collected.requests || []).filter((r) => r.url.includes("/recompute/preview"));
  const a3Ok = a3Create.valid && a3Create.created && a3Create.done
    && a3PreviewReqs.length === 3
    && a3Digests.length === 3
    && a3Digests[0].digest === a3Digests[2].digest
    && a3Digests[0].digest !== a3Digests[1].digest
    && a3InFlightButton.disabled === true
    && a3ExecReqs.length === 1
    && a3Executes.length === 1
    && a3Executes[0].duplicate === false
    && Boolean(a3Executes[0].report_id)
    && a3Executes[0].new_experiment_id == null
    && a3Button.disabled === true
    && a3Button.title === "本次重算已完成。修改参数并重新预览后可再次执行。"
    && a3Button.notice.includes("本次重算已完成。修改参数并重新预览后可再次执行。")
    && a3Before.report_ids.length === 0
    && a3After.report_ids.length === 1
    && a3After.report_ids[0] === a3Executes[0].report_id
    && JSON.stringify(a3ExpsBefore) === JSON.stringify(a3AfterExps)
    && p84CoreEqual(a3Before, a3After);
  check("p84-readout-a3: 首个请求在途时改回只发一次，释放成功后保持禁用",
    a3Ok,
    {
      previews: a3Digests,
      executes: a3ExecReqs.map((r) => ({ body: r.body, path: r.url })),
      receipts: a3Executes.map(({ body, ...rest }) => rest),
      in_flight_button: a3InFlightButton,
      button: a3Button,
      report_ids: a3After?.report_ids,
      experiments_delta: a3AfterExps.length - a3ExpsBefore.length,
    });
  p84Evidence.readout.a3 = {
    preview_digests: a3Digests.map((item) => item.digest),
    preview_paths: a3PreviewReqs.map((r) => r.url),
    execute_path: a3ExecReqs[0]?.url,
    execute_count: a3ExecReqs.length,
    command_id: a3ExecReqs[0]?.body?.command_id,
    receipts: a3Executes.map(({ body, ...rest }) => rest),
    report_id: a3Executes[0]?.report_id,
    derived_experiment_id: a3Executes[0]?.new_experiment_id ?? null,
    in_flight_button: a3InFlightButton,
    button: a3Button,
    before_report_ids: a3Before.report_ids,
    after_report_ids: a3After?.report_ids,
    before_experiments: a3ExpsBefore.length,
    after_experiments: a3AfterExps.length,
    parent_core_unchanged: p84CoreEqual(a3Before, a3After),
  };

  // --- Dual-chain window: hd2 shared 10 -> 11 -> 10 ns, lost reply retry ---
  stepLabel = "p84-dual";
  const dCreate = await p84CreateExperiment(dualPath, "p84-dual");
  const dDetectorsReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd2")`, 15000);
  if (!dCreate.valid || !dCreate.created || !dCreate.done || !dCreate.selected || !dCreate.contextSynced || !dDetectorsReady) {
    throw new Error(`p84-dual setup failed: ${JSON.stringify({
      create: dCreate,
      detectorsReady: dDetectorsReady,
      engNotice: await text(s, "#eng-notice"),
      detectors: await s.eval(`[...document.querySelectorAll("#analysis-detector-select option")].map((o) => o.value)`),
    })}`);
  }
  await selectValue(s, "#analysis-detector-select", "hd2");
  await typeInto(s, "#analysis-slot-start", "2");
  await typeInto(s, "#analysis-slot-stop", "4");
  await selectValue(s, "#analysis-change-kind", "window");
  await typeInto(s, "#analysis-window-name-0", "shared");
  await typeInto(s, "#analysis-window-start-0", "10");
  await typeInto(s, "#analysis-window-stop-0", "30");
  const dBefore = await p84Snapshot("p84-dual");
  const dExpsBefore = await p84AllExperimentIds();
  await p84InstallFetch({ dropNext: true });
  let dCollected = null;
  let dButton = null;
  let dRetryButton = null;
  let dNetNotice = "";
  let dMid = null;
  let dAfter = null;
  let dMidExps = [];
  let dAfterExps = [];
  try {
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await click(s, "#analysis-execute-btn");
    const netShown = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("网络错误")`, 60000);
    dNetNotice = await text(s, "#analysis-notice");
    dMid = await p84Snapshot("p84-dual");
    dMidExps = await p84AllExperimentIds();
    await typeInto(s, "#analysis-window-start-0", "11");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    await typeInto(s, "#analysis-window-start-0", "10");
    await click(s, "#analysis-preview-btn");
    await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window") && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`, 30000);
    dRetryButton = await p84Button();
    await click(s, "#analysis-execute-btn");
    const done = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 60000);
    await sleep(300);
    dButton = await p84Button();
    dCollected = await p84Collect();
    dAfter = await p84Snapshot("p84-dual");
    dAfterExps = await p84AllExperimentIds();
    if (!netShown || !done) {
      throw new Error(`p84-dual flow did not complete: ${JSON.stringify({
        netShown,
        done,
        button: dButton,
        phases: dCollected.phases,
        requests: dCollected.requests,
        previews: dCollected.previews.map((item) => ({ status: item.status, execution: item.data?.execution, detail: item.data?.detail })),
        executes: dCollected.executes.map((item) => ({ status: item.status, duplicate: item.data?.duplicate })),
      })}`);
    }
  } finally {
    await p84RestoreFetch();
  }
  const dDigests = p84Digests(dCollected);
  const dExecutes = p84ExecSummary(dCollected);
  const dExecReqs = (dCollected.requests || []).filter((r) => r.url.includes("/recompute/execute"));
  const dPreviewReqs = (dCollected.requests || []).filter((r) => r.url.includes("/recompute/preview"));
  const dWindowStarts = dDigests.map((item) => {
    const win = (item.change?.windows || []).find((w) => w.name === "shared") || (item.change?.windows || [])[0];
    return win?.start_s ?? null;
  });
  const dWindowStops = dDigests.map((item) => {
    const win = (item.change?.windows || []).find((w) => w.name === "shared") || (item.change?.windows || [])[0];
    return win?.stop_s ?? null;
  });
  const dSameBody = dExecReqs.length === 2
    && JSON.stringify(canonP82(dExecReqs[0].body)) === JSON.stringify(canonP82(dExecReqs[1].body));
  const dSameCommand = dExecReqs.length === 2
    && Boolean(dExecReqs[0].body?.command_id)
    && dExecReqs[0].body.command_id === dExecReqs[1].body.command_id;
  const dDerivedMid = dMidExps.filter((id) => !dExpsBefore.includes(id));
  const dDerivedAfter = dAfterExps.filter((id) => !dExpsBefore.includes(id));
  const dNewReportsMid = (dMid?.report_ids || []).filter((id) => !dBefore.report_ids.includes(id));
  const dNewReportsAfter = (dAfter?.report_ids || []).filter((id) => !dBefore.report_ids.includes(id));
  const dDigestOk = dDigests.length === 3
    && dDigests[0].digest === dDigests[2].digest
    && dDigests[0].digest !== dDigests[1].digest
    && dDigests.every((item) => item.has_command === false)
    && dDigests.every((item) => item.change?.kind === "window" && item.change?.channel === "hd2")
    && dDigests.every((item) => (item.change?.windows || []).length === 1
      && item.change.windows[0].name === "shared")
    && nearP82(dWindowStarts[0], 10e-9, 1e-18)
    && nearP82(dWindowStarts[1], 11e-9, 1e-18)
    && nearP82(dWindowStarts[2], 10e-9, 1e-18)
    && dWindowStops.every((stop) => nearP82(stop, 30e-9, 1e-18));
  const dReceiptOk = dExecutes.length === 2
    && dExecutes[0].duplicate === false
    && dExecutes[1].duplicate === true
    && dExecutes[0].command_id === dExecutes[1].command_id
    && dExecutes[0].command_id === dExecReqs[0]?.body?.command_id
    && Boolean(dExecutes[0].report_id)
    && dExecutes[0].report_id === dExecutes[1].report_id
    && Boolean(dExecutes[0].new_experiment_id)
    && dExecutes[0].new_experiment_id === dExecutes[1].new_experiment_id;
  const dCountsOk = dDerivedMid.length === 1
    && dDerivedAfter.length === 1
    && dDerivedMid[0] === dExecutes[0].new_experiment_id
    && dDerivedAfter[0] === dExecutes[0].new_experiment_id
    && dNewReportsMid.length === 1
    && dNewReportsAfter.length === 1
    && dNewReportsMid[0] === dExecutes[0].report_id
    && dNewReportsAfter[0] === dExecutes[0].report_id
    && p84CoreEqual(dBefore, dMid)
    && p84CoreEqual(dBefore, dAfter);
  const dButtonOk = dNetNotice.includes("重试将复用命令标识")
    && dNetNotice.includes(dExecReqs[0]?.body?.command_id || "__missing__")
    && dRetryButton.disabled === false
    && dButton.disabled === true
    && dButton.title === "本次重算已完成。修改参数并重新预览后可再次执行。"
    && dButton.notice.includes("本次重算已完成。修改参数并重新预览后可再次执行。");
  check("p84-dual: 双链 hd2 shared 10->11->10 ns 丢包改回后只新增一个派生实验与一份报告",
    dCreate.valid && dCreate.created && dCreate.done
      && dPreviewReqs.length === 3 && dExecReqs.length === 2
      && dDigestOk && dSameCommand && dSameBody && dReceiptOk && dCountsOk && dButtonOk,
    {
      previews: dDigests,
      executes: dExecReqs.map((r) => ({ body: r.body, path: r.url })),
      receipts: dExecutes.map(({ body, ...rest }) => rest),
      derived_mid: dDerivedMid,
      derived_after: dDerivedAfter,
      reports_mid: dMid?.report_ids,
      reports_after: dAfter?.report_ids,
      button: dButton,
      network_notice: dNetNotice.slice(0, 220),
    });
  p84Evidence.dual = {
    preview_digests: dDigests.map((item) => item.digest),
    preview_window_starts_ns: dWindowStarts.map((v) => (v === null ? null : Number((v * 1e9).toFixed(6)))),
    preview_window_stops_ns: dWindowStops.map((v) => (v === null ? null : Number((v * 1e9).toFixed(6)))),
    preview_paths: dPreviewReqs.map((r) => r.url),
    execute_path: dExecReqs[0]?.url,
    execute_count: dExecReqs.length,
    command_id: dExecReqs[0]?.body?.command_id,
    same_command: dSameCommand,
    same_body: dSameBody,
    receipts: dExecutes.map(({ body, ...rest }) => rest),
    report_id: dExecutes[0]?.report_id,
    derived_experiment_id: dExecutes[0]?.new_experiment_id ?? null,
    derived_mid: dDerivedMid,
    derived_after: dDerivedAfter,
    before_report_ids: dBefore.report_ids,
    mid_report_ids: dMid?.report_ids,
    after_report_ids: dAfter?.report_ids,
    button: dButton,
    retry_button: dRetryButton,
    network_notice: dNetNotice,
    parent_core_unchanged: p84CoreEqual(dBefore, dAfter),
  };

  // --- Reopen the isolated SQLite database and compare all ID sets --------
  stepLabel = "p84-reopen";
  await p84RestoreFetch();
  await s.send("Page.navigate", { url: "about:blank" });
  try { server.kill(); } catch { /* ignore */ }
  await sleep(500);
  server = spawnServer();
  await waitHttp(`${BASE}/health`);
  const p84AfterSnapshots = {
    "p84-a1": a1After,
    "p84-a2": a2SnapshotAfter,
    "p84-a3": a3After,
    "p84-dual": dAfter,
  };
  const p84ReopenExps = await p84AllExperimentIds();
  const p84ReopenOk = JSON.stringify(p84ReopenExps) === JSON.stringify(dAfterExps);
  for (const expId of Object.keys(p84AfterSnapshots)) {
    const reopened = await p84Snapshot(expId);
    const before = p84AfterSnapshots[expId];
    const core = p84CoreEqual(before, reopened);
    const reports = JSON.stringify(before.report_ids) === JSON.stringify(reopened.report_ids);
    p84Evidence.reopen[expId] = {
      core_unchanged: core,
      reports_equal: reports,
      report_ids: reopened.report_ids,
      commit_id: reopened.commit_id,
      version: reopened.version,
    };
  }
  const p84ReopenCountsOk = p84ReopenOk
    && Object.values(p84Evidence.reopen).every((item) => item.core_unchanged && item.reports_equal);
  check("p84-reopen: 重开隔离 SQLite 库后实验与报告 ID 集合、父提交/版本/历史与原始结果一致",
    p84ReopenCountsOk,
    {
      experiments_equal: p84ReopenOk,
      experiments: p84ReopenExps.length,
      details: p84Evidence.reopen,
    });
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);

  // 9. P8.5: restore/export identity, damaged receipts, explicit rejection and
  // dual-chain window restore. New experiments use p85-* ids so P8.4 counts
  // stay untouched. Faults only alter the body delivered to the page or
  // intercept one execute before the server; command ids and request bodies
  // are never rewritten by the probe.
  stepLabel = "p85-setup";
  const p85Evidence = { d1: {}, d2: {}, d3: {}, d4: {}, reopen: {}, visibility: [] };
  evidence.p85 = p85Evidence;
  const p85Front = async (label) => {
    await s.send("Page.bringToFront");
    const visible = await s.waitFor(`document.visibilityState === "visible"`, 3000);
    p85Evidence.visibility.push({ step: label, visible });
    return visible;
  };
  const p85RestoreFetch = () => s.eval(`(() => {
    if (window.__p85OrigFetch) {
      window.fetch = window.__p85OrigFetch;
      delete window.__p85OrigFetch;
    }
    return true;
  })()`);
  const p85InstallFetch = async (opts = {}) => {
    await p85Front(`install:${stepLabel}`);
    return s.eval(`(() => {
      if (window.__p85OrigFetch) {
        window.fetch = window.__p85OrigFetch;
        delete window.__p85OrigFetch;
      }
      window.__p85OrigFetch = window.fetch;
      window.__p85Requests = [];
      window.__p85PreviewSamples = [];
      window.__p85ExecSamples = [];
      window.__p85State = {
        corruptNext: ${JSON.stringify(opts.corruptNext || null)},
        rejectNext: ${JSON.stringify(opts.rejectNext || null)},
      };
      window.fetch = (...args) => {
        const url = String(args[0] || "");
        const reqOpts = args[1] || {};
        const method = String(reqOpts.method || "GET").toUpperCase();
        const isPreview = method === "POST" && url.includes("/recompute/preview");
        const isExecute = method === "POST" && url.includes("/recompute/execute");
        if (!isPreview && !isExecute) return window.__p85OrigFetch(...args);
        let body = null;
        try { body = reqOpts.body ? JSON.parse(reqOpts.body) : null; } catch { body = null; }
        const reqEntry = { url, method, body, simulated: false };
        window.__p85Requests.push(reqEntry);
        return (async () => {
          if (isExecute && window.__p85State.rejectNext) {
            const sim = window.__p85State.rejectNext;
            window.__p85State.rejectNext = null;
            reqEntry.simulated = true;
            window.__p85ExecSamples.push({
              url, status: sim.status, body, data: sim.data,
              simulated: true, real_response: null,
            });
            return new Response(JSON.stringify(sim.data), {
              status: sim.status,
              statusText: "Conflict",
              headers: { "Content-Type": "application/json" },
            });
          }
          const response = await window.__p85OrigFetch(...args);
          let text = "";
          try { text = await response.text(); } catch { text = ""; }
          let data = null;
          try { data = JSON.parse(text); } catch { data = null; }
          if (isPreview) {
            window.__p85PreviewSamples.push({ url, status: response.status, body, data });
            return new Response(text, {
              status: response.status,
              statusText: response.statusText,
              headers: response.headers,
            });
          }
          window.__p85ExecSamples.push({
            url,
            status: response.status,
            body,
            data,
            simulated: false,
            real_response: { status: response.status, text_length: text.length, data },
          });
          const corrupt = window.__p85State.corruptNext;
          if (corrupt) {
            window.__p85State.corruptNext = null;
            if (corrupt === "stream") {
              const stream = new ReadableStream({
                start(controller) {
                  controller.error(new TypeError("simulated 200 body stream interruption"));
                },
              });
              return new Response(stream, { status: 200, statusText: "OK" });
            }
            if (corrupt === "truncate") {
              const cut = Math.max(1, Math.floor(text.length / 2));
              return new Response(text.slice(0, cut), {
                status: 200,
                statusText: "OK",
                headers: { "Content-Type": "application/json" },
              });
            }
          }
          return new Response(text, {
            status: response.status,
            statusText: response.statusText,
            headers: response.headers,
          });
        })();
      };
      return true;
    })()`);
  };
  const p85Collect = () => s.eval(`({
    requests: window.__p85Requests || [],
    previews: window.__p85PreviewSamples || [],
    executes: window.__p85ExecSamples || [],
  })`);
  const p85PanelState = () => s.eval(`({
    notice: document.getElementById("analysis-notice")?.textContent || "",
    execute_disabled: Boolean(document.getElementById("analysis-execute-btn")?.disabled),
    execute_title: document.getElementById("analysis-execute-btn")?.title || "",
    preview_text: document.getElementById("analysis-preview")?.textContent || "",
    report_select: document.getElementById("analysis-report-select")?.value || "",
    report_options: [...document.querySelectorAll("#analysis-report-select option")].map((o) => o.value),
    summary_text: document.getElementById("analysis-summary")?.textContent || "",
    table_text: document.getElementById("analysis-table")?.textContent || "",
    child_hidden: Boolean(document.getElementById("analysis-open-child-btn")?.hidden),
    child_title: document.getElementById("analysis-open-child-btn")?.title || "",
  })`);
  const p85PreviewSummary = (collected) => (collected.previews || []).map((item) => ({
    digest: item.data?.preview_digest || null,
    execution: item.data?.execution || null,
    category: item.data?.category || null,
    operation: item.data?.operation || null,
    change: item.body?.change || null,
    has_command: Boolean(item.body && "command_id" in item.body),
  }));
  const p85ExecSummary = (collected) => (collected.executes || []).map((item) => ({
    status: item.status,
    simulated: Boolean(item.simulated),
    command_id: item.data?.command_id ?? item.body?.command_id ?? null,
    duplicate: item.data?.duplicate ?? null,
    receipt_status: item.data?.status ?? null,
    report_id: item.data?.detail?.report_id ?? null,
    new_experiment_id: item.data?.detail?.new_experiment_id ?? null,
    category: item.data?.detail?.category ?? null,
    execution: item.data?.detail?.execution ?? null,
    body_command_id: item.body?.command_id ?? null,
    real_status: item.real_response?.status ?? null,
    real_duplicate: item.real_response?.data?.duplicate ?? null,
    real_report_id: item.real_response?.data?.detail?.report_id ?? null,
  }));
  const p85ExecRequests = (collected) => (collected.requests || []).filter((r) => r.url.includes("/recompute/execute"));
  const p85PreviewRequests = (collected) => (collected.requests || []).filter((r) => r.url.includes("/recompute/preview"));
  const p85Export = async (tag, buttonSelector, predicate) => {
    const dir = path.join(tmpRoot, `p85-dl-${tag}`);
    fs.mkdirSync(dir, { recursive: true });
    await setupDownloads(s, dir);
    await click(s, buttonSelector);
    const file = await waitDownload(dir, predicate, 15000);
    if (!file) throw new Error(`p85 export missing: ${tag}`);
    return fs.readFileSync(file, "utf8");
  };
  const p85DigestSlice = (digest) => String(digest || "").slice(0, 12);
  const p85WaitPreviewDone = async (count, timeoutMs = 30000) => s.waitFor(
    `(window.__p85PreviewSamples || []).length >= ${count} && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成")`,
    timeoutMs,
  );
  const p85WaitExecDone = async (count, timeoutMs = 60000) => s.waitFor(
    `(window.__p85ExecSamples || []).length >= ${count} && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`,
    timeoutMs,
  );
  const p85SetReadout = async () => {
    await selectValue(s, "#analysis-change-kind", "readout");
    await selectValue(s, "#analysis-detector-select", "hd");
    await typeInto(s, "#analysis-slot-start", "4");
    await typeInto(s, "#analysis-slot-stop", "6");
    await typeInto(s, "#analysis-bandwidth-mhz", "50");
  };

  // --- D1: two completed readouts, restore 50 MHz, exports match A --------
  stepLabel = "p85-d1";
  await p85RestoreFetch();
  const d1Create = await p84CreateExperiment(p84Path, "p85-d1");
  const d1DetectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 15000);
  await p85SetReadout();
  const d1Before = await p84Snapshot("p85-d1");
  const d1ExpsBefore = await p84AllExperimentIds();
  await p85InstallFetch({});
  let d1Collected = null;
  let d1AfterA = null;
  let d1AfterB = null;
  let d1AfterRestore = null;
  let d1AState = null;
  let d1BState = null;
  let d1RestoreState = null;
  let d1RestoreExportState = null;
  let d1AJsonText = "";
  let d1ACsvText = "";
  let d1BJsonText = "";
  let d1BCsvText = "";
  let d1RestoredJsonText = "";
  let d1RestoredCsvText = "";
  let d1ExpsAfter = [];
  let d1ReportA = "";
  let d1ReportB = "";
  let d1DigestA = "";
  const d1Flags = { p1: false, e1: false, p2: false, e2: false, p3: false };
  try {
    await click(s, "#analysis-preview-btn");
    d1Flags.p1 = await p85WaitPreviewDone(1);
    const d1Pre1 = await p85Collect();
    d1DigestA = d1Pre1.previews[0]?.data?.preview_digest || "";
    await click(s, "#analysis-execute-btn");
    d1Flags.e1 = await p85WaitExecDone(1);
    const d1Exec1 = await p85Collect();
    d1ReportA = d1Exec1.executes[0]?.data?.detail?.report_id || "";
    await s.waitFor(`document.getElementById("analysis-report-select")?.value === ${JSON.stringify(d1ReportA)}`, 8000);
    d1AState = await p85PanelState();
    d1AfterA = await p84Snapshot("p85-d1");
    d1AJsonText = await p85Export("d1-a-json", "#analysis-export-json-btn", (f) => f.endsWith(".json"));
    d1ACsvText = await p85Export("d1-a-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));

    await typeInto(s, "#analysis-bandwidth-mhz", "51");
    await click(s, "#analysis-preview-btn");
    d1Flags.p2 = await p85WaitPreviewDone(2);
    await click(s, "#analysis-execute-btn");
    d1Flags.e2 = await p85WaitExecDone(2);
    const d1Exec2 = await p85Collect();
    d1ReportB = d1Exec2.executes[1]?.data?.detail?.report_id || "";
    await s.waitFor(`document.getElementById("analysis-report-select")?.value === ${JSON.stringify(d1ReportB)}`, 8000);
    d1BState = await p85PanelState();
    d1AfterB = await p84Snapshot("p85-d1");
    d1BJsonText = await p85Export("d1-b-json", "#analysis-export-json-btn", (f) => f.endsWith(".json"));
    d1BCsvText = await p85Export("d1-b-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));

    await typeInto(s, "#analysis-bandwidth-mhz", "50");
    await click(s, "#analysis-preview-btn");
    d1Flags.p3 = await s.waitFor(
      `(window.__p85PreviewSamples || []).length >= 3 && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成") && (document.getElementById("analysis-preview")?.textContent || "").includes(${JSON.stringify(p85DigestSlice(d1DigestA))})`,
      30000,
    );
    d1RestoreState = await p85PanelState();
    d1AfterRestore = await p84Snapshot("p85-d1");
    d1RestoredJsonText = await p85Export("d1-restored-json", "#analysis-export-json-btn", (f) => f.endsWith(".json"));
    d1RestoredCsvText = await p85Export("d1-restored-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    d1RestoreExportState = await p85PanelState();
    d1Collected = await p85Collect();
    d1ExpsAfter = await p84AllExperimentIds();
    if (!d1Flags.p1 || !d1Flags.e1 || !d1Flags.p2 || !d1Flags.e2 || !d1Flags.p3) {
      throw new Error(`p85-d1 flow did not complete: ${JSON.stringify(d1Flags)}`);
    }
  } finally {
    await p85RestoreFetch();
  }
  const d1Digests = p85PreviewSummary(d1Collected);
  const d1Execs = p85ExecSummary(d1Collected);
  const d1ExecReqs = p85ExecRequests(d1Collected);
  const d1PreviewReqs = p85PreviewRequests(d1Collected);
  const d1AJson = JSON.parse(d1AJsonText);
  const d1BJson = JSON.parse(d1BJsonText);
  const d1RestoredJson = JSON.parse(d1RestoredJsonText);
  const d1ACsvRows = parseCsvRows(d1ACsvText);
  const d1RestoredCsvRows = parseCsvRows(d1RestoredCsvText);
  const d1CsvHeader = d1ACsvRows[0] || [];
  const d1Col = (name) => d1CsvHeader.indexOf(name);
  const d1CsvRow = d1ACsvRows[1] || [];
  const d1CsvFieldsOk = ["detector", "slot", "window", "original", "new", "difference", "new_valid"].every((name) => d1Col(name) >= 0)
    && d1ACsvRows.length >= 2;
  const d1CsvRowChecks = d1CsvFieldsOk ? {
    detector: d1CsvRow[d1Col("detector")],
    slot: Number(d1CsvRow[d1Col("slot")]),
    window: d1CsvRow[d1Col("window")],
    original: d1CsvRow[d1Col("original")],
    new: d1CsvRow[d1Col("new")],
    difference: d1CsvRow[d1Col("difference")],
    new_valid: d1CsvRow[d1Col("new_valid")],
  } : null;
  const d1CsvDistinguishesAB = d1ACsvText !== d1BCsvText;
  const d1CsvRowsEqualRestored = JSON.stringify(d1RestoredCsvRows) === JSON.stringify(d1ACsvRows);
  const d1SameJsonRestored = JSON.stringify(d1RestoredJson) === JSON.stringify(d1AJson);
  const d1ExecRequestsOk = d1ExecReqs.length === 2
    && d1ExecReqs[0].url === d1ExecReqs[1].url
    && Boolean(d1ExecReqs[0].body?.command_id)
    && Boolean(d1ExecReqs[1].body?.command_id)
    && d1ExecReqs[0].body.command_id !== d1ExecReqs[1].body.command_id
    && d1ExecReqs[0].body.change?.patch?.bandwidth_hz === 50000000
    && d1ExecReqs[1].body.change?.patch?.bandwidth_hz === 51000000;
  const d1DigestOk = d1Digests.length === 3
    && d1Digests[0].digest === d1Digests[2].digest
    && d1Digests[0].digest !== d1Digests[1].digest
    && d1Digests.every((item) => item.has_command === false)
    && d1Digests[0].change?.patch?.bandwidth_hz === 50000000
    && d1Digests[1].change?.patch?.bandwidth_hz === 51000000
    && d1Digests[2].change?.patch?.bandwidth_hz === 50000000;
  const d1ReceiptOk = d1Execs.length === 2
    && d1Execs[0].duplicate === false
    && d1Execs[1].duplicate === false
    && Boolean(d1ReportA)
    && Boolean(d1ReportB)
    && d1ReportA !== d1ReportB
    && d1Execs[0].report_id === d1ReportA
    && d1Execs[1].report_id === d1ReportB
    && d1Execs[0].new_experiment_id == null
    && d1Execs[1].new_experiment_id == null;
  const d1CountsOk = d1Before.report_ids.length === 0
    && JSON.stringify(d1AfterA.report_ids) === JSON.stringify([d1ReportA])
    && JSON.stringify(d1AfterB.report_ids) === JSON.stringify([d1ReportA, d1ReportB].sort())
    && JSON.stringify(d1AfterRestore.report_ids) === JSON.stringify([d1ReportA, d1ReportB].sort())
    && JSON.stringify(d1ExpsBefore) === JSON.stringify(d1ExpsAfter)
    && p84CoreEqual(d1Before, d1AfterA)
    && p84CoreEqual(d1Before, d1AfterB)
    && p84CoreEqual(d1Before, d1AfterRestore);
  const d1RestoreOk = d1RestoreState.execute_disabled === true
    && d1RestoreState.notice.includes("本次重算已完成。修改参数并重新预览后可再次执行。")
    && d1RestoreState.report_select === d1ReportA
    && d1RestoreState.preview_text.includes(p85DigestSlice(d1DigestA))
    && d1RestoreExportState.execute_disabled === true
    && d1RestoreExportState.report_select === d1ReportA
    && d1RestoredJson.report_id === d1ReportA
    && d1SameJsonRestored
    && d1RestoredCsvText === d1ACsvText
    && d1CsvRowsEqualRestored
    && JSON.stringify(d1RestoredJson.comparison) === JSON.stringify(d1AJson.comparison);
  const d1CsvOk = d1CsvFieldsOk
    && d1CsvRowChecks.detector === "hd"
    && (d1CsvRowChecks.slot === 4 || d1CsvRowChecks.slot === 5)
    && Boolean(d1CsvRowChecks.window)
    && Boolean(d1CsvRowChecks.original)
    && Boolean(d1CsvRowChecks.new)
    && d1CsvRowChecks.new_valid === "true"
    && (d1CsvDistinguishesAB || (d1AJson.report_id !== d1BJson.report_id));
  check("p85-d1: 50/51 执行后切回 50 仅预览，显示、选择、对比、JSON、CSV 与 A 一致且仅新增两份报告",
    d1Create.valid && d1Create.created && d1Create.done && d1Create.selected && d1Create.contextSynced && d1DetectorReady
      && d1PreviewReqs.length === 3 && d1ExecReqs.length === 2
      && d1DigestOk && d1ExecRequestsOk && d1ReceiptOk && d1CountsOk && d1RestoreOk && d1CsvOk,
    {
      create: d1Create,
      digest_flags: d1Flags,
      previews: d1Digests,
      execute_requests: d1ExecReqs.map((r) => ({ url: r.url, command_id: r.body?.command_id, bandwidth_hz: r.body?.change?.patch?.bandwidth_hz })),
      receipts: d1Execs,
      report_a: d1ReportA,
      report_b: d1ReportB,
      report_sets: {
        before: d1Before.report_ids,
        after_a: d1AfterA?.report_ids,
        after_b: d1AfterB?.report_ids,
        after_restore: d1AfterRestore?.report_ids,
      },
      experiments: { before: d1ExpsBefore.length, after: d1ExpsAfter.length },
      restore_state: d1RestoreState,
      restore_export_state: d1RestoreExportState,
      csv: {
        header: d1CsvHeader,
        row_checks: d1CsvRowChecks,
        a_b_csv_identical: !d1CsvDistinguishesAB,
        a_b_json_ids_differ: d1AJson.report_id !== d1BJson.report_id,
        restored_equals_a: d1RestoredCsvText === d1ACsvText,
        restored_rows_equal: d1CsvRowsEqualRestored,
      },
      parent_core_unchanged: p84CoreEqual(d1Before, d1AfterRestore),
    });
  p85Evidence.d1 = {
    preview_digests: d1Digests.map((item) => item.digest),
    preview_executions: d1Digests.map((item) => item.execution),
    preview_paths: d1PreviewReqs.map((r) => r.url),
    execute_paths: d1ExecReqs.map((r) => r.url),
    execute_count: d1ExecReqs.length,
    command_ids: d1ExecReqs.map((r) => r.body?.command_id),
    same_request_count: d1ExecReqs.length,
    receipts: d1Execs,
    report_id_a: d1ReportA,
    report_id_b: d1ReportB,
    report_ids: {
      before: d1Before.report_ids,
      after_a: d1AfterA?.report_ids,
      after_b: d1AfterB?.report_ids,
      after_restore: d1AfterRestore?.report_ids,
    },
    experiments: { before: d1ExpsBefore.length, after: d1ExpsAfter.length },
    state_a: d1AState,
    state_b: d1BState,
    state_restore: d1RestoreState,
    state_restore_export: d1RestoreExportState,
    restored_json_report_id: d1RestoredJson.report_id,
    restored_json_equals_a: d1SameJsonRestored,
    restored_csv_equals_a: d1RestoredCsvText === d1ACsvText,
    restored_csv_rows_equal: d1CsvRowsEqualRestored,
    csv_header: d1CsvHeader,
    csv_row_checks: d1CsvRowChecks,
    a_b_csv_identical: !d1CsvDistinguishesAB,
    a_b_json_ids_differ: d1AJson.report_id !== d1BJson.report_id,
    parent_core_unchanged: p84CoreEqual(d1Before, d1AfterRestore),
  };

  // --- D2: success then damaged receipt (stream interruption / truncated JSON)
  const p85RunD2 = async (tag, expId, corruptMode) => {
    await p85RestoreFetch();
    stepLabel = `p85-d2-${tag}`;
    const create = await p84CreateExperiment(p84Path, expId);
    const detectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 15000);
    await p85SetReadout();
    const before = await p84Snapshot(expId);
    const expsBefore = await p84AllExperimentIds();
    await p85InstallFetch({ corruptNext: corruptMode });
    let firstState = null;
    let retryState = null;
    let afterState = null;
    let mid = null;
    let after = null;
    let midExps = [];
    let expsAfter = [];
    let collected = null;
    let realCopy = null;
    let flags = {};
    try {
      await click(s, "#analysis-preview-btn");
      const p1 = await p85WaitPreviewDone(1);
      const pre1 = await p85Collect();
      const digestA = pre1.previews[0]?.data?.preview_digest || "";
      await click(s, "#analysis-execute-btn");
      const unconfirmed = await s.waitFor(
        `(window.__p85ExecSamples || []).length >= 1 && (document.getElementById("analysis-notice")?.textContent || "").includes("暂时无法确认重算结果")`,
        60000,
      );
      await sleep(200);
      firstState = await p85PanelState();
      const firstCollected = await p85Collect();
      realCopy = firstCollected.executes[0]?.real_response || null;
      mid = await p84Snapshot(expId);
      midExps = await p84AllExperimentIds();
      await typeInto(s, "#analysis-bandwidth-mhz", "51");
      await click(s, "#analysis-preview-btn");
      const p2 = await p85WaitPreviewDone(2);
      await typeInto(s, "#analysis-bandwidth-mhz", "50");
      await click(s, "#analysis-preview-btn");
      const p3 = await p85WaitPreviewDone(3);
      retryState = await p85PanelState();
      await click(s, "#analysis-execute-btn");
      const done = await p85WaitExecDone(2);
      await sleep(250);
      afterState = await p85PanelState();
      collected = await p85Collect();
      after = await p84Snapshot(expId);
      expsAfter = await p84AllExperimentIds();
      flags = { p1, unconfirmed, p2, p3, done };
      if (!p1 || !unconfirmed || !p2 || !p3 || !done) {
        throw new Error(`p85-d2-${tag} flow did not complete: ${JSON.stringify(flags)}`);
      }
    } finally {
      await p85RestoreFetch();
    }
    const previews = p85PreviewSummary(collected);
    const execs = p85ExecSummary(collected);
    const execReqs = p85ExecRequests(collected);
    const sameCommand = execReqs.length === 2
      && Boolean(execReqs[0].body?.command_id)
      && execReqs[0].body.command_id === execReqs[1].body.command_id;
    const sameBody = execReqs.length === 2
      && execReqs[0].url === execReqs[1].url
      && JSON.stringify(canonP82(execReqs[0].body)) === JSON.stringify(canonP82(execReqs[1].body));
    const realReportId = realCopy?.data?.detail?.report_id || null;
    const ok = create.valid && create.created && create.done && create.selected && create.contextSynced && detectorReady
      && previews.length === 3
      && previews[0].digest === previews[2].digest
      && previews[0].digest !== previews[1].digest
      && previews.every((item) => item.has_command === false)
      && execReqs.length === 2 && execs.length === 2
      && sameCommand && sameBody
      && realCopy?.status === 200
      && Boolean(realReportId)
      && realCopy.data.duplicate === false
      && execs[0].duplicate === false
      && execs[1].duplicate === true
      && execs[0].report_id === realReportId
      && execs[1].report_id === realReportId
      && firstState.execute_disabled === false
      && firstState.notice.includes("暂时无法确认重算结果")
      && !firstState.notice.includes("本次重算已完成")
      && retryState.execute_disabled === false
      && afterState.execute_disabled === true
      && afterState.notice.includes("本次重算已完成")
      && before.report_ids.length === 0
      && mid.report_ids.length === 1
      && mid.report_ids[0] === realReportId
      && after.report_ids.length === 1
      && after.report_ids[0] === realReportId
      && JSON.stringify(expsBefore) === JSON.stringify(midExps)
      && JSON.stringify(expsBefore) === JSON.stringify(expsAfter)
      && p84CoreEqual(before, mid)
      && p84CoreEqual(before, after);
    check(`p85-d2-${tag}: 200 回执损坏不改写完成状态，保留原号手动重试只新增一份报告`,
      ok,
      {
        corrupt_mode: corruptMode,
        flags,
        previews: previews.map((item) => ({ digest: item.digest, bandwidth_hz: item.change?.patch?.bandwidth_hz, has_command: item.has_command })),
        requests: execReqs.map((r) => ({ url: r.url, command_id: r.body?.command_id })),
        receipts: execs,
        real_copy: realCopy ? { status: realCopy.status, duplicate: realCopy.data?.duplicate, report_id: realReportId } : null,
        first_state: firstState,
        retry_state: retryState,
        after_state: afterState,
        reports: { before: before.report_ids, mid: mid?.report_ids, after: after?.report_ids },
        experiments: { before: expsBefore.length, mid: midExps.length, after: expsAfter.length },
      });
    return {
      corrupt_mode: corruptMode,
      create,
      detector_ready: detectorReady,
      preview_digests: previews.map((item) => item.digest),
      preview_bandwidth_hz: previews.map((item) => item.change?.patch?.bandwidth_hz),
      preview_has_command: previews.map((item) => item.has_command),
      execute_paths: execReqs.map((r) => r.url),
      execute_command_ids: execReqs.map((r) => r.body?.command_id),
      same_command: sameCommand,
      same_body: sameBody,
      real_response_copy: realCopy ? {
        status: realCopy.status,
        duplicate: realCopy.data?.duplicate,
        report_id: realReportId,
        command_id: realCopy.data?.command_id,
      } : null,
      receipts: execs,
      first_state: firstState,
      retry_state: retryState,
      after_state: afterState,
      before_report_ids: before.report_ids,
      mid_report_ids: mid?.report_ids,
      after_report_ids: after?.report_ids,
      before_experiments: expsBefore.length,
      mid_experiments: midExps.length,
      after_experiments: expsAfter.length,
      parent_core_unchanged: p84CoreEqual(before, after),
      mid_parent_core_unchanged: p84CoreEqual(before, mid),
    };
  };
  p85Evidence.d2.stream = await p85RunD2("stream", "p85-d2-stream", "stream");
  p85Evidence.d2.truncate = await p85RunD2("truncate", "p85-d2-trunc", "truncate");
  const d2StreamAfter = await p84Snapshot("p85-d2-stream");
  const d2TruncAfter = await p84Snapshot("p85-d2-trunc");

  // --- D3: explicit rejection intercepted before server, manual retry only -
  stepLabel = "p85-d3";
  await p85RestoreFetch();
  const d3Create = await p84CreateExperiment(p84Path, "p85-d3");
  const d3DetectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 15000);
  await p85SetReadout();
  const d3Before = await p84Snapshot("p85-d3");
  const d3ExpsBefore = await p84AllExperimentIds();
  await p85InstallFetch({
    rejectNext: {
      status: 409,
      data: { detail: { code: "command_conflict", message: "simulated command conflict before server" } },
    },
  });
  let d3Collected = null;
  let d3RejectedState = null;
  let d3RepreviewState = null;
  let d3AfterState = null;
  let d3Mid = null;
  let d3After = null;
  let d3MidExps = [];
  let d3AfterExps = [];
  let d3ExecReqsAfterReject = [];
  let d3ExecReqsAfterRepreview = [];
  try {
    await click(s, "#analysis-preview-btn");
    const p1 = await p85WaitPreviewDone(1);
    await click(s, "#analysis-execute-btn");
    const rejectShown = await s.waitFor(
      `(window.__p85ExecSamples || []).length >= 1 && (document.getElementById("analysis-notice")?.textContent || "").includes("command_conflict") && (document.getElementById("analysis-notice")?.textContent || "").includes("重新预览")`,
      60000,
    );
    await sleep(200);
    d3RejectedState = await p85PanelState();
    const afterReject = await p85Collect();
    d3ExecReqsAfterReject = p85ExecRequests(afterReject);
    // Repeated clicks on the refused request must not send another attempt.
    await s.eval(`(() => {
      const btn = document.getElementById("analysis-execute-btn");
      if (btn) {
        btn.dispatchEvent(new MouseEvent("click", { bubbles: true }));
        btn.click();
        btn.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      }
      return true;
    })()`);
    await sleep(250);
    const afterRepeats = await p85Collect();
    const repeatsExecReqs = p85ExecRequests(afterRepeats);
    d3Mid = await p84Snapshot("p85-d3");
    d3MidExps = await p84AllExperimentIds();
    // Successful re-preview enables execute but never sends by itself.
    await click(s, "#analysis-preview-btn");
    const repreview = await p85WaitPreviewDone(2);
    await sleep(300);
    d3RepreviewState = await p85PanelState();
    const afterRepreview = await p85Collect();
    d3ExecReqsAfterRepreview = p85ExecRequests(afterRepreview);
    // User clicks once: one real server write with a fresh command id.
    await click(s, "#analysis-execute-btn");
    const done = await p85WaitExecDone(2);
    await sleep(250);
    d3AfterState = await p85PanelState();
    d3Collected = await p85Collect();
    d3After = await p84Snapshot("p85-d3");
    d3AfterExps = await p84AllExperimentIds();
    if (!p1 || !rejectShown || !repreview || !done) {
      throw new Error(`p85-d3 flow did not complete: ${JSON.stringify({ p1, rejectShown, repreview, done })}`);
    }
    if (repeatsExecReqs.length !== 1) {
      throw new Error(`p85-d3 repeated clicks sent: ${repeatsExecReqs.length}`);
    }
    if (d3ExecReqsAfterRepreview.length !== 1) {
      throw new Error(`p85-d3 re-preview auto-sent: ${d3ExecReqsAfterRepreview.length}`);
    }
  } finally {
    await p85RestoreFetch();
  }
  {
    const d3Execs = p85ExecSummary(d3Collected);
    const d3ExecReqs = p85ExecRequests(d3Collected);
    const d3Previews = p85PreviewSummary(d3Collected);
    const firstAttempt = d3ExecReqs[0];
    const realAttempt = d3ExecReqs[1];
    const realReportId = d3Execs[1]?.report_id || "";
    const d3Ok = d3Create.valid && d3Create.created && d3Create.done && d3Create.selected && d3Create.contextSynced && d3DetectorReady
      && d3Previews.length === 2
      && d3ExecReqsAfterReject.length === 1
      && d3ExecReqsAfterReject[0].simulated === true
      && d3ExecReqs.length === 2
      && d3ExecReqsAfterRepreview.length === 1
      && d3Execs.length === 2
      && d3Execs[0].simulated === true
      && d3Execs[0].status === 409
      && d3Execs[1].simulated === false
      && d3Execs[1].duplicate === false
      && d3Execs[1].receipt_status === "completed"
      && Boolean(realReportId)
      && firstAttempt.body?.command_id !== realAttempt.body?.command_id
      && firstAttempt.simulated === true
      && realAttempt.simulated === false
      && d3RejectedState.execute_disabled === true
      && d3RejectedState.notice.includes("command_conflict")
      && d3RejectedState.notice.includes("重新预览")
      && d3RepreviewState.execute_disabled === false
      && d3AfterState.execute_disabled === true
      && d3Before.report_ids.length === 0
      && d3Mid.report_ids.length === 0
      && d3After.report_ids.length === 1
      && d3After.report_ids[0] === realReportId
      && JSON.stringify(d3ExpsBefore) === JSON.stringify(d3MidExps)
      && JSON.stringify(d3ExpsBefore) === JSON.stringify(d3AfterExps)
      && p84CoreEqual(d3Before, d3Mid)
      && p84CoreEqual(d3Before, d3After);
    check("p85-d3: 模拟 409 后禁用且不发请求，重新预览不自动执行，手动点击才写入一次",
      d3Ok,
      {
        previews: d3Previews.map((item) => ({ digest: item.digest, has_command: item.has_command })),
        attempts: d3ExecReqs.map((r) => ({ url: r.url, command_id: r.body?.command_id, simulated: r.simulated })),
        receipts: d3Execs,
        rejected_state: d3RejectedState,
        repreview_state: d3RepreviewState,
        after_state: d3AfterState,
        reports: { before: d3Before.report_ids, mid: d3Mid?.report_ids, after: d3After?.report_ids },
        experiments: { before: d3ExpsBefore.length, mid: d3MidExps.length, after: d3AfterExps.length },
      });
    p85Evidence.d3 = {
      preview_digests: d3Previews.map((item) => item.digest),
      preview_has_command: d3Previews.map((item) => item.has_command),
      page_execute_attempts: d3ExecReqs.length,
      simulated_attempts: d3ExecReqs.filter((r) => r.simulated).length,
      real_server_execute_requests: d3ExecReqs.filter((r) => !r.simulated).length,
      attempts_detail: d3ExecReqs.map((r) => ({
        url: r.url,
        command_id: r.body?.command_id,
        simulated: r.simulated,
      })),
      attempts_after_rejected: d3ExecReqsAfterReject.length,
      attempts_after_repreeview: d3ExecReqsAfterRepreview.length,
      receipts: d3Execs,
      rejected_state: d3RejectedState,
      repreview_state: d3RepreviewState,
      after_state: d3AfterState,
      before_report_ids: d3Before.report_ids,
      mid_report_ids: d3Mid?.report_ids,
      after_report_ids: d3After?.report_ids,
      before_experiments: d3ExpsBefore.length,
      mid_experiments: d3MidExps.length,
      after_experiments: d3AfterExps.length,
      server_writes: d3After.report_ids.length - d3Before.report_ids.length,
      parent_core_unchanged: p84CoreEqual(d3Before, d3After),
    };
  }

  // --- D4: dual-chain window 10 -> 11 -> 10 ns, restore first report -------
  stepLabel = "p85-d4";
  await p85RestoreFetch();
  const d4Create = await p84CreateExperiment(dualPath, "p85-d4");
  const d4DetectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd2")`, 15000);
  await selectValue(s, "#analysis-detector-select", "hd2");
  await typeInto(s, "#analysis-slot-start", "2");
  await typeInto(s, "#analysis-slot-stop", "4");
  await selectValue(s, "#analysis-change-kind", "window");
  await typeInto(s, "#analysis-window-name-0", "shared");
  await typeInto(s, "#analysis-window-start-0", "10");
  await typeInto(s, "#analysis-window-stop-0", "30");
  const d4Before = await p84Snapshot("p85-d4");
  const d4ExpsBefore = await p84AllExperimentIds();
  await p85InstallFetch({});
  let d4Collected = null;
  let d4After1 = null;
  let d4After2 = null;
  let d4AfterRestore = null;
  let d4RestoreState = null;
  let d4ChildTitle = "";
  let d4OpenState = { experimentSelect: "", engNotice: "" };
  let d4RestoredJson = null;
  let d4ExpsAfter1 = [];
  let d4ExpsAfter2 = [];
  let d4ExpsAfter = [];
  let d4Report1 = "";
  let d4Report2 = "";
  let d4Derived1 = "";
  let d4Derived2 = "";
  let d4Flags = { p1: false, e1: false, p2: false, e2: false, p3: false };
  try {
    await click(s, "#analysis-preview-btn");
    d4Flags.p1 = await s.waitFor(
      `(window.__p85PreviewSamples || []).length >= 1 && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成") && (document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window")`,
      30000,
    );
    const pre1 = await p85Collect();
    const digestA = pre1.previews[0]?.data?.preview_digest || "";
    await click(s, "#analysis-execute-btn");
    d4Flags.e1 = await p85WaitExecDone(1);
    const exec1 = await p85Collect();
    d4Report1 = exec1.executes[0]?.data?.detail?.report_id || "";
    d4Derived1 = exec1.executes[0]?.data?.detail?.new_experiment_id || "";
    await sleep(250);
    d4After1 = await p84Snapshot("p85-d4");
    d4ExpsAfter1 = await p84AllExperimentIds();

    await typeInto(s, "#analysis-window-start-0", "11");
    await click(s, "#analysis-preview-btn");
    d4Flags.p2 = await p85WaitPreviewDone(2);
    await click(s, "#analysis-execute-btn");
    d4Flags.e2 = await p85WaitExecDone(2);
    const exec2 = await p85Collect();
    d4Report2 = exec2.executes[1]?.data?.detail?.report_id || "";
    d4Derived2 = exec2.executes[1]?.data?.detail?.new_experiment_id || "";
    await sleep(250);
    d4After2 = await p84Snapshot("p85-d4");
    d4ExpsAfter2 = await p84AllExperimentIds();

    await typeInto(s, "#analysis-window-start-0", "10");
    await click(s, "#analysis-preview-btn");
    d4Flags.p3 = await s.waitFor(
      `(window.__p85PreviewSamples || []).length >= 3 && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成") && (document.getElementById("analysis-preview")?.textContent || "").includes(${JSON.stringify(p85DigestSlice(digestA))})`,
      30000,
    );
    d4RestoreState = await p85PanelState();
    d4ChildTitle = d4RestoreState.child_title;
    d4AfterRestore = await p84Snapshot("p85-d4");
    const d4RestoredJsonText = await p85Export("d4-restored-json", "#analysis-export-json-btn", (f) => f.endsWith(".json"));
    d4RestoredJson = JSON.parse(d4RestoredJsonText);
    const childVisible = await s.eval(`!Boolean(document.getElementById("analysis-open-child-btn")?.hidden)`);
    if (childVisible) {
      await click(s, "#analysis-open-child-btn");
      await s.waitFor(
        `(document.getElementById("exp-status")?.textContent || "").includes(${JSON.stringify(`实验 ${d4Derived1} `)}) && (document.getElementById("eng-notice")?.textContent || "").includes("已切换到新实验")`,
        15000,
      );
      d4OpenState = await s.eval(`({
        experimentSelect: document.getElementById("experiment-select")?.value || "",
        expStatus: document.getElementById("exp-status")?.textContent || "",
        engNotice: document.getElementById("eng-notice")?.textContent || "",
      })`);
    }
    d4Collected = await p85Collect();
    d4ExpsAfter = await p84AllExperimentIds();
    if (!d4Flags.p1 || !d4Flags.e1 || !d4Flags.p2 || !d4Flags.e2 || !d4Flags.p3) {
      throw new Error(`p85-d4 flow did not complete: ${JSON.stringify(d4Flags)}`);
    }
  } finally {
    await p85RestoreFetch();
  }
  {
    const d4Digests = p85PreviewSummary(d4Collected);
    const d4Execs = p85ExecSummary(d4Collected);
    const d4ExecReqs = p85ExecRequests(d4Collected);
    const d4PreviewReqs = p85PreviewRequests(d4Collected);
    const d4WindowStarts = d4Digests.map((item) => {
      const win = (item.change?.windows || []).find((w) => w.name === "shared") || (item.change?.windows || [])[0];
      return win?.start_s ?? null;
    });
    const d4NewExps1 = d4ExpsAfter1.filter((id) => !d4ExpsBefore.includes(id));
    const d4NewExps2 = d4ExpsAfter2.filter((id) => !d4ExpsBefore.includes(id));
    const d4NewExpsAfter = d4ExpsAfter.filter((id) => !d4ExpsBefore.includes(id));
    const d4NewReports1 = d4After1.report_ids.filter((id) => !d4Before.report_ids.includes(id));
    const d4NewReports2 = d4After2.report_ids.filter((id) => !d4Before.report_ids.includes(id));
    const d4NewReportsAfter = d4AfterRestore.report_ids.filter((id) => !d4Before.report_ids.includes(id));
    const d4FeedbackOk = d4Digests.length === 3
      && d4Digests.every((item) => item.execution === "feedback_resim")
      && d4Digests.every((item) => item.has_command === false)
      && d4Digests[0].digest === d4Digests[2].digest
      && d4Digests[0].digest !== d4Digests[1].digest
      && d4Digests.every((item) => item.change?.kind === "window" && item.change?.channel === "hd2")
      && nearP82(d4WindowStarts[0], 10e-9, 1e-18)
      && nearP82(d4WindowStarts[1], 11e-9, 1e-18)
      && nearP82(d4WindowStarts[2], 10e-9, 1e-18);
    const d4ReceiptOk = d4Execs.length === 2
      && d4Execs[0].duplicate === false
      && d4Execs[1].duplicate === false
      && d4Execs[0].execution === "feedback_resim"
      && d4Execs[1].execution === "feedback_resim"
      && Boolean(d4Report1) && Boolean(d4Report2) && d4Report1 !== d4Report2
      && Boolean(d4Derived1) && Boolean(d4Derived2) && d4Derived1 !== d4Derived2
      && d4Execs[0].report_id === d4Report1
      && d4Execs[1].report_id === d4Report2
      && d4Execs[0].new_experiment_id === d4Derived1
      && d4Execs[1].new_experiment_id === d4Derived2;
    const d4CountsOk = d4Before.report_ids.length === 0
      && d4NewReports1.length === 1 && d4NewReports1[0] === d4Report1
      && d4NewReports2.length === 2
      && d4NewReports2.includes(d4Report1) && d4NewReports2.includes(d4Report2)
      && JSON.stringify(d4NewReportsAfter.sort()) === JSON.stringify(d4NewReports2.sort())
      && d4NewExps1.length === 1 && d4NewExps1[0] === d4Derived1
      && d4NewExps2.length === 2
      && d4NewExps2.includes(d4Derived1) && d4NewExps2.includes(d4Derived2)
      && JSON.stringify([...d4NewExpsAfter].sort()) === JSON.stringify([...d4NewExps2].sort())
      && p84CoreEqual(d4Before, d4After1)
      && p84CoreEqual(d4Before, d4After2)
      && p84CoreEqual(d4Before, d4AfterRestore);
    const exportedWindow = (d4RestoredJson?.recompute_request?.windows || [])[0] || null;
    const d4RestoreOk = d4RestoreState.execute_disabled === true
      && d4RestoreState.notice.includes("本次重算已完成。修改参数并重新预览后可再次执行。")
      && d4RestoreState.report_select === d4Report1
      && d4RestoreState.child_hidden === false
      && d4ChildTitle.includes(d4Derived1)
      && d4RestoredJson?.report_id === d4Report1
      && Boolean(exportedWindow)
      && nearP82(exportedWindow.start_s, 10e-9, 1e-18)
      && nearP82(exportedWindow.stop_s, 30e-9, 1e-18)
      && d4OpenState.experimentSelect === d4Derived1
      && d4OpenState.expStatus.includes(`实验 ${d4Derived1} `)
      && d4OpenState.engNotice.includes("已切换到新实验")
      && d4OpenState.engNotice.includes(d4Derived1);
    check("p85-d4: 双链 10/11/10 ns 两次 feedback_resim 新增两个派生实验两份报告，回到 10 ns 导出并打开第一份",
      d4Create.valid && d4Create.created && d4Create.done && d4Create.selected && d4Create.contextSynced && d4DetectorReady
        && d4PreviewReqs.length === 3 && d4ExecReqs.length === 2
        && d4FeedbackOk && d4ReceiptOk && d4CountsOk && d4RestoreOk,
      {
        flags: d4Flags,
        previews: d4Digests.map((item) => ({ digest: item.digest, execution: item.execution, has_command: item.has_command })),
        window_starts_ns: d4WindowStarts.map((v) => (v === null ? null : Number((v * 1e9).toFixed(6)))),
        requests: d4ExecReqs.map((r) => ({ url: r.url, command_id: r.body?.command_id })),
        receipts: d4Execs,
        report_ids: { before: d4Before.report_ids, after1: d4After1?.report_ids, after2: d4After2?.report_ids, after_restore: d4AfterRestore?.report_ids },
        new_experiments: { after1: d4NewExps1, after2: d4NewExps2, after_restore: d4NewExpsAfter },
        restore_state: d4RestoreState,
        restored_export_report_id: d4RestoredJson?.report_id,
        restored_export_window_start_ns: exportedWindow ? Number((exportedWindow.start_s * 1e9).toFixed(6)) : null,
        open_child: d4OpenState,
      });
    p85Evidence.d4 = {
      preview_digests: d4Digests.map((item) => item.digest),
      preview_executions: d4Digests.map((item) => item.execution),
      preview_has_command: d4Digests.map((item) => item.has_command),
      preview_window_starts_ns: d4WindowStarts.map((v) => (v === null ? null : Number((v * 1e9).toFixed(6)))),
      preview_paths: d4PreviewReqs.map((r) => r.url),
      execute_paths: d4ExecReqs.map((r) => r.url),
      execute_count: d4ExecReqs.length,
      command_ids: d4ExecReqs.map((r) => r.body?.command_id),
      receipts: d4Execs,
      report_id_first: d4Report1,
      report_id_second: d4Report2,
      derived_experiment_first: d4Derived1,
      derived_experiment_second: d4Derived2,
      before_report_ids: d4Before.report_ids,
      after1_report_ids: d4After1?.report_ids,
      after2_report_ids: d4After2?.report_ids,
      after_restore_report_ids: d4AfterRestore?.report_ids,
      new_experiments_after1: d4NewExps1,
      new_experiments_after2: d4NewExps2,
      new_experiments_after_restore: d4NewExpsAfter,
      before_experiments: d4ExpsBefore.length,
      after_experiments: d4ExpsAfter.length,
      restore_state: d4RestoreState,
      open_child_title: d4ChildTitle,
      open_child: d4OpenState,
      restored_export_report_id: d4RestoredJson?.report_id,
      restored_export_window: exportedWindow ? {
        name: exportedWindow.name,
        start_ns: Number((exportedWindow.start_s * 1e9).toFixed(6)),
        stop_ns: Number((exportedWindow.stop_s * 1e9).toFixed(6)),
      } : null,
      parent_core_unchanged: p84CoreEqual(d4Before, d4AfterRestore),
      p84_dual_lost_reply: {
        derived_mid: p84Evidence.dual?.derived_mid || [],
        derived_after: p84Evidence.dual?.derived_after || [],
        execute_count: p84Evidence.dual?.execute_count ?? null,
      },
    };
  }

  // --- Reopen the isolated SQLite database for all P8.5 experiments --------
  stepLabel = "p85-reopen";
  await p85RestoreFetch();
  const p85HashReports = async (expId) => {
    const snap = await p84Snapshot(expId);
    const hashes = {};
    for (const rid of snap.report_ids) {
      const resp = await serverGet(`/network/experiments/${expId}/branches/main/recompute/reports/${rid}`);
      const report = resp.body?.report ?? null;
      if (resp.status !== 200 || resp.body?.experiment_id !== expId || resp.body?.report_id !== rid
        || report?.report_id !== rid || !Array.isArray(report.rows)) {
        throw new Error(`Invalid saved report: ${expId}/${rid} (HTTP ${resp.status})`);
      }
      hashes[rid] = crypto.createHash("sha256").update(JSON.stringify(report)).digest("hex");
    }
    return hashes;
  };
  const p85DerivedProvenance = async (ids) => {
    const out = {};
    for (const id of ids) {
      const resp = await serverGet(`/network/experiments/${id}`);
      const meta = resp.body?.metadata || {};
      if (resp.status !== 200 || resp.body?.experiment_id !== id || !meta.source_command_id
        || !meta.parent?.experiment_id || !meta.parent.commit_id) {
        throw new Error(`Missing derived experiment provenance: ${id} (HTTP ${resp.status})`);
      }
      out[id] = {
        source_command_id: meta.source_command_id ?? null,
        request_digest: meta.request_digest ?? null,
        preview_digest: meta.preview_digest ?? null,
        parent: meta.parent ?? null,
        recompute_category: meta.recompute_category ?? null,
        recompute_execution: meta.recompute_execution ?? null,
      };
    }
    return out;
  };
  const d3AfterFinal = await p84Snapshot("p85-d3");
  const d4AfterFinal = await p84Snapshot("p85-d4");
  const p85Snapshots = {
    "p85-d1": d1AfterRestore,
    "p85-d2-stream": d2StreamAfter,
    "p85-d2-trunc": d2TruncAfter,
    "p85-d3": d3AfterFinal,
    "p85-d4": d4AfterFinal,
  };
  const p85HashesBefore = {};
  for (const expId of Object.keys(p85Snapshots)) p85HashesBefore[expId] = await p85HashReports(expId);
  const p85DerivedBefore = await p85DerivedProvenance([d4Derived1, d4Derived2]);
  const p85AllExpsBefore = await p84AllExperimentIds();
  await s.send("Page.navigate", { url: "about:blank" });
  try { server.kill(); } catch { /* ignore */ }
  await sleep(500);
  server = spawnServer();
  await waitHttp(`${BASE}/health`);
  const p85AllExpsAfter = await p84AllExperimentIds();
  const p85ReopenExpsOk = JSON.stringify(p85AllExpsAfter) === JSON.stringify(p85AllExpsBefore);
  for (const expId of Object.keys(p85Snapshots)) {
    const reopened = await p84Snapshot(expId);
    const before = p85Snapshots[expId];
    const reopenedHashes = await p85HashReports(expId);
    const hashesEqual = Object.keys(p85HashesBefore[expId]).length > 0
      && JSON.stringify(Object.entries(reopenedHashes).sort()) === JSON.stringify(Object.entries(p85HashesBefore[expId]).sort());
    p85Evidence.reopen[expId] = {
      core_unchanged: p84CoreEqual(before, reopened),
      reports_equal: JSON.stringify(before.report_ids) === JSON.stringify(reopened.report_ids),
      report_ids: reopened.report_ids,
      report_hashes_before: p85HashesBefore[expId],
      report_hashes_after: reopenedHashes,
      report_hashes_equal: hashesEqual,
      commit_id: reopened.commit_id,
      version: reopened.version,
    };
  }
  const p85DerivedAfter = await p85DerivedProvenance([d4Derived1, d4Derived2]);
  p85Evidence.reopen.derived = {
    before: p85DerivedBefore,
    after: p85DerivedAfter,
    provenance_equal: JSON.stringify(p85DerivedBefore) === JSON.stringify(p85DerivedAfter),
  };
  const p85ReopenOk = p85ReopenExpsOk
    && Object.values(p85Evidence.reopen)
      .filter((item) => item && typeof item === "object" && "core_unchanged" in item)
      .every((item) => item.core_unchanged && item.reports_equal && item.report_hashes_equal)
    && p85Evidence.reopen.derived.provenance_equal;
  check("p85-reopen: 关库重开后 P8.5 实验与报告 ID、逐份报告内容与派生实验来源一致",
    p85ReopenOk,
    {
      experiments_equal: p85ReopenExpsOk,
      experiments: p85AllExpsAfter.length,
      details: p85Evidence.reopen,
    });
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);

  // 10. P8.6: result source switching (delayed list, failed execute, offline
  // and history sources, cross-source late responses). New experiments use
  // p86-* ids and evidence.p86 so P8.3-P8.5 counts stay untouched.
  stepLabel = "p86-setup";
  const p86Evidence = { d1: {}, d2: {}, d3: {}, d4: {}, d5: {}, reopen: {}, screenshots: {} };
  evidence.p86 = p86Evidence;
  const p86RestoreFetch = () => s.eval(`(() => {
    if (typeof window.__p86ReleaseList === "function") {
      const fn = window.__p86ReleaseList;
      window.__p86ReleaseList = null;
      try { fn(); } catch { /* ignore */ }
    }
    if (typeof window.__p86ReleaseReport === "function") {
      const fn = window.__p86ReleaseReport;
      window.__p86ReleaseReport = null;
      try { fn(); } catch { /* ignore */ }
    }
    if (window.__p86OrigFetch) {
      window.fetch = window.__p86OrigFetch;
      delete window.__p86OrigFetch;
    }
    return true;
  })()`);
  const p86InstallFetch = async (opts = {}) => {
    await p85Front(`p86-install:${stepLabel}`);
    return s.eval(`(() => {
      if (typeof window.__p86ReleaseList === "function") {
        const fn = window.__p86ReleaseList;
        window.__p86ReleaseList = null;
        try { fn(); } catch { /* ignore */ }
      }
      if (typeof window.__p86ReleaseReport === "function") {
        const fn = window.__p86ReleaseReport;
        window.__p86ReleaseReport = null;
        try { fn(); } catch { /* ignore */ }
      }
      if (window.__p86OrigFetch) {
        window.fetch = window.__p86OrigFetch;
        delete window.__p86OrigFetch;
      }
      window.__p86OrigFetch = window.fetch;
      window.__p86Requests = [];
      window.__p86Preview = [];
      window.__p86Execute = [];
      window.__p86Analysis = [];
      window.__p86List = [];
      window.__p86Report = [];
      window.__p85PreviewSamples = window.__p86Preview;
      window.__p85ExecSamples = window.__p86Execute;
      window.__p86ReportHandled = 0;
      window.__p86ListHandled = 0;
      window.__p86ReleaseList = null;
      window.__p86ReleaseReport = null;
      window.__p86State = {
        corruptNextExecute: ${JSON.stringify(opts.corruptNextExecute || null)},
        rejectNextExecute: ${JSON.stringify(opts.rejectNextExecute || null)},
        holdListNext: ${opts.holdListNext ? "true" : "false"},
        holdReportId: ${JSON.stringify(opts.holdReportId || null)},
        failListNext: ${opts.failListNext ? "true" : "false"},
      };
      window.fetch = (...args) => {
        const url = String(args[0] || "");
        const reqOpts = args[1] || {};
        const method = String(reqOpts.method || "GET").toUpperCase();
        const isPreview = method === "POST" && url.includes("/recompute/preview");
        const isExecute = method === "POST" && url.includes("/recompute/execute");
        const isAnalysis = method === "POST" && url.includes("/analysis/windows");
        const isReportGet = method === "GET" && /\\/recompute\\/reports\\/[^?]+$/.test(url);
        const isListGet = method === "GET" && /\\/recompute\\/reports$/.test(url.split("?")[0]);
        if (!isPreview && !isExecute && !isAnalysis && !isReportGet && !isListGet) {
          return window.__p86OrigFetch(...args);
        }
        let body = null;
        try { body = reqOpts.body ? JSON.parse(reqOpts.body) : null; } catch { body = null; }
        const kind = isPreview ? "preview" : isExecute ? "execute"
          : isAnalysis ? "analysis" : isReportGet ? "report_get" : "list_get";
        const reqEntry = { url, method, kind, body, simulated: false };
        window.__p86Requests.push(reqEntry);
        return (async () => {
          if (isExecute && window.__p86State.rejectNextExecute) {
            const sim = window.__p86State.rejectNextExecute;
            window.__p86State.rejectNextExecute = null;
            reqEntry.simulated = true;
            window.__p86Execute.push({
              url, status: sim.status, body, data: sim.data, simulated: true, real_response: null,
            });
            return new Response(JSON.stringify(sim.data), {
              status: sim.status,
              statusText: "Conflict",
              headers: { "Content-Type": "application/json" },
            });
          }
          if (isListGet && window.__p86State.failListNext) {
            window.__p86State.failListNext = false;
            reqEntry.simulated = true;
            const data = { detail: { code: "storage_failure", message: "simulated list failure" } };
            window.__p86List.push({ url, status: 503, data, simulated: true });
            setTimeout(() => { window.__p86ListHandled += 1; }, 0);
            return new Response(JSON.stringify(data), {
              status: 503,
              statusText: "Service Unavailable",
              headers: { "Content-Type": "application/json" },
            });
          }
          if (isListGet && window.__p86State.holdListNext) {
            window.__p86State.holdListNext = false;
            await new Promise((resolve) => { window.__p86ReleaseList = resolve; });
          }
          if (
            isReportGet
            && window.__p86State.holdReportId
            && url.includes("/recompute/reports/" + encodeURIComponent(window.__p86State.holdReportId))
          ) {
            window.__p86State.holdReportId = null;
            await new Promise((resolve) => { window.__p86ReleaseReport = resolve; });
          }
          const response = await window.__p86OrigFetch(...args);
          let text = "";
          try { text = await response.text(); } catch { text = ""; }
          let data = null;
          try { data = JSON.parse(text); } catch { data = null; }
          if (isPreview) {
            window.__p86Preview.push({ url, status: response.status, body, data });
            return new Response(text, {
              status: response.status,
              statusText: response.statusText,
              headers: response.headers,
            });
          }
          if (isExecute) {
            const sample = {
              url,
              status: response.status,
              body,
              data,
              simulated: false,
              delivered_empty: false,
              real_response: { status: response.status, text_length: text.length, data },
            };
            window.__p86Execute.push(sample);
            const corrupt = window.__p86State.corruptNextExecute;
            if (corrupt) {
              window.__p86State.corruptNextExecute = null;
              if (corrupt === "empty_body") {
                sample.delivered_empty = true;
                sample.delivered_status = response.status;
                return new Response("", {
                  status: response.status,
                  statusText: response.statusText,
                  headers: { "Content-Type": "application/json" },
                });
              }
            }
            return new Response(text, {
              status: response.status,
              statusText: response.statusText,
              headers: response.headers,
            });
          }
          if (isAnalysis) {
            window.__p86Analysis.push({ url, status: response.status, body, data });
            return new Response(text, {
              status: response.status,
              statusText: response.statusText,
              headers: response.headers,
            });
          }
          if (isListGet) {
            window.__p86List.push({ url, status: response.status, body, data, simulated: false });
            setTimeout(() => { window.__p86ListHandled += 1; }, 0);
            return new Response(text, {
              status: response.status,
              statusText: response.statusText,
              headers: response.headers,
            });
          }
          window.__p86Report.push({ url, status: response.status, data });
          setTimeout(() => { window.__p86ReportHandled += 1; }, 0);
          return new Response(text, {
            status: response.status,
            statusText: response.statusText,
            headers: response.headers,
          });
        })();
      };
      return true;
    })()`);
  };
  const p86Collect = () => s.eval(`({
    requests: window.__p86Requests || [],
    previews: window.__p86Preview || [],
    executes: window.__p86Execute || [],
    analysis: window.__p86Analysis || [],
    lists: window.__p86List || [],
    reports: window.__p86Report || [],
    list_handled: window.__p86ListHandled || 0,
    report_handled: window.__p86ReportHandled || 0,
  })`);
  const p86PanelState = () => s.eval(`(() => {
    const tableRows = [...document.querySelectorAll("#analysis-table tbody tr")]
      .map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
    return {
      notice: document.getElementById("analysis-notice")?.textContent || "",
      result_source_text: document.getElementById("analysis-result-source")?.textContent || "",
      result_source: document.getElementById("analysis-result-source")?.dataset?.source || "",
      result_report_id: document.getElementById("analysis-result-source")?.dataset?.reportId || "",
      result_previous: document.getElementById("analysis-result-source")?.dataset?.previous || "",
      report_select: document.getElementById("analysis-report-select")?.value || "",
      report_options: [...document.querySelectorAll("#analysis-report-select option")].map((o) => o.value),
      summary_text: document.getElementById("analysis-summary")?.textContent || "",
      table_text: document.getElementById("analysis-table")?.textContent || "",
      table_rows: tableRows,
      compare_summary: document.getElementById("analysis-compare-summary")?.textContent || "",
      compare_rows: [...document.querySelectorAll("#analysis-compare-table tbody tr")]
        .map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent)),
      preview_text: document.getElementById("analysis-preview")?.textContent || "",
      execute_disabled: Boolean(document.getElementById("analysis-execute-btn")?.disabled),
      execute_title: document.getElementById("analysis-execute-btn")?.title || "",
      export_json_disabled: Boolean(document.getElementById("analysis-export-json-btn")?.disabled),
      export_csv_disabled: Boolean(document.getElementById("analysis-export-csv-btn")?.disabled),
      original_disabled: Boolean(document.getElementById("analysis-original-btn")?.disabled),
      child_hidden: Boolean(document.getElementById("analysis-open-child-btn")?.hidden),
      child_disabled: Boolean(document.getElementById("analysis-open-child-btn")?.disabled),
      child_title: document.getElementById("analysis-open-child-btn")?.title || "",
      timeline_generated_from: document.getElementById("analysis-timeline-section")?.dataset?.generatedFrom || "",
      timeline_summary: document.getElementById("analysis-timeline-summary")?.textContent || "",
    };
  })()`);
  const p86Export = async (tag, selector, predicate) => {
    const dir = path.join(tmpRoot, `p86-dl-${tag}`);
    fs.mkdirSync(dir, { recursive: true });
    await setupDownloads(s, dir);
    await click(s, selector);
    const file = await waitDownload(dir, predicate, 15000);
    if (!file) throw new Error(`p86 export missing: ${tag}`);
    return fs.readFileSync(file, "utf8");
  };
  const p86NoDownloadCheck = async (tag, selectors) => {
    const dir = path.join(tmpRoot, `p86-nodl-${tag}`);
    fs.mkdirSync(dir, { recursive: true });
    await setupDownloads(s, dir);
    await s.eval(`(() => {
      window.__p86DownloadAttempts = [];
      if (window.__p86DownloadObserver) {
        document.removeEventListener("click", window.__p86DownloadObserver, true);
      }
      window.__p86DownloadObserver = (ev) => {
        const t = ev.target;
        if (t && t.tagName === "A" && t.download) window.__p86DownloadAttempts.push(t.download);
      };
      document.addEventListener("click", window.__p86DownloadObserver, true);
      return true;
    })()`);
    for (const selector of selectors) {
      await s.eval(`(() => {
        const el = document.querySelector(${JSON.stringify(selector)});
        if (!el) return false;
        el.dispatchEvent(new MouseEvent("click", { bubbles: true }));
        return true;
      })()`);
    }
    await s.eval(`new Promise((resolve) => setTimeout(resolve, 0))`);
    const attempts = await s.eval(`window.__p86DownloadAttempts || []`);
    const files = fs.readdirSync(dir);
    return { attempts, files, ok: attempts.length === 0 && files.length === 0 };
  };
  const p86CsvSummary = (csvText, report) => {
    const rows = parseCsvRows(csvText);
    const header = rows[0] || [];
    const col = (name) => header.indexOf(name);
    const actual = rows.slice(1).map((cells) => ({
        detector: cells[col("detector")],
        setting: cells[col("setting")],
        repeat: cells[col("repeat")],
        slot: Number(cells[col("slot")]),
        source_commit_id: cells[col("source_commit_id")],
        source_block_id: cells[col("source_block_id")],
        window: cells[col("window")],
        start_s: cells[col("start_s")],
        stop_s: cells[col("stop_s")],
        original: cells[col("original")],
        new: cells[col("new")],
        difference: cells[col("difference")],
        original_valid: cells[col("original_valid")],
        new_valid: cells[col("new_valid")],
      }));
    // CSV 不带报告 ID，用同一时刻下载的 JSON 逐窗核对来源、时间与读数。
    const expected = report.rows.flatMap((row) => row.windows.map((w) => ({
      detector: row.detector, setting: String(row.setting), repeat: String(row.repeat), slot: row.slot,
      source_commit_id: row.source.commit_id, source_block_id: row.source.block_id ?? "",
      window: w.name, start_s: String(w.start_s), stop_s: String(w.stop_s),
      original: String(w.original ?? ""), new: String(w.new ?? ""), difference: String(w.difference ?? ""),
      original_valid: String(w.original_valid), new_valid: String(w.new_valid),
    })));
    if (!actual.length || JSON.stringify(actual) !== JSON.stringify(expected)) {
      throw new Error(`${stepLabel}: CSV 与 JSON 报告 ${report.report_id} 的逐行对账失败`);
    }
    return { header, has_report_id_column: header.includes("report_id"), row_count: actual.length, rows: actual };
  };
  const p86SelectOptionOnce = async (selector, targetValue) => {
    const info = await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      const opts = [...el.options].map((o) => o.value);
      return { opts, index: opts.indexOf(${JSON.stringify(String(targetValue))}) };
    })()`);
    if (!info) throw new Error(`${s.label}: select not found: ${selector}`);
    if (info.index < 0) throw new Error(`${s.label}: option ${targetValue} missing: ${JSON.stringify(info.opts)}`);
    await click(s, selector);
    await keyPress(s, "Home");
    for (let i = 0; i < info.index; i += 1) await keyPress(s, "ArrowDown");
    await keyPress(s, "Enter");
  };
  const p86ReleaseList = () => s.eval(`(() => {
    if (typeof window.__p86ReleaseList !== "function") return false;
    const fn = window.__p86ReleaseList;
    window.__p86ReleaseList = null;
    fn();
    return true;
  })()`);
  const p86ReleaseReport = () => s.eval(`(() => {
    if (typeof window.__p86ReleaseReport !== "function") return false;
    const fn = window.__p86ReleaseReport;
    window.__p86ReleaseReport = null;
    fn();
    return true;
  })()`);

  // --- D1: B succeeds, its report list GET is held; page and export are B --
  stepLabel = "p86-d1";
  await p86RestoreFetch();
  const p86d1Create = await p84CreateExperiment(p84Path, "p86-d1");
  const p86d1DetectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 15000);
  await p85SetReadout();
  const p86d1Before = await p84Snapshot("p86-d1");
  const p86d1ExpsBefore = await p84AllExperimentIds();
  await p86InstallFetch({});
  let p86d1Collected = null;
  let p86d1AfterA = null;
  let p86d1AfterB = null;
  let p86d1AfterRelease = null;
  let p86d1BeforeState = null;
  let p86d1AfterState = null;
  let p86d1ExpsAfter = [];
  let p86d1ReportA = "";
  let p86d1ReportB = "";
  let p86d1JsonA = null;
  let p86d1CsvA = "";
  let p86d1JsonBefore = null;
  let p86d1CsvBefore = "";
  let p86d1JsonAfter = null;
  let p86d1CsvAfter = "";
  try {
    await click(s, "#analysis-preview-btn");
    const d1p1 = await p85WaitPreviewDone(1);
    await click(s, "#analysis-execute-btn");
    const d1e1 = await p85WaitExecDone(1);
    await s.waitFor(`document.getElementById("analysis-result-source")?.dataset?.source === "recompute" && Boolean(document.getElementById("analysis-result-source")?.dataset?.reportId)`, 15000);
    const d1ColA = await p86Collect();
    p86d1ReportA = d1ColA.executes[0]?.real_response?.data?.detail?.report_id || "";
    await s.waitFor(`document.getElementById("analysis-report-select")?.value === ${JSON.stringify(p86d1ReportA)}`, 10000);
    p86d1AfterA = await p84Snapshot("p86-d1");
    p86d1JsonA = JSON.parse(await p86Export("d1-a-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d1CsvA = await p86Export("d1-a-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));

    await typeInto(s, "#analysis-bandwidth-mhz", "51");
    await click(s, "#analysis-preview-btn");
    const d1p2 = await p85WaitPreviewDone(2);
    await s.eval(`(() => { window.__p86State.holdListNext = true; return true; })()`);
    await click(s, "#analysis-execute-btn");
    const d1e2 = await p85WaitExecDone(2);
    const listHeld = await s.waitFor(`typeof window.__p86ReleaseList === "function"`, 15000);
    const d1ColB = await p86Collect();
    p86d1ReportB = d1ColB.executes[1]?.real_response?.data?.detail?.report_id || "";
    await s.waitFor(
      `document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(p86d1ReportB)} && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`,
      15000,
    );
    p86d1BeforeState = await p86PanelState();
    p86d1AfterB = await p84Snapshot("p86-d1");
    p86d1JsonBefore = JSON.parse(await p86Export("d1-b-before-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d1CsvBefore = await p86Export("d1-b-before-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    p86Evidence.screenshots.d1_list_held = await screenshot(s, "cvsim-p8-6-d1-list-held.png");
    if (!d1p1 || !d1e1 || !d1p2 || !d1e2 || !listHeld) {
      throw new Error(`p86-d1 flow did not complete: ${JSON.stringify({ d1p1, d1e1, d1p2, d1e2, listHeld })}`);
    }
    await p86ReleaseList();
    const d1Released = await s.waitFor(
      `(window.__p86List || []).some((item) => item.simulated === false && Array.isArray(item.data?.reports) && item.data.reports.some((r) => r.report_id === ${JSON.stringify(p86d1ReportB)})) && [...document.querySelectorAll("#analysis-report-select option")].filter((o) => o.value === ${JSON.stringify(p86d1ReportB)}).length === 1`,
      20000,
    );
    if (!d1Released) throw new Error("p86-d1 released list not rendered");
    p86d1AfterState = await p86PanelState();
    p86d1JsonAfter = JSON.parse(await p86Export("d1-b-after-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d1CsvAfter = await p86Export("d1-b-after-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    p86d1AfterRelease = await p84Snapshot("p86-d1");
    p86d1Collected = await p86Collect();
    p86d1ExpsAfter = await p84AllExperimentIds();
  } finally {
    await p86RestoreFetch();
  }
  {
    const d1CsvBefore = p86CsvSummary(p86d1CsvBefore, p86d1JsonBefore);
    const d1CsvAfter = p86CsvSummary(p86d1CsvAfter, p86d1JsonAfter);
    const d1CsvA = p86CsvSummary(p86d1CsvA, p86d1JsonA);
    const sameCsvRows = JSON.stringify(d1CsvA.rows) === JSON.stringify(d1CsvBefore.rows);
    const rowOk = (row) => row.detector === "hd"
      && row.slot >= 4 && row.slot < 6
      && row.window === "full"
      && Boolean(row.original)
      && Boolean(row.new)
      && Boolean(row.difference)
      && row.new_valid === "true";
    const d1Ok = p86d1Create.valid && p86d1Create.created && p86d1Create.done && p86d1Create.selected && p86d1Create.contextSynced && p86d1DetectorReady
      && p86d1BeforeState.report_select === p86d1ReportB
      && p86d1BeforeState.result_source === "recompute"
      && p86d1BeforeState.result_report_id === p86d1ReportB
      && p86d1BeforeState.notice.includes("本次重算已完成")
      && p86d1JsonBefore.report_id === p86d1ReportB
      && d1CsvBefore.row_count >= 1 && d1CsvBefore.rows.every(rowOk)
      && !d1CsvBefore.has_report_id_column
      && p86d1AfterState.report_select === p86d1ReportB
      && p86d1AfterState.result_source === "recompute"
      && p86d1AfterState.result_report_id === p86d1ReportB
      && p86d1AfterState.report_options.filter((id) => id === p86d1ReportB).length === 1
      && p86d1AfterState.report_options.includes(p86d1ReportA)
      && p86d1JsonAfter.report_id === p86d1ReportB
      && JSON.stringify(p86d1JsonAfter) === JSON.stringify(p86d1JsonBefore)
      && d1CsvAfter.row_count >= 1 && d1CsvAfter.rows.every(rowOk)
      && !d1CsvAfter.has_report_id_column
      && p86d1CsvAfter === p86d1CsvBefore
      && p86d1ReportA !== p86d1ReportB
      && p86d1JsonA.report_id === p86d1ReportA
      && p86d1AfterState.child_hidden === true
      && p86d1AfterState.execute_disabled === true
      && JSON.stringify(p86d1Before.report_ids) === JSON.stringify([])
      && JSON.stringify(p86d1AfterA.report_ids) === JSON.stringify([p86d1ReportA])
      && JSON.stringify(p86d1AfterB.report_ids) === JSON.stringify([p86d1ReportA, p86d1ReportB].sort())
      && JSON.stringify(p86d1AfterRelease.report_ids) === JSON.stringify([p86d1ReportA, p86d1ReportB].sort())
      && JSON.stringify(p86d1ExpsBefore) === JSON.stringify(p86d1ExpsAfter)
      && p84CoreEqual(p86d1Before, p86d1AfterA)
      && p84CoreEqual(p86d1Before, p86d1AfterB)
      && p84CoreEqual(p86d1Before, p86d1AfterRelease);
    check("p86-d1: B 成功后列表 GET 挂起时页面与导出均为 B，释放后仍为 B 且列表仅一项",
      d1Ok,
      {
        create: p86d1Create,
        report_a: p86d1ReportA,
        report_b: p86d1ReportB,
        state_before_release: p86d1BeforeState,
        state_after_release: p86d1AfterState,
        json_before: p86d1JsonBefore?.report_id,
        json_after: p86d1JsonAfter?.report_id,
        csv_before_rows: d1CsvBefore.rows,
        csv_after_rows: d1CsvAfter.rows,
        a_b_csv_identical: sameCsvRows,
        reports: {
          after_a: p86d1AfterA?.report_ids,
          after_b: p86d1AfterB?.report_ids,
          after_release: p86d1AfterRelease?.report_ids,
        },
        parent_core_unchanged: p84CoreEqual(p86d1Before, p86d1AfterRelease),
      });
    p86Evidence.d1 = {
      create: p86d1Create,
      report_id_a: p86d1ReportA,
      report_id_b: p86d1ReportB,
      state_before_release: p86d1BeforeState,
      state_after_release: p86d1AfterState,
      json_before_release: p86d1JsonBefore,
      json_after_release: p86d1JsonAfter,
      csv_before: p86d1CsvBefore,
      csv_after: p86d1CsvAfter,
      csv_rows_before: d1CsvBefore.rows,
      csv_rows_after: d1CsvAfter.rows,
      json_a: p86d1JsonA,
      csv_a_rows: d1CsvA.rows,
      a_b_csv_identical: sameCsvRows,
      requests: p86d1Collected.requests,
      executes: p86d1Collected.executes,
      list_samples: p86d1Collected.lists,
      report_sets: {
        after_a: p86d1AfterA?.report_ids,
        after_b: p86d1AfterB?.report_ids,
        after_release: p86d1AfterRelease?.report_ids,
      },
      experiments: { before: p86d1ExpsBefore.length, after: p86d1ExpsAfter.length },
      parent_core_unchanged: p84CoreEqual(p86d1Before, p86d1AfterRelease),
    };
  }

  // --- D2: success then B fails (empty 200 body / simulated 409) -----------
  const p86RunD2 = async (tag, expId, mode) => {
    await p86RestoreFetch();
    stepLabel = `p86-d2-${tag}`;
    const create = await p84CreateExperiment(p84Path, expId);
    const detectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 15000);
    await p85SetReadout();
    const before = await p84Snapshot(expId);
    const expsBefore = await p84AllExperimentIds();
    await p86InstallFetch({});
    const out = {
      tag, expId, mode, create, detector_ready: detectorReady, before, expsBefore,
      reportA: "", reportB: "", afterA: null, mid: null, after: null, expsMid: [], expsAfter: [],
      beforeExecuteState: null, failedState: null, repreviewState: null, afterState: null,
      noDownload: null, failureNotice: "", noticePreserved: true,
      collected: null, flags: {},
    };
    try {
      await click(s, "#analysis-preview-btn");
      out.flags.p1 = await p85WaitPreviewDone(1);
      await click(s, "#analysis-execute-btn");
      out.flags.e1 = await p85WaitExecDone(1);
      out.flags.sourceA = await s.waitFor(
        `document.getElementById("analysis-result-source")?.dataset?.source === "recompute" && Boolean(document.getElementById("analysis-result-source")?.dataset?.reportId)`,
        15000,
      );
      const colA = await p86Collect();
      out.reportA = colA.executes[0]?.real_response?.data?.detail?.report_id || "";
      await s.waitFor(`document.getElementById("analysis-report-select")?.value === ${JSON.stringify(out.reportA)}`, 10000);
      out.afterA = await p84Snapshot(expId);
      out.jsonA = JSON.parse(await p86Export(`d2-${tag}-a-json`, "#analysis-export-json-btn", (f) => f.endsWith(".json")));
      out.csvA = await p86Export(`d2-${tag}-a-csv`, "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));

      await typeInto(s, "#analysis-bandwidth-mhz", "51");
      await click(s, "#analysis-preview-btn");
      out.flags.p2 = await p85WaitPreviewDone(2);
      out.beforeExecuteState = await p86PanelState();
      if (mode === "empty") {
        await s.eval(`(() => { window.__p86State.corruptNextExecute = "empty_body"; return true; })()`);
      } else {
        await s.eval(`(() => {
          window.__p86State.rejectNextExecute = {
            status: 409,
            data: { detail: { code: "command_conflict", message: "simulated conflict before server" } },
          };
          return true;
        })()`);
      }
      await click(s, "#analysis-execute-btn");
      const failureShown = await s.waitFor(
        mode === "empty"
          ? `(window.__p86Execute || []).length >= 2 && (document.getElementById("analysis-notice")?.textContent || "").includes("暂时无法确认重算结果")`
          : `(window.__p86Execute || []).length >= 2 && (document.getElementById("analysis-notice")?.textContent || "").includes("command_conflict") && (document.getElementById("analysis-notice")?.textContent || "").includes("重新预览")`,
        60000,
      );
      out.flags.failureShown = failureShown;
      if (!failureShown) throw new Error(`p86-d2-${tag} failure state not shown`);
      out.failedState = await p86PanelState();
      out.failureNotice = out.failedState.notice;
      out.noDownload = await p86NoDownloadCheck(
        `d2-${tag}`,
        [
          "#analysis-export-json-btn",
          "#analysis-export-csv-btn",
          "#analysis-original-btn",
          "#analysis-open-child-btn",
        ],
      );
      out.noticePreserved = (await p86PanelState()).notice === out.failureNotice;
      const colFail = await p86Collect();
      if (mode === "empty") {
        out.reportB = colFail.executes[1]?.real_response?.data?.detail?.report_id || "";
      }
      out.mid = await p84Snapshot(expId);
      out.expsMid = await p84AllExperimentIds();
      p86Evidence.screenshots[`d2_${tag}_failure`] = await screenshot(s, `cvsim-p8-6-d2-${tag}-failure.png`);

      if (mode === "empty") {
        // Manual retry keeps the original command id and body.
        await click(s, "#analysis-execute-btn");
        out.flags.retry = await s.waitFor(
          `(window.__p86Execute || []).length >= 3 && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`,
          60000,
        );
        await s.waitFor(
          `document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(out.reportB)}`,
          15000,
        );
        out.afterState = await p86PanelState();
      } else {
        // Repeated clicks must not send another attempt.
        await s.eval(`(() => {
          const btn = document.getElementById("analysis-execute-btn");
          if (btn) {
            btn.dispatchEvent(new MouseEvent("click", { bubbles: true }));
            btn.dispatchEvent(new MouseEvent("click", { bubbles: true }));
          }
          return true;
        })()`);
        await s.eval(`new Promise((resolve) => setTimeout(resolve, 0))`);
        const afterRepeats = await p86Collect();
        out.flags.repeatExecCount = afterRepeats.requests.filter((r) => r.kind === "execute").length;
        // Successful re-preview enables execute but never sends by itself.
        await click(s, "#analysis-preview-btn");
        out.flags.p3 = await p85WaitPreviewDone(3);
        await s.eval(`new Promise((resolve) => setTimeout(resolve, 0))`);
        out.repreviewState = await p86PanelState();
        const afterRepreview = await p86Collect();
        out.flags.attemptsAfterRepreview = afterRepreview.requests.filter((r) => r.kind === "execute").length;
        await click(s, "#analysis-execute-btn");
        out.flags.retry = await s.waitFor(
          `(window.__p86Execute || []).length >= 3 && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`,
          60000,
        );
        const colRetry = await p86Collect();
        out.reportB = colRetry.executes[2]?.real_response?.data?.detail?.report_id || "";
        await s.waitFor(
          `document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(out.reportB)}`,
          15000,
        );
        out.afterState = await p86PanelState();
      }
      out.jsonAfter = JSON.parse(await p86Export(`d2-${tag}-after-json`, "#analysis-export-json-btn", (f) => f.endsWith(".json")));
      out.csvAfter = await p86Export(`d2-${tag}-after-csv`, "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
      out.after = await p84Snapshot(expId);
      out.expsAfter = await p84AllExperimentIds();
      out.collected = await p86Collect();
    } finally {
      await p86RestoreFetch();
    }
    return out;
  };
  const p86d2Empty = await p86RunD2("empty", "p86-d2-empty", "empty");
  const p86d2Conflict = await p86RunD2("conflict", "p86-d2-conflict", "conflict");

  const p86D2Check = (item) => {
    const execReqs = item.collected.requests.filter((r) => r.kind === "execute");
    const realReqs = execReqs.filter((r) => !r.simulated);
    const simReqs = execReqs.filter((r) => r.simulated);
    const csv = p86CsvSummary(item.csvAfter, item.jsonAfter);
    const rowsOk = csv.row_count >= 1 && csv.rows.every((row) => row.detector === "hd"
      && row.slot >= 4 && row.slot < 6 && row.window === "full"
      && Boolean(row.original) && Boolean(row.new) && Boolean(row.difference) && row.new_valid === "true");
    const protectedOk = item.failedState.result_source === ""
      && item.failedState.result_report_id === ""
      && item.failedState.report_select === ""
      && item.failedState.export_json_disabled === true
      && item.failedState.export_csv_disabled === true
      && item.failedState.original_disabled === true
      && item.failedState.child_hidden === true
      && !item.failedState.result_source_text.includes(item.reportA)
      && item.noDownload.ok
      && item.noticePreserved;
    const commonOk = item.create.valid && item.create.created && item.create.done && item.create.selected && item.create.contextSynced && item.detector_ready
      && item.flags.p1 && item.flags.e1 && item.flags.p2 && item.flags.failureShown && item.flags.retry
      && item.beforeExecuteState.result_report_id === item.reportA
      && item.jsonA.report_id === item.reportA
      && item.beforeExecuteState.result_previous === "true"
      && item.beforeExecuteState.result_source_text.includes("上次已完成的结果")
      && protectedOk
      && item.afterState.report_select === item.reportB
      && item.afterState.result_source === "recompute"
      && item.afterState.result_report_id === item.reportB
      && item.jsonAfter.report_id === item.reportB
      && csv.row_count >= 1 && rowsOk && !csv.has_report_id_column
      && item.afterState.child_hidden === true
      && item.afterState.execute_disabled === true
      && item.before.report_ids.length === 0
      && JSON.stringify(item.afterA.report_ids) === JSON.stringify([item.reportA])
      && JSON.stringify(item.after.report_ids) === JSON.stringify([item.reportA, item.reportB].sort())
      && item.reportA !== item.reportB
      && JSON.stringify(item.expsBefore) === JSON.stringify(item.expsAfter)
      && p84CoreEqual(item.before, item.afterA)
      && p84CoreEqual(item.before, item.after);
    if (item.mode === "empty") {
      const retry = execReqs[2];
      const first = execReqs[1];
      const realExec = item.collected.executes.filter((e) => !e.simulated);
      return commonOk
        && item.failedState.notice.includes("暂时无法确认重算结果")
        && item.failedState.execute_disabled === false
        && execReqs.length === 3 && realReqs.length === 3 && simReqs.length === 0
        && realExec[0].real_response.data.duplicate === false
        && realExec[1].real_response.data.duplicate === false
        && realExec[1].real_response.data.detail.report_id === item.reportB
        && realExec[2].real_response.data.duplicate === true
        && realExec[2].real_response.data.detail.report_id === item.reportB
        && realExec[1].delivered_empty === true && realExec[1].status === 200
        && realExec[1].real_response.data.detail.report_id === item.reportB
        && first.body?.command_id === retry.body?.command_id
        && JSON.stringify(first.body) === JSON.stringify(retry.body)
        && JSON.stringify(item.mid.report_ids) === JSON.stringify([item.reportA, item.reportB].sort())
        && JSON.stringify(item.expsBefore) === JSON.stringify(item.expsMid);
    }
    return commonOk
      && item.failedState.notice.includes("command_conflict")
      && item.failedState.notice.includes("重新预览")
      && item.failedState.execute_disabled === true
      && execReqs.length === 3 && realReqs.length === 2 && simReqs.length === 1
      && item.flags.repeatExecCount === 2
      && item.repreviewState.execute_disabled === false
      && item.flags.attemptsAfterRepreview === 2
      && execReqs[1].body?.command_id !== execReqs[2].body?.command_id
      && execReqs[0].body?.command_id !== execReqs[2].body?.command_id
      && execReqs[1].simulated === true
      && execReqs[2].simulated === false
      && item.collected.executes[2].real_response.data.duplicate === false
      && item.collected.executes[2].real_response.data.detail.report_id === item.reportB
      && JSON.stringify(item.mid.report_ids) === JSON.stringify([item.reportA])
      && JSON.stringify(item.expsBefore) === JSON.stringify(item.expsMid);
  };
  for (const item of [p86d2Empty, p86d2Conflict]) {
    const ok = p86D2Check(item);
    check(
      item.mode === "empty"
        ? "p86-d2-empty: B 真实写入但回执空正文，错误期间禁止旧导出和旧入口，同号重试成功"
        : "p86-d2-conflict: B 模拟 409 不落库，重复点击不发，重新预览不自动执行，手动新号成功",
      ok,
      {
        tag: item.tag,
        report_a: item.reportA,
        report_b: item.reportB,
        before_execute_state: item.beforeExecuteState,
        failed_state: item.failedState,
        repreview_state: item.repreviewState,
        after_state: item.afterState,
        no_download: item.noDownload,
        flags: item.flags,
        requests: item.collected.requests.filter((r) => r.kind === "execute"),
        executes: item.collected.executes,
        json_after_report_id: item.jsonAfter?.report_id,
        csv_rows: p86CsvSummary(item.csvAfter, item.jsonAfter).rows,
        report_sets: { after_a: item.afterA?.report_ids, mid: item.mid?.report_ids, after: item.after?.report_ids },
        experiments: { before: item.expsBefore.length, mid: item.expsMid.length, after: item.expsAfter.length },
        parent_core_unchanged: p84CoreEqual(item.before, item.after),
      },
    );
    p86Evidence.d2[item.tag] = {
      exp_id: item.expId,
      report_id_a: item.reportA,
      report_id_b: item.reportB,
      before_execute_state: item.beforeExecuteState,
      failed_state: item.failedState,
      repreview_state: item.repreviewState,
      after_state: item.afterState,
      failure_notice: item.failureNotice,
      notice_preserved: item.noticePreserved,
      no_download: item.noDownload,
      flags: item.flags,
      json_a: item.jsonA,
      csv_a_rows: p86CsvSummary(item.csvA, item.jsonA).rows,
      json_after: item.jsonAfter,
      csv_rows: p86CsvSummary(item.csvAfter, item.jsonAfter).rows,
      requests: item.collected.requests,
      executes: item.collected.executes,
      report_sets: { after_a: item.afterA?.report_ids, mid: item.mid?.report_ids, after: item.after?.report_ids },
      experiments: { before: item.expsBefore.length, mid: item.expsMid.length, after: item.expsAfter.length },
      parent_core_unchanged: p84CoreEqual(item.before, item.after),
    };
  }

  // integ2 重算会保留未修改的 win_b，离线分析只返回用户指定的 shared。
  const p86WindowsMatch = (csv, sharedStartNs, offline = false) => {
    const names = offline ? ["shared"] : ["win_b", "shared"];
    return !csv.has_report_id_column && csv.rows.length === 2 * names.length
      && [2, 3].every((slot) => names.every((name) => {
        const row = csv.rows.find((r) => r.slot === slot && r.window === name);
        const start = name === "shared" ? sharedStartNs : 10;
        return row?.detector === "hd2" && row.original_valid === "true" && row.new_valid === "true"
          && Boolean(row.original) && Boolean(row.new) && Boolean(row.difference)
          && nearP82(Number(row.start_s), (slot * 40 + start) * 1e-9)
          && nearP82(Number(row.stop_s), (slot * 40 + 30) * 1e-9);
      }));
  };

  // --- D3: valid feedback window recompute -> offline analysis L -> restore A
  stepLabel = "p86-d3";
  await p86RestoreFetch();
  const p86d3Create = await p84CreateExperiment(dualPath, "p86-d3");
  const p86d3DetectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd2")`, 15000);
  await selectValue(s, "#analysis-detector-select", "hd2");
  await typeInto(s, "#analysis-slot-start", "2");
  await typeInto(s, "#analysis-slot-stop", "4");
  await selectValue(s, "#analysis-change-kind", "window");
  await typeInto(s, "#analysis-window-name-0", "shared");
  await typeInto(s, "#analysis-window-start-0", "10");
  await typeInto(s, "#analysis-window-stop-0", "30");
  const p86d3Before = await p84Snapshot("p86-d3");
  const p86d3ExpsBefore = await p84AllExperimentIds();
  await p86InstallFetch({});
  const p86d3 = {
    collected: null, afterA: null, afterL: null, afterReload: null, afterRestore: null,
    expsAfter: [], reportA: "", reportL: "", derivedA: "",
    stateA: null, stateL: null, stateReload: null, stateRestore: null,
    jsonA: null, csvA: "", jsonL: null, csvL: "", jsonRestore: null, csvRestore: "",
    flags: {},
  };
  try {
    await click(s, "#analysis-preview-btn");
    p86d3.flags.p1 = await s.waitFor(
      `(window.__p86Preview || []).length >= 1 && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成") && (document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window")`,
      30000,
    );
    await click(s, "#analysis-execute-btn");
    p86d3.flags.e1 = await p85WaitExecDone(1);
    await s.waitFor(`document.getElementById("analysis-result-source")?.dataset?.source === "recompute" && Boolean(document.getElementById("analysis-result-source")?.dataset?.reportId)`, 15000);
    const colA = await p86Collect();
    p86d3.reportA = colA.executes[0]?.real_response?.data?.detail?.report_id || "";
    p86d3.derivedA = colA.executes[0]?.real_response?.data?.detail?.new_experiment_id || "";
    await s.waitFor(`document.getElementById("analysis-report-select")?.value === ${JSON.stringify(p86d3.reportA)}`, 10000);
    p86d3.stateA = await p86PanelState();
    p86d3.afterA = await p84Snapshot("p86-d3");
    p86d3.jsonA = JSON.parse(await p86Export("d3-a-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d3.csvA = await p86Export("d3-a-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));

    await typeInto(s, "#analysis-window-start-0", "12");
    await click(s, "#analysis-run-btn");
    p86d3.flags.offline = await s.waitFor(
      `(window.__p86Analysis || []).length >= 1 && (document.getElementById("analysis-notice")?.textContent || "").includes("离线分析完成") && document.getElementById("analysis-result-source")?.dataset?.source === "offline"`,
      30000,
    );
    if (!p86d3.flags.offline) throw new Error("p86-d3 offline analysis not shown");
    const colL = await p86Collect();
    p86d3.reportL = colL.analysis[0]?.data?.report_id || "";
    p86d3.stateL = await p86PanelState();
    p86d3.afterL = await p84Snapshot("p86-d3");
    p86d3.jsonL = JSON.parse(await p86Export("d3-l-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d3.csvL = await p86Export("d3-l-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    p86Evidence.screenshots.d3_offline = await screenshot(s, "cvsim-p8-6-d3-offline.png");

    const listBeforeReload = colL.lists.length;
    const handledBeforeReload = colL.list_handled;
    await click(s, "#analysis-reload-reports-btn");
    p86d3.flags.reload = await s.waitFor(
      `(window.__p86List || []).length >= ${listBeforeReload + 1} && (window.__p86ListHandled || 0) >= ${handledBeforeReload + 1}`,
      20000,
    );
    p86d3.stateReload = await p86PanelState();
    p86d3.afterReload = await p84Snapshot("p86-d3");

    await typeInto(s, "#analysis-window-start-0", "10");
    const previewCountBeforeRestore = (await p86Collect()).previews.length;
    await click(s, "#analysis-preview-btn");
    p86d3.flags.restore = await s.waitFor(
      `(window.__p86Preview || []).length >= ${previewCountBeforeRestore + 1} && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成") && document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(p86d3.reportA)}`,
      30000,
    );
    p86d3.stateRestore = await p86PanelState();
    p86d3.afterRestore = await p84Snapshot("p86-d3");
    p86d3.jsonRestore = JSON.parse(await p86Export("d3-restore-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d3.csvRestore = await p86Export("d3-restore-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    p86d3.expsAfter = await p84AllExperimentIds();
    p86d3.collected = await p86Collect();
  } finally {
    await p86RestoreFetch();
  }
  {
    const csvA = p86CsvSummary(p86d3.csvA, p86d3.jsonA);
    const csvL = p86CsvSummary(p86d3.csvL, p86d3.jsonL);
    const csvRestore = p86CsvSummary(p86d3.csvRestore, p86d3.jsonRestore);
    const requests = p86d3.collected.requests;
    const execs = requests.filter((r) => r.kind === "execute");
    const analyses = requests.filter((r) => r.kind === "analysis");
    const newExps = p86d3.expsAfter.filter((id) => !p86d3ExpsBefore.includes(id));
    const d3Ok = p86d3Create.valid && p86d3Create.created && p86d3Create.done && p86d3Create.selected && p86d3Create.contextSynced && p86d3DetectorReady
      && p86d3.flags.p1 && p86d3.flags.e1 && p86d3.flags.offline && p86d3.flags.reload && p86d3.flags.restore
      && p86d3.reportA && p86d3.reportL && p86d3.reportL !== p86d3.reportA
      && p86d3.derivedA
      && p86d3.stateL.result_source === "offline"
      && p86d3.stateL.result_report_id === p86d3.reportL
      && p86d3.stateL.report_select === ""
      && !p86d3.stateL.report_options.includes(p86d3.reportL)
      && p86d3.stateL.child_hidden === true && p86d3.stateL.child_disabled === true
      && p86d3.stateL.compare_summary.includes("尚无比对结果")
      && p86d3.stateL.timeline_generated_from === "branch_status"
      && p86d3.jsonL.report_id === p86d3.reportL
      && (p86d3.jsonL.comparison === null || p86d3.jsonL.comparison === undefined)
      && p86WindowsMatch(csvL, 12, true)
      && JSON.stringify(p86d3.stateReload.result_report_id) === JSON.stringify(p86d3.reportL)
      && JSON.stringify(p86d3.stateReload.report_select) === JSON.stringify("")
      && p86d3.stateReload.result_source === "offline"
      && p86d3.stateReload.report_options.includes(p86d3.reportA)
      && !p86d3.stateReload.report_options.includes(p86d3.reportL)
      && p86d3.stateReload.report_options.filter((id) => id === p86d3.reportA).length === 1
      && p86d3.stateRestore.result_source === "recompute"
      && p86d3.stateRestore.result_report_id === p86d3.reportA
      && p86d3.stateRestore.report_select === p86d3.reportA
      && p86d3.stateRestore.child_hidden === false
      && p86d3.stateRestore.child_title.includes(p86d3.derivedA)
      && p86d3.jsonRestore.report_id === p86d3.reportA
      && JSON.stringify(p86d3.jsonRestore) === JSON.stringify(p86d3.jsonA)
      && p86WindowsMatch(csvRestore, 10)
      && p86d3.csvRestore === p86d3.csvA
      && execs.length === 1 && analyses.length === 1
      && p86d3.stateA.child_hidden === false
      && p86d3.stateA.result_source === "recompute"
      && JSON.stringify(p86d3.afterA.report_ids) === JSON.stringify([p86d3.reportA])
      && JSON.stringify(p86d3.afterL.report_ids) === JSON.stringify([p86d3.reportA])
      && JSON.stringify(p86d3.afterReload.report_ids) === JSON.stringify([p86d3.reportA])
      && JSON.stringify(p86d3.afterRestore.report_ids) === JSON.stringify([p86d3.reportA])
      && newExps.length === 1 && newExps[0] === p86d3.derivedA
      && p84CoreEqual(p86d3Before, p86d3.afterA)
      && p84CoreEqual(p86d3Before, p86d3.afterL)
      && p84CoreEqual(p86d3Before, p86d3.afterReload)
      && p84CoreEqual(p86d3Before, p86d3.afterRestore);
    check("p86-d3: 反馈改窗后转离线分析 L 只读且选空、无旧对比入口，刷新列表仍是 L，再预览 A 恢复",
      d3Ok,
      {
        create: p86d3Create,
        report_a: p86d3.reportA,
        report_l: p86d3.reportL,
        derived_a: p86d3.derivedA,
        flags: p86d3.flags,
        state_a: p86d3.stateA,
        state_l: p86d3.stateL,
        state_reload: p86d3.stateReload,
        state_restore: p86d3.stateRestore,
        json_l_report_id: p86d3.jsonL?.report_id,
        json_l_comparison: p86d3.jsonL?.comparison ?? null,
        csv_l_rows: csvL.rows,
        csv_restore_equals_a: p86d3.csvRestore === p86d3.csvA,
        json_restore_equals_a: JSON.stringify(p86d3.jsonRestore) === JSON.stringify(p86d3.jsonA),
        requests: { execute: execs.length, analysis: analyses.length },
        reports: {
          after_a: p86d3.afterA?.report_ids,
          after_l: p86d3.afterL?.report_ids,
          after_reload: p86d3.afterReload?.report_ids,
          after_restore: p86d3.afterRestore?.report_ids,
        },
        new_experiments: newExps,
        parent_core_unchanged: p84CoreEqual(p86d3Before, p86d3.afterRestore),
      });
    p86Evidence.d3 = {
      exp_id: "p86-d3",
      report_id_a: p86d3.reportA,
      report_id_l: p86d3.reportL,
      derived_a: p86d3.derivedA,
      flags: p86d3.flags,
      state_a: p86d3.stateA,
      state_l: p86d3.stateL,
      state_reload: p86d3.stateReload,
      state_restore: p86d3.stateRestore,
      json_a: p86d3.jsonA,
      json_l: p86d3.jsonL,
      json_restore: p86d3.jsonRestore,
      csv_a_rows: csvA.rows,
      csv_l_rows: csvL.rows,
      csv_restore_rows: csvRestore.rows,
      csv_restore_equals_a: p86d3.csvRestore === p86d3.csvA,
      json_restore_equals_a: JSON.stringify(p86d3.jsonRestore) === JSON.stringify(p86d3.jsonA),
      requests: p86d3.collected.requests,
      executes: p86d3.collected.executes,
      analysis_samples: p86d3.collected.analysis,
      list_samples: p86d3.collected.lists,
      report_sets: {
        after_a: p86d3.afterA?.report_ids,
        after_l: p86d3.afterL?.report_ids,
        after_reload: p86d3.afterReload?.report_ids,
        after_restore: p86d3.afterRestore?.report_ids,
      },
      experiments: { before: p86d3ExpsBefore.length, after: p86d3.expsAfter.length, new: newExps },
      parent_core_unchanged: p84CoreEqual(p86d3Before, p86d3.afterRestore),
    };
  }

  // --- D4: two feedback windows 10/11 ns, open first history report, restore B
  stepLabel = "p86-d4";
  await p86RestoreFetch();
  const p86d4Create = await p84CreateExperiment(dualPath, "p86-d4");
  const p86d4DetectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd2")`, 15000);
  await selectValue(s, "#analysis-detector-select", "hd2");
  await typeInto(s, "#analysis-slot-start", "2");
  await typeInto(s, "#analysis-slot-stop", "4");
  await selectValue(s, "#analysis-change-kind", "window");
  await typeInto(s, "#analysis-window-name-0", "shared");
  await typeInto(s, "#analysis-window-start-0", "10");
  await typeInto(s, "#analysis-window-stop-0", "30");
  const p86d4Before = await p84Snapshot("p86-d4");
  const p86d4ExpsBefore = await p84AllExperimentIds();
  await p86InstallFetch({});
  const p86d4 = {
    collected: null, afterA: null, afterB: null, afterHistory: null, afterRestore: null,
    expsAfter: [], reportA: "", reportB: "", derivedA: "", derivedB: "",
    stateA: null, stateB: null, stateHistory: null, stateRestore: null, openState: null,
    jsonA: null, csvA: "", jsonB: null, csvB: "", jsonHistory: null, csvHistory: "",
    jsonRestore: null, csvRestore: "", flags: {},
  };
  try {
    await click(s, "#analysis-preview-btn");
    p86d4.flags.p1 = await s.waitFor(
      `(window.__p86Preview || []).length >= 1 && (document.getElementById("analysis-notice")?.textContent || "").includes("预览完成") && (document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window")`,
      30000,
    );
    await click(s, "#analysis-execute-btn");
    p86d4.flags.e1 = await p85WaitExecDone(1);
    await s.waitFor(`document.getElementById("analysis-result-source")?.dataset?.source === "recompute" && Boolean(document.getElementById("analysis-result-source")?.dataset?.reportId)`, 15000);
    const colA = await p86Collect();
    p86d4.reportA = colA.executes[0]?.real_response?.data?.detail?.report_id || "";
    p86d4.derivedA = colA.executes[0]?.real_response?.data?.detail?.new_experiment_id || "";
    await s.waitFor(`document.getElementById("analysis-report-select")?.value === ${JSON.stringify(p86d4.reportA)}`, 10000);
    p86d4.stateA = await p86PanelState();
    p86d4.afterA = await p84Snapshot("p86-d4");
    p86d4.jsonA = JSON.parse(await p86Export("d4-a-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d4.csvA = await p86Export("d4-a-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));

    await typeInto(s, "#analysis-window-start-0", "11");
    await click(s, "#analysis-preview-btn");
    p86d4.flags.p2 = await s.waitFor(
      `(window.__p86Preview || []).length >= 2 && (document.getElementById("analysis-preview")?.textContent || "").includes("操作 control_window")`,
      30000,
    );
    await click(s, "#analysis-execute-btn");
    p86d4.flags.e2 = await p85WaitExecDone(2);
    const colB = await p86Collect();
    p86d4.reportB = colB.executes[1]?.real_response?.data?.detail?.report_id || "";
    p86d4.derivedB = colB.executes[1]?.real_response?.data?.detail?.new_experiment_id || "";
    await s.waitFor(
      `document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(p86d4.reportB)} && document.getElementById("analysis-report-select")?.value === ${JSON.stringify(p86d4.reportB)}`,
      15000,
    );
    p86d4.stateB = await p86PanelState();
    p86d4.afterB = await p84Snapshot("p86-d4");
    p86d4.jsonB = JSON.parse(await p86Export("d4-b-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d4.csvB = await p86Export("d4-b-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));

    const optionReady = await s.waitFor(
      `[...document.querySelectorAll("#analysis-report-select option")].some((o) => o.value === ${JSON.stringify(p86d4.reportA)})`,
      15000,
    );
    if (!optionReady) throw new Error("p86-d4 first report option missing");
    await p86SelectOptionOnce("#analysis-report-select", p86d4.reportA);
    p86d4.flags.history = await s.waitFor(
      `document.getElementById("analysis-result-source")?.dataset?.source === "history" && document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(p86d4.reportA)} && (document.getElementById("analysis-notice")?.textContent || "").includes("已重新打开报告")`,
      20000,
    );
    if (!p86d4.flags.history) throw new Error("p86-d4 history report not shown");
    p86d4.stateHistory = await p86PanelState();
    p86d4.afterHistory = await p84Snapshot("p86-d4");
    p86d4.jsonHistory = JSON.parse(await p86Export("d4-history-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d4.csvHistory = await p86Export("d4-history-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    p86Evidence.screenshots.d4_history = await screenshot(s, "cvsim-p8-6-d4-history.png");

    const previewBeforeRestore = (await p86Collect()).previews.length;
    // 截图后重新核对视口和鼠标命中目标，按钮事件与请求到达分别取证。
    await p85Front("p86-d4-restore");
    const point = await s.eval(`(async () => {
      const button = document.getElementById("analysis-preview-btn");
      if (!button || button.disabled) return null;
      button.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const b = button.getBoundingClientRect();
      const x = b.left + b.width / 2, y = b.top + b.height / 2;
      if (!button.contains(document.elementFromPoint(x, y))) return null;
      button.addEventListener("click", event => { window.__p86RestoreClick = event.isTrusted; }, { once: true });
      return { x, y };
    })()`);
    if (!point) throw new Error("p86-d4: 鼠标未命中可用的预览按钮");
    await clickAt(s, point.x, point.y);
    p86d4.flags.restoreClick = await s.eval("window.__p86RestoreClick === true");
    p86d4.flags.restore = await s.waitFor(
      `(window.__p86Preview || []).length >= ${previewBeforeRestore + 1} && (document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成") && document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(p86d4.reportB)}`,
      30000,
    );
    p86d4.stateRestore = await p86PanelState();
    p86d4.afterRestore = await p84Snapshot("p86-d4");
    p86d4.jsonRestore = JSON.parse(await p86Export("d4-restore-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d4.csvRestore = await p86Export("d4-restore-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    const childVisible = await s.eval(`!Boolean(document.getElementById("analysis-open-child-btn")?.hidden)`);
    if (childVisible) {
      await click(s, "#analysis-open-child-btn");
      const opened = await s.waitFor(
        `(document.getElementById("exp-status")?.textContent || "").includes(${JSON.stringify(`实验 ${p86d4.derivedB} `)}) && (document.getElementById("eng-notice")?.textContent || "").includes("已切换到新实验")`,
        20000,
      );
      const openInfo = await s.eval(`({
        exp_status: document.getElementById("exp-status")?.textContent || "",
        eng_notice: document.getElementById("eng-notice")?.textContent || "",
        experiment_select: document.getElementById("experiment-select")?.value || "",
      })`);
      p86d4.openState = { opened, ...openInfo };
    }
    p86d4.expsAfter = await p84AllExperimentIds();
    p86d4.collected = await p86Collect();
  } finally {
    await p86RestoreFetch();
  }
  {
    const csvA = p86CsvSummary(p86d4.csvA, p86d4.jsonA);
    const csvB = p86CsvSummary(p86d4.csvB, p86d4.jsonB);
    const csvHistory = p86CsvSummary(p86d4.csvHistory, p86d4.jsonHistory);
    const csvRestore = p86CsvSummary(p86d4.csvRestore, p86d4.jsonRestore);
    const historyMatchesA = JSON.stringify(canonP82(p86d4.jsonHistory)) === JSON.stringify(canonP82(p86d4.jsonA));
    const requests = p86d4.collected.requests;
    const execs = requests.filter((r) => r.kind === "execute");
    const newExps = p86d4.expsAfter.filter((id) => !p86d4ExpsBefore.includes(id));
    const d4Ok = p86d4Create.valid && p86d4Create.created && p86d4Create.done && p86d4Create.selected && p86d4Create.contextSynced && p86d4DetectorReady
      && p86d4.flags.p1 && p86d4.flags.e1 && p86d4.flags.p2 && p86d4.flags.e2 && p86d4.flags.history && p86d4.flags.restore
      && p86d4.reportA && p86d4.reportB && p86d4.reportA !== p86d4.reportB
      && p86d4.derivedA && p86d4.derivedB && p86d4.derivedA !== p86d4.derivedB
      && p86d4.stateHistory.result_source === "history"
      && p86d4.stateHistory.result_report_id === p86d4.reportA
      && p86d4.stateHistory.report_select === p86d4.reportA
      && p86d4.stateHistory.child_hidden === true && p86d4.stateHistory.child_disabled === true
      && p86d4.jsonHistory.report_id === p86d4.reportA
      && historyMatchesA
      && p86d4.csvHistory === p86d4.csvA
      && p86WindowsMatch(csvHistory, 10)
      && p86d4.stateRestore.result_source === "recompute"
      && p86d4.stateRestore.result_report_id === p86d4.reportB
      && p86d4.stateRestore.report_select === p86d4.reportB
      && p86d4.stateRestore.child_hidden === false
      && p86d4.stateRestore.child_title.includes(p86d4.derivedB)
      && p86d4.jsonRestore.report_id === p86d4.reportB
      && JSON.stringify(p86d4.jsonRestore) === JSON.stringify(p86d4.jsonB)
      && p86d4.csvRestore === p86d4.csvB
      && p86WindowsMatch(csvRestore, 11)
      && p86d4.openState && p86d4.openState.opened === true
      && p86d4.openState.experiment_select === p86d4.derivedB
      && p86d4.openState.exp_status.includes(`实验 ${p86d4.derivedB} `)
      && p86d4.openState.eng_notice.includes("已切换到新实验")
      && execs.length === 2
      && p86d4.flags.restoreClick && p86d4.collected.previews.length === 3
      && p86d4.collected.reports.length === 1
      && JSON.stringify(p86d4.afterA.report_ids) === JSON.stringify([p86d4.reportA])
      && JSON.stringify(p86d4.afterB.report_ids) === JSON.stringify([p86d4.reportA, p86d4.reportB].sort())
      && JSON.stringify(p86d4.afterHistory.report_ids) === JSON.stringify([p86d4.reportA, p86d4.reportB].sort())
      && JSON.stringify(p86d4.afterRestore.report_ids) === JSON.stringify([p86d4.reportA, p86d4.reportB].sort())
      && newExps.length === 2 && newExps.includes(p86d4.derivedA) && newExps.includes(p86d4.derivedB)
      && p84CoreEqual(p86d4Before, p86d4.afterA)
      && p84CoreEqual(p86d4Before, p86d4.afterB)
      && p84CoreEqual(p86d4Before, p86d4.afterHistory)
      && p84CoreEqual(p86d4Before, p86d4.afterRestore);
    check("p86-d4: 两次反馈改窗后打开第一份历史报告，选择对比下载属于第一份且旧入口隐藏，恢复第二份后打开第二个派生实验",
      d4Ok,
      {
        create: p86d4Create,
        report_a: p86d4.reportA,
        report_b: p86d4.reportB,
        derived_a: p86d4.derivedA,
        derived_b: p86d4.derivedB,
        flags: p86d4.flags,
        state_b: p86d4.stateB,
        state_history: p86d4.stateHistory,
        state_restore: p86d4.stateRestore,
        open_state: p86d4.openState,
        json_history_report_id: p86d4.jsonHistory?.report_id,
        json_history_equals_a: historyMatchesA,
        csv_history_equals_a: p86d4.csvHistory === p86d4.csvA,
        json_restore_equals_b: JSON.stringify(p86d4.jsonRestore) === JSON.stringify(p86d4.jsonB),
        csv_restore_equals_b: p86d4.csvRestore === p86d4.csvB,
        a_b_csv_identical: JSON.stringify(csvA.rows) === JSON.stringify(csvB.rows),
        csv_history_rows: csvHistory.rows,
        requests: { execute: execs.length, report_get: p86d4.collected.reports.length },
        reports: {
          after_a: p86d4.afterA?.report_ids,
          after_b: p86d4.afterB?.report_ids,
          after_history: p86d4.afterHistory?.report_ids,
          after_restore: p86d4.afterRestore?.report_ids,
        },
        new_experiments: newExps,
        parent_core_unchanged: p84CoreEqual(p86d4Before, p86d4.afterRestore),
      });
    p86Evidence.d4 = {
      exp_id: "p86-d4",
      report_id_a: p86d4.reportA,
      report_id_b: p86d4.reportB,
      derived_a: p86d4.derivedA,
      derived_b: p86d4.derivedB,
      flags: p86d4.flags,
      state_a: p86d4.stateA,
      state_b: p86d4.stateB,
      state_history: p86d4.stateHistory,
      state_restore: p86d4.stateRestore,
      open_state: p86d4.openState,
      json_a: p86d4.jsonA,
      json_b: p86d4.jsonB,
      json_history: p86d4.jsonHistory,
      json_restore: p86d4.jsonRestore,
      csv_a_rows: csvA.rows,
      csv_b_rows: csvB.rows,
      csv_history_rows: csvHistory.rows,
      csv_restore_rows: csvRestore.rows,
      a_b_csv_identical: JSON.stringify(csvA.rows) === JSON.stringify(csvB.rows),
      json_history_equals_a: historyMatchesA,
      csv_history_equals_a: p86d4.csvHistory === p86d4.csvA,
      json_restore_equals_b: JSON.stringify(p86d4.jsonRestore) === JSON.stringify(p86d4.jsonB),
      csv_restore_equals_b: p86d4.csvRestore === p86d4.csvB,
      requests: p86d4.collected.requests,
      executes: p86d4.collected.executes,
      report_samples: p86d4.collected.reports,
      report_sets: {
        after_a: p86d4.afterA?.report_ids,
        after_b: p86d4.afterB?.report_ids,
        after_history: p86d4.afterHistory?.report_ids,
        after_restore: p86d4.afterRestore?.report_ids,
      },
      experiments: { before: p86d4ExpsBefore.length, after: p86d4.expsAfter.length, new: newExps },
      parent_core_unchanged: p84CoreEqual(p86d4Before, p86d4.afterRestore),
    };
  }

  // --- D5: suspended history report GET vs offline L; list failure reload --
  stepLabel = "p86-d5";
  await p86RestoreFetch();
  const p86d5Create = await p84CreateExperiment(p84Path, "p86-d5");
  const p86d5DetectorReady = await s.waitFor(`[...document.querySelectorAll("#analysis-detector-select option")].some((o) => o.value === "hd")`, 15000);
  await p85SetReadout();
  const p86d5Before = await p84Snapshot("p86-d5");
  const p86d5ExpsBefore = await p84AllExperimentIds();
  await p86InstallFetch({});
  const p86d5 = {
    collected: null, afterA: null, afterB: null, afterL: null, afterRelease: null,
    afterListFail: null, afterListOk: null, expsAfter: [],
    reportA: "", reportB: "", reportL: "",
    stateReading: null, stateL: null, stateRelease: null, stateBeforeListFail: null,
    stateListFail: null, stateListOk: null,
    jsonL: null, csvL: "", jsonLAgain: null, jsonLAfterList: null, csvLAfterList: "",
    flags: {},
  };
  try {
    await click(s, "#analysis-preview-btn");
    p86d5.flags.p1 = await p85WaitPreviewDone(1);
    await click(s, "#analysis-execute-btn");
    p86d5.flags.e1 = await p85WaitExecDone(1);
    await s.waitFor(`document.getElementById("analysis-result-source")?.dataset?.source === "recompute" && Boolean(document.getElementById("analysis-result-source")?.dataset?.reportId)`, 15000);
    const colA = await p86Collect();
    p86d5.reportA = colA.executes[0]?.real_response?.data?.detail?.report_id || "";
    await s.waitFor(`document.getElementById("analysis-report-select")?.value === ${JSON.stringify(p86d5.reportA)}`, 10000);
    p86d5.afterA = await p84Snapshot("p86-d5");

    await typeInto(s, "#analysis-bandwidth-mhz", "51");
    await click(s, "#analysis-preview-btn");
    p86d5.flags.p2 = await p85WaitPreviewDone(2);
    await click(s, "#analysis-execute-btn");
    p86d5.flags.e2 = await p85WaitExecDone(2);
    const colB = await p86Collect();
    p86d5.reportB = colB.executes[1]?.real_response?.data?.detail?.report_id || "";
    await s.waitFor(
      `document.getElementById("analysis-result-source")?.dataset?.reportId === ${JSON.stringify(p86d5.reportB)} && document.getElementById("analysis-report-select")?.value === ${JSON.stringify(p86d5.reportB)}`,
      15000,
    );
    p86d5.afterB = await p84Snapshot("p86-d5");
    const d5OptionReady = await s.waitFor(
      `[...document.querySelectorAll("#analysis-report-select option")].some((o) => o.value === ${JSON.stringify(p86d5.reportA)})`,
      15000,
    );
    if (!d5OptionReady) throw new Error("p86-d5 first report option missing");

    await s.eval(`(() => { window.__p86State.holdReportId = ${JSON.stringify(p86d5.reportA)}; return true; })()`);
    await p86SelectOptionOnce("#analysis-report-select", p86d5.reportA);
    p86d5.flags.reading = await s.waitFor(
      `typeof window.__p86ReleaseReport === "function" && (document.getElementById("analysis-notice")?.textContent || "").includes("正在读取历史报告")`,
      15000,
    );
    if (!p86d5.flags.reading) throw new Error("p86-d5 suspended history read not entered");
    p86d5.stateReading = await p86PanelState();

    await click(s, "#analysis-run-btn");
    p86d5.flags.offline = await s.waitFor(
      `(window.__p86Analysis || []).length >= 1 && (document.getElementById("analysis-notice")?.textContent || "").includes("离线分析完成") && document.getElementById("analysis-result-source")?.dataset?.source === "offline"`,
      30000,
    );
    if (!p86d5.flags.offline) throw new Error("p86-d5 offline analysis not shown");
    const colL = await p86Collect();
    p86d5.reportL = colL.analysis[0]?.data?.report_id || "";
    p86d5.afterL = await p84Snapshot("p86-d5");
    p86d5.jsonL = JSON.parse(await p86Export("d5-l-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d5.csvL = await p86Export("d5-l-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    p86d5.stateL = await p86PanelState();

    const reportHandledBefore = colL.report_handled;
    await p86ReleaseReport();
    p86d5.flags.release = await s.waitFor(
      `(window.__p86Report || []).length >= 1 && (window.__p86ReportHandled || 0) >= ${reportHandledBefore + 1}`,
      20000,
    );
    p86d5.stateRelease = await p86PanelState();
    p86d5.afterRelease = await p84Snapshot("p86-d5");
    p86d5.jsonLAgain = JSON.parse(await p86Export("d5-l-release-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d5.stateBeforeListFail = await p86PanelState();

    const preFail = await p86Collect();
    await s.eval(`(() => { window.__p86State.failListNext = true; return true; })()`);
    await click(s, "#analysis-reload-reports-btn");
    p86d5.flags.listFail = await s.waitFor(
      `(window.__p86List || []).some((item) => item.simulated === true) && (window.__p86ListHandled || 0) >= ${preFail.list_handled + 1}`,
      20000,
    );
    p86d5.stateListFail = await p86PanelState();
    p86d5.afterListFail = await p84Snapshot("p86-d5");

    const preOk = await p86Collect();
    const realListCount = preOk.lists.filter((item) => item.simulated === false).length;
    await click(s, "#analysis-reload-reports-btn");
    p86d5.flags.listOk = await s.waitFor(
      `(window.__p86List || []).filter((item) => item.simulated === false).length >= ${realListCount + 1} && (window.__p86ListHandled || 0) >= ${preOk.list_handled + 1}`,
      20000,
    );
    p86d5.stateListOk = await p86PanelState();
    p86d5.afterListOk = await p84Snapshot("p86-d5");
    p86d5.jsonLAfterList = JSON.parse(await p86Export("d5-l-list-json", "#analysis-export-json-btn", (f) => f.endsWith(".json")));
    p86d5.csvLAfterList = await p86Export("d5-l-list-csv", "#analysis-export-csv-btn", (f) => f.endsWith(".csv"));
    p86d5.expsAfter = await p84AllExperimentIds();
    p86d5.collected = await p86Collect();
  } finally {
    await p86RestoreFetch();
  }
  {
    const csvL = p86CsvSummary(p86d5.csvL, p86d5.jsonL);
    const csvLAfterList = p86CsvSummary(p86d5.csvLAfterList, p86d5.jsonLAfterList);
    const requests = p86d5.collected.requests;
    const execs = requests.filter((r) => r.kind === "execute");
    const analyses = requests.filter((r) => r.kind === "analysis");
    const realLists = p86d5.collected.lists.filter((item) => item.simulated === false);
    const simLists = p86d5.collected.lists.filter((item) => item.simulated === true);
    const d5Ok = p86d5Create.valid && p86d5Create.created && p86d5Create.done && p86d5Create.selected && p86d5Create.contextSynced && p86d5DetectorReady
      && p86d5.flags.p1 && p86d5.flags.e1 && p86d5.flags.p2 && p86d5.flags.e2
      && p86d5.flags.reading && p86d5.flags.offline && p86d5.flags.release && p86d5.flags.listFail && p86d5.flags.listOk
      && p86d5.reportA && p86d5.reportB && p86d5.reportL
      && p86d5.reportL !== p86d5.reportA && p86d5.reportL !== p86d5.reportB
      && p86d5.stateReading.result_source === ""
      && p86d5.stateReading.result_report_id === ""
      && p86d5.stateReading.report_select === ""
      && p86d5.stateReading.export_json_disabled === true
      && p86d5.stateReading.child_hidden === true
      && p86d5.stateL.result_source === "offline"
      && p86d5.stateL.result_report_id === p86d5.reportL
      && p86d5.stateL.report_select === ""
      && p86d5.stateL.compare_summary.includes("尚无比对结果")
      && p86d5.stateL.child_hidden === true
      && p86d5.jsonL.report_id === p86d5.reportL
      && (p86d5.jsonL.comparison === null || p86d5.jsonL.comparison === undefined)
      && csvL.row_count >= 1 && !csvL.has_report_id_column
      && JSON.stringify(p86d5.stateRelease) === JSON.stringify(p86d5.stateL)
      && p86d5.jsonLAgain.report_id === p86d5.reportL
      && JSON.stringify(p86d5.jsonLAgain) === JSON.stringify(p86d5.jsonL)
      && JSON.stringify(p86d5.stateListFail) === JSON.stringify(p86d5.stateBeforeListFail)
      && p86d5.stateListOk.result_source === "offline"
      && p86d5.stateListOk.result_report_id === p86d5.reportL
      && p86d5.stateListOk.report_select === ""
      && p86d5.stateListOk.notice === p86d5.stateBeforeListFail.notice
      && p86d5.stateListOk.table_text === p86d5.stateBeforeListFail.table_text
      && p86d5.stateListOk.compare_summary === p86d5.stateBeforeListFail.compare_summary
      && p86d5.stateListOk.result_source_text === p86d5.stateBeforeListFail.result_source_text
      && p86d5.stateListOk.report_options.includes(p86d5.reportA)
      && p86d5.stateListOk.report_options.includes(p86d5.reportB)
      && !p86d5.stateListOk.report_options.includes(p86d5.reportL)
      && p86d5.stateListOk.report_options.filter((id) => id === p86d5.reportA).length === 1
      && p86d5.stateListOk.report_options.filter((id) => id === p86d5.reportB).length === 1
      && p86d5.jsonLAfterList.report_id === p86d5.reportL
      && JSON.stringify(p86d5.jsonLAfterList) === JSON.stringify(p86d5.jsonL)
      && p86d5.csvLAfterList === p86d5.csvL
      && csvLAfterList.row_count >= 1 && csvLAfterList.rows.every((row) => row.detector === "hd"
        && row.slot >= 4 && row.slot < 6 && Boolean(row.new))
      && execs.length === 2 && analyses.length === 1
      && p86d5.collected.reports.length === 1
      && realLists.length >= 3 && simLists.length === 1
      && JSON.stringify(p86d5.afterA.report_ids) === JSON.stringify([p86d5.reportA])
      && JSON.stringify(p86d5.afterB.report_ids) === JSON.stringify([p86d5.reportA, p86d5.reportB].sort())
      && JSON.stringify(p86d5.afterL.report_ids) === JSON.stringify([p86d5.reportA, p86d5.reportB].sort())
      && JSON.stringify(p86d5.afterRelease.report_ids) === JSON.stringify([p86d5.reportA, p86d5.reportB].sort())
      && JSON.stringify(p86d5.afterListFail.report_ids) === JSON.stringify([p86d5.reportA, p86d5.reportB].sort())
      && JSON.stringify(p86d5.afterListOk.report_ids) === JSON.stringify([p86d5.reportA, p86d5.reportB].sort())
      && JSON.stringify(p86d5ExpsBefore) === JSON.stringify(p86d5.expsAfter)
      && p84CoreEqual(p86d5Before, p86d5.afterA)
      && p84CoreEqual(p86d5Before, p86d5.afterB)
      && p84CoreEqual(p86d5Before, p86d5.afterL)
      && p84CoreEqual(p86d5Before, p86d5.afterRelease)
      && p84CoreEqual(p86d5Before, p86d5.afterListFail)
      && p84CoreEqual(p86d5Before, p86d5.afterListOk);
    check("p86-d5: 挂起旧历史读取释放后仍为离线 L，列表失败与重载后结果选择提示导出一致且无重复",
      d5Ok,
      {
        create: p86d5Create,
        report_a: p86d5.reportA,
        report_b: p86d5.reportB,
        report_l: p86d5.reportL,
        flags: p86d5.flags,
        state_reading: p86d5.stateReading,
        state_l: p86d5.stateL,
        state_release: p86d5.stateRelease,
        state_before_list_fail: p86d5.stateBeforeListFail,
        state_list_fail: p86d5.stateListFail,
        state_list_ok: p86d5.stateListOk,
        json_l_report_id: p86d5.jsonL?.report_id,
        csv_l_rows: csvL.rows,
        requests: { execute: execs.length, analysis: analyses.length, report_get: p86d5.collected.reports.length, list_real: realLists.length, list_simulated: simLists.length },
        report_sets: {
          after_b: p86d5.afterB?.report_ids,
          after_l: p86d5.afterL?.report_ids,
          after_release: p86d5.afterRelease?.report_ids,
          after_list_fail: p86d5.afterListFail?.report_ids,
          after_list_ok: p86d5.afterListOk?.report_ids,
        },
        experiments: { before: p86d5ExpsBefore.length, after: p86d5.expsAfter.length },
        parent_core_unchanged: p84CoreEqual(p86d5Before, p86d5.afterListOk),
      });
    p86Evidence.d5 = {
      exp_id: "p86-d5",
      report_id_a: p86d5.reportA,
      report_id_b: p86d5.reportB,
      report_id_l: p86d5.reportL,
      flags: p86d5.flags,
      state_reading: p86d5.stateReading,
      state_l: p86d5.stateL,
      state_release: p86d5.stateRelease,
      state_before_list_fail: p86d5.stateBeforeListFail,
      state_list_fail: p86d5.stateListFail,
      state_list_ok: p86d5.stateListOk,
      json_l: p86d5.jsonL,
      json_l_again: p86d5.jsonLAgain,
      json_l_after_list: p86d5.jsonLAfterList,
      csv_l_rows: csvL.rows,
      csv_l_after_list_rows: csvLAfterList.rows,
      requests: p86d5.collected.requests,
      executes: p86d5.collected.executes,
      analysis_samples: p86d5.collected.analysis,
      list_samples: p86d5.collected.lists,
      report_samples: p86d5.collected.reports,
      report_sets: {
        after_b: p86d5.afterB?.report_ids,
        after_l: p86d5.afterL?.report_ids,
        after_release: p86d5.afterRelease?.report_ids,
        after_list_fail: p86d5.afterListFail?.report_ids,
        after_list_ok: p86d5.afterListOk?.report_ids,
      },
      experiments: { before: p86d5ExpsBefore.length, after: p86d5.expsAfter.length },
      parent_core_unchanged: p84CoreEqual(p86d5Before, p86d5.afterListOk),
    };
  }

  // --- Reopen isolated SQLite and compare all P8.6 experiments/reports -----
  stepLabel = "p86-reopen";
  await p86RestoreFetch();
  const p86Snapshots = {
    "p86-d1": p86d1AfterRelease,
    "p86-d2-empty": p86d2Empty.after,
    "p86-d2-conflict": p86d2Conflict.after,
    "p86-d3": p86d3.afterRestore,
    "p86-d4": p86d4.afterRestore,
    "p86-d5": p86d5.afterListOk,
  };
  const p86HashesBefore = {};
  for (const expId of Object.keys(p86Snapshots)) p86HashesBefore[expId] = await p85HashReports(expId);
  const p86DerivedBefore = await p85DerivedProvenance([p86d3.derivedA, p86d4.derivedA, p86d4.derivedB]);
  const p86AllExpsBefore = await p84AllExperimentIds();
  await s.send("Page.navigate", { url: "about:blank" });
  try { server.kill(); } catch { /* ignore */ }
  await sleep(500);
  server = spawnServer();
  await waitHttp(`${BASE}/health`);
  const p86AllExpsAfter = await p84AllExperimentIds();
  const p86ReopenExpsOk = JSON.stringify(p86AllExpsAfter) === JSON.stringify(p86AllExpsBefore);
  for (const expId of Object.keys(p86Snapshots)) {
    const reopened = await p84Snapshot(expId);
    const before = p86Snapshots[expId];
    const reopenedHashes = await p85HashReports(expId);
    const hashesEqual = Object.keys(p86HashesBefore[expId]).length > 0
      && JSON.stringify(Object.entries(reopenedHashes).sort()) === JSON.stringify(Object.entries(p86HashesBefore[expId]).sort());
    p86Evidence.reopen[expId] = {
      core_unchanged: p84CoreEqual(before, reopened),
      reports_equal: JSON.stringify(before.report_ids) === JSON.stringify(reopened.report_ids),
      report_ids: reopened.report_ids,
      report_hashes_before: p86HashesBefore[expId],
      report_hashes_after: reopenedHashes,
      report_hashes_equal: hashesEqual,
      commit_id: reopened.commit_id,
      version: reopened.version,
    };
  }
  const p86DerivedAfter = await p85DerivedProvenance([p86d3.derivedA, p86d4.derivedA, p86d4.derivedB]);
  p86Evidence.reopen.derived = {
    before: p86DerivedBefore,
    after: p86DerivedAfter,
    provenance_equal: JSON.stringify(p86DerivedBefore) === JSON.stringify(p86DerivedAfter),
  };
  const p86ReopenOk = p86ReopenExpsOk
    && Object.values(p86Evidence.reopen)
      .filter((item) => item && typeof item === "object" && "core_unchanged" in item)
      .every((item) => item.core_unchanged && item.reports_equal && item.report_hashes_equal)
    && p86Evidence.reopen.derived.provenance_equal;
  check("p86-reopen: 关库重开后 P8.6 实验与报告 ID、逐份报告内容与派生实验来源一致",
    p86ReopenOk,
    {
      experiments_equal: p86ReopenExpsOk,
      experiments: p86AllExpsAfter.length,
      details: p86Evidence.reopen,
    });
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);

  check("select: 原生键盘选择无回退", selectFallbacks === 0, { selectFallbacks });
  await click(s, "#analysis-recompute-section");
  await sleep(150);
  evidence.screenshot = await screenshot(s, "cvsim-p7-recompute-panel.png");
  const errs = { errors: s.errors, console: s.consoleErrors, external: s.externalRequests };
  check("page: 无脚本异常、无控制台错误、无外部请求",
    errs.errors.length === 0 && errs.console.length === 0 && errs.external.length === 0, errs);
  evidence.console = errs;
  check("checks complete", true, { total: checks.length });
  evidence.checks = checks;
  evidence.status = "passed";
} catch (err) {
  check("probe did not crash", false, `[${stepLabel}] ${String(err && err.stack ? err.stack : err)}`);
  evidence.fatal = `[${stepLabel}] ${String(err && err.stack ? err.stack : err)}`;
  evidence.status = "failed";
} finally {
  for (const s of sessions) { try { await s.close(); } catch { /* ignore */ } }
  for (const proc of [edge, server]) {
    try {
      if (proc && proc.exitCode === null) {
        proc.kill();
        await Promise.race([
          new Promise((resolve) => proc.once("exit", resolve)),
          sleep(2000),
        ]);
      }
    } catch { /* ignore */ }
  }
  if (failures.length && evidence.status !== "failed") evidence.status = "failed";
  try {
    evidence.checks = checks.map((c) => ({ ...c }));
    evidence.browser = browserVersion;
    evidence.generated_at = new Date().toISOString();
    fs.writeFileSync(REPORT_PATH, JSON.stringify(evidence, null, 2));
  } catch { /* ignore */ }
  for (const dir of [tmpRoot, path.join(process.env.TEMP || "/tmp", profile)]) {
    for (let attempt = 0; attempt < 15; attempt += 1) {
      try {
        fs.rmSync(dir, { recursive: true, force: true });
        if (!fs.existsSync(dir)) break;
      } catch { /* retry while handles close */ }
      await sleep(200);
    }
  }
  console.log(`\n${failures.length ? "FAILED" : "PASSED"}: ${checks.length - failures.length}/${checks.length} checks`);
  if (failures.length) console.log("failures:", failures.join(" | "));
  process.exit(failures.length ? 1 : 0);
}
