/* P3A 真实浏览器验收探针 — 自由光路工作台。
 *
 * 只通过真实页面控件操作：CDP 指针、键盘、文件选择、下载。测试侧不写
 * 应用状态、不注入整张设计图、不改结果接口响应；页面内的 DOM 读取仅用于
 * 断言与取证。参考值来自 tests/fixtures/p3 和 tests/fixtures/p0。
 *
 * 运行：node tests/lab_network_probe.mjs
 * 退出码 0 表示全部通过。
 */

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { EDGE, port, spawnBrowser, spawnUvicorn } from "./probe_env.mjs";

const PORT = port(8796, "PROBE_PORT");
const CDP_PORT = port(9246, "PROBE_CDP_PORT");
const ROOT = process.cwd();
const BASE = `http://127.0.0.1:${PORT}`;
const REF_TWO_SIX = JSON.parse(fs.readFileSync(path.join(ROOT, "tests/fixtures/p3/two_six_reference.json"), "utf8"));
const REF_XG = JSON.parse(fs.readFileSync(path.join(ROOT, "tests/fixtures/p0/xingqi_reference.json"), "utf8"));
const REF_XG_COV = JSON.parse(fs.readFileSync(path.join(ROOT, "tests/fixtures/p3/xingqi_output_covariance.json"), "utf8"));
const XG_CASE = Object.fromEntries(REF_XG.cases.map((c) => [c.id, c]));
const DOCS_DIR = process.env.PROBE_REPORT_DIR
  ? path.resolve(process.env.PROBE_REPORT_DIR)
  : path.join(ROOT, "docs/architecture");
fs.mkdirSync(DOCS_DIR, { recursive: true });
const REPORT_PATH = path.join(DOCS_DIR, "cvsim-p3-network-probe.json");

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
function maxAbsDiff(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return Infinity;
  let worst = 0;
  for (let i = 0; i < a.length; i += 1) {
    if (Array.isArray(a[i]) || Array.isArray(b[i])) {
      const d = maxAbsDiff(a[i], b[i]);
      if (d > worst) worst = d;
    } else {
      const d = Math.abs(Number(a[i]) - Number(b[i]));
      if (!Number.isFinite(d)) return Infinity;
      if (d > worst) worst = d;
    }
  }
  return worst;
}
function flatNested(arr) {
  const out = [];
  for (const row of arr) {
    if (Array.isArray(row) && row.some(Array.isArray)) {
      for (const r2 of row) out.push(...(Array.isArray(r2) ? r2 : [r2]));
    } else if (Array.isArray(row)) out.push(...row);
    else out.push(row);
  }
  return out;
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

/* ── CDP session ─────────────────────────────────────────────────────── */
class Session {
  constructor(ws, targetId, label) {
    this.ws = ws;
    this.targetId = targetId;
    this.label = label;
    this.seq = 0;
    this.pending = new Map();
    this.errors = [];
    this.consoleErrors = [];
    this.logErrors = [];
    this.requests = [];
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

  static async open(pathname, label, { width = 1440, height = 900 } = {}) {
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
    await session.send("Log.enable");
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
    } else if (m.method === "Log.entryAdded" && m.params.entry.level === "error") {
      const entry = m.params.entry;
      if (!String(entry.url || "").startsWith("chrome-extension://")) {
        this.logErrors.push(`${entry.text}${entry.url ? " :: " + entry.url : ""}`);
      }
    } else if (m.method === "Network.requestWillBeSent") {
      const url = m.params.request.url;
      this.requests.push(url);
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

/* ── 真实指针/键盘输入 ────────────────────────────────────────────────── */
async function mouse(s, type, x, y, extra = {}) {
  await s.send("Input.dispatchMouseEvent", {
    type, x, y, button: "none", ...extra,
  });
}

async function clickAt(s, x, y, { clickCount = 1, modifiers = 0 } = {}) {
  await mouse(s, "mouseMoved", x, y);
  await s.send("Input.dispatchMouseEvent", {
    type: "mousePressed", x, y,
    button: "left", buttons: 1, clickCount, modifiers,
  });
  await s.send("Input.dispatchMouseEvent", {
    type: "mouseReleased", x, y,
    button: "left", buttons: 0, clickCount, modifiers,
  });
  await sleep(50);
}

async function rectCenter(s, selector, { scroll = true } = {}) {
  const r = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    if (${scroll}) el.scrollIntoView({ block: "center", inline: "center" });
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + b.height / 2, w: b.width, h: b.height,
             left: b.left, top: b.top, vw: window.innerWidth, vh: window.innerHeight };
  })()`);
  if (!r) throw new Error(`${s.label}: selector not found: ${selector}`);
  if (r.x < 0 || r.y < 0 || r.x > r.vw || r.y > r.vh) {
    throw new Error(`${s.label}: selector off viewport after scroll: ${selector} ${JSON.stringify(r)}`);
  }
  return r;
}

async function click(s, selector, opts = {}) {
  const r = await rectCenter(s, selector, opts);
  await clickAt(s, r.x, r.y, opts);
}

async function svgPathPoint(s, selector) {
  const r = await s.eval(`(() => {
    const panel = document.querySelector(".canvas-panel") || document.querySelector(".canvas-wrap") || document.querySelector("#canvas-wrap");
    if (panel) panel.scrollIntoView({ block: "start", inline: "nearest" });
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const len = el.getTotalLength();
    const ctm = el.getScreenCTM();
    const toClient = (p) => ({ x: ctm.a * p.x + ctm.c * p.y + ctm.e, y: ctm.b * p.x + ctm.d * p.y + ctm.f });
    for (const frac of [0.5, 0.35, 0.65, 0.25, 0.75, 0.15, 0.85]) {
      const pt = toClient(el.getPointAtLength(len * frac));
      const hit = document.elementFromPoint(pt.x, pt.y);
      const wireHit = hit && hit.closest && hit.closest(".wire-hit");
      if (wireHit && wireHit.getAttribute("data-connection-id") === el.getAttribute("data-connection-id")) {
        return { x: pt.x, y: pt.y, vw: window.innerWidth, vh: window.innerHeight, frac };
      }
    }
    return null;
  })()`);
  if (!r) throw new Error(`${s.label}: svg path not clickable: ${selector}`);
  if (r.x < 0 || r.y < 0 || r.x > r.vw || r.y > r.vh) {
    throw new Error(`${s.label}: svg path off viewport: ${selector} ${JSON.stringify(r)}`);
  }
  return r;
}

async function scrollCanvas(s) {
  await s.eval(`(() => {
    const panel = document.querySelector(".canvas-panel") || document.querySelector("#canvas-wrap");
    if (panel) panel.scrollIntoView({ block: "start", inline: "nearest" });
    return true;
  })()`);
  await sleep(50);
}

async function stableSvgRect(s, selector) {
  let prev = null;
  for (let i = 0; i < 10; i += 1) {
    const cur = await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { x: b.left + b.width / 2, y: b.top + b.height / 2, w: b.width, h: b.height,
        left: b.left, top: b.top, scrollY: window.scrollY, vw: window.innerWidth, vh: window.innerHeight };
    })()`);
    if (!cur) throw new Error(`${s.label}: selector not found: ${selector}`);
    if (prev && Math.abs(cur.x - prev.x) < 0.02 && Math.abs(cur.y - prev.y) < 0.02
        && Math.abs(cur.scrollY - prev.scrollY) < 0.01) {
      if (cur.x < 0 || cur.y < 0 || cur.x > cur.vw || cur.y > cur.vh) {
        throw new Error(`${s.label}: selector off viewport after scroll: ${selector} ${JSON.stringify(cur)}`);
      }
      return cur;
    }
    prev = cur;
    await sleep(70);
  }
  return prev;
}

async function clickSvg(s, selector, opts = {}) {
  await scrollCanvas(s);
  await sleep(60);
  const r = await stableSvgRect(s, selector);
  await clickAt(s, r.x, r.y, opts);
  return r;
}

async function clickWire(s, connectionId) {
  await scrollCanvas(s);
  const r = await svgPathPoint(s, `.wire-hit[data-connection-id="${connectionId}"]`);
  await clickAt(s, r.x, r.y);
}

async function drag(s, from, to, { steps = 8, modifiers = 0 } = {}) {
  await mouse(s, "mouseMoved", from.x, from.y);
  await s.send("Input.dispatchMouseEvent", {
    type: "mousePressed", x: from.x, y: from.y,
    button: "left", buttons: 1, clickCount: 1, modifiers,
  });
  for (let i = 1; i <= steps; i += 1) {
    const t = i / steps;
    const x = from.x + (to.x - from.x) * t;
    const y = from.y + (to.y - from.y) * t;
    await s.send("Input.dispatchMouseEvent", {
      type: "mouseMoved", x, y,
      button: "left", buttons: 1, modifiers,
    });
    await sleep(12);
  }
  await s.send("Input.dispatchMouseEvent", {
    type: "mouseReleased", x: to.x, y: to.y,
    button: "left", buttons: 0, clickCount: 1, modifiers,
  });
  await sleep(80);
}

const VK = {
  Enter: 13, Tab: 9, Escape: 27, Backspace: 8, Delete: 46, Home: 36, End: 35,
  ArrowDown: 40, ArrowUp: 38, ArrowLeft: 37, ArrowRight: 39,
};
async function keyPress(s, key, { modifiers = 0, code = key, vk = VK[key] || 0 } = {}) {
  const base = { key, code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers };
  await s.send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...base });
  await s.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  await sleep(20);
}
async function ctrlKey(s, letter, vk) {
  const code = `Key${letter.toUpperCase()}`;
  const base = { key: letter, code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers: 2 };
  await s.send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...base });
  await s.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  await sleep(20);
}

async function typeInto(s, selector, text, { submit = true } = {}) {
  await click(s, selector);
  await sleep(20);
  ctrlKey(s, "a", 65);
  const value = String(text);
  if (value === "") await keyPress(s, "Backspace");
  else await s.send("Input.insertText", { text: value });
  await sleep(25);
  if (submit) {
    await keyPress(s, "Enter");
    await keyPress(s, "Tab");
  }
  await sleep(60);
}

/* 原生 select 用键盘选择：点击后按 Home、目标次数 ArrowDown、Enter。
   headless 中弹层可能不出现；若值未变则退化为给控件赋值并派发 change。 */
async function selectValue(s, selector, targetValue) {
  const info = await s.eval(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const opts = [...el.options].map((o) => o.value);
    return { opts, index: opts.indexOf(${JSON.stringify(String(targetValue))}), value: el.value };
  })()`);
  if (!info) throw new Error(`${s.label}: select not found: ${selector}`);
  if (info.index < 0) throw new Error(`${s.label}: option ${targetValue} missing in ${selector}: ${info.opts}`);
  await click(s, selector);
  await keyPress(s, "Home");
  for (let i = 0; i < info.index; i += 1) await keyPress(s, "ArrowDown");
  await keyPress(s, "Enter");
  await sleep(60);
  const stillThere = await s.eval(`!!document.querySelector(${JSON.stringify(selector)})`);
  if (!stillThere) return true;
  let value = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.value`);
  if (value !== String(targetValue)) {
    selectFallbacks += 1;
    await s.eval(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      el.value = ${JSON.stringify(String(targetValue))};
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    })()`);
    await sleep(80);
    value = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.value`);
  }
  return value === String(targetValue);
}

async function setChecked(s, selector, checked) {
  const cur = await s.eval(`document.querySelector(${JSON.stringify(selector)})?.checked`);
  if (cur === checked) return true;
  await click(s, selector);
  await sleep(60);
  return (await s.eval(`document.querySelector(${JSON.stringify(selector)})?.checked`)) === checked;
}

/* ── 新工作台页面动作 ─────────────────────────────────────────────────── */
async function bootNetwork(s) {
  const booted = await s.waitFor(
    `document.querySelectorAll(".palette-item").length === 12`, 30000,
  );
  if (!booted) throw new Error("network workbench did not boot (palette != 12)");
  return s.eval(`(() => ({
    palette: [...document.querySelectorAll(".palette-item")].map((b) => b.dataset.kind),
    nodes: document.querySelectorAll(".network-node").length,
    wires: document.querySelectorAll(".wire").length,
  }))()`);
}

async function nodeIds(s) {
  return s.eval(`[...document.querySelectorAll(".network-node")].map((n) => n.dataset.id)`);
}

async function addDevice(s, kind) {
  const before = await nodeIds(s);
  await click(s, `.palette-item[data-kind="${kind}"]`);
  const grew = await s.waitFor(
    `document.querySelectorAll(".network-node").length > ${before.length}`, 5000,
  );
  if (!grew) throw new Error(`adding ${kind} did not create a node`);
  const after = await nodeIds(s);
  const id = after.find((x) => !before.includes(x));
  if (!id) throw new Error(`adding ${kind} did not produce a new instance id`);
  return id;
}

async function selectNode(s, id) {
  await clickSvg(s, `.network-node[data-id="${id}"] .node-body`);
  await sleep(40);
  const selected = await s.eval(`document.querySelector('.network-node[data-id="${id}"]')?.classList.contains("is-selected")`);
  if (!selected) throw new Error(`node ${id} not selected after real click`);
}

async function fieldSelector(instId, key, field = "value") {
  if (field === "re") return `.param-field[data-param="${key}"] .param-complex-re`;
  if (field === "im") return `.param-field[data-param="${key}"] .param-complex-im`;
  if (field === "loss-db") return `.param-field[data-param="${key}"] .param-loss-db`;
  return `.param-field[data-param="${key}"] .param-value[data-param-key="${key}"]`;
}

