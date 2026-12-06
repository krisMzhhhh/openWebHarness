---
type: index
updated: 2026-12-06
---

# OpenWebHarness 知识库总地图（L0 导航页，`docs/index.md`）

> **冷启动入口 & L0 封顶约束（永久 <= 100 行）**：先看 [[status]] 确认当前进度（变更记录见 [[log]]），再从下方挑出强相关的 **1~3 篇**核心骨架笔记；海量 `pitfalls/` 与细粒度笔记**严禁逐条堆入本页**，一律通过 **Obsidian CLI**（`scripts/kb.py search` / `obsidian search`）按 `layer`、`tags`、`error_sig` 精准召回。并行分支禁止修改本文件，合入 `main` 时单写者统一刷新。

## 一、核心契约与铁律（`wiki/contracts/`）
- [[DSH协议与代理契约]] — DSH `:3080`、`/favicon.svg` 探活、`?token=` 抓取、原始 `??` Query、HTTP/WS 双 Authority 握手、SSE 保活与 `session/list` 防误杀契约。`gateway/app/proxy/`, `gateway/app/runtime/`
- [[单Worker防阻塞与背压铁律]] — 单 Worker + `uvloop` 架构下 `docker-py`/密码哈希全量 `asyncio.to_thread`、`MAX_BODY_MB=300` 三层对齐及 WS 背压断连清槽规则。`gateway/app/config.py`, `gateway/app/auth/`, `gateway/app/runtime/`, `gateway/app/proxy/`
- [[安全边界与个人卷红线]] — 个人命名卷 `/home/node/.dsh` 零覆写、`docker-socket-proxy` 禁 `EXEC=1`、模型受限入口、禁 `npx` MCP、日志脱敏及三期多租户网络隔离硬闸门。`deploy/`, `gateway/app/presets/`

## 二、架构决策记录（`wiki/decisions/`）
- [[ADR-001-技术栈选Python与Nginx必选]] — 16 核 Linux 容器 WS 实测压测数据、坚持 Python 3.12 + `uvloop` 不换 TS/Go、Nginx 升级必选及千人级 `auth_request` 后路。`gateway/pyproject.toml`, `deploy/nginx/`
- [[ADR-002-采用前缀路由与双插槽解耦]] — 选用 `/u/<user>/`（及二期 `/t/<role>/`）前缀而非根路径、`AuthProvider` 与 `RuntimeBackend` 双插槽解耦。`gateway/app/auth/base.py`, `gateway/app/runtime/base.py`, `gateway/app/routes/proxy.py`
- [[ADR-003-容器即边界与零改源码审批]] — 去特权加固容器下 `DSH_PERMISSION_MODE` 冲突解法、官方 `--patch cordis.patch.yml` 模型注入及零改源码保留审批。`docker/dsh/`, `gateway/app/presets/injector.py`
- [[ADR-004-内置LLM计量代理与纯文本预设快照]] — 网关内存虚拟子 Token 旁路只读流尾 `usage`（轮换一期旧 Key）+ 剥离在线装包采用几十 KB 纯文本快照与启动期 MCP 合并。`gateway/app/presets/`, `docker/dsh/entrypoint.sh`
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] — 仅支持 Windows/Linux，放弃未内置/仅 macOS 的专属插件，客户端托管标准开源 `server-filesystem` 与 `@playwright/mcp` 经反向 WSS 转网关 `streamable-http`（双校验源容器 IP + 随机令牌）。`deploy/nginx/`, `gateway/app/runtime/`

## 三、分层开发卡（`wiki/layers/`）
- [[00-编码前十项实测清单]] — 一期前置 10 项验证（已全量收口 `[实测值]`）。`scripts/verify_dsh_contract.py`
- [[01-03-底座认证与预设注入层]] — 第 1 层配置/SQLite/探针、第 2 层解耦认证、第 3 层角色预设注入（已完成）。`gateway/app/{config,db,auth,presets}/`
- [[04-06-调度代理与Nginx接入层]] — 第 4 层 Docker 调度、第 5 层 `/u/<user>/` 高保真代理、第 6 层 Nginx 与主程序装配（已完成）。`gateway/app/{runtime,proxy,routes,main.py}`, `deploy/nginx/`
- [[07-08-回收治理与离线交付层]] — 第 7 层防误杀 `Reaper` 与最小只读运维视图（已完成）；原第 8 层后移至三期模块 B/C。`gateway/app/runtime/{activity,reaper}.py`, `gateway/app/routes/admin.py`
- [[09-二期前置实测与数据弹性底座层]] — 难度 ⭐⭐ | 二期编码前六项探针 + 第 9 层 SQLite 迁移、`container_runs` 时长、Fail-Closed LRU 腾位与个人 MCP 合并。`gateway/app/db/`, `gateway/app/runtime/`, `docker/dsh/entrypoint.sh`
- [[10-本地伴侣反向WSS与标准MCP层]] — 难度 ⭐⭐⭐~⭐⭐⭐⭐ | 二期亮点前置：10a 反向 WSS + 本地文件生成、10b Playwright 本机浏览器与便携包（仅 Win/Linux）。`deploy/nginx/dsh-portal.conf`
- [[11-内置LLM计量与配额治理层]] — 难度 ⭐⭐⭐ | 第 11 层 `/internal/llm/v1` 流式旁路记账、日/月角色与个人配额拦截及重启优雅排水。`gateway/app/main.py`
- [[12-门户焕新与统一管理后台层]] — 难度 ⭐⭐⭐ | 第 12 层零构建现代 UI（门户三页美化 + 容器面板 / Token 多维筛选倒序面板 / 账号与纯文本预设发版）。`gateway/app/routes/{portal,admin}.py`
- [[13-受控运维面板与模板工作台层]] — 难度 ⭐⭐⭐~⭐⭐⭐⭐ | 13a 脱敏日志、重置覆盖、磁盘水位、停机删壳校验清卷与探针后可选紧急终端；13b `/t/<role>/` 模板台。`gateway/app/presets/template_runner.py`
- [[99-二期演进扩展槽]] — 三期六大选装模块总路由（伴侣单包开关与桌面驱动拆包、Ubuntu 防火墙与横向隔离收口、Verdaccio 插件生态、企业 SSO、变体镜像/gVisor、千人级扩容）。

## 四、实测踩坑库入口（`wiki/pitfalls/` — 千篇级按需 CLI 召回）
- [[PIT-001-上游已知高危暗坑汇总]] — 6+1 个已核实高危暗坑速查表（`0.0.0.0` 拒绑、`??` 404、WS 401、32MiB 413、HTTPS 403、`NO_PROXY` CIDR）+ 新坑模板。
- **后续海量 `PIT-00X-*.md` 不再逐条列于本页**，统一按需走 Obsidian CLI 检索：
  - 按层与报错查坑：`python scripts/kb.py search "path:wiki/pitfalls [layer:05-proxy] 403" --context --limit 10`
  - 查契约反向影响：`python scripts/kb.py backlinks "wiki/contracts/DSH协议与代理契约.md" --counts`
  - 全库图谱体检：`python scripts/kb.py lint`

## 五、只读原始基线（`raw/`，仅追溯使用，Agent 勿擅改）
- [[openWebHarness-v1]] / [[openWebHarness-v1-dev-order]] — 一期立项技术方案书与开发顺序基线
- [[openWebHarness-v2]] / [[openWebHarness-v2-dev-order]] — 二期功能架构基线与第 9~13 层开发顺序计划
- [[openWebHarness-v3-roadmap]] — 三期六大选装模块演进蓝图
