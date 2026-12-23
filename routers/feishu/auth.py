"""飞书鉴权路由：OAuth 授权状态查询、授权链接生成、code 换 token 落库。

- GET  /api/feishu-manager/auth/status：当前用户是否已授权（前端决定展示
  「已授权」还是「去授权」）
- GET  /api/feishu-manager/oauth/start：生成带一次性 state 的飞书授权链接
  （前端跳转用；服务端组件可带 redirect=1 由转发层 302 直跳）
- POST /api/feishu-manager/oauth/exchange：飞书回调后凭 code+state 换 token
  落库（成功后清空该用户业务缓存，旧授权期间缓存的数据全部作废）

redirect_uri 由前端 origin 决定（转发层透传），需在飞书后台「重定向 URL」
白名单登记，如 http://localhost:3000/api/admin/feishu-manager/oauth/callback。
"""
from fastapi import APIRouter, Depends, HTTPException, Request

from jobs.feishu._http import invalidate_user_cache
from jobs.feishu.auth import (
    _save_token_row,
    build_authorize_url,
    consume_oauth_state,
    create_oauth_state,
    exchange_code,
    get_user_openid,
    is_authorized,
)

from routers._common import current_payload, current_user_id

from ._common import origin_of

router = APIRouter(
    prefix="/api/feishu-manager",
    tags=["后台-飞书鉴权"],
    # 切面鉴权：本 router 下所有端点统一在入口校验会话 Cookie，未登录 401
    dependencies=[Depends(current_payload)],
)


@router.get("/auth/status")
def auth_status(request: Request):
    """当前用户是否已授权（前端决定展示「已授权」还是「去授权」按钮）。"""
    return {"ok": True, "authorized": is_authorized(current_user_id(request))}


@router.get("/oauth/start")
def oauth_start(request: Request):
    """生成飞书授权链接（带一次性 state 防 CSRF），前端跳转用。"""
    user_id = current_user_id(request)
    origin = origin_of(request)
    if not origin:
        raise HTTPException(status_code=400, detail="缺少 origin（前端站点地址）")
    redirect_uri = f"{origin}/api/admin/feishu-manager/oauth/callback"
    state = create_oauth_state(user_id, redirect_uri)
    return {"ok": True, "authorize_url": build_authorize_url(redirect_uri, state)}


@router.post("/oauth/exchange")
def oauth_exchange(request: Request, payload: dict):
    """飞书授权后回调：校验一次性 state → code 换 token → 落库当前用户 →
    清空该用户业务缓存（旧授权期间缓存的数据全部作废）。

    入参：{"code": "...", "state": "..."}；state 与当前登录用户不匹配（CSRF）
    或已超时（10 分钟）一律拒绝。
    """
    user_id = current_user_id(request)
    code = payload.get("code")
    state = payload.get("state")
    if not code or not state:
        raise HTTPException(status_code=400, detail="缺少 code 或 state")
    row = consume_oauth_state(state)
    if not row:
        raise HTTPException(
            status_code=400, detail="state 无效或已超时，请重新发起授权")
    if row["user_id"] != user_id:
        raise HTTPException(status_code=403, detail="state 与当前用户不匹配")
    try:
        data = exchange_code(code, row["redirect_uri"])
        open_id = get_user_openid(data["access_token"])
        _save_token_row(user_id, data, open_id=open_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"换取飞书凭证失败: {e}")
    invalidate_user_cache(user_id)
    return {"ok": True, "authorized": True}
