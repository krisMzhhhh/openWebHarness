---
type: contract
layer: cross-cutting
status: active
sources:
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.2
  - docs/raw/openWebHarness-v1.md#4.3
  - docs/raw/openWebHarness-v1.md#4.5
  - docs/raw/openWebHarness-v1.md#4.6
tags: [contract, python, uvloop, to_thread, backpressure, upload-limit]
code_paths:
  - gateway/app/config.py
  - gateway/app/runtime/docker_probe.py
  - gateway/app/auth/local_db.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/proxy/http_proxy.py
  - gateway/app/proxy/ws_proxy.py
  - deploy/nginx/dsh-portal.conf
updated: 2026-12-05
---

# 单 Worker 防阻塞与背压铁律

> 本项目采用 Python 3.12 + `uvloop` 单 Worker 异步网关（性能依据见 [[ADR-001-技术栈选Python与Nginx必选]]）。真正的性能风险不在转发吞吐，而在**事件循环阻塞**与**慢客户端背压失控**。

## 1. 事件循环零阻塞铁律（`asyncio.to_thread`）
- **Docker SDK 全量进线程池**：`docker-py` 为同步阻塞库，所有 `containers.run/get/list/start/stop/remove/logs` 与 `volumes.create` 调用**必须全部封装在 `asyncio.to_thread()` 中**，并配默认上限 `4` `[规划配置值]` 的并发信号量防压垮磁盘 I/O。
- **密码哈希进线程池**：`argon2id`（`argon2-cffi` Python 3.12 预编译 wheel 实测可用，单次约 `60.6 ms` `[实测值]`）与标准库零依赖 `scrypt`（单次约 `112.9 ms` `[实测值]`）均为 CPU 密集型计算，登录校验必须通过 `asyncio.to_thread()` 执行，严禁在主事件循环直接计算。
- **超时只停止等待，不回收线程**：`asyncio.wait_for` / `asyncio.timeout` 到期后，已进线程池的阻塞调用仍会跑完。每个阻塞调用必须自带短超时，并限制同时在途的数量，否则挂死的依赖会占满默认线程池（上限 `min(32, CPU+4)` `[上游默认配置]`）、拖慢密码哈希与 Docker 操作。实测（Docker 挂死、`40` 个并发 `/readyz`、docker-py `7.2.0`，2026-12-05，Windows）：修复前 `32` 个工作线程全部被占住，空 `to_thread` 饿死超过 `3 s`；修复后仅占 `1` 个线程且约 `1 s` 后结束，空 `to_thread` 即时返回 `[实测值]`。现有实现见 `gateway/app/runtime/docker_probe.py`（调用超时 + 共享在途探针）。
- **槽位跟随线程而非调用方**：等待 Docker 调用的请求被取消时，并发槽位必须等线程真正返回才释放，否则被取消的调用会提前放出槽位，挂死的调用继续堆积线程。实现为被 `shield` 的有界任务（`gateway/app/runtime/docker_backend.py` 的 `_bounded`）：每次调用单独开客户端并自带超时，同时在途的 docker-py 调用不超过 `docker_concurrency`。docker-py `7.2.0` 经 `docker-socket-proxy` 最小开关集实测可用（协商 API `1.56`，`exec` 仍被 `403` 拦截）`[实测值]`（2026-12-05，Windows）。
- **探针共用一个截止时间**：`/readyz` 的 DB / Docker 检查并发执行，共用 `readyz_timeout_seconds` 一份预算；逐项串行会让最坏耗时变成“项数 × 超时”（修复前实测 `4.02 s` `[实测值]`，2026-12-05，Windows）。
- **单 Worker 状态一致**：一期固定 `1` 个 Uvicorn Worker，避免多进程下内存级活跃时钟、并发创建锁与握手缓存分裂；同时通过 `StateStore` 抽象为二期多副本/Redis 留口。

## 2. 上传请求体三层上限对齐（防误报 413）
- 上游示例网关默认 `MAX_BODY_MB=32` `[上游锁定值]`，而 DSH 默认上限为 `300 MiB` `[上游官方上限]`。
- **必须三层对齐**：Nginx `client_max_body_size 300m` → 网关 `.env` / `config.py` 中 `MAX_BODY_MB=300` → DSH 上限 `300 MiB`。否则大上传会被网关先于 Nginx 截断返回 `413`（见 [[PIT-001-上游已知高危暗坑汇总]]）。

## 3. WebSocket 与流式响应背压规范
- **有界限制**：WS 单帧上限 `16 MiB` `[上游默认上限]`；单用户并发在途请求上限 `32` `[上游默认上限]`（超限 HTTP 返 `503 + Retry-After`，WS 关闭 `1011`）。
- **断连即时清理**：WS 双向转发用 `asyncio.wait(..., return_when=FIRST_COMPLETED)`，任一端断开立刻取消对端任务并关闭上游连接。
- **无 `await` 原子释放槽位**：`finally` 块中扣减 `in_flight` 计数器必须为纯内存同步操作（不 `await` 锁），防止 `CancelledError` 中断导致槽位永久泄漏、容器永远无法被回收。
- **客户端静默断连**：读请求体阶段客户端断开返回 `499`，不刷错误堆栈；关闭 Uvicorn 访问日志（`--no-access-log` `[上游实践]`）。

## 关联笔记
- [[DSH协议与代理契约]]
- [[ADR-001-技术栈选Python与Nginx必选]]
- [[04-06-调度代理与Nginx接入层]]
- [[07-08-回收治理与离线交付层]]
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
