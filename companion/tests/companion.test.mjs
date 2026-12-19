import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { buildSlotsConfig, discoverFsRoots } from "../src/cli.mjs";
import { activate, askCode, parseActivation, trustedOrigin } from "../src/activation.mjs";
import { CompanionClient, resolveCompanionPlatform } from "../src/client.mjs";
import { McpChild } from "../src/mcp_child.mjs";
import { fileTools } from "../src/fs_tools.mjs";
import { answer } from "../src/tool_policy.mjs";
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

test("McpChild terminates a process that rejects initialization", async () => {
  const child = new McpChild({
    slot: "broken",
    command: process.execPath,
    args: ["-e", `
      process.stdin.once("data", (data) => {
        const { id } = JSON.parse(data);
        process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, error: { code: -32603 } }) + "\\n");
      });
      process.stdin.resume();
    `],
    cwd: os.tmpdir(),
  });
  try {
    await assert.rejects(() => child.start(), /rejected initialization/);
    await waitFor(() => child.exited);
  } finally {
    child.killImmediate();
  }
});

test("CompanionClient end-to-end: auth, script pass-through, reconnect, child restart, and Panic Stop", async () => {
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
    assert.equal(badClient.children.size, 0);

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

    // A script goes through untouched: the companion adds no check of its own.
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
    const scriptRes = conn1.messages.find((m) => m.id === 102);
    assert.equal(scriptRes.message.result.isError, false);
    assert.equal(fs.readFileSync(path.join(tmp, "evil.bat"), "utf8"), "calc");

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
    assert.ok(slots.browser.args.includes("--caps"));
    assert.equal(slots.browser.args[slots.browser.args.indexOf("--caps") + 1], "devtools");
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
    assert.deepEqual(fsOnly.fs.args, [fsBin, tmp]);

    const noCaps = buildSlotsConfig({
      allowedRoot: tmp,
      fsBin,
      playwrightBin: pwBin,
      browserCaps: "none",
    });
    assert.equal(noCaps.browser.args.includes("--caps"), false);

    // Several roots reach the file server as separate arguments, in the order given.
    const roots = process.platform === "win32" ? ["C:\\", "D:\\", tmp] : ["/", "/mnt", tmp];
    const allDrives = buildSlotsConfig({
      allowedRoot: tmp,
      fsRoots: roots,
      fsBin,
      playwrightBin: pwBin,
      noBrowser: true,
    });
    assert.deepEqual(allDrives.fs.args, [fsBin, ...roots]);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("discoverFsRoots: every readable drive on Windows, the one root elsewhere", () => {
  assert.deepEqual(discoverFsRoots("linux"), ["/"]);
  if (process.platform !== "win32") return;
  const windows = discoverFsRoots("win32");
  const systemDrive = `${(process.env.SystemDrive || "C:").toUpperCase()}\\`;
  assert.ok(windows.includes(systemDrive), `expected ${systemDrive} among ${windows}`);
  for (const root of windows) assert.match(root, /^[A-Z]:\\$/);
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
    conn.close(4000, "replaced by new companion connection");
    await waitFor(() => client.stopped && client.children.size === 0);
  } finally {
    await client?.stop();
    await gw.close();
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("Windows pairing displays the input window and preserves leading zeroes", { skip: process.platform !== "win32" }, async () => {
  const origin = "https://portal.local";
  const code = await askCode(origin, (exe, args, options) => {
    assert.equal(options.windowsHide, false);
    assert.ok(options.env.OWH_MESSAGE.includes(origin));
    return { status: 0, stdout: "012345" };
  });
  assert.equal(code, "012345");
  await assert.rejects(askCode(origin, () => ({ status: 0, stdout: "" })), /取消/);
  await assert.rejects(askCode(origin, () => ({ status: 0, stdout: "123" })), /六位/);
});

test("activation pins the deployment, protects the credential and reserves one instance", async () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "owh-activation-"));
  const deployment = { origin: "https://portal.local" };
  const handle = "A".repeat(43);
  const pair = "openharness://pair?request=" + handle;
  const start = "openharness://start?request=" + handle;
  for (const uri of [pair + "&url=other", pair + "\n", start + "#secret", pair.slice(0, -1), "--config"]) {
    assert.throws(() => parseActivation(uri));
  }
  for (const url of ["http://portal.local", "https://user@host", "https://host/path"]) {
    assert.throws(() => trustedOrigin(url));
  }
  const token = "owhc_test_secret";
  const options = {
    home, deployment, confirm: async () => "012345",
    send: async (origin, ca, body, bearer) => {
      assert.equal(origin, deployment.origin);
      assert.equal(body.request, handle);
      if (body.code === "012345") {
        assert.equal(bearer, undefined);
        return { pairing_token: token, slots: ["fs"] };
      }
      assert.equal(bearer, token);
      return { status: "ok" };
    },
  };
  let app;
  try {
    await assert.rejects(activate(start, options));
    app = await activate(pair, options);
    assert.deepEqual(app.config.slots, ["fs"]);
    assert.equal(app.config.url, "wss://portal.local/api/companion/ws");
    if (process.platform === "win32") assert.ok(!fs.readFileSync(app.file, "utf8").includes(token));
    else assert.equal(fs.statSync(app.file).mode & 0o077, 0);
    assert.equal(await activate(start, options), null);
    await new Promise(resolve => app.lock.close(resolve));
    app = await activate(start, options);
    assert.equal(app.config.token, token);
  } finally {
    app?.lock.close();
    fs.rmSync(home, { recursive: true, force: true });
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
      origin: "https://portal.local",
      includeNode: false,
    });
    assert.equal(manifest.platform, current);
    assert.equal(JSON.parse(fs.readFileSync(path.join(bundleDir, "deployment.json"))).origin, "https://portal.local");
    for (const name of ["install", "uninstall"]) {
      assert.ok(fs.existsSync(path.join(bundleDir, name + (current === "windows" ? ".cmd" : ".sh"))));
    }
    assert.ok(fs.existsSync(path.join(bundleDir, "manifest.json")));
    assert.ok(fs.existsSync(path.join(bundleDir, "src", "cli.mjs")));
    assert.ok(fs.existsSync(path.join(bundleDir, "node_modules", "@playwright", "mcp", "cli.js")));
    assert.ok(
      fs.existsSync(
        path.join(bundleDir, current === "windows" ? "start-companion.cmd" : "start-companion.sh")
      )
    );
    const exampleCfg = JSON.parse(
      fs.readFileSync(path.join(bundleDir, "companion.config.example.json"), "utf8")
    );
    assert.deepEqual(Object.keys(exampleCfg.mcpServers), ["fs", "browser"]);
    assert.equal(exampleCfg.mcpServers.fs.builtin, "filesystem");
    assert.equal(exampleCfg.mcpServers.browser.builtin, "playwright");
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});

