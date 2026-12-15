# OpenWebHarness 本地伴侣（Windows / Linux）

极薄反向 WSS 转发壳：在员工本机托管官方开源 `@modelcontextprotocol/server-filesystem`（本地文件）与 `@playwright/mcp`（本机 Chrome 浏览器自动化），通过出站 `WSS /api/companion/ws` 与云端网关连接。

> **平台支持范围**：仅支持 **Windows** 与 **Linux**（不支持 macOS）。

## 网页启动

默认离线包包含专用 Node 和依赖，不用在系统里另装 Node。只有管理员使用 `--skip-node` 打包时才需要本机已有 Node 22+。安装程序将文件复制到当前用户的应用目录并注册 `openharness://`，不会修改系统 PATH 或设置开机自启。

1. 解压管理员提供的专用包。Windows 双击 `install.cmd`，Linux 桌面运行 `sh install.sh`（需 `xdg-mime`）。按当前用户安装，保留解压包用于卸载。
2. 登录门户的 `/companion`，点击「配对并启动」或「重新配对」，允许浏览器打开伴侣。核对门户和账号，在 Windows 新弹出的「本地伴侣配对」窗口或 Linux 新终端输入自己刚申请的六位码。若未弹窗，请点击验证码下方的「点此打开配对窗口」。不要使用别人提供的码。成功后旧设备及旧配置失效。
3. 等页面显示「在线」再进入工作空间。以后点击「启动本地伴侣」即可。浏览器可能再次询问。若未弹窗可点「再次打开伴侣」。旧版手动配对用户首次使用网页启动需重新配对。
4. 关闭伴侣窗口可断开连接。要卸载，先在门户解除配对，关闭伴侣，再从原解压包运行 `uninstall.cmd` 或 `sh uninstall.sh`。卸载保留本地设置与凭据，解除配对后旧凭据无效。

默认文件范围见第 3 节。如需限制，请在配对前在以下目录放置 `config.json`，例如 `{"root":"C:/Work"}`。自定义槽位也在这里配置 `mcpServers`。网页启动固定使用安装包的 HTTPS 地址和证书校验，不从链接读取配置。

- Windows 使用 `%LOCALAPPDATA%\OpenWebHarness\Companion`，凭据由当前用户的 DPAPI 保护。
- Linux 使用 `$XDG_CONFIG_HOME/openharness-companion`（默认 `~/.config/openharness-companion`），凭据文件权限为 `0600`。

管理员在对应平台安装依赖后，从 `companion/` 运行以下命令。将示例地址换为员工从本机访问的 `PUBLIC_ORIGIN`。受信任的公网证书可省略 `--ca`，内网只分发公有证书，切勿打包私钥。

```bash
npm run package -- --origin https://portal.example.org --ca /path/to/portal.pem
```

将生成的整个目录压缩为 ZIP，确认只包含分发文件。未传 `--origin` 时只能生成手动便携包。同一系统用户一次注册一个门户，切换前先卸载。

**发布到门户**。把对应平台的成品放到网关数据目录的 `downloads/companion-windows.zip` 或 `downloads/companion-linux.zip`。本仓库 Compose 使用 `data/downloads/`。先在其他文件名下完成复制，再改为正式文件名，刷新门户即可生效。该目录不随 Git 分发。

登录后门户按平台显示下载按钮。若已设置 `COMPANION_DOWNLOAD_URL`，则优先使用该外部下载页并关闭本地下载。未发布对应平台的包时，页面提示联系管理员。`https://localhost:8443` 专用包只适用于在网关本机使用，分发到其他电脑前请按它们能访问的地址重新打包。

## 1. 本地开发 / 手动运行

