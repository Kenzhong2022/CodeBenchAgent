"""飞书私聊监控（用户身份）：多组一对一私聊会话登记 + 会话消息列表读取。

与 jobs/feishu_manager.py 共用 OAuth 凭证与 api 封装（user_access_token，
按后台登录用户隔离落库），本模块只负责「私聊监控」业务：

- add_monitor_by_open_id：以用户身份向对方 open_id 发一条初始化文本消息，
  从发送响应体提取该私聊会话的 chat_id（oc_xxx）并落库登记；
- add_monitor_by_chat_id：直接登记已有 chat_id（先用消息列表接口试拉 1 条
  验证会话有效且当前授权可读，避免登记一个轮询时才发现读不了的会话）；
- list_monitors / remove_monitor：会话登记的增删查；
- chat_messages：按 chat_id 拉取会话历史消息（GET /im/v1/messages，
  container_id_type=chat + sort_type=ByCreateTimeDesc 最新在前）。

官方文档要点（2026-04 版）：
- 以用户身份发消息需同时开通 im:message + im:message.send_as_user；
- 以用户身份读单聊历史需开通 im:message（或 im:message:readonly）+
  im:message.p2p_msg:get_as_user；
- 消息列表接口参数为 container_id_type=chat + container_id=oc_xxx
  （不是 chat_id=），page_size 取值 1~50，默认按创建时间升序，必须显式传
  sort_type=ByCreateTimeDesc 才是最新在前；
- 频控 1000 次/分钟、50 次/秒；命中时经 call_with_rate_limit_wait 按
  x-ogw-ratelimit-reset 在请求内原地等待后自动重试（总等待 ≤45s、最多 3 次），
  重试耗尽才把 429 返回给前端，限流对前端不可见；
- 发送消息响应体 data 内含 chat_id，为当前用户与该对方的固定私聊会话 ID。

已知官方限制（方案确认过的边界）：
- 没有接口可批量列出用户全部私聊 chat_id，只能逐个登记监控对象；
- chat_id 与「你 ↔ 对方」的私聊窗口一一对应且稳定不变，重复登记按 upsert 处理。

本里程碑（步骤 1/2）只做「登记会话 + 拉取消息列表」；断点轮询、Agent 草稿、
人工确认代发属于后续里程碑，last_read_message_id 字段先留空。
"""
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

# 支持直接 `python jobs/feishu_chat_monitor.py ...` 运行（sys.path[0] 是 jobs/）
sys.path.insert(0, str(Path(__file__).parent.parent))

from db import supabase  # noqa: E402  # 依赖上面的 sys.path 处理
from jobs.feishu_manager import (  # noqa: E402
    FeishuAuthError,
    FeishuRateLimitError,
    FeishuRemoteError,
    _get_open_id,
    api_get,
    api_post_json,
    call_with_rate_limit_wait,
    get_user_token,
)

# IM 常见业务错误码 → 排查提示（命中即在异常文案里追加，前端直接可读）
_IM_ERROR_HINTS = {
    230002: "机器人不在该会话中。若发生在真实私聊上，说明以用户身份读取无机器人"
            "单聊受限（官方文档未明确豁免）；可用机器人先向对方发一条消息建立"
            "机器人-对方会话，或反馈实测结果再定方案",
    99991679: "当前授权缺少 IM 权限：请先在开发者后台导入 im:message / "
              "im:message.p2p_msg:get_as_user / im:message.send_as_user 并发布，"
              "再删除旧授权、重新走 OAuth 授权。若仅缺 im:message.send_as_user"
              "（灰度权限），需企业管理员在开放平台审批开通，"
              "无法开通时提交工单申请",
    230006: "应用未开启机器人能力，请在开发者后台「添加应用能力」中开启并发布新版本",
    230013: "对方不在应用的可用范围内：请在开发者后台「版本管理与发布」的可用范围中加入对方",
    230027: "缺少必要权限：请确认后台已导入 im:message / im:message.p2p_msg:get_as_user / "
            "im:message.send_as_user，并已重新走 OAuth 授权。"
            "若错误 ext 含 no permission to operate external chats，说明会话为"
            "外部会话（对方是跨企业用户）：需在「版本管理与发布 → 创建版本」中"
            "开启对外共享能力（企业需完成认证，发布后管理员审核）；但官方限制"
            "im:message.send_as_user 在外部会话不支持（内测中），外部单聊代发"
            "大概率不可行，建议用内部同事会话验证链路",
    231203: "该会话类型不支持读取消息（如开启了密聊/禁止复制）",
    231204: "应用开启了外部共享或关联组织，不支持以用户身份调用此接口",
}

_MONITOR_COLUMNS = ("id,user_id,owner_open_id,target_open_id,chat_id,"
                    "last_read_message_id,enable_monitor,created_at,updated_at")

# 初始化会话时以用户身份发出的提示文案（会真实出现在私聊窗口）
_DEFAULT_INIT_TEXT = "【会话接入】此会话已接入私聊监控助手，后续消息将用于生成回复草稿。"


