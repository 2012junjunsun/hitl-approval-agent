# -*- coding: utf-8 -*-
"""模型调用护栏与成本追踪（P2-④）。

三个能力：
  1) RateLimiter：并发/频率限流，防止模型被高频调用导致费用失控；
  2) TokenBudget：估算 token 消耗并在超预算时抛错，避免单次会话烧钱；
  3) CostTracker：记录每次调用的 token 与费用，供监控与对账。

设计为独立模块、可选注入，不改动核心图逻辑；测试可用假时钟/假计数器。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class UsageRecord:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    thread_id: str = ""
    ts: float = field(default_factory=time.time)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class RateLimiter:
    """简单令牌桶：每 interval 秒最多 max_calls 次调用。

    fail-fast：超出时抛 RuntimeError，由上层决定重试或拒绝，不静默放行。
    """

    def __init__(
        self,
        max_calls: int = 60,
        interval: float = 60.0,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_calls = max_calls
        self.interval = interval
        self._time_fn = time_fn
        self._window_start = time_fn()
        self._count = 0
        self._lock = threading.Lock()

    def check(self) -> None:
        with self._lock:
            now = self._time_fn()
            if now - self._window_start >= self.interval:
                self._window_start = now
                self._count = 0
            if self._count >= self.max_calls:
                raise RuntimeError(
                    f"模型调用超出限流：{self.max_calls} 次 / {self.interval}s"
                )
            self._count += 1


class TokenBudget:
    """会话级 token 预算：累计超过上限即抛错，防止费用失控。

    使用粗粒度估算（4 字符 ≈ 1 token）；真实生产应读 API 返回的 usage 字段。
    """

    def __init__(self, max_tokens: int = 100_000) -> None:
        self.max_tokens = max_tokens
        self.used = 0
        self._lock = threading.Lock()

    @staticmethod
    def estimate(messages: Any) -> int:
        text = str(messages)
        return max(1, len(text) // 4)

    def check_and_add(self, messages: Any) -> int:
        cost = self.estimate(messages)
        with self._lock:
            if self.used + cost > self.max_tokens:
                raise RuntimeError(
                    f"token 预算超限：已用 {self.used}，本次约 {cost}，上限 {self.max_tokens}"
                )
            self.used += cost
        return cost


class CostTracker:
    """记录每次调用的 token 与估算费用，供监控/对账。"""

    def __init__(self, price_per_1k: float = 0.0) -> None:
        self.price_per_1k = price_per_1k
        self.records: list[UsageRecord] = []
        self._lock = threading.Lock()

    def record(self, usage: Any, thread_id: str = "") -> None:
        rec = UsageRecord(
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
            thread_id=thread_id,
        )
        with self._lock:
            self.records.append(rec)

    @property
    def total_tokens(self) -> int:
        return sum(r.total_tokens for r in self.records)

    @property
    def estimated_cost(self) -> float:
        return self.total_tokens / 1000 * self.price_per_1k

    def summary(self) -> dict[str, Any]:
        return {
            "calls": len(self.records),
            "total_tokens": self.total_tokens,
            "estimated_cost": round(self.estimated_cost, 6),
        }
