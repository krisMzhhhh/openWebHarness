// Role preset editor, release snapshots, and one-click rollback.
import { parseSkillFrontmatter, renderMarkdown } from "./markdown.js";
import { $, el, emptyRow, fmtTime, getJson, sendJson, showError, sleepIdleRole } from "./shared.js";

// [上游锁定值] DSH requires front-matter ``name`` to match this (PIT-036). Using the
// same rule for newly created slugs guarantees the generated template is accepted.
const DSH_SKILL_NAME_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const DEFAULT_SKILL_TEMPLATE = (slug) =>
  `---\nname: ${slug}\ndescription: "一句话说明该技能何时使用"\n---\n\n# ${slug}\n\n请在此编写技能正文。\n`;

let currentRole = "";
let currentSkills = [];
let selectedSkillIndex = -1;
let skillViewMode = "edit";
let lastProbeModels = null;
let roleSummaries = new Map();
let dirty = false;
let resolveActorName = (id) => id || "—";
let initialized = false;

const roleSelect = $("p-role-select");
const formEl = $("p-form");
const readonlyPanel = $("p-readonly-panel");
const releasesPanel = $("p-releases-panel");
const noticeEl = $("p-notice");
const noticeTextEl = $("p-notice-text");
const noticeSleepBtn = $("p-notice-sleep");
const errorEl = $("p-error");
const modelsContainer = $("p-models");
const mcpsContainer = $("p-mcps");
const defaultModelSelect = $("p-default-model");
const apiKeyEnvSelect = $("p-api-key-env");
const pluginDetailsEl = $("p-plugin-details");
const probeBtn = $("p-probe-btn");
const openPickerBtn = $("p-open-picker");
const probeStatusEl = $("p-probe-status");
const modelPickerDialog = $("model-picker-dialog");
const modelPickerSearch = $("mp-search");
const modelPickerList = $("mp-list");
const modelPickerCount = $("mp-count");
const skillListEl = $("p-skill-list");
const skillCurrentEl = $("p-skill-current");
const skillContentEl = $("p-skill-content");
const skillPreviewEl = $("p-skill-preview");
const skillEditBtn = $("p-skill-mode-edit");
const skillPreviewBtn = $("p-skill-mode-preview");
const deleteSkillBtn = $("p-del-skill");

export function hasUnsavedPresetChanges() {
  return dirty;
}

function markDirty() {
  dirty = true;
}

function setEditorVisible(visible) {
  readonlyPanel.hidden = !visible;
  formEl.hidden = !visible;
  releasesPanel.hidden = !visible;
}

function clearBanners() {
  noticeEl.hidden = true;
  if (noticeSleepBtn) noticeSleepBtn.hidden = true;
  errorEl.hidden = true;
}

function showNotice(text, { allowRoleSleep = false } = {}) {
  errorEl.hidden = true;
  noticeTextEl.textContent = text;
  if (noticeSleepBtn) noticeSleepBtn.hidden = !allowRoleSleep;
  noticeEl.hidden = false;
}

function formatActor(actorId) {
  if (!actorId) return { text: "—", title: undefined };
  if (actorId === "system") return { text: "系统", title: undefined };
  const label = resolveActorName(actorId);
  return { text: label, title: label !== actorId ? actorId : undefined };
}

function syncActiveSkillBuffer() {
  if (selectedSkillIndex >= 0 && selectedSkillIndex < currentSkills.length) {
    currentSkills[selectedSkillIndex].content = skillContentEl.value;
  }
}

function renderSkillPreviewPane(rawText) {
  const parsed = parseSkillFrontmatter(rawText);
  const children = [];
  if (parsed.warning) {
    children.push(el("p", { class: "banner banner-warn", text: parsed.warning }));
  }
  if (parsed.frontmatter && parsed.frontmatter.length) {
    children.push(
      el(
        "dl",
        { class: "facts md-frontmatter" },
        parsed.frontmatter.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", { text: v || "—" })])
      )
    );
  }
  const bodyEl = el("div", { class: "md-body" });
  bodyEl.append(renderMarkdown(parsed.body));
  children.push(bodyEl);
  skillPreviewEl.replaceChildren(...children);
}

