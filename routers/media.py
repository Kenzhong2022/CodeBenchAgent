import base64
import posixpath
import re
from typing import Optional

from fastapi import APIRouter, Body, File, Form, HTTPException, UploadFile
from postgrest.exceptions import APIError

from db import supabase

router = APIRouter(prefix="/api/admin/media", tags=["后台-媒体管理"])

# 固定使用公开读取的 media 桶：首访自动创建（幂等）
MEDIA_BUCKET = "media"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 与 Supabase Storage 单文件默认上限一致
ALLOWED_MIME_PREFIXES = ("image/", "video/", "audio/")
# Supabase Storage 的 key 校验（InvalidKey）不接受中文等非 ASCII 字符：
# 对象 key 只允许字母 / 数字 / 点 / 下划线 / 中划线
UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
# 含非安全字符的原始文件名编码为 base64url 存入 key，前缀 n_ 标记；
# base64url 的字母表（含 - 与 _）是 Storage 合法字符集的子集，必定通过校验
KEY_PREFIX = "n_"

_bucket_ready = False


def _sanitize_path(path: Optional[str]) -> str:
    """清洗对象路径：拒绝空路径与目录穿越，返回规范化相对路径。"""
    if not isinstance(path, str) or not path.strip():
        raise HTTPException(status_code=400, detail="路径不能为空")
    parts = [p for p in path.strip().split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise HTTPException(status_code=400, detail="路径不合法")
    return "/".join(parts)


def _ensure_bucket() -> None:
    """确保 media 桶存在（公开读取）；进程内只检查一次。"""
    global _bucket_ready
    if _bucket_ready:
        return
    try:
        buckets = supabase.storage.list_buckets()
        if not any(b.name == MEDIA_BUCKET for b in buckets):
            supabase.storage.create_bucket(MEDIA_BUCKET, options={"public": True})
    except APIError as e:
        # RLS 拒绝通常意味着 SUPABASE_SERVICE_KEY 是 publishable 级别，
        # 无建桶权限：提示换用 secret 级密钥或手动建桶
        if "security policy" in e.message or e.code == "42501":
            raise HTTPException(
                status_code=500,
                detail=(
                    f"自动创建 {MEDIA_BUCKET} 桶被拒绝：当前 Supabase key 无建桶权限"
                    "（sb_publishable_ 开头为发布密钥）。请在 .env 中改用 sb_secret_ 或"
                    " service_role 密钥，或在 Supabase Dashboard → Storage 手动创建公开桶"
                ),
            )
        raise HTTPException(status_code=500, detail=f"存储桶检查失败: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"存储桶检查失败: {e}")
    _bucket_ready = True


def _public_url(path: str) -> str:
    return supabase.storage.from_(MEDIA_BUCKET).get_public_url(path)


def _object_key(display_name: str) -> str:
    """由展示名推导 Storage 对象 key：纯安全字符的名称原样使用；
    含中文等字符的名称整体 base64url 编码（前缀 n_ 标记）。
    编码是单射：同名文件得到同一个 key，天然实现同名覆盖。"""
    if not UNSAFE_KEY_CHARS.search(display_name):
        return display_name
    encoded = base64.urlsafe_b64encode(display_name.encode("utf-8")).decode("ascii")
    return KEY_PREFIX + encoded.rstrip("=")


def _display_name(key: str) -> str:
    """由 key 还原展示名：n_ 前缀的 key 解码 base64url，其余原样返回。"""
    if key.startswith(KEY_PREFIX):
        blob = key[len(KEY_PREFIX):]
        try:
            padded = blob + "=" * (-len(blob) % 4)
            return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        except Exception:
            pass
    return key


@router.get("")
def list_objects(prefix: str = ""):
    """列出 prefix（文件夹路径）下的文件与子文件夹。"""
    clean_prefix = _sanitize_path(prefix) if prefix.strip() else ""
    folder_prefix = f"{clean_prefix}/" if clean_prefix else ""
    _ensure_bucket()
    try:
        items = supabase.storage.from_(MEDIA_BUCKET).list(
            folder_prefix, {"limit": 500, "offset": 0}
        )
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"读取媒体列表失败: {e.message}")

    result = []
    for item in items:
        name = item.get("name", "")
        # 无 metadata 的条目是文件夹（storage list 约定）
        metadata = item.get("metadata")
        is_folder = metadata is None
        path = f"{folder_prefix}{name}"
        entry = {
            "name": name,
            "path": path,
            "isFolder": is_folder,
            "updatedAt": item.get("updated_at"),
        }
        if not is_folder:
            entry["size"] = int(metadata.get("size", 0))
            entry["mimetype"] = metadata.get("mimetype", "")
            entry["publicUrl"] = _public_url(path)
        result.append(entry)

    # 文件夹在前，文件按更新时间倒序
    folders = [x for x in result if x["isFolder"]]
    files = sorted(
        [x for x in result if not x["isFolder"]],
        key=lambda x: str(x.get("updatedAt") or ""),
        reverse=True,
    )
    # 展示名由 key 就地还原（中文名以编码形式存于 key）
    for x in files:
        x["displayName"] = _display_name(x["name"])
    return {"ok": True, "prefix": folder_prefix, "items": folders + files}


@router.post("/rename")
def rename_object(payload: dict = Body(...)):
    """重命名（变更展示名）：中文名直接支持；存储 key 由新名重编码，
    通过 storage move 落位（公开链接随之更新）。"""
    src = _sanitize_path(payload.get("from"))
    new_name = str(payload.get("to") or "").strip()
    if not new_name or len(new_name) > 120:
        raise HTTPException(status_code=400, detail="请提供 1-120 字符的名称")
    if "/" in new_name:
        raise HTTPException(status_code=400, detail="名称不能包含 /")
    new_key = _object_key(new_name)
    dst_dir = src.rpartition("/")[0]
    dst = f"{dst_dir}/{new_key}" if dst_dir else new_key
    if dst == src:
        raise HTTPException(status_code=400, detail="新名称与原名称相同")
    _ensure_bucket()
    try:
        supabase.storage.from_(MEDIA_BUCKET).move(src, dst)
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"重命名失败: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"重命名失败: {e}")
    return {
        "ok": True,
        "path": dst,
        "displayName": new_name,
        "publicUrl": _public_url(dst),
    }


@router.post("/delete")
def delete_objects(payload: dict = Body(...)):
    """批量删除对象。"""
    paths = payload.get("paths")
    if not isinstance(paths, list) or not paths:
        raise HTTPException(status_code=400, detail="请提供要删除的路径")
    cleaned = [_sanitize_path(p) for p in paths]
    _ensure_bucket()
    try:
        removed = supabase.storage.from_(MEDIA_BUCKET).remove(cleaned)
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"删除失败: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"删除失败: {e}")
    return {"ok": True, "removed": len(removed or [])}


@router.post("/upload-file")
async def upload_file(file: UploadFile = File(...), prefix: str = Form("")):
    """上传媒体文件（multipart）：仅允许图片 / 视频 / 音频，同名覆盖。"""
    clean_prefix = _sanitize_path(prefix) if prefix.strip() else ""
    folder_prefix = f"{clean_prefix}/" if clean_prefix else ""
    mime = (file.content_type or "").lower()
    if not mime.startswith(ALLOWED_MIME_PREFIXES):
        raise HTTPException(status_code=400, detail="仅支持图片、视频、音频文件")
    data = await file.read()
    if len(data) == 0:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="文件超过 50MB 上限")

    # 只保留文件名本身，避免路径注入；展示名编码为合法 key（中文名无损）
    filename = posixpath.basename(file.filename or "")
    filename = filename.replace("\\", "_").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="文件名不合法")
    path = f"{folder_prefix}{_object_key(filename)}"
    _ensure_bucket()
    try:
        supabase.storage.from_(MEDIA_BUCKET).upload(
            path,
            data,
            # storage3 的 file_options 值需为字符串（bool 会触发 encode 报错）
            {"content-type": mime, "upsert": "true"},
        )
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"上传失败: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"上传失败: {e}")
    return {"ok": True, "path": path, "publicUrl": _public_url(path)}
