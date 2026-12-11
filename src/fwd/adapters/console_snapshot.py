"""Bounded, read-only projections for the local operations console."""

import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from urllib.parse import unquote, urlsplit

from fwd.adapters.db.sqlite_repos import _customer, _rule, _source
from fwd.application.alert_service import pending_alert_preview
from fwd.application.config_service import ConfigSnapshot
from fwd.domain.masking import mask_secret, mask_text
from fwd.domain.models import SenderType
from fwd.ports.repositories import PendingAlert

if TYPE_CHECKING:
    from fwd.adapters.local_console import ConfigEditor

_T = TypeVar('_T')

_DEFAULT_ENV_FIELDS = (
    "FWD_DEPLOYMENT",
    "FWD_DB_PATH",
    "FWD_LOG_PATH",
    "FEISHU_WEB_HOME_URL",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_DELIVERY_WEBHOOK_URL",
    "FEISHU_RECEIPT_HMAC_KEY",
    "ADMIN_FEISHU_WEBHOOK_URL",
    "ADMIN_SMTP_HOST",
    "ADMIN_SMTP_PORT",
    "ADMIN_SMTP_USERNAME",
    "ADMIN_SMTP_PASSWORD",
    "ADMIN_EMAIL_FROM",
    "ADMIN_EMAIL_TO",
)
_SECRET_NAME = re.compile(
    r"secret|password|passwd|token|cookie|authorization|(?:^|_)auth(?:_|$)|"
    r"(?:^|_)(?:api|hmac|private|signing)_?key|webhook",
    re.I,
)
_URL = re.compile(r"""(?:https?|wss?)://[^\s<>'"]+""", re.I)
_AUTH_CODE = re.compile(
    r"""(\b(?:authorization[ _-]?code|auth[ _-]?code|webhook[ _-]?url)\s*["']?\s*[:=]\s*)"""
    r"""("[^"]*"|'[^']*'|[^\s,;]+)""",
    re.I,
)
_AUTHORIZATION = re.compile(
    r"""(\bauthorization\s*["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|(?:Basic|Bearer)\s+[^\s,;]+)""",
    re.I,
)
_LOG_LEVELS = {"debug", "info", "warning", "error", "critical"}
_LOG_WINDOW = 256 * 1024


def _redactor(
    env: Mapping[str, str], webhook_credentials: Iterable[str]
) -> Callable[[str], str]:
    values = {
        value
        for key, value in env.items()
        if value
        and (
            _SECRET_NAME.search(key) or key in {"ADMIN_SMTP_USERNAME", "FEISHU_APP_ID"}
        )
    }
    values.update(value for value in webhook_credentials if value)
    for value in tuple(values):
        if _URL.fullmatch(value):
            try:
                suffix = urlsplit(value).path.rsplit("/", 1)[-1]
            except ValueError:
                continue
            if suffix:
                values.update((suffix, unquote(suffix)))
    literals = (
        re.compile("|".join(map(re.escape, sorted(values, key=len, reverse=True))))
        if values
        else None
    )

    def redact(text: str) -> str:
        text = _URL.sub("****", text)
        text = _AUTH_CODE.sub(lambda match: match[1] + "****", text)
        text = _AUTHORIZATION.sub(lambda match: match[1] + "****", text)
        if literals is not None:
            text = literals.sub(lambda match: mask_secret(match[0]), text)
        return mask_text(text)[:1000]

    return redact


@dataclass(frozen=True)
class ConsoleInputs:
    db: Path
    log: Path
    workdir: Path
    mode: Literal["standalone", "companion"]
    config_path: str | None
    config_format: Literal["YAML", "PY", "ENV"]
    config_state: Literal["ready", "unavailable", "legacy", "environment"]
    env: Mapping[str, str] = field(repr=False)
    bindings: tuple[tuple[SenderType, str], ...] | None = None
    webhook_credentials: tuple[str, ...] = field(repr=False, default=())


def _json_list(raw: str) -> list[Any]:
    try:
        items = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    return items if isinstance(items, list) else []


def _rights(path: Path) -> dict[str, bool]:
    try:
        return {
            "exists": path.exists(),
            "readable": os.access(path, os.R_OK),
            "writable": os.access(path, os.W_OK),
        }
    except (OSError, ValueError):
        return {"exists": False, "readable": False, "writable": False}


def _local_midnight(now_ms: int) -> int:
    now = datetime.fromtimestamp(now_ms / 1000)
    return int(
        now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    )


