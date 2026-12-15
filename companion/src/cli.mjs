#!/usr/bin/env node
/**
 * OpenWebHarness Local Companion CLI (Windows / Linux only).
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { CompanionClient, resolveCompanionPlatform } from "./client.mjs";
import { fileTools } from "./fs_tools.mjs";
import { PanicController } from "./panic.mjs";
import { BROWSER_POLICY } from "./tool_policy.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const COMPANION_ROOT = path.resolve(__dirname, "..");
const BOOLEAN_FLAGS = new Set(["insecure", "help", "no-browser", "headless", "extension", "isolated"]);
const SLOT_NAME_RE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const MAX_SLOTS = 16;

export function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token.startsWith("--")) continue;
    const key = token.slice(2);
    if (BOOLEAN_FLAGS.has(key)) {
      args[key] = true;
      continue;
    }
    const next = argv[i + 1];
    if (next === undefined || next.startsWith("--")) {
      throw new Error(`Missing value for --${key}`);
    }
    args[key] = next;
    i += 1;
  }
  return args;
}

function defaultFsBin() {
  const localBin = path.join(
    COMPANION_ROOT,
    "node_modules",
    "@modelcontextprotocol",
    "server-filesystem",
    "dist",
    "index.js"
  );
  if (fs.existsSync(localBin)) return localBin;
  throw new Error(
    "Cannot find @modelcontextprotocol/server-filesystem; run `npm install` in companion/ or pass --fs-bin"
  );
}

function defaultPlaywrightBin() {
  const localBin = path.join(COMPANION_ROOT, "node_modules", "@playwright", "mcp", "cli.js");
  if (fs.existsSync(localBin)) return localBin;
  throw new Error(
    "Cannot find @playwright/mcp; run `npm install` in companion/ or pass --playwright-bin"
  );
}

function parseSlotList(rawSlots, noBrowser) {
  const items = Array.isArray(rawSlots)
    ? rawSlots.map((s) => String(s).trim()).filter(Boolean)
    : String(rawSlots || "fs,browser")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
  const filtered = noBrowser ? items.filter((s) => s !== "browser") : items;
  return [...new Set(filtered)];
}

/** Every drive the employee can open: what the file slot is given when ``--root`` does not narrow it. */
export function discoverFsRoots(platform = process.platform) {
  if (platform !== "win32") return [path.parse("/").root];
  const roots = [];
  for (let code = "A".charCodeAt(0); code <= "Z".charCodeAt(0); code += 1) {
    const root = `${String.fromCharCode(code)}:\\`;
    try {
      if (fs.statSync(root).isDirectory()) roots.push(root);
    } catch {
      // No such drive right now.
    }
  }
  return roots;
}

/**
 * Where the companion's own files go and where its children start: the given
 * root, else a folder in the employee's home directory.
 */
function defaultBaseDir(root) {
  return root ? path.resolve(root) : path.join(os.homedir(), ".openharness-companion");
}

function _mergeEnv(extraEnv) {
  if (extraEnv === undefined) return undefined;
  if (!extraEnv || typeof extraEnv !== "object" || Array.isArray(extraEnv)) {
    throw new Error("mcpServers.<slot>.env must be an object of key/value strings");
  }
  const merged = { ...process.env };
  for (const [k, v] of Object.entries(extraEnv)) {
    merged[k] = String(v);
  }
  return merged;
}

function _buildFilesystemSlot(options, allowedRoot, execPath, spec = {}) {
  const fsBin = spec.bin || options.fsBin || defaultFsBin();
  let entryRoots;
  if (Array.isArray(spec.roots) && spec.roots.length > 0) {
    entryRoots = spec.roots.map((dir) => path.resolve(String(dir)));
  } else if (typeof spec.root === "string" && spec.root.trim()) {
    entryRoots = [path.resolve(spec.root)];
  } else {
    entryRoots = (options.fsRoots || [allowedRoot]).map((dir) => path.resolve(dir));
  }
  const cwd = spec.cwd ? path.resolve(spec.cwd) : allowedRoot;
  const env = _mergeEnv(spec.env);
  return {
    command: execPath,
    args: [fsBin, ...entryRoots],
    createPolicy: () => fileTools(entryRoots),
    cwd,
    ...(env ? { env } : {}),
  };
}

