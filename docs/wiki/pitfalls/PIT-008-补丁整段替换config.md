---
type: pitfall
layer: 03-presets
affects: [03-presets, 09-base-v2, 10-companion, 11-metering, 12-admin-ui, 13-ops-template]
severity: high
status: active
error_sig: ['providers is now a dict keyed by provider route', 整段替换, 必填键, cordis.patch.yml, mcp-manager]
sources:
  - docs/reports/capacity_and_security.md
  - docs/raw/openWebHarness-v1.md#4.4
  - docs/raw/openWebHarness-v1.md#5.1
  - docs/wiki/pitfalls/PIT-002-Cordis补丁整段替换与权限预设校验崩溃.md#2
tags: [pitfall, troubleshooting, cordis-patch, presets, mcp, dsh]
code_paths:
  - gateway/app/presets/injector.py
  - docker/dsh/entrypoint.sh
  - scripts/verify_dsh_contract.py
updated: 2026-12-06
---

# PIT-008：`cordis.patch.yml` 对同 `id` 节点是整段替换 `config`，不是深度合并

> 凡是生成或修改 `cordis.patch.yml` 的层都要读：第 3 层，以及二期第 9~13 层。

## 现象与复现条件
- 补丁只写部分子字段，会冲掉该插件在基础层声明的其他必填键。
- 向 `llm-pi-ai.config.providers` 传入数组，直接抛错 `providers is now a dict keyed by provider route` `[实测值]`。

## 根因定位（2026-12-04 实测）
- `--patch` 对已有 `id` 的条目是整段替换 `config`，不做字段级合并。
- `mcp-manager` 也一样：镜像内 `dsh-mcp-manager` 的 README 写明，profile 的 `cordis.patch.yml` 会替换该条目完整的 `servers` 映射，需要局部编辑并保留继承的服务器时要用 Settings `[上游文档核实]`（2026-12-06 只读盘点）。

## 修复与防复发
- 每个 `- id: <target>` 补丁必须完整声明其 `config` 对象；`llm-pi-ai` 的 `providers` 必须按路由名作字典 Key。
- 严禁直接 patch `preset-standard` 来改 Skills 目录（会冲掉 180 行内置工具树），统一改用环境变量 `DSH_BUNDLED_SKILL_DIR=/etc/openharness/skills` 只读挂载 `[实测值]`。
- 现有实现：`gateway/app/presets/injector.py` 的 `render_cordis_patch` 一次输出全部段落，每段都是完整的 `config`。
- 二期注意（2026-12-06 实测，[[phase2_precheck_contracts]] P2-1）：补丁与个人配置谁覆盖谁已有定论——分层从低到高是 bundle 层 → 个人卷 profile 补丁 → home 级补丁 → `--patch`，补丁独占 `mcp-manager.config` 后个人条目全部失效、写入被拒。所以平台 MCP 改走 `insert` 静态行，不去合并 `servers` 映射；详见 [[PIT-028-补丁独占条目时设置写入覆盖个人行]]。

## 关联笔记
- [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]
- [[PIT-007-patch参数顺序错位]]
- [[PIT-009-沙箱审批预设不匹配启动崩溃]]
- [[01-03-底座认证与预设注入层]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
