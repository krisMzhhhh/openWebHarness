---
type: layer
layer: 10-companion
status: active
sources:
  - docs/raw/openWebHarness-v2.md#2.2
  - docs/raw/openWebHarness-v2-dev-order.md#第-10-层
  - docs/reports/live_tests_windows_docker_desktop.md
  - docs/reports/dsh_sandbox_landlock_recheck.md
tags: [layer, phase2, companion, mcp, playwright, filesystem, nginx, windows, linux]
code_paths:
  - deploy/nginx/dsh-portal.conf
  - deploy/docker-compose.dev.yml
  - deploy/.env.dev.example
  - gateway/.env.example
  - gateway/app/config.py
  - gateway/app/auth/session.py
  - gateway/app/companion/__init__.py
  - gateway/app/auth/tokens.py
  - gateway/app/companion/tokens.py
  - gateway/app/companion/store.py
  - gateway/app/companion/bridge.py
  - gateway/app/companion/service.py
  - gateway/app/presets/schemas.py
  - gateway/app/presets/injector.py
  - gateway/app/runtime/base.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/routes/companion.py
  - gateway/app/routes/portal.py
  - gateway/app/routes/proxy.py
  - gateway/app/templates/launching.html
  - gateway/app/main.py
  - gateway/tests/test_layer10_companion.py
  - gateway/tests/test_layer10_live.py
  - data/presets/default/skills/companion/SKILL.md
  - companion/package.json
  - companion/scripts/package.mjs
  - companion/src/cli.mjs
  - companion/src/client.mjs
  - companion/src/mcp_child.mjs
  - companion/src/panic.mjs
  - companion/src/ws_client.mjs
  - companion/tests/companion.test.mjs
updated: 2026-12-10
---

# 第 10 层：本地伴侣反向 WSS 与标准开源 MCP 桥接（仅 Windows / Linux）

> 作为二期头号核心亮点前置交付，拆为 **10a（桥接内核 + 本地文件生成）** 与 **10b（本机 Playwright 浏览器 + 便携打包）** 两小步闭环，预估工期 `5~6` 天 `[预估区间]`。

## 1. 边界与前置铁律
- **操作系统边界**：服务端与本地伴侣客户端**仅支持 Windows 与 Linux**，不含任何 macOS 代码或构建目标。
- **开放范围（2026-12-07 拍板）**：伴侣不设白名单，能登录的员工都可以配对。横向隔离在三期模块 B 才落地，所以向非受信用户（比如外部合作方）开放之前，必须先完成模块 B（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- **零插件入侵、零重复造轮子**：不向容器安装任何额外 DSH 插件，客户端不自行编写文件读写或浏览器控制底层逻辑，100% 原装托管官方开源 `@modelcontextprotocol/server-filesystem` 与 `@playwright/mcp`（依据见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- **迁到公共脚手架之后的真机结果**：`test_layer10_live.py` 已迁到 `tests/_live_stack.py`，2026-12-10 在 Windows / Docker Desktop 上实跑 `6` 通过、`1` 预期失败（`77.92s`），与迁移前一致 `[实测值]`：伴侣离线时自有容器 `266` 毫秒得到应答、`5` 次伪造调用全被 `403` 拒绝；壳起来 `4.7` 秒，伴侣上线后 `2.1` 秒 DSH 就提供了工具；网关重启后伴侣自己连回并再次写入（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。本页上面各条的数字是迁移之前测的。
- **运行前提**：容器与网关同处 `DOCKER_NETWORK`（默认 `openharness`），网关才能按源 IP 认容器。这原本写成「内部端点只在 `RUNTIME_NETWORK_MODE=docker_network` 下提供」，因为一期裸机开发默认的 `host_port` 模式下伴侣不可用 `[实测值]`；该模式已于 2026-12-09 删除，伴侣随之常开（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。本层的开发与测试都在 `deploy/docker-compose.dev.yml` 的容器化网关下做，本机联调要带源码挂载文件（[[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]]）。
- **内部路由豁免同源校验**：网关现在对不带 `Origin` 与 `Referer` 的写请求一律回 `403` `[实测值]`，容器发出的请求没有这两个头；`/internal/` 下的路由要显式豁免，安全由令牌加源 IP 校验承担。
- **Nginx WebSocket 升级补齐**：原先 `deploy/nginx/dsh-portal.conf` 仅 `location /u/` 配置了 `Upgrade` 与 `3600s` 超时（`location /` 为 `Connection ""` 与 `150s` `[实测值]`）。现已新增 `location /api/companion/ws`（及第 13b 层 `location /t/`）开启 WS 升级头与 `3600s` 长超时，并在外部封禁 `/internal/`；真机上伴侣经 `wss://` 连上、从外部访问 `/internal/` 得 `403` `[实测值]`（2026-12-07，见 [[live_tests_windows_docker_desktop]]）。

