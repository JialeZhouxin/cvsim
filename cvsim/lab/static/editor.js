/* Gaussian Lab L2 — editor state (pure) + DOM wiring (initEditor).
   Pure helpers are ESM-exported for node --test; DOM work lives only
   inside initEditor. */
"use strict";

import { OPS, addNode, cellOccupied, completePlacing, isComplexArray, isRefObject, moveNodeX, opGroup, paramsFromOp, placeSingle, removeMode, removeNode, tipFor, toV1Json, updateComplexParam, updateParam, updateRefParam } from "./ops.js";
import { clampInitial, dropMode, initialCacheKey, parseInitial, remapForBackend, vacuumDefault, bosonicSourceOptions } from "./initial.js";
import { opsForBackend } from "./schema_store.js";
import { initialInputKind } from "./backend_panels.js";
import { initStaff } from "./staff.js";

/* ── state ─────────────────────────────────────────────── */
const defaultState = () => ({
  seed: 0,
  nmode: 1,            // ADR-0014: 模数唯一事实源（前端一等字段）
  nodes: [],
  view: { wigner_mode: 0, lim: 5.0, n: 64, plane: "single", joint_modes: null },
  ui: {},
  backend: "gaussian", // F7: representation backend (缺省 gaussian = 旧 JSON 零破坏)
  initial: null,       // F7/B6: per-mode 初始态，语义按 backend 二分（见 initial.js）
  cutoffs: [],         // F7: per-mode cutoffs（缺省全 10，均匀时 JSON 写 int）
});

/** F7: pad/truncate an array to length n (default value v). */
function padTo(arr, n, v) {
  const base = Array.isArray(arr) ? arr.slice(0, n) : [];
  return [...base, ...Array(Math.max(0, n - base.length)).fill(v)];
}

/* ── JSON ↔ graph two-way sync (pure parts) ────────────── */
/** Parse + validate a circuit JSON payload into editor state.
    circuit_v1 only (ADR-0011: v0 read path removed). Returns {state} or
    {error}. Unknown ops / malformed shapes are errors (frozen-graph
    policy). */
export function stateFromJson(payload) {
  if (!payload || typeof payload !== "object") return { error: "circuit 必须是对象" };
  if (payload.schema !== "circuit_v1") return { error: "schema 必须是 circuit_v1" };
  return stateFromV1(payload);
}

/** F7: backend/initial/cutoff extension fields (v1 load path; the v0
    path was removed by ADR-0011).
    nmode must be the resolved mode count of the loaded circuit.
    initial 语义在 initial.js 单点维护（F7 fock 整数 / B6 bosonic 源名）。 */
function parseExtensions(payload, nmode) {
  let backend = "gaussian";
  if (payload.backend !== undefined) {
    if (payload.backend !== "gaussian" && payload.backend !== "fock"
        && payload.backend !== "bosonic") {
      return { error: "backend 必须是 gaussian、fock 或 bosonic" };
    }
    backend = payload.backend;
  }
  const parsed = parseInitial(backend, payload.initial, nmode);
  if (parsed.error) return { error: parsed.error };
  const initial = parsed.initial;
  let cutoffs = Array(nmode).fill(10);
  if (payload.cutoff !== undefined) {
    const cutMax = tables().cutoff[1];
    const okInt = Number.isInteger(payload.cutoff) && payload.cutoff >= 1
      && payload.cutoff <= cutMax;
    const okArr = Array.isArray(payload.cutoff) && payload.cutoff.length === nmode
      && payload.cutoff.every((c) => Number.isInteger(c) && c >= 1 && c <= cutMax);
    if (okInt) {
      cutoffs = Array(nmode).fill(payload.cutoff);
    } else if (okArr) {
      cutoffs = [...payload.cutoff];
    } else {
      return { error: `cutoff 必须在 [1, ${cutMax}]（整数或长度为 ${nmode} 的数组）` };
    }
  }
  return { backend, initial, cutoffs };
}

//: v1 IR op → UI op (票3: 改查 schema uiName 派生表；未注入 = 回退常量).
const V1_TO_UI_OP = {
  measure_homodyne: "homodyne",
  measure_heterodyne: "heterodyne",
};

//: 票3: editor 层 schema 注入（app.js init() 成功后调用一次）。
//: 消费 extensions (view/cutoff/shots 边界) + ops[].uiName 改名派生。
let EDITOR_SCHEMA = null;
let EDITOR_DERIVED = null;
export function setEditorSchema(doc) {
  if (!doc || typeof doc !== "object" || !doc.ops || !doc.extensions) {
    throw new TypeError("/schema 载荷非法（缺 ops/extensions）");
  }
  EDITOR_SCHEMA = doc;
  EDITOR_DERIVED = deriveEditorTables(doc);
}
export function currentEditorSchema() {
  return EDITOR_SCHEMA;
}

