from pathlib import Path
from tempfile import TemporaryDirectory

import aiosqlite
import pytest

from fwd.adapters.db.connection import open_database


async def test_schema_and_connection_settings_on_reopen(tmp_path: Path) -> None:
    path = tmp_path / "forwarder.db"
    async with open_database(path) as connection:
        await connection.execute(
            "INSERT INTO pending_alerts (redacted_text, created_at_ms) VALUES (?, ?)",
            ("redacted alert", 101),
        )
        await connection.execute(
            "UPDATE system_meta SET value=?, updated_at_ms=? WHERE key=?",
            (7, 102, "config_version"),
        )
        await connection.commit()

    async with open_database(path) as connection:
        assert await connection.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
        assert await connection.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
        assert await connection.execute_fetchall("PRAGMA busy_timeout") == [(5000,)]
        tables = await connection.execute_fetchall(
            "SELECT name FROM sqlite_schema WHERE type=? AND name NOT GLOB ?",
            ("table", "sqlite_*"),
        )
        assert {name for (name,) in tables} == {
            "customers", "source_channels", "forward_rules", "source_messages",
            "delivery_tasks", "channel_session_events", "system_meta", "pending_alerts",
            "target_syncs",
        }
        indexes = await connection.execute_fetchall(
            "SELECT name, tbl_name FROM sqlite_schema WHERE type=? AND sql IS NOT NULL",
            ("index",),
        )
        expected = {
            "idx_src_msg_native": ("source_messages", ["source_id", "native_msg_id"]),
            "idx_src_msg_ingested": ("source_messages", ["ingested_at_ms"]),
            "uq_delivery_idem": ("delivery_tasks", ["idempotency_key"]),
            "idx_delivery_sched": ("delivery_tasks", ["status", "next_retry_at_ms"]),
            "idx_delivery_customer_status": ("delivery_tasks", ["customer_id", "status"]),
            "idx_delivery_msg_uid": ("delivery_tasks", ["msg_uid", "status"]),
            "uq_delivery_destination_task": ("delivery_tasks", ["msg_uid", "sender_type", "target_id", "task_id"]),
            "idx_target_sync_pending": ("target_syncs", ["event_at_ms"]),
        }
        assert {name for name, _ in indexes} == set(expected)
        for name, table in indexes:
            columns = await connection.execute_fetchall(
                "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (name,)
            )
            assert (table, [column for (column,) in columns]) == expected[name]
        assert await connection.execute_fetchall(
            "SELECT redacted_text, created_at_ms FROM pending_alerts"
        ) == [("redacted alert", 101)]
        assert await connection.execute_fetchall(
            "SELECT key, value, updated_at_ms FROM system_meta ORDER BY key"
        ) == [("config_version", 7, 102), ("global_paused", 0, 0)]


async def test_existing_database_gains_sync_schema_on_reopen(tmp_path: Path) -> None:
    with TemporaryDirectory(dir=tmp_path) as directory:
        path = Path(directory) / "existing.db"
        async with open_database(path) as connection:
            await connection.execute("DROP TABLE target_syncs")
            await connection.execute("DROP INDEX uq_delivery_destination_task")
            await connection.execute("ALTER TABLE forward_rules DROP COLUMN mark_edit_fallback")
            await connection.execute("ALTER TABLE delivery_tasks DROP COLUMN mark_edit_fallback")
            await connection.execute(
                "INSERT INTO customers VALUES (?,?,?,?,?)", ("legacy", "Legacy", "ENABLED", 1, 2),
            )
            await connection.commit()
        for _ in range(2):
            async with open_database(path) as connection:
                assert await connection.execute_fetchall("SELECT * FROM target_syncs") == []
                assert await connection.execute_fetchall("SELECT customer_id FROM customers") == [("legacy",)]
                for table in ("forward_rules", "delivery_tasks"):
                    assert await connection.execute_fetchall(
                        "SELECT dflt_value FROM pragma_table_info(?) WHERE name=?",
                        (table, "mark_edit_fallback"),
                    ) == [("0",)]
                assert await connection.execute_fetchall("PRAGMA foreign_key_check") == []
    assert not list(tmp_path.iterdir())


async def test_delivery_idempotency_key(tmp_path: Path) -> None:
    async with open_database(tmp_path / "deliveries.db") as connection:
        await connection.execute(
            "INSERT INTO customers (customer_id, customer_name, status, created_at_ms, "
            "updated_at_ms) VALUES (?, ?, ?, ?, ?)", ("c", "customer", "ENABLED", 1, 1),
        )
        await connection.execute(
            "INSERT INTO source_channels (source_id, source_type, target_endpoint) "
            "VALUES (?, ?, ?)", ("s", "FEISHU_CHAT", "chat"),
        )
        await connection.execute(
            "INSERT INTO forward_rules (rule_id, customer_id, source_id, target_list_json, "
            "dispatch_mode, effective_start_time_ms, rule_updated_at_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", ("r", "c", "s", "[]", "PARALLEL", 1, 1),
        )
        await connection.execute(
            "INSERT INTO source_messages (msg_uid, source_id, msg_type, source_created_ms, "
            "ingested_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
            ("s:m", "s", "TEXT", 1, 1, 1),
        )
        insert_task = """
            INSERT INTO delivery_tasks (
                idempotency_key, msg_uid, rule_id, target_id, customer_id,
                sender_type, dispatch_mode, status, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        fields = ("s:m", "r", "t", "c", "FEISHU_APP_BOT", "PARALLEL", "PENDING", 1, 1)
        first = ("s:m:r:t:0", *fields)
        await connection.execute(insert_task, first)
        with pytest.raises(aiosqlite.IntegrityError, match="UNIQUE constraint failed"):
            await connection.execute(insert_task, first)
        await connection.execute(insert_task, ("s:m:r:t:1", *fields))
        assert await connection.execute_fetchall(
            "SELECT idempotency_key FROM delivery_tasks ORDER BY task_id"
        ) == [("s:m:r:t:0",), ("s:m:r:t:1",)]


_INSERT_EVENT = """
    INSERT INTO channel_session_events
        (source_id, account_id, from_status, to_status, reason, created_at_ms)
    VALUES (?, ?, ?, ?, ?, ?)
"""
_TRANSITION = ("ONLINE", "RECONNECTING", "connection lost", 100)


async def test_account_only_event_persists(tmp_path: Path) -> None:
    path = tmp_path / "account.db"
    async with open_database(path) as connection:
        await connection.execute(_INSERT_EVENT, (None, "account", *_TRANSITION))
        await connection.commit()
    async with open_database(path) as connection:
        assert await connection.execute_fetchall(
            "SELECT source_id, account_id FROM channel_session_events"
        ) == [(None, "account")]


@pytest.mark.parametrize(
    ("source_id", "account_id", "error"),
    [
        ("unknown", "account", "FOREIGN KEY constraint failed"),
        (None, None, "CHECK constraint failed"),
    ],
)
async def test_rejects_invalid_event_owner(
    tmp_path: Path, source_id: str | None, account_id: str | None, error: str
) -> None:
    async with open_database(tmp_path / "invalid-event.db") as connection:
        with pytest.raises(aiosqlite.IntegrityError, match=error):
            await connection.execute(_INSERT_EVENT, (source_id, account_id, *_TRANSITION))
