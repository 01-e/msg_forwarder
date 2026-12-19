import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import pytest
from test_dispatcher import failed_event

from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.application.alert_service import AlertCategory, AlertService
from fwd.application.dispatcher import _authorized_message
from fwd.application.ingestion_service import IngestionService
from fwd.application.mutation_service import MutationService
from fwd.domain.models import (
    Customer,
    DeliveryStatus,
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
    SourceState,
    SourceType,
    SyncEvent,
)
from fwd.ports.sender_adapter import MutationOutcomeUnknown, MutationRejected
from fwd.ports.source_adapter import EditedMessage, IncomingMessage

TARGET = ForwardTarget(target_id="room", sender_type=SenderType.FEISHU_APP_BOT, sender_account_id="A")
RULE = ForwardRule(
    rule_id="original",
    customer_id="customer",
    source_id="feed",
    targets=(TARGET,),
    effective_start_time_ms=1,
    rule_updated_at_ms=1,
    dispatch_mode=DispatchMode.PARALLEL,
    include_keywords=("hit",),
)
INCOMING = IncomingMessage(
    source_id="feed",
    native_msg_id="native",
    msg_uid="uid",
    sender_id="alice",
    msg_type=MessageType.TEXT,
    raw_text="hit",
    source_created_ms=10,
)
EDIT = EditedMessage(
    source_id="feed",
    native_msg_id="native",
    sender_id="alice",
    sender_name="Alice",
    updated_at_ms=20,
    msg_type=MessageType.TEXT,
    raw_text="hit again",
    image_assets=(),
)
RECEIPT = 'opaque:[bubble|1,"2"]'
IMAGES = tuple(ImageAsset(orig_url=name, local_path=name, status="OK") for name in ("2", "1"))


class Sender:
    def __init__(self) -> None:
        self.capabilities = SenderCapabilities(
            supports_single_bubble_mixed=True,
            supports_image_upload=True,
            supports_recall=True,
            supports_inline_edit=True,
        )
        self.calls: list[tuple[str, ForwardTarget, str]] = []
        self.payloads: dict[str, SourceMessage] = {}
        self.edit_error: Exception | None = None
        self.recall_error: BaseException | None = None
        self.visible: SourceMessage | None = None
        self.edits = 0
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()
        self.recalling = asyncio.Event()
        self.finish_recall = asyncio.Event()
        self.finish_recall.set()

    async def send(self, target: ForwardTarget, message: SourceMessage) -> str:
        pytest.fail("Mutation must queue deliveries and keep customer channels silent")

    async def edit(self, target: ForwardTarget, downstream_msg_id: str, message: SourceMessage) -> None:
        self.calls.append(("edit", target, downstream_msg_id))
        self.entered.set()
        await self.resume.wait()
        if self.edit_error:
            raise self.edit_error
        self.payloads[target.target_id] = message
        if self.visible != message:
            self.edits += 1
            self.visible = message

    async def recall(self, target: ForwardTarget, downstream_msg_id: str) -> None:
        self.calls.append(("recall", target, downstream_msg_id))
        self.recalling.set()
        await self.finish_recall.wait()
        if self.recall_error:
            raise self.recall_error
        self.visible = None