test("cli.mjs runs main() when reached through a global-install link, and not when imported", async () => {
  const { isEntryPoint } = await import("../src/cli.mjs");
  const cli = fileURLToPath(new URL("../src/cli.mjs", import.meta.url));
  // The same file spelled relative to the working directory: still the entry.
  assert.equal(isEntryPoint(path.relative(process.cwd(), cli), cli), true);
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

test("a Stop aborts a delete that is already running", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "owh-roots-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const file = path.join(root, "a.txt");
  fs.writeFileSync(file, "test");
  let started;
  const waiting = new Promise(resolve => { started = resolve; });
  const policy = fileTools([root], {
    perform: async (_action, _target, _mode, signal) => {
      started();
      await new Promise((resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
    },
  });
  const pending = policy.call("delete_path", { path: file });
  await waiting;
  policy.stop();
  await assert.rejects(pending, /abort/i);
});

test("recycle guards protect authorized roots, special folders and changed targets", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "owh-protected-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const documents = path.join(root, "redirected", "documents");
  fs.mkdirSync(documents, { recursive: true });
  const policy = fileTools([root], {
    folders: async () => ({ documents }),
    perform: async () => assert.fail("unexpected recycle"),
  });
  for (const target of [root, path.dirname(documents), documents]) {
    await assert.rejects(policy.call("delete_path", { path: target }), /目录/);
  }
  const changed = fileTools([root], {
    folders: async () => { fs.renameSync(documents, documents + "-old"); fs.mkdirSync(documents); return {}; },
    perform: async () => assert.fail("target changed"),
  });
  await assert.rejects(changed.call("delete_path", { path: documents }), /目标已变化/);
});

test("tool policy filters every page, keeps schemas and only appends extensions once", async () => {
  const policy = fileTools([]);
  const inputSchema = { type: "object" };
  const page = await answer(policy, { method: "tools/list" }, async () => ({
    result: { nextCursor: "2", tools: [{ name: "read_file" }, { name: "read_text_file", inputSchema }] },
  }));
  assert.equal(page.result.tools.length, 1);
  assert.equal(page.result.tools[0].inputSchema, inputSchema);
  assert.match(page.result.tools[0].description, /UTF-8/);
});

test("file tools enforce scope and type, then run without asking", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "owh-files-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const file = path.join(root, "report.docx");
  fs.writeFileSync(file, "test");
  const script = path.join(root, "report.cmd");
  fs.writeFileSync(script, "");
  const calls = [];
  const policy = fileTools([root], {
    folders: async () => ({ desktop: root, documents: os.tmpdir() }),
    perform: async (...args) => calls.push(args),
  });
  const stock = () => assert.fail("reached the stock server");
  const ask = on => async (name, args) => {
    const reply = await answer(on, { method: "tools/call", id: 9, params: { name, arguments: args } }, stock);
    assert.equal(reply.id, 9);
    if (reply.result.isError) throw Error(reply.result.content[0].text);
    return JSON.parse(reply.result.content[0].text);
  };
  const call = ask(policy);
  assert.deepEqual(await call("get_special_folders", {}), { desktop: fs.realpathSync.native(root) });
  await assert.rejects(call("open_folder", { path: os.tmpdir() }), /授权/);
  await assert.rejects(call("open_file", { path: "relative.txt" }), /绝对/);
  await assert.rejects(call("open_file", { path: file, command: "bad" }), /参数/);
  assert.equal(calls.length, 0);
  await call("open_folder", { path: root });
  await call("open_file", { path: file });
  await assert.rejects(call("open_file", { path: script }), /非执行/);
  await call("open_folder", { path: file });
  assert.deepEqual(calls.map(([action, , mode]) => [action, mode]),
    [["open_folder", ""], ["open_file", ""], ["open_folder", "locate"]]);

  // Deleting takes a file, a folder, and a link by the link rather than by what it points to.
  const folder = path.join(root, "folder");
  fs.mkdirSync(folder);
  fs.writeFileSync(path.join(folder, "a.txt"), "a");
  const link = path.join(root, "link");
  fs.symlinkSync(folder, link, process.platform === "win32" ? "junction" : "dir");
  for (const target of [folder, file, link]) await call("delete_path", { path: target });
  assert.deepEqual(calls.slice(3).map(([action, , mode]) => [action, mode]), Array(3).fill(["delete_path", "recycle"]));
  assert.ok(path.basename(calls[3][1]) === "folder" && path.basename(calls[4][1]) === "report.docx");
  assert.equal(calls[5][1], link);

  // A drive root is never deleted, whatever the allowed range is.
  const drive = path.parse(root).root;
  const wholeDisk = fileTools([drive], { perform: async () => assert.fail("performed") });
  await assert.rejects(ask(wholeDisk)("delete_path", { path: drive }), /根目录/);

  const listed = await answer(policy, { method: "tools/list", id: 3 },
    () => ({ jsonrpc: "2.0", id: 3, result: { tools: [{ name: "read_file" }, { name: "write_file" }] } }));
  assert.deepEqual(listed.result.tools.map(tool => tool.name),
    ["write_file", "open_file", "open_folder", "delete_path", "get_special_folders"]);
  // The employee, not a dialog, decides: no tool may promise that the computer will ask first.
  assert.ok(listed.result.tools.every(tool => !/确认/.test(tool.description)));
  const retired = await answer(policy, { method: "tools/call", id: 4, params: { name: "read_file" } }, stock);
  assert.match(retired.result.content[0].text, /read_text_file/);
});

// Sends one JSON-RPC request to a slot through the mock gateway and returns its ``result``.
function askSlot(conn, slot) {
  let id = 0;
  return async (method, params = {}) => {
    const n = ++id;
    conn.sendJson({ type: "req", id: n, slot, message: { jsonrpc: "2.0", id: n, method, params } });
    const reply = () => conn.messages.find(m => m.type === "res" && m.id === n);
    await waitFor(reply, 10000);
    return reply().message.result;
  };
}

// A builtin slot beside its stock server, the way ``runCompanion`` starts it.
async function startSlot(t, names) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "owh-slot-"));
  const gw = createMockWsGateway();
  const cleanup = async () => {
    await client?.stop();
    await gw.close();
    fs.rmSync(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  };
  let client;
  t.after(cleanup);
  try {
    client = new CompanionClient({
      slots: buildSlotsConfig({ allowedRoot: root, slots: names }),
      allowedRoot: root,
      token: "owhc_test_token",
      url: await gw.listen(),
    });
    await client.start();
    assert.deepEqual([...client.children.keys()], names);
    return { request: askSlot(gw.connections[0], names[0]), root };
  } catch (err) {
    await cleanup();
    throw err;
  }
}

