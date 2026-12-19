---
type: log
updated: 2026-12-08
---

# OpenWebHarness 知识库变更时间线（`docs/log.md`）

> 只追加：每次收尾在末尾加 2~3 行。谁完成谁追加，合并时两边的追加都保留。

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
- **一期收口**：完成第 7 层防误杀 `Reaper`、最小只读运维视图、[[PIT-005-DSH的页面与API每次都要Cookie]] 与 [[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]]，并收尾补齐 401 重握冷却、幂等连接单次重试、改密/停用即时吊销活跃会话与容器优雅停机时限（`gateway/` 离线 `pytest` `270` 通过、`11` 跳过 `[实测值]`）；原第 8 层因暂无 Ubuntu 生产机后移入三期模块 B/C。
- **二期/三期立项与编译**：落盘原始基线 [[openWebHarness-v2]]、[[openWebHarness-v2-dev-order]]、[[openWebHarness-v3-roadmap]]（全栈锁定仅支持 Windows 与 Linux，剔除 macOS），按一层一篇增量编译 [[ADR-004-内置LLM计量代理与纯文本预设快照]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 及第 `09`~`13` 层开发卡、刷新 [[99-三期选装模块路由]] / [[index]] / [[status]]，并通过 `kb.py lint` 全库零死链、零孤立页、零结构错误体检。

## 2026-12-06 — 知识库结构整理：坑笔记拆成一坑一篇，地图改为全量登记
- **拆分**：[[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]、[[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]、[[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]] 拆成 14 篇一坑一篇的笔记（PIT-007~020），原笔记保留为批次索引页；全部坑笔记补 `affects`、`severity`，各开发卡新增“动手前必读的坑”。
- **地图与规则**：[[index]] 改为列出每一篇笔记；汇总文件改为“谁完成谁刷新”；冷启动预算改为如实数字（三文件约 3,800 个非空白字符，上限 5,000）；知识库规则收口到 `SKILL.md`（文档职责表、`layer` 取值、`status` 语义、坑笔记模板）。
- **归属与更名**：实测报告移入 `docs/reports/`；`99-二期演进扩展槽` 更名为 [[99-三期选装模块路由]]；macOS 决定在 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 记为“不交付”。

## 2026-12-06 — 知识库整理返工：坑表与必读清单改为脚本生成，批次页退出在册坑
- **改为生成**：评审上一条整理，指出 `kb.py` 对 `索引-*.md` 的支持有 3 处 Bug，且坑的严重度和影响层要人工同步三处、已经漂移。新增 `python scripts/kb.py sync`：按坑笔记的 Frontmatter 生成 [[index]] 的坑表和各开发卡的“动手前必读的坑”，`lint` 报过期的生成块；在册坑超过 20 篇时自动拆到 `wiki/pitfalls/索引-踩坑.md`。
- **数据修正**：补齐 5 篇坑的 `affects`（[[PIT-001-上游已知高危暗坑汇总]]、[[PIT-013-Telemetry枚举非法]]、[[PIT-018-docker-py易错点]]、[[PIT-019-uvicorn关闭挂死]]、[[PIT-005-DSH的页面与API每次都要Cookie]]）；批次页 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]、[[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]、[[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]] 改为 `superseded` 跳转页，在册坑由 20 变为 17。
- **验证**：`lint` 在线与降级模式均 0 错 0 警；在 `docs/` 的临时副本上 33 项负向测试全部通过（第 21 篇触发拆分、手建索引页、改 Frontmatter 后的过期检出、CRLF 保留）`[实测值]`。

## 2026-12-06 — 二期规划按评审修订：令牌、排水、内部端点前提、补丁合成与插件源字段
- **依据**：逐条对照现行代码核实——`gateway/app/runtime/docker_backend.py`、`gateway/app/presets/{schemas,injector}.py`、`gateway/app/auth/session.py`、`docker/gateway/Dockerfile` 与 uvicorn `0.55.0` 的 `Server.shutdown` 源码。
- **修订**（[[ADR-004-内置LLM计量代理与纯文本预设快照]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 与第 `09`~`12` 层卡）：① 虚拟子 Token 与伴侣令牌改为由网关密钥派生——环境变量建壳后就固定，只存在内存的随机值在网关重启后会让存量容器全部失效；② 排水窗口改为 uvicorn 的 `--timeout-graceful-shutdown`，它在 lifespan 之前，到点时未完成的请求已被取消；③ 内部端点的三个前提：仅 `docker_network` 模式、单独配置容器内可达的网关地址、从同源校验里豁免；④ 每用户补丁优先在网关侧渲染，不经不认识 `!!js` 标签的解析器；⑤ 写文件护栏覆盖 `move_file`、`edit_file` 与浏览器下载；⑥ 第 12 层把 `plugin_registry`、`plugin_index_url` 改为可选；⑦ 第 10 层卡补上开放范围与签名、分发待确认。
- **未动**：`docs/raw/` 方案原文仍是旧说法（只读，是否回改由用户决定）。另新增 `gateway/tests/test_kb_tooling.py`（11 例）作为 `scripts/kb.py` 的回归测试，全量 `281` 通过、`11` 跳过 `[实测值]`。

## 2026-12-06 — 方案原文（`docs/raw/`）按用户要求同步修订
- **范围**：用户明确要求后修改只读的方案原文，标题一律未动，wiki 的 `sources` 锚点不受影响。[[openWebHarness-v2]] 修订 2.2~2.4 节并在文件头加修订记录：令牌改为网关密钥派生、排水窗口改为 uvicorn 超时参数、补上内部端点的三个前提、补丁合成不得经不认识 `!!js` 的解析器、插件源字段改为可选、写文件护栏覆盖所有落盘工具、签名与分发待确认；出处对照表补 5 行。[[openWebHarness-v2-dev-order]] 同步修订 P2-1、P2-6 与第 `9`~`12` 层及速查表；[[openWebHarness-v3-roadmap]] 改 1 处措辞。
- **核对**：全库检索旧说法无残留；`lint` 0 错 0 警；全量 `281` 通过、`11` 跳过 `[实测值]`。

## 2026-12-06 — 规则逻辑自查：补上 `lint` 的六处静默放行
- **起因**：在临时副本上逐条试规则的失败路径，六种输入错误 `lint` 全部放行——`affects` 的层 id 写错（这篇坑会从那一层的必读清单里消失）、`severity` 拼错、`layer` 写错、两篇坑同号、开发卡标记块与文件名不一致、坑笔记标 `resolved` 后仍被列为必读（与 `status` 的语义矛盾）。
- **修复**：`scripts/kb.py` 里，已 `resolved` 的笔记与 `superseded` 一样退出坑表、必读清单和篇数，只在地图上各留一行；`lint` 新增五项检查（`affects` 与 `layer` 只认开发卡声明过的层 id、`severity` 取值、PIT 编号重复、标记块与文件名一致）。`SKILL.md` 补上对应规则：生成块冲突怎么解、撞号怎么处理、`resolved` 与 `affects` 的约束。回归测试增至 18 例。
- **核对**：真实仓库 `lint` 无误报，在线与降级模式均 0 错 0 警；全量 `288` 通过、`11` 跳过 `[实测值]`。



## 2026-12-06 — 二期第 0 步：六项增量探针收口
- **新增**：`scripts/verify_v2_contracts.py`（纯标准库、零外网依赖，P2-1 ~ P2-6 共 `49` 条断言）与实测报告 [[phase2_precheck_contracts]]。最终版连跑两遍六项全 `PASS`，单遍约 `2` 分钟 `[实测值]`（Windows / Docker `29.8.2`，镜像 `dsh-v0.2.2-rc.5`）；另用应用内浏览器看了真实前端的配额提示与设置页。
- **收口**：[[09-二期前置实测与数据弹性底座层]] 的六项 `[待实测]` 全部改为 `[实测值]`；[[DSH协议与代理契约]] 新增 §5（`remote.mux` 与终端控制器）、§6（配置分层与 Settings 写入），并收口了「运行期间 `session/list` 返回 `running: true`」；[[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2 按 P2-1 / P2-6 定案（网关按用户渲染 `insert` 静态 MCP 行，`mcp-manager` 留给个人层，不在 `entrypoint.sh` 合并），决策 1 补配额响应形状；[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 补握手序列、重连策略、离线表现与工具名；[[安全边界与个人卷红线]] 补「开关挡路径不挡动作」；第 10、11、13 与 07-08 卡同步了引用探针结论的行。
- **新坑**：PIT-021 ~ PIT-029 共 9 篇——普通 `429` 被当限流重试五次、静态 MCP 行缺 `startupTimeoutMs` 拖住启动、锁定开关仍放行删卷、卷占用不随卷接口返回、Docker Desktop 的 `statvfs` 报虚拟机磁盘、socket-proxy 默认标签拉不到、容器内 YAML 往返丢 `!!js`、补丁独占条目时设置写入覆盖个人行、原生界面没有 MCP 配置入口。在册坑达 `26` 篇，`kb.py sync` 把坑表拆到 [[索引-踩坑]]。
- **没有做的**：没有改任何网关代码、编排文件或镜像；第 13a 层紧急终端按 P2-2 的结论具备选装条件，做不做留给排期。
- **核对**：`kb.py lint` 0 死链、0 孤立页、0 结构错误；`gateway/` 离线全量 `pytest` `287` 通过、`11` 跳过 `[实测值]`。上一条记录写的是 `288` 通过，与当前收集到的 `298` 个用例对不上——网关测试文件自那次提交后未改动，以这次的数字为准。


## 2026-12-06 — 六项待定事项拍板并写回；socket-proxy 镜像改为固定标签加 digest
- **拍板（用户决定）**：① 平台与伴侣 MCP 走 `insert` 静态行、不在 `entrypoint.sh` 合并，静态行统一加 `platform-` / `companion-` 前缀并强制写 `startupTimeoutMs`（[[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2、[[09-二期前置实测与数据弹性底座层]]）；② 二期不做员工自建个人 MCP 的门户页面，只保留底层能力（[[PIT-029-原生界面没有MCP配置入口]]）；③ socket-proxy 锁固定标签，不用裸 `latest`；④ 二期不在代理层封 `DELETE /volumes/`，改为在 `RuntimeBackend` 里把删卷收口成唯一带校验的方法并用单测锁死（[[PIT-023-锁定开关仍放行删除卷]]、[[13-受控运维面板与模板工作台层]]）；⑤ 第 13a 层紧急终端为低优先级选装，放二期最后；⑥ `docs/raw/` 保持只读，不同步。
- **镜像标签**：`deploy/docker-compose.dev.yml` 与 `docker/dsh/versions.env` 的默认值由拉不到的 `tecnativa/docker-socket-proxy:v0.3.0` 改为 `v0.5.0@sha256:1f5038b5…`（HAProxy `3.4.2`）。在该镜像上重跑 `scripts/verify_dsh_contract.py` 十项全过（`EXEC` 拦截 `403`）与 P2-3（`DELETE /volumes` 仍 `204`、`/system/df` 锁定开关下 `403`、辅助容器量 `5` 万文件 `390 ms`）`[实测值]`。两个脚本新增/默认使用这个标签：`verify_dsh_contract.py` 加 `--socket-proxy-image`，`verify_v2_contracts.py` 的默认值同步。[[PIT-026-socket-proxy默认标签拉不到]] 标为已解决。
- **核对**：见下一条本日收尾记录。


- **更正（同一日稍后）**：上一条的镜像标签改为 `tecnativa/docker-socket-proxy:lts@sha256:2f1c79c1…`（HAProxy `3.4.9`）。上游编号标签最高只到 `v0.5.0`，`latest` 与 `lts` 是同一条每日重建的浮动线、没有与原实测镜像同版本的编号标签，所以按用户意见锁 LTS 线的 digest；`compose`、`versions.env` 与两个脚本同步。在该镜像上重跑：二期六项 `49` 条断言全过、一期十项全过（`EXEC` 拦截 `403`）`[实测值]`。同时给 `verify_dsh_contract.py` 的 `docker_rm_force` 加上 `-v`（[[PIT-017-匿名卷泄漏]]），重跑后零匿名卷残留；`kb.py lint` 0 错 0 警，`pytest` `287` 通过、`11` 跳过 `[实测值]`。
- **过程中的一次失误**：收尾时一条检查命令误带了 `git stash`，把当时已跟踪文件的改动暂存走，随后恢复（`stash pop`）并复核；期间 `log.md` 一度多出一段重复的旧条目，已删除，现在只追加不重复。

## 2026-12-07 — 完成第 9 层：二期 SQLite 迁移器、运行时长、Fail-Closed LRU 腾位与静态 MCP 按用户渲染
- **交付**：`gateway/app/db/{models.py, migrations.py, database.py}` 新增 `container_runs`、`llm_usage_events`、`token_quotas`、`companion_devices` 四表与基于 `PRAGMA user_version=2` 的事务化幂等迁移器；`gateway/app/runtime/duration.py` 持久化容器启停区间并接入启动、`reconcile`、空闲休眠、LRU 腾位、手动重启与改角色休眠，`/api/admin/overview` 同步输出 `current_run_seconds`、`total_run_seconds`、`preset_hash` 与 `lru_evictions_total`；`DockerBackend` 落地 `openharness.preset_hash` 换壳与满载 Fail-Closed LRU 腾位（`in_flight == 0` 且 `session/list` 确认空闲，非阻塞逐出锁防死锁）；`gateway/app/presets/{schemas.py, injector.py}` 移除 `mcp-manager` 独占并改为 `platform-` / `companion-` 前缀 `insert` 静态 `dsh-mcp-client` 行（强制 `startupTimeoutMs`、`!!js` 令牌表达式与按用户隔离渲染）。
- **核对**：离线 `pytest` `299` 通过、`11` 跳过 `[实测值]`（2026-12-07，Windows；含新建 `gateway/tests/test_layer9_base_v2.py` 11 例，跳过的是需要真机的用例，原有解耦红线测试照常通过）；`kb.py lint`（Obsidian CLI 在线模式）0 死链、0 孤立页、0 结构错误与警告，冷启动三文件 `3442/5000` 字符 `[实测值]`；进度见 [[status]] 与 [[09-二期前置实测与数据弹性底座层]]。

## 2026-12-07 — 第 9 层复审：修正时长台账与迁移事务化，更正文档数字，排后事项入卡
- **复审结论**：四项交付按 [[09-二期前置实测与数据弹性底座层]] 与 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 落地，红线全部守住（未碰 DSH；`routes/` 没有直接引入 docker 或查 `User` 表；docker 调用与补丁渲染都在线程里）；渲染出的静态 MCP 行与 `scripts/verify_v2_contracts.py` 在真机上验证过的形状一致。
- **更正上一条**：上一条写的 `pytest` `293` 通过、`17` 跳过、新文件 `9` 例复现不出来，已在原位改为复跑结果——当时实际是 `299` 通过、`11` 跳过、新文件 `11` 例 `[实测值]`（2026-12-07，Windows）。「三项解耦红线」是别处原有的测试，不在新文件里。
- **修正 1（时长台账）**：容器自行退出（崩溃、OOM、被人手动 `docker stop`）后区间不闭合。复现：运行 1 小时后退出，5 分钟后面板仍显示「本次运行 1h05m」并继续增长，回收器巡检不闭合，用户下次启动时停机的 6 小时被整段记成运行时长（1h 记成 7h05m）。现在 `Reaper.sweep()` 每轮拿到容器列表后按引擎对齐一次（用 `finished_at` 闭合；列不出容器时不动，否则空列表会把所有区间都闭合）。顺带加固两处：`paused` 容器视为仍在运行（否则恢复后会多出一段重叠区间）；重复的未闭合区间按保留区间的起点截断（对齐变频繁后，启动与巡检并发时会各写一行，原先会重复计时）`[实测值]`。
- **修正 2（迁移事务化）**：原实现用 `engine.begin()`，但 pysqlite 只在 DML 前自己开事务，DDL 与 `PRAGMA user_version` 逐条自动提交——实测某步中途失败后，已建的表留在库里、版本号照写，「事务化」名不副实。现在在迁移用的那条连接上显式发 `BEGIN`：某一步失败整步回滚，版本号停在上一步，下次启动从失败的那一步继续；连接池里其他连接的事务行为不变 `[实测值]`。
- **补测**：`gateway/tests/test_reaper.py` 的 `make` 基座带上时长台账（与生产装配一致），新增 7 例：空闲休眠闭合、容器自行退出后巡检闭合、列不出容器时不动、`paused`、启动 `reconcile` 补开、手动重启、改角色休眠；`gateway/tests/test_layer9_base_v2.py` 新增 2 例：迁移某步失败整步回滚、重复区间截断。
- **排后事项入卡**：满载腾位只有 `session/list` 一道保险、腾位过程占着全局创建门、腾位策略放在 Docker 后端且停止流程与 `stop()` 重复、迁移 DDL 与 ORM 两处真源、时长的精度与增长——逐条写进 [[09-二期前置实测与数据弹性底座层]] 的「遗留事项」；其中全表加载一条在 [[12-门户焕新与统一管理后台层]] 容器面板处留了指针。
- **核对**：离线 `pytest` `308` 通过、`11` 跳过 `[实测值]`（2026-12-07，Windows；跳过的是需要 `OPENHARNESS_LIVE_DOCKER=1` 的真机用例）；`kb.py lint`（Obsidian CLI 在线模式）0 死链、0 孤立页、0 结构错误与警告，冷启动三文件 `3484/5000` 字符 `[实测值]`。真机 Docker 端到端仍待联调 `[待实测]`；联调时最先验「真实模型长任务下 `session/list` 是否如实返回 `running: true`」（[[DSH协议与代理契约]] §4），满载腾位只有这一道保险。

## 2026-12-07 — 完成第 10a 层：本地伴侣反向 WSS 桥接内核与标准文件 MCP 转发壳（仅 Windows / Linux）
- **交付**：`gateway/app/config.py` 新增 `GATEWAY_SECRET`、`INTERNAL_GATEWAY_URL`、`COMPANION_SLOTS`；`gateway/app/auth/session.py` 对 `/internal/` HTTP 与 `/api/companion/ws` 豁免同源校验（防路径穿越）；新增 `gateway/app/companion/{tokens, store, bridge, service}.py` 与 `gateway/app/routes/companion.py`（配对令牌 SHA-256 持久化与单活 WSS、心跳与 `Panic Stop`、双校验 `source_ip + 派生令牌` 的 `/internal/mcp/companion/{user_id}/{slot}`、离线可读引导文案与 `owhc_`/`owht_` 日志脱敏）；`DockerBackend` 与 `PresetInjector` 注入 `openharness.shell-id` 与派生 `OPENHARNESS_COMPANION_TOKEN`；`deploy/nginx/dsh-portal.conf` 封禁外部 `/internal/` 并为 `/api/companion/ws` 与 `/t/` 开启 WS 升级及 `3600s` 超时；新增 `companion/`（Node ESM 反向 WSS 客户端、`WriteGuard` 目录白名单/符号链接/可执行后缀/NTFS ADS 防护、`McpChild` 与 `PanicController`）。
- **核对**：`gateway/` 离线 `pytest` `317` 通过、`11` 跳过（含 `gateway/tests/test_layer10_companion.py` `9` 例，原有红线测试全部通过），`node --test companion/tests/companion.test.mjs` `4` 通过 `[实测值]`（2026-12-07，Windows）；真机 Docker 联调与第 10b 层（`@playwright/mcp` 浏览器与便携打包）仍待推进 `[待实测]`，见 [[status]] 与 [[10-本地伴侣反向WSS与标准MCP层]]。

## 2026-12-07 — 真机 Docker 用例补齐：一期第 4~7 层与二期第 9、10 层在本机跑通，修掉补丁权限问题，暴露伴侣离线缺口
- **拍板（用户决定，已写回 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3 与 [[10-本地伴侣反向WSS与标准MCP层]]）**：① 伴侣不设白名单、全员可配，向非受信用户（比如外部合作方）开放之前必须先做三期模块 B；② 急停以网页端「停止」为全局终止——网页上点停止，网关通知伴侣终止本地进程，不做全局快捷键（尚未实现）；伴侣控制台与 `Ctrl+P` 暂时保持原样。
- **新增用例**：`gateway/tests/test_layer9_live.py` 4 例（台账按引擎时间开合、满载腾位与全员忙拒绝、对话进行中的容器绝不被休眠、预设变更换壳且个人文件保留）与 `gateway/tests/test_layer10_live.py` 4 例（内部端点双校验、云端智能体经伴侣在员工机写文件、Nginx 封内部端点并承载伴侣长连接、伴侣离线时启动仍应有可读引导——最后一条是 `xfail(strict=True)`）。第 10 层的脚手架按生产拓扑搭：socket-proxy、容器化网关（只读挂载工作树）、`docker_network`、真实的 `@modelcontextprotocol/server-filesystem@2.4.2`。
- **核对**：六个真机模块最终一遍连跑 `18` 通过、`1` 预期失败，`246.72` 秒，引擎上无残留 `[实测值]`（2026-12-07，Windows / Docker Desktop，Engine `29.8.2`）；离线 `pytest` `318` 通过、`19` 跳过，`node --test companion/tests/companion.test.mjs` `4` 通过 `[实测值]`。逐层数据与复跑命令写进新报告 [[live_tests_windows_docker_desktop]]；[[09-二期前置实测与数据弹性底座层]] 与 [[10-本地伴侣反向WSS与标准MCP层]] 两张卡同步了真机结论。
- **修复**：容器化网关渲染的补丁是 `0600`，DSH 一启动就 `EACCES`（[[PIT-030-容器化网关的补丁0600致DSH启动EACCES]]）。`gateway/app/presets/injector.py` 渲染时把文件设为 `0o644`、输出路径上的目录设为 `0o755`；`gateway/tests/test_presets.py` 加回归用例，去掉修复它会失败 `[实测值]`。这个问题只有网关跑在容器里才出现，之前的真机联调都是 `host_port` 模式，所以一直没露头。
- **真机暴露、未修**：工作空间启动时伴侣不在线，DSH 一个伴侣工具都不登记，模型拿到的是 `unknown tool`；启动约 `152` 秒后 DSH 放弃重连，伴侣再上线也接不上，要重启工作空间（实测：启动后 `240` 秒才首次上线的伴侣，之后 `90` 秒内 `60` 轮新对话都没等到工具）。ADR-005 与第 10 层卡原先写的「伴侣离线返回可读引导」只对「先在线、后掉线」成立，已更正，见 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]。补法待用户拍板。
- **收口一条 `[待实测]`**：ADR-005 里「源 IP 校验留到第 10 层用生产代码验证」已实测，五种伪造全部 `403` `[实测值]`。
- **新坑**：[[PIT-030-容器化网关的补丁0600致DSH启动EACCES]]、[[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]、[[PIT-032-DockerDesktop上容器端口比进程先就绪]]，在册坑 `28` 篇。
- **仍 `[待实测]`**：真实 Linux 宿主机（本机所有数据都出自 Docker Desktop 的 Linux 虚拟机）；真实模型的长任务；Panic Stop；10b；共享网桥下跨容器间接驱动伴侣。
- **没有做的**：没有提交。已批准的修复清单（护栏补洞、`McpChild` 崩溃处理、子进程重启、禁用状态配对、死代码清理）按用户要求排在真机联调之后，尚未动。
- **`kb.py lint`**：0 死链、0 孤立页、0 结构错误与警告，冷启动三文件 `4074/5000` 字符 `[实测值]`。

## 2026-12-07 — 第 10a 层复审修复：护栏补洞、子进程崩溃与重启、停用态配对、令牌函数归位
- **范围**：用户批准的复审修复清单，按用户要求排在真机联调之后做；伴侣控制台与 `Ctrl+P` 按用户意见保持原样。两条拍板（全员可配、急停改为网页端「停止」）已随上一条写回文档。
- **护栏补洞**（`companion/src/guard.mjs`，[[PIT-033-写护栏只看扩展名时波浪号与无扩展名启动文件能绕过]]）：① `~`、`~/…`（Windows 上还有 `~\…`）按官方 `server-filesystem` 的同一规则展开到主目录后再判断，原先被当成授权目录下名为 `~` 的文件夹；② 新增按文件名与目录的名单：shell 启动文件、`.gitconfig`、`.npmrc`、`.yarnrc`、`authorized_keys`，以及 `.git/hooks/*`、`.git/config`、`.ssh/config`；③ 扩展名名单补上 `.url`、`.desktop`、`.scf`、`.xlsm` 这类快捷方式、启动器、Linux 单元与二进制、带宏的 Office 格式；④ 参数名不分大小写，`savePath` 这类驼峰写法也当作路径。以上与扩展名一样走 `--guard-mode confirm` 的人工确认。
- **子进程管理**（`companion/src/mcp_child.mjs`、`companion/src/client.mjs`，[[PIT-034-MCP子进程起不来或崩掉时伴侣跟着挂或再也调不通]]）：本地 MCP 服务起不来时，伴侣不再被没人监听的 `error` 事件带走；服务崩掉后按 `0.5`→`15` 秒退避自动重启，稳定运行 `30` 秒后退避归零，重启后重新向网关声明槽位并补发 `tools/list_changed`；重启期间的调用立刻返回 `slot <名> is restarting`。
- **网关**：伴侣停用时（`host_port` 模式）`POST /api/me/companion/pair` 返回 `503`，不再发令牌（新增用例）；网关密钥与派生令牌的函数移到新文件 `gateway/app/auth/tokens.py`，`app/companion/tokens.py` 保留重导出，`docker_backend.py` 改从 `app.auth.tokens` 引入；顺手删掉 `test_layer10_companion.py` 里 12 个未使用的导入。
- **文档**：`companion/README.md` 改为推荐用 `--config` 或环境变量传令牌（命令行参数会留在进程列表里），写明授权目录必须是专门目录、`--guard-mode confirm` 需要真实终端。
- **核对**：离线 `pytest` `319` 通过、`19` 跳过；`node --test` `5` 通过，新增「spawn 失败只拒绝、不崩溃」一条，端到端用例加了子进程被杀后自动重启；在临时副本上把修复还原后，这两条用例都会失败 `[实测值]`。第 10 层真机复跑 `3` 通过、`1` 预期失败，`65.71` 秒 `[实测值]`（Windows / Docker Desktop）。`kb.py lint` 0 死链、0 孤立页、0 结构错误与警告，冷启动三文件 `4048/5000` 字符 `[实测值]`；在册坑 `30` 篇。
- **没有做的**：没有提交。`cached_tools` / `_tool_cache` 这段死代码没有删，因为修 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] 很可能正好要用它；PIT-031 的补法待用户拍板；网页端「停止」转发到伴侣尚未实现。
## 2026-12-07 — 更正：上面两条 10a 记录里的「没有提交」已过时
- **更正**：「第 10a 层复审修复」与「真机 Docker 用例补齐」两条都写着「没有提交」。代码已于 2026-12-07 18:49 提交到 `gb/06`，提交号 `35ee983`（第十层本地 MCP 伴侣初始代码，共 `48` 个文件，含 `companion/`、两个真机用例文件、`PIT-030`~`034` 与实测报告）。`log` 只追加，所以原文不动，以本条为准；提交号同时记进 [[status]]。

## 2026-12-08 — 两条拍板：伴侣后开接不上先不改代码；10b 浏览器复用员工日常登录态
- **拍板（用户决定）**：① [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] 选「先不改代码，只在门户提示先开伴侣再开工作空间」。这是约定不是修复，顺序反了仍会撞上；真机用例的 `xfail` 保留，门户提示本身 `[待实测]`。「让工具清单不依赖伴侣在线」的方案未采纳，留在坑笔记里备查。② 10b 的浏览器**复用员工日常浏览器的登录态**，不再默认拉起独立干净 Profile。用户改了 [[10-本地伴侣反向WSS与标准MCP层]] §3 的那一句，本次据此补全：复用登录态尚未实测，动手前先量清怎么接、权限跟着谁走、下载落在哪里、与员工日常浏览器如何并存。[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §2 同步一句。
- **写回**：[[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]、[[10-本地伴侣反向WSS与标准MCP层]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]]、[[status]]（推荐动作改为推进 10b 或第 11 层）。没有改代码，没有提交。

## 2026-12-08 — 完成第 10b 层：本机 Chrome 浏览器自动化、网页「停止」转发、门户提示与离线便携打包
- **实测与交付**：① 在锁定 `@playwright/mcp@0.0.86` 上实测 25 个工具与落盘行为（落盘参数名为 `filename`、持久化上下文下载自动落入 `--output-dir`、CDP 模式沿用浏览器默认下载目录且停伴侣不杀原浏览器、`browser_run_code_unsafe` 属 RCE 等价工具 `[实测值]`）；② 按用户拍板默认浏览器锁定 **Chrome**（`--browser chrome`，不用 Edge），`companion/src/cli.mjs` 增挂 `browser` 槽（默认持久化 `<root>/.chrome-profile` 与 `<root>/browser-outputs`，并支持 `--cdp-endpoint`、`--extension`、`--no-browser`），`companion/src/guard.mjs` 新增拦截 `browser_run_code_unsafe` 与 `filename` 越界/可执行扩展名；③ `gateway/app/config.py` 与 compose/env 示例默认 `COMPANION_SLOTS=fs,browser`；`gateway/app/companion/{bridge,service}.py` 与 `gateway/app/routes/proxy.py` 在 `POST /u/{user}/api/session/cancel` 时向伴侣发送 `stop` 指令、中止在途 RPC 并记 `companion.web_stop` 审计，伴侣强杀本地子进程后自动拉起恢复；④ `gateway/app/templates/launching.html` 增加「先开伴侣再开工作空间」提示，新增 `data/presets/default/skills/companion/SKILL.md` 与离线便携打包脚本 `companion/scripts/package.mjs`（仅 Windows/Linux，拒绝 macOS）。
- **核对**：离线 `gateway/` `pytest` `321` 通过、`19` 跳过，`node --test companion/tests/companion.test.mjs` `9` 通过；生产拓扑真机 `gateway/tests/test_layer10_live.py` `4` 通过、`1` 预期失败、`58.49s`（云端 DSH 驱动本机 Chrome 完成导航/DOM 读取/截图、护栏拦截与 `web_stop` 转发 `[实测值]`，Windows / Docker Desktop）。同步刷新 [[10-本地伴侣反向WSS与标准MCP层]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 与 [[status]]。
## 2026-12-08 — 10b 复审修复：堵住浏览器上传外泄，槽位不一致不再让工作空间失灵
- **起因**：用户转来一份对 10b 的复审，六条。逐条核对代码并做了只读验证后判定：第一条完全成立且是数据外泄类漏洞；第三条成立；第二条、第五条描述需收窄；第四条成立（读代码，未实测）；第六条成立。用户同意先修第一、第三条，第二条只写文档。
- **修复 1（最严重）**：浏览器槽位的护栏只检查「存到哪里」。`@playwright/mcp@0.0.86` 的上传工具参数名是 `paths`，改动前护栏直接放行，`--guard-mode confirm` 也不弹确认，桌面文件与私钥都能被上传；叠加复用登录态后是以员工本人身份上传。`companion/src/guard.mjs` 现在对 `fs` 以外的槽位检查所有参数，凡指向本地文件且在授权目录之外的一律拒绝；`target` 不再被当成写入路径（它是元素选择器，此前 XPath 会被误拦）；读写 Cookie 与登录状态的工具一律禁用。见 [[PIT-035-浏览器槽位只检查存到哪里员工电脑任意文件可被上传]]。
- **修复 3**：伴侣在线但没有声明 `browser` 槽位时，网关内部端点对该槽位回 JSON-RPC 错误，DSH 把它当成连接失败、重试十次后放弃。`gateway/app/companion/bridge.py` 现在回「已连接、零工具」，调用回可读引导。根因与 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] 相同，已在该坑笔记里补记。
- **只写文档的（第二条）**：`companion/README.md` 写明别在伴侣拉起的 Chrome 窗口里干自己的活，点「停止」会关掉它，随后浏览器服务会被重新拉起。
- **核对**：离线 `pytest` `322` 通过、`20` 跳过（新增 1 例槽位用例；此前文档写 `19` 跳过有误，以本次为准）；`node --test` `10` 通过（新增「browser slot」读侧用例）。真机 `gateway/tests/test_layer10_live.py` `5` 通过、`1` 预期失败，`71.39` 秒 `[实测值]`（2026-12-08，Windows / Docker Desktop）：授权目录外的文件上传在真实链路上被拦；只开文件功能的伴侣对着云端 `fs,browser` 两行时，壳正常连上、文件工具启动后 `0.6` 秒可用、浏览器槽位回零工具与引导。
- **核对后没有改的**：Linux 上用 npm 全局命令启动伴侣静默退出（`cli.mjs` 末尾用真实路径比较入口，符号链接不相等；本机建不了符号链接，未实测）；在 Linux 上打 Windows 包悄悄不带 Node 运行时（有报错但不清楚）；网页「停止」没有伴侣回执；`package-lock.json` 未入库。四条都还没修，等用户定。
- **更正**：`PIT-031` 里「门户提示本身也还没做」已过时——启动页已有提示，已改。
- **没有做的**：没有提交。
## 2026-12-08 — 10b 小修：npm 全局命令静默退出、跨平台打包缺运行时不再无声
- **入口判断**（`companion/src/cli.mjs`）：原来用 `path.resolve` 比较入口，Linux 上 npm 的全局命令是符号链接，路径不相等，程序一行不输出就以 `0` 退出。现在经 `realpath` 比较。核对：直接运行照常启动；相对路径、别的文件、不存在的文件、没有入口四种情况有用例 `[实测值]`。本机（Windows）建不了符号链接，真实 Linux 上的 `npm install -g` 仍 `[待实测]`。
- **跨平台打包**（`companion/scripts/package.mjs`）：在 Linux 上打 Windows 包（或反过来）时，原来悄悄不带 Node 运行时。现在默认直接报错停下，写明两条路：`--node-bin` 给目标平台的 node，或 `--skip-node` 明确接受「目标机器自装 Node」。选了 `--skip-node` 时清单里记 `needsSystemNode: true`，命令行也提示一句。核对：本机打 Linux 包报错退出 `1`，加 `--skip-node` 后正常产出并带提示 `[实测值]`。
- **核对**：`node --test companion/tests/companion.test.mjs` `12` 通过；`companion/README.md` 补了全局安装与跨平台打包的写法。没有提交。


## 2026-12-08 — 去掉 container-guarded、移除伴侣护栏、补技能文件头
- **起因**：用户在界面上切到 read-only 发现写入真的被拦，与文档「加固容器里沙箱不可用」不符。复核（[[dsh_sandbox_landlock_recheck]]）：DSH 在 Linux 上先试 bwrap、不行自动改用 Landlock；旧检测只读了容器里并不存在的 `/sys/kernel/security/lsm`、只测了 bwrap。本机与服务器（Ubuntu 24.04 / 内核 6.8，Landlock 部分生效）24 项行为测试逐项一致。
- **container-guarded 去掉**：它是沙箱全开 + 审批 ask，而审批只在沙箱拒绝后的越权重试时请求，实测 14 次命令 0 次审批。出厂默认改为 DSH 原生 `workspace-write`，预设表只留 DSH 自己的三个（[[ADR-003-容器即边界与零改源码审批]]）。真机新增用例 `test_the_shipped_default_preset_confines_the_agents_commands`：命令在会话目录与 /tmp 能写，在个人卷其他位置被拒。
- **伴侣护栏整体移除**（用户拍板，权限由员工自己负责）：删 `companion/src/guard.mjs` 与 `--guard-mode`；`--root` 改为可选，不传时覆盖本机全部磁盘（Windows 自动探测盘符，本机实测 `C:\ D:\ E:\`）；浏览器服务 25 个工具本就默认全开，原样转发即可（[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3）。[[PIT-033-写护栏只看扩展名时波浪号与无扩展名启动文件能绕过]]、[[PIT-035-浏览器槽位只检查存到哪里员工电脑任意文件可被上传]] 标为已不再适用。
- **技能文件头**：四份 `SKILL.md` 第一行是标题、没有 YAML 文件头，DSH 整份忽略，模型从未读到伴侣说明（[[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]]）。已补文件头，伴侣技能写明「桌面、我的电脑」指员工本机。
- **脚本**：`verify_dsh_contract.py` 第 3 项的权限补丁与第 4 项检测按现行配置与真实探测链更正（只做到能编译，没有整套重跑）；`verify_v2_contracts.py` 里模拟伴侣的护栏与对应检查项改为「原样转发、目录外由官方服务拒绝」（它的 P2-4 探针在本机起不来，提交前的版本同样超时，改动未能运行验证）。
- **核对**：`node --test companion/tests/companion.test.mjs` `10` 通过；离线 `pytest` `321` 通过、`22` 跳过（有 1 例代理用例整套连跑时偶发失败，单跑 3 次全过）；真机 `test_layer10_live.py` `6` 通过、`1` 预期失败，`84.00` 秒。均未提交。
- **没有做的**：用网关渲染的完整补丁在服务器上启动（SSH 中断，服务器上可能留有 `/tmp/owh-real` 目录与一个 `owh-real-probe-*` 容器，待清理）；真实模型是否会按技能说明选用伴侣工具；个人卷里已存 `defaultPreset: container-guarded` 的员工在预设移除后的表现。

## 2026-12-08 — 全库巡检收口：修单测与探针小瑕疵、对齐文档与代码、归一五档出处标注
- **更正上一条**：上一条末尾写「均未提交」；相关改动已于同日提交到 `gb/06`（`eaef5d5`），`data/presets/admin/` 同步纳入 `.gitignore`。
- **代码与测试修复**：`companion/tests/companion.test.mjs` 的 `isEntryPoint` 相对路径改用 `path.relative(process.cwd(), cli)`，从仓库根目录运行 `node --test companion/tests/companion.test.mjs` 10/10 全过 `[实测值]`；`companion/src/cli.mjs` 的 `--help` 补全 `[--config <json>]` 与 `[--device-name <name>]`；`scripts/verify_dsh_contract.py` 收紧 Landlock 判定正则，避免 `not supported` 误判；`scripts/verify_v2_contracts.py` 移除 `forward_cases` 未使用字段；刷新 `gateway/app/db/{models.py, __init__.py}` 的过时一期模块注释。
- **文档对齐与瘦身**：更正 `companion/README.md`、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 与 [[10-本地伴侣反向WSS与标准MCP层]] 对 `browser_file_upload` 读边界的描述（官方服务不限读路径，传 `--root` 仍可读任意本机文件）；同步 [[ADR-003-容器即边界与零改源码审批]] 与 [[01-03-底座认证与预设注入层]] 为 `- insert:` 静态 MCP 行；更正 [[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]] 的仓库 `SKILL.md` 数量表述；将 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 与 [[10-本地伴侣反向WSS与标准MCP层]] 的状态升为 `active` 并收敛历史流水；瘦身 [[status]] 压低冷启动字符占用；将 `docs/wiki/` 内全部非标准出处标注统一归一为严格五档，并刷新 `updated` 与 `kb.py sync`/`lint`。
- **核对**：`node --test companion/tests/companion.test.mjs` `10` 通过；`uv run --project gateway pytest gateway/tests -q` `322` 通过、`22` 跳过 `[实测值]`（2026-12-08，Windows）。

## 2026-12-08 — 伴侣浏览器槽位默认启用 `--caps devtools` 支持动作录制
- **实测与改动**：在 `@playwright/mcp@0.0.86` 实测 `--caps devtools`（工具从 `25` 增至 `38` 个），验证 `browser_start_recording` + 真实点击输入 + `browser_stop_recording` 可返回语义化 Playwright 代码（`getByRole` + `click` / `fill`）与快照 `[实测值]`（2026-12-08，Windows Chrome headless）。`companion/src/cli.mjs` 默认传递 `--caps devtools`（支持 `--caps` / `OWH_BROWSER_CAPS` / `browserCaps`，设为 `none` 可关闭）；同步更新 `companion/tests/companion.test.mjs`、`companion/README.md`、`data/presets/default/skills/companion/SKILL.md`、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 与 [[10-本地伴侣反向WSS与标准MCP层]]。

## 2026-12-08 — 本地伴侣支持 `mcpServers` 显式配置化插槽与网关动态槽位路由
- **方案（路线 A，用户拍板）**：保留单伴侣单条反向 WSS 架构，支持在 `companion.config.json` 用 `mcpServers` 显式列出内置槽位（`builtin: "filesystem"` / `"playwright"`）与任意自定义本机 `stdio` MCP（`{command, args, cwd, env}`），不写 `mcpServers` 时兼容旧配置默认 `fs,browser`；`companion/scripts/package.mjs` 生成的示例配置同步改为显式 `mcpServers` 模板。
- **网关动态槽位（零数据库迁移）**：`gateway/app/companion/bridge.py` 强校验 `hello.slots` 槽位名正则（`^[a-z0-9][a-z0-9-]{0,31}$`）与单用户上限 `16` 个并在内存记录已上报槽位（`kick`/`aclose` 清除）；`service.py` 按 `COMPANION_SLOTS ∪ online_slots` 渲染每用户 `mcp-companion-<slot>` 静态行；`routes/companion.py` 改为先做源 IP + 容器令牌双校验再核对 `allowed_slots(user_id)`，防止未授权槽位探测并保障自定义槽位中途断线返回离线引导而非 `404`。
- **同步与核对**：补齐自定义槽位单测并同步 `companion/README.md`、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]]、[[10-本地伴侣反向WSS与标准MCP层]]、[[12-门户焕新与统一管理后台层]] 与 [[status]]。离线 `node --test companion/tests/companion.test.mjs` `11` 通过，`uv run --project gateway pytest gateway/tests -q` `323` 通过、`22` 跳过，`kb.py lint` 0 错 0 警 `[实测值]`（2026-12-08，Windows）。

## 2026-12-08 — 去啰嗦：精简上一批改动的措辞
- 只改措辞、不改结论：压缩 [[ADR-003-容器即边界与零改源码审批]] 决策 1、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3、[[PIT-009-沙箱审批预设不匹配启动崩溃]]、[[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]]、[[PIT-001-上游已知高危暗坑汇总]] 第 6 行、第 0 步清单第 4 项与第 10 层开发卡的冗长句子；`companion/src/{cli,client}.mjs` 与 `scripts/verify_v2_contracts.py` 的注释恢复到与周边一致的密度。实测记录 `[[dsh_sandbox_landlock_recheck]]` 按「写完不再改」未动。

## 2026-12-09 — 闲置长连接不再挡住容器休眠，页面重连不再唤醒
- **问题**：页面开着的 `remote.mux` WS 与 `/plugins/events` SSE 一直占着在途槽位，回收器和满载 LRU 都跳过该容器——下班不关网页，容器一整夜不休眠，也腾不出名额（用户截图：最近活跃停在 19:18，空闲 `13` 小时 `56` 分，在途 `1`，最近探测一直是「—」）。
- **改动**：`StateStore` 把槽位分成阻塞请求 `active_requests` 与长连接 `open_streams`（共用每人 `32` 的上限），WS `accept()` 后、SSE 响应交给框架前转为长连接；`Reaper` 与 `_reserve_capacity` 只看 `active_requests`；`/u/<user>/` 下的 WS 与 `GET` + `Accept: text/event-stream` 请求只查就绪端点，未就绪直接答 `503`、不触发启动；只读视图的在途列显示「阻塞数（长连接 N）」。规则写进 [[单Worker防阻塞与背压铁律]] §4，上游的重连与 SSE 行为写进 [[DSH协议与代理契约]] §4、§5，并同步 [[07-08-回收治理与离线交付层]] 与 [[09-二期前置实测与数据弹性底座层]] 里仍写 `in_flight == 0` 的旧表述。
- **核对**：`cd gateway && uv run pytest -q` `329` 通过、`22` 跳过（比改动前多 `6` 例，即新增用例数），`kb.py lint` 0 错 0 警 `[实测值]`（2026-12-09，Windows）。本机栈上页面断线后相邻 `7` 次重连的间隔为 `1`、`1`、`4`、`5`、`6`、`5` 秒 `[实测值]`，与上游退避阶梯一致——所以「重连不唤醒」是休眠守得住的前提。
- **本机栈实测（2026-12-09，Windows / Docker Desktop）**：新代码 09:35 上线后，工作空间容器 10:08:48 空闲休眠（审计 `reason=idle idle_minutes=30`），之后 3 分钟没有被唤醒 `[实测值]`。但 Nginx 日志显示页面的 WS 与 `/plugins/events` 早在 09:38:44 就已断开，休眠时没有标签页在线，所以这一轮没有覆盖「开着标签页」的情形，不能当作修复生效的证据。另实测到容器重启期间页面的 WS 重连收到 `7` 次 `503`，容器就绪后页面自动连上 `[实测值]`。
- **主线场景实测收口（2026-12-09，Windows / Docker Desktop，`dsh-v0.2.2-rc.5`）**：真实浏览器开着工作空间页面不动，容器在最后一次操作后整 `30` 分钟空闲休眠（审计 `reason=idle idle_minutes=30`，10:51:50）；随后 `5` 分钟内页面发起 `38` 次 WS 重连，全部收到 `503`，间隔从 `4` 秒拉长到 `6~10` 秒，没有新的 `container.launch`，容器保持休眠 `[实测值]`。
- **仍 `[待实测]`**：回到已休眠的标签页后页面能否自行恢复，还是必须刷新；千人规模下休眠标签页持续重连对网关与 Nginx 日志量的影响（实测单个后台标签页约 `6~10` 秒重连一次，未见浏览器节流，每次网关 `2` 行、Nginx `1` 行 `[实测值]`，2026-12-09）。
- **已知噪声（未处理）**：容器被停而 `/plugins/events` 流还开着时，网关日志多一条带堆栈的 `unhandled request error … exc=RuntimeError` `[实测值]`（2026-12-09，容器重启与带标签页的空闲休眠时各观察到一次，后者堆栈 `28` 行）。同一次还观察到 `/plugins/events` 流被切断后 `3` 秒页面重新请求了一次、收到 `503`，之后 `5` 分钟内没有再请求 `[实测值]`。

## 2026-12-09 — 完成第 11 层：网关内置 LLM 流式计量转发、配额治理与优雅排水
- **交付**：新增 `gateway/app/llm_proxy/{__init__.py, tokens.py, usage.py, store.py, service.py}` 与 `gateway/app/routes/llm_proxy.py`（虚拟子 Token `owhl_v1.` HMAC 派生与容器 IP/壳身份双校验、旁路只读 `SseUsageTap`/`JsonUsageTap` 与按需补 `include_usage`、异步批写入 + 同步 `_pending_by_user` 配额记账、角色/个人日与月配额 `429 insufficient_quota` 拦截、`/api/me/llm/quota` 与 `/api/admin/{quotas,llm/usage}` 接口及审计）；更新 `config.py`、`presets/{schemas,injector}.py`、`runtime/docker_backend.py`、`routes/portal.py`、`main.py`（`owhl_` 脱敏与 lifespan 优先落账）、`docker/gateway/Dockerfile`（`--timeout-graceful-shutdown 15`）、`deploy/docker-compose.dev.yml` 与 `gateway/.env.example`（含旧真实子 Key 轮换提醒）。
- **核对**：离线全量 `pytest` `336` 通过、`25` 跳过（含 `gateway/tests/test_layer11_llm_proxy.py` `7` 例与原有红线守卫测试）；生产拓扑真机 `test_layer11_live.py` `3` 通过（`65.22s`，零真实 Key 暴露、DSH 计量对齐、配额 `429` 零重试、伪造与 Nginx `/internal/` 封禁 `403`、网关重启保活与带 `30s` 慢流 `SIGTERM` `16.06s` 优雅排水）；真机回归 `test_layer10_live.py` `6` 通过、`1` 预期失败（`79.03s`）`[实测值]`（2026-12-09，Windows / Docker Desktop）。同步更新 [[11-内置LLM计量与配额治理层]]、[[status]]，下一步推进 [[12-门户焕新与统一管理后台层]]。

## 2026-12-09 — 第 11 层复审补丁：未计量请求留痕，`include_usage` 不容客户端关闭
- **复审发现**：账本只记「流完整读完且带 `usage`」的请求。点停止、断网，或脚本读完正文后在 `usage` 块到达前掐断连接，都不入账且毫无痕迹，配额可被绕过；另一条更省事的近路是客户端显式写 `stream_options.include_usage: false`，流正常读完但全程不带用量。
- **修复**：`gateway/app/llm_proxy/usage.py` 缺失或为 `false` 的 `include_usage` 一律补成 `true`；`service.py` 每个转发过的 `POST` 恰好落一行——有用量照实入账（哪怕流尾被掐），否则记 0 token 的未计量行，`status_code=499` 是客户端先走、`502` 是上游侧给不出数字，`aclose()` 先等被取消的流记完账再落库（仍在 `3` 秒预算内）；`store.py` 与 `routes/llm_proxy.py` 的用量汇总新增 `unmetered_count`。
- **时序依据**：uvicorn 到点取消请求任务后并不等它们结束就进入 lifespan，排水到期的那条记录会晚于落账开始才写出；离线用例确认去掉等待时顺序是「先落库、后记账」，加上后是「先记账、后落库」`[实测值]`。
- **核对**：离线全量 `pytest` `339` 通过、`25` 跳过（`gateway/tests/test_layer11_llm_proxy.py` `10` 例，新增未计量留痕、排水到期落账、收尾顺序三例）；生产拓扑真机 `test_layer11_live.py` `3` 通过（`59.42s`，排水用例 `SIGTERM` 后 `15.99s` 退出、已完成的 `2` 行照常入账、被取消的慢流留下 `1` 行未计量记录）；真机回归 `test_layer10_live.py` `6` 通过、`1` 预期失败（`80.34s`）`[实测值]`（2026-12-09，Windows / Docker Desktop）。- **未查明的偶发失败**：带本次改动的全量离线共跑 `8` 次，其中 `2` 次失败，都在 `test_proxy.py` 的 WebSocket 收尾用例（`test_ws_dual_authority_no_origin_401_retry_and_disconnect_cleanup`、`test_passive_ws_and_sse_reconnects_do_not_wake_sleeping_container_and_streams_share_cap` 各 `1` 次），现象是 `CancelledError` 从 Starlette 的 `WebSocketTestSession.__exit__` 逃出，这段代理代码本次没有改动，也没有走到计量的代码。对照：改动前的提交全量 `8` 次全过；工作区去掉本次新增的 `3` 个用例后全量 `4` 次全过；第 11 层与 `test_proxy.py` 两个文件成对跑 `12` 次全过（含新增用例 `6` 次）。失败只出现在「含新增用例的全量」这一组，但样本小、未达统计显著，也没有找到新增用例影响那段代码的具体途径，不能排除只是改变了时序，原因未查明 `[实测值]`（2026-12-09，Windows）。
- **仍未解决**：未计量行只让少记看得见，不占配额，脚本仍能拿到不占额度的用量，是否按日封顶待拍板。新坑 [[PIT-037-httpx流式读取不保留迭代器会悄悄断开连接]]；同步更新 [[11-内置LLM计量与配额治理层]]、[[ADR-004-内置LLM计量代理与纯文本预设快照]]、[[status]]。

## 2026-12-09 — 删除 host_port：运行时只走容器网络，容器只拿虚拟 Key，计费只留一个开关
- **决策**：[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]。删掉 `RUNTIME_NETWORK_MODE`、`CONTAINER_HOST_BIND`、`LLM_PROXY_ENABLED` 三个参数；`DOCKER_NETWORK`（默认 `openharness`）与 `INTERNAL_GATEWAY_URL`（默认 `http://gateway:8080`）留空取默认。`LLM_METERING_ENABLED` 只管配额拦截与账本，转发、鉴权、活跃度打点常开；容器环境里不再有写入真实上游 Key 的分支，网关缺真实 Key 时建壳即报错；伴侣常开。
- **代码**：`gateway/app/{config.py, main.py, runtime/docker_backend.py, presets/injector.py, presets/schemas.py, llm_proxy/service.py, routes/portal.py, routes/llm_proxy.py, companion/service.py, routes/companion.py}`、`deploy/docker-compose.dev.yml`、`deploy/.env.dev.example`、`gateway/.env.example`。本机联调必须带源码挂载覆盖文件 `deploy/docker-compose.source.yml`，不带它跑的是镜像里的旧代码（[[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]]）。
- **测试**：离线全量 `pytest` `341` 通过、`25` 跳过 `[实测值]`（Windows），新补「开关开或关，容器都只拿虚拟 Key」「关闭后照常转发、不拦配额、账本无行」等用例。真机用例迁到公共脚手架 `gateway/tests/_live_stack.py`，第 4、5、6 层改成容器化网关写法，`test_reaper_live.py` 与 `test_layer9_live.py` 带原因挂起、没有删除。**改后五个真机文件均未实跑** `[待实测]`：本机仓库目录带低完整性标签，venv 里的 Python 连不上 Docker 管道，用例曾整批静默跳过（[[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]]）；脚手架现在遇到「拒绝访问」直接报错而不是跳过。
- **文档**：同步 [[04-06-调度代理与Nginx接入层]]、[[07-08-回收治理与离线交付层]]、[[09-二期前置实测与数据弹性底座层]]、[[10-本地伴侣反向WSS与标准MCP层]]、[[11-内置LLM计量与配额治理层]]、[[DSH协议与代理契约]]、[[ADR-002-采用前缀路由与双插槽解耦]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 与相关坑笔记；[[PIT-016-随机端口漂移]] 标为不再适用。`kb.py lint`：`58` 篇笔记、`0` 断链、`0` 孤儿、`0` 结构问题，冷启动三文件 `4959/5000` 字符。
- **下一步**：等用户决定如何解除低完整性标签，再实跑五个真机文件；之后做「网内探针」恢复两份挂起的用例。


## 2026-12-10 — host_port 删除后的真机验收：五个文件跑通，顺手修掉一处循环导入
- **环境**：用户解除了仓库目录的低完整性标签（[[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]]），仓库里的 Python 重新连上引擎。Windows / Docker Desktop，引擎 `29.8.2`，镜像 `openharness-dsh:dsh-v0.2.2-rc.5`、`openharness-gateway:dev`（`f3b21aa445a4`）；用户自己的 compose 栈全程在跑，未被触碰。
- **真机结果**（一次一个模块，带 `-rs`，没有跳过、没有残留）`[实测值]`：`test_docker_backend_live.py` `4` 通过 `42.04s`（冷启动 `5.39` / `6.22` 秒、热唤醒 `5.30` 秒、删壳重建 `5.53` 秒；探活是网内一次性的 curl 容器，含探活开销）；`test_proxy_live.py` `1` 通过 `14.96s`（壳 `7.1` 秒可用，页面、插件包、`session/list`、WebSocket 各通一次）；`test_layer6_nginx_live.py` `1` 通过 `20.06s`（壳 `4.8` 秒，`35` MiB 上传、`301` MiB 得 `413`、SSE 洪峰强断、登录限流 `429`）；`test_layer10_live.py` `6` 通过、`1` 预期失败 `77.92s`；`test_layer11_live.py` `3` 通过 `57.68s`（排水 `16.06s`，`2` 行完成、`1` 行未计量）。合计 `15` 通过、`1` 预期失败。`test_reaper_live.py`、`test_layer9_live.py` 仍带原因挂起。
- **实跑抓到并修掉的四处**：① `test_docker_backend_live.py` 建 `DockerBackend` 时没指定 `docker_network`，测试容器落到了默认的 `openharness` 网络（正是 compose 栈用的那个），网内探活按名字找不到它；② 产品代码循环导入：`app/presets/injector.py` 为拿 `LLM_TOKEN_ENV` 去依赖 `app.llm_proxy` 包，`import app.runtime.base` 与 `import app.proxy.handshake` 当第一个导入时报 `ImportError`，而 `app.main` 不受影响、离线用例看不到。常量下沉到 `app/config.py`，新增守卫 `gateway/tests/test_import_order.py`（`app` 下每个模块轮流当第一个导入），新坑 [[PIT-040-底层模块为拿常量去import上层包会形成循环导入]]；③ `test_layer11_live.py` 抽公共代码时丢了 `import time` 与 `_NODE_LLM_REQUEST`；④ 公共的 `House.launch()` 没带 `Origin`，被同源校验以 `403` 拒绝，改为自己带。
- **核对**：离线全量 `pytest` `342` 通过、`25` 跳过 `[实测值]`（Windows）；`kb.py lint`（Obsidian 在线）`59` 篇笔记、`0` 断链、`0` 孤儿、`0` 结构问题，冷启动三文件 `4955/5000` 字符。
- **文档**：[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]] 验收状态、[[04-06-调度代理与Nginx接入层]]、[[10-本地伴侣反向WSS与标准MCP层]]、[[11-内置LLM计量与配额治理层]]、[[PIT-020-假上游keep-alive竞争]] 里为这次改写留的 `[待实测]` 换成实测值。
- **下一步**：第二步做「网内探针」，恢复两份挂起的真机用例。全部改动仍在 `gb/06` 工作区，未提交。

## 2026-12-10 — 第二步「网内探针」：两份挂起的真机用例恢复，七份真机文件全部通过
- **做法**：Windows / Docker Desktop 上宿主机进不了 Docker 的用户定义网络，所以在公共脚手架 `gateway/tests/_live_stack.py` 里加了三个帮手，没有改产品代码。`ShellRelays`：宿主机进程里的 httpx 客户端照常按容器名发请求，传输层在后台把它改道到一个临时中继容器的端口，`Host` 头保持容器名，DSH 看到的请求和生产里网关发出来的一样；`readiness_in_network`：就绪检查由网内一个一次性容器代问 `/favicon.svg`，走的是 `DockerBackend` 自己的 `readiness` 注入口；`llm_door`：一个网络别名就叫 `gateway` 的中继容器，把 DSH 发给 `http://gateway:8080` 的模型请求转给本机的模型桩。
- **真机结果**（一次一个模块，带 `-rs`，没有跳过、没有残留）`[实测值]`：`test_reaper_live.py` `5` 通过 `36.42s`，`test_layer9_live.py` `4` 通过 `116.42s`。脚手架改动后另外五个重跑：`test_docker_backend_live.py` `4` 通过 `42.84s`、`test_proxy_live.py` `1` 通过 `13.62s`、`test_layer6_nginx_live.py` `1` 通过 `20.21s`、`test_layer10_live.py` `6` 通过、`1` 预期失败 `80.26s`、`test_layer11_live.py` `3` 通过 `59.92s`。七份合计 `24` 通过、`1` 预期失败。
- **测到的数** `[实测值]`：网关自己的探测按名字经中继首发 `0.06` 秒、复用缓存 Cookie `16` 毫秒；休眠后热唤醒 `4.95` 秒、数据还在；不带中继、在容器旁边跑同一个探测 `0.048` 秒。第 9 层：台账首个区间按引擎时间戳活了 `8.2` 秒，重启对齐后 `2` 个区间、`1` 个开着；满员时最老的空闲容器被睡，新人 `5.8` 秒进来、卷在；两轮慢对话（`20` / `25` 秒）期间 `session/list` 对两个用户都回答 `running: true`。
- **事故（测试删了用户真实栈里的壳）**：`test_reaper_live.py` 第一次真跑时，在宿主机进程里拼出来的回收器把同一台机器上真实 compose 栈的 `dsh-user-admin` 当成自己的壳删掉了（它已停机 `19` 小时，用例把超期时间设成 `1` 小时）。卷 `dsh-home-admin` 完好（约 `1.3` MB），管理员下次打开工作空间时网关会在同一个卷上重建壳。根因是 `DockerBackend.list_managed()` 只按标签 `managed-by=openharness` 认壳。修复：脚手架新增 `OwnShells`，`list_managed()` 只返回用户名带本模块前缀的壳，两份用例都改用它；新坑 [[PIT-041-在跑着真实栈的机器上拼装回收器会回收别人栈里的壳]]。
- **更正一条旧结论**：[[PIT-005-DSH的页面与API每次都要Cookie]]（原名「DSH握手激活后免Cookie放行」，经 `kb.py rename` 改名）。2026-12-05 记的「握手之后不带 Cookie 也放行」是测试误判：当时测试用的 httpx 客户端把握手换来的 Cookie 存进了自己的罐子，后面的请求自动带上。请求改为按容器名发出后罐子不再补 Cookie，如实得到 `401`；随后用两个互不相干的客户端重测并对照镜像内源码，确认 DSH 的 `/` 与 `/api/*` 每次都要该主机的 Cookie，握手前后不带都是 `401`。[[DSH协议与代理契约]]、[[安全边界与个人卷红线]]、[[ADR-003-容器即边界与零改源码审批]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]]、[[PIT-015-握手端点不受Host约束]] 同日更正。决策不变：模块 B 仍是硬闸门；风险前提变小，要不要调整它的优先级由用户拍板。
- **核对**：离线全量 `pytest` `342` 通过、`25` 跳过 `[实测值]`（Windows）；`kb.py lint`（Obsidian 在线）`61` 篇笔记、`0` 断链、`0` 孤儿、`0` 结构问题，冷启动三文件 `4873/5000` 字符。
- **文档**：[[07-08-回收治理与离线交付层]]、[[09-二期前置实测与数据弹性底座层]]、[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]] 里的「挂起」换成实测结果，[[status]]。
- **收尾时撞到的新坑**：`kb.py append` 追加本条（当时 `4248` 字节）时被静默丢弃却返回成功，本条因此分两段写入并逐段读回确认；二分测得上限是内容 `4087` 字节，见 [[PIT-042-知识库追加内容超过4087字节时静默丢弃且返回成功]]，操作手册 3.2 加了一行提醒。
- **提交状态**：第一步的代码与文档已随提交 `df088ea`（2026-12-10 10:19）入库；本条的改动（`gateway/tests/` 下三个文件与文档）仍在 `gb/06` 工作区，未提交。

## 2026-12-10 — 代码与知识库巡检：补齐漏项、消除口径矛盾与跨笔记重复、修复 WS 收尾偶发取消逃逸
- **代码与工具修复**：① `gateway/tests/test_docker_backend_live.py` 补齐 `OwnShells` 前缀隔离与 `_env_file=None`，与 [[PIT-041-在跑着真实栈的机器上拼装回收器会回收别人栈里的壳]] 对齐；② `.gitignore` 补 `pytest-of-*/`（[[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]]），`gateway/app/main.py` 与 `runtime/base.py` 更新过时模块说明，`test_layer1_base.py` 用例名对齐七张控制面表；③ `scripts/kb.py` `cmd_write` 对超过 `4000` 字节参数或 CLI 静默未落盘自动改走本地写入并补单测，[[PIT-042-知识库追加内容超过4087字节时静默丢弃且返回成功]] 标为 `resolved`；④ 定位并修复 `test_proxy.py` WebSocket 收尾偶发 `concurrent.futures.CancelledError`（`WsProxy`/`HttpProxy` 改用 `asyncio.wait` 排空已取消子任务，保留 AnyIO `CancelScope` 取消标记，新增 [[PIT-043-先cancel子任务再gather会抹掉AnyIO取消标记]]，目标用例连续 `15` 轮全过 `[实测值]`）。
- **知识库去重与纠偏**：修正 [[安全边界与个人卷红线]]（真实模型密钥只留网关不进容器）、[[07-08-回收治理与离线交付层]] / [[PIT-019-uvicorn关闭挂死]] / [[单Worker防阻塞与背压铁律]]（--timeout-graceful-shutdown 15）、[[01-03-底座认证与预设注入层]] / [[09-二期前置实测与数据弹性底座层]]（七表口径与已清完的旧注释待办）；精简 [[status]]、[[ADR-002-采用前缀路由与双插槽解耦]]、[[ADR-003-容器即边界与零改源码审批]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]]、[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]] 及第 4~11 层开发卡中关于 host_port 删除历史与过渡轮次计数的重复叙述。冷启动三文件从 4873/5000 降至 4177/5000 字符，kb.py lint 零错误零告警。

## 2026-12-10 — 复核评审提交 `2184171`：改回 3 处文档与 1 处归类，五个真机文件在改后代码上重跑通过
- **复核范围**：`2184171`（代理收尾、`kb.py`、`test_docker_backend_live.py` 与 25 篇笔记）。结论：改动合理，可以保留。它修掉了 2026-12-09 起记录的 WebSocket 收尾偶发取消逃逸（[[PIT-043-先cancel子任务再gather会抹掉AnyIO取消标记]]），并补上了我上一步漏掉的几处同步。
- **复核依据** `[实测值]`：HEAD 离线全量 `pytest` `343` 通过、`25` 跳过。PIT-043 另用确定性实验复核：取消在「刚取消子任务、正在等它结束」之后的第 `1`、`2` 个事件循环节拍到达时，旧写法（`8cc87d4`）有裸 `CancelledError` 逃出 AnyIO 作用域，新写法 `6` 个时机全部被正常吸收。已装的 AnyIO `4.16.0` 用 `Cancelled via cancel scope …` 这条消息区分自己的取消，CPython `3.12` 的 `gather` 被取消时按最后一个子任务重新生成取消错误，与坑笔记写的一致。新旧提交各跑 `6` 遍离线全量都全过，偶发失败没有复现，统计上不构成证据。
- **文档修复**：① 上一条「代码与工具修复」那一行被 PowerShell 双引号里的反引号转义弄坏（`5` 个控制字符，`runtime/base.py`、`test_layer1_base.py`、`resolved`、`test_proxy.py`、`asyncio.wait` 缺首字母，行内代码标记全丢），只修复这一行，并补回文件末尾的换行；② [[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]] 把「谁打的标签」从 `[待实测]` 写成了事实，改回「测到的两件事加一条推测」；③ [[04-06-调度代理与Nginx接入层]] 把 2026-12-05 的冷启动基线挂到了 `capacity_and_security` 名下，那篇里是另一组数，已分开写；④ [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]] 与 04-06 卡把 `test_docker_backend_live.py` 归进「容器化网关」，它其实不起网关容器，已改回。
- **真机补跑（`2184171`，Windows / Docker Desktop，一次一个，没有跳过、没有残留）** `[实测值]`：`test_docker_backend_live.py` `4` 通过 `44.58s`（冷启动 `8.98` / `5.41` 秒，前者是 Docker Desktop 重启后建的第一个壳；热唤醒 `5.25` 秒、删壳重建 `5.41` 秒，都含网内探活开销）、`test_proxy_live.py` `1` 通过 `13.46s`、`test_layer6_nginx_live.py` `1` 通过 `19.97s`、`test_layer10_live.py` `6` 通过、`1` 预期失败 `81.90s`、`test_layer11_live.py` `3` 通过 `59.24s`（优雅排水 `16.06s`）。回收器与第 9 层两份不受该提交影响，没有重跑。
- **拍板（2026-12-10）**：三期模块 B 的优先级暂不调整；暂不给部署加命名空间。都以后再说。已记入 [[status]]、[[PIT-005-DSH的页面与API每次都要Cookie]]、[[PIT-041-在跑着真实栈的机器上拼装回收器会回收别人栈里的壳]]。
- **核对**：`kb.py lint`（Obsidian 在线）`62` 篇笔记、`0` 断链、`0` 孤儿、`0` 结构问题，冷启动三文件 `4204/5000` 字符。
- **提交状态**：以上改动仍在 `gb/06` 工作区，未提交。

## 2026-12-10 — 堵上 `kb.py` 的第二个漏洞：Obsidian 命令行报了错、退出码却是 `0` 时，按失败处理
- **现象**：`python scripts/kb.py append log.md ""` 打印了 `Error: Missing required parameter: content`，退出码却是 `0`。用不改文件的命令逐个试过，命令行的每一种失败都是「标准输出第一个非空行以 `Error:` 开头、退出码 `0`」`[实测值]`：参数缺失、子命令不存在、笔记不存在时的 `read` / `rename` / `move`。新坑 [[PIT-044-Obsidian命令行报错时退出码仍是0]]。
- **影响**：`kb.py` 里写日志（`append` / `create`）、`rename` / `move` 等透传命令和 `search` 原来都把命令行的退出码原样返回，只看退出码的调用方会把失败当成功。`rename` / `move` 最要紧，它们负责改名后同步全库双链。
- **修复**：`scripts/kb.py` 新增 `_cli_failure` 与 `_exit_code`，标准输出或标准错误的第一个非空行以 `Error:` 开头就按失败处理（退出码 `1`，并在标准错误上补一行说明），上述三处都改走它。只看第一个非空行，避免把笔记正文里以 `Error:` 开头的句子误判成失败。新增 `gateway/tests/test_kb_tooling.py::test_cli_errors_exit_nonzero_even_when_the_cli_returns_zero`；换回修复前的 `kb.py`，该用例失败 `[实测值]`。
- **核对** `[实测值]`：在真实的 Obsidian 命令行上，`append log.md ""` 与给不存在的笔记改名都返回 `1`，日志文件大小不变；`search` 照常返回 `0`。离线全量 `pytest` `344` 通过、`25` 跳过；`kb.py lint`（Obsidian 在线）`63` 篇笔记、`0` 断链、`0` 孤儿、`0` 结构问题，冷启动三文件 `4204/5000` 字符。
- **手册**：`.agents/skills/openharness-kb/SKILL.md` 3.2 补了两句：命令行报错时 `kb.py` 的退出码是 `1`；带反引号的条目不要经 PowerShell 的双引号传，上一条日志被弄坏就是这个原因。
- **提交状态**：仍在 `gb/06` 工作区，未提交。

## 2026-12-10 — 两项小抽取，并把分层解耦写进规矩（红线 6）
- **抽取一**：`routes/admin.py` 与 `routes/llm_proxy.py` 各写一份的 `_json` / `_require_admin` / `_read_object` 合并成 `gateway/app/routes/common.py`（`json_error` / `require_admin` / `read_json_object`），两处共 `60` 个调用点改为引用 `[实测值]`。两份的请求体上限原先是 `8192` 和 `4096` 字节，统一为 `8192`。
- **抽取二**：虚拟 LLM 令牌模块从 `gateway/app/llm_proxy/tokens.py` 挪到 `gateway/app/auth/llm_tokens.py`，`runtime/docker_backend.py` 与 `llm_proxy/service.py` 都改从 `auth` 取。此前 `runtime` 为了令牌引用 `llm_proxy`，`llm_proxy` 又引用 `runtime`；现在包之间 `0` 个环 `[实测值]`。`app.llm_proxy` 不再转出口令牌函数，四个测试文件的 import 同步改了（[[PIT-040-底层模块为拿常量去import上层包会形成循环导入]] 补了这第二处）。
- **规矩**：`AGENTS.md` 红线新增第 6 条，细则在新契约 [[分层与解耦契约]]（依赖方向、公用代码放在哪、欠账名单、基线数字）。新守卫 `gateway/tests/test_structure.py` 四条：包之间不许互相引用、模块之间不许互相引用、`routes/` 与 `proxy/` 不许直接引用 `app.db` 与 `sqlalchemy`、一个函数名只许在一个模块里定义（现有欠账 `_extract_bearer` 与 `_to_naive_utc` 登记在 `_KNOWN_DUPLICATES`，只减不增）。故意把互相引用加回去、把小工具再抄一份、让路由直接引用数据库，对应那条用例都失败 `[实测值]`。
- **量尺寸**：新增 `scripts/code_xray.py`（只读，只用标准库）。两项抽取之后 `[实测值]`：`53` 个模块、`9,669` 行代码，超过 `100` 行的函数 `11` 个，`app.state` 引用 `102` 处，测试 `22` 个文件 `308` 个用例函数。
- **核对** `[实测值]`：离线全量 `pytest` `352` 通过、`25` 跳过（抽取前 `344`，新增 `8` 条用例）；`kb.py lint`（Obsidian 在线）`64` 篇笔记、`0` 断链、`0` 孤儿、`0` 结构问题，冷启动三文件 `4414/5000` 字符。
- **提交状态**：`gb/06` 工作区，未提交。

## 2026-12-10 — 第 12 层前半段（12a）：门户三页焕新与统一后台 `/admin`
- **范围**（用户 2026-12-10 拍板拆段）：12a 做门户三页与统一后台（对容器只读，不提供休眠、重启）；12b（角色预设编辑器、发版与回滚、插件源字段可选）未开始；单容器的休眠与重启挪到第 13a 层。推后事项与去向记在 [[12-门户焕新与统一管理后台层]] §4。
- **零构建底座与门户三页**：新增 `gateway/app/static/`（`owh.css`、`shared.js`、`portal.js`、`admin.js`），网关在 `/static` 提供，带 `cache-control: no-cache`。四个模板改用这套样式，模板改为第一次访问时才读盘（新模块 `gateway/app/routes/pages.py`）。启动页加三段动画，按 `/api/me/container/status` 推进；内嵌本地伴侣卡片，可在浏览器里生成并下载 `companion.config.json`。新配置 `COMPANION_DOWNLOAD_URL`（可选）。
- **统一后台**：`/admin` 一个页面四个页签（容器只读、Token、账号、审计），`/admin/containers` 与 `/admin/` 都 `303` 过去；不再每 `10` 秒轮询。后端配套改动：`GET /api/admin/overview` 每行加 `companion_online`；`/api/admin/audit` 支持按动作、目标精确筛选，新增 `/api/admin/audit/actions`；`PUT /api/admin/quotas/...` 必须同时带日、月两项；`/api/admin/llm/usage` 加 `quota_windows`（与 `get_usage_totals` 共用新方法 `quota_window_starts`）。
- **走过的弯路**（都已改掉，记下来免得重犯）：① 把读模板的小工具放进了 `routes/common.py`，而登录模块要用它、`common` 又依赖登录模块，形成互相引用、网关起不来——改完结构没先跑守卫测试；现在放在不依赖任何路由的 `routes/pages.py`。② 以为 `static/` 要登记进打包清单，登记后安装包构建直接失败（[[PIT-045-打包清单里重复登记目录会让安装包构建失败]]）。
- **测试**：新增 `gateway/tests/test_layer12_admin_ui.py` `20` 条，六处故意改坏对应用例都失败 `[实测值]`；`test_reaper.py`、`test_proxy.py`、`test_proxy_live.py` 里对着旧页面写法的断言已改；`test_layer6_nginx_live.py` 加了「样式、脚本、后台页经 Nginx 可取」。离线全量 `pytest` `372` 通过、`25` 跳过 `[实测值]`。
- **真机** `[实测值]`（Windows / Docker Desktop，七个模块逐个跑，`24` 通过、`1` 预期失败，无残留）：`test_layer6_nginx_live` `1` 通过 `24.12s`；`test_proxy_live` `1` 通过 `12.51s`；`test_docker_backend_live` `4` 通过 `43.36s`；`test_reaper_live` `5` 通过 `40.01s`；`test_layer9_live` `4` 通过 `119.08s`；`test_layer10_live` `6` 通过 `1` 预期失败 `81.42s`；`test_layer11_live` `3` 通过 `59.05s`。
- **浏览器实测** `[实测值]`：用假数据起预览（不连 Docker），逐页看过并按看到的样子改了五处——登录页标题与按钮居中、时间列去掉秒、角色下拉用角色名、未计量的行加标签、伴侣设备名不重复显示平台。
- **结构**：`code_xray.py` 现在 `54` 个模块、`9,806` 行代码，包与模块的引用环都是 `0`。知识库体检 `kb.py lint` 干净：`65` 篇笔记（坑笔记 `36` 篇）、断链 `0`、冷启动三文件 `4385/5000` 字符 `[实测值]`。和上一次提交逐文件比过，「待实测」标记没有哪一处被改写成既定事实：只有第 12 层卡片多了两处（新想法、新列的未验证项），其余文件处数不变。
- **提交状态**：`gb/06` 工作区，未提交。

## 2026-12-11 — 往 12a 里加四样：列名改名、登录后先配伴侣再进工作空间、自助注册、后台按姓名认人

- **起因**：用户提了两件事。一是登录页加注册（身份证号、姓名、部门、手机号、密码），后台按姓名认人、点姓名看详情，并在进容器之前就能配好伴侣；二是后台容器表的「在途」容易被读成「正在处理的任务数」。用户当天定下先做「伴侣先行的网页侧」和「注册」，列名改成「并发/长连接」。

- **做了什么**（详见 [[12-门户焕新与统一管理后台层]] §1、§2）：`users` 表加 `full_name`、`department`、`phone` 三列（数据库升级第 `3` 步）；新增 `/register` 与三个开关；身份证号只作登录名，账号代号换成不含它的编码；启动页不再自动起容器，左边「进入工作空间」、右边伴侣卡片，伴侣没在线时点进入先确认；后台各页签显示姓名，点姓名弹出右上角详情卡，账号列表最新在前并带搜索框。

- **测试** `[实测值]`：新增 `gateway/tests/test_signup.py` `28` 条、启动页一条、数据库升级一条；十四处故意改坏，对应用例都失败。离线全量 `pytest` `402` 通过、`25` 跳过。真机七个模块逐个跑，`24` 通过、`1` 预期失败、无残留；`test_layer6_nginx_live.py` 多了「经真实 Nginx 注册并登录」「登录页刷爆后注册页同样被拒」。安装包能构建，五个页面与四个脚本都在包里。

- **浏览器实测** `[实测值]`（假数据预览，不连 Docker）：注册出错与成功三种结果、身份证号登录、伴侣离线时的确认、伴侣上线后徽标自动变绿、详情卡、搜索、审核、手机宽度。看页面时改了四处，其中「注册关闭时页面一片空白」记成了 [[PIT-046-提示语放在被隐藏的表单里测试全绿但页面空白]]。

- **推后**（去向见第 12 层卡片 §4）：在网页上点一下就启动本机伴侣（要改伴侣程序，排在这次「网页侧」之后）；注册接口在网关进程内的限流（只在脱离 Nginx 时才需要）。

- **知识库**：`kb.py lint` 干净——`67` 篇笔记（坑笔记 `38` 篇）、断链 `0`、冷启动三文件 `4891/5000` 字符 `[实测值]`，余量只剩约一百字符。和上一次提交逐文件比过「待实测」标记，处数都没有变。收尾时踩了一个新坑：全量测试跑着的时候去跑 `kb.py sync`，文档一致性用例误报（[[PIT-047-测试跑着时跑同步脚本文档一致性用例会误报]]）。

- **提交状态**：`gb/06` 工作区，未提交（12a 本身已提交为 `cfb64c0`、`6f8db35`）。

## 2026-12-11 — 12a 复审修正与知识库精简

- 本地认证兼容旧身份证号登录名的末位大小写，新建账号统一存大写 `X`。网页注册由服务端要求两次密码一致，JSON 调用仍可只提交一次。审计页改用请求体传筛选条件，旧 GET 接口保留。个人信息边界见 [[安全边界与个人卷红线]] §5。
- [[status]] 保留进度和下一步，[[12-门户焕新与统一管理后台层]] 集中记录行为与验收入口。[[PIT-047-测试跑着时跑同步脚本文档一致性用例会误报]] 归为知识库收尾问题，具体交错时序仍 `[待实测]`。
- 2026-12-11 本机离线定向回归（`test_signup.py`、`test_layer12_admin_ui.py`）`52` 通过，全量 `405` 通过、`25` 跳过 `[实测值]`。冷启动三文件 `4143/5000` 字符，知识库本地 lint 无断链或结构诊断 `[实测值]`。

## 2026-12-11 — 全项目巡检与纠偏

- **部署与运行时**：HTTP 跳转使用 `PUBLIC_ORIGIN` 的 HTTPS 主机和端口，Compose 传递回收开关，DSH 镜像默认遥测值与网关统一。容器计数、回收和按名操作核对配置网络，历史事故及剩余边界见 [[PIT-041-在跑着真实栈的机器上拼装回收器会回收别人栈里的壳]]。
- **首启与重启**：仓库未附带 `admin` 预设时，新引导管理员使用 `default`。重启前完成预设校验，错误预设不会停掉正在运行的容器。相关规则见 [[01-03-底座认证与预设注入层]]、[[04-06-调度代理与Nginx接入层]]。
- **伴侣与计量**：清理初始化失败或连接被拒后留下的 MCP 子进程。待入库用量按实际配额日/月计入，后台说明个人空值继承角色额度。见 [[10-本地伴侣反向WSS与标准MCP层]]、[[11-内置LLM计量与配额治理层]]。
- **知识库**：README 改为本机启动入口，协作规则归手册；收口运行时 ADR、回收卡和计量卡重复的规则及历史验收。生产断网交付和非受信多租户边界依然见 [[99-三期选装模块路由]]，待实测口径按各卡保留。
- **配置与输入**：Docker 构建上下文排除本地 `.env` 与伴侣配对文件，Git 忽略伴侣配对文件。格式错误的同源校验输入直接拒绝。
- **验证（Windows / Docker Desktop）**：网关离线 `409` 通过、`25` 跳过；七组 Docker 真机 `24` 通过、`1` 预期失败；伴侣 Node 测试 `12` 通过；包和模块导入环均为 `0`。知识库本地 lint 零断链、零结构错误，冷启动 `3896/5000` 字符 `[实测值]`。真机回归使用本机已有镜像，Dockerfile 的遥测默认值改动待镜像重建后生效。

## 2026-12-11 — 配置合并为 `deploy/.env` 一份，并清理纠偏遗留

- **配置**：`deploy/.env` 成为唯一配置文件，Compose 经网关的 `env_file` 把它整体交给网关；`gateway/.env.example` 删除，`Settings` 只读进程环境变量。编排文件写死的 `COOKIE_SECURE`、`ALLOW_INSECURE_COOKIES`、`MAX_BODY_MB`、`DATA_DIR`、`DOCKER_HOST` 优先。背景、边界和「含 `$` 的值加单引号」见 [[ADR-007-配置只留deploy的env一份并由Compose整体交给网关]]。
- **示例与守卫**：`deploy/.env.dev.example` 列全设置，注释行给出默认值。新增 `gateway/tests/_env_example.py`；`test_layer1_base.py` 守三件事：示例里的名字都是真实设置、每个设置都在示例或写死名单里、示例写出的默认值等于代码默认值。
- **实测**（Windows / Docker Desktop，Compose `v5.5.1`）：临时目录里的一次性网关容器收到 `IDLE_STOP_MINUTES=60`，写死项不受 `.env` 影响；单引号里含 `$` 与 ` #` 的值原样到达，不加引号的 `pa$ss` 到达为 `pa` `[实测值]`。本机真实 `deploy/.env` 里没有此前不生效、合并后会生效的设置。
- **纠偏遗留**：[[04-06-调度代理与Nginx接入层]] 的受管判定补上网络一项；[[PIT-013-Telemetry枚举非法]] 的待办改为镜像重建后重跑验证脚本；`gateway/tests/_live_stack.py` 的 `OwnShells` 说明按现状改写。
- **验证**：网关离线 `410` 通过、`25` 跳过，第 6 层真机 `1` 通过（`19.96s`）`[实测值]`；`kb.py lint` 零断链、零结构错误，冷启动三文件 `4015/5000` 字符 `[实测值]`。

## 2026-12-11 — 固定配置按大写环境变量名读取

- 网关对 Compose 固定的五项设置只读取标准大写环境变量名。回归用例覆盖大小写变体并存、Cookie 只出现非大写拼法时拒绝启动，并校验固定项与 Compose 清单一致。见 [[ADR-007-配置只留deploy的env一份并由Compose整体交给网关]]。
- Windows / Docker Desktop 的临时 Linux 容器从工作区加载网关代码，确认五项固定值均生效，小写的 `idle_stop_minutes` 仍可读取 `[实测值]`。
- 网关离线全量 `412` 通过、`25` 跳过 `[实测值]`。

## 2026-12-11 — 修：整套服务重建之后，停着的工作空间起不来

- **起因**：用户反馈 admin 工作空间无法启动。网关日志是 `failed to set up container networking: network <id> not found`——服务栈被删除重建，`openharness` 网络换了编号，停着的壳还记着旧编号，Docker 拒绝启动它。用户让改成「发现壳连着的网络不存在，就删壳重建」。

- **改动**：`DockerBackend._is_stale()` 多比一项——壳记录的网络编号与 `DOCKER_NETWORK` 当前的编号不一致就重建，数据卷保留。排查过程、Docker 删网络的规则（有容器在跑时删不掉）和一个相邻的小盲区，记成了 [[PIT-048-整套服务重建后停着的工作空间起不来]]。

- **验证** `[实测值]`：真机用例先在真 Docker 上复现（旧壳 `start` 被 `404` 拒绝），再确认网关自动重建用时 `6.52` 秒、卷里的文件还在。这一下网络查询要经过 `docker-socket-proxy`，用锁定版本的代理实测：`NETWORKS=1` 时放行，关掉后经网关重启工作空间直接失败；`test_proxy_live.py` 因此多了一步「经网关重启工作空间」（`5.2` 秒），长期守着这个开关。七个真机模块逐个重跑：`25` 通过、`1` 预期失败、无残留，用户的栈与 admin 工作空间未动。

- **测试**：离线新增两条（网络被重建过的壳会重建；网络本身不存在时报错且不删壳），四套假引擎补上了网络编号。离线全量 `414` 通过、`26` 跳过（多出的一个跳过是新真机用例）。踩到并记下：测试里别在网关背后直接停壳——网关最多 `5` 秒内仍认为它就绪，第一个页面请求会 `502`；要唤醒就用 `POST /api/me/container/restart`。

- **提交状态**：`gb/06` 工作区，未提交。

## 2026-12-11 — 身份证号统一登录

- 员工和管理员改用身份证号与密码登录。后台新增与自助注册共用校验。账号主键改为随机账号 ID，号码加密。账号接口与审计的信息边界见 [[安全边界与个人卷红线]] §5。
- 本机开发库和三个旧个人卷已清空，预设文件校验值一致。源码栈 HTTPS 就绪 `[实测值]`。首启管理员与自助审核见 [[01-03-底座认证与预设注入层]]、[[12-门户焕新与统一管理后台层]]。
- 回归 `[实测值]`：网关离线 `402` 通过，Docker 真机 `25` 通过、`1` 预期失败，伴侣 `12` 通过。

## 2026-12-14 — 页面名称改为配置项，门户与后台页面焕新

- **名称配置**：新增设置 `BRAND_NAME`（默认 `OpenWebHarness`，单行、最长 `64` 字符，留空按默认）。登录、注册、启动、报错、管理后台五个页面的标题和页内名称都从它取；启动页脚本从页面的 `boot` 数据里读，接口文档页的标题也跟随。页面渲染收口到 `gateway/app/routes/pages.py` 的 `render()`：名称最先填入，其余字段先转义再替换，读模板的函数不再对外。示例文件 `deploy/.env.dev.example` 同步加了一行。改了 `deploy/.env` 里的值之后要重建网关容器才生效（`docker compose up -d`），只重启不行 `[待实测]`。
- **拍板**：用户选了只加一个 `BRAND_NAME`。标语、Logo、页脚、配色以后真要改时再做，去向记在 [[12-门户焕新与统一管理后台层]] §4。
- **伴侣文案**：伴侣离线提示（`gateway/app/companion/bridge.py`）和角色技能说明里的「OpenWebHarness 伴侣」统一改称「本地伴侣」。[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] 和 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]] 引用的是当时的实测原文，各加了一行说明，原文未动。
- **页面焕新**（`gateway/app/static/`、`gateway/app/templates/`）：样式表顶部补齐变量（次级主色、大阴影、光晕、三档圆角），登录、注册、启动、报错页加一层品牌色背景，卡片加大圆角和阴影；登录页两个按钮上下排列；注册表单短字段两两并排；启动页顶部加方标和名称，三段进度改成节点连线；后台页签滚动时固定；全站补键盘焦点框；新增标签页图标 `favicon.svg`。另修了后台「容器」表里伴侣徽章画满整格的问题（`admin.js`）。
- **中途撤回的两处**：给弹窗加入场动画后，应用内浏览器在弹窗打开时截图会卡住，去掉后恢复，动画没有保留；原本想把页面居中改成自动外边距，核对后发现现有写法在内容超高时本来就正常，没有改。
- **验证** `[实测值]`：不依赖 Docker 的假数据预览里，逐个看过五个页面的深色与浅色、登录、注册、启动三个页面的 `390` 宽手机布局，以及注册被拒、`404`、`500`、新建账号弹窗、启动中和自定义名称。网关离线全量 `405` 通过、`26` 跳过。真机用例这一轮没有跑。
- **提交状态**：`gb/06` 工作区，未提交。


## 2026-12-14 — 拍板裁剪第 13 层范围并完成 12b 角色预设编辑器与发版回滚
- **更正上条提交状态**：2026-12-14 页面焕新改动已于提交 `fc934a6` 入库 `gb/06`，[[status]] 已同步刷新。
- **范围拍板（[[13-受控运维面板与模板工作台层]]）**：二期仅保留 **13a 受控运维面板**（单容器安全休眠与重启 + 强停兜底 + 按角色休眠空闲容器 + 脱敏尾部日志 + 水位告警 + 三重闸门清卷）；**13b `/t/<role>/` 模板工作台**（含模板容器计量分支）、**重置个人配置覆盖** 与 **紧急排障终端** 统一推后，已有的少量模板占位桩留存不动。
- **前置抽取与安全护栏**：`gateway/app/routes/common.py` 新增 `audit_store`、`MAX_PRESET_JSON_BODY`（`512 KiB`）并参数化 `read_json_object`；`gateway/app/presets/fs.py` 抽出 `ensure_readable_dir`（`0755`）与 `write_atomic`（`0644`）供渲染与发版共用；`schemas.py` 与 `llm_proxy/service.py` 锁死 `api_key_env` 仅接受 `OPENHARNESS_LLM_*` / `LLM_API_KEY*` 且 `base_url` 禁止指向 `docker-socket-proxy` / `gateway` / `2375` / `2376`；`RolePreset.plugin_registry` 与 `plugin_index_url` 改为可选并从 `data/presets/default/preset.yaml` 移除。同步更新 [[分层与解耦契约]]（补充 13a 前需合并三处安全休眠与下沉 `redact_secrets`）。
- **12b 交付**（[[12-门户焕新与统一管理后台层]] §3）：新增 `gateway/app/presets/store.py`、`gateway/app/routes/admin_presets.py`、`gateway/app/static/admin_presets.js` 与 `admin.html`「预设」页签（`base_url` / `api_key_env` / `image` 只读保留、支持 `SKILL.md` 在线编辑上传与 `PIT-036` YAML 文件头校验、`releases/v<N>/` 不可变快照、`skills_dir` 指针切换与一键回滚、操作审计）。
- **核对** `[实测值]`：`kb.py sync` 同步完成，`kb.py lint` 0 错 0 警（冷启动三文件 `4065/5000` 字符），网关离线全量 `pytest` `423` 通过、`26` 跳过（含 `test_layer12b_presets.py`）。真实 Linux 下容器网关写技能文件权限仍 `[待实测]`。当前改动在 `gb/06` 工作区，未提交。


## 2026-12-14 — 12b 预设编辑器复审修订
- **复审方法**：另一助手写的 12b 离线全量 `423` 通过，但问题都在测试没覆盖的地方。用一次性预设目录跑 `5` 个探针，并在假数据预览里实际操作「预设」页签，坐实 `11` 条问题，当天全部改完。
- **发版丢文件**：原来发版只保留每个技能的 `SKILL.md`，参考资料、脚本和顶层 `.md` 既不进新版本也不进 `v1` 备份，回滚也找不回。`presets/store.py` 现在把这些文件原样带进新版本；编辑器删掉的技能才留下不带；符号链接拒绝保存。
- **技能校验对齐 DSH**：从镜像里读出加载器源码复核（`dsh-v0.2.2-rc.5`）。除 `name` 正则外，还补上 `---` 必须独占一行、三个旧写法的开关字段、开关必须是布尔值这几条；前端新建技能的标识用同一条正则。见 [[PIT-036-SKILL缺YAML文件头时DSH整份忽略模型永远看不到]]。
- **页面**：发布前二次确认；单行输入框按回车不再触发发版；默认模型那一行改名或删除后留空让人重选，不再悄悄换成第一个；有未保存修改时切换角色、页签或点刷新先提醒；版本表的操作者显示姓名；加载失败的角色标出来并隐藏表单；去掉与容器页对不上的角色级哈希。
- **落盘**：半截的版本目录先挪为 `.incomplete-*` 再重建；`write_atomic` 在 Windows 上遇读占用时重试，见 [[PIT-049-Windows上有读线程时原子替换文件会报拒绝访问]]；回滚说明写进审计；去掉从未写入的 `rolled_back_from`。
- **口径更正**：第 12 层卡把「停机壳唤醒重建」写成 `[实测值]`，实际只是把构造的容器记录交给 `_is_stale`；已改为离线判定 `[实测值]`，真实容器唤醒重建仍 `[待实测]`。[[分层与解耦契约]] §5 基线重测：`58` 个模块、`11,113` 行、超 `100` 行函数 `11` 个。
- **核对** `[实测值]`：网关离线全量 `439` 通过、`26` 跳过（含 `test_layer12b_presets.py` 新增 `16` 个用例，结构测试与导入顺序测试全过）；假数据浏览器复验「预设」页签桌面深色交互全部通过；`kb.py lint` 0 错 0 警（冷启动三文件 `4080/5000` 字符）。真实容器上的发版、回滚与唤醒重建这一轮没有做。当前改动在 `gb/06` 工作区，未提交。


## 2026-12-14 — 12b 预设编辑器增强：上游与插件源可编辑、闪电测连通拉模型、Skill 纯 DOM 预览
- **上游与插件源放开编辑（保留控制面防呆护栏）**：`llm_base_url`、`llm_api_key_env` 与折叠区内的 `plugin_registry` / `plugin_index_url` 改为可编辑，仅 `image`、`llm.route`、`llm.api` 保持宿主机只读锁定。`llm_api_key_env` 下拉框由 `LlmProxyService.list_api_key_envs` 仅扫描 `OPENHARNESS_LLM_*` 与 `LLM_API_KEY*` 变量名并标出「已配置 / 未配置」（不传密钥值），`deploy/.env.dev.example` 同步补写说明注释；发版与回滚均立即清除 LLM 转发 5 秒上游缓存，回滚一并按快照还原上述四项。
- **顶部闪电测连通与模型勾选**（`POST /api/admin/presets/{role}/probe-models`、`#model-picker-dialog`）：直接用表单未保存的上游地址与密钥环境变量请求 `GET /models`，返回连通状态、耗时、错误原因与模型列表；在带搜索框的弹窗勾选后增量同步进模型列表（保留已有模型自定义参数与手动模型，新模型优先带入上游窗口/输出字段并默认 `65536 / 8192`）。
- **Skill 纯 DOM Markdown 预览**：新增零 `innerHTML` 的 `gateway/app/static/markdown.js`（`parseSkillFrontmatter` + `renderMarkdown`），支持「编辑 / 预览」切换，顶部展示 YAML 文件头卡片与 `PIT-036` 缺失预警，正文渲染常见 Markdown 块/行内语法。
- **核对** `[实测值]`：`kb.py lint` 0 错 0 警，网关离线全量 `pytest` `441` 通过、`26` 跳过（含 `test_layer12b_presets.py` 新增测试、`test_layer12_admin_ui.py`、`test_layer1_base.py`、`test_structure.py` 与 `test_import_order.py`）。真实浏览器界面交互与真实上游连通探针仍 `[待实测]`。当前改动在 `gb/06` 工作区，未提交。

## 2026-12-14 — 工作区复核与知识库整理
- 预设版本列表与回滚共用完整性检查，当前版本缺件时拒绝覆盖。发版或回滚期间已开始的读取不能再把旧配置写回缓存。路由共用代理取用函数，密钥环境变量只由代理枚举。
- 精简 [[12-门户焕新与统一管理后台层]]，统一插件源、后台刷新方式、13a 前置工作与 13b 推后口径，更新 [[分层与解耦契约]] 基线。保留历史记录和真机待验项。
- Windows 本地初检 Obsidian 无断链、无孤页、结构 0 错 0 警。伴侣离线测试 12 项通过，网关静态脚本语法检查通过 `[实测值]`。
- 复检 `[实测值]`（Windows，2026-12-14）通过。知识库同步无差异，70 篇笔记无断链、无孤页，结构 0 错 0 警，冷启动 3853/5000 字符。网关离线全量 445 通过、26 跳过，另有 2 条依赖弃用警告。


## 2026-12-14 — 完成第 13a 层：受控运维面板、卷空间巡检与三重闸门清卷
- **前置重构与底座**：`to_naive_utc` 统一回迁 `gateway/app/db/database.py`（从 `test_structure.py::_KNOWN_DUPLICATES` 消账）；`RunDurationStore` 改用 SQLite `julianday` 聚合并新增 `CONTAINER_RUNS_RETENTION_DAYS=90` 由 `Reaper` 每小时裁剪已闭合行；`AuditStore.prune()` 按精确名单 `HIGH_RISK_AUDIT_ACTIONS`（含 `volume.delete`）永久豁免高危审计；`redact_secrets` 下沉至 `gateway/app/redaction.py` 并提供 `RuntimeBackend.read_redacted_tail_logs()`；新增 `gateway/app/runtime/safe_sleep.py` 合并回收器、LRU 腾位、改角色与 13a 安全休眠判定；SQLite 迁移至 `v5`（`volume_usage_cache`）。
- **核心运维与界面整合**：`DockerBackend` 实现受管卷列表、只读辅助容器量卷（独立标签 `openharness.helper=volume-probe`、绝不带 `managed-by=openharness`、清理不用 `force=True`）与唯一受控删卷 `delete_volume`（无运行实例、无停止壳、无在途启动强校验）；`VolumeScanner` 启动缓存未过期时跳过首轮全量扫卷，宿主机高水位告警只盯 `DATA_DIR`；新增 `gateway/app/routes/admin_ops.py` 全部受控接口（强停与删壳显式清就绪与握手缓存）；升级 `admin.html` / `admin.js` / `admin_presets.js` / `shared.js` / `owh.css`（顶部告警横幅、「容器与运维」页签、脱敏日志与清卷弹窗、预设发版/回滚联动按角色休眠），保持零 `innerHTML`、零 `setInterval`。
- **实测与体检** `[实测值]`（2026-12-14，Windows / Docker Desktop）：`kb.py sync` 与 `kb.py lint` 0 错 0 警；`code_xray.py` 报 `62` 模块、`12,949` 行、引用环 `0`；`OPENHARNESS_LIVE_DOCKER=1` 运行 `test_layer13_live.py` `3` 例全过（`35.28s`，含脱敏日志、辅助容器量卷、忙对话跳过休眠与 FastAPI `/api/admin/*` 端到端全链路）；改动于 `gb/06` 分支分三次提交。

## 2026-12-14 — 13a 运维复审
- 清卷先写请求审计，再按操作编号追加结果，缓存失败不影响审计。重启按 ID 查身份并在停机前渲染预设。卷扫描由锁反映忙闲，累计时长按保留窗口截取。共用批量休眠操作，拆分存储和清卷用例。见 [[13-受控运维面板与模板工作台层]]。
- Windows 本地第 13 层离线及结构测试 28 项通过，Node 模拟请求验证批量休眠与清卷异常响应。Docker 隔离测试采用随机前缀，3 项通过，耗时 38.21 秒，覆盖忙任务保护、日志脱敏、只读量卷、重启、删壳保卷、清卷与审计留存 `[实测值]`。审计故障注入仅在离线后端验证，生产浏览器及 Ubuntu 环境仍 `[待实测]`。
- Windows 全量复检 `[实测值]`。网关离线 469 通过、29 跳过、2 条依赖弃用警告，伴侣 12 通过。Obsidian 同步无差异，70 篇笔记无断链、无孤页，结构 0 错 0 警，冷启动 3776/5000 字符。

## 2026-12-14 — 管理员退出与容器操作菜单
- [[12-门户焕新与统一管理后台层]] 退出表单改为注销后跳回登录页，容器操作合并为单行菜单。Windows 后端回归验证跳转、清 Cookie 和旧会话失效。无头 Chrome 使用模拟接口和 24 行数据，在 1366、390 像素宽度验证首尾行、可点击区域、日志、休眠、危险操作取消及退出表单提交 `[实测值]`。
- Windows 网关全量离线 470 通过、29 跳过、2 条依赖弃用警告，知识库同步无差异、0 错 0 警 `[实测值]`。
- 2026-12-14 补充容器表角色筛选。Windows 无头 Chrome 在 1366 和 390 像素宽度用 24 行模拟数据验证切换、空结果、刷新保留、批量休眠取消与请求目标，全部通过 `[实测值]`。

## 2026-12-14 — 12c 网页启动本地伴侣
- [[12-门户焕新与统一管理后台层]] §4 和 [[10-本地伴侣反向WSS与标准MCP层]] §4 增加协议启动、首次输码、凭据复用和单实例退出，保留手动配置。
- Windows 网关全量离线 472 通过、29 跳过、2 条依赖弃用警告，伴侣 13 通过。临时注册表键、临时快捷方式目录验证安装、重装与卸载。无头 Chrome、临时 HTTPS 网关、测试账号和文件 MCP 验证配对、重复启动、包内 Node 独立进程再次上线与撤销退出 `[实测值]`。
- 测试拦截协议跳转并自动传入验证码。真实浏览器确认框、Windows 配对输入框与 Linux 桌面安装启动 `[待实测]`。
- Windows 真机补验 `[实测值]`。重启源码挂载的网关，安装当前用户协议处理程序，核对账号后将已有配置迁移到 DPAPI，保留原配对。通过 Windows 系统协议连续唤起两次，只有一个伴侣实例。工作空间休眠后伴侣仍在线，经门户唤醒原容器后，容器分别列出 16 个文件工具和 38 个浏览器工具，调用 `read_text_file` 读取公开部署文件、`browser_tabs` 查询标签页均成功。此次直接调用系统协议，未经过浏览器确认框。
- 门户下载与员工流程补验 `[实测值]`。本机 HTTPS 网关匿名下载返回 401，登录后 Windows 包 44,361,737 字节，与发布包一致。网关重启后原伴侣自动重连。无头 Chrome 在临时账号库跑通注册、审批、登录、下载、配对、上线、进入工作空间和撤销。系统跳转与输码由测试接管，工作空间用模拟后端。Windows 网关全量离线 474 通过、29 跳过、2 条依赖弃用警告，伴侣 13 通过。

## 2026-12-15 — Windows 配对窗口与双平台离线包
- Windows 对照测试复现 `windowsHide: true` 隐藏首个输入框。仅交互配对改用可见窗口，已安装的程序能显示输入框。临时账号用无头 Chrome 验证平台切换、重试、重新配对、令牌轮换与上线，测试接管系统跳转和输码。网关 474 通过、29 跳过、2 条依赖警告，伴侣 14 通过 `[实测值]`。
- [[12-门户焕新与统一管理后台层]] §4 的两个本机 ZIP 经 HTTPS 下载与原包一致。Linux x86_64 容器从 PATH 排除 Node，模拟 xdg-mime，验证安装、包内 Node、MCP 入口、单实例和卸载 `[实测值]`。浏览器授权后人工输码及 Linux 真实桌面关联 `[待实测]`。

## 2026-12-15 — 伴侣菜单、模型思考档位和文件槽扩展
- [[12-门户焕新与统一管理后台层]] 无头 Chrome 用模拟接口验证 1366 和 390 像素宽度下的三种卡片状态、菜单、平台保留和思考配置回显。临时角色验证发版与回滚，离线 DSH 适配器解析四档 `[实测值]`。
- [[10-本地伴侣反向WSS与标准MCP层]] 在内置 fs 增加打开文档、打开文件夹、定位文件和查询特殊目录。Windows 伴侣 16 项及 Linux 容器两项文件槽测试通过，使用真实官方文件服务并模拟用户确认，不打开个人文件 `[实测值]`。测试包与运行目录分开。


## 2026-12-15 — 复审 ad498ed：伴侣工具策略、确认框与门户模板
- **问题**（复审结论）：伴侣共向模型列出 `58` 个工具（文件 `16+4`、浏览器 `38`）。浏览器槽的 `browser_run_code_unsafe` 原样保留，文件工具的本机确认可以被它绕过，技能说明里的“不要用脚本绕过”只是口头约束；`11` 个随动作录制捆绑的调试工具占用模型注意力。确认框用 `DefaultDesktopOnly` 弹出，进程结束后残留并排队（[[PIT-050-系统代显示的确认框在进程结束后残留并排队]]）。门户的“⋯”菜单由脚本现搭，再拆掉模板里的原结构。
- **改动**：新增 `companion/src/tool_policy.mjs`，`McpChild` 持有每个内置槽位的工具策略（改写 `tools/list`、拒答已停用工具、进程内应答新增工具），`client.mjs` 不再知情。停用 `browser_run_code_unsafe` 与 `11` 个调试工具，动作录制保留；`fs` 停用已弃用的 `read_file`，`reveal_file` 并入 `open_folder`，`open_file` 白名单补 `.doc`、`.xls`、`.ppt`、`.ppsx`。Windows 确认框改成本进程的置顶 `MessageBox`。门户菜单结构写进 `launching.html`，`portal.js` 只在配对状态切换时搬两个节点。[[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3 记下这次修订，[[10-本地伴侣反向WSS与标准MCP层]] §5、`companion/README.md` 和角色技能同步。
- **验证**（Windows `[实测值]`）：`node --test companion/tests/companion.test.mjs` `17` 通过，其中两项对着真实官方服务核对清单：`fs` `18` 个、`browser` `26` 个。真实桌面：确认框可见且置顶，点「是」后动作执行一次，停止后框消失。门户用假数据预览在 `1100` 和 `390` 像素宽度核对三种卡片状态、菜单展开和平台选择保留。真机 `test_layer10_live.py` `6` 通过、`1` 预期失败（`83.20s`）。网关离线全量 `475` 通过、`29` 跳过（`82.36s`），`kb.py lint` 0 错 0 警。


## 2026-12-15 — 伴侣增加删除（移入回收站）
- **需求**：用户要求文件工具能删除（复审时指出 `fs` 不能删）。技能说明里原先那句“不支持删除”是用户 2026-12-08 写的，按新要求改掉。
- **改动**：`fs` 槽新增 `delete_path`：把文件或文件夹移入回收站，须本机确认，不删磁盘根目录，链接按链接本身删而不是删它指向的对象。Windows 走 `Microsoft.VisualBasic.FileIO.FileSystem`（`AllDialogs` 加 `SendToRecycleBin`，上限 `30` 秒），Linux 走 `gio trash`。模型看到的文件工具由 `18` 个变为 `19` 个。
- **取舍**：`OnlyErrorDialogs` 在文件被占用时立刻报错，但按接口标志的含义，回收站放不下（没有回收站的盘、超过容量）时它会不经询问直接删除，与确认框上的“移入回收站”不符；直接调 `SHFileOperation` 可以两者兼顾，这次写的声明返回 `87`，没有继续调。`AllDialogs` 把两种情况都交给 Windows 询问，用 `30` 秒上限防止无人回答时一直等。
- **验证**（Windows 真实桌面 `[实测值]`）：文件和带内容的文件夹约 `1` 秒进回收站，没有多余的框；点「否」不删；确认框 `40` 秒不回答不删；文件被占用并点「是」后出现 Windows 的「文件正在使用」，`30` 秒无人回答即取消，文件还在，窗口消失。在 Windows 提示里点「取消」、回收站放不下时 Windows 的询问 `[待实测]`，Linux `[待实测]`。伴侣测试 `17` 通过（删除用例里的执行是模拟的），网关离线全量 `475` 通过、`29` 跳过，`kb.py lint` 0 错 0 警。

## 2026-12-15 — 文件工具复审与管理员技能同步
- [[10-本地伴侣反向WSS与标准MCP层]] §5 取代上一条的 Windows 回收方案。改用 Shell 回收和执行前否决，拒绝普通删除，保护授权根与特殊目录，断线撤销等待中的确认。原有读写、复制、移动仍沿用官方服务权限。
- Windows 临时文件及含内容目录实测进回收站，使用仅认可测试路径的模拟确认。无回收标志时回调拒绝执行。Windows 伴侣 19 项、断网 Linux 容器 5 项针对性测试通过。网关全量离线 475 通过、29 跳过、2 条依赖弃用警告。无头 Chrome 在 390、1366 像素下验证未配对、离线、在线与菜单交互 `[实测值]`。
- 管理员预设从 v3 发布为 v4，仅更新伴侣技能。唤醒后核对容器与默认技能哈希一致。Windows 和 Linux 下载包逐字节校验通过。容器内两组 `tools/list` 仍为 19 和 26 项，工具数组 JSON 合计由 40,641 降至 35,275 个字符 `[实测值]`。真实模型选错率、默认应用实际打开、回收站已满和 Linux 桌面 `[待实测]`。

## 2026-12-15 — 角色思考默认值与历史快照删除
- [[12-门户焕新与统一管理后台层]] §3、§5 记录历史删除保护和分协议默认值。Windows 深路径复测后，移走残缺目录与删除快照共用短随机后缀。
- 网关 476 通过、29 跳过、2 条依赖弃用警告。无头 Chrome 使用模拟接口核对档位切换、取消与确认删除、保留草稿。重启本机网关后健康检查正常，未登录请求返回 401，管理员 v1 至 v5 均保留，容器仍挂载 v5 `[实测值]`。


## 2026-12-15 — 伴侣卡片与预设编辑器界面焕新及去重收口
- **改动**（拆为两笔提交留在 `gb/06`）：
  1. `62e9deb`：补全 `presets/store.py` 的 `_read_release_floor` 对空文件/损坏 `.last-deleted` 的容错（`publish` 与 `delete_release` 共用），并补充 `test_corrupted_release_floor_does_not_block_publish_or_delete`。
  2. 消除最后处同名函数重复：抽取 `extract_bearer` 至 `gateway/app/auth/tokens.py`，`llm_proxy/service.py` 与 `routes/companion.py` 共用，清空 `test_structure.py` 的 `_KNOWN_DUPLICATES`（同步刷新 [[分层与解耦契约]] §3–§5）。
  3. 界面焕新与精简（同步刷新 [[12-门户焕新与统一管理后台层]] §3–§4）：`/companion` 卡片按浏览器平台自动给主下载按钮并附内联切换、未配对隐藏 `⋯`、已配对 `⋯` 展开平铺三项菜单、手动配置降为唤起区兜底链接；管理后台预设页将顶部锁定字段收为单行 `.readonly-bar`、思考档位改为 `.effort-chip` 胶囊多选、模型探测弹窗改为 `.model-picker-item` 卡片并带全选/清空/仅看已选，历史快照 7 列表格改为 `.release-card` 时间线卡片。
- **验证**（`[实测值]`）：`node --check`（`portal.js`、`admin_presets.js`）通过；针对性测试（`test_layer10_companion.py`、`test_layer12_admin_ui.py`、`test_layer12b_presets.py`、`test_layer13_ops.py`、`test_structure.py`、`test_import_order.py`）`105` 通过。


## 2026-12-15 — 伴侣删除本机确认，清走无人引用的代码和旧构建目录
- **决定**：用户要求伴侣不再弹任何确认，权限由员工自己负责。[[10-本地伴侣反向WSS与标准MCP层]] §5 与 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3 已改写；[[PIT-050-系统代显示的确认框在进程结束后残留并排队]] 标为不再适用，留给以后想加弹框的人。
- **改动**：`companion/src/fs_tools.mjs` 删除 `confirmAction`（Windows `user32!MessageBox` 与 Linux zenity）、`approve` 注入点、同一时刻只许一项的占用锁、确认后的目标复核和 `50` 秒总预算；`client.mjs` 去掉断线时取消待确认请求的钩子；`mcp_child.mjs` 的 `stop` 保留，网页「停止」仍能中断进行中的操作。工具说明、角色技能 `SKILL.md`、`companion/README.md` 同步。保留的两样不是确认：`open_file` 只开受支持的文档和媒体；删除只进回收站，并拒绝系统、伴侣、用户主目录、桌面、文档、下载目录及其上级目录。
- **清理**（行为不变，全量测试兜底）：删掉全仓库没有调用方的 `8` 个 Python 函数（应用内 `SessionStore.from_settings`、`CompanionBridge.get_session`、`get_database`、`is_dsh_auth_set_cookie`、`is_dns1123_label` 连同它的正则，最后一个调用方在 `ff5cdf8` 消失；脚本与真机脚手架里的 `get_container_ip`、`now_ms`、`env_of`）、`19` 个无用 import、前端 `shared.js` 里无人引用的 `isoToLocal` 和 `admin_presets.js` 的无用 import。[[分层与解耦契约]] §4 的 `app.state` 处数按 `code_xray.py` 更正为 `152`，§5 基线刷新为 `13,195` 行、`684` 个函数。`companion/dist/` 里五个旧构建目录（合计 `1.8` GB）删除，只留与已发布包对应的 `no-confirm-1215`。
- **验证**（`[实测值]`）：`node --test companion/tests/companion.test.mjs` `19` 通过；经 `McpChild` 复测工具清单仍为文件 `19` 项、浏览器 `26` 项，工具数组 JSON 合计 `35,252` 个字符；网关离线 `477` 通过、`29` 跳过；`kb.py lint` `0` 错 `0` 警。Windows 与 Linux 下载包 `16:59` 从 `a559826` 加本次改动重新打包并发布到 `data/downloads/`，包内清单 `17` 项校验和逐项一致，与上一版相比只换了 `README.md`、`manifest.json` 和 `5` 个源码文件。
- **还没做**：真实模型在无确认下的表现未测（[[10-本地伴侣反向WSS与标准MCP层]] §3 的 `[待实测]` 项）。仓库默认角色的技能改在手改目录里，下次启动工作空间即生效；管理员角色已发布的快照 `v5` 仍带旧句子「需要本机确认」，要本人在管理后台把那一句改掉并「保存并发布新版本」。


## 2026-12-15 — 文件槽去掉最后两道保护：删除不拒绝任何位置，打开不限类型
- **决定**：用户在上一条汇报后要求把保留的两道也去掉，即删除上的“只进回收站、受保护目录”和打开上的“只开文档类文件”。已写进 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3 与 [[10-本地伴侣反向WSS与标准MCP层]] §5。
- **改动**：`companion/src/fs_tools.mjs` 删除 `checkDeletion`、`protectedTrees`、文档类型白名单和 Linux 上的可执行检查。`delete_path` 在授权范围内不拒绝任何位置，包括盘根和系统目录。删除交给系统：Windows 改调 `Microsoft.VisualBasic.FileIO.FileSystem`（`OnlyErrorDialogs` 加 `SendToRecycleBin`），能进回收站的进回收站，没有回收站的盘上直接删除且不询问；Linux 先 `gio trash`，用不了就 `fs.rm`。为此写的 `Recycle.cs` 连同 `package.mjs` 里为它加的 `.cs` 过滤一并删除。删除上限由 `15` 秒放到 `45` 秒，原来的 `15` 秒是给确认框留的预算。`open_file` 对任何类型都用默认程序打开，打不开时给一句可读的错误。链接与目录联接仍只删链接本身。角色技能、`companion/README.md`、`status.md` 同步。
- **验证**（`[实测值]`）：伴侣测试 `20` 通过，新增一项在真磁盘上删目录联接（链接消失，指向的文件还在）。Windows 真实桌面：文件和含内容的文件夹约 `0.4` 秒进回收站；被别的进程占用的文件 `1.4` 秒内报“未能完整删除”，文件还在；临时映射的无回收站盘上，文件被直接删除；每一步前后用 `EnumWindows` 清点对话框，都是零。WSL2 Ubuntu（无桌面会话，`gio 2.88.0`）：`gio trash` 用不了时回退为直接删除；整套伴侣测试在 Linux 下 `18` 通过、`1` 项失败，那一项把 `C:\` 交给 POSIX 的 `path` 解析，是测试自身的平台假设，与本次改动无关。模型看到的仍是文件 `19` 项、浏览器 `26` 项，工具数组 JSON 合计 `35,267` 个字符。网关离线 `477` 通过、`29` 跳过。Windows 与 Linux 下载包 `18:42` 重新打包发布，包内清单 `16` 项校验和逐项一致，与上一版相比只换了 `README.md`、`manifest.json`、`src/fs_tools.mjs` 并去掉了 `Recycle.cs`。
- **还没做**：回收站已满或文件超出回收站容量时的行为，按系统标志的语义是直接删除 `[待实测]`；真实 Linux 桌面上 `gio trash` 进桌面回收站 `[待实测]`；真实模型表现未测。探针在本人回收站里留下 `4` 个名为 `owh-probe-*` 的小测试项，清空回收站即可。

## 2026-12-19 — 伴侣保留无弹框交互，恢复回收和打开限制
- 当前实现取代 12 月 15 日放开所有限制的试验。员工自行负责，伴侣不弹本机确认框。恢复受保护目录、执行前目标复核、文档和媒体类型限制，禁止回收失败后永久删除。见 [[10-本地伴侣反向WSS与标准MCP层]] §5。
- Windows 伴侣 20 项通过，网关 477 项通过、29 项跳过、2 条依赖弃用警告 `[实测值]`。多根目录测试按平台选取路径，Linux 复测 `[待实测]`。本次未发布下载包或改动管理员快照。
