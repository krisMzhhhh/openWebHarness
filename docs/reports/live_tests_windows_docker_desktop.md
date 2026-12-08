---
type: report
updated: 2026-12-07
---

# 一期与二期第 9、10 层真机 Docker 用例实测报告（`docs/reports/live_tests_windows_docker_desktop.md`）

- **实测日期**：2026-12-07
- **实测环境**：Windows 宿主机上的 Docker Engine `29.8.2`（Docker Desktop，API `1.56`，WSL2 内核 `6.18.58.1-microsoft-standard-WSL2`，`16` 逻辑核，`15.6 GiB` 内存）；宿主机 Node `v24.21.0` `[实测值]`
- **被测制品**：`openharness-dsh:dsh-v0.2.2-rc.5`（`aa8e38779685`，`2.16 GB`）；`openharness-gateway:dev`（`bca32529e4a5`，`291 MB`）；`tecnativa/docker-socket-proxy:lts@sha256:2f1c79c1…`（`2f1c79c16e1f`）；`nginx:1.27-alpine`（`65645c7bb6a0`）；原装 `@modelcontextprotocol/server-filesystem@2.4.2`
- **代码位置**：分支 `gb/06` 的工作树（第 10a 层编码加本次修复，未提交）。第 10 层的网关容器以只读方式挂载工作树运行，测的是工作树里的代码，不是镜像构建时的代码。
- **怎么跑**：在 `gateway/` 下执行，需要 `OPENHARNESS_LIVE_DOCKER=1`；缺引擎、镜像或 Node 时用例自己跳过。单遍约 `4` 分钟 `[实测值]`：

  ```bash
  OPENHARNESS_LIVE_DOCKER=1 uv run pytest tests/test_docker_backend_live.py tests/test_proxy_live.py \
      tests/test_layer6_nginx_live.py tests/test_reaper_live.py tests/test_layer9_live.py \
      tests/test_layer10_live.py -v -s -p no:cacheprovider
  ```

  前提是四个镜像已在本机。仓库里没有构建脚本，构建命令是从两个 `Dockerfile` 的 `COPY` 路径推出来的、本次实际使用的写法：都要在仓库根目录执行——`docker build -f docker/dsh/Dockerfile -t openharness-dsh:dsh-v0.2.2-rc.5 .` 与 `docker build -f docker/gateway/Dockerfile -t openharness-gateway:dev .`（DSH 镜像要联网）；另两个按 `docker/dsh/versions.env` 的固定地址拉取。
- **与生产的差别**：模型是本地的 OpenAI 兼容测试桩，不是真实模型；除第 10 层外都是 `host_port` 模式、网关在宿主机进程里跑；宿主机是 Docker Desktop 的 Linux 虚拟机，不是真实 Linux 宿主机。第 10 层按 `deploy/docker-compose.dev.yml` 的生产拓扑搭（socket-proxy、容器化网关、`docker_network`），只是网关用工作树代替镜像、测试桩代替模型。

---

## 一、逐层结果（最终一遍连跑，`18` 通过、`1` 预期失败，`246.72` 秒 `[实测值]`）

| 层 | 用例 | 结果 | 关键数据 |
| :--- | :--- | :--- | :--- |
| 第 4 层 运行时调度 | `gateway/tests/test_docker_backend_live.py` 4 例 | 全过 | 冷启动 `7.09` / `5.06` 秒；启动令牌握手、`docker_network` 按容器名拨号、停止与删除后个人卷保留 |
| 第 5 层 前缀代理 | `gateway/tests/test_proxy_live.py` 1 例 | 全过 | 网关代理对接真实 DSH 的端到端 |
| 第 6 层 Nginx | `gateway/tests/test_layer6_nginx_live.py` 1 例 | 全过 | HTTPS 下经 Nginx 全链路：大文件上传、高频 SSE、限流 |
| 第 7 层 回收治理 | `gateway/tests/test_reaper_live.py` 5 例 | 全过 | 空闲休眠后唤醒 `4.84` 秒、数据在；删除后重建 `4.94` 秒；`docker_network` 冷启动 `7.39` / `5.45` 秒，网内探测一次 `0.05` 秒；网关重启后接管 `1` 个在跑的容器、一个窗口后退役 |
| 第 9 层 数据弹性底座（本次新增） | `gateway/tests/test_layer9_live.py` 4 例 | 全过，合计约 `104` 秒 | 见下表 |
| 第 10 层 本地伴侣（本次新增） | `gateway/tests/test_layer10_live.py` 3 例，另 1 例预期失败 | 3 过、1 预期失败 | 见下表 |

### 第 9 层（`host_port` 模式，模型用本地桩）`[实测值]`

