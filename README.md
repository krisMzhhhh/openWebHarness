# openWebHarness

OpenWebHarness 在受信内网中为每位员工提供独立的原生 DSH 工作空间，包含角色预设、空闲回收、模型计量和管理后台。Windows 与 Linux 可使用本地伴侣。生产断网整包、私有插件源和非受信多租户隔离的交付状态见[三期路线](./docs/wiki/layers/99-三期选装模块路由.md)。

## 本机开发

1. 从仓库根目录生成本地 TLS 证书，并构建默认预设使用的 DSH 镜像。

   ```bash
   python scripts/gen_self_signed_cert.py
   docker build -f docker/dsh/Dockerfile -t openharness-dsh:dsh-v0.2.2-rc.5 .
   ```

2. 复制 [Compose 环境变量模板](./deploy/.env.dev.example) 为 `deploy/.env`。网关和编排的设置都写在这里。首次启动前填写宿主机 `data` 的绝对路径、`BOOTSTRAP_ADMIN_ID_NUMBER`、`BOOTSTRAP_ADMIN_PASSWORD` 和受限模型子 Key。默认预设的模型地址在 [preset.yaml](./data/presets/default/preset.yaml) 中配置。`PUBLIC_ORIGIN` 的端口须匹配对外 HTTPS 端口，域名或 IP 须包含在证书 SAN 中。

3. 启动开发栈，浏览器打开 `PUBLIC_ORIGIN`（默认 `https://localhost:8443`）。

   ```bash
   docker compose --env-file deploy/.env -f deploy/docker-compose.dev.yml -f deploy/docker-compose.source.yml up -d
   ```

首次用身份证号和密码登录管理员账号后，可从本机 `deploy/.env` 清掉两个首启值。之后修改 `.env` 时，用上面的命令加 `--force-recreate gateway nginx` 应用新变量。账号数据与密钥文件的关系见[安全边界](./docs/wiki/contracts/安全边界与个人卷红线.md#5-会话安全日志脱敏与审计留存)。

运行离线测试可在根目录用 `uv sync --package openharness-gateway --extra dev` 安装测试依赖，然后在 `gateway/` 下执行 `uv run pytest`，在 `companion/` 下执行 `npm test`。伴侣的配置和打包见[本地伴侣指南](./companion/README.md)。

## 项目文档

从[接力看板](./docs/status.md)查看进度，从[知识库地图](./docs/index.md)按主题查阅。将 `docs/` 作为 Obsidian 仓库打开即可浏览双链。协作和 CLI 操作见 [AGENTS.md](./AGENTS.md) 与[知识库手册](./.agents/skills/openharness-kb/SKILL.md)。
