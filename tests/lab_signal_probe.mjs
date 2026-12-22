/* P8 E1 real browser probe — signal graph canvas, receiver expansion, errors,
 * save/reopen, closed-loop run/pause/restart/resume, policy branch, window
 * recompute, timeline/API reconciliation, exports, narrow view and old entry.
 * Uses real page controls through CDP against an isolated uvicorn process with
 * an isolated experiment database in .probe-p8-<unique>/ under the repo root. */
import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { spawnBrowser, uvicornPath } from "./probe_env.mjs";

async function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

const PORT = process.env.PROBE_PORT ? Number(process.env.PROBE_PORT) : await freePort();
const CDP_PORT = process.env.PROBE_CDP_PORT
  ? Number(process.env.PROBE_CDP_PORT)
  : await freePort();
const ROOT = process.cwd();
const BASE = `http://127.0.0.1:${PORT}`;
const DOCS_DIR = process.env.PROBE_REPORT_DIR
  ? path.resolve(process.env.PROBE_REPORT_DIR)
  : path.join(ROOT, "docs/architecture");
fs.mkdirSync(DOCS_DIR, { recursive: true });
const REPORT_PATH = path.join(DOCS_DIR, "cvsim-p8-signal-probe.json");
const OLD_V1_FIXTURE = path.join(ROOT, "tests/fixtures/p5/receiver.json");
const DUAL_CHAIN_FIXTURE = path.join(ROOT, "tests/fixtures/p8_1/dual_control_chain_v2.json");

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

async function click(s, selector) {
  for (let attempt = 0; attempt < 4; attempt += 1) {
    const found = await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      el.scrollIntoView({ block: "center", inline: "center" });
      return true;
    })()`);
    if (!found) throw new Error(`${s.label}: selector not found: ${selector}`);
    await sleep(70);
    const r = await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      const b = el.getBoundingClientRect();
      const x = b.left + b.width / 2;
      const y = b.top + b.height / 2;
      const hit = document.elementFromPoint(x, y);
      return { x, y, ok: Boolean(hit && (hit === el || el.contains(hit))) };
    })()`);
    if (!r) throw new Error(`${s.label}: selector disappeared: ${selector}`);
    if (r.ok) {
      await clickAt(s, r.x, r.y);
      return;
    }
    await sleep(120);
  }
  throw new Error(`${s.label}: selector not clickable: ${selector}`);
}

async function clickFast(s, selector) {
  const r = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    el.scrollIntoView({ block: "center", inline: "center" });
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
  })()`);
  if (!r) throw new Error(`${s.label}: selector not found: ${selector}`);
  await s.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: r.x, y: r.y, button: "none" });
  await s.send("Input.dispatchMouseEvent", { type: "mousePressed", x: r.x, y: r.y, button: "left", buttons: 1, clickCount: 1 });
  await s.send("Input.dispatchMouseEvent", { type: "mouseReleased", x: r.x, y: r.y, button: "left", buttons: 0, clickCount: 1 });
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

async function stableSvgRect(s, selector) {
  let prev = null;
  for (let i = 0; i < 12; i += 1) {
    const cur = await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
    })()`);
    if (!cur) throw new Error(`${s.label}: selector not found: ${selector}`);
    if (prev && Math.abs(cur.x - prev.x) < 0.02 && Math.abs(cur.y - prev.y) < 0.02) return cur;
    prev = cur;
    await sleep(60);
  }
  return prev;
}

async function scrollSignalCanvas(s) {
  await s.eval(`(() => {
    const panel = document.getElementById("signal-canvas-wrap") || document.getElementById("signal-panel");
    if (panel) panel.scrollIntoView({ block: "center", inline: "nearest" });
    return true;
  })()`);
  await sleep(40);
}

async function clickSignalSvg(s, selector) {
  await scrollSignalCanvas(s);
  const r = await stableSvgRect(s, selector);
  await clickAt(s, r.x, r.y);
}

async function zoomSignalOut(s, steps = 6) {
  await scrollSignalCanvas(s);
  for (let i = 0; i < steps; i += 1) {
    const r = await s.eval(`(() => {
      const el = document.querySelector("#signal-canvas");
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { x: b.left + b.width / 2, y: b.top + b.height / 2 };
    })()`);
    if (!r) throw new Error(`${s.label}: signal canvas not found`);
    await s.send("Input.dispatchMouseEvent", {
      type: "mouseWheel", x: r.x, y: r.y, deltaX: 0, deltaY: 120,
    });
    await sleep(40);
  }
}

async function clickSignalNode(s, id) {
  await scrollSignalCanvas(s);
  const r = await stableSvgRect(s, `.signal-network-node[data-id="${id}"] .node-body`);
  await clickAt(s, r.x, r.y);
  return r;
}

async function clickOpticalNode(s, id) {
  await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(`.network-node[data-id="${id}"]`)});
    if (el) el.scrollIntoView({ block: "center", inline: "center" });
    return true;
  })()`);
  await sleep(80);
  const box = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(`.network-node[data-id="${id}"]`)});
    if (!el) return null;
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + 12 };
  })()`);
  if (!box) throw new Error(`${s.label}: optical node not found: ${id}`);
  await clickAt(s, box.x, box.y);
  await sleep(100);
}

async function setOpticalAlpha(s, id, re, im) {
  await clickOpticalNode(s, id);
  await s.waitFor(`!!document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-re')`, 5000);
  await typeInto(s, '#inspector .param-field[data-param="alpha"] .param-complex-re', String(re));
  await typeInto(s, '#inspector .param-field[data-param="alpha"] .param-complex-im', String(im));
  await sleep(200);
}

async function clickSvg(s, selector) {
  await s.eval(`(() => {
    const panel = document.querySelector("#canvas-wrap") || document.querySelector(".canvas-panel");
    if (panel) panel.scrollIntoView({ block: "center", inline: "nearest" });
    return true;
  })()`);
  await sleep(40);
  const r = await stableSvgRect(s, selector);
  await clickAt(s, r.x, r.y);
}

async function nodeIds(s) {
  return s.eval(`[...document.querySelectorAll(".network-node")].map((n) => n.dataset.id)`);
}

async function addDevice(s, kind) {
  const before = await nodeIds(s);
  await click(s, `.palette-item[data-kind="${kind}"]`);
  const grew = await s.waitFor(`document.querySelectorAll(".network-node").length > ${before.length}`, 8000);
  if (!grew) throw new Error(`adding optical ${kind} failed`);
  const after = await nodeIds(s);
  return after.find((id) => !before.includes(id));
}

async function connectOptical(s, aInst, aPort, bInst, bPort) {
  const before = await s.eval(`document.querySelectorAll(".wire").length`);
  await clickSvg(s, `.port[data-instance="${aInst}"][data-port="${aPort}"]`);
  await sleep(45);
  await clickSvg(s, `.port[data-instance="${bInst}"][data-port="${bPort}"]`);
  await sleep(90);
  const wires = await s.eval(`document.querySelectorAll(".wire").length`);
  if (wires <= before) {
    throw new Error(`optical connect ${aInst}.${aPort}->${bInst}.${bPort} failed: ${await text(s, "#canvas-status")}`);
  }
}

async function signalNodeIds(s) {
  return s.eval(`[...document.querySelectorAll(".signal-network-node")].map((n) => n.dataset.id)`);
}

async function signalConnections(s) {
  return s.eval(`[...document.querySelectorAll("#signal-connections .signal-connection-row")].map((row) => ({
    id: row.dataset.connectionId,
    text: row.textContent || "",
  }))`);
}

async function findConnection(s, left, right) {
  const rows = await signalConnections(s);
  const hit = rows.find((row) => row.text.includes(left) && row.text.includes(right));
  return hit ? hit.id : null;
}

async function removeConnection(s, left, right) {
  const id = await findConnection(s, left, right);
  if (!id) throw new Error(`signal connection ${left} -> ${right} not found: ${JSON.stringify(await signalConnections(s))}`);
  await click(s, `[data-remove-conn="${id}"]`);
  await sleep(120);
  return id;
}

async function connectSignal(s, aInst, aPort, bInst, bPort, expectGrow = true) {
  const before = (await signalConnections(s)).length;
  await clickSignalSvg(s, `.signal-port[data-instance="${aInst}"][data-port="${aPort}"]`);
  await sleep(80);
  await clickSignalSvg(s, `.signal-port[data-instance="${bInst}"][data-port="${bPort}"]`);
  await sleep(120);
  const rows = await signalConnections(s);
  if (expectGrow && rows.length <= before) {
    throw new Error(`signal connect ${aInst}.${aPort}->${bInst}.${bPort} failed: ${await text(s, "#signal-status")}`);
  }
  return rows;
}

async function waitSignalValid(s, timeoutMs = 20000) {
  return s.waitFor(
    `(document.getElementById("signal-summary")?.textContent || "").includes("校验通过")`
    + ` && (document.getElementById("eng-status")?.textContent || "").includes("校验通过")`,
    timeoutMs,
  );
}

async function waitSignalDiagnostic(s, code, timeoutMs = 15000) {
  return s.waitFor(
    `(document.getElementById("signal-diagnostics")?.textContent || "").includes(${JSON.stringify(code)})`,
    timeoutMs,
  );
}

async function waitNewDownload(downloads, before, predicate, timeoutMs = 10000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const files = fs.readdirSync(downloads);
    for (const name of files) {
      if (before.has(name) || !predicate(name)) continue;
      const full = path.join(downloads, name);
      try {
        const stat = fs.statSync(full);
        if (stat.size > 0) {
          await sleep(120);
          return full;
        }
      } catch { /* still writing */ }
    }
    await sleep(100);
  }
  return null;
}

function clearDownloads() {
  try {
    for (const name of fs.readdirSync(downloads)) {
      fs.rmSync(path.join(downloads, name), { force: true, recursive: true });
    }
  } catch { /* ignore */ }
}

