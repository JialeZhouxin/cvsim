/* Gaussian Lab L5 — staff (五线谱) editor view.
   Pure layout logic (staffLayout) is ESM-exported for node --test;
   DOM/DnD work lives only inside initStaff. */
"use strict";

import { OPS, clampParam, cellOccupied, isComplexArray, isRefObject, modeListOf, stateNmode, visibleParams } from "./ops.js";
import { parseParam } from "./network_params.js";

export const GATE_W = 72;   // px per x unit (gate cell width)
export const ROW_H = 44;    // px per lane
export const MODE_W = 132;  // px mode column

/** Pure: one mode row's label — index + true initial state (ADR-0014 D1(b)).
    gaussian has no `initial` field → always vacuum (definition). */
export function modeLabel(state, mode) {
  const init = Array.isArray(state.initial) ? state.initial[mode] : undefined;
  if (state.backend === "fock") {
    if (!Number.isInteger(init) || init === 0) return `mode ${mode} · 真空`;
    return `mode ${mode} · |${init}⟩`;
  }
  if (state.backend === "bosonic") {
    if (typeof init !== "string" || !init) return `mode ${mode} · 真空`;
    return `mode ${mode} · ${init}`;
  }
  return `mode ${mode} · 真空`; // gaussian：定义上恒真空
}

/** Pure: state → staff geometry. rows: one per mode (`label` = D1(b) text,
    not the raw initial value); gates: placed ops with the lane span they
    cross. `modeA`/`modeB` keep the JSON-given order (display contract);
    `top`/`span` are the real geometry and are computed over **every** mode
    the gate touches, so an all-mode gate (interferometer over m≥3) covers
    all its lanes instead of only the first two. A mode-less gate (arity
    "none") has no lanes to cross: it renders as a single-lane block on 0. */
export function staffLayout(state) {
  const nmode = stateNmode(state);
  const rows = Array.from({ length: nmode },
    (_, mode) => ({ mode, label: modeLabel(state, mode) }));
  const gates = [];
  for (const n of state.nodes) {
    const meta = OPS[n.op];
    if (!meta) continue;
    const ms = modeListOf(n);
    const two = ms.length > 1 || meta.kind === "two";
    const modeA = ms.length ? ms[0] : 0;
    const modeB = ms.length > 1 ? ms[1] : modeA;
    const top = ms.length ? Math.min(...ms) : 0;
    const span = ms.length ? Math.max(...ms) - top + 1 : 1;
    gates.push({ node: n, two, modeA, modeB, span, top, x: n.ui?.x ?? 0 });
  }
  return { rows, gates, nmode };
}

/** DOM wiring (browser only). api: {getState, onPlace, onCompletePlacing,
    onMove, onDelete, onDeleteMode, onParam, onPickSweep, onStatus}. */
