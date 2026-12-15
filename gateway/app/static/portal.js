// The page between sign-in and the workspace. Nothing starts until the employee
// clicks "进入工作空间": the local companion has to be online as the workspace
// starts, or DSH registers none of its tools for that run.
import { $, el, fmtTime, getJson, sendJson } from "./shared.js";

const boot = JSON.parse($("boot").textContent);
const targetUrl = boot.targetUrl || "/";
// The deployment's name, as the gateway shows it on every page.
const brandName = boot.brandName || "";

const enterBtn = $("enter-btn");
const statusEl = $("status-text");
const retryBtn = $("retry-btn");
const STAGES = { launch: $("stage-launch"), ready: $("stage-ready"), open: $("stage-open") };
const ORDER = ["launch", "ready", "open"];
const PHASE = { launch: "正在拉起容器", ready: "容器已启动，正在等待服务就绪" };
const WAITING = "本地伴侣还没在线：可以先配对，也可以直接进入。";
const READY = "准备好后进入你的工作空间。";

// Each launch attempt gets its own number; the loops of an earlier attempt stop when it ends.
let run = 0;
let entered = false;

function setStage(name) {
  ORDER.forEach((key, index) => {
    STAGES[key].classList.toggle("done", index < ORDER.indexOf(name));
    STAGES[key].classList.toggle("now", key === name);
  });
}

function enter() {
  if (entered) return;
  entered = true;
  setStage("open");
  statusEl.textContent = "工作空间已就绪，正在进入…";
  window.location.replace(targetUrl);
}

function showError(message) {
  statusEl.textContent = message;
  retryBtn.hidden = false;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Draws the stage from what the status endpoint reports; it never starts anything itself.
async function watch(myRun) {
  for (let poll = 0; poll < 90 && myRun === run && !entered; poll++) {
    await sleep(2000);
    if (myRun !== run || entered) return;
    try {
      const data = await getJson("/api/me/container/status");
      if (data === null || entered) return;
      if (data.ready) {
        enter();
        return;
      }
      if (data.status === "starting") setStage("ready");
    } catch (_err) {
      // The launch call below reports errors; this loop only draws.
    }
  }
}

async function launch() {
  const myRun = ++run;
  entered = false;
  retryBtn.hidden = true;
  enterBtn.hidden = true;
  document.title = brandName ? `正在启动 · ${brandName}` : "正在启动";
  $("spinner").hidden = false;
  $("track").hidden = false;
  $("stages").hidden = false;
  $("entry-title").textContent = "正在启动工作空间";
  $("entry-lead").textContent = "正在为你准备独立的 DSH 环境，请稍候。";
  setStage("launch");
  const started = Date.now();
  statusEl.textContent = PHASE.launch + "…";
  const ticker = setInterval(() => {
    const stage = ORDER.find((key) => STAGES[key].classList.contains("now"));
    statusEl.textContent = `${PHASE[stage] || PHASE.launch}…（已等待 ${Math.round((Date.now() - started) / 1000)} 秒）`;
  }, 1000);
  const watcher = watch(myRun);
  try {
    const data = await sendJson("/api/me/container/launch", "POST");
    if (data === null) return;
    if (data.ready) {
      enter();
    } else {
      await watcher;
      if (!entered) showError("启动等待超时，请点击重试。");
    }
  } catch (err) {
    if (err instanceof TypeError) {
      // The request itself failed, not the launch: the workspace may still be coming up.
      await watcher;
      if (!entered) showError("网络连接异常，请点击重试。");
    } else {
      showError(err.message.replace(/^\d+\s*/, "") || "工作空间启动失败，请稍后重试。");
    }
  } finally {
    clearInterval(ticker);
    run += 1;
  }
}

// --- the local companion -------------------------------------------------------

const companionPanel = $("companion-panel");
const badge = $("companion-badge");
const detail = $("companion-detail");
const pairBtn = $("companion-pair");
const downloadLink = $("companion-download");
const revokeBtn = $("companion-revoke");
const note = $("companion-note");
const openBtn = $("companion-open");
const bindBtn = $("companion-bind");
const activation = $("activation");
const code = $("activation-code");
const help = $("activation-hint");
const retryLink = $("activation-retry");
let pending = null;

// Keep one set of download controls so moving it never resets the selected platform.
const packages = $("companion-packages");
const instructions = $("companion-download-fallback");
const primary = openBtn.parentElement;
const oldActions = pairBtn.parentElement;
const intro = companionPanel.querySelector(".section-head + p");
const downloadGroup = el("div", { class: "companion-downloads" }, packages, instructions);
const downloads = el("details", {}, el("summary", {}, "下载伴侣"));
const advanced = el("details", {}, el("summary", {}, "高级设置"),
  el("p", { class: "muted" }, "仅在无法唤起伴侣或需要自定义配置时使用。下载的文件含有设备凭据，请妥善保管。"),
  pairBtn);
const menu = el("div", { class: "companion-menu", id: "companion-menu", hidden: true }, downloads, advanced, revokeBtn);
const more = el("button", {
  type: "button", class: "btn btn-small", text: "⋯", "aria-label": "更多伴侣操作",
  "aria-controls": menu.id, "aria-expanded": "false", hidden: true,
});
const actions = el("div", { class: "companion-options" }, more, menu);
const stateBar = el("div", { class: "companion-state" });
badge.replaceWith(stateBar);
stateBar.append(badge, actions);
oldActions.remove();

function toggleMenu(show) {
  more.setAttribute("aria-expanded", String(show));
  menu.hidden = !show;
  if (!show) downloads.open = advanced.open = false;
}
more.addEventListener("click", () => toggleMenu(menu.hidden));
document.addEventListener("click", event => {
  if (!actions.contains(event.target)) toggleMenu(false);
});
actions.addEventListener("focusout", event => {
  if (event.relatedTarget && !actions.contains(event.relatedTarget)) toggleMenu(false);
});
actions.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    toggleMenu(false);
    more.focus();
  }
});

