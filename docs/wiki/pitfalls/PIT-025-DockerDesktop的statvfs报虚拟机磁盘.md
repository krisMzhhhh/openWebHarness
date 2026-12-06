---
type: pitfall
layer: 13-ops-template
affects: [09-base-v2, 13-ops-template]
severity: medium
status: active
error_sig: [statvfs, '1006.85 GiB', Docker Desktop, 命名卷剩余空间, 磁盘水位告警不准]
sources:
  - docs/reports/phase2_precheck_contracts.md
tags: [pitfall, troubleshooting, docker, volume, disk, docker-desktop]
code_paths:
  - gateway/app/runtime/docker_backend.py
  - scripts/verify_v2_contracts.py
updated: 2026-12-06
---

# PIT-025：Docker Desktop 上命名卷的 `statvfs` 报的是虚拟机磁盘容量，不是宿主机剩余空间

> 第 13a 层做磁盘水位告警、第 9 层给任何「剩余空间」读数之前必读。

## 现象与复现条件
- 在 `openharness-gateway:dev` 容器里对三处调 `statvfs` `[实测值]`（2026-12-06，Windows 上的 Docker Desktop `29.8.2`）：

| 挂载 | 报告的总容量 / 剩余 | 单次耗时 | 写入 `256 MiB` 后的剩余变化 |
| :--- | :--- | :--- | :--- |
| `/data` = 宿主机绑定挂载（Windows 盘） | `465.45 GiB` / `358.57 GiB` | 约 `108 µs` | 恰好少 `0.25 GiB` |
| `/data` = 命名卷 | `1006.85 GiB` / `949.85 GiB` | 约 `1 µs` | 未测 |
| 容器自有层的 `/tmp` | `1006.85 GiB` / `949.85 GiB` | 约 `1 µs` | 未测 |

- 命名卷与 `/tmp` 报的是同一块约 `1 TiB` 的虚拟磁盘，和宿主机 Windows 盘的真实容量无关。

## 根因定位
- Docker Desktop 把命名卷和容器层放在一台 Linux 虚拟机的虚拟磁盘里，`statvfs` 读的是文件系统所在的那块盘；只有绑定挂载直通宿主机目录，读数才跟着宿主机走。

## 修复与防复发
- 「宿主机剩余空间」只对 `/data`（控制面数据所在的宿主机绑定挂载）取 `statvfs`；这个读数便宜（约 `0.1 ms`），可以直接调，但仍要包在 `asyncio.to_thread()` 里。
- 不要拿命名卷或 `/tmp` 的读数做磁盘告警、配额或腾位判断：在 Docker Desktop 上它会一直显示还有 `900+ GiB`。卷占用水位用 [[PIT-024-卷占用不随volume接口返回]] 的辅助容器量法。
- 目标 Ubuntu 宿主机上命名卷落在 `/var/lib/docker`，`statvfs` 预期等于宿主机根文件系统，但尚未在目标机上核对 `[待实测]`。
- `scripts/verify_v2_contracts.py` 的 P2-3 断言：绑定挂载写入 `256 MiB` 后剩余读数下降超过 `0.15 GiB`，且三处单次耗时都低于 `2 ms`。

## 关联笔记
- [[phase2_precheck_contracts]]
- [[PIT-024-卷占用不随volume接口返回]]
- [[13-受控运维面板与模板工作台层]]
- [[09-二期前置实测与数据弹性底座层]]
