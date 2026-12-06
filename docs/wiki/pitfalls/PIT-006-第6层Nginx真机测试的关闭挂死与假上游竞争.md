---
type: pitfall
layer: 06-nginx
status: active
error_sig:
  - wait_closed
  - _call_connection_lost
  - ConnectionResetError
  - WinError 10054
  - serve_task
  - Exception in callback
  - timeout graceful shutdown exceeded
  - upstream unavailable
  - ReadError
tags: [pitfall, windows, asyncio, proactor, uvicorn, shutdown, nginx, sse, keepalive, live-test]
sources:
  - docs/raw/openWebHarness-v1.md#4.6
code_paths:
  - gateway/tests/test_layer6_nginx_live.py
  - gateway/app/main.py
  - gateway/app/proxy/http_proxy.py
  - docker/gateway/Dockerfile
updated: 2026-12-06
---

# PIT-006：第 6 层 Nginx 真机测试的两个时序坑（Windows 关闭挂死、假上游 keep-alive 竞争）

> 2026-12-06 在 `gb/06` 做第 7 层验证时，`tests/test_layer6_nginx_live.py` 重复运行约每 3 次挂起 1 次。两个坑都在测试与平台层，**与第 7 层代码无关**：挂起发生在应用的 lifespan 关闭之前，第 7 层的清理代码根本还没开始执行。环境：Windows，Python `3.12.16`，uvicorn `0.55.0`，`ProactorEventLoop`，Docker `29.8.2`，`nginx:1.27-alpine` `[实测值]`。

## 坑 1：对端「FIN 紧跟 RST」会让 uvicorn 关闭挂死
### 现象
- pytest 永不结束；Nginx 容器已删除，`dsh-user-l6live-a` 还在运行。修复前 15 次运行中 9 次挂起 `[实测值]`。
- 挂点：测试停在 `await serve_task`，调用链是 uvicorn `Server.serve → shutdown → _wait_tasks_to_complete → asyncio.Server.wait_closed()`。此时 uvicorn 自己的计数是连接 `0`、任务 `0`，日志里只有一行 `asyncio ERROR Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)`，很容易被当成噪声。

### 根因（2026-12-06 实测）
1. 触发点在测试中段的「SSE 洪峰强断」，不是收尾顺序。客户端断开后 Nginx 关闭它到网关的上游连接：先发 `FIN`，紧跟 `RST`（关闭时接收缓冲里还有没读的 SSE 数据，Linux 内核因此发 `RST`）。挂起现场的调用轨迹显示，出事的连接就是 `/u/l6live-b/flood-sse`，比 uvicorn 开始关闭早约 `140` 毫秒 `[实测值]`。
2. 网关侧收到 `FIN` → uvicorn 的 `eof_received` 返回 `None` → transport `close()`，取消挂起的读，并排一个回调 `_call_connection_lost(None)` 到下一轮事件循环。此时 `RST` 已经到了。
3. 回调里 `self._sock.shutdown(socket.SHUT_RDWR)` 抛 `ConnectionResetError: [WinError 10054]`。这一句在 `finally` 块里，排在 `protocol.connection_lost()` 之后、`server._detach()` 之前：异常只被事件循环记一条 ERROR，`_detach()` 被跳过，`asyncio.Server._active_count` 永远是 `1`。
4. `asyncio.Server.wait_closed()`（3.12.1 起）要等「监听已关且所有连接都已 `_detach()`」，于是永不返回。uvicorn 的 `timeout_graceful_shutdown` 默认没有上限；lifespan 关闭排在它之后，所以应用的清理代码也不会执行。

### 影响面
- 只在 Windows 上观察到：`shutdown()` 对已复位的连接报错是 Winsock 行为 `[实测值]`。Linux / uvloop 用的是另一套 transport，是否会触发 `[待实测]`。
- Windows 本地调试同样会中招：`uv run uvicorn ...` 在 win32 上默认用 `ProactorEventLoop`。浏览器在 SSE 流期间关闭页面，之后 `Ctrl+C` 就会挂死。
- 生产部署有一个独立的隐患：uvicorn 默认没有优雅关闭上限，任何没收尾的连接或 ASGI 任务都会让 `docker stop` 一直等到宽限期后被 `SIGKILL`，lifespan 的清理（停回收器、关运行时）不会执行。

