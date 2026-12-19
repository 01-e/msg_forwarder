"""Task 26. Synthetic chat evidence, stubbed Chromium/psutil and local WAL only."""

import ast
import asyncio
import base64
import inspect
import io
import socket
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from PIL import Image
from playwright import async_api
from playwright._impl._errors import TargetClosedError
from structlog.testing import capture_logs

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.media.media_manager import MediaManager
from fwd.adapters.sources import feishu_web_protocol as protocol
from fwd.adapters.sources import feishu_web_source as web
from fwd.application.alert_service import AlertService
from fwd.application.dispatcher import Dispatcher
from fwd.application.ingestion_service import IngestionService
from fwd.application.mutation_service import MutationService
from fwd.domain.models import (
    Customer,
    DeliveryStatus,
    DispatchMode,
    EnableStatus,
    ForwardRule,
    ForwardTarget,
    MessageType,
    SenderCapabilities,
    SenderType,
    SessionStatus,
    SourceChannel,
    SourceState,
    SourceType,
)

URL = "https://feed.invalid/live"
SECRET = "secret-credential-xyz"
ONLINE = SessionStatus.ONLINE
OFFLINE = SessionStatus.OFFLINE_ALERTED
RECONNECT = SessionStatus.RECONNECTING


def row(mid="m", stamp=100, **fields):
    return replace(
        web.MessageSnapshot(
            native_msg_id=mid,
            sender_id="author",
            sender_name="Same name",
            source_created_ms=stamp,
            msg_type=MessageType.TEXT,
            raw_text="  BTC\nhttps://a.invalid ",
        ),
        **fields,
    )


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected network or real browser entry point")

    monkeypatch.setattr(async_api, "async_playwright", forbidden)

    def loopback_only(method):
        def checked(sock, address):
            # Windows asyncio uses a loopback socket pair to wake its own loop.
            if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
                return method(sock, address)
            forbidden()

        return checked

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(
            socket.socket, name, loopback_only(getattr(socket.socket, name))
        )


async def until(check):
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.001)


class Hooks:
    def __init__(self):
        self.state = web.RecoveryState(0, None)
        self.states = []
        self.skips = []
        self.errors = []

    async def read(self, source):
        return self.state

    async def session_changed(self, change):
        self.states.append(change)
        self.state = replace(self.state, offline_since_ms=change.offline_since_ms)

    async def has_message(self, source, mid):
        return False

    async def checkpoint_ingested(self, source, mid):
        # The recording callbacks in unit tests have no persisted source row.
        return None

    async def backfill_skipped(self, source, start, end):
        self.skips.append((source, start, end))
        self.state = replace(self.state, skipped=(*self.state.skipped, (start, end)))

    async def parse_error(self, source, reason):
        self.errors.append(reason)


class Observer:
    def __init__(self):
        self.events = []
        self.polls = 0
        self.close = AsyncMock()

    async def poll(self):
        self.polls += 1
        events, self.events = tuple(self.events), []
        return events


class Parser:
    def __init__(self):
        self.open_chat = AsyncMock(return_value=None)
        self.probe = AsyncMock(return_value="ready")
        self.rows = []
        self.edges = []
        self.requests = []
        self.during_history = None
        self.read_snapshot = AsyncMock()

    async def observe(self, page):
        observer = Observer()
        self.edges.append(observer)
        return observer

    async def history(self, page, *, start_ms, end_ms):
        self.requests.append((start_ms, end_ms))
        if self.during_history:
            await self.during_history()
        for snap in self.rows:
            yield snap

    async def feed(self, *events):
        obs = self.edges[-1]
        obs.events.extend(events)
        count = obs.polls
        await until(lambda: obs.polls >= count + 2)


class Rig:
    def __init__(self, tmp_path):
        self.channel = SourceChannel(
            source_id="source",
            source_type=SourceType.FEISHU_CHAT,
            target_endpoint="chat-id",
            auth_profile_path=str(tmp_path / "profile"),
        )
        self.parser, self.hooks = Parser(), Hooks()
        self.page = SimpleNamespace(
            url=URL,
            context=SimpleNamespace(
                cookies=AsyncMock(return_value=[{"name": "sid", "value": SECRET}])
            ),
            evaluate=AsyncMock(return_value="UA"),
        )
        self.clock = 4_000_000
        self.elapsed = 0.0
        self.waits = []
        self.heartbeat = asyncio.Queue()
        self.mem_tick = asyncio.Queue()
        self.sessions, self.sources = [], []
        self.factory = Mock()
        self.factory.create.side_effect = self.create
        self.callbacks, self.media, self.probe = AsyncMock(), AsyncMock(), AsyncMock()
        self.probe.rss.return_value = 100

    def create(self, directory):
        session = SimpleNamespace(
            start=AsyncMock(),
            page=AsyncMock(return_value=self.page),
            close=AsyncMock(return_value=True),
            root_process=AsyncMock(return_value=web.RootProcess(10, 10)),
        )
        self.sessions.append(session)
        return session

    async def sleep(self, seconds):
        if seconds == 30:
            await self.heartbeat.get()
        elif seconds == 31:
            await self.mem_tick.get()
        elif seconds == 10:
            self.waits.append(seconds)
            self.clock += 10_000
            await asyncio.sleep(0)
        else:
            await asyncio.sleep(0.001)

    def source(self, **options):
        kwargs = dict(
            parser=self.parser,
            recovery=self.hooks,
            media=self.media,
            sessions=self.factory,
            memory=self.probe,
            memory_check_s=31,
            sleep=self.sleep,
            monotonic=lambda: self.elapsed,
            clock_ms=lambda: self.clock,
        )
        src = web.FeishuWebSource(**(kwargs | options))
        self.sources.append(src)
        return src

    async def start(self, *, callbacks=None, **options):
        src = self.source(**options)
        await src.start(
            self.channel, self.callbacks if callbacks is None else callbacks
        )
        return src

    @property
    def statuses(self):
        return [s.to_status for s in self.hooks.states]


@pytest.fixture
async def rig(tmp_path):
    instance = Rig(tmp_path)
    yield instance
    for src in instance.sources:
        await src.stop()


@pytest.mark.parametrize("key", ["memory_check_s", "poll_interval_s", "timeout_s"])
@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), 0, -1])
def test_invalid_interval(rig, key, value):
    with pytest.raises(ValueError, match="invalid_interval"):
        rig.source(**{key: value})


def test_construction_is_inert_and_repr_is_private(rig, monkeypatch):
    monkeypatch.setattr(
        asyncio, "create_task", lambda *args: pytest.fail("background task")
    )
    src = rig.source()
    rig.factory.create.assert_not_called()
    for item in (
        src,
        row(SECRET, raw_text=URL),
        web.DOMImage(url=SECRET),
        web.Edit(SECRET, 1),
        web.Recall(SECRET, 1),
        web.PlaywrightSession(Path(SECRET)),
        web.SessionChange(SECRET, ONLINE, URL, 0, None),
        web.RecoveryState(0, 9),
    ):
        assert repr(item) == f"<{type(item).__name__}>"


def test_import_boundary():
    tree = ast.parse(inspect.getsource(web))
    allowed = {
        "fwd.ports.source_adapter",
        "playwright.async_api",
        "psutil",
        "structlog",
    }
    import sys

    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert not node.level
            names = [node.module]
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"import_module", "__import__"}:
                names = [ast.literal_eval(node.args[0])]
        for name in names:
            assert (
                name.split(".")[0] in sys.stdlib_module_names
                or name in allowed
                or name.startswith("fwd.domain.")
            )
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert "forward_rules" not in node.value


@pytest.mark.parametrize(
    "fields",
    [
        {"source_type": SourceType.NICHE_WEB_BROWSER},
        {"target_endpoint": " "},
        {"auth_profile_path": ""},
        {"heartbeat_interval_sec": False},
    ],
)
async def test_invalid_channel(rig, fields):
    with pytest.raises(web.SourceError, match="invalid_channel"):
        await rig.source().start(replace(rig.channel, **fields), rig.callbacks)
    assert not rig.sessions