def _friendly_remote_error(e: FeishuRemoteError) -> FeishuRemoteError:
    """@description: 把 IM 错误码翻译成带排查提示的异常（文案解析自 e 的原始 msg）。"""
    msg = str(e)
    for code, hint in _IM_ERROR_HINTS.items():
        if f"code={code}" in msg:
            return FeishuRemoteError(f"{msg}（提示：{hint}）")
    return e


# ========= 登记管理 =========
def _upsert_monitor_row(user_id: str, owner_open_id: str,
                        chat_id: str, target_open_id: str | None) -> None:
    """@description: 按 (user_id, chat_id) upsert 登记行；已存在时只刷新
    对方 open_id 与 updated_at，保留断点和开关状态。
    """
    from datetime import datetime, timezone
    (supabase.table("feishu_chat_monitor").upsert({
        "user_id": user_id,
        "owner_open_id": owner_open_id,
        "target_open_id": target_open_id,
        "chat_id": chat_id,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }, on_conflict="user_id,chat_id").execute())


def add_monitor_by_open_id(user_id: str, target_open_id: str,
                           init_text: str | None = None) -> Dict[str, Any]:
    """@description: 向对方 open_id 以本人身份发一条初始化消息，从响应提取
    该私聊的 chat_id 并登记监控（首次接入会真实发送一条文本消息）。
    返回登记后的会话行。
    """
    target = (target_open_id or "").strip()
    if not target.startswith("ou_"):
        raise ValueError("对方 open_id 不合法（应以 ou_ 开头）")
    token = get_user_token(user_id)
    owner_open_id = _get_open_id(user_id, token)
    try:
        resp = call_with_rate_limit_wait(user_id, lambda: api_post_json(
            token, "/im/v1/messages",
            {
                "receive_id": target,
                "msg_type": "text",
                "content": json.dumps(
                    {"text": init_text or _DEFAULT_INIT_TEXT},
                    ensure_ascii=False),
            },
            params={"receive_id_type": "open_id"},
            label="chat_init_send"))
    except FeishuRemoteError as e:
        raise _friendly_remote_error(e) from e
    chat_id = (resp.get("data") or {}).get("chat_id") or ""
    if not chat_id:
        raise FeishuRemoteError("发送成功但响应未返回 chat_id，无法登记会话")
    _upsert_monitor_row(user_id, owner_open_id, chat_id, target)
    return get_monitor(user_id, chat_id)


def add_monitor_by_chat_id(user_id: str, chat_id: str) -> Dict[str, Any]:
    """@description: 直接登记已有 chat_id（手工从飞书会话复制等场景）。
    登记前用消息列表接口试拉 1 条验证会话有效、当前授权可读。
    """
    chat = (chat_id or "").strip()
    if not chat.startswith("oc_"):
        raise ValueError("chat_id 不合法（应以 oc_ 开头）")
    token = get_user_token(user_id)
    owner_open_id = _get_open_id(user_id, token)
    # 试拉 1 条做有效性验证：会话不存在 / 无权限 / 不可读在这一步即暴露
    try:
        call_with_rate_limit_wait(user_id, lambda: api_get(
            token, "/im/v1/messages", params={
                "container_id_type": "chat",
                "container_id": chat,
                "sort_type": "ByCreateTimeDesc",
                "page_size": 1,
            }, label="chat_verify"))
    except FeishuRemoteError as e:
        raise _friendly_remote_error(e) from e
    _upsert_monitor_row(user_id, owner_open_id, chat, None)
    return get_monitor(user_id, chat)


def list_monitors(user_id: str) -> List[Dict[str, Any]]:
    """@description: 当前登录用户登记的全部监控会话（按登记时间倒序）。"""
    return (supabase.table("feishu_chat_monitor")
            .select(_MONITOR_COLUMNS)
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .execute().data or [])


def get_monitor(user_id: str, chat_id: str) -> Dict[str, Any]:
    """@description: 取单条登记行；不存在抛 KeyError（路由层转 404）。"""
    rows = (supabase.table("feishu_chat_monitor")
            .select(_MONITOR_COLUMNS)
            .eq("user_id", user_id).eq("chat_id", chat_id)
            .limit(1).execute().data or [])
    if not rows:
        raise KeyError(f"未登记会话 {chat_id}")
    return rows[0]


def remove_monitor(user_id: str, chat_id: str) -> None:
    """@description: 删除登记行（不删除飞书侧任何数据）。"""
    (supabase.table("feishu_chat_monitor")
     .delete().eq("user_id", user_id).eq("chat_id", chat_id).execute())


