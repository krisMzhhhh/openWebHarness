---
type: pitfall
layer: 06-nginx
affects: [04-runtime, 06-nginx, 13-ops-template]
severity: high
status: resolved
error_sig: ['tecnativa/docker-socket-proxy:v0.3.0', not found, DOCKER_SOCKET_PROXY_IMAGE, 拉取失败]
sources:
  - docs/reports/phase2_precheck_contracts.md
tags: [pitfall, troubleshooting, socket-proxy, deploy, compose]
code_paths:
  - deploy/docker-compose.dev.yml
  - scripts/verify_v2_contracts.py
updated: 2026-12-06
---

# PIT-026：编排默认的 `tecnativa/docker-socket-proxy:v0.3.0` 标签拉不到

> 在新机器上起 `deploy/docker-compose.dev.yml`、改 socket-proxy 镜像标签、做离线包或生产编排之前必读。

## 现象与复现条件
- `deploy/docker-compose.dev.yml` 把 socket-proxy 镜像写成 `${DOCKER_SOCKET_PROXY_IMAGE:-tecnativa/docker-socket-proxy:v0.3.0}`。在没预先拉好镜像的机器上 `docker pull` 这个标签会失败：`…v0.3.0: not found` `[实测值]`（2026-12-06，Docker `29.8.2`）。
- 开发机上一直没暴露，是因为本地早就有 `tecnativa/docker-socket-proxy:latest`（id `sha256:be1ac64f33bd…`，HAProxy `3.4.7`）。探针脚本遇到拉取失败时会退回这个本地标签，所以 P2-3 照样跑通 `[实测值]`。

## 根因定位
- Docker Hub 上没有 `v0.3.0` 这个标签；能拉到的有 `latest`、`3.4`、`lts`、`v0.4.2`、`v0.5.0` 等 `[实测值]`。默认值写的标签与上游实际发布对不上。

## 修复与防复发
- 已解决（2026-12-06，用户决定锁固定标签）：上游编号标签最高只到 `v0.5.0`，`latest` 与 `lts` 是同一条每日重建的浮动线，本机那个 `latest` 是 11-17 的旧构建、已无标签指向它。`deploy/docker-compose.dev.yml` 与 `docker/dsh/versions.env` 的默认值改为 `tecnativa/docker-socket-proxy:lts@sha256:2f1c79c16e1fb537eefaa200fb0a849a2c0356b73222f94cde252fa9de8dcfc4`（HAProxy `3.4.9`），并在该镜像上复验通过：一期十项全过（`EXEC` 拦截 `403`）与二期六项 `49` 条断言全过（`DELETE /volumes` 仍 `204`、`/system/df` 仍 `403`）`[实测值]`。升级只改 digest；规则回写在 [[安全边界与个人卷红线]] §3。
- 一期实测锁定的开关行为（`EXEC=0` 的拦截点等）是在 `latest` / HAProxy `3.4.7` 上测的，换标签后重跑 `scripts/verify_dsh_contract.py` 与 `scripts/verify_v2_contracts.py` 确认。
- `scripts/verify_v2_contracts.py` 的 P2-3 会把实际使用的代理镜像与回退原因写进报告的 `socket_proxy_image`，回退发生时能在报告里看到。

## 关联笔记
- [[phase2_precheck_contracts]]
- [[capacity_and_security]]
- [[安全边界与个人卷红线]]
- [[PIT-012-EXEC拦截点在exec-start]]
- [[PIT-023-锁定开关仍放行删除卷]]
