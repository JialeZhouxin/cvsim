/* P4A A4 — component definition / binding / model panel (DOM helper).
   Rendering stays a pure function of the active project, selection and the
   latest validation evidence; mutations are delegated to network_app.js. */
"use strict";

import { checkUpgradeImpact, findDefinition } from "./network_hierarchy.js";

function definitionVersions(project, definitionId) {
  return (project.definitions || [])
    .filter((def) => def.definition_id === definitionId)
    .map((def) => def.version)
    .sort((a, b) => a - b);
}

function parseScalar(text, binding) {
  const raw = String(text ?? "").trim();
  if (!raw) return { ok: false, error: "值不能为空" };
  if (binding.type === "integer") {
    if (!/^[+-]?\d+$/.test(raw)) return { ok: false, error: "需要整数" };
    return { ok: true, value: Number(raw) };
  }
  const num = Number(raw);
  if (!Number.isFinite(num)) return { ok: false, error: "需要有限实数" };
  return { ok: true, value: num };
}

export function renderComponentPanel(container, ctx) {
  if (!container) return;
  const { h, project, instanceId, devices, validationBody, notice, actions } = ctx;
  container.replaceChildren();
  if (!instanceId) {
    container.hidden = true;
    return;
  }
  container.hidden = false;
  const inst = (project.network?.instances || []).find((item) => item.id === instanceId);
  if (!inst || inst.kind !== "component") {
    container.hidden = true;
    return;
  }
  const def = findDefinition(project, inst.definition_id, inst.definition_version);
  if (!def) {
    container.append(h("p", { class: "error-title" }, "组合实例缺少定义版本"));
    return;
  }
  container.append(
    h("div", { class: "component-head" },
      h("h2", { class: "inspector__title" }, "组合器件"),
      h("p", { class: "hint mono" },
        `${inst.definition_id}@${inst.definition_version} · ${(def.content_hash || "未固定摘要").slice(0, 12)}`),
    ),
  );
  if (notice) {
    container.append(h("p", { class: "notice notice--warn", role: "status" }, notice));
  }

  // Model selection and effective-model evidence.
  const models = Array.isArray(def.models) && def.models.length
    ? def.models : ["per_device"];
  const modelSelect = h("select", { id: "component-model-select", class: "select mono" });
  for (const model of models) {
    const opt = h("option", { value: model }, model === "per_device" ? "逐件 (per_device)" : "严格等效 (mzi_equivalent)");
    if ((inst.model || "per_device") === model) opt.selected = true;
    modelSelect.append(opt);
  }
  modelSelect.addEventListener("change", () => actions.setModel(instanceId, modelSelect.value));
  container.append(h("label", { class: "field" },
    h("span", { class: "field__label" }, "有效模型选择"),
    modelSelect,
  ));
  const choices = validationBody?.project?.model_choices
    || validationBody?.model_choices || {};
  const decision = choices[instanceId];
  if (decision) {
    container.append(h("div", { class: "component-model", "data-requested": decision.requested_model || "" },
      h("p", { class: "mono small" },
        `请求 ${decision.requested_model || "per_device"} → 实际 ${decision.actual_model || "per_device"}`),
      decision.reason ? h("p", { class: "hint" }, `原因：${decision.reason}`) : null,
      decision.fallback ? h("p", { class: "notice notice--warn" }, "请求模型不可用，按允许的逐件路径运行") : null,
      decision.dependency_fingerprint
        ? h("p", { class: "hint mono" }, `依赖指纹 ${String(decision.dependency_fingerprint).slice(0, 16)}`) : null,
      decision.decomposition?.theta !== undefined
        ? h("p", { class: "hint mono" },
          `等效分解 BS(t=${Number(decision.decomposition.t).toFixed(6)}, f=${Number(decision.decomposition.f).toFixed(6)}) 输出相移 a=${Number(decision.decomposition.a).toFixed(6)} b=${Number(decision.decomposition.b).toFixed(6)}；重建误差 ${Number(decision.decomposition.reconstruction_error || 0).toExponential(2)}`)
        : null,
    ));
    for (const review of decision.calibration_to_review || []) {
      container.append(h("p", { class: "notice notice--warn" },
        `标定待复核 ${review.id}@${review.version ?? "?"}：${(review.reasons || []).join(", ")}`));
    }
  }

  // Upgrade with binding/port impact.
  const versions = definitionVersions(project, inst.definition_id).filter((v) => v !== inst.definition_version);
  if (versions.length) {
    const versionSelect = h("select", { class: "select mono", id: "component-upgrade-select" });
    for (const version of versions) {
      versionSelect.append(h("option", { value: String(version) }, `v${version}`));
    }
    const impactBox = h("div", { class: "component-impact" });
    const renderImpact = () => {
      impactBox.replaceChildren();
      const target = Number(versionSelect.value);
      const impact = checkUpgradeImpact(project, instanceId, target);
      for (const item of impact.impacts || []) {
        impactBox.append(h("p", {
          class: item.blocking ? "notice notice--warn" : "hint",
        }, `${item.code}: ${item.message}`));
      }
      if (!(impact.impacts || []).length) {
        impactBox.append(h("p", { class: "hint" }, "端口与参数绑定兼容"));
      }
    };
    versionSelect.addEventListener("change", renderImpact);
    const upgradeBtn = h("button", {
      type: "button", id: "component-upgrade-btn", class: "btn btn--ghost btn--small",
    }, "指定实例升级");
    upgradeBtn.addEventListener("click", () => actions.upgrade(instanceId, Number(versionSelect.value)));
    container.append(h("div", { class: "field-row" },
      h("span", { class: "field__label" }, "显式升级版本"), versionSelect, upgradeBtn));
    container.append(impactBox);
    renderImpact();
  }

  // External parameter bindings.
  const params = Array.isArray(def.parameters) ? def.parameters : [];
  container.append(h("h3", { class: "inspector__subtitle" }, "对外参数与绑定"));
  if (!params.length) {
    container.append(h("p", { class: "hint" },
      "该定义未暴露外部参数。进入内部可编辑器件参数；也可在下方添加参数绑定。"));
  }
  for (const binding of params) {
    const value = inst.params?.[binding.name];
    const input = h("input", {
      class: "input mono", type: "text",
      "data-component-param": binding.name,
      value: value === undefined ? (binding.default ?? "") : String(value),
      placeholder: binding.default === undefined ? "未绑定" : String(binding.default),
    });
    input.addEventListener("change", (ev) => {
      const parsed = parseScalar(ev.target.value, binding);
      if (!parsed.ok) {
        ev.target.value = value === undefined ? "" : String(value);
        if (ctx.onNotice) ctx.onNotice(`参数 ${binding.name}：${parsed.error}`);
        return;
      }
      actions.setParam(instanceId, binding.name, parsed.value);
    });
    const target = binding.target
      ? `${(binding.target.path || []).join(".")}.${binding.target.field}`
      : "?";
    container.append(h("label", { class: "field" },
      h("span", { class: "field__label" },
        `${binding.name} · ${binding.unit || "raw"} · 目标 ${target}`),
      input,
    ));
  }

  // Simple binding creation for leaf targets.
  const leafInstances = (def.instances || []).filter((item) => item.kind !== "component");
  if (leafInstances.length) {
    const targetSelect = h("select", { class: "select mono", id: "binding-target" });
    for (const child of leafInstances) {
      const specs = devices?.[child.kind]?.params || {};
      for (const [field, spec] of Object.entries(specs)) {
        if (!spec.bindable) continue;
        targetSelect.append(h("option", {
          value: `${child.id}.${field}|${spec.type}|${spec.unit}`,
        }, `${child.id}.${field} · ${spec.unit}`));
      }
    }
    if (targetSelect.childNodes.length) {
      const nameInput = h("input", {
        class: "input mono", type: "text", id: "binding-name",
        placeholder: "对外参数名",
      });
      const addBtn = h("button", {
        type: "button", id: "binding-add-btn", class: "btn btn--ghost btn--small",
      }, "添加参数绑定");
      addBtn.addEventListener("click", () => {
        const raw = targetSelect.value;
        if (!raw) return;
        const [targetText, type, unit] = raw.split("|");
        const [childId, field] = targetText.split(".");
        const name = nameInput.value.trim();
        if (!name) {
          if (ctx.onNotice) ctx.onNotice("请填写对外参数名");
          return;
        }
        const child = leafInstances.find((item) => item.id === childId);
        const current = child?.params?.[field];
        const binding = {
          name,
          type,
          unit,
          domain: { kind: "finite" },
          target: { path: [childId], field },
          conversion: { kind: "identity" },
          default: Number.isFinite(Number(current)) ? Number(current) : 0,
        };
        actions.addBinding(instanceId, binding);
      });
      container.append(h("div", { class: "field-row" },
        nameInput, targetSelect, addBtn));
    }
  }

  // Definition ports and internal layout summary.
  container.append(h("h3", { class: "inspector__subtitle" }, "边界端口"));
  const ports = def.ports || [];
  if (!ports.length) {
    container.append(h("p", { class: "hint" }, "该定义没有外部端口。"));
  } else {
    const list = h("ul", { class: "port-list mono small" });
    for (const port of ports) {
      const ep = Array.isArray(port.endpoint) ? port.endpoint.join(".") : "?";
      list.append(h("li", {},
        `${port.direction === "in" ? "◀" : "▶"} ${port.name} · ${port.signal}${port.basis ? `/${port.basis}` : ""} · ${ep} · 容量 ${port.capacity ?? 1} · ${port.unit || "raw"} · ${port.time_reference?.clock || "network"}+${port.time_reference?.offset_slots ?? 0}`));
    }
    container.append(list);
  }
  container.append(h("h3", { class: "inspector__subtitle" }, "内部器件与局部修改"));
  const internal = h("ul", { class: "port-list mono small" });
  for (const child of def.instances || []) {
    const paramText = Object.entries(child.params || {})
      .map(([key, value]) => `${key}=${JSON.stringify(value)}`).join(" ");
    internal.append(h("li", {}, child.kind === "component"
      ? `${child.id} · 组合 ${child.definition_id}@${child.definition_version} ${paramText}`
      : `${child.id} · ${child.kind} ${paramText}`));
  }
  container.append(internal);

  // Parameter provenance from validation (if available).
  const sources = (validationBody?.parameter_sources || []).filter((item) =>
    Array.isArray(item.path) && item.path.includes(instanceId));
  if (sources.length) {
    container.append(h("h3", { class: "inspector__subtitle" }, "参数来源追踪"));
    const table = h("ul", { class: "port-list mono small" });
    for (const item of sources) {
      table.append(h("li", {},
        `${item.physical_id}.${item.field} = ${JSON.stringify(item.value)} · ${item.source}`
        + (item.parameter ? ` ← ${item.parameter}` : "")));
    }
    container.append(table);
  }
  const diags = (validationBody?.project?.diagnostics || validationBody?.diagnostics || [])
    .filter((item) => item.path === instanceId || item.instance === instanceId
      || String(item.path || "").startsWith(`${instanceId}.`));
  for (const item of diags) {
    container.append(h("p", { class: "notice notice--warn" }, `${item.code}: ${item.message}`));
  }

  const enterBtn = h("button", {
    type: "button", id: "component-enter-btn", class: "btn btn--ghost btn--small",
  }, "进入内部");
  enterBtn.addEventListener("click", () => actions.enter(instanceId));
  const unwrapBtn = h("button", {
    type: "button", id: "component-unwrap-btn", class: "btn btn--ghost btn--small",
  }, "展开为平面器件");
  unwrapBtn.addEventListener("click", () => actions.unwrap(instanceId));
  const engineeringHint = h("p", {
    id: "component-engineering-hint", class: "hint small",
  }, "工程接收链、延时偏差与 ADC 设置统一在下方的工程面板选择物理探测器或延时线配置；组合器件需展开后按其内部稳定器件 ID 绑定。");
  container.append(h("div", { class: "component-actions" }, enterBtn, unwrapBtn), engineeringHint);
}
