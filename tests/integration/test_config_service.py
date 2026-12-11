import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import aclosing, closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
import yaml

from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.application.config_service import ConfigError, ConfigService
from fwd.domain.models import (
    DeliveryStatus,
    DeliveryTask,
    DispatchMode,
    EnableStatus,
    MessageType,
    SenderType,
    SessionStatus,
    SourceMessage,
)


@pytest.fixture
def db_path(tmp_path: Path) -> Iterator[Path]:
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Path(directory) / "forwarder.db"
    assert not list(tmp_path.iterdir())


def configuration() -> dict[str, list[dict[str, Any]]]:
    return {
        "customers": [
            {"customer_id": key, "customer_name": key, "status": "ENABLED"}
            for key in ("tenant", "other", "orphan")
        ],
        "sources": [
            {"source_id": key, "source_type": "FEISHU_CHAT", "target_endpoint": endpoint}
            for key, endpoint in (("one", "A"), ("two", "B"))
        ],
        "rules": [
            {"rule_id": key, "customer_id": customer, "source_id": source,
             "dispatch_mode": "PARALLEL", "include_keywords": ["BTC"],
             "targets": [{"target_id": target, "sender_type": "FEISHU_APP_BOT",
                          "sender_account_id": "bot"}]}
            for key, customer, source, target in (
                ("first", "tenant", "one", "B"), ("second", "other", "two", "C")
            )
        ],
    }


def service(path: Path, now: int = 100) -> ConfigService:
    return ConfigService(SQLiteRepositoryStore(path), yaml.safe_load, clock_ms=lambda: now)


async def enqueue(path: Path, rule_id: str, statuses: tuple[DeliveryStatus, ...]) -> None:
    async with SQLiteRepositoryStore(path).transaction() as repo:
        rule = await repo.get_rule(rule_id)
        assert rule is not None
        message = SourceMessage(
            source_id=rule.source_id, msg_uid=rule_id, msg_type=MessageType.TEXT,
            raw_text="BTC", source_created_ms=100, ingested_at_ms=100, updated_at_ms=100,
        )
        await repo.insert_message(message)
        for status in statuses:
            assert await repo.insert_task(DeliveryTask(
                msg_uid=rule_id, customer_id=rule.customer_id, rule_id=rule_id, target_id="B",
                sender_type=SenderType.FEISHU_APP_BOT, dispatch_mode=DispatchMode.PARALLEL,
                status=status, idempotency_key=f"{rule_id}:{status}", created_at_ms=100,
                updated_at_ms=100,
            ))


async def test_webhook_only_image_default_and_explicit_validation(db_path: Path) -> None:
    config = configuration()
    first = config["rules"][0]
    first["targets"][0]["sender_type"] = "FEISHU_WEBHOOK"
    cfg = service(db_path)
    assert await cfg.apply(yaml.safe_dump(config)) == 1
    store = SQLiteRepositoryStore(db_path)
    async with store.transaction() as repo:
        assert (await repo.get_rule("first")).allow_image is False
        assert (await repo.get_rule("second")).allow_image is True

    first["allow_image"] = True
    with pytest.raises(ConfigError, match=r"rules\[0\]\.allow_image.*FEISHU_WEBHOOK"):
        await cfg.apply(yaml.safe_dump(config))
    async with store.transaction() as repo:
        assert await repo.config_version() == 1
        assert (await repo.get_rule("first")).allow_image is False

    first["allow_image"] = False
    assert await cfg.apply(yaml.safe_dump(config)) == 2
    first["allow_image"] = True
    first["targets"].append({"target_id": "bot", "sender_type": "FEISHU_APP_BOT", "sender_account_id": "bot"})
    assert await cfg.apply(yaml.safe_dump(config)) == 3
    async with store.transaction() as repo:
        assert (await repo.get_rule("first")).allow_image is True


