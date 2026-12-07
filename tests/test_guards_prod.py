# -*- coding: utf-8 -*-
"""P2-④/⑤ 专项测试：敏感词归一化、模型护栏、外部密钥源（离线、0 API 费用）。"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from hitl_approval.graph import assess_risk, normalize_text
from hitl_approval.guards import CostTracker, RateLimiter, TokenBudget
from hitl_approval.llm import resolve_llm_config


def test_normalize_text_defeats_common_bypasses():
    """全角、大小写、插空格/标点等绕过方式被归一化后仍能命中。"""
    assert normalize_text("ＰＡＹＭＥＮＴ") == "payment"
    assert normalize_text("请付 款") == "请付款"
    assert normalize_text("转-账") == "转账"
    assert "付款" in normalize_text("请 付 款 100 元")


def test_assess_risk_with_obfuscated_sensitive_word():
    """内域 + 变形敏感词仍判为高风险。"""
    assert assess_risk("send_email", {
        "to": "a@company.com", "body": "请 付 款 100 元"
    }) == "high"
    assert assess_risk("send_email", {
        "to": "a@company.com", "body": "ＰＡＹＭＥＮＴ"
    }) == "high"
    assert assess_risk("send_email", {
        "to": "a@company.com", "body": "日常同步"
    }) == "low"


def test_rate_limiter_blocks_over_budget():
    now = [0.0]
    limiter = RateLimiter(max_calls=2, interval=60, time_fn=lambda: now[0])
    limiter.check()
    limiter.check()
    with pytest.raises(RuntimeError, match="限流"):
        limiter.check()
    now[0] = 61  # 窗口重置
    limiter.check()


def test_token_budget_blocks_over_budget():
    budget = TokenBudget(max_tokens=20)
    budget.check_and_add("x" * 40)  # 约 10 token
    with pytest.raises(RuntimeError, match="预算超限"):
        budget.check_and_add("x" * 100)


def test_cost_tracker_summary():
    class Usage:
        prompt_tokens = 100
        completion_tokens = 50

    tracker = CostTracker(price_per_1k=0.01)
    tracker.record(Usage(), "t1")
    summary = tracker.summary()
    assert summary["calls"] == 1
    assert summary["total_tokens"] == 150
    assert summary["estimated_cost"] == pytest.approx(0.0015)


def test_secret_provider_overrides_env():
    """外部密钥源优先于环境变量，支持轮换。"""
    values = iter(["sk-vault-1", "sk-vault-2"])
    with patch.dict("os.environ", {"SILICONFLOW_API_KEY": "sk-env"}, clear=True):
        cfg1 = resolve_llm_config(secret_provider=lambda: next(values))
        cfg2 = resolve_llm_config(secret_provider=lambda: next(values))
    assert cfg1.api_key == "sk-vault-1"
    assert cfg2.api_key == "sk-vault-2"
