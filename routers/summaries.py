"""文档总结接口：触发 LangChain + Gemini 总结、查总结历史。

总结耗时约 10~60 秒（两段 LLM 调用），同步返回；上层由前端 loading 承接。
"""
from fastapi import APIRouter, Body, Depends, HTTPException
from postgrest.exceptions import APIError

from db import supabase
from jobs.feishu.report import parse_wiki_link, resolve_doc_id, get_token
from agents.llm import ALLOWED_MODELS
from agents.summarizer import summarize_doc
from routers._common import current_payload

router = APIRouter(
    prefix="/api/reports",
    tags=["后台-文档总结"],
    dependencies=[Depends(current_payload)],
)


def _resolve_doc_id(payload: dict) -> str:
    """@describe: 入参兼容 doc_id 直传或 wiki 链接/节点 token，统一解析为 doc_id。"""
    doc_id = payload.get("doc_id")
    if doc_id:
        return doc_id
    link = payload.get("wiki_node_token") or payload.get("wiki_url")
    if not link:
        raise HTTPException(status_code=400,
                            detail="缺少 doc_id 或 wiki_node_token 参数")
    try:
        return resolve_doc_id(get_token(), parse_wiki_link(link))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"解析文档 ID 失败: {e}")


def _friendly_summary_error(e: Exception) -> str:
    """@describe: 把模型调用底层异常翻译成用户可操作的提示。
    Gemini 免费 API 对地区有限制（国内直连报 FAILED_PRECONDITION /
    User location is not supported），需开启代理后使用。
    """
    msg = str(e)
    if ("User location is not supported" in msg
            or "FAILED_PRECONDITION" in msg):
        return ("AI 模型服务在当前地区不可用：Gemini API 需要开启代理（VPN）才能访问，"
                "请开启代理后重试，或在页面顶部切换其他可用模型")
    return msg


@router.post("/summaries")
def create_summary(payload: dict = Body(...)):
    """总结一篇文档的最近一次 PDF 快照（Agent 自主调用工具 + 结构化输出 + 落库）。

    入参：{"doc_id": "..."} 或 {"wiki_node_token": "..."}（支持传完整 wiki 链接）；
    可选 {"model": "gemini-3.x-..."}，仅接受白名单内的模型名。
    """
    doc_id = _resolve_doc_id(payload)
    model = payload.get("model")
    if model and model not in ALLOWED_MODELS:
        raise HTTPException(status_code=400,
                            detail=f"不支持的模型 {model}，可选: {', '.join(ALLOWED_MODELS)}")
    try:
        return summarize_doc(doc_id, model=model)
    except Exception as e:
        raise HTTPException(status_code=502,
                            detail=f"总结失败: {_friendly_summary_error(e)}")


@router.get("/summaries/{doc_id}")
def list_summaries(doc_id: str, limit: int = 10):
    """某篇文档的历史总结（最新在前）。"""
    try:
        rows = (supabase.table("report_summaries")
                .select("id,doc_id,model,summary,elapsed_ms,created_at")
                .eq("doc_id", doc_id)
                .order("created_at", desc=True)
                .limit(min(limit, 50)).execute().data)
    except APIError:
        rows = None
    return {"ok": True, "doc_id": doc_id, "summaries": rows or []}
