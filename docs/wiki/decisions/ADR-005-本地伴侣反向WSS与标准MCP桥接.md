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

# ADR-005：本地伴侣采用反向 WSS 桥接纯标准开源 MCP（只交付 Windows 与 Linux）

## 1. 镜像实测证伪「依赖 DSH 专属插件」假设（2026-12-06 `[实测值]`）
- 对锁定镜像 `openharness-dsh:dsh-v0.2.2-rc.5` 执行只读断网盘点确认：
  1. 镜像内**不存在** `dsh-browser-use`、`@deepseek-ai/dsh-experimental-browser-use-playwright-mcp`、`cua-driver-mcp` 或任何 `playwright` 包 `[实测值]`；
  2. 镜像内虽有 `dsh-computer-use` 与 `dsh-cua-bundle`，但其补丁声明 `disabled: !!js process.platform !== 'darwin'`（仅支持 macOS Host），且驱动的是 DSH 所在宿主机而非远程员工电脑 `[实测值]`；
  3. 镜像内置的 `dsh-mcp-manager` 原生支持 `transport: streamable-http` 与自定义 `headers` `[实测值]`；且构建期预烘新插件无法自动进入老用户已有个人卷 `[实测值]`（见 [[capacity_and_security]]）。

## 2. 架构定案：极薄反向 WSS 壳 + 原装开源 `stdio` MCP（零造轮子、容器零装插件）
- **支持范围（2026-12-06 确认）**：服务端与本地伴侣客户端只交付 **Windows 与 Linux**，不交付 macOS 客户端。这是范围决定，不是技术限制：伴侣所用的开源组件本身跨平台，将来如需支持 macOS 再评估。
- **能力复用路线**：
  1. **员工端托管标准开源 MCP**：规划 `companion/` 客户端仅做约数百行的「反向 WSS ↔ 子进程 `stdio` JSON-RPC 多路复用壳 + 急停与写确认护栏」（打包内置便携 Node 运行时与离线依赖，员工免装环境），二期直接原装托管 `@modelcontextprotocol/server-filesystem`（10a 本地文件生成）与 `@playwright/mcp`（10b 本机浏览器自动化，复用系统 Edge/Chrome）；
  2. **云端容器零插件改造**：网关将反向 WSS 映射为内部 `/internal/mcp/companion/{user_id}/{slot}`（`streamable-http`），通过每容器独立环境变量交由 `entrypoint.sh` 注入 `mcp-manager` `[待实测]`，配合角色 `SKILL.md` 引导模型使用；伴侣 MCP 条目怎么进补丁，见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2；
  3. **内部端点的三个前提（第 10、11 层共用）**：① 只在 `RUNTIME_NETWORK_MODE=docker_network` 下提供——容器与网关同处一个 Docker 网络，网关才能按源 IP 认出是哪个容器；`host_port` 模式是一期裸机开发的默认值 `[实测值]`，该模式下做不到，伴侣与计量随之不可用，网关启动时要明确报出。② 容器里填的网关地址不是浏览器用的 `PUBLIC_ORIGIN`（那是 Nginx 的自签 HTTPS），要单独配置一个容器内可达的地址，如 `http://gateway:8080`。③ 网关的同源校验对不带 `Origin` 与 `Referer` 的写请求一律回 `403` `[实测值]`（`gateway/app/auth/session.py` 的 `same_origin`，中间件全局挂载），容器发出的请求恰好两个头都没有，所以内部路由必须从同源校验里豁免，安全由令牌加源 IP 校验承担；
  4. **Computer-Use 后移与三期单包策略**：Windows/Linux 桌面级 Computer-Use 移至三期模块 A 单独立项；三期日常办公采用**「标准轻量单包 + 按角色能力开关」**（仅重型桌面驱动单独拆增强包），避免多包签名与升级矩阵膨胀（见 [[99-三期选装模块路由]]）。

## 3. 二期安全护栏与三期多租户前置闸门
- **本地写文件护栏**：目录白名单仅防路径越界；对 `.bat`/`.exe`/`.ps1`/`.sh` 等可执行脚本扩展名的写入必须默认拦截或弹本地人工确认框。护栏做在伴侣壳对 MCP 调用的拦截层，覆盖范围按“这个工具会不会在磁盘上产生或改变文件”来定，不能只看 `write_file`：`server-filesystem` 还能用 `move_file` 把普通文件改名成 `.bat`、用 `edit_file` 改已有的脚本，浏览器工具则会把下载落盘；一律按规范化后的最终路径判定。具体工具名以二期锁定版本的 `tools/list` 为准 `[待实测]`。
- **源容器 IP + 令牌双校验**：网关伴侣内部端点强制同时核对每容器令牌与**请求源 IP == `DockerBackend` 登记的该用户当前运行容器 IP**，阻断跨容器直接伪造调用。令牌经环境变量进容器，建壳后就固定 `[实测值]`，所以和计量令牌一样由网关密钥派生（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 1）：网关重启、容器休眠唤醒后不换壳也能继续用；只存在内存里的随机数会让存量容器在网关重启后全部调不通。
- **共享网桥剩余风险声明**：因 DSH 握手激活后免 Cookie 放行 `:3080` `[实测值]`（[[PIT-005-DSH握手激活后免Cookie放行]]），共享 Docker 网桥下是否存在「A 容器调 `dsh-user-bob:3080` 间接驱动 B 伴侣」属 `[待实测：目标 Ubuntu 宿主机]`。向非受信多租户开放伴侣前，必须先完成三期模块 B 的容器独立子网隔离与 `DOCKER-USER` 防火墙（见 [[安全边界与个人卷红线]]）。因此二期交付的伴侣先只对受信试点用户开放；向全员开放的日期取决于三期模块 B，而模块 B 需要一台 Ubuntu 宿主机——排期时要把这层依赖算进去。

## 关联笔记
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
- [[PIT-005-DSH握手激活后免Cookie放行]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[99-三期选装模块路由]]
