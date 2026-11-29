"""Task 24: synthetic wire envelopes only. All business callbacks use their normal ports."""

import ast
import asyncio
import inspect
import io
import logging
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.media.media_manager import MediaLimits, MediaManager
from fwd.adapters.sources import niche_web_api as api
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

URL = "https://feed.invalid/stream"
WS = "wss://feed.invalid/socket"
CHANNEL = SourceChannel(
    source_id="s",
    source_type=SourceType.NICHE_WEB_API,
    target_endpoint=URL,
    own_account_ids=("self",),
)
TEXT = api.Snapshot(
    msg_type=MessageType.TEXT, images=(), raw_text="BTC", sender_id="author", sender_name="Author"
)
SECRET = "private-fixture-value"
AUTH = api.Credentials(
    cookie="sid=" + SECRET,
    bearer="token-" + SECRET,
    user_agent="test-agent",
    referer=URL,
    media_origins=("https://cdn.invalid",),
    login_urls=("https://id.invalid/sign-in",),
)


def event(native, content=TEXT, stamp=100, action="message", **kwargs):
    return api.Event(action=action, native_id=native, timestamp_ms=stamp, content=content, **kwargs)


def page(*events, cursor="next", kind="live"):
    return api.Batch(kind=kind, records=tuple(lambda e=e: e for e in events), cursor=cursor)


async def get(queue):
    return await asyncio.wait_for(queue.get(), 5)


class Clock:
    def __init__(self):
        self.now = 0
        self.waits = []

    async def sleep(self, delay):
        self.waits.append(delay)
        self.now += int(1000 * delay)
        await asyncio.sleep(0)


class Site:
    """Envelope labels exist only in the fixture; production sees protocol objects."""

    def __init__(self):
        self.batches = {
            "edge": page(event("old"), kind="edge", cursor="edge"),
            "ready": page(event("old"), kind="ready"),
        }
        self.polls = []
        self.url = URL
        self.ws_url = WS

    def poll_request(self, channel, *, cursor, establish_live_edge):
        self.polls.append((cursor, establish_live_edge))
        return api.PollRequest(url=self.url)

    def parse_poll(self, response):
        return self.batches[response.text]

    def subscription(self, channel):
        return api.Subscription(url=self.ws_url, frame="subscribe")

    def parse_frame(self, frame):
        return self.batches[frame]


class Socket:
    def __init__(self, *frames):
        self.frames = asyncio.Queue()
        for frame in frames:
            self.frames.put_nowait(frame)
        self.sent = []
        self.pings = 0
        self.closed = 0
        self.reading = asyncio.Event()
        self.ping_error = None

    async def send(self, message):
        self.sent.append(message)

    async def recv(self):
        self.reading.set()
        value = await self.frames.get()
        if isinstance(value, Exception):
            raise value
        return value

    async def ping(self):
        self.pings += 1
        if self.ping_error:
            raise self.ping_error
        pong = asyncio.get_running_loop().create_future()
        pong.set_result(0.1)
        return pong

    async def close(self):
        self.closed += 1


class Wire:
    def __init__(self):
        self.site = Site()
        self.responses = asyncio.Queue()
        self.requests = asyncio.Queue()
        self.states = []
        self.offline = asyncio.Event()
        self.callbacks = AsyncMock()
        self.clock = Clock()
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.http))
        self.sources = []

    async def http(self, req):
        self.requests.put_nowait(req)
        value = await self.responses.get()
        if isinstance(value, Exception):
            raise value
        return value

    def respond(self, text="edge", status=200, **headers):
        self.responses.put_nowait(httpx.Response(status, content=text.encode(), headers=headers))

    async def report(self, change):
        self.states.append(change)
        if change.to_status == SessionStatus.OFFLINE_ALERTED:
            self.offline.set()

    def source(self, mode="http", **overrides):
        options = dict(
            mode=mode,
            site=self.site,
            media=AsyncMock(),
            credentials=AsyncMock(return_value=AUTH),
            report_state=self.report,
            http_client=self.client,
            sleep=self.clock.sleep,
            clock_ms=lambda: self.clock.now,
        )
        source = api.NicheWebApiSource(**(options | overrides))
        self.sources.append(source)
        return source

    async def start_http(self, callbacks=None, **options):
        self.respond()
        source = self.source(**options)
        await source.start(CHANNEL, callbacks or self.callbacks)
        await get(self.requests)  # edge request
        await get(self.requests)  # first live request, now waiting for its response
        return source

    async def feed(self, *events, cursor="next"):
        self.site.batches["page"] = page(*events, cursor=cursor)
        self.respond("page")
        await get(self.requests)  # all callbacks committed before the next poll


