---
type: report
updated: 2026-12-06
---

# 二期前置六项探针实测报告（`docs/reports/phase2_precheck_contracts.md`）

- **实测日期**：2026-12-06
- **实测环境**：Windows 宿主机上的 Docker Engine `29.8.2`（Docker Desktop，API `1.56`，WSL2 内核 `6.18.58.1-microsoft-standard-WSL2`，`32` 逻辑核，`15.5 GiB` 内存）；宿主机 Node `v26.14.0` `[实测值]`
- **被测制品**：`openharness-dsh:dsh-v0.2.2-rc.5`（镜像 id `sha256:c79bf385b640…`）；`openharness-gateway:dev`（仅 P2-3 的 `statvfs`）
- **复验脚本**：`uv run --python 3.12 --no-project scripts/verify_v2_contracts.py --mcp-node-modules <含两个原装 MCP 包的 node_modules> --json-out <报告.json>`（脚本只用 Python 标准库，可加 `--only P2-1,P2-5` 单跑）。前提：`openharness-dsh:dsh-v0.2.2-rc.5` 已在本机；P2-4 要用 `@modelcontextprotocol/server-filesystem@2.4.2` 与 `@playwright/mcp@0.0.86`，不给 `--mcp-node-modules` 时脚本会自己 `npm install`（要联网）；P2-3 要用 socket-proxy 镜像，拉不到时退回本地已有的 `latest`。最终版连跑两遍，六项全 `PASS`，`49` 条断言全过，单遍约 `2` 分钟 `[实测值]`
- **与生产代码的差别**：反向 WSS 桥、计量旁路代理、模型端点都是探针里的最小原型（本地 OpenAI 兼容测试桩），不是第 10、11 层要交付的网关代码；结论只说明 DSH 这一侧的行为
- **辅助条件**：P2-4 用原装 `@modelcontextprotocol/server-filesystem@2.4.2` 与 `@playwright/mcp@0.0.86`（无头、独立 Profile 的 Edge）；前端呈现用应用内浏览器打开真实 DSH 页面逐项查看

---

## 一、六项探针逐项结论（全部 `[实测值]`，2026-12-06）

