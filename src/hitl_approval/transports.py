# -*- coding: utf-8 -*-
"""真实发送通道实现（P2-①）。

EmailTransport 是同步接口 send(to, subject, body) -> str，本模块提供两个生产级实现：
  - SmtpTransport：标准库 smtplib，支持 STARTTLS / SSL、超时。
  - HttpTransport：调用邮件 SaaS 的 HTTP API（httpx），带超时与幂等键透传。

两者都带"指数退避重试"。注意：重试与 outbox 的 sweep_due 是两层保护——
transport 内部重试处理瞬时抖动，outbox 状态机处理进程级失败与补发。
生产建议把 tool_call_id 作为幂等键传给 SaaS（若支持），做双保险。
"""
from __future__ import annotations

import smtplib
import time
from email.message import EmailMessage
from typing import Any, Callable

import httpx

from .tools import EmailTransport


class SmtpTransport:
    """SMTP 发送通道：标准库实现，支持 STARTTLS 与超时。"""

    def __init__(
        self,
        host: str,
        port: int = 587,
        username: str | None = None,
        password: str | None = None,
        from_addr: str | None = None,
        use_tls: bool = True,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.from_addr = from_addr or username or ""
        self.use_tls = use_tls
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._sleep = sleep_fn

    def send(self, to: str, subject: str, body: str) -> str:
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                msg = EmailMessage()
                msg["From"] = self.from_addr
                msg["To"] = to
                msg["Subject"] = subject
                msg.set_content(body)

                if self.port == 465:
                    client: smtplib.SMTP = smtplib.SMTP_SSL(
                        self.host, self.port, timeout=self.timeout
                    )
                else:
                    client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)

                with client:
                    if self.use_tls and self.port != 465:
                        client.starttls()
                    if self.username and self.password:
                        client.login(self.username, self.password)
                    client.send_message(msg)
                return f"smtp sent to {to}"

            except Exception as exc:  # noqa: BLE001 - 发送通道需吞掉所有瞬时错误后重试
                last_exc = exc
                if attempt < self.max_retries:
                    self._sleep(self.backoff_base * (2 ** (attempt - 1)))

        raise RuntimeError(f"SMTP 发送失败（重试 {self.max_retries} 次）: {last_exc}") from last_exc


class HttpTransport:
    """邮件 SaaS 的 HTTP API 通道：httpx 同步客户端，带超时与幂等键。"""

    def __init__(
        self,
        url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
        client: Any = None,
    ) -> None:
        self.url = url
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._sleep = sleep_fn
        self._client = client or httpx.Client(timeout=timeout)

    def send(self, to: str, subject: str, body: str, idempotency_key: str | None = None) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        payload = {"to": to, "subject": subject, "body": body}

        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._client.post(self.url, json=payload, headers=headers)
                resp.raise_for_status()
                return f"http sent to {to}: {resp.text[:60]}"
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < self.max_retries:
                    self._sleep(self.backoff_base * (2 ** (attempt - 1)))

        raise RuntimeError(f"HTTP 发送失败（重试 {self.max_retries} 次）: {last_exc}") from last_exc
