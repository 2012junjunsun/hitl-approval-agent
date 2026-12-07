# -*- coding: utf-8 -*-
"""审批审计日志：谁、在哪个会话、对哪个工具调用、做了什么决定、结果如何。

真实业务里这是合规要求；面试里这是"我考虑了可观测性"的证据。

两种实现（接口一致，可互换）：
  - JsonlAuditLog：默认，每行一条 JSON，零依赖、可直接 diff / grep（教学/演示）。
  - SqlAuditLog（P2-②）：写入 SQLite，可与 outbox 共用同一连接或同一数据库，
    消除"审计文件与发件箱双写不一致"的窗口（生产）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class JsonlAuditLog:
    def __init__(self, path: str | Path = "audit.jsonl") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 启动时把已有 event_id 读回内存，保证"同一事件只写一次"
        self._seen: set[str] = set()
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                try:
                    self._seen.add(json.loads(line)["event_id"])
                except (json.JSONDecodeError, KeyError):
                    continue

    def record(
        self,
        *,
        thread_id: str,
        round_no: int,
        tool_call_id: str,
        phase: str,                 # decision | execution
        request: dict,
        decision: dict,
        outcome: str,
        reviewer: str = "human",
    ) -> None:
        event_id = f"{thread_id}:{round_no}:{tool_call_id}:{phase}"
        if event_id in self._seen:
            return  # 节点被重跑也不制造重复审计记录
        event = {
            "event_id": event_id,
            "ts": datetime.now(timezone.utc).isoformat(),
            "thread_id": thread_id,
            "round": round_no,
            "tool_call_id": tool_call_id,
            "phase": phase,
            "tool": request.get("tool_name"),
            "args": request.get("args"),
            "decision": decision.get("action"),
            "reviewer": reviewer,
            "reason": decision.get("reason", ""),
            "outcome": outcome,
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        self._seen.add(event_id)

    def read_all(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [
            json.loads(line)
            for line in self.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class SqlAuditLog:
    """SQLite 审计日志（P2-②）：与 JsonlAuditLog 接口一致，可传入同一个 outbox 连接。

    消除双写不一致的两种用法：
      1) 传 conn=outbox._conn：审计与发件箱在同一连接上，record 后立即 commit；
         若要做严格同事务，可把 outbox 的发送与 audit.record 包在同一个显式事务里。
      2) 传 db_path：独立数据库文件，简单、能跨进程读取，但不是同事务。
    event_id 唯一约束保证节点重跑不产生重复审计（与 JsonlAuditLog._seen 等价）。
    """

    def __init__(
        self,
        db_path: str | Path = "audit.sqlite",
        *,
        conn: Any = None,
    ) -> None:
        if conn is not None:
            self._conn = conn
            self._owns_conn = False
        else:
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self._owns_conn = True
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS audit_events ("
            "event_id TEXT PRIMARY KEY, "
            "ts TEXT NOT NULL, "
            "thread_id TEXT, "
            "round_no INTEGER, "
            "tool_call_id TEXT, "
            "phase TEXT, "
            "tool TEXT, "
            "args TEXT, "
            "decision TEXT, "
            "reviewer TEXT, "
            "reason TEXT, "
            "outcome TEXT)"
        )
        self._conn.commit()

    def record(
        self,
        *,
        thread_id: str,
        round_no: int,
        tool_call_id: str,
        phase: str,
        request: dict,
        decision: dict,
        outcome: str,
        reviewer: str = "human",
    ) -> None:
        event_id = f"{thread_id}:{round_no}:{tool_call_id}:{phase}"
        event = {
            "event_id": event_id,
            "ts": datetime.now(timezone.utc).isoformat(),
            "thread_id": thread_id,
            "round_no": round_no,
            "tool_call_id": tool_call_id,
            "phase": phase,
            "tool": request.get("tool_name"),
            "args": request.get("args"),
            "decision": decision.get("action"),
            "reviewer": reviewer,
            "reason": decision.get("reason", ""),
            "outcome": outcome,
        }
        # INSERT OR IGNORE：event_id 冲突（节点重跑）时静默跳过，不产生重复审计
        self._conn.execute(
            "INSERT OR IGNORE INTO audit_events "
            "(event_id, ts, thread_id, round_no, tool_call_id, phase, "
            "tool, args, decision, reviewer, reason, outcome) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event["event_id"], event["ts"], event["thread_id"], event["round_no"],
                event["tool_call_id"], event["phase"],
                json.dumps(event["tool"], ensure_ascii=False),
                json.dumps(event["args"], ensure_ascii=False),
                event["decision"], event["reviewer"], event["reason"], event["outcome"],
            ),
        )
        self._conn.commit()

    def read_all(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT event_id, ts, thread_id, round_no, tool_call_id, phase, "
            "tool, args, decision, reviewer, reason, outcome FROM audit_events "
            "ORDER BY ts, event_id"
        ).fetchall()
        events = []
        for row in rows:
            event = dict(zip(
                ("event_id", "ts", "thread_id", "round_no", "tool_call_id", "phase",
                 "tool", "args", "decision", "reviewer", "reason", "outcome"),
                row,
            ))
            # 还原成与 JsonlAuditLog 一致的字典结构
            event["tool"] = json.loads(event["tool"]) if event["tool"] else None
            event["args"] = json.loads(event["args"]) if event["args"] else None
            events.append(event)
        return events

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()
