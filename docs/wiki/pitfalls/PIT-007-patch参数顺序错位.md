---
type: pitfall
layer: 03-presets
affects: [03-presets, 09-base-v2, 10-companion]
severity: high
status: active
error_sig: [--patch, 未知选项, dsh-web-app, launcher-options]
sources:
  - docs/reports/capacity_and_security.md
  - docs/raw/openWebHarness-v1.md#4.4
  - docs/wiki/pitfalls/PIT-002-Cordis补丁整段替换与权限预设校验崩溃.md#1
tags: [pitfall, troubleshooting, cordis-patch, dsh, entrypoint]
code_paths:
  - docker/dsh/entrypoint.sh
  - scripts/verify_dsh_contract.py
updated: 2026-12-06
---

# PIT-007：`--patch` 放错位置会被当成 Web 子参数，DSH 报未知选项退出

> 改 `docker/dsh/entrypoint.sh` 的启动命令前必读。2026-12-04 第 0 步实测发现，发现记录在 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]。

## 现象与复现条件
- 把 `--patch /etc/openharness/cordis.patch.yml` 追加在 `--no-open --host ...` 之后，`dsh-web-app` 报未知选项退出。

## 根因定位（2026-12-04 实测，`openharness-dsh:dsh-v0.2.2-rc.5`，Docker `29.8.2` / WSL2）
- DSH CLI 语法为 `dsh [--profile] <name> [launcher-options] [app-args...]`，`--patch` 属于 Launcher 层选项 `[实测值]`。

## 修复与防复发
- `docker/dsh/entrypoint.sh` 把 `--patch "$DSH_PATCH_FILE"` 紧跟在 `web` 之后、`--no-open` 之前。现有实现是 `launcher_args="--patch $DSH_PATCH_FILE"`，再 `exec node /app/lib/bin.js web $launcher_args --no-open ...`。
- 二期若在容器内合成补丁文件，合成产物同样只能接在 `web` 之后。

## 关联笔记
- [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]
- [[PIT-008-补丁整段替换config]]
- [[01-03-底座认证与预设注入层]]
- [[ADR-003-容器即边界与零改源码审批]]
