---
type: index
updated: 2026-12-11
---

# 知识库地图（`docs/index.md`）

> 只回答“有哪些笔记”。进度与下一步看 [[status]]，变更记录看 [[log]]，知识库规则看 `.agents/skills/openharness-kb/SKILL.md`。上限 100 行，每篇笔记占一行；某一类超过 20 篇时，把这一类拆成它自己的索引页，这里只留一行。

## 契约：必须一直成立的规则（`wiki/contracts/`）
- [[DSH协议与代理契约]]
- [[单Worker防阻塞与背压铁律]]
- [[安全边界与个人卷红线]]
- [[分层与解耦契约]]

## 决策记录（`wiki/decisions/`）
- [[ADR-001-技术栈选Python与Nginx必选]]
- [[ADR-002-采用前缀路由与双插槽解耦]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]

## 开发卡：每层做什么、怎么验收（`wiki/layers/`）
- [[00-编码前十项实测清单]]
- [[01-03-底座认证与预设注入层]]
- [[04-06-调度代理与Nginx接入层]]
- [[07-08-回收治理与离线交付层]]
- [[09-二期前置实测与数据弹性底座层]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[11-内置LLM计量与配额治理层]]
- [[12-门户焕新与统一管理后台层]]
- [[13-受控运维面板与模板工作台层]]
- [[99-三期选装模块路由]]

## 踩坑记录（`wiki/pitfalls/`）
一坑一篇。动某一层之前，先读该层开发卡里的“动手前必读的坑”。严重度：高 = 启动失败、数据丢失或安全问题；中 = 功能错误或难排查的偶发问题；低 = 日志噪声或测试工具层面。下面的表由 `python scripts/kb.py sync` 按各篇 Frontmatter 生成，不要手工编辑。
<!-- kb:pit-table:start -->
- [[索引-踩坑]]：全部坑笔记的坑表（38 篇）
<!-- kb:pit-table:end -->

## 实测报告（`reports/`，写完不再改）
- [[capacity_and_security]] — 编码前十项契约、容量与安全实测
- [[dsh_sandbox_landlock_recheck]] — DSH 内置沙箱复核：加固容器里 Landlock 可用，`container-guarded` 从不弹审批（第 4 项的更正，2026-12-08）
- [[phase2_precheck_contracts]] — 二期前置六项探针实测（P2-1 ~ P2-6）与前端呈现
- [[live_tests_windows_docker_desktop]] — 一期第 4~7 层与二期第 9、10 层真机 Docker 用例在 Windows / Docker Desktop 上的实测记录（2026-12-07）

## 方案原文（`raw/`，只读）
- [[openWebHarness-v1]]、[[openWebHarness-v1-dev-order]] — 一期方案与开发顺序
- [[openWebHarness-v2]]、[[openWebHarness-v2-dev-order]] — 二期方案与开发顺序
- [[openWebHarness-v3-roadmap]] — 三期选装模块蓝图
