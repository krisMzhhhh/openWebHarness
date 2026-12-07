/**
 * Minimal RFC 6455 WebSocket client over node:http / node:https (zero external deps).
 * Supports custom Bearer / platform headers, TLS CA overrides, ping/pong, and
 * bounded frames (16 MiB).
 */

import crypto from "node:crypto";
import { EventEmitter } from "node:events";
import http from "node:http";
import https from "node:https";

const WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
export const MAX_WS_FRAME_BYTES = 16 * 1024 * 1024;

export class WsUpgradeError extends Error {
  constructor(message, statusCode, body = "") {
    super(message);
    this.name = "WsUpgradeError";
    this.statusCode = statusCode;
    this.body = body;
  }
}

export class MinimalWebSocket extends EventEmitter {
  constructor(url, options = {}) {
    super();
    this.url = new URL(url);
    this.options = options;
    this.socket = null;
    this.readyState = 0; // 0=CONNECTING, 1=OPEN, 2=CLOSING, 3=CLOSED
    this._buffer = Buffer.alloc(0);
    this._fragOpcode = null;
    this._fragChunks = [];
    this._fragBytes = 0;
    this._closeSent = false;
    this._closeEmitted = false;
    this._connect();
  }

  _connect() {
    const isTls = this.url.protocol === "wss:";
    if (!isTls && this.url.protocol !== "ws:") {
      queueMicrotask(() => {
        this.emit("error", new Error(`Unsupported WebSocket scheme: ${this.url.protocol}`));
      });
      return;
    }

    const key = crypto.randomBytes(16).toString("base64");
    const expectedAccept = crypto
      .createHash("sha1")
      .update(key + WS_MAGIC)
      .digest("base64");

    const defaultPort = isTls ? 443 : 80;
    const reqOptions = {
      hostname: this.url.hostname,
      port: this.url.port ? Number(this.url.port) : defaultPort,
      path: `${this.url.pathname}${this.url.search}`,
      method: "GET",
      headers: {
        Host: this.url.host,
        Connection: "Upgrade",
        Upgrade: "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": key,
        ...(this.options.headers || {}),
      },
    };
    if (isTls) {
      if (this.options.ca) reqOptions.ca = this.options.ca;
      if (typeof this.options.rejectUnauthorized === "boolean") {
        reqOptions.rejectUnauthorized = this.options.rejectUnauthorized;
      }
    }

    const transport = isTls ? https : http;
    const req = transport.request(reqOptions);
    this._req = req;

    const timeoutMs = this.options.handshakeTimeoutMs ?? 15000;
    const timer = setTimeout(() => {
      req.destroy(new Error("WebSocket handshake timed out"));
    }, timeoutMs);
    timer.unref?.();

    req.on("upgrade", (res, socket, head) => {
      clearTimeout(timer);
      const accept = res.headers["sec-websocket-accept"];
      if (res.statusCode !== 101 || accept !== expectedAccept) {
        socket.destroy();
        this._fail(new WsUpgradeError("Invalid WebSocket upgrade response", res.statusCode || 0));
        return;
      }
      this.socket = socket;
      this.readyState = 1;
      socket.setNoDelay?.(true);

      socket.on("data", (chunk) => this._onData(chunk));
      socket.on("error", (err) => {
        if (this.readyState !== 3) {
          this.emit("error", err);
        }
      });
      socket.on("close", () => {
        this._finishClose(1006, "");
      });

      if (head && head.length > 0) {
        this._onData(head);
      }
      this.emit("open");
    });

    req.on("response", (res) => {
      clearTimeout(timer);
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => {
        const body = Buffer.concat(chunks).toString("utf8");
        this._fail(
          new WsUpgradeError(
            `WebSocket handshake rejected with HTTP ${res.statusCode}`,
            res.statusCode || 0,
            body
          )
        );
      });
    });

    req.on("error", (err) => {
      clearTimeout(timer);
      this._fail(err);
    });

