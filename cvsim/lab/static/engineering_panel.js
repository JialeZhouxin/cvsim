/* P5 C2 — engineering readout panel (detector/delay config, preview, waveforms).
   DOM wiring only; pure state and waveform transforms live in sibling modules. */
"use strict";

import {
  acceptBranchResult,
  acceptPreview,
  capabilityRows,
  configFromProject,
  configToProject,
  createEngineeringView,
  defaultEngineeringConfig,
  delaySummary,
  describeEngineeringView,
  deviceOptions,
  effectiveEngineeringConfig,
  engineeringDiagnostics,
  gateActions,
  hasActiveSignalGraph,
  HzToMHz,
  mToNm,
  MHzToHz,
  mWToW,
  nmToM,
  nsToS,
  patchDelay,
  patchLo,
  patchAdc,
  patchReceiver,
  patchStorage,
  redoConfig,
  receiverFormValues,
  selectDevice,
  setPreviewError,
  signalGraphFromProject,
  sToNs,
  undoConfig,
  updateConfig,
  updateWorkspace,
  wToMW,
} from "./engineering_state.js";
import { initAnalysisPanel } from "./analysis_panel.js";
import {
  buildWaveformView,
  formatSubslotTimingSummary,
  pathFromSegments,
  posteriorBasis,
  summarizeSubslotTiming,
  waveformSummary,
} from "./engineering_waveform.js";

function numberOrNull(raw) {
  const text = String(raw ?? "").trim();
  if (!text) return null;
  const value = Number(text);
  return Number.isFinite(value) ? value : null;
}

function errorText(result) {
  const detail = result?.body?.detail;
  if (detail && typeof detail === "object") {
    const diags = Array.isArray(detail.diagnostics) && detail.diagnostics.length
      ? `（${detail.diagnostics.map((d) => d.message || d.code).join("；")}）`
      : "";
    return `${detail.code || "error"}：${detail.message || JSON.stringify(detail)}${diags}`;
  }
  if (typeof detail === "string") return detail;
  return `HTTP ${result?.status ?? "?"}`;
}

