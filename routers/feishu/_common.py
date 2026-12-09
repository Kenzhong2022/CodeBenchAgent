"""飞书路由共享基建：origin 推导、进程内滑动窗口限流。

会话解析（Cookie → user_id）已提升至 routers/_common.py 供全部路由共用，
不再属于飞书家族；限流器（RateLimiter）目前仅飞书三个子模块使用，待出现
第二个使用方时同样上提。
"""
import threading
import time

from fastapi import HTTPException, Request


def origin_of(request: Request) -> str:
    """@description: 回调地址的前端 origin（转发层透传或按请求头推导）。"""
    origin = request.query_params.get("origin") or request.headers.get("origin")
    return (origin or "").rstrip("/")


class RateLimiter:
    """@description: 键维度滑动窗口限流（进程内内存实现，单实例够用，
    多实例部署时再换集中式存储）。两种模式对应两类场景：

    mode="reject"：窗口内重复请求抛 429 拒绝——入口拦截（列表刷新防穿透，
    连续点击不穿透到飞书 API，防 99991400 用户级频控）；
    mode="wait"  ：请求内等待剩余时间后放行——配额宽松接口的防突发节流，
    对前端透明（前端保持加载态即可拿到数据，不会收到 429）。
    """

    def __init__(self, window_seconds: float, mode: str = "reject") -> None:
        self._window = float(window_seconds)
        self._mode = mode
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}

    def acquire(self, key: str) -> None:
        now = time.monotonic()
        if self._mode == "wait":
            with self._lock:
                remaining = self._window - (now - self._last.get(key, 0.0))
            if remaining > 0:
                time.sleep(remaining + 0.05)
            with self._lock:
                self._last[key] = time.monotonic()
            return
        with self._lock:
            last = self._last.get(key, 0.0)
            if now - last < self._window:
                wait = int(self._window - (now - last)) + 1
                raise HTTPException(
                    status_code=429,
                    detail=f"请求过于频繁，请 {wait} 秒后再试")
            self._last[key] = now
