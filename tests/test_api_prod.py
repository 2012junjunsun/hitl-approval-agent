# -*- coding: utf-8 -*-
"""P2-③ FastAPI 接口测试（离线、0 API 费用，不真起服务器）。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from hitl_approval import api


def test_create_run_rejects_missing_identity():
    """ fail-safe：没有身份头 → 401，不能发起审批。"""
    client = TestClient(api.app)
    resp = client.post("/runs", params={"thread_id": "no-identity"})
    assert resp.status_code == 401


def test_create_run_with_identity_returns_approval():
    """带身份头 → 发起成功，返回审批单（模型起草了 tool_call）。"""
    client = TestClient(api.app)
    resp = client.post(
        "/runs",
        params={"thread_id": "api-test-1"},
        headers={
            "X-User-Id": "alice", "X-User-Role": "admin",
            "X-Identity-Source": "jwt",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["thread_id"] == "api-test-1"
    assert body["status"] == "awaiting_approval"
    assert body["approval_request"]["requests"][0]["tool_name"] == "send_email"
