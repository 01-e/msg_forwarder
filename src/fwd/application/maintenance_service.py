"""Schedule maintenance against transaction-scoped facts and independently injected I/O."""

import asyncio
import logging
import math
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from datetime import time as wall_time
from typing import Protocol, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fwd.application.alert_service import AlertCategory, AlertEvent, AlertService
from fwd.domain.masking import mask_text
from fwd.domain.models import (
    DeliveryStatus,
    DispatchMode,
    EnableStatus,
    SessionStatus,
    SourceChannel,
)
from fwd.ports.repositories import PendingAlertRepository

_LOG = logging.getLogger(__name__)
_HOUR = 3_600_000
_DAY = 24 * _HOUR
_WEEK = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_WINDOW = re.compile(r"([A-Z]{3})(?:-([A-Z]{3}))? (\d{2}:\d{2})-(\d{2}:\d{2})")
_T = TypeVar("_T")


def _shanghai() -> tzinfo:
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=8), "Asia/Shanghai")


def _warn(operation: str, exc: Exception) -> None:
    _LOG.warning("%s", mask_text(f"{operation}: {exc}"))


@dataclass(frozen=True)
class ReportDelivery:
    created_at_ms: int
    status: DeliveryStatus
    dispatch_mode: DispatchMode
    source_created_ms: int
    delivered_at_ms: int | None


@dataclass(frozen=True)
class SessionChange:
    created_at_ms: int
    source_id: str | None
    account_id: str
    from_status: SessionStatus
    to_status: SessionStatus


@dataclass(frozen=True)
class ReportFacts:
    deliveries: Mapping[int, ReportDelivery]  # One current row per task_id.
    sessions: Sequence[SessionChange]


@dataclass(frozen=True)
class SourceFacts:
    channel: SourceChannel
    enabled_or_recovered_at_ms: int | None = None


class MaintenanceRepository(PendingAlertRepository, Protocol):
    async def read_report_facts(
        self, start_ms: int, end_ms: int, week_start_ms: int
    ) -> ReportFacts: ...
    async def list_source_ids(self) -> Sequence[str]: ...
    async def read_source_facts(self, source_id: str) -> SourceFacts | None: ...
    async def get_checkpoint(self, name: str, scope: str) -> int | None: ...
    async def set_checkpoint(self, name: str, scope: str, value: int) -> None: ...


class MaintenanceStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[MaintenanceRepository]:
        """Serialize checkpoint read/modify/write and alert recording. Roll back on exception."""
        ...


@dataclass(frozen=True)
class CleanupCounts:
    deleted: int = 0
    skipped: int = 0
    failed: int = 0


@dataclass(frozen=True)
class CleanupStats:
    media: CleanupCounts = CleanupCounts()
    history: CleanupCounts = CleanupCounts()


class MaintenanceIO(Protocol):
    async def sample_resources(self) -> tuple[float, float]:
        """Host memory and configured data-volume usage, in percent."""
        ...

    async def list_media_candidates(
        self, cutoff_ms: int, batch_size: int
    ) -> Sequence[str]: ...
    async def delete_media_if_safe(
        self, candidate: str, cutoff_ms: int, batch_size: int
    ) -> bool:
        """Recheck cache root, references, pending mutations/replays and terminal age at removal."""
        ...

    async def prune_history(self, cutoff_ms: int, batch_size: int) -> CleanupCounts:
        """Prune eligible history in FK order, preserving live ownership, dedup and recovery state."""
        ...


@dataclass
class MaintenanceStats:
    report_generated: bool = False
    silent_alerts: int = 0
    resource_alerts: int = 0
    cleanup: CleanupStats = field(default_factory=CleanupStats)
    failed_steps: list[str] = field(default_factory=list)


def _daily_text(day: date, facts: ReportFacts, start: int, end: int, week: int) -> str:
    counts: Counter[DeliveryStatus] = Counter()
    delays: list[int] = []
    negative = 0
    for task in facts.deliveries.values():
        if (
            not start <= task.created_at_ms < end
            or task.status == DeliveryStatus.CANCELLED
        ):
            continue
        counts[task.status] += 1
        if (
            task.dispatch_mode == DispatchMode.PARALLEL
            and task.delivered_at_ms is not None
            and task.status in (DeliveryStatus.SUCCESS, DeliveryStatus.DEGRADED)
        ):
            delay = task.delivered_at_ms - task.source_created_ms
            if delay < 0:
                negative += 1
            else:
                delays.append(delay)
    delays.sort()
    p95 = f"{delays[(95 * len(delays) - 1) // 100]} ms" if delays else "—"
    total = counts.total()
    dead = counts[DeliveryStatus.DEAD_LETTER]
    loss = f"{dead / total:.2%}" if total else "—（无应发）"
    pending = sum(
        counts[s]
        for s in (
            DeliveryStatus.PENDING,
            DeliveryStatus.SENDING,
            DeliveryStatus.RETRY_WAIT,
        )
    )
    outages = sum(
        1
        for e in facts.sessions
        if week <= e.created_at_ms < end
        and e.source_id is None
        and e.account_id
        and e.from_status != SessionStatus.OFFLINE_ALERTED
        and e.to_status == SessionStatus.OFFLINE_ALERTED
    )
    return (
        f"{day.isoformat()} 健康日报\n应发 {total}，成功 {counts[DeliveryStatus.SUCCESS]}，"
        f"降级 {counts[DeliveryStatus.DEGRADED]}，死信 {dead}，在途 {pending}，漏发率 {loss}\n"
        f"并行 P95 {p95}，有效样本 {len(delays)}，负时差无效样本 {negative}\n"
        f"近 7 日账号掉线 {outages} 次"
    )


