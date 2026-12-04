---
name: openharness-kb
description: OpenWebHarness 仓库内置知识库协作技能。用于任何新任务冷启动（最小上下文加载）、开发中途确定性检索（rg）、收尾双分支反哺写回（防冲突/防膨胀/保溯源）以及定期知识库 Lint 体检。
---

# openharness-kb — OpenWebHarness 知识库闭环操作技能

本技能将本仓库的 `AGENTS.md` 与 `docs/` Obsidian Vault 协作协议固化为可重复执行的 4 个标准操作。

---

## 操作 1：冷启动加载（Load）

触发时机：每次新会话开始开发、设计或排错之前。

执行步骤：
1. 依次读取 `AGENTS.md`、`docs/status.md`、`docs/index.md`（总计控制在 200 行以内）。
2. 根据当前任务所属层级，在 `docs/index.md` 中挑选 **2~4 篇**强相关的 `docs/wiki/` 原子笔记读取。
3. 根据笔记 Frontmatter 的 `code_paths` 打开对应源码文件，开始工作。
4. **禁止**在未定位章节前整篇读取 `docs/raw/openWebHarness-v1.md`。

---

## 操作 2：任务中途确定性检索（Lookup）

触发时机：编码遇阻、出现 HTTP/WS/Docker/权限异常，或需跨层确认边界时。

执行步骤：
1. 优先用 `rg` 按错误码、关键字或 Frontmatter 检索 `docs/wiki/`：
   ```bash
   rg -n "<keyword_or_error>" docs/wiki/
   rg -n "^tags:.*<tag>" docs/wiki/
   ```
2. 如需追查完整原始论证，读取命中笔记的 `sources` 字段，按章节号定点查阅 `docs/raw/`，切勿整篇通读。

---

## 操作 3：任务收尾双分支反哺（Write-back）

触发时机：每次完成功能开发、实测验证或 Bug 修复，在向用户汇报完成之前。

执行步骤：
1. **判断是否处于并行分支**：
   - 若为多人/多 Agent 并行特性分支：只更新本层专属 `docs/wiki/` 笔记，**不要修改** `docs/status.md`、`docs/index.md`、`docs/log.md`（留待合入 `main` 时单写者统一刷新）。
   - 若为单线开发或合并 `main`：执行完整双分支更新。
2. **双分支决策**：
   - **有新不变量**（收口了 `[待实测]`、踩到新坑、修正外部契约、拍板新决策）：
     - 在 `docs/wiki/{contracts,decisions,layers,pitfalls}/` 新增或更新原子笔记（50~150 行）；
     - 必须保留完整 YAML Frontmatter（含 `sources` 与 `code_paths`）、`[[双链]]` 及五档数字出处标注（`[实测值]`/`[上游锁定值]`/`[规划配置值]`/`[预估区间]`/`[待实测]`）；
     - 同步更新 `docs/index.md`。
   - **纯进度变化**（常规编码、小修小补、无新不变量）：
     - 不新建 wiki 笔记；只更新 `docs/status.md` 的进度与下一步接手入口。
3. 在 `docs/log.md` 末尾追加 2~3 行变更记录（日期 + 任务摘要 + 涉及的 `[[双链]]`）。

---

## 操作 4：知识库体检（Lint）

触发时机：每完成 1~2 个开发层级，或用户明确要求做知识库巡检时。

执行检查清单：
1. **目录覆盖**：列出 `docs/wiki/**/*.md`，核对每一篇都已在 `docs/index.md` 登记，且没有指向已删除文件的失效条目。
2. **双链完整**：抽取所有 `[[...]]`，确认目标笔记存在且无拼写错误。
3. **代码一致**：核对每篇笔记的 `code_paths` 是否存在；检查已实现代码与笔记契约是否漂移。
4. **口径严守**：抽检 `[待实测]` 条目，确认没有未经实测就被写成确定事实；已实测项须改为 `[实测值]` 并注明日期与环境。
5. 将本次 Lint 结论追加到 `docs/log.md`。