@pytest.fixture
async def wire():
    fixture = Wire()
    try:
        yield fixture
    finally:
        for source in fixture.sources:
            await source.stop()
        await fixture.client.aclose()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("mode", "browser"),
        ("max_response_bytes", True),
        ("max_response_bytes", 0),
        ("max_batch_events", -1),
        ("max_batch_events", 2.5),
        ("max_frame_bytes", float("inf")),
        ("max_retry_after_s", float("nan")),
        ("max_retry_after_s", True),
        ("max_retry_after_s", 0),
    ],
)
async def test_limits(wire, key, value):
    with pytest.raises(ValueError):
        wire.source(**{key: value})


async def test_http_ready_overlap_and_partial_callback_retry(wire):
    attempts = []
    blocked = asyncio.Event()
    release = asyncio.Event()

    async def deliver(message):
        attempts.append(message)
        if message.native_msg_id == "b" and not blocked.is_set():
            blocked.set()
            raise RuntimeError(SECRET)
        if message.native_msg_id == "b":
            await release.wait()

    wire.callbacks.on_message.side_effect = deliver
    source = await wire.start_http()
    assert not hasattr(source, "backfill")
    with pytest.raises(api.SourceError, match="already running"):
        await source.start(CHANNEL, wire.callbacks)
    wire.site.batches["ab"] = page(event("a"), event("b"), cursor="ab")
    wire.respond("ab")
    await asyncio.wait_for(blocked.wait(), 2)
    assert wire.site.polls == [(None, True), ("edge", False)]
    release.set()
    await get(wire.requests)
    await wire.feed(event("b"), event("c"))
    assert [msg.msg_uid for msg in attempts] == ["s:a", "s:b", "s:b", "s:c"]
    assert attempts[1] is attempts[2]
    assert wire.site.polls == [(None, True), ("edge", False), ("ab", False), ("next", False)]
    await source.stop()
    await source.stop()
    assert not wire.client.is_closed


async def test_unproven_edge_and_wrong_channel(wire):
    source = wire.source()
    with pytest.raises(ValueError):
        await source.start(replace(CHANNEL, source_type=SourceType.FEISHU_CHAT), wire.callbacks)
    wire.site.batches["edge"] = page(kind="snapshot")
    wire.respond()
    with pytest.raises(api.SourceError, match="live_edge_unproven"):
        await source.start(CHANNEL, wire.callbacks)
    assert not wire.callbacks.mock_calls


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (401, "session_expired"),
        (403, "permission_denied"),
        (302, "session_expired"),
        (307, "untrusted_endpoint"),
        (200, "session_expired"),
    ],
)
async def test_status_redirects_secrets_and_safe_error(wire, caplog, code, reason):
    caplog.set_level(logging.DEBUG)
    wire.site.url = URL + "?token=" + SECRET
    wire.site.batches[SECRET] = page(kind="expired")
    target = AUTH.login_urls[0] if code == 302 else "https://other.invalid/" + SECRET
    wire.respond(SECRET, code, location=target)
    source = wire.source()
    with pytest.raises(api.SourceError, match=reason) as err:
        await source.start(CHANNEL, wire.callbacks)
    req = await get(wire.requests)
    assert (
        req.headers["Authorization"] == "Bearer " + AUTH.bearer
        and req.headers["Cookie"] == AUTH.cookie
    )
    assert wire.requests.empty()
    assert err.value.__context__ is err.value.__cause__ is None
    items = [
        AUTH,
        source,
        *wire.states,
        api.PollRequest(url=target),
        api.Subscription(url=target),
        event(SECRET, replace(TEXT, raw_text=SECRET)),
        replace(TEXT, raw_text=SECRET),
        page(cursor=SECRET),
    ]
    visible = repr(items) + str(err.value) + caplog.text
    assert SECRET not in visible and ".invalid" not in visible
    assert wire.states[-1].reason == reason and not wire.callbacks.mock_calls


