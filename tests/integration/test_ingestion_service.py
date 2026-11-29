import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.application.ingestion_service import IngestionService
from fwd.domain.models import (
    Customer,
    DeliveryStatus,
    DispatchMode,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    ImageAsset,
    MessageType,
    SenderType,
    SourceChannel,
    SourceType,
)
from fwd.ports.repositories import RepositoryStore
from fwd.ports.source_adapter import IncomingMessage


@pytest.fixture
def db_path(tmp_path: Path) -> Iterator[Path]:
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Path(directory) / "ingestion.db"
    assert not list(tmp_path.iterdir())


@pytest.fixture
def store(db_path: Path) -> RepositoryStore:
    return SQLiteRepositoryStore(db_path)


@pytest.fixture
def skipped() -> list[str]:
    return []


@pytest.fixture
def ingestion(store: RepositoryStore, skipped: list[str]) -> IngestionService:
    return IngestionService(store, clock_ms=lambda: 1000, record_skip=skipped.append)


def target(name: str, sender_type: SenderType = SenderType.FEISHU_APP_BOT) -> ForwardTarget:
    return ForwardTarget(target_id=name, sender_type=sender_type, sender_account_id="bot")


def rule(name: str, *targets: ForwardTarget) -> ForwardRule:
    return ForwardRule(
        rule_id=name, customer_id="active", source_id="source", targets=targets,
        dispatch_mode=DispatchMode.PARALLEL, effective_start_time_ms=100, rule_updated_at_ms=100,
    )


SOURCE = SourceChannel(
    source_id="source", source_type=SourceType.FEISHU_CHAT, target_endpoint="origin",
    own_account_ids=("self",),
)
EVENT = IncomingMessage(
    source_id="source", native_msg_id="m", msg_uid="source:m",
    msg_type=MessageType.TEXT, source_created_ms=100, raw_text="BTC", sender_id="alice",
)
IMAGES = (
    ImageAsset(orig_url="first", local_path="image1", status="OK"),
    ImageAsset(orig_url="second", local_path="image2", status="OK"),
)


async def setup_config(store: RepositoryStore, *rules: ForwardRule, source: SourceChannel = SOURCE) -> None:
    async with store.transaction() as repo:
        for identifier in ("active", "other", "disabled"):
            await repo.save_customer(Customer(
                customer_id=identifier, customer_name=identifier, created_at_ms=10, updated_at_ms=10,
                status=EnableStatus.DISABLED if identifier == "disabled" else EnableStatus.ENABLED,
            ))
        await repo.save_source_config(source)
        for record in rules:
            await repo.save_rule(record)


async def test_per_rule_inclusive_watermark_and_enabled_scopes(
    store: RepositoryStore, ingestion: IngestionService,
) -> None:
    first = rule("first", target("A"))
    await setup_config(
        store, first, replace(rule("later", target("B")), effective_start_time_ms=120),
        replace(rule("off", target("C")), status=EnableStatus.DISABLED),
        replace(rule("tenant-off", target("D")), customer_id="disabled"),
    )
    for stamp in (99, 100, 120):
        await ingestion.on_message(replace(EVENT, msg_uid=str(stamp), source_created_ms=stamp))
    async with store.transaction() as repo:
        assert await repo.get_message("99") is None
        assert [task.rule_id for task in await repo.tasks_for_message("100")] == ["first"]
        assert {task.rule_id for task in await repo.tasks_for_message("120")} == {"first", "later"}
        await repo.save_source_config(replace(SOURCE, status=EnableStatus.DISABLED))
    await ingestion.on_message(replace(EVENT, msg_uid="off", source_created_ms=140))
    async with store.transaction() as repo:
        assert await repo.get_message("off") is None
        source = await repo.get_source("source")
        assert source is not None
        assert (source.last_watermark_ms, source.last_msg_at_ms) == (120, 1000)


