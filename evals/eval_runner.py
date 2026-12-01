# eval_runner.py —— 黄金评测集跑分器 v1
# 用法: python eval_runner.py --dump   -> 只打印 observed，供人工标注
#       python eval_runner.py          -> 判分 + 门禁（不达标返回退出码 1）
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

SRC = Path(os.environ.get("HITL_SRC", Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(SRC))

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from hitl_approval.graph import build_graph, initial_state, wrap_resume
from hitl_approval.audit import JsonlAuditLog
from hitl_approval.tools import IdempotentOutbox

THRESHOLD = 0.90
GOLDEN = Path(__file__).with_name("golden.jsonl")


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        return reply


class RecordingTransport:
    def __init__(self):
        self.sent = []

    def send(self, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})
        return f"sent to {to}"


def build_replies(script):
    replies = []
    for step in script:
        if step["kind"] == "tool_call":
            calls = [{"name": "send_email", "args": step["args"], "id": step["id"]}]
        elif step["kind"] == "tool_calls":
            calls = [{"name": "send_email", "args": c["args"], "id": c["id"]}
                     for c in step["calls"]]
        elif step["kind"] == "final":
            replies.append(AIMessage(content=step["content"]))
            continue
        else:
            raise ValueError(f"未知 step kind: {step['kind']!r}")
        replies.append(AIMessage(content="", tool_calls=calls))
    return replies


def run_case(case, tmp):
    """跑一条 golden case，返回可判分的 observed 字典。

    新扩展字段（都可缺省，旧 case 无需改动）：
      - reviewer_role: 本 case 决策使用的审批人角色，缺省 admin（保持旧 case 行为）
      - enforce_permissions: 是否校验权限，缺省 True
      - approval_timeout_seconds + now_sequence: 超时场景（假时钟，确定性）
      - deadline: 断言审批单是否带 deadline
    """
    transport = RecordingTransport()
    box = IdempotentOutbox(transport=transport)
    audit = JsonlAuditLog(tmp / (case["id"] + ".jsonl"))

    now_fn = None
    if "now_sequence" in case:
        times = iter(datetime.fromisoformat(t) for t in case["now_sequence"])
        fallback = datetime.fromisoformat(case["now_sequence"][-1])
        now_fn = lambda: next(times, fallback)

    graph = build_graph(
        llm=FakeLLM(build_replies(case["script"])),
        outbox=box,
        audit=audit,
        max_approval_rounds=case.get("max_rounds", 3),
        approval_timeout_seconds=case.get("approval_timeout_seconds"),
        enforce_permissions=case.get("enforce_permissions", True),
        now_fn=now_fn,
    )
    cfg = {"configurable": {"thread_id": case["id"]}}
    result = graph.invoke(initial_state(case["question"]), config=cfg)

    role = case.get("reviewer_role", "admin")
    deadline_present = False
    payload_risks: list[str] = []
    for turn in case["turns"]:
        if "__interrupt__" not in result:
            break
        payload = result["__interrupt__"][0].value
        deadline_present = bool(payload.get("deadline"))
        payload_risks = [r["risk"] for r in payload["requests"]]
        if "decisions_by_id" in turn:
            decisions = dict(turn["decisions_by_id"])
        else:
            decisions = {}
            for req, decision in zip(payload["requests"], turn.get("decisions", [])):
                if decision is not None:
                    decisions[req["tool_call_id"]] = decision
        # 缺省给所有决策补 admin 角色：10 条旧 case 不必重写即可继续通过
        for call_id, decision in list(decisions.items()):
            if isinstance(decision, dict) and "reviewer_role" not in decision:
                decisions[call_id] = {"reviewer_role": role, **decision}
        value = wrap_resume(decisions) if case.get("envelope") else decisions
        result = graph.invoke(Command(resume=value), config=cfg)

    for key in case.get("replay_keys", []):
        box.send_once(key, {"to": "replay@example.com", "body": "replay"})

    events = audit.read_all()
    tool_messages = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    observed = {
        "reached_end": "__interrupt__" not in result,
        "outbox_count": box.count(),
        "transport_calls": box.transport_calls,
        "sent_to": [m["to"] for m in transport.sent],
        "sent_subject": [m["subject"] for m in transport.sent],
        "last_message": result["messages"][-1].content,
        "audit_phases": [e["phase"] for e in events],
        "audit_reviewers": [e["reviewer"] for e in events],
        "audit_outcomes": [e["outcome"] for e in events],
        "tool_message_ids": [m.tool_call_id for m in tool_messages],
        "tool_message_contents": [m.content for m in tool_messages],
        "payload_risks": payload_risks,
        "deadline_present": deadline_present,
        "expired": bool(result.get("expired")),
        "approval_round": result.get("approval_round"),
    }
    box.close()
    return observed


def grade(expected, observed):
    """按字段后缀选择判定方式：
      - _contains          字符串包含（如 last_message_contains）
      - _contents_contains 列表里任意一项包含给定文本（如 ToolMessage 回灌理由）
      - 其他                精确相等
    """
    checks = []
    for field, want in expected.items():
        if field.endswith("_contents_contains"):
            # tool_message_contents_contains -> 去掉 _contains 得 tool_message_contents
            base = field[: -len("_contains")]
            values = observed.get(base, [])
            got = values
            ok = any(str(want) in str(v) for v in values)
        elif field.endswith("_contains"):
            got = str(observed.get(field[: -len("_contains")], ""))
            ok = str(want) in got
        else:
            got = observed.get(field)
            ok = got == want
        checks.append({"field": field, "want": want, "got": got, "ok": ok})
    return checks


def main():
    cases = [json.loads(line) for line in
             GOLDEN.read_text(encoding="utf-8").splitlines() if line.strip()]
    dump = "--dump" in sys.argv
    rows = []
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        for case in cases:
            try:
                observed = run_case(case, tmp)
            except Exception as exc:
                print(f"{case['id']}  ERROR  {type(exc).__name__}: {exc}")
                rows.append({"id": case["id"], "category": case["category"],
                             "passed": False, "checks": [], "observed": {}})
                continue
            if dump:
                print(case["id"], json.dumps(observed, ensure_ascii=False))
                continue
            checks = grade(case["expected"], observed)
            passed = all(c["ok"] for c in checks)
            rows.append({"id": case["id"], "category": case["category"],
                         "passed": passed, "checks": checks, "observed": observed})
            print(f"{case['id']}  {'PASS' if passed else 'FAIL'}  "
                  f"{sum(c['ok'] for c in checks)}/{len(checks)}  {case['category']}")
            for c in checks:
                if not c["ok"]:
                    print(f"    x {c['field']}: want={c['want']!r} got={c['got']!r}")
    if dump:
        return 0
    if not rows:
        print("没有可判分的用例")
        return 1
    n_pass = sum(r["passed"] for r in rows)
    rate = n_pass / len(rows)
    report = {"threshold": THRESHOLD, "pass_rate": rate,
              "total": len(rows), "passed": n_pass, "cases": rows}
    Path("report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\npass rate = {rate:.0%}  (threshold {THRESHOLD:.0%})  -> report.json")
    if rate < THRESHOLD:
        if "--board" in sys.argv:
            print("[BOARD] 仅生成报告，不阻断（退出码 0）")
            return 0
        print("[GATE] BLOCK: 不达标，阻断合并")
        return 1
    print("[GATE] PASS: 放行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
