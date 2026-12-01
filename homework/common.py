"""D2-D3 公共模块：统一的模型接入。所有 pattern 文件都 import 这里的 get_llm。

为什么用 ChatOpenAI 而不是 langchain-deepseek 包：
OpenAI 兼容接口最稳、少一个依赖。想用官方集成包的话：
uv add langchain-deepseek，然后 init_chat_model("deepseek:deepseek-flash")。

服务商二选一（按环境变量自动判断）：
  1. 硅基流动（day01 用的那套）：export SILICONFLOW_API_KEY="sk-..."
  2. DeepSeek 官方（课程 README 默认）：export DEEPSEEK_API_KEY="sk-..."
优先用硅基流动；没设置就回退到 DeepSeek 官方，行为和改动前完全一致。
"""
import os

from langchain_openai import ChatOpenAI


def get_llm(temperature: float = 0) -> ChatOpenAI:
    # 优先：day01 的硅基流动
    sf_key = os.environ.get("SILICONFLOW_API_KEY")
    if sf_key:
        return ChatOpenAI(
            model="deepseek-ai/DeepSeek-V3",
            api_key=sf_key,
            base_url="https://api.siliconflow.cn/v1",
            temperature=temperature,
        )
    # 回退：课程默认的 DeepSeek 官方
    return ChatOpenAI(
        model="deepseek-flash",
        api_key=os.environ["DEEPSEEK_API_KEY"],
        base_url="https://api.deepseek.com",
        temperature=temperature,
    )
