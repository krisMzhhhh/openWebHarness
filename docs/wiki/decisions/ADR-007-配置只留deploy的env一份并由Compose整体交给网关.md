---
type: decision
layer: 06-nginx
status: active
sources:
  - deploy/docker-compose.dev.yml
  - deploy/.env.dev.example
tags: [adr, config, compose, env, dev-loop]
code_paths:
  - deploy/.env.dev.example
  - deploy/docker-compose.dev.yml
  - gateway/app/config.py
  - gateway/tests/_env_example.py
updated: 2026-12-11
---

# ADR-007：配置只留 `deploy/.env` 一份，由 Compose 整体交给网关

> 2026-12-11 拍板，分支 `gb/06`。改 `deploy/docker-compose.dev.yml`、`deploy/.env.dev.example`，或给 `Settings` 加字段之前必读。

## 背景
- 一期的网关直接跑在宿主机上，配置是 `gateway/.env`，`gateway/.env.example` 是它的清单。第 6 层起网关只以容器方式运行（[[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]），设置改由 `deploy/docker-compose.dev.yml` 的 `environment` 段逐项传递，`deploy/.env.dev.example` 只列出编排自己要用的那部分。
- 同一批设置因此有两处说法，而且对不上。清单里有、`environment` 段里没有的设置（如 `MAX_RUNNING_CONTAINERS`、`IDLE_STOP_MINUTES`、`CONTAINER_MEMORY`）写进 `deploy/.env` 不生效也不报错；传得进去的开关（注册的三个、`LLM_QUOTA_UTC_OFFSET_HOURS`）却没写进示例。

## 决策
- **只有一份**：`deploy/.env` 是唯一的配置文件，文件名固定。Compose 为自己的 `${...}` 读它，并通过网关服务的 `env_file` 把它整体交给网关。`gateway/.env.example` 删除；`Settings` 只读进程环境变量，不再自动读工作目录下的 `.env`。
- **写死的优先**：`environment` 段里的 `COOKIE_SECURE=true`、`ALLOW_INSECURE_COOKIES=false`、`MAX_BODY_MB=300`、`DATA_DIR=/data`、`DOCKER_HOST` 不受 `.env` 影响。网关对这五项只接受这里的大写环境变量名，避免其他拼法与 Compose 的固定值合并。登录安全见 [[安全边界与个人卷红线]] §5，上传上限见 [[单Worker防阻塞与背压铁律]] §2。`PRESETS_DIR` 与 `DATABASE_URL` 跟随 `DATA_DIR` 的布局，不对外提供。
- **示例即清单**：`deploy/.env.dev.example` 列出全部设置，注释掉的行是默认值，取消注释即修改。
- **文件名的边界**：`--env-file` 指定别的文件，只影响编排的 `${...}`；网关拿到的仍是 `deploy/.env`。
- **含 `$` 的值要加单引号**：不加引号时 Compose 在 `$` 或「空格加 `#`」处截断，`pa$ss` 到网关成了 `pa`；写成 `'pa$ss #word'` 则原样到达 `[实测值]`（2026-12-11，Compose `v5.5.1`，Windows / Docker Desktop，一次性网关容器内的 `printenv`）。

## 守卫
`gateway/tests/_env_example.py` 加 `gateway/tests/test_layer1_base.py` 的两条用例，让这份文件不能再和代码分叉：
- 示例里出现的名字都是真实的设置，或登记在 `NOT_SETTINGS` 里的非网关变量；
- 每个设置要么写在示例里，要么登记在 `NOT_IN_EXAMPLE` 里，并且被标成「写死」的确实在编排文件里是固定值；
- 示例写出的每个默认值，加载后等于代码里的默认值。

## 关联笔记
- [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]、[[安全边界与个人卷红线]]、[[单Worker防阻塞与背压铁律]]
- [[04-06-调度代理与Nginx接入层]]、[[PIT-038-不带源码挂载文件启动时网关跑的是镜像里的旧代码]]
