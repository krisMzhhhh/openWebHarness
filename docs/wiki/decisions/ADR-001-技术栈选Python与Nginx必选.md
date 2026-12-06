---
type: decision
layer: 01-base
status: active
sources:
  - docs/raw/openWebHarness-v1.md#0.2
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.2
  - docs/raw/openWebHarness-v1.md#附录B
tags: [adr, python, uvloop, nginx, benchmark, deployment]
code_paths:
  - gateway/pyproject.toml
  - docker/gateway/Dockerfile
  - deploy/nginx/dsh-portal.conf
updated: 2026-12-06
---

# ADR-001：技术栈坚持 Python 3.12 + `uvloop`，Nginx 升级必选，网关容器化交付

## 决策结论
1. **网关语言**：坚持 **Python 3.12 + FastAPI + `uvloop` + `httpx` + `websockets` + `docker-py` + Pydantic**，不切换 Node.js/TypeScript 或 Go。
2. **接入层**：将 **Nginx 1.26+** 从“可选”升级为**必选前置组件**。
3. **部署形态**：网关打包为 Docker 容器镜像随全套 5 镜像离线 `.tar` 交付，数据库与预设目录严格外挂宿主机卷。

## 实测数据依据
2026-12-03 在本机 **Docker Desktop（Linux 容器，16 核、约 15.6 GB 内存）** 实测单线程最小 WS 回显中继（200 连接乒乓最坏纯转发负载，环境含 `websockets 17.4`、`uvloop 0.23.0`、`Docker 29.8.2` `[实测值]`）：

| 中继实现 | 200 连接 × 1 KiB | 200 连接 × 16 KiB 单向带宽 | 1000 连接瞬时同时涌入 |
| :--- | :--- | :--- | :--- |
| Python 3.12（默认 asyncio） | 约 `8,500` 帧/秒 `[实测值]` | 未测 | 未测 |
| **Python 3.12（`uvloop`）** | **约 `11,900–13,400` 帧/秒 `[实测值]`** | **约 `69–79` MB/s `[实测值]`** | `65` 个失败，约 `54` 秒稳住 `[实测值]` |
| Node 24 | 约 `16,000` 帧/秒 `[实测值]` | 约 `85` MB/s `[实测值]` | 全部成功，约 `21` 秒 `[实测值]` |
| Nginx（1 worker） | 约 `33,100` 帧/秒 `[实测值]` | 约 `57` MB/s `[实测值]` | 未测 |

- 另测得基础镜像解压体积：`python:3.12-slim` `179 MB`、`node:24-slim` `333 MB` `[实测值]`。

## 核心理由
- **吞吐充裕**：几百人局域网在线流式输出峰值仅在数千帧/秒量级 `[预估区间]`，`uvloop` 比默认循环快约 `40%` `[实测值]`，有 4 倍以上余量；真正延迟在于容器冷启动（2026-12-04 本机 Docker 实测冷启动 `2.83~3.63` 秒、热唤醒 `2.10~2.24` 秒 `[实测值]`），而非网关语言。
- **生态契合**：与上游示例 `gateway.py`（Starlette）同源，`docker-py` 最成熟，Pydantic 运行时强校验更能兜住配置注入与代理契约 Bug；Node 仅快 20%~30% 不值得重写生态，Go 显著拖慢控制面迭代。
- **Nginx 必选**：剥离 TLS 终结、大请求体 `300 MiB` 缓冲、WS `3600s` `[规划配置值]` 长连接超时、SSE 关缓冲与 `/login` 限流，让单 Worker Python 仅面对内网干净连接，同时借内网自签 HTTPS 规避纯 HTTP 下 Cookie 与 `crypto.randomUUID` 隐患。
- **离线可复现**：全容器镜像化确保联网测试与断网生产跑同一制品、支持秒级回滚。

## 已知局限与千人级演进后路
- **局限**：1000 连接瞬时重连风暴下，单线程 Python 会出现 `65` 个失败 `[实测值]`；且单 Worker 下同步阻塞调用会卡全站（由 [[单Worker防阻塞与背压铁律]] 兜底）。
- **三期后路（模块 F）**：规模突破千人级时，将热路径数据面下沉至多进程 **Nginx `auth_request`**（1 worker 实测 `33,100` 帧/秒 `[实测值]`），Python 退回专职做控制面（见 [[99-三期选装模块路由]]）。
