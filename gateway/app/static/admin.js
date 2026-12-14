// The admin console: containers, tokens, accounts, presets and the audit trail on one page.
// Nothing here polls: each view loads when it is opened and when "刷新" is pressed.
import { hasUnsavedPresetChanges, loadPresets } from "./admin_presets.js";
import {
  $,
  el,
  emptyRow,
  fill,
  fmtBytes,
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
  sleepIdleRole,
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

// --- containers & controlled ops --------------------------------------------------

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
const CONTAINER_STATE_LABEL = {
  running: "运行中",
  stopped: "已停机（有容器壳）",
  other: "存在容器壳",
  none: "无容器壳",
};

const diskAlertEl = $("disk-alert");
const opsNoticeEl = $("c-ops-notice");
const opsErrorEl = $("c-ops-error");
const roleBatchSelect = $("c-role-select");
const roleBatchBtn = $("c-role-sleep");
let containerRows = [];

function clearOpsBanners() {
  opsNoticeEl.hidden = true;
  opsErrorEl.hidden = true;
}

function showOpsNotice(text) {
  opsErrorEl.hidden = true;
  opsNoticeEl.textContent = text;
  opsNoticeEl.hidden = false;
}

function showOpsError(err) {
  opsNoticeEl.hidden = true;
  opsErrorEl.textContent = err.body?.detail || err.message || String(err);
  opsErrorEl.hidden = false;
}

function renderDiskAlert(disk) {
  if (!disk || disk.level === "ok") {
    diskAlertEl.hidden = true;
    return;
  }
  diskAlertEl.className = disk.level === "crit" ? "banner banner-bad" : "banner banner-warn";
  const label = disk.level === "crit" ? "严重告警" : "空间预警";
  diskAlertEl.textContent =
    `控制面宿主机磁盘 ${label}：已用 ${disk.used_percent}%（剩余 ${fmtBytes(disk.free_bytes)} / 总量 ${fmtBytes(disk.total_bytes)}），请及时清理或扩容。`;
  diskAlertEl.hidden = false;
}

function renderStoragePanel(storage) {
  const hostEl = $("s-host-disk");
  const refEl = $("s-vol-fs-ref");
  const scanBtn = $("s-scan");
  const scanNote = $("s-scan-note");
  const tbody = $("s-volumes");
  if (!storage) {
    hostEl.replaceChildren();
    refEl.textContent = "";
    tbody.replaceChildren(emptyRow("存储信息暂不可用"));
    return;
  }
  const hd = storage.host_disk;
  const levelLabel = hd.level === "crit" ? "严重告警" : hd.level === "warn" ? "高水位预警" : "正常";
  const levelClass = hd.level === "crit" ? "badge badge-bad" : hd.level === "warn" ? "badge badge-warn" : "badge badge-ok";
  hostEl.replaceChildren(
    el("dt", { text: "控制面目录（唯一告警源）" }),
    el("dd", { text: hd.path }),
    el("dt", { text: "磁盘占用" }),
    el(
      "dd",
      null,
      `${fmtBytes(hd.used_bytes)} / ${fmtBytes(hd.total_bytes)}（剩余 ${fmtBytes(hd.free_bytes)} · ${hd.used_percent}%） `,
      el("span", { class: levelClass, text: levelLabel })
    )
  );

  const fsSample = (storage.volumes || []).find((v) => v.fs_total_bytes !== null && v.fs_free_bytes !== null);
  refEl.textContent = fsSample
    ? `卷所在文件系统参考读数：总 ${fmtBytes(fsSample.fs_total_bytes)}，剩余 ${fmtBytes(fsSample.fs_free_bytes)}（Docker Desktop 上为虚拟盘容量，仅作参考，不参与告警判定）`
    : "卷所在文件系统参考读数：待扫描后显示（仅作参考，不参与告警判定）";

  const sc = storage.scanner;
  if (!sc) {
    scanBtn.disabled = true;
    scanNote.textContent = "扫描器未启用";
  } else if (sc.scanning) {
    scanBtn.disabled = true;
    scanNote.textContent = "正在后台扫描个人卷…稍后点击右上角刷新";
  } else if (sc.cooldown_remaining_seconds > 0) {
    scanBtn.disabled = false;
    scanNote.textContent = sc.last_scan_at
      ? `上次扫描：${fmtShort(sc.last_scan_at)}（冷却剩余 ${sc.cooldown_remaining_seconds} 秒）`
      : `冷却剩余 ${sc.cooldown_remaining_seconds} 秒`;
  } else {
    scanBtn.disabled = false;
    scanNote.textContent = sc.last_scan_at ? `上次扫描：${fmtShort(sc.last_scan_at)}` : "尚未扫描";
  }

  const vols = storage.volumes || [];
  tbody.replaceChildren(
    ...vols.map((v) => {
      const delBtn = el("button", {
        class: "btn btn-small btn-danger",
        type: "button",
        text: "清理个人卷",
        disabled: !v.can_delete,
        title: v.can_delete ? "永久删除该个人卷（不可恢复）" : "请先停机并删除容器壳后再清理",
        onclick: () => openDeleteVolumeDialog(v),
      });
      const sizeText = v.error
        ? `扫描失败（${v.error}）`
        : v.bytes_used === null
          ? "待扫描"
          : fmtBytes(v.bytes_used);
      const sizeCell = el("td", { class: "num" });
      sizeCell.append(document.createTextNode(sizeText));
      if (v.high_usage) {
        sizeCell.append(document.createTextNode(" "), el("span", { class: "badge badge-warn", text: "偏大" }));
      }
      return el(
        "tr",
        null,
        el("td", { text: nameOf(v.user_id), title: v.user_id }),
        el("td", { text: v.user_id }),
        el("td", { text: v.volume_name }),
        el("td", { text: CONTAINER_STATE_LABEL[v.container_state] || v.container_state }),
        sizeCell,
        el("td", { class: "num", text: v.file_count === null ? "—" : fmtInt(v.file_count) }),
        el("td", { text: v.scanned_at ? fmtShort(v.scanned_at) : "—", title: v.scanned_at ? fmtTime(v.scanned_at) : undefined }),
        el("td", null, delBtn)
      );
    })
  );
  if (!vols.length) tbody.append(emptyRow("还没有个人卷"));
}

async function runContainerAction(url, body, okMessage) {
  clearOpsBanners();
  try {
    const res = await sendJson(url, "POST", body);
    if (res === null) return;
    showOpsNotice(okMessage);
    await refresh();
  } catch (err) {
    showOpsError(err);
  }
}

// Only build the actions for the open row. Fixed positioning escapes the scrolling table.
let activeOps = null;

function closeContainerActions(restoreFocus = false) {
  if (!activeOps) return;
  const { trigger, panel } = activeOps;
  activeOps = null;
  trigger.setAttribute("aria-expanded", "false");
  panel.remove();
  if (restoreFocus) trigger.focus({ preventScroll: true });
}

function toggleContainerActions(trigger, item, display) {
  const same = activeOps?.trigger === trigger;
  closeContainerActions();
  if (same) return;

  const root = `/api/admin/containers/${encodeURIComponent(item.user_id)}`;
  const panel = el("div", { class: "ops-panel", role: "group", "aria-label": "容器操作" },
    el("strong", { text: display, title: item.user_id })
  );
  function action(text, run, danger = false) {
    panel.append(el("button", {
      type: "button", class: danger ? "btn btn-danger" : "btn", text,
      onclick: () => {
        closeContainerActions(true);
        run();
      },
    }));
  }
  action("查看日志", () => openLogDialog(item.user_id));
  if (item.state === "running") {
    action("安全休眠", () => runContainerAction(`${root}/sleep`, undefined, `已安全休眠 ${display} 的容器。`));
    action("安全重启", () => runContainerAction(`${root}/restart`, undefined, `已安全重启 ${display} 的容器并应用最新预设。`));
    action("强制停止", () => {
      if (!window.confirm(`确定强制停止 ${display}（${item.user_id}）的容器？正在运行的对话会被立即中断，个人卷会保留。`)) return;
      runContainerAction(`${root}/force-stop`, { confirm: true, reason: "admin_console_force_stop" },
        `已强制停止 ${display} 的容器。`);
    }, true);
  } else if (["exited", "created", "dead"].includes(item.state)) {
    action("删除容器壳", () => {
      if (!window.confirm(`确定删除 ${display}（${item.user_id}）的已停止容器壳？个人卷数据会保留。`)) return;
      runContainerAction(`${root}/remove-shell`, { confirm: true }, `已删除 ${display} 的容器壳（个人卷已保留）。`);
    }, true);
  }

  trigger.after(panel);
  trigger.setAttribute("aria-expanded", "true");
  const rect = trigger.getBoundingClientRect();
  activeOps = { trigger, panel, rect };
  const below = rect.bottom + 5;
  const top = below + panel.offsetHeight <= window.innerHeight - 8 ? below : rect.top - panel.offsetHeight - 5;
  panel.style.top = `${Math.max(8, top)}px`;
  panel.style.left = `${Math.max(8, rect.right - panel.offsetWidth)}px`;
  panel.querySelector("button").focus({ preventScroll: true });
}

function dismissOutsideOps(event) {
  if (activeOps && !activeOps.trigger.parentElement.contains(event.target)) closeContainerActions();
}
document.addEventListener("pointerdown", dismissOutsideOps);
document.addEventListener("focusin", dismissOutsideOps);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeContainerActions(true);
});
window.addEventListener("resize", () => closeContainerActions());
document.addEventListener("scroll", (event) => {
  if (!activeOps || activeOps.panel.contains(event.target)) return;
  // A scroll queued before the click may arrive after the panel opens.
  const { trigger, rect } = activeOps;
  const current = trigger.getBoundingClientRect();
  if (current.top !== rect.top || current.left !== rect.left) closeContainerActions();
}, true);

