/* P3A A5 — parameter parsing/formatting leaf tests (node --test, zero deps). */
import test from "node:test";
import assert from "node:assert/strict";

import {
  parseParam,
  formatParam,
  parseLossDb,
  formatLossDb,
} from "../cvsim/lab/static/network_params.js";

const REAL_FINITE = { type: "real", domain: { kind: "finite" } };
const INT_MIN1 = { type: "integer", domain: { kind: "integer", min: 1 } };
const COMPLEX = { type: "complex", domain: { kind: "finite" } };
const LOSS = { type: "real", domain: { kind: "range", min: 0, max: 1 } };

test("real parameters keep full precision and reject empty/non-finite text", () => {
  const neg = parseParam(REAL_FINITE, "-0.7853981633974483");
  assert.equal(neg.ok, true);
  assert.equal(neg.value, -0.7853981633974483);
  assert.equal(neg.error, null);
  assert.equal(formatParam(REAL_FINITE, neg.value), "-0.7853981633974483");

  const big = parseParam(REAL_FINITE, "1e300");
  assert.equal(big.ok, true);
  assert.equal(big.value, 1e300);
  assert.equal(formatParam(REAL_FINITE, big.value), "1e+300");

  for (const input of ["", "   ", "NaN", "Infinity", "-Infinity", "abc", "1,2"]) {
    const bad = parseParam(REAL_FINITE, input);
    assert.equal(bad.ok, false, `input ${JSON.stringify(input)}`);
    assert.equal(bad.value, null);
    assert.ok(bad.diagnostic);
    assert.ok(bad.diagnostic.code);
    assert.ok(bad.error.includes("数值") || bad.error.length > 0);
  }
  // Number typed NaN/Infinity are rejected as well.
  assert.equal(parseParam(REAL_FINITE, Number.NaN).ok, false);
  assert.equal(parseParam(REAL_FINITE, Number.POSITIVE_INFINITY).ok, false);
  // Domain range still guards finite values.
  assert.equal(parseParam(LOSS, "1.5").ok, false);
  assert.equal(parseParam(LOSS, "-0.1").ok, false);
  assert.equal(parseParam(LOSS, "0").ok, true);
  assert.equal(parseParam(LOSS, "0").value, 0);
  assert.equal(parseParam(LOSS, "1").value, 1);
});

test("integer slots reject fractions, empty and values below the minimum", () => {
  const ok = parseParam(INT_MIN1, "128");
  assert.equal(ok.ok, true);
  assert.equal(ok.value, 128);
  assert.equal(formatParam(INT_MIN1, 128), "128");
  for (const input of ["1.5", "1e3", "", "abc", "0", "-1"]) {
    const bad = parseParam(INT_MIN1, input);
    assert.equal(bad.ok, false, `input ${JSON.stringify(input)}`);
    assert.equal(bad.value, null);
    assert.ok(bad.diagnostic.message.length > 0);
  }
});

test("complex parameters parse separate real/imag components and round-trip", () => {
  const pureImag = parseParam(COMPLEX, { re: "0", im: "1" });
  assert.deepEqual(pureImag, {
    ok: true, value: [0, 1], error: null, diagnostic: null,
  });
  assert.equal(formatParam(COMPLEX, pureImag.value), "0 + 1i");
  const edited = parseParam(COMPLEX, { re: "0.3", im: "-0.4" });
  assert.equal(edited.ok, true);
  assert.deepEqual(edited.value, [0.3, -0.4]);
  assert.equal(formatParam(COMPLEX, edited.value), "0.3 - 0.4i");
  assert.deepEqual(parseParam(COMPLEX, formatParam(COMPLEX, edited.value)).value, [0.3, -0.4]);
  assert.deepEqual(parseParam(COMPLEX, [0.3, -0.4]).value, [0.3, -0.4]);
  assert.deepEqual(parseParam(COMPLEX, "-0.7853981633974483+1.5i").value, [-0.7853981633974483, 1.5]);
  assert.deepEqual(parseParam(COMPLEX, "2.5").value, [2.5, 0]);

  for (const input of [{ re: "", im: "1" }, { re: "0", im: "NaN" }, [0], [0, "x"], "1+i"]) {
    const bad = parseParam(COMPLEX, input);
    assert.equal(bad.ok, false, `complex input ${JSON.stringify(input)}`);
    assert.equal(bad.value, null);
    assert.ok(bad.diagnostic.code);
  }
  const missingIm = parseParam(COMPLEX, { re: "0.5", im: "" });
  assert.equal(missingIm.ok, false);
  assert.match(missingIm.diagnostic.field, /im/);
});

test("complex text keeps imaginary exponent and round-trips", () => {
  assert.deepEqual(parseParam(COMPLEX, "1+2e3i").value, [1, 2000]);
  assert.deepEqual(parseParam(COMPLEX, "1-2.5e-3i").value, [1, -0.0025]);
  assert.deepEqual(parseParam(COMPLEX, "1 + 2E3i").value, [1, 2000]);
  assert.deepEqual(parseParam(COMPLEX, "-1.5e-2 - 3.25e+2 i").value, [-0.015, -325]);
  assert.deepEqual(parseParam(COMPLEX, "2.5").value, [2.5, 0]);
  for (const value of [[1, 2000], [1, -0.0025], [-0.015, -325]]) {
    const text = formatParam(COMPLEX, value);
    const parsed = parseParam(COMPLEX, text);
    assert.equal(parsed.ok, true, text);
    assert.deepEqual(parsed.value, value, text);
  }
  for (const input of ["1+2ei", "1+2e3.5i", "1+2e3", "1++2i", "1+2i3"]) {
    const bad = parseParam(COMPLEX, input);
    assert.equal(bad.ok, false, input);
    assert.equal(bad.diagnostic.code, "invalid_number", input);
  }
});

test("loss dB helpers are finite and never serialize infinite dB", () => {
  const db = parseLossDb("3.010299956639812");
  assert.equal(db.ok, true);
  assert.ok(Math.abs(db.value - 0.5) < 1e-12);
  assert.ok(Math.abs(parseLossDb("10").value - 0.1) < 1e-15);
  assert.equal(parseLossDb("").ok, false);
  assert.equal(parseLossDb("Infinity").ok, false);
  assert.equal(parseLossDb("-1").ok, false);

  const back = formatLossDb(0.5);
  assert.equal(typeof back, "string");
  assert.ok(Math.abs(Number(back) - 3.010299956639812) < 1e-10);
  assert.equal(formatLossDb(0), "全损");
  assert.equal(formatLossDb(0).includes("Infinity"), false);
  assert.equal(formatLossDb(-0.1), "全损");
  assert.equal(formatLossDb(1), "0");
});
