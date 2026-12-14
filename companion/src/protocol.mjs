// The OS protocol handler is deliberately separate from the unrestricted manual CLI.
import { activate } from "./activation.mjs";
import { runCompanion } from "./cli.mjs";
import { resolveCompanionPlatform } from "./client.mjs";
import { setTimeout as delay } from "node:timers/promises";

try {
  if (process.argv.length !== 3) throw new Error("无效的伴侣启动参数");
  const activation = await activate(process.argv[2]);
  if (activation) {
    await runCompanion({}, activation.config, resolveCompanionPlatform(), activation);
  }
} catch (err) {
  console.error("本地伴侣启动失败：", err.message);
  if (process.stdin.isTTY) await delay(8000);
  process.exit(1);
}
