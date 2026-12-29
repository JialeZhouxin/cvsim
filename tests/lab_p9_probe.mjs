/* P9 Task E / S4 isolated browser probe: drives the REAL workbench DOM end-to-end.
 * Loads a P9 project via #eng-load-input, edits P9 controls in DOM, saves via
 * #eng-save-btn, reopens the saved file, validates, creates an experiment via
 * #eng-create-btn, steps slot 0 via #eng-step-btn, pauses/resumes/runs via UI,
 * forks a branch via #branch-fork-btn, verifies rendered #eng-subslot-timing &
 * #eng-posterior text (NO synthetic objects), and downloads JSON export via
 * #eng-export-json-btn to compare its actual file contents against the API.
 * Report: docs/architecture/cvsim-p9-probe.json (or $PROBE_REPORT_DIR). */
import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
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
const CDP_PORT = process.env.PROBE_CDP_PORT ? Number(process.env.PROBE_CDP_PORT) : await freePort();
const ROOT = process.cwd();
const BASE = `http://127.0.0.1:${PORT}`;
const REPORT_DIR = process.env.PROBE_REPORT_DIR
  ? path.resolve(process.env.PROBE_REPORT_DIR)
  : path.join(ROOT, "docs/architecture");
fs.mkdirSync(REPORT_DIR, { recursive: true });
const REPORT_PATH = path.join(REPORT_DIR, "cvsim-p9-probe.json");

const checks = [];
const failures = [];
function check(name, ok, detail = "") {
  const text = typeof detail === "string" ? detail : JSON.stringify(detail);
  checks.push({ name, ok: Boolean(ok), detail: text });
  console.log(`${ok ? "PASS" : "FAIL"}  ${name}${text ? " — " + text : ""}`);
  if (!ok) failures.push(name);
}

async function waitHttp(url, timeoutMs = 45000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    try {
      const r = await fetch(url);
      if (r.ok) return r;
    } catch { /* retrying */ }
    await sleep(200);
  }
  throw new Error(`timeout waiting for ${url}`);
}

async function waitNewDownload(dir, before, predicate, timeoutMs = 15000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    for (const f of fs.readdirSync(dir)) {
      if (before.has(f) || f.endsWith(".crdownload") || f.endsWith(".tmp")) continue;
      if (predicate(f)) {
        const full = path.join(dir, f);
        try {
          const st = fs.statSync(full);
          if (st.size > 0) return full;
        } catch { /* still writing */ }
      }
    }
    await sleep(150);
  }
  return null;
}

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "cvsim-p9-probe-"));
const dlDir = path.join(tmpDir, "downloads");
fs.mkdirSync(dlDir, { recursive: true });
const dbPath = path.join(tmpDir, "experiments.db");

