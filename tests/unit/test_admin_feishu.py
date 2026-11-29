import ast
import asyncio
import inspect
import json
import logging
import re
import traceback
from pathlib import Path

import httpx
import pytest
from test_alert_service import Channel, Store

from fwd.adapters.alerts import admin_feishu
from fwd.adapters.alerts.admin_feishu import (
    AdminFeishuAlertAdapter,
    AdminFeishuAlertError,
)
from fwd.application.alert_service import (
    AlertCategory,
    AlertDisposition,
    AlertEvent,
    AlertService,
)
from fwd.domain.masking import mask_text
from fwd.ports.alert_adapter import AlertAdapter

URL = "https://open.feishu.cn/open-apis/bot/v2/hook/fixture-private-hook"
SECRET = "fixture-sign-secret"
TOKEN = "token=abcdPRIVATE1234"
# Independent .NET HMACSHA256 test vector for timestamp 1700000000 and SECRET.
SIGN = "+dN6gp9V1Dnoj1llQQk4PwwAl+z9AqMDybObhgynQeU="


class Lab:
    def __init__(self):
        self.requests = []
        self.response = httpx.Response(200, json={"code": 0})
        self.error = None
        self.block = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), follow_redirects=True
        )
        self.email = Channel()

    async def handle(self, request):
        self.requests.append(request)
        self.entered.set()
        if self.block:
            await self.release.wait()
        if self.error:
            raise self.error
        return self.response

    def adapter(self, **kwargs) -> AdminFeishuAlertAdapter:
        return AdminFeishuAlertAdapter(
            client=self.client, webhook_url=URL, clock=lambda: 1700000000.9, **kwargs
        )

    async def emit(self, adapter: AlertAdapter, text):
        service = AlertService(Store(), primary=adapter, fallback=self.email)
        return await service.emit(
            AlertEvent(category=AlertCategory.DAILY_REPORT, occurred_at_ms=7, text=text)
        )


@pytest.fixture
async def lab():
    instance = Lab()
    async with instance.client:
        yield instance


@pytest.mark.parametrize("signed", [False, True])
async def test_exact_post_and_signature(lab, signed):
    adapter = lab.adapter(secret=SECRET if signed else None)
    text = '报价 "甲" 🚀\n' + TOKEN
    assert await adapter.send_alert(redacted_text=text) is None
    [req] = lab.requests
    expected = {"msg_type": "text", "content": {"text": mask_text(text)}}
    if signed:
        expected.update(timestamp="1700000000", sign=SIGN)
    assert req.method == "POST" and str(req.url) == URL
    assert req.headers["Content-Type"] == "application/json; charset=utf-8"
    assert (
        req.content
        == json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode()
    )
    assert set(req.extensions["timeout"].values()) == {5.0}


@pytest.mark.parametrize(
    "reply", [{"code": 0}, {"StatusCode": 0}, {"code": 0, "StatusCode": 0}]
)
async def test_strict_success(lab, reply):
    lab.response = httpx.Response(200, json=reply)
    assert await lab.adapter().send_alert(redacted_text="daily") is None
    assert len(lab.requests) == 1


@pytest.mark.parametrize(
    "reply",
    [
        {"code": 9},
        {"StatusCode": -7},
        {"code": 0, "StatusCode": 1},
        {"code": 1, "StatusCode": 0},
        {"code": False},
        {"StatusCode": True},
        {"code": "0"},
        {"code": 0.0},
        {"code": None},
        {},
        [],
        "non-json",
        "empty",
    ],
)
async def test_invalid_receipts(lab, reply):
    if reply == "non-json":
        lab.response = httpx.Response(200, content=b"html")
    elif reply == "empty":
        lab.response = httpx.Response(204)
    else:
        lab.response = httpx.Response(200, json=reply)
    with pytest.raises(AdminFeishuAlertError) as caught:
        await lab.adapter().send_alert(redacted_text="daily")
    assert len(lab.requests) == 1 and caught.value.__context__ is None


@pytest.mark.parametrize("failure", [302, 429, 503, "connect", "read"])
async def test_safe_failure_no_redirect_retry_or_exception_chain(lab, caplog, failure):
    caplog.set_level(logging.DEBUG)
    adapter = lab.adapter(secret=SECRET)
    secrets = f"{URL} {SECRET} {TOKEN}"
    if isinstance(failure, int):
        lab.response = httpx.Response(
            failure,
            headers={"Location": "https://other.example/"},
            json={"msg": secrets},
        )
    else:
        cls = httpx.ReadTimeout if failure == "read" else httpx.ConnectError
        lab.error = cls(secrets, request=httpx.Request("POST", URL))
    with pytest.raises(AdminFeishuAlertError) as caught:
        await adapter.send_alert(redacted_text=secrets)
    [req] = lab.requests
    assert str(req.url) == URL
    exc = caught.value
    assert exc.__context__ is None and exc.__cause__ is None
    visible = (
        req.content.decode()
        + repr(adapter)
        + caplog.text
        + "".join(traceback.format_exception(exc))
    )
    assert all(
        value not in visible for value in (URL, SECRET, TOKEN, "fixture-private-hook")
    )


