---
type: status
current_step: 04-runtime
updated: 2026-12-05
---

# 项目实时接力看板（`docs/status.md`）

> 本文件保持 **50 行以内**。并行分支禁止修改，合入 `main` 时由单写者统一刷新。

## 当前状态
- **当前所处阶段**：**第 5 层已合入 `main`，下一入口是第 6 层 Nginx 与装配**
- **前置实测与镜像**：已构建锁定镜像 `openharness-dsh:dsh-v0.2.2-rc.5`（`docker/dsh/`），跑通 `scripts/verify_dsh_contract.py` 全 10 项验证并产出 [[capacity_and_security]] 与 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]。
- **网关底座已就绪**：`gateway/` 为 uv 工作区成员——在 `gateway/` 下 `uv sync --extra dev` 安装、`uv run pytest` 跑测试、`uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8080` 启动；本地 HTTP 调试需复制 `gateway/.env.example` 为 `gateway/.env`。

## 已拍板前提（2026-12-04 确认）
1. **目标同时在线人数**：当前测试阶段同时在线 `5` 人 `[规划配置值]`（`MAX_RUNNING_CONTAINERS=5`，实测 `15.5 GiB` 宿主机安全上限约 `17` 台 `[实测值]`）
2. **局域网模型网关鉴权**：提供**受限专用子 Key** `[规划配置值]`（禁高权总 Key，见 [[安全边界与个人卷红线]]）
3. **内网自签 HTTPS**：**启用** `[规划配置值]`（Nginx 终结自签 TLS + `COOKIE_SECURE=true`，见 [[ADR-001-技术栈选Python与Nginx必选]]）
4. **审计留存与预设维护**：操作审计日志留存 `30` 天 `[规划配置值]`（见 [[07-08-回收治理与离线交付层]]；岗位预设默认由平台管理员兼任）

## 下一位 Agent 的精确接手入口
- **推荐动作**：按 [[04-06-调度代理与Nginx接入层]] 实现 **第 6 层（`deploy/nginx/dsh-portal.conf`、Compose 编排，开启 `COOKIE_SECURE=true` / `PUBLIC_ORIGIN`）**。网关侧 `create_app(runtime=...)` 已自动装配代理；必配项、装配要点与过关标准见该开发卡第 6 层一节。
- **动手前先读**：[[PIT-004-第5层代理复审遗留的信任边界与热路径开销]]——第 5 层合入前复审的遗留问题，其中两个 P2（上游 `Set-Cookie` 可覆盖会话 Cookie；就绪门控每请求 1 次 Docker `inspect` 加 1 次探活、无缓存）建议在第 6 层一并处理。
- **代理层底座**：`gateway/app/proxy/`（`handshake.py`、`http_proxy.py`、`ws_proxy.py`）与 `gateway/app/routes/{portal,proxy}.py`；全量 `pytest` 162 通过、5 跳过，真机联调须显式开启：`OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_proxy_live.py -s -v`（真机套件不覆盖 SSE）。契约见 [[DSH协议与代理契约]] 与 [[单Worker防阻塞与背压铁律]]，动手前先读 [[PIT-003-Telemetry枚举非法与容器名信任及随机端口漂移]]。

## 一期分层进度总览
- [x] 第 0 步：编码前十项实测清单（[[00-编码前十项实测清单]] · 报告见 [[capacity_and_security]]）
- [x] 第 1 层：配置、SQLite 底座与健康探针（[[01-03-底座认证与预设注入层]]）
- [x] 第 2 层：解耦认证授权层 `AuthProvider`（[[01-03-底座认证与预设注入层]]）
- [x] 第 3 层：角色预设与配置注入层 `PresetInjector`（[[01-03-底座认证与预设注入层]]）
- [x] 第 4 层：运行时调度抽象与 `DockerBackend`（[[04-06-调度代理与Nginx接入层]]）
- [x] 第 5 层：高保真前缀透明代理层 `/u/<user>/`（[[04-06-调度代理与Nginx接入层]]）
- [ ] 第 6 层：必选接入层 Nginx + 主程序装配（[[04-06-调度代理与Nginx接入层]]）
- [ ] 第 7 层：防误杀回收治理与最小只读运维视图（[[07-08-回收治理与离线交付层]]）
- [ ] 第 8 层：离线全量镜像、安全边界与断网交付（[[07-08-回收治理与离线交付层]]）
