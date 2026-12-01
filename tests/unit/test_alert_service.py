import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import pytest

from fwd.application.alert_service import AlertCategory as Category
from fwd.application.alert_service import AlertDisposition as Result
from fwd.application.alert_service import AlertEvent, AlertService
from fwd.domain.masking import mask_text
from fwd.ports.repositories import PendingAlert

TOKEN = "abcdPRIVATEtoken1234"
COOKIE = "cookPRIVATEdata5678"
PASSWORD = "passPRIVATEword9012"


@dataclass
class Journal:
    rows: dict[int, PendingAlert] = field(default_factory=dict)
    next_id: int = 1

    async def append_alert(self, *, redacted_text: str, created_at_ms: int) -> None:
        self.rows[self.next_id] = PendingAlert(
            self.next_id, created_at_ms, mask_text(redacted_text)
        )
        self.next_id += 1

    async def list_pending_alerts(self) -> Sequence[PendingAlert]:
        return tuple(self.rows.values())

    async def acknowledge_alerts(self, alert_ids: Sequence[int]) -> None:
        for i in alert_ids:
            del self.rows[i]


class Store:
    def __init__(self) -> None:
        self.data = Journal()
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Journal]:
        async with self.lock:
            working = Journal(self.data.rows.copy(), self.data.next_id)
            yield working
            self.data = working

    def documents(self) -> list[dict[str, object]]:
        result = []
        for row in self.data.rows.values():
            tag, encoded = row.redacted_text.split(" ", 1)
            assert tag == "fwd-alert/1"
            result.append(
                json.loads(
                    base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
                )
            )
        return result


class Channel:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.times: list[float] = []
        self.failure: BaseException | None = None
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None

    async def send_alert(self, *, redacted_text: str) -> None:
        self.times.append(time.monotonic())
        self.calls.append(redacted_text)
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.failure is not None:
            raise self.failure


class Lab:
    def __init__(self) -> None:
        self.ms = 0
        self.store = Store()
        self.primary = Channel()
        self.fallback = Channel()
        self.service = self.new_service()

    def new_service(self) -> AlertService:
        return AlertService(
            self.store,
            primary=self.primary,
            fallback=self.fallback,
            clock_ms=lambda: self.ms,
            poll_interval=0.01,
        )

    def event(
        self,
        text: str,
        category: Category = Category.DEAD_LETTER,
        customer: str = "A",
        entity: str = "",
    ) -> AlertEvent:
        return AlertEvent(
            category=category,
            occurred_at_ms=self.ms,
            text=text,
            customer_id=customer,
            entity_key=entity,
        )


@pytest.fixture
def lab() -> Lab:
    return Lab()


async def test_local_alert_is_logged_once_and_prior_outage_waits_for_a_channel(lab, caplog):
    lab.primary.failure = lab.fallback.failure = OSError("offline")
    await lab.service.emit(lab.event("before restart", Category.DAILY_REPORT))
    pending = lab.store.data.rows.copy()
    caplog.clear()
    local = AlertService(lab.store, primary=None, fallback=None, clock_ms=lambda: lab.ms)
    assert await local.emit(lab.event(f"token={TOKEN}", Category.DAILY_REPORT)) == Result.DELIVERED
    for _ in range(3):
        await local.flush_due()
        await local.recover_pending()
    assert len(caplog.messages) == 1 and "local only" in caplog.messages[0]
    assert TOKEN not in caplog.text and mask_text(f"token={TOKEN}") in caplog.text
    assert lab.store.data.rows == pending
    lab.primary.failure = None
    await lab.service.recover_pending()
    assert not lab.store.data.rows and "before restart" in lab.primary.calls[-1]


@pytest.mark.parametrize("use_primary", [True, False])
async def test_single_channel_delivery(lab, use_primary):
    channel = Channel()
    service = AlertService(lab.store, primary=channel if use_primary else None,
                           fallback=None if use_primary else channel)
    assert await service.emit(lab.event("report", Category.DAILY_REPORT)) == Result.DELIVERED
    assert channel.calls == ["report"] and not lab.store.data.rows


