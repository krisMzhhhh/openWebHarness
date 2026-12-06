# OpenWebHarness 二期分层解耦开发顺序与验收标准（v2）

> **配套架构原稿**：`docs/raw/openWebHarness-v2.md`
> **三期演进原稿**：`docs/raw/openWebHarness-v3-roadmap.md`
> **平台范围**：全栈仅支持 **Windows 与 Linux**（不含任何 macOS 分支）。
> **分层原则**：延续一期（第 0~7 层）编号体系，二期从 **二期第 0 步（六项探针）** 与 **第 9~13 层** 展开；严守单向依赖（`routes/` 与 `proxy/` 禁 `import docker`、禁直查 `User` 表）、全量阻塞调用包裹 `asyncio.to_thread()`、`docker-socket-proxy` 锁死 `EXEC=0`。
> **修订记录**：2026-12-06 随 `docs/raw/openWebHarness-v2.md` 同步修订——令牌改为网关密钥派生、排水窗口改为 uvicorn 超时参数、补上内部端点三个前提、补丁合成不得经不认识 `!!js` 标签的解析器、插件源字段改为可选。

---

## 一、二期第 0 步：编码前六项增量契约探针（预估 1 天 `[预估区间]`）

> 正式编写第 9~13 层业务代码前，编写并运行二期契约复验脚本（如 `scripts/verify_v2_contracts.py`），在锁定镜像 `openharness-dsh:dsh-v0.2.2-rc.5` 上逐项收口以下 `[待实测]` 项：

| 编号 | 探针项 | 验证内容与收口标准 | 当前状态 |
| :---: | :--- | :--- | :---: |
| **P2-1** | **个人卷 MCP 与 `--patch` 叠加优先级** | 在容器 UI 保存一条自定义 MCP 后重启，核实个人卷落盘路径及与 `--patch` 的覆盖顺序，据此决定个人 MCP 与平台补丁的合成位置（网关侧按用户渲染，或 `entrypoint.sh` 合并）。 | `[待实测]` |
| **P2-2** | **`/api/remote.mux` 终端控制器协议包络** | 探测 `dsh-api-terminal-controller` 建立/读写/关闭 PTY 的精确消息格式与会话归属约束，据此拍板第 13a 层紧急排障终端纳入或舍弃。 | `[待实测]` |
| **P2-3** | **宿主机与个人卷空间非阻塞采集** | 测试 `docker-socket-proxy` 现有白名单下 `GET /volumes/<name>`（含 `?size=true`）与网关 `/data` `statvfs` 表现，锁定低开销定时采集方案。 | `[待实测]` |
| **P2-4** | **本地伴侣反向 WSS → 标准 MCP 全链路** | 镜像插件盘点已于 2026-12-06 收口 `[实测值]`（改走 `dsh-mcp-manager` `streamable-http`）；本项实测容器调网关内部 MCP 端点经反向 WS 调通本地 `server-filesystem` / `@playwright/mcp` 闭环。 | 部分 `[实测值]` / 全链路 `[待实测]` |
| **P2-5** | **内置 LLM 计量流尾 `usage` 与 `429` 展示** | 将 `llm-pi-ai` 的 `baseURL` 指向网关本地测试桩，核实流式/非流式 `usage` 字段透传无损，以及返回 `429` 中文配额超限包络时 DSH 前端的提示效果。 | `[待实测]` |
| **P2-6** | **每用户动态配置合成补丁** | 验证容器拿到每用户独立的伴侣地址与派生令牌后，补丁里有对应的 MCP 条目且 DSH 启动全绿；若由 `entrypoint.sh` 合并，还须验证合并后的 `!!js` 标签原样保留。 | `[待实测]` |

---

## 二、二期逐层交付拆解（第 9~13 层）

