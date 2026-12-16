/* Gaussian Lab F7 — op metadata（UI 教学刻度：label/tip/params/kind/
   sweep/advanced；票 4：backends 托盘字段与 FOCK/GAUSSIAN_PALETTE
   手写表已删——运行时 palette 从 schema 派生表读（schema_store.js
   opsForBackend，app.js init() 经 ops_schema.js deriveOps 发布），
   加新 op 的 UI 元数据只剩本文件一行 + 核心 ir.py（单一事实源）。
   `sweep: [min, max]` marks a real-numeric param as sweepable by /scan
   with an adaptive default range (mirrors schema.py SWEEPABLE_PARAMS);
   params without `sweep` (alpha, nmode…) are not sweepable.
   `string: true` params (measure result names) never get sliders —
   JSON/id-managed. */
"use strict";

//: initial 字段单点语义（F7/B6）：parse/serialize/remap 集中在 initial.js，
//: ops.js 序列化与 editor.js 状态机都从这里取，禁止再写 backend 三元式。
import { serializeInitial } from "./initial.js";
import { parseParam } from "./network_params.js";
import { schemaTables } from "./schema_store.js";

export const TAU = 2 * Math.PI;

export const OPS = {
  squeeze: {
    label: "压缩",
    kind: "single",
    tip: "压缩：挤压正交涨落。Gaussian 在相位 0 时正 r 压缩 x（V_xx=½e⁻²ʳ）、负 r 压缩 p；其他表示的正负方向按各自约定，不能无依据地照搬。phi 是压缩角度 —— fock 与 gaussian 的 phi 约定差 2 倍（见 docs/lab-interaction.md）",
    params: {
      r: { min: -3, max: 3, step: 0.01, def: 0.4, sweep: [0, 2] },
      // 不标 optional：gaussian/bosonic 的 phi 仍必填（契约不变）。fock 侧的
      // 缺省许可只对 fock 生效，见 editor.js::stateFromV1 的 optionalOnFock。
      phi: { min: 0, max: TAU, step: 0.01, def: 0 },
    },
  },
  phase: {
    label: "相位",
    kind: "single",
    tip: "相位：对模式施加相移 φ，旋转相空间",
    params: { phi: { min: 0, max: TAU, step: 0.01, def: Math.PI / 2, sweep: [0, Math.PI] } },
  },
  fourier: {
    label: "傅里叶",
    kind: "single",
    tip: "傅里叶：90° 相空间旋转，位置 ↔ 动量互换",
    params: {},
  },
  displace: {
    label: "位移",
    kind: "single",
    tip: "位移：相空间平移 α，真空 + 位移即相干态",
    params: { alpha: { min: -5, max: 5, step: 0.05, def: 1.0 } },
  },
  loss: {
    label: "损耗",
    kind: "single",
    channel: true,
    tip: "损耗：透过率 T 的纯损耗通道（T=1 无损耗），耦合真空环境",
    params: {
      T: { min: 0.01, max: 1, step: 0.01, def: 0.8, sweep: [0, 1] },
      nbar: { min: 0, max: 5, step: 0.1, def: 0, advanced: true },
    },
  },
  amplifier: {
    label: "放大",
    kind: "single",
    channel: true,
    tip: "放大：增益 G 的相位不敏感放大（附带自发辐射噪声）",
    params: {
      G: { min: 1, max: 8, step: 0.05, def: 2, sweep: [1, 4] },
      nbar: { min: 0, max: 5, step: 0.1, def: 0, advanced: true },
    },
  },
  beamsplitter: {
    label: "分束器",
    kind: "two",
    tip: "分束器：θ 角分束耦合两模，产生干涉与纠缠",
    params: {
      // P0/V01a: θ 的符号是物理量（U=[[c, e^{iφ}s],[-e^{-iφ}s, c]]）。旧区间
      // [0, 2π] 把手输的 −π/4 夹成 0，等于把分束器变成恒等、并静默交换端口。
      // 滑块范围扩到 [−2π, 2π]；def 与 sweep（/scan 自适应默认区间）保持不变。
      theta: { min: -TAU, max: TAU, step: 0.01, def: Math.PI / 4, sweep: [0, Math.PI] },
      phi: { min: 0, max: TAU, step: 0.01, def: 0 },
    },
  },
  mz: {
    label: "马赫-曾德尔",
    kind: "two",
    tip: "马赫-曾德尔：两分束器夹相移，可编程干涉仪",
    params: {
      theta: { min: 0, max: Math.PI, step: 0.01, def: Math.PI / 4, sweep: [0, Math.PI] },
      phi: { min: 0, max: Math.PI, step: 0.01, def: Math.PI / 2, sweep: [0, Math.PI] },
    },
  },
  two_mode_squeeze: {
    label: "双模压缩",
    kind: "two",
    tip: "双模压缩：两模关联挤压，产生 EPR 型纠缠",
    params: { r: { min: -3, max: 3, step: 0.01, def: 0.4, sweep: [0, 2] } },
  },
  heterodyne: {
    label: "外差测量",
    kind: "single",
    measure: true,
    tip: "外差测量：投影到相干态 |β⟩，返回复振幅结果",
    params: { name: { string: true, def: "", optional: true } },
  },
  homodyne: {
    label: "零差测量",
    kind: "single",
    measure: true,
    tip: "零差测量：投影到正交分量 x_φ，返回实数结果；name 供后续 feedforward $ref 引用",
    params: {
      phi: { min: 0, max: TAU, step: 0.01, def: 0, optional: true },
      name: { string: true, def: "", optional: true },
    },
  },
  /* ── Fock-only (F7, mirrors ir.py FOCK_WHITELIST) ─────────── */
  kerr: {
    label: "Kerr",
    kind: "single",
    tip: "Kerr：非线性相位 χ·n²（光子数依赖相位），猫态协议 displace+Kerr(π/2) 的关键门",
    params: { chi: { min: 0, max: TAU, step: 0.01, def: Math.PI / 2 } },
  },
  cz: {
    label: "CZ",
    kind: "two",
    tip: "CZ：连续变量受控相位门 exp(i·w·x₁x₂)（两模耦合，weight 为耦合强度；w=0 即恒等）",
    params: { weight: { min: -2, max: 2, step: 0.01, def: 1 } },
  },
  cx: {
    label: "CX",
    kind: "two",
    tip: "CX：连续变量受控 X 门 exp(−i·w·x₁p₂)（两模耦合，weight 为耦合强度；w=0 即恒等）",
    params: { weight: { min: -2, max: 2, step: 0.01, def: 1 } },
  },
  mach_zehnder: {
    label: "马赫-曾德尔",
    kind: "two",
    tip: "马赫-曾德尔：两分束器夹相移，可编程干涉仪（Fock IR 名 mach_zehnder）",
    params: {
      theta: { min: 0, max: Math.PI, step: 0.01, def: Math.PI / 4 },
      phi: { min: 0, max: Math.PI, step: 0.01, def: Math.PI / 2 },
    },
  },
  phase_noise: {
    label: "相位噪声",
    kind: "single",
    channel: true,
    // P0/V01a：Gaussian/Bosonic 的数值是 T=e^{−σ²} 的真空损耗
    // （X=e^{−σ²/2}I、Y=(1−e^{−σ²})I/2），不是随机相位旋转平均 —— 热态方差
    // 1.5 会被压到 1.2788。工程相位漂移在 P0 未放行，仅保留旧电路的兼容数值
    // （见 cvsim/gaussian/channels.py、cvsim/bosonic/channels.py）。
    // Fock（cvsim/fock/channels.py）实现的是真正的随机相位扩散，按后端区分提示。
    tip: "相位噪声（兼容模型）：等价于透过率 T=e^(−σ²) 的真空损耗，不是随机相位旋转平均；只用于旧电路复现，工程相位扩散能力未在 P0 放行",
    tips: {
      gaussian: "相位噪声（Gaussian，兼容模型）：等价于透过率 T=e^(−σ²) 的真空损耗（X=e^(−σ²/2)I、Y=(1−e^(−σ²))I/2），不是随机相位旋转平均；只用于旧电路复现，工程相位扩散未在 P0 放行",
      bosonic: "相位噪声（Bosonic，兼容模型）：等价于透过率 T=e^(−σ²) 的真空损耗（X=e^(−σ²/2)I、Y=(1−e^(−σ²))I/2），不是随机相位旋转平均；只用于旧电路复现，工程相位扩散未在 P0 放行",
      fock: "相位噪声（Fock）：真实随机相位扩散，ρ′ₙₘ=ρₙₘ·e^(−σ²(n−m)²/2)，对角不变；输出为密度算符",
    },
    params: { sigma: { min: 0, max: 5, step: 0.01, def: 0 } },
  },
  measure_pnr: {
    label: "PNR 测量",
    kind: "single",
    measure: true,
    tip: "光子数分辨测量：投影到光子数基，按序坍缩并移除被测模",
    params: { name: { string: true, def: "", optional: true } },
  },
  /* ── JSON-only matrix ops (palette:false — 无面板块，见下) ────
     interferometer 由 gaussian + bosonic 共用；gaussian_channel 同理。
     两 op 的矩阵参数（U / X,Y,d）没有编辑器面板，只能在 JSON 里给，
     故不进托盘。gaussian 下 gaussian_channel 的 d **必填**（核心无默认值），
     漏给会得到 422 —— tip 里写明。 */
  interferometer: {
    label: "干涉仪",
    kind: "two",
    palette: false, // 矩阵参数 JSON-only（类比 Fock apply_unitary defer）
    tip: "干涉仪：作用于全部模的任意酉 U（JSON-only，面板不编辑；U 尺寸须等于模数）",
    params: {},
  },
  gaussian_channel: {
    label: "高斯通道",
    kind: "single",
    channel: true,
    palette: false, // X/Y/d 矩阵参数 JSON-only
    tip: "高斯通道：一般 (X,Y,d) CPTP 通道（JSON-only，面板不编辑；三者均须给出，d 无默认值）",
    params: {},
  },
  measure_threshold: {
    label: "阈值测量",
    kind: "single",
    measure: true,
    tip: "阈值测量：单光子存在探测（on/off），返回 0/1，不删模",
    params: { name: { string: true, def: "", optional: true } },
  },
};

