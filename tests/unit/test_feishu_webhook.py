import ast
import asyncio
import inspect
import json
import logging
import ssl
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import httpx
import pytest

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.senders import feishu_webhook
from fwd.adapters.senders.feishu_webhook import FeishuWebhookSender, WebhookEndpoint
from fwd.application.alert_service import AlertService
from fwd.application.dispatcher import Dispatcher
from fwd.application.ingestion_service import IngestionService
from fwd.application.mutation_service import MutationService
from fwd.domain.models import (
    Customer,
    DeliveryStatus,
    DeliveryTask,
    DispatchMode,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    ImageAsset,
    MessageType,
    SenderCapabilities,
    SenderType,
    SourceChannel,
    SourceMessage,
    SourceType,
)
from fwd.ports.sender_adapter import (
    MutationRejected,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
)
from fwd.ports.source_adapter import EditedMessage, IncomingMessage

URL = "https://tenant.example/open-apis/bot/v2/hook/fixture-private-hook?key=private-query"
OTHER_URL = "http://localhost:8765/other"
SECRET = "fixture-sign-secret"
BODY = '  新版🚀\t"\\\n token=fixture-business-value  '
# Independent HMAC-SHA256 vectors at 1700000000 for SECRET and three spaces.
SIGN = "+dN6gp9V1Dnoj1llQQk4PwwAl+z9AqMDybObhgynQeU="
SPACE_SIGN = "kiCS93SM1Yfhsa3H/v1Fru/g6pMBBU8gOloKcwsfdgA="
TARGET = ForwardTarget(
    target_id="group", sender_account_id="", sender_type=SenderType.FEISHU_WEBHOOK
)
IMAGE = ImageAsset(orig_url="image", local_path="image.png", status="ok")
STATUS = DeliveryStatus


def message(body: str = BODY, kind: MessageType = MessageType.TEXT) -> SourceMessage:
    return SourceMessage(
        msg_uid="uid",
        source_id="source",
        native_msg_id="native",
        raw_text=body,
        msg_type=kind,
        source_created_ms=0,
        updated_at_ms=0,
        ingested_at_ms=0,
    )


def payload(body: str, sign: str | None = SIGN) -> bytes:
    data = {"msg_type": "text", "content": {"text": body}}
    if sign is not None:
        data.update(timestamp="1700000000", sign=sign)
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()


class Wire:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.reply = httpx.Response(200, json={"code": 0})
        self.handler: Callable[[httpx.Request], Awaitable[httpx.Response]] | None = None
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.receive),
            follow_redirects=True,
            auth=httpx.DigestAuth("fixture", "fixture"),
        )

    async def receive(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler:
            return await self.handler(request)
        return self.reply

    def sender(
        self,
        endpoints: dict[tuple[str, str], WebhookEndpoint] | None = None,
        timeout_s: float = 5.0,
    ) -> FeishuWebhookSender:
        if endpoints is None:
            endpoints = {("group", ""): WebhookEndpoint(webhook_url=URL, secret=SECRET)}
        return FeishuWebhookSender(
            endpoints=endpoints,
            client=self.client,
            clock=lambda: 1700000000.95,
            timeout_s=timeout_s,
        )


@pytest.fixture
async def wire() -> AsyncIterator[Wire]:
    wire = Wire()
    async with wire.client:
        yield wire


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        (MessageType.TEXT, BODY),
        (MessageType.TEXT, " \t\n "),
        (MessageType.LINK, "https://example.test/page?token=fixture-full-token"),
        (MessageType.QUOTE_DOWNGRADED, "引用原文\n> 原话\n回复  "),
        (MessageType.CARD_DOWNGRADED, "标题\n摘要\nhttps://example.test/card"),
    ],
)
async def test_unsigned_original_body(wire: Wire, kind: MessageType, body: str) -> None:
    sender = wire.sender({("group", ""): WebhookEndpoint(webhook_url=OTHER_URL)})
    assert await sender.send(TARGET, message(body, kind)) is None
    [req] = wire.requests
    assert req.method == "POST" and str(req.url) == OTHER_URL
    assert req.headers["Content-Type"] == "application/json; charset=utf-8"
    assert req.content == payload(body, None)
    assert set(req.extensions["timeout"].values()) == {5.0}
    assert not wire.client.is_closed


