---
type: decision
layer: 10-companion
status: active
sources:
  - docs/raw/openWebHarness-v2.md#2.2
  - docs/raw/openWebHarness-v3-roadmap.md#一
  - docs/reports/phase2_precheck_contracts.md
  - docs/reports/live_tests_windows_docker_desktop.md
tags: [adr, phase2, companion, mcp, playwright, filesystem, websocket, windows, linux]
code_paths:
  - gateway/app/presets/schemas.py
  - gateway/app/runtime/docker_backend.py
  - deploy/nginx/dsh-portal.conf
  - docker/dsh/entrypoint.sh
  - scripts/verify_v2_contracts.py
  - gateway/tests/test_layer10_live.py
  - data/presets/default/skills/companion/SKILL.md
updated: 2026-12-10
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
  1. **员工端托管标准开源 MCP（支持 `mcpServers` 配置化插槽）**：`companion/` 客户端是极薄的「单条反向 WSS ↔ 多子进程 `stdio` JSON-RPC 多路复用壳 + 急停」（打包内置便携 Node 运行时与离线依赖，员工免装环境；原计划带写确认护栏，2026-12-08 拍板去掉，见 §3）。默认通过 `companion.config.json` 的 `mcpServers` 显式声明槽位：内置托管 `@modelcontextprotocol/server-filesystem@2.4.2`（`builtin: "filesystem"`）与 `@playwright/mcp@0.0.86`（`builtin: "playwright"`，默认 `--browser chrome --caps devtools` + 持久化 Profile，支持 `--cdp-endpoint` / `--extension`），同时允许管理员或员工按标准 `{command, args, cwd, env}` 自由挂载任意本机 `stdio` MCP（每用户上限 `16` 个合法槽位名；未写 `mcpServers` 的旧配置向后兼容默认 `fs,browser`）。网关按「内置 `COMPANION_SLOTS` ∪ 伴侣当前在线上报的 `hello.slots`」动态渲染该用户的 `mcp-companion-<slot>` 静态行（零数据库迁移，URL 与令牌仍由网关统一生成；内存记住该用户上报过的槽位，伴侣中途掉线时返回可读离线引导而非 `404`，增删自定义槽位需重启伴侣与工作空间，见 [[10-本地伴侣反向WSS与标准MCP层]]）；
  2. **云端容器零插件改造**：网关将反向 WSS 映射为内部 `/internal/mcp/companion/{user_id}/{slot}`（`streamable-http`）。2026-12-06 实测全链路打通 `[实测值]`（[[phase2_precheck_contracts]] P2-4 / P2-6）：容器里的静态 `dsh-mcp-client` 行经网关内部端点、反向 WS 调到员工机上的原装子进程，云端智能体在员工机写出了文件、驱动了本机浏览器。伴侣 MCP 条目由网关按用户渲染成 `insert` 静态行，令牌经环境变量进容器、补丁里用 `!!js` 表达式取，不经 `entrypoint.sh` 注入 `mcp-manager`；条目怎么进补丁见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2；仍要配合角色 `SKILL.md` 引导模型使用；
     - **线上握手**：DSH 的 `dsh-mcp-client` 先发 `server/discover`（`_meta` 里协议版本 `2026-07-28`），网关回 `-32601` 后它退回标准 `initialize`（`protocolVersion: 2025-11-25`），再发 `notifications/initialized` 与 `tools/list`，之后的调用带 `Mcp-Session-Id`。桥接层只需实现标准 MCP 的这几步，不必实现 `server/discover` `[实测值]`；
     - **重连策略**：镜像内 `dsh-mcp-client`（MCP SDK `2.2.0`）断线后 `500 ms` 起步每次翻倍、上限 `30 s`，最多 `10` 次；舰队状态里可见 `attempt` / `maxAttempts: 10` `[实测值]`。静态行要写 `startupTimeoutMs`，否则慢端点会拖住容器启动（[[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]）；
     - **伴侣离线**：**只在「伴侣在线时列出过工具、之后才掉线」时成立**——工具仍留在模型眼前，调用得到可读引导（`Error: 本地伴侣未连接：请先在您的电脑上启动 OpenWebHarness 伴侣并完成配对，然后重试。`，`isError: true`），本轮对话照常结束 `[实测值]`（2026-12-06 探针原型；2026-12-07 生产代码复测）。**工作空间启动时伴侣就不在线**的，DSH 一个伴侣工具都不登记，模型拿到的是 `unknown tool`；启动约 `152` 秒后 DSH 彻底放弃重连，伴侣再上线也接不上，要重启工作空间。2026-12-08 拍板先不改代码，仅以门户提示 + `xfail` 守门，见 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] `[实测值]`（2026-12-07）；
  3. **内部端点的三个前提（第 10、11 层共用）**：① 容器与网关同处一个 Docker 网络（`DOCKER_NETWORK`），网关才能按源 IP 认出是哪个容器。这一条原本写成「只在 `RUNTIME_NETWORK_MODE=docker_network` 下提供」，因为一期裸机开发默认的 `host_port` 模式下做不到 `[实测值]`；该模式已于 2026-12-09 删除，伴侣与计量随之常开（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。② 容器里填的网关地址不是浏览器用的 `PUBLIC_ORIGIN`（那是 Nginx 的自签 HTTPS），要单独配置一个容器内可达的地址，如 `http://gateway:8080`。③ 网关的同源校验对不带 `Origin` 与 `Referer` 的写请求一律回 `403` `[实测值]`（`gateway/app/auth/session.py` 的 `same_origin`，中间件全局挂载），容器发出的请求恰好两个头都没有，所以内部路由必须从同源校验里豁免，安全由令牌加源 IP 校验承担；
  4. **Computer-Use 后移与三期单包策略**：Windows/Linux 桌面级 Computer-Use 移至三期模块 A 单独立项；三期日常办公采用**「标准轻量单包 + 按角色能力开关」**（仅重型桌面驱动单独拆增强包），避免多包签名与升级矩阵膨胀（见 [[99-三期选装模块路由]]）。

