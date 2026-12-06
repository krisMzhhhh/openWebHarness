---
type: pitfall
layer: 09-base-v2
affects: [03-presets, 09-base-v2, 10-companion]
severity: high
status: active
error_sig: [startupTimeoutMs, dsh-mcp-client, 启动变慢, favicon.svg 迟迟不就绪, static mcp row]
sources:
  - docs/reports/phase2_precheck_contracts.md
tags: [pitfall, troubleshooting, cordis-patch, mcp, dsh, startup]
code_paths:
  - gateway/app/presets/injector.py
  - docker/dsh/entrypoint.sh
  - scripts/verify_v2_contracts.py
updated: 2026-12-06
---

# PIT-022：静态 `dsh-mcp-client` 行不写 `startupTimeoutMs`，DSH 启动会一直等端点应答

> 凡是往补丁里写 `insert` 静态 MCP 行的层都要读：第 9 层（平台与伴侣 MCP 落位）、第 10 层（伴侣条目）。

## 现象与复现条件
- 补丁里有一条 `@deepseek-ai/dsh-mcp-client` 静态行、端点要 `6` 秒才应答、行里没写 `startupTimeoutMs` 时，容器启动到 `/favicon.svg` 就绪用了 `6.19` 秒（基线 `2.42` 秒）`[实测值]`（2026-12-06，`dsh-v0.2.2-rc.5`）。端点越慢启动越慢，启动被端点拖住。
- 同一行写上 `startupTimeoutMs: 4000`、端点 `22` 秒才应答时，启动只等 `6.04` 秒就就绪 `[实测值]`。

## 根因定位（2026-12-06，Windows / Docker `29.8.2`）
- DSH 启动时等每条静态 MCP 行完成连接；行里没有启动超时，就一直等到端点应答为止。网关的伴侣端点在员工没开伴侣时要先决定回什么，一旦这里有任何等待，都会原样加到每个容器的启动时间里。

## 修复与防复发
- 每条静态 MCP 行都写 `startupTimeoutMs`（规划 `4000` `[规划配置值]`），并保证网关内部端点在伴侣离线时立刻应答、不等待。DSH 自己带重连策略：实测端点恢复后两条行在 `19` 秒内自动重连，重连前没有工具、对话不受影响，重连后新旧会话都能拿到全部工具 `[实测值]`。
- 网关内部端点对「没配对的用户」直接拒绝（实测 Bob 的容器 `2.23` 秒就绪、零工具）`[实测值]`，不要挂起连接去等伴侣上线。
- `scripts/verify_v2_contracts.py` 的 P2-6 固定了这两种情形：无超时遇慢端点时启动不少于 `6` 秒，有超时时启动不超过 `6` 秒且端点恢复后行能重连。

## 关联笔记
- [[phase2_precheck_contracts]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[PIT-008-补丁整段替换config]]
- [[09-二期前置实测与数据弹性底座层]]
- [[10-本地伴侣反向WSS与标准MCP层]]
