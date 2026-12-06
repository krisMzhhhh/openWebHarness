# OpenWebHarness 二期（v2）功能方案与技术架构基线

> **立项日期**：2026-12-06
> **前序基线**：一期第 0~7 层已完成（`gateway/` 离线单测 `270` 通过、`11` 跳过 `[实测值]`，Nginx 自签 HTTPS + `DockerBackend` + `/u/<user>/` 透明代理 + 防误杀 `Reaper` 闭环已跑通）；原一期第 8 层（依赖 Ubuntu 生产宿主机的 `DOCKER-USER` 防火墙、Verdaccio 与离线整包导出）因当前暂无 Ubuntu 生产机，与企业级扩展一并归入三期（见 `docs/raw/openWebHarness-v3-roadmap.md`）。
> **操作系统边界**：二期及后续演进（含服务端控制面与员工本地伴侣客户端）**仅支持 Windows 与 Linux**，不保留任何 macOS 兼容代码或打包分支。
> **数据口径铁律**：全文严格区分 `[实测值]`、`[上游锁定值]`、`[规划配置值]`、`[预估区间]` 与 `[待实测]` 五档标注，严禁将未实测假设写为既定事实。
> **修订记录**：2026-12-06 按现行代码核对后修订 2.2~2.4 节——令牌改为网关密钥派生、排水窗口改为 uvicorn 的超时参数、补上内部端点的三个前提、补丁合成不得经不认识 `!!js` 标签的解析器、插件源字段改为可选；同步修订 `docs/raw/openWebHarness-v2-dev-order.md`，编译层见 `docs/wiki/decisions/ADR-004-内置LLM计量代理与纯文本预设快照.md` 与 `ADR-005-本地伴侣反向WSS与标准MCP桥接.md`。

---

## 一、二期建设目标与范围切分

### 1.1 二期解决的五大核心痛点

| 编号 | 一期遗留痛点 | 二期解决方案摘要 |
| :--- | :--- | :--- |
| **V2-P1** | 云端 DSH 跑在服务器容器内，无法直接在员工自己电脑目录生成文件或驱动员工本机浏览器操作内网网页 | **前置交付「本地伴侣（Local Companion）」**：员工电脑主动向网关发起反向 WSS 隧道，客户端零造轮子托管官方开源 `@modelcontextprotocol/server-filesystem` 与 `@playwright/mcp`（仅支持 Windows / Linux），由网关转为个人专属 `streamable-http` MCP 注入容器。 |
| **V2-P2** | 容器直连模型网关，平台看不到谁消耗了多少 Token，也无法防止单人死循环刷爆显卡额度 | **网关内置轻量 LLM 计量与配额代理（`/internal/llm/v1`）**：每容器启动时内存签发虚拟子 Token（真实模型 Key 永不进容器，且上线时轮换一期旧子 Key），流式零拷贝旁路提取流尾 `usage` 落盘 SQLite，支持按角色/个人设置日/月 Token 上限拦截。 |
| **V2-P3** | 只有极简只读 `/admin/containers`，缺少容器累计时长、多维 Token 账单、可视化改账号/角色预设及门户美观度 | **零构建现代 UI 焕新 + 统一管理后台 `/admin`**：纯 Python 镜像内置现代 CSS 设计系统与原生 ES Module，覆盖门户三页美化、**容器面板**（本次 + 历史累计时长、安全休眠/重启）、**Token 面板**（占比图 + 多维筛选倒序表 + 配额配置）与**账号/角色纯文本快照发版页**。 |
| **V2-P4** | 日常排障缺日志查看、员工乱改个人 MCP 易把环境配坏、离职员工个人卷无法安全回收、缺磁盘水位告警 | **受控运维面板（Ops Panel）**：严守 `docker-socket-proxy` `EXEC=0`，提供脱敏尾部日志、重置个人错误配置覆盖、宿主机与个人卷空间水位告警、**强制校验已停机且已删壳的二次确认清卷（记入仅追加高危审计）**，以及经第 0 步探针评估后可选接入的原生 WS 紧急排障终端。 |
| **V2-P5** | 改岗位 MCP 与 Skills 需要上服务器手改 YAML，缺少浏览器内所见即所得验证与秒级回滚；满载直接报 `503` | **管理员模板工作台 `/t/<role>/` + 满载 LRU 安全腾位**：拉起 `dsh-template-<role>` 与 `/u/admin/` 同浏览器并行验证，提取几十 KB 纯文本配置快照秒级发版/回滚，启动期无损合并员工自建 MCP；满载时在存在安全可腾位空闲容器的前提下自动休眠腾坑，消除不必要的 `503`。 |