function setSkillViewMode(mode) {
  skillViewMode = mode;
  const preview = mode === "preview";
  skillEditBtn.classList.toggle("btn-primary", !preview);
  skillPreviewBtn.classList.toggle("btn-primary", preview);
  const hasSelection = selectedSkillIndex >= 0 && selectedSkillIndex < currentSkills.length;
  skillContentEl.hidden = preview;
  skillPreviewEl.hidden = !preview;
  if (preview) {
    if (hasSelection) {
      renderSkillPreviewPane(currentSkills[selectedSkillIndex].content);
    } else {
      skillPreviewEl.replaceChildren(el("p", { class: "muted", text: "暂无可预览的技能。" }));
    }
  }
}

function renderSkillEditor() {
  skillListEl.replaceChildren(
    ...currentSkills.map((skill, idx) =>
      el("button", {
        class: idx === selectedSkillIndex ? "btn btn-small btn-primary" : "btn btn-small",
        type: "button",
        text: skill.name,
        onclick: () => {
          syncActiveSkillBuffer();
          selectedSkillIndex = idx;
          renderSkillEditor();
        },
      })
    )
  );
  if (selectedSkillIndex >= 0 && selectedSkillIndex < currentSkills.length) {
    const active = currentSkills[selectedSkillIndex];
    skillCurrentEl.textContent = `正在${skillViewMode === "preview" ? "预览" : "编辑"}：${active.name}/SKILL.md`;
    skillContentEl.disabled = false;
    skillContentEl.value = active.content;
    deleteSkillBtn.disabled = false;
  } else {
    skillCurrentEl.textContent = currentSkills.length ? "请选择技能" : "当前角色暂无技能，可点击上方新建或上传";
    skillContentEl.disabled = true;
    skillContentEl.value = "";
    deleteSkillBtn.disabled = true;
  }
  setSkillViewMode(skillViewMode);
}

function clearProbeState() {
  lastProbeModels = null;
  probeStatusEl.hidden = true;
  openPickerBtn.hidden = true;
}

function setProbeStatus(kind, text) {
  probeStatusEl.className = kind === "ok" ? "notice" : "banner banner-bad";
  probeStatusEl.textContent = text;
  probeStatusEl.hidden = false;
}

function renderApiKeyOptions(envs, selected) {
  const entries = Array.isArray(envs) ? [...envs] : [];
  if (selected && !entries.some((item) => item.name === selected)) {
    entries.push({ name: selected, configured: false });
  }
  apiKeyEnvSelect.replaceChildren(
    ...entries.map((item) =>
      el("option", {
        value: item.name,
        text: `${item.name}（${item.configured ? "已配置" : "未配置"}）`,
      })
    )
  );
  if (selected) apiKeyEnvSelect.value = selected;
}

const effortLabels = {
  off: "关闭", minimal: "极低", low: "低", medium: "中", high: "高", xhigh: "极高", max: "最大",
};

function thinkingEditor(thinking) {
  const protocol = el("select", { class: "select", "data-field": "protocol" },
    new Option("沿用模型目录", ""), new Option("不支持思考", "disabled"),
    new Option("DeepSeek", "deepseek"), new Option("OpenAI 兼容", "openai"));
  protocol.value = thinking === false ? "disabled" : thinking?.protocol || "";
  const levels = el("div", { class: "effort-levels" });
  const preferred = el("select", { class: "select", "data-field": "effort" });
  const settings = el("div", { class: "effort-settings" }, levels,
    el("label", { class: "field effort-default" }, "默认强度", preferred),
    el("small", { class: "muted" }, "仅对角色默认模型生效，请只启用上游支持的档位。"));
  function syncDefault(value) {
    const selected = [...levels.querySelectorAll("input:checked")].map(input => input.value);
    const deepseek = protocol.value === "deepseek";
    const options = selected.map(level => new Option(effortLabels[level], level));
    if (!deepseek) options.unshift(new Option("不指定", ""));
    preferred.replaceChildren(...options);
    const fallback = selected.includes("high") ? "high" : selected.find(level => level !== "off");
    preferred.value = selected.includes(value) ? value : (deepseek ? fallback || "" : "");
  }
  function render(saved) {
    const deepseek = protocol.value === "deepseek";
    settings.hidden = !deepseek && protocol.value !== "openai";
    const offered = deepseek ? ["off", "low", "high", "max"] : Object.keys(effortLabels);
    const enabled = saved?.levels || (deepseek ? offered : ["low", "medium", "high"]);
    levels.replaceChildren(...offered.map(level => {
      const checked = enabled.includes(level);
      const box = el("input", { type: "checkbox", class: "sr-only", value: level, checked });
      const chip = el("label", { class: checked ? "effort-chip is-active" : "effort-chip" },
        box, el("span", { text: effortLabels[level] }));
      box.addEventListener("change", () => chip.classList.toggle("is-active", box.checked));
      return chip;
    }));
    syncDefault(saved?.default);
  }
  levels.onchange = () => syncDefault(preferred.value);
  protocol.onchange = () => render();
  render(thinking);
  return el("div", { class: "thinking-editor" },
    el("label", { class: "field" }, "思考协议", protocol), settings);
}

