/**
 * Companion MCP call write guard (ADR-005 §3).
 *
 * Enforces two layers before forwarding ``tools/call`` to any child MCP server:
 * 1. Directory containment inside ``allowedRoot`` (including symlink resolution
 *    via ``fs.realpathSync`` on the nearest existing ancestor, and ``~`` expanded
 *    to the home directory exactly as the stock filesystem server expands it).
 *    For every slot other than ``fs`` this covers reads as well as writes: a file
 *    outside the root cannot be uploaded, because the stock servers only police
 *    where a file is written, never where it is read from.
 * 2. Fail-closed blocking/confirmation for executable & script file extensions
 *    and for configuration files that run code without one, across all
 *    disk-mutating and unknown tools (including ``move_file`` / ``edit_file`` /
 *    browser download paths), normalizing Windows trailing dots/spaces and
 *    rejecting NTFS Alternate Data Streams (``:``).
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const EXECUTABLE_EXTENSIONS = new Set([
  ".bat",
  ".cmd",
  ".com",
  ".exe",
  ".msi",
  ".msp",
  ".ps1",
  ".psm1",
  ".psd1",
  ".vbs",
  ".vbe",
  ".js",
  ".jse",
  ".wsf",
  ".wsh",
  ".scr",
  ".pif",
  ".hta",
  ".cpl",
  ".msc",
  ".dll",
  ".sys",
  ".drv",
  ".ocx",
  ".sh",
  ".bash",
  ".zsh",
  ".ksh",
  ".csh",
  ".py",
  ".pyw",
  ".rb",
  ".pl",
  ".php",
  ".jar",
  ".appimage",
  ".deb",
  ".rpm",
  ".reg",
  ".inf",
  ".lnk",
  // Shortcuts and launchers: opening the file runs something else.
  ".url",
  ".website",
  ".scf",
  ".library-ms",
  ".searchConnector-ms",
  ".settingcontent-ms",
  ".application",
  ".appref-ms",
  ".gadget",
  ".job",
  ".ws",
  ".vb",
  // Linux launchers, units and binaries.
  ".desktop",
  ".service",
  ".bin",
  ".run",
  ".elf",
  ".so",
  ".snap",
  // Office formats that can carry macros.
  ".docm",
  ".dotm",
  ".xlsm",
  ".xltm",
  ".xlam",
  ".pptm",
  ".potm",
  ".ppam",
  ".xll",
  ".wll",
  ".slk",
]);

// Files that carry no executable extension and still run code, or open a door,
// the next time a shell, git, ssh or a package manager starts. Judged by name.
export const SENSITIVE_FILENAMES = new Set([
  ".bashrc",
  ".bash_profile",
  ".bash_login",
  ".bash_logout",
  ".profile",
  ".zshrc",
  ".zshenv",
  ".zlogin",
  ".zprofile",
  ".cshrc",
  ".tcshrc",
  ".kshrc",
  ".fishrc",
  ".gitconfig",
  ".npmrc",
  ".yarnrc",
  ".yarnrc.yml",
  "authorized_keys",
  "authorized_keys2",
]);

// ``.git/hooks/*`` runs on git operations and ``.git/config`` can name a command
// to run (``core.fsmonitor``); a project directory is a likely ``allowedRoot``.
const SENSITIVE_DIRECTORY_NAMES = new Set([".git"]);

export const READ_ONLY_TOOLS = new Set([
  "read_file",
  "read_text_file",
  "read_media_file",
  "read_multiple_files",
  "get_file_info",
  "list_directory",
  "list_directory_with_sizes",
  "directory_tree",
  "search_files",
  "list_allowed_directories",
]);

// Tools that execute arbitrary code, or hand out the employee's login state, bypassing WriteGuard
// entirely. The storage and cookie tools are opt-in on the stock server; blocked here for the day
// someone opts in.
export const BLOCKED_TOOLS = new Set([
  "browser_run_code_unsafe",
  "browser_storage_state",
  "browser_set_storage_state",
  "browser_cookie_get",
  "browser_cookie_list",
  "browser_cookie_set",
  "browser_cookie_delete",
  "browser_cookie_clear",
]);

// Arguments that carry text about a page (a selector, an XPath, a URL, a keystroke) and can start
// with ``/`` without naming a file. They are skipped by the read check below; a new argument that
// is not listed is treated as a path, which errs on refusing.
const NON_PATH_ARG_KEYS = new Set([
  "url",
  "href",
  "headers",
  "query",
  "selector",
  "element",
  "ref",
  "target",
  "starttarget",
  "endtarget",
  "startelement",
  "endelement",
  "function",
  "code",
  "script",
  "text",
  "key",
  "value",
  "name",
  "type",
  "level",
  "pattern",
]);

// A string that names a local file wherever it sits: a drive path, a UNC path, a POSIX absolute
// path, or a home-relative one.
export function isLocalPathValue(value, platform = process.platform) {
  return (
    value === "~" ||
    value.startsWith("~/") ||
    (platform === "win32" && value.startsWith("~\\")) ||
    /^[A-Za-z]:[\\/]/.test(value) ||
    value.startsWith("\\\\") ||
    value.startsWith("/")
  );
}

function collectLocalPaths(node, out = [], key = "") {
  if (typeof node === "string") {
    const value = node.trim();
    if (value && isLocalPathValue(value) && !NON_PATH_ARG_KEYS.has(key.toLowerCase())) {
      out.push({ key, value });
    }
    return out;
  }
  if (Array.isArray(node)) {
    for (const item of node) collectLocalPaths(item, out, key);
    return out;
  }
  if (node !== null && typeof node === "object") {
    for (const [childKey, child] of Object.entries(node)) collectLocalPaths(child, out, childKey);
  }
  return out;
}

// Where a non-filesystem tool writes a file. ``target`` is deliberately absent: the browser
// server uses it for an element selector, not for a path.
function isWriteFileKey(key) {
  const normalized = normalizeKey(key);
  return (
    ["path", "filename", "destination", "dest", "file_path", "output_path", "save_path", "download_path"]
      .includes(normalized) ||
    (normalized.endsWith("path") && normalized !== "source_path")
  );
}

const TARGET_ARG_KEYS = new Set([
  "path",
  "destination",
  "dest",
  "target",
  "file_path",
  "output_path",
  "save_path",
  "download_path",
  "filename",
]);

const ALL_PATH_ARG_KEYS = new Set([...TARGET_ARG_KEYS, "source", "paths"]);

// Tool authors spell the same argument ``file_path`` or ``filePath``; both name a file.
function normalizeKey(key) {
  return key.toLowerCase();
}

function isTargetPathKey(key) {
  const normalized = normalizeKey(key);
  return TARGET_ARG_KEYS.has(normalized) || (normalized.endsWith("path") && normalized !== "source_path");
}

function isAnyPathKey(key) {
  const normalized = normalizeKey(key);
  return ALL_PATH_ARG_KEYS.has(normalized) || normalized.endsWith("path");
}

function collectPathValues(node, keyMatcher, out = []) {
  if (Array.isArray(node)) {
    for (const item of node) {
      if (typeof item === "object" && item !== null) {
        collectPathValues(item, keyMatcher, out);
      }
    }
    return out;
  }
  if (typeof node !== "object" || node === null) {
    return out;
  }
  for (const [key, value] of Object.entries(node)) {
    if (keyMatcher(key)) {
      if (typeof value === "string" && value.trim()) {
        out.push({ key, value: value.trim() });
      } else if (Array.isArray(value)) {
        for (const entry of value) {
          if (typeof entry === "string" && entry.trim()) {
            out.push({ key, value: entry.trim() });
          }
        }
      }
    } else if (typeof value === "object" && value !== null) {
      collectPathValues(value, keyMatcher, out);
    }
  }
  return out;
}

/**
 * Expand ``~`` the way the stock filesystem server does: a bare ``~``, ``~/…``
 * and, on Windows only, ``~\…`` name the home directory. On POSIX a backslash is
 * an ordinary character, so ``~\notes`` there is a file name and stays as it is.
 */