async def test_first_start_baseline_and_virtual_remount(rig):
    rig.parser.rows = [row("old", images=(web.DOMImage(url=URL),))]
    src = await rig.start()
    rig.parser.open_chat.assert_awaited_once_with(rig.page, "chat-id")
    assert (
        not rig.parser.requests
        and not rig.media.mock_calls
        and not rig.callbacks.mock_calls
    )
    await rig.parser.feed(row("live"), row("live"))
    rig.parser.rows.clear()
    await rig.parser.feed()
    rig.parser.rows.append(row("live"))
    await rig.parser.feed()
    assert rig.callbacks.on_message.await_count == 1
    rig.callbacks.on_recall.assert_not_awaited()
    await asyncio.gather(src.stop(), src.stop())
    rig.media.aclose.assert_not_awaited()
    assert rig.statuses == [ONLINE]


@pytest.mark.parametrize(
    ("duration", "watermark"),
    [
        (0, 0),
        (3_599_999, 0),
        (3_600_000, 50),
        (100, 1),
    ],
)
async def test_short_recovery_closed_window(rig, duration, watermark):
    end = rig.clock
    since = end - duration
    start = watermark or since
    rig.hooks.state = web.RecoveryState(watermark, since)
    rig.parser.rows = [
        row("b", end),
        row("after", end + 1),
        row("a1", start),
        row("before", start - 1),
        row("a2", start),
        row("b", end),
    ]
    await rig.start()
    ids = [c.args[0].msg_uid for c in rig.callbacks.on_message.await_args_list]
    expected = ["b", "a1", "a2"] if end == start else ["a1", "a2", "b"]
    assert ids == ["source:" + mid for mid in expected]
    assert rig.parser.requests == [(start, end)] and not rig.hooks.skips


@pytest.mark.parametrize("duration", [3_600_001, 3_900_000])
async def test_skip_all_and_rebuild(rig, duration):
    end, since = rig.clock, rig.clock - duration
    rig.hooks.state = web.RecoveryState(1, since)
    rows = [row(str(i), since + i) for i in range(19)] + [row("last", end)]
    rig.parser.rows = rows
    src = await rig.start()
    await rig.parser.feed(*rows)
    assert not rig.callbacks.mock_calls and not rig.parser.requests
    assert rig.hooks.skips == [("source", since, end)]
    await src.stop()
    rig.clock += 500
    rig.hooks.state = replace(rig.hooks.state, offline_since_ms=end + 1)
    rig.parser.rows = [*rows, row("fresh", end + 1)]
    await rig.start()
    await rig.parser.feed(*rows)
    assert rig.callbacks.on_message.await_args.args[0].native_msg_id == "fresh"
    assert rig.callbacks.on_message.await_count == len(rig.hooks.skips) == 1


@pytest.mark.parametrize("after_live_gap", [False, True])
async def test_unverified_history_rebuilds_cursor_and_resumes_live_polling(rig, after_live_gap):
    async def missing_coverage():
        rig.parser.edges[-1].events.append(row("buffered", rig.clock))
        raise web.SourceError("feishu_history_coverage_unverified")

    rig.parser.during_history = missing_coverage
    with capture_logs() as logs:
        if after_live_gap:
            await rig.start()
            rig.parser.edges[-1].poll = AsyncMock(side_effect=web.SourceError("feishu_poll_gap"))
            await until(lambda: len(rig.parser.edges) == 3 and rig.statuses[-1] == ONLINE)
        else:
            rig.hooks.state = web.RecoveryState(rig.clock - 10, rig.clock - 5)
            await rig.start()
        assert len(rig.sessions) == (2 if after_live_gap else 1)
        rig.parser.edges[-2].close.assert_awaited_once()
        await rig.parser.feed(row("new", rig.clock + 1))
    assert [call.args[0].native_msg_id for call in rig.callbacks.on_message.await_args_list] == ["buffered", "new"]
    assert rig.statuses[-1] == ONLINE and len(rig.parser.requests) == 1
    assert sum(log.get("reason") == "feishu_history_coverage_unverified" for log in logs) == 1


async def test_single_flight_automatic_history_live_mutations_and_public_call(rig):
    entered, release = asyncio.Event(), asyncio.Event()
    h = row("h")
    rig.hooks.state = web.RecoveryState(50, rig.clock - 20)
    rig.parser.rows = [h]
    rig.parser.read_snapshot.return_value = row("live", raw_text="edited")

    async def buffered():
        obs = rig.parser.edges[-1]
        obs.events.extend(
            [h, web.Edit("live", 201), web.Recall("live", 202), row("live", 200)]
        )
        entered.set()
        await release.wait()

    rig.parser.during_history = buffered
    src = rig.source()
    start = asyncio.create_task(src.start(rig.channel, rig.callbacks))
    await entered.wait()
    concurrent = asyncio.create_task(
        src.backfill(last_watermark_ms=50, recovered_at_ms=rig.clock)
    )
    await asyncio.sleep(0)
    assert not concurrent.done() and not rig.callbacks.mock_calls and not rig.statuses
    release.set()
    await asyncio.gather(start, concurrent)
    await rig.parser.feed(web.Edit("live", 199))
    assert [c[0] for c in rig.callbacks.mock_calls] == [
        "on_message",
        "on_message",
        "on_edit",
        "on_recall",
    ]
    assert len(rig.parser.requests) == 1


async def test_history_callback_failure_retries_without_premature_online(rig):
    recovered = rig.clock
    rig.hooks.state = web.RecoveryState(1, recovered - 3_600_000)
    rig.parser.rows = [row("a"), row("b")]

    async def transient_failure(message):
        assert not rig.statuses
        if message.native_msg_id == "b" and rig.clock == recovered:
            rig.clock += 10_000
            raise ValueError(SECRET)

    rig.callbacks.on_message.side_effect = transient_failure
    await rig.start()
    assert [
        c.args[0].native_msg_id for c in rig.callbacks.on_message.await_args_list
    ] == ["a", "b", "b"]
    assert rig.parser.requests == [(1, recovered)] and rig.statuses == [ONLINE]
    assert rig.hooks.states[0].occurred_at_ms == recovered and not rig.hooks.skips


async def test_identifier_completion_and_controlled_empty_card_edit(rig):
    good = row("id", msg_type="CARD", card_title="valid")
    rig.parser.read_snapshot.side_effect = [
        good,
        replace(good, sender_id=""),
        replace(good, card_title=""),
    ]
    await rig.start()
    await rig.parser.feed(
        replace(good, native_msg_id="", reference="opaque", sender_name=""),
        row("incomplete", sender_id=""),
        web.Edit("id", 123),
    )
    assert [c.args[1] for c in rig.parser.read_snapshot.await_args_list] == [
        "opaque",
        "incomplete",
        "id",
    ]
    assert (
        rig.callbacks.on_message.await_count == 1 and not rig.callbacks.on_edit.called
    )
    assert len(rig.hooks.errors) == 2 and rig.hooks.errors[-1] == "empty_edited_card"


@pytest.mark.parametrize("health", ["qr_login", "expired", "disconnected"])
async def test_heartbeat_and_three_retries(rig, health):
    await rig.start()
    assert (
        rig.channel.heartbeat_interval_sec == 30 and rig.parser.probe.await_count == 1
    )
    since = rig.clock
    rig.parser.probe.return_value = health
    rig.heartbeat.put_nowait(True)
    await until(lambda: OFFLINE in rig.statuses)
    assert rig.statuses == [ONLINE, RECONNECT, OFFLINE]
    assert rig.waits == [10.0] * 3 and len(rig.sessions) == 4
    assert [s.offline_since_ms for s in rig.hooks.states[1:]] == [since, since]


async def test_container_deadline_and_reset(rig):
    await rig.start()
    probes = rig.parser.probe
    probes.return_value = "container_missing"
    rig.heartbeat.put_nowait(True)
    await until(lambda: probes.await_count >= 3)
    rig.elapsed = 59.999
    count = probes.await_count
    await until(lambda: probes.await_count > count)
    assert rig.statuses == [ONLINE]
    probes.return_value = "ready"
    count = probes.await_count
    await until(lambda: probes.await_count > count)
    rig.elapsed, rig.clock = 100.0, 4_100_000
    probes.return_value = "container_missing"
    rig.heartbeat.put_nowait(True)
    await until(lambda: probes.await_count > count + 2)
    rig.elapsed = 159.999
    count = probes.await_count
    await until(lambda: probes.await_count > count)
    assert rig.statuses == [ONLINE]
    rig.elapsed = 160
    await until(lambda: RECONNECT in rig.statuses)
    assert rig.hooks.states[1].offline_since_ms == 4_100_000


