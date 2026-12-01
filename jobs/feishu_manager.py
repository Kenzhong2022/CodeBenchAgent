"""飞书管理（用户身份）：OAuth 凭证管理 + Drive 云盘 / Wiki 文档只读列表。

与 jobs/feishu_report.py（应用身份 tenant_token）相对，本模块走用户身份
user_access_token，凭证按后台登录用户隔离落库 Supabase（feishu_user_tokens 表，
service key 访问，RLS 拒绝直连）。

授权流程（仅网页端）：
GET /api/feishu-manager/oauth/start 生成带一次性 state（防 CSRF）的授权链接 →
用户浏览器授权 → 飞书回调 redirect_uri（Next 转发）→ POST /api/feishu-manager/
oauth/exchange 校验 state、code 换 token 落库。

可靠性设计：
- token 剩余有效期不足 10 分钟自动用 refresh_token 续期（一次性使用，成功立即覆盖）；
  续期失败（refresh_token 过期 / 20037 授权满 365 天）抛 FeishuAuthError，
  由路由层返回 401 引导用户重新授权。
- 业务请求命中频控（99991400）立即抛 FeishuRateLimitError（路由层转 429），
  不做请求内重试——频控窗口为分钟级，重试只会继续消耗配额；
  控频由业务缓存（2~5 分钟 TTL）与路由层入口限流（1 次/8 秒）负责。
- 列表结果按 user_id 维度做进程内 TTL 缓存（每空间节点 2 分钟）；Wiki 列表
  只用节点接口 GET /wiki/v2/spaces/{space_id}/nodes（my_library 即
  「我的文档库」），不再调用 /wiki/v2/spaces 空间列表接口；重新授权成功或
  授权失效时清空该用户缓存。
"""
import json
import logging
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv

# 支持直接 `python jobs/feishu_manager.py` 运行（此时 sys.path[0] 是 jobs/ 而非项目根）
sys.path.insert(0, str(Path(__file__).parent.parent))

from db import supabase  # noqa: E402  # 依赖上面的 sys.path 处理

load_dotenv()
APP_ID = os.environ["FEISHU_APP_ID"]
APP_SECRET = os.environ["FEISHU_APP_SECRET"]
BASE = "https://open.feishu.cn/open-apis"

# Drive 云盘只读 + Wiki 只读 + 基础用户信息（开放平台权限配置需与之一致）；
# offline_access 必须带上，否则 code 换 token 不返回 refresh_token，无法续期。
# IM 三个 scope（官方文档要求成对开启，缺一调用即报 230027 缺权限）：
# - im:message：获取与发送单聊、群组消息（读/发的基础权限）
# - im:message.p2p_msg:get_as_user：以用户身份读取单聊消息（读私聊的补充权限）
# - im:message.send_as_user：以用户身份发送消息（代发回复的补充权限）
# 修改 scope 后必须重新走 OAuth 授权，旧 token 不会自动获得新权限
SCOPES = (
    "offline_access contact:user.base:readonly drive:drive:readonly "
    "drive:drive.metadata:readonly docx:document:readonly docx:document "
    "wiki:wiki:readonly wiki:node:read "
    "im:message im:message.p2p_msg:get_as_user im:message.send_as_user"
)

# 飞书鉴权失效错误码：业务请求返回这些 code 时强制刷新 token 并重试一次。
# 注意不可加入 IM 的 230002（机器人不在会话中）：它是业务错误而非鉴权失效，
# 若混入会导致「刷新 → 重试 → 仍 230002 → 抛 FeishuAuthError(401 重新授权)」
# 的错误诊断链路，掩盖真实原因（私聊监控排障时已实际踩坑）
_AUTH_FAIL_CODES = {99991661, 99991663, 99991668, 99991679}
# 飞书频控错误码：命中立即抛 FeishuRateLimitError（分钟级窗口下请求内重试无意义，
# 控频交给业务缓存与路由层入口限流）
_RATE_LIMIT_CODE = 99991400
# 提前刷新阈值（秒）：剩余有效期不足 10 分钟即主动续期
_REFRESH_AHEAD_SECONDS = 600
# OAuth state 有效期（秒）：start 到 exchange 的最大间隔
_STATE_TTL_SECONDS = 600
# 业务数据缓存 TTL（秒）：文件/每空间节点 2 分钟
_CACHE_TTL = {"wiki_nodes": 120, "drive_files": 120}
# 频控负缓存时长（秒）：命中频控后的冷却期内，该用户请求直接失败返回，
# 不再触达飞书 API（被拒绝的请求也可能计入配额，持续重试会让窗口永远无法重置）
_RATE_LIMIT_COOLDOWN_SECONDS = 30

