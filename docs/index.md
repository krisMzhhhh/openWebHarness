---
type: index
updated: 2026-12-05
---

# OpenWebHarness 知识库总地图（L0 导航页，`docs/index.md`）

> **冷启动入口 & L0 封顶约束（永久 <= 100 行）**：先看 [[status]] 确认当前进度（变更记录见 [[log]]），再从下方挑出强相关的 **1~3 篇**核心骨架笔记；海量 `pitfalls/` 与细粒度笔记**严禁逐条堆入本页**，一律通过 **Obsidian CLI**（`scripts/kb.py search` / `obsidian search`）按 `layer`、`tags`、`error_sig` 精准召回。并行分支禁止修改本文件，合入 `main` 时单写者统一刷新。

## 一、核心契约与铁律（`wiki/contracts/`）
- [[DSH协议与代理契约]] — DSH `:3080`、`/favicon.svg` 探活、`?token=` 抓取、原始 `??` Query、HTTP/WS 双 Authority 握手、SSE 保活与 `session/list` 防误杀契约。`gateway/app/proxy/`, `gateway/app/runtime/`
- [[单Worker防阻塞与背压铁律]] — 单 Worker + `uvloop` 架构下 `docker-py`/密码哈希全量 `asyncio.to_thread`、`MAX_BODY_MB=300` 三层对齐及 WS 背压断连清槽规则。`gateway/app/config.py`, `gateway/app/auth/`, `gateway/app/runtime/`, `gateway/app/proxy/`
- [[安全边界与个人卷红线]] — 个人命名卷 `/home/node/.dsh` 零覆写、`DOCKER-USER` 四类出站白名单、`docker-socket-proxy` 禁 `EXEC=1`、模型受限入口、禁 `npx` MCP 与日志脱敏。`deploy/`, `gateway/app/presets/`

## 二、架构决策记录（`wiki/decisions/`）
- [[ADR-001-技术栈选Python与Nginx必选]] — 16 核 Linux 容器 WS 实测压测数据、坚持 Python 3.12 + `uvloop` 不换 TS/Go、Nginx 升级必选及千人级 `auth_request` 后路。`gateway/pyproject.toml`, `deploy/nginx/`
- [[ADR-002-采用前缀路由与双插槽解耦]] — 选用 `/u/<user>/`（及二期 `/t/<role>/`）前缀而非根路径、`AuthProvider` 与 `RuntimeBackend` 双插槽解耦及一/二期硬边界。`gateway/app/auth/base.py`, `gateway/app/runtime/base.py`, `gateway/app/routes/proxy.py`
- [[ADR-003-容器即边界与零改源码审批]] — 去特权加固容器下 `DSH_PERMISSION_MODE` 冲突解法、官方 `--patch cordis.patch.yml` 模型注入及通过原生 `sandboxMode`/`approvalPolicy`/`ctx.approval` 零改源码保留审批。`docker/dsh/`, `gateway/app/presets/injector.py`

## 三、分层开发卡（`wiki/layers/`）
- [[00-编码前十项实测清单]] — 难度 ⭐⭐ | 编码启动前必须逐项收口的 10 个 `[待实测]` 验证项（全量未测）。`scripts/verify_dsh_contract.py`
- [[01-03-底座认证与预设注入层]] — 难度 ⭐~⭐⭐ | 第 1 层配置/SQLite/探针、第 2 层解耦认证（可并行）、第 3 层角色预设注入（可并行）。`gateway/app/{config,db,auth,presets}/`
- [[04-06-调度代理与Nginx接入层]] — 难度 ⭐⭐~⭐⭐⭐⭐ | 第 4 层 Docker 调度（已完成）、第 5 层 `/u/<user>/` 高保真代理（已完成）、第 6 层 Nginx 与主程序装配（已完成，首个可用闭环）。`gateway/app/{runtime,proxy,routes,main.py}`, `deploy/nginx/`, `docker/gateway/`
- [[07-08-回收治理与离线交付层]] — 难度 ⭐⭐⭐ | 第 7 层防误杀 `Reaper` 与最小只读运维视图、第 8 层离线全量镜像、防火墙与断网整包交付。`gateway/app/runtime/{activity,reaper}.py`, `docker/`, `deploy/`, `scripts/`
- [[99-二期演进扩展槽]] — 二期独立扩展清单（企业 SSO、`/t/<role>/` 模板台、老用户卷插件补装、LRU/预热池、gVisor、`auth_request`/K8s），防一期范围蔓延。

## 四、实测踩坑库入口（`wiki/pitfalls/` — 千篇级按需 CLI 召回）
- [[PIT-001-上游已知高危暗坑汇总]] — 6+1 个已核实高危暗坑速查表（`0.0.0.0` 拒绑、`??` 404、WS 401、32MiB 413、HTTPS 403、`NO_PROXY` CIDR）+ 新坑模板。
- **后续海量 `PIT-00X-*.md` 不再逐条列于本页**，统一按需走 Obsidian CLI 检索：
  - 按层与报错查坑：`python scripts/kb.py search "path:wiki/pitfalls [layer:05-proxy] 403" --context --limit 10`
  - 查契约反向影响：`python scripts/kb.py backlinks "wiki/contracts/DSH协议与代理契约.md" --counts`
  - 全库图谱体检：`python scripts/kb.py lint`

## 五、只读原始基线（`raw/`，仅追溯使用，Agent 勿修改）
- [[openWebHarness-v1]] — 完整项目技术方案书（立项基线原文）
- [[openWebHarness-v1-dev-order]] — 分层解耦开发顺序计划（原文）
