import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import aiosqlite
import pytest

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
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
    SenderType,
    SendPhase,
    SessionStatus,
    SourceChannel,
    SourceMessage,
    SourceState,
    SourceType,
    SyncEvent,
    TargetSync,
)
from fwd.ports.repositories import Repositories, RepositoryStore


def _source() -> SourceChannel:
    return SourceChannel(
        source_id="source", source_type=SourceType.FEISHU_CHAT, target_endpoint="origin",
        own_account_ids=("Bot", "bot"), last_watermark_ms=10, last_msg_at_ms=11,
    )


def _customer() -> Customer:
    return Customer(
        customer_id="tenant", customer_name="O'Brien", status=EnableStatus.ENABLED,
        created_at_ms=1, updated_at_ms=2,
    )


def _rule() -> ForwardRule:
    return ForwardRule(
        rule_id="rule", customer_id="tenant", source_id="source",
        targets=(
            ForwardTarget(target_id="Z", sender_type=SenderType.FEISHU_APP_BOT, sender_account_id="A"),
            ForwardTarget(target_id="a", sender_type=SenderType.FEISHU_WEBHOOK, sender_account_id="b"),
        ),
        speaker_whitelist=("张", "A", "a"), speaker_blacklist=("赵", "X"),
        include_keywords=("btc", "BTC", "换行\n"), exclude_keywords=("Ad", "ad"),
        allow_image=False, dispatch_mode=DispatchMode.PARALLEL,
        effective_start_time_ms=10, rule_updated_at_ms=10,
    )


def _message() -> SourceMessage:
    return SourceMessage(
        source_id="source", msg_uid="source:m", native_msg_id="m", sender_id="A", sender_name="张",
        raw_text="BTC\n'quoted'", msg_type=MessageType.MIXED,
        image_assets=(
            ImageAsset(orig_url="Z", local_path="ImageA", status="OK"),
            ImageAsset(orig_url="a", local_path="imagea", status="OK"),
        ),
        source_created_ms=20, ingested_at_ms=21, updated_at_ms=21,
    )


def _task(target: str) -> DeliveryTask:
    return DeliveryTask(
        msg_uid="source:m", rule_id="rule", target_id=target, customer_id="tenant",
        sender_type=SenderType.FEISHU_APP_BOT, dispatch_mode=DispatchMode.PARALLEL,
        idempotency_key=f"source:m:rule:{target}:0", created_at_ms=21, updated_at_ms=21,
    )


async def _seed(repo: Repositories) -> None:
    await repo.save_customer(_customer())
    await repo.save_source_config(_source())
    await repo.save_rule(_rule())
    assert await repo.insert_message(_message())


@pytest.fixture
def store(tmp_path: Path) -> RepositoryStore:
    return SQLiteRepositoryStore(tmp_path / "forwarder.db")


async def test_list_customers_includes_all_statuses_in_id_order(tmp_path: Path) -> None:
    enabled = _customer()
    disabled = replace(
        enabled, customer_id="former", customer_name="Former customer",
        status=EnableStatus.DISABLED, created_at_ms=3, updated_at_ms=4,
    )
    with TemporaryDirectory(dir=tmp_path) as directory:
        store: RepositoryStore = SQLiteRepositoryStore(Path(directory) / "forwarder.db")
        async with store.transaction() as repo:
            assert await repo.list_customers() == []
            await repo.save_customer(enabled)
            await repo.save_customer(disabled)
        async with store.transaction() as repo:
            assert await repo.list_customers() == [disabled, enabled]


def _pending_sync(task_id: int | None) -> TargetSync:
    return TargetSync(
        msg_uid="source:m", sender_type=SenderType.FEISHU_APP_BOT, target_id="Z",
        delivery_task_id=task_id, winner_rule_id="rule", winner_customer_id="tenant",
        winner_account_id="A", event=SyncEvent.EDITED, event_at_ms=40,
    )