async def test_safe_same_origin_redirect_checked_again(wire):
    wire.respond(status=307, location="/next")
    wire.respond(status=308, location="https://other.invalid")
    with pytest.raises(api.SourceError, match="untrusted_endpoint"):
        await wire.source().start(CHANNEL, wire.callbacks)
    assert [str((await get(wire.requests)).url) for _ in range(2)] == [
        URL,
        "https://feed.invalid/next",
    ]
    assert wire.requests.empty()


@pytest.mark.parametrize(
    "url",
    [
        "http://feed.invalid",
        "https://guest@feed.invalid",
        "https://feed.invalid:444",
        "https://feed.invalid.evil.invalid",
    ],
)
async def test_no_request_to_unapproved_origin(wire, url):
    wire.site.url = url
    with pytest.raises(api.SourceError):
        await wire.source().start(CHANNEL, wire.callbacks)
    assert wire.requests.empty()


@pytest.mark.parametrize(
    ("header", "delay"),
    [
        ("3", 3.0),
        ("-3", 0.0),
        ("Thu, 01 Jan 1970 00:00:07 GMT", 7.0),
        ("Wed, 31 Dec 1969 23:59:59 GMT", 0.0),
    ],
)
async def test_rate_limit_resumes_same_cursor(wire, header, delay):
    await wire.start_http()
    wire.respond(status=429, **{"Retry-After": header})
    await get(wire.requests)
    assert wire.clock.waits == [delay] and wire.site.polls[-2:] == [("edge", False)] * 2


@pytest.mark.parametrize("values", [("11",), ("6", "5")])
async def test_rate_limit_over_budget_stops(wire, values):
    source = await wire.start_http(max_retry_after_s=10)
    for value in values:
        wire.respond(status=429, **{"Retry-After": value})
    await asyncio.wait_for(wire.offline.wait(), 2)
    await source.stop()
    assert wire.states[-1].reason == "rate_limit_budget"
    assert wire.clock.waits == ([6.0] if len(values) == 2 else [])


async def test_network_exception_sanitized_and_retry_clock(wire, caplog):
    caplog.set_level(logging.DEBUG)
    for _ in range(4):
        wire.responses.put_nowait(httpx.ReadError(SECRET))
    with pytest.raises(api.SourceError, match="reconnect_exhausted") as err:
        await wire.source().start(CHANNEL, wire.callbacks)
    assert err.value.__context__ is err.value.__cause__ is None
    assert wire.clock.waits == [2, 4, 8]
    assert [e.occurred_at_ms for e in wire.states] == [0, 14000]
    assert SECRET not in caplog.text + repr(err.value)


async def test_protocol_event_budget_before_record_decode(wire):
    def forbidden():
        pytest.fail("over-budget envelope decoded a record")

    wire.site.batches["large"] = api.Batch(
        kind="live", records=(forbidden, forbidden), cursor="bad"
    )
    await wire.start_http(max_batch_events=1)
    for _ in range(3):
        wire.respond("large")
    await asyncio.wait_for(wire.offline.wait(), 2)
    assert wire.site.polls[1:] == [("edge", False)] * 3
    assert wire.states[-1].reason == "invalid_protocol" and not wire.callbacks.mock_calls


