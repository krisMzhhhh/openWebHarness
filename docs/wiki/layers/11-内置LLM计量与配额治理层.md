---
type: layer
layer: 11-metering
status: pending-verification
sources:
  - docs/raw/openWebHarness-v2.md#2.3
  - docs/raw/openWebHarness-v2-dev-order.md#第-11-层
tags: [layer, phase2, llm-proxy, token-metering, quota, sse, graceful-drain]
code_paths:
  - gateway/app/presets/schemas.py
  - gateway/app/presets/injector.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/main.py
updated: 2026-12-06
---

# 第 11 层：网关内置 LLM 流式计量转发与配额治理

> 可与 [[10-本地伴侣反向WSS与标准MCP层]] 并行推进，难易度 ⭐⭐⭐，预估工期 `3~4` 天 `[预估区间]`。

## 1. 核心架构与前置条件
- **规划新增路径**：`gateway/app/llm_proxy/`（虚拟子令牌池、OpenAI 兼容 SSE 流式代理、配额检查器与优雅排水器），挂载于内部路由 `/internal/llm/v1/...`。
- **单一协议简化**：现有预设 Schema 仅开放 `api: openai-completions`（`gateway/app/presets/schemas.py`），代理层仅需适配单一标准流式/非流式协议。
- **上线强制动作（轮换旧子 Key）**：一期曾将真实受限子 Key 注入容器环境，老用户个人卷可能留存该值；切入本层前必须在内网模型网关轮换吊销旧子 Key，确保所有容器流量强制经本层计量。

## 2. 转发、记账与排水四条铁律
1. **内存虚拟子 Token 零查库鉴权**：容器启动时 `DockerBackend` 在内存注册 `oh-vtok-<random> -> (user_id, role, source_type)`（区分 `user` 员工容器与 `template` 模板容器），容器停止或删壳立即注销，热路径鉴权零 SQLite 查询。
2. **只读旁路提取、严禁篡改响应流**：`dsh-llm-pi-ai` 已内置 `stream_options.include_usage` 解析 `[实测值]`；代理仅在请求 `stream: true` 且未带该选项时按需补齐，响应块按字节原样透传，仅在流结束旁路提取 `prompt_tokens`、`completion_tokens`、`cached_tokens`、`total_tokens` 异步写入 `llm_usage_events`（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]]）。客户端断连立即取消上游连接节省算力。
3. **日 / 月配额软硬拦截**：转发前核对 `token_quotas`（个人覆盖额度优先于角色默认额度），超限直接返回 OpenAI 标准错误结构 `HTTP 429` 中文提示（前端展示形态由 [[09-二期前置实测与数据弹性底座层]] P2-5 收口 `[待实测]`）。
4. **网关重启有界优雅排水**：`main.py` lifespan 停机阶段拒绝新开模型流，并在 `stop_grace_period: 20s` `[规划配置值]` 窗口内等待在途流自然收尾落账，减少升级重启导致的对话截断。

## 3. 过关标准
- 真实 DSH 流式长对话响应无缓冲延迟，单轮结束精准写入 1 条 `llm_usage_events`；
- 达到个人或角色日/月上限后新请求稳定返回 `429`；客户端中途断连不泄漏上游连接槽位。

## 关联笔记
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[单Worker防阻塞与背压铁律]]
- [[安全边界与个人卷红线]]
- [[09-二期前置实测与数据弹性底座层]]
- [[12-门户焕新与统一管理后台层]]
