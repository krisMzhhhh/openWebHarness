---
type: pitfall
layer: 04-runtime
affects: [04-runtime, 05-proxy, 10-companion]
severity: high
status: active
error_sig: [403 Forbidden, /api/remote.mux, DSH_TRUSTED_HOSTS, --trusted-host, CIDR]
sources:
  - docs/wiki/pitfalls/PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移.md#2
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.5
tags: [pitfall, troubleshooting, dsh, trusted-host, docker-network]
code_paths:
  - docker/dsh/entrypoint.sh
  - gateway/app/runtime/docker_backend.py
  - gateway/app/runtime/token_extractor.py
updated: 2026-12-09
---

# PIT-014：网关按容器名拨号时 DSH 不信任自己的容器名，`DSH_TRUSTED_HOSTS` 也不支持 CIDR

> 改容器网络、拨号地址或 `DSH_TRUSTED_HOSTS` 前必读。网关只按容器名拨号（2026-12-09 起唯一的网络方式，见 [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]），二期的内部回调端点（伴侣、计量）都建立在这上面。

## 现象与复现条件
- 容器不发布端口、网关按容器名拨号时，握手能拿到 `dsh-auth-*` Cookie，但 `/api/*` 与 WebSocket `/api/remote.mux` 一律 `403 Forbidden`。

## 实测矩阵（2026-12-05，同网络内发裸请求，带 Cookie、不带 `Origin`）`[实测值]`
| `DSH_TRUSTED_HOSTS` | 拨号 `Host` | `GET /api/remote.mux` |
| :--- | :--- | :--- |
| `portal.local` | 容器名 `dsh-user-<uid>:3080` | `403` |
| `portal.local` | 容器 IP | `101` |
| `portal.local,dsh-user-<uid>` | 容器名 `dsh-user-<uid>:3080` | `101` |
| `portal.local,dsh-user-<uid>` | 容器 IP | `101` |

## 根因定位
- DSH 自动信任自身监听 IP（`entrypoint.sh` 另加 `localhost` / `127.0.0.1`），但容器名只有写进 `--trusted-host` 才被信任。
- `DSH_TRUSTED_HOSTS` **不支持 CIDR**：传 `172.18.0.0/16` 会让 DSH 启动即崩溃、日志没有 launch 行 `[实测值]`。

## 修复与防复发
- `DockerBackend` 把容器名追加进 `DSH_TRUSTED_HOSTS`，并按容器名拨号——容器 IP 每次重启都会变，不能当拨号地址。
- 复验入口：在 `gateway/` 下执行 `OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py -s`。

## 关联笔记
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[PIT-015-握手端点不受Host约束]]
- [[PIT-005-DSH的页面与API每次都要Cookie]]
- [[DSH协议与代理契约]]
- [[04-06-调度代理与Nginx接入层]]
