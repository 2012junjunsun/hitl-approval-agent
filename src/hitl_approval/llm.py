# -*- coding: utf-8 -*-
"""真实模型接入：硅基流动（SiliconFlow）的 OpenAI 兼容接口。

配置写法参照 day02-03_langgraph 下其他作业的 `common.py`：
    ChatOpenAI(model=..., temperature=..., api_key=..., base_url="https://api.siliconflow.cn/v1")
本模块在此之上补了三件工程化的事：
  1) 密钥只从环境变量 / .env 读取，绝不写进源码（可被 git 提交的代码里不能有密钥）；
  2) 型号、接入点、温度都可覆盖，方便换模型做对比实验；
  3) 延迟导入 langchain_openai，没装 real extra 时给出可执行的安装提示。

优先级（高 → 低）：函数参数 > 环境变量 > .env 文件 > 默认值。
默认 CLI 仍是离线假模型 ScriptedLLM（0 费用），只有 --llm real 才会走到这里。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_MODEL = "deepseek-ai/DeepSeek-V3"


@dataclass(frozen=True)
class LLMConfig:
    """把"连哪个服务、用哪个型号"收成一个不可变对象，方便打印和测试。"""

    api_key: str
    base_url: str
    model: str
    temperature: float

    def safe_repr(self) -> str:
        """给日志用的脱敏描述：只显示密钥长度，不显示密钥本身。"""
        return (
            f"model={self.model}, base_url={self.base_url}, "
            f"temperature={self.temperature}, api_key=***(len={len(self.api_key)})"
        )


def load_project_dotenv(path: str | Path | None = None) -> int:
    """读取项目根的 .env，只补齐"当前进程还没有"的变量，返回实际写入的条数。

    用标准库手写而不用 python-dotenv：少一个依赖，也方便初学者看清 ".env 到底是什么"——
    本质就是一行 `KEY=VALUE` 的文本，读进来塞进 os.environ 而已。
    已存在的环境变量（例如 Windows 用户级 SILICONFLOW_API_KEY）永远优先，不会被覆盖。
    """
    env_path = Path(path) if path else Path(__file__).resolve().parents[2] / ".env"
    if not env_path.is_file():
        return 0

    written = 0
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        # 空值不写入；已设置的环境变量不覆盖（环境变量 > .env）
        if key and value and key not in os.environ:
            os.environ[key] = value
            written += 1
    return written


def resolve_llm_config(
    model: str | None = None,
    temperature: float = 0.0,
    secret_provider: Any = None,
) -> LLMConfig:
    """纯函数：只解析配置、不联网、不构造模型对象，所以可以零成本单元测试。

    secret_provider（P2-⑤）：可选的外部密钥源 callable() -> str，用于对接
    Vault / AWS Secrets Manager / Azure Key Vault 等。优先级高于环境变量，
    便于密钥轮换（每次调用取最新值，无需重启进程）。默认 None 时行为不变。
    """
    api_key = ""
    if secret_provider is not None:
        api_key = str(secret_provider() or "").strip()
    if not api_key:
        api_key = os.environ.get("SILICONFLOW_API_KEY", "").strip()
    if not api_key:
        raise ValueError(
            "未找到 SILICONFLOW_API_KEY。三种方式任选其一：\n"
            "  1) Windows 用户级环境变量（本机已配置，重开终端即可生效）；\n"
            "  2) 当前终端临时设置：PowerShell 用 $env:SILICONFLOW_API_KEY=\"sk-...\"，"
            "CMD 用 set SILICONFLOW_API_KEY=sk-...；\n"
            "  3) 复制 .env.example 为 .env 并填入密钥（.env 已被 .gitignore 忽略）。"
        )
    return LLMConfig(
        api_key=api_key,
        base_url=os.environ.get("SILICONFLOW_BASE_URL", DEFAULT_BASE_URL).strip(),
        model=(model or os.environ.get("SILICONFLOW_MODEL") or DEFAULT_MODEL).strip(),
        temperature=temperature,
    )


def make_real_llm(model: str | None = None, temperature: float = 0.0) -> Any:
    """构造真正的 ChatOpenAI 实例；返回后由 graph.build_graph 负责 bind_tools(TOOLS)。"""
    cfg = resolve_llm_config(model=model, temperature=temperature)
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise ImportError(
            "使用 --llm real 需要 langchain-openai，请在项目目录执行：uv sync --extra real"
        ) from exc
    return ChatOpenAI(
        model=cfg.model,
        temperature=cfg.temperature,
        api_key=cfg.api_key,
        base_url=cfg.base_url,
    )
