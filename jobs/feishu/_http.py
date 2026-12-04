"""飞书 HTTP 基建：环境常量、错误三件套、进程内缓存、频控冷却与 API 封装。

所有飞书 API 调用统一走 api_get / api_post_json：

- code=0 直接返回；
- 频控（99991400）：立即抛 FeishuRateLimitError（携带 reset 恢复秒数），
  本层自身不重试——频控窗口为分钟级，重试只会继续消耗配额；业务层用
  call_with_rate_limit_wait 按「限流恢复秒数」在请求内原地等待后自动重试，
  前端一次请求即可等到数据；控频由业务缓存（2~5 分钟 TTL）与路由层入口
  限流（1 次/8 秒）共同负责；
- 鉴权失效：强制续期换新 token 后重试一次，仍失效抛 FeishuAuthError；
- 其余远端错误抛 FeishuRemoteError（带 code 与 msg）。
"""
import logging
import os
import threading
import time
from typing import Any, Dict

import requests
from dotenv import load_dotenv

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
# 业务数据缓存 TTL（秒）：文件/每空间节点 2 分钟
_CACHE_TTL = {"wiki_nodes": 120, "drive_files": 120}
# 频控负缓存时长（秒）：命中频控后的冷却期内，该用户请求直接失败返回，
# 不再触达飞书 API（被拒绝的请求也可能计入配额，持续重试会让窗口永远无法重置）
_RATE_LIMIT_COOLDOWN_SECONDS = 30

# 关键事件日志（频控 / 冷却）输出到后端终端，便于排查配额问题
logger = logging.getLogger("feishu")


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


# _force_refresh_by_token 延迟导入避免与 auth 模块循环依赖：
# api_get（本模块）鉴权失效时需要按 token 反查凭证行续期（实现在 auth.py）
def _force_refresh_by_token(access_token: str) -> str | None:
    from .auth import _force_refresh_by_token as _refresh
    return _refresh(access_token)