async function loadContainers() {
  clearOpsBanners();
  const [data, storage] = await Promise.all([
    getJson("/api/admin/overview"),
    getJson("/api/admin/storage").catch(() => null),
    ensureAccounts(),
    ensureRoles(),
  ]);
  if (data === null) return;
  renderDiskAlert(data.disk_alert);

  const retentionDays = data.container_runs_retention_days || 90;
  $("c-total-run-th").title = `近 ${retentionDays} 天累计运行时长`;
  $("c-running").textContent = `${data.totals.running} / ${data.capacity}`;
  $("c-stopped").textContent = String(data.totals.stopped);
  $("c-evictions").textContent = fmtInt(data.lru_evictions_total);

  containerRows = data.containers;
  const counts = new Map(roles.map((r) => [r.name, 0]));
  for (const { role } of containerRows) {
    if (role) counts.set(role, (counts.get(role) || 0) + 1);
  }
  const prevRole = roleBatchSelect.value;
  roleBatchSelect.replaceChildren(
    el("option", { value: "", text: `全部角色（${containerRows.length}）` }),
    ...[...counts.keys()].sort().map((role) =>
      el("option", { value: role, text: `${role}（${counts.get(role)}）` })
    )
  );
  if (counts.has(prevRole)) roleBatchSelect.value = prevRole;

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

  renderContainerRows();
  renderStoragePanel(storage);
}

