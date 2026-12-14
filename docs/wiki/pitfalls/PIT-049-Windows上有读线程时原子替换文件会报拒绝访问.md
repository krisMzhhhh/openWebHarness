---
type: pitfall
layer: 03-presets
affects: [03-presets, 12-admin-ui]
severity: medium
status: active
error_sig: [PermissionError, WinError 5, 拒绝访问, os.replace, write_atomic]
sources:
  - gateway/app/presets/fs.py
  - gateway/app/presets/store.py
tags: [pitfall, troubleshooting, windows, atomic-write, presets]
code_paths:
  - gateway/app/presets/fs.py
  - gateway/app/presets/store.py
  - gateway/tests/test_layer12b_presets.py
updated: 2026-12-14
---

# PIT-049：Windows 上目标文件正被读取时，`os.replace` 会报「拒绝访问」

> 在 Windows 宿主机（或挂在 Windows 宿主机目录上的文件）上用「写临时文件再 `os.replace`」更新会被其他线程读取的配置文件之前必读。

## 现象与复现条件
- 角色预设发版或回滚把新内容写到临时文件后，调 `os.replace(tmp, preset.yaml)` 切换指针；在 Windows 上如果恰好有另一个线程打开了 `preset.yaml` 在读（例如 `llm_proxy` 在 `5` 秒缓存过期后收到请求时重读预设，或启动容器时渲染补丁），替换会直接抛 `PermissionError: [WinError 5] 拒绝访问。`（2026-12-14，Windows 11，本地实测）`[实测值]`。
- 实测撞车率（同机探针）：`1` 个读线程每 `1` 毫秒读一次时 `2000` 次替换失败 `423` 次；每 `5` 毫秒读一次时 `1000` 次替换失败 `10` 次；Linux 文件系统允许替换已被打开的文件，不受此限 `[实测值]`。
- 一旦发版在替换顶层 `preset.yaml` 这一步抛错，接口返回 `500`，已完整落盘的 `releases/v<N>/` 仍保留为非活动版本。

## 根因定位
- Windows 的文件共享机制不允许替换或覆盖当前正有句柄打开的目标文件，与 POSIX 的原子重命名语义不同。
- `write_atomic` 原来只调一次 `os.replace`，遇到瞬时占用立刻失败。

## 修复与防复发
- **已修（2026-12-14）**：`gateway/app/presets/fs.py` 的 `write_atomic` 改为在捕获 `PermissionError` 时递增暂停重试（含首次共尝试最多 `10` 次，等待时间每次递增 `10 ms`）；持续拒绝的真实权限错误仍原样抛出。
- `gateway/app/presets/store.py` 写新版本目录前，如果目标版本号目录已存在（上次中途失败留下的半截目录），先重命名为 `.incomplete-<版本>-<时间戳>` 挪开，再建干净目录，不把残余技能混进新版本。若缺件的是当前活动版本，停止发版并提示修复，不能移走在用目录。
- 离线用例 `gateway/tests/test_layer12b_presets.py::test_write_atomic_retries_transient_permission_error`、`test_write_atomic_survives_concurrent_readers` 与 `test_incomplete_release_directory_is_moved_aside_not_reused` 守着这几条。

## 关联笔记
- [[01-03-底座认证与预设注入层]]
- [[12-门户焕新与统一管理后台层]]
- [[PIT-030-容器化网关的补丁0600致DSH启动EACCES]]
