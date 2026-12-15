#!/usr/bin/env node
/**
 * Build an offline portable OpenWebHarness Companion bundle (Windows / Linux only).
 */

import crypto from "node:crypto";
import { trustedOrigin } from "../src/activation.mjs";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_COMPANION_ROOT = path.resolve(__dirname, "..");

export function normalizeTargetPlatform(raw) {
  const val = String(raw || "").trim().toLowerCase();
  if (val === "windows" || val === "win32") return "windows";
  if (val === "linux") return "linux";
  throw new Error(`Unsupported target platform: ${raw} (only windows and linux are supported)`);
}

function sha256File(filePath) {
  const hash = crypto.createHash("sha256");
  hash.update(fs.readFileSync(filePath));
  return hash.digest("hex");
}

function copyTree(src, dst) {
  fs.mkdirSync(dst, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const s = path.join(src, entry.name);
    const d = path.join(dst, entry.name);
    if (entry.isDirectory()) {
      copyTree(s, d);
    } else if (entry.isSymbolicLink()) {
      // Materialize symlinks so the portable bundle has no dangling links.
      const real = fs.realpathSync(s);
      if (fs.statSync(real).isDirectory()) copyTree(real, d);
      else fs.copyFileSync(real, d);
    } else {
      fs.copyFileSync(s, d);
    }
  }
}

