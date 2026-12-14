// User-level installation of a deployment-specific offline bundle.
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { powershell, trustedOrigin } from "./src/activation.mjs";

const source = path.dirname(fileURLToPath(import.meta.url));
const win = process.platform === "win32";
const remove = process.argv[2] === "uninstall";
const local = win ? process.env.LOCALAPPDATA : (process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local/share"));
const target = path.join(local, "OpenWebHarness", "CompanionApp");
const marker = path.join(target, ".openharness-install");
const manifest = JSON.parse(fs.readFileSync(path.join(source, "manifest.json")));
const origin = trustedOrigin(JSON.parse(fs.readFileSync(path.join(source, "deployment.json"))).origin);
const node = manifest.bundledNode ? path.join(target, manifest.bundledNode) : process.execPath;
const handler = path.join(target, "src", "protocol.mjs");
const command = '"' + node + '" "' + handler + '"';

function windows() {
  execFileSync(powershell(), ["-NoProfile", "-NonInteractive", "-Command", [
    "$ErrorActionPreference='Stop'",
    "$root='HKCU:\\Software\\Classes\\openharness'",
    "$key=$root+'\\shell\\open\\command'",
    "$shortcut=Join-Path ([Environment]::GetFolderPath('Programs')) 'OpenWebHarness Companion.url'",
    "$cmd=$env:OWH_HANDLER",
    "if ((Test-Path $root) -and (!(Test-Path $key) -or (Get-Item $key).GetValue('') -ne $cmd)) {throw 'Protocol already registered by another program'}",
    remove ? [
      "if (Test-Path $key) { Remove-Item -LiteralPath $root -Recurse -Force }",
      "if (Test-Path $shortcut) { Remove-Item -LiteralPath $shortcut }",
    ].join("; ") : [
      "New-Item -Path $key -Force | Out-Null",
      "Set-Item -LiteralPath $root -Value 'URL:OpenWebHarness Companion'",
      "New-ItemProperty -LiteralPath $root -Name 'URL Protocol' -Value '' -PropertyType String -Force | Out-Null",
      "Set-Item -LiteralPath $key -Value $cmd",
      "Set-Content -LiteralPath $shortcut -Value @('[InternetShortcut]', ('URL='+$env:OWH_PORTAL+'/companion')) -Encoding ASCII",
    ].join("; "),
  ].join("; ")], { env: { ...process.env, OWH_HANDLER: command + ' "%1"', OWH_PORTAL: origin }, stdio: "inherit" });
}

function linux() {
  const filename = "openharness-companion.desktop";
  const applications = path.join(local, "applications");
  const entry = path.join(applications, filename);
  const mime = "x-scheme-handler/openharness";
  if (fs.existsSync(entry) && !fs.readFileSync(entry, "utf8").split("\n").includes("Exec=" + command + " %u")) {
    throw new Error("Desktop entry belongs to another program");
  }
  if (remove) {
    fs.rmSync(entry, { force: true });
    const config = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config");
    for (const dir of [config, applications]) {
      const file = path.join(dir, "mimeapps.list");
      if (!fs.existsSync(file)) continue;
      const before = fs.readFileSync(file, "utf8");
      const after = before.split("\n").filter(line =>
        line !== mime + "=" + filename && line !== mime + "=" + filename + ";"
      ).join("\n");
      if (after !== before) fs.writeFileSync(file, after);
    }
    return;
  }
  const current = execFileSync("xdg-mime", ["query", "default", mime], { encoding: "utf8" }).trim();
  if (current && current !== filename) throw new Error("Protocol already registered by another program");
  if (/[\r\n$%\x60\\]/.test(command) || command.split('"').length !== 5) throw new Error("Unsupported installation path");
  fs.mkdirSync(applications, { recursive: true });
  fs.writeFileSync(entry, [
    "[Desktop Entry]", "Type=Application", "Name=OpenWebHarness Companion",
    "Exec=" + command + " %u", "Terminal=true", "NoDisplay=true", "MimeType=" + mime + ";", "",
  ].join("\n"));
  execFileSync("xdg-mime", ["default", filename, mime]);
}

if ((win ? "windows" : process.platform) !== manifest.platform) throw new Error("Wrong platform");
if (source === target) throw new Error("Run from the extracted bundle");
if (fs.existsSync(target) && (!fs.existsSync(marker) || fs.lstatSync(target).isSymbolicLink() ||
    fs.readFileSync(marker, "utf8") !== origin)) {
  throw new Error("Installation directory belongs to another deployment. Uninstall it first.");
}
if (!remove) {
  fs.mkdirSync(target, { recursive: true, mode: 0o700 });
  fs.writeFileSync(marker, origin);
  for (const file of ["src", "node_modules", "runtime", "deployment.json", "portal.pem", "package.json"]) {
    const from = path.join(source, file);
    if (fs.existsSync(from)) fs.cpSync(from, path.join(target, file), { recursive: true });
  }
  if (!win && manifest.bundledNode) fs.chmodSync(node, 0o755);
}
if (fs.existsSync(marker)) {
  if (win) windows();
  else linux();
  if (remove) fs.rmSync(target, { recursive: true, force: true });
}
console.log(remove ? "Uninstalled. Revoke pairing in the portal; local settings retained." : "Installed. Open " + origin + "/companion");
