---
type: pitfall
layer: 05-proxy
affects: [04-runtime, 05-proxy, 07-reaper, 08-offline, 09-base-v2, 10-companion, 11-metering, 13-ops-template]
severity: high
status: active
error_sig: [401, unauthorized, 200, 415, dsh-auth, session/list]
sources:
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.6
  - docs/raw/openWebHarness-v1.md#4.8
tags: [pitfall, dsh, auth, handshake, cookie, network, security, session-list]
code_paths:
  - gateway/app/proxy/handshake.py
  - gateway/app/runtime/activity.py
  - gateway/app/config.py
  - gateway/tests/test_reaper_live.py
updated: 2026-12-09
---

# PIT-005：DSH 的鉴权由启动握手「激活」，之后不带 Cookie 也放行

## 现象与复现条件
- **现象**：对同一个 DSH 容器先后发 `POST /api/session/list`，握手前返回 `401 unauthorized`；只要执行过**一次** `GET /?token=...`，之后**不带任何 Cookie** 也返回 `200` 且 `result.ok: true`，`GET /` 同样从 `401` 变成 `200`。只有携带**错误**的 `dsh-auth-*` Cookie 才会被拒。
- **容易误判**：[[DSH协议与代理契约]] 里「未握手前裸访问 `/` 恒返回 `401`」本身没错，但据此推断「有 Cookie 才能访问容器端口」是错的。先握手再测无 Cookie 请求，就会得到与直觉相反的结果。
- **复现**：`OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_reaper_live.py -s -v` 中的 `test_the_real_probe_reads_session_list_through_the_gateway_handshake` 把下表每一行都固化成了断言（2026-12-09 起该用例带原因挂起，见 [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。

## 根因定位（2026-12-05 实测，Windows · Docker `29.8.2` · 镜像 `openharness-dsh:dsh-v0.2.2-rc.5`）
| 请求 | 握手前 | 握手后 |
| :--- | :--- | :--- |
| `GET /favicon.svg` | `200` | `200` |
| `GET /`，不带 Cookie | `401` | **`200`** |
| `POST /api/session/list`，不带 Cookie | `401` | **`200`，`result.ok: true`** |
| `POST /api/session/list`，带错误 Cookie | — | `401` |
| `POST /api/session/list`，不带 `Content-Type: application/json` | `401` | `415` |

以上整表 `[实测值]`。同一轮还测到：
- `Host` / `X-Forwarded-Host` 取拨号地址或公网地址、`X-Forwarded-Proto` 取 `https` 或 `http` 的各种组合，`session/list` 均返回 `200`；容器已配 `DSH_TRUSTED_HOSTS=portal.local:8443` 时同样如此 `[实测值]`。也就是说，未观察到 Host 白名单对该接口的拦截，`--trusted-host` 不能当作容器端口的访问控制。
- `415` 一行说明鉴权先于请求体校验；网关的探测与代理请求都显式带 `Content-Type: application/json`。
- 结论：DSH 的鉴权是「启动令牌激活整个服务」，而不是「逐请求校验 Cookie」。Cookie 只在被握手过的 `Host` 上绑定，缺失时放行、错误时拒绝。

## 影响与现状
- **容器端口就是安全边界**：任何能连到 `dsh-user-<uid>:3080` 的一方，在该容器被握手激活后都能直接调用 DSH API。网关注入 Cookie 是为了激活与兼容上游，不是为了挡人。
- 现有实现已守住的前提：容器不发布任何端口，只能在 `DOCKER_NETWORK` 内到达，由 `docker_backend.py` 建容器时强制，不靠部署者自觉。以前 `host_port` 模式只发布到回环地址（`CONTAINER_HOST_BIND` 强制 loopback），该模式已于 2026-12-09 删除（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。
- **对第 7 层无影响**：`SessionProbe` 始终带有效 Cookie，并顺带承担激活——容器刚启动、还没有任何请求握过手时探测照样成立。
- **留给第 8 层的风险，尚未实测**：所有用户容器与网关同处 `DOCKER_NETWORK` 这一个用户定义网桥。同一网桥内容器互通通常不经过 `DOCKER-USER` 链，`deploy/firewall/docker-user-egress.sh` 的出站白名单可能管不到「用户容器 → 另一个用户容器」这条路径 `[待实测：同网段用户容器能否直连彼此的 3080 并读到会话]`。若成立，用户 A 的容器（里面跑着用户与智能体的任意代码）可以访问用户 B 已激活的 DSH，这与 [[ADR-003-容器即边界与零改源码审批]] 的隔离假设直接冲突。候选方向（每用户独立网络、关闭网桥 ICC、只经网关回环端口访问）均为待评估项，**未拍板**，必须在目标 Ubuntu 宿主机上实测后定案。

## 解法与防复发
- 升级 DSH 版本前，除跑通 [[00-编码前十项实测清单]] 外，还要让上述真机测试继续通过：若上游改为严格校验 Cookie，探测不受影响（始终带 Cookie）；若关闭「无 Cookie 放行」，代理通道不受影响（始终注入 Cookie）。
- 第 8 层做任何网络暴露决策时，不得以「有 Cookie 才能访问」为前提。
- 日志与视图不呈现 Cookie、启动令牌：`SessionProbe` 与 `HandshakeManager` 的异常信息里只有原因类型，没有凭证。

## 关联
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[PIT-001-上游已知高危暗坑汇总]]
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[07-08-回收治理与离线交付层]]
