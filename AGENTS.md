# AGENTS.md — OpenWebHarness 协作宪章

> 任何进入本仓库的 AI Agent（Antigravity / Claude Code / Codex / Cursor / DSH 等），动手前必须遵守以下底线。

---

## 一、冷启动必读（仅读 3 个文件，< 1,500 Token）
0. 只在自己分支commit，不merge到main、不rebase别人的分支
1. 本文件 `AGENTS.md`（协作底线与红线）
2. `docs/status.md`（当前进度与下一步精确接手入口）
3. `docs/index.md`（L0 总导航页，永久封顶 <= 100 行）

> **注意**：`docs/raw/` 为只读原始归档区——**禁止**开局通读其中的万字原稿，也**不要**把 `docs/raw/` 中新增的文档编译进 `docs/wiki/`；仅在确需溯源时按笔记的 `sources` 字段定点回查。

---

## 二、编码核心红线（一票否决）

1. **零侵入原生 DSH**：绝不修改 DSH 源码或前端代码；一切扩展通过配置（`--patch cordis.patch.yml`）、容器外围或标准 DSH 插件完成。
2. **严格分层单向依赖**：`routes/` 与 `proxy/` 禁止直接 `import docker` 或直查 `User` 表，只能通过 `AuthProvider`、`RuntimeBackend`、`PresetInjector` 抽象接口交互。
3. **事件循环零阻塞**：单 Worker 异步架构下，所有 `docker-py` 调用与密码哈希计算必须全部包裹 `asyncio.to_thread()`。
4. **代码是最终真源（Code > Wiki）**：若 `docs/wiki/` 与实测通过的代码冲突，以代码为准并同步修正对应笔记。
5. **严禁偷换数据口径**：完整保留五档出处标注——`[实测值]`、`[上游锁定值]`、`[规划配置值]`、`[预估区间]`、`[待实测]`，严禁把 `[待实测]` 改写为既定事实。

---

## 三、知识库操作唯一规范（Obsidian CLI 优先）

- **防断链铁律**：**严禁**对任何 `docs/wiki/` 笔记使用系统 `mv`/`ren` 直接重命名或移动（会破坏全库 `[[双链]]`），必须走 `python scripts/kb.py move/rename`。
- **操作手册指针**：所有知识库检索（`scripts/kb.py` / Obsidian CLI）、任务收尾双分支写回、YAML Frontmatter 规范、并行单写者防冲突、防断链重构与全库体检（`lint`），**统一按 `.agents/skills/openharness-kb/SKILL.md` 执行**（不支持自动加载 Skill 的 Agent，请直接读取该文件）。