_TOKEN_COLUMNS = "user_id,open_id,access_token,refresh_token,expires_at"

# 关键事件日志（频控 / 冷却）输出到后端终端，便于排查配额问题
logger = logging.getLogger("feishu_manager")


class FeishuAuthError(RuntimeError):
    """@description: token 失效 / 无凭证 / refresh 过期，需重新 OAuth 授权
    （路由层转 401，前端展示「去授权」）。
    """


class FeishuRateLimitError(RuntimeError):
    """@description: 飞书接口频控（99991400）或本地冷却期命中（路由层转 429）。
    wait_seconds 为建议恢复等待秒数；jobs 层的 call_with_rate_limit_wait
    会按它在请求内原地等待后自动重试，前端一次请求即可等到数据。
    """

    def __init__(self, msg: str, wait_seconds: float = 0.0):
        super().__init__(msg)
        self.wait_seconds = float(wait_seconds or 0)


class FeishuRemoteError(RuntimeError):
    """@description: 其他飞书远端业务错误（如无权限、文档不存在，
    路由层转 502）。"""


# ========= 进程内缓存（按 user_id 隔离，避免高频请求打爆飞书配额） =========
_cache_lock = threading.Lock()
# key = "feishu:{kind}:{user_id}"，value = (过期时间戳, 数据)
_cache: Dict[str, tuple] = {}


def _cache_get(kind: str, user_id: str, sub: str = "") -> Any | None:
    """@description: 读缓存；命中返回数据，未命中或已过期返回 None（过期行顺带清理）。
    sub 为可选子键（如 wiki 的 space_id），同一用户按子键隔离。
    """
    key = f"feishu:{kind}:{user_id}"
    if sub:
        key += f":{sub}"
    with _cache_lock:
        item = _cache.get(key)
        if not item:
            return None
        expire_ts, value = item
        if time.monotonic() >= expire_ts:
            _cache.pop(key, None)
            return None
        return value


def _cache_set(kind: str, user_id: str, value: Any, sub: str = "") -> None:
    """@description: 写缓存（TTL 按 kind 取 _CACHE_TTL 配置，sub 为可选子键）。"""
    key = f"feishu:{kind}:{user_id}"
    if sub:
        key += f":{sub}"
    with _cache_lock:
        _cache[key] = (time.monotonic() + _CACHE_TTL[kind], value)


def invalidate_user_cache(user_id: str) -> None:
    """@description: 清空指定用户的全部飞书缓存（重新授权成功 / 授权失效时调用，
    防止旧授权产生的脏数据在 TTL 内继续被读到）。
    """
    with _cache_lock:
        for key in [k for k in _cache
                    if k.endswith(f":{user_id}") or f":{user_id}:" in k]:
            _cache.pop(key, None)


def _cooldown_remaining(user_id: str) -> float:
    """@description: 用户频控冷却的剩余秒数（未在冷却中返回 0）。"""
    with _cache_lock:
        item = _cache.get(f"feishu:blocked:{user_id}")
        if not item:
            return 0.0
        return max(0.0, item[0] - time.monotonic())


def _assert_not_blocked(user_id: str) -> None:
    """@description: 命中频控后的冷却期内直接抛错，不触达飞书 API；
    错误携带剩余冷却秒数，供 call_with_rate_limit_wait 等待重试。
    """
    remaining = _cooldown_remaining(user_id)
    if remaining > 0:
        raise FeishuRateLimitError(
            f"飞书接口频控冷却中，约 {remaining:.0f} 秒后恢复，请稍后再试",
            wait_seconds=remaining)


