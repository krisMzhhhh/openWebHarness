---
type: pitfall
layer: 04-runtime
affects: [04-runtime, 05-proxy, 10-companion, 11-metering]
severity: high
status: active
error_sig: [303, dsh-auth, evil.example, launch token, --trusted-host]
sources:
  - docs/wiki/pitfalls/PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移.md#3
  - docs/raw/openWebHarness-v1.md#4.1
tags: [pitfall, troubleshooting, dsh, handshake, trusted-host, security]
code_paths:
  - gateway/app/config.py
  - gateway/app/runtime/docker_backend.py
updated: 2026-12-10
---

# PIT-015：握手端点 `GET /?token=` 不受 Host 白名单约束

> 设计任何让容器端口可达的网络方案前必读。

## 现象与复现条件
- `DSH_TRUSTED_HOSTS=portal.local` 下，用 `Host: evil.example` 请求 `GET /?token=<launch token>` 仍返回 `303` 并下发 `dsh-auth-*` Cookie `[实测值]`（2026-12-05）。

## 根因定位
- `--trusted-host` 保护的是**鉴权后**的路由，不保护 launch token 换 Cookie 这一步。谁能连到端口并拿到 token，谁就能换来会话。

## 修复与防复发
- 容器端口只在容器网络内可达：网关建容器时不发布任何端口。以前 `host_port` 模式靠 `Settings` 强制 `CONTAINER_HOST_BIND` 为回环地址，该模式已于 2026-12-09 删除（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。
- `--trusted-host` 只过 `Host` 这一关：`Host` 不受信任是 `403`；过了这一关，每次请求还要带有效 Cookie，否则 `401`（见 [[PIT-005-DSH的页面与API每次都要Cookie]]）。

## 关联笔记
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[PIT-005-DSH的页面与API每次都要Cookie]]
- [[PIT-014-容器名不被信任与CIDR]]
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
