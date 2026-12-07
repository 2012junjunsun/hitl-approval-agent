# -*- coding: utf-8 -*-
"""P0-① 事务性发件箱专项测试（全部离线、0 API 费用）。

覆盖原实现最致命的缺陷：发送失败后记录已落库，重试被判 duplicate_skipped，
邮件永久丢失。本文件用可控时钟 + 可控 transport 验证失败可恢复、死信与租约回收。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from hitl_approval.tools import (
    STATUS_DEAD,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_SENDING,
    IdempotentOutbox,
)

BASE = datetime(2026, 12, 2, tzinfo=timezone.utc)
ARGS = {"to": "client@x.com", "subject": "合同", "body": "请付款"}


class FailingTransport:
    """前 fail_times 次抛异常，之后成功。"""

    def __init__(self, fail_times: int = 1) -> None:
        self.fail_times = fail_times
        self.calls = 0

    def send(self, to: str, subject: str, body: str) -> str:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("SMTP 连接超时")
        return f"sent to {to}"


def make_clock():
    """可控时钟：每次调用按序列取值，用完保持在最后一个值。"""
    state = {"now": BASE}

    def now_fn() -> datetime:
        return state["now"]

    def advance(seconds: float) -> None:
        state["now"] += timedelta(seconds=seconds)

    return now_fn, advance


def test_send_failure_is_retried_via_sweep():
    """发送失败 → 记录 failed 可恢复；服务恢复后 sweep_due 补发成功。"""
    now_fn, advance = make_clock()
    transport = FailingTransport(fail_times=1)
    box = IdempotentOutbox(
        transport=transport, retry_base_seconds=10, now_fn=now_fn
    )

    first = box.send_once("call_001", ARGS)
    assert first.status == "retry_scheduled"
    assert box.stats()[STATUS_FAILED] == 1
    assert transport.calls == 1
    assert box.count() == 1  # 记录已登记，但这不等于发送成功

    # 退避未到：不补发
    assert box.sweep_due() == []
    assert transport.calls == 1

    # 时间推进到退避之后：自动补发成功
    advance(11)
    results = box.sweep_due()
    assert len(results) == 1
    assert results[0].status == "sent"
    assert box.stats()[STATUS_SENT] == 1
    assert transport.calls == 2  # 真发了两次：一次失败 + 一次成功
    box.close()


def test_duplicate_after_failure_does_not_resend_inline():
    """失败后同 key 再调 send_once 不重复发送；补发只由 sweep_due 负责。"""
    now_fn, _ = make_clock()
    transport = FailingTransport(fail_times=99)
    box = IdempotentOutbox(transport=transport, now_fn=now_fn)

    box.send_once("call_002", ARGS)
    again = box.send_once("call_002", ARGS)
    assert again.status == "duplicate_skipped"
    assert transport.calls == 1
    assert box.count() == 1
    box.close()


def test_max_attempts_moves_to_dead_letter():
    """连续失败超过上限 → 死信，不再自动补发。"""
    now_fn, advance = make_clock()
    transport = FailingTransport(fail_times=99)
    box = IdempotentOutbox(
        transport=transport, max_attempts=3, retry_base_seconds=1, now_fn=now_fn
    )

    r = box.send_once("call_003", ARGS)
    assert r.status == "retry_scheduled"
    for _ in range(5):
        advance(10)
        box.sweep_due()

    assert box.stats()[STATUS_DEAD] == 1
    assert transport.calls == 3  # 最多 3 次，停止重试
    advance(100)
    assert box.sweep_due() == []
    assert transport.calls == 3
    box.close()


def test_expired_lease_is_reclaimed_by_sweep():
    """进程崩溃卡在 sending 的记录，租约到期后被 sweep 回收并补发。"""
    now_fn, advance = make_clock()
    transport = FailingTransport(fail_times=0)
    box = IdempotentOutbox(transport=transport, lease_seconds=30, now_fn=now_fn)

    box.send_once("call_004", ARGS)
    assert box.stats()[STATUS_SENT] == 1  # 正常路径先发出

    # 手动模拟"上一进程崩溃时卡在 sending"
    box._conn.execute(
        "UPDATE outbox SET status = ?, lease_until = ? WHERE idempotency_key = ?",
        (STATUS_SENDING, (BASE - timedelta(seconds=1)).isoformat(), "call_004"),
    )
    box._conn.commit()

    box.sweep_due()
    # 租约回收后再次投递；崩溃点未知 → 至少一次语义，会再发一次
    assert box.stats()[STATUS_SENT] == 1
    assert transport.calls == 2
    box.close()


def test_legacy_schema_is_migrated(tmp_path):
    """旧库（只有三列）打开时自动补列，不报 no such column。"""
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE outbox (idempotency_key TEXT PRIMARY KEY, "
        "payload TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO outbox VALUES ('old_key', '{}', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    box = IdempotentOutbox(db_path=db)
    assert box.count() == 1
    assert box.stats()[STATUS_PENDING] == 1
    box.close()