function updateRoleSleepButton() {
  const role = roleBatchSelect.value;
  roleBatchBtn.disabled = roleBatchSelect.disabled || !role ||
    !containerRows.some((item) => item.role === role && item.state === "running");
}

function renderContainerRows() {
  closeContainerActions();
  updateRoleSleepButton();
  const role = roleBatchSelect.value;
  const rows = role ? containerRows.filter((item) => item.role === role) : containerRows;
  const body = $("containers");
  body.replaceChildren(
    ...rows.map((item) => {
      const [label, tone] = STATE[item.state] || [item.state, "badge-warn"];
      const inFlight =
        item.open_streams > 0
          ? `${item.active_requests ?? 0}（长连接 ${item.open_streams}）`
          : String(item.active_requests ?? item.in_flight);
      const display = nameOf(item.user_id);
      const ops = el("button", {
        type: "button", class: "btn ops-trigger", text: "⋯",
        "aria-label": `${display} 的容器操作`, "aria-expanded": "false",
        onclick: () => toggleContainerActions(ops, item, display),
      });

      return el(
        "tr",
        null,
        el("td", { text: display, title: item.user_id }),
        el("td", { text: item.role || "—" }),
        el("td", null, el("span", { class: "badge " + tone, text: label })),
        el("td", { text: fmtDuration(item.current_run_seconds) }),
        el("td", { text: fmtDuration(item.total_run_seconds) }),
        // Wide table: timestamps stay short, full precision on hover.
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
        el("td", { text: fmtShort(item.finished_at), title: fmtTime(item.finished_at) }),
        el("td", { class: "ops-cell" }, ops)
      );
    })
  );
  if (!rows.length) body.append(emptyRow(role ? `角色「${role}」暂无容器` : "还没有容器"));
}

roleBatchSelect.addEventListener("change", () => {
  clearOpsBanners();
  renderContainerRows();
});

roleBatchBtn.addEventListener("click", async () => {
  if (!roleBatchSelect.value || roleBatchBtn.disabled) return;
  roleBatchSelect.disabled = true;
  roleBatchBtn.disabled = true;
  try {
    const message = await sleepIdleRole(roleBatchSelect.value);
    if (!message) return;
    await refresh();
    showOpsNotice(message);
  } catch (err) {
    showOpsError(err);
  } finally {
    roleBatchSelect.disabled = false;
    updateRoleSleepButton();
  }
});

$("s-scan").addEventListener("click", async () => {
  clearOpsBanners();
  try {
    const res = await sendJson("/api/admin/storage/scan", "POST");
    if (res === null) return;
    showOpsNotice("已启动后台个人卷体积扫描，请稍后点击右上角「刷新」查看最新排行。");
    await refresh();
  } catch (err) {
    showOpsError(err);
  }
});