## 2. 子阶段 10a：反向 WSS 桥接内核与本地文件生成（约 `2.5~3` 天 `[预估区间]`）
- **规划新增路径**：`gateway/app/companion/`（配对鉴权、WSS 会话表、`streamable-http` 适配器）与顶层 `companion/`（极薄客户端转发壳）。
- **网关侧核心逻辑**：
  1. 员工登录后签发/刷新配对令牌（持久化哈希至 `companion_devices`），客户端主动外呼连接 `WSS /api/companion/ws`（单活绑定、心跳保活、断连清槽）；
  2. 暴露内部端点 `/internal/mcp/companion/{user_id}/{slot}`，**强制同时校验每容器令牌与请求源 IP == `DockerBackend` 当前记录的该用户容器 IP**；令牌由网关密钥派生，网关重启后不换壳也有效（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）；伴侣未在线时返回可读引导说明，不中断对话——**只在伴侣在线时列出过工具、之后才掉线的情况下成立**：工具结果为 `Error: 本地伴侣未连接：…`（`isError: true`），本轮对话照常结束 `[实测值]`（2026-12-06 探针原型 P2-4；2026-12-07 生产代码复测）。工作空间启动时伴侣就不在线的，模型拿到的是 `unknown tool`；启动约 `152` 秒后 DSH 放弃重连，伴侣再上线也接不上，要重启工作空间——已拍板先不改代码，仅用门户提示与 `xfail` 守门，见 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]；
  3. `DockerBackend` 向容器注入每用户独立的派生令牌（环境变量）；伴侣地址与 MCP 条目由网关按用户渲染成 `insert` 静态 `dsh-mcp-client` 行，补丁里用 `!!js` 表达式从环境变量取令牌，不在 `entrypoint.sh` 里合并 `[实测值]`（2026-12-06，P2-6；见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2）。每条静态行都要带 `startupTimeoutMs`（规划 `4000` `[规划配置值]`），网关端点对未配对的用户要立刻拒绝，否则会拖住容器启动（[[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]）。
- **客户端与文件范围（2026-12-08 拍板：不做拦截，权限由员工自己负责）**：托管 `server-filesystem`；不传 `--root` 时覆盖本机全部磁盘（Windows 自动探测所有可用盘符，Linux 为 `/`），传了则只限这一个目录、由官方服务自己守住边界。伴侣不拦截、不弹确认，工具调用原样转发（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3）。急停以网页端的「停止」为全局终止：在网页上点停止，网关经反向 WSS 通知伴侣终止本地子进程，不做全局快捷键 `[规划配置值]`（2026-12-07 拍板，已实现并真机验证 `[实测值]`）；伴侣控制台里现有的 `Ctrl+P` 急停暂时保留。

- **10a 现行实现（2026-12-08，`gb/06`）**：网关侧是 `gateway/app/companion/`（配对令牌 SHA-256 持久化、停用态 `503`、单活 WSS、双校验内部端点、`owhc_`/`owht_` 脱敏、`hello.slots` 正则/上限校验与内存已上报槽位表、动态渲染 `COMPANION_SLOTS ∪ online_slots`）与 `routes/companion.py`（先做双校验鉴权再验槽位防未授权探测）；`session.py` 只豁免 `/internal/` 与 `/api/companion/ws` 升级；`DockerBackend` 注入 `openharness.shell-id` 与派生令牌；`deploy/nginx/dsh-portal.conf` 封外部 `/internal/`、放行伴侣 `wss://`；`companion/src/` 是纯 Node ESM 反向 WSS 壳（支持 `companion.config.json` 的 `mcpServers` 显式配置化插槽：内置 `filesystem`/`playwright` 与任意自定义本机 `stdio` MCP，无 `mcpServers` 时兼容旧配置；`McpChild` 崩溃后按 `0.5`→`15` 秒退避自重启、可选 `--root` 全盘发现、`PanicController`）。`bridge.py` 里的 `cached_tools` / `_tool_cache` 暂留，供日后修 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] 使用。

