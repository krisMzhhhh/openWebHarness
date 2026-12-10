---
type: layer
layer: 11-metering
status: active
sources:
  - docs/raw/openWebHarness-v2.md#2.3
  - docs/raw/openWebHarness-v2-dev-order.md#第-11-层
tags: [layer, phase2, llm-proxy, token-metering, quota, sse, graceful-drain]
code_paths:
  - gateway/app/llm_proxy/__init__.py
  - gateway/app/llm_proxy/tokens.py
  - gateway/app/llm_proxy/usage.py
  - gateway/app/llm_proxy/store.py
  - gateway/app/llm_proxy/service.py
  - gateway/app/routes/llm_proxy.py
  - gateway/app/routes/portal.py
  - gateway/app/presets/schemas.py
  - gateway/app/presets/injector.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/config.py
  - gateway/app/main.py
  - docker/gateway/Dockerfile
  - deploy/docker-compose.dev.yml
  - gateway/tests/test_layer11_llm_proxy.py
  - gateway/tests/test_layer11_live.py
updated: 2026-12-10
---

# 第 11 层：网关内置 LLM 流式计量转发与配额治理

> 可与 [[10-本地伴侣反向WSS与标准MCP层]] 并行推进，难易度 ⭐⭐⭐，预估工期 `3~4` 天 `[预估区间]`。

## 1. 核心架构与前置条件
- **规划新增路径**：`gateway/app/llm_proxy/`（虚拟子令牌池、OpenAI 兼容 SSE 流式代理、配额检查器与优雅排水器），挂载于内部路由 `/internal/llm/v1/...`；容器的 `baseURL` 规划经 `cordis.patch.yml` 改指向本路由（P2-5 先把它指向本地测试桩验证）。
- **单一协议简化**：现有预设 Schema 仅开放 `api: openai-completions`（`gateway/app/presets/schemas.py`），代理层仅需适配单一标准流式/非流式协议。
- **内部端点的前提（与第 10 层共用）**：容器里填的是单独配置的容器内可达网关地址（`INTERNAL_GATEWAY_URL`，默认 `http://gateway:8080`），不是 `PUBLIC_ORIGIN`；内部路由从同源校验里豁免，改用令牌加源 IP 校验（见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。原先另有一条「只在 `RUNTIME_NETWORK_MODE=docker_network` 下提供」，随 `host_port` 的删除而不再需要（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。
- **上线强制动作（轮换旧子 Key）**：一期曾将真实受限子 Key 注入容器环境，老用户个人卷可能留存该值；切入本层前必须在内网模型网关轮换吊销旧子 Key，确保所有容器流量强制经本层计量。

## 2. 转发、记账与排水四条铁律
1. **虚拟子 Token 零查库鉴权，网关重启不失效**：令牌由网关密钥对 `(user_id, role, source_type, 建壳标识)` 做 HMAC 派生（区分 `user` 员工容器与 `template` 模板容器），建壳时经环境变量注入，热路径鉴权零 SQLite 查询。环境变量在建壳后就固定 `[实测值]`，所以不能用只存在内存的随机值——那样网关一重启，所有在跑和休眠的容器都会鉴权失败，直到挨个换壳；删壳或轮换密钥后旧值自然失效（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 1）。
2. **只读旁路提取、严禁篡改响应流**：`dsh-llm-pi-ai` 已内置 `stream_options.include_usage` 解析 `[实测值]`；代理在请求 `stream: true` 且未带该选项、或客户端把它显式写成 `false` 时补成 `true`（计量不容客户端自行关闭），响应块按字节原样透传，仅在流结束旁路提取 `prompt_tokens`、`completion_tokens`、`cached_tokens`、`total_tokens` 异步写入 `llm_usage_events`（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]]）。客户端断连立即取消上游连接节省算力。
   - **每个转发过的 `POST` 在账本里恰好一行（2026-12-09 复审补）**：用量数字已经到手的照实入账，哪怕流尾被掐；拿不到数字的记一行 0 token 的「未计量」行——`status_code=499` 是客户端先走（断连、点停止、排水到期被取消），`502` 是上游侧给不出数字（流中途断，或 `2xx` 读完却没有 `usage`）。这类行不占配额，`/api/admin/llm/usage` 的 `summary.unmetered_count` 单独计数。它只让少记「看得见」，拦不住脚本拿到不占额度的用量；要硬拦得另定策略（如按日未计量次数封顶）。
   - 2026-12-06 实测（P2-5）`[实测值]`：DSH 每次请求都自带 `include_usage`、只发流式请求，旁路读取后 DSH 自己记下的用量与直连时逐字相同。账本存上游原始值（`prompt_tokens` 含缓存命中），缓存命中单列——DSH 自己的上下文计数会把缓存扣出输入数（`1234 − 100 = 1134`）。每一轮另有一次不带工具的会话标题请求，同样经过网关、同样入账。
