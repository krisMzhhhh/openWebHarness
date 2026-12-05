---
name: openharness-kb
description: OpenWebHarness 仓库知识库唯一操作手册（Obsidian CLI 优先，千篇级规模可扩展）。涵盖冷启动召回、多维属性与图谱检索、双分支写回与 Frontmatter 规范、防断链重构及全库 Lint 体检。
---

# openharness-kb — OpenWebHarness 知识库操作手册（唯一真源）

本技能是 `docs/` Obsidian Vault 协作流程的**唯一规范来源**。底层默认调用 **官方 Obsidian CLI（Obsidian v1.12+）** 及零依赖封装脚本 `scripts/kb.py`（自动发现 Windows `Obsidian.com` / PATH `obsidian`，并按当前工作树的 `docs/` 路径定位 Obsidian 仓库 id），确保未来 `docs/wiki/` 与 `pitfalls/` 增长到数千篇时仍可毫秒级精准召回、零断链维护。

### 环境降级与边界规则
- **连通性检查**：不确定 CLI 状态时先运行 `python scripts/kb.py status`：`Vault Path` 是当前工作树的 `docs/`，`Vault Ref` 是本次使用的仓库 id 或名称，`CLI Target` 是 Obsidian 实际操作的目录（正常应等于 `Vault Path`）。
- **多 worktree 同名仓库 → 按仓库 id 寻址**：Obsidian CLI 的 `vault=<名称>` 只认名称，而同一仓库的每个 git worktree 都有一个同名的 `docs/`。`kb.py` 按以下顺序确定 `vault=` 的取值：
  1. 显式 `--vault <id|名称>` 或环境变量 `OBSIDIAN_VAULT=<id|名称>`；
  2. **自动（默认）**：读取 Obsidian 登记表（Windows `%APPDATA%\obsidian\obsidian.json`，macOS `~/Library/Application Support/obsidian/obsidian.json`，Linux `~/.config/obsidian/obsidian.json`；可用环境变量 `OBSIDIAN_REGISTRY` 覆盖），取路径等于当前工作树 `docs/` 的仓库 id（多个时取最近打开的）；
  3. 登记表里没有（该目录从未在 Obsidian 中打开，或登记表不可读）时才退回按名称匹配。
  无论来自哪一步，`kb.py` 都会让运行中的 Obsidian 确认该取值的**实际落点**：不是当前工作树的 `docs/` 即按“CLI 不可用”处理，绝不读写别的分支的仓库。唯一例外是显式 `--vault`——视为有意跨仓库操作，打印 `[WARN]` 后照常执行。
- **让当前工作树获得完整 CLI 能力**：在 Obsidian 中把**当前工作树的 `docs/`** 作为本地仓库打开即可；多个 worktree 的 `docs/` 可以同时打开，各有独立 id，互不干扰。CLI 只能操作**当前打开着**的仓库：已登记但在 Obsidian 中被关闭的仓库报 `仓库未在 Obsidian 中打开`，从未打开过的报 `同名仓库歧义`。
- **无界面 / CI / 沙箱自动降级**：官方 Obsidian CLI 依赖运行中的 Obsidian 桌面端 IPC；离线、无界面，或无法定位当前工作树的仓库时，只读命令（`search`、`read`、`lint`）与不涉及双链的 `append`、`create` 会自动打印 `[DEGRADED]`，改为按路径直接读写当前工作树的文件，不阻断开发；**但没有本地实现的命令（`backlinks`、`links`、`tags`、`properties`、`prop-set`）与 `move`/`rename` 在降级模式下严格拒绝执行**（退出码 1），防止破坏全库 `[[双链]]`。
- **`docs/raw/` 只读原则**：Agent 永不修改 `docs/raw/` 原稿，也**不主动将 `docs/raw/` 新增文档编译进 `docs/wiki/`**；仅在 `docs/wiki/` 无明确结论时按 `sources` 字段定点回查对应章节。

---

## 操作 1：冷启动召回（Load）

触发时机：读完 `AGENTS.md`、`docs/status.md`、`docs/index.md` 后，准备动手开发、设计或排错之前。

1. 从 `docs/index.md` 挑出与当前层级强相关的 **1~3 篇**核心契约/开发卡阅读。
2. 若涉及特定子模块或历史踩坑，用 Obsidian CLI 按层级/状态精准召回相关笔记（**最多取 Top-5**，切勿遍历整个 `pitfalls/` 目录）：
   ```bash
   python scripts/kb.py search "path:wiki/pitfalls [layer:05-proxy] [status:active]" --limit 5
   ```
3. 根据命中笔记 Frontmatter 中的 `code_paths` 打开对应源码文件开始工作。

---

## 操作 2：任务中途索引检索与图谱跳读（Lookup）

触发时机：编码遇阻、出现 HTTP/WS/Docker/权限报错、或修改共享契约前评估影响面时。

