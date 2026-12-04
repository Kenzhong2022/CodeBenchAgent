"""飞书路由聚合入口：按「鉴权 / 文档 / 对话」三类子模块收敛，URL 契约不变。

- auth.py  前缀 /api/feishu-manager（auth/status、oauth/start、oauth/exchange）
  ——OAuth 授权查询、授权链接生成、code 换 token 落库
- docs.py  前缀 /api/feishu-manager（drive/*、wiki/*、file-statistics）
  ——云盘与知识库文档列表、懒加载子级、流量统计
- chat.py  前缀 /api/feishu-chat（monitors、messages）
  ——私聊会话登记、消息查看与以本人身份代发

业务逻辑在 jobs/feishu/docs.py、jobs/feishu/stats.py 与 jobs/feishu/chat.py
（routers 层
只做 HTTP 映射与限流）；会话解析、origin 推导、限流器等共享基建在
_common.py（此前散落在两个平级路由文件、靠跨文件 import 私有函数互援，
已收敛至此）。聚合后 main.py 只需 include 本包的 router。
"""
from fastapi import APIRouter

from . import auth, chat, docs

router = APIRouter()
router.include_router(auth.router)
router.include_router(docs.router)
router.include_router(chat.router)
