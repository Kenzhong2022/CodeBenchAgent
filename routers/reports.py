"""日报任务接口：拉取文档列表、更新单篇快照（导出 PDF 落桶落库）、最近两次快照对比。

触发与 CLI 共享 jobs.feishu_report.sync_doc_snapshot；本路由只做转发与查询。
身份一律从会话 Cookie（cb_token）解析，前端不传用户 id。
"""
from datetime import datetime, timezone

from fastapi import APIRouter, Body, HTTPException, Request
from postgrest.exceptions import APIError

from db import supabase
from jobs.feishu_report import get_token, list_subtree_nodes, parse_wiki_link, sync_doc_snapshot
from security import SESSION_COOKIE, decode_session_token

router = APIRouter(prefix="/api/reports", tags=["后台-日报"])


def _utcnow():
    """@describe: 本机时钟生成 UTC ISO 时间戳（拉取历史去重排序用）。"""
    return datetime.now(timezone.utc).isoformat()


def _current_user_id(request: Request) -> str:
    """@describe: 从会话 Cookie 解析当前登录用户 id；未登录 / 过期返回 401。"""
    token = request.cookies.get(SESSION_COOKIE)
    payload = decode_session_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return payload["sub"]


@router.get("/fetch-history")
def get_fetch_history(request: Request, limit: int = 50):
    """读当前登录用户的 wiki 链接拉取历史（最新在前）。"""
    user_id = _current_user_id(request)
    rows = (supabase.table("report_fetch_history")
            .select("id,wiki_url,title,fetched_at")
            .eq("user_id", user_id)
            .order("fetched_at", desc=True)
            .limit(min(limit, 100)).execute().data)
    return {"ok": True, "history": rows}


@router.post("/fetch-history")
def upsert_fetch_history(request: Request, payload: dict = Body(...)):
    """写入/更新当前用户的一条拉取历史（同链接去重，fetched_at 刷新为最新）。"""
    user_id = _current_user_id(request)
    wiki_url = (payload.get("wiki_url") or "").strip()
    if not wiki_url:
        raise HTTPException(status_code=400, detail="缺少 wiki_url 参数")
    supabase.table("report_fetch_history").upsert({
        "user_id": user_id, "wiki_url": wiki_url,
        "title": payload.get("title"), "fetched_at": _utcnow(),
    }, on_conflict="user_id,wiki_url").execute()
    return {"ok": True}


@router.delete("/fetch-history")
def delete_fetch_history(request: Request, wiki_url: str):
    """删除当前用户的一条拉取历史。"""
    user_id = _current_user_id(request)
    supabase.table("report_fetch_history").delete().eq(
        "user_id", user_id).eq("wiki_url", wiki_url).execute()
    return {"ok": True}


@router.post("/docs")
def list_wiki_docs(request: Request, payload: dict = Body(...)):
    """根据 wiki 链接返回该链接自身及其之下全部文档列表。

    拉取成功后顺带落库拉取历史：标题由后端从链接解析（子树首项即链接自身），
    无需前端回传；同用户同链接去重，fetched_at 刷新为最新。
    """
    link = payload.get("wiki_url") or payload.get("wiki_node_token")
    if not link:
        raise HTTPException(status_code=400, detail="缺少 wiki_url 参数")
    user_id = _current_user_id(request)
    seed = parse_wiki_link(link)
    try:
        _space_id, nodes = list_subtree_nodes(get_token(), seed)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"拉取节点树失败: {e}")
    docs = [{"node_token": n["node_token"], "doc_id": n.get("obj_token"),
             "title": n.get("title") or "(无标题)", "obj_type": n.get("obj_type"),
             "has_child": n.get("has_child", False),
             "parent_node_token": n.get("parent_node_token")} for n in nodes]
    try:
        supabase.table("report_fetch_history").upsert({
            "user_id": user_id, "wiki_url": link.strip(),
            "title": nodes[0].get("title") if nodes else None,
            "fetched_at": _utcnow(),
        }, on_conflict="user_id,wiki_url").execute()
    except APIError as e:
        # 历史落库失败不影响文档列表主流程
        print(f"[reports] fetch-history 落库失败: {e}")
    return {"ok": True, "count": len(docs), "docs": docs}


@router.post("/snapshots")
def update_snapshots(payload: dict = Body(...)):
    """更新单篇文档快照：导出 PDF 上传桶并落库（revision 未变则跳过）。

    入参：{"wiki_node_token": "..."}（支持传完整 wiki 链接）
    """
    link = payload.get("wiki_node_token") or payload.get("wiki_url")
    if not link:
        raise HTTPException(status_code=400, detail="缺少 wiki_node_token 参数")
    try:
        result = sync_doc_snapshot(parse_wiki_link(link))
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
