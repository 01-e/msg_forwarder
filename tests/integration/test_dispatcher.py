import asyncio
import json
import multiprocessing
import os
import sqlite3
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import httpx
import pytest
from structlog.testing import capture_logs

from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.senders.feishu_webhook import FeishuWebhookSender, WebhookEndpoint
from fwd.application import dispatcher as dispatcher_module
from fwd.application.alert_service import AlertCategory, AlertService, _Entry
from fwd.application.dispatcher import Dispatcher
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
    SendPhase,
    SessionStatus,
    SourceChannel,
    SourceMessage,
    SourceType,
)
from fwd.ports.sender_adapter import (
    SendAccountOffline,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
)
from fwd.ports.source_adapter import EditedMessage

OK = ImageAsset(orig_url="one", local_path="1.png", status=" Ok ")
BAD = ImageAsset(orig_url="bad", local_path="bad.png", status="failed")
MISSING = ImageAsset(orig_url="missing", local_path="", status="ok")
LAST = ImageAsset(orig_url="last", local_path="3.png", status="OK")
SECRET = "abcdPrivate1234"
RECEIPT = '["part-b","part-a"]'
Status = DeliveryStatus


def failed_event(rows, category: AlertCategory) -> _Entry:
    entries = {}
    for row in rows:
        entry = _Entry.decode(row)
        entries[entry.kind] = row.alert_id, entry
    assert len(rows) == 3 and entries.keys() == {"event", "window", "outage"}
    event_id, event = entries["event"]
    assert entries["outage"][1].ids == (event_id,)
    assert event.category == category and entries["window"][1].key == event.key
    return event


class Clock:
    def __init__(self) -> None:
        self.ms = 10_000

    def now(self) -> int:
        return self.ms

    def monotonic(self) -> float:
        return self.ms / 1000

    async def sleep(self, seconds: float) -> None:
        self.ms += max(1, round(seconds * 1000))
        await asyncio.sleep(0)


class Sender:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.capabilities = SenderCapabilities(
            supports_single_bubble_mixed=True,
            supports_image_upload=True,
            supports_recall=True,
            supports_inline_edit=True,
        )
        self.calls: list[tuple[ForwardTarget, SourceMessage, int]] = []
        self.edits: list[tuple[str, SourceMessage]] = []
        self.recalls: list[str] = []
        self.outcomes: deque[Exception | str | None] = deque()
        self.on_send: Callable[[ForwardTarget], Awaitable[None]] | None = None

    async def send(self, target: ForwardTarget, message: SourceMessage) -> str | None:
        self.calls.append((target, message, self.clock.now()))
        if self.on_send is not None:
            await self.on_send(target)
        outcome = self.outcomes.popleft() if self.outcomes else RECEIPT
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def edit(self, target: ForwardTarget, receipt: str, message: SourceMessage) -> None:
        self.edits.append((receipt, message))

    async def recall(self, target: ForwardTarget, receipt: str) -> None:
        self.recalls.append(receipt)


