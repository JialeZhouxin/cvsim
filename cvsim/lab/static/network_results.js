/* P3A A6 — network progress and result interpretation leaf (zero DOM). */
"use strict";

function finiteNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

function responseIdentity(response) {
  if (!response || typeof response !== "object") return null;
  if (response.identity && typeof response.identity === "object") return response.identity;
  return response;
}

export function acceptUpdate(active, response) {
  if (!active || !response || typeof response !== "object") return false;
  if (typeof active.isCurrent === "function" && !active.isCurrent()) return false;
  const id = responseIdentity(response);
  if (!id) return false;
  const runId = id.run_id ?? id.runId;
  const designId = id.design_id ?? id.designId;
  const revision = id.revision;
  const fingerprint = id.fingerprint;
  if (!runId || !designId) return false;
  if (active.runId !== undefined && runId !== active.runId) return false;
  if (active.designId !== undefined && designId !== active.designId) return false;
  if (active.revision !== undefined && revision !== active.revision) return false;
  if (active.fingerprint !== undefined && fingerprint !== active.fingerprint) return false;
  if (active.setting !== undefined && response.setting !== undefined
      && response.setting !== null && response.setting !== active.setting) {
    return false;
  }
  if (Array.isArray(active.settings) && Array.isArray(response.identity?.settings)
      && response.identity.settings.length !== active.settings.length) {
    return false;
  }
  return true;
}

export function xingqiNullifierDb(variance, options = {}) {
  if (options.standard === false) return null;
  const vacuumNorm = options.vacuumNorm === undefined ? 2.0 : Number(options.vacuumNorm);
  if (!finiteNumber(variance) || variance <= 0) return null;
  if (!finiteNumber(vacuumNorm) || vacuumNorm <= 0) return null;
  const db = -10 * Math.log10(variance / vacuumNorm);
  if (!Number.isFinite(db)) return null;
  return Math.abs(db) < 1e-12 ? 0 : db;
}

function diagonal(covariance) {
  if (!Array.isArray(covariance) || !covariance.length) return null;
  const out = [];
  for (let i = 0; i < covariance.length; i++) {
    const row = covariance[i];
    if (!Array.isArray(row) || row.length !== covariance.length) return null;
    if (!row.every(finiteNumber)) return null;
    out.push(row[i]);
  }
  return out;
}

export function summarizeWindow(window, options = {}) {
  const win = window && typeof window === "object" ? window : {};
  const start = Number.isInteger(win.start_slot) ? win.start_slot : 0;
  const end = Number.isInteger(win.end_slot) ? win.end_slot : start;
  const slotCount = Math.max(0, end - start);
  const targetNames = Array.isArray(win.target_names) ? [...win.target_names] : [];
  let valid = win.valid === true;
  let reason = valid ? null : (typeof win.reason === "string" && win.reason ? win.reason : "invalid");
  let mean = null;
  let covariance = null;
  let variance = null;
  if (valid) {
    const meanOk = Array.isArray(win.mean) && win.mean.every(finiteNumber)
      && win.mean.length === targetNames.length;
    const diag = diagonal(win.covariance);
    const covOk = diag !== null && diag.length === targetNames.length;
    if (!meanOk || !covOk) {
      valid = false;
      reason = "invalid_statistics";
    } else {
      mean = [...win.mean];
      covariance = win.covariance.map((row) => [...row]);
      variance = diag;
    }
  }
  let db = null;
  if (valid && options.xingqi && options.standard !== false && variance) {
    db = variance.map((v) => xingqiNullifierDb(v, {
      standard: options.standard,
      vacuumNorm: options.vacuumNorm,
    }));
    if (db.some((v) => v === null)) db = null;
  }
  return {
    query: typeof win.query === "string" ? win.query : null,
    start_slot: start,
    end_slot: end,
    range: `[${start}, ${end})`,
    slot_count: slotCount,
    valid,
    status: valid ? "complete" : reason,
    reason: valid ? null : reason,
    target_names: targetNames,
    mean,
    covariance,
    variance,
    db,
  };
}

export function summarizeProgress(status) {
  const src = status && typeof status === "object" ? status : {};
  const settings = Array.isArray(src.settings) ? src.settings.map((item) => ({
    name: item.name,
    mode: item.mode ?? null,
    history: item.history ?? null,
    status: item.status ?? "not_started",
    completed_slots: Number.isInteger(item.completed_slots) ? item.completed_slots : 0,
    last_slot: Number.isInteger(item.last_slot) ? item.last_slot : null,
    total_slots: Number.isInteger(item.total_slots) ? item.total_slots : 0,
    warmup_slots: Number.isInteger(item.warmup_slots) ? item.warmup_slots : 0,
    acquisition_slots: Number.isInteger(item.acquisition_slots) ? item.acquisition_slots : 0,
  })) : [];
  return {
    run_id: src.run_id ?? null,
    status: src.status ?? "unknown",
    current_setting: src.current_setting ?? null,
    settings,
  };
}

export function slotTimeLabel(slot, clockPeriodS) {
  const count = Number(slot);
  const period = Number(clockPeriodS);
  if (!Number.isFinite(count) || !Number.isFinite(period)) return "—";
  const ns = count * period * 1e9;
  if (!Number.isFinite(ns)) return "—";
  const rounded = Number(ns.toPrecision(12));
  return `${rounded} ns`;
}