async def test_concurrent_exact_routes_copy_and_signatures(wire: Wire) -> None:
    other = replace(TARGET, sender_account_id="second")
    third = replace(TARGET, target_id="third")
    routes = {
        ("group", ""): WebhookEndpoint(webhook_url=URL, secret=SECRET),
        ("group", "second"): WebhookEndpoint(webhook_url=OTHER_URL, secret="   "),
        ("third", ""): WebhookEndpoint(webhook_url=OTHER_URL + "/third"),
    }
    sender = wire.sender(routes)
    routes.clear()
    entered = asyncio.Event()

    async def overlap(request: httpx.Request) -> httpx.Response:
        if len(wire.requests) == 3:
            entered.set()
        await entered.wait()
        return wire.reply

    wire.handler = overlap
    assert await asyncio.gather(
        sender.send(TARGET, message("one")),
        sender.send(other, message("two")),
        sender.send(third, message("three")),
    ) == [None, None, None]
    assert {str(req.url): req.content for req in wire.requests} == {
        URL: payload("one"),
        OTHER_URL: payload("two", SPACE_SIGN),
        OTHER_URL + "/third": payload("three", None),
    }


@pytest.mark.parametrize(
    "url", ["", "  ", "relative", "ftp://host/path", "https://", "https://[oops"]
)
def test_invalid_urls(url: str) -> None:
    with pytest.raises(ValueError) as caught:
        WebhookEndpoint(webhook_url=url)
    assert caught.value.args == ("invalid_webhook_url",)
    assert caught.value.__context__ is None


async def test_endpoint_and_capabilities(wire: Wire) -> None:
    with pytest.raises(SendRejected, match="legacy_webhook"):
        WebhookEndpoint(
            webhook_url="https://tenant.example/open-apis/bot/hook/test?next=/v2/"
        )
    with pytest.raises(ValueError):
        WebhookEndpoint(webhook_url=URL, secret="")
    endpoint = WebhookEndpoint(webhook_url=URL)
    with pytest.raises(FrozenInstanceError):
        endpoint.secret = "change"
    sender = wire.sender()
    assert sender.capabilities == SenderCapabilities(
        supports_single_bubble_mixed=False,
        supports_image_upload=False,
        supports_inline_edit=False,
        supports_recall=False,
    )
    with pytest.raises(AttributeError):
        sender.capabilities = sender.capabilities
    assert wire.requests == []


@pytest.mark.parametrize(
    "timeout", [False, True, 0, -1, float("inf"), float("-inf"), float("nan")]
)
def test_invalid_timeout(wire: Wire, timeout: float) -> None:
    with pytest.raises(ValueError):
        wire.sender(timeout_s=timeout)


@pytest.mark.parametrize(
    ("target", "msg"),
    [
        (replace(TARGET, sender_type=SenderType.FEISHU_APP_BOT), message()),
        (replace(TARGET, target_id="missing"), message()),
        (replace(TARGET, sender_account_id="missing"), message()),
        (TARGET, message("")),
        (TARGET, message("\ud800")),
        (TARGET, replace(message(), image_assets=(IMAGE,))),
    ],
)
async def test_preflight_rejection(
    wire: Wire, target: ForwardTarget, msg: SourceMessage
) -> None:
    with pytest.raises(SendRejected) as caught:
        await wire.sender().send(target, msg)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert wire.requests == []


async def test_signed_utf8_byte_limit(wire: Wire) -> None:
    body = BODY + "a" * (20_000 - len(payload(BODY)))
    sender = wire.sender()
    assert await sender.send(TARGET, message(body)) is None
    with pytest.raises(SendRejected, match="payload_too_large"):
        await sender.send(TARGET, message(body + "a"))
    [request] = wire.requests
    assert request.content == payload(body) and len(request.content) == 20_000


