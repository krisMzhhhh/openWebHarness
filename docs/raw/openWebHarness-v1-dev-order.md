# openWebHarness-v1 分层解耦开发顺序计划

> **配套基线**：严格对应 [openWebHarness-v1.md](./openWebHarness-v1.md) 第 3.4 节目标目录结构。  
> **核心原则**：**契约先行 → 底座先行 → 抽象先于实现 → 每一层可独立单测后再进入下一层**，确保全新空仓库从零推进时无循环依赖、无返工、后期替换企业认证或迁移 K8s 零侵入业务代码。

---

## 难易程度评级标准

| 评级 | 含义 | 研发特征 |
| :--- | :--- | :--- |
| ⭐ **简单** | 常规工程配置与模板代码 | 逻辑直白、风险极低，按规范一次写稳即可 |
| ⭐⭐ **中等** | 标准业务模块或配置联调 | 涉及接口契约、异步边界或外部组件配置，需配合单测防小坑 |
| ⭐⭐⭐ **较难** | 并发、状态机、安全隔离或离线构建 | 边界条件多，一旦漏测易引发内存、权限、误杀或断网故障 |
| ⭐⭐⭐⭐ **高难（核心攻坚）** | 协议级流式代理与背压控制 | 全项目风险最高环节，决定原生 DSH 与插件市场体验成败 |

---

## 一、分层依赖与开发顺序总览图

```mermaid
flowchart TB
    S0["第 0 步: 仓库初始化与前置十项实测 (难度: ⭐⭐ 中等)"]
    S1["第 1 层: 配置与数据底座 config / db / health (难度: ⭐ 简单)"]
    S2["第 2 层: 解耦认证层 AuthProvider + LocalDBAuth (难度: ⭐⭐ 中等)"]
    S3["第 3 层: 角色预设层 PresetInjector (难度: ⭐⭐ 中等)"]
    S4["第 4 层: 运行时调度层 RuntimeBackend + DockerBackend (难度: ⭐⭐⭐ 较难)"]
    S5["第 5 层: 高保真前缀代理层 /u/user/ HTTP+SSE+WS (难度: ⭐⭐⭐⭐ 高难攻坚)"]
    S6["第 6 层: 必选接入层 Nginx + 主程序装配联调 (难度: ⭐⭐ 中等)"]
    S7["第 7 层: 防误杀回收与只读运维视图 Reaper + Admin (难度: ⭐⭐⭐ 较难)"]
    S8["第 8 层: 离线镜像、安全边界与断网整包交付 (难度: ⭐⭐⭐ 较难)"]
    P2["二期预留扩展槽: 外部SSO / 模板台 / LRU预热池 / K8s"]

    S0 --> S1
    S1 --> S2
    S1 --> S3
    S1 --> S4
    S3 -->|"仅传递挂载与 patch 配置对象"| S4
    S2 -->|"仅暴露 UserIdentity"| S5
    S4 -->|"仅暴露 RuntimeBackend 异步接口"| S5
    S5 --> S6
    S4 --> S7
    S5 -->|"复用 handshake 与活跃打点"| S7
    S6 --> S8
    S7 --> S8
    S2 -.->|"替换 AuthProvider"| P2
    S4 -.->|"替换 RuntimeBackend"| P2
    S3 -.->|"扩展 template_runner"| P2
```

### 解耦设计 4 条硬规则（编码全程严守）
1. **单向依赖，禁止跨层直调**：`routes/` 与 `proxy/` 绝不 `import docker`、绝不直接查 `User` 表，只调用 `AuthProvider`、`RuntimeBackend`、`PresetInjector` 暴露的方法。
2. **每层可脱离外部环境单测**：第 1~5 层及第 7 层全部支持用内存 SQLite + Fake/Mock 后端跑 `pytest`，无需启动真实 Docker 即可验证全部核心逻辑。
3. **事件循环零阻塞**：`docker-py` 调用与密码哈希统一收口在各自后端内部用 `asyncio.to_thread()` 包装，对外暴露纯 `async def` 接口，上层无需操心线程阻塞问题。
4. **知识随代码闭环回写**：每完成一层开发与单测，同步更新 `docs/status.md` 与 `docs/log.md`；凡出现新契约、新决策或新踩坑，立即沉淀至 `docs/wiki/` 并刷新 `docs/index.md`，确保下一位 Agent 凭最小上下文无缝接力。