| 用例 | 耗时 | 实测到的 |
| :--- | :---: | :--- |
| 台账按引擎自己的启停时间开合 | `13.85 s` | 第一个壳按引擎记录活了 `8.1` 秒；重启后的对齐保留了 `2` 段区间、其中 `1` 段未闭合 |
| 满载时休眠最久空闲的容器，全员忙时拒绝 | `21.04 s` | 上限设为 `2`：最久空闲的容器被休眠给新人腾位（一次 `5.5` 秒），个人卷完好；候选都在途时诚实拒绝，谁也不动 |
| 对话进行中的容器绝不被休眠 | `57.88 s` | 桩模型让一轮对话持续流式输出 `20` / `25` 秒，期间 `session/list` 对两个容器都如实返回 `running: true`；全员忙时拒绝新人、空闲回收器也跳过两者；一忙一闲时只休眠了闲的那个，忙的那轮对话跑到结束且没有被切断 |
| 预设变更后换壳，个人文件保留 | `10.95 s` | 正在跑的壳沿用旧补丁；停掉后再启动得到新壳、新哈希；员工自建的个人 Skill 与个人 MCP 条目都在；补丁里有 `mcp-platform-corp-kb`、`startupTimeoutMs: 4000`，没有 `mcp-manager` 独占 |

### 第 10 层（生产拓扑，真实 `server-filesystem`）`[实测值]`

| 用例                         |    耗时     | 实测到的                                                                                                                                                |
| :------------------------- | :-------: | :-------------------------------------------------------------------------------------------------------------------------------------------------- |
| 内部端点只认自己的容器                | `11.84 s` | 伴侣离线时自己的容器 `312 ms` 得到应答；五种伪造（另一容器带真令牌、带伪造的 `X-Forwarded-For`、带伪造令牌，自己的容器问别人的伴侣，容器外带真令牌）全部 `403`；没人配对的用户，补丁里没有伴侣行也没有令牌                              |
| 云端智能体经伴侣在员工机写文件            | `17.16 s` | 壳 `5.1` 秒起来；伴侣在壳启动之后才上线，`3.3` 秒后 DSH 就提供了伴侣工具，壳没有重启；云端写文件一轮 `0.7` 秒，文件落在员工授权目录；写 `.bat` 与写越界路径都被护栏拦下、磁盘无落盘；网关重启后同一个壳、同一个令牌照常调通并再次写出文件；伴侣退出后调用得到可读引导 |
| Nginx 封内部端点、承载伴侣长连接        | `1.75 s`  | 外部访问 `/internal/` 得 `403`；伴侣经 `wss://` 连上（`slots ['fs']`）                                                                                           |
| 伴侣离线时启动，仍应得到可读引导（**预期失败**） | `7.34 s`  | 设计承诺未成立，见 PIT-031                                                                                                                                   |

---

## 二、这次测出来的问题

- **PIT-030（已修）**：网关跑在容器里时，渲染出的补丁是 `0600`，DSH 一启动就 `EACCES`。一期到第 9 层的联调都是 `host_port` 模式，所以一直没露头。修复在 `gateway/app/presets/injector.py`，回归用例在 `gateway/tests/test_presets.py`。见 [[PIT-030-容器化网关的补丁0600致DSH启动EACCES]]。
- **PIT-031（未修，待定补法）**：工作空间启动时伴侣不在线，DSH 一个伴侣工具都不登记，模型拿到 `unknown tool`；启动约 `152` 秒后 DSH 放弃重连，伴侣再上线也接不上，要重启工作空间。实测：伴侣在启动后 `240` 秒才首次上线，之后 `90` 秒内开了 `60` 轮新对话，工具始终没有出现。见 [[PIT-031-工作空间启动时伴侣不在线DSH不登记伴侣工具]]。
- **PIT-032（测试脚手架层面）**：Docker Desktop 上发布的端口比容器里的进程先就绪；`internal` 网络上的容器发布不了端口。见 [[PIT-032-DockerDesktop上容器端口比进程先就绪]]。

## 三、仍然 `[待实测]` 的

- **真实 Linux 宿主机**：这份报告的全部数据都出自 Docker Desktop 的 Linux 虚拟机。网关在容器里以 root 写绑定挂载、模式位是真的这一类行为，在真实宿主机上要再联调一次。
- **真实模型的长任务**：第 9 层「忙容器绝不被休眠」只用本地桩验证过 DSH 的上报。
- **Panic Stop**：需要员工机上的真实终端，只有离线用例。
- **第 10b 层**：本机浏览器、便携打包、签名分发；网页端「停止」转发到伴侣。
- **共享网桥下「A 容器经 `dsh-user-bob:3080` 间接驱动 B 伴侣」**：见 [[ADR-005-本地伴侣反向WSS与标准MCP桥接]] §3，与三期模块 B 一起验。

## 关联笔记
- [[09-二期前置实测与数据弹性底座层]]
- [[10-本地伴侣反向WSS与标准MCP层]]
- [[ADR-005-本地伴侣反向WSS与标准MCP桥接]]
- [[phase2_precheck_contracts]]
