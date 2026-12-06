---
type: layer
layer: 10-companion
status: pending-verification
sources:
  - docs/raw/openWebHarness-v2.md#2.2
  - docs/raw/openWebHarness-v2-dev-order.md#第-10-层
tags: [layer, phase2, companion, mcp, playwright, filesystem, nginx, windows, linux]
code_paths:
  - deploy/nginx/dsh-portal.conf
  - gateway/app/presets/schemas.py
  - gateway/app/runtime/docker_backend.py
  - docker/dsh/entrypoint.sh
updated: 2026-12-06
---

# 第 10 层：本地伴侣反向 WSS 与标准开源 MCP 桥接（仅 Windows / Linux）

> 作为二期头号核心亮点前置交付，拆为 **10a（桥接内核 + 本地文件生成）** 与 **10b（本机 Playwright 浏览器 + 便携打包）** 两小步闭环，预估工期 `5~6` 天 `[预估区间]`。

## 1. 边界与前置铁律
- **操作系统边界**：服务端与本地伴侣客户端**仅支持 Windows 与 Linux**，不含任何 macOS 代码或构建目标。
- **零插件入侵、零重复造轮子**：不向容器安装任何额外 DSH 插件，客户端不自行编写文件读写或浏览器控制底层逻辑，100% 原装托管官方开源 `@modelcontextprotocol/server-filesystem` 与 `@playwright/mcp`（依据见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- **Nginx WebSocket 升级补齐**：现有 `deploy/nginx/dsh-portal.conf` 仅 `location /u/` 配置了 `Upgrade` 与 `3600s` 超时（`location /` 为 `Connection ""` 与 `150s` `[实测值]`），必须新增 `location /api/companion/ws`（及第 13b 层 `location /t/`）开启 WS 升级头与 `3600s` 长超时 `[规划配置值]`。

## 2. 子阶段 10a：反向 WSS 桥接内核与本地文件生成（约 `2.5~3` 天 `[预估区间]`）
- **规划新增路径**：`gateway/app/companion/`（配对鉴权、WSS 会话表、`streamable-http` 适配器）与顶层 `companion/`（极薄客户端转发壳）。
- **网关侧核心逻辑**：
  1. 员工登录后签发/刷新配对令牌（持久化哈希至 `companion_devices`），客户端主动外呼连接 `WSS /api/companion/ws`（单活绑定、心跳保活、断连清槽）；
  2. 暴露内部端点 `/internal/mcp/companion/{user_id}/{slot}`，**强制同时校验每容器内存随机令牌与请求源 IP == `DockerBackend` 当前记录的该用户容器 IP**；伴侣未在线时返回可读引导说明，不中断对话；
  3. `DockerBackend` 向容器注入每用户独立伴侣 URL 与随机令牌环境变量，由 `entrypoint.sh` 启动时动态写入 `/tmp/merged.cordis.patch.yml` `[待实测]`。
- **客户端与写文件护栏**：托管 `server-filesystem` 锁死员工授权目录；对 `.bat`/`.cmd`/`.exe`/`.ps1`/`.sh` 等可执行或脚本扩展名写入强制默认拦截或弹窗人工确认，并支持全局快捷键一键急停（Panic Stop）。

## 3. 子阶段 10b：本机 Playwright 浏览器自动化与离线便携包（约 `2.5~3` 天 `[预估区间]`）
- **浏览器托管**：在伴侣壳增挂 `@playwright/mcp`（Windows 默认 `--browser msedge` 或 `chrome` 复用本机已有浏览器，免打包数百 MB 内核）。需在角色 `SKILL.md` 与门户说明中注明：默认拉起独立干净 Profile，不自动继承日常浏览器内网 SSO 登录态 `[待实测]`。
- **免装环境分发**：构建内置固定版本便携 Node 运行时与离线 `node_modules` 的 Windows / Linux 便携分发包（企业内网大规模分发时需配套自签 CA 信任与 Windows 代码签名评估）。
- **过关标准**：云端 DSH 成功在员工授权目录生成文件并驱动本机浏览器执行网页操作；跨容器伪造请求返 `403`；按下急停键即时终止本地子进程任务。

## 关联笔记
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[安全边界与个人卷红线]]
- [[09-二期前置实测与数据弹性底座层]]
- [[11-内置LLM计量与配额治理层]]
- [[99-二期演进扩展槽]]
