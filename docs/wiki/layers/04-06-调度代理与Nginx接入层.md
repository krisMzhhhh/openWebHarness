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
  - gateway/app/runtime/k8s_backend.py
  - gateway/tests/test_token_extractor.py
  - gateway/tests/test_docker_backend.py
  - gateway/tests/test_docker_backend_live.py
  - gateway/app/proxy/handshake.py
  - gateway/app/proxy/http_proxy.py
  - gateway/app/proxy/ws_proxy.py
  - gateway/app/routes/portal.py
  - gateway/app/routes/proxy.py
  - gateway/app/main.py
  - deploy/nginx/dsh-portal.conf
updated: 2026-12-05
---

# 第 4~6 层：运行时调度、高保真代理与 Nginx 接入（核心攻坚）

> 完成第 6 层即跑通**一期首个完整可用闭环**（经 Nginx HTTPS 登录 → 自动起容器 → 100% 原生 DSH 对话与终端可用）。

## 实现状态
- **第 4 层已完成**（分支 `gb/04`，待合入 `main`）；第 5、6 层未开始。`gateway/` 下 `uv run pytest` 全绿。真机联调需显式开启：`OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py -s`（镜像缺失自动跳过，只创建并清理 `l4live-*` 资源）。
- **实测基线**（2026-12-05，Docker `29.8.2` Docker Desktop / Windows，镜像 `openharness-dsh:dsh-v0.2.2-rc.5`，加固容器 + 真实 `data/presets/default` 预设）`[实测值]`：冷启动 `2.4~4.5` 秒（首个用户偏慢），热唤醒 `2.2~2.5` 秒，删壳重建 `2.3~2.5` 秒，`docker_network` 模式冷启动约 `3.1` 秒。Ubuntu 生产宿主机上的 `docker_network` 模式仍为 `[待实测]`。
- **插槽接口**：`RuntimeBackend`（`app/runtime/base.py`，不导入 `docker`）只暴露 `ensure_running(user_id, role=, spec=)`、`get_endpoint`、`read_tail_logs`、`stop`、`remove`、`list_managed`、`ping`，一律按 `user_id` 寻址——Reaper 只认得到容器标签，拿不到 `UserIdentity`。`StateStore` / `InMemoryStateStore` 承载活跃时钟与单用户在途槽位（上限 `32` `[上游默认上限]`）；其中 `try_acquire` / `release` 刻意是同步方法，供第 5 层在 `finally` 里无 `await` 释放。
- **并发语义**（`DockerBackend`）：每个 docker-py 调用都在 `asyncio.to_thread` 内，受 `DOCKER_CONCURRENCY`（默认 `4` `[规划配置值]`）信号量约束并自带客户端超时；槽位跟随线程而非调用方，等待方被取消也不会提前放出槽位。同一用户同一时刻只有一个启动 / 停止 / 删除在进行；并发的 `ensure_running` 合并为一次启动，且启动任务不随调用方取消而中断。建容阶段经全局闸门串行，`MAX_RUNNING_CONTAINERS` 只统计运行中的容器且判定精确。
- **生命周期**：无壳 → 建个人卷 `dsh-home-<uid>` → 建容器 → 启动；`created` / `exited` → 直接启动（若镜像或角色已更新、或壳为 `dead`，则删壳重建，卷保留）；`running` → 复用。**每条路径都确认 `GET /favicon.svg` 后才返回**；启动即崩按 `ContainerExitedError`（带退出码）快速失败，不等满 `120` 秒 `[上游锁定值]`。`remove` 拒绝删除运行中的容器，全库没有任何删除卷的代码路径。
- **受管判定**：容器名必须是 `dsh-user-<uid>`，且同时带 `managed-by=openharness` 与 `openharness.user=<uid>` 标签才会被操作；只带 `managed-by` 的设施容器（网关、Nginx 等）不会进入 `list_managed`。
- **网络**：`host_port`（默认，Windows 开发）只发布到回环地址的随机端口，每次启动后重新读取；`docker_network`（Ubuntu 生产）不发布端口，按容器名拨号，并把容器名写入 `DSH_TRUSTED_HOSTS`（原因见 [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]）。`PUBLIC_ORIGIN` 留给第 6 层配置，决定容器内的 `DSH_PUBLIC_URL=<origin>/u/<uid>/` 与 `DSH_TRUSTED_HOSTS`。
- **第 5 层接手要点**：`Endpoint.authority` 是拨号地址——HTTP 保留浏览器 `Host`，WS 用它握手。启动令牌用 `read_tail_logs()` + `extract_launch_token()` 取最后一条，不得写日志。`ensure_running` 的失败都是 `BackendError` 子类（`CapacityError` 对应 `503`），可直接映射状态码。

## 第 4 层：运行时调度层（⭐⭐⭐ 较难 · 约 2.5~3 天 `[预估区间]`）— **已完成（gb/04）**
- **文件**：`gateway/app/runtime/{base.py, token_extractor.py, docker_backend.py}`、`gateway/tests/{test_token_extractor.py, test_docker_backend.py, test_docker_backend_live.py}`（二期留空桩 `k8s_backend.py`）。
- **核心要点**：
  - `base.py` 定义 `RuntimeBackend` 与 `StateStore` 抽象（活跃时钟是异步方法，在途槽位的获取 / 释放是同步方法）；
  - `docker_backend.py`：全量 `docker-py` 调用走 `asyncio.to_thread()` + 并发信号量 `4` `[规划配置值]` + 按用户创建锁防重入；单容器硬配额 `2g` / `2` 核 / `256` PIDs `[规划配置值]`；当前测试阶段目标同时在线 `5` 人，`MAX_RUNNING_CONTAINERS` 默认设为 `5` `[规划配置值]`（2026-12-04 实测单容器活跃峰值内存 `623.7 MiB`，`15.5 GiB` 宿主机按 `0.7` 系数上限约 `17` 台 `[实测值]`，详见 [[capacity_and_security]]）；容器打标 `managed-by=openharness`、`openharness.user`、`openharness.role`、`openharness.created-at`；探活走 `GET /favicon.svg`；支持 `host_port`（Windows 开发）与 `docker_network`（Ubuntu 生产）双模式；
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
- **装配要点**：`create_app(runtime=...)` 注入 `DockerBackend` 后，`/readyz` 自动改用后端探针；同时须配置 `PUBLIC_ORIGIN`（须与 Nginx HTTPS 地址一致）与 `DOCKER_HOST`（生产指向 `docker-socket-proxy`）。
- **过关标准**：经 Nginx HTTPS 原生 DSH 全功能无 `403`/`404`；`> 32 MiB` 文件上传通过；容器高速刷屏强关页面内存平稳回落且槽位归零。

## 关联笔记
- [[DSH协议与代理契约]]
- [[单Worker防阻塞与背压铁律]]
- [[PIT-001-上游已知高危暗坑汇总]]
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[07-08-回收治理与离线交付层]]