/** 按后端选 op 提示（hover）：op.tips[backend] 优先，否则回退 op.tip。
    P0：phase_noise 在 Gaussian/Bosonic 是兼容真空损耗、在 Fock 是真相位扩散。 */
export function tipFor(op, backend) {
  const meta = OPS[op];
  if (!meta) return "";
  const tip = meta.tips && Object.hasOwn(meta.tips, backend)
    ? meta.tips[backend]
    : meta.tip;
  return tip || "";
}

/** UX: palette grouping category — gate / channel / measure.
    null = hidden from the palette (palette:false or unknown). */
export function opGroup(op) {
  const m = OPS[op];
  if (!m || m.palette === false) return null;
  if (m.channel) return "channel";
  if (m.measure) return "measure";
  return "gate";
}

export const OP_NAMES = Object.keys(OPS);

/** Default params object for an op (advanced params included, for JSON fidelity). */
export function paramsFromOp(op) {
  if (!Object.hasOwn(OPS, op)) throw new TypeError(`Unknown op: ${op}`); // OCR guard
  const out = {};
  for (const [k, d] of Object.entries(OPS[op].params)) out[k] = d.def;
  return out;
}

/* ── L5 staff ordering ─────────────────────────────── */
/** Horizontal x of a node. */
export function xOf(n) {
  return n.ui && Number.isFinite(n.ui.x) ? n.ui.x : 0;
}