| 编号 | 验证项 | 实测数据与结论 |
| :--- | :--- | :--- |
| **P2-1** | 个人卷 MCP 与 `--patch` 叠加（`7` 条断言） | ① 不带补丁时，`settings/update`（`ns: mcp-manager`）把个人服务器写进个人卷的 `/home/node/.dsh/profiles/web/cordis.patch.yml`（`- id: mcp-manager` → `config.servers`），即时生效、重启保留，不产生 home 级补丁。② 一期形态补丁独占 `mcp-manager.config.servers` 时：舰队只剩平台条目，个人条目全部消失；写入被拒 `settings/rejected`（`Configuration for "mcp-manager" is overridden by a home patch or command-line overlay`）；`--dump-config` 标注 `patched by /home/node/.dsh/profiles/web/cordis.patch.yml, /etc/openharness/cordis.patch.yml`；`settings/describe` 毫无预告（`value` 是补丁值，`base` 为空，`user` 仍列出已被忽略的个人条目）。③ **静态行方案成立**：补丁用 `insert` 写 `@deepseek-ai/dsh-mcp-client` 行（`serverName` / `transport: streamable-http` / `url` / `headers`），工具到达模型（`mcp__corp-kb__*` 共 `16` 个），个人写入照常成功并与原有条目合并，重启保留；个人条目重名时写入被接受但加载失败（`serverName "corp-kb" is already in use by another mcp-client instance`，平台胜出）；`mcpManager/watch` 不列静态行。④ **与补丁等值的写入会被接受，并把个人卷里的个人行整段改写成补丁的值**（连同补丁里的令牌一起落盘）；之后不带补丁启动的容器热加载后直接从个人层跑平台条目，个人条目不复存在。⑤ `web` 配置档自带 `10` 个 `dsh-client-ui-settings-*` 页面包，没有一个是 MCP 配置页。 |
| **P2-2** | `/api/remote.mux` 终端控制器（`10` 条断言） | 一元接口 `terminal/{environment,shells,list,create,rename,close}` 走 `POST /api/<method>`；`environment` → `{cwd: /home/node/.dsh/workspace, maxInputBytes: 65536, maxBufferedBytes: 2097152, maxCols: 500, maxRows: 200, scrollback: 1000}`；shell 为 `/bin/bash -i`；`create` 幂等，返回 `{id, shell, title, cwd, cols, rows, state: running, exitCode: null, origin: user, control: user}`。流式 `terminal/attach` 首帧 `{type: snapshot, sequence, screen, info, writable: true, inputWindow: {maxBytes: 262144, frameOverheadBytes: 41}}`，上行 `{type: write | resize, sequence, data}` 回 `{type: ack, sequence}`，输出为 `{type: output, data}`；终端以 `uid 1000` 运行。围栏：未知会话 → `session/not-found`；跨会话改名或附着 → `terminal/unavailable`；非法 id → `gateway/internal: Invalid terminal identity`；已关闭的 id 不能再附着或重建。配额 `8`，第 `9` 个 → `terminal/limit-reached {limit: 8}`。心跳：每 `2` 秒一个 ping，`6` 秒空闲收到 `3` 个；不回 pong 的一端约 `5` 秒（`2` 个周期）后被断开。协议围栏：`end` 之后再发上行 → `gateway/protocol: Remote stream uplink item after end`（只废这一条流）；同一 `streamId` 重复 `open` → 整条 socket 以 `1008` 关闭。 |
| **P2-3** | 卷与宿主机空间采集（`4` 条断言） | `GET /volumes/<name>?size=true` 返回 `200`、`3~23 ms`，但 `UsageData` 恒为 `null`（空卷、`1` 千文件、`5` 万文件都一样）；`/volumes` 列表也不带占用。`/system/df?type=volume` 在锁定开关下 `403`；加 `SYSTEM=1` 后 `200`、`73 ms`，`Size: 263987200`，与逐文件求和完全一致。**辅助容器量法**（经代理 create → start → wait → logs → remove，卷只读挂载、`ReadonlyRootfs`、`CapDrop ALL`、`no-new-privileges`、网络 none，全程不开 `EXEC`）：空卷 `296 ms`，`1` 千文件 `349 ms`，`50,010` 个文件 / `264 MB` 为 `404 ms`，顺带得到卷所在文件系统的总量与剩余量。**`DELETE /volumes/<name>` 在锁定开关下返回 `204`，卷真的被删**。网关镜像 `statvfs`：宿主机绑定挂载反映 Windows 盘（总 `465.45 GiB`、剩余 `358.57 GiB`，写入 `256 MiB` 后剩余恰好少 `0.25 GiB`，约 `108 µs` 一次）；命名卷与容器 `/tmp` 报的是 Docker 虚拟机磁盘（总 `1006.85 GiB`、剩余 `949.85 GiB`，约 `1 µs` 一次）。socket-proxy：编排默认的 `tecnativa/docker-socket-proxy:v0.3.0` 拉不到（`not found`），本次落到本地已有的 `latest`。 |
| **P2-4** | 伴侣反向 WSS → 标准 MCP 全链路（`8` 条断言） | 容器内静态 MCP 行 → 网关内部 `streamable-http` 端点 → 反向 WS → 员工机上的原装子进程，全程打通：舰队 `connected`，`server-filesystem` `16` 个工具、`@playwright/mcp` `25` 个；`tools/list` 往返 `6.8 ms`，`read_file` `5.4 ms`。令牌伪造 → `403`，正确令牌 `200`。写护栏拦下 `write_file` 写 `.bat` / `.EXE`、`move_file` 改名成 `.sh`、`edit_file` 改 `.ps1`、路径越界（均 `isError: true`），磁盘上无任何落盘，被保护的正常文件原样保留。**云端智能体在员工机上写出了文件**（`0.64` 秒、`2` 次智能体请求，事件 `tool/call` → `tool/result`），**并驱动了员工机上的无头 Edge**（`browser_navigate` + `browser_evaluate`，`1.59` 秒、`3` 次请求）。伴侣离线：工具结果为 `Error: 本地伴侣未连接：请先在您的电脑上启动 OpenWebHarness 伴侣并完成配对，然后重试。…`（`isError: true`），本轮对话正常结束，不产生文件。 |
| **P2-5** | 计量流尾 `usage` 与 `429`（`11` 条断言） | DSH 在 `assistant/message` 的 `data.usage` 记 `{inputTokens: 1134, outputTokens: 56, totalTokens: 1290, cacheReadTokens: 100}`——上游给的是 `prompt_tokens: 1234`，其中 `100` 个缓存命中被扣出输入数（`1234 − 100 = 1134`），总数照抄。直连与经旁路代理结果逐字相同；旁路代理读到上游原始值，自身从不改流。DSH 只发 `stream: true` + `stream_options.include_usage: true`，从不发 `stream: false`。每一轮另有一次不带工具的辅助请求（生成会话标题，事件 `session/title-llm-request`）。配额矩阵见下表。重试策略 `["normal",5,["EMPTY_RESPONSE","RATE_LIMIT","SERVER","TIMEOUT","TRANSPORT"],500,10000,0.1]`：`5` 次、起点 `500 ms`、上限 `10 s`、抖动 `0.1`，实测等待 `463 / 1002 / 2060 / 4242 / 8124 ms`；`QUOTA` 与 `AUTH` 不重试。**重试进行期间 `session/list` 如实返回 `running: true`，结束后 `false`。** |
| **P2-6** | 每用户动态配置合成补丁（`9` 条断言） | 现有渲染器（`gateway/app/presets/injector.py` 的 `_Dumper`）按用户出补丁：`!!js` 标签保留、各人拿到自己的伴侣地址、补丁里没有别人的令牌。Alice（伴侣已配对）启动 `2.42` 秒，两条静态行同步后共 `32` 个工具到达模型；Bob（无人配对）启动 `2.23` 秒、零工具，他的令牌打 Alice 的端点 → `403`。补丁不存字面令牌、用 `Authorization: !!js "'Bearer ' + process.env.OPENHARNESS_COMPANION_TOKEN"` 从环境变量取，同样 `32` 个工具，`--dump-config` 原样输出 `disabled: !!js`。线上握手：`server/discover`（`_meta` 里协议版本 `2026-07-28`，`clientInfo: dsh-mcp-client 0.0.1`）→ 桥回 `-32601` → 客户端退回 `initialize`（`protocolVersion: 2025-11-25`）→ `notifications/initialized` → `tools/list`，之后的调用带 `Mcp-Session-Id`。**启动与超时**：静态行不写 `startupTimeoutMs` 时，`6` 秒才应答的端点把启动拖到 `6.19` 秒；写 `startupTimeoutMs: 4000` 后，`22` 秒才应答的端点只让启动等 `6.04` 秒，端点恢复前没有工具，恢复后两条行自动重连（启动后 `18.96` 秒），新旧会话都能看到 `32` 个工具。**容器内 YAML 往返**：`yaml 2.9.1` 默认解析再序列化，`!!js` 标签被静默丢弃；`js-yaml 4.3.2` 直接报 `unknown tag !<tag:yaml.org,2002:js>`。 |