async def test_valid_yaml_preserves_runtime_state_and_advances_only_edited_rule_time(
    db_path: Path,
) -> None:
    config = configuration()
    assert await service(db_path).apply(yaml.safe_dump(config)) == 1
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        await repo.record_ingestion("one", source_created_ms=70, ingested_at_ms=80)
        await repo.record_session_change(
            source_id="one", account_id="", from_status=SessionStatus.ONLINE,
            to_status=SessionStatus.RECONNECTING, offline_since_ms=90, reason="", created_at_ms=90,
        )
    config["rules"][0].update(allow_image=False, include_keywords=["BTC", "btc"])
    await service(db_path, 200).apply(yaml.safe_dump(config))
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        source = await repo.get_source("one")
        assert source is not None and source.session_status == SessionStatus.RECONNECTING
        assert (source.last_watermark_ms, source.last_msg_at_ms, source.offline_since_ms) == (70, 80, 90)
        first, second = await repo.list_rules()
        assert first.include_keywords == ("BTC", "btc") and first.allow_image is False
        assert (first.rule_updated_at_ms, first.effective_start_time_ms) == (200, 100)
        assert (second.rule_updated_at_ms, second.effective_start_time_ms) == (100, 100)


@pytest.mark.parametrize(("case", "expected"), [
    ("syntax", "YAML"), ("missing_section", "mapping"), ("bad_section", "list"),
    ("unknown_field", "field"), ("wrong_type", "bool"), ("enum", "enum"),
    ("wrong_list", "list"), ("duplicate_id", "duplicate ID"), ("runtime", "runtime"),
    ("missing_target_field", "required"), ("missing_customer", "unknown"),
    ("missing_source", "unknown"), ("disabled_customer", "disabled"), ("omitted_source", "disabled"),
    ("keyword", "BTC"), ("speaker", "Alice"), ("self_cycle", "A -> A"),
    ("cycle", "A -> B -> A"),
])
async def test_invalid_apply_preserves_committed_snapshot_and_queue(
    db_path: Path, case: str, expected: str,
) -> None:
    config = configuration()
    svc = service(db_path)
    await svc.apply(yaml.safe_dump(config))
    await enqueue(db_path, "first", (DeliveryStatus.PENDING,))
    async with aclosing(svc.watch()) as watcher:
        before = await anext(watcher)
    config["customers"][0]["customer_name"] = "must roll back"
    first, second = config["rules"]
    match case:
        case "missing_section":
            del config["sources"]
        case "bad_section":
            config["sources"] = {}
        case "unknown_field":
            first["allow_images"] = False
        case "wrong_type":
            first["allow_image"] = 1
        case "enum":
            first["dispatch_mode"] = "fast"
        case "wrong_list":
            first["include_keywords"] = "BTC"
        case "duplicate_id":
            config["rules"].append(first.copy())
        case "runtime":
            first["effective_start_time_ms"] = 0
        case "missing_target_field":
            del first["targets"][0]["target_id"]
        case "missing_customer":
            first["customer_id"] = "absent"
        case "missing_source":
            first["source_id"] = "absent"
        case "disabled_customer":
            config["customers"][0]["status"] = "DISABLED"
        case "omitted_source":
            del config["sources"][0]
        case "keyword":
            first["exclude_keywords"] = ["BTC"]
        case "speaker":
            first.update(speaker_whitelist=["Alice"], speaker_blacklist=["Alice"])
        case "self_cycle":
            first["targets"][0]["target_id"] = "A"
        case "cycle":
            second["targets"][0]["target_id"] = "A"
    with pytest.raises(ConfigError, match=expected):
        await svc.apply("rules: [" if case == "syntax" else yaml.safe_dump(config))
    async with aclosing(svc.watch()) as watcher:
        assert await anext(watcher) == before
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        task, = await repo.tasks_for_message("first")
        assert task.status == DeliveryStatus.PENDING


async def test_disabled_edges_included_in_cycles(db_path: Path) -> None:
    config = configuration()
    config["rules"][1]["targets"][0]["target_id"] = "A"
    config["rules"][1]["status"] = "DISABLED"
    with pytest.raises(ConfigError, match=r"A -> B -> A"):
        await service(db_path).apply(yaml.safe_dump(config))


