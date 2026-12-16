/* P3A A5 — parameter parsing/formatting leaf (zero DOM, node-testable).
   Keeps parsed value, type and diagnostics separate; preserves full IEEE-754
   precision on round trips and rejects empty/non-finite text. */
"use strict";

function makeError(code, message, field) {
  const diagnostic = { code, message, field: field ?? null };
  return { ok: false, value: null, error: message, diagnostic };
}

function makeOk(value) {
  return { ok: true, value, error: null, diagnostic: null };
}

function normalizeDefinition(definition) {
  if (typeof definition === "string") return { type: definition, domain: { kind: "finite" } };
  return definition || { type: "real", domain: { kind: "finite" } };
}

function parseRealText(raw, field, label) {
  if (typeof raw === "number") {
    if (!Number.isFinite(raw)) {
      return { error: makeError("not_finite", `${label}必须是有限数值`, field) };
    }
    return { value: raw };
  }
  if (typeof raw !== "string") {
    return { error: makeError("invalid_type", `${label}必须是数值文本`, field) };
  }
  const text = raw.trim();
  if (!text) return { error: makeError("empty", `${label}不能为空`, field) };
  if (text.includes(",")) {
    return { error: makeError("invalid_number", `${label}不是合法数值`, field) };
  }
  const value = Number(text);
  if (!Number.isFinite(value)) {
    return { error: makeError("not_finite", `${label}必须是有限数值`, field) };
  }
  return { value };
}

function parseComponents(input, field) {
  if (Array.isArray(input)) {
    return {
      re: input.length >= 1 ? input[0] : undefined,
      im: input.length >= 2 ? input[1] : undefined,
    };
  }
  if (input && typeof input === "object") {
    return { re: input.re, im: input.im };
  }
  if (typeof input === "string") {
    const text = input.trim();
    if (!text) return { error: makeError("empty", "复数不能为空", field) };
    const pure = parseRealText(text, field, "复数");
    if (!pure.error) return { re: pure.value, im: 0 };
    const m = /^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([+-])\s*(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?\s*i$/.exec(text);
    if (!m) {
      return { error: makeError("invalid_number", "复数格式非法，应为 a+bi 或分别输入实部和虚部", field) };
    }
    return { re: `${m[1]}`, im: `${m[2]}${m[3]}${m[4] ?? ""}` };
  }
  return { error: makeError("invalid_type", "复数必须是 [re, im]、{re, im} 或文本", field) };
}

function parseComplex(input, definition, field) {
  const parts = parseComponents(input, field);
  if (parts.error) return parts.error;
  const reParsed = parseRealText(parts.re, `${field}.re`, "实部");
  if (reParsed.error) return reParsed.error;
  const imParsed = parseRealText(parts.im, `${field}.im`, "虚部");
  if (imParsed.error) return imParsed.error;
  void definition;
  return makeOk([reParsed.value, imParsed.value]);
}

export function parseParam(definition, input) {
  const def = normalizeDefinition(definition);
  const type = def.type || "real";
  const field = def.name || type;
  if (type === "complex") return parseComplex(input, def, field);
  if (type === "integer") {
    let value;
    if (typeof input === "number") {
      if (!Number.isFinite(input)) return makeError("not_finite", "槽数必须是有限整数", field);
      if (!Number.isInteger(input)) return makeError("not_integer", "槽数必须是整数", field);
      value = input;
    } else if (typeof input === "string") {
      const text = input.trim();
      if (!text) return makeError("empty", "槽数不能为空", field);
      if (!/^[+-]?\d+$/.test(text)) return makeError("not_integer", "槽数必须是整数", field);
      value = Number(text);
      if (!Number.isFinite(value)) return makeError("not_finite", "槽数必须是有限整数", field);
    } else {
      return makeError("invalid_type", "槽数必须是整数", field);
    }
    const domain = def.domain || {};
    if (domain.kind === "integer") {
      if (typeof domain.min === "number" && value < domain.min) {
        return makeError("out_of_range", `槽数必须不小于 ${domain.min}`, field);
      }
      if (typeof domain.max === "number" && value > domain.max) {
        return makeError("out_of_range", `槽数必须不大于 ${domain.max}`, field);
      }
    }
    return makeOk(value);
  }
  const parsed = parseRealText(input, field, "数值");
  if (parsed.error) return parsed.error;
  const value = parsed.value;
  const domain = def.domain || {};
  if (domain.kind === "range") {
    if (typeof domain.min === "number" && value < domain.min) {
      return makeError("out_of_range", `数值必须在 [${domain.min}, ${domain.max}] 内`, field);
    }
    if (typeof domain.max === "number" && value > domain.max) {
      return makeError("out_of_range", `数值必须在 [${domain.min}, ${domain.max}] 内`, field);
    }
  }
  return makeOk(value);
}

export function formatParam(definition, value) {
  const def = normalizeDefinition(definition);
  const type = def.type || "real";
  if (type === "complex") {
    if (!Array.isArray(value) || value.length !== 2
        || !Number.isFinite(value[0]) || !Number.isFinite(value[1])) {
      return "";
    }
    const [re, im] = value;
    const sign = im < 0 ? "-" : "+";
    return `${re} ${sign} ${Math.abs(im)}i`;
  }
  if (typeof value !== "number" || !Number.isFinite(value)) return "";
  return String(value);
}

export function parseLossDb(input) {
  if (typeof input === "string" && input.trim() === "全损") {
    return makeOk(0);
  }
  const parsed = parseRealText(input, "loss_db", "损耗");
  if (parsed.error) return parsed.error;
  if (parsed.value < 0) return makeError("out_of_range", "损耗 dB 不能为负", "loss_db");
  const t = Math.pow(10, -parsed.value / 10);
  if (!Number.isFinite(t)) return makeError("not_finite", "损耗换算结果非法", "loss_db");
  return makeOk(t);
}

export function formatLossDb(transmissivity) {
  if (typeof transmissivity !== "number" || Number.isNaN(transmissivity)) return "";
  if (transmissivity <= 0) return "全损";
  if (!Number.isFinite(transmissivity)) return "";
  const db = -10 * Math.log10(transmissivity);
  if (Math.abs(db) < 1e-12) return "0";
  return String(db);
}
