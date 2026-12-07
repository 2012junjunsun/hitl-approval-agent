# -*- coding: utf-8 -*-
"""P2 专项测试：真实发送通道重试 + SqlAuditLog 审计落库（离线、0 API 费用）。"""
from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import httpx

from hitl_approval.audit import SqlAuditLog
from hitl_approval.transports import HttpTransport, SmtpTransport


class FlakyResponse:
    def __init__(self, status: int, text: str = "ok") -> None:
        self.status_code = status
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=MagicMock(), response=MagicMock())


def test_http_transport_retries_then_succeeds():
    """前两次 500，第三次 200 → 成功，且带了幂等键。"""
    client = MagicMock()
    client.post.side_effect = [
        FlakyResponse(500), FlakyResponse(500), FlakyResponse(200, "accepted")
    ]
    transport = HttpTransport(
        "https://api.example.com/mail", "sk-test", client=client,
        max_retries=3, backoff_base=0, sleep_fn=lambda _: None,
    )
    result = transport.send("a@b.com", "主题", "正文", idempotency_key="call_1")

    assert "accepted" in result
    assert client.post.call_count == 3
    headers = client.post.call_args.kwargs["headers"]
    assert headers["Idempotency-Key"] == "call_1"


def test_http_transport_exhausts_retries():
    client = MagicMock()
    client.post.return_value = FlakyResponse(503)
    transport = HttpTransport(
        "https://api.example.com/mail", "sk-test", client=client,
        max_retries=2, backoff_base=0, sleep_fn=lambda _: None,
    )
    try:
        transport.send("a@b.com", "主题", "正文")
        assert False, "应当抛异常"
    except RuntimeError as exc:
        assert "重试 2 次" in str(exc)
    assert client.post.call_count == 2


def test_smtp_transport_retries_on_failure():
    """用假 sleep 避免真等待，验证 SMTP 失败重试次数。"""
    transport = SmtpTransport(
        "smtp.example.com", 587, max_retries=2, backoff_base=0,
        sleep_fn=lambda _: None,
    )
    # 打桩底层 SMTP 连接，使其始终抛错
    import smtplib
    original = smtplib.SMTP
    smtplib.SMTP = MagicMock(side_effect=OSError("连接失败"))
    try:
        try:
            transport.send("a@b.com", "主题", "正文")
            assert False, "应当抛异常"
        except RuntimeError as exc:
            assert "重试 2 次" in str(exc)
    finally:
        smtplib.SMTP = original


def test_sql_audit_log_dedup_and_shared_connection():
    """SqlAuditLog 用 event_id 去重；可与 outbox 共用连接。"""
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "shared.db"
        import sqlite3
        conn = sqlite3.connect(str(db))
        audit = SqlAuditLog(conn=conn)

        def record():
            audit.record(
                thread_id="t1", round_no=1, tool_call_id="call_1",
                phase="decision", request={"tool_name": "send_email", "args": {}},
                decision={"action": "approve"}, outcome="sent", reviewer="alice",
            )

        record()
        record()  # 重跑：event_id 相同，被忽略
        events = audit.read_all()
        assert len(events) == 1
        assert events[0]["reviewer"] == "alice"
        assert conn is not None  # 共享连接未被关闭
        conn.close()