@pytest.mark.parametrize("result", [DeliveryStatus.SUCCESS, DeliveryStatus.RETRY_WAIT])
async def test_target_sync_survives_restart_and_waits_for_send_result(
    tmp_path: Path, result: DeliveryStatus,
) -> None:
    with TemporaryDirectory(dir=tmp_path) as directory:
        path = Path(directory) / "state.db"
        store = SQLiteRepositoryStore(path)
        async with store.transaction() as repo:
            await _seed(repo)
            await repo.save_customer(replace(_customer(), customer_id="second"))
            await repo.save_rule(replace(_rule(), rule_id="other-rule", customer_id="second",
                                         targets=(replace(_rule().targets[0], sender_account_id="B"),)))
            await repo.insert_task(replace(_task("Z"), sender_account_id="A"))
            original, = await repo.tasks_for_message("source:m")
            assert original.task_id is not None
            sending = await repo.claim_task(original.task_id, now_ms=30)
            assert sending is not None
            first = _pending_sync(original.task_id)
            assert await repo.queue_target_sync(first)
            edited = replace(first, event_at_ms=50, delivery_task_id=None, winner_rule_id="other-rule",
                             winner_customer_id="second", winner_account_id="B")
            await repo.update_message(replace(_message(), source_state=SourceState.EDITED, updated_at_ms=50,
                                              raw_text="latest", image_assets=_message().image_assets[::-1]))
            assert await repo.queue_target_sync(edited)
            assert not await repo.queue_target_sync(first)
            pending, = await repo.list_target_syncs(first.msg_uid)
            assert pending == replace(edited, delivery_task_id=original.task_id, revision=2)
            assert await repo.list_ready_target_syncs(limit=10) == []
            assert not await repo.complete_target_sync(pending, delivery_task_id=None)

        reopened = SQLiteRepositoryStore(path)
        receipt = '["bubble:1","bubble/2"]' if result == DeliveryStatus.SUCCESS else None
        async with reopened.transaction() as repo:
            assert await repo.get_target_sync(first.msg_uid, first.sender_type, first.target_id) == pending
            assert await repo.list_ready_target_syncs(limit=10) == []
            assert await repo.transition_task(
                replace(sending, status=result, locked_at_ms=None, downstream_msg_id=receipt),
                expected_status=DeliveryStatus.SENDING, expected_locked_at_ms=30,
            )
        async with reopened.transaction() as repo:
            assert await repo.list_ready_target_syncs(limit=1) == [pending]
            latest = await repo.get_message(first.msg_uid)
            assert latest is not None and (latest.raw_text, latest.image_assets) == ("latest", _message().image_assets[::-1])
            history = await repo.get_task(original.task_id)
            assert history is not None
            assert (history.rule_id, history.customer_id, history.sender_account_id, history.downstream_msg_id) == (
                "rule", "tenant", "A", receipt,
            )
            assert not await repo.list_due(now_ms=60, limit=10)
            assert await repo.claim_task(original.task_id, now_ms=60) is None
            assert await repo.complete_target_sync(pending, delivery_task_id=original.task_id)
            assert not await repo.complete_target_sync(pending, delivery_task_id=None)
            completed = await repo.get_target_sync(first.msg_uid, first.sender_type, first.target_id)
            assert completed == replace(pending, pending=False)
            assert await repo.get_task(original.task_id) == history
            assert not await repo.list_ready_target_syncs(limit=10)
            if result == DeliveryStatus.RETRY_WAIT:
                assert await repo.claim_task(original.task_id, now_ms=60) is not None
    assert not list(tmp_path.iterdir())