### 解法与防复发（已在 `gb/06` 落地）
- 测试里 `uvicorn.Config(..., timeout_graceful_shutdown=5)`：命中时 uvicorn 记一条 `timeout graceful shutdown exceeded`，等满 5 秒后照常走完 lifespan 关闭，测试通过。只加这一项时 12 次运行 11 次通过，其中 2 次命中该坑、耗时从 8 秒变成 13 秒 `[实测值]`；唯一失败是下面的坑 2。两项都修之后 15 次运行全部通过，其中 8 次命中该坑、耗时 13~14 秒 `[实测值]`。
- `await serve_task` 一律包 `asyncio.timeout(30)`：真机测试里的关闭等待必须有界，挂死要变成失败而不是卡住整轮。
- Windows 本地调试加 `--timeout-graceful-shutdown 5`。
- **留给第 8 层**：`docker/gateway/Dockerfile` 已于 2026-12-06 补齐 `--timeout-graceful-shutdown 10`，`deploy/docker-compose.dev.yml` 已加 `stop_grace_period: 20s`；第 8 层生产编排 `deploy/docker-compose.lan.yml` 须保持同样配比，并在目标 Linux 宿主机复验 `[待实测]`。

## 坑 2：握手后立刻断开的假上游会让下一个请求偶发 502
- **现象**：35 MiB 上传偶发 `502`，10 次运行里 2 次 `[实测值]`。
- **根因**：测试里的假上游 `_StreamUpstream` 对握手请求回 `303` 后立刻 `writer.close()`，却没有声明 `Connection: close`。网关的 httpx 连接池把这条连接当成空闲的 keep-alive 连接，紧接着的上传请求复用了它，得到 `httpx.ReadError`。`http_proxy.py` 的 `_send_upstream` 把它映射成 `502 {"detail": "upstream unavailable"}`，而这个分支不写日志，只能靠追踪 `httpx.AsyncClient.send` 看到 `[实测值]`。httpcore 只在分配请求时检查空闲连接是否已被对端关闭，`FIN` 还没到就检查不出来。
- **修法**：假上游的每个响应都带 `Connection: close`（它们本来都会紧跟着关闭）。真实上游不会这样：DSH `dsh-v0.2.2-rc.5` 的握手响应头是 `connection: keep-alive`、`keep-alive: timeout=5`，80 轮「握手后立即发下一个请求」0 次失败 `[实测值]`（2026-12-06）。修后 15 次运行里再没有出现 httpx 异常 `[实测值]`。
- **写假上游的规则**：关连接就要声明 `Connection: close`，否则测到的是连接池竞争而不是网关逻辑。
- **产品侧遗留（已修复）**：DSH 空闲 `5` 秒后关闭连接 `[实测值]`，而 `httpx.Limits()` 默认 `keepalive_expiry` 同为 `5.0` 秒 `[实测值]`，两者刚好重合存在竞争窗口。已在 `gb/06` 将 `gateway/app/main.py` 默认代理客户端的 `keepalive_expiry` 设为 `3.0` 秒（严格小于 DSH 的 5 秒），并在 `gateway/app/proxy/http_proxy.py` 的 `_send_upstream` `502` 分支补了脱敏 `WARNING` 日志（只记 `user_id`、`method` 与异常类型名，不记 URL 或异常文本）；2026-12-06 进一步在 `_send_upstream` 对幂等方法（`GET` / `HEAD` / `OPTIONS` 且请求体为 `bytes`）在 `RemoteProtocolError` / `ReadError` / `WriteError` 时自动重试一次新连接（`POST` 等写方法不重试），由 `test_idempotent_get_retries_once_on_stale_pool_connection_but_post_does_not` 验证通过 `[实测值]`。

## 关联
- [[04-06-调度代理与Nginx接入层]]
- [[单Worker防阻塞与背压铁律]]
- [[DSH协议与代理契约]]
- [[07-08-回收治理与离线交付层]]
- [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]]
- [[PIT-001-上游已知高危暗坑汇总]]
