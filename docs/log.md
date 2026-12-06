---
type: log
updated: 2026-12-06
---

# OpenWebHarness 知识库变更时间线（`docs/log.md`）

> 只追加（Append-only），每次合并或收尾追加 2~3 行记录。并行特性分支禁止编辑本文件。

---

## 2026-12-04 — Bootstrap：初始化全新仓库与 Obsidian LLM Wiki 骨架
- **动作**：在桌面创建独立仓库 `openWebHarness` 并 `git init -b main`；导入只读原稿 [[openWebHarness-v1]] 与 [[openWebHarness-v1-dev-order]] 至 `docs/raw/`；固化 `AGENTS.md` 与 `.agents/skills/openharness-kb/SKILL.md`（内置单写者防冲突、`sources` 溯源保真、`rg` 检索与双分支写回规则）。
- **编译产出**：首批克制生成 **12 篇**原子笔记（3 篇契约、3 篇 ADR、5 篇开发层卡、1 篇上游暗坑汇总），已全部登记于 [[index]] 并建立 `[[双链]]`；当前处于零业务代码进度，入口见 [[status]]。

## 2026-12-04 — KB 升级：接入官方 Obsidian CLI 与千篇级防膨胀索引架构
- **动作**：新增零依赖统一封装脚本 `scripts/kb.py`，升级 `AGENTS.md`、`.agents/skills/openharness-kb/SKILL.md`、[[index]]、[[PIT-001-上游已知高危暗坑汇总]] 与 `README.md`。
- **关键机制**：确立 **官方 Obsidian CLI 优先**（支持 `path:`/`tag:`/`[prop:val]` 多维检索、`backlinks`/`links` 影响面图谱、`move`/`rename` 防断链重写与 `unresolved`/`orphans`/`deadends` 体检）+ 无界面/CI 只读 `rg` 自动降级；将 [[index]] 永久封顶为 <= 100 行的 L0 总导航页，后续海量 `pitfalls/` 通过 `error_sig`/`layer` Frontmatter 按需召回。

## 2026-12-04 — 规范瘦身：AGENTS.md 与 SKILL.md 去重收口及 .gitignore 白名单化
- **动作**：将 `AGENTS.md` 瘦身为 30 行协作宪章（仅留冷启动 3 文件、5 条编码红线、防断链铁律与 Skill 指针），将全部知识库读写/Frontmatter/体检细则收口至 `.agents/skills/openharness-kb/SKILL.md` 作为唯一真源，并明确 `docs/raw/` 新增文档不自动编译。
- **收尾**：将 `.gitignore` 改为 Obsidian 白名单策略（仅跟踪 `docs/.obsidian/app.json`），并在 [[index]] 补充 [[log]] 引用消除孤立页。

## 2026-12-04 — 前提拍板：确认一期测试规模、模型受限子 Key、自签 HTTPS 与 30 天审计留存
- **决策落盘**：确认测试阶段目标同时在线 `5` 人（`MAX_RUNNING_CONTAINERS=5` `[规划配置值]`）、局域网模型网关采用**受限专用子 Key** `[规划配置值]`、**启用内网自签 HTTPS** `[规划配置值]`、`AuditLog` 留存周期 `30` 天 `[规划配置值]`。
- **同步范围**：已更新 [[status]]、[[安全边界与个人卷红线]]、[[04-06-调度代理与Nginx接入层]] 与 [[07-08-回收治理与离线交付层]]。

## 2026-12-04 — 完成第 0 步：锁定构建 DSH v0.2.2-rc.5 测试镜像并全绿跑通十项契约实测
- **交付与实测**：落盘 `docker/dsh/{versions.env, entrypoint.sh, Dockerfile}` 与零依赖复验脚本 `scripts/verify_dsh_contract.py`，在 Docker `29.8.2`（WSL2 Linux `6.18.58.1`）全 10 项 `PASS`，产出实测报告 [[capacity_and_security]] 并新增 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]。
- **关键收口**：锁定 `cordis.patch.yml` 精确字段、`DSH_BUNDLED_SKILL_DIR` 只读挂载、`docker-socket-proxy` 最小集（`/exec/<id>/start` 返 `403`）、冷启动 `2.8~3.6s` 与峰值内存 `623.7 MiB` `[实测值]`；同步刷新 [[00-编码前十项实测清单]]、[[DSH协议与代理契约]]、[[ADR-003-容器即边界与零改源码审批]] 及 [[status]]，并执行 `kb.py lint` 零断链体检通过。

## 2026-12-05 — 完成第 1 层：配置底座、SQLite 与健康探针，评审修复后合入 `main`
- **交付**：`gateway/` 作为 uv 工作区成员落盘 `config.py`（Pydantic Settings、Cookie 防误配、`MAX_BODY_MB>=300`）、`db/`（SQLAlchemy 2.0 Async + `aiosqlite` WAL，仅 `User` / `Role` / `AuditLog` 三表）、`routes/health.py` 与 `main.py`；`gateway/tests/test_layer1_base.py` 16 项全绿，进度见 [[status]] 与 [[01-03-底座认证与预设注入层]]。
- **评审修复**：`import docker` 由 `routes/` 移入 `gateway/app/runtime/docker_probe.py`（红线二）；`/readyz` 各项检查并发并共用单一截止时间，Docker 探针自带客户端超时且并发调用共享在途探针——Docker 挂死时 40 个并发探针占住的工作线程由 `32` 降为 `1` `[实测值]`；新增不变量见 [[单Worker防阻塞与背压铁律]]。

