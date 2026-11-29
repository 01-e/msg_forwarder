"""Recover expired delivery claims and wake the dispatcher when work is due."""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from fwd.domain.masking import mask_text
from fwd.domain.models import DeliveryStatus, DeliveryTask
from fwd.ports.repositories import RepositoryStore

_STALE_AFTER_MS = 30_000
_LOG = logging.getLogger(__name__)


@dataclass(slots=True)
class ScanStats:
    """scanned counts stale candidates. Alert failures are a subset of dead_lettered."""

    scanned: int = 0
    requeued: int = 0
    dead_lettered: int = 0
    skipped: int = 0
    recovery_errors: int = 0
    alert_failures: int = 0
    dispatcher_woken: bool = False


class _RecoverClaim(Protocol):
    async def __call__(
        self, task: DeliveryTask, *, locked_at_or_before_ms: int
    ) -> tuple[DeliveryStatus, bool] | None: ...


class RecoveryScanner:
    """Use the dispatcher's fenced recovery and a nonblocking wake-up (e.g. Event.set)."""

    def __init__(
        self,
        store: RepositoryStore,
        *,
        recover_stale_claim: _RecoverClaim,
        wake_dispatcher: Callable[[], None],
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        scan_interval: float = 10.0,
    ) -> None:
        self._store = store
        self._recover = recover_stale_claim
        self._wake = wake_dispatcher
        self._now = clock_ms
        self._sleep = sleep
        self._interval = self._validate_interval(scan_interval)
        self._lifecycle = asyncio.Lock()
        self._stop_requested = asyncio.Event()
        self._runner: asyncio.Task[None] | None = None

    async def scan_once(self) -> ScanStats:
        cutoff = self._now() - _STALE_AFTER_MS
        async with self._store.transaction() as repo:
            stale = await repo.list_stale_claims(
                locked_at_or_before_ms=cutoff, limit=-1
            )

        # Each recovery rechecks ownership in its own transaction.
        stats = ScanStats(scanned=len(stale))
        for task in stale:
            try:
                result = await self._recover(task, locked_at_or_before_ms=cutoff)
            except Exception as exc:
                stats.recovery_errors += 1
                _LOG.warning("Recovery failed for task %s: %s", task.task_id, mask_text(str(exc)))
                continue
            if result is None:
                stats.skipped += 1
            else:
                status, alert_failed = result
                if status == DeliveryStatus.PENDING:
                    stats.requeued += 1
                elif status == DeliveryStatus.DEAD_LETTER:
                    stats.dead_lettered += 1
                    stats.alert_failures += int(alert_failed)

        async with self._store.transaction() as repo:
            due = not await repo.is_globally_paused() and await repo.list_due(
                now_ms=self._now(), limit=1
            )
        if due:
            self._wake()
            stats.dispatcher_woken = True
        return stats

    @staticmethod
    def _validate_interval(interval: float) -> float:
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("scan_interval must be finite and positive")
        return interval

    async def start(self) -> None:
        """Start one managed loop and scan immediately."""
        async with self._lifecycle:
            if self._runner is None or self._runner.done():
                self._stop_requested.clear()
                self._runner = asyncio.create_task(self._loop(self._interval, self._stop_requested))

    async def stop(self) -> None:
        """Interrupt the interval wait and let an in-flight scan finish committing."""
        async with self._lifecycle:
            if self._runner is not None:
                self._stop_requested.set()
                await asyncio.shield(self._runner)
                self._runner = None

    async def run(self, *, scan_interval: float | None = None) -> None:
        """Caller-owned loop, stopped by cancelling the caller's task."""
        interval = self._interval if scan_interval is None else self._validate_interval(scan_interval)
        await self._loop(interval, None)

    async def _loop(self, interval: float, stop: asyncio.Event | None) -> None:
        while stop is None or not stop.is_set():
            try:
                await self.scan_once()
            except Exception as exc:
                _LOG.warning("Recovery scan failed: %s", mask_text(str(exc)))
            if stop is None:
                await self._sleep(interval)
            else:
                try:
                    async with asyncio.timeout(interval):
                        await stop.wait()
                except TimeoutError:
                    pass
