---
name: openharness-kb
description: OpenWebHarness 仓库知识库唯一操作手册。说明每个文档回答什么问题、冷启动读什么、怎么检索与写回、Frontmatter 规范、坑笔记怎么写、防断链与 lint 体检。
---

# openharness-kb — OpenWebHarness 知识库操作手册（唯一真源）

本文件是 `docs/` Obsidian Vault 协作流程的**唯一规范来源**。`AGENTS.md`、`README.md` 和各汇总文件只留指针，不重复这里的规则。底层调用官方 Obsidian CLI（Obsidian v1.12+）和零依赖封装脚本 `scripts/kb.py`。

## 一、每个文件回答什么问题

| 文件 / 目录 | 回答的问题 | 谁写、何时写 | 约束 |
| :--- | :--- | :--- | :--- |
| `AGENTS.md` | Agent 的底线是什么 | 人，规则变化时 | 约 30 行 |
| `.agents/skills/openharness-kb/SKILL.md` | 知识库怎么操作 | 人，规则变化时 | 本文件 |
| `README.md` | 人怎么上手仓库 | 人 | 知识库部分只留指针 |
| `docs/status.md` | 现在在哪、下一步做什么 | 完成工作的人或 Agent，收尾时 | 50 行以内 |
| `docs/index.md` | 有哪些笔记 | 新增或更名笔记的人或 Agent；坑表由 `kb.py sync` 生成 | 100 行以内，每篇一行 |
| `docs/log.md` | 什么时候改了什么 | 完成工作的人或 Agent，收尾时追加 | 只追加 |
| `docs/reports/` | 实测数据和盘点结果 | 做实测的人或 Agent，测完归档 | 写完不再改 |
| `docs/raw/` | 最初的方案原文 | 只有用户明确要求时才新增 | 只读 |
| `docs/wiki/contracts/` | 哪些规则必须一直成立 | 发现或修正不变量时 | 150 行以内 |
| `docs/wiki/decisions/` | 为什么这样决定 | 拍板新决定时 | 150 行以内 |
| `docs/wiki/layers/` | 每层做什么、怎么验收、动手前读哪些坑 | 开发某一层的前后 | 150 行以内 |
| `docs/wiki/pitfalls/` | 踩过什么坑、怎么防 | 每踩一个新坑 | 一坑一篇 |

三条不变的原则：

1. **一个文件只回答一个问题。** 进度和合入状态只写在 `docs/status.md`：`index.md` 和开发卡的标题不写“已完成”。
2. **一条事实只陈述一次。** 规则写进契约，决策背景写进 ADR，排障过程写进坑笔记，其余地方留一行指针。坑的严重度和影响层只写在坑笔记的 Frontmatter 里；地图坑表和各开发卡的“动手前必读的坑”由 `python scripts/kb.py sync` 从 Frontmatter 生成，不要手工编辑。
3. **每一篇笔记都在地图上。** 新笔记必须登记进 `docs/index.md`，`kb.py lint` 会检查。某一类超过 20 篇（不计已取代的）时，把这一类拆成它自己的索引页（文件名以 `索引-` 开头，放在该目录下），`index.md` 里只留一行。坑表的索引页由 `kb.py sync` 自动建（`wiki/pitfalls/索引-踩坑.md`），其他类手工建。

## 二、环境与降级

- **连通性检查**：不确定 CLI 状态时先运行 `python scripts/kb.py status`：`Vault Path` 是当前工作树的 `docs/`，`Vault Ref` 是本次使用的仓库 id 或名称，`CLI Target` 是 Obsidian 实际操作的目录（正常应等于 `Vault Path`）。
- **多 worktree 同名仓库，按仓库 id 寻址**：Obsidian CLI 的 `vault=<名称>` 只认名称，而同一仓库的每个 git worktree 都有一个同名的 `docs/`。`kb.py` 按以下顺序确定 `vault=` 的取值：
  1. 显式 `--vault <id|名称>` 或环境变量 `OBSIDIAN_VAULT=<id|名称>`；
  2. 自动（默认）：读取 Obsidian 登记表（Windows `%APPDATA%\obsidian\obsidian.json`，macOS `~/Library/Application Support/obsidian/obsidian.json`，Linux `~/.config/obsidian/obsidian.json`；可用环境变量 `OBSIDIAN_REGISTRY` 覆盖），取路径等于当前工作树 `docs/` 的仓库 id（多个时取最近打开的）；
  3. 登记表里没有时才退回按名称匹配。

  无论来自哪一步，`kb.py` 都会让运行中的 Obsidian 确认该取值的实际落点：不是当前工作树的 `docs/` 就按“CLI 不可用”处理，绝不读写别的分支的仓库。唯一例外是显式 `--vault`，视为有意跨仓库操作，打印 `[WARN]` 后照常执行。