---

## 二、逐层开发顺序明细（一期 MVP 完整落地路径）

### 第 0 步：仓库初始化、知识库搭架与编码前十项实测（排雷打底）
- **难易程度**：⭐⭐ **中等**（难点不在写代码，而在摸清目标 Ubuntu 主机的 `bwrap`/Landlock、配置树与内存基线）
- **预估耗时**：1~2 天
- **涉及目录与文件**：
  - 仓库基线：`AGENTS.md`、`.gitattributes`、`.gitignore`（含忽略 `docs/.obsidian/workspace*.json`）、`.env.example`、`Makefile`、`README.md`、`gateway/pyproject.toml`
  - 知识库（Obsidian Vault）：`docs/index.md`、`docs/status.md`、`docs/log.md`、`docs/raw/`（归档原始立项方案与顺序计划）、`docs/wiki/{contracts,layers,decisions,pitfalls}/`
  - 镜像配置：`docker/dsh/versions.env`
  - 契约脚本与实测报告：`scripts/verify_dsh_contract.py`、`docs/wiki/contracts/upstream_contract_notes.md`、`docs/wiki/contracts/capacity_and_security.md`
- **本步做什么**：
  1. 初始化全新 Git 仓库，先配好 `.gitattributes`（强制 LF）防 Windows → Ubuntu 换行坑，并落盘 `AGENTS.md` 与 `docs/`（Obsidian Vault）初始骨架，从 `docs/raw/` 拆出首批核心契约与决策原子页并建好 `docs/index.md`；
  2. 跑完 `openWebHarness-v1.md` 5.1 节的**编码前十项实测清单**（锁定 `--dump-config` 精确字段、`DSH_PERMISSION_MODE` 选型、Skills 挂载二选一机制、`socket-proxy` 最小开关、单容器内存与卷基线、`argon2-cffi` 离线可行性）。
- **过关标准**：Obsidian 打开 `docs/` 双链无断链，`verify_dsh_contract.py` 全项通过，`docs/wiki/contracts/capacity_and_security.md` 落盘，所有 `[待实测]` 项拍板定案。

---

### 第 1 层：配置、持久化底座与健康探针（零业务依赖）
- **难易程度**：⭐ **简单**
- **预估耗时**：0.5~1 天
- **前置依赖**：第 0 步
- **涉及目录与文件**：
  - `gateway/app/config.py`（Pydantic Settings，显式对齐 `MAX_BODY_MB=300`、`COOKIE_SECURE` 与 `ALLOW_INSECURE_COOKIES` 启动自检）
  - `gateway/app/db/database.py`（SQLAlchemy 2.0 Async + `aiosqlite`，开启 SQLite WAL 模式）
  - `gateway/app/db/models.py`（`User`、`Role`、`AuditLog` 三张基础表）
  - `gateway/app/routes/health.py`（`/healthz` 纯进程存活 + `/readyz` 2 秒有界依赖探针）
- **解耦边界**：只负责配置校验与数据访问基础设施，不含任何认证逻辑或容器逻辑；未来切 PostgreSQL 仅改连接串。
- **过关标准**：不配置 `COOKIE_SECURE=true` 且不显式允许不安全 Cookie 时应用拒绝启动；`/healthz` 脱离数据库与 Docker 仍稳定返回 `200`。

---

