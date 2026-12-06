---
type: pitfall
layer: 07-reaper
affects: [07-reaper, 09-base-v2, 13-ops-template]
severity: medium
status: active
error_sig: [gateway/arguments-invalid, 'missing "_request"', session/list, result.ok]
sources:
  - docs/reports/capacity_and_security.md
  - docs/wiki/pitfalls/PIT-002-Cordis补丁整段替换与权限预设校验崩溃.md#4
tags: [pitfall, troubleshooting, session-list, reaper, dsh]
code_paths:
  - gateway/app/runtime/activity.py
  - gateway/app/runtime/reaper.py
updated: 2026-12-06
---

# PIT-011：`session/list` 缺 `_request` 时 HTTP 仍返 `200`，必须看 `result.ok`

> 凡是用 `POST /api/session/list` 判断忙闲的代码都要读：第 7 层回收器，以及二期的 LRU 腾位和滚动休眠。

## 现象与复现条件
- `POST /api/session/list` 传 `{"args":{}}` 时，HTTP 状态码仍是 `200`，但包络里 `result.ok: false`，报 `gateway/arguments-invalid: missing "_request"` `[实测值]`（2026-12-04）。

## 修复与防复发
- 解析 `session/list` 必须强校验 `result.get("ok") is True`，否则一律当作没读到答案（Fail-Closed，跳过休眠）。
- 正确载荷与判定细则见 [[DSH协议与代理契约]] 第 4 节；实现是 `gateway/app/runtime/activity.py` 的 `parse_session_list`。

## 关联笔记
- [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]
- [[DSH协议与代理契约]]
- [[07-08-回收治理与离线交付层]]
- [[09-二期前置实测与数据弹性底座层]]