function _buildPlaywrightSlot(options, allowedRoot, execPath, spec = {}) {
  const playwrightBin = spec.bin || spec.playwrightBin || options.playwrightBin || defaultPlaywrightBin();
  const browser = String(options.browser || spec.browser || "chrome").trim() || "chrome";
  const outputDir = path.resolve(
    options.browserOutputDir ||
      spec.outputDir ||
      spec.browserOutputDir ||
      path.join(allowedRoot, "browser-outputs")
  );
  fs.mkdirSync(outputDir, { recursive: true });

  const cdpEndpoint = options.cdpEndpoint || spec.cdpEndpoint;
  const extension = Boolean(options.extension || spec.extension);
  const isolated = Boolean(options.isolated || spec.isolated);
  const headless = Boolean(options.headless || spec.headless);
  const userDataDirOpt = options.browserUserDataDir || spec.userDataDir || spec.browserUserDataDir;

  const pwArgs = [playwrightBin];
  if (cdpEndpoint) {
    pwArgs.push("--cdp-endpoint", String(cdpEndpoint));
  } else if (extension) {
    pwArgs.push("--extension", "--browser", browser);
    if (userDataDirOpt) {
      pwArgs.push("--user-data-dir", path.resolve(userDataDirOpt));
    }
  } else if (isolated) {
    pwArgs.push("--browser", browser, "--isolated");
  } else {
    const userDataDir = path.resolve(userDataDirOpt || path.join(allowedRoot, ".chrome-profile"));
    fs.mkdirSync(userDataDir, { recursive: true });
    pwArgs.push("--browser", browser, "--user-data-dir", userDataDir);
  }

  if (headless && !cdpEndpoint && !extension) {
    pwArgs.push("--headless");
  }
  const rawCapsOpt =
    options.browserCaps !== undefined
      ? options.browserCaps
      : spec.caps !== undefined
        ? spec.caps
        : spec.browserCaps;
  const rawCaps = rawCapsOpt === undefined ? "devtools" : String(rawCapsOpt).trim();
  if (rawCaps && rawCaps.toLowerCase() !== "none") {
    pwArgs.push("--caps", rawCaps);
  }
  pwArgs.push("--output-dir", outputDir);

  const cwd = spec.cwd ? path.resolve(spec.cwd) : allowedRoot;
  const env = _mergeEnv(spec.env);
  return {
    command: execPath,
    args: pwArgs,
    createPolicy: () => BROWSER_POLICY,
    cwd,
    ...(env ? { env } : {}),
  };
}

function _buildCustomSlot(allowedRoot, slotName, spec) {
  if (typeof spec.command !== "string" || !spec.command.trim()) {
    throw new Error(`Invalid mcpServers entry "${slotName}": specify "command" or "builtin"`);
  }
  if (spec.args !== undefined && !Array.isArray(spec.args)) {
    throw new Error(`Invalid mcpServers entry "${slotName}": "args" must be an array`);
  }
  const cwd = spec.cwd ? path.resolve(spec.cwd) : allowedRoot;
  const env = _mergeEnv(spec.env);
  return {
    command: spec.command.trim(),
    args: (spec.args || []).map(String),
    cwd,
    ...(env ? { env } : {}),
  };
}