def _mark_blocked(user_id: str) -> None:
    """@description: 频控后写入冷却标记（_RATE_LIMIT_COOLDOWN_SECONDS 内生效）。"""
    with _cache_lock:
        _cache[f"feishu:blocked:{user_id}"] = (
            time.monotonic() + _RATE_LIMIT_COOLDOWN_SECONDS, True)
    logger.warning("用户 %s 进入频控冷却 %s 秒，冷却期内请求不再触达飞书 API",
                   user_id, _RATE_LIMIT_COOLDOWN_SECONDS)


def call_with_rate_limit_wait(user_id: str, fn, max_wait: float = 45.0,
                              max_attempts: int = 3):
    """@description: 执行 fn()，遇频控（含本地冷却期）时按「限流恢复秒数」
    在请求内原地等待后自动重试——前端保持加载态，一次请求等到数据，
    不再需要手动收起再展开。有双重上限：总等待 ≤ max_wait 秒、
    最多 max_attempts 次尝试，超出则抛出原错误（转 429 让前端兜底提示）。
    注意：等待后才重试（而不是立即重试），不会连续消耗飞书配额延长惩罚窗口。
    """
    deadline = time.monotonic() + max_wait
    for attempt in range(max_attempts):
        try:
            return fn()
        except FeishuRateLimitError as e:
            wait = max(float(e.wait_seconds or 0),
                       _cooldown_remaining(user_id), 1.0)
            if attempt == max_attempts - 1 or time.monotonic() + wait > deadline:
                raise
            logger.info("用户 %s 请求触达频控，等待 %.0f 秒后自动重试（第 %d 次）",
                        user_id, wait, attempt + 1)
            time.sleep(wait + 0.5)
    raise FeishuRateLimitError("频控重试次数耗尽", wait_seconds=max_wait)


# ========= 通用工具 =========
def safe_json(resp: requests.Response, label: str = "") -> Dict[str, Any]:
    """@description: 解析响应 JSON，非 JSON（如 404 页面）时抛带原文的 RuntimeError。"""
    try:
        return resp.json()
    except ValueError as exc:
        prefix = f"[{label}] " if label else ""
        raise RuntimeError(
            f"{prefix}response is not JSON (status={resp.status_code}): {resp.text[:800]}"
        ) from exc


def _get_once(token: str, path: str, params: Dict[str, Any] | None,
              label: str):
    """@description: 发起一次带用户 token 的 GET 请求（不做重试），
    返回 (解析后的 JSON, 响应头)；频控时响应头带 x-ogw-ratelimit-reset。
    """
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.get(f"{BASE}{path}", headers=headers, params=params, timeout=30)
    return safe_json(resp, label=label or path), resp.headers


def _rate_limit_reset_seconds(resp_headers) -> int | None:
    """@description: 从频控响应头解析恢复等待秒数（x-ogw-ratelimit-reset）；
    头缺失或格式异常返回 None。
    """
    reset = (resp_headers or {}).get("x-ogw-ratelimit-reset")
    try:
        return max(0, int(float(reset)))
    except (TypeError, ValueError):
        return None


def _rate_limit_hint(resp_headers) -> str:
    """@description: 由恢复秒数拼提示文案；头缺失时返回空串。"""
    reset = _rate_limit_reset_seconds(resp_headers)
    return f"，约 {reset} 秒后恢复" if reset is not None else ""


def _post_json(payload: Dict[str, Any], path: str,
               label: str = "") -> Dict[str, Any]:
    """@description: OAuth 端点专用 POST（不带鉴权头，凭证在请求体里）。"""
    resp = requests.post(f"{BASE}{path}", json=payload, timeout=30)
    return safe_json(resp, label=label or path)