### 1.2 二期与三期的硬边界（防范围蔓延）

- **明确纳入二期**：第 0 步六项微契约探针、SQLite 轻量迁移与运行时长表、满载 Fail-Closed LRU 腾位、`preset_hash` 刷新与个人 MCP 启动合并、**本地伴侣（文件生成 + Playwright 本机浏览器，Windows/Linux）**、内置 LLM 计量与配额拦截、门户三页美化、统一管理后台四大面板、`/t/<role>/` 模板工作台与纯文本快照回滚。
- **明确移入三期**（详见 `docs/raw/openWebHarness-v3-roadmap.md`）：
  1. **桌面级 Computer-Use**（Windows 桌面键鼠/UI Automation 驱动复杂度高，移出二期单独立项）及伴侣客户端**「标准单包 + 按角色能力开关（重型驱动单独拆包）」**体系；
  2. **Ubuntu 生产宿主机安全防线与断网整包交付**（每容器独立 Docker 子网横向隔离、`DOCKER-USER` 四类出站白名单防火墙、`export/import_offline_bundle.sh`）；
  3. **局域网私有插件生态**（Verdaccio 私有 npm 仓库、静态插件市场 `index.json`、老用户卷异步离线增量补装与对账卸载，二期角色预设仅托管模型、HTTP MCP 与 Skills）；
  4. **企业统一身份认证（SSO：ProxyHeader / JWT / OIDC）**、**多角色重型工具链变体镜像与 gVisor（`runsc`）**、**千人级多机扩容 / Nginx `auth_request` / `K8sBackend`**。
- **明确不做**：容器预热池（实测冷启动仅 `2.83~3.63` 秒、热唤醒 `2.10~2.24` 秒 `[实测值]`，且 Docker 命名卷不支持运行后动态改绑，投入产出比过低）；任何 macOS 客户端或宿主兼容代码。

---

## 二、总体架构与核心技术设计

### 2.1 端云协同架构总览

```mermaid
flowchart LR
    subgraph ClientPC["员工电脑 (仅 Windows / Linux)"]
        Browser["浏览器 (/login, /u/alice/, /admin, /t/role/)"]
        Companion["本地伴侣极薄转发壳 + 开源 stdio MCP (filesystem / playwright)"]
    end

    subgraph ControlPlane["OpenWebHarness 控制面 (Nginx + 单 Worker Gateway)"]
        Nginx["Nginx TLS 终结 (/u/, /t/, /api/companion/ws 独立 WS 升级)"]
        AdminUI["门户与零构建统一管理后台 (/admin)"]
        CompBridge["伴侣反向 WSS 桥接中心 (/internal/mcp/companion/uid/slot)"]
        LlmProxy["内置 LLM 计量与配额代理 (/internal/llm/v1)"]
        DB[("SQLite WAL (用户 / 运行区间 / Token 明细 / 配额 / 仅追加审计)")]
    end

    subgraph Runtime["Docker 受管运行面 (EXEC=0)"]
        UserC["员工容器 dsh-user-alice (:3080)"]
        TplC["模板容器 dsh-template-role (:3080)"]
    end

    LanLLM["局域网模型服务 (OpenAI 兼容)"]
    LanMCP["局域网公共 HTTP MCP"]

    Browser -- "HTTPS / WSS" --> Nginx --> AdminUI
    Companion -- "主动出站反向 WSS (配对令牌)" --> Nginx --> CompBridge
    AdminUI -- "HTTP / SSE / 双握手 WS" --> UserC
    AdminUI -- "/t/role/ 隔离代理" --> TplC
    UserC -- "虚拟子 Token oh-vtok-*" --> LlmProxy
    TplC -- "虚拟子 Token (source=template)" --> LlmProxy
    LlmProxy -- "注入真实 Key + 旁路读 usage" --> LanLLM
    UserC -- "streamable-http (校验源容器 IP + 派生令牌)" --> CompBridge
    UserC -- "streamable-http" --> LanMCP
    LlmProxy --> DB
    AdminUI --> DB
```

