---
type: pitfall
layer: 04-runtime
affects: [04-runtime, 10-companion]
severity: low
status: active
error_sig: ['expected "FEEDBACK_ONLY" | "DISABLED" but got "OFF"', '1 entry did not activate', session-telemetry-otel, ValidationError]
sources:
  - docs/wiki/pitfalls/PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移.md#1
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.5
tags: [pitfall, troubleshooting, dsh, telemetry, docker]
code_paths:
  - docker/dsh/Dockerfile
  - gateway/app/config.py
  - gateway/app/runtime/docker_backend.py
  - scripts/verify_dsh_contract.py
updated: 2026-12-06
---

# PIT-013：镜像默认的 `DSH_TELEMETRY_MODE=OFF` 不在 DSH 枚举内

> 改 `docker/dsh/Dockerfile` 的环境变量，或改启动容器时的环境变量注入前必读。2026-12-05 第 4 层真机联调发现，发现记录在 [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]。

## 现象与复现条件
- 容器一启动，日志即出现 `dsh: warning: 1 entry did not activate` 与 `ValidationError: invalid config: $.mode expected "FEEDBACK_ONLY" | "DISABLED" but got "OFF"`，来源是 `#session-telemetry-otel`。Web 服务照常就绪，所以第 0 步只探 `/favicon.svg` 的验证没有发现。

## 根因定位（2026-12-05 实测）
- 环境：Docker Engine `29.8.2`（Docker Desktop，WSL2 内核 `6.18.58.1-microsoft-standard-WSL2`），docker-py `7.2.0`，镜像 `openharness-dsh:dsh-v0.2.2-rc.5` `[实测值]`。
- `docker/dsh/Dockerfile` 写的是 `ENV DSH_TELEMETRY_MODE=OFF`，而 DSH v0.2.2-rc.5 的 telemetry 插件只接受 `FEEDBACK_ONLY` / `DISABLED`。
- 实测：`OFF` 产生 2 条报错；`DISABLED`、`FEEDBACK_ONLY`、不设置均为干净日志，就绪耗时都约 `1.9` 秒，没有差别 `[实测值]`。

## 修复与防复发
- 调度层启动容器时显式注入 `DSH_TELEMETRY_MODE`（配置项 `CONTAINER_TELEMETRY_MODE`，默认 `DISABLED`），不再依赖镜像默认值；真机测试断言日志不含 `ValidationError`。复验：在 `gateway/` 下执行 `OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py -s`。
- 遗留：Dockerfile 属第 8 层制品（现三期模块 B），建议改为 `DISABLED` 后重建镜像并重跑 `scripts/verify_dsh_contract.py`。该脚本的 `default_env_boot_ok` 只判断是否就绪、不判断日志是否干净，容易再次漏掉。

## 关联笔记
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[DSH协议与代理契约]]
- [[04-06-调度代理与Nginx接入层]]