/** All modes a node touches — single point for multi-mode arities.
    Node shape is `node.mode` (arity one, or any-with-1) or `node.modes`
    (arity two / all / none / any-with-0). Returns [] for a mode-less node
    (`arity: "none"`, e.g. gaussian_channel), which is why callers must
    handle the empty case (`.includes`/`length` are safe; index access is
    not). Core arity lives in the op's `meta`; this shape helper is the one
    place the UI reads it back. */
export function modeListOf(n) {
  if (Array.isArray(n.modes)) return n.modes;
  if (Number.isInteger(n.mode)) return [n.mode];
  return [];
}

/** Sort key within one x column: the gate's first mode (`modes[0]` for a
    multi-mode gate, `mode` for a single-mode one). A mode-less gate
    (arity "none") has no lane to sort by and falls back to 0, so the
    comparator never sees undefined → NaN. */
export function modeKeyOf(n) {
  const ms = modeListOf(n);
  return ms.length ? ms[0] : 0;
}

/** Execution order = array order = stable sort by (x, modeKey). */
export function sortNodes(nodes) {
  return [...nodes].sort((a, b) => xOf(a) - xOf(b) || modeKeyOf(a) - modeKeyOf(b));
}

/** Next id = max existing numeric id + 1 (OCR: importing n0 then adding
    must not produce a duplicate). */