class Scenario:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.now = 1_800_000_000_000
        self.sender = Sender()
        self.alerts: list[str] = []
        self.restart()

    def restart(self) -> None:
        self.store = SQLiteRepositoryStore(self.path)
        fallback = AsyncMock()
        fallback.send_alert.side_effect = OSError("backup offline")
        self.service = MutationService(
            self.store, resolve_sender=lambda target: self.sender, clock_ms=lambda: self.now,
            alerts=AlertService(self.store, primary=self, fallback=fallback),
        )

    async def send_alert(self, *, redacted_text: str) -> None:
        self.alerts.append(redacted_text)

    async def seed(self, *rules: ForwardRule, text: str = "hit") -> None:
        async with self.store.transaction() as repo:
            for name in ("customer", "other"):
                await repo.save_customer(
                    Customer(
                        customer_id=name,
                        customer_name=name,
                        status=EnableStatus.ENABLED,
                        created_at_ms=0,
                        updated_at_ms=0,
                    )
                )
            await repo.save_source_config(
                SourceChannel(
                    source_id="feed", source_type=SourceType.FEISHU_CHAT, target_endpoint="origin"
                )
            )
            for rule in rules or (RULE,):
                await repo.save_rule(rule)
        service = IngestionService(self.store, clock_ms=lambda: 100, record_skip=lambda reason: None)
        await service.on_message(replace(INCOMING, raw_text=text))

    async def transition(self, status: DeliveryStatus) -> None:
        async with self.store.transaction() as repo:
            (task,) = await repo.tasks_for_message("uid")
            delivered = status in (DeliveryStatus.SUCCESS, DeliveryStatus.DEGRADED)
            changed = replace(
                task,
                status=status,
                downstream_msg_id=RECEIPT if delivered else None,
                locked_at_ms=15 if status == DeliveryStatus.SENDING else None,
                retry_count=1 if status == DeliveryStatus.RETRY_WAIT else 0,
                error_reason="image unavailable" if status == DeliveryStatus.DEGRADED else "",
            )
            assert await repo.transition_task(
                changed, expected_status=task.status, expected_locked_at_ms=task.locked_at_ms
            )

    async def recall(self, stamp: int = 30) -> None:
        await self.service.on_recall(source_id="feed", native_msg_id="native", updated_at_ms=stamp)

    async def state(self):
        async with self.store.transaction() as repo:
            message = await repo.get_message("uid")
            sync = await repo.get_target_sync("uid", TARGET.sender_type, TARGET.target_id)
            return message, sync, await repo.tasks_for_message("uid")


@pytest.fixture
def scenario(tmp_path: Path) -> Iterator[Scenario]:
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Scenario(Path(directory) / "mutations.db")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("queued", [DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT])
@pytest.mark.parametrize("event", ["edit", "miss", "recall"])
async def test_unsent_uses_latest_snapshot_or_cancels(scenario, queued, event):
    await scenario.seed()
    await scenario.transition(queued)
    if event == "recall":
        await scenario.recall()
    else:
        await scenario.service.on_edit(replace(EDIT, raw_text="hit!" if event == "edit" else "miss"))
    message, sync, (task,) = await scenario.state()
    assert not sync.pending and not scenario.sender.calls
    if event == "edit":
        assert (
            message.raw_text == "hit!"
            and task.status == queued
            and sync.delivery_task_id == task.task_id
        )
        assert task.retry_count == int(queued == DeliveryStatus.RETRY_WAIT)
    else:
        assert task.status == DeliveryStatus.CANCELLED and sync.delivery_task_id is None
        assert message.source_state == (SourceState.EDITED if event == "miss" else SourceState.RECALLED)


async def test_filtered_to_hit_then_rebind_queued_winner(scenario):
    newcomer = replace(
        RULE,
        rule_id="alternate",
        customer_id="other",
        targets=(replace(TARGET, sender_account_id="B"),),
        include_keywords=("new",),
    )
    await scenario.seed(RULE, newcomer, text="miss")
    await scenario.service.on_edit(EDIT)
    await scenario.service.on_edit(replace(EDIT, raw_text="new", updated_at_ms=21))
    await scenario.service.on_edit(replace(EDIT, raw_text="new", updated_at_ms=21))
    _, sync, (original, current) = await scenario.state()
    assert original.status == DeliveryStatus.CANCELLED
    assert (current.status, current.customer_id, current.sender_account_id) == (
        DeliveryStatus.PENDING,
        "other",
        "B",
    )
    assert current.idempotency_key == "uid:alternate:room:1" and sync.delivery_task_id == current.task_id