const p9Doc = {
  schema: "engineering_project_v2",
  project: {
    schema: "optical_network_v1",
    design_id: "p9-probe-subslot",
    revision: 0,
    library_version: "1",
    network: {
      clock_period_s: 40e-9,
      bases: [{ name: "discrete_orthogonal", kind: "discrete", orthogonal: true, windows: [[0, 1]], period_s: null }],
      instances: [
        { id: "sig_src", kind: "coherent", version: 1, basis: "discrete_orthogonal", params: { alpha: [1.5, 0.0] } },
        { id: "hd1", kind: "homodyne", version: 1, basis: "discrete_orthogonal", params: { phi: 0.0 } },
        { id: "probe_src", kind: "coherent", version: 1, basis: "discrete_orthogonal", params: { alpha: [1.2, 0.8] } },
        { id: "pm1", kind: "phase", version: 1, basis: "discrete_orthogonal", params: { theta: 0.0 } },
        { id: "hd2", kind: "homodyne", version: 1, basis: "discrete_orthogonal", params: { phi: 0.0 } },
      ],
      connections: [
        { id: "w0", source: ["sig_src", "out"], target: ["hd1", "in"] },
        { id: "w1", source: ["probe_src", "out"], target: ["pm1", "in"] },
        { id: "w2", source: ["pm1", "out"], target: ["hd2", "in"] },
      ],
      external_ports: [],
    },
    layout: { title: "P9 probe", nodes: {}, view: { x: 0, y: 0, zoom: 1 }, wires: {} },
    observations: { targets: [], start_slot: null, xingqi: null },
    run_defaults: { mode: "sample", warmup_slots: 0, acquisition_slots: 3, history: "bounded", budget_bytes: 67108864, seed: 5, repeat: 0, gate_impl: "local", check_policy: "slot", quadratures: ["x"] },
  },
  engineering: {
    version: "engineering_v2",
    time_base: { slot_period_s: 40e-9, sample_rate_hz: 1e9, source: "synthetic", version: "clock_v1" },
    delays: {},
    lo: { power_w: 1e-3, wavelength_m: 1.55e-6, phase: 0.0, matched: true, source: "synthetic", reference_plane: "optical_input" },
    receivers: {
      hd2: {
        beam_splitter: { T: 0.5, phi: 0.0, port_order: "signal_to_diff" },
        pd_minus: { responsivity_a_per_w: 1.0, polarity: 1, reference_plane: "pd_output" },
        pd_plus: { responsivity_a_per_w: 1.0, polarity: 1, reference_plane: "pd_output" },
        electronic: { bandwidth_hz: 5e9 },
        reference_plane: "optical_input",
        calibration_version: "cal-v1",
        source: "synthetic",
        unit: "normalized_quadrature",
      },
    },
    windows: [
      { name: "early", start_s: 0.0, stop_s: 8e-9, integration: "rectangular" },
      { name: "late", start_s: 20e-9, stop_s: 40e-9, integration: "rectangular" },
    ],
    delivery: { latency_s: 2e-9, source: "synthetic" },
    storage: { retain_waveforms: true, history: "windowed" },
    subslot: { enabled: true, max_segments: 16 },
    joint_noise: [
      {
        source_id: "shared_lo",
        variance: 0.4,
        rho_ref: 0.5,
        ref_dt_s: 1e-9,
        unit: "normalized_quadrature",
        noise_class: "readout_noise",
        couplings: { hd1: 1.0, hd2: -0.5 },
      },
    ],
  },
  signal_graph: {
    version: "signal_graph_v1",
    clock_period_s: 40e-9,
    devices: [
      { id: "lo1", kind: "lo_source", params: { power_w: 1e-3, phase: 0.0, wavelength_m: 1.55e-6 } },
      { id: "mix1", kind: "mixer_beamsplitter", physical_ref: "hd1", params: { T: 0.5, phi: 0.0, port_order: "signal_to_diff" }, source: "synthetic", calibration_version: "cal-v1", reference_plane: "optical_input" },
      { id: "pd1_m", kind: "photodiode", params: { responsivity_a_per_w: 1.0, polarity: 1, reference_plane: "pd_output", bandwidth_hz: 5e9 } },
      { id: "pd1_p", kind: "photodiode", params: { responsivity_a_per_w: 1.0, polarity: 1, reference_plane: "pd_output", bandwidth_hz: 5e9 } },
      { id: "diff1", kind: "differential_amplifier", params: { gain: 1.0 } },
      { id: "integ1", kind: "integrator", params: { windows: [{ name: "early", start_s: 0.0, stop_s: 8e-9, integration: "rectangular" }] } },
      { id: "ctrl1", kind: "linear_controller", params: { gain: 0.5, offset: 0.0, computation_delay_s: 3e-9 } },
      { id: "drv1", kind: "phase_driver", params: { delay_s: 5e-9, hold: "event_hold" } },
    ],
    connections: [
      { id: "c_lo1", source: ["lo1", "out"], target: ["mix1", "lo"] },
      { id: "c_m1_m", source: ["mix1", "diff"], target: ["pd1_m", "in"] },
      { id: "c_m1_p", source: ["mix1", "sum"], target: ["pd1_p", "in"] },
      { id: "c_pd1_m", source: ["pd1_m", "out"], target: ["diff1", "minus"] },
      { id: "c_pd1_p", source: ["pd1_p", "out"], target: ["diff1", "plus"] },
      { id: "c_diff1_i", source: ["diff1", "out"], target: ["integ1", "in"] },
      { id: "c_i1_c1", source: ["integ1", "out"], target: ["ctrl1", "in"] },
      { id: "c_c1_d1", source: ["ctrl1", "out"], target: ["drv1", "in"] },
    ],
    bindings: [
      { id: "b_sig1", device: "mix1", port: "signal", physical_instance: "hd1", physical_port: "in" },
      { id: "b_pm1", device: "drv1", port: "out", physical_instance: "pm1", physical_port: "theta" },
    ],
  },
};
const inputFile = path.join(tmpDir, "p9-initial.json");
fs.writeFileSync(inputFile, JSON.stringify(p9Doc, null, 2), "utf-8");