@pytest.mark.parametrize(
    "receipt", [{"code": 0}, {"StatusCode": 0}, {"code": 0, "StatusCode": 0}]
)
async def test_confirmed_receipt(wire: Wire, receipt: dict[str, int]) -> None:
    wire.reply = httpx.Response(201, json=receipt)
    assert await wire.sender().send(TARGET, message()) is None
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"html",
        b"\xff",
        b"[]",
        b"{}",
        b"null",
        b'"string"',
        b"0",
        b'{"code":null}',
        b'{"code":"0"}',
        b'{"code":0.0}',
        b'{"code":false}',
        b'{"StatusCode":true}',
        b'{"code":0,"StatusCode":false}',
        b'{"code":19001,"StatusCode":0}',
        b'{"code":11232,"StatusCode":19021}',
        b'{"code":[]}',
        b'{"code":{}}',
        b'{"code":999}',
    ],
)
async def test_unconfirmed_receipt(wire: Wire, content: bytes) -> None:
    wire.reply = httpx.Response(200, content=content)
    with pytest.raises(SendOutcomeUnknown) as caught:
        await wire.sender().send(TARGET, message())
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    ("status", "code", "failure"),
    [
        *((s, 0, SendRejected) for s in (400, 401, 403, 404, 405, 410, 413, 415, 422)),
        (429, 0, SendRetryable),
        *((s, 0, SendOutcomeUnknown) for s in (101, 302, 307, 408, 409, 418, 500, 503)),
        *((200, c, SendRejected) for c in (19001, 19021, 19022, 19024, 9499, 11249)),
        *((200, c, SendRetryable) for c in (11232, 11233)),
    ],
)
async def test_response_classification(
    wire: Wire,
    status: int,
    code: int,
    failure: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    wire.reply = httpx.Response(
        status,
        json={"code": code, "StatusCode": code, "msg": BODY + SECRET + URL},
        headers={
            "Location": OTHER_URL,
            "Retry-After": "600",
            "WWW-Authenticate": 'Digest realm="fixture",nonce="fixture",qop="auth"',
        },
    )
    with pytest.raises(failure) as caught:
        await wire.sender().send(TARGET, message())
    assert caught.value.args == (
        ("business_code", code) if status == 200 else ("http_status", status)
    )
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert [str(r.url) for r in wire.requests] == [URL]
    assert all(
        value not in caplog.text for value in (URL, "private-query", SECRET, BODY)
    )


@pytest.mark.parametrize(
    ("error", "failure"),
    [
        (httpx.PoolTimeout, SendRetryable),
        (httpx.ConnectTimeout, SendRetryable),
        (httpx.ConnectError, SendRetryable),
        (ssl.SSLCertVerificationError, SendRejected),
        (httpx.ReadTimeout, SendOutcomeUnknown),
        (httpx.WriteTimeout, SendOutcomeUnknown),
        (httpx.ReadError, SendOutcomeUnknown),
        (httpx.WriteError, SendOutcomeUnknown),
        (httpx.RemoteProtocolError, SendOutcomeUnknown),
        (ConnectionResetError, SendOutcomeUnknown),
    ],
)
async def test_transport_errors(
    wire: Wire,
    error: type[Exception],
    failure: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail(request: httpx.Request) -> httpx.Response:
        logging.getLogger("httpcore.http11").debug("trace %s", BODY + SECRET + URL)
        raise error(BODY + SECRET + URL)

    caplog.set_level(logging.DEBUG)
    wire.handler = fail
    sender = wire.sender()
    with pytest.raises(failure) as caught:
        await sender.send(TARGET, message())
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    visible = (
        caplog.text
        + repr(caught.value)
        + repr(sender)
        + repr(WebhookEndpoint(webhook_url=URL, secret=SECRET))
    )
    assert all(
        value not in visible
        for value in (URL, "fixture-private-hook", "private-query", SECRET, BODY)
    )
    assert len(wire.requests) == 1


async def test_wrapped_certificate_error(wire: Wire) -> None:
    async def fail(request: httpx.Request) -> httpx.Response:
        try:
            raise ssl.SSLCertVerificationError(SECRET)
        except ssl.SSLCertVerificationError:
            try:
                raise OSError(URL)
            except OSError as exc:
                raise httpx.ConnectError(BODY) from exc

    wire.handler = fail
    with pytest.raises(SendRejected) as caught:
        await wire.sender().send(TARGET, message())
    assert caught.value.args == ("tls_certificate",)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert len(wire.requests) == 1


async def test_total_timeout(wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    # Expire the real asyncio timeout at the next event-loop turn, without wall-clock sleep.
    timeout = asyncio.timeout
    budgets = []

    def expire(delay: float) -> asyncio.Timeout:
        budgets.append(delay)
        return timeout(0)

    async def stall(request: httpx.Request) -> httpx.Response:
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr(asyncio, "timeout", expire)
    wire.handler = stall
    with pytest.raises(SendOutcomeUnknown) as caught:
        await wire.sender(timeout_s=3.5).send(TARGET, message())
    assert budgets == [3.5] and caught.value.args == ("timeout",)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    [request] = wire.requests
    assert set(request.extensions["timeout"].values()) == {3.5}


async def test_cancel_and_concurrent_log_isolation(
    wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    entered = asyncio.Event()
    trace = logging.getLogger("httpcore.http11")
    caplog.set_level(logging.DEBUG)
    before = trace.level, tuple(trace.filters)

    async def stall(request: httpx.Request) -> httpx.Response:
        trace.debug("wire %s", URL)
        entered.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    wire.handler = stall
    task = asyncio.create_task(wire.sender().send(TARGET, message()))
    await entered.wait()
    trace.info("unrelated concurrent request")
    task.cancel("caller requested shutdown")
    with pytest.raises(asyncio.CancelledError, match="caller requested shutdown"):
        await task
    assert before == (trace.level, tuple(trace.filters))
    assert "unrelated concurrent request" in caplog.text and URL not in caplog.text
    assert len(wire.requests) == 1


async def test_unsupported_mutations(wire: Wire) -> None:
    sender = wire.sender()
    with pytest.raises(MutationRejected):
        await sender.edit(TARGET, "receipt", message())
    with pytest.raises(MutationRejected):
        await sender.recall(TARGET, "receipt")
    assert not wire.requests


def test_import_boundary() -> None:
    source = inspect.getsource(feishu_webhook)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module
            modules = [node.module]
        else:
            continue
        for name in modules:
            assert (
                name.split(".")[0] in sys.stdlib_module_names
                or name == "httpx"
                or name.startswith("fwd.domain.")
                or name == "fwd.ports.sender_adapter"
            )
    assert all(
        term not in source for term in ("admin_feishu", "ADMIN_", "forward_rules")
    )


class DeliveryScenario:
    def __init__(self, path: Path, wire: Wire) -> None:
        self.store = SQLiteRepositoryStore(path)
        self.wire = wire
        self.ms = 0
        self.alerts: list[str] = []
        self.sender = wire.sender(
            {
                ("group", ""): WebhookEndpoint(webhook_url=URL, secret=SECRET),
                ("other", ""): WebhookEndpoint(webhook_url=OTHER_URL),
            }
        )
        self.alert_service = AlertService(
            self.store, primary=self, fallback=AsyncMock(), clock_ms=lambda: self.ms
        )
        self.mutations = MutationService(
            self.store,
            resolve_sender=lambda _: self.sender,
            alerts=self.alert_service,
            clock_ms=lambda: self.ms,
        )

    async def send_alert(self, *, redacted_text: str) -> None:
        self.alerts.append(redacted_text)

    def dispatcher(self) -> Dispatcher:
        return Dispatcher(
            self.store,
            resolve_sender=lambda _: self.sender,
            alerts=self.alert_service,
            clock_ms=lambda: self.ms,
            monotonic=lambda: self.ms / 1000,
        )

    async def ingest(
        self,
        kind: MessageType = MessageType.TEXT,
        *,
        second_group: bool = False,
    ) -> None:
        targets = (
            (TARGET, replace(TARGET, target_id="other")) if second_group else (TARGET,)
        )
        async with self.store.transaction() as repo:
            await repo.save_customer(
                Customer(
                    customer_id="c",
                    customer_name="Customer",
                    status=EnableStatus.ENABLED,
                    created_at_ms=0,
                    updated_at_ms=0,
                )
            )
            await repo.save_source_config(
                SourceChannel(
                    source_id="s",
                    source_type=SourceType.FEISHU_CHAT,
                    target_endpoint="source",
                )
            )
            await repo.save_rule(
                ForwardRule(
                    rule_id="rule",
                    source_id="s",
                    customer_id="c",
                    targets=targets,
                    dispatch_mode=DispatchMode.PARALLEL,
                    effective_start_time_ms=0,
                    rule_updated_at_ms=0,
                    include_keywords=("新版",),
                )
            )
        intake = IngestionService(
            self.store, record_skip=pytest.fail, clock_ms=lambda: self.ms
        )
        await intake.on_message(
            IncomingMessage(
                source_id="s",
                msg_uid="uid",
                native_msg_id="native",
                source_created_ms=0,
                sender_id="author",
                msg_type=kind,
                raw_text="" if kind == MessageType.IMAGE else BODY,
                image_assets=() if kind == MessageType.TEXT else (IMAGE,),
            )
        )

    async def tasks(self) -> Sequence[DeliveryTask]:
        async with self.store.transaction() as repo:
            return await repo.tasks_for_message("uid")


@pytest.fixture
async def scenario(wire: Wire, tmp_path: Path) -> AsyncIterator[DeliveryScenario]:
    with TemporaryDirectory(dir=tmp_path) as directory:
        path = Path(directory) / "webhook.db"
        async with open_database(path) as db:
            assert await db.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
            assert await db.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
        yield DeliveryScenario(path, wire)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("kind", "expected", "sent"),
    [
        (MessageType.TEXT, STATUS.SUCCESS, True),
        (MessageType.MIXED, STATUS.SUCCESS, True),
        (MessageType.IMAGE, STATUS.CANCELLED, False),
    ],
)
async def test_dispatch_payload(
    scenario: DeliveryScenario,
    kind: MessageType,
    expected: DeliveryStatus,
    sent: bool,
) -> None:
    await scenario.ingest(kind)
    dispatcher = scenario.dispatcher()
    await dispatcher.dispatch_due()
    await dispatcher.dispatch_due()
    [task] = await scenario.tasks()
    assert task.status == expected and task.downstream_msg_id is None
    assert [r.content for r in scenario.wire.requests] == (
        [payload(BODY)] if sent else []
    )
    assert task.error_reason == ("TARGET_CHANNEL_NO_IMAGE_SUPPORT" if not sent else "")
    assert not scenario.alerts


@pytest.mark.parametrize("success_on", [None, 2, 3, 4])
async def test_dispatch_rate_limit(
    scenario: DeliveryScenario, success_on: int | None
) -> None:
    attempts: list[int] = []

    async def limited(request: httpx.Request) -> httpx.Response:
        attempts.append(scenario.ms)
        if len(attempts) == success_on:
            return scenario.wire.reply
        return httpx.Response(429, headers={"Retry-After": "600"})

    scenario.wire.handler = limited
    await scenario.ingest()
    dispatcher = scenario.dispatcher()
    for ms in (0, 1999, 2000, 3999, 4000, 5999, 6000, 8000):
        scenario.ms = ms
        await dispatcher.dispatch_due()
    [task] = await scenario.tasks()
    assert attempts == [0, 2000, 4000, 6000][: (success_on or 4)]
    assert task.status == (STATUS.SUCCESS if success_on else STATUS.DEAD_LETTER)
    assert task.retry_count == len(attempts) - 1
    assert len(scenario.alerts) == int(success_on is None)


@pytest.mark.parametrize("code", [19001, 11249])
async def test_dispatch_permanent_rejection(
    scenario: DeliveryScenario, code: int
) -> None:
    scenario.wire.reply = httpx.Response(200, json={"StatusCode": code, "msg": SECRET})
    await scenario.ingest()
    dispatcher = scenario.dispatcher()
    await dispatcher.dispatch_due()
    scenario.ms = 10000
    await dispatcher.dispatch_due()
    [task] = await scenario.tasks()
    assert task.status == STATUS.DEAD_LETTER and task.retry_count == 0
    assert len(scenario.wire.requests) == len(scenario.alerts) == 1
    assert (
        str(code) in task.error_reason
        and SECRET not in task.error_reason + scenario.alerts[0]
    )


async def test_dispatch_unconfirmed_never_replays(scenario: DeliveryScenario) -> None:
    async def received(request: httpx.Request) -> httpx.Response:
        if str(request.url) == URL:
            assert request.content == payload(BODY)
            raise httpx.ReadTimeout(URL, request=request)
        return scenario.wire.reply

    scenario.wire.handler = received
    await scenario.ingest(second_group=True)
    dispatcher = scenario.dispatcher()
    await dispatcher.dispatch_due()
    tasks = {task.target_id: task for task in await scenario.tasks()}
    failed = tasks["group"]
    assert failed.status == STATUS.DEAD_LETTER and failed.retry_count == 0
    assert failed.error_reason.startswith("send_outcome_unknown:")
    assert tasks["other"].status == STATUS.SUCCESS
    scenario.ms = 60000
    await dispatcher.dispatch_due()
    await scenario.dispatcher().dispatch_due()
    assert sorted(str(r.url) for r in scenario.wire.requests) == sorted(
        [URL, OTHER_URL]
    )
    assert (
        len(scenario.alerts) == 1
        and URL not in scenario.alerts[0] + failed.error_reason
    )


@pytest.mark.parametrize("event", ["matching_edit", "exit", "recall"])
async def test_mutation_customer_side_effects(
    scenario: DeliveryScenario, event: str
) -> None:
    await scenario.ingest()
    dispatcher = scenario.dispatcher()
    await dispatcher.dispatch_due()
    [original] = await scenario.tasks()
    assert original.status == STATUS.SUCCESS and original.downstream_msg_id is None
    replacement = "新版  已修订\n" if event == "matching_edit" else "退出订阅"
    edit = EditedMessage(
        source_id="s",
        native_msg_id="native",
        sender_id="author",
        sender_name="",
        msg_type=MessageType.TEXT,
        raw_text=replacement,
        image_assets=(),
        updated_at_ms=1,
    )
    for _ in range(2):
        if event == "recall":
            await scenario.mutations.on_recall(
                source_id="s", native_msg_id="native", updated_at_ms=1
            )
        else:
            await scenario.mutations.on_edit(edit)
        await scenario.mutations.recover_pending()
    tasks = await scenario.tasks()
    assert (
        tasks[0].task_id == original.task_id and "同步撤回失败" in tasks[0].error_reason
    )
    assert [task.status for task in tasks[1:]] == (
        [STATUS.PENDING] if event == "matching_edit" else []
    )
    assert len(scenario.alerts) == 1 and "同步撤回失败" in scenario.alerts[0]
    assert [r.content for r in scenario.wire.requests] == [payload(BODY)]
    await dispatcher.dispatch_due()
    await scenario.dispatcher().dispatch_due()
    expected = [BODY, replacement] if event == "matching_edit" else [BODY]
    assert [r.content for r in scenario.wire.requests] == [
        payload(body) for body in expected
    ]
    assert all(task.status == STATUS.SUCCESS for task in await scenario.tasks())
