"""日报任务接口：更新单篇快照（导出 PDF 落桶落库）、读快照记录。

触发与 CLI 共享 jobs.feishu.report.sync_doc_snapshot；本路由只做转发与查询。
登录鉴权由 router 级切面统一完成（会话 Cookie，cb_token），前端不传用户 id。
"""
from fastapi import APIRouter, Body, Depends, HTTPException
from postgrest.exceptions import APIError

from db import supabase
from jobs.feishu.report import parse_wiki_link, sync_doc_snapshot
from routers._common import current_payload

router = APIRouter(
    prefix="/api/reports",
    tags=["后台-日报"],
    dependencies=[Depends(current_payload)],
)


@router.post("/snapshots")
def update_snapshots(payload: dict = Body(...)):
    """更新单篇文档快照：导出 PDF 上传桶并落库（revision 未变则跳过）。

    入参：{"doc_id": "..."} 或 {"wiki_node_token": "..."}（支持传完整 wiki 链接）
    """
    doc_id = (payload.get("doc_id") or "").strip()
    link = (payload.get("wiki_node_token") or payload.get("wiki_url") or "").strip()
    if not doc_id and not link:
        raise HTTPException(status_code=400,
                            detail="缺少 doc_id 或 wiki_node_token 参数")
    try:
        result = (sync_doc_snapshot(doc_id=doc_id) if doc_id
                  else sync_doc_snapshot(parse_wiki_link(link)))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"更新快照失败: {e}")
    return {"ok": True, "count": 1, "results": [result]}


@router.get("/snapshots/{doc_id}")
def get_snapshot(doc_id: str):
    """读某篇文档最近一次带 PDF 产物的成功快照（直链 + revision + 时间），供前端查看。

    只取 files.pdf_url 非空的记录——历史 md 时代记录不参与。
    """
    try:
        rows = (supabase.table("report_records").select(
            "id,doc_title,revision,files,started_at")
            .eq("doc_id", doc_id).eq("status", "success")
            .order("started_at", desc=True).limit(10).execute().data)
    except APIError:
        rows = None
    with_pdf = [r for r in rows or [] if (r.get("files") or {}).get("pdf_url")]
    if not with_pdf:
        raise HTTPException(status_code=404,
                            detail="该文档还没有 PDF 快照记录，先点击「更新快照」生成")

    run = with_pdf[0]
    return {"ok": True, "doc_id": doc_id,
            "current": {"record_id": run["id"], "title": run.get("doc_title"),
                        "revision": run.get("revision"),
                        "pdf_url": (run.get("files") or {}).get("pdf_url"),
                        "started_at": run.get("started_at")}}


@router.get("/records")
def list_records(limit: int = 20):
    """最近的运行记录（状态 / 产物路径）。"""
    rows = supabase.table("report_records").select(
        "id,doc_id,doc_title,revision,status,files,error,started_at,finished_at"
    ).order("started_at", desc=True).limit(min(limit, 100)).execute().data
    return {"ok": True, "runs": rows}