def _window_start(pattern: str, local: datetime) -> int | None:
    match = _WINDOW.fullmatch(pattern)
    if match is None:
        raise ValueError("unsupported active_window")
    first, last, begin, finish = match.groups()
    first_day, last_day = _WEEK.index(first), _WEEK.index(last or first)
    start, end = wall_time.fromisoformat(begin), wall_time.fromisoformat(finish)
    if start >= end:
        raise ValueError("active_window must fit within one day")
    days_since_start = (local.weekday() - first_day) % 7
    if days_since_start > (last_day - first_day) % 7 or not start <= local.time() < end:
        return None
    return int(datetime.combine(local.date(), start, local.tzinfo).timestamp() * 1000)


def validate_active_window(pattern: str) -> None:
    """Raise ValueError unless the silence monitor can evaluate ``pattern``."""
    _window_start(pattern, datetime(2000, 1, 3))


class MaintenanceService:
    def __init__(
        self,
        store: MaintenanceStore,
        alerts: AlertService,
        io: MaintenanceIO,
        *,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        business_tz: tzinfo | None = None,
        report_time: wall_time = wall_time(9),
        batch_size: int = 100,
        poll_interval: float = 60.0,
    ) -> None:
        if batch_size < 1 or not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("batch_size and poll_interval must be positive")
        self._store, self._alerts, self._io = store, alerts, io
        self._clock = clock_ms
        self._tz = _shanghai() if business_tz is None else business_tz
        self._report_time = report_time
        self._batch = batch_size
        self._interval = poll_interval
        self._next_sample = self._next_cleanup = 0
        self._work = asyncio.Lock()
        self._lifecycle = asyncio.Lock()
        self._stop = asyncio.Event()
        self._runner: asyncio.Task[None] | None = None

    def _local(self, now: int) -> datetime:
        return datetime.fromtimestamp(now / 1000, self._tz)

    async def _record(
        self,
        repo: MaintenanceRepository,
        category: AlertCategory,
        now: int,
        text: str,
        entity: str,
    ) -> str:
        return await self._alerts.record(
            repo,
            AlertEvent(
                category=category,
                occurred_at_ms=now,
                text=mask_text(text),
                entity_key=mask_text(entity),
            ),
        )

    async def run_daily_report_if_due(self) -> bool:
        async with self._work:
            return await self._report(self._clock())

    async def _report(self, now: int) -> bool:
        local = self._local(now)
        if local.time() < self._report_time:
            return False
        today = local.date()
        day = today - timedelta(days=1)
        start, end, week = (
            int(datetime.combine(d, wall_time.min, self._tz).timestamp() * 1000)
            for d in (day, today, today - timedelta(days=7))
        )
        async with self._store.transaction() as repo:
            if await repo.get_checkpoint("daily", day.isoformat()) is not None:
                return False
            facts = await repo.read_report_facts(start, end, week)
            await repo.set_checkpoint("daily", day.isoformat(), now)
            key = await self._record(
                repo,
                AlertCategory.DAILY_REPORT,
                now,
                _daily_text(day, facts, start, end, week),
                day.isoformat(),
            )
        await self._alerts.after_commit(key)
        return True

    async def check_silent_sources(self) -> int:
        async with self._work:
            return await self._sources(self._clock())

    async def _sources(self, now: int) -> int:
        local = self._local(now)
        async with self._store.transaction() as repo:
            source_ids = await repo.list_source_ids()
        emitted = 0
        for source_id in source_ids:
            try:
                key = await self._silent_event(source_id, local, now)
                if key is not None:
                    await self._alerts.after_commit(key)
                    emitted += 1
            except Exception as exc:
                _warn(f"Silent-source check source_id={source_id}", exc)
        return emitted

    async def _silent_event(
        self, source_id: str, local: datetime, now: int
    ) -> str | None:
        async with self._store.transaction() as repo:
            facts = await repo.read_source_facts(source_id)
            if facts is None:
                return None
            src = facts.channel
            observed = await repo.get_checkpoint("source-baseline", src.source_id)
            if (
                src.status != EnableStatus.ENABLED
                or src.session_status != SessionStatus.ONLINE
            ):
                await repo.set_checkpoint("source-inactive", source_id, now)
                return None
            start = _window_start(src.active_window, local)
            threshold = src.silent_alert_hours * _HOUR
            if threshold <= 0:
                raise ValueError("silent_alert_hours must be positive")
            history = max(src.last_msg_at_ms, facts.enabled_or_recovered_at_ms or 0)
            inactive = await repo.get_checkpoint("source-inactive", source_id)
            if inactive is not None and inactive >= 0:
                recovered = facts.enabled_or_recovered_at_ms
                observed = (
                    recovered
                    if recovered is not None and recovered >= inactive
                    else now
                )
                await repo.set_checkpoint("source-baseline", src.source_id, observed)
                # Consume this offline observation even if both transitions share a millisecond.
                await repo.set_checkpoint("source-inactive", source_id, -1)
            elif observed is None and history == 0:
                observed = now
                await repo.set_checkpoint("source-baseline", src.source_id, observed)
            if start is None:
                return None
            baseline = max(start, history, observed or 0)
            scope = f"{local.date().isoformat()}/{src.source_id}"
            count = await repo.get_checkpoint("silent-count", scope) or 0
            previous = await repo.get_checkpoint("silent-last", scope) or 0
            if count >= 2 or now - max(baseline, previous) < threshold:
                return None
            await repo.set_checkpoint("silent-count", scope, count + 1)
            await repo.set_checkpoint("silent-last", scope, now)
            return await self._record(
                repo,
                AlertCategory.SOURCE_SILENT,
                now,
                f"源 {src.source_id} 持续静默，距基线 {(now - baseline) // 60_000} 分钟",
                src.source_id,
            )

    async def check_resources(self) -> int:
        async with self._work:
            return await self._resources(self._clock())

    async def _resources(self, now: int) -> int:
        if now < self._next_sample:
            return 0
        try:
            memory, disk = await self._io.sample_resources()
            if any(
                isinstance(p, bool) or not math.isfinite(p) or not 0 <= p <= 100
                for p in (memory, disk)
            ):
                raise ValueError("invalid resource percentages")
        except Exception as exc:
            _warn("Resource sampling failed", exc)
            self._next_sample = now + 60_000
            return 0
        keys = []
        async with self._store.transaction() as repo:
            for category, value, high, low in (
                (AlertCategory.MEMORY_PRESSURE, memory, 80, 75),
                (AlertCategory.DISK_PRESSURE, disk, 85, 80),
            ):
                active = await repo.get_checkpoint("resource-active", category)
                if active and value <= low:
                    await repo.set_checkpoint("resource-active", category, 0)
                elif not active and value >= high:
                    await repo.set_checkpoint("resource-active", category, 1)
                    keys.append(
                        await self._record(
                            repo,
                            category,
                            now,
                            f"{category.value} 使用率 {value:g}%（阈值 {high}%）",
                            category,
                        )
                    )
        self._next_sample = now + 60_000
        for key in keys:
            await self._alerts.after_commit(key)
        return len(keys)

    async def run_cleanup(self) -> CleanupStats:
        async with self._work:
            return await self._cleanup(self._clock())

    async def _cleanup(self, now: int) -> CleanupStats:
        if now < self._next_cleanup:
            return CleanupStats()
        cutoff = now - _DAY
        deleted = skipped = failed = 0
        try:
            candidates = await self._io.list_media_candidates(cutoff, self._batch)
            for candidate in candidates[: self._batch]:
                try:
                    if await self._io.delete_media_if_safe(
                        candidate, cutoff, self._batch
                    ):
                        deleted += 1
                    else:
                        skipped += 1
                except Exception as exc:
                    failed += 1
                    _warn("Media removal failed", exc)
        except Exception as exc:
            failed += 1
            _warn("Media scan failed", exc)
        try:
            history = await self._io.prune_history(now - 30 * _DAY, self._batch)
        except Exception as exc:
            _warn("History pruning failed", exc)
            history = CleanupCounts(failed=1)
        self._next_cleanup = now + _HOUR
        return CleanupStats(CleanupCounts(deleted, skipped, failed), history)

    async def tick(self) -> MaintenanceStats:
        async with self._work:
            now = self._clock()
            failed: list[str] = []

            async def run(
                name: str, step: Callable[[int], Awaitable[_T]], default: _T
            ) -> _T:
                try:
                    return await step(now)
                except Exception as exc:
                    failed.append(name)
                    _warn(name, exc)
                    return default

            return MaintenanceStats(
                await run("daily_report", self._report, False),
                await run("silent_sources", self._sources, 0),
                await run("resources", self._resources, 0),
                await run("cleanup", self._cleanup, CleanupStats()),
                failed,
            )

    async def start(self) -> None:
        async with self._lifecycle:
            if self._runner is None or self._runner.done():
                self._stop.clear()
                self._runner = asyncio.create_task(self._run())

    async def stop(self) -> None:
        async with self._lifecycle:
            self._stop.set()
            if self._runner is not None:
                try:
                    await asyncio.shield(self._runner)
                finally:
                    if self._runner.done():
                        self._runner = None
            async with self._work:
                pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:
                _warn("Maintenance tick failed", exc)
            try:
                async with asyncio.timeout(self._interval):
                    await self._stop.wait()
            except TimeoutError:
                pass
