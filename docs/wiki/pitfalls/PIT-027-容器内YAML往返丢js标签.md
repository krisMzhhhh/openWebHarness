---
type: pitfall
layer: 09-base-v2
affects: [03-presets, 09-base-v2, 10-companion]
severity: medium
status: active
error_sig: ['!!js', 'unknown tag !<tag:yaml.org,2002:js>', js-yaml, 标签丢失, cordis.patch.yml]
sources:
  - docs/reports/phase2_precheck_contracts.md
tags: [pitfall, troubleshooting, cordis-patch, yaml, dsh]
code_paths:
  - gateway/app/presets/injector.py
  - docker/dsh/entrypoint.sh
  - scripts/verify_v2_contracts.py
updated: 2026-12-06
---

# PIT-027：在容器里把补丁 YAML 读一遍再写出来会弄坏 `!!js` 标签

> 想在 `entrypoint.sh` 里合并或改写 `cordis.patch.yml` 之前必读；给网关渲染器换 YAML 库之前也读。

## 现象与复现条件
- 拿网关渲染出的每用户补丁（里面有 `disabled: !!js "!ctx.get('profileContext')"` 这类表达式），在 `dsh-v0.2.2-rc.5` 镜像里用自带的两个 YAML 库各做一次「读入再写出」`[实测值]`（2026-12-06）：
  - `yaml 2.9.1` 默认 `parse` 再 `stringify`：不报错，但 `!!js` 标签被静默丢弃；
  - `js-yaml 4.3.2` 默认 `load`：直接抛 `unknown tag !<tag:yaml.org,2002:js> (26:82)`。

## 根因定位
- `!!js` 不是标准 YAML 标签，只有 DSH 自己（`entryListSchema`）和网关的 `_Dumper` 认识它。通用库要么丢标签要么报错，而丢标签是静默的：合并后的补丁看起来正常，`disabled` 却变成了一句普通字符串。

## 修复与防复发
- 不在容器里解析再改写补丁。每用户补丁由网关用 `gateway/app/presets/injector.py` 的 `_Dumper` 一次渲染成稿：实测 `!!js` 原样保留、`--dump-config` 原样输出 `[实测值]`（P2-6）。令牌同样不落字面量，写成 `Authorization: !!js "'Bearer ' + process.env.OPENHARNESS_COMPANION_TOKEN"` 从环境变量取，实测可用。
- 确需在容器内改补丁时，只能做文本级的追加（在文件末尾续写新的列表项），不能经过 YAML 库往返。
- `scripts/verify_v2_contracts.py` 的 P2-6 同时固定了「网关渲染器保留标签」和「容器内往返会丢标签」两件事，升级镜像后两种库的行为若有变化会先报出来。

## 关联笔记
- [[phase2_precheck_contracts]]
- [[PIT-008-补丁整段替换config]]
- [[PIT-007-patch参数顺序错位]]
- [[ADR-004-内置LLM计量代理与纯文本预设快照]]
- [[09-二期前置实测与数据弹性底座层]]