class Lab:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.store = SQLiteRepositoryStore(path)
        self.clock = Clock()
        self.sender = Sender(self.clock)
        self.alerts: list[str] = []
        self.alerts_unavailable = False
        fallback = AsyncMock()
        fallback.send_alert.side_effect = OSError("backup offline")
        self.alert_service = AlertService(
            self.store, primary=self, fallback=fallback, clock_ms=self.clock.now
        )

    async def send_alert(self, *, redacted_text: str) -> None:
        self.alerts.append(redacted_text)
        if self.alerts_unavailable:
            raise OSError("admin channel offline")

    def dispatcher(self, *, sleep: Callable[[float], Awaitable[None]] | None = None) -> Dispatcher:
        return Dispatcher(
            self.store,
            resolve_sender=lambda _: self.sender,
            alerts=self.alert_service,
            clock_ms=self.clock.now,
            monotonic=self.clock.monotonic,
            sleep=sleep or self.clock.sleep,
        )

    async def enqueue(
        self,
        uid: str = "m",
        *,
        account: str = "",
        customer: str = "customer",
        group: str = "group",
        mode: DispatchMode = DispatchMode.PARALLEL,
        kind: MessageType = MessageType.TEXT,
        images: tuple[ImageAsset, ...] = (),
        allow_image: bool = True,
        force: bool = False,
        interval: int = 1500,
        sender_type: SenderType | None = None,
    ) -> DeliveryTask:
        rule_id = customer + "/" + group
        target = ForwardTarget(
            target_id=group,
            sender_type=sender_type or (SenderType.FEISHU_REAL_ACCOUNT if account else SenderType.FEISHU_APP_BOT),
            sender_account_id=account,
        )
        async with self.store.transaction() as repo:
            if await repo.get_customer(customer) is None:
                await repo.save_customer(
                    Customer(
                        customer_id=customer,
                        customer_name=customer,
                        status=EnableStatus.ENABLED,
                        created_at_ms=0,
                        updated_at_ms=0,
                    )
                )
            await repo.save_source_config(
                SourceChannel(
                    source_id="s", source_type=SourceType.FEISHU_CHAT, target_endpoint="source"
                )
            )
            await repo.save_rule(
                ForwardRule(
                    rule_id=rule_id,
                    source_id="s",
                    customer_id=customer,
                    targets=(target,),
                    dispatch_mode=mode,
                    allow_image=allow_image,
                    serial_interval_ms=interval,
                    effective_start_time_ms=1,
                    rule_updated_at_ms=1,
                )
            )
            await repo.insert_message(
                SourceMessage(
                    source_id="s",
                    msg_uid=uid,
                    native_msg_id=uid,
                    msg_type=kind,
                    image_assets=images,
                    raw_text="" if kind == MessageType.IMAGE else "BTC\n正文",
                    sender_id="author",
                    source_created_ms=1,
                    ingested_at_ms=2,
                    updated_at_ms=2,
                )
            )
            task = DeliveryTask(
                msg_uid=uid,
                customer_id=customer,
                rule_id=rule_id,
                target_id=group,
                sender_type=target.sender_type,
                sender_account_id=account,
                dispatch_mode=mode,
                idempotency_key=f"{uid}:{rule_id}:{group}:0",
                force_replay_flag=force,
                created_at_ms=3,
                updated_at_ms=3,
            )
            assert await repo.insert_task(task)
            return next(
                t
                for t in await repo.tasks_for_message(uid)
                if t.idempotency_key == task.idempotency_key
            )

    async def read(self, task: DeliveryTask) -> DeliveryTask:
        assert task.task_id is not None
        async with self.store.transaction() as repo:
            saved = await repo.get_task(task.task_id)
            assert saved is not None
            return saved


@pytest.fixture
def lab(tmp_path: Path) -> Iterator[Lab]:
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Lab(Path(directory) / "dispatcher.db")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("kind", "images", "allow", "upload", "expected", "sent_images"),
    [
        (MessageType.MIXED, (OK, LAST), True, True, Status.SUCCESS, (OK, LAST)),
        (MessageType.MIXED, (OK, BAD, MISSING, LAST), True, True, Status.DEGRADED, (OK, LAST)),
        (MessageType.IMAGE, (BAD, LAST), True, True, Status.DEGRADED, (LAST,)),
        (MessageType.MIXED, (BAD, MISSING), True, True, Status.DEGRADED, ()),
        (MessageType.IMAGE, (BAD, MISSING), True, True, Status.DEAD_LETTER, ()),
        (MessageType.MIXED, (OK,), True, False, Status.SUCCESS, ()),
        (MessageType.IMAGE, (OK,), True, False, Status.CANCELLED, ()),
        (MessageType.MIXED, (OK, BAD), False, False, Status.SUCCESS, ()),
        (MessageType.IMAGE, (OK,), False, True, Status.CANCELLED, ()),
    ],
)
async def test_media_delivery(
    lab: Lab,
    kind: MessageType,
    images: tuple[ImageAsset, ...],
    allow: bool,
    upload: bool,
    expected: Status,
    sent_images: tuple[ImageAsset, ...],
) -> None:
    task = await lab.enqueue(kind=kind, images=images, allow_image=allow)
    lab.sender.capabilities = replace(lab.sender.capabilities, supports_image_upload=upload)
    dispatcher = lab.dispatcher()
    await dispatcher.dispatch_due()
    await dispatcher.dispatch_due()
    saved = await lab.read(task)
    assert saved.status == expected and saved.locked_at_ms is None
    if expected in (Status.SUCCESS, Status.DEGRADED):
        ((_, sent, _),) = lab.sender.calls
        assert sent.raw_text == ("" if kind == MessageType.IMAGE else "BTC\n正文")
        assert sent.image_assets == sent_images
        assert sent.msg_type == (kind if sent_images else MessageType.TEXT)
        assert saved.downstream_msg_id == RECEIPT and saved.delivered_at_ms is not None
    else:
        assert not lab.sender.calls and saved.downstream_msg_id is None
    if kind == MessageType.IMAGE and expected == Status.CANCELLED:
        assert saved.error_reason == ("RULE_IMAGE_DISABLED" if not allow else "TARGET_CHANNEL_NO_IMAGE_SUPPORT")
    assert len(lab.alerts) == int(expected in (Status.DEGRADED, Status.DEAD_LETTER))
    async with lab.store.transaction() as repo:
        source = await repo.get_message(task.msg_uid)
        assert source and source.image_assets == images