@pytest.mark.parametrize("kind,text", [(MessageType.IMAGE, ""), (MessageType.MIXED, "hit")])
async def test_complete_snapshot_winner_and_delivery_identity(scenario, kind, text):
    strip = replace(
        RULE, rule_id="a", allow_image=False, targets=(TARGET, replace(TARGET, target_id="text-only"))
    )
    keep = replace(RULE, rule_id="b", customer_id="other", speaker_whitelist=("alice",))
    await scenario.seed(strip, replace(keep, rule_id="c"), keep)
    async with scenario.store.transaction() as repo:
        tasks = await repo.tasks_for_message("uid")
        for task in tasks:
            assert await repo.transition_task(
                replace(task, status=DeliveryStatus.SUCCESS, downstream_msg_id=task.target_id),
                expected_status=task.status,
                expected_locked_at_ms=None,
            )
    await scenario.service.on_edit(replace(EDIT, msg_type=kind, raw_text=text, image_assets=IMAGES))
    source, sync, tasks = await scenario.state()
    assert source.image_assets == IMAGES and source.msg_type == kind
    assert (sync.winner_rule_id, sync.winner_customer_id) == ("b", "other")
    assert all(task.rule_id == "a" and task.status == DeliveryStatus.SUCCESS for task in tasks)
    expected = "recall" if kind == MessageType.IMAGE else "edit"
    assert sorted((action, target.target_id) for action, target, _ in scenario.sender.calls) == sorted(
        [("edit", "room"), (expected, "text-only")]
    )
    assert scenario.sender.payloads["room"].image_assets == IMAGES
    if kind == MessageType.MIXED:
        stripped = scenario.sender.payloads["text-only"]
        assert (stripped.msg_type, stripped.raw_text, stripped.image_assets) == (
            MessageType.TEXT,
            text,
            (),
        )


@pytest.mark.parametrize("event", ["miss", "recall"])
@pytest.mark.parametrize("supported", [True, False])
async def test_delivered_exits_subscription_without_replacement(scenario, event, supported):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.DEGRADED)
    scenario.sender.capabilities = replace(scenario.sender.capabilities, supports_recall=supported)
    if event == "miss":
        await scenario.service.on_edit(replace(EDIT, raw_text="miss"))
    else:
        await scenario.recall()
    _, sync, (original,) = await scenario.state()
    assert not sync.pending and sync.delivery_task_id == (None if supported else original.task_id)
    assert original.status == DeliveryStatus.DEGRADED and original.downstream_msg_id == RECEIPT
    assert original.error_reason.startswith("image unavailable")
    assert bool(scenario.alerts) is not supported
    assert scenario.sender.calls == ([("recall", TARGET, RECEIPT)] if supported else [])


@pytest.mark.parametrize("mode", ["account", "unsupported", "rejected"])
@pytest.mark.parametrize("recall_fails", [False, True])
async def test_definitive_fallback_uses_original_receipt_once(scenario, mode, recall_fails):
    account = "B" if mode == "account" else "A"
    next_rule = replace(
        RULE,
        rule_id="next",
        customer_id="other",
        targets=(replace(TARGET, sender_account_id=account),),
        include_keywords=("new",),
        exclude_keywords=("[已编辑]",),
        mark_edit_fallback=mode == "rejected",
    )
    await scenario.seed(RULE, next_rule)
    await scenario.transition(DeliveryStatus.SUCCESS)
    if mode == "unsupported":
        scenario.sender.capabilities = replace(scenario.sender.capabilities, supports_inline_edit=False)
    if mode == "rejected":
        scenario.sender.edit_error = MutationRejected("edit window expired")
    if recall_fails:
        scenario.sender.recall_error = MutationRejected("token=must-never-appear")
    edited = replace(EDIT, raw_text="new")
    await scenario.service.on_edit(edited)
    await scenario.service.on_edit(edited)
    scenario.restart()
    await scenario.service.recover_pending()
    assert scenario.sender.calls == ([("edit", TARGET, RECEIPT)] if mode == "rejected" else []) + [
        ("recall", TARGET, RECEIPT)
    ]
    message, sync, (original, new) = await scenario.state()
    assert original.status == DeliveryStatus.SUCCESS and original.rule_id == RULE.rule_id
    assert original.sender_account_id == "A" and original.downstream_msg_id == RECEIPT
    assert new.idempotency_key == "uid:next:room:1" and new.status == DeliveryStatus.PENDING
    assert new.sender_account_id == account and new.customer_id == "other"
    assert not sync.pending and sync.delivery_task_id == new.task_id
    assert len(scenario.alerts) == int(recall_fails) and "must-never-appear" not in str(scenario.alerts)
    assert message.raw_text == "new" and not original.mark_edit_fallback
    assert new.mark_edit_fallback == (mode == "rejected")
    async with scenario.store.transaction() as repo:
        rule = await repo.get_rule("next")
        outgoing, _ = await _authorized_message(repo, new, rule, next_rule.targets[0])
    assert outgoing.raw_text == ("[已编辑]\nnew" if mode == "rejected" else "new")


