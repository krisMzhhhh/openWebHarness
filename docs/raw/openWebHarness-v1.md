# openWebHarness-v1 项目技术方案书

> **项目一句话**：把原生 DSH（DeepSeek Harness，深度求索智能体研发脚手架）以「一人一容器」的方式安全分发给每位成员——100% 保留原生功能与插件市场，断网可用，按角色预置能力，空闲自动回收。

| 文档属性 | 内容 |
| :--- | :--- |
| **文档定位** | 面向企业技术决策者的架构评审与立项交付方案书 |
| **方案版本** | `openWebHarness-v1`（全新仓库立项基线版） |
| **核心参考仓库** | 架构与协议参考：[sredevopsorg/deepseek-kubernetes-sandbox](https://github.com/sredevopsorg/deepseek-kubernetes-sandbox)（commit `28a93cc`，锁定 `dsh-v0.2.2-rc.5`）；核心上游引擎：[deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)（`@deepseek-ai/dsh`，commit `9c2670d3bce5275e0d1610272958121af87787bb`）；后续集群演进参考：[kubernetes-sigs/agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox)（`v1.0.10`）；本项目目标仓库：新建独立 Git 仓库（当前零进度，全部工程从零落地） |
| **交付形态** | 一期 MVP（最小可行版本）以单机 Docker 容器集群 + 离线 `.tar` 整包交付纯局域网；架构预留外部认证接入与 Kubernetes（容器编排集群，简称 K8s）平滑演进接口 |
| **文档性质** | 本方案为**全新起盘的规划文档**：当前无任何已开发代码或已完成进度，文中所有目录、模块与功能均为待建设目标，一期/二期边界见 0.3 节 |
| **基准测试环境** | 文中所有 `[实测值]` 均来自 2026-12-03 本机 **Docker Desktop（Linux 容器，16 核、约 15.6 GB 内存）** 独立中继压测与镜像体积实测 |
| **日期** | 2026-12-04 |

---

## 阅读约定：数字出处标注

| 标注 | 含义 |
| :--- | :--- |
| `[实测值]` | 2026-12-03 在本机 Docker Desktop（Linux 容器，16 核、约 15.6 GB 内存）上实测 |
| `[上游锁定值 / 官方上限]` | 来自参考上游仓库的代码、默认配置或官方文档（已锁定 commit） |
| `[规划配置值]` | 本方案设定的默认运行参数，可按需调整 |
| `[预估区间]` | 团队工程估算，尚未实机验证 |
| `[待实测]` | 必须在编码启动前的「前置验证」中实测确认后，才能作为确定事实使用（逐条列入 5.1 清单追踪） |

> 资源上限类数字（单容器 2 GiB、请求体 300 MiB 等）是配置值而非测量值：本方案设定的标 `[规划配置值]`，上游自带的标 `[上游锁定值]`，均可调整。

---

## 0. 结论（先看结论）

### 0.1 一句话

在内网服务器上用 Docker 给每位成员分发一个独占的原生 DSH 容器；前面放一个自研轻量门户网关（负责登录、发容器、转发流量与空闲回收），全程不修改 DSH 任何代码，断网可用，按岗位预置能力。

### 0.2 五个关键判断

| 判断 | 结论 | 依据 |
| :--- | :--- | :--- |
| 隔离方式 | 一人一容器，容器就是隔离边界 | DSH 网页版没有账号体系；其内置文件沙箱在加固容器里通常不可用 `[上游文档]` |
| 技术底座 | Python 网关 + Nginx + Docker + socket-proxy | 网关是转发型程序，实测 Python 单核 1.19–1.34 万帧/秒，Node 仅快两到三成 `[实测值]` |
| 离线方式 | 镜像包 + 私有包仓库 + 静态插件索引三件套 | DSH 插件市场是「索引文件 + 包仓库」机制，官方不自带索引源 `[上游文档]` |
| 最大风险 | 上游迭代快；登录握手靠读容器日志 | DSH 处于开发者预览版，官方声明会有破坏性变更，兜底见第 6 节 |
| 投入 | 一期约 15–18 个工作日（另含 1–2 天前置验证），单人 `[预估区间]` | 从零搭建，完成代理与接入即可内网试用，完成离线包即达交付验收 |

### 0.3 一期与二期的边界

| 一期 MVP（规划落地范围） | 二期演进（按需排期，不在一期承诺内） |
| :--- | :--- |
| 账号/角色管理 API（及初始化 CLI）+ 最小只读运维视图（容器列表、回收状态、审计） | 企业统一登录（一期仅预留 `AuthProvider` 接口）与完整可视化管理后台 |
| 一人一容器，每用户独立个人持久卷 | 管理员模板容器 `/t/<role>/` 所见即所得编辑与纯净快照发布/回滚 |
| 模型端点（受限专用子 Key 或无密钥内网专口）、Skills、HTTP MCP 按角色注入 | 向已有用户卷增量补装必装插件；按角色/用户独立模型令牌与精细限流计费 |
| `/u/<用户>/` 透明代理与服务端免密握手 | 满载 LRU（最近最少使用）驱逐、轻量级预热池 |
| 忙闲探测（`session/list`）、空闲休眠、停机清壳、启动对账 | 管理员清卷与自动化卷配额治理 |
| 容器加固、接口白名单（禁 `EXEC=1`）、出站白名单防火墙 | gVisor（`runsc`）内核级强化隔离 |
| 断网交付包、私有包仓库（Verdaccio）、静态插件索引 | 多角色工具链变体镜像、Nginx 数据面下沉、K8s 后端 |
| 健康检查、无凭据 JSON 日志、SQLite 操作审计 | Prometheus 指标接口与企业告警对接 |

### 0.4 需要拍板的事项

1. **同时在线人数目标**——决定内网服务器规格，估算公式见 4.5 节。
2. **模型密钥暴露面策略**——注入容器环境变量的密钥在成员容器内客观可见；一期必须由内网模型网关提供**受限专用子 Key 或仅限容器网段访问的无密钥专口**（严禁下发高权总 Key），按角色精细分 Token 限流属二期范围，见 4.4 / 4.8 节。
3. **是否启用 HTTPS**——纯 HTTP 下登录 Cookie 可被同网段窃听，且浏览器非安全上下文可能影响前端能力，强烈建议内网自签 HTTPS，见 4.1 / 4.3 节。
4. **隔离强度**——一期「容器即边界 + 出站白名单」，更强内核级隔离需上 gVisor（二期），见 4.8 节。
5. **谁来维护各岗位预设**——一期预设以宿主机目录文件维护，需明确维护责任人。
6. **审计与日志留存策略**——登录、容器操作、回收动作的留存周期与访问权限需企业侧确认，见 4.11 节。

### 0.5 四条管理层摘要

1. **可行性与交付结论**：技术路径经上游源码逐行核实与容器压测验证，**无需修改一行 DSH 官方源码或前端代码**，即可在纯局域网为成员按需分发隔离的原生 DSH 容器，并完整保留官方插件市场生态。
2. **技术选型结论**：控制面与反向代理坚持 **Python 3.12 + FastAPI + `uvloop` + `docker-py`**，网关打包为容器镜像随离线包交付，**Nginx 为必选前置接入层**。实测 Python + `uvloop` 在 200 路 WS（全双工实时长连接协议）高强纯转发负载下达 **11,900–13,400 帧/秒（69–79 MB/s）** `[实测值]`，数百人同时在线有 4 倍以上余量，不值得为 20%~30% 吞吐差异切换 Node.js/TypeScript 或 Go。
3. **关键工程纠偏**：已在正文各层以【核心防坑】逐条标注极易返工的隐性陷阱（其中 6 处已在上游源码层面逐行核实，其余需实机确认项均列于 5.1 节前置验证清单）。最核心三条：① 同步 Docker 调用与密码哈希必须经 `asyncio.to_thread()` 丢入线程池，防阻塞单进程事件循环；② 去特权加固容器会导致 DSH 内置命令沙箱失效，采用「容器即边界」+ 宿主机 `DOCKER-USER` 出站白名单硬隔离；③ 空闲回收前必须调用 `POST /api/session/list` 做 Fail-Closed（故障闭锁）探测，防误杀关闭浏览器后仍在后台运行的智能体长任务。
4. **分期边界与工期结论**：严格区分一/二期。**一期 MVP（预估单人 2~3 周，约 15~18 个工作日，另含 1~2 天前置验证）`[预估区间]`** 聚焦「本地解耦认证 + Docker 发容器 + `cordis.patch.yml` 统一注入内网大模型/技能/工具 + `/u/<user>/` 高保真代理 + 防误杀基础回收 + 离线整包交付」；**二期**再叠加管理员模板容器所见即所得编辑、纯净快照回滚、老用户卷动态补装插件、满载淘汰与预热池。

---

## 一、项目背景与痛点

### 1.1 现状说明

DeepSeek Harness（DSH）是一款基于 Cordis 插件内核打造的智能体（Agent）研发工作台，原生具备文件读写、终端命令执行、Skills（技能包，基于目录和 `SKILL.md` 说明文件的能力扩展单元）、MCP（Model Context Protocol，模型上下文协议，用于给智能体接入数据库/工单/知识库等外部工具）以及去中心化插件市场能力。

然而，DSH 的原生定位是**面向个人开发者本机的桌面/命令行工具**（默认绑定回环地址、单用户运行、强依赖公网包管理器与公网模型接口）。当企业希望在**无外网连接的内网研发环境**中，向数十至数百名不同岗位成员推广 DSH 时，个人版模式会全面失灵。

### 1.2 核心痛点清单（现状 → 后果）

| 编号 | 痛点领域 | 现状 → 后果 |
| :--- | :--- | :--- |
| **P1** | **环境配置与分发成本高** | 每位成员需在个人电脑安装 Node.js 24、pnpm（高效 Node 包管理器）、Git、Python 与 DSH 本体 → 环境版本碎片化、跨系统报错频发，非技术/业务岗位几乎无法上手，IT 支持成本失控。 |
| **P2** | **智能体终端执行安全风险** | DSH 智能体拥有 Shell（命令行）执行与文件读写能力，直接运行在员工办公机上 → 一旦模型幻觉输出误删命令或拉取恶意脚本，直接危及本机业务资料与内网办公终端安全。 |
| **P3** | **纯局域网断网不可用** | 生产部署目标为纯局域网（无互联网出口），而 DSH 默认通过公网拉取模型接口、通过 `pnpm` 访问公网 npm 仓库安装插件、通过 `npx` 动态下载 MCP 服务 → 在内网环境启动即报错，插件市场与工具生态彻底瘫痪。 |
| **P4** | **大模型密钥散落与治理缺失** | 由员工自行在本地界面填写大模型 API 密钥（应用程序接口访问凭证）与地址 → 密钥散落个人电脑易泄露、更换内网模型网关地址需通知全员手动修改，无法按角色集中管控。 |
| **P5** | **岗位能力难以统一预置与更新** | 不同岗位需要不同的工具链镜像、专属 Skills 和内网 MCP 权限；若每次增改一个 Skill 都重打数 GB 容器镜像或手工拷文件 → 运维搬运成本极高，且粗暴覆写配置容易冲掉老员工已有的代码、对话记录和自装插件。 |
| **P6** | **原生插件生态易被外壳破坏** | DSH 采用全插件架构，前端包含 SPA（单页应用）、SSE（服务端推送事件流）、WS 实时终端及特殊的合并模块路径（`plugins/??...`） → 自行魔改前端或粗糙配置反向代理会导致页面白屏、插件 404 或长连接中断。 |
| **P7** | **多用户资源耗尽与僵尸容器堆积** | 每个 DSH 实例均为常驻 Node.js 进程；若容器只建不关，或网关重启后失去对存量容器的追踪 → 单台内网服务器内存迅速耗尽；若粗暴按「无网页流量」停机，又会误杀关闭标签页后仍在后台执行的智能体长任务。 |
| **P8** | **短期落地与长期演进割裂** | 初期团队规模小、仅有一台或几台 Ubuntu 服务器运行 Docker，且暂未打通企业统一单点登录；未来若要接入企业认证中心或迁入 K8s 集群 → 若一期代码强耦合底层实现，后期只能推倒重写。 |

### 1.3 为什么现有 4 种常见做法都不行？

| 现有做法 | 为什么行不通 |
| :--- | :--- |
| **方案 A：员工电脑本地安装** | 无法解决 P1/P2/P3/P4/P5：断网内网装环境困难、大模型密钥外泄风险不可控、Agent 在办公机执行任意命令无隔离边界，无法统一运维与审计。 |
| **方案 B：多人共享一台主机/单个 DSH 进程** | 彻底破坏隔离性（P2/P5）：DSH 单进程共享同一个工作区与配置文件，多人共用会导致文件互删、对话串联、插件互相覆盖、终端权限越界，无法满足企业多租户安全底线。 |
| **方案 C：自研或魔改 DSH Web 前端** | 违背核心目标（P6）：DSH 基于 Cordis 插件体系，插件可直接注入前端路由与界面组件；一旦重写或魔改前端，不仅持续跟进官方版本（当前仍处于快速迭代的 RC 候选版）成本极高，更会直接丧失原生插件市场的兼容性。 |
| **方案 D：一期直接上全套 K8s + `agent-sandbox`** | 过度设计且离线运维门槛极高（P8）：直接引入 K8s 控制面、Ingress/Gateway API、CRD（自定义资源）控制器与集群存储，在纯局域网离线环境下的部署排错成本远超单机 Docker；且参考项目 `sredevopsorg/deepseek-kubernetes-sandbox` 的网关明确声明为教学示例（`Deliberately NOT production code`），本身仍需大量生产化改造。 |

---

## 二、项目亮点（9 条核心价值主张）

> 下列 9 条亮点均严格标注了对应解决的痛点编号，并清晰标明属于**【一期规划】**或**【二期演进】**，绝不混同。

1. **浏览器即领专属沙箱容器【一期】**：成员打开内网网页登录即获独立、非 root（非超级管理员）运行且带硬件配额上限的 DSH 容器，零本地安装、互不干扰，彻底解决个人办公机安全与环境碎片化问题。`[解决 P1、P2]`
2. **100% 零侵入保留原生 DSH 与插件市场【一期】**：不改一行 DSH 源码，通过 `/u/<user>/` 高保真前缀代理完整透传原生前端、SSE、WS 与 `plugins/??...` 特殊插件资源，确保官方与社区插件开箱兼容。`[解决 P6]`
3. **纯局域网零外网离线整包交付【一期】**：构建期锁死版本并预置 Node 24、pnpm 与全套研发工具链，配合内置 Verdaccio（轻量级私有 npm 源）+ 静态插件索引与一键 `.tar` 导出导入脚本，在完全断网环境可复现部署并支持版本回滚。`[解决 P3]`
4. **平台统一注入内网大模型，用户零配置【一期核心 / 二期深化】**：一期采用 DSH 官方 `--patch cordis.patch.yml` 集中注入内网模型网关地址与受限专用子 Key（或无密钥内网专口，严禁下发高权总密钥），用户登录即对话；二期再扩展按角色/用户精细分配独立令牌与限流计费。`[解决 P4]`
5. **少量底座镜像 + 角色预设分层注入，绝不覆写个人卷【一期核心 / 二期深化】**：仅按操作系统工具链拆少量底座镜像；一期按角色只读注入 Skills（机制在前置验证二选一定案）与局域网 HTTP MCP，老用户重启即生效且个人代码、对话、自装插件零丢失；二期再叠加模板容器所见即所得发布快照。`[解决 P5]`
6. **“容器即边界”双防线安全模型【一期】**：正视去特权容器与 DSH 内置命令沙箱的冲突，实测后采用外层硬隔离 + 宿主机 `DOCKER-USER` 出站白名单防火墙（仅放行模型网关、Verdaccio、指定 MCP、DNS）+ 禁开 `EXEC=1` 的 `docker-socket-proxy`，阻断容器内智能体横向扫描内网；同时支持通过原生配置/插件保留命令审批，全程零改 DSH 源码。`[解决 P2、P3]`
7. **防误杀的多级容器回收与重启自动对账【一期核心 / 二期深化】**：一期实现回收前先调 `POST /api/session/list` 故障闭锁探测（后台有任务绝不误杀）、空闲自动休眠释放内存保卷、停机超期清壳保卷（重建顺带升级镜像）及网关重启标签对账防僵尸容器；二期再扩充满载淘汰与预热池。`[解决 P7]`
8. **单进程防阻塞铁律 + Nginx 必选前置，性能经实测兜底【一期】**：基于 16 核容器压测保留 Python 3.12 + `uvloop` 极速迭代优势，强制所有 Docker 同步调用与密码哈希进线程池（`asyncio.to_thread`），并由必选 Nginx 承接 TLS、300 MiB 大上传与限流。`[解决 P6、P7]`
9. **认证与调度双插槽彻底解耦，平滑演进不推倒重写【一期打底 / 二期演进】**：一期提供开箱即用的本地认证与 Docker 调度，但业务层只依赖 `AuthProvider`、`RuntimeBackend` 与 `StateStore` 抽象接口，未来切换企业单点登录、Nginx 数据面下沉或迁移 K8s（`agent-sandbox`）无需重写核心业务。`[解决 P8]`

---

## 三、产品架构

### 3.1 分层架构图

```mermaid
flowchart TB
    subgraph L1["1. 客户端与必选接入层"]
        USR["局域网普通用户浏览器 (访问 /u/user/)"]
        ADM["系统管理员浏览器 (访问 /admin/ 及二期 /t/role/)"]
        NGX["Nginx 必选前置接入层 (TLS终结 / 300MiB缓冲 / WS超时 / 登录限流)"]
    end

    subgraph L2["2. 控制面与透明代理层 (OpenHarness Gateway 容器 · Python 3.12 + uvloop 单Worker)"]
        AUTH["认证授权模块 AuthProvider (一期本地SQLite+RBAC / 预留企业SSO)"]
        PRE["预设注入模块 PresetInjector (底座镜像映射 + 只读Skills + cordis.patch.yml)"]
        PRX["高保真前缀代理层 (/u/user/ · 免密握手 / 原始Query / SSE保活 / WS背压)"]
        RT["运行时调度模块 RuntimeBackend (一期DockerBackend全量to_thread / 预留K8s)"]
        REAP["回收治理模块 Reaper (session/list防误杀探测 + 休眠/清壳/重启对账)"]
        OBS["可观测模块 (/healthz /readyz / 无凭据结构化日志 / 容量指标)"]
    end

    subgraph L3["3. 安全边界与宿主机持久化层"]
        SP["docker-socket-proxy (白名单仅开放容器/卷/镜像/日志 · 严禁EXEC=1)"]
        HVOL["宿主机外挂持久化卷 (SQLite数据库 + 角色预设文件 · 绝不打入镜像)"]
        FW["Ubuntu DOCKER-USER 出站白名单防火墙 (仅放行4类内网目标)"]
    end

    subgraph L4["4. 隔离用户运行时层 (Docker 隔离网段 dsh-net)"]
        C1["用户容器 dsh-user-alice (原生 dsh web :3080 · 非root · 硬配额)"]
        UVOL["个人独立命名卷 dsh-home-alice (/home/node/.dsh 永不整体覆写)"]
        T1["二期规划: 管理员模板容器 dsh-template-role (所见即所得调试与纯净快照)"]
    end

    subgraph L5["5. 纯局域网内网配套服务 (零互联网依赖)"]
        LLM["局域网大模型网关 (vLLM/Ollama/OneAPI · 受限子Key/内网专口)"]
        VER["Verdaccio 离线私有 npm 源 + 静态插件 index.json"]
        MCP["局域网公共 MCP 微服务 (streamable-http 协议)"]
    end

    USR --> NGX
    ADM --> NGX
    NGX -->|"透传 Host 与 X-Forwarded-Proto"| AUTH
    NGX --> PRX
    AUTH --> PRE
    AUTH --> HVOL
    PRE --> HVOL
    PRE --> RT
    PRX --> RT
    PRX -->|"HTTP / SSE / WS"| C1
    RT -->|"受限 Docker API"| SP
    REAP -->|"session/list 探活与启停"| RT
    SP -.->|"创建与管控平级兄弟容器"| C1
    SP -.->|"二期模板生命周期"| T1
    C1 --- UVOL
    C1 --> FW
    FW --> LLM
    FW --> VER
    FW --> MCP
```

### 3.2 核心访问与回收链路图

```mermaid
sequenceDiagram
    autonumber
    participant B as 局域网用户浏览器
    participant N as Nginx 必选接入层
    participant G as Gateway 控制面与代理
    participant S as docker-socket-proxy
    participant D as 用户容器 dsh-user-alice

    B->>N: HTTPS 访问 /login 提交账号密码
    N->>G: 转发请求 (带 X-Forwarded-Proto: https)
    G->>G: asyncio.to_thread 校验密码哈希
    G-->>B: 签发 HttpOnly 不透明会话 Cookie，303 跳转 /u/alice/

    B->>N: 访问 /u/alice/ (携带会话 Cookie)
    N->>G: 透传请求与原始 Query
    G->>G: 校验会话与越权归属 + 校验同源 Origin
    G->>S: to_thread 确保容器存在/唤醒 (挂载个人卷 + 只读预设与 cordis.patch.yml)
    S-->>D: 创建或启动容器 (非root / 资源硬限 / 隔离网段)

    loop 就绪等待 (前端展示过渡页)
        G->>D: 探测 GET /favicon.svg (避开 / 的 401)
        D-->>G: 返回 200 OK
    end

    G->>S: to_thread 读取容器尾部日志 (最多 2000 行)
    G->>G: 正则提取最后一条 dsh web: ...?token=... 凭证
    G->>D: 服务端免密握手 GET /?token=... (带浏览器 Host 与 X-Forwarded-Proto)
    D-->>G: 返回 Set-Cookie: dsh-auth-* (网关按 Host/Authority 缓存，绝不发给浏览器)

    G->>D: 透明转发 HTTP / SSE / WS (/api/remote.mux 使用拨号地址单独握手)
    D-->>G: 流式响应 (SSE 每 15s 补发保活帧 / WS 有界背压转发)
    G-->>B: 呈现 100% 原生 DSH 界面与插件市场

    Note over G,D: --- 后台定时回收治理链路 (Reaper) ---
    G->>G: 检测到容器超 IDLE_STOP_MINUTES (默认 30 分钟) 无活跃请求
    G->>D: 调用 POST /api/session/list 询问是否有运行中智能体
    alt 返回 running=true 或探测超时/异常 (Fail-Closed)
        G->>G: 按“忙”处理，推迟本轮休眠，绝不误杀长任务
    else 明确返回全部空闲 (running=false)
        G->>S: to_thread 执行 container.stop() 释放 CPU 与内存 (保留个人卷)
    end
```

### 3.3 分层职责表

| 分层 | 核心组件 | 解决的问题 | 一期 MVP 规划职责 | 二期演进职责 |
| :--- | :--- | :--- | :--- | :--- |
| **接入层** | Nginx（必选） | TLS 终结、大上传缓冲、防刷限流、规避纯 HTTP 浏览器缺陷（P3、P6） | 内网 HTTPS、300 MiB 请求体缓冲、WS 长连接超时、透传 `X-Forwarded-Proto` | 达千人级并发时通过 `auth_request` 下沉接管热路径数据转发 |
| **控制面** | FastAPI + `uvloop` 网关容器 | 统一编排认证、预设、调度与代理，杜绝单进程卡顿（P1、P7） | 单 Worker 异步调度、全量同步调用进 `to_thread`、容器镜像离线交付 | 接入 `StateStore`（Redis）支持多副本高可用 |
| **认证授权** | `AuthProvider`（一期 `LocalDBAuth`） | 零外部依赖快速落地，同时防止后期切企业认证返工（P8） | SQLite 用户与 RBAC 角色管理、不透明服务端会话、防跨站校验 | 无缝切换 `ProxyHeader` / JWT / OIDC 外部企业认证 |
| **预设注入** | `PresetInjector` | 统一注大模型、按角色发 Skills/MCP 且不冲掉老用户个人卷（P4、P5） | 生成 `cordis.patch.yml`（模型 + HTTP MCP + 离线源）与受管 Skills（机制前置验证二选一） | 模板容器 `/t/<role>/` 所见即所得编辑、纯净快照与一键回滚 |
| **运行时调度** | `RuntimeBackend`（一期 `DockerBackend`） | 屏蔽底层容器引擎差异，兼顾单机快速上线与未来集群迁移（P1、P8） | `docker-py` 容器/卷全生命周期管理、`/favicon.svg` 探活、硬配额限制 | 补全 `K8sBackend` 对接 `kubernetes-sigs/agent-sandbox` |
| **代理层** | HTTP/SSE/WS 透明代理与握手 | 100% 保留原生 DSH 与插件市场，防止流式刷屏撑爆内存（P6） | `/u/<user>/` 代理、免密握手、保留 `??` Query、双 Authority WS 握手、SSE 保活、WS 背压 | 支持管理员 `/t/<role>/` 并行模板代理 |
| **回收治理** | `Reaper` + `ActivityTracker` | 防止内存耗尽与僵尸容器，且不误杀后台长任务（P7） | `session/list` 防误杀、空闲 `stop` 留卷、停机超期 `rm` 留卷、重启标签对账 | 满载 LRU 驱逐、轻量级容器预热池、管理员清卷审计 |
| **安全边界** | `socket-proxy` + `DOCKER-USER` | 化解去特权沙箱冲突，收紧容器出站面与网关权限面（P2、P4） | 「容器即边界」+ 出站白名单防火墙 + 禁 `EXEC=1` 代理 + 受限模型入口 | 可选离线部署 gVisor（`runsc`）内核级沙箱；精细按角色限流 Token |
| **数据持久化** | 宿主机卷 + 独立命名卷 | 网关升级不丢配置，容器休眠重建不丢用户代码与自装插件（P5、P7） | SQLite 与预设挂宿主卷；每用户独立命名卷 `/home/node/.dsh` | 定期卷备份脚本与数据库切换 PostgreSQL |
| **离线交付** | 多阶段镜像 + Verdaccio + 打包脚本 | 解决纯局域网断网启动与离线安装原生插件难题（P3） | 锁版本 DSH/网关镜像、Verdaccio + 静态 `index.json`、离线 `.tar` 导出导入 | 多角色工具链变体镜像（如 `python-data`、`devops`） |
| **可观测** | 探针 + 结构化日志 + 操作审计 | 排障不泄密、服务异常自感知、并发容量有据可依（P7） | `/healthz` `/readyz`、无凭据脱敏日志、SQLite 审计表与最小只读运维视图 | 对接企业 Prometheus / Grafana 监控告警体系 |

### 3.4 目标工程目录结构与核心模块功能

以下为全新仓库的目标目录规划，与第 4 章 11 层技术实现一一对应（当前仓库为空，全部目录与代码均按一期规划从零建设，并预留二期扩展位）：

```text
openWebHarness/
├── AGENTS.md                        # [一期规划] 新 Agent 进场操作契约（<100行：必读入口、编码铁律、收尾知识回写规范）
├── .env.example                     # [一期规划] 环境变量模板（认证/模型/回收/300MiB上限/socket-proxy/离线源）
├── .gitattributes                   # [一期规划] 强制 *.sh / *.py / Dockerfile / *.yml 使用 LF，防 Windows→Ubuntu 换行坑
├── .gitignore                       # [一期规划] 忽略 .env、data/、.venv、离线 .tar 包及 docs/.obsidian/workspace*.json
├── Makefile                         # [一期规划] 统一研发与构建命令入口（verify-contract / build-dsh / dev / test / lint）
├── README.md                        # [一期规划] 项目总览与快速启动指南
│
├── docker/                          # 【离线镜像构建层】统一受 versions.env 版本真源约束
│   ├── dsh/
│   │   ├── versions.env             # [一期规划] 锁死 DSH 版本/Commit SHA、PNPM 版本与基础镜像 digest
│   │   ├── Dockerfile               # [一期规划] 离线全量原生 DSH 多阶段非 root 镜像（保留 pnpm 与工具链）
│   │   └── entrypoint.sh            # [一期规划] 离线启动入口：动态探 IP、受管 Skills 同步、叠加 --patch cordis.patch.yml
│   ├── dsh-variants/                # [二期预留] 按工具链增量构建的少量角色底座镜像（FROM openharness-dsh:base）
│   └── gateway/
│       └── Dockerfile               # [一期规划] Python 3.12-slim + uvloop 网关运行镜像（无状态，数据外挂）
│
├── gateway/                         # 【控制面与高保真代理层】Python 3.12 + FastAPI 模块化工程
│   ├── pyproject.toml               # [一期规划] 跨平台依赖声明（uvloop 限 sys_platform != 'win32'）
│   ├── app/
│   │   ├── main.py                  # [一期规划] FastAPI 入口、DB 建表、启动对账（Reconcile）与 Reaper 后台调度
│   │   ├── config.py                # [一期规划] Pydantic Settings 运行时强校验（含 MAX_BODY_MB=300 对齐 Nginx）
│   │   ├── db/                      # [一期规划] 持久化数据层（SQLite WAL，未来可平滑切换 PostgreSQL）
│   │   │   ├── database.py          #   异步引擎与连接会话工厂
│   │   │   └── models.py            #   User / Role / AuditLog 数据模型（二期扩 PresetRelease）
│   │   ├── auth/                    # [一期规划] 解耦认证授权层（密码哈希强制走 asyncio.to_thread）
│   │   │   ├── base.py              #   AuthProvider 抽象基类、UserIdentity 统一模型、DNS-1123 归一化工具
│   │   │   ├── local_db.py          #   一期主力：本地账号密码（scrypt / 可选 argon2id）与 RBAC 角色校验
│   │   │   ├── session.py           #   服务端不透明 HttpOnly 会话管理 + same_origin() 防跨站校验
│   │   │   ├── proxy_header.py      #   [二期预留] 前置认证网关 Header 透传适配器
│   │   │   └── external_sso.py      #   [二期预留] 企业 JWT / OIDC 统一认证适配器
│   │   ├── presets/                 # [一期规划] 角色预设与配置注入层
│   │   │   ├── schemas.py           #   角色预设 Pydantic 模型（镜像标签、Skills、HTTP MCP、模型配置、离线插件索引）
│   │   │   ├── injector.py          #   生成只读 cordis.patch.yml 与容器挂载参数（绝不覆写个人卷）
│   │   │   ├── manager.py           #   加载与校验宿主机预设目录（二期扩纯净快照发布与一键回滚）
│   │   │   └── template_runner.py   #   [二期预留] 管理员模板容器 dsh-template-<role> 调度与快照提取（不经 exec）
│   │   ├── runtime/                 # [一期规划] 运行时调度与回收治理层（Docker 调用全部 asyncio.to_thread）
│   │   │   ├── base.py              #   RuntimeBackend 与 StateStore 抽象接口
│   │   │   ├── docker_backend.py    #   一期主力：docker-py 容器/卷生命周期、硬配额、标签管理与 /favicon.svg 探活
│   │   │   ├── k8s_backend.py       #   [二期预留] Kubernetes agent-sandbox 后端适配桩
│   │   │   ├── token_extractor.py   #   扫描尾部 2000 行日志提取最后一条 ?token=... 一次性凭证
│   │   │   ├── activity.py          #   HTTP/WS 活跃时钟 + POST /api/session/list Fail-Closed 防误杀探测
│   │   │   └── reaper.py            #   定时回收引擎：空闲休眠、停机清壳保卷、启动对账（二期扩 LRU/预热池）
│   │   ├── proxy/                   # [一期规划] 高保真前缀透明代理层
│   │   │   ├── handshake.py         #   服务端免密握手与 dsh-auth-* 缓存（区分 HTTP 浏览器 Host 与 WS 拨号 Authority）
│   │   │   ├── http_proxy.py        #   流式 HTTP/SSE 转发（保留原始 ?? Query、Location 改写、SSE 15s 有界保活）
│   │   │   └── ws_proxy.py          #   双向 WS 代理（16MiB 帧上限、背压控制、断连原子释放槽位）
│   │   ├── routes/                  # [一期规划] HTTP 与 WebSocket 路由入口
│   │   │   ├── health.py            #   /healthz（纯存活）与 /readyz（2s 有界依赖就绪探针）
│   │   │   ├── portal.py            #   / 门户首页、/login、/logout、/api/me/container/* 容器状态与唤醒控制
│   │   │   ├── proxy.py             #   /u/{user}（308 补斜杠）与 /u/{user}/{path:path} HTTP/WS 代理（二期加 /t/{role}/）
│   │   │   └── admin.py             #   /admin/*（一期用户/角色管理 API + 最小只读容器/回收/审计视图）
│   │   └── templates/               # [一期规划] 极简门户壳子页面（不侵入原生 DSH UI）
│   │       ├── login.html           #   本地登录页
│   │       ├── launching.html       #   容器冷启动/唤醒过渡页（轮询就绪后自动跳转 /u/<user>/）
│   │       ├── admin_readonly.html  #   最小只读运维状态视图（在线/休眠容器、活跃时间、审计流）
│   │       └── error.html           #   统一脱敏错误页（绝不泄露 token / 内部堆栈）
│   └── tests/                       # [一期规划] 无集群依赖自动化测试套件
│       ├── test_auth.py             #   认证、防枚举 401、same_origin 403、AuthProvider 解耦替换测试
│       ├── test_presets.py          #   cordis.patch.yml 生成与个人卷零覆写契约测试
│       ├── test_docker_backend.py   #   Mock DockerBackend 生命周期、标签过滤与 to_thread 防阻塞测试
│       ├── test_token_extractor.py  #   多行日志取最后一条 token 与异常日志容错测试
│       ├── test_proxy.py            #   ?? 原始 Query、Location 改写、双 Authority 握手、SSE 保活与 WS 背压断连测试
│       └── test_reaper.py           #   session/list Fail-Closed 防误杀、休眠/清壳与重启对账测试
│
├── deploy/                          # 【接入层、安全边界与离线编排层】
│   ├── docker-compose.dev.yml       # [一期规划] Windows 本机联调编排
│   ├── docker-compose.lan.yml       # [一期规划] Ubuntu 纯局域网生产编排（Nginx + Gateway + socket-proxy + Verdaccio）
│   ├── nginx/
│   │   └── dsh-portal.conf          # [一期规划] 必选 Nginx 配置（内网 HTTPS、300MiB 缓冲、WS 3600s 超时、限流）
│   ├── verdaccio/
│   │   ├── config.yaml              # [一期规划] 局域网离线私有 npm 源配置
│   │   └── index.json.example       # [一期规划] 局域网静态 DSH 插件市场索引模板
│   ├── firewall/
│   │   └── docker-user-egress.sh    # [一期规划] Ubuntu 宿主机 DOCKER-USER 出站白名单防火墙脚本
│   └── k8s/                         # [二期预留] Kubernetes agent-sandbox 部署清单参考目录
│
├── scripts/                         # 【契约体检与离线交付工具脚本】
│   ├── verify_dsh_contract.py       # [一期规划] 编码前自动化契约体检与容量基线采集脚本
│   ├── build_dsh_image.sh           # [一期规划] 读取 versions.env 构建锁版本离线 DSH 镜像
│   ├── export_offline_bundle.sh     # [一期规划] 联网环境一键导出 5 个镜像 tar + 配置 + Verdaccio 缓存包
│   └── import_offline_bundle.sh     # [一期规划] 断网 Ubuntu 一键 docker load 导入并拉起全套服务
│
├── data/                            # 【宿主机外挂运行数据】（.gitignore 忽略，绝不打入容器镜像）
│   ├── openharness.db               #   SQLite 数据库（账号、角色、操作审计表）
│   └── presets/                     #   各岗位角色预设目录（default/、dev/ 等，含 preset.yaml 与 skills/）
│
└── docs/                            # 【项目文档与 Obsidian 知识库 Vault】（直接用 Obsidian 打开此目录）
    ├── .obsidian/                   #   Obsidian 配置（.gitignore 忽略 workspace*.json 防 Git 噪音）
    ├── index.md                     #   [一期规划] 知识总地图：每篇 wiki 一行摘要 + [[双链]] + 代码路径（新 Agent 必读）
    ├── status.md                    #   [一期规划] 实时进度接力棒：<50 行，记录当前层级与下一步精确入口（新 Agent 必读）
    ├── log.md                       #   [一期规划] 追加式演进时间线（日期 + 任务 + 变更的知识页）
    ├── raw/                         #   【只读原始大文档】人类归档，Agent 只读不改
    │   ├── openWebHarness-v1.md           # 本文档（立项与架构基线）
    │   └── openWebHarness-v1-dev-order.md # 分层解耦开发顺序计划
    ├── wiki/                        #   【Agent 维护的原子知识页】每篇 50~150 行，带 YAML frontmatter + [[双链]]
    │   ├── contracts/               #     外部契约、编码铁律与前置实测记录（upstream_contract_notes / capacity_and_security）
    │   ├── layers/                  #     对应各开发层的接口边界与依赖卡（不抄实现代码，只指源码路径）
    │   ├── decisions/               #     ADR 架构决策记录（防止新 Agent 推翻已拍板方案）
    │   └── pitfalls/                #     开发与实测踩坑库（持续反哺沉淀）
    └── guides/                      #   【对外正式交付手册】面向内网运维与二次集成
        ├── offline_lan_deploy.md          # 纯局域网离线交付、Verdaccio 依赖同步与 Nginx HTTPS 手册
        └── auth_and_k8s_migration.md      # 后期切企业 SSO 与迁移 K8s 的对接指南
```

#### 目录模块与架构层功能映射速览

| 目录 / 模块 | 对应架构层（第 4 章） | 核心功能职责 | 规划归属 |
| :--- | :--- | :--- | :--- |
| `AGENTS.md` & `docs/`（Obsidian Vault） | 研发协作与知识闭环 | 单一文档真源：用 `index.md`/`status.md` 实现新 Agent 最小上下文接力，`raw/` 冻结原始方案，`wiki/` 沉淀双链契约/决策/踩坑，`guides/` 承载对外交付手册 | 一期规划 |
| `deploy/nginx/` | 4.1 接入层 | 必选 Nginx 模板：承接内网 HTTPS、300 MiB 上传缓冲、WS 超时、SSE 关闭缓冲、登录限流与 `X-Forwarded-Proto` 透传 | 一期规划 |
| `gateway/app/{main,config}.py` | 4.2 控制面 | 单 Worker 异步应用中枢、Pydantic 强校验配置、生命周期启动对账与后台 `Reaper` 调度 | 一期规划 |
| `gateway/app/auth/` | 4.3 认证授权 | `AuthProvider` 解耦接口、`LocalDBAuth`（`to_thread` 哈希）、不透明会话 Cookie 与 `same_origin` 防跨站；预留企业 SSO 适配器 | 一期规划 / 二期预留 |
| `gateway/app/presets/` | 4.4 预设注入 | 解析岗位预设、生成只读 `cordis.patch.yml`（内网模型 + HTTP MCP + 离线市场源）与受管 Skills 挂载；二期扩模板容器与快照 | 一期规划 / 二期预留 |
| `gateway/app/runtime/` | 4.5 运行时调度 & 4.7 回收治理 | `RuntimeBackend` 抽象、`DockerBackend`（全量 `to_thread`、`/favicon.svg` 探活、硬配额）、日志抓 `?token=`、`session/list` 防误杀探测与 `Reaper` 两级回收 | 一期规划 / 二期预留 |
| `gateway/app/proxy/` & `routes/proxy.py` | 4.6 代理层 | `/u/<user>/` HTTP/SSE/WS 透明转发、HTTP/WS 双 Authority 免密握手、原始 `??` Query 保真、SSE 15s 保活与 WS 背压清理 | 一期规划 |
| `deploy/firewall/` & `docker-compose.lan.yml` | 4.8 安全边界 | `docker-socket-proxy` 白名单编排（禁 `EXEC=1`）、容器隔离网段与 Ubuntu `DOCKER-USER` 四类目标出站白名单防火墙 | 一期规划 |
| `gateway/app/db/` & `data/` | 4.9 数据持久化 | 宿主机外挂 SQLite（WAL）与角色预设目录，配合每用户独立 Docker Named Volume（`/home/node/.dsh`）实现升级与休眠零丢数据 | 一期规划 |
| `docker/`、`deploy/verdaccio/`、`scripts/` | 4.10 离线交付 | 锁版本多阶段全量 DSH 镜像与网关镜像构建、Verdaccio 离线私有源 + 静态 `index.json`、一键离线 `.tar` 导出/导入与契约体检 | 一期规划 |
| `routes/{health,admin}.py` & `docs/wiki/contracts/` | 4.11 可观测 | `/healthz` 与 `/readyz` 分离探针、无凭据脱敏结构化日志、SQLite 操作审计、最小只读运维视图与前置容量基线记录 | 一期规划 |

---

## 四、技术实现（按 11 层逐层展开）

> **阅读提示**：以下 11 个层次中，所有数字均按出处显式标注为 `[实测值]`、`[上游锁定值/官方上限]`、`[规划配置值]`、`[预估区间]` 或 `[待实测]`。

---

### 4.1 接入层

- **技术选型**：**Nginx 1.26+**（以官方稳定版镜像打入离线交付包，**必选前置组件**）。
- **实现什么功能**：解决「浏览器安全上下文兼容、大文件上传与长连接稳定性、入口防刷」问题。统一承担内网 HTTPS（TLS 终结）、大请求体缓冲、WS 长连接保活超时、登录接口限流以及向后端规范透传客户端协议头。
- **关键细节与约束**：
  - `client_max_body_size 300m`：对齐 DSH 默认单次请求体上限 `300 MiB` `[上游官方上限]`，防止用户在原生界面上传较大文件或上下文时被网关层截断；
  - **【核心防坑】网关自身请求体上限必须显式 ≥ 300 MiB**：上游示例网关默认 `MAX_BODY_MB=32`（即 `max_body_bytes=32*1024*1024`）`[上游锁定值]`，自研网关若沿用该默认值，会先于 Nginx 以 `413` 截断大上传，报错位置误导排查。须在 `.env` / `docker-compose.lan.yml` 与 `gateway/app/config.py` 默认值中将 `MAX_BODY_MB` 与 Nginx 对齐为 `300`，并在运维手册写明上传链路三层校验：**Nginx 缓冲 → 网关 `MAX_BODY_MB` → DSH 上限**；
  - 强制透传 `X-Forwarded-Proto $scheme` 与 `Host $http_host`：DSH 对 `/api` 与 `/api/remote.mux` 实施严格的 Origin（源站）协议围栏，HTTPS 场景下若缺失 `X-Forwarded-Proto: https`，页面虽能打开但所有 API 将返回 `403` `[上游源码核实]`；
  - WS 代理配置 `proxy_http_version 1.1`、`Upgrade`/`Connection` 头以及 `proxy_read_timeout 3600s` `[规划配置值]`，同时对 SSE 路径关闭响应缓冲（`proxy_buffering off`）；
  - 入口对 `/login` 实施按源 IP 限流（例如每分钟 `30` 次 `[规划配置值]`，对齐上游默认 `AUTH_RATE_LIMIT=30`）。
- **为什么这样选**：
  - Python 进程不应承担 TLS 加解密和慢速客户端上传缓冲；把网络边界脏活交给 Nginx，Python 只需面对内网中行为良好的干净连接；
  - 相比纯内网 `http://<IP>` 访问，Nginx 配合内网自签 CA（证书颁发机构）或企业内网证书提供 HTTPS，能一举规避浏览器非安全上下文下 `Secure` Cookie 失效及 `crypto.randomUUID` 缺失等前端隐患；
  - 为未来千人级并发保留演进通道：若将来面临大规模同时重连风暴，可将热路径代理下沉至多进程 Nginx（`auth_request` 模式），架构无须重做。

---

### 4.2 控制面

- **技术选型**：**Python 3.12**（基础镜像锁定 `python:3.12-slim` `[上游锁定值]`）+ **FastAPI >= 0.115**（底层为 Starlette，与上游 `gateway.py` 同源）+ **Uvicorn** + **`uvloop`**（通过 `uvloop; sys_platform != 'win32'` 条件声明，保证 Windows 开发与 Ubuntu 生产一套依赖）+ **Pydantic Settings >= 2.7**。
- **实现什么功能**：解决「用户认证、角色预设组装、容器生命周期调度、代理路由协调与后台回收」的中枢编排问题，作为整个平台的唯一大脑，并以标准 Docker 镜像形态随离线包交付。
- **关键细节与约束**：
  - **16 核 Docker Linux 容器实测性能基线**（单线程最小 WS 回显中继，200 并发乒乓最坏纯转发负载）：

    | 中继实现 | 200 连接 × 1 KiB 吞吐 | 200 连接 × 16 KiB 单向带宽 | 1000 连接瞬时同时涌入 |
    | :--- | :--- | :--- | :--- |
    | Python 3.12（默认 asyncio） | 约 `8,500` 帧/秒 `[实测值]` | 未测 | 未测 |
    | **Python 3.12（`uvloop`）** | **约 `11,900–13,400` 帧/秒 `[实测值]`** | **约 `69–79` MB/s `[实测值]`** | `65` 个失败，约 `54` 秒稳住 `[实测值]` |
    | Node 24 | 约 `16,000` 帧/秒 `[实测值]` | 约 `85` MB/s `[实测值]` | 全部成功，约 `21` 秒 `[实测值]` |
    | Nginx（1 worker） | 约 `33,100` 帧/秒 `[实测值]` | 约 `57` MB/s `[实测值]` | 未测 |

  - **单 Worker 异步铁律**：一期局域网数百人规模固定运行 **1 个 Uvicorn Worker**，彻底规避多进程下内存级活跃时钟、并发锁与握手缓存分裂；同时规定 **所有同步阻塞调用（`docker-py` API、密码哈希计算）严禁直接在事件循环线程执行，必须统一包裹 `asyncio.to_thread()`**；
  - 网关自身运行于独立容器，使用 `PYTHONDONTWRITEBYTECODE=1` 并关闭 Uvicorn 默认访问日志（`--no-access-log` `[上游实践]`），防止路径或参数里的敏感信息落盘。
- **为什么这样选**：
  - 网关本质是 I/O 密集控制面与流式转发，几百人在线流式输出峰值仅在数千帧/秒量级 `[预估区间]`，Python + `uvloop` 拥有 4 倍以上性能余量；真正决定用户等待体感的是 DSH 容器冷启动（约 `5~10` 秒 `[待实测]`），而非语言差异；
  - 与上游 `gateway.py` 生态一致、`docker-py` 是最成熟的 Docker 客户端、Pydantic 的**运行时强校验**对防止配置注入与代理参数出错极具价值；Node 24 仅快 20%~30% 却要放弃全套 Python 生态，Go 则显著拖慢控制面迭代速度，均不划算。

---

### 4.3 认证授权

- **技术选型**：抽象 **`AuthProvider`** 接口 + 一期实现 **`LocalDBAuth`**（SQLAlchemy Async 2.0 + `aiosqlite`）+ 服务端不透明会话 Cookie。密码哈希默认 **`scrypt`**（Python 标准库，零外部依赖，离线打包最稳）`[规划配置值]`；前置验证若确认 `argon2-cffi` 可离线打包，则切换 **`argon2id`**（OWASP 首选）——二者均经 `asyncio.to_thread()` 执行 `[待实测：argon2-cffi 离线打包]`。
- **实现什么功能**：解决「开箱即用多用户登录与角色管理」以及「未来零痛点切换企业外部认证体系」的双重问题，杜绝越权访问他人容器。
- **关键细节与约束**：
  - **解耦边界**：控制面、预设注入与代理层**只认标准化的 `UserIdentity(user_id, username, role, is_admin)` 对象**，绝不直接查本地用户表；
  - **DNS-1123 标识归一化**：`user_id` 直接用于路径 `/u/<user>/` 与容器/卷命名，强制校验或哈希映射为仅含小写字母、数字和 `-` 的安全标签（长度上限 `59` 字符，对齐上游 `MAX_USER_LEN = 63 - len("dsh-")` `[上游锁定值]`），兼顾未来 K8s 对象命名规则；
  - **不透明会话 Cookie**：浏览器 Cookie 仅存放 32 字节随机 Session ID，用户信息与过期时间留存服务端（默认 `7` 天 `[规划配置值]`）；开启 `COOKIE_SECURE=true` 时自动使用 `__Host-openharness_session` 名称（HTTPS 下钉死 `Path=/` 且无 `Domain`），纯 HTTP 开发调试必须显式配置 `ALLOW_INSECURE_COOKIES=true` 才允许启动（防误配上线）`[上游安全实践]`；
  - **防跨站与防枚举**：登录失败统一返回 `401`（不区分账号不存在还是密码错）；所有基于 Cookie 的写操作（`POST/PUT/PATCH/DELETE`）与 WS 升级连接必须通过 `same_origin()`（核对 `Origin`/`Referer` 与 `Host` 一致，防范 CSWSH 跨站 WebSocket 劫持）；
  - **线程池隔离**：密码校验计算强制经 `asyncio.to_thread()` 执行，防止并发登录瞬间阻塞在线代理。
- **为什么这样选**：一期无需等待企业 IT 排期对接单点登录即可立即在局域网投产；而严格的 `AuthProvider` 抽象保证后期切换至 `ProxyHeader`（前置认证网关透传）、JWT（JSON 网络令牌）或 OIDC（开放身份认证协议）时，仅需替换认证适配器配置，下游调度、预设、代理与回收代码零修改。密码哈希先选 `scrypt` 是为离线单机交付的零依赖稳健性，同时保留升级 `argon2id` 的口子。

---

### 4.4 预设注入

- **技术选型**：**`PresetInjector`** 模块 + DSH 官方 **`--patch cordis.patch.yml`** 叠加配置机制 + **PyYAML** 校验 + 容器启动脚本 `entrypoint.sh` 分层挂载同步。
- **实现什么功能**：解决「平台统一配置内网大模型（用户无感）、按岗位角色灵活下发 Skills 与内网 MCP、且更新预设绝不覆写老用户个人数据卷」三大核心痛点（P4、P5）。
- **关键细节与约束**：
  - **统一模型注入采用官方标准方式**：通过只读挂载生成的 `cordis.patch.yml`，配置 `dsh-llm-pi-ai` 自定义 provider（声明 `api: openai-completions`、`baseURL`、`apiKeyEnv`、可用模型列表及按需开启的 `compat.*` 兼容开关），**而非猜测非标准环境变量** `[DSH 官方文档核实]`；须在运维规范中注明：用户个人卷内手动保存的凭据优先级高于平台 `--patch` 注入；模型端点精确字段以前置验证导出的配置树为准 `[待实测]`；
  - **Skills 非侵入分层合并（机制在前置验证二选一定案）** `[待实测]`：
    - **候选一（只读挂载 + `customSkillDirs`）**：宿主机角色 Skills 目录只读挂载至容器，通过 DSH 的 `customSkillDirs` 配置指向该目录，从机制上保证绝不写入个人卷；
    - **候选二（受管命名空间重建）**：`entrypoint.sh` 启动时仅清理并重建 `$DSH_HOME/skills/managed-*` 前缀目录，与用户自建 Skill、工作区、聊天记录隔离——此方案是「个人卷零覆写红线」的**受管命名空间例外**，且依赖覆盖上游镜像 ENTRYPOINT，须在前置验证确认其可行性与副作用（是否会误删用户同名 `managed-*` Skill）后定案；
  - **纯局域网 MCP 铁律**：所有公共 MCP（数据库、工单、内网文档等）统一以局域网 **`streamable-http`** 微服务形式部署，在 `cordis.patch.yml` 中按角色下发地址与角色鉴权 Header；**严禁在无网环境配置会触发 `npx -y` 在线拉包的 `stdio` MCP**；
  - **插件注入的一期/二期务实切分**：核实 DSH 插件安装落盘在用户个人卷内的 `$DSH_HOME/profiles/web/`（独立 pnpm 工程，无法只读挂载），且插件市场依赖 `dsh-plugin-market.indexes`（指向静态 `index.json`）与 `dsh-plugin-manager.registry`（指向局域网 Verdaccio）。因此**【一期 MVP】**只做 Skills + MCP + 离线市场索引/仓库地址注入，公共基础插件预烘进底座镜像（只对新用户卷生效，已有用户卷补装属二期 `[待实测：构建期能否执行安装命令]`）；**【二期】**再按需实现管理员模板容器 `/t/<role>/` 所见即所得调试、纯净快照发布与回滚（严禁 `docker commit` 脏容器）及老用户卷增量补装策略。
- **为什么这样选**：将易变配置（模型、Skills、MCP）与重资产底座镜像解耦，增改一个 Skill 或 MCP 仅需更新宿主机几 KB 配置文件并重启容器即可生效，无需重新构建和在离线局域网搬运数 GB Docker 镜像；同时从根源杜绝「发版洗掉员工个人数据」的事故。

---

### 4.5 运行时调度

- **技术选型**：抽象 **`RuntimeBackend`**（全异步接口）+ 一期实现 **`DockerBackend`**（基于官方 **`docker-py >= 7.1`**）+ 预留 **`K8sBackend`** 桩代码（对应 `kubernetes-sigs/agent-sandbox` `v1.0.10`）。
- **实现什么功能**：解决「按用户按需创建/启动/复用/停止/清理隔离容器、统一资源配额、跨平台开发部署一致性，以及未来平滑迁移 K8s 集群」问题（P1、P8）。
- **关键细节与约束**：
  - **全量线程池封装**：`docker-py` 为同步客户端，所有调用（`containers.run/get/list/start/stop/remove/logs`、`volumes.create`）必须全部封装在 `asyncio.to_thread()` 中，绝不在事件循环直接调用；并发信号量默认上限 `4` `[规划配置值]`，防止瞬时大量建容器压垮宿主机磁盘 I/O；
  - **容器命名与统一标签**：容器命名为 `dsh-user-<sanitized_user_id>`，强制打标 `managed-by=openharness`、`openharness.user=<uid>`、`openharness.role=<role>`、`openharness.created-at=<ts>`，网关仅操作自带标签的受管容器，绝不误伤宿主机其他业务容器；
  - **就绪探活路径**：容器启动后轮询 **`GET /favicon.svg`** 判断 DSH HTTP 服务是否就绪（不能探 `/`，因未握手前 `/` 恒返回 `401` `[上游契约核实]`）；
  - **跨平台双网络模式**：统一用 `docker.from_env()`（生产支持通过 `DOCKER_HOST` 指向 `docker-socket-proxy`）连接引擎；支持 `host_port`（Windows 本机开发随机端口映射 `127.0.0.1:<port>`）与 `docker_network`（Ubuntu 生产同网段直连 `http://dsh-user-<uid>:3080`，不暴露容器端口到宿主机）配置切换；
  - **单容器硬配额与容量基线**：默认配置单容器上限 `mem_limit=2g`、CPU `2` 核、`pids_limit=256` `[规划配置值]`；最终生产 `MAX_RUNNING_CONTAINERS` 上限**禁止拍脑袋拍定**，必须在编码前实测 DSH 容器空闲内存与跑任务峰值内存后，按 `可用物理内存 × 0.7 ÷ 单容器峰值内存` 公式标定 `[预估]`（系数取保守值 `0.7`，预留宿主机/网关/文件系统缓存开销，并在前置验证中校准）；
  - **DSH 禁止监听 `0.0.0.0` 适配**：`entrypoint.sh` 沿用上游逻辑动态探测容器首个非回环 IPv4（无网诊断回退 `127.0.0.1`），并向 `dsh web` 显式传入 `--public-url` 与 `--trusted-host`。
- **为什么这样选**：一套 `DockerBackend` 代码即可在 Windows 开发机与 Ubuntu 局域网服务器无修改运行，省去维护跨平台兼容分支的成本；严格隔离在 `RuntimeBackend` 之后，使得未来业务增长迁移至 K8s `agent-sandbox` 时无需改动认证、预设、代理和业务路由。

---

### 4.6 代理层

- **技术选型**：**`httpx.AsyncClient`**（流式 HTTP 与 SSE 代理）+ **`websockets >= 14.0`**（全双工 WS 代理）+ 服务端免密握手模块 `handshake.py`。
- **实现什么功能**：解决「用户免二次登录无缝进入原生 DSH、完整保留原生插件路径与实时终端流、且高刷屏输出不撑爆网关内存」问题（P6）。
- **关键细节与约束**：
  - **路由前缀采用 `/u/<user>/`**（`/u/<user>` 自动 `308` 补斜杠，二期管理员模板用 `/t/<role>/`）：上游实证 DSH 前端采用相对 URL 且 `--public-url` 原生支持挂载前缀；采用前缀模式让管理员可同浏览器并行打开 `/u/admin/` 与二期 `/t/dev/` 互不顶号，并可直接复用上游 `Location` 重写逻辑；
  - **Launch Token 日志抓取引擎**：扫描容器日志尾部最多 `2000` 行 `[上游默认配置]`，按正则 `dsh web:\s+(?P<url>https?://\S+)` 提取**最后一条**匹配记录（防止容器重启后命中旧凭证）；服务端请求 `/?token=...` 截获 `Set-Cookie: dsh-auth-*` 并缓存，浏览器永不接触一次性令牌与上游 Cookie；若上游返回 `401` 则自动清缓存强制重握并重放一次；
  - **【核心防坑 1】原始 Query 严禁重编码**：DSH 合并模块请求形如 `plugins/??@deepseek-ai/dsh-client-modules/client.js`，必须原样按字节透传（仅剥离 `token=` 参数），若经过 `parse_qsl`/`urlencode` 会将 `?` 转为 `%3F` 引发 404 白屏 `[上游源码核实]`；
  - **【核心防坑 2】HTTP 与 WS 双 Authority 握手**：DSH 将 `dsh-auth-*` Cookie 与握手时的 `Host` 绑定，而 `websockets.connect` 会以拨号地址作为 `Host`；因此 HTTP 通道用浏览器 `Host` 握手缓存，WS 通道（如 `/api/remote.mux`）必须用容器拨号地址 `<ip>:<port>` 单独握手缓存，且不向上游转发 `Origin` 头（同源校验已在网关入口完成）`[上游源码核实]`；
  - **SSE 保活与 WS 双向背压控制**：
    - 剥离全部客户端伪造的 `X-Forwarded-*`、`X-Auth-Request-*`、`Forwarded` 与逐跳头；
    - 流式 HTTP/SSE 连接设置读超时 `read=None`（防止长对话/HMR 通道被误断）；对无 `Content-Length` 的 `text/event-stream` 采用有界队列（上限 `64` 块 `[上游锁定值]`）+ 每 `15` 秒 `[上游锁定值]` 补发 `: keepalive\n\n` 注释帧；
    - WS 单帧上限 `16 MiB` `[上游默认上限]`，单用户并发在途请求上限 `32` `[上游默认上限]`；双向转发采用严格背压与 `FIRST_COMPLETED` 任务组，任一端断连立即取消对端协程并无 `await` 原子释放并发槽位（客户端中途断开静默返回 `499`，不刷错误堆栈）。
- **为什么这样选**：逐条吸收了上游 `gateway.py` 历经实战踩坑沉淀的全部 DSH 协议细节，同时将其从约 2,230 行单文件拆解为可独立单测的模块化代理层，在保证原生体验 100% 不失真的前提下守住内存与并发安全底线。

---

### 4.7 回收治理

- **技术选型**：后台异步协程 **`Reaper`** + 活跃追踪器 **`ActivityTracker`** + DSH 内部 RPC 探测（`POST /api/session/list`）。
- **实现什么功能**：解决「单机多用户内存耗尽、网关重启遗留僵尸容器、以及误杀后台长任务」三大运维难题（P7）。
- **关键细节与约束**：
  - **防误杀探测铁律**：每次准备休眠容器前，除检查 HTTP/WS 最后活跃时间与在途请求数（`in_flight == 0`）外，**必须**向容器发起 `POST /api/session/list`（载荷 `{"type":"client-request","rpcId":"openharness-probe","method":"session/list","payload":{"args":{"_request":{}}}}`，超时 `5` 秒 `[上游默认配置]`）；只要任意 session 返回 `running: true`，或者探测超时/报错/返回结构不识别（**Fail-Closed 故障闭锁**），本轮**一律跳过不关机**；
  - **一期两级回收 + 重启对账**：
    1. **空闲休眠**：空闲超过 `IDLE_STOP_MINUTES`（默认 `30` 分钟 `[规划配置值]`）且 `session/list` 确认完全空闲 → `container.stop()` 释放全部 CPU 与内存，**个人命名卷完整保留**；用户下次访问自动 `start` 秒级唤醒；
    2. **停机清壳**：容器停机超过 `STOPPED_REMOVE_HOURS`（默认 `24` 小时 `[规划配置值]`）→ `container.remove()` 删除容器壳，**仍保留个人卷**；用户回归时基于当前最新底座镜像与最新角色预设重建并挂回原卷（顺带实现无痛升级）；
    3. **启动对账（Startup Reconcile）**：网关每次启动自动扫描所有带 `managed-by=openharness` 标签的存量容器并重置活跃时钟纳入巡检（巡检间隔默认 `60` 秒 `[规划配置值]`），杜绝网关重启产生失控僵尸容器；
  - **二期演进边界**：满载并发上限时的 **LRU 驱逐**（驱逐前同样必过 `session/list` 探测）、压低冷启动等待的**轻量级预热池**，以及可选过期清卷策略均明确归属**【二期】**。
- **为什么这样选**：单靠「网页无流量」判断空闲在智能体场景下是致命缺陷（用户常提交任务后关闭标签页）；复用上游已验证的 `session/list` 探测结合两级「保卷回收」，既能大幅提升单机承载密度，又能保证业务连续性与零数据丢失。

---

### 4.8 安全边界

- **技术选型**：**容器非 root 硬隔离** + **Ubuntu `DOCKER-USER` 防火墙出站白名单** + **`tecnativa/docker-socket-proxy`**（白名单代理，禁 `EXEC=1`）+ **局域网模型网关受限入口** + 可选 **gVisor（`runsc`）**（二期）。
- **实现什么功能**：解决「智能体在容器内执行不可信代码时可能穿透内网、窃取全局模型密钥、或通过网关接管宿主机」的纵深防御问题（P2、P4）。
- **关键细节与约束**：
  - **正面化解 DSH 命令沙箱与加固容器冲突（零改 DSH 源码）**：DSH 内置 `DSH_PERMISSION_MODE`（默认 `workspace-write`）依赖 Linux `bubblewrap` 或 `Landlock`；在去特权加固容器中两者往往不可用，导致 Agent 每条 bash 报 `SANDBOX_UNAVAILABLE` `[上游文档核实]`。编码前须在目标 Ubuntu 主机实测 `bwrap --ro-bind / / true` 与 Landlock；若不可用则明确采用**「容器即边界」**（容器内将沙箱设为 `danger-full-access`，安全边界全部上移至外层容器与网络）。同时由于 DSH 原生将 `sandboxMode`（沙箱）与 `approvalPolicy`（审批）拆为两个独立旋钮并开放 `ctx.approval` 插件扩展点，若企业需保留交互式命令审批或细粒度命令规则（如社区 `dsh-permission-rules` 插件），可完全通过配置或标准插件实现，**一行 DSH 源码不改**；
  - **【必配】出站网络白名单**：绝不能仅靠一个「独立 Docker 网段」就认为安全——`danger-full-access` 容器默认仍可访问整个局域网。必须在 Ubuntu 宿主机配置 `DOCKER-USER` iptables/nftables 规则，对用户容器子网实施**默认拒绝出站**，**仅白名单放行 4 类目标**：① 局域网大模型网关、② Verdaccio 离线插件源、③ 指定内网 HTTP MCP 微服务、④ 内网 DNS；封死访问网关管理口、宿主机其他端口及公司其他内网业务网段；
  - **`docker-socket-proxy` 诚实边界与最小开关集**：网关采用 DooD 模式（禁用慢且隐患多的 DinD 套娃），通过 `docker-socket-proxy` 仅开放 `CONTAINERS=1`、`POST=1`、`ALLOW_START=1`、`ALLOW_STOP=1`、`VOLUMES=1`、`IMAGES=1`（具体最小集在前置验证实测锁定），**严禁开启 `EXEC=1`**（因 `socket-proxy` 仅按 URL 前缀过滤不审请求体，开 `EXEC=1` 会令 `/exec` 波及宿主机所有容器）。同时坦诚写明安全定级：**网关作为容器编排控制面，被攻破的风险接近宿主机高权限，必须按企业核心内网设施严格管控访问面**；
  - **模型密钥暴露面治理**：注入容器的环境变量对容器内用户和智能体进程客观可见。严禁把高权限公司总密钥直接注入容器；**一期**必须在局域网模型网关（OneAPI / LiteLLM / Nginx）侧提供**受限专用子 Key 或仅对容器子网开放的无密钥受限专口**，把额度上限控制在模型网关侧；**二期**再升级为按角色/用户精细分发独立限流 Token；
  - **高敏场景兜底（二期）**：若企业安全合规要求内核级强隔离，可在目标 Ubuntu 宿主机离线安装 **gVisor（`runsc`）**，在 `DockerBackend` 配置 `runtime="runsc"` 即可零代码改造升级。
- **为什么这样选**：不靠纸面口号「假设容器很安全」，而是针对智能体执行任意代码的真实攻击面，从容器权限、内网出站、宿主机 Socket、模型密钥四条路径逐一设卡，明确每道防线的真实能力与边界。

---

### 4.9 数据持久化

- **技术选型**：**宿主机外挂卷**（承载控制面 SQLite 数据库与角色预设目录）+ **Docker 命名卷（Named Volume）**（每用户独立 `dsh-home-<sanitized_uid>:/home/node/.dsh`）。
- **实现什么功能**：解决「网关镜像升级不丢账号与预设配置、用户容器休眠/删壳/升级镜像不丢代码与已装插件、以及 Windows 与 Ubuntu 挂载权限兼容」问题（P5、P7、P8）。
- **关键细节与约束**：
  - **控制面零状态进镜像**：`data/openharness.db`（开启 SQLite WAL 模式提升并发读性能）与 `data/presets/` 强制挂载宿主机持久化目录，绝不打入网关镜像层；SQLAlchemy Async 抽象保证未来上 K8s 仅改连接串即可切换 PostgreSQL；
  - **单一用户命名卷承载全量个人状态**：上游镜像将 `DSH_HOME=/home/node/.dsh`、`HOME=/home/node/.dsh/workspace`、`PNPM_HOME=/home/node/.dsh/workspace/.local/share/pnpm` 全部收敛在 `/home/node/.dsh` 下 `[上游 Dockerfile 核实]`；使用 Docker Named Volume 由引擎自动处理非 root（`node` 用户）属主权限，彻底消除 Windows 开发正常、部署到 Ubuntu 报 `Permission denied` 的经典权限坑；
  - **个人卷零覆写红线**：更新角色预设或回收容器壳时，永远只动只读挂载层（或前置验证定案的受管 `managed-*` 命名空间），绝不删除或整卷覆写用户命名卷（卷清理仅限管理员显式触发）；
  - **磁盘容量监控**：由于每个安装过插件的用户卷内都会包含一份 `$DSH_HOME/profiles/web/node_modules`，编码前需实测单卷磁盘基准，生产需为 `/var/lib/docker/volumes` 预留充足磁盘并配置水位告警。
- **为什么这样选**：在单机离线局域网架构下，SQLite + Named Volume 零外部数据库运维负担、备份仅需定期同步宿主机目录与卷，且与后续 K8s PVC（持久化卷声明）模型一一对应。

---

### 4.10 离线交付

- **技术选型**：**多阶段离线 `Dockerfile`**（锁死 `versions.env` 中的上游版本与镜像 SHA-256 摘要）+ **Verdaccio 私有 npm 仓库 + 静态插件 `index.json`** + **`docker save / load` 离线整包脚本** + **`.gitattributes`（强制 LF 换行）**。
- **实现什么功能**：解决「联网环境开发构建，拷贝进无互联网纯局域网后一键可复现部署，且断网仍能正常启动 DSH 与安装插件」问题（P3）。
- **关键细节与约束**：
  - **版本单源锁死**：所有上游版本统一锁定于 `docker/dsh/versions.env`（当前：`DSH_VERSION=dsh-v0.2.2-rc.5`、`DSH_COMMIT=9c2670d3bce5275e0d1610272958121af87787bb`、`PNPM_VERSION=11.28.5`、`node:24-trixie-slim` 摘要锁定 `[上游锁定值]`），构建期强制比对 Git Commit SHA 防静默漂移；
  - **构建期全量固化，运行时零联网**：运行镜像内置 `node`、`pnpm@11.28.5`（经 `corepack prepare` 构建期激活）、`git`、`ripgrep`、`jq`、`yq`、`curl`、`python3`、`tini`、`bubblewrap`，杜绝容器启动时触发任何 `npx`/`npm`/`apt` 外网请求；
  - **离线插件市场闭环**：联网期将企业评审通过的 DSH 插件及**全部传递依赖**预拉入 Verdaccio 存储目录，并生成静态 `index.json` 由内网 Nginx/Verdaccio 提供静态访问；通过 `cordis.patch.yml` 配置 `dsh-plugin-market.indexes` 与 `dsh-plugin-manager.registry`；`--patch` 能否打开插件索引开关 `[待实测]`；
  - **全套离线交付包（`export_offline_bundle.sh`）**：一键打包导出现网构建完成的 5 个镜像（`openharness-dsh`、`openharness-gateway`、`nginx`、`docker-socket-proxy`、`verdaccio`，预计整包体积约 `2~5 GB` `[预估区间]`）+ `docker-compose.lan.yml` + 预设与防火墙脚本 + Verdaccio 缓存包；局域网 Ubuntu 服务器只需预装 Docker Engine 与 Docker Compose 插件，执行 `import_offline_bundle.sh` 即可离线拉起；
  - **内网特殊限制备忘**：DSH 内置 `web_fetch` 工具会主动拒绝私网地址；联网开发机如配置了代理，需注意 `NO_PROXY` 不支持 CIDR 网段写法，须按主机名逐一列出内网模型网关地址 `[核实结论]`；DSH 读取插件详情时会访问 npm 文件 CDN，离线下这些请求会超时，前置验证量化其对插件页的影响，必要时调小超时 `[待实测]`。
- **为什么这样选**：离线环境最大的运维灾难是在断网机器上现场编译装包；整包镜像化交付确保联网测试环境与局域网生产环境跑的是**逐字节一致的同一制品**，支持秒级回滚。

---

### 4.11 可观测

- **技术选型**：**标准健康/就绪探针（`/healthz`、`/readyz`）** + **JSON 结构化脱敏日志**（容器日志轮转默认 `10 MB × 3` `[规划配置值]`）+ **最小只读运维视图（`/admin/containers`）** + **SQLite 操作审计表**。
- **实现什么功能**：解决「故障快速定位、避免敏感凭据泄露进日志、实时掌握在线容器数与回收状态、以及为扩容提供真实数据依据」问题（P7）。
- **关键细节与约束**：
  - **探针职责分离**：
    - `GET /healthz`：纯进程存活检查，不触碰 Docker API 或数据库（防止 Docker 引擎瞬时抖动导致编排器误重启网关）`[上游实践]`；
    - `GET /readyz`：有界依赖检查（超时 `2` 秒 `[上游默认配置]`），验证数据库可读且 `docker-socket-proxy` 可响应，异常返回 `503`；
  - **日志严格脱敏**：绝不在日志或 `503` 错误响应体中输出 DSH Launch Token、用户密码、`dsh-auth-*` Cookie、模型 API 密钥或完整握手 URL；仅记录事件类型、脱敏用户标识、容器状态与耗时；
  - **核心运行指标**：只读运维视图与日志暴露在线运行容器数、休眠容器数、活跃会话数、每用户最近活跃时间、`session/list` 探测跳过次数、WS 在途连接数及宿主机内存/卷空间提示；二期可直接暴露 `/metrics` 对接 Prometheus；
  - **操作审计**：登录、容器创建/休眠/清壳/删除、预设变更等写操作进入 SQLite 审计表，留存周期与访问权限由企业侧确认（见 0.4 拍板项 6）。
- **为什么这样选**：一期不引入重型监控全家桶增加离线包体积与运维负担，先用极简高价值的探针、脱敏日志、操作审计与最小只读视图覆盖 90% 的日常排障和容量观察需求。

---

## 五、里程碑与验收标准

> **工期说明**：全新仓库从零启动。正式编码前安排 **1~2 天前置验证**，把所有 `[待实测]` 项验证收口后，一期 MVP 预估单人 **2~3 周（约 15~18 个工作日）`[预估区间]`**；二期在一期于纯局域网稳定运行并收集真实反馈后再启动。

### 5.1 启动前契约与容量摸底（预估 1~2 天 · 正式编码前必做）

> 以下十项实测验证全部完成并归档至 `docs/wiki/contracts/capacity_and_security.md` 后，一期工期才能从 `[预估区间]` 收紧为正式承诺工期。

| 环节 | 核心交付 | 可验证的验收条件 |
| :--- | :--- | :--- |
| **前置验证** | 1. 整理上游协议契约记录（`docs/wiki/contracts/upstream_contract_notes.md`）；<br>2. 编写并运行自动化契约体检脚本 `scripts/verify_dsh_contract.py`；<br>3. 产出目标 Ubuntu 主机沙箱与容量实测报告（`docs/wiki/contracts/capacity_and_security.md`）。 | 完成下方全部十项实测清单并通过记录归档 |

**编码前十项实测清单**（逐项对应正文中的 `[待实测]` 标注）：

1. **基础契约**：端口、启动令牌日志格式；`GET /favicon.svg` 返回 `200`、裸访问 `/` 返回 `401`；日志成功提取 `?token=` 并完成握手拿到 `dsh-auth-*`。
2. **子路径挂载**：`/u/<user>/` 前缀下页面、接口、WebSocket 全部可用。
3. **配置树导出**：用 `--dump-config` 导出配置树，确认模型端点、Skills 目录、插件索引、包仓库、权限模式（含 `sandboxMode` 与 `approvalPolicy` 独立配置键）的精确字段（`[待实测]` 收口点）。
4. **命令沙箱**：默认与加固容器下 `bwrap --ro-bind / / true` 与 Landlock 结果，拍板 `DSH_PERMISSION_MODE`。
5. **会话列表接口**：空闲与有任务运行时 `POST /api/session/list` 的返回包络（确认 `_request` 参数缺省会被拒）。
6. **插件与市场**：插件安装落盘位置、构建期能否安装、`--patch` 能否打开插件索引、断网下插件页超时表现、npm CDN 超时影响。
7. **零外网**：`--network none` 启动，确认启动与安装过程无外网请求。
8. **Cookie 兼容**：纯 HTTP 与自签 HTTPS 下 Cookie 与浏览器加密接口兼容性。
9. **容量基线**：DSH 空闲与跑任务时内存/CPU 占用、冷启动耗时、单卷磁盘占用，推导 `MAX_RUNNING_CONTAINERS`（容量系数 `0.7` 校准）。
10. **安全链路**：`docker-socket-proxy` 最小开关组合跑通 `create/start/stop/logs`；`DOCKER-USER` 出站白名单在目标主机生效；Skills 机制（只读挂载 + `customSkillDirs` vs `managed-*` 重建）二选一定案；`argon2-cffi` 离线打包可行性。

### 5.2 一期 MVP 交付里程碑（预估单人 15~18 个工作日）

| 里程碑 | 核心交付 | 可验证的验收条件 |
| :--- | :--- | :--- |
| **里程碑 1：核心骨架与解耦认证**（约 3 天）`[预估]` | 新仓库目录骨架、SQLite + SQLAlchemy Async 数据层、`AuthProvider` 抽象与 `LocalDBAuth`（密码哈希走 `to_thread`）、不透明会话 Cookie、登录页与基础用户/角色管理 API。 | 1. 单元测试覆盖登录、登出、防枚举 `401`、跨站写操作 `403` 及替换假 `AuthProvider` 契约通过；<br>2. 并发 20 次登录请求期间，旁路接口响应延迟无明显毛刺（验证无事件循环阻塞）。 |
| **里程碑 2：运行时调度与预设注入**（约 4 天）`[预估]` | `RuntimeBackend` 抽象、`DockerBackend`（全量 `to_thread`、硬配额、命名卷、`/favicon.svg` 探活）、`PresetInjector`（生成 `cordis.patch.yml` 注入统一内网模型 + 局域网 HTTP MCP + 离线源，以及受管 Skills 同步）。 | 1. 两个不同角色账号登录分别拉起独立容器，互不串号；<br>2. 用户零配置直接调用内网大模型完成多轮对话并触发角色专属 Skill/MCP；<br>3. 更新角色预设并重启容器后，老用户获得新 Skill，且原工作区代码、对话与自建 Skill 完整保留。 |
| **里程碑 3：高保真前缀代理与 Nginx 接入**（约 4 天）`[预估]` | `/u/<user>/` HTTP/SSE/WS 透明代理（保留 `??` Query、`Location` 改写、双 Authority 握手、SSE 15s 保活、WS 背压与断连清理）、启动过渡页、必选 Nginx 配置（内网 HTTPS、300 MiB 缓冲、WS 超时、限流，网关自身 `MAX_BODY_MB` 对齐 300 MiB）。 | 1. 经 Nginx HTTPS 访问 `/u/<user>/`，原生 DSH 界面、文件操作、PTY 终端、插件页全功能无 `403`/`404`；<br>2. 大于 `32 MiB` 的文件上传全链路通过不被网关 `413` 截断；<br>3. 专项背压测试：容器内持续高速输出大量日志时强制关闭浏览器标签页，网关内存平稳回落、后台上游连接与并发槽位清零释放。 |
| **里程碑 4：防误杀回收与安全隔离**（约 3 天）`[预估]` | `Reaper` 后台引擎（`POST /api/session/list` Fail-Closed 探测、空闲休眠、停机清壳保卷、重启标签对账）、`docker-socket-proxy` 编排、`DOCKER-USER` 出站白名单脚本与最小只读运维视图。 | 1. 触发耗时任务后立即关闭浏览器，超空闲阈值后 `Reaper` 探测到 `running: true` 跳过休眠，任务完整执行完毕；<br>2. 任务结束后超阈值自动 `stop` 释放内存，再次访问秒级唤醒数据无损；<br>3. 重启网关容器后自动接管存量受管容器，零僵尸残留；<br>4. 在用户容器内执行网络探测，仅能访问 4 类白名单地址，无法连通其他内网 IP 与宿主机管理口。 |
| **里程碑 5：离线全量镜像与断网交付验收**（约 3~4 天）`[预估]` | 锁版本离线全量 `docker/dsh/Dockerfile`（预烘基础插件与 `pnpm`）、网关镜像、Verdaccio + 静态 `index.json` 编排、`export_offline_bundle.sh` 与 `import_offline_bundle.sh` 及完整部署手册。 | 1. 在**完全拔网线/禁用外网路由**的 Ubuntu 测试机上执行一键导入脚本，5 个镜像全部 `docker load` 成功并拉起；<br>2. 全链路演练通过：登录 → 起容器 → 调内网大模型 → 调内网 HTTP MCP → 通过离线插件市场安装一款预缓存插件 → 重启容器后已装插件依然生效。 |

### 5.3 二期演进规划（一期稳定运行后按需立项，不计入一期承诺）

| 演进方向 | 核心交付 | 可验证的验收条件 |
| :--- | :--- | :--- |
| **管理员模板工作台** | 管理员 `/t/<role>/` 模板容器所见即所得编辑（与 `/u/admin/` 同浏览器并行）、提取纯净快照（`skills/` + `cordis.patch.yml` + 插件清单，严禁 `docker commit`）、版本审计与一键回滚（不经 `docker exec`）。 | 管理员在 `/t/dev/` 调试验证后一键发布新版本快照并可一键回滚，快照内不含任何临时 token 或对话缓存。 |
| **高级弹性与插件补装** | 老用户卷增量补装必装插件机制、满载并发上限 LRU 驱逐（仍过 `session/list` 探测）、轻量级容器预热池（将冷启动等待压至约 `1~2` 秒 `[预估]`）、管理员安全清卷接口。 | 达到 `MAX_RUNNING_CONTAINERS` 上限时能安全休眠最久空闲容器腾挪名额，且不中断活跃任务。 |
| **企业级集成与规模扩展** | 对接企业既有统一认证（`ProxyHeader` / JWT / OIDC）；按角色/用户精细分发模型限流 Token；千人级并发时落地 **Nginx `auth_request`** 数据面下沉或启用 `K8sBackend`（`agent-sandbox`）+ PostgreSQL + Redis `StateStore`；高敏场景可选 gVisor。 | 切换企业认证配置后零改代码生效；千人级并发重连压测零失败。 |

---

## 六、风险与应对

| 风险项 | 可能性 / 严重度 | 业务与技术影响 | 工程应对与兜底方案 |
| :--- | :--- | :--- | :--- |
| **R1. 上游 DSH RC 版破坏性变更与日志契约漂移** | 高 / 高 | DSH 处于 `v0.2.2-rc.5` 候选版，官方声明可能引入破坏性变更；若修改 `?token=` 日志格式、`/api/session/list` 结构或 `cordis.patch.yml` 语法，网关握手或回收探测将静默失效。 | 1. 通过 `versions.env` 严格锁死 DSH Commit SHA 与基础镜像 digest，绝不跟踪浮动 `latest` 标签；<br>2. 固化 `verify_dsh_contract.py` 自动化体检脚本，**未来每次升级版本前先在测试机全项通过再放行**；<br>3. `session/list` 探测默认 Fail-Closed（格式变更时宁可暂不自动休眠也不误杀任务），并支持配置开关临时降级。 |
| **R2. 去特权容器导致 DSH 命令沙箱不可用及内网横向渗透** | 高 / 极高 | 加固容器禁用特权后 `bubblewrap`/Landlock 常不可用，Agent 执行 bash 报 `SANDBOX_UNAVAILABLE`；若改为 `danger-full-access` 且无网络出站控制，恶意代码可扫描整个公司局域网。 | 1. 前置验证在目标 Ubuntu 主机实测 `bwrap` 与 Landlock 决定基线模式；<br>2. 采用「容器即边界」时，**强制配套宿主机 `DOCKER-USER` 出站白名单防火墙**（仅放行模型网关、Verdaccio、指定 MCP、DNS）+ 非 root + `cap_drop: ALL` + CPU/内存/PIDs 硬限制；<br>3. 高敏单位兜底方案（二期）：Ubuntu 宿主机离线部署 **gVisor（`runsc`）** 内核级沙箱。 |
| **R3. `docker-socket-proxy` 权限边界与控制面高权风险** | 中 / 极高 | 网关经 DooD 操控宿主机 Docker，`socket-proxy` 只按 URL 前缀过滤；若误开 `EXEC=1` 或网关自身出现远程代码执行漏洞，攻击面波及宿主机。 | 1. 严禁开启 `EXEC=1`，按前置验证实测锁定最小白名单开关；<br>2. 网关仅通过 Nginx 暴露必要端口，管理界面实施严格内网 IP 白名单与强认证；<br>3. 文档如实定级「网关属于高权限控制面」，并确保用户容器完全隔离、永不挂载 `docker.sock`；终极兜底可迁移至二期 K8s RBAC 命名空间隔离。 |
| **R4. 容器内模型 API 密钥暴露** | 高 / 高 | 任何注入用户容器环境变量的密钥，容器内的用户和智能体进程均可通过 `env` 读取；若注入公司总密钥存在盗用与刷爆配额风险。 | 1. **严禁下发全局高权总密钥**；<br>2. **一期兜底**：在局域网模型网关（OneAPI / LiteLLM / Nginx）配置**受限专用子 Key 或仅允许容器隔离网段访问的无密钥受限专口**，把总配额与审计控制在模型网关侧；<br>3. **二期升级**：按角色/用户分发独立限流 Token。 |
| **R5. 单 Worker 事件循环阻塞与 WS 背压内存泄漏** | 中 / 高 | 同步 `docker-py` 或密码哈希阻塞主线程会拖垮全站代理；容器高速刷屏而浏览器慢速/断连时若无背压会撑爆网关内存。 | 1. 编码铁律 + 代码审查强制所有 Docker 调用与密码哈希走 `asyncio.to_thread()`；<br>2. `ws_proxy.py` 显式有界缓冲、单帧上限 `16 MiB`、单用户并发上限 `32`、断连立即取消双向协程并释放槽位；<br>3. 里程碑 3 设专项刷屏强关页面压测验收。 |
| **R6. 千人级同时重连风暴** | 低（初期）/ 中 | 实测 1000 连接瞬时同时涌入时，单线程 Python + `uvloop` 会出现 `65` 个失败且需约 `54` 秒稳住 `[实测值]`。 | 1. 一期面向数十至数百人局域网团队，实测余量充足，配合前端指数退避重连分散冲击；<br>2. 规模突破阈值时的明确兜底演进路线（二期）：**数据面下沉至多进程 Nginx `auth_request`**（1 worker 实测 33,100 帧/秒 `[实测值]`），Python 退回专职做控制面。 |
| **R7. 离线插件依赖不全与个人卷磁盘膨胀** | 中 / 中 | 纯局域网无外网，Verdaccio 若漏打包某个插件的传递依赖会导致安装失败；每位用户在个人卷装插件会各自生成一份 `node_modules` 占用宿主机磁盘。 | 1. 一期把通用高频插件直接预烘进底座镜像，并编写联网期依赖预拉取校验脚本，在断网容器内实测安装通过后再封包；<br>2. 编码前实测单卷磁盘基准，生产对 `/var/lib/docker/volumes` 设置磁盘水位告警并保留管理员手动清理能力。 |
| **R8. 参考项目为非生产示例导致的工期与范围蔓延** | 高 / 中 | 上游 `sredevopsorg/deepseek-kubernetes-sandbox`（2026-10 建立，3 star）仅含 K8s 教学示例，Docker 调度与本地认证均需从零实现；若一期强塞模板编辑器与预热池，工期易膨胀至 1 个月以上。 | 1. 清晰界定上游复用边界（仅复用其 DSH 协议契约、头过滤与探测思路，重写模块化生产代码）；<br>2. 严格锁定一期 MVP **5 个核心里程碑**，将所见即所得模板台、快照回滚、老用户卷动态补装、LRU 驱逐与预热池坚决切入二期，确保 2~3 周内交付可验收的局域网可用版本。 |
| **R9. 大上传被网关 413 截断（请求体上限分层不一致）** | 中 / 中 | 若网关沿用上游示例默认 `MAX_BODY_MB=32`，用户上传超过 32 MiB 的文件会被网关先于 Nginx 截断，报错位置误导排查。 | 1. 在 `.env` / `docker-compose.lan.yml` 与 `gateway/app/config.py` 中显式将 `MAX_BODY_MB` 对齐 Nginx 的 `300` MiB；<br>2. 在里程碑 3 加一项「> 32 MiB 上传全链路通过」验收；<br>3. 运维手册写明三层上限（Nginx → 网关 → DSH）与各自报错特征。 |

---

## 附录 A：参考仓库与引用位置

| 仓库 | 在本方案中的用途 | 引用位置 |
| :--- | :--- | :--- |
| [sredevopsorg/deepseek-kubernetes-sandbox](https://github.com/sredevopsorg/deepseek-kubernetes-sandbox) | DSH 容器镜像的构建方式、环境变量、示例网关的代理与回收逻辑 | `Dockerfile`、`versions.env`、`docs/main-image.md`、`examples/dsh-agents-as-a-service/gateway/gateway.py` 及其 `docs/architecture.md`、`docs/optional-hardening.md`、`SECURITY.md` |
| [deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness) | 被分发的产品本体；`--patch`、`--dump-config`、插件市场、模型提供商、权限审批与反向代理要求的官方说明 | `README.md`、`docs/cli-help.md`、`docs/config-catalog.md`、`docs/user/guide/`（`plugin-market.md`、`providers.md`、`public-deployments.md`、`network-proxy.md`） |
| [Tecnativa/docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) | Docker 接口的过滤规则 | `system_files/usr/local/etc/haproxy/haproxy.cfg.template` |
| [kubernetes-sigs/agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox) | 二期 K8s 集群演进参考 | `v1.0.10`（二期立项后核实） |

> 上游参考项目的示例网关在文件开头自述「不是生产代码」：单副本、状态在内存、无 TLS 终结、靠抓日志拿令牌。本方案只借鉴它已被验证的 DSH 协议契约与探测思路，调度、认证与持久化均在新仓库中从零实现。

## 附录 B：数字出处对照

| 数字 | 出处 |
| :--- | :--- |
| Python + uvloop 11,900–13,400 帧/秒、69–79 MB/s；默认 asyncio 约 8,500 帧/秒；1000 连接涌入 65 个失败 | `[实测值]` WS 回显压测，中继为最小实现，200 连接对打乒乓 |
| Node 24 约 16,000 帧/秒、85 MB/s；1000 连接全部成功 | `[实测值]` 同上 |
| Nginx 单 worker 约 33,100 帧/秒、57 MB/s | `[实测值]` 同上，未调优缓冲区 |
| uvloop 比默认事件循环快约 40% | `[实测值]` 由上表两项相除得出 |
| `python:3.12-slim` 179 MB、`node:24-slim` 333 MB | `[实测值]` 本机 `docker images` 解压后体积 |
| websockets 17.4、uvloop 0.23.0、Docker 29.8.2 | `[实测值]` 实测环境版本（Docker Desktop 16 核 / 15.6 GB） |
| DSH `dsh-v0.2.2-rc.5`、Node 24、pnpm 11.28.5、端口 3080、UID 1000、卷路径 `/home/node/.dsh` | `[上游锁定值]` 上游 `versions.env`、`Dockerfile`、`docs/main-image.md` |
| 请求体上限 300 MiB（DSH 侧）；上游示例网关 `MAX_BODY_MB` 默认 32 MiB | `[上游锁定值]`（本方案网关须显式调高对齐 300 MiB） |
| 单条 WS 消息 16 MiB、单用户在途 32、SSE 队列 64 块、SSE 保活 15 s、探测超时 5 s、readyz 超时 2 s、auth 限流 30 次/分、日志尾部 2000 行、启动探针 120 s、`MAX_USER_LEN=59` | `[上游锁定值]` 上游 `gateway.py` 与 DSH 文档 |
| 重连间隔 0.5–10 秒、GitHub 连接检查 5 秒 | `[上游值]` DSH `docs/config-catalog.md` |
| 回收阈值 30 分钟 / 24 小时、巡检 60 秒、Docker 并发 4、单容器 2 GiB / 2 核 / 256 进程、日志轮转 10 MB × 3、WS 超时 3600 秒、容量系数 0.7 | `[规划配置值]` 本方案设定，可调整 |
| 一期 15–18 个工作日（另含 1–2 天前置验证）；同时在线公式 `可用内存×0.7÷单容器峰值内存`；整包 2–5 GB；单卷 2 GB 以内；峰值每秒几千帧 | `[预估区间]` 团队工程估算 |
| 冷启动 5–10 秒；Skills 机制（`customSkillDirs` vs `managed-*`）定案；构建期可装插件；`--patch` 可开插件索引；出站规则链生效；模型端点精确字段；argon2-cffi 离线打包；npm CDN 超时影响 | `[待实测]` 5.1 节编码前十项实测清单追踪 |

## 附录 C：术语表

| 术语 | 解释 |
| :--- | :--- |
| DSH | DeepSeek Harness，DeepSeek 开源的智能体运行框架，带网页界面和插件市场 |
| 智能体 | 能自主调用工具、执行命令来完成任务的模型程序 |
| 容器、镜像、卷 | 容器是隔离运行的一个进程环境；镜像是它的只读模板；卷是挂给它的持久化磁盘 |
| 令牌 | DSH 启动时打印在日志里的一次性访问凭证 |
| 反向代理 | 代替后端服务接收浏览器请求并转发的程序 |
| WebSocket | 浏览器与服务器之间的双向长连接 |
| SSE | 服务端推送事件流，服务器向浏览器单向推送的流式通道 |
| Skills | 技能，教智能体如何完成某类任务的说明文档 |
| MCP | 模型上下文协议，让智能体调用外部工具的标准接口 |
| 预设 | 某个岗位的容器配置集合：镜像、Skills、MCP、模型端点 |
| overlay / `cordis.patch.yml` | 叠加在默认配置之上的一小段配置 |
| Fail-Closed（故障闭锁） | 探测失败时按「不安全」处理：宁可暂不回收也不误杀 |
| 契约测试 | 自动检查上游行为是否变化的脚本 |
| seccomp、能力集 | Linux 内核的两项机制，分别限制进程能调用的系统调用和能拥有的特权 |
| gVisor | 用户态内核，为容器提供比默认隔离更强的边界 |
| socket-proxy | 放在 Docker 接口前的过滤代理，只放行白名单内的接口 |
| DooD / DinD | 容器外操作宿主机 Docker 套接字 / 容器内再跑一个 Docker 守护进程 |
| HTTPS 终结 | 在接入层完成流量加解密，后面的组件只处理明文 |
| 出站白名单 | 只允许容器访问指定的目标地址，其余一律拒绝 |

---

*本文档为 `openWebHarness-v1` 全新立项基线方案书，可直接作为项目评审、新仓库初始化与一期研发实施的统一依据。*