### 第 2 层：解耦认证授权层（可与第 3 层并行开发）
- **难易程度**：⭐⭐ **中等**（重点防跨站漏洞、账号枚举与主线程哈希阻塞）
- **预估耗时**：2 天
- **前置依赖**：第 1 层
- **涉及目录与文件**：
  - `gateway/app/auth/base.py`（`AuthProvider` 抽象基类、`UserIdentity` 统一模型、`sanitize_user_id` DNS-1123 归一化，上限 59 字符）
  - `gateway/app/auth/local_db.py`（`LocalDBAuth` 实现，`scrypt` / `argon2id` 哈希强制走 `asyncio.to_thread()`；首次启动引导默认管理员）
  - `gateway/app/auth/session.py`（服务端不透明 32 字节随机 Session Cookie、`__Host-` 前缀自适应、`same_origin()` 校验）
  - `gateway/app/templates/login.html`
  - `gateway/tests/test_auth.py`
  - *(二期预留空桩：`gateway/app/auth/proxy_header.py`、`gateway/app/auth/external_sso.py`)*
- **解耦边界**：向上层路由与代理**仅暴露 `AuthProvider` + `UserIdentity(user_id, username, role, is_admin)`**，严禁上层接触密码表或本地库字段。
- **过关标准**：`test_auth.py` 验证登录/登出、错误账号密码统一返回 `401`（防枚举）、跨站 POST/WS 返回 `403`、替换为 Fake `AuthProvider` 后全部上层测试无缝通过。

---

### 第 3 层：角色预设与配置注入层（纯逻辑层，可与第 2 层并行）
- **难易程度**：⭐⭐ **中等**（重点是 `cordis.patch.yml` 结构精确、绝不破坏个人卷）
- **预估耗时**：1.5~2 天
- **前置依赖**：第 0 步（`--dump-config` 字段实测结果）+ 第 1 层
- **涉及目录与文件**：
  - `gateway/app/presets/schemas.py`（角色预设 Pydantic 模型：底座镜像、Skills 路径、HTTP MCP 列表、统一大模型配置、离线插件索引与仓库地址）
  - `gateway/app/presets/manager.py`（读取与校验宿主机 `data/presets/<role>/` 目录）
  - `gateway/app/presets/injector.py`（纯转换器：生成只读 `cordis.patch.yml` 文件及容器只读挂载/环境变量声明对象）
  - `data/presets/default/`（默认岗位示例配置与示例 Skill）
  - `gateway/tests/test_presets.py`
  - *(二期预留空桩：`gateway/app/presets/template_runner.py`)*
- **解耦边界**：**完全不引入 `docker-py`**，只产出标准化的 `ContainerLaunchSpec`（镜像、挂载点、环境变量、patch 文件路径）供第 4 层消费。
- **过关标准**：`test_presets.py` 纯离线单测通过——验证不同角色生成不同 `cordis.patch.yml`、拒绝 `npx stdio` 危险配置、绝不生成任何会覆盖 `/home/node/.dsh` 的写入指令。

---

### 第 4 层：运行时调度抽象与 Docker 后端
- **难易程度**：⭐⭐⭐ **较难**（涉及异步线程池封装、并发启动锁、容器状态机、跨平台双网络模式与日志抓取）
- **预估耗时**：2.5~3 天
- **前置依赖**：第 1 层 + 第 3 层（`ContainerLaunchSpec`）
- **涉及目录与文件**：
  - `gateway/app/runtime/base.py`（`RuntimeBackend` 与 `StateStore` 纯异步抽象接口）
  - `gateway/app/runtime/token_extractor.py`（纯函数：扫描尾部最多 2000 行日志，正则提取最后一条 `dsh web: ...?token=...`）
  - `gateway/app/runtime/docker_backend.py`（`DockerBackend` 实现：全量 `asyncio.to_thread()` + 并发信号量上限 4 + 按用户串行创建锁防重入 + 硬配额 `2g/2核/256 PIDs` + 统一标签 `managed-by=openharness` + 命名卷 `dsh-home-<uid>` + `GET /favicon.svg` 就绪探活 + `host_port`/`docker_network` 双模式）
  - `gateway/tests/test_token_extractor.py`、`gateway/tests/test_docker_backend.py`
  - *(二期预留空桩：`gateway/app/runtime/k8s_backend.py`)*