### P2-5 配额矩阵（DSH 的分类与耗时）

| 上游响应 | 智能体请求数 | `llm/retry` | 耗时 | 最终失败码 |
| :--- | :---: | :---: | :--- | :--- |
| `429` JSON，只有中文（`rate_limit_error` / `rate_limit_exceeded`） | `6` | `5` | `16.05 s` | `RATE_LIMIT` |
| `429` JSON，`type` 与 `code` 为 `insufficient_quota` | `1` | `0` | `0.05 s` | `QUOTA` |
| `429` `text/plain`，中文句子加英文 `quota exceeded` | `1` | `0` | `0.07 s` | `QUOTA` |
| `502` 转述上游的 `insufficient_quota` | `1` | `0` | `0.07 s` | `QUOTA` |
| `403` JSON，`insufficient_quota` | `1` | `0` | `0.09 s` | `AUTH` |

---

## 二、前端呈现（应用内浏览器打开真实 DSH 页面，`[实测值]`，2026-12-06）

- **配额超限（`QUOTA`）**：分隔线「处理失败」+ 红色一行「本轮运行失败 当前请求的额度已用尽」，右侧标签 `QUOTA`，另有一条轻提示「当前请求的额度已用尽」。上游原文不展示——`429` JSON 与 `text/plain` 两种触发方式界面完全一样，文案只由失败码决定。没有「继续生成」按钮。
- **限流（`RATE_LIMIT`，即普通 `429` 被重试 `5` 次后）**：运行中显示「正在重试模型请求（3/5） · 2s」，侧栏会话标「进行中」；结束后显示「已重试模型请求（5/5） · 9s」和红色一行「本轮运行失败 429: {…上游原始 JSON…}」，右侧标签 `RATE_LIMIT`，并出现「继续生成」按钮。
- **设置页没有 MCP 入口**：插件页「内置插件配置」只有子智能体、网页搜索与获取、Agent 循环、终端四项，实验性插件列表里也没有 MCP；「设置 → 内置插件」里 `include:mcp-manager`（「MCP 服务器管理」）只是一张只读卡片（完整名称 / 配置状态 / 运行状态）。`settings/describe` 里 `mcp-manager` 标着 `autoGenerate: true`，但 `web` 配置档没有为它生成页面。
- **保存被拒时长什么样**（用真实存在的「终端」页做对照：补丁独占 `bash-sandbox.config`）：事先没有任何提示；点「保存」后页面保留用户填的值，只在表单下方显示一行「本部署没有接受这些值，已保留供你修改。」，不显示服务端的英文原因，个人卷没有任何写入。同一入口上，`settings/update` 与 `settings/mutate` 都返回 `settings/rejected`；写入与生效值相同的内容则返回 `ok: true`。
- **首次打开**：关掉「预览版说明」弹窗这一下，就会往个人卷的 profile 补丁写入 `ui-settings-general.welcomeNoticeVersion: 2026-09-28.1`；随后提示「无法创建默认工作区」，要用户经应用内目录选择器手动选目录。

---

## 三、本次没有覆盖的（保持 `[待实测]`）

- 共享网桥下「用户容器 → 另一用户容器 `:3080`」是否可达（需要目标 Ubuntu 宿主机，见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]）。
- 真实模型网关下的长对话与真实工具调用型长任务（本次 `running: true` 是在测试桩模型的重试退避期间读到的）。
- `@playwright/mcp` 默认 Profile 是否继承员工日常浏览器的内网 SSO 登录态（本次用的是 `--headless --isolated`）。
- 生产网关代码（第 10、11 层）自身的性能与多用户并发。
