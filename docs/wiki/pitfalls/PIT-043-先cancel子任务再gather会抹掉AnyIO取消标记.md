---
type: pitfall
layer: 05-proxy
affects: [05-proxy]
severity: low
status: active
error_sig: [concurrent.futures._base.CancelledError, WebSocketTestSession.__exit__, asyncio.gather, return_exceptions]
sources:
  - gateway/app/proxy/ws_proxy.py
tags: [pitfall, troubleshooting, asyncio, anyio, starlette, websocket, test]
code_paths:
  - gateway/app/proxy/ws_proxy.py
  - gateway/app/proxy/http_proxy.py
  - gateway/tests/test_proxy.py
updated: 2026-12-10
---

# PIT-043：ASGI 收尾里先 `task.cancel()` 再 `asyncio.gather`，会抹掉 AnyIO 的取消标记导致 `CancelledError` 逃逸

> 在 FastAPI / Starlette / AnyIO 路由或代理（尤其是 WebSocket / SSE 收尾）里取消并等待后台子任务前必读。

## 现象与复现条件
- `gateway/tests/test_proxy.py` 中使用 `with client.websocket_connect(...)` 的用例在全量离线运行中偶发失败（2026-12-09 观察到 `8` 次全量中失败 `2` 次，2026-12-10 复现 `1` 次）`[实测值]`：退出 `with` 块时 `WebSocketTestSession.__exit__` 抛出 `concurrent.futures._base.CancelledError`，同时假上游报 `ConnectionClosedError: no close frame received or sent`。

## 根因定位（2026-12-10，Python `3.12` + Starlette + AnyIO `4.x`）
- Starlette `WebSocketTestSession.__exit__` 先投递 `websocket.disconnect`，紧接着在主线程立即调用 `portal.call(cs.cancel)` 取消服务端 ASGI 任务。
- AnyIO `4.x` 的 `CancelScope` 通过给 `Task.cancel(msg=...)` 传入 `"Cancelled via cancel scope ..."` 区分「自己的取消」与「外部原生 `Task.cancel()`」，`CancelScope.__exit__` 仅吞掉带该前缀的 `CancelledError`。
- `WsProxy.forward` 收尾时先对未完成的子任务调用了无参 `task.cancel()`（`msg=None`），再执行 `await asyncio.gather(*pending, return_exceptions=True)`。若此时刚好撞上外层 `cs.cancel()`，CPython `Lib/asyncio/tasks.py` 的 `gather._done_callback` 会按最后一个子任务的 `fut._make_cancelled_error()`（`msg=None`）向外层抛出裸 `CancelledError()`，把 AnyIO 的取消消息抹掉，导致 `CancelScope.__exit__` 拒不吞掉异常，最终令 `fut.result()` 抛 `concurrent.futures.CancelledError`。

## 修复与防复发
- `gateway/app/proxy/ws_proxy.py` 与 `http_proxy.py`（2026-12-10 已修）：收尾排空已取消子任务时改用 `await asyncio.wait(remaining)` 并手动消费非取消任务的 `.exception()`。`asyncio.wait` 内部等待普通 `Future`，外层任务被取消时会原样保留 `cancel_message`。

## 关联笔记
- [[单Worker防阻塞与背压铁律]]
- [[04-06-调度代理与Nginx接入层]]
