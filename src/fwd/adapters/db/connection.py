"""File-backed SQLite connections and the V1 forwarding schema."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

_SCHEMA = """
BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY NOT NULL,
    customer_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ENABLED', 'DISABLED')),
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS source_channels (
    source_id TEXT PRIMARY KEY NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('NICHE_WEB_API', 'NICHE_WEB_BROWSER', 'FEISHU_CHAT')),
    target_endpoint TEXT NOT NULL,
    auth_profile_path TEXT DEFAULT '',
    own_account_ids_json TEXT NOT NULL DEFAULT '[]',
    heartbeat_interval_sec INTEGER NOT NULL DEFAULT 30,
    silent_alert_hours INTEGER NOT NULL DEFAULT 4,
    active_window TEXT NOT NULL DEFAULT 'MON-FRI 08:00-23:00',
    session_status TEXT NOT NULL DEFAULT 'ONLINE'
        CHECK (session_status IN ('ONLINE', 'RECONNECTING', 'OFFLINE_ALERTED')),
    offline_since_ms INTEGER,
    last_watermark_ms INTEGER NOT NULL DEFAULT 0,
    last_msg_at_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ENABLED' CHECK (status IN ('ENABLED', 'DISABLED'))
);

CREATE TABLE IF NOT EXISTS forward_rules (
    rule_id TEXT PRIMARY KEY NOT NULL,
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    source_id TEXT NOT NULL REFERENCES source_channels(source_id),
    target_list_json TEXT NOT NULL,
    speaker_whitelist_json TEXT NOT NULL DEFAULT '[]',
    speaker_blacklist_json TEXT NOT NULL DEFAULT '[]',
    include_keywords_json TEXT NOT NULL DEFAULT '[]',
    exclude_keywords_json TEXT NOT NULL DEFAULT '[]',
    allow_image INTEGER NOT NULL DEFAULT 1 CHECK (allow_image IN (0, 1)),
    mark_edit_fallback INTEGER NOT NULL DEFAULT 0 CHECK (mark_edit_fallback IN (0, 1)),
    dispatch_mode TEXT NOT NULL CHECK (dispatch_mode IN ('PARALLEL', 'SERIAL_SAFE')),
    serial_interval_ms INTEGER NOT NULL DEFAULT 1500,
    effective_start_time_ms INTEGER NOT NULL,
    rule_updated_at_ms INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'ENABLED' CHECK (status IN ('ENABLED', 'DISABLED'))
);

