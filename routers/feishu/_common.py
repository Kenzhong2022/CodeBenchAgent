"""飞书路由共享基建：会话解析、origin 推导、进程内滑动窗口限流。

供鉴权 / 文档 / 对话三个分类子模块共用；此前散落在两个平级路由文件里、
靠跨文件 import 私有函数互援（chat 路由 import manager 路由的
_check_rate_limit / _current_user_id），收敛到此一处。
"""
import threading
import time

from fastapi import HTTPException, Request

from security import SESSION_COOKIE, decode_session_token


def current_user_id(request: Request) -> str:
    """@description: 从会话 Cookie 解析当前登录用户 id；未登录 / 过期返回 401。"""
    token = request.cookies.get(SESSION_COOKIE)
    payload = decode_session_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return payload["sub"]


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
