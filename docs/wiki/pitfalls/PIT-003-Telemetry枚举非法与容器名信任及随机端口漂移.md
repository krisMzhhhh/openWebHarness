---
type: pitfall
layer: 04-runtime
status: superseded
tags: [pitfall, batch-index]
sources:
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.5
  - docs/reports/capacity_and_security.md
code_paths:
  - docker/dsh/Dockerfile
  - docker/dsh/entrypoint.sh
  - gateway/app/runtime/docker_backend.py
  - gateway/app/runtime/token_extractor.py
  - gateway/app/config.py
  - gateway/tests/test_docker_backend_live.py
  - scripts/verify_dsh_contract.py
updated: 2026-12-06
---

# PIT-003：第 4 层真机联调捕获的 6 个暗坑（批次索引）

> 已被下面 6 篇取代，本页只留作旧链接的跳转，不再更新（“顺带确认”一节是只记在这里的实测事实）。**环境**：Docker Engine `29.8.2`（Docker Desktop，WSL2 内核 `6.18.58.1-microsoft-standard-WSL2`），docker-py `7.2.0`，镜像 `openharness-dsh:dsh-v0.2.2-rc.5` `[实测值]`（2026-12-05）。**复验入口**：在 `gateway/` 下执行 `OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py -s`。

- [[PIT-013-Telemetry枚举非法]]
- [[PIT-014-容器名不被信任与CIDR]]
- [[PIT-015-握手端点不受Host约束]]
- [[PIT-016-随机端口漂移]]
- [[PIT-017-匿名卷泄漏]]
- [[PIT-018-docker-py易错点]]

## 顺带确认：加固容器可正常启动 DSH
第 0 步只在加固容器里验证过 `bwrap` 不可用，没有验证过 DSH 能否启动。本次实测：`cap_drop=ALL` + `no-new-privileges` + `2g` / `2` 核 / `256` PIDs + 日志轮转 `10m × 3` 的容器，带真实 `data/presets/default` 预设，约 `3.6` 秒就绪，`/favicon.svg` 返回 `200` `[实测值]`。

## 关联笔记
- [[DSH协议与代理契约]]
- [[单Worker防阻塞与背压铁律]]
- [[安全边界与个人卷红线]]
- [[04-06-调度代理与Nginx接入层]]
- [[00-编码前十项实测清单]]
- [[PIT-001-上游已知高危暗坑汇总]]