function readThinking(row) {
  const protocol = row.querySelector('[data-field="protocol"]').value;
  if (!protocol) return {};
  if (protocol === "disabled") return { thinking: false };
  const levels = [...row.querySelectorAll(".effort-levels input:checked")].map(input => input.value);
  const preferred = row.querySelector('[data-field="effort"]').value;
  return { thinking: { protocol, levels, ...(preferred ? { default: preferred } : {}) } };
}

function readModelRows() {
  return [...modelsContainer.querySelectorAll(".preset-row")].map((row) => ({
    id: row.querySelector('input[data-field="id"]').value.trim(),
    name: row.querySelector('input[data-field="name"]').value.trim(),
    context_window: Number(row.querySelector('input[data-field="context_window"]').value),
    max_tokens: Number(row.querySelector('input[data-field="max_tokens"]').value),
    ...readThinking(row),
  }));
}

let pickerSelection = new Set();
let pickerExistingIds = new Set();
let pickerOnlySelected = false;

function fmtTokenStat(value) {
  if (!value) return "";
  return value >= 1024 && value % 1024 === 0 ? `${value / 1024}K` : String(value);
}

function visiblePickerModels() {
  const models = lastProbeModels || [];
  const query = modelPickerSearch.value.trim().toLowerCase();
  return models.filter((m) => {
    if (pickerOnlySelected && !pickerSelection.has(m.id)) return false;
    if (!query) return true;
    return m.id.toLowerCase().includes(query) || (m.name && m.name.toLowerCase().includes(query));
  });
}

function updatePickerCount() {
  const total = (lastProbeModels || []).length;
  modelPickerCount.textContent = `共 ${total} 个 · 已选 ${pickerSelection.size} 个`;
}

function renderPickerItems() {
  const visible = visiblePickerModels();
  updatePickerCount();
  $("mp-only-selected").classList.toggle("btn-primary", pickerOnlySelected);
  modelPickerList.replaceChildren(
    ...(visible.length
      ? visible.map((m) => {
          const selected = pickerSelection.has(m.id);
          const box = el("input", {
            type: "checkbox",
            class: "sr-only",
            checked: selected,
          });
          const card = el(
            "label",
            { class: selected ? "model-picker-item is-selected" : "model-picker-item" },
            box,
            el("span", { class: "mp-check", "aria-hidden": "true", text: selected ? "✓" : "" }),
            el(
              "span",
              { class: "mp-main" },
              el(
                "span",
                { class: "mp-title-row" },
                el("span", { class: "model-picker-id", text: m.id }),
                pickerExistingIds.has(m.id) ? el("span", { class: "badge", text: "已有" }) : null
              ),
              m.name && m.name !== m.id ? el("span", { class: "muted mp-sub", text: m.name }) : null
            ),
            el(
              "span",
              { class: "mp-stats" },
              m.context_window ? el("span", { class: "mp-stat", text: `窗口 ${fmtTokenStat(m.context_window)}` }) : null,
              m.max_tokens ? el("span", { class: "mp-stat", text: `输出 ${fmtTokenStat(m.max_tokens)}` }) : null
            )
          );
          box.addEventListener("change", () => {
            if (box.checked) pickerSelection.add(m.id);
            else pickerSelection.delete(m.id);
            card.classList.toggle("is-selected", box.checked);
            card.querySelector(".mp-check").textContent = box.checked ? "✓" : "";
            updatePickerCount();
            if (pickerOnlySelected && !box.checked) renderPickerItems();
          });
          return card;
        })
      : [el("p", { class: "muted", text: pickerOnlySelected ? "尚未选择任何模型" : "没有匹配该关键词的模型" })])
  );
}

function openModelPicker() {
  if (!lastProbeModels || !lastProbeModels.length) return;
  pickerExistingIds = new Set(readModelRows().map((m) => m.id).filter(Boolean));
  pickerSelection = new Set(
    lastProbeModels.filter((m) => pickerExistingIds.has(m.id)).map((m) => m.id)
  );
  pickerOnlySelected = false;
  modelPickerSearch.value = "";
  renderPickerItems();
  modelPickerDialog.showModal();
}

