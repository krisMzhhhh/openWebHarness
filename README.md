# openWebHarness

把原生 DSH（DeepSeek Harness）以「一人一容器」的方式安全分发给每位成员——100% 保留原生功能与插件市场，纯局域网断网可用，按角色预置能力，空闲自动回收。

## 项目文档与 Obsidian 知识库

本仓库将 **`docs/` 目录同时作为 Obsidian Vault（知识库）**，与代码同仓版本化管理：

1. 在 Obsidian 中选择 **「打开本地仓库」→ 指向本项目的 `docs/` 文件夹**，即可直接浏览关系图谱与所有 `[[双链]]`。
2. 原始基线文档位于 `docs/raw/`（只读）：
   - `docs/raw/openWebHarness-v1.md`（项目技术方案书）
   - `docs/raw/openWebHarness-v1-dev-order.md`（分层解耦开发顺序计划）
3. 原子化知识库位于 `docs/wiki/`，入口地图为 `docs/index.md`，实时进度见 `docs/status.md`。

## AI Agent 协作入口

新 Agent 进入本仓库时，先读根目录 [`AGENTS.md`](./AGENTS.md)（配合内置技能 `.agents/skills/openharness-kb/SKILL.md`）：
- **冷启动**：仅读 `AGENTS.md` → `docs/status.md` → `docs/index.md` → 按任务跳读 2~4 篇 `docs/wiki/`；
- **中途检索**：用 `rg` 确定性检索 `docs/wiki/`；
- **收尾反哺**：遵循双分支写回规则与并行分支单写者防冲突约定。
