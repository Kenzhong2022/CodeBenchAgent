"""飞书文档快照核心任务：导出 PDF -> 上传桶 -> 落库（应用身份 tenant_token）。

与包内其余子模块（用户身份 user_access_token）不同，本模块用 app_id/app_secret
直换 tenant_access_token 调 OpenAPI。双入口共享：CLI（test-feishu-docs.py）与
API（POST /api/reports/snapshots）。
状态存 Supabase：doc_sync_state（revision，用于跳过未变更文档），
运行记录 report_records（PDF 桶路径与直链记入 files）。
"""
import os
import re
import time
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

from db import supabase

load_dotenv()
APP_ID = os.environ["FEISHU_APP_ID"]
APP_SECRET = os.environ["FEISHU_APP_SECRET"]

BASE = "https://open.feishu.cn/open-apis"
BUCKET = "assets"  # Supabase 公开桶，PDF 存 pdf/ 前缀


def call(method, path, token, **kw):
    """@describe: 调用 OpenAPI 并返回 data，code!=0 抛 RuntimeError。"""
    r = requests.request(method, BASE + path,
                         headers={"Authorization": f"Bearer {token}"}, timeout=30, **kw)
    data = r.json()
    if data.get("code") != 0:
        raise RuntimeError(f"{method} {path} 失败: {data.get('msg')}")
    return data.get("data", {})


def get_token():
    """@describe: 用 app_id / app_secret 换取 tenant_access_token。"""
    r = requests.post(f"{BASE}/auth/v3/tenant_access_token/internal",
                      json={"app_id": APP_ID, "app_secret": APP_SECRET}, timeout=30)
    token = r.json().get("tenant_access_token")
    if not token:
        raise RuntimeError(f"获取 token 失败: {r.text}")
    return token


def parse_wiki_link(link):
    """@describe: 从 wiki 链接（含 /wiki/）或裸 token 中提取节点 token。"""
    m = re.search(r"wiki/([A-Za-z0-9]+)", link or "")
    return m.group(1) if m else (link or "").strip()


def resolve_doc_id(token, wiki_node_token):
    """@describe: wiki 节点 token 解析为真实 docx 文档 ID，非 docx 节点报错。"""
    node = call("GET", "/wiki/v2/spaces/get_node", token,
                params={"token": wiki_node_token})["node"]
    if node.get("obj_type") != "docx":
        raise RuntimeError(f"节点类型 {node.get('obj_type')} 不是 docx")
    return node["obj_token"]


def get_revision(token, doc_id):
    """@describe: 取文档当前 revision_id（增量跳过的依据）。"""
    return call("GET", f"/docx/v1/documents/{doc_id}", token)["document"]["revision_id"]


# ---------- Supabase 状态与运行记录 ----------

def _now():
    """@describe: 本机时钟生成 UTC ISO 时间戳（避免与 DB 时钟偏差倒挂）。"""
    return datetime.now(timezone.utc).isoformat()


def load_doc_state(doc_id):
    """@describe: 从 DB 读同步状态（revision）；无记录返回 None（首跑必落快照）。"""
    rows = supabase.table("doc_sync_state").select("revision").eq("doc_id", doc_id).execute().data
    return {"revision": rows[0]["revision"]} if rows else None


def save_doc_state(doc_id, revision):
    """@describe: 写入/更新文档的 revision。"""
    supabase.table("doc_sync_state").upsert({
        "doc_id": doc_id, "revision": revision, "updated_at": _now(),
    }).execute()


def start_record(doc_id):
    """@describe: 创建 running 运行记录并返回 record_id（时间戳用本机时钟）。"""
    rows = supabase.table("report_records").insert(
        {"doc_id": doc_id, "status": "running", "started_at": _now()}).execute().data
    return rows[0]["id"]


def finish_record(record_id, **fields):
    """@describe: 更新运行记录的结束状态并写入 finished_at。"""
    supabase.table("report_records").update(
        {**fields, "finished_at": _now()}).eq("id", record_id).execute()


def public_url(path):
    """@describe: 公开桶对象的永久直链。"""
    return supabase.storage.from_(BUCKET).get_public_url(path)


def _has_pdf_record(doc_id):
    """@describe: 最近一次成功快照是否已带 PDF 产物（无则视为需要补导出）。"""
    rows = (supabase.table("report_records").select("files")
            .eq("doc_id", doc_id).eq("status", "success")
            .order("started_at", desc=True).limit(1).execute().data)
    return bool(rows and (rows[0].get("files") or {}).get("pdf_url"))