function nextId(nodes) {
  let max = -1;
  for (const n of nodes) {
    const m = /^n(\d+)$/.exec(n.id);
    if (m) max = Math.max(max, Number(m[1]));
  }
  return "n" + (max + 1);
}

/** Append a node to the circuit tail (palette click fallback).
    x = max existing gate x + 1; mode defaults: 0 (single), [0,1] (two). */
export function addNode(nodes, op) {
  const node = { id: nextId(nodes), op, params: paramsFromOp(op) };
  if (OPS[op].kind === "single") node.mode = 0;
  if (OPS[op].kind === "two") node.modes = [0, 1];
  const maxX = nodes.reduce((m, n) => Math.max(m, n.ui?.x ?? -Infinity), -Infinity);
  node.ui = { x: Number.isFinite(maxX) ? maxX + 1 : 0 };
  return sortNodes([...nodes, node]);
}

export function removeNode(nodes, id) {
  return nodes.filter((n) => n.id !== id);
}

/** L5.5: true if a gate occupies the cell (mode, round(x)). Every mode the
    gate touches locks that lane (two-mode locks both; an all-mode gate locks
    each mode it spans; a mode-less gate locks none). excludeId lets a moving
    gate ignore its own cells. */
export function cellOccupied(nodes, mode, x, excludeId = null) {
  const cx = Math.round(x);
  for (const n of nodes) {
    if (n.id === excludeId) continue;
    if (!OPS[n.op]) continue;
    if (Math.round(n.ui?.x ?? 0) !== cx) continue;
    if (modeListOf(n).includes(mode)) return true;
  }
  return false;
}

/** Place a single-mode gate on a lane at x (staff drag-drop).
    x snaps to the nearest integer column (round). */
export function placeSingle(nodes, op, mode, x) {
  const v = Number(mode);
  const p = Number(x);
  if (!Object.hasOwn(OPS, op) || OPS[op].kind !== "single") return nodes;
  if (!Number.isInteger(v) || v < 0 || !Number.isFinite(p)) return nodes;
  const node = { id: nextId(nodes), op, params: paramsFromOp(op), mode: v, ui: { x: Math.max(0, Math.round(p)) } };
  return sortNodes([...nodes, node]);
}

/** Finish a two-mode placement after the user picks lane B.
    Returns {ok:true, nodes} or {ok:false, reason}. L5.5: x rounds to the
    nearest column; the second lane's cell must be free (two-mode locks
    both cells once placed). */