### 2.2 本地伴侣（Local Companion）：纯标准开源 MCP 路线（零造轮子）

#### （1）2026-12-06 锁定镜像盘点依据 `[实测值]`
对 `openharness-dsh:dsh-v0.2.2-rc.5` 执行只读断网盘点确认：
1. 镜像内**不存在** `dsh-browser-use`、`@deepseek-ai/dsh-experimental-browser-use-playwright-mcp`、`cua-driver-mcp` 或任何 `playwright` 包 `[实测值]`；
2. 镜像虽含 `dsh-computer-use` 与 `dsh-cua-bundle`，但其补丁声明 `disabled: !!js process.platform !== 'darwin'`，自述仅支持 macOS Host，且作用于 DSH 所在宿主机而非远程员工 PC `[实测值]`；
3. 镜像内置的 `dsh-mcp-manager` 原生完整支持 `transport: streamable-http` 与自定义 `headers` `[实测值]`，且一期预设 Schema 已对齐该结构。

#### （2）架构定案：客户端托管标准开源 `stdio` MCP + 网关转 `streamable-http`
- **云端容器零插件安装**：容器侧不装任何额外 DSH 插件（彻底避开老用户个人卷无法接收新预烘插件的限制），仅在 `mcp-manager` 注册指向网关的个人专属 `streamable-http` 端点，并配合角色 `SKILL.md` 指导智能体调用。
- **极薄伴侣转发壳（`companion/`，仅面向 Windows 与 Linux）**：
  - 伴侣自身仅负责：**配对令牌管理 + 主动连入网关 `WSS /api/companion/ws`（心跳保活与断线重连）+ 子进程 `stdio` JSON-RPC 多路复用转发 + 本地托盘急停与写文件安全护栏**；
  - **能力槽 1 · 本地目录文件生成（10a）**：原装托管官方开源 `@modelcontextprotocol/server-filesystem`，启动参数锁死员工显式授权的本地目录。**安全铁律**：目录白名单仅防路径越界，因写入 `.bat`/`.sh`/启动项等可执行文件仍构成代码执行面，伴侣壳必须对可执行/脚本扩展名默认拦截或弹出本地人工确认框。护栏做在伴侣壳对 MCP 调用的拦截层，覆盖所有会在磁盘上产生或改变文件的工具（`move_file` 的目标路径、`edit_file`、浏览器下载都算），按规范化后的最终路径判定；具体工具名以二期锁定版本的 `tools/list` 为准 `[待实测]`；
  - **能力槽 2 · 本机浏览器自动化（10b）**：原装托管官方开源 `@playwright/mcp`（Windows 默认 `--browser msedge` 或 `chrome` 复用系统已装浏览器，免打包数百 MB 浏览器内核；打包产物内置固定版本便携 Node 运行时与离线 `node_modules`，员工免装环境）。**预期说明**：Playwright 默认拉起独立干净浏览器 Profile，不等同于自动继承员工日常浏览器的内网 SSO Cookie `[待实测：持久化用户目录与登录态复用方式]`。
  - **签名与分发（动手 10b 前确认）**：Windows 上未签名的可执行文件会被 SmartScreen 拦截。先确认有无代码签名证书与软件分发渠道；没有的话首发范围限定在能自行放行的试点用户，并把这件事算进排期。