@pytest.mark.parametrize("kind", [MessageType.IMAGE, MessageType.MIXED])
async def test_webhook_capability_does_not_change_sibling_delivery(lab: Lab, kind: MessageType) -> None:
    hook = await lab.enqueue(kind=kind, images=(OK,), group="hook", sender_type=SenderType.FEISHU_WEBHOOK)
    bot = await lab.enqueue(kind=kind, images=(OK,), group="bot")
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        webhook = FeishuWebhookSender(
            endpoints={("hook", ""): WebhookEndpoint(webhook_url="https://fixture.invalid/hook")},
            client=client,
        )
        await Dispatcher(
            lab.store, resolve_sender=lambda target: webhook if target.target_id == "hook" else lab.sender,
            clock_ms=lab.clock.now, alerts=lab.alert_service,
        ).dispatch_due()

    saved = await lab.read(hook)
    if kind == MessageType.IMAGE:
        assert saved.status == Status.CANCELLED and saved.error_reason == "TARGET_CHANNEL_NO_IMAGE_SUPPORT"
        assert not requests
    else:
        assert saved.status == Status.SUCCESS and not saved.error_reason
        assert requests == [{"msg_type": "text", "content": {"text": "BTC\n正文"}}]
    assert (await lab.read(bot)).status == Status.SUCCESS
    ((_, payload, _),) = lab.sender.calls
    assert (payload.msg_type, payload.image_assets) == (kind, (OK,))
    assert not lab.alerts


async def test_confirmed_multibubble_delivery_on_receiptless_channel(lab: Lab) -> None:
    task = await lab.enqueue(kind=MessageType.MIXED, images=(LAST, OK))
    lab.sender.capabilities = replace(
        lab.sender.capabilities,
        supports_single_bubble_mixed=False,
        supports_inline_edit=False,
        supports_recall=False,
    )
    lab.sender.outcomes.append(None)
    await lab.dispatcher().dispatch_due()
    ((_, payload, _),) = lab.sender.calls
    assert (payload.raw_text, payload.image_assets) == ("BTC\n正文", (LAST, OK))
    saved = await lab.read(task)
    assert saved.status == Status.SUCCESS and saved.downstream_msg_id is None and not lab.alerts


async def test_retry_exact_deadlines_and_no_recovery_after_exhaustion(lab: Lab) -> None:
    task = await lab.enqueue()
    lab.sender.outcomes.extend(SendRetryable("token=" + SECRET) for _ in range(4))
    dispatcher = lab.dispatcher()
    for count in range(1, 4):
        await dispatcher.dispatch_due()
        saved = await lab.read(task)
        assert (saved.status, saved.retry_count, saved.next_retry_at_ms) == (
            Status.RETRY_WAIT,
            count,
            lab.clock.now() + 2000,
        )
        lab.clock.ms += 1999
        await dispatcher.dispatch_due()
        assert len(lab.sender.calls) == count and not lab.alerts
        lab.clock.ms += 1
    await dispatcher.dispatch_due()
    await lab.dispatcher().dispatch_due()
    final = await lab.read(task)
    assert final.status == Status.DEAD_LETTER and final.retry_count == 3
    assert [t for _, _, t in lab.sender.calls] == [10000, 12000, 14000, 16000]
    assert len(lab.alerts) == 1 and "abcd****1234" in lab.alerts[0]
    assert SECRET not in final.error_reason and SECRET not in lab.alerts[0]


