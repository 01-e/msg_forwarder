"""Transactional storage contracts. All timestamps are Unix milliseconds."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal, Protocol

from fwd.domain.models import (
    Customer,
    DeliveryStatus,
    DeliveryTask,
    ForwardRule,
    SenderType,
    SessionStatus,
    SourceChannel,
    SourceMessage,
    TargetSync,
)


class ConfigurationRepository(Protocol):
    async def get_customer(self, customer_id: str) -> Customer | None: ...

    async def get_source(self, source_id: str) -> SourceChannel | None: ...

    async def get_rule(self, rule_id: str) -> ForwardRule | None: ...

    async def list_customers(self) -> Sequence[Customer]:
        """Return all customers in customer_id order, including disabled customers."""
        ...

    async def list_sources(self) -> Sequence[SourceChannel]: ...

    async def list_rules(
        self, *, source_id: str | None = None
    ) -> Sequence[ForwardRule]: ...

    async def save_customer(self, customer: Customer) -> None: ...

    async def save_source_config(self, source: SourceChannel) -> None:
        """Upsert configuration while preserving an existing source's runtime state."""
        ...

    async def save_rule(self, rule: ForwardRule) -> None: ...


class SourceMessageRepository(Protocol):
    async def insert_message(self, message: SourceMessage) -> bool:
        """Return True only for the first insert of this msg_uid."""
        ...

    async def get_message(self, msg_uid: str) -> SourceMessage | None: ...

    async def find_native_message(
        self, source_id: str, native_msg_id: str
    ) -> SourceMessage | None: ...

    async def update_message(self, message: SourceMessage) -> None:
        """Persist an existing message's latest content, state and update time."""
        ...

    async def record_ingestion(
        self, source_id: str, *, source_created_ms: int, ingested_at_ms: int
    ) -> None:
        """Advance the source watermark and last ingestion time monotonically."""
        ...


class DeliveryRepository(Protocol):
    async def insert_task(self, task: DeliveryTask) -> bool:
        """Return False if the idempotency key exists, preserving the original task."""
        ...

    async def get_task(self, task_id: int) -> DeliveryTask | None: ...

    async def tasks_for_message(self, msg_uid: str) -> Sequence[DeliveryTask]: ...

    async def list_due(self, *, now_ms: int, limit: int) -> Sequence[DeliveryTask]:
        """Return pending and due retry candidates in queue order."""
        ...

    async def claim_task(self, task_id: int, *, now_ms: int) -> DeliveryTask | None:
        """Atomically claim a still-eligible task as SENDING and stamp its lock.

        Return the claimed record to the winner and None to a losing caller.
        """
        ...

    async def start_send(self, task: DeliveryTask, *, now_ms: int) -> bool:
        """Fence the original claim and commit STARTED before invoking the sender."""
        ...

    async def renew_send(self, task: DeliveryTask, *, now_ms: int) -> bool:
        """Refresh only this STARTED attempt's lease, preserving its original lock."""
        ...

    def send_owner_alive(self, task: DeliveryTask) -> bool:
        """Keep a started attempt with a live or uninspectable local process owner."""
        ...

    async def list_stale_claims(
        self, *, locked_at_or_before_ms: int, limit: int
    ) -> Sequence[DeliveryTask]:
        """Use the last renewal, falling back to the original lock for legacy rows."""
        ...

    async def transition_task(
        self,
        task: DeliveryTask,
        *,
        expected_status: DeliveryStatus,
        expected_locked_at_ms: int | None,
    ) -> bool:
        """Fence SENDING writes with the task's original token and send phase as well.

        Leaving SENDING clears its lease, token and phase in the same write.
        """
        ...

    async def cancel_backlog(
        self,
        scope: Literal["customer", "rule"],
        scope_id: str,
        *,
        reason: str,
        now_ms: int,
    ) -> int:
        """Cancel PENDING and RETRY_WAIT tasks within the scope. Return the count."""
        ...

    async def list_dead_letters(
        self, *, customer_id: str | None = None, limit: int = 20
    ) -> Sequence[DeliveryTask]: ...


class TargetSyncRepository(Protocol):
    async def get_target_sync(
        self, msg_uid: str, sender_type: SenderType, target_id: str
    ) -> TargetSync | None:
        """None until the target's first mutation. Initial ownership lives on the delivery."""
        ...

    async def queue_target_sync(self, sync: TargetSync) -> bool:
        """Coalesce edits by event time. Recall supersedes edits and is terminal.

        On first mutation, supply the original delivery (if any). Subsequent events
        preserve that link until completion. Use the current revision only for a
        distinct source snapshot at the same millisecond. False means no change.
        """
        ...

    async def list_target_syncs(self, msg_uid: str) -> Sequence[TargetSync]:
        """Include targets with deferred work that have no delivery task yet."""
        ...

    async def list_ready_target_syncs(self, *, limit: int) -> Sequence[TargetSync]:
        """List pending mutations with no active send for their destination."""
        ...

    async def complete_target_sync(
        self, sync: TargetSync, *, delivery_task_id: int | None
    ) -> bool:
        """Acknowledge only the current pending event and point to the resulting delivery."""
        ...


class SessionRepository(Protocol):
    async def get_account_session_status(self, account_id: str) -> SessionStatus | None:
        """Read the latest account-only event, or None if the account has no such event.

        Order by event time, breaking ties by the later event ID.
        """
        ...

    async def record_session_change(
        self,
        *,
        source_id: str | None,
        account_id: str,
        from_status: SessionStatus,
        to_status: SessionStatus,
        offline_since_ms: int | None,
        reason: str,
        created_at_ms: int,
    ) -> None:
        """Persist the channel state and its session event together."""
        ...


class SystemMetaRepository(Protocol):
    async def config_version(self) -> int: ...

    async def increment_config_version(self, *, now_ms: int) -> int:
        """Atomically increment and return the new version."""
        ...

    async def is_globally_paused(self) -> bool: ...

    async def set_globally_paused(self, paused: bool, *, now_ms: int) -> None: ...


@dataclass(frozen=True, slots=True)
class PendingAlert:
    alert_id: int
    created_at_ms: int
    redacted_text: str


class PendingAlertRepository(Protocol):
    async def append_alert(self, *, redacted_text: str, created_at_ms: int) -> None: ...

    async def list_pending_alerts(self) -> Sequence[PendingAlert]: ...

    async def acknowledge_alerts(self, alert_ids: Sequence[int]) -> None:
        """Remove only the alerts included in a successfully delivered summary."""
        ...


class Repositories(
    ConfigurationRepository,
    SourceMessageRepository,
    DeliveryRepository,
    TargetSyncRepository,
    SessionRepository,
    SystemMetaRepository,
    PendingAlertRepository,
    Protocol,
):
    """Repository operations bound to the same transaction."""


class RepositoryStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[Repositories]:
        """Commit on clean exit or roll back all operations on exceptional exit."""
        ...