- **网关桥接与二期安全绑定**：
  - **Nginx 升级配置**：现有 `deploy/nginx/dsh-portal.conf` 仅 `location /u/` 含 WebSocket 升级头（`location /` 为 `Connection ""` 与 `150s` 超时 `[实测值]`），二期必须为 `/api/companion/ws` 与 `/t/` 新增独立 `location` 开启 `Upgrade`/`Connection` 与 `3600s` 长超时 `[规划配置值]`；
  - **每用户动态鉴权注入**：`PresetInjector` 按角色编译共享文件，而伴侣专属地址与令牌每个用户都不同，且 `id: mcp-manager` 的 `config` 是整段替换 `servers` 映射 `[实测值]`，所以它们必须合成进同一份补丁。优先由网关用现成渲染器（`gateway/app/presets/injector.py` 的 `_Dumper`）按用户各出一份只读补丁，不在容器里解析 YAML——平台补丁的 `plugin-market` 段带 `!!js` 标签 `[实测值]`，不认识它的解析器读写一遍就会弄坏。确需容器内合成时，再经 `DockerBackend` 注入的环境变量（`OPENHARNESS_COMPANION_URL`、`OPENHARNESS_COMPANION_TOKEN`）交给 `docker/dsh/entrypoint.sh` 处理，此时第 0 步 P2-6 必须验证 `!!js` 原样保留 `[待实测]`；
  - **源容器 IP + 令牌双重校验**：网关 `/internal/mcp/companion/{user_id}/{slot}` 收到调用时，同时校验请求头中的每容器令牌**以及请求源 IP 必须精确等于 `DockerBackend` 当前登记的该 `user_id` 运行容器 IP**，严防容器 A 伪造调用容器 B 的伴侣接口。令牌经环境变量进容器，而环境变量在建壳后就固定 `[实测值]`，所以令牌由网关密钥对 `(user_id, role, source_type, 建壳标识)` 做 HMAC 派生（与 2.3 的虚拟子 Token 同一做法）：网关重启、容器休眠唤醒后不换壳也有效；只存在内存里的随机值会让存量容器在网关重启后全部调不通；
  - **内部端点的三个前提（第 10、11 层共用）**：① 只在 `RUNTIME_NETWORK_MODE=docker_network` 下提供——容器与网关同处一个 Docker 网络，网关才能按源 IP 认出是哪个容器；`host_port` 模式是一期裸机开发的默认值 `[实测值]`，该模式下伴侣与计量不可用，网关启动时明确报出。② 容器里填的网关地址不是浏览器用的 `PUBLIC_ORIGIN`（那是 Nginx 的自签 HTTPS），单独配置一个容器内可达的地址（如 `http://gateway:8080`）。③ 网关的同源校验对不带 `Origin` 与 `Referer` 的写请求一律回 `403` `[实测值]`（`gateway/app/auth/session.py` 的 `same_origin`，中间件全局挂载），容器发出的请求恰好两个头都没有，所以内部路由必须从同源校验中豁免，安全由令牌加源 IP 校验承担；
  - **诚实风险声明（与三期衔接）**：在共享 `openharness` Docker 网桥模式下，因 DSH 握手激活后对 `:3080` 无 Cookie 请求亦放行 `200` `[实测值]`（见 `PIT-005`），同网桥容器间是否存在「A 访问 `dsh-user-bob:3080` 间接驱动 B 容器调 B 伴侣」的横向路径属 `[待实测：目标 Ubuntu 宿主机]`。二期在 `docker_network` 编排下做受信小范围试点；**面向非受信多租户生产环境开放伴侣前，必须先完成三期模块 B 的每容器独立子网横向隔离与 `DOCKER-USER` 防火墙**，向全员开放的日期因此取决于模块 B。

---

### 2.3 网关内置轻量 LLM 计量转发与配额治理