## 3. 伴侣的权限边界与三期多租户前置闸门
- **2026-12-08 拍板：伴侣不做任何拦截，权限由员工自己负责**。写护栏（`companion/src/guard.mjs` 与 `--guard-mode`）整体移除，工具调用原样转发；护栏时期的坑见 [[PIT-033-写护栏只看扩展名时波浪号与无扩展名启动文件能绕过]]、[[PIT-035-浏览器槽位只检查存到哪里员工电脑任意文件可被上传]]。
  - **文件范围**：不传 `--root` 时覆盖本机全部磁盘（Windows 逐个探测可用盘符传给官方 filesystem 服务，Linux 为 `/`）；传了则只限该目录，由官方服务守住边界 `[实测值]`（2026-12-08，Windows）。伴侣自己的文件（浏览器 Profile、截图输出）放在 `--root` 目录下，没有 `--root` 时放在用户主目录的 `.openharness-companion/`。
  - **随之而来的事实**：智能体能读写范围内任何文件（含脚本与可执行文件），以员工的浏览器登录态操作网页，`@playwright/mcp@0.0.86` 在默认 `--caps devtools` 下共列出 `38` 个工具（含 `browser_run_code_unsafe` 及 `browser_start_recording` / `browser_stop_recording` 等动作录制与调试工具，可用 `--caps none` 退回基础 `25` 个 `[实测值]`；这个版本没有登录态读写工具）。浏览器上传不受 `--root` 约束：官方服务对读路径无限制，`browser_file_upload` 能上传本机任意可读文件。
  - **仍然成立的闸门**：向非受信用户开放之前必须先完成三期模块 B（见下「共享网桥剩余风险声明」）。
- **引导模型靠角色技能**：`data/presets/default/skills/companion/SKILL.md` 写明伴侣工具操作的是员工本人的电脑；技能文件必须带 YAML 文件头，否则 DSH 整份忽略（[[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]]）。
- **源容器 IP + 令牌双校验**：网关伴侣内部端点强制同时核对每容器令牌与**请求源 IP == `DockerBackend` 登记的该用户当前运行容器 IP**，阻断跨容器直接伪造调用。两半都已用生产代码实测（2026-12-07，生产拓扑，Windows / Docker Desktop 的共享网桥）：自己的容器带自己的令牌得到应答；另一个容器带着真令牌、带着伪造的 `X-Forwarded-For`、带着伪造令牌，自己的容器去问别人的伴侣，以及容器外面带着真令牌——五种伪造全部 `403` `[实测值]`（见 [[live_tests_windows_docker_desktop]]）。令牌经环境变量进容器，建壳后就固定 `[实测值]`，所以和计量令牌一样由网关密钥派生（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 1）：网关重启、容器休眠唤醒后不换壳也能继续用；只存在内存里的随机数会让存量容器在网关重启后全部调不通。
- **共享网桥剩余风险声明**：共享 Docker 网桥下是否存在「A 容器调 `dsh-user-bob:3080` 间接驱动 B 伴侣」属 `[待实测：目标 Ubuntu 宿主机]`。DSH 的 `/` 与 `/api/*` 每次都要 Cookie（2026-12-10 更正了「握手后免 Cookie 放行」的旧记录，见 [[PIT-005-DSH的页面与API每次都要Cookie]]），所以这条路即使通，也还差 B 的启动令牌或 Cookie 才能调用；这道闸门不因此取消。向非受信多租户开放伴侣前，必须先完成三期模块 B 的容器独立子网隔离与 `DOCKER-USER` 防火墙（见 [[安全边界与个人卷红线]]）。伴侣本身不设白名单，能登录的员工都可以配对（2026-12-07 用户拍板，见 [[log]]）；所以向非受信用户（比如外部合作方）开放之前，必须先完成模块 B，而模块 B 需要一台 Ubuntu 宿主机——排期时要把这层依赖算进去。

## 关联笔记
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
- [[PIT-005-DSH的页面与API每次都要Cookie]]
- [[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]
- [[PIT-028-补丁独占条目时设置写入覆盖个人行]]
- [[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]]
- [[phase2_precheck_contracts]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[99-三期选装模块路由]]
