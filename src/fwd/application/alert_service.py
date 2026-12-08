"""Administrator alert delivery using the existing transactional pending-alert journal."""

import asyncio
import base64
import hashlib
import json
import logging
import math
import time
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from uuid import uuid4

from fwd.domain.masking import mask_text
from fwd.ports.alert_adapter import AlertAdapter
from fwd.ports.repositories import PendingAlert, PendingAlertRepository, RepositoryStore

_LOG = logging.getLogger(__name__)
_PREFIX = "fwd-alert/1 "
_WINDOW_MS = 300_000
_REMINDER_MS = 1_800_000


class AlertCategory(StrEnum):
    DEAD_LETTER = "DEAD_LETTER"
    DEGRADED = "DEGRADED"
    RECALL_FAILED = "RECALL_FAILED"
    OFFLINE = "OFFLINE"
    BACKFILL_SKIPPED = "BACKFILL_SKIPPED"
    SOURCE_SILENT = "SOURCE_SILENT"
    DAILY_REPORT = "DAILY_REPORT"
    MEMORY_PRESSURE = "MEMORY_PRESSURE"
    DISK_PRESSURE = "DISK_PRESSURE"


_GROUPED = {
    AlertCategory.DEAD_LETTER,
    AlertCategory.DEGRADED,
    AlertCategory.RECALL_FAILED,
}


class AlertDisposition(StrEnum):
    DELIVERED = "DELIVERED"
    COALESCED = "COALESCED"
    PENDING_RECOVERY = "PENDING_RECOVERY"


@dataclass(frozen=True, slots=True, kw_only=True)
class AlertEvent:
    category: AlertCategory
    occurred_at_ms: int
    text: str
    customer_id: str = ""
    entity_key: str = ""