- **解耦边界**：屏蔽所有 Docker 细节，向上层只提供 `ensure_running()`、`get_endpoint()`、`read_tail_logs()`、`stop()`、`remove()`、`list_managed()`。
- **过关标准**：Mock 单测覆盖并发创建防重入、仅操作受管标签容器、日志多行取最后一条 token；本机 Docker 联调可按不同用户拉起独立容器并探通 `/favicon.svg`。

---

### 第 5 层：高保真前缀透明代理层（全项目核心技术攻坚）
- **难易程度**：⭐⭐⭐⭐ **高难（核心攻坚）**（决定原生 DSH 与插件市场能否 100% 正常工作，且最容易出 401/403/404 白屏和内存泄漏）
- **预估耗时**：3.5~4 天
- **前置依赖**：第 2 层（`UserIdentity` + 会话）+ 第 4 层（`RuntimeBackend` 抽象）
- **涉及目录与文件**：
  - `gateway/app/proxy/handshake.py`（服务端 `/?token=` 免密握手、按 `(user, container_id, authority)` 缓存 `dsh-auth-*`、遇 `401` 自动清缓存重握一次）
  - `gateway/app/proxy/http_proxy.py`（流式 HTTP/SSE 转发：剥离伪造转发头、**按字节原样保留 `plugins/??...` Query**、`/u/<user>/` `Location` 改写、SSE `read=None` + 64 块有界队列 + 每 15 秒 `: keepalive\n\n`、客户端断连静默 `499`）
  - `gateway/app/proxy/ws_proxy.py`（双向 WS 代理：使用容器拨号地址单独握手、不转发浏览器 `Origin`、`16 MiB` 单帧上限、每用户 `32` 并发上限、有界背压与 `FIRST_COMPLETED` 断连立即取消对端并原子释放槽位）
  - `gateway/app/routes/portal.py`（`/` 门户、`/login`、`/logout`、`/api/me/container/*` 状态轮询与重启）
  - `gateway/app/routes/proxy.py`（`/u/{user}` 308 补斜杠 + `/u/{user}/{path:path}` HTTP & WS 路由，强校验 `session.user == path.user` 防越权）
  - `gateway/app/templates/launching.html`、`gateway/app/templates/error.html`
  - `gateway/tests/test_proxy.py`
- **解耦边界**：完全通过 `AuthProvider` 与 `RuntimeBackend` 工作，对底层数据库和容器引擎零耦合。
- **过关标准**：`test_proxy.py` 全绿（重点测 `??` Query、`Location` 改写、双 Authority 握手、SSE 保活、WS 断连槽位归零）；本机直连网关即可免密进入原生 DSH 界面对话与使用终端。

---

### 第 6 层：必选接入层 Nginx 与主程序装配（跑通首个完整可用闭环）
- **难易程度**：⭐⭐ **中等**（难点在 HTTPS 协议头、大上传缓冲与 WS/SSE 参数对齐）
- **预估耗时**：1~1.5 天
- **前置依赖**：第 1~5 层
- **涉及目录与文件**：
  - `gateway/app/main.py`（依赖注入总装配工厂 `create_app()`、生命周期管理、异常脱敏处理器）
  - `deploy/nginx/dsh-portal.conf`（内网 HTTPS 自签配置、`client_max_body_size 300m`、WS `proxy_read_timeout 3600s`、SSE `proxy_buffering off`、`/login` 30 次/分限流、透传 `X-Forwarded-Proto` 与 `Host`）
  - `deploy/docker-compose.dev.yml`（本地开发联调编排）