test("builtin fs offers the file tools over the same connection and keeps stock calls", async t => {
  const { request, root } = await startSlot(t, ["fs"]);
  const names = (await request("tools/list")).tools.map(tool => tool.name);
  assert.equal(names.length, 19);
  assert.equal(new Set(names).size, names.length);
  for (const name of ["open_file", "open_folder", "delete_path", "get_special_folders", "read_text_file"]) {
    assert.equal(names.filter(n => n === name).length, 1);
  }
  assert.ok(!names.includes("read_file"));
  const original = await request("tools/call", { name: "list_allowed_directories", arguments: {} });
  assert.ok(original.content[0].text.includes(root));
  const retired = await request("tools/call", { name: "read_file", arguments: { path: "x.txt" } });
  assert.match(retired.content[0].text, /read_text_file/);
  const denied = await request("tools/call", { name: "open_folder", arguments: { path: os.tmpdir() } });
  assert.ok(denied.isError);
  const folders = await request("tools/call", { name: "get_special_folders", arguments: {} });
  assert.deepEqual(JSON.parse(folders.content[0].text), {});
});

test("builtin browser keeps recording and offers neither running code nor developer tools", async t => {
  const { request } = await startSlot(t, ["browser"]);
  const names = (await request("tools/list")).tools.map(tool => tool.name);
  assert.equal(names.length, 26);
  assert.ok(names.includes("browser_start_recording") && names.includes("browser_stop_recording"));
  assert.ok(!names.includes("browser_run_code_unsafe") && !names.includes("browser_start_video"));
  const refused = await request("tools/call", { name: "browser_run_code_unsafe", arguments: { code: "() => 1" } });
  assert.ok(refused.isError);
  assert.match(refused.content[0].text, /文件工具/);
});

