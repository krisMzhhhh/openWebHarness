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
  - deploy/docker-compose.dev.yml
  - gateway/app/presets/schemas.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/auth/session.py
  - docker/dsh/entrypoint.sh
updated: 2026-12-06
---

# 第 10 层：本地伴侣反向 WSS 与标准开源 MCP 桥接（仅 Windows / Linux）

> 作为二期头号核心亮点前置交付，拆为 **10a（桥接内核 + 本地文件生成）** 与 **10b（本机 Playwright 浏览器 + 便携打包）** 两小步闭环，预估工期 `5~6` 天 `[预估区间]`。

## 1. 边界与前置铁律
- **操作系统边界**：服务端与本地伴侣客户端**仅支持 Windows 与 Linux**，不含任何 macOS 代码或构建目标。
- **开放范围**：横向隔离在三期模块 B 才落地，所以本层交付后伴侣先只对受信试点用户开放，向全员开放以模块 B 为前置（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- **零插件入侵、零重复造轮子**：不向容器安装任何额外 DSH 插件，客户端不自行编写文件读写或浏览器控制底层逻辑，100% 原装托管官方开源 `@modelcontextprotocol/server-filesystem` 与 `@playwright/mcp`（依据见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- **运行模式前提**：内部端点只在 `RUNTIME_NETWORK_MODE=docker_network` 下提供——容器与网关同处 `openharness` 网络，网关才能按源 IP 认容器。`host_port` 模式是一期裸机开发的默认值 `[实测值]`，该模式下伴侣不可用，网关启动时要明确报出；本层的开发与测试都在 `deploy/docker-compose.dev.yml` 的 `docker_network` 编排下做。
- **内部路由豁免同源校验**：网关现在对不带 `Origin` 与 `Referer` 的写请求一律回 `403` `[实测值]`，容器发出的请求没有这两个头；`/internal/` 下的路由要显式豁免，安全由令牌加源 IP 校验承担。
- **Nginx WebSocket 升级补齐**：现有 `deploy/nginx/dsh-portal.conf` 仅 `location /u/` 配置了 `Upgrade` 与 `3600s` 超时（`location /` 为 `Connection ""` 与 `150s` `[实测值]`），必须新增 `location /api/companion/ws`（及第 13b 层 `location /t/`）开启 WS 升级头与 `3600s` 长超时 `[规划配置值]`。