@pytest.mark.parametrize(
    ("source_id", "target_id", "blocked"),
    [
        ("1000000000000000001", "1000000000000000002", False),
        ("1000000000000000001", "1000000000000000001", True),
        ("1000000000000000001", "missing-target-binding", True),
        ("missing-source-binding", "1000000000000000002", True),
    ],
)
async def test_route_uses_ids_before_normalized_group_names(db_path, source_id, target_id, blocked):
    data = configuration()
    data["rules"] = data["rules"][:1]
    data["sources"][0].update(target_endpoint=source_id, source_name="  ＳＡＬＥＳ　 群 ")
    data["rules"][0]["targets"][0].update(target_id=target_id, target_name="sales 群")
    config = service(db_path)
    snapshot = yaml.safe_dump(data, allow_unicode=True)
    if blocked:
        with pytest.raises(ConfigError, match="源群与目标群不能是同一个群聊"):
            await config.apply(snapshot)
    else:
        assert await config.apply(snapshot) == 1


async def test_omissions_soft_disable_even_customers_without_rules(db_path: Path) -> None:
    config = configuration()
    await service(db_path).apply(yaml.safe_dump(config))
    await enqueue(db_path, "first", (DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT,
                                     DeliveryStatus.SENDING, DeliveryStatus.SUCCESS))
    await enqueue(db_path, "second", (DeliveryStatus.PENDING,))
    config["customers"] = [config["customers"][1]]
    config["sources"] = config["sources"][1:]
    config["rules"] = config["rules"][1:]
    assert await service(db_path, 200).apply(yaml.safe_dump(config)) == 2
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        assert {row.customer_id: row.status for row in await repo.list_customers()} == {
            "tenant": EnableStatus.DISABLED, "orphan": EnableStatus.DISABLED, "other": EnableStatus.ENABLED,
        }
        assert [row.status for row in await repo.list_sources()] == [EnableStatus.DISABLED, EnableStatus.ENABLED]
        assert [row.status for row in await repo.list_rules()] == [EnableStatus.DISABLED, EnableStatus.ENABLED]
        assert [t.status for t in await repo.tasks_for_message("first")] == [
            DeliveryStatus.CANCELLED, DeliveryStatus.CANCELLED, DeliveryStatus.SENDING, DeliveryStatus.SUCCESS,
        ]
        other, = await repo.tasks_for_message("second")
        assert other.status == DeliveryStatus.PENDING


@pytest.mark.parametrize("scope", ["customer", "source", "rule"])
async def test_reactivation_cancels_backlog_and_resets_scoped_watermarks(db_path: Path, scope: str) -> None:
    config = configuration()
    disabled = deepcopy(config)
    disabled["rules"][0]["status"] = "DISABLED"
    if scope != "rule":
        disabled[scope + "s"][0]["status"] = "DISABLED"
    if scope != "rule":
        config["rules"][0]["status"] = "DISABLED"
    await service(db_path).apply(yaml.safe_dump(disabled))
    await enqueue(db_path, "first", (DeliveryStatus.RETRY_WAIT, DeliveryStatus.PENDING))
    await enqueue(db_path, "second", (DeliveryStatus.PENDING,))
    assert await service(db_path, 500).apply(yaml.safe_dump(config)) == 2
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        first, second = await repo.list_rules()
        assert (first.effective_start_time_ms, first.rule_updated_at_ms) == (500, 500)
        assert second.effective_start_time_ms == 100
        assert all(t.status == DeliveryStatus.CANCELLED for t in await repo.tasks_for_message("first"))
        other, = await repo.tasks_for_message("second")
        assert other.status == DeliveryStatus.PENDING


