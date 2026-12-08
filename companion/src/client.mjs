/**
 * Reverse-WSS companion client: outbound connection, heartbeat, reconnect backoff,
 * WriteGuard interception, child MCP multiplexing, and Panic Stop.
 */

import fs from "node:fs";
import path from "node:path";
import { WriteGuard } from "./guard.mjs";
import { McpChild } from "./mcp_child.mjs";
import { MinimalWebSocket, WsUpgradeError } from "./ws_client.mjs";

const PERMANENT_CLOSE_CODES = new Set([4001, 4002, 4003, 4004]);
// A child that stayed up this long clears its restart backoff.
const CHILD_UPTIME_RESET_MS = 30000;

export function resolveCompanionPlatform(nodePlatform = process.platform) {
  if (nodePlatform === "win32") return "windows";
  if (nodePlatform === "linux") return "linux";
  throw new Error(
    `OpenWebHarness companion only supports Windows and Linux (got ${nodePlatform})`
  );
}

export class CompanionClient {
  /**
   * @param {{
   *   url: string,
   *   token: string,
   *   allowedRoot: string,
   *   slots: Record<string, {command: string, args: string[], cwd?: string, env?: Record<string, string>}>,
   *   platform?: "windows" | "linux",
   *   deviceName?: string,
   *   guardMode?: "block" | "confirm",
   *   confirmCallback?: (info: object) => Promise<boolean> | boolean,
   *   caPemPath?: string,
   *   rejectUnauthorized?: boolean,
   *   heartbeatTimeoutMs?: number,
   *   reconnectMinMs?: number,
   *   reconnectMaxMs?: number,
   *   log?: (msg: string) => void,
   * }} options
   */
  constructor(options) {
    this.url = options.url;
    this.token = options.token;
    this.allowedRoot = path.resolve(options.allowedRoot);
    this.slotDefs = options.slots || {};
    this.platform = options.platform || resolveCompanionPlatform();
    if (this.platform !== "windows" && this.platform !== "linux") {
      throw new Error(`Unsupported companion platform: ${this.platform}`);
    }
    this.deviceName = options.deviceName || "";
    this.ca = options.caPemPath ? fs.readFileSync(options.caPemPath) : options.ca;
    this.rejectUnauthorized = options.rejectUnauthorized ?? true;
    this.heartbeatTimeoutMs = options.heartbeatTimeoutMs ?? 70000;
    this.reconnectMinMs = options.reconnectMinMs ?? 500;
    this.reconnectMaxMs = options.reconnectMaxMs ?? 15000;
    this.log = options.log || (() => {});

    this.guard = new WriteGuard({
      allowedRoot: this.allowedRoot,
      mode: options.guardMode || "block",
      confirmCallback: options.confirmCallback,
    });
    this.children = new Map();
    this.ws = null;
    this.stopped = false;
    this.panicked = false;
    this.welcome = null;
    this._reconnectTimer = null;
    this._heartbeatTimer = null;
    this._lastRxAt = 0;
    this._backoffMs = this.reconnectMinMs;
    this._childRestartTimers = new Map(); // slot -> pending restart timer
    this._childBackoffMs = new Map(); // slot -> delay before the next restart
  }

  async start() {
    this.stopped = false;
    for (const slot of Object.keys(this.slotDefs)) {
      await this._startChild(slot);
    }
    await this._connectOnce();
  }

  async _startChild(slot) {
    if (this.children.has(slot) || this.stopped || this.panicked) return;
    const def = this.slotDefs[slot];
    const child = new McpChild({
      slot,
      command: def.command,
      args: def.args || [],
      cwd: def.cwd || this.allowedRoot,
      env: def.env || process.env,
    });
    child.on("notification", (msg) => this._sendEvent(slot, msg));
    // ``McpChild`` reports a spawn failure through both events; neither may take the companion down.
    child.on("error", (err) => this.log(`MCP child ${slot} failed: ${err.message}`));
    child.on("exit", (code, signal) => this._onChildExit(slot, child, code, signal));
    await child.start();
    // Only a child that finished starting is supervised: one that fails here fails the boot instead.
    child.startedAt = Date.now();
    this.children.set(slot, child);
  }

