---
type: pitfall
layer: 03-presets
status: superseded
sources:
  - docs/reports/capacity_and_security.md
  - docs/raw/openWebHarness-v1.md#4.4
  - docs/raw/openWebHarness-v1.md#5.1
tags: [pitfall, batch-index]
code_paths:
  - docker/dsh/entrypoint.sh
  - gateway/app/presets/injector.py
  - gateway/app/runtime/activity.py
  - scripts/verify_dsh_contract.py
updated: 2026-12-06
---

# PIT-002：第 0 步实测发现的 6 个协议与配置暗坑（批次索引）

> 已被下面 6 篇取代，本页只留作旧链接的跳转，不再更新。2026-12-04 在 `openharness-dsh:dsh-v0.2.2-rc.5`（Docker `29.8.2` / WSL2）运行 `scripts/verify_dsh_contract.py` 时一次捕获，完整数据见 [[capacity_and_security]]。复验：`uv run --python 3.12 --no-project scripts/verify_dsh_contract.py`。

- [[PIT-007-patch参数顺序错位]]
- [[PIT-008-补丁整段替换config]]
- [[PIT-009-沙箱审批预设不匹配启动崩溃]]
- [[PIT-010-插件市场未挂载]]
- [[PIT-011-session-list缺request仍返200]]
- [[PIT-012-EXEC拦截点在exec-start]]

## 关联笔记
- [[00-编码前十项实测清单]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
