---
type: contract
layer: cross-cutting
status: active
sources:
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.5
  - docs/raw/openWebHarness-v1.md#4.6
  - docs/raw/openWebHarness-v1.md#4.7
  - docs/reports/capacity_and_security.md
  - docs/reports/phase2_precheck_contracts.md
tags: [contract, dsh, proxy, handshake, websocket, sse, session-probe, remote-mux, settings]
code_paths:
  - docker/dsh/entrypoint.sh
  - gateway/app/runtime/token_extractor.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/runtime/activity.py
  - gateway/app/presets/injector.py
  - gateway/app/proxy/handshake.py
  - gateway/app/proxy/http_proxy.py
  - gateway/app/proxy/ws_proxy.py
  - gateway/tests/test_reaper_live.py
  - scripts/verify_v2_contracts.py
updated: 2026-12-10
---

# DSH 协议与代理契约

> 基于上游 `sredevopsorg/deepseek-kubernetes-sandbox`（commit `28a93cc`）与 `DSH dsh-v0.2.2-rc.5`（commit `9c2670d3bce5275e0d1610272958121af87787bb`）源码核实，升级 DSH 版本前须先经 [[00-编码前十项实测清单]] 复验，并重跑 `scripts/verify_v2_contracts.py`（§4 末条、§5、§6 由它固定）。

## 1. 启动、监听与就绪探活
- **端口与版本锁**：DSH Web 监听 `:3080` `[上游锁定值]`，版本与基础镜像 digest 统一锁在 `docker/dsh/versions.env`（`PNPM_VERSION=11.28.5`、`node:24-trixie-slim` `[上游锁定值]`）。
- **禁止通配符绑定**：DSH 拒绝监听 `0.0.0.0` `[上游锁定值]`，`entrypoint.sh` 须动态探测容器首个非回环 IPv4（`--network none` 诊断时回退 `127.0.0.1`），并显式传入 `--public-url` 与 `--trusted-host`。
- **就绪探活走 `/favicon.svg`**：不带 Cookie 访问 `/` 恒返回 `401` `[上游锁定值]`，调度层探活必须轮询 `GET /favicon.svg`（返回 `200` 即就绪）。
- **telemetry 枚举**：`DSH_TELEMETRY_MODE` 只接受 `FEEDBACK_ONLY` / `DISABLED`。镜像默认的 `OFF` 会让 `session-telemetry-otel` 激活失败（非致命，Web 仍就绪），调度层启动容器时须显式注入 `DISABLED` `[实测值]`（2026-12-05，详见 [[PIT-013-Telemetry枚举非法]]）。

## 2. 服务端免密握手（Launch Token → `dsh-auth-*`）
- **日志抓取**：扫描容器尾部最多 `2000` 行日志 `[上游锁定值]`，按正则 `dsh web:\s+(?P<url>https?://\S+)` 提取**最后一条**匹配中的 `?token=`（防重启命中旧凭证）。
- **Cookie 换取与隔离**：服务端发起 `GET /?token=...`（禁止自动重定向），提取响应 `Set-Cookie` 中的 `dsh-auth-*` 键值对缓存，并仅由网关注入上游；**浏览器永不接触 launch token 与上游 Cookie**。
- **401 自动重握**：上游返回 `401` 且命中了旧缓存时，清缓存强制重握并重放一次请求。
- **Cookie 是逐请求的凭证**：`GET /` 与 `POST /api/*` 每次都要带该主机的 `dsh-auth-*` Cookie，不带一律 `401`，启动握手做没做过都一样；`Host` 不受信任则是 `403`，排在鉴权前面 `[实测值]`（2026-12-10，`dsh-v0.2.2-rc.5`，并与镜像内源码一致 `[上游锁定值]`）。Cookie 只能拿启动令牌换，并且绑定签发时的主机。所以能连到容器端口还不够，还得有启动令牌或 Cookie；网关每次都注入 Cookie，是因为上游每次都要。2026-12-05 记的「握手即激活，之后不验 Cookie」是测试误判，见 [[PIT-005-DSH的页面与API每次都要Cookie]]。
- **握手端点不受 Host 白名单约束**：`GET /?token=` 对任意 `Host`（包括未信任的 `evil.example`）都返回 `303` 并下发 Cookie `[实测值]`（2026-12-05）。`--trusted-host` 保护的是鉴权后的路由，不保护 launch token 换 Cookie 这一步，所以容器端口必须只在回环地址或容器网络内可达。

