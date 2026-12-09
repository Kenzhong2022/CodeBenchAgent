"""路由层共享基建：会话 Cookie → 当前登录用户。

分层约定：security.py 保持框架无关（纯 token 编解码原语，不含 HTTP 语义）；
本模块承载 FastAPI 耦合的会话策略（Request 解析 + 401 语义）。此前
「Cookie → user_id」解析在 feishu/_common、schedules、reports、submissions、
auth(/me) 五处各有一份相同实现，收敛到此一处。
"""
from fastapi import HTTPException, Request

from security import SESSION_COOKIE, decode_session_token


def current_payload(request: Request) -> dict:
    """@description: 从会话 Cookie 解码当前登录用户的 token payload（sub /
    email / name 等）；未登录 / 过期 / 篡改一律抛 401（前端据此跳登录页）。
    """
    token = request.cookies.get(SESSION_COOKIE)
    payload = decode_session_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return payload


def current_user_id(request: Request) -> str:
    """@description: 当前登录用户 id（payload["sub"] 的便捷封装）。"""
    return current_payload(request)["sub"]
