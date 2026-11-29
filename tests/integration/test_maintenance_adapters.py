"""Offline maintenance against the production SQLite journal and managed files."""

import ast
import asyncio
import os
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import psutil
import pytest
from test_dispatcher import Lab, Status
from test_ingestion_service import EVENT

from fwd.adapters import maintenance_io
from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteMaintenanceStore
from fwd.adapters.maintenance_io import LocalMaintenanceIO
from fwd.application.alert_service import AlertService
from fwd.application.ingestion_service import IngestionService
from fwd.application.maintenance_service import MaintenanceService
from fwd.domain.models import EnableStatus, ImageAsset, SessionStatus

DAY = 86_400_000
MIDNIGHT = int(datetime(2026, 11, 23, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)


class World(Lab):
    def __init__(self, folder):
        super().__init__(folder / "maintenance.db")
        self.folder = folder
        self.root = folder / "media"
        self.root.mkdir()
        self.clock.ms = MIDNIGHT + 9 * 3_600_000
        self.primary = AsyncMock()
        self.fallback = AsyncMock()
        self.restart()

    def restart(self):
        self.maint = SQLiteMaintenanceStore(self.path, clock_ms=self.clock.now)
        self.io = LocalMaintenanceIO(self.maint, media_root=self.root, data_dir=self.folder)
        self.service = self.instance()

    def instance(self):
        self.alert_service = AlertService(
            self.store, primary=self.primary, fallback=self.fallback, clock_ms=self.clock.now,
        )
        return MaintenanceService(self.maint, self.alert_service, self.io, clock_ms=self.clock.now)

    async def sql(self, sql, args=()):
        async with open_database(self.path) as db:
            rows = await db.execute_fetchall(sql, args)
            await db.commit()
            return rows

    async def prune(self, limit=100):
        result = await self.io.prune_history(self.clock.ms - 30 * DAY, limit)
        assert await self.sql("PRAGMA foreign_key_check") == []
        return result

    def image(self, number, age=DAY):
        name = f"{number:032x}"
        path = self.root / name[:2] / (name + ".png")
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"image")
        stamp = (self.clock.now() - age) * 1_000_000
        os.utime(path, ns=(stamp, stamp))
        return path

    async def reference(self, uid, path, status="SUCCESS", age=DAY):
        asset = ImageAsset(orig_url="origin", local_path=str(path), status="ok")
        task = await self.enqueue(uid, images=(asset,))
        await self.sql("UPDATE delivery_tasks SET status=?,updated_at_ms=? WHERE task_id=?",
                       (status, self.clock.ms - age, task.task_id))
        return task

    async def event(self, source, account, before, after, stamp):
        await self.sql(
            """INSERT INTO channel_session_events(source_id,account_id,from_status,to_status,
               reason,created_at_ms) VALUES (?,?,?,?,'test',?)""", (source, account, before, after, stamp),
        )


