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
  - gateway/app/templates/launching.html
  - gateway/app/templates/error.html
  - gateway/app/main.py
  - gateway/tests/test_proxy.py
  - gateway/tests/test_proxy_live.py
  - gateway/tests/test_layer6_assembly.py
  - gateway/tests/test_layer6_nginx_live.py
  - deploy/nginx/dsh-portal.conf
  - deploy/docker-compose.dev.yml
  - docker/gateway/Dockerfile
  - scripts/gen_self_signed_cert.py
updated: 2026-12-11
---

# 第 4~6 层：运行时调度、高保真代理与 Nginx 接入（核心攻坚）

> 完成第 6 层即跑通**一期首个完整可用闭环**（经 Nginx HTTPS 登录 → 点「进入工作空间」起容器 → 100% 原生 DSH 对话与终端可用；2026-12-11 起登录后不再自动起容器，见 [[12-门户焕新与统一管理后台层]] §1）。

## 实现状态
- **第 4~6 层已实现**（进度与合入状态见 [[status]]）。`openharness-gateway:dev` 基于 `python:3.12-slim` 构建并通过 `uvloop` / `argon2` / `app.main` 导入自检 `[实测值]`。真机联调统一迁至公共脚手架 `gateway/tests/_live_stack.py`（`test_docker_backend_live.py` 在宿主机进程里直接拼装 `DockerBackend`、不起网关容器，`4` 通过；容器化网关的 `test_proxy_live.py` `1` 通过、`test_layer6_nginx_live.py` `1` 通过 `[实测值]`，2026-12-10，Windows / Docker `29.8.2`，镜像 `openharness-dsh:dsh-v0.2.2-rc.5` + `nginx:1.27-alpine`）：经未修改 `deploy/nginx/dsh-portal.conf` 自签 HTTPS 跑通 `nginx -t`、`__Host-openharness_session` 登录、真实 DSH `/u/<uid>/`、`plugins/??...`、`POST /api/session/list`、`WSS /api/remote.mux`、`35 MiB` 上传通过、`301 MiB` 触发 `413`、SSE 高速刷屏强断后槽位归零与内存平稳、以及 `/login` 突发限流 `429`。
- **第 5 层复审遗留（PIT-004）**：两个 P2（上游 `Set-Cookie` 覆盖门户会话 Cookie；就绪门控热路径无缓存与并发冷启动重复渲染预设）与多项 P3 及测试缺口已在 `gb/06` 一并修复，剩余少数 P3 项见 [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]]。
- **第 5 层代理要点**：`HandshakeManager` 按 `(user_id, dial_authority, authority_host, proto)` 合并并发握手与 401 单次刷新；`HttpProxy` 字节级透传 `plugins/??...`（仅剥 `token=`）、改写 `Location`、剥离伪造转发头与上游 `dsh-auth-*` `Set-Cookie`、SSE 设 `read=None` + `64` 块有界队列 + `15` 秒 `: keepalive\n\n`、上传超限返回 `413`、客户端断连静默 `499`；`WsProxy` 用拨号地址握手且不转 `Origin`，限 `16 MiB` 单帧与 `FIRST_COMPLETED` 双向清理；`_GuardedStreamingResponse` 与 `WsProxy` 均在 `finally` 首行无 `await` 原子释放槽位。`create_app(runtime=...)` 自动装配 `HandshakeManager`/`HttpProxy`/`WsProxy` 与 `PresetInjector`（`asyncio.to_thread` 渲染预设）。第 6 层只需补齐 `deploy/nginx/dsh-portal.conf` 与 Compose 编排并开启 `COOKIE_SECURE=true` / `PUBLIC_ORIGIN`。
- **审查修复**：代理和启动页通过 `get_ready_endpoint` 确认 `/favicon.svg` 就绪，并发启动继续复用 `ensure_running`。SSE 只在事件边界插入心跳，上游中断会终止下游传输。内部重定向按上游请求地址解析后移除 `token=`，换取凭证期间抑制可能记录 token 或 Cookie 的客户端日志。
- **冷热启动实测**（Windows / Docker Desktop `29.8.2`，镜像 `openharness-dsh:dsh-v0.2.2-rc.5`）`[实测值]`：容器化网关下直连网关冷启动 `7.1` 秒、经 Nginx HTTPS `4.8` 秒（2026-12-10；第 4 层用例因采用网内一次性 `curl` 容器探活，实测冷启动 `5.4~6.2` 秒、热唤醒 `5.3` 秒、删壳重建 `5.5` 秒含探活容器开销。网关跑在宿主机进程里的时期（`host_port` 模式，已删除）量到的是冷启动 `2.4~4.5` 秒、热唤醒 `2.2~2.5` 秒（2026-12-05，过程见 [[log]]）；编码前十项实测的纯引擎基线是另一组数，冷启动 `2.83~3.63` 秒、热唤醒 `2.10~2.24` 秒（见 [[capacity_and_security]]）。Ubuntu 生产宿主机上仍为 `[待实测]`。
- **插槽接口**：`RuntimeBackend`（`app/runtime/base.py`，不导入 `docker`）暴露 `ensure_running(user_id, role=, spec=)`、`get_endpoint`、`get_ready_endpoint`、`read_tail_logs`、`stop`、`remove`、`list_managed`、`ping`。用户级操作一律按 `user_id` 寻址，Reaper 只认得到容器标签，拿不到 `UserIdentity`。`StateStore` / `InMemoryStateStore` 承载活跃时钟与单用户在途槽位（上限 `32` `[上游锁定值]`）；其中 `try_acquire` / `release` 刻意是同步方法，供第 5 层在 `finally` 里无 `await` 释放。
- **并发语义**（`DockerBackend`）：每个 docker-py 调用都在 `asyncio.to_thread` 内，受 `DOCKER_CONCURRENCY`（默认 `4` `[规划配置值]`）信号量约束并自带客户端超时；槽位跟随线程而非调用方，等待方被取消也不会提前放出槽位。同一用户同一时刻只有一个启动 / 停止 / 删除在进行；并发的 `ensure_running` 合并为一次启动，且启动任务不随调用方取消而中断。建容阶段经全局闸门串行，`MAX_RUNNING_CONTAINERS` 只统计运行中的容器且判定精确。
- **生命周期**：无壳 → 建个人卷 `dsh-home-<uid>` → 建容器 → 启动；`created` / `exited` → 直接启动（若镜像、角色或预设已更新、壳为 `dead`，或壳还连着已被替换的网络，则删壳重建，卷保留）；`running` → 复用。**每条路径都确认 `GET /favicon.svg` 后才返回**；启动即崩按 `ContainerExitedError`（带退出码）快速失败，不等满 `120` 秒 `[上游锁定值]`。`remove` 拒绝删除运行中的容器，全库没有任何删除卷的代码路径。
- **受管判定**：容器名必须是 `dsh-user-<uid>`，同时带 `managed-by=openharness` 与 `openharness.user=<uid>` 标签，并且接入 `DOCKER_NETWORK`，三者都满足才会被操作；只带 `managed-by` 的设施容器（网关、Nginx 等）和别的网络里的壳都不会进入 `list_managed`（[[PIT-041-在跑着真实栈的机器上拼装回收器会回收别人栈里的壳]]）。
- **网络与凭据（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）**：容器不发布宿主机端口，只接入 `DOCKER_NETWORK`（默认 `openharness`），环境里只注入派生虚拟令牌；网关必须同以容器方式接入该网络（本机联调带 `deploy/docker-compose.source.yml`，见 [[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]]），按容器名拨号并把容器名写入 `DSH_TRUSTED_HOSTS`（[[PIT-014-容器名不被信任与CIDR]]）。`PUBLIC_ORIGIN` 决定容器内的 `DSH_PUBLIC_URL=<origin>/u/<uid>/` 与 `DSH_TRUSTED_HOSTS`。
- **重启顺序**：用户重启先渲染并校验下一次启动的预设，再停当前容器。预设读取或校验失败时返回不可用，保留正在运行的工作空间。
- **整套服务重建后留下的壳（2026-12-11）**：`docker compose down` 删掉 `openharness` 网络、`up` 再建一个同名的，当时停着的壳还记着旧网络的编号，Docker 拒绝启动它。现在唤醒停着的壳之前，`_is_stale()` 把壳记录的网络编号与 `DOCKER_NETWORK` 当前的编号比一下，不一致就删壳重建，卷保留；真机实测这种壳重建用时 `6.52` 秒、卷里的文件还在 `[实测值]`。这一下查询要经过 `docker-socket-proxy`，靠的是 `NETWORKS=1`（[[安全边界与个人卷红线]] §3）。排查过程与一个相邻的小盲区见 [[PIT-048-整套服务重建后停着的工作空间起不来]]。
- **第 5 层接手要点**：`Endpoint.authority` 是拨号地址——HTTP 保留浏览器 `Host`，WS 用它握手。启动令牌用 `read_tail_logs()` + `extract_launch_token()` 取最后一条，不得写日志。`ensure_running` 的失败都是 `BackendError` 子类（`CapacityError` 对应 `503`），可直接映射状态码。