async def test_terminal_recall_and_revision_guard_are_scoped_to_destination(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
        first = _pending_sync(None)
        other = replace(first, sender_type=SenderType.FEISHU_WEBHOOK)
        assert await repo.queue_target_sync(first)
        assert await repo.queue_target_sync(other)
        old = await repo.get_target_sync(first.msg_uid, first.sender_type, first.target_id)
        assert old is not None
        assert not await repo.queue_target_sync(first)
        assert await repo.queue_target_sync(replace(old, winner_account_id="B"))
        assert not await repo.complete_target_sync(old, delivery_task_id=None)
        recall = replace(first, event=SyncEvent.RECALLED, event_at_ms=39, winner_rule_id=None,
                         winner_customer_id=None, winner_account_id=None)
        assert await repo.queue_target_sync(recall)
        assert not await repo.queue_target_sync(replace(first, event_at_ms=60))
        assert not await repo.complete_target_sync(old, delivery_task_id=None)
        terminal, unaffected = await repo.list_ready_target_syncs(limit=10)
        assert terminal == replace(recall, revision=3)
        assert unaffected == replace(other, revision=1)
        assert await repo.complete_target_sync(terminal, delivery_task_id=None)
    async with store.transaction() as repo:
        assert not await repo.queue_target_sync(replace(recall, event_at_ms=70))
        assert not await repo.queue_target_sync(replace(first, event_at_ms=80))
        assert await repo.list_ready_target_syncs(limit=10) == [unaffected]
        assert await repo.list_target_syncs(first.msg_uid) == [replace(terminal, pending=False), unaffected]


async def test_sync_rejects_foreign_receipt_and_rolls_back(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
        assert await repo.insert_task(_task("other-target"))
        foreign, = await repo.tasks_for_message("source:m")
        assert foreign.task_id is not None
    with pytest.raises(aiosqlite.IntegrityError, match="FOREIGN KEY"):
        async with store.transaction() as repo:
            await repo.update_message(replace(_message(), raw_text="uncommitted"))
            await repo.queue_target_sync(_pending_sync(foreign.task_id))
    async with store.transaction() as repo:
        assert await repo.get_message("source:m") == _message()
        assert not await repo.list_target_syncs("source:m")
        assert await repo.queue_target_sync(_pending_sync(None))
        pending, = await repo.list_ready_target_syncs(limit=1)
    with pytest.raises(aiosqlite.IntegrityError, match="FOREIGN KEY"):
        async with store.transaction() as repo:
            await repo.complete_target_sync(pending, delivery_task_id=foreign.task_id)
    async with store.transaction() as repo:
        assert await repo.list_ready_target_syncs(limit=1) == [pending]


async def test_round_trip_and_source_edit(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
        assert not await repo.insert_message(replace(_message(), raw_text="duplicate"))
    async with store.transaction() as repo:
        assert await repo.get_customer("tenant") == _customer()
        assert await repo.get_source("source") == _source()
        assert await repo.list_sources() == [_source()]
        assert await repo.list_rules() == [_rule()]
        assert await repo.list_rules(source_id="source") == [_rule()]
        assert await repo.list_rules(source_id="other") == []
        assert await repo.find_native_message("source", "m") == _message()
        assert await repo.find_native_message("other", "m") is None
        edited = replace(
            _message(), raw_text="btc", image_assets=_message().image_assets[::-1],
            sender_name="新", source_state=SourceState.EDITED, updated_at_ms=30,
        )
        await repo.update_message(edited)
        assert await repo.get_message("source:m") == edited
        updated = replace(_rule(), allow_image=True, include_keywords=("币",))
        await repo.save_rule(updated)
        assert await repo.get_rule("rule") == updated
        customer = replace(_customer(), customer_name="新客户", status=EnableStatus.DISABLED)
        await repo.save_customer(customer)
        assert await repo.get_customer("tenant") == customer


async def test_ingestion_and_session_state_survive_config_reload(
    store: RepositoryStore, tmp_path: Path
) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
        await repo.record_ingestion("source", source_created_ms=50, ingested_at_ms=60)
        await repo.record_ingestion("source", source_created_ms=51, ingested_at_ms=59)
        await repo.record_ingestion("source", source_created_ms=49, ingested_at_ms=61)
        for source_id, account in (("source", ""), (None, "standalone")):
            await repo.record_session_change(
                source_id=source_id, account_id=account, from_status=SessionStatus.ONLINE,
                to_status=SessionStatus.RECONNECTING, offline_since_ms=70,
                reason="token=abcd", created_at_ms=70,
            )
        await repo.save_source_config(replace(_source(), active_window="changed"))
    async with store.transaction() as repo:
        assert await repo.get_source("source") == replace(
            _source(), active_window="changed", last_watermark_ms=51, last_msg_at_ms=61,
            session_status=SessionStatus.RECONNECTING, offline_since_ms=70,
        )
    async with open_database(tmp_path / "forwarder.db") as db:
        assert await db.execute_fetchall(
            "SELECT source_id, account_id, reason FROM channel_session_events ORDER BY event_id"
        ) == [("source", None, "token=****"), (None, "standalone", "token=****")]


async def test_latest_account_session_status_survives_restart(tmp_path: Path) -> None:
    primary, secondary = "sender'A", "senderB"
    online = SessionStatus.ONLINE
    reconnecting = SessionStatus.RECONNECTING
    offline = SessionStatus.OFFLINE_ALERTED

    with TemporaryDirectory(dir=tmp_path) as directory:
        path = Path(directory) / "sessions.db"
        async with SQLiteRepositoryStore(path).transaction() as repo:
            assert await repo.get_account_session_status(primary) is None
            await repo.save_source_config(_source())
            for account, source_id, previous, current, stamp in (
                (primary, None, online, reconnecting, 10),
                (primary, None, reconnecting, offline, 20),
                (primary, None, offline, online, 20),
                (primary, None, online, reconnecting, 15),
                (secondary, None, online, offline, 30),
                (primary, "source", online, offline, 40),
            ):
                await repo.record_session_change(
                    source_id=source_id, account_id=account, from_status=previous,
                    to_status=current, offline_since_ms=None if current == online else stamp,
                    reason="", created_at_ms=stamp,
                )

        async with SQLiteRepositoryStore(path).transaction() as repo:
            assert await repo.get_account_session_status(primary) == online
            assert await repo.get_account_session_status(secondary) == offline
            assert await repo.get_account_session_status("unknown") is None
    assert not list(tmp_path.iterdir())


async def test_foreign_key_failure_rolls_back_config_version_and_entire_batch(
    store: RepositoryStore,
) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
    with pytest.raises(aiosqlite.IntegrityError, match="FOREIGN KEY"):
        async with store.transaction() as repo:
            await repo.save_customer(replace(_customer(), customer_name="uncommitted"))
            await repo.save_rule(replace(_rule(), include_keywords=("uncommitted",)))
            assert await repo.increment_config_version(now_ms=30) == 1
            assert await repo.insert_message(replace(_message(), msg_uid="new"))
            assert await repo.insert_task(_task("first"))
            await repo.insert_task(replace(_task("second"), rule_id="unknown"))
    async with store.transaction() as repo:
        assert await repo.get_customer("tenant") == _customer()
        assert await repo.get_rule("rule") == _rule()
        assert await repo.config_version() == 0
        assert await repo.get_message("new") is None
        assert await repo.tasks_for_message("source:m") == []


async def test_concurrent_deduplication_and_version_increment(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        await _seed(repo)

    async def enqueue() -> tuple[bool, bool, int]:
        async with store.transaction() as repo:
            message = replace(_message(), msg_uid="source:new", native_msg_id="new")
            task = replace(_task("A"), msg_uid=message.msg_uid, idempotency_key="source:new:rule:A:0")
            return (
                await repo.insert_message(message),
                await repo.insert_task(task),
                await repo.increment_config_version(now_ms=40),
            )

    assert sorted(await asyncio.gather(enqueue(), enqueue())) == [
        (False, False, 2), (True, True, 1),
    ]
    async with store.transaction() as repo:
        existing, = await repo.tasks_for_message("source:new")
        assert not await repo.insert_task(replace(existing, status=DeliveryStatus.DEAD_LETTER))
        assert await repo.tasks_for_message("source:new") == [existing]
        assert await repo.config_version() == 2


async def test_atomic_claim_stale_boundary_and_guarded_transition(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
        await repo.insert_task(_task("A"))
        await repo.insert_task(replace(_task("B"), status=DeliveryStatus.RETRY_WAIT, next_retry_at_ms=60))
        pending, retry = await repo.tasks_for_message("source:m")
        assert pending.task_id is not None and retry.task_id is not None
        assert await repo.list_due(now_ms=59, limit=10) == [pending]
        assert await repo.list_due(now_ms=60, limit=10) == [pending, retry]
        assert await repo.list_due(now_ms=60, limit=1) == [pending]
        assert await repo.claim_task(retry.task_id, now_ms=59) is None
        assert await repo.claim_task(retry.task_id, now_ms=60) is not None

    async def claim(task_id: int) -> DeliveryTask | None:
        async with store.transaction() as repo:
            return await repo.claim_task(task_id, now_ms=70)

    results = await asyncio.gather(claim(pending.task_id), claim(pending.task_id))
    assert results.count(None) == 1
    winner, = [result for result in results if result is not None]
    assert winner.claim_token and winner.send_phase == SendPhase.CLAIMED
    assert winner == replace(pending, status=DeliveryStatus.SENDING, locked_at_ms=70, updated_at_ms=70,
                             send_phase=SendPhase.CLAIMED, claim_token=winner.claim_token)
    async with store.transaction() as repo:
        assert await repo.list_stale_claims(locked_at_or_before_ms=59, limit=10) == []
        stale = await repo.list_stale_claims(locked_at_or_before_ms=70, limit=10)
        assert [row.task_id for row in stale] == [retry.task_id, pending.task_id]
        assert await repo.list_stale_claims(locked_at_or_before_ms=70, limit=1) == stale[:1]
        done = replace(winner, status=DeliveryStatus.SUCCESS, downstream_msg_id="receipt",
                       delivered_at_ms=75, updated_at_ms=75, locked_at_ms=None)
        assert not await repo.transition_task(done, expected_status=DeliveryStatus.SENDING, expected_locked_at_ms=69)
        assert not await repo.transition_task(done, expected_status=DeliveryStatus.PENDING, expected_locked_at_ms=70)
        assert await repo.transition_task(done, expected_status=DeliveryStatus.SENDING, expected_locked_at_ms=70)
        assert await repo.get_task(pending.task_id) == replace(done, send_phase=None, claim_token=None)
        assert await repo.claim_task(pending.task_id, now_ms=80) is None


async def test_scoped_cancel_and_dead_letters(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
        await repo.save_customer(replace(_customer(), customer_id="other"))
        await repo.save_rule(replace(_rule(), rule_id="second"))
        await repo.save_rule(replace(_rule(), rule_id="third", customer_id="other"))
        for status in DeliveryStatus:
            await repo.insert_task(replace(_task(status.value), status=status))
        await repo.insert_task(replace(_task("next"), rule_id="second"))
        await repo.insert_task(replace(_task("other"), rule_id="third", customer_id="other"))
        await repo.insert_task(replace(_task("other-dlq"), customer_id="other", rule_id="third",
                                       status=DeliveryStatus.DEAD_LETTER))
        assert await repo.cancel_backlog("rule", "rule", reason="token=abcd", now_ms=100) == 2
        assert await repo.cancel_backlog("customer", "tenant", reason="purge", now_ms=100) == 1
        saved = {row.target_id: row for row in await repo.tasks_for_message("source:m")}
        for status in DeliveryStatus:
            if status in (DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT):
                assert saved[status.value].status == DeliveryStatus.CANCELLED
                assert saved[status.value].error_reason == "token=****"
            else:
                assert saved[status.value].status == status
        assert saved["other"].status == DeliveryStatus.PENDING
        assert await repo.list_dead_letters(customer_id="tenant") == [saved["DEAD_LETTER"]]
        assert await repo.list_dead_letters(limit=1) == [saved["other-dlq"]]


async def test_meta_and_alert_acknowledgement(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        assert not await repo.is_globally_paused()
        await repo.set_globally_paused(True, now_ms=40)
        await repo.append_alert(redacted_text="first", created_at_ms=40)
        await repo.append_alert(redacted_text="second", created_at_ms=41)
        snapshot = await repo.list_pending_alerts()
        assert [(row.redacted_text, row.created_at_ms) for row in snapshot] == [
            ("first", 40), ("second", 41)
        ]
    async with store.transaction() as repo:
        assert await repo.is_globally_paused()
        await repo.set_globally_paused(False, now_ms=50)
        await repo.append_alert(redacted_text="third", created_at_ms=51)
        await repo.acknowledge_alerts([])
        await repo.acknowledge_alerts([row.alert_id for row in snapshot])
    async with store.transaction() as repo:
        assert not await repo.is_globally_paused()
        assert [row.redacted_text for row in await repo.list_pending_alerts()] == ["third"]


async def test_reclaimed_task_rejects_previous_worker(store: RepositoryStore) -> None:
    async with store.transaction() as repo:
        await _seed(repo)
        await repo.insert_task(_task("A"))
        pending, = await repo.tasks_for_message("source:m")
        assert pending.task_id is not None
        old = await repo.claim_task(pending.task_id, now_ms=100)
        assert old is not None
        assert await repo.transition_task(
            replace(old, status=DeliveryStatus.RETRY_WAIT, retry_count=1, next_retry_at_ms=200,
                    locked_at_ms=None, updated_at_ms=180),
            expected_status=DeliveryStatus.SENDING, expected_locked_at_ms=100,
        )
    async with store.transaction() as repo:
        current = await repo.claim_task(pending.task_id, now_ms=200)
        assert current is not None and current.retry_count == 1
        assert not await repo.transition_task(
            replace(old, status=DeliveryStatus.SUCCESS, locked_at_ms=None),
            expected_status=DeliveryStatus.SENDING, expected_locked_at_ms=100,
        )
        assert await repo.get_task(pending.task_id) == current


async def test_session_event_and_state_roll_back_together(
    store: RepositoryStore, tmp_path: Path
) -> None:
    async with store.transaction() as repo:
        await repo.save_source_config(_source())
    with pytest.raises(RuntimeError, match="cancel update"):
        async with store.transaction() as repo:
            await repo.record_session_change(
                source_id="source", account_id="", from_status=SessionStatus.ONLINE,
                to_status=SessionStatus.OFFLINE_ALERTED, offline_since_ms=100,
                reason="disconnected", created_at_ms=110,
            )
            raise RuntimeError("cancel update")
    async with store.transaction() as repo:
        assert await repo.get_source("source") == _source()
    async with open_database(tmp_path / "forwarder.db") as db:
        assert await db.execute_fetchall("SELECT COUNT(*) FROM channel_session_events") == [(0,)]
