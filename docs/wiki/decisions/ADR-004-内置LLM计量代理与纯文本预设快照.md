---
type: decision
layer: 11-metering
status: pending-verification
sources:
  - docs/raw/openWebHarness-v2.md#2.3
  - docs/raw/openWebHarness-v2.md#2.4
  - docs/raw/openWebHarness-v3-roadmap.md#一
tags: [adr, phase2, llm-metering, quota, preset-snapshot, cordis-patch]
code_paths:
  - gateway/app/presets/injector.py
  - gateway/app/presets/schemas.py
  - gateway/app/runtime/docker_backend.py
  - docker/dsh/entrypoint.sh
  - docker/gateway/Dockerfile
updated: 2026-12-06
---

# ADR-004：网关内置 LLM 流式计量代理与纯文本预设快照

## 决策 1：在网关内置轻量 LLM 计量转发（密钥派生的虚拟子 Token + 旁路只读记账）
- **背景痛点**：一期员工容器直连局域网模型服务，控制面无法采集每轮对话的输入/输出 Token 明细，无法按角色或个人实施日/月配额封顶，且真实模型子 Key 注入容器环境变量后对容器内代码客观可见。
- **决策**：规划在网关新增 `gateway/app/llm_proxy/`（路由 `/internal/llm/v1/...`），统一承接所有员工容器与 `/t/<role>/` 模板容器的 `openai-completions` 流量：
  1. **每容器虚拟子 Token，网关重启后仍可校验**：令牌经环境变量进容器，而环境变量在建壳时就固定了——同一个壳休眠再唤醒、网关重启之后，容器里仍是建壳时那一个值 `[实测值]`（`gateway/app/runtime/docker_backend.py` 的 `_container_env` 只在 `containers.create` 之前调用）。所以令牌不能是只存在于网关内存的随机数：规划由网关密钥对 `(user_id, role, source_type, 建壳标识)` 做 HMAC 派生，热路径鉴权零 SQLite 查询，网关重启、容器休眠唤醒都不用换壳，删壳或轮换密钥后旧值自然失效；真实上游模型 Key 仅驻留网关进程内存，永不写入容器环境；
  2. **切换时强制轮换一期旧子 Key**：一期曾将真实受限子 Key 注入容器环境，老用户个人卷可能留存记录；上线二期计量前必须在模型网关侧吊销轮换旧 Key，防止直连绕过配额；
  3. **字节级原样透传、只读不改流**：2026-12-06 镜像盘点确认 `dsh-llm-pi-ai` 已内置 `stream_options.include_usage` 与流尾 `usage` 解析逻辑 `[实测值]`。网关仅在 `stream: true` 且缺省时按需补充 `include_usage`，转发全程不改写响应 JSON，仅旁路读取流尾 `usage` 落盘 SQLite `llm_usage_events` `[待实测]`；
  4. **性能与重启优雅排水**：单 Worker Python 3.12 + `uvloop` 实测转发吞吐达 `11,900~13,400` 帧/秒 `[实测值]`（见 [[ADR-001-技术栈选Python与Nginx必选]]），数十人并发流式生成余量充裕。排水发生在 lifespan 之前：uvicorn 收到 `SIGTERM` 后先等在途连接自然结束，上限是 `--timeout-graceful-shutdown`，到点就把未完成的请求任务全部取消，然后才进入应用的 lifespan 停机 `[实测值]`（uvicorn `0.55.0` 的 `Server.shutdown`）。所以排水窗口就是这一个参数：规划从镜像里的 `10` 秒 `[实测值]` 调到 `15` 秒 `[规划配置值]`；lifespan 里只落完已结束轮次的用量、停回收器、关运行时，自限 `3` 秒 `[规划配置值]`；两者加余量须小于 `stop_grace_period: 20s` `[规划配置值]`。到点被取消的流拿不到流尾 `usage`，这部分消耗不入账。

## 决策 2：剥离在线插件装包，采用几十 KB 纯文本角色快照 + 启动期 MCP 合并
- **背景痛点**：DSH 插件安装在个人卷 `/home/node/.dsh/profiles/web/`（独立 pnpm 工程，首包即膨胀至 `67 MiB` `[实测值]`），启动期同步 `pnpm` 装包耗时长且回滚需双向对账卸载。
- **决策**：
  1. **Verdaccio 与内网在线装插件后移至三期**（见 [[99-三期选装模块路由]]）；二期角色预设仅托管**模型列表、局域网 `streamable-http` MCP 与只读 `skills/`**；
  2. **纯文本快照秒级发版/回滚**：每次发版在 `data/presets/<role>/releases/v<N>/` 仅保存 `preset.yaml`、`cordis.patch.yml` 与 `skills/`（单版约 `10~200 KB` `[预估区间]`），严禁 `docker commit` 脏容器；容器打上 `openharness.preset_hash` 标签，唤醒旧壳时自动删壳重建保个人卷；
  3. **平台与员工自建配置共存**：个人 Skills 与只读 `/etc/openharness/skills` 天然目录隔离 `[实测值]`；`id: mcp-manager` 的 `config` 是整段替换 `servers` 映射 `[实测值]`（见 [[PIT-008-补丁整段替换config]]），所以每用户不同的伴侣 MCP 必须合成进同一份补丁 `[待实测]`。合成有一条硬约束：平台补丁的 `plugin-market` 段带 `!!js` 标签（`disabled: !ctx.get('profileContext')`）`[实测值]`，不认识这个标签的解析器读一遍再写出来就会把它弄坏。因此优先在网关侧用现成的渲染器（`gateway/app/presets/injector.py` 的 `_Dumper`）按用户各出一份只读补丁，不在容器里解析 YAML；员工自建 MCP 的叠加方式（落在补丁里还是个人卷配置里）等二期第 0 步 P2-1 定案，确需 `entrypoint.sh` 合并时，P2-6 必须验证合并后的 `!!js` 原样保留 `[待实测]`。
  4. **预设里的插件源字段改为可选**：现行 `RolePreset` 强制要求 `plugin_registry` 与 `plugin_index_url` `[实测值]`（`gateway/app/presets/schemas.py`），每份补丁都会写入 `plugin-manager` 并插入 `plugin-market`。Verdaccio 已后移，二期角色只能带模型、HTTP MCP 与 Skills，继续强制等于让每个角色指向一个不存在的源。规划在第 12 层把这两项改为可选，不配时不生成这两段——上游默认的 `web` 配置档本来就不加载插件市场（见 [[PIT-010-插件市场未挂载]]）。

## 关联笔记
- [[ADR-001-技术栈选Python与Nginx必选]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[PIT-008-补丁整段替换config]]
- [[PIT-010-插件市场未挂载]]
- [[09-二期前置实测与数据弹性底座层]]
- [[11-内置LLM计量与配额治理层]]
- [[12-门户焕新与统一管理后台层]]
- [[99-三期选装模块路由]]