// Keep the chosen default model when it still exists; when its row was renamed or
// removed, leave the dropdown blank so the admin chooses rather than publishing a
// surprise switch to another model.
function syncDefaultModelOptions(preferred) {
  const prev = preferred !== undefined ? preferred : defaultModelSelect.value;
  const ids = [...modelsContainer.querySelectorAll('input[data-field="id"]')]
    .map((input) => input.value.trim())
    .filter(Boolean);
  const uniqueIds = [...new Set(ids)];
  const options = uniqueIds.map((id) => el("option", { value: id, text: id }));
  if (prev && uniqueIds.includes(prev)) {
    defaultModelSelect.replaceChildren(...options);
    defaultModelSelect.value = prev;
  } else {
    defaultModelSelect.replaceChildren(
      el("option", { value: "", text: "请选择默认模型", disabled: true }),
      ...options
    );
    defaultModelSelect.value = "";
  }
}

function makeModelRow(model) {
  const idInput = el("input", {
    class: "input",
    "data-field": "id",
    value: model.id || "",
    placeholder: "模型 ID（如 deepseek-v3）",
    required: true,
    autocomplete: "off",
    oninput: () => {
      syncDefaultModelOptions();
      markDirty();
    },
  });
  const nameInput = el("input", {
    class: "input",
    "data-field": "name",
    value: model.name || "",
    placeholder: "显示名称",
    required: true,
    autocomplete: "off",
  });
  const ctxInput = el("input", {
    class: "input",
    "data-field": "context_window",
    type: "number",
    min: "1",
    step: "1",
    value: String(model.context_window || 65536),
    required: true,
  });
  const maxInput = el("input", {
    class: "input",
    "data-field": "max_tokens",
    type: "number",
    min: "1",
    step: "1",
    value: String(model.max_tokens || 8192),
    required: true,
  });
  const row = el(
    "div",
    { class: "preset-row" },
    el("label", { class: "field" }, "模型 ID", idInput),
    el("label", { class: "field" }, "展示名", nameInput),
    el("label", { class: "field" }, "上下文窗口", ctxInput),
    el("label", { class: "field" }, "最大输出", maxInput),
    el("button", {
      class: "btn btn-small btn-danger",
      type: "button",
      text: "移除",
      onclick: () => {
        row.remove();
        syncDefaultModelOptions();
        markDirty();
      },
    })
  );
  row.append(thinkingEditor(model.thinking));
  return row;
}

function formatHeadersText(headers) {
  return Object.entries(headers || {})
    .map(([k, v]) => `${k}: ${v}`)
    .join("\n");
}

function parseHeadersText(raw) {
  const out = {};
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const idx = trimmed.indexOf(":");
    if (idx <= 0) {
      throw new Error(`MCP 请求头格式有误（需为 Key: Value）：${trimmed}`);
    }
    const key = trimmed.slice(0, idx).trim();
    const val = trimmed.slice(idx + 1).trim();
    if (!key) {
      throw new Error(`MCP 请求头缺少键名：${trimmed}`);
    }
    out[key] = val;
  }
  return out;
}

function makeMcpRow(mcp) {
  const nameInput = el("input", {
    class: "input",
    "data-field": "name",
    value: mcp.name || "",
    placeholder: "如 lan-kb",
    required: true,
    autocomplete: "off",
  });
  const urlInput = el("input", {
    class: "input",
    "data-field": "url",
    value: mcp.url || "",
    placeholder: "http://mcp.internal:8080/mcp",
    required: true,
    autocomplete: "off",
  });
  const headersInput = el("textarea", {
    class: "input",
    "data-field": "headers",
    rows: "2",
    placeholder: "每行一条，如 X-OpenHarness-Role: default",
  });
  headersInput.value = formatHeadersText(mcp.headers);
  const row = el(
    "div",
    { class: "preset-row preset-row-mcp" },
    el("label", { class: "field" }, "名称", nameInput),
    el("label", { class: "field" }, "服务端 URL", urlInput),
    el("label", { class: "field" }, "请求头（可选）", headersInput),
    el("button", {
      class: "btn btn-small btn-danger",
      type: "button",
      text: "移除",
      onclick: () => {
        row.remove();
        markDirty();
      },
    })
  );
  return row;
}

