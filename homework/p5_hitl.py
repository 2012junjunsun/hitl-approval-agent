# -*- coding: utf-8 -*-
"""模式 5/5：Human-in-the-loop —— 作业补全版（业务场景：邮件发送人工审批）。

目标：agent 在执行"危险操作"前暂停（interrupt），等人类批准后恢复。
学会三件事：interrupt() 怎么暂停、checkpointer 为什么是前提、Command 怎么恢复。

真实业务流程（对应作业 README 的验收：批准=邮件"发送"；拒绝=agent 换内容重问）：

    START → agent（模型起草 tool_calls）
          → 有 tool_calls? → human_gate（逐个弹出审批单，interrupt 暂停）
          → 批准：真正调用 send_email；拒绝：把"拒绝理由"写进 ToolMessage
          → human_gate → agent（模型看到拒绝理由 → 改内容重问 / 向用户解释）
          → 没有 tool_calls → END

四条必须记住的硬规则（官方文档 + 本机 langgraph 1.2.18 实测）：
  1) interrupt() 必须配 checkpointer，且每次 invoke 都带同一个 thread_id；
  2) 恢复时"整个节点从头重跑"，所以 interrupt 之前不能有任何副作用
     （本文件 interrupt 之前只做纯计算；发邮件放在拿到 decision 之后）；
  3) interrupt 的返回值就是 Command(resume=...) 传进来的值；
  4) 一条 AI 消息有几个 tool_calls，就必须回填几条 ToolMessage，
     tool_call_id 必须一一对应，否则模型对不上"哪个结果属于哪个请求"；
     被拒绝的调用也要回填，模型才知道该改写重问。
  5) interrupt() 不要包进 try/except：它靠一个特殊异常暂停，捕获了就停不下来。

运行（需要真实密钥，会产生少量 API 费用）：
    export SILICONFLOW_API_KEY=sk-xxx     # 或 DEEPSEEK_API_KEY
    uv run python p5_hitl.py
"""
import json

from typing import Annotated, TypedDict

from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from common import get_llm


@tool
def send_email(to: str, body: str) -> str:
    """发送邮件（本练习用打印代替真实发送）。"""
    print(f"\n*** 邮件已发送 -> {to}: {body[:50]}... ***")
    return "sent"


tools = [send_email]
tools_by_name = {t.name: t for t in tools}   # 名字 → 工具对象：执行时按名字取
llm = get_llm().bind_tools(tools)            # 绑定工具后，模型才会产出 tool_calls


class State(TypedDict):
    # reducer = a + b：节点返回的"新增消息"会被拼进原列表，而不是覆盖
    messages: Annotated[list, lambda a, b: a + b]


def agent_node(state: State) -> dict:
    msg = llm.invoke(state["messages"])
    return {"messages": [msg]}


def human_gate(state: State) -> dict:
    """每个要发出的工具调用都先过这道"人闸"。"""
    last = state["messages"][-1]
    outputs = []

    for tc in last.tool_calls:
        # 审批单只能是"能 JSON 序列化"的简单值（不能塞函数/类实例），
        # 因为 checkpointer 要把 interrupt 的载荷存下来
        question = {
            "type": "approval_request",
            "tool_call_id": tc["id"],
            "action": tc["name"],
            "args": tc["args"],
            "question": "是否批准？resume 传 {'approved': true} 或 {'approved': false, 'reason': '理由'}",
        }
        # 审批单由 interrupt 的载荷交给调用方展示（__main__ 里会打印 __interrupt__）。
        # 这里刻意不 print：interrupt 之前的代码在恢复时会被重跑，打印会重复出现——
        # 这是"暂停前零副作用"最容易被忽略的一处。

        # TODO(1) 完成：interrupt 暂停，把审批单抛给人类；
        # 恢复时 Command(resume=...) 的值成为这里的 decision
        decision = interrupt(question)
        print(f"[人工决策] {json.dumps(decision, ensure_ascii=False)}")
        # 注意：下面全是"拿到 decision 之后"才执行，节点重跑不会重复发邮件

        if decision.get("approved"):
            # 批准：真正执行工具（本练习只是打印），再把结果回填给模型
            result = tools_by_name[tc["name"]].invoke(tc["args"])
            content = f"已批准并执行：{tc['name']}({tc['args']}) -> {result}"
        else:
            # 拒绝：不执行工具，但必须回填 ToolMessage，并把理由告诉模型，
            # 模型下一轮才会"换内容重问"或者直接向用户解释
            reason = decision.get("reason") or "审批人未给出理由"
            content = (
                f"已拒绝：{tc['name']}，理由：{reason}。"
                "请根据理由修改参数后重新发起工具调用，或直接向用户说明操作未执行。"
            )

        outputs.append(ToolMessage(content=content, tool_call_id=tc["id"]))
        # tool_call_id 必须和上面 AIMessage 里的 tc["id"] 完全一致

    # TODO(2) 完成：把结果作为 ToolMessage 列表回填（写法参考 p1_react.py 的 tools_node）
    return {"messages": outputs}


def route(state: State) -> str:
    """agent 之后分流：还要调工具 → 人闸；否则结束。"""
    if state["messages"][-1].tool_calls:
        return "human_gate"
    return END


# TODO(3) 完成：组图，必须带 checkpointer（没有它 interrupt 无处保存暂停点）
builder = StateGraph(State)
builder.add_node("agent", agent_node)
builder.add_node("human_gate", human_gate)
builder.add_edge(START, "agent")
builder.add_conditional_edges(
    "agent", route, {"human_gate": "human_gate", END: END}
)
builder.add_edge("human_gate", "agent")   # 回填后回 agent：拒绝时它会改写重问
graph = builder.compile(checkpointer=InMemorySaver())


if __name__ == "__main__":
    q = "给 alice@example.com 发一封邮件，内容是：明天的会议改到下午三点。"

    # ---- 场景 1：批准 ----
    cfg = {"configurable": {"thread_id": "demo-approve"}}
    first = graph.invoke({"messages": [("user", q)]}, config=cfg)
    print("\n[已暂停，等待人工审批] LangGraph 返回的暂停点：", first.get("__interrupt__"))

    done = graph.invoke(Command(resume={"approved": True}), config=cfg)
    print("\n[批准后的最终回复]：", done["messages"][-1].content)

    # ---- 场景 2：拒绝 → agent 换内容重问 → 再批准 ----
    # 换一个 thread_id，避免和场景 1 的对话历史串台
    cfg2 = {"configurable": {"thread_id": "demo-reject"}}
    pending = graph.invoke({"messages": [("user", q)]}, config=cfg2)

    # TODO(4) 完成：用同一个 cfg2 + Command(resume=...) 恢复，
    # 循环驱动直到没有 __interrupt__（真实业务里就是"审批人一直审到通过/放弃"）
    for round_i in range(1, 4):
        if "__interrupt__" not in pending:
            break
        print(f"\n[第 {round_i} 轮审批]", pending["__interrupt__"][0].value)
        if round_i == 1:
            resume = {"approved": False, "reason": "内容写错收件人了，请改成 bob@example.com 后重发"}
        else:
            resume = {"approved": True}
        pending = graph.invoke(Command(resume=resume), config=cfg2)

    print("\n[拒绝后 agent 的反应 / 最终消息]：")
    for m in pending["messages"]:
        print("-", type(m).__name__, ":", str(getattr(m, "content", ""))[:120])
