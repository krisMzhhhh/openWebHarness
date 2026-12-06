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
updated: 2026-12-06
---

# ADR-004：网关内置 LLM 流式计量代理与纯文本预设快照

## 决策 1：在网关内置轻量 LLM 计量转发（内存虚拟子 Token + 旁路只读记账）
- **背景痛点**：一期员工容器直连局域网模型服务，控制面无法采集每轮对话的输入/输出 Token 明细，无法按角色或个人实施日/月配额封顶，且真实模型子 Key 注入容器环境变量后对容器内代码客观可见。
- **决策**：规划在网关新增 `gateway/app/llm_proxy/`（路由 `/internal/llm/v1/...`），统一承接所有员工容器与 `/t/<role>/` 模板容器的 `openai-completions` 流量：
  1. **每容器动态内存虚拟子 Token**：启动容器时网关在内存生成 `oh-vtok-<random>` 映射 `(user_id, role, source_type)`，容器休眠或删壳即失效；真实上游模型 Key 仅驻留网关进程内存，永不写入容器环境；
  2. **切换时强制轮换一期旧子 Key**：一期曾将真实受限子 Key 注入容器环境，老用户个人卷可能留存记录；上线二期计量前必须在模型网关侧吊销轮换旧 Key，防止直连绕过配额；
  3. **字节级原样透传、只读不改流**：2026-12-06 镜像盘点确认 `dsh-llm-pi-ai` 已内置 `stream_options.include_usage` 与流尾 `usage` 解析逻辑 `[实测值]`。网关仅在 `stream: true` 且缺省时按需补充 `include_usage`，转发全程不改写响应 JSON，仅旁路读取流尾 `usage` 落盘 SQLite `llm_usage_events` `[待实测]`；
  4. **性能与重启优雅排水**：单 Worker Python 3.12 + `uvloop` 实测转发吞吐达 `11,900~13,400` 帧/秒 `[实测值]`（见 [[ADR-001-技术栈选Python与Nginx必选]]），数十人并发流式生成余量充裕；网关关闭 lifespan 时须对在途模型流做有界优雅排水。

## 决策 2：剥离在线插件装包，采用几十 KB 纯文本角色快照 + 启动期 MCP 合并
- **背景痛点**：DSH 插件安装在个人卷 `/home/node/.dsh/profiles/web/`（独立 pnpm 工程，首包即膨胀至 `67 MiB` `[实测值]`），启动期同步 `pnpm` 装包耗时长且回滚需双向对账卸载。
- **决策**：
  1. **Verdaccio 与内网在线装插件后移至三期**（见 [[99-二期演进扩展槽]]）；二期角色预设仅托管**模型列表、局域网 `streamable-http` MCP 与只读 `skills/`**；
  2. **纯文本快照秒级发版/回滚**：每次发版在 `data/presets/<role>/releases/v<N>/` 仅保存 `preset.yaml`、`cordis.patch.yml` 与 `skills/`（单版约 `10~200 KB` `[预估区间]`），严禁 `docker commit` 脏容器；容器打上 `openharness.preset_hash` 标签，唤醒旧壳时自动删壳重建保个人卷；
  3. **平台与员工自建配置共存**：个人 Skills 与只读 `/etc/openharness/skills` 天然目录隔离 `[实测值]`；针对 `id: mcp-manager` 整段替换 `servers` 的限制 `[实测值]`（见 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]），在 `entrypoint.sh` 启动前将平台公共 MCP、员工自建 MCP 与个人伴侣动态 MCP 合并至 `/tmp/merged.cordis.patch.yml` `[待实测]`。

## 关联笔记
- [[ADR-001-技术栈选Python与Nginx必选]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]
- [[09-二期前置实测与数据弹性底座层]]
- [[11-内置LLM计量与配额治理层]]
- [[99-二期演进扩展槽]]