def api_get(token: str, path: str, params: Dict[str, Any] | None = None,
            label: str = "") -> Dict[str, Any]:
    """@description: 业务 GET 统一封装（所有飞书 API 调用都走这里）：
    - code=0 直接返回；
    - 频控（99991400）：立即抛 FeishuRateLimitError（携带 reset 恢复秒数），
      本函数自身不重试；业务层用 call_with_rate_limit_wait 按「限流恢复秒数」
      原地等待后自动重试，前端一次请求等到数据；
    - 鉴权失效：强制续期换新 token 后重试一次，仍失效抛 FeishuAuthError；
    - 其余远端错误抛 FeishuRemoteError（带 code 与 msg）。
    """
    data, resp_headers = _get_once(token, path, params, label)
    code = data.get("code")
    if code == 0:
        return data
    if code == _RATE_LIMIT_CODE:
        reset = _rate_limit_reset_seconds(resp_headers)
        logger.warning("飞书频控 [%s] code=99991400，恢复等待=%s 秒",
                       label or path, reset if reset is not None else "未知")
        raise FeishuRateLimitError(
            f"飞书接口频控（{label or path}）{_rate_limit_hint(resp_headers)}，"
            "请稍后再试", wait_seconds=reset or 0)
    if code in _AUTH_FAIL_CODES:
        new_token = _force_refresh_by_token(token)
        if new_token and new_token != token:
            data, resp_headers = _get_once(new_token, path, params, label)
            code = data.get("code")
            if code == 0:
                return data
            if code == _RATE_LIMIT_CODE:
                reset = _rate_limit_reset_seconds(resp_headers)
                logger.warning("飞书频控（续期重试后）[%s] code=99991400，恢复等待=%s 秒",
                               label or path,
                               reset if reset is not None else "未知")
                raise FeishuRateLimitError(
                    f"飞书接口频控（{label or path}）"
                    f"{_rate_limit_hint(resp_headers)}，请稍后再试",
                    wait_seconds=reset or 0)
            if code in _AUTH_FAIL_CODES:
                # 携带远端 code：鉴权失效与「缺用户授权」（99991679，scope
                # 未授予）都会走到这里，只有带上 code 上层才能给出针对性提示
                raise FeishuAuthError(
                    f"飞书授权校验失败（远端 code={code}），请重新授权")
        else:
            raise FeishuAuthError(
                f"飞书授权校验失败（远端 code={code}），请重新授权")
    raise FeishuRemoteError(
        f"飞书接口错误（code={code}）: {data.get('msg')} [{label or path}]")


def _post_once(token: str, path: str, json_body: Dict[str, Any],
               label: str, params: Dict[str, Any] | None = None):
    """@description: 发起一次带用户 token 的业务 POST（不做重试），
    返回 (解析后的 JSON, 响应头)，语义与 _get_once 对齐。
    params 为 URL 查询参数（如发送消息接口的 receive_id_type）。
    """
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.post(f"{BASE}{path}", headers=headers,
                         json=json_body, params=params, timeout=30)
    return safe_json(resp, label=label or path), resp.headers