- **解耦边界**：TLS 加解密、上传缓冲与入口限流完全剥离在 Nginx 层；`main.py` 只做胶水装配，不含业务逻辑。
- **过关标准**：**一期首个可用里程碑达成**——经 Nginx HTTPS 访问 `/u/<user>/` 原生 DSH 全功能无 `403`/`404`；实测 `> 32 MiB` 上传不被网关 `413` 截断；容器高速刷屏时强关网页，网关内存平稳回落。

---

### 第 7 层：防误杀回收治理与最小只读运维视图
- **难易程度**：⭐⭐⭐ **较难**（重点在并发状态锁、Fail-Closed 探测与网关重启防僵尸对账）
- **预估耗时**：2.5~3 天
- **前置依赖**：第 4 层（`RuntimeBackend`）+ 第 5 层（`handshake.py` + 活跃打点）
- **涉及目录与文件**：
  - `gateway/app/runtime/activity.py`（HTTP/WS 双向活跃时钟 + `POST /api/session/list` 5 秒超时 Fail-Closed 探测，注意携带 `args: {"_request": {}}`）
  - `gateway/app/runtime/reaper.py`（后台 60 秒巡检协程：空闲超 30 分钟且探测空闲 → `stop` 保卷；停机超 24 小时 → `rm` 保卷；网关启动自动扫描 `managed-by=openharness` 标签容器完成对账）
  - `gateway/app/routes/admin.py`（基础用户/角色管理 API + 最小只读运维接口：在线/休眠容器、活跃时间、跳过次数、审计记录）
  - `gateway/app/templates/admin_readonly.html`
  - `gateway/tests/test_reaper.py`
- **解耦边界**：`Reaper` 仅操作 `RuntimeBackend` 抽象与 `StateStore`，不侵入代理转发热路径。
- **过关标准**：`test_reaper.py` 覆盖“探测超时不休眠”“探测 `running: true` 不休眠”“空闲自动 `stop`”“停机超期 `rm` 保卷”“重启对账零僵尸”；实机验证提交长任务后关网页不被误杀。

---

### 第 8 层：离线全量镜像、安全边界与纯局域网交付封箱
- **难易程度**：⭐⭐⭐ **较难**（难点在离线依赖完整度、Verdaccio 传递依赖打包与 Ubuntu 防火墙联调）
- **预估耗时**：3~4 天
- **前置依赖**：第 6 层 + 第 7 层
- **涉及目录与文件**：
  - 镜像构建：`docker/dsh/Dockerfile`、`docker/dsh/entrypoint.sh`、`docker/gateway/Dockerfile`、`scripts/build_dsh_image.sh`
  - 局域网编排与安全：`deploy/docker-compose.lan.yml`（集成 `nginx` + `gateway` + `docker-socket-proxy`（禁 `EXEC=1`）+ `verdaccio`）、`deploy/firewall/docker-user-egress.sh`（出站仅放行模型网关/Verdaccio/MCP/DNS）
  - 离线插件市场：`deploy/verdaccio/config.yaml`、`deploy/verdaccio/index.json.example`
  - 整包导入导出与手册：`scripts/export_offline_bundle.sh`、`scripts/import_offline_bundle.sh`、`docs/guides/offline_lan_deploy.md`、`docs/guides/auth_and_k8s_migration.md`
- **解耦边界**：生产安全边界与离线分发全部落在镜像与 `deploy/` 编排层，不向网关业务代码硬编码任何生产内网 IP 或特定操作系统命令。
- **过关标准**：在**完全断网的 Ubuntu 测试机**上一键导入 5 个镜像拉起全套服务；容器内实测无法扫描白名单外内网 IP；全链路演练登录 → 调内网模型 → 调 HTTP MCP → 离线装插件 → 重启容器插件仍保留。

---

## 三、开发顺序速查总表