- **为什么在网关内置**：不依赖外部模型网关品牌（vLLM / Ollama / OneAPI 均可接入），筛选维度自主可控，且彻底消除将真实模型 Key 暴露进员工容器环境变量的风险。
- **内部端点前提**：`/internal/llm/v1/...` 与 2.2 的伴侣内部端点共用三个前提——仅 `docker_network` 模式、单独配置的容器内可达网关地址、从同源校验中豁免，详见 2.2。
- **核心机制（`gateway/app/llm_proxy/`）**：
  1. **虚拟子 Token（网关重启不失效）**：令牌经环境变量进容器，而环境变量在建壳时就固定——同一个壳休眠再唤醒、网关重启之后，容器里仍是建壳时那一个值 `[实测值]`（`gateway/app/runtime/docker_backend.py` 的 `_container_env` 只在 `containers.create` 之前调用）。所以令牌由网关密钥对 `(user_id, role, source_type, 建壳标识)` 做 HMAC 派生（`source_type` 区分 `user` 员工容器与 `template` 模板容器），热路径鉴权零 SQLite 查询，网关重启、容器休眠唤醒都不用换壳，删壳或轮换密钥后旧值自然失效；
  2. **旧真实子 Key 强制轮换**：一期曾将 `OPENHARNESS_LLM_SUBKEY` 注入容器环境，老员工个人卷历史记录或脚本中可能留有痕迹；**切入二期内置计量代理时，必须在局域网模型网关侧同步轮换吊销一期旧子 Key**，防止绕过网关直连逃避配额；
  3. **只读旁路解析（严禁篡改响应流）**：`dsh-llm-pi-ai` 底层已自带 `stream_options.include_usage` 与流尾 `usage` 解析逻辑 `[实测值]`；网关仅在请求为 `stream: true` 且缺失该字段时按需补齐，转发全程字节级原样透传 SSE 块，**只旁路读取末尾 `usage`（`prompt_tokens`、`completion_tokens`、`cached_tokens`、`total_tokens`），绝不改写响应 JSON**，避免破坏 DSH 上下文窗口统计；
  4. **性能与优雅排水**：单 Worker Python 3.12 + `uvloop` 实测吞吐 `11,900~13,400` 帧/秒（`69~79 MB/s`）`[实测值]`，数十人并发流式输出仅占个位数百分比余量 `[预估区间]`。排水发生在 lifespan 之前：uvicorn 收到 `SIGTERM` 后先等在途连接自然结束，上限是 `--timeout-graceful-shutdown`，到点就把未完成的请求任务全部取消，然后才进入应用的 lifespan 停机 `[实测值]`（uvicorn `0.55.0` 的 `Server.shutdown`）。所以排水窗口就是这一个参数：从镜像里的 `10` 秒 `[实测值]` 调到 `15` 秒 `[规划配置值]`；lifespan 里只落完已结束轮次的用量、停回收器、关运行时，自限 `3` 秒 `[规划配置值]`；两者加余量须小于 `stop_grace_period: 20s` `[规划配置值]`。到点被取消的流拿不到流尾 `usage`，这部分消耗不入账；
  5. **日 / 月配额拦截**：SQLite `token_quotas` 支持角色默认配额与个人覆盖配额（日上限 / 月上限），转发前校验当日/当月已用总额，超限返回标准 OpenAI 错误包络 `HTTP 429` 中文提示 `[待实测：DSH 前端对 429 错误消息的展示形态]`。

---

### 2.4 纯文本角色预设快照、个人配置共存与 `/t/<role>/` 模板工作台

- **纯文本毫秒级快照（几十 KB 级，零镜像膨胀）**：
  - 二期不启用在线插件安装，角色预设仅管辖**模型列表、局域网 `streamable-http` MCP 与只读 `skills/`**。`preset.yaml` 现为必填的 `plugin_registry` 与 `plugin_index_url` `[实测值]`（`gateway/app/presets/schemas.py`）随之改为可选：不配时不生成 `plugin-manager` 段、不插入 `plugin-market`（上游默认的 `web` 配置档本来就不加载插件市场）；
  - 每次发版在 `data/presets/<role>/releases/v<N>/` 下仅保存 `preset.yaml`、编译后 `cordis.patch.yml` 与 `skills/` 文本快照（单版约 `10~200 KB` `[预估区间]`），通过切换生效版本指针实现秒级发版与一键回滚，**严禁 `docker commit` 脏容器**。
- **`preset_hash` 旧壳更新与员工自建 MCP/Skills 无损共存**：
  - **个人 Skills 天然隔离**：平台技能只读挂于 `/etc/openharness/skills`（`DSH_BUNDLED_SKILL_DIR` `[实测值]`），员工在 `/home/node/.dsh/skills/` 或工作区自建的个人技能物理分离、永不覆盖（建议平台技能统一加 `corp-` 前缀防同名遮蔽）；
  - **个人 MCP 与平台补丁的合成**：因 `cordis.patch.yml` 对 `id: mcp-manager` 为整段替换 `servers` 映射 `[实测值]`，「平台公共 MCP」「个人自建 MCP」与「个人伴侣动态 MCP」必须落在同一份补丁里。二期第 0 步先探明个人卷保存位置与优先级 `[待实测]`，再决定合成位置：优先在网关侧按用户渲染（见 2.2，不在容器里解析 YAML）；确需 `entrypoint.sh` 在启动 `dsh web` 前合并时，合并结果写入 `/tmp/merged.cordis.patch.yml`，并须保证 `!!js` 标签原样保留 `[待实测]`；
  - **`preset_hash` 换壳**：`DockerBackend._is_stale()` 新增校验容器标签中的 `openharness.preset_hash`，角色预设发版后，已休眠旧壳在下次唤醒时自动删旧壳换新壳（保个人卷），修复单文件挂载 `os.replace` 旧 inode 不刷新的隐患。
