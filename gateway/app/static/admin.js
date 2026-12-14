// The admin console: containers, tokens, accounts, presets and the audit trail on one page.
// Nothing here polls: each view loads when it is opened and when "刷新" is pressed.
import { hasUnsavedPresetChanges, loadPresets } from "./admin_presets.js";
import {
  $,
  el,
  emptyRow,
  fill,
  fmtCompact,
  fmtDuration,
  fmtInt,
  fmtShort,
  fmtTime,
  getJson,
  localToIso,
  qs,
  sendJson,
  showError,
} from "./shared.js";

const errorEl = $("error");
const metaEl = $("meta");
const VIEWS = ["containers", "tokens", "accounts", "presets", "audit"];
// The functions are declared below; this table only has to exist by the first refresh().
const LOADERS = {
  containers: () => loadContainers(),
  tokens: () => loadTokens(),
  accounts: () => loadAccounts(),
  presets: async () => {
    await ensureAccounts();
    await loadPresets(nameOf);
  },
  audit: () => loadAudit(),
};

let activeView = currentView();

function currentView() {
  const name = location.hash.replace(/^#/, "");
  return VIEWS.includes(name) ? name : VIEWS[0];
}

function showView(name) {
  activeView = name;
  for (const key of VIEWS) {
    $("view-" + key).hidden = key !== name;
    $("tab-" + key).classList.toggle("active", key === name);
  }
}

async function refresh() {
  const name = currentView();
  errorEl.hidden = true;
  try {
    await LOADERS[name]();
    metaEl.textContent = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })} · 不自动刷新`;
  } catch (err) {
    showError(errorEl, err);
    metaEl.textContent = "显示的是上一次成功获取的数据";
  }
}

function leavePresetsAllowed() {
  return (
    activeView !== "presets" ||
    !hasUnsavedPresetChanges() ||
    window.confirm("当前预设还有未发布的修改，继续将丢失这些修改，确定吗？")
  );
}

window.addEventListener("hashchange", () => {
  const next = currentView();
  if (next !== activeView && !leavePresetsAllowed()) {
    history.replaceState(null, "", "#" + activeView);
    return;
  }
  showView(next);
  refresh();
});
$("refresh").addEventListener("click", () => {
  if (!leavePresetsAllowed()) return;
  refresh();
});

// --- accounts, as every other view names them ---------------------------------------
//
// The API keys on ``user_id``; people read names. The account list is fetched once per
// page load (again whenever the accounts tab reloads it) and answered from memory after.

let accounts = null; // null until the first fetch; [] when the provider lists no accounts
let roles = [];

const displayTitle = (user) => user.full_name || user.id_number_masked || user.user_id;

async function ensureAccounts() {
  if (accounts === null) {
    try {
      const data = await getJson("/api/admin/users");
      accounts = data === null ? [] : data.users;
    } catch (_err) {
      // No account list on this deployment (an SSO-style provider): ids are shown as they are.
      accounts = [];
    }
  }
  return accounts;
}

async function ensureRoles() {
  if (!roles.length) {
    try {
      const data = await getJson("/api/admin/roles");
      roles = data === null ? [] : data.roles;
    } catch (_err) {
      roles = [];
    }
  }
  return roles;
}

// An id with no account to name it (a deleted account, a template) is shown as it is.
function nameOf(userId) {
  const user = accounts && accounts.find((item) => item.user_id === userId);
  return (user && displayTitle(user)) || userId || "—";
}

// An audit row names its subject by whichever the event recorded: the id, or the
// login name (which for a self-registered account is an ID number).
function subjectOf(value) {
  const user = accounts && accounts.find((item) => item.user_id === value);
  return user ? { text: displayTitle(user), title: value } : { text: value || "—", title: undefined };
}

// --- containers (read-only) ----------------------------------------------------

const STATE = {
  running: ["运行中", "badge-ok"],
  exited: ["已休眠", ""],
  created: ["已创建", ""],
  dead: ["已失效", "badge-bad"],
  paused: ["已暂停", "badge-warn"],
  restarting: ["重启中", "badge-warn"],
  removing: ["移除中", "badge-warn"],
};
const PROBE = { idle: "无运行任务", busy: "任务运行中", unknown: "无法确认" };

async function loadContainers() {
  const [data] = await Promise.all([getJson("/api/admin/overview"), ensureAccounts()]);
  if (data === null) return;
  $("c-running").textContent = `${data.totals.running} / ${data.capacity}`;
  $("c-stopped").textContent = String(data.totals.stopped);
  $("c-evictions").textContent = fmtInt(data.lru_evictions_total);

  const reaper = data.reaper;
  const activity = reaper && reaper.activity;
  if (activity) {
    $("c-skips").textContent = String(activity.probe_skips);
    $("c-skips-note").textContent =
      `任务运行中 ${activity.skips_busy} · 无法确认 ${activity.skips_unknown} · 共探测 ${activity.probes} 次`;
  } else {
    $("c-skips").textContent = "—";
    $("c-skips-note").textContent = "";
  }
  if (!reaper) {
    $("c-reaper").textContent = "未装配";
    $("c-reaper-note").textContent = "";
  } else if (reaper.error) {
    $("c-reaper").textContent = "异常退出";
    $("c-reaper-note").textContent = `${reaper.error} · 重启网关前不会回收任何容器`;
  } else if (!reaper.running) {
    $("c-reaper").textContent = "已停用";
    $("c-reaper-note").textContent = "容器将保持运行，直到手动停止";
  } else {
    $("c-reaper").textContent = "运行中";
    $("c-reaper-note").textContent =
      `每 ${reaper.interval_seconds} 秒巡检 · 空闲 ${reaper.idle_stop_minutes} 分钟休眠 · ` +
      `停机 ${reaper.stopped_remove_hours} 小时清壳`;
  }

  const body = $("containers");
  body.replaceChildren(
    ...data.containers.map((item) => {
      const [label, tone] = STATE[item.state] || [item.state, "badge-warn"];
      const inFlight =
        item.open_streams > 0
          ? `${item.active_requests ?? 0}（长连接 ${item.open_streams}）`
          : String(item.active_requests ?? item.in_flight);
      return el(
        "tr",
        null,
        el("td", { text: nameOf(item.user_id), title: item.user_id }),
        el("td", { text: item.role || "—" }),
        el("td", null, el("span", { class: "badge " + tone, text: label })),
        el("td", { text: fmtDuration(item.current_run_seconds) }),
        el("td", { text: fmtDuration(item.total_run_seconds) }),
        // Thirteen columns: times are short here, with the full timestamp on hover.
        el("td", { text: fmtShort(item.last_active), title: fmtTime(item.last_active) }),
        el("td", { text: fmtDuration(item.idle_seconds) }),
        el("td", { text: inFlight }),
        el("td", {
          text: item.last_probe
            ? `${PROBE[item.last_probe.verdict] || item.last_probe.verdict} · ${fmtShort(item.last_probe.at)}`
            : "—",
          title: item.last_probe ? fmtTime(item.last_probe.at) : undefined,
        }),
        // The badge sits inside the cell, as the state's does: on the cell itself it
        // would turn the whole cell into a pill.
        el(
          "td",
          null,
          el("span", {
            class: item.companion_online ? "badge badge-ok" : "badge",
            text: item.companion_online === null ? "—" : item.companion_online ? "在线" : "离线",
          })
        ),
        el("td", { text: item.preset_hash ? item.preset_hash.slice(0, 12) : "—", title: item.preset_hash || undefined }),
        el("td", { text: fmtShort(item.created_at), title: fmtTime(item.created_at) }),
        el("td", { text: fmtShort(item.finished_at), title: fmtTime(item.finished_at) })
      );
    })
  );
  if (!data.containers.length) body.append(emptyRow("还没有容器"));
}

// --- tokens ---------------------------------------------------------------------

let tokenOffset = 0;

// The filter form as query parameters. ``withTime`` off gives the same filters
// without the time range: the cards for today and this month bring their own.
function tokenParams(withTime) {
  const form = new FormData($("t-filters"));
  const params = {
    user_id: String(form.get("user_id")).trim(),
    role: String(form.get("role")).trim(),
    model: String(form.get("model")).trim(),
    source_type: String(form.get("source_type")),
    sort_by: String(form.get("sort_by")),
    limit: Number(form.get("limit")),
  };
  if (withTime) {
    const start = localToIso(String(form.get("start")));
    const end = localToIso(String(form.get("end")));
    if (start) params.start = start;
    if (end) params.end = end;
  }
  return params;
}

function usageQuery(params) {
  return "/api/admin/llm/usage" + qs(params);
}

// The account filter offers names; the API still receives the id behind the chosen one.
function fillAccountSelect() {
  const select = $("t-filters").elements.user_id;
  const current = select.value;
  select.replaceChildren(
    el("option", { value: "", text: "全部" }),
    ...accounts.map((user) =>
      el("option", {
        value: user.user_id,
        // The department tells apart two people with the same name.
        text: user.full_name && user.department ? `${user.full_name} · ${user.department}` : displayTitle(user),
        title: user.id_number_masked,
      })
    )
  );
  select.value = [...select.options].some((option) => option.value === current) ? current : "";
}

function barList(container, rows, key, labelOf = (value) => value) {
  const top = rows.slice(0, 8);
  const max = top.length ? top[0].total_tokens : 0;
  container.replaceChildren(
    ...top.map((row) => {
      const percent = max ? Math.max(1, Math.round((row.total_tokens / max) * 100)) : 0;
      return el(
        "div",
        { class: "bar-row" },
        el("span", { class: "bar-label", text: labelOf(row[key]) || "—", title: row[key] || "" }),
        el("span", { class: "bar-track" }, el("span", { class: "bar-fill", style: `width:${percent}%` })),
        el("span", { class: "bar-value", text: `${fmtCompact(row.total_tokens)} · ${row.request_count} 次` })
      );
    })
  );
  if (!top.length) container.append(el("p", { class: "muted", text: "当前筛选下没有数据" }));
}

function cell(text, className, title) {
  return el("td", { class: className, text, title });
}

function usageRows(items) {
  if (!items.length) return [emptyRow("当前筛选下没有记录")];
  return items.map((item) => {
    // Booked without a usage figure: 499 the client went away, 502 the upstream gave none.
    const unmetered = item.status_code !== 200;
    return el(
      "tr",
      null,
      cell(fmtTime(item.created_at)),
      cell(nameOf(item.user_id), undefined, item.user_id),
      cell(item.role),
      cell(item.source_type === "template" ? "模板" : "员工"),
      cell(item.model),
      cell(fmtInt(item.prompt_tokens), "num"),
      cell(fmtInt(item.completion_tokens), "num"),
      cell(fmtInt(item.cached_tokens), "num"),
      cell(fmtInt(item.total_tokens), "num"),
      cell(`${fmtInt(item.latency_ms)} ms`, "num"),
      unmetered
        ? el("td", null, el("span", { class: "badge badge-warn", text: `${item.status_code} 未计量` }))
        : cell("200")
    );
  });
}

async function loadTokens() {
  const [page] = await Promise.all([
    getJson(usageQuery({ ...tokenParams(true), offset: tokenOffset })),
    ensureAccounts(),
  ]);
  if (page === null) return;
  fillAccountSelect();
  const summary = page.summary;
  $("t-total").textContent = fmtCompact(summary.total_tokens);
  $("t-total-note").textContent = `${fmtInt(summary.request_count)} 次请求 · 未计量 ${fmtInt(summary.unmetered_count)} 次`;
  $("t-streams").textContent = `进行中的模型请求 ${page.active_streams} 个`;
  $("t-metering").hidden = page.metering_enabled;
  $("t-metering").textContent = "计量已关闭：不记用量、不限额；转发与鉴权照常。";

  // "Today" and "this month" begin where the quota's own day and month do,
  // not at midnight in the browser's zone.
  const windows = page.quota_windows;
  if (windows) {
    const same = tokenParams(false);
    delete same.sort_by;
    delete same.limit;
    const [day, month] = await Promise.all([
      getJson(usageQuery({ ...same, start: windows.day_start, limit: 1 })),
      getJson(usageQuery({ ...same, start: windows.month_start, limit: 1 })),
    ]);
    if (day === null || month === null) return;
    $("t-day").textContent = fmtCompact(day.summary.total_tokens);
    $("t-day-note").textContent = `${fmtInt(day.summary.request_count)} 次请求 · 自 ${fmtTime(windows.day_start)} 起`;
    $("t-month").textContent = fmtCompact(month.summary.total_tokens);
    $("t-month-note").textContent = `${fmtInt(month.summary.request_count)} 次请求 · 自 ${fmtTime(windows.month_start)} 起`;
  }

  barList($("t-by-role"), page.by_role, "role");
  barList($("t-by-model"), page.by_model, "model");
  barList($("t-by-user"), page.by_user, "user_id", nameOf);
  $("t-rows").replaceChildren(...usageRows(page.items));
  $("t-offset").textContent = page.items.length
    ? `第 ${page.offset + 1} ~ ${page.offset + page.items.length} 条`
    : "";
  $("t-prev").disabled = page.offset === 0;
  $("t-next").disabled = page.items.length < page.limit;

  await loadQuotas();
}

$("t-filters").addEventListener("submit", (event) => {
  event.preventDefault();
  tokenOffset = 0;
  refresh();
});
$("t-reset").addEventListener("click", () => {
  $("t-filters").reset();
  tokenOffset = 0;
  refresh();
});
$("t-prev").addEventListener("click", () => {
  const limit = Number(new FormData($("t-filters")).get("limit"));
  tokenOffset = Math.max(0, tokenOffset - limit);
  refresh();
});
$("t-next").addEventListener("click", () => {
  const limit = Number(new FormData($("t-filters")).get("limit"));
  tokenOffset += limit;
  refresh();
});

// --- quotas ----------------------------------------------------------------------

const emptyLimitText = (scope) => (scope === "role" ? "不限" : "继承角色额度");
const limitText = (value, scope) => (value === null ? emptyLimitText(scope) : fmtInt(value));

async function loadQuotas() {
  const data = await getJson("/api/admin/quotas");
  if (data === null) return;
  const body = $("q-rows");
  body.replaceChildren(
    ...data.quotas.map((quota) =>
      el(
        "tr",
        null,
        el("td", { text: quota.scope_type === "role" ? "角色" : "个人" }),
        // A personal quota is keyed by id; the name is what tells quotas apart.
        el("td", {
          text: quota.scope_type === "role" ? quota.scope_key : nameOf(quota.scope_key),
          title: quota.scope_type === "role" ? undefined : quota.scope_key,
        }),
        el("td", { class: "num", text: limitText(quota.daily_limit_tokens, quota.scope_type) }),
        el("td", { class: "num", text: limitText(quota.monthly_limit_tokens, quota.scope_type) }),
        el("td", { text: nameOf(quota.updated_by) }),
        el("td", { text: fmtTime(quota.updated_at) }),
        el(
          "td",
          null,
          el("button", { class: "btn btn-small", type: "button", text: "编辑", onclick: () => openQuota(quota) }),
          " ",
          el("button", {
            class: "btn btn-small btn-danger",
            type: "button",
            text: "删除",
            onclick: () => removeQuota(quota),
          })
        )
      )
    )
  );
  if (!data.quotas.length) body.append(emptyRow("还没有配额：所有账号都不限额"));
}

const quotaDialog = $("quota-dialog");
const quotaForm = $("quota-form");

// The "object" box offers the roles, or the accounts by name; picking one fills in
// the key the API expects.
async function fillQuotaOptions(scope) {
  quotaForm.elements.daily.placeholder = emptyLimitText(scope);
  quotaForm.elements.monthly.placeholder = emptyLimitText(scope);
  const options =
    scope === "role"
      ? (await ensureRoles()).map((role) => el("option", { value: role.name, text: role.display_name || role.name }))
      : (await ensureAccounts()).map((user) => el("option", { value: user.user_id, text: displayTitle(user) }));
  $("quota-options").replaceChildren(...options);
}

quotaForm.elements.scope_type.addEventListener("change", (event) => fillQuotaOptions(event.target.value));

function openQuota(quota) {
  quotaForm.reset();
  quotaForm.elements.scope_type.disabled = Boolean(quota);
  quotaForm.elements.scope_key.disabled = Boolean(quota);
  const scope = quota ? quota.scope_type : quotaForm.elements.scope_type.value;
  if (quota) {
    quotaForm.elements.scope_type.value = scope;
    quotaForm.elements.scope_key.value = quota.scope_key;
    quotaForm.elements.daily.value = quota.daily_limit_tokens ?? "";
    quotaForm.elements.monthly.value = quota.monthly_limit_tokens ?? "";
  }
  void fillQuotaOptions(scope);
  $("quota-title").textContent = quota ? `配额：${quota.scope_key}` : "新增配额";
  $("quota-error").hidden = true;
  quotaDialog.showModal();
}

$("q-new").addEventListener("click", () => openQuota(null));
$("quota-cancel").addEventListener("click", () => quotaDialog.close());

quotaForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = quotaForm.elements;
  // The API replaces the whole policy and refuses a body with one limit
  // missing: both always go in. Null removes the limit set by this policy.
  const daily = String(form.daily.value).trim();
  const monthly = String(form.monthly.value).trim();
  const scope = `${form.scope_type.value}/${encodeURIComponent(form.scope_key.value.trim())}`;
  try {
    await sendJson(`/api/admin/quotas/${scope}`, "PUT", {
      daily_limit_tokens: daily === "" ? null : Number(daily),
      monthly_limit_tokens: monthly === "" ? null : Number(monthly),
    });
    quotaDialog.close();
    await refresh();
  } catch (err) {
    showError($("quota-error"), err);
  }
});

async function removeQuota(quota) {
  if (!confirm(`删除 ${quota.scope_key} 的配额？删除后它不再限额。`)) return;
  try {
    await sendJson(`/api/admin/quotas/${quota.scope_type}/${encodeURIComponent(quota.scope_key)}`, "DELETE");
    await refresh();
  } catch (err) {
    showError(errorEl, err);
  }
}

// --- accounts ----------------------------------------------------------------------

const accountDialog = $("account-dialog");
const accountForm = $("account-form");
const userDetail = $("user-detail");
let editing = null; // the account the dialog is changing, or null when creating
let detailUser = null; // the account the detail card shows

async function loadAccounts() {
  const [users, roleData] = await Promise.all([
    getJson("/api/admin/users"),
    getJson("/api/admin/roles"),
  ]);
  if (users === null || roleData === null) return;
  accounts = users.users;
  roles = roleData.roles;
  const body = $("a-rows");
  body.replaceChildren(...accounts.map(renderAccount));
  if (!accounts.length) body.append(emptyRow("还没有账号"));
  filterAccounts();

  fill(
    $("a-roles"),
    roles.map((role) => [role.name, role.display_name, role.description || "—", role.users])
  );
}

function renderAccount(user) {
  return el(
    "tr",
    {
      // What the search box matches against: everything the row knows about the account.
      "data-search": [
        user.full_name,
        user.department,
        user.id_number_masked,
        user.phone,
        user.role,
        user.is_disabled ? "已停用" : "正常",
      ]
        .join(" ")
        .toLowerCase(),
    },
    el("td", null, el("button", { class: "name-link", type: "button", text: displayTitle(user), title: "点击查看详情", onclick: () => openUserDetail(user) })),
    el("td", { text: user.department || "—" }),
    el("td", { text: user.role }),
    el("td", { text: user.is_admin ? "是" : "—" }),
    el("td", null, el("span", { class: "badge " + (user.is_disabled ? "badge-bad" : "badge-ok"), text: user.is_disabled ? "已停用" : "正常" })),
    el("td", { text: fmtTime(user.created_at) }),
    el("td", { text: fmtTime(user.last_login_at) }),
    el("td", null, el("button", { class: "btn btn-small", type: "button", text: "编辑", onclick: () => openAccount(user) }))
  );
}

// The box above the table narrows the rows to those matching what was typed.
function filterAccounts() {
  const needle = $("a-search").value.trim().toLowerCase();
  for (const row of $("a-rows").querySelectorAll("tr[data-search]")) {
    row.hidden = Boolean(needle) && !row.dataset.search.includes(needle);
  }
}

$("a-search").addEventListener("input", filterAccounts);

// The detail card opens in the corner of the page. Its button, Escape, or a click on
// the dimmed page outside it closes it.
function openUserDetail(user) {
  detailUser = user;
  $("user-detail-facts").replaceChildren(
    ...[
      ["姓名", user.full_name || "—"],
      ["部门", user.department || "—"],
      ["手机号", user.phone || "—"],
      ["身份证号", user.id_number_masked],
      // What containers, usage rows and audit entries are keyed by.
      ["账号代号", user.user_id],
      ["角色", user.role],
      ["管理员", user.is_admin ? "是" : "否"],
      ["状态", user.is_disabled ? "已停用" : "正常"],
      ["创建时间", fmtTime(user.created_at)],
      ["最近登录", fmtTime(user.last_login_at)],
    ].flatMap(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })])
  );
  userDetail.showModal();
}

$("user-detail-close").addEventListener("click", () => userDetail.close());
userDetail.addEventListener("click", (event) => {
  // A click outside the card reaches the dialog element itself.
  if (event.target === userDetail) userDetail.close();
});
$("user-detail-edit").addEventListener("click", () => {
  userDetail.close();
  openAccount(detailUser);
});

function openAccount(user) {
  editing = user || null;
  accountForm.reset();
  const form = accountForm.elements;
  $("account-id-number-field").hidden = Boolean(editing);
  $("account-password-confirm-field").hidden = Boolean(editing);
  form.id_number.disabled = Boolean(editing);
  form.password_confirm.disabled = Boolean(editing);
  for (const name of ["id_number", "password_confirm", "full_name", "department", "phone"]) {
    form[name].required = !editing;
  }
  form.password.required = !editing;
  $("account-password-label").textContent = editing ? "新密码（留空则不改）" : "密码";
  $("account-disabled-field").hidden = !editing;
  // The id is what an admin configures; the display name is added only when it says more.
  form.role.replaceChildren(
    ...roles.map((role) =>
      el("option", {
        value: role.name,
        text:
          role.display_name && role.display_name !== role.name
            ? `${role.name} · ${role.display_name}`
            : role.name,
      })
    )
  );
  if (editing) {
    form.role.value = editing.role;
    form.is_admin.checked = editing.is_admin;
    form.is_disabled.checked = editing.is_disabled;
    form.full_name.value = editing.full_name || "";
    form.department.value = editing.department || "";
    form.phone.value = editing.phone || "";
  }
  $("account-title").textContent = editing ? `编辑账号：${displayTitle(editing)}` : "新建账号";
  $("account-error").hidden = true;
  accountDialog.showModal();
}

$("a-new").addEventListener("click", () => openAccount(null));
$("account-cancel").addEventListener("click", () => accountDialog.close());

accountForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = accountForm.elements;
  const role = form.role.value;
  const profile = {
    full_name: form.full_name.value.trim(),
    department: form.department.value.trim(),
    phone: form.phone.value.trim(),
  };
  try {
    if (!editing) {
      await sendJson("/api/admin/users", "POST", {
        id_number: form.id_number.value.trim(),
        password_confirm: form.password_confirm.value,
        password: form.password.value,
        role,
        is_admin: form.is_admin.checked,
        ...profile,
      });
    } else {
      // Only the fields that changed; a password only when one was typed.
      const changes = {};
      if (role !== editing.role) changes.role = role;
      if (form.is_admin.checked !== editing.is_admin) changes.is_admin = form.is_admin.checked;
      if (form.is_disabled.checked !== editing.is_disabled) changes.is_disabled = form.is_disabled.checked;
      if (form.password.value) changes.password = form.password.value;
      for (const name of Object.keys(profile)) {
        if (profile[name] !== (editing[name] || "")) changes[name] = profile[name];
      }
      if (!Object.keys(changes).length) {
        accountDialog.close();
        return;
      }
      await sendJson(`/api/admin/users/${encodeURIComponent(editing.user_id)}`, "PATCH", changes);
    }
    accountDialog.close();
    await refresh();
  } catch (err) {
    showError($("account-error"), err);
  }
});

// --- audit -------------------------------------------------------------------------

const AUDIT_LIMIT = 50;
let auditOffset = 0;

async function loadAudit() {
  const form = new FormData($("au-filters"));
  const [data, known] = await Promise.all([
    sendJson("/api/admin/audit", "POST", {
      limit: AUDIT_LIMIT,
      offset: auditOffset,
      action: String(form.get("action")) || null,
      target: String(form.get("target")).trim() || null,
    }),
    getJson("/api/admin/audit/actions"),
    ensureAccounts(),
  ]);
  if (data === null || known === null) return;
  const select = $("au-filters").elements.action;
  select.replaceChildren(
    el("option", { value: "", text: "全部" }),
    ...known.actions.map((action) => el("option", { value: action, text: action }))
  );
  select.value = data.action || "";

  $("au-rows").replaceChildren(
    ...(data.items.length
      ? data.items.map((entry) => {
          const target = subjectOf(entry.target);
          return el(
            "tr",
            null,
            cell(fmtTime(entry.created_at)),
            cell(entry.actor_user_id ? nameOf(entry.actor_user_id) : "系统", undefined, entry.actor_user_id || undefined),
            cell(entry.action),
            cell(target.text, undefined, target.title),
            cell(entry.detail || "")
          );
        })
      : [emptyRow("没有记录")])
  );
  $("au-offset").textContent = data.items.length
    ? `第 ${data.offset + 1} ~ ${data.offset + data.items.length} 条`
    : "";
  $("au-prev").disabled = data.offset === 0;
  $("au-next").disabled = data.items.length < data.limit;
}

$("au-filters").addEventListener("submit", (event) => {
  event.preventDefault();
  auditOffset = 0;
  refresh();
});
$("au-reset").addEventListener("click", () => {
  $("au-filters").reset();
  auditOffset = 0;
  refresh();
});
$("au-prev").addEventListener("click", () => {
  auditOffset = Math.max(0, auditOffset - AUDIT_LIMIT);
  refresh();
});
$("au-next").addEventListener("click", () => {
  auditOffset += AUDIT_LIMIT;
  refresh();
});

// --- start ---------------------------------------------------------------------------

showView(currentView());
refresh();