def _log_tail(path: Path, safe: Callable[[str], str]) -> dict[str, Any]:
    try:
        if path.exists() and not path.is_file():
            return {"state": "unavailable", "invalid": 0, "items": []}
        with path.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - _LOG_WINDOW)
            stream.seek(start)
            data = stream.read(end - start)
    except FileNotFoundError:
        return {"state": "missing", "invalid": 0, "items": []}
    except (OSError, ValueError):
        return {"state": "unavailable", "invalid": 0, "items": []}

    lines = data.split(b"\n")
    if start:
        lines = lines[1:]
    if lines and lines[-1] == b"":
        lines.pop()
    rows = []
    invalid = 0
    for line in reversed(lines):
        try:
            row = json.loads(line.decode("utf-8"))
            if not isinstance(row, dict) or not isinstance(row.get("event"), str):
                raise ValueError
        except (ValueError, RecursionError):
            invalid += 1
            continue
        level = row.get("level", "")
        timestamp = row.get("timestamp")
        logger = row.get("logger")
        rows.append(
            {
                "event": safe(row["event"]),
                "level": level
                if isinstance(level, str) and level in _LOG_LEVELS
                else "unknown",
                "timestamp": safe(timestamp) if isinstance(timestamp, str) else None,
                "logger": safe(logger) if isinstance(logger, str) else None,
            }
        )
        if len(rows) == 100:
            break
    return {"state": "ready", "invalid": invalid, "items": list(reversed(rows))}


def _empty_database(state: str) -> dict[str, Any]:
    return {
        "state": state,
        "version": None,
        "paused": False,
        "routes_total": 0,
        "succeeded_today": 0,
        "failed_today": 0,
        "rules": [],
        "accounts": [],
        "sources": [],
        "deliveries": [],
        "pending_total": 0,
        "alerts": [],
        "bindings": set(),
    }


def _rules(
    db: sqlite3.Connection, safe: Callable[[str], str]
) -> tuple[
    list[dict[str, Any]],
    int,
    set[tuple[SenderType, str]],
]:
    items: list[dict[str, Any]] = []
    count = 0
    bindings = set()
    for row in db.execute("""
        SELECT r.rule_id, r.source_id, r.status, r.dispatch_mode, r.allow_image,
               c.status AS customer_status, s.status AS source_status,
               r.target_list_json, r.speaker_whitelist_json, r.speaker_blacklist_json,
               r.include_keywords_json, r.exclude_keywords_json
        FROM forward_rules r
        JOIN customers c USING(customer_id)
        JOIN source_channels s USING(source_id)
        ORDER BY r.rule_id
    """):
        for target in _json_list(row["target_list_json"]):
            if not isinstance(target, dict):
                continue
            alias, kind = target.get("target_id"), target.get("sender_type")
            if not isinstance(alias, str) or not isinstance(kind, str):
                continue
            try:
                channel = SenderType(kind)
            except ValueError:
                continue
            account = target.get("sender_account_id")
            label = (
                account
                if kind == SenderType.FEISHU_REAL_ACCOUNT and isinstance(account, str)
                else alias
            )
            if label:
                bindings.add((channel, label))
            count += 1
            if len(items) >= 200:
                continue
            items.append(
                {
                    "rule": safe(row["rule_id"]),
                    "source": safe(row["source_id"]),
                    "target": safe(alias),
                    "channel": kind,
                    "enabled": all(
                        row[name] == "ENABLED"
                        for name in ("status", "customer_status", "source_status")
                    ),
                    "dispatch": row["dispatch_mode"],
                    "images": bool(row["allow_image"]),
                    "include": len(_json_list(row["include_keywords_json"])),
                    "exclude": len(_json_list(row["exclude_keywords_json"])),
                    "allow_speakers": len(_json_list(row["speaker_whitelist_json"])),
                    "block_speakers": len(_json_list(row["speaker_blacklist_json"])),
                }
            )
    return items, count, bindings


def _sessions(
    db: sqlite3.Connection, safe: Callable[[str], str]
) -> tuple[
    list[dict[str, Any]],
    list[tuple[str, str, int]],
]:
    sources = [
        {
            "name": safe(row["source_id"]),
            "state": row["session_status"],
            "enabled": row["status"] == "ENABLED",
            "at_ms": row["event_at"],
        }
        for row in db.execute("""
            SELECT s.source_id, s.session_status, s.status, e.event_at
            FROM source_channels s LEFT JOIN (
                SELECT source_id, MAX(created_at_ms) AS event_at
                FROM channel_session_events WHERE source_id IS NOT NULL GROUP BY source_id
            ) e USING(source_id)
            ORDER BY s.source_id LIMIT 100
        """)
    ]
    accounts = [
        (row["account_id"], row["to_status"], row["created_at_ms"])
        for row in db.execute("""
            WITH ranked AS (
                SELECT account_id, to_status, created_at_ms, ROW_NUMBER() OVER (
                    PARTITION BY account_id ORDER BY created_at_ms DESC, event_id DESC
                ) AS ranking
                FROM channel_session_events WHERE source_id IS NULL AND trim(account_id) <> ''
            )
            SELECT account_id, to_status, created_at_ms FROM ranked
            WHERE ranking = 1 ORDER BY account_id LIMIT 100
        """)
    ]
    return sources, accounts


