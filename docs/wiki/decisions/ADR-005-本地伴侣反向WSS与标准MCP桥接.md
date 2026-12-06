---
type: decision
layer: 10-companion
status: pending-verification
sources:
  - docs/raw/openWebHarness-v2.md#2.2
  - docs/raw/openWebHarness-v3-roadmap.md#一
tags: [adr, phase2, companion, mcp, playwright, filesystem, websocket, windows, linux]
code_paths:
  - gateway/app/presets/schemas.py
  - gateway/app/runtime/docker_backend.py
  - deploy/nginx/dsh-portal.conf
  - docker/dsh/entrypoint.sh
updated: 2026-12-06
---

# ADR-005：本地伴侣采用反向 WSS 桥接纯标准开源 MCP（仅支持 Windows / Linux）

## 1. 镜像实测证伪「依赖 DSH 专属插件」假设（2026-12-06 `[实测值]`）
- 对锁定镜像 `openharness-dsh:dsh-v0.2.2-rc.5` 执行只读断网盘点确认：
  1. 镜像内**不存在** `dsh-browser-use`、`@deepseek-ai/dsh-experimental-browser-use-playwright-mcp`、`cua-driver-mcp` 或任何 `playwright` 包 `[实测值]`；
  2. 镜像内虽有 `dsh-computer-use` 与 `dsh-cua-bundle`，但其补丁声明 `disabled: !!js process.platform !== 'darwin'`（仅支持 macOS Host），且驱动的是 DSH 所在宿主机而非远程员工电脑 `[实测值]`；
  3. 镜像内置的 `dsh-mcp-manager` 原生支持 `transport: streamable-http` 与自定义 `headers` `[实测值]`；且构建期预烘新插件无法自动进入老用户已有个人卷 `[实测值]`（见 [[capacity_and_security]]）。

## 2. 架构定案：极薄反向 WSS 壳 + 原装开源 `stdio` MCP（零造轮子、容器零装插件）
- **操作系统硬边界**：全线服务端与本地伴侣客户端**仅面向 Windows 与 Linux**，彻底剔除 macOS 支持。
- **能力复用路线**：
  1. **员工端托管标准开源 MCP**：规划 `companion/` 客户端仅做约数百行的「反向 WSS ↔ 子进程 `stdio` JSON-RPC 多路复用壳 + 急停与写确认护栏」（打包内置便携 Node 运行时与离线依赖，员工免装环境），二期直接原装托管 `@modelcontextprotocol/server-filesystem`（10a 本地文件生成）与 `@playwright/mcp`（10b 本机浏览器自动化，复用系统 Edge/Chrome）；
  2. **云端容器零插件改造**：网关将反向 WSS 映射为内部 `/internal/mcp/companion/{user_id}/{slot}`（`streamable-http`），通过每容器独立环境变量交由 `entrypoint.sh` 注入 `mcp-manager` `[待实测]`，配合角色 `SKILL.md` 引导模型使用；
  3. **Computer-Use 后移与三期单包策略**：Windows/Linux 桌面级 Computer-Use 移至三期模块 A 单独立项；三期日常办公采用**「标准轻量单包 + 按角色能力开关」**（仅重型桌面驱动单独拆增强包），避免多包签名与升级矩阵膨胀（见 [[99-二期演进扩展槽]]）。

## 3. 二期安全护栏与三期多租户前置闸门
- **本地写文件护栏**：目录白名单仅防路径越界；对 `.bat`/`.exe`/`.ps1`/`.sh` 等可执行脚本扩展名写入必须默认拦截或弹本地人工确认框。
- **源容器 IP + 内存随机令牌双校验**：网关伴侣内部端点强制同时核对每容器内存随机令牌与**请求源 IP == `DockerBackend` 登记的该用户当前运行容器 IP**，阻断跨容器直接伪造调用。
- **共享网桥剩余风险声明**：因 DSH 握手激活后免 Cookie 放行 `:3080` `[实测值]`（[[PIT-005-DSH握手激活后免Cookie放行]]），共享 Docker 网桥下是否存在「A 容器调 `dsh-user-bob:3080` 间接驱动 B 伴侣」属 `[待实测：目标 Ubuntu 宿主机]`。向非受信多租户开放伴侣前，必须先完成三期模块 B 的容器独立子网隔离与 `DOCKER-USER` 防火墙（见 [[安全边界与个人卷红线]]）。

## 关联笔记
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
- [[PIT-005-DSH握手激活后免Cookie放行]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[99-二期演进扩展槽]]
