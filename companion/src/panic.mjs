/**
 * Panic Stop controller: immediately kills local MCP child processes and notifies
 * the gateway over WSS via hotkey (Ctrl+P / SIGUSR1 / programmatic trigger).
 */

export class PanicController {
  /**
   * @param {{
   *   onPanic: (reason: string) => Promise<void> | void,
   *   stdin?: NodeJS.ReadStream,
   *   enableStdinHotkey?: boolean,
   *   enableSigusr1?: boolean,
   * }} options
   */
  constructor(options) {
    this.onPanic = options.onPanic;
    this.stdin = options.stdin ?? process.stdin;
    this.enableStdinHotkey = Boolean(options.enableStdinHotkey);
    this.enableSigusr1 = options.enableSigusr1 ?? process.platform === "linux";
    this.triggered = false;
    this._cleanupFns = [];
  }

  attach() {
    if (this.enableStdinHotkey && this.stdin) {
      const wasRaw = Boolean(this.stdin.isRaw);
      if (this.stdin.isTTY && typeof this.stdin.setRawMode === "function") {
        this.stdin.setRawMode(true);
      }
      this.stdin.resume?.();
      const onData = (buf) => {
        const text = buf.toString("utf8");
        // Ctrl+P (\x10) or typing "panic"
        if (text.includes("\x10") || text.trim().toLowerCase() === "panic") {
          void this.trigger("hotkey");
        } else if (text.includes("\x03")) {
          // Preserve Ctrl+C exit ergonomics when stdin is in raw mode.
          process.emit("SIGINT");
        }
      };
      this.stdin.on("data", onData);
      this._cleanupFns.push(() => {
        this.stdin.off("data", onData);
        if (this.stdin.isTTY && typeof this.stdin.setRawMode === "function") {
          try {
            this.stdin.setRawMode(wasRaw);
          } catch {
            // Ignore TTY restore error.
          }
        }
      });
    }

    if (this.enableSigusr1 && process.platform === "linux") {
      const onUsr1 = () => {
        void this.trigger("SIGUSR1");
      };
      process.on("SIGUSR1", onUsr1);
      this._cleanupFns.push(() => process.off("SIGUSR1", onUsr1));
    }
  }

  async trigger(reason = "manual") {
    if (this.triggered) return;
    this.triggered = true;
    await this.onPanic(reason);
  }

  detach() {
    while (this._cleanupFns.length > 0) {
      const fn = this._cleanupFns.pop();
      try {
        fn();
      } catch {
        // Ignore cleanup failure.
      }
    }
  }
}