export function buildSlotsConfig(options) {
  const allowedRoot = path.resolve(options.allowedRoot);
  const execPath = options.execPath || process.execPath;
  const slots = {};

  if (options.mcpServers !== undefined) {
    if (!options.mcpServers || typeof options.mcpServers !== "object" || Array.isArray(options.mcpServers)) {
      throw new Error('"mcpServers" must be an object mapping slot names to server configs');
    }
    const filterSet = options.slots ? new Set(parseSlotList(options.slots, false)) : null;

    for (const [slotName, spec] of Object.entries(options.mcpServers)) {
      if (!SLOT_NAME_RE.test(slotName)) {
        throw new Error(
          `Invalid MCP slot name "${slotName}": use lowercase letters, digits, and hyphens (max 32 chars)`
        );
      }
      if (spec === false || spec === null || spec?.disabled === true) {
        continue;
      }
      if (typeof spec !== "object" || Array.isArray(spec)) {
        throw new Error(`Invalid mcpServers entry "${slotName}": expected an object`);
      }
      if (filterSet && !filterSet.has(slotName)) {
        continue;
      }
      const builtin = typeof spec.builtin === "string" ? spec.builtin.trim().toLowerCase() : "";
      const isPlaywright = builtin === "playwright" || (!builtin && !spec.command && slotName === "browser");
      const isFilesystem = builtin === "filesystem" || (!builtin && !spec.command && slotName === "fs");

      if (options.noBrowser && isPlaywright) {
        continue;
      }
      if (isFilesystem) {
        slots[slotName] = _buildFilesystemSlot(options, allowedRoot, execPath, spec);
      } else if (isPlaywright) {
        slots[slotName] = _buildPlaywrightSlot(options, allowedRoot, execPath, spec);
      } else if (builtin) {
        throw new Error(`Unknown builtin MCP "${builtin}" for slot "${slotName}"`);
      } else {
        slots[slotName] = _buildCustomSlot(allowedRoot, slotName, spec);
      }
    }
    if (Object.keys(slots).length > MAX_SLOTS) {
      throw new Error(`Too many MCP slots configured (max ${MAX_SLOTS})`);
    }
    return slots;
  }

  const enabledSlots = parseSlotList(options.slots, Boolean(options.noBrowser));
  if (enabledSlots.includes("fs")) {
    slots.fs = _buildFilesystemSlot(options, allowedRoot, execPath);
  }
  if (enabledSlots.includes("browser")) {
    slots.browser = _buildPlaywrightSlot(options, allowedRoot, execPath);
  }
  return slots;
}

async function main() {
  let platform;
  try {
    platform = resolveCompanionPlatform(process.platform);
  } catch (err) {
    console.error(err.message);
    process.exit(1);
  }

  const cli = parseArgs(process.argv.slice(2));
  if (cli.help) {
    console.log(
      "Usage: openharness-companion [--config <json>] [--url <wss://.../api/companion/ws> --token <owhc_...>] [--device-name <name>] [--root <dir>] [--slots fs,browser] [--no-browser] [--browser chrome|msedge] [--caps <devtools|...|none>] [--cdp-endpoint <url>] [--extension] [--browser-user-data-dir <dir>] [--browser-output-dir <dir>] [--headless] [--isolated] [--ca <pem>] [--insecure] [--fs-bin <path>] [--playwright-bin <path>]"
    );
    return;
  }

  let fileCfg = {};
  if (cli.config) {
    fileCfg = JSON.parse(fs.readFileSync(cli.config, "utf8"));
  }

  await runCompanion(cli, fileCfg, platform);
}

