---
type: pitfall
layer: cross-cutting
affects: [01-base, 02-auth, 03-presets, 04-runtime, 05-proxy, 06-nginx, 07-reaper, 08-offline, 09-base-v2, 10-companion, 11-metering, 12-admin-ui, 13-ops-template]
severity: medium
status: resolved
error_sig: ["Error:", Missing required parameter, not found, Command not found, exit 0, rename, move, append]
sources:
  - scripts/kb.py
tags: [pitfall, troubleshooting, tooling, obsidian, kb, windows]
code_paths:
  - scripts/kb.py
  - gateway/tests/test_kb_tooling.py
updated: 2026-12-10
---

# PIT-044：Obsidian 命令行报错时退出码仍是 `0`，`kb.py` 曾把失败的追加、改名和移动当成成功

> 用 `kb.py` 追加日志、建笔记，尤其是 `kb.py rename` / `move` 之后必读。2026-12-10 之前，退出码 `0` 不代表做成了。

## 现象与复现条件
- 2026-12-10，`python scripts/kb.py append log.md ""` 打印 `Error: Missing required parameter: content=<text>` 和一行用法说明，进程退出码却是 `0` `[实测值]`（Windows，Obsidian 命令行 `%LOCALAPPDATA%\Programs\Obsidian\obsidian.COM`）。
- 同一天用不改文件的命令逐个试过，每一种失败都是「标准输出第一个非空行以 `Error:` 开头、退出码 `0`」`[实测值]`：参数缺失（`append` 缺 `content`、`search` 缺 `query`）、子命令不存在、`read` / `rename` / `move` 的目标笔记不存在。

## 根因定位（2026-12-10）
- 退出码是 Obsidian 命令行给的，它不为这些失败置非零值，报错只写在标准输出里。
- `kb.py` 的 `cmd_write`（`append` / `create`）、`cmd_obsidian_passthrough`（`rename` / `move` 等）和 `cmd_search` 原来都把命令行的退出码原样返回。`Error: …` 虽然打印出来了，但只看退出码的调用方（脚本、别的测试、按「命令成功」往下走的 Agent）会把失败当成功。`rename` / `move` 最要紧：它们负责改名后同步全库 `[[双链]]`，失败了却被当成成功，下一步就是带着断链继续干活。
- 与 [[PIT-042-知识库追加内容超过4087字节时静默丢弃且返回成功]] 同根，都是 `kb.py` 只信退出码。那一篇是「悄悄不写、没有任何输出」，本篇是「明明白白报了错」。

## 修复与防复发
- 2026-12-10 已在 `scripts/kb.py` 修：新增 `_cli_failure` 与 `_exit_code`，标准输出或标准错误的第一个非空行以 `Error:` 开头就按失败处理，退出码置 `1`，并在标准错误上补一行 `[ERROR] Obsidian 命令行报错，按失败处理：…`。`cmd_write`、`cmd_obsidian_passthrough`、`cmd_search` 三处都改走它。由 `gateway/tests/test_kb_tooling.py::test_cli_errors_exit_nonzero_even_when_the_cli_returns_zero` 锁死：换回修复前的 `kb.py`，这个用例失败 `[实测值]`。
- 只认第一个非空行，是为了不把笔记正文里以 `Error:` 开头的句子（`read`、`search` 的正常输出）误判成失败。
- 不要绕开 `kb.py` 直接调 Obsidian 命令行；非要调，就看输出里有没有 `Error:`，别看退出码。

## 关联笔记
- [[PIT-042-知识库追加内容超过4087字节时静默丢弃且返回成功]]
