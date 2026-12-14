---
type: pitfall
layer: 10-companion
affects: [10-companion]
severity: medium
status: active
error_sig: [unknown tool, mcp__companion-fs__write_file, 'companion offline', -32000, tools/list, giving up after 10 consecutive failed reconnect attempts]
sources:
  - gateway/tests/test_layer10_live.py
tags: [pitfall, troubleshooting, companion, mcp-client, reconnect]
code_paths:
  - gateway/app/companion/bridge.py
  - gateway/app/routes/companion.py
  - gateway/tests/test_layer10_live.py
updated: 2026-12-14
---

# PIT-031：工作空间启动时伴侣不在线，DSH 一个伴侣工具都不登记，过两分半就彻底放弃

> 动内部端点对 `tools/list` 的应答、改静态 MCP 行的重连参数，或写「伴侣离线时怎么办」的说明之前必读。这是第 10 层目前最大的遗留问题，尚未修复。

## 现象与复现条件
- **现象一**：员工先开工作空间、后开伴侣（或当天根本没开）。云端模型按角色说明去调 `mcp__companion-fs__write_file`，工具结果是 DSH 自己的 `Error: unknown tool "mcp__companion-fs__write_file"`，不是设计里的那句「本地伴侣未连接：请先…」。本轮对话照常结束，不落盘，也没有任何提示告诉员工该去开伴侣。
- **现象二**：伴侣在工作空间启动约两分半之后才上线，就再也接不上——之后无论等多久，模型眼前都没有伴侣工具，调用一直是 `unknown tool`，要重启工作空间才恢复。
- 复现条件：已配对用户的工作空间在伴侣离线时启动。生产拓扑（容器化网关加 socket-proxy、`docker_network`）、真实 `@modelcontextprotocol/server-filesystem@2.4.2` 上复现 `[实测值]`（2026-12-07，Windows / Docker Desktop，见 [[live_tests_windows_docker_desktop]]）：
  - 启动时伴侣离线：第一轮模型请求拿到 `34` 个工具，没有一个来自伴侣；调用结果 `unknown tool`。
  - 伴侣在启动后 `240` 秒才首次上线：之后 `90` 秒内开了 `60` 轮新对话，工具始终没有出现，调用仍是 `unknown tool`。
  - 对照：伴侣在重试窗口内（本例是启动完成后几秒）上线，上线后 `1.2` 秒内的下一轮对话就拿到了全部 `16` 个工具，不用重启。
- **成立的一半**：伴侣在线时启动过、列出过工具，之后伴侣退出——工具仍留在模型的列表里（退出后至少 `45` 秒内都在），调用得到可读引导 `Error: 本地伴侣未连接：请先在您的电脑上启动 OpenWebHarness 伴侣并完成配对，然后重试。`，不落盘 `[实测值]`。2026-12-06 探针测的只是这一种，见 [[phase2_precheck_contracts]] P2-4。提示里的「OpenWebHarness 伴侣」自 2026-12-14 起改称「本地伴侣」，这里引的是实测时的原文。

## 根因定位
- 网关内部端点在伴侣离线时的应答没有问题本身：`initialize` 正常，`tools/list` 回 JSON-RPC 错误 `-32000 companion offline`，`tools/call` 回可读引导。问题出在 DSH 怎么读它。
- DSH 自带的 `@deepseek-ai/dsh-mcp-client@0.2.2-rc.5`（镜像内 `/app/node_modules/@deepseek-ai/dsh-mcp-client/lib/index.js` 与包内 README）把「连接后第一次 `tools/list` 失败」当作**整次连接失败**：不登记任何工具，按 `500 ms` 起步、每次翻倍、上限 `30 s` 的退避重连，连续失败 `10` 次就放弃——`0.5 + 1 + 2 + 4 + 8 + 16 + 30 × 4 ≈ 152` 秒。放弃之后不再重试，要重载插件或重启宿主（也就是重启工作空间）。
- 「成立的一半」之所以成立：连接曾经成功过，后来 `tools/list` 再失败时 DSH 保留上一代注册（README：「获取失败时保留之前的注册代」）；而网关不支持服务器主动推送，伴侣掉线 DSH 根本不知道。
- 重连参数可以在静态行里配（`reconnect.enabled` / `initialDelayMs` / `maxDelayMs` / `maxAttempts`），但调大只是让它一直重试，现象一照样存在。

## 修复与防复发
- **尚未修复**（2026-12-07）。真机用例 `gateway/tests/test_layer10_live.py::test_a_companion_that_is_offline_at_boot_still_answers_with_guidance` 以 `xfail(strict=True)` 盯着设计承诺；修好后它会因「意外通过」变红，提醒去掉标记，并把「伴侣几分钟后再上线」也补进验收。
- **当前处理（2026-12-08 用户拍板：先不改代码）**：只在门户与使用说明里提示「先开伴侣，再开工作空间」。这是约定而不是修复，顺序反了仍然会撞上，真机用例的 `xfail` 标记保留。门户提示已做（启动页 `gateway/app/templates/launching.html`）`[实测值]`。
- **启动前确认（2026-12-11）**：门户等员工主动进入工作空间，伴侣离线时先确认。选择继续进入仍会遇到该问题，真机 `xfail` 保留。页面流程见 [[12-门户焕新与统一管理后台层]] §1。
- **备选方案（未采纳，留作以后参考）**：让工具清单不依赖伴侣在不在线。伴侣在线时网关记下它报的工具清单并落库；离线启动时 `tools/list` 照常回这份清单，`tools/call` 回引导。这样 DSH 一次就连上，不进重连、也不会放弃，伴侣晚多久上线都能用。代价是要加一次迁移；伴侣升级导致清单变化时，要重启一次工作空间才换上新清单。
- **同根因的另一个触发点（2026-12-08 已修）**：伴侣在线但没有声明某个槽位（员工用 `--no-browser`，或电脑上还是只有文件功能的旧版伴侣），而云端按 `fs,browser` 两行渲染。网关现在对这个槽位回「已连接、零工具」，调用回「没有启用这项能力」的引导，DSH 不再进重连、也不会放弃；真机实测壳正常连上、文件工具照常可用。之后想让这个槽位生效，仍要重启伴侣再重启一次工作空间（网关不能主动通知 DSH 重新列工具）。
- 在修好之前，对外的说法只能是：「伴侣离线时有可读引导」仅对「先在线、后掉线」成立。
- 写文档时不要把探针原型上的一种情形写成普遍成立——这次就是因为只测了「先在线、后掉线」。

## 关联笔记
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[PIT-022-静态MCP行缺startupTimeoutMs拖住启动]]
- [[live_tests_windows_docker_desktop]]