@pytest.mark.parametrize(
    "outcome", [SendRejected("token=" + SECRET), SendOutcomeUnknown("token=" + SECRET), None]
)
async def test_terminal_failure_and_durable_private_alert(lab: Lab, outcome: Exception | None) -> None:
    task = await lab.enqueue()
    lab.sender.outcomes.append(outcome)
    lab.alerts_unavailable = True
    await lab.dispatcher().dispatch_due()
    lab.clock.ms += 60_000
    await lab.dispatcher().dispatch_due()
    saved = await lab.read(task)
    assert (saved.status, saved.retry_count, saved.locked_at_ms) == (Status.DEAD_LETTER, 0, None)
    assert saved.error_reason and SECRET not in saved.error_reason
    async with lab.store.transaction() as repo:
        assert not await repo.list_stale_claims(locked_at_or_before_ms=lab.clock.now(), limit=10)
        event = failed_event(await repo.list_pending_alerts(), AlertCategory.DEAD_LETTER)
        assert [event.text] == lab.alerts and SECRET not in event.text
    assert len(lab.sender.calls) == 1


@pytest.mark.parametrize("code", [
    "existing_draft", "editor_not_ready", "placeholder_missing", "upload_modal_present",
    "chat_not_writable", "draft_verification_failed", "send_button_disabled", "identity_changed",
    "existing_draft " + SECRET,
])
async def test_draft_diagnostics_reach_only_private_dead_letter_and_alert(lab: Lab, code: str) -> None:
    task = await lab.enqueue()
    lab.sender.outcomes.append(SendRejected("draft: " + code))
    await lab.dispatcher().dispatch_due()
    saved = await lab.read(task)
    assert saved.status == Status.DEAD_LETTER and len(lab.sender.calls) == 1
    assert len(lab.alerts) == 1 and saved.error_reason in lab.alerts[0]
    if SECRET in code:
        assert saved.error_reason == "rejected: adapter failure"
        assert SECRET not in lab.alerts[0]
    else:
        assert saved.error_reason.startswith(f"rejected: draft: {code} ")
    if code == "existing_draft":
        assert "目标群存在未发送残留草稿，已跳过发送，请人工检查清空" in lab.alerts[0]


@pytest.mark.parametrize("error_type", [RuntimeError, SendOutcomeUnknown])
async def test_unlabelled_adapter_error_is_private(lab: Lab, caplog, error_type) -> None:
    task = await lab.enqueue()
    lab.sender.outcomes.append(error_type(SECRET))

    with capture_logs() as structured:
        await lab.dispatcher().dispatch_due()

    saved = await lab.read(task)
    assert saved.status == Status.DEAD_LETTER and saved.retry_count == 0
    assert saved.error_reason.startswith("send_outcome_unknown:")
    assert len(lab.alerts) == 1 and "adapter failure" in lab.alerts[0]
    assert SECRET not in saved.error_reason + lab.alerts[0] + caplog.text + repr(structured)


async def test_offline_account_persists_across_restart_and_recovers_in_order(lab: Lab) -> None:
    first = await lab.enqueue("one", account="A")
    second = await lab.enqueue("two", account="A")
    healthy = await lab.enqueue("three", account="B", customer="other")
    disconnected = True

    async def check_session(target: ForwardTarget) -> None:
        if target.sender_account_id == "A" and disconnected:
            raise SendAccountOffline("token=" + SECRET)

    lab.sender.on_send = check_session
    await lab.dispatcher().dispatch_due()
    assert (await lab.read(healthy)).status == Status.SUCCESS
    for task in (first, second):
        saved = await lab.read(task)
        assert (saved.status, saved.retry_count, saved.locked_at_ms) == (Status.PENDING, 0, None)
    reopened = lab.dispatcher()
    await reopened.dispatch_due()
    assert len(lab.sender.calls) == 2 and len(lab.alerts) == 1 and SECRET not in lab.alerts[0]
    async with lab.store.transaction() as repo:
        assert await repo.get_account_session_status("A") == SessionStatus.OFFLINE_ALERTED
        assert await repo.get_account_session_status("B") is None
        await repo.record_session_change(
            source_id=None,
            account_id="A",
            from_status=SessionStatus.OFFLINE_ALERTED,
            to_status=SessionStatus.ONLINE,
            reason="recovered",
            offline_since_ms=None,
            created_at_ms=lab.clock.now(),
        )
    disconnected = False
    await reopened.dispatch_due()
    assert [m.msg_uid for target, m, _ in lab.sender.calls if target.sender_account_id == "A"] == [
        "one",
        "one",
        "two",
    ]
    assert (await lab.read(first)).status == (await lab.read(second)).status == Status.SUCCESS


