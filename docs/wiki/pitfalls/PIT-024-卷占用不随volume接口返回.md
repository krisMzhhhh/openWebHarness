---
type: pitfall
layer: 13-ops-template
affects: [09-base-v2, 13-ops-template]
severity: medium
status: active
error_sig: [UsageData, '?size=true', '/system/df', SYSTEM=1, 卷占用, 低频缓存卷体积巡检]
sources:
  - docs/reports/phase2_precheck_contracts.md
tags: [pitfall, troubleshooting, docker, volume, socket-proxy, ops-panel]
code_paths:
  - gateway/app/runtime/docker_backend.py
  - scripts/verify_v2_contracts.py
updated: 2026-12-06
---

# PIT-024：Engine 的卷接口不返回占用，`?size=true` 无效，量个人卷只能起辅助容器或开 `SYSTEM=1`

> 第 13a 层做个人卷体积排行与高水位告警、第 9 层给卷占用做缓存之前必读。

## 现象与复现条件
- 经 `docker-socket-proxy` 调 `GET /volumes/<name>?size=true`：返回 `200`、`3~23 ms`，但 `UsageData` 恒为 `null`——空卷、`1` 千个文件、`5` 万个文件的卷都一样；`GET /volumes` 列表里也没有占用 `[实测值]`（2026-12-06，Docker Engine `29.8.2` / API `1.56`，`dsh-v0.2.2-rc.5` 镜像）。
- 唯一带卷占用的是 `GET /system/df?type=volume`，它在锁定的开关集下返回 `403`；开 `SYSTEM=1` 后返回 `200`、`73 ms`，`Size` 与逐文件求和完全一致 `[实测值]`。

## 根因定位
- Engine 的卷查询接口对 `size` 参数不起作用（实测 `UsageData` 恒为 `null`），占用只在全局的 `/system/df` 里汇总。`/system/df` 要开 `SYSTEM=1`，而这个开关会把 `/system/*` 整段路径放开，超出契约锁定的最小集（见 [[安全边界与个人卷红线]] §3）；它一次返回全部卷的汇总，没有只取一个卷的办法。

## 修复与防复发
- 量法用一次性的只读辅助容器，经代理 `create → start → wait → logs → remove`：镜像用 `openharness-dsh` 本体，卷只读挂到 `/home/node/.dsh`，`ReadonlyRootfs`、`CapDrop ALL`、`no-new-privileges`、网络 `none`，入口是一段 `node -e` 递归求和并调 `statfs`。全程只用到锁定开关已经放行的容器接口，`EXEC` 保持 `0`。实测空卷 `296 ms`、`1` 千文件 `349 ms`、`50,010` 个文件 / `264 MB` 为 `404 ms` `[实测值]`，顺带得到卷所在文件系统的总量与剩余量。
- 卷挂在 `/home/node/.dsh` 而不是 `/data`：新建的命名卷挂到别的路径时属主是 root，镜像里的 `node` 用户没有读权限。
- 这是每个用户一次容器创建，必须包在 `asyncio.to_thread()` 里并限频，结果缓存进 SQLite；不要在请求路径上现量，也不要为此打开 `SYSTEM=1`。
- `scripts/verify_v2_contracts.py` 的 P2-3 固定了三件事：`?size=true` 不返回占用、辅助容器在 `5` 万个文件时总耗时低于 `15` 秒且字节数精确、`/system/df` 在锁定开关下是 `403`。

## 关联笔记
- [[phase2_precheck_contracts]]
- [[PIT-012-EXEC拦截点在exec-start]]
- [[PIT-017-匿名卷泄漏]]
- [[PIT-023-锁定开关仍放行删除卷]]
- [[PIT-025-DockerDesktop的statvfs报虚拟机磁盘]]
- [[安全边界与个人卷红线]]
- [[13-受控运维面板与模板工作台层]]
