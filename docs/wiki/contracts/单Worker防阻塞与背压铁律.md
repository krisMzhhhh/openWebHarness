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
  - gateway/app/runtime/activity.py
  - gateway/app/runtime/reaper.py
  - gateway/app/routes/portal.py
  - gateway/app/proxy/http_proxy.py
  - gateway/app/proxy/ws_proxy.py
  - deploy/nginx/dsh-portal.conf
updated: 2026-12-11
---

# 单 Worker 防阻塞与背压铁律

> 本项目采用 Python 3.12 + `uvloop` 单 Worker 异步网关（性能依据见 [[ADR-001-技术栈选Python与Nginx必选]]）。真正的性能风险不在转发吞吐，而在**事件循环阻塞**与**慢客户端背压失控**。

## 1. 事件循环零阻塞铁律（`asyncio.to_thread`）
- **Docker SDK 全量进线程池**：`docker-py` 为同步阻塞库，所有 `containers.run/get/list/start/stop/remove/logs` 与 `volumes.create` 调用**必须全部封装在 `asyncio.to_thread()` 中**，并配默认上限 `4` `[规划配置值]` 的并发信号量防压垮磁盘 I/O。
- **密码哈希进线程池**：`argon2id`（`argon2-cffi` Python 3.12 预编译 wheel 实测可用，单次约 `60.6 ms` `[实测值]`）与标准库零依赖 `scrypt`（单次约 `112.9 ms` `[实测值]`）均为 CPU 密集型计算，登录校验必须通过 `asyncio.to_thread()` 执行，严禁在主事件循环直接计算。
- **超时只停止等待，不回收线程**：`asyncio.wait_for` / `asyncio.timeout` 到期后，已进线程池的阻塞调用仍会跑完。每个阻塞调用必须自带短超时，并限制同时在途的数量，否则挂死的依赖会占满默认线程池（上限 `min(32, CPU+4)` `[上游锁定值]`）、拖慢密码哈希与 Docker 操作。实测（Docker 挂死、`40` 个并发 `/readyz`、docker-py `7.2.0`，2026-12-05，Windows）：修复前 `32` 个工作线程全部被占住，空 `to_thread` 饿死超过 `3 s`；修复后仅占 `1` 个线程且约 `1 s` 后结束，空 `to_thread` 即时返回 `[实测值]`。现有实现见 `gateway/app/runtime/docker_probe.py`（调用超时 + 共享在途探针）。
- **槽位跟随线程而非调用方**：等待 Docker 调用的请求被取消时，并发槽位必须等线程真正返回才释放，否则被取消的调用会提前放出槽位，挂死的调用继续堆积线程。实现为被 `shield` 的有界任务（`gateway/app/runtime/docker_backend.py` 的 `_bounded`）：每次调用单独开客户端并自带超时，同时在途的 docker-py 调用不超过 `docker_concurrency`。docker-py `7.2.0` 经 `docker-socket-proxy` 最小开关集实测可用（协商 API `1.56`，`exec` 仍被 `403` 拦截）`[实测值]`（2026-12-05，Windows）。
- **探针共用一个截止时间**：`/readyz` 的 DB / Docker 检查并发执行，共用 `readyz_timeout_seconds` 一份预算；逐项串行会让最坏耗时变成“项数 × 超时”（修复前实测 `4.02 s` `[实测值]`，2026-12-05，Windows）。
- **单 Worker 状态一致**：一期固定 `1` 个 Uvicorn Worker，避免多进程下内存级活跃时钟、并发创建锁与握手缓存分裂；同时通过 `StateStore` 抽象为多副本/Redis 留口（三期模块 F）。

## 2. 上传请求体三层上限对齐（防误报 413）
- 上游示例网关默认 `MAX_BODY_MB=32` `[上游锁定值]`，而 DSH 默认上限为 `300 MiB` `[上游锁定值]`。
- **必须三层对齐**：Nginx `client_max_body_size 300m` → 网关 `MAX_BODY_MB=300`（`deploy/docker-compose.dev.yml` 写死，见 [[ADR-007-配置只留deploy的env一份并由Compose整体交给网关]]）→ DSH 上限 `300 MiB`。否则大上传会被网关先于 Nginx 截断返回 `413`（见 [[PIT-001-上游已知高危暗坑汇总]]）。