CREATE TABLE IF NOT EXISTS source_messages (
    msg_uid TEXT PRIMARY KEY NOT NULL,
    source_id TEXT NOT NULL REFERENCES source_channels(source_id),
    native_msg_id TEXT,
    sender_id TEXT DEFAULT '',
    sender_name TEXT DEFAULT '',
    msg_type TEXT NOT NULL CHECK (msg_type IN (
        'TEXT', 'IMAGE', 'MIXED', 'LINK', 'QUOTE_DOWNGRADED', 'CARD_DOWNGRADED'
    )),
    raw_text TEXT NOT NULL DEFAULT '',
    image_assets_json TEXT NOT NULL DEFAULT '[]',
    source_state TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (source_state IN ('ACTIVE', 'EDITED', 'RECALLED')),
    source_created_ms INTEGER NOT NULL,
    ingested_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_tasks (
    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL,
    msg_uid TEXT NOT NULL REFERENCES source_messages(msg_uid),
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    rule_id TEXT NOT NULL REFERENCES forward_rules(rule_id),
    target_id TEXT NOT NULL,
    sender_type TEXT NOT NULL CHECK (sender_type IN ('FEISHU_WEBHOOK', 'FEISHU_APP_BOT', 'FEISHU_REAL_ACCOUNT')),
    sender_account_id TEXT NOT NULL DEFAULT '',
    dispatch_mode TEXT NOT NULL CHECK (dispatch_mode IN ('PARALLEL', 'SERIAL_SAFE')),
    status TEXT NOT NULL CHECK (status IN (
        'PENDING', 'SENDING', 'RETRY_WAIT', 'SUCCESS', 'DEGRADED', 'DEAD_LETTER', 'CANCELLED'
    )),
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at_ms INTEGER NOT NULL DEFAULT 0,
    locked_at_ms INTEGER,
    downstream_msg_id TEXT,
    force_replay_flag INTEGER NOT NULL DEFAULT 0,
    error_reason TEXT NOT NULL DEFAULT '',
    mark_edit_fallback INTEGER NOT NULL DEFAULT 0 CHECK (mark_edit_fallback IN (0, 1)),
    created_at_ms INTEGER NOT NULL,
    delivered_at_ms INTEGER,
    updated_at_ms INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_delivery_destination_task
    ON delivery_tasks(msg_uid, sender_type, target_id, task_id);

CREATE TABLE IF NOT EXISTS target_syncs (
    msg_uid TEXT NOT NULL REFERENCES source_messages(msg_uid) ON DELETE CASCADE,
    sender_type TEXT NOT NULL CHECK (sender_type IN ('FEISHU_WEBHOOK','FEISHU_APP_BOT','FEISHU_REAL_ACCOUNT')),
    target_id TEXT NOT NULL,
    delivery_task_id INTEGER,
    winner_rule_id TEXT REFERENCES forward_rules(rule_id),
    winner_customer_id TEXT REFERENCES customers(customer_id),
    winner_account_id TEXT,
    event TEXT NOT NULL CHECK (event IN ('EDITED','RECALLED')),
    event_at_ms INTEGER NOT NULL,
    pending INTEGER NOT NULL CHECK (pending IN (0,1)),
    revision INTEGER NOT NULL CHECK (revision > 0),
    PRIMARY KEY (msg_uid, sender_type, target_id),
    FOREIGN KEY (msg_uid, sender_type, target_id, delivery_task_id)
        REFERENCES delivery_tasks(msg_uid, sender_type, target_id, task_id),
    CHECK ((winner_rule_id IS NULL) = (winner_account_id IS NULL)),
    CHECK ((winner_rule_id IS NULL) = (winner_customer_id IS NULL)),
    CHECK (event <> 'RECALLED' OR winner_rule_id IS NULL)
);

CREATE INDEX IF NOT EXISTS idx_target_sync_pending ON target_syncs(event_at_ms)
    WHERE pending=1;

CREATE TABLE IF NOT EXISTS channel_session_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT REFERENCES source_channels(source_id),
    account_id TEXT,
    from_status TEXT NOT NULL CHECK (from_status IN ('ONLINE', 'RECONNECTING', 'OFFLINE_ALERTED')),
    to_status TEXT NOT NULL CHECK (to_status IN ('ONLINE', 'RECONNECTING', 'OFFLINE_ALERTED')),
    reason TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    CHECK (source_id IS NOT NULL OR account_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS system_meta (
    key TEXT PRIMARY KEY NOT NULL,
    value INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_alerts (
    alert_id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at_ms INTEGER NOT NULL,
    redacted_text TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_src_msg_native ON source_messages(source_id, native_msg_id);
CREATE INDEX IF NOT EXISTS idx_src_msg_ingested ON source_messages(ingested_at_ms);
CREATE UNIQUE INDEX IF NOT EXISTS uq_delivery_idem ON delivery_tasks(idempotency_key);
CREATE INDEX IF NOT EXISTS idx_delivery_sched ON delivery_tasks(status, next_retry_at_ms);
CREATE INDEX IF NOT EXISTS idx_delivery_customer_status ON delivery_tasks(customer_id, status);
CREATE INDEX IF NOT EXISTS idx_delivery_msg_uid ON delivery_tasks(msg_uid, status);
"""


@asynccontextmanager
async def open_database(path: str | Path) -> AsyncIterator[aiosqlite.Connection]:
    """Yield an initialized WAL connection. Callers commit their own writes."""
    async with aiosqlite.connect(path) as connection:
        async with connection.execute("PRAGMA busy_timeout=5000"):
            pass
        async with connection.execute("PRAGMA journal_mode=WAL") as cursor:
            if await cursor.fetchone() != ("wal",):
                raise RuntimeError("SQLite WAL mode is required")
        async with connection.execute("PRAGMA foreign_keys=ON"):
            pass
        async with connection.executescript(_SCHEMA):
            pass
        # BEGIN IMMEDIATE in _SCHEMA serializes fresh initialization and upgrades.
        # NULL preserves uncertainty for SENDING records from older versions.
        columns = {row[1] for row in await connection.execute_fetchall("PRAGMA table_info(delivery_tasks)")}
        migrations = (
            ("send_phase", "ALTER TABLE delivery_tasks ADD COLUMN send_phase TEXT "
             "CHECK (send_phase IN ('CLAIMED', 'STARTED'))"),
            ("claim_token", "ALTER TABLE delivery_tasks ADD COLUMN claim_token TEXT"),
            ("lease_renewed_at_ms", "ALTER TABLE delivery_tasks ADD COLUMN lease_renewed_at_ms INTEGER"),
            ("mark_edit_fallback", "ALTER TABLE delivery_tasks ADD COLUMN mark_edit_fallback INTEGER "
             "NOT NULL DEFAULT 0 CHECK (mark_edit_fallback IN (0, 1))"),
        )
        for name, statement in migrations:
            if name not in columns:
                async with connection.execute(statement):
                    pass
        rule_columns = {row[1] for row in await connection.execute_fetchall("PRAGMA table_info(forward_rules)")}
        if "mark_edit_fallback" not in rule_columns:
            async with connection.execute(
                "ALTER TABLE forward_rules ADD COLUMN mark_edit_fallback INTEGER "
                "NOT NULL DEFAULT 0 CHECK (mark_edit_fallback IN (0, 1))"
            ):
                pass
        async with connection.executemany(
            "INSERT INTO system_meta (key, value, updated_at_ms) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO NOTHING",
            (("config_version", 0, 0), ("global_paused", 0, 0)),
        ):
            pass
        await connection.commit()
        yield connection