async def test_self_ignored_and_filter_misses_kept_for_edits(
    store: RepositoryStore, ingestion: IngestionService,
) -> None:
    await setup_config(store, replace(rule("filter", target("T")), speaker_whitelist=("alice",),
                                      include_keywords=("BTC",), exclude_keywords=("ad",)))
    for uid, speaker, text in (
        ("own", "self", "BTC"), ("blocked", "bob", "BTC"),
        ("case", "alice", "btc"), ("hit", "alice", "BTC ad"),
    ):
        await ingestion.on_message(replace(EVENT, msg_uid=uid, native_msg_id=uid, sender_id=speaker, raw_text=text))
    async with store.transaction() as repo:
        assert await repo.get_message("own") is None
        for uid in ("blocked", "case"):
            assert await repo.find_native_message("source", uid) is not None
            assert not await repo.tasks_for_message(uid)
        assert len(await repo.tasks_for_message("hit")) == 1


@pytest.mark.parametrize(("incoming", "kind", "text"), [
    (replace(EVENT, raw_text="  hi\n\n! "), MessageType.TEXT, "  hi\n\n! "),
    (replace(EVENT, msg_type=MessageType.LINK, raw_text="https://example.org/a"),
     MessageType.LINK, "https://example.org/a"),
    (replace(EVENT, msg_type="QUOTE", quoted_text="old"), MessageType.QUOTE_DOWNGRADED,
     "【引用消息】old\n\nBTC"),
    (replace(EVENT, msg_type="QUOTE"), MessageType.QUOTE_DOWNGRADED, "【引用消息】[原消息为非文本内容]\n\nBTC"),
    (replace(EVENT, msg_type="CARD", card_title="Title", card_summary="Summary", card_link="url"),
     MessageType.CARD_DOWNGRADED, "【Title】\nSummary\n原文链接：url"),
    (replace(EVENT, msg_type="CARD", card_summary="Summary"), MessageType.CARD_DOWNGRADED, "Summary"),
])
async def test_normalized_content_persisted_before_filtering(
    store: RepositoryStore, ingestion: IngestionService, incoming: IncomingMessage,
    kind: MessageType, text: str,
) -> None:
    await setup_config(store, replace(rule("match", target("A")), include_keywords=(text,)))
    await ingestion.on_message(incoming)
    async with store.transaction() as repo:
        message = await repo.find_native_message("source", "m")
        assert message is not None
        assert (message.raw_text, message.msg_type, message.sender_id) == (text, kind, "alice")
        task, = await repo.tasks_for_message(message.msg_uid)
        assert (task.status, task.idempotency_key) == (DeliveryStatus.PENDING, "source:m:match:A:0")


async def test_attachment_and_empty_card_skip_with_static_reasons(
    store: RepositoryStore, ingestion: IngestionService, skipped: list[str],
) -> None:
    await setup_config(store, rule("all", target("A")))
    for kind in ("FILE", "CARD"):
        await ingestion.on_message(replace(EVENT, msg_type=kind, msg_uid=kind, raw_text="token=private"))
    assert skipped == ["attachment_skipped", "empty_card_skipped"]
    async with store.transaction() as repo:
        for uid in ("FILE", "CARD"):
            assert await repo.get_message(uid) is None
            assert not await repo.tasks_for_message(uid)