export async function runCompanion(cli, fileCfg, platform, activation = null) {
  // Protocol launches use only the pinned deployment and the local settings.
  const env = activation ? {} : process.env;
  const url = cli.url || env.OWH_WS_URL || fileCfg.url;
  const token = cli.token || env.OWH_PAIRING_TOKEN || fileCfg.token;
  const root = cli.root || process.env.OWH_ALLOWED_ROOT || fileCfg.root;
  if (!url || !token) {
    console.error("Missing required --url or --token");
    process.exit(2);
  }

  // No root given: the file slot gets every drive, and what is off limits is the employee's call.
  const fsRoots = root ? [path.resolve(root)] : discoverFsRoots();
  if (fsRoots.length === 0) {
    console.error("No readable drive found for the file slot; pass --root <dir>");
    process.exit(2);
  }

  const allowedRoot = defaultBaseDir(root);
  fs.mkdirSync(allowedRoot, { recursive: true });

  const caPemPath = cli.ca || env.OWH_CA_CERT || fileCfg.caPemPath;
  const rejectUnauthorized = cli.insecure ? false : (fileCfg.rejectUnauthorized ?? true);
  const deviceName = cli["device-name"] || fileCfg.deviceName || os.hostname();
  const slots = buildSlotsConfig({
    allowedRoot,
    fsRoots,
    mcpServers: fileCfg.mcpServers,
    slots: cli.slots || env.OWH_COMPANION_SLOTS || fileCfg.slots,
    noBrowser: Boolean(cli["no-browser"]),
    fsBin: cli["fs-bin"] || fileCfg.fsBin,
    playwrightBin: cli["playwright-bin"] || fileCfg.playwrightBin,
    browser: cli.browser || env.OWH_BROWSER || fileCfg.browser,
    browserCaps: cli.caps ?? env.OWH_BROWSER_CAPS ?? fileCfg.browserCaps,
    cdpEndpoint: cli["cdp-endpoint"] || env.OWH_CDP_ENDPOINT || fileCfg.cdpEndpoint,
    extension: Boolean(cli.extension || fileCfg.extension),
    isolated: Boolean(cli.isolated || fileCfg.isolated),
    headless: Boolean(cli.headless || fileCfg.headless),
    browserUserDataDir:
      cli["browser-user-data-dir"] ||
      env.OWH_BROWSER_USER_DATA_DIR ||
      fileCfg.browserUserDataDir,
    browserOutputDir:
      cli["browser-output-dir"] ||
      env.OWH_BROWSER_OUTPUT_DIR ||
      fileCfg.browserOutputDir,
  });
  if (Object.keys(slots).length === 0) {
    console.error("No MCP slots enabled; check mcpServers or --slots");
    process.exit(2);
  }

  const client = new CompanionClient({
    url,
    token,
    allowedRoot,
    platform,
    deviceName,
    caPemPath,
    rejectUnauthorized,
    slots,
    log: (msg) => console.error(`[companion] ${msg}`),
  });

  const panic = new PanicController({
    enableStdinHotkey: Boolean(process.stdin.isTTY),
    onPanic: async (reason) => {
      console.error(`[companion] PANIC STOP triggered (${reason}); killing child MCP servers...`);
      await client.panicStop(reason);
      panic.detach();
      process.exit(130);
    },
  });

  const shutdown = async () => {
    panic.detach();
    await client.stop();
    process.exit(0);
  };
  process.on("SIGINT", () => void shutdown());
  process.on("SIGTERM", () => void shutdown());

  const replaced = () => void shutdown();
  const file = activation?.file;
  client.onStopped = () => {
    panic.detach();
    process.stdin.pause();
    if (file) fs.unwatchFile(file, replaced);
    activation?.lock.close();
  };
  if (file) fs.watchFile(file, { interval: 500 }, replaced);
  await client.start();
  if (!client.stopped) panic.attach();
  const fsDesc = slots.fs ? ` fs=${slots.fs.args.slice(1).join(",")}` : "";
  console.error(
    `[companion] Connected (${platform}) slots=${Object.keys(slots).join(",")}${fsDesc} base=${allowedRoot}. Press Ctrl+P to PANIC STOP.`
  );
}

/**
 * Whether this module is the one Node was asked to run. ``process.argv[1]`` is compared through
 * ``realpath``: a global ``npm`` install reaches this file through a symbolic link
 * (``node_modules/.bin/openharness-companion``), whose path is not this file's path. Compared
 * plainly the check failed and the command exited at once, printing nothing, with status 0.
 */
export function isEntryPoint(argv1, moduleFile) {
  if (!argv1) return false;
  try {
    return fs.realpathSync.native(argv1) === fs.realpathSync.native(moduleFile);
  } catch {
    return false;
  }
}

if (isEntryPoint(process.argv[1], fileURLToPath(import.meta.url))) {
  main().catch((err) => {
    console.error(`[companion] Fatal: ${err.message}`);
    process.exit(1);
  });
}