@pytest.mark.parametrize("rss", [1_300_000_000, 1_610_612_736, 1_610_612_737])
async def test_memory_restart_waits_for_callback(rig, rss):
    entered, release = asyncio.Event(), asyncio.Event()

    async def busy(message):
        entered.set()
        await release.wait()

    rig.callbacks.on_message.side_effect = busy
    await rig.start()
    await until(lambda: rig.probe.rss.await_count == 1)
    rig.parser.edges[-1].events.append(row())
    await entered.wait()
    rig.elapsed = 90
    rig.probe.rss.side_effect = [rss, 0]
    rig.mem_tick.put_nowait(True)
    await until(lambda: rig.probe.rss.await_count >= 2)
    assert len(rig.sessions) == 1 and not rig.sessions[0].close.called
    rig.clock += 1
    release.set()
    if rss > 1_610_612_736:
        await until(lambda: rig.statuses == [ONLINE, ONLINE])
        assert len(rig.sessions) == 2 and rig.sessions[0].close.await_count == 1
        assert len(rig.parser.requests) == 1
    else:
        await rig.parser.feed()
        assert len(rig.sessions) == 1 and rig.statuses == [ONLINE]


async def test_exclusion_and_failed_exit_quarantine(rig, tmp_path):
    src = await rig.start()
    with pytest.raises(web.SourceError, match="already_running"):
        await src.start(rig.channel, rig.callbacks)
    alias = replace(
        rig.channel, auth_profile_path=str(tmp_path / "alias" / ".." / "profile")
    )
    with pytest.raises(web.SourceError, match="profile_in_use"):
        await rig.source().start(alias, rig.callbacks)
    rig.sessions[0].close.side_effect = RuntimeError(URL + SECRET)
    await until(lambda: rig.probe.rss.await_count == 1)
    rig.elapsed = 90
    rig.probe.rss.return_value = 1_610_612_737
    rig.mem_tick.put_nowait(True)
    await until(lambda: OFFLINE in rig.statuses)
    assert rig.hooks.states[-1].reason == "browser_exit_unconfirmed"
    with pytest.raises(web.SourceError, match="profile_in_use"):
        await rig.source().start(alias, rig.callbacks)
    assert len(rig.sessions) == 1


async def test_sustained_memory_pressure_rotates_with_cooldown_without_offline_alerts(rig, tmp_path):
    db = tmp_path / "rotations.db"
    rig.hooks = await configure(rig, db)
    rig.probe.rss.return_value = 1_610_612_737

    async def sample(at, *, rotates=False):
        rig.elapsed = at
        rig.clock = 4_000_000 + int(at * 1000)
        count = rig.probe.rss.await_count
        rig.mem_tick.put_nowait(True)
        await until(lambda: rig.probe.rss.await_count >= count + (2 if rotates else 1))

    with capture_logs() as logs:
        await rig.start()
        await until(lambda: rig.probe.rss.await_count == 1)
        for elapsed in (10, 20, 89):
            await sample(elapsed)
            assert len(rig.sessions) == 1
        assert len([log for log in logs if log["log_level"] == "warning"]) == 1
        closing, release = asyncio.Event(), asyncio.Event()

        async def slow_close():
            closing.set()
            await release.wait()
            return True

        rig.sessions[0].close.side_effect = slow_close
        samples = rig.probe.rss.await_count
        await sample(90)
        await asyncio.wait_for(closing.wait(), 2)
        try:
            assert len(rig.sessions) == 1 and rig.statuses == [ONLINE]
            async with rig.hooks.store.transaction() as repo:
                saved = await repo.get_source(rig.channel.source_id)
            assert saved.session_status == ONLINE and saved.offline_since_ms is None
        finally:
            release.set()
        await until(lambda: rig.probe.rss.await_count >= samples + 2)
        await until(lambda: len(rig.hooks.states) == 2)
        for elapsed in (101, 181, 389):
            await sample(elapsed)
            assert len(rig.sessions) == 2
        # Continue past an hour, including 12 healthy rotations under constant pressure.
        for cycle in range(2, 14):
            await sample(90 + 300 * (cycle - 1), rotates=True)
            await until(lambda: len(rig.hooks.states) == cycle + 1)
        assert not rig.waits
        assert len(rig.sessions) == len(rig.hooks.states) == 14
        assert len(rig.parser.requests) == 13
        assert all(state.to_status == ONLINE and state.offline_since_ms is None for state in rig.hooks.states)
    async with open_database(db) as conn:
        assert await conn.execute_fetchall("SELECT COUNT(*) FROM pending_alerts") == [(0,)]


def shared_pool(rig):
    def create(directory):
        session = rig.create(directory)

        def tab():
            page = Mock(spec=async_api.Page, url=URL)
            page.is_closed.return_value = False
            return page

        session.page.side_effect = tab
        session.new_page = AsyncMock(side_effect=tab)
        return session

    rig.factory.create.side_effect = create
    return web.FeishuBrowserPool(rig.factory)


@pytest.mark.parametrize("active", [False, True])
async def test_console_refresh_uses_a_distinct_tab_in_the_profile_pool(rig, monkeypatch, active):
    pool = shared_pool(rig)
    monkeypatch.setattr(web, "_default_pool", pool)
    directory = Path(rig.channel.auth_profile_path)
    source = await rig.start(sessions=None, pool=pool) if active else None
    try:
        async with web.profile_operation(directory, exclusive=False) as page:
            assert page is not None and (source is None or source._page is not page)
            assert len(rig.sessions) == 1
            assert page.on.call_args.args[0] == "popup"
            popup = Mock(spec=async_api.Page)
            popup.is_closed.return_value = False
            page.on.call_args.args[1](popup)
        page.close.assert_awaited_once()
        popup.close.assert_awaited_once()
        if source is not None:
            assert not rig.sessions[0].close.called
            await rig.parser.feed(row("during-refresh"))
            rig.callbacks.on_message.assert_awaited_once()
    finally:
        if source is not None:
            await source.stop()
    rig.sessions[0].close.assert_awaited_once()


async def test_console_login_drains_sender_and_resumes_without_rotation_cooldown(rig, monkeypatch):
    pool = shared_pool(rig)
    monkeypatch.setattr(web, "_default_pool", pool)
    directory = Path(rig.channel.auth_profile_path)
    sender = web.FeishuBrowserTab(directory)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def login():
        async with web.profile_operation(directory, exclusive=True, timeout=2):
            entered.set()
            await resume.wait()

    await sender.start(2)
    maintenance = asyncio.create_task(login())
    try:
        await until(lambda: not sender.profile.available.is_set())
        assert not entered.is_set() and not rig.sessions[0].close.called
        await sender.release(2)
        await asyncio.wait_for(entered.wait(), 2)
        rig.sessions[0].close.assert_awaited_once()
        waiting = asyncio.create_task(sender.start(2))
        await asyncio.sleep(0)
        assert not waiting.done() and len(rig.sessions) == 1
        resume.set()
        await asyncio.wait_for(waiting, 2)
        assert len(rig.sessions) == 2
    finally:
        resume.set()
        await asyncio.wait_for(maintenance, 2)
        await sender.close(2)


async def test_capture_and_sender_tabs_share_context_and_filter_own_messages(rig, tmp_path, monkeypatch):
    pool = shared_pool(rig)
    monkeypatch.setattr(web, "_default_pool", pool)
    directory = tmp_path / "alias" / ".." / "profile"
    source = await rig.start(sessions=None, pool=pool, own_account_ids=frozenset({"own"}))
    first = web.FeishuBrowserTab(directory)
    second = web.FeishuBrowserTab(directory)
    try:
        async with pool._entries[directory.resolve()].navigation:
            opening = asyncio.create_task(first.start(1))
            await asyncio.sleep(0)
            assert not opening.done() and not rig.sessions[0].new_page.called
        first_page = await asyncio.wait_for(opening, 1)
        waiting = asyncio.create_task(second.start(1))
        await asyncio.sleep(0)
        assert first_page is not source._page and not waiting.done()
        assert len(rig.sessions) == 1
        await rig.parser.feed(
            row("own", sender_id="own", quoted_text="Quoted external text"),
            row("external", sender_id="external", quoted_text="Quoted own text"),
        )
        assert rig.callbacks.on_message.await_count == 1
        assert rig.callbacks.on_message.await_args.args[0].sender_id == "external"
        await first.close(1)
        first_page.close.assert_awaited_once()
        second_page = await asyncio.wait_for(waiting, 1)
        assert second_page is not first_page and second_page is not source._page
        assert not rig.sessions[0].close.called
        await source.stop()
        assert not rig.sessions[0].close.called
    finally:
        await first.close(1)
        await second.close(1)
    rig.sessions[0].close.assert_awaited_once()