## 3. 子阶段 10b：本机 Playwright 浏览器自动化与离线便携包（约 `2.5~3` 天 `[预估区间]`）
- **浏览器托管（2026-12-08 用户拍板：默认 Chrome，不用 Edge）**：在伴侣壳增挂 `@playwright/mcp@0.0.86`（`companion/package.json` 锁定；默认 `--browser chrome --caps devtools` 复用本机已有 Chrome，开放含 `browser_start_recording` / `browser_stop_recording` 在内的 `38` 个工具并支持 `--caps none` 关闭，免打包数百 MB 内核；`COMPANION_SLOTS` 默认 `fs,browser`）。
- **浏览器登录态与实测结论（2026-12-08，`@playwright/mcp@0.0.86`，Windows `[实测值]`）**：
  1. **连接模式**：`cli.mjs` 默认以持久化 Profile（`--browser chrome --user-data-dir <伴侣目录>/.chrome-profile`）启动有头 Chrome，员工首次登录后跨重启自动保留登录态（伴侣目录：有 `--root` 时是它，否则是用户主目录下的 `.openharness-companion/`）；同时支持 `--cdp-endpoint http://127.0.0.1:9222` 附着已运行的 Chrome（Chrome 136+ 需配合独立 `--user-data-dir`，实测伴侣被停止后原浏览器进程保持存活 `[实测值]`）及 `--extension` 扩展桥接，以及 `--no-browser` 仅启文件槽。
  2. **落盘位置**：实测 `@playwright/mcp@0.0.86` 的 25 个工具里，落盘参数名为 `filename`（覆盖截图、快照、控制台/网络日志导出与求值结果），持久化上下文的下载由 `download.saveAs` 自动落入 `--output-dir`（默认 `<伴侣目录>/browser-outputs`），CDP 模式因 `connectOverCDP(noDefaults: true)` 走浏览器默认下载目录 `[实测值]`。文件能落在哪由官方浏览器服务自己的 `--output-dir` 边界决定，伴侣不再另加约束。
  3. **权限边界**：复用登录态意味着云端智能体以员工身份操作内网网页；2026-12-08 起伴侣不做任何拦截，`browser_run_code_unsafe` 在内的全部浏览器工具可用，`browser_file_upload` 能上传本机任意可读文件（官方 `@playwright/mcp` 对读路径无限制，即使传了 `--root` 也不受该目录约束，见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3）。向非受信用户开放前须先完成三期模块 B。角色技能 `data/presets/default/skills/companion/SKILL.md` 告诉模型这组工具操作的是员工本人的电脑，`companion/README.md` 写明了权限边界。
