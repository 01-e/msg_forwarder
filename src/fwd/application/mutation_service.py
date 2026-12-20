"""Synchronize full source edits and recalls with their original deliveries."""

import asyncio
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from weakref import WeakValueDictionary

from fwd.application.alert_service import AlertCategory, AlertEvent, AlertService
from fwd.application.ingestion_service import DestinationIdentity, route_identity
from fwd.domain.filter_engine import filter_message
from fwd.domain.masking import mask_text
from fwd.domain.models import (
    DeliveryStatus,
    DeliveryTask,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    SenderType,
    SourceMessage,
    SourceState,
    SyncEvent,
    TargetSync,
)
from fwd.ports.repositories import Repositories, RepositoryStore
from fwd.ports.sender_adapter import (
    MutationOutcomeUnknown,
    MutationRejected,
    SenderAdapter,
)
from fwd.ports.source_adapter import EditedMessage

Destination = tuple[SenderType, str]
_LOG = logging.getLogger(__name__)
_QUEUED = {DeliveryStatus.PENDING, DeliveryStatus.RETRY_WAIT}
_DELIVERED = {DeliveryStatus.SUCCESS, DeliveryStatus.DEGRADED}
_WITHDRAWING = "\n[mutation: withdrawal requested]"
_RECALL_BACKOFF_MS = (5_000, 10_000, 20_000)
# Extend the existing withdrawal marker rather than consuming the original
# delivery's retry count. A legacy marker has no recorded failures.
_RECALL_RETRY = re.compile(r"\n\[recall retry: (\d{1,19}) (\d{1,2}) (\d{1,19})\]\Z")


def _withdrawal_state(delivery: DeliveryTask, sync: TargetSync) -> tuple[str, int, int]:
    reason = delivery.error_reason.removesuffix(_WITHDRAWING)
    if reason != delivery.error_reason and (saved := _RECALL_RETRY.search(reason)):
        reason = reason[:saved.start()]
        if int(saved[1]) == sync.revision:
            return reason, int(saved[2]), int(saved[3])
    return reason, 0, 0


@dataclass(frozen=True)
class _Match:
    rule: ForwardRule
    target: ForwardTarget
    message: SourceMessage

    @property
    def rank(self) -> tuple[bool, str]:
        return not self.message.image_assets, self.rule.rule_id


async def _winners(
    repo: Repositories, message: SourceMessage, identify: DestinationIdentity,
    history: Sequence[DeliveryTask], syncs: Sequence[TargetSync],
) -> dict[Destination, _Match]:
    winners: dict[tuple[str, str], _Match] = {}
    source = await repo.get_source(message.source_id)
    if (
        message.source_state == SourceState.RECALLED
        or not source
        or source.status != EnableStatus.ENABLED
    ):
        return {}
    customers = {
        customer.customer_id
        for customer in await repo.list_customers()
        if customer.status == EnableStatus.ENABLED
    }
    for rule in await repo.list_rules(source_id=source.source_id):
        if (
            rule.status != EnableStatus.ENABLED
            or rule.customer_id not in customers
            or message.source_created_ms < rule.effective_start_time_ms
        ):
            continue
        filtered = filter_message(rule, message, source)
        if filtered is None:
            continue
        for target in rule.targets:
            key = identify(target.sender_type, target.target_id)
            match = _Match(rule, target, filtered)
            if key not in winners or match.rank < winners[key].rank:
                winners[key] = match
    # The stored sync and receipt stay bound to the original delivery route.
    # Prefer the latest delivery for this conversation over a newly winning alias.
    routes = {
        identify(sync.sender_type, sync.target_id): (sync.sender_type, sync.target_id)
        for sync in syncs if sync.pending
    }
    routes.update({
        identify(task.sender_type, task.target_id): (task.sender_type, task.target_id)
        for task in history
    })
    return {
        routes.get(key, (match.target.sender_type, match.target.target_id)): match
        for key, match in winners.items()
    }


def _intent(
    message: SourceMessage, key: Destination, match: _Match | None, task_id: int | None, revision: int
) -> TargetSync:
    return TargetSync(
        msg_uid=message.msg_uid,
        sender_type=key[0],
        target_id=key[1],
        delivery_task_id=task_id,
        revision=revision,
        event=SyncEvent(message.source_state.value),
        event_at_ms=message.updated_at_ms,
        winner_rule_id=match.rule.rule_id if match else None,
        winner_customer_id=match.rule.customer_id if match else None,
        winner_account_id=match.target.sender_account_id if match else None,
    )


