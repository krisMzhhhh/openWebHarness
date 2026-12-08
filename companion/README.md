# OpenWebHarness 本地伴侣（10a/10b：Windows / Linux）

极薄反向 WSS 转发壳：在员工本机托管官方开源 `@modelcontextprotocol/server-filesystem`（本地文件）与 `@playwright/mcp`（本机 Chrome 浏览器自动化），通过出站 `WSS /api/companion/ws` 与云端网关连接。

> **平台支持范围**：仅支持 **Windows** 与 **Linux**（不支持 macOS）。

## 1. 本地开发 / 试点运行

```bash
cd companion
npm install   # 拉取 @modelcontextprotocol/server-filesystem@2.4.2 与 @playwright/mcp@0.0.86

# 令牌不要写在命令行上：同一台机器上的其他进程看得到命令行。放进配置文件或环境变量。
# companion.config.json（推荐显式列出 mcpServers；不写 mcpServers 时按默认 fs+browser 兼容老配置）
# {
#   "url": "wss://portal.local:8443/api/companion/ws",
#   "token": "owhc_...",
#   "caPemPath": "../deploy/nginx/certs/portal.crt",
#   "mcpServers": {
#     "fs": { "builtin": "filesystem" },
#     "browser": { "builtin": "playwright", "browser": "chrome", "caps": "devtools" }
#   }
# }
# - 缩窄文件范围：在 "fs" 里加 "root": "D:/OpenHarnessWorkspace"（或顶层 "root" / --root）；不写就是全部磁盘。
# - 关闭某个内置槽：直接从 mcpServers 删掉，或加 "disabled": true。
# - 挂载自定义本机 stdio MCP：在 mcpServers 里新增条目（槽位名限小写字母/数字/连字符，最多 16 个）：
#   "my-db": { "command": "node", "args": ["C:/tools/db-mcp/index.js"], "cwd": "C:/tools/db-mcp", "env": { "DB_DSN": "..." } }
#   增删自定义槽位后重启伴侣，再重启一次工作空间即可生效（工具前缀为 mcp__companion-<槽位名>__*）。
node src/cli.mjs --config companion.config.json

# 或者用环境变量：OWH_WS_URL、OWH_PAIRING_TOKEN、OWH_ALLOWED_ROOT（可选，同 root）

# 装成命令（npm 会做一个指向 src/cli.mjs 的链接；Linux 上是符号链接）
npm install -g .
openharness-companion --config companion.config.json
```

## 2. 本机浏览器与登录态复用（默认 Chrome）

伴侣默认托管 `@playwright/mcp@0.0.86`（`--browser chrome --caps devtools`，不使用 Edge），下载与截图输出目录默认放在伴侣目录下的 `browser-outputs/`（伴侣目录见第 3 节）。默认启用 `devtools` 能力以支持 `browser_start_recording` / `browser_stop_recording` 人工操作录制；如需关闭或调整，可传 `--caps none`（或配置 `browserCaps` / `OWH_BROWSER_CAPS`）。

复用登录态的三种方式：
1. **默认持久化 Profile（开箱即用）**：默认使用伴侣目录下的 `.chrome-profile` 拉起 Chrome。员工首次在打开的 Chrome 窗口里登录内网 SSO，后续重启伴侣或新开会话都会自动复用该登录态。
2. **连接已运行的日常 Chrome（CDP）**：若需直接复用正在使用的 Chrome 登录态，请先用 `--remote-debugging-port=9222`（Chrome 136+ 需配合独立 `--user-data-dir`）启动 Chrome，再给伴侣传入 `--cdp-endpoint http://127.0.0.1:9222`（或配置 `cdpEndpoint` / `OWH_CDP_ENDPOINT`）。网页端点击「停止」或伴侣退出时，员工的 Chrome 进程保持运行。
3. **浏览器扩展桥接（`--extension`）**：在日常 Chrome 安装 Playwright MCP Bridge 扩展后，启动伴侣传入 `--extension`，即可直接操作已登录的日常标签页。
4. **仅启文件槽**：传入 `--no-browser` 或 `--slots fs`。这样启动的伴侣里浏览器能力不可用，模型调用时会得到「没有启用这项能力」的提示；之后想启用，要重启伴侣，再重启一次工作空间。

## 3. 文件范围、权限边界与停止

- 令牌通过 `Authorization: Bearer <token>` 请求头发送，不写入 URL 查询参数。`--url` / `--token` / `--root` 这三个命令行参数仍然可用，但会留在进程列表里，只适合本机调试。
- **文件范围（`root` / `--root`，可选）**：不传时文件槽位覆盖本机全部磁盘（Windows 自动探测所有可用盘符，Linux 为 `/`）；传了则只限这一个目录，官方 filesystem 服务自己守住这条边界。
- **伴侣目录**：伴侣自己的文件和子进程工作目录。传了 `--root` 时就是它；不传时是用户主目录下的 `.openharness-companion/`。
- **权限边界由员工自行负责**：伴侣不做任何拦截，也不弹确认。云端智能体能读写范围内的任何文件（含脚本与可执行文件），以员工本人的浏览器登录态操作网页，全部浏览器工具可用；`browser_file_upload` 能上传本机任意可读文件——官方 `@playwright/mcp` 不限制读路径，传了 `--root` 也不受约束。请先确保仅对受信员工开放（向非受信用户开放前须先完成三期模块 B）。
- **本地 MCP 服务崩溃**：子进程意外退出时伴侣不会跟着退出，会按 `0.5` 秒起步、上限 `15` 秒的退避自动把它拉起来；重启期间对该工具的调用立刻返回错误（`slot <name> is restarting`），不会挂起。
- **网页端「停止」与急停（Panic Stop）**：
  - 在网页端点击「停止」时，网关会经反向 WSS 向伴侣发送 `stop` 指令，伴侣立即终止本地正在运行的 MCP 子进程任务并自动恢复待命。
  - **别在伴侣拉起的那个 Chrome 窗口里干自己的活**：默认模式下这个窗口归伴侣管，点「停止」会把它连同里面没保存的内容一起关掉，随后伴侣会把浏览器服务重新拉起，可能又弹出一个新窗口。平时自己开的 Chrome 用的是另一个用户目录，不受影响；CDP 与扩展两种接法下浏览器也不归伴侣管。
  - 运行中在伴侣控制台按下 `Ctrl+P`（或在 Linux 下向进程发送 `SIGUSR1`），触发全局急停：立即强制终止所有本地 MCP 子进程、向网关发送 `panic` 信号并退出。

## 4. 离线便携打包与单元测试

```bash
# 生成含便携 Node 运行时与离线 node_modules 的分发包（仅 windows / linux）
npm run package -- --platform windows --out-dir dist

# 只能给本机平台自带 Node。要在 Linux 上打 Windows 包（或反过来），必须二选一：
#   --node-bin <为目标平台下载的 node 可执行文件>   仍然离线开箱即用
#   --skip-node                                     不带运行时，目标机器需要自己装有 Node 22+
# 不写的话打包会直接报错停下，不会悄悄产出一个缺运行时的包。

# 离线单元测试
node --test companion/tests/companion.test.mjs
```