class Stream(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        yield b"123"
        yield b"456"
        pytest.fail("read past byte budget")

    async def aclose(self):
        self.closed = True


async def test_stream_byte_budget_before_codec(wire):
    await wire.start_http(max_response_bytes=4)
    streams = [Stream() for _ in range(3)]
    for stream in streams:
        wire.responses.put_nowait(httpx.Response(200, stream=stream))
    await asyncio.wait_for(wire.offline.wait(), 2)
    assert all(stream.closed for stream in streams)
    assert wire.site.polls[1:] == [("edge", False)] * 3


@pytest.mark.parametrize(
    "bad",
    [
        event(None, action="edit"),
        event(None, None, action="recall"),
        event("x", None, action="edit"),
        event("x", api.TextPatch(base_revision_ms=0, raw_text="new"), action="edit"),
        event(None),
        event(None, sequence=True),
        event("x", replace(TEXT, msg_type=MessageType.IMAGE)),
    ],
)
async def test_reject_incomplete_mutation_and_unstable_identity(wire, bad):
    await wire.start_http()
    wire.site.batches["bad"] = page(bad, cursor="bad")
    for _ in range(3):
        wire.respond("bad")
    await asyncio.wait_for(wire.offline.wait(), 2)
    assert wire.site.polls[1:] == [("edge", False)] * 3 and not wire.callbacks.mock_calls


async def test_ws_readiness_keepalive_and_exact_reconnect(wire):
    socket = Socket()
    connector = AsyncMock(side_effect=[socket, OSError(), OSError(), OSError()])
    tick = asyncio.Queue()
    pinged = asyncio.Event()

    async def sleep(delay):
        if delay == CHANNEL.heartbeat_interval_sec:
            await tick.get()
        else:
            await wire.clock.sleep(delay)

    async def ping():
        pinged.set()
        return await original()

    original = socket.ping
    socket.ping = ping
    source = wire.source(mode="ws", ws_connect=connector, sleep=sleep)
    starting = asyncio.create_task(source.start(CHANNEL, wire.callbacks))
    await asyncio.wait_for(socket.reading.wait(), 2)
    assert not starting.done() and socket.sent == ["subscribe"]
    socket.frames.put_nowait("ready")
    await starting
    tick.put_nowait(1)
    await asyncio.wait_for(pinged.wait(), 2)
    assert socket.pings == 1 and [s.to_status for s in wire.states] == [SessionStatus.ONLINE]
    socket.ping_error = OSError(SECRET)
    tick.put_nowait(1)
    await asyncio.wait_for(wire.offline.wait(), 2)
    await source.stop()
    assert [s.to_status for s in wire.states] == list(SessionStatus)
    assert wire.clock.waits == [2.0, 4.0, 8.0] and wire.states[-1].occurred_at_ms == 14000
    assert connector.await_count == 4 and socket.closed == 1 and not wire.callbacks.mock_calls
    assert connector.await_args.kwargs["max_size"] == 1024**2
    assert connector.await_args.kwargs["max_queue"] == 16


@pytest.mark.parametrize(
    ("status", "reason"),
    [(401, "session_expired"), (403, "permission_denied"), (307, "untrusted_endpoint")],
)
async def test_ws_handshake_security(wire, status, reason, caplog):
    caplog.set_level(logging.DEBUG)
    response = Response(
        status, SECRET, Headers({"Location": "wss://other.invalid/" + SECRET}), body=SECRET.encode()
    )

    async def rejected(*args, **kwargs):
        logging.getLogger("websockets.client").debug(SECRET)
        raise InvalidStatus(response)

    source = wire.source(mode="ws", ws_connect=rejected)
    with pytest.raises(api.SourceError, match=reason) as err:
        await source.start(CHANNEL, wire.callbacks)
    assert err.value.__context__ is err.value.__cause__ is None
    assert SECRET not in caplog.text + str(err.value)


async def test_ws_frame_budget(wire):
    socket = Socket("ready", "超限帧", "超限帧", "超限帧")
    await wire.source(
        mode="ws", ws_connect=AsyncMock(return_value=socket), max_frame_bytes=5
    ).start(CHANNEL, wire.callbacks)
    await asyncio.wait_for(wire.offline.wait(), 2)
    assert wire.states[-1].reason == "invalid_protocol" and not wire.callbacks.mock_calls


async def test_cancel_start_and_owned_cleanup(wire):
    socket = Socket()
    source = wire.source(mode="ws", ws_connect=AsyncMock(return_value=socket))
    starting = asyncio.create_task(source.start(CHANNEL, wire.callbacks))
    await asyncio.wait_for(socket.reading.wait(), 2)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    await source.stop()
    assert socket.closed == 1 and not wire.states


async def test_stop_during_http_start_closes_owned_client(wire, monkeypatch):
    owned = httpx.AsyncClient(transport=httpx.MockTransport(wire.http))
    monkeypatch.setattr(api.httpx, "AsyncClient", lambda **kw: owned)
    source = wire.source(http_client=None)
    starting = asyncio.create_task(source.start(CHANNEL, wire.callbacks))
    await get(wire.requests)
    await source.stop()
    with pytest.raises(asyncio.CancelledError):
        await starting
    assert owned.is_closed and not wire.client.is_closed


async def test_stop_waits_for_callback_and_second_source_can_run(wire):
    entered, release, other = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def block(message):
        entered.set()
        await release.wait()

    wire.callbacks.on_message.side_effect = block
    first = await wire.start_http()
    wire.site.batches["pair"] = page(event("one"), event("two"))
    wire.respond("pair")
    await asyncio.wait_for(entered.wait(), 2)
    stopping = asyncio.create_task(first.stop())
    second_callbacks = AsyncMock()

    async def done(message):
        assert message.source_id == "second"
        other.set()

    second_callbacks.on_message.side_effect = done
    second = wire.source(mode="ws", ws_connect=AsyncMock(return_value=Socket("ready", "pair")))
    await second.start(replace(CHANNEL, source_id="second"), second_callbacks)
    await asyncio.wait_for(other.wait(), 2)
    assert not stopping.done()
    release.set()
    await stopping
    assert wire.callbacks.on_message.await_count == 1


async def test_stop_wakes_backoff(wire):
    waiting = asyncio.Event()

    async def sleep(delay):
        waiting.set()
        await asyncio.Future()

    source = await wire.start_http(sleep=sleep)
    wire.respond(status=503)
    await asyncio.wait_for(waiting.wait(), 2)
    await asyncio.wait_for(asyncio.gather(source.stop(), source.stop()), 2)
    assert [s.to_status for s in wire.states] == [SessionStatus.ONLINE, SessionStatus.RECONNECTING]


async def test_stop_before_owner_first_turn(wire):
    source = wire.source()
    starting = asyncio.create_task(source.start(CHANNEL, wire.callbacks))
    stopping = asyncio.create_task(source.stop())
    await asyncio.wait_for(stopping, 2)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(starting, 2)
    assert wire.requests.empty()


async def test_stop_during_ws_reconnect_close(wire):
    socket = Socket("ready", OSError())
    closing, release = asyncio.Event(), asyncio.Event()

    async def close():
        closing.set()
        await release.wait()
        socket.closed += 1

    socket.close = close
    source = wire.source(mode="ws", ws_connect=AsyncMock(return_value=socket))
    await source.start(CHANNEL, wire.callbacks)
    await asyncio.wait_for(closing.wait(), 2)
    stopping = asyncio.create_task(source.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await asyncio.wait_for(stopping, 2)
    assert socket.closed == 1


async def test_ws_requires_positive_subscription_evidence(wire):
    wire.site.batches["early"] = page(event("must-not-deliver"))
    socket = Socket("early")
    source = wire.source(mode="ws", ws_connect=AsyncMock(return_value=socket))
    with pytest.raises(api.SourceError, match="subscription_unproven"):
        await source.start(CHANNEL, wire.callbacks)
    assert socket.closed == 1 and not wire.callbacks.mock_calls


async def test_bad_envelope_then_valid_at_same_cursor(wire):
    await wire.start_http()
    wire.respond("malformed")
    await get(wire.requests)
    assert wire.site.polls[-1] == ("edge", False)
    await wire.feed(event("valid"))
    assert wire.callbacks.on_message.await_args.args[0].msg_uid == "s:valid"


async def test_wire_log_suppression_is_task_local(wire, caplog):
    caplog.set_level(logging.DEBUG)
    entered, release = asyncio.Event(), asyncio.Event()

    async def transport(req):
        entered.set()
        await release.wait()
        logging.getLogger("httpcore.http11").debug(SECRET)
        raise ValueError(SECRET)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        source = wire.source(http_client=client)
        starting = asyncio.create_task(source.start(CHANNEL, wire.callbacks))
        await asyncio.wait_for(entered.wait(), 2)
        logging.getLogger("httpcore.http11").debug("other task visible")
        release.set()
        with pytest.raises(api.SourceError) as err:
            await starting
    assert err.value.__context__ is err.value.__cause__ is None
    assert SECRET not in caplog.text + str(err.value) and "other task visible" in caplog.text


def test_import_boundary():
    tree = ast.parse(inspect.getsource(api))
    modules = [node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    modules += [
        name.name for node in ast.walk(tree) if isinstance(node, ast.Import) for name in node.names
    ]
    assert all(
        not name.startswith("fwd.")
        or name.startswith("fwd.domain.")
        or name == "fwd.ports.source_adapter"
        for name in modules
    )
    assert "forward_rules" not in inspect.getsource(api)


class DurableSequences:
    """Fixture provider shared by reconstructed adapters, using a DB uniqueness constraint."""

    def __init__(self, path):
        self.path = path

    async def sequence_for(self, *, source_id, occurrence_key):
        async with open_database(self.path) as db:
            await db.execute(
                "CREATE TABLE IF NOT EXISTS fixture_sequences ("
                "seq INTEGER PRIMARY KEY, source TEXT, occurrence TEXT, UNIQUE(source,occurrence))"
            )
            await db.execute(
                "INSERT OR IGNORE INTO fixture_sequences(source,occurrence) VALUES (?,?)",
                (source_id, occurrence_key),
            )
            ((seq,),) = await db.execute_fetchall(
                "SELECT seq FROM fixture_sequences WHERE source=? AND occurrence=?",
                (source_id, occurrence_key),
            )
            await db.commit()
            return seq


class Services:
    def __init__(self, path):
        self.path = path
        self.store = SQLiteRepositoryStore(path)
        self.skips = []
        self.sender = AsyncMock()
        self.sender.capabilities = SenderCapabilities(
            supports_single_bubble_mixed=True,
            supports_image_upload=True,
            supports_recall=True,
            supports_inline_edit=True,
        )
        self.sender.send.side_effect = lambda target, msg: "receipt-" + msg.msg_uid
        admin = AsyncMock()
        options = dict(
            resolve_sender=lambda target: self.sender,
            alerts=AlertService(self.store, primary=admin, fallback=admin),
            clock_ms=lambda: 1000,
        )
        self.ingestion = IngestionService(
            self.store, record_skip=self.skips.append, clock_ms=lambda: 1000
        )
        self.mutations = MutationService(self.store, **options)
        clock = Clock()
        self.dispatcher = Dispatcher(
            self.store, **options, sleep=clock.sleep, monotonic=lambda: clock.now / 1000
        )
        self.on_message = self.ingestion.on_message
        self.on_edit = self.mutations.on_edit
        self.on_recall = self.mutations.on_recall

    async def seed(self):
        async with self.store.transaction() as repo:
            await repo.save_customer(
                Customer(
                    customer_id="c",
                    customer_name="C",
                    status=EnableStatus.ENABLED,
                    created_at_ms=0,
                    updated_at_ms=0,
                )
            )
            await repo.save_source_config(CHANNEL)
            target = ForwardTarget(
                target_id="room", sender_account_id="bot", sender_type=SenderType.FEISHU_APP_BOT
            )
            await repo.save_rule(
                ForwardRule(
                    rule_id="r",
                    source_id="s",
                    customer_id="c",
                    targets=(target,),
                    dispatch_mode=DispatchMode.PARALLEL,
                    effective_start_time_ms=100,
                    rule_updated_at_ms=100,
                    speaker_whitelist=("other",),
                    include_keywords=("BTC",),
                    exclude_keywords=("skip",),
                    allow_image=False,
                )
            )

    async def state(self, uid):
        async with self.store.transaction() as repo:
            return await repo.get_message(uid), await repo.tasks_for_message(uid)


@pytest.fixture
async def services(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        svc = Services(Path(folder) / "source.db")
        async with open_database(svc.path) as conn:
            assert await conn.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
            assert await conn.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
        await svc.seed()
        yield svc
    assert not list(tmp_path.iterdir())


async def test_same_millisecond_durable_uid_and_restart(wire, services):
    pair = [event(None, occurrence_key=k) for k in ("first", "second")]
    stable = event(None, sequence=500, occurrence_key="never allocated")
    for _ in range(2):
        source = await wire.start_http(services, sequences=DurableSequences(services.path))
        await wire.feed(*pair, stable)
        await wire.feed(pair[1], stable)
        await source.stop()
    for uid in ("s:seq:1", "s:seq:2", "s:seq:500"):
        msg, (task,) = await services.state(uid)
        assert msg.source_created_ms == 100 and msg.raw_text == "BTC" and msg.native_msg_id is None
        assert task.status == DeliveryStatus.PENDING
    async with open_database(services.path) as conn:
        assert await conn.execute_fetchall("SELECT COUNT(*) FROM fixture_sequences") == [(2,)]
        assert await conn.execute_fetchall("SELECT COUNT(*) FROM delivery_tasks") == [(3,)]


async def test_shapes_media_ingestion_filter_and_actual_dispatch(wire, services):
    urls = (
        "https://cdn.invalid/2",
        "https://cdn.invalid/bad",
        "https://cdn.invalid/1",
        "https://external.invalid/pic",
        "http://cdn.invalid/public",
    )
    with io.BytesIO() as out:
        Image.new("RGB", (1, 1)).save(out, "PNG")
        png = out.getvalue()
    fetched = []

    def transport(req):
        fetched.append(req)
        if str(req.url) == urls[1]:
            return httpx.Response(403)
        return httpx.Response(200, content=png)

    raw = "  BTC skip\n\n token=unchanged  "
    link = " BTC\nhttps://example.invalid/?token=preserved "
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        media = MediaManager(
            cache_dir=services.path.parent / "images", client=client, sleep=wire.clock.sleep
        )
        source = await wire.start_http(services, media=media)
        mixed = replace(TEXT, msg_type=MessageType.MIXED, raw_text=raw, images=urls)
        await wire.feed(
            event("before", stamp=99),
            event("text", replace(TEXT, raw_text=raw)),
            event("mix", mixed),
            event(
                "image", replace(mixed, msg_type=MessageType.IMAGE, raw_text="", images=(urls[0],))
            ),
            event("link", replace(TEXT, msg_type=MessageType.LINK, raw_text=link)),
            event("quote", replace(TEXT, msg_type="QUOTE", quoted_text="old")),
            event("card", replace(TEXT, msg_type="CARD", card_title="BTC", card_link="url")),
            event("empty", replace(TEXT, msg_type="CARD")),
            event("file", replace(TEXT, msg_type="FILE")),
            event("self", replace(TEXT, sender_id="self")),
            event("case", replace(TEXT, raw_text="btc")),
        )
        await source.stop()
    assert [str(req.url) for req in fetched] == [
        urls[0],
        urls[1],
        urls[1],
        urls[1],
        *urls[2:],
        urls[0],
    ]
    for req in fetched:
        assert "authorization" not in req.headers
        if str(req.url).startswith("https://cdn.invalid/"):
            assert [req.headers[h] for h in ("referer", "cookie", "user-agent")] == [
                URL,
                AUTH.cookie,
                AUTH.user_agent,
            ]
        else:
            assert not ({"referer", "cookie", "user-agent"} & set(req.headers))
    assert services.skips == ["empty_card_skipped", "attachment_skipped"]
    for key in ("old", "before", "empty", "file", "self"):
        assert await services.state("s:" + key) == (None, [])
    for key in ("case", "image"):
        stored, tasks = await services.state("s:" + key)
        assert stored and not tasks
    msg, _ = await services.state("s:mix")
    assert [a.orig_url for a in msg.image_assets] == list(urls)
    assert [a.status for a in msg.image_assets] == ["ok", "failed", "ok", "ok", "ok"]
    assert all(Path(a.local_path).is_file() for a in msg.image_assets if a.status == "ok")
    await services.dispatcher.dispatch_due()
    sent = {call.args[1].msg_uid: call.args[1] for call in services.sender.send.await_args_list}
    assert {uid: msg.raw_text for uid, msg in sent.items()} == {
        "s:text": raw,
        "s:mix": raw,
        "s:link": link,
        "s:quote": "【引用消息】old\n\nBTC",
        "s:card": "【BTC】\n原文链接：url",
    }
    assert sent["s:mix"].msg_type == MessageType.TEXT and not sent["s:mix"].image_assets
    assert wire.states[-1].to_status == SessionStatus.ONLINE


async def test_complete_edit_patch_and_explicit_recalls(wire, services):
    url = "https://cdn.invalid/img"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(403))
    ) as client:
        media = MediaManager(
            cache_dir=services.path.parent / "media", client=client, limits=MediaLimits(retries=0)
        )
        await wire.start_http(services, media=media)
        mixed = replace(TEXT, msg_type=MessageType.MIXED, images=(url,))
        await wire.feed(event("queued", mixed), event("sent"))
        before, _ = await services.state("s:queued")
        patch = event(
            "queued", api.TextPatch(base_revision_ms=100, raw_text="BTC new"), 110, "edit"
        )
        await wire.feed(patch, patch)
        edited, (task,) = await services.state("s:queued")
        assert edited.raw_text == "BTC new" and edited.image_assets == before.image_assets
        assert edited.source_state == SourceState.EDITED and task.status == DeliveryStatus.PENDING
        await wire.feed(event("queued", replace(TEXT, raw_text="stale"), 105, "edit"))
        await wire.feed(cursor="rolled-out")
        assert (await services.state("s:queued"))[0] == edited
        recall = event("queued", None, 120, "recall")
        await wire.feed(recall, recall)
        recalled, (task,) = await services.state("s:queued")
        assert (
            task.status == DeliveryStatus.CANCELLED
            and recalled.source_state == SourceState.RECALLED
        )
        assert not services.sender.mock_calls
        await services.dispatcher.dispatch_due()
        assert services.sender.send.await_count == 1
        for rev, kind, fields, expected in [
            (120, "QUOTE", dict(quoted_text="original"), "【引用消息】original\n\nBTC"),
            (130, "CARD", dict(card_summary="BTC", card_link="url"), "BTC\n原文链接：url"),
        ]:
            change = event("sent", replace(TEXT, msg_type=kind, **fields), rev, "edit")
            await wire.feed(change, change)
            assert services.sender.edit.await_args.args[2].raw_text == expected
        await wire.feed(event("sent", replace(TEXT, raw_text="late"), 125, "edit"))
        assert services.sender.edit.await_count == 2
        await wire.feed(event("sent", None, 140, "recall"), event("sent", None, 140, "recall"))
        assert services.sender.recall.await_count == 1
        assert services.sender.recall.await_args.args[1] == "receipt-s:sent"
        assert services.sender.send.await_count == 1


@pytest.mark.parametrize("mode", ["http", "ws"])
async def test_recovery_skips_gap_and_drains_old_persisted_work(wire, services, mode):
    wire.site.batches["before"] = page(event("before"))
    wire.site.batches["after"] = page(event("after"))
    if mode == "http":
        source = await wire.start_http(services)
        wire.respond("before")
        await get(wire.requests)
        wire.respond(status=503)
        await get(wire.requests)
        wire.site.batches["recover"] = page(event("gap"), kind="edge", cursor="fresh")
        wire.respond("recover")
        await get(wire.requests)
        assert wire.site.polls[-2:] == [(None, True), ("fresh", False)]
        wire.respond("after")
        await get(wire.requests)
    else:
        first = Socket("ready", "before", OSError())
        second = Socket("snapshot", "ready", "after")
        wire.site.batches["snapshot"] = page(event("gap"), kind="snapshot")
        done = asyncio.Event()

        async def ingest(message):
            await services.ingestion.on_message(message)
            if message.native_msg_id == "after":
                done.set()

        services.on_message = ingest

        async def sleep(delay):
            if delay == CHANNEL.heartbeat_interval_sec:
                await asyncio.Future()
            await wire.clock.sleep(delay)

        source = wire.source(
            mode="ws", ws_connect=AsyncMock(side_effect=[first, second]), sleep=sleep
        )
        await source.start(CHANNEL, services)
        await asyncio.wait_for(done.wait(), 5)
        assert first.closed == 1 and second.sent == ["subscribe"] and not wire.site.polls
    await source.stop()
    assert [s.to_status for s in wire.states] == [
        SessionStatus.ONLINE,
        SessionStatus.RECONNECTING,
        SessionStatus.ONLINE,
    ]
    assert wire.clock.waits == [2.0] and not hasattr(source, "backfill")
    assert await services.state("s:gap") == (None, [])
    assert await services.state("s:old") == (None, [])
    assert not services.sender.mock_calls
    await services.dispatcher.dispatch_due()
    assert [c.args[1].msg_uid for c in services.sender.send.await_args_list] == [
        "s:before",
        "s:after",
    ]
