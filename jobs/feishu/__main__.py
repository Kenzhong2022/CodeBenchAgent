"""CLI 测试入口：python -m jobs.feishu drive|wiki|stats <args>
（不走网页鉴权/限流，取最近一次网页授权用户的凭证直接验证飞书链路；
chat 链路的 CLI 在本包 chat.py 底部：python -m jobs.feishu.chat ...）
"""
import json
import sys

from db import supabase

from ._http import FeishuRateLimitError
from .docs import drive_files_for_user, wiki_nodes_for_space
from .stats import file_statistics


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    arg = sys.argv[2] if len(sys.argv) > 2 else ""
    if cmd not in ("drive", "wiki", "stats") or (
            cmd == "wiki" and len(sys.argv) > 3):
        print("用法: python -m jobs.feishu drive|wiki [space_id]|stats "
              "<file_token> [file_type]")
        print("说明: 取最近一次网页授权用户的凭证直接调用飞书接口，结果 JSON 输出")
        print("      wiki        拉「我的文档库」顶层节点（space_id=my_library）")
        print("      wiki <id>   拉指定空间的顶层节点")
        print("      stats <token> [type]  拉单个文件统计并落库，"
              "type 默认 docx（wiki 文档传 wiki + obj_token）")
        sys.exit(0)
    rows = (supabase.table("feishu_user_tokens").select("user_id")
            .neq("user_id", "__cli__")
            .order("updated_at", desc=True)
            .limit(1).execute().data)
    if not rows:
        print("落库中无用户凭证，请先在网页端完成飞书授权")
        sys.exit(1)
    try:
        user_id = rows[0]["user_id"]
        if cmd == "drive":
            items, cached = drive_files_for_user(user_id)
            origin = "缓存" if cached else "飞书实时"
            print(f"✅ {cmd} 成功（来源={origin}），{len(items)} 条：")
            print(json.dumps(items, ensure_ascii=False, indent=2))
        elif cmd == "wiki":
            items, cached = wiki_nodes_for_space(
                user_id, arg or "my_library")
            origin = "缓存" if cached else "飞书实时"
            print(f"✅ {cmd} 成功（来源={origin}），{len(items)} 条：")
            print(json.dumps(items, ensure_ascii=False, indent=2))
        elif cmd == "stats":
            ft = sys.argv[3] if len(sys.argv) > 3 else "docx"
            print("✅ 统计成功：", json.dumps(
                file_statistics(user_id, arg, ft, force=True),
                ensure_ascii=False, indent=2))
    except FeishuRateLimitError as e:
        print(f"⚠️ {e}")
        sys.exit(2)
    except Exception as e:
        print(f"❌ {type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