// --- redacted container logs modal ------------------------------------------------

const logDialog = $("log-dialog");
let activeLogUserId = "";

async function fetchLogs() {
  if (!activeLogUserId) return;
  const lines = Number($("log-lines").value) || 200;
  $("log-error").hidden = true;
  $("log-meta").textContent = "读取中…";
  try {
    const data = await getJson(
      `/api/admin/containers/${encodeURIComponent(activeLogUserId)}/logs${qs({ lines })}`
    );
    if (data === null) return;
    $("log-content").textContent = data.logs || "（暂无日志输出）";
    $("log-meta").textContent = data.truncated
      ? `显示末尾（因体积限制已截断，最多 ${data.lines} 行 · 令牌与 Cookie 已脱敏）`
      : `最近 ${data.lines} 行（令牌与 Cookie 已脱敏）`;
  } catch (err) {
    showError($("log-error"), err);
    $("log-meta").textContent = "";
  }
}

function openLogDialog(userId) {
  activeLogUserId = userId;
  $("log-title").textContent = `容器尾部日志（已脱敏） · ${nameOf(userId)}`;
  $("log-content").textContent = "";
  logDialog.showModal();
  fetchLogs();
}

$("log-lines").addEventListener("change", () => fetchLogs());
$("log-refresh").addEventListener("click", () => fetchLogs());
$("log-close").addEventListener("click", () => logDialog.close());

// --- high-risk personal volume cleanup modal --------------------------------------

const deleteVolumeDialog = $("delete-volume-dialog");
const deleteVolumeForm = $("dv-form");
let pendingDeleteVolume = null;
let deletingVolume = false;

function openDeleteVolumeDialog(vol) {
  if (deletingVolume) return;
  pendingDeleteVolume = vol;
  const user = accounts && accounts.find((item) => item.user_id === vol.user_id);
  let accountBadge;
  if (!user) {
    accountBadge = el("span", { class: "badge", text: "无本地账号" });
  } else if (user.is_disabled) {
    accountBadge = el("span", { class: "badge", text: "已停用" });
  } else {
    accountBadge = el("span", { class: "badge badge-warn", text: "启用中（注意：仍在职账号）" });
  }
  $("dv-facts").replaceChildren(
    el("dt", { text: "目标用户" }),
    el("dd", { text: nameOf(vol.user_id) }),
    el("dt", { text: "账号 ID" }),
    el("dd", { text: vol.user_id }),
    el("dt", { text: "账号状态" }),
    el("dd", null, accountBadge),
    el("dt", { text: "卷名" }),
    el("dd", { text: vol.volume_name }),
    el("dt", { text: "最近扫描体积" }),
    el("dd", { text: vol.bytes_used === null ? "待扫描" : fmtBytes(vol.bytes_used) })
  );
  $("dv-expected-id").textContent = vol.user_id;
  deleteVolumeForm.reset();
  $("dv-error").hidden = true;
  deleteVolumeDialog.showModal();
}

$("dv-cancel").addEventListener("click", () => deleteVolumeDialog.close());

deleteVolumeForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!pendingDeleteVolume || deletingVolume) return;
  const form = deleteVolumeForm.elements;
  const confirmUserId = form.confirm_user_id.value.trim();
  const reason = form.reason.value.trim();
  if (confirmUserId !== pendingDeleteVolume.user_id) {
    $("dv-error").textContent = "输入的账号 ID 与目标不一致。";
    $("dv-error").hidden = false;
    return;
  }
  if (!reason) {
    $("dv-error").textContent = "请填写清理事由。";
    $("dv-error").hidden = false;
    return;
  }
  deletingVolume = true;
  try {
    const res = await sendJson(
      `/api/admin/volumes/${encodeURIComponent(pendingDeleteVolume.user_id)}/delete`,
      "POST",
      { confirm_user_id: confirmUserId, reason }
    );
    if (res === null) return;
    deleteVolumeDialog.close();
    showOpsNotice(`已永久清理 ${nameOf(pendingDeleteVolume.user_id)} 的个人卷（${pendingDeleteVolume.volume_name}）。`);
    pendingDeleteVolume = null;
    await refresh();
  } catch (err) {
    if (err.body?.status === "deleted") {
      pendingDeleteVolume = null;
      deleteVolumeDialog.close();
      await refresh();
      showOpsError(err);
    } else {
      showError($("dv-error"), err);
    }
  } finally {
    deletingVolume = false;
  }
});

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
if (currentView() !== "containers") {
  getJson("/api/admin/overview")
    .then((data) => {
      if (data) renderDiskAlert(data.disk_alert);
    })
    .catch(() => {});
}