| 顺序 | 层次 / 模块 | 难易程度 | 预估工期 | 可并行项 | 核心风险 / 防坑点 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **第 0 步** | 仓库初始化与前置十项实测 | ⭐⭐ 中等 | 1~2 天 | — | 必须先实测 `bwrap`/Landlock、`--dump-config` 与单容器内存，不猜契约 |
| **第 1 层** | 配置、SQLite 底座与健康探针 | ⭐ 简单 | 0.5~1 天 | — | `MAX_BODY_MB=300` 对齐 Nginx；`COOKIE_SECURE` 启动防误配 |
| **第 2 层** | 解耦认证授权层（`AuthProvider`） | ⭐⭐ 中等 | 2 天 | 可与第 3 层并行 | 密码哈希必须 `to_thread`；`same_origin()` 防 CSWSH；防用户名枚举 |
| **第 3 层** | 角色预设与配置注入层（`PresetInjector`） | ⭐⭐ 中等 | 1.5~2 天 | 可与第 2 层并行 | 用官方 `--patch cordis.patch.yml`；严禁覆写个人卷；禁用 `npx` MCP |
| **第 4 层** | 运行时调度层（`RuntimeBackend`） | ⭐⭐⭐ 较难 | 2.5~3 天 | — | 全量 `docker-py` 进 `to_thread`；按用户加创建锁；探活走 `/favicon.svg` |
| **第 5 层** | 高保真前缀透明代理层（`/u/<user>/`） | ⭐⭐⭐⭐ 高难 | 3.5~4 天 | — | 保留 `??` 原始 Query；HTTP/WS 双 Authority 握手；WS 背压与断连清槽 |
| **第 6 层** | 必选接入层 Nginx + 总装配联调 | ⭐⭐ 中等 | 1~1.5 天 | — | 必传 `X-Forwarded-Proto` 防 API 403；SSE 关缓冲；上传 300m 对齐 |
| **第 7 层** | 防误杀回收治理与最小运维视图 | ⭐⭐⭐ 较难 | 2.5~3 天 | — | 休眠前必调 `POST /api/session/list`（Fail-Closed）；重启标签对账 |
| **第 8 层** | 离线镜像、安全边界与断网整包交付 | ⭐⭐⭐ 较难 | 3~4 天 | — | `socket-proxy` 禁 `EXEC=1`；`DOCKER-USER` 出站白名单；Verdaccio 传递依赖 |

---

## 四、二期演进开发顺序（一期在局域网跑稳后按需插入）

由于一期已把全部扩展插槽解耦到位，二期各模块**互相独立，可按业务优先级任意挑选落地**：

| 二期模块 | 对应预留目录 / 文件 | 难易程度 | 对一期代码改动量 |
| :--- | :--- | :---: | :--- |
| **企业外部认证对接（SSO / JWT / Header）** | `gateway/app/auth/{proxy_header.py, external_sso.py}` | ⭐ 简单 | 几乎为零（实现 `AuthProvider` 并切环境变量） |
| **管理员模板容器 `/t/<role>/` 与纯净快照回滚** | `gateway/app/presets/template_runner.py` + `routes/proxy.py` | ⭐⭐⭐ 较难 | 小（复用现有代理层与 `RuntimeBackend`，不经 `docker exec`） |
| **满载 LRU 驱逐 + 轻量级容器预热池** | `gateway/app/runtime/{reaper.py, docker_backend.py}` | ⭐⭐⭐ 较难 | 小（在调度与回收模块内增量扩展） |
| **多角色底座变体镜像 & gVisor 内核沙箱** | `docker/dsh-variants/` + `deploy/docker-compose.lan.yml` | ⭐⭐ 中等 | 零业务代码改动（仅镜像与运行时参数配置） |
| **千人级 Nginx `auth_request` 数据面下沉 / K8s 迁移** | `deploy/nginx/` + `gateway/app/runtime/k8s_backend.py` + `deploy/k8s/` | ⭐⭐⭐⭐ 高难 | 中（替换 `RuntimeBackend` 与切换 Redis `StateStore`） |