/** schema → editor 校验表（纯函数，票3）。view/seed/cutoff 边界 + 改名。 */
export function deriveEditorTables(schema) {
  const ext = schema.extensions;
  const irToUi = {};
  for (const [ir, entry] of Object.entries(schema.ops)) {
    if (entry.uiName) irToUi[ir] = entry.uiName;
  }
  // UI键→IR名 查找表（pnames 消费形；与回退常量同形）。schema 无参数级
  // uiName 字段：phase theta↔phi 规则定案于 spec；其余同名直译（无键）。
  // 两张表（票3）：v1ToUiParam = UI键→IR名 改名；fockV1ToUiParam = fock
  // 表示级差异（loss T→eta/nbar 丢）——schema 单份 meta 表达不了（meta =
  // 首白名单包 = gaussian 视角），镜像 fock ir_schema 表示级事实，常量
  // 保留（票3 PRD「2 张保留」；票4 或 schema 扩 per-backend meta 时再收编）。
  // gaussian 路径只读前者（drops 不得外溢）。
  // 注：squeeze.phi 曾经也丢（fock 仅实 r），09-14-fock-squeeze-phi 已补——
  // 现在 fock IR 带 phi（与 FockState.squeezed 同约定）。
  const v1ToUiParam = schema.ops.phase ? { phase: { phi: "theta" } } : {};
  const fockV1ToUiParam = {
    loss: { T: "eta", nbar: null },
  };
  // /schema 的 cutoff 是 **{min,max} 对象**（schema.py ``_EXTENSIONS``，
  // test_lab_schema.py 锁定），而 editor 内部要 [min,max] 二元组
  // （``cutMax = tables().cutoff[1]``）。不归一化 → cutMax=undefined →
  // 任何带显式 cutoff 的 fock JSON 都被拒。
  const cutExt = ext.cutoff ?? { min: 1, max: 30 };
  const cutoff = Array.isArray(cutExt) ? cutExt : [cutExt.min, cutExt.max];
  return {
    viewN: ext.view?.n ?? [2, 512],
    viewLimMax: ext.view?.lim_max ?? 50,
    viewLimMinExcl: ext.view?.lim_min_exclusive ?? 0,
    // R8: 预设名单来自 /schema（后端 load 期同表拒绝集合外名字）。回退常量
    // 保证 schema 未注入时的 node --test 旧路径仍可校验。
    viewPlanes: ext.view?.planes ?? ["single", "xx", "pp", "epr"],
    cutoff,
    shots: ext.shots ?? [0, 100000],
    irToUi,
    v1ToUiParam,
    fockV1ToUiParam,
  };
}

/** 生效表（schema 注入后派生，未注入 = 旧常量回退，仅 node --test 旧路径）。
    两态：EDITOR_DERIVED（app.js 注入）或本地常量。**没有中间态** ——
    曾有一个读 schemaTables() 的回落分支，但发布表的键名是 uiToOp/uiToParam/
    fockUiToParam（app.js:855-857），而它读 irToUiOp/v1ToUiParam/fockV1ToUiParam，
    三个全部 undefined → `{...undefined}` = {} → op/参数改名静默全失效
    （op 名不改 → "不在 Lab 白名单"）。该分支在生产不可达（publishSchema 只在
    setEditorSchema 成功后调用，故 EDITOR_DERIVED 必非空），只会在测试里
    构造出 store 已发布而 editor 未注入的混合态 —— 删掉它即回归两态契约。 */
//: UI param → v1 IR param (inverse of UI_TO_V1_PARAM in ops.js).
const V1_TO_UI_PARAM = { phase: { phi: "theta" } };
//: Fock IR param → UI param (inverse of FOCK_UI_TO_V1_PARAM in ops.js;
//  key = UI param, value = fock IR param).
const FOCK_V1_TO_UI_PARAM = { loss: { T: "eta", nbar: null } };

function tables() {
  if (EDITOR_DERIVED) return EDITOR_DERIVED;
  return {
    viewN: [2, 512],
    viewLimMax: 50,
    viewLimMinExcl: 0,
    viewPlanes: ["single", "xx", "pp", "epr"],
    cutoff: [1, 30],
    shots: [0, 100000],
    irToUi: { ...V1_TO_UI_OP },
    v1ToUiParam: { ...V1_TO_UI_PARAM },
    fockV1ToUiParam: { ...FOCK_V1_TO_UI_PARAM },
  };
}

function nextFreeV1Id(i, seenIds) {
  // auto ids must never collide with explicit ones (n0 + explicit "n0")
  let id = `n${i}`;
  for (let k = 1; seenIds.has(id); k++) id = `n${i}_${k}`;
  return id;
}

/** Core IR meta for one op, keyed by **IR name** (`o.op`, not the UI name).
    `deriveOps` does NOT forward `meta` (its derived entries carry only
    label/kind/palette/tip/params/backends), so the raw `/schema` payload
    held by `setEditorSchema` is the only source of `arity` / `value_kind`
    for the loader. Returns null when the schema is not injected (the
    `node --test` fallback path), where callers degrade to the base `kind`. */
function irMeta(irOp) {
  return (EDITOR_SCHEMA && EDITOR_SCHEMA.ops && EDITOR_SCHEMA.ops[irOp]
    && EDITOR_SCHEMA.ops[irOp].meta) || null;
}

/** Mode list → node shape, driven by core arity (`one|two|all|any|none`).
    Returns {ok:true} or {error}. Mode *validation* is deliberately looser
    than the per-package ``validate_ir`` in one place: `any` accepts the
    0-mode ("all modes") form that gaussian/bosonic cores accept but fock
    rejects — the backend stays the authority (design §1.3b). */
function applyArity(node, arity, modes, nmode, where) {
  const isInt = (m) => Number.isInteger(m) && m >= 0;
  if (!Array.isArray(modes) || !modes.every(isInt)) {
    return { error: `${where}.modes 必须是非负整数` };
  }
  switch (arity) {
    case "two":
      if (modes.length !== 2) return { error: `${where}.modes 必须是两个非负整数` };
      node.modes = [...modes];
      return { ok: true };
    case "all": {
      // core: modes must equal range(nmode) exactly (gaussian/fock ir.py)
      const want = Array.from({ length: nmode }, (_, i) => i);
      if (modes.length !== want.length || modes.some((m, i) => m !== want[i])) {
        return { error: `${where}.modes 必须是 [0..${nmode - 1}]（该 op 作用于全部模）` };
      }
      node.modes = [...modes];
      return { ok: true };
    }
    case "none":
      if (modes.length !== 0) return { error: `${where}.modes 必须为空（该 op 不带模参数）` };
      node.modes = [];
      return { ok: true };
    case "any":
      if (modes.length > 1) return { error: `${where}.modes 至多一个（空数组 = 全部模）` };
      if (modes.length === 1) node.mode = modes[0];
      else node.modes = [];
      return { ok: true };
    case "one":
      if (modes.length !== 1) return { error: `${where}.modes 必须是一个非负整数` };
      node.mode = modes[0];
      return { ok: true };
    default:
      /* Unreachable for every op that has an `OPS` entry: the fallback path
         computes one|two from `kind`, and the schema path supplies a core
         arity that `_UI_HIDDEN`/whitelist derivation limits to
         one|two|all|any|none. Fock's `subset` arity (apply_unitary) never
         gets here — that op has no `OPS` entry, so it is rejected as
         not-in-whitelisted first. Scream rather than silently treat an
         unknown arity as `one`: the arity invariant test locks this. */
      return { error: `${where}: 未知的 arity ${JSON.stringify(arity)}（前端未实现）` };
  }
}

