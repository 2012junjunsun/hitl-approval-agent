# -*- coding: utf-8 -*-
"""离线测试：不调用任何真实 LLM，0 API 费用，覆盖 approve/edit/reject/幂等/循环保护。

pytest 风格：fixture 按需注入假模型与测试替身、普通函数 + 裸 assert、tmp_path 自动清理。
原 11 个 unittest.TestCase 用例一对一迁移，用例名保持不变，方便对照学习。

运行（项目自带 .venv，先执行 uv sync --all-extras）：
    uv run pytest -q
    或 .venv\\Scripts\\python.exe -m pytest -q
    单独重跑一个用例：.venv\\Scripts\\python.exe -m pytest -q -k hex_tool_call_id

注意：本文件已不含 unittest.TestCase，`python -m unittest discover` 会收集到 0 个用例。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command
from pydantic import ValidationError

from hitl_approval.audit import JsonlAuditLog
from hitl_approval.graph import assess_risk, build_graph, initial_state, wrap_resume
from hitl_approval.llm import load_project_dotenv, resolve_llm_config
from hitl_approval.models import ReviewDecision
from hitl_approval.tools import IdempotentOutbox

QUESTION = "给 alice@example.com 发邮件说会议改到下午三点"


def draft(call_id: str = "call_1", to: str = "alice@example.com") -> AIMessage:
    """造一条"模型请求发邮件"的 AIMessage。"""
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "send_email",
                "args": {"to": to, "subject": "会议变更", "body": "明天下午三点"},
                "id": call_id,
            }
        ],
    )


class FakeLLM:
    """按脚本逐条返回消息；bind_tools 无操作，因为回复里已带 tool_calls。"""

    def __init__(self, replies: list[AIMessage]) -> None:
        self.replies = list(replies)
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        return reply


class RecordingTransport:
    """记录真实发送了什么，便于断言 edit 分支确实覆盖了参数。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send(self, to: str, subject: str, body: str) -> str:
        self.sent.append({"to": to, "subject": subject, "body": body})
        return f"sent to {to}"


@pytest.fixture
def transport() -> RecordingTransport:
    """每个用例一个干净的记录器，用例之间互不污染。"""
    return RecordingTransport()


@pytest.fixture
def outbox(transport: RecordingTransport):
    """注入假通道；yield 之后做 teardown，等价于原 tearDown 里的 close()。"""
    box = IdempotentOutbox(transport=transport)
    yield box
    box.close()


@pytest.fixture
def audit(tmp_path: Path) -> JsonlAuditLog:
    """tmp_path 是 pytest 内置 fixture：自动建临时目录，用例结束后自动清理。"""
    return JsonlAuditLog(tmp_path / "audit.jsonl")


@pytest.fixture
def config() -> dict:
    """双层 config 是 LangGraph 的硬要求：thread_id 必须放在 configurable 里。"""
    return {"configurable": {"thread_id": "test-thread"}}


def make_graph(
    replies: list[AIMessage],
    *,
    outbox: IdempotentOutbox,
    audit: JsonlAuditLog,
    max_rounds: int = 3,
):
    """把假模型、发件箱、审计日志注入图；替代原 TestCase 的 _graph 辅助方法。"""
    return build_graph(
        llm=FakeLLM(replies),
        outbox=outbox,
        audit=audit,
        max_approval_rounds=max_rounds,
    )


def start(graph, config: dict):
    """从 START 跑到审批门；替代原 _start。"""
    return graph.invoke(initial_state(QUESTION), config=config)


def resume(graph, decisions: dict, config: dict):
    """带人工决策恢复；替代原 _resume。

    默认给决策补 reviewer_role=admin，代表"测试里的审批人有全部权限"。
    这样旧用例聚焦它原本要验证的行为（发信/拒绝/编辑/幂等），
    权限校验由新增的 test_permission_* 用例单独验证。
    """
    enriched = {
        call_id: ({"reviewer_role": "admin", **d} if isinstance(d, dict) else d)
        for call_id, d in decisions.items()
    }
    return graph.invoke(Command(resume=enriched), config=config)


# ---------- 图行为测试（原 HitlGraphTests，7 个用例） ----------