@pytest.mark.parametrize("trigger", ["pressure", "disconnect"])
async def test_shared_profile_rotates_once_and_recovers_each_observer(rig, tmp_path, trigger):
    pool = shared_pool(rig)
    sibling = Rig(tmp_path)
    try:
        sibling.channel = replace(
            sibling.channel, source_id="sibling", target_endpoint="other-chat",
            auth_profile_path=str(tmp_path / "alias" / ".." / "profile"),
        )
        left = await rig.start(sessions=None, pool=pool)
        right = await sibling.start(sessions=None, pool=pool)
        assert left._page is not right._page and len(rig.sessions) == 1
        old_pages = left._page, right._page
        rig.parser.open_chat.assert_awaited_once_with(old_pages[0], "chat-id")
        sibling.parser.open_chat.assert_awaited_once_with(old_pages[1], "other-chat")
        await until(lambda: rig.probe.rss.await_count == 1)
        assert not sibling.probe.rss.called

        if trigger == "pressure":
            rig.elapsed = 90
            rig.probe.rss.side_effect = [1_610_612_737, 0]
            rig.mem_tick.put_nowait(True)
        else:
            rig.parser.probe.side_effect = ["disconnected", "ready"]
            rig.heartbeat.put_nowait(True)
        await until(lambda: len(rig.parser.edges) == len(sibling.parser.edges) == 2
                    and left._online and right._online)
        assert len(rig.sessions) == 2 and rig.sessions[0].close.await_count == 1
        assert left._page is not right._page and left._page not in old_pages and right._page not in old_pages
        expected = [ONLINE, ONLINE] if trigger == "pressure" else [ONLINE, RECONNECT, ONLINE]
        assert rig.statuses == sibling.statuses == expected
        tab = left._page
        await left.stop()
        tab.close.assert_awaited_once()
        assert not rig.sessions[1].close.called
        await sibling.parser.feed(row("still-live"))
        sibling.callbacks.on_message.assert_awaited_once()
        await right.stop()
        rig.sessions[1].close.assert_awaited_once()
    finally:
        for source in sibling.sources:
            await source.stop()


async def test_apply_hot_add_remove_shared_profile_keeps_independent_watermarks(rig, tmp_path, monkeypatch):
    from fwd.cli import main

    pool = shared_pool(rig)
    monkeypatch.setattr(web, "_default_pool", pool)
    parsers = {"first": Parser(), "second": Parser()}
    settings = main.Settings(
        tmp_path / "reload.db",
        {"FEISHU_DELIVERY_TARGET_ID": "hook", "FEISHU_DELIVERY_WEBHOOK_URL": "https://fixture.invalid/hook"},
        main.Deployment(feishu_pages=parsers, target_conversations={(SenderType.FEISHU_WEBHOOK, "hook"): "dest"}),
    )
    config = main._config(settings.db, settings)
    rows = [
        {"source_id": sid, "source_type": "FEISHU_CHAT", "target_endpoint": str(index) * 19,
         "auth_profile_path": rig.channel.auth_profile_path}
        for index, sid in enumerate(parsers, 1)
    ]

    async def apply(count):
        await config.apply(yaml.safe_dump({
            "customers": [{"customer_id": "c", "customer_name": "Client", "status": "ENABLED"}],
            "sources": rows[:count],
            "rules": [
                {"rule_id": item["source_id"], "customer_id": "c", "source_id": item["source_id"],
                     "dispatch_mode": "PARALLEL", "targets": [
                         {"target_id": "hook", "sender_type": "FEISHU_WEBHOOK", "sender_account_id": ""}
                     ]}
                for item in rows[:count]
            ],
        }))

    await apply(1)
    async with main.build_runtime(settings) as (runtime, snapshots):
        try:
            await runtime.start_sources(("first",))
            original = runtime.sources["first"][1]
            await apply(2)
            await runtime.configure(await anext(snapshots), start=True)
            assert runtime.sources["first"][1] is original and len(rig.sessions) == 1
            first_tab, second_tab = [parser.open_chat.await_args.args[0] for parser in parsers.values()]
            assert first_tab is not second_tab
            now = main._now()
            await asyncio.gather(parsers["first"].feed(row("same", stamp=now + 123)),
                                 parsers["second"].feed(row("same", stamp=now + 456)))
            async with runtime.bindings.store.transaction() as repo:
                assert (await repo.get_source("first")).last_watermark_ms == now + 123
                assert (await repo.get_source("second")).last_watermark_ms == now + 456
            await apply(1)
            await runtime.configure(await anext(snapshots), start=True)
            assert list(runtime.sources) == ["first"] and runtime.sources["first"][1] is original
            second_tab.close.assert_awaited_once()
            first_tab.close.assert_not_awaited()
            assert not rig.sessions[0].close.called
        finally:
            await runtime.stop_sources()
    rig.sessions[0].close.assert_awaited_once()


async def test_failed_rotation_promotes_its_gap_to_real_outage(rig):
    await rig.start()
    await until(lambda: rig.probe.rss.await_count == 1)
    gap = rig.clock + 90_000
    rig.elapsed, rig.clock = 90, gap
    rig.probe.rss.return_value = 1_610_612_737
    rig.parser.open_chat.side_effect = [async_api.TimeoutError("navigation timeout"), None]
    rig.mem_tick.put_nowait(True)
    await until(lambda: rig.statuses == [ONLINE, RECONNECT, ONLINE])
    assert rig.hooks.states[1].offline_since_ms == gap
    assert rig.parser.requests == [(gap, gap + 10_000)]


async def test_public_error_chain_and_no_disclosure(rig, caplog):
    rig.parser.open_chat.side_effect = RuntimeError(URL + SECRET + "<html>")
    with pytest.raises(web.SourceError) as exc:
        await rig.start()
    assert exc.value.__context__ is exc.value.__cause__ is None
    assert rig.waits == [10] * 3 and rig.statuses == [RECONNECT, OFFLINE]
    assert all(s.close.await_count == 1 for s in rig.sessions)
    rig.parser.open_chat.side_effect = None
    src = await rig.start()
    rig.parser.during_history = AsyncMock(side_effect=ValueError(SECRET))
    with pytest.raises(web.SourceError) as failure:
        await src.backfill(last_watermark_ms=1, recovered_at_ms=1000)
    assert failure.value.__cause__ is failure.value.__context__ is None
    for token in (URL, SECRET, "<html>", rig.channel.auth_profile_path):
        assert (
            token
            not in str(exc.value)
            + str(failure.value)
            + repr(rig.hooks.states)
            + caplog.text
        )


@pytest.mark.parametrize(("failure", "reason"), [
    (async_api.TimeoutError("Locator timed out: token=private-token-123"), "browser_timeout"),
    (async_api.Error("Failed to create ProcessSingleton"), "profile_in_use"),
    (async_api.Error("Page.goto: net::ERR_TOO_MANY_REDIRECTS"), "invalid_feishu_redirect"),
    (RuntimeError("database unavailable"), "session_interrupted"),
])
async def test_listener_reports_cause_without_exposing_browser_data(rig, failure, reason):
    rig.parser.open_chat.side_effect = failure
    with capture_logs() as logs, pytest.raises(web.SourceError, match=reason):
        await rig.start()
    first = next(entry for entry in logs if entry["event"] == "Feishu listener interrupted")
    assert first["reason"] == reason
    assert type(failure).__name__ in first["error"]
    assert any("_attempt" in frame for frame in first["frames"])
    assert "private-token-123" not in repr(logs)


async def test_login_required_has_one_actionable_hint(rig):
    rig.parser.probe.return_value = "qr_login"
    with capture_logs() as logs, pytest.raises(web.SourceError, match="login_required"):
        await rig.start()
    hints = [entry for entry in logs if "auth login --source" in entry["event"]]
    assert len(hints) == 1
    assert hints[0]["source_id"] == rig.channel.source_id


