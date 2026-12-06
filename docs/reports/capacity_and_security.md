---
type: report
updated: 2026-12-04
---

# 编码前十项契约、容量与安全实测报告（`docs/reports/capacity_and_security.md`）

- **实测日期**：2026-12-04
- **实测环境**：Docker Engine `29.8.2`（Docker Desktop Linux VM，内核 `6.18.58.1-microsoft-standard-WSL2`，`32` 逻辑核，`15.5 GiB` 可用内存）`[实测值]`
- **被测制品**：`openharness-dsh:dsh-v0.2.2-rc.5`（基于上游锁死摘要 `ghcr.io/sredevopsorg/deepseek-kubernetes-sandbox:dsh-v0.2.2-rc.5@sha256:9f2c8b6f20246731617e60c8da451bd08a59d4c5245974449a47494a20cb22d4`，DSH commit `9c2670d3bce5275e0d1610272958121af87787bb`）
- **复验脚本**：`uv run --python 3.12 --no-project scripts/verify_dsh_contract.py`（纯标准库零外网依赖，全 10 项 `PASS`）

---

## 一、十项实测逐项结论

| 编号 | 验证项 | 实测数据与结论 | 口径状态 |
| :--- | :--- | :--- | :--- |
| **1** | **基础契约** | `:3080` 监听；`GET /favicon.svg` 返 `200`（`3,634 B`），未认证 `GET /` 返 `401`；日志匹配 `dsh web: http://.../?token=...`；服务端 `GET /?token=...` 返 `303` 并下发 `dsh-auth-<43位ID>` Cookie，携带后 `GET /` 返 `200`（`41,184 B`）。 | `[实测值]` |
| **2** | **子路径挂载与代理围栏** | `DSH_PUBLIC_URL=https://portal.local/u/alice/` + `DSH_TRUSTED_HOSTS=portal.local` 下：`/u/alice` `308` 跳转、首页及 API 全通；合并模块 `/plugins/??...` 原样透传返 `200`（单包约 `5.33 MiB`），重编码为 `%3F%3F` 立返 `404`；伪造跨站 `Origin` 返 `403`；`/api/remote.mux` WS 以拨号地址 `<ip>:<port>` 独立握手返 `101`，误复用浏览器 `Host` Cookie 返 `401`。 | `[实测值]` |
| **3** | **配置树与 `--patch` 字段锁定** | 导出完整配置树并完成 `cordis.patch.yml` + 模拟内网大模型完整对话闭环验证（输出 `Working... Done!`）；7 项精确字段见下方第二节，同时捕获 4 个关键补丁约束（见 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]）。 | `[实测值]` |
| **4** | **命令沙箱（`bwrap` / Landlock）** | 在 WSL2 内核默认容器与 `--cap-drop=ALL --security-opt=no-new-privileges:true` 加固容器下，`LSM=NONE` 且 `bwrap --ro-bind / / true` 均报错 `No permissions to create a new namespace`。正式拍板采用「容器即边界 + 保留审批」（`container-guarded` 预设）。 | `[实测值]` |
| **5** | **`POST /api/session/list` 包络** | 空闲返回 HTTP `200`：`{"type":"server-response","rpcId":"...","result":{"ok":true,"value":{"items":[]}}}`；会话项含 `sessionId`、`running`（布尔值）、`updatedAt`、`cwd`；**省略 `_request` 参数时 HTTP 仍为 `200`，但 `result.ok=false` 且报错 `gateway/arguments-invalid: missing "_request"`**（解析器必须先判 `result.ok === true`）。 | `[实测值]` |
| **6** | **插件落盘、市场与构建期预装** | 插件落盘于 `/home/node/.dsh/profiles/web/`（独立 pnpm 工程，装入首个本地 `.tgz` 插件后整卷约 `67 MiB`）；默认 `web` 未挂载市场，通过 `- insert: [plugin-market, ui-plugin-market]` 成功开启 `/api/pluginMarket/listIndexes`（返 `200`）；BuildKit 下构建期写入 `/home/node/.dsh` 可保留进镜像层（仅初始化新空卷生效）。 | `[实测值]` |
| **7** | **`--network none` 零外网启动** | `entrypoint.sh` 无外网卡时自动回退绑定 `127.0.0.1`；`--network none` 下 **`2.38` 秒**就绪，`/favicon.svg` 返 `200` 且零外网报错。 | `[实测值]` |
| **8** | **Cookie 与前端加密接口兼容** | 扫描确认 `@deepseek-ai/dsh-util-crypto`、`dsh-client-ui-file-drag`、`dsh-client-ui-sidebar-right` 等 `25+` 处直接调用 `randomUUID` / 剪贴板等浏览器 `SecureContext` 接口；纯 HTTP 局域网 IP 访问会被浏览器禁用，**Nginx 自签 HTTPS + `COOKIE_SECURE=true` 必选成立**。 | `[实测值]` |
| **9** | **容量与耗时基线** | 镜像虚拟体积 **`2,058.17 MiB`**；冷启动 **`2.83~3.63` 秒**，热唤醒（`docker start`）**`2.10~2.24` 秒**；单容器空闲内存 **`361~400 MiB`**（`12` PIDs，CPU `< 0.3%`），并发跑任务峰值内存 **`616.6~623.7 MiB`**；空命名卷 **`44 KiB`**，装插件后 **`67 MiB`**。按公式 `15.5×1024×0.7÷623.7 ≈ 17` 台，当前拍板 `MAX_RUNNING_CONTAINERS=5` 具备 **3 倍以上安全余量**。 | `[实测值]` |
| **10** | **安全链路与技术选型收口** | ① `docker-socket-proxy` 最小集锁定（见第三节），`POST /exec/<id>/start` 实测返 **`403`** 阻断；② Skills 选定 **只读挂载 + `DSH_BUNDLED_SKILL_DIR=/etc/openharness/skills`**（零个人卷写入）；③ Python 3.12 下 `argon2-cffi` 预编译 wheel 实测可用（`60.6 ms`/次），`hashlib.scrypt` 零依赖备选（`112.9 ms`/次）；④ 目标 Ubuntu 生产宿主机 `DOCKER-USER` 防火墙待上线部署机最终核验。 | 部分 `[待实测]`（仅 Ubuntu 宿主机防火墙） |