## 3. WebSocket 与流式响应背压规范
- **有界限制**：WS 单帧上限 `16 MiB` `[上游锁定值]`；单用户并发在途槽位上限 `32` `[上游锁定值]`（由阻塞请求 `active_requests` 与常驻长连接 `open_streams` 共用总上限，超限 HTTP 返 `503 + Retry-After`，WS 关闭 `1011`）。
- **断连即时清理**：WS 双向转发用 `asyncio.wait(..., return_when=FIRST_COMPLETED)`，任一端断开立刻取消对端任务并关闭上游连接。
- **无 `await` 原子释放槽位**：`finally` 块中扣减 `active_requests` / `open_streams` 计数器必须为纯内存同步操作（不 `await` 锁），防止 `CancelledError` 中断导致槽位永久泄漏、容器永远无法被回收；SSE 响应返回前与 WS `accept()` 后须无 `await` 原地调用 `convert_to_stream` 转换槽位归属。
- **客户端静默断连**：读请求体阶段客户端断开返回 `499`，不刷错误堆栈；关闭 Uvicorn 访问日志（`--no-access-log` `[规划配置值]`）。
- **关闭等待必须有界**：uvicorn 默认没有优雅关闭上限，没收尾的连接会让关闭一直等下去，应用的 lifespan 清理排在它后面、不会执行。Windows 上对端「`FIN` 紧跟 `RST`」时，标准库在关闭回调里抛 `ConnectionResetError` 并漏掉一次连接分离，`wait_closed()` 永不返回 `[实测值]`（2026-12-06，见 [[PIT-019-uvicorn关闭挂死]]）。离线测试里的 `await serve_task` 必须包 `asyncio.timeout(...)`；`docker/gateway/Dockerfile` 已配 `--timeout-graceful-shutdown 15`、`deploy/docker-compose.dev.yml` 已配 `stop_grace_period: 20s` `[规划配置值]`（本机容器化排水已实测 `[实测值]`，目标 Linux 宿主机复验仍 `[待实测]`）。

## 4. 活跃时钟与后台回收（第 7 层）
- **打点即活跃**：HTTP 每个响应块、SSE 真实数据块、WS 双向每条消息都会 `StateStore.touch`（SSE 仅保活注释帧 `: keepalive\n\n` 与 WS 协议层 `ping/pong` 不刷新活跃时间）。**冷启动与用户重启在持有在途槽位之前先打点**：`ensure_user_endpoint` 在创建启动任务之前，`/api/me/container/restart` 在 `stop` 之前。启动阶段还没有槽位，不打点的话回收器会把「正在被唤醒」的容器当成空闲。
- **长连接与阻塞请求分账**：已建连的 WS 与 SSE 长连接转为 `open_streams`，与阻塞请求 `active_requests` 共用单用户并发上限，但不算「在途」：只有 `active_requests > 0` 会让 `Reaper` 跳过本轮休眠、让满载 LRU 跳过该容器，闲置长连接两处都不拦。
- **重连不唤醒**：`/u/<user>/` 下的 WS 一律只查 `get_ready_endpoint`，`GET` 且 `Accept` 只有 `text/event-stream` 的请求同样只查就绪端点；容器不在运行或未就绪时直接答 `503`，不触发启动。页面会一直重连（见 [[DSH协议与代理契约]] §5），重连若能唤醒，休眠就守不住。代价是回到已休眠的标签页后，只能靠普通请求或重新加载页面唤醒；页面能否自行恢复 `[待实测]`。
- **探测后复核**：`session/list` 返回之后再校验一次「活跃时间没变，且 `active_requests` 为 0」。探测最长 `5` 秒 `[规划配置值]`，这期间到达的请求会让结论作废。
- **停止期间就绪门控**：`DockerBackend.stop` 进行中，`get_ready_endpoint` 直接返回未就绪，不查引擎。此时到达的普通 HTTP 请求转入启动路径，按用户锁排在这次停止之后，而不是被代理进一个即将退出的容器；WS 与 SSE 请求按「重连不唤醒」直接答未就绪。
- **同一把时钟**：`ActivityTracker.now()` 必须与 `StateStore` 打点用的时钟同源，生产环境都是 UTC 当前时间。通过 `create_app(activity=...)` 注入时尤其要注意，否则空闲时长会算错。
- **后台循环可见性**：`Reaper.run` 自身崩溃时以 ERROR 记录，并在只读视图的 `reaper.error` 里显示异常类型名，不会静默退出。巡检、对账、审计裁剪各自吞掉自身异常，一次失败不结束循环。日志里 `BackendError` 带消息，其余异常只记类型名。
- **单 Worker 约束不变**：活跃时钟、在途槽位、握手缓存都是进程内状态。网关重启后由 `Reaper.reconcile()` 把存量运行中的容器以「重启时刻」为起点纳入时钟，给足一个完整的空闲窗口，而不是凭空判断。给多副本留口子的仍是 `StateStore` 抽象。

## 关联笔记
- [[DSH协议与代理契约]]
- [[ADR-001-技术栈选Python与Nginx必选]]
- [[04-06-调度代理与Nginx接入层]]
- [[07-08-回收治理与离线交付层]]
- [[PIT-018-docker-py易错点]]
- [[PIT-019-uvicorn关闭挂死]]
- [[PIT-020-假上游keep-alive竞争]]
