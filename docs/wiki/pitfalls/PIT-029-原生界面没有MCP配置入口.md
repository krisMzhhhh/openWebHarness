---
type: pitfall
layer: 09-base-v2
affects: [09-base-v2, 10-companion, 12-admin-ui]
severity: medium
status: active
error_sig: [内置插件配置, MCP 服务器管理, autoGenerate, mcp-manager, 没有设置页, 无法添加 MCP]
sources:
  - docs/reports/phase2_precheck_contracts.md
tags: [pitfall, troubleshooting, dsh, mcp, ui, planning]
code_paths:
  - scripts/verify_v2_contracts.py
updated: 2026-12-06
---

# PIT-029：`dsh-v0.2.2-rc.5` 的原生网页界面没有添加 MCP 服务器的入口

> 规划「员工自建个人 MCP」的入口（第 12 层门户、第 9 层 MCP 落位、第 10 层伴侣说明）之前必读，别按「用户在设置里加一条」去设计。

## 现象与复现条件
- 在真实前端里逐处查看 `[实测值]`（2026-12-06，`dsh-v0.2.2-rc.5` 的 `web` 配置档）：
  - 插件页「内置插件配置」只有子智能体、网页搜索与获取、Agent 循环、终端四项；
  - 实验性插件列表（`12` 项）里没有 MCP；
  - 「设置 → 内置插件」里 `include:mcp-manager`（「MCP 服务器管理」）只是一张只读卡片，展开只显示完整名称、配置状态、运行状态。
- `settings/describe` 里 `mcp-manager` 标着 `autoGenerate: true`（文档含义是「没有自定义页面就生成一页」），但并没有页面生成出来。
- `web` 配置档一共挂了 `10` 个 `dsh-client-ui-settings-*` 包，没有一个是 MCP 配置页；所有客户端界面包里没有一个提到 `mcp-manager` `[实测值]`。

## 根因定位
- 上游在这个版本只给 MCP 准备了程序化入口：`settings/update`（`ns: mcp-manager`）与「已安装插件注册的服务器」。镜像内 README 里「需要局部编辑并保留继承的服务器时要用 Settings」这句话，按实测应理解为这层接口——界面里并没有这样的页面（前半句是实测，后半句是据此的推断）。

## 修复与防复发
- **已拍板（2026-12-06，用户决定）：二期不做员工自建个人 MCP 的门户页面，只保留底层能力**——`mcp-manager` 留在个人层，以后随时能接。开放自助 URL 还要额外审 SSRF 与凭据边界，等有明确刚需再评估（见 [[ADR-004-内置LLM计量代理与纯文本预设快照]] 决策 2）。
- 不要因为 `autoGenerate: true` 就以为某天会出现页面；升级 DSH 后用 `scripts/verify_v2_contracts.py` 的 P2-1 复验（它断言当前镜像没有任何 MCP 设置页，上游补上页面时这条会失败，提醒回来改门户规划）。
- 给员工写说明时不要指向「设置里的 MCP 页面」。

## 关联笔记
- [[phase2_precheck_contracts]]
- [[PIT-028-补丁独占条目时设置写入覆盖个人行]]
- [[PIT-010-插件市场未挂载]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[12-门户焕新与统一管理后台层]]
- [[09-二期前置实测与数据弹性底座层]]
