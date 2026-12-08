# OpenWebHarness 本地伴侣（10a/10b：Windows / Linux）

极薄反向 WSS 转发壳：在员工本机托管官方开源 `@modelcontextprotocol/server-filesystem`（本地文件）与 `@playwright/mcp`（本机 Chrome 浏览器自动化），通过出站 `WSS /api/companion/ws` 与云端网关连接。

> **平台支持范围**：仅支持 **Windows** 与 **Linux**（不支持 macOS）。

## 1. 本地开发 / 试点运行

```bash
cd companion
npm install   # 拉取 @modelcontextprotocol/server-filesystem@2.4.2 与 @playwright/mcp@0.0.86

# 令牌不要写在命令行上：同一台机器上的其他进程看得到命令行。放进配置文件或环境变量。
# companion.config.json
# {"url": "wss://portal.local:8443/api/companion/ws",
#  "token": "owhc_...",
#  "root": "D:/OpenHarnessWorkspace",
#  "browser": "chrome",
#  "caPemPath": "../deploy/nginx/certs/portal.crt"}
node src/cli.mjs --config companion.config.json

# 或者用环境变量：OWH_WS_URL、OWH_PAIRING_TOKEN、OWH_ALLOWED_ROOT

# 装成命令（npm 会做一个指向 src/cli.mjs 的链接；Linux 上是符号链接）
npm install -g .
openharness-companion --config companion.config.json
```

## 2. 本机浏览器与登录态复用（默认 Chrome）

伴侣默认托管 `@playwright/mcp@0.0.86`（`--browser chrome`，不使用 Edge），下载与截图输出目录默认锁定在授权目录下的 `browser-outputs/`。

复用登录态的三种方式：
1. **默认持久化 Profile（开箱即用）**：默认使用 `<root>/.chrome-profile` 拉起 Chrome。员工首次在打开的 Chrome 窗口里登录内网 SSO，后续重启伴侣或新开会话都会自动复用该登录态。
2. **连接已运行的日常 Chrome（CDP）**：若需直接复用正在使用的 Chrome 登录态，请先用 `--remote-debugging-port=9222`（Chrome 136+ 需配合独立 `--user-data-dir`）启动 Chrome，再给伴侣传入 `--cdp-endpoint http://127.0.0.1:9222`（或配置 `cdpEndpoint` / `OWH_CDP_ENDPOINT`）。网页端点击「停止」或伴侣退出时，员工的 Chrome 进程保持运行。
3. **浏览器扩展桥接（`--extension`）**：在日常 Chrome 安装 Playwright MCP Bridge 扩展后，启动伴侣传入 `--extension`，即可直接操作已登录的日常标签页。
4. **仅启文件槽**：传入 `--no-browser` 或 `--slots fs`。这样启动的伴侣里浏览器能力不可用，模型调用时会得到「没有启用这项能力」的提示；之后想启用，要重启伴侣，再重启一次工作空间。

## 3. 安全护栏与停止

- 令牌通过 `Authorization: Bearer <token>` 请求头发送，不写入 URL 查询参数。`--url` / `--token` / `--root` 这三个命令行参数仍然可用，但会留在进程列表里，只适合本机调试。
- **授权目录（`root` / `--root`）必须是一个专门的目录**，比如新建的 `D:\OpenHarnessWorkspace`；不要指向用户主目录、桌面、盘符根目录或系统目录。护栏按扩展名和文件名拦截，而主目录下有大量没有扩展名却会被自动执行的配置文件，授权目录给得越大，漏网的面越大。
- **复用登录态权限边界**：云端智能体通过浏览器槽位操作网页时以员工本人的浏览器登录态执行；护栏管不到网页里的点击和提交，请先确保仅对受信员工开放（向非受信用户开放前须先完成三期模块 B）。
- **读也受限（浏览器槽位）**：文件槽位由官方 filesystem 服务自己限定在授权目录内；浏览器槽位没有这层保护，所以护栏补上了读的一侧——`browser_file_upload`、`browser_drop` 这类工具里任何指向本地文件的参数，不管叫什么名字，都必须在授权目录之内，否则直接拒绝，`--guard-mode confirm` 也不能放行。要上传的文件请先放进授权目录。读写 Cookie 与登录状态的工具（`browser_storage_state` 等）一律禁用。
- 本地写护栏默认拦截（`--guard-mode block`）：
  1. 严格限制在授权目录内（含符号链接真实路径校验）；`~` 按官方 filesystem 服务的规则先展开到主目录再判断；浏览器带 `filename` 参数的导出与截图也受授权目录与扩展名约束，`browser_run_code_unsafe` 一律拦截。
  2. 对 `.bat` / `.cmd` / `.exe` / `.ps1` / `.sh` 等可执行/脚本扩展名，以及 `.url` / `.lnk` / `.desktop` 等快捷方式，默认拒绝。覆盖 `write_file`、`move_file`、`edit_file`、`filename` 与其他工具里名字像路径的参数，并处理 Windows 尾随点号与 NTFS 备用数据流。
  3. 对没有扩展名却会被自动执行的配置文件默认拒绝：`.bashrc`、`.profile`、`.zshrc` 等 shell 启动文件，`.gitconfig`、`.npmrc`、`.yarnrc`，`authorized_keys`，以及 `.git/hooks/*`、`.git/config`、`.ssh/config`。
  4. 确实需要写这类文件时用 `--guard-mode confirm`：每次在控制台弹确认，输入 `yes` 才放行。它需要一个真实的终端；没有终端时一律按拦截处理。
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
