---
type: pitfall
layer: 10-companion
affects: [10-companion]
severity: medium
status: active
error_sig: ['MCP child fs is not running', 'Unhandled', "error", 'emit', spawn, ENOENT]
sources:
  - companion/tests/companion.test.mjs
tags: [pitfall, troubleshooting, companion, node, child-process]
code_paths:
  - companion/src/mcp_child.mjs
  - companion/src/client.mjs
  - companion/tests/companion.test.mjs
updated: 2026-12-07
---

# PIT-034：MCP 子进程起不来或崩掉时，要么整个伴侣跟着挂，要么再也调不通

> 改 `companion/src/mcp_child.mjs`、`companion/src/client.mjs` 的子进程管理之前必读。凡是 Node 里 `emit("error")` 而没人监听的地方都适用。

## 现象与复现条件
- **现象一**：本地 MCP 服务的命令起不来（`npm install` 没做、路径不对、`ENOENT`）时，伴侣不是报一句错退出，而是被一个未处理的 `error` 事件直接带走 `[实测值]`（2026-12-07，单测：不挂 `error` 监听直接 `start()` 一个不存在的命令）。
- **现象二**：MCP 服务跑着跑着崩了，伴侣毫无反应：槽位仍然对外声明可用，之后的每次调用都返回 `MCP child fs is not running`，直到员工重启伴侣（代码走读，2026-12-07）。

## 根因定位
- 现象一：`McpChild` 在 spawn 失败时 `emit("error")`，而 `CompanionClient` 只监听了 `notification`。Node 的 `EventEmitter` 对没人监听的 `error` 事件的处理是抛出，等于未捕获异常，进程退出。
- 现象二：`CompanionClient` 没有监听 `exit`，也没有重启逻辑；`children` 表里留着已经死掉的那个实例。

## 修复与防复发
- 已修（2026-12-07）：
  - `mcp_child.mjs`：类内部挂一个空的 `error` 监听，错误照常通知外面的监听者，没人听时不再抛；记下 `exited`，`request()` 立即拒绝而不是等超时。
  - `client.mjs`：监听 `exit`，按 `0.5` 秒起步、上限 `15` 秒的退避重启；稳定运行超过 `30` 秒后退避归零；重启成功后重新向网关声明槽位，并补发 `notifications/tools/list_changed`。重启期间的调用立刻返回 `slot <名> is restarting`。
  - 只有「启动成功过」的子进程才会被重启；开机时第一个就起不来，仍然让启动失败并报错退出，不让一个空壳伴侣连上网关。
- 防复发：`companion/tests/companion.test.mjs` 里有「spawn 失败只拒绝、不崩溃」和「子进程被杀后自动重启、调用恢复」两条用例 `[实测值]`。

## 关联笔记
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[PIT-033-写护栏只看扩展名时波浪号与无扩展名启动文件能绕过]]
- [[PIT-019-uvicorn关闭挂死]]
