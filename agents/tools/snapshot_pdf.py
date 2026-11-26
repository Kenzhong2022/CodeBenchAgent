"""真实工具：按 doc_id 获取文档最近一次成功快照的 PDF 并提取全文文本。

复用查看功能的数据链路：report_records 最新 success 记录的 files.pdf_url
（公开桶直链）→ 下载 → pypdf 提取文本 → 交给 Agent 上下文。
"""
import io

import requests
from langchain_core.tools import tool
from pypdf import PdfReader

from db import supabase

MAX_CHARS = 80_000  # 超长截断保险，避免异常大文档撑爆上下文


@tool
def get_latest_snapshot_pdf(doc_id: str) -> str:
    """获取指定文档（doc_id）最近一次成功快照的 PDF 全文文本。

    返回 PDF 提取出的完整文本内容；纯图片型 PDF 返回直链标记（供视觉模型直接阅读）；
    若该文档还没有 PDF 快照记录，返回提示说明。
    """
    rows = (supabase.table("report_records").select("id,doc_title,revision,files")
            .eq("doc_id", doc_id).eq("status", "success")
            .order("started_at", desc=True).limit(1).execute().data)
    if not rows:
        return f"文档 {doc_id} 没有 PDF 快照记录（需要先执行快照更新）。"
    files = rows[0].get("files") or {}
    pdf_url = files.get("pdf_url")
    if not pdf_url:
        return f"文档 {doc_id} 最近一次快照缺少 PDF 产物（历史 md 记录），请先更新快照。"

    r = requests.get(pdf_url, timeout=120)
    r.raise_for_status()
    reader = PdfReader(io.BytesIO(r.content))
    text = "\n".join(page.extract_text() or "" for page in reader.pages).strip()
    if not text:
        # 纯图片型 PDF：文本提取无解，交回直链让上层走 Gemini 视觉阅读
        return (f"[该文档（{rows[0].get('doc_title') or doc_id}，快照 revision "
                f"{rows[0].get('revision')}）的 PDF 是纯图片型，无法提取文本。"
                f"PDF 直链：{pdf_url}]")

    meta = (f"[文档：{rows[0].get('doc_title') or doc_id}，"
            f"快照 revision {rows[0].get('revision')}，共 {len(reader.pages)} 页]\n\n")
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + f"\n\n[原文超长，已截断：全文共 {len(text)} 字符]"
    return meta + text