if (boot.running) {
  $("entry-title").textContent = "工作空间正在运行";
  $("entry-lead").textContent = "若本次启动时伴侣离线，请先保存工作，再联系管理员安全重启工作空间以加载工具。";
  enterBtn.textContent = "返回工作空间";
}

// Whether this deployment uses a companion at all. The card is hidden when it does not,
// and then nothing holds up the "enter" button.
const companionExpected = () => !companionPanel.hidden;

// What the companion runs for each built-in slot. The config file spells them out
// so an employee can switch one off by deleting its line.
const BUILTINS = {
  fs: { builtin: "filesystem" },
  browser: { builtin: "playwright", browser: "chrome", caps: "devtools" },
};
const PLATFORM_NAMES = { windows: "Windows", linux: "Linux" };

function detectPlatform() {
  const hint = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "";
  if (/^win/i.test(hint)) return "windows";
  if (/^linux/i.test(hint) && !/android/i.test(navigator.userAgent)) return "linux";
  return null;
}

function renderCompanion(status) {
  const device = status.device;
  badge.className = "badge " + (status.online ? "badge-ok" : status.paired ? "badge-warn" : "");
  badge.textContent = status.online ? "已配对 · 在线" : status.paired ? "已配对 · 离线" : "未配对";
  if (device) {
    const platform = PLATFORM_NAMES[device.platform] || device.platform;
    // A device named after its platform ("Windows" on Windows) says it once.
    const name = device.device_name || device.id;
    const label = name.toLowerCase() === platform.toLowerCase() ? platform : `${name}（${platform}）`;
    detail.textContent = `设备：${label} · 最近连接 ${fmtTime(device.last_seen_at)}`;
  } else {
    detail.textContent = "配对后，对话里就能使用你电脑上的文件和浏览器。";
  }
  if (status.online && status.slots?.length) {
    detail.textContent += " · " + status.slots.map(slot => ({ fs: "本地文件", browser: "浏览器" })[slot] || slot).join("、");
  }
  if (bindBtn.parentElement !== (status.paired ? menu : primary) || more.hidden) {
    toggleMenu(false);
    more.hidden = false;
    downloads.hidden = !status.paired;
    if (status.paired) {
      downloads.append(downloadGroup);
      advanced.before(bindBtn);
    } else {
      primary.before(downloadGroup);
      primary.append(bindBtn);
    }
  }
  primary.hidden = status.online;
  intro.hidden = status.paired;
  openBtn.hidden = !status.paired || status.online;
  bindBtn.hidden = false;
  bindBtn.textContent = status.paired ? "重新配对" : "配对并启动";
  bindBtn.classList.toggle("btn-primary", !status.paired);
  revokeBtn.hidden = !status.paired;
  if (pending && status.online && (!pending.pair || device?.id !== pending.previous)) {
    resetActivation();
    note.textContent = "伴侣已连接。关闭本机伴侣窗口将断开连接。";
  }
}

