import asyncio
import multiprocessing
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import pytest
from test_dispatcher import RECEIPT, SECRET, Lab, _exit_after_start, failed_event

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositories, SQLiteRepositoryStore
from fwd.application.alert_service import AlertCategory
from fwd.application.recovery_scanner import RecoveryScanner, ScanStats
from fwd.domain.models import DeliveryStatus as Status
from fwd.domain.models import DeliveryTask, ForwardTarget, SendPhase
from fwd.ports.sender_adapter import SendRetryable

MARKER = "\n[mutation: withdrawal requested]"


@pytest.fixture
def lab(tmp_path: Path) -> Iterator[Lab]:
    with TemporaryDirectory(dir=tmp_path) as directory:
        yield Lab(Path(directory) / "scanner.db")
    assert not list(tmp_path.iterdir())


class Ticks:
    """Let the test release one ten-second sleep after inspecting the previous round."""

    def __init__(self) -> None:
        self.intervals: asyncio.Queue[float] = asyncio.Queue()
        self.resume = asyncio.Event()

    async def sleep(self, seconds: float) -> None:
        self.intervals.put_nowait(seconds)
        await self.resume.wait()
        self.resume.clear()

    async def after_round(self) -> None:
        assert await asyncio.wait_for(self.intervals.get(), 5) == 10.0


async def test_restart_and_periodic_wake_only_due_work(lab: Lab) -> None:
    delivered = await lab.enqueue("already-sent")
    await lab.dispatcher().dispatch_due()
    retry = await lab.enqueue("retry")
    lab.sender.outcomes.append(SendRetryable("temporarily unavailable"))
    await lab.dispatcher().dispatch_due()
    pending = await lab.enqueue("pending")

    dispatcher = lab.dispatcher()
    wake, ticks = asyncio.Event(), Ticks()
    scanner = RecoveryScanner(
        lab.store,
        recover_stale_claim=dispatcher.recover_stale_claim,
        wake_dispatcher=wake.set,
        clock_ms=lab.clock.now,
        sleep=ticks.sleep,
    )
    lab.clock.ms = (await lab.read(retry)).next_retry_at_ms - 1
    runner = asyncio.create_task(scanner.run())
    try:
        await ticks.after_round()
        assert wake.is_set()
        wake.clear()
        await dispatcher.dispatch_due()
        assert (await lab.read(pending)).status == Status.SUCCESS
        assert (await lab.read(retry)).status == Status.RETRY_WAIT
        ticks.resume.set()
        await ticks.after_round()
        assert not wake.is_set()
        lab.clock.ms += 1
        ticks.resume.set()
        await ticks.after_round()
        assert wake.is_set()
        await dispatcher.dispatch_due()
        assert (await lab.read(retry)).status == Status.SUCCESS
        assert (await lab.read(delivered)).downstream_msg_id == RECEIPT
        assert [msg.msg_uid for _, msg, _ in lab.sender.calls] == [
            "already-sent",
            "retry",
            "pending",
            "retry",
        ]
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner


async def test_claimed_at_timeout_requeues_with_marker_and_resumes_once(
    lab: Lab,
) -> None:
    original = await lab.enqueue()
    dispatcher, wake = lab.dispatcher(), asyncio.Event()
    scanner = RecoveryScanner(
        lab.store,
        recover_stale_claim=dispatcher.recover_stale_claim,
        wake_dispatcher=wake.set,
        clock_ms=lab.clock.now,
    )
    assert original.task_id is not None
    async with lab.store.transaction() as repo:
        assert await repo.transition_task(
            replace(original, error_reason=MARKER),
            expected_status=Status.PENDING,
            expected_locked_at_ms=None,
        )
        claim = await repo.claim_task(original.task_id, now_ms=lab.clock.now())
        assert claim and claim.send_phase == SendPhase.CLAIMED
        await repo.set_globally_paused(True, now_ms=lab.clock.now())
    lab.clock.ms += 29_999
    assert await scanner.scan_once() == ScanStats()
    assert (await lab.read(original)) == claim
    lab.clock.ms += 1
    assert await scanner.scan_once() == ScanStats(scanned=1, requeued=1)
    saved = await lab.read(original)
    assert saved.status == Status.PENDING and saved.error_reason == MARKER
    assert (saved.claim_token, saved.locked_at_ms, saved.send_phase, saved.lease_renewed_at_ms) == (
        None, None, None, None
    )
    assert not wake.is_set()
    async with lab.store.transaction() as repo:
        assert not await repo.start_send(claim, now_ms=lab.clock.now())
        await repo.set_globally_paused(False, now_ms=lab.clock.now())
    await scanner.scan_once()
    assert wake.is_set()
    await dispatcher.dispatch_due()
    wake.clear()
    await scanner.scan_once()
    assert not wake.is_set()
    assert (await lab.read(original)).status == Status.SUCCESS
    assert len(lab.sender.calls) == 1 and not lab.alerts


