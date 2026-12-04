# AGENTS.md — OpenWebHarness 协作与知识库契约

> 任何进入本仓库的 AI Agent（无论 Antigravity / Claude Code / Codex / Cursor / DSH），在动手写代码前必须遵循本契约。目标：**哪怕未来沉淀到数千篇 `wiki/` 与 `pitfalls/` 笔记，新 Agent 依然能以最小上下文精准召回，并通过官方 Obsidian CLI 保持图谱与代码双向同步**。

---

## 一、冷启动加载协议（每次新会话必做，< 2,000 Token）

禁止开局通读 `docs/raw/` 下的万字原始方案书，也**禁止把海量单条踩坑塞进 `docs/index.md`**。新会话只按以下顺序加载：

1. 本文件 `AGENTS.md`（工作流与红线）
2. `docs/status.md`（当前项目进度与下一步精确接手入口）
3. `docs/index.md`（**L0 总导航页，永久封顶 <= 100 行**，只列出核心骨架与查询入口）
4. **按任务精准召回**：
   - 从 `docs/index.md` 挑出与当前层级直接相关的 **1~3 篇**核心契约/开发卡；
   - 若涉及排错或具体子域，**立即用 Obsidian CLI 按属性/标签/目录精准召回 Top-5 篇相关笔记**，再打开对应 `code_paths` 源码文件。

---

## 二、Obsidian CLI 优先检索与图谱导航（千篇规模核心引擎）

本仓库以 **官方 Obsidian CLI（Obsidian v1.12+）** 为知识库一等公民入口（并封装了零依赖统一入口 `scripts/kb.py`，自动发现 Windows `Obsidian.com` / PATH `obsidian` 并匹配 `docs/` 仓库名）：

### 2.1 高频 Obsidian CLI 指令（推荐优先使用）
```bash
# 0. 检查 Obsidian CLI 连接与 Vault 映射状态
python scripts/kb.py status

# 1. 多维属性 + 目录 + 关键词联合索引检索（千篇级毫秒命中，不撑爆上下文）
python scripts/kb.py search "path:wiki/pitfalls [layer:05-proxy] [status:active] 403" --limit 10
# 等价原生命令：
obsidian vault="<vault>" search query="path:wiki/pitfalls [layer:05-proxy] [status:active] 403" limit=10 format=json

# 2. 带命中行上下文检索（免去盲目整篇读取）
python scripts/kb.py search "SANDBOX_UNAVAILABLE" --path wiki --context --limit 10
# 等价原生命令：
obsidian vault="<vault>" search:context query="SANDBOX_UNAVAILABLE" path="wiki" limit=10

# 3. 改核心契约前必查影响面（反向引用图谱）与出链
python scripts/kb.py backlinks "wiki/contracts/DSH协议与代理契约.md" --counts
python scripts/kb.py links "wiki/contracts/DSH协议与代理契约.md"

# 4. 查看全库标签分布或笔记 Frontmatter 属性
python scripts/kb.py tags --counts
python scripts/kb.py properties "wiki/pitfalls/PIT-001-上游已知高危暗坑汇总.md"
```

### 2.2 无界面/离线/沙箱自动降级规则
- 官方 Obsidian CLI 依赖运行中的 Obsidian 桌面端 IPC；若处于 **Linux 无界面服务器、CI 流水线、Obsidian 未打开或隔离沙箱环境**：
  - **只读检索与体检**（`search`、`read`、`lint`）：`scripts/kb.py` 会自动打印 `[DEGRADED]` 提示并降级为 `rg`/本地扫描，不阻断开发；
  - **跨笔记重命名与移动**（`move`、`rename`）：**降级模式下严格禁止执行**，防止破坏数百上千处 `[[双链]]`。
- 仅当 `docs/wiki/` 检索无明确答案或需核对完整背景时，再根据命中笔记 Frontmatter 的 `sources` 字段定点回查 `docs/raw/` 对应章节。

---

## 三、编码核心红线（一票否决）

1. **零侵入原生 DSH**：绝不修改 DSH 源码或前端代码；一切扩展通过配置（`--patch cordis.patch.yml`）、容器外围或标准 DSH 插件完成。
2. **严格分层单向依赖**：`routes/` 与 `proxy/` 禁止直接 `import docker` 或直查 `User` 表，只能通过 `AuthProvider`、`RuntimeBackend`、`PresetInjector` 抽象接口交互。
3. **事件循环零阻塞**：单 Worker 异步架构下，所有 `docker-py` 调用与密码哈希计算必须全部包裹 `asyncio.to_thread()`。
4. **代码是最终真源（Code > Wiki）**：若发现 `docs/wiki/` 描述与实际源码冲突，以实测验证通过的代码为准，并立即同步修正对应 `docs/wiki/`。
5. **严禁偷换数据口径**：任何笔记与文档必须完整保留五档出处标注——`[实测值]`、`[上游锁定值]`、`[规划配置值]`、`[预估区间]`、`[待实测]`，严禁把 `[待实测]` 改写为既定事实。