### 第 9 层：数据迁移底座、运行时长、满载 LRU 腾位与预设无损合并
- **难易程度**：⭐⭐ 中等 | **预估工期**：`1.5~2` 天 `[预估区间]`
- **核心模块**：
  - `gateway/app/db/migrations.py`：基于 `PRAGMA user_version` 的幂等 SQLite 迁移器，创建二期新增表而不破坏一期已有 `openharness.db`；
  - `gateway/app/runtime/{duration.py, docker_backend.py, reaper.py}`：
    - 记录 `container_runs` 启停区间（含网关重启 `reconcile` 补齐），对外提供每用户「本次连续运行时长」与「历史累计时长」查询接口；
    - 满载 `MAX_RUNNING_CONTAINERS` 时触发 **LRU 安全腾位**：按最近活跃时间从早到晚筛选 `in_flight == 0` 且 `POST /api/session/list` 明确返回无运行任务（Fail-Closed）的容器执行 `stop`，**在存在安全可腾位容器时消除人满 `503`**（全员真忙时仍诚实返回 `503`）；
    - 容器标签写入 `openharness.preset_hash`，`_is_stale()` 发现预设变更即在唤醒时删旧壳换新壳（保个人卷）；
  - 补丁合成（`gateway/app/presets/injector.py`，必要时含 `docker/dsh/entrypoint.sh`）：按 P2-1 / P2-6 实测结论，把平台公共 MCP、员工个人自建 MCP 与每用户伴侣 MCP 合成进同一份补丁——优先在网关侧按用户渲染，不在容器里解析 YAML；确需容器内合并时须保证 `!!js` 标签原样保留。
- **过关标准**：旧库平滑升级不丢用户；满载第 `N+1` 人登录自动休眠空闲最久容器并成功拉起，若有后台任务则绝不误杀；员工自建个人 Skill 与个人 HTTP MCP 在角色预设更新重启后完整保留。

---

### 第 10 层【核心亮点前置】：本地伴侣反向 WSS 标准 MCP 桥接（10a 文件 + 10b 浏览器）
- **难易程度**：⭐⭐⭐~⭐⭐⭐⭐ 较难 | **预估工期**：`5~6` 天 `[预估区间]`（拆为 10a 与 10b 两小步，仅支持 Windows / Linux）
- **子阶段 10a · 反向 WSS 桥接内核与本地目录文件生成（约 `2.5~3` 天 `[预估区间]`）**：
  - `deploy/nginx/dsh-portal.conf`：新增 `location /api/companion/ws` 与 `location /t/`，开启 WebSocket `Upgrade` 与 `3600s` 超时 `[规划配置值]`；
  - `gateway/app/companion/`：配对令牌签发/吊销、反向 WSS 会话注册表、内部 `streamable-http` 端点 `/internal/mcp/companion/{user_id}/{slot}`（强制双重校验**每容器令牌 + 请求源 IP 匹配目标用户当前容器 IP**；令牌由网关密钥派生，网关重启后不换壳也有效；伴侣离线时返回友好引导文案）；
  - `gateway/app/config.py`、`gateway/app/main.py`：内部端点的三个前提——仅在 `RUNTIME_NETWORK_MODE=docker_network` 下提供（`host_port` 是裸机开发的默认值 `[实测值]`，该模式下明确报出不可用）、新增容器内可达的网关地址配置（不是浏览器用的 `PUBLIC_ORIGIN`）、`/internal/` 路由从同源校验中豁免（现对缺 `Origin`/`Referer` 的写请求一律回 `403` `[实测值]`）；
  - `companion/`（Windows / Linux 极薄伴侣壳）：连接保活、断线重连、全局快捷键一键急停（Panic Stop）、托管官方 `@modelcontextprotocol/server-filesystem`（锁死授权目录 + 拦截/弹窗确认 `.bat`/`.exe`/`.sh`/`.ps1` 等高危可执行扩展名写入；护栏覆盖 `move_file` 目标路径、`edit_file` 与浏览器下载等所有落盘工具，按最终路径判定）。
- **子阶段 10b · 本机 Playwright 浏览器自动化与离线便携打包（约 `2.5~3` 天 `[预估区间]`）**：
  - 在伴侣壳增挂官方开源 `@playwright/mcp`（Windows 默认 `--browser msedge` 或 `chrome` 复用系统浏览器；文档与 UI 明确说明默认独立 Profile 登录态行为）；
  - 角色预设补充伴侣使用指导 `SKILL.md`；提供内置便携 Node 运行时与离线 `node_modules` 的 Windows / Linux 免装环境分发包构建脚本（注：Windows 企业内网分发需评估内网自签 CA 信任与代码签名策略；动手前先确认有无代码签名证书与分发渠道，未签名的可执行文件会被 SmartScreen 拦截）。
