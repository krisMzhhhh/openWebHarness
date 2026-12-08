---
type: layer
layer: 10-companion
status: pending-verification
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
updated: 2026-12-08
---

# 第 10 层：本地伴侣反向 WSS 与标准开源 MCP 桥接（仅 Windows / Linux）

> 作为二期头号核心亮点前置交付，拆为 **10a（桥接内核 + 本地文件生成）** 与 **10b（本机 Playwright 浏览器 + 便携打包）** 两小步闭环，预估工期 `5~6` 天 `[预估区间]`。

## 1. 边界与前置铁律
- **操作系统边界**：服务端与本地伴侣客户端**仅支持 Windows 与 Linux**，不含任何 macOS 代码或构建目标。
- **开放范围（2026-12-07 拍板）**：伴侣不设白名单，能登录的员工都可以配对。横向隔离在三期模块 B 才落地，所以向非受信用户（比如外部合作方）开放之前，必须先完成模块 B（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- **零插件入侵、零重复造轮子**：不向容器安装任何额外 DSH 插件，客户端不自行编写文件读写或浏览器控制底层逻辑，100% 原装托管官方开源 `@modelcontextprotocol/server-filesystem` 与 `@playwright/mcp`（依据见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- **运行模式前提**：内部端点只在 `RUNTIME_NETWORK_MODE=docker_network` 下提供——容器与网关同处 `openharness` 网络，网关才能按源 IP 认容器。`host_port` 模式是一期裸机开发的默认值 `[实测值]`，该模式下伴侣不可用，网关启动时要明确报出；本层的开发与测试都在 `deploy/docker-compose.dev.yml` 的 `docker_network` 编排下做。
- **内部路由豁免同源校验**：网关现在对不带 `Origin` 与 `Referer` 的写请求一律回 `403` `[实测值]`，容器发出的请求没有这两个头；`/internal/` 下的路由要显式豁免，安全由令牌加源 IP 校验承担。
- **Nginx WebSocket 升级补齐**：原先 `deploy/nginx/dsh-portal.conf` 仅 `location /u/` 配置了 `Upgrade` 与 `3600s` 超时（`location /` 为 `Connection ""` 与 `150s` `[实测值]`）。现已新增 `location /api/companion/ws`（及第 13b 层 `location /t/`）开启 WS 升级头与 `3600s` 长超时，并在外部封禁 `/internal/`；真机上伴侣经 `wss://` 连上、从外部访问 `/internal/` 得 `403` `[实测值]`（2026-12-07，见 [[live_tests_windows_docker_desktop]]）。