    req.end();
  }

  _fail(err) {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this.emit("error", err);
    this._finishClose(1006, err.message || "");
  }

  sendText(text) {
    if (this.readyState !== 1 || !this.socket) {
      throw new Error("WebSocket is not open");
    }
    const payload = Buffer.from(text, "utf8");
    this._writeFrame(0x1, payload);
  }

  ping(data = Buffer.alloc(0)) {
    if (this.readyState !== 1 || !this.socket) return;
    const payload = Buffer.isBuffer(data) ? data : Buffer.from(String(data));
    this._writeFrame(0x9, payload.subarray(0, 125));
  }

  close(code = 1000, reason = "") {
    if (this.readyState >= 2) return;
    if (this.readyState === 0) {
      this._req?.destroy();
      this._finishClose(code, reason);
      return;
    }
    this.readyState = 2;
    const reasonBuf = Buffer.from(reason, "utf8").subarray(0, 123);
    const payload = Buffer.allocUnsafe(2 + reasonBuf.length);
    payload.writeUInt16BE(code, 0);
    reasonBuf.copy(payload, 2);
    this._closeSent = true;
    try {
      this._writeFrame(0x8, payload);
    } catch {
      // Ignore write error while closing.
    }
    const forceTimer = setTimeout(() => {
      this.socket?.destroy();
    }, 1000);
    forceTimer.unref?.();
    this.socket?.end();
  }

  _writeFrame(opcode, payload) {
    if (!this.socket || this.socket.destroyed) return;
    const len = payload.length;
    if (len > MAX_WS_FRAME_BYTES) {
      throw new Error("WebSocket frame exceeds 16 MiB limit");
    }
    let headerLen = 2;
    if (len >= 126 && len <= 65535) headerLen = 4;
    else if (len > 65535) headerLen = 10;

    const mask = crypto.randomBytes(4);
    const frame = Buffer.allocUnsafe(headerLen + 4 + len);
    frame[0] = 0x80 | (opcode & 0x0f);
    if (headerLen === 2) {
      frame[1] = 0x80 | len;
    } else if (headerLen === 4) {
      frame[1] = 0x80 | 126;
      frame.writeUInt16BE(len, 2);
    } else {
      frame[1] = 0x80 | 127;
      frame.writeBigUInt64BE(BigInt(len), 2);
    }
    mask.copy(frame, headerLen);
    const offset = headerLen + 4;
    for (let i = 0; i < len; i += 1) {
      frame[offset + i] = payload[i] ^ mask[i & 3];
    }
    this.socket.write(frame);
  }

  _onData(chunk) {
    this._buffer = this._buffer.length === 0 ? chunk : Buffer.concat([this._buffer, chunk]);
    while (this._buffer.length >= 2) {
      const b0 = this._buffer[0];
      const b1 = this._buffer[1];
      const fin = (b0 & 0x80) !== 0;
      const opcode = b0 & 0x0f;
      const masked = (b1 & 0x80) !== 0;
      let len = b1 & 0x7f;
      let offset = 2;

      if (len === 126) {
        if (this._buffer.length < offset + 2) return;
        len = this._buffer.readUInt16BE(offset);
        offset += 2;
      } else if (len === 127) {
        if (this._buffer.length < offset + 8) return;
        const bigLen = this._buffer.readBigUInt64BE(offset);
        if (bigLen > BigInt(MAX_WS_FRAME_BYTES)) {
          this.close(1009, "frame too large");
          return;
        }
        len = Number(bigLen);
        offset += 8;
      }

      if (len > MAX_WS_FRAME_BYTES) {
        this.close(1009, "frame too large");
        return;
      }

      const maskLen = masked ? 4 : 0;
      if (this._buffer.length < offset + maskLen + len) return;

      let payload = this._buffer.subarray(offset + maskLen, offset + maskLen + len);
      if (masked) {
        const mask = this._buffer.subarray(offset, offset + 4);
        const unmasked = Buffer.allocUnsafe(len);
        for (let i = 0; i < len; i += 1) {
          unmasked[i] = payload[i] ^ mask[i & 3];
        }
        payload = unmasked;
      }
      this._buffer = this._buffer.subarray(offset + maskLen + len);
      this._handleFrame(fin, opcode, payload);
    }
  }

  _handleFrame(fin, opcode, payload) {
    if (opcode === 0x8) {
      let code = 1005;
      let reason = "";
      if (payload.length >= 2) {
        code = payload.readUInt16BE(0);
        reason = payload.subarray(2).toString("utf8");
      }
      if (!this._closeSent && this.readyState === 1) {
        this._closeSent = true;
        try {
          this._writeFrame(0x8, payload.subarray(0, 125));
        } catch {
          // Ignore send errors on close echo.
        }
      }
      this.socket?.destroy();
      this._finishClose(code, reason);
      return;
    }

    if (opcode === 0x9) {
      if (this.readyState === 1) {
        try {
          this._writeFrame(0xA, payload.subarray(0, 125));
        } catch {
          // Ignore send errors.
        }
      }
      this.emit("ping", payload);
      return;
    }

    if (opcode === 0xA) {
      this.emit("pong", payload);
      return;
    }

    if (opcode === 0x1 || opcode === 0x2) {
      if (fin) {
        if (opcode === 0x1) this.emit("message", payload.toString("utf8"));
        else this.emit("message", payload);
        return;
      }
      this._fragOpcode = opcode;
      this._fragChunks = [payload];
      this._fragBytes = payload.length;
      return;
    }

    if (opcode === 0x0 && this._fragOpcode !== null) {
      this._fragBytes += payload.length;
      if (this._fragBytes > MAX_WS_FRAME_BYTES) {
        this.close(1009, "message too large");
        return;
      }
      this._fragChunks.push(payload);
      if (fin) {
        const full = Buffer.concat(this._fragChunks);
        const origOpcode = this._fragOpcode;
        this._fragOpcode = null;
        this._fragChunks = [];
        this._fragBytes = 0;
        if (origOpcode === 0x1) this.emit("message", full.toString("utf8"));
        else this.emit("message", full);
      }
    }
  }

  _finishClose(code, reason) {
    if (this._closeEmitted) return;
    this._closeEmitted = true;
    this.readyState = 3;
    this.emit("close", code, reason);
  }
}
