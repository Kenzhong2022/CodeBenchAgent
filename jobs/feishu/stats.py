"""飞书文件流量统计：GET /drive/v1/files/{file_token}/statistics（uv/pv/点赞）。

- 需 drive:drive.metadata:readonly（现有授权已包含）；
- 落库行 5 分钟内直接复用（不触达飞书，该接口为特殊频控，文档未给明确 QPS，
  按需查询 + 落库复用是最保守的调用方式），force=True 强制回源；
- file_type 由前端按来源传入：云盘行传 drive 的 type 字段（docx 走 doc→docx
  探测回退），wiki 行传 "wiki"（实测该枚举类型配的是节点的 node_token，
  而非 obj_token——obj_token+wiki 会报 1069604）；
- 成功后 upsert feishu_file_statistics（每人每 token 每类型一行，fetched_at
  刷新，历史不做追加——统计口径为累计值快照）。
"""
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

from db import supabase

from ._http import (
    FeishuAuthError,
    FeishuRateLimitError,
    FeishuRemoteError,
    api_get,
)
from .auth import get_user_token

# 统计落库 5 分钟内视为新鲜：重复点击直接读库，不触达飞书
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
    """@description: 按需获取单个文件的流量统计（uv/pv/点赞）并落库。
    成功后 upsert feishu_file_statistics；file_type 探测回退见模块 docstring。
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