export function completePlacing(nodes, placing, modeB) {
  const v = Number(modeB);
  if (!placing || !Object.hasOwn(OPS, placing.op) || OPS[placing.op].kind !== "two") {
    return { ok: false, reason: "非法放置状态" };
  }
  if (!Number.isInteger(v) || v < 0) return { ok: false, reason: "非法模式" };
  if (v === placing.modeA) return { ok: false, reason: "双模操作需要两个不同模式" };
  const cx = Math.max(0, Math.round(Number(placing.x) || 0));
  if (cellOccupied(nodes, v, cx)) return { ok: false, reason: `该格已被占用（mode ${v} @ x ${cx}）` };
  const node = {
    id: nextId(nodes), op: placing.op, params: paramsFromOp(placing.op),
    modes: [placing.modeA, v], ui: { x: cx },
  };
  return { ok: true, nodes: sortNodes([...nodes, node]) };
}

/** Drag an existing gate: change x (round to nearest column), re-sort
    (order follows (x, mode)). Caller checks cellOccupied with excludeId. */
export function moveNodeX(nodes, id, x) {
  const v = Number(x);
  if (!Number.isFinite(v)) return nodes;
  const out = nodes.map((n) => (n.id === id ? { ...n, ui: { ...n.ui, x: Math.max(0, Math.round(v)) } } : n));
  return sortNodes(out);
}

/** Delete one mode: cascade-delete every gate touching it (any mode of a
    multi-mode gate), shift lanes above it up by one. Returns the new nodes
    array. */
export function removeMode(nodes, mode) {
  const keep = [];
  for (const n of nodes) {
    const meta = OPS[n.op];
    if (!meta) { keep.push(n); continue; }
    const ms = modeListOf(n);
    if (ms.includes(mode)) continue;
    keep.push(Array.isArray(n.modes)
      ? { ...n, modes: n.modes.map((m) => (m > mode ? m - 1 : m)) }
      : { ...n, mode: n.mode > mode ? n.mode - 1 : n.mode });
  }
  return keep;
}

/** UI 可编辑参数（单点）：按 backend 过滤掉在 IR 表示里不存在的参数。
    fock 的 drop 表（loss.nbar）里值为 null = 该参数在 fock IR
    中被丢弃——卡片画旋钮会是“转了不生效”的谎。advanced/string 由调用方另行排除。 */
export function visibleParams(op, backend) {
  const meta = OPS[op];
  if (!meta) return {};
  const R = renames();
  const drop = backend === "fock" ? R.fockUiToParam[R.uiToOp[op] || op] || {} : {};
  const out = {};
  for (const [k, d] of Object.entries(meta.params)) {
    if (drop[k] === null) continue;
    out[k] = d;
  }
  return out;
}

/** 参数值夹紧到声明区间（单点）：updateParam 与参数卡片控件共用，
    否则手输越界值时控件显示与 state 不一致。

    P0/V01a：只接受标量。区间是**物理范围**，不是滑块刻度 —— 手输 −π/4 必须
    原值返回，绝不能被 step 0.01 重写（见 updateParam 的只读保护）。 */
export function clampParam(op, key, value) {
  const d = OPS[op]?.params?.[key];
  if (typeof value === "string" && value.trim() === "") return null; // empty text must not become 0
  if (typeof value === "boolean") return null;
  const v = Number(value);
  if (!d || !Number.isFinite(v)) return null; // 未知键 / NaN → 调用方拒绝
  return Math.min(Math.max(v, d.min), d.max);
}

/** P0/V01a：合法的前馈引用对象 `{$ref: "名称", gain?: 数值}`。 */
export function isRefObject(v) {
  if (!v || typeof v !== "object" || Array.isArray(v)) return false;
  if (typeof v.$ref !== "string" || v.$ref.length === 0) return false;
  if (!Object.keys(v).every((k) => k === "$ref" || k === "gain")) return false;
  return v.gain === undefined || (typeof v.gain === "number" && Number.isFinite(v.gain));
}

/** P0/V01a：`[re, im]` 复数数组（v1 对 complex 参数的编码）。 */
export function isComplexArray(v) {
  return Array.isArray(v) && v.length === 2
    && typeof v[0] === "number" && Number.isFinite(v[0])
    && typeof v[1] === "number" && Number.isFinite(v[1]);
}

