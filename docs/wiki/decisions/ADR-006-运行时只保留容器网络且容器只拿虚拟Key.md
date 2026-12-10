---
type: decision
layer: 04-runtime
status: active
sources:
  - docs/raw/openWebHarness-v1.md
  - deploy/docker-compose.dev.yml
  - deploy/docker-compose.source.yml
tags: [adr, runtime, network, metering, docker, windows, linux, dev-loop]
code_paths:
  - gateway/app/config.py
  - gateway/app/runtime/docker_backend.py
  - gateway/app/presets/injector.py
  - gateway/app/presets/schemas.py
  - gateway/app/llm_proxy/service.py
  - gateway/app/companion/service.py
  - gateway/tests/_live_stack.py
updated: 2026-12-10
---

# ADR-006：运行时只保留容器网络模式，容器只拿虚拟 Key，计费开关只管计费

> 2026-12-09 拍板，分支 `gb/06`。动 `config.py` 的网络参数、建壳环境变量或预设里的模型配置之前必读。

## 决策 1：删除 `host_port`，网关与用户容器只走 `DOCKER_NETWORK`
- **背景**：一期为了在 Windows 宿主机上裸跑网关，`DockerBackend` 有两种网络模式。`host_port` 给每个容器在宿主机回环地址上发布一个随机端口；`docker_network` 让网关与容器同处一个 Docker 网络、按容器名拨号。二期的伴侣与计量都要容器反向访问网关，这只在 `docker_network` 下成立，于是多出 `RUNTIME_NETWORK_MODE`、`DOCKER_NETWORK`、`INTERNAL_GATEWAY_URL` 三个参数互相牵制，其中第一个只为保留 `host_port` 而存在。
- **决策**：删除 `host_port` 及其两个参数 `RUNTIME_NETWORK_MODE`、`CONTAINER_HOST_BIND`。
- **配置**：`DOCKER_NETWORK` 默认 `openharness`，`INTERNAL_GATEWAY_URL` 默认 `http://gateway:8080`，即 `deploy/docker-compose.dev.yml` 的网络名与服务名；两者留空等同未设置，取默认。旧 `.env` 里被删掉的变量名会被静默忽略。
- **容器不再发布任何端口**，只能经 `DOCKER_NETWORK` 到达；网关自己必须接入这个网络，所以**网关只能以容器方式运行**。Windows 宿主机进程进不了 Docker 虚拟机内的网络，「在宿主机上 `uv run uvicorn` 连真实容器」不再可用。
- **伴侣常开**：以前它是顺带被网络模式关掉的，没有自己的开关。
- **安全面**：少了一整类「容器端口被发布到宿主机」的风险；[[安全边界与个人卷红线]] 里「同一网桥上用户容器互相可达」那条 `[待实测]` 风险不变。

## 决策 2：容器永远只拿虚拟 Key
- 渲染出来的 provider 恒指向网关的转发代理（`INTERNAL_GATEWAY_URL` 加 `/internal/llm/v1`），`apiKeyEnv` 恒为 `OPENHARNESS_LLM_TOKEN`。预设里的上游地址和真实 Key 的变量名只在网关进程内使用。
- `ContainerLaunchSpec.llm_proxy_token_env` 必填，`_container_env` 里不再有「把真实 Key 写进容器」的分支。真实 Key 仍是建壳的前置条件：网关环境里没有它，建壳直接报错，而不是等员工对话时才失败。
- 这修正了一处与 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 相悖的旧行为：以前计费代理一关，真实 Key 就会直接进容器。
- **`LLM_METERING_ENABLED`**（替代 `LLM_PROXY_ENABLED`，默认 `true`）只管计费与配额。设为 `false` 时不做配额拦截（不回 `429`）、不写 `llm_usage_events`；转发、虚拟令牌与源 IP 鉴权、活跃度打点都照常。想「先观察、后执行」时把额度调高即可，不另加参数。

## 决策 3：本地联调用源码挂载
- `deploy/docker-compose.source.yml` 是开发用的 compose 覆盖文件：把 `gateway/` 只读挂进容器的 `/src` 并设 `PYTHONPATH=/src`，网关读的就是工作区代码。不带它启动时跑的是镜像里的旧代码，见 [[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]]。服务器上不要带这个文件。

## 验收状态（2026-12-10）
- 离线 `pytest`：`342` 通过、`25` 跳过 `[实测值]`（Windows）。
- 真机五个文件全部通过 `[实测值]`（2026-12-10，Windows / Docker Desktop，引擎 `29.8.2`，镜像 `openharness-dsh:dsh-v0.2.2-rc.5`）：`test_docker_backend_live.py` `4` 通过（`42.04s`）、`test_proxy_live.py` `1` 通过（`14.96s`）、`test_layer6_nginx_live.py` `1` 通过（`20.06s`）、`test_layer10_live.py` `6` 通过、`1` 预期失败（`77.92s`）、`test_layer11_live.py` `3` 通过（`57.68s`）。网关都跑在容器里、读的是工作区代码。改写后到实跑之间隔了一天，当时被 [[PIT-039-仓库目录带低完整性标签时真机测试全部静默跳过]] 挡住。
- 首次实跑抓到并修掉四处，都是这次改动在实现上留下的错：测试里建 `DockerBackend` 没指定网络，容器落到了默认的 `openharness` 上；`injector.py` 为拿一个常量去依赖 `app.llm_proxy`，形成循环导入（[[PIT-040-底层模块为拿常量去import上层包会形成循环导入]]）；第 11 层文件抽公共代码时丢了 `import time` 和一个常量；公共的 `launch()` 没带 `Origin`，被网关的同源校验拒绝。
- `test_reaper_live.py` 与 `test_layer9_live.py` 于 2026-12-10 恢复并实跑通过（`5` 通过 `36.42s`、`4` 通过 `116.42s`）`[实测值]`。它们在宿主机进程里拼装回收器、台账并手拨时钟，靠 `tests/_live_stack.py` 的三个帮手够到容器：`ShellRelays`（按容器名发请求，经中继容器）、`readiness_in_network`（网内代问 `/favicon.svg`）、`llm_door`（替不在场的网关转发模型请求）。至此七份真机文件全部通过：`24` 通过、`1` 预期失败。
- 恢复这两份时又抓到两件事：拼装出来的回收器会把同一台机器上真实栈的壳当成自己的（[[PIT-041-在跑着真实栈的机器上拼装回收器会回收别人栈里的壳]]，测试后端改用只看自己前缀的 `OwnShells`）；DSH 的 `/` 与 `/api/*` 其实每次都要 Cookie，2026-12-05 的记录是反的（[[PIT-005-DSH的页面与API每次都要Cookie]]）。

## 关联笔记
- [[04-06-调度代理与Nginx接入层]]、[[10-本地伴侣反向WSS与标准MCP层]]、[[11-内置LLM计量与配额治理层]]
- [[ADR-002-采用前缀路由与双插槽解耦]]、[[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[PIT-016-随机端口漂移]]（随 `host_port` 删除而不再适用）、[[PIT-014-容器名不被信任与CIDR]]