---

## 四、知识库写回、千篇防膨胀与防断链重构（Definition of Done）

### 4.1 双分支写回规则（防知识库膨胀成垃圾堆）
- **分支 A（有新不变量）**：本次任务产生了**新实测结论（收口 `[待实测]`）、新踩坑、契约修正或新架构决策** → 在 `docs/wiki/{contracts,decisions,layers,pitfalls}/` 新增或更新原子笔记，补齐 Frontmatter、`[[双链]]` 与 `sources` 溯源，同步更新 `docs/status.md` 与 `docs/log.md`（追加可用 `obsidian append` / `scripts/kb.py append`）。
- **分支 B（纯代码进度推进）**：常规功能编码、修小 Bug、无新架构不变量 → **禁止为小改动新建 wiki 笔记**，只更新 `docs/status.md` 并在 `docs/log.md` 末尾追加 2~3 行。

### 4.2 千篇规模防膨胀索引规则（L0 封顶 <= 100 行）
- `docs/index.md` 永远只登记**核心骨架**（`contracts/`、`decisions/`、`layers/` 与高危速查入口 `PIT-001`），总行数硬上限 **100 行**；
- `docs/wiki/pitfalls/` 及未来细粒度专题笔记**不逐条堆入 `docs/index.md`**，一律通过标准化 YAML Frontmatter（`type`、`layer`、`status`、`error_sig`、`tags`）交由 **Obsidian CLI 索引按需召回**；若某个核心目录自身超过 20 篇，拆分目录级 MOC 子索引页而非撑大 `index.md`。

### 4.3 防断链重构铁律（严禁裸 `mv`）
- 重命名、归档或调整任何 `docs/wiki/` 笔记路径时，**禁止用系统 `mv`/`ren` 直接改名**；必须使用官方 Obsidian CLI，由 Obsidian 自动重写全库所有 `[[双链]]`：
  ```bash
  python scripts/kb.py move "wiki/pitfalls/PIT-002-旧名.md" "wiki/pitfalls/archive/"
  python scripts/kb.py rename "wiki/pitfalls/PIT-002-旧名.md" "PIT-002-新名"
  ```

### 4.4 并行开发防冲突规则（单写者原则）
- 多 Agent/多分支并行开发独立层级时，各分支**只新增或编辑本层专属 `docs/wiki/` 原子笔记**；
- **禁止并行分支同时修改 `docs/status.md`、`docs/index.md`、`docs/log.md`**，统一在合入 `main` 时由合并者（单写者）一次性刷新。

### 4.5 `docs/wiki/` 原子笔记强制规范
- 单篇长度控制在 **50~150 行**，不抄录大段易过期的源码实现，用 `code_paths` 指向代码路径；
- 顶部必须包含标准 YAML Frontmatter（`type: pitfall` 强烈建议补 `error_sig` 以便错误码精确命中）：
  ```yaml
  ---
  type: pitfall         # contract | decision | layer | pitfall
  layer: 05-proxy       # 00-precheck | 01-base | 02-auth | 03-presets | 04-runtime | 05-proxy | 06-nginx | 07-reaper | 08-offline | 99-phase2 | cross-cutting
  status: active        # active | pending-verification | resolved | superseded
  error_sig: [403, Origin, X-Forwarded-Proto]   # pitfall 必填/强烈推荐，便于 CLI 精确检索
  sources:
    - docs/raw/openWebHarness-v1.md#4.6
  tags: [pitfall, proxy, dsh, websocket]
  code_paths:
    - gateway/app/proxy/ws_proxy.py
  updated: 2026-12-04
  ---
  ```
- `docs/raw/` 为**只读原始区**，Agent 永不直接修改其中的原稿文件。

---

## 五、全库图谱体检（Obsidian CLI Lint）

每完成 **1~2 个开发层级**（或批量整理笔记后），运行一次一键体检：

```bash
python scripts/kb.py lint
```

检查项包括（千篇规模毫秒完成）：
1. **Obsidian 图谱健康**：调用 `obsidian unresolved verbose`（零死链）、`obsidian orphans`（排查孤立页）、`obsidian deadends`（排查无出链死胡同）；
2. **结构与预算校验**：校验全部 `docs/wiki/` 的必填 Frontmatter、校验 `docs/index.md` 不超过 100 行 L0 预算；
3. **代码与口径一致**：核对 `code_paths` 路径与 `[待实测]` 收口状态（已实测须改为 `[实测值]` 并注明日期与环境）。