async def test_ac13_first_then_29_at_five_minutes(lab: Lab) -> None:
    for n in range(30):
        lab.ms = 2000 * n
        result = await lab.service.emit(lab.event(f"alert {n}"))
        assert result == (Result.COALESCED if n else Result.DELIVERED)
    lab.ms = 299_999
    await lab.service.flush_due()
    assert lab.primary.calls == ["alert 0"]
    lab.ms = 300_000
    await asyncio.gather(lab.service.flush_due(), lab.service.flush_due())
    first, summary = lab.primary.calls
    assert first == "alert 0" and "共 29 条" in summary
    assert "customer_id=A" in summary and "DEAD_LETTER" in summary
    assert not lab.store.data.rows and not lab.fallback.calls


async def test_group_boundaries_and_isolation(lab: Lab) -> None:
    for text, category, customer in [
        ("first", Category.DEAD_LETTER, "A"),
        ("other customer", Category.DEAD_LETTER, "B"),
        ("degraded", Category.DEGRADED, "A"),
        ("recall", Category.RECALL_FAILED, "A"),
    ]:
        assert (
            await lab.service.emit(lab.event(text, category, customer))
            == Result.DELIVERED
        )
    lab.ms = 299_999
    assert await lab.service.emit(lab.event("last follower")) == Result.COALESCED
    lab.ms += 1
    assert await lab.service.emit(lab.event("next first")) == Result.DELIVERED
    assert lab.primary.calls[:4] == ["first", "other customer", "degraded", "recall"]
    assert "共 1 条" in lab.primary.calls[4] and "last follower" in lab.primary.calls[4]
    assert lab.primary.calls[5:] == ["next first"]
    lab.ms += 300_000
    await lab.service.flush_due()
    assert not lab.store.data.rows and len(lab.primary.calls) == 6


@pytest.mark.parametrize(
    "category",
    [Category.RECALL_FAILED, Category.DEGRADED, Category.DEAD_LETTER, Category.OFFLINE],
)
async def test_requires_group_or_offline_identity(lab: Lab, category: Category) -> None:
    with pytest.raises(ValueError):
        await lab.service.emit(lab.event("invalid", category, customer="  "))
    assert not lab.store.data.rows and not lab.primary.calls


async def test_offline_reminders_by_entity_restart_and_clear(lab: Lab) -> None:
    async def offline(entity: str, customer: str) -> Result:
        return await lab.service.emit(
            lab.event(entity, Category.OFFLINE, customer, entity)
        )

    assert await offline("account:1", "A") == Result.DELIVERED
    assert await offline("account:1", "B") == Result.COALESCED
    assert await offline("source:1", "A") == Result.DELIVERED
    await lab.service.stop()
    lab.service = lab.new_service()
    lab.ms = 1_799_999
    await lab.service.flush_due()
    assert lab.primary.calls == ["account:1", "source:1"]
    lab.ms += 1
    await lab.service.flush_due()
    assert lab.primary.calls == ["account:1", "source:1"] * 2
    await lab.service.clear_offline("source:1")
    lab.ms += 1_800_000
    await lab.service.flush_due()
    assert lab.primary.calls[4:] == ["account:1"]
    await lab.service.clear_offline("account:1")
    lab.ms += 1_800_000
    await lab.service.flush_due()
    assert len(lab.primary.calls) == 5 and not lab.store.data.rows


@pytest.mark.parametrize(
    "category",
    [
        Category.BACKFILL_SKIPPED,
        Category.SOURCE_SILENT,
        Category.DAILY_REPORT,
        Category.MEMORY_PRESSURE,
        Category.DISK_PRESSURE,
    ],
)
async def test_immediate_categories(lab: Lab, category: Category) -> None:
    for text in ("one", "two"):
        assert await lab.service.emit(lab.event(text, category)) == Result.DELIVERED
    assert lab.primary.calls == ["one", "two"] and not lab.fallback.calls
    assert not lab.store.data.rows