## 2. 子阶段 10a：反向 WSS 桥接内核与本地文件生成（约 `2.5~3` 天 `[预估区间]`）
- **规划新增路径**：`gateway/app/companion/`（配对鉴权、WSS 会话表、`streamable-http` 适配器）与顶层 `companion/`（极薄客户端转发壳）。
- **网关侧核心逻辑**：
  1. 员工登录后签发/刷新配对令牌（持久化哈希至 `companion_devices`），客户端主动外呼连接 `WSS /api/companion/ws`（单活绑定、心跳保活、断连清槽）；
  2. 暴露内部端点 `/internal/mcp/companion/{user_id}/{slot}`，**强制同时校验每容器令牌与请求源 IP == `DockerBackend` 当前记录的该用户容器 IP**；令牌由网关密钥派生，网关重启后不换壳也有效（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）；伴侣未在线时返回可读引导说明，不中断对话——**只在伴侣在线时列出过工具、之后才掉线的情况下成立**：工具结果为 `Error: 本地伴侣未连接：…`（`isError: true`），本轮对话照常结束 `[实测值]`（2026-12-06 探针原型 P2-4；2026-12-07 生产代码复测）。工作空间启动时伴侣就不在线的，模型拿到的是 `unknown tool`；启动约 `152` 秒后 DSH 放弃重连，伴侣再上线也接不上，要重启工作空间——**尚未解决，本层头号遗留**，见 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]；
  3. `DockerBackend` 向容器注入每用户独立的派生令牌（环境变量）；伴侣地址与 MCP 条目由网关按用户渲染成 `insert` 静态 `dsh-mcp-client` 行，补丁里用 `!!js` 表达式从环境变量取令牌，不在 `entrypoint.sh` 里合并 `[实测值]`（2026-12-06，P2-6；见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2）。每条静态行都要带 `startupTimeoutMs`（规划 `4000` `[规划配置值]`），网关端点对未配对的用户要立刻拒绝，否则会拖住容器启动（[[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]）。
- **客户端与文件范围（2026-12-08 拍板：不做拦截，权限由员工自己负责）**：托管 `server-filesystem`；不传 `--root` 时覆盖本机全部磁盘（Windows 自动探测所有可用盘符，Linux 为 `/`），传了则只限这一个目录、由官方服务自己守住边界。伴侣不拦截、不弹确认，工具调用原样转发（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3）。急停以网页端的「停止」为全局终止：在网页上点停止，网关经反向 WSS 通知伴侣终止本地子进程，不做全局快捷键 `[规划配置值]`（2026-12-07 拍板，已实现并真机验证 `[实测值]`）；伴侣控制台里现有的 `Ctrl+P` 急停暂时保留。

- **10a 实现状态（2026-12-07，`gb/06`）**：已完成编码与离线测试验收——`gateway/app/config.py`（`GATEWAY_SECRET`、`INTERNAL_GATEWAY_URL`、`COMPANION_SLOTS` 及 `companion_enabled`）、`gateway/app/auth/session.py`（仅豁免 `/internal/` HTTP 与 `/api/companion/ws` 升级，保留 `/internal/../` 路径穿越拦截）、`gateway/app/companion/`（`tokens.py`、`store.py`、`bridge.py`、`service.py`）、`gateway/app/routes/companion.py`（配对管理 API、WSS 单活桥与心跳、双校验 `/internal/mcp/companion/{user_id}/{slot}`）、`DockerBackend`（`openharness.shell-id` 与派生 `OPENHARNESS_COMPANION_TOKEN`、网络 IP 识别）、`deploy/nginx/dsh-portal.conf`（拦截 `/internal/` 外部访问，开启 `/api/companion/ws` 与 `/t/` WS 升级及 `3600s` 超时）与 `companion/`（纯 Node ESM 反向 WSS 壳、路径越界与可执行后缀/NTFS ADS/尾随点写护栏、`McpChild` 与 `PanicController`）。离线验证：`gateway/` `pytest` `319` 通过、`19` 跳过（含 `test_layer10_companion.py` `10` 例；跳过的是真机用例）；`node --test companion/tests/companion.test.mjs` `5` 通过 `[实测值]`（2026-12-07，Windows）。
- **真机验证（2026-12-07，本机，生产拓扑）**：`gateway/tests/test_layer10_live.py` 按 `deploy/docker-compose.dev.yml` 的拓扑搭（socket-proxy、容器化网关、`docker_network`），接真实的 `@modelcontextprotocol/server-filesystem@2.4.2`。3 例通过、1 例预期失败，数据见 [[live_tests_windows_docker_desktop]] `[实测值]`（Windows / Docker Desktop）：① 内部端点五种伪造全部 `403`，自己的容器在伴侣离线时也立刻得到应答；② 云端智能体在员工授权目录写出文件（一轮 `0.7` 秒），`.bat` 与越界路径被护栏拦下，网关重启后未换壳的容器照常调通，伴侣退出后得到可读引导；③ 伴侣在壳启动之后才上线时，DSH 在重试窗口内自己补上了工具，不用重启；④ Nginx 封住外部 `/internal/` 并把伴侣的 `wss://` 送进来。
- **真机暴露并已修**：容器化网关渲染的补丁是 `0600`，DSH 启动即 `EACCES`，见 [[PIT-030-容器化网关的补丁0600致DSH启动EACCES]]。
- **复审修复（2026-12-07）**：① 写护栏补洞——`~` 按官方 filesystem 服务的规则展开；新增按文件名与目录的名单（shell 启动文件、`.gitconfig`、`authorized_keys`、`.git/hooks/*`、`.git/config`、`.ssh/config`）；扩展名名单补上快捷方式、启动器、Linux 单元与二进制、带宏的 Office 格式；参数名不分大小写（[[PIT-033-写护栏只看扩展名时波浪号与无扩展名启动文件能绕过]]）。② 本地 MCP 服务起不来时，伴侣不再被未处理的 `error` 事件带走；服务崩掉后按 `0.5`→`15` 秒退避自动重启（[[PIT-034-MCP子进程起不来或崩掉时伴侣跟着挂或再也调不通]]）。③ 伴侣停用时（`host_port` 模式）配对返回 `503`，不再发令牌。④ 网关密钥与派生令牌的函数移到 `gateway/app/auth/tokens.py`（`app/companion/tokens.py` 保留重导出），运行时不再为它们依赖伴侣模块。⑤ `companion/README.md` 写明：授权目录必须是专门目录；令牌放配置文件或环境变量，不要写在命令行上。核对：离线 `pytest` `319` 通过、`19` 跳过，`node --test` `5` 通过；第 10 层真机复跑 `3` 通过、`1` 预期失败，`65.71` 秒 `[实测值]`。没有做的：`cached_tools` / `_tool_cache` 这段死代码暂不删——修 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] 很可能正好要用它。
- **仍 `[待实测]`**：真实 Linux 宿主机；Panic Stop（需要员工机上的真实终端）；10b 的浏览器、便携打包与网页端「停止」转发。

