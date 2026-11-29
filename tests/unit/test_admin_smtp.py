import ast
import asyncio
import inspect
import json
import logging
import re
import ssl
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock

import aiosmtplib
import httpx
import pytest
from aiosmtplib import errors
from aiosmtplib.response import SMTPResponse
from test_alert_service import Store

from fwd.adapters.alerts import admin_smtp
from fwd.adapters.alerts.admin_feishu import AdminFeishuAlertAdapter
from fwd.adapters.alerts.admin_smtp import (
    AdminSmtpAlertAdapter,
    AdminSmtpAlertError,
    AdminSmtpConfig,
    SmtpSend,
)
from fwd.application.alert_service import (
    AlertCategory,
    AlertDisposition,
    AlertEvent,
    AlertService,
)
from fwd.domain.masking import mask_text

SENDER = "sender@example.test"
RECIPIENT = "admin@example.test"
PASSWORD = "  s3cret-fixture  "
USER = "private-user"
ECHO = f"fixture-server-echo {USER} {PASSWORD} {RECIPIENT} {SENDER}"
AUTH = {"username": USER, "password": PASSWORD}
SUBJECT = "消息转发系统管理员告警"


def config(**overrides):
    return AdminSmtpConfig(
        **{
            "host": "smtp.example.test",
            "port": 587,
            "from_addr": SENDER,
            "to_addr": RECIPIENT,
            **overrides,
        }
    )


def parsed(call):
    return BytesParser(policy=policy.default).parsebytes(
        call.args[0].as_bytes(policy=policy.SMTP)
    )


def test_send_protocol_matches_installed_library():
    signature = inspect.signature(SmtpSend.__call__)
    assert signature.replace(
        parameters=list(signature.parameters.values())[1:]
    ) == inspect.signature(aiosmtplib.send)
    assert (
        inspect.signature(AdminSmtpAlertAdapter).parameters["send"].default
        is aiosmtplib.send
    )


@pytest.mark.parametrize("mode", ["starttls", "implicit"])
async def test_full_utf8_mail_and_envelope(mode):
    send = AsyncMock(return_value=({}, ECHO))
    cfg = config(tls_mode=mode, **AUTH)
    adapter = AdminSmtpAlertAdapter(config=cfg, send=send)
    body = (
        "批次=fixture-17\n"
        + '恢复🙂 "中文"\n' * 1400
        + f"凭据{PASSWORD}，token=private-token-string\n末行"
    )
    assert len(body.encode()) > 20_000
    assert await adapter.send_alert(redacted_text=body) is None
    send.assert_awaited_once()
    call = send.await_args
    assert call.kwargs == {
        "hostname": cfg.host,
        "port": 587,
        "sender": SENDER,
        "recipients": [RECIPIENT],
        "username": USER,
        "password": PASSWORD,
        "timeout": 10.0,
        "validate_certs": True,
        "use_tls": mode == "implicit",
        "start_tls": mode == "starttls",
    }
    mail = parsed(call)
    assert (mail["From"], mail["To"], mail["Subject"]) == (SENDER, RECIPIENT, SUBJECT)
    assert (mail.get_content_type(), mail.get_content_charset()) == (
        "text/plain",
        "utf-8",
    )
    assert mail.get_content() == mask_text(body).replace(PASSWORD, "****")
    assert all(
        value not in repr(cfg) + repr(adapter)
        for value in (PASSWORD, USER, SENDER, RECIPIENT)
    )


@pytest.mark.parametrize(
    "options",
    [
        {"host": ""},
        {"host": " host"},
        {"host": "ab\tcd"},
        {"host": "ab\x00"},
        {"host": "ab\n"},
        {"port": True},
        {"port": False},
        {"port": 1.0},
        {"port": 0},
        {"port": 65536},
        {"timeout_s": 0},
        {"timeout_s": -1},
        {"timeout_s": float("nan")},
        {"timeout_s": float("inf")},
        {"tls_mode": "auto"},
        {"username": USER},
        {"password": PASSWORD},
        {"username": " \t", "password": PASSWORD},
        {"username": USER, "password": ""},
        {"subject": "\r" + SUBJECT},
        {"subject": SUBJECT + "\n"},
        {"subject": "  "},
    ],
)
def test_invalid_configuration(options):
    send = AsyncMock()
    with pytest.raises(ValueError) as caught:
        AdminSmtpAlertAdapter(config=config(**options), send=send)
    assert not any(
        value in str(caught.value) for value in (USER, PASSWORD, SENDER, RECIPIENT)
    )
    send.assert_not_called()