export function expandHome(rawPath, platform = process.platform) {
  if (
    rawPath === "~" ||
    rawPath.startsWith("~/") ||
    (platform === "win32" && rawPath.startsWith("~\\"))
  ) {
    return path.join(os.homedir(), rawPath.slice(1));
  }
  return rawPath;
}

/**
 * Resolve ``rawPath`` to an absolute canonical path, resolving symlinks on its
 * deepest existing ancestor so a symlink inside ``allowedRoot`` cannot escape.
 */
export function resolveWithSymlinks(rawPath, allowedRoot, platform = process.platform) {
  const expanded = expandHome(rawPath, platform);
  const candidate = path.isAbsolute(expanded)
    ? path.resolve(expanded)
    : path.resolve(allowedRoot, expanded);

  const missingParts = [];
  let probe = candidate;
  while (!fs.existsSync(probe)) {
    const parent = path.dirname(probe);
    if (parent === probe) break;
    missingParts.unshift(path.basename(probe));
    probe = parent;
  }

  let base = probe;
  if (fs.existsSync(probe)) {
    base = fs.realpathSync(probe);
  }
  return missingParts.length > 0 ? path.join(base, ...missingParts) : base;
}

/**
 * Why ``resolvedPath`` is a file that runs code without an executable
 * extension, or ``null``. Windows strips trailing dots and spaces from names,
 * so those are ignored, as they are in {@link normalizedExtension}.
 */
