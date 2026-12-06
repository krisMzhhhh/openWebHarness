---
type: pitfall
layer: 06-nginx
status: superseded
tags: [pitfall, batch-index]
sources:
  - docs/raw/openWebHarness-v1.md#4.6
code_paths:
  - gateway/tests/test_layer6_nginx_live.py
  - gateway/app/main.py
  - gateway/app/proxy/http_proxy.py
  - docker/gateway/Dockerfile
updated: 2026-12-06
---

# PIT-006：第 6 层 Nginx 真机测试的两个时序坑（批次索引）

> 已被下面 2 篇取代，本页只留作旧链接的跳转，不再更新。2026-12-06 在 `gb/06` 做第 7 层验证时，`tests/test_layer6_nginx_live.py` 重复运行约每 3 次挂起 1 次。两个坑都在测试与平台层，**与第 7 层代码无关**：挂起发生在应用的 lifespan 关闭之前，第 7 层的清理代码根本还没开始执行。环境：Windows，Python `3.12.16`，uvicorn `0.55.0`，`ProactorEventLoop`，Docker `29.8.2`，`nginx:1.27-alpine` `[实测值]`。

- [[PIT-019-uvicorn关闭挂死]]
- [[PIT-020-假上游keep-alive竞争]]

## 关联笔记
- [[04-06-调度代理与Nginx接入层]]
- [[单Worker防阻塞与背压铁律]]
- [[DSH协议与代理契约]]
- [[07-08-回收治理与离线交付层]]
- [[PIT-004-第5层代理复审遗留的信任边界与热路径开销]]
- [[PIT-001-上游已知高危暗坑汇总]]
