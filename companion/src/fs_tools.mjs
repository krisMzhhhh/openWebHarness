/** In-process additions to the bundled filesystem MCP. */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { fileURLToPath, pathToFileURL } from "node:url";
import { powershell } from "./activation.mjs";

const execute = promisify(execFile);
const windows = process.platform === "win32";
const documents = new Set([
  ".txt", ".md", ".csv", ".pdf", ".rtf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".ppsx",
  ".odt", ".ods", ".odp", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".mp3", ".wav", ".mp4", ".mov", ".webm",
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

const appDir = fileURLToPath(new URL("../", import.meta.url));
const home = os.homedir();
const protectedTrees = [
  appDir,
  ...(windows ? [
    process.env.SystemRoot, process.env.ProgramFiles, process.env["ProgramFiles(x86)"], process.env.ProgramData,
    process.env.LOCALAPPDATA && path.join(process.env.LOCALAPPDATA, "OpenWebHarness"),
  ] : [
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/run", "/sbin", "/sys", "/usr", "/var",
    path.join(process.env.XDG_CONFIG_HOME || path.join(home, ".config"), "openharness-companion"),
  ]),
].filter(Boolean).map(dir => {
  try { return canonical(dir); } catch { return path.resolve(dir); }
});

async function checkDeletion(entry, permitted, directory, folders, signal) {
  if (path.dirname(entry) === entry) throw new Error("不能删除磁盘根目录");
  if (protectedTrees.some(dir => contains(dir, entry) || contains(entry, dir)) ||
      permitted.some(dir => contains(entry, dir)) || contains(entry, home)) {
    throw new Error("不能删除系统、伴侣、用户主目录或授权根目录");
  }
  if (!directory) return;
  const known = Object.values(await folders(signal)).filter(Boolean);
  // Keep conventional paths protected even when a desktop helper is unavailable.
  for (const dir of [...known, ...["Desktop", "Documents", "Downloads"].map(name => path.join(home, name))]) {
    if (contains(entry, dir) || (fs.existsSync(dir) && contains(entry, canonical(dir)))) {
      throw new Error("不能删除桌面、文档或下载目录及其上级目录");
    }
  }
}

async function specialFolders(signal) {
  const folders = {};
  if (windows) {
    const command = [
      "[Console]::OutputEncoding=[Text.Encoding]::UTF8",
      "$key='HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\User Shell Folders'",
      "$downloads=(Get-ItemProperty -LiteralPath $key).'{374DE290-123F-4565-9164-39C4925E467B}'",
      "@{desktop=[Environment]::GetFolderPath('DesktopDirectory');documents=[Environment]::GetFolderPath('MyDocuments');downloads=$downloads} | ConvertTo-Json -Compress",
    ].join("; ");
    const result = await execute(powershell(), ["-NoProfile", "-NonInteractive", "-Command", command],
      { windowsHide: true, timeout: 5000, signal });
    return JSON.parse(result.stdout);
  }
  for (const [key, name] of Object.entries({ desktop: "DESKTOP", documents: "DOCUMENTS", downloads: "DOWNLOAD" })) {
    try {
      const result = await execute("/usr/bin/xdg-user-dir", [name], { timeout: 3000, signal });
      folders[key] = result.stdout.trim();
    } catch { /* Do not guess a localized folder name. */ }
  }
  return folders;
}

async function confirmAction(message, signal) {
  try {
    if (windows) {
      // 0x40124 = top-most, "No" as the default button, question icon, Yes/No; 6 is "Yes".
      // A top-most box of this process stays above the browser the employee sits in and goes away when
      // the process is stopped. The system-drawn one ("DefaultDesktopOnly") outlives the process, and
      // the next request then waits behind it until someone dismisses it.
      const script = "Add-Type -Namespace W -Name U -MemberDefinition '" +
        '[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int MessageBox(IntPtr h, string m, string c, uint t);' +
        "'; $answer=[W.U]::MessageBox([IntPtr]::Zero,$env:OWH_FILE_CONFIRM,'OpenWebHarness',0x40124); " +
        "if ($answer -ne 6) {exit 1}";
      await execute(powershell(), ["-NoProfile", "-Command", script],
        { env: { ...process.env, OWH_FILE_CONFIRM: message }, windowsHide: false, signal, timeout: 30000 });
    } else {
      await execute("/usr/bin/zenity", ["--question", "--no-markup", "--default-cancel",
        "--title=OpenWebHarness", "--text=" + message], { signal, timeout: 30000 });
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

/** ``mode`` is ``locate`` (select the file in its folder instead of opening it) or ``recycle``. */
async function dispatch(action, target, mode, signal) {
  if (mode === "recycle") {
    const timeout = 15000;
    try {
      if (windows) {
        const script = "$ErrorActionPreference='Stop'; Add-Type -Path $env:OWH_RECYCLE; [RecycleOnly]::Send($env:OWH_DELETE)";
        await execute(powershell(), ["-NoProfile", "-NonInteractive", "-STA", "-Command", script], {
          env: { ...process.env, OWH_DELETE: target, OWH_RECYCLE: fileURLToPath(new URL("./Recycle.cs", import.meta.url)) },
          windowsHide: true, timeout, signal,
        });
      } else {
        await execute("/usr/bin/gio", ["trash", target], { timeout, signal });
      }
    } catch (err) {
      if (signal?.aborted || err.killed || !fs.existsSync(target)) {
        throw new Error("操作结果未知，请核对原路径和回收站，不要自动重试");
      }
      throw new Error("未移入回收站，请检查文件占用或该位置是否支持回收");
    }
    return;
  }
  if (windows) {
    if (action === "open_file") {
      return execute(powershell(), ["-NoProfile", "-NonInteractive", "-Command",
        "$ErrorActionPreference='Stop'; Start-Process -FilePath $env:OWH_DOCUMENT"],
        { env: { ...process.env, OWH_DOCUMENT: target }, windowsHide: true, timeout: 8000, signal });
    }
    return launch(path.join(process.env.SystemRoot, "explorer.exe"),
      [mode === "locate" ? "/select," + target : target]);
  }
  if (mode === "locate") {
    return execute("/usr/bin/gdbus", ["call", "--session", "--dest", "org.freedesktop.FileManager1",
      "--object-path", "/org/freedesktop/FileManager1", "--method", "org.freedesktop.FileManager1.ShowItems",
      JSON.stringify([pathToFileURL(target).href]), ""], { timeout: 8000, signal });
  }
  return launch("/usr/bin/xdg-open", [target]);
}

const verbs = {
  open_file: "用默认软件打开文档或媒体",
  open_folder: "打开文件夹",
  delete_path: "删除文件或文件夹并移入回收站",
};
const stockDescriptions = {
  read_text_file: "读取一个 UTF-8 文本，支持首尾行。要在桌面打开请用 open_file。",
  read_multiple_files: "一次读取多个 UTF-8 文本，逐项返回结果。",
  read_media_file: "读取图片、音视频或其他二进制内容。不启动本机程序。",
  write_file: "新建或覆盖文本文件，覆盖前核对原内容。",
  edit_file: "按文本匹配替换，支持 dryRun 预览。",
  append_file: "在文本末尾追加内容。重复调用会重复写入。",
  list_directory: "列出一层文件和目录名称。",
  list_directory_with_sizes: "需要大小或按大小排序时，列出一层目录及统计。",
  directory_tree: "递归查看目录树。查找指定文件名请用 search_files。",
  search_files: "按名称或路径模式递归查找，不搜索正文。",
  copy_file: "复制单个文件，不覆盖，不复制目录。",
  move_file: "移动或重命名文件或目录，不覆盖，不用于删除。",
  get_file_info: "查看文件或目录的属性、大小和时间。",
  list_allowed_directories: "查看授权范围。查询桌面等实际位置请用 get_special_folders。",
  create_directory: "创建目录及缺失的上级目录。",
};
const descriptions = {
  open_file: verbs.open_file + "。需要员工在本机确认。",
  open_folder: "打开文件夹；给出文件路径时，在文件管理器中定位并选中它。需要员工在本机确认。",
  delete_path: "仅按用户明确要求回收一个文件或目录，需本机确认。拒绝或结果未知时勿重试。",
  get_special_folders: "查询已授权的桌面、文档与下载目录的实际路径",
};
const tools = Object.entries(descriptions).map(([name, description]) => ({
  name,
  description,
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
  let controller = new AbortController();
  let busy = false;
  async function call(action, args) {
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(50000)]);
    signal.throwIfAborted();
    if (!args || typeof args !== "object" || Array.isArray(args) ||
        Object.keys(args).some(key => action === "get_special_folders" || key !== "path")) {
      throw new Error("参数无效");
    }
    if (action === "get_special_folders") {
      const result = {};
      for (const [key, value] of Object.entries(await folders(signal))) {
        try {
          const folder = canonical(value);
          if (allowed(folder) && fs.statSync(folder).isDirectory()) result[key] = folder;
        } catch { /* Missing or redirected outside local storage. */ }
      }
      return result;
    }
    if (busy) throw new Error("已有文件操作正在等待确认");
    const given = path.resolve(localPath(args.path));
    if (!allowed(given)) throw new Error("路径超出已授权范围");
    const target = canonical(given);
    if (!allowed(target)) throw new Error("路径超出已授权范围");
    // A deleted link goes by itself, not by what it points to; the rest is recognised by its real path.
    const entry = action === "delete_path" && fs.lstatSync(given).isSymbolicLink() ? given : target;
    const look = () => (action === "delete_path" ? fs.lstatSync : fs.statSync)(entry);
    const stat = look();
    const isFile = stat.isFile();
    if (!isFile && !(action !== "open_file" && (stat.isDirectory() || stat.isSymbolicLink()))) {
      throw new Error("目标类型不符");
    }
    if (action === "open_file" && (!documents.has(path.extname(target).toLowerCase()) ||
        (!windows && (stat.mode & 0o111)))) throw new Error("仅允许打开受支持的非执行文档或媒体");
    const mode = action === "delete_path" ? "recycle" : action === "open_folder" && isFile ? "locate" : "";
    busy = true;
    try {
      if (mode === "recycle") await checkDeletion(entry, permitted, stat.isDirectory(), folders, signal);
      signal.throwIfAborted();
      if (!await approve("本地伴侣请求" + (mode === "locate" ? "在文件管理器中定位并选中文件" : verbs[action]) +
          "\n\n" + entry + "\n\n是否允许此次操作？", signal)) {
        throw new Error("用户拒绝、确认超时或本机无法显示确认框");
      }
      signal.throwIfAborted();
      const now = look();
      if (canonical(given) !== target || stat.dev !== now.dev || stat.ino !== now.ino ||
          stat.mtimeMs !== now.mtimeMs || stat.mode !== now.mode) throw new Error("目标已变化，请重新确认");
      signal.throwIfAborted();
      await perform(action, entry, mode, signal);
      return { requested: action, target: entry };
    } finally { busy = false; }
  }

  return {
    hidden: { read_file: "已弃用，请改用 read_text_file。" }, descriptions: stockDescriptions, tools, call,
    cancel() { controller.abort(); controller = new AbortController(); },
    stop() { controller.abort(); },
  };
}