async function setParam(s, instId, key, value, field = "value") {
  await selectNode(s, instId);
  const sel = await s.eval(`(() => {
    const local = ${JSON.stringify(field)};
    const key = ${JSON.stringify(key)};
    let q;
    if (local === "re") q = '.param-field[data-param="' + key + '"] .param-complex-re';
    else if (local === "im") q = '.param-field[data-param="' + key + '"] .param-complex-im';
    else if (local === "loss-db") q = '.param-field[data-param="' + key + '"] .param-loss-db';
    else q = '.param-field[data-param="' + key + '"] .param-value[data-param-key="' + key + '"]';
    const el = document.querySelector("#inspector " + q);
    if (!el) return null;
    return "#inspector " + q;
  })()`);
  if (!sel) throw new Error(`param field missing: ${instId}.${key}.${field}`);
  await typeInto(s, sel, value);
  await sleep(40);
  const state = await s.eval(`(() => {
    const err = document.querySelector(${JSON.stringify(`#inspector .param-field[data-param="${key}"] .param-error`)});
    const inp = document.querySelector(${JSON.stringify(sel)});
    return { value: inp ? inp.value : null, error: err ? err.textContent : "" };
  })()`);
  return state;
}

async function setComplex(s, instId, key, re, im) {
  await setParam(s, instId, key, String(re), "re");
  await setParam(s, instId, key, String(im), "im");
  const st = await s.eval(`(() => {
    const f = document.querySelector(${JSON.stringify(`#inspector .param-field[data-param="${key}"]`)});
    return {
      error: f?.querySelector(".param-error")?.textContent || "",
      value: f?.querySelector(".param-value")?.value || "",
    };
  })()`);
  return st;
}

async function setLossDb(s, instId, db) {
  return setParam(s, instId, "T", String(db), "loss-db");
}

async function connect(s, aInst, aPort, bInst, bPort) {
  const before = await s.eval(`document.querySelectorAll(".wire").length`);
  await clickSvg(s, `.port[data-instance="${aInst}"][data-port="${aPort}"]`);
  await sleep(40);
  await clickSvg(s, `.port[data-instance="${bInst}"][data-port="${bPort}"]`);
  await sleep(60);
  const wires = await s.eval(`document.querySelectorAll(".wire").length`);
  const status = await s.eval(`document.getElementById("canvas-status")?.textContent || ""`);
  if (wires <= before) {
    const diag = await s.eval(`[...document.querySelectorAll("#diagnostics .diagnostic")].map((b) => b.textContent).join(" | ")`);
    throw new Error(`connect ${aInst}.${aPort} -> ${bInst}.${bPort} failed: before=${before} wires=${wires} status=${status} diag=${diag}`);
  }
  return { wires, status };
}

async function validateNow(s, { expectCanRun = true, timeout = 30000 } = {}) {
  await click(s, "#validate-btn");
  const done = await s.waitFor(`(() => {
    const t = document.getElementById("validation-status")?.textContent || "";
    return t && t !== "正在校验..." && t !== "尚未校验";
  })()`, timeout);
  if (!done) throw new Error("validation did not settle");
  await sleep(120);
  const body = await s.eval(`(() => ({
    status: document.getElementById("validation-status")?.textContent || "",
    info: document.getElementById("validation-info")?.textContent || "",
    suggestion: document.getElementById("validation-suggestion")?.textContent || "",
    diagnostics: [...document.querySelectorAll("#diagnostics .diagnostic")].map((b) => ({
      code: b.dataset.code || "", instance: b.dataset.instance || "", port: b.dataset.port || "",
      path: b.dataset.path || "", connection: b.dataset.connectionId || "",
      text: b.textContent || "",
    })),
    diagText: document.getElementById("diagnostics")?.textContent || "",
  }))()`);
  if (expectCanRun !== null) {
    const ok = body.status.includes("校验通过");
    if (ok !== expectCanRun) {
      throw new Error(`validation expected can_run=${expectCanRun} but got ${JSON.stringify(body)}`);
    }
  }
  return body;
}

async function waitRunTerminal(s, timeoutMs = 240000) {
  const ok = await s.waitFor(`(() => {
    const t = document.getElementById("run-status")?.textContent || "";
    return /状态：(已完成|失败|取消(?!中)|已取消|已释放)/.test(t);
  })()`, timeoutMs, 120);
  if (!ok) throw new Error("run did not reach terminal state");
  // The terminal status renders before the full result pages are refetched;
  // wait until the results panel leaves the placeholder and stops changing.
  const deadline = Date.now() + 30000;
  let lastSig = "";
  let stableSince = 0;
  while (Date.now() < deadline) {
    const sig = await s.eval(`(() => {
      const body = document.getElementById("results-body");
      const meta = document.getElementById("results-meta");
      return [body?.textContent || "", body?.children.length || 0, meta?.textContent || ""].join("|");
    })()`);
    const ready = sig.length > 2 && !sig.includes("等待结果数据");
    if (!ready || sig !== lastSig) {
      lastSig = sig;
      stableSince = Date.now();
    } else if (Date.now() - stableSince >= 700) {
      break;
    }
    await sleep(120);
  }
  await sleep(60);
  return s.eval(`(() => ({
    status: document.getElementById("run-status")?.textContent || "",
    progress: document.getElementById("progress-list")?.textContent || "",
    error: document.getElementById("run-error")?.textContent || "",
    identity: document.getElementById("result-identity")?.textContent || "",
    historical: !!document.querySelector("#historical-banner:not([hidden])"),
    cards: document.querySelectorAll(".moment-card").length,
    rows: document.querySelectorAll("#records-table tbody tr").length,
  }))()`);
}

async function startRunAndWait(s, timeoutMs = 240000) {
  await click(s, "#run-btn");
  return waitRunTerminal(s, timeoutMs);
}

async function readRecords(s) {
  return s.eval(`(() => [...document.querySelectorAll("#records-table tbody tr")].map((tr) => ({
    setting: tr.dataset.setting || "",
    slot: Number(tr.dataset.slot),
    instance: tr.dataset.instance || "",
    port: tr.dataset.port || "",
    op: tr.dataset.op || "",
    value: tr.querySelector("td[data-value]")?.dataset.value || "",
    unit: tr.children[6]?.textContent || "",
  })))()`);
}

async function readMomentCards(s) {
  return s.eval(`(() => [...document.querySelectorAll(".moment-card:not(.retained-card)")].map((c) => {
    const rows = [...c.querySelectorAll("tr[data-target]")].map((tr) => ({
      target: tr.dataset.target,
      mean: tr.children[1]?.dataset.value ?? tr.children[1]?.textContent ?? "",
      variance: tr.children[2]?.dataset.value ?? tr.children[2]?.textContent ?? "",
      db: tr.querySelector("td[data-db='true']")?.dataset.value ?? null,
      dbText: tr.querySelector("td[data-db='true']")?.textContent ?? "",
    }));
    const covRows = [...c.querySelectorAll(".cov-table tbody tr")];
    const covariance = covRows.map((tr) => [...tr.querySelectorAll("td")].map((td) => Number(td.dataset.value)));
    return {
      setting: c.dataset.setting || "",
      query: c.dataset.query || "",
      start_slot: Number(c.dataset.startSlot),
      end_slot: Number(c.dataset.endSlot),
      valid: c.dataset.valid === "true",
      reason: c.dataset.reason || "",
      title: c.querySelector(".moment-card__title")?.textContent || "",
      text: c.textContent || "",
      targetOrder: (c.querySelectorAll("p.mono.small")[1]?.textContent || "").replace(/^目标顺序：/, ""),
      rows,
      covariance,
      hasStatsTable: !!c.querySelector("table.result-table"),
    };
  }))()`);
}

async function readRetainedCards(s) {
  return s.eval(`(() => [...document.querySelectorAll(".retained-card")].map((c) => ({
    slot: c.dataset.slot === "" ? null : Number(c.dataset.slot),
    setting: c.dataset.setting || "",
    text: c.textContent || "",
    mean: [...c.querySelectorAll("p.mono.small span[data-value]")].map((sp) => Number(sp.dataset.value)),
    covariance: [...c.querySelectorAll("table tbody tr")].map((tr) =>
      [...tr.querySelectorAll("td")].map((td) => Number(td.dataset.value))),
  })))()`);
}

async function setMetrics(s, width, height) {
  await s.send("Emulation.setDeviceMetricsOverride", {
    width, height, deviceScaleFactor: 1, mobile: false,
  });
  await sleep(200);
}

async function setupDownloads(s, dir) {
  fs.mkdirSync(dir, { recursive: true });
  let pageOk = false;
  try {
    await s.send("Page.setDownloadBehavior", { behavior: "allow", downloadPath: dir });
    pageOk = true;
  } catch { /* try browser */ }
  try {
    await s.send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: dir, eventsEnabled: true });
  } catch {
    if (!pageOk) throw new Error("could not enable downloads");
  }
}

let saveCounter = 0;
async function saveDownload(s, dir) {
  const targetDir = path.join(dir, `save-${++saveCounter}`);
  fs.mkdirSync(targetDir, { recursive: true });
  await setupDownloads(s, targetDir);
  await click(s, "#save-btn");
  const t0 = Date.now();
  while (Date.now() - t0 < 15000) {
    const files = fs.readdirSync(targetDir).filter((f) => f.endsWith(".json"));
    if (files.length) {
      const file = path.join(targetDir, files[0]);
      let last = -1;
      for (let i = 0; i < 8; i += 1) {
        const size = fs.statSync(file).size;
        if (size > 0 && size === last) break;
        last = size;
        await sleep(80);
      }
      return { path: file, text: fs.readFileSync(file, "utf8") };
    }
    await sleep(80);
  }
  throw new Error("save did not produce a download");
}

async function loadInputFile(s, filePath) {
  const doc = await s.send("DOM.getDocument", { depth: -1 });
  const node = await s.send("DOM.querySelector", { nodeId: doc.root.nodeId, selector: "#load-input" });
  if (!node.nodeId) throw new Error("file input #load-input not found");
  await s.send("DOM.setFileInputFiles", { files: [path.resolve(filePath)], nodeId: node.nodeId });
  await sleep(200);
}

async function screenshot(s, filename) {
  try {
    const res = await s.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: false });
    const full = path.join(DOCS_DIR, filename);
    fs.writeFileSync(full, Buffer.from(res.data, "base64"));
    return filename;
  } catch {
    return null;
  }
}

async function serverSideGet(pathname) {
  const r = await fetch(`${BASE}${pathname}`);
  const text = await r.text();
  let body = null;
  try { body = JSON.parse(text); } catch { body = null; }
  return { status: r.status, body, text };
}

/* ── A7 交互与旧五线谱辅助 ────────────────────────────────────────────── */
async function clickPort(s, inst, port) {
  await clickSvg(s, `.port[data-instance="${inst}"][data-port="${port}"]`);
  await sleep(60);
}
async function countGraph(s) {
  return s.eval(`({ nodes: document.querySelectorAll('.network-node').length, wires: document.querySelectorAll('.wire').length })`);
}
async function statusText(s) {
  return s.eval(`document.getElementById("canvas-status")?.textContent || ""`);
}

async function oldOpenGate(s, id) {
  // 先点空白轨道关闭旧卡片，避免旧卡片遮挡目标门导致点击落到卡片上
  const blank = await s.eval(`(() => {
    if (!document.querySelector(".gate-card")) return null;
    for (const lane of document.querySelectorAll(".staff__lane")) {
      const b = lane.getBoundingClientRect();
      for (const fx of [0.98, 0.9, 0.75, 0.6, 0.45, 0.3]) {
        const x = b.left + b.width * fx;
        const y = b.top + b.height / 2;
        if (x > 2 && y > 2 && x < innerWidth - 2 && y < innerHeight - 2
            && document.elementFromPoint(x, y)?.classList.contains("staff__lane")) {
          return { x, y };
        }
      }
    }
    return null;
  })()`);
  if (blank) {
    await clickAt(s, blank.x, blank.y);
    await sleep(80);
  }
  const expected = await s.eval(`document.querySelector('.gate[data-id="${id}"] .gate__title')?.textContent || ""`);
  if (!expected) throw new Error(`${s.label}: old gate ${id} missing`);
  await click(s, `.gate[data-id="${id}"]`);
  const open = await s.waitFor(`(() => {
    const card = document.querySelector(".gate-card");
    return !!card && (card.querySelector(".gate-card__head")?.textContent || "").includes(${JSON.stringify(expected)});
  })()`, 3000);
  if (!open) throw new Error(`old gate card did not open for ${id} (${expected})`);
  await sleep(80);
}
async function oldParamRect(s, key, fieldSelector) {
  const r = await s.eval(`(() => {
    const wraps = [...document.querySelectorAll(".gate-card .param")];
    const wrap = wraps.find((w) => w.querySelector(".param__name")?.textContent === ${JSON.stringify(key)});
    if (!wrap) return null;
    const el = wrap.querySelector(${JSON.stringify(fieldSelector)});
    if (!el) return null;
    el.scrollIntoView({ block: "center", inline: "center" });
    const b = el.getBoundingClientRect();
    return { x: b.left + b.width / 2, y: b.top + b.height / 2,
      left: b.left, top: b.top, right: b.right, bottom: b.bottom, vw: window.innerWidth, vh: window.innerHeight };
  })()`);
  if (!r) throw new Error(`${s.label}: old param field missing ${key} ${fieldSelector}`);
  if (r.x < 0 || r.y < 0 || r.x > r.vw || r.y > r.vh) {
    throw new Error(`${s.label}: old param off viewport ${key} ${fieldSelector} ${JSON.stringify(r)}`);
  }
  return r;
}
async function typeAt(s, r, text, { submit = true } = {}) {
  await clickAt(s, r.x, r.y);
  await sleep(30);
  ctrlKey(s, "a", 65);
  const value = String(text);
  if (value === "") await keyPress(s, "Backspace");
  else await s.send("Input.insertText", { text: value });
  await sleep(30);
  if (submit) {
    await keyPress(s, "Enter");
    await keyPress(s, "Tab");
  }
  await sleep(120);
}
async function oldSetField(s, gateId, key, fieldSelector, text, { waitRun = true, reopen = true } = {}) {
  if (reopen) await oldOpenGate(s, gateId);
  const r = await oldParamRect(s, key, fieldSelector);
  await typeAt(s, r, text);
  if (waitRun) await oldWaitRun(s);
  return {
    error: await s.eval(`(() => {
      const wraps = [...document.querySelectorAll(".gate-card .param")];
      const wrap = wraps.find((w) => w.querySelector(".param__name")?.textContent === ${JSON.stringify(key)});
      return wrap?.querySelector(".param__error")?.textContent || "";
    })()`),
  };
}
async function oldWaitRun(s, timeoutMs = 15000) {
  await sleep(450);
  const ok = await s.waitFor(`(document.getElementById("status")?.textContent || "").includes("ok ·")`, timeoutMs);
  if (!ok) {
    const st = await s.eval(`document.getElementById("status")?.textContent || ""`);
    throw new Error(`old page run did not finish ok: ${st}`);
  }
  await sleep(120);
  return s.eval(`document.getElementById("status")?.textContent || ""`);
}
async function oldReadJson(s) {
  return JSON.parse(await s.eval(`document.getElementById("json-input").value`));
}
async function oldReadRbar(s) {
  return s.eval(`(() => Object.fromEntries(
    [...document.querySelectorAll("#rbar-table tbody tr")].map((tr) => [
      tr.querySelector("th")?.textContent || "",
      Number(tr.querySelector("td")?.textContent),
    ])
  ))()`);
}
async function oldReadV(s) {
  return s.eval(`(() => {
    const head = [...document.querySelectorAll("#v-table thead th")].map((th) => th.textContent);
    const out = {};
    for (const tr of document.querySelectorAll("#v-table tbody tr")) {
      const row = tr.querySelector("th")?.textContent || "";
      const vals = [...tr.querySelectorAll("td")].map((td) => Number(td.textContent));
      out[row] = Object.fromEntries(vals.map((v, i) => [head[i + 1] || String(i), v]));
    }
    return out;
  })()`);
}
async function oldLoadFile(s, filePath) {
  await loadInputFile(s, filePath);
  await sleep(350);
  await oldWaitRun(s);
  return s.eval(`document.getElementById("status")?.textContent || ""`);
}
async function oldBoot(s) {
  const ready = await s.waitFor(`document.querySelectorAll(".palette__item").length > 0`, 15000);
  if (!ready) throw new Error(`${s.label}: old palette did not boot`);
  await sleep(350);
  if (!(await s.waitFor(`(document.getElementById("status")?.textContent || "").includes("ok ·")`, 4000))) {
    await click(s, "#run-btn");
    await oldWaitRun(s);
  }
  await sleep(100);
}
async function oldPaletteClick(s, op) {
  await click(s, `.palette__item[data-op="${op}"]`);
  await sleep(120);
}

/* ── 主流程 ──────────────────────────────────────────────────────────── */
const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "cvsim-p3-probe-"));
const downloads = path.join(tmpRoot, "downloads");
const badFiles = path.join(tmpRoot, "bad");
fs.mkdirSync(downloads, { recursive: true });
fs.mkdirSync(badFiles, { recursive: true });

const server = spawnUvicorn(spawn, PORT);
const profileTag = `.probe-edge-network-${Date.now()}`;
const edge = spawnBrowser(spawn, CDP_PORT, { profileTag });
const sessions = [];
let browserVersion = null;

try {
  await waitHttp(`${BASE}/health`);
  const versionResp = await waitHttp(`http://127.0.0.1:${CDP_PORT}/json/version`);
  browserVersion = (await versionResp.json()).Browser || "unknown";
  evidence.browser = browserVersion;
  evidence.viewport = { width: 1440, height: 900 };

  /* ================================================================ */
  /* 1. 两路循环 V02b                                                  */
  /* ================================================================ */
  console.log("\n=== 两路循环 V02b ===");
  let s = await Session.open("network.html", "two-path");
  sessions.push(s);
  await setupDownloads(s, downloads);
  const boot = await bootNetwork(s);
  check("boot: 空白页 12 器件、0 节点 0 连线", boot.palette.length === 12 && boot.nodes === 0 && boot.wires === 0, boot);
  check("boot: 默认起始槽留空（null），不显式写 0",
    (await s.eval(`document.getElementById("start-slot-input")?.value`)) === "");

  const twoSrc = await addDevice(s, "coherent");
  const twoBs = await addDevice(s, "beamsplitter");
  const twoHd = await addDevice(s, "homodyne");
  const twoDly = await addDevice(s, "delay");
  check("two: 四节点放置", (await nodeIds(s)).length === 4);
  await click(s, "#fit-btn");
  await sleep(120);

  let st = await setComplex(s, twoSrc, "alpha", 0.7, 0);
  check("two: 相干源 alpha=0.7 输入无报错", !st.error, st);
  st = await setParam(s, twoBs, "theta", "-0.7853981633974483");
  check("two: 负分束角全精度输入保留", !st.error && st.value === "-0.7853981633974483", st);
  st = await setParam(s, twoBs, "phi", "0");
  check("two: 分束器 phi=0", !st.error, st);
  st = await setParam(s, twoHd, "phi", "0");
  check("two: 零差 phi=0", !st.error, st);
  st = await setParam(s, twoDly, "d", "3");
  check("two: 延时 d=3（显示 120 ns）",
    !st.error && (await s.eval(`[...document.querySelectorAll('.network-node[data-id="${twoDly}"] .node-kind')].map(e=>e.textContent).join('')`)).includes("120 ns"),
    await s.eval(`document.querySelector('.network-node[data-id="${twoDly}"] .node-kind')?.textContent`));

  // 连线：src.out -> bs.in0, bs.out0 -> hd.in, bs.out1 -> dly.in, dly.out -> bs.in1
  await connect(s, twoSrc, "out", twoBs, "in0");
  await connect(s, twoBs, "out0", twoHd, "in");
  await connect(s, twoBs, "out1", twoDly, "in");
  await connect(s, twoDly, "out", twoBs, "in1");
  const twoCounts = await s.eval(`({ nodes: document.querySelectorAll('.network-node').length, wires: document.querySelectorAll('.wire').length })`);
  check("two: 4 实例 4 根线", twoCounts.nodes === 4 && twoCounts.wires === 4, twoCounts);

  await click(s, "#fit-btn");
  let val = await validateNow(s, { expectCanRun: true });
  check("two: 校验通过", val.status.includes("校验通过"), val.status);
  const twoVal0 = val.info;
  const fpA = await s.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
  check("two: 校验信息展示设计指纹", fpA.length > 0, fpA);
  evidence.two = { validation: val, fingerprintA: fpA };

  // 保存下载
  const savedTwo = await saveDownload(s, downloads);
  const savedJson = JSON.parse(savedTwo.text);
  check("two: 保存文件 schema/实例/线数", savedJson.schema === "optical_network_v1"
    && savedJson.network.instances.length === 4 && savedJson.network.connections.length === 4,
    { schema: savedJson.schema, n: savedJson.network?.instances?.length, w: savedJson.network?.connections?.length });
  const twoConnMap = Object.fromEntries(savedJson.network.connections.map((c) => [c.id, `${c.source[0]}.${c.source[1]}->${c.target[0]}.${c.target[1]}`]));
  check("two: 四个端点绑定写入文件",
    Object.values(twoConnMap).sort().join("|") === [
      `${twoSrc}.out->${twoBs}.in0`,
      `${twoBs}.out0->${twoHd}.in`,
      `${twoBs}.out1->${twoDly}.in`,
      `${twoDly}.out->${twoBs}.in1`,
    ].sort().join("|"), twoConnMap);
  const savedBs = savedJson.network.instances.find((i) => i.id === twoBs);
  check("two: 保存文件保留负角原始值",
    savedBs?.params?.theta?.[0] === -0.7853981633974483 || savedBs?.params?.theta === -0.7853981633974483,
    savedBs?.params);
  evidence.two.savedFile = savedTwo.path.replace(/^.*[\\/]downloads[\\/]/, "downloads/").replace(/\\/g, "/");
  evidence.two.saved = { nodes: 4, wires: 4, connections: twoConnMap,
    instances: savedJson.network.instances.map((i) => ({ id: i.id, kind: i.kind, params: i.params })) };

  // 关闭页面，重开文件
  await s.close();
  s = await Session.open("network.html", "two-path-reopen");
  sessions.push(s);
  await setupDownloads(s, downloads);
  await bootNetwork(s);
  await loadInputFile(s, savedTwo.path);
  const reopened = await s.waitFor(`document.querySelectorAll(".network-node").length === 4 && document.querySelectorAll(".wire").length === 4`, 10000);
  check("two: 关闭页面后重开文件恢复 4 实例 4 连线", reopened);
  await click(s, "#fit-btn");
  val = await validateNow(s, { expectCanRun: true });
  check("two: 重开后校验通过", val.status.includes("校验通过"), val.status);

  // 读取节点参数，确认无损
  await selectNode(s, twoBs);
  const thetaAfter = await s.eval(`document.querySelector('#inspector .param-field[data-param="theta"] .param-value')?.value`);
  await selectNode(s, twoSrc);
  const alphaReAfter = await s.eval(`document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-re')?.value`);
  const alphaImAfter = await s.eval(`document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-im')?.value`);
  await selectNode(s, twoDly);
  const delayAfter = await s.eval(`document.querySelector('#inspector .param-field[data-param="d"] .param-value')?.value`);
  check("two: 重开后参数无损", thetaAfter === "-0.7853981633974483"
    && alphaReAfter === "0.7" && alphaImAfter === "0" && delayAfter === "3",
    { thetaAfter, alphaReAfter, alphaImAfter, delayAfter });

  // 运行基线，记录轨迹
  let run = await startRunAndWait(s);
  check("two: 运行完成 8 槽 sample", run.status.includes("已完成") && run.rows === 8, run.status);
  let recs = await readRecords(s);
  const recValues = recs.map((r) => Number(r.value));
  const refTwo = REF_TWO_SIX.two_path.records.map((r) => Number(r.value));
  const twoDiff = maxAbsDiff(recValues, refTwo);
  check("two: 8 条读数与 Python 参照逐槽一致", recs.length === 8 && twoDiff < 1e-12,
    { maxDiff: twoDiff, first: recValues[0], last: recValues[recValues.length - 1] });
  check("two: 槽 0 写入模式在槽 3 首次返回（8 槽有记录且参照一致）",
    recs[0]?.slot === 0 && recs[7]?.slot === 7 && recs[0].instance === twoHd,
    recs.map((r) => [r.slot, r.instance, r.port]));
  const twoRecordsBefore = recValues;

  // 指纹：移动分束器、改显示名
  // 先确认重开后的设计指纹与保存前一致。
  const fpAfterReopen = await s.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
  check("two: 保存重开不改变设计指纹", fpAfterReopen.length > 0 && fpAfterReopen === fpA,
    { before: fpA, after: fpAfterReopen });

  await scrollCanvas(s);
  const bsRect = await rectCenter(s, `.network-node[data-id="${twoBs}"] .node-body`, { scroll: false });
  const beforeTransform = await s.eval(`document.querySelector('.network-node[data-id="${twoBs}"]')?.getAttribute("transform")`);
  await scrollCanvas(s);
  const bsRect2 = await rectCenter(s, `.network-node[data-id="${twoBs}"] .node-body`, { scroll: false });
  await drag(s, { x: bsRect2.x, y: bsRect2.y }, { x: bsRect2.x + 64, y: bsRect2.y + 40 });
  const afterTransform = await s.eval(`document.querySelector('.network-node[data-id="${twoBs}"]')?.getAttribute("transform")`);
  check("two: 拖动分束器改变画布位置", beforeTransform !== afterTransform, { beforeTransform, afterTransform });

  await selectNode(s, twoBs);
  await typeInto(s, "#rename-input", "主分束器（改名测试）");
  const renamedLabel = await s.eval(`document.querySelector('.network-node[data-id="${twoBs}"] .node-label')?.textContent`);
  const renamedTitle = await s.eval(`document.querySelector('.network-node[data-id="${twoBs}"] title')?.textContent`);
  const idStill = await s.eval(`!!document.querySelector('.network-node[data-id="${twoBs}"]')`);
  check("two: 改显示名不改变稳定 ID", idStill && renamedTitle.includes(twoBs) && renamedLabel.includes("主分束器"),
    { renamedLabel, renamedTitle });
  val = await validateNow(s, { expectCanRun: true });
  check("two: 移动和改名后仍校验通过", val.status.includes("校验通过"), val.status);

  run = await startRunAndWait(s);
  recs = await readRecords(s);
  const recValuesAfter = recs.map((r) => Number(r.value));
  const sameTrajectory = maxAbsDiff(twoRecordsBefore, recValuesAfter);
  check("two: 移动和改名不改变同种子轨迹", sameTrajectory === 0,
    { maxDiff: sameTrajectory });

  const fpAfterEdit = await s.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
  check("two: 移动和改名不改变设计指纹", fpAfterEdit.length > 0 && fpAfterEdit === fpA,
    { before: fpA, after: fpAfterEdit });
  evidence.two.fingerprintAfterEdit = fpAfterEdit;

  // 回路诊断：去掉延时直连。先把遮挡长回线的零差节点移开，再点选两根线。
  await scrollCanvas(s);
  const hdRect = await rectCenter(s, `.network-node[data-id="${twoHd}"] .node-body`, { scroll: false });
  await drag(s, { x: hdRect.x, y: hdRect.y }, { x: hdRect.x, y: hdRect.y + 150 });
  await click(s, "#fit-btn");
  await sleep(100);
  const delayInWire = Object.entries(twoConnMap).find(([, v]) => v.endsWith(`${twoDly}.in`))?.[0];
  const delayOutWire = Object.entries(twoConnMap).find(([, v]) => v.startsWith(`${twoDly}.out->`))?.[0];
  for (const wid of [delayInWire, delayOutWire]) {
    const wBefore = await s.eval(`document.querySelectorAll('.wire').length`);
    await clickWire(s, wid);
    const selText = await s.eval(`document.getElementById("inspector")?.textContent || ""`);
    if (!selText.includes(wid)) throw new Error(`clickWire ${wid} did not select wire; inspector=${selText.slice(0, 160)}`);
    await click(s, "#delete-btn");
    await sleep(150);
    const wAfter = await s.eval(`document.querySelectorAll('.wire').length`);
    if (wAfter !== wBefore - 1) throw new Error(`deleting ${wid} removed ${wBefore - wAfter} wires`);
  }
  const afterDelete = await s.eval(`({ wires: document.querySelectorAll('.wire').length, nodes: document.querySelectorAll('.network-node').length })`);
  check("two: 删除延时两段线后剩 2 根线且节点仍为 4", afterDelete.wires === 2 && afterDelete.nodes === 4, afterDelete);
  // 删掉延时节点并以光路直连形成完整但瞬时的回路。
  await clickSvg(s, `.network-node[data-id="${twoDly}"] .node-body`);
  await click(s, "#delete-btn");
  await sleep(150);
  const afterNodeDelete = await s.eval(`({ wires: document.querySelectorAll('.wire').length, nodes: document.querySelectorAll('.network-node').length })`);
  check("two: 删除延时节点后剩 3 节点 2 线", afterNodeDelete.wires === 2 && afterNodeDelete.nodes === 3, afterNodeDelete);
  // 直连 bs.out1 -> bs.in1，形成瞬时自环/回路
  await connect(s, twoBs, "out1", twoBs, "in1");
  const loopVal = await validateNow(s, { expectCanRun: false });
  const hasCycle = loopVal.diagnostics.some((d) => /cycle|causal|loop/.test(d.code))
    || /cycle|causal|回路|环/.test(loopVal.diagText);
  check("two: 去掉延时直连后校验指出回路", hasCycle, loopVal.diagnostics);
  // 点击诊断定位
  if (loopVal.diagnostics.length) {
    const firstDiagSel = `#diagnostics .diagnostic[data-code="${loopVal.diagnostics[0].code}"]`;
    await click(s, firstDiagSel);
    await sleep(80);
    const located = await s.eval(`document.getElementById("canvas-status")?.textContent || ""`);
    check("two: 点击回路诊断有定位反馈", /已定位|回路|cycle|选择|instance/i.test(located) || /has-error|is-selected/.test(await s.eval(`document.getElementById("network-canvas")?.innerHTML || ""`)), located);
  }
  // 撤销 4 次（删两线、删节点、直连），用真实 Ctrl+Z 恢复并确认可运行
  await scrollCanvas(s);
  for (let i = 0; i < 4; i += 1) {
    await keyPress(s, "z", { modifiers: 2, code: "KeyZ", vk: 90 });
    await sleep(120);
  }
  const restored = await s.eval(`({ wires: document.querySelectorAll('.wire').length, nodes: document.querySelectorAll('.network-node').length })`);
  if (restored.wires !== 4) {
    // 若焦点在别处，用工具栏撤销按钮补齐直到恢复 4 线
    for (let i = 0; i < 5 && (await s.eval(`document.querySelectorAll('.wire').length`)) < 4; i += 1) {
      await click(s, "#undo-btn");
      await sleep(120);
    }
  }
  const restoredWires = await s.eval(`document.querySelectorAll('.wire').length`);
  val = await validateNow(s, { expectCanRun: true });
  check("two: 撤销修复回路后恢复 4 线并可运行", restoredWires === 4 && val.status.includes("校验通过"),
    { restoredWires, status: val.status });
  run = await startRunAndWait(s);
  recs = await readRecords(s);
  check("two: 修复后再运行得到相同轨迹", maxAbsDiff(recs.map((r) => Number(r.value)), twoRecordsBefore) === 0);

  // 截图
  const shotTwo = await screenshot(s, "cvsim-p3-network-two-path.png");
  evidence.two.screenshot = shotTwo;
  evidence.two.runStatus = run;

  // 理论模式单槽窗口：槽 0 写入的模式在槽 3 首次返回（延时 d=3）
  await selectNode(s, twoHd);
  await click(s, "#add-observation-btn");
  await sleep(120);
  await selectValue(s, "#setting-mode", "theory");
  await selectValue(s, "#setting-history", "bounded");
  await selectValue(s, "#setting-gate", "local");
  await selectValue(s, "#setting-check", "slot");
  await typeInto(s, "#setting-warmup", "0");
  await sleep(160);
  const delayedMeans = [];
  for (let k = 0; k < 4; k += 1) {
    await typeInto(s, "#start-slot-input", String(k));
    await typeInto(s, "#setting-acquisition", String(k + 1));
    await sleep(220);
    await validateNow(s, { expectCanRun: true });
    const r = await startRunAndWait(s);
    const mcards = await readMomentCards(s);
    const row = mcards.flatMap((c) => c.rows).find((x) => x.target === "homodyne");
    delayedMeans.push({ k, mean: row ? Number(row.mean) : null, variance: row ? Number(row.variance) : null,
      status: r.status, cards: mcards.length });
  }
  const expectDelayed = [0.7, 0.7, 0.7, 0.20502525316941672];
  const delayedMaxDiff = maxAbsDiff(delayedMeans.map((d) => d.mean), expectDelayed);
  check("two: 理论单槽窗口验证延时 3 槽返回（槽 0-2 为 0.7，槽 3 首次返回为 0.7·(1-1/√2)）",
    delayedMeans.every((d) => d.status.includes("已完成") && d.mean !== null) && delayedMaxDiff < 1e-12,
    { actual: delayedMeans, expected: expectDelayed, maxDiff: delayedMaxDiff });
  evidence.two.delayedReturn = { actual: delayedMeans, expected: expectDelayed, maxDiff: delayedMaxDiff };
  await selectValue(s, "#setting-mode", "sample");
  await sleep(120);

  check("two: 控制台无错误、无外部请求",
    s.errors.length === 0 && s.consoleErrors.length === 0 && s.externalRequests.length === 0,
    { errors: s.errors, console: s.consoleErrors, external: s.externalRequests });

  /* ================================================================ */
  /* 2. 六路网络 V02b                                                  */
  /* ================================================================ */
  console.log("\n=== 六路网络 V02b ===");
  const six = await Session.open("network.html", "six-path");
  sessions.push(six);
  await setupDownloads(six, downloads);
  await bootNetwork(six);
  const sixSrc = [];
  for (let i = 0; i < 6; i += 1) sixSrc.push(await addDevice(six, "coherent"));
  const sixBs = [];
  for (let i = 0; i < 4; i += 1) sixBs.push(await addDevice(six, "beamsplitter"));
  const sixDly = await addDevice(six, "delay");
  const sixPh = await addDevice(six, "phase");
  const sixHdA = await addDevice(six, "homodyne");
  const sixHdB = await addDevice(six, "homodyne");
  const sixDisA = await addDevice(six, "discard");
  const sixDisB = await addDevice(six, "discard");
  const sixKeepA = await addDevice(six, "keep");
  const sixKeepB = await addDevice(six, "keep");
  check("six: 18 个实例放置顺序与角色对应", (await nodeIds(six)).length === 18, {
    src: sixSrc, bs: sixBs, dly: sixDly, ph: sixPh, hd: [sixHdA, sixHdB],
    dis: [sixDisA, sixDisB], keep: [sixKeepA, sixKeepB],
  });
  await click(six, "#fit-btn");
  await sleep(120);
  const sixAlphas = [
    [0.31, 0.11], [-0.27, 0.19], [0.23, -0.29],
    [0.41, 0.07], [-0.17, -0.23], [0.29, -0.13],
  ];
  for (let i = 0; i < 6; i += 1) {
    const st2 = await setComplex(six, sixSrc[i], "alpha", sixAlphas[i][0], sixAlphas[i][1]);
    if (st2.error) throw new Error(`six source ${i} alpha error: ${st2.error}`);
  }
  await setParam(six, sixBs[3], "phi", "0.3");
  await setParam(six, sixDly, "d", "2");
  await setParam(six, sixPh, "theta", "0.37");
  await setParam(six, sixHdA, "phi", "0.2");
  await setParam(six, sixHdB, "phi", "-0.15");

  // 16 根线
  await connect(six, sixSrc[0], "out", sixBs[0], "in0");
  await connect(six, sixSrc[1], "out", sixBs[0], "in1");
  await connect(six, sixSrc[2], "out", sixBs[1], "in0");
  await connect(six, sixSrc[3], "out", sixBs[1], "in1");
  await connect(six, sixSrc[4], "out", sixBs[2], "in0");
  await connect(six, sixSrc[5], "out", sixBs[2], "in1");
  await connect(six, sixBs[0], "out0", sixBs[3], "in0");
  await connect(six, sixBs[1], "out0", sixBs[3], "in1");
  await connect(six, sixBs[0], "out1", sixHdA, "in");
  await connect(six, sixBs[1], "out1", sixDisA, "in");
  await connect(six, sixBs[2], "out0", sixDly, "in");
  await connect(six, sixBs[2], "out1", sixPh, "in");
  await connect(six, sixDly, "out", sixHdB, "in");
  await connect(six, sixPh, "out", sixKeepB, "in");
  await connect(six, sixBs[3], "out0", sixDisB, "in");
  await connect(six, sixBs[3], "out1", sixKeepA, "in");
  const sixCounts = await six.eval(`({ nodes: document.querySelectorAll('.network-node').length, wires: document.querySelectorAll('.wire').length })`);
  check("six: 18 实例 16 根线", sixCounts.nodes === 18 && sixCounts.wires === 16, sixCounts);

  // 终端绑定两个零差读数
  await selectNode(six, sixHdA);
  await click(six, "#add-observation-btn");
  await sleep(120);
  await selectNode(six, sixHdB);
  await click(six, "#add-observation-btn");
  await sleep(120);
  const sixTargets = await six.eval(`[...document.querySelectorAll('.target-card')].map((c) => c.querySelector('.target-name')?.value || c.querySelector('input')?.value || '')`);
  check("six: 两个零差终端绑定为观测目标", sixTargets.length === 2, sixTargets);

  // bounded 拒绝保留端
  let sixVal = await validateNow(six, { expectCanRun: false });
  check("six: bounded 历史拒绝保留端并说明原因",
    sixVal.diagnostics.length > 0 && /keep|bounded|full|history|有界|全历史/i.test(sixVal.diagText),
    sixVal.diagnostics);
  // 切换为全历史
  await selectValue(six, "#setting-history", "full");
  await sleep(200);
  sixVal = await validateNow(six, { expectCanRun: true });
  check("six: full history 校验通过且显示 22 模峰值、末槽 18 模",
    sixVal.status.includes("校验通过") && /模式峰值 22 模/.test(sixVal.info) && /末槽 18 模/.test(sixVal.info),
    sixVal.info.slice(0, 500));
  evidence.six = { validation: sixVal, targets: sixTargets };

  // 保存、关闭、重开
  const savedSix = await saveDownload(six, downloads);
  const savedSixJson = JSON.parse(savedSix.text);
  check("six: 保存文件 18 实例 16 线、history=full",
    savedSixJson.schema === "optical_network_v1"
    && savedSixJson.network.instances.length === 18
    && savedSixJson.network.connections.length === 16
    && savedSixJson.run_defaults.history === "full",
    { instances: savedSixJson.network?.instances?.length, connections: savedSixJson.network?.connections?.length,
      history: savedSixJson.run_defaults?.history });
  await six.close();
  sessions.splice(sessions.indexOf(six), 1);
  const six2 = await Session.open("network.html", "six-path-reopen");
  sessions.push(six2);
  await setupDownloads(six2, downloads);
  await bootNetwork(six2);
  await loadInputFile(six2, savedSix.path);
  const sixReopened = await six2.waitFor(`document.querySelectorAll(".network-node").length === 18 && document.querySelectorAll(".wire").length === 16`, 10000);
  check("six: 关闭页面后重开恢复 18 实例 16 线", sixReopened);
  await click(six2, "#fit-btn");
  sixVal = await validateNow(six2, { expectCanRun: true });
  check("six: 重开后校验通过并保持全历史", sixVal.status.includes("校验通过") && /history=full/.test(sixVal.info), sixVal.info.slice(0, 300));

  let sixRun = await startRunAndWait(six2, 180000);
  check("six: 8 槽 sample 运行完成 16 条记录", sixRun.status.includes("已完成") && sixRun.rows === 16, sixRun.status);
  const sixRecs = await readRecords(six2);
  const refSixRecords = REF_TWO_SIX.six_path.records.slice(0, 16);
  const sixByKey = (list) => Object.fromEntries(list.map((r) => [`${r.slot}:${r.instance}`, Number(r.op === "homodyne" ? r.value : r.value)]));
  const uiRecMap = sixByKey(sixRecs.map((r) => ({ slot: r.slot, instance: r.instance, value: r.value })));
  const refRecMap = sixByKey(refSixRecords.map((r) => ({ slot: r.slot, instance: r.instance, value: r.value })));
  const recKeys = Object.keys(refRecMap);
  const recDiffs = recKeys.map((k) => Math.abs(uiRecMap[k] - refRecMap[k]));
  const sixRecMaxDiff = Math.max(...recDiffs);
  check("six: 两路零差读数逐槽对照 Python", recKeys.length === 16 && recKeys.every((k) => k in uiRecMap) && sixRecMaxDiff < 1e-12,
    { maxDiff: sixRecMaxDiff, keys: recKeys.slice(0, 4), sample: [uiRecMap[recKeys[0]], refRecMap[recKeys[0]]] });
  check("six: 读数带单位 raw、实例与端口正确",
    sixRecs.every((r) => r.unit === "raw" && r.port === "out" && ["homodyne", "homodyne_2"].includes(r.instance)),
    sixRecs.slice(0, 2));

  // 查看保留态均值和协方差
  await selectValue(six2, "#channel-select", "retained");
  const gotRetained = await six2.waitFor(`document.querySelectorAll(".retained-card").length > 0`, 10000);
  check("six: 切换 retained 通道返回保留态卡片", gotRetained);
  const sixRetained = await readRetainedCards(six2);
  const slot7 = sixRetained.find((c) => c.slot === 7);
  const refSlot7 = REF_TWO_SIX.six_path.retained.find((r) => r.slot === 7);
  const retMeanDiff = slot7 ? maxAbsDiff(slot7.mean, refSlot7.mean) : Infinity;
  const retCovDiff = slot7 ? maxAbsDiff(slot7.covariance, refSlot7.covariance) : Infinity;
  const modeKeysUi = await six2.eval(`(() => {
    const c = document.querySelector('.retained-card[data-slot="7"]');
    if (!c) return null;
    const text = c.textContent || "";
    const m = text.match(/mode_keys: ([^]*?)output_keys:/);
    const o = text.match(/output_keys: ([^]*?)ordering:/);
    return {
      modeKeys: m ? m[1].split(', ').filter(Boolean) : [],
      outputKeys: o ? o[1].split(', ').filter(Boolean) : [],
      ordering: /ordering: xxpp/.test(text),
      title: c.querySelector('.moment-card__title')?.textContent || "",
    };
  })()`);
  check("six: slot 7 保留态均值与 32×32 协方差对照 Python",
    slot7 && slot7.mean.length === 32 && retMeanDiff < 1e-12 && retCovDiff < 1e-12,
    { slots: sixRetained.map((c) => c.slot), meanLen: slot7?.mean?.length, meanDiff: retMeanDiff, covDiff: retCovDiff });
  check("six: 保留态 mode_keys/output_keys 各 16、xxpp 顺序",
    modeKeysUi && modeKeysUi.modeKeys.length === 16 && modeKeysUi.outputKeys.length === 16 && modeKeysUi.ordering,
    modeKeysUi);
  evidence.six.records = { maxDiff: sixRecMaxDiff, rows: sixRecs.length };
  evidence.six.retained = { meanDiff: retMeanDiff, covDiff: retCovDiff, slots: sixRetained.map((c) => c.slot), keys: modeKeysUi };
  evidence.six.screenshot = await screenshot(six2, "cvsim-p3-network-six-path.png");
  const sixErrors = { errors: [...six.errors, ...six2.errors], console: [...six.consoleErrors, ...six2.consoleErrors],
    external: [...six.externalRequests, ...six2.externalRequests] };
  check("six: 控制台无错误、无外部请求", sixErrors.errors.length === 0 && sixErrors.console.length === 0 && sixErrors.external.length === 0, sixErrors);

  /* ================================================================ */
  /* 3. 四源星启版 V02b                                                */
  /* ================================================================ */
  console.log("\n=== 四源星启版 V02b ===");
  const xg = await Session.open("network.html", "xingqi");
  sessions.push(xg);
  await setupDownloads(xg, downloads);
  await bootNetwork(xg);
  const xgS = [];
  for (let i = 0; i < 4; i += 1) xgS.push(await addDevice(xg, "squeezed"));
  const xgLsrc = [];
  for (let i = 0; i < 4; i += 1) xgLsrc.push(await addDevice(xg, "loss"));
  const xgBs = [];
  for (let i = 0; i < 5; i += 1) xgBs.push(await addDevice(xg, "beamsplitter"));
  const xgLr = await addDevice(xg, "loss");
  const xgLu = await addDevice(xg, "loss");
  const xgLv = await addDevice(xg, "loss");
  const xgLz = await addDevice(xg, "loss");
  const xgLshort = await addDevice(xg, "loss");
  const xgLlong = await addDevice(xg, "loss");
  const xgDshort = await addDevice(xg, "delay");
  const xgDlong = await addDevice(xg, "delay");
  const xgLout = [];
  for (let i = 0; i < 4; i += 1) xgLout.push(await addDevice(xg, "loss"));
  const xgE = [];
  for (let i = 0; i < 4; i += 1) xgE.push(await addDevice(xg, "loss"));
  const xgHd = [];
  for (let i = 0; i < 4; i += 1) xgHd.push(await addDevice(xg, "homodyne"));
  check("xg: 33 个实例放置", (await nodeIds(xg)).length === 33, {
    squeezed: xgS, loss_src: xgLsrc, bs: xgBs, delay: [xgDshort, xgDlong], hd: xgHd,
  });
  await click(xg, "#fit-btn");
  await sleep(120);
  const XG_R0 = (10 * Math.log(10)) / 20;
  for (let i = 0; i < 4; i += 1) {
    const st3 = await setParam(xg, xgS[i], "r", String(i % 2 === 0 ? -XG_R0 : XG_R0));
    if (st3.error) throw new Error(`xg squeeze r error ${i}: ${st3.error}`);
  }
  const xgLossDb = [
    [xgLsrc[0], 0.20], [xgLsrc[1], 0.20], [xgLsrc[2], 0.20], [xgLsrc[3], 0.20],
    [xgLu, 0.07], [xgLv, 0.07], [xgLr, 0.11365], [xgLz, 0.11365],
    [xgLshort, 0.5177338095], [xgLlong, 0.992727616],
    [xgLout[0], 0.31365], [xgLout[1], 0.27], [xgLout[2], 0.27], [xgLout[3], 0.31365],
  ];
  for (const [id, db] of xgLossDb) {
    const st3 = await setLossDb(xg, id, db);
    if (st3.error) throw new Error(`xg loss dB error ${id}: ${st3.error}`);
  }
  for (const id of xgE) {
    const st3 = await setParam(xg, id, "T", "0.95");
    if (st3.error) throw new Error(`xg efficiency T error ${id}: ${st3.error}`);
  }
  await setParam(xg, xgDshort, "d", "1");
  await setParam(xg, xgDlong, "d", "128");
  // 34 根线
  for (let i = 0; i < 4; i += 1) await connect(xg, xgS[i], "out", xgLsrc[i], "in");
  await connect(xg, xgLsrc[0], "out", xgBs[0], "in0");
  await connect(xg, xgLsrc[1], "out", xgBs[0], "in1");
  await connect(xg, xgLsrc[2], "out", xgBs[1], "in0");
  await connect(xg, xgLsrc[3], "out", xgBs[1], "in1");
  await connect(xg, xgBs[0], "out0", xgLr, "in"); await connect(xg, xgLr, "out", xgBs[3], "in0");
  await connect(xg, xgBs[0], "out1", xgLu, "in"); await connect(xg, xgLu, "out", xgBs[2], "in0");
  await connect(xg, xgBs[1], "out0", xgLv, "in"); await connect(xg, xgLv, "out", xgBs[2], "in1");
  await connect(xg, xgBs[1], "out1", xgLz, "in"); await connect(xg, xgLz, "out", xgBs[4], "in1");
  await connect(xg, xgBs[2], "out0", xgLshort, "in"); await connect(xg, xgLshort, "out", xgDshort, "in");
  await connect(xg, xgDshort, "out", xgBs[3], "in1");
  await connect(xg, xgBs[2], "out1", xgLlong, "in"); await connect(xg, xgLlong, "out", xgDlong, "in");
  await connect(xg, xgDlong, "out", xgBs[4], "in0");
  const xgOutDefs = [
    [xgBs[3], "out0", 0], [xgBs[3], "out1", 1],
    [xgBs[4], "out0", 2], [xgBs[4], "out1", 3],
  ];
  for (const [bsId, port, idx] of xgOutDefs) {
    await connect(xg, bsId, port, xgLout[idx], "in");
    await connect(xg, xgLout[idx], "out", xgE[idx], "in");
    await connect(xg, xgE[idx], "out", xgHd[idx], "in");
  }
  const xgCounts = await xg.eval(`({ nodes: document.querySelectorAll('.network-node').length, wires: document.querySelectorAll('.wire').length })`);
  check("xg: 33 实例 34 根线", xgCounts.nodes === 33 && xgCounts.wires === 34, xgCounts);

  // 星启角色绑定与读出偏移
  for (let i = 0; i < 4; i += 1) {
    const okRole = await selectValue(xg, `#xg-role-${["A", "B", "C", "D"][i]}`, xgHd[i]);
    if (!okRole) throw new Error(`xingqi role ${i} select failed`);
    await sleep(120);
  }
  await typeInto(xg, "#xg-offset", "128");
  await sleep(120);
  // 设置：theory、bounded、warmup128、acq129、x+p
  await selectValue(xg, "#setting-mode", "theory");
  await selectValue(xg, "#setting-history", "bounded");
  await typeInto(xg, "#setting-warmup", "128");
  await typeInto(xg, "#setting-acquisition", "129");
  await setChecked(xg, "#setting-quad-x", true);
  await setChecked(xg, "#setting-quad-p", true);
  await sleep(250);
  let xgVal = await validateNow(xg, { expectCanRun: true });
  check("xg: 基线 128+129 槽校验通过，显示标准权重/归一化 2/零化子顺序",
    /标准权重/.test(xgVal.info) && /归一化 2/.test(xgVal.info)
    && /delta_p_1, delta_x_1, delta_p_2, delta_x_2/.test(xgVal.info)
    && /total=257/.test(xgVal.info), xgVal.info.slice(0, 700));
  const xgValidatedRuns = (xgVal.info.match(/测量设置/g) || []).length;
  check("xg: 理论 x/p 两个测量设置独立列出", xgValidatedRuns === 2, { runs: xgValidatedRuns });
  evidence.xg = { validation: xgVal };

  // 保存、关闭、重开
  const savedXg = await saveDownload(xg, downloads);
  const savedXgJson = JSON.parse(savedXg.text);
  check("xg: 保存文件 33 实例 34 线，含星启角色与读数偏移",
    savedXgJson.schema === "optical_network_v1"
    && savedXgJson.network.instances.length === 33
    && savedXgJson.network.connections.length === 34
    && savedXgJson.observations.xingqi?.roles?.A === xgHd[0]
    && savedXgJson.observations.xingqi?.readout_offset === 128
    && savedXgJson.observations.start_slot === null,
    { instances: savedXgJson.network?.instances?.length, connections: savedXgJson.network?.connections?.length,
      xgObs: savedXgJson.observations?.xingqi, start: savedXgJson.observations?.start_slot });
  await xg.close();
  sessions.splice(sessions.indexOf(xg), 1);
  const xg2 = await Session.open("network.html", "xingqi-reopen");
  sessions.push(xg2);
  await setupDownloads(xg2, downloads);
  await bootNetwork(xg2);
  await loadInputFile(xg2, savedXg.path);
  const xgReopened = await xg2.waitFor(`document.querySelectorAll(".network-node").length === 33 && document.querySelectorAll(".wire").length === 34`, 12000);
  check("xg: 关闭页面后重开恢复 33 实例 34 线", xgReopened);
  const roleRestored = await xg2.eval(`["A","B","C","D"].map((r) => document.getElementById("xg-role-" + r)?.value)`);
  const settingsRestored = await xg2.eval(`({ mode: document.getElementById("setting-mode")?.value,
    history: document.getElementById("setting-history")?.value,
    warmup: document.getElementById("setting-warmup")?.value,
    acq: document.getElementById("setting-acquisition")?.value,
    qx: document.getElementById("setting-quad-x")?.checked,
    qp: document.getElementById("setting-quad-p")?.checked })`);
  check("xg: 重开后角色绑定和设置保持",
    JSON.stringify(roleRestored) === JSON.stringify(xgHd)
    && settingsRestored.mode === "theory" && settingsRestored.history === "bounded"
    && settingsRestored.warmup === "128" && settingsRestored.acq === "129"
    && settingsRestored.qx === true && settingsRestored.qp === true,
    { roleRestored, settingsRestored });
  await click(xg2, "#fit-btn");
  xgVal = await validateNow(xg2, { expectCanRun: true });
  check("xg: 重开后校验通过", xgVal.status.includes("校验通过"), xgVal.status);

  // 窗口检查：128、256 槽都没有完整基线窗口
  const setXgWindow = async (warmup, acq) => {
    await typeInto(xg2, "#setting-warmup", String(warmup));
    await typeInto(xg2, "#setting-acquisition", String(acq));
    await sleep(180);
  };
  await setChecked(xg2, "#setting-quad-p", false);
  await setXgWindow(0, 128);
  await validateNow(xg2, { expectCanRun: true });
  let xgRun = await startRunAndWait(xg2, 120000);
  let cards = await readMomentCards(xg2);
  const cards128 = cards.map((c) => ({ query: c.query, valid: c.valid, reason: c.reason, db: c.rows.map((r) => r.db), stats: c.hasStatsTable }));
  const results128 = await xg2.eval(`(() => ({
    hint: document.querySelector("#results-body .hint")?.textContent || "",
    hasTable: document.querySelectorAll("#results-body .result-table").length > 0,
    hasDb: document.querySelectorAll("#results-body [data-db]").length > 0,
  }))()`);
  const noDb128 = cards.every((c) => !c.valid && !c.hasStatsTable && c.rows.every((r) => r.db === null))
    && !results128.hasTable && !results128.hasDb
    && (cards.length === 0 ? /没有理论矩窗口|尚未提交/.test(results128.hint) : true);
  check("xg: 128 槽无完整基线窗口，不输出统计量和 dB",
    xgRun.status.includes("已完成") && noDb128,
    { cards: cards128, results: results128, status: xgRun.status });
  await setXgWindow(0, 256);
  await validateNow(xg2, { expectCanRun: true });
  xgRun = await startRunAndWait(xg2, 150000);
  cards = await readMomentCards(xg2);
  const cards256 = cards.map((c) => ({ query: c.query, valid: c.valid, reason: c.reason, db: c.rows.map((r) => r.db), stats: c.hasStatsTable }));
  const noDb256 = cards.every((c) => !c.valid && !c.hasStatsTable && c.rows.every((r) => r.db === null));
  check("xg: 256 槽仍无完整基线窗口且显示未完成原因",
    xgRun.status.includes("已完成") && noDb256 && cards.some((c) => c.reason === "incomplete" || /未完成/.test(c.text)),
    { cards: cards256, status: xgRun.status });
  evidence.xg.windows = { slots128: cards128, slots256: cards256 };

  // 基线：x+p，预热128，采集129，257 槽
  await setXgWindow(128, 129);
  await setChecked(xg2, "#setting-quad-p", true);
  await sleep(220);
  xgVal = await validateNow(xg2, { expectCanRun: true });
  check("xg: 基线 x+p 设置生效，总时长 10280 ns",
    /mode=theory/.test(xgVal.info) && /warmup=128/.test(xgVal.info)
    && /acquisition=129/.test(xgVal.info) && /total=257/.test(xgVal.info)
    && /总时长 10280 ns/.test(xgVal.info), xgVal.info.slice(0, 500));
  const t0Baseline = Date.now();
  xgRun = await startRunAndWait(xg2, 300000);
  const baselineMs = Date.now() - t0Baseline;
  const progressText = await xg2.eval(`document.getElementById("progress-list")?.textContent || ""`);
  const progressItems = await xg2.eval(`[...document.querySelectorAll(".progress-item")].map((e) => ({ setting: e.dataset.setting, status: e.dataset.status, text: e.textContent }))`);
  check("xg: 运行完成并分别显示 x、p 两轴进度与 257 槽时间",
    xgRun.status.includes("已完成") && progressItems.length === 2
    && progressItems.every((p) => /已完成 257\/257 槽/.test(p.text) && /末槽 256/.test(p.text)
      && /预热 128 槽/.test(p.text) && /采集 129 槽/.test(p.text) && /采集区间 \[128, 257\)/.test(p.text))
    && /总执行 257 槽/.test(progressText) && /总时长 10280 ns/.test(progressText)
    && /末槽时间 10240 ns/.test(progressText),
    { status: xgRun.status, progress: progressText.slice(0, 600), items: progressItems.map((p) => p.text.slice(0, 260)) });
  cards = await readMomentCards(xg2);
  const cardByQuery = Object.fromEntries(cards.map((c) => [`${c.setting}:${c.query}`, c]));
  evidence.xg.baseline = { ms: baselineMs, cards: cards.map((c) => ({ setting: c.setting, query: c.query, valid: c.valid,
    start_slot: c.start_slot, end_slot: c.end_slot, targetOrder: c.targetOrder, rows: c.rows,
    text: c.text.slice(0, 500), covRows: c.covariance.length })) };
  const outX = cards.find((c) => c.setting === "x" && /outputs/.test(c.query));
  const outP = cards.find((c) => c.setting === "p" && /outputs/.test(c.query));
  const nulX = cards.find((c) => c.setting === "x" && /nullifiers/.test(c.query));
  const nulP = cards.find((c) => c.setting === "p" && /nullifiers/.test(c.query));
  check("xg: 四张理论卡片齐全且全部有效、区间 [128, 257)",
    cards.length === 4 && [outX, outP, nulX, nulP].every(Boolean)
    && cards.every((c) => c.valid && c.start_slot === 128 && c.end_slot === 257 && c.reason === ""),
    cards.map((c) => [c.setting, c.query, c.valid, c.start_slot, c.end_slot, c.reason]));
  const expectedOrder = "A_0, B_0, C_0, D_0, A_1, B_1, C_128, D_128";
  check("xg: 八输出顺序 A_0,B_0,C_0,D_0,A_1,B_1,C_128,D_128",
    outX?.targetOrder === expectedOrder && outP?.targetOrder === expectedOrder,
    { x: outX?.targetOrder, p: outP?.targetOrder });
  if (outX && outP && nulX && nulP) {
    const base = XG_CASE.baseline.expected;
    const xCovDiff = maxAbsDiff(outX.covariance, REF_XG_COV.cases.baseline.x);
    const pCovDiff = maxAbsDiff(outP.covariance, REF_XG_COV.cases.baseline.p);
    check("xg: x/p 八输出协方差对照独立系数参照 atol=1e-10",
      xCovDiff < 1e-10 && pCovDiff < 1e-10 && outX.covariance.length === 8 && outP.covariance.length === 8,
      { xDiff: xCovDiff, pDiff: pCovDiff });
    const dBMap = {
      delta_p_1: Number(nulP.rows.find((r) => r.target === "delta_p_1")?.db),
      delta_x_1: Number(nulX.rows.find((r) => r.target === "delta_x_1")?.db),
      delta_p_2: Number(nulP.rows.find((r) => r.target === "delta_p_2")?.db),
      delta_x_2: Number(nulX.rows.find((r) => r.target === "delta_x_2")?.db),
    };
    const dbOrdered = [dBMap.delta_p_1, dBMap.delta_x_1, dBMap.delta_p_2, dBMap.delta_x_2];
    const dbDiff = maxAbsDiff(dbOrdered, base.nullifier_db);
    check("xg: 四条零化子 dB 对照全精度夹具 atol=1e-10, rtol=0",
      dbOrdered.every(Number.isFinite) && dbDiff < 1e-10,
      { maxDiff: dbDiff, actual: dbOrdered, expected: base.nullifier_db });
    check("xg: 零化子目标顺序与固定顺序 delta_p_1,delta_x_1,delta_p_2,delta_x_2",
      nulP.targetOrder === "delta_p_1, delta_p_2" && nulX.targetOrder === "delta_x_1, delta_x_2",
      { x: nulX.targetOrder, p: nulP.targetOrder });
    const varA = Number(outX.rows.find((r) => r.target === "A_0")?.variance);
    const varB = Number(outX.rows.find((r) => r.target === "B_0")?.variance);
    const varDiff = Math.max(Math.abs(varA - base.port_var_x.A_0), Math.abs(varB - base.port_var_x.B_0));
    check("xg: 槽 128 的 A_0、B_0 方差对照夹具 atol=1e-10",
      varDiff < 1e-10, { varA, varB, expected: base.port_var_x, maxDiff: varDiff });
    check("xg: 界面标注真空归一化 2 与 dB 公式",
      /真空归一化 2/.test(nulX.text) && /dB = -10 log10\(var \/ 2\)/.test(nulX.text),
      nulX.text.slice(0, 400));
    check("xg: 输出方差显示 dB 仅出现在零化子卡片",
      outX.rows.every((r) => r.db === null) && nulX.rows.every((r) => r.db !== null && r.dbText.endsWith("dB")),
      { outRows: outX.rows, nulRows: nulX.rows });
    evidence.xg.baseline = {
      ...evidence.xg.baseline,
      nullifierDb: dbOrdered, nullifierMaxDiff: dbDiff,
      portVarX: { A_0: varA, B_0: varB, maxDiff: varDiff },
      covMaxDiff: { x: xCovDiff, p: pCovDiff },
      expectedNullifierDb: base.nullifier_db,
    };
  }
  evidence.xg.screenshot = await screenshot(xg2, "cvsim-p3-network-xingqi-baseline.png");

  // 故障场景一：长延时 127，读出偏移保持 128
  await setParam(xg2, xgDlong, "d", "127");
  await sleep(220);
  xgVal = await validateNow(xg2, { expectCanRun: true });
  check("xg: 长臂 127 槽时界面显示末槽 128 模", /末槽 128 模/.test(xgVal.info), xgVal.info.slice(0, 400));
  xgRun = await startRunAndWait(xg2, 300000);
  cards = await readMomentCards(xg2);
  const delayNulX = cards.find((c) => c.setting === "x" && /nullifiers/.test(c.query));
  const delayNulP = cards.find((c) => c.setting === "p" && /nullifiers/.test(c.query));
  const delayDb = [
    Number(delayNulP?.rows.find((r) => r.target === "delta_p_1")?.db),
    Number(delayNulX?.rows.find((r) => r.target === "delta_x_1")?.db),
    Number(delayNulP?.rows.find((r) => r.target === "delta_p_2")?.db),
    Number(delayNulX?.rows.find((r) => r.target === "delta_x_2")?.db),
  ];
  const delayExp = XG_CASE.delay_127.expected.nullifier_db;
  const delayDiff = maxAbsDiff(delayDb, delayExp);
  check("xg: 长臂 127 四条零化子对照夹具 atol=1e-10，最差约 -3.34994 dB",
    xgRun.status.includes("已完成") && delayDiff < 1e-10 && Math.min(...delayDb) <= -3.34994,
    { actual: delayDb, expected: delayExp, maxDiff: delayDiff });
  evidence.xg.delay127 = { actual: delayDb, expected: delayExp, maxDiff: delayDiff };

  // 故障场景二：恢复长臂 128，交换输出 A/B 损耗
  await setParam(xg2, xgDlong, "d", "128");
  await setLossDb(xg2, xgLout[0], 0.27);
  await setLossDb(xg2, xgLout[1], 0.31365);
  await sleep(250);
  xgVal = await validateNow(xg2, { expectCanRun: true });
  xgRun = await startRunAndWait(xg2, 300000);
  cards = await readMomentCards(xg2);
  const swapOutX = cards.find((c) => c.setting === "x" && /outputs/.test(c.query));
  const swapNulX = cards.find((c) => c.setting === "x" && /nullifiers/.test(c.query));
  const swapNulP = cards.find((c) => c.setting === "p" && /nullifiers/.test(c.query));
  const swapDb = [
    Number(swapNulP?.rows.find((r) => r.target === "delta_p_1")?.db),
    Number(swapNulX?.rows.find((r) => r.target === "delta_x_1")?.db),
    Number(swapNulP?.rows.find((r) => r.target === "delta_p_2")?.db),
    Number(swapNulX?.rows.find((r) => r.target === "delta_x_2")?.db),
  ];
  const swapExp = XG_CASE.tap_a_to_b.expected;
  const swapDbDiff = maxAbsDiff(swapDb, swapExp.nullifier_db);
  const swapA = Number(swapOutX?.rows.find((r) => r.target === "A_0")?.variance);
  const swapB = Number(swapOutX?.rows.find((r) => r.target === "B_0")?.variance);
  const swapVarDiff = Math.max(Math.abs(swapA - swapExp.port_var_x.A_0), Math.abs(swapB - swapExp.port_var_x.B_0));
  check("xg: 交换输出 A/B 损耗后四条零化子仍近似基线且符合夹具",
    swapDbDiff < 1e-10, { actual: swapDb, expected: swapExp.nullifier_db, maxDiff: swapDbDiff });
  check("xg: 交换 A/B 损耗后 A、B 方差互换",
    swapVarDiff < 1e-10
    && Math.abs(swapA - Math.abs(evidence.xg.baseline.portVarX.B_0)) < 1e-10
    && Math.abs(swapB - Math.abs(evidence.xg.baseline.portVarX.A_0)) < 1e-10,
    { swapA, swapB, baselineA: evidence.xg.baseline.portVarX.A_0, baselineB: evidence.xg.baseline.portVarX.B_0,
      expected: swapExp.port_var_x, maxDiff: swapVarDiff });
  evidence.xg.tapSwap = { actual: swapDb, expected: swapExp.nullifier_db, maxDiff: swapDbDiff,
    varA: swapA, varB: swapB, varDiff: swapVarDiff };
  evidence.xg.screenshotFault = await screenshot(xg2, "cvsim-p3-network-xingqi-tap-swap.png");

  // 极限场景一：真空（四源 r=0，保留全部损耗与效率）
  await setLossDb(xg2, xgLout[0], 0.31365);
  await setLossDb(xg2, xgLout[1], 0.27);
  for (let i = 0; i < 4; i += 1) await setParam(xg2, xgS[i], "r", "0");
  await sleep(250);
  xgVal = await validateNow(xg2, { expectCanRun: true });
  xgRun = await startRunAndWait(xg2, 300000);
  cards = await readMomentCards(xg2);
  const readNullifiers = (list) => {
    const nx = list.find((c) => c.setting === "x" && /nullifiers/.test(c.query));
    const np = list.find((c) => c.setting === "p" && /nullifiers/.test(c.query));
    const ox = list.find((c) => c.setting === "x" && /outputs/.test(c.query));
    return {
      db: [
        Number(np?.rows.find((r) => r.target === "delta_p_1")?.db),
        Number(nx?.rows.find((r) => r.target === "delta_x_1")?.db),
        Number(np?.rows.find((r) => r.target === "delta_p_2")?.db),
        Number(nx?.rows.find((r) => r.target === "delta_x_2")?.db),
      ],
      varA: Number(ox?.rows.find((r) => r.target === "A_0")?.variance),
      varB: Number(ox?.rows.find((r) => r.target === "B_0")?.variance),
    };
  };
  const vacGot = readNullifiers(cards);
  const vacExp = XG_CASE.vacuum.expected;
  const vacDbDiffZero = maxAbsDiff(vacGot.db, [0, 0, 0, 0]);
  const vacDbDiffFix = maxAbsDiff(vacGot.db, vacExp.nullifier_db);
  const vacVarDiff = Math.max(Math.abs(vacGot.varA - vacExp.port_var_x.A_0), Math.abs(vacGot.varB - vacExp.port_var_x.B_0));
  check("xg: 真空极限四条零化子约 0 dB、A/B 方差约 0.5",
    xgRun.status.includes("已完成") && vacDbDiffZero < 1e-10 && vacDbDiffFix < 1e-10 && vacVarDiff < 1e-10,
    { actual: vacGot, expected: vacExp, maxDiffZero: vacDbDiffZero, maxDiffFixture: vacDbDiffFix, varDiff: vacVarDiff });
  evidence.xg.vacuum = { actual: vacGot, expected: vacExp, maxDiffZero: vacDbDiffZero,
    maxDiffFixture: vacDbDiffFix, varDiff: vacVarDiff };
  evidence.xg.screenshotVacuum = await screenshot(xg2, "cvsim-p3-network-xingqi-vacuum.png");

  // 极限场景二：无损（恢复 10 dB 压缩，全部损耗设 0 dB，效率 T=1）
  for (let i = 0; i < 4; i += 1) {
    await setParam(xg2, xgS[i], "r", String(i % 2 === 0 ? -XG_R0 : XG_R0));
  }
  for (const id of [...xgLossDb.map(([lid]) => lid), ...xgE]) {
    const st3 = await setLossDb(xg2, id, 0);
    if (st3.error) throw new Error(`xg lossless error ${id}: ${st3.error}`);
  }
  await sleep(250);
  xgVal = await validateNow(xg2, { expectCanRun: true });
  xgRun = await startRunAndWait(xg2, 300000);
  cards = await readMomentCards(xg2);
  const losslessGot = readNullifiers(cards);
  const losslessExp = XG_CASE.lossless.expected;
  const losslessDbDiff = maxAbsDiff(losslessGot.db, losslessExp.nullifier_db);
  const losslessDbDiffTen = maxAbsDiff(losslessGot.db, [10, 10, 10, 10]);
  const losslessVarDiff = Math.max(
    Math.abs(losslessGot.varA - losslessExp.port_var_x.A_0),
    Math.abs(losslessGot.varB - losslessExp.port_var_x.B_0),
  );
  check("xg: 无损极限四条零化子约 10 dB、A/B 方差约 2.525",
    xgRun.status.includes("已完成") && losslessDbDiff < 1e-10 && losslessDbDiffTen < 1e-10
    && losslessVarDiff < 1e-10,
    { actual: losslessGot, expected: losslessExp, maxDiff: losslessDbDiff,
      maxDiffTen: losslessDbDiffTen, varDiff: losslessVarDiff });
  evidence.xg.lossless = { actual: losslessGot, expected: losslessExp, maxDiff: losslessDbDiff,
    maxDiffTen: losslessDbDiffTen, varDiff: losslessVarDiff };
  evidence.xg.screenshotLossless = await screenshot(xg2, "cvsim-p3-network-xingqi-lossless.png");

  check("xg: 控制台无错误、无外部请求",
    xg2.errors.length === 0 && xg2.consoleErrors.length === 0 && xg2.externalRequests.length === 0,
    { errors: xg2.errors, console: xg2.consoleErrors, external: xg2.externalRequests });

  /* ================================================================ */
  /* 4. A7 交互注入、错误文件、迟到结果、预算、忙/取消/释放与窄窗口      */
  /* ================================================================ */
  console.log("\n=== A7 交互注入与窄窗口 ===");
  const a7 = await Session.open("network.html", "a7-interactions");
  sessions.push(a7);
  await setupDownloads(a7, downloads);
  await bootNetwork(a7);
  const a7C1 = await addDevice(a7, "coherent");
  const a7C2 = await addDevice(a7, "coherent");
  const a7Bs = await addDevice(a7, "beamsplitter");
  const a7Hd1 = await addDevice(a7, "homodyne");
  const a7Hd2 = await addDevice(a7, "homodyne");
  await click(a7, "#fit-btn");
  await sleep(120);
  await setComplex(a7, a7C1, "alpha", 0.7, 0);
  await setComplex(a7, a7C2, "alpha", 0.3, 0);
  await setParam(a7, a7Bs, "theta", "-0.7853981633974483");
  await setParam(a7, a7Bs, "phi", "0");
  await setParam(a7, a7Hd1, "phi", "0");
  await setParam(a7, a7Hd2, "phi", "0");
  await connect(a7, a7C1, "out", a7Bs, "in0");
  await connect(a7, a7C2, "out", a7Bs, "in1");
  await connect(a7, a7Bs, "out0", a7Hd1, "in");
  await connect(a7, a7Bs, "out1", a7Hd2, "in");
  const a7BaseVal = await validateNow(a7, { expectCanRun: true });
  check("a7: 空白搭建 5 节点 4 线并校验通过", (await countGraph(a7)).nodes === 5
    && (await countGraph(a7)).wires === 4 && a7BaseVal.status.includes("校验通过"),
    { ids: await nodeIds(a7), val: a7BaseVal.status });

  // Shift 点击加选与取消：每次节点点击只触发一次选择，尾随 click 不再抵消
  await selectNode(a7, a7C1);
  const readSelected = () => a7.eval(`[...document.querySelectorAll(".network-node.is-selected")].map((el) => el.dataset.id).sort()`);
  const singleSel = await readSelected();
  await clickSvg(a7, `.network-node[data-id="${a7C2}"] .node-body`, { modifiers: 8 });
  await sleep(90);
  const addSel = await readSelected();
  await clickSvg(a7, `.network-node[data-id="${a7C1}"] .node-body`, { modifiers: 8 });
  await sleep(90);
  const removeSel = await readSelected();
  check("a7: Shift 点击节点加选与再次点击取消，普通点击仍单选",
    singleSel.length === 1 && singleSel[0] === a7C1
    && addSel.length === 2 && addSel.includes(a7C1) && addSel.includes(a7C2)
    && removeSel.length === 1 && removeSel[0] === a7C2,
    { singleSel, addSel, removeSel });
  await selectNode(a7, a7C1);

  // 错误接线 1：光学扇出
  let beforeBad = await countGraph(a7);
  await clickPort(a7, a7C1, "out");
  await clickPort(a7, a7Hd2, "in");
  const fanoutStatus = await statusText(a7);
  const afterFanout = await countGraph(a7);
  check("a7: 光学输出重复扇出被拒绝并给出 optical_fanout 定位信息",
    /optical_fanout/.test(fanoutStatus) && fanoutStatus.includes(`${a7C1}.out`)
    && afterFanout.wires === beforeBad.wires && afterFanout.nodes === beforeBad.nodes,
    { status: fanoutStatus, beforeBad, afterFanout });
  // 错误接线 3：经典读数输出不能起光学线；4. 输入端口不能作起点
  await clickPort(a7, a7Hd1, "out");
  const classicalStatus = await statusText(a7);
  const pendingHiddenAfterClassical = await a7.eval(`document.getElementById("cancel-pending-btn")?.hidden`);
  await clickPort(a7, a7Bs, "in0");
  const inputStartStatus = await statusText(a7);
  const afterBadWires = await countGraph(a7);
  check("a7: 经典输出与输入端点作起点均被拒绝，草稿保持 5 节点 4 线",
    /经典读数通过可绑定参数的读数引用绑定/.test(classicalStatus)
    && pendingHiddenAfterClassical === true
    && /请从输出端口开始接线/.test(inputStartStatus)
    && afterBadWires.nodes === beforeBad.nodes && afterBadWires.wires === beforeBad.wires,
    { classicalStatus, inputStartStatus, pendingHiddenAfterClassical, afterBadWires });

  // 未连接相移器：其输出空闲，用来注入输入端口重复驱动
  const a7Ph = await addDevice(a7, "phase");
  const beforeDup7 = await countGraph(a7);
  await clickPort(a7, a7Ph, "out");
  await clickPort(a7, a7Hd1, "in");
  const dupDriveStatus = await statusText(a7);
  const afterDup = await countGraph(a7);
  check("a7: 输入重复驱动被拒绝并给出 duplicate_drive 定位信息",
    /duplicate_drive/.test(dupDriveStatus) && dupDriveStatus.includes(`${a7Hd1}.in`)
    && afterDup.wires === beforeDup7.wires && afterDup.nodes === beforeDup7.nodes,
    { status: dupDriveStatus, beforeDup7, afterDup });
  await sleep(250);
  const phaseVal = await validateNow(a7, { expectCanRun: false });
  let phaseDiag = phaseVal.diagnostics.find((d) => d.instance === a7Ph || d.instance === undefined) || phaseVal.diagnostics[0];
  let diagLocated = "";
  if (phaseVal.diagnostics.length) {
    const diagSel = `#diagnostics .diagnostic[data-code="${phaseVal.diagnostics[0].code}"]`;
    await click(a7, diagSel);
    await sleep(100);
    diagLocated = await statusText(a7);
  }
  check("a7: 未连接相移器的校验诊断可定位到器件/端口",
    phaseDiag && phaseVal.diagnostics.length > 0 && /已定位：/.test(diagLocated),
    { diagnostics: phaseVal.diagnostics.map((d) => ({ code: d.code, instance: d.instance, port: d.port })), diagLocated });
  await selectNode(a7, a7Ph);
  const boundSource = await selectValue(a7, "#inspector .param-source", "readout");
  await sleep(180);
  const refAfterBind = await a7.eval(`(() => ({
    bound: document.querySelector("#inspector .readout-editor select[data-ref-field='instance']")?.value || "",
    text: document.getElementById("inspector")?.textContent || "",
  }))()`);
  check("a7: 相移参数切换为 ReadoutRef 后绑定到首个零差实例",
    boundSource && refAfterBind.bound === a7Hd1,
    { boundSource, bound: refAfterBind.bound });

  // 复制带跨选区引用的相移器，检查提示与删除/撤销/重做
  await selectNode(a7, a7Ph);
  await click(a7, "#duplicate-btn");
  await sleep(160);
  const afterDupNode = await countGraph(a7);
  const copyNotice = await a7.eval(`document.querySelector("#inspector .notice--warn")?.textContent || ""`);
  const copyRef = await a7.eval(`document.querySelector("#inspector .readout-editor select[data-ref-field='instance']")?.value || ""`);
  const hasCopyId = (await nodeIds(a7)).includes(`${a7Ph}_copy`);
  check("a7: 复制带外部读数引用的相移器生成副本并提示跨选区引用仍指向原实例",
    hasCopyId && afterDupNode.nodes === 7 && /复制后跨选区读数引用仍指向原实例/.test(copyNotice)
    && copyNotice.includes(`${a7Ph}.theta`) && copyNotice.includes(a7Hd1)
    && copyRef === a7Hd1,
    { hasCopyId, afterDupNode, copyNotice, copyRef });
  await click(a7, "#delete-btn");
  await sleep(150);
  const afterDelCopy = await countGraph(a7);
  await keyPress(a7, "z", { modifiers: 2, code: "KeyZ", vk: 90 });
  await sleep(150);
  const afterUndoCopy = await countGraph(a7);
  await keyPress(a7, "z", { modifiers: 10, code: "KeyZ", vk: 90 });
  await sleep(150);
  const afterRedoCopy = await countGraph(a7);
  check("a7: 复制后删除副本、Ctrl+Z 撤销恢复、Ctrl+Shift+Z 重做删除均保持节点计数正确",
    afterDelCopy.nodes === 6 && afterUndoCopy.nodes === 7 && afterRedoCopy.nodes === 6,
    { afterDelCopy, afterUndoCopy, afterRedoCopy });
  // 选中相移器用键盘 Delete 删除，再 Ctrl+Z / Ctrl+Y 往返
  await selectNode(a7, a7Ph);
  await keyPress(a7, "Delete", { vk: 46, code: "Delete" });
  await sleep(150);
  const afterDeletePhase = await countGraph(a7);
  await ctrlKey(a7, "z", 90);
  await sleep(150);
  const afterUndoPhase = await countGraph(a7);
  await ctrlKey(a7, "y", 89);
  await sleep(150);
  const afterRedoPhase = await countGraph(a7);
  const a7CleanVal = await validateNow(a7, { expectCanRun: true });
  check("a7: Delete 删除相移器后 Ctrl+Z 恢复、Ctrl+Y 再删除，网络回到 5 节点 4 线并可运行",
    afterDeletePhase.nodes === 5 && afterUndoPhase.nodes === 6 && afterRedoPhase.nodes === 5
    && a7CleanVal.status.includes("校验通过"),
    { afterDeletePhase, afterUndoPhase, afterRedoPhase, status: a7CleanVal.status });

  // 超长显示名
  const longName = "主分束器_这是一个非常长的显示名称用于窄窗口可达性验证_ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789";
  await selectNode(a7, a7Bs);
  await typeInto(a7, "#rename-input", longName);
  const longInfo = await a7.eval(`(() => ({
    title: document.querySelector('.network-node[data-id="${a7Bs}"] title')?.textContent || "",
    label: document.querySelector('.network-node[data-id="${a7Bs}"] .node-label')?.textContent || "",
    idPresent: !!document.querySelector('.network-node[data-id="${a7Bs}"]'),
    renameValue: document.getElementById("rename-input")?.value || "",
  }))()`);
  const a7RenameVal = await validateNow(a7, { expectCanRun: true });
  check("a7: 超长显示名显示省略号但 title 与输入保留原名，稳定 ID 不变且校验通过",
    longInfo.idPresent && longInfo.title.includes(longName) && longInfo.label.endsWith("…")
    && longInfo.renameValue === longName && a7RenameVal.status.includes("校验通过"),
    { title: longInfo.title, label: longInfo.label, renameValue: longInfo.renameValue });

  // 坏文件：保留当前画布、指纹与撤销栈
  const a7BadDir = path.join(tmpRoot, "bad-a7");
  fs.mkdirSync(a7BadDir, { recursive: true });
  const badSpecs = [
    ["bad_json.json", "{not json", "不是合法 JSON"],
    ["old_circuit_v1.json", JSON.stringify({ schema: "circuit_v1", nmode: 2, ops: [] }), "旧五线谱 circuit_v1"],
    ["wrong_schema.json", JSON.stringify({ schema: "mystery_v1" }), "不支持的文件格式 mystery_v1"],
    ["wrong_version.json", JSON.stringify({ schema: "optical_network_v1", design_id: "x", library_version: "999" }), "器件库版本不匹配"],
    ["no_design_id.json", JSON.stringify({ schema: "optical_network_v1", library_version: "1", network: { instances: [], connections: [] } }), "缺少有效的 design_id"],
    ["unknown_kind.json", JSON.stringify({ schema: "optical_network_v1", design_id: "x", library_version: "1",
      network: { instances: [{ id: "u1", kind: "flux_capacitor", version: 1, basis: "discrete_orthogonal", params: {} }], connections: [] } }), "未知器件类型 flux_capacitor"],
  ];
  for (const [name, text] of badSpecs) fs.writeFileSync(path.join(a7BadDir, name), text, "utf8");
  // 先做一次参数编辑作为撤销目标
  await setComplex(a7, a7C2, "alpha", 0.6, 0);
  const valBeforeBad = await validateNow(a7, { expectCanRun: true });
  const fpBeforeBad = await a7.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
  const badFileResults = [];
  for (const [name, , expect] of badSpecs) {
    await loadInputFile(a7, path.join(a7BadDir, name));
    await sleep(220);
    const status = await statusText(a7);
    const g = await countGraph(a7);
    const fp = await a7.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
    badFileResults.push({ name, status, nodes: g.nodes, wires: g.wires, fpSame: fp === fpBeforeBad, expectOk: status.includes(expect) });
  }
  check("a7: 六类错误文件均给出原因，当前 5 节点 4 线、指纹和画布不变",
    badFileResults.every((r) => r.expectOk && r.nodes === 5 && r.wires === 4 && r.fpSame),
    { fpBeforeBad, results: badFileResults });
  const baseLoad = {
    schema: "optical_network_v1",
    design_id: "bad_layout_meta",
    library_version: "1",
    network: {
      instances: [{ id: "v0", kind: "vacuum", version: 1, basis: "discrete_orthogonal", params: {} }],
      connections: [],
    },
  };
  const badMetaSpecs = [
    ["bad_library_version.json", { ...baseLoad, library_version: 1 }, "library_version 必须是字符串"],
    ["bad_start_slot.json", { ...baseLoad, observations: { start_slot: -1, targets: [] } }, "observations.start_slot 必须是非负整数"],
    ["bad_zoom.json", { ...baseLoad, layout: { view: { zoom: 0 } } }, "layout.view.zoom 必须为正"],
  ];
  for (const [name, obj] of badMetaSpecs) {
    fs.writeFileSync(path.join(a7BadDir, name), JSON.stringify(obj), "utf8");
  }
  const badMetaResults = [];
  for (const [name, , expect] of badMetaSpecs) {
    await loadInputFile(a7, path.join(a7BadDir, name));
    await sleep(220);
    const status = await statusText(a7);
    const g = await countGraph(a7);
    const fp = await a7.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
    badMetaResults.push({ name, status, nodes: g.nodes, wires: g.wires, fpSame: fp === fpBeforeBad, expectOk: status.includes(expect) });
  }
  check("a7: 非法 library_version、start_slot 与 zoom 文件均拒绝且画布不变",
    badMetaResults.every((r) => r.expectOk && r.nodes === 5 && r.wires === 4 && r.fpSame),
    { results: badMetaResults });
  await ctrlKey(a7, "z", 90);
  await sleep(200);
  await selectNode(a7, a7C2);
  const alphaAfterUndoBad = await a7.eval(`document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-re')?.value`);
  await keyPress(a7, "z", { modifiers: 10, code: "KeyZ", vk: 90 });
  await sleep(200);
  await selectNode(a7, a7C2);
  const alphaNow = await a7.eval(`document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-re')?.value`);
  check("a7: 错误文件之后撤销栈仍可还原上一步参数编辑",
    alphaAfterUndoBad === "0.3" && alphaNow === "0.6",
    { alphaAfterUndoBad, alphaNow });

  // 设置栏非法数值不写入 run_defaults，保存文件仍能被后端解析
  await typeInto(a7, "#setting-acquisition", "abc");
  await sleep(220);
  const invalidSettingError = await a7.eval(`document.getElementById("settings-error")?.textContent || ""`);
  const savedAfterBadSetting = await saveDownload(a7, downloads);
  const parsedSavedAfterBadSetting = JSON.parse(savedAfterBadSetting.text);
  const savedAcq = parsedSavedAfterBadSetting.run_defaults?.acquisition_slots;
  const validateSavedResp = await fetch(`${BASE}/network/validate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ design: parsedSavedAfterBadSetting }),
  });
  const validateSavedBody = await validateSavedResp.json();
  check("a7: 设置栏非法数值保留原合法值，保存文件可被后端解析",
    /采集槽数/.test(invalidSettingError) && typeof savedAcq === "number" && savedAcq === 8
    && validateSavedResp.ok && validateSavedBody.can_run === true,
    { invalidSettingError, savedAcq, status: validateSavedResp.status, canRun: validateSavedBody.can_run });
  await typeInto(a7, "#setting-acquisition", "8");
  await sleep(200);

  // 有未保存修改时新建/打开先确认，取消则保留画布、撤销栈与状态
  await setComplex(a7, a7C2, "alpha", 0.55, 0);
  await sleep(180);
  const fpBeforeConfirm = await a7.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
  const graphBeforeConfirm = await countGraph(a7);
  const undoBeforeConfirm = await a7.eval(`!document.getElementById("undo-btn")?.disabled`);
  const validCancelFile = path.join(a7BadDir, "valid_cancel.json");
  fs.writeFileSync(validCancelFile, JSON.stringify({
    ...baseLoad,
    design_id: "cancel_open",
    layout: { view: { x: 0, y: 0, zoom: 1 } },
    observations: { start_slot: null, targets: [] },
  }), "utf8");
  await a7.eval(`window.__probeConfirm = window.confirm; window.confirm = () => false;`);
  await click(a7, "#new-btn");
  await sleep(180);
  const newCancelStatus = await statusText(a7);
  const newCancelGraph = await countGraph(a7);
  const newCancelFp = await a7.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
  await selectNode(a7, a7C2);
  const newCancelAlpha = await a7.eval(`document.querySelector('#inspector .param-field[data-param="alpha"] .param-complex-re')?.value`);
  await loadInputFile(a7, validCancelFile);
  await sleep(220);
  const openCancelStatus = await statusText(a7);
  const openCancelGraph = await countGraph(a7);
  const openCancelFp = await a7.eval(`document.getElementById("validation-info")?.dataset.fingerprint || ""`);
  const openCancelUndo = await a7.eval(`!document.getElementById("undo-btn")?.disabled`);
  await a7.eval(`window.confirm = window.__probeConfirm;`);
  check("a7: 有未保存修改时新建/打开取消后保留当前画布、撤销栈与状态",
    /已取消新建/.test(newCancelStatus)
    && newCancelGraph.nodes === graphBeforeConfirm.nodes && newCancelGraph.wires === graphBeforeConfirm.wires
    && newCancelFp === fpBeforeConfirm && newCancelAlpha === "0.55"
    && /已取消打开文件/.test(openCancelStatus)
    && openCancelGraph.nodes === graphBeforeConfirm.nodes && openCancelGraph.wires === graphBeforeConfirm.wires
    && openCancelFp === fpBeforeConfirm && openCancelUndo && undoBeforeConfirm,
    { newCancelStatus, newCancelGraph, newCancelFp, newCancelAlpha, openCancelStatus, openCancelGraph,
      openCancelFp, openCancelUndo, fpBeforeConfirm });

  // 超预算校验与运行拒绝
  await typeInto(a7, "#setting-budget", "1");
  await sleep(280);
  const budgetVal = await validateNow(a7, { expectCanRun: false });
  const budgetInfoOk = /预算 1 字节；预估 \d+ \+ 预留 \d+ = \d+ 字节/.test(budgetVal.info);
  await click(a7, "#run-btn");
  await sleep(400);
  const runErrorBudget = await a7.eval(`document.getElementById("run-error")?.textContent || ""`);
  const noJobAfterBudget = await a7.eval(`!document.getElementById("result-identity")`);
  check("a7: 预算 1 字节时校验与运行均拒绝并在界面显示预算明细",
    budgetInfoOk && /预算 1 字节/.test(runErrorBudget) && /预估 \d+/.test(runErrorBudget) && noJobAfterBudget,
    { info: budgetVal.info, diag: budgetVal.diagnostics, runError: runErrorBudget, noJobAfterBudget });
  await typeInto(a7, "#setting-budget", "67108864");
  await sleep(280);
  const afterBudgetVal = await validateNow(a7, { expectCanRun: true });
  check("a7: 预算恢复后校验通过", afterBudgetVal.status.includes("校验通过"), afterBudgetVal.status);

  // 迟到结果：运行中修改设计，旧结果标为历史
  await selectValue(a7, "#setting-mode", "sample");
  await selectValue(a7, "#setting-history", "bounded");
  await selectValue(a7, "#setting-gate", "local");
  await selectValue(a7, "#setting-check", "slot");
  await typeInto(a7, "#setting-warmup", "0");
  await typeInto(a7, "#setting-acquisition", "2000");
  await sleep(300);
  await validateNow(a7, { expectCanRun: true });
  await click(a7, "#run-btn");
  const sawRunning = await a7.waitFor(`document.querySelector(".progress-item[data-status='running']") !== null || (document.getElementById("result-identity")?.textContent || "").includes("采集中")`, 8000);
  const lateIdentityEarly = await a7.eval(`document.getElementById("result-identity")?.textContent || ""`);
  const lateRunId = (lateIdentityEarly.match(/run_id=([0-9a-f]+)/) || [])[1] || "";
  await setComplex(a7, a7C1, "alpha", 0.5, 0);
  await sleep(180);
  const bannerEarly = await a7.eval(`document.querySelector("#historical-banner")?.textContent || ""`);
  const lateTerminal = await waitRunTerminal(a7, 60000);
  const lateIdentity = await a7.eval(`document.getElementById("result-identity")?.textContent || ""`);
  check("a7: 运行中修改设计后旧任务完成并显示历史结果横幅，结果仍保留",
    sawRunning && lateRunId.length > 0 && /历史结果：当前设计已修改/.test(bannerEarly)
    && lateTerminal.status.includes("已完成") && lateTerminal.historical && lateTerminal.rows === 4000
    && lateIdentity.includes(lateRunId),
    { sawRunning, lateRunId, bannerEarly, lateTerminal, lateIdentity });
  // 用当前设计重新运行，结果更新且不再显示历史横幅
  await typeInto(a7, "#setting-acquisition", "8");
  await sleep(280);
  await validateNow(a7, { expectCanRun: true });
  const afterLateRun = await startRunAndWait(a7);
  const newIdentity = await a7.eval(`document.getElementById("result-identity")?.textContent || ""`);
  const newRunId = (newIdentity.match(/run_id=([0-9a-f]+)/) || [])[1] || "";
  check("a7: 按当前设计再次运行替换旧结果并清除历史横幅",
    afterLateRun.status.includes("已完成") && newRunId && newRunId !== lateRunId
    && afterLateRun.historical === false && afterLateRun.rows === 16,
    { oldRunId: lateRunId, newRunId, status: afterLateRun.status, historical: afterLateRun.historical, rows: afterLateRun.rows });
  evidence.a7 = { late: { oldRunId: lateRunId, newRunId, rowsOld: lateTerminal.rows, rowsNew: afterLateRun.rows,
    bannerEarly, historicalTerminal: lateTerminal.historical } };

  // 忙 409、取消、释放（长预热保证运行窗口足够长，采集仅 8 槽）
  await typeInto(a7, "#setting-warmup", "99992");
  await typeInto(a7, "#setting-acquisition", "8");
  await sleep(280);
  await validateNow(a7, { expectCanRun: true });
  await click(a7, "#run-btn");
  const sawBusyRunning = await a7.waitFor(`(document.querySelector(".progress-item[data-status='running']") !== null || (document.getElementById("result-identity")?.textContent || "").includes("采集中")) && !document.getElementById("cancel-btn")?.disabled`, 8000);
  const busyIdentity = await a7.eval(`document.getElementById("result-identity")?.textContent || ""`);
  const busyRunId = (busyIdentity.match(/run_id=([0-9a-f]+)/) || [])[1] || "";
  await click(a7, "#run-btn");
  const sawBusyError = await a7.waitFor(`/已有运行任务占用计算资源|run_busy/.test(document.getElementById("run-error")?.textContent || "")`, 8000);
  await sleep(80);
  const busyError = await a7.eval(`document.getElementById("run-error")?.textContent || ""`);
  const busyIdentityAfter = await a7.eval(`document.getElementById("result-identity")?.textContent || ""`);
  check("a7: 运行中再次提交返回忙碌错误，原任务继续占用",
    sawBusyRunning && sawBusyError && /已有运行任务占用计算资源|run_busy/.test(busyError)
    && busyIdentityAfter.includes(busyRunId) && !busyIdentityAfter.includes("已完成"),
    { sawBusyRunning, sawBusyError, busyRunId, busyError, busyIdentityAfter });
  await click(a7, "#cancel-btn");
  const cancelTerminal = await waitRunTerminal(a7, 20000);
  const cancelUi = await a7.eval(`({ cancelDisabled: document.getElementById("cancel-btn")?.disabled,
    releaseDisabled: document.getElementById("release-btn")?.disabled })`);
  check("a7: 取消运行后到达已取消终态，取消按钮禁用且释放按钮可用",
    /取消/.test(cancelTerminal.status) && cancelTerminal.status.includes("取消")
    && cancelUi.cancelDisabled === true && cancelUi.releaseDisabled === false,
    { status: cancelTerminal.status, cancelUi });
  await click(a7, "#release-btn");
  const released = await a7.waitFor(`(document.getElementById("result-identity")?.textContent || "").includes("已释放")`, 5000);
  await sleep(250);
  const releaseUi = await a7.eval(`({ identity: document.getElementById("result-identity")?.textContent || "",
    resultsText: document.getElementById("results-body")?.textContent || "" })`);
  const serverAfterRelease = await serverSideGet(`/network/runs/${busyRunId}`);
  const releaseCode = serverAfterRelease.body?.detail?.code || serverAfterRelease.body?.code || "";
  check("a7: 释放后界面标为已释放、结果清空且服务端返回 404 run_released",
    released && /已释放/.test(releaseUi.identity) && /等待结果数据/.test(releaseUi.resultsText)
    && serverAfterRelease.status === 404 && ["run_released", "run_not_found"].includes(releaseCode),
    { released, releaseUi, serverStatus: serverAfterRelease.status, releaseCode });
  evidence.a7.busy = { busyRunId, busyError, cancelStatus: cancelTerminal.status, cancelUi,
    released, releaseServer: { status: serverAfterRelease.status, code: releaseCode } };
  // 取消/释放后仍可再次运行短任务
  await typeInto(a7, "#setting-warmup", "0");
  await typeInto(a7, "#setting-acquisition", "8");
  await sleep(280);
  await validateNow(a7, { expectCanRun: true });
  const afterReleaseRun = await startRunAndWait(a7);
  check("a7: 取消并释放后可再次运行 8 槽短任务", afterReleaseRun.status.includes("已完成") && afterReleaseRun.rows === 16,
    { status: afterReleaseRun.status, rows: afterReleaseRun.rows });

  // 窄窗口与常用桌面尺寸
  await setMetrics(a7, 1280, 900);
  await click(a7, "#fit-btn");
  await sleep(150);
  const deskLayout = await a7.eval(`({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })`);
  check("a7: 1280×900 桌面窗口无横向溢出", deskLayout.scrollWidth <= deskLayout.innerWidth + 1, deskLayout);
  await setMetrics(a7, 760, 900);
  await click(a7, "#fit-btn");
  await sleep(200);
  const narrowLayout = await a7.eval(`({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth })`);
  check("a7: 760×900 窄窗口无横向溢出", narrowLayout.scrollWidth <= narrowLayout.innerWidth + 1, narrowLayout);
  await selectNode(a7, a7Bs);
  const narrowNameInfo = await a7.eval(`(() => ({
    rename: document.getElementById("rename-input")?.value || "",
    title: document.querySelector('.network-node[data-id="${a7Bs}"] title')?.textContent || "",
    selected: document.querySelector('.network-node[data-id="${a7Bs}"]')?.classList.contains("is-selected"),
  }))()`);
  // 长名节点参数输入可达
  await typeInto(a7, `.param-field[data-param="theta"] .param-value`, "-0.7853981633974483");
  const narrowTheta = await a7.eval(`document.querySelector('#inspector .param-field[data-param="theta"] .param-value')?.value`);
  // 端口点击可达并可用 Esc 取消
  await clickPort(a7, a7Bs, "out1");
  const pendingVisibleNarrow = await a7.eval(`document.getElementById("cancel-pending-btn")?.hidden === false`);
  const pendingStatus = await statusText(a7);
  await keyPress(a7, "Escape");
  await sleep(100);
  const pendingHiddenNarrow = await a7.eval(`document.getElementById("cancel-pending-btn")?.hidden === true`);
  check("a7: 窄窗口下长名节点、参数输入与端口接线可达",
    narrowNameInfo.selected && narrowNameInfo.rename === longName && narrowNameInfo.title.includes(longName)
    && narrowTheta === "-0.7853981633974483" && pendingVisibleNarrow && /已选择/.test(pendingStatus)
    && pendingHiddenNarrow,
    { narrowNameInfo, narrowTheta, pendingVisibleNarrow, pendingStatus, pendingHiddenNarrow });
  // 结果区域可达
  await a7.eval(`document.querySelector("#results-body")?.scrollIntoView({ block: "center" })`);
  await sleep(120);
  const narrowResults = await a7.eval(`(() => {
    const body = document.getElementById("results-body");
    const table = document.getElementById("records-table");
    const b = body?.getBoundingClientRect();
    return {
      rows: document.querySelectorAll("#records-table tbody tr").length,
      tableVisible: !!table && b.width > 0 && b.height > 0 && b.bottom > 0 && b.top < innerHeight,
      tableWrapOverflow: getComputedStyle(document.querySelector(".table-wrap") || body).overflowX,
      scrollWidth: document.documentElement.scrollWidth, innerWidth,
    };
  })()`);
  check("a7: 窄窗口下结果表可达且页面不横向溢出",
    narrowResults.rows === 16 && narrowResults.tableVisible
    && narrowResults.tableWrapOverflow === "auto"
    && narrowResults.scrollWidth <= narrowResults.innerWidth + 1,
    narrowResults);
  evidence.a7.narrow = { desktop: deskLayout, narrow: narrowLayout, name: narrowNameInfo,
    theta: narrowTheta, pendingVisibleNarrow, pendingHiddenNarrow, results: narrowResults };
  evidence.a7.screenshot = await screenshot(a7, "cvsim-p3-a7-narrow.png");
  await setMetrics(a7, 1280, 900);
  await sleep(150);
  const goodMissingVersionFile = path.join(a7BadDir, "good_missing_version.json");
  fs.writeFileSync(goodMissingVersionFile, JSON.stringify({
    ...baseLoad,
    design_id: "missing_version_ok",
    library_version: undefined,
  }), "utf8");
  await a7.eval(`window.confirm = () => true;`);
  await loadInputFile(a7, goodMissingVersionFile);
  await sleep(250);
  const missingVersionStatus = await statusText(a7);
  const missingVersionGraph = await countGraph(a7);
  const savedMissingVersion = await saveDownload(a7, downloads);
  const parsedMissingVersion = JSON.parse(savedMissingVersion.text);
  check("a7: library_version 缺省载入按 1 处理且保存往返一致",
    /已打开 good_missing_version\.json/.test(missingVersionStatus)
    && missingVersionGraph.nodes === 1 && missingVersionGraph.wires === 0
    && parsedMissingVersion.library_version === "1",
    { missingVersionStatus, missingVersionGraph, savedVersion: parsedMissingVersion.library_version });
  const a7Errors = { errors: a7.errors, console: a7.consoleErrors, external: a7.externalRequests };
  evidence.a7.errors = a7Errors;
  check("a7: 控制台无错误、无外部请求",
    a7Errors.errors.length === 0 && a7Errors.console.length === 0 && a7Errors.external.length === 0,
    a7Errors);

  /* ================================================================ */
  /* 5. 旧五线谱 index.html V01b 真实浏览器回归                         */
  /* ================================================================ */
  console.log("\n=== 旧五线谱 index.html V01b ===");
  const old1 = await Session.open("index.html", "old-v01b");
  sessions.push(old1);
  await setupDownloads(old1, downloads);
  await oldBoot(old1);
  const oldJson0 = await oldReadJson(old1);
  check("old: 默认场景两模两个位移器", oldJson0.schema === "circuit_v1" && oldJson0.nmode === 2
    && oldJson0.ops.length === 2 && oldJson0.ops.every((o) => o.op === "displace"),
    oldJson0.ops.map((o) => [o.id, o.op, o.params]));

  // 导入 alpha=[0,1]，核对纯虚位移物理结果与显示
  await oldOpenGate(old1, "d0");
  await oldSetField(old1, "d0", "alpha", ".param__complex-re", "0");
  await oldSetField(old1, "d0", "alpha", ".param__complex-im", "1", { reopen: false });
  let oldJ = await oldReadJson(old1);
  let oldRbar = await oldReadRbar(old1);
  const alpha01 = oldJ.ops.find((o) => o.id === "d0")?.params?.alpha;
  const alpha01TypeOk = Array.isArray(alpha01) && alpha01.length === 2
    && typeof alpha01[0] === "number" && typeof alpha01[1] === "number";
  check("old: 导入 alpha=[0,1] 保留数值类型，rbar 显示 〈x〉=0、〈p〉=√2",
    alpha01TypeOk && alpha01[0] === 0 && alpha01[1] === 1
    && Math.abs(oldRbar["mode 0·x"]) < 1e-3 && Math.abs(oldRbar["mode 0·p"] - Math.SQRT2) < 1e-3,
    { alpha01, rbar: oldRbar });
  // 编辑虚部到 -0.4，实部到 0.3；空虚部就地报错且不改状态
  const emptyRes = await oldSetField(old1, "d0", "alpha", ".param__complex-im", "", { reopen: false, waitRun: false });
  const jsonAfterEmpty = await oldReadJson(old1);
  check("old: 空复数分量就地报错且不改写已有 alpha",
    emptyRes.error.length > 0
    && JSON.stringify(jsonAfterEmpty.ops.find((o) => o.id === "d0")?.params?.alpha) === "[0,1]",
    { error: emptyRes.error, alpha: jsonAfterEmpty.ops.find((o) => o.id === "d0")?.params?.alpha });
  await oldSetField(old1, "d0", "alpha", ".param__complex-im", "-0.4", { reopen: false });
  await oldSetField(old1, "d0", "alpha", ".param__complex-re", "0.3", { reopen: false });
  oldJ = await oldReadJson(old1);
  oldRbar = await oldReadRbar(old1);
  const alphaEdit = oldJ.ops.find((o) => o.id === "d0")?.params?.alpha;
  check("old: 编辑实虚部后保留 [0.3,-0.4]，rbar 与 √2·alpha 一致",
    alphaEdit?.[0] === 0.3 && alphaEdit?.[1] === -0.4
    && Math.abs(oldRbar["mode 0·x"] - Math.SQRT2 * 0.3) < 1e-3
    && Math.abs(oldRbar["mode 0·p"] - Math.SQRT2 * -0.4) < 1e-3,
    { alphaEdit, rbar: oldRbar });
  evidence.old = { alphaImport: { alpha01, rbar01: oldRbar, alphaEdit } };

  // 分束器 theta=-π/4 全精度，输入两个不等幅相干态，验证和/差端与交换符号
  await oldPaletteClick(old1, "beamsplitter");
  await oldWaitRun(old1);
  await oldOpenGate(old1, "d0");
  await oldSetField(old1, "d0", "alpha", ".param__complex-re", "1.3");
  await oldSetField(old1, "d0", "alpha", ".param__complex-im", "0");
  await oldOpenGate(old1, "d1");
  await oldSetField(old1, "d1", "alpha", ".param__complex-re", "0.4");
  await oldSetField(old1, "d1", "alpha", ".param__complex-im", "0");
  await oldOpenGate(old1, "n0");
  await oldSetField(old1, "n0", "theta", 'input[type="number"]', "-0.7853981633974483");
  await oldSetField(old1, "n0", "phi", 'input[type="number"]', "0");
  oldJ = await oldReadJson(old1);
  oldRbar = await oldReadRbar(old1);
  const bsOp = oldJ.ops.find((o) => o.op === "beamsplitter");
  const thetaCard = await old1.eval(`(() => {
    const wrap = [...document.querySelectorAll(".gate-card .param")]
      .find((w) => w.querySelector(".param__name")?.textContent === "theta");
    return { number: wrap?.querySelector('input[type="number"]')?.value || "",
      range: wrap?.querySelector('input[type="range"]')?.value || "" };
  })()`);
  const bsMaxDiff = Math.max(
    Math.abs(oldRbar["mode 0·x"] - 0.9),
    Math.abs(oldRbar["mode 1·x"] - 1.7),
    Math.abs(oldRbar["mode 0·p"]),
    Math.abs(oldRbar["mode 1·p"]),
  );
  check("old: 分束器 -π/4 全精度保留，差端 0.9、和端 1.7",
    bsOp?.params?.theta === -0.7853981633974483 && bsOp?.params?.phi === 0
    && thetaCard.number === "-0.7853981633974483" && bsMaxDiff < 1e-3,
    { theta: bsOp?.params?.theta, thetaCard, rbar: oldRbar, maxDiff: bsMaxDiff });
  await oldOpenGate(old1, "d0");
  await oldSetField(old1, "d0", "alpha", ".param__complex-re", "0.4");
  await oldOpenGate(old1, "d1");
  await oldSetField(old1, "d1", "alpha", ".param__complex-re", "1.3");
  oldRbar = await oldReadRbar(old1);
  const swapMaxDiff = Math.max(
    Math.abs(oldRbar["mode 0·x"] - -0.9),
    Math.abs(oldRbar["mode 1·x"] - 1.7),
    Math.abs(oldRbar["mode 0·p"]),
    Math.abs(oldRbar["mode 1·p"]),
  );
  check("old: 交换不等幅输入后差端变号 -0.9、和端保持 1.7",
    swapMaxDiff < 1e-3, { rbar: oldRbar, maxDiff: swapMaxDiff });
  evidence.old.beamsplitter = { theta: bsOp?.params?.theta, thetaCard, sumDiffBefore: bsMaxDiff,
    rbar: oldRbar, swapMaxDiff };

  // 保存、关闭、重开并再次运行
  const savedOld = await saveDownload(old1, downloads);
  const savedOldJson = JSON.parse(savedOld.text);
  const savedOpsOk = savedOldJson.schema === "circuit_v1"
    && savedOldJson.ops.map((o) => o.op).join(",") === "displace,displace,beamsplitter"
    && savedOldJson.ops[0].params.alpha[0] === 0.4 && savedOldJson.ops[1].params.alpha[0] === 1.3
    && savedOldJson.ops[2].params.theta === -0.7853981633974483;
  check("old: 保存 circuit_v1.json 保留类型、实虚部、角度与操作顺序",
    savedOpsOk, savedOldJson.ops);
  await old1.close();
  sessions.splice(sessions.indexOf(old1), 1);
  const old2 = await Session.open("index.html", "old-reopen");
  sessions.push(old2);
  await setupDownloads(old2, downloads);
  await oldBoot(old2);
  await oldLoadFile(old2, savedOld.path);
  const old2Json = await oldReadJson(old2);
  const old2Rbar = await oldReadRbar(old2);
  check("old: 关闭重开保存文件后参数、顺序与物理结果一致",
    old2Json.ops.map((o) => o.op).join(",") === "displace,displace,beamsplitter"
    && old2Json.ops[0].params.alpha[0] === 0.4 && old2Json.ops[1].params.alpha[0] === 1.3
    && old2Json.ops[2].params.theta === -0.7853981633974483
    && swapMaxDiff < 1e-3
    && Math.abs(old2Rbar["mode 0·x"] - -0.9) < 1e-3 && Math.abs(old2Rbar["mode 1·x"] - 1.7) < 1e-3,
    { ops: old2Json.ops, rbar: old2Rbar });
  evidence.old.saveReopen = { file: path.basename(savedOld.path), ops: savedOldJson.ops, rbar: old2Rbar };

  // 重置示例，添加压缩器并切换方向，检查协方差对角与保存重开
  await click(old2, "#reset-btn");
  await oldWaitRun(old2);
  await oldPaletteClick(old2, "squeeze");
  await oldWaitRun(old2);
  await oldOpenGate(old2, "n0");
  await oldSetField(old2, "n0", "r", 'input[type="number"]', "0.4");
  await oldSetField(old2, "n0", "phi", 'input[type="number"]', "0");
  let oldV = await oldReadV(old2);
  let sqJ = await oldReadJson(old2);
  const sqPos = { r: sqJ.ops.find((o) => o.op === "squeeze")?.params?.r,
    vxx: oldV["mode 0·x"]?.["mode 0·x"], vpp: oldV["mode 0·p"]?.["mode 0·p"] };
  await oldOpenGate(old2, "n0");
  await oldSetField(old2, "n0", "r", 'input[type="number"]', "-0.4");
  oldV = await oldReadV(old2);
  sqJ = await oldReadJson(old2);
  const sqNeg = { r: sqJ.ops.find((o) => o.op === "squeeze")?.params?.r,
    vxx: oldV["mode 0·x"]?.["mode 0·x"], vpp: oldV["mode 0·p"]?.["mode 0·p"] };
  const vxxPosExp = 0.5 * Math.exp(-0.8);
  const vppPosExp = 0.5 * Math.exp(0.8);
  check("old: 压缩方向 r=+0.4 压 x、r=-0.4 压 p，协方差对角随方向互换",
    sqPos.r === 0.4 && sqNeg.r === -0.4
    && Math.abs(sqPos.vxx - vxxPosExp) < 1e-3 && Math.abs(sqPos.vpp - vppPosExp) < 1e-3
    && Math.abs(sqNeg.vxx - vppPosExp) < 1e-3 && Math.abs(sqNeg.vpp - vxxPosExp) < 1e-3,
    { sqPos, sqNeg });
  const savedSq = await saveDownload(old2, downloads);
  await old2.close();
  sessions.splice(sessions.indexOf(old2), 1);
  const old3 = await Session.open("index.html", "old-squeeze-reopen");
  sessions.push(old3);
  await setupDownloads(old3, downloads);
  await oldBoot(old3);
  await oldLoadFile(old3, savedSq.path);
  const old3J = await oldReadJson(old3);
  const old3V = await oldReadV(old3);
  await oldOpenGate(old3, "n0");
  const sqCardR = await old3.eval(`(() => {
    const wrap = [...document.querySelectorAll(".gate-card .param")]
      .find((w) => w.querySelector(".param__name")?.textContent === "r");
    return wrap?.querySelector('input[type="number"]')?.value || "";
  })()`);
  check("old: 压缩方向保存重开无损，协方差保持",
    old3J.ops.find((o) => o.op === "squeeze")?.params?.r === -0.4 && sqCardR === "-0.4"
    && Math.abs(old3V["mode 0·x"]?.["mode 0·x"] - vppPosExp) < 1e-3
    && Math.abs(old3V["mode 0·p"]?.["mode 0·p"] - vxxPosExp) < 1e-3,
    { r: old3J.ops.find((o) => o.op === "squeeze")?.params?.r, sqCardR, V: old3V });
  evidence.old.squeeze = { sqPos, sqNeg, reopenedR: old3J.ops.find((o) => o.op === "squeeze")?.params?.r,
    sqCardR, vxx: old3V["mode 0·x"]?.["mode 0·x"], vpp: old3V["mode 0·p"]?.["mode 0·p"] };

  // 多个测量顺序与合法引用增益
  const oldRefFile = path.join(tmpRoot, "old_ref.json");
  const oldRefPayload = {
    schema: "circuit_v1", nmode: 2, seed: 0,
    ops: [
      { id: "d0", op: "displace", modes: [1], params: { alpha: [0, 1] } },
      { id: "h0", op: "measure_homodyne", modes: [0], params: { phi: 0, name: "first" } },
      { id: "h1", op: "measure_homodyne", modes: [1], params: { phi: { $ref: "first", gain: 2 }, name: "second" } },
    ],
    view: { wigner_mode: 0, lim: 4, n: 32 },
    ui: { staff: { d0: 0, h0: 1, h1: 2 } },
  };
  fs.writeFileSync(oldRefFile, JSON.stringify(oldRefPayload, null, 2), "utf8");
  await oldLoadFile(old3, oldRefFile);
  let refJ = await oldReadJson(old3);
  await oldOpenGate(old3, "h1");
  const refCard = await old3.eval(`(() => ({
    ref: document.querySelector(".gate-card .param__ref")?.value || "",
    gain: document.querySelector(".gate-card .param__gain")?.value || "",
  }))()`);
  const refOrderOk = refJ.ops.map((o) => o.id).join(",") === "d0,h0,h1"
    && refJ.ops.map((o) => o.op).join(",") === "displace,measure_homodyne,measure_homodyne"
    && refJ.ops[1].params.name === "first" && refJ.ops[2].params.name === "second"
    && JSON.stringify(refJ.ops[2].params.phi) === JSON.stringify({ $ref: "first", gain: 2 })
    && JSON.stringify(refJ.ops[0].params.alpha) === "[0,1]";
  check("old: 载入多测量顺序与自适应引用后保留操作次序、名称和 $ref/gain",
    refOrderOk && refCard.ref === "first" && refCard.gain === "2",
    { ops: refJ.ops, refCard });
  const gainRes = await oldSetField(old3, "h1", "phi", ".param__gain", "0.75", { reopen: false });
  refJ = await oldReadJson(old3);
  const badGainRes = await oldSetField(old3, "h1", "phi", ".param__gain", "1e999", { reopen: false, waitRun: false });
  const jAfterBadGain = await oldReadJson(old3);
  const emptyRefRes = await oldSetField(old3, "h1", "phi", ".param__ref", "", { reopen: false, waitRun: false });
  const jAfterEmptyRef = await oldReadJson(old3);
  check("old: 合法增益 0.75 写入且往返无损，非法增益与空引用就地报错不回写",
    gainRes.error === "" && JSON.stringify(refJ.ops[2].params.phi) === JSON.stringify({ $ref: "first", gain: 0.75 })
    && badGainRes.error.length > 0
    && JSON.stringify(jAfterBadGain.ops[2].params.phi) === JSON.stringify({ $ref: "first", gain: 0.75 })
    && emptyRefRes.error.includes("引用名称不能为空")
    && JSON.stringify(jAfterEmptyRef.ops[2].params.phi) === JSON.stringify({ $ref: "first", gain: 0.75 }),
    { gainError: gainRes.error, badGainError: badGainRes.error, emptyRefError: emptyRefRes.error,
      phi: jAfterEmptyRef.ops[2].params.phi });
  const savedRef = await saveDownload(old3, downloads);
  const savedRefJson = JSON.parse(savedRef.text);
  check("old: 保存多测量与引用文件保留顺序和 phi {$ref,gain}",
    savedRefJson.ops.map((o) => o.id).join(",") === "d0,h0,h1"
    && JSON.stringify(savedRefJson.ops[2].params.phi) === JSON.stringify({ $ref: "first", gain: 0.75 }),
    savedRefJson.ops);
  // 新旧文件互投：旧页拒绝 optical_network_v1，新页拒绝 circuit_v1
  await loadInputFile(old3, savedTwo.path);
  await sleep(300);
  const oldRejectNewStatus = await old3.eval(`document.getElementById("status")?.textContent || ""`);
  const oldRejectNewJson = await oldReadJson(old3);
  check("old: 旧页载入新工作台文件提示 schema 入口错误且不破坏当前电路",
    /载入失败/.test(oldRejectNewStatus) && /schema/.test(oldRejectNewStatus)
    && oldRejectNewJson.ops.map((o) => o.id).join(",") === "d0,h0,h1",
    { status: oldRejectNewStatus, ops: oldRejectNewJson.ops.map((o) => o.id) });
  evidence.old.measureRef = { order: savedRefJson.ops.map((o) => [o.id, o.op, o.params.name]),
    phi: savedRefJson.ops[2].params.phi, refCard, errors: { badGain: badGainRes.error, emptyRef: emptyRefRes.error } };
  const old3Errors = { errors: old3.errors, console: old3.consoleErrors, external: old3.externalRequests,
    log: old3.logErrors };
  check("old: 旧页控制台无错误、无外部请求",
    old3Errors.errors.length === 0 && old3Errors.console.length === 0 && old3Errors.external.length === 0,
    old3Errors);

  // 旧页三种表示后端切换冒烟（V01a）
  await click(old3, "#reset-btn");
  await sleep(300);
  const reprs = [];
  for (const backend of ["fock", "bosonic", "gaussian"]) {
    await selectValue(old3, "#backend-select", backend);
    await sleep(500);
    const ok = await old3.waitFor(`(document.getElementById("status")?.textContent || "").includes("ok ·")`, 15000);
    await sleep(150);
    const st = await old3.eval(`document.getElementById("status")?.textContent || ""`);
    const jdoc = await oldReadJson(old3);
    reprs.push({ backend, ok, status: st, backendInJson: jdoc.backend || "gaussian", ops: jdoc.ops.length });
  }
  check("old: 三种表示后端 gaussian/fock/bosonic 切换运行均成功",
    reprs.every((r) => r.ok && /ok ·/.test(r.status)),
    reprs);
  evidence.old.representations = reprs;

  // 新页载入旧 circuit_v1 文件：提示走旧工作台且画布保持空白
  const cross = await Session.open("network.html", "new-cross-old-file");
  sessions.push(cross);
  await bootNetwork(cross);
  await loadInputFile(cross, savedOld.path);
  await sleep(250);
  const crossStatus = await statusText(cross);
  const crossGraph = await countGraph(cross);
  const crossErrors = { errors: cross.errors, console: cross.consoleErrors, external: cross.externalRequests };
  check("new: 新工作台载入旧五线谱文件提示入口并保持空白画布",
    /这是旧五线谱 circuit_v1 文件/.test(crossStatus) && crossGraph.nodes === 0 && crossGraph.wires === 0
    && crossErrors.errors.length === 0 && crossErrors.console.length === 0,
    { status: crossStatus, crossGraph, crossErrors });

  evidence.selectFallbacks = selectFallbacks;
  check("原生 select 键盘选择无回退", selectFallbacks === 0, { selectFallbacks });
  evidence.checks = checks;
} catch (err) {
  check("probe did not crash", false, String(err && err.stack ? err.stack : err));
  evidence.fatal = String(err && err.stack ? err.stack : err);
} finally {
  for (const s of sessions) { try { await s.close(); } catch { /* ignore */ } }
  try { edge.kill(); } catch { /* ignore */ }
  try { server.kill(); } catch { /* ignore */ }
  try {
    evidence.checks = checks.map((c) => ({ ...c }));
    evidence.browser = browserVersion;
    fs.writeFileSync(REPORT_PATH, JSON.stringify(evidence, null, 2));
  } catch { /* ignore */ }
  try { fs.rmSync(tmpRoot, { recursive: true, force: true }); } catch { /* ignore */ }
  for (const tag of [profileTag]) {
    try { fs.rmSync(path.join(process.env.TEMP || "/tmp", tag), { recursive: true, force: true }); } catch { /* ignore */ }
  }
  console.log(`\n${failures.length ? "FAILED" : "PASSED"}: ${checks.length - failures.length}/${checks.length} checks`);
  if (failures.length) console.log("failures:", failures.join(" | "));
  process.exit(failures.length ? 1 : 0);
}
