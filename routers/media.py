import posixpath
from typing import Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from postgrest.exceptions import APIError

from db import supabase
from routers._common import current_payload
from storage_key_codec import decode_display_name, encode_display_name

router = APIRouter(
    prefix="/api/admin/media",
    tags=["后台-媒体管理"],
    # 切面鉴权：本 router 下所有端点统一在入口校验会话 Cookie，未登录 401
    dependencies=[Depends(current_payload)],
)

# 固定使用公开读取的 media 桶：首访自动创建（幂等）
MEDIA_BUCKET = "media"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 与 Supabase Storage 单文件默认上限一致
ALLOWED_MIME_PREFIXES = ("image/", "video/", "audio/")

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
        # .keep 占位对象不展示（仅用于让文件夹在 Storage 中真实存在）
        if name == ".keep":
            continue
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
    for x in result:
        x["displayName"] = decode_display_name(x["name"])

    # 面包屑链路由后端组装：path 为导航用 prefix，name 为逐级解码后的展示名
    breadcrumbs = [{"path": "", "name": "media"}]
    parts = clean_prefix.split("/") if clean_prefix else []
    for index, part in enumerate(parts):
        breadcrumbs.append(
            {
                "path": "/".join(parts[: index + 1]) + "/",
                "name": decode_display_name(part),
            }
        )
    return {
        "ok": True,
        "prefix": folder_prefix,
        "items": folders + files,
        "breadcrumbs": breadcrumbs,
    }


def _list_all_objects(folder_prefix: str) -> list:
    """递归列出 folder_prefix 下全部对象 key（含子目录），返回完整路径列表。"""
    keys: list = []
    stack = [folder_prefix]
    while stack:
        current = stack.pop()
        offset = 0
        while True:
            try:
                page = supabase.storage.from_(MEDIA_BUCKET).list(
                    current, {"limit": 500, "offset": offset}
                )
            except APIError as e:
                raise HTTPException(
                    status_code=500, detail=f"读取媒体列表失败: {e.message}"
                )
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"读取媒体列表失败: {e}")
            if not page:
                break
            for item in page:
                name = item.get("name", "")
                if not name:
                    continue
                path = f"{current}{name}"
                # 无 metadata 的条目是子文件夹，继续下探；否则记为对象
                if item.get("metadata") is None:
                    stack.append(f"{path}/")
                else:
                    keys.append(path)
            if len(page) < 500:
                break
            offset += 500
    return keys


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
    new_key = encodedecode_display_name(new_name)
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


@router.post("/create-folder")
def create_folder(payload: dict = Body(...)):
    """创建文件夹：Storage 无真实目录，以上传 <文件夹>/.keep 占位对象实现。"""
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 120:
        raise HTTPException(status_code=400, detail="请提供 1-120 字符的文件夹名")
    if "/" in name:
        raise HTTPException(status_code=400, detail="文件夹名不能包含 /")
    path = f"{encodedecode_display_name(name)}/.keep"
    _ensure_bucket()
    try:
        supabase.storage.from_(MEDIA_BUCKET).upload(
            path,
            b"",
            {"content-type": "text/plain", "upsert": "false"},
        )
    except APIError as e:
        if "uplicate" in e.message or "lready exist" in e.message:
            raise HTTPException(status_code=400, detail="同名文件夹已存在")
        raise HTTPException(status_code=500, detail=f"创建文件夹失败: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"创建文件夹失败: {e}")
    return {"ok": True, "name": name, "path": path}


@router.post("/rename-folder")
def rename_folder(payload: dict = Body(...)):
    """文件夹重命名：递归移动该前缀下全部对象（含 .keep 占位）到新前缀。"""
    src = _sanitize_path(payload.get("from"))
    new_name = str(payload.get("to") or "").strip()
    if not new_name or len(new_name) > 120:
        raise HTTPException(status_code=400, detail="请提供 1-120 字符的名称")
    if "/" in new_name:
        raise HTTPException(status_code=400, detail="名称不能包含 /")
    new_key = encodedecode_display_name(new_name)
    parent = src.rpartition("/")[0]
    dst = f"{parent}/{new_key}" if parent else new_key
    if dst == src:
        raise HTTPException(status_code=400, detail="新名称与原名称相同")
    old_prefix = f"{src}/"
    new_prefix = f"{dst}/"
    _ensure_bucket()
    keys = _list_all_objects(old_prefix)
    if not keys:
        raise HTTPException(status_code=404, detail="文件夹不存在或为空")
    for key in keys:
        try:
            supabase.storage.from_(MEDIA_BUCKET).move(
                key, new_prefix + key[len(old_prefix):]
            )
        except APIError as e:
            raise HTTPException(
                status_code=500, detail=f"重命名失败: {e.message}（{key}）"
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"重命名失败: {e}（{key}）")
    return {"ok": True, "path": dst, "displayName": new_name}


@router.post("/delete-folder")
def delete_folder(payload: dict = Body(...)):
    """删除文件夹：递归删除该前缀下全部对象（含 .keep 占位）。"""
    path = _sanitize_path(payload.get("path"))
    _ensure_bucket()
    keys = _list_all_objects(f"{path}/")
    if not keys:
        raise HTTPException(status_code=404, detail="文件夹不存在或已为空")
    try:
        removed = supabase.storage.from_(MEDIA_BUCKET).remove(keys)
    except APIError as e:
        raise HTTPException(status_code=500, detail=f"删除失败: {e.message}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"删除失败: {e}")
    return {"ok": True, "removed": len(removed or [])}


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
    path = f"{folder_prefix}{encodedecode_display_name(filename)}"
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
