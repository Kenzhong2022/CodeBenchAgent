"""Supabase Storage 展示名与对象 key 的编解码工具。

Storage 的 key 校验（InvalidKey）只接受字母 / 数字 / 点 / 下划线 / 中划线，
中文等非 ASCII 字符的展示名需整体编码为 base64url 后存入 key，展示时再解码还原。
凡涉及「用户可读名称 ↔ 存储 key」转换的业务统一消费本模块，禁止各自实现。
"""

import base64
import re

# 视为不安全（需编码）的字符：字母 / 数字 / 点 / 下划线 / 中划线之外的部分
UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
# 编码 key 的前缀标记：还原时据此判断是否需要解码
KEY_PREFIX = "n_"


def encode_display_name(display_name: str) -> str:
    """由展示名生成 Storage 合法 key：纯安全字符原样使用；
    含中文等字符时整体 base64url 编码（前缀 n_ 标记）。
    base64url 的字母表（含 - 与 _）是 Storage 合法字符集的子集，必定通过校验。
    编码是单射：同名文件得到同一个 key，天然实现同名覆盖。"""
    if not UNSAFE_KEY_CHARS.search(display_name):
        return display_name
    encoded = base64.urlsafe_b64encode(display_name.encode("utf-8")).decode("ascii")
    return KEY_PREFIX + encoded.rstrip("=")


def decode_display_name(key: str) -> str:
    """由 Storage key 还原展示名：n_ 前缀的 key 解码 base64url，其余原样返回。"""
    if key.startswith(KEY_PREFIX):
        blob = key[len(KEY_PREFIX) :]
        try:
            padded = blob + "=" * (-len(blob) % 4)
            return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        except Exception:
            pass
    return key
