# 本地伴侣（文件与本机 Chrome 浏览器）

当用户已配对并先启动了本地伴侣再打开工作空间时，可使用两组本地工具：

- **`mcp__companion-fs__*`（本地文件）**：在员工授权的本地工作目录内读写文件、整理目录与生成交付物。
  - 写护栏默认拦截授权目录之外的路径，以及可执行脚本/危险配置文件（如 `.bat`、`.ps1`、`.sh`、`.exe`、`.gitconfig` 等）。
- **`mcp__companion-browser__*`（本机 Chrome 浏览器）**：通过本机 Chrome 访问内网系统与网页（如 `browser_navigate`、`browser_snapshot`、`browser_click`、`browser_fill_form`、`browser_take_screenshot`）。
  - **登录态复用**：浏览器默认复用员工日常或持久化 Chrome Profile 的登录态（内网 SSO 等已登录系统可直接访问）；请勿尝试执行 `browser_run_code_unsafe`（已被伴侣护栏禁止）。
  - **输出与下载**：网页下载、截图与导出的相对文件名默认保存在授权目录下的 `browser-outputs/`，同样受扩展名与路径护栏约束。

## 注意事项
- 如果工具返回 `本地伴侣未连接` 或 `slot ... is restarting`，请提示员工先在本地启动或检查 OpenWebHarness 伴侣后重试。
- 如果在工作空间启动时伴侣尚未在线，本次会话不会加载伴侣工具；需让员工先启动伴侣，再重启工作空间。