/** circuit_v1 → graph model (inverse of toV1Json). v1 has no source
    concept: the top-level `nmode` is the mode count (ADR-0014); ops map 1:1
    to UI nodes; phase ``theta`` maps back to the UI ``phi`` param.
    Ops absent from `OPS` (apply_unitary/apply_kraus/unknown) are rejected;
    mode arity comes from the core `meta` (see ``applyArity``) and matrix
    params from `meta.value_kind` (see ``irMeta``). */
function stateFromV1(payload) {
  if (!Array.isArray(payload.ops)) return { error: "ops 必须是数组" };
  if (!Number.isInteger(payload.nmode) || payload.nmode < 1) {
    return { error: "nmode 必须是不小于 1 的整数" };
  }
  const seed = payload.seed === undefined ? 0 : payload.seed;
  // 票3 review F4：seed 无上界（server ir.py 只查非负 int；shots 是采样
  // 次数非 seed 域）——不耦合 extensions.shots。
  if (!Number.isInteger(seed) || seed < 0) return { error: "seed 必须是非负整数" };
  const nodes = [];
  const staff = payload.ui && typeof payload.ui === "object" ? payload.ui.staff : undefined;
  let gateIdx = 0;
  // pass 1: collect explicit ids — auto ids (n${i}) must defer to them
  const explicit = new Set();
  for (let i = 0; i < payload.ops.length; i++) {
    const o = payload.ops[i];
    if (o && typeof o === "object" && typeof o.id === "string") {
      if (o.id.length === 0 || explicit.has(o.id)) {
        return { error: `ops[${i}]: id 必须是非空唯一字符串` };
      }
      explicit.add(o.id);
    }
  }
  const assigned = new Set(explicit);
  for (let i = 0; i < payload.ops.length; i++) {
    const o = payload.ops[i];
    if (!o || typeof o !== "object") return { error: `ops[${i}] 非法` };
    const uiOp = tables().irToUi[o.op] || o.op;
    if (!Object.hasOwn(OPS, uiOp)) return { error: `ops[${i}]: op ${o.op} 不在 Lab 白名单` };
    const meta = OPS[uiOp];
    const id = o.id !== undefined ? o.id : nextFreeV1Id(i, assigned);
    if (typeof id !== "string" || id.length === 0 || (assigned.has(id) && id !== o.id)) {
      return { error: `ops[${i}]: id 必须是非空唯一字符串` };
    }
    assigned.add(id);
    const node = { id, op: uiOp, params: {} };
    const isFock = payload.backend === "fock";
    const T = tables();
    const pnames = isFock
      ? { ...(T.v1ToUiParam[uiOp] || {}), ...(T.fockV1ToUiParam[uiOp] || {}) }
      : (T.v1ToUiParam[uiOp] || {});
    const params = { ...o.params };
    const isBosonic = payload.backend === "bosonic";
    if (uiOp === "displace" && isBosonic && params.alpha
        && typeof params.alpha === "object" && !Array.isArray(params.alpha)) {
      // B6: bosonic feedforward — alpha is {$ref, gain} object, kept verbatim
      node.params.alpha = { ...params.alpha };
    } else if (uiOp === "displace" && Array.isArray(params.alpha)) {
      // P0/V01a: v1 alpha is [re, im]. The P0 editor has no complex widget, so
      // the pair is carried through **verbatim** (read-only in the UI, see
      // staff.js) — reading only the real part and saving the scalar silently
      // changed the state (architecture §2.4 "分束角及复位移").
      if (!isComplexArray(params.alpha)) {
        return { error: `ops[${i}].params.alpha 必须是数值或 [re, im] 复数对` };
      }
      params.alpha = [...params.alpha];
      node.params.alpha = params.alpha; // read-only pair, carried by toV1Json as-is
    }
    for (const [k, d] of Object.entries(meta.params)) {
      // phase: IR speaks theta, UI speaks phi
      const irKey = pnames[k] !== undefined ? pnames[k] : k;
      // fock drop-table (null value): param absent from the fock IR
      // (loss nbar) — optional with base default
      const droppedOnFock = isFock && pnames[k] === null;
      const v = droppedOnFock ? undefined : params[irKey];
      // fock 作用域的可选参数：存量档案不带 squeeze.phi（fock 曾只吃实 r，
      // phi 进过 drop 表），必填会让它们 422。**只对 fock 生效** —— 
      // gaussian/bosonic 的 phi 仍必填（不改这两个后端的契约）。
      const optionalOnFock = (isFock && uiOp === "squeeze" && k === "phi") || droppedOnFock;
      if (d.advanced || d.optional || optionalOnFock) {
        if (d.string) {
          // string params (measure result names): preserve explicit names
          node.params[k] = typeof v === "string" && v.length ? v : d.def;
          continue;
        }
        // P0/V01a: optional numeric params accept only a finite number,
        // missing/null (→ declared default), or a valid $ref object. Anything
        // else must freeze instead of silently becoming d.def.
        if (v === undefined || v === null) {
          node.params[k] = d.def;
          continue;
        }
        if (isRefObject(v)) {
          node.params[k] = { ...v };
          continue;
        }
        if (typeof v === "number" && Number.isFinite(v)) {
          node.params[k] = v;
          continue;
        }
        if (v !== undefined && v !== null && typeof v === "object" && !Array.isArray(v)) {
          return {
            error: `ops[${i}].params.${k} 的引用对象非法（需要 {$ref: "名称", gain?: 数值}）`,
          };
        }
        return {
          error: `ops[${i}].params.${k} 必须是有限数值、缺省/null 或合法引用对象 {$ref: "名称", gain?: 数值}`,
        };
      }
      if (isBosonic && uiOp === "displace" && k === "alpha"
          && node.params.alpha && typeof node.params.alpha === "object") {
        continue; // feedforward object already preserved above
      }
      if (uiOp === "displace" && k === "alpha" && isComplexArray(node.params.alpha)) {
        continue; // P0: complex pair preserved verbatim (read-only in the UI)
      }
      if (isRefObject(v)) {
        // A ref on a param the P0 editor does not model as adaptive: refuse
        // rather than run with the default 0 (core accepts it; Lab 422s on it).
        return {
          error: `ops[${i}].params.${k}: 该参数暂不支持 $ref（P0 只保留测量角 phi 的引用）`,
        };
      }
      if (typeof v !== "number" || !Number.isFinite(v)) {
        return { error: `ops[${i}].params.${k} 必须是有限数值` };
      }
      node.params[k] = v;
    }
    /* Matrix params (U / X,Y,d) have no editor panel, so `meta.params` is
       empty for those ops and the loop above never sees them — they would be
       silently dropped on load and erased on the next toV1Json.
       `value_kind` from the core snapshot is the authority for which keys
       those are (no hardcoded op list); they are carried through verbatim
       (JSON-native, no numeric clamping). */
    const im = irMeta(o.op);
    if (im && im.value_kind) {
      for (const [irKey, kind] of Object.entries(im.value_kind)) {
        if (kind !== "matrix") continue;
        // matrix params have no editor panel and no rename entry
        // (`pnames` maps UI→IR, so looking up by IR key there would be the
        // wrong direction) — carry them under their IR name.
        if (Object.hasOwn(params, irKey)) node.params[irKey] = params[irKey];
      }
    }
    const arity = im && im.arity ? im.arity : (meta.kind === "two" ? "two" : "one");
    const modeRes = applyArity(node, arity, o.modes, payload.nmode, `ops[${i}]`);
    if (modeRes.error) return { error: modeRes.error };
    node.ui = { x: staff && Number.isFinite(staff[id]) ? staff[id] : gateIdx++ };
    nodes.push(node);
  }
  const rawView = payload.view && typeof payload.view === "object" ? payload.view : {};
  if (!Number.isInteger(rawView.wigner_mode) || rawView.wigner_mode < 0) {
    return { error: "view.wigner_mode 必须是非负整数" };
  }
  const T = tables();
  if (typeof rawView.lim !== "number" || !Number.isFinite(rawView.lim)
      || rawView.lim <= T.viewLimMinExcl || rawView.lim > T.viewLimMax) {
    return { error: `view.lim 必须是 (${T.viewLimMinExcl}, ${T.viewLimMax}] 的数值` };
  }
  if (typeof rawView.n !== "number" || !Number.isFinite(rawView.n)
      || rawView.n < T.viewN[0] || rawView.n > T.viewN[1]) {
    return { error: `view.n 必须在 [${T.viewN[0]}, ${T.viewN[1]}]` };
  }
  const view = {
    wigner_mode: rawView.wigner_mode, lim: rawView.lim, n: rawView.n,
    plane: "single", joint_modes: null,
  };
  // R8/D4b: 导入侧必须与导出侧对称 —— 此前 view 是白名单重建，非白名单字段
  // 静默丢失（实测 plane:'epr' 导入后消失）。缺省/未给 → "single"。
  if (rawView.plane !== undefined && rawView.plane !== null) {
    if (!T.viewPlanes.includes(rawView.plane)) {
      return { error: `view.plane 必须是 ${T.viewPlanes.join(" / ")} 之一` };
    }
    view.plane = rawView.plane;
  }
  if (rawView.joint_modes !== undefined && rawView.joint_modes !== null) {
    if (!Array.isArray(rawView.joint_modes) || rawView.joint_modes.length !== 2
        || rawView.joint_modes[0] === rawView.joint_modes[1]
        || rawView.joint_modes.some((m) => !Number.isInteger(m) || m < 0)) {
      return { error: "view.joint_modes 必须是两个不同的非负整数" };
    }
    view.joint_modes = [...rawView.joint_modes];
  }
  // 后端侧契约（ir.py::_parse_view）：非 single 平面必须有模对，否则 422。
  // 前移到导入期 = 导入即报错，而不是看起来成功了、等一次 /run 才红。
  if (view.plane !== "single" && !Array.isArray(view.joint_modes)) {
    return { error: `view.plane "${view.plane}" 需要 view.joint_modes` };
  }
  const ext = parseExtensions(payload, payload.nmode);
  if (ext.error) return ext;
  // load_circuit 同样拒绝非 gaussian 后端带 plane（R-G：不静默 no-op）。
  if (view.plane !== "single" && ext.backend !== "gaussian") {
    return { error: `view.plane "${view.plane}" 仅 gaussian 后端支持` };
  }
  return { state: { seed, nmode: payload.nmode, nodes, view, ui: {}, ...ext } };
}