3. **日 / 月配额软硬拦截**：转发前核对 `token_quotas`（个人覆盖额度优先于角色默认额度），超限直接返回 OpenAI 标准错误结构 `HTTP 429`，`type` 与 `code` 写 `insufficient_quota`，中文说明放进 `message`。DSH 只认英文 quota 措辞：纯中文的 `429` 会被当成限流重试 `5` 次（约 `16` 秒）后才以 `RATE_LIMIT` 失败；归为 `QUOTA` 时前端显示固定文案「当前请求的额度已用尽」，不展示上游原文 `[实测值]`（2026-12-06，P2-5，见 [[PIT-021-普通429被当限流重试五次]]）。
4. **网关重启有界优雅排水**：排水靠 uvicorn 的 `--timeout-graceful-shutdown`，不是 lifespan——它先等在途连接自然结束，到点就取消全部未完成的请求任务，之后才进入 lifespan 停机 `[实测值]`（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 1）。规划把镜像里的 `10` 秒 `[实测值]` 调到 `15` 秒 `[规划配置值]`；lifespan 里落完已结束轮次的用量、停回收器、关运行时，自限 `3` 秒 `[规划配置值]`；加上余量须小于 `stop_grace_period: 20s` `[规划配置值]`。到点被取消的流拿不到流尾 `usage`，不占额度，按第 2 条记一行未计量行；uvicorn 取消任务后并不等它们结束就进入 lifespan，所以网关落账前先等这些流记完账，仍在同一份 `3` 秒预算内。

## 3. 过关标准
- 真实 DSH 流式长对话响应无缓冲延迟，单轮结束精准写入 1 条 `llm_usage_events`；
- 达到个人或角色日/月上限后新请求稳定返回 `429`；客户端中途断连不泄漏上游连接槽位；
- 网关重启后，不换壳的容器仍能通过鉴权；带在途流重启网关，`20` 秒内退出且已结束轮次的用量全部落账。

## 4. 实现状态与实测收口（2026-12-09）
- **核心落地**：`gateway/app/llm_proxy/`（`tokens.py` `owhl_v1.` HMAC 派生虚拟子令牌、`usage.py` 旁路只读 `SseUsageTap`/`JsonUsageTap` 与条件补齐 `include_usage`、`store.py` 异步批写入 + 同步 `_pending_by_user` 记账防竞态与日/月配额校验、`service.py` 源 IP + 壳身份双校验与字节透传代理）、`gateway/app/routes/llm_proxy.py`（`/internal/llm/v1/...`、`/api/me/llm/quota`、`/api/admin/quotas*`、`/api/admin/llm/usage`）、`injector.py` / `docker_backend.py` 始终把容器 `baseURL` 指向内部计量代理、只给容器虚拟令牌，不再随开关退回直连（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]），`docker/gateway/Dockerfile` 已调至 `--timeout-graceful-shutdown 15` 并在 `main.py` lifespan 优先刷新落账（`LLM_USAGE_FLUSH_TIMEOUT_SECONDS=3`）。
- **本机验证（2026-12-09，Windows / Docker Desktop）**：离线全量 `pytest` `336` 通过、`25` 跳过（含 `test_layer11_llm_proxy.py` `7` 例与解耦红线测试）`[实测值]`；生产拓扑真机 `test_layer11_live.py` `3` 通过（`65.22s`，真实 DSH 对话与标题请求入账、容器环境无真实 Key、配额超限 `429 insufficient_quota` 零重试、伪造 IP 与 Nginx `/internal/` 封禁 `403`、网关重启保活与带 `30s` 慢流 `SIGTERM` `16.06s` 优雅退出且未完成流不入账；复审后改为记未计量行，见下一条）`[实测值]`；真机回归 `test_layer10_live.py` `6` 通过、`1` 预期失败（`79.03s`）`[实测值]`。
- **复审补丁（2026-12-09）：未计量请求留痕**。复审发现账本只记「流完整读完且带 `usage`」的请求：点停止、断网，或脚本读完正文后在 `usage` 块到达前掐断连接，都不入账且毫无痕迹；客户端显式写 `include_usage: false`，还能让流读完了也不带用量。已按 §2 第 2 条改为每个 `POST` 恰好落一行，`include_usage` 不容关闭，`aclose()` 先等被取消的流记完账再落库。复跑：离线全量 `pytest` `339` 通过、`25` 跳过（`gateway/tests/test_layer11_llm_proxy.py` `10` 例）`[实测值]`；真机 `test_layer11_live.py` `3` 通过（`59.42s`，排水用例 `SIGTERM` 后 `15.99s` 退出、已完成的 `2` 行照常入账、被取消的慢流留下 `1` 行未计量记录），真机回归 `test_layer10_live.py` `6` 通过、`1` 预期失败（`80.34s`）`[实测值]`（2026-12-09，Windows / Docker Desktop）。
- **2026-12-09 变更（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）**：转发与鉴权常开，`LLM_METERING_ENABLED`（替代 `LLM_PROXY_ENABLED`，默认 `true`）只管计费与配额，设为 `false` 时不拦 `429`、不写账本。离线全量 `pytest` `342` 通过、`25` 跳过 `[实测值]`，新补两例：开关开或关，容器都只拿虚拟 Key；关闭后照常转发、无配额拦截、账本无行。`test_layer11_live.py` 已迁到公共脚手架 `tests/_live_stack.py`，2026-12-10 在 Windows / Docker Desktop 上实跑 `3` 通过（`57.68s`）`[实测值]`：零真实 Key 暴露、计量对齐、配额 `429`、伪造与 Nginx `/internal/` 封禁、网关重启保活；排水用例 `SIGTERM` 后 `16.06s` 退出、已完成的 `2` 行照常入账、被取消的慢流留下 `1` 行未计量记录。本页上面各条的数字是这次变更之前测的。
- **仍 `[待实测]`**：真实 Linux 宿主机与真实生产模型网关长对话下的表现；上线切换前仍须在内网模型网关侧吊销轮换一期旧 `OPENHARNESS_LLM_SUBKEY`。

