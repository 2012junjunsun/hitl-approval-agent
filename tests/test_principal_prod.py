# -*- coding: utf-8 -*-
"""P0-② 可信身份鉴权专项测试（离线、0 API 费用）。

验证：注入 principal_provider 后，调用方在 resume 里自报的 admin 被服务端
解析出的真实身份覆盖；未解析出身份时 fail-safe 降级为 viewer。
"""
from __future__ import annotations

from langchain_core.messages import AIMessage, ToolMessage

from hitl_approval.audit import JsonlAuditLog
from hitl_approval.graph import build_graph, initial_state, wrap_resume
from hitl_approval.models import Principal
from hitl_approval.tools import IdempotentOutbox

QUESTION = "给 alice@example.com 发邮件"


class FakeLLM:
    def __init__(self) -> None:
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        self.calls += 1
        if self.calls == 1:
            return AIMessage(content="", tool_calls=[{
                "name": "send_email",
                "args": {"to": "alice@example.com", "body": "内容"},
                "id": "call_1",
            }])
        return AIMessage(content="结束。")


def run(config_provider, self_reported_role: str):
    transport = RecordingTransport()
    box = IdempotentOutbox(transport=transport)
    audit = JsonlAuditLog("unused")  # 用内存路径避免落盘
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        audit = JsonlAuditLog(Path(d) / "audit.jsonl")
        graph = build_graph(
            llm=FakeLLM(), outbox=box, audit=audit,
            principal_provider=config_provider,
        )
        cfg = {"configurable": {"thread_id": "principal-test"}}
        graph.invoke(initial_state(QUESTION), config=cfg)
        final = graph.invoke(
            Command(resume=wrap_resume({
                "call_1": {
                    "action": "approve",
                    "reviewer": "attacker",
                    "reviewer_role": self_reported_role,
                }
            })),
            config=cfg,
        )
        events = audit.read_all()
    box.close()
    return final, events, transport


class RecordingTransport:
    def __init__(self) -> None:
        self.sent = []

    def send(self, to, subject, body):
        self.sent.append(to)
        return f"sent to {to}"


from langgraph.types import Command  # noqa: E402


def test_self_reported_admin_is_overridden_by_real_viewer():
    """调用方自报 admin，但服务端 Principal 是 viewer → 高风险邮件被拒，不发信。"""
    provider = lambda config: Principal(user_id="alice", role="viewer", source="jwt")
    final, events, transport = run(provider, "admin")

    assert transport.sent == []  # 没发信
    contents = [m.content for m in final["messages"] if isinstance(m, ToolMessage)]
    assert any("无权批准" in c for c in contents)
    # 审计记录的是真实身份，不是攻击者自报的 "attacker"
    assert all(e["reviewer"] == "alice" for e in events)


def test_real_admin_can_approve_despite_no_self_report():
    """服务端 Principal 是 admin，即使请求没自报角色也能批准高风险。"""
    provider = lambda config: Principal(user_id="boss", role="admin", source="sso")
    final, events, transport = run(provider, "viewer")

    assert transport.sent == ["alice@example.com"]
    assert any(e["outcome"] == "sent" for e in events)
    assert all(e["reviewer"] == "boss" for e in events)


def test_unresolved_principal_fails_safe():
    """provider 返回 None（解析不出身份）→ viewer，拒绝批准。"""
    provider = lambda config: None
    final, events, transport = run(provider, "admin")

    assert transport.sent == []
    assert any(e["reviewer"] == "anonymous" for e in events)