function hasForbiddenKeys(value, forbidden) {
  if (Array.isArray(value)) return value.some((item) => hasForbiddenKeys(item, forbidden));
  if (value && typeof value === "object") {
    return Object.entries(value).some(([key, item]) => {
      if (forbidden.includes(key)) {
        // Public rows may carry an explicit hidden:false marker; hidden samples themselves are forbidden.
        if (key === "hidden" && item === false) return false;
        return true;
      }
      return hasForbiddenKeys(item, forbidden);
    });
  }
  return false;
}

function approx(a, b, tol = 1e-12) {
  return Number.isFinite(Number(a)) && Number.isFinite(Number(b)) && Math.abs(Number(a) - Number(b)) <= tol * Math.max(1, Math.abs(Number(b)));
}

const hasEnvRoot = Boolean(
  process.env.CVSIM_EXPERIMENT_DB && process.env.PROBE_REPORT_DIR,
);
const runRoot = hasEnvRoot
  ? path.dirname(path.resolve(process.env.PROBE_REPORT_DIR))
  : fs.mkdtempSync(path.join(ROOT, ".probe-p8-"));
const ownRoot = !hasEnvRoot;
const downloads = path.join(runRoot, "downloads");
fs.mkdirSync(downloads, { recursive: true });
const envDb = process.env.CVSIM_EXPERIMENT_DB
  ? path.resolve(process.env.CVSIM_EXPERIMENT_DB)
  : path.join(runRoot, "experiments.db");
const envLocal = process.env.CVSIM_LOCAL_DIR
  ? path.resolve(process.env.CVSIM_LOCAL_DIR)
  : path.join(runRoot, "local");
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
const profile = `.probe-edge-p8-${Date.now()}`;
const edge = spawnBrowser(spawn, CDP_PORT, { profileTag: profile });
const sessions = [];
let browserVersion = null;