async def _update_task(repo: Repositories, old: DeliveryTask, new: DeliveryTask) -> None:
    if not await repo.transition_task(
        new, expected_status=old.status, expected_locked_at_ms=old.locked_at_ms
    ):
        raise RuntimeError("Delivery changed inside mutation transaction")


async def _finish(repo: Repositories, sync: TargetSync, task_id: int | None) -> None:
    if not await repo.complete_target_sync(sync, delivery_task_id=task_id):
        raise RuntimeError("Target changed inside mutation transaction")


async def _current_match(
    repo: Repositories, sync: TargetSync, identify: DestinationIdentity,
    history: Sequence[DeliveryTask],
) -> tuple[TargetSync, _Match | None]:
    message = await repo.get_message(sync.msg_uid)
    if message is None:
        raise RuntimeError("Missing mutation source")
    key = sync.sender_type, sync.target_id
    syncs = await repo.list_target_syncs(sync.msg_uid)
    match = (await _winners(repo, message, identify, history, syncs)).get(key)
    desired = _intent(message, key, match, sync.delivery_task_id, sync.revision)
    if desired != sync:
        if not await repo.queue_target_sync(desired):
            raise RuntimeError("Could not update the mutation winner")
        refreshed = await repo.get_target_sync(sync.msg_uid, *key)
        if refreshed is None:
            raise RuntimeError("Missing updated mutation")
        sync = refreshed
    return sync, match


async def _enqueue(
    repo: Repositories, match: _Match, history: Sequence[DeliveryTask], now: int,
    identify: DestinationIdentity, *, replacement: bool = False,
) -> int:
    prefix = f"{match.message.msg_uid}:{match.rule.rule_id}:{match.target.target_id}:"
    destination = identify(match.target.sender_type, match.target.target_id)
    generations = (
        int(task.idempotency_key.rsplit(":", 1)[1])
        for task in history
        if identify(task.sender_type, task.target_id) == destination
        or task.idempotency_key.rpartition(":")[0] == prefix[:-1]
    )
    key = f"{prefix}{max(generations, default=-1) + 1}"
    task = DeliveryTask(
        msg_uid=match.message.msg_uid,
        rule_id=match.rule.rule_id,
        customer_id=match.rule.customer_id,
        target_id=match.target.target_id,
        sender_type=match.target.sender_type,
        sender_account_id=match.target.sender_account_id,
        dispatch_mode=match.rule.dispatch_mode,
        idempotency_key=key,
        created_at_ms=now,
        updated_at_ms=now,
        mark_edit_fallback=replacement and match.rule.mark_edit_fallback,
    )
    if not await repo.insert_task(task):
        raise RuntimeError("Mutation delivery key already exists")
    for saved in await repo.tasks_for_message(task.msg_uid):
        if saved.idempotency_key == key and saved.task_id is not None:
            return saved.task_id
    raise RuntimeError("Missing inserted delivery")


async def _finish_replacement(
    repo: Repositories, sync: TargetSync, match: _Match, task_id: int,
) -> None:
    new_route = match.target.sender_type, match.target.target_id
    if new_route == (sync.sender_type, sync.target_id):
        await _finish(repo, sync, task_id)
        return
    previous = await repo.get_target_sync(sync.msg_uid, *new_route)
    replacement = _intent(match.message, new_route, match, task_id, previous.revision if previous else 0)
    if not await repo.queue_target_sync(replacement):
        raise RuntimeError("Could not move synchronization to replacement route")
    queued = await repo.get_target_sync(sync.msg_uid, *new_route)
    if queued is None:
        raise RuntimeError("Missing replacement synchronization")
    await _finish(repo, queued, task_id)
    await _finish(repo, sync, None)