- **过关标准**：员工在门户配对启动伴侣后，云端 DSH 可在员工指定本地目录生成报告文件、调起员工本机浏览器完成网页操作；容器 A 伪造请求调容器 B 伴侣接口返回 `403`；网关重启后，未换壳的容器仍能调通伴侣；按下本地急停键立即切断执行。

---

### 第 11 层：网关内置 LLM 流式计量转发、配额拦截与优雅排水
- **难易程度**：⭐⭐⭐ 较难 | **预估工期**：`3~4` 天 `[预估区间]`
- **核心模块**：
  - `gateway/app/llm_proxy/`：
    - 虚拟子 Token 由网关密钥对 `(user_id, role, source_type, 建壳标识)` 做 HMAC 派生，建壳时经环境变量注入（环境变量在建壳后就固定 `[实测值]`，所以网关重启、容器休眠唤醒都不失效），真实上游模型 Key 仅驻留网关内存（上线文档强制要求轮换一期旧真实子 Key）；
    - `/internal/llm/v1/...` 流式零拷贝转发：仅在 `stream: true` 且缺省时按需补充 `stream_options.include_usage = true`，**只旁路读取流尾 `usage` 写入 `llm_usage_events`，绝不篡改响应字节流**；客户端断连同步取消上游流；
    - `token_quotas` 角色默认额度 + 个人覆盖额度（日/月上限），超限返回 `429` 中文说明；
    - 排水靠 uvicorn 的 `--timeout-graceful-shutdown`：`docker/gateway/Dockerfile` 由 `10` 秒调到 `15` 秒 `[规划配置值]`（它在 lifespan 之前执行，到点未完成的请求已被取消 `[实测值]`）；lifespan 只落完已结束轮次的用量、停回收器、关运行时，自限 `3` 秒 `[规划配置值]`，总和小于 `stop_grace_period: 20s` `[规划配置值]`。
- **过关标准**：真实 DSH 对话流式响应零卡顿，`llm_usage_events` 准确落盘输入/输出/缓存/总 Token 与模型名；触发日/月上限后对话立即被拦截并清晰提示；带在途流重启网关，`20` 秒内退出且已结束轮次的用量全部落账；网关重启后未换壳的容器仍能通过鉴权。

---

### 第 12 层：门户焕新 + 零构建统一管理后台（外壳 / 容器面板 / Token 面板 / 预设发版）
- **难易程度**：⭐⭐⭐ 较难 | **预估工期**：`3.5~4` 天 `[预估区间]`
- **核心模块**：
  - `gateway/app/static/` & `gateway/app/templates/`：零构建现代 CSS 设计系统（深浅色自适应）+ 原生 ES Module + 本地静态图表，美化 `login.html`、`launching.html`（集成伴侣下载与配对状态卡片）、`error.html`；
  - 统一管理后台 `/admin` 首期三大核心页：
    1. **容器面板**：在线/休眠/容量/LRU 统计卡片，容器列表（状态、角色、镜像、快照版本、伴侣在线态、**本次时长 + 历史累计时长**）及安全休眠/重启按钮；
    2. **Token 面板**：总量与占比图，支持按**账号、角色、模型、容器类型（员工/模板）、时间段**筛选及按任意 Token 指标倒序排序的表格（接口预留扩展筛选参数），含日/月配额配置弹窗；
    3. **账号与纯文本角色预设面板**：可视化账号增改停用/改密/切角色；采用**结构化表单（模型与 HTTP MCP）+ Markdown 文本框（`SKILL.md`）**编辑角色预设，一键生成 `data/presets/<role>/releases/v<N>/` 纯文本快照并支持秒级回滚；`gateway/app/presets/schemas.py` 把现为必填的 `plugin_registry`、`plugin_index_url` `[实测值]` 改为可选，不配时不生成 `plugin-manager` 段、不插入 `plugin-market`。