## 第 4 层：运行时调度层（⭐⭐⭐ 较难 · 约 2.5~3 天 `[预估区间]`）
- **文件**：`gateway/app/runtime/{base.py, token_extractor.py, docker_backend.py}`、`gateway/tests/{test_token_extractor.py, test_docker_backend.py, test_docker_backend_live.py}`（占位桩 `k8s_backend.py` 留给三期模块 F）。
- **核心要点**：
  - `base.py` 定义 `RuntimeBackend` 与 `StateStore` 抽象（活跃时钟是异步方法，在途槽位的获取 / 释放是同步方法）；
  - `docker_backend.py`：全量 `docker-py` 调用走 `asyncio.to_thread()` + 并发信号量 `4` `[规划配置值]` + 按用户创建锁防重入；单容器硬配额 `2g` / `2` 核 / `256` PIDs `[规划配置值]`；当前测试阶段目标同时在线 `5` 人，`MAX_RUNNING_CONTAINERS` 默认设为 `5` `[规划配置值]`（2026-12-04 实测单容器活跃峰值内存 `623.7 MiB`，`15.5 GiB` 宿主机按 `0.7` 系数上限约 `17` 台 `[实测值]`，详见 [[capacity_and_security]]）；容器打标 `managed-by=openharness`、`openharness.user`、`openharness.role`、`openharness.created-at`；探活走 `GET /favicon.svg`；容器只接入 `DOCKER_NETWORK`、不发布端口，环境里只写虚拟令牌 `OPENHARNESS_LLM_TOKEN`（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）；
  - `token_extractor.py`：纯函数扫描尾部 `2000` 行日志 `[上游锁定值]` 取最后一条 `?token=`。