@pytest.mark.parametrize("field", ["from_addr", "to_addr"])
@pytest.mark.parametrize(
    "address",
    [
        "",
        USER,
        "@example.test",
        "user@",
        "bad..local@example.test",
        RECIPIENT + "," + SENDER,
        f"Name <{RECIPIENT}>",
        f"<{RECIPIENT}>",
        f"\r{RECIPIENT}",
        RECIPIENT + "\n",
        RECIPIENT + "\r\nBcc: other@example.test",
        RECIPIENT + " (private)",
    ],
)
def test_single_bare_address_only(field, address):
    with pytest.raises(ValueError, match="^invalid mailbox$") as caught:
        config(**{field: address})
    assert caught.value.__context__ is caught.value.__cause__ is None


@pytest.mark.parametrize("port,password", [(1, None), (65535, "   ")])
async def test_port_and_auth_boundaries(port, password):
    cfg = config(
        port=port,
        username=None if password is None else USER,
        password=password,
        from_addr=" " + SENDER + " ",
        to_addr='"admin on call"@example.test',
    )
    send = AsyncMock(return_value=({}, "ok"))
    await AdminSmtpAlertAdapter(config=cfg, send=send).send_alert(
        redacted_text="report"
    )
    assert send.await_args.kwargs["password"] == password
    assert send.await_args.kwargs["sender"] == SENDER
    assert send.await_args.kwargs["recipients"] == ['"admin on call"@example.test']


@pytest.mark.parametrize(
    "error,expected",
    [
        (errors.SMTPConnectError(ECHO), ("connect_error",)),
        (errors.SMTPConnectResponseError(421, ECHO), ("connect_error", 421)),
        (ssl.SSLCertVerificationError(ECHO), ("tls_error",)),
        (
            errors.SMTPException("SMTP STARTTLS extension not supported by server."),
            ("tls_error",),
        ),
        (errors.SMTPResponseException(454, ECHO), ("tls_error", 454)),
        (errors.SMTPAuthenticationError(535, ECHO), ("auth_failed", 535)),
        (errors.SMTPDataError(554, ECHO), ("data_error", 554)),
        (
            errors.SMTPRecipientsRefused(
                [errors.SMTPRecipientRefused(550, ECHO, RECIPIENT)]
            ),
            ("recipients_refused", 550),
        ),
        (errors.SMTPReadTimeoutError(ECHO), ("timeout",)),
        (errors.SMTPResponseException(500, ECHO), ("smtp_error", 500)),
        (ValueError(ECHO), ("smtp_error",)),
        (None, ("recipients_refused", 551)),
    ],
)
async def test_safe_failure_once(error, expected, caplog):
    caplog.set_level(logging.DEBUG)
    send = AsyncMock(
        side_effect=error, return_value=({RECIPIENT: SMTPResponse(551, ECHO)}, ECHO)
    )
    adapter = AdminSmtpAlertAdapter(config=config(**AUTH), send=send)
    with pytest.raises(AdminSmtpAlertError) as caught:
        await adapter.send_alert(redacted_text=ECHO)
    send.assert_awaited_once()
    assert caught.value.args == expected
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert all(
        value not in caplog.text + str(caught.value)
        for value in (USER, PASSWORD, SENDER, RECIPIENT, "fixture-server-echo")
    )


