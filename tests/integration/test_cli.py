import asyncio
import io
import json
import logging
import signal
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import pytest
import structlog
import yaml
from typer.testing import CliRunner

from fwd.cli import main as cli
from fwd.domain.models import (
    DeliveryStatus,
    DeliveryTask,
    DispatchMode,
    MessageType,
    SenderCapabilities,
    SenderType,
    SessionStatus,
    SourceMessage,
    SourceType,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external connection or browser")

    connect = socket.socket.connect

    def local(sock, address):
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return connect(sock, address)
        return forbidden()

    monkeypatch.setattr(socket.socket, "connect", local)
    from playwright.async_api import BrowserType

    monkeypatch.setattr(BrowserType, "launch_persistent_context", forbidden)


@pytest.fixture
def world(tmp_path, monkeypatch):
    with TemporaryDirectory(dir=tmp_path) as directory:
        root = Path(directory)
        env = dict(
            ADMIN_FEISHU_WEBHOOK_URL="https://admin.invalid",
            ADMIN_SMTP_HOST="mail.invalid",
            ADMIN_SMTP_PORT="587",
            ADMIN_EMAIL_FROM="from@example.org",
            ADMIN_EMAIL_TO="to@example.org",
            FEISHU_APP_ID="bot",
            FEISHU_APP_SECRET="offline-fixture-only",
            FWD_LOG_PATH=str(root / "runtime" / "logs" / "fwd.log"),
        )
        app = SenderType.FEISHU_APP_BOT
        deploy = cli.Deployment(
            sources={SourceType.FEISHU_CHAT: lambda *_: AsyncMock()},
            source_conversations={"s": "s", "t": "t"},
            target_conversations={(app, name): name for name in ("ra", "rb", "s")},
        )
        settings = cli.Settings(root / "test.db", env, deploy)
        monkeypatch.setattr(cli, "_settings", lambda path: settings)
        yield settings
    assert not list(tmp_path.iterdir())


def invoke(*args, code=0, input=None):
    result = CliRunner().invoke(cli.app, list(args), input=input)
    assert result.exit_code == code, (result.output, result.exception)
    return result.stdout


def document():
    return {
        "customers": [
            {"customer_id": n, "customer_name": n, "status": "ENABLED"}
            for n in ("a", "b")
        ],
        "sources": [
            {"source_id": n, "source_type": "FEISHU_CHAT", "target_endpoint": n}
            for n in ("s", "t")
        ],
        "rules": [
            {
                "rule_id": n,
                "source_id": s,
                "customer_id": customer,
                "dispatch_mode": "PARALLEL",
                "include_keywords": ["BTC"],
                "targets": [
                    {
                        "target_id": n,
                        "sender_type": "FEISHU_APP_BOT",
                        "sender_account_id": "bot",
                    }
                ],
            }
            for n, s, customer in (("ra", "s", "a"), ("rb", "t", "b"))
        ],
    }


def apply_result(world, config):
    path = world.db.with_suffix(".yaml")
    path.write_text(yaml.safe_dump(config), encoding="utf8")
    return CliRunner().invoke(cli.app, ["apply", "-f", str(path)])


def save(world, config, code=0):
    result = apply_result(world, config)
    assert result.exit_code == code, (result.output, result.exception)
    return result.stdout


def store(world):
    return cli.SQLiteRepositoryStore(world.db)


async def seed(world, status, *, rule="ra", count=1):
    async with store(world).transaction() as repo:
        row = await repo.get_rule(rule)
        await repo.insert_message(
            SourceMessage(
                msg_uid=rule,
                source_id=row.source_id,
                msg_type=MessageType.TEXT,
                raw_text="private-body-123456",
                source_created_ms=cli._now(),
                ingested_at_ms=10,
                updated_at_ms=10,
            )
        )
        for index in range(count):
            assert await repo.insert_task(
                DeliveryTask(
                    msg_uid=rule,
                    rule_id=rule,
                    target_id=rule,
                    customer_id=row.customer_id,
                    sender_type=SenderType.FEISHU_APP_BOT,
                    dispatch_mode=DispatchMode.PARALLEL,
                    status=status,
                    retry_count=3,
                    idempotency_key=f"{rule}-{index}",
                    created_at_ms=20,
                    updated_at_ms=20,
                    error_reason="private-body-123456 token=secret123456",
                )
            )


async def task(world):
    async with store(world).transaction() as repo:
        return await repo.get_task(1)


def test_wal_apply_validation_and_pause(world):
    config = document()
    assert save(world, config) == "Applied config version 1\n"

    async def check():
        async with cli.open_database(world.db) as db:
            for pragma, val in (
                ("journal_mode", "wal"),
                ("foreign_keys", 1),
                ("busy_timeout", 5000),
            ):
                assert (await db.execute_fetchall("PRAGMA " + pragma))[0][0] == val

    asyncio.run(check())
    for field in (
        {"exclude_keywords": ["BTC"]},
        {"speaker_whitelist": ["x"], "speaker_blacklist": ["x"]},
        {"targets": [dict(config["rules"][0]["targets"][0], target_id="s")]},
    ):
        invalid = document()
        invalid["rules"][0].update(field)
        save(world, invalid, 2)

        async def verify():
            async with store(world).transaction() as repo:
                assert await repo.config_version() == 1
                assert (await repo.get_rule("ra")).targets[0].target_id == "ra"

        asyncio.run(verify())
    for cmd, value in (("pause-all", True), ("resume-all", False)):
        invoke(cmd)
        assert json.loads(invoke("status"))["global_paused"] is value


@pytest.mark.parametrize(
    "args",
    [
        ("start",),
        ("reload",),
        ("apply",),
        ("apply", "-f", "no-such-file"),
        ("purge",),
        ("purge", "--rule", "ra", "--customer", "a"),
        ("replay",),
        ("replay", "--task-id", "0"),
        ("session-recover",),
        ("session-recover", "--source", "s", "--account", "bot"),
        ("dlq", "list", "--limit", "0"),
        ("status", "--limit", "-1"),
        ("pause-all", "x"),
        ("resume-all", "x"),
        ("run", "--bogus"),
    ],
)
def test_parameter_errors(world, args):
    invoke(*args, code=2)


@pytest.mark.parametrize("scope", [("--customer", "a"), ("--rule", "ra")])
def test_purge_scoped(world, scope):
    save(world, document())
    asyncio.run(seed(world, DeliveryStatus.PENDING))
    asyncio.run(seed(world, DeliveryStatus.RETRY_WAIT, rule="rb"))
    assert invoke("purge", *scope) == "Cancelled 1 tasks\n"
    assert asyncio.run(task(world)).status == DeliveryStatus.CANCELLED
    assert json.loads(invoke("status", "--customer", "b"))["backlog"] == {
        "RETRY_WAIT": 1
    }


@pytest.mark.parametrize(
    ("disabled", "force", "answers", "code"),
    [
        (False, False, "", 0),
        (True, False, "", 2),
        (True, True, "", 2),
        (True, True, "wrong\n", 2),
        (True, True, "a\n", 2),
        (True, True, "a\nno\n", 2),
        (True, True, "a\nCONFIRM FORCE REPLAY\n", 0),
    ],
)
def test_replay_confirmation(world, disabled, force, answers, code):
    save(world, document())
    asyncio.run(seed(world, DeliveryStatus.DEAD_LETTER))
    if disabled:
        config = document()
        config["customers"][0]["status"] = config["rules"][0]["status"] = "DISABLED"
        save(world, config)
    args = ["replay", "--task-id", "1"]
    invoke(*args, *(["--force-disabled"] if force else []), input=answers, code=code)
    row = asyncio.run(task(world))
    if code:
        assert (row.status, row.retry_count, row.force_replay_flag) == (
            DeliveryStatus.DEAD_LETTER,
            3,
            False,
        )
    else:
        assert (row.status, row.retry_count, row.force_replay_flag) == (
            DeliveryStatus.PENDING,
            0,
            disabled,
        )
        invoke(*args, code=2)


def test_queries_and_failure(world, monkeypatch):
    save(world, document())
    for rule in ("ra", "rb"):
        asyncio.run(seed(world, DeliveryStatus.DEAD_LETTER, rule=rule, count=2))
    result = invoke("dlq", "list", "--customer", "b", "--limit", "1")
    assert "private-body" not in result and "secret123456" not in result
    rows = json.loads(result)
    assert len(rows) == 1 and rows[0]["customer_id"] == "b"
    doc = json.loads(invoke("status", "--customer", "b", "--limit", "1"))
    assert [row["source_id"] for row in doc["sources"]] == ["t"]
    assert [row["customer_id"] for row in doc["customers"]] == ["b"]
    assert doc["config_version"] == 1 and "memory_percent" in doc["resources"]
    monkeypatch.setattr(
        cli.LocalMaintenanceIO, "sample_resources", AsyncMock(side_effect=OSError)
    )
    invoke("status", code=1)


async def event(world, sid, aid, after, since=100):
    async with store(world).transaction() as repo:
        await repo.record_session_change(
            source_id=sid,
            account_id=aid,
            to_status=after,
            from_status=SessionStatus.ONLINE,
            reason="test",
            created_at_ms=since,
            offline_since_ms=since,
        )


@pytest.mark.parametrize(
    ("age", "factory", "backfilled"),
    [(3600000, True, True), (3600001, True, False), (100, False, False)],
)
def test_session_recovery(world, monkeypatch, age, factory, backfilled):
    save(world, document())
    asyncio.run(event(world, "s", "", SessionStatus.OFFLINE_ALERTED))
    asyncio.run(event(world, None, "bot", SessionStatus.OFFLINE_ALERTED))
    clear = AsyncMock()
    monkeypatch.setattr(cli.AlertService, "clear_offline", clear)
    monkeypatch.setattr(cli, "_now", lambda: 100 + age)
    adapter = AsyncMock()

    @asynccontextmanager
    async def history(source):
        assert source.offline_since_ms == 100
        yield adapter

    if factory:
        world.deployment.history = history
    out = invoke("session-recover", "--source", "s")
    clear.assert_awaited_once_with("source:s")
    if backfilled:
        adapter.backfill.assert_awaited_once_with(
            last_watermark_ms=0, recovered_at_ms=100 + age
        )
    else:
        assert "待守护进程接续" in out
        adapter.backfill.assert_not_awaited()
    invoke("session-recover", "--account", "bot")
    assert clear.await_args.args == ("account:bot",)

    async def check():
        async with store(world).transaction() as repo:
            src = await repo.get_source("s")
            assert src.session_status == SessionStatus.ONLINE
            assert src.offline_since_ms == (None if backfilled else 100)
            assert await repo.get_account_session_status("bot") == SessionStatus.ONLINE

    asyncio.run(check())


def test_logging_masks_structlog_stdlib_and_media(world):
    stream = io.StringIO()
    restore = cli.configure_logging(stream)
    try:
        logging.getLogger("fwd.application").warning(
            "Cookie: sid=%s", "mysecret-cookie-value"
        )
        structlog.get_logger("fwd.api").info(
            "url https://host.invalid/?sig=hidden-signature",
            nested=[{"api_key": "sensitive-long-key"}, {"authorization": "short"}],
        )
        from fwd.adapters.media.media_manager import _LOG

        _LOG.warning(
            "Bearer my-bearer-token https://open.feishu.cn/open-apis/bot/v2/hook/private-hook-token"
        )
        log = stream.getvalue()
        for secret in (
            "mysecret-cookie-value",
            "hidden-signature",
            "sensitive-long-key",
            "short",
            "my-bearer-token",
            "private-hook-token",
        ):
            assert secret not in log
        assert [json.loads(line)["level"] for line in log.splitlines()] == [
            "warning",
            "info",
            "warning",
        ]
        assert "sens****-key" in log and "hidd****ture" in log
    finally:
        restore()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_run_reconciliation_signal_and_shutdown(world, monkeypatch, sig):
    config = document()
    config["rules"] = []
    save(world, config)
    asyncio.run(event(world, None, "same", SessionStatus.OFFLINE_ALERTED, 1))
    asyncio.run(event(world, None, "same", SessionStatus.ONLINE, 2))
    asyncio.run(event(world, None, "still-offline", SessionStatus.OFFLINE_ALERTED, 3))
    asyncio.run(event(world, "t", "", SessionStatus.OFFLINE_ALERTED, 4))
    order = []
    for cls in (cli.AlertService, cli.RecoveryScanner, cli.MaintenanceService):
        for method in ("start", "stop"):

            async def called(self, *, name=f"{cls.__name__}.{method}"):
                order.append(name)

            monkeypatch.setattr(cls, method, called)

    original_clear = cli.AlertService.clear_offline

    async def clear(self, entity):
        order.append(entity)
        await original_clear(self, entity)

    monkeypatch.setattr(cli.AlertService, "clear_offline", clear)
    clients = []

    class Source:
        def __init__(self, src, deps):
            clients.append(deps.client)
            self.sid = src.source_id

        async def start(self, channel, callbacks):
            order.append("start " + self.sid)
            assert callbacks.ingestion and callbacks.mutations
            if "start s" in order and "start t" in order:
                asyncio.get_running_loop().call_soon(signal.raise_signal, sig)

        async def stop(self):
            order.append("stop " + self.sid)

    world.deployment.sources[SourceType.FEISHU_CHAT] = Source
    before = signal.getsignal(sig)
    invoke("run")
    assert before == signal.getsignal(sig)
    assert all(client.is_closed for client in clients)
    assert order[:5] == [
        "source:s",
        "account:same",
        "AlertService.start",
        "RecoveryScanner.start",
        "MaintenanceService.start",
    ]
    assert set(order[5:7]) == {"start s", "start t"}
    assert order[-5:] == [
        "stop t",
        "stop s",
        "MaintenanceService.stop",
        "AlertService.stop",
        "RecoveryScanner.stop",
    ]


@pytest.mark.parametrize(
    ("port", "mode", "expected"),
    [
        (465, None, "implicit"),
        (465, "", "implicit"),
        (587, None, "starttls"),
        (587, " \t", "starttls"),
        (587, " IMPLICIT\t", "implicit"),
        (465, " StartTLS ", "starttls"),
    ],
)
async def test_runtime_configures_admin_smtp_tls_mode(world, port, mode, expected):
    world.env["ADMIN_SMTP_PORT"] = str(port)
    if mode is not None:
        world.env["ADMIN_SMTP_TLS_MODE"] = mode

    async with cli.build_runtime(world) as (runtime, _):
        _, fallback = runtime.bindings.alerts._channels
        assert isinstance(fallback, cli.AdminSmtpAlertAdapter)
        assert (fallback._config.port, fallback._config.tls_mode) == (port, expected)


async def test_runtime_rejects_invalid_admin_smtp_tls_mode(world):
    world.env["ADMIN_SMTP_TLS_MODE"] = "unsupported"

    with pytest.raises(cli.ConfigError, match=r"^Invalid ADMIN_SMTP_TLS_MODE\. Expected implicit or starttls\.$"):
        async with cli.build_runtime(world):
            pytest.fail("Invalid SMTP configuration allowed runtime startup")


@pytest.mark.parametrize("webhook,smtp", [(False, False), (True, False), (False, True), (True, True)])
async def test_runtime_only_sends_on_configured_admin_channels(world, webhook, smtp, monkeypatch):
    http = AsyncMock()
    mail = AsyncMock()
    monkeypatch.setattr(cli.AdminFeishuAlertAdapter, "send_alert", http)
    monkeypatch.setattr(cli.AdminSmtpAlertAdapter, "send_alert", mail)
    if not webhook:
        world.env["ADMIN_FEISHU_WEBHOOK_URL"] = ""
    if not smtp:
        for name in world.env:
            if name.startswith(("ADMIN_SMTP_", "ADMIN_EMAIL_")):
                world.env[name] = ""
    async with cli.build_runtime(world) as (runtime, _):
        service = runtime.bindings.alerts
        await service.emit(cli.AlertEvent(category=cli.AlertCategory.DAILY_REPORT, text="status", occurred_at_ms=0))
        for _ in range(3):
            await service.flush_due()
            await service.recover_pending()
        assert http.await_count == int(webhook)
        assert mail.await_count == int(smtp and not webhook)
        if webhook and smtp:
            http.side_effect = OSError("offline")
            await service.emit(cli.AlertEvent(category=cli.AlertCategory.DAILY_REPORT, text="second", occurred_at_ms=1))
            mail.assert_awaited_once_with(redacted_text="second")


@pytest.mark.parametrize("changes,field", [
    ({"ADMIN_FEISHU_WEBHOOK_URL": "http://unsafe.invalid"}, "ADMIN_FEISHU_WEBHOOK_URL"),
    ({"ADMIN_FEISHU_WEBHOOK_URL": "https://ops.invalid/a\x00b"}, "ADMIN_FEISHU_WEBHOOK_URL"),
    ({"ADMIN_SMTP_HOST": ""}, "ADMIN_SMTP_HOST"),
    ({"ADMIN_SMTP_PORT": "1.5"}, "ADMIN_SMTP_PORT"),
    ({"ADMIN_SMTP_USERNAME": "only-user"}, "ADMIN_SMTP_PASSWORD"),
    ({"ADMIN_SMTP_TLS_MODE": "off"}, "ADMIN_SMTP_TLS_MODE"),
])
async def test_runtime_rejects_invalid_admin_channel_even_when_other_is_valid(world, changes, field):
    world.env.update(changes)
    with pytest.raises(cli.ConfigError, match=field):
        async with cli.build_runtime(world):
            pytest.fail("Invalid administrator channel permitted")


@pytest.mark.parametrize("value", ["", "0", "-1", "not-a-number"])
def test_settings_rejects_invalid_browser_memory_limit(world, value):
    env = world.env | {"FEISHU_MEMORY_LIMIT_BYTES": value}
    with pytest.raises(cli.ConfigError, match="must be a positive integer"):
        cli.Settings(world.db, env, world.deployment)


def test_settings_applies_explicit_browser_memory_limit(world):
    env = world.env | {"FEISHU_MEMORY_LIMIT_BYTES": "1250000000"}
    settings = cli.Settings(world.db, env, world.deployment)
    assert world.memory_limit_bytes == 1_610_612_736
    assert settings.memory_limit_bytes == 1_250_000_000


@pytest.mark.parametrize("key", [None, "", "short"])
def test_first_apply_validates_real_binding_without_requiring_a_generated_key(world, key):
    config = document()
    config["rules"] = config["rules"][:1]
    config["rules"][0]["targets"][0]["sender_type"] = "FEISHU_REAL_ACCOUNT"
    world.deployment.real_accounts["bot"] = cli.AccountProfile(
        user_data_dir=world.db.parent / "profile", expected_account_id="7000000000000000001",
    )
    world.deployment.conversations["ra", "bot"] = cli.ConversationTarget(
        url="https://offline-test.feishu.cn/next/messenger/", conversation_id="1000000000000000001",
    )
    if key is not None:
        world.env["FEISHU_RECEIPT_HMAC_KEY"] = key
    result = apply_result(world, config)
    if key == "short":
        assert result.exit_code == 2 and "32 UTF-8 bytes" in result.output
    else:
        assert result.exit_code == 0, result.output
        world.deployment.real_accounts.clear()
        assert "Missing real account target binding" in apply_result(world, config).output


def test_missing_protocol_fails_before_config_commit(world):
    save(world, document())
    config = document()
    config["rules"] = []
    world.deployment.sources.clear()
    result = apply_result(world, config)
    assert result.exit_code == 2 and "Missing source factory" in result.output
    assert json.loads(invoke("status"))["config_version"] == 1


@pytest.mark.parametrize("cycle", ["self", "three-hops", "disabled"])
def test_apply_rejects_cycles_using_conversation_bindings(world, cycle):
    save(world, document())
    config = document()
    first, second = config["rules"]
    native = [f"10000000000000000{i:02d}" for i in (1, 2, 3)]
    for row, chat in zip(config["sources"], native):
        world.deployment.source_conversations[row["source_id"]] = chat
    third = dict(second, rule_id="rc", source_id="u")
    if cycle == "self":
        account = "bot"
        alias = "first-alias"
        world.env["FEISHU_RECEIPT_HMAC_KEY"] = "test-only-receipt-key-" * 2
        world.deployment.real_accounts[account] = cli.AccountProfile(
            user_data_dir=world.db.parent / "profile", expected_account_id="7000000000000000001",
        )
        world.deployment.conversations[alias, account] = cli.ConversationTarget(
            url="https://offline-test.feishu.cn/next/messenger/", conversation_id=native[0],
        )
        first["targets"] = [dict(target_id=alias, sender_type=SenderType.FEISHU_REAL_ACCOUNT.value,
                                 sender_account_id=account)]
        edges = ()
    else:
        config["sources"].append(dict(config["sources"][0], source_id="u"))
        world.deployment.source_conversations["u"] = native[2]
        config["rules"].append(third)
        edges = (
            (first, "second-alias", native[1]),
            (second, "third-alias", native[2]),
            (third, "first-alias", native[0]),
        )
    if cycle == "disabled":
        third["status"] = "DISABLED"
    for rule, alias, chat in edges:
        kind = SenderType.FEISHU_WEBHOOK if rule is second else SenderType.FEISHU_APP_BOT
        rule["targets"] = [dict(target_id=alias, sender_type=kind.value, sender_account_id="bot")]
        world.deployment.target_conversations[kind, alias] = chat
        if kind == SenderType.FEISHU_WEBHOOK:
            world.deployment.webhooks[alias, "bot"] = cli.WebhookEndpoint(webhook_url="https://example.invalid/hook")
    result = apply_result(world, config)
    assert result.exit_code == 2 and "Forwarding cycle" in result.output
    cycle_chats = native[:1] if cycle == "self" else native
    assert " -> ".join([*cycle_chats, native[0]]) in result.output
    assert json.loads(invoke("status"))["config_version"] == 1


@pytest.mark.parametrize("missing", ["identity", "webhook", "account"])
def test_apply_missing_target_binding_preserves_queue(world, missing):
    save(world, document())
    asyncio.run(seed(world, DeliveryStatus.PENDING))
    config = document()
    config["rules"][0]["status"] = "DISABLED"
    target = config["rules"][1]["targets"][0]
    if missing == "identity":
        target["target_id"] = "unknown"
        expected = "Missing or invalid conversation binding"
    elif missing == "webhook":
        target["sender_type"] = SenderType.FEISHU_WEBHOOK.value
        expected = "Missing webhook target binding"
    else:
        target["sender_account_id"] = "unconfigured-account"
        expected = "Missing application bot account binding"
    result = apply_result(world, config)
    assert result.exit_code == 2 and expected in result.output
    assert json.loads(invoke("status"))["config_version"] == 1
    assert asyncio.run(task(world)).status == DeliveryStatus.PENDING


async def test_one_delivery_per_conversation_through_ingestion_edits_and_recall(world):
    config = document()
    config["sources"] = config["sources"][:1]
    first, second = config["rules"]
    second.update(source_id="s", include_keywords=[])
    bot = SenderType.FEISHU_APP_BOT
    webhook = SenderType.FEISHU_WEBHOOK
    first["targets"].append(dict(first["targets"][0], target_id="same-bot-alias"))
    second["targets"] = [dict(target_id="webhook-alias", sender_type=webhook.value, sender_account_id="")]
    chat = "1000000000000000008"
    identities = {(bot, "ra"): chat, (bot, "same-bot-alias"): chat, (webhook, "webhook-alias"): chat}
    world.deployment.target_conversations.update(identities)
    capabilities = SenderCapabilities(
        supports_single_bubble_mixed=False, supports_image_upload=False,
        supports_recall=True, supports_inline_edit=True,
    )
    first_sender, second_sender = AsyncMock(), AsyncMock()
    for kind, sender in ((bot, first_sender), (webhook, second_sender)):
        sender.capabilities = capabilities
        sender.send.return_value = kind.value
        world.deployment.senders[kind] = lambda *_, sender=sender: sender

    await asyncio.to_thread(save, world, config)
    async with cli.build_runtime(world) as (runtime, _):
        now = cli._now()
        await runtime.callbacks.on_message(cli.IncomingMessage(
            source_id="s", msg_uid="s:unique", native_msg_id="unique",
            source_created_ms=now, msg_type=MessageType.TEXT, raw_text="BTC original",
        ))
        await runtime.dispatcher.dispatch_due()
        assert first_sender.send.await_count == 1 and second_sender.send.await_count == 0
        assert first_sender.send.await_args.args[0].target_id == "ra"

        for revision, text in enumerate(("new outside rule one", "BTC back again"), start=1):
            await runtime.callbacks.on_edit(cli.EditedMessage(
                source_id="s", native_msg_id="unique", updated_at_ms=now + revision,
                sender_id="", sender_name="", msg_type=MessageType.TEXT, raw_text=text,
                image_assets=(),
            ))
            await runtime.dispatcher.dispatch_due()
            assert (first_sender.send.await_count, second_sender.send.await_count) == (revision, 1)
        assert (first_sender.recall.await_count, second_sender.recall.await_count) == (1, 1)

        await runtime.callbacks.on_recall(source_id="s", native_msg_id="unique", updated_at_ms=now + 3)
        assert (first_sender.recall.await_count, second_sender.recall.await_count) == (2, 1)
        async with store(world).transaction() as repo:
            tasks = await repo.tasks_for_message("s:unique")
            assert [t.target_id for t in tasks] == ["ra", "webhook-alias", "ra"]
            assert all(t.status == DeliveryStatus.SUCCESS for t in tasks)
            assert not await repo.list_ready_target_syncs(limit=10)


async def test_cross_connection_reload_and_stable_receipt_key(world, monkeypatch):
    config = document()
    config["sources"] = config["sources"][:1]
    config["rules"] = config["rules"][:1]
    config["rules"][0]["targets"][0]["sender_type"] = "FEISHU_REAL_ACCOUNT"
    key = "跨" * 12
    world.env["FEISHU_RECEIPT_HMAC_KEY"] = key
    version = await cli._config(world.db).apply(yaml.safe_dump(config))
    records = []
    world.deployment.senders[SenderType.FEISHU_REAL_ACCOUNT] = (
        lambda client, root, secret, stack: records.append(secret) or AsyncMock()
    )
    source = AsyncMock()
    world.deployment.sources[SourceType.FEISHU_CHAT] = lambda *args: source
    async with cli.build_runtime(world) as (runtime, snapshots):
        previous = runtime.routes.key
        received = asyncio.Event()

        async def start(channel, callbacks):
            received.set()

        source.start.side_effect = start
        watcher = asyncio.create_task(runtime.watch(snapshots))
        try:
            monkeypatch.setenv("FEISHU_RECEIPT_HMAC_KEY", "changed")
            config["sources"][0]["target_endpoint"] = "changed"
            assert (
                await cli._config(world.db).apply(yaml.safe_dump(config)) == version + 1
            )
            await asyncio.wait_for(received.wait(), 5)
            assert source.start.await_args.args[0].target_endpoint == "changed"
            assert records == [key.encode()] and runtime.routes.key is previous
        finally:
            await cli._cancel([watcher])
            await runtime.stop_sources()
    async with cli.build_runtime(world) as (runtime, _):
        assert records == [key.encode()] * 2
        await runtime.stop_sources()


async def test_source_to_dispatch_and_cancellation(world, monkeypatch):
    config = document()
    config["sources"] = config["sources"][:1]
    config["rules"] = config["rules"][:1]
    await cli._config(world.db).apply(yaml.safe_dump(config))
    monkeypatch.setattr(cli.AdminFeishuAlertAdapter, "send_alert", AsyncMock())
    sender = AsyncMock()
    sent = asyncio.Event()

    async def send(target, message):
        assert message.raw_text == "BTC" and target.target_id == "ra"
        sent.set()
        return "receipt"

    sender.send.side_effect = send
    world.deployment.senders[SenderType.FEISHU_APP_BOT] = lambda *args: sender
    adapter = AsyncMock()

    async def start(channel, callbacks):
        await callbacks.on_message(
            cli.IncomingMessage(
                source_id="s",
                msg_uid="s:1",
                source_created_ms=cli._now(),
                msg_type=MessageType.TEXT,
                raw_text="BTC",
            )
        )

    adapter.start.side_effect = start
    world.deployment.sources[SourceType.FEISHU_CHAT] = lambda *args: adapter
    async with cli.build_runtime(world) as (runtime, snapshots):
        client = runtime.bindings.client
        service = asyncio.create_task(runtime.serve(snapshots))
        try:
            await asyncio.wait_for(sent.wait(), 8)
        finally:
            service.cancel()
            with pytest.raises(asyncio.CancelledError):
                await service
    assert client.is_closed
    adapter.stop.assert_awaited_once()
    row = await task(world)
    assert (row.status, row.downstream_msg_id) == (DeliveryStatus.SUCCESS, "receipt")



def test_runtime_file_logs_share_redacted_utf8_output(tmp_path):
    stream = io.StringIO()
    path = tmp_path / "runtime" / "logs" / "fwd.log"
    before = logging.getLogger().handlers.copy()
    restore = cli.configure_logging(
        stream, log_path=path, secrets=["unnamed-synthetic-credential"],
    )
    try:
        handler = logging.getLogger().handlers[1]
        assert isinstance(handler, cli.RotatingFileHandler)
        assert handler.maxBytes == 20 * 1024 * 1024
        assert handler.backupCount == 6
        assert handler.encoding == "utf-8"
        structlog.get_logger("fwd.daemon").info(
            "日志已写入 unnamed-synthetic-credential",
            password="another-synthetic-credential",
        )
        logging.getLogger("fwd.daemon").warning(
            "Cookie: sid=%s", "synthetic-cookie-value",
        )
    finally:
        restore()

    actual = path.read_text(encoding="utf-8")
    assert "日志已写入" in actual
    for secret in (
        "unnamed-synthetic-credential",
        "another-synthetic-credential",
        "synthetic-cookie-value",
    ):
        assert secret not in actual
    file_events = list(map(json.loads, actual.splitlines()))
    terminal_events = list(map(json.loads, stream.getvalue().splitlines()))
    for event in file_events + terminal_events:
        assert event.pop("timestamp").endswith("Z")
    assert file_events == terminal_events
    assert logging.getLogger().handlers == before
    assert handler.stream is None


def test_runtime_file_rolls_by_bytes_and_limits_oversize_records(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_MAX_LOG_BYTES", 360)
    path = tmp_path / "logs" / "fwd.log"
    stream = io.StringIO()
    restore = cli.configure_logging(stream, log_path=path)
    try:
        logger = structlog.get_logger("fwd.daemon")
        for number in range(12):
            logger.info(f"投递完成 {number} " + "测" * 52)
        logger.info("超" * 400)
    finally:
        restore()

    paths = {item.name: item for item in path.parent.iterdir()}
    assert set(paths) == {"fwd.log"} | {f"fwd.log.{index}" for index in range(1, 7)}
    assert all(0 < item.stat().st_size <= 360 for item in paths.values())
    assert "投递完成 11" in path.read_text(encoding="utf-8")
    assert "Runtime log record exceeds the file size limit" in path.read_text(encoding="utf-8")
    assert "超" * 400 in stream.getvalue()


def test_runtime_file_setup_failure_preserves_terminal_logging(tmp_path):
    blocked = tmp_path / "not-a-directory"
    blocked.write_bytes(b"unchanged")
    stream = io.StringIO()
    restore = cli.configure_logging(stream, log_path=blocked / "fwd.log")
    try:
        structlog.get_logger("fwd.daemon").info("daemon still available")
    finally:
        restore()

    events = [json.loads(line)["event"] for line in stream.getvalue().splitlines()]
    assert events == ["Cannot initialize the runtime log file", "daemon still available"]
    assert blocked.read_bytes() == b"unchanged"
