// Native activation. The URL never supplies a host, credential, path or executable.
import { spawnSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import fs from "node:fs";
import https from "node:https";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline/promises";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { resolveCompanionPlatform } from "./client.mjs";

export function parseActivation(uri) {
  const match = /^openharness:\/\/(start|pair)\/?\?request=([A-Za-z0-9_-]{43})$/.exec(uri);
  if (!match || match[0] !== uri) throw new Error("无效的伴侣启动请求");
  return { action: match[1], request: match[2] };
}

export function trustedOrigin(value) {
  const url = new URL(value);
  if (url.protocol !== "https:" || url.username || url.password || url.pathname !== "/" ||
      url.search || url.hash) throw new Error("部署地址必须为 HTTPS 门户根地址");
  return url.origin;
}

// Bind only to reserve a per-user name. No messages, commands or secrets over IPC.
export function reserveInstance(scope) {
  const key = createHash("sha256").update(scope).digest("hex").slice(0, 32);
  const name = (process.platform === "win32" ? "\\\\.\\pipe\\" : "\0") + "owh-" + key;
  return new Promise((resolve, reject) => {
    const server = net.createServer(socket => socket.destroy());
    server.once("error", err => err.code === "EADDRINUSE" ? resolve(null) : reject(err));
    server.listen(name, () => resolve(server));
  });
}

export function powershell() {
  return path.join(process.env.SystemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
}

function protect(value, decrypt = false) {
  if (process.platform !== "win32") return value;
  // Use the current Windows user's DPAPI key. Pass sensitive bytes only via stdin.
  const operation = decrypt ? "Unprotect" : "Protect";
  const script = "$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Security; " +
    "$b=[Convert]::FromBase64String([Console]::In.ReadToEnd()); " +
    "[Console]::Write([Convert]::ToBase64String([Security.Cryptography.ProtectedData]::" +
    operation + "($b,$null,[Security.Cryptography.DataProtectionScope]::CurrentUser)))";
  const result = spawnSync(powershell(), ["-NoProfile", "-NonInteractive", "-Command", script], {
    input: decrypt ? value : Buffer.from(value).toString("base64"),
    encoding: "utf8", windowsHide: true, timeout: 15000,
  });
  if (result.status !== 0 || !result.stdout) throw new Error("Windows 凭据保护失败");
  return decrypt ? Buffer.from(result.stdout, "base64").toString("utf8") : result.stdout;
}

export function saveCredential(file, token, slots) {
  const temp = file + "." + randomUUID();
  try {
    fs.writeFileSync(temp, JSON.stringify({ secret: protect(token), slots }), { mode: 0o600, flag: "wx" });
    fs.renameSync(temp, file);
  } finally {
    fs.rmSync(temp, { force: true });
  }
}

export function loadCredential(file) {
  const { secret, slots } = JSON.parse(fs.readFileSync(file, "utf8"));
  return { token: protect(secret, true), slots };
}

export function exchange(origin, ca, body, token) {
  return new Promise((resolve, reject) => {
    const headers = { "Content-Type": "application/json", Origin: origin };
    if (token) headers.Authorization = "Bearer " + token;
    const req = https.request(new URL("/api/companion/activate", trustedOrigin(origin)), {
      method: "POST", headers, ca, rejectUnauthorized: true, signal: AbortSignal.timeout(15000),
    }, res => {
      let text = "";
      res.setEncoding("utf8");
      res.on("error", reject);
      res.on("data", part => {
        text += part;
        if (text.length > 16384) res.destroy(new Error("网关响应过长"));
      });
      res.on("end", () => {
        if (res.statusCode !== 200) {
          reject(new Error("启动请求失效、验证码错误或设备与账号不匹配，请回到门户重试或重新配对"));
          return;
        }
        try { resolve(JSON.parse(text)); } catch { reject(new Error("网关响应格式错误")); }
      });
    });
    req.on("error", reject);
    req.end(JSON.stringify(body));
  });
}

export async function askCode(origin, run = spawnSync) {
  if (process.platform === "win32") {
    console.log("请在新打开的「本地伴侣配对」窗口输入网页上的六位码。");
    const script = "Add-Type -AssemblyName Microsoft.VisualBasic; " +
      "[Console]::Write([Microsoft.VisualBasic.Interaction]::InputBox($env:OWH_MESSAGE,'本地伴侣配对'))";
    // SW_HIDE also hides the first InputBox. Only noninteractive DPAPI calls may use it.
    const result = run(powershell(), ["-NoProfile", "-STA", "-Command", script], {
      env: { ...process.env, OWH_MESSAGE: origin + "\n请核对门户及登录账号。伴侣可读写本机文件、操作浏览器。" +
        "\n仅输入自己在上述门户申请的六位配对码。切勿使用他人提供的码。" },
      encoding: "utf8", windowsHide: false, timeout: 120000,
    });
    if (result.status === 0) {
      if (!result.stdout) throw new Error("已取消配对");
      if (!/^[0-9]{6}$/.test(result.stdout)) throw new Error("配对码必须是六位数字，请回到网页重试");
      return result.stdout;
    }
    if (result.error?.code === "ETIMEDOUT") throw new Error("配对超时，请回到网页重试");
    console.error("无法打开配对窗口，请在此终端完成配对。");
  }
  if (!process.stdin.isTTY) throw new Error("请在本机终端中完成配对");
  console.log("正在配对 " + origin + "\n请核对门户及登录账号。伴侣可读写本机文件并操作浏览器。");
  console.log("仅输入自己刚在该门户申请的验证码，不要使用他人提供的验证码。");
  const rl = createInterface({ input: process.stdin, output: process.stdout });
  try {
    const code = await rl.question("输入门户显示的六位验证码以授权，直接回车取消：", {
      signal: AbortSignal.timeout(120000),
    });
    if (!/^[0-9]{6}$/.test(code)) throw new Error("已取消配对");
    return code;
  } finally {
    rl.close();
  }
}

export async function activate(uri, { deployment, home, confirm = askCode, send = exchange } = {}) {
  const { action, request } = parseActivation(uri);
  const base = fileURLToPath(new URL("../", import.meta.url));
  const settings = deployment ?? JSON.parse(fs.readFileSync(path.join(base, "deployment.json"), "utf8"));
  const origin = trustedOrigin(settings.origin);
  const platform = resolveCompanionPlatform(process.platform);
  const dir = home ?? (platform === "windows"
    ? path.join(process.env.LOCALAPPDATA, "OpenWebHarness", "Companion")
    : path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"), "openharness-companion"));
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const file = path.join(dir, "credentials-" + createHash("sha256").update(origin).digest("hex").slice(0, 16));
  const configFile = path.join(dir, "config.json");
  const local = fs.existsSync(configFile) ? JSON.parse(fs.readFileSync(configFile, "utf8")) : {};
  const caPemPath = settings.ca ? path.join(base, "portal.pem") : local.caPemPath;
  const ca = caPemPath ? fs.readFileSync(caPemPath) : undefined;
  const body = { request, platform, device_name: os.hostname().slice(0, 64) };
  const pairing = action === "pair";
  let lock;
  try {
    if (pairing) {
      body.code = await confirm(origin);
      const result = await send(origin, ca, body);
      if (!result.pairing_token || !Array.isArray(result.slots)) throw new Error("配对响应无效");
      saveCredential(file, result.pairing_token, result.slots);
    } else if (!fs.existsSync(file)) {
      throw new Error("本机没有当前门户的凭据，请在网页选择重新配对");
    }
    const { token, slots } = loadCredential(file);
    if (!pairing) await send(origin, ca, body, token);
    lock = await reserveInstance(file);
    // A confirmed replacement first rotates the credential. Let the old process release its lock.
    for (let i = 0; pairing && !lock && i < 40; i++) {
      await delay(150);
      lock = await reserveInstance(file);
    }
    if (!lock) {
      if (pairing) throw new Error("配对已完成，请关闭旧伴侣后重新启动");
      return null;
    }
    const config = {
      ...local, token, url: origin.replace(/^https:/, "wss:") + "/api/companion/ws",
      caPemPath, rejectUnauthorized: true,
    };
    if (!local.mcpServers && !local.slots) config.slots = slots;
    return { config, lock, file };
  } catch (err) {
    lock?.close();
    throw err;
  }
}
