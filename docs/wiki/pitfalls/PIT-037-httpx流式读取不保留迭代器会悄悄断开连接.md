---
type: pitfall
layer: 11-metering
affects: [11-metering, 05-proxy]
severity: low
status: active
error_sig: [HTTP connection lost, http.disconnect, aiter_bytes, Shutting down]
sources:
  - gateway/tests/test_layer11_llm_proxy.py
tags: [pitfall, troubleshooting, test, httpx, sse, uvicorn]
code_paths:
  - gateway/tests/test_layer11_llm_proxy.py
updated: 2026-12-09
---

# PIT-037：`httpx` 流式读取不保留迭代器引用，连接会被悄悄关掉，服务端看到的是「客户端断开」

> 用真 uvicorn 加 `httpx` 写「客户端保持连接」的流式用例之前必读（第 11 层排水用例、第 5 层代理清理用例）。

## 现象与复现条件
- 要测的是「客户端连着不动，等排水窗口到期由服务端取消」：读完第一个分块后，服务端立刻记 `HTTP connection lost` 并收到 `http.disconnect`，流在 `0.2` 秒内就结束了，`1` 秒的排水窗口根本没等到，用例里的耗时断言先失败 `[实测值]`（2026-12-09，Windows，`httpx 0.29.0`、`starlette 1.10.0`、`uvicorn 0.55.0`）。
- 复现条件：`await anext(resp.aiter_bytes())` 直接写在表达式里，没有把 `aiter_bytes()` 返回的迭代器存进变量。

## 根因定位
- `aiter_bytes()` 是异步生成器。不存引用，`anext()` 返回后它的引用计数就归零，asyncio 的异步生成器终结钩子随即对它 `aclose()`，`GeneratorExit` 落在 `yield` 上，把底层响应流连同连接一起关掉。httpcore 的跟踪日志里对应 `receive_response_body.failed exception=GeneratorExit()` 紧跟 `response_closed.complete` `[实测值]`。
- 服务端分不清这和真实断连：uvicorn 的 `connection_lost` 唤醒 `receive()`，Starlette 收到 `http.disconnect` 后取消响应任务。
- 读完一块后本来就要退出 `async with client.stream(...)` 的写法不受影响（`test_proxy.py`、`test_layer6_nginx_live.py` 里的用法都是这样），因为连接随后也会关。

## 修复与防复发
- 把迭代器存进变量并保持到用例结束：`chunks = resp.aiter_bytes()`，再 `await anext(chunks)`。
- 排查时把用例里的 uvicorn 临时调成 `log_level="trace"`：`HTTP connection lost` 出现在 `Shutting down` 之前，就是客户端先断的，不是排水到期。
- 防复发：断言「等满了排水窗口」的用例要带耗时下限（如不短于 `timeout_graceful_shutdown`），连接被悄悄关掉时会先在这里暴露，而不是让后面的断言空转通过。

## 关联笔记
- [[11-内置LLM计量与配额治理层]]
- [[PIT-019-uvicorn关闭挂死]]
- [[PIT-020-假上游keep-alive竞争]]