## 3. 代理透传三大铁律
1. **原始 Query 字节级保真**：DSH 合并模块请求形如 `plugins/??@deepseek-ai/dsh-client-modules/client.js`，必须原样按字节透传（仅按 `&` 切分剥离 `token=`），**严禁经过 `parse_qsl`/`urlencode` 重编码**，否则 `?` 变 `%3F` 导致 404 白屏 `[上游锁定值]`。
2. **HTTP 与 WS 双 Authority 握手**：DSH 将 `dsh-auth-*` Cookie 与握手时的 `Host` 绑定，而 `websockets.connect` 会以拨号地址作为 `Host`；因此 HTTP 通道按浏览器 `Host` 握手缓存，WS 通道（如 `/api/remote.mux`）必须按容器拨号地址（容器名加端口）单独握手缓存，且不向上游透传 `Origin`（同源校验在网关入口完成）`[上游锁定值]`。拨号地址是容器名 `dsh-user-<uid>:3080`（唯一的网络方式，见 [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）：DSH 自动信任自身监听 IP 但不信任容器名，调度层启动时须把容器名写入 `DSH_TRUSTED_HOSTS`（不支持 CIDR），否则 WS 握手 `403` `[实测值]`（2026-12-05）。
3. **Host/Origin 协议围栏**：HTTPS 场景下必须透传 `X-Forwarded-Proto: https` 与 `Host`，否则页面能打开但所有 `/api` 与 `remote.mux` 返回 `403` `[上游锁定值]`。
4. **JSON 接口必须带 `Content-Type: application/json`**：`POST /api/session/list` 缺省该头时，带有效 Cookie 的请求返回 `415`；Cookie 无效时先返回 `401`（鉴权先于请求体校验）`[实测值]`（2026-12-05）。网关的探测请求自己带头；浏览器经代理的请求原样透传。

## 4. SSE 保活与防误杀忙闲探测
- **SSE 流式保活**：读超时设 `read=None`；对无 `Content-Length` 的 `text/event-stream` 走上限 `64` 块 `[上游锁定值]` 的有界队列，每 `15` 秒 `[上游锁定值]` 补发 `: keepalive\n\n` 注释帧。页面里唯一的 SSE 是热更新插件 `client-hmr` 用 `fetch` 发起的 `GET /plugins/events`（`Accept: text/event-stream`），拿到非 `200` 后只记一条错误、不再自动重试 `[上游锁定值]`；流被切断后页面会重新请求（本机实测切断后 `3` 秒重请求、收到 `503`，之后 `5` 分钟内没有再请求 `[实测值]`，2026-12-09，Windows / Docker Desktop）。容器被停而这条流还开着时，网关日志会多一条带堆栈的 `unhandled request error … exc=RuntimeError` `[实测值]`（同日，容器重启与空闲休眠时各观察到一次）。
- **防误杀探测 `POST /api/session/list`**：空闲休眠前必须发送 RPC 载荷 `{"type":"client-request","rpcId":"openharness-probe","method":"session/list","payload":{"args":{"_request":{}}}}`。2026-12-04 实测确认省略 `_request` 仍返 HTTP `200`，但包络内 `result.ok: false` 报 `gateway/arguments-invalid: missing "_request"` `[实测值]`，详见 [[PIT-011-session-list缺request仍返200]]。
  - **判定（Fail-Closed）**：`result.ok` 严格为 `true`、`value.items` 为列表、且每个会话的 `running` 都是布尔值，才算读到了答案。任一 `running: true` 为「忙」；其余一切（超时、报错、非 `200`、结构不认识）都是「未知」。忙与未知一律跳过本轮休眠。实现是 `gateway/app/runtime/activity.py` 的 `parse_session_list`。
  - **探测通道没有浏览器 `Host`**：与 WS 通道一致，用容器拨号地址作 `Host` 握手并请求，`X-Forwarded-Proto` 取网关对外 scheme（`PUBLIC_ORIGIN` → `COOKIE_SECURE` → `http`）。拨号地址是容器名 `dsh-user-<uid>:3080`，已在 Docker 网络内用网关自身的 `SessionProbe` + `HandshakeManager` 实测返回空闲，约 `0.04` 秒 `[实测值]`（2026-12-05，Docker Desktop / Windows）。各 `Host` / `X-Forwarded-*` 组合下该接口均未被 Host 白名单拦截 `[实测值]`。
  - **预算**：`SESSION_PROBE_TIMEOUT_SECONDS=5` `[规划配置值]` 覆盖「读日志取令牌 + 握手 + POST」整体，不只是 POST；超时按未知处理。首次探测约 `0.03` 秒，Cookie 命中缓存后低于 `1` 毫秒 `[实测值]`（2026-12-05）。
  - **`401`**：丢弃该缓存项，本轮按未知跳过，下一轮巡检重新握手。
  - **运行期间如实返回 `running: true`**：2026-12-06 用本地测试桩模型实测 `[实测值]`——一轮对话处在重试退避里的 `16` 秒内，`session/list` 对该会话返回 `running: true`；本轮一结束就返回 `false`。真实模型下带工具调用的长任务仍未端到端验证 `[待实测]`。
- **防重试等待**：DSH 对 `RATE_LIMIT` 自动重试 `5` 次（约 `16` 秒），这期间会话是「忙」，回收器不会误判为空闲；但配额超限若没被识别成 `QUOTA`，用户也要白等这 `16` 秒（见 [[PIT-021-普通429被当限流重试五次]]）。

## 5. `/api/remote.mux` 流式端点与终端控制器（`[实测值]`，2026-12-06，`dsh-v0.2.2-rc.5`）
- **一元接口**：`POST /api/<method>`，请求 `{"type":"client-request","rpcId":…,"method":…,"payload":{"args":{…}}}`，应答 `{"type":"server-response","rpcId":…,"result":{"ok":true,"value":…}}` 或 `{"ok":false,"error":{code,message,details}}`——与 `session/list` 同一种包络，判定一律先看 `result.ok`。参数形状不合是 `gateway/arguments-invalid`：`session/list` 必须带 `_request`，`settings/describe` 则不能带。
- **流式接口**：一条 WS 上多路复用。客户端帧 `open{streamId,endpoint,payload{args}}` / `item{streamId,value}` / `end{streamId}` / `cancel{streamId}`；服务端帧 `item{streamId,value}` / `error{streamId,error}` / `end{streamId}`。
- **心跳**：服务端每 `2` 秒发一个 ping，连续 `2` 个周期收不到 pong 就断开（实测约 `5` 秒）；正常回 pong 的连接空闲多久都在。网关转发这条 WS 时，要保证 pong 在 `2` 个周期内回到 DSH（透传或代答都行）。
- **客户端一直重连**：页面断线后由 `ConnectionController` 自动重开 WS 并重开 `$events`，退避上限依次为 `500 ms`、`1`、`2`、`4`、`8`、`10` 秒并带 `50%~100%` 抖动，到 `10` 秒档后一直重试到恢复为止，页面的手动「重连」也只做这一件事 `[上游锁定值]`（镜像内 `dsh-client-connection` 包的 README）；本机实测相邻 `7` 次重连的 `6` 个间隔为 `1`、`1`、`4`、`5`、`6`、`5` 秒 `[实测值]`（2026-12-09，Windows / Docker Desktop）。所以经网关的 WS 重连不能唤醒已休眠的容器，规则见 [[单Worker防阻塞与背压铁律]] §4。
- **协议围栏**：同一 `streamId` 重复 `open` → 整条 socket 以 `1008` 关闭；`end` 之后再发该流的 `item` → `gateway/protocol`（`Remote stream uplink item after end`），只废这一条流。
- **终端控制器**（`terminal/*`；会话在线路上的字段名是 `agentId`）：`environment` → `{cwd: /home/node/.dsh/workspace, maxInputBytes: 65536, maxBufferedBytes: 2097152, maxCols: 500, maxRows: 200, scrollback: 1000}`；shell 为 `/bin/bash -i`；`create` 幂等；每会话最多 `8` 个，第 `9` 个 → `terminal/limit-reached {limit: 8}`；终端以容器用户 `uid 1000` 运行，无沙箱、无审批。归属校验：未知会话 → `session/not-found`；跨会话改名或附着 → `terminal/unavailable`；非法 id → `gateway/internal`；已关闭的 id 不能再附着或重建。
- **附着流**：首帧 `{type: snapshot, sequence, screen, info, writable: true, inputWindow}`；上行 `{type: write | resize, sequence, …}` 回 `{type: ack, sequence}`；输出 `{type: output, data}`；关闭后先收 `{type: state, …, writable: false}` 再收 `end`。

## 6. 配置分层与 Settings 写入（`[实测值]`，2026-12-06）
- **分层从低到高**：各 bundle 层 → 个人卷 `profiles/web/cordis.patch.yml`（Settings 的写入目标）→ home 级 `$DSH_HOME/cordis.patch.yml` → `--patch`。同一 `id` 的 `config` 整段替换（见 [[PIT-008-补丁整段替换config]]）；`--dump-config` 在每行上方标出是哪几层补丁改过它。
- **`insert` 行不构成独占**：补丁里「不带 `insert` 且带 `config`」的行才让该条目变成「员工不可改」；`insert` 静态行与个人层互不干扰。
- **被独占的条目**：`settings/update` 与 `settings/mutate` 返回 `settings/rejected`；写入内容等于补丁值时被接受，并把个人层的那一行覆盖掉（[[PIT-028-补丁独占条目时设置写入覆盖个人行]]）。`settings/describe` 不标记「已被独占」。
- **规则**：平台补丁不得独占需要留给员工自建的条目（当前是 `mcp-manager`）；平台与伴侣 MCP 走 `insert` 静态行（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2）。

## 关联笔记
- [[单Worker防阻塞与背压铁律]]
- [[ADR-002-采用前缀路由与双插槽解耦]]
- [[PIT-001-上游已知高危暗坑汇总]]
- [[PIT-011-session-list缺request仍返200]]
- [[PIT-013-Telemetry枚举非法]]
- [[PIT-014-容器名不被信任与CIDR]]
- [[PIT-015-握手端点不受Host约束]]
- [[PIT-005-DSH的页面与API每次都要Cookie]]
- [[PIT-021-普通429被当限流重试五次]]
- [[PIT-028-补丁独占条目时设置写入覆盖个人行]]
- [[phase2_precheck_contracts]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[04-06-调度代理与Nginx接入层]]
- [[07-08-回收治理与离线交付层]]
- [[09-二期前置实测与数据弹性底座层]]
- [[13-受控运维面板与模板工作台层]]
