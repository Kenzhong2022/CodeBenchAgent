"""飞书业务包（jobs 层）：与 routers/feishu/ 镜像对称的分类收敛。

身份说明：除 report.py 走应用身份（tenant_access_token，app_id+secret 直换）
外，其余子模块全部走用户身份（user_access_token，OAuth 按后台登录用户隔离
落库 Supabase feishu_user_tokens 表，service key 访问，RLS 拒绝直连）。

- _http.py    HTTP 基建：环境常量与 scope、错误三件套（FeishuAuthError /
              FeishuRateLimitError / FeishuRemoteError）、进程内缓存与频控
              冷却、call_with_rate_limit_wait、api_get / api_post_json 封装
- auth.py     凭证与 OAuth：token 落库续期、授权链接 / 一次性 state /
              code 换 token、open_id 取用（docs / chat 共用）
- docs.py     Drive 云盘 / Wiki 文档只读列表（user 级 TTL 缓存 + 频控冷却）
- stats.py    文件流量统计（按需查询 + 落库 5 分钟复用 + doc→docx 探测回退）
- chat.py     私聊会话登记与消息查看 / 代发（IM，需用户身份）
- report.py   文档快照任务：导出 PDF → 上传桶 → 落库（tenant 身份，双入口共享）
- __main__.py CLI 测试入口：python -m jobs.feishu drive|wiki|stats；
              chat 的 CLI 在本包 chat.py 底部：python -m jobs.feishu.chat ...
"""