- **启用 CLI**：在 Obsidian v1.12.4 或更新版中把当前工作树的 `docs/` 作为本地仓库打开，到 Settings → General → Advanced 启用 Command line interface，再点 Register CLI。Windows 未加入 PATH 时，`kb.py` 也会尝试定位 `%LOCALAPPDATA%\Programs\obsidian\Obsidian.com`。运行 `python scripts/kb.py status` 验证。
- **无界面、CI、沙箱自动降级**：官方 Obsidian CLI 依赖运行中的 Obsidian 桌面端。离线或无法定位当前工作树的仓库时，`search`、`read`、`lint`、`append`、`create` 会打印 `[DEGRADED]` 并改为直接读写当前工作树的文件；`backlinks`、`links`、`tags`、`properties`、`prop-set` 与 `move`、`rename` 严格拒绝执行（退出码 1），防止破坏全库 `[[双链]]`。
- **检索在两种模式下不一样**：Obsidian 在线时 `search` 支持 `path:`、`tag:` 和 `[属性:值]` 过滤。降级模式只做关键词匹配：查询里的 `path:` 和 `[属性:值]` 会被忽略（`--path` 参数仍然有效），多个关键词之间是“或”。要按属性过滤，就在 Obsidian 在线时查，或者直接读开发卡的“动手前必读的坑”。
- **`docs/raw/` 只读原则**：不修改已有原稿，开局不通读，也不主动把 raw 编译进 `docs/wiki/`；只有用户明确要求时才新增 raw 文件并编译。溯源时按笔记的 `sources` 字段定点回查。

---

## 操作 1：冷启动

触发时机：准备动手开发、设计或排错之前。

1. 依次读 `AGENTS.md`、`docs/status.md`、`docs/index.md`。三个文件合计上限 5,000 个非空白字符，`kb.py lint` 会检查。
2. 从 `status.md` 指向的开发卡读起：先读完卡里的“动手前必读的坑”，再按需读 1~3 篇它链接的契约或 ADR。
3. 按卡片的 `code_paths` 打开源码。

---

## 操作 2：任务中途检索

触发时机：编码遇阻、出现报错、或修改共享契约前评估影响面时。

```bash
# 按报错关键词或报错码查坑（两种模式都可用）
python scripts/kb.py search "path:wiki/pitfalls 不带 Cookie" --context --limit 10
python scripts/kb.py search "path:wiki/pitfalls WinError 10054" --limit 10
# Obsidian 在线时：按属性过滤，查影响某一层的坑、或高严重度的坑
python scripts/kb.py search "path:wiki/pitfalls [affects:10-companion]" --limit 20
python scripts/kb.py search "path:wiki/pitfalls [severity:high]" --limit 20
# 改契约前查影响面
python scripts/kb.py backlinks "wiki/contracts/DSH协议与代理契约.md" --counts
python scripts/kb.py links "wiki/contracts/DSH协议与代理契约.md"
python scripts/kb.py tags --counts
```

坑按“主责层”归档，不按发现它的层归档。所以不要用 `[layer:…]` 去查“做某一层之前要读哪些坑”，用 `[affects:…]`，或者直接看开发卡。

---

## 操作 3：收尾写回

触发时机：完成功能开发、实测验证、踩坑修复或笔记重构后，在向用户汇报之前。

### 3.1 谁完成谁刷新

- 完成一项工作的人（或 Agent）在自己分支上同时更新四处：本层笔记；`docs/index.md`（新笔记登记一行）；`docs/status.md`（只改和自己这次工作相关的行）；`docs/log.md`（只在末尾追加）。
- 新增或改动坑笔记后运行 `python scripts/kb.py sync`：地图坑表和各开发卡的“动手前必读的坑”由它生成（见 3.5）。
- 先写回、再 `sync` 和 `lint`，最后跑全量测试。文档一致性用例依赖稳定的 `docs/` 快照，同时写回可能让它误报（见 [[PIT-047-测试跑着时跑同步脚本文档一致性用例会误报]]）。
- 合并时这四处的冲突人工解决。为了少冲突：`status.md` 保持精简，`index.md` 一行一篇，`log.md` 只追加。生成块（地图坑表、各卡的必读清单）冲突时不用手工对内容：任选一边解掉冲突标记，运行 `python scripts/kb.py sync` 重新生成。

