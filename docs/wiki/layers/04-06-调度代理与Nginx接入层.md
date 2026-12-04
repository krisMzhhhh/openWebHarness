---
type: layer
layer: 05-proxy
status: active
sources:
  - docs/raw/openWebHarness-v1.md#3.4
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.5
  - docs/raw/openWebHarness-v1.md#4.6
  - docs/raw/openWebHarness-v1-dev-order.md#二
tags: [layer, docker, runtime, proxy, websocket, nginx, critical-path]
code_paths:
  - gateway/app/runtime/base.py
  - gateway/app/runtime/token_extractor.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/proxy/handshake.py
  - gateway/app/proxy/http_proxy.py
  - gateway/app/proxy/ws_proxy.py
  - gateway/app/routes/portal.py
  - gateway/app/routes/proxy.py
  - gateway/app/main.py
  - deploy/nginx/dsh-portal.conf
updated: 2026-12-04
---

# 第 4~6 层：运行时调度、高保真代理与 Nginx 接入（核心攻坚）

> 完成第 6 层即跑通**一期首个完整可用闭环**（经 Nginx HTTPS 登录 → 自动起容器 → 100% 原生 DSH 对话与终端可用）。

## 第 4 层：运行时调度层（⭐⭐⭐ 较难 · 约 2.5~3 天 `[预估区间]`）
- **文件**：`gateway/app/runtime/{base.py, token_extractor.py, docker_backend.py}`、`gateway/tests/{test_token_extractor.py, test_docker_backend.py}`（二期留空桩 `k8s_backend.py`）。
- **核心要点**：
  - `base.py` 先定义全异步 `RuntimeBackend` 与 `StateStore` 抽象；
  - `docker_backend.py`：全量 `docker-py` 调用走 `asyncio.to_thread()` + 并发信号量 `4` `[规划配置值]` + 按用户创建锁防重入；单容器硬配额 `2g` / `2` 核 / `256` PIDs `[规划配置值]`；当前测试阶段目标同时在线 `5` 人，`MAX_RUNNING_CONTAINERS` 默认设为 `5` `[规划配置值]`（2026-12-04 实测单容器活跃峰值内存 `623.7 MiB`，`15.5 GiB` 宿主机按 `0.7` 系数上限约 `17` 台 `[实测值]`，详见 [[capacity_and_security]]）；容器打标 `managed-by=openharness`；探活走 `GET /favicon.svg`；支持 `host_port`（Windows 开发）与 `docker_network`（Ubuntu 生产）双模式；
  - `token_extractor.py`：纯函数扫描尾部 `2000` 行日志 `[上游默认配置]` 取最后一条 `?token=`。

## 第 5 层：高保真前缀透明代理层（⭐⭐⭐⭐ 高难攻坚 · 约 3.5~4 天 `[预估区间]`）
- **文件**：`gateway/app/proxy/{handshake.py, http_proxy.py, ws_proxy.py}`、`gateway/app/routes/{portal.py, proxy.py}`、`gateway/app/templates/{launching.html, error.html}`、`gateway/tests/test_proxy.py`。
- **解耦边界**：只调 `AuthProvider` 与 `RuntimeBackend` 抽象，绝不直接碰 Docker 或数据库。
- **5 大核心攻坚点**（详参 [[DSH协议与代理契约]] 与 [[单Worker防阻塞与背压铁律]]）：
  1. 原始 `plugins/??...` Query 按字节原样透传（仅剥离 `token=`），严禁重编码；
  2. `/u/<user>` 308 补斜杠、强校验 `session.user == path.user` 防越权、`Location` 绝对路径改写；
  3. HTTP 按浏览器 `Host` 握手、WS 按拨号地址单独握手且不转发 `Origin`；401 自动清缓存重握一次；
  4. SSE 设 `read=None` + `64` 块 `[上游锁定值]` 有界队列 + 每 `15` 秒 `[上游锁定值]` `: keepalive\n\n`；
  5. WS 单帧 `16 MiB` `[上游默认上限]`、每用户并发 `32` `[上游默认上限]`、`FIRST_COMPLETED` 双向断连清理 + `finally` 无 `await` 原子释放槽位 + 断连静默 `499`。

## 第 6 层：必选接入层 Nginx 与主程序装配（⭐⭐ 中等 · 约 1~1.5 天 `[预估区间]`）
- **文件**：`gateway/app/main.py`（依赖注入工厂 `create_app()`）、`deploy/nginx/dsh-portal.conf`、`deploy/docker-compose.dev.yml`。
- **必配项**：启用内网自签 HTTPS `[规划配置值]`（网关配 `COOKIE_SECURE=true`）、`client_max_body_size 300m`（与网关 `MAX_BODY_MB=300` 对齐）、WS `proxy_read_timeout 3600s` `[规划配置值]`、SSE `proxy_buffering off`、`/login` `30` 次/分限流 `[规划配置值]`、透传 `X-Forwarded-Proto` 与 `Host`。
- **过关标准**：经 Nginx HTTPS 原生 DSH 全功能无 `403`/`404`；`> 32 MiB` 文件上传通过；容器高速刷屏强关页面内存平稳回落且槽位归零。

## 关联笔记
- [[DSH协议与代理契约]]
- [[单Worker防阻塞与背压铁律]]
- [[PIT-001-上游已知高危暗坑汇总]]
- [[07-08-回收治理与离线交付层]]
