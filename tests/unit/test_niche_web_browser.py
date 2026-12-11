"""Task 25. Synthetic DOM evidence, stubbed Chromium/psutil and local WAL only."""

import ast
import asyncio
import base64
import inspect
import io
import socket
from collections import deque
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from PIL import Image
from playwright import async_api

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.media.media_manager import MediaManager
from fwd.adapters.sources import niche_web_browser as web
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
    ImageAsset,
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
TEXT = web.Snapshot(
    msg_type=MessageType.TEXT,
    raw_text="  same\ntext  ",
    images=(),
    sender_id="author",
    sender_name="Author",
)


def new(mid=None, snap=TEXT, stamp=100, **kw):
    return web.NewMessage(
        native_msg_id=mid, content=snap, source_created_ms=stamp, **kw
    )


def change(mid, stamp, snap):
    return web.Edit(native_msg_id=mid, updated_at_ms=stamp, content=snap)


def receipt(mid, stamp):
    return web.Recall(native_msg_id=mid, updated_at_ms=stamp)


def mixed(*images):
    return replace(TEXT, msg_type=MessageType.MIXED, images=images)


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


class Observation:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.polls = 0
        self.closed = 0

    async def poll(self):
        self.polls += 1
        batch = await self.queue.get()
        if isinstance(batch, Exception):
            raise batch
        return batch

    async def close(self):
        self.closed += 1


class Site:
    """Fixture DOM. Mounting rows (including recycled rows) has no append evidence."""

    def __init__(self):
        self.rows = []
        self.login = "authenticated"
        self.present = True
        self.edges = []
        self.edge_attempts = 0
        self.on_install = None

    async def login_state(self, page):
        return self.login

    async def establish_live_edge(self, page):
        self.edge_attempts += 1
        if not self.present:
            return None
        obs = Observation()
        self.edges.append((tuple(self.rows), obs))
        if self.on_install:
            self.on_install(obs)
        return obs

    @property
    def current(self):
        return self.edges[-1][1]

    def append(self, *events):
        self.current.queue.put_nowait(web.DomBatch(events))

    async def consumed(self, *events):
        obs = self.current
        await until(lambda: obs.polls > 0 and obs.queue.empty())
        count = obs.polls
        self.append(*events)
        await until(lambda: obs.polls > count)


class Session:
    def __init__(self, page):
        self.page = page
        self.start = AsyncMock()
        self.navigate = AsyncMock(return_value=page)
        self.root_process = AsyncMock(return_value=web.RootProcess(17, 123))
        self.close = AsyncMock(return_value=True)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.waits = []

    async def sleep(self, seconds):
        if seconds == 30.0:  # Idle memory ticker is manually advanced in probe tests.
            await asyncio.Future()
        self.waits.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class Rig:
    def __init__(self, tmp_path):
        self.channel = SourceChannel(
            source_id="source",
            source_type=SourceType.NICHE_WEB_BROWSER,
            auth_profile_path=str(tmp_path / "profile"),
            target_endpoint=URL,
        )
        self.site = Site()
        self.page = SimpleNamespace(
            url=URL,
            context=SimpleNamespace(
                cookies=AsyncMock(return_value=[{"name": "sid", "value": SECRET}])
            ),
            evaluate=AsyncMock(return_value="UA"),
        )
        self.sessions = []
        self.factory = Mock()
        self.factory.create.side_effect = self.create
        self.media = AsyncMock()
        self.probe = AsyncMock()
        self.probe.rss.return_value = 10
        self.callbacks = AsyncMock()
        self.states = []
        self.clock = Clock()
        self.sources = []

    def create(self, directory):
        session = Session(self.page)
        self.sessions.append(session)
        return session

    async def report(self, state):
        self.states.append(state)

    def source(self, **overrides):
        opts = dict(
            site=self.site,
            media=self.media,
            factory=self.factory,
            memory_probe=self.probe,
            report_state=self.report,
            sleep=self.clock.sleep,
            monotonic=lambda: self.clock.now,
            clock_ms=lambda: 123456,
        )
        src = web.NicheWebBrowserSource(**(opts | overrides))
        self.sources.append(src)
        return src

    async def start(self, *, callbacks=None, **opts):
        src = self.source(**opts)
        await src.start(self.channel, callbacks or self.callbacks)
        return src

    @property
    def statuses(self):
        return [s.to_status for s in self.states]