async def test_first_poll_must_succeed_before_reconnect_publishes_online(rig):
    first = Observer()
    first.poll = AsyncMock(side_effect=async_api.TimeoutError("poll timed out"))
    second = Observer()
    rig.parser.observe = AsyncMock(side_effect=[first, second])
    await rig.start()
    assert second.polls >= 1
    assert [(s.to_status, s.reason) for s in rig.hooks.states] == [
        (RECONNECT, "browser_timeout"), (ONLINE, "live_ready"),
    ]
    assert rig.hooks.states[-1].offline_since_ms is None


async def test_reconnected_observer_updates_the_cli_database(rig, tmp_path):
    from fwd.cli import main

    db = tmp_path / "state.db"
    store = SQLiteRepositoryStore(db)
    async with store.transaction() as repo:
        await repo.save_source_config(rig.channel)
    bindings = main.SourceBindings(store, main.SQLiteMaintenanceStore(db), AsyncMock(), rig.media, AsyncMock())
    rig.parser.open_chat.side_effect = [async_api.TimeoutError("navigation timeout"), None]
    await rig.start(recovery=bindings)
    status = await main._status(main.Settings(db, {}, main.Deployment()), None, 10)
    assert status["sources"][0]["session_status"] == ONLINE
    async with open_database(db) as conn:
        events = await conn.execute_fetchall(
            "SELECT to_status, reason FROM channel_session_events WHERE source_id=? ORDER BY rowid",
            (rig.channel.source_id,),
        )
    assert [tuple(event) for event in events] == [(RECONNECT, "browser_timeout"), (ONLINE, "live_ready")]


@pytest.mark.parametrize("manual_recovery", [False, True])
async def test_live_delivery_heals_status_without_restarting_the_observer(rig, tmp_path, manual_recovery):
    from fwd.cli import main

    db = tmp_path / "state.db"
    store = (await configure(rig, db)).store
    ingest = IngestionService(store, record_skip=Mock(), clock_ms=lambda: rig.clock)
    rig.callbacks.on_message.side_effect = ingest.on_message
    bindings = main.SourceBindings(store, main.SQLiteMaintenanceStore(db), AsyncMock(), rig.media, AsyncMock())
    change = bindings.session_changed
    online_attempts = 0

    async def fail_first_online(event):
        nonlocal online_attempts
        if event.to_status == ONLINE:
            online_attempts += 1
            if online_attempts == 1:
                raise OSError("temporary database error")
        await change(event)

    bindings.session_changed = AsyncMock(side_effect=fail_first_online)
    rig.parser.open_chat.side_effect = [async_api.TimeoutError("navigation timeout"), None]
    observer = Observer()
    observer.events.append(row("first", stamp=rig.clock))
    next_batch, live = asyncio.Event(), asyncio.Event()

    async def poll():
        if not observer.polls:
            return await original_poll()
        live.set()
        await next_batch.wait()
        return await original_poll()

    original_poll = observer.poll
    observer.poll = poll
    rig.parser.observe = AsyncMock(return_value=observer)
    await rig.start(recovery=bindings)
    await live.wait()
    settings = main.Settings(db, {}, main.Deployment())
    assert (await main._status(settings, None, 10))["sources"][0]["session_status"] == RECONNECT
    if manual_recovery:
        await main._recover_session(settings, rig.channel.source_id, None)
    observer.events.append(row("second", stamp=rig.clock))
    next_batch.set()
    await until(lambda: online_attempts >= 2 and rig.sources[0]._online)
    assert (await main._status(settings, None, 10))["sources"][0]["session_status"] == ONLINE
    assert [call.args[0].native_msg_id for call in rig.callbacks.on_message.await_args_list] == ["first", "second"]
    sender = AsyncMock()
    sender.capabilities = SenderCapabilities(
        supports_single_bubble_mixed=False, supports_image_upload=False,
        supports_recall=False, supports_inline_edit=False,
    )
    sender.send.return_value = "remote"
    await Dispatcher(
        store, resolve_sender=lambda target: sender,
        alerts=bindings.alerts, clock_ms=lambda: rig.clock,
    ).dispatch_due()
    assert {call.args[1].native_msg_id for call in sender.send.await_args_list} == {"first", "second"}
    assert len(rig.sessions) == 2 and not observer.close.called
    async with open_database(db) as conn:
        events = await conn.execute_fetchall(
            "SELECT to_status FROM channel_session_events WHERE source_id=? ORDER BY rowid",
            (rig.channel.source_id,),
        )
    assert [event[0] for event in events] == ([RECONNECT, ONLINE, ONLINE] if manual_recovery else [RECONNECT, ONLINE])


@pytest.mark.parametrize("replace_page", [True, False])
async def test_open_chat_retries_target_closed_or_replaced_frame(rig, monkeypatch, replace_page):
    home = "https://tenant.feishu.cn/next/messenger/"
    parser = protocol.PlaywrightFeishuPageProtocol(home)

    def page():
        value = Mock(spec=async_api.Page, url=home, goto=AsyncMock(return_value=Mock(status=200)),
                     is_closed=Mock(return_value=False))
        value.wait_for_load_state = AsyncMock()
        value.locator.return_value.is_visible = AsyncMock(return_value=False)
        shell = value.locator.return_value.filter.return_value
        shell.count = AsyncMock(return_value=1)
        shell.or_.return_value.first.wait_for = AsyncMock()
        return value

    first = page()
    latest = page() if replace_page else first
    occupied = page()
    context = Mock(pages=[first, occupied])
    first.context = latest.context = context
    initial_wait = first.locator.return_value.filter.return_value.or_.return_value.first.wait_for

    async def transition(*args, **kwargs):
        initial_wait.side_effect = None
        if replace_page:
            first.is_closed.return_value = True
            context.pages = [latest, occupied]
            raise TargetClosedError("Locator.wait_for: Target page, context or browser has been closed")
        raise async_api.Error("Execution context was destroyed, most likely because of a navigation")

    initial_wait.side_effect = transition
    select = AsyncMock()
    monkeypatch.setattr(protocol, "select_chat", select)
    monkeypatch.setattr(protocol, "inspect_chat", AsyncMock(return_value={"login": False, "account": "123", "scroll": False}))
    rig.parser.open_chat = parser.open_chat
    rig.channel = replace(rig.channel, target_endpoint="1" * 19)
    rig.page = first
    fixture_observe = rig.parser.observe
    rig.parser.observe = AsyncMock(side_effect=fixture_observe)
    await rig.start()
    select.assert_awaited_once_with(latest, "1" * 19)
    rig.parser.observe.assert_awaited_once_with(latest)
    latest.wait_for_load_state.assert_awaited_once_with("domcontentloaded")
    first.goto.assert_awaited_once()
    assert len(rig.sessions) == 1 and rig.statuses == [ONLINE]


async def test_messenger_redirect_reuses_only_a_trusted_landing(monkeypatch, tmp_path, rig):
    from fwd.cli import console_profiles, main

    original = "https://www.feishu.cn/next/messenger/"
    actual = "https://new.feishu.cn/next/messenger/"
    account, chat = "2" * 19, "1" * 19
    channel = replace(rig.channel, target_endpoint=chat, auth_profile_path=str(tmp_path))
    deployment = main.Deployment(feishu_home_url=original)
    source = deployment.source(channel, Mock())
    parser = source._parser
    page = Mock(url=actual + "?from=login", goto=AsyncMock(return_value=Mock(status=200)))
    page.context.pages = [page]
    page.locator.return_value.is_visible = AsyncMock(return_value=False)
    shell = page.locator.return_value.filter.return_value
    shell.count = AsyncMock(return_value=1)
    shell.or_.return_value.first.wait_for = AsyncMock()
    select = AsyncMock()
    monkeypatch.setattr(protocol, "select_chat", select)
    monkeypatch.setattr(protocol, "inspect_chat", AsyncMock(return_value={
        "login": False, "account": account, "scroll": False, "online": True, "chat": chat,
    }))
    await parser.open_chat(page, chat)
    page.goto.assert_awaited_once_with(original, wait_until="domcontentloaded")
    assert console_profiles.verified_profile(tmp_path) == (actual, account)
    # A newly constructed adapter reads the persisted landing, even with the old global URL.
    parser = deployment.source(channel, Mock())._parser
    await parser.open_chat(page, chat)
    page.goto.assert_awaited_with(actual, wait_until="domcontentloaded")
    select.reset_mock()
    page.url = "https://other.feishu.cn/next/messenger/"
    with pytest.raises(web.SourceError, match="feishu_tenant_mismatch"):
        await parser.open_chat(page, chat)
    select.assert_not_awaited()
    assert console_profiles.verified_profile(tmp_path) == (actual, account)
    page.url = "https://example.org/next/messenger/"
    with pytest.raises(web.SourceError, match="invalid_feishu_redirect"):
        await parser.open_chat(page, chat)
    page.url = actual
    shell.count.return_value = 0
    page.get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=1)
    with pytest.raises(web.SourceError, match="feishu_page_not_found"):
        await parser.open_chat(page, chat)
    page.goto.return_value = Mock(status=404)
    with pytest.raises(web.SourceError, match="feishu_page_not_found"):
        await parser.open_chat(page, chat)


