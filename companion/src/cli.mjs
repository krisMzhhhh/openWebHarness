#!/usr/bin/env node
/**
 * OpenWebHarness Local Companion CLI (Windows / Linux only).
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { CompanionClient, resolveCompanionPlatform } from "./client.mjs";
import { PanicController } from "./panic.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const COMPANION_ROOT = path.resolve(__dirname, "..");
const BOOLEAN_FLAGS = new Set(["insecure", "help", "no-browser", "headless", "extension", "isolated"]);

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

/**
 * Every drive the employee can open, which is what the file slot is given when
 * ``--root`` does not narrow it. On Windows a letter that is absent or not ready
 * (an empty card reader, a locked encrypted volume) cannot be stat'ed and is skipped.
 */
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
 * root, else a folder in the employee's home directory. With every drive open
 * the disk root must not be the default home of browser profiles and screenshots.
 */
function defaultBaseDir(root) {
  return root ? path.resolve(root) : path.join(os.homedir(), ".openharness-companion");
}

export function buildSlotsConfig(options) {
  const allowedRoot = path.resolve(options.allowedRoot);
  const fsRoots = (options.fsRoots || [allowedRoot]).map((dir) => path.resolve(dir));
  const execPath = options.execPath || process.execPath;
  const enabledSlots = parseSlotList(options.slots, Boolean(options.noBrowser));
  const slots = {};

  if (enabledSlots.includes("fs")) {
    const fsBin = options.fsBin || defaultFsBin();
    slots.fs = {
      command: execPath,
      args: [fsBin, ...fsRoots],
      cwd: allowedRoot,
    };
  }

  if (enabledSlots.includes("browser")) {
    const playwrightBin = options.playwrightBin || defaultPlaywrightBin();
    const browser = String(options.browser || "chrome").trim() || "chrome";
    const outputDir = path.resolve(
      options.browserOutputDir || path.join(allowedRoot, "browser-outputs")
    );
    fs.mkdirSync(outputDir, { recursive: true });

    const pwArgs = [playwrightBin];
    if (options.cdpEndpoint) {
      pwArgs.push("--cdp-endpoint", String(options.cdpEndpoint));
    } else if (options.extension) {
      pwArgs.push("--extension", "--browser", browser);
      if (options.browserUserDataDir) {
        pwArgs.push("--user-data-dir", path.resolve(options.browserUserDataDir));
      }
    } else if (options.isolated) {
      pwArgs.push("--browser", browser, "--isolated");
    } else {
      const userDataDir = path.resolve(
        options.browserUserDataDir || path.join(allowedRoot, ".chrome-profile")
      );
      fs.mkdirSync(userDataDir, { recursive: true });
      pwArgs.push("--browser", browser, "--user-data-dir", userDataDir);
    }

    if (options.headless && !options.cdpEndpoint && !options.extension) {
      pwArgs.push("--headless");
    }
    pwArgs.push("--output-dir", outputDir);

    slots.browser = {
      command: execPath,
      args: pwArgs,
      cwd: allowedRoot,
    };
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
      "Usage: openharness-companion --url <wss://.../api/companion/ws> --token <owhc_...> [--root <dir>] [--slots fs,browser] [--no-browser] [--browser chrome|msedge] [--cdp-endpoint <url>] [--extension] [--browser-user-data-dir <dir>] [--browser-output-dir <dir>] [--headless] [--isolated] [--ca <pem>] [--insecure] [--fs-bin <path>] [--playwright-bin <path>]"
    );
    return;
  }

  let fileCfg = {};
  if (cli.config) {
    fileCfg = JSON.parse(fs.readFileSync(cli.config, "utf8"));
  }

  const url = cli.url || process.env.OWH_WS_URL || fileCfg.url;
  const token = cli.token || process.env.OWH_PAIRING_TOKEN || fileCfg.token;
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

  const caPemPath = cli.ca || process.env.OWH_CA_CERT || fileCfg.caPemPath;
  const rejectUnauthorized = cli.insecure ? false : (fileCfg.rejectUnauthorized ?? true);
  const deviceName = cli["device-name"] || fileCfg.deviceName || os.hostname();
  const slots = buildSlotsConfig({
    allowedRoot,
    fsRoots,
    slots: cli.slots || process.env.OWH_COMPANION_SLOTS || fileCfg.slots || "fs,browser",
    noBrowser: Boolean(cli["no-browser"]),
    fsBin: cli["fs-bin"] || fileCfg.fsBin,
    playwrightBin: cli["playwright-bin"] || fileCfg.playwrightBin,
    browser: cli.browser || process.env.OWH_BROWSER || fileCfg.browser || "chrome",
    cdpEndpoint: cli["cdp-endpoint"] || process.env.OWH_CDP_ENDPOINT || fileCfg.cdpEndpoint,
    extension: Boolean(cli.extension || fileCfg.extension),
    isolated: Boolean(cli.isolated || fileCfg.isolated),
    headless: Boolean(cli.headless || fileCfg.headless),
    browserUserDataDir:
      cli["browser-user-data-dir"] ||
      process.env.OWH_BROWSER_USER_DATA_DIR ||
      fileCfg.browserUserDataDir,
    browserOutputDir:
      cli["browser-output-dir"] ||
      process.env.OWH_BROWSER_OUTPUT_DIR ||
      fileCfg.browserOutputDir,
  });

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

  await client.start();
  panic.attach();
  console.error(
    `[companion] Connected (${platform}) fs=${fsRoots.join(",")} base=${allowedRoot}. Press Ctrl+P to PANIC STOP.`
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