## 第 5 层：高保真前缀透明代理层（⭐⭐⭐⭐ 高难攻坚 · 约 3.5~4 天 `[预估区间]`）
- **文件**：`gateway/app/proxy/{__init__.py, handshake.py, http_proxy.py, ws_proxy.py}`、`gateway/app/routes/{portal.py, proxy.py}`、`gateway/app/templates/{launching.html, error.html}`、`gateway/tests/{test_proxy.py, test_proxy_live.py}`。
- **解耦边界**：只调 `AuthProvider` 与 `RuntimeBackend` 抽象，绝不直接碰 Docker 或数据库。
- **5 大核心攻坚点**（详参 [[DSH协议与代理契约]] 与 [[单Worker防阻塞与背压铁律]]）：
  1. 原始 `plugins/??...` Query 按字节原样透传（仅剥离 `token=`），严禁重编码；
  2. `/u/<user>` 308 补斜杠、强校验 `session.user == path.user` 防越权、`Location` 绝对路径改写；
  3. HTTP 按浏览器 `Host` 握手、WS 按拨号地址单独握手且不转发 `Origin`；401 自动清缓存重握一次；
  4. SSE 设 `read=None` + `64` 块 `[上游锁定值]` 有界队列 + 每 `15` 秒 `[上游锁定值]` `: keepalive\n\n`；
  5. WS 单帧 `16 MiB` `[上游锁定值]`、每用户并发 `32` `[上游锁定值]`、`FIRST_COMPLETED` 双向断连清理 + `finally` 无 `await` 原子释放槽位 + 断连静默 `499`。