class MutationService:
    def __init__(
        self,
        store: RepositoryStore,
        *,
        resolve_sender: Callable[[ForwardTarget], SenderAdapter],
        alerts: AlertService,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        identify_destination: DestinationIdentity = route_identity,
    ) -> None:
        self._store = store
        self._sender = resolve_sender
        self._alerts = alerts
        self._now = clock_ms
        self._identify_destination = identify_destination
        self._locks: WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = (
            WeakValueDictionary()
        )

    async def on_edit(self, message: EditedMessage) -> None:
        await self._record(message.source_id, message.native_msg_id, message.updated_at_ms, message)

    async def on_recall(self, *, source_id: str, native_msg_id: str, updated_at_ms: int) -> None:
        await self._record(source_id, native_msg_id, updated_at_ms, None)

    async def _record(
        self,
        source_id: str,
        native_id: str,
        stamp: int,
        edit: EditedMessage | None,
    ) -> None:
        async with self._store.transaction() as repo:
            old = await repo.find_native_message(source_id, native_id)
            if old is None or old.source_state == SourceState.RECALLED:
                return
            if edit is None:
                message = replace(old, source_state=SourceState.RECALLED, updated_at_ms=stamp)
            else:
                if old.source_state == SourceState.EDITED and stamp < old.updated_at_ms:
                    return
                message = replace(
                    old,
                    source_state=SourceState.EDITED,
                    updated_at_ms=stamp,
                    raw_text=edit.raw_text,
                    image_assets=edit.image_assets,
                    msg_type=edit.msg_type,
                    sender_name=edit.sender_name,
                    sender_id=edit.sender_id,
                )
            if message == old:
                return
            await repo.update_message(message)
            history = await repo.tasks_for_message(old.msg_uid)
            syncs = await repo.list_target_syncs(old.msg_uid)
            winners = await _winners(repo, message, self._identify_destination, history, syncs)
            deliveries = {
                (task.sender_type, task.target_id): task.task_id
                for task in history
            }
            existing = {
                (sync.sender_type, sync.target_id): sync
                for sync in syncs
            }
            keys = winners.keys() | deliveries.keys() | existing.keys()
            for key in keys:
                previous = existing.get(key)
                await repo.queue_target_sync(
                    _intent(
                        message,
                        key,
                        winners.get(key),
                        deliveries.get(key),
                        previous.revision if previous else 0,
                    )
                )
        await asyncio.gather(*(self._sync(message.msg_uid, key) for key in keys))

    async def recover_pending(self) -> None:
        """Retry each ready destination once, including deferred sends with a known result."""
        async with self._store.transaction() as repo:
            ready = await repo.list_ready_target_syncs(limit=-1)
        await asyncio.gather(
            *(self._sync(sync.msg_uid, (sync.sender_type, sync.target_id)) for sync in ready)
        )

    async def run(self, *, poll_interval: float = 2.0) -> None:
        while True:
            await self.recover_pending()
            await asyncio.sleep(poll_interval)

    async def _sync(self, uid: str, key: Destination) -> None:
        destination = self._identify_destination(*key)
        async with self._locks.setdefault((uid, *destination), asyncio.Lock()):
            async with self._store.transaction() as repo:
                sync = await repo.get_target_sync(uid, *key)
                if sync is None or not sync.pending:
                    return
                history = await repo.tasks_for_message(uid)
                if any(
                    task.status == DeliveryStatus.SENDING
                    and self._identify_destination(task.sender_type, task.target_id) == destination
                    for task in history
                ):
                    return
                sync, match = await _current_match(repo, sync, self._identify_destination, history)
                delivery = next(
                    (task for task in history if task.task_id == sync.delivery_task_id), None
                )
                if delivery is None or delivery.status not in _DELIVERED:
                    await self._unsent(repo, sync, delivery, match, history)
                    return
                owner = await repo.get_customer(delivery.customer_id)
                if owner is None or owner.status == EnableStatus.DISABLED:
                    await self._replace_delivery(repo, sync, match, history, delivery.task_id)
                    return
            await self._remote(sync, delivery, match)

    async def _unsent(
        self,
        repo: Repositories,
        sync: TargetSync,
        delivery: DeliveryTask | None,
        match: _Match | None,
        history: Sequence[DeliveryTask],
    ) -> None:
        now = self._now()
        if delivery and delivery.status in _QUEUED:
            if (
                match
                and delivery.rule_id == match.rule.rule_id
                and delivery.customer_id == match.rule.customer_id
                and delivery.sender_type == match.target.sender_type
                and delivery.target_id == match.target.target_id
                and delivery.sender_account_id == match.target.sender_account_id
                and delivery.dispatch_mode == match.rule.dispatch_mode
            ):
                await _finish(repo, sync, delivery.task_id)
                return
            await _update_task(
                repo,
                delivery,
                replace(
                    delivery,
                    status=DeliveryStatus.CANCELLED,
                    error_reason=f"source_{sync.event.value.lower()}",
                    locked_at_ms=None,
                    next_retry_at_ms=0,
                    updated_at_ms=now,
                ),
            )
        await self._replace_delivery(repo, sync, match, history, None)

    async def _replace_delivery(
        self, repo: Repositories, sync: TargetSync, match: _Match | None,
        history: Sequence[DeliveryTask], previous_id: int | None, *, replacement: bool = False,
    ) -> None:
        if match is None:
            await _finish(repo, sync, previous_id)
            return
        task_id = await _enqueue(
            repo, match, history, self._now(), self._identify_destination, replacement=replacement,
        )
        await _finish_replacement(repo, sync, match, task_id)

    async def _remote(self, sync: TargetSync, delivery: DeliveryTask, match: _Match | None) -> None:
        original = ForwardTarget(
            target_id=delivery.target_id,
            sender_type=delivery.sender_type,
            sender_account_id=delivery.sender_account_id,
        )
        reason, failures, due = _withdrawal_state(delivery, sync)
        if due and self._now() < due:
            return
        sender = self._sender(original)
        receipt = delivery.downstream_msg_id
        if (
            receipt
            and match
            and match.target.sender_type == original.sender_type
            and match.target.sender_account_id == original.sender_account_id
            and sender.capabilities.supports_inline_edit
            and not delivery.error_reason.endswith(_WITHDRAWING)
        ):
            try:
                await sender.edit(original, receipt, match.message)
            except MutationRejected:
                pass
            except (MutationOutcomeUnknown, OSError):
                return
            else:
                async with self._store.transaction() as repo:
                    await repo.complete_target_sync(sync, delivery_task_id=delivery.task_id)
                return

        async with self._store.transaction() as repo:
            if await repo.get_target_sync(sync.msg_uid, sync.sender_type, sync.target_id) != sync:
                return
            if not delivery.error_reason.endswith(_WITHDRAWING):
                marked = replace(delivery, error_reason=delivery.error_reason + _WITHDRAWING)
                await _update_task(repo, delivery, marked)
                delivery = marked
        unknown = False
        failed = not (receipt and sender.capabilities.supports_recall)
        if receipt and sender.capabilities.supports_recall:
            try:
                # The real-account adapter verifies each signed bubble against
                # the original account/chat and skips existing tombstones.
                await sender.recall(original, receipt)
            except MutationRejected:
                failed = True
            except (MutationOutcomeUnknown, OSError):
                unknown = True
        async with self._store.transaction() as repo:
            if await repo.get_target_sync(sync.msg_uid, sync.sender_type, sync.target_id) != sync:
                return
            now = self._now()
            if unknown and failures < len(_RECALL_BACKOFF_MS):
                due = now + _RECALL_BACKOFF_MS[failures]
                marker = f"\n[recall retry: {sync.revision} {failures + 1} {due}]"
                await _update_task(
                    repo, delivery, replace(delivery, error_reason=reason + marker + _WITHDRAWING)
                )
                return
            failure = "同步撤回失败（结果未确认，已停止重试）" if unknown else "同步撤回失败"
            if failed or unknown:
                reason = (reason + "\n" + failure).strip()
            await _update_task(repo, delivery, replace(delivery, error_reason=reason, updated_at_ms=now))
            if unknown:
                # No replacement on an indeterminate withdrawal. Keep the
                # receipt and commit the terminal state and admin alert together.
                await _finish(repo, sync, delivery.task_id)
            else:
                history = await repo.tasks_for_message(sync.msg_uid)
                sync, match = await _current_match(repo, sync, self._identify_destination, history)
                await self._replace_delivery(
                    repo, sync, match, history, delivery.task_id if failed else None, replacement=True,
                )
                if not failed:
                    return
            event = AlertEvent(
                category=AlertCategory.RECALL_FAILED,
                occurred_at_ms=now,
                customer_id=delivery.customer_id,
                text=mask_text(f"{failure} customer_id={delivery.customer_id} task_id={delivery.task_id}"),
            )
            event_key = await self._alerts.record(repo, event)
        _LOG.warning("%s task_id=%s", failure, delivery.task_id)
        try:
            await self._alerts.after_commit(event_key)
        except Exception as exc:
            _LOG.warning(
                "Committed recall alert processing failed for task %s: %s",
                delivery.task_id, mask_text(str(exc)),
            )