async def test_offline_during_retry_preserves_budget_and_original_delivery(lab: Lab) -> None:
    task = await lab.enqueue(account="A")
    lab.sender.outcomes.extend([SendRetryable("busy"), SendAccountOffline("disconnected"), RECEIPT])
    dispatcher = lab.dispatcher()
    await dispatcher.dispatch_due()
    retry = await lab.read(task)
    assert retry.retry_count == 1 and retry.status == Status.RETRY_WAIT
    lab.clock.ms = retry.next_retry_at_ms
    await dispatcher.dispatch_due()
    pending = await lab.read(task)
    assert pending.retry_count == 1 and pending.status == Status.PENDING
    async with lab.store.transaction() as repo:
        await repo.record_session_change(
            source_id=None,
            account_id="A",
            from_status=SessionStatus.OFFLINE_ALERTED,
            to_status=SessionStatus.ONLINE,
            reason="recovered",
            offline_since_ms=None,
            created_at_ms=lab.clock.now(),
        )
    await dispatcher.dispatch_due()
    assert (await lab.read(task)).status == Status.SUCCESS
    assert len(lab.alerts) == 1 and len(lab.sender.calls) == 3


async def test_disabled_force_replay_only_attempts_once(lab: Lab) -> None:
    task = await lab.enqueue(force=True)
    async with lab.store.transaction() as repo:
        owner = await repo.get_customer(task.customer_id)
        assert owner
        await repo.save_customer(replace(owner, status=EnableStatus.DISABLED))
    lab.sender.outcomes.append(SendRetryable("busy"))
    await lab.dispatcher().dispatch_due()
    lab.clock.ms += 2000
    await lab.dispatcher().dispatch_due()
    saved = await lab.read(task)
    assert saved.status == Status.DEAD_LETTER and not saved.force_replay_flag
    assert len(lab.sender.calls) == len(lab.alerts) == 1


@pytest.mark.parametrize(("configured", "minimum"), [(100, 1500), (1700, 1700)])
async def test_fifo_across_tenants_and_configured_safety_interval(
    lab: Lab, configured: int, minimum: int
) -> None:
    for i in range(5):
        await lab.enqueue(
            group=str(i),
            account="shared",
            customer=str(i % 2),
            mode=DispatchMode.SERIAL_SAFE,
            interval=configured,
        )
    dispatcher = lab.dispatcher()
    await asyncio.gather(dispatcher.dispatch_due(), dispatcher.dispatch_due())
    assert [t.target_id for t, _, _ in lab.sender.calls] == list(map(str, range(5)))
    times = [stamp for _, _, stamp in lab.sender.calls]
    assert all(b - a >= minimum for a, b in zip(times, times[1:], strict=False))


@pytest.mark.parametrize(
    ("sender_type", "account"),
    [(SenderType.FEISHU_WEBHOOK, ""), (SenderType.FEISHU_APP_BOT, "shared-bot")],
)
async def test_parallel_fanout_and_later_tenant_progress_while_sender_blocks(
    lab: Lab, sender_type: SenderType, account: str,
) -> None:
    targets = {str(n) for n in range(5)}
    for target in sorted(targets):
        await lab.enqueue(group=target, sender_type=sender_type, account=account)
    entered, release, late = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen: set[str] = set()

    async def wait_for_peers(target: ForwardTarget) -> None:
        if target.target_id == "late":
            late.set()
            return
        seen.add(target.target_id)
        if seen == targets:
            entered.set()
        await release.wait()

    lab.sender.on_send = wait_for_peers
    dispatcher = Dispatcher(lab.store, resolve_sender=lambda _: lab.sender, alerts=lab.alert_service)
    runner = asyncio.create_task(dispatcher.run(poll_interval=0.02))
    try:
        async with asyncio.timeout(15):
            await entered.wait()
            await lab.enqueue("new", group="late", customer="other", sender_type=sender_type, account=account)
            await late.wait()
    finally:
        release.set()
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner
    assert len(lab.sender.calls) == 6
    async with lab.store.transaction() as repo:
        assert all(t.status == Status.SUCCESS for t in await repo.tasks_for_message("m"))