def _identity(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class _Entry:
    kind: str
    key: str = ""
    category: str = ""
    scope: str = ""
    label: str = ""
    text: str = ""
    ids: tuple[int, ...] = ()

    def encode(self) -> str:
        # Encode only already-redacted fields. The repository applies mask_text again;
        # escaping a credential inside JSON must never damage structural delimiters.
        data = json.dumps(
            asdict(self), ensure_ascii=False, separators=(",", ":")
        ).encode()
        return _PREFIX + base64.urlsafe_b64encode(data).decode().rstrip("=")

    @classmethod
    def decode(cls, row: PendingAlert) -> "_Entry":
        if row.redacted_text.startswith(_PREFIX):
            payload = row.redacted_text[len(_PREFIX) :]
            try:
                data = json.loads(
                    base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
                )
                data["ids"] = tuple(data["ids"])
                return cls(**data)
            except (ValueError, KeyError, TypeError):
                # An older free-text notification can also begin with our prefix.
                pass
        return cls("legacy", text=mask_text(row.redacted_text))


def pending_alert_preview(row: PendingAlert) -> tuple[str, str] | None:
    """Project a queued notification without exposing journal control records."""
    entry = _Entry.decode(row)
    if entry.kind == "event" and isinstance(entry.category, str) and isinstance(entry.text, str):
        return entry.category, entry.text
    if entry.kind == "legacy":
        if row.redacted_text.startswith(_PREFIX):
            return "", "通知内容无法解析"
        return "", entry.text
    return None


@dataclass(frozen=True)
class _Row:
    id: int
    at: int
    entry: _Entry


class AlertService:
    """One service per daemon. Only record() writes outside the delivery lock."""

    def __init__(
        self,
        store: RepositoryStore,
        *,
        primary: AlertAdapter | None,
        fallback: AlertAdapter | None,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        poll_interval: float = 1.0,
    ) -> None:
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("poll_interval must be finite and positive")
        self._store = store
        self._channels = tuple(channel for channel in (primary, fallback) if channel is not None)
        self._now = clock_ms
        self._interval = poll_interval
        self._lock = asyncio.Lock()
        self._lifecycle = asyncio.Lock()
        self._stopping = asyncio.Event()
        self._emitting = 0
        self._emit_idle = asyncio.Event()
        self._emit_idle.set()
        self._runner: asyncio.Task[None] | None = None

    async def record(self, repo: PendingAlertRepository, event: AlertEvent) -> str:
        """Append to the caller's transaction. Only use the key after it commits."""
        identity = event.customer_id if event.category in _GROUPED else event.entity_key
        if (
            event.category in _GROUPED or event.category == AlertCategory.OFFLINE
        ) and not identity.strip():
            raise ValueError(
                "grouped alerts require customer_id and offline alerts require entity_key"
            )
        entry = _Entry(
            "event",
            uuid4().hex,
            event.category,
            _identity(identity),
            mask_text(identity),
            mask_text(event.text),
        )
        await repo.append_alert(
            redacted_text=entry.encode(), created_at_ms=event.occurred_at_ms
        )
        return entry.key

    async def emit(self, event: AlertEvent) -> AlertDisposition:
        self._emitting += 1
        self._emit_idle.clear()
        try:
            async with self._store.transaction() as repo:
                key = await self.record(repo, event)
            return await self.after_commit(key)
        finally:
            self._emitting -= 1
            if self._emitting == 0:
                self._emit_idle.set()

    async def _rows(self) -> list[_Row]:
        async with self._store.transaction() as repo:
            rows = await repo.list_pending_alerts()
        return [
            _Row(row.alert_id, row.created_at_ms, _Entry.decode(row)) for row in rows
        ]

    async def _change(
        self,
        remove: Sequence[int],
        add: Sequence[tuple[int, _Entry]] = (),
    ) -> list[_Row]:
        """Atomically retire rows and install their successor controls."""
        async with self._store.transaction() as repo:
            await repo.acknowledge_alerts(remove)
            if not add:
                return []
            for at, entry in add:
                await repo.append_alert(redacted_text=entry.encode(), created_at_ms=at)
            # append_alert returns no ID. This write transaction owns the latest IDs.
            last = sorted(
                await repo.list_pending_alerts(), key=lambda row: row.alert_id
            )[-len(add) :]
            return [
                _Row(row.alert_id, at, entry)
                for row, (at, entry) in zip(last, add, strict=True)
            ]

    async def _send(self, body: str) -> bool:
        safe = mask_text(body)
        if not self._channels:
            _LOG.warning("Administrator alert (local only): %s", safe)
            return True
        for name, channel in zip(("primary", "fallback"), self._channels):
            try:
                await channel.send_alert(redacted_text=safe)
            except Exception as exc:
                _LOG.warning(
                    "Administrator alert %s failed: %s", name, mask_text(str(exc))
                )
            else:
                return True
        return False

    async def _deliver(
        self,
        events: Sequence[_Row],
        body: str,
        *,
        retire: Sequence[int] = (),
        control: tuple[int, _Entry] | None = None,
    ) -> tuple[AlertDisposition, _Row | None]:
        ids = [r.id for r in events]
        remove = list(retire)
        add = [control] if control else []
        if await self._send(body):
            remove.extend(ids)
            outcome = AlertDisposition.DELIVERED
        else:
            add.append((self._now(), _Entry("outage", ids=tuple(ids))))
            outcome = AlertDisposition.PENDING_RECOVERY
        stored = await self._change(remove, add)
        return outcome, stored[0] if control else None

    async def _group(
        self,
        events: Sequence[_Row],
        window: _Row | None,
        now: int,
        wanted: str | None,
        failed_keys: set[str],
    ) -> AlertDisposition:
        remaining = deque(events)
        result = AlertDisposition.DELIVERED
        while remaining or window:
            if window is None:
                first = remaining.popleft()
                disposition, window = await self._deliver(
                    [first],
                    first.entry.text,
                    control=(
                        first.at + _WINDOW_MS,
                        replace(first.entry, kind="window", text=""),
                    ),
                )
                if disposition == AlertDisposition.PENDING_RECOVERY:
                    failed_keys.add(first.entry.key)
                if first.entry.key == wanted:
                    result = disposition
                continue
            followers = []
            while remaining and remaining[0].at < window.at:
                followers.append(remaining.popleft())
            includes_wanted = any(r.entry.key == wanted for r in followers)
            expired = now >= window.at or bool(remaining)
            if followers and window.entry.key in failed_keys and self._channels:
                # Events accumulated during a known outage belong to its single report.
                await self._change(
                    [window.id] if expired else [],
                    [(now, _Entry("outage", ids=tuple(r.id for r in followers)))],
                )
                disposition = AlertDisposition.PENDING_RECOVERY
            elif expired and followers:
                body = (
                    f"告警汇总 customer_id={window.entry.label} 类别={window.entry.category} "
                    f"共 {len(followers)} 条\n{followers[0].entry.text}"
                )
                disposition, _ = await self._deliver(
                    followers, body, retire=[window.id]
                )
            else:
                disposition = AlertDisposition.COALESCED
                if expired:
                    await self._change([window.id])
            if includes_wanted:
                result = disposition
            if not expired:
                break
            window = None
        return result

    async def _advance(self, wanted: str | None) -> AlertDisposition:
        rows = await self._rows()
        failed = {
            i for row in rows if row.entry.kind == "outage" for i in row.entry.ids
        }
        failed_keys = {r.entry.key for r in rows if r.id in failed}
        target = next(
            (r for r in rows if r.entry.kind == "event" and r.entry.key == wanted), None
        )
        if wanted is not None:
            if target is None:
                # A previously committed event may already be settled by the worker.
                return AlertDisposition.DELIVERED
            if target.id in failed:
                return AlertDisposition.PENDING_RECOVERY
            rows = [
                r
                for r in rows
                if (r.entry.category, r.entry.scope)
                == (target.entry.category, target.entry.scope)
            ]
        windows = {
            (r.entry.category, r.entry.scope): r
            for r in rows
            if r.entry.kind == "window"
        }
        offline = {r.entry.scope: r for r in rows if r.entry.kind == "offline"}
        groups: dict[tuple[str, str], list[_Row]] = defaultdict(list)
        now = self._now()
        outcome = AlertDisposition.DELIVERED
        events = sorted(
            (r for r in rows if r.entry.kind == "event" and r.id not in failed),
            key=lambda r: (r.at, r.id),
        )
        for row in events:
            e = row.entry
            if e.category in _GROUPED:
                groups[e.category, e.scope].append(row)
                continue
            if e.category == AlertCategory.OFFLINE:
                if e.scope in offline:
                    await self._change([row.id])
                    disposition = AlertDisposition.COALESCED
                else:
                    disposition, state = await self._deliver(
                        [row],
                        e.text,
                        control=(now + _REMINDER_MS, replace(e, kind="offline")),
                    )
                    assert state is not None
                    offline[e.scope] = state
            else:
                disposition, _ = await self._deliver([row], e.text)
            if e.key == wanted:
                outcome = disposition
        for group in dict.fromkeys((*windows, *groups)):
            disposition = await self._group(
                groups[group], windows.get(group), now, wanted, failed_keys
            )
            if target and group == (target.entry.category, target.entry.scope):
                outcome = disposition

        if wanted is None:
            for state in offline.values():
                if state.at <= now:
                    # Persist the reminder before sending. Cancellation leaves a real
                    # event for the next pass, without creating a second reminder.
                    reminder = replace(state.entry, kind="reminder", key=uuid4().hex)
                    new = await self._change(
                        [state.id], [(now + _REMINDER_MS, state.entry), (now, reminder)]
                    )
                    await self._deliver([new[1]], reminder.text)
            for row in rows:
                if row.entry.kind == "reminder" and row.id not in failed:
                    await self._deliver([row], row.entry.text)
        return outcome

    async def after_commit(self, event_key: str) -> AlertDisposition:
        async with self._lock:
            return await self._advance(event_key)

    async def flush_due(self) -> None:
        async with self._lock:
            await self._advance(None)

    async def clear_offline(self, entity_key: str) -> None:
        async with self._lock:
            rows = await self._rows()
            failed = {i for r in rows if r.entry.kind == "outage" for i in r.entry.ids}
            scope = _identity(entity_key)
            await self._change(
                [
                    r.id
                    for r in rows
                    if r.entry.scope == scope
                    and r.entry.category == AlertCategory.OFFLINE
                    and r.entry.kind in {"event", "offline", "reminder"}
                    and r.id not in failed
                ]
            )

    async def recover_pending(self) -> None:
        # An intentionally local installation must preserve past network outages
        # for a future external delivery, without attempting them on each poll.
        if not self._channels:
            return
        async with self._lock:
            rows = await self._rows()
            markers = [r for r in rows if r.entry.kind == "outage"]
            batch_state = next((r for r in rows if r.entry.kind == "batch"), None)
            failed = {i for r in markers for i in r.entry.ids}
            failed.update(r.id for r in rows if r.entry.kind == "legacy")
            snapshot = sorted((r for r in rows if r.id in failed), key=lambda r: r.id)
            if not snapshot:
                return
            ids = [r.id for r in snapshot]
            if batch_state is None:
                # Keep the outage's identifier across failed attempts and restarts;
                # each attempt includes all events known at the time of its snapshot.
                batch = _Entry("batch", key=uuid4().hex)
                [batch_state] = await self._change([], [(self._now(), batch)])
            lines = [f"断网期间异常汇总 批次={batch_state.entry.key} 共 {len(ids)} 条"]
            for row in snapshot:
                lines.append(
                    f"[{row.entry.category or '未分类'}] {row.entry.label} {row.entry.text}"
                )
            if await self._send("\n".join(lines)):
                covered = [r.id for r in markers if failed.issuperset(r.entry.ids)]
                await self._change([*ids, *covered, batch_state.id])

    async def start(self) -> None:
        async with self._lifecycle:
            if self._runner is None or self._runner.done():
                self._stopping.clear()
                self._runner = asyncio.create_task(self._run())

    async def stop(self) -> None:
        async with self._lifecycle:
            self._stopping.set()
            if self._runner is not None:
                await asyncio.shield(self._runner)
                self._runner = None
            await self._emit_idle.wait()
            async with self._lock:
                pass  # Drain a caller-owned send as well.

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.flush_due()
                await self.recover_pending()
            except Exception as exc:
                _LOG.warning(
                    "Administrator alert processing failed: %s", mask_text(str(exc))
                )
            try:
                async with asyncio.timeout(self._interval):
                    await self._stopping.wait()
            except TimeoutError:
                pass
