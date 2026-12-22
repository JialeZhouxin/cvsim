/* P7B B4 real browser probe — preview, execute, stale preview, pause/restart,
 * child branch compare, downloads, reopen, narrow layout. Uses page controls
 * with CDP against an isolated uvicorn process and temporary database. */
import { spawn } from "node:child_process";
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
  if (value !== String(targetValue)) {
    selectFallbacks += 1;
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
  return s.waitFor(`document.querySelectorAll(".palette-item").length === 12`, 30000);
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
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 6`, 10000);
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
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 6`, 10000);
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
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 6`, 10000);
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
  await selectValue(s, "#analysis-detector-select", "hd_i");
  await sleep(600);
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
  await click(s, "#analysis-compare-btn");
  const compareDone = await s.waitFor(`(document.getElementById("analysis-compare-summary")?.textContent || "").includes("首次分歧")`, 20000);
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