async def test_record_rollback_redaction_and_immediate_failover(
    lab: Lab, caplog: pytest.LogCaptureFixture
) -> None:
    text = f"token={TOKEN}\nCookie: session={COOKIE}\npassword={PASSWORD}"
    event = lab.event(text, Category.DAILY_REPORT)
    with pytest.raises(RuntimeError):
        async with lab.store.transaction() as repo:
            await lab.service.record(repo, event)
            raise RuntimeError("rollback")
    assert not lab.store.data.rows and not lab.primary.calls
    async with lab.store.transaction() as repo:
        key = await lab.service.record(repo, event)
    assert not lab.primary.calls
    [saved] = lab.store.documents()
    assert saved["text"] == mask_text(text) and saved["key"] == key
    lab.primary.failure = OSError(text)
    assert await lab.service.after_commit(key) == Result.DELIVERED
    assert lab.primary.calls == lab.fallback.calls == [mask_text(text)]
    assert 0 <= lab.fallback.times[0] - lab.primary.times[0] < 1
    for secret in (TOKEN, COOKIE, PASSWORD):
        assert secret not in caplog.text and secret not in str(saved)
    assert "abcd****1234" in caplog.text and not lab.store.data.rows


@pytest.mark.parametrize("cancel_fallback", [False, True])
async def test_cancel_propagates_and_committed_event_survives(
    lab: Lab, cancel_fallback: bool
) -> None:
    lab.primary.failure = (
        OSError("offline") if cancel_fallback else asyncio.CancelledError()
    )
    lab.fallback.failure = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await lab.service.emit(lab.event("cancel", Category.DAILY_REPORT))
    assert len(lab.primary.calls) == 1 and len(lab.fallback.calls) == int(
        cancel_fallback
    )
    assert len(lab.store.data.rows) == 1
    lab.primary.failure = None
    await lab.service.flush_due()
    assert not lab.store.data.rows


async def test_outage_snapshot_stable_across_restart_and_concurrent_insert(
    lab: Lab,
) -> None:
    lab.primary.failure = lab.fallback.failure = OSError("offline")
    first = lab.event("first failed")
    async with lab.store.transaction() as repo:
        key = await lab.service.record(repo, first)
    [original_id] = lab.store.data.rows
    assert await lab.service.after_commit(key) == Result.PENDING_RECOVERY
    assert await lab.service.emit(lab.event("second failed")) == Result.PENDING_RECOVERY
    assert original_id in lab.store.data.rows
    await lab.service.recover_pending()
    old_batch = lab.primary.calls[-1].split("批次=")[1].split()[0]
    lab.ms = 300_000
    await lab.service.flush_due()
    assert (
        await lab.service.emit(lab.event("direct", Category.DAILY_REPORT))
        == Result.PENDING_RECOVERY
    )
    async with lab.store.transaction() as repo:
        await repo.append_alert(redacted_text="legacy message", created_at_ms=lab.ms)
    await lab.service.stop()
    lab.service = lab.new_service()
    lab.fallback.failure = None
    lab.fallback.release = asyncio.Event()
    lab.fallback.entered.clear()
    sending = asyncio.create_task(lab.service.recover_pending())
    try:
        await asyncio.wait_for(lab.fallback.entered.wait(), 2)
        async with lab.store.transaction() as repo:
            later_key = await lab.service.record(
                repo, lab.event("later", Category.DAILY_REPORT)
            )
        waiting = asyncio.create_task(lab.service.recover_pending())
    finally:
        lab.fallback.release.set()
        await sending
    await waiting
    report = lab.fallback.calls[-1]
    assert f"批次={old_batch} 共 4 条" in report and "[未分类]" in report
    for sample in ("first failed", "second failed", "direct", "legacy message"):
        assert report.count(sample) == 1
    assert "later" not in report and lab.primary.calls[-1] == report
    assert (
        sum(old_batch in s for s in lab.fallback.calls) == 2
    )  # One failed, one successful attempt.
    assert [doc["key"] for doc in lab.store.documents()] == [later_key]
    assert await lab.service.after_commit(later_key) == Result.DELIVERED
    assert not lab.store.data.rows


