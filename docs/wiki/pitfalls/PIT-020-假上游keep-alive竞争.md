---
type: pitfall
layer: 06-nginx
affects: [05-proxy, 06-nginx, 11-metering]
severity: medium
status: active
error_sig: [502, upstream unavailable, ReadError, RemoteProtocolError, keepalive_expiry, 'Connection: close']
sources:
  - docs/wiki/pitfalls/PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争.md#坑-2
  - docs/raw/openWebHarness-v1.md#4.6
tags: [pitfall, troubleshooting, httpx, keepalive, live-test]
code_paths:
  - gateway/tests/test_layer6_nginx_live.py
  - gateway/app/main.py
  - gateway/app/proxy/http_proxy.py
updated: 2026-12-10
---

# PIT-020：握手后立刻断开的假上游，会让下一个请求偶发 `502`

> 写假上游、改网关到上游的连接池设置前必读。2026-12-06 发现，发现记录在 [[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]]。

## 现象与复现条件
- 35 MiB 上传偶发 `502`，10 次运行里 2 次 `[实测值]`（2026-12-06）。

## 根因定位（2026-12-06 实测）
- 测试里的假上游 `_StreamUpstream` 对握手请求回 `303` 后立刻 `writer.close()`，却没有声明 `Connection: close`。网关的 httpx 连接池把这条连接当成空闲的 keep-alive 连接，紧接着的上传请求复用了它，得到 `httpx.ReadError`。
- `http_proxy.py` 的 `_send_upstream` 把它映射成 `502 {"detail": "upstream unavailable"}`，而这个分支不写日志，只能靠追踪 `httpx.AsyncClient.send` 看到 `[实测值]`。
- httpcore 只在分配请求时检查空闲连接是否已被对端关闭，`FIN` 还没到就检查不出来。

## 修复与防复发
- 假上游的每个响应都带 `Connection: close`（它们本来都会紧跟着关闭）。真实上游不会这样：DSH `dsh-v0.2.2-rc.5` 的握手响应头是 `connection: keep-alive`、`keep-alive: timeout=5`，80 轮「握手后立即发下一个请求」0 次失败 `[实测值]`。修后 15 次运行里再没有出现 httpx 异常 `[实测值]`。
- 写假上游的规则：关连接就要声明 `Connection: close`，否则测到的是连接池竞争而不是网关逻辑。
- 2026-12-09 起 `test_layer6_nginx_live.py` 的上游换成了同文件里的替身容器脚本，握手 `303` 仍带 `Connection: close`；网关跑在容器里，2026-12-10 实跑通过，`35` MiB 上传没有再出现 `502` `[实测值]`（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。
- 产品侧（已修复）：DSH 空闲 `5` 秒后关闭连接 `[实测值]`，而 `httpx.Limits()` 默认 `keepalive_expiry` 同为 `5.0` 秒 `[实测值]`，两者刚好重合存在竞争窗口。
  - `gateway/app/main.py` 默认代理客户端的 `keepalive_expiry` 设为 `3.0` 秒（严格小于 DSH 的 5 秒）。
  - `gateway/app/proxy/http_proxy.py` 的 `_send_upstream` 在 `502` 分支补了脱敏 `WARNING` 日志（只记 `user_id`、`method` 与异常类型名，不记 URL 或异常文本）。
  - `_send_upstream` 对幂等方法（`GET` / `HEAD` / `OPTIONS` 且请求体为 `bytes`）在 `RemoteProtocolError` / `ReadError` / `WriteError` 时自动重试一次新连接（`POST` 等写方法不重试），由 `test_idempotent_get_retries_once_on_stale_pool_connection_but_post_does_not` 验证通过 `[实测值]`。

## 关联笔记
- [[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]]
- [[PIT-019-uvicorn关闭挂死]]
- [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]]
- [[04-06-调度代理与Nginx接入层]]
