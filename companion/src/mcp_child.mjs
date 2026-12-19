/**
 * Stock stdio MCP child process supervisor (JSON-RPC 2.0 over newline-delimited stdio).
 */

import { spawn, spawnSync } from "node:child_process";
import { EventEmitter } from "node:events";
import { answer } from "./tool_policy.mjs";

export class McpChild extends EventEmitter {
  /**
   * @param {{
   *   slot: string,
   *   command: string,
   *   args: string[],
   *   cwd: string,
   *   env?: Record<string, string>,
   *   initTimeoutMs?: number,
   *   policy?: {hidden?: Record<string, string>, descriptions?: Record<string, string>, tools?: object[], call?: Function, stop?: Function},
   * }} options
   */
  constructor(options) {
    super();
    this.slot = options.slot;
    this.command = options.command;
    this.args = options.args || [];
    this.cwd = options.cwd;
    this.env = options.env || process.env;
    this.initTimeoutMs = options.initTimeoutMs ?? 30000;
    // Tools the server must not offer and tools answered here instead (see tool_policy.mjs).
    this.policy = options.policy || null;
    this.child = null;
    this.serverInfo = null;
    this._stdoutBuf = "";
    this._stderrTail = [];
    this._pending = new Map();
    this._nextChildId = 100000;
    this._stopped = false;
    this.exited = false;
    // ``error`` on an EventEmitter with no listener throws and takes the whole
    // companion down; a supervisor that only watches ``exit`` must be safe.
    this.on("error", () => {});
  }

  get stderrTail() {
    return this._stderrTail.join("\n");
  }

  async start() {
    this._stopped = false;
    this.exited = false;
    this.child = spawn(this.command, this.args, {
      cwd: this.cwd,
      env: this.env,
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });

    this.child.stdout.setEncoding("utf8");
    this.child.stdout.on("data", (chunk) => this._onStdout(chunk));
    this.child.stderr.setEncoding("utf8");
    this.child.stderr.on("data", (chunk) => this._onStderr(chunk));
    this.child.stdin.on("error", (err) => this._failAllPending(err));

    this.child.on("exit", (code, signal) => {
      this.exited = true;
      const err = new Error(`MCP child ${this.slot} exited (code=${code}, signal=${signal})`);
      this._failAllPending(err);
      this.emit("exit", code, signal);
    });

    this.child.on("error", (err) => {
      this.exited = true;
      this._failAllPending(err);
      this.emit("error", err);
    });

    try {
      const initReply = await this.request(
        {
          jsonrpc: "2.0",
          method: "initialize",
          params: {
            protocolVersion: "2025-06-18",
            capabilities: {},
            clientInfo: { name: "openharness-companion", version: "0.1.0" },
          },
        },
        this.initTimeoutMs
      );
      if (initReply?.error || !initReply?.result || typeof initReply.result !== "object") {
        throw new Error(`MCP child ${this.slot} rejected initialization`);
      }
      this.serverInfo = initReply.result;
      this._writeJson({ jsonrpc: "2.0", method: "notifications/initialized" });
      return this.serverInfo;
    } catch (err) {
      this.killImmediate();
      throw err;
    }
  }

  async request(message, timeoutMs = 60000) {
    if (!this.child || this.exited || this.child.exitCode !== null || this._stopped) {
      throw new Error(`MCP child ${this.slot} is not running`);
    }
    // What the policy forwards goes straight to the server, not through the policy again.
    return this.policy
      ? answer(this.policy, message, plain => this._request(plain, timeoutMs))
      : this._request(message, timeoutMs);
  }

  async _request(message, timeoutMs) {
    const callerId = message.id;
    const childId = ++this._nextChildId;
    const payload = { ...message, id: childId };

    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this._pending.delete(childId);
        reject(new Error(`MCP child ${this.slot} timed out on ${message.method || "request"}`));
      }, timeoutMs);
      timer.unref?.();

      this._pending.set(childId, {
        resolve: (reply) => {
          clearTimeout(timer);
          if (callerId !== undefined) {
            resolve({ ...reply, id: callerId });
          } else {
            resolve(reply);
          }
        },
        reject: (err) => {
          clearTimeout(timer);
          reject(err);
        },
      });

      try {
        this._writeJson(payload);
      } catch (err) {
        this._pending.delete(childId);
        clearTimeout(timer);
        reject(err);
      }
    });
  }

  killImmediate() {
    if (this._stopped) return;
    this._stopped = true;
    const proc = this.child;
    this._failAllPending(new Error(`MCP child ${this.slot} terminated`));
    if (!proc || proc.exitCode !== null || proc.signalCode !== null) return;
    if (process.platform === "win32" && proc.pid) {
      try {
        spawnSync("taskkill", ["/PID", String(proc.pid), "/T", "/F"], {
          stdio: "ignore",
          windowsHide: true,
        });
      } catch {
        // Fallback to direct kill below.
      }
    }
    try {
      proc.kill("SIGKILL");
    } catch {
      try {
        proc.kill();
      } catch {
        // Already exited.
      }
    }
  }

  _writeJson(obj) {
    if (!this.child?.stdin || !this.child.stdin.writable) {
      throw new Error(`MCP child ${this.slot} stdin is closed`);
    }
    this.child.stdin.write(`${JSON.stringify(obj)}\n`, "utf8");
  }

  _onStdout(chunk) {
    this._stdoutBuf += chunk;
    let idx = this._stdoutBuf.indexOf("\n");
    while (idx !== -1) {
      const line = this._stdoutBuf.slice(0, idx).trim();
      this._stdoutBuf = this._stdoutBuf.slice(idx + 1);
      if (line) {
        this._handleLine(line);
      }
      idx = this._stdoutBuf.indexOf("\n");
    }
  }

  _handleLine(line) {
    let msg;
    try {
      msg = JSON.parse(line);
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") return;
    if ("method" in msg && (msg.id === undefined || msg.id === null)) {
      this.emit("notification", msg);
      return;
    }
    const entry = this._pending.get(msg.id);
    if (entry) {
      this._pending.delete(msg.id);
      entry.resolve(msg);
    }
  }

  _onStderr(chunk) {
    const lines = chunk.split(/\r?\n/).filter(Boolean);
    if (lines.length === 0) return;
    this._stderrTail = [...this._stderrTail, ...lines].slice(-30);
  }

  _failAllPending(err) {
    // An operation the policy runs itself (not through the server) must not outlive this server.
    this.policy?.stop?.();
    for (const [id, entry] of this._pending.entries()) {
      this._pending.delete(id);
      entry.reject(err);
    }
  }
}
