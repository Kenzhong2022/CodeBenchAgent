"""Gemini 客户端统一配置：模型名、密钥、代理。

代理说明：google-genai 底层用 httpx，只读环境变量代理（不读 Windows 系统代理注册表），
本模块启动时把系统代理同步进环境变量，保证本机代理（Clash 等）场景下可用。
"""
import os
import urllib.request

from dotenv import load_dotenv

load_dotenv()

# 新用户默认模型（gemini-2.5-flash 已对新用户下线）；可用 GEMINI_MODEL 环境变量切换
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
API_KEY = os.environ["GEMINI_API_KEY"]

# 前端下拉可选模型白名单（防任意模型串注入，按可用性维护）
ALLOWED_MODELS = (
    "gemini-3.6-flash",       # 上一代通用 Flash，适合常规自动化与多模态任务
    "gemini-3.5-flash-lite",  # 高吞吐、低延迟，适合文档解析与轻量级 Agent 子任务
    "gemini-3.1-flash-lite",  # 当前默认
)


def _ensure_proxy():
    """@describe: 把系统代理（Windows 注册表）同步到 HTTPS_PROXY 环境变量。"""
    if os.environ.get("HTTPS_PROXY"):
        return
    proxies = urllib.request.getproxies()
    url = proxies.get("https") or proxies.get("http")
    if url:
        os.environ["HTTPS_PROXY"] = url


_ensure_proxy()


def build_llm(temperature: float = 0.2, model: str | None = None):
    """@describe: 构建 Gemini Chat 模型实例（结构化输出/工具绑定都在它之上做）。

    model 传白名单内的模型名则覆盖默认；max_retries=1 + timeout 快速失败：
    Google 过载时内部默认指数退避重试可达数分钟，表现为请求"卡死"，
    限制后最坏 ~2 分钟内抛错，由上层决定重试或提示。
    """
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(model=model or MODEL, temperature=temperature,
                                  google_api_key=API_KEY,
                                  timeout=60, max_retries=1)