/** Load entry: validate a saved JSON file into editor state (pure).
    Never mutates the current state; failures return {error} only. */
export function loadJson(payload) {
  const res = stateFromJson(payload);
  return res.error ? { error: res.error } : { state: res.state };
}

/** Immutable-state history factory (pure): stores state references, so it
    is O(1) per edit and safe because every editor mutation builds a new
    state object (the old one is never touched again).
    - push(state): record the current state before a mutation; clears redo
    - undo(current): returns the previous state, or null when empty
    - redo(current): returns the state that was undone, or null when empty
    - clear(): drop everything (e.g. after direct JSON editing) */
export function createHistory(max = 50) {
  const stack = [];
  const redoStack = [];
  return {
    push(state) {
      stack.push(state);
      if (stack.length > max) stack.shift();
      redoStack.length = 0; // new edit invalidates redo
    },
    undo(current) {
      if (!stack.length) return null;
      redoStack.push(current);
      return stack.pop();
    },
    redo(current) {
      if (!redoStack.length) return null;
      stack.push(current);
      return redoStack.pop();
    },
    clear() { stack.length = 0; redoStack.length = 0; },
    canUndo: () => stack.length > 0,
    canRedo: () => redoStack.length > 0,
  };
}

/* ── DOM wiring (browser only) ─────────────────────────── */
export function initEditor(root, hooks) {
  const dom = {
    palette: root.querySelector("#palette"),
    staff: root.querySelector("#staff"),
    json: root.querySelector("#json-input"),
    resetBtn: root.querySelector("#reset-btn"),
    undoBtn: root.querySelector("#undo-btn"),
    redoBtn: root.querySelector("#redo-btn"),
    status: root.querySelector("#status"),
    backendSelect: root.querySelector("#backend-select"),
    addModeBtn: root.querySelector("#add-mode-btn"),
    initialCard: root.querySelector("#initial-card"),
    initialInputs: root.querySelector("#initial-inputs"),
  };
  dom.undoBtn?.addEventListener("click", undo);
  dom.redoBtn?.addEventListener("click", redo);
  let state = hooks.defaultScene
    ? (stateFromJson(hooks.defaultScene).state ?? defaultState())
    : defaultState();
  let lastGood = JSON.stringify(toV1Json(state)); // frozen-graph policy
  let suppress = false; // graph→JSON writes don't echo-trigger rebuild
  let suppressEmit = false; // #13: dragstart→dragend 期间抑制 emit，drop/取消后单次

  /* ── undo/redo: state is immutable (every mutation builds a new object),
     so the stacks can hold plain state references — zero copies ── */
  const hist = createHistory(50);

  function pushHistory() {
    hist.push(state);
  }

  function undo() {
    const prev = hist.undo(state);
    if (prev !== null) { state = prev; render(); }
  }

  function redo() {
    const next = hist.redo(state);
    if (next !== null) { state = next; render(); }
  }

  /* Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y, but never inside form controls (JSON
     textarea / seed input keep browser-native edit undo) */
  document.addEventListener("keydown", (e) => {
    if (!(e.ctrlKey || e.metaKey)) return;
    if (e.target?.closest?.("input, textarea, select")) return;
    const k = e.key.toLowerCase();
    if (k === "z" && !e.shiftKey) { e.preventDefault(); undo(); }
    else if (k === "z" && e.shiftKey) { e.preventDefault(); redo(); }
    else if (k === "y") { e.preventDefault(); redo(); }
  });

  function emit(circuitJson) {
    hooks.onRun(circuitJson);
  }

  /* C5 R2: 接收**已算好的** doc，而不是自己再算一次。原先 syncChrome() 与 onParam()
     都在同一次 mutation 里调 toV1Json 两次（renderJson 一次、emit 一次），而
     toV1Json 会遍历全部节点并重建 ops 数组。把参数改成必填后，"同一次 mutation
     算两遍"在结构上不可能再发生——两个调用点都必须显式提供同一个对象。
     形态差异仍保持：这里 stringify 成 2 空格缩进字符串给 #json-input，
     emit 传的是**对象**本身（hooks.onRun 的契约）。 */
  function renderJson(doc) {
    suppress = true;
    dom.json.value = JSON.stringify(doc, null, 2);
    suppress = false;
  }

  /** 非 staff / 非 palette 的副作用集合：JSON 文本、fock 控件、onState 钩子、
      undo/redo 按钮态、debounced emit。`render()` 与滑条/视图的轻量路径共用它，
      故「轻量路径漏了某个副作用」在结构上不可能发生——新增副作用只需改这一处。
      注意 undo/redo 的 disabled 也在这里（lab_undo_probe.mjs 直接断言该状态）。
      C5 R2: toV1Json 只算一次，JSON 文本与 emit 共用同一个 doc 对象。 */
  function syncChrome() {
    const doc = toV1Json(state);
    renderJson(doc);
    renderFockControls();
    hooks.onState(state);
    if (dom.undoBtn) dom.undoBtn.disabled = !hist.canUndo();
    if (dom.redoBtn) dom.redoBtn.disabled = !hist.canRedo();
    if (!suppressEmit) emit(doc);
  }

  function render() {
    staff.render();
    renderPalette();
    syncChrome();
  }

  const staff = initStaff(dom.staff, {
    getState: () => state,
    onPlace: (op, mode, x) => {
      if (cellOccupied(state.nodes, mode, x)) {
        hooks.onStatus(`该格已被占用（mode ${mode} @ x ${Math.round(x)}）`, false);
        return;
      }
      pushHistory();
      state = { ...state, nodes: placeSingle(state.nodes, op, mode, x) };
      render();
    },
    onCompletePlacing: (placing, modeB) => {
      const res = completePlacing(state.nodes, placing, modeB);
      if (res.ok) {
        pushHistory();
        state = { ...state, nodes: res.nodes };
        render();
      }
      return res;
    },
    onMove: (id, x) => {
      const n = state.nodes.find((y) => y.id === id);
      const meta = n && OPS[n.op];
      if (n && meta) {
        const cells = meta.kind === "two"
          ? [[n.modes[0], x], [n.modes[1], x]]
          : [[n.mode, x]];
        if (cells.some(([m, cx]) => cellOccupied(state.nodes, m, cx, id))) {
          hooks.onStatus(`该格已被占用（x ${Math.round(x)}）`, false);
          return;
        }
      }
      pushHistory();
      state = { ...state, nodes: moveNodeX(state.nodes, id, x) };
      render();
    },
    onDelete: (id) => {
      pushHistory();
      state = { ...state, nodes: removeNode(state.nodes, id) };
      render();
    },
    /* ADR-0014: 逐模删除 — 级联删该模上的门 + 上方模索引下移。
       per-mode 数组必须先按**索引**删除（dropMode），再补齐（padTo/remap 只做截尾/补位）。 */
    onDeleteMode: (mode) => {
      if (state.nmode <= 1) {
        hooks.onStatus("至少保留一个模式", false);
        return;
      }
      pushHistory();
      const nmode = state.nmode - 1;
      // joint_modes 是**模索引**：命中被删模或删后 < 2 模（无对）→ 清空回退默认；
      // 否则 > mode 的索引整体 −1（不重编号就会指向别的模）。
      const jm0 = state.view.joint_modes;
      const jointModes = !Array.isArray(jm0) || nmode < 2 || jm0.includes(mode)
        ? null
        : jm0.map((m) => (m > mode ? m - 1 : m));
      /* R8/D4a: a cross-mode plane without a pair is rejected by the backend
         (422), so dropping the pair must drop the plane with it — otherwise
         deleting a mode silently leaves a request that can no longer run. */
      const plane = jointModes === null ? "single" : state.view.plane;
      state = { ...state,
        nodes: removeMode(state.nodes, mode),
        nmode,
        initial: remapForBackend(state.backend, state.backend,
          dropMode(state.initial, mode), nmode).initial,
        cutoffs: padTo(dropMode(state.cutoffs, mode), nmode, 10),
        view: { ...state.view,
          wigner_mode: Math.max(0, Math.min(state.view.wigner_mode, nmode - 1)),
          plane,
          joint_modes: jointModes } };
      render();
    },
    onParam: (id, key, value) => {
      pushHistory(); // one entry per slider step; createHistory(50) caps growth (ponytail: coalesce consecutive slider drags when the history gets noisy)
      state = { ...state, nodes: state.nodes.map((x) => (x.id === id ? updateParam(x, key, value) : x)) };
      /* C5 R2: 同一次 mutation 只算一次 toV1Json（原先 renderJson + emit 各算一次）。
         本路径有意**不**改走 syncChrome()：那样会顺带改动本路径的副作用集合
         （新增 renderFockControls 与 undo/redo disabled 的写入），而 C5 的范围只是
         「同一状态算两遍」。副作用集合与改动前逐项一致，只少算一次 doc。
         （已知且**未改动**：本路径不写 undo/redo 的 disabled —— 实测拖参数滑条后
         undo 按钮会保持 disabled。该缺陷**改动前就存在**，属「轻量路径漏写副作用」
         的另一类问题，记录在 review §9.1，需独立任务，不在 C5 范围内。） */
      const doc = toV1Json(state);
      renderJson(doc);
      hooks.onState(state);
      emit(doc);
    },
    onComplexParam: (id, key, re, im) => {
      pushHistory();
      state = { ...state, nodes: state.nodes.map((x) => (x.id === id ? updateComplexParam(x, key, re, im) : x)) };
      const doc = toV1Json(state);
      renderJson(doc);
      hooks.onState(state);
      emit(doc);
    },
    onRefParam: (id, key, ref, gain) => {
      pushHistory();
      state = { ...state, nodes: state.nodes.map((x) => (x.id === id ? updateRefParam(x, key, ref, gain) : x)) };
      const doc = toV1Json(state);
      renderJson(doc);
      hooks.onState(state);
      emit(doc);
    },
    onPickSweep: (id) => hooks.onPickSweep?.(id),
    onStatus: (msg, ok) => hooks.onStatus(msg, ok),
    /* #13: drag window — suppress per-move emits; drop/cancel emits once */
    onDragStart: () => { suppressEmit = true; },
    onDragEnd: () => {
      suppressEmit = false;
      emit(toV1Json(state));
    },
  });

  /* palette: DnD + click fallback, grouped by category（palette:false 的 op 不出托盘）。
     F7: per-backend 过滤 — OPS.backends 不含当前 backend 的 op 不出托盘。 */
  const PALETTE_GROUPS = [
    ["gate", "门"],
    ["channel", "通道"],
    ["measure", "测量"],
  ];
  /* C1 R6: 托盘内容只由 backend 决定（opsForBackend(state.backend)），故后端未变
     则重建是纯浪费——实测 setView / cutoff 滑条路径上托盘每次都被整个重建。
     键写成 dataset 而非闭包变量：托盘 DOM 与键同源，若外部换掉 #palette 内容，
     键不会撒谎。**不是裸早退**：与 renderFockControls 的同名先例（editor.js
     `initialInputs.dataset.nmode`）一样，先确认没有需要补的副作用才发现可以退。
     这里托盘是无状态纯列表（无输入框、无焦点值），故无需补写——已逐项确认。 */
  function renderPalette() {
    if (dom.palette.dataset.backend === state.backend) return;
    dom.palette.dataset.backend = state.backend;
    dom.palette.replaceChildren();
    for (const [gid, title] of PALETTE_GROUPS) {
      const ops = opsForBackend(state.backend).filter((op) => opGroup(op) === gid);
      if (!ops.length) continue;
      const group = document.createElement("details");
      group.className = "palette__group";
      group.open = true; // L5: collapsible group, default expanded
      const h = document.createElement("summary");
      h.className = "palette__group-title";
      h.textContent = title;
      group.appendChild(h);
      const items = document.createElement("div");
      items.className = "palette__grid";
      for (const op of ops) {
        const card = document.createElement("div");
        card.className = "palette__item";
        card.draggable = true;
        card.dataset.op = op;
        card.textContent = OPS[op].label;
        card.title = tipFor(op, state.backend); // #3: hover 提示物理含义（按后端区分）
        const tryAdd = () => {
          const meta = OPS[op];
          if (meta.kind === "two" && state.nmode < 2) {
            hooks.onStatus("双模操作需要至少 2 个模式（先添加模式）", false);
            return;
          }
          pushHistory();
          state = { ...state, nodes: addNode(state.nodes, op) };
          render();
        };
        card.addEventListener("dragstart", (e) => {
          suppressEmit = true;
          e.dataTransfer.setData("text/plain", op);
          e.dataTransfer.effectAllowed = "copy";
          e.dataTransfer.dropEffect = "copy";
          card.classList.add("is-dragging");
          staff.setDragPayload({ kind: "op", op });
        });
        card.addEventListener("dragend", () => {
          card.classList.remove("is-dragging");
          staff.setDragPayload(null);
          suppressEmit = false;
          emit(toV1Json(state)); // drop/取消后单次 emit
        });
        card.addEventListener("click", tryAdd);
        items.appendChild(card);
      }
      group.appendChild(items);
      dom.palette.appendChild(group);
    }
  }

  /* ── F7: backend 切换 + Fock 模式控制（＋模 / initial 卡）─── */
  function setBackend(next) {
    if (next === state.backend) return;
    pushHistory();
    let view = state.view;
    let cutoffs = state.cutoffs;
    // R8/R-G: the plane is gaussian-only — the backend rejects it with a 422.
    // Switching away clears it, and says so (a silent drop would look like the
    // user's setting simply vanished).
    if (next !== "gaussian" && view.plane && view.plane !== "single") {
      hooks.onStatus(`跨模平面 ${view.plane} 仅 gaussian 后端支持，已回落单模`, false);
      view = { ...view, plane: "single" };
    }
    // 模数与源无关（ADR-0014）：不再造源节点
    if (next === "fock") {
      const nm = state.nmode;
      cutoffs = padTo(cutoffs, nm, 10);
      if (nm >= 2 && !Array.isArray(view.joint_modes)) {
        view = { ...view, joint_modes: [0, 1] }; // HOM 剧本：joint 卡默认开
      }
    }
    // B6/F7: initial 跨后端语义重映射（单点在 initial.js）。真空对应项保留
    // （fock 0 ↔ bosonic null），非真空项重置 + UI 提示，永不静默截断。
    const nm = state.nmode;
    const remap = remapForBackend(state.backend, next, state.initial, nm);
    if (remap.reset > 0) {
      hooks.onStatus(`${remap.reset} 项初始态因后端切换被重置为真空`, false);
    }
    state = { ...state, backend: next, view, initial: remap.initial, cutoffs };
    render();
  }

  function addMode() {
    pushHistory();
    const nm = state.nmode + 1;
    // B6/F7: initial 补长也走单点重映射（from === to 同后端：原值保留 + 真空补位）
    const remap = remapForBackend(state.backend, state.backend, state.initial, nm);
    state = { ...state, nmode: nm,
      initial: remap.initial, cutoffs: padTo(state.cutoffs, nm, 10) };
    render();
  }

  function setInitial(i, v) {
    const nm = state.nmode;
    const fill = vacuumDefault(state.backend);
    const next = Array(nm).fill(fill).map((_, k) =>
      (state.initial ? state.initial[k] : fill));
    next[i] = v;
    pushHistory();
    // fock 光子数是**唯一**有 cutoff 上界的语义：服务端硬拒越界
    // （fock/ir.py "must be in [0, c)" → 422），而浏览器不会自动夹到
    // input.max，所以这里必须夹。bosonic 项是 null / 源名，不能过这个函数。
    state = {
      ...state,
      initial: state.backend === "fock"
        ? clampInitial(next, state.cutoffs, nm)
        : next,
    };
    // 初始态也进模行标签（`mode m · |v⟩`），故同样定点补标签而非重建 staff
    if (!staff.syncLabels()) render();
    else syncChrome();
  }

  /* B6: bosonic 初始态 = 每模 GKP 源选择（真空/gkp0/gkp1/2d；选项表在 initial.js） */
  function renderBosonicInitial(nm) {
    const initial = state.initial;
    dom.initialInputs.dataset.nmode = initialCacheKey("bosonic", nm);
    dom.initialInputs.replaceChildren();
    for (let i = 0; i < nm; i++) {
      const wrap = document.createElement("label");
      wrap.className = "param";
      const lab = document.createElement("span");
      lab.className = "param__name mono";
      lab.textContent = `mode ${i}`;
      const sel = document.createElement("select");
      sel.className = "select mono";
      const cur = initial ? initial[i] : null;
      for (const [val, text] of bosonicSourceOptions()) {
        const opt = document.createElement("option");
        opt.value = val === null ? "" : val;
        opt.textContent = text;
        if (val === cur) opt.selected = true;
        sel.appendChild(opt);
      }
      sel.addEventListener("change", () => {
        const v = sel.value === "" ? null : sel.value;
        setInitial(i, v);
      });
      wrap.append(lab, sel);
      dom.initialInputs.appendChild(wrap);
    }
  }

  /* R7: per-backend 初始态输入配置表已迁居 backend_panels.js leaf（§3.3 单点）。 */
  function renderFockControls() {
    const kind = initialInputKind(state.backend);
    // ADR-0014: ＋模 恒可见（gaussian 无源节点后，这是唯一的加模入口）
    if (!kind) { // 无 initial 字段（gaussian）：卡片隐藏
      if (dom.backendSelect) dom.backendSelect.value = state.backend;
      if (dom.initialCard) { dom.initialCard.hidden = true; dom.initialInputs.dataset.nmode = ""; dom.initialInputs.replaceChildren(); }
      return;
    }
    if (dom.backendSelect) dom.backendSelect.value = state.backend;
    if (!dom.initialCard) return;
    dom.initialCard.hidden = false;
    const nm = state.nmode;
    // 缓存键含 backend（initialCacheKey）：切换后端必重建控件，
    // 防止 bosonic 下残留 fock 数字输入框（模数不变早退 bug）。
    if (dom.initialInputs.dataset.nmode === initialCacheKey(state.backend, nm)) {
      // 同键仍需同步 fock 数字输入值（cutoff 变化等场景）
      if (kind === "int") syncFockInputValues();
      return;
    }
    if (kind === "enum") { renderBosonicInitial(nm); return; }
    const cutoffs = state.cutoffs;
    const initial = state.initial;
    dom.initialInputs.dataset.nmode = initialCacheKey("fock", nm);
    dom.initialInputs.replaceChildren();
    for (let i = 0; i < nm; i++) {
      const wrap = document.createElement("label");
      wrap.className = "param";
      const lab = document.createElement("span");
      lab.className = "param__name mono";
      lab.textContent = `mode ${i}`;
      const inp = document.createElement("input");
      inp.type = "number";
      inp.className = "param__num mono";
      inp.min = 0;
      inp.max = (cutoffs[i] ?? 10) - 1;
      inp.step = 1;
      inp.value = initial ? initial[i] : 0;
      inp.addEventListener("change", () => {
        const v = Number(inp.value);
        if (!Number.isInteger(v) || v < 0) {
          hooks.onStatus("初始态光子数必须是非负整数", false);
          inp.value = state.initial ? state.initial[i] : 0;
          return;
        }
        setInitial(i, v);
      });
      wrap.append(lab, inp);
      dom.initialInputs.appendChild(wrap);
    }
  }

  /** fock 数字输入值同步（控件已存在、仅值/上限可能变化的场景）。 */
  function syncFockInputValues() {
    const cutoffs = state.cutoffs;
    const initial = state.initial;
    [...dom.initialInputs.children].forEach((wrap, i) => {
      const inp = wrap.querySelector("input");
      if (!inp) return;
      inp.max = (cutoffs[i] ?? 10) - 1;
      const want = initial ? initial[i] : 0;
      if (inp.value !== String(want)) inp.value = want;
    });
  }

  if (dom.backendSelect) {
    dom.backendSelect.addEventListener("change", () => setBackend(dom.backendSelect.value));
  }
  if (dom.addModeBtn) dom.addModeBtn.addEventListener("click", addMode);

  dom.resetBtn.addEventListener("click", () => {
    const parsed = hooks.defaultScene ? stateFromJson(hooks.defaultScene) : null;
    pushHistory();
    state = parsed && parsed.state ? parsed.state : defaultState();
    lastGood = JSON.stringify(toV1Json(state));
    render();
  });

  /* JSON → graph: 400ms debounce, frozen-graph on invalid */
  let rebuildTimer = null;
  dom.json.addEventListener("input", () => {
    if (suppress) return;
    clearTimeout(rebuildTimer);
    rebuildTimer = setTimeout(() => {
      let parsed;
      try {
        parsed = stateFromJson(JSON.parse(dom.json.value));
      } catch {
        hooks.onStatus("JSON 语法错误：图形已冻结", false);
        return;
      }
      if (parsed.error) {
        hooks.onStatus(parsed.error, false);
        return; // graph stays at lastGood
      }
      state = parsed.state;
      lastGood = JSON.stringify(toV1Json(state));
      hist.clear(); // JSON is the edit source: graphic history no longer maps
      render(); // re-render staff + JSON (OCR: import left rows stale)
    }, 400);
  });

  return {
    getState: () => state,
    setView: (patch) => {
      // 只影响 view（wigner_mode / joint_modes / lim / n）：staff 几何与托盘与
      // view 无关，故跳过两次全量重建——只走 syncChrome（其中 renderFockControls
      // 会同步 joint 选择与数字输入，故 joint_modes 也在这条路径上正确落地）。
      state = { ...state, view: { ...state.view, ...patch } };
      syncChrome();
    },
    setCircuit: (patch) => {
      // F7: cutoff/initial patches from the Fock guard panel.
      // 这条路径只改 cutoffs / initial，不改 nodes/nmode → staff 树无需重建；
      // 但 modeLabel 内嵌 initial 的光子数（clampInitial 把 initial 夹到
      // cutoff-1），故标签必须定点补写，否则屏幕停在旧值。
      pushHistory();
      state = { ...state, ...patch };
      // 防御：patch 若触及结构键，轻量路径不再成立（门几何 / 托盘都可能变）
      const structural = "nodes" in patch || "nmode" in patch || "backend" in patch;
      if (structural || !staff.syncLabels()) render(); // 结构变了 → 完整重建
      else syncChrome();
    },
    setState: (next) => {
      // Load success: replace whole state, freeze, re-render (auto-run via emit)
      pushHistory();
      state = next;
      lastGood = JSON.stringify(toV1Json(state));
      render();
    },
    render,
    isPlacing: () => staff.isPlacing(),
    undo,
    redo,
  };
}
