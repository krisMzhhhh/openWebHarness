---
type: pitfall
layer: 06-nginx
affects: [04-runtime, 05-proxy, 06-nginx, 10-companion, 11-metering]
severity: low
status: active
error_sig: [Server disconnected without sending a response, ConnectError, 'did not answer 200 within']
sources:
  - gateway/tests/_live_stack.py
tags: [pitfall, troubleshooting, docker-desktop, live-test]
code_paths:
  - gateway/tests/_live_stack.py
  - deploy/docker-compose.dev.yml
updated: 2026-12-09
---

# PIT-032：在 Docker Desktop 上写真机测试时，容器端口比进程先就绪，内部网络发布不了端口

> 在 Docker Desktop（Windows / macOS）上写或跑真机用例、测试脚手架要「连进容器」之前读一下。Linux 宿主机上没有这两个问题。

## 现象与复现条件
两个现象，同一个来历——Docker Desktop 的容器跑在一台虚拟机里，宿主机看到的端口是它转发出来的：
- **现象一**：测试脚手架起了一个转发容器并把端口发布到 `127.0.0.1`，随后立刻去连，得到 `Server disconnected without sending a response`（或 `ConnectError`）。改成「等容器自己打印一行就绪再连」之后，同一个握手稳定通过 `[实测值]`（2026-12-07）。
- **现象二**：按生产编排把 socket-proxy 放在 `internal: true` 的网络上并给它发布端口，宿主机连 `/_ping` 一直是 `ConnectError`，等到超时 `[实测值]`（2026-12-07）。

## 根因定位
- 现象一：引擎在容器一创建就把发布端口接住，这时容器里的进程还没监听。宿主机上的 `connect()` 因此总是成功，没有东西在后面接时就直接被关闭。「端口能连上」在 Docker Desktop 上不等于「服务起来了」。
- 现象二：Docker 不给 `internal` 网络上的容器发布端口，发布配置被忽略。这正是生产编排想要的隔离（网关走 `docker_ctl` 网络访问它），只是测试不能从宿主机直接探它。

## 修复与防复发
- 现象一：让容器自己说什么时候就绪。`gateway/tests/_live_stack.py` 的 `forward()` 起的转发容器在 `start_server` 之后打印一行 `relay listening`，脚手架等到这行出现才返回端口。2026-12-09 起用户容器不再发布端口，宿主机要连进容器只能经这个转发容器（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]），第 4、5、6、10、11 层的真机用例都靠它。
- 现象二：从网络里面探。脚手架在同一个内部网络上起一个一次性的网关镜像容器，让它去请求 `http://<前缀>-proxy:2375/_ping`（`_live_stack.py` 的 `_await_proxy`）。
- 模式位同理：Docker Desktop 的绑定挂载上，容器写出来的文件带着真实的模式位，Windows 进程写出来的则没有 `[实测值]`（2026-12-07），见 [[PIT-030-容器化网关的补丁0600致DSH启动EACCES]]。

## 关联笔记
- [[04-06-调度代理与Nginx接入层]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[PIT-025-DockerDesktop的statvfs报虚拟机磁盘]]
- [[live_tests_windows_docker_desktop]]