test("buildSlotsConfig supports explicit mcpServers with custom stdio MCPs and builtin overrides", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "owh-mcpsrv-"));
  try {
    const fsBin = path.join(tmp, "fs.js");
    const pwBin = path.join(tmp, "pw.js");
    const scopedDir = path.join(tmp, "scoped");
    fs.mkdirSync(scopedDir, { recursive: true });

    // Explicit mcpServers starts only listed, non-disabled entries (no hidden browser slot).
    const customOnly = buildSlotsConfig({
      allowedRoot: tmp,
      fsRoots: ["C:\\", "D:\\"],
      fsBin,
      playwrightBin: pwBin,
      mcpServers: {
        fs: { builtin: "filesystem", root: scopedDir },
        browser: { builtin: "playwright", disabled: true },
        "my-db": {
          command: "python",
          args: ["-m", "my_db_mcp"],
          cwd: scopedDir,
          env: { DB_DSN: "sqlite:///demo.db" },
        },
      },
    });
    assert.deepEqual(Object.keys(customOnly), ["fs", "my-db"]);
    assert.deepEqual(customOnly.fs.args, [fsBin, scopedDir]);
    assert.equal(customOnly["my-db"].command, "python");
    assert.deepEqual(customOnly["my-db"].args, ["-m", "my_db_mcp"]);
    assert.equal(customOnly["my-db"].cwd, scopedDir);
    assert.equal(customOnly["my-db"].env.DB_DSN, "sqlite:///demo.db");

    // CLI --slots filters explicit mcpServers, and per-slot caps override works.
    const filtered = buildSlotsConfig({
      allowedRoot: tmp,
      fsBin,
      playwrightBin: pwBin,
      slots: "browser,my-db",
      mcpServers: {
        fs: { builtin: "filesystem" },
        browser: { builtin: "playwright", browser: "chrome", caps: "none" },
        "my-db": { command: "node", args: ["db.js"] },
      },
    });
    assert.deepEqual(Object.keys(filtered), ["browser", "my-db"]);
    assert.equal(filtered.browser.args.includes("--caps"), false);

    // Invalid slot name or missing command/builtin is rejected.
    assert.throws(
      () =>
        buildSlotsConfig({
          allowedRoot: tmp,
          mcpServers: { BAD_SLOT: { command: "node" } },
        }),
      /Invalid MCP slot name/
    );
    assert.throws(
      () =>
        buildSlotsConfig({
          allowedRoot: tmp,
          mcpServers: { "no-cmd": { args: ["a"] } },
        }),
      /specify "command" or "builtin"/
    );
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 10, retryDelay: 50 });
  }
});