const env = {
  ...process.env,
  CVSIM_EXPERIMENTS_DB: dbPath,
  CVSIM_EXPERIMENT_DB: dbPath,
};
const server = spawn(
  uvicornPath(),
  ["cvsim.lab.server:app", "--host", "127.0.0.1", "--port", String(PORT), "--log-level", "warning"],
  { cwd: ROOT, env, stdio: "inherit" },
);

let browser = null;
try {
  await waitHttp(`${BASE}/health`);
  check("server_started", true, BASE);

  browser = spawnBrowser(spawn, CDP_PORT, { profileTag: "cvsim-p9-probe", size: "1440,900", url: `${BASE}/network.html` });
  await waitHttp(`http://127.0.0.1:${CDP_PORT}/json/version`, 35000);
  const targets = await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`).then((r) => r.json());
  const target = targets.find((t) => t.type === "page") || targets[0];
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let seq = 0;
  const pending = new Map();
  const pageErrors = [];
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const { res, rej } = pending.get(m.id);
      pending.delete(m.id);
      if (m.error) rej(new Error(m.error.message));
      else res(m.result);
    } else if (m.method === "Runtime.exceptionThrown") {
      const ed = m.params?.exceptionDetails;
      pageErrors.push(ed?.exception?.description || ed?.text || "exception");
    }
  };
  const send = (method, params = {}) => new Promise((res, rej) => {
    const id = ++seq;
    pending.set(id, { res, rej });
    ws.send(JSON.stringify({ id, method, params }));
  });
  await send("Runtime.enable");
  await send("Page.enable");
  await send("DOM.enable");
  try {
    await send("Page.setDownloadBehavior", { behavior: "allow", downloadPath: dlDir });
  } catch {
    try { await send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: dlDir, eventsEnabled: true }); } catch { /* ignore */ }
  }
  await send("Page.navigate", { url: `${BASE}/network.html` });

  const evalVal = async (expr) => {
    const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true });
    if (r?.exceptionDetails) throw new Error(r.exceptionDetails.text || "eval error");
    return r?.result?.value;
  };
  const waitFor = async (expr, timeoutMs = 20000) => {
    const t0 = Date.now();
    while (Date.now() - t0 < timeoutMs) {
      try {
        if (await evalVal(expr)) return true;
      } catch { /* retrying */ }
      await sleep(200);
    }
    return false;
  };
  const uploadFile = async (selector, filePath) => {
    const doc = await send("DOM.getDocument", { depth: 1 });
    const q = await send("DOM.querySelector", { nodeId: doc.root.nodeId, selector });
    await send("DOM.setFileInputFiles", { nodeId: q.nodeId, files: [filePath] });
  };
  const setInputVal = async (selector, value) => {
    await evalVal(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) throw new Error("missing " + ${JSON.stringify(selector)});
      el.value = ${JSON.stringify(String(value))};
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    })()`);
  };
  const click = async (selector) => {
    await evalVal(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) throw new Error("missing " + ${JSON.stringify(selector)});
      el.click();
    })()`);
  };

  const booted = await waitFor(`Boolean(document.getElementById("eng-load-input"))`, 20000);
  check("ui_booted", booted);

  // 1) Open real P9 project through #eng-load-input file upload (NOT bypassing UI).
  await uploadFile("#eng-load-input", inputFile);
  const loaded = await waitFor(
    `Boolean(document.getElementById("eng-subslot-enabled")?.checked && (document.getElementById("eng-joint-noise-json")?.value || "").includes("shared_lo"))`,
    15000,
  );
  check("ui_load_p9_project_via_file_input", loaded, await evalVal(`document.getElementById("eng-notice")?.textContent || ""`));

  // 2) Edit max_segments in real DOM, save via #eng-save-btn, inspect saved file, reopen via #eng-load-input.
  await setInputVal("#eng-subslot-max-segments", "12");
  await sleep(200);
  const dlBeforeSave = new Set(fs.readdirSync(dlDir));
  await click("#eng-save-btn");
  const savedFile = await waitNewDownload(dlDir, dlBeforeSave, (f) => f.endsWith("-engineering.json"));
  const savedDoc = savedFile ? JSON.parse(fs.readFileSync(savedFile, "utf8")) : null;
  check("ui_save_persists_p9_edits",
    Boolean(savedDoc)
    && savedDoc?.engineering?.subslot?.enabled === true
    && savedDoc?.engineering?.subslot?.max_segments === 12
    && savedDoc?.engineering?.joint_noise?.[0]?.source_id === "shared_lo",
    { savedFile: savedFile ? path.basename(savedFile) : null, subslot: savedDoc?.engineering?.subslot });

  // Reset control value in DOM then reopen saved file via #eng-load-input to prove round-trip.
  await setInputVal("#eng-subslot-max-segments", "99");
  await sleep(100);
  await uploadFile("#eng-load-input", savedFile);
  const reopenedOk = await waitFor(`document.getElementById("eng-subslot-max-segments")?.value === "12"`, 10000);
  check("ui_reopen_restores_p9_controls", reopenedOk, {
    maxSegments: await evalVal(`document.getElementById("eng-subslot-max-segments")?.value || ""`),
    enabled: await evalVal(`Boolean(document.getElementById("eng-subslot-enabled")?.checked)`),
  });

  // 3) Validate through real #eng-validate-btn button.
  await click("#eng-validate-btn");
  const validOk = await waitFor(`(document.getElementById("eng-status")?.textContent || "").includes("校验通过")`, 15000);
  check("ui_validate_p9_passes", validOk, await evalVal(`document.getElementById("eng-status")?.textContent || ""`));

  // 4) Create experiment via real #experiment-id-input + #eng-create-btn!
  const expId = "p9-ui-e2e";
  await setInputVal("#experiment-id-input", expId);
  await click("#eng-create-btn");
  const createdOk = await waitFor(`(document.getElementById("eng-notice")?.textContent || "").includes("已创建工程实验")`, 20000);
  check("ui_create_experiment", createdOk, await evalVal(`document.getElementById("eng-notice")?.textContent || ""`));

  // 5) Step slot 0 via real #eng-step-btn, verify rendered #eng-subslot-timing & #eng-posterior!
  await click("#eng-step-btn");
  const steppedOk = await waitFor(`(document.getElementById("eng-subslot-timing")?.textContent || "").includes("采样 8ns") && (document.getElementById("eng-posterior")?.textContent || "").includes("available")`, 20000);
  const renderedTiming = await evalVal(`document.getElementById("eng-subslot-timing")?.textContent || ""`);
  const renderedPosterior = await evalVal(`document.getElementById("eng-posterior")?.textContent || ""`);
  const expStatusAfterStep = await evalVal(`document.getElementById("exp-status")?.textContent || ""`);
  check("ui_step_slot_renders_real_timing_and_posterior",
    steppedOk
    && renderedTiming.includes("event_hold")
    && renderedTiming.includes("采样 8ns")
    && renderedTiming.includes("交付 10ns")
    && renderedTiming.includes("计算 13ns")
    && renderedTiming.includes("生效 18ns")
    && renderedTiming.includes("available")
    && !renderedPosterior.includes("slot_anchor")
    && renderedPosterior.includes("available"),
    { timing: renderedTiming, posterior: renderedPosterior, expStatus: expStatusAfterStep, pageErrors: pageErrors.slice(0, 3) });

  // 6) Pause & fork branch via real #branch-name-input / #branch-fork-btn!
  await click("#eng-pause-btn");
  await sleep(500);
  await setInputVal("#branch-name-input", "gain_alt");
  await setInputVal("#branch-policy-target", "pm1.theta");
  await setInputVal("#branch-gain-input", "0.9");
  await setInputVal("#branch-offset-input", "0");
  await click("#branch-fork-btn");
  const forkedOk = await waitFor(`([...document.querySelectorAll("#branch-select option")].some((o) => o.textContent.includes("gain_alt")))`, 15000);
  check("ui_fork_branch_gain_alt", forkedOk, await evalVal(`document.getElementById("exp-notice")?.textContent || ""`));

  // 7) Run main branch to completion via real #eng-run-btn (and compare against API).
  await evalVal(`(() => {
    const sel = document.getElementById("branch-select");
    const opt = [...sel.options].find((o) => o.textContent.includes("main"));
    if (opt) { sel.value = opt.value; sel.dispatchEvent(new Event("change", { bubbles: true })); }
  })()`);
  await sleep(400);
  await click("#eng-run-btn");
  const runDone = await waitFor(`(() => { const txt = document.getElementById("exp-status")?.textContent || ""; return (txt.includes("阶段 已完成") || txt.includes("阶段 completed")) && txt.includes("已完成槽 3"); })()`, 25000);
  const expStatusDone = await evalVal(`document.getElementById("exp-status")?.textContent || ""`);
  check("ui_run_main_completed", runDone, expStatusDone);

  // 8) Export via real #eng-export-json-btn, read ACTUAL downloaded file and verify against API!
  const dlBeforeExport = new Set(fs.readdirSync(dlDir));
  await click("#eng-export-json-btn");
  const exportedFile = await waitNewDownload(dlDir, dlBeforeExport, (f) => f.endsWith(".json"));
  const exportedData = exportedFile ? JSON.parse(fs.readFileSync(exportedFile, "utf8")) : null;
  const apiRes = await fetch(`${BASE}/network/experiments/${encodeURIComponent(expId)}/branches/main/export?format=json&include_waveforms=true`);
  const apiData = await apiRes.json();
  const apiDetail = await fetch(`${BASE}/network/experiments/${encodeURIComponent(expId)}`).then((r) => r.json());
  const mainBranch = apiDetail?.branches?.find((b) => b.branch === "main");
  const vis = mainBranch?.status?.engineering?.visible || null;
  const expRows = Array.isArray(exportedData?.rows) ? exportedData.rows : [];
  const apiRows = Array.isArray(apiData?.rows) ? apiData.rows : [];
  const expWf = Array.isArray(exportedData?.waveform_blocks) ? exportedData.waveform_blocks : [];
  const apiWf = Array.isArray(apiData?.waveform_blocks) ? apiData.waveform_blocks : [];
  const rowsMatch = JSON.stringify(expRows) === JSON.stringify(apiRows);
  const wfMatch = JSON.stringify(expWf) === JSON.stringify(apiWf);
  const commitMatchesUi = Boolean(exportedData?.bound_commit_id) && expStatusDone.includes(exportedData.bound_commit_id);
  check("ui_export_file_matches_api_and_experiment",
    Boolean(exportedData)
    && exportedData.experiment_id === expId
    && exportedData.experiment_id === apiData.experiment_id
    && exportedData.branch === "main"
    && exportedData.bound_commit_id === apiData.bound_commit_id
    && commitMatchesUi
    && mainBranch?.status?.completed_slots === 3
    && rowsMatch
    && wfMatch
    && expRows.length > 0
    && vis?.status === "available"
    && Array.isArray(vis?.active_ids)
    && !vis.active_ids.includes("slot_anchor"),
    {
      exportedFile: exportedFile ? path.basename(exportedFile) : null,
      experiment_id: exportedData?.experiment_id,
      bound_commit_id: exportedData?.bound_commit_id,
      api_completed_slots: mainBranch?.status?.completed_slots,
      api_last_completed_slot: mainBranch?.status?.last_completed_slot,
      commitMatchesUi,
      expRows: expRows.length,
      expWf: expWf.length,
      rowsMatch,
      wfMatch,
      visible_active_ids: vis?.active_ids,
    });

  check("zero_page_exceptions", pageErrors.length === 0, pageErrors);
  ws.close();
} finally {
  if (browser) browser.kill();
  server.kill();
  try { fs.rmSync(tmpDir, { recursive: true, force: true }); } catch { /* ignore busy */ }
}

const report = {
  probe: "lab_p9_probe",
  passed: failures.length === 0,
  total: checks.length,
  failed: failures.length,
  checks,
};
fs.writeFileSync(REPORT_PATH, JSON.stringify(report, null, 2) + "\n", "utf-8");
console.log(`Report saved to ${REPORT_PATH}`);
if (failures.length > 0) process.exit(1);