async def test_failed_window_summary_keeps_only_original_events(lab: Lab) -> None:
    await lab.service.emit(lab.event("delivered"))
    for text in ("second", "third"):
        assert await lab.service.emit(lab.event(text)) == Result.COALESCED
    original_ids = [
        i
        for i, doc in zip(lab.store.data.rows, lab.store.documents())
        if doc["kind"] == "event"
    ]
    lab.primary.failure = lab.fallback.failure = OSError("offline")
    lab.ms = 300_000
    await lab.service.flush_due()
    assert set(original_ids) <= lab.store.data.rows.keys()
    assert (
        len(lab.primary.calls) == 2 and lab.primary.calls[-1] == lab.fallback.calls[-1]
    )
    lab.primary.failure = None
    await lab.service.recover_pending()
    assert (
        "共 2 条" in lab.primary.calls[-1] and "告警汇总" not in lab.primary.calls[-1]
    )
    assert not lab.store.data.rows


async def test_restart_preserves_window_anchor_and_worker_drains(lab: Lab) -> None:
    baseline = asyncio.all_tasks()
    await lab.service.emit(lab.event("first"))
    await lab.service.stop()
    lab.service = lab.new_service()
    lab.ms = 299_999
    assert await lab.service.emit(lab.event("second")) == Result.COALESCED
    await lab.service.stop()
    assert lab.primary.calls == ["first"]
    lab.ms += 1
    lab.primary.entered.clear()
    lab.primary.release = asyncio.Event()
    await asyncio.gather(lab.service.start(), lab.service.start())
    await asyncio.wait_for(lab.primary.entered.wait(), 2)
    stopping = asyncio.create_task(lab.service.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    lab.primary.release.set()
    await asyncio.wait_for(asyncio.gather(stopping, lab.service.stop()), 2)
    assert "共 1 条" in lab.primary.calls[-1] and len(lab.primary.calls) == 2
    assert not lab.store.data.rows and asyncio.all_tasks() == baseline


async def test_after_commit_and_flush_compete_for_one_event(lab: Lab) -> None:
    async with lab.store.transaction() as repo:
        key = await lab.service.record(
            repo, lab.event("only once", Category.DAILY_REPORT)
        )
    await asyncio.gather(
        lab.service.after_commit(key),
        lab.service.flush_due(),
        lab.service.after_commit(key),
        lab.service.recover_pending(),
    )
    assert lab.primary.calls == ["only once"] and not lab.store.data.rows


async def test_stop_waits_for_emit_waiting_to_record(lab: Lab) -> None:
    async with lab.store.transaction():
        emitting = asyncio.create_task(
            lab.service.emit(lab.event("in flight", Category.DAILY_REPORT))
        )
        await asyncio.sleep(0)
        stopping = asyncio.create_task(lab.service.stop())
        await asyncio.sleep(0)
        assert not stopping.done() and not lab.primary.calls
    result, _ = await asyncio.wait_for(asyncio.gather(emitting, stopping), 2)
    assert result == Result.DELIVERED and lab.primary.calls == ["in flight"]


async def test_legacy_text_starting_with_format_prefix(lab: Lab) -> None:
    async with lab.store.transaction() as repo:
        await repo.append_alert(
            redacted_text="fwd-alert/1 old message", created_at_ms=0
        )
    await lab.service.recover_pending()
    assert "未分类" in lab.primary.calls[0] and "old message" in lab.primary.calls[0]
    assert not lab.store.data.rows
