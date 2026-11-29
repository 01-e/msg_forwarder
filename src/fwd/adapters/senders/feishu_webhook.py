"""Send a customer's text to the webhook bound to its destination and account."""

import asyncio
import base64
import hmac
import json
import logging
import math
import ssl
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from fwd.domain.models import (
    ForwardTarget,
    SenderCapabilities,
    SenderType,
    SourceMessage,
)
from fwd.ports.sender_adapter import (
    MutationRejected,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
)

_CAPABILITIES = SenderCapabilities(
    supports_single_bubble_mixed=False,
    supports_image_upload=False,
    supports_recall=False,
    supports_inline_edit=False,
)


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class WebhookEndpoint:
    webhook_url: str
    secret: str | None = None

    def __post_init__(self) -> None:
        try:
            # Validate the authority before HTTPX percent-encodes malformed brackets.
            urlsplit(self.webhook_url)
            url = httpx.URL(self.webhook_url)
        except (ValueError, httpx.InvalidURL):
            url = None
        if url is None or url.scheme not in {"http", "https"} or not url.host:
            raise ValueError("invalid_webhook_url")
        if "/open-apis/bot/hook/" in url.path:
            raise SendRejected("legacy_webhook")
        if self.secret == "":
            raise ValueError("empty_webhook_secret")

    def __repr__(self) -> str:
        return "WebhookEndpoint(****)"


@contextmanager
def _private_http_logs() -> Iterator[None]:
    # Logger filters apply at the emitter, before propagation to any handlers.
    owner = asyncio.current_task()

    def visible(record: logging.LogRecord) -> bool:
        try:
            return asyncio.current_task() is not owner
        except RuntimeError:  # A thread without an event loop.
            return True

    emitters = (
        "httpx",
        "http.cookiejar",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.proxy",
        "httpcore.socks",
    )
    loggers = [logging.getLogger(name) for name in emitters]
    for logger in loggers:
        logger.addFilter(visible)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(visible)


def _certificate_failure(error: BaseException) -> bool:
    # HTTPX and its transport can each wrap the original SSL exception.
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _check_receipt(response: httpx.Response) -> None:
    status = response.status_code
    if not response.is_success:
        if status == 429:
            raise SendRetryable("http_status", status)
        if status in {400, 401, 403, 404, 405, 410, 413, 415, 422}:
            raise SendRejected("http_status", status)
        raise SendOutcomeUnknown("http_status", status)
    try:
        receipt = response.json()
    except (ValueError, RecursionError):
        receipt = None
    if not isinstance(receipt, dict):
        raise SendOutcomeUnknown("invalid_receipt")
    codes = [receipt[key] for key in ("code", "StatusCode") if key in receipt]
    if not codes or any(type(v) is not int or v != codes[0] for v in codes):
        raise SendOutcomeUnknown("invalid_receipt")
    code = codes[0]
    if code == 0:
        return
    if code in {11232, 11233}:
        raise SendRetryable("business_code", code)
    if code in {19001, 19021, 19022, 19024, 9499, 11249}:
        raise SendRejected("business_code", code)
    raise SendOutcomeUnknown("business_code", code)


class FeishuWebhookSender:
    def __init__(
        self,
        *,
        endpoints: Mapping[tuple[str, str], WebhookEndpoint],
        client: httpx.AsyncClient,
        timeout_s: float = 5.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if (
            isinstance(timeout_s, bool)
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise ValueError("invalid_request_timeout")
        self._endpoints = dict(endpoints)
        self._client = client
        self._timeout_s = timeout_s
        self._clock = clock

    def __repr__(self) -> str:
        return f"FeishuWebhookSender(timeout_s={self._timeout_s!r})"

    @property
    def capabilities(self) -> SenderCapabilities:
        return _CAPABILITIES

    def _payload(self, message: SourceMessage, endpoint: WebhookEndpoint) -> bytes:
        if message.image_assets or message.raw_text == "":
            raise SendRejected("text_required")
        payload: dict[str, object] = {
            "msg_type": "text",
            "content": {"text": message.raw_text},
        }
        try:
            if endpoint.secret is not None:
                timestamp = str(int(self._clock()))
                key = f"{timestamp}\n{endpoint.secret}".encode("utf-8")
                payload["timestamp"] = timestamp
                payload["sign"] = base64.b64encode(
                    hmac.digest(key, b"", "sha256")
                ).decode("ascii")
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        except (ValueError, TypeError, OverflowError):
            pass
        else:
            if len(body) > 20_000:
                raise SendRejected("payload_too_large")
            return body
        raise SendRejected("invalid_payload")

    async def send(self, target: ForwardTarget, message: SourceMessage) -> str | None:
        failure: Exception
        try:
            async with asyncio.timeout(self._timeout_s):
                if target.sender_type != SenderType.FEISHU_WEBHOOK:
                    raise SendRejected("sender_type")
                endpoint = self._endpoints.get(
                    (target.target_id, target.sender_account_id)
                )
                if endpoint is None:
                    raise SendRejected("missing_endpoint")
                body = self._payload(message, endpoint)
                with _private_http_logs():
                    response = await self._client.post(
                        endpoint.webhook_url,
                        content=body,
                        headers={"Content-Type": "application/json; charset=utf-8"},
                        timeout=self._timeout_s,
                        follow_redirects=False,
                        auth=httpx.Auth(),  # Disable client-level challenge/replay flows.
                    )
                _check_receipt(response)
                return None
        except (SendRejected, SendRetryable, SendOutcomeUnknown):
            raise
        except ssl.SSLCertVerificationError:
            failure = SendRejected("tls_certificate")
        except (httpx.PoolTimeout, httpx.ConnectTimeout):
            failure = SendRetryable("connection_timeout")
        except httpx.ConnectError as exc:
            if _certificate_failure(exc):
                failure = SendRejected("tls_certificate")
            else:
                failure = SendRetryable("connect")
        except TimeoutError:
            failure = SendOutcomeUnknown("timeout")
        except Exception:
            failure = SendOutcomeUnknown("transport")
        # Leaving the handler discards the raw exception and its request/response.
        raise failure

    async def edit(
        self, target: ForwardTarget, downstream_msg_id: str, message: SourceMessage
    ) -> None:
        raise MutationRejected("edit_unsupported")

    async def recall(self, target: ForwardTarget, downstream_msg_id: str) -> None:
        raise MutationRejected("recall_unsupported")