## 2. 子阶段 10a：反向 WSS 桥接内核与本地文件生成（约 `2.5~3` 天 `[预估区间]`）
- **规划新增路径**：`gateway/app/companion/`（配对鉴权、WSS 会话表、`streamable-http` 适配器）与顶层 `companion/`（极薄客户端转发壳）。
- **网关侧核心逻辑**：
  1. 员工登录后签发/刷新配对令牌（持久化哈希至 `companion_devices`），客户端主动外呼连接 `WSS /api/companion/ws`（单活绑定、心跳保活、断连清槽）；
  2. 暴露内部端点 `/internal/mcp/companion/{user_id}/{slot}`，**强制同时校验每容器令牌与请求源 IP == `DockerBackend` 当前记录的该用户容器 IP**；令牌由网关密钥派生，网关重启后不换壳也有效（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）；伴侣未在线时返回可读引导说明，不中断对话——探针原型上已实测：工具结果为 `Error: 本地伴侣未连接：…`（`isError: true`），本轮对话照常结束 `[实测值]`（2026-12-06，P2-4）；
  3. `DockerBackend` 向容器注入每用户独立的派生令牌（环境变量）；伴侣地址与 MCP 条目由网关按用户渲染成 `insert` 静态 `dsh-mcp-client` 行，补丁里用 `!!js` 表达式从环境变量取令牌，不在 `entrypoint.sh` 里合并 `[实测值]`（2026-12-06，P2-6；见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2）。每条静态行都要带 `startupTimeoutMs`（规划 `4000` `[规划配置值]`），网关端点对未配对的用户要立刻拒绝，否则会拖住容器启动（[[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]）。
- **客户端与写文件护栏**：托管 `server-filesystem` 锁死员工授权目录；对 `.bat`/`.cmd`/`.exe`/`.ps1`/`.sh` 等可执行或脚本扩展名写入强制默认拦截或弹窗人工确认，并支持全局快捷键一键急停（Panic Stop）。护栏覆盖所有会在磁盘上产生或改变文件的工具——`move_file` 的目标路径、`edit_file`、浏览器下载都算，按规范化后的最终路径判定（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。

## 3. 子阶段 10b：本机 Playwright 浏览器自动化与离线便携包（约 `2.5~3` 天 `[预估区间]`）
- **浏览器托管**：在伴侣壳增挂 `@playwright/mcp`（Windows 默认 `--browser msedge` 或 `chrome` 复用本机已有浏览器，免打包数百 MB 内核）。需在角色 `SKILL.md` 与门户说明中注明：默认拉起独立干净 Profile，不自动继承日常浏览器内网 SSO 登录态 `[待实测]`。
- **免装环境分发**：构建内置固定版本便携 Node 运行时与离线 `node_modules` 的 Windows / Linux 便携分发包（企业内网大规模分发时需配套自签 CA 信任与 Windows 代码签名评估）。
- **签名与分发待确认**：Windows 上未签名的可执行文件会被 SmartScreen 拦截。动手 10b 前先确认有没有代码签名证书和软件分发渠道；没有的话，首发范围就限定在能自行放行的试点用户，并把这件事算进排期。
- **过关标准**：云端 DSH 成功在员工授权目录生成文件并驱动本机浏览器执行网页操作；跨容器伪造请求返 `403`；网关重启后未换壳的容器仍能调通伴侣；按下急停键即时终止本地子进程任务。

## 动手前必读的坑
<!-- kb:pits:start layers="10-companion" -->
- [[PIT-005-DSH握手激活后免Cookie放行]] — DSH 的鉴权由启动握手「激活」，之后不带 Cookie 也放行
- [[PIT-007-patch参数顺序错位]] — `--patch` 放错位置会被当成 Web 子参数，DSH 报未知选项退出
- [[PIT-008-补丁整段替换config]] — `cordis.patch.yml` 对同 `id` 节点是整段替换 `config`，不是深度合并
- [[PIT-014-容器名不被信任与CIDR]] — `docker_network` 模式下 DSH 不信任自己的容器名，`DSH_TRUSTED_HOSTS` 也不支持 CIDR
- [[PIT-015-握手端点不受Host约束]] — 握手端点 `GET /?token=` 不受 Host 白名单约束
- [[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]] — 静态 `dsh-mcp-client` 行不写 `startupTimeoutMs`，DSH 启动会一直等端点应答
- [[PIT-028-补丁独占条目时设置写入覆盖个人行]] — `--patch` 独占某条目的 `config` 后，Settings 写入要么被拒，要么把补丁值写回个人卷
- [[PIT-018-docker-py易错点]] — docker-py `7.2.0` 的四个易错点
- [[PIT-027-容器内YAML往返丢js标签]] — 在容器里把补丁 YAML 读一遍再写出来会弄坏 `!!js` 标签
- [[PIT-029-原生界面没有MCP配置入口]] — `dsh-v0.2.2-rc.5` 的原生网页界面没有添加 MCP 服务器的入口
- [[PIT-013-Telemetry枚举非法]] — 镜像默认的 `DSH_TELEMETRY_MODE=OFF` 不在 DSH 枚举内
<!-- kb:pits:end -->

## 关联笔记
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[安全边界与个人卷红线]]
- [[09-二期前置实测与数据弹性底座层]]
- [[11-内置LLM计量与配额治理层]]
- [[99-三期选装模块路由]]