@pytest.mark.parametrize(
    "unknown", [TimeoutError(), MutationOutcomeUnknown("server error"), ConnectionResetError()]
)
async def test_unknown_edit_stays_pending_never_falls_back(scenario, unknown):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.SUCCESS)
    scenario.sender.edit_error = unknown
    await scenario.service.on_edit(EDIT)
    _, sync, (original,) = await scenario.state()
    assert sync.pending and sync.delivery_task_id == original.task_id
    assert not scenario.alerts and scenario.sender.calls == [("edit", TARGET, RECEIPT)]
    scenario.sender.edit_error = None
    scenario.restart()
    await scenario.service.recover_pending()
    _, sync, (original,) = await scenario.state()
    assert not sync.pending and scenario.sender.calls == [("edit", TARGET, RECEIPT)] * 2


async def test_unknown_fallback_recall_resumes_withdrawal_before_replacing(scenario):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.DEGRADED)
    scenario.sender.edit_error = MutationRejected()
    scenario.sender.recall_error = TimeoutError()
    await scenario.service.on_edit(EDIT)
    _, sync, (original,) = await scenario.state()
    assert sync.pending and original.downstream_msg_id == RECEIPT and not scenario.alerts
    scenario.restart()
    scenario.sender.edit_error = scenario.sender.recall_error = None
    scenario.now += 5_000
    await scenario.service.recover_pending()
    _, sync, (original, new) = await scenario.state()
    assert not sync.pending and original.error_reason == "image unavailable"
    assert new.idempotency_key.endswith(":1")
    assert scenario.sender.calls == [
        (action, TARGET, RECEIPT) for action in ("edit", "recall", "recall")
    ]