def api_post_json(token: str, path: str, json_body: Dict[str, Any],
                  label: str = "",
                  params: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """@description: 业务 POST 统一封装，错误语义与 api_get 一致：
    code=0 返回；频控（99991400）抛 FeishuRateLimitError（带 reset 秒数）；
    其余远端错误抛 FeishuRemoteError。params 为 URL 查询参数（可选）。
    """
    data, resp_headers = _post_once(token, path, json_body, label, params)
    code = data.get("code")
    if code == 0:
        return data
    if code == _RATE_LIMIT_CODE:
        reset = _rate_limit_reset_seconds(resp_headers)
        logger.warning("飞书频控 [%s] code=99991400，恢复等待=%s 秒",
                       label or path, reset if reset is not None else "未知")
        raise FeishuRateLimitError(
            f"飞书接口频控（{label or path}）{_rate_limit_hint(resp_headers)}，"
            "请稍后再试", wait_seconds=reset or 0)
    raise FeishuRemoteError(
        f"飞书接口错误（code={code}）: {data.get('msg')} [{label or path}]")


# ========= 凭证落库（Supabase，按 user_id 隔离） =========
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
    """@description: 校验并删除 state（一次性）；不存在或超时返回 None。"""
    rows = (supabase.table("feishu_oauth_states")
            .select("state,user_id,redirect_uri,created_at")
            .eq("state", state).limit(1).execute().data)
    if not rows:
        return None
    (supabase.table("feishu_oauth_states").delete().eq("state", state).execute())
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


# ========= 业务列表：Drive 云盘 / Wiki 文档（带 user 级 TTL 缓存） =========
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


def drive_files_for_user(user_id: str,
                         force: bool = False
                         ) -> Tuple[List[Dict[str, Any]], bool]:
    """@description: 当前用户云盘根目录下的本人文档列表。
    命中缓存（2 分钟）直接返回、完全不调飞书 API；force=True（前端点刷新）
    跳过缓存读取强制回源，拉取后仍回写缓存。
    频控冷却期内直接抛错（不消耗飞书配额）。
    返回 (文件列表, 是否命中缓存)，前端据此展示「缓存/实时」标记。
    """
    if not force:
        cached = _cache_get("drive_files", user_id)
        if cached is not None:
            return cached, True

    def _fetch() -> List[Dict[str, Any]]:
        _assert_not_blocked(user_id)
        try:
            token = get_user_token(user_id)
            openid = _get_open_id(user_id, token)
            root = get_drive_root_folder_token(token)
            files = drive_file_list(token, root, openid)
        except FeishuRateLimitError:
            _mark_blocked(user_id)
            raise
        _backfill_drive_urls(token, files)
        return files

    files = call_with_rate_limit_wait(user_id, _fetch)
    _cache_set("drive_files", user_id, files)
    return files, False


def drive_children_for_user(user_id: str, folder_token: str,
                            force: bool = False
                            ) -> Tuple[List[Dict[str, Any]], bool]:
    """@description: 拉指定云盘文件夹下的本人文件（前端展开文件夹行时懒加载）。
    与根目录列表同构：/drive/v1/files + owner_id 过滤 + 自动翻页节流，
    按 (user, folder) 2 分钟缓存；force=True 跳过缓存强制回源。
    频控冷却期内直接抛错（不消耗飞书配额）。
    返回 (文件列表, 是否命中缓存)，前端据此展示「缓存/实时」标记。
    """
    cache_sub = f"folder:{folder_token}"
    if not force:
        cached = _cache_get("drive_files", user_id, sub=cache_sub)
        if cached is not None:
            return cached, True

    def _fetch() -> List[Dict[str, Any]]:
        _assert_not_blocked(user_id)
        try:
            token = get_user_token(user_id)
            openid = _get_open_id(user_id, token)
            files = drive_file_list(token, folder_token, openid)
        except FeishuRateLimitError:
            _mark_blocked(user_id)
            raise
        _backfill_drive_urls(token, files)
        return files

    files = call_with_rate_limit_wait(user_id, _fetch)
    _cache_set("drive_files", user_id, files, sub=cache_sub)
    return files, False


def get_drive_root_folder_token(token: str) -> str:
    """@description: 拿当前用户云盘「我的空间」根目录 token（列表遍历入口）。"""
    data = api_get(token, "/drive/explorer/v2/root_folder/meta",
                   label="drive_root").get("data") or {}
    # 不同版本响应字段为 token / root_folder_token，做兼容
    return data.get("token") or data.get("root_folder_token") or ""


def drive_file_list(token: str, folder_token: str,
                    owner_id: str) -> List[Dict[str, Any]]:
    """@description: 平铺拉根目录下文件（自动翻页 + 节流），
    只保留本人（owner_id）的文件。
    """
    page_token = ""
    result: List[Dict[str, Any]] = []
    while True:
        params: Dict[str, Any] = {
            "folder_token": folder_token,
            "page_size": 50,
        }
        if page_token:
            params["page_token"] = page_token
        data = (api_get(token, "/drive/v1/files", params=params,
                        label="drive_list").get("data") or {})
        result.extend(f for f in data.get("files", [])
                      if f.get("owner_id") == owner_id)
        page_token = data.get("page_token", "")
        if not page_token:
            break
        time.sleep(0.15)  # 节流防限流
    return result


def drive_batch_query_urls(token: str, file_tokens: List[str]) -> Dict[str, str]:
    """@description: 批量元数据接口 POST /drive/v1/metas/batch_query
    （with_url=true）补全清单接口不保证返回的访问链接——官方文档明确
    /drive/v1/files 不承诺返回 url，folder 类型必然为空。
    一次最多 200 个 token，超出自动分批 + 节流；返回 {token: url}。
    """
    out: Dict[str, str] = {}
    for start in range(0, len(file_tokens), 200):
        batch = file_tokens[start:start + 200]
        data = api_post_json(token, "/drive/v1/metas/batch_query",
                             {"request_tokens": batch, "with_url": True},
                             label="drive_metas")
        for meta in (data.get("data") or {}).get("metas") or []:
            url = (meta.get("url") or "").strip()
            if meta.get("token") and url:
                out[meta["token"]] = url
        if start + 200 < len(file_tokens):
            time.sleep(0.15)
    return out


def _backfill_drive_urls(token: str, files: List[Dict[str, Any]]) -> None:
    """@description: 为 url 为空的非 folder 文件批量补访问链接（官方方案，
    见 drive_batch_query_urls）。尽力而为：补链接失败只记日志，
    不影响列表数据本身返回。
    """
    pending = [f.get("token") for f in files
               if f.get("type") != "folder"
               and f.get("token")
               and not (f.get("url") or "").strip()]
    if not pending:
        return
    try:
        url_map = drive_batch_query_urls(token, pending)
    except FeishuRateLimitError:
        logger.warning("drive 元数据补链接触达频控，本次列表不带 url 返回")
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("drive 元数据补链接失败，本次列表不带 url 返回：%s", exc)
        return
    for f in files:
        if f.get("token") in url_map:
            f["url"] = url_map[f["token"]]


def wiki_nodes_for_space(user_id: str, space_id: str,
                         parent_node_token: str | None = None,
                         force: bool = False
                         ) -> Tuple[List[Dict[str, Any]], bool]:
    """@description: 拉某个层级的直属子节点，只使用节点接口
    GET /wiki/v2/spaces/{space_id}/nodes（不再调用易触发用户级频控惩罚的
    /wiki/v2/spaces 空间列表接口）；space_id=my_library 表示「我的文档库」。
    parent_node_token 为空 → 顶层节点（wiki 列表页数据源）；
    不为空 → 该节点的直属一级子节点（前端展开时懒加载，不做全量递归）。
    缓存按 (user, space, parent) 2 分钟隔离：命中完全不调飞书 API；
    force=True（前端点刷新）跳过缓存读取强制回源，拉取后仍回写缓存。
    频控冷却期内直接抛错（不消耗飞书配额，让分钟级窗口得以静默重置）。
    返回 (节点列表, 是否命中缓存)，前端据此展示「缓存/实时」标记。
    """
    cache_sub = (f"{space_id}:{parent_node_token}"
                 if parent_node_token else space_id)
    if not force:
        cached = _cache_get("wiki_nodes", user_id, sub=cache_sub)
        if cached is not None:
            return cached, True

    def _fetch() -> List[Dict[str, Any]]:
        _assert_not_blocked(user_id)
        try:
            token = get_user_token(user_id)
            nodes = _fetch_space_nodes(
                token, space_id,
                "我的文档库" if space_id == "my_library" else None,
                parent_node_token=parent_node_token)
        except FeishuRateLimitError:
            _mark_blocked(user_id)
            raise
        return nodes

    nodes = call_with_rate_limit_wait(user_id, _fetch)
    _cache_set("wiki_nodes", user_id, nodes, sub=cache_sub)
    return nodes, False


def _fetch_space_nodes(token: str, space_id: str, space_name: str | None,
                       parent_node_token: str | None = None
                       ) -> List[Dict[str, Any]]:
    """@description: 拉某层级的直属子节点（自动翻页 + 节流），
    节点附 space_name 标注所属空间。官方文档要点：
    - 节点接口用路径参数形式 GET /wiki/v2/spaces/{space_id}/nodes；
    - parent_node_token 不传返回顶层节点；传入则只返回该节点直属一级子节点
      （不会一次返回全部后代，深层遍历必须逐层懒加载）。
    """
    result: List[Dict[str, Any]] = []
    page_token = ""
    while True:
        params: Dict[str, Any] = {"page_size": 50}
        if parent_node_token:
            params["parent_node_token"] = parent_node_token
        if page_token:
            params["page_token"] = page_token
        data = (api_get(
            token, f"/wiki/v2/spaces/{space_id}/nodes", params=params,
            label=f"wiki_nodes:{space_id}").get("data") or {})
        for node in data.get("items", []):
            node["space_name"] = space_name
            result.append(node)
        page_token = data.get("page_token", "")
        if not page_token:
            break
        time.sleep(0.15)
    return result


# ========= 文件统计（GET /drive/v1/files/{file_token}/statistics） =========
# 统计落库 5 分钟内视为新鲜：重复点击直接读库，不触达飞书（该接口为特殊频控，
# 文档未给明确 QPS，按需查询 + 落库复用是最保守的调用方式）
_STATS_FRESH_SECONDS = 300
# 新版 docx 的 statistics file_type 官方枚举折叠未完全展示（已确认 doc/sheet/
# mindnote/bitable/wiki），按探测回退：先试官方枚举中的 doc，参数/不存在类错误
# 再试 docx，成功后按 file_token 记忆，同一文件后续点击不再重复探测
_docx_type_cache: Dict[str, str] = {}
_stats_probe_lock = threading.Lock()

# statistics 接口特有错误的中文提示（远端 code -> 提示）
_STATS_ERROR_HINTS = {
    1069602: "参数错误：file_token 与 file_type 组合不匹配"
             "（wiki 文档传 node_token + file_type=wiki，"
             "实测 obj_token + wiki 不被接受）",
    1069603: "无权限获取统计：当前用户可能无该文档权限，"
             "或租户未开启「文档访问记录」功能",
    1069604: "文档不存在：token 与 file_type 组合不匹配或文档已删除"
             "（wiki 文档传 node_token + file_type=wiki；"
             "或 obj_token + 真实类型如 docx）",
}


def _stats_hint(err_msg: str) -> str:
    """@description: 从 FeishuRemoteError 消息解析远端 code，附加中文排查提示。"""
    for code, hint in _STATS_ERROR_HINTS.items():
        if f"code={code}" in err_msg:
            return f"{err_msg}（提示：{hint}）"
    return err_msg


def _stats_fresh_row(user_id: str, file_token: str,
                     force: bool) -> Dict[str, Any] | None:
    """@description: 读最近一次落库的统计行；fetched_at 在 5 分钟内视为新鲜，
    直接返回库内数据（force=True 时跳过，用于前端「刷新」按钮）。
    """
    if force:
        return None
    rows = (supabase.table("feishu_file_statistics")
            .select("*").eq("owner_user_id", user_id)
            .eq("file_token", file_token)
            .order("fetched_at", desc=True).limit(1).execute().data)
    if not rows:
        return None
    row = rows[0]
    try:
        fetched = datetime.fromisoformat(
            str(row["fetched_at"]).replace("Z", "+00:00"))
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - fetched
                <= timedelta(seconds=_STATS_FRESH_SECONDS)):
            row["from_cache"] = True
            return row
    except (ValueError, TypeError, KeyError):
        return None
    return None