1. **多维属性 + 标签 + 上下文检索**（优先走 Obsidian 内存倒排与属性索引）：
   ```bash
   # 带命中行上下文检索错误码或关键字（免去整篇读取）
   python scripts/kb.py search "SANDBOX_UNAVAILABLE" --path wiki --context --limit 10
   # 多维属性 + 目录 + 标签复合过滤
   python scripts/kb.py search "path:wiki/pitfalls [layer:05-proxy] tag:#websocket 403" --limit 10
   # 查看全库标签分布或单篇 Frontmatter 属性
   python scripts/kb.py tags --counts
   python scripts/kb.py properties "wiki/pitfalls/PIT-001-上游已知高危暗坑汇总.md"
   ```
2. **修改核心契约前必查影响面（反向引用图谱）**：
   ```bash
   python scripts/kb.py backlinks "wiki/contracts/DSH协议与代理契约.md" --counts
   python scripts/kb.py links "wiki/contracts/DSH协议与代理契约.md"
   ```
3. 如需追查原始论证背景，按命中笔记的 `sources` 字段定点查阅 `docs/raw/` 对应章节。

---

## 操作 3：任务收尾双分支反哺与防断链重构（Write-back & Refactor）

触发时机：完成功能开发、实测验证、踩坑修复或笔记重构后，在向用户汇报之前。

### 3.1 并行分支防冲突（单写者原则）
- **并行特性分支**：只新增或更新本层专属 `docs/wiki/` 原子笔记，**禁止修改** `docs/status.md`、`docs/index.md`、`docs/log.md`（留待合入 `main` 时由合并者一次性刷新）。
- **单线开发或合入 `main`**：执行下方完整写回。

### 3.2 双分支决策（防知识库膨胀）
- **分支 A — 有新不变量**（收口 `[待实测]`、踩到新坑、修正外部契约、拍板新决策）：
  - 在 `docs/wiki/{contracts,decisions,layers,pitfalls}/` 新增或更新原子笔记（单篇 **50~150 行**，不抄录大段易过期源码，用 `code_paths` 指向代码），补齐标准 YAML Frontmatter、`[[双链]]` 与五档数字出处标注；
  - **L0 封顶 <= 100 行**：`docs/index.md` 只登记核心骨架（`contracts/`、`decisions/`、`layers/` 与总入口 `PIT-001`）；新增的常规 `pitfalls/PIT-00X-*.md` **不逐条塞进 `docs/index.md`**，依靠规范 Frontmatter 由 Obsidian CLI 召回；若某个核心目录超过 20 篇，拆分目录级 MOC 子索引页而非撑大 `index.md`；
  - 同步更新 `docs/status.md` 并在 `docs/log.md` 末尾追加 2~3 行。
- **分支 B — 纯进度变化**（常规功能编码、修小 Bug、无新不变量）：
  - **禁止新建 wiki 笔记**；只更新 `docs/status.md` 并在 `docs/log.md` 末尾追加 2~3 行。

日志追加命令：
```bash
python scripts/kb.py append "log.md" "\n## YYYY-MM-DD — 简短标题\n- 变更摘要与关联 [[双链]]"
```

### 3.3 `docs/wiki/` 标准 YAML Frontmatter 规范
```yaml
---
type: pitfall         # contract | decision | layer | pitfall
layer: 05-proxy       # 00-precheck | 01-base | 02-auth | 03-presets | 04-runtime | 05-proxy | 06-nginx | 07-reaper | 08-offline | 99-phase2 | cross-cutting
status: active        # active | pending-verification | resolved | superseded
error_sig: [403, Origin, X-Forwarded-Proto]   # type: pitfall 必填，便于报错精准检索
sources:
  - docs/raw/openWebHarness-v1.md#4.6
tags: [pitfall, proxy, dsh, websocket]
code_paths:
  - gateway/app/proxy/ws_proxy.py
updated: 2026-12-04
---
```

### 3.4 防断链重构铁律（严禁裸 `mv` / `ren`）
重命名、归档或移动任何 `docs/wiki/` 笔记时，**必须使用官方 Obsidian CLI**，由 Obsidian 自动重写全库所有 `[[双链]]`：
```bash
python scripts/kb.py move "wiki/pitfalls/PIT-002-旧名.md" "wiki/pitfalls/archive/"
python scripts/kb.py rename "wiki/pitfalls/PIT-002-旧名.md" "PIT-002-新名"
```

---

## 操作 4：全库图谱与结构体检（Lint）

触发时机：每完成 1~2 个开发层级、批量整理笔记后，或用户要求知识库巡检时。

```bash
python scripts/kb.py lint
```

逐项核对并清理输出：
1. **Obsidian 图谱健康**：`unresolved`（必须零死链）、`orphans`（排查孤立页）、`deadends`（评估无出链死胡同，`raw/` 除外）；
2. **结构与预算校验**：修复缺失必填 Frontmatter 字段，确保 `docs/index.md` 不超过 100 行 L0 预算；
3. **代码与口径一致**：核对 `code_paths` 真实路径与 `[待实测]` 收口状态（已实测须改为 `[实测值]` 并注明日期与环境）；
4. 将本次 Lint 结论追加到 `docs/log.md`。