class Gone(Exception):
    pass


class Process:
    def __init__(self, pid, args, rss):
        self.pid = pid
        self.args = args
        self.size = rss
        self.born = float(pid)
        self.descendants = []

    def cmdline(self):
        return self.args

    def children(self, *, recursive):
        assert recursive is True
        return self.descendants

    def memory_info(self):
        return SimpleNamespace(rss=self.size)

    def create_time(self):
        return self.born

    def is_running(self):
        return True

    def status(self):
        return "running"


async def test_default_driver_root_and_rss(rig, monkeypatch, tmp_path):
    calls = []
    parent = Process(1, [], 999)
    root = Process(10, [], 400_000_000)
    child = Process(11, [], 400_000_000)
    root.descendants = [child, child]
    process_map = {10: root}

    def proc(pid=None):
        if pid is None:
            return parent
        if pid not in process_map:
            raise Gone()
        return process_map[pid]

    monkeypatch.setattr(
        web, "_psutil", SimpleNamespace(Process=proc, NoSuchProcess=Gone)
    )

    async def close():
        calls.append("context.close")
        process_map.pop(10)

    context = SimpleNamespace(
        pages=[], new_page=AsyncMock(return_value=rig.page), close=close
    )

    async def launch(directory, *, headless, locale, args):
        assert directory == (tmp_path / "profile").resolve() and headless is True
        assert locale == "zh-CN"
        calls.append("launch")
        root.args = [args[0], f"--user-data-dir={directory}"]
        child.args = [*root.args, "--type=renderer"]
        parent.descendants = [
            child,
            Process(12, [args[0], f"--user-data-dir={tmp_path}"], 999),
            Process(13, ["--other", root.args[1]], 999),
            root,
        ]
        return context

    async def stop_driver():
        calls.append("driver.stop")

    driver = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=launch), stop=stop_driver
    )
    monkeypatch.setattr(
        async_api,
        "async_playwright",
        lambda: SimpleNamespace(start=AsyncMock(return_value=driver)),
    )
    src = await rig.start(sessions=None, memory=None)
    identity = web.RootProcess(10, 10)
    assert await web.PsutilMemoryProbe().rss(identity) == 800_000_000
    root.born += 1
    with pytest.raises(Exception, match="browser_io_failed") as error:
        await web.PsutilMemoryProbe().rss(identity)
    assert error.value.__cause__ is error.value.__context__ is None
    assert not rig.sessions
    await src.stop()
    assert calls == ["launch", "context.close", "driver.stop"]


async def test_default_probe_ambiguous_root_and_permissions(monkeypatch, tmp_path):
    args = ["--tag", f"--user-data-dir={tmp_path}"]
    parent = Process(1, [], 0)
    parent.descendants = [Process(n, args, 1) for n in (10, 11)]
    monkeypatch.setattr(
        web, "_psutil", SimpleNamespace(Process=lambda: parent, NoSuchProcess=Gone)
    )
    with pytest.raises(web.SourceError, match="ambiguous_browser_root"):
        web._find_root(tmp_path, "--tag")

    def denied(*args):
        raise PermissionError(SECRET)

    monkeypatch.setattr(web._psutil, "Process", denied)
    with pytest.raises(Exception, match="browser_io_failed") as exc:
        await web.PsutilMemoryProbe().rss(web.RootProcess(1, 1))
    assert exc.value.__cause__ is exc.value.__context__ is None
    assert SECRET not in repr(exc.value)


async def test_linux_memory_probe_counts_shared_pages_proportionally(monkeypatch):
    root = Process(10, [], 600_000_000)
    child = Process(11, [], 400_000_000)
    root.descendants = [child, child]
    root.memory_full_info = lambda: SimpleNamespace(pss=450_000_000)
    child.memory_full_info = lambda: SimpleNamespace(pss=250_000_000)
    monkeypatch.setattr(web, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(web, "_psutil", SimpleNamespace(Process=lambda _: root, NoSuchProcess=Gone))
    assert await web.PsutilMemoryProbe().rss(web.RootProcess(10, 10)) == 700_000_000
    child.memory_full_info = lambda: SimpleNamespace()
    assert await web.PsutilMemoryProbe().rss(web.RootProcess(10, 10)) == 1_000_000_000


async def test_driver_stop_drains_eof_and_waits_for_remaining_chromium_child(monkeypatch, tmp_path):
    stopped, retrieved = asyncio.Event(), asyncio.Event()

    class DriverError(asyncio.Future):
        def exception(self):
            retrieved.set()
            return super().exception()

    failure = DriverError()
    root, child = Process(10, [], 10), Process(11, [], 10)
    root.descendants = [child]
    processes = {10: root, 11: child}

    def process(pid):
        if pid not in processes:
            raise Gone()
        return processes[pid]

    async def close_context():
        processes.pop(10)

    async def stop_driver():
        failure.set_exception(Exception("Connection closed while reading from the driver"))
        stopped.set()

    context = SimpleNamespace(close=close_context)
    driver = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=AsyncMock(return_value=context)),
        stop=stop_driver,
    )
    manager = SimpleNamespace(
        start=AsyncMock(return_value=driver),
        _client=SimpleNamespace(_transport=SimpleNamespace(on_error_future=failure)),
    )
    monkeypatch.setattr(async_api, "async_playwright", lambda: manager)
    monkeypatch.setattr(web, "_psutil", SimpleNamespace(Process=process, NoSuchProcess=Gone))
    monkeypatch.setattr(web, "_find_root", lambda *_: web.RootProcess(10, 10))
    session = web.PlaywrightSession(tmp_path)
    await session.start()
    close = asyncio.create_task(session.close())
    try:
        await stopped.wait()
        await retrieved.wait()
        assert not close.done()
        processes.pop(11)
        assert await asyncio.wait_for(close, 2)
    finally:
        if not close.done():
            close.cancel()
            await asyncio.gather(close, return_exceptions=True)


def png():
    with io.BytesIO() as stream:
        Image.new("RGB", (2, 2)).save(stream, format="PNG")
        return stream.getvalue()


async def test_stop_during_default_driver_handshake(monkeypatch, rig):
    entered, release = asyncio.Event(), asyncio.Event()
    driver = SimpleNamespace(
        stop=AsyncMock(),
        chromium=SimpleNamespace(launch_persistent_context=AsyncMock()),
    )

    async def handshake():
        entered.set()
        await release.wait()
        return driver

    monkeypatch.setattr(
        async_api, "async_playwright", lambda: SimpleNamespace(start=handshake)
    )
    src = rig.source(sessions=None)
    task = asyncio.create_task(src.start(rig.channel, rig.callbacks))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    driver.stop.assert_awaited_once()
    driver.chromium.launch_persistent_context.assert_not_awaited()
    assert not rig.statuses
    await rig.start()