@pytest.mark.parametrize(("kind", "images", "text", "winner"), [
    (MessageType.MIXED, IMAGES, "BTC", "b-keep"),
    (MessageType.IMAGE, IMAGES, "", "b-keep"),
    (MessageType.TEXT, (), "BTC", "a-strip"),
])
async def test_winner_by_actual_image_retention_then_id_for_each_destination(
    store: RepositoryStore, ingestion: IngestionService, kind: MessageType,
    images: tuple[ImageAsset, ...], text: str, winner: str,
) -> None:
    shared = target("same")
    webhook = target("same", SenderType.FEISHU_WEBHOOK)
    strip = replace(rule("a-strip", shared, target("text-only")), allow_image=False)
    keep = replace(rule("b-keep", replace(shared, sender_account_id="account-B")),
                   include_keywords=("BTC",), customer_id="other", dispatch_mode=DispatchMode.SERIAL_SAFE)
    tie = replace(rule("c-keep", shared, webhook), include_keywords=("BTC",))
    await setup_config(store, tie, keep, strip)
    await ingestion.on_message(replace(EVENT, msg_type=kind, image_assets=images, raw_text=text))
    async with store.transaction() as repo:
        saved = await repo.get_message(EVENT.msg_uid)
        assert saved is not None and (saved.msg_type, saved.image_assets) == (kind, images)
        tasks = await repo.tasks_for_message(EVENT.msg_uid)
        by_destination = {(row.sender_type, row.target_id): row for row in tasks}
        assert len(tasks) == len(by_destination) == (2 if kind == MessageType.IMAGE else 3)
        selected = by_destination[SenderType.FEISHU_APP_BOT, "same"]
        assert selected.rule_id == winner
        winning_rule = keep if winner == keep.rule_id else strip
        assert selected.customer_id == winning_rule.customer_id
        assert selected.dispatch_mode == winning_rule.dispatch_mode
        assert selected.sender_account_id == winning_rule.targets[0].sender_account_id
        assert by_destination[SenderType.FEISHU_WEBHOOK, "same"].rule_id == "c-keep"
        if kind != MessageType.IMAGE:
            assert by_destination[SenderType.FEISHU_APP_BOT, "text-only"].rule_id == "a-strip"


async def test_no_native_id_same_content_and_time_are_distinct(
    store: RepositoryStore, ingestion: IngestionService,
) -> None:
    await setup_config(store, rule("all", target("A")), source=replace(SOURCE, source_type=SourceType.NICHE_WEB_API))
    for uid in ("source:seq:1", "source:seq:2", "source:seq:1"):
        await ingestion.on_message(replace(EVENT, msg_uid=uid, raw_text="注意回撤", native_msg_id=None))
    async with store.transaction() as repo:
        tasks = await repo.list_due(now_ms=1000, limit=10)
        assert [row.msg_uid for row in tasks] == ["source:seq:1", "source:seq:2"]


async def test_concurrent_duplicate_and_later_backfill_preserve_first_dispatch(
    store: RepositoryStore, ingestion: IngestionService,
) -> None:
    await setup_config(store, rule("first", target("A"), target("B")))
    await asyncio.gather(ingestion.on_message(EVENT), ingestion.on_message(EVENT))
    async with store.transaction() as repo:
        original = await repo.tasks_for_message(EVENT.msg_uid)
        assert len(original) == 2
        await repo.save_rule(rule("a-new", target("A"), target("C")))
    await ingestion.on_message(replace(EVENT, raw_text="stale replay"))
    async with store.transaction() as repo:
        assert await repo.tasks_for_message(EVENT.msg_uid) == original
        message = await repo.get_message(EVENT.msg_uid)
        assert message is not None and message.raw_text == EVENT.raw_text


async def test_fanout_failure_rolls_back_message_watermark_and_tasks_then_retries(
    store: RepositoryStore, ingestion: IngestionService, db_path: Path,
) -> None:
    await setup_config(store, rule("first", target("A"), target("B")))
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON delivery_tasks
            WHEN NEW.target_id='B' BEGIN SELECT RAISE(ABORT, 'second task failed'); END""")
        connection.commit()
    with pytest.raises(sqlite3.IntegrityError, match="second task failed"):
        await ingestion.on_message(EVENT)
    async with store.transaction() as repo:
        assert await repo.get_message(EVENT.msg_uid) is None
        assert not await repo.tasks_for_message(EVENT.msg_uid)
        source = await repo.get_source("source")
        assert source is not None and (source.last_watermark_ms, source.last_msg_at_ms) == (0, 0)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("DROP TRIGGER fail_second")
        connection.commit()
    await ingestion.on_message(EVENT)
    async with store.transaction() as repo:
        assert len(await repo.tasks_for_message(EVENT.msg_uid)) == 2