async def test_live_started_send_retains_ownership_and_receipt(lab: Lab) -> None:
    task = await lab.enqueue()
    entered, release, wake = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_send(target: ForwardTarget) -> None:
        entered.set()
        await release.wait()

    lab.sender.on_send = slow_send
    dispatcher = lab.dispatcher()
    scanner = RecoveryScanner(
        lab.store,
        recover_stale_claim=dispatcher.recover_stale_claim,
        wake_dispatcher=wake.set,
        clock_ms=lab.clock.now,
    )
    sending = asyncio.create_task(dispatcher.dispatch_due())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        started = await lab.read(task)
        assert started.send_phase == SendPhase.STARTED
        lab.clock.ms += 10_000
        async with lab.store.transaction() as repo:
            assert await repo.renew_send(started, now_ms=lab.clock.now())
        lab.clock.ms += 9_999
        assert await scanner.scan_once() == ScanStats()
        lab.clock.ms += 20_002
        assert await scanner.scan_once() == ScanStats(scanned=1, skipped=1)
        assert (await lab.read(task)).claim_token == started.claim_token
        assert not wake.is_set()
    finally:
        release.set()
        await sending
    final = await lab.read(task)
    assert (final.status, final.downstream_msg_id) == (Status.SUCCESS, RECEIPT)
    assert len(lab.sender.calls) == 1 and not lab.alerts


@pytest.mark.parametrize(
    "legacy", [False, True], ids=["crashed-process", "unknown-legacy-phase"]
)
async def test_two_scanners_dead_letter_once_without_resending(
    lab: Lab, legacy: bool
) -> None:
    task = await lab.enqueue(customer="token=" + SECRET)
    assert task.task_id is not None
    async with lab.store.transaction() as repo:
        assert await repo.transition_task(
            replace(task, error_reason=MARKER),
            expected_status=Status.PENDING,
            expected_locked_at_ms=None,
        )
    if legacy:
        async with open_database(lab.path) as db:
            await db.execute(
                "UPDATE delivery_tasks SET status=?, locked_at_ms=? WHERE task_id=?",
                (Status.SENDING.value, 10_001, task.task_id),
            )
            await db.commit()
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

    dispatcher, wake = lab.dispatcher(), asyncio.Event()
    barrier = asyncio.Barrier(2)

    async def recover(
        candidate: DeliveryTask, *, locked_at_or_before_ms: int
    ) -> tuple[Status, bool] | None:
        # Both readers see the same stale lease before either can transition it.
        await asyncio.wait_for(barrier.wait(), 5)
        return await dispatcher.recover_stale_claim(
            candidate, locked_at_or_before_ms=locked_at_or_before_ms
        )

    lab.clock.ms = 40_001
    scanners = [
        RecoveryScanner(
            lab.store,
            recover_stale_claim=recover,
            wake_dispatcher=wake.set,
            clock_ms=lab.clock.now,
        )
        for _ in range(2)
    ]
    stats = await asyncio.gather(*(scanner.scan_once() for scanner in scanners))
    assert ScanStats(scanned=1, dead_lettered=1) in stats
    assert ScanStats(scanned=1, skipped=1) in stats
    dead = await lab.read(task)
    assert dead.status == Status.DEAD_LETTER and dead.error_reason.endswith(MARKER)
    assert dead.error_reason.startswith("send_outcome_unknown:")
    assert (
        dead.locked_at_ms,
        dead.claim_token,
        dead.send_phase,
        dead.lease_renewed_at_ms,
    ) == (
        None,
        None,
        None,
        None,
    )
    lab.clock.ms += 30_000
    assert await scanners[0].scan_once() == ScanStats()
    await dispatcher.dispatch_due()
    assert await lab.read(task) == dead
    assert not wake.is_set() and not lab.sender.calls
    (notice,) = lab.alerts
    assert "abcd****1234" in notice and SECRET not in notice and MARKER not in notice