class JournalHooks(Hooks):
    """Composition fixture: durability and administrator outbox share a SQLite transaction."""

    def __init__(self, path):
        super().__init__()
        self.path = path
        self.store = SQLiteRepositoryStore(path)

    async def read(self, source):
        async with self.store.transaction() as repo:
            channel = await repo.get_source(source)
        async with open_database(self.path) as db:
            ranges = await db.execute_fetchall(
                "SELECT value, updated_at_ms FROM system_meta WHERE key LIKE ? ORDER BY value",
                ("skip/" + source + "/%",),
            )
        return web.RecoveryState(
            channel.last_watermark_ms, channel.offline_since_ms, tuple(ranges)
        )

    async def session_changed(self, change):
        async with self.store.transaction() as repo:
            before = await repo.get_source(change.source_id)
            await repo.record_session_change(
                source_id=change.source_id,
                account_id="",
                from_status=before.session_status,
                to_status=change.to_status,
                offline_since_ms=change.offline_since_ms,
                reason=change.reason,
                created_at_ms=change.occurred_at_ms,
            )
        self.states.append(change)

    async def has_message(self, source, mid):
        async with self.store.transaction() as repo:
            return await repo.find_native_message(source, mid) is not None

    async def checkpoint_ingested(self, source, mid):
        async with self.store.transaction() as repo:
            message = await repo.find_native_message(source, mid)
            channel = await repo.get_source(source)
            if message and channel.last_watermark_ms < message.source_created_ms:
                await repo.record_ingestion(
                    source,
                    source_created_ms=message.source_created_ms,
                    ingested_at_ms=message.ingested_at_ms,
                )

    async def backfill_skipped(self, source, start, end):
        key = f"skip/{source}/{start}"
        async with open_database(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "INSERT OR IGNORE INTO system_meta(key,value,updated_at_ms) VALUES (?,?,?)",
                (key, start, end),
            )
            if cursor.rowcount == 1:
                await db.execute(
                    "INSERT INTO pending_alerts(created_at_ms,redacted_text) VALUES (?,?)",
                    (end, f"BACKFILL_SKIPPED {start} {end}"),
                )
            else:
                await db.execute(
                    "UPDATE system_meta SET updated_at_ms=MAX(updated_at_ms,?) WHERE key=?",
                    (end, key),
                )
            await db.commit()


async def configure(rig, path, *, offline=None, watermark=0):
    hooks = JournalHooks(path)
    rig.channel = replace(
        rig.channel,
        own_account_ids=("own",),
        offline_since_ms=offline,
        last_watermark_ms=watermark,
    )
    async with hooks.store.transaction() as repo:
        await repo.save_source_config(rig.channel)
        await repo.save_customer(
            Customer(
                customer_id="c",
                customer_name="C",
                status=EnableStatus.ENABLED,
                created_at_ms=0,
                updated_at_ms=0,
            )
        )
        for rule_id, white, black in [
            ("white", ("author",), ()),
            ("black", (), ("blocked",)),
        ]:
            target = ForwardTarget(
                target_id=rule_id,
                sender_type=SenderType.FEISHU_APP_BOT,
                sender_account_id="bot",
            )
            await repo.save_rule(
                ForwardRule(
                    rule_id=rule_id,
                    customer_id="c",
                    source_id="source",
                    targets=(target,),
                    dispatch_mode=DispatchMode.PARALLEL,
                    effective_start_time_ms=1,
                    rule_updated_at_ms=1,
                    speaker_whitelist=white,
                    speaker_blacklist=black,
                    include_keywords=("BTC",),
                )
            )
    return hooks