try {
  await waitHttp(`${BASE}/health`);
  const versionResp = await waitHttp(`http://127.0.0.1:${CDP_PORT}/json/version`);
  browserVersion = (await versionResp.json()).Browser || "unknown";
  evidence.browser = browserVersion;
  evidence.viewport = { width: 1440, height: 1000 };
  evidence.isolation = {
    port: PORT,
    cdp_port: CDP_PORT,
    run_root: path.relative(ROOT, runRoot),
    experiment_db: path.relative(ROOT, envDb),
    local_dir: path.relative(ROOT, envLocal),
    report_dir: path.relative(ROOT, DOCS_DIR),
  };

  const s = await Session.open("network.html", "signal");
  sessions.push(s);
  await setupDownloads(s, downloads);
  const bootOk = await boot(s);
  const paletteInfo = await s.eval(`(() => {
    const groups = [...document.querySelectorAll("#signal-palette .signal-palette-group")];
    const items = [...document.querySelectorAll("#signal-palette .signal-palette-item")];
    return {
      groups: groups.map((g) => g.dataset.signal),
      itemCount: items.length,
      sample: items[0]?.textContent || "",
      hasMeta: !!document.querySelector('#signal-palette .signal-palette-item .signal-palette-item__ports'),
    };
  })()`);
  check("boot: 网络工作台、信号器件库四类与工程/分析面板加载", bootOk
    && await s.eval(`!!document.getElementById("signal-panel") && !!document.getElementById("engineering-panel") && !!document.getElementById("eng-analysis")`)
    && paletteInfo.groups.length === 4
    && ["optical", "analog", "digital", "control"].every((k) => paletteInfo.groups.includes(k))
    && paletteInfo.itemCount === 16
    && paletteInfo.sample.includes("光"),
    paletteInfo);

  // 1. Build the two-branch experiment from blank using the optical palette.
  stepLabel = "optical-build";
  const srcA = await addDevice(s, "coherent");
  const srcB = await addDevice(s, "coherent");
  const pm = await addDevice(s, "phase");
  const hdA = await addDevice(s, "homodyne");
  const hdB = await addDevice(s, "homodyne");
  await click(s, "#fit-btn");
  await sleep(150);
  await connectOptical(s, srcA, "out", hdA, "in");
  await connectOptical(s, srcB, "out", pm, "in");
  await connectOptical(s, pm, "out", hdB, "in");
  await setOpticalAlpha(s, srcA, "1", "0");
  await setOpticalAlpha(s, srcB, "0.5", "0.2");
  await clickOpticalNode(s, srcB);
  const alphaB = await s.eval(`({
    re: document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-re')?.value,
    im: document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-im')?.value,
  })`);
  const engOptionsReady = await s.waitFor(`document.querySelectorAll("#eng-device-select option").length >= 2`, 10000);
  const opticalIds = await nodeIds(s);
  check("build: 从光学器件库放置两路非零相干光、相移器与两个零差接收链并接线",
    engOptionsReady && opticalIds.length === 5
    && [srcA, srcB, pm, hdA, hdB].every((id) => opticalIds.includes(id))
    && Number(alphaB.re) === 0.5 && Number(alphaB.im) === 0.2,
    { srcA, srcB, pm, hdA, hdB, alphaB });

  // 2. Configure HD1 receiver: finite PD responsivity and 8-bit +/-5 V ADC.
  stepLabel = "engineering-config";
  await selectValue(s, "#eng-device-select", hdA);
  await typeInto(s, "#eng-pd-minus-r", "2e-8");
  await typeInto(s, "#eng-pd-plus-r", "2e-8");
  await typeInto(s, "#eng-adc-bits", "8");
  await typeInto(s, "#eng-adc-vmin", "-5");
  await typeInto(s, "#eng-adc-vmax", "5");
  const adcEnabledOk = await setChecked(s, "#eng-adc-enabled", true);
  await sleep(250);
  const engForm = await s.eval(`({
    device: document.getElementById("eng-device-select")?.value,
    pdMinus: document.getElementById("eng-pd-minus-r")?.value,
    pdPlus: document.getElementById("eng-pd-plus-r")?.value,
    adcEnabled: document.getElementById("eng-adc-enabled")?.checked,
    adcBits: document.getElementById("eng-adc-bits")?.value,
    adcVmin: document.getElementById("eng-adc-vmin")?.value,
    adcVmax: document.getElementById("eng-adc-vmax")?.value,
  })`);
  check("engineering: HD1 配置响应度 2e-8 A/W 与 8 位 ±5V ADC",
    adcEnabledOk && engForm.device === hdA
    && Number(engForm.pdMinus) === 2e-8 && Number(engForm.pdPlus) === 2e-8
    && engForm.adcEnabled === true && engForm.adcBits === "8"
    && Number(engForm.adcVmin) === -5 && Number(engForm.adcVmax) === 5,
    engForm);

  // 3. Signal panel selects receiver, window and target phase shifter, then expands.
  stepLabel = "signal-expand";
  await s.waitFor(`[...document.querySelectorAll("#signal-receiver-select option")].some((o) => o.value === ${JSON.stringify(hdA)})`, 10000);
  await selectValue(s, "#signal-receiver-select", hdA);
  await selectValue(s, "#signal-window-select", "slot");
  await selectValue(s, "#signal-target-select", pm);
  await click(s, "#signal-expand-btn");
  const expandedCount = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === 11`, 12000);
  const expandedValid = await waitSignalValid(s);
  const ids = await signalNodeIds(s);
  const bySuffix = (suffix) => ids.find((id) => id.endsWith(`_${suffix}`));
  const dev = {
    lo: bySuffix("lo"),
    mix: bySuffix("mix"),
    pdm: bySuffix("pdm"),
    pdp: bySuffix("pdp"),
    diff: bySuffix("diff"),
    tia: bySuffix("tia"),
    filt: bySuffix("filt"),
    adc: bySuffix("adc"),
    integ: bySuffix("integ"),
    ctrl: bySuffix("ctrl"),
    drv: bySuffix("drv"),
  };
  const bindingsText = await s.eval(`[...document.querySelectorAll("#signal-bindings .signal-binding-row")].map((r) => ({ id: r.dataset.bindingId, text: r.textContent || "" }))`);
  const capText = await s.eval(`[...document.querySelectorAll("#eng-capabilities [data-capability]")].map((n) => ({ name: n.dataset.capability, available: n.dataset.available, text: n.textContent || "" }))`);
  check("expanded: 展开 HD1 为 11 个独立器件、绑定物理叶与目标相移器并通过闭环校验",
    expandedCount && expandedValid
    && Object.values(dev).every(Boolean)
    && bindingsText.length === 2
    && bindingsText.some((b) => b.text.includes(`${dev.mix}.signal`) && b.text.includes(`${hdA}.in`))
    && bindingsText.some((b) => b.text.includes(`${dev.drv}.out`) && b.text.includes(`${pm}.theta`))
    && capText.some((c) => c.name === "engineering_window_control" && c.available === "true"),
    { dev, ids, bindings: bindingsText.map((b) => b.text), capabilities: capText.map((c) => c.name) });

  // Port metadata in canvas, inspector and node label.
  stepLabel = "port-metadata";
  const portLabel = await s.eval(`(() => {
    const node = document.querySelector('.signal-network-node[data-id="${dev.mix}"]');
    const labels = node ? [...node.querySelectorAll(".port-label")].map((n) => n.textContent) : [];
    const port = document.querySelector('.signal-port[data-instance="${dev.mix}"][data-port="signal"]');
    return {
      labels,
      direction: port?.dataset.direction,
      signal: port?.dataset.signal,
      unit: port?.dataset.unit,
      title: port?.querySelector("title")?.textContent || "",
    };
  })()`);
  await clickSignalNode(s, dev.mix);
  const inspectorPort = await s.eval(`(() => {
    const li = [...document.querySelectorAll("#signal-inspector .port-list li")];
    const first = li.find((n) => n.dataset.port === "signal");
    return {
      count: li.length,
      text: first?.textContent || "",
      direction: first?.dataset.direction,
      signal: first?.dataset.signal,
      unit: first?.dataset.unit,
    };
  })()`);
  check("ports: 画布与检查器展示端口名称、方向、类型与单位",
    portLabel.labels.some((t) => t.includes("signal") && t.includes("光") && t.includes("optical_field") && t.includes("◀"))
    && portLabel.direction === "in" && portLabel.signal === "optical" && portLabel.unit === "optical_field"
    && portLabel.title.includes("方向 in") && portLabel.title.includes("类型 optical") && portLabel.title.includes("单位 optical_field")
    && inspectorPort.count === 4
    && inspectorPort.text.includes("名称 signal") && inspectorPort.text.includes("方向 in")
    && inspectorPort.text.includes("类型 optical") && inspectorPort.text.includes("单位 optical_field"),
    { portLabel, inspectorPort });

  // 4. Collapse and re-expand receiver chain.
  stepLabel = "collapse-expand";
  await selectValue(s, "#signal-receiver-select", hdA);
  await click(s, "#signal-collapse-btn");
  const collapsedCount = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === 0`, 10000);
  const collapsedValid = await waitSignalValid(s);
  const collapsedSummary = await text(s, "#signal-summary");
  await selectValue(s, "#signal-receiver-select", hdA);
  await selectValue(s, "#signal-window-select", "slot");
  await selectValue(s, "#signal-target-select", pm);
  await click(s, "#signal-expand-btn");
  const reexpanded = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === 11`, 12000);
  const reexpandedValid = await waitSignalValid(s);
  const reexpandedIds = await signalNodeIds(s);
  const reexpandedBySuffix = (suffix) => reexpandedIds.find((id) => id.endsWith(`_${suffix}`));
  const reDev = {
    lo: reexpandedBySuffix("lo"),
    mix: reexpandedBySuffix("mix"),
    pdm: reexpandedBySuffix("pdm"),
    pdp: reexpandedBySuffix("pdp"),
    diff: reexpandedBySuffix("diff"),
    tia: reexpandedBySuffix("tia"),
    filt: reexpandedBySuffix("filt"),
    adc: reexpandedBySuffix("adc"),
    integ: reexpandedBySuffix("integ"),
    ctrl: reexpandedBySuffix("ctrl"),
    drv: reexpandedBySuffix("drv"),
  };
  Object.assign(dev, reDev);
  await clickSignalNode(s, dev.pdm);
  const pdAfterReexpand = await s.eval(`document.getElementById(${JSON.stringify(`signal-param-${dev.pdm}-responsivity_a_per_w`)})?.value`);
  await clickSignalNode(s, dev.adc);
  const adcAfterReexpand = await s.eval(`({ bits: document.getElementById(${JSON.stringify(`signal-param-${dev.adc}-bits`)})?.value, vmin: document.getElementById(${JSON.stringify(`signal-param-${dev.adc}-vmin`)})?.value, vmax: document.getElementById(${JSON.stringify(`signal-param-${dev.adc}-vmax`)})?.value })`);
  check("collapse/expand: 折叠恢复快捷接收链并可重新展开，保留 PD 与 ADC 参数",
    collapsedCount && collapsedValid && collapsedSummary.includes("0 器件")
    && reexpanded && reexpandedValid
    && Number(pdAfterReexpand) === 2e-8
    && adcAfterReexpand.bits === "8" && Number(adcAfterReexpand.vmin) === -5 && Number(adcAfterReexpand.vmax) === 5,
    { collapsedSummary, pdAfterReexpand, adcAfterReexpand });

  // 5. Place, duplicate, undo, redo and delete signal devices.
  stepLabel = "palette-ops";
  const beforePlace = (await signalNodeIds(s)).length;
  await click(s, '#signal-palette .signal-palette-item[data-kind="adder"]');
  const placed = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === ${beforePlace + 1}`, 8000);
  const placedIds = await signalNodeIds(s);
  const added = placedIds.find((id) => !reexpandedIds.includes(id));
  const placedNotice = await text(s, "#signal-status");
  await click(s, "#signal-duplicate-btn");
  const duplicated = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === ${beforePlace + 2}`, 8000);
  const dupIds = await signalNodeIds(s);
  const copyId = dupIds.find((id) => !placedIds.includes(id));
  const dupNotice = await text(s, "#signal-status");
  await click(s, "#signal-undo-btn");
  const undone = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === ${beforePlace + 1} && !document.querySelector('.signal-network-node[data-id="${copyId}"]')`, 8000);
  await click(s, "#signal-redo-btn");
  const redone = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === ${beforePlace + 2} && !!document.querySelector('.signal-network-node[data-id="${copyId}"]')`, 8000);
  await clickSignalNode(s, copyId);
  await click(s, "#signal-delete-btn");
  const deletedCopy = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === ${beforePlace + 1} && !document.querySelector('.signal-network-node[data-id="${copyId}"]')`, 8000);
  await clickSignalNode(s, added);
  await click(s, "#signal-delete-btn");
  const deletedAdded = await s.waitFor(`document.querySelectorAll(".signal-network-node").length === ${beforePlace} && !document.querySelector('.signal-network-node[data-id="${added}"]')`, 8000);
  const opsValid = await waitSignalValid(s);
  check("palette-ops: 放置、复制、撤销、重做、删除器件并恢复校验",
    placed && duplicated && undone && redone && deletedCopy && deletedAdded && opsValid
    && placedNotice.includes("已放置") && dupNotice.includes("已复制为"),
    { added, copyId, placedNotice, dupNotice });

  // 6. Fault cases: optical -> ADC type mismatch, wrong unit, missing LO, instantaneous loop.
  stepLabel = "fault-type";
  await connectSignal(s, dev.mix, "diff", dev.adc, "in");
  const typeDiagOk = await waitSignalDiagnostic(s, "signal_type_mismatch");
  const typeDiag = await s.eval(`(() => {
    const btn = document.querySelector('#signal-diagnostics .signal-diagnostic[data-code="signal_type_mismatch"]');
    const nodes = [...document.querySelectorAll(".signal-network-node.has-error")].map((n) => n.dataset.id);
    const ports = [...document.querySelectorAll(".signal-port.is-error")].map((p) => p.dataset.instance + "." + p.dataset.port);
    return {
      sourceInstance: btn?.dataset.sourceInstance || "",
      sourcePort: btn?.dataset.sourcePort || "",
      targetInstance: btn?.dataset.targetInstance || "",
      targetPort: btn?.dataset.targetPort || "",
      nodes,
      ports,
      conns: [...document.querySelectorAll("#signal-connections .signal-connection-row")].map((r) => r.textContent || ""),
      summary: document.getElementById("signal-summary")?.textContent || "",
    };
  })()`);
  evidence.type_error_screenshot = await screenshot(s, "cvsim-p8-signal-error.png");
  check("fault/type: 光输出直连 ADC 报类型不匹配，高亮源端与目标端并保留草稿",
    typeDiagOk
    && typeDiag.sourceInstance === dev.mix && typeDiag.sourcePort === "diff"
    && typeDiag.targetInstance === dev.adc && typeDiag.targetPort === "in"
    && typeDiag.nodes.includes(dev.mix) && typeDiag.nodes.includes(dev.adc)
    && typeDiag.ports.includes(`${dev.mix}.diff`) && typeDiag.ports.includes(`${dev.adc}.in`)
    && typeDiag.conns.some((t) => t.includes(`${dev.mix}.diff`) && t.includes(`${dev.adc}.in`))
    && typeDiag.summary.includes("校验未通过"),
    typeDiag);
  await removeConnection(s, `${dev.mix}.diff`, `${dev.adc}.in`);
  const typeFixed = await waitSignalValid(s);

  stepLabel = "fault-unit";
  await clickSignalNode(s, dev.filt);
  const filtFcDisplayed = await s.eval(`document.getElementById(${JSON.stringify(`signal-param-${dev.filt}-fc_hz`)})?.value`);
  await typeInto(s, `#signal-param-${dev.filt}-unit`, "A");
  const unitDiagOk = await waitSignalDiagnostic(s, "incompatible_units");
  const unitDiag = await s.eval(`(() => {
    const btn = document.querySelector('#signal-diagnostics .signal-diagnostic[data-code="incompatible_units"]');
    const nodes = [...document.querySelectorAll(".signal-network-node.has-error")].map((n) => n.dataset.id);
    const ports = [...document.querySelectorAll(".signal-port.is-error")].map((p) => p.dataset.instance + "." + p.dataset.port);
    return {
      sourceInstance: btn?.dataset.sourceInstance || "",
      sourcePort: btn?.dataset.sourcePort || "",
      targetInstance: btn?.dataset.targetInstance || "",
      targetPort: btn?.dataset.targetPort || "",
      nodes,
      ports,
      unitValue: document.getElementById(${JSON.stringify(`signal-param-${dev.filt}-unit`)})?.value,
      summary: document.getElementById("signal-summary")?.textContent || "",
      conns: [...document.querySelectorAll("#signal-connections .signal-connection-row")].map((r) => r.textContent || ""),
    };
  })()`);
  check("fault/unit: 滤波输出单位改为 A 报单位不兼容，高亮源端与目标端且保留草稿值",
    typeFixed && unitDiagOk
    && Boolean(unitDiag.sourceInstance) && Boolean(unitDiag.targetInstance)
    && unitDiag.nodes.includes(unitDiag.sourceInstance) && unitDiag.nodes.includes(unitDiag.targetInstance)
    && unitDiag.ports.includes(`${unitDiag.sourceInstance}.${unitDiag.sourcePort}`)
    && unitDiag.ports.includes(`${unitDiag.targetInstance}.${unitDiag.targetPort}`)
    && unitDiag.unitValue === "A" && unitDiag.summary.includes("校验未通过")
    && unitDiag.conns.some((t) => t.includes(`${dev.filt}.out`) && t.includes(`${dev.adc}.in`)),
    { filtFcDisplayed, ...unitDiag });
  await typeInto(s, `#signal-param-${dev.filt}-unit`, "any");
  const unitFixed = await waitSignalValid(s);

  stepLabel = "fault-lo";
  await removeConnection(s, `${dev.lo}.out`, `${dev.mix}.lo`);
  const loDiagOk = await waitSignalDiagnostic(s, "missing_input");
  const loDiag = await s.eval(`(() => {
    const nodes = [...document.querySelectorAll(".signal-network-node.has-error")].map((n) => n.dataset.id);
    const ports = [...document.querySelectorAll(".signal-port.is-error")].map((p) => p.dataset.instance + "." + p.dataset.port);
    return {
      nodes,
      ports,
      conns: [...document.querySelectorAll("#signal-connections .signal-connection-row")].map((r) => r.textContent || ""),
      summary: document.getElementById("signal-summary")?.textContent || "",
    };
  })()`);
  check("fault/lo: 漏接本振报缺少输入，高亮混频器本振输入并保留缺线草稿",
    unitFixed && loDiagOk
    && loDiag.nodes.includes(dev.mix) && loDiag.ports.includes(`${dev.mix}.lo`)
    && !loDiag.conns.some((t) => t.includes(`${dev.lo}.out`) && t.includes(`${dev.mix}.lo`))
    && loDiag.summary.includes("校验未通过"),
    loDiag);
  await connectSignal(s, dev.lo, "out", dev.mix, "lo");
  const loFixed = await waitSignalValid(s);

  stepLabel = "fault-cycle";
  await removeConnection(s, `${dev.ctrl}.out`, `${dev.drv}.in`);
  await connectSignal(s, dev.drv, "out", dev.drv, "in");
  const cycleDiagOk = await waitSignalDiagnostic(s, "causal_cycle");
  const cycleDiag = await s.eval(`(() => {
    const btn = document.querySelector('#signal-diagnostics .signal-diagnostic[data-code="causal_cycle"]');
    const nodes = [...document.querySelectorAll(".signal-network-node.has-error")].map((n) => n.dataset.id);
    const ports = [...document.querySelectorAll(".signal-port.is-error")].map((p) => p.dataset.instance + "." + p.dataset.port);
    return {
      nodes,
      ports,
      source: btn?.dataset.sourceInstance || "",
      target: btn?.dataset.targetInstance || "",
      conns: [...document.querySelectorAll("#signal-connections .signal-connection-row")].map((r) => r.textContent || ""),
      detail: document.getElementById("signal-diagnostics")?.textContent || "",
      summary: document.getElementById("signal-summary")?.textContent || "",
    };
  })()`);
  check("fault/cycle: 驱动输出接自身输入报瞬时因果环，高亮两端端口并保留草稿",
    loFixed && cycleDiagOk
    && cycleDiag.nodes.includes(dev.drv)
    && cycleDiag.ports.includes(`${dev.drv}.out`) && cycleDiag.ports.includes(`${dev.drv}.in`)
    && cycleDiag.conns.some((t) => t.includes(`${dev.drv}.out`) && t.includes(`${dev.drv}.in`))
    && cycleDiag.summary.includes("校验未通过")
    && cycleDiag.detail.includes("causal_cycle"),
    cycleDiag);
  await removeConnection(s, `${dev.drv}.out`, `${dev.drv}.in`);
  await connectSignal(s, dev.ctrl, "out", dev.drv, "in");
  const cycleFixed = await waitSignalValid(s);
  const finalBindings = await s.eval(`[...document.querySelectorAll("#signal-bindings .signal-binding-row")].map((r) => r.textContent || "")`);
  check("fault/repair: 四类失败修复后恢复校验通过并保留全部连线与绑定",
    cycleFixed && finalBindings.length === 2
    && (await signalConnections(s)).length === 11,
    { connections: (await signalConnections(s)).length, bindings: finalBindings.length });

  // 7. Display conversion must not round-trip write back.
  stepLabel = "conversion";
  await clickSignalNode(s, dev.filt);
  const fcDisplay0 = await s.eval(`document.getElementById(${JSON.stringify(`signal-param-${dev.filt}-fc_hz`)})?.value`);
  await typeInto(s, `#signal-param-${dev.filt}-fc_hz`, "100.123456");
  const convValid = await waitSignalValid(s);
  clearDownloads();
  const dlBeforeConv = new Set(fs.readdirSync(downloads));
  await click(s, "#eng-save-btn");
  const convFile = await waitNewDownload(downloads, dlBeforeConv, (f) => f.endsWith("-engineering.json"));
  const convSaved = convFile ? JSON.parse(fs.readFileSync(convFile, "utf8")) : null;
  const convFilt = convSaved?.signal_graph?.devices?.find((d) => d.id === dev.filt);
  await typeInto(s, `#signal-param-${dev.filt}-fc_hz`, "100");
  const convBackValid = await waitSignalValid(s);
  check("conversion: 100 MHz 显示值编辑为 100.123456 后按 100123456 Hz 完整保存，不按显示精度舍入回写",
    convValid && convBackValid && fcDisplay0 === "100"
    && convFilt?.params?.fc_hz === 100123456,
    { displayedBefore: fcDisplay0, savedFc: convFilt?.params?.fc_hz });

  // 8. Save final project, inspect, reopen from downloaded file.
  stepLabel = "save";
  await setChecked(s, "#eng-retain-waveforms", true);
  await sleep(150);
  clearDownloads();
  const dlBeforeSave = new Set(fs.readdirSync(downloads));
  await click(s, "#eng-save-btn");
  const savedFile = await waitNewDownload(downloads, dlBeforeSave, (f) => f.endsWith("-engineering.json"));
  const saved = savedFile ? JSON.parse(fs.readFileSync(savedFile, "utf8")) : null;
  const savedFilt = saved?.signal_graph?.devices?.find((d) => d.id === dev.filt);
  const savedPdm = saved?.signal_graph?.devices?.find((d) => d.id === dev.pdm);
  const savedAdc = saved?.signal_graph?.devices?.find((d) => d.id === dev.adc);
  check("save: 工程 JSON 为 engineering_project_v2，保留信号图、物理绑定、接收链设置与未舍入单位",
    Boolean(saved) && saved.schema === "engineering_project_v2"
    && saved.engineering?.version === "engineering_v2"
    && saved.engineering?.receivers?.[hdA] === undefined
    && Boolean(saved.engineering?.receivers?.[hdB])
    && saved.engineering?.storage?.retain_waveforms === true
    && saved.signal_graph?.version === "signal_graph_v1"
    && saved.signal_graph?.devices?.length === 11
    && saved.signal_graph?.connections?.length === 11
    && saved.signal_graph?.bindings?.length === 2
    && savedFilt?.params?.fc_hz === 100000000
    && Number(savedPdm?.params?.responsivity_a_per_w) === 2e-8
    && savedAdc?.params?.bits === 8 && Number(savedAdc?.params?.vmin) === -5 && Number(savedAdc?.params?.vmax) === 5,
    saved ? {
      schema: saved.schema,
      version: saved.engineering?.version,
      devices: saved.signal_graph?.devices?.length,
      connections: saved.signal_graph?.connections?.length,
      bindings: saved.signal_graph?.bindings?.length,
      receivers: Object.keys(saved.engineering?.receivers || {}),
    } : "no file");

  stepLabel = "reopen";
  if (!savedFile) throw new Error("saved engineering project file missing");
  const reopenPath = path.join(runRoot, "signal-probe-saved.json");
  fs.writeFileSync(reopenPath, JSON.stringify(saved, null, 2));
  await loadInputFile(s, reopenPath);
  const reopenedNodes = await s.waitFor(`document.querySelectorAll(".network-node").length === 5 && document.querySelectorAll(".signal-network-node").length === 11`, 12000);
  const reopenedValid = await waitSignalValid(s);
  await clickSignalNode(s, dev.filt);
  const reopenedFc = await s.eval(`document.getElementById(${JSON.stringify(`signal-param-${dev.filt}-fc_hz`)})?.value`);
  const reopenedBindings = await s.eval(`[...document.querySelectorAll("#signal-bindings .signal-binding-row")].map((r) => r.textContent || "")`);
  const reopenedTarget = await s.eval(`document.getElementById("signal-target-select")?.value`);
  const reopenedWindow = await s.eval(`document.getElementById("signal-window-select")?.value`);
  check("reopen: 从保存文件重开恢复 5 个光学器件、11 个信号器件、绑定、窗口、目标与显示单位",
    reopenedNodes && reopenedValid && reopenedFc === "100"
    && reopenedTarget === pm && reopenedWindow === "slot"
    && reopenedBindings.length === 2
    && reopenedBindings.some((t) => t.includes(`${dev.drv}.out`) && t.includes(`${pm}.theta`)),
    { reopenedFc, reopenedTarget, reopenedWindow, bindings: reopenedBindings });

  // 9. Create, run, pause and inspect timeline (waiting / pending labels).
  stepLabel = "create";
  await clickSignalNode(s, dev.filt);
  await click(s, "#eng-validate-btn");
  await waitSignalValid(s);
  await typeInto(s, "#experiment-id-input", "signal-probe");
  await typeInto(s, "#setting-acquisition", "60");
  await click(s, "#eng-create-btn");
  const created = await s.waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已创建工程实验 signal-probe")`, 25000);
  const createdDetail = await serverGet("/network/experiments/signal-probe");
  const createdBranch = createdDetail.body?.branches?.find((b) => b.branch === "main");
  const createdPlan = createdDetail.body?.metadata?.engineering?.signal_plan;
  check("create: 通过工程面板创建信号闭环实验并生成窗口控制绑定",
    created && createdDetail.status === 200
    && createdBranch?.status?.phase !== "unavailable"
    && Array.isArray(createdPlan?.window_control_bindings) && createdPlan.window_control_bindings.length >= 1,
    { phase: createdBranch?.status?.phase, bindings: createdPlan?.window_control_bindings?.length });

  stepLabel = "run-pause";
  await s.waitFor(`!document.getElementById("eng-run-btn")?.disabled`, 10000);
  await clickFast(s, "#eng-run-btn");
  const runPollStart = Date.now();
  let runObserved = false;
  while (Date.now() - runPollStart < 5000) {
    const probeDetail = await serverGet("/network/experiments/signal-probe");
    const probeBranch = probeDetail.body?.branches?.find((b) => b.branch === "main");
    const phase = probeBranch?.status?.phase;
    if (phase && phase !== "not_started") {
      runObserved = true;
      break;
    }
    await sleep(4);
  }
  await clickFast(s, "#eng-pause-btn");
  const pausedOk = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已暂停")`, 20000);
  await s.waitFor(`(document.getElementById("analysis-timeline-summary")?.textContent || "").includes("signal-probe")`, 12000);
  await sleep(400);
  const pausedDetail = await serverGet("/network/experiments/signal-probe");
  const pausedBranch = pausedDetail.body?.branches?.find((b) => b.branch === "main");
  const pausedEng = pausedBranch?.status?.engineering || {};
  const pausedTimeline = await s.eval(`(() => ({
    rows: document.querySelectorAll("#analysis-timeline-table .timeline-slot-row").length,
    instructions: [...document.querySelectorAll("#analysis-timeline-table .timeline-instruction")].map((b) => ({
      status: b.dataset.status,
      key: b.dataset.timelineKey,
      controlId: b.dataset.controlId,
      text: b.textContent || "",
    })),
    summary: document.getElementById("analysis-timeline-summary")?.textContent || "",
    firstSlot: document.querySelector("#analysis-timeline-section")?.dataset.firstEffectiveSlot || "",
  }))()`);
  const pausedStatuses = new Set(pausedTimeline.instructions.map((i) => i.status));
  const pendingControlsApi = Array.isArray(pausedEng.pending_controls_items) ? pausedEng.pending_controls_items : [];
  const pendingWindowsApi = Array.isArray(pausedEng.pending_windows) ? pausedEng.pending_windows : [];
  const statusLabelMap = {
    pending_delivery: "待交付", waiting: "等待生效", applied: "已应用", overridden: "已覆盖", invalid: "无效",
  };
  const labelsConsistent = pausedTimeline.instructions.every(
    (i) => !statusLabelMap[i.status] || i.text.includes(statusLabelMap[i.status]),
  );
  check("pause: 后台运行可暂停在完整提交，时间线区分并标注等待生效/待交付状态",
    pausedOk && pausedBranch?.status?.phase === "paused"
    && pausedBranch?.status?.completed_slots >= 1 && pausedBranch?.status?.completed_slots < 60
    && pausedTimeline.rows >= 1 && labelsConsistent
    && (pendingControlsApi.length === 0 || pausedStatuses.has("waiting"))
    && (pendingWindowsApi.length === 0 || pausedStatuses.has("pending_delivery")),
    {
      phase: pausedBranch?.status?.phase,
      completed: pausedBranch?.status?.completed_slots,
      statuses: [...pausedStatuses],
      runObserved,
      pendingControls: pendingControlsApi.length,
      pendingWindows: pendingWindowsApi.length,
      summary: pausedTimeline.summary,
    });
  evidence.paused = {
    completed_slots: pausedBranch?.status?.completed_slots,
    commit_id: pausedBranch?.commit_id,
    statuses: [...pausedStatuses],
  };

  // 10. Restart server, reopen saved project and experiment, recover paused.
  stepLabel = "restart";
  try { server.kill(); } catch { /* ignore */ }
  await sleep(500);
  server = spawnServer();
  await waitHttp(`${BASE}/health`);
  await s.send("Page.navigate", { url: `${BASE}/network.html` });
  await boot(s);
  await loadInputFile(s, reopenPath);
  await s.waitFor(`document.querySelectorAll(".network-node").length === 5 && document.querySelectorAll(".signal-network-node").length === 11`, 12000);
  await s.waitFor(`[...document.querySelectorAll("#experiment-select option")].some((o) => o.value === "signal-probe")`, 20000);
  await selectValue(s, "#experiment-select", "signal-probe");
  const pausedRecovered = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已暂停")`, 20000);
  const recoveredValid = await waitSignalValid(s);
  check("restart: 重启服务后重开工程文件与实验，恢复暂停状态与信号图",
    pausedRecovered && recoveredValid
    && (await signalNodeIds(s)).length === 11,
    await text(s, "#exp-status"));

  // 11. Policy gain branch while paused.
  stepLabel = "policy-preview";
  const mainCommitBeforePolicy = (await serverGet("/network/experiments/signal-probe")).body?.branches?.find((b) => b.branch === "main")?.commit_id;
  const pausedCompleted = pausedBranch?.status?.completed_slots || 1;
  await selectValue(s, "#analysis-change-kind", "policy");
  await typeInto(s, "#analysis-slot-start", "0");
  await typeInto(s, "#analysis-slot-stop", String(pausedCompleted));
  await typeInto(s, "#analysis-policy-target", `${pm}.theta`);
  await typeInto(s, "#analysis-policy-gain", "3");
  await typeInto(s, "#analysis-policy-offset", "0");
  await typeInto(s, "#analysis-policy-effective-slot", "");
  await selectValue(s, "#analysis-policy-random", "same");
  await typeInto(s, "#analysis-policy-branch-name", "gain-branch");
  await click(s, "#analysis-preview-btn");
  const policyPreviewOk = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 policy")`, 25000);
  const policyPreviewText = await text(s, "#analysis-preview");
  check("policy-preview: 预览显示策略分支、首次受影响槽、目标与配对依据",
    policyPreviewOk && policyPreviewText.includes("执行方式 branch")
    && policyPreviewText.includes(`${pm}.theta`)
    && policyPreviewText.includes("可配对")
    && policyPreviewText.includes("首个可能受影响：槽")
    && policyPreviewText.includes("配置生效槽")
    && policyPreviewText.includes("模型生效槽")
    && policyPreviewText.includes("实际重算起点槽")
    && policyPreviewText.includes("未来策略从生效槽起作用于后续生成的新指令"),
    policyPreviewText.slice(0, 420));

  stepLabel = "policy-execute";
  await click(s, "#analysis-execute-btn");
  const policyExecOk = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("已创建子分支 gain-branch")`, 25000);
  const childBtnVisible = await s.eval(`!(document.getElementById("analysis-open-child-btn")?.hidden)`);
  const afterPolicyDetail = await serverGet("/network/experiments/signal-probe");
  const branchNamesAfterPolicy = (afterPolicyDetail.body?.branches || []).map((b) => b.branch);
  const mainAfterPolicy = afterPolicyDetail.body?.branches?.find((b) => b.branch === "main");
  check("policy-execute: 改增益写子分支 gain-branch，父分支提交未变且可打开子分支",
    policyExecOk && childBtnVisible
    && branchNamesAfterPolicy.includes("gain-branch") && branchNamesAfterPolicy.includes("main")
    && mainAfterPolicy?.commit_id === mainCommitBeforePolicy,
    { branches: branchNamesAfterPolicy, notice: await text(s, "#analysis-notice") });

  stepLabel = "policy-child-run";
  await click(s, "#analysis-open-child-btn");
  await s.waitFor(`[...document.querySelectorAll("#branch-select option")].some((o) => o.textContent.startsWith("gain-branch"))`, 12000);
  const childValue = await s.eval(`(() => [...document.querySelectorAll("#branch-select option")].find((o) => o.textContent.startsWith("gain-branch"))?.value || null)()`);
  const mainValue = await s.eval(`(() => [...document.querySelectorAll("#branch-select option")].find((o) => o.textContent.startsWith("main"))?.value || null)()`);
  const childSelected = childValue
    ? await s.waitFor(`document.getElementById("branch-select")?.value === ${JSON.stringify(childValue)}`, 10000)
    : false;
  await sleep(500);
  const childBeforeRun = (await serverGet("/network/experiments/signal-probe")).body?.branches?.find((b) => b.branch === "gain-branch");
  if (childBeforeRun?.status?.phase !== "completed") {
    await click(s, "#exp-run-btn");
  }
  const childDone = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 90000);
  await sleep(500);
  const childDetail = await serverGet("/network/experiments/signal-probe");
  const childBranch = childDetail.body?.branches?.find((b) => b.branch === "gain-branch");
  const childApplied = childBranch?.status?.engineering?.applied_controls || [];
  const childGainOk = childApplied.some((item) => approx(item.gain, 3) && approx(item.value, 3 * item.source_value + (item.offset || 0), 1e-12));
  check("policy-child: 子分支切换并运行至完成，后续控制使用增益 3",
    Boolean(childValue) && Boolean(mainValue) && childSelected && childDone
    && childBranch?.status?.phase === "completed" && childGainOk,
    { childValue, applied: childApplied.length, gain: childApplied[0]?.gain, value: childApplied[0]?.value });

  stepLabel = "main-resume";
  await selectValue(s, "#branch-select", mainValue);
  await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已暂停")`, 12000);
  await click(s, "#eng-resume-btn");
  const mainCompleted = await s.waitFor(`(document.getElementById("exp-status")?.textContent || "").includes("阶段 已完成")`, 90000);
  await sleep(400);
  const mainDetail = await serverGet("/network/experiments/signal-probe");
  const mainBranch = mainDetail.body?.branches?.find((b) => b.branch === "main");
  const timelineRefreshed = await s.waitFor(
    `(document.getElementById("analysis-timeline-summary")?.textContent || "").includes(${JSON.stringify(String(mainBranch?.commit_id || "").slice(0, 12))})`
    + ` && !!document.querySelector('#analysis-timeline-table .timeline-slot-row[data-slot="59"]')`,
    20000,
  );
  check("resume: 切回 main 分支恢复运行并推进至完成，时间线刷新到最终提交", mainCompleted && timelineRefreshed,
    { status: await text(s, "#exp-status"), summary: await text(s, "#analysis-timeline-summary") });

  // 12. Reconcile timeline UI with raw API records and inspect statuses/locate.
  stepLabel = "timeline-api";
  const mainEng = mainBranch?.status?.engineering || {};
  const appliedApi = Array.isArray(mainEng.applied_controls) ? mainEng.applied_controls : [];
  const apiFirstEffective = appliedApi
    .map((a) => a.target_slot ?? a.applied_slot)
    .filter((v) => v !== null && v !== undefined)
    .reduce((min, v) => (min === null || v < min ? v : min), null);
  const windowResp = await serverGet("/network/experiments/signal-probe/branches/main/results?kind=window&limit=200");
  const windowRows = windowResp.body?.rows || [];
  const hdAWindow0 = windowRows.find((r) => r.slot === 0 && (r.payload?.detector === hdA || r.channel?.startsWith(`${hdA}.`) || r.device === hdA));
  const timelineUi = await s.eval(`(() => {
    const buttons = [...document.querySelectorAll("#analysis-timeline-table .timeline-instruction")];
    const rows = [...document.querySelectorAll("#analysis-timeline-table .timeline-slot-row")];
    return {
      summary: document.getElementById("analysis-timeline-summary")?.textContent || "",
      firstSlot: document.querySelector("#analysis-timeline-section")?.dataset.firstEffectiveSlot || "",
      generatedFrom: document.querySelector("#analysis-timeline-section")?.dataset.generatedFrom || "",
      buttons: buttons.map((b) => ({
        controlId: b.dataset.controlId,
        key: b.dataset.timelineKey,
        status: b.dataset.status,
        value: b.dataset.controlValue,
        windowValue: b.dataset.windowValue,
        sourceSlot: b.dataset.sourceSlot,
        targetSlot: b.dataset.targetSlot,
        targetInstance: b.dataset.targetInstance,
        targetParam: b.dataset.targetParam,
        policyVersion: b.dataset.policyVersion,
        text: b.textContent || "",
      })),
      rows: rows.map((r) => ({
        slot: r.dataset.slot,
        windowValid: r.dataset.windowValid,
        windowValue: r.dataset.windowValue,
        phaseValue: r.dataset.phaseValue,
        windowText: r.querySelector('[data-column="window"]')?.textContent || "",
        deliveryText: r.querySelector('[data-column="delivery"]')?.textContent || "",
        instructionText: r.querySelector('[data-column="instruction"]')?.textContent || "",
        readoutText: r.querySelector('[data-column="readout"]')?.textContent || "",
      })),
      detail: document.getElementById("analysis-timeline-detail")?.textContent || "",
    };
  })()`);
  const appliedMatch = appliedApi.every((item) => {
    const btn = timelineUi.buttons.find((b) => (item.control_id && b.controlId === item.control_id) || b.key === item.control_id);
    if (!btn) return false;
    return btn.status === "applied"
      && approx(btn.value, item.value, 1e-12)
      && approx(btn.windowValue, item.source_value, 1e-12)
      && Number(btn.sourceSlot) === Number(item.source_slot)
      && Number(btn.targetSlot) === Number(item.target_slot ?? item.applied_slot)
      && btn.targetInstance === item.target_instance
      && btn.targetParam === item.target_param
      && btn.policyVersion === (item.policy_version || "");
  });
  const phaseRow = appliedApi.length
    ? timelineUi.rows.find((r) => Number(r.slot) === Number(appliedApi[0].target_slot ?? appliedApi[0].applied_slot))
    : null;
  const windowUiRow = timelineUi.rows.find((r) => Number(r.slot) === 0);
  const labelsMatchApplied = timelineUi.buttons
    .filter((b) => b.status === "applied")
    .every((b) => b.text.includes("已应用"));
  check("timeline/api: 界面来源槽、窗口值/有效性、指令值、实际相移和首次生效槽与 API 原始记录一致",
    appliedApi.length > 0 && apiFirstEffective !== null
    && timelineUi.firstSlot === String(apiFirstEffective)
    && timelineUi.summary.includes(`首次生效槽 ${apiFirstEffective}`)
    && appliedMatch && labelsMatchApplied
    && Boolean(hdAWindow0)
    && Boolean(windowUiRow)
    && windowUiRow.windowValid === String(Boolean(hdAWindow0?.payload?.valid ?? hdAWindow0?.valid))
    && approx(windowUiRow.windowValue, hdAWindow0?.payload?.value ?? hdAWindow0?.value, 1e-12)
    && windowUiRow.windowText.includes("valid=")
    && Boolean(phaseRow)
    && approx(phaseRow.phaseValue, appliedApi[0].value, 1e-12)
    && timelineUi.rows.some((r) => r.readoutText && r.readoutText !== "-"),
    {
      apiFirstEffective,
      applied: appliedApi.length,
      uiFirstSlot: timelineUi.firstSlot,
      generatedFrom: timelineUi.generatedFrom,
      window0: hdAWindow0?.payload,
      phaseRow,
      statuses: [...new Set(timelineUi.buttons.map((b) => b.status))],
      summary: timelineUi.summary,
    });
  evidence.timeline = {
    first_effective_slot: apiFirstEffective,
    applied_controls: appliedApi.length,
    statuses: [...new Set(timelineUi.buttons.map((b) => b.status))],
    window0: hdAWindow0?.payload,
  };

  stepLabel = "timeline-locate";
  const appliedBtn = await s.eval(`(() => {
    const b = document.querySelector('#analysis-timeline-table .timeline-instruction[data-status="applied"]');
    if (!b) return null;
    return { controlId: b.dataset.controlId, key: b.dataset.timelineKey };
  })()`);
  if (!appliedBtn) throw new Error("no applied timeline instruction rendered");
  await click(s, `[data-timeline-key="${appliedBtn.key}"]`);
  await sleep(250);
  const located = await s.eval(`({
    detail: document.getElementById("analysis-timeline-detail")?.textContent || "",
    selectedOptical: [...document.querySelectorAll(".network-node.is-selected")].map((n) => n.dataset.id),
    selectedSignal: [...document.querySelectorAll(".signal-network-node.is-selected")].map((n) => n.dataset.id),
    canvasStatus: document.getElementById("canvas-status")?.textContent || "",
  })`);
  const bindingApi = createdPlan?.window_control_bindings?.[0] || {};
  check("timeline/locate: 点选指令定位来源窗口、受控相移器与信号控制器件",
    located.detail.includes("已应用") && located.detail.includes("来源窗口")
    && located.detail.includes(`${pm}.theta`)
    && located.selectedOptical.includes(pm)
    && located.selectedSignal.includes(bindingApi.target_device || bindingApi.controller_device)
    && located.detail.includes(bindingApi.target_device || bindingApi.controller_device || pm),
    { located, binding: bindingApi });

  stepLabel = "timeline-export";
  clearDownloads();
  const dlBeforeTimeline = new Set(fs.readdirSync(downloads));
  await click(s, "#analysis-timeline-export-btn");
  const timelineFile = await waitNewDownload(downloads, dlBeforeTimeline, (f) => f.endsWith("-timeline.json"));
  const timelineExport = timelineFile ? JSON.parse(fs.readFileSync(timelineFile, "utf8")) : null;
  const timelineExpApplied = (timelineExport?.instructions || []).filter((i) => i.status === "applied");
  check("timeline-export: 导出稳定来源、策略与时间，首次生效槽和控制值匹配，且不含隐藏样本",
    Boolean(timelineExport)
    && timelineExport.schema === "signal_timeline_export_v1"
    && timelineExport.read_only === true
    && timelineExport.source?.experiment_id === "signal-probe"
    && timelineExport.source?.branch === "main"
    && timelineExport.source?.branch_id === mainBranch?.branch_id
    && timelineExport.source?.commit_id === mainBranch?.commit_id
    && timelineExport.first_effective_slot === apiFirstEffective
    && timelineExpApplied.length === appliedApi.length
    && timelineExpApplied.every((i) => i.policy_version && i.window_name && i.target_instance && i.target_slot !== null)
    && !hasForbiddenKeys(timelineExport, ["hidden", "sample_ids", "weights", "ideal_samples", "external_samples"]),
    timelineFile ? path.basename(timelineFile) : "no file");
  evidence.timeline_export = {
    source: timelineExport?.source,
    first_effective_slot: timelineExport?.first_effective_slot,
    instructions: timelineExport?.instructions?.length,
    policy_versions: timelineExport?.policy_versions,
  };

  // 13. Branch comparison (gain branch vs main) and branch-comparison export.
  stepLabel = "branch-compare";
  await selectValue(s, "#analysis-detector-select", hdB);
  await sleep(500);
  await s.waitFor(`[...document.querySelectorAll("#analysis-compare-branch option")].some((o) => o.value === "gain-branch")`, 12000);
  await selectValue(s, "#analysis-compare-branch", "gain-branch");
  await click(s, "#analysis-compare-btn");
  const compareOk = await s.waitFor(`(document.getElementById("analysis-compare-summary")?.textContent || "").includes("首次分歧")`, 25000);
  await sleep(400);
  const compareSummary = await text(s, "#analysis-compare-summary");
  const compareRows = await s.eval(`document.querySelectorAll("#analysis-compare-table tbody tr.analysis-compare-row").length`);
  const configDiffPolicy = await text(s, "#analysis-config-diff");
  check("branch-compare: 增益子分支与 main 并排对比显示配置差异、首次分歧与配对依据",
    compareOk && compareRows > 0
    && compareSummary.includes("首次分歧")
    && compareSummary.includes("配对依据")
    && configDiffPolicy.includes("policy"),
    {
      summary: compareSummary.slice(0, 360),
      diff: configDiffPolicy.slice(0, 220),
      rows: compareRows,
      notice: await text(s, "#analysis-notice"),
      detector: await s.eval(`document.getElementById("analysis-detector-select")?.value || ""`),
      compareValue: await s.eval(`document.getElementById("analysis-compare-branch")?.value || ""`),
    });
  clearDownloads();
  const dlBeforeCompare = new Set(fs.readdirSync(downloads));
  await click(s, "#analysis-export-json-btn");
  const compareFile = await waitNewDownload(downloads, dlBeforeCompare, (f) => f === "branch-comparison.json" || f.endsWith("-analysis.json"));
  const compareExport = compareFile ? JSON.parse(fs.readFileSync(compareFile, "utf8")) : null;
  check("branch-compare-export: 导出分支对比 JSON，含配对依据与首次分歧且不含隐藏样本",
    Boolean(compareExport) && compareExport.paired === true
    && compareExport.summary?.first_divergence
    && !hasForbiddenKeys(compareExport, ["hidden", "ideal_samples", "external_samples"]),
    compareFile ? path.basename(compareFile) : "no file");

  // 14. Window change closed-loop recompute on main branch.
  stepLabel = "window-preview";
  // The selected channel now travels with the window change request; switch
  // back to the receiver that actually owns the bound control window.
  await selectValue(s, "#analysis-detector-select", hdA);
  await sleep(400);
  const mainCommitBeforeWindow = mainBranch?.commit_id;
  await selectValue(s, "#analysis-change-kind", "window");
  await typeInto(s, "#analysis-slot-start", "0");
  await typeInto(s, "#analysis-slot-stop", "6");
  // Ensure control window editor changes the bound "slot" window to 0..30 ns.
  await typeInto(s, "#analysis-window-name-0", "slot");
  await typeInto(s, "#analysis-window-start-0", "0");
  await typeInto(s, "#analysis-window-stop-0", "30");
  await click(s, "#analysis-preview-btn");
  const windowPreviewOk = await s.waitFor(`(document.getElementById("analysis-preview")?.textContent || "").includes("类别 window")`, 60000);
  const windowPreviewText = await text(s, "#analysis-preview");
  check("window-preview: 改控制窗预览显示闭环重算、需新实验、首次受影响槽与资源估计",
    windowPreviewOk
    && windowPreviewText.includes("前馈重算 是")
    && windowPreviewText.includes("新实验 是")
    && windowPreviewText.includes("首个可能受影响：槽")
    && windowPreviewText.includes("配置生效槽 0")
    && windowPreviewText.includes("模型生效槽 0")
    && windowPreviewText.includes("实际重算起点槽 0")
    && windowPreviewText.includes("冻结配置变更自槽 0 生效并完整重算")
    && windowPreviewText.includes("资源估计")
    && windowPreviewText.includes("变更摘要：window")
    && windowPreviewText.includes("slot["),
    { preview: windowPreviewText.slice(0, 520), notice: await text(s, "#analysis-notice") });

  stepLabel = "window-execute";
  await click(s, "#analysis-execute-btn");
  const windowExecOk = await s.waitFor(`(document.getElementById("analysis-notice")?.textContent || "").includes("本次重算已完成")`, 120000);
  await sleep(700);
  const windowNotice = await text(s, "#analysis-notice");
  const windowCompareSummary = await text(s, "#analysis-compare-summary");
  const mainAfterWindow = (await serverGet("/network/experiments/signal-probe")).body?.branches?.find((b) => b.branch === "main");
  const windowCompareRows = await s.eval(`document.querySelectorAll("#analysis-compare-table tbody tr.analysis-compare-row").length`);
  const windowChildTitle = await s.eval(`document.getElementById("analysis-open-child-btn")?.title || ""`);
  const reportsResp = await serverGet("/network/experiments/signal-probe/branches/main/recompute/reports");
  const reportItems = reportsResp.body?.reports || [];
  const windowReportItem = reportItems.find((r) => r.kind === "recompute_feedback" || r.execution?.category === "window" || r.report_id === reportItems[0]?.report_id);
  const windowReportId = windowReportItem?.report_id || reportItems[0]?.report_id || "";
  const reportResp = windowReportId
    ? await serverGet(`/network/experiments/signal-probe/branches/main/recompute/reports/${windowReportId}`)
    : { status: 0, body: null };
  const rawReport = reportResp.body?.report || reportResp.body || null;
  const derivedId = rawReport?.execution?.new_experiment_id || null;
  const derivedResp = derivedId ? await serverGet(`/network/experiments/${derivedId}`) : { status: 0, body: null };
  check("window-execute: 改窗闭环重算完成、保留父提交、生成派生实验与并排对比",
    windowExecOk && windowNotice.includes("原实验未改")
    && mainAfterWindow?.commit_id === mainCommitBeforeWindow
    && windowCompareRows > 0
    && windowCompareSummary.includes("真实回退位置")
    && windowCompareSummary.includes("配对依据")
    && Boolean(windowReportId) && reportResp.status === 200
    && Boolean(derivedId) && derivedResp.status === 200
    && rawReport?.execution?.category === "window",
    {
      notice: windowNotice,
      reportId: windowReportId,
      derivedId,
      derivedStatus: derivedResp.status,
      summary: windowCompareSummary.slice(0, 320),
      childTitle: windowChildTitle,
    });
  evidence.window_recompute = {
    report_id: windowReportId,
    new_experiment_id: derivedId,
    parent_commit: mainAfterWindow?.commit_id,
    comparison_rows: windowCompareRows,
  };

  stepLabel = "report-export";
  clearDownloads();
  const dlBeforeReport = new Set(fs.readdirSync(downloads));
  await click(s, "#analysis-export-json-btn");
  const reportFile = await waitNewDownload(downloads, dlBeforeReport, (f) => f.endsWith("-analysis.json"), 12000);
  const reportExport = reportFile ? JSON.parse(fs.readFileSync(reportFile, "utf8")) : null;
  const reportRowsInUi = await s.eval(`[...document.querySelectorAll("#analysis-compare-table tbody tr.analysis-compare-row")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent))`);
  const rawComparisonRows = rawReport?.comparison?.rows || [];
  const uiCompareMatchesApi = reportRowsInUi.length === rawComparisonRows.length
    && reportRowsInUi.length > 0
    && rawComparisonRows.every((row, index) => {
      const cells = reportRowsInUi[index] || [];
      const left = row.left && typeof row.left === "object" ? row.left : {};
      const right = row.right && typeof row.right === "object" ? row.right : {};
      return String(cells[3]) === String(row.slot)
        && (left.valid === false || approx(cells[5], left.value, 1e-8))
        && (right.valid === false || approx(cells[6], right.value, 1e-8));
    });
  check("window-export: 改窗重算报告导出含配置差异、配对、回退位置与派生来源，界面对比表与 API 原始报告一致，无隐藏样本",
    Boolean(reportExport)
    && reportExport.schema === "analysis_report_export_v1"
    && reportExport.read_only === true
    && reportExport.comparison?.paired === true
    && (reportExport.comparison?.config_diff || []).some((item) => item.changed && String(item.path).includes("window"))
    && reportExport.comparison?.summary?.fallback_position?.execution === "feedback_resim"
    && reportExport.execution?.category === "window"
    && reportExport.source?.commit_id === mainCommitBeforeWindow
    && uiCompareMatchesApi
    && !hasForbiddenKeys(reportExport, ["hidden", "ideal_samples", "ideal_samples_by_slot", "external_samples"]),
    {
      file: reportFile ? path.basename(reportFile) : "no file",
      schema: reportExport?.schema,
      changed: (reportExport?.comparison?.config_diff || []).filter((x) => x.changed).map((x) => x.path),
      uiRows: reportRowsInUi.length,
      apiRows: rawComparisonRows.length,
      fallback: reportExport?.comparison?.summary?.fallback_position,
    });

  // 15. Narrow layout, screenshots and console health.
  stepLabel = "narrow";
  await s.send("Emulation.setDeviceMetricsOverride", {
    width: 760, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
  await sleep(350);
  const narrow = await s.eval(`(() => {
    const panel = document.getElementById("signal-panel")?.getBoundingClientRect();
    const canvas = document.getElementById("signal-canvas-wrap")?.getBoundingClientRect();
    const timeline = document.getElementById("analysis-timeline-table")?.getBoundingClientRect();
    return {
      noOverflow: document.documentElement.scrollWidth <= window.innerWidth + 2,
      panelWidth: panel?.width || 0,
      canvasWidth: canvas?.width || 0,
      timelineWidth: timeline?.width || 0,
      hasTimeline: document.querySelectorAll("#analysis-timeline-table .timeline-slot-row").length > 0,
    };
  })()`);
  check("layout: 760px 窄屏无横向溢出，信号面板与时间线仍可读",
    narrow.noOverflow && narrow.panelWidth > 0 && narrow.canvasWidth > 0
    && narrow.timelineWidth > 0 && narrow.hasTimeline,
    narrow);
  await s.send("Emulation.setDeviceMetricsOverride", {
    width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false,
  });
  await sleep(300);
  await s.eval(`(() => {
    document.getElementById("signal-panel")?.scrollIntoView({ block: "start" });
    return true;
  })()`);
  await sleep(200);
  evidence.screenshot = await screenshot(s, "cvsim-p8-signal-panel.png");

  // 15b. P8.1 D1: dual integrators/drivers edit only the selected chain.
  stepLabel = "dual-chain-load";
  await loadInputFile(s, DUAL_CHAIN_FIXTURE);
  const dualNodes = await s.waitFor(`document.querySelectorAll(".network-node").length === 7 && document.querySelectorAll(".signal-network-node").length === 22`, 15000);
  const dualValid = await waitSignalValid(s);
  const dualIds = await signalNodeIds(s);
  const dualBindingsBefore = await s.eval(`[...document.querySelectorAll("#signal-bindings .signal-binding-row")].map((r) => ({ id: r.dataset.bindingId, text: r.textContent || "" }))`);
  check("dual/load: 双链夹具加载 7 个光学器件、22 个信号器件并通过闭环校验",
    dualNodes && dualValid && dualIds.includes("integ") && dualIds.includes("integ2")
    && dualIds.includes("drv") && dualIds.includes("drv2")
    && dualBindingsBefore.some((b) => b.id === "b_phase" && b.text.includes("pm1.theta"))
    && dualBindingsBefore.some((b) => b.id === "b_phase2" && b.text.includes("pm2.theta")),
    { dualNodes, dualValid, bindings: dualBindingsBefore.map((b) => b.text) });
  await zoomSignalOut(s, 6);

  stepLabel = "dual-integrator";
  await clickSignalNode(s, "integ2");
  const integ2Options = await s.eval(`[...(document.querySelectorAll("#signal-window-select option"))].map((o) => o.value)`);
  await selectValue(s, "#signal-window-select", "shared");
  const dualWindowNotice = await text(s, "#signal-status");
  await sleep(100);
  check("dual/integrator: 选中第二条积分器改同名窗口只命中 integ2 并展示下游影响",
    integ2Options.includes("win_b") && integ2Options.includes("shared")
    && dualWindowNotice.includes("积分器 integ2")
    && dualWindowNotice.includes("pm2.theta（b_phase2）")
    && !dualWindowNotice.includes("b_phase（"),
    { integ2Options, windowNotice: dualWindowNotice });

  stepLabel = "dual-driver";
  await clickSignalNode(s, "drv2");
  const drv2TargetBefore = await s.eval(`document.getElementById("signal-target-select")?.value || ""`);
  await selectValue(s, "#signal-target-select", "pm3");
  const targetNotice = await text(s, "#signal-status");
  await sleep(100);
  check("dual/driver: 选中第二条驱动器改绑空闲目标 pm3 仅作用于 drv2",
    drv2TargetBefore === "pm2" && targetNotice.includes("驱动器 drv2")
    && targetNotice.includes("pm3.theta"),
    { drv2TargetBefore, targetNotice });

  stepLabel = "dual-duplicate-target";
  await selectValue(s, "#signal-target-select", "pm1");
  await sleep(120);
  const duplicateNotice = await text(s, "#signal-status");
  check("dual/conflict: 第二条驱动器争写 pm1 被拒绝并提示占用绑定",
    duplicateNotice.includes("已由绑定") && duplicateNotice.includes("拒绝争写"),
    { duplicateNotice });

  stepLabel = "dual-undo-redo";
  await click(s, "#signal-undo-btn");
  await s.waitFor(`document.getElementById("signal-target-select")?.value === "pm2"`, 8000);
  const undoTarget = await s.eval(`document.getElementById("signal-target-select")?.value || ""`);
  await click(s, "#signal-redo-btn");
  await s.waitFor(`document.getElementById("signal-target-select")?.value === "pm3"`, 8000);
  const redoTarget = await s.eval(`document.getElementById("signal-target-select")?.value || ""`);
  check("dual/undo-redo: 撤销恢复 pm2 目标，重做恢复 pm3 目标",
    undoTarget === "pm2" && redoTarget === "pm3",
    { undoTarget, redoTarget });

  stepLabel = "dual-save";
  const dlBeforeDualSave = new Set(fs.readdirSync(downloads));
  await click(s, "#eng-save-btn");
  const dualSavedFile = await waitNewDownload(downloads, dlBeforeDualSave, (f) => f.endsWith("-engineering.json"));
  const dualSaved = dualSavedFile ? JSON.parse(fs.readFileSync(dualSavedFile, "utf8")) : null;
  const savedDevs = dualSaved?.signal_graph?.devices || [];
  const savedInteg = savedDevs.find((d) => d.id === "integ");
  const savedInteg2 = savedDevs.find((d) => d.id === "integ2");
  const savedBindings = dualSaved?.signal_graph?.bindings || [];
  const savedPhase = savedBindings.find((b) => b.id === "b_phase");
  const savedPhase2 = savedBindings.find((b) => b.id === "b_phase2");
  const savedMix2 = savedBindings.find((b) => b.id === "b_sig2");
  check("dual/save: 实际提交图只更新 integ2 窗口与 b_phase2 目标，第一条链与第二条链其他字段保持不变",
    Boolean(dualSaved)
    && JSON.stringify(savedInteg?.params?.windows?.map((w) => w.name)) === JSON.stringify(["win_a", "shared"])
    && Number(savedInteg?.params?.windows?.[0]?.stop_s) === 20e-9
    && JSON.stringify(savedInteg2?.params?.windows?.map((w) => w.name)) === JSON.stringify(["shared"])
    && Number(savedInteg2?.params?.windows?.[0]?.start_s) === 0
    && Number(savedInteg2?.params?.windows?.[0]?.stop_s) === 20e-9
    && savedPhase?.physical_instance === "pm1" && savedPhase?.physical_port === "theta"
    && savedPhase2?.physical_instance === "pm3" && savedPhase2?.physical_port === "theta"
    && savedMix2?.physical_instance === "hd2"
    && savedBindings.some((b) => b.id === "b_sig" && b.physical_instance === "hd1"),
    dualSaved ? {
      integ: savedInteg?.params?.windows,
      integ2: savedInteg2?.params?.windows,
      b_phase: savedPhase,
      b_phase2: savedPhase2,
    } : "no file");

  stepLabel = "dual-reopen";
  if (!dualSavedFile) throw new Error("dual-chain saved project file missing");
  const dualReopenPath = path.join(runRoot, "dual-chain-saved.json");
  fs.writeFileSync(dualReopenPath, JSON.stringify(dualSaved, null, 2));
  await loadInputFile(s, dualReopenPath);
  const dualReopened = await s.waitFor(`document.querySelectorAll(".network-node").length === 7 && document.querySelectorAll(".signal-network-node").length === 22`, 12000);
  const dualReopenValid = await waitSignalValid(s);
  await zoomSignalOut(s, 6);
  await clickSignalNode(s, "drv2");
  const reopenedDrv2Target = await s.eval(`document.getElementById("signal-target-select")?.value || ""`);
  const reopenedDualBindings = await s.eval(`[...document.querySelectorAll("#signal-bindings .signal-binding-row")].map((r) => ({ id: r.dataset.bindingId, text: r.textContent || "" }))`);
  await clickSignalNode(s, "integ2");
  const reopenedInteg2Options = await s.eval(`[...(document.querySelectorAll("#signal-window-select option"))].map((o) => o.value)`);
  check("dual/reopen: 保存重开保留 22 个信号器件、drv2 目标 pm3 与 integ2 的 shared 窗口",
    dualReopened && dualReopenValid && reopenedDrv2Target === "pm3"
    && JSON.stringify(reopenedInteg2Options) === JSON.stringify(["shared"])
    && reopenedDualBindings.some((b) => b.id === "b_phase" && b.text.includes("pm1.theta"))
    && reopenedDualBindings.some((b) => b.id === "b_phase2" && b.text.includes("pm3.theta")),
    { reopenedDrv2Target, reopenedInteg2Options, bindings: reopenedDualBindings.map((b) => b.text) });
  evidence.dual_chain_screenshot = await screenshot(s, "cvsim-p8-1-dual-chain.png");

  // 16. Old entry: legacy five-line-staff workbench and v1 engineering project.
  stepLabel = "old-v1-project";
  await loadInputFile(s, OLD_V1_FIXTURE);
  const oldV1Loaded = await s.waitFor(`document.querySelectorAll(".network-node").length === 4`, 12000);
  await s.waitFor(`[...document.querySelectorAll("#signal-receiver-select option")].some((o) => o.value === "hd")`, 10000);
  const oldV1Valid = await s.waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 20000);
  const oldV1Receiver = await s.eval(`document.getElementById("signal-receiver-select")?.value || ""`);
  check("old/v1: 旧 engineering_project_v1 文件仍可打开并在信号面板选择旧接收链",
    oldV1Loaded && oldV1Valid && oldV1Receiver === "hd"
    && (await signalNodeIds(s)).length === 0,
    { oldV1Receiver, status: await text(s, "#eng-status") });

  stepLabel = "old-index";
  const legacy = await Session.open("index.html", "legacy");
  sessions.push(legacy);
  const legacyBoot = await legacy.waitFor(`document.querySelectorAll("#staff .gate, #staff [data-op-id], #staff .op-block, #staff .staff-gate").length >= 0 && (document.getElementById("json-input")?.value || "").includes("circuit_v1")`, 30000);
  const legacyInfo = await legacy.eval(`({
    title: document.title,
    hasStaff: !!document.getElementById("staff"),
    hasPalette: (document.getElementById("palette")?.children.length || 0) > 0,
    schema: (document.getElementById("json-input")?.value || "").includes("circuit_v1"),
  })`);
  check("old/index: 旧五线谱 index.html 入口仍正常加载默认 circuit_v1 场景",
    legacyBoot && legacyInfo.hasStaff && legacyInfo.hasPalette && legacyInfo.schema,
    legacyInfo);

  check("select: 原生键盘选择无回退", selectFallbacks === 0, { selectFallbacks });
  const errs = {
    errors: [...s.errors, ...legacy.errors],
    console: [...s.consoleErrors, ...legacy.consoleErrors],
    external: [...s.externalRequests, ...legacy.externalRequests],
  };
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
  const dirs = [path.join(process.env.TEMP || "/tmp", profile)];
  if (ownRoot) dirs.push(runRoot);
  for (const dir of dirs) {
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