@pytest.fixture
async def w(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        world = World(Path(folder))
        async with open_database(world.path) as db:
            assert await db.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
            assert await db.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
            assert await db.execute_fetchall("PRAGMA busy_timeout") == [(5000,)]
        yield world
    assert not list(tmp_path.iterdir())


async def test_daily_boundaries_current_facts_compete_and_recover(w):
    start = MIDNIGHT - DAY
    for i, (status, created, delay) in enumerate([
        ("SUCCESS", start, 12), ("DEGRADED", start, -1), ("RETRY_WAIT", MIDNIGHT-1, None),
        ("DEAD_LETTER", start, None), ("CANCELLED", start, None),
        ("SUCCESS", start-1, 500), ("SUCCESS", MIDNIGHT, 500),
    ]):
        task = await w.enqueue(str(i))
        await w.sql("UPDATE source_messages SET source_created_ms=? WHERE msg_uid=?", (start, str(i)))
        await w.sql("UPDATE delivery_tasks SET status=?,created_at_ms=?,delivered_at_ms=? WHERE task_id=?",
                    (status, created, None if delay is None else start+delay, task.task_id))
    for at, before in [(MIDNIGHT-7*DAY-1, "ONLINE"), (MIDNIGHT-7*DAY, "ONLINE"),
                       (MIDNIGHT-1, "OFFLINE_ALERTED"), (MIDNIGHT, "ONLINE")]:
        await w.event(None, "A", before, "OFFLINE_ALERTED", at)
    await w.event("s", None, "ONLINE", "OFFLINE_ALERTED", start)
    w.clock.ms -= 1
    assert not await w.service.run_daily_report_if_due()
    w.clock.ms += 1
    w.primary.send_alert.side_effect = w.fallback.send_alert.side_effect = OSError()
    second = w.instance()
    results = await asyncio.gather(w.service.run_daily_report_if_due(), second.run_daily_report_if_due())
    assert sorted(results) == [False, True]
    body = w.primary.send_alert.await_args.kwargs["redacted_text"]
    for expected in ("应发 4，成功 1，降级 1，死信 1，在途 1，漏发率 25.00%", "并行 P95 12 ms",
                     "有效样本 1，负时差无效样本 1", "近 7 日账号掉线 1 次"):
        assert expected in body
    w.fallback.send_alert.assert_awaited_once_with(redacted_text=body)
    w.restart()
    w.primary.send_alert.side_effect = None
    assert not await w.service.run_daily_report_if_due()
    await w.alert_service.recover_pending()
    await w.alert_service.recover_pending()
    assert w.primary.send_alert.await_count == 2 and body in w.primary.send_alert.await_args.kwargs["redacted_text"]


async def test_commit_failure_rolls_back_both_and_empty_report(w, monkeypatch):
    original = aiosqlite.Connection.commit
    async def fail_commit(db):
        if await db.execute_fetchall("SELECT 1 FROM pending_alerts"):
            raise OSError("commit failed")
        await original(db)
    with monkeypatch.context() as patch:
        patch.setattr(aiosqlite.Connection, "commit", fail_commit)
        with pytest.raises(OSError):
            await w.service.run_daily_report_if_due()
    assert await w.sql("SELECT * FROM pending_alerts") == []
    async with w.maint.transaction() as repo:
        assert await repo.get_checkpoint("daily", "2026-11-22") is None
    w.primary.send_alert.assert_not_awaited()
    w.fallback.send_alert.assert_not_awaited()
    assert await w.service.run_daily_report_if_due()
    assert "—（无应发）" in w.primary.send_alert.await_args.kwargs["redacted_text"]


async def test_silent_recovery_anchors_and_checkpoints(w):
    await w.enqueue()
    async with w.maint.transaction() as repo:
        source = await repo.get_source("s")
        await repo.save_source_config(replace(source, source_id="disabled", status=EnableStatus.DISABLED))
        assert set(await repo.list_source_ids()) == {"s", "disabled"}
        assert await repo.read_source_facts("absent") is None
        assert (await repo.read_source_facts("s")).enabled_or_recovered_at_ms is None
        await repo.set_checkpoint("a/b", "c", 1)
        await repo.set_checkpoint("a", "b/c", 2)
        assert await repo.get_checkpoint("a/b","c") == 1
    await w.event("s", None, "RECONNECTING", "ONLINE", w.clock.ms)
    await w.event("s", None, "ONLINE", "ONLINE", w.clock.ms+100)
    w.clock.ms += 4 * 3_600_000 - 1
    assert await w.service.check_silent_sources() == 0
    w.clock.ms += 1
    assert await w.service.check_silent_sources() == 1
    w.restart()
    assert await w.service.check_silent_sources() == 0


@pytest.mark.parametrize("offset,deleted", [(-1, True), (0, False), (1, False)])
async def test_history_cutoff_fk_order_and_real_ingress(w, offset, deleted):
    task = await w.enqueue("old")
    at = w.clock.ms - 30 * DAY + offset
    await w.sql("UPDATE delivery_tasks SET status='SUCCESS',updated_at_ms=?", (at,))
    await w.sql("""INSERT INTO target_syncs(msg_uid,sender_type,target_id,delivery_task_id,event,event_at_ms,
                 pending,revision) VALUES (?,?,?,?,'RECALLED',?,0,1)""",
                (task.msg_uid, task.sender_type, task.target_id, task.task_id, at))
    assert (await w.prune()).deleted == (3 if deleted else 0)
    assert (await w.prune()).deleted == 0
    ingest = IngestionService(w.store, clock_ms=w.clock.now, record_skip=lambda _: None)
    await ingest.on_message(replace(EVENT, source_id="s", msg_uid="old"))
    assert len(await w.sql("SELECT * FROM source_messages")) == int(not deleted)
    assert len(await w.sql("SELECT * FROM delivery_tasks")) == int(not deleted)


@pytest.mark.parametrize("status,phase,force,locked,pending", [
    ("PENDING", None, 0, None, 0), ("RETRY_WAIT", None, 0, None, 0),
    ("SENDING", None, 0, None, 0), ("SENDING", "CLAIMED", 0, 1, 0),
    ("SENDING", "STARTED", 0, 1, 0), ("SUCCESS", None, 1, None, 0),
    ("SUCCESS", None, 0, 1, 0), ("SUCCESS", None, 0, None, 1),
])
async def test_history_protects_entire_group(w, status, phase, force, locked, pending):
    await w.enqueue("multi")
    other = await w.enqueue("multi", customer="other", group="other")
    await w.sql("UPDATE delivery_tasks SET status='SUCCESS'")
    await w.sql("UPDATE delivery_tasks SET status=?,send_phase=?,force_replay_flag=?,locked_at_ms=? WHERE task_id=?",
                (status, phase, force, locked, other.task_id))
    if pending:
        await w.sql("""INSERT INTO target_syncs(msg_uid,sender_type,target_id,event,event_at_ms,pending,revision)
                     VALUES (?,?,?,'RECALLED',1,1,1)""", (other.msg_uid, other.sender_type, other.target_id))
    assert (await w.prune()).skipped == 1
    assert await w.sql("SELECT COUNT(*) FROM delivery_tasks") == [(2,)]


async def test_history_budget_checkpoint_and_live_session_anchors(w):
    for i in range(5):
        await w.enqueue("large", group=str(i))
    await w.enqueue("small")
    await w.sql("UPDATE delivery_tasks SET status='SUCCESS'")
    cutoff = w.clock.ms - 30*DAY
    for src, acc, before, after in [(None, "bot", "ONLINE", "RECONNECTING"),
                                    (None, "bot", "RECONNECTING", "OFFLINE_ALERTED"),
                                    ("s", None, "RECONNECTING", "ONLINE"),
                                    ("s", None, "ONLINE", "ONLINE")]:
        await w.event(src, acc, before, after, cutoff-1)
    w.clock.ms = cutoff-1
    async with w.maint.transaction() as repo:
        for name in ("daily", "silent-count", "silent-last", "resource-active"):
            await repo.set_checkpoint(name, "old", 1)
        await repo.append_alert(redacted_text="legacy", created_at_ms=1)
        journal = await repo.list_pending_alerts()
    w.clock.ms += 30*DAY+1
    for _ in range(4):
        result = await w.prune(3)
        assert result.skipped >= 1 and result.deleted <= 3
    async with w.maint.transaction() as repo:
        assert await repo.get_message("small") is None and await repo.get_message("large")
        assert await repo.get_account_session_status("bot") == SessionStatus.OFFLINE_ALERTED
        assert (await repo.read_source_facts("s")).enabled_or_recovered_at_ms == cutoff-1
        assert await repo.list_pending_alerts() == journal
        assert await repo.get_checkpoint("resource-active", "old") == 1
        for name in ("daily", "silent-count", "silent-last"):
            assert await repo.get_checkpoint(name, "old") is None
    assert len(await w.sql("SELECT * FROM channel_session_events")) == 2
    blocked = await w.enqueue("waiting", account="bot")
    await w.dispatcher().dispatch_due()
    assert (await w.read(blocked)).status == Status.PENDING and not w.sender.calls


async def test_concurrent_history_writer_wins_before_eligibility_recheck(w):
    task = await w.enqueue()
    await w.sql("UPDATE delivery_tasks SET status='SUCCESS'")
    async with w.store.transaction() as repo:
        saved = await repo.get_task(task.task_id)
        assert await repo.transition_task(replace(saved, status=Status.PENDING),
                                          expected_status=saved.status, expected_locked_at_ms=None)
        cleanup = asyncio.create_task(w.prune())
        await asyncio.sleep(0)
        assert not cleanup.done()
    assert (await cleanup).deleted == 0 and (await w.read(task)).status == Status.PENDING


@pytest.mark.parametrize("file_age,task_age,status,eligible", [
    (DAY-1, DAY, "SUCCESS", False), (DAY, DAY, "SUCCESS", True),
    (DAY+1, DAY, "DEGRADED", True), (DAY+1, DAY-1, "SUCCESS", False),
    (31*DAY, 30*DAY-1, "DEAD_LETTER", False), (31*DAY, 30*DAY, "DEAD_LETTER", False),
    (31*DAY, 30*DAY+1, "DEAD_LETTER", True), (2*DAY, 2*DAY, "RETRY_WAIT", False),
])
async def test_media_age_and_dead_letter_replay(w, file_age, task_age, status, eligible):
    path = w.image(1, file_age)
    await w.reference("owner", path.relative_to(w.root), status, task_age)
    result = await w.service.run_cleanup()
    assert result.media.failed == 0 and result.media.deleted == int(eligible)
    assert result.media.skipped == int(not eligible and file_age >= DAY)
    assert path.exists() != eligible


async def test_media_cursor_rotates_over_orphans_and_dead_letters(w):
    paths = [w.image(i) for i in range(4)]
    await w.reference("dead", paths[0], "DEAD_LETTER")
    await w.reference("last", paths[-1])
    part = paths[0].with_suffix(".part")
    part.write_bytes(b"unfinished")
    unknown = paths[0].with_name("foreign.png")
    unknown.write_bytes(b"unknown")
    cutoff = w.clock.now()-DAY
    batches = []
    for _ in range(3):
        candidates = await w.io.list_media_candidates(cutoff, 2)
        batches.append(candidates)
        for candidate in candidates:
            assert await w.io.delete_media_if_safe(candidate, cutoff, 2) == candidate.endswith(paths[-1].name)
    assert batches[0] == batches[2] and set(batches[0]).isdisjoint(batches[1])
    assert all(path.exists() for path in paths[:-1]) and not paths[-1].exists()
    assert part.read_bytes() == b"unfinished" and unknown.exists()


@pytest.mark.parametrize("interference", ["shared", "sync", "replay", "malformed", "shape", "replaced", "missing"])
async def test_media_rechecks_after_scan(w, interference):
    path = w.image(1)
    await w.reference("first", path)
    cutoff = w.clock.ms-DAY
    [key] = await w.io.list_media_candidates(cutoff, 1)
    if interference == "shared":
        await w.reference("second", path.relative_to(w.root), "PENDING")
    elif interference == "sync":
        await w.sql("""INSERT INTO target_syncs(msg_uid,sender_type,target_id,event,event_at_ms,pending,revision)
                     VALUES ('first','FEISHU_APP_BOT','g','EDITED',1,1,1)""")
    elif interference == "replay":
        await w.sql("UPDATE delivery_tasks SET force_replay_flag=1")
    elif interference in {"malformed", "shape"}:
        await w.enqueue("bad")
        await w.sql("UPDATE source_messages SET image_assets_json=? WHERE msg_uid='bad'",
                    ("broken" if interference=="malformed" else '[{"local_path":null}]',))
    else:
        path.rename(path.with_suffix(".old"))
        if interference == "replaced":
            w.image(1)
    assert not await w.io.delete_media_if_safe(key, cutoff, 1)
    assert path.exists() == (interference != "missing")
    assert not await w.io.delete_media_if_safe("../outside", cutoff, 1)


async def test_replaced_shard_cannot_delete_external_image(w):
    path = w.image(1)
    await w.reference("owner", path)
    cutoff = w.clock.ms-DAY
    [key] = await w.io.list_media_candidates(cutoff, 2)
    outside = w.folder / "external"
    path.parent.rename(outside)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(path.parent))
    else:
        path.parent.symlink_to(outside, target_is_directory=True)
    try:
        assert not await asyncio.to_thread(maintenance_io._unlink, path, w.io._candidates[key], cutoff)
        assert not await w.io.delete_media_if_safe(key, cutoff, 2)
        assert not await w.io.list_media_candidates(cutoff, 2)
        assert (outside / path.name).read_bytes() == b"image"
    finally:
        if os.name == "nt":
            path.parent.rmdir()
        else:
            path.parent.unlink()