## 3. 子阶段 10b：本机 Playwright 浏览器自动化与离线便携包（约 `2.5~3` 天 `[预估区间]`）
- **浏览器托管（2026-12-08 用户拍板：默认 Chrome，不用 Edge）**：在伴侣壳增挂 `@playwright/mcp@0.0.86`（`companion/package.json` 锁定；默认 `--browser chrome` 复用本机已有 Chrome，免打包数百 MB 内核；`COMPANION_SLOTS` 默认 `fs,browser`）。
- **浏览器登录态与实测结论（2026-12-08，`@playwright/mcp@0.0.86`，Windows `[实测值]`）**：
  1. **连接模式**：`cli.mjs` 默认以持久化 Profile（`--browser chrome --user-data-dir <伴侣目录>/.chrome-profile`）启动有头 Chrome，员工首次登录后跨重启自动保留登录态（伴侣目录：有 `--root` 时是它，否则是用户主目录下的 `.openharness-companion/`）；同时支持 `--cdp-endpoint http://127.0.0.1:9222` 附着已运行的 Chrome（Chrome 136+ 需配合独立 `--user-data-dir`，实测伴侣被停止后原浏览器进程保持存活 `[实测值]`）及 `--extension` 扩展桥接，以及 `--no-browser` 仅启文件槽。
  2. **落盘位置**：实测 `@playwright/mcp@0.0.86` 的 25 个工具里，落盘参数名为 `filename`（覆盖截图、快照、控制台/网络日志导出与求值结果），持久化上下文的下载由 `download.saveAs` 自动落入 `--output-dir`（默认 `<伴侣目录>/browser-outputs`），CDP 模式因 `connectOverCDP(noDefaults: true)` 走浏览器默认下载目录 `[实测值]`。文件能落在哪由官方浏览器服务自己的 `--output-dir` 边界决定，伴侣不再另加约束。
  3. **权限边界**：复用登录态意味着云端智能体以员工身份操作内网网页；2026-12-08 起伴侣不做任何拦截，`browser_run_code_unsafe` 在内的全部浏览器工具可用，范围内的任意本地文件都能被上传（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3）。向非受信用户开放前须先完成三期模块 B。角色技能 `data/presets/default/skills/companion/SKILL.md` 告诉模型这组工具操作的是员工本人的电脑，`companion/README.md` 写明了权限边界。