- **管理员模板工作台 `/t/<role>/`**：
  - 落地 `TemplateRunner`（`dsh-template-<role>`，独立命名卷 `dsh-tpl-home-<role>`，豁免常规用户 `Reaper` 回收），仅限 `is_admin=True` 通过 `/t/<role>/` 访问，支持与管理员自身 `/u/admin/` 同浏览器并排打开互不顶号；
  - 发版时**绝不强断正在运行任务的员工容器**，容器面板高亮显示运行旧版快照的在线容器，并提供「一键滚动休眠同角色空闲旧版容器」（同样必过 `POST /api/session/list` Fail-Closed 检查）。

---

### 2.5 零构建统一管理后台 `/admin` 与受控运维设计

- **前端技术栈**：零构建静态模块化前端（`gateway/app/static/` 下现代 CSS 变量设计系统 + 原生 ES Module + 本地静态 SVG/Canvas 轻量图表 + 按需引入本地静态 `xterm.js`），保持 `openharness-gateway` 纯 Python 镜像，断网环境零 Node 编译链依赖。
- **门户三页美化**：统一升级 `login.html`、`launching.html`（含启动阶段感知动画与**本地伴侣下载/在线配对状态入口**）、`error.html`。
- **管理后台四大功能域**：
  1. **容器面板**：展示在线/休眠容器卡片、满载容量与 LRU 腾位计数、每容器镜像/角色/`preset_hash` 版本、伴侣在线状态、**本次连续运行时长 + 历史累计使用时长**（由 SQLite `container_runs` 区间表聚合），支持管理员手动安全休眠（可选是否跳过忙检查强制停机）与重启；
  2. **Token 面板**：展示总 Token、输入/输出/缓存拆分卡片，按角色、模型、Top 账号占比图，以及**支持按账号（`user_id`）、角色（`role`）、模型（`model`）、容器类型（`user` vs `template`）、时间范围组合筛选并按各指标倒序排列**的统计与明细表（查询接口预留通用过滤参数槽），支持在线调整角色/个人日与月配额；
  3. **运维面板（严守 `EXEC=0`）**：
     - **脱敏尾部日志**：后端读取容器日志并经 `redact_secrets` 剥离 `?token=`、`dsh-auth-*` 与子令牌后展示；
     - **重置个人配置覆盖**：一键清理员工在个人卷误配的损坏 MCP / 模型覆盖项，完整保留聊天记录与 `workspace/` 代码；
     - **存储水位告警**：通过 `/data` `statvfs` 与定时低频后台卷大小巡检 `[待实测：socket-proxy 卷大小接口表现]` 展示磁盘水位与大体积个人卷告警；
     - **离职 / 损坏个人卷高危清理**：后端强制校验目标用户容器**不存在运行实例且已删除停止态容器壳**（否则返回 `409 Conflict`），前端强制手动输入用户名二次确认，执行后写入 SQLite **仅追加（append-only）**高危审计记录；
     - **紧急排障终端（探针后可选）**：视第 0 步对 `/api/remote.mux` 内部 `dsh-api-terminal-controller` 协议探针结果决定是否纳入——若协议简洁稳定则桥接 `xterm.js` 并强制填写排障原因写高危审计；若私有协议耦合过重则果断舍弃，依靠「脱敏日志 + 重置配置 + `/t/<role>/` 模板台」闭环。
  4. **账号、角色预设与审计面板**：对接现有 `/api/admin/users` 实现可视化增改停用账号与重置密码；首版采用清晰的**结构化表单（增删 HTTP MCP / 模型）+ Markdown 文本框（编辑/上传 `SKILL.md`）**管理角色预设并一键发布/回滚快照（`plugin_registry`、`plugin_index_url` 改为可选后，编辑器里不出现这两项）；提供支持按动作类型筛选的审计日志流。

---

## 三、SQLite 新增数据模型与轻量迁移底座

