"""Deliver one administrator notification to its dedicated Feishu webhook."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import httpx

from fwd.domain.masking import mask_text


class AdminFeishuAlertError(Exception):
    """Safe delivery failure for the administrator channel's caller."""


@contextmanager
def _private_request() -> Iterator[None]:
    # HTTPX logs the webhook path; wire traces can also include response headers.
    owner = asyncio.current_task()

    def visible(record: logging.LogRecord) -> bool:
        try:
            return asyncio.current_task() is not owner
        except RuntimeError:  # A logging thread with no running event loop.
            return True

    loggers = [
        logging.getLogger(name)
        for name in (
            "httpx",
            "http.cookiejar",
            "httpcore.connection",
            "httpcore.http11",
            "httpcore.http2",
            "httpcore.proxy",
            "httpcore.socks",
        )
    ]
    for logger in loggers:
        logger.addFilter(visible)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(visible)


def _check_receipt(response: httpx.Response) -> None:
    if not response.is_success:
        raise AdminFeishuAlertError("http_status", response.status_code)
    try:
        receipt = response.json()
    except (ValueError, RecursionError):
        receipt = None
    if not isinstance(receipt, dict):
        raise AdminFeishuAlertError("invalid_receipt")
    codes = [receipt[key] for key in ("code", "StatusCode") if key in receipt]
    if not codes or any(type(code) is not int for code in codes):
        raise AdminFeishuAlertError("invalid_receipt")
    for code in codes:
        if code != 0:
            raise AdminFeishuAlertError("business_code", code)


class AdminFeishuAlertAdapter:
    def __init__(
        self,
        *,
        webhook_url: str,
        client: httpx.AsyncClient,
        secret: str | None = None,
        timeout_s: float = 5.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        try:
            url = httpx.URL(webhook_url)
        except (ValueError, httpx.InvalidURL):
            url = None
        if url is None or url.scheme not in {"http", "https"} or not url.host:
            raise ValueError("invalid webhook URL")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("invalid request timeout")
        self._webhook_url = webhook_url
        self._client = client
        self._secret = secret
        self._clock = clock
        self._timeout_s = timeout_s

    def __repr__(self) -> str:
        return f"{type(self).__name__}(timeout_s={self._timeout_s!r})"

    def _payload(self, text: str) -> bytes:
        safe = mask_text(text)
        # The upstream mask can hide the hook token while leaving a signed query visible.
        safe = safe.replace(mask_text(self._webhook_url), "****").replace(
            self._webhook_url, "****"
        )
        if self._secret:
            safe = safe.replace(self._secret, "****")
        payload: dict[str, object] = {"msg_type": "text", "content": {"text": safe}}
        if self._secret:
            timestamp = str(int(self._clock()))
            key = f"{timestamp}\n{self._secret}".encode("utf-8")
            payload["timestamp"] = timestamp
            payload["sign"] = base64.b64encode(
                hmac.digest(key, b"", hashlib.sha256)
            ).decode("ascii")
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )

    async def send_alert(self, *, redacted_text: str) -> None:
        try:
            payload_bytes = self._payload(redacted_text)
        except (ValueError, OverflowError):
            payload_bytes = b""
        if not payload_bytes:
            raise AdminFeishuAlertError("invalid_payload")
        if len(payload_bytes) > 20_000:
            raise AdminFeishuAlertError("payload_too_large")
        try:
            async with asyncio.timeout(self._timeout_s):
                with _private_request():
                    response = await self._client.post(
                        self._webhook_url,
                        content=payload_bytes,
                        headers={"Content-Type": "application/json; charset=utf-8"},
                        timeout=self._timeout_s,
                        follow_redirects=False,
                        auth=httpx.Auth(),  # Single request even with client-level challenge auth.
                    )
        except (TimeoutError, httpx.TimeoutException):
            failure = "timeout"
        except Exception:
            failure = "transport"
        else:
            _check_receipt(response)
            return
        # Raise after leaving the handler: exception context can retain the raw request.
        raise AdminFeishuAlertError(failure)
