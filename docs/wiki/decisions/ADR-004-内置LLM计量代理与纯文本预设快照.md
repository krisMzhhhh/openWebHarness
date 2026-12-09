---
type: decision
layer: 11-metering
status: active
sources:
  - docs/raw/openWebHarness-v2.md#2.3
  - docs/raw/openWebHarness-v2.md#2.4
  - docs/raw/openWebHarness-v3-roadmap.md#一
  - docs/reports/phase2_precheck_contracts.md
tags: [adr, phase2, llm-metering, quota, preset-snapshot, cordis-patch]
code_paths:
  - gateway/app/presets/injector.py
  - gateway/app/presets/schemas.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/llm_proxy/service.py
  - docker/dsh/entrypoint.sh
  - docker/gateway/Dockerfile
  - scripts/verify_v2_contracts.py
updated: 2026-12-09
---

# ADR-004：网关内置 LLM 流式计量代理与纯文本预设快照

## 决策 1：在网关内置轻量 LLM 计量转发（密钥派生的虚拟子 Token + 旁路只读记账）
- **背景痛点**：一期员工容器直连局域网模型服务，控制面无法采集每轮对话的输入/输出 Token 明细，无法按角色或个人实施日/月配额封顶，且真实模型子 Key 注入容器环境变量后对容器内代码客观可见。
- **决策**：规划在网关新增 `gateway/app/llm_proxy/`（路由 `/internal/llm/v1/...`），统一承接所有员工容器与 `/t/<role>/` 模板容器的 `openai-completions` 流量：
  1. **每容器虚拟子 Token，网关重启后仍可校验**：令牌经环境变量进容器，而环境变量在建壳时就固定了——同一个壳休眠再唤醒、网关重启之后，容器里仍是建壳时那一个值 `[实测值]`（`gateway/app/runtime/docker_backend.py` 的 `_container_env` 只在 `containers.create` 之前调用）。所以令牌不能是只存在于网关内存的随机数：规划由网关密钥对 `(user_id, role, source_type, 建壳标识)` 做 HMAC 派生，热路径鉴权零 SQLite 查询，网关重启、容器休眠唤醒都不用换壳，删壳或轮换密钥后旧值自然失效；真实上游模型 Key 仅驻留网关进程内存，永不写入容器环境；
  2. **切换时强制轮换一期旧子 Key**：一期曾将真实受限子 Key 注入容器环境，老用户个人卷可能留存记录；上线二期计量前必须在模型网关侧吊销轮换旧 Key，防止直连绕过配额；
  3. **字节级原样透传、只读不改流**：2026-12-06 实测（[[phase2_precheck_contracts]] P2-5）`[实测值]`：DSH 每次请求都自带 `stream: true` 与 `stream_options.include_usage: true`，从不发非流式请求，网关不需要补这个字段；旁路代理逐字转发、只在流尾读 `usage`，DSH 自己记下的用量与直连时逐字相同。两边的数要对齐着看：上游给 `prompt_tokens: 1234`（其中 `cached_tokens: 100`），DSH 记成 `inputTokens: 1134` 加 `cacheReadTokens: 100`，总数都是 `1290`——网关账本存上游原始值，缓存命中单列。每一轮对话另有一次不带工具的辅助请求（生成会话标题），同样经过网关，同样要入账。对 DSH 之外的客户端，`include_usage` 缺失或被显式写成 `false` 时由网关补成 `true`（2026-12-09 复审补：否则流读完了也不带用量，账本毫无痕迹）；拿不到用量的请求怎么记账，见 [[11-内置LLM计量与配额治理层]] §2 第 2 条。
  4. **性能与重启优雅排水**：单 Worker Python 3.12 + `uvloop` 实测转发吞吐达 `11,900~13,400` 帧/秒 `[实测值]`（见 [[ADR-001-技术栈选Python与Nginx必选]]），数十人并发流式生成余量充裕。排水发生在 lifespan 之前：uvicorn 收到 `SIGTERM` 后先等在途连接自然结束，上限是 `--timeout-graceful-shutdown`，到点就把未完成的请求任务全部取消，然后才进入应用的 lifespan 停机 `[实测值]`（uvicorn `0.55.0` 的 `Server.shutdown`）。所以排水窗口就是这一个参数：规划从镜像里的 `10` 秒 `[实测值]` 调到 `15` 秒 `[规划配置值]`；lifespan 里只落完已结束轮次的用量、停回收器、关运行时，自限 `3` 秒 `[规划配置值]`；两者加余量须小于 `stop_grace_period: 20s` `[规划配置值]`。到点被取消的流拿不到流尾 `usage`，这部分消耗不占额度，但记一行 0 token 的「未计量」行（2026-12-09 复审补）；uvicorn 取消任务后并不等它们结束就进入 lifespan，所以网关落账前先等这些流记完账，仍在同一份 `3` 秒预算内 `[实测值]`（真机排水用例：`SIGTERM` 后 `15.97s` 退出，已完成的 `2` 行照常入账，被取消的慢流留下 `1` 行未计量记录，2026-12-09，Windows / Docker Desktop）。
  5. **配额超限的响应形状**：网关返回 `429` JSON，`type` 与 `code` 都写 `insufficient_quota`。DSH 只认英文 quota 措辞：纯中文的 `429` 会被当成限流自动重试 `5` 次、约 `16` 秒后才以 `RATE_LIMIT` 失败，并把上游原文显示给用户；归为 `QUOTA` 时前端显示固定文案「当前请求的额度已用尽」`[实测值]`（见 [[PIT-021-普通429被当限流重试五次]]）。

