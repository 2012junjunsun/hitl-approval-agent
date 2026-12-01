# -*- coding: utf-8 -*-
"""审批审计日志：谁、在哪个会话、对哪个工具调用、做了什么决定、结果如何。

真实业务里这是合规要求；面试里这是"我考虑了可观测性"的证据。
用 JSONL（每行一条 JSON）而不是数据库，是为了让示例零依赖、可直接 diff / grep。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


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
