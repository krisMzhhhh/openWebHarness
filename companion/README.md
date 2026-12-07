# OpenWebHarness 本地伴侣（10a：Windows / Linux）

极薄反向 WSS 转发壳：在员工本机托管官方开源 `@modelcontextprotocol/server-filesystem`，通过出站 `WSS /api/companion/ws` 与云端网关连接。

> **平台支持范围**：仅支持 **Windows** 与 **Linux**（不支持 macOS）。

## 1. 本地开发 / 试点运行

```bash
cd companion
npm install   # 拉取 @modelcontextprotocol/server-filesystem@2.4.2

# 令牌不要写在命令行上：同一台机器上的其他进程看得到命令行。放进配置文件或环境变量。
# companion.config.json
# {"url": "wss://portal.local:8443/api/companion/ws",
#  "token": "owhc_...",
#  "root": "D:/OpenHarnessWorkspace",
#  "caPemPath": "../deploy/nginx/certs/portal.crt"}
node src/cli.mjs --config companion.config.json

# 或者用环境变量：OWH_WS_URL、OWH_PAIRING_TOKEN、OWH_ALLOWED_ROOT
```

- 令牌通过 `Authorization: Bearer <token>` 请求头发送，不写入 URL 查询参数。`--url` / `--token` / `--root` 这三个命令行参数仍然可用，但会留在进程列表里，只适合本机调试。
- **授权目录（`root` / `--root`）必须是一个专门的目录**，比如新建的 `D:\OpenHarnessWorkspace`；不要指向用户主目录、桌面、盘符根目录或系统目录。护栏按扩展名和文件名拦截，而主目录下有大量没有扩展名却会被自动执行的配置文件，授权目录给得越大，漏网的面越大。
- 本地写护栏默认拦截（`--guard-mode block`）：
  1. 严格限制在授权目录内（含符号链接真实路径校验）；`~` 按官方 filesystem 服务的规则先展开到主目录再判断。
  2. 对 `.bat` / `.cmd` / `.exe` / `.ps1` / `.sh` 等可执行/脚本扩展名，以及 `.url` / `.lnk` / `.desktop` 等快捷方式，默认拒绝。覆盖 `write_file`、`move_file`、`edit_file` 与其他工具里名字像路径的参数，并处理 Windows 尾随点号与 NTFS 备用数据流。
  3. 对没有扩展名却会被自动执行的配置文件默认拒绝：`.bashrc`、`.profile`、`.zshrc` 等 shell 启动文件，`.gitconfig`、`.npmrc`、`.yarnrc`，`authorized_keys`，以及 `.git/hooks/*`、`.git/config`、`.ssh/config`。
  4. 确实需要写这类文件时用 `--guard-mode confirm`：每次在控制台弹确认，输入 `yes` 才放行。它需要一个真实的终端；没有终端时一律按拦截处理。
- **本地 MCP 服务崩溃**：子进程意外退出时伴侣不会跟着退出，会按 `0.5` 秒起步、上限 `15` 秒的退避自动把它拉起来；重启期间对该工具的调用立刻返回错误（`slot fs is restarting`），不会挂起。
- **一键急停（Panic Stop）**：运行中按下 `Ctrl+P`（或在 Linux 下向进程发送 `SIGUSR1`），立即强制终止本地 MCP 子进程并向网关发送 `panic` 信号。

## 2. 离线单元测试

```bash
node --test companion/tests/companion.test.mjs
```