  _onChildExit(slot, child, code, signal) {
    if (this.children.get(slot) !== child) return;
    this.children.delete(slot);
    if (this.stopped || this.panicked) return;
    // A child that ran for a while died of something new; one that keeps dying at once backs off further.
    if (Date.now() - child.startedAt >= CHILD_UPTIME_RESET_MS) this._childBackoffMs.delete(slot);
    this.log(`MCP child ${slot} exited (code=${code}, signal=${signal}); restarting`);
    this._scheduleChildRestart(slot);
  }

  _scheduleChildRestart(slot) {
    if (this._childRestartTimers.has(slot) || this.stopped || this.panicked) return;
    const delayMs = this._childBackoffMs.get(slot) ?? this.reconnectMinMs;
    this._childBackoffMs.set(slot, Math.min(this.reconnectMaxMs, delayMs * 2));
    const timer = setTimeout(() => {
      this._childRestartTimers.delete(slot);
      if (this.stopped || this.panicked) return;
      this._startChild(slot)
        .then(() => {
          this.log(`MCP child ${slot} restarted`);
          // The gateway learned this companion's slots from its hello; say them again, and that the
          // tool list of a freshly started server may differ from the one it listed before.
          this._announceSlots();
          this._sendEvent(slot, { jsonrpc: "2.0", method: "notifications/tools/list_changed" });
        })
        .catch((err) => {
          this.log(`MCP child ${slot} restart failed: ${err.message}`);
          this._scheduleChildRestart(slot);
        });
    }, delayMs);
    timer.unref?.();
    this._childRestartTimers.set(slot, timer);
  }

  _stopChildRestarts() {
    for (const timer of this._childRestartTimers.values()) clearTimeout(timer);
    this._childRestartTimers.clear();
    this._childBackoffMs.clear();
  }

  _announceSlots() {
    if (!this.ws || this.ws.readyState !== 1) return;
    this.ws.sendText(
      JSON.stringify({
        type: "hello",
        platform: this.platform,
        device_name: this.deviceName,
        slots: [...this.children.keys()].sort(),
      })
    );
  }

  _sendEvent(slot, message) {
    if (this.ws && this.ws.readyState === 1) {
      this.ws.sendText(JSON.stringify({ type: "event", slot, message }));
    }
  }

  _connectOnce() {
    if (this.stopped || this.panicked) {
      return Promise.resolve();
    }
    return new Promise((resolve, reject) => {
      let settled = false;
      const ws = new MinimalWebSocket(this.url, {
        headers: {
          Authorization: `Bearer ${this.token}`,
          "X-Companion-Platform": this.platform,
        },
        ca: this.ca,
        rejectUnauthorized: this.rejectUnauthorized,
      });
      this.ws = ws;

      ws.on("open", () => {
        this._lastRxAt = Date.now();
        this._backoffMs = this.reconnectMinMs;
        this._announceSlots();
        this._startHeartbeatWatch();
        if (!settled) {
          settled = true;
          resolve();
        }
      });

      ws.on("message", (raw) => {
        this._lastRxAt = Date.now();
        void this._onMessage(ws, String(raw));
      });

      ws.on("ping", () => {
        this._lastRxAt = Date.now();
      });
      ws.on("pong", () => {
        this._lastRxAt = Date.now();
      });

      ws.on("error", (err) => {
        if (err instanceof WsUpgradeError && (err.statusCode === 401 || err.statusCode === 403)) {
          this.stopped = true;
        }
        if (!settled) {
          settled = true;
          reject(err);
        } else {
          this.log(`websocket error: ${err.message}`);
        }
      });

      ws.on("close", (code, reason) => {
        this._stopHeartbeatWatch();
        if (this.ws === ws) this.ws = null;
        if (PERMANENT_CLOSE_CODES.has(code)) {
          this.stopped = true;
          this.log(`companion closed permanently (${code}): ${reason}`);
          return;
        }
        if (!this.stopped && !this.panicked) {
          this._scheduleReconnect();
        }
      });
    });
  }

