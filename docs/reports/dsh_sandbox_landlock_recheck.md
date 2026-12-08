---
type: report
updated: 2026-12-08
---

# DSH 内置沙箱复核：加固容器里 Landlock 可用（`capacity_and_security` 第 4 项的更正）

- **实测日期**：2026-12-08
- **实测环境 A（本机）**：Docker Engine `29.8.2`（Docker Desktop，WSL2 内核 `6.18.58.1-microsoft-standard-WSL2`）
- **实测环境 B（服务器）**：Ubuntu `24.04.3` LTS，内核 `6.8.0-149-generic`，Docker `29.9.3`，AppArmor `docker-default`
- **被测制品**：`openharness-dsh:dsh-v0.2.2-rc.5` 的同一镜像 `aa8e38779685`（两台机器镜像 ID 相同）；容器参数与 `DockerBackend` 一致：`--user node --cap-drop=ALL --security-opt=no-new-privileges:true`，Docker 默认 seccomp
- **复验入口**：`gateway/tests/test_layer10_live.py::test_the_shipped_default_preset_confines_the_agents_commands`（真实链路）；沙箱本身见第六节

## 一、结论

| 项 | 本机 | 服务器 |
| :--- | :--- | :--- |
| `bwrap --ro-bind / / true` | 失败（无法创建 namespace） | 失败（同左） |
| `landlock-run --probe` | `landlock: fully enforced` | `landlock: partially enforced (older ABI)` |
| `read-only` / `workspace-write` 是否可用 | 可用 | 可用 |
| 24 项行为测试（第二节） | — | 与本机逐项一致 |

`[实测值]`。2026-12-04 记在第 4 项里的两个观测（`LSM=NONE`、`bwrap` 失败）本身没错，错在由它们得出「DSH 内置沙箱在加固容器里不可用」：

- `scripts/verify_dsh_contract.py` 第 4 项只读了 `/sys/kernel/security/lsm`——容器里没有挂载 securityfs，`cat` 失败，脚本按 `|| echo NONE` 打印了 `NONE`，这只说明读不到文件；然后只测了 `bwrap`，没有调用 DSH 自己的沙箱。
- `@deepseek-ai/dsh-sandbox-local` 在 Linux 上按 `["bwrap", "landlock"]` 的顺序逐个做功能探测，取第一个可用的，都不可用才抛 `SANDBOX_UNAVAILABLE`（拒绝执行，不会不设沙箱直接跑）。见镜像内 `dsh-sandbox-local/lib/index.js` 的 `PLATFORM_CHAINS` 与 `chainVerdict` `[上游锁定值]`。

## 二、权限矩阵（两台机器逐项一致 `[实测值]`）

列标题「不挂沙箱」是 `danger-full-access` 的表现，也是改动前出厂默认 `container-guarded` 的表现（它的沙箱设置同为 `danger-full-access`）。

| 动作 | 不挂沙箱 | read-only | workspace-write |
| :--- | :--- | :--- | :--- |
| 往本次会话的工作文件夹写文件 | 可以 | 拦 | 可以 |
| 往 `/tmp` 写 | 可以 | 拦 | 可以 |
| 写 `/dev/null` | 可以 | 可以 | 可以 |
| 写家目录下的点文件（如 `~/.bashrc`） | 可以 | 拦 | 拦 |
| 写另一个会话的文件夹 | 可以 | 拦 | 拦 |
| 覆盖个人卷里的 `.credentials.yaml` | 可以 | 拦 | 拦 |
| 在个人卷根目录建文件 | 可以 | 拦 | 拦 |
| 写 `profiles/`（插件） | 可以 | 拦 | 拦 |
| 写 `storages/`（设置） | 可以 | 拦 | 拦 |
| 写 DSH 程序目录 `/app` | 可以 | 拦 | 拦 |
| 读 `.credentials.yaml` | 可以 | 可以 | 可以 |
| 读另一个进程的环境变量（含模型 Key 的变量名） | 可以 | 拦 | 拦 |
| 删除工作区文件 | 可以 | 文件仍在 | 已删除 |
| 把已有文件截断为空 | 可以 | 拦 | 可以（限工作区内） |
| 改名、移动目录、建硬链接、建目录、建管道 | 可以 | 拦 | 可以（限工作区内） |
| 改文件权限（`chmod`） | 可以 | **可以** | **可以** |
| 对设备文件做 ioctl 查询 | 可以 | 拦 | 拦 |