因一期 `Base.metadata.create_all` 不会自动演进已有表结构，第 9 层统一引入幂等轻量迁移器 `gateway/app/db/migrations.py`（基于 `PRAGMA user_version` 按序执行事务化 DDL），新增核心表：
1. `container_runs`：`id`、`user_id`、`container_name`、`role`、`started_at`、`stopped_at`（可空）、`stop_reason`（`idle` / `lru_evict` / `admin_stop` / `reconcile` / `role_changed`），索引 `(user_id, started_at)`；
2. `llm_usage_events`：`id`、`user_id`、`role`、`source_type`（`user` | `template`）、`model`、`prompt_tokens`、`completion_tokens`、`cached_tokens`、`total_tokens`、`latency_ms`、`status_code`、`created_at`，复合索引 `(created_at, user_id)`、`(role, created_at)`、`(model, created_at)`；
3. `token_quotas`：`id`、`scope_type`（`role` | `user`）、`scope_key`、`daily_limit_tokens`（可空）、`monthly_limit_tokens`（可空）、`updated_by`、`updated_at`；
4. `companion_devices`：`id`、`user_id`（唯一或限单活）、`token_hash`、`device_name`、`platform`（`windows` | `linux`）、`last_seen_at`、`created_at`、`revoked_at`。

---

## 四、数字与事实出处对照

| 项目 | 数值 / 结论 | 口径分类 |
| :--- | :--- | :--- |
| DSH 容器冷启动 / 热唤醒耗时 | 冷启动 `2.83~3.63` 秒，热唤醒 `2.10~2.24` 秒（Docker `29.8.2` / WSL2） | `[实测值]` |
| 单 Worker Python 3.12 + `uvloop` 流式转发吞吐 | `200` 并发下 `11,900~13,400` 帧/秒（`69~79 MB/s`） | `[实测值]` |
| `openharness-dsh:dsh-v0.2.2-rc.5` 内置插件盘点 | 含 `dsh-mcp-manager`（支持 `streamable-http` + `headers`）、`dsh-llm-pi-ai`（引用 `include_usage`）、`dsh-api-terminal-controller`；不含 `dsh-browser-use` / `@playwright/mcp`；`dsh-cua-bundle` 仅支持 `darwin` | `[实测值]` |
| 现有 Nginx WebSocket 升级范围 | 仅 `location /u/` 配有 `Upgrade` 与 `3600s` 超时；`location /` 为 `Connection ""` 与 `150s` 超时 | `[实测值]` |
| 纯文本角色预设快照单版本体积 | 约 `10~200 KB`（仅 `preset.yaml` + `cordis.patch.yml` + `skills/*.md`） | `[预估区间]` |
| 二期全量单人预估开发工期 | 第 0 步（约 `1` 天）+ 第 9~13 层（约 `17~20` 个工作日） | `[预估区间]` |
| 二期编码前需收口的 6 项增量验证 | ① 个人 MCP 与 `--patch` 优先级；② `remote.mux` 终端协议；③ 卷空间非阻塞采集；④ 伴侣反向桥接全链路；⑤ 计量转发与 `429` 展示；⑥ 每用户动态配置合成补丁 | `[待实测]` |
| 容器环境变量的生命周期 | 只在 `containers.create` 之前写入，之后同一个壳不变（`gateway/app/runtime/docker_backend.py`） | `[实测值]` |
| uvicorn 的关闭顺序 | 先等在途连接，超过 `--timeout-graceful-shutdown` 即取消全部未完成请求，然后才进 lifespan（uvicorn `0.55.0` 的 `Server.shutdown`；镜像现配 `10` 秒） | `[实测值]` |
| 网关同源校验对容器请求的行为 | 不带 `Origin` 与 `Referer` 的写请求一律回 `403`（`gateway/app/auth/session.py` 的 `same_origin`） | `[实测值]` |
| 内部端点的运行模式 | `RUNTIME_NETWORK_MODE` 默认值为 `host_port`，内部端点仅在 `docker_network` 下提供 | `[实测值]` |
| 网关优雅停机预算 | uvicorn 超时由 `10` 秒调到 `15` 秒，lifespan 自限 `3` 秒，`stop_grace_period: 20s` | `[规划配置值]` |