@pytest.mark.parametrize(
    "external", [False, True], ids=["total_timeout", "caller_cancel"]
)
async def test_blocked_send(external):
    entered = asyncio.Event()

    async def block(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    send = AsyncMock(side_effect=block)
    adapter = AdminSmtpAlertAdapter(
        config=config(timeout_s=10 if external else 0.01), send=send
    )
    async with asyncio.timeout(2):
        task = asyncio.create_task(adapter.send_alert(redacted_text="report"))
        await entered.wait()
        if external:
            task.cancel("caller")
            with pytest.raises(asyncio.CancelledError, match="caller"):
                await task
        else:
            with pytest.raises(AdminSmtpAlertError, match="^timeout$") as caught:
                await task
            assert caught.value.__context__ is caught.value.__cause__ is None
    send.assert_awaited_once()


def service(store, client, send, **feishu_options):
    return AlertService(
        store,
        clock_ms=lambda: 1000,
        primary=AdminFeishuAlertAdapter(
            webhook_url="https://feishu.example.test/hook",
            client=client,
            **feishu_options,
        ),
        fallback=AdminSmtpAlertAdapter(config=config(**AUTH), send=send),
    )


def report(body):
    return AlertEvent(
        category=AlertCategory.DAILY_REPORT, occurred_at_ms=1000, text=body
    )


@pytest.mark.parametrize("scenario", ["primary_ok", "20001_bytes", "primary_timeout"])
async def test_real_primary_and_fallback(scenario):
    posts = []

    async def transport(request):
        posts.append(json.loads(request.content)["content"]["text"])
        if scenario == "primary_timeout":
            await asyncio.Event().wait()
        return httpx.Response(200, json={"code": 0})

    store = Store()
    send = AsyncMock(return_value=({}, "ok"))
    body = '批次=fixture\n🙂 "恢复" token=private-token-string\n末行'
    if scenario == "20001_bytes":
        size = len(
            json.dumps(
                {"msg_type": "text", "content": {"text": mask_text(body)}},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        )
        body = "x" * (20_001 - size) + body
    assert (
        inspect.signature(AdminFeishuAlertAdapter).parameters["timeout_s"].default
        == 5.0
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        alerts = service(
            store,
            client,
            send,
            timeout_s=0.01 if scenario == "primary_timeout" else 5.0,
        )
        async with asyncio.timeout(2):
            assert await alerts.emit(report(body)) == AlertDisposition.DELIVERED
    assert posts == ([] if scenario == "20001_bytes" else [mask_text(body)])
    if scenario == "primary_ok":
        send.assert_not_called()
    else:
        send.assert_awaited_once()
        assert parsed(send.await_args).get_content() == mask_text(body)
    assert not store.data.rows


async def test_real_outage_snapshot_and_restart():
    store = Store()
    bodies = ["告警一 token=some-private-token", "告警二\n末行"]
    down = AsyncMock(side_effect=errors.SMTPConnectError(ECHO))
    restored = AsyncMock(return_value=({}, "ok"))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(503))
    ) as client:
        alerts = service(store, client, down)
        for body in bodies:
            async with store.transaction() as repo:
                key = await alerts.record(repo, report(body))
            original_id = max(store.data.rows)
            assert await alerts.after_commit(key) == AlertDisposition.PENDING_RECOVERY
            entries = dict(zip(store.data.rows, store.documents(), strict=True))
            assert entries[original_id]["key"] == key
            assert any(
                e["kind"] == "outage" and e["ids"] == [original_id]
                for e in entries.values()
            )
        await alerts.recover_pending()
        [batch] = [
            entry["key"] for entry in store.documents() if entry["kind"] == "batch"
        ]
        expected = f"断网期间异常汇总 批次={batch} 共 2 条" + "".join(
            f"\n[DAILY_REPORT]  {mask_text(body)}" for body in bodies
        )
        assert parsed(down.await_args).get_content() == expected
        restarted = service(store, client, restored)
        await restarted.recover_pending()
        assert not store.data.rows
        await restarted.recover_pending()
        restored.assert_awaited_once()
        assert parsed(restored.await_args).get_content() == expected


def test_adapter_is_physically_isolated():
    source = Path(inspect.getfile(admin_smtp)).read_text(encoding="utf-8")
    assert not re.search(
        r"forward_rules|getenv|environ|repositories|\bsql\b|\b(?:SELECT|INSERT|DELETE|UPDATE)\b",
        source,
        re.I,
    )
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0
            modules = [node.module]
        elif isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        else:
            continue
        for module in modules:
            assert module.split(".")[0] in sys.stdlib_module_names | {
                "aiosmtplib",
                "structlog",
            } or module in {"fwd.domain.masking", "fwd.ports.alert_adapter"}
