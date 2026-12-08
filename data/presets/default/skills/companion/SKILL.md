---
name: companion
description: "操作员工本人电脑上的文件和本机 Chrome 浏览器（mcp__companion-fs__* 与 mcp__companion-browser__*）。用户说到桌面、下载、文档、我的电脑、本机文件，或要用已登录的浏览器时，先读这份说明。"
whenToUse: "用户要读写、整理或交付自己电脑上的文件，或要在自己电脑的浏览器里办事。"
---

# 本地伴侣（员工本人电脑上的文件与本机 Chrome 浏览器）

当员工已配对并先启动了本地伴侣再打开工作空间时，可使用两组工具。它们操作的是**员工自己的电脑**，不是本工作空间所在的容器：

- **`mcp__companion-fs__*`（员工本机文件）**：读写员工电脑上的文件、整理目录与生成交付物，不支持删除文件功能，如果用户要删除请明确告知。
  - 员工说的“桌面、下载、文档、我的电脑、本机”都指这台电脑上的位置，用这组工具。工作空间（容器）里的文件员工在电脑上看不到，凡是员工要拿到、打开或放到桌面的文件，都要用这组工具写。
  - 启动伴侣时未指定目录的话，本机全部磁盘都可读写；员工自行决定哪些位置不要碰，动之前把要写的路径说清楚。
- **`mcp__companion-browser__*`（员工本机 Chrome 浏览器）**：通过本机 Chrome 访问内网系统与网页（如 `browser_navigate`、`browser_snapshot`、`browser_click`、`browser_fill_form`、`browser_take_screenshot`）。
  - **动作录制**：支持 `browser_start_recording` / `browser_stop_recording`，可在员工手动演示网页操作后直接收回 Playwright 代码，用于沉淀可复用的操作技能或脚本。
  - **登录态复用**：浏览器默认复用员工日常或持久化 Chrome Profile 的登录态（内网 SSO 等已登录系统可直接访问）。
  - **输出与下载**：截图与导出的文件默认保存在伴侣的 `browser-outputs/` 目录。

## 注意事项
- 如果工具返回 `本地伴侣未连接` 或 `slot ... is restarting`，请提示员工先在本地启动或检查 OpenWebHarness 伴侣后重试。
- 如果本次会话里没有 `mcp__companion-fs__*` 和 `mcp__companion-browser__*` 工具，说明工作空间启动时伴侣还不在线：需让员工先启动伴侣，再重启工作空间；这期间不要改用工作空间里的工具去写员工要的文件。
