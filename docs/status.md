---
type: status
current_step: 07-reaper
updated: 2026-12-05
---

# 项目实时接力看板（`docs/status.md`）

> 本文件保持 **50 行以内**。并行分支禁止修改，合入 `main` 时由单写者统一刷新。

## 当前状态
- **当前所处阶段**：**第 6 层（Nginx 接入、主程序装配与 PIT-004 核心修复）已完成，一期首个可用闭环跑通，下一入口是第 7 层防误杀回收治理与只读运维视图**
- **前置实测与镜像**：已构建锁定镜像 `openharness-dsh:dsh-v0.2.2-rc.5`（`docker/dsh/`）与 `openharness-gateway:dev`（`docker/gateway/`），跑通 `scripts/verify_dsh_contract.py` 全 10 项验证并产出 [[capacity_and_security]] 与 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]。
- **网关与接入层就绪**：`gateway/` 下离线 `pytest` 175 通过、6 跳过 `[实测值]`；真机联调 `OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_proxy_live.py tests/test_layer6_nginx_live.py -s -v` 全过（2 通过 `[实测值]`），`deploy/nginx/dsh-portal.conf`、`deploy/docker-compose.dev.yml` 与 `scripts/gen_self_signed_cert.py` 已就绪。

## 已拍板前提（2026-12-04 确认）
1. **目标同时在线人数**：当前测试阶段同时在线 `5` 人 `[规划配置值]`（`MAX_RUNNING_CONTAINERS=5`，实测 `15.5 GiB` 宿主机安全上限约 `17` 台 `[实测值]`）
2. **局域网模型网关鉴权**：提供**受限专用子 Key** `[规划配置值]`（禁高权总 Key，见 [[安全边界与个人卷红线]]）
3. **内网自签 HTTPS**：**启用** `[规划配置值]`（Nginx 终结自签 TLS + `COOKIE_SECURE=true`，见 [[ADR-001-技术栈选Python与Nginx必选]]）
4. **审计留存与预设维护**：操作审计日志留存 `30` 天 `[规划配置值]`（见 [[07-08-回收治理与离线交付层]]；岗位预设默认由平台管理员兼任）

## 下一位 Agent 的精确接手入口
- **推荐动作**：按 [[07-08-回收治理与离线交付层]] 实现 **第 7 层（`gateway/app/runtime/{activity,reaper}.py`、`gateway/app/routes/admin.py`、`gateway/app/templates/admin_readonly.html`、`gateway/tests/test_reaper.py`）**。
- **核心契约与注意点**：空闲休眠前必经 `POST /api/session/list`（带 `args: {"_request": {}}`，5 秒超时，Fail-Closed，见 [[DSH协议与代理契约]]）；`Reaper` 仅调 `RuntimeBackend` 与 `StateStore` 抽象，且须补齐网关重启对账防僵尸；[[PIT-004-第5层代理复审遗留的信任边界与热路径开销]] 的 2 个 P2 与主要 P3 已在第 6 层修复，仅剩少量 P3 项。
- **现有底座**：`gateway/app/main.py` 默认装配 `DockerBackend`、代理层与异常脱敏处理器；`DockerBackend` 已带 5s 就绪缓存、`invalidate_ready` 与 `HOST_DATA_DIR` DooD 映射。

## 一期分层进度总览
- [x] 第 0 步：编码前十项实测清单（[[00-编码前十项实测清单]] · 报告见 [[capacity_and_security]]）
- [x] 第 1 层：配置、SQLite 底座与健康探针（[[01-03-底座认证与预设注入层]]）
- [x] 第 2 层：解耦认证授权层 `AuthProvider`（[[01-03-底座认证与预设注入层]]）
- [x] 第 3 层：角色预设与配置注入层 `PresetInjector`（[[01-03-底座认证与预设注入层]]）
- [x] 第 4 层：运行时调度抽象与 `DockerBackend`（[[04-06-调度代理与Nginx接入层]]）
- [x] 第 5 层：高保真前缀透明代理层 `/u/<user>/`（[[04-06-调度代理与Nginx接入层]]）
- [x] 第 6 层：必选接入层 Nginx + 主程序装配（[[04-06-调度代理与Nginx接入层]]）
- [ ] 第 7 层：防误杀回收治理与最小只读运维视图（[[07-08-回收治理与离线交付层]]）
- [ ] 第 8 层：离线全量镜像、安全边界与断网交付（[[07-08-回收治理与离线交付层]]）
