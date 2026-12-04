# openWebHarness

把原生 DSH（DeepSeek Harness）以「一人一容器」的方式安全分发给每位成员——100% 保留原生功能与插件市场，纯局域网断网可用，按角色预置能力，空闲自动回收。

## 项目文档与 Obsidian CLI 知识库

本仓库将 **`docs/` 目录同时作为 Obsidian Vault（知识库）**，与代码同仓版本化管理，并采用 **官方 Obsidian CLI（Obsidian v1.12+）优先** 的千篇级可扩展索引架构：

### 一次性本地启用步骤（Windows / macOS）
1. 在 Obsidian（要求 **v1.12.4+**）中选择 **「打开本地仓库」→ 指向本项目的 `docs/` 文件夹**。
2. 在 Obsidian 中进入 **Settings → General → Advanced（设置 → 通用 → 高级）**：
   - 打开 **Command line interface（命令行界面）** 开关；
   - 点击 **Register CLI** 将 `obsidian` 注册到系统命令行（未注册 PATH 时 `scripts/kb.py` 也会自动定位 Windows 的 `%LOCALAPPDATA%\Programs\obsidian\Obsidian.com`）。
3. 在终端验证连接：
   ```bash
   python scripts/kb.py status
   ```

### 知识库目录结构
- `docs/raw/`（只读原始基线）：
  - `docs/raw/openWebHarness-v1.md`（项目技术方案书）
  - `docs/raw/openWebHarness-v1-dev-order.md`（分层解耦开发顺序计划）
- `docs/index.md`（L0 总导航页，永久封顶 <= 100 行，避免海量笔记撑爆上下文）
- `docs/status.md`（实时进度与下一步精确接手入口）
- `docs/wiki/`（原子化知识库：`contracts/`、`decisions/`、`layers/`、`pitfalls/`）

## AI Agent 协作入口

新 Agent 进入本仓库时，先读根目录 [`AGENTS.md`](./AGENTS.md)（配合内置技能 `.agents/skills/openharness-kb/SKILL.md` 与脚本 [`scripts/kb.py`](./scripts/kb.py)）：
- **冷启动**：仅读 `AGENTS.md` → `docs/status.md` → `docs/index.md` → 按任务跳读 1~3 篇骨架笔记 + CLI 召回 Top-5 相关坑点；
- **多维检索 & 图谱**：优先用 `scripts/kb.py search/backlinks/links/tags`（底层调官方 Obsidian CLI 索引，支持 `path:`/`tag:`/`[layer:...]` 复合过滤；无界面 Linux/CI 自动降级只读 `rg`）；
- **安全重构 & 体检**：重命名/移动必须走 `scripts/kb.py move/rename`（自动更新全库 `[[双链]]`），定期跑 `scripts/kb.py lint`（调用 `obsidian unresolved`/`orphans`/`deadends` + Frontmatter/L0 行数检查）。