## 2026-12-05 — 完成第 2/3 层：解耦认证与角色预设注入，合入 main
- **交付**：`AuthProvider` / `LocalDBAuth`（`argon2id` 或 `scrypt`，哈希走 `asyncio.to_thread`，`users.is_disabled` 停用不可登录）、不透明会话与 `same_origin` 403；`PresetInjector` 按 [[capacity_and_security]] 生成只读 `cordis.patch.yml` 与 `ContainerLaunchSpec`。`gateway/` 下 `uv run pytest` 45 项全绿。
- **接力**：[[status]] 转到第 4 层 [[04-06-调度代理与Nginx接入层]]；实现说明见 [[01-03-底座认证与预设注入层]]。

## 2026-12-05 — 完成第 4 层：运行时调度抽象与 `DockerBackend`，合入 main
- **交付**：`gateway/app/runtime/{base.py, token_extractor.py, docker_backend.py}`（`RuntimeBackend` / `StateStore` 抽象、按用户单飞启动、硬配额与加固、受管标签校验、`host_port` / `docker_network` 双模式）与 `create_app(runtime=...)` 探针替换。`gateway/` 下 `uv run pytest` 150 项通过；opt-in 真机联调 4 项通过。
- **实测与踩坑**（2026-12-05，Docker `29.8.2` / Windows）：冷启动 `2.4~4.5` 秒、热唤醒 `2.2~2.5` 秒 `[实测值]`；镜像默认 `DSH_TELEMETRY_MODE=OFF` 不在 DSH 枚举内、`docker_network` 下 DSH 不信任容器名、握手端点不受 Host 约束等见 [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]；两份契约已追加新不变量。
- **体检**：`kb.py lint`（降级模式本地规则）0 断链、0 错误，警告 34 条均为规划中路径；Ubuntu 宿主机上的 `docker_network` 模式仍 `[待实测]`。
- **接力**：[[status]] 转到第 5 层 [[04-06-调度代理与Nginx接入层]]。

## 2026-12-05 — 完成第 5 层：高保真前缀代理 `/u/<user>/`，合入 main
- **交付**：`gateway/app/proxy/{handshake,http_proxy,ws_proxy}.py`（合并握手与 401 单次刷新、原始 query 字节级透传、Location 改写、SSE 事件边界心跳、WS 双向拆连）与 `gateway/app/routes/{portal,proxy}.py`（就绪门控、透明启动）。`gateway/` 下 `uv run pytest` 162 通过、5 跳过；opt-in 真机端到端 `tests/test_proxy_live.py` 通过 `[实测值]`（2026-12-05，Windows）。
- **复审遗留**（未修，见 [[04-06-调度代理与Nginx接入层]]「实现状态」）：上游非 `dsh-auth-*` `Set-Cookie` 可覆盖会话 Cookie；就绪门控每请求 1 次 Docker `inspect` 加 1 次探活、占经网关单请求约 `63%` `[实测值]`（2026-12-05，Windows）；另有 401 重握无冷却等 P3。
- **接力**：[[status]] 转到第 6 层 [[04-06-调度代理与Nginx接入层]]；`kb.py lint` 0 结构错误，21 条警告均为后续层规划路径。
- **归档**：上条的复审遗留已从开发卡抽成独立坑笔记 [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]]，[[04-06-调度代理与Nginx接入层]] 只留指针。

## 2026-12-05 — 完成第 6 层：Nginx 必选接入层、主程序装配与 PIT-004 核心修复
- **交付**：新增 `deploy/nginx/dsh-portal.conf`（TLS、`300m` 对齐、`/u/` 禁尾斜杠与关缓冲、`3600s` WS 超时、`/login` `30r/m` 限流）、`scripts/gen_self_signed_cert.py`、`docker/gateway/Dockerfile` 与 `deploy/docker-compose.dev.yml`（三网隔离 + `docker-socket-proxy` `EXEC=0`）；`gateway/app/main.py` 默认装配 `DockerBackend`/代理层并注册全局异常脱敏处理器，`Settings` 新增 `host_data_dir` DooD 挂载映射。
- **修复与实测**：同步修复 [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]] 两个 P2（阻断上游覆盖门户会话 Cookie、5s 就绪缓存 + 并发冷启动去重）及主要 P3；离线 `pytest` 175 通过、6 跳过 `[实测值]`，真机 `tests/test_proxy_live.py` + `tests/test_layer6_nginx_live.py` 经真实 `nginx:1.27-alpine` HTTPS 全过（含 35 MiB 上传、301 MiB 413、SSE 刷屏强断槽位归零与 `/login` 429）`[实测值]`；`openharness-gateway:dev` 镜像构建与 `uvloop` 自检通过。
- **接力**：[[status]] 与 [[index]] 切换至第 7 层 [[07-08-回收治理与离线交付层]]；`kb.py lint` 0 死链、0 结构错误。

## 2026-12-06 — 完成第 7 层与一期遗留收口，并完成二期/三期立项与知识库增量编译
- **一期收口**：完成第 7 层防误杀 `Reaper`、最小只读运维视图、[[PIT-005-DSH握手激活后免Cookie放行]] 与 [[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]]，并收尾补齐 401 重握冷却、幂等连接单次重试、改密/停用即时吊销活跃会话与容器优雅停机时限（`gateway/` 离线 `pytest` `270` 通过、`11` 跳过 `[实测值]`）；原第 8 层因暂无 Ubuntu 生产机后移入三期模块 B/C。
- **二期/三期立项与编译**：落盘原始基线 [[openWebHarness-v2]]、[[openWebHarness-v2-dev-order]]、[[openWebHarness-v3-roadmap]]（全栈锁定仅支持 Windows 与 Linux，剔除 macOS），按一层一篇增量编译 [[ADR-004-内置LLM计量代理与纯文本预设快照]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 及第 `09`~`13` 层开发卡、刷新 [[99-二期演进扩展槽]] / [[index]] / [[status]]，并通过 `kb.py lint` 全库零死链、零孤立页、零结构错误体检。
