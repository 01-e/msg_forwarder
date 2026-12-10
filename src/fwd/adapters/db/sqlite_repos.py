"""SQLite implementation of the transaction-scoped repository ports."""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from typing import Literal, Protocol, cast
from uuid import uuid4

import aiosqlite

from fwd.adapters.db.connection import open_database
from fwd.application.maintenance_service import (
    CleanupCounts,
    ReportDelivery,
    ReportFacts,
    SessionChange,
    SourceFacts,
)
from fwd.domain.masking import mask_text
from fwd.domain.models import (
    Customer,
    DeliveryStatus,
    DeliveryTask,
    DispatchMode,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    ImageAsset,
    MessageType,
    SenderType,
    SendPhase,
    SessionStatus,
    SourceChannel,
    SourceMessage,
    SourceState,
    SourceType,
    SyncEvent,
    TargetSync,
)
from fwd.ports.repositories import PendingAlert, Repositories


class _Process(Protocol):
    def create_time(self) -> float: ...
    def status(self) -> str: ...


class _ProcessProbe(Protocol):
    NoSuchProcess: type[Exception]
    AccessDenied: type[Exception]
    STATUS_ZOMBIE: str

    def Process(self, pid: int) -> _Process: ...


# Only this adapter inspects local OS processes. The psutil wheel has no typing metadata.
_processes = cast(_ProcessProbe, import_module("psutil"))


@lru_cache(maxsize=1)
def _process_identity(pid: int) -> str:
    return f"{pid}:{_processes.Process(pid).create_time()!r}"


_UID_PREFIX = "maintenance/retired-uid/"
_CHECKPOINT_PREFIX = "maintenance/checkpoint/"


@asynccontextmanager
async def _transaction(path: str | Path) -> AsyncIterator[aiosqlite.Connection]:
    async with open_database(path) as connection:
        connection.row_factory = aiosqlite.Row
        async with connection.execute("BEGIN IMMEDIATE"):
            pass
        try:
            yield connection
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise


class SQLiteRepositoryStore:
    def __init__(self, path: str | Path) -> None:
        self._path = path

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Repositories]:
        async with _transaction(self._path) as connection:
            yield SQLiteRepositories(connection)


def _customer(row: aiosqlite.Row) -> Customer:
    return Customer(**{**row, "status": EnableStatus(row["status"])})


def _source(row: aiosqlite.Row) -> SourceChannel:
    fields = dict(row)
    fields["source_type"] = SourceType(row["source_type"])
    fields["status"] = EnableStatus(row["status"])
    fields["session_status"] = SessionStatus(row["session_status"])
    fields["own_account_ids"] = tuple(json.loads(fields.pop("own_account_ids_json")))
    fields["auth_profile_path"] = row["auth_profile_path"] or ""
    return SourceChannel(**fields)


def _rule(row: aiosqlite.Row) -> ForwardRule:
    fields = dict(row)
    fields["status"] = EnableStatus(row["status"])
    fields["dispatch_mode"] = DispatchMode(row["dispatch_mode"])
    fields["allow_image"] = bool(row["allow_image"])
    fields["mark_edit_fallback"] = bool(row["mark_edit_fallback"])
    fields["targets"] = tuple(
        ForwardTarget(
            target_id=item["target_id"],
            sender_account_id=item["sender_account_id"],
            sender_type=SenderType(item["sender_type"]),
        )
        for item in json.loads(fields.pop("target_list_json"))
    )
    for name in ("speaker_whitelist", "speaker_blacklist", "include_keywords", "exclude_keywords"):
        fields[name] = tuple(json.loads(fields.pop(name + "_json")))
    return ForwardRule(**fields)


def _message(row: aiosqlite.Row) -> SourceMessage:
    fields = dict(row)
    fields["msg_type"] = MessageType(row["msg_type"])
    fields["source_state"] = SourceState(row["source_state"])
    fields["sender_id"] = row["sender_id"] or ""
    fields["sender_name"] = row["sender_name"] or ""
    fields["image_assets"] = tuple(
        ImageAsset(**item) for item in json.loads(fields.pop("image_assets_json"))
    )
    return SourceMessage(**fields)


def _message_params(message: SourceMessage) -> dict[str, object]:
    fields = asdict(message)
    fields["image_assets_json"] = json.dumps(fields.pop("image_assets"), ensure_ascii=False)
    return fields