@pytest.fixture
async def rig(tmp_path):
    rig = Rig(tmp_path)
    yield rig
    for src in rig.sources:
        await src.stop()


@pytest.mark.parametrize(
    "key,value",
    [
        ("poll_interval_s", 0),
        ("timeout_s", -1),
        ("memory_check_s", float("nan")),
        ("poll_interval_s", float("inf")),
        ("memory_limit_bytes", True),
        ("timeout_s", True),
        ("memory_limit_bytes", 1.5),
        ("memory_limit_bytes", 0),
    ],
)
def test_numeric_limits(rig, key, value):
    with pytest.raises(ValueError):
        rig.source(**{key: value})


def test_construction_and_safe_representations(rig, monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("unexpected background work during construction")

    monkeypatch.setattr(asyncio, "create_task", fail)
    src = rig.source()
    assert not hasattr(src, "backfill")
    rig.factory.create.assert_not_called()
    for obj in (
        src,
        web.PlaywrightSession(Path(SECRET)),
        web.PlaywrightSessionFactory(),
        web.PsutilMemoryProbe(),
        web.RootProcess(1, 1),
        web.SessionChange(SECRET, ONLINE, SECRET, 1),
        new(SECRET),
        mixed(web.DOMImage(url=URL + SECRET)),
        web.DomBatch((new(SECRET),)),
        web.TextEdit(base_revision_ms=1, raw_text=SECRET),
        change(SECRET, 1, TEXT),
        receipt(SECRET, 1),
        web.DOMImage(url=URL + SECRET),
    ):
        assert repr(obj) == f"<{type(obj).__name__}>"


@pytest.mark.parametrize(
    "fields",
    [
        {"source_type": SourceType.FEISHU_CHAT},
        {"target_endpoint": ""},
        {"auth_profile_path": " "},
        {"target_endpoint": "https://s.invalid:bad/" + SECRET},
    ],
)
async def test_bad_config(rig, fields):
    with pytest.raises(web.SourceError) as error:
        await rig.source().start(replace(rig.channel, **fields), rig.callbacks)
    assert error.value.__cause__ is error.value.__context__ is None
    assert SECRET not in str(error.value)
    assert not rig.sessions


async def test_history_live_edge_identities_retry_and_reconstruction(rig):
    image = web.DOMImage(url=URL + "/img")
    snap = mixed(image)
    rig.media.fetch_http.return_value = ImageAsset(
        orig_url="img", local_path="", status="failed"
    )
    allocations = {}

    async def sequence_for(*, source_id, occurrence_key):
        return allocations.setdefault((source_id, occurrence_key), len(allocations) + 1)

    allocator = SimpleNamespace(sequence_for=AsyncMock(side_effect=sequence_for))
    first = new(snap=snap, occurrence_key="first")
    second = new(snap=snap, occurrence_key="second")
    rig.site.rows = [new(snap=snap, occurrence_key=str(i)) for i in range(50)]
    awaitable_results = deque([ValueError(SECRET)])

    async def retry(message):
        if awaitable_results:
            raise awaitable_results.popleft()

    rig.callbacks.on_message.side_effect = retry
    rig.site.on_install = lambda obs: obs.queue.put_nowait(web.DomBatch((first,)))
    src = await rig.start(sequences=allocator)
    await until(lambda: rig.site.current.polls == 2)
    assert len(rig.site.edges[0][0]) == 50
    assert allocator.sequence_for.await_count == rig.media.fetch_http.await_count == 1
    await rig.site.consumed(first, second, new("1"), new(sequence=1))
    calls = [c.args[0] for c in rig.callbacks.on_message.await_args_list]
    assert calls[0] is calls[1]
    assert calls[0].source_created_ms == calls[2].source_created_ms == 100
    assert calls[0].native_msg_id is calls[2].native_msg_id is None
    assert len({msg.msg_uid for msg in calls}) == 4
    assert rig.media.fetch_http.await_count == allocator.sequence_for.await_count == 2
    await src.stop()
    rig.site.on_install = None
    await rig.start(sequences=allocator)
    await rig.site.consumed(first, new(occurrence_key="third"))
    later = [c.args[0].msg_uid for c in rig.callbacks.on_message.await_args_list[-2:]]
    assert later[0] == calls[0].msg_uid and later[1] not in {
        msg.msg_uid for msg in calls
    }


async def test_unproven_identity_never_issues_message(rig):
    await rig.start()
    rig.site.append(new())
    await until(lambda: rig.statuses[-1] == OFFLINE)
    assert rig.states[-1].reason == "unproven_identity"
    rig.callbacks.on_message.assert_not_awaited()


async def test_virtual_list_full_edits_and_explicit_recall(rig):
    imgs = tuple(web.DOMImage(url=URL + f"/{n}") for n in (1, 2))
    assets = tuple(
        ImageAsset(orig_url=i.url, local_path="", status="failed") for i in imgs
    )
    rig.media.fetch_http.side_effect = list(assets)
    await rig.start()
    await rig.site.consumed(new("n", mixed(*imgs)))
    for rows in ([], ["old row"], ["other", "old row"], ["recycled"]):
        rig.site.rows[:] = rows
        await rig.site.consumed()
    patch = web.TextEdit(base_revision_ms=100, raw_text="edited")
    await rig.site.consumed(
        change(None, 101, TEXT),
        receipt(None, 120),
        change("missing", 110, patch),
        change("n", 110, replace(patch, base_revision_ms=99)),
        change("n", 110, replace(TEXT, images=None)),
        change("n", 110, patch),
        change("n", 111, TEXT),
    )
    assert [c.args[0].image_assets for c in rig.callbacks.on_edit.await_args_list] == [
        assets,
        (),
    ]
    assert rig.media.fetch_http.await_count == 2
    rig.callbacks.on_recall.assert_not_awaited()
    await rig.site.consumed(
        receipt("n", 120), receipt("n", 120), change("n", 125, TEXT)
    )
    rig.callbacks.on_recall.assert_awaited_once_with(
        source_id="source",
        native_msg_id="n",
        updated_at_ms=120,
    )


async def test_expired_live_or_at_start(rig):
    src = await rig.start()
    rig.site.login = "expired"
    rig.site.append()
    await until(lambda: rig.statuses[-1] == OFFLINE)
    await src.stop()
    assert rig.statuses == [ONLINE, OFFLINE]
    with pytest.raises(web.SourceError, match="login_expired") as exc:
        await rig.start()
    assert exc.value.__context__ is exc.value.__cause__ is None
    assert rig.statuses == [ONLINE, OFFLINE, OFFLINE]
    assert all(s.close.await_count == 1 for s in rig.sessions)


async def test_container_exact_threshold_at_start(rig):
    rig.site.present = False
    samples = []

    async def sleep(duration):
        if duration == 30:
            await asyncio.Future()
        samples.append((rig.clock.now, list(rig.statuses)))
        rig.clock.now += duration
        await asyncio.sleep(0)

    with pytest.raises(web.SourceError, match="container_missing"):
        await rig.start(sleep=sleep, poll_interval_s=59.999)
    assert samples == [(0.0, []), (59.999, [])]
    assert rig.clock.now == 60 and rig.statuses == [OFFLINE]
    assert rig.site.edge_attempts == 3


async def test_container_returns_before_deadline_then_new_deadline(rig):
    rig.site.present = False

    async def sleep(duration):
        if duration == 30:
            await asyncio.Future()
        rig.clock.now += duration
        if rig.clock.now == 59.999:
            rig.site.present = True
        await asyncio.sleep(0)

    await rig.start(sleep=sleep, poll_interval_s=59.999)
    # A healthy empty container can remain silent for hours.
    rig.clock.now += 7200
    await rig.site.consumed()
    old = rig.site.current
    rig.site.rows[:] = ["gap"]
    old.queue.put_nowait(web.DomBatch(container_present=False))
    await until(lambda: len(rig.site.edges) == 2)
    assert old.closed == 1 and rig.site.edges[-1][0] == ("gap",)
    assert rig.statuses == [ONLINE] and not rig.callbacks.mock_calls
    rig.site.present = False
    start = rig.clock.now
    rig.site.current.queue.put_nowait(web.DomBatch(container_present=False))
    await until(lambda: rig.statuses[-1] == OFFLINE)
    assert rig.clock.now == pytest.approx(start + 60)
    assert rig.statuses == [ONLINE, OFFLINE]


async def test_three_reopens_and_exception_chain(rig, caplog):
    def failing(directory):
        session = rig.create(directory)
        session.navigate.side_effect = TimeoutError("<html>" + URL + SECRET)
        return session

    rig.factory.create.side_effect = failing
    with pytest.raises(web.SourceError, match="reconnect_exhausted") as error:
        await rig.start()
    assert error.value.__context__ is error.value.__cause__ is None
    assert rig.clock.waits == [2, 4, 8]
    assert rig.statuses == [RECONNECT, OFFLINE]
    assert len(rig.sessions) == 4 and all(
        s.close.await_count == 1 for s in rig.sessions
    )
    for private in (URL, SECRET, rig.channel.auth_profile_path, "<html>"):
        assert private not in str(error.value) + caplog.text + repr(rig.states)


async def test_reconnect_resets_budget_only_after_ready(rig):
    await rig.start()
    for count in (2, 3):
        rig.site.current.queue.put_nowait(ConnectionError(SECRET))
        await until(lambda: len(rig.site.edges) == count)
    assert rig.clock.waits == [2, 2]
    assert rig.statuses == [ONLINE, RECONNECT, ONLINE, RECONNECT, ONLINE]


@pytest.mark.parametrize(
    "rss,restart",
    [
        (799_999_999, False),
        (800_000_000, False),
        (800_000_001, True),
        (PermissionError(SECRET), False),
    ],
)
async def test_busy_memory_safe_point_preserves_complete_batch(rig, rss, restart):
    sampling, sampled, busy, release = (asyncio.Event() for _ in range(4))

    async def probe(root):
        await sampling.wait()
        sampled.set()
        if isinstance(rss, Exception):
            raise rss
        return rss

    async def callback(message):
        busy.set()
        await release.wait()

    rig.probe.rss.side_effect = probe
    rig.callbacks.on_message.side_effect = callback
    await rig.start()
    obs = rig.site.current
    rig.site.append(new("1"), new("2"))
    await asyncio.wait_for(busy.wait(), 2)
    sampling.set()
    await asyncio.wait_for(sampled.wait(), 2)
    assert len(rig.sessions) == 1 and not obs.closed
    release.set()
    if restart:
        rig.probe.rss.side_effect = None
        await until(lambda: len(rig.site.edges) == 2)
        assert obs.closed == rig.sessions[0].close.await_count == 1
    else:
        await until(lambda: obs.polls >= 2)
        assert len(rig.sessions) == 1
    assert [
        c.args[0].native_msg_id for c in rig.callbacks.on_message.await_args_list
    ] == ["1", "2"]


async def test_profile_exclusion_quarantine_and_independent_source(rig, tmp_path):
    src = await rig.start()
    with pytest.raises(web.SourceError, match="already_running"):
        await src.start(rig.channel, rig.callbacks)
    other = rig.source()
    alias = replace(
        rig.channel, auth_profile_path=str(tmp_path / "sub" / ".." / "profile")
    )
    with pytest.raises(web.SourceError, match="profile_in_use"):
        await other.start(alias, rig.callbacks)
    rig.sessions[0].close.return_value = False
    rig.site.current.queue.put_nowait(ConnectionError(SECRET))
    await until(lambda: rig.statuses[-1] == OFFLINE)
    assert (
        rig.states[-1].reason == "browser_exit_unconfirmed" and len(rig.sessions) == 1
    )
    with pytest.raises(web.SourceError, match="profile_in_use"):
        await other.start(alias, rig.callbacks)
    await other.start(
        replace(alias, auth_profile_path=str(tmp_path / "other")), rig.callbacks
    )
    assert len(rig.sessions) == 2


@pytest.mark.parametrize("stage", ["start", "media", "backoff", "callback"])
async def test_stop_cancellation_and_ownership(rig, stage):
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(*a, **kw):
        entered.set()
        await release.wait()

    def factory(path):
        session = rig.create(path)
        if stage == "start":
            session.start.side_effect = block
        return session

    async def sleep(delay):
        if delay == 2 and stage == "backoff":
            await block()
        else:
            await rig.clock.sleep(delay)

    rig.factory.create.side_effect = factory
    rig.media.fetch_http.side_effect = block
    rig.callbacks.on_message.side_effect = block
    src = rig.source(sleep=sleep)
    starter = asyncio.create_task(src.start(rig.channel, rig.callbacks))
    if stage != "start":
        await starter
        if stage == "media":
            rig.site.append(new("n", mixed(web.DOMImage(url=URL))))
        elif stage == "backoff":
            rig.site.current.queue.put_nowait(ConnectionError())
        else:
            rig.site.append(new("n"))
    await asyncio.wait_for(entered.wait(), 2)
    if stage == "start":
        starter.cancel("original_cancel")
        with pytest.raises(asyncio.CancelledError, match="original_cancel"):
            await starter
    else:
        stopping = asyncio.create_task(src.stop())
        if stage == "callback":
            await asyncio.sleep(0)
            assert not stopping.done() and not rig.sessions[0].close.called
            release.set()
        await asyncio.wait_for(stopping, 2)
    await asyncio.gather(src.stop(), src.stop())
    rig.media.aclose.assert_not_called()
    assert OFFLINE not in rig.statuses and rig.sessions[0].close.await_count == 1
    rig.factory.create.side_effect = rig.create
    await rig.start()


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

    async def goto(url, **kw):
        assert url == URL and kw["wait_until"] == "domcontentloaded"
        calls.append("navigate")

    rig.page.goto = goto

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
    src = await rig.start(factory=None, memory_probe=None)
    identity = web.RootProcess(10, 10)
    assert await web.PsutilMemoryProbe().rss(identity) == 800_000_000
    root.born += 1
    with pytest.raises(Exception, match="browser_io_failed") as error:
        await web.PsutilMemoryProbe().rss(identity)
    assert error.value.__cause__ is error.value.__context__ is None
    assert not rig.sessions
    await src.stop()
    assert calls == ["launch", "navigate", "context.close", "driver.stop"]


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


def png():
    with io.BytesIO() as stream:
        Image.new("RGB", (2, 2)).save(stream, format="PNG")
        return stream.getvalue()


async def test_real_media_credentials_element_and_page_fetch(
    rig, tmp_path, caplog, capsys
):
    data = png()
    target = "https://cdn.invalid/img"
    other = "https://external.invalid/img"
    failed = URL + "?token=" + SECRET
    wire = []
    waits = []
    evaluate_args = []
    page_fetch_attempts = 0

    async def evaluate(script, arg=None):
        nonlocal page_fetch_attempts
        if arg is None:
            return "browser-UA"
        assert 'redirect: "error"' in script and "fetch(url," in script
        evaluate_args.append(arg)
        page_fetch_attempts += 1
        if page_fetch_attempts == 1:
            raise OSError(SECRET)
        return base64.b64encode(data).decode()

    rig.page.evaluate = evaluate
    screenshot = AsyncMock(side_effect=[TimeoutError(SECRET), data])
    images = (
        web.DOMImage(url=URL),
        web.DOMImage(url=failed),
        web.DOMImage(url=target),
        web.DOMImage(url=other),
        web.DOMImage(url="http://cdn.invalid/img"),
        web.DOMImage(url=target, mode="fetch"),
        web.DOMImage(url=other, mode="fetch"),
        web.DOMImage(
            url=URL + "#shot",
            mode="screenshot",
            element=SimpleNamespace(screenshot=screenshot),
        ),
    )

    def transport(request):
        wire.append(request)
        return (
            httpx.Response(403)
            if request.url.query
            else httpx.Response(200, content=data)
        )

    async def media_sleep(delay):
        waits.append(delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        media = MediaManager(
            client=client, cache_dir=tmp_path / "images", sleep=media_sleep
        )
        src = await rig.start(media=media, media_origins=("https://cdn.invalid",))
        await rig.site.consumed(new("media", mixed(*images)))
        await src.stop()
        assert not client.is_closed
    assets = rig.callbacks.on_message.await_args.args[0].image_assets
    assert [a.status for a in assets] == [
        "ok",
        "failed",
        "ok",
        "ok",
        "ok",
        "ok",
        "ok",
        "ok",
    ]
    assert assets[1].local_path == "" and all(
        Path(a.local_path).is_file() for a in assets if a.status == "ok"
    )
    urls = [str(r.url.copy_with(fragment=None)) for r in wire]
    assert urls == [URL, failed, failed, failed, target, other, images[4].url]
    assert all(b"#" not in r.url.raw_path for r in wire)
    for r in wire[:5]:
        assert r.headers["cookie"] == "sid=" + SECRET
        assert r.headers["user-agent"] == "browser-UA"
        assert r.headers["referer"] == (
            "https://feed.invalid/" if r.url.host == "cdn.invalid" else URL
        )
    for r in wire[5:]:
        assert {"cookie", "referer", "user-agent"}.isdisjoint(r.headers)
    assert [c.args[0] for c in rig.page.context.cookies.await_args_list] == [
        [URL],
        [failed],
        [target],
    ]
    assert [a["credentials"] for a in evaluate_args] == ["include", "include", "omit"]
    assert all(a["pageOrigin"] == "https://feed.invalid" for a in evaluate_args)
    assert screenshot.await_count == 2 and waits == [2, 2, 2, 2]
    output = caplog.text + capsys.readouterr().out + repr(rig.states)
    for private in (
        SECRET,
        URL,
        target,
        other,
        "<html>",
        rig.channel.auth_profile_path,
    ):
        assert private not in output


def test_import_boundary():
    source = inspect.getsource(web)
    allowed = {
        "psutil",
        "playwright.async_api",
        "fwd.domain.models",
        "fwd.ports.source_adapter",
    }
    import sys

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "import_module"
        ):
            names = [ast.literal_eval(node.args[0])]
        else:
            continue
        assert all(
            n in allowed or n.split(".")[0] in sys.stdlib_module_names for n in names
        )
    assert "forward_rules" not in source and "sqlite" not in source.lower()


async def test_wal_real_ingestion_mutation_media_and_recovery(rig, tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        path = Path(folder) / "source.db"
        store = SQLiteRepositoryStore(path)
        async with open_database(path) as db:
            assert await db.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
            assert await db.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
        target = ForwardTarget(
            target_id="room",
            sender_type=SenderType.FEISHU_APP_BOT,
            sender_account_id="account",
        )
        async with store.transaction() as repo:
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
            await repo.save_rule(
                ForwardRule(
                    rule_id="r",
                    customer_id="c",
                    source_id=rig.channel.source_id,
                    targets=(target,),
                    dispatch_mode=DispatchMode.PARALLEL,
                    effective_start_time_ms=100,
                    rule_updated_at_ms=100,
                )
            )
        sender = AsyncMock()
        sender.capabilities = SenderCapabilities(
            supports_single_bubble_mixed=True,
            supports_image_upload=True,
            supports_recall=True,
            supports_inline_edit=True,
        )
        sender.send.side_effect = lambda target, message: "receipt-" + message.msg_uid
        alerts = AlertService(store, primary=AsyncMock(), fallback=AsyncMock())
        options = dict(
            resolve_sender=lambda target: sender, alerts=alerts, clock_ms=lambda: 1000
        )
        ingest = IngestionService(store, clock_ms=lambda: 1000, record_skip=Mock())
        mutations = MutationService(store, **options)
        dispatcher = Dispatcher(store, **options)
        callbacks = SimpleNamespace(
            on_message=ingest.on_message,
            on_edit=mutations.on_edit,
            on_recall=mutations.on_recall,
        )

        async def stored(mid):
            async with store.transaction() as repo:
                msg = await repo.find_native_message(rig.channel.source_id, mid)
                return (
                    (msg, await repo.tasks_for_message(msg.msg_uid))
                    if msg
                    else (None, [])
                )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=png())
            )
        ) as client:
            media = MediaManager(client=client, cache_dir=Path(folder) / "images")
            src = await rig.start(media=media, callbacks=callbacks)
            await rig.site.consumed(
                new("old", stamp=99),
                new("before", stamp=100),
                new("recalled", mixed(web.DOMImage(url=URL))),
            )
            assert await stored("old") == (None, [])
            assert (await stored("before"))[1][0].status == DeliveryStatus.PENDING
            orig, _ = await stored("recalled")
            await rig.site.consumed(
                change(
                    "recalled",
                    110,
                    web.TextEdit(base_revision_ms=100, raw_text="edited"),
                )
            )
            edited, _ = await stored("recalled")
            assert (
                edited.source_state == SourceState.EDITED
                and edited.raw_text == "edited"
            )
            assert (
                edited.image_assets == orig.image_assets
                and edited.image_assets[0].status == "ok"
            )
            await rig.site.consumed(receipt("recalled", 120))
            msg, (task,) = await stored("recalled")
            assert (
                msg.source_state == SourceState.RECALLED
                and task.status == DeliveryStatus.CANCELLED
            )
            rig.site.rows[:] = [new("gap", stamp=150)]
            rig.site.current.queue.put_nowait(ConnectionError())
            await until(lambda: len(rig.site.edges) == 2)
            await rig.site.consumed(new("after", stamp=200), new("after", stamp=200))
            await src.stop()
            assert rig.statuses == [ONLINE, RECONNECT, ONLINE] and rig.clock.waits == [
                2
            ]
            assert await stored("gap") == (None, [])
            assert not sender.send.called
            await dispatcher.dispatch_due()
            assert sorted(
                c.args[1].native_msg_id for c in sender.send.await_args_list
            ) == ["after", "before"]
            for mid in ("before", "after"):
                assert (await stored(mid))[1][0].status == DeliveryStatus.SUCCESS
        async with open_database(path) as db:
            assert await db.execute_fetchall(
                "SELECT COUNT(*) FROM source_messages"
            ) == [(3,)]
    assert not list(tmp_path.iterdir())