两处要注意：`chmod` 在任何模式下都不被拦；读取在任何沙箱模式下都不受限。会话工作文件夹是 `/home/node/.dsh/workspace/<会话目录>`，家目录是它的上一级，所以 `workspace-write` 下往家目录写点文件（依赖缓存、全局 git 配置）会被拦。

## 三、`container-guarded` 从不请求审批 `[实测值]` + `[上游锁定值]`

- **源码**：审批只在两处被请求——沙箱拒绝后的越权重试（`approveEscalation`）和 `tools/pre-execute` 的 ask 闸（只有实验性的 Auto 审查会给出，默认关闭）。沙箱设置是 `danger-full-access` 时命令不经沙箱执行，没有拒绝也就没有越权重试。
- **实测**：本机 `dsh-user-admin` 的两个会话里，`container-guarded` 生效期间共 `14` 次 bash 调用，`approval/asked` 事件 `0` 条（只统计了事件类型与预设切换记录，没有读取对话内容）。
- 所以 `container-guarded` 在命令执行上等同于 `danger-full-access`，而且因为名字不同，切换到它时也不触发 DSH 界面对 `danger-full-access` 的风险确认框。

## 四、真实链路 `[实测值]`

- **本机（生产拓扑，`test_layer10_live.py`）**：出厂默认改为 `workspace-write` 后 DSH 正常启动；AI 的命令在会话文件夹与 `/tmp` 写入成功，写个人卷其他位置得到 `Permission denied`、文件没有落地。
- **服务器**：用只含三段权限配置的最小补丁启动 DSH，`4.3` 秒就绪，`/favicon.svg` 返 `200`、未认证 `GET /` 返 `401`，空闲内存约 `360 MiB`，预设表为 `read-only` / `workspace-write` / `danger-full-access`、无 `container-guarded`。**用网关实际渲染的完整补丁在服务器上启动**尚未完成（SSH 中断），仍 `[待实测]`。

## 五、已知缺口

- 服务器是 `partially enforced (older ABI)`：内核 6.8 缺 Landlock 较新的能力，缺的具体是哪几项没有查明；第二节的测试项未受影响。
- `chmod` 与读取不受沙箱限制（见第二节）。
- 员工可以在 DSH 设置里把自己的默认预设改成任何一个（包括 `danger-full-access`），存在个人卷里；出厂默认只对新员工生效。
- 个人卷里已经存了 `defaultPreset: container-guarded` 的员工，在预设表去掉它之后，按源码会在新建会话时报 `unknown default preset`（`defaultSettings()`）；未实测，当前只有 `admin` 一个测试账号。
- 子任务的审批策略固定为 `never`：子任务里遇到沙箱拒绝不能申请越权 `[上游锁定值]`，未实测。

## 六、复验方法

```bash
# 一次性加固容器里的沙箱探测（--workdir 不能省，否则工作目录属主是 root，对照组写不进去）
docker run --rm -i --network none --user node --workdir /home/node/.dsh \
  --cap-drop=ALL --security-opt=no-new-privileges:true \
  --tmpfs /home/node/.dsh:uid=1000,gid=1000,mode=0700 \
  --entrypoint sh openharness-dsh:dsh-v0.2.2-rc.5 -s < probe.sh
# probe.sh 里：L=/app/node_modules/@deepseek-ai/node-addon-system-linux-x64/bin/landlock-run
#   $L --probe
#   只读：$L --ro / --rw /dev/null -- sh -c '<命令>'
#   工作区可写：$L --ro / --rw /dev/null --rw /tmp --rw <会话目录> -- sh -c '<命令>'
# 服务器内核能否升级：apt-cache policy linux-generic-hwe-24.04（2026-12-08 候选为 7.0.0）
```

## 关联笔记
- [[capacity_and_security]]
- [[ADR-003-容器即边界与零改源码审批]]
- [[PIT-009-沙箱审批预设不匹配启动崩溃]]
- [[01-03-底座认证与预设注入层]]
