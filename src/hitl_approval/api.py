# -*- coding: utf-8 -*-
"""FastAPI 审批服务（P2-③）：把 CLI 演示升级为可被前端/多用户调用的 HTTP 接口。

三个端点：
  POST /runs                 发起一个审批任务 → 返回 thread_id
  GET  /runs/{thread_id}/pending   查询当前审批单（前端轮询用）
  POST /runs/{thread_id}/resume    提交人工决策（approve/edit/reject）
  GET  /runs/{thread_id}/events    SSE 实时推送审批单（可选，前端长连接用）

身份鉴权（P0-② 落地）：
  principal_provider 从请求头 X-User-Id / X-User-Role / X-Identity-Source 解析 Principal，
  由服务端注入图，覆盖请求体里自报的角色。生产应把这里替换为 JWT/SSO 解析，
  并校验签名——当前版本是"可运行骨架"，默认拒绝无身份的请求（fail-safe）。

启动：
  uvicorn hitl_approval.api:app --reload
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage
from langgraph.types import Command

from .audit import SqlAuditLog
from .graph import build_graph, initial_state, make_checkpointer, wrap_resume
from .models import Principal
from .tools import IdempotentOutbox

app = FastAPI(title="HITL Approval Gateway", version="0.2.0")


# ---- 进程级共享资源（演示用；生产应换成连接池 + 持久化 checkpointer）----
_checkpointer = make_checkpointer("sqlite", "checkpoints.sqlite")
_outbox = IdempotentOutbox("outbox.sqlite")
_audit = SqlAuditLog(conn=_outbox._conn)  # 与 outbox 共享连接，消除双写不一致窗口


class _ApiLLM:
    """API 演示用的确定性模型：起草一封邮件，收到工具结果后给最终答复。"""

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        from langchain_core.messages import ToolMessage
        has_result = any(isinstance(m, ToolMessage) for m in messages)
        if has_result:
            return AIMessage(content="审批流程已处理完毕。")
        return AIMessage(content="", tool_calls=[{
            "name": "send_email",
            "args": {"to": "alice@example.com", "subject": "会议变更", "body": "明天下午三点"},
            "id": "call_api_1",
        }])


def _build():
    return build_graph(
        llm=_ApiLLM(), outbox=_outbox, audit=_audit,
        checkpointer=_checkpointer,
    )


def _resolve_principal(
    x_user_id: str | None,
    x_user_role: str | None,
    x_identity_source: str | None,
) -> Principal:
    """从请求头解析可信身份。生产替换为 JWT 验签 / SSO 回调解析。"""
    if not x_user_id:
        raise HTTPException(status_code=401, detail="缺少 X-User-Id 身份头")
    return Principal(
        user_id=x_user_id,
        role=x_user_role or "viewer",
        source=x_identity_source or "header",
    )


def _provider_for(principal: Principal):
    def provider(config: Any) -> Principal:
        return principal
    return provider


@app.post("/runs")
def create_run(
    question: str = "给 alice@example.com 发一封邮件",
    thread_id: str = "api-demo-1",
    x_user_id: str | None = Header(None),
    x_user_role: str | None = Header(None),
    x_identity_source: str | None = Header(None),
):
    principal = _resolve_principal(x_user_id, x_user_role, x_identity_source)
    graph = build_graph(
        llm=_ApiLLM(), outbox=_outbox, audit=_audit,
        checkpointer=_checkpointer, principal_provider=_provider_for(principal),
    )
    config = {"configurable": {"thread_id": thread_id}}
    result = graph.invoke(initial_state(question), config=config)
    pending = result.get("__interrupt__")
    return {
        "thread_id": thread_id,
        "status": "awaiting_approval" if pending else "done",
        "approval_request": pending[0].value if pending else None,
    }


@app.get("/runs/{thread_id}/pending")
def get_pending(thread_id: str):
    graph = _build()
    config = {"configurable": {"thread_id": thread_id}}
    state = graph.get_state(config)
    pending = getattr(state, "interrupts", ())
    if not pending:
        return {"status": "no_pending"}
    return {"status": "awaiting_approval", "approval_request": pending[0].value}


@app.post("/runs/{thread_id}/resume")
def resume_run(
    thread_id: str,
    decision: dict,
    x_user_id: str | None = Header(None),
    x_user_role: str | None = Header(None),
    x_identity_source: str | None = Header(None),
):
    principal = _resolve_principal(x_user_id, x_user_role, x_identity_source)
    graph = build_graph(
        llm=_ApiLLM(), outbox=_outbox, audit=_audit,
        checkpointer=_checkpointer, principal_provider=_provider_for(principal),
    )
    config = {"configurable": {"thread_id": thread_id}}
    # 决策按 tool_call_id 索引；套 decisions 信封规避 hex id 被误判的坑
    resume_value = decision if "decisions" in decision else {"decisions": decision}
    result = graph.invoke(Command(resume=resume_value), config=config)
    return {
        "status": "awaiting_approval" if "__interrupt__" in result else "done",
        "outbox_stats": _outbox.stats(),
    }


@app.get("/runs/{thread_id}/events")
async def stream_events(thread_id: str) -> StreamingResponse:
    """SSE 推送：轮询 pending 状态，有审批单就推一条 event。"""
    async def gen() -> AsyncIterator[bytes]:
        graph = _build()
        config = {"configurable": {"thread_id": thread_id}}
        for _ in range(60):  # 最多等 60 * 1s，演示用
            state = graph.get_state(config)
            pending = getattr(state, "interrupts", ())
            if pending:
                payload = {"approval_request": pending[0].value}
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()
                return
            await asyncio.sleep(1)
        yield b"data: {\"status\": \"timeout\"}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")