function setupDownloads() {
  const selector = packages.querySelector("#companion-platform");
  if (boot.companionDownloadUrl) {
    downloadLink.href = boot.companionDownloadUrl;
    packages.hidden = false;
    instructions.hidden = true;
    return;
  }
  const platforms = boot.companionPlatforms || [];
  if (!platforms.length) return;
  const detected = detectPlatform();
  if (!platforms.includes(detected)) selector.add(new Option("选择平台", ""));
  for (const name of platforms) selector.add(new Option(PLATFORM_NAMES[name], name));
  selector.value = platforms.includes(detected) ? detected : "";
  packages.hidden = selector.hidden = false;
  function updateDownload() {
    const platform = selector.value;
    downloadLink.hidden = !platform;
    if (!platform) {
      instructions.textContent = "当前系统没有匹配的安装包，可选择其他平台下载。";
      return;
    }
    downloadLink.href = "/api/me/companion/download/" + platform;
    downloadLink.download = "companion-" + platform + ".zip";
    instructions.textContent = platform === "windows"
      ? "解压后双击 install.cmd 安装。"
      : "解压后在该目录运行 sh install.sh 安装。";
  }
  selector.addEventListener("change", updateDownload);
  updateDownload();
}

let companionStatus = { configured_slots: [] };

// The one line under the stages. Once a launch is under way, ``launch`` owns it.
function hint() {
  if (enterBtn.hidden) return;
  if (boot.running) {
    statusEl.textContent = "工作空间正在运行。若启动时伴侣离线，请在伴侣上线后重启工作空间以启用本地工具。";
    return;
  }
  statusEl.textContent = companionExpected() && !companionStatus.online ? WAITING : READY;
}

// ``quiet`` is for the follow-up reads: a failed one keeps what the card already shows.
async function loadCompanion(quiet = false) {
  try {
    const status = await getJson("/api/me/companion/status");
    if (status === null) return;
    companionStatus = status;
    companionPanel.hidden = !(status.configured_slots || []).length;
    renderCompanion(status);
    hint();
  } catch (err) {
    if (quiet) return;
    badge.textContent = "读取失败";
    note.textContent = `伴侣状态读取失败：${err.message}`;
  }
}

// The card follows the companion while the page waits: it comes online a moment after
// the employee starts it, and the badge should say so without a reload.
const COMPANION_POLL_MS = 3000;
let watchId = 0;

async function watchCompanion() {
  const id = ++watchId;
  for (let poll = 0; poll < 200 && !entered; poll++) {
    await sleep(COMPANION_POLL_MS);
    if (id !== watchId || entered || !companionExpected()) return;
    if (companionStatus.online && !pending && location.pathname !== "/companion") return;
    await loadCompanion(true);
  }
}

function resetActivation() {
  clearTimeout(pending?.slow);
  clearTimeout(pending?.expiry);
  pending = null;
  activation.hidden = true;
  code.textContent = "";
  retryLink.removeAttribute("href");
}