export function initEngineeringPanel({
  root,
  panel,
  h,
  getDesign,
  getSettings,
  experimentPanel = null,
  onLocateInstance = null,
}) {
  if (!root || !panel) return null;
  const el = (id) => root.querySelector(`#${id}`);
  let view = createEngineeringView(getDesign());
  let seq = 0;
  let previewTimer = null;
  let refreshTimer = null;
  let noticeText = "";
  let analysisPanel = null;
  let signalPanelRef = null;
  const viewListeners = new Set();
  const notifyView = () => {
    for (const listener of [...viewListeners]) {
      try { listener(view); } catch { /* keep the main panel alive */ }
    }
  };

  const api = experimentPanel?._api || (async (method, path, body) => {
    const init = { method, headers: {} };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    try {
      const resp = await fetch(path, init);
      let payload = null;
      try { payload = await resp.json(); } catch { payload = null; }
      return { ok: resp.ok, status: resp.status, body: payload };
    } catch (err) {
      return { ok: false, status: 0, body: { detail: { code: "network_error", message: String(err?.message || err) } } };
    }
  });

  const notice = (text, kind = "") => {
    noticeText = text || "";
    const node = el("eng-notice");
    if (!node) return;
    node.textContent = noticeText;
    node.className = `status exp-notice${kind ? ` status--${kind}` : ""}`;
  };

  const field = (label, input) => h("label", { class: "field exp-field" },
    h("span", { class: "field__label" }, label), input);

  const input = (id, type = "text", extra = {}) =>
    h("input", { id, class: "input mono", type, ...extra });

  function buildLayout() {
    root.replaceChildren();
    const deviceSelect = h("select", { id: "eng-device-select", class: "select mono" });
    const delayNominal = input("eng-delay-nominal", "text", { readOnly: true });
    const delayDeviation = input("eng-delay-deviation-ns", "text", { value: "0" });
    const delayTotal = input("eng-delay-total-ns", "text", { readOnly: true });
    const delaySource = h("span", { id: "eng-delay-source", class: "hint small" }, "");
    const delaySection = h("div", { id: "eng-delay-section", class: "exp-section exp-grid" },
      h("h3", { class: "section-title" }, "延时线"),
      h("div", { class: "exp-row" },
        field("名义槽数", delayNominal),
        field("带符号偏差 (ns)", delayDeviation),
        field("总时延 (ns)", delayTotal),
      ),
      delaySource,
    );

    const loPower = input("eng-lo-power-mw", "text", { value: "1" });
    const loWavelength = input("eng-lo-wavelength-nm", "text", { value: "1550" });
    const loPhase = input("eng-lo-phase", "text", { value: "0" });
    const loMatched = h("input", { id: "eng-lo-matched", type: "checkbox", checked: true });
    const loSection = h("div", { class: "exp-section" },
      h("h3", { class: "section-title" }, "共享本振（只定义一次）"),
      h("div", { class: "exp-row" },
        field("功率 (mW)", loPower),
        field("波长 (nm)", loWavelength),
        field("相位 (rad)", loPhase),
        h("label", { class: "field exp-field" }, h("span", { class: "field__label" }, "匹配声明"),
          h("span", {}, loMatched, " matched")),
      ),
    );

    const bsT = input("eng-bs-t", "text", { value: "0.5" });
    const bsPhi = input("eng-bs-phi", "text", { value: "0" });
    const bsOrder = h("select", { id: "eng-bs-order", class: "select mono" },
      h("option", { value: "signal_to_diff" }, "signal_to_diff"),
      h("option", { value: "signal_to_sum" }, "signal_to_sum"),
    );
    const pdMinusR = input("eng-pd-minus-r", "text", { value: "1" });
    const pdPlusR = input("eng-pd-plus-r", "text", { value: "1" });
    const pdMinusPol = h("select", { id: "eng-pd-minus-pol", class: "select mono" },
      h("option", { value: "1" }, "+1"), h("option", { value: "-1" }, "-1"));
    const pdPlusPol = h("select", { id: "eng-pd-plus-pol", class: "select mono" },
      h("option", { value: "1" }, "+1"), h("option", { value: "-1" }, "-1"));
    const tia = input("eng-tia-ohm", "text", { value: "1000" });
    const bandwidth = input("eng-bandwidth-mhz", "text", { value: "100" });
    const unit = h("select", { id: "eng-unit", class: "select mono" },
      h("option", { value: "normalized_quadrature" }, "normalized_quadrature"),
      h("option", { value: "A" }, "A · 光电流"),
      h("option", { value: "V" }, "V · 电压/波形"),
    );
    const referencePlane = h("select", { id: "eng-reference-plane", class: "select mono" },
      h("option", { value: "optical_input" }, "optical_input"),
      h("option", { value: "pd_output" }, "pd_output"),
      h("option", { value: "adc_input" }, "adc_input"),
    );
    const calValue = input("eng-cal-value", "text", { value: "0.95" });
    const calIncluded = h("input", { id: "eng-cal-included", type: "checkbox" });
    const calBalanced = h("input", { id: "eng-cal-balanced", type: "checkbox", checked: true });
    const adcEnabled = h("input", { id: "eng-adc-enabled", type: "checkbox" });
    const adcBits = input("eng-adc-bits", "text", { value: "12" });
    const adcVmin = input("eng-adc-vmin", "text", { value: "-1" });
    const adcVmax = input("eng-adc-vmax", "text", { value: "1" });
    const adcSaturation = h("input", { id: "eng-adc-saturation", type: "checkbox", checked: true });
    const receiverSection = h("div", { id: "eng-receiver-section", class: "exp-section" },
      h("h3", { class: "section-title" }, "零差接收链"),
      h("div", { class: "exp-grid" },
        h("div", {},
          h("div", { class: "exp-row" },
            field("分束比 T", bsT), field("相位 phi", bsPhi), field("端口顺序", bsOrder)),
          h("div", { class: "exp-row" },
            field("PD− 响应度 (A/W)", pdMinusR), field("PD− 极性", pdMinusPol),
            field("PD+ 响应度 (A/W)", pdPlusR), field("PD+ 极性", pdPlusPol)),
          h("div", { class: "exp-row" },
            field("跨阻 (Ω)", tia), field("带宽 (MHz)", bandwidth),
            field("输出单位", unit), field("参考面", referencePlane)),
        ),
        h("div", {},
          h("div", { class: "exp-row" },
            field("效率标定值", calValue),
            h("label", { class: "field exp-field" }, h("span", { class: "field__label" }, "已计入光路"),
              h("span", {}, calIncluded, " already_included")),
            h("label", { class: "field exp-field" }, h("span", { class: "field__label" }, "假定额定平衡"),
              h("span", {}, calBalanced, " assumed_balanced")),
          ),
          h("div", { class: "exp-row" },
            h("label", { class: "field exp-field" }, h("span", { class: "field__label" }, "ADC 启用"),
              h("span", {}, adcEnabled, " quantized")),
            field("位数", adcBits), field("Vmin", adcVmin), field("Vmax", adcVmax),
            h("label", { class: "field exp-field" }, h("span", { class: "field__label" }, "饱和钳位"),
              h("span", {}, adcSaturation, " saturation")),
          ),
        ),
      ),
    );

    const retainWaveforms = h("input", { id: "eng-retain-waveforms", type: "checkbox" });
    const subslotEnabled = h("input", { id: "eng-subslot-enabled", type: "checkbox" });
    const subslotMaxSegs = input("eng-subslot-max-segments", "text", { value: "16" });
    const jointNoiseInput = h("textarea", {
      id: "eng-joint-noise-json",
      class: "input mono small",
      rows: "2",
      placeholder: "[] （可选：joint_noise 源数组 JSON）",
    });
    const storageSection = h("div", { class: "exp-section" },
      h("h3", { class: "section-title" }, "交付与归档"),
      h("div", { class: "exp-row" },
        h("label", { class: "field exp-field" }, h("span", { class: "field__label" }, "显式保留波形"),
          h("span", {}, retainWaveforms, " retain_waveforms")),
        field("槽周期 (ns)", input("eng-period-ns", "text", { readOnly: true })),
        field("窗口", input("eng-window-summary", "text", { readOnly: true })),
      ),
      h("div", { class: "exp-row", id: "eng-p9-config-row" },
        h("label", { class: "field exp-field" }, h("span", { class: "field__label" }, "槽内执行（P9 可选）"),
          h("span", {}, subslotEnabled, " subslot.enabled")),
        field("最大分段数", subslotMaxSegs),
        field("共享联合噪声（JSON）", jointNoiseInput),
      ),
    );

    const btn = (id, text, cls = "btn btn--ghost btn--small") =>
      h("button", { id, type: "button", class: cls }, text);
    const fileInput = h("input", {
      id: "eng-load-input", type: "file", accept: ".json,application/json", class: "sr-only",
    });
    const actions = h("div", { class: "exp-section" },
      h("h3", { class: "section-title" }, "工程配置与实验"),
      h("div", { class: "exp-row" },
        btn("eng-validate-btn", "校验工程配置"),
        btn("eng-create-btn", "创建工程实验", "btn btn--primary btn--small"),
        btn("eng-undo-btn", "撤销配置"),
        btn("eng-redo-btn", "重做配置"),
        btn("eng-save-btn", "保存工程 JSON"),
        h("label", { class: "btn btn--ghost btn--small", for: "eng-load-input" }, "打开工程文件", fileInput),
      ),
      h("div", { class: "exp-row" },
        btn("eng-run-btn", "运行工程实验", "btn btn--primary btn--small"),
        btn("eng-step-btn", "单槽"),
        btn("eng-pause-btn", "暂停"),
        btn("eng-resume-btn", "恢复"),
        btn("eng-export-json-btn", "导出工程 JSON"),
        btn("eng-export-csv-btn", "导出工程 CSV"),
      ),
      h("div", { id: "eng-status", class: "exp-detail mono small" }, "尚未校验"),
      h("div", { id: "eng-notice", class: "status exp-notice", role: "status", "aria-live": "polite" }),
    );

    const info = h("div", { class: "exp-section exp-grid" },
      h("div", {},
        h("h3", { class: "section-title" }, "模型与能力"),
        h("div", { id: "eng-model", class: "exp-detail mono small" }, "未检查"),
        h("div", { id: "eng-source", class: "hint small" }, ""),
        h("div", { id: "eng-domain", class: "hint small" }, ""),
        h("div", { id: "eng-review", class: "diagnostics small" }),
        h("div", { id: "eng-missing", class: "diagnostics small" }),
        h("div", { id: "eng-capabilities", class: "exp-detail small" }),
        h("div", { id: "eng-budget", class: "hint small" }, ""),
      ),
      h("div", {},
        h("h3", { class: "section-title" }, "结果对比与后验"),
        h("div", { id: "eng-compare", class: "exp-detail mono small" }, "尚无工程结果"),
        h("div", { id: "eng-posterior", class: "exp-detail mono small" }, "后验：未配置"),
        h("div", { id: "eng-subslot-timing", class: "exp-detail mono small" }, "槽内时序：未启用"),
        h("div", { id: "eng-waveform-summary", class: "hint small" }, "无波形"),
        h("div", { id: "eng-labels", class: "diagnostics small" }),
        h("div", { id: "eng-windows", class: "exp-detail mono small" }),
      ),
    );

    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("id", "eng-waveform");
    svg.setAttribute("class", "eng-waveform");
    svg.setAttribute("viewBox", "0 0 720 180");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "工程接收链波形");
    const waveSection = h("div", { class: "exp-section" },
      h("h3", { class: "section-title" }, "波形（共享物理横轴）"),
      h("div", { class: "table-wrap" }, svg),
      h("div", { id: "eng-codes", class: "exp-detail mono small" }),
    );

    const analysisRoot = h("div", { id: "eng-analysis" });
    root.append(deviceSelect, delaySection, loSection, receiverSection, storageSection, actions, info, waveSection, analysisRoot);
    analysisPanel = initAnalysisPanel({
      root: analysisRoot,
      h,
      api,
      getContext: () => {
        const state = currentBranchState();
        const branches = Object.values(state?.view?.branches || {})
          .map((item) => item.branch)
          .filter(Boolean);
        // Expanded receiver chains leave config.receivers for the mixer's physical leaf.
        const detectorSet = new Set(Object.keys(view.config?.receivers || {}));
        for (const dev of view.signalGraph?.devices || []) {
          if (dev?.kind === "mixer_beamsplitter" && dev.physical_ref) {
            detectorSet.add(String(dev.physical_ref));
          }
        }
        return {
          experimentId: state?.experimentId || null,
          branch: state?.branch?.branch || null,
          commitId: state?.branch?.commit_id || null,
          version: state?.branch?.version ?? null,
          cursor: state?.branch?.cursor || state?.branch?.status?.cursor || null,
          branches,
          setting: "default",
          repeat: 0,
          periodS: Number(view.config?.time_base?.slot_period_s ?? getDesign()?.network?.clock_period_s ?? 40e-9),
          detectors: [...detectorSet],
        };
      },
      download: downloadBlob,
      recompute: (ctx) => {
        const state = currentBranchState();
        const connected = Boolean(
          (ctx?.experimentId || state?.experimentId)
          && (ctx?.branch || state?.branch?.branch || state?.branch?.branch_id),
        );
        const detectors = Array.isArray(ctx?.detectors)
          ? ctx.detectors
          : Object.keys(view.config?.receivers || {});
        return {
          connected: true,
          enabled: connected && detectors.length > 0,
          reason: connected ? "请先选择探测器与有效槽范围" : "请先创建或打开已提交的持久实验分支",
        };
      },
      onOpenBranch: async (child) => {
        if (!experimentPanel?.selectBranch || !child) return;
        if (experimentPanel.refresh) await experimentPanel.refresh(false);
        await experimentPanel.selectBranch(child.branch_id);
        notice(`已切换到子分支 ${child.branch}`, "ok");
        await refreshExperimentResults();
      },
      onOpenExperiment: async (child) => {
        if (!experimentPanel?.selectExperiment || !child?.new_experiment_id) return;
        if (experimentPanel.refresh) await experimentPanel.refresh(false);
        await experimentPanel.selectExperiment(child.new_experiment_id);
        notice(`已切换到新实验 ${child.new_experiment_id}`, "ok");
        await refreshExperimentResults();
      },
      onLocateInstruction: (info) => {
        const target = info?.target?.instance
          || info?.instruction?.target_instance
          || info?.instruction?.physical_leaf
          || null;
        if (target && typeof onLocateInstance === "function") onLocateInstance(target);
        const deviceId = info?.target?.target_device
          || info?.instruction?.target_device
          || info?.target?.controller_device
          || info?.instruction?.controller_device
          || null;
        if (deviceId) signalPanelRef?.locateDevice?.(deviceId);
      },
    });
    // The experiment panel switches branches without notifying this panel;
    // sync analysis options before the periodic refresh can race the switch.
    document.addEventListener("change", (ev) => {
      if (ev?.target?.id !== "branch-select") return;
      analysisPanel?.syncContext?.();
      refreshExperimentResults().catch(() => {});
    });

    deviceSelect.addEventListener("change", () => {
      view = selectDevice(view, deviceSelect.value);
      render();
    });
    const bindConfig = (node, updater, event = "change") => {
      node.addEventListener(event, () => {
        try {
          view = updateConfig(view, updater(view.config));
          render();
          schedulePreview();
        } catch (err) {
          notice(String(err.message || err), "error");
        }
      });
    };
    bindConfig(delayDeviation, (cfg) => {
      const selected = view.selectedId;
      const value = numberOrNull(delayDeviation.value);
      if (value === null) throw new Error("偏差需要有限实数");
      return patchDelay(cfg, selected, { deviation_s: nsToS(value) });
    });
    bindConfig(loPower, (cfg) => {
      const v = numberOrNull(loPower.value);
      if (v === null) throw new Error("本振功率需要有限实数");
      return patchLo(cfg, { power_w: mWToW(v) });
    });
    bindConfig(loWavelength, (cfg) => {
      const v = numberOrNull(loWavelength.value);
      if (v === null) throw new Error("波长需要有限实数");
      return patchLo(cfg, { wavelength_m: nmToM(v) });
    });
    bindConfig(loPhase, (cfg) => {
      const v = numberOrNull(loPhase.value);
      if (v === null) throw new Error("相位需要有限实数");
      return patchLo(cfg, { phase: v });
    });
    loMatched.addEventListener("change", () => {
      view = updateConfig(view, patchLo(view.config, { matched: loMatched.checked }));
      render(); schedulePreview();
    });
    const receiverPatch = (mutator) => (cfg) => mutator(cfg, view.selectedId);
    bindConfig(bsT, receiverPatch((cfg, id) => patchReceiver(cfg, id, { beam_splitter: { T: Number(bsT.value) } })));
    bindConfig(bsPhi, receiverPatch((cfg, id) => patchReceiver(cfg, id, { beam_splitter: { phi: Number(bsPhi.value) } })));
    bindConfig(bsOrder, receiverPatch((cfg, id) => patchReceiver(cfg, id, { beam_splitter: { port_order: bsOrder.value } })));
    bindConfig(pdMinusR, receiverPatch((cfg, id) => patchReceiver(cfg, id, { pd_minus: { responsivity_a_per_w: Number(pdMinusR.value) } })));
    bindConfig(pdPlusR, receiverPatch((cfg, id) => patchReceiver(cfg, id, { pd_plus: { responsivity_a_per_w: Number(pdPlusR.value) } })));
    bindConfig(pdMinusPol, receiverPatch((cfg, id) => patchReceiver(cfg, id, { pd_minus: { polarity: Number(pdMinusPol.value) } })));
    bindConfig(pdPlusPol, receiverPatch((cfg, id) => patchReceiver(cfg, id, { pd_plus: { polarity: Number(pdPlusPol.value) } })));
    bindConfig(tia, receiverPatch((cfg, id) => patchReceiver(cfg, id, { electronic: { transimpedance_ohm: Number(tia.value) } })));
    bindConfig(bandwidth, receiverPatch((cfg, id) => patchReceiver(cfg, id, { electronic: { bandwidth_hz: MHzToHz(Number(bandwidth.value)) } })));
    bindConfig(unit, receiverPatch((cfg, id) => patchReceiver(cfg, id, { unit: unit.value })));
    bindConfig(referencePlane, receiverPatch((cfg, id) => patchReceiver(cfg, id, { reference_plane: referencePlane.value })));
    bindConfig(calValue, receiverPatch((cfg, id) => patchReceiver(cfg, id, { efficiency: { value: Number(calValue.value) } })));
    calIncluded.addEventListener("change", () => {
      const selected = view.selectedId;
      view = updateConfig(view, patchReceiver(view.config, selected, {
        efficiency: { already_included_in_optical_path: calIncluded.checked },
      }));
      render(); schedulePreview();
    });
    calBalanced.addEventListener("change", () => {
      const selected = view.selectedId;
      view = updateConfig(view, patchReceiver(view.config, selected, {
        efficiency: { assumed_balanced: calBalanced.checked },
      }));
      render(); schedulePreview();
    });
    adcEnabled.addEventListener("change", () => {
      const selected = view.selectedId;
      const adc = adcEnabled.checked
        ? {
            bits: Math.trunc(Number(adcBits.value)),
            vmin: Number(adcVmin.value),
            vmax: Number(adcVmax.value),
            saturation: adcSaturation.checked,
            encoding: "synthetic_equal_width",
            source: "synthetic",
          }
        : null;
      view = updateConfig(view, patchAdc(view.config, selected, adc));
      render(); schedulePreview();
    });
    retainWaveforms.addEventListener("change", () => {
      view = updateConfig(view, patchStorage(view.config, { retain_waveforms: retainWaveforms.checked }));
      render(); schedulePreview();
    });
    const applySubslotCfg = () => {
      const next = JSON.parse(JSON.stringify(view.config || {}));
      if (subslotEnabled.checked) {
        const parsedMax = Number(subslotMaxSegs.value);
        next.subslot = {
          enabled: true,
          max_segments: Number.isFinite(parsedMax) && parsedMax >= 2 ? Math.trunc(parsedMax) : 16,
        };
      } else {
        delete next.subslot;
      }
      view = updateConfig(view, next);
      render(); schedulePreview();
    };
    subslotEnabled.addEventListener("change", applySubslotCfg);
    subslotMaxSegs.addEventListener("change", applySubslotCfg);
    jointNoiseInput.addEventListener("change", () => {
      const text = String(jointNoiseInput.value || "").trim();
      const next = JSON.parse(JSON.stringify(view.config || {}));
      if (!text) {
        delete next.joint_noise;
        view = updateConfig(view, next);
        render(); schedulePreview();
        return;
      }
      try {
        const parsed = JSON.parse(text);
        if (!Array.isArray(parsed)) throw new Error("joint_noise 必须是数组");
        if (parsed.length) next.joint_noise = parsed;
        else delete next.joint_noise;
        view = updateConfig(view, next);
        render(); schedulePreview();
      } catch (err) {
        notice(`joint_noise JSON 无效：${err?.message || err}`, "error");
      }
    });

    el("eng-validate-btn").addEventListener("click", () => validateNow(true));
    el("eng-create-btn").addEventListener("click", onCreate);
    el("eng-run-btn").addEventListener("click", () => runCommand("run"));
    el("eng-step-btn").addEventListener("click", () => runCommand("step_slot"));
    el("eng-pause-btn").addEventListener("click", () => runCommand("pause"));
    el("eng-resume-btn").addEventListener("click", () => runCommand("run"));
    el("eng-undo-btn").addEventListener("click", () => doUndo());
    el("eng-redo-btn").addEventListener("click", () => doRedo());
    el("eng-save-btn").addEventListener("click", onSave);
    el("eng-load-input").addEventListener("change", onLoadFile);
    el("eng-export-json-btn").addEventListener("click", () => exportCurrent("json"));
    el("eng-export-csv-btn").addEventListener("click", () => exportCurrent("csv"));
  }

  function doUndo() {
    view = undoConfig(view);
    view = { ...view, activeToken: null };
    render();
    schedulePreview();
    notifyView();
  }

  function doRedo() {
    view = redoConfig(view);
    view = { ...view, activeToken: null };
    render();
    schedulePreview();
    notifyView();
  }

  function applyWorkspace(patch = {}, { pushHistory = true } = {}) {
    view = updateWorkspace(view, patch, { pushHistory });
    view = { ...view, activeToken: null, lastExperiment: null, lastBranch: null };
    render();
    schedulePreview();
    notifyView();
    return view;
  }

  function syncControls() {
    const design = getDesign();
    const devices = [...design.network.instances].filter((inst) => inst && (inst.kind === "delay" || inst.kind === "homodyne"));
    const select = el("eng-device-select");
    if (!select) return;
    const previous = view.selectedId;
    select.replaceChildren();
    for (const inst of devices) {
      select.append(h("option", { value: inst.id },
        `${inst.id} · ${inst.kind === "delay" ? "延时线" : "零差接收链"}`));
    }
    if (!devices.some((inst) => inst.id === view.selectedId)) {
      view = selectDevice(view, devices[0]?.id || null);
    }
    select.value = view.selectedId || "";
    select.disabled = devices.length === 0;
    const selectedInst = devices.find((inst) => inst.id === view.selectedId);
    const isDelay = selectedInst?.kind === "delay";
    el("eng-delay-section").hidden = !isDelay;
    el("eng-receiver-section").hidden = isDelay || !selectedInst;
    if (isDelay) {
      const summary = delaySummary(view.config, view.selectedId, design);
      el("eng-delay-nominal").value = summary ? String(summary.nominal_slots) : "";
      el("eng-delay-deviation-ns").value = summary ? String(Number(summary.deviation_ns.toFixed(9))) : "";
      el("eng-delay-total-ns").value = summary ? String(Number(summary.total_ns.toFixed(9))) : "";
      el("eng-delay-source").textContent = summary
        ? `来源 ${summary.source} · 参考面 ${summary.reference_plane}${summary.unsupported_reason ? " · " + summary.unsupported_reason : ""}`
        : "未选择延时线";
    } else if (selectedInst) {
      const values = receiverFormValues(view.config, view.selectedId, design);
      if (values) {
        el("eng-bs-t").value = String(values.bs_t);
        el("eng-bs-phi").value = String(values.bs_phi);
        el("eng-bs-order").value = values.bs_port_order;
        el("eng-pd-minus-r").value = values.pd_minus_r === null ? "" : String(values.pd_minus_r);
        el("eng-pd-plus-r").value = values.pd_plus_r === null ? "" : String(values.pd_plus_r);
        el("eng-pd-minus-pol").value = String(values.pd_minus_polarity);
        el("eng-pd-plus-pol").value = String(values.pd_plus_polarity);
        el("eng-tia-ohm").value = values.tia_ohm === null ? "" : String(values.tia_ohm);
        el("eng-bandwidth-mhz").value = values.bandwidth_mhz === null ? "" : String(Number(values.bandwidth_mhz.toFixed(6)));
        el("eng-unit").value = values.unit;
        el("eng-reference-plane").value = values.reference_plane;
        el("eng-cal-value").value = values.efficiency_value === null ? "" : String(values.efficiency_value);
        el("eng-cal-included").checked = values.efficiency_already_included;
        el("eng-cal-balanced").checked = values.efficiency_assumed_balanced;
        el("eng-adc-enabled").checked = values.adc_enabled;
        el("eng-adc-bits").value = String(values.adc_bits);
        el("eng-adc-vmin").value = String(values.adc_vmin);
        el("eng-adc-vmax").value = String(values.adc_vmax);
        el("eng-adc-saturation").checked = values.adc_saturation;
      }
    }
    el("eng-lo-power-mw").value = String(wToMW(view.config.lo?.power_w ?? 0));
    el("eng-lo-wavelength-nm").value = view.config.lo?.wavelength_m != null
      ? String(Number(mToNm(view.config.lo.wavelength_m).toFixed(6))) : "";
    el("eng-lo-phase").value = String(view.config.lo?.phase ?? 0);
    el("eng-lo-matched").checked = view.config.lo?.matched !== false;
    el("eng-retain-waveforms").checked = Boolean(view.config.storage?.retain_waveforms);
    const subCfg = view.config.subslot;
    el("eng-subslot-enabled").checked = Boolean(subCfg?.enabled);
    el("eng-subslot-max-segments").value = String(subCfg?.max_segments ?? 16);
    const jnCfg = view.config.joint_noise;
    const jnNode = el("eng-joint-noise-json");
    if (jnNode && document.activeElement !== jnNode) {
      jnNode.value = Array.isArray(jnCfg) && jnCfg.length ? JSON.stringify(jnCfg) : "";
    }
    el("eng-period-ns").value = String(Number(sToNs(view.config.time_base?.slot_period_s ?? 40e-9).toFixed(6)));
    const windows = view.config.windows || [];
    el("eng-window-summary").value = windows.map((w) => `${w.name}[${sToNs(w.start_s)}..${sToNs(w.stop_s)}ns]`).join(", ");
    el("eng-undo-btn").disabled = view.history.length === 0;
    el("eng-redo-btn").disabled = view.redoStack.length === 0;
  }

  function renderPreview() {
    if (!el("eng-status")) return;
    const desc = describeEngineeringView(view);
    const gate = gateActions(view);
    const status = desc.canRun
      ? "校验通过：可创建/运行工程实验"
      : view.validationState === "validating"
        ? "正在校验工程配置…"
        : view.previewError
          ? `校验失败：${view.previewError.message || view.previewError.code}`
          : desc.review.length
            ? `待复核：${desc.review.join("；")}`
            : desc.missing.length
              ? `缺少材料：${desc.missing.join("；")}`
              : "尚未校验";
    el("eng-status").textContent = `${status} · 模型 ${desc.model} · 指纹 ${desc.fingerprint || "无"}`;
    el("eng-model").textContent = desc.model;
    el("eng-source").textContent = `参数来源：${desc.source}`;
    el("eng-domain").textContent = `适用域/假设：${desc.domain}`;
    el("eng-review").textContent = desc.review.length ? `待复核原因：${desc.review.join("；")}` : "待复核原因：无";
    el("eng-missing").textContent = desc.missing.length ? `缺失项：${desc.missing.join("；")}` : "缺失项：无";
    el("eng-capabilities").replaceChildren();
    for (const row of capabilityRows(desc.capabilities)) {
      el("eng-capabilities").append(h("p", {
        class: row.available ? "mono small" : "notice notice--warn small",
        "data-capability": row.name,
        "data-available": String(row.available),
      }, `${row.name}：${row.label}（${row.reason}）`));
    }
    el("eng-budget").textContent = desc.budget
      ? `预算估计 ${desc.budget.total_bytes ?? "-"} B · 分块 ${desc.budget.chunk_slots ?? 1} 槽 · 归档 ${desc.budget.archive_bytes ?? 0} B · 预算 ${desc.budget.budget_bytes ?? "-"} B`
      : "";
    el("eng-create-btn").disabled = !gate.canCreate;
    el("eng-run-btn").disabled = !gate.canRun || !experimentPanel;
    el("eng-create-btn").title = gate.reasons.join("；");
    el("eng-run-btn").title = gate.reasons.join("；");
  }

  function render() {
    syncControls();
    renderPreview();
    notifyView();
  }

  function schedulePreview() {
    if (previewTimer) clearTimeout(previewTimer);
    previewTimer = setTimeout(() => { validateNow(false); }, 140);
  }

  function validationPayload() {
    const hasGraph = hasActiveSignalGraph(view.signalGraph);
    const body = {
      design: getDesign(),
      settings: getSettings(),
      engineering: effectiveEngineeringConfig(view.config, view.signalGraph),
    };
    if (hasGraph) body.signal_graph = JSON.parse(JSON.stringify(view.signalGraph));
    return body;
  }

  async function validateNow(showNotice = true) {
    view = { ...view, activeToken: null, validationState: "validating" };
    renderPreview();
    notifyView();
    seq += 1;
    const token = `preview-${seq}`;
    view.activeToken = token;
    const result = await api("POST", "/network/projects/validate", validationPayload());
    if (!result.ok) {
      const failed = setPreviewError(view, token, errorText(result));
      if (failed.accepted) view = failed.view;
      renderPreview();
      notifyView();
      if (showNotice) notice(`校验失败：${errorText(result)}`, "error");
      return null;
    }
    const accepted = acceptPreview(view, token, result.body);
    if (!accepted.accepted) return null;
    view = accepted.view;
    renderPreview();
    notifyView();
    const desc = describeEngineeringView(view);
    if (showNotice) {
      notice(desc.canRun ? "工程配置校验通过" : `工程配置未通过：${desc.review[0] || desc.missing[0] || desc.diagnostics?.[0]?.message || "查看诊断"}`,
        desc.canRun ? "ok" : "warn");
    }
    return result.body;
  }

  async function onCreate() {
    if (!experimentPanel?.createExperimentWith) {
      notice("实验面板不可用", "error");
      return;
    }
    const gate = gateActions(view);
    if (!gate.canCreate) {
      notice(`工程配置未通过：${gate.reasons.join("；")}`, "warn");
      return;
    }
    const extra = {
      engineering: effectiveEngineeringConfig(view.config, view.signalGraph),
    };
    if (hasActiveSignalGraph(view.signalGraph)) {
      extra.signal_graph = JSON.parse(JSON.stringify(view.signalGraph));
    }
    const result = await experimentPanel.createExperimentWith(extra);
    if (!result?.ok) {
      notice(`创建工程实验失败：${errorText(result)}`, "error");
      return;
    }
    notice(`已创建工程实验 ${result.body.experiment_id}`, "ok");
    await refreshExperimentResults();
  }

  function currentBranchState() {
    const panelView = experimentPanel?.getView?.();
    if (!panelView?.experimentId || !panelView.currentBranchId) return null;
    return {
      experimentId: panelView.experimentId,
      branchId: panelView.currentBranchId,
      branch: panelView.branches[panelView.currentBranchId] || null,
      view: panelView,
    };
  }

  async function runCommand(op) {
    if (!experimentPanel?.runCommand) {
      notice("实验面板不可用", "error");
      return null;
    }
    const result = await experimentPanel.runCommand(op, {});
    if (!result) {
      notice(`命令 ${op} 未执行`, "warn");
      return null;
    }
    if (result.status === "committed" || result.status === "paused" || result.status === "completed") {
      await refreshExperimentResults();
    }
    return result;
  }

  async function exportCurrent(format) {
    const state = currentBranchState();
    if (!state) {
      notice("请先创建或选择工程实验", "warn");
      return;
    }
    const params = new URLSearchParams({ format });
    if (format === "json") params.set("include_waveforms", "true");
    const url = `/network/experiments/${encodeURIComponent(state.experimentId)}/branches/${encodeURIComponent(state.branch?.branch || "main")}/export?${params}`;
    const result = await api("GET", url);
    if (!result.ok) {
      notice(`导出失败：${errorText(result)}`, "error");
      return;
    }
    if (format === "json") {
      const text = JSON.stringify(result.body, null, 2);
      downloadBlob(text, `${state.experimentId}-engineering.json`, "application/json");
      notice(`已导出工程 JSON：提交上界 ${result.body.bound_commit_id}，行 ${result.body.row_count}，波形块 ${result.body.waveform_count ?? 0}`, "ok");
    } else {
      const text = await (await fetch(url)).text();
      downloadBlob(text, `${state.experimentId}-engineering.csv`, "text/csv");
      notice(`已导出工程 CSV：分支 ${state.branch?.branch || "main"}`, "ok");
    }
  }

  function onSave() {
    const hasGraph = hasActiveSignalGraph(view.signalGraph);
    const doc = configToProject(
      getDesign(),
      effectiveEngineeringConfig(view.config, view.signalGraph),
      hasGraph ? view.signalGraph : null,
    );
    downloadBlob(JSON.stringify(doc, null, 2), `${getDesign().design_id || "design"}-engineering.json`, "application/json");
    notice(`已保存工程 JSON（${doc.schema}，含设计与工程配置${hasGraph ? "及信号图" : ""}）`, "ok");
  }

  async function onLoadFile(ev) {
    const file = ev.target.files?.[0];
    ev.target.value = "";
    if (!file) return;
    try {
      const doc = JSON.parse(await file.text());
      const config = configFromProject(doc);
      const graph = signalGraphFromProject(doc);
      if (!config) {
        notice("不是 engineering_project_v1/v2 工程文件", "error");
        return;
      }
      if (doc.project) {
        window.dispatchEvent(new CustomEvent("cvsim-engineering-open", {
          detail: { ...doc, engineering: config, signal_graph: graph },
        }));
      }
      loadConfig(config, graph);
      notice(`已打开工程配置 ${file.name}`, "ok");
    } catch (err) {
      notice(`打开工程文件失败：${err.message || err}`, "error");
    }
  }

  function loadConfig(config, signalGraph = null) {
    const design = getDesign();
    view = createEngineeringView(design, config, signalGraph);
    view.activeToken = null;
    render();
    notifyView();
    validateNow(false);
  }

  function downloadBlob(text, filename, type) {
    const blob = new Blob([text], { type });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 500);
  }

  function renderWaveformSvg(wfView) {
    const svg = el("eng-waveform");
    if (!svg) return;
    svg.replaceChildren();
    const NS = "http://www.w3.org/2000/svg";
    const width = 720;
    const height = 180;
    const bg = document.createElementNS(NS, "rect");
    bg.setAttribute("x", "0"); bg.setAttribute("y", "0");
    bg.setAttribute("width", String(width)); bg.setAttribute("height", String(height));
    bg.setAttribute("class", "eng-waveform-bg");
    svg.append(bg);
    const colors = ["#2f6fed", "#c43e3e", "#2f8f5a", "#8a4dbf"];
    let idx = 0;
    for (const [detector, series] of Object.entries(wfView.series)) {
      const color = colors[idx % colors.length];
      idx += 1;
      const d = pathFromSegments(series.segments, wfView.domain, width, height);
      if (d) {
        const path = document.createElementNS(NS, "path");
        path.setAttribute("d", d);
        path.setAttribute("fill", "none");
        path.setAttribute("stroke", color);
        path.setAttribute("stroke-width", "1.6");
        path.setAttribute("data-detector", detector);
        path.setAttribute("data-role", "voltage");
        svg.append(path);
      }
      for (const gap of series.gaps) {
        const x1 = (gap.start_s - wfView.domain[0]) / (wfView.domain[1] - wfView.domain[0] || 1) * width;
        const x2 = (gap.stop_s - wfView.domain[0]) / (wfView.domain[1] - wfView.domain[0] || 1) * width;
        const rect = document.createElementNS(NS, "rect");
        rect.setAttribute("x", String(x1)); rect.setAttribute("width", String(Math.max(1, x2 - x1)));
        rect.setAttribute("y", "0"); rect.setAttribute("height", String(height));
        rect.setAttribute("class", "eng-gap");
        rect.setAttribute("data-reason", gap.reason);
        svg.append(rect);
      }
      for (const marker of series.markers) {
        const x = (marker.time_s - wfView.domain[0]) / (wfView.domain[1] - wfView.domain[0] || 1) * width;
        const line = document.createElementNS(NS, "line");
        line.setAttribute("x1", String(x)); line.setAttribute("x2", String(x));
        line.setAttribute("y1", "0"); line.setAttribute("y2", String(height));
        line.setAttribute("class", "eng-saturated-marker");
        line.setAttribute("data-reason", marker.reason);
        svg.append(line);
      }
    }
    for (const win of wfView.windows) {
      const x1 = (win.start_s - wfView.domain[0]) / (wfView.domain[1] - wfView.domain[0] || 1) * width;
      const x2 = (win.stop_s - wfView.domain[0]) / (wfView.domain[1] - wfView.domain[0] || 1) * width;
      const rect = document.createElementNS(NS, "rect");
      rect.setAttribute("x", String(x1)); rect.setAttribute("y", "0");
      rect.setAttribute("width", String(Math.max(1, x2 - x1))); rect.setAttribute("height", "4");
      rect.setAttribute("class", win.valid ? "eng-window eng-window--valid" : "eng-window eng-window--invalid");
      rect.setAttribute("data-detector", win.detector || "");
      rect.setAttribute("data-valid", String(win.valid));
      svg.append(rect);
    }
  }

  async function refreshExperimentResults() {
    const state = currentBranchState();
    if (!state) return;
    const base = `/network/experiments/${encodeURIComponent(state.experimentId)}/branches/${encodeURIComponent(state.branch?.branch || "main")}`;
    const [resResp, waveResp, detailResp] = await Promise.all([
      api("GET", `${base}/results?limit=500`),
      api("GET", `${base}/waveforms?limit=200`),
      api("GET", `/network/experiments/${encodeURIComponent(state.experimentId)}`),
    ]);
    if (!resResp.ok) return;
    const rows = resResp.body.rows || [];
    const accepted = acceptBranchResult(view, {
      experimentId: state.experimentId,
      branch: state.branch?.branch,
      token: view.activeToken,
    }, {
      experiment_id: resResp.body.experiment_id,
      branch: resResp.body.branch,
      token: view.activeToken,
      rows,
    });
    if (!accepted.accepted) return;
    view = accepted.view;
    const detail = detailResp.ok ? detailResp.body : null;
    const branch = detail?.branches?.find((b) => b.branch === state.branch?.branch) || state.branch;
    const engRows = rows.filter((r) => r.kind === "record" && String(r.channel || "").endsWith(".eng"));
    const idealRows = rows.filter((r) => r.kind === "record" && !String(r.channel || "").endsWith(".eng"));
    const windowRows = rows.filter((r) => r.kind === "window");
    const visible = branch?.status?.engineering?.visible || null;
    const blocks = waveResp.ok ? (waveResp.body.blocks || []) : [];
    const wfView = buildWaveformView({ blocks, windows: windowRows, visible });
    renderWaveformSvg(wfView);
    el("eng-waveform-summary").textContent = waveformSummary(wfView);
    el("eng-compare").textContent = [
      `实验 ${state.experimentId} · 分支 ${state.branch?.branch || "main"} · 阶段 ${branch?.status?.phase || "-"}`,
      `理想读数 ${idealRows.length} 条 · 工程读数 ${engRows.length} 条 · 窗口 ${windowRows.length} 条 · 波形块 ${blocks.length}`,
      `最近工程记录：${engRows.slice(-2).map((r) => `slot ${r.slot} ${r.unit}=${r.payload?.value} delivered=${r.payload?.delivered_s}`).join("；") || "无"}`,
      "并列展示后端已提交结果，前端不重算物理量。",
    ].join("\n");
    const posterior = posteriorBasis(visible);
    el("eng-posterior").textContent = `后验：${posterior.status} · 截止 ${posterior.cutoff_s ?? "-"} · ${posterior.reason} · ${posterior.basis}`;
    const engMeta = branch?.status?.engineering || {};
    const deliveredRows = rows.filter((r) => r.kind === "window_delivered" || r.kind === "delivered_window");
    const winCandidates = [
      ...(Array.isArray(engMeta.delivered_windows) ? engMeta.delivered_windows : []),
      ...deliveredRows.map((r) => r.payload || r),
      ...windowRows.map((r) => ({ ...(r.payload || {}), detector: r.detector ?? r.payload?.detector, slot: r.slot ?? r.payload?.slot })),
    ];
    const lastCtrl = (engMeta.window_controls && engMeta.window_controls.slice(-1)[0]) || null;
    const matchedWindow = lastCtrl
      ? (winCandidates.find((w) => lastCtrl.source_event_id && w.event_id === lastCtrl.source_event_id)
        || winCandidates.find((w) =>
          (w.detector || w.channel) === lastCtrl.source_channel
          && (w.name || w.window_name) === lastCtrl.window_name
          && Number(w.slot ?? w.source_slot ?? -1) === Number(lastCtrl.source_slot ?? -2))
        || null)
      : null;
    const lastDelivered = matchedWindow
      || (engMeta.delivered_windows && engMeta.delivered_windows.slice(-1)[0])
      || (deliveredRows.length ? (deliveredRows[deliveredRows.length - 1].payload || deliveredRows[deliveredRows.length - 1]) : null)
      || (windowRows.length ? (windowRows[windowRows.length - 1].payload || windowRows[windowRows.length - 1]) : null);
    const subTiming = summarizeSubslotTiming({
      deliveredWindow: lastDelivered,
      control: lastCtrl,
      visible,
    });
    const timingNode = el("eng-subslot-timing");
    if (timingNode) {
      timingNode.textContent = formatSubslotTimingSummary(subTiming);
      timingNode.dataset.hold = subTiming.hold;
      timingNode.dataset.posteriorStatus = subTiming.posterior_status;
    }
    const labelsNode = el("eng-labels");
    labelsNode.replaceChildren();
    for (const label of wfView.labels) {
      labelsNode.append(h("p", { class: "notice notice--warn small", "data-label": label.kind }, label.text));
    }
    el("eng-windows").textContent = wfView.windows.slice(0, 8).map((w) =>
      `${w.detector || ""} ${w.name || ""} [${sToNs(w.start_s)}..${sToNs(w.stop_s)}ns] = ${w.value} valid=${w.valid}${w.valid ? "" : ` reason=${w.reason}`} unit=${w.unit}`
    ).join("\n") || "暂无窗口结果";
    analysisPanel?.syncContext?.();
    analysisPanel?.updateTimeline?.({
      detail,
      rows,
      branchStatus: branch?.status || null,
      experimentId: state.experimentId,
      branchId: branch?.branch_id || state.branch?.branch_id || null,
      branch: branch?.branch || state.branch?.branch || "main",
      commitId: branch?.commit_id || state.branch?.commit_id || null,
      periodS: Number(view.config?.time_base?.slot_period_s ?? getDesign()?.network?.clock_period_s ?? 40e-9),
    });
    const codesNode = el("eng-codes");
    codesNode.textContent = Object.values(wfView.series).map((series) => {
      const codes = series.codes.flatMap((c) => c.points.map((p) => p.code));
      return `${series.detector}: codes[0..15]=${codes.slice(0, 16).join(",")}${codes.length > 16 ? "…" : ""} quantized=${series.quantized}`;
    }).join("\n");
  }

  buildLayout();
  render();
  if (refreshTimer) clearInterval(refreshTimer);
  refreshTimer = setInterval(() => {
    if (experimentPanel?.getView?.()?.experimentId) refreshExperimentResults().catch(() => {});
  }, 700);

  return {
    syncDesign() {
      const signature = JSON.stringify(getDesign()?.network?.instances || []);
      if (signature === view.designSignature) return;
      const design = getDesign();
      const defaults = defaultEngineeringConfig(design);
      const devices = deviceOptions(design).map((item) => item.id);
      const keepSelected = devices.includes(view.selectedId) ? view.selectedId : (devices[0] || null);
      const known = new Set(devices);
      const oldIds = [
        ...Object.keys(view.config?.delays || {}),
        ...Object.keys(view.config?.receivers || {}),
      ];
      // A loaded file may reuse ids across unrelated designs; drop stale device
      // bindings and reset to defaults when any old device is gone.
      const staleDevice = oldIds.some((id) => !known.has(id));
      view = {
        ...view,
        designSignature: signature,
        selectedId: keepSelected,
        config: staleDevice ? defaults : {
          ...defaults,
          ...view.config,
          time_base: { ...defaults.time_base, ...view.config.time_base },
          lo: { ...defaults.lo, ...view.config.lo },
          delays: { ...defaults.delays, ...view.config.delays },
          receivers: { ...defaults.receivers, ...view.config.receivers },
          windows: view.config.windows?.length ? view.config.windows : defaults.windows,
          delivery: { ...defaults.delivery, ...view.config.delivery },
          storage: { ...defaults.storage, ...view.config.storage },
        },
        signalGraph: view.signalGraph || null,
        validationState: "dirty",
        preview: null,
        previewError: null,
      };
      render();
      schedulePreview();
      notifyView();
    },
    validate: () => validateNow(true),
    loadConfig,
    getView: () => view,
    getDiagnostics: () => engineeringDiagnostics(view),
    applyWorkspace,
    undo: doUndo,
    redo: doRedo,
    subscribe(listener) {
      if (typeof listener !== "function") return () => {};
      viewListeners.add(listener);
      return () => viewListeners.delete(listener);
    },
    attachSignalPanel(panel) {
      signalPanelRef = panel;
      panel?.sync?.();
    },
    refreshResults: refreshExperimentResults,
  };
}
