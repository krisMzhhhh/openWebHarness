---
type: pitfall
layer: 03-presets
affects: [03-presets, 04-runtime, 05-proxy, 10-companion, 11-metering]
severity: medium
status: active
error_sig: [cannot import name, partially initialized module, most likely due to a circular import, ImportError]
sources:
  - gateway/tests/test_import_order.py
tags: [pitfall, troubleshooting, import, architecture, test]
code_paths:
  - gateway/app/presets/injector.py
  - gateway/app/auth/llm_tokens.py
  - gateway/app/config.py
  - gateway/tests/test_import_order.py
  - gateway/tests/test_structure.py
updated: 2026-12-10
---

# PIT-040：底层模块为了拿一个常量去 import 上层的包，会形成循环导入，换一个入口才报 `ImportError`

> 给 `app/` 下任何模块加 `from app.别的包.… import …` 之前必读，尤其是从 `presets`、`runtime`、`proxy` 这些偏底层的模块往上拿东西时。

## 现象与复现条件
- 网关照常启动，离线全量 `pytest` 全绿，但真机脚手架 `tests/_live_stack.py` 一导入就失败（2026-12-10，Windows，Python `3.12.16`）`[实测值]`：
  `ImportError: cannot import name 'RuntimeBackend' from partially initialized module 'app.runtime.base' (most likely due to a circular import)`。
- 复现条件：在一个新的解释器里，把 `app.runtime.base` 或 `app.proxy.handshake` 当作第一个导入（`python -c "import app.runtime.base"`）。把 `app.main` 当第一个导入则一切正常，所以启动命令和离线用例都发现不了。

## 根因定位（2026-12-10）
- 起因是一行看上去无害的改动：`app/presets/injector.py` 写了 `from app.llm_proxy.tokens import LLM_TOKEN_ENV`，只为拿一个字符串常量。
- Python 导入子模块前会先执行所属包的 `__init__.py`，所以这一行实际拉进来的是整个 `app.llm_proxy` 包，包括 `service.py`，再经 `app.companion` 绕回 `app.runtime.base`。环是：`app.runtime.base` → `app.presets`（包的 `__init__` 先导入 `injector`）→ `injector` → `app.llm_proxy` → `app.llm_proxy.service` → `app.companion` → `app.companion.service` → `app.runtime.base`。
- 环上谁先被导入谁吃亏：先导入 `app.runtime.base` 时它停在第 22 行还没执行完，别人再来取 `RuntimeBackend` 就取不到。先导入 `app.llm_proxy` 时 `service` 已经执行到底，回头再导入 `app.runtime.base` 则一路顺畅。结果就是「入口决定成败」。
- 一次 pytest 会话只按一种顺序导入 `app`，所以离线用例天然看不到这个问题；真机脚手架的第一个导入是 `app.proxy.handshake`，才把它撞了出来。

## 修复与防复发
- 常量下沉：`LLM_TOKEN_ENV` 定义在 `app/config.py`（`app` 里谁都不依赖的模块），`injector.py` 直接从 `app.config` 取；`from app.llm_proxy import LLM_TOKEN_ENV` 的写法仍然有效，包的 `__init__` 转出口这个常量。
- 守卫用例 `gateway/tests/test_import_order.py::test_every_app_module_can_be_the_first_import`：在子进程里把 `app` 下每个模块轮流当作第一个导入（每次之间清掉 `sys.modules` 里全部 `app.*`），任何一个报错就失败并点名。约 `3` 秒 `[实测值]`。把那一行环加回去，这个用例会失败 `[实测值]`（2026-12-10）。
- **同类的第二处，上面的守卫用例看不见**（2026-12-10）：`runtime/docker_backend.py` 为了 `derive_llm_token` 引用 `llm_proxy/tokens.py`，`llm_proxy/service.py` 又引用 `runtime/base.py`。互相引用的两行落在不同模块上，谁先导入都不报错，只是两个包谁也动不了。已把令牌模块整个挪到 `app/auth/llm_tokens.py`，并由 `gateway/tests/test_structure.py` 在包的层面守着（把互相引用加回去，该用例失败 `[实测值]`）。规矩与欠账见 [[分层与解耦契约]]。
- 写新 import 时的判断方法：要拿的只是一个常量或一个纯函数时，看它能不能放进更底层的模块；确实需要依赖上层的整个包时，先想想会不会绕回来。

## 关联笔记
- [[ADR-006-运行时只保留容器网络且容器只拿虚拟Key]]（这次改动的来源）
- [[ADR-002-采用前缀路由与双插槽解耦]]（分层与单向依赖的决策）
- [[分层与解耦契约]]