def test_approve_sends_once_and_finishes(outbox, transport, audit, config):
    graph = make_graph([draft(), AIMessage(content="已发送，请确认。")], outbox=outbox, audit=audit)
    first = start(graph, config)
    assert "__interrupt__" in first

    payload = first["__interrupt__"][0].value
    json.dumps(payload)  # 载荷必须可 JSON 序列化
    assert payload["kind"] == "approval_request"
    assert payload["requests"][0]["risk"] == "high"

    final = resume(graph, {"call_1": {"action": "approve"}}, config)
    assert "__interrupt__" not in final
    tool_msgs = [m for m in final["messages"] if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert "sent" in tool_msgs[0].content
    assert tool_msgs[0].tool_call_id == "call_1"
    assert outbox.count() == 1
    assert transport.sent[0]["to"] == "alice@example.com"
    assert "已发送" in final["messages"][-1].content

    events = audit.read_all()
    assert [e["phase"] for e in events] == ["decision", "execution"]
    assert events[-1]["outcome"] == "sent"


def test_hex_tool_call_id_resume_needs_envelope(outbox, audit):
    """回归真模型 bug：tool_call_id 是 32 位 hex 时，裸 dict 会被当成 interrupt-id 映射。

    硅基流动 / DeepSeek-V3 实测返回 01a1c4b7221ad5d704e4ff90fa6c5c7b，
    正好匹配 LangGraph 的 is_xxh3_128_hexdigest（[0-9a-f]{32}）。
    这个用例用假模型离线复现，0 API 费用。
    """
    hex_id = "01a1c4b7221ad5d704e4ff90fa6c5c7b"

    # 场景 A：裸 dict（错误写法）——resume 被静默忽略，仍停在审批门
    cfg_a = {"configurable": {"thread_id": "hex-bare"}}
    g_a = make_graph([draft(hex_id), AIMessage(content="已发送。")], outbox=outbox, audit=audit)
    assert "__interrupt__" in g_a.invoke(initial_state(QUESTION), config=cfg_a)
    stuck = g_a.invoke(Command(resume={hex_id: {"action": "approve"}}), config=cfg_a)
    assert "__interrupt__" in stuck
    assert outbox.count() == 0

    # 场景 B：套信封（正确写法）——决策被消费，流程推进到 END 且只发一封
    cfg_b = {"configurable": {"thread_id": "hex-envelope"}}
    g_b = make_graph([draft(hex_id), AIMessage(content="已发送。")], outbox=outbox, audit=audit)
    g_b.invoke(initial_state(QUESTION), config=cfg_b)
    done = g_b.invoke(
        Command(resume=wrap_resume({hex_id: {"action": "approve", "reviewer_role": "admin"}})),
        config=cfg_b,
    )
    assert "__interrupt__" not in done
    assert done["approval_round"] == 1
    assert outbox.count() == 1


def test_reject_feeds_reason_back_and_agent_retries(outbox, transport, audit, config):
    graph = make_graph(
        [
            draft("call_1"),
            draft("call_2", to="bob@example.com"),
            AIMessage(content="已按新收件人发送。"),
        ],
        outbox=outbox,
        audit=audit,
    )
    start(graph, config)
    second = resume(
        graph,
        {"call_1": {"action": "reject", "reason": "收件人写错了，改成 bob@example.com"}},
        config,
    )
    # 拒绝后 agent 必须带着理由重写并再次申请审批
    assert "__interrupt__" in second
    assert second["__interrupt__"][0].value["round"] == 2
    rejected = [m for m in second["messages"] if isinstance(m, ToolMessage)]
    assert "REJECTED" in rejected[-1].content
    assert "bob@example.com" in rejected[-1].content
    assert outbox.count() == 0  # 拒绝时绝不执行副作用

    payload2 = second["__interrupt__"][0].value
    call_id2 = payload2["requests"][0]["tool_call_id"]
    final = resume(graph, {call_id2: {"action": "approve"}}, config)
    assert "__interrupt__" not in final
    assert outbox.count() == 1
    assert transport.sent[0]["to"] == "bob@example.com"


def test_edit_overrides_model_arguments(outbox, transport, audit, config):
    graph = make_graph([draft(), AIMessage(content="已按修订内容发送。")], outbox=outbox, audit=audit)
    start(graph, config)
    edited = {"to": "bob@example.com", "subject": "【修订】会议变更", "body": "明天下午三点"}
    resume(graph, {"call_1": {"action": "edit", "edited_args": edited}}, config)
    assert transport.sent[0]["to"] == "bob@example.com"
    assert transport.sent[0]["subject"] == "【修订】会议变更"
    assert outbox.count() == 1


def test_outbox_is_idempotent_under_replay(outbox):
    args = {"to": "alice@example.com", "body": "hi"}
    first = outbox.send_once("same-key", args)
    second = outbox.send_once("same-key", args)
    assert first.status == "sent"
    assert second.status == "duplicate_skipped"
    assert outbox.transport_calls == 1
    assert outbox.count() == 1


def test_max_rounds_protection_stops_retry_loop(outbox, audit, config):
    graph = make_graph(
        [draft("call_1"), draft("call_2"), draft("call_3"), draft("call_4")],
        outbox=outbox,
        audit=audit,
        max_rounds=2,
    )
    start(graph, config)
    r1 = resume(graph, {"call_1": {"action": "reject", "reason": "不对"}}, config)
    r2 = resume(
        graph,
        {r1["__interrupt__"][0].value["requests"][0]["tool_call_id"]: {"action": "reject", "reason": "还是不对"}},
        config,
    )
    assert "__interrupt__" not in r2
    assert "审批轮次已用尽" in r2["messages"][-1].content
    assert outbox.count() == 0


def test_decision_model_enforces_business_rules():
    with pytest.raises(ValidationError):
        ReviewDecision(action="reject")  # 拒绝不给理由，模型无法改写
    with pytest.raises(ValidationError):
        ReviewDecision(action="edit")  # 编辑不给参数
    ok = ReviewDecision(action="approve")
    assert ok.reviewer == "human"


# ---------- 新增：动态风险分级 / 审批权限 / 超时降级 ----------


def test_assess_risk_by_domain_and_keywords():
    """风险分级是纯函数：外域 high、内域 low、敏感词 high、未知工具 medium。"""
    assert assess_risk("send_email", {"to": "a@example.com", "body": "hi"}) == "high"
    assert assess_risk("send_email", {"to": "a@company.com", "body": "hi"}) == "low"
    assert assess_risk("send_email", {"to": "a@company.com", "body": "请付款 100 元"}) == "high"
    assert assess_risk("unknown_tool", {}) == "medium"


def test_permission_denied_for_high_risk(outbox, transport, audit, config):
    """reviewer 角色无权批准 high 风险 → 降级拒绝、不发信、审计留痕。"""
    graph = make_graph([draft(), AIMessage(content="未执行。")], outbox=outbox, audit=audit)
    start(graph, config)
    final = resume(
        graph,
        {"call_1": {"action": "approve", "reviewer_role": "reviewer"}},
        config,
    )
    assert "__interrupt__" not in final
    assert outbox.count() == 0
    assert "无权批准" in [m.content for m in final["messages"] if isinstance(m, ToolMessage)][0]
    assert "permission_denied" in [e["outcome"] for e in audit.read_all()]


def test_admin_can_approve_high_risk(outbox, transport, audit, config):
    """admin 角色可批准 high 风险 → 正常发信（证明权限规则不是一刀切）。"""
    graph = make_graph([draft(), AIMessage(content="已发送。")], outbox=outbox, audit=audit)
    start(graph, config)
    final = resume(graph, {"call_1": {"action": "approve", "reviewer_role": "admin"}}, config)
    assert outbox.count() == 1
    assert [e["outcome"] for e in audit.read_all()][-1] == "sent"


def test_approval_timeout_auto_rejects(outbox, audit, config):
    """超时后即使人工批准也自动拒绝：假时钟保证确定性，0 API 费用、不 sleep。"""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    late = base + timedelta(minutes=10)
    # LangGraph 恢复时 approval_gate 会从节点开头重跑：
    # 第1次取值=首次发起，第2次=重跑时重算 deadline，第3次=重跑后的超时判定。
    # 前两次都给 base（保证 deadline 仍是 base+60s），第3次给 late 才触发超时。
    times = iter([base, base, late])
    graph = build_graph(
        llm=FakeLLM([draft(), AIMessage(content="超时未执行。")]),
        outbox=outbox,
        audit=audit,
        approval_timeout_seconds=60,
        now_fn=lambda: next(times, late),
    )
    first = graph.invoke(initial_state(QUESTION), config=config)
    assert first["__interrupt__"][0].value["deadline"] is not None
    final = graph.invoke(
        Command(resume=wrap_resume({"call_1": {"action": "approve", "reviewer_role": "admin"}})),
        config=config,
    )
    assert outbox.count() == 0
    assert final["expired"] is True
    assert "超时" in [e["reason"] for e in audit.read_all()][0]


# ---------- 真模型配置解析测试（原 RealLLMConfigTests，4 个用例，仍然 0 API 费用） ----------


def test_missing_key_raises_actionable_error():
    with patch.dict(os.environ, {}, clear=True):
        with pytest.raises(ValueError, match="SILICONFLOW_API_KEY"):
            resolve_llm_config()


def test_priority_parameter_over_env_over_default():
    env = {
        "SILICONFLOW_API_KEY": "sk-test-dummy",
        "SILICONFLOW_MODEL": "Qwen/Qwen3-8B",
    }
    with patch.dict(os.environ, env, clear=True):
        cfg = resolve_llm_config()
        assert cfg.model == "Qwen/Qwen3-8B"
        assert cfg.base_url == "https://api.siliconflow.cn/v1"
        assert resolve_llm_config(model="explicit/model").model == "explicit/model"
    with patch.dict(os.environ, {"SILICONFLOW_API_KEY": "sk-test-dummy"}, clear=True):
        assert resolve_llm_config().model == "deepseek-ai/DeepSeek-V3"


def test_safe_repr_never_leaks_key():
    with patch.dict(os.environ, {"SILICONFLOW_API_KEY": "sk-super-secret-123"}, clear=True):
        text = resolve_llm_config().safe_repr()
    assert "sk-super-secret-123" not in text
    assert "len=19" in text


def test_dotenv_only_fills_missing_variables(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 注释行应被跳过\n"
        "SILICONFLOW_API_KEY=from-dotenv\n"
        "SILICONFLOW_MODEL=Qwen/Qwen3-8B\n"
        "EMPTY_VAR=\n",
        encoding="utf-8",
    )
    with patch.dict(os.environ, {"SILICONFLOW_API_KEY": "from-system"}, clear=True):
        written = load_project_dotenv(env_file)
        assert os.environ["SILICONFLOW_API_KEY"] == "from-system"  # 环境变量优先
        assert os.environ["SILICONFLOW_MODEL"] == "Qwen/Qwen3-8B"
        assert "EMPTY_VAR" not in os.environ  # 空值不写入
        assert written == 1