async def test_unconfirmed_delivery_blocks_other_channel_alias(lab: Lab) -> None:
    original = await lab.enqueue(group="bot-alias")
    lab.sender.outcomes.append(SendOutcomeUnknown("invalid_receipt"))
    dispatcher = Dispatcher(
        lab.store, resolve_sender=lambda _: lab.sender, alerts=lab.alert_service,
        identify_destination=lambda *_: ("feishu_conversation", "same-chat"),
    )
    await dispatcher.dispatch_due()
    assert (await lab.read(original)).status == Status.DEAD_LETTER

    alias = await lab.enqueue(group="webhook-alias", sender_type=SenderType.FEISHU_WEBHOOK)
    await dispatcher.dispatch_due()
    assert (await lab.read(alias)).status == Status.CANCELLED
    assert len(lab.sender.calls) == 1


@pytest.mark.parametrize(
    ("change", "force", "expected"),
    [
        ("customer", False, Status.CANCELLED),
        ("source", True, Status.CANCELLED),
        ("rule", False, Status.CANCELLED),
        ("rule", True, Status.SUCCESS),
        ("customer", True, Status.SUCCESS),
        ("keyword", False, Status.CANCELLED),
        ("target", False, Status.CANCELLED),
        ("watermark", False, Status.CANCELLED),
    ],
)
async def test_rechecks_after_throttle_and_scopes_force_to_customer_and_rule_status(
    lab: Lab,
    change: str,
    force: bool,
    expected: Status,
) -> None:
    task = await lab.enqueue(account="A", force=force)

    async def change_while_waiting(seconds: float) -> None:
        async with lab.store.transaction() as repo:
            assert (await repo.tasks_for_message("m"))[0].status == Status.PENDING
            rule = await repo.get_rule(task.rule_id)
            source = await repo.get_source("s")
            owner = await repo.get_customer(task.customer_id)
            assert owner and source and rule
            if change == "customer":
                await repo.save_customer(replace(owner, status=EnableStatus.DISABLED))
            elif change == "source":
                await repo.save_source_config(replace(source, status=EnableStatus.DISABLED))
            elif change == "rule":
                await repo.save_rule(replace(rule, status=EnableStatus.DISABLED))
            elif change == "keyword":
                await repo.save_rule(replace(rule, include_keywords=("btc",)))
            elif change == "watermark":
                await repo.save_rule(replace(rule, effective_start_time_ms=2))
            else:
                await repo.save_rule(replace(rule, targets=()))
        await lab.clock.sleep(seconds)

    await lab.dispatcher(sleep=change_while_waiting).dispatch_due()
    saved = await lab.read(task)
    assert saved.status == expected and not saved.force_replay_flag
    assert len(lab.sender.calls) == int(expected == Status.SUCCESS)


async def test_global_pause_during_throttle_and_resume(lab: Lab) -> None:
    task = await lab.enqueue(account="A")

    async def pause(seconds: float) -> None:
        async with lab.store.transaction() as repo:
            await repo.set_globally_paused(True, now_ms=lab.clock.now())
        await lab.clock.sleep(seconds)

    dispatcher = lab.dispatcher(sleep=pause)
    await dispatcher.dispatch_due()
    await dispatcher.dispatch_due()
    assert (await lab.read(task)).status == Status.PENDING and not lab.sender.calls
    async with lab.store.transaction() as repo:
        await repo.set_globally_paused(False, now_ms=lab.clock.now())
    await dispatcher.dispatch_due()
    assert (await lab.read(task)).status == Status.SUCCESS