export function initStaff(root, api) {
  let placing = null; // {op, modeA, x} — two-mode "pick second lane" state
  let hover = null;   // {mode, x, conflict} — drag-over preview cell
  let ghostEl = null; // preview ghost block during drag-over
  let dragPayload = null; // {kind:'op',op} | {kind:'move',id} — set on dragstart
                          // (dataTransfer.getData is empty during dragover in
                          // real browsers; read the closure instead)
  /* C3 R3: 上一次高亮的轨道。替代 `dragover` 里 `querySelectorAll` 全树查询
     （实测每次 dragover 1 次 querySelectorAll）。**耦合警告**：`render()` 会
     `root.replaceChildren()`，使本引用变为游离节点；故 `clearHover()` 必须把它
     置空，而 `render()` 开头已调 `clearHover()` —— 单点清理，三处调用方
     （render / dragleave / drop）自动都覆盖。 */
  let prevLane = null;

  /* C3 R1: 拖拽几何缓存。实测 dragover 每次读 2 次 getBoundingClientRect
     （root 一次取滚动带与坐标原点、grid 一次取列原点）。
     这里缓存 **grid 相对 root 内容区的偏移**（不含滚动）：
       gridOffsetLeft = gridRect.left - rootRect.left + root.scrollLeft
     该值等于"grid 在 root 可滚动内容里的偏移"，与 root 的滚动位置、窗口滚动、
     以及 root 的视口位置**都无关**，故拖拽中滚动**无需失效**
     （公式里每次都重新减去当前 root.scrollLeft，自动补偿）。
     仅在 dragstart 算一次；`render()` 会重建 grid 节点，但拖拽期间不 render
     （R5 已确认），故缓存生命周期 = 一次拖拽。 */
  let geom = null;

  function cacheGeom() {
    geom = null;
    const grid = root.querySelector(".staff__grid");
    if (!grid) return;
    const rr = root.getBoundingClientRect();
    const gr = grid.getBoundingClientRect();
    geom = {
      gridOffsetLeft: gr.left - rr.left + root.scrollLeft,
      gridOffsetTop: gr.top - rr.top + root.scrollTop,
    };
  }

  /* C3 R2: 自动滚动进 rAF（一帧最多滚一次）。实测 dragover 的频率是事件级
     （可达 60–120/s），而每次滚动都写 scrollTop = 一次布局失效。 */
  let scrollRaf = 0;
  let scrollDir = 0;

  function scheduleAutoScroll(dir) {
    scrollDir = dir;
    if (scrollRaf) return;
    scrollRaf = requestAnimationFrame(() => {
      scrollRaf = 0;
      if (scrollDir) root.scrollTop += scrollDir;
    });
  }

  function clearAutoScroll() {
    if (scrollRaf) { cancelAnimationFrame(scrollRaf); scrollRaf = 0; }
    scrollDir = 0;
  }

  function setDragPayload(p) {
    dragPayload = p;
    /* 单点：两个 dragstart（staff 内 gate 拖动 / editor 的托盘卡片）都经此处，
       故几何缓存的失效与建立都在这里，不会漏。 */
    if (p) cacheGeom();
    else geom = null;
  }

  function parseDrag(e) {
    // prefer the closure (reliable during dragover); fall back to getData
    if (dragPayload) return dragPayload;
    const data = e.dataTransfer.getData("text/plain") || "";
    if (data.startsWith("move:")) return { kind: "move", id: data.slice(5) };
    if (Object.hasOwn(OPS, data)) return { kind: "op", op: data };
    return null;
  }

  function clearHover() {
    hover = null;
    if (ghostEl) { ghostEl.remove(); ghostEl = null; }
    clearAutoScroll();
    /* 单点清理 prevLane —— 见其声明处的耦合说明 */
    if (prevLane) {
      prevLane.classList.remove("staff__lane--hover", "staff__lane--conflict");
      prevLane = null;
    }
  }

  function render() {
    closeCard();
    clearHover();
    const { rows, gates, nmode } = staffLayout(api.getState());
    const deletable = nmode > 1;
    root.replaceChildren();
    root.className = "staff";

    const grid = document.createElement("div");
    grid.className = "staff__grid";
    const maxX = gates.reduce((m, g) => Math.max(m, g.x), -1) + 1;
    /* L5.5: keep empty cells ahead of the last gate so drag-and-drop works
       beyond the current content (grid is the dragover target, not the staff) */
    grid.style.width = `${MODE_W + Math.max(10, maxX + 4) * GATE_W}px`;
    grid.style.height = `${nmode * ROW_H}px`;

    /* lanes (one per mode) */
    for (const r of rows) {
      const row = document.createElement("div");
      row.className = "staff__row";
      row.dataset.mode = String(r.mode);

      const modeCol = document.createElement("div");
      const armed = placing && r.mode === placing.modeA;
      modeCol.className = `staff__mode${armed ? " staff__mode--arm" : ""}`;
      const label = document.createElement("span");
      label.className = "staff__mode-label";
      label.textContent = r.label;
      const del = document.createElement("button");
      del.type = "button";
      del.className = "staff__mode-del";
      del.textContent = "×";
      del.disabled = !deletable;
      del.title = deletable ? "删除该模（连带删除其上的门）" : "至少保留一个模式";
      del.addEventListener("click", (e) => {
        e.stopPropagation();
        api.onDeleteMode(r.mode);
      });
      modeCol.append(label, del);
      row.appendChild(modeCol);

      const lane = document.createElement("div");
      lane.className = "staff__lane";
      lane.dataset.mode = String(r.mode);
      if (armed) lane.classList.add("staff__lane--arm");
      if (placing && r.mode !== placing.modeA) {
        const hint = document.createElement("span");
        hint.className = "staff__lane-hint";
        hint.textContent = "→ 点击";
        lane.appendChild(hint);
      }
      row.appendChild(lane);
      grid.appendChild(row);
    }

    /* gate blocks (absolute over lanes) */
    const gatesEl = document.createElement("div");
    gatesEl.className = "staff__gates";
    for (const g of gates) {
      const el = document.createElement("div");
      el.className = `gate gate--${g.two ? "two" : "single"}`;
      el.dataset.id = g.node.id;
      el.style.left = `${MODE_W + g.x * GATE_W}px`;
      el.style.top = `${g.top * ROW_H}px`;
      if (g.two) el.style.height = `${g.span * ROW_H}px`;
      const title = document.createElement("span");
      title.className = "gate__title";
      title.textContent = OPS[g.node.op].label;
      const del = document.createElement("button");
      del.type = "button";
      del.className = "gate__del";
      del.textContent = "×";
      del.addEventListener("click", (e) => {
        e.stopPropagation();
        api.onDelete(g.node.id);
      });
      el.append(title, del);
      el.addEventListener("click", () => openCard(g.node));
      el.draggable = true;
      el.addEventListener("dragstart", (e) => {
        api.onDragStart?.();
        e.dataTransfer.setData("text/plain", `move:${g.node.id}`);
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.dropEffect = "move";
        el.classList.add("is-dragging");
        /* 经 setDragPayload 单点：顺带建立几何缓存（C3 R1） */
        setDragPayload({ kind: "move", id: g.node.id });
      });
      el.addEventListener("dragend", () => {
        el.classList.remove("is-dragging");
        setDragPayload(null); // 顺带清几何缓存 + 取消挂起的自动滚动
        api.onDragEnd?.();
      });
      gatesEl.appendChild(el);
    }

    /* two-mode placing preview: translucent gate on the armed lane */
    if (placing) {
      const prev = document.createElement("div");
      prev.className = "gate gate--preview";
      prev.style.left = `${MODE_W + placing.x * GATE_W}px`;
      prev.style.top = `${placing.modeA * ROW_H}px`;
      prev.textContent = `${OPS[placing.op].label} ?`;
      gatesEl.appendChild(prev);
    }
    grid.appendChild(gatesEl);
    root.appendChild(grid);

    /* delegated events on the grid (gate blocks overlap lanes; closest(row)
       keeps drops/click working regardless of the actual target) */
    grid.addEventListener("dragover", (e) => {
      e.preventDefault();
      e.dataTransfer.dropEffect = e.dataTransfer.effectAllowed === "move" ? "move" : "copy";
      /* C3 R1: 只有这一次 getBoundingClientRect（root）。grid 的视口左边界由
         缓存的偏移 + 当前的 root 位置/滚动量推出：
           gridRect.left = rr.left - root.scrollLeft + geom.gridOffsetLeft
         故拖拽中即便自动滚动了，坐标依然正确（公式里每次都重新减去当前
         scrollLeft），无需让缓存失效。 */
      const rr = root.getBoundingClientRect();
      const gridLeft = geom
        ? rr.left - root.scrollLeft + geom.gridOffsetLeft
        : grid.getBoundingClientRect().left;
      /* 拖到 staff 上/下边缘自动滚动（Fitts's Law：远目标可达） */
      if (e.clientY < rr.top + 56) scheduleAutoScroll(-14);
      else if (e.clientY > rr.bottom - 56) scheduleAutoScroll(14);
      else clearAutoScroll();
      const rowEl = e.target.closest(".staff__row");
      if (!rowEl) return;
      const x = Math.max(0, Math.round((e.clientX - gridLeft - MODE_W) / GATE_W));
      const mode = Number(rowEl.dataset.mode);
      const drag = parseDrag(e);
      let op = null, moveId = null;
      if (drag?.kind === "move") moveId = drag.id;
      else if (drag?.kind === "op") op = drag.op;
      const nodes = api.getState().nodes;
      let conflict = false;
      if (moveId) {
        const n = nodes.find((y) => y.id === moveId);
        const meta = n && OPS[n.op];
        if (n && meta) {
          // every mode the gate touches must have a free cell at x (an
          // all-mode gate locks one cell per lane it spans)
          const cells = modeListOf(n).map((m) => [m, x]);
          conflict = cells.some(([m, cx]) => cellOccupied(nodes, m, cx, moveId));
        }
      } else if (op) {
        conflict = cellOccupied(nodes, mode, x);
      }
      const lane = rowEl.querySelector(".staff__lane");
      /* C3 R3: 只清上一次高亮的那条轨道（原为 querySelectorAll 全树查询） */
      if (prevLane && prevLane !== lane) {
        prevLane.classList.remove("staff__lane--hover", "staff__lane--conflict");
        prevLane = null;
      }
      const show = (moveId || op);
      if (!show) { clearHover(); return; }
      lane.classList.toggle("staff__lane--conflict", conflict);
      lane.classList.toggle("staff__lane--hover", !conflict);
      prevLane = lane;
      hover = { mode, x, conflict };
      if (!ghostEl) {
        ghostEl = document.createElement("div");
        ghostEl.className = "gate gate--ghost";
        grid.querySelector(".staff__gates").appendChild(ghostEl);
      }
      ghostEl.classList.toggle("gate--conflict", conflict);
      ghostEl.textContent = moveId ? "↔" : `${OPS[op].label} ?`;
      /* C3 R4: ghost 位移走 transform（原写 left/top → 每帧两次样式失效 +
         layout）。left/top 保持在 0，故 `.gate` 的 `margin-top: 6px` 仍照常
         参与盒位置（transform 是绘制后位移，不影响 margin 参与的计算），
         实测 rect 与改动前逐位一致。 */
      ghostEl.style.left = "0";
      ghostEl.style.top = "0";
      ghostEl.style.transform = `translate(${MODE_W + x * GATE_W + 6}px, ${mode * ROW_H}px)`;
    });
    grid.addEventListener("dragleave", (e) => {
      if (!grid.contains(e.relatedTarget)) clearHover();
    });
    grid.addEventListener("drop", (e) => {
      e.preventDefault();
      clearHover();
      const rowEl = e.target.closest(".staff__row");
      if (!rowEl) return;
      const mode = Number(rowEl.dataset.mode);
      const x = (e.clientX - grid.getBoundingClientRect().left - MODE_W) / GATE_W;
      const drag = parseDrag(e);
      if (drag?.kind === "move") {
        api.onMove(drag.id, x);
        return;
      }
      const op = drag?.kind === "op" ? drag.op : "";
      if (!Object.hasOwn(OPS, op) || OPS[op].palette === false) return;
      const meta = OPS[op];
      if (meta.kind === "two") {
        placing = { op, modeA: mode, x };
        render();
        api.onStatus(`选择第二个模式（当前 mode ${mode}）`, false);
        return;
      }
      api.onPlace(op, mode, x);
    });
    grid.addEventListener("click", (e) => {
      if (!placing) return;
      if (e.target.closest(".gate")) return;
      const rowEl = e.target.closest(".staff__row");
      if (!rowEl) return; // blank outside lanes = cancel
      const mode = Number(rowEl.dataset.mode);
      const res = api.onCompletePlacing(placing, mode);
      if (res && res.ok === false) {
        api.onStatus(res.reason, false);
      } else if (res && res.ok) {
        placing = null;
        render();
      }
    });
  }

  root.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      clearHover();
      if (placing) {
        placing = null;
        render();
        api.onStatus("已取消放置", true);
      }
      closeCard();
    }
  });
  root.tabIndex = -1;

  /* ── param card (click gate) ─────────────────── */
  let card = null;
  function closeCard() {
    if (card) { card.remove(); card = null; }
  }
  function openCard(node) {
    closeCard();
    const layout = staffLayout(api.getState());
    if (!OPS[node.op]) return;
    const g = layout.gates.find((x) => x.node.id === node.id);
    if (!g) return; // only gates have param cards (modes are plain labels)
    /* `node` 是门块 click 时捕获的快照，而 onParam 不做 render（拖滑块时重建
       DOM 会中断拖动）——闭包可比本次编辑旧，读 node.params 会把旋钮回退到
       旧值。参数一律读新鲜 layout 里按 id 查回的 node（按值不按引用）。 */
    node = g.node;
    const meta = OPS[node.op];
    const left = MODE_W + g.x * GATE_W;
    const top = g.top * ROW_H;
    card = document.createElement("div");
    card.className = "gate-card";
    card.style.left = `${Math.max(4, left - 74)}px`;
    card.style.top = `${Math.max(4, top - 62)}px`;
    card.addEventListener("click", (e) => e.stopPropagation());

    const head = document.createElement("div");
    head.className = "gate-card__head";
    // 显示真实跨度（top…top+span-1），不用 modeA/modeB —— 后者是 JSON 给定
    // 顺序，m≥3 的 all-mode 门（干涉仪）会漏掉尾部的模。
    const hi = g.top + g.span - 1;
    const modeInfo = g.two ? (hi > g.top ? `modes ${g.top}–${hi}` : `mode ${g.top}`) : `mode ${g.top}`;
    head.textContent = `${meta.label} · ${modeInfo}`;
    card.appendChild(head);

    const body = document.createElement("div");
    body.className = "gate-card__params";
    let any = false;
    /* 按 backend 过滤：fock 下 nbar（loss）不进 IR，画旋钮是
       死控件——不显示（visibleParams 单点在 ops.js，与 toV1Json 的 drop 表同源）。 */
    for (const [k, d] of Object.entries(visibleParams(node.op, api.getState().backend))) {
      if (d.advanced || d.string) continue; // nbar/nmode JSON-only; name id-managed (F7)
      any = true;
      const wrap = document.createElement("label");
      wrap.className = "param";
      const lab = document.createElement("span");
      lab.className = "param__name mono";
      lab.textContent = k;
      // P0/V01a + P3A/V01b: complex values get explicit real/imag inputs.
      if (isComplexArray(node.params[k])) {
        const pair = node.params[k];
        const reInput = document.createElement("input");
        reInput.type = "number";
        reInput.step = "any";
        reInput.className = "param__num mono param__complex-re";
        reInput.value = String(pair[0]);
        reInput.setAttribute("aria-label", `${k} re`);
        const imInput = document.createElement("input");
        imInput.type = "number";
        imInput.step = "any";
        imInput.className = "param__num mono param__complex-im";
        imInput.value = String(pair[1]);
        imInput.setAttribute("aria-label", `${k} im`);
        const err = document.createElement("span");
        err.className = "param__error hint";
        const apply = () => {
          const parsed = parseParam({ type: "complex", domain: { kind: "finite" } },
            { re: reInput.value, im: imInput.value });
          if (!parsed.ok) { err.textContent = parsed.error; return; }
          err.textContent = "";
          api.onComplexParam?.(node.id, k, parsed.value[0], parsed.value[1]);
        };
        reInput.addEventListener("change", apply);
        imInput.addEventListener("change", apply);
        wrap.append(lab, reInput, imInput, err);
        body.appendChild(wrap);
        continue;
      }
      // B6/P3A: only valid feedforward readout refs get ref/gain inputs.
      if (isRefObject(node.params[k])) {
        const o = node.params[k];
        const refInput = document.createElement("input");
        refInput.type = "text";
        refInput.className = "param__num mono param__ref";
        refInput.value = o.$ref ?? "";
        refInput.setAttribute("aria-label", `${k} ref`);
        const gainInput = document.createElement("input");
        gainInput.type = "text";
        gainInput.inputMode = "decimal";
        gainInput.className = "param__num mono param__gain";
        gainInput.value = o.gain === undefined ? "" : String(o.gain);
        gainInput.setAttribute("aria-label", `${k} gain`);
        const err = document.createElement("span");
        err.className = "param__error hint";
        const apply = () => {
          const ref = refInput.value.trim();
          if (!ref) { err.textContent = "引用名称不能为空"; return; }
          let gain;
          if (gainInput.value.trim() !== "") {
            const g = Number(gainInput.value);
            if (!Number.isFinite(g)) { err.textContent = "增益必须是有限数值"; return; }
            gain = g;
          } else if (o.gain !== undefined) {
            // Clearing the gain text keeps the existing gain instead of dropping it.
            gain = o.gain;
            gainInput.value = String(o.gain);
          }
          err.textContent = "";
          api.onRefParam?.(node.id, k, ref, gain);
        };
        refInput.addEventListener("change", apply);
        gainInput.addEventListener("change", apply);
        wrap.append(lab, refInput, gainInput, err);
        body.appendChild(wrap);
        continue;
      }
      if (node.params[k] && typeof node.params[k] === "object") {
        const badge = document.createElement("span");
        badge.className = "param__name mono gate-card__feed";
        badge.textContent = `${JSON.stringify(node.params[k])}（JSON 编辑）`;
        wrap.append(lab, badge);
        body.appendChild(wrap);
        continue;
      }
      const range = document.createElement("input");
      range.type = "range";
      range.min = d.min;
      range.max = d.max;
      range.step = d.step;
      range.value = node.params[k];
      const num = document.createElement("input");
      num.type = "number";
      num.className = "param__num mono";
      num.min = d.min;
      num.max = d.max;
      num.step = "any";
      num.value = node.params[k];
      const err = document.createElement("span");
      err.className = "param__error hint";
      const push = (v) => {
        // 夹紧单点在 ops.js（updateParam 同一函数）：手输越界值时控件显示
        // 必须与写回 state 的值一致；number 超 min/max 时浏览器不自行夹紧。
        const c = clampParam(node.op, k, v);
        if (c === null) {
          err.textContent = String(v).trim() === "" ? "不能为空" : "数值非法";
          return;
        }
        err.textContent = "";
        // 双控件同步：range 拖动 → num 回写；num 手输 → range 回写。
        range.value = c;
        num.value = c;
        api.onParam(node.id, k, c);
      };
      range.addEventListener("input", () => push(range.value));
      num.addEventListener("change", () => push(num.value));
      wrap.append(lab, range, num, err);
      body.appendChild(wrap);
    }
    if (!any) {
      const none = document.createElement("p");
      none.className = "gate-card__none";
      none.textContent = "无参数（该操作无旋钮；advanced 参数走 JSON）";
      body.appendChild(none);
    }
    card.appendChild(body);
    root.appendChild(card);

    if (Object.values(meta.params).some((d) => Array.isArray(d.sweep))) {
      api.onPickSweep(node.id);
    }
  }

  /* blank click closes the card */
  root.addEventListener("click", (e) => {
    if (e.target.closest(".gate-card") || e.target.closest(".gate") || e.target.closest(".staff__mode")) return;
    closeCard();
  });

  /** 轻量标签同步：只改模行标签文本，不重建 staff 树、不动 DOM 结构。
      fock 下 modeLabel 把 state.initial 的光子数渲进标签（`mode m · |n⟩`），
      而 clampInitial 会把 initial 夹到 cutoff-1 —— 故拖 cutoff / 改初始态这条
      路径**必须**补标签，否则屏幕停在旧值。
      行数不符 = 结构已变（增删模），返回 false 让调用方走完整 render()。 */
  function syncLabels() {
    const { rows } = staffLayout(api.getState());
    const labels = root.querySelectorAll(".staff__row .staff__mode-label");
    if (labels.length !== rows.length) return false;
    for (let i = 0; i < rows.length; i++) {
      const row = labels[i].closest(".staff__row");
      if (!row || row.dataset.mode !== String(rows[i].mode)) return false;
      if (labels[i].textContent !== rows[i].label) labels[i].textContent = rows[i].label;
    }
    return true;
  }

  return { render, syncLabels, isPlacing: () => placing !== null, setDragPayload };
}
