---
type: pitfall
layer: 03-presets
affects: [03-presets, 04-runtime, 06-nginx, 10-companion]
severity: high
status: active
error_sig: [EACCES, 'failed to read overlay', cordis.patch.yml, permission denied, 工作空间容器异常退出, mkstemp]
sources:
  - gateway/tests/test_layer10_live.py
tags: [pitfall, troubleshooting, cordis-patch, docker-network, permissions]
code_paths:
  - gateway/app/presets/injector.py
  - gateway/tests/test_presets.py
  - gateway/tests/test_layer10_live.py
updated: 2026-12-09
---

# PIT-030：网关跑在容器里时，渲染出的补丁是 0600，DSH 一启动就 EACCES

> 用容器化网关联调（`deploy/docker-compose.dev.yml`，2026-12-09 起唯一的运行方式）之前，以及改动 `PresetInjector` 写文件方式之前必读。

## 现象与复现条件
- 现象：门户点「启动」，网关回 `502 {"detail":"工作空间容器异常退出，请联系管理员。"}`。工作空间容器启动约半秒后以退出码 `1` 结束，日志是 `Error: dsh: failed to read overlay /etc/openharness/cordis.patch.yml: Error: EACCES: permission denied, open '/etc/openharness/cordis.patch.yml'`。挂载本身没有问题（补丁、技能目录、个人卷、网络都对）`[实测值]`（2026-12-07）。
- 复现条件，三条同时成立：
  1. 网关跑在容器里，往宿主机的绑定挂载目录（`DATA_DIR`，引擎那边是 `HOST_DATA_DIR`）里写补丁；
  2. 那个目录上的模式位是真的（Linux 宿主机；本机是 Docker Desktop 的 Linux 虚拟机）；
  3. DSH 用它自己的非特权用户 `node`（uid `1000`）读补丁。
- 不会复现的情况：一期到第 9 层当时的真机联调都用 `host_port` 模式，网关是 Windows 宿主机上的进程，Windows 绑定挂载不带模式位。所以这个问题一直没露头，直到第 10 层必须在容器化网关下测才撞上；`host_port` 已于 2026-12-09 删除（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]），现在所有真机用例都跑容器化网关，都会碰到它。

## 根因定位
- `_write_atomic` 先用 `tempfile.mkstemp` 建临时文件、再 `os.replace` 成 `cordis.patch.yml`，为的是读的一方不会读到半截补丁。代价是 `mkstemp` 固定给 `0600`——只有建文件的那个用户能读。网关在容器里是 root，DSH 在另一个容器里是 uid `1000`，`0600` 原样交到 DSH 手上就是读不了。`mkdir(parents=True)` 建出来的目录同理，跟着网关的 umask 走。
- 这里「临时文件不给别人读」的默认值恰恰是错的：这个文件本来就是写给另一个用户读的。

## 修复与防复发
- `gateway/app/presets/injector.py`（2026-12-07 已修）：`os.replace` 之前把临时文件设为 `0o644`；从输出目录到 `users/<user_id>/` 的每一级目录都设为 `0o755`。Windows 上这两个调用不起作用也无害。
- 回归用例 `gateway/tests/test_presets.py::test_rendered_patch_is_readable_by_dshs_own_user`：任何平台上断言「`0o644` 的 `chmod` 发生在 `replace` 之前」且目录都被设为 `0o755`；POSIX 上再查真实模式位。Windows 挂载上没有模式位可查，所以只能靠调用顺序锁住。把修复那行去掉，这个用例会失败 `[实测值]`。
- 真机验证：`gateway/tests/test_layer10_live.py` 用生产拓扑（容器化网关加 socket-proxy）起壳。修复前，需要起壳的两个用例都因 `502` 失败；修复后壳正常启动、链路跑通 `[实测值]`（2026-12-07，见 [[live_tests_windows_docker_desktop]]）。
- 提醒：网关跑在宿主机进程里的真机测试（2026-12-09 之前的 `host_port` 模式，已删除）发现不了这一类问题，现在真机用例一律跑容器化网关（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]）。凡是「网关写、别的容器读」的文件，都要在容器化网关下至少联调一次。

## 关联笔记
- [[01-03-底座认证与预设注入层]]
- [[04-06-调度代理与Nginx接入层]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[PIT-027-容器内YAML往返丢js标签]]
- [[live_tests_windows_docker_desktop]]