## 动手前必读的坑
<!-- kb:pits:start layers="11-metering" -->
- [[PIT-008-补丁整段替换config]] — `cordis.patch.yml` 对同 `id` 节点是整段替换 `config`，不是深度合并
- [[PIT-015-握手端点不受Host约束]] — 握手端点 `GET /?token=` 不受 Host 白名单约束
- [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]] — 第 5 层代理合入前复审的遗留问题（P2 与主要 P3 已修复）
- [[PIT-005-DSH的页面与API每次都要Cookie]] — DSH 的 `/` 与 `/api/*` 每次请求都要 Cookie，用会自动存 Cookie 的客户端去测会误判成「握手后放行」
- [[PIT-019-uvicorn关闭挂死]] — Windows 上对端 `FIN` 紧跟 `RST`，会让 uvicorn 关闭挂死
- [[PIT-020-假上游keep-alive竞争]] — 握手后立刻断开的假上游，会让下一个请求偶发 `502`
- [[PIT-021-普通429被当限流重试五次]] — 不带英文 quota 措辞的 `429` 会被 DSH 当成限流重试 5 次，配额超限要写明 `insufficient_quota`
- [[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]] — 仓库目录带「低完整性」标签时，真机测试全部静默跳过，Python 连不上 Docker
- [[PIT-040-底层模块为拿常量去import上层包会形成循环导入]] — 底层模块为了拿一个常量去 import 上层的包，会形成循环导入，换一个入口才报 `ImportError`
- [[PIT-042-知识库追加内容超过4087字节时静默丢弃且返回成功]] — 用 `kb.py append` 追加超过 `4087` 字节的内容时，Obsidian 静默丢弃却返回成功
- [[PIT-032-DockerDesktop上容器端口比进程先就绪]] — 在 Docker Desktop 上写真机测试时，容器端口比进程先就绪，内部网络发布不了端口
- [[PIT-037-httpx流式读取不保留迭代器会悄悄断开连接]] — `httpx` 流式读取不保留迭代器引用，连接会被悄悄关掉，服务端看到的是「客户端断开」
- [[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]] — 不带 `docker-compose.source.yml` 启动时，网关跑的是镜像里的旧代码，改完重启也不生效
<!-- kb:pits:end -->

## 关联笔记
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[单Worker防阻塞与背压铁律]]
- [[安全边界与个人卷红线]]
- [[09-二期前置实测与数据弹性底座层]]
- [[12-门户焕新与统一管理后台层]]