---

## 二、`cordis.patch.yml` 精确配置键锁定清单（供第 3 层 `PresetInjector` 直接编码）

> **重要语法约束**：① CLI 顺序必须为 `dsh web --patch /etc/openharness/cordis.patch.yml --no-open ...`；② 对既有 `id` 的补丁会**整段替换 `config`**，不可只写增量字段（详见 [[PIT-002-Cordis补丁整段替换与权限预设校验崩溃]]）。

```yaml
# 1. 统一内网大模型路由（providers 必须为按路由名索引的字典）
- id: llm-pi-ai
  config:
    providers:
      lan-gateway:
        displayName: LAN Model Gateway
        api: openai-completions
        baseURL: http://llm-gateway.internal:8000/v1
        apiKeyEnv: OPENHARNESS_LLM_SUBKEY
        models:
          - id: deepseek-v3
            name: DeepSeek V3 (LAN)
            contextWindow: 65536
            maxTokens: 8192

# 2. 默认选中模型
- id: agent-default-model
  config:
    provider: lan-gateway
    model: deepseek-v3

# 3. 局域网公共 MCP（强制 streamable-http，禁 npx stdio）
- id: mcp-manager
  config:
    servers:
      lan-kb:
        transport: streamable-http
        url: http://mcp-kb.internal:8080/mcp
        headers:
          X-OpenHarness-Role: developer

# 4. 离线插件包仓库（指向局域网 Verdaccio，清空公网回退源并收紧离线超时）
- id: plugin-manager
  config:
    registry: http://verdaccio:4873/
    fallbackRegistries: []
    githubConnectionTimeoutMs: 2000
    gitTransportTimeoutMs: 2000
    detailFetchTimeoutMs: 2000

# 5. 容器即边界 + 保留命令交互审批（三段必须成套声明，否则启动抛错）
- id: sandbox-policy
  config:
    mode: danger-full-access

- id: approval
  config:
    policy: ask

- id: permission
  config:
    presets:
      read-only: { sandbox: read-only, approval: ask, name: read-only }
      workspace-write: { sandbox: workspace-write, approval: ask, name: workspace-write }
      danger-full-access: { sandbox: danger-full-access, approval: never, name: danger-full-access }
      container-guarded:
        sandbox: danger-full-access
        approval: ask
        name: container-guarded
        description: Container boundary with interactive command approval.
    defaultPreset: container-guarded

# 6. 显式挂载离线插件市场（默认 web profile 未挂载）
- insert:
    - id: plugin-market
      name: '@deepseek-ai/dsh-plugin-market'
      disabled: !!js "!ctx.get('profileContext')"
      config:
        indexes:
          - http://verdaccio:4873/index.json
        fetchTimeoutMs: 3000
        detailGitTimeoutMs: 3000
    - id: ui-plugin-market
      name: '@deepseek-ai/dsh-client-ui-plugin-market'
```

- **7. 角色 Skills 只读注入（免改个人卷）**：宿主机目录只读挂载 `-v <role_skills_dir>:/etc/openharness/skills:ro`，并注入环境变量 `DSH_BUNDLED_SKILL_DIR=/etc/openharness/skills`（`dsh-skill-filesystem` 原生以 `trustedHost: true` 扫描，跨 `standard`/`ptc`/`cordis` 全部预设生效，且对 `/home/node/.dsh` 零写入）。

---

## 三、`docker-socket-proxy` 最小开关集与安全结论

- **实测锁定环境变量**：
  `CONTAINERS=1`、`POST=1`、`ALLOW_START=1`、`ALLOW_STOP=1`、`ALLOW_RESTARTS=1`、`VOLUMES=1`、`IMAGES=1`、`NETWORKS=1`、`INFO=1`、`PING=1`、**`EXEC=0`** `[实测值]`。
- **关键实测发现**：
  1. `POST=1` 已覆盖 `DELETE /containers/<id>`（实测返回 `204`），第 7 层 `Reaper` 清理 24h 停机容器壳无需额外非标准开关；
  2. `EXEC=0` 下，`POST /containers/<id>/exec` 因匹配 `/containers/` 前缀仍返回 `201`，但真正触发命令执行的 **`POST /exec/<exec_id>/start` 被严格拦截返回 `403 Forbidden`** `[实测值]`。
- **剩余上线前动作**：在最终 Ubuntu 部署宿主机实测运行 `deploy/firewall/docker-user-egress.sh`，核验 `DOCKER-USER` 四类出站白名单规则链生效 `[待实测：目标 Ubuntu 宿主机防火墙生效]`。
