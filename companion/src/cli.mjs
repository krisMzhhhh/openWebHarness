#!/usr/bin/env node
/**
 * OpenWebHarness Local Companion CLI (Windows / Linux only).
 */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import readline from "node:readline/promises";
import { fileURLToPath } from "node:url";
import { CompanionClient, resolveCompanionPlatform } from "./client.mjs";
import { PanicController } from "./panic.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const COMPANION_ROOT = path.resolve(__dirname, "..");

function parseArgs(argv) {
  const args = {};
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token.startsWith("--")) continue;
    const key = token.slice(2);
    if (key === "insecure" || key === "help") {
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
      "Usage: openharness-companion --url <wss://.../api/companion/ws> --token <owhc_...> --root <dir> [--guard-mode block|confirm] [--ca <pem>] [--insecure] [--fs-bin <path>]"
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
  if (!url || !token || !root) {
    console.error("Missing required --url, --token, or --root");
    process.exit(2);
  }

  const allowedRoot = path.resolve(root);
  fs.mkdirSync(allowedRoot, { recursive: true });

  const fsBin = cli["fs-bin"] || fileCfg.fsBin || defaultFsBin();
  const guardMode = cli["guard-mode"] || fileCfg.guardMode || "block";
  const caPemPath = cli.ca || process.env.OWH_CA_CERT || fileCfg.caPemPath;
  const rejectUnauthorized = cli.insecure ? false : (fileCfg.rejectUnauthorized ?? true);
  const deviceName = cli["device-name"] || fileCfg.deviceName || os.hostname();

  const confirmCallback =
    guardMode === "confirm" && process.stdin.isTTY
      ? async ({ tool, path: targetPath, rule }) => {
          const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
          try {
            const answer = await rl.question(
              `[伴侣护栏确认] 工具 ${tool} 请求写入${rule}：${targetPath}\n输入 yes 放行，其他键拒绝: `
            );
            return answer.trim().toLowerCase() === "yes";
          } finally {
            rl.close();
          }
        }
      : undefined;

  const client = new CompanionClient({
    url,
    token,
    allowedRoot,
    platform,
    deviceName,
    guardMode,
    confirmCallback,
    caPemPath,
    rejectUnauthorized,
    slots: {
      fs: {
        command: process.execPath,
        args: [fsBin, allowedRoot],
        cwd: allowedRoot,
      },
    },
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
    `[companion] Connected (${platform}) root=${allowedRoot} guard=${guardMode}. Press Ctrl+P to PANIC STOP.`
  );
}

main().catch((err) => {
  console.error(`[companion] Fatal: ${err.message}`);
  process.exit(1);
});