def _deliveries(
    db: sqlite3.Connection, safe: Callable[[str], str]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for row in db.execute("""
        SELECT d.task_id, d.target_id, d.sender_type, d.status, d.error_reason,
               d.updated_at_ms, d.delivered_at_ms, m.source_id, m.source_created_ms,
               sync.event, sync.pending
        FROM delivery_tasks d JOIN source_messages m USING(msg_uid)
        LEFT JOIN target_syncs sync ON sync.msg_uid = d.msg_uid
            AND sync.sender_type = d.sender_type AND sync.target_id = d.target_id
            AND sync.delivery_task_id = d.task_id
        ORDER BY d.task_id DESC LIMIT 30
    """):
        elapsed = None
        if (
            row["delivered_at_ms"] is not None
            and row["delivered_at_ms"] >= row["source_created_ms"]
        ):
            elapsed = row["delivered_at_ms"] - row["source_created_ms"]
        items.append(
            {
                "id": row["task_id"],
                "source": safe(row["source_id"]),
                "target": safe(row["target_id"]),
                "channel": row["sender_type"],
                "status": row["status"],
                "at_ms": row["updated_at_ms"],
                "elapsed_ms": elapsed,
                "error_reason": safe(row["error_reason"]),
                "sync": row["event"],
                "sync_pending": bool(row["pending"]),
            }
        )
    return items


def _pending(
    db: sqlite3.Connection, safe: Callable[[str], str]
) -> tuple[list[dict[str, Any]], int]:
    items: list[dict[str, Any]] = []
    count = 0
    for row in db.execute("""
        SELECT alert_id, created_at_ms, redacted_text FROM pending_alerts ORDER BY alert_id DESC
    """):
        preview = pending_alert_preview(
            PendingAlert(
                alert_id=row["alert_id"],
                created_at_ms=row["created_at_ms"],
                redacted_text=row["redacted_text"],
            )
        )
        if preview is None:
            continue
        count += 1
        if len(items) < 30:
            category, text = preview
            items.append(
                {
                    "id": row["alert_id"],
                    "at_ms": row["created_at_ms"],
                    "category": safe(category),
                    "message": safe(text),
                }
            )
    return items, count


def _database_rows(
    db: sqlite3.Connection, safe: Callable[[str], str], now_ms: int
) -> dict[str, Any]:
    if (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
        is None
    ):
        return _empty_database("empty")
    meta = dict(
        db.execute(
            "SELECT key, value FROM system_meta WHERE key IN (?, ?)",
            ("config_version", "global_paused"),
        )
    )
    day_start = _local_midnight(now_ms)
    stats = db.execute(
        """
        SELECT
          COUNT(CASE WHEN status IN ('SUCCESS','DEGRADED')
            AND delivered_at_ms BETWEEN ? AND ? THEN 1 END) AS succeeded,
          COUNT(CASE WHEN status = 'DEAD_LETTER'
            AND updated_at_ms BETWEEN ? AND ? THEN 1 END) AS failed
        FROM delivery_tasks WHERE status IN ('SUCCESS','DEGRADED','DEAD_LETTER')
    """,
        (day_start, now_ms, day_start, now_ms),
    ).fetchone()
    rules, routes_total, bindings = _rules(db, safe)
    sources, accounts = _sessions(db, safe)
    alerts, pending_total = _pending(db, safe)
    return {
        "state": "ready",
        "version": meta.get("config_version"),
        "paused": bool(meta.get("global_paused")),
        "routes_total": routes_total,
        "succeeded_today": stats["succeeded"],
        "failed_today": stats["failed"],
        "rules": rules,
        "accounts": accounts,
        "sources": sources,
        "deliveries": _deliveries(db, safe),
        "pending_total": pending_total,
        "alerts": alerts,
        "bindings": bindings,
    }


def _sqlite_sidecars(path: Path) -> tuple[bool, bool, bool]:
    return (
        path.with_name(path.name + "-wal").exists(),
        path.with_name(path.name + "-shm").exists(),
        path.with_name(path.name + "-journal").exists(),
    )


def _file_identity(path: Path) -> tuple[int, int, int, int, int]:
    attributes = path.stat()
    return (
        attributes.st_dev,
        attributes.st_ino,
        attributes.st_size,
        attributes.st_mtime_ns,
        attributes.st_ctime_ns,
    )


def _inspect_database(
    path: Path, read: Callable[[sqlite3.Connection], _T], stopped: Callable[[], bool],
) -> _T | None:
    deadline = monotonic() + 1

    def interrupt() -> int:
        return int(stopped() or monotonic() >= deadline)

    if not path.exists():
        return None
    path = path.resolve(strict=True)
    if not path.is_file():
        raise OSError("Database is not a regular file")
    wal, shared, journal = _sqlite_sidecars(path)
    if wal != shared or journal:
        raise sqlite3.OperationalError("Database sidecars are incomplete")
    # Avoid creating WAL sidecars when inspecting a checkpointed database.
    cold = _file_identity(path) if not wal else None
    uri = path.as_uri() + "?mode=ro"
    if cold is not None:
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
        db.row_factory = sqlite3.Row
        db.set_progress_handler(interrupt, 500)
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        data = read(db)
    if cold is not None and (
        _sqlite_sidecars(path) != (False, False, False) or _file_identity(path) != cold
    ):
        raise sqlite3.OperationalError("Database changed during cold read")
    return data


def _read_database(
    path: Path, safe: Callable[[str], str], now_ms: int, stopped: Callable[[], bool],
) -> dict[str, Any]:
    try:
        data = _inspect_database(path, lambda db: _database_rows(db, safe, now_ms), stopped)
        return data if data is not None else _empty_database("missing")
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        return _empty_database("unavailable")


def applied_rules(path: Path) -> ConfigSnapshot:
    def inspect(db: sqlite3.Connection) -> ConfigSnapshot:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone() is None:
            return ConfigSnapshot(0, (), (), ())
        return ConfigSnapshot(
            0,
            tuple(_customer(row) for row in db.execute("SELECT * FROM customers")),
            tuple(_source(row) for row in db.execute("SELECT * FROM source_channels")),
            tuple(_rule(row) for row in db.execute("SELECT * FROM forward_rules")),
        )

    return _inspect_database(path, inspect, lambda: False) or ConfigSnapshot(0, (), (), ())


class ConsoleSnapshot:
    def __init__(self, inputs: ConsoleInputs) -> None:
        self.configuration: ConfigEditor | None = None
        self._state = inputs, _redactor(inputs.env, inputs.webhook_credentials)

    def update(self, snapshot: "ConsoleSnapshot") -> None:
        self._state = snapshot._state

    def read(self, *, now_ms: int, stopped: Callable[[], bool]) -> dict[str, Any]:
        inputs, safe = self._state
        database = _read_database(inputs.db, safe, now_ms, stopped)
        bindings = set(inputs.bindings or ()) | database["bindings"]
        accounts = {
            account: {"name": safe(account), "state": state, "at_ms": at}
            for account, state, at in database["accounts"]
        }
        for channel, label in bindings:
            if channel == SenderType.FEISHU_REAL_ACCOUNT:
                accounts.setdefault(
                    label, {"name": safe(label), "state": "UNKNOWN", "at_ms": None}
                )
        return {
            "overview": {
                "mode": inputs.mode,
                "database": database["state"],
                "config_path": safe(inputs.config_path) if inputs.config_path else None,
                "config_format": inputs.config_format,
                "version": database["version"],
                "paused": database["paused"],
                "routes_total": database["routes_total"],
                "succeeded_today": database["succeeded_today"],
                "failed_today": database["failed_today"],
                "updated_at_ms": now_ms,
            },
            "doctor": {
                "config_state": inputs.config_state,
                "env": {
                    name: bool(inputs.env.get(name, "").strip())
                    for name in _DEFAULT_ENV_FIELDS
                },
                "paths": {
                    "runtime": _rights(inputs.workdir),
                    "database": {
                        **_rights(inputs.db),
                        "writable": _rights(inputs.db)["writable"]
                        and _rights(inputs.db.parent)["writable"],
                    },
                    "logs": _rights(inputs.log.parent),
                },
                "channels": [
                    {
                        "channel": channel.value,
                        "count": len(labels),
                        "bindings": [safe(label) for label in labels[:12]],
                    }
                    for channel in SenderType
                    for labels in [
                        sorted(label for kind, label in bindings if kind == channel)
                    ]
                ],
            },
            "rules": database["rules"],
            "sessions": {
                "sources": database["sources"],
                "accounts": [accounts[key] for key in sorted(accounts)[:100]],
            },
            "deliveries": database["deliveries"],
            "alerts": {"total": database["pending_total"], "items": database["alerts"]},
            "logs": _log_tail(inputs.log, safe),
        }