export function buildPortableBundle({
  targetPlatform,
  outDir,
  companionRoot = DEFAULT_COMPANION_ROOT,
  nodeBinaryPath = undefined,
  includeNode = true,
  origin,
  caPath,
} = {}) {
  if (caPath && !origin) throw new Error("--ca requires --origin");
  const portal = origin ? trustedOrigin(origin) : null;
  const platform = normalizeTargetPlatform(targetPlatform || process.platform);
  const root = path.resolve(companionRoot);
  const pkg = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
  const nodeModulesDir = path.join(root, "node_modules");
  if (!fs.existsSync(nodeModulesDir)) {
    throw new Error(`Missing node_modules under ${root}; run npm install first`);
  }

  const bundleName = `openharness-companion-${pkg.version}-${platform}`;
  const bundleDir = path.resolve(outDir, bundleName);
  fs.rmSync(bundleDir, { recursive: true, force: true });
  fs.mkdirSync(bundleDir, { recursive: true });

  copyTree(path.join(root, "src"), path.join(bundleDir, "src"));
  copyTree(nodeModulesDir, path.join(bundleDir, "node_modules"));
  fs.copyFileSync(path.join(root, "package.json"), path.join(bundleDir, "package.json"));
  fs.copyFileSync(path.join(root, "README.md"), path.join(bundleDir, "README.md"));

  const hostPlatform = process.platform === "win32" ? "windows" : process.platform;
  const resolvedNodeBin =
    nodeBinaryPath || (includeNode && hostPlatform === platform ? process.execPath : null);
  if (includeNode && !resolvedNodeBin) {
    // This host's node.exe cannot run on the target. Never ship a "portable" bundle that
    // quietly depends on a Node the target may not have.
    throw new Error(
      `Cannot bundle a Node runtime for ${platform} from this ${hostPlatform} host. ` +
        `Pass --node-bin <path to a node binary built for ${platform}>, ` +
        `or --skip-node to build a bundle that uses the Node installed on the target machine.`
    );
  }
  const needsSystemNode = !resolvedNodeBin;
  let bundledNodeRel = null;
  if (includeNode && resolvedNodeBin) {
    if (!fs.existsSync(resolvedNodeBin)) {
      throw new Error(`Node binary not found: ${resolvedNodeBin}`);
    }
    const exeName = platform === "windows" ? "node.exe" : "node";
    const runtimeDir = path.join(bundleDir, "runtime");
    fs.mkdirSync(runtimeDir, { recursive: true });
    const dstNode = path.join(runtimeDir, exeName);
    fs.copyFileSync(resolvedNodeBin, dstNode);
    if (platform === "linux") {
      fs.chmodSync(dstNode, 0o755);
    }
    bundledNodeRel = `runtime/${exeName}`;
  }

  fs.writeFileSync(
    path.join(bundleDir, "companion.config.example.json"),
    JSON.stringify(
      {
        url: "wss://portal.local:8443/api/companion/ws",
        token: "owhc_replace_with_pairing_token",
        caPemPath: "./portal.crt",
        mcpServers: {
          fs: { builtin: "filesystem" },
          browser: { builtin: "playwright", browser: "chrome", caps: "devtools" },
        },
      },
      null,
      2
    ) + "\n",
    "utf8"
  );

  if (platform === "windows") {
    const nodeCmd = bundledNodeRel ? `"%~dp0runtime\\node.exe"` : "node";
    fs.writeFileSync(
      path.join(bundleDir, "start-companion.cmd"),
      `@echo off\r\nsetlocal\r\nif "%~1"=="" (\r\n  ${nodeCmd} "%~dp0src\\cli.mjs" --config "%~dp0companion.config.json"\r\n) else (\r\n  ${nodeCmd} "%~dp0src\\cli.mjs" %*\r\n)\r\n`,
      "utf8"
    );
  } else {
    const nodeCmd = bundledNodeRel ? `"$DIR/runtime/node"` : "node";
    const shPath = path.join(bundleDir, "start-companion.sh");
    fs.writeFileSync(
      shPath,
      `#!/usr/bin/env bash\nset -euo pipefail\nDIR="$(cd "$(dirname "\${BASH_SOURCE[0]}")" && pwd)"\nif [ "$#" -eq 0 ]; then\n  exec ${nodeCmd} "$DIR/src/cli.mjs" --config "$DIR/companion.config.json"\nelse\n  exec ${nodeCmd} "$DIR/src/cli.mjs" "$@"\nfi\n`,
      "utf8"
    );
    fs.chmodSync(shPath, 0o755);
  }

  const keyFiles = ["package.json", ...fs.readdirSync(path.join(root, "src")).filter(f => /\.(mjs|cs)$/.test(f)).map(f => "src/" + f)];
  if (portal) {
    fs.copyFileSync(path.join(root, "scripts", "install.mjs"), path.join(bundleDir, "install.mjs"));
    fs.writeFileSync(path.join(bundleDir, "deployment.json"), JSON.stringify({ origin: portal, ca: !!caPath }));
    keyFiles.push("deployment.json", "install.mjs");
    if (caPath) {
      const pem = fs.readFileSync(caPath, "utf8");
      if (pem.includes("PRIVATE KEY") || !pem.includes("BEGIN CERTIFICATE")) {
        throw new Error("Only public PEM certificates are allowed");
      }
      fs.writeFileSync(path.join(bundleDir, "portal.pem"), pem);
      keyFiles.push("portal.pem");
    }
    for (const action of ["install", "uninstall"]) {
      const win = platform === "windows";
      const script = action + (win ? ".cmd" : ".sh");
      const bin = !bundledNodeRel ? "node" : win ? '"%~dp0runtime\\node.exe"' : '"$DIR/runtime/node"';
      const content = win
        ? '@echo off\r\n' + bin + ' "%~dp0install.mjs" ' + action + '\r\npause\r\n'
        : '#!/bin/sh\nset -eu\nDIR="$(cd "$(dirname "$0")" && pwd)"\n' +
          (bundledNodeRel ? 'chmod +x "$DIR/runtime/node"\n' : '') +
          'exec ' + bin + ' "$DIR/install.mjs" ' + action + '\n';
      fs.writeFileSync(path.join(bundleDir, script), content, { mode: 0o755 });
      keyFiles.push(script);
    }
  }
  if (bundledNodeRel) keyFiles.push(bundledNodeRel);
  const checksums = {};
  for (const rel of keyFiles) {
    checksums[rel] = sha256File(path.join(bundleDir, rel));
  }

  const manifest = {
    name: pkg.name,
    version: pkg.version,
    platform,
    bundledNode: bundledNodeRel,
    needsSystemNode: needsSystemNode,
    nodeVersion: process.version,
    dependencies: pkg.dependencies || {},
    checksums,
  };
  fs.writeFileSync(path.join(bundleDir, "manifest.json"), JSON.stringify(manifest, null, 2) + "\n", "utf8");
  return { bundleDir, manifest };
}

function parseCliArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const tok = argv[i];
    if (!tok.startsWith("--")) continue;
    const key = tok.slice(2);
    if (key === "skip-node") {
      out.skipNode = true;
      continue;
    }
    const val = argv[i + 1];
    if (val === undefined || val.startsWith("--")) throw new Error(`Missing value for --${key}`);
    out[key] = val;
    i += 1;
  }
  return out;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const args = parseCliArgs(process.argv.slice(2));
  const res = buildPortableBundle({
    targetPlatform: args.platform || process.platform,
    outDir: args["out-dir"] || path.join(DEFAULT_COMPANION_ROOT, "dist"),
    nodeBinaryPath: args["node-bin"],
    includeNode: !args.skipNode,
    origin: args.origin,
    caPath: args.ca,
  });
  console.log(`Built portable companion bundle: ${res.bundleDir}`);
  if (res.manifest.needsSystemNode) {
    console.log(
      "NOTE: this bundle has no Node runtime; the target machine needs Node 22 or later on PATH."
    );
  }
}
