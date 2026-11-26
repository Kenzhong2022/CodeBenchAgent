"""工具调用能力冒烟测试工具（mock 数据，无外部依赖）。

用途：验证 LangChain Agent 是否真实发起了工具调用、拿到结果后再回答。
"""
import random

from langchain_core.tools import tool


@tool
def get_weather(city: str) -> str:
    """查询指定城市当前的天气情况。"""
    weather = random.choice(["晴", "多云", "小雨", "阴"])
    temp = random.randint(5, 35)
    return f"{city} 当前天气：{weather}，气温 {temp}°C（模拟数据）"
