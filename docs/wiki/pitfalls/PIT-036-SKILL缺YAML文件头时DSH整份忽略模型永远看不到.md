---
type: pitfall
layer: 03-presets
affects: [03-presets, 10-companion, 12-admin-ui]
severity: medium
status: active
error_sig: ['skill file ... ignored: missing YAML frontmatter', SKILL.md, frontmatter, 什么时候该用伴侣 MCP]
sources:
  - dsh-v0.2.2-rc.5 镜像内 @deepseek-ai/dsh-skill-filesystem/lib/index.js（parseFrontmatter、isSkillName）
tags: [pitfall, troubleshooting, skills, dsh, presets, companion]
code_paths:
  - data/presets/default/skills/companion/SKILL.md
  - gateway/app/presets/injector.py
  - gateway/tests/test_presets.py
updated: 2026-12-08
---

# PIT-036：`SKILL.md` 开头没有 YAML 文件头时，DSH 把整份技能忽略，模型永远看不到

> 改 `data/presets/<角色>/skills/` 下任何技能、给角色加新技能、或指望技能去引导模型（比如什么时候用伴侣 MCP）之前必读。

## 现象与复现条件
- 角色技能靠只读挂载加 `DSH_BUNDLED_SKILL_DIR` 下发，文件在容器里看得到，但模型的表现像从未读过：员工说「桌面」「我的电脑」，模型仍去用容器里的工具，要每次自己交代「用 MCP」。
- 复现条件：`SKILL.md` 第一行不是 `---`，或文件头里没有 `name` / `description`。2026-12-08 之前仓库里四份技能（`default` 与 `admin` 各一份 `companion`、`example`）都是这样 `[实测值]`。

## 根因定位
- `@deepseek-ai/dsh-skill-filesystem` 解析每个 `SKILL.md` 时要求：第一行恰为 `---`，有对应的结束 `---`，文件头是合法 YAML 且含字符串 `name` 与 `description`；`name` 还要匹配 `^[a-z0-9]+(?:-[a-z0-9]+)*$`。任何一条不满足就记一条 `skill file <路径> ignored: …` 并整份跳过 `[上游锁定值]`（镜像 `dsh-v0.2.2-rc.5` 内 `dsh-skill-filesystem/lib/index.js`）。
- 这条告警在容器的标准输出里看不到，所以文件明明被忽略了，启动日志却是干净的。

## 修复与防复发
- 已修（2026-12-08）：四份技能补上文件头（`name`、`description`，伴侣技能另加 `whenToUse`）；用镜像里同一个 `yaml` 解析库和同样的规则复核，`default` 与 `admin` 两套都能读出 `[实测值]`。
- 写法：

  ```markdown
  ---
  name: companion
  description: "操作员工本人电脑上的文件和本机 Chrome 浏览器……先读这份说明。"
  whenToUse: "用户要读写自己电脑上的文件，或要在自己电脑的浏览器里办事。"
  ---

  # 正文
  ```

- 模型平时只看到 `name` 与 `description`（和 `whenToUse`），正文在它决定用这个技能时才读：触发条件要写进 `description`，不能只写在正文里。
- 防复发：新增或修改技能后，用 `docs/reports/dsh_sandbox_landlock_recheck.md` 同批用的办法核一遍——在 DSH 镜像里按加载器的规则解析一遍文件头。单测里造出来的假技能文件（`# skill`、`# Demo Skill`）只用来算哈希，不代表 DSH 读得出来。

## 关联笔记
- [[01-03-底座认证与预设注入层]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[PIT-008-补丁整段替换config]]
