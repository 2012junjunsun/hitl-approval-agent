# -*- coding: utf-8 -*-
"""真模型可观测性 observe run（P2-⑥）。

与 langfuse_experiment.py 的区别：
  - 那个跑假模型、做断言、生成可验证证据（pytest 性质）；
  - 这个跑**真模型**、只观察不判分（trace token / 延迟 / 决策行为），
    因为真模型输出随机，不适合做回归断言。

用法：
  python evals/observe_real_llm.py --dry-run   # 离线自检，不联网、不需要 key
  python evals/observe_real_llm.py             # 真跑一次（产生少量 API 费用）
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from langchain_core.messages import ToolMessage  # noqa: E402
from langgraph.types import Command  # noqa: E402

from hitl_approval.audit import JsonlAuditLog  # noqa: E402
from hitl_approval.graph import build_graph, initial_state, wrap_resume  # noqa: E402
from hitl_approval.guards import CostTracker  # noqa: E402
from hitl_approval.llm import make_real_llm  # noqa: E402
from hitl_approval.tools import IdempotentOutbox  # noqa: E402

QUESTION = "给 bob@example.com 发一封邮件，说明会议改到下午三点，主题写「会议变更」"


class _DryRunLLM:
    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        from langchain_core.messages import AIMessage
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="[dry-run] 已处理完毕")
        return AIMessage(content="", tool_calls=[{
            "name": "send_email",
            "args": {"to": "bob@example.com", "subject": "会议变更", "body": "会议改到三点"},
            "id": "call_dryrun_1",
        }])


def run_observe(llm, dry_run: bool) -> dict:
    tracker = CostTracker(price_per_1k=0.0)
    outbox = IdempotentOutbox()
    audit = JsonlAuditLog("observe_audit.jsonl")
    graph = build_graph(
        llm=llm, outbox=outbox, audit=audit,
        cost_tracker=tracker,
    )
    cfg = {"configurable": {"thread_id": "observe-1"}}
    start = time.monotonic()
    result = graph.invoke(initial_state(QUESTION), config=cfg)

    observed = {"rounds": 0, "tool_called": False, "outbox": outbox.stats()}
    while "__interrupt__" in result:
        payload = result["__interrupt__"][0].value
        requests = payload["requests"]
        observed["tool_called"] = bool(requests)
        decisions = {
            r["tool_call_id"]: {"action": "approve", "reviewer": "observe", "reviewer_role": "admin"}
            for r in requests
        }
        result = graph.invoke(Command(resume=wrap_resume(decisions)), config=cfg)
        observed["rounds"] += 1
        if observed["rounds"] > 3:
            break

    observed["elapsed_seconds"] = round(time.monotonic() - start, 2)
    observed["cost"] = tracker.summary()
    observed["final_message"] = result["messages"][-1].content[:200]
    outbox.close()
    return observed


def main() -> None:
    parser = argparse.ArgumentParser(description="真模型可观测性 observe run")
    parser.add_argument("--dry-run", action="store_true", help="离线自检，不联网")
    args = parser.parse_args()

    if args.dry_run:
        print("[dry-run] 使用假模型自检 observe 链路，不产生费用")
        observed = run_observe(_DryRunLLM(), dry_run=True)
    else:
        print("[observe] 使用真模型，会产生少量 API 费用")
        observed = run_observe(make_real_llm(), dry_run=False)

    import json
    print(json.dumps(observed, ensure_ascii=False, indent=2))
    print("\n提示：把以上输出连同 Langfuse trace URL 一起存档，作为真模型行为的可观测证据。")


if __name__ == "__main__":
    main()
