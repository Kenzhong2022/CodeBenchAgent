"""飞书凭证与 OAuth：token 落库续期、授权链接 / 一次性 state / code 换 token。

凭证按后台登录用户隔离落库 Supabase（feishu_user_tokens 表，service key
访问，RLS 拒绝直连）。可靠性设计：

- token 剩余有效期不足 10 分钟自动用 refresh_token 续期（一次性使用，
  成功立即覆盖）；续期失败（refresh_token 过期 / 20037 授权满 365 天）抛
  FeishuAuthError，由路由层返回 401 引导用户重新授权；
- OAuth state 一次性消费 + TTL 600s（start 到 exchange 的最大间隔），防 CSRF。

授权流程（仅网页端）：GET /api/feishu-manager/oauth/start 生成带一次性 state
的授权链接 → 用户浏览器授权 → 飞书回调 redirect_uri（Next 转发）→
POST /api/feishu-manager/oauth/exchange 校验 state、code 换 token 落库。
"""
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict
from urllib.parse import urlencode

from db import supabase

from ._http import (
    APP_ID,
    APP_SECRET,
    SCOPES,
    FeishuAuthError,
    _post_json,
    api_get,
    invalidate_user_cache,
)

# 提前刷新阈值（秒）：剩余有效期不足 10 分钟即主动续期
_REFRESH_AHEAD_SECONDS = 600
# OAuth state 有效期（秒）：start 到 exchange 的最大间隔
_STATE_TTL_SECONDS = 600

_TOKEN_COLUMNS = "user_id,open_id,access_token,refresh_token,expires_at"


def _load_token_row(user_id: str) -> Dict[str, Any] | None:
    """@description: 按后台用户 id 读取落库的飞书凭证行；无凭证返回 None。"""
    rows = (supabase.table("feishu_user_tokens")
            .select(_TOKEN_COLUMNS)
            .eq("user_id", user_id).limit(1).execute().data)
    return rows[0] if rows else None


def _save_token_row(user_id: str, data: Dict[str, Any],
                    open_id: str | None = None) -> None:
    """@description: upsert 全套凭证；open_id 只在新值或已有值非空时写入，
    避免续期响应（不含 open_id）把已存的覆盖成 None。
    """
    row = _load_token_row(user_id)
    final_open_id = open_id or data.get("open_id") or (row or {}).get("open_id")
    expires_in = max(0, int(data.get("expires_in", 7200)))
    now = datetime.now(timezone.utc)
    (supabase.table("feishu_user_tokens").upsert({
        "user_id": user_id,
        "open_id": final_open_id,
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
        "expires_at": (now + timedelta(seconds=expires_in)).isoformat(),
        "updated_at": now.isoformat(),
    }).execute())


def _token_expired(row: Dict[str, Any] | None) -> bool:
    """@description: 判断凭证是否需要续期：缺失、时间戳损坏或剩余不足
    _REFRESH_AHEAD_SECONDS（10 分钟）均视为过期。
    """
    if not row or not row.get("expires_at"):
        return True
    try:
        expires_dt = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    except ValueError:
        return True
    return expires_dt.timestamp() - time.time() < _REFRESH_AHEAD_SECONDS


def _refresh_row(row: Dict[str, Any]) -> Dict[str, Any] | None:
    """@description: 用行里的 refresh_token 续期并落库；失败（过期/20037）返回 None。"""
    try:
        refreshed = _post_json({
            "grant_type": "refresh_token",
            "app_id": APP_ID,
            "app_secret": APP_SECRET,
            "refresh_token": row["refresh_token"],
        }, "/authen/v1/refresh_access_token", label="oauth-refresh")
        if refreshed.get("code") != 0:
            return None
        # refresh_token 一次性使用，拿到新凭证必须立即覆盖保存
        _save_token_row(row["user_id"], refreshed["data"],
                        open_id=row.get("open_id"))
        return refreshed["data"]["access_token"]
    except RuntimeError:
        return None


def get_user_token(user_id: str) -> str:
    """@description: 取指定用户的有效 user_access_token：剩余不足 10 分钟主动续期，
    无凭证或续期失败时清空该用户缓存并抛 FeishuAuthError（路由层转 401）。
    """
    row = _load_token_row(user_id)
    if row and not _token_expired(row):
        return row["access_token"]
    if row:
        new_token = _refresh_row(row)
        if new_token:
            return new_token
    invalidate_user_cache(user_id)
    raise FeishuAuthError(
        "飞书授权已失效（refresh_token 过期或授权满 365 天），请重新授权"
    )


