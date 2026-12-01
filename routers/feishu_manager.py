"""飞书管理路由（用户身份 user_access_token，按登录用户落库隔离）。

- GET /api/feishu-manager/drive/list、/wiki/list：业务列表（会话鉴权，
  每用户每接口限流 1 次/8 秒；未授权 401、飞书频控 429、远端错误 502）
- GET /api/feishu-manager/drive/children?folder_token=：云盘文件夹下的
  本人文件懒加载（前端展开文件夹行时按需调用）
- GET /api/feishu-manager/wiki/list：只使用节点接口
  GET /wiki/v2/spaces/my_library/nodes（「我的文档库」顶层节点），
  不再调用易触发用户级频控惩罚的 /wiki/v2/spaces 空间列表接口
- GET /api/feishu-manager/wiki/nodes?space_id=&parent_node_token=：
  某层级的直属子节点懒加载（前端展开 has_child 节点时按需调用，
  不做全量递归；接口同节点列表接口，仅追加 parent_node_token 参数）
- GET /api/feishu-manager/file-statistics?file_token=&file_type=&refresh=：
  单个文件流量统计（uv/pv/点赞），前端「统计」按钮按需调用，结果落库
  feishu_file_statistics，5 分钟内复用；docx 类型自动探测回退 doc→docx
- GET /api/feishu-manager/oauth/start：生成带 state 的飞书授权链接（前端跳转用）
- POST /api/feishu-manager/oauth/exchange：飞书回调后凭 code+state 换 token 落库
  （成功后清空该用户业务缓存）
- GET /api/feishu-manager/auth/status：当前用户是否已授权（前端展示用）

redirect_uri 由前端 origin 决定（转发层透传），需在飞书后台「重定向 URL」
白名单登记，如 http://localhost:3000/api/admin/feishu-manager/oauth/callback。
"""
import threading
import time

from fastapi import APIRouter, HTTPException, Request

from jobs.feishu_manager import (
    FeishuAuthError,
    FeishuRateLimitError,
    FeishuRemoteError,
    _save_token_row,
    build_authorize_url,
    consume_oauth_state,
    create_oauth_state,
    drive_children_for_user,
    drive_files_for_user,
    exchange_code,
    file_statistics,
    get_user_openid,
    invalidate_user_cache,
    is_authorized,
    wiki_nodes_for_space,
)
from security import SESSION_COOKIE, decode_session_token

router = APIRouter(prefix="/api/feishu-manager", tags=["后台-飞书管理"])

# 接口限流：同一登录用户对同一接口 8 秒内只放行 1 次，
# 前端连续刷新在入口即被拦截，不会穿透到飞书 API（防 99991400 频控）
_RATE_WINDOW_SECONDS = 8.0
_rl_lock = threading.Lock()
# key = "user_id:endpoint"，value = 上次放行的 monotonic 时间戳
_rl_last: dict[str, float] = {}


def _check_rate_limit(user_id: str, endpoint: str,
                      window_seconds: float = _RATE_WINDOW_SECONDS) -> None:
    """@description: 用户维度滑动窗口限流；窗口内重复请求抛 429。
    进程内内存实现（单实例够用），多实例部署时再换集中式存储。
    window_seconds 可为特定端点配置更短窗口（如手动点击驱动的统计查询）。
    """
    key = f"{user_id}:{endpoint}"
    now = time.monotonic()
    with _rl_lock:
        last = _rl_last.get(key, 0.0)
        if now - last < window_seconds:
            wait = int(window_seconds - (now - last)) + 1
            raise HTTPException(
                status_code=429, detail=f"请求过于频繁，请 {wait} 秒后再试")
        _rl_last[key] = now


def _current_user_id(request: Request) -> str:
    """@describe: 从会话 Cookie 解析当前登录用户 id；未登录 / 过期返回 401。"""
    token = request.cookies.get(SESSION_COOKIE)
    payload = decode_session_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return payload["sub"]


def _origin_of(request: Request) -> str:
    """@description: 回调地址的前端 origin（转发层透传或按请求头推导）。"""
    origin = request.query_params.get("origin") or request.headers.get("origin")
    return (origin or "").rstrip("/")


