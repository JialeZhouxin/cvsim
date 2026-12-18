/* P5 C2 real browser probe — engineering panel, waveforms, pause/restart/export.
 *
 * Uses only page controls (CDP pointer/keyboard/file input/downloads) against
 * an isolated uvicorn process and temporary database. Exit 0 = pass.
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { port, spawnBrowser, uvicornPath } from "./probe_env.mjs";

const PORT = port(8837, "PROBE_PORT");
const CDP_PORT = port(9355, "PROBE_CDP_PORT");
const ROOT = process.cwd();
const BASE = `http://127.0.0.1:${PORT}`;
const DOCS_DIR = process.env.PROBE_REPORT_DIR
  ? path.resolve(process.env.PROBE_REPORT_DIR)
  : path.join(ROOT, "docs/architecture");
fs.mkdirSync(DOCS_DIR, { recursive: true });
const REPORT_PATH = path.join(DOCS_DIR, "cvsim-p5-engineering-probe.json");
const XINGQI = path.join(ROOT, "tests/fixtures/p5/xingqi_v1.json");
const SIX = path.join(ROOT, "tests/fixtures/p5/six_path_v1.json");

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

async function scrollCanvas(s) {
  await s.eval(`(() => {
    const panel = document.querySelector(".canvas-panel") || document.querySelector("#canvas-wrap");
    if (panel) panel.scrollIntoView({ block: "start", inline: "nearest" });
    return true;
  })()`);
  await sleep(40);
}

async function stableSvgRect(s, selector) {
  let prev = null;
  for (let i = 0; i < 10; i += 1) {
    const cur = await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { x: b.left + b.width / 2, y: b.top + b.height / 2, vw: window.innerWidth, vh: window.innerHeight };
    })()`);
    if (!cur) throw new Error(`${s.label}: selector not found: ${selector}`);
    if (prev && Math.abs(cur.x - prev.x) < 0.02 && Math.abs(cur.y - prev.y) < 0.02) return cur;
    prev = cur;
    await sleep(60);
  }
  return prev;
}

async function clickSvg(s, selector) {
  await scrollCanvas(s);
  const r = await stableSvgRect(s, selector);
  await clickAt(s, r.x, r.y);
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

async function setChecked(s, selector, checked) {
  const cur = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.checked`);
  if (cur === checked) return true;
  await click(s, selector);
  await sleep(80);
  return (await s.eval(`document.querySelector(${JSON.stringify(selector)})?.checked`)) === checked;
}

async function loadInputFile(s, filePath) {
  const doc = await s.send("DOM.getDocument", { depth: -1 });
  const node = await s.send("DOM.querySelector", { nodeId: doc.root.nodeId, selector: "#load-input" });
  if (!node.nodeId) throw new Error("file input #load-input not found");
  await s.send("DOM.setFileInputFiles", { files: [path.resolve(filePath)], nodeId: node.nodeId });
  await sleep(500);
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
  const booted = await s.waitFor(`document.querySelectorAll(".palette-item").length === 12`, 30000);
  if (!booted) throw new Error("network workbench did not boot");
}

async function nodeIds(s) {
  return s.eval(`[...document.querySelectorAll(".network-node")].map((n) => n.dataset.id)`);
}

async function addDevice(s, kind) {
  const before = await nodeIds(s);
  await click(s, `.palette-item[data-kind="${kind}"]`);
  const grew = await s.waitFor(`document.querySelectorAll(".network-node").length > ${before.length}`, 6000);
  if (!grew) throw new Error(`adding ${kind} failed`);
  const after = await nodeIds(s);
  return after.find((id) => !before.includes(id));
}

async function connect(s, aInst, aPort, bInst, bPort) {
  const before = await s.eval(`document.querySelectorAll(".wire").length`);
  await clickSvg(s, `.port[data-instance="${aInst}"][data-port="${aPort}"]`);
  await sleep(40);
  await clickSvg(s, `.port[data-instance="${bInst}"][data-port="${bPort}"]`);
  await sleep(70);
  const wires = await s.eval(`document.querySelectorAll(".wire").length`);
  if (wires <= before) {
    throw new Error(`connect ${aInst}.${aPort}->${bInst}.${bPort} failed: ${await text(s, "#canvas-status")}`);
  }
}

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "cvsim-p5-eng-probe-"));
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
const profile = `.probe-edge-eng-${Date.now()}`;
const edge = spawnBrowser(spawn, CDP_PORT, { profileTag: profile });
const sessions = [];
let browserVersion = null;

try {
  await waitHttp(`${BASE}/health`);
  const versionResp = await waitHttp(`http://127.0.0.1:${CDP_PORT}/json/version`);
  browserVersion = (await versionResp.json()).Browser || "unknown";
  evidence.browser = browserVersion;
  evidence.viewport = { width: 1440, height: 1000 };

  const s = await Session.open("network.html", "engineering");
  sessions.push(s);
  await setupDownloads(s, downloads);
  await boot(s);
  check("boot: 工程面板加载", await s.eval(`!!document.getElementById("engineering-body") && !!document.getElementById("eng-device-select")`));

  // 1. Build two-path from blank via palette and real port clicks.
  const src = await addDevice(s, "coherent");
  const bs = await addDevice(s, "beamsplitter");
  const dly = await addDevice(s, "delay");
  const hd = await addDevice(s, "homodyne");
  await click(s, "#fit-btn");
  await sleep(150);
  await connect(s, src, "out", bs, "in0");
  await connect(s, bs, "out0", hd, "in");
  await connect(s, bs, "out1", dly, "in");
  await connect(s, dly, "out", bs, "in1");
  await sleep(220);
  // Wait until engineering panel sees the new devices and validates.
  const optsReady = await s.waitFor(`document.querySelectorAll("#eng-device-select option").length >= 2`, 8000);
  check("build: 从空白搭建两路并出现探测器与延时线", optsReady && (await nodeIds(s)).length === 4,
    { src, bs, dly, hd });

  // 2. Delay selection shows nominal slots, signed deviation, total delay.
  await selectValue(s, "#eng-device-select", dly);
  const nominal = await s.eval(`document.getElementById("eng-delay-nominal")?.value`);
  const total0 = Number(await s.eval(`document.getElementById("eng-delay-total-ns")?.value`));
  await typeInto(s, "#eng-delay-deviation-ns", "0.1");
  await sleep(250);
  const dev1 = Number(await s.eval(`document.getElementById("eng-delay-deviation-ns")?.value`));
  const total1 = Number(await s.eval(`document.getElementById("eng-delay-total-ns")?.value`));
  check("delay: 显示名义槽数、带符号偏差与总时延",
    Number.isFinite(total0) && Math.abs((total1 - total0) - 0.1) < 1e-6 && dev1 === 0.1,
    { nominal, total0, total1, dev1 });
  // Undo/redo restores delay deviation.
  await click(s, "#eng-undo-btn");
  await sleep(180);
  const afterUndo = Number(await s.eval(`document.getElementById("eng-delay-deviation-ns")?.value`));
  await click(s, "#eng-redo-btn");
  await sleep(180);
  const afterRedo = Number(await s.eval(`document.getElementById("eng-delay-deviation-ns")?.value`));
  check("undo/redo: 工程配置撤销重做", Math.abs(afterUndo) < 1e-12 && afterRedo === 0.1,
    { afterUndo, afterRedo });
  await typeInto(s, "#eng-delay-deviation-ns", "0");
  await sleep(200);

  // 3. Receiver chain fields and shared LO (one definition only).
  await selectValue(s, "#eng-device-select", hd);
  const sharedLoCount = await s.eval(`document.querySelectorAll("#eng-lo-power-mw").length`);
  const receiverVisible = await s.eval(`!document.getElementById("eng-receiver-section").hidden`);
  const loPower = await s.eval(`document.getElementById("eng-lo-power-mw")?.value`);
  const bw = await s.eval(`document.getElementById("eng-bandwidth-mhz")?.value`);
  check("receiver: 展开本振、混频、PD、跨阻、带宽与 ADC，共享本振只定义一次",
    receiverVisible && sharedLoCount === 1 && Number(loPower) > 0 && Number(bw) > 0
    && await s.eval(`!!document.getElementById("eng-adc-enabled") && !!document.getElementById("eng-bs-t")`),
    { loPower, bw, sharedLoCount });
  // Validate and inspect actual model/capabilities.
  await click(s, "#eng-validate-btn");
  const validOk = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 15000);
  const modelText = await text(s, "#eng-model");
  const capText = await text(s, "#eng-capabilities");
  check("preview: 显示实际模型、参数来源、适用域与能力表",
    validOk && modelText.includes("strong_lo_linear_v1") && (await text(s, "#eng-source")).includes("合成")
    && capText.includes("normalized_quadrature") === false
    && capText.includes("posterior") && (await text(s, "#eng-domain")).length > 6,
    { modelText, cap: capText.slice(0, 200) });
  evidence.preview = { status: await text(s, "#eng-status"), capabilities: capText.slice(0, 300) };

  // 4. Save engineering project JSON, reopen from file input.
  await click(s, "#eng-save-btn");
  await sleep(250);
  let saved = null;
  for (let i = 0; i < 30; i += 1) {
    const files = fs.readdirSync(downloads).filter((f) => f.endsWith("-engineering.json"));
    if (files.length) {
      saved = JSON.parse(fs.readFileSync(path.join(downloads, files[0]), "utf8"));
      break;
    }
    await sleep(100);
  }
  check("save: 工程 JSON 含 engineering_project_v1、项目与工程配置",
    saved && saved.schema === "engineering_project_v1" && saved.project?.network?.instances?.length === 4
    && saved.engineering?.receivers?.[hd], saved ? { schema: saved.schema, receivers: Object.keys(saved.engineering.receivers) } : "no file");
  // Reopen through the main toolbar file input (wrapper is unwrapped by the app).
  if (saved) {
    stepLabel = "reopen-file";
    const tmpFile = path.join(tmpRoot, "saved-engineering.json");
    fs.writeFileSync(tmpFile, JSON.stringify(saved));
    await loadInputFile(s, tmpFile);
    await sleep(400);
    stepLabel = "reopen-nodes";
    await s.waitFor(`document.querySelectorAll(".network-node").length === 4`, 8000);
    stepLabel = "reopen-status";
    const reopenedStatus = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 15000);
    check("reopen: 工程文件重开后画布与接收链设置恢复", reopenedStatus && (await nodeIds(s)).length === 4,
      await text(s, "#eng-status"));
  }

  // 5. Change 55:45 -> calibration review disables run; correct back to 0.5.
  await selectValue(s, "#eng-device-select", hd);
  await typeInto(s, "#eng-bs-t", "0.55");
  const reviewOk = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("待复核")`, 15000);
  const reviewText = await text(s, "#eng-review");
  const createDisabled = await s.eval(`document.getElementById("eng-create-btn")?.disabled`);
  const runDisabled = await s.eval(`document.getElementById("eng-run-btn")?.disabled`);
  check("calibration: 55:45 触发标定失效、显示待复核并禁用运行",
    reviewOk && reviewText.includes("待复核") && createDisabled && runDisabled,
    { reviewText, createDisabled, runDisabled });
  await typeInto(s, "#eng-bs-t", "0.5");
  const corrected = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 15000);
  check("calibration: 纠正为 50:50 后恢复可运行",
    corrected && !(await s.eval(`document.getElementById("eng-create-btn")?.disabled`)),
    await text(s, "#eng-status"));

  // 6. Create engineering experiment with explicit waveform retention.
  await setChecked(s, "#eng-retain-waveforms", true);
  await typeInto(s, "#experiment-id-input", "eng-probe");
  await typeInto(s, "#setting-acquisition", "4");
  await click(s, "#eng-create-btn");
  const created = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已创建工程实验 eng-probe")`, 20000);
  check("create: 创建工程实验并复用持久实验面板", created, {
    engNotice: await text(s, "#eng-notice"),
    expNotice: await text(s, "#exp-notice"),
  });
  // Two synchronous slots: slot 0 delivers at 43 ns during slot 1.
  await click(s, "#eng-step-btn");
  await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("已完成槽 1")`, 15000);
  await click(s, "#eng-step-btn");
  const twoSlots = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("已完成槽 2")`, 15000);
  const waveReady = await s.waitFor(`document.querySelectorAll("#eng-waveform path[data-role='voltage']").length >= 1`, 10000);
  await sleep(300);
  const compareText = await text(s, "#eng-compare");
  const waveSummary = await text(s, "#eng-waveform-summary");
  const winText = await text(s, "#eng-windows");
  check("waveform: 提交两槽后显示共享时间轴波形、窗口与对比",
    twoSlots && waveReady && compareText.includes("工程读数") && waveSummary.includes("探测器")
    && winText.includes("valid=true"),
    { compareText: compareText.slice(0, 240), waveSummary, winText: winText.slice(0, 180) });
  // Pause, restart server, reload, resume, complete.
  await click(s, "#eng-pause-btn");
  await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已暂停")`, 15000);
  const beforeRestart = await serverGet("/network/experiments/eng-probe");
  check("pause: 暂停停在最后完整提交", beforeRestart.status === 200
    && beforeRestart.body.branches[0].status.phase === "paused",
    beforeRestart.body?.branches?.[0]?.status?.phase);
  try { server.kill(); } catch { /* ignore */ }
  await sleep(500);
  server = spawnServer();
  await waitHttp(`${BASE}/health`);
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);
  await s.waitFor(`[...document.querySelectorAll("#experiment-select option")].some((o) => o.value === "eng-probe")`, 15000);
  await selectValue(s, "#experiment-select", "eng-probe");
  const pausedRecovered = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已暂停")`, 15000);
  check("restart: 重启服务并刷新后恢复已暂停工程实验", pausedRecovered,
    await text(s, "#exp-status"));
  stepLabel = "resume";
  await click(s, "#eng-resume-btn");
  const completed = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 30000);
  await sleep(600);
  const finalDetail = await serverGet("/network/experiments/eng-probe");
  const finalBranch = finalDetail.body?.branches?.[0];
  check("resume: 恢复并运行至完成，提交头包含工程状态",
    completed && finalBranch?.status?.phase === "completed"
    && finalBranch?.status?.engineering?.channels?.[hd]?.archived_blocks >= 2,
    { phase: finalBranch?.status?.phase, eng: finalBranch?.status?.engineering });

  // 7. Export JSON/CSV, verify fixed upper bound and checksum.
  await click(s, "#eng-export-json-btn");
  const exportNotice = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已导出工程 JSON")`, 15000);
  let exported = null;
  for (let i = 0; i < 40; i += 1) {
    const files = fs.readdirSync(downloads).filter((f) => f.endsWith("-engineering.json") && f.includes("eng-probe"));
    if (files.length) {
      exported = JSON.parse(fs.readFileSync(path.join(downloads, files[0]), "utf8"));
      break;
    }
    await sleep(100);
  }
  check("export: JSON 固定提交上界、checksum、波形块与公开读数",
    exportNotice && exported && exported.bound_commit_id === finalBranch.commit_id
    && exported.checksum?.value && exported.row_count === exported.rows.length
    && (exported.waveform_blocks || []).length >= 2
    && exported.rows.some((r) => String(r.channel || "").endsWith(".eng") && r.valid)
    && exported.rows.every((r) => r.kind !== "record" || r.payload?.hidden !== true),
    exported ? { rows: export_checksum_summary(exported) } : "no file");
  await click(s, "#eng-export-csv-btn");
  const csvNotice = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已导出工程 CSV")`, 15000);
  let csvFile = null;
  for (let i = 0; i < 30; i += 1) {
    const files = fs.readdirSync(downloads).filter((f) => f.endsWith(".csv") && f.includes("eng-probe"));
    if (files.length) { csvFile = path.join(downloads, files[0]); break; }
    await sleep(100);
  }
  check("export: CSV 下载含工程行与波形行",
    csvNotice && csvFile && fs.readFileSync(csvFile, "utf8").includes("commit_id,row_index")
    && fs.readFileSync(csvFile, "utf8").includes("waveform"),
    csvFile ? path.basename(csvFile) : "no csv");
  evidence.export = exported ? export_checksum_summary(exported) : null;

  // Create a child branch and switch to it: the engineering view must follow
  // the selected branch instead of keeping the previous branch's rows.
  await typeInto(s, "#branch-name-input", "child");
  await click(s, "#branch-fork-btn");
  const forkOk = await s.waitFor(`(document.getElementById("exp-notice")?.textContent || "").includes("已创建分支 child")`, 15000);
  const childValue = await s.eval(`(() => [...document.querySelectorAll("#branch-select option")].find((o) => o.textContent.startsWith("child"))?.value || null)()`);
  if (childValue) await selectValue(s, "#branch-select", childValue);
  const childShown = childValue
    ? await s.waitFor(`(document.getElementById("eng-compare")?.textContent || "").includes("分支 child")`, 8000)
    : false;
  check("branch: 工程实验可创建并切换分支，工程对比随分支更新", forkOk && childShown,
    { forkOk, childValue, compare: (await text(s, "#eng-compare")).slice(0, 120) });
  const mainValue = await s.eval(`(() => [...document.querySelectorAll("#branch-select option")].find((o) => o.textContent.startsWith("main"))?.value || null)()`);
  if (mainValue) await selectValue(s, "#branch-select", mainValue);

  // 8. Import xingqi (4 detectors, 2 delays) and six-path: no hard-coded four-path assumption.
  await loadInputFile(s, XINGQI);
  await sleep(500);
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 10`, 10000);
  const xgOptions = await s.eval(`[...document.querySelectorAll("#eng-device-select option")].map((o) => o.textContent)`);
  const xgDelays = xgOptions.filter((x) => x.includes("延时线")).length;
  const xgReceivers = xgOptions.filter((x) => x.includes("零差接收链")).length;
  await s.eval(`document.querySelector("#setting-mode")`);
  await selectValue(s, "#setting-mode", "sample");
  await click(s, "#eng-validate-btn");
  const xgOk = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 20000);
  const xgModel = await text(s, "#eng-model");
  check("xingqi: 导入星启版显示 4 接收链 2 延时并校验通过",
    xgDelays === 2 && xgReceivers === 4 && xgOk
    && (xgModel.match(/strong_lo_linear/g) || []).length === 4,
    { xgDelays, xgReceivers, xgModel: xgModel.slice(0, 200) });
  evidence.xingqi = { options: xgOptions, model: xgModel.slice(0, 300) };

  await loadInputFile(s, SIX);
  await sleep(500);
  await s.waitFor(`document.querySelectorAll(".network-node").length >= 10`, 10000);
  const sixOptions = await s.eval(`[...document.querySelectorAll("#eng-device-select option")].map((o) => o.textContent)`);
  const sixDelays = sixOptions.filter((x) => x.includes("延时线")).length;
  const sixReceivers = sixOptions.filter((x) => x.includes("零差接收链")).length;
  await click(s, "#eng-validate-btn");
  const sixOk = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 20000);
  check("six-path: 导入六路网络按实际器件数显示并校验通过",
    sixDelays === 1 && sixReceivers === 2 && sixOk,
    { sixDelays, sixReceivers, status: await text(s, "#eng-status") });
  evidence.six = { options: sixOptions };

  // 9. Keyboard select no fallback, narrow viewport, screenshot, errors.
  check("select: 原生键盘选择无回退", selectFallbacks === 0, { selectFallbacks });
  await s.send("Emulation.setDeviceMetricsOverride", {
    width: 820, height: 900, deviceScaleFactor: 1, mobile: false,
  });
  await sleep(250);
  const narrowOk = await s.eval(`(() => {
    const panel = document.getElementById("engineering-panel");
    const b = panel?.getBoundingClientRect();
    return !!b && b.width > 0 && document.documentElement.scrollWidth <= window.innerWidth + 2;
  })()`);
  check("layout: 窄窗口无页面横向溢出", narrowOk);
  await s.send("Emulation.setDeviceMetricsOverride", {
    width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
  await sleep(200);
  evidence.screenshot = await screenshot(s, "cvsim-p5-engineering-panel.png");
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

function export_checksum_summary(payload) {
  return {
    schema: payload.schema,
    bound_commit_id: payload.bound_commit_id,
    row_count: payload.row_count,
    waveform_count: payload.waveform_count,
    invalid_values: payload.invalid_values?.length ?? 0,
    checksum: payload.checksum?.value?.slice(0, 16),
  };
}