/** 该参数当前是否为编辑器只读值（复数数组或 $ref 对象）。
    P0 没有复数/引用编辑器（交给 P3A/V01b），所以标量控件不得把它改写成标量。 */
export function isReadOnlyParamValue(v) {
  return isComplexArray(v) || isRefObject(v);
}

export function updateParam(node, key, value) {
  const d = OPS[node.op]?.params?.[key];
  if (d?.string) return node; // F7: result names are id-managed, never slider-edited
  if (isReadOnlyParamValue(node.params?.[key])) return node; // P0: read-only value
  const v = clampParam(node.op, key, value);
  if (v === null) return node; // OCR: unknown key / NaN rejected
  return { ...node, params: { ...node.params, [key]: v } };
}

/** P3A/V01b: explicit complex edit entry (real & imaginary components both
    validated). Scalar updateParam keeps its read-only protection. */
export function updateComplexParam(node, key, re, im) {
  if (!node || !OPS[node.op]?.params?.[key]) return node;
  const parsed = parseParam({ type: "complex", domain: { kind: "finite" } }, { re, im });
  if (!parsed.ok) return node;
  return { ...node, params: { ...node.params, [key]: parsed.value } };
}

/** P3A/V01b: explicit readout reference edit entry (reference name + gain). */
export function updateRefParam(node, key, ref, gain) {
  if (!node || !OPS[node.op]?.params?.[key]) return node;
  const previous = node.params?.[key];
  let next;
  if (isRefObject(ref)) {
    next = { ...ref };
  } else {
    if (typeof ref !== "string" || ref.trim() === "") return node;
    next = { $ref: ref.trim() };
    if (gain !== undefined) {
      if (gain === null || typeof gain === "boolean") return node;
      const g = typeof gain === "string" ? Number(gain.trim() === "" ? NaN : gain) : Number(gain);
      if (!Number.isFinite(g)) return node;
      next.gain = g;
    } else if (isRefObject(previous) && previous.gain !== undefined) {
      // Blank UI gain field must not silently erase an existing gain.
      next.gain = previous.gain;
    }
  }
  if (!isRefObject(next)) return node;
  return { ...node, params: { ...node.params, [key]: next } };
}

export function updateMode(node, mode) {
  const v = Number(mode);
  if (!Number.isInteger(v) || v < 0) return node;
  return { ...node, mode: v };
}

//: UI op names → circuit_v1 IR names (票3: 派生自 schema uiName，运行时
//: 经 schema_store 读取；以下常量为未注入时的回退，仅 node --test 旧路径)。
const UI_TO_V1_OP = {
  homodyne: "measure_homodyne",
  heterodyne: "measure_heterodyne",
};
//: v1 IR param name for phase is ``theta`` (core builder 1:1, ADR-0003 #3).
const UI_TO_V1_PARAM = { phase: { phi: "theta" } };
//: Fock IR param mapping (fock core speaks eta for loss).
//  keyed by v1 op name; null value = param dropped on the fock path.
//  票3 保留：表示级事实（fock 参数集与 gaussian 不同），非镜像。
const FOCK_UI_TO_V1_PARAM = {
  loss: { T: "eta", nbar: null }, // fock loss is pure (no thermal nbar)
  // squeeze.phi：自 09-14-fock-squeeze-phi 起 fock IR 已带 phi（与 FockState.squeezed
  // 同约定——振幅相），不再丢弃。
};
//: 生效改名表（schema 注入后派生；未注入回退常量）。
function renames() {
  const s = schemaTables();
  if (s) return { uiToOp: s.uiToOp, uiToParam: s.uiToParam, fockUiToParam: s.fockUiToParam };
  return { uiToOp: UI_TO_V1_OP, uiToParam: UI_TO_V1_PARAM, fockUiToParam: FOCK_UI_TO_V1_PARAM };
}

