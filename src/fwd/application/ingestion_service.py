"""Ingest new source events and persist their initial deliveries atomically."""

import time
from collections.abc import Callable, Sequence

from fwd.domain.filter_engine import filter_message
from fwd.domain.formatter import format_card, format_quote, format_text
from fwd.domain.models import (
    DeliveryTask,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    MessageType,
    SenderType,
    SourceChannel,
    SourceMessage,
)
from fwd.ports.repositories import RepositoryStore
from fwd.ports.source_adapter import IncomingMessage

DestinationIdentity = Callable[[SenderType, str], tuple[str, str]]


def route_identity(sender_type: SenderType, target_id: str) -> tuple[str, str]:
    return sender_type.value, target_id


def _normalize(
    event: IncomingMessage, now_ms: int, record_skip: Callable[[str], None],
) -> SourceMessage | None:
    kind = event.msg_type
    if kind == "FILE":
        record_skip("attachment_skipped")
        return None
    if kind == "CARD":
        text = format_card(event.card_title, event.card_summary, event.card_link)
        if text is None:
            record_skip("empty_card_skipped")
            return None
        kind = MessageType.CARD_DOWNGRADED
    elif kind == "QUOTE":
        text = format_quote(event.quoted_text, event.raw_text)
        kind = MessageType.QUOTE_DOWNGRADED
    else:
        text = format_text(event.raw_text)
    return SourceMessage(
        source_id=event.source_id, msg_uid=event.msg_uid, native_msg_id=event.native_msg_id,
        sender_id=event.sender_id, sender_name=event.sender_name, msg_type=kind,
        raw_text=text, image_assets=event.image_assets, source_created_ms=event.source_created_ms,
        ingested_at_ms=now_ms, updated_at_ms=now_ms,
    )


def _winning_targets(
    message: SourceMessage, source: SourceChannel, rules: Sequence[ForwardRule],
    identify_destination: DestinationIdentity,
) -> dict[tuple[str, str], tuple[ForwardRule, ForwardTarget]]:
    matches: list[tuple[bool, ForwardRule]] = []
    for rule in rules:
        filtered = filter_message(rule, message, source)
        if filtered is not None:
            matches.append((bool(filtered.image_assets), rule))

    winners: dict[tuple[str, str], tuple[ForwardRule, ForwardTarget]] = {}
    for _, rule in sorted(matches, key=lambda match: (not match[0], match[1].rule_id)):
        for target in rule.targets:
            key = identify_destination(target.sender_type, target.target_id)
            winners.setdefault(key, (rule, target))
    return winners


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class IngestionService:
    def __init__(
        self, store: RepositoryStore, *, record_skip: Callable[[str], None],
        clock_ms: Callable[[], int] = _now_ms,
        identify_destination: DestinationIdentity = route_identity,
    ) -> None:
        self._store = store
        self._clock_ms = clock_ms
        self._record_skip = record_skip
        self._identify_destination = identify_destination

    async def on_message(self, message: IncomingMessage) -> None:
        async with self._store.transaction() as repo:
            source = await repo.get_source(message.source_id)
            if source is None or source.status != EnableStatus.ENABLED:
                return
            if message.sender_id in source.own_account_ids:
                return
            enabled_customers = {
                customer.customer_id for customer in await repo.list_customers()
                if customer.status == EnableStatus.ENABLED
            }
            rules = [
                rule for rule in await repo.list_rules(source_id=message.source_id)
                if rule.status == EnableStatus.ENABLED and rule.customer_id in enabled_customers
                and message.source_created_ms >= rule.effective_start_time_ms
            ]
            if not rules:
                return
            now = self._clock_ms()
            source_message = _normalize(message, now, self._record_skip)
            if source_message is None or not await repo.insert_message(source_message):
                return
            await repo.record_ingestion(
                source.source_id, source_created_ms=message.source_created_ms, ingested_at_ms=now,
            )
            winners = _winning_targets(source_message, source, rules, self._identify_destination)
            for rule, target in winners.values():
                task = DeliveryTask(
                    msg_uid=message.msg_uid, rule_id=rule.rule_id, customer_id=rule.customer_id,
                    target_id=target.target_id, sender_type=target.sender_type,
                    sender_account_id=target.sender_account_id, dispatch_mode=rule.dispatch_mode,
                    idempotency_key=f"{message.msg_uid}:{rule.rule_id}:{target.target_id}:0",
                    created_at_ms=now, updated_at_ms=now,
                )
                if not await repo.insert_task(task):
                    raise ValueError("Initial delivery key already belongs to a stored task")
