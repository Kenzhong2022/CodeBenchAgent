"""文档总结 Agent：ReAct 决策调工具获取 PDF 全文 → 二次调用结构化提取 → 落库。

两段式原因：with_structured_output 与工具调用不能同时绑定同一请求（会冲突），
第一段让 Agent 自主决定是否/何时调用快照工具，第二段基于拿到的文本做确定性 JSON 提取。
"""
import base64
import time

import requests
from pydantic import BaseModel, Field

from agents.llm import MODEL, build_llm
from agents.tools.snapshot_pdf import get_latest_snapshot_pdf
from db import supabase

SYSTEM_PROMPT = """你是飞书文档快照总结助手。

工作方式：
1. 你的工具 get_latest_snapshot_pdf(doc_id) 返回该文档最近一次快照 PDF 的全文文本。
2. 收到总结任务后，必须先调用该工具获取文档内容；工具返回"没有快照记录"之类的
   提示时，如实转述，禁止编造文档内容。
3. 拿到内容后，输出对文档的分析：整体概述、内容要点、待办/行动项。
4. 只总结文档里实际存在的内容，不要引入文档之外的知识。"""


class DocSummary(BaseModel):
    """结构化总结输出（第二段提取的 JSON 模式）。"""

    title: str = Field(description="文档标题")
    overview: str = Field(description="150 字以内的整体概述")
    key_points: list[str] = Field(description="内容要点列表，每条一句话")
    action_items: list[str] = Field(description="待办/行动项列表，没有则为空列表")


IMAGE_PDF_MARK = "纯图片型"  # 工具对无法提取文本的 PDF 返回的标记


def _collect_tool_text(messages) -> str | None:
    """@describe: 从 Agent 运行消息里取工具返回的 PDF 文本（无工具调用返回 None）。"""
    for m in messages:
        if getattr(m, "type", "") == "tool":
            return m.content
    return None


def _extract_messages(pdf_text: str):
    """@describe: 组装第二段结构化提取的输入：文本 PDF 走文本，图片型走 Gemini 视觉。"""
    system = "基于给定的文档快照生成结构化总结，只使用文档中真实存在的内容。"
    if IMAGE_PDF_MARK in pdf_text:
        pdf_url = pdf_text.split("PDF 直链：")[-1].strip().rstrip("]")
        pdf_bytes = requests.get(pdf_url, timeout=120).content
        if not pdf_bytes:
            raise RuntimeError("下载纯图片型快照 PDF 失败")
        return [
            ("system", system),
            {"role": "user", "content": [
                {"type": "text",
                 "text": "请阅读这份 PDF（纯图片型，需视觉识别页面内容）并生成结构化总结。"},
                {"type": "media", "mime_type": "application/pdf",
                 "data": base64.b64encode(pdf_bytes).decode()},
            ]},
        ]
    return [("system", system), ("user", pdf_text)]


def summarize_doc(doc_id: str, model: str | None = None) -> dict:
    """@describe: 总结一篇文档的最近快照，返回结构化结果并落库 report_summaries。

    model 传白名单内的模型名则用该模型，否则用默认模型；全程耗时记入
    elapsed_ms 落库并随结果返回。
    """
    started = time.time()
    # 第一段：Agent 自主决策调用快照工具；Google 偶发 503/504 瞬时错误，重试兜底
    from langchain.agents import create_agent

    agent = create_agent(build_llm(model=model), [get_latest_snapshot_pdf])
    agent_input = {"messages": [
        ("system", SYSTEM_PROMPT),
        ("user", f"请总结文档 {doc_id} 的最近一次快照内容。"),
    ]}
    run = None
    for attempt in range(3):
        try:
            run = agent.invoke(agent_input)
            break
        except Exception as e:
            if attempt == 2:
                raise
            print(f"WARN Agent 第 {attempt + 1} 次运行失败: {e}，重试中...")
            time.sleep(3)
    pdf_text = _collect_tool_text(run["messages"])
    if not pdf_text:
        raise RuntimeError("Agent 未调用快照工具，无法获取文档内容")
    if "没有 PDF 快照记录" in pdf_text or "没有快照记录" in pdf_text:
        raise RuntimeError(f"快照工具返回异常：{pdf_text[:200]}")

    # 第二段：结构化提取（确定性 JSON）；Google 偶发 503/504 瞬时错误，重试兜底
    used_model = model or MODEL
    extractor = build_llm(temperature=0.1, model=model).with_structured_output(DocSummary)
    messages = _extract_messages(pdf_text)
    data = None
    for attempt in range(3):
        try:
            data = extractor.invoke(messages).model_dump()
            break
        except Exception as e:
            if attempt == 2:
                raise
            print(f"WARN 结构化提取第 {attempt + 1} 次失败: {e}，重试中...")
            time.sleep(3)

    # 落库（含总耗时）
    elapsed_seconds = round(time.time() - started, 1)
    rows = supabase.table("report_summaries").insert({
        "doc_id": doc_id, "model": used_model, "summary": data,
        "elapsed_ms": int(elapsed_seconds * 1000),
    }).execute().data
    return {"ok": True, "summary_id": rows[0]["id"], "doc_id": doc_id,
            "model": used_model, "summary": data,
            "elapsed_seconds": elapsed_seconds}
