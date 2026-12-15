# -*- coding: utf-8 -*-
"""api.py 挂载桥的一次性加载器（并发安全 · 零顶层重依赖）。

api.py 的 do_GET / do_POST 两个分支都需要 route_request。此前两处各自写
`from .evolve.server import route_request`，首次启动时并发请求可能同时触发
重量级模块导入（server -> engine -> advisor/llm ...），在极端时序下出现
`ImportError: cannot import name ... from partially initialized module`。

本模块刻意保持 **导入期零重依赖**：顶层只导入 threading，真正的 `.server`
导入放在 `_load_route()` 内部、且只在 `get_route_request()` 的锁内执行：

- 导入 `tradeagent.evolve.bridge` 本身不触碰 server/engine，也不回引 api.py，
  因此不存在循环导入或半初始化窗口；
- 并发首调用由一把锁串行化，只有一个线程真正执行 `.server` 导入，其余线程
  等锁后复用同一函数对象；导入失败不缓存半成品，后续请求可重试；
- api.py 启动阶段再做一次 `from .evolve import bridge` 预热（主线程完成模块
  初始化），首请求路径上不再发生 bridge 模块的并发首次导入。

`get_route_request` 在模块中尽量靠前定义，进一步压缩“模块已存在但公共属性
尚未绑定”的时间窗口。
"""
from __future__ import annotations

import threading

__all__ = ["get_route_request", "reset_for_tests"]

_LOCK = threading.Lock()
_ROUTE = None


def get_route_request(loader=None):
    """返回 route_request；并发首调用只执行一次 loader（生产为锁内导入 .server）。"""
    global _ROUTE
    if _ROUTE is not None:
        return _ROUTE
    with _LOCK:
        if _ROUTE is None:
            _ROUTE = (loader or _load_route)()
    return _ROUTE


def _load_route():
    # 唯一触发 .server 导入的位置：必须在 _LOCK 内、且只由单个线程执行。
    # 切勿把这行移到模块顶层——那会重新引入并发半初始化/循环导入风险。
    from .server import route_request
    return route_request


def reset_for_tests() -> None:
    global _ROUTE
    with _LOCK:
        _ROUTE = None
