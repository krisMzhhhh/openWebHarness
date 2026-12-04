---
type: log
updated: 2026-12-04
---

# OpenWebHarness 知识库变更时间线（`docs/log.md`）

> 只追加（Append-only），每次合并或收尾追加 2~3 行记录。并行特性分支禁止编辑本文件。

---

## 2026-12-04 — Bootstrap：初始化全新仓库与 Obsidian LLM Wiki 骨架
- **动作**：在桌面创建独立仓库 `openWebHarness` 并 `git init -b main`；导入只读原稿 [[openWebHarness-v1]] 与 [[openWebHarness-v1-dev-order]] 至 `docs/raw/`；固化 `AGENTS.md` 与 `.agents/skills/openharness-kb/SKILL.md`（内置单写者防冲突、`sources` 溯源保真、`rg` 检索与双分支写回规则）。
- **编译产出**：首批克制生成 **12 篇**原子笔记（3 篇契约、3 篇 ADR、5 篇开发层卡、1 篇上游暗坑汇总），已全部登记于 [[index]] 并建立 `[[双链]]`；当前处于零业务代码进度，入口见 [[status]]。

## 2026-12-04 — KB 升级：接入官方 Obsidian CLI 与千篇级防膨胀索引架构
- **动作**：新增零依赖统一封装脚本 `scripts/kb.py`，升级 `AGENTS.md`、`.agents/skills/openharness-kb/SKILL.md`、[[index]]、[[PIT-001-上游已知高危暗坑汇总]] 与 `README.md`。
- **关键机制**：确立 **官方 Obsidian CLI 优先**（支持 `path:`/`tag:`/`[prop:val]` 多维检索、`backlinks`/`links` 影响面图谱、`move`/`rename` 防断链重写与 `unresolved`/`orphans`/`deadends` 体检）+ 无界面/CI 只读 `rg` 自动降级；将 [[index]] 永久封顶为 <= 100 行的 L0 总导航页，后续海量 `pitfalls/` 通过 `error_sig`/`layer` Frontmatter 按需召回。

## 2026-12-04 — 规范瘦身：AGENTS.md 与 SKILL.md 去重收口及 .gitignore 白名单化
- **动作**：将 `AGENTS.md` 瘦身为 30 行协作宪章（仅留冷启动 3 文件、5 条编码红线、防断链铁律与 Skill 指针），将全部知识库读写/Frontmatter/体检细则收口至 `.agents/skills/openharness-kb/SKILL.md` 作为唯一真源，并明确 `docs/raw/` 新增文档不自动编译。
- **收尾**：将 `.gitignore` 改为 Obsidian 白名单策略（仅跟踪 `docs/.obsidian/app.json`），并在 [[index]] 补充 [[log]] 引用消除孤立页。