### 3.2 写不写新笔记

- **有新不变量**（收口 `[待实测]`、踩到新坑、修正外部契约、拍板新决定）：新增或更新对应的原子笔记，补齐标准 Frontmatter、`[[双链]]` 与五档数字出处标注，登记进 `index.md`。
- **纯进度变化**（常规编码、修小 Bug）：不新建笔记，只更新 `status.md` 并在 `log.md` 末尾追加。

```bash
python scripts/kb.py append "log.md" "\n## YYYY-MM-DD — 简短标题\n- 变更摘要与关联 [[双链]]"
```

`kb.py` 对超过 `4000` 字节（UTF-8）的内容或 Obsidian CLI 静默未落盘的情况会自动改走本地文件写入（见 [[PIT-042-知识库追加内容超过4087字节时静默丢弃且返回成功]]）。Obsidian 命令行自己报错时（输出第一个非空行以 `Error:` 开头）退出码仍是 `0`，`kb.py` 会把它按失败处理、退出码给 `1`（见 [[PIT-044-Obsidian命令行报错时退出码仍是0]]）。

条目里带反引号（行内代码）时，不要经 PowerShell 的双引号传内容：PowerShell 把反引号当转义符，后面跟 `t`、`r`、`a` 会变成制表符、回车、响铃符，其余情况下反引号本身被吞掉，标识符就这样缺了首字母。把条目写进临时文件再读入，或改用单引号。

### 3.3 Frontmatter 规范

```yaml
---
type: pitfall                        # contract | decision | layer | pitfall
layer: 04-runtime                    # 取值见下表
status: active                       # 含义见下表
error_sig: [403 Forbidden]           # type: pitfall 必填：报错码或报错原文里的关键词
affects: [04-runtime, 10-companion]  # type: pitfall 必填：动这些层之前都要读
severity: high                       # type: pitfall 必填：high | medium | low
sources:
  - docs/raw/openWebHarness-v1.md#4.6
tags: [pitfall, proxy, dsh]
code_paths:
  - gateway/app/proxy/ws_proxy.py
updated: 2026-12-06
---
```

`layer` 取值（新增层时在本表登记，并由新层的开发卡在标记块里声明，见 3.5；`lint` 只认开发卡声明过的层 id）：

| 取值 | 对应 |
| :--- | :--- |
| `00-precheck` | 一期编码前十项实测 |
| `01-base`、`02-auth`、`03-presets` | 第 1~3 层：配置与 SQLite、认证、预设注入 |
| `04-runtime`、`05-proxy`、`06-nginx` | 第 4~6 层：运行时调度、前缀代理、Nginx 与主程序装配 |
| `07-reaper`、`08-offline` | 第 7 层回收治理；原第 8 层离线交付（现三期模块 B） |
| `09-base-v2` | 二期第 0 步探针与第 9 层数据弹性底座 |
| `10-companion`、`11-metering` | 第 10 层本地伴侣、第 11 层 LLM 计量 |
| `12-admin-ui`、`13-ops-template` | 第 12 层门户与管理后台、第 13 层运维面板与模板台 |
| `99-phase3` | 三期选装模块路由 |
| `cross-cutting` | 不属于单独某一层 |

`status` 含义：

- `active`：契约和开发卡表示“内容现在成立”；坑笔记表示“坑还在，动手时必须防范”。我们自己代码里的 bug 修没修写在正文里，不用 `status` 表达。
- `pending-verification`：内容是计划或推断，尚未实测。
- `resolved`：已不再适用，例如上游已修复。坑笔记标 `resolved` 后不再进坑表和必读清单、不计入篇数，只在地图上留一行“已修复或不再适用”。
- `superseded`：已由另一篇笔记取代。被取代的坑笔记不再要求 `error_sig`、`affects`、`severity`，不计入篇数，也不进坑表和开发卡清单，只在地图上留一行“已取代”。

`severity` 只用于坑笔记：`high` 是启动失败、数据丢失或安全问题；`medium` 是功能错误或难排查的偶发问题；`low` 是日志噪声、测试与工具层面。

### 3.4 坑笔记怎么写