## 第 6 层：必选接入层 Nginx 与主程序装配（⭐⭐ 中等 · 约 1~1.5 天 `[预估区间]`）
- **文件**：`gateway/app/main.py`、`gateway/app/config.py`、`deploy/nginx/dsh-portal.conf`、`deploy/docker-compose.dev.yml`、`deploy/.env.dev.example`、`docker/gateway/Dockerfile`、`.dockerignore`、`scripts/gen_self_signed_cert.py`、`gateway/tests/test_layer6_assembly.py`、`gateway/tests/test_layer6_nginx_live.py`。
- **必配项**：启用内网自签 HTTPS `[规划配置值]`（网关配 `COOKIE_SECURE=true`）、`client_max_body_size 300m`（与网关 `MAX_BODY_MB=300` 对齐）、WS `proxy_read_timeout 3600s` `[规划配置值]`、SSE `proxy_buffering off` 与 `gzip off`、`/login` `30` 次/分限流（`burst=10 -> 429`）`[规划配置值]`、`/register`（第 12 层加的，2026-12-11）与 `/login` 共用同一个限流区，也就是每个地址每分钟合起来 `30` 次——登录页刷爆后注册页同样回 `429` `[实测值]`、透传 `X-Forwarded-Proto` 与 `Host $http_host`，且 `/u/` 的 `proxy_pass http://openharness_gateway;` **严禁**尾斜杠以免破坏 `plugins/??...`。
- **装配与 DooD 要点**：`create_app()` 在 `runtime=None` 时自动装配 `DockerBackend`（复用 `DockerProbe`）、`HandshakeManager`、`HttpProxy`、`WsProxy` 与全局异常脱敏处理器（`redact_secrets`）；`Settings.host_data_dir` 支持容器化网关通过 `docker-socket-proxy`（`EXEC=0`）向宿主机映射 `DATA_DIR` 下预设与补丁挂载路径；`deploy/docker-compose.dev.yml` 隔离 `edge`、`docker_ctl`（`internal: true`）与 `openharness` 三网。
- **对外跳转**：Compose 把同一个 `PUBLIC_ORIGIN` 传给网关和 Nginx。Nginx 入口从模板渲染配置，HTTP 跳转保留原路径和查询参数，目标使用配置的 HTTPS 主机和端口。
- **过关标准**：经 Nginx HTTPS 原生 DSH 全功能无 `403`/`404`；`> 32 MiB`（`35 MiB`）上传通过、`301 MiB` 报 `413`；高速刷屏强关页面内存平稳回落且槽位归零（已在 `test_layer6_nginx_live.py` 实测通过 `[实测值]`）。
- **真机测试的两个时序坑（2026-12-06 在 `gb/06` 修复）**：Windows 上 SSE 洪峰强断会让 uvicorn 关闭挂死，测试里的假上游还会与连接池复用竞争造成偶发 `502`；修后 15 次运行全部通过 `[实测值]`。写新的真机测试前先看 [[PIT-019-uvicorn关闭挂死]] 与 [[PIT-020-假上游keep-alive竞争]]。