  _scheduleReconnect() {
    if (this._reconnectTimer || this.stopped || this.panicked) return;
    const delay = this._backoffMs;
    this._backoffMs = Math.min(this.reconnectMaxMs, this._backoffMs * 2);
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      if (this.stopped || this.panicked) return;
      this._connectOnce().catch((err) => {
        this.log(`reconnect failed: ${err.message}`);
        if (!this.stopped && !this.panicked) {
          this._scheduleReconnect();
        }
      });
    }, delay);
    this._reconnectTimer.unref?.();
  }

  _startHeartbeatWatch() {
    this._stopHeartbeatWatch();
    const tickMs = Math.max(50, Math.min(10000, Math.floor(this.heartbeatTimeoutMs / 3)));
    this._heartbeatTimer = setInterval(() => {
      if (!this.ws || this.ws.readyState !== 1) return;
      if (Date.now() - this._lastRxAt > this.heartbeatTimeoutMs) {
        this.log("gateway heartbeat timed out; reconnecting");
        this.ws.close(1001, "heartbeat timeout");
      }
    }, tickMs);
    this._heartbeatTimer.unref?.();
  }

  _stopHeartbeatWatch() {
    if (this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  async _onMessage(ws, raw) {
    let payload;
    try {
      payload = JSON.parse(raw);
    } catch {
      return;
    }
    if (!payload || typeof payload !== "object") return;

    if (payload.type === "welcome") {
      this.welcome = payload;
      return;
    }
    if (payload.type === "ping") {
      if (ws.readyState === 1) {
        ws.sendText(JSON.stringify({ type: "pong", ts: payload.ts ?? Date.now() }));
      }
      return;
    }
    if (payload.type === "stop") {
      this.stopActiveChildren(String(payload.reason || "web_stop"));
      return;
    }
    if (payload.type !== "req") return;

    const reqId = payload.id;
    const slot = payload.slot;
    const message = payload.message || {};

    const verdict = await this.guard.inspect(slot, message);
    if (verdict !== null) {
      this._sendResponse(ws, reqId, {
        jsonrpc: "2.0",
        id: message.id,
        result: verdict,
      });
      return;
    }

    const child = this.children.get(slot);
    if (!child) {
      // A configured slot whose server died is being restarted; a name never configured is a stranger.
      const known = Object.hasOwn(this.slotDefs, slot);
      this._sendResponse(ws, reqId, {
        jsonrpc: "2.0",
        id: message.id,
        error: {
          code: known ? -32000 : -32601,
          message: known ? `slot ${slot} is restarting` : `unknown slot ${slot}`,
        },
      });
      return;
    }

    try {
      const reply = await child.request(message);
      this._sendResponse(ws, reqId, reply);
    } catch (err) {
      this._sendResponse(ws, reqId, {
        jsonrpc: "2.0",
        id: message.id,
        error: { code: -32000, message: err.message },
      });
    }
  }

  _sendResponse(ws, reqId, message) {
    if (ws.readyState !== 1) return;
    ws.sendText(JSON.stringify({ type: "res", id: reqId, message }));
  }

  /**
   * Immediately terminate all running child MCP processes on remote web Stop
   * without tearing down the companion WSS session; the child supervisor
   * restarts clean servers automatically unless stopped/panicked.
   */
  stopActiveChildren(reason = "web_stop") {
    this.log(`stop signal received (${reason}); terminating active MCP child processes`);
    for (const child of this.children.values()) {
      child.killImmediate();
    }
  }

  async panicStop(reason = "hotkey") {
    if (this.panicked) return;
    this.panicked = true;
    this.stopped = true;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    this._stopHeartbeatWatch();
    this._stopChildRestarts();
    if (this.ws && this.ws.readyState === 1) {
      try {
        this.ws.sendText(JSON.stringify({ type: "panic", reason }));
      } catch {
        // Best-effort notification.
      }
    }
    for (const child of this.children.values()) {
      child.killImmediate();
    }
    this.children.clear();
    if (this.ws) {
      this.ws.close(1000, "panic stop");
    }
  }

  async stop() {
    this.stopped = true;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    this._stopHeartbeatWatch();
    this._stopChildRestarts();
    if (this.ws) {
      this.ws.close(1000, "companion shutdown");
      this.ws = null;
    }
    for (const child of this.children.values()) {
      child.killImmediate();
    }
    this.children.clear();
  }
}