## 决策 2：剥离在线插件装包，采用几十 KB 纯文本角色快照 + 网关侧按用户合成 MCP 条目
- **背景痛点**：DSH 插件安装在个人卷 `/home/node/.dsh/profiles/web/`（独立 pnpm 工程，首包即膨胀至 `67 MiB` `[实测值]`），启动期同步 `pnpm` 装包耗时长且回滚需双向对账卸载。
- **决策**：
  1. **Verdaccio 与内网在线装插件后移至三期**（见 [[99-三期选装模块路由]]）；二期角色预设仅托管**模型列表、局域网 `streamable-http` MCP 与只读 `skills/`**；
  2. **纯文本快照秒级发版/回滚**：每次发版在 `data/presets/<role>/releases/v<N>/` 仅保存 `preset.yaml`、`cordis.patch.yml` 与 `skills/`（单版约 `10~200 KB` `[预估区间]`），严禁 `docker commit` 脏容器；容器打上 `openharness.preset_hash` 标签，唤醒旧壳时自动删壳重建保个人卷；
  3. **平台与员工自建配置共存（2026-12-06 按 P2-1 / P2-6 实测定案，数据见 [[phase2_precheck_contracts]]）**：个人 Skills 与只读 `/etc/openharness/skills` 天然目录隔离 `[实测值]`。MCP 条目分三层落位 `[实测值]`：
     - **员工自建的个人 MCP** 留在个人卷的 `profiles/web/cordis.patch.yml`（`mcp-manager` 条目），由 DSH 的 `settings/update` 写入，即时生效、重启保留；
     - **平台公共 MCP 与每用户的伴侣 MCP** 由网关用现成渲染器（`gateway/app/presets/injector.py` 的 `_Dumper`）按用户各渲染一份只读补丁，写成 `insert` 静态 `dsh-mcp-client` 行（`serverName` / `transport: streamable-http` / `url` / `headers`），每行带 `startupTimeoutMs`（规划 `4000` `[规划配置值]`）；令牌不落字面量，写成 `Authorization: !!js "'Bearer ' + process.env.OPENHARNESS_COMPANION_TOKEN"` 从容器环境变量取；
     - **`mcp-manager` 不写进平台补丁**：补丁一独占它的 `config`，个人条目就全部失效、写入被拒，与补丁等值的写入还会把个人行覆盖掉（[[PIT-028-补丁独占条目时设置写入覆盖个人行]]）；静态行与个人层互不干扰，工具照样到达模型。
     
     所以不在 `entrypoint.sh` 里合并 YAML：平台补丁的 `plugin-market` 段带 `!!js` 标签（`disabled: !!js "!ctx.get('profileContext')"`），网关渲染已验证它原样保留 `[实测值]`，而容器内的两个 YAML 库一个静默丢标签、一个直接报错（[[PIT-027-容器内YAML往返丢js标签]]）。三条约束：静态行必须写 `startupTimeoutMs`，否则启动被慢端点拖住（[[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]）；`serverName` 全局唯一，平台条目与员工个人条目重名时平台胜出；这个版本的原生界面没有添加 MCP 的入口（[[PIT-029-原生界面没有MCP配置入口]]）。
     - **已拍板（2026-12-06，用户确认）**：① 上述落位定案；② 平台静态行的 `serverName` 与行 `id` 统一加前缀——平台公共 MCP 用 `platform-`、伴侣用 `companion-`（如 `serverName: platform-corp-kb`、`id: mcp-platform-corp-kb`），与员工个人条目天然不重名；③ 每条静态行强制写 `startupTimeoutMs`，由渲染器保证而不是靠人工记得；④ 二期不做员工自建个人 MCP 的门户页面，只保留底层能力（`mcp-manager` 留在个人层，随时可接）；开放自助 URL 还要额外审 SSRF 与凭据边界，等有明确刚需再评估。
  4. **预设里的插件源字段改为可选**：现行 `RolePreset` 强制要求 `plugin_registry` 与 `plugin_index_url` `[实测值]`（`gateway/app/presets/schemas.py`），每份补丁都会写入 `plugin-manager` 并插入 `plugin-market`。Verdaccio 已后移，二期角色只能带模型、HTTP MCP 与 Skills，继续强制等于让每个角色指向一个不存在的源。规划在第 12 层把这两项改为可选，不配时不生成这两段——上游默认的 `web` 配置档本来就不加载插件市场（见 [[PIT-010-插件市场未挂载]]）。

## 关联笔记
- [[ADR-001-技术栈选Python与Nginx必选]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[PIT-008-补丁整段替换config]]
- [[PIT-010-插件市场未挂载]]
- [[PIT-021-普通429被当限流重试五次]]
- [[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]
- [[PIT-027-容器内YAML往返丢js标签]]
- [[PIT-028-补丁独占条目时设置写入覆盖个人行]]
- [[phase2_precheck_contracts]]
- [[09-二期前置实测与数据弹性底座层]]
- [[11-内置LLM计量与配额治理层]]
- [[12-门户焕新与统一管理后台层]]
- [[99-三期选装模块路由]]
