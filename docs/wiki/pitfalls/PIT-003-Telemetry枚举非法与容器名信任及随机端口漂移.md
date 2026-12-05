---
type: pitfall
layer: 04-runtime
status: active
error_sig:
  - expected "FEEDBACK_ONLY" | "DISABLED" but got "OFF"
  - 1 entry did not activate
  - session-telemetry-otel
  - 403 Forbidden
  - /api/remote.mux
  - has no published port
  - anonymous volume
tags: [pitfall, troubleshooting, dsh, telemetry, trusted-host, docker-network, docker-py, volume]
sources:
  - docs/raw/openWebHarness-v1.md#4.1
  - docs/raw/openWebHarness-v1.md#4.5
  - docs/capacity_and_security.md
code_paths:
  - docker/dsh/Dockerfile
  - docker/dsh/entrypoint.sh
  - gateway/app/runtime/docker_backend.py
  - gateway/app/runtime/token_extractor.py
  - gateway/app/config.py
  - gateway/tests/test_docker_backend_live.py
  - scripts/verify_dsh_contract.py
updated: 2026-12-05
---

# PIT-003：第 4 层真机联调捕获的 6 个暗坑（2026-12-05 实测）

> **环境**：Docker Engine `29.8.2`（Docker Desktop，WSL2 内核 `6.18.58.1-microsoft-standard-WSL2`），docker-py `7.2.0`，镜像 `openharness-dsh:dsh-v0.2.2-rc.5` `[实测值]`。**复验入口**：在 `gateway/` 下执行 `OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py -s`。第 5、6、8 层动手前先过一遍本文。

## 1. 镜像默认 `DSH_TELEMETRY_MODE=OFF` 不在 DSH 枚举内
- **现象**：容器一启动，日志即出现 `dsh: warning: 1 entry did not activate` 与 `ValidationError: invalid config: $.mode expected "FEEDBACK_ONLY" | "DISABLED" but got "OFF"`，来源是 `#session-telemetry-otel`。Web 服务照常就绪，所以第 0 步只探 `/favicon.svg` 的验证没有发现。
- **根因**：`docker/dsh/Dockerfile` 写的是 `ENV DSH_TELEMETRY_MODE=OFF`，而 DSH v0.2.2-rc.5 的 telemetry 插件只接受 `FEEDBACK_ONLY` / `DISABLED`。
- **实测**：`OFF` 产生 2 条报错；`DISABLED`、`FEEDBACK_ONLY`、不设置均为干净日志，就绪耗时都约 `1.9` 秒，没有差别 `[实测值]`。
- **修复**：调度层启动容器时显式注入 `DSH_TELEMETRY_MODE`（配置项 `CONTAINER_TELEMETRY_MODE`，默认 `DISABLED`），不再依赖镜像默认值；真机测试断言日志不含 `ValidationError`。
- **遗留**：Dockerfile 属第 8 层制品，建议改为 `DISABLED` 后重建镜像并重跑 `scripts/verify_dsh_contract.py`。该脚本的 `default_env_boot_ok` 只判断是否就绪、不判断日志是否干净，容易再次漏掉。

## 2. `docker_network` 模式下 DSH 不信任自己的容器名
- **现象**：容器不发布端口、网关按容器名拨号时，握手能拿到 `dsh-auth-*` Cookie，但 `/api/*` 与 WebSocket `/api/remote.mux` 一律 `403 Forbidden`。
- **实测矩阵**（同网络内发裸请求，带 Cookie、不带 `Origin`）`[实测值]`：

| `DSH_TRUSTED_HOSTS` | 拨号 `Host` | `GET /api/remote.mux` |
| :--- | :--- | :--- |
| `portal.local` | 容器名 `dsh-user-<uid>:3080` | `403` |
| `portal.local` | 容器 IP | `101` |
| `portal.local,dsh-user-<uid>` | 容器名 `dsh-user-<uid>:3080` | `101` |
| `portal.local,dsh-user-<uid>` | 容器 IP | `101` |

- **根因**：DSH 自动信任自身监听 IP（`entrypoint.sh` 另加 `localhost` / `127.0.0.1`），但容器名只有写进 `--trusted-host` 才被信任。`DSH_TRUSTED_HOSTS` **不支持 CIDR**：传 `172.18.0.0/16` 会让 DSH 启动即崩溃、日志没有 launch 行 `[实测值]`。
- **修复**：`DockerBackend` 在 `docker_network` 模式下把容器名追加进 `DSH_TRUSTED_HOSTS`，并始终按容器名拨号——容器 IP 每次重启都会变，不能当拨号地址。