```bash
cd companion
npm ci   # 首次联网安装锁文件中的依赖（Node 22+）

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

使用内网自签证书时，把管理员提供的 PEM 证书路径填入 `caPemPath`，也可通过 `--ca` 或 `OWH_CA_CERT` 设置。门户下载的配对配置需要自行补上该路径，除非 Node 已信任该证书。

## 2. 本机浏览器与登录态复用（默认 Chrome）

伴侣默认托管 `@playwright/mcp@0.0.86`（`--browser chrome --caps devtools`，不使用 Edge），下载与截图输出目录默认放在伴侣目录下的 `browser-outputs/`（伴侣目录见第 3 节）。启用 `devtools` 是为了 `browser_start_recording` / `browser_stop_recording` 人工操作录制；随录制一起带来的录屏、追踪、高亮等调试工具，以及在本机运行代码的 `browser_run_code_unsafe`，都不提供给模型。连录制也不要时可传 `--caps none`（或配置 `browserCaps` / `OWH_BROWSER_CAPS`）。

### 登录态复用
1. **默认持久化 Profile（开箱即用）**：默认使用伴侣目录下的 `.chrome-profile` 拉起 Chrome。员工首次在打开的 Chrome 窗口里登录内网 SSO，后续重启伴侣或新开会话都会自动复用该登录态。
2. **连接已运行的日常 Chrome（CDP）**：若需直接复用正在使用的 Chrome 登录态，请先用 `--remote-debugging-port=9222`（Chrome 136+ 需配合独立 `--user-data-dir`）启动 Chrome，再给伴侣传入 `--cdp-endpoint http://127.0.0.1:9222`（或配置 `cdpEndpoint` / `OWH_CDP_ENDPOINT`）。网页端点击「停止」或伴侣退出时，员工的 Chrome 进程保持运行。
3. **浏览器扩展桥接（`--extension`）**：在日常 Chrome 安装 Playwright MCP Bridge 扩展后，启动伴侣传入 `--extension`，即可直接操作已登录的日常标签页。

只使用文件槽时可传入 `--no-browser` 或 `--slots fs`。以后启用浏览器槽需要依次重启伴侣、工作空间。

### 从文件槽打开本机文档与删除文件

内置 `fs` 在原有 filesystem 工具上增加四项能力，并去掉已弃用的重复工具 `read_file`（改用 `read_text_file`）。升级后重启伴侣，让工作空间重新加载工具列表。无需注册新槽位或启动浏览器。

- `get_special_folders` 只返回授权范围内实际存在的桌面、文档和下载目录。
- `open_file` 用系统默认程序打开常见文档或媒体，不接受程序、脚本、快捷方式和命令行参数。`open_folder` 打开目录；给出文件路径时，在文件管理器中定位并选中它。
- `delete_path` 每次仅回收一个明确指定的文件或目录。不能删除盘根、授权根、用户主目录、桌面、文档或下载目录本身及其上级目录。系统和伴侣目录树也受保护。Windows 通过 Shell 申请回收并在执行前否决普通删除，Linux 用 `gio trash`。不提供永久删除。
- 打开、定位、回收前均显示完整路径，30 秒未确认就放弃。本机总预算 50 秒，其中回收最多 15 秒。断开连接时取消待确认的请求。若执行中超时或断开，先核对原路径和回收站，避免重复操作。打开请求成功只表示已交给系统。
- Linux 桌面需提供 zenity、xdg-user-dir、xdg-open 和 gio。定位文件还需 gdbus 和支持 FileManager1 的文件管理器。

## 3. 文件范围、权限边界与停止

- 令牌通过 `Authorization: Bearer <token>` 请求头发送，不写入 URL 查询参数。`--url` / `--token` / `--root` 这三个命令行参数仍然可用，但会留在进程列表里，只适合本机调试。
- **文件范围（`root` / `--root`，可选）**：不传时文件槽位覆盖本机全部磁盘（Windows 自动探测所有可用盘符，Linux 为 `/`）；传了则只限这一个目录，官方 filesystem 服务自己守住这条边界。
- **伴侣目录**：伴侣自己的文件和子进程工作目录。传了 `--root` 时就是它；不传时是用户主目录下的 `.openharness-companion/`。
- **权限边界由员工自行负责**：上述本机确认仅适用于打开和删除。原有文件读写、移动、复制和浏览器工具没有确认。云端智能体能读写范围内的任何文件（含脚本与可执行文件），以员工本人的浏览器登录态操作网页；`browser_file_upload` 和 `browser_drop` 能把本机任意可读文件交给智能体正在操作的网页——官方 `@playwright/mcp` 不限制读路径，传了 `--root` 也不受约束。请先确保仅对受信员工开放（向非受信用户开放前须先完成三期模块 B）。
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
npm test
```