- **网页端「停止」转发与门户提示**：`gateway/app/routes/proxy.py` 在转发 `POST /u/{user}/api/session/cancel` 时同步经反向 WSS 发送 `stop` 信号并中止在途伴侣 RPC（记录 `companion.web_stop` 审计）；伴侣收到 `stop` 后立即强杀运行中的 MCP 子进程并由监督器自动拉起新进程待命（不触发永久 Panic 断连）；`gateway/app/templates/launching.html` 已补充「先启动本地伴侣并完成配对，再打开工作空间」提示（[[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]）。
- **免装环境分发**：新增 `companion/scripts/package.mjs`（`npm run package`），构建含便携 Node 运行时、离线 `node_modules`、`start-companion.cmd/.sh`、`companion.config.example.json` 与 SHA-256 `manifest.json` 的 Windows / Linux 便携分发包（显式拒绝 macOS）。Windows 代码签名与内网分发渠道仍待上线前确认。
- **现行验收结论（2026-12-08，`gb/06`，Windows / Docker Desktop `[实测值]`）**：
  - **离线单测**：`gateway/` `pytest` `323` 通过、`22` 跳过，`node --test companion/tests/companion.test.mjs` `11` 通过。
  - **真机生产拓扑**（`gateway/tests/test_layer10_live.py`，`6` 通过、`1` 预期失败，`84.00` 秒，数据见 [[live_tests_windows_docker_desktop]] 与 [[dsh_sandbox_landlock_recheck]]）：① 内部端点五种伪造全 `403`；② 云端智能体经伴侣在员工机写文件（含脚本照常落盘、目录外由官方 filesystem 服务拒绝）、网关重启后旧壳照常调通、伴侣退出得可读引导；③ 默认预设 `workspace-write` 限制容器命令仅写工作区与 `/tmp`；④ Nginx 封锁外部 `/internal/` 并承载伴侣 `wss://`；⑤ 伴侣托管本机 Chrome 完成导航/DOM 读取/截图落盘，直通 `browser_run_code_unsafe` 等全工具，网页 `session/cancel` 转发 `stop` 后子进程自动恢复；⑥ 仅开 `fs` 槽的伴侣对着 `fs,browser` 配置时，网关对缺席槽位回「已连接、零工具」与引导，文件槽照常可用；⑦ 启动时伴侣离线呈 `xfail(strict=True)`（[[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]）。
  - **其余已补齐的细节**：角色 `SKILL.md` 已补 YAML 文件头（[[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]]）；`cli.mjs` 入口比较兼容 npm 全局符号链接；跨平台打包缺运行时时报错停下；网页「停止」当前无伴侣回执。
  - **历史记录**：写护栏的补洞与移除见 [[log]]、[[PIT-033-写护栏只看扩展名时波浪号与无扩展名启动文件能绕过]] 与 [[PIT-035-浏览器槽位只检查存到哪里员工电脑任意文件可被上传]]。
  - **仍 `[待实测]`**：真实 Linux 宿主机（含 `npm install -g` 与 `package.mjs`）；Panic Stop；Windows 签名与内网分发；真实模型是否按技能说明选用伴侣工具；`verify_v2_contracts.py` 的 P2-4 探针在本机起不来，对它的改动只做了静态检查。

## 动手前必读的坑
<!-- kb:pits:start layers="10-companion" -->
- [[PIT-007-patch参数顺序错位]] — `--patch` 放错位置会被当成 Web 子参数，DSH 报未知选项退出
- [[PIT-008-补丁整段替换config]] — `cordis.patch.yml` 对同 `id` 节点是整段替换 `config`，不是深度合并
- [[PIT-014-容器名不被信任与CIDR]] — 网关按容器名拨号时 DSH 不信任自己的容器名，`DSH_TRUSTED_HOSTS` 也不支持 CIDR
- [[PIT-015-握手端点不受Host约束]] — 握手端点 `GET /?token=` 不受 Host 白名单约束
- [[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]] — 静态 `dsh-mcp-client` 行不写 `startupTimeoutMs`，DSH 启动会一直等端点应答
- [[PIT-028-补丁独占条目时设置写入覆盖个人行]] — `--patch` 独占某条目的 `config` 后，Settings 写入要么被拒，要么把补丁值写回个人卷
- [[PIT-030-容器化网关的补丁0600致DSH启动EACCES]] — 网关跑在容器里时，渲染出的补丁是 0600，DSH 一启动就 EACCES
- [[PIT-005-DSH的页面与API每次都要Cookie]] — DSH 的 `/` 与 `/api/*` 每次请求都要 Cookie，用会自动存 Cookie 的客户端去测会误判成「握手后放行」
- [[PIT-018-docker-py易错点]] — docker-py `7.2.0` 的四个易错点
- [[PIT-027-容器内YAML往返丢js标签]] — 在容器里把补丁 YAML 读一遍再写出来会弄坏 `!!js` 标签
- [[PIT-029-原生界面没有MCP配置入口]] — `dsh-v0.2.2-rc.5` 的原生网页界面没有添加 MCP 服务器的入口
- [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] — 工作空间启动时伴侣不在线，DSH 一个伴侣工具都不登记，过两分半就彻底放弃
- [[PIT-034-MCP子进程起不来或崩掉时伴侣跟着挂或再也调不通]] — MCP 子进程起不来或崩掉时，要么整个伴侣跟着挂，要么再也调不通
- [[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]] — `SKILL.md` 开头没有 YAML 文件头时，DSH 把整份技能忽略，模型永远看不到
- [[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]] — 仓库目录带「低完整性」标签时，真机测试全部静默跳过，Python 连不上 Docker
- [[PIT-040-底层模块为拿常量去import上层包会形成循环导入]] — 底层模块为了拿一个常量去 import 上层的包，会形成循环导入，换一个入口才报 `ImportError`
- [[PIT-042-知识库追加内容超过4087字节时静默丢弃且返回成功]] — 用 `kb.py append` 追加超过 `4087` 字节的内容时，Obsidian 静默丢弃却返回成功
- [[PIT-013-Telemetry枚举非法]] — 镜像默认的 `DSH_TELEMETRY_MODE=OFF` 不在 DSH 枚举内
- [[PIT-032-DockerDesktop上容器端口比进程先就绪]] — 在 Docker Desktop 上写真机测试时，容器端口比进程先就绪，内部网络发布不了端口
- [[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]] — 不带 `docker-compose.source.yml` 启动时，网关跑的是镜像里的旧代码，改完重启也不生效
<!-- kb:pits:end -->

## 关联笔记
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[安全边界与个人卷红线]]
- [[09-二期前置实测与数据弹性底座层]]
- [[11-内置LLM计量与配额治理层]]
- [[99-三期选装模块路由]]
