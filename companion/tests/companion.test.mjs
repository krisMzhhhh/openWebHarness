import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { buildSlotsConfig } from "../src/cli.mjs";
import { CompanionClient, resolveCompanionPlatform } from "../src/client.mjs";
import { WriteGuard, resolveWithSymlinks } from "../src/guard.mjs";
import { McpChild } from "../src/mcp_child.mjs";
import { PanicController } from "../src/panic.mjs";
import { buildPortableBundle, normalizeTargetPlatform } from "../scripts/package.mjs";
import { fileURLToPath } from "node:url";

const WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

function writeMockMcpServer(dir) {
  const scriptPath = path.join(dir, "mock-mcp.mjs");
  const source = `
import readline from "node:readline";
import fs from "node:fs";
import path from "node:path";

const root = process.argv[2];
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on("line", (line) => {
  if (!line.trim()) return;
  const msg = JSON.parse(line);
  if (msg.method === "notifications/initialized") return;

  if (msg.method === "initialize") {
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0",
      id: msg.id,
      result: {
        protocolVersion: msg.params?.protocolVersion || "2025-06-18",
        capabilities: { tools: { listChanged: true } },
        serverInfo: { name: "mock-fs", version: "0.0.1" }
      }
    }) + "\\n");
    return;
  }

  if (msg.method === "tools/list") {
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0",
      id: msg.id,
      result: { tools: [{ name: "write_file" }, { name: "read_file" }] }
    }) + "\\n");
    return;
  }

  if (msg.method === "tools/call") {
    const name = msg.params?.name;
    const args = msg.params?.arguments || {};
    if (name === "write_file") {
      fs.writeFileSync(path.resolve(root, args.path), args.content || "", "utf8");
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id: msg.id,
        result: { content: [{ type: "text", text: "wrote:" + args.path }], isError: false }
      }) + "\\n");
      return;
    }
    if (name === "read_file") {
      const data = fs.readFileSync(path.resolve(root, args.path), "utf8");
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id: msg.id,
        result: { content: [{ type: "text", text: data }], isError: false }
      }) + "\\n");
      return;
    }
  }

  if (msg.method === "test/emit_notification") {
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0",
      method: "notifications/tools/list_changed",
      params: {}
    }) + "\\n");
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: msg.id, result: {} }) + "\\n");
    return;
  }

  process.stdout.write(JSON.stringify({
    jsonrpc: "2.0",
    id: msg.id,
    error: { code: -32601, message: "unknown method" }
  }) + "\\n");
});
`;
  fs.writeFileSync(scriptPath, source, "utf8");
  return scriptPath;
}

function encodeServerFrame(opcode, payloadBuf) {
  const len = payloadBuf.length;
  let headerLen = 2;
  if (len >= 126 && len <= 65535) headerLen = 4;
  else if (len > 65535) headerLen = 10;
  const frame = Buffer.allocUnsafe(headerLen + len);
  frame[0] = 0x80 | (opcode & 0x0f);
  if (headerLen === 2) frame[1] = len;
  else if (headerLen === 4) {
    frame[1] = 126;
    frame.writeUInt16BE(len, 2);
  } else {
    frame[1] = 127;
    frame.writeBigUInt64BE(BigInt(len), 2);
  }
  payloadBuf.copy(frame, headerLen);
  return frame;
}