function renderDetail(detail) {
  currentRole = detail.name;
  dirty = false;
  setEditorVisible(true);
  $("p-active-ver").textContent = detail.active_version ? `当前版本 ${detail.active_version}` : "初始未发版";

  const ro = detail.readonly || {};
  const roFacts = [
    ["镜像", ro.image || "—"],
    ["路由", ro.llm_route || "—"],
    ["协议", ro.llm_api || "—"],
  ];
  $("p-readonly").replaceChildren(
    ...roFacts.map(([k, v]) =>
      el("span", { class: "readonly-item" }, el("span", { class: "muted", text: k }), el("code", { text: v }))
    )
  );

  formEl.elements.display_name.value = detail.display_name || "";
  formEl.elements.description.value = detail.description || "";
  formEl.elements.llm_display_name.value = detail.llm_display_name || "";
  formEl.elements.llm_base_url.value = detail.llm_base_url || "";
  renderApiKeyOptions(detail.available_api_key_envs, detail.llm_api_key_env || "");
  formEl.elements.plugin_registry.value = detail.plugin_registry || "";
  formEl.elements.plugin_index_url.value = detail.plugin_index_url || "";
  pluginDetailsEl.open = Boolean(detail.plugin_registry || detail.plugin_index_url);

  clearProbeState();

  modelsContainer.replaceChildren(...(detail.models || []).map((m) => makeModelRow(m)));
  syncDefaultModelOptions(detail.default_model);
  mcpsContainer.replaceChildren(...(detail.mcp_servers || []).map((m) => makeMcpRow(m)));

  currentSkills = (detail.skills || []).map((s) => ({ name: s.name, content: s.content }));
  selectedSkillIndex = currentSkills.length ? 0 : -1;
  skillViewMode = "edit";
  renderSkillEditor();

  const releasesBody = $("p-releases");
  const releases = detail.releases || [];
  releasesBody.replaceChildren(
    ...(releases.length
      ? releases.map((rel) => {
          const actor = formatActor(rel.created_by);
          return el(
            "article",
            { class: rel.active ? "release-card is-active" : "release-card" },
            el("span", { class: "release-dot", "aria-hidden": "true" }),
            el(
              "div",
              { class: "release-main" },
              el(
                "div",
                { class: "release-head" },
                el("strong", { class: "release-ver", text: rel.version }),
                rel.active
                  ? el("span", { class: "badge badge-ok", text: "生效中" })
                  : el("span", { class: "badge", text: "历史" }),
                el("span", { class: "release-note", text: rel.note || "无发版说明" })
              ),
              el(
                "div",
                { class: "release-meta" },
                el("span", { text: `${fmtTime(rel.created_at)} · ${actor.text}`, title: actor.title }),
                el("span", { class: "release-pill", text: `${rel.model_count} 模型` }),
                el("span", { class: "release-pill", text: `${rel.mcp_count} MCP` }),
                el("span", { class: "release-pill", text: `${rel.skill_count} 技能` })
              )
            ),
            el(
              "div",
              { class: "release-actions" },
              rel.active
                ? el("span", { class: "muted", text: "当前使用中" })
                : [
                    el("button", {
                      class: "btn btn-small",
                      type: "button",
                      text: "回滚",
                      onclick: () => rollbackTo(rel.version),
                    }),
                    el("button", {
                      class: "btn btn-small btn-danger",
                      type: "button",
                      text: "删除",
                      onclick: (event) => deleteRelease(rel.version, event.currentTarget),
                    }),
                  ]
            )
          );
        })
      : [el("p", { class: "muted", text: "尚未生成版本快照；首次保存会自动备份原版本为 v1。" })])
  );
}

function renderBrokenRole(role, reason) {
  currentRole = role;
  dirty = false;
  setEditorVisible(false);
  $("p-active-ver").textContent = "加载失败";
  showError(
    errorEl,
    new Error(`角色「${role}」的 preset.yaml 无法加载（${reason}），请在服务器上修复后再刷新。`)
  );
}

async function selectRole(role) {
  clearBanners();
  const summary = roleSummaries.get(role);
  if (summary && summary.error) {
    renderBrokenRole(role, summary.error);
    return;
  }
  const detail = await getJson(`/api/admin/presets/${encodeURIComponent(role)}`);
  if (detail === null) return;
  renderDetail(detail);
}

async function deleteRelease(version, button) {
  const role = currentRole;
  if (!role || !window.confirm(`永久删除角色「${role}」的历史快照 ${version}？删除后无法回滚到该版本。`)) return;
  clearBanners();
  button.disabled = true;
  try {
    const result = await sendJson(
      `/api/admin/presets/${encodeURIComponent(role)}/releases/${encodeURIComponent(version)}`, "DELETE"
    );
    if (result === null || !button.isConnected) return;
    const card = button.closest(".release-card");
    if (card) card.remove();
    if (!$("p-releases").children.length) {
      $("p-releases").append(el("p", { class: "muted", text: "尚未生成版本快照；首次保存会自动备份原版本为 v1。" }));
    }
    showNotice(`已删除历史快照 ${version}。`);
  } catch (err) {
    if (button.isConnected) showError(errorEl, err);
  } finally {
    button.disabled = false;
  }
}