- **一坑一篇**：一个现象，或一组同根因的现象，写一篇。一次实测发现多个坑时各写各的；发现环境、复验入口留在批次页。
- **命名**：`PIT-NNN-简短标题.md`，编号全局递增，用过的号不复用。标题用报错里的关键词，方便检索；正文的一级标题写完整的一句话。并行分支可能各建出一篇同号的坑，合并后 `lint` 会报编号重复：后来者用 `python scripts/kb.py rename` 改号，再运行 `sync`。
- **批次页**：拆开之后原笔记保留原编号，`status` 改为 `superseded`，`tags` 加 `batch-index`，正文只留发现环境、复验入口和指向各坑的链接；不再写 `error_sig`、`affects`、`severity`，这样按报错检索、按属性召回和篇数统计都只命中拆出来的坑。
- **登记**：只写 Frontmatter，然后运行 `python scripts/kb.py sync`，它会把新坑登进地图坑表，并补进 `affects` 涉及的每张开发卡的“动手前必读的坑”。`affects` 要写全，并且只能填上表里的层 id：写错字的层不会报错，只会让这篇坑从那一层的必读清单里消失，所以 `lint` 会把不认识的层 id 拦下来。
- **历史例外**：`PIT-004` 是第 5 层复审留下的清单，一篇里有多个不同根因的问题，保留原样，不作为写法范例。
- **防断链**：重命名或移动任何笔记必须走 `python scripts/kb.py move/rename`，严禁系统 `mv`、`ren`。降级模式下这两条命令会被拒绝，这时打开 Obsidian 再执行。

模板：

```markdown
---
type: pitfall
layer: 05-proxy
affects: [05-proxy]
severity: medium
status: active
error_sig: [错误码或关键字]
sources:
  - docs/raw/openWebHarness-v1.md#4.6
tags: [pitfall, troubleshooting]
code_paths:
  - gateway/app/...
updated: YYYY-MM-DD
---

# PIT-NNN：一句话说清什么时候会撞上、撞上什么

> 哪一层、做什么改动之前必读。

## 现象与复现条件
## 根因定位（附实测日期与环境）
## 修复与防复发
## 关联笔记
```

### 3.5 由脚本生成的内容（不要手工编辑）

`python scripts/kb.py sync` 只读坑笔记的 Frontmatter 和一级标题，不依赖 Obsidian，改写下面几处夹在 `<!-- kb:… -->` 标记之间的内容：

| 位置 | 生成的内容 | 取自 |
| :--- | :--- | :--- |
| `docs/index.md` 的坑表 | 每个在册坑一行：链接、严重度、影响层 | `severity`、`affects` |
| 各开发卡的“动手前必读的坑” | 影响这张卡的坑，按严重度从高到低，每行是链接加该坑一级标题里的一句话 | `affects`、一级标题 |

- 在册坑超过 20 篇时，`sync` 会把坑表搬到 `wiki/pitfalls/索引-踩坑.md`，地图只留一行指针；搬过去之后即使坑数回落也不搬回来。
- 新写开发卡时，在 `## 动手前必读的坑` 下面照别的卡抄这两行标记，`layers` 填这张卡覆盖的全部层 id（空格分隔，要和文件名一致：`01-03` 就填第 1 到 3 层），再运行 `sync`：

  ```markdown
  <!-- kb:pits:start layers="10-companion" -->
  <!-- kb:pits:end -->
  ```

- 手工改了标记之间的内容，下次 `sync` 会被覆盖；改了 Frontmatter 忘了运行 `sync`，`lint` 会报“对不上”并点名文件。

---

## 操作 4：全库体检

触发时机：每完成 1~2 个开发层级、批量整理笔记后，或用户要求巡检时。

```bash
python scripts/kb.py lint
```

逐项核对：

1. **图谱**（Obsidian 在线时）：`unresolved` 必须为零；`orphans` 和 `deadends` 逐条看，`raw/` 除外。
2. **结构与预算**：`index.md` 不超过 100 行；每篇 `wiki/` 笔记有 7 个必填字段并在地图上登记；`layer`、`affects`、`severity` 取值合法；PIT 编号不重复；某一类超过 20 篇（不计已退出使用的）时要有 `索引-*.md`；生成的坑表和开发卡清单与 Frontmatter 一致（过期就运行 `kb.py sync`）；开发卡带 `kb:pits` 标记块，且标记里的层与文件名一致；`code_paths` 指向的路径存在；冷启动三文件不超过 5,000 个非空白字符。
3. **口径**：`[待实测]` 收口后改成 `[实测值]` 并注明日期与环境。
4. 把结论追加到 `docs/log.md`。