## 3. 握手端点 `GET /?token=` 不受 Host 白名单约束
- **现象**：`DSH_TRUSTED_HOSTS=portal.local` 下，用 `Host: evil.example` 请求 `GET /?token=<launch token>` 仍返回 `303` 并下发 `dsh-auth-*` Cookie `[实测值]`。
- **含义**：`--trusted-host` 保护的是**鉴权后**的路由，不保护 launch token 换 Cookie 这一步。谁能连到端口并拿到 token，谁就能换来会话。
- **结论**：容器端口只能绑定回环地址或只在容器网络内可达。`Settings` 已强制 `CONTAINER_HOST_BIND` 必须是回环地址，`docker_network` 模式不发布任何端口。

## 4. 随机宿主端口每次启动都会变；启动即崩的容器没有端口
- **现象**：`PortBindings` 的 `HostPort` 为空时，Docker 每次 `start` 都重新分配端口——同一容器停再启，前后端口不同 `[实测值]`。
- **修复**：端点在每次启动后重新读取，不做缓存；`get_endpoint()` 与 `ensure_running()` 都实时 `inspect`。
- **连带问题**：容器在 `start` 内立刻退出时 `NetworkSettings.Ports` 为空，若先计算端点，会报出误导性的 `has no published port`。现改为启动后先复查状态，非运行态直接抛带退出码的 `ContainerExitedError`。

## 5. 镜像声明了 `VOLUME /home/node/.dsh`，删容器不带 `-v` 会泄漏匿名卷
- **现象**：开发机上曾留有 6 个 `2026-12-04 15:02~15:16Z` 创建的悬空匿名卷，时间与验证脚本的运行吻合；本次手工预实验也留下 1 个 `[实测值]`。
- **根因**：不带挂载启动该镜像时，Docker 为声明的 `VOLUME` 路径自动创建匿名卷；`docker rm` 不带 `-v`（API 的 `v=False`）不会回收它。
- **修复**：`DockerBackend` 始终把个人命名卷挂在 `/home/node/.dsh`（正好覆盖镜像声明的唯一卷路径），删壳用 `v=False` 以保证**任何情况下都不删卷**；真机测试断言「镜像声明的卷路径 ⊆ 后端已挂载的路径」，镜像升级后多出未覆盖的卷会立刻报错。
- **建议**：`scripts/verify_dsh_contract.py` 的 `docker_rm_force` 加上 `-v`。

## 6. docker-py 7.2.0 的四个易错点
- **`volumes` 字典以宿主侧为键**：写法是 `{宿主源: {"bind": 容器目标, "mode": "ro"}}`，与其文档字符串的描述相反，以已装源码 `convert_volume_binds` 为准。键值写反不会报错，只会挂错位置。
- **`Container.attrs` 是缓存**：任何 `await` 之后都要重新 `containers.get()`，否则读到旧状态（`docker stop` 之后立刻读 `status` 仍是 `running`）。
- **每次构造客户端都会请求 `GET /version`**：`DockerClient(version=None)` 在构造时协商版本。经 `tecnativa/docker-socket-proxy`（契约锁定的最小开关集，未显式设 `VERSION=1`）实测放行，协商得 API `1.56`，约 `7 ms`；卷、建/启/查/日志/按标签筛选列表/停/删全部放行，`exec` 仍被 `403` 拦截 `[实测值]`。
- **`containers.run(remove=True)` 可能返回 `None`**：拿输出要用 `create` → `start` → `wait` → `logs` → `remove`。

## 顺带确认：加固容器可正常启动 DSH
第 0 步只在加固容器里验证过 `bwrap` 不可用，没有验证过 DSH 能否启动。本次实测：`cap_drop=ALL` + `no-new-privileges` + `2g` / `2` 核 / `256` PIDs + 日志轮转 `10m × 3` 的容器，带真实 `data/presets/default` 预设，约 `3.6` 秒就绪，`/favicon.svg` 返回 `200` `[实测值]`。

## 关联笔记
- [[DSH协议与代理契约]]
- [[单Worker防阻塞与背压铁律]]
- [[安全边界与个人卷红线]]
- [[04-06-调度代理与Nginx接入层]]
- [[00-编码前十项实测清单]]
- [[PIT-001-上游已知高危暗坑汇总]]
