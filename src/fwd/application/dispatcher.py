"""Dispatch persisted deliveries and record one outcome per claimed task."""

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import NamedTuple

from fwd.application.alert_service import (
    AlertCategory,
    AlertDisposition,
    AlertEvent,
    AlertService,
)
from fwd.application.ingestion_service import DestinationIdentity, route_identity
from fwd.domain.filter_engine import filter_message
from fwd.domain.masking import mask_text
from fwd.domain.models import (
    DeliveryStatus,
    DeliveryTask,
    DispatchMode,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    MessageType,
    SenderType,
    SendPhase,
    SessionStatus,
    SourceMessage,
    SourceState,
)
from fwd.ports.repositories import Repositories, RepositoryStore
from fwd.ports.sender_adapter import (
    SendAccountOffline,
    SenderAdapter,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
    credential_error_summary,
    send_error_summary,
)

_UNKNOWN = "send_outcome_unknown:"
_RENEW_INTERVAL_SECONDS = 10.0
_Lane = tuple[str, str]
_QUEUED = (DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT)
_LOG = logging.getLogger(__name__)


class _CommittedTransition(NamedTuple):
    status: DeliveryStatus
    alert_failed: bool = False


def _lane(task: DeliveryTask, mode: DispatchMode) -> _Lane:
    if task.sender_account_id and (
        task.sender_type == SenderType.FEISHU_REAL_ACCOUNT or mode == DispatchMode.SERIAL_SAFE
    ):
        return ("account", task.sender_account_id)
    if mode == DispatchMode.SERIAL_SAFE:
        return ("serial", task.sender_type.value)
    return (task.sender_type.value, task.target_id)


@dataclass(frozen=True)
class _Attempt:
    task: DeliveryTask
    target: ForwardTarget
    message: SourceMessage
    interval: float


def _payload(message: SourceMessage, sender: SenderAdapter) -> tuple[SourceMessage | None, str]:
    if message.msg_type not in (MessageType.MIXED, MessageType.IMAGE):
        return message, ""
    if not sender.capabilities.supports_image_upload:
        if message.msg_type == MessageType.IMAGE or not message.raw_text:
            return None, "TARGET_CHANNEL_NO_IMAGE_SUPPORT"
        return replace(message, image_assets=(), msg_type=MessageType.TEXT), ""
    available = tuple(
        image
        for image in message.image_assets
        if image.status.strip().lower() == "ok" and image.local_path
    )
    if available and len(available) == len(message.image_assets):
        return message, ""
    if not available and not message.raw_text:
        raise SendRejected("source images unavailable")
    kind = message.msg_type if available else MessageType.TEXT
    return replace(message, image_assets=available, msg_type=kind), "source images unavailable"


async def _authorized_message(
    repo: Repositories,
    task: DeliveryTask,
    rule: ForwardRule,
    target: ForwardTarget,
) -> tuple[SourceMessage | None, str]:
    customer = await repo.get_customer(task.customer_id)
    message = await repo.get_message(task.msg_uid)
    if (
        customer is None
        or (not task.force_replay_flag and EnableStatus.DISABLED in (customer.status, rule.status))
        or rule.customer_id != task.customer_id
        or message is None
        or rule.source_id != message.source_id
        or target not in rule.targets
        or message.source_state == SourceState.RECALLED
        or message.source_created_ms < rule.effective_start_time_ms
    ):
        return None, ""
    source = await repo.get_source(message.source_id)
    if source is None or source.status == EnableStatus.DISABLED:
        return None, ""
    filtered = filter_message(rule, message, source)
    if filtered is not None and task.mark_edit_fallback:
        kind = MessageType.MIXED if filtered.msg_type == MessageType.IMAGE else filtered.msg_type
        text = "[已编辑]\n" + filtered.raw_text if filtered.raw_text else "[已编辑]"
        filtered = replace(filtered, raw_text=text, msg_type=kind)
    reason = "RULE_IMAGE_DISABLED" if message.msg_type == MessageType.IMAGE and not rule.allow_image else ""
    return filtered, reason


async def _write_state(repo: Repositories, old: DeliveryTask, new: DeliveryTask) -> bool:
    return await repo.transition_task(
        new,
        expected_status=old.status,
        expected_locked_at_ms=old.locked_at_ms,
    )


