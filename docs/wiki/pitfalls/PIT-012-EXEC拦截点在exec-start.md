---
type: pitfall
layer: 06-nginx
affects: [04-runtime, 06-nginx, 13-ops-template]
severity: high
status: active
error_sig: ['/exec/', 403 Forbidden, 201 Created, EXEC=0, docker-socket-proxy]
sources:
  - docs/reports/capacity_and_security.md
  - docs/wiki/pitfalls/PIT-002-Cordis补丁整段替换与权限预设校验崩溃.md#5
tags: [pitfall, troubleshooting, socket-proxy, security, exec]
code_paths:
  - deploy/docker-compose.dev.yml
  - scripts/verify_dsh_contract.py
updated: 2026-12-06
---

# PIT-012：`docker-socket-proxy` 设 `EXEC=0` 时，拦截点在 `/exec/<id>/start`

> 做安全验收、改 socket-proxy 开关、评估“保持 `EXEC=0` 的终端”这类方案前必读。

## 现象与复现条件
- 开启 `CONTAINERS=1` + `POST=1` + `EXEC=0` 时，调 `POST /containers/<id>/exec` 仍返回 `201 Created` `[实测值]`（2026-12-04）。

## 根因定位
- HAProxy 按 URL 前缀匹配，创建 exec 实例走 `/containers/` 前缀，真正启动进程走 `POST /exec/<exec_id>/start`（实测返回 **`403 Forbidden`** `[实测值]`）。

## 修复与防复发
- 安全验收单测必须校验 `POST /exec/<exec_id>/start == 403`，切勿因为创建 exec 返回 `201` 就误判 `EXEC=0` 失效。

## 关联笔记
- [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]
- [[安全边界与个人卷红线]]
- [[capacity_and_security]]
