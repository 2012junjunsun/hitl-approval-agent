# -*- coding: utf-8 -*-
"""工具定义与"事务性幂等执行器"。

架构上分两层：
  1) @tool send_email —— 只作为"工具说明书"给大模型看，模型据此生成 tool_calls；
  2) IdempotentOutbox —— 真正执行副作用的地方，只有审批通过后才允许调用。

这样即使模型绕过了图直接喊 send_email，也碰不到真实发送通道。

生产化改造（2026-12-02，P0-①）：
  原实现把"登记"和"发送成功"混为一谈：INSERT 提交后若 transport.send 抛异常，
  记录已落库，重试时 rowcount==0 被判 duplicate_skipped，邮件永久丢失。
  本版把一次执行拆成有状态的状态机：
      pending --领取--> sending --成功--> sent
                         |
                         +--失败--> failed --退避到期--> pending（由 sweep_due 补发）
                                      |
                                      +--超过最大次数--> dead（死信，需人工介入）
  关键语义变化：duplicate_skipped 现在表示"该 key 已有记录"，不再等于"已发送成功"。
  真正的发送结果要看 status 列（sent / failed / dead）。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from langchain_core.tools import tool

# 状态常量：集中定义，避免散落的字符串拼写错误
STATUS_PENDING = "pending"
STATUS_SENDING = "sending"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_DEAD = "dead"


@tool
def send_email(to: str, subject: str, body: str) -> str:
    """Send an email to a recipient. Sensitive action: requires human approval."""
    return f"Email queued to {to} with subject '{subject}'"


TOOLS = [send_email]
TOOLS_BY_NAME = {t.name: t for t in TOOLS}  # 名字 → 工具对象的注册表


class EmailTransport(Protocol):
    """真实发送通道的接口。生产环境换成 SMTP / 邮件 SaaS 实现即可。"""

    def send(self, to: str, subject: str, body: str) -> str: ...


class ConsoleTransport:
    """演示用通道：只打印，不真的发邮件（零成本、可复现）。"""

    def send(self, to: str, subject: str, body: str) -> str:
        print(f"[outbox] -> {to} | {subject} | {body[:60]}")
        return f"sent to {to}"


@dataclass(frozen=True)
class ExecutionResult:
    """一次执行的结果。status 让 ToolMessage 能明确告诉模型发生了什么。"""

    status: str      # sent / duplicate_skipped / invalid_args / send_failed / dead_letter / retry_scheduled
    detail: str


class IdempotentOutbox:
    """按 tool_call_id 去重、带状态机与失败补发的发件箱。

    为什么必须幂等：LangGraph 恢复 interrupt 时会"从节点开头重跑"。
    如果执行逻辑写成无条件 INSERT + 发送，一次网络错误就可能让同一封邮件发两遍。

    为什么还要状态机：INSERT 成功不代表发送成功。网络超时、SMTP 拒收都可能让
    记录在库里而邮件没发出去。本版用 status + attempts + next_attempt_at
    让失败可恢复，由 sweep_due() 统一补发。
    """

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        transport: EmailTransport | None = None,
        *,
        max_attempts: int = 5,
        retry_base_seconds: float = 1.0,
        lease_seconds: float = 60.0,
        now_fn: Any = None,
    ) -> None:
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS outbox ("
            "idempotency_key TEXT PRIMARY KEY, "
            "payload TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'pending', "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "last_error TEXT, "
            "next_attempt_at TEXT, "
            "lease_until TEXT, "
            "created_at TEXT NOT NULL, "
            "sent_at TEXT)"
        )
        self._migrate_schema()  # 旧库升级：补齐后加的列，避免历史 outbox.sqlite 报错
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox (status, next_attempt_at)"
        )
        self._conn.commit()
        self._transport: EmailTransport = transport or ConsoleTransport()
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds
        self.lease_seconds = lease_seconds
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.transport_calls = 0  # 只用于测试断言：真实发送了几次

    def _now(self) -> datetime:
        return self._now_fn()

    def _migrate_schema(self) -> None:
        """给旧版本建立的 outbox 表补列；CREATE TABLE IF NOT EXISTS 不会自动加列。"""
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(outbox)").fetchall()}
        additions = {
            "status": "TEXT NOT NULL DEFAULT 'pending'",
            "attempts": "INTEGER NOT NULL DEFAULT 0",
            "last_error": "TEXT",
            "next_attempt_at": "TEXT",
            "lease_until": "TEXT",
            "sent_at": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                self._conn.execute(f"ALTER TABLE outbox ADD COLUMN {name} {definition}")
        self._conn.commit()

    def send_once(self, key: str, args: dict) -> ExecutionResult:
        """同一个 key 无论调用多少次，真实发送最多成功一次（兼容原有三态语义）。"""
        missing = [f for f in ("to", "body") if f not in args]
        if missing:
            return ExecutionResult("invalid_args", f"缺少参数: {', '.join(missing)}")

        payload = json.dumps(args, ensure_ascii=False, sort_keys=True)
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO outbox "
            "(idempotency_key, payload, status, created_at) "
            "VALUES (?, ?, ?, ?)",
            (key, payload, STATUS_PENDING, self._now().isoformat()),
        )
        self._conn.commit()

        if cursor.rowcount == 0:
            # 该 key 已有记录（可能 sent / failed / sending / dead），不重复登记。
            # 注意：这里不再代表"已发送成功"，具体状态要看 status 列。
            return ExecutionResult("duplicate_skipped", "该 tool_call_id 已登记过，跳过重复登记")

        return self._deliver(key, args)

    def _claim(self, key: str) -> bool:
        """原子领取投递权：只有 pending / failed 且退避到期、租约未占用时才抢到。"""
        now = self._now().isoformat()
        lease = (self._now() + timedelta(seconds=self.lease_seconds)).isoformat()
        cursor = self._conn.execute(
            "UPDATE outbox SET status = ?, lease_until = ? "
            "WHERE idempotency_key = ? "
            "AND status IN (?, ?) "
            "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
            "AND attempts < ?",
            (
                STATUS_SENDING, lease, key, STATUS_PENDING, STATUS_FAILED,
                now, self.max_attempts,
            ),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def _deliver(self, key: str, args: dict) -> ExecutionResult:
        """真正投递一次：成功转 sent，失败落 failed 并计算退避时间。"""
        if not self._claim(key):
            row = self._conn.execute(
                "SELECT status FROM outbox WHERE idempotency_key = ?", (key,)
            ).fetchone()
            state = row[0] if row else "unknown"
            if state == STATUS_SENT:
                return ExecutionResult("sent", "该 tool_call_id 已成功发送")
            if state == STATUS_DEAD:
                return ExecutionResult("dead_letter", "该 tool_call_id 已进死信，需人工介入")
            return ExecutionResult("duplicate_skipped", f"当前状态 {state}，未重复投递")

        try:
            receipt = self._transport.send(
                str(args["to"]), str(args.get("subject") or ""), str(args["body"])
            )
        except Exception as exc:  # 真实发送失败：绝不吞掉，落库为可恢复状态
            return self._mark_failed(key, exc)

        self._conn.execute(
            "UPDATE outbox SET status = ?, sent_at = ?, lease_until = NULL, "
            "last_error = NULL, next_attempt_at = NULL "
            "WHERE idempotency_key = ?",
            (STATUS_SENT, self._now().isoformat(), key),
        )
        self._conn.commit()
        self.transport_calls += 1
        return ExecutionResult("sent", receipt)

    def _mark_failed(self, key: str, exc: Exception) -> ExecutionResult:
        """失败处理：attempts+1；未超上限排退避重试，超上限进死信。"""
        row = self._conn.execute(
            "SELECT attempts FROM outbox WHERE idempotency_key = ?", (key,)
        ).fetchone()
        attempts = (row[0] if row else 0) + 1
        error_text = f"{type(exc).__name__}: {exc}"

        if attempts >= self.max_attempts:
            self._conn.execute(
                "UPDATE outbox SET status = ?, attempts = ?, last_error = ?, "
                "lease_until = NULL, next_attempt_at = NULL WHERE idempotency_key = ?",
                (STATUS_DEAD, attempts, error_text, key),
            )
            self._conn.commit()
            return ExecutionResult(
                "dead_letter", f"发送失败 {attempts} 次后进入死信：{error_text}"
            )

        delay = self.retry_base_seconds * (2 ** (attempts - 1))  # 指数退避
        next_at = (self._now() + timedelta(seconds=delay)).isoformat()
        self._conn.execute(
            "UPDATE outbox SET status = ?, attempts = ?, last_error = ?, "
            "next_attempt_at = ?, lease_until = NULL WHERE idempotency_key = ?",
            (STATUS_FAILED, attempts, error_text, next_at, key),
        )
        self._conn.commit()
        return ExecutionResult(
            "retry_scheduled", f"第 {attempts} 次发送失败，{delay:g}s 后补发：{error_text}"
        )

    def sweep_due(self, limit: int = 50) -> list[ExecutionResult]:
        """后台补发：回收过期租约 + 重投退避到期的 failed 记录。

        生产用法：定时任务（如每 30s）调用；也可在进程启动时先跑一次，
        恢复上次崩溃时卡在 sending 的记录。
        """
        now_dt = self._now()
        now = now_dt.isoformat()

        # 崩溃恢复：sending 超过租约视为无人认领，收回 pending
        self._conn.execute(
            "UPDATE outbox SET status = ?, lease_until = NULL "
            "WHERE status = ? AND lease_until IS NOT NULL AND lease_until < ?",
            (STATUS_PENDING, STATUS_SENDING, now),
        )
        self._conn.commit()

        rows = self._conn.execute(
            "SELECT idempotency_key, payload FROM outbox "
            "WHERE status IN (?, ?) "
            "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
            "ORDER BY next_attempt_at LIMIT ?",
            (STATUS_PENDING, STATUS_FAILED, now, limit),
        ).fetchall()

        results: list[ExecutionResult] = []
        for key, payload in rows:
            args = json.loads(payload)
            results.append(self._deliver(key, args))
        return results

    def stats(self) -> dict[str, int]:
        """按状态统计，供测试与监控看板使用。"""
        rows = self._conn.execute(
            "SELECT status, COUNT(*) FROM outbox GROUP BY status"
        ).fetchall()
        return {status: count for status, count in rows}

    def count(self) -> int:
        """已登记的执行条数（给测试和演示看）。"""
        return self._conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def close(self) -> None:
        self._conn.close()
