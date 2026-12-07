# -*- coding: utf-8 -*-
"""核心状态机：一次"敏感操作"从起草、审批到执行的完整闭环。

流程：
    START → agent（模型起草 tool_calls）
          → 有 tool_calls 且未超轮数 → approval_gate（interrupt 暂停，收人工决策）
          → execute（批准后幂等执行 / 拒绝后把理由写回消息）
          → agent（模型看到结果：改写重问，或给出最终答复）
          → 无 tool_calls → END；轮数用尽 → give_up → END

三条来自官方文档的硬规则，代码里都做了对应处理：
  1) interrupt() 之前不做任何副作用：审批单是纯计算，执行与审计都在它之后；
  2) 一个节点只调用一次 interrupt()：多个工具调用打包成一张审批单，
     决策按 tool_call_id 匹配，避免"多个 interrupt 严格按 index 配对"的坑；
  3) 每个 tool_call 都必须回填一条 ToolMessage（包括被拒绝的），
     否则模型会一直等待这个调用的结果。
"""
from __future__ import annotations

import re
import unicodedata
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from .audit import JsonlAuditLog
from .models import ApprovalRequest, Principal, ReviewDecision, State, can_approve
from .tools import TOOLS, IdempotentOutbox

# ---- 动态风险分级（替代原来的静态字典）----
# 原实现 RISK_BY_TOOL = {"send_email": "high"} 把所有邮件都当高风险，
# 无法区分"发给同事的日程变更"和"给外部域名的付款通知"。
# 分级规则（可用环境变量/配置表替换，这里保持零依赖、可单测）：
#   1) 工具名未知 → medium（保守默认，不假装低风险）
#   2) 收件人外部域名（非 INTERNAL_DOMAINS）→ high
#   3) 正文含敏感关键词（金额/付款/合同/转账等）→ high
#   4) 其余（内域 + 无敏感词）→ low
INTERNAL_DOMAINS: frozenset[str] = frozenset({"company.com", "corp.internal"})
SENSITIVE_KEYWORDS: tuple[str, ...] = ("付款", "转账", "金额", "合同", "invoice", "payment", "wire")


