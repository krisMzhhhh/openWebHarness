/** In-process additions to the bundled filesystem MCP. */
import fs from "node:fs";
import path from "node:path";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { pathToFileURL } from "node:url";
import { powershell } from "./activation.mjs";

const execute = promisify(execFile);
const windows = process.platform === "win32";
const documents = new Set([
  ".txt", ".md", ".csv", ".pdf", ".rtf", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp",
  ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".mp3", ".wav", ".mp4", ".mov", ".webm",
]);

function localPath(value) {
  if (typeof value !== "string" || !path.isAbsolute(value) || /[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/u.test(value)
      || (windows && (!/^[A-Za-z]:[\\/]/.test(value) || value.slice(2).includes(":")))) {
    throw new Error("只能使用本机绝对路径");
  }
  return value;
}

function canonical(value) {
  return localPath(fs.realpathSync.native(localPath(value)));
}

function contains(root, target) {
  const rel = path.relative(root, target);
  return !path.isAbsolute(rel) && rel !== ".." && !rel.startsWith(".." + path.sep);
}

async function specialFolders() {
  const folders = {};
  if (windows) {
    const command = [
      "[Console]::OutputEncoding=[Text.Encoding]::UTF8",
      "$key='HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\User Shell Folders'",
      "$downloads=(Get-ItemProperty -LiteralPath $key).'{374DE290-123F-4565-9164-39C4925E467B}'",
      "@{desktop=[Environment]::GetFolderPath('DesktopDirectory');documents=[Environment]::GetFolderPath('MyDocuments');downloads=$downloads} | ConvertTo-Json -Compress",
    ].join("; ");
    const result = await execute(powershell(), ["-NoProfile", "-NonInteractive", "-Command", command],
      { windowsHide: true, timeout: 5000 });
    return JSON.parse(result.stdout);
  }
  for (const [key, name] of Object.entries({ desktop: "DESKTOP", documents: "DOCUMENTS", downloads: "DOWNLOAD" })) {
    try {
      const result = await execute("/usr/bin/xdg-user-dir", [name], { timeout: 3000 });
      folders[key] = result.stdout.trim();
    } catch { /* Do not guess a localized folder name. */ }
  }
  return folders;
}

async function confirmAction(message, signal) {
  try {
    if (windows) {
      const script = "Add-Type -AssemblyName System.Windows.Forms; " +
        "$answer=[Windows.Forms.MessageBox]::Show($env:OWH_FILE_CONFIRM,'OpenWebHarness','YesNo','Question','Button2','DefaultDesktopOnly'); " +
        "if ($answer -ne 'Yes') {exit 1}";
      await execute(powershell(), ["-NoProfile", "-STA", "-Command", script],
        { env: { ...process.env, OWH_FILE_CONFIRM: message }, windowsHide: false, signal, timeout: 40000 });
    } else {
      await execute("/usr/bin/zenity", ["--question", "--no-markup", "--default-cancel",
        "--title=OpenWebHarness", "--text=" + message], { signal, timeout: 40000 });
    }
    return true;
  } catch {
    return false;
  }
}

function launch(program, args) {
  return new Promise((resolve, reject) => {
    const child = spawn(program, args, { detached: true, stdio: "ignore", shell: false });
    child.once("error", reject);
    child.once("spawn", () => { child.unref(); resolve(); });
  });
}

async function dispatch(action, target) {
  if (windows) {
    if (action === "open_file") {
      return execute(powershell(), ["-NoProfile", "-NonInteractive", "-Command",
        "$ErrorActionPreference='Stop'; Start-Process -FilePath $env:OWH_DOCUMENT"],
        { env: { ...process.env, OWH_DOCUMENT: target }, windowsHide: true, timeout: 8000 });
    }
    return launch(path.join(process.env.SystemRoot, "explorer.exe"),
      [action === "reveal_file" ? "/select," + target : target]);
  }
  if (action === "reveal_file") {
    return execute("/usr/bin/gdbus", ["call", "--session", "--dest", "org.freedesktop.FileManager1",
      "--object-path", "/org/freedesktop/FileManager1", "--method", "org.freedesktop.FileManager1.ShowItems",
      JSON.stringify([pathToFileURL(target).href]), ""], { timeout: 8000 });
  }
  return launch("/usr/bin/xdg-open", [target]);
}


const verbs = { open_file: "用默认软件打开文档或媒体", open_folder: "打开文件夹", reveal_file: "在文件管理器中定位并选中文件" };
const descriptions = { ...verbs, get_special_folders: "查询已授权的桌面、文档与下载目录" };
const tools = Object.entries(descriptions).map(([name, description]) => ({
  name,
  description: name in verbs ? description + "。需要本机确认，禁止用脚本替代。" : description,
  inputSchema: {
    type: "object", additionalProperties: false,
    ...(name in verbs ? { properties: { path: { type: "string", description: "本机绝对路径" } }, required: ["path"] } : { properties: {} }),
  },
}));

export function fileTools(roots, { approve = confirmAction, perform = dispatch, folders = specialFolders } = {}) {
  // Unavailable network drives must not disable the original filesystem server.
  const permitted = roots.flatMap(root => {
    try { return [canonical(root)]; } catch { return []; }
  });
  const allowed = target => permitted.some(root => contains(root, target));
  const controller = new AbortController();
  const { signal } = controller;
  let busy = false;
  async function call(action, args) {
    signal.throwIfAborted();
    if (!args || typeof args !== "object" || Array.isArray(args) ||
        Object.keys(args).some(key => action === "get_special_folders" || key !== "path")) {
      throw new Error("参数无效");
    }
    if (action === "get_special_folders") {
      const result = {};
      for (const [key, value] of Object.entries(await folders())) {
        try {
          const folder = canonical(value);
          if (allowed(folder) && fs.statSync(folder).isDirectory()) result[key] = folder;
        } catch { /* Missing or redirected outside local storage. */ }
      }
      return result;
    }
    if (busy) throw new Error("已有文件操作正在等待确认");
    if (!allowed(path.resolve(localPath(args.path)))) throw new Error("路径超出已授权范围");
    const target = canonical(args.path);
    if (!allowed(target)) throw new Error("路径超出已授权范围");
    const stat = fs.statSync(target);
    if (action === "open_folder" ? !stat.isDirectory() : !stat.isFile()) throw new Error("目标类型不符");
    if (action === "open_file" && (!documents.has(path.extname(target).toLowerCase()) ||
        (!windows && (stat.mode & 0o111)))) throw new Error("仅允许打开受支持的非执行文档或媒体");
    busy = true;
    try {
      if (!await approve("本地伴侣请求" + verbs[action] + "\n\n" + target + "\n\n是否允许此次操作？", signal)) {
        throw new Error("用户拒绝、确认超时或本机无法显示确认框");
      }
      signal.throwIfAborted();
      const now = fs.statSync(target);
      if (canonical(args.path) !== target || stat.dev !== now.dev || stat.ino !== now.ino ||
          stat.mtimeMs !== now.mtimeMs || stat.mode !== now.mode) throw new Error("目标已变化，请重新确认");
      await perform(action, target);
      return { requested: action, target };
    } finally { busy = false; }
  }

  return {
    stop: () => controller.abort(),
    async request(message, forward) {
      const { method, params, id } = message;
      if (method === "tools/list") {
        const reply = await forward();
        const current = reply.result?.tools;
        if (Array.isArray(current) && !reply.result.nextCursor) {
          reply.result.tools = [...current.filter(item => !Object.hasOwn(descriptions, item.name)), ...tools];
        }
        return reply;
      }
      if (method !== "tools/call" || !Object.hasOwn(descriptions, params?.name)) return forward();
      const reply = (text, isError) => ({ jsonrpc: "2.0", id, result: { isError, content: [{ type: "text", text }] } });
      try {
        return reply(JSON.stringify(await call(params.name, params.arguments ?? {})), false);
      } catch (err) {
        return reply(err.code ? "本机文件操作失败 " + err.code : err.message, true);
      }
    },
  };
}
