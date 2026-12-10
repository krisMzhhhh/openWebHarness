---
type: pitfall
layer: 06-nginx
affects: [05-proxy, 06-nginx, 07-reaper, 08-offline, 11-metering]
severity: medium
status: active
error_sig: [wait_closed, _call_connection_lost, ConnectionResetError, WinError 10054, serve_task, 'Exception in callback', 'timeout graceful shutdown exceeded']
sources:
  - docs/wiki/pitfalls/PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争.md#坑-1
  - docs/raw/openWebHarness-v1.md#4.6
tags: [pitfall, troubleshooting, windows, asyncio, uvicorn, shutdown]
code_paths:
  - gateway/tests/test_layer6_nginx_live.py
  - gateway/tests/_live_stack.py
  - gateway/app/main.py
  - docker/gateway/Dockerfile
updated: 2026-12-09
---

# PIT-019：Windows 上对端 `FIN` 紧跟 `RST`，会让 uvicorn 关闭挂死

> 写带 uvicorn 的真机测试、改网关的优雅关闭前必读。2026-12-06 做 `tests/test_layer6_nginx_live.py` 时发现（约每 3 次运行挂起 1 次），发现记录在 [[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]]。

## 现象与复现条件
- pytest 永不结束；Nginx 容器已删除，`dsh-user-l6live-a` 还在运行。修复前 15 次运行中 9 次挂起 `[实测值]`。
- 挂点：测试停在 `await serve_task`，调用链是 uvicorn `Server.serve → shutdown → _wait_tasks_to_complete → asyncio.Server.wait_closed()`。此时 uvicorn 自己的计数是连接 `0`、任务 `0`，日志里只有一行 `asyncio ERROR Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)`，很容易被当成噪声。
- 环境：Windows，Python `3.12.16`，uvicorn `0.55.0`，`ProactorEventLoop` `[实测值]`。

## 根因定位（2026-12-06 实测）
1. 触发点在测试中段的「SSE 洪峰强断」，不是收尾顺序。客户端断开后 Nginx 关闭它到网关的上游连接：先发 `FIN`，紧跟 `RST`（关闭时接收缓冲里还有没读的 SSE 数据，Linux 内核因此发 `RST`）。挂起现场的调用轨迹显示，出事的连接就是 `/u/l6live-b/flood-sse`，比 uvicorn 开始关闭早约 `140` 毫秒 `[实测值]`。
2. 网关侧收到 `FIN` → uvicorn 的 `eof_received` 返回 `None` → transport `close()`，取消挂起的读，并排一个回调 `_call_connection_lost(None)` 到下一轮事件循环。此时 `RST` 已经到了。
3. 回调里 `self._sock.shutdown(socket.SHUT_RDWR)` 抛 `ConnectionResetError: [WinError 10054]`。这一句在 `finally` 块里，排在 `protocol.connection_lost()` 之后、`server._detach()` 之前：异常只被事件循环记一条 ERROR，`_detach()` 被跳过，`asyncio.Server._active_count` 永远是 `1`。
4. `asyncio.Server.wait_closed()`（3.12.1 起）要等「监听已关且所有连接都已 `_detach()`」，于是永不返回。uvicorn 的 `timeout_graceful_shutdown` 默认没有上限；lifespan 关闭排在它之后，所以应用的清理代码也不会执行。

## 影响面
- 只在 Windows 上观察到：`shutdown()` 对已复位的连接报错是 Winsock 行为 `[实测值]`。Linux / uvloop 用的是另一套 transport，是否会触发 `[待实测]`。
- Windows 本地调试同样会中招：`uv run uvicorn ...` 在 win32 上默认用 `ProactorEventLoop`。浏览器在 SSE 流期间关闭页面，之后 `Ctrl+C` 就会挂死。
- 生产部署有一个独立的隐患：uvicorn 默认没有优雅关闭上限，任何没收尾的连接或 ASGI 任务都会让 `docker stop` 一直等到宽限期后被 `SIGKILL`，lifespan 的清理（停回收器、关运行时）不会执行。

## 修复与防复发
- 测试里 `uvicorn.Config(..., timeout_graceful_shutdown=5)`：命中时 uvicorn 记一条 `timeout graceful shutdown exceeded`，等满 5 秒后照常走完 lifespan 关闭，测试通过。只加这一项时 12 次运行 11 次通过，其中 2 次命中该坑、耗时从 8 秒变成 13 秒 `[实测值]`；唯一失败是 [[PIT-020-假上游keep-alive竞争]]。两项都修之后 15 次运行全部通过，其中 8 次命中该坑、耗时 13~14 秒 `[实测值]`。
- `await serve_task` 一律包 `asyncio.timeout(30)`：真机测试里的关闭等待必须有界，挂死要变成失败而不是卡住整轮。
- 2026-12-09 起真机用例不再在宿主机上起网关：网关跑在容器里（Linux 加 `uvloop`，启动参数自带 `--timeout-graceful-shutdown`，见 `gateway/tests/_live_stack.py`），上面两条测试写法只对离线用例里直接起 uvicorn 的 `test_proxy.py`、`test_layer11_llm_proxy.py` 和 Windows 本地调试仍然适用（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。
- Windows 本地调试加 `--timeout-graceful-shutdown 5`。
- 生产编排：`docker/gateway/Dockerfile` 已配 `--timeout-graceful-shutdown 15`（第 11 层由 `10` 调至 `15`），`deploy/docker-compose.dev.yml` 已加 `stop_grace_period: 20s`；三期的生产编排 `deploy/docker-compose.lan.yml` 须保持同样配比，并在目标 Linux 宿主机复验 `[待实测]`。

## 关联笔记
- [[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]]
- [[PIT-020-假上游keep-alive竞争]]
- [[单Worker防阻塞与背压铁律]]
- [[04-06-调度代理与Nginx接入层]]