async def test_cancelled_unlink_holds_writer_until_thread_finishes(w, monkeypatch):
    path = w.image(1)
    await w.reference("owner", path)
    outside = w.folder / "external.png"
    outside.write_bytes(b"keep")
    cutoff = w.clock.ms-DAY
    [key] = await w.io.list_media_candidates(cutoff, 1)
    entered, release = threading.Event(), threading.Event()
    original = maintenance_io._unlink

    def delayed(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(maintenance_io, "_unlink", delayed)
    removal = asyncio.create_task(w.io.delete_media_if_safe(key, cutoff, 1))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        removal.cancel()
        writer = asyncio.create_task(w.sql("UPDATE system_meta SET value=3 WHERE key='config_version'"))
        await asyncio.sleep(0.05)
        removal.cancel()
        await asyncio.sleep(0)
        assert not writer.done() and not removal.done() and path.exists()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await removal
    await writer
    assert not path.exists() and outside.read_bytes() == b"keep"


async def test_host_resources_thresholds_failure_privacy_and_worker_thread(w, monkeypatch):
    main = threading.get_ident()
    samples = [80, 85]
    observed = []
    def memory():
        observed.append(("memory", threading.get_ident()))
        return SimpleNamespace(percent=samples[0])
    def disk(data_dir):
        observed.append((data_dir, threading.get_ident()))
        return SimpleNamespace(percent=samples[1])
    monkeypatch.setattr(psutil, "virtual_memory", memory)
    monkeypatch.setattr(psutil, "disk_usage", disk)
    for values, count in [((80,85),2), ((75.1,80.1),0), ((75,80),0), ((80,85),2)]:
        w.clock.ms += 60_000
        samples[:] = values
        assert await w.service.check_resources() == count
        first, second = observed[-2:]
        assert first[0] == "memory" and second[0] == w.folder and main != first[1] == second[1]
    def broken(path):
        raise OSError(str(path))
    monkeypatch.setattr(psutil, "disk_usage", broken)
    with pytest.raises(RuntimeError) as err:
        await w.io.sample_resources()
    assert err.value.__cause__ is err.value.__context__ is None and str(w.folder) not in str(err.value)
    w.clock.ms += 60_000
    assert await w.service.check_resources() == 0
    async with w.maint.transaction() as repo:
        assert await repo.get_checkpoint("resource-active", "MEMORY_PRESSURE") == 1
        assert await repo.get_checkpoint("resource-active", "DISK_PRESSURE") == 1
    entered, release = threading.Event(), threading.Event()
    def slow(path):
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(percent=85)
    monkeypatch.setattr(psutil, "disk_usage", slow)
    sample = asyncio.create_task(w.io.sample_resources())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert not sample.done()
    finally:
        release.set()
    assert await sample == (80, 85)


def test_io_physical_isolation():
    tree = ast.parse(Path(maintenance_io.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        assert all(not name.startswith(("fwd.adapters.alerts", "fwd.adapters.senders",
                                        "fwd.adapters.sources", "fwd.application.config_service")) for name in names)
    assert "forward_rules" not in ast.unparse(tree)


async def test_history_abort_restores_sync_tasks_and_uid_key(w):
    task = await w.enqueue("rollback")
    await w.sql("UPDATE delivery_tasks SET status='SUCCESS'")
    await w.sql("""INSERT INTO target_syncs(msg_uid,sender_type,target_id,delivery_task_id,event,
                 event_at_ms,pending,revision) VALUES (?,?,?,?,'RECALLED',1,0,1)""",
                (task.msg_uid, task.sender_type, task.target_id, task.task_id))
    await w.sql("""CREATE TRIGGER stop_prune BEFORE DELETE ON source_messages
                 BEGIN SELECT RAISE(ABORT, 'test'); END""")
    before = await w.sql("SELECT * FROM system_meta ORDER BY key")
    with pytest.raises(RuntimeError, match="history pruning failed") as err:
        await w.prune()
    assert err.value.__context__ is err.value.__cause__ is None
    assert await w.sql("SELECT * FROM system_meta ORDER BY key") == before
    assert await w.sql("""SELECT (SELECT COUNT(*) FROM source_messages),
                       (SELECT COUNT(*) FROM delivery_tasks),(SELECT COUNT(*) FROM target_syncs)""") == [(1, 1, 1)]
    assert await w.sql("PRAGMA foreign_key_check") == []
    await w.sql("DROP TRIGGER stop_prune")
    assert (await w.prune()).deleted == 3


async def test_leaf_symlink_never_selected_or_unlinked(w):
    path = w.image(1)
    await w.reference("terminal", path)
    cutoff = w.clock.now() - DAY
    [key] = await w.io.list_media_candidates(cutoff, 4)
    outside = w.folder / "external.png"
    path.rename(outside)
    try:
        path.symlink_to(outside)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Exercise the final reparse-point check even on hosts without symlink privileges.
        expected = w.io._candidates[key]
        file = outside.stat()
        tagged = SimpleNamespace(st_mode=file.st_mode, st_file_attributes=0x400)
        assert not expected.matches(path.parent.stat(), tagged, cutoff)
    else:
        assert not await w.io.delete_media_if_safe(key, cutoff, 1)
        assert not await w.io.list_media_candidates(cutoff, 4)
        assert path.is_symlink()
    assert outside.read_bytes() == b"image"