def _task(row: aiosqlite.Row) -> DeliveryTask:
    fields = dict(row)
    fields["send_phase"] = SendPhase(row["send_phase"]) if row["send_phase"] else None
    fields["sender_type"] = SenderType(row["sender_type"])
    fields["dispatch_mode"] = DispatchMode(row["dispatch_mode"])
    fields["status"] = DeliveryStatus(row["status"])
    fields["force_replay_flag"] = bool(row["force_replay_flag"])
    fields["mark_edit_fallback"] = bool(row["mark_edit_fallback"])
    return DeliveryTask(**fields)


def _sync(row: aiosqlite.Row) -> TargetSync:
    fields = dict(row)
    fields["sender_type"] = SenderType(row["sender_type"])
    fields["event"] = SyncEvent(row["event"])
    fields["pending"] = bool(row["pending"])
    return TargetSync(**fields)


class SQLiteRepositories(Repositories):
    """All operations use the connection owned by the surrounding transaction."""

    def __init__(self, connection: aiosqlite.Connection) -> None:
        self._db = connection

    async def _one(self, sql: str, params: tuple[object, ...]) -> aiosqlite.Row | None:
        async with self._db.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def _write(
        self, sql: str, params: tuple[object, ...] | dict[str, object]
    ) -> int:
        async with self._db.execute(sql, params) as cursor:
            return cursor.rowcount

    async def get_customer(self, customer_id: str) -> Customer | None:
        row = await self._one("SELECT * FROM customers WHERE customer_id=?", (customer_id,))
        return _customer(row) if row is not None else None

    async def get_source(self, source_id: str) -> SourceChannel | None:
        row = await self._one("SELECT * FROM source_channels WHERE source_id=?", (source_id,))
        return _source(row) if row is not None else None

    async def get_rule(self, rule_id: str) -> ForwardRule | None:
        row = await self._one("SELECT * FROM forward_rules WHERE rule_id=?", (rule_id,))
        return _rule(row) if row is not None else None

    async def list_customers(self) -> Sequence[Customer]:
        rows = await self._db.execute_fetchall("SELECT * FROM customers ORDER BY customer_id")
        return [_customer(row) for row in rows]

    async def list_sources(self) -> Sequence[SourceChannel]:
        rows = await self._db.execute_fetchall("SELECT * FROM source_channels ORDER BY source_id")
        return [_source(row) for row in rows]

    async def list_rules(self, *, source_id: str | None = None) -> Sequence[ForwardRule]:
        rows = await self._db.execute_fetchall(
            """SELECT * FROM forward_rules
               WHERE :source IS NULL OR source_id=:source ORDER BY rule_id""",
            {"source": source_id},
        )
        return [_rule(row) for row in rows]

    async def save_customer(self, customer: Customer) -> None:
        await self._write(
            """INSERT INTO customers (customer_id, customer_name, status, created_at_ms, updated_at_ms)
               VALUES (:customer_id, :customer_name, :status, :created_at_ms, :updated_at_ms)
               ON CONFLICT(customer_id) DO UPDATE SET
                   customer_name=excluded.customer_name, status=excluded.status,
                   updated_at_ms=excluded.updated_at_ms""",
            asdict(customer),
        )

    async def save_source_config(self, source: SourceChannel) -> None:
        fields = asdict(source)
        fields["own_account_ids_json"] = json.dumps(fields.pop("own_account_ids"), ensure_ascii=False)
        await self._write(
            """INSERT INTO source_channels (
                   source_id, source_type, target_endpoint, auth_profile_path, own_account_ids_json,
                   heartbeat_interval_sec, silent_alert_hours, active_window, session_status,
                   offline_since_ms, last_watermark_ms, last_msg_at_ms, status
               ) VALUES (
                   :source_id, :source_type, :target_endpoint, :auth_profile_path, :own_account_ids_json,
                   :heartbeat_interval_sec, :silent_alert_hours, :active_window, :session_status,
                   :offline_since_ms, :last_watermark_ms, :last_msg_at_ms, :status
               ) ON CONFLICT(source_id) DO UPDATE SET
                   source_type=excluded.source_type, target_endpoint=excluded.target_endpoint,
                   auth_profile_path=excluded.auth_profile_path, own_account_ids_json=excluded.own_account_ids_json,
                   heartbeat_interval_sec=excluded.heartbeat_interval_sec,
                   silent_alert_hours=excluded.silent_alert_hours, active_window=excluded.active_window,
                   status=excluded.status""",
            fields,
        )

    async def save_rule(self, rule: ForwardRule) -> None:
        fields = asdict(rule)
        fields["target_list_json"] = json.dumps(fields.pop("targets"), ensure_ascii=False)
        for name in ("speaker_whitelist", "speaker_blacklist", "include_keywords", "exclude_keywords"):
            fields[name + "_json"] = json.dumps(fields.pop(name), ensure_ascii=False)
        await self._write(
            """INSERT INTO forward_rules (
                   rule_id, customer_id, source_id, target_list_json, speaker_whitelist_json,
                   speaker_blacklist_json, include_keywords_json, exclude_keywords_json, allow_image,
                   mark_edit_fallback, dispatch_mode, serial_interval_ms, effective_start_time_ms, rule_updated_at_ms, status
               ) VALUES (
                   :rule_id, :customer_id, :source_id, :target_list_json, :speaker_whitelist_json,
                   :speaker_blacklist_json, :include_keywords_json, :exclude_keywords_json, :allow_image,
                   :mark_edit_fallback, :dispatch_mode, :serial_interval_ms, :effective_start_time_ms,
                   :rule_updated_at_ms, :status
               ) ON CONFLICT(rule_id) DO UPDATE SET
                   customer_id=excluded.customer_id, source_id=excluded.source_id,
                   target_list_json=excluded.target_list_json, speaker_whitelist_json=excluded.speaker_whitelist_json,
                   speaker_blacklist_json=excluded.speaker_blacklist_json, include_keywords_json=excluded.include_keywords_json,
                   exclude_keywords_json=excluded.exclude_keywords_json, allow_image=excluded.allow_image,
                   mark_edit_fallback=excluded.mark_edit_fallback,
                   dispatch_mode=excluded.dispatch_mode, serial_interval_ms=excluded.serial_interval_ms,
                   effective_start_time_ms=excluded.effective_start_time_ms, rule_updated_at_ms=excluded.rule_updated_at_ms,
                   status=excluded.status""",
            fields,
        )

    async def insert_message(self, message: SourceMessage) -> bool:
        if await self._one("SELECT 1 FROM system_meta WHERE key=?", (_UID_PREFIX + message.msg_uid,)):
            return False
        count = await self._write(
            """INSERT INTO source_messages (
                   msg_uid, source_id, native_msg_id, sender_id, sender_name, msg_type, raw_text,
                   image_assets_json, source_state, source_created_ms, ingested_at_ms, updated_at_ms
               ) VALUES (
                   :msg_uid, :source_id, :native_msg_id, :sender_id, :sender_name, :msg_type, :raw_text,
                   :image_assets_json, :source_state, :source_created_ms, :ingested_at_ms, :updated_at_ms
               ) ON CONFLICT(msg_uid) DO NOTHING""",
            _message_params(message),
        )
        return count == 1

    async def get_message(self, msg_uid: str) -> SourceMessage | None:
        row = await self._one("SELECT * FROM source_messages WHERE msg_uid=?", (msg_uid,))
        return _message(row) if row is not None else None

    async def find_native_message(self, source_id: str, native_msg_id: str) -> SourceMessage | None:
        row = await self._one(
            "SELECT * FROM source_messages WHERE source_id=? AND native_msg_id=?",
            (source_id, native_msg_id),
        )
        return _message(row) if row is not None else None

    async def update_message(self, message: SourceMessage) -> None:
        await self._write(
            """UPDATE source_messages SET sender_id=:sender_id, sender_name=:sender_name,
                   msg_type=:msg_type, raw_text=:raw_text, image_assets_json=:image_assets_json,
                   source_state=:source_state, updated_at_ms=:updated_at_ms
               WHERE msg_uid=:msg_uid""",
            _message_params(message),
        )

    async def record_ingestion(
        self, source_id: str, *, source_created_ms: int, ingested_at_ms: int
    ) -> None:
        await self._write(
            """UPDATE source_channels SET last_watermark_ms=MAX(last_watermark_ms, ?),
                   last_msg_at_ms=MAX(last_msg_at_ms, ?) WHERE source_id=?""",
            (source_created_ms, ingested_at_ms, source_id),
        )

    async def insert_task(self, task: DeliveryTask) -> bool:
        fields = asdict(task)
        fields["error_reason"] = mask_text(task.error_reason)
        count = await self._write(
            """INSERT INTO delivery_tasks (
                   idempotency_key, msg_uid, rule_id, target_id, customer_id, sender_type,
                   sender_account_id, dispatch_mode, status, retry_count, next_retry_at_ms,
                   locked_at_ms, downstream_msg_id, force_replay_flag, error_reason, mark_edit_fallback,
                   created_at_ms, delivered_at_ms, updated_at_ms, send_phase, claim_token, lease_renewed_at_ms
               ) VALUES (
                   :idempotency_key, :msg_uid, :rule_id, :target_id, :customer_id, :sender_type,
                   :sender_account_id, :dispatch_mode, :status, :retry_count, :next_retry_at_ms,
                   :locked_at_ms, :downstream_msg_id, :force_replay_flag, :error_reason, :mark_edit_fallback,
                   :created_at_ms, :delivered_at_ms, :updated_at_ms, :send_phase, :claim_token, :lease_renewed_at_ms
               ) ON CONFLICT(idempotency_key) DO NOTHING""",
            fields,
        )
        return count == 1

    async def get_task(self, task_id: int) -> DeliveryTask | None:
        row = await self._one("SELECT * FROM delivery_tasks WHERE task_id=?", (task_id,))
        return _task(row) if row is not None else None

    async def tasks_for_message(self, msg_uid: str) -> Sequence[DeliveryTask]:
        rows = await self._db.execute_fetchall(
            "SELECT * FROM delivery_tasks WHERE msg_uid=? ORDER BY task_id", (msg_uid,)
        )
        return [_task(row) for row in rows]

    async def list_due(self, *, now_ms: int, limit: int) -> Sequence[DeliveryTask]:
        rows = await self._db.execute_fetchall(
            """SELECT * FROM delivery_tasks
               WHERE (status='PENDING' OR (status='RETRY_WAIT' AND next_retry_at_ms<=?))
                 AND NOT EXISTS (SELECT 1 FROM target_syncs s WHERE s.pending=1
                     AND (s.msg_uid,s.sender_type,s.target_id) =
                         (delivery_tasks.msg_uid,delivery_tasks.sender_type,delivery_tasks.target_id))
               ORDER BY created_at_ms, task_id LIMIT ?""",
            (now_ms, limit),
        )
        return [_task(row) for row in rows]

    async def claim_task(self, task_id: int, *, now_ms: int) -> DeliveryTask | None:
        token = f"{_process_identity(os.getpid())}:{uuid4().hex}"
        count = await self._write(
            """UPDATE delivery_tasks SET status='SENDING', locked_at_ms=?, updated_at_ms=?,
                   send_phase='CLAIMED', claim_token=?, lease_renewed_at_ms=NULL
               WHERE task_id=? AND (status='PENDING' OR (status='RETRY_WAIT' AND next_retry_at_ms<=?))
                 AND NOT EXISTS (SELECT 1 FROM target_syncs s WHERE s.pending=1
                     AND (s.msg_uid,s.sender_type,s.target_id) =
                         (delivery_tasks.msg_uid,delivery_tasks.sender_type,delivery_tasks.target_id))""",
            (now_ms, now_ms, token, task_id, now_ms),
        )
        return await self.get_task(task_id) if count else None

    async def start_send(self, task: DeliveryTask, *, now_ms: int) -> bool:
        count = await self._write(
            """UPDATE delivery_tasks SET send_phase='STARTED', lease_renewed_at_ms=?
               WHERE task_id=? AND status='SENDING' AND send_phase='CLAIMED'
                 AND claim_token=? AND locked_at_ms=?""",
            (now_ms, task.task_id, task.claim_token, task.locked_at_ms),
        )
        return count == 1

    async def renew_send(self, task: DeliveryTask, *, now_ms: int) -> bool:
        count = await self._write(
            """UPDATE delivery_tasks SET lease_renewed_at_ms=MAX(lease_renewed_at_ms, ?)
               WHERE task_id=? AND status='SENDING' AND send_phase='STARTED'
                 AND claim_token=? AND locked_at_ms=?""",
            (now_ms, task.task_id, task.claim_token, task.locked_at_ms),
        )
        return count == 1

    def send_owner_alive(self, task: DeliveryTask) -> bool:
        if task.claim_token is None:
            return False
        pid, birth, _ = task.claim_token.split(":", 2)
        try:
            process = _processes.Process(int(pid))
            return process.create_time() == float(birth) and process.status() != _processes.STATUS_ZOMBIE
        except _processes.NoSuchProcess:
            return False
        except _processes.AccessDenied:
            return True

    async def list_stale_claims(
        self, *, locked_at_or_before_ms: int, limit: int
    ) -> Sequence[DeliveryTask]:
        rows = await self._db.execute_fetchall(
            """SELECT * FROM delivery_tasks WHERE status='SENDING'
                 AND COALESCE(lease_renewed_at_ms, locked_at_ms, updated_at_ms)<=?
               ORDER BY COALESCE(lease_renewed_at_ms, locked_at_ms, updated_at_ms), task_id LIMIT ?""",
            (locked_at_or_before_ms, limit),
        )
        return [_task(row) for row in rows]

    async def transition_task(
        self, task: DeliveryTask, *, expected_status: DeliveryStatus, expected_locked_at_ms: int | None
    ) -> bool:
        fields = asdict(task)
        fields.update(
            expected_status=expected_status,
            expected_lock=expected_locked_at_ms,
            error_reason=mask_text(task.error_reason),
        )
        count = await self._write(
            """UPDATE delivery_tasks SET status=:status, retry_count=:retry_count,
                   next_retry_at_ms=:next_retry_at_ms, locked_at_ms=:locked_at_ms,
                   downstream_msg_id=:downstream_msg_id, force_replay_flag=:force_replay_flag,
                   error_reason=:error_reason, delivered_at_ms=:delivered_at_ms, updated_at_ms=:updated_at_ms,
                   claim_token=CASE WHEN :status='SENDING' THEN claim_token END,
                   send_phase=CASE WHEN :status='SENDING' THEN send_phase END,
                   lease_renewed_at_ms=CASE WHEN :status='SENDING' THEN lease_renewed_at_ms END
               WHERE task_id=:task_id AND status=:expected_status AND locked_at_ms IS :expected_lock
                 AND (:expected_status!='SENDING' OR
                      (claim_token IS :claim_token AND send_phase IS :send_phase))""",
            fields,
        )
        return count == 1

    async def cancel_backlog(
        self, scope: Literal["customer", "rule"], scope_id: str, *, reason: str, now_ms: int
    ) -> int:
        return await self._write(
            """UPDATE delivery_tasks SET status='CANCELLED', error_reason=:reason,
                   updated_at_ms=:now, locked_at_ms=NULL, next_retry_at_ms=0
               WHERE status IN ('PENDING', 'RETRY_WAIT')
                 AND ((:scope='customer' AND customer_id=:id) OR (:scope='rule' AND rule_id=:id))""",
            {"reason": mask_text(reason), "now": now_ms, "scope": scope, "id": scope_id},
        )

    async def get_target_sync(
        self, msg_uid: str, sender_type: SenderType, target_id: str
    ) -> TargetSync | None:
        row = await self._one(
            "SELECT * FROM target_syncs WHERE msg_uid=? AND sender_type=? AND target_id=?",
            (msg_uid, sender_type, target_id),
        )
        return _sync(row) if row is not None else None

    async def list_target_syncs(self, msg_uid: str) -> Sequence[TargetSync]:
        rows = await self._db.execute_fetchall(
            "SELECT * FROM target_syncs WHERE msg_uid=? ORDER BY sender_type, target_id",
            (msg_uid,),
        )
        return [_sync(row) for row in rows]

    async def queue_target_sync(self, sync: TargetSync) -> bool:
        count = await self._write(
            """INSERT INTO target_syncs (
                   msg_uid, sender_type, target_id, delivery_task_id, winner_rule_id,
                   winner_customer_id, winner_account_id, event, event_at_ms, pending, revision
               ) VALUES (:msg_uid, :sender_type, :target_id, :delivery_task_id, :winner_rule_id,
                   :winner_customer_id, :winner_account_id, :event, :event_at_ms, 1, 1)
               ON CONFLICT(msg_uid, sender_type, target_id) DO UPDATE SET
                   winner_rule_id=excluded.winner_rule_id, winner_customer_id=excluded.winner_customer_id,
                   winner_account_id=excluded.winner_account_id, event=excluded.event,
                   event_at_ms=excluded.event_at_ms, pending=1, revision=target_syncs.revision+1
               WHERE target_syncs.event='EDITED' AND (excluded.event='RECALLED'
                   OR excluded.event_at_ms > target_syncs.event_at_ms
                   OR (excluded.event_at_ms=target_syncs.event_at_ms AND target_syncs.revision=:revision))""",
            asdict(sync),
        )
        return count == 1

    async def list_ready_target_syncs(self, *, limit: int) -> Sequence[TargetSync]:
        rows = await self._db.execute_fetchall(
            """SELECT s.* FROM target_syncs s WHERE s.pending=1 AND NOT EXISTS (
                   SELECT 1 FROM delivery_tasks d WHERE d.msg_uid=s.msg_uid
                     AND d.sender_type=s.sender_type AND d.target_id=s.target_id AND d.status='SENDING')
               ORDER BY s.event_at_ms, s.msg_uid, s.sender_type, s.target_id LIMIT ?""",
            (limit,),
        )
        return [_sync(row) for row in rows]

    async def complete_target_sync(self, sync: TargetSync, *, delivery_task_id: int | None) -> bool:
        count = await self._write(
            """UPDATE target_syncs SET pending=0, delivery_task_id=?
               WHERE msg_uid=? AND sender_type=? AND target_id=? AND revision=? AND pending=1
                 AND NOT EXISTS (SELECT 1 FROM delivery_tasks d WHERE d.status='SENDING'
                     AND (d.msg_uid,d.sender_type,d.target_id) =
                         (target_syncs.msg_uid,target_syncs.sender_type,target_syncs.target_id))""",
            (delivery_task_id, sync.msg_uid, sync.sender_type, sync.target_id, sync.revision),
        )
        return count == 1

    async def list_dead_letters(
        self, *, customer_id: str | None = None, limit: int = 20
    ) -> Sequence[DeliveryTask]:
        rows = await self._db.execute_fetchall(
            """SELECT * FROM delivery_tasks WHERE status='DEAD_LETTER'
                 AND (:customer IS NULL OR customer_id=:customer)
               ORDER BY updated_at_ms DESC, task_id DESC LIMIT :limit""",
            {"customer": customer_id, "limit": limit},
        )
        return [_task(row) for row in rows]

    async def list_account_ids(self) -> Sequence[str]:
        rows = await self._db.execute_fetchall(
            """SELECT DISTINCT account_id FROM channel_session_events
               WHERE source_id IS NULL AND trim(account_id) <> '' ORDER BY account_id"""
        )
        return [row[0] for row in rows]

    async def get_account_session_status(self, account_id: str) -> SessionStatus | None:
        row = await self._one(
            """SELECT to_status FROM channel_session_events
               WHERE account_id=? AND source_id IS NULL
               ORDER BY created_at_ms DESC, event_id DESC LIMIT 1""",
            (account_id,),
        )
        return SessionStatus(row["to_status"]) if row is not None else None

    async def record_session_change(
        self, *, source_id: str | None, account_id: str, from_status: SessionStatus,
        to_status: SessionStatus, offline_since_ms: int | None, reason: str, created_at_ms: int,
    ) -> None:
        await self._write(
            """INSERT INTO channel_session_events
                   (source_id, account_id, from_status, to_status, reason, created_at_ms)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (source_id, account_id or None, from_status, to_status, mask_text(reason), created_at_ms),
        )
        if source_id is not None:
            await self._write(
                "UPDATE source_channels SET session_status=?, offline_since_ms=? WHERE source_id=?",
                (to_status, offline_since_ms, source_id),
            )

    async def config_version(self) -> int:
        row = await self._one("SELECT value FROM system_meta WHERE key=?", ("config_version",))
        if row is None:
            raise RuntimeError("Missing config_version in initialized database")
        return int(row["value"])

    async def increment_config_version(self, *, now_ms: int) -> int:
        await self._write(
            "UPDATE system_meta SET value=value+1, updated_at_ms=? WHERE key=?",
            (now_ms, "config_version"),
        )
        return await self.config_version()

    async def is_globally_paused(self) -> bool:
        row = await self._one("SELECT value FROM system_meta WHERE key=?", ("global_paused",))
        if row is None:
            raise RuntimeError("Missing global_paused in initialized database")
        return bool(row["value"])

    async def set_globally_paused(self, paused: bool, *, now_ms: int) -> None:
        await self._write(
            "UPDATE system_meta SET value=?, updated_at_ms=? WHERE key=?",
            (paused, now_ms, "global_paused"),
        )

    async def append_alert(self, *, redacted_text: str, created_at_ms: int) -> None:
        await self._write(
            "INSERT INTO pending_alerts (redacted_text, created_at_ms) VALUES (?, ?)",
            (mask_text(redacted_text), created_at_ms),
        )

    async def list_pending_alerts(self) -> Sequence[PendingAlert]:
        rows = await self._db.execute_fetchall("SELECT * FROM pending_alerts ORDER BY alert_id")
        return [PendingAlert(**dict(row)) for row in rows]

    async def acknowledge_alerts(self, alert_ids: Sequence[int]) -> None:
        async with self._db.executemany(
            "DELETE FROM pending_alerts WHERE alert_id=?", ((alert_id,) for alert_id in alert_ids)
        ):
            pass


class SQLiteMaintenanceRepository(SQLiteRepositories):
    def __init__(self, connection: aiosqlite.Connection, clock_ms: Callable[[], int]) -> None:
        super().__init__(connection)
        self._clock = clock_ms

    async def read_report_facts(self, start_ms: int, end_ms: int, week_start_ms: int) -> ReportFacts:
        rows = await self._db.execute_fetchall(
            """SELECT t.task_id,t.created_at_ms,t.status,t.dispatch_mode,m.source_created_ms,
                      t.delivered_at_ms FROM delivery_tasks t JOIN source_messages m USING(msg_uid)
               WHERE t.created_at_ms>=? AND t.created_at_ms<?""", (start_ms, end_ms),
        )
        deliveries = {
            r[0]: ReportDelivery(r[1], DeliveryStatus(r[2]), DispatchMode(r[3]), r[4], r[5])
            for r in rows
        }
        events = await self._db.execute_fetchall(
            """SELECT created_at_ms,source_id,account_id,from_status,to_status
               FROM channel_session_events WHERE created_at_ms>=? AND created_at_ms<?
               AND source_id IS NULL AND account_id<>'' AND from_status<>to_status
               AND to_status='OFFLINE_ALERTED' ORDER BY created_at_ms,event_id""",
            (week_start_ms, end_ms),
        )
        return ReportFacts(deliveries, [
            SessionChange(r[0], r[1], r[2], SessionStatus(r[3]), SessionStatus(r[4])) for r in events
        ])

    async def list_source_ids(self) -> Sequence[str]:
        rows = await self._db.execute_fetchall("SELECT source_id FROM source_channels ORDER BY source_id")
        return [row[0] for row in rows]

    async def read_source_facts(self, source_id: str) -> SourceFacts | None:
        source = await self.get_source(source_id)
        if source is None:
            return None
        row = await self._one(
            """SELECT MAX(created_at_ms) FROM channel_session_events
               WHERE source_id=? AND to_status='ONLINE' AND from_status<>to_status""", (source_id,),
        )
        return SourceFacts(source, row[0] if row else None)

    @staticmethod
    def _checkpoint(name: str, scope: str) -> str:
        return _CHECKPOINT_PREFIX + json.dumps([name, scope], separators=(",", ":"))

    async def get_checkpoint(self, name: str, scope: str) -> int | None:
        row = await self._one("SELECT value FROM system_meta WHERE key=?", (self._checkpoint(name, scope),))
        return int(row[0]) if row else None

    async def set_checkpoint(self, name: str, scope: str, value: int) -> None:
        await self._write(
            """INSERT INTO system_meta(key,value,updated_at_ms) VALUES (?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at_ms=excluded.updated_at_ms""",
            (self._checkpoint(name, scope), value, self._clock()),
        )

    async def asset_pages(self, batch_size: int) -> AsyncIterator[list[tuple[str, str]]]:
        async with self._db.execute("SELECT msg_uid,image_assets_json FROM source_messages") as cursor:
            while rows := await cursor.fetchmany(batch_size):
                yield [(r[0], r[1]) for r in rows]

    async def _group(self, uid: str) -> aiosqlite.Row:
        row = await self._one(
            """WITH tasks AS (
                 SELECT COUNT(*) AS nt,
                   MAX(status NOT IN ('SUCCESS','DEGRADED','DEAD_LETTER','CANCELLED')
                       OR force_replay_flag OR locked_at_ms IS NOT NULL OR claim_token IS NOT NULL
                       OR send_phase IS NOT NULL OR lease_renewed_at_ms IS NOT NULL) AS busy,
                   MAX(MAX(created_at_ms, updated_at_ms, COALESCE(delivered_at_ms,updated_at_ms))) AS activity,
                   MAX(CASE WHEN status='DEAD_LETTER' THEN MAX(created_at_ms,updated_at_ms) END) AS dead
                 FROM delivery_tasks WHERE msg_uid=?
               ), syncs AS (
                 SELECT COUNT(*) AS ns, MAX(pending) AS pending, MAX(event_at_ms) AS changed
                 FROM target_syncs WHERE msg_uid=?
               )
               SELECT nt+ns+1 AS rows, nt AS deliveries,
                      COALESCE(busy,0) OR COALESCE(pending,0) AS busy, dead,
                      MAX(source_created_ms,ingested_at_ms,updated_at_ms,
                          COALESCE(activity,updated_at_ms),COALESCE(changed,updated_at_ms)) AS latest
               FROM source_messages,tasks,syncs WHERE msg_uid=?""", (uid, uid, uid),
        )
        assert row is not None
        return row

    async def media_reference_ready(self, uid: str, cutoff_ms: int) -> bool:
        group = await self._group(uid)
        dead = group["dead"]
        # The caller supplies the 24-hour cutoff. Dead letters retain 29 additional days.
        return group["deliveries"] > 0 and not group["busy"] and group["latest"] <= cutoff_ms and (
            dead is None or dead < cutoff_ms - 29 * 86_400_000
        )

    async def prune_page(
        self, cutoff: int, budget: int, after: int
    ) -> tuple[CleanupCounts, int]:
        rows = list(await self._db.execute_fetchall(
            """SELECT rowid,msg_uid FROM source_messages WHERE rowid>? AND ingested_at_ms<?
               ORDER BY rowid LIMIT ?""", (after, cutoff, budget),
        ))
        deleted = skipped = spent = 0
        next_after = 0
        for rid, uid in rows:
            next_after = rid
            group = await self._group(uid)
            size = int(group["rows"])
            if group["busy"] or group["latest"] >= cutoff or size + 1 > budget - spent:
                skipped += 1
                continue
            await self._write("INSERT INTO system_meta(key,value,updated_at_ms) VALUES (?,1,?)",
                              (_UID_PREFIX + uid, self._clock()))
            await self._write("DELETE FROM target_syncs WHERE msg_uid=? AND pending=0", (uid,))
            await self._write("DELETE FROM delivery_tasks WHERE msg_uid=?", (uid,))
            await self._write("DELETE FROM source_messages WHERE msg_uid=?", (uid,))
            deleted += size
            spent += size + 1
        if spent < budget:
            count = await self._write(
                """DELETE FROM channel_session_events WHERE event_id IN (
                     SELECT event_id FROM channel_session_events e WHERE created_at_ms<?
                     AND event_id NOT IN (
                       SELECT event_id FROM (
                         SELECT event_id, ROW_NUMBER() OVER (
                           PARTITION BY source_id, CASE WHEN source_id IS NULL THEN account_id END
                           ORDER BY created_at_ms DESC,event_id DESC) AS position
                         FROM channel_session_events WHERE (source_id IS NULL AND account_id<>'')
                            OR (source_id IS NOT NULL AND to_status='ONLINE' AND from_status<>to_status)
                       ) WHERE position=1
                     ) ORDER BY event_id LIMIT ?
                   )""", (cutoff, budget - spent),
            )
            spent += count
            deleted += count
        if spent < budget:
            prefixes = tuple(_CHECKPOINT_PREFIX + '["' + name + '",'
                             for name in ("daily", "silent-count", "silent-last"))
            deleted += await self._write(
                """DELETE FROM system_meta WHERE key IN (
                     SELECT key FROM system_meta WHERE updated_at_ms<?
                     AND (instr(key,?)=1 OR instr(key,?)=1 OR instr(key,?)=1)
                     ORDER BY key LIMIT ?
                   )""", (cutoff, *prefixes, budget - spent),
            )
        return CleanupCounts(deleted, skipped), next_after if len(rows) == budget else 0


class SQLiteMaintenanceStore:
    def __init__(
        self, path: str | Path, *, clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000
    ) -> None:
        self._path = path
        self._clock = clock_ms
        self._after = 0
        self._pruning = asyncio.Lock()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[SQLiteMaintenanceRepository]:
        async with _transaction(self._path) as connection:
            yield SQLiteMaintenanceRepository(connection, self._clock)

    async def prune_history(self, cutoff_ms: int, batch_size: int) -> CleanupCounts:
        if batch_size < 1:
            raise ValueError("invalid batch size")
        async with self._pruning:
            async with self.transaction() as repo:
                counts, after = await repo.prune_page(cutoff_ms, batch_size, self._after)
            self._after = after
            return counts