## 动手前必读的坑
<!-- kb:pits:start layers="04-runtime 05-proxy 06-nginx" -->
- [[PIT-001-上游已知高危暗坑汇总]] — 上游已知高危暗坑速查表
- [[PIT-012-EXEC拦截点在exec-start]] — `docker-socket-proxy` 设 `EXEC=0` 时，拦截点在 `/exec/<id>/start`
- [[PIT-014-容器名不被信任与CIDR]] — 网关按容器名拨号时 DSH 不信任自己的容器名，`DSH_TRUSTED_HOSTS` 也不支持 CIDR
- [[PIT-015-握手端点不受Host约束]] — 握手端点 `GET /?token=` 不受 Host 白名单约束
- [[PIT-023-锁定开关仍放行删除卷]] — `docker-socket-proxy` 的 `VOLUMES=1` 连 `DELETE /volumes/<name>` 一起放行，能删掉个人卷
- [[PIT-030-容器化网关的补丁0600致DSH启动EACCES]] — 网关跑在容器里时，渲染出的补丁是 0600，DSH 一启动就 EACCES
- [[PIT-041-在跑着真实栈的机器上拼装回收器会回收别人栈里的壳]] — 在跑着真实栈的机器上拼装回收器，它会把别人栈里的壳也当成自己的回收掉
- [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]] — 第 5 层代理合入前复审的遗留问题（P2 与主要 P3 已修复）
- [[PIT-005-DSH的页面与API每次都要Cookie]] — DSH 的 `/` 与 `/api/*` 每次请求都要 Cookie，用会自动存 Cookie 的客户端去测会误判成「握手后放行」
- [[PIT-017-匿名卷泄漏]] — 镜像声明了 `VOLUME /home/node/.dsh`，删容器不带 `-v` 会泄漏匿名卷
- [[PIT-018-docker-py易错点]] — docker-py `7.2.0` 的四个易错点
- [[PIT-019-uvicorn关闭挂死]] — Windows 上对端 `FIN` 紧跟 `RST`，会让 uvicorn 关闭挂死
- [[PIT-020-假上游keep-alive竞争]] — 握手后立刻断开的假上游，会让下一个请求偶发 `502`
- [[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]] — 仓库目录带「低完整性」标签时，真机测试全部静默跳过，Python 连不上 Docker
- [[PIT-040-底层模块为拿常量去import上层包会形成循环导入]] — 底层模块为了拿一个常量去 import 上层的包，会形成循环导入，换一个入口才报 `ImportError`
- [[PIT-013-Telemetry枚举非法]] — 旧镜像的 `DSH_TELEMETRY_MODE=OFF` 不在 DSH 枚举内
- [[PIT-032-DockerDesktop上容器端口比进程先就绪]] — 在 Docker Desktop 上写真机测试时，容器端口比进程先就绪，内部网络发布不了端口
- [[PIT-037-httpx流式读取不保留迭代器会悄悄断开连接]] — `httpx` 流式读取不保留迭代器引用，连接会被悄悄关掉，服务端看到的是「客户端断开」
- [[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]] — 不带 `docker-compose.source.yml` 启动时，网关跑的是镜像里的旧代码，改完重启也不生效
- [[PIT-043-先cancel子任务再gather会抹掉AnyIO取消标记]] — ASGI 收尾里先 `task.cancel()` 再 `asyncio.gather`，会抹掉 AnyIO 的取消标记导致 `CancelledError` 逃逸
- [[PIT-045-打包清单里重复登记目录会让安装包构建失败]] — 给安装包清单 `force-include` 再登记一次 `app/static` 这样的目录，构建直接失败——同一个文件被加了两次
<!-- kb:pits:end -->

## 关联笔记
- [[DSH协议与代理契约]]
- [[单Worker防阻塞与背压铁律]]
- [[PIT-001-上游已知高危暗坑汇总]]
- [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]
- [[PIT-006-第6层Nginx真机测试的关闭挂死与假上游竞争]]
- [[07-08-回收治理与离线交付层]]
