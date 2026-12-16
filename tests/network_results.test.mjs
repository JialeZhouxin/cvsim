/* P3A A6 — network progress/result leaf tests (node --test, zero deps). */
import test from "node:test";
import assert from "node:assert/strict";

import {
  acceptUpdate,
  summarizeWindow,
  summarizeProgress,
  xingqiNullifierDb,
  slotTimeLabel,
} from "../cvsim/lab/static/network_results.js";

test("stale_job_cannot_replace_results", () => {
  const active = {
    runId: "run-2",
    designId: "two-path",
    revision: 2,
    fingerprint: "fp-2",
    setting: "x",
  };
  const status = (over = {}) => ({
    run_id: "run-2",
    design_id: "two-path",
    revision: 2,
    fingerprint: "fp-2",
    status: "running",
    ...over,
  });
  assert.equal(acceptUpdate(active, status()), true);
  // Late response from an older job must not replace current results.
  assert.equal(acceptUpdate(active, status({ run_id: "run-1" })), false);
  // Same run id but an older design revision/fingerprint is stale.
  assert.equal(acceptUpdate(active, status({ revision: 1 })), false);
  assert.equal(acceptUpdate(active, status({ fingerprint: "fp-1" })), false);
  assert.equal(acceptUpdate(active, status({ design_id: "other" })), false);
  // Results responses carry the identity object.
  const results = {
    identity: {
      run_id: "run-2", design_id: "two-path", revision: 2, fingerprint: "fp-2",
    },
    setting: "x",
    items: [],
  };
  assert.equal(acceptUpdate(active, results), true);
  assert.equal(acceptUpdate(active, { ...results, setting: "p" }), false);
  assert.equal(acceptUpdate(active, {
    ...results, identity: { ...results.identity, run_id: "run-1" },
  }), false);
  // Missing response or inactive context never accepted.
  assert.equal(acceptUpdate(null, results), false);
  assert.equal(acceptUpdate(active, null), false);
  // An explicit request seq guard also gates acceptance.
  assert.equal(acceptUpdate({ ...active, isCurrent: () => false }, status()), false);
  assert.equal(acceptUpdate({ ...active, isCurrent: () => true }, status()), true);
});

test("end_slot_is_exclusive", () => {
  const win ={
    query: "observations",
    start_slot: 0,
    end_slot: 2,
    valid: true,
    target_names: ["a"],
    mean: [0.5],
    covariance: [[1.0]],
  };
  const s = summarizeWindow(win);
  assert.equal(s.start_slot, 0);
  assert.equal(s.end_slot, 2);
  assert.equal(s.range, "[0, 2)");
  assert.equal(s.slot_count, 2);
  assert.equal(s.valid, true);
  assert.equal(s.status, "complete");
  assert.deepEqual(s.variance, [1.0]);
  // Slot 2 is outside [0, 2); slot 1 is inside.
  const contains = (slot) => slot >= s.start_slot && slot < s.end_slot;
  assert.equal(contains(0), true);
  assert.equal(contains(1), true);
  assert.equal(contains(2), false);
  // Multi-slot [128,257) is 129 slots and ends before 257.
  const long = summarizeWindow({ ...win, start_slot: 128, end_slot: 257 });
  assert.equal(long.slot_count, 129);
  assert.equal(long.range, "[128, 257)");
  assert.equal(long.slot_count, 257 - 128);
});

test("invalid_window_has_no_db", () => {
  const incomplete = summarizeWindow(
    {
      query: "xingqi_nullifiers",
      start_slot: 128,
      end_slot: 257,
      valid: false,
      reason: "incomplete",
      target_names: ["delta_x_1", "delta_x_2"],
      mean: null,
      covariance: null,
    },
    { xingqi: true, standard: true },
  );
  assert.equal(incomplete.valid, false);
  assert.equal(incomplete.status, "incomplete");
  assert.equal(incomplete.mean, null);
  assert.equal(incomplete.variance, null);
  assert.equal(incomplete.db, null);
  assert.deepEqual(incomplete.target_names, ["delta_x_1", "delta_x_2"]);

  // Even when raw numbers exist, an invalid window never yields 0 dB.
  const staleNumbers = summarizeWindow(
    {
      valid: false,
      reason: "not_started",
      start_slot: 0,
      end_slot: 128,
      target_names: ["a"],
      mean: [0],
      covariance: [[2]],
    },
    { xingqi: true, standard: true },
  );
  assert.equal(staleNumbers.db, null);
  assert.equal(staleNumbers.variance, null);

  // dB conversion itself rejects invalid variance and non-standard weights.
  assert.equal(xingqiNullifierDb(0), null);
  assert.equal(xingqiNullifierDb(-1), null);
  assert.equal(xingqiNullifierDb(Number.NaN), null);
  assert.equal(xingqiNullifierDb(2, { standard: false }), null);
  assert.equal(xingqiNullifierDb(2), 0);
  const negD = xingqiNullifierDb(4);
  assert.ok(Math.abs(negD - (-10 * Math.log10(4 / 2))) < 1e-12);

  const valid = summarizeWindow(
    {
      valid: true,
      start_slot: 128,
      end_slot: 257,
      target_names: ["delta_x_1", "delta_x_2"],
      mean: [0, 0],
      covariance: [[0.65, 0], [0, 0.65]],
    },
    { xingqi: true, standard: true },
  );
  assert.equal(valid.db.length, 2);
  assert.ok(valid.db.every((v) => v > 4.8 && v < 4.9));
});

test("double_axis_progress_is_separate", () => {
  const status = {
    run_id: "xingqi-run",
    status: "running",
    current_setting: "p",
    completed_slots: 300,
    total_slots: 514,
    settings: [
      {
        name: "x", mode: "theory", history: "bounded", status: "completed",
        completed_slots: 257, last_slot: 256, total_slots: 257,
        warmup_slots: 128, acquisition_slots: 129,
      },
      {
        name: "p", mode: "theory", history: "bounded", status: "running",
        completed_slots: 43, last_slot: 42, total_slots: 257,
        warmup_slots: 128, acquisition_slots: 129,
      },
    ],
  };
  const summary = summarizeProgress(status);
  assert.equal(summary.settings.length, 2);
  const x = summary.settings.find((s) => s.name === "x");
  const p = summary.settings.find((s) => s.name === "p");
  assert.equal(x.completed_slots, 257);
  assert.equal(x.last_slot, 256);
  assert.equal(x.total_slots, 257);
  assert.equal(x.status, "completed");
  assert.equal(p.completed_slots, 43);
  assert.equal(p.last_slot, 42);
  assert.equal(p.total_slots, 257);
  assert.equal(p.status, "running");
  // Per-axis progress is not summed or merged.
  assert.equal(x.completed_slots + p.completed_slots, 300);
  assert.notEqual(x.completed_slots, 300);
  // Not started setting stays explicit with null last slot.
  const pending = summarizeProgress({
    status: "running", settings: [{
      name: "x", status: "not_started", completed_slots: 0,
      last_slot: null, total_slots: 257, warmup_slots: 128, acquisition_slots: 129,
    }],
  });
  assert.equal(pending.settings[0].last_slot, null);
  assert.equal(pending.settings[0].status, "not_started");
});

test("slot time uses clock period and reports nanoseconds", () => {
  assert.equal(slotTimeLabel(128, 40e-9), "5120 ns");
  assert.equal(slotTimeLabel(257, 40e-9), "10280 ns");
  assert.equal(slotTimeLabel(0, 40e-9), "0 ns");
});