/** Build the circuit_v1 payload the backend consumes (schema from ADR-0003).
    Array order = execution order; measured-mode removal semantics live on
    the backend. nmode is a first-class editor state field (ADR-0014). */
/** 模数读取单点（ADR-0014）：state.nmode 是唯一事实源；缺字段/非法值退化 1
    （IR 要求 nmode >= 1）。ops.js 是 state 形状读取的既有家（toV1Json 同在此）。 */
export function stateNmode(state) {
  return Math.max(1, Number(state && state.nmode) || 1);
}

export function toV1Json(state) {
  const ops = [];
  const staff = {}; // UI extension: gate layout columns (core ignores ui)
  const nmode = stateNmode(state);
  /* C5 R1: renames() 提出循环。它读模块级 schemaTables()，在一次 toV1Json 调用内
     不会变（schema 注入是启动期一次），原先每个节点都重算一次 —— 与 §3.6 同源。
     注：不能提到模块顶层 —— schema 注入发生在 import 之后（schema_store 的
     setSchemaTables），顶层取值会拿到注入前的回退常量。 */
  const R = renames();
  for (const n of state.nodes) {
    const out = { id: n.id, op: R.uiToOp[n.op] || n.op, params: {} };
    const pnames = state.backend === "fock"
      ? { ...(R.uiToParam[out.op] || {}), ...(R.fockUiToParam[out.op] || {}) }
      : (R.uiToParam[out.op] || {});
    for (const [k, v] of Object.entries(n.params)) {
      const pk = pnames[k];
      if (pk === null) continue; // fock: param absent from the fock IR (loss nbar)
      out.params[pk !== undefined ? pk : k] = v;
    }
    // F7: v1 measure ops carry a result name (Fock IR requires it; Gaussian
    // accepts it). Keep an explicitly loaded name, else the node id.
    if (out.op.startsWith("measure_")) {
      const nm = n.params && typeof n.params.name === "string" && n.params.name.length
        ? n.params.name : n.id;
      out.params.name = nm;
    }
    out.modes = n.modes !== undefined ? n.modes : [n.mode];
    ops.push(out);
    if (n.ui && Number.isFinite(n.ui.x)) staff[out.id] = n.ui.x; // staff layout
  }
  const outDoc = {
    schema: "circuit_v1",
    nmode,
    seed: Number.isInteger(state.seed) ? state.seed : 0,
    ops,
    view: {},
    ui: Object.keys(staff).length ? { staff } : {},
  };
  // F7/B6 extensions: backend 缺省 gaussian（不写 = 旧文件字节不变）；
  // initial 非“全真空”才写（语义按后端二分，见 initial.js）；
  // cutoff 非默认（全 10）才写，均匀写 int 否则 list。
  if (state.backend === "fock") outDoc.backend = "fock";
  if (state.backend === "bosonic") outDoc.backend = "bosonic";
  const initPayload = serializeInitial(state.backend, state.initial, nmode);
  if (initPayload !== undefined) outDoc.initial = initPayload;
  const v = state.view && typeof state.view === "object" ? state.view : {};
  outDoc.view = { wigner_mode: v.wigner_mode, lim: v.lim, n: v.n };
  if (Array.isArray(v.joint_modes) && v.joint_modes.length === 2) {
    outDoc.view.joint_modes = v.joint_modes;
  }
  // R8: plane 只在非缺省时写 —— 缺省 "single" 不写键，缺省场景字节不变
  // （test_lab_ui.py::test_default_scene_to_v1_byte_frozen 锁死该字符串）。
  if (typeof v.plane === "string" && v.plane !== "single") {
    outDoc.view.plane = v.plane;
  }
  if (state.backend === "fock" && Array.isArray(state.cutoffs)) {
    const cut = state.cutoffs.slice(0, nmode);
    if (cut.some((c) => c !== 10)) {
      outDoc.cutoff = cut.every((c) => c === cut[0]) ? cut[0] : cut;
    }
  }
  return outDoc;
}