async def test_scan_failure_survives_admin_outage_and_retries_next_round(
    lab: Lab,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await lab.enqueue()
    wake, ticks = asyncio.Event(), Ticks()
    scanner = RecoveryScanner(
        lab.store,
        recover_stale_claim=lab.dispatcher().recover_stale_claim,
        wake_dispatcher=wake.set,
        clock_ms=lab.clock.now,
        sleep=ticks.sleep,
    )
    lab.alerts_unavailable = True
    original = SQLiteRepositories.list_stale_claims

    async def fail(*args: object, **kwargs: object) -> None:
        raise OSError("database unavailable token=" + SECRET)

    monkeypatch.setattr(SQLiteRepositories, "list_stale_claims", fail)
    runner = asyncio.create_task(scanner.run())
    try:
        await ticks.after_round()
        assert not lab.alerts
        assert SECRET not in caplog.text and "abcd****1234" in caplog.text
        async with lab.store.transaction() as repo:
            assert not await repo.list_pending_alerts()
        assert not wake.is_set()
        monkeypatch.setattr(SQLiteRepositories, "list_stale_claims", original)
        ticks.resume.set()
        await ticks.after_round()
        assert wake.is_set() and not lab.sender.calls
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner


async def test_cancelling_during_scan_releases_transaction_and_leaves_no_tasks(
    lab: Lab,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await lab.enqueue()
    entered, wake = asyncio.Event(), asyncio.Event()

    async def hold(repo: SQLiteRepositories, **kwargs: int) -> Sequence[DeliveryTask]:
        await repo.set_globally_paused(True, now_ms=lab.clock.now())
        entered.set()
        await asyncio.Event().wait()
        return ()

    monkeypatch.setattr(SQLiteRepositories, "list_stale_claims", hold)
    scanner = RecoveryScanner(
        lab.store,
        recover_stale_claim=lab.dispatcher().recover_stale_claim,
        wake_dispatcher=wake.set,
        clock_ms=lab.clock.now,
    )
    baseline = asyncio.all_tasks()
    runner = asyncio.create_task(scanner.run())
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runner, 5)
    assert asyncio.all_tasks() == baseline
    async with lab.store.transaction() as repo:
        assert not await repo.is_globally_paused()
    assert not wake.is_set() and not lab.alerts


@pytest.mark.parametrize("change", ["renew", "terminal", "late-heartbeat"])
async def test_scan_skips_candidate_changed_after_read(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    original = await lab.enqueue()
    assert original.task_id is not None
    async with lab.store.transaction() as repo:
        claim = await repo.claim_task(original.task_id, now_ms=lab.clock.now())
        assert claim and await repo.start_send(claim, now_ms=lab.clock.now())
    started = await lab.read(original)
    # Make the snapshot/lease checks the only protection in this race.
    monkeypatch.setattr(SQLiteRepositories, "send_owner_alive", lambda self, task: False)
    observed, proceed = asyncio.Event(), asyncio.Event()
    dispatcher = lab.dispatcher()

    async def recover(
        candidate: DeliveryTask, *, locked_at_or_before_ms: int
    ) -> tuple[Status, bool] | None:
        observed.set()
        await proceed.wait()
        return await dispatcher.recover_stale_claim(
            candidate, locked_at_or_before_ms=locked_at_or_before_ms
        )

    wake = asyncio.Event()
    scanner = RecoveryScanner(lab.store, recover_stale_claim=recover,
                              wake_dispatcher=wake.set, clock_ms=lab.clock.now)
    lab.clock.ms += 40_000
    scanning = asyncio.create_task(scanner.scan_once())
    try:
        await asyncio.wait_for(observed.wait(), 5)
        async with lab.store.transaction() as repo:
            if change == "terminal":
                assert await repo.transition_task(
                    replace(started, status=Status.SUCCESS, downstream_msg_id=RECEIPT,
                            locked_at_ms=None, delivered_at_ms=lab.clock.now()),
                    expected_status=Status.SENDING, expected_locked_at_ms=started.locked_at_ms,
                )
            else:
                stamp = lab.clock.now() if change == "renew" else lab.clock.now() - 30_000
                assert await repo.renew_send(started, now_ms=stamp)
        committed = await lab.read(original)
    finally:
        proceed.set()
        stats = await asyncio.wait_for(scanning, 5)
    assert stats == ScanStats(scanned=1, skipped=1)
    assert await lab.read(original) == committed
    assert not lab.alerts and not lab.sender.calls and not wake.is_set()


async def test_record_and_alert_failures_are_isolated(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken, unknown, safe = [await lab.enqueue(uid) for uid in ("broken", "unknown", "safe")]
    async with lab.store.transaction() as repo:
        for task in (broken, unknown, safe):
            assert task.task_id is not None
            claim = await repo.claim_task(task.task_id, now_ms=lab.clock.now())
            assert claim
            if task == unknown:
                assert await repo.start_send(claim, now_ms=lab.clock.now())

    lab.clock.ms += 30_000
    dispatcher, wake = lab.dispatcher(), asyncio.Event()
    monkeypatch.setattr(SQLiteRepositories, "send_owner_alive", lambda self, task: False)
    lab.alerts_unavailable = True

    async def recover(
        candidate: DeliveryTask, *, locked_at_or_before_ms: int
    ) -> tuple[Status, bool] | None:
        if candidate.task_id == broken.task_id:
            raise OSError("token=" + SECRET)
        return await dispatcher.recover_stale_claim(
            candidate, locked_at_or_before_ms=locked_at_or_before_ms
        )

    scanner = RecoveryScanner(lab.store, recover_stale_claim=recover, wake_dispatcher=wake.set,
                              clock_ms=lab.clock.now, scan_interval=0.01)
    rounds: asyncio.Queue[ScanStats] = asyncio.Queue()
    scan = scanner.scan_once

    async def record_round() -> ScanStats:
        stats = await scan()
        rounds.put_nowait(stats)
        return stats

    monkeypatch.setattr(scanner, "scan_once", record_round)
    await scanner.start()
    try:
        assert await asyncio.wait_for(rounds.get(), 5) == ScanStats(
            scanned=3, requeued=1, dead_lettered=1, recovery_errors=1,
            alert_failures=1, dispatcher_woken=True,
        )
        assert await asyncio.wait_for(rounds.get(), 5) == ScanStats(
            scanned=1, recovery_errors=1, dispatcher_woken=True,
        )
    finally:
        await scanner.stop()
    saved = await lab.read(unknown)
    assert saved.status == Status.DEAD_LETTER
    assert (saved.locked_at_ms, saved.claim_token, saved.lease_renewed_at_ms, saved.send_phase) == (
        None, None, None, None
    )
    assert (await lab.read(safe)).status == Status.PENDING
    assert (await lab.read(broken)).status == Status.SENDING
    assert len(lab.alerts) == 1 and not lab.sender.calls
    assert "Administrator alert primary failed" in caplog.text and "abcd****1234" in caplog.text
    assert SECRET not in caplog.text
    async with lab.store.transaction() as repo:
        event = failed_event(await repo.list_pending_alerts(), AlertCategory.DEAD_LETTER)
        assert [event.text] == lab.alerts


async def test_managed_lifecycle_drains_scan_and_stops_interval_wait(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold() -> ScanStats:
        entered.set()
        await release.wait()
        return ScanStats()

    scanner = RecoveryScanner(lab.store, recover_stale_claim=lab.dispatcher().recover_stale_claim,
                              wake_dispatcher=asyncio.Event().set, scan_interval=3600)
    scan = AsyncMock(side_effect=hold)
    monkeypatch.setattr(scanner, "scan_once", scan)
    baseline = asyncio.all_tasks()
    await scanner.stop()
    await asyncio.gather(scanner.start(), scanner.start())
    await asyncio.wait_for(entered.wait(), 5)
    stopping = asyncio.create_task(scanner.stop())
    try:
        await asyncio.sleep(0)
        assert not stopping.done()
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(stopping, scanner.stop()), 5)
    scan.assert_awaited_once()
    assert asyncio.all_tasks() == baseline
    entered.clear()
    await scanner.start()
    await asyncio.wait_for(entered.wait(), 5)
    await asyncio.wait_for(scanner.stop(), 5)
    assert scan.await_count == 2 and asyncio.all_tasks() == baseline


def _claim_in_child(path: Path, task_id: int) -> None:
    async def claim() -> None:
        async with SQLiteRepositoryStore(path).transaction() as repo:
            assert await repo.claim_task(task_id, now_ms=10_000)
    asyncio.run(claim())


async def test_dead_claim_owner_requeues_without_alert(lab: Lab) -> None:
    task = await lab.enqueue()
    assert task.task_id is not None
    child = multiprocessing.get_context("spawn").Process(
        target=_claim_in_child, args=(lab.path, task.task_id)
    )
    child.start()
    try:
        await asyncio.to_thread(child.join, 10)
        assert child.exitcode == 0
    finally:
        if child.is_alive():
            child.terminate()
            child.join()
        child.close()
    lab.clock.ms = 40_000
    scanner = RecoveryScanner(lab.store, recover_stale_claim=lab.dispatcher().recover_stale_claim,
                              wake_dispatcher=asyncio.Event().set, clock_ms=lab.clock.now)
    assert await scanner.scan_once() == ScanStats(scanned=1, requeued=1, dispatcher_woken=True)
    assert (await lab.read(task)).status == Status.PENDING and not lab.alerts