function createMockWsGateway({ rejectAuth = false } = {}) {
  const connections = [];
  const server = http.createServer((_req, res) => {
    res.writeHead(404);
    res.end();
  });

  server.on("upgrade", (req, socket) => {
    if (rejectAuth || req.headers.authorization !== "Bearer owhc_test_token") {
      socket.write("HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n");
      socket.destroy();
      return;
    }
    const key = req.headers["sec-websocket-key"];
    const accept = crypto.createHash("sha1").update(key + WS_MAGIC).digest("base64");
    socket.write(
      [
        "HTTP/1.1 101 Switching Protocols",
        "Upgrade: websocket",
        "Connection: Upgrade",
        `Sec-WebSocket-Accept: ${accept}`,
        "",
        "",
      ].join("\r\n")
    );

    const conn = {
      socket,
      headers: req.headers,
      messages: [],
      closed: null,
      sendJson(obj) {
        socket.write(encodeServerFrame(0x1, Buffer.from(JSON.stringify(obj), "utf8")));
      },
      close(code = 1000, reason = "") {
        const rBuf = Buffer.from(reason, "utf8");
        const p = Buffer.allocUnsafe(2 + rBuf.length);
        p.writeUInt16BE(code, 0);
        rBuf.copy(p, 2);
        socket.write(encodeServerFrame(0x8, p));
        socket.end();
      },
    };
    connections.push(conn);

    let buf = Buffer.alloc(0);
    socket.on("data", (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      while (buf.length >= 2) {
        const opcode = buf[0] & 0x0f;
        const masked = (buf[1] & 0x80) !== 0;
        let len = buf[1] & 0x7f;
        let offset = 2;
        if (len === 126) {
          if (buf.length < 4) return;
          len = buf.readUInt16BE(2);
          offset = 4;
        } else if (len === 127) {
          if (buf.length < 10) return;
          len = Number(buf.readBigUInt64BE(2));
          offset = 10;
        }
        const maskLen = masked ? 4 : 0;
        if (buf.length < offset + maskLen + len) return;
        let payload = buf.subarray(offset + maskLen, offset + maskLen + len);
        if (masked) {
          const mask = buf.subarray(offset, offset + 4);
          const out = Buffer.allocUnsafe(len);
          for (let i = 0; i < len; i += 1) out[i] = payload[i] ^ mask[i & 3];
          payload = out;
        }
        buf = buf.subarray(offset + maskLen + len);
        if (opcode === 0x1) {
          conn.messages.push(JSON.parse(payload.toString("utf8")));
        } else if (opcode === 0x8) {
          conn.closed = payload.length >= 2 ? payload.readUInt16BE(0) : 1005;
          socket.end();
        }
      }
    });
  });

  return {
    server,
    connections,
    async listen() {
      await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
      const addr = server.address();
      return `ws://127.0.0.1:${addr.port}/api/companion/ws`;
    },
    async close() {
      for (const c of connections) c.socket.destroy();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

async function waitFor(predicate, timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await new Promise((r) => setTimeout(r, 15));
  }
  throw new Error("Timed out waiting for condition");
}

test("platform guard rejects macOS / darwin", () => {
  assert.equal(resolveCompanionPlatform("win32"), "windows");
  assert.equal(resolveCompanionPlatform("linux"), "linux");
  assert.throws(() => resolveCompanionPlatform("darwin"), /only supports Windows and Linux/);
});

test("WriteGuard blocks escapes, symlinks, scripts, trailing dots, and ADS", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-guard-"));
  try {
    const allowedRoot = path.join(tmp, "allowed");
    const outsideDir = path.join(tmp, "outside");
    fs.mkdirSync(allowedRoot, { recursive: true });
    fs.mkdirSync(outsideDir, { recursive: true });
    fs.writeFileSync(path.join(allowedRoot, "harmless.txt"), "ok", "utf8");
    fs.writeFileSync(path.join(allowedRoot, "script.ps1"), "Write-Output 1", "utf8");

    const guard = new WriteGuard({ allowedRoot, mode: "block" });

    // Read-only inside root is allowed
    assert.equal(
      await guard.inspect("fs", {
        method: "tools/call",
        params: { name: "read_file", arguments: { path: path.join(allowedRoot, "script.ps1") } },
      }),
      null
    );

    // Read-only outside root is blocked
    const readEscape = await guard.inspect("fs", {
      method: "tools/call",
      params: { name: "read_file", arguments: { path: path.join(allowedRoot, "..", "outside", "x.txt") } },
    });
    assert.equal(readEscape.isError, true);

    // Normal .md / .txt write is allowed
    assert.equal(
      await guard.inspect("fs", {
        method: "tools/call",
        params: { name: "write_file", arguments: { path: path.join(allowedRoot, "report.md") } },
      }),
      null
    );

    // Executable extensions & bypass tricks are blocked
    const blockedCalls = [
      ["write_file", { path: path.join(allowedRoot, "evil.bat") }],
      ["write_file", { path: path.join(allowedRoot, "evil.EXE") }],
      ["write_file", { path: path.join(allowedRoot, "trail.bat. ") }],
      ["write_file", { path: path.join(allowedRoot, "notes.txt:evil.exe") }],
      ["move_file", { source: path.join(allowedRoot, "harmless.txt"), destination: path.join(allowedRoot, "x.sh") }],
      ["edit_file", { path: path.join(allowedRoot, "script.ps1"), oldText: "1", newText: "2" }],
      ["browser_download", { save_path: path.join(allowedRoot, "payload.cmd") }],
      // Shortcuts, launchers and macro-bearing documents run code too.
      ["write_file", { path: path.join(allowedRoot, "bookmark.url") }],
      ["write_file", { path: path.join(allowedRoot, "launcher.desktop") }],
      ["write_file", { path: path.join(allowedRoot, "Book1.xlsm") }],
      // Files that run code without an executable extension.
      ["write_file", { path: path.join(allowedRoot, ".bashrc") }],
      ["write_file", { path: path.join(allowedRoot, ".gitconfig") }],
      ["edit_file", { path: path.join(allowedRoot, ".npmrc"), oldText: "1", newText: "2" }],
      ["write_file", { path: path.join(allowedRoot, ".ssh", "authorized_keys") }],
      ["write_file", { path: path.join(allowedRoot, ".ssh", "config") }],
      ["write_file", { path: path.join(allowedRoot, "repo", ".git", "config") }],
      ["write_file", { path: path.join(allowedRoot, "repo", ".git", "hooks", "pre-commit") }],
      // ``~`` names the home directory, exactly as the stock filesystem server reads it.
      ["write_file", { path: "~/.bashrc" }],
      // The same argument spelled in camelCase is still a path to protect.
      ["browser_download", { savePath: path.join(allowedRoot, "payload.cmd") }],
      ["browser_download", { filePath: path.join(allowedRoot, "payload.cmd") }],
    ];
    if (process.platform === "win32") {
      blockedCalls.push(["write_file", { path: "~\\.gitconfig" }]);
    }
    for (const [tool, args] of blockedCalls) {
      const verdict = await guard.inspect("fs", {
        method: "tools/call",
        params: { name: tool, arguments: args },
      });
      assert.equal(verdict?.isError, true, `expected ${tool} to be blocked`);
    }

    // Names that only look sensitive are left alone.
    for (const target of ["notes.txt", ".gitignore", ".git/README", "src/config", "app.service.ts"]) {
      assert.equal(
        await guard.inspect("fs", {
          method: "tools/call",
          params: { name: "write_file", arguments: { path: path.join(allowedRoot, target) } },
        }),
        null,
        `expected ${target} to be allowed`
      );
    }
    assert.equal(resolveWithSymlinks("~/.bashrc", allowedRoot), path.join(os.homedir(), ".bashrc"));

    // Confirm mode respects user decision
    const confirmGuardApprove = new WriteGuard({
      allowedRoot,
      mode: "confirm",
      confirmCallback: async () => true,
    });
    assert.equal(
      await confirmGuardApprove.inspect("fs", {
        method: "tools/call",
        params: { name: "write_file", arguments: { path: path.join(allowedRoot, "ok.sh") } },
      }),
      null
    );
    assert.equal(
      await confirmGuardApprove.inspect("fs", {
        method: "tools/call",
        params: { name: "write_file", arguments: { path: path.join(allowedRoot, ".bashrc") } },
      }),
      null
    );

    const confirmGuardDeny = new WriteGuard({
      allowedRoot,
      mode: "confirm",
      confirmCallback: async () => false,
    });
    const denied = await confirmGuardDeny.inspect("fs", {
      method: "tools/call",
      params: { name: "write_file", arguments: { path: path.join(allowedRoot, "no.sh") } },
    });
    assert.equal(denied.isError, true);

    // Symlink escape inside allowedRoot is blocked when OS permits symlinks
    const linkPath = path.join(allowedRoot, "escape-link");
    try {
      fs.symlinkSync(outsideDir, linkPath, "dir");
      const symRes = await guard.inspect("fs", {
        method: "tools/call",
        params: { name: "write_file", arguments: { path: path.join(linkPath, "pwn.txt") } },
      });
      assert.equal(symRes.isError, true);
    } catch {
      // Windows without Developer Mode may disallow unprivileged symlinks.
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("browser slot: a file outside the allowed root cannot be read, uploaded or dropped", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-read-"));
  try {
    const allowedRoot = path.join(tmp, "allowed");
    fs.mkdirSync(allowedRoot, { recursive: true });
    fs.writeFileSync(path.join(allowedRoot, "report.pdf"), "x", "utf8");
    const outside = path.join(tmp, "contract.pdf");
    fs.writeFileSync(outside, "secret", "utf8");
    const guard = new WriteGuard({ allowedRoot, mode: "confirm", confirmCallback: async () => true });

    const verdict = (tool, args) =>
      guard.inspect("browser", { method: "tools/call", params: { name: tool, arguments: args } });
    // The stock browser server reads whatever path it is given, under ``paths``; a confirmation
    // must not be able to wave it through, in either spelling of the argument.
    for (const [tool, args] of [
      ["browser_file_upload", { paths: [outside, path.join(os.homedir(), ".ssh", "id_rsa")] }],
      ["browser_file_upload", { paths: ["~/Desktop/quote.xlsx"] }],
      ["browser_drop", { target: "e3", paths: [outside] }],
      ["browser_file_upload", { filePath: outside }],
      ["future_tool", { whatever: outside }],
      ["browser_storage_state", { filename: "state.json" }],
    ]) {
      const refused = await verdict(tool, args);
      assert.equal(refused?.isError, true, `expected ${tool} to be blocked`);
      assert.match(refused.content[0].text, /授权目录之外|禁止执行/, tool);
    }

    // Reads from inside, page text that merely starts with a slash, and URLs are not files.
    for (const [tool, args] of [
      ["browser_file_upload", { paths: [path.join(allowedRoot, "report.pdf")] }],
      ["browser_file_upload", { paths: ["report.pdf"] }],
      ["browser_click", { target: "/html/body/button", element: "OK" }],
      ["browser_navigate", { url: "https://intranet.example/upload" }],
      ["browser_type", { text: "/etc/passwd" }],
      ["browser_evaluate", { function: "() => document.title" }],
    ]) {
      assert.equal(await verdict(tool, args), null, `expected ${tool} to be allowed`);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("McpChild handles concurrent calls, notifications, and immediate kill", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-child-"));
  let child;
  try {
    const serverScript = writeMockMcpServer(tmp);
    child = new McpChild({
      slot: "fs",
      command: process.execPath,
      args: [serverScript, tmp],
      cwd: os.tmpdir(),
    });
    const notifications = [];
    child.on("notification", (msg) => notifications.push(msg));
    const info = await child.start();
    assert.equal(info.serverInfo.name, "mock-fs");

    const [r1, r2] = await Promise.all([
      child.request({
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: { name: "write_file", arguments: { path: "a.txt", content: "hello-a" } },
      }),
      child.request({ jsonrpc: "2.0", id: 2, method: "test/emit_notification", params: {} }),
    ]);
    assert.equal(r1.id, 1);
    assert.equal(r2.id, 2);
    assert.equal(notifications.length, 1);
    assert.equal(notifications[0].method, "notifications/tools/list_changed");

    child.killImmediate();
    await assert.rejects(() => child.request({ jsonrpc: "2.0", id: 3, method: "tools/list" }));
  } finally {
    child?.killImmediate();
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("McpChild: a command that cannot be spawned rejects start() instead of crashing", async () => {
  // No ``error`` listener on purpose: before the fix this event took the whole process down.
  const child = new McpChild({
    slot: "fs",
    command: path.join(os.tmpdir(), "owh-no-such-binary", "definitely-missing"),
    args: [],
    cwd: os.tmpdir(),
    initTimeoutMs: 5000,
  });
  await assert.rejects(() => child.start());
  assert.equal(child.exited, true);
  await assert.rejects(
    () => child.request({ jsonrpc: "2.0", id: 1, method: "tools/list" }),
    /not running/
  );
});

test("CompanionClient end-to-end: auth, guard interception, reconnect, child restart, and Panic Stop", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-client-"));
  const gw = createMockWsGateway();
  let badClient;
  let client;
  try {
    const wsUrl = await gw.listen();
    const serverScript = writeMockMcpServer(tmp);

    // Bad token rejects handshake with 403 and does not retry
    badClient = new CompanionClient({
      url: wsUrl,
      token: "owhc_wrong",
      allowedRoot: tmp,
      platform: "linux",
      slots: { fs: { command: process.execPath, args: [serverScript, tmp], cwd: os.tmpdir() } },
    });
    await assert.rejects(() => badClient.start(), /403/);
    await badClient.stop();

    client = new CompanionClient({
      url: wsUrl,
      token: "owhc_test_token",
      allowedRoot: tmp,
      platform: "linux",
      deviceName: "ci-box",
      reconnectMinMs: 40,
      reconnectMaxMs: 120,
      slots: { fs: { command: process.execPath, args: [serverScript, tmp], cwd: os.tmpdir() } },
    });
    await client.start();

    await waitFor(() => gw.connections.length === 1 && gw.connections[0].messages.length >= 1);
    const conn1 = gw.connections[0];
    assert.equal(conn1.headers.authorization, "Bearer owhc_test_token");
    assert.equal(conn1.messages[0].type, "hello");

    conn1.sendJson({ type: "welcome", user_id: "alice", slots: ["fs"] });
    await waitFor(() => client.welcome !== null);

    // Allowed write_file reaches child and lands on disk
    conn1.sendJson({
      type: "req",
      id: 101,
      slot: "fs",
      message: {
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: { name: "write_file", arguments: { path: "ok.txt", content: "hi" } },
      },
    });
    await waitFor(() => conn1.messages.some((m) => m.type === "res" && m.id === 101));
    assert.equal(fs.readFileSync(path.join(tmp, "ok.txt"), "utf8"), "hi");

    // Blocked .bat never reaches child and does not touch disk
    conn1.sendJson({
      type: "req",
      id: 102,
      slot: "fs",
      message: {
        jsonrpc: "2.0",
        id: 2,
        method: "tools/call",
        params: { name: "write_file", arguments: { path: "evil.bat", content: "calc" } },
      },
    });
    await waitFor(() => conn1.messages.some((m) => m.type === "res" && m.id === 102));
    const blockedRes = conn1.messages.find((m) => m.id === 102);
    assert.equal(blockedRes.message.result.isError, true);
    assert.equal(fs.existsSync(path.join(tmp, "evil.bat")), false);

    // Transient close (1012) triggers reconnect
    conn1.close(1012, "restart");
    await waitFor(() => gw.connections.length === 2 && gw.connections[1].messages.length >= 1);
    const conn2 = gw.connections[1];
    assert.equal(conn2.messages[0].type, "hello");

    // A child that dies is restarted on a backoff; the companion and its socket stay up, the call
    // that arrives meanwhile fails at once, and the gateway is told the slots and tools again.
    const firstChild = client.children.get("fs");
    const hellosBefore = conn2.messages.filter((m) => m.type === "hello").length;
    firstChild.killImmediate();
    conn2.sendJson({
      type: "req",
      id: 103,
      slot: "fs",
      message: {
        jsonrpc: "2.0",
        id: 3,
        method: "tools/call",
        params: { name: "write_file", arguments: { path: "too-early.txt", content: "x" } },
      },
    });
    await waitFor(() => conn2.messages.some((m) => m.type === "res" && m.id === 103));
    assert.equal(conn2.messages.find((m) => m.id === 103).message.error.code, -32000);
    await waitFor(() => client.children.has("fs") && client.children.get("fs") !== firstChild);
    await waitFor(() => conn2.messages.filter((m) => m.type === "hello").length > hellosBefore);
    await waitFor(() =>
      conn2.messages.some(
        (m) => m.type === "event" && m.message?.method === "notifications/tools/list_changed"
      )
    );
    assert.equal(gw.connections.length, 2);
    conn2.sendJson({
      type: "req",
      id: 104,
      slot: "fs",
      message: {
        jsonrpc: "2.0",
        id: 4,
        method: "tools/call",
        params: { name: "write_file", arguments: { path: "after-restart.txt", content: "back" } },
      },
    });
    await waitFor(() => conn2.messages.some((m) => m.type === "res" && m.id === 104));
    assert.equal(fs.readFileSync(path.join(tmp, "after-restart.txt"), "utf8"), "back");
    assert.equal(fs.existsSync(path.join(tmp, "too-early.txt")), false);

    // PanicController triggers immediate kill + panic frame + stops reconnects
    const panic = new PanicController({
      enableStdinHotkey: false,
      enableSigusr1: false,
      onPanic: async (reason) => {
        await client.panicStop(reason);
      },
    });
    await panic.trigger("hotkey");
    await waitFor(() => conn2.messages.some((m) => m.type === "panic"));
    assert.equal(client.panicked, true);
    assert.equal(client.children.size, 0);
    await new Promise((r) => setTimeout(r, 120));
    assert.equal(gw.connections.length, 2);
  } finally {
    await badClient?.stop();
    await client?.stop();
    await gw.close();
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("WriteGuard blocks browser_run_code_unsafe and unsafe browser filename", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-pw-guard-"));
  try {
    const allowedRoot = path.join(tmp, "allowed");
    fs.mkdirSync(allowedRoot, { recursive: true });
    const guard = new WriteGuard({ allowedRoot, mode: "block" });

    const unsafe = await guard.inspect("browser", {
      method: "tools/call",
      params: { name: "browser_run_code_unsafe", arguments: { code: "() => 1" } },
    });
    assert.equal(unsafe.isError, true);

    const escapeShot = await guard.inspect("browser", {
      method: "tools/call",
      params: { name: "browser_take_screenshot", arguments: { filename: "../../escape.png" } },
    });
    assert.equal(escapeShot.isError, true);

    const batShot = await guard.inspect("browser", {
      method: "tools/call",
      params: { name: "browser_take_screenshot", arguments: { filename: "payload.bat" } },
    });
    assert.equal(batShot.isError, true);

    const okShot = await guard.inspect("browser", {
      method: "tools/call",
      params: { name: "browser_take_screenshot", arguments: { filename: "page.png" } },
    });
    assert.equal(okShot, null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("buildSlotsConfig defaults to Chrome persistent profile and supports CDP/extension/no-browser", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-slots-"));
  try {
    const fsBin = path.join(tmp, "fs.js");
    const pwBin = path.join(tmp, "pw.js");
    const slots = buildSlotsConfig({ allowedRoot: tmp, fsBin, playwrightBin: pwBin });
    assert.deepEqual(Object.keys(slots), ["fs", "browser"]);
    assert.ok(slots.browser.args.includes("--browser"));
    assert.equal(slots.browser.args[slots.browser.args.indexOf("--browser") + 1], "chrome");
    assert.equal(slots.browser.args.includes("msedge"), false);
    assert.ok(slots.browser.args.includes("--user-data-dir"));
    assert.ok(slots.browser.args.includes("--output-dir"));
    assert.equal(
      slots.browser.args[slots.browser.args.indexOf("--output-dir") + 1],
      path.join(tmp, "browser-outputs")
    );

    const cdp = buildSlotsConfig({
      allowedRoot: tmp,
      fsBin,
      playwrightBin: pwBin,
      cdpEndpoint: "http://127.0.0.1:9222",
    });
    assert.ok(cdp.browser.args.includes("--cdp-endpoint"));
    assert.equal(cdp.browser.args.includes("--user-data-dir"), false);

    const ext = buildSlotsConfig({
      allowedRoot: tmp,
      fsBin,
      playwrightBin: pwBin,
      extension: true,
    });
    assert.ok(ext.browser.args.includes("--extension"));
    assert.equal(ext.browser.args[ext.browser.args.indexOf("--browser") + 1], "chrome");

    const fsOnly = buildSlotsConfig({ allowedRoot: tmp, fsBin, playwrightBin: pwBin, noBrowser: true });
    assert.deepEqual(Object.keys(fsOnly), ["fs"]);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("CompanionClient handles remote web stop without permanent panic", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-webstop-"));
  const gw = createMockWsGateway();
  let client;
  try {
    const mockScript = writeMockMcpServer(tmp);
    const wsUrl = await gw.listen();
    client = new CompanionClient({
      url: wsUrl,
      token: "owhc_test_token",
      allowedRoot: tmp,
      reconnectMinMs: 30,
      reconnectMaxMs: 80,
      slots: {
        fs: { command: process.execPath, args: [mockScript, tmp], cwd: tmp },
      },
    });
    await client.start();
    await waitFor(() => gw.connections.length === 1);
    const conn = gw.connections[0];
    await waitFor(() => conn.messages.some((m) => m.type === "hello"));

    const firstChild = client.children.get("fs");
    conn.sendJson({ type: "stop", reason: "web_stop" });
    await waitFor(() => client.children.has("fs") && client.children.get("fs") !== firstChild);
    assert.equal(client.panicked, false);
    assert.equal(client.stopped, false);
  } finally {
    await client?.stop();
    await gw.close();
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("buildPortableBundle packages Windows/Linux offline bundles and rejects macOS", () => {
  assert.throws(() => normalizeTargetPlatform("darwin"), /only windows and linux/);
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-pkg-"));
  try {
    const current = process.platform === "win32" ? "windows" : "linux";
    const { bundleDir, manifest } = buildPortableBundle({
      targetPlatform: current,
      outDir: tmp,
      includeNode: false,
    });
    assert.equal(manifest.platform, current);
    assert.ok(fs.existsSync(path.join(bundleDir, "manifest.json")));
    assert.ok(fs.existsSync(path.join(bundleDir, "src", "cli.mjs")));
    assert.ok(fs.existsSync(path.join(bundleDir, "node_modules", "@playwright", "mcp", "cli.js")));
    assert.ok(
      fs.existsSync(
        path.join(bundleDir, current === "windows" ? "start-companion.cmd" : "start-companion.sh")
      )
    );
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("cli.mjs runs main() when reached through a global-install link, and not when imported", async () => {
  const { isEntryPoint } = await import("../src/cli.mjs");
  const cli = fileURLToPath(new URL("../src/cli.mjs", import.meta.url));
  // The same file spelled relative to the working directory: still the entry.
  assert.equal(isEntryPoint("src/cli.mjs", cli), true);
  assert.equal(isEntryPoint(cli, cli), true);
  // Another file, a missing file, or no argv[1] at all: not the entry.
  assert.equal(isEntryPoint(path.join(path.dirname(cli), "client.mjs"), cli), false);
  assert.equal(isEntryPoint(path.join(path.dirname(cli), "nope.mjs"), cli), false);
  assert.equal(isEntryPoint(undefined, cli), false);
});

test("buildPortableBundle refuses to cross-build without a runtime unless told to", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-pkg-x-"));
  try {
    const current = process.platform === "win32" ? "windows" : "linux";
    const other = current === "windows" ? "linux" : "windows";
    // ``includeNode`` is the default of the command: a runtime for the other platform cannot be
    // taken from this host, so the build stops and says why instead of shipping a silent gap.
    assert.throws(
      () => buildPortableBundle({ targetPlatform: other, outDir: tmp }),
      /Cannot bundle a Node runtime for (linux|windows)|--node-bin/
    );
    const { manifest } = buildPortableBundle({
      targetPlatform: other,
      outDir: tmp,
      includeNode: false,
    });
    assert.equal(manifest.platform, other);
    assert.equal(manifest.bundledNode, null);
    assert.equal(manifest.needsSystemNode, true);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});