def normalize_text(text: str) -> str:
    """敏感词匹配前的文本归一化（P2-④）。

    处理三类常见绕过：
      1) 全角/半角、兼容字符（如 ＰＡＹＭＥＮＴ → PAYMENT）：NFKC 归一化；
      2) 大小写：统一小写；
      3) 插入空格/标点（如"请付 款"、"转-账"）：删除空白与常见分隔符。
    注意：这是"尽力而为"的启发式，不保证拦住所有变体（拼音、同音字需额外词库）。
    """
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[\s\u200b\-_.,'\"·、，。]", "", text)


# 归一化后的关键词集合（同样归一化，保证两边可比）
_NORMALIZED_KEYWORDS = tuple(normalize_text(k) for k in SENSITIVE_KEYWORDS)


def assess_risk(tool_name: str, args: dict) -> str:
    """按工具名 + 参数动态计算风险等级；纯函数、可离线单测。"""
    if tool_name not in TOOL_RISK_BASE:
        return "medium"
    base = TOOL_RISK_BASE[tool_name]
    if tool_name == "send_email":
        to = str(args.get("to", ""))
        domain = to.rsplit("@", 1)[-1].lower() if "@" in to else ""
        body = str(args.get("body", "")) + " " + str(args.get("subject", ""))
        normalized = normalize_text(body)
        if domain not in INTERNAL_DOMAINS or any(k in normalized for k in _NORMALIZED_KEYWORDS):
            return "high"
        return "low"
    return base


TOOL_RISK_BASE: dict[str, str] = {"send_email": "high"}
RISK_BY_TOOL = TOOL_RISK_BASE  # 兼容旧引用

# ---- 真实模型踩过的坑（langgraph 1.2.x，2026-11-10 实测）----
# PregelLoop 判断 Command(resume=<dict>) 是否为「interrupt id → 值」映射时，用的条件是
# all(is_xxh3_128_hexdigest(k) for k in resume)，而该函数就是 re.fullmatch(r"[0-9a-f]{32}", k)。
# 硅基流动 / DeepSeek-V3 返回的 tool_call_id 恰好是 32 位小写十六进制串
# （实测 01a1c4b7221ad5d704e4ff90fa6c5c7b），于是 {tool_call_id: 决策} 被误判为 resume map，
# 决策找不到对应 interrupt 就被静默丢弃：审批单反复弹出、轮次恒为 1、发件箱 0 条。
# 离线假模型用 "call_1"，不是 hex digest，所以这个 bug 只有接真模型才会暴露。
# 解法：给决策套一个显式信封，让顶层 key 不再是 hex digest。
RESUME_ENVELOPE_KEY = "decisions"


def wrap_resume(decisions: dict[str, dict]) -> dict:
    """把 {tool_call_id: 决策} 包成 {'decisions': {...}} 再交给 Command(resume=...)。"""
    return {RESUME_ENVELOPE_KEY: decisions}


def unwrap_resume(raw: Any) -> dict[str, dict]:
    """从 interrupt 的返回值里取出决策；兼容未包信封的旧格式（教学版 / 离线测试）。"""
    if not isinstance(raw, dict):
        raise TypeError("resume 值必须是 {tool_call_id: 决策} 或 {'decisions': {...}} 的字典")
    if RESUME_ENVELOPE_KEY in raw and isinstance(raw[RESUME_ENVELOPE_KEY], dict):
        return raw[RESUME_ENVELOPE_KEY]
    return raw


def make_checkpointer(kind: str = "memory", db_path: str | Path = "checkpoints.sqlite"):
    """生产环境用可持久化的 checkpointer，进程重启也能继续审批。

    依赖 langgraph-checkpoint-sqlite（uv sync --all-extras 已安装）。
    未安装时优雅回退到 InMemorySaver，并在日志里明确警告（不假装已持久化）。

    注意：3.1.x 的 SqliteSaver.from_conn_string() 是 @contextmanager，返回的是
    上下文管理器而不是 BaseCheckpointSaver，直接传给 compile() 会报 TypeError。
    这里显式建 sqlite3.Connection 再构造 SqliteSaver(conn)，连接由 saver 持有，
    进程退出时随 SQLite 一起关闭（生产环境请换 PostgresSaver + 连接池）。
    """
    if kind == "sqlite":
        try:
            import sqlite3

            from langgraph.checkpoint.sqlite import SqliteSaver
        except ImportError:
            warnings.warn(
                "未安装 langgraph-checkpoint-sqlite，已回退到 InMemorySaver；"
                "进程重启后无法恢复未完成的审批。",
                RuntimeWarning,
                stacklevel=2,
            )
        else:
            conn = sqlite3.connect(str(db_path), check_same_thread=False)
            return SqliteSaver(conn)
    return InMemorySaver()


def initial_state(question: str) -> dict:
    """一次新会话的初始 state。thread_id 在 config 里给，不放进 state。"""
    return {
        "messages": [("user", question)],
        "approval_round": 0,
        "pending_requests": [],
        "decisions": {},
        "approval_started_at": None,
        "expired": False,
    }


def _thread_id(config: RunnableConfig | None) -> str:
    """从 RunnableConfig 里取 thread_id（LangGraph 会自动注入这个参数）。"""
    if not config:
        return "unknown"
    return str(config.get("configurable", {}).get("thread_id", "unknown"))


def build_graph(
    *,
    llm: Any,
    outbox: IdempotentOutbox | None = None,
    audit: JsonlAuditLog | None = None,
    checkpointer: Any = None,
    max_approval_rounds: int = 3,
    approval_timeout_seconds: float | None = None,
    enforce_permissions: bool = True,
    now_fn: Any = None,
    principal_provider: Any = None,
    rate_limiter: Any = None,
    token_budget: Any = None,
    cost_tracker: Any = None,
):
    """组装并编译图。llm / outbox / audit 全部依赖注入，测试可换假实现（0 API 费用）。

    approval_timeout_seconds: 审批超时秒数；None=不启用（默认兼容旧行为）。
    enforce_permissions: 是否校验审批人角色权限；默认 True。
    now_fn: 注入时钟函数（返回 datetime），测试可用假时钟做确定性超时验证。
    principal_provider: 可选的可信身份提供者 callable(config) -> Principal | None。
        None（默认）= 教学/测试模式，信任 resume 决策里自报的 reviewer_role；
        非 None = 生产模式，从登录态解析 Principal，强制覆盖自报身份（见 P0-②）。
    rate_limiter / token_budget / cost_tracker: 可选护栏（见 guards.py），
        默认 None 不启用，测试与教学行为不变。
    """
    outbox = outbox or IdempotentOutbox()
    audit = audit or JsonlAuditLog(Path("audit.jsonl"))
    checkpointer = checkpointer or InMemorySaver()
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    # 真模型需要 bind_tools 才能产出 tool_calls；测试用的假模型自带此能力
    model = llm.bind_tools(TOOLS) if hasattr(llm, "bind_tools") else llm

    def agent_node(state: State, config: RunnableConfig) -> dict:
        """把完整消息历史交给模型，让它决定"继续调工具"还是"给最终答复"。

        可选护栏（P2-④）：限流 → token 预算 → 调用 → 成本记账。
        默认 None 时零开销、行为与旧版一致。
        """
        if rate_limiter is not None:
            rate_limiter.check()
        if token_budget is not None:
            token_budget.check_and_add(state["messages"])
        response = model.invoke(state["messages"])
        if cost_tracker is not None:
            cost_tracker.record(getattr(response, "usage_metadata", None), _thread_id(config))
        return {"messages": [response]}

    def approval_gate(state: State, config: RunnableConfig) -> dict:
        """人工审批门：把本轮所有工具调用打包成一张审批单，然后暂停。"""
        thread_id = _thread_id(config)
        ai_msg = state["messages"][-1]

        # ---- interrupt 之前：只允许纯计算，不写库、不发信、不记日志 ----
        requests: list[ApprovalRequest] = []
        for tc in ai_msg.tool_calls:
            args = dict(tc["args"])
            requests.append(
                ApprovalRequest(
                    tool_call_id=tc["id"],
                    tool_name=tc["name"],
                    args=args,
                    risk=assess_risk(tc["name"], args),
                    summary=f"{tc['name']} → 收件人 {args.get('to', '-')} / {str(args.get('subject', ''))[:40]}",
                )
            )
        now = now_fn()
        deadline = (now + timedelta(seconds=approval_timeout_seconds)).isoformat() \
            if approval_timeout_seconds is not None else None
        payload = {
            "kind": "approval_request",
            "round": state["approval_round"] + 1,
            "thread_id": thread_id,
            "max_rounds": max_approval_rounds,
            "requests": [r.model_dump() for r in requests],
            "submitted_at": now.isoformat(),
            "deadline": deadline,
            "hint": "resume 传 {'decisions': {tool_call_id: {action: approve|edit|reject, ...}}}",
        }

        # ---- 唯一一次 interrupt：恢复时 Command(resume=...) 的值从这里返回 ----
        raw = interrupt(payload)

        # ---- interrupt 之后：校验、审计（此时节点不会因恢复而重跑这些副作用） ----
        decisions_raw = unwrap_resume(raw)
        round_no = state["approval_round"] + 1
        expired = bool(deadline and now_fn() > datetime.fromisoformat(deadline))
        decisions: dict[str, dict] = {}
        # P0-②：若注入了可信身份提供者，用它解析出的 Principal 覆盖决策里自报的
        # reviewer / reviewer_role。调用方在 resume 里填 admin 不再有效。
        # provider 为 None（教学/测试）时完全保持旧行为。
        principal: Principal | None = None
        if principal_provider is not None:
            principal = principal_provider(config)
            if principal is None:
                # 有 provider 却解析不出身份 → fail-safe：一律 viewer（无批准权限）
                principal = Principal(user_id="anonymous", role="viewer", source="unresolved")

        for req in requests:
            raw_decision = decisions_raw.get(req.tool_call_id) or {
                "action": "reject",
                "reason": "审批人未对该工具调用作出决定",
            }
            decision = ReviewDecision.model_validate(raw_decision)
            if principal is not None:
                decision = decision.model_copy(update={
                    "reviewer": principal.user_id,
                    "reviewer_role": principal.role,
                })
            outcome = "decision_recorded"
            if expired:
                # 超时降级：一律拒绝，绝不因"迟到的人工批准"执行副作用
                decision = ReviewDecision(
                    action="reject", reason="审批已超时，自动拒绝",
                    reviewer=decision.reviewer, reviewer_role=decision.reviewer_role,
                )
                outcome = "expired_rejected"
            elif enforce_permissions and decision.action in ("approve", "edit") \
                    and not can_approve(decision.reviewer_role, req.risk):
                # 权限不足同样降级为拒绝（fail-safe），并留下可审计的理由
                decision = ReviewDecision(
                    action="reject",
                    reason=f"角色 {decision.reviewer_role} 无权批准 {req.risk} 风险工具",
                    reviewer=decision.reviewer, reviewer_role=decision.reviewer_role,
                )
                outcome = "permission_denied"
            decisions[req.tool_call_id] = decision.model_dump()
            audit.record(
                thread_id=thread_id,
                round_no=round_no,
                tool_call_id=req.tool_call_id,
                phase="decision",
                request=req.model_dump(),
                decision=decision.model_dump(),
                outcome=outcome,
                reviewer=decision.reviewer,
            )
        return {
            "decisions": decisions,
            "pending_requests": payload["requests"],
            "approval_round": round_no,
            "approval_started_at": payload["submitted_at"],
            "expired": expired,
        }

    def execute_node(state: State, config: RunnableConfig) -> dict:
        """按决策执行；被拒绝的调用也要回填 ToolMessage，模型才知道要改写。"""
        thread_id = _thread_id(config)
        ai_msg = state["messages"][-1]   # 仍是发起审批的那条 AIMessage
        round_no = state["approval_round"]
        outputs: list[ToolMessage] = []

        for tc in ai_msg.tool_calls:
            decision = ReviewDecision.model_validate(state["decisions"][tc["id"]])
            if decision.action == "reject":
                content = (
                    f"REJECTED by {decision.reviewer}. Reason: {decision.reason}. "
                    "请依据理由修改参数后重新发起工具调用；若无法修正，请直接向用户说明操作未执行。"
                )
                outcome = "rejected"
            else:
                # edit = 用人工改过的参数执行，模型原文不再可信
                args = dict(decision.edited_args) if decision.action == "edit" else dict(tc["args"])
                result = outbox.send_once(tc["id"], args)
                content = f"{result.status}: {result.detail}"
                outcome = result.status

            outputs.append(ToolMessage(content=content, tool_call_id=tc["id"]))
            audit.record(
                thread_id=thread_id,
                round_no=round_no,
                tool_call_id=tc["id"],
                phase="execution",
                request={"tool_name": tc["name"], "args": dict(tc["args"])},
                decision=decision.model_dump(),
                outcome=outcome,
                reviewer=decision.reviewer,
            )
        return {"messages": outputs}

    def route_after_agent(state: State) -> str:
        """分流：没工具调用就结束；轮数用尽就止损；否则进审批门。"""
        last = state["messages"][-1]
        if not getattr(last, "tool_calls", None):
            return END
        if state["approval_round"] >= max_approval_rounds:
            return "give_up"
        return "approval_gate"

    def give_up_node(state: State) -> dict:
        """循环保护：补齐未回答的 tool_calls，再给一句明确的人工介入提示。"""
        ai_msg = state["messages"][-1]
        messages: list[Any] = [
            ToolMessage(
                content="审批轮次已用尽，操作未执行，请人工介入。",
                tool_call_id=tc["id"],
            )
            for tc in ai_msg.tool_calls
        ]
        messages.append(
            AIMessage(content="审批轮次已用尽，本次操作未执行，我已停止重试，请人工处理。")
        )
        return {"messages": messages}

    builder = StateGraph(State)
    builder.add_node("agent", agent_node)
    builder.add_node("approval_gate", approval_gate)
    builder.add_node("execute", execute_node)
    builder.add_node("give_up", give_up_node)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges(
        "agent",
        route_after_agent,
        {"approval_gate": "approval_gate", "give_up": "give_up", END: END},
    )
    builder.add_edge("approval_gate", "execute")
    builder.add_edge("execute", "agent")   # 结果回填后回 agent：拒绝时可改写重问
    builder.add_edge("give_up", END)
    # checkpointer 是 interrupt() 的前提，没有它就没有"暂停点"可存
    return builder.compile(checkpointer=checkpointer)