@pytest.mark.parametrize("omit", [True, False])
async def test_disabling_one_rule_preserves_sibling_queue(db_path: Path, omit: bool) -> None:
    config = configuration()
    first, second = config["rules"]
    second["customer_id"] = first["customer_id"]
    await service(db_path).apply(yaml.safe_dump(config))
    await enqueue(db_path, "first", (DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT))
    await enqueue(db_path, "second", (DeliveryStatus.PENDING,))
    if omit:
        config["rules"] = [second]
    else:
        first["status"] = "DISABLED"
    assert await service(db_path, 200).apply(yaml.safe_dump(config)) == 2
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        disabled, enabled = await repo.list_rules()
        assert disabled.status == EnableStatus.DISABLED and enabled.status == EnableStatus.ENABLED
        assert [task.status for task in await repo.tasks_for_message("first")] == [
            DeliveryStatus.CANCELLED, DeliveryStatus.CANCELLED,
        ]
        sibling, = await repo.tasks_for_message("second")
        assert sibling.status == DeliveryStatus.PENDING


@pytest.mark.parametrize("scope", ["customer", "rule"])
async def test_purge_is_scoped_and_atomic(db_path: Path, scope: str) -> None:
    config = configuration()
    sibling = deepcopy(config["rules"][0])
    sibling["rule_id"] = "sibling"
    config["rules"].append(sibling)
    await service(db_path).apply(yaml.safe_dump(config))
    for rule in ("first", "second", "sibling"):
        await enqueue(db_path, rule, (DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT))
    svc = service(db_path, 400)
    for bad in ({}, {"customer_id": "tenant", "rule_id": "first"}, {"customer_id": "absent"}, {"rule_id": "absent"}):
        with pytest.raises(ConfigError):
            await svc.purge(**bad)
    affected = {"first", "sibling"} if scope == "customer" else {"first"}
    selected = {"customer_id": "tenant"} if scope == "customer" else {"rule_id": "first"}
    assert await svc.purge(**selected) == 2 * len(affected)
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        assert await repo.config_version() == 2
        for row in await repo.list_rules():
            tasks = await repo.tasks_for_message(row.rule_id)
            if row.rule_id in affected:
                assert row.effective_start_time_ms == 400
                assert all(t.status == DeliveryStatus.CANCELLED and t.error_reason == "MANUAL_PURGE" for t in tasks)
            else:
                assert row.effective_start_time_ms == 100
                assert [t.status for t in tasks] == [DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT]


async def test_failure_at_version_increment_rolls_back_writes_and_cancellations(db_path: Path) -> None:
    svc = service(db_path)
    await svc.apply(yaml.safe_dump(configuration()))
    await enqueue(db_path, "first", (DeliveryStatus.PENDING,))
    async with aclosing(svc.watch()) as watcher:
        before = await anext(watcher)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("""CREATE TRIGGER fail_version BEFORE UPDATE ON system_meta
            WHEN NEW.key='config_version' BEGIN SELECT RAISE(ABORT, 'version failure'); END""")
        connection.commit()
    with pytest.raises(sqlite3.IntegrityError, match="version failure"):
        await svc.apply("customers: []\nsources: []\nrules: []")
    with pytest.raises(sqlite3.IntegrityError, match="version failure"):
        await service(db_path, 500).purge(rule_id="first")
    async with aclosing(svc.watch()) as watcher:
        assert await anext(watcher) == before
    async with SQLiteRepositoryStore(db_path).transaction() as repo:
        task, = await repo.tasks_for_message("first")
        assert task.status == DeliveryStatus.PENDING


async def test_watch_reloads_committed_changes_and_cancels_cleanly(db_path: Path) -> None:
    reader = service(db_path)
    updates = asyncio.Queue()

    async def consume() -> None:
        async with aclosing(reader.watch(poll_interval=0.01)) as watcher:
            async for snapshot in watcher:
                await updates.put(snapshot)

    consumer = asyncio.create_task(consume())
    try:
        initial = await asyncio.wait_for(updates.get(), timeout=3)
        assert initial.version == 0 and initial.rules == ()
        writer = service(db_path)
        await writer.apply(yaml.safe_dump(configuration()))
        applied = await asyncio.wait_for(updates.get(), timeout=3)
        assert applied.version == 1 and len(applied.rules) == 2
        await service(db_path, 600).purge(rule_id="first")
        purged = await asyncio.wait_for(updates.get(), timeout=3)
        assert purged.version == 2 and purged.rules[0].effective_start_time_ms == 600
    finally:
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
    assert await service(db_path).purge(rule_id="first") == 0
