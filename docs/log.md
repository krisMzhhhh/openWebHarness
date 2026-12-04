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