async function openCompanion(pair) {
  if (!detectPlatform()) {
    note.textContent = "本地伴侣目前只支持 Windows 与 Linux。";
    return;
  }
  if (pair && !confirm(
    "配对后，AI 可通过伴侣读写这台电脑上的文件，并操作本机浏览器。请核对当前账号，只在受信设备上继续。" +
    (companionStatus.paired ? "新配对成功后旧设备会断开。" : "")
  )) return;
  resetActivation();
  note.textContent = "";
  openBtn.disabled = bindBtn.disabled = true;
  try {
    const action = pair ? "pair" : "start";
    const grant = await sendJson("/api/me/companion/activation", "POST", { action });
    if (!grant) return;
    const uri = `openharness://${action}?request=${encodeURIComponent(grant.request)}`;
    pending = { pair, previous: companionStatus.device?.id };
    code.hidden = !pair;
    code.textContent = pair ? grant.code : "";
    const where = detectPlatform() === "windows" ? "新弹出的「本地伴侣配对」窗口" : "新打开的终端";
    help.textContent = pair
      ? `允许浏览器打开应用，在${where}输入以上六位码，${grant.expires_in} 秒内有效。请勿分享。`
      : "请允许浏览器打开伴侣，正在等待连接…";
    retryLink.textContent = pair ? "未弹出？点此打开配对窗口" : "再次打开伴侣";
    retryLink.href = uri;
    activation.hidden = false;
    pending.slow = setTimeout(() => {
      note.textContent = "尚未检测到连接。请检查是否安装、是否允许打开应用，或在这台电脑上重新配对。也可手动下载配置。";
    }, 15000);
    pending.expiry = setTimeout(() => {
      resetActivation();
      note.textContent = "启动请求已过期，请重新点击。";
    }, grant.expires_in * 1000);
    watchCompanion();
    retryLink.click();
  } catch (err) {
    note.textContent = `无法发起启动：${err.message}`;
  } finally {
    openBtn.disabled = bindBtn.disabled = false;
  }
}

function download(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function pair() {
  const platform = detectPlatform();
  if (!platform) {
    note.textContent = "本地伴侣目前只支持 Windows 与 Linux。";
    return;
  }
  if (companionStatus.paired && !confirm("重新配对会让已下载的旧配置失效，正在运行的伴侣会断开。继续？")) {
    return;
  }
  resetActivation();
  pairBtn.disabled = true;
  try {
    const name = (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || "";
    const data = await sendJson("/api/me/companion/pair", "POST", { platform, device_name: name.slice(0, 64) });
    if (data === null) return;
    const wsUrl = /^wss?:/i.test(data.ws_url)
      ? data.ws_url
      : `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${data.ws_url}`;
    const config = { url: wsUrl, token: data.pairing_token };
    const servers = {};
    let custom = 0;
    for (const slot of companionStatus.configured_slots || []) {
      if (BUILTINS[slot]) servers[slot] = BUILTINS[slot];
      else custom += 1;
    }
    if (Object.keys(servers).length) config.mcpServers = servers;
    download("companion.config.json", JSON.stringify(config, null, 2) + "\n");
    note.textContent =
      (data.restart_required
        ? "配置已下载。工作空间已在运行：请先启动伴侣，再重启工作空间，对话里才会出现伴侣工具。"
        : "配置已下载。把它放进伴侣目录并启动伴侣，显示在线后再进入工作空间。") +
      (custom ? `另有 ${custom} 个自定义槽位，其配置请向管理员索取。` : "");
    await loadCompanion();
  } catch (err) {
    note.textContent = `配对失败：${err.message}`;
  } finally {
    pairBtn.disabled = false;
  }
}

async function revoke() {
  if (!confirm("解除配对后，已下载的配置文件会失效。确定解除？")) return;
  resetActivation();
  try {
    const data = await sendJson("/api/me/companion/pair", "DELETE");
    if (data === null) return;
    note.textContent = data.revoked ? "已解除配对。" : "当前没有配对的设备。";
    await loadCompanion();
  } catch (err) {
    note.textContent = `解除配对失败：${err.message}`;
  }
}

// --- start -----------------------------------------------------------------------

// Entering without the companion is allowed, but not by accident: for that run of the
// workspace there would be no local-file or browser tool, and only a restart adds them.
enterBtn.addEventListener("click", () => {
  if (boot.running) {
    window.location.replace(targetUrl);
    return;
  }
  if (companionExpected() && !companionStatus.online) {
    const go = confirm(
      "本地伴侣还没在线。现在进入，这次工作空间里用不了本地文件和浏览器工具，要重启工作空间才会生效。\n\n仍然进入？"
    );
    if (!go) return;
  }
  launch();
});
retryBtn.addEventListener("click", launch);
for (const button of [bindBtn, pairBtn, revokeBtn]) {
  button.addEventListener("click", () => toggleMenu(false));
}
openBtn.addEventListener("click", () => openCompanion(false));
bindBtn.addEventListener("click", () => openCompanion(true));
window.addEventListener("focus", () => { if (!entered) void loadCompanion(true); });
pairBtn.addEventListener("click", pair);
revokeBtn.addEventListener("click", revoke);

setupDownloads();
hint();
loadCompanion();
watchCompanion();
