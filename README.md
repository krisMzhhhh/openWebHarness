# openWebHarness

把原生 DSH（DeepSeek Harness）以「一人一容器」的方式安全分发给每位成员——100% 保留原生功能与插件市场，纯局域网断网可用，按角色预置能力，空闲自动回收。

## 项目文档与 Obsidian CLI 知识库

本仓库将 **`docs/` 目录同时作为 Obsidian Vault（知识库）**，与代码同仓版本化管理，并用官方 Obsidian CLI（Obsidian v1.12+）做检索与防断链重构：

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
- `docs/raw/`（只读的方案原文：一期 `openWebHarness-v1*.md`，二期 `openWebHarness-v2*.md`，三期 `openWebHarness-v3-roadmap.md`）
- `docs/reports/`（实测报告，写完不再改）
- `docs/wiki/`（原子笔记：`contracts/` 契约、`decisions/` 决策记录、`layers/` 开发卡、`pitfalls/` 踩坑记录）
- `docs/index.md`（知识库地图，列出每一篇笔记，100 行以内）
- `docs/status.md`（当前进度与下一步）、`docs/log.md`（变更时间线，只追加）

知识库的规则只在 `.agents/skills/openharness-kb/SKILL.md` 维护一份：每份文档回答什么问题、谁来写、Frontmatter 规范、坑笔记怎么写。

## AI Agent 协作入口

新 Agent 进入本仓库时，先读根目录 [`AGENTS.md`](./AGENTS.md)，再按 `.agents/skills/openharness-kb/SKILL.md` 操作，脚本入口是 [`scripts/kb.py`](./scripts/kb.py)：
- **冷启动**：依次读 `AGENTS.md` → `docs/status.md` → `docs/index.md`，再读 status 指向的开发卡和卡里的“动手前必读的坑”；
- **检索与体检**：`scripts/kb.py search/backlinks/links/tags`（底层调用官方 Obsidian CLI 索引，支持 `path:`、`tag:`、`[属性:值]` 过滤；无界面 Linux/CI 自动降级为关键词检索），`scripts/kb.py lint` 检查断链、孤立页、Frontmatter 与预算；
- **收尾**：谁完成谁刷新——更新本层笔记，把新笔记登记进 `docs/index.md`，改 `docs/status.md` 里和自己工作相关的行，在 `docs/log.md` 末尾追加；新增或改动坑笔记后运行 `scripts/kb.py sync`，由它生成地图坑表和各开发卡的“动手前必读的坑”；
- **防断链**：重命名或移动笔记必须走 `scripts/kb.py move/rename`（自动更新全库 `[[双链]]`）。