- **过关标准**：纯断网浏览器下门户与 `/admin` 零外网静态资源请求、视觉统一美观；Token 表格多维组合筛选与倒序排序准确；网页修改角色 MCP / `SKILL.md` 发版与回滚秒级生效。

---

### 第 13 层：受控运维面板与管理员模板工作台 `/t/<role>/`（13a + 13b）
- **难易程度**：⭐⭐⭐~⭐⭐⭐⭐ 较难 | **预估工期**：`3.5~4` 天 `[预估区间]`
- **子阶段 13a · 受控运维面板（Ops Panel，约 `2` 天 `[预估区间]`）**：
  - 脱敏容器尾部日志查看（剥离 `?token=`、`dsh-auth-*` 与虚拟子令牌）；
  - 一键「重置个人配置覆盖」（修复员工乱配 MCP 导致的启动/工具异常，保留 `workspace/` 与对话历史）；
  - 宿主机 `/data` 分区与个人卷空间水位告警提示；
  - **离职/损坏个人卷安全清理**：强制校验目标容器已停止且已删壳（否则 `409`），前端强制输入用户名二次确认，写入 SQLite **仅追加（append-only）**高危审计日志；
  - **紧急排障终端（按 P2-2 探针结论选装）**：若协议稳定可控则接入本地静态 `xterm.js`（保持 `EXEC=0`，强制填事由写高危审计）。
- **子阶段 13b · 管理员模板工作台 `/t/<role>/`（约 `1.5~2` 天 `[预估区间]`）**：
  - 实现 `gateway/app/presets/template_runner.py` 与 `/t/<role>/` 管理员专属代理路由（与 `/u/admin/` 同浏览器并行不顶号，豁免常规 `Reaper`）；
  - 支持在模板容器验证无误后提取纯净文本快照发版，并提供「一键滚动休眠同角色空闲旧版容器」（必过 `session/list` Fail-Closed）。
- **过关标准**：未停机或未删壳时调清卷接口稳定返回 `409`，合规清卷后写入高危审计；管理员可同浏览器并排打开 `/u/admin/` 与 `/t/dev/` 调试并发版，在线忙员工容器不被强断。

---

## 三、二期开发顺序速查总表

| 顺序 | 层次 / 模块 | 难易度 | 预估工期 `[预估区间]` | 可并行项 | 核心防坑红线 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **二期第 0 步** | 六项增量契约探针实测 | ⭐⭐ | `1` 天 | — | 不盲猜终端私有 RPC、MCP 叠加顺序与 `429` 展示 |
| **第 9 层** | 数据迁移、运行时长、LRU 腾位与预设合并 | ⭐⭐ | `1.5~2` 天 | — | SQLite 幂等迁移；LRU 必过 `session/list` Fail-Closed |
| **第 10 层** | 本地伴侣反向 WSS 标准 MCP（10a 文件 + 10b 浏览器） | ⭐⭐⭐~⭐⭐⭐⭐ | `5~6` 天 | 可与第 11 层并行 | 走标准 MCP 免装插件；校验源容器 IP + 派生令牌；内部端点仅 `docker_network` 且豁免同源校验；补 Nginx WS location；仅 Win/Linux |
| **第 11 层** | 内置 LLM 流式计量、配额拦截与重启排水 | ⭐⭐⭐ | `3~4` 天 | 可与第 10 层并行 | 旁路只读 `usage` 不改流；排水窗口即 uvicorn 超时参数；上线必轮换一期旧真实子 Key |
| **第 12 层** | 门户焕新 + 统一后台（容器 / Token / 账号预设） | ⭐⭐⭐ | `3.5~4` 天 | — | 零构建纯 Python 镜像；预设首版用表单 + Markdown 文本框 |
| **第 13 层** | 13a 受控运维面板 + 13b `/t/<role>/` 模板台 | ⭐⭐⭐~⭐⭐⭐⭐ | `3.5~4` 天 | 13a 与 13b 可并行 | 严守 `EXEC=0`；清卷必验停机删壳 + 二次确认 + 仅追加审计 |