@router.get("/drive/list")
def drive_list(request: Request, refresh: bool = False):
    """当前用户云盘根目录下的本人文档列表（owner_id 过滤）。
    refresh=true 跳过 2 分钟缓存强制回源飞书（前端点「刷新」按钮时）。"""
    user_id = _current_user_id(request)
    _check_rate_limit(user_id, "drive")
    try:
        items, cached = drive_files_for_user(user_id, force=refresh)
        return {"ok": True, "items": items, "cached": cached}
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"Drive 业务错误: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")


@router.get("/drive/children")
def drive_children(request: Request, folder_token: str = "",
                   refresh: bool = False):
    """云盘文件夹下的本人文件（懒加载）：前端展开文件夹行时按需调用。
    jobs 层按 (user, folder) 带 2 分钟缓存；refresh=true 强制回源。
    """
    user_id = _current_user_id(request)
    if not folder_token:
        raise HTTPException(status_code=400, detail="缺少 folder_token")
    _check_rate_limit(user_id, "drive_children")
    try:
        items, cached = drive_children_for_user(user_id, folder_token,
                                                force=refresh)
        return {"ok": True, "items": items, "cached": cached}
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"Drive 业务错误: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")


@router.get("/wiki/list")
def wiki_list(request: Request, refresh: bool = False):
    """「我的文档库」顶层节点列表：直接用节点接口
    GET /wiki/v2/spaces/my_library/nodes（jobs 层按 (user, space) 带
    2 分钟缓存），不经过 /wiki/v2/spaces 空间列表。
    refresh=true 跳过缓存强制回源飞书（前端点「刷新」按钮时）。
    """
    user_id = _current_user_id(request)
    _check_rate_limit(user_id, "wiki")
    try:
        items, cached = wiki_nodes_for_space(user_id, "my_library",
                                             force=refresh)
        return {"ok": True, "items": items, "cached": cached}
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"Wiki 业务错误: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")


@router.get("/wiki/nodes")
def wiki_nodes(request: Request, space_id: str = "",
               parent_node_token: str = "", refresh: bool = False):
    """某层级的直属子节点（懒加载）：space_id 必填（个人库可传 my_library），
    parent_node_token 传入则只返回该节点直属一级子节点。
    jobs 层按 (user, space, parent) 带 2 分钟缓存；refresh=true 强制回源。
    """
    user_id = _current_user_id(request)
    if not space_id:
        raise HTTPException(status_code=400, detail="缺少 space_id")
    _check_rate_limit(user_id, "wiki_nodes")
    try:
        items, cached = wiki_nodes_for_space(
            user_id, space_id,
            parent_node_token=parent_node_token or None, force=refresh)
        return {"ok": True, "items": items, "cached": cached}
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"Wiki 业务错误: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")


@router.get("/file-statistics")
def file_statistics_view(request: Request, file_token: str = "",
                         file_type: str = "docx", refresh: bool = False):
    """单个文件流量统计（uv/pv/点赞，antd Statistic 弹窗展示）：
    前端点「统计」按钮时按需调用；jobs 层落库 feishu_file_statistics，
    5 分钟内重复点击直接读库不触达飞书（refresh=true 强制回源）。
    file_type：云盘行传 drive 的 type（docx 自动探测回退 doc→docx），
    wiki 行固定传 "wiki"（实测该类型配 node_token，obj_token 会报 1069604）。
    """
    user_id = _current_user_id(request)
    if not file_token:
        raise HTTPException(status_code=400, detail="缺少 file_token")
    # 手动点击驱动：按 token 维度 3 秒窗口，浏览不同文件的统计互不影响
    _check_rate_limit(user_id, f"file_stats:{file_token}", 3.0)
    try:
        row = file_statistics(user_id, file_token, file_type, force=refresh)
        return {"ok": True, **row}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"统计接口业务错误: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")


@router.get("/auth/status")
def auth_status(request: Request):
    """当前用户是否已授权（前端决定展示「已授权」还是「去授权」按钮）。"""
    return {"ok": True, "authorized": is_authorized(_current_user_id(request))}


@router.get("/oauth/start")
def oauth_start(request: Request):
    """生成飞书授权链接（带一次性 state 防 CSRF），前端跳转用。"""
    user_id = _current_user_id(request)
    origin = _origin_of(request)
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
    user_id = _current_user_id(request)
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
