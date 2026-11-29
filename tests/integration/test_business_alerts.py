"""Business transitions and administrator delivery share a file-backed alert journal."""

import asyncio
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import httpx
import pytest
from test_dispatcher import BAD, OK, RECEIPT, SECRET, Lab, Status

from fwd.adapters.alerts.admin_feishu import AdminFeishuAlertAdapter
from fwd.adapters.alerts.admin_smtp import AdminSmtpAlertAdapter, AdminSmtpConfig
from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositories, SQLiteRepositoryStore
from fwd.application.alert_service import AlertCategory, AlertService, _Entry
from fwd.application.mutation_service import MutationService
from fwd.application.recovery_scanner import RecoveryScanner, ScanStats
from fwd.domain.models import MessageType, SendPhase, SessionStatus
from fwd.ports.sender_adapter import MutationRejected, SendAccountOffline, SendRejected

CATEGORIES = (
    AlertCategory.DEAD_LETTER, AlertCategory.DEGRADED,
    AlertCategory.OFFLINE, AlertCategory.RECALL_FAILED,
)


class BusinessLab(Lab):
    def __init__(self, path):
        super().__init__(path)
        self.feishu = []
        self.mail = []
        self.http_status = 200
        self.smtp_down = False
        self.hang_http = False
        self.smtp_gate = None
        self.primary_ended = 0.0
        self.smtp_started = 0.0
        self.http_timeouts = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.http))
        self.restart()

    def restart(self, **feishu_options):
        self.store = SQLiteRepositoryStore(self.path)
        self.alert_service = AlertService(
            self.store, clock_ms=self.clock.now,
            primary=AdminFeishuAlertAdapter(
                webhook_url="https://admin.invalid/hook", client=self.client, **feishu_options,
            ),
            fallback=AdminSmtpAlertAdapter(
                config=AdminSmtpConfig(
                    host="smtp.invalid", port=465, tls_mode="implicit",
                    from_addr="service@example.org", to_addr="admin@example.org",
                ),
                send=self.smtp,
            ),
        )
        self.mutations = MutationService(
            self.store, resolve_sender=lambda _: self.sender, alerts=self.alert_service,
            clock_ms=self.clock.now,
        )

    async def http(self, request):
        self.feishu.append(json.loads(request.content)["content"]["text"])
        self.http_timeouts.append(request.extensions["timeout"]["read"])
        try:
            if self.hang_http:
                await asyncio.Event().wait()
            return httpx.Response(self.http_status, json={"code": 0})
        finally:
            self.primary_ended = time.monotonic()

    async def smtp(self, message, **kwargs):
        self.smtp_started = time.monotonic()
        self.mail.append(message.get_content())
        if self.smtp_gate is not None:
            entered, release = self.smtp_gate
            entered.set()
            await release.wait()
        if self.smtp_down:
            raise OSError("mail offline")
        return {}, "accepted"

    async def journal(self):
        async with self.store.transaction() as repo:
            return [(row, _Entry.decode(row)) for row in await repo.list_pending_alerts()]

    async def dead(self, uid, customer="customer"):
        task = await self.enqueue(uid, customer=customer)
        self.sender.outcomes.append(SendRejected("token=" + SECRET))
        await self.dispatcher().dispatch_due()
        assert (await self.read(task)).status == Status.DEAD_LETTER
        return task


