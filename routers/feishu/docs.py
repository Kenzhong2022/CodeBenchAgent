"""飞书文档路由：云盘与知识库（Wiki）列表、懒加载子级、单文件流量统计。

- GET /api/feishu-manager/drive/list：云盘根目录本人文档列表（owner_id 过滤）
- GET /api/feishu-manager/drive/children?folder_token=：文件夹直属子文件懒加载
  （前端展开文件夹行时按需调用）
- GET /api/feishu-manager/wiki/list：只使用节点接口
  GET /wiki/v2/spaces/my_library/nodes（「我的文档库」顶层节点），
  不再调用易触发用户级频控惩罚的 /wiki/v2/spaces 空间列表接口
- GET /api/feishu-manager/wiki/nodes?space_id=&parent_node_token=：
  某层级的直属子节点懒加载（前端展开 has_child 节点时按需调用，
  不做全量递归；接口同节点列表接口，仅追加 parent_node_token 参数）
- GET /api/feishu-manager/file-statistics?file_token=&file_type=&refresh=：
  单个文件流量统计（uv/pv/点赞），结果落库 feishu_file_statistics，
  5 分钟内复用；docx 类型自动探测回退 doc→docx

列表接口每用户每接口限流 1 次/8 秒（reject 模式入口拦截）；统计按 token
维度 3 秒窗口（手动点击驱动，浏览不同文件互不影响）。未授权 401、
飞书频控 429、远端错误 502。
"""
from fastapi import APIRouter, Depends, HTTPException, Request

from jobs.feishu._http import (
    FeishuAuthError,
    FeishuRateLimitError,
    FeishuRemoteError,
)
from jobs.feishu.docs import (
    drive_children_for_user,
    drive_files_for_user,
    wiki_nodes_for_space,
)
from jobs.feishu.stats import file_statistics

from routers._common import current_payload, current_user_id

from ._common import RateLimiter

router = APIRouter(
    prefix="/api/feishu-manager",
    tags=["后台-飞书文档"],
    # 切面鉴权：本 router 下所有端点统一在入口校验会话 Cookie，未登录 401
    dependencies=[Depends(current_payload)],
)

# 列表接口入口限流：同一登录用户对同一接口 8 秒内只放行 1 次，
# 前端连续刷新在入口即被拦截，不会穿透到飞书 API（防 99991400 频控）
_list_limiter = RateLimiter(8.0)
# 文件统计手动点击驱动：按 token 维度 3 秒窗口
_stats_limiter = RateLimiter(3.0)


@router.get("/drive/list")
def drive_list(request: Request, refresh: bool = False):
    """当前用户云盘根目录下的本人文档列表（owner_id 过滤）。
    refresh=true 跳过 2 分钟缓存强制回源飞书（前端点「刷新」按钮时）。"""
    user_id = current_user_id(request)
    _list_limiter.acquire(f"{user_id}:drive")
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
    user_id = current_user_id(request)
    if not folder_token:
        raise HTTPException(status_code=400, detail="缺少 folder_token")
    _list_limiter.acquire(f"{user_id}:drive_children")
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
    user_id = current_user_id(request)
    _list_limiter.acquire(f"{user_id}:wiki")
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
    user_id = current_user_id(request)
    if not space_id:
        raise HTTPException(status_code=400, detail="缺少 space_id")
    _list_limiter.acquire(f"{user_id}:wiki_nodes")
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
    user_id = current_user_id(request)
    if not file_token:
        raise HTTPException(status_code=400, detail="缺少 file_token")
    # 手动点击驱动：按 token 维度 3 秒窗口，浏览不同文件的统计互不影响
    _stats_limiter.acquire(f"{user_id}:file_stats:{file_token}")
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
