---
type: pitfall
layer: 05-proxy
affects: [04-runtime, 05-proxy, 07-reaper, 08-offline, 09-base-v2, 10-companion, 11-metering, 13-ops-template]
severity: medium
status: active
error_sig: [401, unauthorized, dsh web authentication required, 403 Forbidden, Set-Cookie, dsh-auth, session/list]
sources:
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.6
  - docs/raw/openWebHarness-v1.md#4.8
tags: [pitfall, dsh, auth, handshake, cookie, network, security, test, session-list]
code_paths:
  - gateway/app/proxy/handshake.py
  - gateway/app/runtime/activity.py
  - gateway/tests/_live_stack.py
  - gateway/tests/test_reaper_live.py
updated: 2026-12-10
---

# PIT-005：DSH 的 `/` 与 `/api/*` 每次请求都要 Cookie，用会自动存 Cookie 的客户端去测会误判成「握手后放行」

> 改网关的握手、探测、代理鉴权，或要对 DSH 的鉴权下结论之前必读。本篇 2026-12-05 的结论是反的，2026-12-10 更正。

## 现象与复现条件
- **DSH 实际的规则**（`dsh-v0.2.2-rc.5`）：`GET /` 和 `/api/*` 每次都要带该主机的 `dsh-auth-*` Cookie，不带一律 `401`，启动握手做没做过都一样 `[实测值]`（2026-12-10）。`Host` 不受信任则是 `403`，排在鉴权前面（见 [[PIT-014-容器名不被信任与CIDR]]）。
- **误判长什么样**：用同一个 `httpx.AsyncClient` 先做 `GET /?token=…`，再发一个「不带 Cookie」的 `POST /api/session/list`，得到 `200`，于是以为握手把服务「激活」了。其实第二个请求带着 Cookie：客户端把握手响应里的 `Set-Cookie` 存进了自己的罐子，下一次访问同一地址时自动带上 `[实测值]`（2026-12-10，`response.request.headers` 里能看到）。
- **复现**：`OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_reaper_live.py -s -v -rs` 里的 `test_the_real_probe_reads_session_list_through_the_gateway_handshake` 把下面的对照表逐行断言，并专门断言「那个 `200` 的请求确实带了 Cookie」。

## 根因定位
对照表（2026-12-10，Windows · Docker `29.8.2` · 镜像 `openharness-dsh:dsh-v0.2.2-rc.5`；握手与请求都按容器名发出）`[实测值]`：

| 请求 | 握手前 | 握手后 |
| :--- | :--- | :--- |
| `GET /favicon.svg` | `200` | `200` |
| `GET /`，不带 Cookie | `401` | `401` |
| `POST /api/session/list`，不带 Cookie | `401` | `401` |
| `POST /api/session/list`，带握手换来的 Cookie | — | `200`，`result.ok: true` |
| `POST /api/session/list`，带错误的 Cookie | — | `401` |
| `POST /api/session/list`，Cookie 对但 `Host` 换成另一个受信任的主机 | — | `401` |
| `POST /api/session/list`，带 Cookie 但不带 `Content-Type: application/json` | — | `415` |

- 与源码一致 `[上游锁定值]`（镜像内 `node_modules/@deepseek-ai/dsh-client-connection/src/`，2026-12-10 读）：`rpc-host.ts` 的 `requestRejection` 先过 `Host` 这一关（`api-request-trust.ts`，不过 `403`），再由 `browser-auth.ts` 的 `isAuthenticated` / `authenticateApi` 校验 Cookie，拿不到就 `401`；没有「激活之后放行」的分支。
- Cookie 只由启动令牌换来（`GET /?token=` 回 `303` 并 `Set-Cookie`）。Cookie 的名字里带着签发时主机的散列，换一个 `Host` 就对不上；签名密钥存在用户的凭据存储里。启动令牌是 DSH 进程每次启动随机生成的，打印在容器日志里（`dsh web: http://localhost:3080/?token=…`）。
- `415` 一行说明鉴权先于请求体校验；网关的探测与代理请求都显式带 `Content-Type: application/json`。

## 影响与现状
- **能连到容器端口只是一半**：调用 `/` 与 `/api/*` 还得有该用户的启动令牌或 Cookie。令牌在容器日志里，Cookie 在网关内存和用户浏览器里。
- 现有实现已守住的前提：容器不发布任何端口，只能在 `DOCKER_NETWORK` 内到达，由 `docker_backend.py` 建容器时强制，不靠部署者自觉（`host_port` 模式已于 2026-12-09 删除，见 [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。
- **对第 7 层没有影响**：`SessionProbe` 每次都带 Cookie；容器刚启动、还没有任何请求握过手时，它自己握手，探测照样成立。
- **留给三期模块 B 的问题，尚未实测**：所有用户容器与网关同处 `DOCKER_NETWORK` 这一个用户定义网桥，同一网桥内容器互通通常不经过 `DOCKER-USER` 链。「用户容器 → 另一用户容器 `:3080`」这条路通不通、除了吃 `401` 和 `403` 之外还能碰到什么 `[待实测：目标 Ubuntu 宿主机，同网段容器直连彼此的 3080]`。只要它是通的，就与 [[ADR-003-容器即边界与零改源码审批]] 的隔离假设冲突，所以模块 B 这道闸门不变；变的是它的后果，比 2026-12-05 记的小。

## 更正记录
- 2026-12-05 首次记录的结论是「鉴权由启动握手激活，之后不带 Cookie 也放行，所以容器端口就是安全边界」。依据是上表里「带握手换来的 Cookie → `200`」那一行：客户端共用，罐子里已经有 Cookie。
- 2026-12-10，`host_port` 删除后请求改为按容器名发出，同一个用例里「不带 Cookie」的请求不再被罐子补上 Cookie，如实得到 `401`。随后用两个互不相干的客户端重测（一个握手，另一个不带 Cookie 去问）并对照源码，确认原结论有误。[[DSH协议与代理契约]]、[[安全边界与个人卷红线]]、[[ADR-003-容器即边界与零改源码审批]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]]、[[PIT-015-握手端点不受Host约束]] 同日更正。
- 决策没有因此改变：模块 B 仍是向非受信多租户开放的硬闸门。风险前提变小之后要不要调整它的优先级，2026-12-10 用户拍板：暂不调整，以后再说。

## 解法与防复发
- 测「不带 Cookie」时，用一个全新的、罐子为空的客户端，或者显式清掉 `Cookie` 头；看到 `200` 先查 `response.request.headers` 里有没有 Cookie。
- 升级 DSH 版本前跑上面的真机用例：`/` 与 `/api/*` 不带 Cookie 必须 `401`。哪天上游放宽了，这张表会先变红。
- 网络暴露的决策仍然不只靠 DSH 自己的 Cookie：启动令牌在容器日志里，拿得到 Docker API 就拿得到。隔离按三期模块 B 走。
- 日志与视图不呈现 Cookie、启动令牌：`SessionProbe` 与 `HandshakeManager` 的异常信息里只有原因类型，没有凭证。

## 关联
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[PIT-001-上游已知高危暗坑汇总]]
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[07-08-回收治理与离线交付层]]
