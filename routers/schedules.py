"""文档定时总结任务接口：保存 / 列表 / 启停 / 删除。

任务内容固定为 AI 总结（agents.summarizer.summarize_doc，总结链接根文档），
触发时刻由 jobs.scheduler 的每分钟扫描器根据 frequency/time 判定，
时区固定 Asia/Shanghai。身份一律从会话 Cookie（cb_token）解析，前端不传用户 id。
"""
import re

from fastapi import APIRouter, Body, HTTPException, Request
from postgrest.exceptions import APIError

from agents.llm import ALLOWED_MODELS
from db import supabase
from jobs.feishu.report import get_token, list_subtree_nodes, parse_wiki_link
from security import SESSION_COOKIE, decode_session_token

router = APIRouter(prefix="/api/reports/schedules", tags=["后台-定时总结任务"])

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")


def _current_user_id(request: Request) -> str:
    """@describe: 从会话 Cookie 解析当前登录用户 id；未登录 / 过期返回 401。"""
    token = request.cookies.get(SESSION_COOKIE)
    payload = decode_session_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return payload["sub"]


def _validate(payload: dict) -> dict:
    """@describe: 校验并规范化定时任务字段，返回落库用的字段字典。"""
    frequency = payload.get("frequency")
    if frequency not in ("daily", "weekly", "monthly"):
        raise HTTPException(status_code=400,
                            detail="frequency 仅支持 daily/weekly/monthly")
    time_str = (payload.get("time") or "").strip()
    if not TIME_RE.match(time_str):
        raise HTTPException(status_code=400, detail="time 需为 HH:mm 格式")
    model = (payload.get("model") or "").strip()
    if model not in ALLOWED_MODELS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的模型 {model}，可选: {', '.join(ALLOWED_MODELS)}")
    weekday = payload.get("weekday")
    month_day = payload.get("month_day")
    if frequency == "weekly":
        if not isinstance(weekday, int) or not 1 <= weekday <= 7:
            raise HTTPException(
                status_code=400, detail="weekly 需提供 weekday（1~7，周一为 1）")
        month_day = None
    elif frequency == "monthly":
        if not isinstance(month_day, int) or not 1 <= month_day <= 28:
            raise HTTPException(
                status_code=400, detail="monthly 需提供 month_day（1~28）")
        weekday = None
    else:
        weekday = month_day = None
    return {"task_type": "summary", "model": model, "frequency": frequency,
            "time": time_str, "weekday": weekday, "month_day": month_day,
            "enabled": bool(payload.get("enabled", True))}


@router.post("")
def save_schedule(request: Request, payload: dict = Body(...)):
    """保存当前用户的定时总结任务（同链接覆盖更新，同用户同链接唯一）。

    入参：{"wiki_url": "...", "model": "...", "frequency": "daily|weekly|monthly",
    "time": "HH:mm", "weekday": 1~7(仅 weekly), "month_day": 1~28(仅 monthly),
    "enabled": bool}
    """
    user_id = _current_user_id(request)
    wiki_url = (payload.get("wiki_url") or "").strip()
    if not wiki_url:
        raise HTTPException(status_code=400, detail="缺少 wiki_url 参数")
    row = {"user_id": user_id, "wiki_url": wiki_url, **_validate(payload)}
    # 标题：前端（文档列表行）可传，缺失时回退拉取历史（同用户同链接已落库）
    title_input = (payload.get("title") or "").strip()
    if title_input:
        row["title"] = title_input
    else:
        try:
            hist = (supabase.table("report_fetch_history").select("title")
                    .eq("user_id", user_id).eq("wiki_url", wiki_url)
                    .limit(1).execute().data)
            row["title"] = (hist or [{}])[0].get("title")
        except APIError:
            row["title"] = None
    try:
        supabase.table("report_schedules").upsert(
            row, on_conflict="user_id,wiki_url").execute()
    except APIError as e:
        raise HTTPException(status_code=502, detail=f"保存定时任务失败: {e}")
    return {"ok": True}


def _filter_by_wiki_url(target: str, rows: list[dict]) -> list[dict]:
    """@describe: 只保留与 target 链接一致、或任务文档位于其子树内的任务。

    子树集合由 list_subtree_nodes BFS 拉取（含链接自身，精确匹配因此被覆盖）；
    飞书遍历失败时降级为仅精确匹配该链接。
    """
    subtree: set[str] = set()
    try:
        _, nodes = list_subtree_nodes(get_token(), parse_wiki_link(target))
        subtree = {n["node_token"] for n in nodes}
    except Exception as e:
        print(f"WARN 定时任务子树遍历失败，降级为精确匹配: {e}")
    return [
        r for r in rows
        if r.get("wiki_url") == target
        or parse_wiki_link(r.get("wiki_url") or "") in subtree
    ]


@router.get("")
def list_schedules(request: Request, wiki_url: str | None = None):
    """当前用户的定时总结任务（创建时间倒序）。

    可选 wiki_url：只返回与该链接一致、或任务文档位于该链接子树内的任务
    （过滤逻辑在后端完成，前端只做展示）；不传则返回全部任务。
    """
    user_id = _current_user_id(request)
    try:
        rows = (supabase.table("report_schedules")
                .select("id,wiki_url,title,task_type,model,frequency,time,"
                        "weekday,month_day,enabled,last_run_at,created_at")
                .eq("user_id", user_id)
                .order("created_at", desc=True).execute().data)
    except APIError:
        rows = None
    result = rows or []
    if wiki_url and wiki_url.strip():
        result = _filter_by_wiki_url(wiki_url.strip(), result)
    return {"ok": True, "schedules": result}


@router.put("/{schedule_id}")
def set_schedule_enabled(request: Request, schedule_id: str,
                         payload: dict = Body(...)):
    """启用 / 停用一条定时任务（仅允许操作本人任务）。"""
    user_id = _current_user_id(request)
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled 需为布尔值")
    try:
        result = (supabase.table("report_schedules")
                  .update({"enabled": enabled})
                  .eq("id", schedule_id).eq("user_id", user_id).execute())
    except APIError as e:
        raise HTTPException(status_code=502, detail=f"更新定时任务失败: {e}")
    if not result.data:
        raise HTTPException(status_code=404, detail="任务不存在或无权操作")
    return {"ok": True}


@router.delete("/{schedule_id}")
def delete_schedule(request: Request, schedule_id: str):
    """删除一条定时任务（仅允许操作本人任务）。"""
    user_id = _current_user_id(request)
    try:
        result = (supabase.table("report_schedules").delete()
                  .eq("id", schedule_id).eq("user_id", user_id).execute())
    except APIError as e:
        raise HTTPException(status_code=502, detail=f"删除定时任务失败: {e}")
    if not result.data:
        raise HTTPException(status_code=404, detail="任务不存在或无权操作")
    return {"ok": True}
