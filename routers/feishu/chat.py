"""飞书对话路由：私聊会话登记（monitors）与消息查看 / 代发（messages）。

- GET    /api/feishu-chat/monitors：已登记的监控会话列表
- POST   /api/feishu-chat/monitors：新增监控会话
  {"mode": "open_id", "value": "ou_xxx", "init_text?": "..."}
    → 以本人身份向对方发初始化消息，从响应提取 chat_id 登记
  {"mode": "chat_id", "value": "oc_xxx"}
    → 直接登记已有 chat_id（登记前试拉 1 条验证可读）
- DELETE /api/feishu-chat/monitors/{chat_id}：删除登记（不动飞书侧数据）
- GET  /api/feishu-chat/messages?chat_id=oc_xxx&page_size=20&page_token=：
  拉取会话历史消息（最新在前，page_token 翻页），只读不改断点
- POST /api/feishu-chat/messages {"chat_id": "oc_xxx", "text": "..."}：
  以本人身份向已登记会话发送文本消息（发送人=登录用户的飞书账号）

消息查看 / 发送共用 3 秒窗口（wait 模式：命中窗口在请求内等待后放行，
对前端透明；飞书侧频控由 jobs 层 call_with_rate_limit_wait 兜底）。
断点轮询、Agent 草稿生成属于后续里程碑；发送接口即「确认代发」的最小形态。
"""
from fastapi import APIRouter, Depends, HTTPException, Request

from jobs.feishu._http import (
    FeishuAuthError,
    FeishuRateLimitError,
    FeishuRemoteError,
)
from jobs.feishu.chat import (
    _IM_ERROR_HINTS,
    add_monitor_by_chat_id,
    add_monitor_by_open_id,
    chat_messages,
    list_monitors,
    remove_monitor,
    send_message_as_user,
)

from routers._common import current_payload, current_user_id

from ._common import RateLimiter

router = APIRouter(
    prefix="/api/feishu-chat",
    tags=["后台-飞书对话"],
    # 切面鉴权：本 router 下所有端点统一在入口校验会话 Cookie，未登录 401
    dependencies=[Depends(current_payload)],
)

# 消息查看/发送独立限流（3 秒窗口，wait 模式），不与文档接口的 8 秒窗口共用：
# 飞书侧消息列表配额宽松，本地窗口只防突发；飞书侧频控由 jobs 层兜底
_msg_limiter = RateLimiter(3.0, "wait")
# 新增登记入口限流：沿用原 8 秒 reject 窗口（发初始化消息会真实触达飞书）
_add_limiter = RateLimiter(8.0)


def _auth_detail(msg: str) -> str:
    """@description: 鉴权类 401 文案增强：FeishuAuthError 携带的远端 code
    命中 IM 提示表（如 99991679 缺用户授权）时附加针对性排查指引，
    避免「请重新授权」掩盖真实原因（scope 未导入 / 未重新授权）。
    """
    for code, hint in _IM_ERROR_HINTS.items():
        if f"code={code}" in msg:
            return f"{msg}（提示：{hint}）"
    return msg


@router.get("/monitors")
def monitors_list(request: Request):
    """当前用户已登记的全部监控会话。"""
    user_id = current_user_id(request)
    try:
        return {"ok": True, "items": list_monitors(user_id)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")


@router.post("/monitors")
def monitors_add(request: Request, payload: dict):
    """新增监控会话：mode=open_id（发初始化消息拿 chat_id）或 chat_id（直接登记）。"""
    user_id = current_user_id(request)
    mode = payload.get("mode")
    value = (payload.get("value") or "").strip()
    if mode not in ("open_id", "chat_id") or not value:
        raise HTTPException(
            status_code=400,
            detail="mode 必须为 open_id 或 chat_id，且 value 不能为空")
    _add_limiter.acquire(f"{user_id}:chat_add")
    try:
        if mode == "open_id":
            row = add_monitor_by_open_id(
                user_id, value, init_text=payload.get("init_text") or None)
        else:
            row = add_monitor_by_chat_id(user_id, value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=_auth_detail(str(e)))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"飞书业务错误: {e}")
    return {"ok": True, "monitor": row}


@router.delete("/monitors/{chat_id}")
def monitors_remove(request: Request, chat_id: str):
    """删除监控会话登记（不影响飞书侧聊天记录与原生私聊窗口）。"""
    user_id = current_user_id(request)
    try:
        remove_monitor(user_id, chat_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")
    return {"ok": True}


@router.get("/messages")
def messages(request: Request, chat_id: str = "", page_size: int = 20,
             page_token: str = ""):
    """按 chat_id 拉取会话历史消息（最新在前），page_token 翻页兜底。"""
    user_id = current_user_id(request)
    if not chat_id:
        raise HTTPException(status_code=400, detail="缺少 chat_id")
    _msg_limiter.acquire(user_id)
    try:
        data = chat_messages(user_id, chat_id, page_size=page_size,
                             page_token=page_token or None)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=_auth_detail(str(e)))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"飞书业务错误: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")
    return {"ok": True, **data}


@router.post("/messages")
def messages_send(request: Request, payload: dict):
    """以本人身份向已登记会话发送文本消息（发送人=登录用户的飞书账号）。"""
    user_id = current_user_id(request)
    chat_id = (payload.get("chat_id") or "").strip()
    text = (payload.get("text") or "").strip()
    if not chat_id or not text:
        raise HTTPException(
            status_code=400, detail="chat_id 和 text 不能为空")
    # 发送与查看共用 3 秒窗口；飞书侧同一会话发送频控为 5 QPS，本地窗口更严
    _msg_limiter.acquire(user_id)
    try:
        result = send_message_as_user(user_id, chat_id, text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FeishuAuthError as e:
        raise HTTPException(status_code=401, detail=_auth_detail(str(e)))
    except FeishuRateLimitError as e:
        raise HTTPException(
            status_code=429, detail=f"飞书接口触发频控，请稍后重试: {e}")
    except FeishuRemoteError as e:
        raise HTTPException(status_code=502, detail=f"飞书业务错误: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"服务内部异常: {e}")
    return {"ok": True, **result}