def _force_refresh_by_token(access_token: str) -> str | None:
    """@description: 业务请求 401 自愈：按当前 access_token 反查用户行再续期。"""
    rows = (supabase.table("feishu_user_tokens")
            .select(_TOKEN_COLUMNS)
            .eq("access_token", access_token).limit(1).execute().data)
    return _refresh_row(rows[0]) if rows else None


def is_authorized(user_id: str) -> bool:
    """@description: 用户是否存在凭证（过期凭证会自动续期，故只查有无）。"""
    row = _load_token_row(user_id)
    return bool(row and row.get("access_token") and row.get("refresh_token"))


# ========= OAuth：授权链接 / state / code 换 token =========
def build_authorize_url(redirect_uri: str, state: str | None = None) -> str:
    """@description: 拼飞书 OAuth 授权页链接；state 为一次性防 CSRF 令牌，
    回调时原样带回用于校验（见 create_oauth_state / consume_oauth_state）。
    """
    params: Dict[str, Any] = {
        "client_id": APP_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
    }
    if state:
        params["state"] = state
    return (
        "https://accounts.feishu.cn/open-apis/authen/v1/authorize?"
        + urlencode(params)
    )


def create_oauth_state(user_id: str, redirect_uri: str) -> str:
    """@description: 生成一次性 state 落库（防 CSRF）；清理超过 TTL 的旧 state。
    注意清理阈值必须是 now - TTL，直接用 now 会把刚插入的 state 一起删掉。
    """
    state = secrets.token_urlsafe(24)
    (supabase.table("feishu_oauth_states").insert({
        "state": state,
        "user_id": user_id,
        "redirect_uri": redirect_uri,
    }).execute())
    expire_before = (datetime.now(timezone.utc)
                     - timedelta(seconds=_STATE_TTL_SECONDS)).isoformat()
    (supabase.table("feishu_oauth_states").delete()
     .lt("created_at", expire_before).execute())
    return state


def consume_oauth_state(state: str) -> Dict[str, Any] | None:
    """@description: 原子消费 state：单条 DELETE ... RETURNING（PostgREST
    Prefer: return=representation），删到即消费、未删到即不存在——并发重放下
    只有一个请求能拿到行，等价于 Redis 的 GETDEL，无需进程锁。
    拿到行后再校验 TTL（超时视为无效）；user_id 属主校验由路由层完成。
    """
    resp = (supabase.table("feishu_oauth_states")
            .delete().eq("state", state)
            .select("state,user_id,redirect_uri,created_at")
            .execute())
    rows = resp.data or []
    if not rows:
        return None
    row = rows[0]
    try:
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None
    if time.time() - created.timestamp() > _STATE_TTL_SECONDS:
        return None
    return row


def exchange_code(code: str, redirect_uri: str) -> Dict[str, Any]:
    """@description: 授权码换 token（v1 端点要求 app_id/app_secret 字段名）。"""
    resp = _post_json({
        "grant_type": "authorization_code",
        "app_id": APP_ID,
        "app_secret": APP_SECRET,
        "code": code,
        "redirect_uri": redirect_uri,
    }, "/authen/v1/access_token", label="oauth-token")
    if resp.get("code") != 0:
        raise RuntimeError(f"换取 token 失败: {resp}")
    return resp["data"]


def get_user_openid(token: str) -> str:
    """@description: 用 user_access_token 调 user_info 拿当前飞书用户 open_id
    （云盘列表按 owner_id 过滤本人文件时使用）。
    """
    resp = api_get(token, "/authen/v1/user_info", label="get_user_info")
    return resp["data"]["open_id"]


def _get_open_id(user_id: str, token: str) -> str:
    """@description: 取用户 open_id：优先读落库缓存，缺失时才调 user_info
    兜底并回写落库（云盘按 owner_id 过滤依赖它）。
    """
    row = _load_token_row(user_id)
    openid = (row or {}).get("open_id")
    if openid:
        return openid
    openid = get_user_openid(token)
    (supabase.table("feishu_user_tokens").update({"open_id": openid})
     .eq("user_id", user_id).execute())
    return openid