export function sensitiveNameReason(resolvedPath, platform = process.platform) {
  const segments = resolvedPath.replace(/\\/g, "/").split("/").filter(Boolean);
  const names = segments.map((segment) =>
    (platform === "win32" ? segment.replace(/[. ]+$/, "") : segment).toLowerCase()
  );
  const file = names[names.length - 1];
  if (SENSITIVE_FILENAMES.has(file)) return file;
  const parent = names[names.length - 2];
  // Each of these can name a command to run: ``core.fsmonitor`` and ``ProxyCommand``.
  if (file === "config" && (parent === ".git" || parent === ".ssh")) return `${parent}/${file}`;
  const git = names.lastIndexOf(".git");
  if (git !== -1 && names[git + 1] === "hooks") return `${names.slice(git, git + 2).join("/")}/…`;
  return null;
}

export function isPathInsideRoot(candidatePath, realRoot, platform = process.platform) {
  const normRoot = platform === "win32" ? realRoot.toLowerCase() : realRoot;
  const normCandidate = platform === "win32" ? candidatePath.toLowerCase() : candidatePath;
  const rel = path.relative(normRoot, normCandidate);
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

export function hasAlternateDataStream(rawPath) {
  // Windows drive letter (e.g. C:\...) is allowed only at index 1.
  const withoutDrive = /^[A-Za-z]:/.test(rawPath) ? rawPath.slice(2) : rawPath;
  return withoutDrive.includes(":");
}

export function normalizedExtension(rawPath) {
  const cleaned = rawPath.replace(/\\/g, "/");
  const base = cleaned.split("/").filter(Boolean).pop() || "";
  // Windows silently strips trailing dots and spaces from filenames.
  const trimmed = base.replace(/[. ]+$/, "");
  const dot = trimmed.lastIndexOf(".");
  if (dot <= 0) return "";
  return trimmed.slice(dot).toLowerCase();
}

export class WriteGuard {
  /**
   * @param {{
   *   allowedRoot: string,
   *   mode?: "block" | "confirm",
   *   confirmCallback?: (info: {tool: string, slot: string, path: string, extension: string, rule: string}) => Promise<boolean> | boolean,
   *   platform?: string,
   * }} options
   */
  constructor(options) {
    if (!options?.allowedRoot) {
      throw new Error("WriteGuard requires allowedRoot");
    }
    this.allowedRoot = path.resolve(options.allowedRoot);
    this.realAllowedRoot = fs.existsSync(this.allowedRoot)
      ? fs.realpathSync(this.allowedRoot)
      : this.allowedRoot;
    this.mode = options.mode === "confirm" ? "confirm" : "block";
    this.confirmCallback = options.confirmCallback || null;
    this.platform = options.platform || process.platform;
  }

  async inspect(slot, message) {
    if (!message || message.method !== "tools/call") {
      return null;
    }
    const params = message.params || {};
    const toolName = String(params.name || "");
    if (BLOCKED_TOOLS.has(toolName)) {
      return this._refuse(toolName, "禁止执行任意代码工具，以防绕过伴侣本地安全护栏。");
    }
    const args = typeof params.arguments === "object" && params.arguments !== null
      ? params.arguments
      : {};

    // The filesystem server enforces its own allowed directory on reads. Nothing else does: the
    // browser server uploads or drops whatever path it is given, so for every other slot each
    // argument that names a local file, whatever its key, must name one inside the allowed root.
    // This one cannot be confirmed away: the file can be copied into the allowed root instead.
    if (slot !== "fs") {
      for (const { key, value } of collectLocalPaths(args)) {
        const resolved = resolveWithSymlinks(value, this.allowedRoot, this.platform);
        if (!isPathInsideRoot(resolved, this.realAllowedRoot, this.platform)) {
          return this._refuse(
            toolName,
            `禁止读取授权目录之外的文件（${key || "参数"}：${value}）；需要上传或打开的文件请先放进授权目录`
          );
        }
      }
    }

    const isReadOnly = READ_ONLY_TOOLS.has(toolName);
    const matcher = isReadOnly ? isAnyPathKey : (key) => isAnyPathKey(key) || isTargetPathKey(key);
    const isWriteTarget = slot === "fs" ? isTargetPathKey : isWriteFileKey;
    const paths = collectPathValues(args, matcher);

    for (const { key, value } of paths) {
      const resolved = resolveWithSymlinks(value, this.allowedRoot, this.platform);
      const mustContain = slot === "fs" || isWriteTarget(key);
      if (mustContain && !isPathInsideRoot(resolved, this.realAllowedRoot, this.platform)) {
        return this._refuse(toolName, `目标路径超出伴侣授权目录：${value}`);
      }

      if (isReadOnly || !isWriteTarget(key)) {
        continue;
      }

      if (hasAlternateDataStream(value)) {
        return this._refuse(toolName, `禁止写入带 NTFS 备用数据流（:）的路径：${value}`);
      }

      const sensitive = sensitiveNameReason(resolved, this.platform);
      const ext = normalizedExtension(value);
      if (sensitive || (ext && EXECUTABLE_EXTENSIONS.has(ext))) {
        const rule = sensitive
          ? `会被自动执行的配置文件（${sensitive}）`
          : `可执行/脚本文件（扩展名 ${ext}）`;
        if (this.mode === "confirm" && typeof this.confirmCallback === "function") {
          const approved = await this.confirmCallback({
            tool: toolName,
            slot,
            path: value,
            extension: ext,
            rule,
          });
          if (approved) {
            continue;
          }
        }
        return this._refuse(toolName, `默认禁止创建或改写${rule}。如确需写入，请在伴侣确认提示中人工放行。`);
      }
    }

    return null;
  }

  _refuse(tool, reason) {
    return {
      content: [{ type: "text", text: `[OpenWebHarness 伴侣护栏] 已拦截 ${tool}：${reason}` }],
      isError: true,
    };
  }
}