@pytest.mark.parametrize("event", ["edit", "recall", "edit_partial"])
async def test_inflight_mutation_handoff_and_unknown_receipt(lab: Lab, event: str) -> None:
    task = await lab.enqueue()
    mutations = MutationService(
        lab.store, resolve_sender=lambda _: lab.sender, alerts=lab.alert_service, clock_ms=lab.clock.now
    )

    async def mutate(target: ForwardTarget) -> None:
        if event == "recall":
            await mutations.on_recall(source_id="s", native_msg_id="m", updated_at_ms=5)
        else:
            await mutations.on_edit(
                EditedMessage(
                    source_id="s",
                    native_msg_id="m",
                    updated_at_ms=5,
                    sender_id="author",
                    sender_name="",
                    msg_type=MessageType.TEXT,
                    raw_text="edited",
                    image_assets=(),
                )
            )
        async with lab.store.transaction() as repo:
            sync = await repo.get_target_sync("m", target.sender_type, target.target_id)
            assert sync and sync.pending and not await repo.list_ready_target_syncs(limit=10)
        if event == "edit_partial":
            raise SendOutcomeUnknown("text sent, image unconfirmed")

    lab.sender.on_send = mutate
    dispatcher = lab.dispatcher()
    await dispatcher.dispatch_due()
    lab.sender.on_send = None
    await mutations.recover_pending()
    await dispatcher.dispatch_due()
    assert len(lab.sender.calls) == 1
    if event == "edit":
        ((receipt, edited),) = lab.sender.edits
        assert receipt == RECEIPT and edited.raw_text == "edited"
    elif event == "recall":
        assert lab.sender.recalls == [RECEIPT]
    else:
        assert (await lab.read(task)).status == Status.DEAD_LETTER
        async with lab.store.transaction() as repo:
            assert not await repo.list_due(now_ms=lab.clock.now(), limit=10)
        assert not lab.sender.edits and not lab.sender.recalls


async def test_stage_marker_remains_private_on_writeback(lab: Lab) -> None:
    task = await lab.enqueue()
    marker = "\n[mutation: withdrawal requested]"

    async def mark_inflight(target: ForwardTarget) -> None:
        async with lab.store.transaction() as repo:
            (current,) = await repo.tasks_for_message("m")
            assert await repo.transition_task(
                replace(current, error_reason=marker),
                expected_status=Status.SENDING,
                expected_locked_at_ms=current.locked_at_ms,
            )
        raise SendRejected("token=" + SECRET)

    lab.sender.on_send = mark_inflight
    await lab.dispatcher().dispatch_due()
    assert (await lab.read(task)).error_reason.endswith(marker)
    assert len(lab.alerts) == 1 and marker not in lab.alerts[0] and SECRET not in lab.alerts[0]