class Dispatcher:
    """One scheduler per daemon. Each active lane has a FIFO consumer."""

    def __init__(
        self,
        store: RepositoryStore,
        *,
        resolve_sender: Callable[[ForwardTarget], SenderAdapter],
        alerts: AlertService,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        identify_destination: DestinationIdentity = route_identity,
    ) -> None:
        self._store = store
        self._sender = resolve_sender
        self._alerts = alerts
        self._now = clock_ms
        self._monotonic = monotonic
        self._sleep = sleep
        self._identify_destination = identify_destination
        self._started = monotonic()
        self._last_send: dict[_Lane, float] = {}
        self._workers: dict[_Lane, asyncio.Task[None]] = {}
        self._draining = False

    async def _schedule(self) -> None:
        for key, worker in tuple(self._workers.items()):
            if worker.done():
                del self._workers[key]
                worker.result()
        async with self._store.transaction() as repo:
            if await repo.is_globally_paused():
                return
            due = await repo.list_due(now_ms=self._now(), limit=-1)
            if not due:
                return
            modes = {rule.rule_id: rule.dispatch_mode for rule in await repo.list_rules()}
        queues: dict[_Lane, list[int]] = defaultdict(list)
        for task in due:
            if task.task_id is not None:
                key = _lane(task, modes.get(task.rule_id, task.dispatch_mode))
                queues[key].append(task.task_id)
        for key, ids in queues.items():
            if key not in self._workers:
                self._workers[key] = asyncio.create_task(self._consume(key, ids))

    async def dispatch_due(self) -> None:
        """Drain currently due work once, including any already-running consumers."""
        await self._schedule()
        await asyncio.gather(*(asyncio.shield(worker) for worker in self._workers.values()))

    async def run(self, *, poll_interval: float = 0.25) -> None:
        """Discover new work while other accounts are waiting or sending."""
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        self._draining = False
        try:
            while True:
                # Finish opening/closing the current store transaction on shutdown.
                scan = asyncio.create_task(self._schedule())
                try:
                    await asyncio.shield(scan)
                finally:
                    await scan
                await self._sleep(poll_interval)
        finally:
            self._draining = True
            await asyncio.gather(*self._workers.values())

    async def _prepare(self, key: _Lane, task_id: int) -> _Attempt | float | None:
        async with self._store.transaction() as repo:
            if await repo.is_globally_paused():
                return None
            task = await repo.get_task(task_id)
            if task is None or task.status not in _QUEUED:
                return None
            rule = await repo.get_rule(task.rule_id)
            target = ForwardTarget(
                target_id=task.target_id,
                sender_type=task.sender_type,
                sender_account_id=task.sender_account_id,
            )
            message, reason = await _authorized_message(repo, task, rule, target) if rule else (None, "")
            now = self._now()
            if not rule or message is None:
                await _write_state(
                    repo,
                    task,
                    replace(
                        task,
                        status=DeliveryStatus.CANCELLED,
                        force_replay_flag=False,
                        next_retry_at_ms=0,
                        error_reason="\n".join(filter(None, (reason, task.error_reason))),
                        updated_at_ms=now,
                    ),
                )
                return None
            if key != _lane(task, rule.dispatch_mode):
                return None  # A configuration change moved this task to another queue.
            if task.sender_account_id:
                session = await repo.get_account_session_status(task.sender_account_id)
                if session not in (None, SessionStatus.ONLINE):
                    return None
            # Task 13 can create a new generation for an edit after a dead letter.
            # A prior unconfirmed delivery to this same destination needs human review.
            destination = self._identify_destination(task.sender_type, task.target_id)
            if any(
                other.task_id != task_id
                and other.status == DeliveryStatus.DEAD_LETTER
                and other.error_reason.startswith(_UNKNOWN)
                and self._identify_destination(other.sender_type, other.target_id) == destination
                for other in await repo.tasks_for_message(task.msg_uid)
            ):
                await _write_state(
                    repo,
                    task,
                    replace(
                        task,
                        status=DeliveryStatus.CANCELLED,
                        force_replay_flag=False,
                        next_retry_at_ms=0,
                        updated_at_ms=now,
                    ),
                )
                return None
            interval = 0.0
            if key[0] == "account" or rule.dispatch_mode == DispatchMode.SERIAL_SAFE:
                interval = max(1.5, rule.serial_interval_ms / 1000)
                # A restarted process may follow a send just before shutdown.
                remaining = self._last_send.get(key, self._started) + interval - self._monotonic()
                if remaining > 0:
                    return remaining
            claimed = await repo.claim_task(task_id, now_ms=now)
            return _Attempt(claimed, target, message, interval) if claimed else None

    async def _consume(self, key: _Lane, ids: Sequence[int]) -> None:
        for task_id in ids:
            if self._draining:
                return
            work = await self._prepare(key, task_id)
            while isinstance(work, float):
                await self._sleep(work)
                if self._draining:
                    return
                work = await self._prepare(key, task_id)
            if work is not None:
                await self._deliver(key, work)

    async def _deliver(self, key: _Lane, work: _Attempt) -> None:
        task = work.task
        status = DeliveryStatus.SUCCESS
        reason = ""
        receipt = None
        offline = False
        try:
            sender = self._sender(work.target)
            message, reason = _payload(work.message, sender)
            if message is None:
                status = DeliveryStatus.CANCELLED
            else:
                async with self._store.transaction() as repo:
                    if not await repo.start_send(task, now_ms=self._now()):
                        return
                task = replace(task, send_phase=SendPhase.STARTED)
                finished = asyncio.Event()
                heartbeat = asyncio.create_task(self._renew_while_sending(task, finished))
                try:
                    receipt = await sender.send(work.target, message)
                finally:
                    if work.interval:
                        self._last_send[key] = self._monotonic()
                    finished.set()
                    await heartbeat
                if not receipt and (
                    sender.capabilities.supports_inline_edit or sender.capabilities.supports_recall
                ):
                    raise SendOutcomeUnknown("missing whole-delivery receipt")
                if reason:
                    status = DeliveryStatus.DEGRADED
        except SendRetryable as exc:
            reason = f"retryable: {send_error_summary(exc)}"
            status = DeliveryStatus.DEAD_LETTER
            if task.retry_count < 3 and not task.force_replay_flag:
                status = DeliveryStatus.RETRY_WAIT
        except SendRejected as exc:
            status, reason = DeliveryStatus.DEAD_LETTER, f"rejected: {send_error_summary(exc)}"
        except SendAccountOffline as exc:
            offline = bool(task.sender_account_id)
            status, reason = DeliveryStatus.PENDING, f"account offline: {send_error_summary(exc)}"
            if not offline:
                status = DeliveryStatus.DEAD_LETTER
        except asyncio.CancelledError:
            await self._finish(task, DeliveryStatus.DEAD_LETTER, _UNKNOWN + " send interrupted", None)
            worker = asyncio.current_task()
            if worker is not None and worker.cancelling():
                raise
            return
        except SendOutcomeUnknown as exc:
            status, reason = DeliveryStatus.DEAD_LETTER, f"{_UNKNOWN} {send_error_summary(exc)}"
        except Exception:
            # An unclassified adapter error cannot prove zero delivery either.
            status, reason = DeliveryStatus.DEAD_LETTER, f"{_UNKNOWN} unclassified adapter failure"
        await self._finish(task, status, mask_text(reason), receipt, offline=offline)

    async def _renew_while_sending(self, task: DeliveryTask, finished: asyncio.Event) -> None:
        while not finished.is_set():
            try:
                await asyncio.wait_for(finished.wait(), timeout=_RENEW_INTERVAL_SECONDS)
            except TimeoutError:
                try:
                    async with self._store.transaction() as repo:
                        if not await repo.renew_send(task, now_ms=self._now()):
                            return
                except Exception:
                    # A failed heartbeat cannot change the outcome of a live send.
                    # Recovery also checks the owner process before taking its claim.
                    continue

    async def recover_stale_claim(
        self, task: DeliveryTask, *, locked_at_or_before_ms: int
    ) -> _CommittedTransition | None:
        """Return the committed PENDING/DEAD_LETTER and alert outcome, or None for a skip."""
        if task.status != DeliveryStatus.SENDING:
            return None
        if task.send_phase == SendPhase.CLAIMED and task.claim_token:
            async with self._store.transaction() as repo:
                current = await self._stale_owner(repo, task, locked_at_or_before_ms)
                if current is not None and await _write_state(
                    repo,
                    current,
                    replace(current, status=DeliveryStatus.PENDING, locked_at_ms=None,
                            updated_at_ms=self._now()),
                ):
                    return _CommittedTransition(DeliveryStatus.PENDING)
            return None
        return await self._finish(
            task,
            DeliveryStatus.DEAD_LETTER,
            _UNKNOWN + " original send outcome unconfirmed",
            None,
            stale_cutoff=locked_at_or_before_ms,
        )

    @staticmethod
    async def _stale_owner(
        repo: Repositories,
        candidate: DeliveryTask,
        cutoff: int,
    ) -> DeliveryTask | None:
        assert candidate.task_id is not None
        current = await repo.get_task(candidate.task_id)
        if (
            current is None
            or current.status != DeliveryStatus.SENDING
            or current.locked_at_ms != candidate.locked_at_ms
            or current.claim_token != candidate.claim_token
            or current.send_phase != candidate.send_phase
            or current.lease_renewed_at_ms != candidate.lease_renewed_at_ms
        ):
            return None
        stamp = current.lease_renewed_at_ms
        if stamp is None:
            stamp = current.locked_at_ms if current.locked_at_ms is not None else current.updated_at_ms
        if stamp > cutoff:
            return None
        if current.send_phase == SendPhase.STARTED and repo.send_owner_alive(current):
            return None
        return current

    async def _finish(
        self,
        task: DeliveryTask,
        status: DeliveryStatus,
        reason: str,
        receipt: str | None,
        *,
        offline: bool = False,
        stale_cutoff: int | None = None,
    ) -> _CommittedTransition | None:
        now = self._now()
        retry = status == DeliveryStatus.RETRY_WAIT
        delivered = status in (DeliveryStatus.SUCCESS, DeliveryStatus.DEGRADED)
        async with self._store.transaction() as repo:
            assert task.task_id is not None
            current = (
                await repo.get_task(task.task_id)
                if stale_cutoff is None
                else await self._stale_owner(repo, task, stale_cutoff)
            )
            if (
                current is None
                or current.status != task.status
                or current.locked_at_ms != task.locked_at_ms
                or current.claim_token != task.claim_token
                or current.send_phase != task.send_phase
            ):
                return None
            # Keep earlier diagnostics (including mutation stage information) private.
            history = "\n".join(filter(None, (reason, current.error_reason)))
            updated = replace(
                current,
                status=status,
                locked_at_ms=None,
                updated_at_ms=now,
                downstream_msg_id=receipt if delivered else None,
                delivered_at_ms=now if delivered else None,
                retry_count=task.retry_count + int(retry),
                next_retry_at_ms=now + 2000 if retry else 0,
                force_replay_flag=task.force_replay_flag and offline,
                error_reason=history,
            )
            if not await _write_state(repo, task, updated):
                return None
            if offline:
                previous = await repo.get_account_session_status(task.sender_account_id)
                await repo.record_session_change(
                    source_id=None,
                    account_id=task.sender_account_id,
                    from_status=previous or SessionStatus.ONLINE,
                    to_status=SessionStatus.OFFLINE_ALERTED,
                    offline_since_ms=now,
                    reason=reason,
                    created_at_ms=now,
                )
                category = AlertCategory.OFFLINE
            elif status == DeliveryStatus.DEAD_LETTER:
                category = AlertCategory.DEAD_LETTER
            elif status == DeliveryStatus.DEGRADED:
                category = AlertCategory.DEGRADED
            else:
                return _CommittedTransition(status)
            entity = f"account:{task.sender_account_id}" if offline else ""
            context = f"{category.value} customer_id={task.customer_id} task_id={task.task_id}"
            if offline:
                context += f" {entity}"
            event = AlertEvent(
                category=category,
                occurred_at_ms=now,
                customer_id=task.customer_id,
                entity_key=entity,
                text=mask_text(f"{context} {reason}"),
            )
            event_key = await self._alerts.record(repo, event)
        try:
            result = await self._alerts.after_commit(event_key)
        except Exception as exc:
            _LOG.warning(
                "Committed alert processing failed for task %s (%s)",
                task.task_id, credential_error_summary(exc) or "details omitted",
            )
            return _CommittedTransition(status, alert_failed=True)
        return _CommittedTransition(status, alert_failed=result == AlertDisposition.PENDING_RECOVERY)
