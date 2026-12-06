---
type: pitfall
layer: 04-runtime
affects: [04-runtime, 09-base-v2, 10-companion, 13-ops-template]
severity: medium
status: active
error_sig: [convert_volume_binds, Container.attrs, 'GET /version', containers.run, remove=True]
sources:
  - docs/wiki/pitfalls/PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移.md#6
  - docs/raw/openWebHarness-v1.md#4.1
tags: [pitfall, troubleshooting, docker-py]
code_paths:
  - gateway/app/runtime/docker_backend.py
  - gateway/app/runtime/docker_probe.py
updated: 2026-12-06
---

# PIT-018：docker-py `7.2.0` 的四个易错点

> 新写任何直接调用 docker-py 的代码前必读。2026-12-05 第 4 层真机联调确认，发现记录在 [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]。

## 1. `volumes` 字典以宿主侧为键
- 写法是 `{宿主源: {"bind": 容器目标, "mode": "ro"}}`，与其文档字符串的描述相反，以已装源码 `convert_volume_binds` 为准。键值写反不会报错，只会挂错位置。

## 2. `Container.attrs` 是缓存
- 任何 `await` 之后都要重新 `containers.get()`，否则读到旧状态（`docker stop` 之后立刻读 `status` 仍是 `running`）。

## 3. 每次构造客户端都会请求 `GET /version`
- `DockerClient(version=None)` 在构造时协商版本。经 `tecnativa/docker-socket-proxy`（契约锁定的最小开关集，未显式设 `VERSION=1`）实测放行，协商得 API `1.56`，约 `7 ms`；卷、建/启/查/日志/按标签筛选列表/停/删全部放行，`exec` 仍被 `403` 拦截 `[实测值]`。

## 4. `containers.run(remove=True)` 可能返回 `None`
- 拿输出要用 `create` → `start` → `wait` → `logs` → `remove`。

## 关联笔记
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[单Worker防阻塞与背压铁律]]
- [[PIT-012-EXEC拦截点在exec-start]]
- [[04-06-调度代理与Nginx接入层]]
