# AGENTS.md — OpenWebHarness 协作与知识库契约

> 任何进入本仓库的 AI Agent（无论 Antigravity / Claude Code / Codex / Cursor / DSH），在动手写代码前必须遵循本契约。目标：**以最小上下文获得最高精度，并保持代码与 `docs/` Obsidian 知识库双向同步**。

---

## 一、冷启动加载协议（每次新会话必做，< 2,000 Token）

禁止开局直接通读 `docs/raw/` 下的万字原始方案书。新会话只按以下顺序加载：

1. 本文件 `AGENTS.md`（工作流与红线）
2. `docs/status.md`（当前项目进度与下一步精确接手入口）
3. `docs/index.md`（全库单页目录地图，每篇原子笔记占一行）
4. **按任务精准跳读**：根据 `docs/index.md` 与 `[[双链]]`，只打开与本次任务强相关的 **2~4 篇** `docs/wiki/` 原子笔记及对应 `code_paths` 源码文件。

---

## 二、任务中途确定性检索兜底

进入编码或排错后，若遇到报错、边界不确定或涉及跨层调用，**不要凭记忆猜测**，先用 `rg`（或搜索工具）检索 `docs/wiki/`：

```bash
# 按关键词或错误码检索契约与踩坑库
rg -n "403|413|to_thread|SANDBOX_UNAVAILABLE|favicon|session/list" docs/wiki/
# 按所属层级检索 Frontmatter
rg -n "^layer:.*(04|05)" docs/wiki/
```

仅当 `docs/wiki/` 中无明确答案或需要核对完整背景时，再根据笔记 Frontmatter 中的 `sources` 字段定点回查 `docs/raw/` 对应章节。

---

## 三、编码核心红线（一票否决）

1. **零侵入原生 DSH**：绝不修改 DSH 源码或前端代码；一切扩展通过配置（`--patch cordis.patch.yml`）、容器外围或标准 DSH 插件完成。
2. **严格分层单向依赖**：`routes/` 与 `proxy/` 禁止直接 `import docker` 或直查 `User` 表，只能通过 `AuthProvider`、`RuntimeBackend`、`PresetInjector` 抽象接口交互。
3. **事件循环零阻塞**：单 Worker 异步架构下，所有 `docker-py` 调用与密码哈希计算必须全部包裹 `asyncio.to_thread()`。
4. **代码是最终真源（Code > Wiki）**：若发现 `docs/wiki/` 描述与实际源码冲突，以实测验证通过的代码为准，并立即同步修正对应 `docs/wiki/`。
5. **严禁偷换数据口径**：任何笔记与文档必须完整保留五档出处标注——`[实测值]`、`[上游锁定值]`、`[规划配置值]`、`[预估区间]`、`[待实测]`，严禁把 `[待实测]` 改写为既定事实。

---

## 四、知识库写回与并发防冲突协议（Definition of Done）

### 4.1 双分支写回规则（防知识库膨胀成垃圾堆）
- **分支 A（有新不变量）**：本次任务产生了**新实测结论（收口 `[待实测]`）、新踩坑、契约修正或新架构决策** → 新增或更新对应的 `docs/wiki/{contracts,decisions,layers,pitfalls}/` 原子笔记，补齐 `[[双链]]` 与 `sources` 溯源，同步更新 `docs/index.md`、`docs/status.md`、`docs/log.md`。
- **分支 B（纯代码进度推进）**：常规功能编码、修小 Bug、无新架构不变量 → **禁止为小改动新建 wiki 笔记**，只更新 `docs/status.md`（进度交接）并在 `docs/log.md` 末尾追加 2~3 行。

### 4.2 并行开发防冲突规则（单写者原则）
- 当多个 Agent/开发者在不同 Git 分支并行开发独立层级（例如「第 2 层认证」与「第 3 层预设」）时：
  - 各分支**只新增或编辑本层专属的 `docs/wiki/` 原子笔记**（互不冲突）；
  - **禁止并行分支同时修改 `docs/status.md`、`docs/index.md`、`docs/log.md`**；这三个汇总文件统一在合入 `main` 时由合并者（单写者）一次性刷新。
- 单人串行在主分支开发时，直接在本轮任务收尾完成更新。

### 4.3 `docs/wiki/` 原子笔记强制规范
- 单篇长度控制在 **50~150 行**，不抄录大段易过期的源码实现，用 `code_paths` 指向代码路径；
- 顶部必须包含标准 YAML Frontmatter：
  ```yaml
  ---
  type: contract        # contract | decision | layer | pitfall
  layer: 05-proxy       # 00-precheck | 01-base | 02-auth | 03-presets | 04-runtime | 05-proxy | 06-nginx | 07-reaper | 08-offline | 99-phase2 | cross-cutting
  status: active        # active | pending-verification | superseded
  sources:
    - docs/raw/openWebHarness-v1.md#4.6
  tags: [proxy, dsh, websocket]
  code_paths:
    - gateway/app/proxy/ws_proxy.py
  updated: 2026-12-04
  ---
  ```
- `docs/raw/` 为**只读原始区**，Agent 永不直接修改其中的原稿文件。

---

## 五、定期知识库体检（Lint）

每完成 **1~2 个开发层级**，执行一次轻量化 Lint 巡检：
1. 校验每篇 `docs/wiki/` 的 `code_paths` 是否真实存在、描述是否与最新代码漂移；
2. 校验 `docs/index.md` 是否覆盖了全部 `docs/wiki/` 文件（零孤立页、零死链 `[[wikilink]]`）；
3. 核查已完成实测的 `[待实测]` 条目是否已更新为 `[实测值]` 并注明实测日期与环境。