# ========= 会话消息列表 =========
def send_message_as_user(user_id: str, chat_id: str,
                         text: str) -> Dict[str, Any]:
    """@description: 以本人身份向已登记会话发送文本消息
    （POST /im/v1/messages?receive_id_type=chat_id）。
    消息在飞书原生私聊窗口里的发送人就是用户本人，与手打一致；
    里程碑 3「Agent 草稿 → 人工确认代发」将复用本函数。
    注意 im:message.send_as_user 为灰度权限：部分企业需管理员在开放平台
    审批开通，缺权限时报 99991679，提示见 _IM_ERROR_HINTS。
    """
    chat = (chat_id or "").strip()
    content = (text or "").strip()
    get_monitor(user_id, chat)  # 只允许向已登记会话发送
    if not content:
        raise ValueError("消息内容不能为空")
    token = get_user_token(user_id)
    try:
        resp = call_with_rate_limit_wait(user_id, lambda: api_post_json(
            token, "/im/v1/messages",
            {
                "receive_id": chat,
                "msg_type": "text",
                "content": json.dumps({"text": content}, ensure_ascii=False),
            },
            params={"receive_id_type": "chat_id"},
            label="chat_send"))
    except FeishuRemoteError as e:
        raise _friendly_remote_error(e) from e
    data = resp.get("data") or {}
    return {
        "message_id": data.get("message_id"),
        "chat_id": data.get("chat_id") or chat,
        "create_time": data.get("create_time"),
    }


def _parse_message_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """@description: 把飞书消息条目加工成前端展示友好的结构：
    body.content 是 JSON 字符串，text 类型解出纯文本，其余保留原文。
    """
    sender = item.get("sender") or {}
    raw_content = (item.get("body") or {}).get("content") or ""
    text = raw_content
    try:
        content_obj = json.loads(raw_content) if raw_content else {}
        if item.get("msg_type") == "text":
            text = str(content_obj.get("text") or "")
    except ValueError:
        pass
    return {
        "message_id": item.get("message_id"),
        "msg_type": item.get("msg_type"),
        "create_time": item.get("create_time"),
        "sender_id": sender.get("id"),
        "sender_id_type": sender.get("id_type"),
        "sender_type": sender.get("sender_type"),
        "text": text,
        "raw_content": raw_content,
    }


def chat_messages(user_id: str, chat_id: str, page_size: int = 20,
                  page_token: str | None = None) -> Dict[str, Any]:
    """@description: 拉取指定私聊会话的历史消息（最新在前）。
    只要求会话已登记（防误用任意 chat_id 打接口）；返回 items + 翻页信息，
    断点判断逻辑属于下一步的轮询任务，本接口只读不改断点。
    """
    chat = (chat_id or "").strip()
    get_monitor(user_id, chat)  # 未登记直接抛 KeyError
    token = get_user_token(user_id)
    params: Dict[str, Any] = {
        "container_id_type": "chat",
        "container_id": chat,
        "sort_type": "ByCreateTimeDesc",
        "page_size": max(1, min(int(page_size or 20), 50)),
    }
    if page_token:
        params["page_token"] = page_token
    try:
        resp = call_with_rate_limit_wait(
            user_id, lambda: api_get(token, "/im/v1/messages", params=params,
                                     label="chat_messages"))
    except FeishuRemoteError as e:
        raise _friendly_remote_error(e) from e
    data = resp.get("data") or {}
    return {
        "chat_id": chat,
        "items": [_parse_message_item(m) for m in data.get("items", [])],
        "has_more": bool(data.get("has_more")),
        "page_token": data.get("page_token") or "",
    }


# ========= CLI 测试入口（取最近一次网页授权用户的凭证直连验证） =========
if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    arg = sys.argv[2] if len(sys.argv) > 2 else ""
    usage = ("用法: python jobs/feishu_chat_monitor.py "
             "list | messages <chat_id> | add_open <ou_xxx> | add_chat <oc_xxx> "
             "| send <chat_id> <text>")
    if cmd not in ("list", "messages", "add_open", "add_chat", "send"):
        print(usage)
        sys.exit(0)
    if cmd == "send" and (not arg or len(sys.argv) < 4):
        print("send 需要两个参数：chat_id 与消息文本")
        sys.exit(1)
    rows = (supabase.table("feishu_user_tokens").select("user_id")
            .order("updated_at", desc=True).limit(1).execute().data)
    if not rows:
        print("落库中无用户凭证，请先在网页端完成飞书授权")
        sys.exit(1)
    user_id = rows[0]["user_id"]
    try:
        if cmd == "list":
            monitors = list_monitors(user_id)
            print(f"✅ {len(monitors)} 个监控会话：")
            print(json.dumps(monitors, ensure_ascii=False, indent=2))
        elif cmd == "messages":
            result = chat_messages(user_id, arg, page_size=10)
            print(f"✅ 会话 {arg} 最近 {len(result['items'])} 条消息"
                  f"（has_more={result['has_more']}）：")
            print(json.dumps(result["items"], ensure_ascii=False, indent=2))
        elif cmd == "add_open":
            print("✅ 已登记：", json.dumps(
                add_monitor_by_open_id(user_id, arg),
                ensure_ascii=False, indent=2))
        elif cmd == "send":
            print("✅ 已发送：", json.dumps(
                send_message_as_user(user_id, arg,
                                     " ".join(sys.argv[3:])),
                ensure_ascii=False, indent=2))
        else:
            print("✅ 已登记：", json.dumps(
                add_monitor_by_chat_id(user_id, arg),
                ensure_ascii=False, indent=2))
    except FeishuRateLimitError as e:
        print(f"⚠️ {e}")
        sys.exit(2)
    except Exception as e:
        print(f"❌ {type(e).__name__}: {e}")
        sys.exit(1)