async def test_old_executor_cannot_send_after_same_millisecond_reclaim(
    lab: Lab,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = await lab.enqueue()
    dispatcher = lab.dispatcher()
    deliver = dispatcher._deliver

    async def reclaim_before_send(key: tuple[str, str], work: dispatcher_module._Attempt) -> None:
        await dispatcher.recover_stale_claim(work.task, locked_at_or_before_ms=lab.clock.now())
        assert (await lab.read(original)).status == Status.PENDING
        async with lab.store.transaction() as repo:
            assert original.task_id is not None
            other = await repo.claim_task(original.task_id, now_ms=lab.clock.now())
            assert other and other.claim_token != work.task.claim_token
            assert other.locked_at_ms == work.task.locked_at_ms
        await deliver(key, work)
        assert not lab.sender.calls
        assert (await lab.read(original)) == other
        async with lab.store.transaction() as repo:
            assert not await repo.transition_task(
                replace(work.task, status=Status.SUCCESS, locked_at_ms=None),
                expected_status=Status.SENDING,
                expected_locked_at_ms=work.task.locked_at_ms,
            )
        await dispatcher.recover_stale_claim(other, locked_at_or_before_ms=lab.clock.now())

    monkeypatch.setattr(dispatcher, "_deliver", reclaim_before_send)
    await dispatcher.dispatch_due()
    await lab.dispatcher().dispatch_due()
    final = await lab.read(original)
    assert final.status == Status.SUCCESS and final.retry_count == 0
    assert len(lab.sender.calls) == 1 and not lab.alerts


async def test_slow_live_sender_renews_and_can_finish_after_stale_scan(
    lab: Lab,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = await lab.enqueue()
    dispatcher = lab.dispatcher()
    monkeypatch.setattr("fwd.application.dispatcher._RENEW_INTERVAL_SECONDS", 0.02)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(target: ForwardTarget) -> None:
        entered.set()
        await release.wait()

    lab.sender.on_send = slow
    running = asyncio.create_task(dispatcher.dispatch_due())
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            started = await lab.read(task)
            assert started.send_phase == SendPhase.STARTED and started.claim_token
            lab.clock.ms += 40_000
            # Even an expired lease on a still-live process cannot steal its receipt.
            await dispatcher.recover_stale_claim(started, locked_at_or_before_ms=lab.clock.now())
            while (await lab.read(task)).lease_renewed_at_ms != lab.clock.now():
                await asyncio.sleep(0.01)
            async with lab.store.transaction() as repo:
                assert not await repo.list_stale_claims(
                    locked_at_or_before_ms=lab.clock.now() - 30_000, limit=10
                )
    finally:
        release.set()
        await running
    saved = await lab.read(task)
    assert (saved.status, saved.downstream_msg_id) == (Status.SUCCESS, RECEIPT)
    assert (saved.send_phase, saved.claim_token, saved.lease_renewed_at_ms) == (None, None, None)
    assert len(lab.sender.calls) == 1 and not lab.alerts


def _exit_after_start(path: Path, task_id: int) -> None:
    async def start() -> None:
        store = SQLiteRepositoryStore(path)
        async with store.transaction() as repo:
            claim = await repo.claim_task(task_id, now_ms=10_000)
            assert claim and await repo.start_send(claim, now_ms=10_001)

    asyncio.run(start())
    os._exit(23)


@pytest.mark.parametrize("legacy", [False, True])
async def test_abandoned_or_legacy_send_is_dead_lettered_once(lab: Lab, legacy: bool) -> None:
    task = await lab.enqueue(customer="token=" + SECRET)
    assert task.task_id is not None
    marker = "\n[mutation: withdrawal requested]"
    async with lab.store.transaction() as repo:
        assert await repo.transition_task(
            replace(task, error_reason=marker),
            expected_status=Status.PENDING,
            expected_locked_at_ms=None,
        )
    if legacy:
        # Reopen a pre-upgrade database containing a receiptless SENDING task twice.
        connection = sqlite3.connect(lab.path)
        try:
            with connection:
                connection.execute("ALTER TABLE delivery_tasks DROP COLUMN send_phase")
                connection.execute("ALTER TABLE delivery_tasks DROP COLUMN claim_token")
                connection.execute("ALTER TABLE delivery_tasks DROP COLUMN lease_renewed_at_ms")
                connection.execute(
                    "UPDATE delivery_tasks SET status=?, locked_at_ms=? WHERE task_id=?",
                    ("SENDING", 10_001, task.task_id),
                )
        finally:
            connection.close()
    else:
        child = multiprocessing.get_context("spawn").Process(
            target=_exit_after_start, args=(lab.path, task.task_id)
        )
        child.start()
        try:
            await asyncio.to_thread(child.join, 10)
            assert child.exitcode == 23
        finally:
            if child.is_alive():
                child.terminate()
                child.join()
            child.close()

    before = await lab.read(task)
    assert before == await lab.read(task)
    assert before.send_phase == (None if legacy else SendPhase.STARTED)
    dispatcher = lab.dispatcher()
    await dispatcher.recover_stale_claim(before, locked_at_or_before_ms=10_000)
    assert (await lab.read(task)).status == Status.SENDING
    lab.clock.ms = 40_001
    await asyncio.gather(
        *(dispatcher.recover_stale_claim(before, locked_at_or_before_ms=10_001) for _ in range(2))
    )
    await dispatcher.dispatch_due()
    final = await lab.read(task)
    assert final.status == Status.DEAD_LETTER and final.locked_at_ms is None
    assert (final.claim_token, final.send_phase, final.lease_renewed_at_ms) == (None, None, None)
    assert final.error_reason.startswith("send_outcome_unknown:") and final.error_reason.endswith(
        marker
    )
    assert len(lab.alerts) == 1 and SECRET not in lab.alerts[0] and marker not in lab.alerts[0]
    assert not lab.sender.calls