async def test_wal_long_outage_then_cold_recovery(rig, tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        path = Path(folder) / "recovery.db"
        since, end = rig.clock - 3_900_000, rig.clock
        hooks = await configure(rig, path, offline=since, watermark=1)
        ingest = IngestionService(hooks.store, record_skip=Mock())
        callbacks = AsyncMock()
        callbacks.on_message.side_effect = ingest.on_message
        rows = [row(str(i), since + i) for i in range(19)] + [row("last", end)]
        rig.parser.rows = rows
        src = await rig.start(recovery=hooks, callbacks=callbacks)
        await rig.parser.feed(*rows)
        await src.stop()
        async with open_database(path) as db:
            assert await db.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
            assert await db.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
            assert await db.execute_fetchall(
                "SELECT COUNT(*) FROM source_messages"
            ) == [(0,)]
            assert await db.execute_fetchall("SELECT COUNT(*) FROM delivery_tasks") == [
                (0,)
            ]
            assert await db.execute_fetchall(
                "SELECT redacted_text FROM pending_alerts"
            ) == [(f"BACKFILL_SKIPPED {since} {end}",)]
        assert not callbacks.mock_calls and not rig.parser.requests
        reopened = JournalHooks(path)
        assert (await reopened.read("source")).last_watermark_ms == 1
        await reopened.session_changed(
            web.SessionChange("source", RECONNECT, "lost", end + 1, end + 1)
        )
        rig.clock = end + 300
        rig.parser.rows = [*rows, row("fresh", end + 200)]
        src = await rig.start(recovery=reopened, callbacks=callbacks)
        await rig.parser.feed(*rows)
        await src.stop()
        assert rig.parser.requests == [(1, rig.clock)]
        assert callbacks.on_message.await_count == 1
        async with open_database(path) as db:
            assert await db.execute_fetchall("SELECT msg_uid FROM source_messages") == [
                ("source:fresh",)
            ]
            assert await db.execute_fetchall("SELECT COUNT(*) FROM delivery_tasks") == [
                (2,)
            ]
            assert await db.execute_fetchall("SELECT COUNT(*) FROM pending_alerts") == [
                (1,)
            ]
        assert (await reopened.read("source")).last_watermark_ms == end + 200
    assert not list(tmp_path.iterdir())


async def test_stop_drains_started_callback_and_preserves_cancellation(rig):
    entered, release = asyncio.Event(), asyncio.Event()

    async def callback(msg):
        entered.set()
        await release.wait()

    rig.callbacks.on_message.side_effect = callback
    src = await rig.start()
    rig.parser.edges[-1].events.append(row())
    await entered.wait()
    stopping = asyncio.create_task(src.stop())
    await asyncio.sleep(0)
    assert not stopping.done() and not rig.sessions[0].close.called
    release.set()
    await stopping
    assert rig.statuses == [ONLINE] and rig.sessions[0].close.await_count == 1
    cancelled = asyncio.CancelledError("cancelled handshake")
    rig.parser.open_chat.side_effect = cancelled
    with pytest.raises(asyncio.CancelledError) as failure:
        await rig.start()
    assert failure.value is cancelled and rig.sessions[1].close.await_count == 1
    rig.parser.open_chat.side_effect = None
    await rig.start()


async def test_untrusted_http_and_screenshot_provider(rig):
    img = web.DOMImage(url="https://external.invalid/secret", mode="http")
    handle = SimpleNamespace(screenshot=AsyncMock(return_value=png()))
    shot = web.DOMImage(url=URL, mode="screenshot", element=handle)

    async def browser(*, orig_url, data):
        assert await data() == png()
        return web.ImageAsset(orig_url="opaque", local_path="cached", status="ok")

    rig.media.from_browser.side_effect = browser
    await rig.start()
    await rig.parser.feed(row(msg_type="RICH", images=(img, shot)))
    msg = rig.callbacks.on_message.await_args.args[0]
    assert [a.status for a in msg.image_assets] == ["failed", "ok"]
    handle.screenshot.assert_awaited_once_with(type="png")
    rig.media.fetch_http.assert_not_awaited()
    rig.page.context.cookies.assert_not_awaited()


async def test_public_backfill_concurrency_and_cancelled_call_releases_lock(rig):
    src = await rig.start()
    entered, release = asyncio.Event(), asyncio.Event()

    async def block():
        entered.set()
        await release.wait()

    rig.parser.during_history = block
    kwargs = dict(last_watermark_ms=42, recovered_at_ms=rig.clock)
    first = asyncio.create_task(src.backfill(**kwargs))
    await entered.wait()
    calls = [asyncio.create_task(src.backfill(**kwargs)) for _ in range(3)]
    await asyncio.sleep(0)
    assert len(rig.parser.requests) == 1
    first.cancel("caller_cancelled")
    with pytest.raises(asyncio.CancelledError, match="caller_cancelled"):
        await first
    release.set()
    await asyncio.gather(*calls)
    assert rig.parser.requests == [(42, rig.clock)] * 2


async def test_real_services_format_filter_edit_recall_and_media(rig, tmp_path, caplog):
    with TemporaryDirectory(dir=tmp_path) as folder:
        path = Path(folder) / "messages.db"
        hooks = await configure(rig, path)
        sender = AsyncMock()
        sender.capabilities = SenderCapabilities(
            supports_single_bubble_mixed=True,
            supports_image_upload=True,
            supports_recall=True,
            supports_inline_edit=True,
        )
        sender.send.return_value = "remote"
        options = dict(
            resolve_sender=lambda target: sender,
            clock_ms=lambda: 1_000,
            alerts=AlertService(hooks.store, primary=AsyncMock(), fallback=AsyncMock()),
        )
        skipped = []
        ingest = IngestionService(hooks.store, record_skip=skipped.append)
        mutations = MutationService(hooks.store, **options)
        callbacks = SimpleNamespace(
            on_message=ingest.on_message,
            on_edit=mutations.on_edit,
            on_recall=mutations.on_recall,
        )

        async def stored(mid):
            async with hooks.store.transaction() as repo:
                msg = await repo.find_native_message("source", mid)
                return msg, (await repo.tasks_for_message(msg.msg_uid) if msg else [])

        wire, sleeps = [], []

        def respond(req):
            wire.append(req)
            return httpx.Response(
                403 if req.url.path == "/fail" else 200, content=png()
            )

        async def delay(seconds):
            sleeps.append(seconds)

        async def evaluate(script, arg=None):
            if arg is None:
                return "UA"
            assert arg["credentials"] == "include" and 'redirect: "error"' in script
            return base64.b64encode(png()).decode()

        rig.page.evaluate = evaluate
        photos = (
            web.DOMImage(url=URL),
            web.DOMImage(url="https://feed.invalid/fail?token=" + SECRET),
            web.DOMImage(url="blob:https://feed.invalid/123", mode="fetch"),
        )
        rich = row("rich", msg_type="RICH", images=photos)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            media = MediaManager(
                client=client, cache_dir=Path(folder) / "cache", sleep=delay
            )
            src = await rig.start(recovery=hooks, media=media, callbacks=callbacks)
            await rig.parser.feed(
                rich,
                row("quote", msg_type="QUOTE", quoted_text=None),
                row(
                    "card",
                    msg_type="CARD",
                    card_title="BTC",
                    card_link="https://a.invalid",
                ),
                row("empty", msg_type="CARD"),
                row("file", stamp=10_000, msg_type="FILE"),
                row("url", msg_type=MessageType.LINK),
                row(
                    "photo", msg_type=MessageType.IMAGE, raw_text="", images=photos[:1]
                ),
                row("blk", sender_id="blocked"),
                row("other", sender_id="other"),
                row("own", stamp=20_000, sender_id="own"),
                row("lower", raw_text="btc"),
                row("dup", stamp=150),
                row("dup", stamp=150),
            )
            msg, tasks = await stored("rich")
            assert msg.msg_type == MessageType.MIXED and msg.raw_text == rich.raw_text
            assert [a.status for a in msg.image_assets] == [
                "ok",
                "failed",
                "ok",
            ] and len(tasks) == 2
            assert [r.url.path for r in wire] == [
                "/live",
                "/fail",
                "/fail",
                "/fail",
                "/live",
            ]
            assert all(
                r.headers["cookie"] == "sid=" + SECRET
                and r.headers["referer"] == URL
                and r.headers["user-agent"] == "UA"
                for r in wire
            )
            assert sleeps == [2, 2] and SECRET not in caplog.text + repr(
                msg.image_assets
            )
            assert skipped == ["empty_card_skipped", "attachment_skipped"]
            assert (await stored("quote"))[
                0
            ].raw_text == "【引用消息】[原消息为非文本内容]\n\n" + rich.raw_text
            assert (await stored("card"))[
                0
            ].raw_text == "【BTC】\n原文链接：https://a.invalid"
            assert (await stored("url"))[0].raw_text == rich.raw_text
            assert (await stored("url"))[0].msg_type == MessageType.LINK
            assert (await stored("photo"))[0].msg_type == MessageType.IMAGE
            for mid in ("empty", "file", "own"):
                assert await stored(mid) == (None, [])
            assert not (await stored("blk"))[1] and not (await stored("lower"))[1]
            assert [t.target_id for t in (await stored("other"))[1]] == ["black"]
            assert (await hooks.read("source")).last_watermark_ms == 150
            rig.parser.read_snapshot.return_value = replace(rich, raw_text="BTC edited")
            await rig.parser.feed(web.Edit("rich", 160))
            edited = (await stored("rich"))[0]
            assert (
                edited.image_assets == msg.image_assets
                and edited.source_state == SourceState.EDITED
            )
            assert edited.raw_text == "BTC edited" and len(wire) == 5
            rig.parser.read_snapshot.return_value = row("card", msg_type="CARD")
            await rig.parser.feed(web.Edit("card", 170))
            assert (
                hooks.errors == ["empty_edited_card"]
                and (await stored("card"))[0].source_state == SourceState.ACTIVE
            )
            rig.parser.read_snapshot.return_value = row(
                "card", msg_type="CARD", card_summary="BTC summary"
            )
            await rig.parser.feed(web.Edit("card", 175))
            card = (await stored("card"))[0]
            assert (card.msg_type, card.raw_text) == (
                MessageType.CARD_DOWNGRADED,
                "BTC summary",
            )
            rig.parser.read_snapshot.return_value = row(
                "quote", msg_type="QUOTE", quoted_text="ref", raw_text="BTC new"
            )
            await rig.parser.feed(
                web.Edit("quote", 180), web.Recall("quote", 181), web.Edit("quote", 179)
            )
            quote, tasks = await stored("quote")
            assert (
                quote.msg_type == MessageType.QUOTE_DOWNGRADED
                and quote.raw_text == "【引用消息】ref\n\nBTC new"
            )
            assert quote.source_state == SourceState.RECALLED and all(
                t.status == DeliveryStatus.CANCELLED for t in tasks
            )
            await Dispatcher(hooks.store, **options).dispatch_due()
            delivered = [c.args[1] for c in sender.send.await_args_list]
            sent_rich = [m for m in delivered if m.native_msg_id == "rich"]
            assert len(sent_rich) == 2 and all(
                m.raw_text == "BTC edited" for m in sent_rich
            )
            assert all(
                [a.status for a in m.image_assets] == ["ok", "ok"] for m in sent_rich
            )
            assert all("失败" not in m.raw_text for m in delivered)
            rig.parser.read_snapshot.return_value = row(
                "rich", msg_type="RICH", raw_text="BTC no images"
            )
            await rig.parser.feed(web.Edit("rich", 190))
            edited = (await stored("rich"))[0]
            assert edited.msg_type == MessageType.TEXT and edited.image_assets == ()
            await src.stop()
            assert not client.is_closed
    assert not list(tmp_path.iterdir())


async def test_live_page_navigation_keeps_sender_and_recovers_after_assistant_reply(rig, tmp_path, monkeypatch):
    pool = shared_pool(rig)
    monkeypatch.setattr(web, "_default_pool", pool)
    source = await rig.start(sessions=None, pool=pool, own_account_ids=frozenset({"own"}))
    original = source._page
    sender = web.FeishuBrowserTab(tmp_path / "profile")
    try:
        target = await sender.start(2)
        await rig.parser.feed(row("before"))
        observer = rig.parser.edges[0]
        observer.poll = AsyncMock(side_effect=async_api.Error(
            "JSHandle.evaluate: Execution context was destroyed, most likely because of a navigation"
        ))
        await until(lambda: RECONNECT in rig.statuses)
        original.close.assert_awaited_once()
        assert len(rig.parser.edges) == 1 and not target.close.called
        await sender.release(2)
        await until(lambda: rig.statuses == [ONLINE, RECONNECT, ONLINE])
        assert source._page is not original and rig.parser.requests
        assert await sender.start(2) is target
        await rig.parser.feed(row("own", sender_id="own"), row("after"))
        assert [call.args[0].native_msg_id for call in rig.callbacks.on_message.await_args_list] == [
            "before", "after",
        ]
        assert len(rig.sessions) == 1 and not rig.sessions[0].close.called
    finally:
        await sender.close(2)


@pytest.mark.parametrize("stalls", [1, 2])
async def test_history_timeout_keeps_healthy_observer_and_shared_browser(rig, stalls):
    rig.hooks.state = web.RecoveryState(rig.clock - 10, rig.clock - 5)
    rig.parser.rows = [row("missed", rig.clock - 3)]

    async def blocked_viewport():
        if len(rig.parser.requests) == 1:
            rig.parser.edges[-1].events.append(row("buffered", rig.clock))
        if len(rig.parser.requests) <= stalls:
            raise TimeoutError()

    rig.parser.during_history = blocked_viewport
    await rig.start()
    await rig.parser.feed(row("live", rig.clock + 1))
    expected = (["missed"] if stalls == 1 else []) + ["buffered", "live"]
    assert [call.args[0].native_msg_id for call in rig.callbacks.on_message.await_args_list] == expected
    assert len(rig.sessions) == 1 and rig.statuses == [ONLINE]
    assert len(rig.parser.requests) == 2 and rig.parser.requests[0] == rig.parser.requests[1]