def sync_doc_snapshot(wiki_node_token=None, doc_id=None, token=None):
    """@describe: 核心任务：导出文档 PDF -> 上传桶 -> 落库，返回运行结果。
    doc_id 已知直接传，否则用 wiki_node_token 解析。
    跳过条件：revision 未变且最近一次成功快照已有 PDF 产物（历史 md 记录不算，
    会触发一次导出补齐）；产物 pdf/{doc_id}/{日期}_{revision}.pdf 供历史对比。
    """
    token = token or get_token()
    if doc_id is None:
        doc_id = resolve_doc_id(token, wiki_node_token)
    rev = get_revision(token, doc_id)

    state = load_doc_state(doc_id)
    if state and state["revision"] == rev and _has_pdf_record(doc_id):
        return {"ok": True, "skipped": True, "doc_id": doc_id, "revision": rev}

    record_id = start_record(doc_id)
    try:
        title = call("GET", f"/docx/v1/documents/{doc_id}", token)["document"]["title"]

        # 创建导出任务并轮询至完成
        d = call("POST", "/drive/v1/export_tasks", token,
                 json={"file_extension": "pdf", "token": doc_id, "type": "docx"})
        ticket = d["ticket"]
        file_token, deadline = None, time.time() + 60
        while time.time() < deadline:
            result = call("GET", f"/drive/v1/export_tasks/{ticket}", token,
                          params={"token": doc_id})["result"]
            status = result["job_status"]
            if status == 0:
                file_token = result["file_token"]
                break
            # 任务刚创建时飞书会返回占位记录（job_status=2 且全部字段为空），
            # 不能据此判死；只有带真实 job_error_msg 的失败才算失败
            if status == 2 and result.get("job_error_msg"):
                raise RuntimeError(f"PDF 导出任务失败: {result['job_error_msg']}")
            time.sleep(1)
        if not file_token:
            raise RuntimeError("PDF 导出超时（60s 未完成）")

        # 下载 PDF 二进制
        r = requests.get(f"{BASE}/drive/v1/medias/{file_token}/download",
                         headers={"Authorization": f"Bearer {token}"}, timeout=120)
        if "application/json" in r.headers.get("Content-Type", ""):
            raise RuntimeError(r.json().get("msg", "下载 PDF 失败"))
        r.raise_for_status()
        if not r.content:
            raise RuntimeError("PDF 响应为空")

        # 上传公开桶（路径含日期+revision，每次快照独立保留）
        today = datetime.now().strftime("%Y-%m-%d")
        path = f"pdf/{doc_id}/{today}_{rev}.pdf"
        supabase.storage.from_(BUCKET).upload(
            path, r.content, {"content-type": "application/pdf", "upsert": "true"})

        save_doc_state(doc_id, rev)
        files = {"pdf": path, "pdf_url": public_url(path)}
        finish_record(record_id, status="success", doc_title=title, revision=rev,
                      files=files)
        return {"ok": True, "skipped": False, "record_id": record_id, "doc_id": doc_id,
                "title": title, "revision": rev, "files": files}
    except Exception as e:
        finish_record(record_id, status="failed", error=str(e)[:2000])
        raise


# ---------- 子树遍历：传入一个 wiki 链接，拉取该链接自身及其之下全部文档 ----------

def list_space_nodes(token, space_id, parent_node_token=None):
    """@describe: 列出空间节点（子级传 parent_node_token），循环翻页防截断。"""
    out, page_token = [], None
    while True:
        params = {"page_size": 50}
        if parent_node_token:
            params["parent_node_token"] = parent_node_token
        if page_token:
            params["page_token"] = page_token
        d = call("GET", f"/wiki/v2/spaces/{space_id}/nodes", token, params=params)
        out += d.get("items", [])
        if not d.get("has_more"):
            return out
        page_token = d.get("page_token")


def list_subtree_nodes(token, seed_node_token):
    """@describe: 由种子节点 BFS 拉取其自身及全部子文档，返回节点列表。
    子节点列表只校验父节点级读权限，不需要空间级成员权限。"""
    node = call("GET", "/wiki/v2/spaces/get_node", token,
                params={"token": seed_node_token})["node"]
    space_id = node["space_id"]
    all_nodes = [node]
    queue = [seed_node_token] if node.get("has_child") else []
    while queue:
        parent = queue.pop(0)
        children = list_space_nodes(token, space_id, parent)
        all_nodes += children
        queue += [c["node_token"] for c in children if c.get("has_child")]
    # 孤儿容错：父节点不在已拉集合
    known = {n["node_token"] for n in all_nodes}
    orphans = [n for n in all_nodes
               if n.get("parent_node_token") and n["parent_node_token"] not in known
               and n["node_token"] != seed_node_token]
    if orphans:
        print(f"WARN {len(orphans)} 个节点的父节点不在集合中（层级不完整）")
    return space_id, all_nodes