async def test_service_fails_over_with_same_masked_body(lab, caplog):
    caplog.set_level(logging.DEBUG)
    lab.response = httpx.Response(200, json={"code": 9499, "msg": SECRET + URL})
    assert (
        await lab.emit(lab.adapter(secret=SECRET), TOKEN) == AlertDisposition.DELIVERED
    )
    [req] = lab.requests
    assert (
        lab.email.calls
        == [json.loads(req.content)["content"]["text"]]
        == [mask_text(TOKEN)]
    )
    assert SECRET not in caplog.text and URL not in caplog.text


async def test_total_deadline_and_default(lab):
    assert (
        inspect.signature(AdminFeishuAlertAdapter).parameters["timeout_s"].default
        == 5.0
    )
    lab.block = True
    async with asyncio.timeout(2):
        with pytest.raises(AdminFeishuAlertError, match="timeout") as caught:
            await lab.adapter(timeout_s=0.01).send_alert(redacted_text="alarm")
    assert caught.value.__context__ is None and len(lab.requests) == 1


@pytest.mark.parametrize("excess", [0, 1])
async def test_signed_utf8_byte_boundary_and_full_mail_fallback(lab, excess):
    prefix = '中文🚀"\n' + TOKEN + " "
    envelope = {
        "msg_type": "text",
        "content": {"text": mask_text(prefix)},
        "timestamp": "1700000000",
        "sign": SIGN,
    }
    used = len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode())
    text = prefix + "x" * (20_000 + excess - used)
    adapter = lab.adapter(secret=SECRET)
    if excess:
        with pytest.raises(AdminFeishuAlertError, match="payload_too_large"):
            await adapter.send_alert(redacted_text=text)
    assert await lab.emit(adapter, text) == AlertDisposition.DELIVERED
    if excess:
        assert not lab.requests and lab.email.calls == [mask_text(text)]
    else:
        [req] = lab.requests
        assert len(req.content) == 20_000 and not lab.email.calls


async def test_cancel_preserves_other_requests_logging_and_skips_email(lab, caplog):
    caplog.set_level(logging.DEBUG)
    logger = logging.getLogger("httpx")
    before = (logger.level, list(logger.filters))
    lab.block = True
    task = asyncio.create_task(lab.emit(lab.adapter(), "alarm"))
    async with asyncio.timeout(2):
        await lab.entered.wait()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200))
        ) as other:
            await other.get("https://public.example/visible")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "public.example/visible" in caplog.text and URL not in caplog.text
    assert before == (logger.level, logger.filters)
    assert len(lab.requests) == 1 and not lab.email.calls


@pytest.mark.parametrize(
    "url", [" ", "ftp://example/fixture-sign-secret", "https://", "https://x:invalid/"]
)
async def test_invalid_endpoint_has_safe_error(lab, url):
    with pytest.raises(ValueError, match="invalid webhook URL") as caught:
        AdminFeishuAlertAdapter(webhook_url=url, client=lab.client, secret=SECRET)
    assert (
        caught.value.__context__ is None and str(caught.value) == "invalid webhook URL"
    )


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
async def test_invalid_timeout(lab, timeout):
    with pytest.raises(ValueError, match="invalid request timeout"):
        lab.adapter(timeout_s=timeout)


async def test_known_webhook_and_unlabelled_secret_are_fully_removed(lab):
    url = URL + "?sig=private-query-value"
    adapter = AdminFeishuAlertAdapter(webhook_url=url, client=lab.client, secret=SECRET)
    await adapter.send_alert(redacted_text=f"endpoint {url} credential {SECRET}")
    [request] = lab.requests
    assert (
        json.loads(request.content)["content"]["text"]
        == "endpoint **** credential ****"
    )


def test_adapter_source_is_independent():
    source = Path(inspect.getfile(admin_feishu)).read_text(encoding="utf-8")
    assert not re.search(
        r"forward_rules|FEISHU_DELIVERY|FEISHU_APP_|getenv|environ|\bSELECT\b|\bINSERT\b",
        source,
        re.I,
    )
    allowed = {
        "asyncio",
        "base64",
        "hashlib",
        "hmac",
        "json",
        "logging",
        "math",
        "time",
        "collections.abc",
        "contextlib",
        "httpx",
        "fwd.domain.masking",
        "fwd.ports.alert_adapter",
    }
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module in allowed
        elif isinstance(node, ast.Import):
            assert all(alias.name in allowed for alias in node.names)
