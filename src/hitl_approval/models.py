# -*- coding: utf-8 -*-
"""数据契约层：state、审批单、人工决策。

把"数据长什么样"单独放一个文件，是为了让图（graph.py）只负责流程，
也让 pydantic 在边界处挡住非法输入——这是生产代码和作业代码最大的区别之一。
"""
from __future__ import annotations

from typing import Annotated, Literal, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field, model_validator

# Literal = 字面量类型：变量只能是这几个字符串之一，写错会直接报错/校验失败
DecisionAction = Literal["approve", "edit", "reject"]
RiskLevel = Literal["low", "medium", "high"]


class ApprovalRequest(BaseModel):
    """一份"审批单"：模型想做什么，交给人看。

    interrupt() 的载荷必须能 JSON 序列化，所以这里只放字符串/字典，
    不放函数、不放类实例。
    """

    tool_call_id: str = Field(description="这次工具调用的唯一编号，决策要按它对号入座")
    tool_name: str = Field(description="模型请求的工具名")
    args: dict = Field(description="模型生成的参数，审批人可据此判断风险")
    risk: RiskLevel = Field(default="medium", description="风险等级，便于按等级分流审批人")
    summary: str = Field(default="", description="给人看的一句话摘要")


class Principal(BaseModel):
    """可信身份主体：由服务端从登录态（JWT / 企业 SSO）解析，不能由调用方在请求里自报。

    生产化改造（2026-12-02，P0-②）：
    原实现里 reviewer_role 是决策字典里的普通字段，调用方填 "admin" 就能批高风险。
    Principal 把"谁在批、什么角色、角色从哪来"绑定成一个对象，由服务端注入。
    source 用于审计追溯：jwt / sso / dev / unspecified。
    """

    user_id: str
    role: str = "viewer"          # viewer / reviewer / admin；未知角色 fail-safe 为 viewer
    source: str = "unspecified"   # 身份来源，便于审计判断可信度


class ReviewDecision(BaseModel):
    """人工给出的决策。三种动作对齐官方 HITL 中间件的 approve/edit/reject。"""

    action: DecisionAction
    reason: str = ""                       # 拒绝理由（会回灌给模型，让它知道怎么改）
    edited_args: dict | None = None        # 人工改过的参数，action=edit 时使用
    reviewer: str = "human"                # 谁批的，进审计日志
    reviewer_role: str = "reviewer"        # 审批人角色，用于风险等级权限校验

    @model_validator(mode="after")
    def _validate_business_rules(self) -> "ReviewDecision":
        # 业务规则 1：拒绝必须给理由。否则模型只会收到"被拒了"，无法改写重问。
        if self.action == "reject" and not self.reason.strip():
            raise ValueError("reject 必须提供 reason，否则 agent 无法据此改写")
        # 业务规则 2：编辑必须给出新参数。
        if self.action == "edit" and not self.edited_args:
            raise ValueError("edit 必须提供 edited_args")
        # 业务规则 3：批准/编辑必须给出审批人，空串不算（审计要求可追溯）
        if self.action in ("approve", "edit") and not self.reviewer.strip():
            raise ValueError("approve/edit 必须提供 reviewer，审计需要知道谁批的")
        return self


# 审批人角色 → 可批准的最高风险等级。低权限角色不能批高风险工具。
# 用有序映射表达"权限等级"：viewer 只能看，reviewer 能批 low/medium，
# admin 能批全部（含 high）。未知角色一律视为 viewer（fail-safe）。
ROLE_CLEARANCE: dict[str, frozenset[str]] = {
    "viewer": frozenset(),
    "reviewer": frozenset({"low", "medium"}),
    "admin": frozenset({"low", "medium", "high"}),
}


def can_approve(role: str, risk: str) -> bool:
    """角色是否有权批准该风险等级；未知角色/未知风险一律拒绝（最小权限原则）。"""
    return risk in ROLE_CLEARANCE.get(role, frozenset())


class State(TypedDict):
    """图的状态。只有这里定义的字段才会在节点之间传递。"""

    # add_messages 是官方 reducer：自动把 tuple 转成消息对象、按 id 去重合并，
    # 比 lambda a, b: a + b 更安全（后者遇到重复消息会直接拼接两份）
    messages: Annotated[list[AnyMessage], add_messages]
    approval_round: int                 # 已完成的审批轮数，用于循环保护
    pending_requests: list[dict]        # 本轮审批单（纯 dict，可进 checkpoint）
    decisions: dict[str, dict]          # tool_call_id -> ReviewDecision.model_dump()
    approval_started_at: str | None     # 审批单发出时刻（ISO 时间），用于超时判定
    expired: bool                       # 本轮是否因审批超时而自动拒绝