async def test_remote_success_before_failed_sqlite_ack_is_idempotent_after_restart(scenario):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.SUCCESS)
    with closing(sqlite3.connect(scenario.path)) as db:
        db.execute("""CREATE TRIGGER fail_ack BEFORE UPDATE OF pending ON target_syncs
                      WHEN NEW.pending=0 BEGIN SELECT RAISE(ABORT, 'ack lost'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="ack lost"):
        await scenario.service.on_edit(EDIT)
    message, sync, (original,) = await scenario.state()
    assert scenario.sender.visible == message and sync.pending
    with closing(sqlite3.connect(scenario.path)) as db:
        db.execute("DROP TRIGGER fail_ack")
    scenario.restart()
    await scenario.service.recover_pending()
    _, sync, (current,) = await scenario.state()
    assert not sync.pending and current == original and scenario.sender.edits == 1
    assert scenario.sender.calls == [("edit", TARGET, RECEIPT)] * 2


@pytest.mark.parametrize("recall", [False, True])
@pytest.mark.parametrize("outcome", [DeliveryStatus.SUCCESS, DeliveryStatus.RETRY_WAIT])
async def test_sending_coalesces_then_recovers_after_restart(scenario, recall, outcome):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.SENDING)
    await scenario.service.on_edit(EDIT)
    _, first, _ = await scenario.state()
    latest = replace(EDIT, raw_text="latest hit", msg_type=MessageType.MIXED, image_assets=IMAGES)
    await scenario.service.on_edit(latest)
    if recall:
        await scenario.recall(stamp=15)
        await scenario.service.on_edit(replace(latest, updated_at_ms=40))
    await scenario.service.recover_pending()
    assert not scenario.sender.calls
    scenario.restart()
    await scenario.transition(outcome)
    async with scenario.store.transaction() as repo:
        assert not await repo.complete_target_sync(first, delivery_task_id=first.delivery_task_id)
        assert not await repo.list_due(now_ms=100, limit=10)
    await scenario.service.recover_pending()
    source, sync, (task,) = await scenario.state()
    assert not sync.pending and sync.revision > first.revision
    assert sync.event == (SyncEvent.RECALLED if recall else SyncEvent.EDITED)
    assert source.raw_text == latest.raw_text and source.image_assets == IMAGES
    if outcome == DeliveryStatus.SUCCESS:
        assert scenario.sender.calls == [("recall" if recall else "edit", TARGET, RECEIPT)]
        if not recall:
            assert scenario.sender.visible == source
    else:
        assert not scenario.sender.calls
        assert task.status == (DeliveryStatus.CANCELLED if recall else DeliveryStatus.RETRY_WAIT)


async def test_new_revision_can_commit_while_remote_edit_in_progress(scenario):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.SUCCESS)
    scenario.sender.resume.clear()
    first = asyncio.create_task(scenario.service.on_edit(EDIT))
    await asyncio.wait_for(scenario.sender.entered.wait(), timeout=3)
    latest = asyncio.create_task(scenario.recall())
    try:
        async with asyncio.timeout(3):
            while True:
                _, sync, _ = await scenario.state()
                if sync.event == SyncEvent.RECALLED:
                    assert sync.pending
                    break
                await asyncio.sleep(0.01)
    finally:
        scenario.sender.resume.set()
        await asyncio.gather(first, latest)
    _, sync, (original,) = await scenario.state()
    assert not sync.pending and sync.delivery_task_id is None and original.downstream_msg_id == RECEIPT
    assert scenario.sender.calls == [(action, TARGET, RECEIPT) for action in ("edit", "recall")]


async def test_customer_disabled_while_withdrawing_prevents_replacement(scenario):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.SUCCESS)
    scenario.sender.capabilities = replace(scenario.sender.capabilities, supports_inline_edit=False)
    scenario.sender.finish_recall.clear()
    edit = asyncio.create_task(scenario.service.on_edit(EDIT))
    try:
        await asyncio.wait_for(scenario.sender.recalling.wait(), timeout=3)
        async with scenario.store.transaction() as repo:
            customer = await repo.get_customer("customer")
            await repo.save_customer(replace(customer, status=EnableStatus.DISABLED))
    finally:
        scenario.sender.finish_recall.set()
        await edit
    _, sync, (original,) = await scenario.state()
    assert not sync.pending and sync.winner_rule_id is None and sync.delivery_task_id is None
    assert original.downstream_msg_id == RECEIPT and scenario.sender.calls == [
        ("recall", TARGET, RECEIPT)
    ]


async def test_offline_admin_alert_survives_restart(scenario, monkeypatch):
    async def offline(*, redacted_text: str) -> None:
        raise ConnectionError()

    monkeypatch.setattr(scenario, "send_alert", offline)
    await scenario.seed()
    await scenario.transition(DeliveryStatus.SUCCESS)
    scenario.sender.recall_error = MutationRejected("token=must-never-appear")
    await scenario.recall()
    scenario.restart()
    await scenario.service.recover_pending()
    async with scenario.store.transaction() as repo:
        event = failed_event(await repo.list_pending_alerts(), AlertCategory.RECALL_FAILED)
        assert "同步撤回失败" in event.text and "must-never-appear" not in event.text
    _, sync, (original,) = await scenario.state()
    assert not sync.pending and "同步撤回失败" in original.error_reason
    assert scenario.sender.calls == [("recall", TARGET, RECEIPT)]


@pytest.mark.parametrize("error", [MutationOutcomeUnknown, OSError])
@pytest.mark.parametrize("fallback", [False, True])
async def test_unknown_recall_backoff_survives_restart_and_stops(scenario, error, fallback):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.DEGRADED)
    scenario.sender.recall_error = error("token=private-canary")
    if fallback:
        scenario.sender.capabilities = replace(scenario.sender.capabilities, supports_inline_edit=False)
        await scenario.service.on_edit(EDIT)
    else:
        await scenario.recall()
    call = ("recall", TARGET, RECEIPT)
    for attempts, delay in enumerate((5000, 10000, 20000), 1):
        assert scenario.sender.calls == [call] * attempts
        scenario.restart()
        scenario.now += delay - 1
        await scenario.service.recover_pending()
        assert scenario.sender.calls == [call] * attempts
        _, sync, (task,) = await scenario.state()
        assert sync.pending and task.downstream_msg_id == RECEIPT
        assert not scenario.alerts
        scenario.now += 1
        await asyncio.gather(scenario.service.recover_pending(), scenario.service.recover_pending())
    scenario.restart()
    scenario.now += 600_000
    await scenario.service.recover_pending()
    _, sync, (task,) = await scenario.state()
    assert scenario.sender.calls == [call] * 4
    assert not sync.pending and sync.delivery_task_id == task.task_id
    assert task.downstream_msg_id == RECEIPT and task.status == DeliveryStatus.DEGRADED
    assert task.retry_count == task.next_retry_at_ms == 0
    assert task.error_reason.startswith("image unavailable")
    assert "已停止重试" in task.error_reason and "mutation:" not in task.error_reason
    assert len(scenario.alerts) == 1 and "已停止重试" in scenario.alerts[0]
    assert "private-canary" not in repr((scenario.alerts, task.error_reason))


async def test_new_recall_supersedes_cooling_edit_withdrawal(scenario):
    await scenario.seed()
    await scenario.transition(DeliveryStatus.SUCCESS)
    scenario.sender.recall_error = MutationOutcomeUnknown()
    await scenario.service.on_edit(replace(EDIT, raw_text="miss"))
    _, old, _ = await scenario.state()
    assert old.pending
    scenario.sender.recall_error = None
    await scenario.recall()
    _, sync, (task,) = await scenario.state()
    assert not sync.pending and sync.revision > old.revision
    assert not task.error_reason and not scenario.alerts
    assert scenario.sender.calls == [("recall", TARGET, RECEIPT)] * 2


async def test_legacy_real_recall_polls_without_holding_sender_and_preserves_receipt(scenario):
    target = replace(TARGET, sender_type=SenderType.FEISHU_REAL_ACCOUNT)
    await scenario.seed(replace(RULE, targets=(target,)))
    await scenario.transition(DeliveryStatus.SUCCESS)
    # Cancellation after marking withdrawal simulates a pending pre-upgrade task.
    scenario.sender.recall_error = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await scenario.recall()
    scenario.restart()
    scenario.sender.recall_error = MutationOutcomeUnknown()
    await scenario.service.recover_pending()
    for _ in range(2):
        scenario.now += 2_000
        await scenario.service.recover_pending()
    assert scenario.sender.calls == [("recall", target, RECEIPT)] * 2
    scenario.sender.recall_error = None
    scenario.now += 2_000
    await scenario.service.recover_pending()
    async with scenario.store.transaction() as repo:
        (sync,) = await repo.list_target_syncs("uid")
        (task,) = await repo.tasks_for_message("uid")
    assert not sync.pending and sync.delivery_task_id is None
    assert task.downstream_msg_id == RECEIPT and not task.error_reason
    assert not scenario.alerts and len(scenario.sender.calls) == 3
