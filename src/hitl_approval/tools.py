# -*- coding: utf-8 -*-
"""工具定义与"幂等执行器"。

架构上分两层：
  1) @tool send_email —— 只作为"工具说明书"给大模型看，模型据此生成 tool_calls；
  2) IdempotentOutbox —— 真正执行副作用的地方，只有审批通过后才允许调用。

这样即使模型绕过了图直接喊 send_email，也碰不到真实发送通道。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from langchain_core.tools import tool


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

    status: str      # sent / duplicate_skipped / invalid_args
    detail: str


class IdempotentOutbox:
    """按 tool_call_id 去重的发件箱。

    为什么必须幂等：LangGraph 恢复 interrupt 时会"从节点开头重跑"。
    如果执行逻辑写成无条件 INSERT + 发送，一次网络错误就可能让同一封邮件发两遍。
    SQLite 的 INSERT OR IGNORE + 主键，是最 small 的幂等实现。
    """

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        transport: EmailTransport | None = None,
    ) -> None:
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS outbox ("
            "idempotency_key TEXT PRIMARY KEY, "
            "payload TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        self._conn.commit()
        self._transport: EmailTransport = transport or ConsoleTransport()
        self.transport_calls = 0  # 只用于测试断言：真实发送了几次

    def send_once(self, key: str, args: dict) -> ExecutionResult:
        """同一个 key 无论调用多少次，真实发送最多一次。"""
        missing = [f for f in ("to", "body") if f not in args]
        if missing:
            return ExecutionResult("invalid_args", f"缺少参数: {', '.join(missing)}")

        payload = json.dumps(args, ensure_ascii=False, sort_keys=True)
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO outbox (idempotency_key, payload, created_at) "
            "VALUES (?, ?, ?)",
            (key, payload, datetime.now(timezone.utc).isoformat()),
        )
        self._conn.commit()

        if cursor.rowcount == 0:
            # 已经发过：不重复执行副作用，只把事实告诉模型
            return ExecutionResult("duplicate_skipped", "该 tool_call_id 已执行过，跳过重复发送")

        receipt = self._transport.send(
            str(args["to"]), str(args.get("subject", "")), str(args["body"])
        )
        self.transport_calls += 1
        return ExecutionResult("sent", receipt)

    def count(self) -> int:
        """已记录的执行条数（给测试和演示看）。"""
        return self._conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    def close(self) -> None:
        self._conn.close()
