/* P5 C2 — waveform view model tests: shared axis, gaps, saturation and labels. */
import test from "node:test";
import assert from "node:assert/strict";

import {
  blockSegments,
  buildWaveformView,
  codesView,
  pathFromSegments,
  posteriorBasis,
  timeToX,
  waveformDomain,
  waveformSummary,
  summarizeSubslotTiming,
} from "../cvsim/lab/static/engineering_waveform.js";

function block(overrides = {}) {
  const samples = overrides.samples || {
    times_s: [0, 1e-9, 2e-9, 3e-9],
    reconstructed_v: [0.1, 0.2, 0.3, 0.4],
    codes: [100, 110, 120, 130],
    missing: [false, false, false, false],
    saturated: [false, false, false, false],
  };
  return {
    block_id: "hd:slot:0",
    detector: "hd",
    slot: 0,
    payload: {
      detector: "hd",
      slot: 0,
      unit: "normalized_quadrature",
      quantized: true,
      valid: true,
      reasons: [],
      delivered_s: 43e-9,
      samples,
      ...overrides.payload,
    },
    ...overrides,
  };
}

test("shared_physical_time_axis_across_detectors", () => {
  const a = block();
  const b = block({
    block_id: "hd2:slot:0",
    detector: "hd2",
    payload: {
      detector: "hd2", slot: 0, unit: "normalized_quadrature", quantized: true, valid: true,
      samples: {
        times_s: [0, 1e-9, 2e-9, 3e-9],
        reconstructed_v: [0.2, 0.3, 0.4, 0.5],
        codes: [10, 20, 30, 40], missing: [false, false, false, false], saturated: [false, false, false, false],
      },
    },
  });
  const blocks = [a, b];
  const domain = waveformDomain(blocks);
  assert.deepEqual(domain, [0, 3e-9]);
  assert.equal(timeToX(0, domain, 300), 0);
  assert.equal(timeToX(3e-9, domain, 300), 300);
  assert.equal(timeToX(1.5e-9, domain, 300), 150);
  const path = pathFromSegments([[[0, 0.1], [1e-9, 0.2]]], domain, 300, 100);
  assert.ok(path.startsWith("M0.00 "));
  assert.ok(path.includes("L100.00"));
});

test("missing_samples_break_line_and_saturated_markers", () => {
  const b = block({
    samples: {
      times_s: [0, 1e-9, 2e-9, 3e-9, 4e-9],
      reconstructed_v: [0.1, 0.2, null, 0.4, 0.5],
      codes: [10, 11, -1, 13, 14],
      missing: [false, false, true, false, false],
      saturated: [false, true, false, false, false],
    },
  });
  const split = blockSegments(b);
  assert.equal(split.segments.length, 2);
  assert.equal(split.gaps.length, 1);
  assert.equal(split.gaps[0].start_s, 2e-9);
  assert.equal(split.gaps[0].stop_s, 3e-9);
  assert.equal(split.gaps[0].reason, "missing_sample");
  assert.equal(split.markers.length, 1);
  assert.equal(split.markers[0].reason, "saturated");
  const path = pathFromSegments(split.segments, [0, 4e-9], 400, 100);
  // Two M commands because the gap breaks the line.
  assert.equal((path.match(/M/g) || []).length, 2);
  const view = buildWaveformView({
    blocks: [b],
    windows: [
      { detector: "hd", slot: 0, name: "slot", start_s: 0, stop_s: 4e-9, value: null, valid: false, reason: "missing_samples" },
    ],
    visible: { status: "posterior_unavailable", reason: "quantized", last_available_s: 43e-9, output_ids: ["y0"] },
  });
  assert.equal(view.series.hd.gaps.length, 1);
  assert.equal(view.series.hd.markers.length, 1);
  assert.ok(view.labels.some((item) => item.kind === "missing_sample"));
  assert.ok(view.labels.some((item) => item.kind === "saturated"));
  assert.ok(view.labels.some((item) => item.kind === "window_invalid"));
  assert.ok(view.labels.some((item) => item.kind === "posterior_unavailable"));
  const codes = codesView(b);
  assert.equal(codes.points[2].code, -1);
  assert.equal(codes.points[2].missing, true);
  const posterior = posteriorBasis(view.visible);
  assert.equal(posterior.status, "posterior_unavailable");
  assert.equal(posterior.cutoff_s, 43e-9);
  assert.ok(posterior.reason.includes("quantized"));
  assert.ok(waveformSummary(view).includes("探测器 1"));
});

test("invalid_or_undelivered_status_labels", () => {
  const b = block({ payload: { valid: false, reasons: ["missing_samples"], samples: {
    times_s: [0, 1e-9], reconstructed_v: [0.1, 0.2], codes: [1, 2],
    missing: [false, false], saturated: [false, false],
  } } });
  const view = buildWaveformView({ blocks: [b] });
  assert.ok(view.labels.some((item) => item.kind === "undelivered_or_invalid"));
  assert.equal(view.series.hd.blocks[0].status, "missing_samples");
  assert.equal(posteriorBasis(null).status, "not_configured");
});

test("subslot_timing_summary_reports_stages_and_posterior", () => {
  const s = summarizeSubslotTiming({
    deliveredWindow: { measured_s: 8e-9, available_s: 10e-9 },
    control: { hold: "event_hold", delivered_s: 10e-9, computed_s: 13e-9, effective_s: 18e-9 },
    visible: { status: "available", cutoff_s: 40e-9 },
  });
  assert.equal(s.hold, "event_hold");
  assert.equal(s.measured_s, 8e-9);
  assert.equal(s.delivered_s, 10e-9);
  assert.equal(s.computed_s, 13e-9);
  assert.equal(s.effective_s, 18e-9);
  assert.equal(s.posterior_status, "available");
  assert.equal(s.posterior_cutoff_s, 40e-9);
  assert.equal(s.posterior_reason, "");

  const u = summarizeSubslotTiming({
    deliveredWindow: { measured_s: 8e-9, available_s: 10e-9 },
    visible: { status: "posterior_unavailable", last_available_s: 0, reason: "finite-bit quantization" },
  });
  assert.equal(u.hold, "slot_hold");
  assert.equal(u.posterior_status, "posterior_unavailable");
  assert.equal(u.posterior_cutoff_s, 0);
  assert.ok(u.posterior_reason.includes("quantization"));
});

test("format_subslot_timing_summary_includes_stages_and_reason", async () => {
  const { formatSubslotTimingSummary } = await import("../cvsim/lab/static/engineering_waveform.js");
  const text = formatSubslotTimingSummary(summarizeSubslotTiming({
    deliveredWindow: { measured_s: 8e-9, available_s: 10e-9 },
    control: { hold: "event_hold", delivered_s: 10e-9, computed_s: 13e-9, effective_s: 18e-9 },
    visible: { status: "posterior_unavailable", cutoff_s: 40e-9, reason: "finite-bit quantization" },
  }));
  assert.ok(text.includes("event_hold"));
  assert.ok(text.includes("8ns"));
  assert.ok(text.includes("10ns"));
  assert.ok(text.includes("13ns"));
  assert.ok(text.includes("18ns"));
  assert.ok(text.includes("posterior_unavailable"));
  assert.ok(text.includes("finite-bit quantization"));
});