- **网页端「停止」转发与门户提示**：`gateway/app/routes/proxy.py` 在转发 `POST /u/{user}/api/session/cancel` 时同步经反向 WSS 发送 `stop` 信号并中止在途伴侣 RPC（记录 `companion.web_stop` 审计）；伴侣收到 `stop` 后立即强杀运行中的 MCP 子进程并由监督器自动拉起新进程待命（不触发永久 Panic 断连）；`gateway/app/templates/launching.html` 已补充「先启动本地伴侣并完成配对，再打开工作空间」提示（[[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]）。
- **免装环境分发**：新增 `companion/scripts/package.mjs`（`npm run package`），构建含便携 Node 运行时、离线 `node_modules`、`start-companion.cmd/.sh`、`companion.config.example.json` 与 SHA-256 `manifest.json` 的 Windows / Linux 便携分发包（显式拒绝 macOS）。Windows 代码签名与内网分发渠道仍待上线前确认。
- **10b 验收（2026-12-08，Windows / Docker Desktop `[实测值]`）**：离线 `gateway/` `pytest` `321` 通过、`19` 跳过，`node --test companion/tests/companion.test.mjs` `9` 通过；生产拓扑真机 `gateway/tests/test_layer10_live.py` `4` 通过、`1` 预期失败（PIT-031），`58.49` 秒——云端 DSH 经伴侣驱动本机 Chrome 完成页面导航、DOM 读取与截图落盘，拦截 `browser_run_code_unsafe` 与越界 `filename`，并在 `POST /u/<user>/api/session/cancel` 后将 `stop` 信号送达伴侣并自动恢复在线。真实 Linux 宿主机与 Windows SmartScreen 签名分发仍 `[待实测]`。
- **10b 复审修复（2026-12-08）**：① 浏览器槽位补上「读」的一侧——任何指向本地文件的参数都必须在授权目录内，`browser_file_upload` 的 `paths` 不再能把桌面文件、私钥上传出去，`confirm` 模式也不能放行；`target` 不再被当成写入路径，XPath 选择器不再被误拦；读写 Cookie 与登录状态的工具一律禁用（[[PIT-035-浏览器槽位只检查存到哪里员工电脑任意文件可被上传]]）。② 伴侣没有声明的槽位（员工用 `--no-browser`，或电脑上还是旧版伴侣）在网关侧回「已连接、零工具」，不再让 DSH 连不上十次后放弃、只能重启工作空间；调用该槽位得到「没有启用这项能力」的引导（根因同 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]）。③ `companion/README.md` 写明别在伴侣拉起的 Chrome 窗口里干自己的活：点「停止」会关掉它，随后浏览器服务会被重新拉起。核对：离线 `pytest` `322` 通过、`20` 跳过，`node --test` `10` 通过；真机 `test_layer10_live.py` `5` 通过、`1` 预期失败，`71.39` 秒——授权目录外的文件上传在真实链路上被拦，只开文件功能的伴侣对着 `fs,browser` 两行配置时壳正常连上且文件工具照常可用 `[实测值]`。④ Linux 上用 npm 全局命令启动伴侣静默退出已修：`cli.mjs` 现在经 `realpath` 比较入口，符号链接也算（本机建不了符号链接，直接启动与相对路径两种写法有用例，真实 Linux 上的全局安装仍 `[待实测]`）；跨平台打便携包时不再悄悄不带 Node 运行时，而是报错停下并提示 `--node-bin` 或 `--skip-node`。
**未修的**：网页「停止」没有伴侣回执；`package-lock.json` 未入库。
- **护栏移除与技能文件头（2026-12-08，`gb/06`，Windows / Docker Desktop `[实测值]`）**：上面各条里关于写护栏的描述是当时的历史，现行规则以 §2、§3 开头的条目和 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3 为准。本次改动：① 删除 `companion/src/guard.mjs` 及 `--guard-mode`，伴侣原样转发工具调用；`--root` 改为可选，不传时覆盖本机全部磁盘（本机实测探测到 `C:\ D:\ E:\`，官方 filesystem 服务三个盘全部认）；② 四份 `SKILL.md` 补上 YAML 文件头——此前 DSH 把它们整份忽略，模型从未读到过伴侣说明（[[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]]）；③ 真机用例改为验证「脚本照常落盘、伴侣不再以自己的声音应答、目录外路径仍被官方 filesystem 服务拒绝」。核对：`node --test companion/tests/companion.test.mjs` `10` 通过；离线 `pytest` `321` 通过、`22` 跳过；真机 `test_layer10_live.py` `6` 通过、`1` 预期失败，`84.00` 秒（新增的默认预设沙箱用例见 [[dsh_sandbox_landlock_recheck]]）。没有做的：`scripts/verify_v2_contracts.py` 的 P2-4 探针在本机起不来（提交前的版本同样超时），对它的改动只做到能编译。

## 动手前必读的坑
<!-- kb:pits:start layers="10-companion" -->
- [[PIT-005-DSH握手激活后免Cookie放行]] — DSH 的鉴权由启动握手「激活」，之后不带 Cookie 也放行
- [[PIT-007-patch参数顺序错位]] — `--patch` 放错位置会被当成 Web 子参数，DSH 报未知选项退出
- [[PIT-008-补丁整段替换config]] — `cordis.patch.yml` 对同 `id` 节点是整段替换 `config`，不是深度合并
- [[PIT-014-容器名不被信任与CIDR]] — `docker_network` 模式下 DSH 不信任自己的容器名，`DSH_TRUSTED_HOSTS` 也不支持 CIDR
- [[PIT-015-握手端点不受Host约束]] — 握手端点 `GET /?token=` 不受 Host 白名单约束
- [[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]] — 静态 `dsh-mcp-client` 行不写 `startupTimeoutMs`，DSH 启动会一直等端点应答
- [[PIT-028-补丁独占条目时设置写入覆盖个人行]] — `--patch` 独占某条目的 `config` 后，Settings 写入要么被拒，要么把补丁值写回个人卷
- [[PIT-030-容器化网关的补丁0600致DSH启动EACCES]] — 网关跑在容器里时，渲染出的补丁是 0600，DSH 一启动就 EACCES
- [[PIT-018-docker-py易错点]] — docker-py `7.2.0` 的四个易错点
- [[PIT-027-容器内YAML往返丢js标签]] — 在容器里把补丁 YAML 读一遍再写出来会弄坏 `!!js` 标签
- [[PIT-029-原生界面没有MCP配置入口]] — `dsh-v0.2.2-rc.5` 的原生网页界面没有添加 MCP 服务器的入口
- [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] — 工作空间启动时伴侣不在线，DSH 一个伴侣工具都不登记，过两分半就彻底放弃
- [[PIT-034-MCP子进程起不来或崩掉时伴侣跟着挂或再也调不通]] — MCP 子进程起不来或崩掉时，要么整个伴侣跟着挂，要么再也调不通
- [[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]] — `SKILL.md` 开头没有 YAML 文件头时，DSH 把整份技能忽略，模型永远看不到
- [[PIT-013-Telemetry枚举非法]] — 镜像默认的 `DSH_TELEMETRY_MODE=OFF` 不在 DSH 枚举内
- [[PIT-032-DockerDesktop上容器端口比进程先就绪]] — 在 Docker Desktop 上写真机测试时，容器端口比进程先就绪，内部网络发布不了端口
<!-- kb:pits:end -->

## 关联笔记
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[安全边界与个人卷红线]]
- [[09-二期前置实测与数据弹性底座层]]
- [[11-内置LLM计量与配额治理层]]
- [[99-三期选装模块路由]]