def file_statistics(user_id: str, file_token: str,
                    file_type_hint: str = "docx", force: bool = False
                    ) -> Dict[str, Any]:
    """@description: 按需获取单个文件的流量统计（uv/pv/点赞）并落库：
    - GET /drive/v1/files/{file_token}/statistics?file_type=...（user 身份，
      需 drive:drive.metadata:readonly，现有授权已包含）；
    - 落库行 5 分钟内直接复用（不触达飞书），force=True 强制回源；
    - file_type 由前端按来源传入：云盘行传 drive 的 type 字段（docx 走
      doc→docx 探测回退），wiki 行传 "wiki"（实测该枚举类型配的是节点的
      node_token，而非 obj_token——obj_token+wiki 会报 1069604）；
    - 成功后 upsert feishu_file_statistics（每人每 token 每类型一行，
      fetched_at 刷新，历史不做追加——统计口径为累计值快照）。
    """
    token = (file_token or "").strip()
    if not token:
        raise ValueError("file_token 不能为空")
    fresh = _stats_fresh_row(user_id, token, force)
    if fresh is not None:
        return fresh

    hint = (file_type_hint or "docx").strip().lower()
    if hint == "docx":
        with _stats_probe_lock:
            known = _docx_type_cache.get(token)
        candidates = [known] if known else ["doc", "docx"]
    else:
        candidates = [hint]

    access_token = get_user_token(user_id)
    stats: Dict[str, Any] = {}
    used_type = hint
    last_err: Exception | None = None
    for ft in candidates:
        try:
            data = api_get(
                access_token, f"/drive/v1/files/{token}/statistics",
                params={"file_type": ft}, label="file_statistics")
            stats = (data.get("data") or {}).get("statistics") or {}
            used_type = ft
            break
        except (FeishuAuthError, FeishuRateLimitError):
            raise  # 鉴权/频控与 file_type 无关，探测无意义，直接上抛
        except FeishuRemoteError as e:
            # 仅参数类错误（1069602）与不存在（1069604）值得换类型重试；
            # 权限类（1069603 等）换类型也解决不了，带提示直接抛出
            if "code=1069602" in str(e) or "code=1069604" in str(e):
                last_err = e
                continue
            raise FeishuRemoteError(_stats_hint(str(e))) from e
    if stats == {} and last_err is not None:
        raise FeishuRemoteError(_stats_hint(str(last_err))) from last_err

    if hint == "docx":
        with _stats_probe_lock:
            _docx_type_cache[token] = used_type

    row: Dict[str, Any] = {
        "owner_user_id": user_id,
        "file_token": token,
        "file_type": used_type,
        "uv": stats.get("uv"),
        "pv": stats.get("pv"),
        "like_count": stats.get("like_count"),
        "uv_today": stats.get("uv_today"),
        "pv_today": stats.get("pv_today"),
        "like_count_today": stats.get("like_count_today"),
        "stats_timestamp": stats.get("timestamp"),
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    (supabase.table("feishu_file_statistics")
     .upsert(row, on_conflict="owner_user_id,file_token,file_type").execute())
    row["from_cache"] = False
    return row


# ========= CLI 测试入口（不走网页鉴权/限流，直接验证飞书链路） =========
if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    arg = sys.argv[2] if len(sys.argv) > 2 else ""
    if cmd not in ("drive", "wiki", "stats") or (
            cmd == "wiki" and len(sys.argv) > 3):
        print("用法: python jobs/feishu_manager.py drive|wiki [space_id]|stats "
              "<file_token> [file_type]")
        print("说明: 取最近一次网页授权用户的凭证直接调用飞书接口，结果 JSON 输出")
        print("      wiki        拉「我的文档库」顶层节点（space_id=my_library）")
        print("      wiki <id>   拉指定空间的顶层节点")
        print("      stats <token> [type]  拉单个文件统计并落库，"
              "type 默认 docx（wiki 文档传 wiki + obj_token）")
        sys.exit(0)
    rows = (supabase.table("feishu_user_tokens").select("user_id")
            .neq("user_id", "__cli__")
            .order("updated_at", desc=True)
            .limit(1).execute().data)
    if not rows:
        print("落库中无用户凭证，请先在网页端完成飞书授权")
        sys.exit(1)
    try:
        user_id = rows[0]["user_id"]
        if cmd == "drive":
            items, cached = drive_files_for_user(user_id)
            origin = "缓存" if cached else "飞书实时"
            print(f"✅ {cmd} 成功（来源={origin}），{len(items)} 条：")
            print(json.dumps(items, ensure_ascii=False, indent=2))
        elif cmd == "wiki":
            items, cached = wiki_nodes_for_space(
                user_id, arg or "my_library")
            origin = "缓存" if cached else "飞书实时"
            print(f"✅ {cmd} 成功（来源={origin}），{len(items)} 条：")
            print(json.dumps(items, ensure_ascii=False, indent=2))
        elif cmd == "stats":
            ft = sys.argv[3] if len(sys.argv) > 3 else "docx"
            print("✅ 统计成功：", json.dumps(
                file_statistics(user_id, arg, ft, force=True),
                ensure_ascii=False, indent=2))
    except FeishuRateLimitError as e:
        print(f"⚠️ {e}")
        sys.exit(2)
    except Exception as e:
        print(f"❌ {type(e).__name__}: {e}")
        sys.exit(1)
