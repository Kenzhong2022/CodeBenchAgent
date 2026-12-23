"""小红书帖子后台接口：列表 / 详情 / 创建 / 更新 / 软删除。

表 public.xhs_posts 已开启 RLS 且无 policy（仅 service key 可访问）；
数据库不会自动维护 updated_at，由本模块在更新 / 删除时显式写入 UTC 时间。
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from postgrest.exceptions import APIError

from db import supabase
from routers._common import current_payload

router = APIRouter(
    prefix="/api/admin/xhs-posts",
    tags=["后台-小红书帖子"],
    # 切面鉴权：本 router 下所有端点统一在入口校验会话 Cookie，未登录 401
    dependencies=[Depends(current_payload)],
)

# 列表轻量列：正文与图集仅在详情返回
LIST_COLUMNS = (
    "id,title,cover_url,author_nickname,author_avatar_url,like_count,created_at"
)
FULL_COLUMNS = (
    "id,title,content,cover_url,images,author_nickname,"
    "author_avatar_url,like_count,created_at,updated_at"
)

TITLE_MAX_LEN = 64
NICKNAME_MAX_LEN = 50


def _utc_now() -> str:
    """当前 UTC 时间（ISO 字符串），用于显式维护 updated_at。"""
    return datetime.now(timezone.utc).isoformat()


def _require_text(payload: dict, key: str, label: str,
                  max_len: Optional[int] = None) -> str:
    """必填字符串字段：非空且满足长度上限。"""
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail=f"请提供{label}")
    text = value.strip()
    if max_len is not None and len(text) > max_len:
        raise HTTPException(status_code=400,
                            detail=f"{label}不能超过 {max_len} 个字符")
    return text


def _nullable_text(payload: dict, key: str, label: str) -> Optional[str]:
    """可空字符串字段：缺省或 null 返回 None，其余必须为字符串。"""
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"{label}必须为字符串")
    return value.strip()


def _validate_images(images) -> list:
    """图集为 jsonb 数组：客户端传 JSON 数组，由 postgrest 负责序列化落库。"""
    if not isinstance(images, list):
        raise HTTPException(status_code=400, detail="images 必须为数组")
    return images


def _parse_like_count(value) -> int:
    """点赞数：非负整数（排除 bool，bool 是 int 子类）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HTTPException(status_code=400, detail="like_count 必须为非负整数")
    return value


def _build_changes(payload: dict) -> dict:
    """提取 payload 中出现的字段（创建与更新共用），返回经校验的字段字典。"""
    changes: dict = {}
    if "title" in payload:
        changes["title"] = _require_text(payload, "title", "标题", TITLE_MAX_LEN)
    if "cover_url" in payload:
        changes["cover_url"] = _require_text(payload, "cover_url", "封面链接")
    if "author_nickname" in payload:
        changes["author_nickname"] = _require_text(
            payload, "author_nickname", "作者昵称", NICKNAME_MAX_LEN)
    if "content" in payload:
        changes["content"] = _nullable_text(payload, "content", "正文")
    if "images" in payload and payload["images"] is not None:
        changes["images"] = _validate_images(payload["images"])
    if "author_avatar_url" in payload:
        changes["author_avatar_url"] = _nullable_text(
            payload, "author_avatar_url", "作者头像链接")
    if "like_count" in payload and payload["like_count"] is not None:
        changes["like_count"] = _parse_like_count(payload["like_count"])
    return changes


@router.get("")
def list_posts(offset: int = 0, limit: int = 20):
    """分页列表：未删除帖子按创建时间倒序，仅返回轻量列。"""
    offset = max(0, offset)
    limit = max(1, min(limit, 50))
    try:
        total = (
            supabase.table("xhs_posts")
            .select("id", count="exact", head=True)
            .eq("is_deleted", False)
            .execute().count
        ) or 0
        rows = (
            supabase.table("xhs_posts")
            .select(LIST_COLUMNS)
            .eq("is_deleted", False)
            .order("created_at", desc=True)
            .range(offset, offset + limit - 1)
            .execute().data
        )
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"获取帖子列表失败: {e.message}")
    return {"items": rows or [], "total": total}


@router.get("/{post_id}")
def get_post(post_id: int):
    """帖子详情：完整字段；不存在或已删除返回 404。"""
    try:
        rows = (
            supabase.table("xhs_posts")
            .select(FULL_COLUMNS)
            .eq("id", post_id)
            .eq("is_deleted", False)
            .limit(1)
            .execute().data
        )
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"获取帖子详情失败: {e.message}")
    if not rows:
        raise HTTPException(status_code=404, detail="帖子不存在")
    return {"post": rows[0]}


@router.post("")
def create_post(payload: dict = Body(...)):
    """创建帖子：title / cover_url / author_nickname 必填，其余选填。"""
    changes = _build_changes(payload)
    missing = [
        label
        for key, label in (("title", "标题"), ("cover_url", "封面链接"),
                           ("author_nickname", "作者昵称"))
        if key not in changes
    ]
    if missing:
        raise HTTPException(status_code=400, detail=f"请提供{'、'.join(missing)}")
    changes.setdefault("images", [])
    try:
        rows = (
            supabase.table("xhs_posts")
            .insert(changes)
            .select(FULL_COLUMNS)
            .execute().data
        )
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"创建帖子失败: {e.message}")
    if not rows:
        raise HTTPException(status_code=500, detail="创建帖子失败")
    return {"post": rows[0]}


@router.put("/{post_id}")
def update_post(post_id: int, payload: dict = Body(...)):
    """局部更新帖子：仅接受 body 中出现的字段，并显式刷新 updated_at（UTC）。"""
    changes = _build_changes(payload)
    if not changes:
        raise HTTPException(status_code=400, detail="请提供要更新的字段")
    changes["updated_at"] = _utc_now()
    try:
        rows = (
            supabase.table("xhs_posts")
            .update(changes)
            .eq("id", post_id)
            .eq("is_deleted", False)
            .select(FULL_COLUMNS)
            .execute().data
        )
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"更新帖子失败: {e.message}")
    if not rows:
        raise HTTPException(status_code=404, detail="帖子不存在")
    return {"post": rows[0]}


@router.delete("/{post_id}")
def delete_post(post_id: int):
    """软删除帖子：置 is_deleted 并刷新 updated_at（UTC）。"""
    try:
        rows = (
            supabase.table("xhs_posts")
            .update({"is_deleted": True, "updated_at": _utc_now()})
            .eq("id", post_id)
            .eq("is_deleted", False)
            .select("id")
            .execute().data
        )
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"删除帖子失败: {e.message}")
    if not rows:
        raise HTTPException(status_code=404, detail="帖子不存在")
    return {"ok": True}
