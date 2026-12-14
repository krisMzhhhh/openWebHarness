// Helpers every page script uses. One rule runs through them: text that comes
// from an API, a query string or a form goes in through textContent only, and
// is never handed to the HTML parser.

export function $(id) {
  return document.getElementById(id);
}

// el("td", { class: "num", text: 42 }, child) builds one element with attributes and children.
export function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2), value);
    } else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function emptyRow(text, cell = "td") {
  return el("tr", null, el(cell, { class: "empty", colSpan: "99", text }));
}

// A table body from rows of plain cells: fill(body, [[a, b], [c, d]]).
export function fill(container, rows, cell = "td") {
  container.replaceChildren(
    ...rows.map((cells) =>
      el(
        "tr",
        null,
        cells.map((value) => el(cell, { text: value === null || value === undefined ? "—" : String(value) }))
      )
    )
  );
  if (!rows.length) container.append(emptyRow("没有记录", cell));
}

async function request(url, options) {
  const resp = await fetch(url, { credentials: "same-origin", cache: "no-store", ...options });
  if (resp.status === 401) {
    window.location.replace("/login");
    return null;
  }
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    const detail = typeof body.detail === "string" ? body.detail : "";
    const error = new Error(detail ? `${resp.status} ${detail}` : `HTTP ${resp.status}`);
    error.body = body;
    throw error;
  }
  return resp;
}

// Both return null when the session ran out and the browser is being sent to /login.
export async function getJson(url) {
  const resp = await request(url);
  return resp ? resp.json() : null;
}

export async function sendJson(url, method, payload) {
  const resp = await request(url, {
    method,
    headers: payload === undefined ? undefined : { "content-type": "application/json" },
    body: payload === undefined ? undefined : JSON.stringify(payload),
  });
  if (!resp) return null;
  return resp.status === 204 ? {} : resp.json();
}

export async function sleepIdleRole(role) {
  if (!role || !window.confirm(`确定安全休眠角色「${role}」的所有空闲容器？忙碌或状态未知的容器会跳过。`)) {
    return null;
  }
  const result = await sendJson(`/api/admin/roles/${encodeURIComponent(role)}/sleep-idle`, "POST");
  if (!result) return null;
  const { stopped = [], skipped = [], failed = [] } = result;
  return `角色「${role}」已休眠 ${stopped.length} 个空闲容器，跳过 ${skipped.length} 个，失败 ${failed.length} 个。`;
}

export function qs(params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") search.set(key, value);
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

const full = new Intl.NumberFormat("zh-CN");
const compact = new Intl.NumberFormat("zh-CN", { notation: "compact", maximumFractionDigits: 1 });

export const fmtInt = (value) => (Number.isFinite(value) ? full.format(value) : "—");

export const fmtCompact = (value) => (Number.isFinite(value) ? compact.format(value) : "—");

// Minutes, not seconds: three time columns at seconds' width no longer fit a laptop screen.
export const fmtTime = (iso) =>
  iso
    ? new Date(iso).toLocaleString("zh-CN", {
        hour12: false,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "—";

// Still shorter, for wide tables: "12-05 23:18", with the year only when it is not this one's.
export function fmtShort(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  const year = date.getFullYear() === new Date().getFullYear() ? "" : `${date.getFullYear()}-`;
  return `${year}${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 1) return "不足 1 分钟";
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时 ${minutes % 60} 分`;
  return `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`;
}

export function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) return "—";
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let value = bytes / 1024;
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  return `${value.toFixed(value >= 100 ? 0 : 1)} ${units[idx]}`;
}

// <input type="datetime-local"> speaks local wall-clock time without a zone; the API speaks UTC.
export function localToIso(value) {
  const ms = Date.parse(value);
  return Number.isNaN(ms) ? "" : new Date(ms).toISOString();
}

export function isoToLocal(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}`
  );
}

export function showError(node, err) {
  node.textContent = `读取或保存失败：${err && err.message ? err.message : String(err)}`;
  node.hidden = false;
}
