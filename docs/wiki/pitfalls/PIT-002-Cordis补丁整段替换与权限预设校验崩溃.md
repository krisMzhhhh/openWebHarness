---
type: pitfall
layer: 03-presets
status: active
error_sig:
  - composed sandbox and approval defaults match no preset
  - providers is now a dict keyed by provider route
  - gateway/arguments-invalid
  - missing "_request"
  - /exec/
sources:
  - docs/capacity_and_security.md
  - docs/raw/openWebHarness-v1.md#4.4
  - docs/raw/openWebHarness-v1.md#5.1
tags: [pitfall, cordis-patch, presets, permissions, plugin-market, socket-proxy, dsh]
code_paths:
  - docker/dsh/entrypoint.sh
  - gateway/app/presets/injector.py
  - gateway/app/runtime/activity.py
  - scripts/verify_dsh_contract.py
updated: 2026-12-04
---

# PIT-002：第 0 步实测新发现的 5 个协议与配置暗坑（2026-12-04 实测）

> 在 `openharness-dsh:dsh-v0.2.2-rc.5`（Docker `29.8.2` / WSL2）运行 `scripts/verify_dsh_contract.py` 时实测捕获的 5 个关键陷阱，第 3/4/7 层编码时必须严格规避。

## 1. `--patch` 参数顺序错位会被当作 Web 子参数报错
- **现象**：将 `--patch /etc/openharness/cordis.patch.yml` 追加在 `--no-open --host ...` 之后时，`dsh-web-app` 报未知选项退出。
- **根因**：DSH CLI 语法为 `dsh [--profile] <name> [launcher-options] [app-args...]`，`--patch` 属于 Launcher 层选项 `[实测值]`。
- **解法**：`docker/dsh/entrypoint.sh` 必须将 `--patch "$DSH_PATCH_FILE"` 紧跟在 `web` 之后、`--no-open` 之前。

## 2. `cordis.patch.yml` 对同 `id` 节点是「整段替换 `config`」而非深度合并
- **现象**：补丁只写部分子字段会冲掉该插件在基础层声明的其他必填键；若向 `llm-pi-ai.config.providers` 传入数组则直接抛错 `providers is now a dict keyed by provider route` `[实测值]`。
- **解法**：每个 `- id: <target>` 补丁必须完整声明其 `config` 对象；`llm-pi-ai` 的 `providers` 必须按路由名作字典 Key。同时严禁直接 patch `preset-standard` 来改 Skills 目录（会冲掉 180 行内置工具树），统一改用环境变量 `DSH_BUNDLED_SKILL_DIR=/etc/openharness/skills` 只读挂载 `[实测值]`。

## 3. 单独改 `danger-full-access` + `approval: ask` 会触发启动崩溃
- **现象**：仅设置 `sandbox-policy.config.mode: danger-full-access` 与 `approval.config.policy: ask` 时，DSH 启动即崩溃：`Error: permission: composed sandbox and approval defaults match no preset; configure defaultPreset explicitly` `[实测值]`。
- **根因**：`@deepseek-ai/dsh-permission-presets` 启动时反查 `(sandbox, approval)` 组合是否命中预设表，内置表仅有 `(danger-full-access, never)`，未命中即推导为保留字 `custom` 并拒绝启动。
- **解法**：必须三段配套——同时在 `id: permission` 的 `config.presets` 中新增 `container-guarded: { sandbox: danger-full-access, approval: ask }` 并设 `defaultPreset: container-guarded`（完整模板见 [[capacity_and_security]]）。

## 4. 默认 `web` Profile 未挂载插件市场，且 `session/list` 缺 `_request` 仍返 HTTP `200`
- **现象**：① 直接在 `cordis.patch.yml` 写 `- id: plugin-market` 无效（默认 `web` 未加载该插件）；② `POST /api/session/list` 传 `{"args":{}}` 时 HTTP 状态码仍为 `200`，但包络内 `result.ok: false`（`gateway/arguments-invalid: missing "_request"`）`[实测值]`。
- **解法**：① 插件市场须用 `- insert:` 同时插入 `@deepseek-ai/dsh-plugin-market` 与 `@deepseek-ai/dsh-client-ui-plugin-market`；② 第 7 层 `activity.py` 解析 `session/list` 必须强校验 `result.get("ok") is True`，否则一律返回 `None`（Fail-Closed 跳过休眠）。

## 5. `docker-socket-proxy` 设 `EXEC=0` 时拦截点在 `/exec/<id>/start`
- **现象**：开启 `CONTAINERS=1` + `POST=1` + `EXEC=0` 时，调 `POST /containers/<id>/exec` 仍返回 `201 Created` `[实测值]`。
- **根因**：HAProxy 按 URL 前缀匹配，创建 exec 实例走 `/containers/` 前缀，真正启动进程走 `POST /exec/<exec_id>/start`（实测返回 **`403 Forbidden`**）。
- **解法**：安全验收单测必须校验 `POST /exec/<exec_id>/start == 403`，切勿误判 `EXEC=0` 失效。

## 关联笔记
- [[00-编码前十项实测清单]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[DSH协议与代理契约]]
- [[安全边界与个人卷红线]]