async function rollbackTo(version) {
  if (!currentRole) return;
  const note = dirty
    ? `当前表单有未保存的修改；确认丢弃它们并将角色「${currentRole}」回滚到 ${version}？`
    : `确认将角色「${currentRole}」回滚到 ${version}？运行中容器不会被打断，休眠或新建容器下次启动生效。`;
  if (!window.confirm(note)) {
    return;
  }
  clearBanners();
  try {
    const res = await sendJson(
      `/api/admin/presets/${encodeURIComponent(currentRole)}/rollback`,
      "POST",
      { version }
    );
    if (res === null) return;
    renderDetail(res.preset);
    showNotice(`已回滚到 ${version}。`, { allowRoleSleep: true });
  } catch (err) {
    showError(errorEl, err);
  }
}

function parseSlugFromFilename(filename) {
  const base = filename
    .replace(/\.md$/i, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return base.slice(0, 64).replace(/-+$/, "");
}

function wireEvents() {
  if (initialized) return;
  initialized = true;

  roleSelect.addEventListener("change", () => {
    const chosen = roleSelect.value;
    if (chosen === currentRole) return;
    if (dirty && !window.confirm("当前角色有未发布的修改，切换角色将丢失这些修改，确定吗？")) {
      roleSelect.value = currentRole;
      return;
    }
    selectRole(chosen).catch((err) => showError(errorEl, err));
  });

  // Track edits on every control in the form except the "new skill name" box.
  formEl.addEventListener("input", (event) => {
    if (event.target && event.target.id === "p-new-skill-name") return;
    markDirty();
  });
  formEl.addEventListener("change", (event) => {
    if (event.target && (event.target.id === "p-new-skill-name" || event.target.id === "p-skill-upload")) {
      return;
    }
    markDirty();
  });

  // Never let Enter in a single-line input publish a release by accident.
  formEl.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const tag = event.target && event.target.tagName;
    if (tag === "INPUT") {
      event.preventDefault();
    }
  });

  // If a control inside the collapsed plugin <details> fails native validation,
  // expand it first so the browser does not swallow the validation prompt silently.
  formEl.addEventListener(
    "invalid",
    (event) => {
      const target = event.target;
      if (target instanceof HTMLElement && pluginDetailsEl.contains(target) && !pluginDetailsEl.open) {
        pluginDetailsEl.open = true;
        window.requestAnimationFrame(() => {
          target.focus();
          if (typeof target.reportValidity === "function") target.reportValidity();
        });
      }
    },
    true
  );

  // Clear stale probe state whenever the admin edits the upstream URL or key env.
  formEl.elements.llm_base_url.addEventListener("input", clearProbeState);
  apiKeyEnvSelect.addEventListener("change", clearProbeState);

  $("p-add-model").addEventListener("click", () => {
    modelsContainer.append(makeModelRow({ id: "", name: "", context_window: 65536, max_tokens: 8192 }));
    syncDefaultModelOptions();
    markDirty();
  });

  probeBtn.addEventListener("click", async () => {
    if (!currentRole) return;
    clearBanners();
    const baseUrl = formEl.elements.llm_base_url.value.trim();
    const apiKeyEnv = apiKeyEnvSelect.value.trim();
    if (!baseUrl || !apiKeyEnv) {
      setProbeStatus("bad", "请先填写上游模型接口并选择密钥环境变量。");
      return;
    }
    probeBtn.disabled = true;
    const prevLabel = probeBtn.textContent;
    probeBtn.textContent = "测试中…";
    try {
      const res = await sendJson(
        `/api/admin/presets/${encodeURIComponent(currentRole)}/probe-models`,
        "POST",
        { base_url: baseUrl, api_key_env: apiKeyEnv }
      );
      if (res === null) return;
      if (!res.ok) {
        lastProbeModels = null;
        openPickerBtn.hidden = true;
        setProbeStatus("bad", res.error || "探测失败");
        return;
      }
      lastProbeModels = res.models || [];
      openPickerBtn.hidden = lastProbeModels.length === 0;
      setProbeStatus(
        "ok",
        `上游连通成功（HTTP ${res.status_code}，耗时 ${res.latency_ms} ms），共返回 ${lastProbeModels.length} 个模型。`
      );
      if (lastProbeModels.length > 0) {
        openModelPicker();
      }
    } catch (err) {
      lastProbeModels = null;
      openPickerBtn.hidden = true;
      setProbeStatus("bad", err && err.message ? err.message : String(err));
    } finally {
      probeBtn.disabled = false;
      probeBtn.textContent = prevLabel;
    }
  });

  openPickerBtn.addEventListener("click", openModelPicker);
  modelPickerSearch.addEventListener("input", renderPickerItems);
  $("mp-select-all").addEventListener("click", () => {
    for (const m of visiblePickerModels()) pickerSelection.add(m.id);
    renderPickerItems();
  });
  $("mp-clear").addEventListener("click", () => {
    pickerSelection.clear();
    renderPickerItems();
  });
  $("mp-only-selected").addEventListener("click", () => {
    pickerOnlySelected = !pickerOnlySelected;
    renderPickerItems();
  });
  $("mp-cancel").addEventListener("click", () => modelPickerDialog.close());
  $("mp-apply").addEventListener("click", () => {
    if (!lastProbeModels) return;
    const probedIds = new Set(lastProbeModels.map((m) => m.id));
    const existingRows = readModelRows();
    const keptRows = [];
    const seen = new Set();
    for (const row of existingRows) {
      if (!row.id) continue;
      if (probedIds.has(row.id) && !pickerSelection.has(row.id)) {
        continue;
      }
      keptRows.push(row);
      seen.add(row.id);
    }
    for (const m of lastProbeModels) {
      if (!pickerSelection.has(m.id) || seen.has(m.id)) continue;
      keptRows.push({
        id: m.id,
        name: m.name || m.id,
        context_window: m.context_window || 65536,
        max_tokens: m.max_tokens || 8192,
      });
      seen.add(m.id);
    }
    modelsContainer.replaceChildren(...keptRows.map((m) => makeModelRow(m)));
    syncDefaultModelOptions();
    markDirty();
    modelPickerDialog.close();
  });

  skillEditBtn.addEventListener("click", () => {
    syncActiveSkillBuffer();
    setSkillViewMode("edit");
    renderSkillEditor();
  });

  skillPreviewBtn.addEventListener("click", () => {
    syncActiveSkillBuffer();
    setSkillViewMode("preview");
    renderSkillEditor();
  });

  $("p-add-mcp").addEventListener("click", () => {
    mcpsContainer.append(makeMcpRow({ name: "", url: "", headers: {} }));
    markDirty();
  });

  $("p-new-skill").addEventListener("click", () => {
    clearBanners();
    syncActiveSkillBuffer();
    const input = $("p-new-skill-name");
    const slug = input.value.trim();
    if (!DSH_SKILL_NAME_RE.test(slug) || slug.length > 64) {
      showError(errorEl, new Error("技能标识只能是小写字母和数字，用单个连字符分段，最长 64 字符（如 coding-guide）"));
      return;
    }
    if (currentSkills.some((s) => s.name === slug)) {
      selectedSkillIndex = currentSkills.findIndex((s) => s.name === slug);
      renderSkillEditor();
      return;
    }
    currentSkills.push({ name: slug, content: DEFAULT_SKILL_TEMPLATE(slug) });
    selectedSkillIndex = currentSkills.length - 1;
    input.value = "";
    markDirty();
    renderSkillEditor();
  });

  $("p-skill-upload").addEventListener("change", async (event) => {
    clearBanners();
    const file = event.target.files && event.target.files[0];
    event.target.value = "";
    if (!file) return;
    const text = await file.text();
    syncActiveSkillBuffer();
    const typed = $("p-new-skill-name").value.trim();
    const fmMatch = text.match(/^---\r?\n[\s\S]*?^name:\s*["']?([a-z0-9]+(?:-[a-z0-9]+)*)["']?\s*$/m);
    const slug = typed || (fmMatch && fmMatch[1]) || parseSlugFromFilename(file.name);
    if (!DSH_SKILL_NAME_RE.test(slug) || slug.length > 64) {
      showError(errorEl, new Error("无法从文件推断合法的技能标识，请先在输入框填写小写字母、数字和连字符"));
      return;
    }
    const existing = currentSkills.findIndex((s) => s.name === slug);
    if (existing >= 0) {
      currentSkills[existing].content = text;
      selectedSkillIndex = existing;
    } else {
      currentSkills.push({ name: slug, content: text });
      selectedSkillIndex = currentSkills.length - 1;
    }
    $("p-new-skill-name").value = "";
    markDirty();
    renderSkillEditor();
  });

  deleteSkillBtn.addEventListener("click", () => {
    if (selectedSkillIndex < 0 || selectedSkillIndex >= currentSkills.length) return;
    currentSkills.splice(selectedSkillIndex, 1);
    selectedSkillIndex = currentSkills.length ? Math.min(selectedSkillIndex, currentSkills.length - 1) : -1;
    markDirty();
    renderSkillEditor();
  });

  formEl.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!currentRole) return;
    clearBanners();
    syncActiveSkillBuffer();
    try {
      const models = readModelRows();
      for (const { id, context_window: ctx, max_tokens: max, thinking } of models) {
        if (!Number.isInteger(ctx) || ctx <= 0 || !Number.isInteger(max) || max <= 0) {
          throw new Error(`模型 ${id || "(未命名)"} 的窗口或最大输出必须是正整数`);
        }
        if (thinking && !thinking.levels.some(level => level !== "off")) {
          throw new Error(`模型 ${id} 请至少选择一个开启的思考档位`);
        }
      }
      if (!models.length) {
        throw new Error("至少保留一个可用模型");
      }
      const defaultModel = defaultModelSelect.value;
      if (!defaultModel || !models.some((m) => m.id === defaultModel)) {
        throw new Error("请先从当前模型列表中选择默认模型");
      }
      const mcpServers = [...mcpsContainer.querySelectorAll(".preset-row")].map((row) => ({
        name: row.querySelector('input[data-field="name"]').value.trim(),
        transport: "streamable-http",
        url: row.querySelector('input[data-field="url"]').value.trim(),
        headers: parseHeadersText(row.querySelector('textarea[data-field="headers"]').value),
      }));
      if (
        !window.confirm(
          `确认保存并发布角色「${currentRole}」的新版本？运行中的容器不会被打断，休眠或新建容器下次启动生效。`
        )
      ) {
        return;
      }
      const payload = {
        display_name: formEl.elements.display_name.value.trim(),
        description: formEl.elements.description.value.trim(),
        llm_display_name: formEl.elements.llm_display_name.value.trim(),
        llm_base_url: formEl.elements.llm_base_url.value.trim(),
        llm_api_key_env: apiKeyEnvSelect.value.trim(),
        default_model: defaultModel,
        models,
        mcp_servers: mcpServers,
        skills: currentSkills.map((s) => ({ name: s.name, content: s.content })),
        plugin_registry: formEl.elements.plugin_registry.value.trim() || null,
        plugin_index_url: formEl.elements.plugin_index_url.value.trim() || null,
        note: $("p-note").value.trim(),
      };
      const res = await sendJson(`/api/admin/presets/${encodeURIComponent(currentRole)}`, "PUT", payload);
      if (res === null) return;
      $("p-note").value = "";
      renderDetail(res.preset);
      showNotice(`已发布新版本 ${res.published.version}。`, { allowRoleSleep: true });
    } catch (err) {
      showError(errorEl, err);
    }
  });

  if (noticeSleepBtn) {
    noticeSleepBtn.addEventListener("click", async () => {
      noticeSleepBtn.disabled = true;
      try {
        const message = await sleepIdleRole(currentRole);
        if (message) showNotice(message);
      } catch (err) {
        showError(errorEl, err);
      } finally {
        noticeSleepBtn.disabled = false;
      }
    });
  }
}

export async function loadPresets(nameOf) {
  if (typeof nameOf === "function") {
    resolveActorName = nameOf;
  }
  wireEvents();
  clearBanners();
  const data = await getJson("/api/admin/presets");
  if (data === null) return;
  const list = data.presets || [];
  roleSummaries = new Map(list.map((item) => [item.name, item]));
  roleSelect.replaceChildren(
    ...list.map((item) => {
      let label = item.name;
      if (item.error) label = `${item.name}（加载失败）`;
      else if (item.display_name && item.display_name !== item.name) {
        label = `${item.name} · ${item.display_name}`;
      }
      return el("option", { value: item.name, text: label });
    })
  );
  if (!list.length) {
    currentRole = "";
    dirty = false;
    setEditorVisible(false);
    $("p-active-ver").textContent = "";
    showError(errorEl, new Error("未找到任何角色预设目录"));
    return;
  }
  const target = list.some((item) => item.name === currentRole) ? currentRole : list[0].name;
  roleSelect.value = target;
  await selectRole(target);
}