async def test_capsule_exception_and_failed_cookie_preserve_asset_order(rig):
    rig.page.context.cookies.side_effect = OSError(URL + SECRET)
    public = ImageAsset(orig_url="public", local_path="", status="failed")
    rig.media.fetch_http.return_value = public
    await rig.start()
    await rig.site.consumed(
        new(
            "one",
            mixed(
                web.DOMImage(url=URL),
                web.DOMImage(url="https://else.invalid/image"),
            ),
        )
    )
    msg = rig.callbacks.on_message.await_args.args[0]
    first, second = msg.image_assets
    assert first.status == "failed" and first.local_path == ""
    assert first.orig_url.startswith("opaque:sha256:") and second is public
    assert msg.raw_text == TEXT.raw_text and rig.statuses == [ONLINE]


async def test_cancellation_inside_driver_is_not_an_offline_alert(rig):
    original = asyncio.CancelledError("cancelled handshake")

    def cancel(directory):
        session = rig.create(directory)
        session.start.side_effect = original
        return session

    rig.factory.create.side_effect = cancel
    with pytest.raises(asyncio.CancelledError) as error:
        await rig.start()
    assert error.value is original and not rig.states
    assert rig.sessions[0].close.await_count == 1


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
    src = rig.source(factory=None)
    task = asyncio.create_task(src.start(rig.channel, rig.callbacks))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    driver.stop.assert_awaited_once()
    driver.chromium.launch_persistent_context.assert_not_awaited()
    assert not rig.states
    await rig.start()


async def test_idle_memory_restart_closes_old_session_before_factory_reentry(rig):
    sampled = asyncio.Event()

    async def sample(root):
        await sampled.wait()
        return 800_000_001 if len(rig.sessions) == 1 else 0

    rig.probe.rss.side_effect = sample

    def create(directory):
        if rig.sessions:
            assert rig.sessions[-1].close.await_count == 1
        return rig.create(directory)

    rig.factory.create.side_effect = create
    await rig.start()
    await until(lambda: rig.site.current.polls == 1)
    sampled.set()
    rig.site.append()
    await until(lambda: len(rig.site.edges) == 2)
    assert not rig.callbacks.mock_calls and rig.statuses == [ONLINE, ONLINE]
    assert rig.factory.create.call_args_list[0] == rig.factory.create.call_args_list[1]
