---
name: openharness-kb
description: OpenWebHarness 仓库内置知识库协作技能（Obsidian CLI 优先，千篇级规模可扩展）。用于新任务冷启动、Obsidian CLI 多维索引检索与图谱跳读、双分支反哺与防断链重构，以及全库图谱 Lint 体检。
---

# openharness-kb — OpenWebHarness 知识库闭环操作技能（Obsidian CLI 优先）

本技能将 `AGENTS.md` 与 `docs/` Obsidian Vault 协作协议固化为 4 个标准操作。底层默认调用 **官方 Obsidian CLI（Obsidian v1.12+）** 及仓库封装脚本 `scripts/kb.py`，保证即使未来 `docs/wiki/` 和 `docs/wiki/pitfalls/` 增长到数千篇，依然保持毫秒级精准召回与零断链维护；在无界面/CI/沙箱环境下自动降级只读检索。

---

## 操作 1：冷启动加载（Load，< 2,000 Token）

触发时机：每次新会话开始开发、设计或排错之前。

执行步骤：
1. 依次读取 `AGENTS.md`、`docs/status.md`、`docs/index.md`（L0 总导航页永久 <= 100 行）。
2. 从 `docs/index.md` 挑出与当前层级强相关的 **1~3 篇**核心契约/开发卡。
3. 若涉及特定子模块或历史踩坑，**用 Obsidian CLI 按层级/标签精准召回相关笔记**（最多取 Top-5，切勿遍历整个 `pitfalls/` 目录）：
   ```bash
   python scripts/kb.py search "path:wiki/pitfalls [layer:05-proxy] [status:active]" --limit 5
   ```
4. 根据命中笔记 Frontmatter 的 `code_paths` 打开源码文件开始工作。**禁止**在未定位章节前整篇读取 `docs/raw/openWebHarness-v1.md`。

---

## 操作 2：任务中途索引检索与图谱跳读（Lookup）

触发时机：编码遇阻、出现 HTTP/WS/Docker/权限报错、或修改共享契约前评估影响面时。

执行步骤：
1. **报错/关键词/多维属性检索**（优先走 Obsidian 倒排与属性索引）：
   ```bash
   # 带上下文检索错误码或关键字
   python scripts/kb.py search "403" --path wiki --context --limit 10
   # 按 Frontmatter 属性 + 标签复合过滤
   python scripts/kb.py search "path:wiki/pitfalls [layer:05-proxy] tag:#websocket" --limit 10
   # 查看全库标签分布
   python scripts/kb.py tags --counts
   ```
2. **改契约前必查影响面（反向引用图谱）**：
   ```bash
   python scripts/kb.py backlinks "wiki/contracts/DSH协议与代理契约.md" --counts
   python scripts/kb.py links "wiki/contracts/DSH协议与代理契约.md"
   ```
3. 如需追查完整原始论证，读取命中笔记的 `sources` 字段，按章节号定点查阅 `docs/raw/`。
4. 若当前处于无界面 Linux/CI 或 Obsidian 未运行，`scripts/kb.py search` 会自动输出 `[DEGRADED]` 并降级为 `rg` 检索，不阻断工作。

---

## 操作 3：任务收尾双分支反哺与防断链重构（Write-back & Refactor）

触发时机：完成功能开发、实测验证、踩坑修复或笔记重构后，在向用户汇报之前。

执行步骤：
1. **判断是否处于并行分支**：
   - 并行特性分支：只新增/更新本层专属 `docs/wiki/` 笔记，**禁止修改** `docs/status.md`、`docs/index.md`、`docs/log.md`（留待合入 `main` 时单写者刷新）。
   - 单线开发或合入 `main`：执行完整写回。
2. **双分支决策**：
   - **有新不变量**（收口 `[待实测]`、踩到新坑、修正外部契约、拍板新决策）：
     - 在 `docs/wiki/{contracts,decisions,layers,pitfalls}/` 新增或更新原子笔记（50~150 行），补齐完整 YAML Frontmatter（含 `sources`、`code_paths`；`pitfall` 须补 `error_sig`）、`[[双链]]` 及五档数字出处标注；
     - **L0 防膨胀规则**：仅核心骨架（`contracts/`、`decisions/`、`layers/`）登记进 `docs/index.md`（总行数 <= 100 行）；新增的常规 `pitfalls/PIT-00X-*.md` **不逐条塞进 `docs/index.md`**，依靠规范 Frontmatter + Obsidian CLI 索引召回。
   - **纯进度变化**（常规编码、小修小补、无新不变量）：
     - 不新建 wiki 笔记；只更新 `docs/status.md`。
3. **日志追加**（可用 Obsidian CLI 直接追加）：
   ```bash
   python scripts/kb.py append "log.md" "\n## YYYY-MM-DD — 简短标题\n- 变更摘要与关联 [[双链]]"
   ```
4. **防断链重构铁律（重命名/移动/归档）**：
   - 严禁对 `docs/wiki/` 笔记执行系统 `mv`/`ren`！必须使用 Obsidian CLI 自动联动更新全库 `[[双链]]`：
     ```bash
     python scripts/kb.py move "wiki/pitfalls/PIT-002-旧名.md" "wiki/pitfalls/archive/"
     python scripts/kb.py rename "wiki/pitfalls/PIT-002-旧名.md" "PIT-002-新名"
     ```
   - 若 Obsidian CLI 当前离线，该命令会显式报错拒绝执行，必须等开启 Obsidian CLI 后再重构。

---

## 操作 4：全库图谱与结构体检（Lint）

触发时机：每完成 1~2 个开发层级、批量新增笔记后，或用户要求知识库巡检时。

执行步骤：
1. 运行一键体检：
   ```bash
   python scripts/kb.py lint
   ```
2. 逐项处理输出：
   - **Obsidian 图谱项**：清理 `unresolved` 死链、评估 `orphans` 孤立页与 `deadends` 无出链笔记；
   - **结构与预算项**：修复缺失 Frontmatter 字段，确保 `docs/index.md` 不超 100 行 L0 上限；
   - **代码与口径项**：核对 `code_paths` 与 `[待实测]` 收口情况，已实测项改为 `[实测值]` 并注明日期与环境；
3. 将本次 Lint 结论追加到 `docs/log.md`。
