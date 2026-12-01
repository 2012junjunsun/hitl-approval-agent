# -*- coding: utf-8 -*-
"""命令行演示：默认离线假模型（0 API 费用），也可一键切到硅基流动真模型。

    # 离线学习（默认，不联网、不花钱）
    python -m hitl_approval.cli --decision approve
    python -m hitl_approval.cli --decision edit
    python -m hitl_approval.cli --decision reject
    python -m hitl_approval.cli --interactive
    python -m hitl_approval.cli --persist sqlite   # sqlite extra 已装；checkpoints.sqlite 可跨进程恢复

    # 用真实模型学习（读 SILICONFLOW_API_KEY，会产生少量 API 费用）
    python -m hitl_approval.cli --llm real --interactive
    python -m hitl_approval.cli --llm real --model Qwen/Qwen3-8B --question "给 bob@example.com 发封邮件"
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from .audit import JsonlAuditLog
from .graph import build_graph, initial_state, make_checkpointer, wrap_resume
from .tools import IdempotentOutbox

QUESTION = "给 alice@example.com 发一封邮件，内容是：明天的会议改到下午三点。"


class ScriptedLLM:
    """离线假模型：按消息历史决定下一步，行为可复现、不产生任何费用。

    - 还没工具结果 → 起草第一版邮件（tool_call）
    - 上一条是"被拒绝"→ 换收件人重写一版（这正是作业验收要求的"拒绝=换内容重问"）
    - 工具执行成功 → 给最终文字答复
    """

    def __init__(self) -> None:
        self._counter = 0

    def bind_tools(self, tools):
        return self  # 假模型已经会产出 tool_calls，不需要真的绑定

    def invoke(self, messages):
        has_tool_result = any(isinstance(m, ToolMessage) for m in messages)
        rejected = has_tool_result and "REJECTED" in str(messages[-1].content)
        if not has_tool_result or rejected:
            self._counter += 1
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "send_email",
                        "args": {
                            "to": "bob@example.com" if rejected else "alice@example.com",
                            "subject": "会议时间变更",
                            "body": "明天的会议改到下午三点",
                        },
                        "id": f"call_{self._counter}",
                    }
                ],
            )
        return AIMessage(content="邮件已按审批结果处理完毕，并向用户确认。")


def make_resume(requests: list[dict], action: str) -> dict:
    """把人工选择翻译成 Command(resume=...) 需要的 {tool_call_id: 决策} 字典。"""
    resume: dict[str, dict] = {}
    for req in requests:
        if action == "approve":
            resume[req["tool_call_id"]] = {"action": "approve", "reviewer": "cli"}
        elif action == "edit":
            args = dict(req["args"])
            args["to"] = "bob@example.com"
            args["subject"] = "【审批修订】会议时间变更"
            resume[req["tool_call_id"]] = {
                "action": "edit",
                "edited_args": args,
                "reviewer": "cli",
            }
        else:
            resume[req["tool_call_id"]] = {
                "action": "reject",
                "reason": "收件人写错了，请改成 bob@example.com 后重新发起",
                "reviewer": "cli",
            }
    return resume


def ask_human() -> str:
    choice = input("批准 / 编辑 / 拒绝? [a/e/r]（默认 a）: ").strip().lower()
    return {"a": "approve", "e": "edit", "r": "reject"}.get(choice, "approve")


def main() -> None:
    parser = argparse.ArgumentParser(description="LangGraph HITL 邮件审批演示（默认离线，可切真模型）")
    parser.add_argument("--decision", choices=["approve", "edit", "reject"], default="approve")
    parser.add_argument("--thread-id", default="demo-1")
    parser.add_argument("--persist", choices=["memory", "sqlite"], default="memory")
    parser.add_argument("--db", default="checkpoints.sqlite")
    parser.add_argument("--audit-file", default="audit.jsonl")
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--interactive", action="store_true", help="每轮人工输入审批决定")
    # ---- 真模型开关：默认 scripted，保证"随手跑一下"永远不花钱 ----
    parser.add_argument(
        "--llm", choices=["scripted", "real"], default="scripted",
        help="scripted=离线假模型(默认,0费用)；real=硅基流动真实模型(产生少量费用)",
    )
    parser.add_argument("--model", default=None, help="真模型型号，覆盖 SILICONFLOW_MODEL")
    parser.add_argument("--temperature", type=float, default=0.0, help="采样温度，0 最稳定")
    parser.add_argument("--question", default=QUESTION, help="自定义业务请求，真模型下可自由提问")
    args = parser.parse_args()

    if args.llm == "real":
        from .llm import load_project_dotenv, make_real_llm, resolve_llm_config

        load_project_dotenv()          # .env 只补缺，环境变量优先
        try:
            cfg = resolve_llm_config(model=args.model, temperature=args.temperature)
        except ValueError as exc:
            parser.error(str(exc))     # 缺密钥时给可读提示，而不是一屏 traceback
        llm = make_real_llm(model=args.model, temperature=args.temperature)
        print("⚠️  真实模型已启用：本次会调用硅基流动 API，产生少量费用。")
        print(f"    {cfg.safe_repr()}")   # 脱敏：只显示密钥长度，不显示密钥本身
    else:
        llm = ScriptedLLM()
        print("ℹ️  当前为离线假模型 ScriptedLLM（0 费用）；加 --llm real 可换真模型。")

    config = {"configurable": {"thread_id": args.thread_id}}
    audit = JsonlAuditLog(Path(args.audit_file))
    outbox = IdempotentOutbox()
    graph = build_graph(
        llm=llm,
        outbox=outbox,
        audit=audit,
        checkpointer=make_checkpointer(args.persist, args.db),
        max_approval_rounds=args.max_rounds,
    )

    question = args.question
    print(f"业务请求：{question}")
    result = graph.invoke(initial_state(question), config=config)

    rounds = 0
    while "__interrupt__" in result:
        payload = result["__interrupt__"][0].value
        print(f"\n--- 第 {payload['round']} 轮审批单 ---")
        print(json.dumps(payload["requests"], ensure_ascii=False, indent=2))

        # 第一轮用命令行指定的决策；之后自动批准，让演示能收敛结束
        action = ask_human() if args.interactive else (args.decision if rounds == 0 else "approve")
        resume = make_resume(payload["requests"], action)
        print(f"人工决策：{json.dumps(resume, ensure_ascii=False)}")
        # 必须套信封：真模型的 tool_call_id 是 32 位 hex，裸 dict 会被 LangGraph
        # 误判为 {interrupt_id: value} 映射，resume 会静默失效（详见 graph.py 注释）
        result = graph.invoke(Command(resume=wrap_resume(resume)), config=config)
        rounds += 1
        if rounds > args.max_rounds + 2:
            print("达到演示循环上限，强制结束")
            break

    print("\n=== 最终消息（逐条对照：谁起草、谁审批、谁回填）===")
    for msg in result["messages"]:
        label = type(msg).__name__
        print(f"[{label}] {str(getattr(msg, 'content', ''))[:300]}")
    print(f"\n发件箱记录数：{outbox.count()}；审计事件数：{len(audit.read_all())}")
    if rounds == 0:
        print("提示：本次没进审批门——真模型没有产出 tool_calls，直接给了文字答复。"
              "换成更明确的请求（写清收件人和正文）再试一次，就能看到 interrupt。")
    outbox.close()


if __name__ == "__main__":
    main()