@pytest.fixture
async def wire(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as directory:
        lab = BusinessLab(Path(directory) / "alerts.db")
        try:
            async with open_database(lab.path) as db:
                assert await db.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
                assert await db.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
            yield lab
        finally:
            await lab.client.aclose()
    assert not list(tmp_path.iterdir())


async def prepare_business(wire, category, monkeypatch):
    if category == AlertCategory.DEGRADED:
        task = await wire.enqueue(kind=MessageType.MIXED, images=(OK, BAD))
    else:
        task = await wire.enqueue(account="shared" if category == AlertCategory.OFFLINE else "")
    if category == AlertCategory.RECALL_FAILED:
        await wire.dispatcher().dispatch_due()

        async def denied(target, receipt):
            wire.sender.recalls.append(receipt)
            raise MutationRejected("permission denied")

        monkeypatch.setattr(wire.sender, "recall", denied)

        async def recall():
            await wire.mutations.on_recall(source_id="s", native_msg_id=task.msg_uid, updated_at_ms=50)

        wire.clock.ms += 100
        return task, recall
    if category == AlertCategory.DEAD_LETTER:
        wire.sender.outcomes.append(SendAccountOffline("offline without an account"))
    elif category == AlertCategory.OFFLINE:
        wire.sender.outcomes.append(SendAccountOffline("account expired"))
    return task, wire.dispatcher().dispatch_due


async def check_business(wire, task, category, *, committed):
    saved = await wire.read(task)
    async with wire.store.transaction() as repo:
        assert list(await repo.tasks_for_message(task.msg_uid)) == [saved]
        assert await repo.get_account_session_status("shared") == (
            SessionStatus.OFFLINE_ALERTED if committed and category == AlertCategory.OFFLINE else None
        )
        if category == AlertCategory.RECALL_FAILED:
            sync = await repo.get_target_sync(task.msg_uid, task.sender_type, task.target_id)
            assert sync and sync.pending == (not committed)
            assert ("同步撤回失败" in saved.error_reason) == committed
            assert saved.downstream_msg_id == RECEIPT
    assert len(wire.sender.calls) == 1
    assert not wire.sender.edits
    assert wire.sender.recalls == ([RECEIPT] if category == AlertCategory.RECALL_FAILED else [])
    if category == AlertCategory.DEGRADED:
        payload = wire.sender.calls[0][1]
        assert payload.image_assets == (OK,) and payload.raw_text == "BTC\n正文"
        assert saved.downstream_msg_id == (RECEIPT if committed else None)
    if committed:
        assert saved.status == {
            AlertCategory.DEAD_LETTER: Status.DEAD_LETTER,
            AlertCategory.DEGRADED: Status.DEGRADED,
            AlertCategory.RECALL_FAILED: Status.SUCCESS,
            AlertCategory.OFFLINE: Status.PENDING,
        }[category]
        assert saved.updated_at_ms == wire.clock.now() and saved.retry_count == 0
    elif category != AlertCategory.RECALL_FAILED:
        assert (saved.status, saved.send_phase) == (Status.SENDING, SendPhase.STARTED)
    else:
        assert saved.status == Status.SUCCESS


@pytest.mark.parametrize("category", CATEGORIES)
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_rollback_after_record(wire, category, failure, monkeypatch):
    task, perform = await prepare_business(wire, category, monkeypatch)
    original = wire.alert_service.record
    inserted = []

    async def abort(repo, event):
        key = await original(repo, event)
        [row] = await repo.list_pending_alerts()
        entry = _Entry.decode(row)
        assert (entry.key, entry.category, row.created_at_ms) == (key, category, wire.clock.now())
        inserted.append(key)
        raise failure("before commit")

    monkeypatch.setattr(wire.alert_service, "record", abort)
    advance = AsyncMock()
    monkeypatch.setattr(wire.alert_service, "after_commit", advance)
    with pytest.raises(failure):
        await perform()
    assert len(inserted) == 1
    advance.assert_not_awaited()
    wire.restart()
    await wire.alert_service.flush_due()
    await check_business(wire, task, category, committed=False)
    assert await wire.journal() == [] and wire.feishu == wire.mail == []


@pytest.mark.parametrize("category", CATEGORIES)
@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_committed_event_survives_interrupted_notification(wire, category, failure, monkeypatch, caplog):
    task, perform = await prepare_business(wire, category, monkeypatch)
    advance = AsyncMock(side_effect=failure("token=" + SECRET))
    monkeypatch.setattr(wire.alert_service, "after_commit", advance)
    if failure is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await perform()
    else:
        await perform()
        assert "abcd****1234" in caplog.text and SECRET not in caplog.text
    [(row, event)] = await wire.journal()
    advance.assert_awaited_once_with(event.key)
    assert (event.kind, event.category, row.created_at_ms) == ("event", category, wire.clock.now())
    assert event.label == ("account:shared" if category == AlertCategory.OFFLINE else task.customer_id)
    await check_business(wire, task, category, committed=True)
    assert wire.feishu == wire.mail == []
    wire.restart()
    await wire.alert_service.flush_due()
    await wire.alert_service.flush_due()
    await wire.mutations.recover_pending()
    await wire.dispatcher().dispatch_due()
    assert wire.feishu == [event.text] and not wire.mail
    await check_business(wire, task, category, committed=True)


async def test_storm_windows_and_flush_compete_for_committed_boundary(wire, monkeypatch):
    anchor = wire.clock.now()
    first = await wire.dead("dead-0")
    [immediate] = wire.feishu
    assert f"task_id={first.task_id} " in immediate
    for number in range(1, 30):
        wire.clock.ms += 2_000
        await wire.dead(f"dead-{number}")
    assert wire.feishu == [immediate]
    other = await wire.dead("other", customer="other")
    mixed = await wire.enqueue("mixed", kind=MessageType.MIXED, images=(OK, BAD))
    await wire.dispatcher().dispatch_due()
    assert [body.split()[0] for body in wire.feishu] == ["DEAD_LETTER", "DEAD_LETTER", "DEGRADED"]
    assert f"customer_id=other task_id={other.task_id} " in wire.feishu[1]
    assert (await wire.read(mixed)).status == Status.DEGRADED
    assert wire.sender.calls[-1][1].image_assets == (OK,)
    wire.clock.ms = anchor + 299_999
    await wire.alert_service.flush_due()
    assert len(wire.feishu) == 3
    wire.clock.ms += 1
    advance = wire.alert_service.after_commit

    async def race(key):
        _, disposition = await asyncio.gather(wire.alert_service.flush_due(), advance(key))
        return disposition

    monkeypatch.setattr(wire.alert_service, "after_commit", race)
    boundary = await wire.dead("boundary")
    await wire.alert_service.flush_due()
    assert len(wire.feishu) == 5
    summary, next_window = wire.feishu[3:]
    assert "customer_id=customer 类别=DEAD_LETTER 共 29 条" in summary
    assert next_window.startswith(f"DEAD_LETTER customer_id=customer task_id={boundary.task_id} ")
    assert not wire.mail and len(wire.sender.calls) == 33


async def test_offline_entity_shared_across_customers_then_online_resumes_fifo(wire):
    first = await wire.enqueue("first", account="shared", customer="A")
    entered, release = asyncio.Event(), asyncio.Event()

    async def offline(target):
        if target.target_id == first.target_id:
            entered.set()
            await release.wait()
        raise SendAccountOffline("login required")

    wire.sender.on_send = offline
    first_run = asyncio.create_task(wire.dispatcher().dispatch_due())
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            second = await wire.enqueue("second", account="shared", customer="B", group="other-group")
            await wire.dispatcher().dispatch_due()
    finally:
        release.set()
        await first_run
    anchor = wire.clock.now()
    assert [msg.msg_uid for _, msg, _ in wire.sender.calls] == ["first", "second"]
    for task in (first, second):
        saved = await wire.read(task)
        assert (saved.task_id, saved.status, saved.retry_count) == (task.task_id, Status.PENDING, 0)
    async with wire.store.transaction() as repo:
        assert await repo.get_account_session_status("shared") == SessionStatus.OFFLINE_ALERTED
    [(_, reminder)] = await wire.journal()
    assert (reminder.kind, reminder.label) == ("offline", "account:shared")
    assert wire.feishu == [reminder.text]
    wire.restart()
    wire.clock.ms = anchor + 1_799_999
    await wire.alert_service.flush_due()
    await wire.dispatcher().dispatch_due()
    assert wire.feishu == [reminder.text] and len(wire.sender.calls) == 2
    wire.clock.ms += 1
    await wire.alert_service.flush_due()
    assert wire.feishu == [reminder.text] * 2
    async with wire.store.transaction() as repo:
        await repo.record_session_change(
            source_id=None, account_id="shared", from_status=SessionStatus.OFFLINE_ALERTED,
            to_status=SessionStatus.ONLINE, offline_since_ms=None, reason="restored",
            created_at_ms=wire.clock.now(),
        )
    await wire.alert_service.clear_offline("account:shared")
    wire.sender.on_send = None
    await wire.dispatcher().dispatch_due()
    wire.clock.ms += 1_800_000
    await wire.alert_service.flush_due()
    assert wire.feishu == [reminder.text] * 2 and not wire.mail and not await wire.journal()
    assert [msg.msg_uid for _, msg, _ in wire.sender.calls] == ["first", "second"] * 2
    for task in (first, second):
        saved = await wire.read(task)
        assert (saved.task_id, saved.status, saved.retry_count) == (task.task_id, Status.SUCCESS, 0)


@pytest.mark.parametrize("hang", [False, True], ids=["explicit-failure", "timeout"])
async def test_real_channels_fail_over_with_same_masked_body(wire, hang):
    if hang:
        wire.restart(timeout_s=0.02)
        wire.hang_http = True
    wire.http_status = 503
    async with asyncio.timeout(5):
        await wire.dead("failover")
    assert wire.http_timeouts == [0.02 if hang else 5.0]
    assert 0 <= wire.smtp_started - wire.primary_ended < 1
    [body] = wire.feishu
    assert wire.mail == [body] and SECRET not in body and "abcd****1234" in body
    assert [entry.kind for _, entry in await wire.journal()] == ["window"]
    assert len(wire.sender.calls) == 1


async def test_outage_batch_survives_restart_and_acks_only_its_snapshot(wire, monkeypatch):
    wire.http_status, wire.smtp_down = 503, True
    failed = await wire.dead("failed")
    rows = await wire.journal()
    [(event_row, event)] = [(row, entry) for row, entry in rows if entry.kind == "event"]
    [outage] = [entry for _, entry in rows if entry.kind == "outage"]
    assert outage.ids == (event_row.alert_id,) and event.category == AlertCategory.DEAD_LETTER
    assert wire.feishu == wire.mail == [event.text]
    async with wire.store.transaction() as repo:
        await repo.append_alert(redacted_text="legacy alert token=" + SECRET, created_at_ms=1)
    wire.restart()
    await wire.alert_service.recover_pending()
    [batch] = [entry for _, entry in await wire.journal() if entry.kind == "batch"]
    report = wire.mail[-1]
    assert f"批次={batch.key} 共 2 条" in report
    assert event.text in report and "legacy alert token=abcd****1234" in report and SECRET not in report
    wire.restart()
    wire.smtp_down = False
    entered, release, committed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    wire.smtp_gate = entered, release
    advance = wire.alert_service.after_commit

    async def on_commit(key):
        committed.set()
        return await advance(key)

    monkeypatch.setattr(wire.alert_service, "after_commit", on_commit)
    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as group:
            group.create_task(wire.alert_service.recover_pending())
            await entered.wait()
            later = group.create_task(wire.dead("during-report", customer="late"))
            await committed.wait()
            snapshot = await wire.journal()
            assert [(entry.kind, entry.key) for _, entry in snapshot if entry.kind == "batch"] == [
                ("batch", batch.key)
            ]
            [fresh] = [entry for _, entry in snapshot if entry.kind == "event" and entry.label == "late"]
            assert wire.mail[-1] == report and fresh.text not in report
            wire.smtp_gate = None
            release.set()
    assert wire.mail == wire.feishu == [event.text, report, report, fresh.text]
    assert (await wire.read(failed)).status == (await wire.read(later.result())).status == Status.DEAD_LETTER
    assert all(entry.kind == "window" for _, entry in await wire.journal())
    wire.restart()
    await wire.alert_service.recover_pending()
    await wire.alert_service.flush_due()
    await wire.dispatcher().dispatch_due()
    assert len(wire.mail) == len(wire.feishu) == 4 and len(wire.sender.calls) == 2


@pytest.mark.parametrize("delivery", ["primary", "fallback", "both-down", "after-commit-error"])
async def test_scanner_counts_only_committed_alert_failures(wire, delivery, monkeypatch, caplog):
    tasks = [await wire.enqueue(uid) for uid in ("started-1", "started-2")]
    async with wire.store.transaction() as repo:
        for task in tasks:
            claim = await repo.claim_task(task.task_id, now_ms=wire.clock.now())
            assert claim and await repo.start_send(claim, now_ms=wire.clock.now())
    wire.clock.ms += 30_000
    monkeypatch.setattr(SQLiteRepositories, "send_owner_alive", lambda self, candidate: False)
    if delivery in {"fallback", "both-down"}:
        wire.http_status = 503
    wire.smtp_down = delivery == "both-down"
    if delivery == "after-commit-error":
        monkeypatch.setattr(wire.alert_service, "after_commit", AsyncMock(side_effect=OSError("token=" + SECRET)))
    scanner = RecoveryScanner(
        wire.store, recover_stale_claim=wire.dispatcher().recover_stale_claim,
        clock_ms=wire.clock.now, wake_dispatcher=asyncio.Event().set,
    )
    failures = 2 if delivery in {"both-down", "after-commit-error"} else 0
    assert await scanner.scan_once() == ScanStats(scanned=2, dead_lettered=2, alert_failures=failures)
    assert await scanner.scan_once() == ScanStats()
    for task in tasks:
        saved = await wire.read(task)
        assert saved.status == Status.DEAD_LETTER and saved.error_reason.startswith("send_outcome_unknown:")
    if delivery == "after-commit-error":
        assert not wire.feishu and not wire.mail
        assert "abcd****1234" in caplog.text and SECRET not in caplog.text
        wire.restart()
        await wire.alert_service.flush_due()
    assert len(wire.feishu) == 1 and wire.feishu[0].startswith("DEAD_LETTER")
    assert wire.mail == (wire.feishu if delivery in {"fallback", "both-down"} else [])
    await wire.dispatcher().dispatch_due()
    assert not wire.sender.calls and not wire.sender.recalls and not wire.sender.edits

