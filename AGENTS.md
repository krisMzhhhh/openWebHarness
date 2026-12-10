# AGENTS.md — OpenWebHarness 协作宪章

> 任何进入本仓库的 AI Agent（Antigravity / Claude Code / Codex / Cursor / DSH 等），动手前必须遵守以下底线。

---

## 一、冷启动必读（仅读 3 个文件，合计约 3,800 个非空白字符，上限 5,000）
0. 只在自己分支commit，不merge到main、不rebase别人的分支
1. 本文件 `AGENTS.md`（协作底线与红线）
2. `docs/status.md`（当前进度与下一步）
3. `docs/index.md`（知识库地图，列出每一篇笔记，100 行以内）

> **注意**：`docs/raw/` 是只读的方案原文——**禁止**开局通读，也不主动把 raw 编译进 `docs/wiki/`，只有用户明确要求时才新增 raw 文件；仅在确需溯源时按笔记的 `sources` 字段定点回查。

---

## 二、编码核心红线（一票否决）

1. **零侵入原生 DSH**：绝不修改 DSH 源码或前端代码；一切扩展通过配置（`--patch cordis.patch.yml`）、容器外围或标准 DSH 插件完成。
2. **严格分层单向依赖**：`routes/` 与 `proxy/` 禁止直接 `import docker` 或直查 `User` 表，只能通过 `AuthProvider`、`RuntimeBackend`、`PresetInjector` 抽象接口交互。
3. **事件循环零阻塞**：单 Worker 异步架构下，所有 `docker-py` 调用与密码哈希计算必须全部包裹 `asyncio.to_thread()`。
4. **代码是最终真源（Code > Wiki）**：若 `docs/wiki/` 与实测通过的代码冲突，以代码为准并同步修正对应笔记。
5. **严禁偷换数据口径**：完整保留五档出处标注——`[实测值]`、`[上游锁定值]`、`[规划配置值]`、`[预估区间]`、`[待实测]`，严禁把 `[待实测]` 改写为既定事实。
6. **公用代码只留一份、包间单向依赖**：同一段代码不在第二个文件再写一遍——第二次用到就抽到一个公用处，让两边都引用它；`gateway/app` 的包与包之间不许互相引用。一次只抽一处、行为不变、全量测试兜底，不做大规模重排。依赖方向、欠账名单与做法见 `docs/wiki/contracts/分层与解耦契约.md`（`gateway/tests/test_structure.py` 守着）。

---

## 三、知识库操作唯一规范（Obsidian CLI 优先）

- **防断链铁律**：**严禁**对任何 `docs/wiki/` 笔记使用系统 `mv`/`ren` 直接重命名或移动（会破坏全库 `[[双链]]`），必须走 `python scripts/kb.py move/rename`。
- **操作手册指针**：知识库的每份文档回答什么问题、检索、收尾写回（谁完成谁刷新）、Frontmatter 规范、坑笔记写法、防断链重构与体检（`lint`），**统一按 `.agents/skills/openharness-kb/SKILL.md` 执行**（不支持自动加载 Skill 的 Agent，请直接读取该文件）。
